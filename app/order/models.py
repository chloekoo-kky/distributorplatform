import string
import random
from django.core.validators import MinValueValidator
from django.db import models
from django.conf import settings
from django.db.models import Sum, F
from decimal import Decimal

from product.models import Product


class Customer(models.Model):
    """
    Central customer record for manual orders. Admins manage this list;
    salesteam can pick an existing customer or create a new one when entering orders.
    """
    name = models.CharField(max_length=255)
    company_name = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text='Bill-to / trading company name (searchable in manual order entry).',
    )
    phone = models.CharField(max_length=50, blank=True, null=True)
    email = models.EmailField(blank=True, null=True)
    address = models.TextField(blank=True, null=True)
    notes = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name or f"Customer #{self.pk}"


class SalesInvoiceIssuer(models.Model):
    """
    Legal / billing identity used on customer-facing sales invoices (orders).
    Staff can maintain several issuers (e.g. different entities or bank accounts).
    """
    label = models.CharField(
        max_length=120,
        help_text='Short name shown in dropdowns (e.g. "HQ — ABC Sdn Bhd").',
    )
    legal_name = models.CharField(max_length=255, help_text='Full name as printed on the invoice.')
    address = models.TextField(blank=True, help_text='Registered / mailing address.')
    phone = models.CharField(max_length=80, blank=True)
    email = models.EmailField(blank=True)
    tax_id = models.CharField(
        max_length=80,
        blank=True,
        help_text='SST / VAT / tax registration number, if applicable.',
    )
    registration_no = models.CharField(
        max_length=80,
        blank=True,
        help_text='Company registration number, if applicable.',
    )
    bank_details = models.TextField(
        blank=True,
        help_text='Payment instructions (bank name, account no., reference).',
    )
    logo = models.ImageField(
        upload_to='invoice_issuers/logos/%Y/%m/',
        blank=True,
        null=True,
        help_text='Shown top-left on printed sales invoices (PNG, JPG, or WebP).',
    )
    is_default = models.BooleanField(
        default=False,
        help_text='Pre-selected when opening the sales invoice dialog.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_default', 'label']

    def __str__(self):
        return self.label or self.legal_name

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.is_default:
            SalesInvoiceIssuer.objects.exclude(pk=self.pk).update(is_default=False)


class CustomerAddress(models.Model):
    customer = models.ForeignKey(
        Customer,
        on_delete=models.CASCADE,
        related_name='addresses'
    )
    label = models.CharField(max_length=100, blank=True, null=True, help_text='Optional label, e.g. Home, Office.')
    address = models.TextField()
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_default', 'created_at']

    def __str__(self):
        label = self.label or 'Address'
        return f"{label} for {self.customer.name or self.customer_id}"


def generate_order_id():
    """Generates a random 8-character alphanumeric ID."""
    characters = string.ascii_uppercase + string.digits
    return ''.join(random.choices(characters, k=8))


def finance_entry_transaction_id(prefix, pk):
    """Stable public transaction id for standalone finance ledger rows."""
    return f'{prefix}-{pk:07d}'


def assign_finance_transaction_id(instance, prefix):
    """Set transaction_id after the row has a primary key."""
    if instance.transaction_id or not instance.pk:
        return
    instance.transaction_id = finance_entry_transaction_id(prefix, instance.pk)
    instance.__class__.objects.filter(pk=instance.pk).update(transaction_id=instance.transaction_id)


