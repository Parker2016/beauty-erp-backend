import re
from collections.abc import Mapping
from datetime import date
from typing import Callable

from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.exceptions import NotFound

from accounts.models import UserRole
from .availability import TAIPEI, breaks_within_shift, parse_break_times
from .managers import parse_taipei_date_bound
from .models import (
    Appointment, AppointmentDesignItem, AppointmentDesignQuote, Customer,
    DesignPriceItem, Provider, ProviderShift, ReplyTemplate, ScheduleBlock, ServiceItem, ServiceRecord,
)
from .reply_templates import REPLY_TEMPLATE_VARIABLE_PATTERN
from .services import BOOKING_NOTICE_LIMITS, CalendarBusyBlock, create_booking, update_booking, update_appointment_record


def _write_appointment(write: Callable[..., Appointment], *args, **kwargs) -> Appointment:
    try:
        return write(*args, **kwargs)
    except ValidationError as error:
        raise serializers.ValidationError(error.message_dict) from error

# ==========================================
# GET 專用：讀取嵌套 (Read Nested)
# ==========================================

class ServiceItemSerializer(serializers.ModelSerializer):
    """服務項目，負責在 Provider 中被嵌套顯示"""
    class Meta:
        model = ServiceItem
        fields = [
            'id', 
            'name', 
            'duration_minutes', 
            'price', 
            'description',
            'price_type',
            'is_addon',
            'category'
        ]


class ProviderServiceItemSerializer(ServiceItemSerializer):
    class Meta(ServiceItemSerializer.Meta):
        fields = [*ServiceItemSerializer.Meta.fields, 'sort_order']
        read_only_fields = ['sort_order']


class ProviderSerializer(serializers.ModelSerializer):
    """人員序列化器 (支援 CRUD 完整欄位)"""
    shop_id = serializers.IntegerField(write_only=True, required=False, default=1)

    class Meta:
        model = Provider
        fields = ['id', 'name', 'is_manager', 'shop_id']

# ==========================================
# POST 專用：寫入扁平 (Write Flat) 與防超賣驗證
# ==========================================

class AppointmentCreateSerializer(serializers.ModelSerializer):
    """
    前端建立預約專用（支援 LINE UID 自動建檔與多選服務）
    """
    provider_id = serializers.IntegerField(write_only=True)
    
    # 💡 1. 配合你的 Model，改收 line_uid
    line_uid = serializers.CharField(write_only=True)
    line_display_name = serializers.CharField(write_only=True, required=False, allow_blank=True)
    customer_name = serializers.CharField(write_only=True, required=False, allow_blank=True)
    customer_phone = serializers.CharField(write_only=True, required=False, allow_blank=True)
    customer_email = serializers.EmailField(write_only=True, required=False, allow_blank=True)
    
    service_ids = serializers.ListField(
        child=serializers.IntegerField(),
        write_only=True
    )
    
    addon_ids = serializers.ListField(
        child=serializers.IntegerField(), 
        write_only=True, 
        required=False, 
        default=list
    )

    class Meta:
        model = Appointment
        fields = [
            'id', 'provider_id', 'service_ids', 'addon_ids', 
            'line_uid', 'line_display_name', 'customer_name', 'customer_phone', 'customer_email',
            'start_time', 'memo', 'status', 'final_price'
        ]
        read_only_fields = ['id', 'status', 'final_price']

    def create(self, validated_data):
        return _write_appointment(create_booking, validated_data, expected_shop_id=self.context.get('expected_shop_id'))

    def update(self, instance, validated_data):
        return _write_appointment(
            update_booking, instance.pk, validated_data,
            shop_id=self.context.get('shop_id', instance.shop_id),
        )


class AppointmentDetailSerializer(AppointmentCreateSerializer):
    class Meta(AppointmentCreateSerializer.Meta):
        fields = [*AppointmentCreateSerializer.Meta.fields, 'payment_method']
        read_only_fields = [*AppointmentCreateSerializer.Meta.read_only_fields, 'payment_method']


class AdminCalendarCustomerSerializer(serializers.ModelSerializer):
    """管理端專用：客人基本資料"""
    class Meta:
        model = Customer
        fields = ['id', 'name', 'line_display_name', 'phone']

