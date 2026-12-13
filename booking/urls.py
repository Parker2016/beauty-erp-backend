from django.urls import path, include
from rest_framework.routers import APIRootView, DefaultRouter
from accounts.permissions import IsShopManager
from .views import (
    AdminAppointmentRecordViewSet, AdminBookingNoticeView, AdminServiceItemViewSet, AppointmentDesignQuoteViewSet,
    AppointmentViewSet, DesignPriceItemViewSet, MerchantAdminViewSet, ProviderShiftViewSet,
    ProviderViewSet, PublicBookingNoticeView, ReplyTemplateViewSet, ScheduleBlockViewSet,
)

class BookingAPIRootView(APIRootView):
    permission_classes = (IsShopManager,)


# 建立路由器
router = DefaultRouter()
router.APIRootView = BookingAPIRootView

# 註冊我們的 ViewSet
router.register(r'providers', ProviderViewSet, basename='provider')
router.register(r'admin/shifts', ProviderShiftViewSet, basename='provider-shift')
router.register(r'appointments', AppointmentViewSet, basename='appointment')
router.register(r'admin/appointments-records', AdminAppointmentRecordViewSet, basename='admin-appointments-records')
router.register(r'admin/schedule-blocks', ScheduleBlockViewSet, basename='schedule-block')
router.register(r'admin', MerchantAdminViewSet, basename='merchant-admin')
router.register(r'admin/services', AdminServiceItemViewSet, basename='admin-services')
router.register(r'admin/design-prices', DesignPriceItemViewSet, basename='admin-design-prices')

urlpatterns = [
    path('public/shops/<int:shop_id>/booking-notice/', PublicBookingNoticeView.as_view(), name='public-booking-notice'),
    path('admin/booking-notice/', AdminBookingNoticeView.as_view(), name='admin-booking-notice'),
    path('admin/reply-templates/', ReplyTemplateViewSet.as_view({'get': 'list'}), name='reply-template-list'),
    path(
        'admin/reply-templates/<str:template_key>/',
        ReplyTemplateViewSet.as_view({'put': 'update', 'delete': 'destroy'}),
        name='reply-template-detail',
    ),
    path('', include(router.urls)),
    path('admin/appointments/<int:appointment_id>/quote/', 
         AppointmentDesignQuoteViewSet.as_view({
             'get': 'retrieve',
             'put': 'save_quote',
             'patch': 'save_quote',
             'post': 'save_quote'
         }), 
         name='appointment-quote'),
]
