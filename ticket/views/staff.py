import json
import re
import uuid
from datetime import timedelta
from decimal import Decimal
from functools import wraps

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate, TruncMonth
from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.conf import settings
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from ._utils import is_gate_staff, is_organizer, safe_next
from .organizer import approve_organizer
from ..forms import OfflineBatchForm
from ..models import (
    Event, GateStaff, OfflineBatch, Organizer, PaymentOrder, RefundRequest, ScanLog, StaffScanLog, Ticket, TicketDesign, pct,
)
from ..reconcile import check_order_payment, reconcile
from ..services import (
    OrderError, approve_refund, finish_money, generate_offline_batch, money_aggregates, money_totals, notify,
    cleanup_event_files, complete_event, event_file_usage, mark_refund_paid, refund_totals, event_report, event_settlement, offline_breakdown, offline_breakdown_csv, offline_summary, reopen_event, reject_refund, render_offline_sheet, retry_issue, sold_tickets, void_offline_batch,
    design_spec, render_design_template_pdf, render_design_template_png, render_design_tickets, render_tickets_png_zip,
)


def _can_scan(user):
    return user.is_authenticated and user.is_active and (user.is_staff or is_organizer(user) or is_gate_staff(user))


def _gates_for(tt, current):
    """'Send to: Gate 2 – Sita, …' – the active gate staff of this event who admit this ticket type."""
    names = [g.display_name for g in GateStaff.objects.filter(organizer_id=current.organizer_id, active=True)
             .exclude(pk=current.pk).select_related("user").prefetch_related("events", "ticket_types")
             if g.can_scan_event(tt.event) and g.can_admit_ticket_type(tt)]
    return ("Send to: " + ", ".join(names[:4])) if names else ""


# ---------------------------------------------------------------------------
# QR scanner
# ---------------------------------------------------------------------------
@login_required
def scanner_page(request):
    if not _can_scan(request.user):
        return HttpResponseForbidden("You are not authorized to access the scanner.")
    today = timezone.localdate()
    scans = ScanLog.objects.filter(staff=request.user, scanned_at__date=today)
    return render(request, "ticket/scan.html", {
        "today_valid": scans.filter(result="valid").count(),
        "today_total": scans.count(),
        "gate_staff": is_gate_staff(request.user),
    })


@login_required
def scanner_log(request):
    """Everyone who can scan sees their OWN scans: totals + a list (today or all time)."""
    if not _can_scan(request.user):
        return HttpResponseForbidden("You are not authorized to access the scanner.")
    return render(request, "ticket/scan_log.html", scan_log_context(request.user, request.GET.get("when", "today")))


def scan_log_context(user, when="today"):
    today = timezone.localdate()
    all_scans = ScanLog.objects.filter(staff=user)
    todays = all_scans.filter(scanned_at__date=today)
    shown = todays if when != "all" else all_scans
    shown = shown.select_related("ticket__ticket_type__event").order_by("-scanned_at")
    by_event = (shown.values("ticket__ticket_type__event__name")
                .annotate(total=Count("id"), admitted=Count("id", filter=Q(result="valid")))
                .order_by("-total"))
    return {
        "when": "all" if when == "all" else "today",
        "stats": {
            "today_admitted": todays.filter(result="valid").count(), "today_total": todays.count(),
            "all_admitted": all_scans.filter(result="valid").count(), "all_total": all_scans.count(),
            "rejected": shown.exclude(result="valid").count(),
        },
        "by_event": by_event,
        "scans": shown[:300],
        "scanner_user": user,
    }