class AdminCalendarServiceItemSerializer(serializers.ModelSerializer):
    """管理端專用：服務項目摘要"""
    class Meta:
        model = ServiceItem
        fields = ['id', 'name', 'price', 'duration_minutes']

class AdminCalendarAppointmentSerializer(serializers.ModelSerializer):
    """
    管理端行事曆專用：高密度嵌套讀取
    """
    customer = AdminCalendarCustomerSerializer(read_only=True)
    services = AdminCalendarServiceItemSerializer(many=True, read_only=True)
    addons = AdminCalendarServiceItemSerializer(many=True, read_only=True)
    provider_name = serializers.CharField(source='provider.name', read_only=True)

    class Meta:
        model = Appointment
        fields = [
            'id', 'customer', 'services', 'provider_name',
            'start_time', 'end_time', 'status', 'memo',
            'addons', 'final_price', 'payment_method'
        ]


class StaffCalendarAppointmentSerializer(AdminCalendarAppointmentSerializer):
    kind = serializers.ReadOnlyField(default='appointment')
    provider_id = serializers.IntegerField(read_only=True)
    can_edit = serializers.ReadOnlyField(default=True)

    class Meta(AdminCalendarAppointmentSerializer.Meta):
        fields = [*AdminCalendarAppointmentSerializer.Meta.fields, 'kind', 'provider_id', 'can_edit']


class StaffCalendarBusySerializer(serializers.Serializer):
    kind = serializers.ReadOnlyField(default='busy')
    event_key = serializers.SerializerMethodField()
    provider_id = serializers.IntegerField(read_only=True)
    provider_name = serializers.CharField(read_only=True)
    start_time = serializers.DateTimeField(read_only=True, default_timezone=TAIPEI)
    end_time = serializers.DateTimeField(read_only=True, default_timezone=TAIPEI)
    can_edit = serializers.ReadOnlyField(default=False)
    final_price = serializers.ReadOnlyField(default=None)
    payment_method = serializers.ReadOnlyField(default=None)
    memo = serializers.ReadOnlyField(default=None)
    customer = serializers.ReadOnlyField(default=None)
    services = serializers.ReadOnlyField(default=list)
    addons = serializers.ReadOnlyField(default=list)

    def get_event_key(self, block: CalendarBusyBlock) -> str:
        return f'busy:{block.provider_id}:{block.start_time.isoformat()}'


class CalendarScheduleBlockSerializer(serializers.ModelSerializer):
    kind = serializers.ReadOnlyField(default='block')
    event_key = serializers.SerializerMethodField()
    provider_id = serializers.IntegerField(read_only=True)
    provider_name = serializers.CharField(source='provider.name', read_only=True)
    start_time = serializers.DateTimeField(read_only=True, default_timezone=TAIPEI)
    end_time = serializers.DateTimeField(read_only=True, default_timezone=TAIPEI)
    can_edit = serializers.ReadOnlyField(default=True)

    class Meta:
        model = ScheduleBlock
        fields = ('id', 'kind', 'event_key', 'provider_id', 'provider_name', 'start_time', 'end_time',
                  'title', 'memo', 'can_edit')

    def get_event_key(self, block: ScheduleBlock) -> str:
        return f'block:{block.pk}'


class ScheduleBlockSerializer(CalendarScheduleBlockSerializer):
    shop_id = serializers.IntegerField(read_only=True)
    created_by_id = serializers.IntegerField(read_only=True)
    created_at = serializers.DateTimeField(read_only=True, default_timezone=TAIPEI)
    updated_at = serializers.DateTimeField(read_only=True, default_timezone=TAIPEI)

    class Meta(CalendarScheduleBlockSerializer.Meta):
        fields = (*CalendarScheduleBlockSerializer.Meta.fields, 'shop_id', 'created_by_id', 'created_at', 'updated_at')


