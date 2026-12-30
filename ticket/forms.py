import re

from django import forms
from django.contrib.auth import password_validation
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.forms import PasswordResetForm as DjangoPasswordResetForm
from django.contrib.auth.models import User
from django.forms import BaseInlineFormSet, inlineformset_factory

from .models import Coupon, Event, Organizer, Review, Testimonial, TicketDesign, TicketType

PHONE_RE = re.compile(r"^(97|98)\d{8}$")


def clean_nepali_phone(value):
    value = (value or "").strip().replace(" ", "").replace("-", "")
    if value.startswith("+977"):
        value = value[4:]
    if not PHONE_RE.match(value):
        raise forms.ValidationError("Enter a valid 10-digit mobile number starting with 97 or 98.")
    return value


class DateTimeInput(forms.DateTimeInput):
    input_type = "datetime-local"

    def __init__(self, **kwargs):
        kwargs.setdefault("format", "%Y-%m-%dT%H:%M")
        super().__init__(**kwargs)


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------
class RegisterForm(forms.Form):
    first_name = forms.CharField(max_length=150)
    last_name = forms.CharField(max_length=150)
    email = forms.EmailField()
    phone = forms.CharField(max_length=20)
    password1 = forms.CharField(label="Password", widget=forms.PasswordInput)
    password2 = forms.CharField(label="Confirm password", widget=forms.PasswordInput)
    agree = forms.BooleanField(label="I agree to the Terms & Conditions")

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        if User.objects.filter(email__iexact=email).exists() or User.objects.filter(username__iexact=email).exists():
            raise forms.ValidationError("An account with this email already exists.")
        return email

    def clean_phone(self):
        return clean_nepali_phone(self.cleaned_data["phone"])

    def clean(self):
        data = super().clean()
        p1, p2 = data.get("password1"), data.get("password2")
        if p1 and p2 and p1 != p2:
            self.add_error("password2", "Passwords do not match.")
        if p1:
            temp = User(username=data.get("email") or "", email=data.get("email") or "",
                        first_name=data.get("first_name") or "", last_name=data.get("last_name") or "")
            try:
                password_validation.validate_password(p1, temp)
            except forms.ValidationError as e:
                self.add_error("password1", e)
        return data

    def save(self):
        d = self.cleaned_data
        user = User.objects.create_user(
            username=d["email"], email=d["email"], password=d["password1"],
            first_name=d["first_name"], last_name=d["last_name"],
        )
        user.profile.phone = d["phone"]
        user.profile.save(update_fields=["phone"])
        return user


class PasswordResetForm(DjangoPasswordResetForm):
    """Also send reset links to accounts without a password (Google-only accounts).

    Django skips those by default, but here they must be able to set a password - e.g. after
    Google sign-in removed an unconfirmed one. The link still only goes to the account's own email.
    """

    def get_users(self, email):
        return User._default_manager.filter(email__iexact=email, is_active=True).iterator()


class LoginForm(AuthenticationForm):
    username = forms.CharField(label="Email or username", max_length=254)


class ProfileForm(forms.Form):
    first_name = forms.CharField(max_length=150)
    last_name = forms.CharField(max_length=150, required=False)
    email = forms.EmailField()
    phone = forms.CharField(max_length=20, required=False)
    avatar = forms.ImageField(required=False)
    email_notifications = forms.BooleanField(required=False, label="Email me booking updates and reminders")

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        if User.objects.filter(email__iexact=email).exclude(pk=self.user.pk).exists():
            raise forms.ValidationError("Another account already uses this email.")
        return email

    def clean_phone(self):
        phone = self.cleaned_data.get("phone")
        return clean_nepali_phone(phone) if phone else ""

    email_changed = False

    def save(self):
        d, u = self.cleaned_data, self.user
        self.email_changed = (u.email or "").lower() != d["email"].lower()
        u.first_name, u.last_name, u.email = d["first_name"], d["last_name"], d["email"]
        u.save()
        p = u.profile
        if self.email_changed:
            p.email_verified = False  # the new address has to be confirmed again
        p.phone = d["phone"]
        p.email_notifications = d["email_notifications"]
        if d.get("avatar"):
            p.avatar = d["avatar"]
        p.save()
        return u


