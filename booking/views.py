# booking/views.py
import datetime
import logging
from collections.abc import Mapping
from typing import Optional, Union
from rest_framework import mixins, viewsets, status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import IntegerField
from rest_framework.utils.urls import remove_query_param, replace_query_param
from rest_framework.views import APIView
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.paginator import InvalidPage, Paginator
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_datetime
from django.utils.http import content_disposition_header
from accounts.models import UserProfile, UserRole
from accounts.permissions import (
    CanEditAppointmentWithRecord, IsShopManager, IsShopMember, PublicAccess, ShopAccessMixin, check_shift_owner_fields,
)
from .availability import services_in_shop
from .exports import EXPORT_CONTENT_TYPES, AppointmentExportError, export_appointments
from .managers import AppointmentQuerySet, month_dates, parse_dashboard_date_range, taipei_today
from .models import (
    Appointment, AppointmentDesignQuote, BookingNotice, DesignPriceItem, Provider, ProviderShift, ReplyTemplate,
    ServiceItem,
)
from .reply_templates import REPLY_TEMPLATE_DEFINITIONS, ReplyTemplateDefinition
from .services import (
    ScheduleBlockConflict, ShiftWriteError, booking_notice_state, build_calendar_busy_blocks, build_dashboard_period,
    calendar_schedule_blocks, delete_appointment, delete_provider_shift, delete_schedule_block, get_public_booking_notice,
    list_reply_templates, reorder_service_items, reset_booking_notice, save_booking_notice,
    save_provider_shift, save_provider_shift_batch, save_schedule_block,
    schedule_blocks_for_profile,
)
from .serializers import (
    ProviderSerializer, ProviderShiftSerializer, BatchProviderShiftSerializer,
    AppointmentCreateSerializer, AppointmentDetailSerializer,
    AdminCalendarAppointmentSerializer, StaffCalendarAppointmentSerializer, StaffCalendarBusySerializer,
    CalendarScheduleBlockSerializer, ScheduleBlockSerializer, ScheduleBlockWriteSerializer,
    AdminServiceItemSerializer, 
    AdminProviderOptionSerializer, CalendarProviderOptionSerializer,
    AdminAppointmentWithRecordSerializer,
    AppointmentRecordQuerySerializer,
    ProviderServiceItemSerializer, ServiceReorderItemSerializer, ServiceReorderSerializer,
    BookingNoticeWriteSerializer,
    ReplyTemplateListItemSerializer, ReplyTemplateUpdateResultSerializer, ReplyTemplateWriteSerializer,
    DesignPriceItemSerializer, AppointmentDesignQuoteSerializer
)
from notifications.services.line_service import notify_new_appointment_to_group

logger = logging.getLogger(__name__)
PRIVATE_NO_STORE = {'Cache-Control': 'private, no-store'}
MAX_SHOP_ID = 2**63 - 1

