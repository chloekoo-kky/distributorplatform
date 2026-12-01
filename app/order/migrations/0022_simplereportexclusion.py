from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('order', '0021_order_invoice_discount'),
        ('product', '0016_product_reference_price'),
    ]

    operations = [
        migrations.CreateModel(
            name='SimpleReportExclusion',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('quantity', models.PositiveIntegerField(
                    help_text='Units to subtract from this order line on the simple report.',
                    validators=[MinValueValidator(1)],
                )),
                ('source_reference', models.CharField(blank=True, max_length=255)),
                ('source_sku', models.CharField(blank=True, max_length=100)),
                ('source_filename', models.CharField(blank=True, max_length=255)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('created_by', models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name='+',
                    to=settings.AUTH_USER_MODEL,
                )),
                ('order', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='simple_report_exclusions',
                    to='order.order',
                )),
                ('product', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='simple_report_exclusions',
                    to='product.product',
                )),
            ],
            options={
                'verbose_name': 'Simple report exclusion',
                'verbose_name_plural': 'Simple report exclusions',
                'ordering': ['-updated_at', 'order_id'],
            },
        ),
        migrations.AddConstraint(
            model_name='simplereportexclusion',
            constraint=models.UniqueConstraint(
                fields=('order', 'product'),
                name='uniq_simple_report_exclusion_order_product',
            ),
        ),
    ]
