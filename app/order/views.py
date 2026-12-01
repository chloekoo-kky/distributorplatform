# distributorplatform/app/order/views.py
import csv
import io
from openpyxl import Workbook
from openpyxl.styles import PatternFill, Font, Alignment
from openpyxl.utils.datetime import to_excel
from django.shortcuts import render, redirect, get_object_or_404
from django.http import Http404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db import transaction, IntegrityError
from django.urls import reverse
from django.utils import timezone
from decimal import Decimal
from django.http import JsonResponse, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from django.core.paginator import Paginator
from django.contrib.admin.views.decorators import staff_member_required
from django.db.models import Q, Prefetch, Max, Sum, F, DecimalField, Count
from django.db.models.functions import Coalesce, TruncDate
from datetime import date, datetime, time
import json
import hashlib
import urllib.parse

from inventory.models import QuotationItem
from product.models import Product, Category
from product.product_search import product_name_search_q
from commission.models import CommissionLedger
from .invoice_amount_words import ringgit_amount_in_words
from .models import (
    Order,
    OrderItem,
    Customer,
    CustomerAddress,
    SalesInvoiceIssuer,
    CashBankReceiptEntry,
    AgentCommissionPaymentEntry,
    RevenueAdjustmentEntry,
    finance_entry_transaction_id,
)
from .forms import ManualOrderForm
from .export_exclusions import load_exclusion_remaining, take_export_quantity
from .finance_entry_import import (
    CASH_BANK_TYPE_EXPORT_LABELS,
    cash_bank_receipt_template_bytes,
    cash_received_transactions_export_bytes,
    commission_payment_template_bytes,
    parse_cash_bank_receipt_upload,
    parse_commission_payment_upload,
    parse_revenue_adjustment_upload,
    revenue_adjustment_template_bytes,
)
from core.models import SiteSetting, PaymentOption
from core.dates import format_display_date, format_display_datetime

ORDER_EXPORT_HEADERS = [
    'Order ID', 'Order Date', 'Salesteam', 'Customer Name', 'Product Name',
    'Product Base Cost', 'Platform Price', 'Actual Received (Unit)',
    'Quantity', 'Line Revenue', 'Profit',
    'Accumulated Line Revenue', 'Accumulated Profit',
]
ORDER_EXPORT_DATE_IDX = 1
ORDER_EXPORT_DATE_COL = 2  # 1-indexed Excel column
ORDER_EXPORT_DATE_NUMBER_FORMAT = 'DD/MM/YYYY'
ORDER_EXPORT_LINE_REVENUE_IDX = 9
ORDER_EXPORT_PROFIT_IDX = 10
MONTH_FILL_BLUE = PatternFill(fill_type='solid', fgColor='E6F2FF')
MONTH_FILL_WHITE = PatternFill(fill_type='solid', fgColor='FFFFFF')
HEADER_FILL_GRAY = PatternFill(fill_type='solid', fgColor='F2F2F2')
HEADER_FONT_BOLD = Font(bold=True)


def _line_discount_from_prices(platform_price, actual_unit_price, quantity):
    """Retail gap discount: max(0, platform − actual) × qty. Used when platform_price is set."""
    if platform_price is None or quantity <= 0:
        return Decimal('0.00')
    unit_disc = platform_price - actual_unit_price
    if unit_disc <= 0:
        return Decimal('0.00')
    return unit_disc * quantity


def _parse_order_item_prices(row, product):
    """Parse actual/platform unit prices from a payload row."""
    try:
        actual_unit_price = Decimal(str(row.get('actual_unit_price') or row.get('unit_price') or 0))
    except Exception:
        actual_unit_price = product.selling_price or Decimal('0.00')
    if actual_unit_price < 0:
        actual_unit_price = Decimal('0.00')

    platform_price = None
    raw_platform = row.get('platform_price')
    if raw_platform not in (None, ''):
        try:
            platform_price = Decimal(str(raw_platform))
        except Exception:
            platform_price = None
        if platform_price is not None and platform_price < 0:
            platform_price = None
    if platform_price is None and product.selling_price is not None:
        platform_price = product.selling_price

    quantity = int(row.get('quantity') or 0)
    discount_amount = _line_discount_from_prices(platform_price, actual_unit_price, quantity)
    return actual_unit_price, platform_price, discount_amount


def _logical_order_date(order):
    return order.transaction_date or (order.created_at.date() if order.created_at else None)


def _title_case_received_from(value):
    s = (value or '').strip()
    if not s:
        return s
    return ' '.join(part.capitalize() for part in s.split())


def _customer_display_label(company_name=None, customer_name=None, fallback=''):
    """Prefer company name; when both exist show 'Company - Customer'."""
    company = (company_name or '').strip()
    name = (customer_name or '').strip()
    if company and name:
        return f'{company} - {name}'
    if company:
        return company
    if name:
        return name
    return (fallback or '').strip()


def _order_customer_display(order):
    """Customer label for manage-order cards/lists."""
    return _customer_display_label(
        getattr(order, 'company_name', None),
        getattr(order, 'customer_name', None),
        fallback=order.agent.username if getattr(order, 'agent_id', None) else '',
    )


def _order_customer_label_from_parts(company_name=None, customer_name=None, agent_username=None):
    """Same identity used in breakdowns and the exclude-customers filter."""
    return _customer_display_label(
        company_name,
        customer_name,
        fallback=(agent_username or '').strip(),
    ) or 'Unknown'


def _parse_exclude_customer_labels(request):
    """Read exclude_customer / exclude_customers query params as a list of labels."""
    labels = []
    for raw in request.GET.getlist('exclude_customer'):
        cleaned = (raw or '').strip()
        if cleaned:
            labels.append(cleaned)
    combined = (request.GET.get('exclude_customers') or '').strip()
    if combined:
        for part in combined.split(','):
            cleaned = part.strip()
            if cleaned:
                labels.append(cleaned)
    # Preserve order, drop duplicates (case-insensitive)
    seen = set()
    unique = []
    for label in labels:
        key = label.casefold()
        if key in seen:
            continue
        seen.add(key)
        unique.append(label)
    return unique


def _exclude_orders_by_customer_labels(qs, labels):
    """Drop orders whose display customer label is in labels (case-insensitive)."""
    if not labels:
        return qs
    wanted = {label.casefold() for label in labels if label}
    if not wanted:
        return qs

    exclude_ids = []
    for row in qs.values('id', 'company_name', 'customer_name', 'agent__username').iterator(chunk_size=500):
        label = _order_customer_label_from_parts(
            row.get('company_name'),
            row.get('customer_name'),
            row.get('agent__username'),
        ).casefold()
        if label in wanted:
            exclude_ids.append(row['id'])
    if not exclude_ids:
        return qs
    return qs.exclude(id__in=exclude_ids)


def _parse_optional_iso_date(value):
    raw = (value or '').strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, '%Y-%m-%d').date()
    except ValueError:
        return None


def _parse_dashboard_filters(request):
    """Order Management toolbar filters shared by stats, cash, and pending figures."""
    try:
        month = int(request.GET.get('month', 0) or 0)
        year = int(request.GET.get('year', 0) or 0)
    except (TypeError, ValueError):
        month = 0
        year = 0
    return {
        'month': month,
        'year': year,
        'start_date': _parse_optional_iso_date(request.GET.get('start_date')),
        'end_date': _parse_optional_iso_date(request.GET.get('end_date')),
        'search': (request.GET.get('search') or '').strip(),
        'agent': (request.GET.get('agent') or '').strip(),
        'status': (request.GET.get('status') or '').strip(),
        'exclude_customers': _parse_exclude_customer_labels(request),
    }


def _apply_calendar_date_filter(qs, field_name, start_date=None, end_date=None, month=0, year=0):
    """Filter a date field. An explicit range wins over month/year; month 0 is all periods."""
    if start_date:
        qs = qs.filter(**{f'{field_name}__gte': start_date})
    if end_date:
        qs = qs.filter(**{f'{field_name}__lte': end_date})
    if not (start_date or end_date) and month and year:
        qs = qs.filter(**{f'{field_name}__year': year, f'{field_name}__month': month})
    return qs


def _apply_order_period_filters(qs, start_date=None, end_date=None, month=0, year=0):
    """Logical order date: transaction_date when set, otherwise created_at."""
    if start_date:
        qs = qs.filter(
            Q(transaction_date__gte=start_date)
            |
            Q(transaction_date__isnull=True, created_at__date__gte=start_date)
        )
    if end_date:
        qs = qs.filter(
            Q(transaction_date__lte=end_date)
            |
            Q(transaction_date__isnull=True, created_at__date__lte=end_date)
        )
    if not (start_date or end_date) and month and year:
        qs = qs.filter(
            Q(transaction_date__year=year, transaction_date__month=month)
            |
            Q(transaction_date__isnull=True, created_at__year=year, created_at__month=month)
        )
    return qs


def _exclude_rows_by_label_field(qs, field_name, labels):
    """Drop rows whose text field matches a customer label (case-insensitive)."""
    if not labels:
        return qs
    wanted = {label.casefold() for label in labels if label}
    if not wanted:
        return qs
    exclude_ids = [
        pk for pk, raw in qs.values_list('id', field_name)
        if _title_case_received_from(raw or '').casefold() in wanted
        or (raw or '').strip().casefold() in wanted
    ]
    if not exclude_ids:
        return qs
    return qs.exclude(id__in=exclude_ids)


def _distinct_order_customer_labels():
    """Sorted unique customer labels from all orders (for exclude filter options)."""
    labels = set()
    for row in Order.objects.values('company_name', 'customer_name', 'agent__username').iterator(chunk_size=500):
        labels.add(
            _order_customer_label_from_parts(
                row.get('company_name'),
                row.get('customer_name'),
                row.get('agent__username'),
            )
        )
    return sorted(labels, key=lambda s: s.casefold())


def _cash_bank_receipt_export_rows(receipts_qs):
    """Build export row dicts for CashBankReceiptEntry (same columns as order item rows)."""
    type_labels = {
        CashBankReceiptEntry.PaymentType.CASH: 'Cash received',
        CashBankReceiptEntry.PaymentType.BANK: 'Bank transfer',
        CashBankReceiptEntry.PaymentType.LOAN: 'Loan repayment',
    }
    rows = []
    for rec in receipts_qs.select_related('recorded_by', 'collected_by'):
        product_label = type_labels.get(rec.payment_type, rec.get_payment_type_display())
        if rec.collected_by_id:
            salesteam = rec.collected_by.username
        elif rec.recorded_by_id:
            salesteam = rec.recorded_by.username
        else:
            salesteam = ''
        d = rec.transaction_date
        month_key = d.strftime('%Y-%m')
        amt = rec.amount
        rows.append({
            'month_key': month_key,
            'sort_date': d,
            'values': [
                rec.transaction_id or finance_entry_transaction_id('CB', rec.pk),
                d,
                salesteam,
                _title_case_received_from(rec.received_from),
                product_label,
                '',
                '',
                '',
                '',
                -float(amt),
                0.0,
            ],
        })
    return rows


def _revenue_adjustment_export_rows(adjustments_qs):
    """Build export row dicts for RevenueAdjustmentEntry (positive Line Revenue)."""
    type_labels = {
        RevenueAdjustmentEntry.AdjustmentType.COMMISSION_RELEASED: 'Commission released',
        RevenueAdjustmentEntry.AdjustmentType.LOAN_INTEREST: 'Interest of loan',
    }
    rows = []
    for adj in adjustments_qs.select_related('recorded_by', 'agent'):
        product_label = type_labels.get(adj.adjustment_type, adj.get_adjustment_type_display())
        if adj.agent_id:
            salesteam = adj.agent.username
        elif adj.recorded_by_id:
            salesteam = adj.recorded_by.username
        else:
            salesteam = ''
        d = adj.transaction_date
        month_key = d.strftime('%Y-%m')
        amt = adj.amount
        rows.append({
            'month_key': month_key,
            'sort_date': d,
            'values': [
                adj.transaction_id or finance_entry_transaction_id('RA', adj.pk),
                d,
                salesteam,
                adj.reference.strip(),
                product_label,
                '',
                '',
                '',
                '',
                float(amt),
                0.0,
            ],
        })
    return rows


def _agent_commission_payment_export_rows(payments_qs):
    """Build export row dicts for AgentCommissionPaymentEntry (negative profit)."""
    rows = []
    for pay in payments_qs.select_related('recorded_by'):
        salesteam = pay.recorded_by.username if pay.recorded_by_id else ''
        d = pay.payment_date
        month_key = d.strftime('%Y-%m')
        amt = pay.amount
        rows.append({
            'month_key': month_key,
            'sort_date': d,
            'values': [
                pay.transaction_id or finance_entry_transaction_id('CP', pay.pk),
                d,
                salesteam,
                pay.paid_to.strip(),
                'Commission paid',
                '',
                '',
                '',
                '',
                -float(amt),
                -float(amt),
            ],
        })
    return rows


def _export_row_line_revenue_sign_bucket(row):
    """Within a date, positive/zero line revenue sorts before negative."""
    try:
        line_revenue = float(row['values'][ORDER_EXPORT_LINE_REVENUE_IDX])
    except (TypeError, ValueError, IndexError):
        return 1
    if line_revenue < 0:
        return 2
    return 0


def _coerce_export_date(value):
    """Normalize export date values to datetime.date (or None)."""
    if value is None or value == '':
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        for fmt in ('%Y-%m-%d', '%d/%m/%Y'):
            try:
                return datetime.strptime(s[:10], fmt).date()
            except ValueError:
                continue
    return None


def _export_row_sort_date(row):
    """Chronological date for export sorting (oldest → newest)."""
    coerced = _coerce_export_date(row.get('sort_date'))
    if coerced is not None:
        return coerced
    try:
        return _coerce_export_date(row['values'][ORDER_EXPORT_DATE_IDX]) or date.min
    except (KeyError, IndexError, TypeError):
        return date.min


def _export_row_sort_key(row):
    v = row['values']
    return (_export_row_sort_date(row), _export_row_line_revenue_sign_bucket(row), str(v[0]))


def _merge_sorted_export_rows(*row_lists):
    combined = []
    for rows in row_lists:
        combined.extend(rows)
    combined.sort(key=_export_row_sort_key)
    return combined


def _excel_response_for_order_rows(filename, rows):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Orders'
    ws.append(ORDER_EXPORT_HEADERS)
    for col in range(1, len(ORDER_EXPORT_HEADERS) + 1):
        header_cell = ws.cell(row=1, column=col)
        header_cell.fill = HEADER_FILL_GRAY
        header_cell.font = HEADER_FONT_BOLD

    prev_month = None
    use_blue = True
    acc_line_revenue = Decimal('0')
    acc_profit = Decimal('0')
    for row in rows:
        month_key = row.get('month_key')
        if prev_month is not None and month_key != prev_month:
            use_blue = not use_blue
        fill = MONTH_FILL_BLUE if use_blue else MONTH_FILL_WHITE

        values = list(row['values'])
        excel_date = _coerce_export_date(row.get('sort_date'))
        if excel_date is None and len(values) > ORDER_EXPORT_DATE_IDX:
            excel_date = _coerce_export_date(values[ORDER_EXPORT_DATE_IDX])
        # Avoid writing date strings via append; set a real Excel date on the cell below.
        if len(values) > ORDER_EXPORT_DATE_IDX:
            values[ORDER_EXPORT_DATE_IDX] = None

        line_rev_raw = values[ORDER_EXPORT_LINE_REVENUE_IDX]
        profit_raw = values[ORDER_EXPORT_PROFIT_IDX]
        if line_rev_raw != '' and line_rev_raw is not None:
            acc_line_revenue += Decimal(str(line_rev_raw))
        if profit_raw != '' and profit_raw is not None:
            acc_profit += Decimal(str(profit_raw))

        output_values = values + [float(acc_line_revenue), float(acc_profit)]
        ws.append(output_values)
        current_row = ws.max_row
        for col in range(1, len(ORDER_EXPORT_HEADERS) + 1):
            ws.cell(row=current_row, column=col).fill = fill

        date_cell = ws.cell(row=current_row, column=ORDER_EXPORT_DATE_COL)
        if excel_date is not None:
            # Write Excel date serial (float) so Excel always treats column B as a real date,
            # not a left-aligned text string like "dd/mm/yyyy".
            date_cell.value = float(to_excel(datetime.combine(excel_date, time.min)))
            date_cell.number_format = ORDER_EXPORT_DATE_NUMBER_FORMAT
            date_cell.alignment = Alignment(horizontal='right')

        prev_month = month_key

    ws.column_dimensions['B'].number_format = ORDER_EXPORT_DATE_NUMBER_FORMAT

    # Auto-fit column widths based on max content length (with a small cap).
    for col in ws.columns:
        max_len = 0
        col_letter = col[0].column_letter
        for cell in col:
            if col_letter == 'B' and cell.value is not None and cell.number_format == ORDER_EXPORT_DATE_NUMBER_FORMAT:
                max_len = max(max_len, 10)
                continue
            value = '' if cell.value is None else str(cell.value)
            if len(value) > max_len:
                max_len = len(value)
        ws.column_dimensions[col_letter].width = min(max(max_len + 2, 10), 48)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


SIMPLE_SALE_HEADERS = [
    'Order ID', 'Order Date', 'Customer Name', 'Product ID', 'Product Name',
    'Price', 'Quantity', 'Line Revenue (MYR)', 'Line Revenue (USD)',
]
SIMPLE_SALE_SHEET_NAME = 'Sale Transactions'
SIMPLE_SALE_MONTHLY_SHEET_NAME = 'Monthly Sales'
SIMPLE_SALE_PRODUCT_SHEET_NAME = 'Product Sales'
SIMPLE_SALE_MONTHLY_HEADERS = ['Year', 'Month', 'Revenue (USD)']
SIMPLE_SALE_PRODUCT_HEADERS = [
    'Product ID', 'Product Name', 'Year', 'Month', 'Quantity', 'Revenue (USD)',
]


def _parse_positive_decimal(raw):
    try:
        value = Decimal(str(raw).strip())
    except Exception:
        return None
    if value <= 0:
        return None
    return value


def _write_simple_sale_header_row(ws, headers, row_index=1):
    for col, header in enumerate(headers, start=1):
        cell = ws.cell(row=row_index, column=col, value=header)
        cell.fill = HEADER_FILL_GRAY
        cell.font = HEADER_FONT_BOLD


