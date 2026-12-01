"""
Parse Transactions workbooks into simple-report exclusions, and apply
those exclusions while building the simple order statement.

Exclusions never change Order or OrderItem rows.
"""
import io
import re
from datetime import datetime, time
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Sum
from django.db.models.functions import Upper
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils.datetime import to_excel

from product.models import Product

from .models import Order, OrderItem, SimpleReportExclusion

MAX_TRANSACTION_ROWS = 5000
MAX_EXCLUSION_QUANTITY = 1_000_000
HEADER_SCAN_ROWS = 30

REFERENCE_HEADERS = {'reference', 'order reference', 'ref'}
SKU_HEADERS = {'sku', 'product id', 'product sku', 'productid'}
QUANTITY_HEADERS = {'quantity', 'qty'}


def load_exclusion_remaining(order_ids):
    """Map (order id, product id) to units still to subtract."""
    if order_ids is None:
        return {}
    return {
        (order_id, product_id): quantity
        for order_id, product_id, quantity in SimpleReportExclusion.objects.filter(
            order_id__in=order_ids,
        ).values_list('order_id', 'product_id', 'quantity')
    }


def take_export_quantity(remaining_map, order_id, product_id, line_quantity):
    """
    Quantity to write on the simple report for this line.

    Returns None when the exclusion uses up the line, so the caller drops it.
    Revenue on that report is price × this quantity, so the reduced count
    keeps the line total in step with what is still included.
    """
    key = (order_id, product_id)
    excluded = remaining_map.get(key) or 0
    if excluded <= 0:
        return line_quantity
    if excluded >= line_quantity:
        leftover = excluded - line_quantity
        if leftover:
            remaining_map[key] = leftover
        else:
            remaining_map.pop(key, None)
        return None
    remaining_map.pop(key, None)
    return line_quantity - excluded


def extract_order_id(raw):
    """
    Order ids are 8-character strings. A Transactions Reference cell may be
    that id, a longer value whose last 8 characters are the id, or text
    with the id in the 8 characters after a space.
    """
    text = _clean_text(raw).upper()
    if not text:
        return ''
    if ' ' in text:
        for part in reversed(text.split()):
            compact = re.sub(r'[^A-Z0-9]', '', part)
            if len(compact) >= 8:
                return compact[:8]
    compact = re.sub(r'[^A-Z0-9]', '', text)
    if len(compact) >= 8:
        return compact[-8:]
    return ''


def parse_exclusion_workbook(uploaded_file):
    """
    Read a Transactions sheet.

    Returns (payload, error). payload is None when error is set.
    """
    try:
        workbook = load_workbook(uploaded_file, read_only=True, data_only=False)
    except Exception:
        return None, 'Upload a valid .xlsx file.'

    try:
        sheet = _transactions_sheet(workbook)
        if sheet is None:
            return None, 'The workbook needs a sheet named Transactions.'
        header_map, data_rows, header_error = _read_transactions_sheet(sheet)
        if header_error:
            return None, header_error
    finally:
        workbook.close()

    parsed = [_parse_data_row(row_number, values, header_map) for row_number, values in data_rows]
    parsed = [row for row in parsed if row is not None]
    return _match_parsed_rows(parsed), None


def parse_saved_quantity(raw):
    """Positive whole number of units to exclude. Returns (quantity, error)."""
    if isinstance(raw, bool) or raw is None:
        return None, 'Enter a whole number of units to exclude.'
    if isinstance(raw, float) and not raw.is_integer():
        return None, 'Enter a whole number of units to exclude.'
    if isinstance(raw, (int, float)):
        quantity = int(raw)
    else:
        text = _clean_text(raw).replace(',', '')
        if not text or not re.fullmatch(r'\d+', text):
            return None, 'Enter a whole number of units to exclude.'
        quantity = int(text)
    if quantity < 1 or quantity > MAX_EXCLUSION_QUANTITY:
        return None, 'Enter a whole number of units to exclude.'
    return quantity, None


def _transactions_sheet(workbook):
    for name in workbook.sheetnames:
        if str(name).strip().casefold() == 'transactions':
            return workbook[name]
    return None


def _read_transactions_sheet(sheet):
    header_map = None
    data_rows = []
    non_blank = 0
    for index, values in enumerate(sheet.iter_rows(max_col=40, values_only=True)):
        if header_map is None:
            if index >= HEADER_SCAN_ROWS:
                break
            header_map = _header_map(values)
            continue
        if _row_is_blank(values):
            continue
        non_blank += 1
        if non_blank > MAX_TRANSACTION_ROWS:
            return None, None, f'This file has more than {MAX_TRANSACTION_ROWS} transaction rows. Split it and upload again.'
        data_rows.append((index + 1, values))
    if header_map is None:
        return None, None, 'The Transactions sheet needs Reference, SKU, and Quantity columns.'
    return header_map, data_rows, None


