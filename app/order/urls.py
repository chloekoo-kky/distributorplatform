from django.urls import path
from . import exclusion_views, views

app_name = 'order'

urlpatterns = [
    path('place-order/', views.place_order_view, name='place_order'),
    path('api/submit-order/', views.api_submit_order, name='api_submit_order'),

    path('manual-order/', views.create_manual_order_view, name='create_manual_order'),
    path('api/manual-order/products/', views.api_manual_order_products, name='api_manual_order_products'),
    path('api/manual-order/submit/', views.api_submit_manual_order, name='api_submit_manual_order'),
    path('api/manual-order/<str:order_id>/detail/', views.api_manual_order_detail, name='api_manual_order_detail'),
    path('api/manual-order/<str:order_id>/update/', views.api_update_manual_order, name='api_update_manual_order'),

    path('api/customers/search/', views.api_customer_search, name='api_customer_search'),

    path('order-success/<str:order_id>/', views.order_success_view, name='order_success'),

    path('manage/', views.manage_orders_dashboard, name='manage_orders'),
    path('customers/', views.manage_customers_dashboard, name='manage_customers'),
    path('api/customers/', views.api_customers_list, name='api_customers_list'),
    path('api/customers/create/', views.api_customer_create, name='api_customer_create'),
    path('api/customers/<int:customer_id>/', views.api_customer_detail, name='api_customer_detail'),
    path('api/customers/<int:customer_id>/orders/', views.api_customer_orders, name='api_customer_orders'),
    path('api/customers/<int:customer_id>/update/', views.api_customer_update, name='api_customer_update'),
    path('api/customers/<int:customer_id>/delete/', views.api_customer_delete, name='api_customer_delete'),
    path('export/customers-from-orders/', views.export_customers_from_orders, name='export_customers_from_orders'),
    path('api/manage-orders/', views.api_manage_orders, name='api_manage_orders'),
    path('api/revenue-breakdown/', views.api_revenue_breakdown, name='api_revenue_breakdown'),
    path('api/orders-breakdown/', views.api_orders_breakdown, name='api_orders_breakdown'),
    path('api/export-selected-orders/', views.export_selected_orders, name='export_selected_orders'),
    path('api/cash-bank-receipt/', views.api_cash_bank_receipt_create, name='api_cash_bank_receipt_create'),
    path('api/cash-bank-receipt/bulk-upload/template/', views.api_cash_bank_receipt_bulk_template, name='api_cash_bank_receipt_bulk_template'),
    path('api/cash-bank-receipt/bulk-upload/', views.api_cash_bank_receipt_bulk_upload, name='api_cash_bank_receipt_bulk_upload'),
    path('api/cash-bank-received-from/', views.api_cash_bank_received_from_suggestions, name='api_cash_bank_received_from_suggestions'),
    path('api/cash-received-breakdown/', views.api_cash_received_breakdown, name='api_cash_received_breakdown'),
    path('api/cash-received-transactions/', views.api_cash_received_transactions, name='api_cash_received_transactions'),
    path('api/cash-received-transactions/export/', views.export_cash_received_transactions, name='export_cash_received_transactions'),
    path('api/cash-bank-receipt/<int:entry_id>/update/', views.api_cash_bank_receipt_update, name='api_cash_bank_receipt_update'),
    path('api/cash-bank-receipt/<int:entry_id>/delete/', views.api_cash_bank_receipt_delete, name='api_cash_bank_receipt_delete'),
    path('api/commission-paid-transactions/', views.api_commission_paid_transactions, name='api_commission_paid_transactions'),
    path('api/revenue-adjustment-transactions/', views.api_revenue_adjustment_transactions, name='api_revenue_adjustment_transactions'),
    path('api/agent-commission-payment/', views.api_agent_commission_payment_create, name='api_agent_commission_payment_create'),
    path('api/agent-commission-payment/<int:entry_id>/update/', views.api_agent_commission_payment_update, name='api_agent_commission_payment_update'),
    path('api/agent-commission-payment/<int:entry_id>/delete/', views.api_agent_commission_payment_delete, name='api_agent_commission_payment_delete'),
    path('api/agent-commission-payment/bulk-upload/template/', views.api_agent_commission_payment_bulk_template, name='api_agent_commission_payment_bulk_template'),
    path('api/agent-commission-payment/bulk-upload/', views.api_agent_commission_payment_bulk_upload, name='api_agent_commission_payment_bulk_upload'),
    path('api/revenue-adjustment/', views.api_revenue_adjustment_create, name='api_revenue_adjustment_create'),
    path('api/revenue-adjustment/<int:entry_id>/update/', views.api_revenue_adjustment_update, name='api_revenue_adjustment_update'),
    path('api/revenue-adjustment/<int:entry_id>/delete/', views.api_revenue_adjustment_delete, name='api_revenue_adjustment_delete'),
    path('api/revenue-adjustment/bulk-upload/template/', views.api_revenue_adjustment_bulk_template, name='api_revenue_adjustment_bulk_template'),
    path('api/revenue-adjustment/bulk-upload/', views.api_revenue_adjustment_bulk_upload, name='api_revenue_adjustment_bulk_upload'),
    path('api/bulk-update-status/', views.api_bulk_update_order_status, name='api_bulk_update_status'),
    path('export/orders-range/', views.export_orders_range, name='export_orders_range'),

    path('api/order/<str:order_id>/items/', views.api_get_order_items, name='api_get_order_items'),
    path('api/order/<str:order_id>/edit-details/', views.api_manage_order_edit_details, name='api_manage_order_edit_details'),
    path('api/order/<str:order_id>/update-status/', views.api_update_order_status, name='api_update_order_status'),

    path('api/invoice-issuers/', views.api_invoice_issuers_list, name='api_invoice_issuers_list'),
    path('api/invoice-issuers/create/', views.api_invoice_issuer_create, name='api_invoice_issuer_create'),
    path('api/invoice-issuers/<int:issuer_id>/', views.api_invoice_issuer_detail, name='api_invoice_issuer_detail'),
    path('api/invoice-issuers/<int:issuer_id>/update/', views.api_invoice_issuer_update, name='api_invoice_issuer_update'),
    path('api/invoice-issuers/<int:issuer_id>/delete/', views.api_invoice_issuer_delete, name='api_invoice_issuer_delete'),
    path('sales-invoice/<str:order_id>/', views.sales_invoice_print, name='sales_invoice_print'),

    path('api/prepare-checkout/', views.api_prepare_checkout, name='api_prepare_checkout'),
    path('checkout/', views.checkout_confirmation_view, name='checkout_confirmation'),
    path('api/confirm-checkout/', views.api_confirm_checkout, name='api_confirm_checkout'),

    # --- ADDED: Payment URLs ---
    path('payment/<str:order_id>/', views.payment_view, name='payment'),
    path('payment/callback/', views.payment_callback_view, name='payment_callback'),
    path('payment/webhook/', views.payment_webhook_view, name='payment_webhook'),

    path('export/', views.export_order_statement, name='export_order_statement'),

    path('api/export-exclusions/', exclusion_views.api_export_exclusions, name='api_export_exclusions'),
    path('api/export-exclusions/preview/', exclusion_views.api_export_exclusion_preview, name='api_export_exclusion_preview'),
    path('api/export-exclusions/confirm/', exclusion_views.api_export_exclusion_confirm, name='api_export_exclusion_confirm'),
    path('api/export-exclusions/order-lines/', exclusion_views.api_export_exclusion_order_lines, name='api_export_exclusion_order_lines'),
    path('api/export-exclusions/add/', exclusion_views.api_export_exclusion_add, name='api_export_exclusion_add'),
    path('api/export-exclusions/export/', exclusion_views.api_export_exclusion_workbook, name='api_export_exclusion_workbook'),
    path('api/export-exclusions/<int:exclusion_id>/update/', exclusion_views.api_export_exclusion_update, name='api_export_exclusion_update'),
    path('api/export-exclusions/<int:exclusion_id>/delete/', exclusion_views.api_export_exclusion_delete, name='api_export_exclusion_delete'),
]