# ---------------------------------------------------------------------------
# Booking
# ---------------------------------------------------------------------------
class CheckoutForm(forms.Form):
    name = forms.CharField(label="Full name", max_length=100)
    email = forms.EmailField()
    phone = forms.CharField(max_length=20)
    # Optional: normally chosen on the separate Payment step
    payment_method = forms.ChoiceField(
        choices=[("khalti", "Khalti"), ("fonepay", "FonePay QR")], widget=forms.RadioSelect, required=False,
    )
    agree = forms.BooleanField(label="I agree to the Terms & Conditions and refund policy")

    def clean_phone(self):
        return clean_nepali_phone(self.cleaned_data["phone"])


class CouponForm(forms.Form):
    code = forms.CharField(max_length=40)


class ReviewForm(forms.ModelForm):
    rating = forms.TypedChoiceField(choices=[(i, i) for i in range(5, 0, -1)], coerce=int, widget=forms.RadioSelect)

    class Meta:
        model = Review
        fields = ["rating", "comment"]
        widgets = {"comment": forms.Textarea(attrs={"rows": 3, "placeholder": "Share your experience…"})}


class SiteReviewForm(forms.ModelForm):
    rating = forms.TypedChoiceField(choices=[(i, i) for i in range(5, 0, -1)], coerce=int, widget=forms.RadioSelect)

    class Meta:
        model = Testimonial
        fields = ["name", "role", "rating", "quote"]
        labels = {"role": "About you (optional)", "quote": "Your review"}
        widgets = {"quote": forms.Textarea(attrs={"rows": 4, "placeholder": "Tell us about your experience…"})}

    def clean_quote(self):
        q = self.cleaned_data["quote"].strip()
        if len(q) < 10:
            raise forms.ValidationError("Please write at least 10 characters.")
        return q


class RefundRequestForm(forms.Form):
    """Refund of one event's tickets. The money is sent back outside the payment gateway, so the
    customer says where to send it."""
    event = forms.IntegerField(required=False, widget=forms.HiddenInput)
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}), min_length=10)
    payout_method = forms.ChoiceField(label="Send my refund to", choices=[
        ("bank", "Bank account"), ("esewa", "eSewa wallet"), ("khalti", "Khalti wallet"), ("ime", "IME Pay wallet"),
        ("cash", "Cash (collect in person)")])
    account_name = forms.CharField(label="Account holder name", max_length=120)
    account_number = forms.CharField(label="Account / wallet number", max_length=60, required=False)
    bank_name = forms.CharField(label="Bank name & branch", max_length=120, required=False)

    def clean(self):
        d = super().clean()
        method = d.get("payout_method")
        if method and method != "cash" and not (d.get("account_number") or "").strip():
            self.add_error("account_number", "Enter the account or wallet number to send the money to.")
        if method == "bank" and not (d.get("bank_name") or "").strip():
            self.add_error("bank_name", "Enter the bank name and branch.")
        return d


class NewsletterForm(forms.Form):
    email = forms.EmailField()


# ---------------------------------------------------------------------------
# Organizer
# ---------------------------------------------------------------------------
class OrganizerApplicationForm(forms.ModelForm):
    class Meta:
        model = Organizer
        fields = ["company_name", "pan_number", "address", "contact_no", "logo"]

    def clean_contact_no(self):
        return clean_nepali_phone(self.cleaned_data["contact_no"])


