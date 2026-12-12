from typing import Optional

from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import QuerySet
from django.http import HttpRequest
from django.shortcuts import get_object_or_404
from import_export import resources
from import_export.admin import ImportExportModelAdmin
from accounts.models import UserProfile, UserRole
from .models import (
    Shop, Customer, Provider, ServiceItem, Appointment, ScheduleBlock, ServiceRecord,
    DesignPriceItem, AppointmentDesignQuote, AppointmentDesignItem
)
from .services import (
    ScheduleBlockConflict, delete_schedule_block, prepare_admin_appointment, prepare_schedule_block,
    schedule_blocks_for_profile,
)

@admin.register(Shop)
class ShopAdmin(admin.ModelAdmin):
    list_display = ('name', 'created_at')

@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = ('name', 'phone', 'shop', 'created_at')
    search_fields = ('name', 'phone')

@admin.register(Provider)
class ProviderAdmin(admin.ModelAdmin):
    list_display = ('name', 'is_manager', 'shop')

@admin.register(ServiceItem)
class ServiceItemAdmin(admin.ModelAdmin):
    list_display = ('id', 'name', 'price', 'price_type', 'duration_minutes', 'is_addon', 'sort_order', 'shop')
    list_editable = ('sort_order',)
    ordering = ('sort_order', 'id')
    list_filter = ('shop', 'is_addon', 'price_type')
    search_fields = ('name',)
    filter_horizontal = ('providers',)

    @staticmethod
    def _manager_shop_id(request: HttpRequest) -> Optional[int]:
        profile = getattr(request.user, 'profile', None)
        return profile.shop_id if profile and profile.role == UserRole.MANAGER else None

    def _has_shop_access(self, request: HttpRequest, obj: Optional[ServiceItem] = None) -> bool:
        if request.user.is_superuser:
            return True
        shop_id = self._manager_shop_id(request)
        return shop_id is not None and (obj is None or obj.shop_id == shop_id)

    def get_queryset(self, request: HttpRequest) -> QuerySet:
        queryset = super().get_queryset(request)
        if request.user.is_superuser:
            return queryset
        return queryset.filter(shop_id=self._manager_shop_id(request))

    def has_module_permission(self, request):
        return self._has_shop_access(request) and super().has_module_permission(request)

    def has_view_permission(self, request, obj=None):
        return self._has_shop_access(request, obj) and super().has_view_permission(request, obj)

    def has_add_permission(self, request):
        return self._has_shop_access(request) and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return self._has_shop_access(request, obj) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return self._has_shop_access(request, obj) and super().has_delete_permission(request, obj)

    def get_list_filter(self, request):
        filters = super().get_list_filter(request)
        return filters if request.user.is_superuser else tuple(field for field in filters if field != 'shop')

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'shop' and not request.user.is_superuser:
            shop_id = self._manager_shop_id(request)
            kwargs['queryset'] = Shop.objects.filter(pk=shop_id)
            kwargs['initial'] = shop_id
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        if db_field.name == 'providers' and not request.user.is_superuser:
            kwargs['queryset'] = Provider.objects.filter(shop_id=self._manager_shop_id(request))
        return super().formfield_for_manytomany(db_field, request, **kwargs)

    @transaction.atomic
    def changelist_view(self, request, extra_context=None):
        if request.method == 'POST' and '_save' in request.POST and self.has_change_permission(request):
            prefix = self.get_changelist_formset(request).get_default_prefix()
            submitted_ids = set(self._get_edited_object_pks(request, prefix))
            if submitted_ids:
                # 與 API 批次排序採相同鎖定順序，避免交叉鎖定。
                queryset = self._get_list_editable_queryset(request, prefix).select_for_update().order_by('pk')
                locked_ids = {str(pk) for pk in queryset.values_list('pk', flat=True)}
                if not submitted_ids.issubset(locked_ids):
                    raise PermissionDenied
        return super().changelist_view(request, extra_context)

    @transaction.atomic
    def save_model(self, request, obj, form, change):
        if not change:
            if not self.has_add_permission(request) or not self._has_shop_access(request, obj):
                raise PermissionDenied
            super().save_model(request, obj, form, change)
            return

        if not self.has_change_permission(request, obj):
            raise PermissionDenied
        get_object_or_404(self.get_queryset(request).select_for_update(), pk=obj.pk)
        fields = [field.name for field in self.model._meta.concrete_fields if field.name in form.changed_data]
        if fields:
            obj.save(update_fields=fields)


class AppointmentAdminForm(forms.ModelForm):
    class Meta:
        model = Appointment
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        end_time = self.fields.get('end_time')
        if end_time is not None:
            end_time.required = False
            end_time.disabled = True

    def clean(self) -> dict:
        data = super().clean()
        if not self.errors:
            data['end_time'] = prepare_admin_appointment(self.instance.pk, data)
        return data


@admin.register(Appointment)
class AppointmentAdmin(admin.ModelAdmin):
    form = AppointmentAdminForm
    list_display = (
        'id', 'customer', 'get_services', 'get_addons', 
        'start_time', 'final_price', 'payment_method', 'status', 'shop'
    )
    list_filter = ('status', 'payment_method', 'shop', 'start_time')
    search_fields = ('customer__name', 'customer__phone', 'id')
    raw_id_fields = ('customer', 'provider')
    filter_horizontal = ('services', 'addons')

    def get_queryset(self, request) -> QuerySet:
        return super().get_queryset(request).select_related('customer', 'shop').prefetch_related('services', 'addons')

    def get_services(self, obj):
        services = obj.services.all()
        return ", ".join([s.name for s in services]) if services else "無主服務"
    get_services.short_description = "主服務項目"

    def get_addons(self, obj):
        addons = obj.addons.all()
        return ", ".join([a.name for a in addons]) if addons else "無加購"
    get_addons.short_description = "追加項目"

