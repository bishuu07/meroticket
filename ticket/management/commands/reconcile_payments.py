from django.core.management.base import BaseCommand

from ticket.reconcile import reconcile


class Command(BaseCommand):
    help = (
        "Ask Khalti/FonePay about every unpaid order that started a payment and issue the tickets "
        "for payments that actually went through. Run every 5-10 minutes from cron. "
        "Use --days 365 --dry-run once to find old 'paid but no ticket' orders."
    )

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=3, help="How far back to look (default 3 days)")
        parser.add_argument("--dry-run", action="store_true", help="Only report; change nothing")
        parser.add_argument("--limit", type=int, default=300)

    def handle(self, *args, days, dry_run, limit, **options):
        mode = "DRY RUN - nothing will be changed" if dry_run else "applying fixes"
        self.stdout.write(f"Checking unpaid orders from the last {days} day(s) ({mode})…")
        s = reconcile(days=days, apply=not dry_run, limit=limit, stdout=self.stdout)
        self.stdout.write("")
        self.stdout.write(f"Checked: {s['checked']}   paid-at-gateway: {s.get('paid', 0)}   "
                          f"needs refund/review: {s.get('flagged', 0)}   still processing: {s.get('processing', 0)}   "
                          f"unpaid: {s.get('unpaid', 0)}   gateway errors: {s.get('error', 0)}   "
                          f"seats released: {s.get('released', 0)}")
        if s["found"]:
            label = "would be fixed" if dry_run else "fixed / flagged"
            self.stdout.write(self.style.WARNING(f"{len(s['found'])} order(s) had money at the gateway ({label})."))
            if not dry_run:
                self.stdout.write("Flagged orders are listed on /panel/ under 'Payment issues'.")
        elif not s.get("error"):
            self.stdout.write(self.style.SUCCESS("No missing tickets found."))
        if s.get("error"):
            self.stdout.write(self.style.ERROR(
                f"{s['error']} order(s) could NOT be verified because the gateway refused or did not answer. "
                f"Check the log lines above (e.g. FonePay 401 = wrong credentials or server IP not whitelisted)."))