class EventForm(forms.ModelForm):
    class Meta:
        model = Event
        fields = ["name", "category", "description", "image", "date", "end_date",
                  "location", "city", "map_url", "terms", "refund_policy", "refund_days", "allow_transfers"]
        widgets = {
            "date": DateTimeInput(),
            "end_date": DateTimeInput(),
            "description": forms.Textarea(attrs={"rows": 6}),
            "terms": forms.Textarea(attrs={"rows": 3}),
        }
        help_texts = {"terms": "Shown on the event page above the booking button (e.g. age limit, entry rules)."}

    # Only used when the date/time or venue of an event with sold tickets is changed
    change_message = forms.CharField(
        required=False, label="Message to ticket holders (optional)",
        widget=forms.Textarea(attrs={"rows": 2, "placeholder": "e.g. Moved because of the weather. Same gates open time."}))
    offer_refunds = forms.BooleanField(
        required=False, label="Let ticket holders request a refund because of this change")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # not sent (e.g. older form posts): keep the current rule / the default
        self.fields["refund_policy"].required = False
        self.fields["refund_days"].required = False

    def clean_refund_policy(self):
        return self.cleaned_data.get("refund_policy") or self.instance.refund_policy or Event.REFUND_NONE

    def clean_refund_days(self):
        return self.cleaned_data.get("refund_days") or self.instance.refund_days or 7

    def clean(self):
        data = super().clean()
        if data.get("date") and data.get("end_date") and data["end_date"] < data["date"]:
            self.add_error("end_date", "End must be after start.")
        if data.get("refund_policy") == Event.REFUND_UNTIL_DAYS and not data.get("refund_days"):
            self.add_error("refund_days", "Enter how many days before the event refunds close.")
        return data


class TicketTypeForm(forms.ModelForm):
    class Meta:
        model = TicketType
        fields = ["name", "description", "price", "early_bird_price", "early_bird_until",
                  "limit", "max_per_order", "valid_from", "valid_until", "active", "badge_color"]
        labels = {"limit": "Seats available"}
        widgets = {
            "valid_from": DateTimeInput(),
            "valid_until": DateTimeInput(),
            "early_bird_until": DateTimeInput(),
        }

    def clean(self):
        data = super().clean()
        if data.get("valid_from") and data.get("valid_until") and data["valid_until"] <= data["valid_from"]:
            self.add_error("valid_until", "Must be after 'valid from'.")
        ebp, price = data.get("early_bird_price"), data.get("price")
        if ebp is not None and price is not None and ebp >= price:
            self.add_error("early_bird_price", "Early-bird price should be lower than the regular price.")
        if ebp is not None and not data.get("early_bird_until"):
            self.add_error("early_bird_until", "Set when the early-bird price ends.")
        return data


class BaseTicketTypeFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        for form in self.forms:
            if self.can_delete and self._should_delete_form(form) and form.instance.pk:
                if form.instance.sold or form.instance.ticket_set.exists():
                    form.add_error(None, f"'{form.instance.name}' already has sales and cannot be deleted. "
                                         f"Untick 'active' to stop selling it instead.")
                    raise forms.ValidationError("Some ticket types with sales cannot be deleted.")


TicketTypeFormSet = inlineformset_factory(
    Event, TicketType, form=TicketTypeForm, formset=BaseTicketTypeFormSet,
    extra=1, can_delete=True, min_num=1, validate_min=True,
)


class AttendeeMessageForm(forms.Form):
    title = forms.CharField(max_length=200)
    message = forms.CharField(widget=forms.Textarea(attrs={"rows": 5}))


class CancelEventForm(forms.Form):
    reason = forms.CharField(max_length=255, required=False)
    confirm = forms.BooleanField(label="I understand all ticket holders will be notified and tickets voided")


def check_design_image(f):
    """Validate a ticket design upload: must have the standard ticket shape. Returns True when the
    resolution is low (prints soft) so the caller can warn."""
    from PIL import Image
    from .services import DESIGN_PX, DESIGN_SIZE_MM
    try:
        f.seek(0)
        with Image.open(f) as img:
            w, h = img.size
        f.seek(0)
    except Exception:  # noqa: BLE001
        raise forms.ValidationError("This file could not be read as an image. Upload a PNG or JPG.")
    want = DESIGN_SIZE_MM[0] / DESIGN_SIZE_MM[1]
    if abs(w / h - want) / want > 0.02:
        raise forms.ValidationError(
            f"The image is {w} × {h} px, which is not the ticket shape. Designs must be "
            f"{DESIGN_SIZE_MM[0]} × {DESIGN_SIZE_MM[1]} mm, i.e. {DESIGN_PX[0]} × {DESIGN_PX[1]} px at 300 DPI.")
    return w < DESIGN_PX[0] * 0.6  # under ~180 DPI


