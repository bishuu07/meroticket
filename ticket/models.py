import secrets
import uuid
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import User
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import Avg
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.text import slugify


def pct(value):
    """Decimal('8.00') -> '8', Decimal('6.50') -> '6.5' (for messages about commission rates)."""
    d = Decimal(value or 0).normalize()
    return f"{d:f}"


# ---------------------------------------------------------------------------
# Users, roles & organizers
# ---------------------------------------------------------------------------
class Profile(models.Model):
    ROLE_CUSTOMER = "customer"
    ROLE_ORGANIZER = "organizer"
    ROLE_ADMIN = "admin"
    ROLE_CHOICES = [
        (ROLE_CUSTOMER, "Customer"),
        (ROLE_ORGANIZER, "Organizer"),
        (ROLE_ADMIN, "Admin"),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    phone = models.CharField(max_length=20, blank=True)
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default=ROLE_CUSTOMER)
    avatar = models.ImageField(upload_to="avatars/", blank=True, null=True)
    email_notifications = models.BooleanField(default=True)
    # True once the user proved they own user.email (confirmation link or Google sign-in).
    # Guest bookings made with that email are only attached to the account after this.
    email_verified = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user.get_full_name() or self.user.username} ({self.get_role_display()})"


class Organizer(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="organizer")
    company_name = models.CharField(max_length=200)
    pan_number = models.CharField("PAN number", max_length=30, blank=True)
    address = models.CharField(max_length=255, blank=True)
    contact_no = models.CharField(max_length=20, blank=True)
    logo = models.ImageField(upload_to="organizers/", blank=True, null=True)
    approved = models.BooleanField(default=False)
    commission_percent = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True,
        help_text="Leave empty to use the platform default commission.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.company_name

    @property
    def effective_commission(self):
        if self.commission_percent is not None:
            return Decimal(self.commission_percent)
        return Decimal(str(settings.DEFAULT_COMMISSION_PERCENT))


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------
class Category(models.Model):
    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=120, unique=True, blank=True)
    description = models.TextField(blank=True)
    icon = models.CharField(max_length=10, blank=True, help_text="Emoji shown on the category chip, e.g. 🎸")
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "name"]
        verbose_name_plural = "Categories"

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class EventQuerySet(models.QuerySet):
    def published(self):
        return self.filter(active=True, status=Event.STATUS_APPROVED)

    def upcoming(self):
        return self.filter(date__gte=timezone.now())

    def not_ended(self):
        """Still running or yet to come (uses end_date when set, else the start date)."""
        now = timezone.now()
        return self.filter(models.Q(end_date__gte=now) | models.Q(end_date__isnull=True, date__gte=now))