def _write_simple_sale_summary_sheets(wb, rows):
    """Monthly and product totals. USD amounts sum the live line formulas."""
    data_start = 4
    data_end = data_start + len(rows) - 1
    usd_range = f"'{SIMPLE_SALE_SHEET_NAME}'!$I${data_start}:$I${data_end}"
    qty_range = f"'{SIMPLE_SALE_SHEET_NAME}'!$G${data_start}:$G${data_end}"
    date_range = f"'{SIMPLE_SALE_SHEET_NAME}'!$B${data_start}:$B${data_end}"
    sku_range = f"'{SIMPLE_SALE_SHEET_NAME}'!$D${data_start}:$D${data_end}"
    name_range = f"'{SIMPLE_SALE_SHEET_NAME}'!$E${data_start}:$E${data_end}"

    monthly = wb.create_sheet(SIMPLE_SALE_MONTHLY_SHEET_NAME)
    _write_simple_sale_header_row(monthly, SIMPLE_SALE_MONTHLY_HEADERS)
    months = []
    seen_months = set()
    for row in rows:
        excel_date = _coerce_export_date(row.get('sort_date'))
        if excel_date is None:
            continue
        key = (excel_date.year, excel_date.month)
        if key not in seen_months:
            seen_months.add(key)
            months.append(key)
    months.sort()
    for offset, (year, month) in enumerate(months):
        excel_row = 2 + offset
        monthly.cell(row=excel_row, column=1, value=year)
        monthly.cell(row=excel_row, column=2, value=month)
        if rows:
            formula = (
                f'=SUMIFS({usd_range},{date_range},">="&DATE(A{excel_row},B{excel_row},1),'
                f'{date_range},"<"&DATE(A{excel_row},B{excel_row}+1,1))'
            )
            revenue = monthly.cell(row=excel_row, column=3, value=formula)
            revenue.number_format = '0.00'
    monthly.column_dimensions['A'].width = 12
    monthly.column_dimensions['B'].width = 12
    monthly.column_dimensions['C'].width = 18

    products_sheet = wb.create_sheet(SIMPLE_SALE_PRODUCT_SHEET_NAME)
    _write_simple_sale_header_row(products_sheet, SIMPLE_SALE_PRODUCT_HEADERS)
    products = []
    seen_products = set()
    for row in rows:
        excel_date = _coerce_export_date(row.get('sort_date'))
        if excel_date is None:
            continue
        key = (row.get('sku') or '', row.get('product') or '', excel_date.year, excel_date.month)
        if key not in seen_products:
            seen_products.add(key)
            products.append(key)
    products.sort(key=lambda item: (item[0].casefold(), item[1].casefold(), item[2], item[3]))
    for offset, (sku, name, year, month) in enumerate(products):
        excel_row = 2 + offset
        products_sheet.cell(row=excel_row, column=1, value=sku)
        products_sheet.cell(row=excel_row, column=2, value=name)
        products_sheet.cell(row=excel_row, column=3, value=year)
        products_sheet.cell(row=excel_row, column=4, value=month)
        if rows:
            month_match = (
                f'{date_range},">="&DATE(C{excel_row},D{excel_row},1),'
                f'{date_range},"<"&DATE(C{excel_row},D{excel_row}+1,1)'
            )
            product_match = f'{sku_range},A{excel_row},{name_range},B{excel_row}'
            quantity = products_sheet.cell(
                row=excel_row,
                column=5,
                value=f'=SUMIFS({qty_range},{product_match},{month_match})',
            )
            quantity.number_format = '0'
            revenue = products_sheet.cell(
                row=excel_row,
                column=6,
                value=f'=SUMIFS({usd_range},{product_match},{month_match})',
            )
            revenue.number_format = '0.00'
    products_sheet.column_dimensions['A'].width = 18
    products_sheet.column_dimensions['B'].width = 36
    products_sheet.column_dimensions['C'].width = 12
    products_sheet.column_dimensions['D'].width = 12
    products_sheet.column_dimensions['E'].width = 14
    products_sheet.column_dimensions['F'].width = 18


def _excel_response_for_simple_sale_rows(filename, rows, usd_rate):
    """Sales-only statement: reference price, live MYR and USD formulas."""
    wb = Workbook()
    ws = wb.active
    ws.title = SIMPLE_SALE_SHEET_NAME

    ws['A1'] = 'Convert rate (MYR per 1 USD)'
    ws['A1'].font = HEADER_FONT_BOLD
    rate_cell = ws['B1']
    rate_cell.value = float(usd_rate)
    rate_cell.number_format = '0.0000'

    header_row = 3
    for col, header in enumerate(SIMPLE_SALE_HEADERS, start=1):
        cell = ws.cell(row=header_row, column=col, value=header)
        cell.fill = HEADER_FILL_GRAY
        cell.font = HEADER_FONT_BOLD

    prev_month = None
    use_blue = True
    for offset, row in enumerate(rows):
        excel_row = header_row + 1 + offset
        month_key = row.get('month_key')
        if prev_month is not None and month_key != prev_month:
            use_blue = not use_blue
        fill = MONTH_FILL_BLUE if use_blue else MONTH_FILL_WHITE

        ws.cell(row=excel_row, column=1, value=row['order_id'])
        date_cell = ws.cell(row=excel_row, column=2, value=None)
        excel_date = _coerce_export_date(row.get('sort_date'))
        if excel_date is not None:
            date_cell.value = float(to_excel(datetime.combine(excel_date, time.min)))
            date_cell.number_format = ORDER_EXPORT_DATE_NUMBER_FORMAT
            date_cell.alignment = Alignment(horizontal='right')
        ws.cell(row=excel_row, column=3, value=row['customer'])
        ws.cell(row=excel_row, column=4, value=row['sku'])
        ws.cell(row=excel_row, column=5, value=row['product'])

        price_cell = ws.cell(row=excel_row, column=6, value=row['price'])
        if row['price'] is not None:
            price_cell.number_format = '0.00'
        qty_cell = ws.cell(row=excel_row, column=7, value=row['quantity'])
        qty_cell.number_format = '0'

        myr_cell = ws.cell(row=excel_row, column=8, value=f'=F{excel_row}*G{excel_row}')
        myr_cell.number_format = '0.00'
        usd_cell = ws.cell(row=excel_row, column=9, value=f'=IF($B$1=0,"",H{excel_row}/$B$1)')
        usd_cell.number_format = '0.00'

        for col in range(1, len(SIMPLE_SALE_HEADERS) + 1):
            ws.cell(row=excel_row, column=col).fill = fill
        prev_month = month_key

    _write_simple_sale_summary_sheets(wb, rows)

    for col in ws.columns:
        max_len = 0
        col_letter = col[0].column_letter
        for cell in col:
            if cell.number_format == ORDER_EXPORT_DATE_NUMBER_FORMAT and cell.value is not None:
                max_len = max(max_len, 10)
                continue
            value = '' if cell.value is None else str(cell.value)
            if len(value) > max_len:
                max_len = len(value)
        ws.column_dimensions[col_letter].width = min(max(max_len + 2, 12), 48)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def _excel_attachment_response(content_bytes, filename):
    response = HttpResponse(
        content_bytes,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def _read_uploaded_xlsx(request):
    upload = request.FILES.get('file')
    if not upload:
        return None, JsonResponse({'success': False, 'error': 'file is required'}, status=400)
    name = (upload.name or '').lower()
    if not name.endswith('.xlsx'):
        return None, JsonResponse({'success': False, 'error': 'Upload an .xlsx Excel file.'}, status=400)
    try:
        return upload.read(), None
    except Exception:
        return None, JsonResponse({'success': False, 'error': 'Could not read uploaded file.'}, status=400)


def salesperson_required(view_func):
    """
    Allow only superusers or users in sales-related groups
    (e.g. 'Salesperson' or 'salesteam').
    """
    @login_required
    def _wrapped(request, *args, **kwargs):
        if request.user.is_superuser:
            return view_func(request, *args, **kwargs)
        if request.user.user_groups.filter(
            Q(name__iexact='Salesperson') | Q(name__iexact='salesteam')
        ).exists():
            return view_func(request, *args, **kwargs)
        messages.error(request, 'You do not have permission to access Manual Order Entry.')
        return redirect(reverse('core:manage_dashboard'))
    return _wrapped


def agent_required(view_func):
    """
    Decorator to ensure the user is logged in.
    """
    @login_required
    def _wrapped_view(request, *args, **kwargs):
        return view_func(request, *args, **kwargs)
    return _wrapped_view


@staff_member_required
def export_customers_from_orders(request):
    """
    Export implicit customers derived from orders as CSV.
    Group by (customer_name, customer_phone, customer_email, shipping_address).
    """
    # Only staff should hit this view by decorator; keep logic simple.
    # Collect unique customer signatures
    seen = {}
    qs = Order.objects.all().order_by('created_at')
    for o in qs.iterator():
        name = (o.customer_name or '').strip()
        phone = (o.customer_phone or '').strip()
        # You don't currently store email on Order; keep placeholder for future
        email = ''
        address = (o.shipping_address or '').strip()
        if not (name or phone or address):
            continue
        key = (name.lower(), phone, email.lower(), address)
        if key not in seen:
            seen[key] = {
                'name': name,
                'phone': phone,
                'email': email,
                'address': address,
                'notes': 'Imported from orders',
            }

    # Stream CSV
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="customers_from_orders.csv"'
    writer = csv.writer(response)
    writer.writerow(['name', 'phone', 'email', 'address', 'notes'])
    for row in seen.values():
        writer.writerow([row['name'], row['phone'], row['email'], row['address'], row['notes']])
    return response


@agent_required
def place_order_view(request):
    """
    Displays the main "Place Order" interface.
    Accessible by any logged-in user (Customer or Agent).
    """
    allowed_categories = Category.objects.filter(
        user_groups__users=request.user
    )

    products_query = Product.objects.filter(
        categories__in=allowed_categories
    ).select_related('featured_image').prefetch_related(
        Prefetch(
            'quotationitem_set',
            queryset=QuotationItem.objects.select_related('quotation')
                                          .prefetch_related('quotation__items')
                                          .order_by('-quotation__date_quoted'),
            to_attr='latest_quotation_items'
        ),
        'price_tiers',
    ).distinct().order_by('name')

    # --- 1. Determine Agent Status ---
    # User is an 'Agent' ONLY if they belong to a group with > 0% commission.
    max_commission_data = request.user.user_groups.aggregate(Max('commission_percentage'))
    agent_commission_percent = max_commission_data['commission_percentage__max'] or Decimal('0.00')
    is_agent = agent_commission_percent > 0

    product_list_json = []
    for p in products_query:
        selling_price = p.selling_price
        base_cost = p.base_cost

        if selling_price is not None:
            # Price tiers for tiered pricing (min_quantity -> price per unit)
            price_tiers = [{'min_quantity': t.min_quantity, 'price': float(t.price)} for t in p.price_tiers.all()]
            price_tiers.sort(key=lambda x: -x['min_quantity'])  # highest min_quantity first

            item_data = {
                'id': p.id,
                'name': p.name,
                'sku': p.sku or '-',
                'selling_price': float(selling_price),
                'price_tiers': price_tiers,
                'img_url': p.featured_image.image.url if p.featured_image else None,
                'commission': 0.00,  # Default for customers
            }

            if is_agent:
                # --- 2. Calculate Agent's Commission (per unit at base price) ---
                commission_value = Decimal('0.00')
                if p.profit_margin is not None:
                    profit_base = selling_price * (p.profit_margin / Decimal('100.00'))
                elif base_cost is not None:
                    profit_base = selling_price - base_cost
                else:
                    profit_base = Decimal('0.00')
                if profit_base > 0:
                    commission_value = profit_base * (agent_commission_percent / Decimal('100.00'))
                item_data['commission'] = float(commission_value)

            product_list_json.append(item_data)

    context = {
        'products_json': product_list_json,
        'is_agent': is_agent,
    }
    return render(request, 'order/place_order.html', context)


@login_required
@transaction.atomic
def api_submit_order(request):
    """
    API endpoint to receive the cart data and create an order.
    """
    if request.method != 'POST' or not request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=400)

    try:
        data = json.loads(request.body)
        cart_items = data.get('cart', [])

        if not cart_items:
            return JsonResponse({'success': False, 'error': 'Your cart is empty.'}, status=400)

        # 1. Create the parent Order
        new_order = Order.objects.create(
            agent=request.user,
            status=Order.OrderStatus.PENDING
        )

        items_to_create = []
        product_ids = [item.get('id') for item in cart_items]

        # 2. Re-fetch products to get current prices (Security)
        products_in_cart = Product.objects.filter(id__in=product_ids).prefetch_related(
             Prefetch(
                'quotationitem_set',
                queryset=QuotationItem.objects.select_related('quotation')
                                              .prefetch_related('quotation__items')
                                              .order_by('-quotation__date_quoted'),
                to_attr='latest_quotation_items'
            ),
             'price_tiers',
        )

        product_map = {p.id: p for p in products_in_cart}

        # 3. Validate cart
        for item in cart_items:
            product_id = item.get('id')
            quantity = int(item.get('quantity', 0))

            if quantity <= 0: continue

            if product_id not in product_map:
                raise IntegrityError(f"Product {product_id} unavailable.")

            product = product_map[product_id]

            unit_price = product.get_price_for_quantity(quantity)
            if unit_price is None:
                raise IntegrityError(f"Product {product.name} has no selling price.")

            landed_cost = product.base_cost if product.base_cost is not None else Decimal('0.00')

            items_to_create.append(
                OrderItem(
                    order=new_order,
                    product=product,
                    quantity=quantity,
                    selling_price=unit_price,
                    landed_cost=landed_cost
                )
            )

        if not items_to_create:
            raise IntegrityError("No valid items were found in the cart.")

        for item in items_to_create:
            item.save()

        success_url = reverse('order:order_success', kwargs={'order_id': new_order.id})
        return JsonResponse({'success': True, 'redirect_url': success_url})

    except IntegrityError as e:
        transaction.set_rollback(True)
        return JsonResponse({'success': False, 'error': f'Order processing failed: {e}'}, status=400)
    except Exception as e:
        transaction.set_rollback(True)
        return JsonResponse({'success': False, 'error': f'An unexpected error occurred: {e}'}, status=500)


# --- Manual Order Entry (Salesperson) ---

@salesperson_required
def create_manual_order_view(request):
    """Manual order entry: form for sales channel + customer details; product selection with custom unit_price."""
    form = ManualOrderForm()
    context = {
        'form': form,
        'sales_channel_choices': Order.SalesChannel.choices,
    }
    return render(request, 'order/create_manual_order.html', context)


@salesperson_required
def api_manual_order_products(request):
    """GET: list products for manual order (id, name, sku, default selling_price, base_cost)."""
    if request.method != 'GET':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    allowed_categories = Category.objects.filter(user_groups__users=request.user)
    if request.user.is_superuser or not allowed_categories.exists():
        products_query = Product.objects.all()
    else:
        products_query = Product.objects.filter(categories__in=allowed_categories)
    products_query = products_query.prefetch_related('price_tiers').distinct().order_by('name')
    product_list = []
    for p in products_query:
        product_list.append({
            'id': p.id,
            'name': p.name,
            'alias_name': p.alias_name or '',
            'display_name': p.order_display_name,
            'sku': p.sku or '-',
            'selling_price': str(p.selling_price) if p.selling_price is not None else None,
            'base_cost': str(p.base_cost) if p.base_cost is not None else '0.00',
            'price_tiers': p.price_tiers_payload(),
        })
    return JsonResponse({'success': True, 'products': product_list})


@salesperson_required
def api_customer_search(request):
    """GET: search customers by name/company/phone/email for manual order picker. ?q=..."""
    if request.method != 'GET':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    q = (request.GET.get('q') or '').strip()[:100]
    customers = Customer.objects.all().order_by('name')
    if q:
        customers = customers.filter(
            Q(name__icontains=q) |
            Q(company_name__icontains=q) |
            Q(phone__icontains=q) |
            Q(email__icontains=q) |
            Q(address__icontains=q) |
            Q(orders__company_name__icontains=q)
        ).distinct()[:15]
    else:
        customers = customers[:20]
    items = [
        {
            'id': c.id,
            'name': c.name or '',
            'company_name': c.company_name or '',
            'phone': c.phone or '',
            'email': c.email or '',
            'address': c.address or '',
        }
        for c in customers
    ]
    return JsonResponse({'success': True, 'customers': items})


@staff_member_required
def manage_customers_dashboard(request):
    """Manage Customers page: list, add, edit, delete central customer records. Uses manage tools sidebar."""
    return render(request, 'order/manage_customers.html', {
        'title': 'Manage Customers',
        'is_subpage': True,
    })


@staff_member_required
def api_customers_list(request):
    """GET: paginated list of customers for manage page. ?page=1&search=..."""
    if request.method != 'GET':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    search = (request.GET.get('search') or '').strip()[:100]
    qs = Customer.objects.all().order_by('name')
    if search:
        qs = qs.filter(
            Q(name__icontains=search) |
            Q(company_name__icontains=search) |
            Q(phone__icontains=search) |
            Q(email__icontains=search)
        )
    paginator = Paginator(qs, 25)
    page_num = request.GET.get('page', '1')
    try:
        page = paginator.page(int(page_num))
    except (ValueError, TypeError):
        page = paginator.page(1)
    items = [
        {
            'id': c.id,
            'name': c.name or '',
            'company_name': c.company_name or '',
            'phone': c.phone or '',
            'email': c.email or '',
            'address': (c.address or '')[:80] + ('...' if c.address and len(c.address) > 80 else ''),
            'notes': (c.notes or '')[:80] + ('...' if c.notes and len(c.notes) > 80 else ''),
            'created_at': format_display_datetime(c.created_at),
            'order_count': c.orders.count(),
        }
        for c in page.object_list
    ]
    return JsonResponse({
        'success': True,
        'items': items,
        'page': page.number,
        'total_pages': paginator.num_pages,
        'total_count': paginator.count,
    })


@staff_member_required
@transaction.atomic
def api_customer_create(request):
    """POST: create a new customer. JSON: name, phone?, email?, address?, notes?"""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
    name = (data.get('name') or '').strip()
    if not name:
        return JsonResponse({'success': False, 'error': 'Name is required.'}, status=400)
    customer = Customer.objects.create(
        name=name,
        company_name=(data.get('company_name') or '').strip() or None,
        phone=(data.get('phone') or '').strip() or None,
        email=(data.get('email') or '').strip() or None,
        address=(data.get('address') or '').strip() or None,
        notes=(data.get('notes') or '').strip() or None,
    )
    return JsonResponse({
        'success': True,
        'customer': {
            'id': customer.id,
            'name': customer.name,
            'company_name': customer.company_name or '',
            'phone': customer.phone or '',
            'email': customer.email or '',
            'address': customer.address or '',
            'notes': customer.notes or '',
        },
    })


@staff_member_required
@transaction.atomic
def api_customer_update(request, customer_id):
    """POST: update customer. JSON: name?, phone?, email?, address?, notes?"""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    customer = get_object_or_404(Customer, id=customer_id)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
    if data.get('name') is not None:
        name = (data.get('name') or '').strip()
        if not name:
            return JsonResponse({'success': False, 'error': 'Name cannot be empty.'}, status=400)
        customer.name = name
    if 'company_name' in data:
        customer.company_name = (data.get('company_name') or '').strip() or None
    if 'phone' in data:
        customer.phone = (data.get('phone') or '').strip() or None
    if 'email' in data:
        customer.email = (data.get('email') or '').strip() or None
    if 'address' in data:
        customer.address = (data.get('address') or '').strip() or None
    if 'notes' in data:
        customer.notes = (data.get('notes') or '').strip() or None
    customer.save()
    return JsonResponse({
        'success': True,
        'customer': {
            'id': customer.id,
            'name': customer.name,
            'company_name': customer.company_name or '',
            'phone': customer.phone or '',
            'email': customer.email or '',
            'address': customer.address or '',
            'notes': customer.notes or '',
        },
    })


