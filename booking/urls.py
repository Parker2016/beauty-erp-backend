from django.urls import path, include
from rest_framework.routers import APIRootView, DefaultRouter
from accounts.permissions import IsShopManager
from .views import ProviderViewSet, ProviderShiftViewSet, AppointmentViewSet, MerchantAdminViewSet, AdminServiceItemViewSet, AdminAppointmentRecordViewSet, DesignPriceItemViewSet, AppointmentDesignQuoteViewSet, ScheduleBlockViewSet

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

# 所有的 API 路徑都會自動被 router 產生
urlpatterns = [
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