class Event(models.Model):
    STATUS_DRAFT = "draft"
    STATUS_PENDING = "pending"
    STATUS_APPROVED = "approved"
    STATUS_REJECTED = "rejected"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "Draft"),
        (STATUS_PENDING, "Pending approval"),
        (STATUS_APPROVED, "Approved"),
        (STATUS_REJECTED, "Rejected"),
        (STATUS_CANCELLED, "Cancelled"),
    ]

    name = models.CharField(max_length=200)
    slug = models.SlugField(max_length=220, blank=True)
    image = models.ImageField(upload_to="event_images/", help_text="Banner image")
    description = models.TextField(blank=True, null=True)
    active = models.BooleanField(default=True, help_text="Show on the website")
    date = models.DateTimeField("Start date & time")
    end_date = models.DateTimeField("End date & time", null=True, blank=True)
    location = models.CharField("Venue", max_length=255, blank=True, null=True)
    city = models.CharField(max_length=100, blank=True)
    map_url = models.URLField(blank=True)

    organizer = models.ForeignKey(Organizer, on_delete=models.SET_NULL, null=True, blank=True, related_name="events")
    # Platform commission for THIS event, set by the super admin. Empty = the organizer's rate,
    # else the platform default. Each ticket stores the rate it was sold at, so changing this
    # only affects new sales.
    commission_percent = models.DecimalField(
        "Commission (%)", max_digits=5, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text="Set by the super admin. Leave empty to use the organizer's or platform default rate.")
    category = models.ForeignKey(Category, on_delete=models.SET_NULL, null=True, blank=True, related_name="events")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_APPROVED)
    rejection_reason = models.CharField(max_length=255, blank=True)
    featured = models.BooleanField(default=False)
    terms = models.TextField("Event specific terms", blank=True)
    # Refund rule set by the organizer, shown before buying. Each order keeps the rule it was bought
    # under (PaymentOrder.refund_terms). Cancelled events are always refundable.
    REFUND_NONE, REFUND_UNTIL_DAYS, REFUND_UNTIL_START = "none", "until_days", "until_start"
    REFUND_CHOICES = [(REFUND_NONE, "No refunds"),
                      (REFUND_UNTIL_DAYS, "Refundable until a number of days before the event"),
                      (REFUND_UNTIL_START, "Refundable until the event starts")]
    refund_policy = models.CharField("Refund policy", max_length=20, choices=REFUND_CHOICES, default=REFUND_NONE)
    refund_days = models.PositiveSmallIntegerField("Refund until (days before)", default=7,
                                                   validators=[MinValueValidator(1), MaxValueValidator(365)])
    allow_transfers = models.BooleanField("Allow ticket transfers", default=False,
                                          help_text="Ticket holders may send a ticket to another MeroTicket account")
    # Postponement: original start date, and an optional refund window offered because of the change
    rescheduled_from = models.DateTimeField(null=True, blank=True, editable=False)
    refund_override_until = models.DateTimeField(null=True, blank=True, editable=False)
    reminder_sent = models.BooleanField(default=False, editable=False)
    # Settlement: after the event, the super admin "completes" it - the final numbers are frozen in
    # `settlement` (see services.event_settlement) and the payout is recorded.
    completed_at = models.DateTimeField(null=True, blank=True, editable=False)
    completed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, editable=False,
                                     related_name="+")
    settlement = models.JSONField(null=True, blank=True, editable=False)
    payout_reference = models.CharField(max_length=120, blank=True, help_text="e.g. bank transfer reference")
    settlement_note = models.TextField(blank=True)
    files_cleaned_at = models.DateTimeField(null=True, blank=True, editable=False,
                                            help_text="Stored QR images, receipts and ticket designs were deleted")
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    updated_at = models.DateTimeField(auto_now=True, null=True)

    objects = EventQuerySet.as_manager()

    class Meta:
        ordering = ["date"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)[:200] or "event"
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        return reverse("event_detail", args=[self.pk, self.slug or "event"])

    @property
    def is_published(self):
        return self.active and self.status == self.STATUS_APPROVED

    @property
    def is_past(self):
        end = self.end_date or self.date
        return end < timezone.now()

    @staticmethod
    def refund_deadline_for(start, policy, days):
        if policy == Event.REFUND_UNTIL_START:
            return start
        if policy == Event.REFUND_UNTIL_DAYS:
            return start - timedelta(days=days or 0)
        return None

    @staticmethod
    def refund_text_for(policy, days):
        if policy == Event.REFUND_UNTIL_START:
            return "Refundable until the event starts."
        if policy == Event.REFUND_UNTIL_DAYS:
            return f"Refundable until {days} day{'s' if days != 1 else ''} before the event."
        return "No refunds (except if the event is cancelled)."

    @property
    def refund_deadline(self):
        return self.refund_deadline_for(self.date, self.refund_policy, self.refund_days)

    @property
    def refund_text(self):
        return self.refund_text_for(self.refund_policy, self.refund_days)

    @property
    def is_completed(self):
        return self.completed_at is not None

    @property
    def can_complete(self):
        """Settle only after the event is over (or cancelled), once."""
        return not self.is_completed and (self.is_past or self.status == self.STATUS_CANCELLED)

    @property
    def is_bookable(self):
        return self.is_published and not self.is_past

    @property
    def effective_commission(self):
        """Commission % for new sales: this event's rate, else the organizer's, else the platform default."""
        if self.commission_percent is not None:
            return Decimal(self.commission_percent)
        if self.organizer_id:
            return self.organizer.effective_commission
        return Decimal(str(settings.DEFAULT_COMMISSION_PERCENT))

    @property
    def commission_source(self):
        if self.commission_percent is not None:
            return "event"
        if self.organizer_id and self.organizer.commission_percent is not None:
            return "organizer"
        return "default"

    def available_ticket_types(self):
        return [t for t in self.ticket_types.all() if t.active]

    @property
    def total_available(self):
        return sum(t.limit for t in self.available_ticket_types())

    # --- Price phases (Early Bird, Phase 1, Phase 2, Door Sale ...) -------------
    @cached_property
    def phase_list(self):
        return list(self.price_phases.all())

    @property
    def date_phase(self):
        """Phase chosen by dates alone: the last one whose start date has passed, else the first."""
        phases = self.phase_list
        if not phases:
            return None
        now = timezone.now()
        current = phases[0]
        for phase in phases:
            if phase.starts_at and phase.starts_at <= now:
                current = phase
        return current

    @cached_property
    def current_phase(self):
        """The earliest phase still selling for any ticket type. Each ticket type moves on by itself
        (when its phase seats sell out or the next phase's date arrives), so this is what the page
        headline shows; each ticket row shows its own phase."""
        phases = self.phase_list
        if not phases:
            return None
        order = {p.pk: n for n, p in enumerate(phases)}
        active = [order[tt.active_phase_price.phase_id] for tt in self.ticket_types.all()
                  if tt.active and tt.active_phase_price is not None
                  and tt.active_phase_price.phase_id in order]
        return phases[min(active)] if active else self.date_phase

    @property
    def next_phase(self):
        current = self.current_phase
        if current is None:
            return None
        phases = self.phase_list
        idx = next((n for n, p in enumerate(phases) if p.pk == current.pk), None)
        return phases[idx + 1] if idx is not None and idx + 1 < len(phases) else None

    @property
    def min_price(self):
        prices = [t.current_price for t in self.available_ticket_types()]
        return min(prices) if prices else None

    @property
    def average_rating(self):
        value = self.reviews.filter(approved=True).aggregate(v=Avg("rating"))["v"]
        return round(value, 1) if value else None


class EventImage(models.Model):
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="images")
    image = models.ImageField(upload_to="event_gallery/")
    caption = models.CharField(max_length=200, blank=True)

    def __str__(self):
        return f"Image for {self.event}"


class TicketDesign(models.Model):
    """Artwork for printed (offline) tickets, made by a designer at the standard ticket size with the
    QR box left empty. When printing a batch the system places each ticket's QR code in that box.
    The size and the QR box are fixed: see services.DESIGN_SIZE_MM / DESIGN_QR_BOX_MM."""

    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="ticket_designs")
    name = models.CharField(max_length=100, help_text="e.g. 'General - Ncell sponsor' or 'VIP'")
    image = models.ImageField(upload_to="ticket_designs/")
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="ticket_designs")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} ({self.event})"


