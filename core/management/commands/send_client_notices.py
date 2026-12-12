from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from core import notices
from core.models import ClientNotice


class Command(BaseCommand):
    help = (
        "Send client email notices that are pending or failed. A deployer schedules this; "
        "the application has no background worker. Each notice is checked again before it goes "
        "out, so a deactivated recipient or a switched-off notice is skipped."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit", type=int, default=500, help="Most notices to try in one run (default 500)."
        )

    def handle(self, *args, **options):
        if options["limit"] < 1:
            raise CommandError("--limit must be at least 1.")
        try:
            counts = notices.send_waiting(limit=options["limit"])
        except ValidationError as error:
            raise CommandError(" ".join(error.messages)) from None
        summary = ", ".join(
            f"{counts[status]} {status.label.lower()}" for status in ClientNotice.Status
        )
        self.stdout.write(f"Client notices: {summary}.")
        if counts[ClientNotice.Status.FAILED]:
            raise CommandError(f"{counts[ClientNotice.Status.FAILED]} notice(s) failed to send.")