@require_POST
@login_required
def verify_ticket(request):
    """POST JSON {"qr_data": "TICKET:<id>:<token>"} → valid / used / too_early / invalid."""
    if not _can_scan(request.user):
        return JsonResponse({"status": "invalid", "message": "Not authorized"}, status=403)
    try:
        qr_data = (json.loads(request.body).get("qr_data") or "").strip()
    except (ValueError, AttributeError):
        return JsonResponse({"status": "invalid", "message": "Invalid request"}, status=400)

    # Accept either the QR payload "TICKET:<uuid>:<token>" or, for manual entry when the
    # camera can't read the code, the printed ticket number "EVT-2026-000012".
    lookup = None
    number = qr_data.upper().replace(" ", "")
    if re.fullmatch(r"EVT-\d{4}-\d{1,9}", number):
        y, n = number.split("-")[1:]
        lookup = {"ticket_number": f"EVT-{y}-{int(n):06d}"}
    else:
        parts = qr_data.split(":")
        if len(parts) != 3 or parts[0] != "TICKET":
            return JsonResponse({"status": "invalid", "message": "Not a MeroTicket QR code"}, status=400)
        try:
            uuid.UUID(parts[1])
        except ValueError:
            return JsonResponse({"status": "invalid", "message": "Ticket not found"}, status=404)
        lookup = {"id": parts[1], "qr_token": parts[2]}

    org = is_organizer(request.user) if not request.user.is_staff else None
    gate = is_gate_staff(request.user) if not (request.user.is_staff or org) else None

    def log(ticket, result):
        ScanLog.objects.create(ticket=ticket, staff=request.user, result=result)
        StaffScanLog.objects.create(staff=request.user, ticket=ticket, ticket_type=ticket.ticket_type,
                                    result=result, price=ticket.effective_price)

    try:
        with transaction.atomic():
            ticket = Ticket.objects.select_for_update().select_related("ticket_type__event").get(**lookup)
            tt = ticket.ticket_type
            event = tt.event
            info = {"event": event.name, "type": tt.name + (" · OFFLINE" if ticket.is_offline else ""),
                    "type_name": tt.name, "color": tt.scanner_color,
                    "holder": ticket.purchaser_name or "", "ticket_number": ticket.display_number,
                    "offline": ticket.is_offline}

            if org and event.organizer_id != org.pk:
                return JsonResponse({"status": "invalid", "message": "This ticket is for another organizer's event",
                                     **info}, status=403)
            if gate and not gate.can_scan_event(event):
                msg = ("This ticket is for another organizer's event" if event.organizer_id != gate.organizer_id
                       else "You are not assigned to scan this event")
                return JsonResponse({"status": "invalid", "message": msg, **info}, status=403)
            if ticket.payment_status not in Ticket.ADMITTABLE_PAYMENT:  # paid online, or offline QR
                log(ticket, "not_paid")
                return JsonResponse({"status": "invalid", "message": "Payment not completed", **info})
            if ticket.status == "CANCELLED":
                log(ticket, "cancelled")
                return JsonResponse({"status": "invalid", "message": "Ticket cancelled / refunded", **info})

            now = timezone.now()
            if tt.valid_from and now < tt.valid_from:
                log(ticket, "too_early")
                return JsonResponse({"status": "too_early", "message": "Ticket not yet valid",
                                     "valid_from": timezone.localtime(tt.valid_from).strftime("%d %b %Y %I:%M %p"),
                                     **info})
            if tt.valid_until and now > tt.valid_until:
                log(ticket, "expired")
                return JsonResponse({"status": "invalid", "message": "Ticket expired", **info})
            if ticket.status == "USED":
                log(ticket, "already_used")
                used = timezone.localtime(ticket.used_time).strftime("%d %b %I:%M %p") if ticket.used_time else ""
                return JsonResponse({"status": "used", "message": f"Already used {used}".strip(), **info})
            if gate and not gate.can_admit_ticket_type(tt):
                # Not marked as used: the holder still gets in at the right gate.
                log(ticket, "wrong_gate")
                return JsonResponse({"status": "wrong_gate", "message": f"Wrong gate – this is a {tt.name} ticket",
                                     "note": _gates_for(tt, gate), **info})

            ticket.status = "USED"
            ticket.used_time = now
            ticket.used_by = request.user
            ticket.save(update_fields=["status", "used_time", "used_by"])
            log(ticket, "valid")
    except Ticket.DoesNotExist:
        return JsonResponse({"status": "invalid", "message": "Ticket not found"}, status=404)

    return JsonResponse({"status": "valid", "message": "Entry allowed", "ticket_id": str(ticket.id), **info})


