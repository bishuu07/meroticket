from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from ticket.models import Event
from ticket.services import broadcast_to_attendees


class Command(BaseCommand):
    help = "Remind ticket holders of events starting within 24 hours. Schedule hourly (cron / Task Scheduler)."

    def handle(self, *args, **options):
        now = timezone.now()
        events = Event.objects.published().filter(
            date__gt=now, date__lte=now + timedelta(hours=24), reminder_sent=False,
        )
        total = 0
        for event in events:
            when = timezone.localtime(event.date).strftime("%A %d %b, %I:%M %p")
            venue = event.location or "the venue"
            n = broadcast_to_attendees(
                event,
                f"Reminder: {event.name} starts soon!",
                f"Hi! {event.name} starts {when} at {venue}.\n"
                f"Keep your e-ticket QR code ready at the entrance. See you there!",
            )
            event.reminder_sent = True
            event.save(update_fields=["reminder_sent"])
            total += n
            self.stdout.write(f"{event.name}: {n} reminder(s)")
        self.stdout.write(self.style.SUCCESS(f"Done. {total} reminder(s) sent."))
