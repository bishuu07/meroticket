"""
Price phases grid on the organizer event form.

POST layout (built by the JS in organizer/event_form.html):
    ph-TOTAL            number of row slots (rows removed in the browser leave gaps)
    ph-<i>-name         phase name, e.g. "Early Bird"
    ph-<i>-starts       start date-time (datetime-local, "YYYY-MM-DDTHH:MM")
    ph-<i>-p-<k>        price of ticket-type form <k> (formset prefix "tt") in this phase
    ph-<i>-q-<k>        seats of ticket-type form <k> in this phase (empty = no cap of its own)

An empty price means that ticket type skips the phase. A ticket type with no phase prices at
all keeps its own Price (and early-bird fields). A ticket type's last phase always sells all of
its remaining seats, so its seat box there is ignored.

Phases run in row order. A ticket type moves to its next phase when the next phase's date
arrives or when its seats in the current phase sell out, whichever comes first. A phase with no
start date starts only when the one before it sells out.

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
        qty_raw = {k: (data.get(f"ph-{i}-q-{k}") or "").strip() for k in live}
        if not name and not starts_raw and not any(prices_raw.values()) and not any(qty_raw.values()):
            continue  # empty row
        raw_rows.append({"name": name, "starts": starts_raw, "prices": {str(k): v for k, v in prices_raw.items()},
                         "seats": {str(k): v for k, v in qty_raw.items()}})
        label = name or f"Phase row {len(raw_rows)}"
        if not name:
            errors.append(f"{label}: enter a phase name.")
        elif len(name) > 50:
            errors.append(f"{label}: name is too long (50 characters max).")
        starts = _parse_dt(starts_raw) if starts_raw else None
        if starts_raw and starts is None:
            errors.append(f"{label}: '{starts_raw}' is not a valid start date.")
        seats = {}
        for k, raw in qty_raw.items():
            if not raw:
                continue
            try:
                value = int(raw)
            except ValueError:
                errors.append(f"{label}: seats for '{ticket_names[k]}' must be a whole number.")
                continue
            if value < 1:
                errors.append(f"{label}: seats for '{ticket_names[k]}' must be at least 1 (leave it empty for no limit).")
                continue
            seats[k] = value
        prices = {}
        for k, raw in prices_raw.items():
            if not raw:
                continue  # this ticket type skips the phase
            try:
                value = Decimal(raw).quantize(Decimal("0.01"))
            except (InvalidOperation, ValueError):
                errors.append(f"{label}: '{raw}' is not a valid price for '{ticket_names[k]}'.")
                continue
            if value < 0:
                errors.append(f"{label}: price for '{ticket_names[k]}' cannot be negative.")
                continue
            prices[k] = value
        for k in list(seats):
            if k not in prices:
                errors.append(f"{label}: enter a price for '{ticket_names[k]}', or clear its seats "
                              f"(an empty price means '{ticket_names[k]}' skips this phase).")
                del seats[k]
        if name and not prices and not any(prices_raw.values()):
            errors.append(f"{label}: enter a price for at least one ticket type, or remove this phase.")
        phases.append({"name": name, "starts": starts, "prices": prices, "seats": seats})

    if len(phases) > MAX_PHASES:
        errors.append(f"Use at most {MAX_PHASES} price phases.")
    if phases and not live:
        errors.append("Add at least one ticket type before setting price phases.")
    names = [p["name"].strip().lower() for p in phases if p["name"]]
    for dup in sorted({n for n in names if names.count(n) > 1}):
        errors.append(f"Two phases are called '{dup}'. Give each phase its own name.")
    if not errors:
        if all(p["starts"] for p in phases):
            phases.sort(key=lambda p: p["starts"])  # all dated: date order (rows may be typed in any order)
        dated = [p for p in phases if p["starts"]]
        for a, b in zip(dated, dated[1:]):
            if a["starts"] == b["starts"]:
                errors.append(f"'{a['name']}' and '{b['name']}' start at the same time. Give each phase its own start.")
            elif b["starts"] < a["starts"]:
                errors.append(f"'{b['name']}' starts before '{a['name']}'. Put the phases in order, "
                              f"or fix the dates.")
        # Each ticket type follows only the phases it has a price in. A phase without a date opens
        # for a ticket type when that ticket's previous phase sells out - which needs a seat count.
        for k in live:
            mine = [row for row in phases if k in row["prices"]]
            for prev, row in zip(mine, mine[1:]):
                if not row["starts"] and k not in prev["seats"]:
                    errors.append(f"'{row['name']}' has no start date, so for '{ticket_names[k]}' it starts only when "
                                  f"'{prev['name']}' sells out - but '{prev['name']}' has no seat count for "
                                  f"'{ticket_names[k]}'. Enter those seats, or give '{row['name']}' a start date.")
            if mine:
                mine[-1]["seats"].pop(k, None)  # last phase: all remaining seats
    return phases, errors, raw_rows


def priced_indices(phases):
    """Ticket-type form indices that have a price in at least one phase."""
    return {k for row in phases or [] for k in row["prices"]}


def check_seats(phases, formset, event=None):
    """Phase seats still to sell must fit in each ticket type's 'Seats available'. Returns errors."""
    if not phases:
        return []
    taken = _taken_by_name(event)
    errors = []
    for k, form in enumerate(formset.forms):
        if not getattr(form, "cleaned_data", None) or form.cleaned_data.get("DELETE"):
            continue
        name = form.cleaned_data.get("name")
        available = form.cleaned_data.get("limit")
        if not name or available is None:
            continue
        tt_pk = form.instance.pk
        need = 0
        for row in phases:
            q = row["seats"].get(k)
            if q is None:
                continue
            already = taken.get((row["name"].strip().lower(), tt_pk), 0) if tt_pk else 0
            need += max(q - already, 0)
        if need > available:
            errors.append(f"The phase seats for '{name}' still to sell add up to {need}, but only {available} "
                          f"'{name}' seats are available. Raise 'Seats available' or lower the phase seats.")
    return errors