class ProviderViewSet(ShopAccessMixin, viewsets.ModelViewSet):
    """
    人員視圖 (大堂經理)
    負責前台選單與後台 CRUD：列出人員、新增/編輯/刪除人員、綁定服務與空檔計算
    """
    queryset = Provider.objects.all().order_by('id')
    serializer_class = ProviderSerializer
    public_actions = {'list', 'retrieve', 'services', 'available_slots', 'month_availability'}

    def get_queryset(self):
        if self.action in self.public_actions:
            return self.queryset.filter(shop_id=self.request.query_params.get('shop_id', 1))
        return self.for_current_shop(self.queryset)
    
    def perform_create(self, serializer):
        serializer.save(shop_id=self.request.user.profile.shop_id)

    def perform_update(self, serializer):
        serializer.save(shop_id=self.request.user.profile.shop_id)

    @action(detail=True, methods=['get'], url_path='services')
    def services(self, request, pk=None):
        """
        URL: GET /api/providers/{id}/services/
        明確撈出該名美甲師「有授權提供」的所有服務品項（包含主服務與加購項）
        """
        provider = self.get_object()
        
        services_queryset = provider.provided_services.filter(shop_id=provider.shop_id).order_by('sort_order', 'id')
        
        serializer = ProviderServiceItemSerializer(services_queryset, many=True)
        return Response(serializer.data)
    
    @staticmethod
    def availability_ids(query) -> tuple[list, list]:
        service_ids = query.getlist('service_ids[]') or query.getlist('service_ids')
        if not service_ids and query.get('service_id'):
            service_ids = [query['service_id']]
        addon_ids = query.getlist('addon_ids[]') or query.getlist('addon_ids')
        return service_ids, addon_ids

    @staticmethod
    def availability_items(
        provider: Provider, raw_services: list, raw_addons: list, missing_service_error: str,
    ) -> tuple[list[ServiceItem], list[ServiceItem]]:
        try:
            service_ids = {int(value) for value in raw_services}
            addon_ids = {int(value) for value in raw_addons}
        except ValueError as error:
            raise ValueError('服務項目 ID 必須為數字') from error

        shop_services = services_in_shop(provider.shop_id)
        services = list(shop_services.filter(pk__in=service_ids, is_addon=False))
        addons = list(shop_services.filter(pk__in=addon_ids, is_addon=True))
        if len(services) != len(service_ids):
            raise ValueError(missing_service_error)
        if len(addons) != len(addon_ids):
            raise ValueError('找不到指定的加購項目，或選擇的品項非加購項')
        return services, addons

    @action(detail=True, methods=['get'], url_path='available_slots')
    def available_slots(self, request, pk=None):
        provider = self.get_object()
        date_str = request.query_params.get('date')
        raw_services, raw_addons = self.availability_ids(request.query_params)
        if not date_str or not raw_services:
            return Response({'error': '請提供 date 與 service_ids 參數'}, status=400)
        try:
            target_date = datetime.date.fromisoformat(date_str)
        except ValueError:
            return Response({'error': '日期格式錯誤，請使用 YYYY-MM-DD'}, status=400)
        try:
            services, addons = self.availability_items(
                provider, raw_services, raw_addons, '找不到指定的主服務項目，或選擇的品項屬於加購項',
            )
        except ValueError as error:
            return Response({'error': str(error)}, status=400)
        return Response(provider.get_available_slots(target_date, services, addons))

    @action(detail=True, methods=['get'], url_path='month_availability')
    def month_availability(self, request, pk=None):
        provider = self.get_object()
        year = request.query_params.get('year')
        month = request.query_params.get('month')
        raw_services, raw_addons = self.availability_ids(request.query_params)
        if not year or not month or not raw_services:
            return Response({'error': '請提供 year, month 與 service_ids 參數'}, status=400)
        try:
            first_day = datetime.date(int(year), int(month), 1)
        except ValueError:
            return Response({'error': '年份或月份格式錯誤'}, status=400)
        try:
            services, addons = self.availability_items(
                provider, raw_services, raw_addons, '找不到指定的主服務項目',
            )
        except ValueError as error:
            return Response({'error': str(error)}, status=400)
        return Response(provider.get_month_availability(first_day.year, first_day.month, services, addons))


