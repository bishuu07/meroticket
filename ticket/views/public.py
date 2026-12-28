from datetime import datetime, time, timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count, Min, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from ._utils import safe_next
from ..forms import NewsletterForm, ReviewForm, SiteReviewForm
from ..models import (
    Category, Display, Event, NewsletterSubscriber, Page, Review, Testimonial, Ticket, Wishlist,
)


def _published_events():
    return (Event.objects.published()
            .select_related("category", "organizer")
            .prefetch_related("ticket_types"))


def recommended_for(user, limit=4):
    """Simple recommendation: upcoming events in categories the user booked or wishlisted."""
    upcoming = _published_events().upcoming()
    if not user.is_authenticated:
        return []
    cat_ids = set(Ticket.objects.filter(user=user).values_list("ticket_type__event__category", flat=True))
    cat_ids |= set(Wishlist.objects.filter(user=user).values_list("event__category", flat=True))
    cat_ids.discard(None)
    if not cat_ids:
        return []
    booked = Ticket.objects.filter(user=user).values_list("ticket_type__event", flat=True)
    return list(upcoming.filter(category__in=cat_ids).exclude(pk__in=booked)[:limit])


def home(request):
    events = _published_events()
    upcoming = events.upcoming()
    q = request.GET.get("q", "").strip()
    if q:
        return redirect(reverse("event_list") + "?" + urlencode({"q": q}))
    # Ticket-style list: featured first, then soonest. Posters: the following events
    # (or all upcoming ones when there are only a few).
    ordered = sorted(upcoming[:20], key=lambda e: (not e.featured, e.date))
    listed = ordered[:4]
    posters = ordered[4:10] if len(ordered) > 5 else ordered[:6]
    today = timezone.localdate()
    for e in posters:  # countdown badge on the upcoming-event cards
        e.days_left = d = (timezone.localtime(e.date).date() - today).days
        e.when_label = ("Today" if d <= 0 else "Tomorrow" if d == 1 else f"In {d} days" if d <= 13
                        else f"In {d // 7} weeks" if d <= 62 else f"In {round(d / 30)} months")
    cities = sorted({c.strip() for c in events.exclude(city="").values_list("city", flat=True) if c.strip()})
    return render(request, "ticket/home.html", {
        "ads": Display.objects.filter(active=True).exclude(background_image="").exclude(background_image__isnull=True),
        "listed_events": listed,
        "upcoming_events": posters,
        "cities": cities,
        "recommended": recommended_for(request.user),
    })


