from django.conf import settings
from django.db import models, transaction
import datetime
from django.utils import timezone
from .managers import AppointmentQuerySet

class Shop(models.Model):
    """多租戶架構核心：店家模型"""
    name = models.CharField(max_length=100, verbose_name="店家名稱")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name

class Customer(models.Model):
    """會員模型：以手機或 LINE UID 為唯一識別"""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name='customers')
    phone = models.CharField(max_length=20, unique=True, null=True, blank=True, verbose_name="手機號碼")
    line_uid = models.CharField(max_length=100, unique=True, null=True, blank=True, verbose_name="LINE UID")
    line_display_name = models.CharField(max_length=100, null=True, blank=True, verbose_name="LINE 顯示名稱/暱稱")
    name = models.CharField(max_length=50, verbose_name="姓名")
    email = models.EmailField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        display_name_str = (
            f" [LINE: {self.line_display_name}]"
            if self.line_display_name
            else ""
        )
        return f"{self.name}{display_name_str} ({self.phone or '無電話'})"

class Provider(models.Model):
    """服務人員 (美業師) 模型"""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name='providers')
    name = models.CharField(max_length=50, verbose_name="人員名稱")
    is_manager = models.BooleanField(default=False, verbose_name="是否為店長")
    
    def __str__(self):
        return self.name
    
    def get_available_slots(self, target_date: datetime.date, service_items, addon_items=None) -> list:
        from .availability import available_slots

        return available_slots(self, target_date, service_items, addon_items)

    def get_month_availability(self, year: int, month: int, service_items, addon_items=None) -> dict:
        from .availability import month_availability

        return month_availability(self, year, month, service_items, addon_items)


class ProviderShift(models.Model):
    """美甲師每日班表模型"""
    provider = models.ForeignKey(
        'Provider', 
        on_delete=models.CASCADE, 
        related_name='shifts',
        verbose_name="美甲師"
    )
    date = models.DateField(verbose_name="排班日期")
    start_time = models.TimeField(null=True, blank=True, verbose_name="上班時間")
    end_time = models.TimeField(null=True, blank=True, verbose_name="下班時間")
    is_off = models.BooleanField(default=False, verbose_name="是否公休")
    break_times = models.JSONField(default=list, blank=True, verbose_name="當日休息時段")

    class Meta:
        verbose_name = "美甲師班表"
        verbose_name_plural = "美甲師班表"
        constraints = [
            models.UniqueConstraint(fields=['provider', 'date'], name='unique_provider_date_shift')
        ]
        indexes = [
            models.Index(fields=['provider', 'date']),
        ]

    def __str__(self):
        status = "公休" if self.is_off else f"{self.start_time} - {self.end_time}"
        return f"[{self.date}] {self.provider.name} : {status}"
    
class ServiceItem(models.Model):
    """服務項目模型"""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name='services')
    name = models.CharField(max_length=100, verbose_name="項目名稱")
    description = models.TextField(blank=True, verbose_name="描述")
    duration_minutes = models.PositiveIntegerField(verbose_name="實作時間(分鐘)")
    price = models.DecimalField(max_digits=10, decimal_places=0, verbose_name="價格")
    providers = models.ManyToManyField(Provider, related_name='provided_services')

    is_addon = models.BooleanField(default=False, verbose_name="是否為加購項")
    sort_order = models.PositiveIntegerField(default=0)
    
    PRICE_TYPE_CHOICES = [
        ('FIXED', '固定定價'),
        ('STARTING', '最低起價'),
        ('QUOTE', '現場溝通報價'),
    ]
    price_type = models.CharField(max_length=10, choices=PRICE_TYPE_CHOICES, default='FIXED')
    
    CATEGORY_CHOICES = [
        ('HAND', '手部美甲'),
        ('FOOT', '足部美甲'),
        ('PURE_REMOVAL', '純保養/純卸甲'),
        ('EAR', '采耳'),
        ('ADDON', '加購項目'),
    ]
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default='HAND')

    def __str__(self):
        return self.name