class ScheduleBlockDateTimeField(serializers.DateTimeField):
    timestamp_pattern = re.compile(
        r'[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]'
        r'(?::[0-5][0-9](?:\.([0-9]+))?)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])',
    )

    def to_internal_value(self, value):
        match = self.timestamp_pattern.fullmatch(value) if isinstance(value, str) else None
        if match is None:
            raise serializers.ValidationError('請提供含時區的 ISO 8601 時間。')
        if match[1] and match[1].strip('0'):
            raise serializers.ValidationError('請輸入整分鐘時間，秒與小數秒必須為 0。')
        return super().to_internal_value(value)


class ScheduleBlockWriteSerializer(serializers.Serializer):
    provider_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    start_time = ScheduleBlockDateTimeField(default_timezone=TAIPEI)
    end_time = ScheduleBlockDateTimeField(default_timezone=TAIPEI)
    title = serializers.CharField(max_length=ScheduleBlock._meta.get_field('title').max_length)
    memo = serializers.CharField(
        max_length=ScheduleBlock._meta.get_field('memo').max_length, required=False, allow_blank=True,
        trim_whitespace=False,
    )

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            errors = {field: ['此欄位不可寫入。'] for field in sorted(data.keys() - self.fields.keys())}
            errors.update({field: ['請輸入文字。'] for field in ('title', 'memo')
                           if field in data and not isinstance(data[field], str)})
            if errors:
                raise serializers.ValidationError(errors)
        return super().to_internal_value(data)


class AdminProviderOptionSerializer(serializers.ModelSerializer):
    """管理後台下拉選單/複選框專用：極輕量美甲師資訊"""
    class Meta:
        model = Provider
        fields = ['id', 'name']


class CalendarProviderOptionSerializer(AdminProviderOptionSerializer):
    is_manager = serializers.SerializerMethodField()

    class Meta(AdminProviderOptionSerializer.Meta):
        fields = [*AdminProviderOptionSerializer.Meta.fields, 'is_manager']

    def get_is_manager(self, provider: Provider) -> bool:
        profile = getattr(provider, 'user_profile', None)
        if profile is not None and profile.shop_id == provider.shop_id:
            return profile.role == UserRole.MANAGER
        return provider.is_manager


MAX_SERVICE_SORT_ORDER = 2147483647


class AdminServiceItemSerializer(serializers.ModelSerializer):
    """
    管理後台服務品項 CRUD 專用 Serializer (完全體：支援彈性計價與加購分類)
    """
    # 讀取時：嵌套美甲師基本物件列表
    providers = AdminProviderOptionSerializer(many=True, read_only=True)
    sort_order = serializers.IntegerField(min_value=0, max_value=MAX_SERVICE_SORT_ORDER, required=False)
    
    # 寫入時：接收純數字陣列 (例如 [1, 2])，不與 Model 欄位直接衝突
    provider_ids = serializers.ListField(
        child=serializers.IntegerField(),
        write_only=True,
        required=False,
        help_text="傳入要綁定的美甲師 ID 陣列"
    )

    class Meta:
        model = ServiceItem
        fields = [
            'id', 'name', 'duration_minutes', 'price', 
            'description', 'providers', 'provider_ids', 'sort_order',
            # 💡 核心補強：釋放新欄位給後台管理介面進行寫入與修改
            'price_type',  # 💸 FIXED (固定) / STARTING (起價) / QUOTE (現場報價)
            'is_addon',    # ➕ True (加購項目) / False (主服務)
            'category'     # 💅 HAND (手部) / FOOT (足部) / PURE_REMOVAL (純卸甲) / ADDON (加購)
        ]
        read_only_fields = ['id']

    def validate_provider_ids(self, provider_ids):
        shop_id = self.context['request'].user.profile.shop_id
        found_ids = Provider.objects.filter(shop_id=shop_id, id__in=provider_ids)
        if found_ids.count() != len(set(provider_ids)):
            raise NotFound()
        return provider_ids

    @transaction.atomic
    def create(self, validated_data):
        # 1. 剝離出多對多的美甲師 ID 陣列
        provider_ids = validated_data.pop('provider_ids', [])
        
        # 2. 建立服務品項本體 (validated_data 此時會自動包含新加入的 price_type, is_addon, category)
        service_item = ServiceItem.objects.create(**validated_data)
        
        # 3. 同步寫入多對多關聯資料庫
        if provider_ids:
            providers = Provider.objects.filter(id__in=provider_ids, shop=service_item.shop)
            service_item.providers.set(providers)
            
        return service_item

    @transaction.atomic
    def update(self, instance, validated_data):
        instance = get_object_or_404(
            ServiceItem.objects.select_for_update(), pk=instance.pk,
            shop_id=self.context['request'].user.profile.shop_id,
        )
        # 1. 剝離出多對多的美甲師 ID 陣列
        provider_ids = validated_data.pop('provider_ids', None)
        
        # 2. 更新服務品項本體欄位 (super().update 會自動處理常規欄位的覆蓋)
        instance = super().update(instance, validated_data)
        
        # 3. 如果前端有傳這個陣列，就覆蓋更新多對多關聯
        if provider_ids is not None:
            providers = Provider.objects.filter(id__in=provider_ids, shop=instance.shop)
            instance.providers.set(providers)
            
        return instance