class Order(models.Model):
    class OrderStatus(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        TO_PAY = 'TO_PAY', 'To Pay'
        TO_SHIP = 'TO_SHIP', 'To Ship'
        TO_RECEIVE = 'TO_RECEIVE', 'To Receive'
        COMPLETED = 'COMPLETED', 'Completed'
        CLOSED = 'CLOSED', 'Closed'
        CANCELLED = 'CANCELLED', 'Cancelled'

    class SalesChannel(models.TextChoices):
        WHATSAPP = 'WhatsApp', 'WhatsApp'
        SHOPEE = 'Shopee', 'Shopee'
        LAZADA = 'Lazada', 'Lazada'
        Website = 'Website', 'Website'

    # --- CHANGED: Use CharField with custom generator for ID ---
    id = models.CharField(
        primary_key=True,
        default=generate_order_id,
        max_length=8,
        editable=False
    )

    # Link to the agent who placed the order (for manual orders, this is the salesperson)
    agent = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='orders'
    )

    # Manual order entry: who created the order (salesperson). If set, no commission is generated.
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='orders_created',
        help_text='Staff/salesperson who entered this order. When set, commission is skipped.'
    )

    # Sales channel for manual orders (e.g. WhatsApp, Shopee, Website)
    sales_channel = models.CharField(
        max_length=50,
        choices=SalesChannel.choices,
        default=SalesChannel.WHATSAPP,
        blank=True
    )

    # Optional link to central Customer record (manual orders)
    customer = models.ForeignKey(
        'Customer',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='orders',
        help_text='Linked customer from central list (manual orders).'
    )

    # Guest customer details (snapshot for display/export; also used when no customer linked)
    company_name = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text='Bill-to company name (shown on sales invoices).',
    )
    company_address = models.TextField(
        blank=True,
        null=True,
        help_text='Bill-to / company address (shown on sales invoices).',
    )
    customer_name = models.CharField(max_length=255, blank=True, null=True)
    customer_phone = models.CharField(max_length=50, blank=True, null=True)
    shipping_address = models.TextField(blank=True, null=True)

    # Optional remarks for manual orders (e.g. platform order ID)
    remarks = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Optional remarks for this order (e.g. external platform order ID).",
    )

    # Transaction date for manual orders (e.g. date of sale on platform)
    transaction_date = models.DateField(blank=True, null=True, help_text='Date of transaction (manual orders).')

    payment_method = models.CharField(max_length=50, blank=True, null=True, help_text="The selected payment method (e.g., COD).")

    invoice_discount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Lump-sum discount printed on the sales invoice after Gross.',
    )

    status = models.CharField(max_length=20, choices=OrderStatus.choices, default=OrderStatus.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Order {self.id} by {self.agent.username}"

    @property
    def total_profit(self):
        """Calculates the total profit for all items in this order."""
        aggregation = self.items.aggregate(
            total_profit=Sum(F('profit'))
        )
        return aggregation['total_profit'] or Decimal('0.00')

    @property
    def total_commission(self):
        """Calculates the total commission earned on this order."""
        user_group = self.agent.user_groups.first()
        if not user_group:
            return Decimal('0.00')

        if getattr(user_group, 'commission_type', 'PROFIT_PCT') == 'SELLING_PCT':
            # Commission is a percentage of selling price, with tier-specific rates.
            rates = sorted(
                user_group.tier_commission_rates or [],
                key=lambda t: t.get('min_quantity', 1),
            )
            if not rates:
                return Decimal('0.00')
            total = Decimal('0.00')
            for item in self.items.all():
                qty = item.quantity
                # Step-down: find highest tier whose min_quantity <= item.quantity
                rate = Decimal(str(rates[0].get('rate', 0)))
                for t in rates:
                    if t.get('min_quantity', 1) <= qty:
                        rate = Decimal(str(t.get('rate', 0)))
                total += item.effective_unit_price * qty * (rate / Decimal('100'))
            return total

        # PROFIT_PCT (default)
        if not user_group.commission_percentage:
            return Decimal('0.00')
        commission_rate = user_group.commission_percentage / Decimal('100.00')
        return self.total_profit * commission_rate

class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name='order_items')
    quantity = models.PositiveIntegerField(default=1)

    # --- Snapshots at time of sale ---
    selling_price = models.DecimalField(max_digits=10, decimal_places=2, help_text="Unit price at time of sale; for manual orders equals actual_unit_price.")
    landed_cost = models.DecimalField(max_digits=10, decimal_places=2, help_text="Landed cost per unit at time of sale.")

    # --- Manual orders: platform vs net price ---
    platform_price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text="Original price on platform (for record-keeping)."
    )
    actual_unit_price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text="Net amount received after platform fees; used for order total."
    )
    discount_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Flat RM discount for this line (subtracted from qty × unit price).",
    )

    # --- Calculated Profit ---
    profit = models.DecimalField(
        max_digits=10, decimal_places=2,
        editable=False,
        help_text="(effective_unit_price - landed_cost) * quantity"
    )

    @property
    def effective_unit_price(self):
        """Price used for totals: actual_unit_price if set (manual orders), else selling_price."""
        if self.actual_unit_price is not None:
            return self.actual_unit_price
        return self.selling_price

    @property
    def list_unit_price(self):
        """Retail/platform unit price when set; otherwise the effective selling unit price."""
        if self.platform_price is not None:
            return self.platform_price
        return self.effective_unit_price

    @property
    def line_gross(self):
        """List/retail line amount: list unit price × quantity (for invoice gross)."""
        return self.list_unit_price * self.quantity

    @property
    def effective_discount(self):
        """
        Line discount. When platform_price is set, auto = max(0, platform − actual) × qty.
        Otherwise uses stored discount_amount (capped at line gross).
        """
        if self.platform_price is not None:
            unit_disc = self.platform_price - self.effective_unit_price
            if unit_disc < 0:
                unit_disc = Decimal('0.00')
            return unit_disc * self.quantity
        disc = self.discount_amount if self.discount_amount is not None else Decimal('0.00')
        if disc < 0:
            disc = Decimal('0.00')
        gross = self.line_gross
        if disc > gross:
            return gross
        return disc

    @property
    def total_price(self):
        """Net line total at actual/effective unit price (what was received)."""
        return self.effective_unit_price * self.quantity

    def save(self, *args, **kwargs):
        unit = self.effective_unit_price
        disc = self.effective_discount
        self.discount_amount = disc
        # Profit from cash received (actual), not reduced again by retail gap discount
        self.profit = (unit - self.landed_cost) * self.quantity
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.quantity} x {self.product.name} in Order {self.order.id}"


