import json
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, SimpleTestCase, TestCase
from django.utils import timezone
from openpyxl import Workbook, load_workbook

from commission.models import CommissionLedger
from order.export_exclusions import extract_order_id
from order.models import Order, OrderItem, SimpleReportExclusion
from product.models import Product


class ExtractOrderIdTests(SimpleTestCase):
    def test_plain_last_eight_and_token_after_space(self):
        self.assertEqual(extract_order_id('AB12CD34'), 'AB12CD34')
        self.assertEqual(extract_order_id('xxab12cd34'), 'AB12CD34')
        self.assertEqual(extract_order_id('WEB-AB12CD34'), 'AB12CD34')
        self.assertEqual(extract_order_id('SO AB12CD34'), 'AB12CD34')
        self.assertEqual(extract_order_id('SO AB12CD34 TAIL'), 'AB12CD34')
        self.assertEqual(extract_order_id('REF AB12CD34-EXTRA'), 'AB12CD34')
        self.assertEqual(extract_order_id('SHORT'), '')
        self.assertEqual(extract_order_id(None), '')


class ExportExclusionTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.superuser = user_model.objects.create_superuser(
            username='excladmin',
            email='excladmin@example.com',
            password='testpass123',
        )
        self.staff = user_model.objects.create_user(
            username='exclstaff',
            email='exclstaff@example.com',
            password='testpass123',
            is_staff=True,
        )
        self.agent = user_model.objects.create_user(
            username='exclagent',
            email='exclagent@example.com',
            password='testpass123',
        )
        today = timezone.localdate()
        self.when = date(today.year, today.month, 1)
        self.period = {'month': self.when.month, 'year': self.when.year}
        self.partial = Product.objects.create(
            name='Partial Widget',
            sku='PART-1',
            reference_price=Decimal('10.00'),
        )
        self.dropped = Product.objects.create(
            name='Dropped Widget',
            sku='DROP-1',
            reference_price=Decimal('20.00'),
        )
        self.kept = Product.objects.create(
            name='Kept Widget',
            sku='KEEP-1',
            reference_price=Decimal('30.00'),
        )
        self.other = Product.objects.create(name='Other Widget', sku='OTHER-1')
        self.order = Order.objects.create(
            id='AB12CD34',
            agent=self.agent,
            created_by=self.superuser,
            status=Order.OrderStatus.COMPLETED,
            customer_name='Export Customer',
            transaction_date=self.when,
        )
        self.partial_item = OrderItem.objects.create(
            order=self.order,
            product=self.partial,
            quantity=5,
            selling_price=Decimal('40.00'),
            landed_cost=Decimal('10.00'),
        )
        self.dropped_item = OrderItem.objects.create(
            order=self.order,
            product=self.dropped,
            quantity=2,
            selling_price=Decimal('40.00'),
            landed_cost=Decimal('10.00'),
        )
        self.kept_item = OrderItem.objects.create(
            order=self.order,
            product=self.kept,
            quantity=4,
            selling_price=Decimal('40.00'),
            landed_cost=Decimal('10.00'),
        )
        self.client = Client()
        self.client.force_login(self.superuser)

    def _workbook(self, rows, sheet_name='Transactions'):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = sheet_name
        sheet.append(['Payable export'])
        sheet.append(['Reference', 'SKU', 'Quantity'])
        for row in rows:
            sheet.append(row)
        buffer = BytesIO()
        workbook.save(buffer)
        return SimpleUploadedFile(
            'exclusions.xlsx',
            buffer.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

    def _preview(self, rows, sheet_name='Transactions'):
        response = self.client.post(
            '/order/api/export-exclusions/preview/',
            {'file': self._workbook(rows, sheet_name=sheet_name)},
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response.json()

    def _confirm(self, preview_rows, filename='exclusions.xlsx'):
        payload = {
            'source_filename': filename,
            'rows': [
                {
                    'order_id': row['order_id'],
                    'product_id': row['product_id'],
                    'quantity': row['quantity'],
                    'source_reference': row['reference'],
                    'source_sku': row['sku'],
                }
                for row in preview_rows
                if row['savable']
            ],
        }
        response = self.client.post(
            '/order/api/export-exclusions/confirm/',
            data=json.dumps(payload),
            content_type='application/json',
        )
        return response

    def test_preview_flags_unmatched_rows_and_merges_duplicates(self):
        payload = self._preview([
            ['SO AB12CD34', 'PART-1', -1],
            ['SO AB12CD34', 'part-1', -1],
            ['WEB-AB12CD34', 'DROP-1', -5],
            ['NOORDER1', 'PART-1', -1],
            ['AB12CD34', 'MISSING', -1],
            ['AB12CD34', 'PART-1', 3],
            ['AB12CD34', 'OTHER-1', -1],
            ['SHORT', 'PART-1', -1],
        ], sheet_name='transactions')
        by_result = {row['result']: row for row in payload['rows']}
        partial = next(row for row in payload['rows'] if row['savable'] and row['product_sku'] == 'PART-1')
        self.assertEqual(partial['quantity'], 2)
        self.assertEqual(partial['file_quantity'], -2)
        self.assertEqual(partial['order_line_quantity'], 5)
        self.assertIn('Will leave 3', partial['result'])

        dropped = next(row for row in payload['rows'] if row['savable'] and row['sku'] == 'DROP-1')
        self.assertEqual(dropped['quantity'], 5)
        self.assertIn('greater than the order line (2)', dropped['result'])

        self.assertTrue(any('Order not found.' in row['result'] for row in payload['rows']))
        self.assertTrue(any('Product not found.' in row['result'] for row in payload['rows']))
        self.assertTrue(any('negative integer' in row['result'] for row in payload['rows']))
        self.assertTrue(any('not on this order' in row['result'] for row in payload['rows']))
        self.assertTrue(any('8-character order id' in row['result'] for row in payload['rows']))
        self.assertEqual(payload['summary']['savable_count'], 2)
        self.assertGreater(payload['summary']['flagged_count'], 0)
        self.assertIn('Will leave 3', ''.join(by_result))

    def test_confirm_list_search_edit_remove_and_replace(self):
        preview = self._preview([
            ['SO AB12CD34', 'PART-1', -2],
            ['WEB-AB12CD34', 'DROP-1', -2],
        ])
        saved = self._confirm(preview['rows'])
        self.assertEqual(saved.status_code, 200, saved.content[:300])
        self.assertEqual(SimpleReportExclusion.objects.count(), 2)

        listed = self.client.get('/order/api/export-exclusions/', {'q': 'Partial'})
        self.assertEqual(listed.status_code, 200)
        body = listed.json()
        self.assertEqual(body['count'], 1)
        row = body['results'][0]
        self.assertEqual(row['order_id'], 'AB12CD34')
        self.assertEqual(row['quantity'], 2)
        self.assertEqual(row['order_line_quantity'], 5)
        self.assertEqual(row['source_reference'], 'SO AB12CD34')

        empty = self.client.get('/order/api/export-exclusions/', {'q': 'does-not-match'})
        self.assertEqual(empty.json()['count'], 0)

        updated = self.client.post(
            f"/order/api/export-exclusions/{row['id']}/update/",
            data=json.dumps({'quantity': 1}),
            content_type='application/json',
        )
        self.assertEqual(updated.status_code, 200, updated.content[:300])
        self.assertEqual(updated.json()['exclusion']['quantity'], 1)
        self.assertEqual(SimpleReportExclusion.objects.get(pk=row['id']).quantity, 1)

        replaced = self._preview([['SO AB12CD34', 'PART-1', -4]])
        partial = next(item for item in replaced['rows'] if item['savable'])
        self.assertIn('Replaces saved exclusion of 1', partial['result'])
        self._confirm(replaced['rows'])
        self.assertEqual(
            SimpleReportExclusion.objects.get(order=self.order, product=self.partial).quantity,
            4,
        )

        removed = self.client.post(f"/order/api/export-exclusions/{row['id']}/delete/")
        self.assertEqual(removed.status_code, 200)
        self.assertFalse(SimpleReportExclusion.objects.filter(pk=row['id']).exists())

    def test_product_primary_key_matches_when_sku_does_not(self):
        preview = self._preview([['AB12CD34', str(self.kept.pk), -1]])
        row = preview['rows'][0]
        self.assertTrue(row['savable'])
        self.assertEqual(row['product_id'], self.kept.pk)
        self.assertEqual(row['product_sku'], 'KEEP-1')

    def test_unmatched_confirm_row_is_not_saved(self):
        response = self.client.post(
            '/order/api/export-exclusions/confirm/',
            data=json.dumps({
                'rows': [{
                    'order_id': 'AB12CD34',
                    'product_id': self.other.pk,
                    'quantity': 1,
                    'source_reference': 'AB12CD34',
                    'source_sku': 'OTHER-1',
                }],
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(SimpleReportExclusion.objects.count(), 0)

    def test_staff_and_anonymous_cannot_manage_exclusions(self):
        staff = Client()
        staff.force_login(self.staff)
        denied = staff.get('/order/api/export-exclusions/')
        self.assertEqual(denied.status_code, 403)
        upload = staff.post(
            '/order/api/export-exclusions/preview/',
            {'file': self._workbook([['AB12CD34', 'PART-1', -1]])},
        )
        self.assertEqual(upload.status_code, 403)

        anonymous = Client()
        self.assertEqual(anonymous.get('/order/api/export-exclusions/').status_code, 302)
        self.assertEqual(
            staff.get('/order/api/export-exclusions/order-lines/', {'q': 'KEEP'}).status_code,
            403,
        )
        self.assertEqual(
            staff.post(
                '/order/api/export-exclusions/add/',
                data=json.dumps({'order_id': 'AB12CD34', 'product_id': self.kept.pk, 'quantity': 1}),
                content_type='application/json',
            ).status_code,
            403,
        )
        self.assertEqual(staff.get('/order/api/export-exclusions/export/').status_code, 403)

    def test_superuser_can_search_and_add_an_order_line(self):
        other_order = Order.objects.create(
            id='ZZ99YY88',
            agent=self.agent,
            created_by=self.superuser,
            status=Order.OrderStatus.COMPLETED,
            customer_name='Other Clinic',
            transaction_date=self.when,
        )
        OrderItem.objects.create(
            order=other_order,
            product=self.kept,
            quantity=3,
            selling_price=Decimal('40.00'),
            landed_cost=Decimal('10.00'),
        )
        OrderItem.objects.create(
            order=self.order,
            product=self.kept,
            quantity=1,
            selling_price=Decimal('40.00'),
            landed_cost=Decimal('10.00'),
        )
        SimpleReportExclusion.objects.create(
            order=self.order,
            product=self.partial,
            quantity=2,
            created_by=self.superuser,
        )

        short = self.client.get('/order/api/export-exclusions/order-lines/', {'q': 'K'})
        self.assertEqual(short.status_code, 200)
        self.assertEqual(short.json()['results'], [])

        found = self.client.get('/order/api/export-exclusions/order-lines/', {'q': 'Export Customer'})
        self.assertEqual(found.status_code, 200)
        rows = found.json()['results']
        by_sku = {row['product_sku']: row for row in rows}
        self.assertEqual(set(by_sku), {'DROP-1', 'KEEP-1'})
        self.assertEqual(by_sku['KEEP-1']['order_line_quantity'], 5)
        self.assertEqual(by_sku['KEEP-1']['order_id'], 'AB12CD34')
        self.assertEqual(by_sku['KEEP-1']['customer_name'], 'Export Customer')

        both = self.client.get('/order/api/export-exclusions/order-lines/', {'q': 'keep-1'})
        self.assertEqual(
            {row['order_id'] for row in both.json()['results']},
            {'AB12CD34', 'ZZ99YY88'},
        )

        added = self.client.post(
            '/order/api/export-exclusions/add/',
            data=json.dumps({
                'order_id': 'ab12cd34',
                'product_id': self.kept.pk,
                'quantity': 3,
            }),
            content_type='application/json',
        )
        self.assertEqual(added.status_code, 200, added.content[:300])
        exclusion = SimpleReportExclusion.objects.get(order=self.order, product=self.kept)
        self.assertEqual(exclusion.quantity, 3)
        self.assertEqual(exclusion.source_reference, 'AB12CD34')
        self.assertEqual(exclusion.source_sku, 'KEEP-1')
        self.assertEqual(exclusion.created_by, self.superuser)
        self.assertEqual(added.json()['exclusion']['order_line_quantity'], 5)

        remaining = self.client.get('/order/api/export-exclusions/order-lines/', {'q': 'KEEP-1'})
        self.assertNotIn(
            'AB12CD34',
            {row['order_id'] for row in remaining.json()['results']},
        )

        duplicate = self.client.post(
            '/order/api/export-exclusions/add/',
            data=json.dumps({
                'order_id': 'AB12CD34',
                'product_id': self.kept.pk,
                'quantity': 1,
            }),
            content_type='application/json',
        )
        self.assertEqual(duplicate.status_code, 409)
        exclusion.refresh_from_db()
        self.assertEqual(exclusion.quantity, 3)

        missing = self.client.post(
            '/order/api/export-exclusions/add/',
            data=json.dumps({
                'order_id': 'AB12CD34',
                'product_id': self.other.pk,
                'quantity': 1,
            }),
            content_type='application/json',
        )
        self.assertEqual(missing.status_code, 400)
        self.assertFalse(SimpleReportExclusion.objects.filter(product=self.other).exists())

        whole_line = self.client.post(
            '/order/api/export-exclusions/add/',
            data=json.dumps({'order_id': 'AB12CD34', 'product_id': self.dropped.pk}),
            content_type='application/json',
        )
        self.assertEqual(whole_line.status_code, 200, whole_line.content[:300])
        self.assertEqual(
            SimpleReportExclusion.objects.get(order=self.order, product=self.dropped).quantity,
            2,
        )

    def test_saved_list_sorts_by_transaction_date(self):
        later = Order.objects.create(
            id='LATE0001',
            agent=self.agent,
            created_by=self.superuser,
            status=Order.OrderStatus.COMPLETED,
            customer_name='Later Clinic',
            transaction_date=date(2026, 9, 1),
        )
        earlier = Order.objects.create(
            id='EARL0001',
            agent=self.agent,
            created_by=self.superuser,
            status=Order.OrderStatus.COMPLETED,
            customer_name='Earlier Clinic',
            transaction_date=date(2026, 3, 1),
        )
        undated = Order.objects.create(
            id='UNDT0001',
            agent=self.agent,
            created_by=self.superuser,
            status=Order.OrderStatus.COMPLETED,
            customer_name='Undated Clinic',
            transaction_date=None,
        )
        undated.created_at = timezone.make_aware(datetime(2020, 1, 15, 12, 0))
        undated.save(update_fields=['created_at'])
        SimpleReportExclusion.objects.create(
            order=earlier, product=self.partial, quantity=1, created_by=self.superuser,
        )
        SimpleReportExclusion.objects.create(
            order=later, product=self.kept, quantity=1, created_by=self.superuser,
        )
        SimpleReportExclusion.objects.create(
            order=undated, product=self.dropped, quantity=1, created_by=self.superuser,
        )

        newest_first = self.client.get('/order/api/export-exclusions/')
        self.assertEqual(newest_first.status_code, 200)
        body = newest_first.json()
        self.assertEqual(body['dir'], 'desc')
        self.assertEqual(
            [row['order_id'] for row in body['results']],
            ['LATE0001', 'EARL0001', 'UNDT0001'],
        )
        self.assertEqual(body['results'][0]['transaction_date'], '2026-09-01')
        self.assertEqual(body['results'][2]['transaction_date'], '2020-01-15')

        oldest_first = self.client.get('/order/api/export-exclusions/', {'dir': 'asc'})
        self.assertEqual(
            [row['order_id'] for row in oldest_first.json()['results']],
            ['UNDT0001', 'EARL0001', 'LATE0001'],
        )

    def test_exclusion_workbook_has_transactions_and_monthly_summary(self):
        empty = self.client.get('/order/api/export-exclusions/export/')
        self.assertEqual(empty.status_code, 200)
        self.assertIn('export_exclusions.xlsx', empty['Content-Disposition'])
        empty_book = load_workbook(BytesIO(empty.content))
        self.assertEqual(empty_book.sheetnames, ['Transactions', 'Summary'])
        self.assertEqual(empty_book['Summary'].max_row, 1)

        september_a = Order.objects.create(
            id='SEPTA001',
            agent=self.agent,
            created_by=self.superuser,
            status=Order.OrderStatus.COMPLETED,
            customer_name='September A',
            transaction_date=date(2026, 9, 10),
        )
        september_b = Order.objects.create(
            id='SEPTB001',
            agent=self.agent,
            created_by=self.superuser,
            status=Order.OrderStatus.COMPLETED,
            customer_name='September B',
            transaction_date=date(2026, 9, 20),
        )
        march = Order.objects.create(
            id='MARCH001',
            agent=self.agent,
            created_by=self.superuser,
            status=Order.OrderStatus.COMPLETED,
            customer_name='March Clinic',
            transaction_date=date(2026, 3, 4),
        )
        for order, product, quantity in (
            (september_a, self.partial, 4),
            (september_b, self.partial, 1),
            (march, self.dropped, 2),
        ):
            OrderItem.objects.create(
                order=order,
                product=product,
                quantity=quantity,
                selling_price=Decimal('40.00'),
                landed_cost=Decimal('10.00'),
            )
        SimpleReportExclusion.objects.create(
            order=september_a, product=self.partial, quantity=2, created_by=self.superuser,
        )
        SimpleReportExclusion.objects.create(
            order=september_b, product=self.partial, quantity=3, created_by=self.superuser,
        )
        SimpleReportExclusion.objects.create(
            order=march, product=self.dropped, quantity=1, created_by=self.superuser,
        )

        response = self.client.get('/order/api/export-exclusions/export/', {'dir': 'asc'})
        workbook = load_workbook(BytesIO(response.content))
        transactions = list(workbook['Transactions'].iter_rows(values_only=True))
        self.assertEqual(transactions[0][1], 'Transaction Date')
        self.assertEqual(transactions[0][5], 'Excluded Quantity')
        self.assertEqual([row[0] for row in transactions[1:]], ['MARCH001', 'SEPTA001', 'SEPTB001'])
        self.assertEqual([row[5] for row in transactions[1:]], [1, 2, 3])
        self.assertEqual(transactions[2][6], 4)

        summary = list(workbook['Summary'].iter_rows(values_only=True))
        self.assertEqual(summary[0], ('Product ID', 'Product Name', 'Year', 'Month', 'Quantity'))
        self.assertEqual(summary[1][:4], ('DROP-1', 'Dropped Widget', 2026, 3))
        self.assertEqual(summary[2][:4], ('PART-1', 'Partial Widget', 2026, 9))
        self.assertIn("SUMIFS('Transactions'!$F$2:$F$4", summary[2][4])
        self.assertIn('DATE(C3,D3,1)', summary[2][4])

        filtered = self.client.get('/order/api/export-exclusions/export/', {'q': 'March Clinic'})
        filtered_book = load_workbook(BytesIO(filtered.content))
        filtered_rows = list(filtered_book['Transactions'].iter_rows(min_row=2, values_only=True))
        self.assertEqual([row[0] for row in filtered_rows], ['MARCH001'])
        self.assertEqual(filtered_book['Summary']['A2'].value, 'DROP-1')
        self.assertEqual(filtered_book['Summary'].max_row, 2)

    def test_dashboard_link_is_only_for_superusers(self):
        page = self.client.get('/manage/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Exclude for export')
        self.assertContains(page, '#export-exclusions')

        staff = Client()
        staff.force_login(self.staff)
        hidden = staff.get('/manage/')
        self.assertEqual(hidden.status_code, 200)
        self.assertNotContains(hidden, 'Exclude for export')
        self.assertNotContains(hidden, 'export-exclusions')

    def test_simple_report_subtracts_quantities_and_drops_empty_lines(self):
        SimpleReportExclusion.objects.create(
            order=self.order,
            product=self.partial,
            quantity=2,
            created_by=self.superuser,
        )
        SimpleReportExclusion.objects.create(
            order=self.order,
            product=self.dropped,
            quantity=5,
            created_by=self.superuser,
        )
        ledger_count = CommissionLedger.objects.count()
        response = self.client.get('/order/export/', {
            **self.period,
            'simple_report': '1',
            'usd_rate': '4.70',
        })
        self.assertEqual(response.status_code, 200, response.content[:200])
        sheet = load_workbook(BytesIO(response.content))['Sale Transactions']
        labels = [row[4] for row in sheet.iter_rows(min_row=4, values_only=True)]
        self.assertEqual(labels, ['Partial Widget', 'Kept Widget'])
        self.assertEqual(sheet['F4'].value, 10)
        self.assertEqual(sheet['G4'].value, 3)
        self.assertEqual(sheet['H4'].value, '=F4*G4')
        self.assertEqual(sheet['G5'].value, 4)
        self.assertEqual(sheet['H5'].value, '=F5*G5')

        self.partial_item.refresh_from_db()
        self.dropped_item.refresh_from_db()
        self.kept_item.refresh_from_db()
        self.assertEqual(self.partial_item.quantity, 5)
        self.assertEqual(self.dropped_item.quantity, 2)
        self.assertEqual(self.kept_item.quantity, 4)
        self.assertEqual(self.partial_item.profit, Decimal('150.00'))
        self.assertEqual(CommissionLedger.objects.count(), ledger_count)

    def test_simple_report_splits_one_exclusion_across_duplicate_lines(self):
        self.partial_item.quantity = 2
        self.partial_item.save()
        OrderItem.objects.create(
            order=self.order,
            product=self.partial,
            quantity=3,
            selling_price=Decimal('40.00'),
            landed_cost=Decimal('10.00'),
        )
        SimpleReportExclusion.objects.create(
            order=self.order,
            product=self.partial,
            quantity=4,
            created_by=self.superuser,
        )
        response = self.client.get('/order/export/', {
            **self.period,
            'simple_report': '1',
            'usd_rate': '4.70',
        })
        sheet = load_workbook(BytesIO(response.content))['Sale Transactions']
        partial_rows = [
            row for row in sheet.iter_rows(min_row=4, values_only=True)
            if row[4] == 'Partial Widget'
        ]
        self.assertEqual([row[6] for row in partial_rows], [1])

    def test_full_statement_and_range_export_ignore_exclusions(self):
        SimpleReportExclusion.objects.create(
            order=self.order,
            product=self.partial,
            quantity=5,
            created_by=self.superuser,
        )
        full = self.client.get('/order/export/', self.period)
        self.assertEqual(full.status_code, 200, full.content[:200])
        full_sheet = load_workbook(BytesIO(full.content)).active
        partial_rows = [
            row for row in full_sheet.iter_rows(min_row=2, values_only=True)
            if row[4] == 'Partial Widget'
        ]
        self.assertEqual(len(partial_rows), 1)
        self.assertEqual(partial_rows[0][8], 5)
        self.assertEqual(partial_rows[0][9], 200)
        self.assertEqual(partial_rows[0][10], 150)

        ranged = self.client.get('/order/export/orders-range/', {
            'start_date': self.when.isoformat(),
            'end_date': self.when.isoformat(),
        })
        self.assertEqual(ranged.status_code, 200, ranged.content[:200])
        range_sheet = load_workbook(BytesIO(ranged.content)).active
        ranged_partial = [
            row for row in range_sheet.iter_rows(min_row=2, values_only=True)
            if row[4] == 'Partial Widget'
        ]
        self.assertEqual(ranged_partial[0][8], 5)
        self.assertEqual(ranged_partial[0][10], 150)
        self.partial_item.refresh_from_db()
        self.assertEqual(self.partial_item.quantity, 5)
        self.assertEqual(self.partial_item.profit, Decimal('150.00'))