class ReorderIntegerField(serializers.IntegerField):
    def to_internal_value(self, data) -> int:
        if type(data) is not int:
            self.fail('invalid')
        return super().to_internal_value(data)


class ServiceReorderItemSerializer(serializers.Serializer):
    id = ReorderIntegerField(min_value=1, max_value=2**63 - 1)
    sort_order = ReorderIntegerField(min_value=0, max_value=MAX_SERVICE_SORT_ORDER)


class ServiceReorderSerializer(serializers.Serializer):
    items = ServiceReorderItemSerializer(many=True, allow_empty=False)

    def validate_items(self, items: list[dict]) -> list[dict]:
        if len({item['id'] for item in items}) != len(items):
            raise serializers.ValidationError('服務項目 ID 不可重複。')
        return items


class AppointmentRecordQuerySerializer(serializers.Serializer):
    positive_integer = r'0*[1-9][0-9]*'
    provider_id = serializers.RegexField(
        rf'\A(?:all|{positive_integer})\Z', required=False, trim_whitespace=False,
    )
    status = serializers.ChoiceField(choices=Appointment.STATUS_CHOICES, required=False)
    start_date = serializers.CharField(required=False, trim_whitespace=False)
    end_date = serializers.CharField(required=False, trim_whitespace=False)
    page = serializers.RegexField(rf'\A{positive_integer}\Z', default='1', trim_whitespace=False)
    page_size = serializers.RegexField(rf'\A{positive_integer}\Z', default='20', trim_whitespace=False)

    def validate_provider_id(self, value: str) -> str:
        return value.lstrip('0')

    def validate_page(self, value: str) -> str:
        return value.lstrip('0')

    @staticmethod
    def _validate_date(value: str, *, is_end: bool = False) -> date:
        try:
            return parse_taipei_date_bound(value, is_end=is_end)
        except ValueError as error:
            raise serializers.ValidationError(str(error)) from error

    def validate_start_date(self, value: str) -> date:
        return self._validate_date(value)

    def validate_end_date(self, value: str) -> date:
        return self._validate_date(value, is_end=True)

    def validate_page_size(self, value: str) -> int:
        digits = value.lstrip('0')
        if len(digits) > 3 or int(digits) > 100:
            raise serializers.ValidationError('每頁筆數須介於 1 到 100。')
        return int(digits)

    def validate(self, attrs: dict) -> dict:
        start, end = attrs.get('start_date'), attrs.get('end_date')
        if start is not None and end is not None and start > end:
            raise serializers.ValidationError({'end_date': '結束日期不可早於開始日期。'})
        return attrs


class AdminServiceRecordSerializer(serializers.ModelSerializer):
    """施作紀錄的扁平轉譯器"""
    id = serializers.IntegerField(required=False, allow_null=True)

    class Meta:
        model = ServiceRecord
        # 對齊前端傳入的材料色號與作品照網址
        fields = ['id', 'materials_note', 'image_url']