class TicketType(models.Model):
    name = models.CharField(max_length=50)
    description = models.CharField(max_length=255, blank=True)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    # Dynamic pricing: an early-bird price applies until `early_bird_until`
    early_bird_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    early_bird_until = models.DateTimeField(null=True, blank=True)

    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="ticket_types")
    # NOTE: `limit` is the number of tickets still available. It is decremented
    # on every sale; `sold` is incremented. Total allocation = limit + sold.
    limit = models.PositiveIntegerField("Tickets remaining", default=1000)
    sold = models.PositiveIntegerField(default=0)
    # Offline QR tickets generated by the super admin (printed tickets). They use up seats:
    # total allocation = limit + sold + offline_issued.
    offline_issued = models.PositiveIntegerField(default=0, editable=False)
    max_per_order = models.PositiveIntegerField(default=10)
    active = models.BooleanField(default=True, help_text="Show on frontend")
    # Colour of the big ticket-type badge on the gate scanner ("" = picked from the name)
    BADGE_COLORS = [("", "Automatic"), ("gold", "Gold"), ("blue", "Blue"), ("green", "Green"),
                    ("purple", "Purple"), ("red", "Red"), ("orange", "Orange"), ("pink", "Pink"),
                    ("teal", "Teal"), ("gray", "Gray")]
    badge_color = models.CharField("Scanner colour", max_length=10, choices=BADGE_COLORS, blank=True, default="",
                                   help_text="Colour of the ticket-type badge gate staff see when they scan.")

    # Entry validity window (checked by the QR scanner)
    valid_from = models.DateTimeField()
    valid_until = models.DateTimeField()
    # "Only a few seats left" email to the organizer was sent (reset when seats are added)
    low_alert_sent = models.BooleanField(default=False, editable=False)

    class Meta:
        ordering = ["price"]

    def __str__(self):
        return f"{self.event.name} – {self.name}"

    @property
    def remaining(self):
        return self.limit

    _PREMIUM_WORDS = ("vvip", "vip", "premium", "platinum", "gold", "backstage", "fan pit", "fanpit")
    _GENERAL_WORDS = ("general", "regular", "standard", "normal")
    _AUTO_COLORS = ("green", "purple", "orange", "pink", "teal")

    @property
    def scanner_color(self):
        """Badge colour on the gate scanner: the organizer's choice, else guessed from the name
        (VIP-like = gold, general = blue, anything else a stable colour from the name)."""
        if self.badge_color:
            return self.badge_color
        n = (self.name or "").lower()
        if any(w in n for w in self._PREMIUM_WORDS):
            return "gold"
        if any(w in n for w in self._GENERAL_WORDS):
            return "blue"
        return self._AUTO_COLORS[sum(map(ord, n)) % len(self._AUTO_COLORS)]

    @property
    def total_quantity(self):
        return self.limit + self.sold + self.offline_issued

    @property
    def is_early_bird(self):
        return bool(
            self.early_bird_price is not None
            and self.early_bird_until
            and timezone.now() <= self.early_bird_until
        )

    @cached_property
    def phase_rows(self):
        """This ticket type's row in every price phase, in phase order."""
        if not self.pk:
            return []
        return list(PhasePrice.objects.filter(ticket_type=self).select_related("phase")
                    .order_by("phase__position", "phase__starts_at", "phase__id"))

    @cached_property
    def active_phase_price(self):
        """The PhasePrice this ticket type is selling at right now, or None.

        Start from the phase whose date has arrived (before the first date: the first phase), then
        skip phases whose own seats are used up - so when Early Bird sells out, Phase 1 starts at
        once, without waiting for its date. None when there are no phases, or when every
        remaining phase is sold out (see `phases_sold_out`)."""
        rows = self.phase_rows
        if not rows:
            return None
        now = timezone.now()
        start = 0
        for n, pp in enumerate(rows):
            if pp.phase.starts_at and pp.phase.starts_at <= now:
                start = n
        for pp in rows[start:]:
            if not pp.is_sold_out:
                return pp
        return None

    @property
    def phases_sold_out(self):
        return bool(self.phase_rows) and self.active_phase_price is None

    @cached_property
    def phase_price(self):
        """Price for the active price phase, or None when the event has no phases."""
        pp = self.active_phase_price
        if pp is not None:
            return pp.price
        if self.phase_rows:
            return self.phase_rows[-1].price  # everything sold out: show the last price
        return None

    @property
    def phase_seats_left(self):
        """Seats left in the active phase (None = that phase has no seat count of its own)."""
        pp = self.active_phase_price
        return pp.seats_left if pp is not None else None

    @property
    def available_now(self):
        """How many can be bought right now: overall seats, capped by the active phase's seats."""
        if self.phases_sold_out:
            return 0
        left = self.phase_seats_left
        return self.limit if left is None else min(self.limit, left)

    def clear_phase_cache(self):
        for attr in ("phase_rows", "active_phase_price", "phase_price"):
            self.__dict__.pop(attr, None)

    @property
    def current_price(self):
        if self.phase_price is not None:
            return self.phase_price
        return self.early_bird_price if self.is_early_bird else self.price

    @property
    def compare_price(self):
        """Higher 'full' price to show crossed out next to a cheaper current price, else None."""
        current = self.current_price
        return self.price if self.price > current else None

    @property
    def max_purchasable(self):
        return min(self.available_now, self.max_per_order)

    @property
    def is_on_sale(self):
        return self.active and self.available_now > 0 and self.event.is_bookable


class PricePhase(models.Model):
    """A sales phase of an event, e.g. Early Bird -> Phase 1 -> Phase 2 -> Door Sale.

    Phases run in `position` order. For each ticket type, a phase ends when the next phase's start
    date arrives OR when this phase's own seats for that ticket type sell out - whichever comes
    first. A phase with no start date starts only when the one before it sells out."""
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="price_phases")
    name = models.CharField(max_length=50)
    position = models.PositiveIntegerField(default=0)
    starts_at = models.DateTimeField("Starts on", null=True, blank=True,
                                     help_text="Empty: starts when the previous phase sells out.")

    class Meta:
        ordering = ["position", "starts_at", "id"]

    def __str__(self):
        return f"{self.event.name} – {self.name}"