def _parse_data_row(row_number, values, header_map):
    reference = _cell_text(values, header_map['reference'])
    sku = _cell_text(values, header_map['sku'])
    quantity_raw = values[header_map['quantity']] if header_map['quantity'] < len(values) else None
    if not reference and not sku and _clean_text(quantity_raw) == '':
        return None

    issues = []
    order_id = extract_order_id(reference)
    if not order_id:
        issues.append('Reference does not contain an 8-character order id.')
    if not sku:
        issues.append('SKU is required.')

    quantity, file_quantity, quantity_issue = _parse_file_quantity(quantity_raw)
    if quantity_issue:
        issues.append(quantity_issue)

    return {
        'row_numbers': [row_number],
        'reference': reference,
        'sku': sku,
        'order_id': order_id,
        'quantity': quantity,
        'file_quantity': file_quantity,
        'issues': issues,
    }


def _parse_file_quantity(raw):
    """File quantity must be a negative integer. Returns (exclude_qty, file_qty, error)."""
    if raw is None or (isinstance(raw, str) and _clean_text(raw) == ''):
        return None, None, 'Quantity must be a negative integer.'
    if isinstance(raw, bool):
        return None, None, 'Quantity must be a negative integer.'
    if isinstance(raw, str) and raw.strip().startswith('='):
        return None, None, 'Quantity must be a negative integer.'

    text = _clean_text(raw).replace(',', '').replace(' ', '')
    text = text.replace('−', '-').replace('–', '-')
    if text.startswith('(') and text.endswith(')') and text[1:-1]:
        text = '-' + text[1:-1]
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        return None, None, 'Quantity must be a negative integer.'
    if number != number.to_integral_value():
        return None, None, 'Quantity must be a negative integer.'
    file_quantity = int(number)
    if file_quantity >= 0:
        return None, file_quantity, 'Quantity must be a negative integer.'
    exclude_qty = -file_quantity
    if exclude_qty > MAX_EXCLUSION_QUANTITY:
        return None, file_quantity, 'Quantity is too large.'
    return exclude_qty, file_quantity, None


def _match_parsed_rows(parsed):
    order_ids = {row['order_id'] for row in parsed if row['order_id']}
    sku_keys = {row['sku'].upper() for row in parsed if row['sku']}
    orders = {
        order.id.upper(): order
        for order in Order.objects.filter(id__in=order_ids)
    }
    products_by_sku = {}
    if sku_keys:
        for product in Product.objects.annotate(sku_key=Upper('sku')).filter(sku_key__in=sku_keys):
            products_by_sku[product.sku_key] = product

    numeric_ids = [int(sku) for sku in sku_keys if sku.isdigit() and str(int(sku)) == sku]
    products_by_pk = {
        product.pk: product
        for product in Product.objects.filter(pk__in=numeric_ids)
    } if numeric_ids else {}

    line_totals = {}
    if orders:
        for row in (
            OrderItem.objects.filter(order_id__in=[order.id for order in orders.values()])
            .values('order_id', 'product_id')
            .annotate(total=Sum('quantity'))
        ):
            line_totals[(row['order_id'], row['product_id'])] = row['total'] or 0

    existing = {
        (order_id, product_id): quantity
        for order_id, product_id, quantity in SimpleReportExclusion.objects.filter(
            order_id__in=[order.id for order in orders.values()],
        ).values_list('order_id', 'product_id', 'quantity')
    }

    matched = []
    unmatched = []
    for row in parsed:
        enriched = _enrich_row(row, orders, products_by_sku, products_by_pk, line_totals, existing)
        if enriched['savable']:
            matched.append(enriched)
        else:
            unmatched.append(enriched)

    merged = _merge_savable_rows(matched, line_totals, existing)
    rows = merged + unmatched
    rows.sort(key=lambda row: row['row_numbers'][0])
    summary = {
        'row_count': len(rows),
        'savable_count': sum(1 for row in rows if row['savable']),
        'flagged_count': sum(1 for row in rows if not row['savable']),
    }
    return {'rows': rows, 'summary': summary}


