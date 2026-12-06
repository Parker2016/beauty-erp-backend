from unittest.mock import patch

from rest_framework import status
from rest_framework.test import APITestCase

from booking.models import AppointmentDesignItem, AppointmentDesignQuote
from booking.test_contracts import BookingFixtures


class BookingQuoteWriteTests(BookingFixtures, APITestCase):
    def setUp(self):
        super().setUp()
        self.appointment = self.make_appointment()
        self.authenticate()
        self.url = f'/api/admin/appointments/{self.appointment.pk}/quote/'

    def make_quote(self):
        quote = AppointmentDesignQuote.objects.create(
            appointment=self.appointment, shop=self.shop, subtotal=1200, total_amount=1100,
        )
        item = AppointmentDesignItem.objects.create(
            quote=quote, category='BASE', item_name='Original item', unit_price=1200,
        )
        return quote, item

    def test_partial_quote_update_preserves_omitted_items(self):
        quote, item = self.make_quote()
        for method, amount in (('patch', 1000), ('put', 900), ('post', 800)):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.url, {'total_amount': amount}, format='json')

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.json()['items'][0]['id'], item.pk)
                self.assertEqual(response.json()['total_amount'], amount)
                self.assertEqual(list(quote.items.all()), [item])
                self.appointment.refresh_from_db()
                self.assertEqual(self.appointment.final_price, amount)

    def test_explicit_empty_items_clears_existing_quote_items(self):
        quote, _ = self.make_quote()
        response = self.client.patch(self.url, {'items': []}, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()['items'], [])
        self.assertFalse(quote.items.exists())
        self.appointment.refresh_from_db()
        self.assertEqual(self.appointment.final_price, 1100)

    def test_quote_item_write_failure_rolls_back_first_save_and_overwrite(self):
        initial_price = self.appointment.final_price
        bulk_create = AppointmentDesignItem.objects.bulk_create

        def fail_after_item_write(items):
            written = bulk_create(items)
            self.assertTrue(AppointmentDesignItem.objects.filter(pk=written[0].pk).exists())
            self.appointment.refresh_from_db()
            self.assertEqual(self.appointment.final_price, 850)
            raise RuntimeError('Failed after creating quote items')

        payload = {
            'subtotal': 900, 'total_amount': 850, 'deposit': 50,
            'items': [{'category': 'BASE', 'item_name': 'New item', 'unit_price': 900}],
        }
        with patch.object(AppointmentDesignItem.objects, 'bulk_create', side_effect=fail_after_item_write):
            with self.assertRaisesMessage(RuntimeError, 'Failed after creating quote items'):
                self.client.put(self.url, payload, format='json')

            self.appointment.refresh_from_db()
            self.assertEqual(self.appointment.final_price, initial_price)
            self.assertFalse(AppointmentDesignQuote.objects.exists())
            self.assertFalse(AppointmentDesignItem.objects.exists())

            quote, original = self.make_quote()
            with self.assertRaisesMessage(RuntimeError, 'Failed after creating quote items'):
                self.client.patch(self.url, payload, format='json')

        quote.refresh_from_db()
        self.appointment.refresh_from_db()
        self.assertEqual(quote.total_amount, 1100)
        self.assertEqual(quote.subtotal, 1200)
        self.assertEqual(self.appointment.final_price, 1100)
        self.assertEqual(list(quote.items.all()), [original])