class SimpleReportExclusion(models.Model):
    """
    Units of one product to leave out of one order on the simple
    Order Statement export. Stored separately from the order line.
    """
    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name='simple_report_exclusions',
    )
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name='simple_report_exclusions',
    )
    quantity = models.PositiveIntegerField(
        validators=[MinValueValidator(1)],
        help_text='Units to subtract from this order line on the simple report.',
    )
    source_reference = models.CharField(max_length=255, blank=True)
    source_sku = models.CharField(max_length=100, blank=True)
    source_filename = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at', 'order_id']
        constraints = [
            models.UniqueConstraint(
                fields=['order', 'product'],
                name='uniq_simple_report_exclusion_order_product',
            ),
        ]
        verbose_name = 'Simple report exclusion'
        verbose_name_plural = 'Simple report exclusions'

    def __str__(self):
        sku = self.product.sku or self.product_id
        return f'{self.order_id} / {sku} × {self.quantity}'


class CashBankReceiptEntry(models.Model):
    """
    Standalone cash or bank transfer received (not tied to an order line).
    Included in order export spreadsheets alongside itemized order rows.
    """

    class PaymentType(models.TextChoices):
        CASH = 'CASH', 'Cash received'
        BANK = 'BANK', 'Bank transfer'
        LOAN = 'LOAN', 'Loan repayment'

    payment_type = models.CharField(max_length=10, choices=PaymentType.choices)
    transaction_id = models.CharField(max_length=20, unique=True, editable=False, blank=True, default='')
    received_from = models.CharField(max_length=255, help_text='Payer or source description.')
    collected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='collected_cash_bank_receipts',
        help_text='Agent who collected this receipt.',
    )
    transaction_date = models.DateField()
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='cash_bank_receipt_entries',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        assign_finance_transaction_id(self, 'CB')

    class Meta:
        ordering = ['transaction_date', 'id']

    def __str__(self):
        return f"{self.get_payment_type_display()} {self.amount} on {self.transaction_date} from {self.received_from}"


class AgentCommissionPaymentEntry(models.Model):
    """Standalone commission paid to an agent (used in order financial dashboard)."""

    transaction_id = models.CharField(max_length=20, unique=True, editable=False, blank=True, default='')
    paid_to = models.CharField(max_length=255, help_text='Agent name or reference.')
    payment_date = models.DateField()
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    notes = models.CharField(max_length=500, blank=True, default='')
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='agent_commission_payment_entries',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        assign_finance_transaction_id(self, 'CP')

    class Meta:
        ordering = ['payment_date', 'id']

    def __str__(self):
        return f"Commission {self.amount} to {self.paid_to} on {self.payment_date}"


class RevenueAdjustmentEntry(models.Model):
    """
    Standalone revenue line for exports (commission released, loan interest).
    Adds positive Line Revenue in order export spreadsheets.
    """

    class AdjustmentType(models.TextChoices):
        COMMISSION_RELEASED = 'COMMISSION_RELEASED', 'Commission released'
        LOAN_INTEREST = 'LOAN_INTEREST', 'Interest of loan'

    adjustment_type = models.CharField(max_length=20, choices=AdjustmentType.choices)
    transaction_id = models.CharField(max_length=20, unique=True, editable=False, blank=True, default='')
    agent = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='agent_revenue_adjustment_entries',
        help_text='Agent this positive line revenue belongs to (Salesteam on exports).',
    )
    reference = models.CharField(max_length=255, help_text='Description or reference.')
    transaction_date = models.DateField()
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='revenue_adjustment_entries',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        assign_finance_transaction_id(self, 'RA')

    class Meta:
        ordering = ['transaction_date', 'id']

    def __str__(self):
        return f"{self.get_adjustment_type_display()} {self.amount} on {self.transaction_date}"