def _parse_date(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def event_list(request, category_slug=None):
    events = _published_events()
    params = request.GET
    q = params.get("q", "").strip()
    category = None
    category_slug = category_slug or params.get("category")
    if category_slug:
        category = Category.objects.filter(slug=category_slug).first()
        if category:
            events = events.filter(category=category)

    when = params.get("when", "upcoming")
    now = timezone.now()
    if when == "past":
        events = events.filter(date__lt=now).order_by("-date")
    elif when != "all":
        events = events.filter(date__gte=now)

    if q:
        events = events.filter(Q(name__icontains=q) | Q(description__icontains=q) |
                               Q(location__icontains=q) | Q(city__icontains=q) |
                               Q(organizer__company_name__icontains=q))
    city = params.get("city", "").strip()
    if city:
        events = events.filter(Q(city__icontains=city) | Q(location__icontains=city))

    tz = timezone.get_current_timezone()
    d_from, d_to = _parse_date(params.get("date_from")), _parse_date(params.get("date_to"))
    if d_from:
        events = events.filter(date__gte=timezone.make_aware(datetime.combine(d_from, time.min), tz))
    if d_to:
        events = events.filter(date__lte=timezone.make_aware(datetime.combine(d_to, time.max), tz))

    events = events.annotate(price_from=Min("ticket_types__price", filter=Q(ticket_types__active=True)))
    for key, lookup in (("price_min", "price_from__gte"), ("price_max", "price_from__lte")):
        try:
            if params.get(key):
                events = events.filter(**{lookup: float(params[key])})
        except ValueError:
            pass

    sort = params.get("sort", "date")
    events = events.order_by({"price": "price_from", "-price": "-price_from", "new": "-created_at"}.get(sort, "date")
                             if when != "past" else "-date")

    page = Paginator(events, 12).get_page(params.get("page"))
    query = params.copy()
    query.pop("page", None)
    return render(request, "ticket/event_list.html", {
        "page_obj": page, "events": page.object_list, "category": category,
        "categories": Category.objects.all(), "q": q, "params": params, "querystring": query.urlencode(),
    })


def event_detail(request, pk, slug=None):
    event = get_object_or_404(Event.objects.select_related("category", "organizer"), pk=pk)
    can_preview = request.user.is_staff or (
        hasattr(request.user, "organizer") and event.organizer_id == request.user.organizer.pk
    )
    if not event.is_published and event.status != Event.STATUS_CANCELLED and not can_preview:
        raise Http404
    if slug != event.slug and event.slug:
        return redirect(event.get_absolute_url(), permanent=True)

    user = request.user
    in_wishlist = user.is_authenticated and Wishlist.objects.filter(user=user, event=event).exists()
    user_review = Review.objects.filter(event=event, user=user).first() if user.is_authenticated else None
    has_ticket = user.is_authenticated and Ticket.objects.filter(
        ticket_type__event=event, payment_status="PAID"
    ).filter(Q(user=user) | Q(purchaser_email__iexact=user.email or "-")).exists()

    review_form = ReviewForm(instance=user_review)
    if request.method == "POST":
        if not user.is_authenticated:
            return redirect(reverse("login") + "?" + urlencode({"next": event.get_absolute_url()}))
        if not has_ticket:
            messages.error(request, "Only ticket holders can review this event.")
            return redirect(event.get_absolute_url() + "#reviews")
        review_form = ReviewForm(request.POST, instance=user_review)
        if review_form.is_valid():
            review = review_form.save(commit=False)
            review.event, review.user = event, user
            review.save()
            messages.success(request, "Thanks for your review!")
            return redirect(event.get_absolute_url() + "#reviews")

    others = list(_published_events().upcoming().filter(category=event.category).exclude(pk=event.pk)[:6]
                  if event.category_id else [])
    if len(others) < 6:
        others += list(_published_events().upcoming().exclude(pk__in=[event.pk] + [o.pk for o in others])
                       [:6 - len(others)])
    ticket_types = list(event.ticket_types.filter(active=True))
    local_day = timezone.localtime(event.date).date()
    return render(request, "ticket/event_detail.html", {
        "event": event,
        "ticket_types": ticket_types,
        "date_strip": [local_day + timedelta(days=d) for d in range(-1, 5)],
        "event_day": local_day,
        "phases": _ticket_phases(event, ticket_types),
        "next_phase": event.next_phase,
        "other_events": others,
        "in_wishlist": in_wishlist,
        "reviews": event.reviews.filter(approved=True).select_related("user")[:20],
        "review_form": review_form,
        "user_review": user_review,
        "can_review": has_ticket,
    })


def _ticket_phases(event, ticket_types):
    """Sales phases shown as tabs: the organizer's own price phases, or the default
    Early Bird → Phase I → Phase II → Door Sale labels when the event has none."""
    if event.phase_list:
        current = event.current_phase
        out, passed = [], True
        for phase in event.phase_list:
            if phase.pk == current.pk:
                state, passed = "Active", False
            else:
                state = "Ended" if passed else "Upcoming"
            out.append({"name": phase.name, "state": state, "starts": phase.starts_at})
        return out
    now = timezone.now()
    today = timezone.localdate()
    event_day = timezone.localtime(event.date).date()
    early = [t for t in ticket_types if t.early_bird_price is not None and t.early_bird_until]
    early_active = any(t.is_early_bird for t in early)
    early_ended = bool(early) and not early_active
    door = today >= event_day
    # Phase II starts in the last 7 days before the event
    # Exactly one phase is active: Door Sale > Early Bird > Phase II > Phase I
    if door:
        early_active = False
    phase2 = not door and not early_active and (event.date - now) <= timedelta(days=7)
    phase1 = not (early_active or phase2 or door)

    def state(active, ended):
        return "Active" if active else ("Ended" if ended else "Upcoming")

    return [
        {"name": "Early Bird", "state": state(early_active, early_ended or not early)},
        {"name": "Phase I", "state": state(phase1, (phase2 or door) and not early_active)},
        {"name": "Phase II", "state": state(phase2, door)},
        {"name": "Door Sale", "state": state(door, False)},
    ]


def event_redirect(request, pk):
    event = get_object_or_404(Event, pk=pk)
    return redirect(event.get_absolute_url())


def testimonials(request):
    """Reviews page: site testimonials + event reviews, and the 'Write review' form."""
    initial = {}
    if request.user.is_authenticated:
        initial["name"] = request.user.get_full_name() or request.user.username
    form = SiteReviewForm(request.POST or None, initial=initial)
    if request.method == "POST":
        if not request.user.is_authenticated:
            return redirect(reverse("testimonials") + "?auth=login")
        if form.is_valid():
            t = form.save(commit=False)
            t.user = request.user
            t.active = False  # shown after an admin approves it
            t.save()
            messages.success(request, "Thank you! Your review was submitted and will appear once approved.")
            return redirect("testimonials")
    items = [
        {"name": t.name, "text": t.quote, "rating": t.rating, "photo": t.photo, "when": t.created_at, "role": t.role}
        for t in Testimonial.objects.filter(active=True)
    ] + [
        {"name": r.user.get_full_name() or r.user.username, "text": r.comment, "rating": r.rating, "photo": None,
         "when": r.created_at, "role": r.event.name}
        for r in Review.objects.filter(approved=True, rating__gte=4).exclude(comment="")
        .select_related("user", "event")[:30]
    ]
    return render(request, "ticket/testimonials.html", {"items": items, "form": form,
                                                         "open_form": request.method == "POST"})


# slug -> (title, hero heading, hero text, body template)
DEFAULT_PAGES = {
    "terms": ("Terms & Conditions", "Your Privacy, Our Priority",
              "Your trust is important to us. Find out how Mero Ticket handles your personal information, "
              "ticket bookings, and payment-related data securely.", "ticket/pages/terms_body.html"),
    "privacy": ("Privacy Policy", "Your Privacy, Our Priority",
                "Your trust is important to us. Find out how Mero Ticket handles your personal information, "
                "ticket bookings, and payment-related data securely.", "ticket/pages/privacy_body.html"),
    "about": ("About Us", "Every Event, One Ticket Away",
              "Mero Ticket connects fans with the best concerts, festivals, sports and comedy across Nepal.",
              "ticket/pages/about_body.html"),
    "refund-policy": ("Refund Policy", "Clear Rules, Fair Refunds",
                      "How refunds work on MeroTicket: event refund rules, cancelled and postponed events, transfers "
                      "and how quickly you get your money back.", "ticket/pages/refund_body.html"),
    "contact": ("Contact Us", "We're Here To Help",
                "Questions about tickets, payments or hosting your own event? Get in touch with our team.",
                "ticket/pages/contact_body.html"),
}


def page(request, slug):
    obj = Page.objects.filter(slug=slug).first()
    default = DEFAULT_PAGES.get(slug)
    if not obj and not default:
        raise Http404
    ctx = {"slug": slug}
    if default:
        ctx.update(title=default[0], hero_title=default[1], hero_text=default[2], body_template=default[3])
    if obj:
        ctx.update(page=obj, title=obj.title, body_template=None)
        ctx.setdefault("hero_title", obj.title)
    return render(request, "ticket/page.html", ctx)


@require_POST
def newsletter_subscribe(request):
    form = NewsletterForm(request.POST)
    if form.is_valid():
        NewsletterSubscriber.objects.get_or_create(email=form.cleaned_data["email"].lower())
        messages.success(request, "You're subscribed! We'll keep you posted on new events.")
    else:
        messages.error(request, "Please enter a valid email address.")
    return redirect(safe_next(request, reverse("home")))


@login_required
@require_POST
def wishlist_toggle(request, event_id):
    event = get_object_or_404(Event, pk=event_id)
    obj, created = Wishlist.objects.get_or_create(user=request.user, event=event)
    if not created:
        obj.delete()
        messages.info(request, f"Removed '{event.name}' from your wishlist.")
    else:
        messages.success(request, f"Saved '{event.name}' to your wishlist.")
    return redirect(safe_next(request, event.get_absolute_url()))