# ---------------------------------------------------------------------------
# Admin dashboard (statistics + approval queues)
# ---------------------------------------------------------------------------
@staff_member_required
def panel_dashboard(request):
    now = timezone.now()
    today = timezone.localdate()
    paid = PaymentOrder.objects.filter(status=PaymentOrder.STATUS_PAID)
    tickets = Ticket.objects.filter(payment_status="PAID")

    since = now - timedelta(days=29)
    daily = {d["day"]: d for d in paid.filter(verified_at__gte=since).annotate(day=TruncDate("verified_at"))
             .values("day").annotate(amount=Sum("total_amount"), n=Count("id"))}
    labels, revenue, orders = [], [], []
    for i in range(30):
        day = (since + timedelta(days=i)).date()
        labels.append(day.strftime("%d %b"))
        revenue.append(float(daily.get(day, {}).get("amount") or 0))
        orders.append(daily.get(day, {}).get("n", 0))

    tickets_daily = {d["day"]: d["n"] for d in tickets.filter(created_at__gte=since)
                     .annotate(day=TruncDate("created_at")).values("day").annotate(n=Count("id"))}
    ticket_series = [tickets_daily.get((since + timedelta(days=i)).date(), 0) for i in range(30)]

    year_ago = now - timedelta(days=365)
    regs = (User.objects.filter(date_joined__gte=year_ago).annotate(m=TruncMonth("date_joined"))
            .values("m").annotate(n=Count("id")).order_by("m"))

    top_events = (tickets.values("ticket_type__event__name").annotate(n=Count("id"), amount=Sum("price_paid"))
                  .order_by("-n")[:5])

    month_start = today.replace(day=1)
    return render(request, "ticket/panel/dashboard.html", {
        "stats": {
            "users": User.objects.count(),
            "organizers": Organizer.objects.filter(approved=True).count(),
            "events": Event.objects.count(),
            "active_events": Event.objects.published().upcoming().count(),
            "today_sales": paid.filter(verified_at__date=today).aggregate(v=Sum("total_amount"))["v"] or Decimal(0),
            "month_revenue": paid.filter(verified_at__date__gte=month_start).aggregate(v=Sum("total_amount"))["v"]
                             or Decimal(0),
            "payments": paid.count(),
            "pending_refunds": RefundRequest.objects.filter(status="pending").count(),
        },
        # Offline QR tickets (generated, not paid online) - reported separately from online revenue
        "offline": offline_summary(Ticket.objects.all()),
        # Our income (commission minus platform-paid discounts) this month - details on Sales & income
        "month_income": money_totals(sold_tickets().filter(order__verified_at__date__gte=month_start))["income"],
        "default_rate": Decimal(str(settings.DEFAULT_COMMISSION_PERCENT)),
        "chart": {
            "labels": labels, "revenue": revenue, "orders": orders, "tickets": ticket_series,
            "reg_labels": [r["m"].strftime("%b %Y") for r in regs if r["m"]],
            "reg_values": [r["n"] for r in regs if r["m"]],
            "top_labels": [t["ticket_type__event__name"] for t in top_events],
            "top_values": [t["n"] for t in top_events],
        },
        "pending_organizers": Organizer.objects.filter(approved=False).select_related("user")[:10],
        "pending_events": Event.objects.filter(status=Event.STATUS_PENDING).select_related("organizer")[:10],
        "pending_refunds": RefundRequest.objects.filter(status="pending").select_related("order", "user", "event")[:10],
        "refunds_owed": refund_totals(RefundRequest.objects.all())["owed"],
        "recent_orders": paid.order_by("-verified_at")[:8],
        "attention_orders": PaymentOrder.objects.filter(needs_attention=True).order_by("-created_at")[:20],
        "pending_payments": PaymentOrder.objects.filter(
            is_verified=False, status=PaymentOrder.STATUS_PENDING, created_at__gte=now - timedelta(days=3),
        ).filter(Q(pidx__isnull=False) | Q(fonepayqrrequest__isnull=False)).distinct().count(),
    })


def parse_rate(raw):
    """'' -> (None, None) | '7.5' -> (Decimal('7.50'), None) | bad -> (None, error message)."""
    raw = (raw or "").strip()
    if raw == "":
        return None, None
    try:
        rate = Decimal(raw)
    except ArithmeticError:
        return None, "Commission must be a number between 0 and 100."
    if not (0 <= rate <= 100):
        return None, "Commission must be a number between 0 and 100."
    return rate.quantize(Decimal("0.01")), None


