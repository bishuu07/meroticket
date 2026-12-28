"""
Price phases grid on the organizer event form.

POST layout (built by the JS in organizer/event_form.html):
    ph-TOTAL            number of row slots (rows removed in the browser leave gaps)
    ph-<i>-name         phase name, e.g. "Early Bird"
    ph-<i>-starts       start date-time (datetime-local, "YYYY-MM-DDTHH:MM")
    ph-<i>-p-<k>        price of ticket-type form <k> (formset prefix "tt") in this phase

When phases are used, each ticket type's own `price` is set to its price in the last
phase (the full price) and its old early-bird fields are cleared.
"""
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.utils import timezone

from .models import PhasePrice, PricePhase

TT_PREFIX = "tt"
MAX_PHASES = 12
INPUT_FMT = "%Y-%m-%dT%H:%M"


def _parse_dt(raw):
    for fmt in (INPUT_FMT, "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return timezone.make_aware(datetime.strptime(raw, fmt))
        except ValueError:
            continue
    return None


def _live_ticket_indices(data):
    """Indices of ticket-type forms that will be saved (have a name, not marked for delete)."""
    try:
        total = int(data.get(f"{TT_PREFIX}-TOTAL_FORMS") or 0)
    except ValueError:
        return []
    live = []
    for k in range(min(total, 100)):
        if (data.get(f"{TT_PREFIX}-{k}-name") or "").strip() and not data.get(f"{TT_PREFIX}-{k}-DELETE"):
            live.append(k)
    return live


def parse(data):
    """Return (phases or None, errors, raw_rows).

    phases is None when the form had no phases table at all (nothing to change);
    [] means the organizer removed every phase.
    """
    if "ph-TOTAL" not in data:
        return None, [], []
    try:
        total = min(int(data.get("ph-TOTAL") or 0), 50)
    except ValueError:
        total = 0
    live = _live_ticket_indices(data)
    ticket_names = {k: data.get(f"{TT_PREFIX}-{k}-name", "").strip() for k in live}
    phases, errors, raw_rows = [], [], []
    for i in range(total):
        if f"ph-{i}-name" not in data:
            continue  # row removed in the browser
        name = (data.get(f"ph-{i}-name") or "").strip()
        starts_raw = (data.get(f"ph-{i}-starts") or "").strip()
        prices_raw = {k: (data.get(f"ph-{i}-p-{k}") or "").strip() for k in live}
        if not name and not starts_raw and not any(prices_raw.values()):
            continue  # empty row
        raw_rows.append({"name": name, "starts": starts_raw, "prices": {str(k): v for k, v in prices_raw.items()}})
        label = name or f"Phase row {len(raw_rows)}"
        if not name:
            errors.append(f"{label}: enter a phase name.")
        elif len(name) > 50:
            errors.append(f"{label}: name is too long (50 characters max).")
        starts = _parse_dt(starts_raw) if starts_raw else None
        if starts is None:
            errors.append(f"{label}: set when this phase starts.")
        prices = {}
        for k, raw in prices_raw.items():
            if not raw:
                errors.append(f"{label}: enter the price for '{ticket_names[k]}'.")
                continue
            try:
                value = Decimal(raw).quantize(Decimal("0.01"))
            except (InvalidOperation, ValueError):
                errors.append(f"{label}: '{raw}' is not a valid price for '{ticket_names[k]}'.")
                continue
            if value < 0:
                errors.append(f"{label}: price for '{ticket_names[k]}' cannot be negative.")
                continue
            prices[k] = value
        phases.append({"name": name, "starts": starts, "prices": prices})

    if len(phases) > MAX_PHASES:
        errors.append(f"Use at most {MAX_PHASES} price phases.")
    if phases and not live:
        errors.append("Add at least one ticket type before setting price phases.")
    if not errors:
        phases.sort(key=lambda p: p["starts"])
        for a, b in zip(phases, phases[1:]):
            if a["starts"] == b["starts"]:
                errors.append(f"'{a['name']}' and '{b['name']}' start at the same time. Give each phase its own start.")
    return phases, errors, raw_rows


def prepare_ticket_data(data, phases):
    """Mutates the (copied) POST data before the ticket formset validates it.

    * blank 'Entry valid from / until' -> event start / end (end defaults to start + 1 day)
    * with phases: price = last phase's price, early-bird fields cleared
    """
    event_start = (data.get("date") or "").strip()
    event_end = (data.get("end_date") or "").strip()
    if not event_end and event_start:
        start_dt = _parse_dt(event_start)
        if start_dt:
            event_end = timezone.localtime(start_dt + timedelta(days=1)).strftime(INPUT_FMT)
    for k in _live_ticket_indices(data):
        if not (data.get(f"{TT_PREFIX}-{k}-valid_from") or "").strip() and event_start:
            data[f"{TT_PREFIX}-{k}-valid_from"] = event_start
        if not (data.get(f"{TT_PREFIX}-{k}-valid_until") or "").strip() and event_end:
            data[f"{TT_PREFIX}-{k}-valid_until"] = event_end
        if phases:
            last = phases[-1]
            if k in last["prices"]:
                data[f"{TT_PREFIX}-{k}-price"] = str(last["prices"][k])
            data[f"{TT_PREFIX}-{k}-early_bird_price"] = ""
            data[f"{TT_PREFIX}-{k}-early_bird_until"] = ""


def save(event, phases, formset):
    """Replace the event's phases with the submitted ones (no-op when phases is None)."""
    if phases is None:
        return
    event.price_phases.all().delete()
    for row in phases:
        phase = PricePhase.objects.create(event=event, name=row["name"], starts_at=row["starts"])
        for k, price in row["prices"].items():
            if k >= len(formset.forms):
                continue
            tt = formset.forms[k].instance
            if tt.pk and tt.event_id == event.pk:
                PhasePrice.objects.create(phase=phase, ticket_type=tt, price=price)


def initial_rows(event, formset):
    """Rows for the grid when the form is first opened (edit page)."""
    if event is None or not event.pk:
        return []
    index_of = {f.instance.pk: k for k, f in enumerate(formset.forms) if f.instance.pk}
    rows = []
    for phase in event.price_phases.prefetch_related("prices"):
        prices = {str(index_of[p.ticket_type_id]): f"{p.price.normalize():f}"
                  for p in phase.prices.all() if p.ticket_type_id in index_of}
        rows.append({"name": phase.name,
                     "starts": timezone.localtime(phase.starts_at).strftime(INPUT_FMT),
                     "prices": prices})
    return rows
