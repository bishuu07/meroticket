import csv
from datetime import timedelta
from decimal import Decimal
from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from ..forms import (
    AttendeeMessageForm, CancelEventForm, EventForm, GateStaffCreateForm, GateStaffEditForm, GateStaffPasswordForm,
    OrganizerApplicationForm, OrganizerCouponForm, TicketTypeFormSet,
)
from ..models import Coupon, Event, EventImage, GateStaff, OfflineBatch, Organizer, Profile, Ticket, pct
from ..services import (
    broadcast_to_attendees, cancel_event, finish_money, money_aggregates, money_totals, notify, offline_breakdown,
    offline_breakdown_csv, offline_summary, event_settlement, event_report, reschedule_event, reset_seat_alerts,
    OrderError, delete_event, event_delete_blockers, events_with_history,
)
from .. import phases as price_phases


def organizer_required(view):
    @wraps(view)
    @login_required
    def wrapper(request, *args, **kwargs):
        org = getattr(request.user, "organizer", None)
        if not org:
            messages.info(request, "Apply to become an organizer to access this area.")
            return redirect("organizer_apply")
        if not org.approved:
            return render(request, "ticket/organizer/pending.html", {"organizer": org})
        request.organizer = org
        return view(request, *args, **kwargs)
    return wrapper


def _own_event(request, pk):
    return get_object_or_404(Event, pk=pk, organizer=request.organizer)


def _paid_tickets(org):
    """The organizer's online sales (paid, not refunded). Offline QR tickets are reported separately."""
    return Ticket.objects.filter(ticket_type__event__organizer=org, payment_status="PAID", source=Ticket.SOURCE_ONLINE)


@login_required
def organizer_apply(request):
    if getattr(request.user, "gate_staff", None):  # scanner-only logins can't become organizers
        return redirect("scanner_page")
    existing = getattr(request.user, "organizer", None)
    if existing and existing.approved:
        return redirect("organizer_dashboard")
    form = OrganizerApplicationForm(request.POST or None, request.FILES or None, instance=existing)
    if request.method == "POST" and form.is_valid():
        org = form.save(commit=False)
        org.user = request.user
        org.approved = False
        org.save()
        notify(request.user, "Organizer application received",
               "Our team will review your application and get back to you shortly.")
        messages.success(request, "Application submitted! You'll be notified once approved.")
        return redirect("organizer_dashboard")
    return render(request, "ticket/organizer/apply.html", {"form": form, "existing": existing})


@organizer_required
def dashboard(request):
    org = request.organizer
    events = org.events.all()
    tickets = _paid_tickets(org)
    money = money_totals(tickets)  # recorded per ticket at the moment of sale
    since = timezone.now() - timedelta(days=29)
    daily = (tickets.filter(created_at__gte=since).annotate(day=TruncDate("created_at"))
             .values("day").annotate(n=Count("id"), amount=Sum("price_paid")).order_by("day"))
    by_day = {d["day"]: d for d in daily}
    labels, sales, amounts = [], [], []
    for i in range(30):
        day = (since + timedelta(days=i)).date()
        labels.append(day.strftime("%d %b"))
        sales.append(by_day.get(day, {}).get("n", 0))
        amounts.append(float(by_day.get(day, {}).get("amount") or 0))
    top = (tickets.values("ticket_type__event__name").annotate(n=Count("id"), amount=Sum("price_paid"))
           .order_by("-amount")[:5])
    return render(request, "ticket/organizer/dashboard.html", {
        "org": org,
        "stats": {
            "events": events.count(),
            "active": events.filter(status=Event.STATUS_APPROVED, active=True, date__gte=timezone.now()).count(),
            "tickets": tickets.count(),
            "revenue": money["gross"], "commission": money["commission"], "net": money["payout"],
            "discount": money["organizer_discount"],
            "checked_in": tickets.filter(status="USED").count(),
        },
        "chart": {"labels": labels, "sales": sales, "amounts": amounts},
        "top_events": top,
        "offline": offline_summary(Ticket.objects.filter(ticket_type__event__organizer=org)),
        "recent": tickets.select_related("ticket_type__event").order_by("-created_at")[:8],
        "nav": "dashboard",
    })


@organizer_required
def event_list(request):
    events = list(request.organizer.events.select_related("organizer").annotate(
        tickets_sold=Sum("ticket_types__sold")).order_by("-date"))
    with_history = events_with_history([e.pk for e in events])
    for e in events:
        e.can_delete = e.pk not in with_history
    return render(request, "ticket/organizer/events.html", {"events": events, "nav": "events"})


