from unittest import skipIf
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import Permission, User
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import UserProfile, UserRole
from booking.models import ServiceItem, Shop
from booking.serializers import AdminServiceItemSerializer
from booking.test_contracts import BookingFixtures


class ServiceOrderingTests(BookingFixtures, APITestCase):
    services_path = '/api/admin/services/'
    reorder_path = '/api/admin/services/reorder/'

    def make_service(self, name, *, shop=None, **fields):
        return ServiceItem.objects.create(
            shop=shop or self.shop, name=name, duration_minutes=30, price=200, **fields,
        )

    def test_public_and_admin_lists_sort_by_order_then_id(self):
        ServiceItem.objects.filter(pk=self.service.pk).update(sort_order=5)
        tied = self.make_service('Tied', category='EAR')
        tied.providers.add(self.provider)
        unassigned = self.make_service('Unassigned')
        other_shop = Shop.objects.create(name='Other shop')
        foreign = self.make_service('Foreign', shop=other_shop)
        foreign.providers.add(self.provider)

        response = self.client.get(f'/api/providers/{self.provider.pk}/services/', {'shop_id': self.shop.pk})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([(item['id'], item['sort_order']) for item in response.json()], [
            (self.addon.pk, 0), (tied.pk, 0), (self.service.pk, 5),
        ])

        self.authenticate()
        response = self.client.get(self.services_path)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([(item['id'], item['sort_order']) for item in response.json()], [
            (self.addon.pk, 0), (tied.pk, 0), (unassigned.pk, 0), (self.service.pk, 5),
        ])
        detail = self.client.get(f'{self.services_path}{self.service.pk}/')
        self.assertEqual(detail.json()['sort_order'], 5)

    def test_single_writes_default_to_zero_and_omission_keeps_current_order(self):
        self.authenticate()
        payload = {'name': 'New service', 'price': 200, 'duration_minutes': 30, 'provider_ids': [self.provider.pk]}
        created = self.client.post(self.services_path, payload, format='json')
        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.data)
        self.assertEqual(created.json()['sort_order'], 0)
        path = f"{self.services_path}{created.json()['id']}/"
        updated = self.client.patch(path, {'sort_order': 10}, format='json')
        self.assertEqual(updated.status_code, status.HTTP_200_OK, updated.data)
        self.assertEqual(updated.json()['sort_order'], 10)
        for method, data in (('put', payload), ('patch', {'price': 500})):
            with self.subTest(method=method):
                updated = getattr(self.client, method)(path, data, format='json')
                self.assertEqual(updated.status_code, status.HTTP_200_OK, updated.data)
                self.assertEqual(updated.json()['sort_order'], 10)

    def test_stale_single_edit_does_not_overwrite_a_newer_sort_order(self):
        self.authenticate()
        update = AdminServiceItemSerializer.update

        def adjust_order_before_edit(serializer, instance, validated_data):
            ServiceItem.objects.filter(pk=instance.pk).update(sort_order=7)
            return update(serializer, instance, validated_data)

        with patch.object(AdminServiceItemSerializer, 'update', new=adjust_order_before_edit):
            updated = self.client.patch(f'{self.services_path}{self.service.pk}/', {'name': 'Edited'}, format='json')
        self.assertEqual(updated.status_code, status.HTTP_200_OK, updated.data)
        self.assertEqual(updated.json()['sort_order'], 7)
        self.service.refresh_from_db()
        self.assertEqual(self.service.sort_order, 7)
        self.assertEqual(self.service.name, 'Edited')

    def test_manager_can_bulk_reorder_only_the_requested_items(self):
        untouched = self.make_service('Untouched', sort_order=3)
        self.authenticate()
        response = self.client.post(self.reorder_path, {'items': [
            {'id': self.service.pk, 'sort_order': 2147483647}, {'id': self.addon.pk, 'sort_order': 1},
        ]}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.json(), {'items': [
            {'id': self.addon.pk, 'sort_order': 1}, {'id': self.service.pk, 'sort_order': 2147483647},
        ]})
        ordered = list(ServiceItem.objects.order_by('sort_order', 'id').values_list('pk', 'sort_order'))
        self.assertEqual(ordered, [(self.addon.pk, 1), (untouched.pk, 3), (self.service.pk, 2147483647)])
        self.assertTrue(self.provider.provided_services.filter(pk=self.service.pk).exists())

    def test_reorder_rejects_unauthorized_users_and_foreign_or_missing_items(self):
        staff = User.objects.create_user('staff')
        UserProfile.objects.filter(user=self.user).update(provider=None)
        UserProfile.objects.create(user=staff, shop=self.shop, provider=self.provider, role=UserRole.STAFF)
        superuser = User.objects.create_superuser('administrator', password=self.password)
        payload = {'items': [{'id': self.service.pk, 'sort_order': 10}]}
        self.assertEqual(self.client.post(self.reorder_path, payload, format='json').status_code,
                         status.HTTP_401_UNAUTHORIZED)
        for user in (staff, superuser):
            self.client.force_authenticate(user=user)
            self.assertEqual(self.client.post(self.reorder_path, payload, format='json').status_code,
                             status.HTTP_403_FORBIDDEN)
        self.client.force_authenticate(user=self.user)
        foreign = self.make_service('Foreign', shop=Shop.objects.create(name='Other shop'))
        for pk in (foreign.pk, foreign.pk + 100):
            with self.subTest(pk=pk):
                response = self.client.post(self.reorder_path, {'items': [
                    *payload['items'], {'id': pk, 'sort_order': 20},
                ]}, format='json')
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.service.refresh_from_db()
        foreign.refresh_from_db()
        self.assertEqual((self.service.sort_order, foreign.sort_order), (0, 0))

    def test_reorder_rejects_duplicate_ids_and_invalid_fields(self):
        self.authenticate()
        row = {'id': self.service.pk, 'sort_order': 5}
        payloads = [{}, {'items': []}, {'items': row}, {'items': [row, row]}, {'items': [{'id': self.service.pk}]}]
        payloads.extend({'items': [row, {**row, 'id': value}]} for value in (0, -1, '2', 2.5, True, None))
        payloads.extend({'items': [row, {'id': self.addon.pk, 'sort_order': value}]}
                        for value in (-1, 2147483648, '2', 2.5, True, None))
        for payload in payloads:
            with self.subTest(payload=payload):
                response = self.client.post(self.reorder_path, payload, format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(list(ServiceItem.objects.values_list('sort_order', flat=True)), [0, 0])

    def test_reorder_rolls_back_if_the_bulk_write_raises(self):
        self.authenticate()
        bulk_update = ServiceItem.objects.bulk_update

        def fail_after_write(items, fields):
            bulk_update(items, fields)
            self.assertEqual(fields, ['sort_order'])
            self.assertEqual(set(ServiceItem.objects.values_list('sort_order', flat=True)), {10, 20})
            raise RuntimeError('Bulk update failed')

        with patch.object(ServiceItem.objects, 'bulk_update', side_effect=fail_after_write):
            with self.assertRaisesMessage(RuntimeError, 'Bulk update failed'):
                self.client.post(self.reorder_path, {'items': [
                    {'id': self.service.pk, 'sort_order': 10}, {'id': self.addon.pk, 'sort_order': 20},
                ]}, format='json')
        self.assertEqual(list(ServiceItem.objects.values_list('sort_order', flat=True)), [0, 0])

    def test_django_admin_limits_store_managers_and_allows_superusers(self):
        foreign = self.make_service('Foreign', shop=Shop.objects.create(name='Other shop'))
        path = reverse('admin:booking_serviceitem_changelist')
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        change_permission = Permission.objects.get(content_type__app_label='booking', codename='change_serviceitem')
        self.user.user_permissions.add(change_permission)
        self.client.force_login(self.user)

        page = self.client.get(path)
        self.assertEqual(page.status_code, status.HTTP_200_OK)
        self.assertEqual(list(page.context['cl'].queryset.values_list('pk', flat=True)), [self.service.pk, self.addon.pk])
        self.assertEqual(page.context['cl'].list_editable, ('sort_order',))
        data = {'_save': 'Save', 'form-TOTAL_FORMS': 1, 'form-INITIAL_FORMS': 1,
                'form-0-id': self.addon.pk, 'form-0-sort_order': 4}
        self.assertEqual(self.client.post(path, data).status_code, status.HTTP_302_FOUND)
        self.addon.refresh_from_db()
        self.assertEqual(self.addon.sort_order, 4)

        forged = {**data, 'form-TOTAL_FORMS': 2, 'form-INITIAL_FORMS': 2, 'form-0-sort_order': 5,
                  'form-1-id': foreign.pk, 'form-1-sort_order': 8}
        self.assertEqual(self.client.post(path, forged).status_code, status.HTTP_403_FORBIDDEN)
        self.addon.refresh_from_db()
        foreign.refresh_from_db()
        self.assertEqual((self.addon.sort_order, foreign.sort_order), (4, 0))

        staff = User.objects.create_user('django-staff', is_staff=True)
        UserProfile.objects.create(user=staff, shop=self.shop, role=UserRole.STAFF)
        staff.user_permissions.add(change_permission)
        self.client.force_login(staff)
        self.assertEqual(self.client.post(path, data).status_code, status.HTTP_403_FORBIDDEN)

        superuser = User.objects.create_superuser('admin-superuser', password=self.password)
        self.client.force_login(superuser)
        self.assertEqual(self.client.post(path, {**data, 'form-0-id': foreign.pk, 'form-0-sort_order': 8}).status_code,
                         status.HTTP_302_FOUND)
        foreign.refresh_from_db()
        self.assertEqual(foreign.sort_order, 8)


@skipIf(settings.MIGRATION_MODULES.get('booking', 'booking.migrations') is None, 'Requires Django migrations')
class ServiceSortOrderMigrationTests(TransactionTestCase):
    def test_migration_defaults_historical_services_and_addons_to_zero(self):
        before = [('booking', '0014_appointment_payment_method')]
        after = [('booking', '0015_serviceitem_sort_order')]
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        try:
            executor.migrate(before)
            apps = executor.loader.project_state(before).apps
            shop = apps.get_model('booking', 'Shop').objects.create(name='Historical shop')
            items = apps.get_model('booking', 'ServiceItem').objects
            main = items.create(shop=shop, name='Historical service', price=1000, duration_minutes=60)
            addon = items.create(shop=shop, name='Historical addon', price=200, duration_minutes=30,
                                 is_addon=True, category='ADDON')
            executor = MigrationExecutor(connection)
            executor.migrate(after)
            current = executor.loader.project_state(after).apps.get_model('booking', 'ServiceItem')
            self.assertEqual(list(current.objects.filter(pk__in=[main.pk, addon.pk]).order_by('pk')
                                  .values_list('is_addon', 'sort_order')), [(False, 0), (True, 0)])
        finally:
            MigrationExecutor(connection).migrate(latest)