@staff_member_required
@require_POST
def panel_action(request, kind, pk, action):
    note = request.POST.get("note", "")
    if kind == "organizer":
        org = get_object_or_404(Organizer, pk=pk)
        if action == "approve":
            rate, error = parse_rate(request.POST.get("commission")) if request.user.is_superuser else (None, None)
            if error:
                messages.error(request, error)
                return redirect("panel_dashboard")
            approve_organizer(org, commission=rate)
            messages.success(request, f"Organizer {org} approved at {pct(org.effective_commission)}% commission"
                                      f"{'' if org.commission_percent is not None else ' (platform default)'}.")
        elif action == "reject":
            notify(org.user, "Organizer application not approved",
                   note or "Unfortunately your organizer application was not approved.", email=True)
            org.delete()
            messages.info(request, "Organizer application rejected.")
    elif kind == "event":
        event = get_object_or_404(Event, pk=pk)
        if action == "approve":
            # only the super admin sets commission; empty = the organizer's rate (or the platform default)
            rate, error = parse_rate(request.POST.get("commission")) if request.user.is_superuser else (None, None)
            if error:
                messages.error(request, f"'{event.name}' not approved: {error}")
                return redirect("panel_dashboard")
            event.status = Event.STATUS_APPROVED
            event.active = True
            fields = ["status", "active"]
            if rate is not None:
                event.commission_percent = rate
                fields.append("commission_percent")
            event.save(update_fields=fields)
            src = {"event": "agreed for this event", "organizer": "your standard rate",
                   "default": "standard rate"}[event.commission_source]
            if event.organizer:
                notify(event.organizer.user, f"Event approved: {event.name}",
                       f"Your event is now live. Commission on its ticket sales: {pct(event.effective_commission)}% ({src}).",
                       link=event.get_absolute_url(), email=True)
            messages.success(request, f"Event '{event.name}' approved at {pct(event.effective_commission)}% commission "
                                      f"({event.commission_source} rate).")
        elif action == "reject":
            event.status = Event.STATUS_REJECTED
            event.rejection_reason = note[:255]
            event.save(update_fields=["status", "rejection_reason"])
            if event.organizer:
                notify(event.organizer.user, f"Event needs changes: {event.name}", note or "Please review your event.",
                       link=f"/organizer/events/{event.pk}/edit/", email=True)
            messages.info(request, f"Event '{event.name}' rejected.")
    elif kind == "payments" and action == "reconcile":
        s = reconcile(days=int(request.POST.get("days") or 3), limit=100)
        messages.success(request, f"Checked {s['checked']} unpaid order(s): {s.get('paid', 0)} were actually paid "
                                  f"(tickets issued), {s.get('flagged', 0)} need review, "
                                  f"{s.get('processing', 0)} still processing.")
    elif kind == "order":
        order = get_object_or_404(PaymentOrder, pk=pk)
        if action == "check":
            state = check_order_payment(order, force=True)
            messages.info(request, f"{order.purchase_order_id}: gateway says '{state}'.")
        elif action == "retry":
            result = retry_issue(order)
            messages.info(request, f"{order.purchase_order_id}: {result}")
        elif action == "resolve":
            order.needs_attention = False
            order.attention_reason += f"\n[resolved by {request.user.username} {timezone.localtime():%Y-%m-%d %H:%M}] {note}"
            order.save(update_fields=["needs_attention", "attention_reason"])
            messages.success(request, f"{order.purchase_order_id} marked as resolved.")
    elif kind == "refund":
        refund = get_object_or_404(RefundRequest, pk=pk)
        settled = [e.name for e in ([refund.event] if refund.event else refund.order.events) if e.is_completed]
        if action == "approve" and settled:
            messages.error(request, f"{', '.join(settled)} is completed (settled). Reopen it from its settlement page "
                                    f"before approving this refund.")
        elif action == "approve":
            approve_refund(refund, note)
            messages.success(request, "Refund approved. Remember to return the money through the payment gateway.")
        elif action == "reject":
            reject_refund(refund, note)
            messages.info(request, "Refund rejected.")
    return redirect("panel_dashboard")


# ---------------------------------------------------------------------------
# Offline QR tickets - SUPER ADMIN ONLY (organizers and normal staff cannot generate)
# ---------------------------------------------------------------------------
def superuser_required(view):
    @wraps(view)
    @login_required
    def wrapper(request, *args, **kwargs):
        if not (request.user.is_active and request.user.is_superuser):
            return HttpResponseForbidden("Only the super admin can manage offline QR tickets.")
        return view(request, *args, **kwargs)
    return wrapper


def _download_url(batch, fmt, design_id=None):
    from urllib.parse import urlencode
    return reverse("offline_tickets", args=[batch.pk]) + "?" + urlencode(
        {"fmt": fmt, "design": design_id if design_id is not None else (batch.design_id or "")})