@organizer_required
def event_delete(request, pk):
    """Delete an event that never had an order. Anything with sales is cancelled or hidden instead."""
    event = _own_event(request, pk)
    blockers = event_delete_blockers(event)
    error = ""
    if request.method == "POST" and not blockers:
        typed = " ".join((request.POST.get("confirm_name") or "").split()).casefold()
        if typed != " ".join(event.name.split()).casefold():
            error = "The name you typed does not match the event name."
        else:
            try:
                name = delete_event(event)
            except OrderError as exc:          # an order arrived meanwhile
                messages.error(request, str(exc))
                return redirect("organizer_event_delete", pk=pk)
            messages.success(request, f"\u201c{name}\u201d was deleted.")
            return redirect("organizer_events")
    return render(request, "ticket/organizer/event_delete.html",
                  {"event": event, "blockers": blockers, "error": error, "nav": "events"})


@organizer_required
@require_POST
def event_visibility(request, pk):
    """Hide an event from the website (or show it again). Tickets, orders and scanning keep working."""
    event = _own_event(request, pk)
    event.active = not event.active
    event.save(update_fields=["active"])
    if event.active:
        messages.success(request, f"\u201c{event.name}\u201d is shown on the website again"
                                  + ("." if event.status == Event.STATUS_APPROVED else " once it is approved."))
    else:
        messages.success(request, f"\u201c{event.name}\u201d is hidden from the website. Sold tickets still work at the gate.")
    return redirect("organizer_events")


def _save_gallery(request, event):
    for f in request.FILES.getlist("gallery"):
        EventImage.objects.create(event=event, image=f)


def _phase_post(request):
    """Copy of POST with the price-phase grid applied to the ticket forms."""
    if request.method != "POST":
        return None, None, [], None
    data = request.POST.copy()
    phases, errors, raw_rows = price_phases.parse(data)
    price_phases.prepare_ticket_data(data, phases)
    return data, phases, errors, raw_rows


def _phase_seat_errors(request, form, formset, phases, errors, event):
    """Add the 'phase seats must fit in Seats available' check once the ticket forms are valid."""
    if request.method == "POST" and not errors and form.is_valid() and formset.is_valid():
        return price_phases.check_seats(phases, formset, event)
    return errors


@organizer_required
def event_create(request):
    data, phases, phase_errors, raw_rows = _phase_post(request)
    form = EventForm(data, request.FILES or None)
    formset = TicketTypeFormSet(data, prefix="tt")
    phase_errors = _phase_seat_errors(request, form, formset, phases, phase_errors, None)
    if request.method == "POST" and form.is_valid() and formset.is_valid() and not phase_errors:
        event = form.save(commit=False)
        event.organizer = request.organizer
        event.status = Event.STATUS_PENDING if "submit" in request.POST else Event.STATUS_DRAFT
        event.save()
        formset.instance = event
        formset.save()
        price_phases.save(event, phases, formset)
        reset_seat_alerts(event.ticket_types.all())
        _save_gallery(request, event)
        messages.success(request, "Event submitted for approval." if event.status == Event.STATUS_PENDING
                         else "Draft saved.")
        return redirect("organizer_event_edit", pk=event.pk)
    return render(request, "ticket/organizer/event_form.html", {
        "form": form, "formset": formset, "nav": "events", "is_new": True,
        "phase_rows": raw_rows or [], "phase_errors": phase_errors,
    })


