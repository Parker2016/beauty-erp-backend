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

from accounts.models import UserProfile, UserRole
from booking import services
from booking.models import Appointment, Customer, Provider, ProviderShift, ScheduleBlock, ServiceItem, ServiceRecord, Shop
from booking.test_contracts import BookingFixtures


class BookingTransactionTests(BookingFixtures, APITestCase):
    def authenticate_staff(self):
        UserProfile.objects.filter(user_id=self.user.pk).update(role=UserRole.STAFF)
        staff = User.objects.get(pk=self.user.pk)
        self.client.force_authenticate(user=staff)

    def test_staff_shift_edit_takes_provider_lock_and_cannot_close_an_occupied_day(self):
        self.make_appointment()
        self.authenticate_staff()
        shift = self.provider.shifts.get()
        with patch.object(Provider.objects, 'select_for_update', wraps=Provider.objects.select_for_update) as lock:
            result = self.client.patch(f'/api/admin/shifts/{shift.pk}/', {'is_off': True}, format='json')
        lock.assert_called_once_with()
        self.assertEqual(result.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(shift.date.isoformat(), result.json()['error'])
        shift.refresh_from_db()
        self.assertFalse(shift.is_off)

    def test_staff_shift_batch_rolls_back_updates_if_creating_new_rows_fails(self):
        self.authenticate_staff()
        shift = self.provider.shifts.get()
        with patch.object(ProviderShift.objects, 'bulk_create', side_effect=RuntimeError('Shift insert failed')):
            with self.assertRaisesMessage(RuntimeError, 'Shift insert failed'):
                self.client.post('/api/admin/shifts/batch/', {'shifts': [
                    {'date': '2030-02-15', 'end_time': '15:00'}, {'date': '2030-02-16', 'is_off': True},
                ]}, format='json')
        shift.refresh_from_db()
        self.assertEqual(shift.end_time, time(13))
        self.assertEqual(self.provider.shifts.count(), 1)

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
        self.authenticate_staff()

        cancelled = self.client.patch(route, {'status': 'CANCELLED'}, format='json')
        replacement = self.client.post('/api/appointments/', self.booking_payload(), format='json')
        with patch.object(Provider.objects, 'select_for_update', wraps=Provider.objects.select_for_update) as lock:
            reactivated = self.client.patch(route, {'status': 'CONFIRMED'}, format='json')

        self.assertEqual(cancelled.status_code, status.HTTP_200_OK)
        self.assertEqual(replacement.status_code, status.HTTP_201_CREATED)
        self.assertEqual(reactivated.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('start_time', reactivated.json())
        lock.assert_called_once_with()
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, 'CANCELLED')

    def test_staff_reschedule_recomputes_duration_and_rolls_back_every_field_on_conflict(self):
        appointment = self.make_appointment()
        record = ServiceRecord.objects.create(
            appointment=appointment, shop=self.shop,
            materials_note='Before', image_url='https://example.test/before.jpg',
        )
        self.make_blocking_appointment('2030-02-15T14:00:00+08:00', '2030-02-15T15:00:00+08:00')
        self.authenticate_staff()
        route = f'/api/admin/appointments-records/{appointment.pk}/'
        changes = {'status': 'PENDING', 'final_price': 1500, 'payment_method': 'TRANSFER',
                   'record': {'materials_note': 'After'}}

        conflict = self.client.patch(route, {**changes, 'start_time': '2030-02-15T13:00:00+08:00'}, format='json')
        self.assertEqual(conflict.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('start_time', conflict.json())
        appointment.refresh_from_db()
        record.refresh_from_db()
        self.assertEqual(appointment.status, 'CONFIRMED')
        self.assertEqual(appointment.start_time, parse_datetime(self.start))
        self.assertEqual(appointment.end_time, parse_datetime(self.end))
        self.assertEqual(appointment.final_price, 1200)
        self.assertIsNone(appointment.payment_method)
        self.assertEqual(record.materials_note, 'Before')
        self.assertEqual(record.image_url, 'https://example.test/before.jpg')

        updated = self.client.patch(route, {**changes, 'start_time': '2030-02-15T12:30:00+08:00'}, format='json')
        self.assertEqual(updated.status_code, status.HTTP_200_OK, updated.data)
        appointment.refresh_from_db()
        record.refresh_from_db()
        self.assertEqual(appointment.end_time, parse_datetime('2030-02-15T14:00:00+08:00'))
        self.assertEqual(record.materials_note, 'After')
        self.assertEqual(record.image_url, 'https://example.test/before.jpg')

        cleared = self.client.patch(route, {'record': {'image_url': None}}, format='json')
        self.assertEqual(cleared.status_code, status.HTTP_200_OK)
        self.assertEqual(cleared.json()['record']['materials_note'], 'After')
        self.assertIsNone(cleared.json()['record']['image_url'])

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
                    'final_price': 1500, 'payment_method': 'CASH',
                    'service_ids': [replacement.pk], 'record': {'materials_note': 'After'},
                }, format='json')

        appointment.refresh_from_db()
        old_record.refresh_from_db()
        self.assertEqual(appointment.start_time, parse_datetime(self.start))
        self.assertEqual(appointment.end_time, parse_datetime(self.end))
        self.assertEqual(appointment.status, 'CONFIRMED')
        self.assertEqual(appointment.final_price, 1200)
        self.assertIsNone(appointment.payment_method)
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
    def setUp(self):
        super().setUp()
        clock = patch('booking.availability.current_time', return_value=parse_datetime('2030-02-15T09:00:00+08:00'))
        clock.start()
        self.addCleanup(clock.stop)
        self.shop = Shop.objects.create(name='PostgreSQL test shop')
        self.provider = Provider.objects.create(shop=self.shop, name='Stylist')
        self.staff_profile = UserProfile.objects.create(
            user=User.objects.create_user('shift-staff'), shop=self.shop, provider=self.provider, role=UserRole.STAFF,
        )
        self.service = ServiceItem.objects.create(shop=self.shop, name='Manicure', duration_minutes=60, price=1000)
        ProviderShift.objects.create(
            provider=self.provider, date=date(2030, 2, 15), start_time=time(10), end_time=time(13),
        )
        self.payload = {
            'provider_id': self.provider.pk, 'service_ids': [self.service.pk],
            'start_time': parse_datetime('2030-02-15T11:30:00+08:00'),
        }

    def test_competing_bookings_wait_on_provider_and_recheck_after_commit(self):
        def reserve_slot():
            services.create_booking({**self.payload, 'line_uid': 'U-winner'})

        self.assert_competing_booking_waits_and_rechecks(reserve_slot)
        self.assertEqual(Appointment.objects.filter(provider=self.provider).count(), 1)
        self.assertEqual(list(Customer.objects.values_list('line_uid', flat=True)), ['U-winner'])

    def test_booking_waits_for_staff_reschedule_and_rechecks_after_commit(self):
        appointment = services.create_booking({
            **self.payload, 'line_uid': 'U-winner', 'start_time': parse_datetime('2030-02-15T10:00:00+08:00'),
        })

        def reserve_slot():
            services.update_appointment_record(
                appointment.pk, {'start_time': self.payload['start_time']},
                shop_id=self.shop.pk, staff_provider_id=self.provider.pk,
            )

        self.assert_competing_booking_waits_and_rechecks(reserve_slot)
        appointment.refresh_from_db()
        self.assertEqual(appointment.start_time, self.payload['start_time'])
        self.assertEqual(Appointment.objects.filter(provider=self.provider).count(), 1)

    def assert_competing_booking_waits_and_rechecks(self, reserve_slot):
        with self.assertRaises(ValidationError) as error:
            self.competing_write_after_lock(
                reserve_slot, lambda: services.create_booking({**self.payload, 'line_uid': 'U-competitor'}),
            )
        self.assertIn('start_time', error.exception.message_dict)

    def close_shift(self):
        services.save_provider_shift_batch(
            self.provider.pk, {date(2030, 2, 15): {
                'is_off': True, 'start_time': None, 'end_time': None, 'break_times': [],
            }}, profile=self.staff_profile, validate=lambda instance, data: data,
        )

    def test_booking_waits_for_shift_removal_from_availability(self):
        self.assert_competing_booking_waits_and_rechecks(self.close_shift)
        self.assertTrue(self.provider.shifts.get().is_off)
        self.assertFalse(Appointment.objects.exists())

    def test_shift_write_waits_for_booking_and_rechecks_conflicts(self):
        def reserve_slot():
            services.create_booking({**self.payload, 'line_uid': 'U-winner'})

        with self.assertRaisesMessage(services.ShiftWriteError, '2030-02-15'):
            self.competing_write_after_lock(reserve_slot, self.close_shift)
        self.assertFalse(self.provider.shifts.get().is_off)
        self.assertEqual(Appointment.objects.count(), 1)

    def reserve_schedule_block(self):
        return services.save_schedule_block({
            'start_time': self.payload['start_time'], 'end_time': parse_datetime('2030-02-15T12:30:00+08:00'),
            'title': 'Personal event',
        }, profile=self.staff_profile, user_id=self.staff_profile.user_id)

    def test_booking_waits_for_schedule_block_and_rechecks_after_commit(self):
        self.assert_competing_booking_waits_and_rechecks(self.reserve_schedule_block)
        self.assertEqual(ScheduleBlock.objects.count(), 1)
        self.assertFalse(Appointment.objects.exists())
        self.assertFalse(Customer.objects.exists())

    def test_schedule_block_waits_for_booking_and_rechecks_after_commit(self):
        def reserve_slot():
            services.create_booking({**self.payload, 'line_uid': 'U-winner'})

        with self.assertRaises(services.ScheduleBlockConflict) as error:
            self.competing_write_after_lock(reserve_slot, self.reserve_schedule_block)
        self.assertEqual(error.exception.code, 'appointment_conflict')
        self.assertEqual(Appointment.objects.count(), 1)
        self.assertFalse(ScheduleBlock.objects.exists())

    def test_competing_schedule_blocks_wait_on_same_provider_with_distinct_profile_locks(self):
        manager = UserProfile.objects.create(
            user=User.objects.create_user('block-manager'), shop=self.shop, role=UserRole.MANAGER,
        )

        def reserve_as_manager():
            services.save_schedule_block({
                'provider_id': self.provider.pk, 'start_time': self.payload['start_time'],
                'end_time': parse_datetime('2030-02-15T12:30:00+08:00'), 'title': 'Manager event',
            }, profile=manager, user_id=manager.user_id)

        with self.assertRaises(services.ScheduleBlockConflict) as error:
            self.competing_write_after_lock(self.reserve_schedule_block, reserve_as_manager)
        self.assertEqual(error.exception.code, 'schedule_block_conflict')
        self.assertEqual(list(ScheduleBlock.objects.values_list('title', flat=True)), ['Personal event'])

    def competing_write_after_lock(self, reserve_slot, write):
        competitor_pid = Queue()

        def write_on_separate_connection():
            try:
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_backend_pid()')
                    competitor_pid.put(cursor.fetchone()[0])
                return write()
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as worker:
            with transaction.atomic():
                reserve_slot()
                competitor = worker.submit(write_on_separate_connection)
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

            return competitor.result(timeout=5)