@superuser_required
def offline_batches(request):
    """Generate flow: event -> ticket type -> quantity -> price -> design (saved / upload / none)
    -> PDF or PNG. After generating, the page reloads and starts the download."""
    form = OfflineBatchForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        try:
            with transaction.atomic():
                batch = generate_offline_batch(ticket_type=d["ticket_type"], quantity=d["quantity"],
                                               unit_value=d["unit_value"], note=d["note"], user=request.user)
                design = d["saved_design"]
                if d["design_image"]:
                    design = TicketDesign.objects.create(
                        event=d["event"], name=f"{d['ticket_type'].name} - batch #{batch.pk}",
                        image=d["design_image"], created_by=request.user)
                if design:
                    batch.design = design
                    batch.save(update_fields=["design"])
        except OrderError as exc:
            messages.error(request, str(exc))
        else:
            what = "designed tickets" if design else "QR codes"
            messages.success(request, f"Generated {batch.quantity} {what} for {batch.ticket_type}. "
                                      f"Your download starts automatically.")
            if form.low_resolution:
                messages.warning(request, "The uploaded design is low resolution and may print blurry.")
            return redirect(reverse("offline_batches") + f"?ready={batch.pk}&fmt={d['output']}")
    # Per-event report (optionally one event) + CSV
    event_filter = request.GET.get("event", "")
    scoped = Ticket.objects.all()
    if event_filter.isdigit():
        scoped = scoped.filter(ticket_type__event_id=event_filter)
    offline_events, offline_totals = offline_breakdown(scoped)
    if request.GET.get("export") == "csv":
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = 'attachment; filename="offline-tickets-by-event.csv"'
        offline_breakdown_csv(resp, offline_events, offline_totals)
        return resp
    report_events = Event.objects.filter(offline_batches__isnull=False).distinct().order_by("-date")

    batches = (OfflineBatch.objects.select_related("event", "ticket_type", "created_by", "design")
               .annotate(scanned=Count("tickets", filter=Q(tickets__status="USED")),
                         active=Count("tickets", filter=~Q(tickets__status="CANCELLED"))))
    if event_filter.isdigit():
        batches = batches.filter(event_id=event_filter)
    designs = list(TicketDesign.objects.select_related("event").order_by("event__date", "-created_at"))
    by_event = {}
    for dz in designs:
        by_event.setdefault(dz.event_id, []).append(dz)
    for b in batches:
        b.active_value = b.unit_value * b.active  # value of codes that still count (not voided)
        b.designs = by_event.get(b.event_id, [])
    ready = None
    ready_pk, ready_fmt = request.GET.get("ready"), request.GET.get("fmt")
    if ready_pk and ready_pk.isdigit() and ready_fmt in ("pdf", "png"):
        rb = OfflineBatch.objects.select_related("design").filter(pk=ready_pk).first()
        if rb:
            ready = {"batch": rb, "fmt": ready_fmt, "url": _download_url(rb, ready_fmt)}
    return render(request, "ticket/panel/offline.html", {
        "form": form, "batches": batches, "summary": offline_summary(Ticket.objects.all()),
        "designs": designs, "spec": design_spec(), "ready": ready,
        "offline_events": offline_events, "offline_totals": offline_totals,
        "report_events": report_events, "event_filter": event_filter,
    })


@superuser_required
def offline_sheet(request, pk):
    batch = get_object_or_404(OfflineBatch.objects.select_related("event", "ticket_type"), pk=pk)
    resp = HttpResponse(render_offline_sheet(batch), content_type="application/pdf")
    resp["Content-Disposition"] = f'attachment; filename="offline-qr-batch-{batch.pk}.pdf"'
    return resp


@superuser_required
def offline_tickets(request, pk):
    """Download a batch: ?fmt=pdf|png and ?design=<id> (one of the event's designs) or empty for
    plain QR codes. PDF = print sheet; PNG = ZIP with one image per ticket."""
    batch = get_object_or_404(OfflineBatch.objects.select_related("event", "ticket_type"), pk=pk)
    fmt = request.GET.get("fmt", "pdf")
    if fmt not in ("pdf", "png"):
        raise Http404
    design_id = request.GET.get("design", "")
    design = get_object_or_404(TicketDesign, pk=design_id, event=batch.event) if design_id else None
    name = f"tickets-batch-{batch.pk}" + (f"-design-{design.pk}" if design else "-qr")
    if fmt == "png":
        return FileResponse(render_tickets_png_zip(batch, design), as_attachment=True, filename=f"{name}.zip",
                            content_type="application/zip")
    pdf = render_design_tickets(batch, design) if design else render_offline_sheet(batch)
    resp = HttpResponse(pdf, content_type="application/pdf")
    resp["Content-Disposition"] = f'attachment; filename="{name}.pdf"'
    return resp