def _sales_invoice_issuer_dict(issuer: SalesInvoiceIssuer, request=None) -> dict:
    # Relative /media/... URL so the browser loads via the same host as the page
    # (avoids broken images when build_absolute_uri uses an internal Docker hostname).
    logo_url = ''
    if issuer.logo and issuer.logo.name:
        logo_url = issuer.logo.url
    return {
        'id': issuer.id,
        'label': issuer.label,
        'legal_name': issuer.legal_name,
        'address': issuer.address or '',
        'phone': issuer.phone or '',
        'email': issuer.email or '',
        'tax_id': issuer.tax_id or '',
        'registration_no': issuer.registration_no or '',
        'bank_details': issuer.bank_details or '',
        'is_default': issuer.is_default,
        'logo_url': logo_url,
    }


def _issuer_payload_and_logo_file(request):
    """
    Multipart: form fields + optional 'logo' file.
    Otherwise: JSON body (no file upload).
    """
    ct = (request.content_type or '').lower()
    if 'multipart/form-data' in ct:
        d = {
            'label': (request.POST.get('label') or '').strip(),
            'legal_name': (request.POST.get('legal_name') or '').strip(),
            'address': (request.POST.get('address') or '').strip(),
            'phone': (request.POST.get('phone') or '').strip(),
            'email': (request.POST.get('email') or '').strip(),
            'tax_id': (request.POST.get('tax_id') or '').strip(),
            'registration_no': (request.POST.get('registration_no') or '').strip(),
            'bank_details': (request.POST.get('bank_details') or '').strip(),
            'is_default': request.POST.get('is_default') in ('1', 'true', 'on', 'yes'),
            'clear_logo': request.POST.get('clear_logo') in ('1', 'true', 'on', 'yes'),
        }
        return d, request.FILES.get('logo')
    try:
        raw = request.body
        if not raw:
            return None, None
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    d = {
        'label': (data.get('label') or '').strip(),
        'legal_name': (data.get('legal_name') or '').strip(),
        'address': (str(data.get('address') or '')).strip(),
        'phone': (str(data.get('phone') or '')).strip(),
        'email': (str(data.get('email') or '')).strip(),
        'tax_id': (str(data.get('tax_id') or '')).strip(),
        'registration_no': (str(data.get('registration_no') or '')).strip(),
        'bank_details': (str(data.get('bank_details') or '')).strip(),
        'is_default': bool(data.get('is_default')),
        'clear_logo': bool(data.get('clear_logo')),
    }
    return d, None


@staff_member_required
def api_invoice_issuers_list(request):
    """GET: all sales invoice issuer accounts for dropdowns and management UI."""
    if request.method != 'GET':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    qs = SalesInvoiceIssuer.objects.all().order_by('-is_default', 'label')
    return JsonResponse({
        'success': True,
        'issuers': [_sales_invoice_issuer_dict(i, request) for i in qs],
    })


@staff_member_required
@transaction.atomic
def api_invoice_issuer_create(request):
    """POST: JSON or multipart/form-data (optional logo file)."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    data, logo_file = _issuer_payload_and_logo_file(request)
    if data is None:
        return JsonResponse({'success': False, 'error': 'Invalid JSON or form data.'}, status=400)
    label = (data.get('label') or '').strip()
    if not label:
        return JsonResponse({'success': False, 'error': 'Label is required.'}, status=400)
    legal_name = (data.get('legal_name') or '').strip() or label
    issuer = SalesInvoiceIssuer(
        label=label,
        legal_name=legal_name,
        address=(data.get('address') or '').strip(),
        phone=(data.get('phone') or '').strip(),
        email=(data.get('email') or '').strip() or '',
        tax_id=(data.get('tax_id') or '').strip(),
        registration_no=(data.get('registration_no') or '').strip(),
        bank_details=(data.get('bank_details') or '').strip(),
        is_default=bool(data.get('is_default')),
    )
    if logo_file:
        issuer.logo = logo_file
    issuer.save()
    return JsonResponse({'success': True, 'issuer': _sales_invoice_issuer_dict(issuer, request)})


@staff_member_required
def api_invoice_issuer_detail(request, issuer_id):
    if request.method != 'GET':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    issuer = get_object_or_404(SalesInvoiceIssuer, pk=issuer_id)
    return JsonResponse({'success': True, 'issuer': _sales_invoice_issuer_dict(issuer, request)})


@staff_member_required
@transaction.atomic
def api_invoice_issuer_update(request, issuer_id):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    issuer = get_object_or_404(SalesInvoiceIssuer, pk=issuer_id)
    data, logo_file = _issuer_payload_and_logo_file(request)
    if data is None:
        return JsonResponse({'success': False, 'error': 'Invalid JSON or form data.'}, status=400)

    if data.get('clear_logo'):
        if issuer.logo:
            issuer.logo.delete(save=False)
        issuer.logo = None
    if logo_file:
        if issuer.logo:
            issuer.logo.delete(save=False)
        issuer.logo = logo_file

    is_multipart = bool(request.FILES) or (
        request.content_type and 'multipart/form-data' in request.content_type.lower()
    )

    if is_multipart:
        label = (data.get('label') or '').strip()
        if not label:
            return JsonResponse({'success': False, 'error': 'Label cannot be empty.'}, status=400)
        issuer.label = label
        issuer.legal_name = (data.get('legal_name') or '').strip() or label
        issuer.address = (data.get('address') or '').strip()
        issuer.phone = (data.get('phone') or '').strip()
        issuer.email = (data.get('email') or '').strip() or ''
        issuer.tax_id = (data.get('tax_id') or '').strip()
        issuer.registration_no = (data.get('registration_no') or '').strip()
        issuer.bank_details = (data.get('bank_details') or '').strip()
        issuer.is_default = bool(data.get('is_default'))
    else:
        if data.get('label') is not None:
            label = (data.get('label') or '').strip()
            if not label:
                return JsonResponse({'success': False, 'error': 'Label cannot be empty.'}, status=400)
            issuer.label = label
        if data.get('legal_name') is not None:
            issuer.legal_name = (data.get('legal_name') or '').strip() or issuer.label
        if 'address' in data:
            issuer.address = (data.get('address') or '').strip()
        if 'phone' in data:
            issuer.phone = (data.get('phone') or '').strip()
        if 'email' in data:
            issuer.email = (data.get('email') or '').strip() or ''
        if 'tax_id' in data:
            issuer.tax_id = (data.get('tax_id') or '').strip()
        if 'registration_no' in data:
            issuer.registration_no = (data.get('registration_no') or '').strip()
        if 'bank_details' in data:
            issuer.bank_details = (data.get('bank_details') or '').strip()
        if 'is_default' in data:
            issuer.is_default = bool(data.get('is_default'))
    issuer.save()
    return JsonResponse({'success': True, 'issuer': _sales_invoice_issuer_dict(issuer, request)})


@staff_member_required
@transaction.atomic
def api_invoice_issuer_delete(request, issuer_id):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    issuer = get_object_or_404(SalesInvoiceIssuer, pk=issuer_id)
    issuer.delete()
    return JsonResponse({'success': True})


@staff_member_required
def sales_invoice_print(request, order_id):
    """
    Printable customer sales invoice for an order (browser print / save as PDF).
    Query: issuer_id (required) — SalesInvoiceIssuer primary key.
    """
    issuer_id = (request.GET.get('issuer_id') or '').strip()
    if not issuer_id:
        return HttpResponse('Missing issuer_id.', status=400)
    try:
        issuer_pk = int(issuer_id)
    except ValueError:
        return HttpResponse('Invalid issuer_id.', status=400)
    order = get_object_or_404(
        Order.objects.select_related('agent', 'created_by', 'customer').prefetch_related('items__product'),
        pk=order_id,
    )
    issuer = get_object_or_404(SalesInvoiceIssuer, pk=issuer_pk)

    items_rows = []
    gross = Decimal('0.00')
    for idx, item in enumerate(order.items.all(), start=1):
        unit = item.effective_unit_price
        line_total = item.total_price
        gross += line_total
        items_rows.append({
            'no': idx,
            'description': item.product.order_display_name,
            'sku': item.product.sku or '—',
            'quantity': item.quantity,
            'unit_price': unit,
            'line_total': line_total,
        })

    if order.transaction_date:
        invoice_date = order.transaction_date
    else:
        invoice_date = timezone.localtime(order.created_at).date()
    customer_name = (order.customer_name or '').strip() or (order.customer.name if order.customer_id else '') or '—'
    customer_phone = (order.customer_phone or '').strip() or (order.customer.phone if order.customer_id else '') or ''
    ship_to = (order.shipping_address or '').strip()
    bill_to_company_name = (order.company_name or '').strip()
    bill_to_company_address = (order.company_address or '').strip()

    payment_method = (order.payment_method or '').strip()
    terms = payment_method
    if payment_method.upper() in ('COD', 'C.O.D', 'C.O.D.'):
        terms = 'C.O.D.'

    rounding = Decimal('0.00')
    invoice_discount = order.invoice_discount if order.invoice_discount is not None else Decimal('0.00')
    if invoice_discount < 0:
        invoice_discount = Decimal('0.00')
    if invoice_discount > gross:
        invoice_discount = gross
    total_payable = gross - invoice_discount + rounding

    context = {
        'order': order,
        'issuer': issuer,
        'items_rows': items_rows,
        'gross': gross,
        'invoice_discount': invoice_discount,
        'rounding': rounding,
        'total_payable': total_payable,
        'amount_in_words': ringgit_amount_in_words(total_payable),
        'invoice_number': f'SINV-{order.id}',
        'invoice_date': invoice_date,
        'bill_to_company_name': bill_to_company_name,
        'bill_to_company_address': bill_to_company_address,
        'customer_name': customer_name,
        'customer_phone': customer_phone,
        'ship_to': ship_to,
        'your_ref': (order.remarks or '').strip(),
        'terms': terms,
        'payment_method': payment_method,
        'remarks': (order.remarks or '').strip(),
        'generated_at': timezone.now(),
    }
    return render(request, 'order/sales_invoice_print.html', context)


@staff_member_required
@transaction.atomic
def api_customer_delete(request, customer_id):
    """POST: delete a customer (only if no orders linked, or allow and set orders.customer=None)."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    customer = get_object_or_404(Customer, id=customer_id)
    order_count = customer.orders.count()
    # We allow delete; orders keep their snapshot (customer_name, etc.) via SET_NULL
    customer.delete()
    return JsonResponse({
        'success': True,
        'message': f'Customer deleted. {order_count} order(s) were unlinked.',
    })


@staff_member_required
def api_customer_orders(request, customer_id):
    """
    GET: list recent orders for a specific customer (for Manage Customers modal).
    Combines orders linked via FK and, as a fallback, snapshot name/phone.
    """
    if request.method != 'GET':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    customer = get_object_or_404(Customer, id=customer_id)

    # Only use FK-linked orders for now to avoid union quirks
    qs = (
        Order.objects
        .filter(customer_id=customer.id)
        .select_related('agent')
        .prefetch_related('items')
        .order_by('-created_at')[:50]
    )

    orders_data = []
    for o in qs:
        items = list(o.items.all())
        total = sum((item.total_price for item in items), Decimal('0.00'))
        orders_data.append({
            'id': str(o.id),
            'created_at': format_display_datetime(o.created_at),
            'transaction_date': o.transaction_date.isoformat() if o.transaction_date else '',
            'status': o.status,
            'status_display': o.get_status_display(),
            'sales_channel': o.sales_channel or '',
            'customer_name': o.customer_name or '',
            'customer_phone': o.customer_phone or '',
            'total': f'{total:.2f}',
        })

    return JsonResponse({
        'success': True,
        'customer': {
            'id': customer.id,
            'name': customer.name,
            'phone': customer.phone or '',
        },
        'orders': orders_data,
    })


@staff_member_required
def api_customer_detail(request, customer_id):
    """GET: single customer for edit form."""
    if request.method != 'GET':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    customer = get_object_or_404(Customer, id=customer_id)
    return JsonResponse({
        'success': True,
        'customer': {
            'id': customer.id,
            'name': customer.name,
            'phone': customer.phone or '',
            'email': customer.email or '',
            'address': customer.address or '',
            'notes': customer.notes or '',
        },
    })


