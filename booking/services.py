from datetime import date, datetime, time, timedelta
from itertools import chain
from typing import Callable, Iterable, NamedTuple, Optional, Sequence

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404

from accounts.models import UserProfile, UserRole
from . import availability
from .availability import (
    OCCUPIED_STATUSES, SLOT_INTERVAL, TAIPEI, occupied_appointments, service_duration, services_in_shop,
    validate_bookable_window,
)
from .managers import AppointmentQuerySet, REVENUE_STATUS
from .models import Appointment, Customer, Provider, ProviderShift, ServiceItem, ServiceRecord


SLOT_CONFLICT_MESSAGE = '手腳太慢啦！這個時段剛剛被其他人預約了。'


class CalendarBusyBlock(NamedTuple):
    provider_id: int
    provider_name: str
    start_time: datetime
    end_time: datetime


def build_calendar_busy_blocks(appointments: AppointmentQuerySet, start: date, end: date) -> list[CalendarBusyBlock]:
    range_start = datetime.combine(start, time.min, TAIPEI)
    range_end = datetime.combine(end + timedelta(days=1), time.min, TAIPEI)
    rows = appointments.filter(
        status__in=OCCUPIED_STATUSES, start_time__lt=range_end, end_time__gt=range_start,
    ).order_by('provider_id', 'start_time').values_list('provider_id', 'provider__name', 'start_time', 'end_time')

    minutes_per_slot = SLOT_INTERVAL // timedelta(minutes=1)
    merged: list[CalendarBusyBlock] = []
    for provider_id, provider_name, starts_at, ends_at in rows.iterator():
        starts_at = max(range_start, starts_at.astimezone(TAIPEI))
        ends_at = min(range_end, ends_at.astimezone(TAIPEI))
        if starts_at >= ends_at:
            continue
        block_start = starts_at.replace(
            minute=starts_at.minute // minutes_per_slot * minutes_per_slot, second=0, microsecond=0,
        )
        block_end = ends_at.replace(
            minute=ends_at.minute // minutes_per_slot * minutes_per_slot, second=0, microsecond=0,
        )
        if ends_at > block_end:
            block_end += SLOT_INTERVAL

        if merged and provider_id == merged[-1].provider_id and block_start <= merged[-1].end_time:
            previous = merged[-1]
            merged[-1] = CalendarBusyBlock(
                provider_id, provider_name, previous.start_time, max(previous.end_time, block_end),
            )
        else:
            merged.append(CalendarBusyBlock(provider_id, provider_name, block_start, block_end))

    blocks = []
    for provider_id, provider_name, block_start, block_end in merged:
        while block_start < block_end:
            next_day = datetime.combine(block_start.date() + timedelta(days=1), time.min, TAIPEI)
            segment_end = min(next_day, block_end)
            blocks.append(CalendarBusyBlock(provider_id, provider_name, block_start, segment_end))
            block_start = segment_end
    return blocks


@transaction.atomic
def reorder_service_items(orders: dict[int, int], *, shop_id: int) -> list[ServiceItem]:
    items = list(ServiceItem.objects.select_for_update().filter(shop_id=shop_id, pk__in=orders).order_by('pk'))
    if len(items) != len(orders):
        raise Http404
    for item in items:
        item.sort_order = orders[item.pk]
    ServiceItem.objects.bulk_update(items, ['sort_order'])
    return sorted(items, key=lambda item: (item.sort_order, item.pk))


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
        if appointment.status != REVENUE_STATUS or not appointment.final_price:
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


class ShiftWriteError(Exception):
    pass


def _lock_shift_providers(profile: UserProfile, *provider_ids: int) -> dict[int, Provider]:
    if profile.role == UserRole.STAFF and not UserProfile.objects.select_for_update().filter(
        pk=profile.pk, role=UserRole.STAFF, shop_id=profile.shop_id, provider_id=profile.provider_id,
    ).first():
        raise PermissionDenied('排班權限已變更，請重新登入。')
    if profile.role == UserRole.STAFF and set(provider_ids) != {profile.provider_id}:
        raise PermissionDenied('只能管理本人名下的排班。')
    providers = _lock_providers(*provider_ids, shop_id=profile.shop_id)
    if len(providers) != len(set(provider_ids)):
        if profile.role == UserRole.STAFF:
            raise PermissionDenied('只能管理本人名下的排班。')
        raise Http404
    return providers