@superuser_required
def offline_design_template(request, fmt):
    """Template to give designers: 'png' = artboard at 300 DPI, 'pdf' = real-size spec sheet."""
    if fmt not in ("png", "pdf"):
        raise Http404
    if fmt == "png":
        resp = HttpResponse(render_design_template_png(), content_type="image/png")
    else:
        resp = HttpResponse(render_design_template_pdf(), content_type="application/pdf")
    resp["Content-Disposition"] = f'attachment; filename="meroticket-ticket-template.{fmt}"'
    return resp


@superuser_required
@require_POST
def offline_design_delete(request, pk):
    d = get_object_or_404(TicketDesign, pk=pk)
    d.image.delete(save=False)
    d.delete()
    messages.info(request, f"Design \"{d.name}\" deleted.")
    return redirect(reverse("offline_batches") + "#designs")


@superuser_required
@require_POST
def offline_void(request, pk):
    batch = get_object_or_404(OfflineBatch.objects.select_related("event"), pk=pk)
    if batch.event.is_completed:
        messages.error(request, f"{batch.event.name} is completed (settled). Reopen it before voiding a batch.")
        return redirect("offline_batches")
    n = void_offline_batch(batch, user=request.user)
    messages.success(request, f"Batch #{batch.pk} voided: {n} unused QR code(s) cancelled and their seats returned. "
                              f"Already-scanned tickets are kept.")
    return redirect("offline_batches")


# ---------------------------------------------------------------------------
# Sales & income - SUPER ADMIN ONLY: every event's sales, our commission, organizer payouts
# ---------------------------------------------------------------------------
def _date(value):
    from datetime import date
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


@superuser_required
def sales_report(request):
    import csv
    g = request.GET
    d_from, d_to = _date(g.get("from")), _date(g.get("to"))
    org_id = g.get("organizer") if (g.get("organizer") or "").isdigit() else ""
    event_id = g.get("event") if (g.get("event") or "").isdigit() else ""

    def scoped(qs, date_field="order__verified_at"):
        if d_from:
            qs = qs.filter(**{f"{date_field}__date__gte": d_from})
        if d_to:
            qs = qs.filter(**{f"{date_field}__date__lte": d_to})
        if org_id:
            qs = qs.filter(ticket_type__event__organizer_id=org_id)
        if event_id:
            qs = qs.filter(ticket_type__event_id=event_id)
        return qs

    tickets = scoped(sold_tickets())
    summary = money_totals(tickets)
    refunded = money_totals(scoped(Ticket.objects.filter(payment_status="REFUNDED", source=Ticket.SOURCE_ONLINE)))
    offline = offline_summary(scoped(Ticket.objects.all(), "created_at"))

    # one row per event (events without sales too, so a rate can be set before tickets sell)
    rows = {r["ticket_type__event_id"]: finish_money(r) for r in
            tickets.values("ticket_type__event_id").annotate(**money_aggregates())}
    events = Event.objects.select_related("organizer").order_by("-date")
    if org_id:
        events = events.filter(organizer_id=org_id)
    if event_id:
        events = events.filter(pk=event_id)
    zero = finish_money({k: 0 for k in ("gross", "discount", "platform_discount", "commission")})
    event_rows = [{"event": e, **rows.get(e.pk, {**zero, "tickets": 0})} for e in events]

    org_rows = [finish_money(r) for r in tickets.values("ticket_type__event__organizer__company_name")
                .annotate(**money_aggregates()).order_by("-gross")]
    month_rows = [finish_money(r) for r in tickets.annotate(month=TruncMonth("order__verified_at"))
                  .values("month").annotate(**money_aggregates()).order_by("-month")[:12]]

    if g.get("export") == "csv":
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = 'attachment; filename="sales-and-income.csv"'
        w = csv.writer(resp)
        w.writerow(["Event", "Organizer", "Event date", "Current commission %", "Tickets sold", "Gross (Rs)",
                    "Discount (Rs)", "of which platform-paid (Rs)", "Paid by customers (Rs)",
                    "Commission (Rs)", "Platform income (Rs)", "Organizer payout (Rs)"])
        for r in event_rows:
            e = r["event"]
            w.writerow([e.name, e.organizer.company_name if e.organizer else "", f"{e.date:%Y-%m-%d}",
                        e.effective_commission, r["tickets"], r["gross"], r["discount"], r["platform_discount"],
                        r["paid"], r["commission"], r["income"], r["payout"]])
        w.writerow(["TOTAL", "", "", "", summary["tickets"], summary["gross"], summary["discount"],
                    summary["platform_discount"], summary["paid"], summary["commission"], summary["income"],
                    summary["payout"]])
        w.writerow([])
        w.writerow(["Refunded", "", "", "", refunded["tickets"], "", "", "", refunded["paid"]])
        w.writerow(["Offline QR (not online revenue)", "", "", "", offline["n"], offline["value"]])
        return resp

    return render(request, "ticket/panel/sales.html", {
        "summary": summary, "refunded": refunded, "offline": offline,
        "event_rows": event_rows, "org_rows": org_rows, "month_rows": month_rows,
        "organizers": Organizer.objects.filter(approved=True).order_by("company_name"),
        "all_events": Event.objects.order_by("-date").only("pk", "name", "date"),
        "f": {"from": g.get("from", ""), "to": g.get("to", ""), "organizer": org_id, "event": event_id},
        "default_rate": Decimal(str(settings.DEFAULT_COMMISSION_PERCENT)),
        "query": request.GET.urlencode(),
    })