class AdminAppointmentWithRecordSerializer(serializers.ModelSerializer):
    """
    業主後台專用：預約狀態、多選主服務與施作紀錄的「一對一/多對多聯合寫入」序列化器 (完全體對齊版)
    """
    record = AdminServiceRecordSerializer(required=False, allow_null=True)
    shop_id = serializers.IntegerField(read_only=True)
    provider_id = serializers.IntegerField(read_only=True)
    payment_method = serializers.ChoiceField(
        choices=Appointment.PaymentMethod.choices, required=False, allow_null=True,
    )
    
    # 💡 1. 補齊：嵌套 customer 物件 (包含 id, name, phone)，讓 Modal 能顯示顧客電話
    customer = AdminCalendarCustomerSerializer(read_only=True)
    customer_name = serializers.CharField(source='customer.name', read_only=True)
    line_display_name = serializers.CharField(source='customer.line_display_name', read_only=True, default='')

    # 💡 2. 補齊：擔當美甲師名稱
    provider_name = serializers.CharField(source='provider.name', read_only=True)

    # 💡 3. 嵌套多選服務與加購項目 (採用帶有 price, duration_minutes 的 ServiceItemSerializer)
    services = ServiceItemSerializer(many=True, read_only=True)
    addons = ServiceItemSerializer(many=True, read_only=True)

    # 💡 4. 多對多主服務：接收前端 Modal 傳入的 ID 陣列 (例如 service_ids: [1, 2])
    service_ids = serializers.PrimaryKeyRelatedField(
        queryset=ServiceItem.objects.filter(is_addon=False),
        many=True,
        write_only=True,
        required=False,
        source='services'
    )

    class Meta:
        model = Appointment
        # 💡 全面對齊 AdminCalendarAppointmentSerializer 所需的所有完整欄位
        fields = [
            'id', 'shop_id', 'provider_id',
            'customer',        # 包含 name, phone 的顧客物件
            'customer_name',   # 平鋪版顧客姓名 (備用相容)
            'line_display_name', # LINE 暱稱
            'provider_name',   # 擔當美甲師名稱
            'services',        # 多選主服務陣列 (含 price, duration_minutes)
            'service_ids',     # 寫入用：服務 ID 陣列
            'addons',          # 多選加購陣列 (含 price, duration_minutes)
            'start_time',      # 開始時間
            'status',          # 預約狀態
            'memo',            # 客戶留言備註
            'final_price',     # 現場結帳實收金額
            'payment_method',  # 收款方式
            'record'           # 1:1 施作紀錄 (色號、款式照片)
        ]

    def get_fields(self):
        fields = super().get_fields()
        if self.context.get('staff_edit'):
            fields['start_time'].required = False
        return fields

    def validate_service_ids(self, services):
        shop_id = self.context['request'].user.profile.shop_id
        if any(service.shop_id != shop_id for service in services):
            raise NotFound()
        return services

    def create(self, validated_data):
        raise serializers.ValidationError({'detail': '請使用預約建立端點建立預約。'})

    def update(self, instance, validated_data):
        profile = self.context['request'].user.profile
        return _write_appointment(
            update_appointment_record, instance.pk, validated_data, shop_id=profile.shop_id,
            staff_provider_id=profile.provider_id if self.context.get('staff_edit') else None,
            partial_record=self.partial,
        )


class BookingNoticeObjectSerializer(serializers.Serializer):
    def to_internal_value(self, data: object) -> dict:
        if isinstance(data, Mapping):
            unknown = data.keys() - self.fields.keys()
            if unknown:
                raise serializers.ValidationError({field: ['此欄位不可寫入。'] for field in sorted(unknown)})
        return super().to_internal_value(data)


class BookingNoticeTextField(serializers.CharField):
    default_error_messages = {
        'invalid': '請輸入文字。',
        'blank': '請輸入文字。',
        'single_line': '標題只能有一行。',
        'max_length': '此欄位最多 {max_length} 字。',
    }

    def __init__(self, *, single_line: bool = False, **kwargs) -> None:
        self.single_line = single_line
        limit = BOOKING_NOTICE_LIMITS['max_title_length' if single_line else 'max_length']
        super().__init__(trim_whitespace=False, max_length=limit, **kwargs)

    def to_internal_value(self, data: object) -> str:
        if not isinstance(data, str):
            self.fail('invalid')
        text = data.replace('\r\n', '\n').replace('\r', '\n')
        if not text.strip():
            self.fail('blank')
        if self.single_line and text.splitlines() != [text]:
            self.fail('single_line')
        return text