def _taken_by_name(event):
    if event is None or not event.pk:
        return {}
    return {(pp.phase.name.strip().lower(), pp.ticket_type_id): pp.taken
            for pp in PhasePrice.objects.filter(phase__event=event).select_related("phase")}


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
        mine = [row["prices"][k] for row in phases or [] if k in row["prices"]]
        if mine:  # priced by phases: full price = its last phase; old early-bird fields cleared
            data[f"{TT_PREFIX}-{k}-price"] = str(mine[-1])
            data[f"{TT_PREFIX}-{k}-early_bird_price"] = ""
            data[f"{TT_PREFIX}-{k}-early_bird_until"] = ""


def save(event, phases, formset):
    """Store the submitted phases (no-op when phases is None).

    Phases are matched by name and updated in place, so the seats already sold in each phase are
    kept when the organizer edits prices or adds seats. Phases no longer in the table are removed."""
    if phases is None:
        return
    existing = {p.name.strip().lower(): p for p in event.price_phases.all()}
    keep = []
    for position, row in enumerate(phases):
        phase = existing.pop(row["name"].strip().lower(), None)
        if phase is None:
            phase = PricePhase(event=event)
        phase.name, phase.starts_at, phase.position = row["name"], row["starts"], position
        phase.save()
        keep.append(phase.pk)
        priced_tt = []
        for k, price in row["prices"].items():
            if k >= len(formset.forms):
                continue
            tt = formset.forms[k].instance
            if tt.pk and tt.event_id == event.pk:
                PhasePrice.objects.update_or_create(phase=phase, ticket_type=tt, defaults={
                    "price": price, "quantity": row["seats"].get(k)})
                priced_tt.append(tt.pk)
        phase.prices.exclude(ticket_type_id__in=priced_tt).delete()  # ticket types that now skip it
    event.price_phases.exclude(pk__in=keep).delete()


def initial_rows(event, formset):
    """Rows for the grid when the form is first opened (edit page)."""
    if event is None or not event.pk:
        return []
    index_of = {f.instance.pk: k for k, f in enumerate(formset.forms) if f.instance.pk}
    rows = []
    for phase in event.price_phases.prefetch_related("prices"):
        mine = [p for p in phase.prices.all() if p.ticket_type_id in index_of]
        rows.append({"name": phase.name,
                     "starts": timezone.localtime(phase.starts_at).strftime(INPUT_FMT) if phase.starts_at else "",
                     "prices": {str(index_of[p.ticket_type_id]): f"{p.price.normalize():f}" for p in mine},
                     "seats": {str(index_of[p.ticket_type_id]): str(p.quantity) for p in mine
                               if p.quantity is not None},
                     "taken": {str(index_of[p.ticket_type_id]): p.taken for p in mine if p.taken}})
    return rows