@admin.register(ScheduleBlock)
class ScheduleBlockAdmin(admin.ModelAdmin):
    list_display = ('title', 'provider', 'shop', 'start_time', 'end_time')
    ordering = ('-start_time', '-pk')
    list_filter = ('start_time',)
    search_fields = ('title', 'provider__name')
    fields = ('provider', 'start_time', 'end_time', 'title', 'memo', 'shop', 'created_by', 'created_at', 'updated_at')
    readonly_fields = ('shop', 'created_by', 'created_at', 'updated_at')
    actions = None

    @staticmethod
    def _profile(request: HttpRequest) -> Optional[UserProfile]:
        return None if request.user.is_superuser else getattr(request.user, 'profile', None)

    def _has_scope(self, request: HttpRequest, obj: Optional[ScheduleBlock] = None) -> bool:
        if request.user.is_superuser:
            return True
        profile = self._profile(request)
        if profile is None or (obj is not None and obj.shop_id != profile.shop_id):
            return False
        return profile.role == UserRole.MANAGER or (
            profile.role == UserRole.STAFF and profile.provider_id is not None
            and profile.provider.shop_id == profile.shop_id and (obj is None or obj.provider_id == profile.provider_id)
        )

    def get_queryset(self, request):
        if not self._has_scope(request):
            return super().get_queryset(request).none()
        return schedule_blocks_for_profile(self._profile(request)).select_related(
            'provider', 'shop', 'created_by',
        ).order_by(*self.ordering)

    def has_module_permission(self, request):
        return self._has_scope(request) and super().has_module_permission(request)

    def has_view_permission(self, request, obj=None):
        return self._has_scope(request, obj) and super().has_view_permission(request, obj)

    def has_add_permission(self, request):
        return self._has_scope(request) and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return self._has_scope(request, obj) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return self._has_scope(request, obj) and super().has_delete_permission(request, obj)

    def get_form(self, request, obj=None, **kwargs):
        base_form = super().get_form(request, obj, **kwargs)
        profile = self._profile(request)

        class ScheduleBlockForm(base_form):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                if 'provider' in self.fields:
                    providers = self.fields['provider'].queryset
                    if obj is not None:
                        providers = providers.filter(shop_id=obj.shop_id)
                    elif profile is not None:
                        providers = providers.filter(shop_id=profile.shop_id)
                    if profile is not None and profile.role == UserRole.STAFF:
                        providers = providers.filter(pk=profile.provider_id)
                        self.fields['provider'].initial = profile.provider_id
                    self.fields['provider'].queryset = providers
                if 'memo' in self.fields:
                    self.fields['memo'].strip = False

            def clean(self) -> dict:
                data = super().clean()
                if self.errors:
                    return data
                for field in ('start_time', 'end_time'):
                    _, _, fraction = self.data.get(self.add_prefix(f'{field}_1'), '').strip().partition('.')
                    if fraction.strip('0'):
                        self.add_error(field, '請輸入整分鐘時間，秒與小數秒必須為 0。')
                if self.errors:
                    return data

                try:
                    self.instance = prepare_schedule_block(
                        {**data, 'provider_id': data['provider'].pk}, profile=profile, block_id=self.instance.pk,
                    )
                except ScheduleBlockConflict as error:
                    self.add_error('start_time', str(error))
                except ValidationError as error:
                    self.add_error(None, error)
                else:
                    if self.instance.pk is None:
                        self.instance.created_by = request.user
                return data

        return ScheduleBlockForm

    def delete_model(self, request, obj):
        delete_schedule_block(obj.pk, profile=self._profile(request))


@admin.register(ServiceRecord)
class ServiceRecordAdmin(admin.ModelAdmin):
    list_display = ('appointment', 'created_at')

# ==========================================
# 🎨 1. 定義 Excel 與 Model 的對應關係 (Resource)
# ==========================================
class DesignPriceItemResource(resources.ModelResource):
    class Meta:
        model = DesignPriceItem
        # 決定 Excel 要匯入哪些欄位 (請與 Excel 的表頭名稱一致)
        fields = ('id', 'shop', 'category', 'name', 'price', 'sort_order', 'is_active')
        import_id_fields = ('id',) # 依據 id 來判斷是新增還是更新

# ==========================================
# 🎨 1. 設計款價目表維護 (Design Price Menu)
# ==========================================
@admin.register(DesignPriceItem)
class DesignPriceItemAdmin(ImportExportModelAdmin):
    resource_class = DesignPriceItemResource
    list_display = ('id', 'category', 'name', 'price', 'sort_order', 'is_active', 'shop')
    list_filter = ('category', 'is_active', 'shop')
    search_fields = ('name',)
    list_editable = ('price', 'sort_order', 'is_active')  # 讓店長可以直接在列表頁快速改價格


# ==========================================
# 🧾 2. 結帳快照管理 (Quote Snapshot)
# ==========================================
class AppointmentDesignItemInline(admin.TabularInline):
    """將結帳明細作為內嵌表單，方便在同一個頁面新增"""
    model = AppointmentDesignItem
    extra = 1  # 預設多留 1 個空行

@admin.register(AppointmentDesignQuote)
class AppointmentDesignQuoteAdmin(admin.ModelAdmin):
    list_display = ('id', 'appointment', 'subtotal', 'deposit', 'discount', 'total_amount', 'created_at')
    search_fields = ('appointment__customer__name',)
    raw_id_fields = ('appointment',)  # 預約單很多時，用搜尋放大鏡比較好找
    inlines = [AppointmentDesignItemInline]  # 💡 載入內嵌的明細表單
