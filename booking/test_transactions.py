from concurrent.futures import ThreadPoolExecutor
from datetime import date, time
from queue import Queue
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.test import APITestCase

from booking import services
from booking.models import Appointment, Customer, Provider, ProviderShift, ServiceItem, ServiceRecord, Shop
from booking.test_contracts import BookingFixtures


class BookingTransactionTests(BookingFixtures, APITestCase):
    def make_blocking_appointment(self, start: str, end: str, *, provider=None) -> Appointment:
        provider = provider or self.provider
        customer = Customer.objects.create(shop=self.shop, name='Second guest')
        return Appointment.objects.create(
            shop=self.shop, customer=customer, provider=provider, status='CONFIRMED',
            start_time=parse_datetime(start), end_time=parse_datetime(end),
        )

    def test_appointment_can_move_to_a_slot_overlapping_itself(self):
        appointment = self.make_appointment()
        self.authenticate()
        new_start = '2030-02-15T11:45:00+08:00'

        response = self.client.patch(f'/api/appointments/{appointment.pk}/', {
            'start_time': new_start,
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()['start_time'], new_start)
        appointment.refresh_from_db()
        self.assertEqual(appointment.end_time, parse_datetime('2030-02-15T13:15:00+08:00'))
        self.assertEqual(appointment.customer.name, 'Booked guest')

    def test_moving_legacy_appointment_without_services_keeps_its_stored_duration(self):
        appointment = self.make_blocking_appointment(self.start, self.end)
        self.authenticate()

        response = self.client.patch(f'/api/admin/appointments-records/{appointment.pk}/', {
            'start_time': '2030-02-15T14:00:00+08:00',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        appointment.refresh_from_db()
        self.assertEqual(appointment.end_time, parse_datetime('2030-02-15T15:30:00+08:00'))

    def test_admin_api_rejects_reschedule_overlapping_another_appointment(self):
        appointment = self.make_appointment()
        blocker = self.make_blocking_appointment('2030-02-15T13:00:00+08:00', '2030-02-15T14:00:00+08:00')
        self.authenticate()

        response = self.client.patch(f'/api/admin/appointments-records/{appointment.pk}/', {
            'start_time': blocker.start_time.isoformat(), 'record': {'materials_note': 'Do not save'},
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('start_time', response.json())
        appointment.refresh_from_db()
        self.assertEqual(appointment.start_time, parse_datetime(self.start))
        self.assertEqual(appointment.end_time, parse_datetime(self.end))
        self.assertFalse(ServiceRecord.objects.filter(appointment=appointment).exists())

    def test_service_change_cannot_extend_into_the_next_appointment(self):
        appointment = self.make_appointment()
        self.make_blocking_appointment('2030-02-15T13:00:00+08:00', '2030-02-15T14:00:00+08:00')
        longer_service = ServiceItem.objects.create(
            shop=self.shop, name='Longer service', duration_minutes=90, price=1200,
        )
        self.authenticate()

        response = self.client.patch(f'/api/admin/appointments-records/{appointment.pk}/', {
            'service_ids': [longer_service.pk],
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        appointment.refresh_from_db()
        self.assertEqual(appointment.end_time, parse_datetime(self.end))
        self.assertEqual(list(appointment.services.all()), [self.service])

    def test_change_provider_checks_target_and_locks_both_in_primary_key_order(self):
        higher_id_provider = Provider.objects.create(shop=self.shop, name='Other stylist')
        appointment = self.make_appointment(provider=higher_id_provider)
        blocker = self.make_blocking_appointment(self.start, self.end)
        self.authenticate()
        route = f'/api/appointments/{appointment.pk}/'
        payload = {'provider_id': self.provider.pk}

        response = self.client.patch(route, payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        appointment.refresh_from_db()
        self.assertEqual(appointment.provider, higher_id_provider)

        response = self.client.patch(f'/api/admin/appointments-records/{blocker.pk}/', {
            'status': 'CANCELLED',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        with patch.object(Provider.objects, 'select_for_update', wraps=Provider.objects.select_for_update) as lock:
            with CaptureQueriesContext(connection) as captured:
                response = self.client.patch(route, payload, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        lock.assert_called_once_with()
        self.assertTrue(any('FROM "booking_provider"' in query['sql'] and
                            'ORDER BY "booking_provider"."id" ASC' in query['sql'] for query in captured))
        appointment.refresh_from_db()
        self.assertEqual(appointment.provider, self.provider)
        self.assertEqual(appointment.end_time, parse_datetime(self.end))

    def test_cancelled_appointment_cannot_reoccupy_rebooked_slot(self):
        appointment = self.make_appointment()
        route = f'/api/admin/appointments-records/{appointment.pk}/'
        self.authenticate()

        cancelled = self.client.patch(route, {'status': 'CANCELLED'}, format='json')
        replacement = self.client.post('/api/appointments/', self.booking_payload(), format='json')
        reactivated = self.client.patch(route, {'status': 'CONFIRMED'}, format='json')

        self.assertEqual(cancelled.status_code, status.HTTP_200_OK)
        self.assertEqual(replacement.status_code, status.HTTP_201_CREATED)
        self.assertEqual(reactivated.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('start_time', reactivated.json())
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, 'CANCELLED')

    def test_public_creation_rolls_back_customer_appointment_and_both_m2m_relations(self):
        set_items = services._set_items

        def fail_after_relations(appointment, items):
            set_items(appointment, items)
            self.assertEqual(list(appointment.services.all()), [self.service])
            self.assertEqual(list(appointment.addons.all()), [self.addon])
            raise RuntimeError('Failed after writing relations')

        with patch('booking.services._set_items', side_effect=fail_after_relations):
            with self.assertRaisesMessage(RuntimeError, 'Failed after writing relations'):
                self.client.post('/api/appointments/', self.booking_payload(), format='json')
            self.assertFalse(Customer.objects.exists())

            customer = Customer.objects.create(shop=self.shop, name='Before', line_uid='U-new-customer')
            with self.assertRaisesMessage(RuntimeError, 'Failed after writing relations'):
                self.client.post('/api/appointments/', self.booking_payload(), format='json')

        self.assertEqual(Customer.objects.count(), 1)
        customer.refresh_from_db()
        self.assertEqual(customer.name, 'Before')
        self.assertFalse(Appointment.objects.exists())
        self.assertFalse(Appointment.services.through.objects.exists())
        self.assertFalse(Appointment.addons.through.objects.exists())
        self.notify.assert_not_called()

    def test_admin_update_rolls_back_scalars_services_and_record(self):
        appointment = self.make_appointment()
        old_record = ServiceRecord.objects.create(appointment=appointment, shop=self.shop, materials_note='Before')
        replacement = ServiceItem.objects.create(
            shop=self.shop, name='Replacement', duration_minutes=30, price=500,
        )
        self.authenticate()
        update_record = ServiceRecord.objects.update_or_create

        def fail_after_record(*args, **kwargs):
            update_record(*args, **kwargs)
            raise RuntimeError('Failed after writing record')

        with patch.object(ServiceRecord.objects, 'update_or_create', side_effect=fail_after_record):
            with self.assertRaisesMessage(RuntimeError, 'Failed after writing record'):
                self.client.patch(f'/api/admin/appointments-records/{appointment.pk}/', {
                    'start_time': '2030-02-15T14:00:00+08:00', 'status': 'PENDING',
                    'service_ids': [replacement.pk], 'record': {'materials_note': 'After'},
                }, format='json')

        appointment.refresh_from_db()
        old_record.refresh_from_db()
        self.assertEqual(appointment.start_time, parse_datetime(self.start))
        self.assertEqual(appointment.end_time, parse_datetime(self.end))
        self.assertEqual(appointment.status, 'CONFIRMED')
        self.assertEqual(list(appointment.services.all()), [self.service])
        self.assertEqual(list(appointment.addons.all()), [self.addon])
        self.assertEqual(old_record.materials_note, 'Before')

    def test_django_admin_form_validates_overlap_and_saves_calculated_end_time(self):
        appointment = self.make_appointment()
        admin_user = User.objects.create_superuser('site-admin', password=self.password)
        self.client.force_login(admin_user)
        data = {
            'shop': self.shop.pk, 'customer': appointment.customer_id, 'provider': self.provider.pk,
            'services': [self.service.pk], 'addons': [self.addon.pk], 'status': 'CONFIRMED',
            'start_time_0': '2030-02-15', 'start_time_1': '12:00',
            'end_time_0': '2030-02-15', 'end_time_1': '12:10', '_save': 'Save',
        }

        conflict = self.client.post(reverse('admin:booking_appointment_add'), data)
        self.assertEqual(conflict.status_code, status.HTTP_200_OK)
        self.assertIn('start_time', conflict.context['adminform'].form.errors)
        self.assertEqual(Appointment.objects.count(), 1)

        data['start_time_1'] = '13:00'
        saved = self.client.post(reverse('admin:booking_appointment_add'), data)
        self.assertEqual(saved.status_code, status.HTTP_302_FOUND)
        created = Appointment.objects.exclude(pk=appointment.pk).get()
        self.assertEqual(created.end_time, parse_datetime('2030-02-15T14:30:00+08:00'))
        self.assertEqual(list(created.services.all()), [self.service])
        self.assertEqual(list(created.addons.all()), [self.addon])


@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL row locks')
class PostgreSQLBookingLockTests(TransactionTestCase):
    @patch('booking.availability.current_time', return_value=parse_datetime('2030-02-15T09:00:00+08:00'))
    def test_competing_bookings_wait_on_provider_and_recheck_after_commit(self, _clock):
        shop = Shop.objects.create(name='PostgreSQL test shop')
        provider = Provider.objects.create(shop=shop, name='Stylist')
        service = ServiceItem.objects.create(shop=shop, name='Manicure', duration_minutes=60, price=1000)
        ProviderShift.objects.create(
            provider=provider, date=date(2030, 2, 15), start_time=time(10), end_time=time(13),
        )
        payload = {
            'provider_id': provider.pk, 'service_ids': [service.pk],
            'start_time': parse_datetime('2030-02-15T11:30:00+08:00'),
        }
        competitor_pid = Queue()

        def book_on_separate_connection():
            try:
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_backend_pid()')
                    competitor_pid.put(cursor.fetchone()[0])
                return services.create_booking({**payload, 'line_uid': 'U-competitor'})
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as worker:
            with transaction.atomic():
                services.create_booking({**payload, 'line_uid': 'U-winner'})
                competitor = worker.submit(book_on_separate_connection)
                pid = competitor_pid.get(timeout=5)
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_backend_pid()')
                    winner_pid = cursor.fetchone()[0]
                    deadline = monotonic() + 5
                    blockers = []
                    while winner_pid not in blockers and not competitor.done() and monotonic() < deadline:
                        cursor.execute('SELECT pg_blocking_pids(%s)', [pid])
                        blockers = cursor.fetchone()[0]
                        if winner_pid not in blockers:
                            sleep(0.01)
                    self.assertIn(winner_pid, blockers)

            with self.assertRaises(ValidationError) as error:
                competitor.result(timeout=5)
            self.assertIn('start_time', error.exception.message_dict)

        self.assertEqual(Appointment.objects.filter(provider=provider).count(), 1)
        self.assertEqual(list(Customer.objects.values_list('line_uid', flat=True)), ['U-winner'])
