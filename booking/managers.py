from calendar import monthrange
from datetime import date, datetime, time, timedelta
import re
from typing import Optional
from zoneinfo import ZoneInfo

from django.db import models
from django.db.models import Count, Prefetch, Q, Sum
from django.utils import timezone


MAX_CALENDAR_DAYS = 90
REVENUE_STATUS = 'CONFIRMED'
TAIPEI = ZoneInfo('Asia/Taipei')
DATE_FORMAT = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')


def taipei_today() -> date:
    return timezone.localdate(timezone=TAIPEI)


def month_dates(day: date) -> tuple[date, date]:
    return day.replace(day=1), day.replace(day=monthrange(day.year, day.month)[1])


def parse_taipei_date_bound(value: str, *, is_end: bool = False) -> date:
    try:
        if not DATE_FORMAT.fullmatch(value):
            raise ValueError
        day = date.fromisoformat(value)
        if day == (date.max if is_end else date.min):
            raise ValueError
    except ValueError as error:
        raise ValueError('日期格式錯誤，請使用 YYYY-MM-DD。') from error
    return day


def parse_dashboard_date_range(start_date: Optional[str], end_date: Optional[str]) -> tuple[date, date]:
    if not start_date or not end_date:
        raise ValueError('請提供 start_date 與 end_date')
    start = parse_taipei_date_bound(start_date)
    end = parse_taipei_date_bound(end_date, is_end=True)
    if end < start:
        raise ValueError('結束日期不可早於開始日期。')
    if (end - start).days + 1 > MAX_CALENDAR_DAYS:
        raise ValueError(f'行事曆單次查詢最多 {MAX_CALENDAR_DAYS} 天。')
    return start, end


def _date_window(start: Optional[date], end: Optional[date]) -> Q:
    bounds = {}
    if start is not None:
        bounds['start_time__gte'] = datetime.combine(start, time.min, TAIPEI)
    if end is not None:
        bounds['start_time__lt'] = datetime.combine(end + timedelta(days=1), time.min, TAIPEI)
    return Q(**bounds)


class AppointmentQuerySet(models.QuerySet):
    def in_date_range(self, start: Optional[date] = None, end: Optional[date] = None) -> 'AppointmentQuerySet':
        return self.filter(_date_window(start, end))

    def for_calendar(self, start: date, end: date, *, shop_id: Optional[int] = None) -> 'AppointmentQuerySet':
        items = ('services', 'addons')
        if shop_id is not None:
            from .models import ServiceItem

            shop_items = ServiceItem.objects.filter(shop_id=shop_id)
            items = (Prefetch('services', queryset=shop_items), Prefetch('addons', queryset=shop_items))
        return self.in_date_range(start, end).select_related(
            'customer', 'provider',
        ).prefetch_related(*items).order_by('start_time')

    def for_export(self, start: date, end: date, *, shop_id: int) -> 'AppointmentQuerySet':
        from .models import AppointmentDesignItem, ServiceItem

        items = ServiceItem.objects.filter(shop_id=shop_id).order_by('pk')
        quote_items = AppointmentDesignItem.objects.filter(quote__shop_id=shop_id).order_by('pk')
        return self.in_date_range(start, end).filter(
            shop_id=shop_id, customer__shop_id=shop_id, provider__shop_id=shop_id,
        ).select_related('shop', 'customer', 'provider', 'record', 'design_quote').prefetch_related(
            Prefetch('services', queryset=items),
            Prefetch('addons', queryset=items),
            Prefetch('design_quote__items', queryset=quote_items),
        ).order_by('start_time', 'pk')

    def get_dashboard_stats(self, today: date) -> dict:
        """沿用今日、本週及本月指標，供未改用區間統計的呼叫端使用。"""
        week_start = today - timedelta(days=today.weekday())
        today_window = _date_window(today, today)
        week_window = _date_window(week_start, week_start + timedelta(days=6))
        month_window = _date_window(*month_dates(today))
        revenue_filter = Q(status=REVENUE_STATUS)

        stats = self.aggregate(
            today_revenue=Sum('final_price', filter=today_window & revenue_filter),
            week_revenue=Sum('final_price', filter=week_window & revenue_filter),
            month_revenue=Sum('final_price', filter=month_window & revenue_filter),
            today_total_count=Count('id', filter=today_window),
            today_confirmed_count=Count('id', filter=today_window & Q(status='CONFIRMED')),
            today_pending_count=Count('id', filter=today_window & Q(status='PENDING')),
        )

        return {
            'revenue': {
                'today': int(stats['today_revenue'] or 0),
                'week': int(stats['week_revenue'] or 0),
                'month': int(stats['month_revenue'] or 0),
            },
            'today_counts': {
                'total': stats['today_total_count'],
                'confirmed': stats['today_confirmed_count'],
                'pending': stats['today_pending_count'],
            },
        }