@salesperson_required
@transaction.atomic
def api_submit_manual_order(request):
    """
    POST: create a manual order (no commission).
    Expects JSON: sales_channel, customer_name, customer_phone, company_address, shipping_address,
    items: [{ product_id, quantity, unit_price }]
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    items = data.get('items') or []
    if not items:
        return JsonResponse({'success': False, 'error': 'At least one order item is required.'}, status=400)

    product_ids = [int(i.get('product_id')) for i in items if i.get('product_id')]
    if not product_ids:
        return JsonResponse({'success': False, 'error': 'Invalid items.'}, status=400)

    products = Product.objects.filter(id__in=product_ids)
    product_map = {p.id: p for p in products}

    sales_channel = data.get('sales_channel') or Order.SalesChannel.WHATSAPP
    if sales_channel not in dict(Order.SalesChannel.choices):
        sales_channel = Order.SalesChannel.WHATSAPP

    transaction_date = None
    if data.get('transaction_date'):
        try:
            from datetime import datetime
            transaction_date = datetime.strptime(data['transaction_date'], '%Y-%m-%d').date()
        except (ValueError, TypeError):
            pass

    customer = None
    customer_name = (data.get('customer_name') or '').strip() or None
    company_name = (data.get('company_name') or '').strip() or None
    company_address = (data.get('company_address') or '').strip() or None
    customer_phone = (data.get('customer_phone') or '').strip() or None
    shipping_address = (data.get('shipping_address') or '').strip() or None
    if not customer_name:
        return JsonResponse({'success': False, 'error': 'Customer name is required.'}, status=400)
    if not customer_phone:
        return JsonResponse({'success': False, 'error': 'Customer phone is required.'}, status=400)
    customer_id = data.get('customer_id')
    if customer_id:
        try:
            customer = Customer.objects.get(id=int(customer_id))
            customer_name = customer_name or customer.name
            customer_phone = customer.phone or customer_phone
            customer_update_fields = []
            if company_name and company_name != (customer.company_name or ''):
                customer.company_name = company_name
                customer_update_fields.append('company_name')
            elif not company_name:
                company_name = customer.company_name or None
            if company_address and company_address != (customer.address or ''):
                customer.address = company_address
                customer_update_fields.append('address')
            elif not company_address:
                company_address = customer.address or None
            if customer_update_fields:
                customer_update_fields.append('updated_at')
                customer.save(update_fields=customer_update_fields)
            # Keep order's shipping_address payload as provided; don't force override with customer.address
        except (ValueError, TypeError, Customer.DoesNotExist):
            customer = None
    elif customer_name or customer_phone or shipping_address or company_name or company_address:
        customer = Customer.objects.create(
            name=customer_name or 'Unknown',
            company_name=company_name,
            phone=customer_phone,
            email=None,
            address=company_address,
            notes=None,
        )

    # Snapshot fields on order always use the latest values
    customer_name = customer_name or (customer.name if customer else None)
    customer_phone = customer_phone or (customer.phone if customer else None)
    company_name = company_name or (customer.company_name if customer else None)
    company_address = company_address or (customer.address if customer else None)

    # Persist new shipping address variant in address book (without overwriting customer.address)
    if customer and shipping_address:
        addr_text = shipping_address.strip()
        if addr_text:
            exists = CustomerAddress.objects.filter(customer=customer, address=addr_text).exists()
            if not exists:
                is_default = not CustomerAddress.objects.filter(customer=customer).exists()
                CustomerAddress.objects.create(
                    customer=customer,
                    label=None,
                    address=addr_text,
                    is_default=is_default,
                )

    new_order = Order.objects.create(
        agent=request.user,
        created_by=request.user,
        sales_channel=sales_channel,
        transaction_date=transaction_date,
        customer=customer,
        company_name=company_name,
        company_address=company_address,
        customer_name=customer_name,
        customer_phone=customer_phone,
        shipping_address=shipping_address,
        remarks=(data.get('remarks') or '').strip() or None,
        status=Order.OrderStatus.PENDING,
    )

    order_items_to_create = []
    for row in items:
        product_id = row.get('product_id')
        try:
            product_id = int(product_id)
        except (TypeError, ValueError):
            continue
        if product_id not in product_map:
            continue
        product = product_map[product_id]
        quantity = int(row.get('quantity') or 0)
        if quantity <= 0:
            continue
        actual_unit_price, platform_price, discount_amount = _parse_order_item_prices(row, product)
        landed_cost = product.base_cost if product.base_cost is not None else Decimal('0.00')

        order_items_to_create.append(
            OrderItem(
                order=new_order,
                product=product,
                quantity=quantity,
                selling_price=actual_unit_price,
                landed_cost=landed_cost,
                platform_price=platform_price,
                actual_unit_price=actual_unit_price,
                discount_amount=discount_amount,
            )
        )

    if not order_items_to_create:
        new_order.delete()
        return JsonResponse({'success': False, 'error': 'No valid items.'}, status=400)

    for oi in order_items_to_create:
        oi.save()

    success_url = reverse('order:order_success', kwargs={'order_id': new_order.id})
    # Prepare lightweight summary for inline success modal (manual order entry)
    order_items = new_order.items.select_related('product')
    subtotal = sum(item.total_price for item in order_items)
    site_settings = SiteSetting.load()
    cs_phone = site_settings.customer_service_whatsapp

    msg_lines = [
        "*New Manual Order Recorded!*",
        f"Order ID: #{new_order.id}",
        f"Agent: {request.user.username}",
        f"Date: {format_display_datetime(new_order.created_at)}",
        "",
        "*Items:*",
    ]
    items_summary = []
    for item in order_items:
        disp = item.product.order_display_name
        msg_lines.append(f"- {disp} (x{item.quantity})")
        items_summary.append({
            'product_name': disp,
            'quantity': item.quantity,
            'unit_price': str(item.selling_price),
            'line_total': str(item.total_price),
        })
    msg_lines.append("")
    msg_lines.append(f"*Total Amount: RM {subtotal:.2f}*")
    msg_lines.append(f"Status: {new_order.get_status_display()}")

    full_message = "\n".join(msg_lines)
    whatsapp_url = None
    if cs_phone:
        encoded_message = urllib.parse.quote(full_message)
        whatsapp_url = f"https://wa.me/{cs_phone}?text={encoded_message}"

    return JsonResponse({
        'success': True,
        'redirect_url': success_url,
        'order_id': new_order.id,
        'order': {
            'id': new_order.id,
            'items': items_summary,
            'subtotal': str(subtotal),
            'whatsapp_url': whatsapp_url,
        },
    })


@salesperson_required
@transaction.atomic
def api_manual_order_detail(request, order_id):
    """
    GET: return details for a manual order that can be edited by the salesperson.
    Only pending orders created_by the current user are editable.
    """
    if request.method != 'GET':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    allowed_statuses = [
        Order.OrderStatus.PENDING,
        Order.OrderStatus.TO_PAY,
        Order.OrderStatus.TO_SHIP,
        Order.OrderStatus.TO_RECEIVE,
    ]
    order = get_object_or_404(
        Order.objects.prefetch_related('items__product__price_tiers'),
        id=order_id,
        created_by=request.user,
        status__in=allowed_statuses,
    )

    items_data = []
    for item in order.items.all():
        items_data.append({
            'product_id': item.product_id,
            'sku': item.product.sku or '',
            'name': item.product.name,
            'display_name': item.product.order_display_name,
            'quantity': item.quantity,
            'selling_price': str(item.product.selling_price) if item.product.selling_price is not None else '',
            'price_tiers': item.product.price_tiers_payload(),
            'platform_price': str(item.platform_price) if item.platform_price is not None else '',
            'actual_unit_price': str(item.actual_unit_price or item.selling_price),
            'discount_amount': str(item.discount_amount or '0.00'),
        })

    data = {
        'id': order.id,
        'status': order.status,
        'sales_channel': order.sales_channel or Order.SalesChannel.WHATSAPP,
        'transaction_date': order.transaction_date.isoformat() if order.transaction_date else '',
        'customer_id': order.customer_id,
        'company_name': order.company_name or '',
        'company_address': order.company_address or '',
        'customer_name': order.customer_name or '',
        'customer_phone': order.customer_phone or '',
        'shipping_address': order.shipping_address or '',
        'items': items_data,
        'remarks': order.remarks or '',
    }
    return JsonResponse({'success': True, 'order': data})


@salesperson_required
@transaction.atomic
def api_update_manual_order(request, order_id):
    """
    POST: update a pending manual order created by the current salesperson.
    Replaces the existing items with the provided list.
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    allowed_statuses = [
        Order.OrderStatus.PENDING,
        Order.OrderStatus.TO_PAY,
        Order.OrderStatus.TO_SHIP,
        Order.OrderStatus.TO_RECEIVE,
    ]
    order = get_object_or_404(
        Order,
        id=order_id,
        created_by=request.user,
        status__in=allowed_statuses,
    )

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    items = data.get('items') or []
    if not items:
        return JsonResponse({'success': False, 'error': 'At least one order item is required.'}, status=400)

    product_ids = [int(i.get('product_id')) for i in items if i.get('product_id')]
    if not product_ids:
        return JsonResponse({'success': False, 'error': 'Invalid items.'}, status=400)

    # Map payload by product_id for quick lookup
    payload_by_product = {}
    for row in items:
        pid = row.get('product_id')
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            continue
        payload_by_product[pid] = row

    if order.status == Order.OrderStatus.PENDING:
        # Full edit allowed (existing behavior)
        products = Product.objects.filter(id__in=product_ids)
        product_map = {p.id: p for p in products}

        sales_channel = data.get('sales_channel') or Order.SalesChannel.WHATSAPP
        if sales_channel not in dict(Order.SalesChannel.choices):
            sales_channel = Order.SalesChannel.WHATSAPP

        transaction_date = None
        if data.get('transaction_date'):
            try:
                from datetime import datetime
                transaction_date = datetime.strptime(data['transaction_date'], '%Y-%m-%d').date()
            except (ValueError, TypeError):
                pass

        # Update order header and customer
        order.sales_channel = sales_channel
        order.transaction_date = transaction_date
        order.remarks = (data.get('remarks') or '').strip() or None
        customer = None
        customer_name = (data.get('customer_name') or '').strip() or None
        company_name = (data.get('company_name') or '').strip() or None
        company_address = (data.get('company_address') or '').strip() or None
        customer_phone = (data.get('customer_phone') or '').strip() or None
        shipping_address = (data.get('shipping_address') or '').strip() or None
        if not customer_name:
            return JsonResponse({'success': False, 'error': 'Customer name is required.'}, status=400)
        if not customer_phone:
            return JsonResponse({'success': False, 'error': 'Customer phone is required.'}, status=400)
        customer_id = data.get('customer_id')
        if customer_id:
            try:
                customer = Customer.objects.get(id=int(customer_id))
                customer_name = customer_name or customer.name
                customer_phone = customer_phone or customer.phone
                customer_update_fields = []
                if company_name and company_name != (customer.company_name or ''):
                    customer.company_name = company_name
                    customer_update_fields.append('company_name')
                elif not company_name:
                    company_name = customer.company_name or None
                if company_address and company_address != (customer.address or ''):
                    customer.address = company_address
                    customer_update_fields.append('address')
                elif not company_address:
                    company_address = customer.address or None
                if customer_update_fields:
                    customer_update_fields.append('updated_at')
                    customer.save(update_fields=customer_update_fields)
            except (ValueError, TypeError, Customer.DoesNotExist):
                pass
        elif customer_name or customer_phone or shipping_address or company_name or company_address:
            customer = Customer.objects.create(
                name=customer_name or 'Unknown',
                company_name=company_name,
                phone=customer_phone,
                email=None,
                address=company_address,
                notes=None,
            )
        # snapshot fields from final values / customer
        customer_name = customer_name or (customer.name if customer else None)
        customer_phone = customer_phone or (customer.phone if customer else None)
        company_name = company_name or (customer.company_name if customer else None)
        company_address = company_address or (customer.address if customer else None)

        # maintain address book
        if customer and shipping_address:
            addr_text = shipping_address.strip()
            if addr_text:
                exists = CustomerAddress.objects.filter(customer=customer, address=addr_text).exists()
                if not exists:
                    is_default = not CustomerAddress.objects.filter(customer=customer).exists()
                    CustomerAddress.objects.create(
                        customer=customer,
                        label=None,
                        address=addr_text,
                        is_default=is_default,
                    )
        order.customer = customer
        order.company_name = company_name
        order.company_address = company_address
        order.customer_name = customer_name
        order.customer_phone = customer_phone
        order.shipping_address = shipping_address
        order.save()

        # Replace items
        order.items.all().delete()

        order_items_to_create = []
        for row in items:
            product_id = row.get('product_id')
            try:
                product_id = int(product_id)
            except (TypeError, ValueError):
                continue
            if product_id not in product_map:
                continue
            product = product_map[product_id]
            quantity = int(row.get('quantity') or 0)
            if quantity <= 0:
                continue
            actual_unit_price, platform_price, discount_amount = _parse_order_item_prices(row, product)
            landed_cost = product.base_cost if product.base_cost is not None else Decimal('0.00')

            order_items_to_create.append(
                OrderItem(
                    order=order,
                    product=product,
                    quantity=quantity,
                    selling_price=actual_unit_price,
                    landed_cost=landed_cost,
                    platform_price=platform_price,
                    actual_unit_price=actual_unit_price,
                    discount_amount=discount_amount,
                )
            )

        if not order_items_to_create:
            return JsonResponse({'success': False, 'error': 'No valid items.'}, status=400)

        for oi in order_items_to_create:
            oi.save()
    else:
        # Restricted edit: allow updating actual received amount (discount recalculates from platform)
        for item in order.items.select_related('product').all():
            row = payload_by_product.get(item.product_id)
            if not row:
                continue
            try:
                new_actual = Decimal(str(row.get('actual_unit_price') or row.get('unit_price') or 0))
            except Exception:
                continue
            if new_actual < 0:
                new_actual = Decimal('0.00')
            item.actual_unit_price = new_actual
            # selling_price and quantity remain unchanged; discount/profit recalculated in save()
            item.save()

    success_url = reverse('order:order_success', kwargs={'order_id': order.id})
    # Prepare lightweight summary for inline success modal (manual order entry update)
    order_items = order.items.select_related('product')
    subtotal = sum(item.total_price for item in order_items)
    site_settings = SiteSetting.load()
    cs_phone = site_settings.customer_service_whatsapp

    msg_lines = [
        "*Manual Order Updated!*",
        f"Order ID: #{order.id}",
        f"Agent: {request.user.username}",
        f"Date: {format_display_datetime(order.created_at)}",
        "",
        "*Items:*",
    ]
    items_summary = []
    for item in order_items:
        disp = item.product.order_display_name
        msg_lines.append(f"- {disp} (x{item.quantity})")
        items_summary.append({
            'product_name': disp,
            'quantity': item.quantity,
            'unit_price': str(item.selling_price),
            'line_total': str(item.total_price),
        })
    msg_lines.append("")
    msg_lines.append(f"*Total Amount: RM {subtotal:.2f}*")
    msg_lines.append(f"Status: {order.get_status_display()}")

    full_message = "\n".join(msg_lines)
    whatsapp_url = None
    if cs_phone:
        encoded_message = urllib.parse.quote(full_message)
        whatsapp_url = f"https://wa.me/{cs_phone}?text={encoded_message}"

    return JsonResponse({
        'success': True,
        'redirect_url': success_url,
        'order_id': order.id,
        'order': {
            'id': order.id,
            'items': items_summary,
            'subtotal': str(subtotal),
            'whatsapp_url': whatsapp_url,
        },
    })


@login_required
def order_success_view(request, order_id):
    # Allow access if user is agent or created_by (salesperson)
    order = get_object_or_404(Order, id=order_id)
    if order.agent_id != request.user.id and (not order.created_by_id or order.created_by_id != request.user.id):
        raise Http404()

    # Calculate totals for the template
    order_items = order.items.select_related('product')
    subtotal = sum(item.total_price for item in order_items)

    # Prepare WhatsApp Message
    site_settings = SiteSetting.load()
    cs_phone = site_settings.customer_service_whatsapp

    msg_lines = [
        f"*New Order Placed!*",
        f"Order ID: #{order.id}",
        f"Agent: {request.user.username}",
        f"Date: {format_display_datetime(order.created_at)}",
        "",
        "*Items:*",
    ]

    for item in order_items:
        msg_lines.append(f"- {item.product.order_display_name} (x{item.quantity})")

    msg_lines.append("")
    msg_lines.append(f"*Total Amount: RM {subtotal:.2f}*")
    msg_lines.append(f"Status: {order.get_status_display()}")

    full_message = "\n".join(msg_lines)
    encoded_message = urllib.parse.quote(full_message)
    whatsapp_url = f"https://wa.me/{cs_phone}?text={encoded_message}"

    context = {
        'order': order,
        'order_items': order_items,
        'subtotal': subtotal,
        'whatsapp_url': whatsapp_url,
    }
    return render(request, 'order/order_success.html', context)

def _user_can_manual_order(user):
    return user.is_superuser or user.user_groups.filter(
        Q(name__iexact='Salesperson') | Q(name__iexact='salesteam')
    ).exists()


def _manage_orders_search_q(search_query: str) -> Q:
    """Q object for Order Management search: ID, customer (company/name/phone), agent, line items (product name/alias)."""
    normalized_id_term = search_query.lstrip('#').strip()
    search_q = (
        Q(id__icontains=search_query) |
        Q(company_name__icontains=search_query) |
        Q(customer__company_name__icontains=search_query) |
        Q(customer_name__icontains=search_query) |
        Q(customer_phone__icontains=search_query) |
        Q(customer__phone__icontains=search_query) |
        Q(agent__username__icontains=search_query) |
        Q(agent__first_name__icontains=search_query) |
        Q(agent__last_name__icontains=search_query) |
        product_name_search_q(search_query, 'items__product')
    )
    if normalized_id_term and normalized_id_term != search_query:
        search_q |= Q(id__icontains=normalized_id_term)
    if normalized_id_term.isdigit():
        search_q |= Q(id=int(normalized_id_term))
    return search_q


def _apply_order_status_agent_filters(qs, status_filter='', agent_filter=''):
    if status_filter:
        qs = qs.filter(status=status_filter)
    if agent_filter:
        try:
            qs = qs.filter(agent_id=int(agent_filter))
        except (ValueError, TypeError):
            pass
    return qs


def _resolve_order_agent_user(agent_id=None, agent_username=''):
    from django.contrib.auth import get_user_model
    User = get_user_model()
    if agent_id is not None and str(agent_id).strip():
        try:
            user = User.objects.filter(pk=int(agent_id)).first()
            if user:
                return user
        except (ValueError, TypeError):
            pass
    name = (agent_username or '').strip()
    if name:
        return User.objects.filter(username__iexact=name).first()
    return None


def _agent_match_names(agent_user, order_qs=None):
    names = set()
    if not agent_user:
        return names
    names.add(agent_user.username)
    full = agent_user.get_full_name()
    if full and full.strip():
        names.add(full.strip())
    if order_qs is not None:
        for customer_name in order_qs.values_list('customer_name', flat=True):
            cleaned = (customer_name or '').strip()
            if cleaned:
                names.add(cleaned)
    return names


def _filter_cash_receipts_for_agent(qs, agent_filter='', order_qs=None):
    """Scope cash receipts to an agent (collected_by or legacy received_from match)."""
    if not agent_filter:
        return qs
    try:
        agent_id = int(agent_filter)
    except (ValueError, TypeError):
        return qs
    from django.contrib.auth import get_user_model
    User = get_user_model()
    agent_user = User.objects.filter(pk=agent_id).first()
    if not agent_user:
        return qs.none()
    if order_qs is None:
        order_qs = Order.objects.filter(agent_id=agent_id).exclude(
            status=Order.OrderStatus.CANCELLED
        )
    names = _agent_match_names(agent_user, order_qs)
    legacy_q = _finance_name_match_q('received_from', names) if names else Q(pk__in=[])
    return qs.filter(Q(collected_by_id=agent_id) | (Q(collected_by__isnull=True) & legacy_q))


def _finance_name_match_q(field_name, names):
    q = Q()
    for name in names:
        cleaned = (name or '').strip()
        if not cleaned:
            continue
        q |= Q(**{f'{field_name}__iexact': cleaned})
        titled = _title_case_received_from(cleaned)
        if titled and titled != cleaned:
            q |= Q(**{f'{field_name}__iexact': titled})
    return q


def _bulk_create_finance_entries(model_cls, prefix, entries):
    """Insert finance rows then assign stable unique transaction_ids.

    ``transaction_id`` is unique and defaults to ''. PostgreSQL rejects multiple
    empty values in one INSERT, so use temporary unique ids for the insert, then
    replace them with the stable ``{prefix}-{pk}`` form once PKs exist.
    """
    if not entries:
        return []
    import uuid
    for entry in entries:
        if not (entry.transaction_id or '').strip():
            entry.transaction_id = f'T{uuid.uuid4().hex[:15]}'
    created = model_cls.objects.bulk_create(entries)
    for entry in created:
        if entry.pk:
            entry.transaction_id = finance_entry_transaction_id(prefix, entry.pk)
    model_cls.objects.bulk_update(created, ['transaction_id'])
    return created


def _resolve_dashboard_agent(agent_filter):
    from django.contrib.auth import get_user_model
    User = get_user_model()
    if not agent_filter:
        return '', None
    try:
        agent_user = User.objects.filter(pk=int(agent_filter)).first()
    except (ValueError, TypeError):
        return '', None
    if not agent_user:
        return '', None
    return str(agent_user.pk), agent_user


def _cash_receipt_search_q(search_query):
    return (
        Q(received_from__icontains=search_query)
        | Q(transaction_id__icontains=search_query)
        | Q(collected_by__username__icontains=search_query)
        | Q(collected_by__first_name__icontains=search_query)
        | Q(collected_by__last_name__icontains=search_query)
    )


def _commission_payment_search_q(search_query):
    return (
        Q(paid_to__icontains=search_query)
        | Q(notes__icontains=search_query)
        | Q(transaction_id__icontains=search_query)
    )


def _revenue_adjustment_search_q(search_query):
    return (
        Q(reference__icontains=search_query)
        | Q(transaction_id__icontains=search_query)
        | Q(agent__username__icontains=search_query)
        | Q(agent__first_name__icontains=search_query)
        | Q(agent__last_name__icontains=search_query)
    )


def _scoped_cash_receipts(
    agent_filter='',
    exclude_customers=None,
    search_query='',
    start_date=None,
    end_date=None,
    month=0,
    year=0,
    agent_user=None,
):
    """Cash/bank/loan receipts for the current Order Management filters."""
    exclude_customers = exclude_customers or []
    agent_filter, resolved = _resolve_dashboard_agent(agent_filter)
    if agent_user is None:
        agent_user = resolved

    identity_orders = Order.objects.exclude(status=Order.OrderStatus.CANCELLED)
    if agent_user:
        identity_orders = identity_orders.filter(agent_id=agent_user.pk)
    identity_orders = _exclude_orders_by_customer_labels(identity_orders, exclude_customers)

    if agent_user:
        qs = _filter_cash_receipts_for_agent(
            CashBankReceiptEntry.objects.all(),
            agent_filter=str(agent_user.pk),
            order_qs=identity_orders,
        )
    else:
        qs = _exclude_rows_by_label_field(
            CashBankReceiptEntry.objects.all(),
            'received_from',
            exclude_customers,
        )

    qs = _apply_calendar_date_filter(
        qs, 'transaction_date', start_date, end_date, month, year,
    )
    if search_query:
        qs = qs.filter(_cash_receipt_search_q(search_query))
    return qs, agent_user, agent_filter


def _scoped_commission_payments(
    agent_user=None,
    search_query='',
    start_date=None,
    end_date=None,
    month=0,
    year=0,
):
    qs = AgentCommissionPaymentEntry.objects.all()
    if agent_user:
        names = {agent_user.username}
        full = agent_user.get_full_name()
        if full and full.strip():
            names.add(full.strip())
        qs = qs.filter(_finance_name_match_q('paid_to', names))
    qs = _apply_calendar_date_filter(
        qs, 'payment_date', start_date, end_date, month, year,
    )
    if search_query:
        qs = qs.filter(_commission_payment_search_q(search_query))
    return qs


def _scoped_revenue_adjustments(
    exclude_customers=None,
    search_query='',
    start_date=None,
    end_date=None,
    month=0,
    year=0,
    agent_filter='',
):
    qs = _exclude_rows_by_label_field(
        RevenueAdjustmentEntry.objects.all(),
        'reference',
        exclude_customers or [],
    )
    _agent_filter, agent_user = _resolve_dashboard_agent(agent_filter)
    if agent_user:
        qs = qs.filter(agent_id=agent_user.pk)
    qs = _apply_calendar_date_filter(
        qs, 'transaction_date', start_date, end_date, month, year,
    )
    if search_query:
        qs = qs.filter(_revenue_adjustment_search_q(search_query))
    return qs


def _order_financial_summary(
    agent_filter='',
    exclude_customers=None,
    search_query='',
    start_date=None,
    end_date=None,
    month=0,
    year=0,
):
    """Cash received and pending receivable for the Order Management filters.

    Pending is period revenue minus cash received minus commission paid, using the
    same date, search, agent, and exclude-customer scope as Total Revenue.
    Order status is ignored, matching the period overview cards.
    """
    exclude_customers = exclude_customers or []
    search_query = (search_query or '').strip()

    order_qs = _apply_order_period_filters(
        Order.objects.all(), start_date, end_date, month, year,
    )
    agent_filter, agent_user = _resolve_dashboard_agent(agent_filter)
    if agent_user:
        order_qs = order_qs.filter(agent_id=agent_user.pk)
    if search_query:
        order_qs = order_qs.filter(_manage_orders_search_q(search_query)).distinct()
    order_qs = _exclude_orders_by_customer_labels(order_qs, exclude_customers)

    rev_agg = (
        OrderItem.objects
        .filter(order__in=order_qs)
        .exclude(order__status=Order.OrderStatus.CANCELLED)
        .aggregate(t=Sum(F('selling_price') * F('quantity'), output_field=DecimalField()))
    )
    period_revenue = rev_agg['t'] or Decimal('0')

    cash_qs, agent_user, agent_filter = _scoped_cash_receipts(
        agent_filter=agent_filter,
        exclude_customers=exclude_customers,
        search_query=search_query,
        start_date=start_date,
        end_date=end_date,
        month=month,
        year=year,
        agent_user=agent_user,
    )
    total_cash_received = cash_qs.aggregate(t=Sum('amount'))['t'] or Decimal('0')
    commission_qs = _scoped_commission_payments(
        agent_user=agent_user,
        search_query=search_query,
        start_date=start_date,
        end_date=end_date,
        month=month,
        year=year,
    )
    total_commission_paid = commission_qs.aggregate(t=Sum('amount'))['t'] or Decimal('0')

    pending = period_revenue - total_cash_received - total_commission_paid

    return {
        'all_time_revenue': float(period_revenue),
        'total_cash_received': float(total_cash_received),
        'total_commission_paid': float(total_commission_paid),
        'pending_cash_receivable': float(pending),
        'agent_scoped': bool(agent_filter and agent_user),
        'customers_excluded': bool(exclude_customers),
    }


