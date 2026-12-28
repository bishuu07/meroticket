from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


@register.filter
def rs(value):
    """Format a number as rupees: Rs. 1,500"""
    try:
        d = Decimal(value)
    except (TypeError, ValueError, InvalidOperation):
        return value
    return f"Rs. {d:,.0f}" if d == d.to_integral() else f"Rs. {d:,.2f}"


@register.simple_tag(takes_context=True)
def qs(context, **kwargs):
    """Current querystring with some keys replaced: {% qs page=2 %}"""
    query = context["request"].GET.copy()
    for k, v in kwargs.items():
        if v in (None, ""):
            query.pop(k, None)
        else:
            query[k] = v
    return query.urlencode()


@register.inclusion_tag("ticket/partials/stars.html")
def stars(rating):
    n = int(round(float(rating or 0)))
    return {"full": range(n), "empty": range(5 - n), "rating": rating}


@register.filter
def get_item(d, key):
    return d.get(key) if hasattr(d, "get") else None


@register.filter
def mod(value, n):
    try:
        return int(value) % int(n)
    except (TypeError, ValueError):
        return 0