@organizer_required
def event_edit(request, pk):
    event = _own_event(request, pk)
    if event.status == Event.STATUS_CANCELLED:
        messages.warning(request, "Cancelled events cannot be edited.")
        return redirect("organizer_events")
    if event.is_completed:
        messages.warning(request, "This event is completed and settled, so it can no longer be edited.")
        return redirect("organizer_settlement", pk=event.pk)
    data, phases, phase_errors, raw_rows = _phase_post(request)
    # Before saving: what the date/venue and entry windows were (to detect a postponement / move)
    old = {"old_date": event.date, "old_end": event.end_date, "old_location": event.location or "",
           "old_city": event.city or ""}
    validity_before = {tt.pk: (tt.valid_from, tt.valid_until) for tt in event.ticket_types.all()}
    has_sales = Ticket.objects.filter(ticket_type__event=event, payment_status="PAID").exists()
    form = EventForm(data, request.FILES or None, instance=event)
    formset = TicketTypeFormSet(data, instance=event, prefix="tt")
    phase_errors = _phase_seat_errors(request, form, formset, phases, phase_errors, event)
    if request.method == "POST" and form.is_valid() and formset.is_valid() and not phase_errors:
        event = form.save(commit=False)
        if "submit" in request.POST and event.status in (Event.STATUS_DRAFT, Event.STATUS_REJECTED):
            event.status = Event.STATUS_PENDING
        event.save()
        formset.save()
        price_phases.save(event, phases, formset)
        reset_seat_alerts(event.ticket_types.all())
        _save_gallery(request, event)
        msg = "Event saved." + (" Submitted for approval." if event.status == Event.STATUS_PENDING else "")
        if has_sales:
            # entry windows the organizer did not edit in this save move with the event
            told = reschedule_event(event, validity_before=validity_before,
                                    offer_refunds=form.cleaned_data.get("offer_refunds"),
                                    message=form.cleaned_data.get("change_message") or "", **old)
            if told:
                msg += f" {told} ticket holder{'s were' if told != 1 else ' was'} told about the new date/venue."
        messages.success(request, msg)
        return redirect("organizer_event_edit", pk=event.pk)
    return render(request, "ticket/organizer/event_form.html", {
        "form": form, "formset": formset, "event": event, "nav": "events", "is_new": False, "has_sales": has_sales,
        "phase_rows": raw_rows if raw_rows is not None else price_phases.initial_rows(event, formset),
        "phase_errors": phase_errors,
    })


@organizer_required
@require_POST
def event_image_delete(request, pk, image_id):
    event = _own_event(request, pk)
    EventImage.objects.filter(pk=image_id, event=event).delete()
    messages.info(request, "Image removed.")
    return redirect("organizer_event_edit", pk=pk)


@organizer_required
def event_cancel(request, pk):
    event = _own_event(request, pk)
    form = CancelEventForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        n = cancel_event(event, form.cleaned_data["reason"])
        messages.success(request, f"Event cancelled. {n} ticket holder(s) notified.")
        return redirect("organizer_events")
    return render(request, "ticket/organizer/event_cancel.html", {"event": event, "form": form, "nav": "events"})


@organizer_required
def attendees(request, pk):
    event = _own_event(request, pk)
    # Online (paid) tickets plus offline QR tickets generated by the super admin (shown as "Offline")
    tickets = (Ticket.objects.filter(ticket_type__event=event, payment_status__in=Ticket.ADMITTABLE_PAYMENT)
               .select_related("ticket_type", "order").order_by("source", "purchaser_name", "ticket_number"))
    q = request.GET.get("q", "").strip()
    if q:
        tickets = tickets.filter(Q(purchaser_name__icontains=q) | Q(purchaser_phone__icontains=q) |
                                 Q(ticket_number__icontains=q) | Q(purchaser_email__icontains=q))
    if request.GET.get("export") == "csv":
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="attendees-{event.slug or event.pk}.csv"'
        w = csv.writer(resp)
        w.writerow(["Ticket No", "Name", "Phone", "Email", "Ticket Type", "Price", "Status", "Checked in at", "Order",
                    "Source"])
        for t in tickets:
            w.writerow([t.display_number, t.purchaser_name, t.purchaser_phone, t.purchaser_email, t.ticket_type.name,
                        t.effective_price, t.status,
                        timezone.localtime(t.used_time).strftime("%Y-%m-%d %H:%M") if t.used_time else "",
                        t.order.purchase_order_id if t.order else "",
                        "Offline QR" if t.is_offline else "Online"])
        return resp
    return render(request, "ticket/organizer/attendees.html", {
        "event": event, "tickets": tickets, "q": q, "nav": "events",
        "checked_in": tickets.filter(status="USED").count(),
    })


@organizer_required
def event_notify(request, pk):
    event = _own_event(request, pk)
    form = AttendeeMessageForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        n = broadcast_to_attendees(event, form.cleaned_data["title"], form.cleaned_data["message"])
        messages.success(request, f"Notification sent to {n} attendee(s).")
        return redirect("organizer_attendees", pk=event.pk)
    return render(request, "ticket/organizer/notify.html", {"event": event, "form": form, "nav": "events"})


