from calendar import monthrange
from datetime import date, datetime, time, timedelta
import re
from typing import Iterable, Iterator, NamedTuple, Optional, Union
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db.models import QuerySet
from django.utils import timezone
from django.utils.timezone import now as current_time

from .models import Appointment, Provider, ProviderShift, ScheduleBlock, ServiceItem


TAIPEI = ZoneInfo('Asia/Taipei')
OCCUPIED_STATUSES = ('PENDING', 'CONFIRMED')
SLOT_INTERVAL = timedelta(minutes=30)
Interval = tuple[datetime, datetime]
ServiceSelection = Union[ServiceItem, Iterable[ServiceItem]]
BREAK_TIME_FORMAT = re.compile(r'[0-9]{2}:[0-9]{2}')


def services_in_shop(shop_id: int) -> QuerySet:
    return ServiceItem.objects.filter(shop_id=shop_id)


def service_duration(services: Iterable[ServiceItem], addons: Iterable[ServiceItem]) -> timedelta:
    minutes = sum(item.duration_minutes for item in services) + sum(item.duration_minutes for item in addons)
    return timedelta(minutes=minutes)


def occupied_appointments(provider_id: int, start: datetime, end: datetime) -> QuerySet:
    return Appointment.objects.filter(
        provider_id=provider_id, status__in=OCCUPIED_STATUSES, start_time__lt=end, end_time__gt=start,
    )


def occupied_schedule_blocks(shop_id: int, provider_id: int, start: datetime, end: datetime) -> QuerySet:
    return ScheduleBlock.objects.filter(
        shop_id=shop_id, provider_id=provider_id, start_time__lt=end, end_time__gt=start,
    )


def _occupied_intervals(provider: Provider, start: datetime, end: datetime) -> list[Interval]:
    appointments = occupied_appointments(provider.pk, start, end).values_list('start_time', 'end_time')
    blocks = occupied_schedule_blocks(provider.shop_id, provider.pk, start, end).values_list('start_time', 'end_time')
    return list(appointments.union(blocks, all=True).order_by('start_time'))


def parse_break_times(break_times: object) -> list[tuple[time, time]]:
    if not isinstance(break_times, list):
        raise ValueError('break_times 必須為陣列格式。')
    result = []
    for item in break_times:
        if not isinstance(item, dict):
            raise ValueError('休息時段必須包含 start 與 end。')
        start, end = item.get('start'), item.get('end')
        if not all(isinstance(value, str) and BREAK_TIME_FORMAT.fullmatch(value) for value in (start, end)):
            raise ValueError('休息時段必須使用 HH:MM 格式。')
        try:
            start_time, end_time = time.fromisoformat(start), time.fromisoformat(end)
        except ValueError as error:
            raise ValueError('休息時段必須使用有效的 HH:MM 時間。') from error
        if start_time >= end_time:
            raise ValueError('休息時段的開始時間必須早於結束時間。')
        result.append((start_time, end_time))
    return result


def breaks_within_shift(break_times: object, start: time, end: time) -> list[tuple[time, time]]:
    intervals = parse_break_times(break_times)
    if any(break_start < start or break_end > end for break_start, break_end in intervals):
        raise ValueError('休息時段必須落在上班與下班時間內。')
    return intervals


def _overlaps(start: datetime, end: datetime, occupied: Interval) -> bool:
    occupied_start, occupied_end = occupied
    return start < occupied_end and end > occupied_start


class WorkWindow(NamedTuple):
    start: datetime
    end: datetime
    breaks: list[Interval]

    def permits(self, start: datetime, end: datetime, now: datetime) -> bool:
        return (
            now <= start and self.start <= start < end <= self.end
            and not any(_overlaps(start, end, interval) for interval in self.breaks)
        )


def work_window_for_shift(shift: Optional[ProviderShift]) -> Optional[WorkWindow]:
    if shift is None or shift.is_off or not shift.start_time or not shift.end_time:
        return None
    if shift.start_time >= shift.end_time:
        return None
    try:
        breaks = breaks_within_shift(shift.break_times, shift.start_time, shift.end_time)
    except ValueError:
        # Old shifts can contain malformed breaks. Treat their hours as unavailable.
        return None
    return WorkWindow(
        datetime.combine(shift.date, shift.start_time, TAIPEI),
        datetime.combine(shift.date, shift.end_time, TAIPEI),
        [(datetime.combine(shift.date, start, TAIPEI), datetime.combine(shift.date, end, TAIPEI))
         for start, end in breaks],
    )


