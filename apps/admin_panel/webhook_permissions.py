from rest_framework import permissions

from .auth import get_dashboard_staff_role
from .constants import StaffRole


class IsDashboardOwner(permissions.BasePermission):
    message = "Only the dashboard owner may perform this action."

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and get_dashboard_staff_role(user) == StaffRole.SUPER_ADMIN
        )
