from datetime import date, datetime
from itertools import chain
from typing import Iterable, Optional, Sequence

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404

from .availability import (
    OCCUPIED_STATUSES, occupied_appointments, service_duration, services_in_shop,
    validate_bookable_window,
)
from .managers import AppointmentQuerySet, REVENUE_STATUSES
from .models import Appointment, Customer, Provider, ServiceItem, ServiceRecord


SLOT_CONFLICT_MESSAGE = '手腳太慢啦！這個時段剛剛被其他人預約了。'


def _ear_revenue(appointment: Appointment, amount: int) -> int:
    ear_prices = []
    nail_prices = []
    for item in chain(appointment.services.all(), appointment.addons.all()):
        prices = ear_prices if item.category == 'EAR' else nail_prices
        prices.append(max(0, int(item.price)))
    if not ear_prices:
        return 0
    if not nail_prices:
        return amount

    ear_weight, nail_weight = sum(ear_prices), sum(nail_prices)
    if not (ear_weight or nail_weight):
        ear_weight, nail_weight = len(ear_prices), len(nail_prices)
    total_weight = ear_weight + nail_weight
    # 以整數運算對絕對值四捨五入；負金額採相同的分攤比例。
    rounded = (2 * abs(amount) * ear_weight + total_weight) // (2 * total_weight)
    return -rounded if amount < 0 else rounded


def build_dashboard_period(appointments: AppointmentQuerySet, start: date, end: date) -> dict:
    payment_revenue = dict.fromkeys(Appointment.PaymentMethod.values, 0)
    payment_revenue['UNCLASSIFIED'] = 0
    service_revenue = {'NAIL': 0, 'EAR': 0}
    counts = {'total': 0, 'confirmed': 0, 'pending': 0}
    total = 0

    for appointment in appointments.in_date_range(start, end).prefetch_related('services', 'addons'):
        counts['total'] += 1
        if appointment.status in ('CONFIRMED', 'PENDING'):
            counts[appointment.status.lower()] += 1
        if appointment.status not in REVENUE_STATUSES or not appointment.final_price:
            continue

        amount = appointment.final_price
        total += amount
        method = appointment.payment_method
        if method not in payment_revenue:
            method = 'UNCLASSIFIED'
        payment_revenue[method] += amount
        ear_amount = _ear_revenue(appointment, amount)
        service_revenue['EAR'] += ear_amount
        service_revenue['NAIL'] += amount - ear_amount

    return {
        'start_date': start.isoformat(),
        'end_date': end.isoformat(),
        'revenue': {
            'total': total,
            'by_payment_method': payment_revenue,
            'by_service_category': service_revenue,
        },
        'counts': counts,
    }


def _lock_providers(*provider_ids: int, shop_id: Optional[int] = None) -> dict[int, Provider]:
    providers = Provider.objects.select_for_update().filter(pk__in=provider_ids)
    if shop_id is not None:
        providers = providers.filter(shop_id=shop_id)
    providers = providers.order_by('pk')
    return {provider.pk: provider for provider in providers}


def _get_appointment_for_update(
    appointment_id: int, *, shop_id: Optional[int] = None, provider_id: Optional[int] = None,
) -> Appointment:
    appointments = Appointment.objects.select_for_update()
    if shop_id is not None:
        appointments = appointments.filter(shop_id=shop_id)
    if provider_id is not None:
        appointments = appointments.filter(provider_id=provider_id)
    return get_object_or_404(appointments, pk=appointment_id)


def _check_overlap(
    provider_id: int, start_time: datetime, end_time: datetime, status: str,
    *, appointment_id: Optional[int] = None,
) -> None:
    if status not in OCCUPIED_STATUSES:
        return
    occupied = occupied_appointments(provider_id, start_time, end_time)
    if appointment_id is not None:
        occupied = occupied.exclude(pk=appointment_id)
    if occupied.exists():
        raise ValidationError({'start_time': SLOT_CONFLICT_MESSAGE})


def _end_time(start_time: datetime, services: Iterable[ServiceItem], addons: Iterable[ServiceItem]) -> datetime:
    return start_time + service_duration(services, addons)