@superuser_required
def settlement(request, pk):
    """Final numbers of an event. After the event the super admin completes it: the numbers are frozen
    and the payout reference recorded. Can be reopened (e.g. to approve a late refund)."""
    event = get_object_or_404(Event.objects.select_related("organizer", "completed_by"), pk=pk)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "complete":
            try:
                complete_event(event, request.user, request.POST.get("payout_reference", ""),
                               request.POST.get("note", ""))
            except OrderError as exc:
                messages.error(request, str(exc))
            else:
                messages.success(request, f"{event.name} is completed. Final numbers are locked"
                                          f"{' and the organizer was notified' if event.organizer else ''}.")
        elif action == "reopen" and event.is_completed:
            reopen_event(event)
            messages.info(request, f"{event.name} reopened. Numbers are live again until you complete it.")
        elif action == "cleanup":
            try:
                usage = cleanup_event_files(event)
            except OrderError as exc:
                messages.error(request, str(exc))
            else:
                messages.success(request, f"Deleted {usage['files']} stored files "
                                          f"({usage['bytes'] / 1024 / 1024:.1f} MB). All numbers are kept.")
        return redirect("event_settlement", pk=event.pk)
    return render(request, "ticket/panel/settlement.html", {
        "event": event, "s": event.settlement if event.is_completed else event_settlement(event),
        "files": event_file_usage(event),
    })


@superuser_required
def event_report_view(request, pk):
    event = get_object_or_404(Event.objects.select_related("organizer"), pk=pk)
    return render(request, "ticket/panel/event_report.html", {"event": event, "r": event_report(event)})


@superuser_required
@require_POST
def event_commission(request, pk):
    """Super admin sets an event's commission. Only NEW sales use it; sold tickets keep their rate."""
    event = get_object_or_404(Event.objects.select_related("organizer"), pk=pk)
    raw = (request.POST.get("commission") or "").strip()
    if raw == "":
        event.commission_percent = None
    else:
        try:
            rate = Decimal(raw)
        except ArithmeticError:
            rate = None
        if rate is None or not (0 <= rate <= 100):
            messages.error(request, "Commission must be a number between 0 and 100.")
            return redirect(safe_next(request, reverse("sales_report")))
        event.commission_percent = rate.quantize(Decimal("0.01"))
    event.save(update_fields=["commission_percent"])
    messages.success(request, f"Commission for '{event.name}' is now {pct(event.effective_commission)}%"
                              f"{' (default)' if event.commission_percent is None else ''}. "
                              f"It applies to new sales; tickets already sold keep their rate.")
    return redirect(safe_next(request, reverse("sales_report")))



