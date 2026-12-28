from django.utils.http import url_has_allowed_host_and_scheme


def safe_next(request, fallback="/"):
    nxt = request.POST.get("next") or request.GET.get("next")
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()},
                                               require_https=request.is_secure()):
        return nxt
    return fallback


def is_organizer(user):
    org = getattr(user, "organizer", None) if user.is_authenticated else None
    return org if org and org.approved else None


def is_gate_staff(user):
    """Active gate staff (scanner-only login created by an approved organizer), else None."""
    gs = getattr(user, "gate_staff", None) if user.is_authenticated else None
    return gs if gs and gs.active and user.is_active and gs.organizer.approved else None

