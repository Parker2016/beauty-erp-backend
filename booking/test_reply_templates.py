from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from accounts.models import UserProfile, UserRole
from booking import models


class ReplyTemplateAPITests(APITestCase):
    list_url = '/api/admin/reply-templates/'
    template_key = 'appointment_confirmation'
    detail_url = f'{list_url}{template_key}/'
    unknown_url = f'{list_url}unknown/'
    default_content = (
        '您好，已為您確認並保留預約時段\n\n'
        '📅 預約時間：{{appointment_datetime}}\n'
        '👤 服務人員：{{provider_name}}\n'
        '💅 施作項目：{{service_items}}\n\n'
        '📍 工作室地址：\n臺南市東區林森路一段145號\n\n'
        '【交通與停車資訊】\n'
        '🛵 機車：可停在店前騎樓，不擋到出入口有位子即可停放\n'
        '🚗 汽車：附近有兩個收費停車場\n'
        '🅿️ https://maps.app.goo.gl/kZbFrpWMhmABUMKa8?g_st=ic\n'
        '🅿️ https://maps.app.goo.gl/XcofuVypc1USiZeb8?g_st=ic\n\n'
        '⚠️ 溫馨提醒：\n'
        '・當日預約保留 10 分鐘，若超時將自動取消\n'
        '・若需更改時間請提前 2–3 天告知\n\n'
        '期待當天為您服務 ♡'
    )
    variables = {
        'customer_name': '顧客姓名',
        'appointment_datetime': '預約日期與時間',
        'appointment_date': '預約日期',
        'appointment_time': '預約時間',
        'provider_name': '服務人員',
        'service_items': '施作項目及加購',
        'final_price': '實收金額',
        'shop_name': '店家名稱',
        'customer_note': '顧客預約備註',
    }

    @classmethod
    def setUpTestData(cls):
        cls.shop = models.Shop.objects.create(name='本店')
        cls.other_shop = models.Shop.objects.create(name='其他店')
        provider = models.Provider.objects.create(shop=cls.shop, name='設計師')
        cls.manager = cls.create_member('manager', cls.shop, UserRole.MANAGER)
        cls.second_manager = cls.create_member('second_manager', cls.shop, UserRole.MANAGER)
        cls.staff = cls.create_member('staff', cls.shop, UserRole.STAFF, provider=provider)
        cls.unassigned_staff = cls.create_member('unassigned_staff', cls.shop, UserRole.STAFF)
        cls.other_manager = cls.create_member('other_manager', cls.other_shop, UserRole.MANAGER)
        cls.other_staff = cls.create_member('other_staff', cls.other_shop, UserRole.STAFF)
        cls.no_profile = get_user_model().objects.create_user('no_profile')
        cls.unknown_role = cls.create_member('unknown_role', cls.shop, 'OTHER')

    @staticmethod
    def create_member(username, shop, role, provider=None):
        user = get_user_model().objects.create_user(username)
        UserProfile.objects.create(user=user, shop=shop, role=role, provider=provider)
        return user

    def authenticate(self, user, **claims):
        token = AccessToken.for_user(user)
        for key, value in claims.items():
            token[key] = value
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')

    def put_content(self, content, url=None):
        return self.client.put(url or self.detail_url, {'content': content}, format='json')

    def get_template(self, **query):
        response = self.client.get(self.list_url, query)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(set(response.json()), {'shop_id', 'templates'})
        template, = response.json()['templates']
        return response.json()['shop_id'], template

    def test_list_returns_the_original_default_with_metadata_and_one_template_query(self):
        self.authenticate(self.manager)
        with CaptureQueriesContext(connection) as queries:
            shop_id, template = self.get_template()
        template_queries = [query for query in queries if 'booking_replytemplate' in query['sql']]
        self.assertEqual(len(template_queries), 1)
        self.assertEqual(shop_id, self.shop.pk)
        self.assertEqual(template, {
            'template_key': self.template_key,
            'label': '顧客確認回覆範本',
            'content': self.default_content,
            'default_content': self.default_content,
            'is_customized': False,
            'updated_at': None,
            'max_length': 2000,
            'variables': self.variables,
        })
        self.assertFalse(models.ReplyTemplate.objects.exists())

    def test_put_creates_and_replaces_content_with_current_editor_and_time(self):
        first_time = timezone.now()
        second_time = first_time + timedelta(minutes=1)

        self.authenticate(self.manager)
        with patch('django.db.models.fields.timezone.now', return_value=first_time):
            created = self.put_content('{{customer_name}}您好')
        self.assertEqual(created.status_code, status.HTTP_200_OK)
        self.assertEqual(set(created.json()), {
            'shop_id', 'template_key', 'content', 'is_customized', 'updated_at',
        })
        self.assertEqual(created.json()['shop_id'], self.shop.pk)
        self.assertEqual(created.json()['template_key'], self.template_key)
        self.assertEqual(created.json()['content'], '{{customer_name}}您好')
        self.assertIs(created.json()['is_customized'], True)
        self.assertEqual(parse_datetime(created.json()['updated_at']), first_time)
        row = models.ReplyTemplate.objects.get(shop=self.shop, template_key=self.template_key)
        self.assertEqual(row.updated_by_id, self.manager.pk)
        self.assertEqual(row.updated_at, first_time)

        self.authenticate(self.second_manager)
        with patch('django.db.models.fields.timezone.now', return_value=second_time):
            updated = self.put_content(self.default_content)
        self.assertEqual(updated.status_code, status.HTTP_200_OK)
        self.assertEqual(updated.json()['content'], self.default_content)
        self.assertIs(updated.json()['is_customized'], True)
        self.assertEqual(parse_datetime(updated.json()['updated_at']), second_time)
        row.refresh_from_db()
        self.assertEqual(models.ReplyTemplate.objects.count(), 1)
        self.assertEqual(row.content, self.default_content)
        self.assertEqual(row.updated_by_id, self.second_manager.pk)
        self.assertEqual(row.updated_at, second_time)
        _, template = self.get_template()
        self.assertIs(template['is_customized'], True)
        self.assertEqual(template['updated_at'], updated.json()['updated_at'])

    def test_delete_restores_default_and_is_idempotent(self):
        self.authenticate(self.manager)
        self.assertEqual(self.put_content('客製內容').status_code, status.HTTP_200_OK)
        for _ in range(2):
            response = self.client.delete(self.detail_url)
            self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
            self.assertEqual(response.content, b'')
            self.assertFalse(models.ReplyTemplate.objects.exists())
            _, template = self.get_template()
            self.assertEqual(template['content'], self.default_content)
            self.assertIs(template['is_customized'], False)
            self.assertIsNone(template['updated_at'])

    def test_authentication_is_required_and_accounts_without_shop_roles_are_denied(self):
        for user, expected in (
            (None, status.HTTP_401_UNAUTHORIZED),
            (self.no_profile, status.HTTP_403_FORBIDDEN),
            (self.unknown_role, status.HTTP_403_FORBIDDEN),
        ):
            if user is not None:
                self.authenticate(user)
            with self.subTest(user=user):
                self.assertEqual(self.client.get(self.list_url).status_code, expected)
                self.assertEqual(self.put_content('您好').status_code, expected)
                self.assertEqual(self.client.delete(self.detail_url).status_code, expected)

    def test_staff_can_read_with_or_without_a_provider_and_write_always_returns_403(self):
        self.authenticate(self.manager)
        self.assertEqual(self.put_content('本店回覆').status_code, status.HTTP_200_OK)
        for user in (self.staff, self.unassigned_staff):
            with self.subTest(user=user):
                self.authenticate(user, role=UserRole.MANAGER)
                shop_id, template = self.get_template()
                self.assertEqual(shop_id, self.shop.pk)
                self.assertEqual(template['content'], '本店回覆')
                for url in (self.detail_url, self.unknown_url):
                    self.assertEqual(self.put_content(None, url).status_code, status.HTTP_403_FORBIDDEN)
                    self.assertEqual(self.client.delete(url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(models.ReplyTemplate.objects.get().content, '本店回覆')

    def test_manager_gets_404_for_unknown_template_key(self):
        self.authenticate(self.manager)
        for response in (self.put_content(None, self.unknown_url), self.client.delete(self.unknown_url)):
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
            self.assertEqual(response.json(), {'detail': '找不到指定的回覆範本。'})
        self.assertFalse(models.ReplyTemplate.objects.exists())

    def test_same_key_is_isolated_by_profile_shop_and_ignores_query_shop_id(self):
        self.authenticate(self.other_manager)
        self.assertEqual(self.put_content('其他店回覆').status_code, status.HTTP_200_OK)
        self.authenticate(self.manager, shop_id=self.other_shop.pk)
        shop_id, template = self.get_template(shop_id=self.other_shop.pk)
        self.assertEqual(shop_id, self.shop.pk)
        self.assertEqual(template['content'], self.default_content)

        query_url = f'{self.detail_url}?shop_id={self.other_shop.pk}'
        self.assertEqual(self.put_content('本店回覆', query_url).status_code, status.HTTP_200_OK)
        forged = self.client.put(query_url, {
            'content': '偽造寫入', 'shop_id': self.other_shop.pk,
        }, format='json')
        self.assertEqual(forged.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.get_template(shop_id=self.other_shop.pk)[1]['content'], '本店回覆')
        self.assertEqual(models.ReplyTemplate.objects.filter(template_key=self.template_key).count(), 2)
        reset = self.client.delete(query_url, {'shop_id': self.other_shop.pk}, format='json')
        self.assertEqual(reset.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(self.get_template()[1]['content'], self.default_content)

        self.authenticate(self.other_staff)
        shop_id, template = self.get_template(shop_id=self.shop.pk)
        self.assertEqual(shop_id, self.other_shop.pk)
        self.assertEqual(template['content'], '其他店回覆')
        self.assertEqual(models.ReplyTemplate.objects.get().shop_id, self.other_shop.pk)

    def test_put_preserves_spaces_and_literal_braces_and_normalizes_newlines(self):
        self.authenticate(self.manager)
        text = '  {一般文字} {{{literal}}} {{ 含空格 }}\r\n' + '\r'.join(
            f'{{{{{name}}}}}' for name in self.variables
        ) + '\r\n '
        response = self.put_content(text)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        normalized = text.replace('\r\n', '\n').replace('\r', '\n')
        self.assertEqual(response.json()['content'], normalized)
        self.assertEqual(models.ReplyTemplate.objects.get().content, normalized)

    def test_put_limits_normalized_unicode_code_points(self):
        self.authenticate(self.manager)
        content = '💅' * 1999 + '\r\n'
        self.assertEqual(self.put_content(content).status_code, status.HTTP_200_OK)
        too_long = self.put_content(content + '字')
        self.assertEqual(too_long.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('content', too_long.json())
        self.assertEqual(models.ReplyTemplate.objects.get().content, '💅' * 1999 + '\n')

    def test_put_rejects_missing_or_invalid_content_and_extra_fields(self):
        self.authenticate(self.manager)
        for payload in (
            {}, [], {'content': None}, {'content': False}, {'content': 123},
            {'content': ['您好']}, {'content': {'text': '您好'}}, {'content': ''},
            {'content': ' \t\r\n\u3000'}, {'content': '您好\x00'},
            {'content': '您好', 'updated_by': self.other_manager.pk},
            {'content': '您好', 'template_key': 'unknown'},
        ):
            with self.subTest(payload=payload):
                response = self.client.put(self.detail_url, payload, format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        typo = self.put_content('{{custmer_name}} {{custmer_name}}')
        self.assertEqual(typo.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(typo.json(), {'content': ['不支援的變數：{{custmer_name}}。']})
        self.assertFalse(models.ReplyTemplate.objects.exists())
