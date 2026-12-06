# booking/views.py
import datetime
import logging
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.response import Response
from django.db import transaction
from django.shortcuts import get_object_or_404
from accounts.models import UserRole
from accounts.permissions import CanEditServiceRecord, ShopAccessMixin
from .models import Provider, ProviderShift, Appointment, ServiceItem, DesignPriceItem, AppointmentDesignQuote
from .services import delete_appointment
from .serializers import (
    ProviderSerializer, ProviderShiftSerializer,
    AppointmentCreateSerializer, 
    AdminCalendarAppointmentSerializer, 
    AdminServiceItemSerializer, 
    AdminProviderOptionSerializer, 
    AdminAppointmentWithRecordSerializer,
    ServiceItemSerializer,
    DesignPriceItemSerializer, AppointmentDesignQuoteSerializer
)
from notifications.services.line_service import notify_new_appointment_to_group

logger = logging.getLogger(__name__)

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
        
        services_queryset = provider.provided_services.filter(shop_id=provider.shop_id)
        
        serializer = ServiceItemSerializer(services_queryset, many=True)
        return Response(serializer.data)
    
    @action(detail=True, methods=['get'], url_path='available_slots')
    def available_slots(self, request, pk=None):
        """
        URL 範例: GET /api/providers/{id}/available_slots/?date=2026-07-18&service_ids[]=1&service_ids[]=2&addon_ids[]=3
        攔截前端帶來的日期、多選主服務與多選加購項 ID，丟入升級版防撞演算法計算
        """
        provider = self.get_object()
        date_str = request.query_params.get('date')
        
        # 抓取多選主服務 ID 陣列，並相容舊版單一 service_id
        raw_service_ids = request.query_params.getlist('service_ids[]') or request.query_params.getlist('service_ids')
        if not raw_service_ids and request.query_params.get('service_id'):
            raw_service_ids = [request.query_params.get('service_id')]

        # 抓取加購項 ID 陣列
        raw_addon_ids = request.query_params.getlist('addon_ids[]') or request.query_params.getlist('addon_ids')

        # 1. 安全防禦：檢查主參數
        if not date_str or not raw_service_ids:
            return Response({"error": "請提供 date 與 service_ids 參數"}, status=400)

        # 2. 安全防禦：轉換日期
        try:
            target_date = datetime.date.fromisoformat(date_str)
        except ValueError:
            return Response({"error": "日期格式錯誤，請使用 YYYY-MM-DD"}, status=400)

        # 💡 3. 安全轉型：轉為數字陣列，防止惡意字串引發 500 錯誤
        try:
            service_ids = [int(x) for x in raw_service_ids if str(x).isdigit()]
            addon_ids = [int(x) for x in raw_addon_ids if str(x).isdigit()]
        except ValueError:
            return Response({"error": "服務項目 ID 必須為數字"}, status=400)

        # 4. 撈出所有指定的主服務品項物件
        services = ServiceItem.objects.filter(shop_id=provider.shop_id)
        service_items = list(services.filter(id__in=service_ids, is_addon=False))
        if not service_items:
            return Response({"error": "找不到指定的主服務項目，或選擇的品項屬於加購項"}, status=400)

        # 5. 撈出所有實體加購項物件
        addon_items = []
        if addon_ids:
            addon_items = list(services.filter(id__in=addon_ids, is_addon=True))

        # 6. 呼叫 Model 核心演算法 (傳入多選主服務列表 + 加購列表)
        available_slots = provider.get_available_slots(target_date, service_items, addon_items)
        
        return Response(available_slots)
    @action(detail=True, methods=['get'], url_path='month_availability')
    def month_availability(self, request, pk=None):
        """URL 範例: GET

        /api/providers/{id}/month_availability/?year=2026&month=8&service_ids[]=1&service_ids[]=2&addon_ids[]=3
        查詢整月每日空檔狀態 (AVAILABLE / FULL / OFF / PAST)
        """
        provider = self.get_object()
        year = request.query_params.get('year')
        month = request.query_params.get('month')

        # 抓取多選主服務 ID 與加購項 ID
        raw_service_ids = request.query_params.getlist(
            'service_ids[]'
        ) or request.query_params.getlist('service_ids')
        if not raw_service_ids and request.query_params.get('service_id'):
            raw_service_ids = [request.query_params.get('service_id')]

        raw_addon_ids = request.query_params.getlist(
            'addon_ids[]'
        ) or request.query_params.getlist('addon_ids')

        # 1. 參數檢查
        if not year or not month or not raw_service_ids:
            return Response(
                {'error': '請提供 year, month 與 service_ids 參數'}, status=400
            )

        try:
            year = int(year)
            month = int(month)
            if not (1 <= month <= 12):
                raise ValueError
        except ValueError:
            return Response({'error': '年份或月份格式錯誤'}, status=400)

        # 2. 轉換服務 ID
        try:
            service_ids = [int(x) for x in raw_service_ids if str(x).isdigit()]
            addon_ids = [int(x) for x in raw_addon_ids if str(x).isdigit()]
        except ValueError:
            return Response({'error': '服務項目 ID 必須為數字'}, status=400)

        # 3. 撈取服務品項物件
        services = ServiceItem.objects.filter(shop_id=provider.shop_id)
        service_items = list(services.filter(id__in=service_ids, is_addon=False))
        if not service_items:
            return Response({'error': '找不到指定的主服務項目'}, status=400)

        addon_items = []
        if addon_ids:
            addon_items = list(services.filter(id__in=addon_ids, is_addon=True))

        # 4. 呼叫 Model 方法取得整月狀態
        data = provider.get_month_availability(
            year, month, service_items, addon_items
        )
        return Response(data)