@organizer_required
def reports(request):
    org = request.organizer
    rows = [finish_money(r) for r in
            _paid_tickets(org).values("ticket_type__event__id", "ticket_type__event__name", "ticket_type__name")
            .annotate(**money_aggregates()).order_by("ticket_type__event__name", "ticket_type__name")]
    rates = {e.pk: e.effective_commission for e in org.events.all()}
    for r in rows:
        r["rate"] = rates.get(r["ticket_type__event__id"])
    totals = money_totals(_paid_tickets(org))
    totals["deductions"] = totals["commission"] + totals["organizer_discount"]
    rate = org.effective_commission
    # Offline QR tickets (generated by the super admin for printed tickets) - reported separately;
    # no commission/payout here because that money did not go through online payment.
    offline_rows = list(
        Ticket.objects.filter(ticket_type__event__organizer=org, source=Ticket.SOURCE_OFFLINE)
        .exclude(status="CANCELLED")
        .values("ticket_type__event__name", "ticket_type__name")
        .annotate(n=Count("id"), value=Sum("price_paid"), scanned=Count("id", filter=Q(status="USED")))
        .order_by("ticket_type__event__name", "ticket_type__name"))
    offline_totals = {"n": sum(r["n"] for r in offline_rows), "scanned": sum(r["scanned"] for r in offline_rows),
                      "value": sum((r["value"] or Decimal("0") for r in offline_rows), Decimal("0"))}
    if request.GET.get("export") == "csv":
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = 'attachment; filename="sales-report.csv"'
        w = csv.writer(resp)
        w.writerow(["Event", "Ticket type", "Commission % (current)", "Tickets sold", "Gross (Rs)",
                    "Your discount share (Rs)", "Commission (Rs)", "Your payout (Rs)"])
        for r in rows:
            w.writerow([r["ticket_type__event__name"], r["ticket_type__name"], r["rate"], r["tickets"], r["gross"],
                        r["organizer_discount"], r["commission"], r["payout"]])
        w.writerow(["TOTAL", "", "", totals["tickets"], totals["gross"], totals["organizer_discount"],
                    totals["commission"], totals["payout"]])
        if offline_rows:
            w.writerow([])
            w.writerow(["OFFLINE QR TICKETS (generated, not paid online)", "", "QR codes", "Value (Rs)", "Scanned"])
            for r in offline_rows:
                w.writerow([r["ticket_type__event__name"], r["ticket_type__name"], r["n"], r["value"] or 0, r["scanned"]])
            w.writerow(["OFFLINE TOTAL", "", offline_totals["n"], offline_totals["value"], offline_totals["scanned"]])
        return resp
    return render(request, "ticket/organizer/reports.html",
                  {"rows": rows, "totals": totals, "rate": rate, "nav": "reports",
                   "offline_rows": offline_rows, "offline_totals": offline_totals})


@organizer_required
def settlement(request, pk):
    """Read-only final numbers for one of the organizer's events (frozen once MeroTicket completes it)."""
    event = _own_event(request, pk)
    return render(request, "ticket/organizer/settlement.html", {
        "event": event, "s": event.settlement if event.is_completed else event_settlement(event), "nav": "events",
    })


@organizer_required
def event_report_view(request, pk):
    """End-of-event report for one of the organizer's events."""
    event = _own_event(request, pk)
    return render(request, "ticket/organizer/event_report.html", {"event": event, "r": event_report(event),
                                                                   "nav": "events"})


@organizer_required
def offline_tickets(request):
    """Read-only: offline QR tickets MeroTicket generated (printed tickets) for this organizer's events,
    per event and ticket type, plus each batch. Not online sales: no commission or payout."""
    org = request.organizer
    tickets = Ticket.objects.filter(ticket_type__event__organizer=org)
    event_filter = request.GET.get("event", "")
    if event_filter.isdigit():
        tickets = tickets.filter(ticket_type__event_id=event_filter)
    offline_events, offline_totals = offline_breakdown(tickets)
    if request.GET.get("export") == "csv":
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = 'attachment; filename="offline-tickets.csv"'
        offline_breakdown_csv(resp, offline_events, offline_totals, with_organizer=False)
        return resp
    batches = (OfflineBatch.objects.filter(event__organizer=org).select_related("event", "ticket_type")
               .annotate(scanned=Count("tickets", filter=Q(tickets__status="USED")),
                         active=Count("tickets", filter=~Q(tickets__status="CANCELLED"))))
    if event_filter.isdigit():
        batches = batches.filter(event_id=event_filter)
    for b in batches:
        b.active_value = b.unit_value * b.active
    return render(request, "ticket/organizer/offline.html", {
        "offline_events": offline_events, "offline_totals": offline_totals, "batches": batches,
        "report_events": org.events.filter(offline_batches__isnull=False).distinct().order_by("-date"),
        "event_filter": event_filter, "nav": "offline",
    })


