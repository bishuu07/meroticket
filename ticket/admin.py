import csv

from django.contrib import admin, messages
from django.contrib.auth.models import User
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.utils.html import format_html
from django.utils.safestring import mark_safe

from .models import (
    Category, Coupon, Display, Event, EventImage, GateStaff, NewsletterSubscriber, Notification, OfflineBatch, OrderItem,
    Organizer,
    Page, PaymentLog, PaymentOrder, Profile, RefundRequest, Review, ScanLog, SiteSettings, Testimonial, Ticket, TicketDesign, TicketType,
    Wishlist,
)
from .services import approve_refund, cancel_event, notify, reject_refund, retry_issue, send_tickets_email


def export_csv(filename, header, rows):
    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = f'attachment; filename="{filename}"'
    w = csv.writer(resp)
    w.writerow(header)
    w.writerows(rows)
    return resp


# ---------------------------------------------------------------------------
# Users & organizers
# ---------------------------------------------------------------------------
@admin.register(Profile)
class ProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "role", "phone", "email_verified", "created_at")
    list_filter = ("role", "email_verified")
    search_fields = ("user__username", "user__email", "user__first_name", "phone")


@admin.register(Organizer)
class OrganizerAdmin(admin.ModelAdmin):
    list_display = ("company_name", "user", "contact_no", "pan_number", "approved", "commission_percent", "created_at")
    list_filter = ("approved",)
    search_fields = ("company_name", "user__email", "pan_number")
    actions = ["approve"]

    @admin.action(description="Approve selected organizers")
    def approve(self, request, queryset):
        from .views.organizer import approve_organizer
        for org in queryset.filter(approved=False):
            approve_organizer(org)
        self.message_user(request, "Organizers approved.")


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------
@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "icon", "slug", "order")
    list_editable = ("order",)
    prepopulated_fields = {"slug": ("name",)}


class TicketTypeInline(admin.TabularInline):
    model = TicketType
    extra = 0
    fields = ("name", "price", "early_bird_price", "early_bird_until", "limit", "sold", "max_per_order",
              "valid_from", "valid_until", "active", "badge_color")
    readonly_fields = ("sold",)


class EventImageInline(admin.TabularInline):
    model = EventImage
    extra = 0


class TicketDesignInline(admin.TabularInline):
    model = TicketDesign
    extra = 0
    fields = ("name", "image", "created_by", "created_at")
    readonly_fields = ("created_by", "created_at")


@admin.register(Event)
class EventAdmin(admin.ModelAdmin):
    list_display = ("name", "date", "category", "organizer", "status", "active", "featured", "commission_percent", "location")
    list_filter = ("status", "active", "featured", "category")
    list_editable = ("featured",)
    search_fields = ("name", "location", "organizer__company_name")
    inlines = [TicketTypeInline, EventImageInline, TicketDesignInline]
    actions = ["approve", "reject", "cancel"]
    fieldsets = (
        (None, {"fields": ("name", "slug", "category", "organizer", "image", "description")}),
        ("When & where", {"fields": ("date", "end_date", "location", "city", "map_url")}),
        ("Publishing", {"fields": ("status", "rejection_reason", "active", "featured", "terms")}),
        ("Refunds & transfers", {"fields": ("refund_policy", "refund_days", "allow_transfers"),
                                 "description": "Shown to buyers before they pay. Changing the date in admin does NOT "
                                                "email ticket holders - use the organizer's event form for that."}),
        ("Commission", {"fields": ("commission_percent",),
                        "description": "Platform commission for this event. Leave empty for the organizer's or the "
                                       "platform default rate. A change applies to new sales only."}),
    )
    prepopulated_fields = {"slug": ("name",)}

    @admin.action(description="Approve & publish selected events")
    def approve(self, request, queryset):
        for e in queryset:
            e.status, e.active = Event.STATUS_APPROVED, True
            e.save(update_fields=["status", "active"])
            if e.organizer:
                notify(e.organizer.user, f"Event approved: {e.name}", "Your event is now live.",
                       link=e.get_absolute_url(), email=True)
        self.message_user(request, "Events approved.")

    @admin.action(description="Reject selected events")
    def reject(self, request, queryset):
        queryset.update(status=Event.STATUS_REJECTED)
        self.message_user(request, "Events rejected.")

    @admin.action(description="Cancel selected events (notifies ticket holders)")
    def cancel(self, request, queryset):
        n = sum(cancel_event(e) for e in queryset.exclude(status=Event.STATUS_CANCELLED))
        self.message_user(request, f"Events cancelled, {n} ticket holder(s) notified.", messages.WARNING)