class Appointment(models.Model):
    """預約訂單模型"""
    class PaymentMethod(models.TextChoices):
        CASH = 'CASH', '現金'
        TRANSFER = 'TRANSFER', '匯款'

    STATUS_CHOICES = [
        ('PENDING', '待確認'),
        ('CONFIRMED', '已確認'),
        ('CANCELLED', '已取消'),
    ]

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name='appointments')
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='appointments')
    provider = models.ForeignKey(Provider, on_delete=models.CASCADE, related_name='appointments')
    services = models.ManyToManyField('ServiceItem', related_name='appointments', verbose_name="預約服務項目")
    addons = models.ManyToManyField(ServiceItem, blank=True, related_name='addon_appointments')

    start_time = models.DateTimeField(verbose_name="開始時間")
    end_time = models.DateTimeField(verbose_name="結束時間")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='PENDING', verbose_name="預約狀態")
    
    final_price = models.IntegerField(null=True, blank=True, verbose_name="實際收費")
    payment_method = models.CharField(
        max_length=8, choices=PaymentMethod.choices, null=True, blank=True,
        default=None, verbose_name="收款方式",
    )
    memo = models.TextField(blank=True, verbose_name="客戶備註")
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = AppointmentQuerySet.as_manager()

    class Meta:
        constraints = [
            models.CheckConstraint(
                check=models.Q(status__in=('PENDING', 'CONFIRMED', 'CANCELLED')),
                name='appointment_valid_status',
            ),
        ]
    
    @property
    def is_cancellable(self):
        if not self.start_time:
            return False
        time_difference = self.start_time - timezone.now()
        return time_difference.total_seconds() > 86400

    def __str__(self):
        if self.pk and self.services.exists():
            service_names = " + ".join([s.name for s in self.services.all()])
        else:
            service_names = "無指定項目"

        customer_name = self.customer.name if hasattr(self, 'customer') and self.customer else "未知顧客"
        time_str = self.start_time.strftime('%m/%d %H:%M') if self.start_time else ""

        return f"{customer_name} - {service_names} ({time_str})"

    def calculate_end_time(self):
        from .availability import service_duration

        return self.start_time + service_duration(self.services.all(), self.addons.all())

    def sync_end_time(self):
        self.end_time = self.calculate_end_time()
        self.save(update_fields=['end_time'])

class ScheduleBlock(models.Model):
    """人員的個人行程與占用時段。"""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name='schedule_blocks')
    provider = models.ForeignKey(Provider, on_delete=models.CASCADE, related_name='schedule_blocks')
    start_time = models.DateTimeField(verbose_name="開始時間")
    end_time = models.DateTimeField(verbose_name="結束時間")
    title = models.CharField(max_length=120, verbose_name="事由")
    memo = models.TextField(max_length=2000, blank=True, default='', verbose_name="備註")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='created_schedule_blocks', verbose_name="建立者",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "個人行程"
        verbose_name_plural = "個人行程"
        constraints = [
            models.CheckConstraint(
                check=models.Q(end_time__gt=models.F('start_time')),
                name='schedule_block_end_after_start',
            ),
        ]
        indexes = [
            models.Index(fields=['shop', 'provider', 'start_time']),
            models.Index(fields=['shop', 'start_time']),
        ]

    def __str__(self):
        return self.title


class ReplyTemplate(models.Model):
    """店家自訂的預約回覆範本。"""

    CONTENT_MAX_LENGTH = 2000

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name='reply_templates', verbose_name="店家")
    template_key = models.CharField(max_length=64, verbose_name="範本代碼")
    content = models.TextField(max_length=CONTENT_MAX_LENGTH, verbose_name="範本文案")
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='updated_reply_templates', verbose_name="最後編輯者",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "回覆範本"
        verbose_name_plural = "回覆範本"
        constraints = [
            models.UniqueConstraint(fields=['shop', 'template_key'], name='unique_reply_template_per_shop'),
        ]

    def __str__(self):
        return self.template_key