def _order_financial_summary_from_request(request):
    filters = _parse_dashboard_filters(request)
    return _order_financial_summary(
        agent_filter=filters['agent'],
        exclude_customers=filters['exclude_customers'],
        search_query=filters['search'],
        start_date=filters['start_date'],
        end_date=filters['end_date'],
        month=filters['month'],
        year=filters['year'],
    )


def _scoped_cash_receipts_from_request(request):
    filters = _parse_dashboard_filters(request)
    qs, _agent_user, _agent_filter = _scoped_cash_receipts(
        agent_filter=filters['agent'],
        exclude_customers=filters['exclude_customers'],
        search_query=filters['search'],
        start_date=filters['start_date'],
        end_date=filters['end_date'],
        month=filters['month'],
        year=filters['year'],
    )
    return qs


def _scoped_commission_payments_from_request(request):
    filters = _parse_dashboard_filters(request)
    _agent_filter, agent_user = _resolve_dashboard_agent(filters['agent'])
    return _scoped_commission_payments(
        agent_user=agent_user,
        search_query=filters['search'],
        start_date=filters['start_date'],
        end_date=filters['end_date'],
        month=filters['month'],
        year=filters['year'],
    )


def _scoped_revenue_adjustments_from_request(request):
    filters = _parse_dashboard_filters(request)
    return _scoped_revenue_adjustments(
        exclude_customers=filters['exclude_customers'],
        search_query=filters['search'],
        start_date=filters['start_date'],
        end_date=filters['end_date'],
        month=filters['month'],
        year=filters['year'],
        agent_filter=filters['agent'],
    )


@staff_member_required
def manage_orders_dashboard(request):
    """Renders the dedicated Order Management Dashboard with Statistics."""
    from django.contrib.auth import get_user_model
    User = get_user_model()
    agent_ids = Order.objects.values_list('agent_id', flat=True).distinct()
    order_agents = list(
        User.objects.filter(id__in=agent_ids).order_by('username').values('id', 'username')
    )

    context = {
        'title': 'Manage Orders',
        'order_statuses': Order.OrderStatus.choices,
        'sales_channel_choices': Order.SalesChannel.choices,
        'show_manual_order_link': _user_can_manual_order(request.user),
        'order_agents': order_agents,
        'order_customers': _distinct_order_customer_labels(),
        'stats': {
            'total_orders': 0,
            'revenue': 0,
        }
    }
    return render(request, 'order/manage_orders.html', context)


@staff_member_required
def api_manage_orders(request):
    """JSON API to fetch filtered and paginated orders."""
    page_number = request.GET.get('page', 1)
    limit = request.GET.get('limit', 20)
    sort_by = request.GET.get('sort_by', 'order_date')
    sort_dir = request.GET.get('sort_dir', 'desc')
    dashboard = _parse_dashboard_filters(request)
    search_query = dashboard['search']
    status_filter = dashboard['status']
    agent_filter = dashboard['agent']
    exclude_customers = dashboard['exclude_customers']
    month = dashboard['month']
    year = dashboard['year']
    start_date = dashboard['start_date']
    end_date = dashboard['end_date']

    # --- Sorting ---
    # Order date (sort_by order_date or created_at): sort by transaction_date when set, else the local
    # calendar date of created_at — same rule as the Order date column.
    sort_field_map = {
        'id': 'id',
        'customer': 'customer_name',
        'status': 'status',
    }
    sort_prefix = '-' if sort_dir == 'desc' else ''

    base_qs = Order.objects.select_related('agent').prefetch_related('items')

    if sort_by == 'total_value':
        # Placeholder ordering; refined after filters via Python sort by line totals
        orders = base_qs.order_by('-created_at')
    elif sort_by in sort_field_map:
        orders = base_qs.order_by(f'{sort_prefix}{sort_field_map[sort_by]}')
    else:
        # order_date (default), created_at (legacy), or unknown key
        tz = timezone.get_current_timezone()
        orders = base_qs.annotate(
            _order_sort_date=Coalesce(
                'transaction_date',
                TruncDate('created_at', tzinfo=tz),
            )
        ).order_by(f'{sort_prefix}_order_sort_date', 'id')

    # 1. Apply Date Filter (if provided). Date range takes precedence over month/year.
    orders = _apply_order_period_filters(orders, start_date, end_date, month, year)

    # 2. Apply Status Filter
    orders = _apply_order_status_agent_filters(orders, status_filter, agent_filter)

    # 3. Apply Search Filter: ID, customer (name/phone), agent, product name on any line item
    if search_query:
        orders = orders.filter(_manage_orders_search_q(search_query)).distinct()

    # 4. Exclude selected customers (same identity as breakdowns / order cards)
    orders = _exclude_orders_by_customer_labels(orders, exclude_customers)

    # --- Statistics Calculation (Scoped to current Month/Search filters) ---
    # We create a separate queryset for stats to respect Date/Search filters
    # but IGNORE Pagination and usually ignore status filter (to show full overview of the month).
    stats_qs = _apply_order_period_filters(
        Order.objects.all(), start_date, end_date, month, year,
    )

    if search_query:
        stats_qs = stats_qs.filter(_manage_orders_search_q(search_query)).distinct()

    if agent_filter:
        try:
            stats_qs = stats_qs.filter(agent_id=int(agent_filter))
        except (ValueError, TypeError):
            pass

    stats_qs = _exclude_orders_by_customer_labels(stats_qs, exclude_customers)

    total_orders = stats_qs.exclude(status=Order.OrderStatus.CANCELLED).count()

    revenue = 0
    if request.user.is_superuser:
        # Calculate revenue for non-cancelled orders in this scope
        rev_qs = OrderItem.objects.filter(order__in=stats_qs).exclude(order__status=Order.OrderStatus.CANCELLED)
        rev_agg = rev_qs.aggregate(t=Sum(F('selling_price') * F('quantity'), output_field=DecimalField()))
        revenue = float(rev_agg['t'] or 0)

    stats = {
        'total_orders': total_orders,
        'revenue': revenue,
    }

    financial = (
        _order_financial_summary(
            agent_filter=agent_filter,
            exclude_customers=exclude_customers,
            search_query=search_query,
            start_date=start_date,
            end_date=end_date,
            month=month,
            year=year,
        )
        if request.user.is_superuser
        else None
    )

    # --- Pagination & Serialization ---
    orders = orders.select_related('created_by')

    # For sorts that depend on computed totals (e.g. total_value), apply Python-side sort
    if sort_by == 'total_value':
        orders_with_totals = []
        for o in orders:
            total_value = sum(item.selling_price * item.quantity for item in o.items.all())
            orders_with_totals.append((o, total_value))
        reverse = (sort_dir == 'desc')
        orders_with_totals.sort(key=lambda t: t[1], reverse=reverse)
        orders = [o for o, _ in orders_with_totals]

    paginator = Paginator(orders, limit)
    page_obj = paginator.get_page(page_number)

    data = []
    for order in page_obj:
        total_items = sum(item.quantity for item in order.items.all())
        total_value = sum(item.selling_price * item.quantity for item in order.items.all())
        gross_profit = sum(item.profit for item in order.items.all())
        customer_display = _order_customer_display(order)
        company_name = (order.company_name or '').strip()
        customer_name = (order.customer_name or '').strip()

        # Display date: prefer transaction_date (manual orders), else localized created_at date
        if order.transaction_date:
            display_date = format_display_date(order.transaction_date)
        else:
            display_date = format_display_date(timezone.localtime(order.created_at))

        data.append({
            'id': order.id,
            'created_at': display_date,
            'agent': order.agent.username,
            'customer': customer_display,
            'company_name': company_name,
            'customer_name': customer_name,
            'is_agent': False,
            'is_manual_order': bool(order.created_by_id),
            'sales_channel': order.sales_channel or '',
            'created_by_username': order.created_by.username if order.created_by_id else None,
            'status': order.get_status_display(),
            'status_code': order.status,
            'total_items': total_items,
            'total_value': float(total_value),
            'invoice_discount': float(order.invoice_discount or 0),
            'total_profit': float(gross_profit),
            'total_commission': float(order.total_commission),
        })

    response_payload = {
        'items': data,
        'pagination': {
            'has_next': page_obj.has_next(),
            'has_previous': page_obj.has_previous(),
            'num_pages': paginator.num_pages,
            'current_page': page_obj.number,
        },
        'stats': stats,
    }
    if financial is not None:
        response_payload['financial'] = financial
    return JsonResponse(response_payload)


@staff_member_required
def api_revenue_breakdown(request):
    """JSON API: total revenue broken down by customer for the current filter scope.

    Mirrors the date/search scoping used for the Total Revenue stat in
    `api_manage_orders` (status filter and pagination are ignored). Superuser only,
    since the revenue figure itself is superuser-only.
    """
    if not request.user.is_superuser:
        return JsonResponse({'error': 'Forbidden'}, status=403)

    search_query = request.GET.get('search', '').strip()
    agent_filter = request.GET.get('agent', '').strip()
    exclude_customers = _parse_exclude_customer_labels(request)

    try:
        month = int(request.GET.get('month', 0))
        year = int(request.GET.get('year', 0))
    except ValueError:
        month = 0
        year = 0

    start_date = None
    end_date = None
    start_str = request.GET.get('start_date') or ''
    end_str = request.GET.get('end_date') or ''
    if start_str:
        try:
            start_date = datetime.strptime(start_str, '%Y-%m-%d').date()
        except ValueError:
            start_date = None
    if end_str:
        try:
            end_date = datetime.strptime(end_str, '%Y-%m-%d').date()
        except ValueError:
            end_date = None

    # Same scoping rules as the Total Revenue stat (date range > month/year, plus search/agent).
    stats_qs = Order.objects.all()
    if start_date:
        stats_qs = stats_qs.filter(
            Q(transaction_date__gte=start_date)
            |
            Q(transaction_date__isnull=True, created_at__date__gte=start_date)
        )
    if end_date:
        stats_qs = stats_qs.filter(
            Q(transaction_date__lte=end_date)
            |
            Q(transaction_date__isnull=True, created_at__date__lte=end_date)
        )
    if not (start_date or end_date) and month and year:
        stats_qs = stats_qs.filter(
            Q(transaction_date__year=year, transaction_date__month=month)
            |
            Q(transaction_date__isnull=True, created_at__year=year, created_at__month=month)
        )
    if agent_filter:
        try:
            stats_qs = stats_qs.filter(agent_id=int(agent_filter))
        except (ValueError, TypeError):
            pass
    if search_query:
        stats_qs = stats_qs.filter(_manage_orders_search_q(search_query)).distinct()
    stats_qs = _exclude_orders_by_customer_labels(stats_qs, exclude_customers)

    rev_rows = (
        OrderItem.objects
        .filter(order__in=stats_qs)
        .exclude(order__status=Order.OrderStatus.CANCELLED)
        .values('order__company_name', 'order__customer_name', 'order__agent__username')
        .annotate(amount=Sum(F('selling_price') * F('quantity'), output_field=DecimalField()))
    )

    # Group by the same customer identity used in the exclude filter / order cards.
    grouped = {}
    for row in rev_rows:
        name = _order_customer_label_from_parts(
            row.get('order__company_name'),
            row.get('order__customer_name'),
            row.get('order__agent__username'),
        )
        grouped[name] = grouped.get(name, Decimal('0')) + (row['amount'] or Decimal('0'))

    total = sum(grouped.values()) if grouped else Decimal('0')

    breakdown = []
    for name, amount in grouped.items():
        pct = float(amount / total * 100) if total else 0.0
        breakdown.append({
            'customer': name,
            'amount': float(amount),
            'percentage': round(pct, 2),
        })

    breakdown.sort(key=lambda r: r['amount'], reverse=True)

    return JsonResponse({
        'total': float(total),
        'breakdown': breakdown,
        'excluded_customers': exclude_customers,
    })


@staff_member_required
def api_orders_breakdown(request):
    """JSON API: order items broken down by product for the current filter scope.

    Mirrors the date/search scoping used for the Total Orders stat in
    `api_manage_orders` (status filter and pagination are ignored, cancelled orders
    excluded). Contribution is measured by units sold (sum of OrderItem quantity);
    quantity percentages sum to 100%. Revenue per product uses selling_price × quantity
    (same basis as the Total Revenue stat). Superusers also receive profit (sum of
    OrderItem.profit) and profit_margin = profit / revenue × 100.
    """
    search_query = request.GET.get('search', '').strip()
    agent_filter = request.GET.get('agent', '').strip()
    exclude_customers = _parse_exclude_customer_labels(request)

    try:
        month = int(request.GET.get('month', 0))
        year = int(request.GET.get('year', 0))
    except ValueError:
        month = 0
        year = 0

    start_date = None
    end_date = None
    start_str = request.GET.get('start_date') or ''
    end_str = request.GET.get('end_date') or ''
    if start_str:
        try:
            start_date = datetime.strptime(start_str, '%Y-%m-%d').date()
        except ValueError:
            start_date = None
    if end_str:
        try:
            end_date = datetime.strptime(end_str, '%Y-%m-%d').date()
        except ValueError:
            end_date = None

    # Same scoping rules as the Total Orders stat (date range > month/year, plus search/agent).
    stats_qs = Order.objects.all()
    if start_date:
        stats_qs = stats_qs.filter(
            Q(transaction_date__gte=start_date)
            |
            Q(transaction_date__isnull=True, created_at__date__gte=start_date)
        )
    if end_date:
        stats_qs = stats_qs.filter(
            Q(transaction_date__lte=end_date)
            |
            Q(transaction_date__isnull=True, created_at__date__lte=end_date)
        )
    if not (start_date or end_date) and month and year:
        stats_qs = stats_qs.filter(
            Q(transaction_date__year=year, transaction_date__month=month)
            |
            Q(transaction_date__isnull=True, created_at__year=year, created_at__month=month)
        )
    if agent_filter:
        try:
            stats_qs = stats_qs.filter(agent_id=int(agent_filter))
        except (ValueError, TypeError):
            pass
    if search_query:
        stats_qs = stats_qs.filter(_manage_orders_search_q(search_query)).distinct()
    stats_qs = _exclude_orders_by_customer_labels(stats_qs, exclude_customers)

    include_profit = request.user.is_superuser
    annotations = {
        'qty': Sum('quantity'),
        'revenue': Sum(F('selling_price') * F('quantity'), output_field=DecimalField()),
    }
    if include_profit:
        annotations['profit'] = Sum('profit')

    item_rows = (
        OrderItem.objects
        .filter(order__in=stats_qs)
        .exclude(order__status=Order.OrderStatus.CANCELLED)
        .values('product_id', 'product__name', 'product__display_order')
        .annotate(**annotations)
    )

    grouped = {}
    for row in item_rows:
        name = (row['product__name'] or '').strip() or 'Unknown product'
        # Prefer product_id so same-named products stay distinct; fall back to name.
        key = row['product_id'] if row['product_id'] is not None else name
        if key not in grouped:
            display_order = row['product__display_order']
            if display_order is None:
                display_order = 10**9
            grouped[key] = {
                'product': name,
                'display_order': display_order,
                'quantity': 0,
                'revenue': Decimal('0'),
                'profit': Decimal('0'),
            }
        grouped[key]['quantity'] += row['qty'] or 0
        grouped[key]['revenue'] += row['revenue'] or Decimal('0')
        if include_profit:
            grouped[key]['profit'] += row['profit'] or Decimal('0')

    total_qty = sum(v['quantity'] for v in grouped.values()) if grouped else 0
    total_revenue = sum(v['revenue'] for v in grouped.values()) if grouped else Decimal('0')
    total_profit = sum(v['profit'] for v in grouped.values()) if grouped else Decimal('0')

    def _margin_pct(profit, revenue):
        if not revenue:
            return None
        return round(float(profit / revenue * 100), 2)

    breakdown = []
    for data in grouped.values():
        qty = data['quantity']
        revenue = data['revenue']
        qty_pct = (qty / total_qty * 100) if total_qty else 0.0
        rev_pct = float(revenue / total_revenue * 100) if total_revenue else 0.0
        entry = {
            'product': data['product'],
            'quantity': int(qty),
            'percentage': round(qty_pct, 2),
            'revenue': float(revenue),
            'revenue_percentage': round(rev_pct, 2),
            'display_order': data['display_order'],
        }
        if include_profit:
            profit = data['profit']
            entry['profit'] = float(profit)
            entry['profit_margin'] = _margin_pct(profit, revenue)
        breakdown.append(entry)

    # Match product catalog ordering (display_order ascending, then name).
    breakdown.sort(key=lambda r: (r['display_order'], (r['product'] or '').casefold()))

    payload = {
        'total': int(total_qty),
        'total_revenue': float(total_revenue),
        'breakdown': breakdown,
        'excluded_customers': exclude_customers,
    }
    if include_profit:
        payload['total_profit'] = float(total_profit)
        payload['total_profit_margin'] = _margin_pct(total_profit, total_revenue)
    return JsonResponse(payload)


@staff_member_required
def api_get_order_items(request, order_id):
    """JSON API to fetch items for a specific order (Accordion)."""
    order = get_object_or_404(Order, pk=order_id)
    items = order.items.select_related('product').all()

    data = []
    for item in items:
        data.append({
            'product_name': item.product.name,
            'summary_name': item.product.order_display_name,
            'sku': item.product.sku or '-',
            'quantity': item.quantity,
            'selling_price': float(item.selling_price),
            'discount_amount': float(item.discount_amount or 0),
            'total': float(item.total_price),
            'profit': float(item.profit),
        })

    return JsonResponse({'items': data})


def _serialize_order_item_for_edit(item):
    unit_price = item.actual_unit_price if item.actual_unit_price is not None else item.selling_price
    product = item.product
    return {
        'id': item.id,
        'product_id': item.product_id,
        'name': product.order_display_name,
        'sku': product.sku or '',
        'quantity': item.quantity,
        'unit_price': str(unit_price),
        'selling_price': str(product.selling_price) if product.selling_price is not None else '',
        'price_tiers': product.price_tiers_payload(),
        'platform_price': str(item.platform_price) if item.platform_price is not None else '',
        'discount_amount': str(item.discount_amount or '0.00'),
    }