def _booking_items(data: dict, shop_id: int, *, protect_shop: bool) -> dict:
    items = {}
    shop_services = services_in_shop(shop_id)
    if protect_shop:
        requested_ids = set(data.get('service_ids', [])) | set(data.get('addon_ids', []))
        if shop_services.filter(pk__in=requested_ids).count() != len(requested_ids):
            raise Http404

    if 'service_ids' in data:
        service_ids = data['service_ids']
        if not service_ids:
            raise ValidationError({'service_ids': '請至少選擇一項主服務項目。'})
        services = list(shop_services.filter(pk__in=service_ids, is_addon=False))
        if len(services) != len(service_ids):
            raise ValidationError({'service_ids': '部分主服務項目不存在或為加購品項。'})
        items['services'] = services
    if 'addon_ids' in data:
        addon_ids = data['addon_ids']
        addons = list(shop_services.filter(pk__in=addon_ids, is_addon=True))
        if len(addons) != len(addon_ids):
            raise ValidationError({'addon_ids': '部分加購項目不存在或非合法加購品項。'})
        items['addons'] = addons
    return items


def _save_customer(shop_id: int, data: dict) -> Customer:
    line_uid = data['line_uid']
    phone = data.get('customer_phone', '').strip() or None
    fields = {'line_uid': line_uid, 'name': data.get('customer_name', '').strip() or 'LINE 貴賓'}
    display_name = data.get('line_display_name', '').strip()
    email = data.get('customer_email', '').strip()
    if display_name:
        fields['line_display_name'] = display_name
    if email:
        fields['email'] = email
    if phone:
        fields['phone'] = phone

    customers = Customer.objects.select_for_update().filter(shop_id=shop_id)
    customer = customers.filter(line_uid=line_uid).first()
    if customer is None and phone:
        customer = customers.filter(phone=phone).first()
    if customer is None:
        customer, created = customers.get_or_create(
            shop_id=shop_id, line_uid=line_uid,
            defaults={'line_display_name': None, 'email': None, **fields},
        )
        if created:
            return customer

    for field, value in fields.items():
        setattr(customer, field, value)
    customer.save(update_fields=list(fields))
    return customer


def _estimate_price(services: Sequence[ServiceItem], addons: Sequence[ServiceItem]) -> Optional[int]:
    if any(item.price_type == 'QUOTE' for item in services):
        return None
    return int(sum(item.price for item in services) + sum(item.price for item in addons))


def _set_items(appointment: Appointment, items: dict) -> None:
    for relation, selected in items.items():
        getattr(appointment, relation).set(selected)


@transaction.atomic
def create_booking(data: dict) -> Appointment:
    provider = _lock_providers(data['provider_id']).get(data['provider_id'])
    if provider is None:
        raise ValidationError({'provider_id': '傳入的美甲師 ID 不存在。'})
    items = _booking_items(data, provider.shop_id, protect_shop=False)
    services = items['services']
    addons = items.get('addons', [])
    start_time = data['start_time']
    end_time = _end_time(start_time, services, addons)
    validate_bookable_window(provider, start_time, end_time)
    _check_overlap(provider.pk, start_time, end_time, 'PENDING')

    customer = _save_customer(provider.shop_id, data)
    appointment = Appointment.objects.create(
        shop_id=provider.shop_id, provider=provider, customer=customer,
        start_time=start_time, end_time=end_time, memo=data.get('memo', ''),
        final_price=_estimate_price(services, addons),
    )
    _set_items(appointment, items)
    return appointment