class ProviderShiftViewSet(ShopAccessMixin, viewsets.ModelViewSet):
    queryset = ProviderShift.objects.all()
    serializer_class = ProviderShiftSerializer
    staff_actions = {'list', 'retrieve', 'create', 'update', 'partial_update', 'destroy', 'batch_save'}

    def handle_exception(self, exc):
        if isinstance(exc, ShiftWriteError):
            exc = ValidationError({'error': str(exc)})
        return super().handle_exception(exc)

    def get_queryset(self):
        queryset = self.for_current_shop(
            self.queryset, shop_field='provider__shop_id', provider_field='provider_id'
        )
        profile = self.request.user.profile
        provider_id = self.request.query_params.get('provider_id')
        start_date = self.request.query_params.get('start_date')
        end_date = self.request.query_params.get('end_date')

        if profile.role == UserRole.STAFF:
            if provider_id == 'all':
                raise PermissionDenied('只能查詢本人名下的排班。')
            if provider_id is not None and provider_id != str(profile.provider_id):
                raise NotFound()
        elif provider_id and provider_id != 'all':
            queryset = queryset.filter(provider_id=IntegerField(min_value=1).run_validation(provider_id))
        
        if start_date:
            queryset = queryset.filter(date__gte=start_date)
            
        if end_date:
            queryset = queryset.filter(date__lte=end_date)

        return queryset.order_by('date', 'provider_id')

    def _shift_reference(self, pk: str) -> tuple[int, int]:
        try:
            shift_id = int(pk)
        except (TypeError, ValueError) as error:
            raise NotFound() from error
        return get_object_or_404(self.get_queryset().values_list('pk', 'provider_id'), pk=shift_id)

    def _save_single(
        self, request: Request, *, source: Optional[tuple[int, int]] = None, partial: bool = False,
    ) -> ProviderShift:
        profile = request.user.profile
        if not isinstance(request.data, Mapping):
            raise ValidationError({'error': '排班資料必須為物件。'})
        data = request.data.copy()
        check_shift_owner_fields(profile, data)
        if profile.role == UserRole.STAFF:
            provider_id = profile.provider_id
            data['provider'] = provider_id
        elif source is not None and partial and 'provider' not in data:
            provider_id = source[1]
        else:
            field = self.get_serializer().fields['provider']
            try:
                provider_id = field.run_validation(field.get_value(data)).pk
            except ValidationError as error:
                raise ValidationError({'provider': error.detail}) from error

        def validate(instance: Optional[ProviderShift]) -> dict:
            serializer = self.get_serializer(instance, data=data, partial=partial)
            serializer.is_valid(raise_exception=True)
            return serializer.validated_data

        return save_provider_shift(profile=profile, provider_id=provider_id, source=source, validate=validate)

    def create(self, request, *args, **kwargs):
        shift = self._save_single(request)
        return Response(self.get_serializer(shift).data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        source = self._shift_reference(kwargs['pk'])
        shift = self._save_single(request, source=source, partial=kwargs.get('partial', False))
        return Response(self.get_serializer(shift).data)

    def destroy(self, request, *args, **kwargs):
        shift_id, provider_id = self._shift_reference(kwargs['pk'])
        delete_provider_shift(shift_id, provider_id, profile=request.user.profile)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['post'], url_path='batch')
    def batch_save(self, request):
        if not isinstance(request.data, Mapping):
            return Response({'error': '排班資料必須為物件。'}, status=400)
        profile = request.user.profile
        check_shift_owner_fields(profile, request.data)
        provider_id = request.data.get('provider_id')
        shifts_data = request.data.get('shifts')
        if profile.role == UserRole.STAFF:
            provider_id = profile.provider_id
        if not provider_id or not shifts_data:
            return Response({'error': '請提供 provider_id 與 shifts 資料陣列'}, status=400)
        if not isinstance(shifts_data, list):
            return Response({'error': 'shifts 必須為資料陣列。'}, status=400)

        date_field = self.get_serializer().fields['date']
        incoming = {}
        try:
            provider_id = IntegerField(min_value=1).run_validation(provider_id)
            for shift in shifts_data:
                if not isinstance(shift, dict):
                    raise ValidationError('每筆排班必須為物件。')
                check_shift_owner_fields(profile, shift, batch_item=True)
                shift_date = date_field.run_validation(shift.get('date'))
                if shift_date in incoming:
                    raise ValidationError(f'排班日期重複：{shift_date}')
                incoming[shift_date] = shift

            def validate(instance: Optional[ProviderShift], data: dict) -> dict:
                serializer = BatchProviderShiftSerializer(instance, data=data, partial=instance is not None)
                serializer.is_valid(raise_exception=True)
                return serializer.validated_data

            save_provider_shift_batch(provider_id, incoming, profile=profile, validate=validate)
        except ValidationError as error:
            return Response({'error': f'排班資料格式錯誤：{error.detail}'}, status=400)

        return Response({'message': '排班資料批次儲存成功'}, status=status.HTTP_200_OK)


class AppointmentViewSet(ShopAccessMixin, viewsets.ModelViewSet):
    """預約訂單視圖 (大堂經理)

    負責接收前端的預約請求。
    """

    queryset = Appointment.objects.all()
    serializer_class = AppointmentCreateSerializer
    public_actions = {'create'}
    staff_actions = {'list', 'retrieve'}

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return AppointmentDetailSerializer
        return super().get_serializer_class()

    def get_queryset(self):
        return self.for_current_shop(self.queryset, provider_field='provider_id')

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if self.action in {'update', 'partial_update'}:
            context['shop_id'] = self.request.user.profile.shop_id
        if self.action == 'create' and 'shop_id' in self.request.query_params:
            shop_ids = self.request.query_params.getlist('shop_id')
            if len(shop_ids) != 1:
                raise ValidationError({'shop_id': ['請只指定一間店家。']})
            raw_id = shop_ids[0]
            shop_id = int(raw_id) if len(raw_id) <= 19 and raw_id.isascii() and raw_id.isdecimal() else 0
            if not 0 < shop_id <= MAX_SHOP_ID:
                raise ValidationError({'shop_id': ['店家 ID 必須為有效的正整數。']})
            context['expected_shop_id'] = shop_id
        return context

    def perform_destroy(self, instance):
        delete_appointment(instance.pk, shop_id=self.request.user.profile.shop_id)

    def perform_create(self, serializer):
        appointment = serializer.save()

        def send_notification() -> None:
            try:
                if not notify_new_appointment_to_group(appointment):
                    logger.warning('LINE 推播未成功，預約 ID=%s', appointment.pk)
            except Exception as error:
                logger.warning(
                    'LINE 推播異常，預約 ID=%s，錯誤類型=%s', appointment.pk, type(error).__name__,
                )

        transaction.on_commit(send_notification, using=appointment._state.db)