def _superuser_update_order_items(order, items_payload):
    """Replace/update order lines for superuser edit. Raises ValueError on validation failure."""
    if order.status == Order.OrderStatus.CANCELLED:
        raise ValueError('Cannot edit items on a cancelled order.')

    if not items_payload:
        raise ValueError('At least one order item is required.')

    product_ids = []
    for row in items_payload:
        try:
            product_ids.append(int(row.get('product_id')))
        except (TypeError, ValueError):
            continue
    if not product_ids:
        raise ValueError('Invalid order items.')

    products = Product.objects.filter(id__in=product_ids)
    product_map = {p.id: p for p in products}

    kept_item_ids = set()
    items_to_create = []

    for row in items_payload:
        try:
            product_id = int(row.get('product_id'))
        except (TypeError, ValueError):
            continue
        if product_id not in product_map:
            continue

        quantity = int(row.get('quantity') or 0)
        if quantity <= 0:
            continue

        product = product_map[product_id]
        try:
            unit_price = Decimal(str(row.get('unit_price') or row.get('actual_unit_price') or 0))
        except Exception:
            unit_price = product.selling_price or Decimal('0.00')
        if unit_price < 0:
            unit_price = Decimal('0.00')

        platform_price = None
        if row.get('platform_price') not in (None, ''):
            try:
                platform_price = Decimal(str(row.get('platform_price')))
            except Exception:
                platform_price = None
            if platform_price is not None and platform_price < 0:
                platform_price = None

        if platform_price is not None:
            discount_amount = _line_discount_from_prices(platform_price, unit_price, quantity)
        else:
            try:
                discount_amount = Decimal(str(row.get('discount_amount') or 0))
            except Exception:
                discount_amount = Decimal('0.00')
            if discount_amount < 0:
                discount_amount = Decimal('0.00')
            line_gross = unit_price * quantity
            if discount_amount > line_gross:
                discount_amount = line_gross

        landed_cost = product.base_cost if product.base_cost is not None else Decimal('0.00')

        item_id = row.get('id')
        existing_item = None
        if item_id not in (None, ''):
            try:
                existing_item = order.items.select_related('product').get(pk=int(item_id))
            except (OrderItem.DoesNotExist, ValueError, TypeError):
                existing_item = None

        if existing_item and existing_item.product_id == product_id:
            existing_item.quantity = quantity
            existing_item.selling_price = unit_price
            existing_item.actual_unit_price = unit_price
            existing_item.platform_price = platform_price
            existing_item.discount_amount = discount_amount
            existing_item.landed_cost = landed_cost
            existing_item.save()
            kept_item_ids.add(existing_item.id)
            continue

        items_to_create.append(
            OrderItem(
                order=order,
                product=product,
                quantity=quantity,
                selling_price=unit_price,
                landed_cost=landed_cost,
                platform_price=platform_price,
                actual_unit_price=unit_price,
                discount_amount=discount_amount,
            )
        )

    if not kept_item_ids and not items_to_create:
        raise ValueError('No valid order items.')

    for item in order.items.select_related('product').all():
        if item.id in kept_item_ids:
            continue
        if CommissionLedger.objects.filter(order_item=item).exists():
            raise ValueError(
                f'Cannot remove "{item.product.order_display_name}" — commission already recorded for this line.'
            )
        item.delete()

    for item in items_to_create:
        item.save()


@staff_member_required
def api_manage_order_edit_details(request, order_id):
    """
    GET: order header fields for the manage-orders edit modal.
    POST: update customer snapshot, channel, transaction date, payment, remarks (staff).
    Superusers may also update order items via an `items` array in the POST body.
    """
    order = get_object_or_404(
        Order.objects.prefetch_related('items__product__price_tiers'),
        pk=order_id,
    )

    if request.method == 'GET':
        data = {
            'id': order.id,
            'status': order.status,
            'status_display': order.get_status_display(),
            'is_manual_order': bool(order.created_by_id),
            'can_edit_items': request.user.is_superuser and order.status != Order.OrderStatus.CANCELLED,
            'sales_channel': order.sales_channel or '',
            'transaction_date': order.transaction_date.isoformat() if order.transaction_date else '',
            'company_name': order.company_name or '',
            'company_address': order.company_address or '',
            'customer_name': order.customer_name or '',
            'customer_phone': order.customer_phone or '',
            'shipping_address': order.shipping_address or '',
            'remarks': order.remarks or '',
            'payment_method': order.payment_method or '',
            'invoice_discount': str(order.invoice_discount or '0.00'),
        }
        if data['can_edit_items']:
            data['items'] = [_serialize_order_item_for_edit(item) for item in order.items.all()]
        return JsonResponse({'success': True, 'order': data})

    if request.method == 'POST':
        try:
            payload = json.loads(request.body or '{}')
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

        try:
            with transaction.atomic():
                if request.user.is_superuser and 'items' in payload:
                    _superuser_update_order_items(order, payload.get('items') or [])

                sc = payload.get('sales_channel', order.sales_channel)
                if sc not in dict(Order.SalesChannel.choices):
                    sc = Order.SalesChannel.WHATSAPP

                td_raw = payload.get('transaction_date')
                if td_raw in (None, '', False):
                    new_td = None
                else:
                    try:
                        new_td = datetime.strptime(str(td_raw)[:10], '%Y-%m-%d').date()
                    except (ValueError, TypeError):
                        new_td = order.transaction_date

                order.sales_channel = sc
                order.transaction_date = new_td
                order.company_name = (payload.get('company_name') or '').strip() or None
                order.company_address = (payload.get('company_address') or '').strip() or None
                order.customer_name = (payload.get('customer_name') or '').strip() or None
                order.customer_phone = (payload.get('customer_phone') or '').strip() or None
                order.shipping_address = (payload.get('shipping_address') or '').strip() or None
                order.remarks = (payload.get('remarks') or '').strip() or None
                order.payment_method = (payload.get('payment_method') or '').strip() or None
                if request.user.is_superuser and 'invoice_discount' in payload:
                    try:
                        invoice_discount = Decimal(str(payload.get('invoice_discount') or 0))
                    except Exception:
                        invoice_discount = Decimal('0.00')
                    if invoice_discount < 0:
                        invoice_discount = Decimal('0.00')
                    order.invoice_discount = invoice_discount
                order.save()
        except ValueError as exc:
            return JsonResponse({'success': False, 'error': str(exc)}, status=400)

        return JsonResponse({'success': True, 'message': 'Order updated'})

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