class BookingNoticeSegmentSerializer(BookingNoticeObjectSerializer):
    text = BookingNoticeTextField()
    style = serializers.ChoiceField(
        choices=('strong', 'alert', 'underline', 'warning', 'muted', 'muted_strong'), required=False,
    )


class BookingNoticeBlockSerializer(BookingNoticeObjectSerializer):
    type = serializers.ChoiceField(choices=('paragraph', 'list', 'callout'))
    segments = BookingNoticeSegmentSerializer(many=True, allow_empty=False, required=False)
    items = serializers.ListField(
        child=BookingNoticeSegmentSerializer(many=True, allow_empty=False),
        allow_empty=False, max_length=BOOKING_NOTICE_LIMITS['max_list_items'], required=False,
    )

    def validate(self, attrs: dict) -> dict:
        required, forbidden = ('items', 'segments') if attrs['type'] == 'list' else ('segments', 'items')
        errors = {}
        if required not in attrs:
            errors[required] = ['此欄位為必填。']
        if forbidden in attrs:
            errors[forbidden] = ['此區塊類型不支援此欄位。']
        if errors:
            raise serializers.ValidationError(errors)
        return attrs


class BookingNoticeSectionSerializer(BookingNoticeObjectSerializer):
    title = BookingNoticeTextField(single_line=True)
    tone = serializers.ChoiceField(choices=('accent', 'neutral'))
    blocks = BookingNoticeBlockSerializer(
        many=True, allow_empty=False, max_length=BOOKING_NOTICE_LIMITS['max_blocks'],
    )


class BookingNoticeContentSerializer(BookingNoticeObjectSerializer):
    title = BookingNoticeTextField(single_line=True)
    sections = BookingNoticeSectionSerializer(
        many=True, allow_empty=False, max_length=BOOKING_NOTICE_LIMITS['max_sections'],
    )


class BookingNoticeWriteSerializer(BookingNoticeObjectSerializer):
    content = BookingNoticeContentSerializer()

    def validate_content(self, content: dict) -> dict:
        length = len(content['title'])
        for section in content['sections']:
            length += len(section['title'])
            for block in section['blocks']:
                items = block['items'] if block['type'] == 'list' else [block['segments']]
                length += sum(len(segment['text']) for segments in items for segment in segments)
        limit = BOOKING_NOTICE_LIMITS['max_length']
        if length > limit:
            raise serializers.ValidationError(f'注意事項最多 {limit} 字。')
        return content


class ReplyTemplateWriteSerializer(serializers.Serializer):
    content = serializers.CharField(
        max_length=ReplyTemplate.CONTENT_MAX_LENGTH, trim_whitespace=False,
        error_messages={'blank': '請輸入範本文案。', 'max_length': '範本文案最多 {max_length} 字。'},
    )

    def to_internal_value(self, data: object) -> dict[str, str]:
        if not isinstance(data, Mapping):
            return super().to_internal_value(data)

        errors = {field: ['此欄位不可寫入。'] for field in sorted(data.keys() - self.fields.keys())}
        if 'content' in data and not isinstance(data['content'], str):
            errors['content'] = ['請輸入文字。']
        if errors:
            raise serializers.ValidationError(errors)
        if 'content' in data:
            data = {'content': data['content'].replace('\r\n', '\n').replace('\r', '\n')}
        return super().to_internal_value(data)

    def validate_content(self, content: str) -> str:
        if not content.strip():
            raise serializers.ValidationError('請輸入範本文案。')

        variables = self.context['variables']
        unknown = sorted(set(REPLY_TEMPLATE_VARIABLE_PATTERN.findall(content)) - variables.keys())
        if unknown:
            tokens = '、'.join('{{' + name + '}}' for name in unknown)
            raise serializers.ValidationError(f'不支援的變數：{tokens}。')
        return content


class ReplyTemplateStateSerializer(serializers.Serializer):
    template_key = serializers.CharField()
    content = serializers.CharField()
    is_customized = serializers.BooleanField(default=True)
    updated_at = serializers.DateTimeField(allow_null=True)


