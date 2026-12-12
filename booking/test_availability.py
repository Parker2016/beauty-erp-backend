from datetime import date, time

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.test import APITestCase

from booking.models import Appointment, Customer, Provider, ProviderShift, ServiceItem, Shop
from booking.test_contracts import BookingFixtures


class BookingAvailabilityTests(BookingFixtures, APITestCase):
    def daily_slots(self, day='2030-02-15', *, include_addon=True):
        params = {'shop_id': self.shop.pk, 'date': day, 'service_id': self.service.pk}
        if include_addon:
            params['addon_ids[]'] = [self.addon.pk]
        return self.client.get(f'/api/providers/{self.provider.pk}/available_slots/', params)

    def month_status(self):
        response = self.client.get(f'/api/providers/{self.provider.pk}/month_availability/', {
            'shop_id': self.shop.pk, 'year': 2030, 'month': 2,
            'service_id': self.service.pk, 'addon_ids[]': [self.addon.pk],
        })
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.json()

    def occupy(self, start, end, appointment_status='CONFIRMED'):
        customer = Customer.objects.create(shop=self.shop, name='Existing customer')
        return Appointment.objects.create(
            shop=self.shop, provider=self.provider, customer=customer, status=appointment_status,
            start_time=parse_datetime(start), end_time=parse_datetime(end),
        )

    def test_today_only_offers_slots_at_or_after_now(self):
        self.availability_clock.return_value = parse_datetime(self.start)
        self.assertEqual(self.daily_slots().json(), [{'start_time': self.start, 'end_time': self.end}])
        self.assertEqual(self.month_status()['month_status']['2030-02-15'], 'AVAILABLE')

        self.availability_clock.return_value = parse_datetime('2030-02-15T11:31:00+08:00')
        self.assertEqual(self.daily_slots().json(), [])
        monthly = self.month_status()
        self.assertEqual(monthly['month_status']['2030-02-15'], 'FULL')
        self.assertIsNone(monthly['first_available_date'])

    def test_taipei_midnight_and_adjacent_appts_and_breaks(self):
        midnight_utc = '2030-02-14T16:00:00Z'
        self.availability_clock.return_value = parse_datetime(midnight_utc)
        self.provider.shifts.update(
            start_time=time(0), end_time=time(4), break_times=[{'start': '01:00', 'end': '01:30'}],
        )
        self.occupy('2030-02-14T15:30:00Z', midnight_utc)
        self.occupy('2030-02-14T17:30:00Z', '2030-02-14T18:30:00Z')

        self.assertEqual(self.daily_slots('2030-02-14').json(), [])
        self.assertEqual(self.month_status()['month_status']['2030-02-14'], 'PAST')
        self.assertEqual(self.daily_slots(include_addon=False).json(), [
            {'start_time': '2030-02-15T00:00:00+08:00', 'end_time': '2030-02-15T01:00:00+08:00'},
            {'start_time': '2030-02-15T02:30:00+08:00', 'end_time': '2030-02-15T03:30:00+08:00'},
            {'start_time': '2030-02-15T03:00:00+08:00', 'end_time': '2030-02-15T04:00:00+08:00'},
        ])

        response = self.client.post('/api/appointments/', {
            **self.booking_payload(), 'start_time': midnight_utc, 'addon_ids': [],
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        appointment = Appointment.objects.get(pk=response.json()['id'])
        self.assertEqual(appointment.end_time, parse_datetime('2030-02-15T01:00:00+08:00'))

    def test_reads_and_creation_share_occupied_statuses(self):
        appointment = self.occupy(self.start, self.end, 'PENDING')
        for state in ('PENDING', 'CONFIRMED'):
            with self.subTest(state=state):
                Appointment.objects.filter(pk=appointment.pk).update(status=state)
                self.assertEqual(self.daily_slots().json(), [])
                self.assertEqual(self.month_status()['month_status']['2030-02-15'], 'FULL')
                response = self.client.post('/api/appointments/', self.booking_payload(), format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('start_time', response.json())

        Appointment.objects.filter(pk=appointment.pk).update(status='CANCELLED')
        self.assertEqual(len(self.daily_slots().json()), 1)
        self.assertEqual(self.month_status()['month_status']['2030-02-15'], 'AVAILABLE')

        response = self.client.post('/api/appointments/', self.booking_payload(), format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(self.daily_slots().json(), [])
        self.assertEqual(self.month_status()['month_status']['2030-02-15'], 'FULL')

    def test_legacy_malformed_breaks_do_not_expose_slots(self):
        self.provider.shifts.update(break_times=[{'start': '11:00'}])

        self.assertEqual(self.daily_slots().json(), [])
        self.assertEqual(self.month_status()['month_status']['2030-02-15'], 'OFF')
        response = self.client.post('/api/appointments/', self.booking_payload(), format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('start_time', response.json())

    def test_public_creation_rejects_past_outside_shift_break_and_days_off(self):
        self.availability_clock.return_value = parse_datetime('2030-02-15T10:01:00+08:00')
        ProviderShift.objects.create(provider=self.provider, date=date(2030, 2, 17), is_off=True)
        for reason, start in (
            ('past today', '2030-02-15T10:00:00+08:00'),
            ('ends after shift', '2030-02-15T12:00:00+08:00'),
            ('overlaps break', '2030-02-15T11:00:00+08:00'),
            ('no shift', '2030-02-16T11:30:00+08:00'),
            ('day off', '2030-02-17T11:30:00+08:00'),
        ):
            with self.subTest(reason=reason):
                response = self.client.post('/api/appointments/', {
                    **self.booking_payload(), 'start_time': start,
                }, format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('start_time', response.json())
        self.assertFalse(Appointment.objects.exists())
        self.assertFalse(Customer.objects.exists())
        self.notify.assert_not_called()

    def test_availability_and_booking_reject_foreign_shop_service_items(self):
        other_shop = Shop.objects.create(name='Other shop')
        addon = ServiceItem.objects.create(
            shop=other_shop, name='Foreign addon', duration_minutes=30, price=100, is_addon=True,
        )
        base = f'/api/providers/{self.provider.pk}/'
        query = {'shop_id': self.shop.pk, 'service_id': self.service.pk, 'addon_ids[]': [addon.pk]}

        day = self.client.get(f'{base}available_slots/', {**query, 'date': '2030-02-15'})
        month = self.client.get(f'{base}month_availability/', {**query, 'year': 2030, 'month': 2})
        created = self.client.post('/api/appointments/', {
            **self.booking_payload(), 'addon_ids': [addon.pk],
        }, format='json')

        self.assertEqual(day.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(month.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(created.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('addon_ids', created.json())
        self.assertFalse(Customer.objects.exists())

    def test_manager_can_move_appointment_without_provider_id_outside_shift(self):
        appointment = self.make_appointment()
        Appointment.objects.filter(pk=appointment.pk).update(status='PENDING')
        self.authenticate()
        new_start = '2030-02-14T09:00:00+08:00'

        moved = self.client.patch(f'/api/appointments/{appointment.pk}/', {
            'start_time': new_start,
        }, format='json')
        confirmed = self.client.patch(f'/api/admin/appointments-records/{appointment.pk}/', {
            'status': 'CONFIRMED',
        }, format='json')

        self.assertEqual(moved.status_code, status.HTTP_200_OK)
        self.assertEqual(moved.json()['start_time'], new_start)
        self.assertEqual(confirmed.status_code, status.HTTP_200_OK)
        self.assertEqual(confirmed.json()['status'], 'CONFIRMED')


class ProviderShiftValidationTests(BookingFixtures, APITestCase):
    def test_bulk_rejects_bad_breaks_and_leaves_all_shifts_unchanged(self):
        self.authenticate()
        for breaks in (
            {},
            ['12:00'],
            [{'start': '12:00'}],
            [{'start': '12:00', 'end': '12:60'}],
            [{'start': '12:30', 'end': '12:00'}],
            [{'start': '09:30', 'end': '10:30'}],
        ):
            with self.subTest(breaks=breaks):
                response = self.client.post('/api/admin/shifts/batch/', {
                    'provider_id': self.provider.pk,
                    'shifts': [
                        {'date': '2030-02-15', 'end_time': '14:00'},
                        {'date': '2030-02-16', 'start_time': '10:00', 'end_time': '13:00', 'break_times': breaks},
                    ],
                }, format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('error', response.json())
                shift = self.provider.shifts.get()
                self.assertEqual(shift.end_time, time(13))

    def test_single_and_batch_patches_validate_against_stored_breaks(self):
        self.authenticate()
        shift = self.provider.shifts.get()
        path = f'/api/admin/shifts/{shift.pk}/'
        existing_breaks = shift.break_times

        invalid_single = self.client.patch(path, {'end_time': '11:15'}, format='json')
        invalid_batch = self.client.post('/api/admin/shifts/batch/', {
            'provider_id': self.provider.pk,
            'shifts': [{'date': '2030-02-15', 'end_time': '11:15'}],
        }, format='json')
        self.assertEqual(invalid_single.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(invalid_batch.status_code, status.HTTP_400_BAD_REQUEST)

        updated = self.client.patch(path, {'start_time': '10:30'}, format='json')
        self.assertEqual(updated.status_code, status.HTTP_200_OK)
        self.assertEqual(updated.json()['break_times'], existing_breaks)

        saved = self.client.post('/api/admin/shifts/batch/', {
            'provider_id': self.provider.pk,
            'shifts': [
                {'date': '2030-02-15', 'end_time': '14:00'},
                {'date': '2030-02-16', 'is_off': True},
            ],
        }, format='json')
        self.assertEqual(saved.status_code, status.HTTP_200_OK)
        self.assertEqual(saved.json(), {'message': '排班資料批次儲存成功'})
        shift.refresh_from_db()
        self.assertEqual(shift.start_time, time(10, 30))
        self.assertEqual(shift.end_time, time(14))
        self.assertEqual(shift.break_times, existing_breaks)
        off = self.provider.shifts.get(date=date(2030, 2, 16))
        self.assertTrue(off.is_off)
        self.assertIsNone(off.start_time)
        self.assertEqual(off.break_times, [])

    def test_changes_cannot_remove_coverage_for_active_bookings(self):
        appointment = self.make_appointment()
        self.authenticate()
        shift = self.provider.shifts.get()
        path = f'/api/admin/shifts/{shift.pk}/'
        for state in ('PENDING', 'CONFIRMED'):
            Appointment.objects.filter(pk=appointment.pk).update(status=state)
            for method, changes in (
                ('delete', {}),
                ('patch', {'is_off': True}),
                ('patch', {'end_time': '12:45'}),
                ('patch', {'start_time': '11:45', 'break_times': []}),
                ('patch', {'break_times': [{'start': '12:00', 'end': '12:15'}]}),
            ):
                with self.subTest(state=state, method=method, changes=changes):
                    response = getattr(self.client, method)(path, changes, format='json')
                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
                    self.assertIn('2030-02-15', response.json()['error'])
        shift.refresh_from_db()
        self.assertFalse(shift.is_off)
        self.assertEqual(shift.end_time, time(13))
        self.assertEqual(shift.break_times, [{'start': '11:00', 'end': '11:30'}])

        boundaries = self.client.patch(path, {
            'start_time': '10:30', 'end_time': '13:30',
            'break_times': [{'start': '11:00', 'end': '11:30'}, {'start': '13:00', 'end': '13:30'}],
        }, format='json')
        self.assertEqual(boundaries.status_code, status.HTTP_200_OK, boundaries.data)
        exact_shift = self.client.patch(path, {'start_time': '11:30', 'end_time': '13:00', 'break_times': []}, format='json')
        self.assertEqual(exact_shift.status_code, status.HTTP_200_OK, exact_shift.data)

    def test_cross_midnight_booking_protects_both_taipei_days_until_it_ends(self):
        appointment = self.make_appointment()
        appointment.start_time = parse_datetime('2030-02-14T15:45:00Z')
        appointment.end_time = parse_datetime('2030-02-14T16:15:00Z')
        appointment.save(update_fields=['start_time', 'end_time'])
        previous = ProviderShift.objects.create(
            provider=self.provider, date=date(2030, 2, 14), start_time=time(20), end_time=time(23, 59),
        )
        shift = self.provider.shifts.get(date=date(2030, 2, 15))
        self.authenticate()
        self.availability_clock.return_value = parse_datetime('2030-02-14T16:05:00Z')
        with timezone.override('America/Los_Angeles'):
            for item in (previous, shift):
                path = f'/api/admin/shifts/{item.pk}/'
                response = self.client.delete(path)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(item.date.isoformat(), response.json()['error'])
            updated = self.client.patch(f'/api/admin/shifts/{shift.pk}/', {'start_time': '00:00'}, format='json')
            self.assertEqual(updated.status_code, status.HTTP_200_OK, updated.data)

    def test_ended_and_cancelled_bookings_do_not_block_shift_removal(self):
        appointment = self.make_appointment()
        Appointment.objects.create(
            shop=self.shop, provider=self.provider, customer=appointment.customer, status='CANCELLED',
            start_time=appointment.start_time, end_time=appointment.end_time,
        )
        appointment.start_time = parse_datetime('2030-02-15T10:00:00+08:00')
        appointment.end_time = parse_datetime('2030-02-15T11:00:00+08:00')
        appointment.save(update_fields=['start_time', 'end_time'])
        Appointment.objects.create(
            shop=self.shop, provider=self.provider, customer=appointment.customer, status='PENDING',
            start_time=appointment.start_time, end_time=appointment.end_time,
        )
        self.availability_clock.return_value = appointment.end_time
        self.authenticate()
        shift = self.provider.shifts.get()
        self.assertEqual(self.client.delete(f'/api/admin/shifts/{shift.pk}/').status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(Appointment.objects.count(), 3)

    def test_batch_conflict_leaves_every_existing_shift_and_new_date_unchanged(self):
        self.make_appointment()
        self.authenticate()
        later = ProviderShift.objects.create(
            provider=self.provider, date=date(2030, 2, 16), start_time=time(10), end_time=time(13),
        )
        response = self.client.post('/api/admin/shifts/batch/', {
            'provider_id': self.provider.pk,
            'shifts': [{'date': '2030-02-16', 'end_time': '15:00'},
                       {'date': '2030-02-17', 'is_off': True}, {'date': '2030-02-15', 'is_off': True}],
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('2030-02-15', response.json()['error'])
        later.refresh_from_db()
        self.assertEqual(later.end_time, time(13))
        self.assertFalse(self.provider.shifts.filter(date=date(2030, 2, 17)).exists())
        self.assertFalse(self.provider.shifts.get(date=date(2030, 2, 15)).is_off)

    def test_manager_transfer_validates_source_then_target(self):
        appointment = self.make_appointment()
        other = Provider.objects.create(shop=self.shop, name='Coworker')
        shift = self.provider.shifts.get()
        self.authenticate()
        path = f'/api/admin/shifts/{shift.pk}/'
        request = {'provider': other.pk, 'end_time': '12:45'}
        blocked_source = self.client.patch(path, request, format='json')
        self.assertEqual(blocked_source.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('2030-02-15', blocked_source.json()['error'])
        appointment.provider = other
        appointment.save(update_fields=['provider'])
        blocked_target = self.client.patch(path, request, format='json')
        self.assertEqual(blocked_target.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('2030-02-15', blocked_target.json()['error'])
        shift.refresh_from_db()
        self.assertEqual(shift.provider, self.provider)
        moved = self.client.patch(path, {'provider': other.pk}, format='json')
        self.assertEqual(moved.status_code, status.HTTP_200_OK, moved.data)
        self.assertEqual(moved.json()['provider'], other.pk)