def validate_bookable_window(provider: Provider, start: datetime, end: datetime) -> None:
    now = current_time()
    shift_date = timezone.localtime(start, TAIPEI).date()
    window = work_window_for_shift(provider.shifts.filter(date=shift_date).first())
    if start < now:
        raise ValidationError({'start_time': '不能預約已經過去的時段。'})
    if window is None or not window.permits(start, end, now):
        raise ValidationError({'start_time': '所選時段不在可預約的上班時間內，或與休息時段重疊。'})


def _slots(window: WorkWindow, duration: timedelta, now: datetime, occupied: list[Interval]) -> Iterator[Interval]:
    start = window.start
    while start + duration <= window.end:
        end = start + duration
        if window.permits(start, end, now) and not any(_overlaps(start, end, interval) for interval in occupied):
            yield start, end
        start += SLOT_INTERVAL


def _selection_duration(
    provider: Provider, service_items: ServiceSelection, addon_items: Optional[Iterable[ServiceItem]],
) -> timedelta:
    services = [service_items] if isinstance(service_items, ServiceItem) else list(service_items)
    addons = list(addon_items) if addon_items is not None else []
    if any(item.shop_id != provider.shop_id for item in services + addons):
        return timedelta()
    return service_duration(services, addons)


def available_slots(
    provider: Provider, target_date: date, service_items: ServiceSelection,
    addon_items: Optional[Iterable[ServiceItem]] = None,
) -> list[dict[str, str]]:
    now = current_time()
    if target_date < timezone.localtime(now, TAIPEI).date():
        return []
    window = work_window_for_shift(provider.shifts.filter(date=target_date).first())
    duration = _selection_duration(provider, service_items, addon_items)
    if window is None or duration <= timedelta():
        return []
    occupied = _occupied_intervals(provider, window.start, window.end)
    return [
        {'start_time': start.isoformat(), 'end_time': end.isoformat()}
        for start, end in _slots(window, duration, now, occupied)
    ]


def month_availability(
    provider: Provider, year: int, month: int, service_items: ServiceSelection,
    addon_items: Optional[Iterable[ServiceItem]] = None,
) -> dict:
    duration = _selection_duration(provider, service_items, addon_items)
    if duration <= timedelta():
        return {'month_status': {}, 'first_available_date': None}

    now = current_time()
    today = timezone.localtime(now, TAIPEI).date()
    first_day = date(year, month, 1)
    last_day = date(year, month, monthrange(year, month)[1])
    days = (first_day + timedelta(days=offset) for offset in range(last_day.day))
    status = {day.isoformat(): 'PAST' if day < today else 'OFF' for day in days}
    if last_day < today:
        return {'month_status': status, 'first_available_date': None}

    shifts = provider.shifts.filter(date__range=(max(first_day, today), last_day)).order_by('date')
    working = [window for shift in shifts if (window := work_window_for_shift(shift)) is not None]
    if not working:
        return {'month_status': status, 'first_available_date': None}
    # The first opening and last closing bound the bulk query, including cross-midnight appointments.
    occupied = _occupied_intervals(provider, working[0].start, working[-1].end)

    first_available = None
    next_occupied = 0
    day_occupied = []
    for window in working:
        # Drop expired intervals and advance only through bookings that could overlap this window.
        day_occupied = [interval for interval in day_occupied if interval[1] > window.start]
        while next_occupied < len(occupied) and occupied[next_occupied][0] < window.end:
            interval = occupied[next_occupied]
            if interval[1] > window.start:
                day_occupied.append(interval)
            next_occupied += 1
        day_slots = _slots(window, duration, now, day_occupied)
        has_slot = next(day_slots, None) is not None
        day = window.start.date().isoformat()
        status[day] = 'AVAILABLE' if has_slot else 'FULL'
        if has_slot and first_available is None:
            first_available = day
    return {'month_status': status, 'first_available_date': first_available}
