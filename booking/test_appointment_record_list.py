from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import User
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.test import APIClient, APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from accounts.models import UserProfile, UserRole
from booking.models import Appointment, Customer, Provider, ServiceRecord, Shop
from booking.test_contracts import BookingFixtures


class AppointmentRecordListTests(BookingFixtures, APITestCase):
    path = '/api/admin/appointments-records/paginated/'
    legacy_path = '/api/admin/appointments-records/'

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        UserProfile.objects.filter(user=cls.user).update(provider=None)
        cls.staff = User.objects.create_user('stylist', password=cls.password)
        UserProfile.objects.create(user=cls.staff, role=UserRole.STAFF, shop=cls.shop, provider=cls.provider)
        cls.coworker = Provider.objects.create(shop=cls.shop, name='Coworker')
        cls.other_shop = Shop.objects.create(name='Other shop')
        cls.other_provider = Provider.objects.create(shop=cls.other_shop, name='Other stylist')
        cls.other_appointment = cls.make_record_appointment(provider=cls.other_provider)

    @classmethod
    def make_record_appointment(cls, *, provider=None, start=None, status='CONFIRMED'):
        provider = provider or cls.provider
        start_time = parse_datetime(start or cls.start)
        customer = Customer.objects.create(shop=provider.shop, name='Guest')
        return Appointment.objects.create(
            shop=provider.shop, provider=provider, customer=customer,
            start_time=start_time, end_time=start_time + timedelta(hours=1), status=status,
        )

    def get_page(self, **params):
        response = self.client.get(self.path, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.json()

    def assert_appointments(self, page, appointments):
        self.assertEqual(page['count'], len(appointments))
        self.assertEqual([row['id'] for row in page['results']], [app.pk for app in appointments])

    def test_manager_lists_only_same_shop_and_can_filter_by_provider(self):
        own = self.make_record_appointment()
        coworker = self.make_record_appointment(provider=self.coworker)
        Appointment.objects.create(
            shop=self.shop, provider=self.other_provider, customer=own.customer,
            start_time=own.start_time, end_time=own.end_time,
        )
        self.authenticate()

        for provider, expected in (
            (None, [coworker, own]), ('all', [coworker, own]), (self.provider.pk, [own]),
            (self.coworker.pk, [coworker]), (self.other_provider.pk, []), (999999, []),
            ('999999999999999999999999', []),
        ):
            with self.subTest(provider=provider):
                params = {} if provider is None else {'provider_id': provider}
                self.assert_appointments(self.get_page(shop_id=self.other_shop.pk, **params), expected)

    def test_staff_cannot_widen_provider_or_shop_scope(self):
        own = self.make_record_appointment()
        self.make_record_appointment(provider=self.coworker)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(self.staff)}')

        for provider, expected in (
            (None, [own]), ('all', [own]), (self.provider.pk, [own]),
            (self.coworker.pk, []), (self.other_provider.pk, []), (999999, []),
        ):
            with self.subTest(provider=provider):
                params = {} if provider is None else {'provider_id': provider}
                self.assert_appointments(self.get_page(shop_id=self.other_shop.pk, **params), expected)

    def test_new_list_requires_valid_jwt(self):
        expired = AccessToken.for_user(self.user)
        expired.set_exp(lifetime=timedelta(minutes=-5))
        for headers in ({}, {'HTTP_AUTHORIZATION': 'Bearer invalid-token'},
                        {'HTTP_AUTHORIZATION': f'Bearer {expired}'}):
            with self.subTest(headers=bool(headers)):
                response = APIClient().get(self.path, **headers)
                self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_new_list_rejects_accounts_without_back_office_permission(self):
        no_profile = User.objects.create_user('no-profile')
        self.client.force_authenticate(user=no_profile)
        self.assertEqual(self.client.get(self.path).status_code, status.HTTP_403_FORBIDDEN)

        for provider in (None, self.other_provider):
            with self.subTest(provider=provider):
                UserProfile.objects.filter(user=self.staff).update(provider=provider)
                self.client.force_authenticate(user=User.objects.get(pk=self.staff.pk))
                self.assertEqual(self.client.get(self.path).status_code, status.HTTP_403_FORBIDDEN)

    def test_filter_intersection_is_applied_before_count_and_slice(self):
        match = self.make_record_appointment(status='PENDING')
        self.make_record_appointment(provider=self.coworker, status='PENDING')
        self.make_record_appointment(status='CONFIRMED')
        self.make_record_appointment(start='2030-02-16T00:00:00+08:00', status='PENDING')
        self.authenticate()

        page = self.get_page(
            provider_id=self.provider.pk, status='PENDING',
            start_date='2030-02-15', end_date='2030-02-15', page_size=1,
        )
        self.assert_appointments(page, [match])
        self.assertEqual(page['total_pages'], 1)

    def test_each_active_status_can_be_selected(self):
        self.authenticate()
        appointments = {
            value: self.make_record_appointment(status=value)
            for value in ('PENDING', 'CONFIRMED', 'CANCELLED')
        }
        self.assert_appointments(self.get_page(), list(reversed(appointments.values())))
        for value, appointment in appointments.items():
            with self.subTest(status=value):
                self.assert_appointments(self.get_page(status=value), [appointment])

    def test_taipei_midnight_bounds_for_single_and_paired_dates(self):
        before = self.make_record_appointment(start='2030-02-14T15:59:59.999999Z')
        first = self.make_record_appointment(start='2030-02-14T16:00:00Z')
        last = self.make_record_appointment(start='2030-02-15T15:59:59.999999Z')
        after = self.make_record_appointment(start='2030-02-15T16:00:00Z')
        self.authenticate()

        self.assert_appointments(self.get_page(start_date='2030-02-15'), [after, last, first])
        self.assert_appointments(self.get_page(end_date='2030-02-15'), [last, first, before])
        self.assert_appointments(self.get_page(start_date='2030-02-15', end_date='2030-02-15'), [last, first])
        self.assert_appointments(self.get_page(start_date='2029-01-01', end_date='2030-02-15'), [last, first, before])

    def test_invalid_and_repeated_query_parameters_return_field_errors(self):
        self.authenticate()
        for field, valid_value, invalid_values in (
            ('provider_id', 'all', ('', '0', '-1', '1.0', '+1', ' 1', '１', 'ALL')),
            ('status', 'PENDING', ('', 'COMPLETED', 'all', 'confirmed', 'PENDING,CONFIRMED')),
            ('start_date', '2030-02-15', ('', '2030-2-15', '2030-02-30', '0001-01-01', '2030-02-15T00:00:00Z')),
            ('end_date', '2030-02-16', ('', '2030-02-15 ', '2030/02/15', '9999-12-31')),
            ('page', '1', ('', '0', '-1', '1.0', '+1', ' 1', '１', 'last')),
            ('page_size', '20', ('', '0', '-1', '1.0', '+1', ' 1', '１', '101', '999999999999999999999999')),
        ):
            for value in invalid_values:
                with self.subTest(field=field, value=value):
                    response = self.client.get(self.path, {field: value})
                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
                    self.assertEqual(list(response.json()), [field])
                    self.assertIsInstance(response.json()[field], list)
            with self.subTest(repeated_field=field):
                response = self.client.get(self.path, {field: [valid_value, valid_value]})
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
                self.assertEqual(response.json(), {field: ['參數不可重複。']})

        response = self.client.get(self.path, {'start_date': '2030-02-16', 'end_date': '2030-02-15'})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertEqual(list(response.json()), ['end_date'])

    def test_pagination_defaults_links_and_stable_id_order(self):
        first_by_id = self.make_record_appointment(start='2030-02-15T23:00:00+08:00')
        newer = [self.make_record_appointment() for _ in range(20)]
        self.authenticate()
        params = {'provider_id': self.provider.pk, 'status': 'CONFIRMED', 'start_date': '2030-02-15'}

        first_page = self.get_page(**params)
        self.assertEqual(set(first_page), {'count', 'page', 'page_size', 'total_pages', 'next', 'previous', 'results'})
        self.assertEqual((first_page['count'], first_page['page'], first_page['page_size'], first_page['total_pages']),
                         (21, 1, 20, 2))
        self.assertIsNone(first_page['previous'])
        self.assertEqual([row['id'] for row in first_page['results']], [app.pk for app in reversed(newer)])

        second_page = self.get_page(page=2, page_size=20, **params)
        self.assertEqual((second_page['count'], second_page['page'], second_page['total_pages']), (21, 2, 2))
        self.assertEqual([row['id'] for row in second_page['results']], [first_by_id.pk])
        self.assertIsNone(second_page['next'])
        expected_query = {field: [str(value)] for field, value in params.items()}
        next_url = urlsplit(first_page['next'])
        previous_url = urlsplit(second_page['previous'])
        self.assertEqual((next_url.path, previous_url.path), (self.path, self.path))
        self.assertEqual(parse_qs(next_url.query), {**expected_query, 'page': ['2']})
        self.assertEqual(parse_qs(previous_url.query), {**expected_query, 'page_size': ['20']})
        self.assertEqual(self.get_page(page='001', page_size='00100')['page_size'], 100)

        middle = self.get_page(page=3, page_size=1, **params)
        self.assertEqual(parse_qs(urlsplit(middle['next']).query), {**expected_query, 'page': ['4'], 'page_size': ['1']})
        self.assertEqual(parse_qs(urlsplit(middle['previous']).query),
                         {**expected_query, 'page': ['2'], 'page_size': ['1']})

    def test_empty_and_out_of_range_results_return_scoped_page_count(self):
        self.authenticate()
        self.assertEqual(self.get_page(), {
            'count': 0, 'page': 1, 'page_size': 20, 'total_pages': 1,
            'next': None, 'previous': None, 'results': [],
        })
        self.make_record_appointment()
        self.make_record_appointment()
        self.make_record_appointment(status='CANCELLED')
        for requested, filters, count, total_pages in (
            (3, {'status': 'CONFIRMED'}, 2, 2),
            ('999999999999999999999999', {'status': 'CONFIRMED'}, 2, 2),
            (2, {'provider_id': self.other_provider.pk}, 0, 1),
        ):
            with self.subTest(requested=requested, filters=filters):
                response = self.client.get(self.path, {'page': requested, 'page_size': 1, **filters})
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, response.data)
                self.assertEqual(response.json(), {
                    'code': 'page_out_of_range', 'detail': '指定頁碼超出範圍。',
                    'count': count, 'total_pages': total_pages,
                })

    def test_query_count_and_result_shape_with_related_records(self):
        appointments = [self.make_record_appointment() for _ in range(5)]
        for appointment in appointments[:-1]:
            appointment.services.add(self.service)
            appointment.addons.add(self.addon)
            ServiceRecord.objects.create(shop=self.shop, appointment=appointment, materials_note='P-24')
        manager = User.objects.select_related('profile').get(pk=self.user.pk)
        self.client.force_authenticate(user=manager)
        legacy = self.client.get(self.legacy_path, {'status': 'CANCELLED', 'page': 2, 'page_size': 1})
        self.assertEqual(legacy.status_code, status.HTTP_200_OK)
        self.assertIsInstance(legacy.json(), list)
        self.assertEqual([row['id'] for row in legacy.json()], [app.pk for app in reversed(appointments)])

        for page_size in (1, 4, 100):
            with self.subTest(page_size=page_size):
                with self.assertNumQueries(4):
                    page = self.get_page(page_size=page_size)
                self.assertEqual(page['count'], len(appointments))
                self.assertEqual(page['results'], legacy.json()[:page_size])