class PhasePrice(models.Model):
    phase = models.ForeignKey(PricePhase, on_delete=models.CASCADE, related_name="prices")
    ticket_type = models.ForeignKey(TicketType, on_delete=models.CASCADE, related_name="phase_prices")
    price = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])
    # Seats sold at this phase's price; empty = no cap of its own (limited only by the ticket's seats)
    quantity = models.PositiveIntegerField("Seats in this phase", null=True, blank=True)
    # Seats taken in this phase: paid + held in unpaid checkouts. Seats of an unpaid checkout come
    # back to the phase only while the phase is still selling - a phase never re-opens by itself.
    taken = models.PositiveIntegerField(default=0)
    low_alert_sent = models.BooleanField(default=False)
    soldout_alert_sent = models.BooleanField(default=False)

    class Meta:
        unique_together = ("phase", "ticket_type")

    @property
    def seats_left(self):
        return None if self.quantity is None else max(self.quantity - self.taken, 0)

    @property
    def is_sold_out(self):
        return self.quantity is not None and self.taken >= self.quantity

    def __str__(self):
        return f"{self.phase.name} – {self.ticket_type.name}: {self.price}"


# ---------------------------------------------------------------------------
# Wishlist & cart
# ---------------------------------------------------------------------------
class Wishlist(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="wishlist")
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="wishlisted_by")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("user", "event")
        ordering = ["-created_at"]


