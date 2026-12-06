import base64
from datetime import date, time
import hmac
from unittest.mock import Mock, patch

from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.dateparse import parse_datetime
import requests
from rest_framework.test import APITransactionTestCase

from booking.models import Appointment, Customer, Provider, ProviderShift, ServiceItem, Shop
from notifications.services.line_service import send_line_push_message


class BookingNotificationTests(APITransactionTestCase):
    def setUp(self):
        super().setUp()
        shop = Shop.objects.create(name='Test shop')
        provider = Provider.objects.create(shop=shop, name='Stylist')
        service = ServiceItem.objects.create(shop=shop, name='Manicure', duration_minutes=60, price=1000)
        ProviderShift.objects.create(
            provider=provider, date=date(2030, 2, 15), start_time=time(10), end_time=time(13),
        )
        self.payload = {
            'provider_id': provider.pk, 'service_ids': [service.pk], 'line_uid': 'U-test-customer',
            'start_time': '2030-02-15T11:00:00+08:00',
        }
        clock = patch('booking.availability.current_time', return_value=parse_datetime('2030-02-15T09:00:00+08:00'))
        clock.start()
        self.addCleanup(clock.stop)
        notification = patch('booking.views.notify_new_appointment_to_group', return_value=True)
        self.notify = notification.start()
        self.addCleanup(notification.stop)
        transport = patch('requests.sessions.Session.request', side_effect=AssertionError('Network disabled'))
        request = transport.start()
        self.addCleanup(transport.stop)
        self.addCleanup(request.assert_not_called)

    def test_rollback_discards_appointment_notification(self):
        with transaction.atomic():
            response = self.client.post('/api/appointments/', self.payload, format='json')
            self.assertEqual(response.status_code, 201)
            self.notify.assert_not_called()
            transaction.set_rollback(True)

        self.notify.assert_not_called()
        self.assertFalse(Appointment.objects.exists())
        self.assertFalse(Customer.objects.exists())

    def test_outer_commit_sends_appointment_notification_once(self):
        with transaction.atomic():
            response = self.client.post('/api/appointments/', self.payload, format='json')
            self.assertEqual(response.status_code, 201)
            appointment = Appointment.objects.get(pk=response.json()['id'])
            self.notify.assert_not_called()

        self.notify.assert_called_once_with(appointment)

    def test_notification_exception_preserves_201_and_safe_log(self):
        self.notify.side_effect = requests.Timeout('private exception payload')
        with self.assertLogs('booking.views', level='WARNING') as log:
            response = self.client.post('/api/appointments/', self.payload, format='json')

        self.assertEqual(response.status_code, 201)
        appointment = Appointment.objects.get(pk=response.json()['id'])
        self.notify.assert_called_once_with(appointment)
        self.assertIn('Timeout', log.output[0])
        self.assertNotIn('private exception payload', log.output[0])

    def test_notification_delivery_failure_preserves_201(self):
        self.notify.return_value = False
        with self.assertLogs('booking.views', level='WARNING') as log:
            response = self.client.post('/api/appointments/', self.payload, format='json')

        self.assertEqual(response.status_code, 201)
        appointment = Appointment.objects.get(pk=response.json()['id'])
        self.notify.assert_called_once_with(appointment)
        self.assertIn(f'預約 ID={appointment.pk}', log.output[0])


@override_settings(LINE_CHANNEL_ACCESS_TOKEN='test-access-token')
class LinePushLogTests(TestCase):
    def test_push_error_does_not_log_recipient_or_body(self):
        response = Mock(status_code=503, text='private response body')
        with patch('notifications.services.line_service.requests.post', return_value=response) as post:
            with self.assertLogs('notifications.services.line_service', level='WARNING') as log:
                self.assertFalse(send_line_push_message('private recipient', [{'type': 'flex'}]))

        self.assertEqual(post.call_args.kwargs['timeout'], 5)
        self.assertIn('503', log.output[0])
        self.assertNotIn('private response body', log.output[0])
        self.assertNotIn('private recipient', log.output[0])


@override_settings(LINE_CHANNEL_SECRET='test-channel-secret')
class LineWebhookTests(TestCase):
    def setUp(self):
        self.url = reverse('line_webhook')
        self.body = (
            '{"destination":"private-destination", "events":[{"type":"message",'
            '"source":{"userId":"private-user"}, "message":{"text":"私人訊息"}},'
            '{"type":"private-type-value"}]}'
        ).encode('utf-8')

    @staticmethod
    def signature(body: bytes) -> str:
        return base64.b64encode(hmac.digest(b'test-channel-secret', body, 'sha256')).decode('ascii')

    def send_webhook(self, body: bytes, **headers):
        return self.client.post(self.url, data=body, content_type='application/json', **headers)

    def test_signed_raw_body_passes_and_logs_only_safe_event_summary(self):
        with self.assertLogs('notifications.views', level='INFO') as log:
            response = self.send_webhook(self.body, HTTP_X_LINE_SIGNATURE=self.signature(self.body))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'OK')
        self.assertIn('message,other', log.output[0])
        for private_value in ('private-destination', 'private-user', '私人訊息', 'private-type-value'):
            self.assertNotIn(private_value, log.output[0])

    def test_line_console_verification_accepts_signed_empty_event_list(self):
        body = b'{"events":[]}'
        response = self.send_webhook(body, HTTP_X_LINE_SIGNATURE=self.signature(body))
        self.assertEqual(response.status_code, 200)

    def test_missing_signature_is_rejected(self):
        self.assertEqual(self.send_webhook(self.body).status_code, 400)

    def test_incorrect_signature_and_modified_body_are_rejected(self):
        invalid = self.send_webhook(self.body, HTTP_X_LINE_SIGNATURE='not-a-valid-signature')
        modified = self.send_webhook(self.body + b' ', HTTP_X_LINE_SIGNATURE=self.signature(self.body))
        self.assertEqual(invalid.status_code, 403)
        self.assertEqual(modified.status_code, 403)

    @override_settings(LINE_CHANNEL_SECRET='')
    def test_unconfigured_secret_rejects_delivery(self):
        response = self.send_webhook(self.body, HTTP_X_LINE_SIGNATURE=self.signature(self.body))
        self.assertEqual(response.status_code, 403)

    def test_signed_malformed_payload_is_rejected(self):
        body = b'{"events":[null]}'
        response = self.send_webhook(body, HTTP_X_LINE_SIGNATURE=self.signature(body))
        self.assertEqual(response.status_code, 400)

    def test_get_health_response_is_preserved(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'LINE Webhook OK')