def _validate_shift_changes(
    changes: dict[tuple[int, date], Optional[ProviderShift]], *, shop_id: int,
) -> None:
    now = availability.current_time()
    conflicts = set()
    for provider_id in {provider_id for provider_id, _ in changes}:
        by_date = {day: shift for (owner, day), shift in changes.items() if owner == provider_id}
        start = datetime.combine(min(by_date), time.min, availability.TAIPEI)
        end = datetime.combine(max(by_date) + timedelta(days=1), time.min, availability.TAIPEI)
        appointments = list(occupied_appointments(provider_id, start, end).filter(
            shop_id=shop_id, end_time__gt=now,
        ).values_list('start_time', 'end_time'))
        for day, shift in by_date.items():
            day_start = datetime.combine(day, time.min, availability.TAIPEI)
            day_end = day_start + timedelta(days=1)
            window = availability.work_window_for_shift(shift)
            for start_time, end_time in appointments:
                segment_start, segment_end = max(day_start, start_time), min(day_end, end_time)
                if segment_start < segment_end and (
                    window is None or not window.permits(segment_start, segment_end, segment_start)
                ):
                    conflicts.add(day)
                    break
    if conflicts:
        dates = '、'.join(day.isoformat() for day in sorted(conflicts))
        raise ShiftWriteError(f'排班異動與既有預約衝突：{dates}。請先調整預約。')


@transaction.atomic
def save_provider_shift(
    *, profile: UserProfile, provider_id: int, validate: Callable[[Optional[ProviderShift]], dict],
    source: Optional[tuple[int, int]] = None,
) -> ProviderShift:
    old_key = None
    if source is None:
        provider = _lock_shift_providers(profile, provider_id)[provider_id]
        shift = ProviderShift()
    else:
        shift_id, source_id = source
        provider = _lock_shift_providers(profile, provider_id, source_id)[provider_id]
        shift = get_object_or_404(ProviderShift.objects.select_for_update(), pk=shift_id, provider_id=source_id)
        old_key = (source_id, shift.date)

    data = validate(shift if source is not None else None)
    data.pop('provider', None)
    shift.provider = provider
    for field, value in data.items():
        setattr(shift, field, value)

    if ProviderShift.objects.filter(provider=provider, date=shift.date).exclude(pk=shift.pk).exists():
        raise ShiftWriteError(f'{shift.date.isoformat()} 已有排班。')
    changes = {old_key: None} if old_key is not None else {}
    changes[(provider_id, shift.date)] = shift
    _validate_shift_changes(changes, shop_id=profile.shop_id)
    shift.save()
    return shift


@transaction.atomic
def delete_provider_shift(shift_id: int, provider_id: int, *, profile: UserProfile) -> None:
    _lock_shift_providers(profile, provider_id)
    shift = get_object_or_404(ProviderShift.objects.select_for_update(), pk=shift_id, provider_id=provider_id)
    _validate_shift_changes({(provider_id, shift.date): None}, shop_id=profile.shop_id)
    shift.delete()


@transaction.atomic
def save_provider_shift_batch(
    provider_id: int, incoming: dict[date, dict], *, profile: UserProfile,
    validate: Callable[[Optional[ProviderShift], dict], dict],
) -> None:
    provider = _lock_shift_providers(profile, provider_id)[provider_id]
    existing = {
        shift.date: shift for shift in ProviderShift.objects.select_for_update().filter(
            provider=provider, date__in=incoming,
        )
    }
    changes = {}
    to_create, to_update = [], []
    for day, data in incoming.items():
        shift = existing.get(day)
        values = validate(shift, data)
        if shift is None:
            shift = ProviderShift(provider=provider, **values)
            to_create.append(shift)
        else:
            for field, value in values.items():
                setattr(shift, field, value)
            to_update.append(shift)
        changes[(provider_id, day)] = shift

    _validate_shift_changes(changes, shop_id=profile.shop_id)
    ProviderShift.objects.bulk_update(to_update, ['start_time', 'end_time', 'is_off', 'break_times'])
    ProviderShift.objects.bulk_create(to_create)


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