def _update_appointment(
    appointment: Appointment, changes: dict, items: dict, *, estimate_price: bool = False,
) -> None:
    provider_id = changes.get('provider_id', appointment.provider_id)
    start_time = changes.get('start_time', appointment.start_time)
    status = changes.get('status', appointment.status)
    schedule_changed = bool(items) or start_time != appointment.start_time or provider_id != appointment.provider_id
    reoccupying = status in OCCUPIED_STATUSES and appointment.status not in OCCUPIED_STATUSES
    end_time = appointment.end_time
    if schedule_changed or reoccupying:
        services = items['services'] if 'services' in items else list(appointment.services.all())
        addons = items['addons'] if 'addons' in items else list(appointment.addons.all())
        if items or services or addons:
            end_time = _end_time(start_time, services, addons)
        else:
            end_time = start_time + (appointment.end_time - appointment.start_time)
        if estimate_price and items:
            changes['final_price'] = _estimate_price(services, addons)
        changes['end_time'] = end_time

        _check_overlap(provider_id, start_time, end_time, status, appointment_id=appointment.pk)

    if changes:
        for field, value in changes.items():
            setattr(appointment, field, value)
        appointment.save(update_fields=[*changes, 'updated_at'])
    _set_items(appointment, items)


@transaction.atomic
def update_booking(appointment_id: int, data: dict, *, shop_id: int) -> Appointment:
    appointment = _get_appointment_for_update(appointment_id, shop_id=shop_id)
    provider_id = data.get('provider_id', appointment.provider_id)
    provider = _lock_providers(appointment.provider_id, provider_id, shop_id=shop_id).get(provider_id)
    if provider is None:
        raise Http404

    items = _booking_items(data, shop_id, protect_shop=True)
    changes = {field: data[field] for field in ('provider_id', 'start_time', 'memo') if field in data}
    if 'line_uid' in data:
        changes['customer'] = _save_customer(shop_id, data)
    _update_appointment(appointment, changes, items, estimate_price=True)
    return appointment


@transaction.atomic
def update_appointment_record(
    appointment_id: int, data: dict, *, shop_id: int, staff_provider_id: Optional[int] = None,
    partial_record: bool = False,
) -> Appointment:
    appointment = _get_appointment_for_update(appointment_id, shop_id=shop_id, provider_id=staff_provider_id)
    editable_fields = ('status', 'start_time', 'final_price', 'payment_method')
    items = {}
    if staff_provider_id is None:
        editable_fields += ('memo',)
        if 'services' in data:
            items['services'] = list({service.pk: service for service in data['services']}.values())
    changes = {field: data[field] for field in editable_fields if field in data}
    if items or changes.keys() & {'start_time', 'status'}:
        if not _lock_providers(appointment.provider_id, shop_id=shop_id):
            raise Http404
    _update_appointment(appointment, changes, items)

    record_data = data.get('record')
    if record_data is not None:
        defaults = {'shop_id': appointment.shop_id}
        defaults.update({
            field: record_data.get(field, '') for field in ('materials_note', 'image_url')
            if not partial_record or field in record_data
        })
        record, _ = ServiceRecord.objects.update_or_create(
            appointment=appointment, defaults=defaults,
        )
        appointment.record = record
    return appointment


@transaction.atomic
def prepare_admin_appointment(appointment_id: Optional[int], data: dict) -> datetime:
    # Django Admin holds the outer transaction through saving the form and its M2M fields.
    provider_id = data['provider'].pk
    provider_ids = [provider_id]
    if appointment_id is not None:
        current = _get_appointment_for_update(appointment_id)
        provider_ids.append(current.provider_id)
    provider = _lock_providers(*provider_ids).get(provider_id)
    services, addons = list(data['services']), list(data['addons'])
    shop_id = data['shop'].pk
    if provider is None or provider.shop_id != shop_id:
        raise ValidationError({'provider': '美甲師必須屬於預約店家。'})
    if data['customer'].shop_id != shop_id:
        raise ValidationError({'customer': '顧客必須屬於預約店家。'})
    if any(item.shop_id != shop_id for item in services + addons):
        raise ValidationError({'services': '服務與加購項目必須屬於預約店家。'})

    end_time = _end_time(data['start_time'], services, addons)
    _check_overlap(provider_id, data['start_time'], end_time, data['status'], appointment_id=appointment_id)
    return end_time


@transaction.atomic
def delete_appointment(appointment_id: int, *, shop_id: int) -> None:
    appointment = _get_appointment_for_update(appointment_id, shop_id=shop_id)
    _lock_providers(appointment.provider_id)
    appointment.delete()
