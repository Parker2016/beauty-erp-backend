import csv
from datetime import timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from urllib.parse import unquote

from django.contrib.auth.models import User
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from openpyxl import load_workbook
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import UserProfile, UserRole
from booking.models import (
    Appointment, AppointmentDesignItem, AppointmentDesignQuote, Customer, Provider, ServiceItem, ServiceRecord, Shop,
)
from booking.test_contracts import BookingFixtures


class AppointmentExportTests(BookingFixtures, APITestCase):
    path = '/api/admin/appointments/export/'
    params = {'start_date': '2030-02-01', 'end_date': '2030-02-28'}
    headers = (
        '預約編號', '預約日期', '預約時段', '預約開始時間', '預約結束時間', '預約工時（分鐘）', '預約狀態',
        '店家', '負責設計師', '設計師編號', '顧客姓名', 'LINE 暱稱', '顧客編號', '顧客電話', '顧客電子郵件',
        '顧客建檔時間', '服務分類', '服務項目明細', '加購項目明細', '實收金額', '支付方式', '顧客備註',
        '施作紀錄編號', '材料／色號筆記', '施作照片連結', '施作紀錄建立時間', '預約建立時間', '預約最後更新時間',
        '結帳單編號', '結帳單建立時間', '結帳小計', '預收定金', '優惠折扣', '應付尾款', '結帳項目快照', '結帳明細文字',
    )

    def read_csv(self, response):
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response['Content-Type'], 'text/csv; charset=utf-8')
        self.assertTrue(response.content.startswith(b'\xef\xbb\xbf'))
        reader = csv.reader(StringIO(response.content.decode('utf-8-sig'), newline=''))
        self.assertEqual(tuple(next(reader)), self.headers)
        return [dict(zip(self.headers, row)) for row in reader]

    def read_xlsx(self, response, *, values_only=True):
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response['Content-Type'], 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        workbook = load_workbook(BytesIO(response.content), read_only=True)
        try:
            sheet = workbook['預約總表']
            rows = sheet.iter_rows(values_only=True)
            self.assertEqual(next(rows), self.headers)
            return [dict(zip(self.headers, row)) for row in sheet.iter_rows(min_row=2, values_only=values_only)]
        finally:
            workbook.close()

    def create_appointment(self, customer, *, provider=None, start=None, **fields):
        provider = provider or self.provider
        start = parse_datetime(start or self.start)
        return Appointment.objects.create(
            shop=provider.shop, customer=customer, provider=provider, start_time=start,
            end_time=start + timedelta(minutes=90), **fields,
        )

    def make_quote(self, appointment, *, shop=None):
        quote = AppointmentDesignQuote.objects.create(
            shop=shop or appointment.shop, appointment=appointment, subtotal=1200, deposit=300, discount=900,
            total_amount=0, formatted_receipt='結帳明細\n折扣已扣除',
        )
        AppointmentDesignItem.objects.create(
            quote=quote, category='STYLE', item_name='設計款', unit_price=Decimal('123.50'), quantity=2, is_custom=True,
        )
        return quote

    def test_exports_all_three_status_labels_in_csv_and_xlsx(self):
        customer = Customer.objects.create(shop=self.shop, name='Guest')
        for state in ('PENDING', 'CONFIRMED', 'CANCELLED'):
            self.create_appointment(customer, status=state)
        self.authenticate()

        for file_format, read_rows in (('csv', self.read_csv), ('xlsx', self.read_xlsx)):
            with self.subTest(file_format=file_format):
                response = self.client.get(self.path, {**self.params, 'file_format': file_format})
                self.assertEqual([row['預約狀態'] for row in read_rows(response)], ['待確認', '已確認', '已取消'])

    def test_exports_all_columns_and_three_service_categories(self):
        appointment = self.make_appointment()
        customer = appointment.customer
        customer.email = 'guest@example.test'
        customer.save(update_fields=['email'])
        appointment.status = 'CANCELLED'
        appointment.payment_method = 'CASH'
        appointment.memo = '指甲要「亮面」, 備註 "試色"\n第二行'
        appointment.save(update_fields=['status', 'payment_method', 'memo'])
        record = ServiceRecord.objects.create(
            appointment=appointment, shop=self.shop, materials_note='P-24\n透明底膠',
            image_url='https://example.test/nail.jpg',
        )
        quote = self.make_quote(appointment)
        stamp = parse_datetime('2030-02-15T15:00:00Z')
        Customer.objects.filter(pk=customer.pk).update(created_at=stamp)
        ServiceRecord.objects.filter(pk=record.pk).update(created_at=stamp)
        AppointmentDesignQuote.objects.filter(pk=quote.pk).update(created_at=stamp)
        Appointment.objects.filter(pk=appointment.pk).update(created_at=stamp, updated_at=stamp)

        ear = ServiceItem.objects.create(shop=self.shop, name='采耳服務', category='EAR', price=500, duration_minutes=30)
        ear_only = self.create_appointment(customer, final_price=500, payment_method='TRANSFER')
        ear_only.services.add(ear)
        mixed = self.create_appointment(customer, final_price=None)
        mixed.services.add(ear)
        mixed.addons.add(self.addon)
        historical = self.create_appointment(customer, final_price=100)
        self.authenticate()

        with timezone.override('America/Los_Angeles'):
            xlsx = self.client.get(self.path, self.params)
            csv_response = self.client.get(self.path, {**self.params, 'file_format': 'csv'})
        for response, extension in ((xlsx, 'xlsx'), (csv_response, 'csv')):
            self.assertEqual(response['Cache-Control'], 'private, no-store')
            self.assertEqual(unquote(response['Content-Disposition']),
                             f"attachment; filename*=utf-8''預約總表_2030-02-01_2030-02-28.{extension}")

        rows = self.read_xlsx(xlsx)
        self.assertEqual([row['預約編號'] for row in rows], [appointment.pk, ear_only.pk, mixed.pk, historical.pk])
        self.assertEqual([row['服務分類'] for row in rows], ['美甲', '采耳', '混合', '美甲'])
        self.assertEqual([row['支付方式'] for row in rows], ['現金', '匯款', '未分類', '未分類'])
        self.assertIsNone(rows[2]['實收金額'])
        self.assertIsNone(rows[3]['施作紀錄編號'])
        self.assertIsNone(rows[3]['結帳單編號'])
        timestamp = '2030-02-15 23:00:00+08:00'
        expected = {
            '預約編號': appointment.pk, '預約日期': '2030-02-15', '預約時段': '11:30 ～ 13:00',
            '預約開始時間': '2030-02-15 11:30:00+08:00', '預約結束時間': '2030-02-15 13:00:00+08:00',
            '預約工時（分鐘）': 90, '預約狀態': '已取消', '店家': self.shop.name, '負責設計師': self.provider.name,
            '設計師編號': self.provider.pk, '顧客姓名': customer.name, 'LINE 暱稱': customer.line_display_name,
            '顧客編號': customer.pk, '顧客電話': '0900000000', '顧客電子郵件': customer.email, '顧客建檔時間': timestamp,
            '服務分類': '美甲', '服務項目明細': 'Manicure〔手部美甲｜固定定價 1000 元｜60 分鐘〕',
            '加購項目明細': 'Nail art〔加購項目｜固定定價 200 元｜30 分鐘〕',
            '實收金額': 0, '支付方式': '現金', '顧客備註': appointment.memo, '施作紀錄編號': record.pk,
            '材料／色號筆記': record.materials_note, '施作照片連結': record.image_url, '施作紀錄建立時間': timestamp,
            '預約建立時間': timestamp, '預約最後更新時間': timestamp, '結帳單編號': quote.pk, '結帳單建立時間': timestamp,
            '結帳小計': 1200, '預收定金': 300, '優惠折扣': 900, '應付尾款': 0,
            '結帳項目快照': '設計款〔進階造型｜單價 123.50 元 × 2｜臨時項目〕', '結帳明細文字': quote.formatted_receipt,
        }
        self.assertEqual(rows[0], expected)
        cells = self.read_xlsx(xlsx, values_only=False)[0]
        self.assertEqual(cells['顧客電話'].data_type, 's')
        self.assertEqual(cells['顧客電子郵件'].data_type, 's')
        self.assertEqual(cells['實收金額'].data_type, 'n')

        csv_rows = self.read_csv(csv_response)
        csv_expected = {key: str(value) for key, value in expected.items()}
        csv_expected.update({'顧客電話': "'0900000000", '結帳小計': '1200.00', '預收定金': '300.00',
                             '優惠折扣': '900.00', '應付尾款': '0.00'})
        self.assertEqual(csv_rows[0], csv_expected)
        self.assertEqual([row['服務分類'] for row in csv_rows], ['美甲', '采耳', '混合', '美甲'])
        self.assertEqual(csv_rows[2]['實收金額'], '')
        self.assertEqual(csv_rows[3]['材料／色號筆記'], '')

    def test_export_validates_date_range_format_and_empty_results(self):
        self.authenticate()
        for params in ({}, {'start_date': '2030-02-01'}, {'end_date': '2030-03-01'},
                       {'start_date': '2030-02-30', 'end_date': '2030-03-01'},
                       {'start_date': '2030-03-01', 'end_date': '2030-02-01'},
                       {'start_date': '2030-01-01', 'end_date': '2030-04-01'},
                       {**self.params, 'provider_id': 'unknown'}, {**self.params, 'file_format': 'pdf'}):
            with self.subTest(params=params):
                response = self.client.get(self.path, params)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(set(response.json()), {'error'})
        max_range = {'start_date': '2030-01-01', 'end_date': '2030-03-31'}
        self.assertEqual(self.read_csv(self.client.get(self.path, {**max_range, 'file_format': 'csv'})), [])
        self.assertEqual(self.read_xlsx(self.client.get(self.path, max_range)), [])

    def test_export_uses_taipei_midnight_and_orders_by_start_then_id(self):
        customer = Customer.objects.create(shop=self.shop, name='Guest')
        later = self.create_appointment(customer, start='2030-02-28T15:45:00Z')
        self.create_appointment(customer, start='2030-01-31T15:59:59.999999Z')
        first = self.create_appointment(customer, start='2030-01-31T16:00:00Z')
        second = self.create_appointment(customer, start='2030-01-31T16:00:00Z')
        self.create_appointment(customer, start='2030-02-28T16:00:00Z')
        self.authenticate()
        with timezone.override('America/Los_Angeles'):
            rows = self.read_csv(self.client.get(self.path, {**self.params, 'file_format': 'csv'}))
        self.assertEqual([row['預約編號'] for row in rows], [str(item.pk) for item in (first, second, later)])
        self.assertEqual(rows[0]['預約日期'], '2030-02-01')
        self.assertEqual(rows[-1]['預約時段'], '23:45 ～ 2030-03-01 01:15')

    def test_formula_like_text_is_escaped_in_csv_and_is_literal_in_xlsx(self):
        appointment = self.make_appointment()
        customer = appointment.customer
        customer.name = '=預約姓名'
        customer.line_display_name = '+暱稱'
        customer.email = '@guest@example.test'
        customer.save(update_fields=['name', 'line_display_name', 'email'])
        appointment.memo = ' \t-文字, "原文"\n換行'
        appointment.final_price = -30
        appointment.save(update_fields=['memo', 'final_price'])
        ServiceRecord.objects.create(appointment=appointment, shop=self.shop, materials_note='\n=色號')
        self.authenticate()
        csv_row = self.read_csv(self.client.get(self.path, {**self.params, 'file_format': 'csv'}))[0]
        xlsx_row = self.read_xlsx(self.client.get(self.path, self.params), values_only=False)[0]
        for column, text in {'顧客姓名': customer.name, 'LINE 暱稱': customer.line_display_name,
                             '顧客電子郵件': customer.email, '顧客備註': appointment.memo,
                             '材料／色號筆記': '\n=色號'}.items():
            self.assertEqual(csv_row[column], "'" + text)
            self.assertEqual(xlsx_row[column].data_type, 's')
            self.assertEqual(xlsx_row[column].value, text)
        self.assertEqual(csv_row['實收金額'], '-30')
        self.assertEqual(xlsx_row['實收金額'].value, -30)

    def test_oversized_excel_cell_returns_date_range_export_error_and_csv_keeps_full_text(self):
        appointment = self.make_appointment()
        notes = '備' * 32768
        Appointment.objects.filter(pk=appointment.pk).update(memo=notes)
        self.authenticate()
        response = self.client.get(self.path, self.params)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(f'預約 #{appointment.pk} 的「顧客備註」', response.json()['error'])
        self.assertIn('請改用 CSV', response.json()['error'])
        csv_row = self.read_csv(self.client.get(self.path, {**self.params, 'file_format': 'csv'}))[0]
        self.assertEqual(csv_row['顧客備註'], notes)

    def test_manager_and_staff_exports_are_scoped_to_their_shop_and_provider(self):
        self.assertEqual(self.client.get(self.path, self.params).status_code, status.HTTP_401_UNAUTHORIZED)
        customer = Customer.objects.create(shop=self.shop, name='Guest')
        coworker = Provider.objects.create(shop=self.shop, name='Coworker')
        other_shop = Shop.objects.create(name='Other shop')
        other_provider = Provider.objects.create(shop=other_shop, name='Other provider')
        other_customer = Customer.objects.create(shop=other_shop, name='Other guest')
        own = self.create_appointment(customer)
        colleague = self.create_appointment(customer, provider=coworker)
        self.create_appointment(other_customer, provider=other_provider)
        UserProfile.objects.filter(user=self.user).update(provider=None)
        staff = User.objects.create_user('export-staff')
        profile = UserProfile.objects.create(user=staff, shop=self.shop, provider=self.provider, role=UserRole.STAFF)
        params = {**self.params, 'shop_id': other_shop.pk, 'view': 'availability'}
        for user, all_ids, coworker_ids in ((self.user, [own.pk, colleague.pk], [colleague.pk]), (staff, [own.pk], [])):
            self.client.force_authenticate(user=user)
            for provider, expected in (('all', all_ids), (self.provider.pk, [own.pk]),
                                       (coworker.pk, coworker_ids), (other_provider.pk, [])):
                for file_format, read_rows in (('csv', self.read_csv), ('xlsx', self.read_xlsx)):
                    with self.subTest(user=user.username, provider=provider, file_format=file_format):
                        response = self.client.get(self.path, {**params, 'provider_id': provider, 'file_format': file_format})
                        rows = read_rows(response)
                        self.assertEqual([int(row['預約編號']) for row in rows], expected)
        for provider in (None, other_provider):
            profile.provider = provider
            profile.save(update_fields=['provider'])
            self.client.force_authenticate(user=User.objects.get(pk=staff.pk))
            self.assertEqual(self.client.get(self.path, params).status_code, status.HTTP_403_FORBIDDEN)

    def test_export_excludes_rows_and_details_with_foreign_shop_links(self):
        local = self.make_appointment()
        foreign_shop = Shop.objects.create(name='隱藏店家')
        foreign_provider = Provider.objects.create(shop=foreign_shop, name='隱藏設計師')
        foreign_customer = Customer.objects.create(shop=foreign_shop, name='隱藏顧客')
        foreign_service = ServiceItem.objects.create(
            shop=foreign_shop, name='隱藏服務', category='EAR', price=50, duration_minutes=10,
        )
        local.services.add(foreign_service)
        local.addons.add(foreign_service)
        ServiceRecord.objects.create(shop=foreign_shop, appointment=local, materials_note='隱藏施作紀錄')
        self.make_quote(local, shop=foreign_shop)
        self.create_appointment(foreign_customer)
        Appointment.objects.create(shop=self.shop, customer=local.customer, provider=foreign_provider,
                                   start_time=local.start_time, end_time=local.end_time)
        self.authenticate()
        rows = self.read_csv(self.client.get(self.path, {**self.params, 'file_format': 'csv'}))
        self.assertEqual([row['預約編號'] for row in rows], [str(local.pk)])
        self.assertEqual(rows[0]['服務分類'], '美甲')
        self.assertNotIn('隱藏服務', rows[0]['服務項目明細'])
        self.assertNotIn('隱藏服務', rows[0]['加購項目明細'])
        for column in ('施作紀錄編號', '材料／色號筆記', '結帳單編號', '結帳明細文字', '結帳項目快照'):
            self.assertEqual(rows[0][column], '')

    def test_export_query_count_is_fixed_with_one_or_many_appointments(self):
        first = self.make_appointment()
        self.make_quote(first)
        self.client.force_authenticate(user=User.objects.select_related('profile').get(pk=self.user.pk))
        for added, expected in ((0, 1), (8, 9)):
            for _ in range(added):
                appointment = self.create_appointment(first.customer)
                appointment.services.add(self.service)
                appointment.addons.add(self.addon)
                ServiceRecord.objects.create(shop=self.shop, appointment=appointment)
                self.make_quote(appointment)
            for file_format in ('xlsx', 'csv'):
                with self.subTest(total=expected, file_format=file_format):
                    with self.assertNumQueries(4):
                        response = self.client.get(self.path, {**self.params, 'file_format': file_format})
                    rows = self.read_xlsx(response) if file_format == 'xlsx' else self.read_csv(response)
                    self.assertEqual(len(rows), expected)