@admin.register(TicketType)
class TicketTypeAdmin(admin.ModelAdmin):
    list_display = ("event", "name", "price", "current_price_display", "limit", "tickets_sold", "total_revenue",
                    "valid_from", "valid_until", "active")
    list_filter = ("event", "active")
    search_fields = ("name", "event__name")
    ordering = ("event__name", "-valid_from")

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            tickets_sold_count=Count("ticket", filter=Q(ticket__payment_status="PAID")),
            total_revenue_amount=Sum("ticket__price_paid", filter=Q(ticket__payment_status="PAID")),
        )

    @admin.display(description="Current price")
    def current_price_display(self, obj):
        return f"Rs. {obj.current_price}" + (" (early bird)" if obj.is_early_bird else "")

    @admin.display(description="Tickets sold", ordering="tickets_sold_count")
    def tickets_sold(self, obj):
        return obj.tickets_sold_count

    @admin.display(description="Revenue", ordering="total_revenue_amount")
    def total_revenue(self, obj):
        return f"Rs. {obj.total_revenue_amount or 0}"


# ---------------------------------------------------------------------------
# Orders, payments, tickets
# ---------------------------------------------------------------------------
class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    readonly_fields = ("ticket_type", "quantity", "unit_price")
    can_delete = False


class TicketInline(admin.TabularInline):
    model = Ticket
    extra = 0
    fields = ("ticket_number", "ticket_type", "status", "payment_status", "used_time")
    readonly_fields = fields
    can_delete = False
    show_change_link = True


class PaymentLogInline(admin.TabularInline):
    model = PaymentLog
    extra = 0
    fields = ("created_at", "gateway", "event", "reference", "status", "amount")
    readonly_fields = fields
    can_delete = False
    show_change_link = True


@admin.register(PaymentLog)
class PaymentLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "order", "gateway", "event", "reference", "status", "amount")
    list_filter = ("gateway", "event", "status")
    search_fields = ("order__purchase_order_id", "reference", "order__phone", "order__email")
    readonly_fields = [f.name for f in PaymentLog._meta.fields]


@admin.register(PaymentOrder)
class PaymentOrderAdmin(admin.ModelAdmin):
    list_display = ("purchase_order_id", "name", "phone", "email", "total_amount", "payment_method", "status",
                    "is_verified", "needs_attention", "created_at")
    list_filter = ("needs_attention", "status", "payment_method", "is_verified", "created_at")
    search_fields = ("purchase_order_id", "name", "phone", "email", "pidx", "transaction_id")
    readonly_fields = ("public_id", "raw_response", "pidx", "transaction_id", "verified_at", "created_at",
                       "stock_held", "hold_expires_at", "last_checked_at")
    inlines = [OrderItemInline, TicketInline, PaymentLogInline]
    actions = ["check_gateway", "retry_issue_tickets", "resend_email", "mark_resolved", "export"]
    date_hierarchy = "created_at"

    @admin.action(description="Check payment status with Khalti/FonePay")
    def check_gateway(self, request, queryset):
        from .reconcile import check_order_payment
        for o in queryset[:50]:
            self.message_user(request, f"{o.purchase_order_id}: {check_order_payment(o, force=True)}")

    @admin.action(description="Retry issuing tickets (payment confirmed)")
    def retry_issue_tickets(self, request, queryset):
        for o in queryset[:50]:
            self.message_user(request, f"{o.purchase_order_id}: {retry_issue(o)}")

    @admin.action(description="Resend tickets email")
    def resend_email(self, request, queryset):
        n = sum(1 for o in queryset.filter(is_verified=True)[:50]
                if send_tickets_email(o, list(o.tickets.filter(payment_status="PAID"))))
        self.message_user(request, f"Sent {n} email(s).")

    @admin.action(description="Mark issue as resolved")
    def mark_resolved(self, request, queryset):
        queryset.update(needs_attention=False)
        self.message_user(request, "Marked as resolved.")

    @admin.action(description="Export selected orders to CSV")
    def export(self, request, queryset):
        return export_csv("orders.csv",
                          ["Order", "Name", "Phone", "Email", "Subtotal", "Discount", "Total", "Method", "Status",
                           "Transaction", "Created"],
                          [[o.purchase_order_id, o.name, o.phone, o.email, o.subtotal, o.discount, o.total_amount,
                            o.payment_method, o.status, o.transaction_id, o.created_at] for o in queryset])


