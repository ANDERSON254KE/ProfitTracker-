"""Template context processors for the tracker app."""


def owner_notifications(request):
    """Expose unread owner notifications to templates."""
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated or not getattr(user, "is_owner", lambda: False)():
        return {}
    from django.db.models import Count, Window

    from .models import OwnerNotification

    unread = list(
        OwnerNotification.objects.filter(is_read=False)
        .select_related("shop", "actor")
        .annotate(unread_total=Window(expression=Count("pk")))
        .order_by("-created_at", "-pk")[:8]
    )
    return {
        "owner_notification_unread_count": unread[0].unread_total if unread else 0,
        "owner_notifications_preview": unread,
    }