# ---------------------------------------------------------------------------
# Gate staff: scanner-only logins the organizer creates for people at the gate
# ---------------------------------------------------------------------------
@organizer_required
def gate_staff_list(request):
    org = request.organizer
    form = GateStaffCreateForm(request.POST or None, organizer=org)
    if request.method == "POST" and form.is_valid():
        gs = form.save()
        messages.success(request, f"Scanner login created for {gs.display_name}. Username: {gs.user.username} – "
                                  f"share the username and password with them. They open the site, log in, and "
                                  f"go straight to the scanner.")
        return redirect("organizer_gate_staff")
    today = timezone.localdate()
    staff = (GateStaff.objects.filter(organizer=org).select_related("user").prefetch_related("events", "ticket_types")
             .annotate(today_total=Count("user__scanlog", filter=Q(user__scanlog__scanned_at__date=today), distinct=True),
                       today_admitted=Count("user__scanlog", filter=Q(user__scanlog__scanned_at__date=today,
                                                                      user__scanlog__result="valid"), distinct=True),
                       all_admitted=Count("user__scanlog", filter=Q(user__scanlog__result="valid"), distinct=True)))
    return render(request, "ticket/organizer/gate_staff.html", {"form": form, "staff": staff, "nav": "gate"})


@organizer_required
def gate_staff_detail(request, pk):
    from .staff import scan_log_context
    gs = get_object_or_404(GateStaff.objects.select_related("user"), pk=pk, organizer=request.organizer)
    edit_form = GateStaffEditForm(gate_staff=gs)
    pw_form = GateStaffPasswordForm(gate_staff=gs)
    if request.method == "POST":
        if request.POST.get("action") == "password":
            pw_form = GateStaffPasswordForm(request.POST, gate_staff=gs)
            if pw_form.is_valid():
                pw_form.save()
                messages.success(request, f"Password changed for {gs.display_name}. They were signed out everywhere "
                                          f"and must log in with the new password.")
                return redirect("organizer_gate_staff_detail", pk=gs.pk)
        else:
            edit_form = GateStaffEditForm(request.POST, gate_staff=gs)
            if edit_form.is_valid():
                edit_form.save()
                messages.success(request, f"{gs.display_name} updated" +
                                 ("." if gs.active else " – deactivated: they can no longer log in or scan."))
                return redirect("organizer_gate_staff_detail", pk=gs.pk)
    ctx = scan_log_context(gs.user, request.GET.get("when", "today"))
    ctx.update({"gs": gs, "edit_form": edit_form, "pw_form": pw_form, "nav": "gate"})
    return render(request, "ticket/organizer/gate_staff_detail.html", ctx)


# ---------------------------------------------------------------------------
# Coupons the organizer creates for their own events (organizer pays the discount)
# ---------------------------------------------------------------------------
@organizer_required
def coupons(request):
    org = request.organizer
    form = OrganizerCouponForm(request.POST or None, organizer=org)
    if request.method == "POST" and form.is_valid():
        c = form.save()
        messages.success(request, f"Coupon {c.code} created for {c.event.name}. The discount is deducted from your payout.")
        return redirect("organizer_coupons")
    items = Coupon.objects.filter(organizer=org).select_related("event").order_by("-id")
    platform_items = Coupon.objects.filter(organizer__isnull=True, event__organizer=org).select_related("event")
    return render(request, "ticket/organizer/coupons.html",
                  {"form": form, "items": items, "platform_items": platform_items, "nav": "coupons"})


@organizer_required
@require_POST
def coupon_toggle(request, pk):
    c = get_object_or_404(Coupon, pk=pk, organizer=request.organizer)
    c.active = not c.active
    c.save(update_fields=["active"])
    messages.info(request, f"Coupon {c.code} {'activated' if c.active else 'turned off'}.")
    return redirect("organizer_coupons")


def approve_organizer(org, commission=None):
    """Approve an organizer application. `commission` (Decimal) = their default rate for every event;
    None = keep the current one (empty = platform default)."""
    org.approved = True
    fields = ["approved"]
    if commission is not None:
        org.commission_percent = commission
        fields.append("commission_percent")
    org.save(update_fields=fields)
    Profile.objects.filter(user=org.user).update(role=Profile.ROLE_ORGANIZER)
    notify(org.user, "You're approved as an organizer 🎉",
           f"You can now create events from your organizer dashboard. MeroTicket's commission on your ticket "
           f"sales is {pct(org.effective_commission)}%, unless a different rate is agreed for a particular event.",
           link="/organizer/", email=True)