@admin.register(Ticket)
class TicketAdmin(admin.ModelAdmin):
    list_display = ("number", "ticket_type", "purchaser_name", "purchaser_phone", "source", "payment_status", "status",
                    "used_by", "used_time", "created_at", "qr_preview")
    list_filter = ("source", "status", "payment_status", "ticket_type__event")
    search_fields = ("id", "ticket_number", "purchaser_phone", "purchaser_name", "purchaser_email", "khalti_ref")
    readonly_fields = ("id", "ticket_number", "qr_token", "qr_image", "receipt_pdf", "created_at", "order",
                       "source", "offline_batch")
    ordering = ("-created_at",)
    actions = ["export"]

    @admin.display(description="Ticket")
    def number(self, obj):
        return obj.display_number

    @admin.display(description="QR")
    def qr_preview(self, obj):
        if obj.qr_image:
            return format_html('<img src="{}" style="width:60px;height:60px;" />', obj.qr_image.url)
        return "-"

    @admin.action(description="Export selected tickets to CSV")
    def export(self, request, queryset):
        return export_csv("tickets.csv",
                          ["Ticket", "Event", "Type", "Name", "Phone", "Email", "Price", "Payment", "Status"],
                          [[t.display_number, t.ticket_type.event.name, t.ticket_type.name, t.purchaser_name,
                            t.purchaser_phone, t.purchaser_email, t.effective_price, t.payment_status, t.status]
                           for t in queryset.select_related("ticket_type__event")])


@admin.register(RefundRequest)
class RefundRequestAdmin(admin.ModelAdmin):
    list_display = ("order", "event", "user", "amount", "status", "approved_amount", "paid_amount", "paid_reference",
                    "requested_at")
    list_filter = ("status", "payout_method", "event")
    search_fields = ("order__purchase_order_id", "user__email", "account_number", "paid_reference")
    actions = ["approve", "reject"]

    @admin.action(description="Approve refunds (cancel tickets & restock)")
    def approve(self, request, queryset):
        for r in queryset.filter(status="pending"):
            approve_refund(r)
        self.message_user(request, "Refunds approved. Send the money to each customer's account, then mark them paid on the Refunds page in the admin panel.")

    @admin.action(description="Reject refunds")
    def reject(self, request, queryset):
        for r in queryset.filter(status="pending"):
            reject_refund(r)
        self.message_user(request, "Refunds rejected.")


@admin.register(Coupon)
class CouponAdmin(admin.ModelAdmin):
    list_display = ("code", "discount_type", "discount_value", "event", "funded_by", "platform_share_percent",
                    "organizer", "used_count", "usage_limit", "end_date", "active")
    list_filter = ("active", "discount_type", "funded_by")
    search_fields = ("code", "event__name", "organizer__company_name")
    fieldsets = (
        (None, {"fields": ("code", "description", "event", "active")}),
        ("Discount", {"fields": ("discount_type", "discount_value", "max_discount", "min_order_amount")}),
        ("Who pays the discount", {"fields": ("funded_by", "platform_share_percent", "organizer"),
                                   "description": "Platform = MeroTicket pays (organizer payout is not reduced). "
                                                  "Organizer = deducted from the organizer's payout. Shared = split "
                                                  "by the platform's share %."}),
        ("Validity", {"fields": ("start_date", "end_date", "usage_limit", "used_count")}),
    )


# ---------------------------------------------------------------------------
# Engagement & CMS
# ---------------------------------------------------------------------------
@admin.register(Review)
class ReviewAdmin(admin.ModelAdmin):
    list_display = ("event", "user", "rating", "approved", "created_at")
    list_filter = ("approved", "rating")
    list_editable = ("approved",)
    search_fields = ("comment", "event__name", "user__email")


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ("title", "user", "is_read", "created_at")
    list_filter = ("is_read",)
    search_fields = ("title", "user__email")


@admin.register(Display)
class DisplayAdmin(admin.ModelAdmin):
    # Home page hero: only the background images are shown, rotating every 5 s in "order".
    list_display = ("id", "text", "order", "active", "background_preview")
    list_editable = ("order", "active")
    fields = ("background_image", "background_preview", "text", "order", "active")
    readonly_fields = ("background_preview",)

    # The banner on the site has this fixed shape (app.css: .hero-banner).
    BG_SIZE = (1920, 600)
    BG_HELP = mark_safe(
        "<b>Required size: 1920 × 600 px</b> (landscape, 3.2 : 1), JPG or PNG, ideally under 1 MB. "
        "Design the poster at exactly this size, other sizes get cropped to fit. "
        "Keep text, faces and logos in the <b>middle half</b> of the image: phones show only the centre, "
        "and the top ~90 px sits behind the menu."
    )

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        field = form.base_fields.get("background_image")
        if field:
            field.label = "Background image (1920 × 600 px)"
            field.help_text = self.BG_HELP
        return form

    @admin.display(description="Background")
    def background_preview(self, obj):
        if not obj.background_image:
            return "-"
        try:
            w, h = obj.background_image.width, obj.background_image.height
        except Exception:  # file missing on disk
            w = h = None
        ok = (w, h) == self.BG_SIZE
        note = (f"{w} × {h} px" if w else "size unknown") + ("" if ok else " (needs 1920 × 600 px)")
        return format_html(
            '<img src="{}" style="height:60px;border-radius:6px;display:block" />'
            '<small style="color:{}">{}</small>',
            obj.background_image.url, "#198754" if ok else "#dc3545", note,
        )


