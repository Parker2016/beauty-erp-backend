from django.db import migrations


def convert_completed_appointments(apps, schema_editor):
    appointment = apps.get_model('booking', 'Appointment')
    appointment.objects.using(schema_editor.connection.alias).filter(
        status='COMPLETED',
    ).update(status='CONFIRMED')


class Migration(migrations.Migration):

    dependencies = [
        ('booking', '0015_serviceitem_sort_order'),
    ]

    operations = [
        migrations.RunPython(convert_completed_appointments),
    ]
