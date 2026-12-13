from datetime import date, time, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from accounts.models import UserProfile, UserRole
from booking.models import (
    Appointment, AppointmentDesignItem, AppointmentDesignQuote, Customer,
    DesignPriceCategory, Provider, ProviderShift, ServiceItem, ServiceRecord, Shop,
)


class BookingFixtures:
    start = '2030-02-15T11:30:00+08:00'
    end = '2030-02-15T13:00:00+08:00'
    password = 'test-password'

    @classmethod
    def setUpTestData(cls):
        cls.shop = Shop.objects.create(name='Test shop')
        cls.provider = Provider.objects.create(shop=cls.shop, name='Stylist')
        cls.user = User.objects.create_user('manager', password=cls.password)
        UserProfile.objects.create(
            user=cls.user, shop=cls.shop, provider=cls.provider, role=UserRole.MANAGER,
        )
        cls.service = ServiceItem.objects.create(
            shop=cls.shop, name='Manicure', duration_minutes=60, price=1000,
        )
        cls.addon = ServiceItem.objects.create(
            shop=cls.shop, name='Nail art', duration_minutes=30, price=200,
            is_addon=True, category='ADDON',
        )
        cls.service.providers.add(cls.provider)
        cls.addon.providers.add(cls.provider)
        ProviderShift.objects.create(
            provider=cls.provider, date=date(2030, 2, 15),
            start_time=time(10), end_time=time(13),
            break_times=[{'start': '11:00', 'end': '11:30'}],
        )

    def setUp(self):
        super().setUp()
        clock = patch('booking.availability.current_time', return_value=parse_datetime('2030-02-15T09:00:00+08:00'))
        self.availability_clock = clock.start()
        self.addCleanup(clock.stop)
        notification = patch('booking.views.notify_new_appointment_to_group', return_value=True)
        self.notify = notification.start()
        self.addCleanup(notification.stop)
        transport = patch('requests.sessions.Session.request', side_effect=AssertionError('Network disabled'))
        request = transport.start()
        self.addCleanup(transport.stop)
        self.addCleanup(request.assert_not_called)

    def authenticate(self):
        response = self.client.post('/api/auth/login/', {
            'username': self.user.username, 'password': self.password,
        })
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.json()['access']}")

    def booking_payload(self, line_uid='U-new-customer'):
        return {
            'provider_id': self.provider.pk,
            'service_ids': [self.service.pk],
            'addon_ids': [self.addon.pk],
            'line_uid': line_uid,
            'customer_name': 'Guest',
            'start_time': self.start,
            'memo': 'Test note',
        }

    def make_appointment(self, *, shop=None, provider=None):
        shop = shop or self.shop
        provider = provider or self.provider
        customer = Customer.objects.create(
            shop=shop, name='Booked guest', phone='0900000000', line_display_name='Guest LINE',
        )
        appointment = Appointment.objects.create(
            shop=shop, provider=provider, customer=customer,
            start_time=parse_datetime(self.start), end_time=parse_datetime(self.end),
            status='CONFIRMED', memo='Test note', final_price=1200,
        )
        if shop == self.shop:
            appointment.services.add(self.service)
            appointment.addons.add(self.addon)
        return appointment


