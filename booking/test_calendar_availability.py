from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from accounts.models import UserProfile, UserRole
from booking.models import Appointment, AppointmentDesignQuote, Customer, Provider, ServiceItem, Shop
from booking.test_contracts import BookingFixtures


class StaffCalendarAvailabilityTests(BookingFixtures, APITestCase):
    calendar_path = '/api/admin/calendar/'
    options_path = '/api/admin/services/provider_options/'
    day = '2030-02-15'
    staff_view = {'view': 'availability'}

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # The account role takes precedence over the provider's display flag.
        cls.staff_provider = Provider.objects.create(shop=cls.shop, name='Staff', is_manager=True)
        cls.staff = User.objects.create_user('calendar-staff')
        UserProfile.objects.create(
            user=cls.staff, shop=cls.shop, provider=cls.staff_provider, role=UserRole.STAFF,
        )
        cls.coworker = Provider.objects.create(shop=cls.shop, name='Coworker')
        cls.unlinked_manager = Provider.objects.create(shop=cls.shop, name='Unlinked manager', is_manager=True)
        cls.other_shop = Shop.objects.create(name='Other shop')
        cls.other_provider = Provider.objects.create(shop=cls.other_shop, name='Other provider')

    def setUp(self):
        super().setUp()
        self.use_account(self.staff)

    def use_account(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}')

    def calendar(self, **params):
        return self.client.get(self.calendar_path, {'start_date': self.day, 'end_date': self.day, **params})

    def appointment(self, provider, start=None, end=None, *, status='CONFIRMED'):
        customer, _ = Customer.objects.get_or_create(
            shop_id=provider.shop_id, phone=f'09{provider.pk:08d}',
            defaults={'name': 'Private guest', 'line_display_name': 'Private LINE'},
        )
        appointment = Appointment.objects.create(
            shop_id=provider.shop_id, customer=customer, provider=provider,
            start_time=parse_datetime(start or self.start), end_time=parse_datetime(end or self.end), status=status,
            final_price=1200, payment_method='CASH', memo='Private memo',
        )
        if provider.shop_id == self.shop.pk:
            appointment.services.add(self.service)
            appointment.addons.add(self.addon)
        return appointment

    def assert_busy(self, event, provider, start, end):
        self.assertEqual(event, {
            'kind': 'busy', 'event_key': f'busy:{provider.pk}:{start}',
            'provider_id': provider.pk, 'provider_name': provider.name,
            'start_time': start, 'end_time': end, 'can_edit': False,
            'final_price': None, 'payment_method': None, 'memo': None, 'customer': None,
            'services': [], 'addons': [],
        })

    def test_staff_sees_full_own_events_and_masked_same_shop_events(self):
        own = self.appointment(self.staff_provider)
        manager = self.appointment(self.provider)
        colleague = self.appointment(self.coworker)
        self.appointment(self.other_provider)
        legacy = self.calendar(provider_id='all').json()
        self.assertEqual([event['id'] for event in legacy], [own.pk])
        self.assertEqual(legacy[0]['final_price'], 1200)
        self.assertNotIn('kind', legacy[0])

        expected_own = {**legacy[0], 'kind': 'appointment', 'provider_id': self.staff_provider.pk, 'can_edit': True}
        for filters in ({}, {'provider_id': self.staff_provider.pk}):
            with self.subTest(filters=filters):
                response = self.calendar(**self.staff_view, **filters)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.json(), [expected_own])

        response = self.calendar(**self.staff_view, provider_id='all', shop_id=self.other_shop.pk)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        events = {event['provider_id']: event for event in response.json()}
        self.assertEqual(set(events), {self.staff_provider.pk, self.provider.pk, self.coworker.pk})
        self.assertEqual(events[self.staff_provider.pk], expected_own)
        for appointment in (manager, colleague):
            with self.subTest(provider=appointment.provider_id):
                provider = appointment.provider
                self.assert_busy(events[provider.pk], provider, self.start, self.end)
                response = self.calendar(**self.staff_view, provider_id=f'00{provider.pk}')
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.json(), [events[provider.pk]])

        manager.customer.name = 'Renamed guest'
        manager.customer.phone = '0900000000'
        manager.customer.line_display_name = 'Renamed LINE'
        manager.customer.save()
        manager.services.clear()
        manager.addons.clear()
        self.service.price = 9099
        self.service.save(update_fields=['price'])
        Appointment.objects.filter(pk=manager.pk).update(final_price=9876, payment_method='TRANSFER', memo='Changed')
        self.assertEqual(self.calendar(**self.staff_view, provider_id=self.provider.pk).json(), [events[self.provider.pk]])

        self.use_account(self.user)
        legacy = self.calendar(provider_id=self.staff_provider.pk).json()
        self.assertEqual(legacy[0]['id'], own.pk)
        self.assertEqual(legacy[0]['final_price'], 1200)
        self.assertNotIn('kind', legacy[0])
        self.assertEqual(self.calendar(**self.staff_view, provider_id=self.staff_provider.pk).json(), legacy)

    def test_busy_blocks_round_merge_split_cross_midnight_and_ignore_cancelled(self):
        for start, end, appointment_status in (
            ('2030-02-14T23:52:00+08:00', '2030-02-15T00:04:00+08:00', 'PENDING'),
            ('2030-02-15T00:39:00+08:00', '2030-02-15T01:00:00+08:00', 'CONFIRMED'),
            ('2030-02-15T00:55:00+08:00', '2030-02-15T01:03:00+08:00', 'CONFIRMED'),
            ('2030-02-15T01:30:00+08:00', '2030-02-15T02:00:00+08:00', 'CANCELLED'),
            ('2030-02-15T02:00:00+08:00', '2030-02-15T02:30:00.000001+08:00', 'CONFIRMED'),
            ('2030-02-15T23:56:00+08:00', '2030-02-16T00:30:00+08:00', 'CONFIRMED'),
        ):
            self.appointment(self.provider, start, end, status=appointment_status)
        expected = [
            ('2030-02-14T23:30:00+08:00', '2030-02-15T00:00:00+08:00'),
            ('2030-02-15T00:00:00+08:00', '2030-02-15T01:30:00+08:00'),
            ('2030-02-15T02:00:00+08:00', '2030-02-15T03:00:00+08:00'),
            ('2030-02-15T23:30:00+08:00', '2030-02-16T00:00:00+08:00'),
            ('2030-02-16T00:00:00+08:00', '2030-02-16T00:30:00+08:00'),
        ]
        for query, intervals in (
            ({}, expected[1:4]),
            ({'start_date': '2030-02-14', 'end_date': '2030-02-16'}, expected),
        ):
            with self.subTest(query=query):
                response = self.calendar(**self.staff_view, provider_id=self.provider.pk, **query)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(len(response.json()), len(intervals))
                for event, (start, end) in zip(response.json(), intervals):
                    self.assert_busy(event, self.provider, start, end)

    def test_calendar_rejects_invalid_filters_and_excludes_cross_shop_links(self):
        own = self.appointment(self.staff_provider)
        outsider = self.appointment(self.other_provider)
        foreign_item = ServiceItem.objects.create(shop=self.other_shop, name='Other service', duration_minutes=30, price=9876)
        own.services.add(foreign_item)
        invalid_appointments = [
            self.appointment(self.coworker),
            self.appointment(self.other_provider),
        ]
        Appointment.objects.filter(pk=invalid_appointments[0].pk).update(customer_id=outsider.customer_id)
        Appointment.objects.filter(pk=invalid_appointments[1].pk).update(shop_id=self.shop.pk)
        response = self.calendar(**self.staff_view, provider_id='all', shop_id=self.other_shop.pk)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([event['id'] for event in response.json()], [own.pk])
        self.assertEqual([item['id'] for item in response.json()[0]['services']], [self.service.pk])

        for provider in (self.other_provider.pk, 999999, '9' * 80):
            response = self.calendar(**self.staff_view, provider_id=provider, shop_id=self.other_shop.pk)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(response.json(), [])
        for provider in ('', '-1', '0', '１', '2.0', 'ALL', [self.provider.pk, 'all']):
            with self.subTest(provider=provider):
                response = self.calendar(**self.staff_view, provider_id=provider)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('error', response.json())
        self.assertEqual(self.calendar(**self.staff_view, end_date='2030-02-14').status_code, status.HTTP_400_BAD_REQUEST)

    def test_provider_options_keep_existing_shape_and_add_same_shop_manager_labels(self):
        expected = [
            {'id': provider.pk, 'name': provider.name, 'is_manager': is_manager}
            for provider, is_manager in (
                (self.provider, True), (self.staff_provider, False),
                (self.coworker, False), (self.unlinked_manager, True),
            )
        ]
        for account in (self.staff, self.user):
            with self.subTest(role=account.username):
                self.use_account(account)
                response = self.client.get(self.options_path, {'shop_id': self.other_shop.pk})
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.json(), [{'id': item['id'], 'name': item['name']} for item in expected])
                response = self.client.get(self.options_path, {**self.staff_view, 'shop_id': self.other_shop.pk})
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.json(), expected)
        self.use_account(self.staff)
        self.assertEqual(self.client.get('/api/admin/services/').status_code, status.HTTP_403_FORBIDDEN)

    def test_availability_and_options_require_jwt_and_valid_same_shop_binding(self):
        self.client.credentials()
        self.assertEqual(self.calendar(**self.staff_view).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.client.get(self.options_path, self.staff_view).status_code, status.HTTP_401_UNAUTHORIZED)
        self.use_account(self.staff)
        for provider in (None, self.other_provider.pk):
            with self.subTest(provider=provider):
                UserProfile.objects.filter(user=self.staff).update(provider_id=provider)
                self.assertEqual(self.calendar(**self.staff_view).status_code, status.HTTP_403_FORBIDDEN)
                self.assertEqual(self.client.get(self.options_path, self.staff_view).status_code, status.HTTP_403_FORBIDDEN)

    def test_availability_does_not_widen_stats_records_or_appointment_access(self):
        own = self.appointment(self.staff_provider)
        pending = self.appointment(self.staff_provider, status='PENDING')
        cancelled = self.appointment(self.staff_provider, status='CANCELLED')
        others = [self.appointment(provider) for provider in (self.provider, self.coworker, self.other_provider)]
        for appointment in others:
            AppointmentDesignQuote.objects.create(
                appointment=appointment, shop_id=appointment.shop_id, subtotal=7090, total_amount=7090,
            )
        visible_providers = {
            event['provider_id'] for event in self.calendar(**self.staff_view, provider_id='all').json()
            if event['kind'] == 'busy'
        }
        self.assertEqual(visible_providers, {self.provider.pk, self.coworker.pk})

        params = {**self.staff_view, 'shop_id': self.other_shop.pk, 'start_date': self.day, 'end_date': self.day}
        records_path = '/api/admin/appointments-records/'
        own_ids = {own.pk, pending.pk, cancelled.pk}
        with patch('booking.managers.timezone.now', return_value=parse_datetime(self.start)):
            for provider in ('all', self.staff_provider.pk, *(appointment.provider_id for appointment in others)):
                with self.subTest(provider=provider):
                    query = {**params, 'provider_id': provider}
                    scope_is_own = provider in ('all', self.staff_provider.pk)
                    amount = own.final_price if scope_is_own else 0
                    counts = {'total': 3, 'confirmed': 1, 'pending': 1} if scope_is_own else dict.fromkeys(
                        ('total', 'confirmed', 'pending'), 0,
                    )
                    response = self.client.get('/api/admin/stats/', query)
                    self.assertEqual(response.status_code, status.HTTP_200_OK)
                    period = {
                        'start_date': self.day, 'end_date': self.day, 'counts': counts,
                        'revenue': {
                            'total': amount, 'by_payment_method': {'CASH': amount, 'TRANSFER': 0, 'UNCLASSIFIED': 0},
                            'by_service_category': {'NAIL': amount, 'EAR': 0},
                        },
                    }
                    self.assertEqual(response.json(), {
                        'revenue': {'today': amount, 'week': amount, 'month': amount},
                        'today_counts': counts, 'period': period,
                    })
                    page = self.client.get(f'{records_path}paginated/', query)
                    self.assertEqual(page.status_code, status.HTTP_200_OK)
                    ids = own_ids if scope_is_own else set()
                    self.assertEqual(page.json()['count'], len(ids))
                    self.assertEqual({row['id'] for row in page.json()['results']}, ids)
        response = self.client.get(records_path, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual({row['id'] for row in response.json()}, own_ids)

        for appointment in others:
            detail = f'{records_path}{appointment.pk}/'
            quote = f'/api/admin/appointments/{appointment.pk}/quote/'
            with self.subTest(appointment=appointment.pk):
                for path in (detail, quote, f'/api/appointments/{appointment.pk}/'):
                    self.assertEqual(self.client.get(path, params).status_code, status.HTTP_404_NOT_FOUND)
                for method in (self.client.put, self.client.patch):
                    self.assertEqual(method(detail, {'final_price': 1}, format='json').status_code, status.HTTP_404_NOT_FOUND)
                    self.assertEqual(method(quote, {'total_amount': 1}, format='json').status_code, status.HTTP_404_NOT_FOUND)
                appointment.refresh_from_db()
                self.assertEqual(appointment.final_price, 7090)

    def test_availability_and_options_do_not_add_queries_per_row(self):
        self.appointment(self.staff_provider)
        self.appointment(self.provider)
        for size in (2, 14):
            with self.subTest(size=size):
                with CaptureQueriesContext(connection) as queries:
                    response = self.calendar(**self.staff_view, provider_id='all')
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(len(response.json()), size)
                self.assertEqual(len(queries), 7)
                with self.assertNumQueries(4):
                    options = self.client.get(self.options_path, self.staff_view)
                self.assertEqual(options.status_code, status.HTTP_200_OK)
                if size == 2:
                    for index in range(6):
                        colleague = Provider.objects.create(shop=self.shop, name=f'Team member {index}')
                        self.appointment(colleague)
                        self.appointment(self.staff_provider)
