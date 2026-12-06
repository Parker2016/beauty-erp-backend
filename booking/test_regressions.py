from unittest.mock import patch

from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from booking.models import Appointment, AppointmentDesignQuote, Customer, Provider, Shop
from booking.test_contracts import BookingFixtures
from booking.views import AppointmentViewSet


class BookingRegressionTests(BookingFixtures, APITestCase):
    def test_manager_cannot_read_another_shops_appointment_records(self):
        other_shop = Shop.objects.create(name='Other shop')
        other_provider = Provider.objects.create(shop=other_shop, name='Other stylist')
        appointment = self.make_appointment(shop=other_shop, provider=other_provider)
        self.authenticate()

        response = self.client.get('/api/admin/appointments-records/', {'shop_id': other_shop.pk})

        if response.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND):
            return
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn(appointment.pk, [record['id'] for record in response.json()])

    def test_two_requests_validated_before_write_cannot_both_book(self):
        # Interleave the normal API calls at the validation/write boundary.
        perform_create = AppointmentViewSet.perform_create
        competing_client = APIClient()
        competing_response = None

        def interleave(view, serializer):
            nonlocal competing_response
            if view.request.data['line_uid'] == 'U-new-customer':
                competing_response = competing_client.post(
                    '/api/appointments/', self.booking_payload('U-competing-customer'), format='json',
                )
            return perform_create(view, serializer)

        with self.captureOnCommitCallbacks(execute=True):
            with patch.object(AppointmentViewSet, 'perform_create', autospec=True, side_effect=interleave):
                response = self.client.post('/api/appointments/', self.booking_payload(), format='json')

        self.assertEqual(Appointment.objects.filter(provider=self.provider).count(), 1)
        self.assertCountEqual(
            [response.status_code, competing_response.status_code],
            [status.HTTP_201_CREATED, status.HTTP_400_BAD_REQUEST],
        )
        self.assertEqual(Customer.objects.filter(shop=self.shop).count(), 1)
        self.notify.assert_called_once()

    def test_rejected_booking_does_not_create_customer(self):
        payload = self.booking_payload()
        payload['service_ids'] = []

        response = self.client.post('/api/appointments/', payload, format='json')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('service_ids', response.json())
        self.assertFalse(Appointment.objects.exists())
        self.assertFalse(Customer.objects.filter(shop=self.shop, line_uid=payload['line_uid']).exists())

    def test_first_quote_save_creates_quote_for_appointment_shop(self):
        appointment = self.make_appointment()
        self.authenticate()

        response = self.client.put(f'/api/admin/appointments/{appointment.pk}/quote/', {
            'deposit': 100, 'discount': 0, 'subtotal': 1200, 'total_amount': 1100,
            'items': [{'category': 'BASE', 'item_name': 'Manicure', 'unit_price': 1200}],
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        quote = AppointmentDesignQuote.objects.get(appointment=appointment)
        self.assertEqual(quote.shop_id, self.shop.pk)
        self.assertEqual(response.json()['id'], quote.pk)