class ProviderShiftViewSet(ShopAccessMixin, viewsets.ModelViewSet):
    queryset = ProviderShift.objects.all()
    serializer_class = ProviderShiftSerializer
    staff_actions = {'list', 'retrieve'}

    def get_queryset(self):
        queryset = self.for_current_shop(
            self.queryset, shop_field='provider__shop_id', provider_field='provider_id'
        )
        provider_id = self.request.query_params.get('provider_id')
        start_date = self.request.query_params.get('start_date')
        end_date = self.request.query_params.get('end_date')

        if provider_id and provider_id != 'all':
            queryset = queryset.filter(provider_id=provider_id)
        
        if start_date:
            queryset = queryset.filter(date__gte=start_date)
            
        if end_date:
            queryset = queryset.filter(date__lte=end_date)

        return queryset.order_by('date', 'provider_id')

    @action(detail=False, methods=['post'], url_path='batch')
    def batch_save(self, request):
        """
        整月批次排班 / 多日批次排班端點（支援 bulk 高效能寫入）
        """
        data = request.data
        provider_id = data.get('provider_id')
        shifts_data = data.get('shifts', [])

        if not provider_id or not shifts_data:
            return Response(
                {"error": "請提供 provider_id 與 shifts 資料陣列"}, 
                status=status.HTTP_400_BAD_REQUEST
            )

        provider = get_object_or_404(self.for_current_shop(Provider.objects.all()), id=provider_id)

        try:
            with transaction.atomic():
                # 1. 整理前端傳入的所有有效日期
                valid_shifts = [s for s in shifts_data if s.get('date')]
                incoming_dates = [s['date'] for s in valid_shifts]

                # 2. 💡 一次性查詢已存在的班表（以 date 為 key 的 dictionary）
                existing_shifts = ProviderShift.objects.filter(
                    provider=provider, 
                    date__in=incoming_dates
                )
                existing_map = {str(s.date): s for s in existing_shifts}

                to_update_objs = []
                to_create_objs = []

                # 3. 記憶體中分流：要更新 vs 要新增
                for shift_item in valid_shifts:
                    date_str = str(shift_item.get('date'))
                    is_off = shift_item.get('is_off', False)
                    start_time = shift_item.get('start_time') if not is_off else None
                    end_time = shift_item.get('end_time') if not is_off else None
                    break_times = shift_item.get('break_times', []) if not is_off else []

                    if date_str in existing_map:
                        # 更新既有班表物件屬性
                        db_shift = existing_map[date_str]
                        db_shift.start_time = start_time
                        db_shift.end_time = end_time
                        db_shift.is_off = is_off
                        db_shift.break_times = break_times
                        to_update_objs.append(db_shift)
                    else:
                        # 準備新增的班表物件
                        to_create_objs.append(
                            ProviderShift(
                                provider=provider,
                                date=date_str,
                                start_time=start_time,
                                end_time=end_time,
                                is_off=is_off,
                                break_times=break_times
                            )
                        )

                # 4. 💡 執行批次寫入（各 1 次 SQL）
                if to_update_objs:
                    ProviderShift.objects.bulk_update(
                        to_update_objs,
                        fields=['start_time', 'end_time', 'is_off', 'break_times']
                    )

                if to_create_objs:
                    ProviderShift.objects.bulk_create(to_create_objs)

            return Response({"message": "排班資料批次儲存成功"}, status=status.HTTP_200_OK)

        except Exception as e:
            return Response(
                {"error": f"排班儲存失敗: {str(e)}"}, 
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
        
class AppointmentViewSet(ShopAccessMixin, viewsets.ModelViewSet):
    """預約訂單視圖 (大堂經理)

    負責接收前端的預約請求。
    """

    queryset = Appointment.objects.all()
    serializer_class = AppointmentCreateSerializer
    public_actions = {'create'}
    staff_actions = {'list', 'retrieve'}

    def get_queryset(self):
        return self.for_current_shop(self.queryset, provider_field='provider_id')

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if self.action in {'update', 'partial_update'}:
            context['shop_id'] = self.request.user.profile.shop_id
        return context

    def perform_destroy(self, instance):
        delete_appointment(instance.pk, shop_id=self.request.user.profile.shop_id)

    def perform_create(self, serializer):
        # 1. 寫入資料庫並取得 appointment 實例
        appointment = serializer.save()

        # 2. 呼叫服務推播 Flex 卡片至 LINE 工作群組
        try:
            success = notify_new_appointment_to_group(appointment)
            if success:
                logger.info(
                    f'✅ 預約單 #{appointment.id} 成功發送 LINE 群組推播'
                )
            else:
                logger.warning(
                    f'⚠️ 預約單 #{appointment.id} 發送 LINE 群組推播失敗（請確認 Log）'
                )
        except Exception as e:
            # 保護機制：推播即便爆掉也不中斷顧客預約成功流程
            logger.error(
                f'❌ LINE 群組通知執行異常 (預約單 #{appointment.id}): {str(e)}'
            )

class MerchantAdminViewSet(ShopAccessMixin, viewsets.ViewSet):
    """
    業主管理後台核心 API
    """
    staff_actions = {'calendar_appointments', 'dashboard_stats'}

    @action(detail=False, methods=['get'], url_path='calendar')
    def calendar_appointments(self, request):
        """1. 行事曆區間資料"""
        start_date = request.query_params.get('start_date')
        end_date = request.query_params.get('end_date')
        shop_id = request.user.profile.shop_id
        provider_id = request.query_params.get('provider_id') # 💡 抓取選定的美甲師 ID

        if not start_date or not end_date:
            return Response({"error": "請提供 start_date 與 end_date"}, status=400)

        appointments = self.for_current_shop(Appointment.objects.all(), provider_field='provider_id')
        queryset = appointments.for_shop_calendar(shop_id, start_date, end_date, provider_id)
        serializer = AdminCalendarAppointmentSerializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'], url_path='stats')
    def dashboard_stats(self, request):
        """2. 看板營收指標"""
        shop_id = request.user.profile.shop_id
        provider_id = request.query_params.get('provider_id') # 💡 抓取選定的美甲師 ID
        
        appointments = self.for_current_shop(Appointment.objects.all(), provider_field='provider_id')
        stats_data = appointments.get_dashboard_stats(shop_id, provider_id)
        return Response(stats_data)


class AdminServiceItemViewSet(ShopAccessMixin, viewsets.ModelViewSet):
    """
    業主後台專用：服務品項系統 CRUD（網域隔離）
    """
    serializer_class = AdminServiceItemSerializer
    
    def get_queryset(self):
        return self.for_current_shop(ServiceItem.objects.all())\
            .prefetch_related('providers')\
            .order_by('is_addon', 'category', '-id')

    def perform_create(self, serializer):
        serializer.save(shop_id=self.request.user.profile.shop_id)

    @action(detail=False, methods=['get'], url_path='provider_options')
    def provider_options(self, request):
        queryset = self.for_current_shop(Provider.objects.all()).order_by('id')
        serializer = AdminProviderOptionSerializer(queryset, many=True)
        return Response(serializer.data)


class AdminAppointmentRecordViewSet(ShopAccessMixin, viewsets.ModelViewSet):
    """
    業主後台專用：預約單與一對一美甲紀錄 (CRUD)
    """
    serializer_class = AdminAppointmentWithRecordSerializer
    staff_actions = {'list', 'retrieve'}

    def get_permissions(self):
        if self.action in {'update', 'partial_update'}:
            return [CanEditServiceRecord()]
        return super().get_permissions()

    def get_queryset(self):
        return self.for_current_shop(Appointment.objects.all(), provider_field='provider_id')\
            .select_related('customer', 'provider')\
            .prefetch_related('services', 'addons', 'record')\
            .order_by('-id')

    def perform_create(self, serializer):
        serializer.save(shop_id=self.request.user.profile.shop_id)

    def perform_destroy(self, instance):
        delete_appointment(instance.pk, shop_id=self.request.user.profile.shop_id)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['record_only'] = self.request.user.profile.role == UserRole.STAFF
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


class AppointmentDesignQuoteViewSet(ShopAccessMixin, viewsets.ViewSet):
    """
    單一預約單的結帳快照 API 
    因為這與 Appointment 是一對一，用自訂 ViewSet 處理 Retrieve 與 Save 會更乾淨。
    """
    staff_actions = {'retrieve', 'save_quote'}

    def get_appointment(self, appointment_id: int) -> Appointment:
        appointments = self.for_current_shop(Appointment.objects.all(), provider_field='provider_id')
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

    def save_quote(self, request, appointment_id=None):
        """
        新增或覆寫結帳快照 (使用 PUT 或 POST 皆可)
        PUT /api/admin/appointments/{appointment_id}/quote/
        """
        appointment = self.get_appointment(appointment_id)
        
        # 檢查是否已有快照
        if hasattr(appointment, 'design_quote'):
            # 更新現有快照
            serializer = AppointmentDesignQuoteSerializer(
                appointment.design_quote, 
                data=request.data, 
                partial=True
            )
        else:
            # 建立新快照，並透過 context 把 appointment 傳進 Serializer
            serializer = AppointmentDesignQuoteSerializer(
                data=request.data, 
                context={'appointment': appointment}
            )

        if serializer.is_valid():
            serializer.save(shop=appointment.shop)
            return Response(serializer.data, status=status.HTTP_200_OK)
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
