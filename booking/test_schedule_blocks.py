from datetime import date
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from openpyxl import load_workbook
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from accounts.models import UserProfile, UserRole
from booking import services
from booking.models import Appointment, Customer, Provider, ProviderShift, ScheduleBlock, ServiceItem, ServiceRecord, Shop
from booking.test_contracts import BookingFixtures


class ScheduleBlockTests(BookingFixtures, APITestCase):
    blocks_path = '/api/admin/schedule-blocks/'
    calendar_path = '/api/admin/calendar/'
    day = {'start_date': '2030-02-15', 'end_date': '2030-02-15'}

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.staff_provider = Provider.objects.create(shop=cls.shop, name='Staff stylist')
        cls.staff = User.objects.create_user('staff')
        UserProfile.objects.create(user=cls.staff, role=UserRole.STAFF, shop=cls.shop, provider=cls.staff_provider)
        cls.other_shop = Shop.objects.create(name='Other shop')
        cls.outsider = Provider.objects.create(shop=cls.other_shop, name='Outside stylist')

    def setUp(self):
        super().setUp()
        self.use_account(self.user)

    def use_account(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}')

    def block_payload(self, **overrides):
        return {'provider_id': self.provider.pk, 'start_time': '2030-02-15T13:10:00+08:00',
                'end_time': '2030-02-15T13:40:00+08:00', 'title': '去銀行辦事', **overrides}

    def create_block(self, **overrides):
        response = self.client.post(self.blocks_path, self.block_payload(**overrides), format='json')
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def block_path(self, block):
        return f"{self.blocks_path}{block['id']}/"

    def test_create_get_patch_list_and_delete_return_the_schedule_block_contract(self):
        block = self.create_block(title='  去銀行辦事  ')
        self.assertEqual(block, {
            **self.block_payload(), 'memo': '', 'kind': 'block', 'event_key': f"block:{block['id']}",
            'can_edit': True, 'provider_name': self.provider.name, 'id': block['id'],
            'shop_id': self.shop.pk, 'created_by_id': self.user.pk,
            'created_at': block['created_at'], 'updated_at': block['updated_at'],
        })
        self.assertEqual(parse_datetime(block['created_at']).utcoffset().total_seconds(), 8 * 3600)
        url = self.block_path(block)
        response = self.client.get(url)
        self.assertEqual(response.json(), block)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        moved = self.client.patch(url, {'provider_id': self.staff_provider.pk, 'memo': ' 帶印章 '}, format='json')
        self.assertEqual(moved.status_code, 200)
        self.assertEqual(moved.json()['provider_id'], self.staff_provider.pk)
        self.assertEqual(moved.json()['memo'], ' 帶印章 ')
        self.assertEqual(moved.json()['created_by_id'], self.user.pk)
        listing = self.client.get(self.blocks_path, {**self.day, 'provider_id': self.staff_provider.pk})
        self.assertEqual(listing.json(), [moved.json()])
        self.assertEqual(listing['Cache-Control'], 'private, no-store')
        self.assertEqual(self.client.get(self.blocks_path, {**self.day, 'provider_id': self.provider.pk}).json(), [])
        self.assertEqual(self.client.put(url, self.block_payload(), format='json').status_code, 405)
        deleted = self.client.delete(url)
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(deleted.content, b'')
        self.assertEqual(deleted['Cache-Control'], 'private, no-store')
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_validates_payload_and_list_filters(self):
        for field, value in (
            ('title', ' \t '), ('title', '事' * 121), ('title', 12), ('memo', '備' * 2001), ('memo', None),
            ('provider_id', None), ('shop_id', self.other_shop.pk), ('created_by_id', self.staff.pk),
            ('start_time', '2030-02-15T13:10:00'), ('start_time', '2030-02-15T13:10:01+08:00'),
            ('start_time', '2030-02-15T13:10:00.0000001+08:00'),
            ('start_time', '2030-02-15T13:10:00+07:99'),
            ('end_time', '2030-02-15T13:10:00+08:00'), ('end_time', '2030-02-15T13:09:00+08:00'),
            ('end_time', '2030-02-16T00:01:00+08:00'), ('end_time', '2030-02-17T00:00:00+08:00'),
        ):
            with self.subTest(field=field, value=str(value)[:60]):
                response = self.client.post(self.blocks_path, self.block_payload(**{field: value}), format='json')
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn(field, response.json())
                self.assertEqual(response['Cache-Control'], 'private, no-store')
        for field in ('provider_id', 'start_time', 'end_time', 'title'):
            with self.subTest(missing=field):
                data = self.block_payload()
                data.pop(field)
                response = self.client.post(self.blocks_path, data, format='json')
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.json())
        for params in ({}, {**self.day, 'end_date': '2030-02-14'}, {**self.day, 'end_date': '2030-06-01'},
                       {**self.day, 'provider_id': '-1'}, {**self.day, 'provider_id': '1.0'},
                       {**self.day, 'provider_id': [1, 2]}):
            with self.subTest(params=params):
                self.assertEqual(self.client.get(self.blocks_path, params).status_code, 400)
        self.assertFalse(ScheduleBlock.objects.exists())
        out_of_range = f'{self.blocks_path}{2**63}/'
        self.assertEqual(self.client.get(out_of_range).status_code, 404)
        self.assertEqual(self.client.delete(out_of_range).status_code, 404)

    def test_allows_past_breaks_and_days_off_and_uses_taipei_midnight_boundary(self):
        ProviderShift.objects.create(provider=self.provider, date=date(2030, 2, 17), is_off=True)
        for start, end in (
            ('2030-02-01T05:00:00Z', '2030-02-01T05:15:00Z'),  # past and no shift
            ('2030-02-15T11:02:00+08:00', '2030-02-15T11:27:00+08:00'),  # break
            ('2030-02-17T23:59:00+08:00', '2030-02-17T16:00:00Z'),  # day off until Taipei midnight
        ):
            self.create_block(start_time=start, end_time=end)
        midnight = ScheduleBlock.objects.latest('start_time')
        self.assertEqual(midnight.end_time, parse_datetime('2030-02-18T00:00:00+08:00'))
        previous_day = {'start_date': '2030-02-17', 'end_date': '2030-02-17'}
        next_day = {'start_date': '2030-02-18', 'end_date': '2030-02-18'}
        self.assertEqual([block['id'] for block in self.client.get(self.blocks_path, previous_day).json()], [midnight.pk])
        self.assertEqual(self.client.get(self.blocks_path, next_day).json(), [])
        response = self.client.patch(f'{self.blocks_path}{midnight.pk}/', {'end_time': '2030-02-18T00:01+08:00'}, format='json')
        self.assertEqual(response.status_code, 400)
        midnight.refresh_from_db()
        self.assertEqual(midnight.end_time, parse_datetime('2030-02-18T00:00:00+08:00'))

    def test_booking_and_schedule_block_conflicts_roll_back_and_accept_adjacent_times(self):
        appointment = self.make_appointment()
        payload = self.block_payload(start_time='2030-02-15T12:59:00+08:00')
        for state in ('PENDING', 'CONFIRMED'):
            Appointment.objects.filter(pk=appointment.pk).update(status=state)
            response = self.client.post(self.blocks_path, payload, format='json')
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()['code'], 'appointment_conflict')
        adjacent = self.create_block(start_time=self.end)
        response = self.client.patch(self.block_path(adjacent), {'title': '修改原行程'}, format='json')
        self.assertEqual(response.status_code, 200)
        response = self.client.patch(self.block_path(adjacent), {'start_time': payload['start_time']}, format='json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'appointment_conflict')
        response = self.client.post(self.blocks_path, self.block_payload(), format='json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'schedule_block_conflict')
        next_block = self.create_block(start_time=adjacent['end_time'], end_time='2030-02-15T14:00:00+08:00')
        response = self.client.patch(self.block_path(next_block), {'start_time': adjacent['start_time']}, format='json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'schedule_block_conflict')
        self.assertEqual(self.client.get(self.block_path(next_block)).json(), next_block)
        Appointment.objects.filter(pk=appointment.pk).update(status='CANCELLED')
        response = self.client.patch(self.block_path(adjacent), {'start_time': payload['start_time']}, format='json')
        self.assertEqual(response.status_code, 200)

    def test_daily_monthly_and_public_creation_use_actual_interval_then_release_after_delete(self):
        path = f'/api/providers/{self.provider.pk}/'
        params = {'shop_id': self.shop.pk, 'service_ids[]': [self.service.pk], 'addon_ids[]': [self.addon.pk]}
        daily = {**params, 'date': self.day['start_date']}
        month = {**params, 'year': 2030, 'month': 2}
        expected = [{'start_time': self.start, 'end_time': self.end}]
        self.assertEqual(self.client.get(f'{path}available_slots/', daily).json(), expected)
        block = self.create_block(start_time='2030-02-15T12:59:00+08:00', end_time=self.end)
        self.assertEqual(self.client.get(f'{path}available_slots/', daily).json(), [])
        monthly = self.client.get(f'{path}month_availability/', month).json()
        self.assertEqual(monthly['month_status'][self.day['start_date']], 'FULL')
        self.assertIsNone(monthly['first_available_date'])
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post('/api/appointments/', self.booking_payload(), format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {'start_time': [services.SLOT_CONFLICT_MESSAGE]})
        self.assertFalse(Appointment.objects.exists())
        self.assertFalse(Customer.objects.exists())
        self.notify.assert_not_called()
        self.assertEqual(self.client.delete(self.block_path(block)).status_code, 204)
        self.assertEqual(self.client.get(f'{path}available_slots/', daily).json(), expected)
        monthly = self.client.get(f'{path}month_availability/', month).json()
        self.assertEqual(monthly['month_status'][self.day['start_date']], 'AVAILABLE')
        self.assertEqual(monthly['first_available_date'], self.day['start_date'])

    def test_blocks_reschedule_transfer_service_extension_and_reactivation(self):
        self.create_block()
        self.create_block(provider_id=self.staff_provider.pk, start_time=self.start, end_time=self.end)
        appointment = self.make_appointment()
        record_url = f'/api/admin/appointments-records/{appointment.pk}/'
        longer = ServiceItem.objects.create(shop=self.shop, name='Longer service', duration_minutes=90, price=1000)
        for url, payload in (
            (record_url, {'start_time': '2030-02-15T12:00:00+08:00', 'record': {'materials_note': 'skip'}}),
            (record_url, {'service_ids': [longer.pk]}),
            (f'/api/appointments/{appointment.pk}/', {'provider_id': self.staff_provider.pk}),
        ):
            with self.subTest(payload=payload):
                response = self.client.patch(url, payload, format='json')
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn('start_time', response.json())
        appointment.refresh_from_db()
        self.assertEqual((appointment.provider_id, appointment.start_time, appointment.end_time), (
            self.provider.pk, parse_datetime(self.start), parse_datetime(self.end),
        ))
        self.assertEqual(list(appointment.services.all()), [self.service])
        self.assertFalse(ServiceRecord.objects.exists())

        cancelled = self.client.patch(record_url, {
            'status': 'CANCELLED', 'start_time': '2030-02-15T13:10:00+08:00',
        }, format='json')
        self.assertEqual(cancelled.status_code, 200)
        for state in ('PENDING', 'CONFIRMED'):
            response = self.client.patch(record_url, {'status': state}, format='json')
            self.assertEqual(response.status_code, 400)
            self.assertIn('start_time', response.json())
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, 'CANCELLED')

    def test_scopes_crud_by_shop_and_provider(self):
        manager_block = self.create_block()
        own = self.create_block(provider_id=self.staff_provider.pk)
        outside = ScheduleBlock.objects.create(
            shop=self.other_shop, provider=self.outsider, title='Foreign',
            start_time=parse_datetime(self.start), end_time=parse_datetime(self.end),
        )
        outside_url = f'{self.blocks_path}{outside.pk}/'
        response = self.client.post(self.blocks_path, self.block_payload(provider_id=self.outsider.pk), format='json')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.client.patch(self.block_path(own), {'provider_id': self.outsider.pk}, format='json').status_code, 404)
        self.assertEqual(self.client.get(self.blocks_path, {**self.day, 'provider_id': self.outsider.pk}).status_code, 404)
        self.assertEqual(self.client.get(outside_url).status_code, 404)
        self.use_account(self.staff)
        self.assertEqual(self.client.get(self.blocks_path, {**self.day, 'provider_id': 'all'}).json(), [own])
        self.assertEqual(self.client.get(self.blocks_path, {**self.day, 'provider_id': self.provider.pk}).status_code, 403)
        for url in (self.block_path(manager_block), outside_url):
            self.assertEqual(self.client.get(url).status_code, 404)
            self.assertEqual(self.client.patch(url, {'title': 'Forbidden'}, format='json').status_code, 404)
            self.assertEqual(self.client.delete(url).status_code, 404)
        for provider in (self.provider, self.outsider):
            response = self.client.post(self.blocks_path, self.block_payload(provider_id=provider.pk), format='json')
            self.assertEqual(response.status_code, 403)
            self.assertEqual(self.client.patch(self.block_path(own), {'provider_id': provider.pk}, format='json').status_code, 403)
        data = self.block_payload(start_time=own['end_time'], end_time='2030-02-15T14:00:00+08:00')
        data.pop('provider_id')
        response = self.client.post(self.blocks_path, data, format='json')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['provider_id'], self.staff_provider.pk)
        self.assertEqual(response.json()['created_by_id'], self.staff.pk)
        self.assertEqual(self.client.patch(self.block_path(own), {'title': '本人可編輯'}, format='json').status_code, 200)
        self.assertEqual(self.client.delete(self.block_path(own)).status_code, 204)
        for binding in (None, self.outsider.pk):
            UserProfile.objects.filter(user=self.staff).update(provider_id=binding)
            self.assertEqual(self.client.get(self.blocks_path, self.day).status_code, 403)
        self.client.credentials()
        response = self.client.get(self.blocks_path, self.day)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response['Cache-Control'], 'private, no-store')

    def test_calendar_includes_authorized_details_and_merges_masked_appointments_and_blocks(self):
        appointment = self.make_appointment()
        Appointment.objects.filter(pk=appointment.pk).update(
            start_time=parse_datetime('2030-02-15T13:40:00+08:00'),
            end_time=parse_datetime('2030-02-15T14:20:00+08:00'),
        )
        manager_block = self.create_block(memo='私人備註')
        staff_block = self.create_block(provider_id=self.staff_provider.pk, memo='我的備註')
        ScheduleBlock.objects.create(
            shop=self.shop, provider=self.outsider, title='Invalid shop link',
            start_time=parse_datetime(self.start), end_time=parse_datetime(self.end),
        )
        legacy_events = self.client.get(self.calendar_path, self.day).json()
        self.assertEqual([event['id'] for event in legacy_events], [appointment.pk])
        self.assertNotIn('kind', legacy_events[0])
        full_query = {**self.day, 'include_blocks': '1'}
        manager = self.client.get(self.calendar_path, full_query)
        self.assertEqual(manager['Cache-Control'], 'private, no-store')
        manager_events = manager.json()
        self.assertEqual(manager_events[-1], legacy_events[0])
        for event, block in zip(manager_events[:2], (manager_block, staff_block)):
            self.assertEqual(event, {key: block[key] for key in event})
            self.assertEqual(set(event), {
                'id', 'kind', 'event_key', 'provider_id', 'provider_name', 'start_time', 'end_time', 'title', 'memo', 'can_edit',
            })
        self.assertEqual(self.client.get(self.calendar_path, {**full_query, 'provider_id': self.staff_provider.pk}).json(),
                         [manager_events[1]])
        self.use_account(self.staff)
        staff_query = {**full_query, 'view': 'availability', 'provider_id': 'all'}
        busy = {
            'kind': 'busy', 'event_key': f'busy:{self.provider.pk}:2030-02-15T13:00:00+08:00',
            'provider_id': self.provider.pk, 'provider_name': self.provider.name,
            'start_time': '2030-02-15T13:00:00+08:00', 'end_time': '2030-02-15T14:30:00+08:00',
            'can_edit': False, 'final_price': None, 'payment_method': None, 'memo': None,
            'customer': None, 'services': [], 'addons': [],
        }
        self.assertEqual(self.client.get(self.calendar_path, staff_query).json(), [busy, manager_events[1]])
        self.assertEqual(self.client.get(self.calendar_path, {**staff_query, 'include_blocks': '0'}).json(), [busy])
        ScheduleBlock.objects.filter(pk=manager_block['id']).update(title='已變更', memo='已變更備註')
        self.assertEqual(self.client.get(self.calendar_path, {**staff_query, 'provider_id': self.provider.pk}).json(), [busy])
        self.assertEqual(self.client.get(self.calendar_path, {**staff_query, 'provider_id': self.outsider.pk}).json(), [])

    def test_busy_splits_at_midnight_after_merging_a_block_and_a_cross_midnight_appointment(self):
        appointment = self.make_appointment()
        Appointment.objects.filter(pk=appointment.pk).update(
            start_time=parse_datetime('2030-02-15T23:40:00+08:00'),
            end_time=parse_datetime('2030-02-16T00:12:00+08:00'),
        )
        self.create_block(start_time='2030-02-15T23:10:00+08:00', end_time='2030-02-15T23:40:00+08:00')
        self.use_account(self.staff)
        events = self.client.get(self.calendar_path, {
            **self.day, 'end_date': '2030-02-16', 'provider_id': self.provider.pk, 'view': 'availability',
        }).json()
        self.assertEqual([(event['kind'], event['start_time'], event['end_time']) for event in events], [
            ('busy', '2030-02-15T23:00:00+08:00', '2030-02-16T00:00:00+08:00'),
            ('busy', '2030-02-16T00:00:00+08:00', '2030-02-16T00:30:00+08:00'),
        ])

    def test_list_calendar_and_public_availability_query_counts_stay_fixed(self):
        self.make_appointment(provider=self.staff_provider)
        self.create_block(provider_id=self.staff_provider.pk)
        self.use_account(self.staff)
        calendar_query = {**self.day, 'include_blocks': '1', 'view': 'availability', 'provider_id': 'all'}
        availability = {'shop_id': self.shop.pk, 'service_id': self.service.pk}
        queries = (
            (self.blocks_path, self.day), (self.calendar_path, calendar_query),
            (f'/api/providers/{self.provider.pk}/month_availability/', {**availability, 'year': 2030, 'month': 2}),
            (f'/api/providers/{self.provider.pk}/available_slots/', {
                **availability, 'date': self.day['start_date'],
            }),
        )

        def query_counts():
            counts = []
            for path, params in queries:
                with CaptureQueriesContext(connection) as captured:
                    self.assertEqual(self.client.get(path, params).status_code, 200)
                counts.append(len(captured))
            return counts

        before = query_counts()
        self.use_account(self.user)
        for minute in (10, 20, 30, 40, 50):
            for provider in (self.provider, self.staff_provider):
                self.create_block(provider_id=provider.pk, start_time=f'2030-02-15T10:{minute}:00+08:00',
                                  end_time=f'2030-02-15T10:{minute + 5}:00+08:00')
        self.use_account(self.staff)
        self.assertEqual(query_counts(), before)

    def test_reports_customers_and_notifications_remain_unchanged_through_crud(self):
        self.make_appointment()

        def reports():
            stats = self.client.get('/api/admin/stats/', self.day)
            records = self.client.get('/api/admin/appointments-records/')
            paginated = self.client.get('/api/admin/appointments-records/paginated/', self.day)
            export_path = '/api/admin/appointments/export/'
            csv = self.client.get(export_path, {**self.day, 'file_format': 'csv'})
            xlsx = self.client.get(export_path, {**self.day, 'file_format': 'xlsx'})
            for response in (stats, records, paginated, csv, xlsx):
                self.assertEqual(response.status_code, 200)
            workbook = load_workbook(BytesIO(xlsx.content), read_only=True)
            try:
                xlsx_rows = list(workbook.active.values)
            finally:
                workbook.close()
            customers = list(Customer.objects.filter(shop=self.shop).order_by('pk').values())
            return stats.json(), records.json(), paginated.json(), csv.content, xlsx_rows, customers

        before = reports()
        with self.captureOnCommitCallbacks(execute=True):
            block = self.create_block(memo='不可出現在報表')
            self.assertEqual(reports(), before)
            url = self.block_path(block)
            self.assertEqual(self.client.patch(url, {'title': '行程已更新'}, format='json').status_code, 200)
            self.assertEqual(reports(), before)
            self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(reports(), before)
        self.notify.assert_not_called()

    def test_django_admin_write_and_delete_use_the_shared_occupancy_lock(self):
        appointment = self.make_appointment()
        admin = User.objects.create_superuser('schedule-admin', password=self.password)
        self.client.force_login(admin)
        data = {
            'provider': self.provider.pk, 'title': '從 Django Admin 新增', 'memo': '', '_save': 'Save',
            'start_time_0': '2030-02-15', 'start_time_1': '12:00',
            'end_time_0': '2030-02-15', 'end_time_1': '13:40',
        }
        add = reverse('admin:booking_scheduleblock_add')
        conflict = self.client.post(add, data)
        self.assertContains(conflict, '此時段與既有預約重疊')
        data['start_time_1'] = '13:00'
        with patch.object(services, '_lock_providers', wraps=services._lock_providers) as lock:
            self.assertEqual(self.client.post(add, data).status_code, 302)
            block = ScheduleBlock.objects.get()
            change_url = reverse('admin:booking_scheduleblock_change', args=[block.pk])
            self.assertEqual(self.client.post(change_url, {**data, 'title': '更新行程'}).status_code, 302)
            block.refresh_from_db()
            self.assertEqual((block.title, block.shop_id, block.created_by_id), ('更新行程', self.shop.pk, admin.pk))
            appointment_url = reverse('admin:booking_appointment_change', args=[appointment.pk])
            reschedule = {
                **data, 'shop': self.shop.pk, 'customer': appointment.customer_id, 'status': 'CONFIRMED',
                'services': [self.service.pk], 'addons': [self.addon.pk],
            }
            self.assertContains(self.client.post(appointment_url, reschedule), services.SLOT_CONFLICT_MESSAGE)
            delete_url = reverse('admin:booking_scheduleblock_delete', args=[block.pk])
            self.assertEqual(self.client.post(delete_url, {'post': 'yes'}).status_code, 302)
            self.assertEqual(lock.call_count, 4)
        self.assertFalse(ScheduleBlock.objects.exists())

    def test_django_admin_limits_visibility_and_writes_even_with_model_permissions(self):
        manager_block = self.create_block(title='店長的私人事由')
        staff_block = self.create_block(provider_id=self.staff_provider.pk, title='員工自己的事由')
        self.staff.is_staff = True
        self.staff.save(update_fields=['is_staff'])
        self.staff.user_permissions.set(Permission.objects.filter(content_type__model='scheduleblock'))
        self.client.force_login(self.staff)
        listing = self.client.get(reverse('admin:booking_scheduleblock_changelist'))
        self.assertContains(listing, staff_block['title'])
        self.assertNotContains(listing, manager_block['title'])
        add = reverse('admin:booking_scheduleblock_add')
        data = {
            'provider': self.provider.pk, 'title': '試圖替他人新增', 'memo': '', '_save': 'Save',
            'start_time_0': '2030-02-15', 'start_time_1': '14:00', 'end_time_0': '2030-02-15', 'end_time_1': '15:00',
        }
        self.assertIn('provider', self.client.post(add, data).context['adminform'].form.errors)
        self.assertFalse(ScheduleBlock.objects.filter(title=data['title']).exists())
