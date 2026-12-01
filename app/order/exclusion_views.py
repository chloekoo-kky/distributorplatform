"""Superuser APIs for simple-report export exclusions."""
import json
import logging
import re
from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Exists, F, OuterRef, Q, Sum
from django.db.models.functions import Coalesce, TruncDate
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from .export_exclusions import (
    build_exclusion_workbook,
    parse_exclusion_workbook,
    parse_saved_quantity,
    save_confirmed_exclusions,
)
from .models import OrderItem, SimpleReportExclusion

logger = logging.getLogger(__name__)

PAGE_SIZE = 25
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
ORDER_LINE_QUERY_MIN = 2
ORDER_LINE_LIMIT = 25


def superuser_required(view_func):
    @login_required
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_superuser:
            return JsonResponse(
                {'ok': False, 'error': 'Only a superuser can manage export exclusions.'},
                status=403,
            )
        return view_func(request, *args, **kwargs)
    return _wrapped


def _exclusion_queryset(query, sort_dir):
    exclusions = SimpleReportExclusion.objects.select_related('order', 'product')
    if query:
        exclusions = exclusions.filter(
            Q(order__id__icontains=query)
            | Q(order__customer_name__icontains=query)
            | Q(product__name__icontains=query)
            | Q(product__sku__icontains=query)
            | Q(source_reference__icontains=query)
            | Q(source_sku__icontains=query)
        )
    if sort_dir not in ('asc', 'desc'):
        sort_dir = 'desc'
    exclusions = exclusions.annotate(
        _order_sort_date=Coalesce(
            'order__transaction_date',
            TruncDate('order__created_at', tzinfo=timezone.get_current_timezone()),
        )
    )
    if sort_dir == 'asc':
        return exclusions.order_by('_order_sort_date', 'order_id', 'product__name'), sort_dir
    return exclusions.order_by('-_order_sort_date', 'order_id', 'product__name'), sort_dir


@superuser_required
@require_http_methods(['GET'])
def api_export_exclusions(request):
    query = (request.GET.get('q') or '').strip()
    sort_dir = (request.GET.get('dir') or 'desc').strip().lower()
    exclusions, sort_dir = _exclusion_queryset(query, sort_dir)
    page = Paginator(exclusions, PAGE_SIZE).get_page(request.GET.get('page') or 1)
    rows = list(page.object_list)
    line_totals = _line_totals(rows)
    return JsonResponse({
        'ok': True,
        'results': [_serialize(row, line_totals) for row in rows],
        'page': page.number,
        'num_pages': page.paginator.num_pages,
        'count': page.paginator.count,
        'sort': 'date',
        'dir': sort_dir,
    })