class OfflineBatchForm(forms.Form):
    """Super admin: generate offline QR tickets (printed tickets). Step 1 pick the event,
    step 2 pick one of that event's ticket types (the page filters the list with JS)."""
    # Only active events: published (approved + active) and not ended yet
    event = forms.ModelChoiceField(
        queryset=Event.objects.published().not_ended().filter(ticket_types__isnull=False).distinct()
        .order_by("date", "name"),
        label="Event", empty_label="Select an event…")
    ticket_type = forms.ModelChoiceField(
        queryset=TicketType.objects.select_related("event")
        .filter(event__in=Event.objects.published().not_ended()).order_by("event_id", "price"),
        label="Ticket type", empty_label="Select a ticket type…")
    quantity = forms.IntegerField(min_value=1, max_value=1000, initial=50,
                                  help_text="Up to 1000 per batch. Uses up seats from this ticket type.")
    unit_value = forms.DecimalField(label="Value per ticket (Rs)", required=False, min_value=0, max_digits=10,
                                    decimal_places=2,
                                    help_text="Leave empty to use the ticket price. Use 0 for complimentary passes.")
    note = forms.CharField(max_length=200, required=False,
                           help_text="Optional, e.g. 'Printed for Pokhara outlet'")
    saved_design = forms.ModelChoiceField(
        queryset=TicketDesign.objects.filter(event__in=Event.objects.published().not_ended()),
        required=False, label="Use a saved design", empty_label="No saved design")
    design_image = forms.FileField(
        required=False, label="Or upload a new design",
        widget=forms.ClearableFileInput(attrs={"accept": "image/png,image/jpeg"}))
    OUTPUT_CHOICES = [("pdf", "PDF (4 tickets per A4 page, ready to print)"),
                      ("png", "PNG images (ZIP, one image per ticket)")]
    output = forms.ChoiceField(choices=OUTPUT_CHOICES, initial="pdf", required=False, widget=forms.RadioSelect,
                               label="Download as")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["event"].label_from_instance = lambda e: f"{e.name} ({e.date:%d %b %Y})"
        self.fields["ticket_type"].label_from_instance = (
            lambda t: f"{t.name} · Rs {t.price:,.0f} · {t.limit} seat{'s' if t.limit != 1 else ''} left")
        self.low_resolution = False

    def designs_by_event(self):
        """{event_id: [{id, name}]} - used by the page to fill the saved design list."""
        data = {}
        for d in self.fields["saved_design"].queryset.order_by("-created_at"):
            data.setdefault(str(d.event_id), []).append({"id": d.pk, "name": d.name, "url": d.image.url})
        return data

    def clean_output(self):
        return self.cleaned_data.get("output") or "pdf"

    def clean_design_image(self):
        f = self.cleaned_data.get("design_image")
        if f:
            self.low_resolution = check_design_image(f)
        return f

    def ticket_types_by_event(self):
        """{event_id: [{id, label, price, left}]} - used by the page to fill the ticket type list."""
        data = {}
        for t in self.fields["ticket_type"].queryset:
            data.setdefault(str(t.event_id), []).append({
                "id": t.pk, "label": self.fields["ticket_type"].label_from_instance(t),
                "price": f"{t.price:.2f}", "left": t.limit})
        return data

    def clean(self):
        data = super().clean()
        event, tt = data.get("event"), data.get("ticket_type")
        if event and tt and tt.event_id != event.pk:
            self.add_error("ticket_type", "This ticket type belongs to a different event.")
        saved = data.get("saved_design")
        if saved and event and saved.event_id != event.pk and not data.get("design_image"):
            self.add_error("saved_design", "This design belongs to a different event.")
        return data


# ---------------------------------------------------------------------------
# Gate staff (scanner-only logins created by an organizer)
# ---------------------------------------------------------------------------
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.@+-]{3,150}$")


