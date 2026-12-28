"""Delete stored files (per-ticket QR images, receipt PDFs, offline ticket designs) of events that were
completed (settled) at least --days ago. Tickets, scans, money and the frozen settlement are kept;
customers can still download their tickets (PDFs are rendered on the fly).

    python manage.py cleanup_event_files --days 90 --dry-run
    python manage.py cleanup_event_files --days 90          # e.g. daily from cron / Task Scheduler
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from ticket.models import Event
from ticket.services import cleanup_event_files, event_file_usage


def _mb(n):
    return f"{n / 1024 / 1024:.1f} MB"


class Command(BaseCommand):
    help = "Delete stored QR images, receipts and ticket designs of events completed at least N days ago."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=90, help="Only events completed at least this many days ago")
        parser.add_argument("--dry-run", action="store_true", help="Show what would be deleted, delete nothing")

    def handle(self, *args, days, dry_run, **opts):
        cutoff = timezone.now() - timedelta(days=days)
        events = Event.objects.filter(completed_at__lte=cutoff, files_cleaned_at__isnull=True).order_by("completed_at")
        total_files = total_bytes = 0
        for event in events:
            usage = event_file_usage(event) if dry_run else cleanup_event_files(event)
            total_files += usage["files"]
            total_bytes += usage["bytes"]
            self.stdout.write(f"{'[dry run] ' if dry_run else ''}{event.name}: {usage['qr']} QR images, "
                              f"{usage['receipts']} receipts, {usage['designs']} designs ({_mb(usage['bytes'])})")
        verb = "Would free" if dry_run else "Freed"
        self.stdout.write(self.style.SUCCESS(
            f"{verb} {total_files} files, {_mb(total_bytes)} from {len(events)} event(s)."))
