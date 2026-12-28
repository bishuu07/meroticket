from django.conf import settings
from django.db.models import Sum

from .models import CartItem, Category, Notification, Page, SiteSettings, Wishlist


def site_context(request):
    site = SiteSettings.objects.first() or SiteSettings()  # unsaved defaults if none configured
    user = getattr(request, "user", None)
    cart_count = unread = 0
    is_org = is_gate = False
    wishlist_ids = set()
    if user is not None and user.is_authenticated:
        cart_count = CartItem.objects.filter(cart__user=user).aggregate(n=Sum("quantity"))["n"] or 0
        unread = Notification.objects.filter(user=user, is_read=False).count()
        org = getattr(user, "organizer", None)
        is_org = bool(org and org.approved)
        gs = getattr(user, "gate_staff", None)
        is_gate = bool(gs and gs.active)
        wishlist_ids = set(Wishlist.objects.filter(user=user).values_list("event_id", flat=True))
    return {
        "siteinfo": site,
        "footer_settings": site,  # legacy name used by old templates
        "nav_categories": Category.objects.all()[:8],
        "footer_pages": Page.objects.filter(show_in_footer=True),
        "cart_count": cart_count,
        "unread_notifications": unread,
        "is_organizer_user": is_org,
        "is_gate_staff_user": is_gate,
        "wishlist_ids": wishlist_ids,
        "google_login_enabled": bool(settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET),
        "session_idle_seconds": settings.SESSION_COOKIE_AGE,
    }