def _enrich_row(row, orders, products_by_sku, products_by_pk, line_totals, existing):
    issues = list(row['issues'])
    order = orders.get(row['order_id']) if row['order_id'] else None
    if row['order_id'] and order is None and not any('order id' in issue for issue in issues):
        issues.append('Order not found.')

    product = _match_product(row['sku'], products_by_sku, products_by_pk) if row['sku'] else None
    if row['sku'] and product is None and not any(issue == 'SKU is required.' for issue in issues):
        issues.append('Product not found.')

    line_quantity = None
    if order is not None and product is not None:
        line_quantity = line_totals.get((order.id, product.id))
        if not line_quantity:
            issues.append('Product is not on this order.')
            line_quantity = 0

    savable = not issues and order is not None and product is not None and row['quantity']
    existing_quantity = None
    if order is not None and product is not None:
        existing_quantity = existing.get((order.id, product.id))

    return _preview_row(
        row_numbers=row['row_numbers'],
        reference=row['reference'],
        sku=row['sku'],
        order=order,
        extracted_order_id=row['order_id'],
        product=product,
        quantity=row['quantity'],
        file_quantity=row['file_quantity'],
        line_quantity=line_quantity,
        existing_quantity=existing_quantity,
        issues=issues,
        savable=savable,
    )


def _merge_savable_rows(rows, line_totals, existing):
    grouped = {}
    order = []
    for row in rows:
        key = (row['order_id'], row['product_id'])
        if key not in grouped:
            grouped[key] = row
            order.append(key)
            continue
        current = grouped[key]
        current['row_numbers'] = sorted(set(current['row_numbers'] + row['row_numbers']))
        current['quantity'] += row['quantity']
        if row['file_quantity'] is not None:
            current['file_quantity'] = (current['file_quantity'] or 0) + row['file_quantity']
        if row['reference']:
            parts = [part for part in current['reference'].split(', ') if part]
            if row['reference'] not in parts:
                current['reference'] = ', '.join(parts + [row['reference']])[:255]
    merged = []
    for key in order:
        row = grouped[key]
        line_quantity = line_totals.get(key)
        row['order_line_quantity'] = line_quantity
        row['existing_quantity'] = existing.get(key)
        if row['quantity'] > MAX_EXCLUSION_QUANTITY:
            row['savable'] = False
            row['issues'] = ['Quantity is too large.']
            row['warnings'] = []
            row['result'] = 'Quantity is too large.'
        else:
            row['warnings'] = _warnings(row['quantity'], line_quantity)
            row['result'] = _result_text(
                True,
                [],
                row['warnings'],
                row['quantity'],
                line_quantity,
                row['existing_quantity'],
            )
        merged.append(row)
    return merged


def _match_product(sku, products_by_sku, products_by_pk):
    key = sku.upper()
    product = products_by_sku.get(key)
    if product is not None:
        return product
    if key.isdigit() and str(int(key)) == key:
        return products_by_pk.get(int(key))
    return None


def _preview_row(
    *,
    row_numbers,
    reference,
    sku,
    order,
    extracted_order_id,
    product,
    quantity,
    file_quantity,
    line_quantity,
    existing_quantity,
    issues,
    savable,
):
    warnings = _warnings(quantity, line_quantity) if savable else []
    return {
        'row_numbers': row_numbers,
        'reference': reference,
        'order_id': order.id if order is not None else extracted_order_id,
        'order_found': order is not None,
        'customer_name': (order.customer_name or '').strip() if order is not None else '',
        'sku': sku,
        'product_id': product.id if product is not None else None,
        'product_sku': product.sku or '' if product is not None else '',
        'product_name': product.name if product is not None else '',
        'product_found': product is not None,
        'file_quantity': file_quantity,
        'quantity': quantity,
        'order_line_quantity': line_quantity if order is not None and product is not None else None,
        'existing_quantity': existing_quantity,
        'issues': issues,
        'warnings': warnings,
        'savable': savable,
        'result': _result_text(savable, issues, warnings, quantity, line_quantity, existing_quantity),
    }


def _warnings(quantity, line_quantity):
    if not quantity or line_quantity is None:
        return []
    if quantity > line_quantity:
        return [
            f'Excluded quantity is greater than the order line ({line_quantity}). The simple report will drop this line.'
        ]
    return []


def _result_text(savable, issues, warnings, quantity, line_quantity, existing_quantity):
    if not savable:
        return ' '.join(issues)
    parts = []
    if existing_quantity:
        parts.append(f'Replaces saved exclusion of {existing_quantity}.')
    if warnings:
        parts.extend(warnings)
    elif line_quantity is not None and quantity >= line_quantity:
        parts.append('Will drop this line from the simple report.')
    else:
        remaining = (line_quantity or 0) - (quantity or 0)
        parts.append(f'Will leave {remaining} on this line in the simple report.')
    return ' '.join(parts)