class ReplyTemplateListItemSerializer(ReplyTemplateStateSerializer):
    label = serializers.CharField()
    default_content = serializers.CharField()
    max_length = serializers.IntegerField()
    variables = serializers.DictField(child=serializers.CharField())


class ReplyTemplateUpdateResultSerializer(ReplyTemplateStateSerializer):
    shop_id = serializers.IntegerField()


# ==========================================
# 1. 價目表模板管理 (Shop Settings)
# ==========================================
class DesignPriceItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = DesignPriceItem
        fields = ['id', 'category', 'name', 'price', 'sort_order', 'is_active']

# ==========================================
# 2. 結帳明細快照 (Quote Items)
# ==========================================
class AppointmentDesignItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = AppointmentDesignItem
        # 排除 quote，因為寫入時會由父層 (Quote) 自動綁定
        exclude = ['quote'] 

# ==========================================
# 3. 結帳總表快照 (Quote Master)
# ==========================================
class AppointmentDesignQuoteSerializer(serializers.ModelSerializer):
    # 💡 宣告嵌套的明細序列化器，many=True 代表這是一個陣列
    items = AppointmentDesignItemSerializer(many=True)

    class Meta:
        model = AppointmentDesignQuote
        fields = [
            'id', 'appointment', 'deposit', 'discount', 
            'subtotal', 'total_amount', 'formatted_receipt', 'items'
        ]
        # appointment 設為唯讀，由 URL 或 View 邏輯中帶入，防止被惡意竄改
        read_only_fields = ['appointment']

    def update(self, instance, validated_data):
        items_data = validated_data.pop('items', None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if items_data is not None:
            instance.items.all().delete()
            self.create_items(instance, items_data)
        return instance

    def create(self, validated_data):
        items_data = validated_data.pop('items', [])
        appointment = self.context['appointment']
        quote = AppointmentDesignQuote.objects.create(
            appointment=appointment,
            **validated_data
        )
        self.create_items(quote, items_data)
        return quote

    @staticmethod
    def create_items(quote: AppointmentDesignQuote, items_data: list[dict]) -> None:
        AppointmentDesignItem.objects.bulk_create([
            AppointmentDesignItem(quote=quote, **item_data) for item_data in items_data
        ])

class ProviderShiftSerializer(serializers.ModelSerializer):
    """
    美甲師班表序列化器（包含支援當日自訂休息時段 break_times）
    """
    class Meta:
        model = ProviderShift
        fields = ['id', 'provider', 'date', 'start_time', 'end_time', 'is_off', 'break_times']
        read_only_fields = ['id']

    def validate_provider(self, provider):
        if provider.shop_id != self.context['request'].user.profile.shop_id:
            raise NotFound()
        return provider

    def validate_date(self, value):
        if value == value.max:
            raise serializers.ValidationError('排班日期超出可用範圍。')
        return value

    def validate(self, data):
        is_off = data.get('is_off', getattr(self.instance, 'is_off', False))
        if is_off:
            if 'break_times' in data:
                try:
                    parse_break_times(data['break_times'])
                except ValueError as error:
                    raise serializers.ValidationError(str(error)) from error
            data.update(start_time=None, end_time=None, break_times=[])
            return data

        start_time = data.get('start_time', getattr(self.instance, 'start_time', None))
        end_time = data.get('end_time', getattr(self.instance, 'end_time', None))
        break_times = data.get('break_times', getattr(self.instance, 'break_times', []))
        if not start_time or not end_time:
            raise serializers.ValidationError('上班日必須填寫完整的上班與下班時間。')
        if start_time >= end_time:
            raise serializers.ValidationError('上班時間必須早於下班時間。')
        try:
            breaks_within_shift(break_times, start_time, end_time)
        except ValueError as error:
            raise serializers.ValidationError(str(error)) from error
        return data


class BatchProviderShiftSerializer(ProviderShiftSerializer):
    class Meta(ProviderShiftSerializer.Meta):
        # The view resolves the provider and checks dates for the whole batch.
        read_only_fields = ('id', 'provider')
        validators = []
