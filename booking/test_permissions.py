from datetime import date, time, timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.test import APIClient, APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from accounts.models import UserProfile, UserRole
from booking.models import (
    Appointment, AppointmentDesignQuote, Customer, DesignPriceItem, Provider,
    ProviderShift, ServiceItem, ServiceRecord, Shop,
)
from booking.test_contracts import BookingFixtures


class BookingPermissionTests(BookingFixtures, APITestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        UserProfile.objects.filter(user=cls.user).update(provider=None)
        cls.staff = User.objects.create_user('stylist', password=cls.password)
        UserProfile.objects.create(
            user=cls.staff, shop=cls.shop, provider=cls.provider, role=UserRole.STAFF,
        )
        cls.coworker = Provider.objects.create(shop=cls.shop, name='Coworker')
        cls.other_shop = Shop.objects.create(name='Other shop')
        cls.other_provider = Provider.objects.create(shop=cls.other_shop, name='Other stylist')
        cls.other_service = ServiceItem.objects.create(
            shop=cls.other_shop, name='Other service', duration_minutes=60, price=300,
        )

        cls.own_shift = cls.provider.shifts.get()
        cls.coworker_shift = cls.make_shift(cls.coworker)
        cls.other_shift = cls.make_shift(cls.other_provider)
        cls.own_appointment = cls.make_scoped_appointment(cls.provider, 100)
        cls.coworker_appointment = cls.make_scoped_appointment(cls.coworker, 200)
        cls.other_appointment = cls.make_scoped_appointment(cls.other_provider, 400)
        cls.own_price = cls.make_price(cls.shop)
        cls.other_price = cls.make_price(cls.other_shop)

    @staticmethod
    def make_shift(provider):
        return ProviderShift.objects.create(
            provider=provider, date=date(2030, 2, 15), start_time=time(10), end_time=time(13),
        )

    @classmethod
    def make_scoped_appointment(cls, provider, price):
        customer = Customer.objects.create(shop=provider.shop, name='Customer')
        return Appointment.objects.create(
            shop=provider.shop, customer=customer, provider=provider,
            start_time=parse_datetime(cls.start), end_time=parse_datetime(cls.end),
            status='CONFIRMED', final_price=price,
        )

    @staticmethod
    def make_price(shop):
        return DesignPriceItem.objects.create(shop=shop, category='BASE', name='Price', price=100)

    @staticmethod
    def expired_header():
        token = AccessToken()
        token.set_exp(lifetime=timedelta(minutes=-5))
        return {'HTTP_AUTHORIZATION': f'Bearer {token}'}

    def authenticate_staff(self):
        login = self.client.post('/api/auth/login/', {
            'username': self.staff.username, 'password': self.password,
        })
        self.assertEqual(login.status_code, status.HTTP_200_OK)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.json()['access']}")

    def test_public_provider_reads_ignore_expired_jwt(self):
        base = f'/api/providers/{self.provider.pk}/'
        items = {'service_id': self.service.pk}
        routes = (
            ('/api/providers/', {}),
            (base, {}),
            (f'{base}services/', {}),
            (f'{base}available_slots/', {**items, 'date': '2030-02-15'}),
            (f'{base}month_availability/', {**items, 'year': 2030, 'month': 2}),
        )
        for path, params in routes:
            with self.subTest(path=path):
                query = {**params, 'shop_id': self.shop.pk}
                anonymous = self.client.get(path, query)
                expired = self.client.get(path, query, **self.expired_header())
                self.assertEqual(anonymous.status_code, status.HTTP_200_OK)
                self.assertEqual(expired.status_code, status.HTTP_200_OK)
                self.assertEqual(expired.json(), anonymous.json())

    def test_public_booking_creation_ignores_expired_jwt(self):
        for day, headers in ((16, {}), (17, self.expired_header())):
            with self.subTest(day=day):
                ProviderShift.objects.create(
                    provider=self.provider, date=date(2030, 2, day), start_time=time(10), end_time=time(13),
                )
                payload = self.booking_payload(line_uid=f'U-guest-{day}')
                payload['start_time'] = f'2030-02-{day}T11:30:00+08:00'
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post('/api/appointments/', payload, format='json', **headers)
                self.assertEqual(response.status_code, status.HTTP_201_CREATED)
                self.assertEqual(response.json()['start_time'], payload['start_time'])
        self.assertEqual(self.notify.call_count, 2)

    def test_protected_routes_require_valid_jwt(self):
        routes = (
            ('get', '/api/'),
            ('post', '/api/providers/'),
            ('patch', f'/api/providers/{self.provider.pk}/'),
            ('get', '/api/appointments/'),
            ('get', f'/api/appointments/{self.own_appointment.pk}/'),
            ('get', '/api/admin/shifts/'),
            ('post', '/api/admin/shifts/batch/'),
            ('get', '/api/admin/calendar/'),
            ('get', '/api/admin/stats/'),
            ('get', '/api/admin/services/'),
            ('get', '/api/admin/services/provider_options/'),
            ('get', '/api/admin/appointments-records/'),
            ('get', '/api/admin/design-prices/'),
            ('post', '/api/admin/design-prices/batch/'),
            ('get', f'/api/admin/appointments/{self.own_appointment.pk}/quote/'),
        )
        for method, path in routes:
            for headers in ({}, {'HTTP_AUTHORIZATION': 'Bearer invalid-token'}, self.expired_header()):
                with self.subTest(method=method, path=path, has_header=bool(headers)):
                    response = getattr(APIClient(), method)(path, **headers)
                    self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_staff_cannot_use_manager_actions(self):
        self.authenticate_staff()
        routes = (
            ('get', '/api/'),
            ('post', '/api/providers/'),
            ('patch', f'/api/providers/{self.provider.pk}/'),
            ('delete', f'/api/appointments/{self.own_appointment.pk}/'),
            ('patch', f'/api/appointments/{self.own_appointment.pk}/'),
            ('get', '/api/admin/services/'),
            ('get', '/api/admin/services/provider_options/'),
            ('post', '/api/admin/appointments-records/'),
            ('delete', f'/api/admin/appointments-records/{self.own_appointment.pk}/'),
            ('post', '/api/admin/design-prices/'),
            ('patch', f'/api/admin/design-prices/{self.own_price.pk}/'),
            ('post', '/api/admin/design-prices/batch/'),
        )
        for method, path in routes:
            with self.subTest(method=method, path=path):
                response = getattr(self.client, method)(path)
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_staff_requires_provider_in_profile_shop(self):
        for provider_id in (None, self.other_provider.pk):
            with self.subTest(provider_id=provider_id):
                UserProfile.objects.filter(user=self.staff).update(provider_id=provider_id)
                self.authenticate_staff()
                response = self.client.get('/api/admin/appointments-records/')
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_staff_shift_crud_and_batch_bind_the_authenticated_provider(self):
        self.authenticate_staff()
        path = '/api/admin/shifts/'
        created = self.client.post(path, {'date': '2030-02-20', 'is_off': True}, format='json')
        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.data)
        self.assertEqual(created.json()['provider'], self.provider.pk)
        detail = f"{path}{created.json()['id']}/"
        self.assertEqual(self.client.get(detail).status_code, status.HTTP_200_OK)

        updated = self.client.put(detail, {
            'date': '2030-02-20', 'start_time': '10:00', 'end_time': '18:00', 'is_off': False,
        }, format='json')
        self.assertEqual(updated.status_code, status.HTTP_200_OK, updated.data)
        self.assertEqual(updated.json()['provider'], self.provider.pk)
        patched = self.client.patch(detail, {'provider': self.provider.pk, 'end_time': '19:00'}, format='json')
        self.assertEqual(patched.status_code, status.HTTP_200_OK, patched.data)
        self.assertEqual(patched.json()['end_time'], '19:00:00')

        saved = self.client.post(f'{path}batch/', {'shifts': [
            {'date': '2030-02-20', 'is_off': True}, {'date': '2030-02-21', 'is_off': True},
        ]}, format='json')
        self.assertEqual(saved.status_code, status.HTTP_200_OK, saved.data)
        self.assertEqual(saved.json(), {'message': '排班資料批次儲存成功'})
        self.assertEqual(list(self.provider.shifts.filter(date__day__in=[20, 21]).values_list('is_off', flat=True)),
                         [True, True])
        self.assertEqual(self.client.delete(detail).status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(self.client.get(detail).status_code, status.HTTP_404_NOT_FOUND)

    def test_staff_cannot_target_other_shifts_or_supply_foreign_ownership(self):
        self.authenticate_staff()
        path = '/api/admin/shifts/'
        own = f'{path}{self.own_shift.pk}/'
        for provider in (self.coworker, self.other_provider):
            self.assertEqual(self.client.get(path, {'provider_id': provider.pk}).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.get(path, {'provider_id': 'all'}).status_code, status.HTTP_403_FORBIDDEN)
        for shift in (self.coworker_shift, self.other_shift):
            for method in ('get', 'put', 'patch', 'delete'):
                with self.subTest(shift=shift.pk, method=method):
                    response = getattr(self.client, method)(f'{path}{shift.pk}/')
                    self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        shift_data = {'date': '2030-02-20', 'is_off': True}
        for key, value in (('provider', self.coworker.pk), ('provider_id', self.other_provider.pk),
                           ('shop_id', self.shop.pk)):
            with self.subTest(key=key):
                for method, url, data in (
                    ('post', path, {**shift_data, key: value}),
                    ('patch', own, {'is_off': True, key: value}),
                    ('post', f'{path}batch/', {'shifts': [shift_data], key: value}),
                    ('post', f'{path}batch/', {'shifts': [shift_data, {**shift_data, key: value}]}),
                ):
                    response = getattr(self.client, method)(url, data, format='json')
                    self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.data)
        self.own_shift.refresh_from_db()
        self.assertFalse(self.own_shift.is_off)
        self.assertEqual(self.provider.shifts.count(), 1)

    def test_invalid_staff_provider_binding_denies_all_shift_actions(self):
        path = '/api/admin/shifts/'
        detail = f'{path}{self.own_shift.pk}/'
        for provider_id in (None, self.other_provider.pk):
            UserProfile.objects.filter(user=self.staff).update(provider_id=provider_id)
            self.authenticate_staff()
            for method, url in (('get', path), ('get', detail), ('post', path), ('put', detail),
                                ('patch', detail), ('delete', detail), ('post', f'{path}batch/')):
                with self.subTest(provider=provider_id, method=method, url=url):
                    self.assertEqual(getattr(self.client, method)(url).status_code, status.HTTP_403_FORBIDDEN)

    def test_manager_can_manage_and_transfer_a_coworker_shift(self):
        self.authenticate()
        path = '/api/admin/shifts/'
        response = self.client.post(path, {
            'provider': self.coworker.pk, 'date': '2030-02-20', 'is_off': True,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        detail = f"{path}{response.json()['id']}/"
        self.assertEqual(self.client.get(detail).status_code, status.HTTP_200_OK)
        moved = self.client.patch(detail, {'provider': self.provider.pk}, format='json')
        self.assertEqual(moved.status_code, status.HTTP_200_OK, moved.data)
        self.assertEqual(moved.json()['provider'], self.provider.pk)
        self.assertEqual(self.client.delete(detail).status_code, status.HTTP_204_NO_CONTENT)

    def test_manager_lists_and_stats_use_profile_shop(self):
        self.authenticate()
        self.assert_scoped_lists(
            [self.own_appointment.pk, self.coworker_appointment.pk],
            [self.own_shift.pk, self.coworker_shift.pk],
        )
        self.assert_stats(300, 2)
        response = self.client.get('/api/admin/services/', {'shop_id': self.other_shop.pk})
        self.assertCountEqual([item['id'] for item in response.json()], [self.service.pk, self.addon.pk])
        response = self.client.get('/api/admin/services/provider_options/', {'shop_id': self.other_shop.pk})
        self.assertCountEqual([item['id'] for item in response.json()], [self.provider.pk, self.coworker.pk])

    def test_staff_lists_and_stats_use_assigned_provider(self):
        self.authenticate_staff()
        self.assert_scoped_lists([self.own_appointment.pk], [self.own_shift.pk])
        self.assert_stats(100, 1)
        response = self.client.get('/api/admin/calendar/', {
            'start_date': '2030-02-15', 'end_date': '2030-02-15', 'provider_id': self.coworker.pk,
        })
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), [])

    def test_stats_provider_filter_cannot_widen_shop_or_staff_scope(self):
        params = {'start_date': '2030-02-15', 'end_date': '2030-02-15', 'shop_id': self.other_shop.pk}
        path = '/api/admin/stats/'
        for authenticate, own_total, coworker_total, shop_total in (
            (self.authenticate, 100, 200, 300),
            (self.authenticate_staff, 100, 0, 100),
        ):
            authenticate()
            for provider, expected in (('all', shop_total), (self.provider.pk, own_total),
                                       (self.coworker.pk, coworker_total), (self.other_provider.pk, 0)):
                with self.subTest(provider=provider, expected=expected):
                    response = self.client.get(path, {**params, 'provider_id': provider})
                    self.assertEqual(response.status_code, status.HTTP_200_OK)
                    self.assertEqual(response.json()['period']['revenue'], {
                        'total': expected,
                        'by_payment_method': {'CASH': 0, 'TRANSFER': 0, 'UNCLASSIFIED': expected},
                        'by_service_category': {'NAIL': expected, 'EAR': 0},
                    })

    def assert_scoped_lists(self, appointment_ids, shift_ids):
        lists = (
            ('/api/appointments/', appointment_ids),
            ('/api/admin/appointments-records/', appointment_ids),
            ('/api/admin/shifts/', shift_ids),
            ('/api/admin/calendar/', appointment_ids),
            ('/api/admin/design-prices/', [self.own_price.pk]),
        )
        for path, expected in lists:
            with self.subTest(path=path):
                response = self.client.get(path, {
                    'shop_id': self.other_shop.pk, 'start_date': '2030-02-15', 'end_date': '2030-02-15',
                })
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertCountEqual([item['id'] for item in response.json()], expected)

    def assert_stats(self, revenue, count):
        with patch('booking.managers.timezone.now', return_value=parse_datetime(self.start)):
            response = self.client.get('/api/admin/stats/', {'shop_id': self.other_shop.pk})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()['revenue']['today'], revenue)
        self.assertEqual(response.json()['today_counts']['total'], count)

    def test_manager_cannot_access_other_shop_details(self):
        self.authenticate()
        paths = (
            f'/api/appointments/{self.other_appointment.pk}/',
            f'/api/admin/appointments-records/{self.other_appointment.pk}/',
            f'/api/admin/shifts/{self.other_shift.pk}/',
            f'/api/admin/services/{self.other_service.pk}/',
            f'/api/admin/design-prices/{self.other_price.pk}/',
        )
        for path in paths:
            with self.subTest(path=path):
                response = self.client.get(path, {'shop_id': self.other_shop.pk})
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        response = self.client.patch(f'/api/providers/{self.other_provider.pk}/', {
            'shop_id': self.other_shop.pk, 'name': 'Denied',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_staff_cannot_access_coworker_details(self):
        self.authenticate_staff()
        paths = (
            f'/api/appointments/{self.coworker_appointment.pk}/',
            f'/api/admin/appointments-records/{self.coworker_appointment.pk}/',
            f'/api/admin/shifts/{self.coworker_shift.pk}/',
        )
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, status.HTTP_404_NOT_FOUND)

    def test_staff_can_update_five_fields_on_own_appointment(self):
        self.authenticate_staff()
        path = f'/api/admin/appointments-records/{self.own_appointment.pk}/'
        record = ServiceRecord.objects.create(
            shop=self.shop, appointment=self.own_appointment, materials_note='Before',
        )
        for method, note in (('put', 'After PUT'), ('patch', 'After PATCH')):
            with self.subTest(method=method):
                response = getattr(self.client, method)(path, {
                    'record': {'materials_note': note},
                }, format='json')
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.json()['record']['materials_note'], note)
        updated = self.client.patch(path, {
            'status': 'PENDING', 'start_time': '2030-02-15T12:00:00+08:00',
            'final_price': 0, 'payment_method': 'CASH', 'record': {'materials_note': 'Allowed'},
        }, format='json')
        self.assertEqual(updated.status_code, status.HTTP_200_OK, updated.data)
        record.refresh_from_db()
        self.own_appointment.refresh_from_db()
        self.assertEqual(record.materials_note, 'Allowed')
        self.assertEqual(self.own_appointment.status, 'PENDING')
        self.assertEqual(self.own_appointment.start_time, parse_datetime('2030-02-15T12:00:00+08:00'))
        self.assertEqual(self.own_appointment.end_time, parse_datetime('2030-02-15T13:30:00+08:00'))
        self.assertEqual(self.own_appointment.final_price, 0)
        self.assertEqual(self.own_appointment.payment_method, 'CASH')

    def test_appointment_updates_reject_retired_status_without_writing(self):
        appointment = self.own_appointment
        path = f'/api/admin/appointments-records/{appointment.pk}/'
        for authenticate in (self.authenticate, self.authenticate_staff):
            authenticate()
            for method in ('put', 'patch'):
                with self.subTest(actor=authenticate.__name__, method=method):
                    response = getattr(self.client, method)(path, {
                        'status': 'COMPLETED', 'start_time': self.start, 'final_price': 0,
                        'record': {'materials_note': 'Reject this change'},
                    }, format='json')
                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
                    self.assertIn('status', response.json())
                    appointment.refresh_from_db()
                    self.assertEqual(appointment.status, 'CONFIRMED')
                    self.assertEqual(appointment.final_price, 100)
                    self.assertFalse(ServiceRecord.objects.filter(appointment=appointment).exists())

    def test_staff_write_rejects_mixed_fields_and_appointments_outside_scope(self):
        self.authenticate_staff()
        path = f'/api/admin/appointments-records/{self.own_appointment.pk}/'
        allowed = {'status': 'CANCELLED', 'final_price': 1, 'payment_method': 'TRANSFER',
                   'record': {'materials_note': 'Denied'}}
        for field, value in {'provider_id': self.coworker.pk, 'memo': 'Denied',
                             'shop_id': self.other_shop.pk, 'service_ids': [self.service.pk]}.items():
            for method in ('put', 'patch'):
                with self.subTest(field=field, method=method):
                    response = getattr(self.client, method)(path, {**allowed, field: value}, format='json')
                    self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        for appointment in (self.coworker_appointment, self.other_appointment):
            with self.subTest(appointment=appointment.pk):
                outside_path = f'/api/admin/appointments-records/{appointment.pk}/'
                self.assertEqual(self.client.get(outside_path).status_code, status.HTTP_404_NOT_FOUND)
                self.assertEqual(self.client.patch(outside_path, allowed, format='json').status_code,
                                 status.HTTP_404_NOT_FOUND)
                appointment.refresh_from_db()
                self.assertEqual(appointment.status, 'CONFIRMED')

        self.own_appointment.refresh_from_db()
        self.assertEqual(self.own_appointment.status, 'CONFIRMED')
        self.assertEqual(self.own_appointment.provider_id, self.provider.pk)
        self.assertEqual(self.own_appointment.final_price, 100)
        self.assertIsNone(self.own_appointment.payment_method)
        self.assertFalse(ServiceRecord.objects.exists())

    def test_staff_reads_design_prices_and_updates_own_existing_quote(self):
        self.authenticate_staff()
        response = self.client.get(f'/api/admin/design-prices/{self.own_price.pk}/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()['id'], self.own_price.pk)
        quote = AppointmentDesignQuote.objects.create(
            appointment=self.own_appointment, shop=self.shop, subtotal=100, total_amount=100,
        )
        path = f'/api/admin/appointments/{self.own_appointment.pk}/quote/'
        response = self.client.get(path)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()['id'], quote.pk)
        for method in ('put', 'post'):
            with self.subTest(method=method):
                response = getattr(self.client, method)(path, {'total_amount': 90, 'items': []}, format='json')
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.json()['total_amount'], 90)

    def test_quotes_cannot_be_read_or_changed_outside_scope(self):
        quotes = [
            AppointmentDesignQuote.objects.create(
                shop=appointment.shop, appointment=appointment, subtotal=500, total_amount=500,
            )
            for appointment in (self.coworker_appointment, self.other_appointment)
        ]
        for role, authenticate, excluded in (
            ('manager', self.authenticate, quotes[1:]),
            ('staff', self.authenticate_staff, quotes),
        ):
            authenticate()
            for quote in excluded:
                path = f'/api/admin/appointments/{quote.appointment_id}/quote/'
                with self.subTest(role=role, appointment=quote.appointment_id):
                    self.assertEqual(self.client.get(path).status_code, status.HTTP_404_NOT_FOUND)
                    response = self.client.put(path, {'total_amount': 1, 'items': []}, format='json')
                    self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
                    quote.refresh_from_db()
                    self.assertEqual(quote.total_amount, 500)

    def test_manager_provider_writes_ignore_submitted_shop_id(self):
        self.authenticate()
        response = self.client.post('/api/providers/', {
            'name': 'New stylist', 'shop_id': self.other_shop.pk,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        provider = Provider.objects.get(pk=response.json()['id'])
        self.assertEqual(provider.shop_id, self.shop.pk)

        response = self.client.patch(f'/api/providers/{provider.pk}/?shop_id={self.other_shop.pk}', {
            'name': 'Renamed stylist', 'shop_id': self.other_shop.pk,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        provider.refresh_from_db()
        self.assertEqual(provider.shop_id, self.shop.pk)
        self.assertEqual(provider.name, 'Renamed stylist')

    def test_manager_batch_creates_price_in_profile_shop(self):
        self.authenticate()
        response = self.client.post('/api/admin/design-prices/batch/', {
            'shop_id': self.other_shop.pk,
            'items': [{'name': 'New price', 'category': 'BASE', 'price': 150}],
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {'message': '批次更新成功'})
        self.assertEqual(DesignPriceItem.objects.get(name='New price').shop_id, self.shop.pk)

    def test_manager_cannot_write_foreign_related_ids(self):
        self.authenticate()
        paths_and_payloads = (
            ('post', '/api/admin/shifts/', {
                'provider': self.other_provider.pk, 'date': '2030-02-20', 'is_off': True,
            }),
            ('post', '/api/admin/shifts/batch/', {
                'provider_id': self.other_provider.pk, 'shifts': [{'date': '2030-02-20', 'is_off': True}],
            }),
            ('post', '/api/admin/services/', {
                'name': 'Denied', 'duration_minutes': 30, 'price': 100,
                'provider_ids': [self.other_provider.pk],
            }),
            ('patch', f'/api/admin/appointments-records/{self.own_appointment.pk}/', {
                'service_ids': [self.other_service.pk],
            }),
            ('put', f'/api/appointments/{self.own_appointment.pk}/', {
                **self.booking_payload(), 'provider_id': self.other_provider.pk,
            }),
            ('put', f'/api/appointments/{self.own_appointment.pk}/', {
                **self.booking_payload(), 'service_ids': [self.other_service.pk],
            }),
            ('post', '/api/admin/design-prices/batch/', {
                'shop_id': self.other_shop.pk, 'items': [{'id': self.other_price.pk, 'price': 1}],
                'deleted_ids': [self.own_price.pk],
            }),
        )
        for method, path, payload in paths_and_payloads:
            with self.subTest(method=method, path=path, payload=payload):
                response = getattr(self.client, method)(path, payload, format='json')
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(Customer.objects.filter(line_uid='U-new-customer').exists())
        self.assertTrue(DesignPriceItem.objects.filter(pk=self.own_price.pk).exists())
        self.other_price.refresh_from_db()
        self.assertEqual(self.other_price.price, 100)