# ---------------------------------------------------------------------------
# Refunds: one per event, paid back OUTSIDE the payment gateways (bank / wallet / cash)
# ---------------------------------------------------------------------------
@staff_member_required
def refunds(request):
    import csv
    qs = RefundRequest.objects.select_related("order", "event", "user", "paid_by")
    if request.method == "POST":
        r = get_object_or_404(RefundRequest, pk=request.POST.get("refund"))
        action, note = request.POST.get("action"), request.POST.get("note", "").strip()
        if r.event and r.event.is_completed and action in ("approve", "paid"):
            messages.error(request, f"{r.event.name} is settled. Reopen its settlement first.")
        elif action == "approve" and r.status == RefundRequest.STATUS_PENDING:
            try:
                amount = Decimal(request.POST.get("amount") or r.amount)
            except ArithmeticError:
                messages.error(request, "Enter a valid amount.")
            else:
                approve_refund(r, note, amount=amount)
                messages.success(request, f"Refund #{r.pk} approved. Now send the money and mark it as paid.")
        elif action == "reject" and r.status == RefundRequest.STATUS_PENDING:
            reject_refund(r, note)
            messages.info(request, f"Refund #{r.pk} rejected.")
        elif action == "paid":
            try:
                mark_refund_paid(r, user=request.user, amount=request.POST.get("amount") or None,
                                 method=request.POST.get("method", ""), reference=request.POST.get("reference", ""))
            except (OrderError, ArithmeticError) as exc:
                messages.error(request, str(exc) or "Enter a valid amount.")
            else:
                messages.success(request, f"Refund #{r.pk} marked as paid. The customer was notified.")
        return redirect(request.get_full_path())

    status, event_id = request.GET.get("status", ""), request.GET.get("event", "")
    rows = qs
    if status:
        rows = rows.filter(status=status)
    if event_id.isdigit():
        rows = rows.filter(event_id=event_id)
    if request.GET.get("export") == "csv":
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = 'attachment; filename="refunds.csv"'
        w = csv.writer(resp)
        w.writerow(["#", "Requested", "Event", "Order", "Customer", "Tickets", "Requested (Rs)", "Status",
                    "Approved (Rs)", "Pay to", "Account name", "Account / wallet", "Bank", "Paid (Rs)", "Paid by",
                    "Reference", "Paid on", "Note"])
        for r in rows:
            w.writerow([r.pk, f"{r.requested_at:%Y-%m-%d}", r.event.name if r.event else "(whole order)",
                        r.order.purchase_order_id, r.order.name, r.tickets_count, r.amount, r.get_status_display(),
                        r.approved_amount or "", r.get_payout_method_display(), r.account_name, r.account_number,
                        r.bank_name, r.paid_amount or "", r.get_paid_method_display(), r.paid_reference,
                        f"{r.paid_at:%Y-%m-%d}" if r.paid_at else "", r.admin_note])
        return resp

    per_event = []
    for e in Event.objects.filter(refund_requests__isnull=False).distinct().order_by("-date"):
        per_event.append({"event": e, **refund_totals(RefundRequest.objects.filter(event=e))})
    return render(request, "ticket/panel/refunds.html", {
        "rows": rows[:300], "totals": refund_totals(qs), "per_event": per_event,
        "status": status, "event_filter": event_id, "statuses": RefundRequest.STATUS_CHOICES,
        "payout_choices": RefundRequest.PAYOUT_CHOICES,
    })


# ---------------------------------------------------------------------------
# Organizers & their default commission (super admin)
# ---------------------------------------------------------------------------
@superuser_required
def panel_organizers(request):
    from django.conf import settings as dj
    if request.method == "POST":
        org = get_object_or_404(Organizer, pk=request.POST.get("organizer"))
        rate, error = parse_rate(request.POST.get("commission"))
        if error:
            messages.error(request, error)
        else:
            before = org.effective_commission
            org.commission_percent = rate
            org.save(update_fields=["commission_percent"])
            after = org.effective_commission
            if after != before and org.approved:
                notify(org.user, "Commission rate updated",
                       f"MeroTicket's commission on your new ticket sales is now {pct(after)}% (was {pct(before)}%). "
                       f"Tickets already sold keep their rate; events with their own agreed rate are not affected.",
                       link="/organizer/", email=True)
            messages.success(request, f"{org.company_name}: commission is now {pct(after)}%"
                                      f"{' (platform default)' if rate is None else ''}. It applies to new sales of "
                                      f"their events that have no rate of their own.")
        return redirect(request.get_full_path())
    orgs = (Organizer.objects.select_related("user")
            .annotate(n_events=Count("events", distinct=True),
                      n_own_rate=Count("events", filter=Q(events__commission_percent__isnull=False), distinct=True))
            .order_by("-approved", "company_name"))
    return render(request, "ticket/panel/organizers.html", {
        "orgs": orgs, "default_rate": Decimal(str(dj.DEFAULT_COMMISSION_PERCENT)),
    })