@admin.register(Page)
class PageAdmin(admin.ModelAdmin):
    list_display = ("title", "slug", "show_in_footer", "updated_at")
    prepopulated_fields = {"slug": ("title",)}


@admin.register(Testimonial)
class TestimonialAdmin(admin.ModelAdmin):
    list_display = ("name", "role", "rating", "order", "active")
    list_editable = ("order", "active")


@admin.register(NewsletterSubscriber)
class NewsletterSubscriberAdmin(admin.ModelAdmin):
    list_display = ("email", "created_at")
    actions = ["export"]

    @admin.action(description="Export emails to CSV")
    def export(self, request, queryset):
        return export_csv("subscribers.csv", ["Email", "Subscribed"], [[s.email, s.created_at] for s in queryset])


@admin.register(SiteSettings)
class SiteSettingsAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return not SiteSettings.objects.exists()


admin.site.register(Wishlist)


# ---------------------------------------------------------------------------
# Scanning statistics
# ---------------------------------------------------------------------------
@admin.register(ScanLog)
class ScanLogAdmin(admin.ModelAdmin):
    list_display = ("ticket", "staff", "scanned_at", "result")
    list_filter = ("result", "scanned_at")
    search_fields = ("ticket__ticket_number", "staff__username")
    ordering = ("-scanned_at",)


class StaffUser(User):
    class Meta:
        proxy = True
        verbose_name = "Staff scan stats"
        verbose_name_plural = "Staff scan stats"


@admin.register(StaffUser)
class StaffScanStatsAdmin(admin.ModelAdmin):
    list_display = ("username", "tickets_scanned", "total_revenue")
    search_fields = ("username",)

    def get_queryset(self, request):
        return super().get_queryset(request).filter(scanlog__isnull=False).distinct()

    @admin.display(description="Valid scans")
    def tickets_scanned(self, obj):
        return ScanLog.objects.filter(staff=obj, result="valid").values("ticket").distinct().count()

    @admin.display(description="Value of admitted tickets")
    def total_revenue(self, obj):
        ids = ScanLog.objects.filter(staff=obj, result="valid").values("ticket").distinct()
        total = Ticket.objects.filter(id__in=ids).aggregate(t=Sum("price_paid"))["t"] or 0
        return f"Rs. {total}"



# ---------------------------------------------------------------------------
# Price phases (Early Bird / Phase 1 / Phase 2 / Door Sale ...)
# ---------------------------------------------------------------------------
from .models import PhasePrice, PricePhase  # noqa: E402


class PhasePriceInline(admin.TabularInline):
    model = PhasePrice
    extra = 0
    autocomplete_fields = ()

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "ticket_type":
            phase_id = request.resolver_match.kwargs.get("object_id")
            if phase_id:
                kwargs["queryset"] = TicketType.objects.filter(event__price_phases__pk=phase_id)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(PricePhase)
class PricePhaseAdmin(admin.ModelAdmin):
    list_display = ("event", "name", "position", "starts_at")
    list_filter = ("event",)
    search_fields = ("name", "event__name")
    inlines = [PhasePriceInline]


@admin.register(OfflineBatch)
class OfflineBatchAdmin(admin.ModelAdmin):
    """Read-only record of offline QR batches. Generate / print / void them from /panel/offline-qr/
    (that page also takes the seats and issues ticket numbers)."""
    list_display = ("id", "event", "ticket_type", "quantity", "unit_value", "note", "created_by", "created_at", "voided_at")
    list_filter = ("event",)
    search_fields = ("note", "event__name")
    readonly_fields = list_display

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_module_permission(self, request):
        return request.user.is_superuser


@admin.register(GateStaff)
class GateStaffAdmin(admin.ModelAdmin):
    """Scanner-only logins created by organizers (managed by the organizer at /organizer/gate-staff/)."""
    list_display = ("user", "organizer", "active", "created_at")
    list_filter = ("active", "organizer")
    search_fields = ("user__username", "user__first_name", "user__last_name", "organizer__company_name")
    filter_horizontal = ("events", "ticket_types")
    raw_id_fields = ("user",)

