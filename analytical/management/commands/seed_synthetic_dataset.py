from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from analytical.synthetic_dataset import seed_synthetic_dataset
from core.models import Lab


class Command(BaseCommand):
    help = (
        "Create the synthetic water, wastewater and soil demonstration methods, analytes, "
        "holding rules and QC configuration where missing. Never overwrites or deletes "
        "existing rows. All values are invented and not validated."
    )

    @transaction.atomic
    def handle(self, *args, **options):
        # Serialize with the first expansion to another laboratory.
        Lab.objects.select_for_update().filter(pk=1).first()
        if Lab.objects.exclude(pk=1).exists():
            raise CommandError("Refusing to seed a database with multiple laboratories.")
        created = seed_synthetic_dataset()
        self.stdout.write(
            "Synthetic dataset ready; created: "
            + ", ".join(f"{count} {name}" for name, count in created.items())
        )