class Cart(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="cart")
    coupon = models.ForeignKey("Coupon", on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Cart of {self.user}"


class CartItem(models.Model):
    cart = models.ForeignKey(Cart, on_delete=models.CASCADE, related_name="items")
    ticket_type = models.ForeignKey(TicketType, on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField(default=1)
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("cart", "ticket_type")

    @property
    def unit_price(self):
        return self.ticket_type.current_price

    @property
    def subtotal(self):
        return self.unit_price * self.quantity


# ---------------------------------------------------------------------------
# Coupons
# ---------------------------------------------------------------------------
class Coupon(models.Model):
    TYPE_PERCENT = "percent"
    TYPE_FIXED = "fixed"
    TYPE_CHOICES = [(TYPE_PERCENT, "Percentage"), (TYPE_FIXED, "Fixed amount")]

    code = models.CharField(max_length=40, unique=True)
    description = models.CharField(max_length=200, blank=True)
    discount_type = models.CharField(max_length=10, choices=TYPE_CHOICES, default=TYPE_PERCENT)
    discount_value = models.DecimalField(max_digits=10, decimal_places=2)
    max_discount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True,
                                       help_text="Cap for percentage discounts")
    min_order_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    event = models.ForeignKey(Event, on_delete=models.CASCADE, null=True, blank=True,
                              help_text="Restrict to one event (optional)")
    start_date = models.DateTimeField(default=timezone.now)
    end_date = models.DateTimeField(null=True, blank=True)
    usage_limit = models.PositiveIntegerField(null=True, blank=True)
    used_count = models.PositiveIntegerField(default=0)
    active = models.BooleanField(default=True)

    # Who pays for the discount (affects platform income and organizer payout, not what the customer pays)
    FUNDED_PLATFORM, FUNDED_ORGANIZER, FUNDED_SHARED = "platform", "organizer", "shared"
    FUNDED_CHOICES = [(FUNDED_PLATFORM, "Platform (MeroTicket) pays the discount"),
                      (FUNDED_ORGANIZER, "Organizer pays the discount"),
                      (FUNDED_SHARED, "Shared between platform and organizer")]
    funded_by = models.CharField("Discount paid by", max_length=10, choices=FUNDED_CHOICES, default=FUNDED_PLATFORM)
    platform_share_percent = models.DecimalField(
        "Platform's share (%)", max_digits=5, decimal_places=2, default=50,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text="Only for shared coupons: the part of the discount the platform pays. The organizer pays the rest.")
    organizer = models.ForeignKey(Organizer, on_delete=models.CASCADE, null=True, blank=True, related_name="coupons",
                                  help_text="Set when an organizer created this coupon (always organizer-funded).")

    def __str__(self):
        return self.code

    def platform_part(self, discount):
        """How much of `discount` the platform pays."""
        discount = Decimal(discount)
        if self.funded_by == self.FUNDED_ORGANIZER:
            return Decimal("0")
        if self.funded_by == self.FUNDED_SHARED:
            return (discount * Decimal(self.platform_share_percent) / 100).quantize(Decimal("0.01"))
        return discount

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def validate(self, amount, event_ids=()):
        """Return (ok, message)."""
        now = timezone.now()
        if not self.active:
            return False, "This coupon is not active."
        if self.start_date and now < self.start_date:
            return False, "This coupon is not valid yet."
        if self.end_date and now > self.end_date:
            return False, "This coupon has expired."
        if self.usage_limit is not None and self.used_count >= self.usage_limit:
            return False, "This coupon has reached its usage limit."
        if amount < self.min_order_amount:
            return False, f"Minimum order amount for this coupon is Rs. {self.min_order_amount:.0f}."
        if self.event_id and self.event_id not in set(event_ids):
            return False, f"This coupon only applies to {self.event.name}."
        return True, "Coupon applied."

    def discount_for(self, amount):
        if self.discount_type == self.TYPE_PERCENT:
            discount = (amount * self.discount_value / Decimal("100")).quantize(Decimal("1"))
            if self.max_discount is not None:
                discount = min(discount, self.max_discount)
        else:
            discount = self.discount_value
        return max(Decimal("0"), min(discount, amount))


# ---------------------------------------------------------------------------
# Orders & payments
# ---------------------------------------------------------------------------
class PaymentOrder(models.Model):
    """An order (booking). Historically single ticket-type; now has items."""

    STATUS_PENDING = "pending"
    STATUS_PAID = "paid"
    STATUS_FAILED = "failed"
    STATUS_REFUNDED = "refunded"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_PAID, "Paid"),
        (STATUS_FAILED, "Failed"),
        (STATUS_REFUNDED, "Refunded"),
        (STATUS_CANCELLED, "Cancelled"),
    ]

    purchase_order_id = models.CharField(max_length=50, unique=True)
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="orders")
    # Legacy single-item fields (kept for old orders)
    ticket_type = models.ForeignKey(TicketType, on_delete=models.CASCADE, null=True, blank=True)
    quantity = models.PositiveIntegerField(default=1)

    name = models.CharField(max_length=100)
    phone = models.CharField(max_length=20)
    email = models.EmailField()

    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    discount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    coupon = models.ForeignKey(Coupon, on_delete=models.SET_NULL, null=True, blank=True)
    # {event_id: {"policy": ..., "days": ...}} - the refund rule shown when this order was placed
    refund_terms = models.JSONField(default=dict, blank=True, editable=False)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    from_cart = models.BooleanField(default=False)

    raw_response = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    pidx = models.CharField(max_length=100, blank=True, null=True, db_index=True)
    is_verified = models.BooleanField(default=False)
    verified_at = models.DateTimeField(null=True, blank=True)
    payment_method = models.CharField(
        max_length=20, blank=True,
        choices=[("fonepay", "Fonepay"), ("khalti", "Khalti"), ("cash", "Cash")],
    )
    fonepay_request = models.OneToOneField("FonepayQRRequest", on_delete=models.SET_NULL, null=True, blank=True)
    transaction_id = models.CharField(max_length=100, blank=True, null=True)
    response_code = models.CharField(max_length=10, blank=True, null=True)
    note = models.CharField(max_length=255, blank=True)

    # Seats are held while the customer pays, so they cannot sell out mid-payment
    stock_held = models.BooleanField(default=False)
    hold_expires_at = models.DateTimeField(null=True, blank=True)
    # Money received but something needs a human (refund, duplicate payment, …)
    needs_attention = models.BooleanField(default=False, db_index=True)
    attention_reason = models.TextField(blank=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Order"
        verbose_name_plural = "Orders"

    def __str__(self):
        return f"Order {self.purchase_order_id}"

    def get_absolute_url(self):
        return reverse("order_detail", args=[self.public_id])

    def get_lines(self):
        """[(ticket_type, quantity, unit_price)] for both new and legacy orders."""
        items = list(self.items.select_related("ticket_type__event"))
        if items:
            return [(i.ticket_type, i.quantity, i.unit_price) for i in items]
        if self.ticket_type_id:
            return [(self.ticket_type, self.quantity, self.ticket_type.price)]
        return []

    @property
    def ticket_count(self):
        return sum(q for _, q, _ in self.get_lines())

    @property
    def events(self):
        seen, events = set(), []
        for tt, _, _ in self.get_lines():
            if tt.event_id not in seen:
                seen.add(tt.event_id)
                events.append(tt.event)
        return events

    @property
    def amount_due(self):
        if self.total_amount:
            return self.total_amount
        return sum((p * q for _, q, p in self.get_lines()), Decimal("0"))

    @property
    def has_gateway_attempt(self):
        return bool(self.pidx) or self.fonepayqrrequest_set.exists()

    @property
    def can_request_refund(self):
        return self.refund_status["allowed"]

    def refund_rule(self, event):
        """(policy, days) this order was bought under - falls back to the event's current rule."""
        t = (self.refund_terms or {}).get(str(event.pk))
        return (t["policy"], t.get("days")) if t else (event.refund_policy, event.refund_days)

    @cached_property
    def refund_options(self):
        """One entry per event in this order: can a refund be requested for that event's tickets?
        [{"event", "allowed", "message", "amount", "tickets", "request"}]"""
        now = timezone.now()
        all_tickets = list(self.tickets.select_related("ticket_type__event"))
        requests = list(self.refund_requests.all())
        whole_order = next((r for r in requests if r.event_id is None and r.status in RefundRequest.OPEN_STATUSES), None)
        out = []
        for e in self.events:
            tickets = [t for t in all_tickets if t.ticket_type.event_id == e.pk and t.payment_status == "PAID"]
            amount = sum(((t.price_paid or Decimal("0")) - (t.discount_amount or Decimal("0")) for t in tickets),
                         Decimal("0"))
            req = whole_order or next((r for r in requests if r.event_id == e.pk), None)
            opt = {"event": e, "allowed": False, "message": "", "amount": amount, "tickets": len(tickets),
                   "request": req}
            out.append(opt)
            if self.status not in (self.STATUS_PAID, self.STATUS_REFUNDED) or not tickets:
                if req is None:
                    opt["message"] = "No paid tickets left for this event."
                continue
            if req and req.status in RefundRequest.OPEN_STATUSES:
                opt["message"] = f"Refund request: {req.get_status_display()}."
                continue
            if any(t.transferred_at for t in tickets):
                opt["message"] = "A ticket for this event was transferred, so it can no longer be refunded."
                continue
            if any(t.status == "USED" for t in tickets):
                opt["message"] = "A ticket for this event was already used at the gate."
                continue
            if e.is_completed:
                opt["message"] = "This event is already settled."
                continue
            if e.status == e.STATUS_CANCELLED:
                opt.update(allowed=True, message="This event was cancelled - you can request a full refund.")
                continue
            if e.refund_override_until and now < e.refund_override_until:
                opt.update(allowed=True, message=f"This event was rescheduled - you can request a refund until "
                                                 f"{timezone.localtime(e.refund_override_until):%d %b %Y, %I:%M %p}.")
                continue
            policy, days = self.refund_rule(e)
            deadline = e.refund_deadline_for(e.date, policy, days)
            if deadline is None:
                opt["message"] = "These tickets are non-refundable."
            elif now >= deadline:
                opt["message"] = f"The refund period ended on {timezone.localtime(deadline):%d %b %Y, %I:%M %p}."
            else:
                opt.update(allowed=True, message=f"Refundable until {timezone.localtime(deadline):%d %b %Y, %I:%M %p}.")
        return out

    def refund_option_for(self, event_id):
        return next((o for o in self.refund_options if o["event"].pk == int(event_id)), None)

    @property
    def refund_status(self):
        """Order-level summary: allowed if any event's tickets can be refunded."""
        opts = self.refund_options
        ok = next((o for o in opts if o["allowed"]), None)
        if ok:
            return {"allowed": True, "message": ok["message"]}
        return {"allowed": False, "message": " ".join(o["message"] for o in opts if o["message"])}


class PaymentLog(models.Model):
    """Audit trail of every gateway interaction for an order."""

    order = models.ForeignKey(PaymentOrder, on_delete=models.CASCADE, related_name="payment_logs")
    gateway = models.CharField(max_length=20)
    event = models.CharField(max_length=40)          # initiate / lookup / callback / issue / …
    reference = models.CharField(max_length=100, blank=True)   # pidx / prn / transaction id
    status = models.CharField(max_length=40, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    payload = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.gateway} {self.event} {self.status}"


class OrderItem(models.Model):
    order = models.ForeignKey(PaymentOrder, on_delete=models.CASCADE, related_name="items")
    ticket_type = models.ForeignKey(TicketType, on_delete=models.PROTECT)
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    phase_price = models.ForeignKey("PhasePrice", on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="order_items")

    @property
    def amount(self):
        return self.unit_price * self.quantity


class FonepayQRRequest(models.Model):
    """Dynamic QR requests to FonePay: PRN -> PaymentOrder."""

    prn = models.CharField(max_length=50, unique=True)
    payment_order = models.ForeignKey("PaymentOrder", on_delete=models.CASCADE, null=True, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    remarks1 = models.CharField(max_length=160, blank=True)
    remarks2 = models.CharField(max_length=50, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    merchant_code = models.CharField(max_length=50, blank=True, null=True)
    websocket_url = models.TextField(blank=True, null=True)
    qr_message = models.TextField(blank=True, null=True)
    response_code = models.CharField(max_length=10, blank=True, null=True)
    response_message = models.CharField(max_length=255, blank=True, null=True)
    raw_response = models.JSONField(null=True, blank=True)
    status = models.CharField(
        max_length=20, default="pending",
        choices=[("pending", "Pending"), ("success", "Success"), ("failed", "Failed"), ("expired", "Expired")],
    )
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"FonepayPRN {self.prn} - {self.amount}"


# ---------------------------------------------------------------------------
# Tickets
# ---------------------------------------------------------------------------
class TicketCounter(models.Model):
    """Per-year counter used to produce ticket numbers like EVT-2026-000001."""

    year = models.PositiveIntegerField(unique=True)
    value = models.PositiveIntegerField(default=0)

    @classmethod
    def next_number(cls):
        year = timezone.localdate().year
        with transaction.atomic():
            counter, _ = cls.objects.select_for_update().get_or_create(year=year)
            counter.value += 1
            counter.save(update_fields=["value"])
        return f"EVT-{year}-{counter.value:06d}"

    @classmethod
    def reserve(cls, n):
        """Reserve n consecutive ticket numbers at once; returns the list."""
        year = timezone.localdate().year
        with transaction.atomic():
            counter, _ = cls.objects.select_for_update().get_or_create(year=year)
            start = counter.value + 1
            counter.value += n
            counter.save(update_fields=["value"])
        return [f"EVT-{year}-{i:06d}" for i in range(start, start + n)]


class OfflineBatch(models.Model):
    """A batch of QR tickets generated without online payment (for printed / physical tickets).
    Only super admins can create these. Their value is reported separately from online revenue."""

    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="offline_batches")
    ticket_type = models.ForeignKey(TicketType, on_delete=models.PROTECT, related_name="offline_batches")
    quantity = models.PositiveIntegerField()
    unit_value = models.DecimalField("Value per ticket (Rs)", max_digits=10, decimal_places=2)
    note = models.CharField(max_length=200, blank=True, help_text="e.g. 'Printed for Pokhara outlet'")
    design = models.ForeignKey("TicketDesign", on_delete=models.SET_NULL, null=True, blank=True, related_name="batches",
                               help_text="Artwork the QR codes are printed on (empty = plain QR sheet)")
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="offline_batches")
    created_at = models.DateTimeField(auto_now_add=True)
    voided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name_plural = "offline QR batches"

    def __str__(self):
        return f"Offline batch #{self.pk} – {self.ticket_type} ×{self.quantity}"

    @property
    def total_value(self):
        return self.unit_value * self.quantity


class Ticket(models.Model):
    STATUS_CHOICES = [("VALID", "Valid"), ("USED", "Used"), ("CANCELLED", "Cancelled")]
    PAYMENT_CHOICES = [("PENDING", "Pending"), ("PAID", "Paid"), ("FAILED", "Failed"), ("REFUNDED", "Refunded"),
                       ("OFFLINE", "Offline (generated, not paid online)")]
    SOURCE_ONLINE, SOURCE_OFFLINE = "online", "offline"
    SOURCE_CHOICES = [(SOURCE_ONLINE, "Online (paid)"), (SOURCE_OFFLINE, "Offline QR (generated)")]
    # Statuses the gate scanner accepts
    ADMITTABLE_PAYMENT = ("PAID", "OFFLINE")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    ticket_number = models.CharField(max_length=30, unique=True, null=True, blank=True, editable=False)
    ticket_type = models.ForeignKey(TicketType, on_delete=models.CASCADE)
    order = models.ForeignKey(PaymentOrder, on_delete=models.SET_NULL, null=True, blank=True, related_name="tickets")
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="tickets")
    price_paid = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    purchaser_phone = models.CharField(max_length=20, blank=True)
    purchaser_name = models.CharField(max_length=200, null=True, blank=True)
    purchaser_email = models.EmailField()
    purchase_time = models.DateTimeField(auto_now_add=True)
    payment_status = models.CharField(max_length=20, choices=PAYMENT_CHOICES, default="PENDING")
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default=SOURCE_ONLINE, db_index=True)
    # Money split, fixed when the ticket is sold (price_paid = the ticket's price before any coupon):
    #   paid by customer  = price_paid - discount_amount
    #   platform income   = commission_amount - platform_discount
    #   organizer payout  = price_paid - commission_amount - (discount_amount - platform_discount)
    discount_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    platform_discount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    commission_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    commission_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    offline_batch = models.ForeignKey(OfflineBatch, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name="tickets")
    khalti_ref = models.CharField(max_length=200, blank=True)
    qr_token = models.CharField(max_length=64, unique=True, editable=False)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="VALID")
    used_time = models.DateTimeField(null=True, blank=True)
    used_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="scanned_tickets")
    # Transfer: `user` becomes the new holder; the QR token is replaced so the sender's copy stops working
    transferred_from = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL,
                                         related_name="tickets_transferred_away")
    transferred_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    qr_image = models.ImageField(upload_to="qr_codes/", blank=True)
    receipt_pdf = models.FileField(upload_to="receipts/", blank=True)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if not self.qr_token:
            self.qr_token = secrets.token_urlsafe(32)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.ticket_number or f"{self.ticket_type.name} - {self.id}"

    @property
    def qr_payload(self):
        return f"TICKET:{self.id}:{self.qr_token}"

    @property
    def display_number(self):
        return self.ticket_number or str(self.id)[:8].upper()

    @property
    def amount_paid(self):
        return (self.price_paid or Decimal("0")) - self.discount_amount

    @property
    def platform_income(self):
        return self.commission_amount - self.platform_discount

    @property
    def organizer_payout(self):
        return (self.price_paid or Decimal("0")) - self.commission_amount - (self.discount_amount - self.platform_discount)

    @property
    def is_offline(self):
        return self.source == self.SOURCE_OFFLINE

    @property
    def effective_price(self):
        return self.price_paid if self.price_paid is not None else self.ticket_type.price


