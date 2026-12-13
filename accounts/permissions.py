from collections.abc import Mapping
from typing import Optional

from django.db.models import QuerySet
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, BasePermission
from rest_framework.request import Request

from .models import UserProfile, UserRole


class PublicAccess(AllowAny):
    pass


class IsShopMember(BasePermission):
    def has_permission(self, request: Request, view) -> bool:
        if not request.user.is_authenticated:
            return False
        profile = getattr(request.user, 'profile', None)
        return profile is not None and profile.role in (UserRole.MANAGER, UserRole.STAFF)


class IsShopStaff(BasePermission):
    def has_permission(self, request: Request, view) -> bool:
        if not request.user.is_authenticated:
            return False

        profile = getattr(request.user, 'profile', None)
        if profile is None:
            return False
        if profile.role == UserRole.MANAGER:
            return True
        return (
            profile.role == UserRole.STAFF
            and profile.provider_id is not None
            and profile.provider.shop_id == profile.shop_id
        )


class IsShopManager(BasePermission):
    def has_permission(self, request: Request, view) -> bool:
        if not request.user.is_authenticated:
            return False
        profile = getattr(request.user, 'profile', None)
        return profile is not None and profile.role == UserRole.MANAGER


class CanEditAppointmentWithRecord(IsShopStaff):
    staff_fields = frozenset({'status', 'start_time', 'final_price', 'payment_method', 'record'})

    def has_object_permission(self, request: Request, view, appointment) -> bool:
        profile = request.user.profile
        if appointment.shop_id != profile.shop_id:
            return False
        if profile.role == UserRole.MANAGER:
            return True
        return (
            appointment.provider_id == profile.provider_id
            and isinstance(request.data, Mapping)
            and self.staff_fields.issuperset(request.data)
        )


def check_shift_owner_fields(profile: UserProfile, data: Mapping, *, batch_item: bool = False) -> None:
    if profile.role != UserRole.STAFF:
        return
    if {'shop', 'shop_id'}.intersection(data) or any(
        key in data and (batch_item or str(data[key]) != str(profile.provider_id))
        for key in ('provider', 'provider_id')
    ):
        raise PermissionDenied('只能管理本人名下的排班。')


class ShopAccessMixin:
    permission_classes = (IsShopManager,)
    public_actions = frozenset()
    staff_actions = frozenset()

    def initialize_request(self, request, *args, **kwargs) -> Request:
        # DRF sets self.action after constructing the authenticators.
        if self.action_map.get(request.method.lower()) in self.public_actions:
            self.authentication_classes = ()
        return super().initialize_request(request, *args, **kwargs)

    def get_permissions(self) -> list[BasePermission]:
        if self.action in self.public_actions:
            return [PublicAccess()]
        if self.action in self.staff_actions:
            return [IsShopStaff()]
        return super().get_permissions()

    def for_current_shop(
        self, queryset: QuerySet, *, shop_field: str = 'shop_id', provider_field: Optional[str] = None
    ) -> QuerySet:
        profile = self.request.user.profile
        filters = {shop_field: profile.shop_id}
        if provider_field and profile.role == UserRole.STAFF:
            filters[provider_field] = profile.provider_id
        return queryset.filter(**filters)