class BookingNotice(models.Model):
    """店家自訂的公開預約注意事項。"""

    shop = models.OneToOneField(Shop, on_delete=models.CASCADE, related_name='booking_notice', verbose_name="店家")
    content = models.JSONField(verbose_name="注意事項")
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='updated_booking_notices', verbose_name="最後編輯者",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "預約注意事項"
        verbose_name_plural = "預約注意事項"


class ServiceRecord(models.Model):
    """施作紀錄與材料追蹤"""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name='service_records', verbose_name="店家")
    appointment = models.OneToOneField(Appointment, on_delete=models.CASCADE, related_name='record')
    image_url = models.URLField(blank=True, null=True, verbose_name="成品圖網址")
    materials_note = models.TextField(blank=True, verbose_name="材料與色號紀錄")
    created_at = models.DateTimeField(auto_now_add=True)

class DesignPriceCategory(models.TextChoices):
    BASE = 'BASE', '款式底價'
    ADDON = 'ADDON', '加價項目'
    STYLE = 'STYLE', '進階造型'
    REMOVAL = 'REMOVAL', '卸甲服務'

class DesignPriceItem(models.Model):
    """設計款價目表模板"""
    shop = models.ForeignKey('Shop', on_delete=models.CASCADE, related_name='design_price_items')
    category = models.CharField(max_length=20, choices=DesignPriceCategory.choices, verbose_name="項目分類")
    name = models.CharField(max_length=100, verbose_name="項目名稱")
    price = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="預設單價")
    sort_order = models.PositiveIntegerField(default=0, verbose_name="顯示排序")
    is_active = models.BooleanField(default=True, verbose_name="是否上架")

    class Meta:
        ordering = ['sort_order', 'id']
        verbose_name = "設計款價目項目"

    def __str__(self):
        return f"[{self.get_category_display()}] {self.name} - ${self.price}"

class AppointmentDesignQuote(models.Model):
    """預約單的設計款結帳總表"""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name='design_quotes', verbose_name="店家")
    appointment = models.OneToOneField(
        'Appointment', 
        on_delete=models.CASCADE, 
        related_name='design_quote',
        verbose_name="關聯預約單"
    )
    deposit = models.DecimalField(max_digits=10, decimal_places=2, default=0, verbose_name="預收定金")
    discount = models.DecimalField(max_digits=10, decimal_places=2, default=0, verbose_name="優惠折扣")
    subtotal = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="項目小計")
    total_amount = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="應付尾款")
    formatted_receipt = models.TextField(blank=True, verbose_name="格式化明細文字快照")
    created_at = models.DateTimeField(auto_now_add=True)

    @transaction.atomic
    def save(self, *args, **kwargs):
        appointment = Appointment.objects.select_for_update().get(pk=self.appointment_id)
        if not self.shop_id:
            self.shop_id = appointment.shop_id

        super().save(*args, **kwargs)

        if appointment.final_price != self.total_amount:
            appointment.final_price = self.total_amount
            appointment.save(update_fields=['final_price'])
        self.appointment.final_price = appointment.final_price

class AppointmentDesignItem(models.Model):
    """結帳單項目明細快照"""
    quote = models.ForeignKey(AppointmentDesignQuote, on_delete=models.CASCADE, related_name='items')
    category = models.CharField(max_length=20, choices=DesignPriceCategory.choices, verbose_name="分類")
    item_name = models.CharField(max_length=100, verbose_name="項目名稱快照")
    unit_price = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="單價快照")
    quantity = models.PositiveIntegerField(default=1, verbose_name="數量")
    is_custom = models.BooleanField(default=False, verbose_name="是否為現場臨時新增項目")

    @property
    def item_total(self):
        return self.unit_price * self.quantity