def _header_map(values):
    found = {}
    for index, value in enumerate(values):
        key = _normalize_header(value)
        if key in REFERENCE_HEADERS and 'reference' not in found:
            found['reference'] = index
        elif key in SKU_HEADERS and 'sku' not in found:
            found['sku'] = index
        elif key in QUANTITY_HEADERS and 'quantity' not in found:
            found['quantity'] = index
    if len(found) == 3:
        return found
    return None


def _normalize_header(value):
    text = _clean_text(value).lower()
    return re.sub(r'[^a-z0-9]+', ' ', text).strip()


def _cell_text(values, index):
    if index >= len(values):
        return ''
    return _clean_text(values[index])


def _row_is_blank(values):
    return all(_clean_text(value) == '' for value in values)


def save_confirmed_exclusions(raw_rows, user, source_filename):
    """
    Create or replace exclusions for rows the preview marked as matched.

    Rows whose order or product cannot be matched, or whose product is not
    on that order, are skipped. Returns created, updated, and skipped counts.
    """
    grouped, skipped = _group_confirm_rows(raw_rows)
    if not grouped:
        return {'created': 0, 'updated': 0, 'skipped': skipped}

    orders = {
        order.id: order
        for order in Order.objects.filter(id__in=[order_id for order_id, _ in grouped])
    }
    products = {
        product.id: product
        for product in Product.objects.filter(id__in=[product_id for _, product_id in grouped])
    }
    line_totals = {}
    if orders and products:
        for row in (
            OrderItem.objects.filter(order_id__in=orders, product_id__in=products)
            .values('order_id', 'product_id')
            .annotate(total=Sum('quantity'))
        ):
            line_totals[(row['order_id'], row['product_id'])] = row['total'] or 0

    created = 0
    updated = 0
    filename = _clean_text(source_filename)[:255]
    with transaction.atomic():
        for (order_id, product_id), payload in grouped.items():
            order = orders.get(order_id)
            product = products.get(product_id)
            if order is None or product is None or not line_totals.get((order_id, product_id)):
                skipped += 1
                continue
            obj, was_created = SimpleReportExclusion.objects.get_or_create(
                order=order,
                product=product,
                defaults={
                    'quantity': payload['quantity'],
                    'source_reference': payload['reference'],
                    'source_sku': payload['sku'],
                    'source_filename': filename,
                    'created_by': user if getattr(user, 'is_authenticated', False) else None,
                },
            )
            if was_created:
                created += 1
                continue
            obj.quantity = payload['quantity']
            obj.source_reference = payload['reference']
            obj.source_sku = payload['sku']
            obj.source_filename = filename
            obj.save(update_fields=[
                'quantity', 'source_reference', 'source_sku', 'source_filename', 'updated_at',
            ])
            updated += 1
    return {'created': created, 'updated': updated, 'skipped': skipped}


def _group_confirm_rows(raw_rows):
    grouped = {}
    skipped = 0
    if not isinstance(raw_rows, list):
        return grouped, skipped
    for raw in raw_rows:
        if not isinstance(raw, dict):
            skipped += 1
            continue
        order_id = _clean_text(raw.get('order_id')).upper()
        if not re.fullmatch(r'[A-Z0-9]{8}', order_id):
            skipped += 1
            continue
        try:
            product_id = int(raw.get('product_id'))
        except (TypeError, ValueError):
            skipped += 1
            continue
        quantity, error = parse_saved_quantity(raw.get('quantity'))
        if error:
            skipped += 1
            continue
        key = (order_id, product_id)
        if key in grouped:
            grouped[key]['quantity'] += quantity
        else:
            grouped[key] = {
                'quantity': quantity,
                'reference': _clean_text(raw.get('source_reference'))[:255],
                'sku': _clean_text(raw.get('source_sku'))[:100],
            }
    valid = {}
    for key, payload in grouped.items():
        if payload['quantity'] > MAX_EXCLUSION_QUANTITY:
            skipped += 1
            continue
        valid[key] = payload
    return valid, skipped


EXCLUSION_TRANSACTIONS_SHEET = 'Transactions'
EXCLUSION_SUMMARY_SHEET = 'Summary'
EXCLUSION_TRANSACTION_HEADERS = [
    'Order ID', 'Transaction Date', 'Customer Name', 'Product ID', 'Product Name',
    'Excluded Quantity', 'On Order',
]
EXCLUSION_SUMMARY_HEADERS = ['Product ID', 'Product Name', 'Year', 'Month', 'Quantity']
_EXCLUSION_HEADER_FILL = PatternFill(fill_type='solid', fgColor='F2F2F2')
_EXCLUSION_HEADER_FONT = Font(bold=True)
_EXCLUSION_DATE_FORMAT = 'DD/MM/YYYY'