@superuser_required
@require_http_methods(['GET'])
def api_export_exclusion_workbook(request):
    """Download every saved exclusion, or the current search, as a workbook."""
    query = (request.GET.get('q') or '').strip()
    sort_dir = (request.GET.get('dir') or 'asc').strip().lower()
    exclusions, _sort_dir = _exclusion_queryset(query, sort_dir)
    rows = list(exclusions)
    line_totals = _line_totals(rows)
    payload = []
    for exclusion in rows:
        payload.append({
            'order_id': exclusion.order_id,
            'transaction_date': _order_transaction_date(exclusion.order),
            'customer_name': (exclusion.order.customer_name or '').strip(),
            'product_sku': exclusion.product.sku or '',
            'product_name': exclusion.product.name or '',
            'quantity': exclusion.quantity,
            'order_line_quantity': line_totals.get((exclusion.order_id, exclusion.product_id), 0),
        })
    response = HttpResponse(
        build_exclusion_workbook(payload),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="export_exclusions.xlsx"'
    return response


@superuser_required
@require_http_methods(['POST'])
def api_export_exclusion_preview(request):
    upload = request.FILES.get('file')
    if upload is None:
        return JsonResponse({'ok': False, 'error': 'Choose an .xlsx file.'}, status=400)
    name = (upload.name or '').lower()
    if not name.endswith('.xlsx'):
        return JsonResponse({'ok': False, 'error': 'Upload an .xlsx file.'}, status=400)
    if upload.size and upload.size > MAX_UPLOAD_BYTES:
        return JsonResponse({'ok': False, 'error': 'That file is larger than 10 MB.'}, status=400)
    try:
        payload, error = parse_exclusion_workbook(upload)
    except Exception:
        logger.exception('export exclusion preview failed')
        return JsonResponse({'ok': False, 'error': 'Could not read that workbook.'}, status=400)
    if error:
        return JsonResponse({'ok': False, 'error': error}, status=400)
    return JsonResponse({
        'ok': True,
        'source_filename': upload.name,
        'rows': payload['rows'],
        'summary': payload['summary'],
    })


@superuser_required
@require_http_methods(['POST'])
def api_export_exclusion_confirm(request):
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': 'Invalid JSON.'}, status=400)
    rows = data.get('rows')
    if not isinstance(rows, list) or not rows:
        return JsonResponse({'ok': False, 'error': 'Nothing to save.'}, status=400)
    try:
        stats = save_confirmed_exclusions(rows, request.user, data.get('source_filename') or '')
    except Exception:
        logger.exception('export exclusion confirm failed')
        return JsonResponse({'ok': False, 'error': 'Could not save those exclusions.'}, status=500)
    saved = stats['created'] + stats['updated']
    if saved == 0:
        return JsonResponse({
            'ok': False,
            'error': 'No matched rows were saved. Check the flagged lines and try again.',
            'stats': stats,
        }, status=400)
    message = f"Saved {saved} exclusion{'s' if saved != 1 else ''}."
    if stats['updated']:
        message += f" {stats['updated']} replaced an existing row."
    if stats['skipped']:
        message += f" {stats['skipped']} skipped."
    return JsonResponse({'ok': True, 'message': message, 'stats': stats})


@superuser_required
@require_http_methods(['GET'])
def api_export_exclusion_order_lines(request):
    """Order lines that are not saved as exclusions yet."""
    query = (request.GET.get('q') or '').strip()
    if len(query) < ORDER_LINE_QUERY_MIN:
        return JsonResponse({'ok': True, 'results': [], 'truncated': False})

    already_excluded = SimpleReportExclusion.objects.filter(
        order_id=OuterRef('order_id'),
        product_id=OuterRef('product_id'),
    )
    matched = (
        OrderItem.objects.annotate(already_excluded=Exists(already_excluded))
        .filter(already_excluded=False)
        .filter(
            Q(order__id__icontains=query)
            | Q(order__customer_name__icontains=query)
            | Q(order__company_name__icontains=query)
            | Q(product__name__icontains=query)
            | Q(product__sku__icontains=query)
        )
        .values(
            'order_id',
            'product_id',
            'order__customer_name',
            'order__company_name',
            'order__transaction_date',
            'order__created_at',
            'product__sku',
            'product__name',
        )
        .annotate(line_quantity=Sum('quantity'))
        .order_by(
            F('order__transaction_date').desc(nulls_last=True),
            'order_id',
            'product__name',
        )
    )
    rows = list(matched[: ORDER_LINE_LIMIT + 1])
    truncated = len(rows) > ORDER_LINE_LIMIT
    return JsonResponse({
        'ok': True,
        'results': [_serialize_order_line(row) for row in rows[:ORDER_LINE_LIMIT]],
        'truncated': truncated,
    })


@superuser_required
@require_http_methods(['POST'])
def api_export_exclusion_add(request):
    """Save one order line that is not already excluded."""
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': 'Invalid JSON.'}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({'ok': False, 'error': 'Invalid JSON.'}, status=400)

    order_id = str(data.get('order_id') or '').strip().upper()
    if not re.fullmatch(r'[A-Z0-9]{8}', order_id):
        return JsonResponse({'ok': False, 'error': 'Enter an order id.'}, status=400)
    try:
        product_id = int(data.get('product_id'))
    except (TypeError, ValueError):
        return JsonResponse({'ok': False, 'error': 'Choose a product on that order.'}, status=400)

    line = (
        OrderItem.objects.filter(order_id=order_id, product_id=product_id)
        .select_related('order', 'product')
        .order_by('id')
        .first()
    )
    if line is None:
        return JsonResponse(
            {'ok': False, 'error': 'That product is not on this order.'},
            status=400,
        )
    line_quantity = (
        OrderItem.objects.filter(order_id=order_id, product_id=product_id)
        .aggregate(total=Sum('quantity'))['total'] or 0
    )
    if line_quantity < 1:
        return JsonResponse(
            {'ok': False, 'error': 'That product is not on this order.'},
            status=400,
        )

    raw_quantity = data.get('quantity')
    if raw_quantity is None or (isinstance(raw_quantity, str) and not raw_quantity.strip()):
        raw_quantity = line_quantity
    quantity, error = parse_saved_quantity(raw_quantity)
    if error:
        return JsonResponse({'ok': False, 'error': error}, status=400)

    try:
        with transaction.atomic():
            if SimpleReportExclusion.objects.filter(order_id=order_id, product_id=product_id).exists():
                return JsonResponse(
                    {'ok': False, 'error': 'This order line is already on the exclude list.'},
                    status=409,
                )
            exclusion = SimpleReportExclusion.objects.create(
                order=line.order,
                product=line.product,
                quantity=quantity,
                source_reference=order_id,
                source_sku=(line.product.sku or '')[:100],
                source_filename='',
                created_by=request.user,
            )
    except IntegrityError:
        return JsonResponse(
            {'ok': False, 'error': 'This order line is already on the exclude list.'},
            status=409,
        )

    line_totals = {(order_id, product_id): line_quantity}
    return JsonResponse({
        'ok': True,
        'message': f'Added {order_id} / {line.product.sku or line.product.name}.',
        'exclusion': _serialize(exclusion, line_totals),
    })


@superuser_required
@require_http_methods(['POST'])
def api_export_exclusion_update(request, exclusion_id):
    exclusion = _get_exclusion(exclusion_id)
    if exclusion is None:
        return JsonResponse({'ok': False, 'error': 'Exclusion not found.'}, status=404)
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': 'Invalid JSON.'}, status=400)
    quantity, error = parse_saved_quantity(data.get('quantity'))
    if error:
        return JsonResponse({'ok': False, 'error': error}, status=400)
    exclusion.quantity = quantity
    exclusion.save(update_fields=['quantity', 'updated_at'])
    line_totals = _line_totals([exclusion])
    return JsonResponse({'ok': True, 'exclusion': _serialize(exclusion, line_totals)})


@superuser_required
@require_http_methods(['POST'])
def api_export_exclusion_delete(request, exclusion_id):
    exclusion = SimpleReportExclusion.objects.filter(pk=exclusion_id).first()
    if exclusion is None:
        return JsonResponse({'ok': False, 'error': 'Exclusion not found.'}, status=404)
    exclusion.delete()
    return JsonResponse({'ok': True})


def _get_exclusion(exclusion_id):
    return (
        SimpleReportExclusion.objects
        .select_related('order', 'product')
        .filter(pk=exclusion_id)
        .first()
    )


def _line_totals(exclusions):
    if not exclusions:
        return {}
    order_ids = {row.order_id for row in exclusions}
    product_ids = {row.product_id for row in exclusions}
    totals = {}
    for row in (
        OrderItem.objects.filter(order_id__in=order_ids, product_id__in=product_ids)
        .values('order_id', 'product_id')
        .annotate(total=Sum('quantity'))
    ):
        totals[(row['order_id'], row['product_id'])] = row['total'] or 0
    return totals


def _serialize_order_line(row):
    order_date = row.get('order__transaction_date')
    if order_date is None and row.get('order__created_at') is not None:
        order_date = row['order__created_at'].date()
    return {
        'order_id': row['order_id'],
        'customer_name': (row.get('order__customer_name') or '').strip(),
        'company_name': (row.get('order__company_name') or '').strip(),
        'order_date': order_date.isoformat() if order_date else '',
        'product_id': row['product_id'],
        'product_sku': row.get('product__sku') or '',
        'product_name': row.get('product__name') or '',
        'order_line_quantity': row.get('line_quantity') or 0,
    }


def _order_transaction_date(order):
    """Date on the order: transaction date, or the created date when that is blank."""
    if order.transaction_date:
        return order.transaction_date
    if order.created_at:
        return timezone.localtime(order.created_at).date()
    return None


def _serialize(exclusion, line_totals):
    product = exclusion.product
    transaction_date = _order_transaction_date(exclusion.order)
    return {
        'id': exclusion.id,
        'order_id': exclusion.order_id,
        'customer_name': (exclusion.order.customer_name or '').strip(),
        'product_id': exclusion.product_id,
        'product_sku': product.sku or '',
        'product_name': product.name,
        'quantity': exclusion.quantity,
        'order_line_quantity': line_totals.get((exclusion.order_id, exclusion.product_id), 0),
        'transaction_date': transaction_date.isoformat() if transaction_date else '',
        'source_reference': exclusion.source_reference,
        'source_sku': exclusion.source_sku,
        'source_filename': exclusion.source_filename,
        'updated_at': exclusion.updated_at.isoformat() if exclusion.updated_at else '',
    }