class _GateEventsMixin:
    def _setup_events(self, organizer):
        f = self.fields["events"]
        f.queryset = Event.objects.filter(organizer=organizer).exclude(status="cancelled").order_by("-date")
        f.label_from_instance = lambda e: f"{e.name} ({e.date:%d %b %Y})"
        t = self.fields["ticket_types"]
        t.queryset = (TicketType.objects.filter(event__in=f.queryset).select_related("event")
                      .order_by("-event__date", "event_id", "price"))
        t.label_from_instance = lambda tt: tt.name

    def ticket_type_groups(self):
        """[(event, [(checkbox, ticket_type), ...]), ...] for the template."""
        groups = {}
        for cb in self["ticket_types"]:
            tt = cb.data["value"].instance
            groups.setdefault(tt.event, []).append((cb, tt))
        return list(groups.items())

    def clean(self):
        data = super().clean()
        events, types = data.get("events"), data.get("ticket_types")
        if events and types:
            stray = [t for t in types if t.event not in events]
            if stray:
                self.add_error("ticket_types", "These ticket types are for events this person cannot scan: "
                               + ", ".join(f"{t.event.name} – {t.name}" for t in stray))
        return data


class GateStaffCreateForm(_GateEventsMixin, forms.Form):
    full_name = forms.CharField(max_length=150, label="Name", help_text="e.g. Gate 1 – Ram")
    username = forms.CharField(max_length=150, help_text="They log in with this. Letters, numbers and . _ - @ only.")
    password1 = forms.CharField(label="Password", widget=forms.PasswordInput(render_value=False))
    password2 = forms.CharField(label="Confirm password", widget=forms.PasswordInput(render_value=False))
    events = forms.ModelMultipleChoiceField(queryset=Event.objects.none(), required=False,
                                            widget=forms.CheckboxSelectMultiple,
                                            label="Events they can scan", help_text="Leave all unticked for all your events.")
    ticket_types = forms.ModelMultipleChoiceField(
        queryset=TicketType.objects.none(), required=False, widget=forms.CheckboxSelectMultiple,
        label="Ticket types they can admit (gate rules)",
        help_text="E.g. tick only VIP for the VIP gate. Other ticket types are then shown as "
                  "“Wrong gate”. Leave an event's types all unticked to admit every type for it.")

    def __init__(self, *args, organizer=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.organizer = organizer
        self._setup_events(organizer)

    def clean_username(self):
        u = self.cleaned_data["username"].strip()
        if not USERNAME_RE.match(u):
            raise forms.ValidationError("Use 3–150 letters, numbers or . _ - @ (no spaces).")
        if User.objects.filter(username__iexact=u).exists() or User.objects.filter(email__iexact=u).exists():
            raise forms.ValidationError("This username is already taken. Try another, e.g. add your event name.")
        return u

    def clean(self):
        data = super().clean()
        p1, p2 = data.get("password1"), data.get("password2")
        if p1 and p2 and p1 != p2:
            self.add_error("password2", "Passwords do not match.")
        if p1:
            temp = User(username=data.get("username") or "", first_name=data.get("full_name") or "")
            try:
                password_validation.validate_password(p1, temp)
            except forms.ValidationError as e:
                self.add_error("password1", e)
        return data

    def save(self):
        from .models import GateStaff
        d = self.cleaned_data
        first, _, last = d["full_name"].strip().partition(" ")
        user = User.objects.create_user(username=d["username"], password=d["password1"],
                                        first_name=first[:150], last_name=last[:150])
        gs = GateStaff.objects.create(user=user, organizer=self.organizer)
        gs.events.set(d["events"])
        gs.ticket_types.set(d["ticket_types"])
        return gs


class GateStaffEditForm(_GateEventsMixin, forms.Form):
    full_name = forms.CharField(max_length=150, label="Name")
    events = forms.ModelMultipleChoiceField(queryset=Event.objects.none(), required=False,
                                            widget=forms.CheckboxSelectMultiple,
                                            label="Events they can scan", help_text="Leave all unticked for all your events.")
    ticket_types = forms.ModelMultipleChoiceField(
        queryset=TicketType.objects.none(), required=False, widget=forms.CheckboxSelectMultiple,
        label="Ticket types they can admit (gate rules)",
        help_text="E.g. tick only VIP for the VIP gate. Other ticket types are then shown as "
                  "“Wrong gate”. Leave an event's types all unticked to admit every type for it.")
    active = forms.BooleanField(required=False, label="Active (can log in and scan)")

    def __init__(self, *args, gate_staff=None, **kwargs):
        self.gate_staff = gate_staff
        kwargs.setdefault("initial", {"full_name": gate_staff.display_name, "events": gate_staff.events.all(),
                                      "ticket_types": gate_staff.ticket_types.all(), "active": gate_staff.active})
        super().__init__(*args, **kwargs)
        self._setup_events(gate_staff.organizer)

    def save(self):
        d, gs = self.cleaned_data, self.gate_staff
        first, _, last = d["full_name"].strip().partition(" ")
        u = gs.user
        u.first_name, u.last_name = first[:150], last[:150]
        u.is_active = d["active"]  # inactive = cannot log in; an open session is signed out on its next request
        u.save(update_fields=["first_name", "last_name", "is_active"])
        gs.active = d["active"]
        gs.save(update_fields=["active"])
        gs.events.set(d["events"])
        gs.ticket_types.set(d["ticket_types"])
        return gs


class GateStaffPasswordForm(forms.Form):
    password1 = forms.CharField(label="New password", widget=forms.PasswordInput)
    password2 = forms.CharField(label="Confirm new password", widget=forms.PasswordInput)

    def __init__(self, *args, gate_staff=None, **kwargs):
        self.gate_staff = gate_staff
        super().__init__(*args, **kwargs)

    def clean(self):
        data = super().clean()
        p1, p2 = data.get("password1"), data.get("password2")
        if p1 and p2 and p1 != p2:
            self.add_error("password2", "Passwords do not match.")
        if p1:
            try:
                password_validation.validate_password(p1, self.gate_staff.user)
            except forms.ValidationError as e:
                self.add_error("password1", e)
        return data

    def save(self):
        u = self.gate_staff.user
        u.set_password(self.cleaned_data["password1"])  # also signs out their other sessions
        u.save(update_fields=["password"])


class OrganizerCouponForm(forms.ModelForm):
    """Coupons an organizer creates for their own events. Always organizer-funded (set in save)."""

    class Meta:
        model = Coupon
        fields = ["code", "event", "description", "discount_type", "discount_value", "max_discount",
                  "min_order_amount", "start_date", "end_date", "usage_limit", "active"]
        widgets = {"start_date": DateTimeInput(), "end_date": DateTimeInput()}
        labels = {"event": "Event", "max_discount": "Maximum discount (Rs, for % coupons)",
                  "min_order_amount": "Minimum order (Rs)", "usage_limit": "Times it can be used (empty = unlimited)"}

    def __init__(self, *args, organizer=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.organizer = organizer
        self.fields["event"].required = True
        self.fields["event"].queryset = Event.objects.filter(organizer=organizer).exclude(status="cancelled").order_by("-date")
        self.fields["event"].label_from_instance = lambda e: f"{e.name} ({e.date:%d %b %Y})"
        self.fields["start_date"].input_formats = ["%Y-%m-%dT%H:%M"]
        self.fields["end_date"].input_formats = ["%Y-%m-%dT%H:%M"]

    def clean_code(self):
        code = self.cleaned_data["code"].strip().upper()
        if not re.fullmatch(r"[A-Z0-9_-]{3,40}", code):
            raise forms.ValidationError("Use 3–40 letters, numbers, - or _ (no spaces).")
        if Coupon.objects.filter(code__iexact=code).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("This code is already used. Choose another.")
        return code

    def clean(self):
        d = super().clean()
        if d.get("discount_type") == Coupon.TYPE_PERCENT and d.get("discount_value") and d["discount_value"] > 100:
            self.add_error("discount_value", "A percentage discount can't be more than 100.")
        if d.get("start_date") and d.get("end_date") and d["end_date"] <= d["start_date"]:
            self.add_error("end_date", "The end must be after the start.")
        return d

    def save(self, commit=True):
        c = super().save(commit=False)
        c.organizer = self.organizer
        c.funded_by = Coupon.FUNDED_ORGANIZER  # an organizer can only give away their own money
        if commit:
            c.save()
        return c

