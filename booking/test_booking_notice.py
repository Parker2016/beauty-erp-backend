from copy import deepcopy
from datetime import timedelta
import json

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from accounts.models import UserProfile, UserRole
from booking.models import BookingNotice, Shop


def notice_content(text: str = '請準時抵達。') -> dict:
    return {
        'title': '公告',
        'sections': [{
            'title': '提醒', 'tone': 'neutral',
            'blocks': [{'type': 'paragraph', 'segments': [{'text': text}]}],
        }],
    }


class BookingNoticeAPITests(APITestCase):
    admin_url = '/api/admin/booking-notice/'

    @classmethod
    def setUpTestData(cls):
        cls.shop = Shop.objects.create(name='本店')
        cls.other_shop = Shop.objects.create(name='分店')
        cls.manager = cls.create_user('manager', cls.shop, UserRole.MANAGER)
        cls.other_manager = cls.create_user('other_manager', cls.other_shop, UserRole.MANAGER)
        cls.staff = cls.create_user('staff', cls.shop, UserRole.STAFF)
        cls.no_profile = get_user_model().objects.create_user('no_profile', is_superuser=True, is_staff=True)
        cls.unknown_role = cls.create_user('unknown_role', cls.shop, 'OTHER')

    @staticmethod
    def create_user(username, shop, role):
        user = get_user_model().objects.create_user(username)
        UserProfile.objects.create(user=user, shop=shop, role=role)
        return user

    def authenticate(self, user, *, expired=False):
        token = AccessToken.for_user(user)
        if expired:
            token.set_exp(from_time=timezone.now(), lifetime=-timedelta(minutes=5))
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')

    @staticmethod
    def public_url(shop_id):
        return f'/api/public/shops/{shop_id}/booking-notice/'

    def put_content(self, content, url=None):
        return self.client.put(url or self.admin_url, {'content': content}, format='json')

    def test_public_default_preserves_the_four_cards_and_ignores_expired_jwt(self):
        url = self.public_url(self.shop.pk)
        with self.assertNumQueries(1):
            anonymous = self.client.get(url)
        self.assertEqual(anonymous.status_code, status.HTTP_200_OK)
        self.assertEqual(anonymous['Cache-Control'], 'no-store')
        self.assertEqual(set(anonymous.json()), {'content'})
        content = anonymous.json()['content']
        self.assertEqual(content['title'], '〻 美甲掏耳 預約注意事項')
        cards = content['sections']
        self.assertEqual([(card['title'], card['tone']) for card in cards], [
            ('晚間加班時段說明', 'accent'), ('預約變更相關', 'accent'),
            ('攜伴小提醒', 'neutral'), ('攜帶外食', 'neutral'),
        ])
        self.assertEqual([block['type'] for block in cards[0]['blocks']], ['paragraph', 'list', 'callout'])
        self.assertEqual([len(cards[0]['blocks'][1]['items']), len(cards[1]['blocks'][1]['items'])], [2, 4])
        self.assertIn({'text': '提前 2–3 天', 'style': 'underline'}, cards[1]['blocks'][1]['items'][1])
        self.assertIn({'text': '最多 1 位', 'style': 'strong'}, cards[2]['blocks'][0]['segments'])
        self.authenticate(self.staff, expired=True)
        expired = self.client.get(url)
        self.assertEqual(expired.status_code, status.HTTP_200_OK)
        self.assertEqual(expired.json(), anonymous.json())
        self.assertEqual(expired['Cache-Control'], 'no-store')
        self.assertFalse(BookingNotice.objects.exists())

    def test_unknown_shop_returns_stable_error_and_no_store(self):
        for shop_id in (self.other_shop.pk + 100, 0, 2**63):
            with self.subTest(shop_id=shop_id):
                response = self.client.get(self.public_url(shop_id))
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
                self.assertEqual(response.json(), {'detail': '找不到指定的店家。', 'code': 'shop_not_found'})
                self.assertEqual(response['Cache-Control'], 'no-store')

    def test_admin_requires_an_authenticated_shop_manager_for_every_method(self):
        for user in (None, self.staff, self.no_profile, self.unknown_role):
            if user is not None:
                self.authenticate(user)
            expected = status.HTTP_401_UNAUTHORIZED if user is None else status.HTTP_403_FORBIDDEN
            for method in ('get', 'put', 'delete'):
                with self.subTest(user=user, method=method):
                    response = getattr(self.client, method)(self.admin_url)
                    self.assertEqual(response.status_code, expected)
                    self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertFalse(BookingNotice.objects.exists())

    def test_admin_upserts_and_resets_only_profile_shop(self):
        self.authenticate(self.manager)
        spoofed_url = f'{self.admin_url}?shop_id={self.other_shop.pk}'
        initial = self.client.get(spoofed_url)
        self.assertEqual(initial.status_code, status.HTTP_200_OK)
        self.assertEqual(initial['Cache-Control'], 'private, no-store')
        default = initial.json()
        self.assertEqual(set(default), {'content', 'default_content', 'is_customized', 'updated_at', 'limits'})
        self.assertEqual(default['content'], default['default_content'])
        self.assertFalse(default['is_customized'])
        self.assertIsNone(default['updated_at'])
        self.assertEqual(default['limits'], {
            'max_length': 2000, 'max_title_length': 40, 'max_sections': 6, 'max_blocks': 8, 'max_list_items': 8,
        })

        shop_content = notice_content('本店文案')
        for content in (notice_content('舊版'), shop_content):
            saved = self.put_content(content, spoofed_url)
            self.assertEqual(saved.status_code, status.HTTP_200_OK)
            self.assertEqual(saved['Cache-Control'], 'private, no-store')
            self.assertEqual(saved.json()['content'], content)
            self.assertEqual(saved.json()['default_content'], default['default_content'])
            self.assertTrue(saved.json()['is_customized'])
            self.assertIsNotNone(saved.json()['updated_at'])
        notice = BookingNotice.objects.get()
        self.assertEqual((notice.shop_id, notice.updated_by_id), (self.shop.pk, self.manager.pk))
        self.assertEqual(self.client.get(spoofed_url).json(), saved.json())

        self.authenticate(self.other_manager)
        self.assertEqual(self.client.get(self.admin_url).json(), default)
        other_content = notice_content('分店文案')
        self.assertEqual(self.put_content(other_content).status_code, status.HTTP_200_OK)
        self.client.credentials()
        for shop, content in ((self.shop, shop_content), (self.other_shop, other_content)):
            public = self.client.get(self.public_url(shop.pk))
            self.assertEqual(public.json(), {'content': content})
            self.assertEqual(public['Cache-Control'], 'no-store')

        self.authenticate(self.manager)
        for _ in range(2):
            reset = self.client.delete(spoofed_url)
            self.assertEqual(reset.status_code, status.HTTP_204_NO_CONTENT)
            self.assertEqual(reset.content, b'')
            self.assertEqual(reset['Cache-Control'], 'private, no-store')
        self.assertEqual(self.client.get(self.admin_url).json(), default)
        self.assertEqual(self.client.get(self.public_url(self.shop.pk)).json(), {'content': default['content']})
        self.assertEqual(BookingNotice.objects.get().content, other_content)

    def test_admin_rejects_forged_top_level_fields(self):
        self.authenticate(self.manager)
        response = self.client.put(self.admin_url, {
            'content': notice_content(), 'shop_id': self.other_shop.pk, 'updated_by': self.other_manager.pk,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(set(response.json()), {'shop_id', 'updated_by'})
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertFalse(BookingNotice.objects.exists())

    def test_default_round_trips_and_text_keeps_literal_characters_and_normalized_newlines(self):
        self.authenticate(self.manager)
        default = self.client.get(self.admin_url).json()['default_content']
        response = self.put_content(default)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()['content'], default)
        literal = '  字面文字 <b>💅</b>\r\n第二行\r第三行  '
        response = self.put_content(notice_content(literal))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()['content'], notice_content('  字面文字 <b>💅</b>\n第二行\n第三行  '))

    def test_total_code_point_limit_counts_titles_and_normalized_newlines(self):
        self.authenticate(self.manager)
        text = '💅' * 1995 + '\r\n'
        accepted = self.put_content(notice_content(text))
        self.assertEqual(accepted.status_code, status.HTTP_200_OK)
        self.assertEqual(accepted.json()['content'], notice_content(text[:-2] + '\n'))
        rejected = self.put_content(notice_content('💅' + text))
        self.assertEqual(rejected.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('content', rejected.json())
        self.assertEqual(BookingNotice.objects.get().content, accepted.json()['content'])

    def test_structure_size_boundaries(self):
        self.authenticate(self.manager)
        content = notice_content()
        content['title'] = '💅' * 40
        section = content['sections'][0]
        section['title'] = '💅' * 40
        item = [{'text': '提醒', 'style': 'strong'}]
        section['blocks'] = [{'type': 'list', 'items': [item] * 8}] * 8
        content['sections'] = [section] * 6
        accepted = self.put_content(content)
        self.assertEqual(accepted.status_code, status.HTTP_200_OK)

        for key, value in (('title', '💅' * 41), ('sections', []), ('sections', [section] * 7)):
            with self.subTest(key=key, value_count=len(value)):
                response = self.put_content({**content, key: value})
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(key, response.json()['content'])

        for blocks in ([], section['blocks'][:1] * 9, [{'type': 'list', 'items': [item] * 9}],
                       [{'type': 'list', 'items': []}], [{'type': 'list', 'items': [[]]}]):
            with self.subTest(blocks=blocks):
                response = self.put_content({**content, 'sections': [{**section, 'blocks': blocks}]})
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('sections', response.json()['content'])

    def test_text_and_nested_values_are_strictly_validated(self):
        self.authenticate(self.manager)
        content = notice_content()
        section = content['sections'][0]
        for title in (' ', '兩\r\n行', '尾端換行\n', '兩\u2028行', '含\x00字元', 12, None):
            with self.subTest(title=title):
                for candidate in ({**content, 'title': title},
                                  {**content, 'sections': [{**section, 'title': title}]}):
                    response = self.put_content(candidate)
                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                    self.assertIn('content', response.json())

        for value in ('\t\n\u3000', '含\x00字元', '\ud800', 42, False, None):
            with self.subTest(text=value):
                response = self.client.put(
                    self.admin_url, json.dumps({'content': notice_content(value)}), content_type='application/json',
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('sections', response.json()['content'])

        cases = (
            ('content', {'unknown': '值'}), ('section', {'tone': '任意色'}), ('section', {'tag': 'div'}),
            ('block', {'type': 'html'}), ('block', {'items': []}), ('segment', {'style': 'color:red'}),
            ('segment', {'html': '內文'}),
        )
        for target, fields in cases:
            with self.subTest(target=target, fields=fields):
                candidate = deepcopy(content)
                card = candidate['sections'][0]
                block = card['blocks'][0]
                nodes = {'content': candidate, 'section': card, 'block': block, 'segment': block['segments'][0]}
                nodes[target].update(fields)
                response = self.put_content(candidate)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('content', response.json())
        self.assertFalse(BookingNotice.objects.exists())
