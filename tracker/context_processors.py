"""Template context processors for the tracker app."""


def owner_notifications(request):
    """Expose unread owner notifications to templates."""
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated or not getattr(user, "is_owner", lambda: False)():
        return {}
    from .models import OwnerNotification

    qs = OwnerNotification.objects.select_related("shop", "actor")
    unread = qs.filter(is_read=False)
    return {
        "owner_notification_unread_count": unread.count(),
        "owner_notifications_preview": list(unread[:8]),
    }