def build_exclusion_workbook(rows):
    """
    Workbook of saved exclusions.

    Transactions lists each saved line. Summary totals the excluded quantity
    for each product in each month, using formulas over the Transactions sheet.
    """
    workbook = Workbook()
    transactions = workbook.active
    transactions.title = EXCLUSION_TRANSACTIONS_SHEET
    _write_exclusion_header(transactions, EXCLUSION_TRANSACTION_HEADERS)
    for offset, row in enumerate(rows):
        excel_row = 2 + offset
        transactions.cell(row=excel_row, column=1, value=row.get('order_id') or '')
        date_cell = transactions.cell(row=excel_row, column=2, value=None)
        transaction_date = row.get('transaction_date')
        if transaction_date is not None:
            date_cell.value = float(to_excel(datetime.combine(transaction_date, time.min)))
            date_cell.number_format = _EXCLUSION_DATE_FORMAT
        transactions.cell(row=excel_row, column=3, value=row.get('customer_name') or '')
        transactions.cell(row=excel_row, column=4, value=row.get('product_sku') or '')
        transactions.cell(row=excel_row, column=5, value=row.get('product_name') or '')
        quantity_cell = transactions.cell(row=excel_row, column=6, value=row.get('quantity') or 0)
        quantity_cell.number_format = '0'
        on_order_cell = transactions.cell(row=excel_row, column=7, value=row.get('order_line_quantity') or 0)
        on_order_cell.number_format = '0'
    _size_exclusion_columns(transactions, [16, 18, 28, 18, 36, 20, 14])

    summary = workbook.create_sheet(EXCLUSION_SUMMARY_SHEET)
    _write_exclusion_header(summary, EXCLUSION_SUMMARY_HEADERS)
    groups = _exclusion_summary_groups(rows)
    data_end = 1 + len(rows)
    for offset, (sku, name, year, month) in enumerate(groups):
        excel_row = 2 + offset
        summary.cell(row=excel_row, column=1, value=sku)
        summary.cell(row=excel_row, column=2, value=name)
        summary.cell(row=excel_row, column=3, value=year)
        summary.cell(row=excel_row, column=4, value=month)
        quantity = summary.cell(
            row=excel_row,
            column=5,
            value=_exclusion_summary_quantity_formula(excel_row, data_end),
        )
        quantity.number_format = '0'
    _size_exclusion_columns(summary, [18, 36, 12, 12, 14])

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _exclusion_summary_groups(rows):
    groups = []
    seen = set()
    for row in rows:
        transaction_date = row.get('transaction_date')
        if transaction_date is None:
            continue
        key = (
            row.get('product_sku') or '',
            row.get('product_name') or '',
            transaction_date.year,
            transaction_date.month,
        )
        if key in seen:
            continue
        seen.add(key)
        groups.append(key)
    groups.sort(key=lambda item: (item[2], item[3], item[0].casefold(), item[1].casefold()))
    return groups


def _exclusion_summary_quantity_formula(excel_row, data_end):
    quantity_range = f"'{EXCLUSION_TRANSACTIONS_SHEET}'!$F$2:$F${data_end}"
    sku_range = f"'{EXCLUSION_TRANSACTIONS_SHEET}'!$D$2:$D${data_end}"
    name_range = f"'{EXCLUSION_TRANSACTIONS_SHEET}'!$E$2:$E${data_end}"
    date_range = f"'{EXCLUSION_TRANSACTIONS_SHEET}'!$B$2:$B${data_end}"
    return (
        f'=SUMIFS({quantity_range},{sku_range},A{excel_row},{name_range},B{excel_row},'
        f'{date_range},">="&DATE(C{excel_row},D{excel_row},1),'
        f'{date_range},"<"&DATE(C{excel_row},D{excel_row}+1,1))'
    )


def _write_exclusion_header(sheet, headers):
    for col, header in enumerate(headers, start=1):
        cell = sheet.cell(row=1, column=col, value=header)
        cell.fill = _EXCLUSION_HEADER_FILL
        cell.font = _EXCLUSION_HEADER_FONT


def _size_exclusion_columns(sheet, widths):
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[sheet.cell(row=1, column=index).column_letter].width = width


def _clean_text(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, int):
        return str(value)
    return str(value).replace('\u00a0', ' ').strip()