class ScheduleBlockViewSet(ShopAccessMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    serializer_class = ScheduleBlockSerializer
    staff_actions = {'list', 'retrieve', 'create', 'partial_update', 'destroy'}
    lookup_value_regex = '[0-9]{1,19}'

    def get_queryset(self):
        return schedule_blocks_for_profile(self.request.user.profile).select_related('provider')

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if 'pk' in kwargs and not 0 < int(kwargs['pk']) <= 2**63 - 1:
            raise NotFound()

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = PRIVATE_NO_STORE['Cache-Control']
        return response

    def handle_exception(self, exc):
        if isinstance(exc, ScheduleBlockConflict):
            return Response({'code': exc.code, 'detail': str(exc)}, status=status.HTTP_409_CONFLICT)
        if isinstance(exc, DjangoValidationError):
            exc = ValidationError(exc.message_dict)
        return super().handle_exception(exc)

    def list(self, request: Request, *args, **kwargs) -> Response:
        query = request.query_params
        profile = request.user.profile
        try:
            for field in ('start_date', 'end_date', 'provider_id'):
                if len(query.getlist(field)) > 1:
                    raise ValueError(f'{field} 參數不可重複。')
            start, end = parse_dashboard_date_range(query.get('start_date'), query.get('end_date'))
        except ValueError as error:
            raise ValidationError({'detail': str(error)}) from error
        blocks = self.get_queryset()
        raw_provider_id = query.get('provider_id', 'all')
        if raw_provider_id != 'all':
            digits = raw_provider_id.lstrip('0')
            if not digits or not digits.isascii() or not digits.isdecimal() or len(digits) > 19:
                raise ValidationError({'provider_id': ['請使用正整數或 all。']})
            provider_id = int(digits)
            if provider_id > 2**63 - 1:
                raise ValidationError({'provider_id': ['人員 ID 超出範圍。']})
            if profile.role == UserRole.STAFF and provider_id != profile.provider_id:
                raise PermissionDenied('只能查詢本人名下的個人行程。')
            if profile.role == UserRole.MANAGER and not Provider.objects.filter(
                pk=provider_id, shop_id=profile.shop_id,
            ).exists():
                raise NotFound('找不到同店人員。')
            blocks = blocks.filter(provider_id=provider_id)
        return Response(self.get_serializer(calendar_schedule_blocks(blocks, start, end), many=True).data)

    def create(self, request: Request, *args, **kwargs) -> Response:
        data = ScheduleBlockWriteSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        block = save_schedule_block(data.validated_data, profile=request.user.profile, user_id=request.user.pk)
        return Response(self.get_serializer(block).data, status=status.HTTP_201_CREATED)

    def partial_update(self, request: Request, *args, **kwargs) -> Response:
        block_id = self.get_object().pk
        data = ScheduleBlockWriteSerializer(data=request.data, partial=True)
        data.is_valid(raise_exception=True)
        block = save_schedule_block(
            data.validated_data, profile=request.user.profile, user_id=request.user.pk, block_id=block_id,
        )
        return Response(self.get_serializer(block).data)

    def destroy(self, request: Request, pk: str, **kwargs) -> Response:
        delete_schedule_block(int(pk), profile=request.user.profile)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MerchantAdminViewSet(ShopAccessMixin, viewsets.ViewSet):
    """
    業主管理後台核心 API
    """
    staff_actions = {'calendar_appointments', 'dashboard_stats', 'appointment_export'}

    def _dashboard_appointments(self) -> AppointmentQuerySet:
        appointments = self.for_current_shop(Appointment.objects.all(), provider_field='provider_id')
        provider_id = self.request.query_params.get('provider_id')
        if provider_id is None or provider_id == 'all':
            return appointments
        if not provider_id.isascii() or not provider_id.isdecimal() or not provider_id.strip('0'):
            raise ValueError('provider_id 請使用正整數或 all。')
        return appointments.filter(provider_id=provider_id)

    def _availability_provider_id(self, profile: UserProfile) -> Union[int, str, None]:
        provider_ids = self.request.query_params.getlist('provider_id')
        if not provider_ids:
            return profile.provider_id
        if len(provider_ids) != 1:
            raise ValueError('provider_id 參數不可重複。')
        provider_id = provider_ids[0]
        if provider_id == 'all':
            return provider_id
        digits = provider_id.lstrip('0')
        if not digits or not provider_id.isascii() or not provider_id.isdecimal():
            raise ValueError('provider_id 請使用正整數或 all。')
        if len(digits) > 19 or int(digits) > 2**63 - 1:
            return None
        return int(digits)

    def _calendar_availability(
        self, profile: UserProfile, start: datetime.date, end: datetime.date, *, include_blocks: bool,
    ) -> Response:
        provider_id = self._availability_provider_id(profile)
        if provider_id is None:
            return Response([], headers=PRIVATE_NO_STORE)
        appointments = self.for_current_shop(Appointment.objects.all()).filter(
            provider__shop_id=profile.shop_id, customer__shop_id=profile.shop_id,
        )
        blocks = schedule_blocks_for_profile(profile, include_coworkers=True)
        if provider_id != 'all':
            appointments = appointments.filter(provider_id=provider_id)
            blocks = blocks.filter(provider_id=provider_id)
        own = appointments.filter(provider_id=profile.provider_id).for_calendar(start, end, shop_id=profile.shop_id)
        busy = build_calendar_busy_blocks(
            appointments.exclude(provider_id=profile.provider_id), start, end,
            schedule_blocks=blocks.exclude(provider_id=profile.provider_id),
        )
        events = [
            *StaffCalendarAppointmentSerializer(own, many=True).data,
            *StaffCalendarBusySerializer(busy, many=True).data,
        ]
        if include_blocks:
            own_blocks = calendar_schedule_blocks(blocks.filter(provider_id=profile.provider_id), start, end)
            events.extend(CalendarScheduleBlockSerializer(own_blocks, many=True).data)
        events.sort(key=lambda event: (parse_datetime(event['start_time']), event['provider_id']))
        return Response(events, headers=PRIVATE_NO_STORE)

    @action(detail=False, methods=['get'], url_path='calendar')
    def calendar_appointments(self, request):
        """1. 行事曆區間資料"""
        include_blocks = request.query_params.get('include_blocks') == '1'
        try:
            start, end = parse_dashboard_date_range(
                request.query_params.get('start_date'), request.query_params.get('end_date'),
            )
            profile = request.user.profile
            if profile.role == UserRole.STAFF and request.query_params.get('view') == 'availability':
                return self._calendar_availability(profile, start, end, include_blocks=include_blocks)
            queryset = self._dashboard_appointments().for_calendar(start, end)
        except ValueError as error:
            return Response({'error': str(error)}, status=status.HTTP_400_BAD_REQUEST)
        appointments = AdminCalendarAppointmentSerializer(queryset, many=True).data
        if not include_blocks:
            return Response(appointments)

        blocks = schedule_blocks_for_profile(profile)
        provider_id = request.query_params.get('provider_id', 'all')
        if provider_id != 'all':
            blocks = blocks.filter(provider_id=provider_id)
        events = [
            *appointments,
            *CalendarScheduleBlockSerializer(calendar_schedule_blocks(blocks, start, end), many=True).data,
        ]
        events.sort(key=lambda event: parse_datetime(event['start_time']))
        return Response(events, headers=PRIVATE_NO_STORE)

    @action(detail=False, methods=['get'], url_path='appointments/export')
    def appointment_export(self, request: Request) -> HttpResponse:
        file_format = request.query_params.get('file_format', 'xlsx')
        try:
            start, end = parse_dashboard_date_range(
                request.query_params.get('start_date'), request.query_params.get('end_date'),
            )
            appointments = self._dashboard_appointments().for_export(start, end, shop_id=request.user.profile.shop_id)
        except ValueError as error:
            return Response({'error': str(error)}, status=status.HTTP_400_BAD_REQUEST)
        try:
            content = export_appointments(appointments, file_format)
        except AppointmentExportError as error:
            return Response({'error': str(error)}, status=status.HTTP_400_BAD_REQUEST)

        response = HttpResponse(content, content_type=EXPORT_CONTENT_TYPES[file_format])
        filename = f'預約總表_{start.isoformat()}_{end.isoformat()}.{file_format}'
        response['Content-Disposition'] = content_disposition_header(True, filename)
        response['Cache-Control'] = 'private, no-store'
        return response

    @action(detail=False, methods=['get'], url_path='stats')
    def dashboard_stats(self, request):
        """2. 看板營收指標"""
        today = taipei_today()
        start_date = request.query_params.get('start_date')
        end_date = request.query_params.get('end_date')
        try:
            if start_date is None and end_date is None:
                start, end = month_dates(today)
            else:
                start, end = parse_dashboard_date_range(start_date, end_date)
            appointments = self._dashboard_appointments()
        except ValueError as error:
            return Response({'error': str(error)}, status=status.HTTP_400_BAD_REQUEST)
        stats_data = appointments.get_dashboard_stats(today)
        stats_data['period'] = build_dashboard_period(appointments, start, end)
        return Response(stats_data)


class AdminServiceItemViewSet(ShopAccessMixin, viewsets.ModelViewSet):
    """
    業主後台專用：服務品項系統 CRUD（網域隔離）
    """
    serializer_class = AdminServiceItemSerializer
    staff_actions = {'provider_options'}
    
    def get_queryset(self):
        return self.for_current_shop(ServiceItem.objects.all())\
            .prefetch_related('providers')\
            .order_by('sort_order', 'id')

    def perform_create(self, serializer):
        serializer.save(shop_id=self.request.user.profile.shop_id)

    @action(detail=False, methods=['post'])
    def reorder(self, request: Request) -> Response:
        serializer = ServiceReorderSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        orders = {item['id']: item['sort_order'] for item in serializer.validated_data['items']}
        updated = reorder_service_items(orders, shop_id=request.user.profile.shop_id)
        return Response({'items': ServiceReorderItemSerializer(updated, many=True).data})

    @action(detail=False, methods=['get'], url_path='provider_options')
    def provider_options(self, request):
        queryset = self.for_current_shop(Provider.objects.all()).order_by('id')
        if request.query_params.get('view') == 'availability':
            serializer = CalendarProviderOptionSerializer(queryset.select_related('user_profile'), many=True)
            return Response(serializer.data)
        serializer = AdminProviderOptionSerializer(queryset, many=True)
        return Response(serializer.data)


class AdminAppointmentRecordViewSet(ShopAccessMixin, viewsets.ModelViewSet):
    """
    業主後台專用：預約單與一對一美甲紀錄 (CRUD)
    """
    serializer_class = AdminAppointmentWithRecordSerializer
    staff_actions = {'list', 'retrieve', 'paginated'}

    def get_permissions(self):
        if self.action in {'update', 'partial_update'}:
            return [CanEditAppointmentWithRecord()]
        return super().get_permissions()

    def get_queryset(self) -> AppointmentQuerySet:
        queryset = self.for_current_shop(Appointment.objects.all(), provider_field='provider_id')\
            .prefetch_related('services', 'addons').order_by('-id')
        if self.action == 'paginated':
            return queryset.select_related('customer', 'provider', 'record')
        return queryset.select_related('customer', 'provider').prefetch_related('record')

    @action(detail=False, methods=['get'], url_path='paginated')
    def paginated(self, request: Request) -> Response:
        query = AppointmentRecordQuerySerializer(data=request.query_params.dict())
        duplicates = {
            field: ['參數不可重複。'] for field in query.fields
            if len(request.query_params.getlist(field)) > 1
        }
        if duplicates:
            raise ValidationError(duplicates)
        query.is_valid(raise_exception=True)
        params = query.validated_data

        queryset = self.get_queryset().filter(provider__shop_id=request.user.profile.shop_id)
        queryset = queryset.in_date_range(params.get('start_date'), params.get('end_date'))
        provider_id = params.get('provider_id', 'all')
        if provider_id != 'all':
            # 超過 BigAutoField 範圍的正整數也視為查無此人員。
            if len(provider_id) > 19 or int(provider_id) > 2**63 - 1:
                queryset = queryset.none()
            else:
                queryset = queryset.filter(provider_id=provider_id)
        if 'status' in params:
            queryset = queryset.filter(status=params['status'])

        paginator = Paginator(queryset, params['page_size'])
        try:
            page = paginator.page(params['page'])
        except InvalidPage:
            return Response({
                'code': 'page_out_of_range', 'detail': '指定頁碼超出範圍。',
                'count': paginator.count, 'total_pages': paginator.num_pages,
            }, status=status.HTTP_404_NOT_FOUND)

        url = request.build_absolute_uri()
        next_url = replace_query_param(url, 'page', page.next_page_number()) if page.has_next() else None
        previous_url = None
        if page.has_previous():
            previous_page = page.previous_page_number()
            previous_url = remove_query_param(url, 'page') if previous_page == 1 else replace_query_param(
                url, 'page', previous_page,
            )
        return Response({
            'count': paginator.count, 'page': page.number, 'page_size': paginator.per_page,
            'total_pages': paginator.num_pages, 'next': next_url, 'previous': previous_url,
            'results': self.get_serializer(page.object_list, many=True).data,
        })

    def perform_create(self, serializer):
        serializer.save(shop_id=self.request.user.profile.shop_id)

    def perform_destroy(self, instance):
        delete_appointment(instance.pk, shop_id=self.request.user.profile.shop_id)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['staff_edit'] = self.request.user.profile.role == UserRole.STAFF
        return context

class DesignPriceItemViewSet(ShopAccessMixin, viewsets.ModelViewSet):
    """
    美甲店設計款菜單維護 API
    GET, POST, PUT, DELETE /api/admin/design-prices/
    """
    serializer_class = DesignPriceItemSerializer
    staff_actions = {'list', 'retrieve'}

    def get_queryset(self):
        return self.for_current_shop(DesignPriceItem.objects.all()).order_by('category', 'sort_order')

    def perform_create(self, serializer):
        serializer.save(shop_id=self.request.user.profile.shop_id)

    # =========================================================================
    # 💡 最佳化：對應前端 batchUpdateDesignPrices 的極速批次處理端點
    # 對應路由: POST /api/admin/design-prices/batch/
    # =========================================================================
    @action(detail=False, methods=['post'], url_path='batch')
    def batch_update(self, request):
        data = request.data
        deleted_ids = data.get('deleted_ids', [])
        items_data = data.get('items', [])

        shop_id = request.user.profile.shop_id
        price_items = self.get_queryset()

        try:
            with transaction.atomic():
                update_ids = {int(item['id']) for item in items_data if item.get('id')}
                requested_ids = update_ids | {int(item_id) for item_id in deleted_ids}
                found_ids = set(price_items.filter(pk__in=requested_ids).values_list('pk', flat=True))
                if requested_ids != found_ids:
                    raise NotFound()

                # -------------------------------------------------------------
                # 1. 批次刪除 (僅 1 次 SQL)
                # -------------------------------------------------------------
                if deleted_ids:
                    price_items.filter(id__in=deleted_ids).delete()

                # 分離「要更新」與「要新增」的資料
                update_items_data = [i for i in items_data if i.get('id')]
                create_items_data = [i for i in items_data if not i.get('id')]

                # -------------------------------------------------------------
                # 2. 批次更新 (僅 1 次 SELECT + 1 次 bulk_update SQL)
                # -------------------------------------------------------------
                if update_items_data:
                    # 💡 in_bulk 一口氣撈出所有要修改的紀錄 (字典格式: {id: obj})
                    existing_map = price_items.in_bulk(update_ids)
                    
                    to_update_objs = []
                    for item in update_items_data:
                        db_item = existing_map.get(int(item['id']))
                        if db_item:
                            # 只在記憶體中修改屬性，絕對不呼叫 db_item.save()！
                            db_item.category = item.get('category', db_item.category)
                            db_item.name = item.get('name', db_item.name)
                            db_item.price = item.get('price', db_item.price)
                            db_item.sort_order = item.get('sort_order', db_item.sort_order)
                            db_item.is_active = item.get('is_active', db_item.is_active)
                            to_update_objs.append(db_item)

                    if to_update_objs:
                        # 💡 批次寫入資料庫
                        DesignPriceItem.objects.bulk_update(
                            to_update_objs,
                            fields=['category', 'name', 'price', 'sort_order', 'is_active']
                        )

                # -------------------------------------------------------------
                # 3. 批次新增 (僅 1 次 bulk_create SQL)
                # -------------------------------------------------------------
                if create_items_data:
                    to_create_objs = [
                        DesignPriceItem(
                            shop_id=shop_id,
                            category=item.get('category'),
                            name=item.get('name'),
                            price=item.get('price', 0),
                            sort_order=item.get('sort_order', 1),
                            is_active=item.get('is_active', True)
                        )
                        for item in create_items_data
                        if item.get('name') and item.get('category')
                    ]
                    if to_create_objs:
                        # 💡 批次寫入資料庫
                        DesignPriceItem.objects.bulk_create(to_create_objs)

            return Response({'message': '批次更新成功'}, status=status.HTTP_200_OK)

        except NotFound:
            raise
        except Exception as e:
            return Response({'error': f'批次更新失敗: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class PublicBookingNoticeView(APIView):
    authentication_classes = ()
    permission_classes = (PublicAccess,)

    @property
    def default_response_headers(self) -> dict:
        return {**super().default_response_headers, 'Cache-Control': 'no-store'}

    def get(self, request: Request, shop_id: int) -> Response:
        content = get_public_booking_notice(shop_id) if 0 < shop_id <= MAX_SHOP_ID else None
        if content is None:
            return Response({'detail': '找不到指定的店家。', 'code': 'shop_not_found'}, status=status.HTTP_404_NOT_FOUND)
        return Response({'content': content})


class AdminBookingNoticeView(APIView):
    permission_classes = (IsShopManager,)
    parser_classes = (JSONParser,)

    @property
    def default_response_headers(self) -> dict:
        return {**super().default_response_headers, **PRIVATE_NO_STORE}

    def get(self, request: Request) -> Response:
        notice = BookingNotice.objects.filter(shop_id=request.user.profile.shop_id).first()
        return Response(booking_notice_state(notice))

    def put(self, request: Request) -> Response:
        serializer = BookingNoticeWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        notice = save_booking_notice(
            request.user.profile.shop_id, serializer.validated_data['content'], updated_by_id=request.user.pk,
        )
        return Response(booking_notice_state(notice))

    def delete(self, request: Request) -> Response:
        reset_booking_notice(request.user.profile.shop_id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ReplyTemplateViewSet(viewsets.ViewSet):
    permission_classes = (IsShopManager,)
    parser_classes = (JSONParser,)

    def get_permissions(self) -> list[BasePermission]:
        if self.action == 'list':
            return [IsShopMember()]
        return super().get_permissions()

    @staticmethod
    def get_definition(template_key: str) -> ReplyTemplateDefinition:
        definition = REPLY_TEMPLATE_DEFINITIONS.get(template_key)
        if definition is None:
            raise NotFound('找不到指定的回覆範本。')
        return definition

    def list(self, request: Request) -> Response:
        shop_id = request.user.profile.shop_id
        serializer = ReplyTemplateListItemSerializer(list_reply_templates(shop_id), many=True)
        return Response({'shop_id': shop_id, 'templates': serializer.data}, headers=PRIVATE_NO_STORE)

    def update(self, request: Request, template_key: str) -> Response:
        definition = self.get_definition(template_key)
        serializer = ReplyTemplateWriteSerializer(data=request.data, context={'variables': definition.variables})
        serializer.is_valid(raise_exception=True)
        template, _ = ReplyTemplate.objects.update_or_create(
            shop_id=request.user.profile.shop_id,
            template_key=template_key,
            defaults={'content': serializer.validated_data['content'], 'updated_by': request.user},
        )
        return Response(ReplyTemplateUpdateResultSerializer(template).data, headers=PRIVATE_NO_STORE)

    def destroy(self, request: Request, template_key: str) -> Response:
        self.get_definition(template_key)
        ReplyTemplate.objects.filter(shop_id=request.user.profile.shop_id, template_key=template_key).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class AppointmentDesignQuoteViewSet(ShopAccessMixin, viewsets.ViewSet):
    """
    單一預約單的結帳快照 API 
    因為這與 Appointment 是一對一，用自訂 ViewSet 處理 Retrieve 與 Save 會更乾淨。
    """
    staff_actions = {'retrieve', 'save_quote'}

    def get_appointment(self, appointment_id: int, *, for_update: bool = False) -> Appointment:
        appointments = self.for_current_shop(Appointment.objects.all(), provider_field='provider_id')
        if for_update:
            appointments = appointments.select_for_update()
        return get_object_or_404(appointments, id=appointment_id)

    def retrieve(self, request, appointment_id=None):
        """
        取得特定預約單的結帳快照
        GET /api/admin/appointments/{appointment_id}/quote/
        """
        appointment = self.get_appointment(appointment_id)
        
        try:
            quote = appointment.design_quote
            serializer = AppointmentDesignQuoteSerializer(quote)
            return Response(serializer.data)
        except AppointmentDesignQuote.DoesNotExist:
            # 如果這張單還沒有結帳紀錄，回傳 404 或空資料讓前端初始化
            return Response({"detail": "尚無結帳紀錄", "has_quote": False}, status=status.HTTP_404_NOT_FOUND)

    @transaction.atomic
    def save_quote(self, request, appointment_id=None):
        appointment = self.get_appointment(appointment_id, for_update=True)
        quote = AppointmentDesignQuote.objects.select_for_update().filter(appointment=appointment).first()
        serializer = AppointmentDesignQuoteSerializer(
            quote, data=request.data, partial=quote is not None, context={'appointment': appointment},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save(shop_id=appointment.shop_id)
        return Response(serializer.data, status=status.HTTP_200_OK)