class BookingContractTests(BookingFixtures, APITestCase):
    def test_jwt_login(self):
        response = self.client.post('/api/auth/login/', {
            'username': self.user.username, 'password': self.password,
        })

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(set(data), {'access', 'refresh', 'user'})
        self.assertEqual(data['user'], {
            'id': self.user.pk, 'username': self.user.username, 'role': 'MANAGER',
            'shop_id': self.shop.pk, 'shop_name': self.shop.name, 'provider_id': self.provider.pk,
        })
        self.assertEqual(AccessToken(data['access'])['shop_id'], self.shop.pk)
        self.assertEqual(RefreshToken(data['refresh'])['role'], 'MANAGER')

    def test_public_daily_availability(self):
        response = self.client.get(f'/api/providers/{self.provider.pk}/available_slots/', {
            'shop_id': self.shop.pk, 'date': '2030-02-15',
            'service_ids[]': [self.service.pk], 'addon_ids[]': [self.addon.pk],
        })

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), [{'start_time': self.start, 'end_time': self.end}])

    def test_public_monthly_availability(self):
        response = self.client.get(f'/api/providers/{self.provider.pk}/month_availability/', {
            'shop_id': self.shop.pk, 'year': 2030, 'month': 2,
            'service_ids[]': [self.service.pk], 'addon_ids[]': [self.addon.pk],
        })

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        expected = {f'2030-02-{day:02}': 'PAST' for day in range(1, 15)}
        expected['2030-02-15'] = 'AVAILABLE'
        expected.update({f'2030-02-{day:02}': 'OFF' for day in range(16, 29)})
        self.assertEqual(response.json(), {
            'month_status': expected, 'first_available_date': '2030-02-15',
        })

    def test_public_booking_creation(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post('/api/appointments/', {
                **self.booking_payload(), 'payment_method': 'CASH',
            }, format='json')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        appointment = Appointment.objects.get(pk=response.json()['id'])
        self.assertEqual(response.json(), {
            'id': appointment.pk, 'start_time': self.start, 'memo': 'Test note',
            'status': 'PENDING', 'final_price': 1200,
        })
        self.assertEqual(appointment.end_time, parse_datetime(self.end))
        self.assertIsNone(appointment.payment_method)
        self.assertEqual(appointment.customer.line_uid, 'U-new-customer')
        self.assertEqual(list(appointment.services.all()), [self.service])
        self.assertEqual(list(appointment.addons.all()), [self.addon])
        self.notify.assert_called_once_with(appointment)

    def test_public_booking_accepts_explicit_matching_shop(self):
        branch = Shop.objects.create(name='Another shop')
        provider = Provider.objects.create(shop=branch, name='Branch stylist')
        service = ServiceItem.objects.create(shop=branch, name='Branch manicure', duration_minutes=60, price=1000)
        service.providers.add(provider)
        ProviderShift.objects.create(provider=provider, date=date(2030, 2, 15), start_time=time(10), end_time=time(13))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f'/api/appointments/?shop_id={branch.pk}', {
                **self.booking_payload(), 'provider_id': provider.pk, 'service_ids': [service.pk],
                'addon_ids': [], 'shop_id': self.shop.pk,
            }, format='json')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        appointment = Appointment.objects.get(pk=response.json()['id'])
        self.assertEqual((appointment.shop_id, appointment.customer.shop_id), (branch.pk, branch.pk))
        self.assertEqual(set(response.json()), {'id', 'start_time', 'memo', 'status', 'final_price'})
        self.notify.assert_called_once_with(appointment)

    def test_public_booking_rejects_provider_outside_requested_shop_before_writing(self):
        other_shop = Shop.objects.create(name='Another shop')
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f'/api/appointments/?shop_id={other_shop.pk}', self.booking_payload(), format='json',
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('provider_id', response.json())
        self.assertFalse(Appointment.objects.exists())
        self.assertFalse(Customer.objects.exists())
        self.notify.assert_not_called()

    def test_public_booking_rejects_invalid_or_duplicate_expected_shop_ids(self):
        for query in ('shop_id=', 'shop_id=abc', 'shop_id=0', 'shop_id=-1', 'shop_id=1.0',
                      f'shop_id={2**63}', f'shop_id={self.shop.pk}&shop_id={self.shop.pk}'):
            with self.subTest(query=query):
                response = self.client.post(f'/api/appointments/?{query}', self.booking_payload(), format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('shop_id', response.json())

        self.assertFalse(Appointment.objects.exists())
        self.assertFalse(Customer.objects.exists())

    def test_admin_calendar(self):
        appointment = self.make_appointment()
        self.authenticate()
        response = self.client.get('/api/admin/calendar/', {
            'shop_id': self.shop.pk, 'provider_id': self.provider.pk,
            'start_date': '2030-02-15', 'end_date': '2030-02-15',
        })

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), [{
            'id': appointment.pk, 'customer': self.customer_summary(appointment),
            'services': [self.service_summary(self.service)], 'provider_name': self.provider.name,
            'start_time': self.start, 'end_time': self.end, 'status': 'CONFIRMED',
            'memo': 'Test note', 'addons': [self.service_summary(self.addon)],
            'final_price': 1200, 'payment_method': None,
        }])

    def test_calendar_and_stats_use_same_taipei_boundaries_for_past_month_and_cross_month_week(self):
        customer = Customer.objects.create(shop=self.shop, name='Dashboard guest')
        appointments = []
        for timestamp, amount in (
            ('2030-01-31T15:59:59.999999Z', 10),
            ('2030-01-31T16:00:00Z', 20),
            ('2030-02-01T16:00:00Z', 30),
            ('2030-02-28T15:59:59.999999Z', 40),
            ('2030-02-28T16:00:00Z', 50),
            ('2030-03-01T16:15:00Z', 60),
        ):
            start = parse_datetime(timestamp)
            appointments.append(Appointment.objects.create(
                shop=self.shop, provider=self.provider, customer=customer,
                start_time=start, end_time=start + timedelta(hours=1), final_price=amount, status='CONFIRMED',
            ))
        self.authenticate()

        now = parse_datetime('2030-03-01T16:30:00Z')
        with timezone.override('America/Los_Angeles'), patch('booking.managers.timezone.now', return_value=now):
            for start, end, expected, total in (
                ('2030-02-01', '2030-02-28', appointments[1:4], 90),
                ('2030-01-28', '2030-02-03', appointments[:3], 60),
            ):
                with self.subTest(start=start, end=end):
                    params = {'start_date': start, 'end_date': end}
                    calendar = self.client.get('/api/admin/calendar/', params)
                    stats = self.client.get('/api/admin/stats/', params)
                    self.assertEqual(calendar.status_code, status.HTTP_200_OK)
                    self.assertEqual(stats.status_code, status.HTTP_200_OK)
                    self.assertEqual([item['id'] for item in calendar.json()], [item.pk for item in expected])
                    data = stats.json()
                    self.assertEqual(data['period']['start_date'], start)
                    self.assertEqual(data['period']['end_date'], end)
                    self.assertEqual(data['period']['revenue']['total'], total)
                    self.assertEqual(data['revenue']['month'], 110)
                    self.assertEqual(data['revenue']['today'], 60)

    def test_stats_without_dates_retains_legacy_metrics_and_defaults_to_taipei_month(self):
        self.make_appointment()
        self.authenticate()
        now = parse_datetime('2030-02-14T16:15:00Z')
        with timezone.override('America/Los_Angeles'), patch('booking.managers.timezone.now', return_value=now):
            response = self.client.get('/api/admin/stats/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {
            'revenue': {'today': 1200, 'week': 1200, 'month': 1200},
            'today_counts': {'total': 1, 'confirmed': 1, 'pending': 0},
            'period': {
                'start_date': '2030-02-01', 'end_date': '2030-02-28',
                'revenue': {'total': 1200, 'by_payment_method': {'CASH': 0, 'TRANSFER': 0, 'UNCLASSIFIED': 1200},
                            'by_service_category': {'NAIL': 1200, 'EAR': 0}},
                'counts': {'total': 1, 'confirmed': 1, 'pending': 0},
            },
        })

    def test_stats_splits_each_appointment_and_reconciles_both_breakdowns(self):
        ear = ServiceItem.objects.create(shop=self.shop, name='采耳', category='EAR', price=500, duration_minutes=30)
        free_ear = ServiceItem.objects.create(
            shop=self.shop, name='采耳體驗', category='EAR', price=0, duration_minutes=30,
        )
        free_nail = ServiceItem.objects.create(
            shop=self.shop, name='免費卸甲', category='PURE_REMOVAL', price=0, duration_minutes=15,
        )
        free_addon = ServiceItem.objects.create(
            shop=self.shop, name='免費加購', category='ADDON', is_addon=True, price=0, duration_minutes=15,
        )
        self.authenticate()
        params = {'start_date': '2030-02-15', 'end_date': '2030-02-15'}
        customer = Customer.objects.create(shop=self.shop, name='Dashboard guest')
        expected = {'total': 0, 'by_payment_method': {'CASH': 0, 'TRANSFER': 0, 'UNCLASSIFIED': 0},
                    'by_service_category': {'NAIL': 0, 'EAR': 0}}
        for name, main, addons, amount, state, method, ear_amount in (
            ('純美甲', [self.service], [self.addon], 121, 'CONFIRMED', 'CASH', 0),
            ('純采耳', [ear], [], 499, 'CONFIRMED', 'TRANSFER', 499),
            ('混合折扣', [self.service, ear], [self.addon], 1001, 'CONFIRMED', None, 294),
            ('零定價混合', [free_nail, free_ear], [free_addon], 5, 'CONFIRMED', 'CASH', 2),
            ('無服務歷史單', [], [], 63, 'CONFIRMED', None, 0),
            ('負額半元進位', [free_nail, free_ear], [], -1, 'CONFIRMED', 'TRANSFER', -1),
            ('未定價', [ear], [], None, 'CONFIRMED', 'TRANSFER', 0),
            ('待確認', [self.service, ear], [], 888, 'PENDING', 'TRANSFER', 0),
            ('已取消', [ear], [], 999, 'CANCELLED', 'CASH', 0),
        ):
            with self.subTest(name=name):
                appointment = Appointment.objects.create(
                    shop=self.shop, provider=self.provider, customer=customer, status=state,
                    start_time=parse_datetime(self.start), end_time=parse_datetime(self.end),
                    final_price=amount, payment_method=method,
                )
                appointment.services.set(main)
                appointment.addons.set(addons)
                recognized = (amount or 0) if state == 'CONFIRMED' else 0
                expected['total'] += recognized
                expected['by_payment_method'][method or 'UNCLASSIFIED'] += recognized
                expected['by_service_category']['EAR'] += ear_amount
                expected['by_service_category']['NAIL'] += recognized - ear_amount

                with patch('booking.managers.timezone.now', return_value=parse_datetime(self.start)):
                    response = self.client.get('/api/admin/stats/', params)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.json()['period']['revenue'], expected)
                self.assertEqual(response.json()['revenue'], dict.fromkeys(('today', 'week', 'month'), expected['total']))

        period = response.json()['period']
        self.assertEqual(period['counts'], {'total': 9, 'confirmed': 7, 'pending': 1})
        self.assertEqual(response.json()['today_counts'], period['counts'])
        for field in ('by_payment_method', 'by_service_category'):
            self.assertEqual(sum(period['revenue'][field].values()), period['revenue']['total'])

    def test_admin_service_record_detail(self):
        appointment = self.make_appointment()
        record = ServiceRecord.objects.create(shop=self.shop, appointment=appointment, materials_note='Color A')
        self.authenticate()
        response = self.client.get(f'/api/admin/appointments-records/{appointment.pk}/', {
            'shop_id': self.shop.pk,
        })

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {
            'id': appointment.pk, 'shop_id': self.shop.pk, 'provider_id': self.provider.pk,
            'customer': self.customer_summary(appointment),
            'customer_name': 'Booked guest', 'line_display_name': 'Guest LINE',
            'provider_name': self.provider.name,
            'services': [self.full_service(self.service)], 'addons': [self.full_service(self.addon)],
            'start_time': self.start, 'status': 'CONFIRMED', 'memo': 'Test note', 'final_price': 1200,
            'payment_method': None,
            'record': {'id': record.pk, 'materials_note': 'Color A', 'image_url': None},
        })

    def test_payment_method_can_be_set_and_cleared_on_existing_appointment(self):
        appointment = self.make_appointment()
        self.authenticate()
        detail_path = f'/api/appointments/{appointment.pk}/'
        edit_path = f'/api/admin/appointments-records/{appointment.pk}/'
        for value in ('CASH', 'TRANSFER', None):
            with self.subTest(value=value):
                response = self.client.patch(edit_path, {'payment_method': value}, format='json')
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
                self.assertEqual(response.json()['payment_method'], value)
                self.assertEqual(self.client.get(edit_path).json()['payment_method'], value)
                self.assertEqual(self.client.get(detail_path).json(), {
                    'id': appointment.pk, 'start_time': self.start, 'memo': 'Test note',
                    'status': 'CONFIRMED', 'final_price': 1200, 'payment_method': value,
                })
                calendar = self.client.get('/api/admin/calendar/', {
                    'start_date': '2030-02-15', 'end_date': '2030-02-15',
                })
                self.assertEqual(calendar.json()[0]['payment_method'], value)
                appointment.refresh_from_db()
                self.assertEqual(appointment.payment_method, value)

        for value in ('', 'CARD'):
            with self.subTest(value=value):
                response = self.client.patch(edit_path, {'payment_method': value}, format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('payment_method', response.json())

    def test_admin_quote_detail(self):
        appointment = self.make_appointment()
        quote = AppointmentDesignQuote.objects.create(
            shop=self.shop, appointment=appointment, deposit=100, discount=50,
            subtotal=1200, total_amount=1050, formatted_receipt='Receipt',
        )
        item = AppointmentDesignItem.objects.create(
            quote=quote, category=DesignPriceCategory.BASE, item_name='Manicure',
            unit_price=Decimal('1200.00'),
        )
        self.authenticate()
        response = self.client.get(f'/api/admin/appointments/{appointment.pk}/quote/')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {
            'id': quote.pk, 'appointment': appointment.pk, 'deposit': 100,
            'discount': 50, 'subtotal': 1200, 'total_amount': 1050, 'formatted_receipt': 'Receipt',
            'items': [{
                'id': item.pk, 'category': 'BASE', 'item_name': 'Manicure',
                'unit_price': 1200, 'quantity': 1, 'is_custom': False,
            }],
        })

    @staticmethod
    def customer_summary(appointment):
        customer = appointment.customer
        return {'id': customer.pk, 'name': 'Booked guest', 'line_display_name': 'Guest LINE', 'phone': '0900000000'}

    @staticmethod
    def service_summary(service):
        return {
            'id': service.pk, 'name': service.name, 'price': int(service.price),
            'duration_minutes': service.duration_minutes,
        }

    def full_service(self, service):
        return {
            **self.service_summary(service), 'description': '', 'price_type': 'FIXED',
            'is_addon': service.is_addon, 'category': service.category,
        }