class TicketTransfer(models.Model):
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="transfers")
    from_user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="+")
    to_user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class GateStaff(models.Model):
    """A scanner-only login created by an organizer for people at the gate.
    Gate staff can only scan tickets of their organizer's events (optionally only the assigned
    events) and see their own scan log. They are NOT Django staff (no admin / panel access)."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="gate_staff")
    organizer = models.ForeignKey("Organizer", on_delete=models.CASCADE, related_name="gate_staff")
    events = models.ManyToManyField("Event", blank=True, related_name="gate_staff",
                                    help_text="Leave empty to allow all of the organizer's events.")
    # Gate rules: e.g. the VIP gate admits only VIP tickets. Empty = every ticket type.
    ticket_types = models.ManyToManyField("TicketType", blank=True, related_name="gate_staff",
                                          help_text="Leave empty to admit every ticket type.")
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-active", "user__first_name", "user__username"]
        verbose_name_plural = "gate staff"

    def __str__(self):
        return f"{self.display_name} (gate staff of {self.organizer})"

    @property
    def display_name(self):
        return self.user.get_full_name() or self.user.username

    def can_scan_event(self, event):
        if not self.active or event.organizer_id != self.organizer_id:
            return False
        assigned = self.events.all()
        return not assigned.exists() or assigned.filter(pk=event.pk).exists()

    def can_admit_ticket_type(self, ticket_type):
        """Gate rule. Types are chosen per event, so an event with none of its types ticked
        is not restricted at this gate (only events where the organizer picked types are)."""
        allowed = self.ticket_types.filter(event_id=ticket_type.event_id)
        return not allowed.exists() or allowed.filter(pk=ticket_type.pk).exists()


class ScanLog(models.Model):
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE)
    staff = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    scanned_at = models.DateTimeField(auto_now_add=True)
    result = models.CharField(max_length=30)

    def __str__(self):
        return f"{self.ticket.id} scanned by {self.staff}"


class StaffScanLog(models.Model):
    staff = models.ForeignKey("auth.User", on_delete=models.CASCADE, limit_choices_to={"is_staff": True})
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE)
    ticket_type = models.ForeignKey(TicketType, on_delete=models.CASCADE)
    scanned_at = models.DateTimeField(auto_now_add=True)
    result = models.CharField(max_length=30)
    price = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        ordering = ["-scanned_at"]

    def __str__(self):
        return f"{self.staff.username} scanned {self.ticket_id}"


# ---------------------------------------------------------------------------
# Reviews, notifications, refunds
# ---------------------------------------------------------------------------
class Review(models.Model):
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="reviews")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="reviews")
    rating = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    comment = models.TextField(blank=True)
    approved = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("event", "user")
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.rating}★ by {self.user} on {self.event}"


class Notification(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="notifications")
    title = models.CharField(max_length=200)
    message = models.TextField()
    link = models.CharField(max_length=255, blank=True)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.title


class RefundRequest(models.Model):
    """A refund for ONE event's tickets in an order. The money is paid back outside the payment
    gateways (bank / wallet transfer or cash), so it is recorded here: approved -> paid out."""
    STATUS_PENDING = "pending"
    STATUS_APPROVED = "approved"
    STATUS_PAID = "paid"
    STATUS_REJECTED = "rejected"
    STATUS_CHOICES = [(STATUS_PENDING, "Pending"), (STATUS_APPROVED, "Approved - to pay"),
                      (STATUS_PAID, "Paid out"), (STATUS_REJECTED, "Rejected")]
    OPEN_STATUSES = (STATUS_PENDING, STATUS_APPROVED, STATUS_PAID)  # block a second request

    PAYOUT_CHOICES = [("bank", "Bank transfer"), ("esewa", "eSewa wallet"), ("khalti", "Khalti wallet"),
                      ("ime", "IME Pay wallet"), ("cash", "Cash"), ("other", "Other")]

    order = models.ForeignKey(PaymentOrder, on_delete=models.CASCADE, related_name="refund_requests")
    event = models.ForeignKey(Event, on_delete=models.SET_NULL, null=True, blank=True, related_name="refund_requests",
                              help_text="Empty on old requests = the whole order")
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    reason = models.TextField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    admin_note = models.CharField(max_length=255, blank=True)
    requested_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    # Amounts: requested = what the customer paid for these tickets; approved may be lower (e.g. a fee)
    amount = models.DecimalField("Requested amount", max_digits=12, decimal_places=2, default=0)
    approved_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    tickets_count = models.PositiveIntegerField(default=0)
    # Where the customer wants the money
    payout_method = models.CharField(max_length=20, choices=PAYOUT_CHOICES, blank=True)
    account_name = models.CharField(max_length=120, blank=True)
    account_number = models.CharField("Account / wallet number", max_length=60, blank=True)
    bank_name = models.CharField(max_length=120, blank=True)
    # Paid out (outside the system)
    paid_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    paid_method = models.CharField(max_length=20, choices=PAYOUT_CHOICES, blank=True)
    paid_reference = models.CharField(max_length=120, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    paid_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    @property
    def owed(self):
        """Approved but not yet paid out."""
        return self.approved_amount if self.status == self.STATUS_APPROVED else Decimal("0")

    class Meta:
        ordering = ["-requested_at"]

    def __str__(self):
        return f"Refund for {self.order.purchase_order_id} ({self.status})"


# ---------------------------------------------------------------------------
# CMS
# ---------------------------------------------------------------------------
class SiteSettings(models.Model):
    site_name = models.CharField(max_length=100, default="MeroTicket")
    tagline = models.CharField(max_length=200, default="Discover and book the best events in Nepal")
    phone_number = models.CharField(max_length=50, blank=True, null=True)
    phone_number2 = models.CharField(max_length=50, blank=True, null=True)
    email = models.EmailField(blank=True, null=True)
    address = models.CharField(max_length=255, blank=True)
    facebook_url = models.URLField(blank=True)
    instagram_url = models.URLField(blank=True)
    tiktok_url = models.URLField(blank=True)
    twitter_url = models.URLField("X (Twitter) URL", blank=True)

    class Meta:
        verbose_name = "Site Setting"
        verbose_name_plural = "Site Settings"

    def __str__(self):
        return "Website Settings"


class Display(models.Model):
    """Hero banner slides on the home page."""

    image = models.ImageField(upload_to="Dis/", blank=True, null=True)
    background_image = models.ImageField(
        upload_to="Dis/backgrounds/", blank=True, null=True,
        help_text="Home page hero banner. Recommended size: 6.4 × 2 inches at 300 DPI (1920 × 600 px), "
                  "a wide 3.2 : 1 strip, JPG under 1 MB. The whole image is shown on phones, so keep text "
                  "large and inside the middle area. Leave empty to use the default background.",
    )
    text = models.CharField(max_length=255, blank=True, null=True)
    link = models.CharField(max_length=255, blank=True)
    active = models.BooleanField(default=True)
    video = models.FileField(upload_to="Dis/videos/", null=True, blank=True)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]
        verbose_name = "Hero banner"
        verbose_name_plural = "Hero banners"

    def __str__(self):
        return self.text or f"Banner #{self.pk}"


class Page(models.Model):
    """Simple CMS pages: terms, privacy, about, refund policy…"""

    title = models.CharField(max_length=200)
    slug = models.SlugField(unique=True)
    content = models.TextField(help_text="HTML allowed")
    show_in_footer = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse("page", args=[self.slug])


class Testimonial(models.Model):
    name = models.CharField(max_length=100)
    role = models.CharField(max_length=100, blank=True, help_text="e.g. Music fan, Kathmandu")
    quote = models.TextField()
    photo = models.ImageField(upload_to="testimonials/", blank=True, null=True)
    rating = models.PositiveSmallIntegerField(default=5, validators=[MinValueValidator(1), MaxValueValidator(5)])
    active = models.BooleanField(default=True, help_text="Shown on the reviews page")
    order = models.PositiveIntegerField(default=0)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, null=True)

    class Meta:
        ordering = ["order", "-id"]

    def __str__(self):
        return self.name


class NewsletterSubscriber(models.Model):
    email = models.EmailField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.email
