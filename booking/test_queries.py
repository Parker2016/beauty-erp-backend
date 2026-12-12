from datetime import date, time

from django.contrib import admin
from django.contrib.auth.models import User
from django.test import RequestFactory
from django.utils.dateparse import parse_datetime
from rest_framework.test import APITestCase

from booking.models import Appointment, ProviderShift
from booking.test_contracts import BookingFixtures


class BookingQueryTests(BookingFixtures, APITestCase):
    def test_admin_display_uses_three_queries_for_multiple_appointments(self):
        first = self.make_appointment()
        second = Appointment.objects.create(
            shop=first.shop, provider=first.provider, customer=first.customer,
            start_time=first.start_time, end_time=first.end_time,
        )
        second.services.add(self.service)
        second.addons.add(self.addon)
        model_admin = admin.site._registry[Appointment]
        request = RequestFactory().get('/admin/booking/appointment/')
        request.user = self.user

        with self.assertNumQueries(3):
            appointments = list(model_admin.get_queryset(request))
            self.assertEqual(len(appointments), 2)
            for appointment in appointments:
                self.assertEqual(appointment.customer.name, first.customer.name)
                self.assertEqual(appointment.shop.name, self.shop.name)
                self.assertEqual(model_admin.get_services(appointment), self.service.name)
                self.assertEqual(model_admin.get_addons(appointment), self.addon.name)

    def test_month_sweep_keeps_multiday_appointments_through_days_off(self):
        appointment = self.make_appointment()
        # Ends at the next working window's opening after an unscheduled day.
        appointment.end_time = parse_datetime('2030-02-18T10:00:00+08:00')
        appointment.save(update_fields=['end_time'])
        ProviderShift.objects.bulk_create([
            ProviderShift(provider=self.provider, date=date(2030, 2, day), start_time=time(10), end_time=time(13))
            for day in (16, 18)
        ])

        with self.assertNumQueries(2):
            data = self.provider.get_month_availability(2030, 2, [self.service], [self.addon])

        self.assertEqual(data['month_status']['2030-02-15'], 'FULL')
        self.assertEqual(data['month_status']['2030-02-16'], 'FULL')
        self.assertEqual(data['month_status']['2030-02-17'], 'OFF')
        self.assertEqual(data['month_status']['2030-02-18'], 'AVAILABLE')
        self.assertEqual(data['first_available_date'], '2030-02-18')

    def test_dashboard_accepts_frontend_week_month_and_ninety_day_range(self):
        self.authenticate()
        for start_date, end_date in (
            ('2030-01-28', '2030-02-03'),  # Monday to Sunday across months
            ('2030-01-01', '2030-01-31'),  # Full 31-day month
            ('2030-01-01', '2030-03-31'),  # Inclusive maximum
        ):
            with self.subTest(start_date=start_date, end_date=end_date):
                response = self.client.get('/api/admin/calendar/', {
                    'start_date': start_date, 'end_date': end_date,
                })
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), [])
                stats = self.client.get('/api/admin/stats/', {'start_date': start_date, 'end_date': end_date})
                self.assertEqual(stats.status_code, 200)
                self.assertEqual(stats.json()['period'], {
                    'start_date': start_date, 'end_date': end_date,
                    'revenue': {'total': 0, 'by_payment_method': {'CASH': 0, 'TRANSFER': 0, 'UNCLASSIFIED': 0},
                                'by_service_category': {'NAIL': 0, 'EAR': 0}},
                    'counts': {'total': 0, 'confirmed': 0, 'pending': 0},
                })

    def test_dashboard_rejects_overlong_reversed_incomplete_and_invalid_ranges(self):
        self.authenticate()
        for params, message in (
            ({'start_date': '2030-01-01', 'end_date': '2030-04-01'}, '行事曆單次查詢最多 90 天。'),
            ({'start_date': '2030-02-01', 'end_date': '2030-01-30'}, '結束日期不可早於開始日期。'),
            ({'start_date': '2030-02-30', 'end_date': '2030-03-01'}, '日期格式錯誤，請使用 YYYY-MM-DD。'),
            ({'start_date': '2030-2-01', 'end_date': '2030-03-01'}, '日期格式錯誤，請使用 YYYY-MM-DD。'),
            ({'start_date': '2030-02-01'}, '請提供 start_date 與 end_date'),
            ({'end_date': '2030-02-28'}, '請提供 start_date 與 end_date'),
            ({'start_date': '', 'end_date': ''}, '請提供 start_date 與 end_date'),
            ({'start_date': '2030-02-01', 'end_date': '2030-02-28', 'provider_id': '0'},
             'provider_id 請使用正整數或 all。'),
        ):
            for path in ('/api/admin/calendar/', '/api/admin/stats/'):
                with self.subTest(path=path, params=params):
                    response = self.client.get(path, params)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json(), {'error': message})

    def test_period_stats_uses_fixed_query_count_for_one_or_many_appointments(self):
        manager = User.objects.select_related('profile').get(pk=self.user.pk)
        self.client.force_authenticate(user=manager)
        params = {'start_date': '2030-02-15', 'end_date': '2030-02-15'}
        first = self.make_appointment()
        for added, expected_total in ((0, 1200), (10, 13200)):
            for _ in range(added):
                appointment = Appointment.objects.create(
                    shop=self.shop, provider=self.provider, customer=first.customer,
                    start_time=first.start_time, end_time=first.end_time, final_price=first.final_price,
                    status='CONFIRMED',
                )
                appointment.services.add(self.service)
                appointment.addons.add(self.addon)
            with self.assertNumQueries(4):
                response = self.client.get('/api/admin/stats/', params)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['period']['revenue']['total'], expected_total)
