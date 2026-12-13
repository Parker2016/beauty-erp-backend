from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from django.db import IntegrityError, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, override_settings
from django.utils.dateparse import parse_datetime

from booking.models import Appointment
from booking.services import build_dashboard_period


@override_settings(MIGRATION_MODULES={})
class BookingMigrationTests(SimpleTestCase):
    db_alias = 'booking_migration_test'

    def setUp(self):
        super().setUp()
        # Start with an empty database so tests can reach historical states before irreversible operations.
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        connections.databases[self.db_alias] = {
            **connections['default'].settings_dict,
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': str(Path(directory.name) / 'migrations.sqlite3'),
            'OPTIONS': {},
        }
        self.addCleanup(connections.databases.pop, self.db_alias)
        self.db = connections[self.db_alias]
        self.addCleanup(connections.__delitem__, self.db_alias)
        self.addCleanup(self.db.close)

    def migrate(self, name):
        target = [('booking', name)]
        executor = MigrationExecutor(self.db)
        executor.migrate(target)
        return executor.loader.project_state(target).apps

    def test_migration_defaults_historical_services_and_addons_to_zero(self):
        apps = self.migrate('0014_appointment_payment_method')
        shop = apps.get_model('booking', 'Shop').objects.using(self.db_alias).create(name='Historical shop')
        items = apps.get_model('booking', 'ServiceItem').objects.using(self.db_alias)
        items.create(shop=shop, name='Historical service', price=1000, duration_minutes=60)
        items.create(shop=shop, name='Historical addon', price=200, duration_minutes=30,
                     is_addon=True, category='ADDON')

        apps = self.migrate('0015_serviceitem_sort_order')
        current = apps.get_model('booking', 'ServiceItem').objects.using(self.db_alias)
        self.assertEqual(list(current.order_by('pk').values_list('is_addon', 'sort_order')), [(False, 0), (True, 0)])

    def test_completed_appointments_keep_historical_revenue_after_both_migrations(self):
        apps = self.migrate('0015_serviceitem_sort_order')
        shop = apps.get_model('booking', 'Shop').objects.using(self.db_alias).create(name='Historical shop')
        provider = apps.get_model('booking', 'Provider').objects.using(self.db_alias).create(shop=shop, name='Stylist')
        customer = apps.get_model('booking', 'Customer').objects.using(self.db_alias).create(shop=shop, name='Guest')
        appointments = apps.get_model('booking', 'Appointment').objects.using(self.db_alias)
        start = parse_datetime('2025-04-15T10:00:00+08:00')
        end = parse_datetime('2025-04-15T11:00:00+08:00')
        updated = parse_datetime('2025-04-13T20:30:00+08:00')
        for state, amount in (('COMPLETED', 1800), ('CONFIRMED', 1200), ('PENDING', 900), ('CANCELLED', 400)):
            appointments.create(
                shop=shop, provider=provider, customer=customer, status=state, final_price=amount,
                payment_method='TRANSFER', start_time=start, end_time=end,
            )
        appointments.update(updated_at=updated)
        preserved_fields = ('id', 'final_price', 'payment_method', 'start_time', 'end_time', 'updated_at')
        before = list(appointments.order_by('pk').values_list(*preserved_fields))

        apps = self.migrate('0016_convert_completed_appointments')
        converted = apps.get_model('booking', 'Appointment').objects.using(self.db_alias)
        self.assertEqual(list(converted.order_by('pk').values_list('status', flat=True)),
                         ['CONFIRMED', 'CONFIRMED', 'PENDING', 'CANCELLED'])
        self.assertEqual(list(converted.order_by('pk').values_list(*preserved_fields)), before)

        self.migrate('0017_restrict_appointment_status')
        current = Appointment.objects.using(self.db_alias)
        self.assertEqual(list(current.order_by('pk').values_list(*preserved_fields)), before)
        self.assertEqual(list(current.order_by('pk').values_list('status', flat=True)),
                         ['CONFIRMED', 'CONFIRMED', 'PENDING', 'CANCELLED'])
        with self.assertRaises(IntegrityError), transaction.atomic(using=self.db_alias):
            current.filter(pk=before[0][0]).update(status='COMPLETED')
        day = date(2025, 4, 15)
        period = build_dashboard_period(current, day.replace(day=1), day.replace(day=30))
        self.assertEqual(period['revenue'], {
            'total': 3000, 'by_payment_method': {'CASH': 0, 'TRANSFER': 3000, 'UNCLASSIFIED': 0},
            'by_service_category': {'NAIL': 3000, 'EAR': 0},
        })
        self.assertEqual(current.get_dashboard_stats(day)['revenue'], {'today': 3000, 'week': 3000, 'month': 3000})

    def test_0018_adds_an_independent_schedule_block_table_with_constraints_and_indexes(self):
        apps = self.migrate('0017_restrict_appointment_status')
        shop = apps.get_model('booking', 'Shop').objects.using(self.db_alias).create(name='Historical shop')
        provider = apps.get_model('booking', 'Provider').objects.using(self.db_alias).create(shop=shop, name='Stylist')
        customer = apps.get_model('booking', 'Customer').objects.using(self.db_alias).create(shop=shop, name='Guest')
        start = parse_datetime('2025-04-15T10:00:00+08:00')
        end = parse_datetime('2025-04-15T11:00:00+08:00')
        appointment = apps.get_model('booking', 'Appointment').objects.using(self.db_alias).create(
            shop=shop, provider=provider, customer=customer, status='CONFIRMED', final_price=1200,
            start_time=start, end_time=end,
        )

        apps = self.migrate('0018_schedule_block')
        model = apps.get_model('booking', 'ScheduleBlock')
        blocks = model.objects.using(self.db_alias)
        self.assertFalse(blocks.exists())
        data = {'shop_id': shop.pk, 'provider_id': provider.pk, 'title': '個人行程', 'start_time': start}
        with self.assertRaises(IntegrityError), transaction.atomic(using=self.db_alias):
            blocks.create(**data, end_time=start)
        self.assertEqual(blocks.create(**data, end_time=end).memo, '')
        self.assertEqual(list(Appointment.objects.using(self.db_alias).values_list('pk', 'final_price', 'status')),
                         [(appointment.pk, 1200, 'CONFIRMED')])
        with self.db.cursor() as cursor:
            constraints = self.db.introspection.get_constraints(cursor, model._meta.db_table)
        self.assertTrue(constraints['schedule_block_end_after_start']['check'])
        indexes = {tuple(index['columns']) for index in constraints.values() if index['index']}
        self.assertIn(('shop_id', 'provider_id', 'start_time'), indexes)
        self.assertIn(('shop_id', 'start_time'), indexes)

    def test_0019_adds_reply_templates_without_changing_existing_shops_or_schedule_blocks(self):
        apps = self.migrate('0018_schedule_block')
        shops = apps.get_model('booking', 'Shop').objects.using(self.db_alias)
        shop = shops.create(name='Historical shop')
        other_shop = shops.create(name='Other shop')
        provider = apps.get_model('booking', 'Provider').objects.using(self.db_alias).create(
            shop=shop, name='Stylist',
        )
        editor = apps.get_model('auth', 'User').objects.using(self.db_alias).create(username='Editor')
        block = apps.get_model('booking', 'ScheduleBlock').objects.using(self.db_alias).create(
            shop=shop, provider=provider, created_by=editor, title='Existing block',
            start_time=parse_datetime('2030-02-15T10:00:00+08:00'),
            end_time=parse_datetime('2030-02-15T11:00:00+08:00'),
        )

        apps = self.migrate('0019_reply_template')
        templates = apps.get_model('booking', 'ReplyTemplate').objects.using(self.db_alias)
        self.assertFalse(templates.exists())
        self.assertEqual(apps.get_model('booking', 'Shop').objects.using(self.db_alias).count(), 2)
        self.assertEqual(
            apps.get_model('booking', 'ScheduleBlock').objects.using(self.db_alias).get(pk=block.pk).title,
            block.title,
        )

        data = {'template_key': 'appointment_confirmation', 'content': '回覆範本'}
        template = templates.create(shop_id=shop.pk, updated_by_id=editor.pk, **data)
        templates.create(shop_id=other_shop.pk, **data)
        with self.assertRaises(IntegrityError), transaction.atomic(using=self.db_alias):
            templates.create(shop_id=shop.pk, **data)

        apps.get_model('auth', 'User').objects.using(self.db_alias).filter(pk=editor.pk).delete()
        template.refresh_from_db()
        self.assertIsNone(template.updated_by_id)
        apps.get_model('booking', 'Shop').objects.using(self.db_alias).filter(pk=shop.pk).delete()
        self.assertEqual(list(templates.values_list('shop_id', flat=True)), [other_shop.pk])

    def test_0020_adds_booking_notices_and_preserves_existing_booking_data(self):
        apps = self.migrate('0019_reply_template')
        shops = apps.get_model('booking', 'Shop').objects.using(self.db_alias)
        shop = shops.create(name='Historical shop')
        other_shop = shops.create(name='Other shop')
        editor = apps.get_model('auth', 'User').objects.using(self.db_alias).create(username='Editor')
        provider = apps.get_model('booking', 'Provider').objects.using(self.db_alias).create(shop=shop, name='Stylist')
        customer = apps.get_model('booking', 'Customer').objects.using(self.db_alias).create(shop=shop, name='Guest')
        appointment = apps.get_model('booking', 'Appointment').objects.using(self.db_alias).create(
            shop=shop, provider=provider, customer=customer, status='CONFIRMED', final_price=1200,
            start_time=parse_datetime('2030-02-15T10:00:00+08:00'), end_time=parse_datetime('2030-02-15T11:00:00+08:00'),
        )
        template = apps.get_model('booking', 'ReplyTemplate').objects.using(self.db_alias).create(
            shop=shop, template_key='appointment_confirmation', content='Existing template', updated_by=editor,
        )

        apps = self.migrate('0020_booking_notice')
        notices = apps.get_model('booking', 'BookingNotice').objects.using(self.db_alias)
        self.assertFalse(notices.exists())
        shops = apps.get_model('booking', 'Shop').objects.using(self.db_alias)
        self.assertEqual(list(shops.order_by('pk').values_list('pk', 'name')),
                         [(shop.pk, 'Historical shop'), (other_shop.pk, 'Other shop')])
        preserved_appointment = apps.get_model('booking', 'Appointment').objects.using(self.db_alias).get(pk=appointment.pk)
        self.assertEqual((preserved_appointment.shop_id, preserved_appointment.final_price), (shop.pk, 1200))
        preserved_template = apps.get_model('booking', 'ReplyTemplate').objects.using(self.db_alias).get(pk=template.pk)
        self.assertEqual((preserved_template.shop_id, preserved_template.content, preserved_template.updated_by_id),
                         (shop.pk, 'Existing template', editor.pk))

        content = {'title': '注意事項', 'sections': []}
        notice = notices.create(shop_id=shop.pk, content=content, updated_by_id=editor.pk)
        self.assertEqual(notices.get(pk=notice.pk).content, content)
        self.assertIsNotNone(notice.updated_at)
        notices.create(shop_id=other_shop.pk, content=content)
        with self.assertRaises(IntegrityError), transaction.atomic(using=self.db_alias):
            notices.create(shop_id=shop.pk, content=content)

        apps.get_model('auth', 'User').objects.using(self.db_alias).filter(pk=editor.pk).delete()
        notice.refresh_from_db()
        self.assertIsNone(notice.updated_by_id)
        shops.filter(pk=other_shop.pk).delete()
        self.assertEqual(list(notices.values_list('shop_id', flat=True)), [shop.pk])