@staff_member_required
@transaction.atomic
def api_update_order_status(request, order_id):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid method'}, status=400)

    try:
        data = json.loads(request.body)
        new_status = data.get('status')

        if new_status not in Order.OrderStatus.values:
             return JsonResponse({'success': False, 'error': 'Invalid status'}, status=400)

        order = get_object_or_404(Order, pk=order_id)
        order.status = new_status
        order.save()

        return JsonResponse({'success': True, 'message': 'Status updated'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@staff_member_required
@transaction.atomic
def api_bulk_update_order_status(request):
    """
    POST: bulk update status for multiple orders.
    Body: { "order_ids": [...], "status": "TO_SHIP" }
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid method'}, status=400)

    try:
        data = json.loads(request.body or '{}')
        order_ids = data.get('order_ids') or []
        new_status = data.get('status')

        if not order_ids or not isinstance(order_ids, list):
            return JsonResponse({'success': False, 'error': 'No order IDs provided'}, status=400)
        if new_status not in Order.OrderStatus.values:
            return JsonResponse({'success': False, 'error': 'Invalid status'}, status=400)

        updated = Order.objects.filter(id__in=order_ids).update(status=new_status)
        return JsonResponse({'success': True, 'message': f'Status updated for {updated} order(s).'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@staff_member_required
@require_http_methods(['POST'])
def api_cash_bank_receipt_create(request):
    """
    Record a standalone cash received or bank transfer line for order exports.
    Body JSON: { "payment_type": "CASH"|"BANK", "received_from": str,
                 "transaction_date": "YYYY-MM-DD", "amount": number|string }
    """
    try:
        data = json.loads(request.body or '{}')
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    ptype = (data.get('payment_type') or '').strip().upper()
    if ptype not in ('CASH', 'BANK', 'LOAN'):
        return JsonResponse({'success': False, 'error': 'payment_type must be CASH, BANK, or LOAN'}, status=400)

    received_from = _title_case_received_from(data.get('received_from') or '')
    if not received_from:
        return JsonResponse({'success': False, 'error': 'received_from is required'}, status=400)

    date_str = (data.get('transaction_date') or '').strip()
    try:
        tx_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'transaction_date must be YYYY-MM-DD'}, status=400)

    raw_amount = data.get('amount')
    try:
        amount = Decimal(str(raw_amount))
    except Exception:
        return JsonResponse({'success': False, 'error': 'Invalid amount'}, status=400)
    if amount <= 0:
        return JsonResponse({'success': False, 'error': 'amount must be greater than zero'}, status=400)

    collected_by = _resolve_order_agent_user(
        agent_id=data.get('collected_by_id'),
        agent_username=data.get('collected_by'),
    )
    if not collected_by:
        return JsonResponse({'success': False, 'error': 'collected_by agent is required'}, status=400)

    entry = CashBankReceiptEntry.objects.create(
        payment_type=ptype,
        received_from=received_from,
        collected_by=collected_by,
        transaction_date=tx_date,
        amount=amount,
        recorded_by=request.user,
    )
    payload = {
        'success': True,
        'entry': {
            'id': entry.pk,
            'transaction_id': entry.transaction_id,
            'payment_type': entry.payment_type,
            'received_from': entry.received_from,
            'collected_by_id': entry.collected_by_id,
            'collected_by': entry.collected_by.username if entry.collected_by_id else '',
            'transaction_date': entry.transaction_date.isoformat(),
            'amount': str(entry.amount),
        },
    }
    if request.user.is_superuser:
        payload['financial'] = _order_financial_summary_from_request(request)
    return JsonResponse(payload)


@staff_member_required
def api_cash_bank_receipt_bulk_template(request):
    return _excel_attachment_response(
        cash_bank_receipt_template_bytes(),
        'cash_bank_receipt_upload_template.xlsx',
    )


@staff_member_required
@require_http_methods(['POST'])
@transaction.atomic
def api_cash_bank_receipt_bulk_upload(request):
    file_bytes, error_response = _read_uploaded_xlsx(request)
    if error_response:
        return error_response

    rows, errors = parse_cash_bank_receipt_upload(file_bytes)
    if errors:
        return JsonResponse({'success': False, 'errors': errors}, status=400)

    entries = []
    row_errors = []
    updated = 0
    for row in rows:
        collected_by = _resolve_order_agent_user(agent_username=row.get('collected_by', ''))
        if not collected_by:
            row_errors.append(f'Unknown collected by agent: {row.get("collected_by") or "(empty)"}')
            continue
        if row.get('is_update'):
            entry = CashBankReceiptEntry.objects.filter(transaction_id=row['transaction_id']).first()
            if not entry:
                row_errors.append(f'Unknown transaction ID: {row["transaction_id"]}')
                continue
            if entry.collected_by_id != collected_by.pk:
                entry.collected_by = collected_by
                entry.save(update_fields=['collected_by'])
                updated += 1
            continue
        entries.append(CashBankReceiptEntry(
            payment_type=row['payment_type'],
            received_from=_title_case_received_from(row['received_from']),
            collected_by=collected_by,
            transaction_date=row['transaction_date'],
            amount=row['amount'],
            recorded_by=request.user,
        ))
    if row_errors:
        return JsonResponse({'success': False, 'errors': row_errors}, status=400)
    if entries:
        _bulk_create_finance_entries(CashBankReceiptEntry, 'CB', entries)

    created = len(entries)
    if not created and not updated:
        return JsonResponse({'success': False, 'errors': ['No rows to import or update.']}, status=400)

    parts = []
    if updated:
        parts.append(f'updated {updated}')
    if created:
        parts.append(f'imported {created}')
    payload = {
        'success': True,
        'created': created,
        'updated': updated,
        'message': f'{" and ".join(parts).capitalize()} receipt(s).',
    }
    if request.user.is_superuser:
        payload['financial'] = _order_financial_summary_from_request(request)
    return JsonResponse(payload)


@staff_member_required
def api_cash_bank_received_from_suggestions(request):
    """
    Autocomplete for receipt 'received from':
    customer company name (preferred) or customer name, plus prior receipt payers.
    """
    search_query = (request.GET.get('search') or '').strip()
    seen = set()
    items = []

    def _add(label):
        label = _title_case_received_from(label)
        if not label:
            return
        key = label.casefold()
        if key in seen:
            return
        seen.add(key)
        items.append(label)

    customers = Customer.objects.all().order_by('company_name', 'name')
    if search_query:
        customers = customers.filter(
            Q(company_name__icontains=search_query) |
            Q(name__icontains=search_query) |
            Q(phone__icontains=search_query)
        )
    for customer in customers[:40]:
        # Prefer company name alone in the dropdown (user can still type freely).
        label = (customer.company_name or '').strip() or (customer.name or '').strip()
        _add(label)
        if len(items) >= 25:
            break

    if len(items) < 25:
        qs = (
            CashBankReceiptEntry.objects
            .exclude(received_from='')
            .values_list('received_from', flat=True)
            .distinct()
        )
        if search_query:
            qs = qs.filter(received_from__icontains=search_query)
        for name in qs.order_by('received_from')[:25]:
            _add(name)
            if len(items) >= 25:
                break

    return JsonResponse({'items': items[:25]})


@staff_member_required
def api_cash_received_breakdown(request):
    """Cash/bank receipt totals grouped by payer for the current dashboard filters. Superuser only."""
    if not request.user.is_superuser:
        return JsonResponse({'error': 'Forbidden'}, status=403)

    cash_qs = _scoped_cash_receipts_from_request(request)
    rows = (
        cash_qs
        .values('received_from', 'payment_type')
        .annotate(amount=Sum('amount'), entry_count=Count('id'))
        .order_by('-amount')
    )

    grouped = {}
    for row in rows:
        name = _title_case_received_from(row['received_from'] or 'Unknown')
        amount = row['amount'] or Decimal('0')
        if name not in grouped:
            grouped[name] = {
                'source': name,
                'amount': Decimal('0'),
                'cash': Decimal('0'),
                'bank': Decimal('0'),
                'loan': Decimal('0'),
                'entries': 0,
            }
        grouped[name]['amount'] += amount
        grouped[name]['entries'] += row['entry_count'] or 0
        if row['payment_type'] == CashBankReceiptEntry.PaymentType.CASH:
            grouped[name]['cash'] += amount
        elif row['payment_type'] == CashBankReceiptEntry.PaymentType.BANK:
            grouped[name]['bank'] += amount
        else:
            grouped[name]['loan'] += amount

    total = cash_qs.aggregate(t=Sum('amount'))['t'] or Decimal('0')

    breakdown = []
    for name, row in grouped.items():
        pct = float(row['amount'] / total * 100) if total else 0.0
        breakdown.append({
            'source': name,
            'amount': float(row['amount']),
            'cash': float(row['cash']),
            'bank': float(row['bank']),
            'loan': float(row['loan']),
            'entries': row['entries'],
            'percentage': round(pct, 2),
        })
    breakdown.sort(key=lambda r: r['amount'], reverse=True)

    return JsonResponse({
        'total': float(total),
        'breakdown': breakdown,
    })


@staff_member_required
def api_cash_received_transactions(request):
    """Cash/bank receipt entries for the transaction details modal, filter-scoped. Superuser only."""
    if not request.user.is_superuser:
        return JsonResponse({'error': 'Forbidden'}, status=403)

    type_labels = {
        CashBankReceiptEntry.PaymentType.CASH: 'Cash received',
        CashBankReceiptEntry.PaymentType.BANK: 'Bank transfer',
        CashBankReceiptEntry.PaymentType.LOAN: 'Loan repayment',
    }
    cash_qs = _scoped_cash_receipts_from_request(request)
    entries = cash_qs.select_related('collected_by').order_by('-transaction_date', '-id')
    transactions = []
    for entry in entries:
        transactions.append({
            'id': entry.pk,
            'transaction_id': entry.transaction_id or finance_entry_transaction_id('CB', entry.pk),
            'transaction_date': entry.transaction_date.isoformat(),
            'type': type_labels.get(entry.payment_type, entry.get_payment_type_display()),
            'type_code': entry.payment_type,
            'received_from': _title_case_received_from(entry.received_from or ''),
            'collected_by_id': entry.collected_by_id,
            'collected_by': entry.collected_by.username if entry.collected_by_id else '',
            'amount': float(entry.amount),
        })
    total = cash_qs.aggregate(t=Sum('amount'))['t'] or Decimal('0')
    return JsonResponse({
        'total': float(total),
        'transactions': transactions,
    })


@staff_member_required
def export_cash_received_transactions(request):
    """Export cash/bank receipt entries in the current dashboard filter scope. Superuser only."""
    if not request.user.is_superuser:
        return JsonResponse({'error': 'Forbidden'}, status=403)

    entries = (
        _scoped_cash_receipts_from_request(request)
        .select_related('collected_by')
        .order_by('-transaction_date', '-id')
    )
    data_rows = []
    for entry in entries:
        data_rows.append([
            entry.transaction_id or finance_entry_transaction_id('CB', entry.pk),
            CASH_BANK_TYPE_EXPORT_LABELS.get(entry.payment_type, entry.get_payment_type_display()),
            entry.received_from,
            entry.collected_by.username if entry.collected_by_id else '',
            entry.transaction_date.isoformat(),
            float(entry.amount),
        ])

    filename = f'cash_received_transactions_{timezone.now().strftime("%Y%m%d")}.xlsx'
    return _excel_attachment_response(
        cash_received_transactions_export_bytes(data_rows),
        filename,
    )


@staff_member_required
@require_http_methods(['POST'])
def api_cash_bank_receipt_update(request, entry_id):
    """Update an existing cash/bank/loan receipt entry. Superuser only."""
    if not request.user.is_superuser:
        return JsonResponse({'success': False, 'error': 'Forbidden'}, status=403)

    entry = get_object_or_404(CashBankReceiptEntry, pk=entry_id)

    try:
        data = json.loads(request.body or '{}')
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    ptype = (data.get('payment_type') or '').strip().upper()
    if ptype not in ('CASH', 'BANK', 'LOAN'):
        return JsonResponse({'success': False, 'error': 'payment_type must be CASH, BANK, or LOAN'}, status=400)

    received_from = _title_case_received_from(data.get('received_from') or '')
    if not received_from:
        return JsonResponse({'success': False, 'error': 'received_from is required'}, status=400)

    date_str = (data.get('transaction_date') or '').strip()
    try:
        tx_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'transaction_date must be YYYY-MM-DD'}, status=400)

    raw_amount = data.get('amount')
    try:
        amount = Decimal(str(raw_amount))
    except Exception:
        return JsonResponse({'success': False, 'error': 'Invalid amount'}, status=400)
    if amount <= 0:
        return JsonResponse({'success': False, 'error': 'amount must be greater than zero'}, status=400)

    collected_by = _resolve_order_agent_user(
        agent_id=data.get('collected_by_id'),
        agent_username=data.get('collected_by'),
    )
    if not collected_by:
        return JsonResponse({'success': False, 'error': 'collected_by agent is required'}, status=400)

    entry.payment_type = ptype
    entry.received_from = received_from
    entry.collected_by = collected_by
    entry.transaction_date = tx_date
    entry.amount = amount
    entry.save()

    return JsonResponse({
        'success': True,
        'entry': {
            'id': entry.pk,
            'transaction_id': entry.transaction_id,
            'payment_type': entry.payment_type,
            'received_from': entry.received_from,
            'collected_by_id': entry.collected_by_id,
            'collected_by': entry.collected_by.username if entry.collected_by_id else '',
            'transaction_date': entry.transaction_date.isoformat(),
            'amount': str(entry.amount),
        },
        'financial': _order_financial_summary_from_request(request),
    })


@staff_member_required
@require_http_methods(['POST'])
def api_cash_bank_receipt_delete(request, entry_id):
    """Delete a cash/bank/loan receipt entry. Superuser only."""
    if not request.user.is_superuser:
        return JsonResponse({'success': False, 'error': 'Forbidden'}, status=403)

    entry = get_object_or_404(CashBankReceiptEntry, pk=entry_id)
    entry.delete()

    total = _scoped_cash_receipts_from_request(request).aggregate(t=Sum('amount'))['t'] or Decimal('0')
    return JsonResponse({
        'success': True,
        'total': float(total),
        'financial': _order_financial_summary_from_request(request),
    })


@staff_member_required
def api_commission_paid_transactions(request):
    """Commission payment entries for the transaction details modal, filter-scoped. Superuser only."""
    if not request.user.is_superuser:
        return JsonResponse({'error': 'Forbidden'}, status=403)

    commission_qs = _scoped_commission_payments_from_request(request)
    entries = commission_qs.order_by('-payment_date', '-id')
    transactions = []
    for entry in entries:
        transactions.append({
            'id': entry.pk,
            'transaction_id': entry.transaction_id or finance_entry_transaction_id('CP', entry.pk),
            'payment_date': entry.payment_date.isoformat(),
            'paid_to': _title_case_received_from(entry.paid_to or ''),
            'notes': entry.notes or '',
            'amount': float(entry.amount),
        })
    total = commission_qs.aggregate(t=Sum('amount'))['t'] or Decimal('0')
    return JsonResponse({
        'total': float(total),
        'transactions': transactions,
    })


@staff_member_required
def api_revenue_adjustment_transactions(request):
    """Revenue adjustment entries for the view modal, filter-scoped. Superuser only."""
    if not request.user.is_superuser:
        return JsonResponse({'error': 'Forbidden'}, status=403)

    type_labels = {
        RevenueAdjustmentEntry.AdjustmentType.COMMISSION_RELEASED: 'Commission released',
        RevenueAdjustmentEntry.AdjustmentType.LOAN_INTEREST: 'Interest of loan',
    }
    adjustment_qs = _scoped_revenue_adjustments_from_request(request)
    entries = adjustment_qs.select_related('agent').order_by('-transaction_date', '-id')
    transactions = []
    for entry in entries:
        transactions.append({
            'id': entry.pk,
            'transaction_id': entry.transaction_id or finance_entry_transaction_id('RA', entry.pk),
            'transaction_date': entry.transaction_date.isoformat(),
            'type': type_labels.get(entry.adjustment_type, entry.get_adjustment_type_display()),
            'type_code': entry.adjustment_type,
            'agent_id': entry.agent_id,
            'agent': entry.agent.username if entry.agent_id else '',
            'reference': entry.reference or '',
            'amount': float(entry.amount),
        })
    total = adjustment_qs.aggregate(t=Sum('amount'))['t'] or Decimal('0')
    return JsonResponse({
        'total': float(total),
        'transactions': transactions,
    })


@staff_member_required
@require_http_methods(['POST'])
def api_agent_commission_payment_create(request):
    """
    Record commission paid to an agent for financial dashboard tracking.
    Body JSON: { "paid_to": str, "payment_date": "YYYY-MM-DD", "amount": number|string, "notes": str? }
    """
    if not request.user.is_superuser:
        return JsonResponse({'success': False, 'error': 'Forbidden'}, status=403)

    try:
        data = json.loads(request.body or '{}')
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    paid_to = (data.get('paid_to') or '').strip()
    if not paid_to:
        return JsonResponse({'success': False, 'error': 'paid_to is required'}, status=400)

    date_str = (data.get('payment_date') or '').strip()
    try:
        payment_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'payment_date must be YYYY-MM-DD'}, status=400)

    raw_amount = data.get('amount')
    try:
        amount = Decimal(str(raw_amount))
    except Exception:
        return JsonResponse({'success': False, 'error': 'Invalid amount'}, status=400)
    if amount <= 0:
        return JsonResponse({'success': False, 'error': 'amount must be greater than zero'}, status=400)

    notes = (data.get('notes') or '').strip()

    entry = AgentCommissionPaymentEntry.objects.create(
        paid_to=paid_to,
        payment_date=payment_date,
        amount=amount,
        notes=notes,
        recorded_by=request.user,
    )
    financial = _order_financial_summary_from_request(request)
    return JsonResponse({
        'success': True,
        'entry': {
            'id': entry.pk,
            'transaction_id': entry.transaction_id,
            'paid_to': entry.paid_to,
            'payment_date': entry.payment_date.isoformat(),
            'amount': str(entry.amount),
            'notes': entry.notes,
        },
        'financial': financial,
    })


@staff_member_required
@require_http_methods(['POST'])
def api_agent_commission_payment_update(request, entry_id):
    """Update an existing commission payment entry. Superuser only."""
    if not request.user.is_superuser:
        return JsonResponse({'success': False, 'error': 'Forbidden'}, status=403)

    entry = get_object_or_404(AgentCommissionPaymentEntry, pk=entry_id)

    try:
        data = json.loads(request.body or '{}')
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    paid_to = (data.get('paid_to') or '').strip()
    if not paid_to:
        return JsonResponse({'success': False, 'error': 'paid_to is required'}, status=400)

    date_str = (data.get('payment_date') or '').strip()
    try:
        payment_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'payment_date must be YYYY-MM-DD'}, status=400)

    raw_amount = data.get('amount')
    try:
        amount = Decimal(str(raw_amount))
    except Exception:
        return JsonResponse({'success': False, 'error': 'Invalid amount'}, status=400)
    if amount <= 0:
        return JsonResponse({'success': False, 'error': 'amount must be greater than zero'}, status=400)

    notes = (data.get('notes') or '').strip()

    entry.paid_to = paid_to
    entry.payment_date = payment_date
    entry.amount = amount
    entry.notes = notes
    entry.save()

    financial = _order_financial_summary_from_request(request)
    return JsonResponse({
        'success': True,
        'entry': {
            'id': entry.pk,
            'transaction_id': entry.transaction_id,
            'paid_to': entry.paid_to,
            'payment_date': entry.payment_date.isoformat(),
            'amount': str(entry.amount),
            'notes': entry.notes,
        },
        'financial': financial,
    })


@staff_member_required
@require_http_methods(['POST'])
def api_agent_commission_payment_delete(request, entry_id):
    """Delete an existing commission payment entry. Superuser only."""
    if not request.user.is_superuser:
        return JsonResponse({'success': False, 'error': 'Forbidden'}, status=403)

    entry = get_object_or_404(AgentCommissionPaymentEntry, pk=entry_id)
    entry.delete()

    total = _scoped_commission_payments_from_request(request).aggregate(t=Sum('amount'))['t'] or Decimal('0')
    return JsonResponse({
        'success': True,
        'total': float(total),
        'financial': _order_financial_summary_from_request(request),
    })


def _revenue_adjustment_payload_entry(entry):
    return {
        'id': entry.pk,
        'transaction_id': entry.transaction_id,
        'adjustment_type': entry.adjustment_type,
        'agent_id': entry.agent_id,
        'agent': entry.agent.username if entry.agent_id else '',
        'reference': entry.reference,
        'transaction_date': entry.transaction_date.isoformat(),
        'amount': str(entry.amount),
    }


def _revenue_adjustment_agent_or_error(data):
    agent = _resolve_order_agent_user(
        agent_id=data.get('agent_id'),
        agent_username=data.get('agent'),
    )
    if not agent:
        return None, JsonResponse({'success': False, 'error': 'agent is required'}, status=400)
    return agent, None


@staff_member_required
@require_http_methods(['POST'])
def api_revenue_adjustment_create(request):
    """
    Record a standalone revenue adjustment line for order exports.
    Body JSON: { "adjustment_type": "COMMISSION_RELEASED"|"LOAN_INTEREST",
                 "agent_id": int, "agent": str, "reference": str,
                 "transaction_date": "YYYY-MM-DD", "amount": number|string }
    """
    if not request.user.is_superuser:
        return JsonResponse({'success': False, 'error': 'Forbidden'}, status=403)

    try:
        data = json.loads(request.body or '{}')
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    adj_type = (data.get('adjustment_type') or '').strip().upper()
    if adj_type not in ('COMMISSION_RELEASED', 'LOAN_INTEREST'):
        return JsonResponse(
            {'success': False, 'error': 'adjustment_type must be COMMISSION_RELEASED or LOAN_INTEREST'},
            status=400,
        )

    reference = (data.get('reference') or '').strip()
    if not reference:
        return JsonResponse({'success': False, 'error': 'reference is required'}, status=400)

    date_str = (data.get('transaction_date') or '').strip()
    try:
        tx_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'transaction_date must be YYYY-MM-DD'}, status=400)

    raw_amount = data.get('amount')
    try:
        amount = Decimal(str(raw_amount))
    except Exception:
        return JsonResponse({'success': False, 'error': 'Invalid amount'}, status=400)
    if amount <= 0:
        return JsonResponse({'success': False, 'error': 'amount must be greater than zero'}, status=400)

    agent, error_response = _revenue_adjustment_agent_or_error(data)
    if error_response:
        return error_response

    entry = RevenueAdjustmentEntry.objects.create(
        adjustment_type=adj_type,
        agent=agent,
        reference=reference,
        transaction_date=tx_date,
        amount=amount,
        recorded_by=request.user,
    )
    return JsonResponse({
        'success': True,
        'entry': _revenue_adjustment_payload_entry(entry),
    })


@staff_member_required
@require_http_methods(['POST'])
def api_revenue_adjustment_update(request, entry_id):
    """Update an existing revenue adjustment entry. Superuser only."""
    if not request.user.is_superuser:
        return JsonResponse({'success': False, 'error': 'Forbidden'}, status=403)

    entry = get_object_or_404(RevenueAdjustmentEntry, pk=entry_id)

    try:
        data = json.loads(request.body or '{}')
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    adj_type = (data.get('adjustment_type') or '').strip().upper()
    if adj_type not in ('COMMISSION_RELEASED', 'LOAN_INTEREST'):
        return JsonResponse(
            {'success': False, 'error': 'adjustment_type must be COMMISSION_RELEASED or LOAN_INTEREST'},
            status=400,
        )

    reference = (data.get('reference') or '').strip()
    if not reference:
        return JsonResponse({'success': False, 'error': 'reference is required'}, status=400)

    date_str = (data.get('transaction_date') or '').strip()
    try:
        tx_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'transaction_date must be YYYY-MM-DD'}, status=400)

    raw_amount = data.get('amount')
    try:
        amount = Decimal(str(raw_amount))
    except Exception:
        return JsonResponse({'success': False, 'error': 'Invalid amount'}, status=400)
    if amount <= 0:
        return JsonResponse({'success': False, 'error': 'amount must be greater than zero'}, status=400)

    agent, error_response = _revenue_adjustment_agent_or_error(data)
    if error_response:
        return error_response

    entry.adjustment_type = adj_type
    entry.agent = agent
    entry.reference = reference
    entry.transaction_date = tx_date
    entry.amount = amount
    entry.save()

    return JsonResponse({
        'success': True,
        'entry': _revenue_adjustment_payload_entry(entry),
    })


@staff_member_required
@require_http_methods(['POST'])
def api_revenue_adjustment_delete(request, entry_id):
    """Delete an existing revenue adjustment entry. Superuser only."""
    if not request.user.is_superuser:
        return JsonResponse({'success': False, 'error': 'Forbidden'}, status=403)

    entry = get_object_or_404(RevenueAdjustmentEntry, pk=entry_id)
    entry.delete()

    total = _scoped_revenue_adjustments_from_request(request).aggregate(t=Sum('amount'))['t'] or Decimal('0')
    return JsonResponse({
        'success': True,
        'total': float(total),
    })


@staff_member_required
def api_agent_commission_payment_bulk_template(request):
    if not request.user.is_superuser:
        return JsonResponse({'error': 'Forbidden'}, status=403)
    return _excel_attachment_response(
        commission_payment_template_bytes(),
        'commission_paid_upload_template.xlsx',
    )


@staff_member_required
@require_http_methods(['POST'])
@transaction.atomic
def api_agent_commission_payment_bulk_upload(request):
    if not request.user.is_superuser:
        return JsonResponse({'success': False, 'error': 'Forbidden'}, status=403)

    file_bytes, error_response = _read_uploaded_xlsx(request)
    if error_response:
        return error_response

    rows, errors = parse_commission_payment_upload(file_bytes)
    if errors:
        return JsonResponse({'success': False, 'errors': errors}, status=400)

    entries = [
        AgentCommissionPaymentEntry(
            paid_to=_title_case_received_from(row['paid_to']),
            payment_date=row['payment_date'],
            amount=row['amount'],
            notes=row['notes'],
            recorded_by=request.user,
        )
        for row in rows
    ]
    _bulk_create_finance_entries(AgentCommissionPaymentEntry, 'CP', entries)

    return JsonResponse({
        'success': True,
        'created': len(entries),
        'message': f'Imported {len(entries)} commission payment(s).',
        'financial': _order_financial_summary_from_request(request),
    })


@staff_member_required
def api_revenue_adjustment_bulk_template(request):
    if not request.user.is_superuser:
        return JsonResponse({'error': 'Forbidden'}, status=403)
    return _excel_attachment_response(
        revenue_adjustment_template_bytes(),
        'revenue_adjustment_upload_template.xlsx',
    )


@staff_member_required
@require_http_methods(['POST'])
@transaction.atomic
def api_revenue_adjustment_bulk_upload(request):
    if not request.user.is_superuser:
        return JsonResponse({'success': False, 'error': 'Forbidden'}, status=403)

    file_bytes, error_response = _read_uploaded_xlsx(request)
    if error_response:
        return error_response

    rows, errors = parse_revenue_adjustment_upload(file_bytes)
    if errors:
        return JsonResponse({'success': False, 'errors': errors}, status=400)

    entries = []
    row_errors = []
    for row in rows:
        agent = _resolve_order_agent_user(agent_username=row.get('agent', ''))
        if not agent:
            row_errors.append(f'Unknown agent: {row.get("agent") or "(empty)"}')
            continue
        entries.append(RevenueAdjustmentEntry(
            adjustment_type=row['adjustment_type'],
            agent=agent,
            reference=row['reference'],
            transaction_date=row['transaction_date'],
            amount=row['amount'],
            recorded_by=request.user,
        ))
    if row_errors:
        return JsonResponse({'success': False, 'errors': row_errors}, status=400)
    if not entries:
        return JsonResponse({'success': False, 'errors': ['No rows to import.']}, status=400)
    _bulk_create_finance_entries(RevenueAdjustmentEntry, 'RA', entries)

    return JsonResponse({
        'success': True,
        'created': len(entries),
        'message': f'Imported {len(entries)} revenue line(s).',
    })


@staff_member_required
@require_http_methods(['POST'])
def export_selected_orders(request):
    """
    Export selected orders as an itemized CSV (one row per OrderItem).
    Accepts JSON body: { "order_ids": ["id1", "id2", ...] }.
    """
    try:
        data = json.loads(request.body)
        order_ids = data.get('order_ids') or []
        agent_filter = (data.get('agent') or '').strip()
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON or missing order_ids'}, status=400)

    if not order_ids or not isinstance(order_ids, list):
        return JsonResponse({'success': False, 'error': 'No order IDs provided'}, status=400)

    # Limit to avoid huge exports
    order_ids = list(set(str(oid).strip() for oid in order_ids if oid))[:500]

    orders = list(
        Order.objects.filter(id__in=order_ids)
        .select_related('agent', 'created_by')
        .prefetch_related('items__product')
    )
    orders.sort(key=lambda o: (_logical_order_date(o) or datetime.min.date(), o.created_at))

    rows = []
    for order in orders:
        salesteam_username = order.created_by.username if order.created_by_id else ''
        customer_name = (
            (order.customer_name and order.customer_name.strip())
            or (order.agent.get_full_name() and order.agent.get_full_name().strip())
            or order.agent.username
        )
        order_date_obj = _logical_order_date(order)
        month_key = order_date_obj.strftime('%Y-%m') if order_date_obj else ''

        for item in order.items.all():
            product = item.product
            base_cost = product.saved_base_cost if (product.saved_base_cost is not None) else item.landed_cost
            platform_price = item.platform_price if item.platform_price is not None else ''
            actual_received = item.actual_unit_price if item.actual_unit_price is not None else item.selling_price
            line_revenue = actual_received * item.quantity
            rows.append({
                'month_key': month_key,
                'sort_date': order_date_obj,
                'values': [
                    order.id,
                    order_date_obj or '',
                    salesteam_username,
                    customer_name or '',
                    product.name or '',
                    float(base_cost) if base_cost is not None else '',
                    float(platform_price) if platform_price != '' else '',
                    float(actual_received),
                    item.quantity,
                    float(line_revenue),
                    float(item.profit),
                ],
            })

    dates = [d for d in (_logical_order_date(o) for o in orders) if d is not None]
    if dates:
        d_min, d_max = min(dates), max(dates)
        receipts = CashBankReceiptEntry.objects.filter(
            transaction_date__gte=d_min,
            transaction_date__lte=d_max,
        )
        receipts = _filter_cash_receipts_for_agent(receipts, agent_filter)
        adjustments = RevenueAdjustmentEntry.objects.filter(
            transaction_date__gte=d_min,
            transaction_date__lte=d_max,
        )
        commission_payments = AgentCommissionPaymentEntry.objects.filter(
            payment_date__gte=d_min,
            payment_date__lte=d_max,
        )
    else:
        receipts = CashBankReceiptEntry.objects.none()
        adjustments = RevenueAdjustmentEntry.objects.none()
        commission_payments = AgentCommissionPaymentEntry.objects.none()
    rows = _merge_sorted_export_rows(
        rows,
        _cash_bank_receipt_export_rows(receipts),
        _revenue_adjustment_export_rows(adjustments),
        _agent_commission_payment_export_rows(commission_payments),
    )

    return _excel_response_for_order_rows('orders_export.xlsx', rows)


@staff_member_required
def export_orders_range(request):
    """
    Export all order items whose logical order date (transaction_date or created_at)
    falls within the given date range.
    GET params:
        start_date, end_date in YYYY-MM-DD format (at least one required).
        status, agent — optional; same as Order Management list filters.
    """
    start_str = request.GET.get('start_date') or ''
    end_str = request.GET.get('end_date') or ''
    status_filter = (request.GET.get('status') or '').strip()
    agent_filter = (request.GET.get('agent') or '').strip()

    if not start_str and not end_str:
        return HttpResponse("start_date or end_date is required.", status=400)

    start_date = None
    end_date = None
    try:
        if start_str:
            start_date = datetime.strptime(start_str, '%Y-%m-%d').date()
        if end_str:
            end_date = datetime.strptime(end_str, '%Y-%m-%d').date()
    except ValueError:
        return HttpResponse("Invalid date format. Use YYYY-MM-DD.", status=400)

    orders = Order.objects.select_related('agent', 'created_by').prefetch_related('items__product')

    if start_date:
        orders = orders.filter(
            Q(transaction_date__gte=start_date)
            |
            Q(transaction_date__isnull=True, created_at__date__gte=start_date)
        )
    if end_date:
        orders = orders.filter(
            Q(transaction_date__lte=end_date)
            |
            Q(transaction_date__isnull=True, created_at__date__lte=end_date)
        )

    orders = _apply_order_status_agent_filters(orders, status_filter, agent_filter)

    # Sort by logical order date oldest -> newest
    # (transaction_date when present, otherwise created_at)
    orders = sorted(
        list(orders),
        key=lambda o: (o.transaction_date or (o.created_at.date() if o.created_at else datetime.min.date()), o.created_at)
    )

    filename_parts = ["orders_range"]
    if start_date:
        filename_parts.append(start_date.strftime('%Y%m%d'))
    if end_date:
        filename_parts.append(end_date.strftime('%Y%m%d'))
    filename = f'{"_".join(filename_parts)}.xlsx'

    rows = []
    for order in orders:
        salesteam_username = order.created_by.username if order.created_by_id else ''
        customer_name = (
            (order.customer_name and order.customer_name.strip())
            or (order.agent.get_full_name() and order.agent.get_full_name().strip())
            or order.agent.username
        )
        order_date_obj = _logical_order_date(order)
        month_key = order_date_obj.strftime('%Y-%m') if order_date_obj else ''

        for item in order.items.all():
            product = item.product
            base_cost = getattr(product, 'saved_base_cost', None)
            if base_cost is None:
                base_cost = item.landed_cost
            platform_price = item.platform_price if item.platform_price is not None else ''
            actual_received = item.actual_unit_price if item.actual_unit_price is not None else item.selling_price
            line_revenue = actual_received * item.quantity
            rows.append({
                'month_key': month_key,
                'sort_date': order_date_obj,
                'values': [
                    order.id,
                    order_date_obj or '',
                    salesteam_username,
                    customer_name or '',
                    product.name or '',
                    float(base_cost) if base_cost is not None else '',
                    float(platform_price) if platform_price != '' else '',
                    float(actual_received),
                    item.quantity,
                    float(line_revenue),
                    float(item.profit),
                ],
            })

    receipts = CashBankReceiptEntry.objects.all()
    if start_date:
        receipts = receipts.filter(transaction_date__gte=start_date)
    if end_date:
        receipts = receipts.filter(transaction_date__lte=end_date)
    receipts = _filter_cash_receipts_for_agent(receipts, agent_filter)

    adjustments = RevenueAdjustmentEntry.objects.all()
    if start_date:
        adjustments = adjustments.filter(transaction_date__gte=start_date)
    if end_date:
        adjustments = adjustments.filter(transaction_date__lte=end_date)

    commission_payments = AgentCommissionPaymentEntry.objects.all()
    if start_date:
        commission_payments = commission_payments.filter(payment_date__gte=start_date)
    if end_date:
        commission_payments = commission_payments.filter(payment_date__lte=end_date)

    rows = _merge_sorted_export_rows(
        rows,
        _cash_bank_receipt_export_rows(receipts),
        _revenue_adjustment_export_rows(adjustments),
        _agent_commission_payment_export_rows(commission_payments),
    )

    return _excel_response_for_order_rows(filename, rows)


@login_required
def api_prepare_checkout(request):
    """
    Receives cart JSON, validates items/prices, and stores the checkout payload in Session.
    """
    if request.method != 'POST' or not request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({'success': False, 'error': 'Invalid request.'}, status=400)

    try:
        data = json.loads(request.body)
        cart_items = data.get('cart', [])

        if not cart_items:
            return JsonResponse({'success': False, 'error': 'Cart is empty.'}, status=400)

        product_ids = [item.get('id') for item in cart_items]
        products = Product.objects.filter(id__in=product_ids).prefetch_related('price_tiers')
        product_map = {p.id: p for p in products}

        checkout_cart = []

        max_commission_data = request.user.user_groups.aggregate(Max('commission_percentage'))
        agent_commission_percent = max_commission_data['commission_percentage__max'] or Decimal('0.00')
        is_agent = agent_commission_percent > 0

        for item in cart_items:
            p_id = item.get('id')
            quantity = int(item.get('quantity', 0))

            if quantity <= 0: continue
            if p_id not in product_map: continue

            product = product_map[p_id]
            selling_price = product.get_price_for_quantity(quantity)
            selling_price = selling_price if selling_price is not None else Decimal('0.00')
            base_cost = product.base_cost if product.base_cost is not None else Decimal('0.00')

            estimated_commission = Decimal('0.00')
            if is_agent:
                if product.profit_margin is not None:
                    profit_base = selling_price * (product.profit_margin / Decimal('100.00'))
                elif base_cost is not None:
                    profit_base = selling_price - base_cost
                else:
                    profit_base = Decimal('0.00')

                if profit_base > 0:
                    estimated_commission = (profit_base * (agent_commission_percent / Decimal('100.00'))) * quantity

            checkout_cart.append({
                'product_id': product.id,
                'name': product.name,
                'sku': product.sku or '-',
                'quantity': quantity,
                'selling_price': str(selling_price),
                'base_cost': str(base_cost),
                'total_price': str(selling_price * quantity),
                'total_commission': str(estimated_commission),
                'img_url': product.featured_image.image.url if product.featured_image else None
            })

        if not checkout_cart:
            return JsonResponse({'success': False, 'error': 'No valid products found.'}, status=400)

        request.session['checkout_data'] = checkout_cart
        return JsonResponse({'success': True, 'redirect_url': reverse('order:checkout_confirmation')})

    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@login_required
def checkout_confirmation_view(request):
    """
    Displays the Checkout Confirmation page using data from Session.
    """
    checkout_data = request.session.get('checkout_data')

    if not checkout_data:
        messages.error(request, "Your checkout session has expired. Please try again.")
        return redirect('order:place_order')

    total_amount = Decimal('0.00')
    total_commission = Decimal('0.00')
    formatted_items = []

    for item in checkout_data:
        t_price = Decimal(item['total_price'])
        t_comm = Decimal(item.get('total_commission', item.get('total_profit', '0.00')))

        total_amount += t_price
        total_commission += t_comm

        formatted_items.append({
            **item,
            'selling_price': Decimal(item['selling_price']),
            'total_price': t_price,
            'total_commission': t_comm
        })

    is_agent = request.user.user_groups.filter(commission_percentage__gt=0).exists()

    context = {
        'items': formatted_items,
        'total_amount': total_amount,
        'total_commission': total_commission,
        'is_agent': is_agent
    }
    return render(request, 'order/checkout.html', context)


@login_required
@transaction.atomic
def api_confirm_checkout(request):
    """
    Finalizes the order using the data stored in Session.
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request.'}, status=400)

    checkout_data = request.session.get('checkout_data')
    if not checkout_data:
        return JsonResponse({'success': False, 'error': 'Session expired.'}, status=400)

    try:
        order = Order.objects.create(
            agent=request.user,
            status=Order.OrderStatus.PENDING
        )

        items_to_create = []

        for item in checkout_data:
            qty = int(item['quantity'])
            sp = Decimal(item['selling_price'])
            lc = Decimal(item['base_cost'])

            db_profit = (sp - lc) * qty

            items_to_create.append(OrderItem(
                order=order,
                product_id=item['product_id'],
                quantity=qty,
                selling_price=sp,
                landed_cost=lc,
                profit=db_profit
            ))

        for item in items_to_create:
            item.save()

        del request.session['checkout_data']

        return JsonResponse({
            'success': True,
            'redirect_url': reverse('order:order_success', kwargs={'order_id': order.id})
        })

    except Exception as e:
        transaction.set_rollback(True)
        return JsonResponse({'success': False, 'error': str(e)}, status=500)

@login_required
def payment_view(request, order_id):
    order = get_object_or_404(Order, id=order_id, agent=request.user)

    if order.status != Order.OrderStatus.TO_PAY:
        messages.error(request, "This order is not eligible for payment.")
        return redirect('user:profile')

    if request.method == 'POST':
        method_id = request.POST.get('payment_method_id')
        try:
            payment_option = PaymentOption.objects.get(id=method_id, is_active=True)
        except (PaymentOption.DoesNotExist, ValueError):
            messages.error(request, "Invalid payment method selected.")
            return redirect('user:profile')

        if payment_option.option_type == 'GATEWAY':
            amount_rm = sum(item.selling_price * item.quantity for item in order.items.all())
            if amount_rm <= 0:
                messages.error(request, "Invalid order amount.")
                return redirect('user:profile')

            config = SiteSetting.objects.first()
            if not config or not config.payment_enabled:
                messages.error(request, "Online payments are currently disabled in settings.")
                return redirect('user:profile')

            if config.payment_provider == 'SENANGPAY':
                return _initiate_order_senangpay(request, order, amount_rm, config)
            else:
                messages.error(request, f"Provider {config.payment_provider} not supported.")
                return redirect('user:profile')

        elif payment_option.option_type == 'COD':
            order.payment_method = payment_option.name
            order.status = Order.OrderStatus.TO_SHIP
            order.save()
            messages.success(request, f"Order confirmed! Payment method: {payment_option.name}. Please pay upon delivery.")
            return redirect('user:profile')

        elif payment_option.option_type == 'MANUAL':
            order.payment_method = payment_option.name
            order.status = Order.OrderStatus.TO_SHIP
            order.save()
            messages.success(request, f"Order submitted. Please follow the instructions for {payment_option.name}.")
            return redirect('user:profile')

    messages.error(request, "Invalid request method.")
    return redirect('user:profile')


def _initiate_order_senangpay(request, order, amount_rm, config):
    amount_str = f"{amount_rm:.2f}"
    merchant_id = str(config.payment_category_code).strip()
    secret_key = str(config.payment_api_key).strip()

    detail = f"Order_{order.id}"
    order_id_ref = str(order.id)

    data_to_hash = f"{secret_key}{detail}{amount_str}{order_id_ref}"
    hashed_value = hashlib.md5(data_to_hash.encode()).hexdigest()

    name = order.agent.username
    email = order.agent.email
    phone = str(order.agent.phone_number).replace('+', '') if order.agent.phone_number else ''

    params = {
        'detail': detail,
        'amount': amount_str,
        'order_id': order_id_ref,
        'name': name,
        'email': email,
        'phone': phone,
        'hash': hashed_value,
    }

    query_string = urllib.parse.urlencode(params)
    base_url = config.payment_gateway_url.strip().rstrip('/')
    payment_url = f"{base_url}/{merchant_id}?{query_string}"

    return redirect(payment_url)


def payment_callback_view(request):
    status_id = request.GET.get('status_id')
    order_id = request.GET.get('order_id')
    msg = request.GET.get('msg')
    transaction_id = request.GET.get('transaction_id')
    received_hash = request.GET.get('hash')

    config = SiteSetting.objects.first()
    secret_key = str(config.payment_api_key).strip()

    data_to_verify = f"{secret_key}{status_id}{order_id}{transaction_id}{msg}"
    expected_hash = hashlib.md5(data_to_verify.encode()).hexdigest()

    if received_hash != expected_hash:
        messages.error(request, "Security verification failed (Invalid Hash).")
        return redirect('user:profile')

    if status_id == '1':
        try:
            order = Order.objects.get(id=order_id)
            if order.status == Order.OrderStatus.TO_PAY:
                order.status = Order.OrderStatus.TO_SHIP
                order.save()
                messages.success(request, f"Payment successful! Order #{order.id} is now being processed.")
            else:
                messages.info(request, f"Order #{order.id} payment status check completed.")
        except Order.DoesNotExist:
            messages.error(request, "Order not found during payment callback.")
    else:
        messages.error(request, f"Payment failed: {msg}")

    return redirect('user:profile')


@csrf_exempt
def payment_webhook_view(request):
    if request.method == 'POST':
        data = request.POST
        status_id = data.get('status_id')
        order_id = data.get('order_id')
        msg = data.get('msg')
        transaction_id = data.get('transaction_id')
        received_hash = data.get('hash')

        config = SiteSetting.objects.first()
        secret_key = str(config.payment_api_key).strip()
        data_to_verify = f"{secret_key}{status_id}{order_id}{transaction_id}{msg}"
        expected_hash = hashlib.md5(data_to_verify.encode()).hexdigest()

        if received_hash != expected_hash:
            return HttpResponse("Invalid Hash", status=403)

        try:
            order = Order.objects.get(id=order_id)
            if status_id == '1' and order.status == Order.OrderStatus.TO_PAY:
                order.status = Order.OrderStatus.TO_SHIP
                order.save()
            return HttpResponse("OK")
        except Order.DoesNotExist:
            return HttpResponse("Order Not Found", status=404)

    return HttpResponse("Invalid Method", status=405)

def _parse_export_periods(request):
    """Selected year-months. Repeated period=YYYY-MM, or a single month and year."""
    periods = []
    seen = set()
    for raw in request.GET.getlist('period'):
        parts = (raw or '').strip().split('-')
        if len(parts) != 2:
            continue
        try:
            year = int(parts[0])
            month = int(parts[1])
        except ValueError:
            continue
        if year < 1900 or year > 9999 or not 1 <= month <= 12:
            continue
        key = (year, month)
        if key not in seen:
            seen.add(key)
            periods.append(key)
    if periods:
        periods.sort()
        return periods
    now = timezone.now()
    try:
        month = int(request.GET.get('month') or now.month)
        year = int(request.GET.get('year') or now.year)
    except (TypeError, ValueError):
        return [(now.year, now.month)]
    if year < 1900 or year > 9999 or not 1 <= month <= 12:
        return [(now.year, now.month)]
    return [(year, month)]


def _order_statement_filename(periods, simple=False):
    if len(periods) == 1:
        year, month = periods[0]
        stem = f'order_statement_{year}_{month:02d}'
    else:
        joined = '_'.join(f'{year}_{month:02d}' for year, month in periods)
        stem = f'order_statement_{joined}'
    if simple:
        stem += '_simple'
    return f'{stem}.xlsx'


def _filter_dates_in_periods(qs, field, periods):
    period_q = Q()
    for year, month in periods:
        period_q |= Q(**{f'{field}__year': year, f'{field}__month': month})
    return qs.filter(period_q)


@staff_member_required
def export_order_statement(request):
    try:
        periods = _parse_export_periods(request)
        status_filter = (request.GET.get('status') or '').strip()
        agent_filter = (request.GET.get('agent') or '').strip()
        simple_report = (request.GET.get('simple_report') or '').strip().lower() in ('1', 'true', 'yes', 'on')
        usd_rate = None
        if simple_report:
            usd_rate = _parse_positive_decimal(request.GET.get('usd_rate'))
            if usd_rate is None:
                return HttpResponse('Enter a convert rate greater than zero.', status=400)

        order_period_q = Q()
        for year, month in periods:
            order_period_q |= (
                Q(transaction_date__year=year, transaction_date__month=month)
                | Q(transaction_date__isnull=True, created_at__year=year, created_at__month=month)
            )
        orders = Order.objects.filter(order_period_q).select_related('agent', 'created_by').prefetch_related('items__product')

        orders = _apply_order_status_agent_filters(orders, status_filter, agent_filter)
        orders = orders.order_by('transaction_date', 'created_at', 'id')

        rows = []
        simple_rows = []
        # Exclusions apply only to this simple report. The full statement below
        # keeps each order line's stored quantity, revenue, and profit.
        exclusion_remaining = {}
        if simple_report:
            exclusion_remaining = load_exclusion_remaining(
                orders.values_list('id', flat=True)
            )

        for order in orders:
            items = list(order.items.all())
            salesteam_username = order.created_by.username if order.created_by_id else ''
            customer_name = (
                (order.customer_name and order.customer_name.strip())
                or (order.agent.get_full_name() and order.agent.get_full_name().strip())
                or order.agent.username
            )
            order_date = order.transaction_date or (order.created_at.date() if order.created_at else None)
            month_key = order_date.strftime('%Y-%m') if hasattr(order_date, 'strftime') else ''

            for item in items:
                product = item.product
                if simple_report:
                    export_quantity = take_export_quantity(
                        exclusion_remaining,
                        order.id,
                        product.id,
                        item.quantity,
                    )
                    if export_quantity is None:
                        continue
                    reference_price = product.reference_price
                    simple_rows.append({
                        'month_key': month_key,
                        'sort_date': order_date,
                        'order_id': order.id,
                        'salesteam': salesteam_username,
                        'customer': customer_name or '',
                        'product': product.name or '',
                        'sku': product.sku or '',
                        'price': float(reference_price) if reference_price is not None else None,
                        'quantity': export_quantity,
                    })
                    continue
                base_cost = getattr(product, 'saved_base_cost', None)
                if base_cost is None:
                    base_cost = item.landed_cost
                platform_price = item.platform_price if item.platform_price is not None else ''
                actual_received = item.actual_unit_price if item.actual_unit_price is not None else item.selling_price
                line_revenue = actual_received * item.quantity
                rows.append({
                    'month_key': month_key,
                    'sort_date': order_date,
                    'values': [
                        order.id,
                        order_date or '',
                        salesteam_username,
                        customer_name or '',
                        product.name or '',
                        float(base_cost) if base_cost is not None else '',
                        float(platform_price) if platform_price != '' else '',
                        float(actual_received),
                        item.quantity,
                        float(line_revenue),
                        float(item.profit),
                    ],
                })

        if simple_report:
            simple_rows.sort(key=lambda row: (
                _export_row_sort_date({'sort_date': row['sort_date'], 'values': [row['order_id']]}),
                str(row['order_id']),
            ))
            filename = _order_statement_filename(periods, simple=True)
            return _excel_response_for_simple_sale_rows(filename, simple_rows, usd_rate)

        receipts = _filter_dates_in_periods(
            CashBankReceiptEntry.objects.all(),
            'transaction_date',
            periods,
        )
        receipts = _filter_cash_receipts_for_agent(receipts, agent_filter)
        adjustments = _filter_dates_in_periods(
            RevenueAdjustmentEntry.objects.all(),
            'transaction_date',
            periods,
        )
        commission_payments = _filter_dates_in_periods(
            AgentCommissionPaymentEntry.objects.all(),
            'payment_date',
            periods,
        )
        rows = _merge_sorted_export_rows(
            rows,
            _cash_bank_receipt_export_rows(receipts),
            _revenue_adjustment_export_rows(adjustments),
            _agent_commission_payment_export_rows(commission_payments),
        )

        filename = _order_statement_filename(periods)
        return _excel_response_for_order_rows(filename, rows)

    except Exception as e:
        return HttpResponse(f"Error exporting Excel: {str(e)}", status=500)
