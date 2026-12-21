"""The synthetic working week behind ``seed_demo --full``.

Everything here is invented demonstration data: two example clients, a few dozen samples over
the last weeks and the laboratory work on them, made only through the domain services the
application itself uses, so every record carries its checks, custody, audit events and history.
Nothing is a real result, person, place, permit or limit.

Idempotent: the work is created once, recognised by its chain-of-custody prefix, and skipped
afterwards. The caller runs it inside one transaction, so a failure leaves nothing behind.
"""

import uuid
from datetime import datetime, time, timedelta
from decimal import Decimal
from itertools import cycle

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from accounts.models import User
from accounts.roles import can_authorize_release
from analytical import mdl_services, preparation
from analytical import services as bench
from analytical.models import PreparationRequirement, Result, ResultRevision
from analytical.qc import BatchQC
from analytical.synthetic_dataset import BOD_BOTTLES
from catalog.models import Method, TestDefinition
from commercial import invoices, submissions
from commercial.invoice_pdf import InvoiceRenderError
from commercial.management.commands.seed_commercial_demo import PRICE_LIST
from commercial.models import PriceList, Submission
from core.models import LabCertificate
from core.months import Month
from laboratory import nonconformance as laboratory
from laboratory.models import Equipment
from receipt import corrections, storage
from receipt import services as receipt
from receipt.models import Client, Order, Project, RequestedTest, Sample
from receipt.subcontracts import dispatch_subcontract, enter_external_result
from reporting.content import assemble
from reporting.models import Report
from reporting.pdf import ReportRenderError
from reporting.services import create_report, release_report

COC_PREFIX = "SYN-COC-"  # marks the synthetic working week; present means already seeded
BENCH_PREFIX = "SYN-BENCH-"  # marks the bench attention work below; present means already seeded
VERSION = "demo-1"
UTILITIES = "Example Utilities"
OUTFALL = "Test Creek Outfall 001"
SEWER = "Example County Sewer District"

# Invented observations, cycled per matrix and analyte. A trailing "J" enters the value with the
# demonstration J qualifier (below the reporting limit). Units are the test definition's own.
VALUES = {
    "water": {
        "Lead": ["2.4", "3.1", "ND", "5.6", "1.8", "4.2", "0.7J", "2.9"],
        "Copper": ["12.4", "8.6", "15.1", "21.7", "9.9", "11.3", "6.4", "14.8"],
        "Zinc": ["48", "36", "61", "ND", "55", "42", "39", "51"],
    },
    "wastewater": {
        "Lead": ["8.2", "3.6", "12.4", "6.1", "4.8", "9.7"],
        "Copper": ["64.0", "28.5", "91.2", "45.3", "37.9", "70.6"],
        "Zinc": ["210", "96", "305", "148", "122", "187"],
    },
    "soil": {
        "Lead": ["18.5", "42.0", "9.6", "27.3", "15.2"],
        "Copper": ["21.4", "35.8", "14.1", "26.0", "19.7"],
        "Zinc": ["77.0", "120", "64.2", "95.5", "81.3"],
    },
}
# LCS recoveries scatter around 100 % (invented); the QC-failure batch overrides one.
LCS_AQUEOUS = ["19.6", "20.3", "19.8", "20.2", "19.4", "20.6", "19.9", "20.1", "19.5", "20.4"]
LCS_SOIL = ["48.6", "50.9", "49.3", "51.2"]
SPIKE = {"water": "20.0", "wastewater": "20.0", "soil": "50.0"}
# Invented balance and cylinder readings for the solids worksheet: dried residue with its filter
# (g), the filter alone (g) and the volume filtered (mL). The result is worked from them.
SOLIDS = [
    ("0.1183", "0.1058", "300"),
    ("0.1097", "0.1041", "500"),
    ("0.1262", "0.1049", "250"),
]
# Invented balance readings for percent solids: the dish alone, with the soil as received and
# with the dried soil (g). They work out to 81.6, 77.9 and 84.2 percent.
DRYING = [
    ("21.4035", "31.6182", "29.7391"),
    ("20.9126", "30.4410", "28.3352"),
    ("22.1508", "33.0271", "31.3089"),
]
# Invented extract readings for nitrate in soil: the reading in mg/L (or ND), the reporting limit
# in the extract (mg/L), the final volume (mL) and the weight extracted as received (g).
EXTRACTS = [
    ("1.84", "0.05", "50", "5.03"),
    ("ND", "0.05", "50", "5.21"),
]
MDL_SPIKES = [  # (days ago, preparation batch, observed); spiking level 2.00
    (20, "MDL-A", "1.82"),
    (20, "MDL-A", "2.11"),
    (20, "MDL-A", "1.95"),
    (13, "MDL-B", "2.04"),
    (13, "MDL-B", "1.88"),
    (6, "MDL-C", "2.17"),
    (6, "MDL-C", "1.97"),
]


def _rl(definition):
    return format((definition.reporting_limit or Decimal(1)).normalize(), "f")


def _fail(exc):
    messages = exc.messages if isinstance(exc, ValidationError) else [str(exc)]
    if exc.__cause__ is not None:  # for example the missing library behind a PDF render error
        messages.append(f"({exc.__cause__})")
    return CommandError("Full demo seeding stopped; nothing was saved: " + " ".join(messages))


def seed_full_demo(*, stdout, verbosity=1, password):
    """Add the synthetic working week to the demo laboratory (after the basic demo seed).

    `password` is DEMO_PASSWORD, for new portal accounts."""
    pending = not Order.objects.filter(coc_reference__startswith=COC_PREFIX).exists()
    if pending:
        approver = User.objects.get(username="demo_approver")
        if not can_authorize_release(approver):
            raise CommandError(
                "demo_approver does not hold release permission, which --full needs to issue "
                "the demo reports. Nothing was saved."
            )
    for command in ("seed_reporting_demo", "seed_commercial_demo", "seed_laboratory_demo"):
        call_command(command, stdout=stdout, verbosity=verbosity)
    try:
        week = Week()
        week.clients()
        seed_kits(week)
        if pending:
            week.run()
        seed_bench_attention(week)  # its own marker: also added to a demonstration seeded before it
        seed_role_page_attention(week)  # likewise, with its own marker
        seed_delivery_attention(week)  # likewise: on-time delivery and the client's held samples
        seed_performance_history(week)  # likewise: four past months for Laboratory performance
        seed_receipt_copy(week)  # likewise: a partly received portal submission (receipt copy)
        seed_second_client_account(week, password)  # likewise: SEWER_ACCOUNT and its draft
        seed_second_sampler(password)
        seed_invoice(week)
    except (ValidationError, PermissionDenied, ReportRenderError, InvoiceRenderError) as exc:
        raise _fail(exc) from exc
    return pending


def seed_invoice(week):
    # Use a received order from the synthetic week. The upgrade rehearsal uses DEMO-COC-001
    # for its own draft. Keep any invoice lifecycle a demonstration user has already started.
    order = Order.objects.filter(project=week.river, coc_reference=f"{COC_PREFIX}0001").first()
    if order is None or order.invoice_drafts.exists():
        return
    draft = invoices.create_invoice_draft(
        actor=week.manager,
        order_id=order.pk,
        expected_source_state=invoices.source_state(order),
        price_list_id=PriceList.objects.get(name=PRICE_LIST).pk,
    )
    invoices.issue_invoice(
        actor=week.manager,
        draft_id=draft.pk,
        expected_revision=draft.revision,
        proposed_due_date=invoices.proposed_invoice_due_date(draft, timezone.localdate()),
    )


def seed_kits(week):
    """Two bottle types, a kit template for the outfall project and one packed kit, once."""
    from catalog.models import BottleType
    from catalog.services import save_bottle_type
    from receipt.kit_models import KitTemplate
    from receipt.kits import pack_kit, save_kit_template

    if KitTemplate.objects.filter(project=week.outfall).exists():
        return
    admin = User.objects.get(username="demo_admin")
    metals = week.tests("DEMO-METALS-AQ", "water")
    bottles = []
    for code, name, container, preservative, volume, unit, served in (
        (
            "DEMO-HDPE-500-HNO3",
            "500 mL HDPE, nitric acid",
            "Plastic (HDPE)",
            "Nitric acid (HNO3) to pH < 2",
            "500",
            "mL",
            metals,
        ),
        ("DEMO-HDPE-1L", "1 L HDPE, unpreserved", "Plastic (HDPE)", "None", "1", "L", metals[:1]),
    ):
        bottle = BottleType.objects.filter(code=code).first() or BottleType(
            code=code,
            name=name,
            container_type=container,
            preservative=preservative,
            nominal_volume=Decimal(volume),
            volume_unit=unit,
        )
        save_bottle_type(actor=admin, instance=bottle, tests=served, reason="Demo catalog")
        bottles.append(bottle)
    template, _ = save_kit_template(
        actor=week.manager,
        project=week.outfall,
        name="Quarterly metals",
        notes="Synthetic: pack on ice.",
        lines=[
            {"bottle_type": bottles[0], "quantity": 2, "tests": metals},
            {"bottle_type": bottles[1], "quantity": 1, "tests": metals[:1]},
        ],
    )
    pack_kit(actor=week.custodian, template=template, order_reference="DEMO-ORDER-1")


class Week:
    def __init__(self):
        users = {u.username: u for u in User.objects.filter(username__startswith="demo_")}
        try:
            self.custodian = users["demo_custodian"]
            self.analyst = users["demo_analyst"]
            self.reviewer = users["demo_reviewer"]
            self.manager = users["demo_project_manager"]
            self.approver = users["demo_approver"]
        except KeyError as exc:
            raise CommandError(f"Demo account {exc} is missing.") from exc
        self.now = timezone.now()
        self.today = timezone.localdate(self.now)
        self.icp = (
            Equipment.objects.filter(asset_id="DEMO-ICP-01")
            .exclude(status=Equipment.Status.RETIRED)
            .first()
        )
        self._values = {}
        self._lcs = {}
        self._coc = 0

    # ------------------------------------------------------------------ time and catalog

    def at(self, days_ago, hour, minute=0):
        """A wall-clock time in the laboratory zone ``days_ago`` days before today."""
        day = self.today - timedelta(days=days_ago)
        return timezone.make_aware(datetime.combine(day, time(hour, minute)))

    def ago(self, hours=0, minutes=0):
        return self.now - timedelta(hours=hours, minutes=minutes)

    def tests(self, code, matrix):
        found = list(
            TestDefinition.objects.filter(
                method__code=code,
                method__version=VERSION,
                matrix=matrix,
                is_active=True,
                method__is_active=True,
            )
            .select_related("analyte", "method")
            .order_by("analyte__name")
        )
        if not found:
            raise CommandError(f"The demo catalog has no active {code} {matrix} tests.")
        return found

    def value(self, definition):
        key = (definition.matrix, definition.analyte.name)
        if key not in self._values:
            self._values[key] = cycle(VALUES[key[0]].get(key[1], ["5.2"]))
        text = next(self._values[key])
        return (text[:-1], ("J",)) if text.endswith("J") else (text, ())

    def lcs(self, definition):
        key = (definition.matrix, definition.analyte.name)
        if key not in self._lcs:
            self._lcs[key] = cycle(LCS_SOIL if definition.matrix == "soil" else LCS_AQUEOUS)
        return next(self._lcs[key])

    # ------------------------------------------------------------------ clients

    def clients(self):
        """The second client and the extra projects, created once through the services."""
        utilities = Client.objects.get(name=UTILITIES)
        self.outfall = Project.objects.get(client=utilities, name=OUTFALL)
        self.river = self.project(
            utilities,
            "Test Creek Receiving Water",
            number="EX-0002",
            regulatory_program="none",
            program="Synthetic training only",
            site_address="Synthetic Test Creek station RW-2",
            site_state="NY",
            instructions="Synthetic standing instruction: one grab sample per weekday at RW-2.",
        )
        sewer = Client.objects.filter(name=SEWER).first() or receipt.create_client(
            actor=self.manager,
            name=SEWER,
            account_number="EXCSD",
            contact_name="Synthetic Plant Operator",
            email="operations@example.invalid",
            phone="555-0140",
            address_line1="200 Example Avenue",
            city="Exampleville",
            state="NY",
            postal_code="00000",
            billing_contact_name="Synthetic Finance Office",
            billing_email="finance@example.invalid",
            payment_terms="net_45",
            po_required=True,
            report_preferences="PDF report to the plant operator. Synthetic.",
            notes="Synthetic demonstration client.",
        )
        self.plant = self.project(
            sewer,
            "Plant 2 Influent and Effluent",
            number="CSD-P2",
            regulatory_program="pretreatment",
            program="Synthetic training only",
            site_address="Synthetic Plant 2, Example County",
            site_state="NY",
            po_number="PO-DEMO-3100",
            instructions="Synthetic standing instruction: influent is a 24-hour composite.",
        )
        self.beds = self.project(
            sewer,
            "Drying Beds Soil Survey",
            number="CSD-DB",
            regulatory_program="none",
            program="Synthetic training only",
            site_address="Synthetic Plant 2 drying beds",
            site_state="NY",
            po_number="PO-DEMO-3101",
            instructions="Synthetic standing instruction: report soil results on a dry basis.",
        )

    def project(self, client, name, **data):
        existing = Project.objects.filter(client=client, name=name).first()
        if existing:
            return existing
        return receipt.create_project(
            actor=self.manager,
            client=client,
            name=name,
            project_manager=self.manager,
            turnaround_days=10,
            **data,
        )

    # ------------------------------------------------------------------ receipt

    def order(
        self,
        project,
        received_at,
        *,
        priority="standard",
        delivery="lab_courier",
        include_qc_summary=False,
    ):
        self._coc += 1
        days = 3 if priority == "rush" else project.turnaround_days
        due_day = timezone.localdate(received_at) + timedelta(days=days)
        return receipt.create_order(
            actor=self.custodian,
            project=project,
            coc_reference=f"{COC_PREFIX}{self._coc:04d}",
            due_at=timezone.make_aware(datetime.combine(due_day, time(17, 0))),
            priority=priority,
            delivery_method=delivery,
            include_qc_summary=include_qc_summary,
            cooler_count=1,
            instructions="Synthetic shipment for the demonstration laboratory.",
        )

    def receive(
        self,
        order,
        ident,
        tests,
        *,
        source,
        received_at,
        collected_at=None,
        composite_hours=None,
        temperature="4.2",
        disposition="proceed",
        note="",
        discrepancy="",
        location="",
        collector="Example County Field Crew",
        container_preservation=None,
    ):
        matrix = tests[0].matrix
        collected_at = collected_at or received_at - timedelta(hours=2)
        container = {
            "soil": ("Synthetic 8 oz glass jar", "Cool"),
            "water": ("Synthetic 500 mL HDPE", "HNO3 to pH < 2"),
            "wastewater": ("Synthetic 1 L HDPE", "HNO3 to pH < 2"),
        }[matrix]
        sample = receipt.receive_order_sample(
            actor=self.custodian,
            order_id=order.pk,
            expected_revision=Order.objects.values_list("revision", flat=True).get(pk=order.pk),
            tests=tests,
            containers=[
                {
                    "description": container[0],
                    "condition": "Intact",
                    "preservation": container[1]
                    if container_preservation is None
                    else container_preservation,
                }
            ],
            relinquished_by="Example Courier",
            client_sample_id=ident,
            matrix=matrix,
            source_type=source,
            collection_type="composite" if composite_hours else "grab",
            collected_at=collected_at,
            collection_started_at=collected_at - timedelta(hours=composite_hours)
            if composite_hours
            else None,
            collector_name=collector,
            collection_location=location or f"Synthetic sampling point {ident}",
            received_at=received_at,
            cooler_temperature=Decimal(temperature),
            coolant="wet_ice",
            temperature_instrument="Synthetic IR thermometer DEMO-IR-01",
            seal_condition="Intact",
            preservation_check="Synthetic: checked at receipt for demonstration",
            discrepancy=discrepancy,
            disposition=disposition,
            disposition_note=note,
            current_location="Receipt bench",
        )
        return sample

    def store(self, sample):
        """Move a received sample from the receipt bench into cold storage."""
        name = self.custodian.get_full_name() or self.custodian.username
        sample.refresh_from_db(fields=["revision"])
        return receipt.transfer_sample(
            actor=self.custodian,
            sample_id=sample.pk,
            expected_revision=sample.revision,
            to_location="Walk-in cooler 1",
            relinquished_by=name,
            received_by=name,
            occurred_at=sample.received_at + timedelta(minutes=20),
            reason="Synthetic: stored after the receipt check",
        )

    # ------------------------------------------------------------------ analysis

    def qc(self, batch, definitions, at, *, run=None, labels=("MB-1", "LCS-1"), lcs=None):
        """Method blank and LCS for each test of a batch; ``run`` links preparation QC to its
        analytical run. ``lcs`` overrides observed LCS text by analyte name."""
        blank = bench.add_qc_sample(
            actor=self.analyst, batch_id=batch.pk, qc_type="method_blank", label=labels[0]
        )
        spiked = bench.add_qc_sample(
            actor=self.analyst, batch_id=batch.pk, qc_type="lcs", label=labels[1]
        )
        for d in definitions:
            common = dict(
                actor=self.analyst,
                definition_id=d.pk,
                reporting_limit_applied=_rl(d),
                analysis_started_at=at,
                analysis_batch_id=run.pk if run else None,
            )
            bench.record_qc_measurement(qc_sample_id=blank.pk, observed_text="ND", **common)
            bench.record_qc_measurement(
                qc_sample_id=spiked.pk,
                observed_text=(lcs or {}).get(d.analyte.name) or self.lcs(d),
                spike_value=SPIKE[d.matrix],
                **common,
            )

    def entry(self, rt, at, stage, **extra):
        """Take one requested test to ``stage``: awaiting, entered, submitted, returned or
        approved. The analyst enters and submits; the reviewer, a different person, decides."""
        if stage == "awaiting":
            return None
        if "readings" in extra or "bottle_data" in extra:
            text, qualifiers = "", ()  # a calculated test: the service works the result
        else:
            text, qualifiers = extra.pop("value", None) or self.value(rt.definition)
        revision = bench.enter_result(
            actor=self.analyst,
            result_id=Result.objects.get(requested_test=rt).pk,
            supplied_text=text,
            # A calculation that works out the limit itself takes none: pass limit="".
            reporting_limit_applied=extra.pop("limit", _rl(rt.definition)),
            dilution_factor="1",
            analysis_started_at=at,
            qualifier_codes=qualifiers,
            **extra,
        )
        if stage == "entered":
            return revision
        bench.submit_result(actor=self.analyst, revision_id=revision.pk)
        if stage == "returned":
            bench.return_result(
                actor=self.reviewer,
                revision_id=revision.pk,
                reason="Synthetic: confirm the dilution against the instrument run log.",
            )
        elif stage == "approved":
            bench.approve_result(
                actor=self.reviewer, revision_id=revision.pk, note="Synthetic demonstration review."
            )
        return revision

    def requested(self, samples, method):
        return list(
            RequestedTest.objects.filter(sample__in=samples, definition__method=method)
            .select_related("definition__analyte", "definition__method", "sample")
            .order_by("sample__received_at", "sample__lab_id", "definition__analyte__name")
        )

    def batch(
        self, samples, code, matrix, *, prepared_at, analysed_at, stage, stages=None, lcs=None
    ):
        """One aqueous analytical batch: tests, method blank and LCS, results to ``stage``
        (``stages`` overrides it by client sample ID). Finished batches are closed."""
        method = Method.objects.get(code=code, version=VERSION)
        batch = bench.create_batch(
            actor=self.analyst,
            method=method,
            matrix=matrix,
            prepared_at=prepared_at,
            equipment=self.icp,
            notes="Synthetic demonstration batch.",
        )
        tests = self.requested(samples, method)
        bench.add_tests_to_batch(
            actor=self.analyst, batch_id=batch.pk, requested_test_ids=[rt.pk for rt in tests]
        )
        definitions = list({rt.definition_id: rt.definition for rt in tests}.values())
        self.qc(batch, definitions, analysed_at, lcs=lcs)
        stages = stages or {}
        for rt in tests:
            self.entry(rt, analysed_at, stages.get(rt.sample.client_sample_id, stage))
        if not stages and stage != "awaiting":
            bench.close_batch(actor=self.analyst, batch_id=batch.pk)
        return batch

    def solids_batch(self, samples, *, analysed_at, stages):
        """Suspended solids by weight: each result is worked from its balance and volume
        readings by the demo calculation rule. Method blank and a laboratory duplicate; the
        batch stays open because one test still awaits its weights."""
        method = Method.objects.get(code="DEMO-TSS-AQ", version=VERSION)
        batch = bench.create_batch(
            actor=self.analyst,
            method=method,
            matrix="wastewater",
            notes="Synthetic demonstration batch. Results are calculated from the readings.",
        )
        tests = self.requested(samples, method)
        bench.add_tests_to_batch(
            actor=self.analyst, batch_id=batch.pk, requested_test_ids=[rt.pk for rt in tests]
        )
        definition = tests[0].definition
        common = dict(
            actor=self.analyst,
            definition_id=definition.pk,
            reporting_limit_applied=_rl(definition),
            analysis_started_at=analysed_at,
        )
        blank = bench.add_qc_sample(
            actor=self.analyst, batch_id=batch.pk, qc_type="method_blank", label="MB-1"
        )
        bench.record_qc_measurement(qc_sample_id=blank.pk, observed_text="ND", **common)
        duplicate = bench.add_qc_sample(
            actor=self.analyst,
            batch_id=batch.pk,
            qc_type="lab_duplicate",
            label="DUP-1",
            parent_sample=tests[0].sample,
        )
        bench.record_qc_measurement(
            qc_sample_id=duplicate.pk, observed_text="43", reference_value="42", **common
        )
        for rt, weights in zip(tests, cycle(SOLIDS), strict=False):
            gross, tare, volume = weights
            self.entry(
                rt,
                analysed_at,
                stages.get(rt.sample.client_sample_id, "awaiting"),
                readings={"gross": gross, "tare": tare, "volume": volume},
            )
        return batch

    def dry_weight_batches(self, samples, *, weighed_at, analysed_at):
        """Percent solids worked from three weights, then nitrate in the extract taken back
        to the soil on a dry-weight basis with that percent solids. Two percent solids results
        are reviewed before they are used; the third is entered, so its nitrate still waits.
        Both batches stay open."""
        solids_method = Method.objects.get(code="DEMO-SOLIDS-SOIL", version=VERSION)
        drying = bench.create_batch(
            actor=self.analyst,
            method=solids_method,
            matrix="soil",
            notes="Synthetic demonstration batch. Results are calculated from the weights.",
        )
        weighed = self.requested(samples, solids_method)
        bench.add_tests_to_batch(
            actor=self.analyst, batch_id=drying.pk, requested_test_ids=[rt.pk for rt in weighed]
        )
        solids = {}
        for rt, (tare, wet, dry), stage in zip(
            weighed, DRYING, ("approved", "approved", "entered"), strict=True
        ):
            solids[rt.sample_id] = self.entry(
                rt,
                weighed_at,
                stage,
                readings={"tare": tare, "wet": wet, "dry": dry},
                result_basis="wet",
            )
        nitrate_method = Method.objects.get(code="DEMO-NITRATE-SOIL", version=VERSION)
        run = bench.create_batch(
            actor=self.analyst,
            method=nitrate_method,
            matrix="soil",
            notes="Synthetic demonstration batch. Results are calculated from the extract "
            "readings and each sample's percent solids.",
        )
        extracted = self.requested(samples, nitrate_method)
        bench.add_tests_to_batch(
            actor=self.analyst, batch_id=run.pk, requested_test_ids=[rt.pk for rt in extracted]
        )
        self.qc(run, [extracted[0].definition], analysed_at)
        for rt, (reading, limit, volume, weight), stage in zip(
            extracted, EXTRACTS, ("submitted", "entered"), strict=False
        ):
            percent = solids[rt.sample_id]
            self.entry(
                rt,
                analysed_at,
                stage,
                readings={
                    "reading": reading,
                    "base_limit": limit,
                    "final_volume": volume,
                    "weight": weight,
                },
                limit="",
                result_basis="dry",
                percent_solids=percent.supplied_text,
                solids_reference=f"{rt.sample.lab_id} percent solids, batch {drying.number}",
            )
        return drying, run

    def soil_batch(self, samples, *, prepared_at, completed_at, analysed_at):
        """Independent digestion, then analysis with blank, LCS and matrix spike; dry-basis
        results with their percent-solids source, approved by the reviewer."""
        method = Method.objects.get(code="DEMO-METALS-SOIL", version=VERSION)
        tests = self.requested(samples, method)
        definitions = list({rt.definition_id: rt.definition for rt in tests}.values())
        run = bench.create_batch(
            actor=self.analyst,
            method=method,
            matrix="soil",
            equipment=self.icp,
            notes="Synthetic demonstration batch.",
        )
        bench.add_tests_to_batch(
            actor=self.analyst, batch_id=run.pk, requested_test_ids=[rt.pk for rt in tests]
        )
        prep_method = (
            PreparationRequirement.objects.filter(definition=definitions[0], is_active=True)
            .select_related("method")
            .get()
            .method
        )
        prep = bench.create_batch(
            actor=self.analyst,
            kind="preparation",
            method=prep_method,
            matrix="soil",
            prepared_at=prepared_at,
            completed_at=completed_at,
            notes="Synthetic demonstration digestion.",
        )
        aliquots = {
            sample.pk: preparation.add_prepared_aliquot(
                actor=self.analyst,
                batch_id=prep.pk,
                sample_id=sample.pk,
                requested_test_ids=[rt.pk for rt in tests if rt.sample_id == sample.pk],
                label=f"DIG-{sample.client_sample_id}",
            )
            for sample in samples
        }
        values = {rt.pk: self.value(rt.definition) for rt in tests}
        self.qc(run, definitions, analysed_at)
        spike = bench.add_qc_sample(
            actor=self.analyst,
            batch_id=run.pk,
            qc_type="matrix_spike",
            label="MS-1",
            parent_sample=samples[0],
        )
        for rt in tests:
            if rt.sample_id != samples[0].pk:
                continue
            native = Decimal(values[rt.pk][0])
            bench.record_qc_measurement(
                actor=self.analyst,
                qc_sample_id=spike.pk,
                definition_id=rt.definition_id,
                observed_text=format(native + Decimal("48.0"), "f"),
                reporting_limit_applied=_rl(rt.definition),
                analysis_started_at=analysed_at,
                spike_value=SPIKE["soil"],
                native_value=format(native, "f"),
            )
        self.qc(prep, definitions, analysed_at, run=run, labels=("PMB-1", "PLCS-1"))
        solids = dict(zip((s.pk for s in samples), cycle(["81.6", "77.9", "84.2"]), strict=False))
        for rt in tests:
            self.entry(
                rt,
                analysed_at,
                "approved",
                value=values[rt.pk],
                prepared_aliquot_id=aliquots[rt.sample_id].pk,
                result_basis="dry",
                percent_solids=solids[rt.sample_id],
                solids_reference="Synthetic percent-solids worksheet DEMO-PS-01",
            )
        for batch in (prep, run):
            bench.close_batch(actor=self.analyst, batch_id=batch.pk)
        return run, prep

    # ------------------------------------------------------------------ reports

    def release(self, report, reason=""):
        report = Report.objects.get(pk=report.pk)
        fingerprint = assemble(report, actor=self.approver).fingerprint
        return release_report(
            actor=self.approver,
            report_id=report.pk,
            expected_fingerprint=fingerprint,
            reason=reason,
        )

    def report(self, project, title, samples):
        return create_report(
            actor=self.manager,
            project=project,
            title=title,
            samples=samples,
            narrative="Synthetic demonstration report. Values are invented.",
        )

    def correct(self, sample, analyte, text):
        """A reasoned correction of an approved result, reviewed by someone else."""
        old = (
            ResultRevision.objects.filter(
                result__requested_test__sample=sample,
                analyte_name=analyte,
                status=ResultRevision.Status.APPROVED,
            )
            .order_by("-number")
            .first()
        )
        if text == old.supplied_text:
            text = format(Decimal(text) + 2, "f")
        new = bench.enter_result(
            actor=self.analyst,
            result_id=old.result_id,
            supplied_text=text,
            reporting_limit_applied=format(old.reporting_limit_applied, "f"),
            dilution_factor="1",
            analysis_started_at=old.analysis_started_at,
            reason="Synthetic correction: transcription error found against the run log.",
        )
        bench.submit_result(actor=self.analyst, revision_id=new.pk)
        bench.approve_result(
            actor=self.reviewer, revision_id=new.pk, note="Synthetic re-review of the correction."
        )
        return new

    # ------------------------------------------------------------------ the week

    def history_days(self, count=16):
        """The ``count`` most recent weekdays between 8 and 40 days ago, oldest first."""
        days = [n for n in range(8, 41) if (self.today - timedelta(days=n)).weekday() < 5][:count]
        return sorted(days, reverse=True)

    def run(self):
        water = self.tests("DEMO-METALS-AQ", "water")
        wastewater = self.tests("DEMO-METALS-AQ", "wastewater")
        soil = self.tests("DEMO-METALS-SOIL", "soil")
        tss = self.tests("DEMO-TSS-AQ", "wastewater")
        bod = self.tests("DEMO-BOD-AQ", "wastewater")

        # Receiving water: one grab per weekday over the past weeks, each analysed the same day.
        # Their LCS recoveries are the control-chart history; the month is one released report.
        river = []
        for n, days in enumerate(self.history_days(), 1):
            order = self.order(self.river, self.at(days, 9, 30))
            sample = self.receive(
                order,
                f"RW2-{n:03d}",
                water,
                source="surface_water",
                received_at=self.at(days, 9, 30),
                collector="Example Collector",
                location="Synthetic Test Creek station RW-2",
            )
            self.store(sample)
            self.batch(
                [sample],
                "DEMO-METALS-AQ",
                "water",
                prepared_at=self.at(days, 11),
                analysed_at=self.at(days, 14),
                stage="approved",
            )
            river.append(sample)

        def outfall(days, idents, *, include_qc_summary=False, **batch):
            order = self.order(
                self.outfall, self.at(days, 10), include_qc_summary=include_qc_summary
            )
            samples = []
            for minute, ident in enumerate(idents):
                samples.append(
                    self.receive(
                        order,
                        ident,
                        water,
                        source="surface_water",
                        received_at=self.at(days, 10, minute * 5),
                        collector="Example Collector",
                        location="Synthetic Test Creek outfall 001",
                    )
                )
                self.store(samples[-1])
            self.batch(
                samples,
                "DEMO-METALS-AQ",
                "water",
                prepared_at=self.at(days, 12),
                analysed_at=self.at(days, 15),
                **batch,
            )
            return samples

        weekly = outfall(
            7, ["OF001-W01", "OF001-W02", "OF001-W03"], include_qc_summary=True, stage="approved"
        )

        # Plant 2 wastewater, reviewed and waiting for its report.
        order = self.order(self.plant, self.at(5, 9))
        plant_done = [
            self.receive(
                order,
                ident,
                wastewater,
                source=source,
                received_at=self.at(5, 9, minute),
                composite_hours=24 if source == "influent" else None,
                location=f"Synthetic Plant 2 {source}",
            )
            for minute, (ident, source) in enumerate(
                [("P2-INF-101", "influent"), ("P2-EFF-101", "effluent"), ("P2-EFF-102", "effluent")]
            )
        ]
        for sample in plant_done:
            self.store(sample)
        self.batch(
            plant_done,
            "DEMO-METALS-AQ",
            "wastewater",
            prepared_at=self.at(5, 11),
            analysed_at=self.at(5, 14),
            stage="approved",
        )

        outfall(4, ["OF001-W04", "OF001-W05", "OF001-W06"], stage="approved")

        # Drying-bed soils: digested, analysed and reviewed on a dry basis.
        order = self.order(self.beds, self.at(3, 10))
        beds = [
            self.receive(
                order,
                f"DB-S{n:02d}",
                soil,
                source="sludge" if n == 3 else "soil",
                received_at=self.at(3, 10, n),
                location=f"Synthetic drying bed {n}",
            )
            for n in (1, 2, 3)
        ]
        for sample in beds:
            self.store(sample)
        self.soil_batch(
            beds,
            prepared_at=self.at(3, 13),
            completed_at=self.at(3, 15),
            analysed_at=self.at(2, 10),
        )

        # Outfall batch with a failed LCS for lead: submitted, needs a QC disposition.
        outfall(2, ["OF001-W07", "OF001-W08", "OF001-W09"], stage="submitted", lcs={"Lead": "26.0"})
        # Outfall batch with passing QC, submitted and awaiting technical review.
        outfall(1, ["OF001-W10", "OF001-W11", "OF001-W12", "OF001-W13"], stage="submitted")

        # Plant 2 samples from yesterday: in analysis today (entered, returned, awaiting entry).
        order = self.order(self.plant, self.at(1, 14), priority="rush")
        bench_today = [
            self.receive(
                order,
                ident,
                [*wastewater, *tss],
                source=source,
                received_at=self.at(1, 14, minute),
                composite_hours=24 if source == "influent" else None,
                location=f"Synthetic Plant 2 {source}",
            )
            for minute, (ident, source) in enumerate(
                [
                    ("P2-INF-102", "influent"),
                    ("P2-EFF-103", "effluent"),
                    ("P2-EFF-104", "effluent"),
                    ("P2-EFF-105", "effluent"),
                ]
            )
        ]
        for sample in bench_today:
            self.store(sample)
        self.batch(
            bench_today,
            "DEMO-METALS-AQ",
            "wastewater",
            prepared_at=self.at(1, 16),
            analysed_at=self.ago(hours=2),
            stage="awaiting",
            stages={"P2-INF-102": "returned", "P2-EFF-103": "entered", "P2-EFF-104": "entered"},
        )
        # Their suspended solids, worked from the weights: two awaiting review, one entered and
        # one still to weigh.
        self.solids_batch(
            bench_today,
            analysed_at=self.ago(hours=1),
            stages={"P2-INF-102": "submitted", "P2-EFF-103": "submitted", "P2-EFF-104": "entered"},
        )
        self.receive(
            order,
            "P2-EFF-106",
            wastewater,
            source="effluent",
            received_at=self.at(1, 14, 10),
            location="Synthetic Plant 2 effluent",
            discrepancy="Synthetic: container arrived cracked with less than half its volume.",
            disposition="reject",
            note="Synthetic: insufficient volume for the tests; client asked to resample.",
        )

        # Just received today: still on the receipt bench, not yet in a batch.
        order = self.order(self.plant, self.ago(hours=3))
        for minute, (ident, source, extra) in enumerate(
            [
                ("P2-INF-103", "influent", bod),
                ("P2-EFF-107", "effluent", bod),
                ("P2-EFF-108", "effluent", []),
                ("P2-EFF-109", "effluent", []),
            ]
        ):
            self.receive(
                order,
                ident,
                [*wastewater, *tss, *extra],
                source=source,
                received_at=self.ago(hours=3, minutes=-minute * 4),
                composite_hours=24 if source == "influent" else None,
                location=f"Synthetic Plant 2 {source}",
            )
        self.receive(
            order,
            "P2-EFF-110",
            [*wastewater, *tss],
            source="effluent",
            received_at=self.ago(hours=2, minutes=40),
            location="Synthetic Plant 2 effluent",
            discrepancy="Synthetic: bottle label reads P2-EFF-01, the chain of custody P2-EFF-110.",
            disposition="hold",
            note="Synthetic: on hold until the client confirms the sample identity.",
        )
        order = self.order(self.beds, self.ago(hours=1, minutes=30), delivery="client")
        for n in (4, 5):
            self.receive(
                order,
                f"DB-S{n:02d}",
                soil,
                source="soil",
                received_at=self.ago(hours=1, minutes=30 - n),
                location=f"Synthetic drying bed {n}",
            )

        self.mdl_study(water)

        # Reports: the receiving-water month (released), the outfall week (released, then
        # amended after a reviewed correction) and a draft for Plant 2.
        month = self.report(self.river, "Test Creek receiving water, monthly summary", river)
        self.release(month)
        week = self.report(self.outfall, "Outfall 001 weekly monitoring", weekly)
        self.release(week)
        self.correct(weekly[0], "Zinc", "46")
        self.release(
            week,
            reason="Synthetic amendment: corrected zinc result for OF001-W01 after a "
            "transcription check.",
        )
        self.report(self.plant, "Plant 2 metals, week summary", plant_done)

        # Drying-bed soils for nitrate, last so the numbers of the work above stay as they were:
        # percent solids by weight, then nitrate worked from the extract to a dry-weight result.
        solids = self.tests("DEMO-SOLIDS-SOIL", "soil")
        nitrate = self.tests("DEMO-NITRATE-SOIL", "soil")
        order = self.order(self.beds, self.at(2, 11))
        cores = [
            self.receive(
                order,
                f"DB-N{n:02d}",
                [*solids, *nitrate],
                source="soil",
                received_at=self.at(2, 11, n),
                location=f"Synthetic drying bed {n}",
            )
            for n in (1, 2, 3)
        ]
        for sample in cores:
            self.store(sample)
        self.dry_weight_batches(cores, weighed_at=self.at(1, 9), analysed_at=self.at(1, 14))
        self.titration_batches()
        self.bod_batch()

    def bod_batch(self):
        """Invented BOD bottles: one recorded worksheet and one sample ready for entry."""
        definitions = self.tests("DEMO-BOD-AQ", "water")
        order = self.order(self.river, self.at(1, 9))
        samples = [
            self.receive(
                order,
                f"BOD-{n:02d}",
                definitions,
                source="surface_water",
                received_at=self.at(1, 9, n),
                location=f"Synthetic BOD sampling point {n}",
                container_preservation="Cool; no chemical preservative (synthetic)",
            )
            for n in (1, 2)
        ]
        batch = bench.create_batch(
            actor=self.analyst,
            method=definitions[0].method,
            matrix="water",
            notes="Synthetic BOD demonstration: invented readings and seed corrections. "
            "No automatic assessment of incubation or QC. Second sample ready for entry.",
        )
        requested = self.requested(samples, definitions[0].method)
        bench.add_tests_to_batch(
            actor=self.analyst,
            batch_id=batch.pk,
            requested_test_ids=[rt.pk for rt in requested],
        )
        self.entry(requested[0], self.at(1, 11), "entered", bottle_data=BOD_BOTTLES)

    def titration_batches(self):
        """Separate invented portions for each titration, with one worksheet and one open row.

        Normal and low alkalinity are separate tests, never an inferred choice from a value.
        These samples have no chemical preservative; do not reuse the metals' acidified bottle.
        """
        order = self.order(self.river, self.at(1, 9))
        for prefix, code, readings in (
            (
                "ALK",
                "DEMO-ALKALINITY-AQ",
                {
                    "initial": "0.20",
                    "final": "12.70",
                    "sample_volume": "100.0",
                    "normality": "0.0200",
                    "final_ph": "4.50",
                },
            ),
            (
                "LOW",
                "DEMO-LOW-ALK-AQ",
                {
                    "initial": "0.20",
                    "first_endpoint": "1.50",
                    "final": "1.70",
                    "sample_volume": "200.0",
                    "normality": "0.0200",
                    "first_ph": "4.60",
                    "final_ph": "4.30",
                },
            ),
            (
                "HARD",
                "DEMO-HARDNESS-AQ",
                {
                    "initial": "0.10",
                    "final": "8.60",
                    "sample_volume": "25.0",
                    "normality": "0.0200",
                },
            ),
        ):
            definitions = self.tests(code, "water")
            samples = [
                self.receive(
                    order,
                    f"TT-{prefix}-{n:02d}",
                    definitions,
                    source="surface_water",
                    received_at=self.at(1, 9, n),
                    location=f"Synthetic titration sampling point {prefix}-{n}",
                    container_preservation="Cool; no chemical preservative (synthetic)",
                )
                for n in (1, 2)
            ]
            batch = bench.create_batch(
                actor=self.analyst,
                method=definitions[0].method,
                matrix="water",
                notes="Synthetic titration demonstration. Readings and titrant strength are "
                "invented. The second sample is ready for entry.",
            )
            requested = self.requested(samples, definitions[0].method)
            bench.add_tests_to_batch(
                actor=self.analyst,
                batch_id=batch.pk,
                requested_test_ids=[rt.pk for rt in requested],
            )
            self.qc(batch, definitions, self.at(1, 11))
            self.entry(requested[0], self.at(1, 11), "approved", readings=readings)

    def mdl_study(self, water):
        """An initial MDL study for lead in water: seven spikes over three preparation batches
        and the routine method blanks, calculated and waiting for an independent review."""
        lead = next(d for d in water if d.analyte.name == "Lead")
        study = mdl_services.create_study(
            actor=self.analyst,
            definition=lead,
            kind="initial",
            spiking_level="2.00",
            instrument_note="DEMO-ICP-01 (synthetic)",
            notes="Synthetic demonstration study. Values are invented.",
        )
        for n, (days, label, text) in enumerate(MDL_SPIKES, 1):
            mdl_services.add_observation(
                actor=self.analyst,
                study_id=study.pk,
                kind="spike",
                supplied_text=text,
                prepared_at=self.at(days, 9),
                analyzed_at=self.at(days, 13, n),
                batch_label=label,
                preparation_label=f"{label}-S{n}",
                spike_level="2.00",
                qualitative_ok=True,
            )
        mdl_services.import_blanks(
            actor=self.analyst,
            study_id=study.pk,
            start=self.today - timedelta(days=60),
            end=self.today,
        )
        mdl_services.calculate(actor=self.analyst, study_id=study.pk)
        return study


# ---------------------------------------------------------------------------------- bench attention
# Work that gives the demo analyst's Bench page something in every queue: tests whose holding
# time is expired or running out (with their orders overdue, due today and without a delivery
# target), and one open analytical and one open preparation batch with a failing control sample
# that has no disposition. Its own function, marker and block, independent of the working week.


def seed_bench_attention(week):
    """Add the Bench attention work once (recognised by its chain-of-custody prefix)."""
    if Order.objects.filter(coc_reference__startswith=BENCH_PREFIX).exists():
        return False
    number = 0

    def order(project, due_at):
        nonlocal number
        number += 1
        return receipt.create_order(
            actor=week.custodian,
            project=project,
            coc_reference=f"{BENCH_PREFIX}{number:02d}",
            due_at=due_at,
            priority="standard",
            delivery_method="lab_courier",
            cooler_count=1,
            instructions="Synthetic shipment for the demonstration laboratory.",
        )

    def lab_time(days_from_today, hour, minute=0):
        day = week.today + timedelta(days=days_from_today)
        return timezone.make_aware(datetime.combine(day, time(hour, minute)))

    # Holding time: a nutrients test must be analysed within two days of collection (the demo
    # rule warns six hours ahead). Collected 50, 46 and 44 hours ago: one expired, two at risk.
    # Their orders are overdue, due later today and without a delivery target.
    nutrients = week.tests("DEMO-NUTRIENTS-AQ", "wastewater")
    for ident, hours, due_at in (
        ("P2-HOLD-201", 50, lab_time(-1, 17)),
        ("P2-HOLD-202", 46, lab_time(0, 23, 59)),
        ("P2-HOLD-203", 44, None),
    ):
        week.receive(
            order(week.plant, due_at),
            ident,
            nutrients,
            source="effluent",
            received_at=week.ago(hours=hours - 40),
            collected_at=week.ago(hours=hours),
            location="Synthetic Plant 2 effluent",
        )

    # An open analytical batch whose copper LCS is outside its limits and has no disposition (the
    # lead control chart keeps its single point outside the limits).
    water = week.tests("DEMO-METALS-AQ", "water")
    samples = [
        week.receive(
            order(week.outfall, lab_time(5, 17)),
            ident,
            water,
            source="surface_water",
            received_at=week.ago(hours=6),
            collector="Example Collector",
            location="Synthetic Test Creek outfall 001",
        )
        for ident in ("OF001-W14", "OF001-W15")
    ]
    for sample in samples:
        week.store(sample)
    week.batch(
        samples,
        "DEMO-METALS-AQ",
        "water",
        prepared_at=week.ago(hours=5),
        analysed_at=week.ago(hours=4),
        stage="entered",
        stages={sample.client_sample_id: "entered" for sample in samples},
        lcs={"Copper": "26.0"},
    )

    # An open preparation batch whose copper LCS is outside its preparation limits, with no
    # disposition: the digestion is recorded and the analytical run it will feed is still open.
    soil = week.tests("DEMO-METALS-SOIL", "soil")
    sample = week.receive(
        order(week.beds, lab_time(7, 17)),
        "DB-S06",
        soil,
        source="soil",
        received_at=week.ago(hours=6),
        location="Synthetic drying bed 6",
    )
    week.store(sample)
    method = Method.objects.get(code="DEMO-METALS-SOIL", version=VERSION)
    tests = week.requested([sample], method)
    run = bench.create_batch(
        actor=week.analyst,
        method=method,
        matrix="soil",
        equipment=week.icp,
        notes="Synthetic demonstration batch.",
    )
    bench.add_tests_to_batch(
        actor=week.analyst, batch_id=run.pk, requested_test_ids=[rt.pk for rt in tests]
    )
    prep_method = (
        PreparationRequirement.objects.filter(definition=tests[0].definition, is_active=True)
        .select_related("method")
        .get()
        .method
    )
    prep = bench.create_batch(
        actor=week.analyst,
        kind="preparation",
        method=prep_method,
        matrix="soil",
        prepared_at=week.ago(hours=5),
        completed_at=week.ago(hours=4),
        notes="Synthetic demonstration digestion.",
    )
    preparation.add_prepared_aliquot(
        actor=week.analyst,
        batch_id=prep.pk,
        sample_id=sample.pk,
        requested_test_ids=[rt.pk for rt in tests],
        label=f"DIG-{sample.client_sample_id}",
    )
    definitions = list({rt.definition_id: rt.definition for rt in tests}.values())
    week.qc(
        prep,
        definitions,
        week.ago(hours=3),
        run=run,
        labels=("PMB-2", "PLCS-2"),
        lcs={"Copper": "70.0"},
    )
    return True


# ------------------------------------------------------- receipt, review and release attention
# Work that gives the Receipt, Review and Release dashboard pages something in every section:
# accepted shipments expected late, today and without a date, a retained sample past its date,
# batches awaiting review whose orders are overdue and due today, an external result awaiting
# review, an MDL adopted more than thirteen months ago, and reports (ready with an overdue, a due
# today and an undated target for a client on account hold, changed after issue, and with an
# unapproved test). Its own function, marker and block, independent of the working week.

ROLE_PREFIX = "SYN-ROLE-"  # marks this work; present means already seeded
ROLE_NAMESPACE = uuid.UUID("0c1d6b0e-7a3f-4c53-9f4e-2d3a5b6c7d81")
METALS_WORKS = "Example Metals Works"
METALS_OUTFALL = "Metals Works Outfall"


class _Clock:
    """The application clock set back, so a calculation made and reviewed long ago carries its
    own old times. Demonstration seeding only."""

    def __init__(self, at):
        self.at = at

    def __enter__(self):
        self.real = timezone.now
        timezone.now = lambda: self.at
        return self

    def __exit__(self, *exc):
        timezone.now = self.real


def seed_role_page_attention(week):
    """Add the Receipt, Review and Release attention work once (its own chain-of-custody prefix)."""
    if Order.objects.filter(coc_reference__startswith=ROLE_PREFIX).exists():
        return False
    number = 0

    def order(project, due_at):
        nonlocal number
        number += 1
        return receipt.create_order(
            actor=week.custodian,
            project=project,
            coc_reference=f"{ROLE_PREFIX}{number:02d}",
            due_at=due_at,
            priority="standard",
            delivery_method="lab_courier",
            cooler_count=1,
            instructions="Synthetic shipment for the demonstration laboratory.",
        )

    water = week.tests("DEMO-METALS-AQ", "water")
    works = Client.objects.filter(name=METALS_WORKS).first() or receipt.create_client(
        actor=week.manager,
        name=METALS_WORKS,
        account_number="EXMW",
        contact_name="Synthetic Contact",
        email="office@example.invalid",
        phone="555-0150",
        account_hold=True,
        account_hold_note="Synthetic hold note: invoice paperwork pending.",
        notes="Synthetic demonstration client on account hold.",
    )
    project = week.project(
        works,
        METALS_OUTFALL,
        number="EX-MW1",
        regulatory_program="none",
        program="Synthetic training only",
        site_address="Synthetic Metals Works outfall",
        site_state="NY",
    )

    def samples(idents, due_ats, *, hours_ago=5):
        found = []
        for ident, due_at in zip(idents, due_ats, strict=True):
            found.append(
                week.receive(
                    order(project, due_at),
                    ident,
                    water,
                    source="surface_water",
                    received_at=week.ago(hours=hours_ago),
                    collector="Example Collector",
                    location="Synthetic Metals Works outfall",
                )
            )
            week.store(found[-1])
        return found

    # Release: four approved samples (due yesterday, due tonight, no target, a later target), one
    # sample still waiting for its result. The first three are in ready drafts, the fourth in a
    # report that is released and then corrected, the last in a draft with an unapproved test.
    overdue, tonight, undated, later = samples(
        ["MW-001", "MW-002", "MW-003", "MW-004"],
        [week.at(1, 17), week.at(0, 23, 59), None, week.at(-9, 17)],
    )
    (waiting,) = samples(["MW-005"], [week.at(-9, 17)], hours_ago=4)
    week.batch(
        [overdue, tonight, undated, later],
        "DEMO-METALS-AQ",
        "water",
        prepared_at=week.ago(hours=4),
        analysed_at=week.ago(hours=3),
        stage="approved",
    )
    for sample in (overdue, tonight, undated):
        week.report(project, f"Metals Works {sample.client_sample_id}, draft", [sample])
    changed = week.report(project, "Metals Works MW-004, issued", [later])
    week.release(changed)
    week.correct(later, "Lead", "3.7")
    week.report(project, "Metals Works MW-005, in progress", [waiting])

    # Review: two submitted batches whose orders are overdue and due today.
    late_review, today_review = samples(
        ["MW-006", "MW-007"], [week.at(1, 16), week.at(0, 23, 58)], hours_ago=6
    )
    week.batch(
        [late_review, today_review],
        "DEMO-METALS-AQ",
        "water",
        prepared_at=week.ago(hours=5),
        analysed_at=week.ago(hours=4),
        stage="submitted",
    )

    # Review: an external laboratory's result waiting for a reviewer other than who entered it.
    (sent,) = samples(["MW-008"], [week.at(-9, 17)], hours_ago=30)
    sent.refresh_from_db()
    dispatched = dispatch_subcontract(
        actor=week.custodian,
        requested_test_id=sent.requested_tests.first().pk,
        expected_sample_revision=sent.revision,
        container_ids=list(sent.containers.values_list("pk", flat=True)),
        external_lab="Synthetic External Laboratory",
        external_reference="SYN-EXT-ROLE-01",
        external_sample_id="SYN-EXT-S-01",
        dispatched_at=week.ago(hours=24),
        handed_to="Synthetic courier",
        reason="Laboratory selected external testing",
    )
    enter_external_result(
        actor=week.analyst,
        subcontract_id=dispatched.pk,
        expected_revision=dispatched.revision,
        observed_text="0.0123400",
        reporting_limit="0.001000",
        dilution="1.000",
        unit=sent.requested_tests.first().definition.unit,
        external_method="SYNTHETIC-METHOD version 2",
        external_analyst="Synthetic external chemist",
        analyzed_at=week.ago(hours=2),
        qualifier_text="",
        external_report_reference="SYN-EXT-REPORT-01",
        source_pdf=b"%PDF-1.7\nSynthetic external report\n%%EOF\n",
        reason="",
    )

    # Review: copper MDL adopted fourteen months ago, so past thirteen months.
    copper = next(d for d in water if d.analyte.name == "Copper")
    then = week.now - timedelta(days=425)
    with _Clock(then):
        study = mdl_services.create_study(
            actor=week.analyst,
            definition=copper,
            kind="initial",
            spiking_level="2.00",
            instrument_note="DEMO-ICP-01 (synthetic)",
            notes="Synthetic demonstration study. Values are invented.",
        )
        for n, (days, label, text) in enumerate(MDL_SPIKES, 1):
            at = then - timedelta(days=days)
            mdl_services.add_observation(
                actor=week.analyst,
                study_id=study.pk,
                kind="spike",
                supplied_text=text,
                prepared_at=at - timedelta(hours=4),
                analyzed_at=at,
                batch_label=label,
                preparation_label=f"{label}-S{n}",
                spike_level="2.00",
                qualitative_ok=True,
            )
        for n in range(1, 8):
            at = then - timedelta(days=n * 3)
            mdl_services.add_observation(
                actor=week.analyst,
                study_id=study.pk,
                kind="blank",
                supplied_text="ND" if n % 2 else "0.04",
                prepared_at=at - timedelta(hours=4),
                analyzed_at=at,
                batch_label=f"MDL-BL-{n}",
                preparation_label=f"MDL-BL-{n}-B",
            )
        calculation = mdl_services.calculate(actor=week.analyst, study_id=study.pk)
        if calculation.status == "calculated":
            mdl_services.review_calculation(
                actor=week.reviewer,
                calculation_id=calculation.pk,
                decision="adopted",
                note="Synthetic review.",
            )

    # Receipt: accepted shipments expected late, today and without a date; one sample past its
    # retention date.
    client_user = User.objects.get(username="demo_client")
    project_client = Project.objects.get(client=client_user.client, name=OUTFALL)
    for name, arrival in (
        ("late", week.today - timedelta(days=2)),
        ("today", week.today),
        ("undated", None),
    ):
        submitted = submissions.create_submission(
            actor=client_user,
            token=uuid.uuid5(ROLE_NAMESPACE, name),
            project=project_client,
            coc_reference=f"{ROLE_PREFIX}SHIP-{name.upper()}",
            expected_arrival=arrival,
            carrier="Synthetic courier",
            cooler_count=1,
            contact_name="Synthetic Contact",
            contact_phone="555-0100",
            special_instructions="Synthetic demonstration shipment.",
        )
        submissions.save_sample(
            actor=client_user,
            submission_id=submitted.pk,
            expected_revision=Submission.objects.get(pk=submitted.pk).revision,
            tests=water[:2],
            containers=[
                {"description": "250 mL HDPE", "preservation": "HNO3 to pH < 2", "quantity": 1}
            ],
            client_sample_id=f"SHIP-{name.upper()}-1",
            matrix="water",
            collection_type="grab",
            collection_started_at=None,
            collected_at=week.ago(hours=20),
            collector_name="Synthetic Sampler",
            collection_location="Test Creek Outfall 001",
            field_notes="",
        )
        submitted.refresh_from_db()
        submissions.submit_submission(
            actor=client_user, submission_id=submitted.pk, expected_revision=submitted.revision
        )
        submissions.accept_submission(
            actor=week.custodian, submission_id=submitted.pk, snapshot_number=1
        )
    kept = Sample.objects.get(client_sample_id="RW2-001")
    storage.set_retention(
        actor=week.custodian,
        sample_id=kept.pk,
        expected_revision=kept.revision,
        retention_until=week.today - timedelta(days=1),
        reason="Synthetic: retention period ended for the demonstration.",
    )
    return True


DELIVERY_PREFIX = "SYN-DELIVERY-"  # marks this work; present means already seeded


def seed_delivery_attention(week):
    """Add the on-time delivery and client portal attention work once (its own prefix): reports
    delivered in the 30 days before the last 30 (one by its target, one after it), a report
    delivered with no delivery target, and a held and a rejected sample of the demonstration
    client, so Clients and projects shows a comparison and the portal home shows both."""
    if Order.objects.filter(coc_reference__startswith=DELIVERY_PREFIX).exists():
        return False
    client_user = User.objects.get(username="demo_client")
    project = Project.objects.get(client=client_user.client, name=OUTFALL)
    water = week.tests("DEMO-METALS-AQ", "water")
    number = 0

    def order(due_at):
        nonlocal number
        number += 1
        return receipt.create_order(
            actor=week.custodian,
            project=project,
            coc_reference=f"{DELIVERY_PREFIX}{number:02d}",
            due_at=due_at,
            priority="standard",
            delivery_method="lab_courier",
            cooler_count=1,
            instructions="Synthetic shipment for the demonstration laboratory.",
        )

    def deliver(ident, due_at, delivered_at):
        """A sample received, analysed, approved and reported, the report released at
        `delivered_at` (the clock set back so the stored times are its own)."""
        with _Clock(delivered_at):
            sample = week.receive(
                order(due_at),
                ident,
                water,
                source="surface_water",
                received_at=delivered_at - timedelta(days=2),
                collector="Example Collector",
                location="Test Creek Outfall 001",
            )
            week.batch(
                [sample],
                "DEMO-METALS-AQ",
                "water",
                prepared_at=delivered_at - timedelta(hours=30),
                analysed_at=delivered_at - timedelta(hours=26),
                stage="approved",
            )
            week.release(week.report(project, f"Outfall {ident}", [sample]))

    # Delivered 45 and 40 days ago: one by its target, one a day after it.
    deliver("DL-001", week.now - timedelta(days=38), week.now - timedelta(days=45))
    deliver("DL-002", week.now - timedelta(days=41), week.now - timedelta(days=40))
    # Delivered a few days ago with no delivery target: counted apart.
    deliver("DL-003", None, week.now - timedelta(days=3))

    # A sample still in progress whose delivery date has passed.
    week.receive(
        order(week.at(1, 17)),
        "DL-PAST",
        water,
        source="surface_water",
        received_at=week.ago(hours=5),
        collector="Example Collector",
        location="Test Creek Outfall 001",
    )

    # The client's samples the laboratory holds and rejects at receipt.
    for ident, disposition, note, discrepancy in (
        ("DL-HOLD", "hold", "Synthetic: waiting for the client to confirm the analyses.", "Label"),
        ("DL-REJECT", "reject", "Synthetic: container leaked in transit.", "Container leaked"),
    ):
        week.receive(
            order(week.at(-5, 17)),
            ident,
            water,
            source="surface_water",
            received_at=week.ago(hours=3),
            collector="Example Collector",
            location="Test Creek Outfall 001",
            disposition=disposition,
            note=note,
            discrepancy=discrepancy,
        )
    return True


# Laboratory performance: four complete months of delivered work, so each month shows an
# on-time share (with a late order, one with no target, one rescheduled after it was delivered
# and one released exactly at its target), turnaround, receipt exceptions, results returned in
# review, holding-time exceedances, batches needing reanalysis and report amendments. Its own
# function, marker and block, made through the domain services with the application clock set to
# each event's own time, so every record carries its true times.

PERF_PREFIX = "SYN-PERF-"
PERF_MONTHS = 4


def seed_performance_history(week):
    """Add the performance history once (its own chain-of-custody prefix)."""
    if Order.objects.filter(coc_reference__startswith=PERF_PREFIX).exists():
        return False
    number = 0
    water = week.tests("DEMO-METALS-AQ", "water")[:1]
    # The third demonstration client (seed_role_page_attention), so the portal client's own
    # reports and the working week's counts stay as they were.
    project = Project.objects.get(client__name=METALS_WORKS, name=METALS_OUTFALL)
    reschedules = []

    def moment(month, day, hour=9, minute=0):
        return timezone.make_aware(
            datetime.combine(month.first_day.replace(day=day), time(hour, minute))
        )

    def order(at, due_at, priority="standard"):
        nonlocal number
        number += 1
        with _Clock(at):
            return receipt.create_order(
                actor=week.custodian,
                project=project,
                coc_reference=f"{PERF_PREFIX}{number:03d}",
                due_at=due_at,
                priority=priority,
                delivery_method="lab_courier",
                cooler_count=1,
                instructions="Synthetic shipment for the demonstration laboratory.",
            )

    def receive(at, due_at, ident, tests, **options):
        with _Clock(at):
            return week.receive(
                order(at, due_at, options.pop("priority", "standard")),
                ident,
                tests,
                source="surface_water" if tests[0].matrix == "water" else "effluent",
                received_at=at,
                collector="Example Collector",
                **options,
            )

    for back in range(1, PERF_MONTHS + 1):
        month = Month.current().shifted(-back)
        tag = month.key.replace("-", "")
        release_at = moment(month, 15, 14)
        received = moment(month, 10, 9)
        analysed = moment(month, 11, 10)
        # (name, target, priority, extra receipt options)
        plan = [
            ("ONTIME", release_at + timedelta(days=1), "standard", {}),
            ("LATE", release_at - timedelta(days=1), "standard", {}),
            ("NOTARGET", None, "standard", {}),
            ("MOVED", release_at - timedelta(days=2), "standard", {}),
            ("EDGE", release_at, "rush", {}),
        ]
        plan[0][3].update(
            disposition="qualify",
            note="Synthetic: received warm, qualify the result.",
            discrepancy="Synthetic: one container label differs from the chain of custody.",
        )
        samples = {}
        for name, target, priority, options in plan:
            samples[name] = receive(
                received, target, f"PF-{tag}-{name}", water, priority=priority, **options
            )
            with _Clock(received + timedelta(hours=1)):
                week.store(samples[name])
        # Receipt exceptions: a sample held at receipt stays held, its order never delivered.
        held = receive(
            received,
            None,
            f"PF-{tag}-HELD",
            water,
            disposition="hold",
            note="Synthetic: awaiting client instruction.",
        )
        stages = {sample.client_sample_id: "approved" for sample in samples.values()}
        if back % 2:  # a result returned in review, then corrected and approved
            stages[samples["LATE"].client_sample_id] = "returned"
        with _Clock(moment(month, 11, 12)):
            batch = week.batch(
                list(samples.values()),
                "DEMO-METALS-AQ",
                "water",
                prepared_at=moment(month, 11, 8),
                analysed_at=analysed,
                stage="approved",
                stages=stages,
            )
            for rt in week.requested(
                [samples["LATE"]], Method.objects.get(code="DEMO-METALS-AQ", version=VERSION)
            ):
                if back % 2:
                    week.entry(
                        rt,
                        analysed,
                        "approved",
                        reason="Synthetic: the dilution was confirmed against the run log.",
                    )
            bench.close_batch(actor=week.analyst, batch_id=batch.pk)
        if back in (2, 3):  # a batch whose control sample failed and needed reanalysis
            extra = receive(received, None, f"PF-{tag}-RERUN", water)
            with _Clock(moment(month, 12, 12)):
                rerun = week.batch(
                    [extra],
                    "DEMO-METALS-AQ",
                    "water",
                    prepared_at=moment(month, 12, 8),
                    analysed_at=moment(month, 12, 10),
                    stage="entered",
                    stages={extra.client_sample_id: "entered"},
                    lcs={water[0].analyte.name: "5.0"},
                )
                for issue in BatchQC.load(rerun).all_issues():
                    bench.record_corrective_action(
                        actor=week.analyst,
                        batch_id=rerun.pk,
                        target_key=issue.key,
                        disposition="reanalyze",
                        note="Synthetic: control sample outside its limits; rerun the batch.",
                    )
                bench.close_batch(actor=week.analyst, batch_id=rerun.pk)
        if back in (1, 2):  # a result approved after its holding time was exceeded
            late_sample = receive(
                moment(month, 12, 9),
                None,
                f"PF-{tag}-HOLD",
                water,
                collected_at=moment(month, 9, 9) - timedelta(days=200),
            )
            with _Clock(moment(month, 13, 12)):
                due = week.batch(
                    [late_sample],
                    "DEMO-METALS-AQ",
                    "water",
                    prepared_at=moment(month, 13, 8),
                    analysed_at=moment(month, 13, 10),
                    stage="awaiting",
                )
                method = Method.objects.get(code="DEMO-METALS-AQ", version=VERSION)
                for rt in week.requested([late_sample], method):
                    week.entry(rt, moment(month, 13, 10), "approved", value=("3.1", ("H",)))
                bench.close_batch(actor=week.analyst, batch_id=due.pk)
        # Release one report per order at the same moment, the first on the target's day.
        reports = {}
        with _Clock(release_at):
            for name, sample in samples.items():
                reports[name] = week.report(project, f"Synthetic {tag} {name}", [sample])
                week.release(reports[name])
        if back in (1, 3):  # an amendment: the first report corrected and issued again
            with _Clock(moment(month, 20, 10)):
                week.correct(samples["ONTIME"], water[0].analyte.name, "6.4")
                week.release(
                    reports["ONTIME"], reason="Synthetic: a transcription error was corrected."
                )
        reschedules.append((samples["MOVED"].order_id, release_at))
        del held
    # Laboratory page: a nonconformance past its due date and a certificate that ends in thirty
    # days (not printed on reports, so no report changes).
    laboratory.open_nonconformance(
        actor=week.analyst,
        title="Synthetic: corrective action for a late balance check is overdue",
        description="Synthetic example of a nonconformance past its due date.",
        severity="minor",
        discovered_on=week.today - timedelta(days=12),
        category="other",
        due_on=week.today - timedelta(days=5),
    )
    LabCertificate.objects.create(
        authority="Synthetic accreditation body",
        program="Synthetic demonstration scope",
        number="SYN-PERF-CERT",
        valid_until=week.today + timedelta(days=30),
        show_on_reports=False,
        position=99,
    )
    # A target moved after the order was delivered does not change how it was delivered: the
    # change is recorded now, long after the delivery, and the figure reads the earlier target.
    for order_id, release_at in reschedules:
        current = Order.objects.get(pk=order_id)
        receipt.reschedule_order(
            actor=week.custodian,
            order_id=order_id,
            expected_revision=current.revision,
            due_at=release_at + timedelta(days=30),
            reason="Synthetic: the client asked for a later date after delivery.",
        )
    return True


# The client receipt copy (#222): an accepted portal submission of the demonstration client with
# one sample received, one of its two bottles broken in transit, a later correction of an
# observation, and one declared sample still expected. Its own function and marker (the
# submission token), made through the services the portal and intake use, so the submission's
# history, the receipt custody event and the correction are recorded as they are in use.

RECEIPT_COPY_TOKEN = uuid.UUID("8f0b1c52-3d4e-4a6f-9b7c-1e2d3f4a5b60")
RECEIPT_COPY_COC = "TC-COC-2026-0304"
RECEIPT_COPY_RECEIVED = "TC-OF001-R1"
RECEIPT_COPY_EXPECTED = "TC-OF001-R2"
# Written by laboratory staff: kept off the client's copy (the tests check the page source).
RECEIPT_COPY_DISCREPANCY = (
    "Synthetic discrepancy: the second 250 mL bottle arrived cracked at the shoulder and about "
    "half empty; the cooler liner was wet."
)
RECEIPT_COPY_DISPOSITION_NOTE = (
    "Synthetic disposition note: analyse from the intact bottle and qualify the results for the "
    "broken bottle's loss."
)
RECEIPT_COPY_CORRECTION = (
    "Synthetic correction: the cooler held wet ice; ice packs was selected by mistake."
)


def seed_receipt_copy(week):
    """Add the demonstration client's partly received portal submission once (its own token)."""
    if Submission.objects.filter(token=RECEIPT_COPY_TOKEN).exists():
        return False
    client_user = User.objects.get(username="demo_client")
    project = Project.objects.get(client=client_user.client, name=OUTFALL)
    water = week.tests("DEMO-METALS-AQ", "water")[:2]
    collected_at = week.ago(hours=28).replace(second=0, microsecond=0)
    declared = {
        RECEIPT_COPY_RECEIVED: "Test Creek Outfall 001",
        RECEIPT_COPY_EXPECTED: "Test Creek Outfall 001, second port",
    }
    # Declared and sent by the client the day before, a few minutes apart (each history entry
    # keeps its own time), then accepted by intake.
    declared_at = week.ago(hours=26)
    with _Clock(declared_at):
        submission = submissions.create_submission(
            actor=client_user,
            token=RECEIPT_COPY_TOKEN,
            project=project,
            coc_reference=RECEIPT_COPY_COC,
            expected_arrival=week.today,
            carrier="Overnight courier, tracking synthetic",
            cooler_count=1,
            contact_name="Synthetic Contact",
            contact_phone="555-0100",
            special_instructions="Synthetic demonstration shipment.",
        )
    for minutes, (ident, location) in enumerate(declared.items(), 2):
        with _Clock(declared_at + timedelta(minutes=minutes)):
            submissions.save_sample(
                actor=client_user,
                submission_id=submission.pk,
                expected_revision=Submission.objects.get(pk=submission.pk).revision,
                tests=water,
                containers=[
                    {"description": "250 mL HDPE", "preservation": "HNO3 to pH < 2", "quantity": 2}
                ],
                client_sample_id=ident,
                matrix="water",
                source_type="surface_water",
                collection_type="grab",
                collection_started_at=None,
                collected_at=collected_at,
                collector_name="Synthetic Sampler",
                collection_location=location,
                field_notes="",
            )
    submission.refresh_from_db()
    with _Clock(declared_at + timedelta(minutes=10)):
        submissions.submit_submission(
            actor=client_user, submission_id=submission.pk, expected_revision=submission.revision
        )
    with _Clock(week.ago(hours=22)):
        submissions.accept_submission(
            actor=week.custodian, submission_id=submission.pk, snapshot_number=1
        )
    submission.refresh_from_db()
    expected = submission.samples.get(client_sample_id=RECEIPT_COPY_RECEIVED)
    accepted = submission.snapshots.get(number=1).data["samples"]
    codes = next(row for row in accepted if row["id"] == expected.pk)["containers"][0][
        "bottle_codes"
    ]
    received_at = week.ago(hours=4).replace(second=0, microsecond=0)
    with _Clock(received_at):
        sample = submissions.receive_expected_sample(
            actor=week.custodian,
            submission_sample_id=expected.pk,
            expected_revision=Order.objects.values_list("revision", flat=True).get(
                pk=submission.order_id
            ),
            tests=water,
            containers=[
                {
                    "description": "250 mL HDPE",
                    "condition": "Intact",
                    "preservation": "HNO3 to pH < 2",
                    "planned_bottle_code": codes[0],
                },
                {
                    "description": "250 mL HDPE",
                    "condition": "Broken in transit",
                    "preservation": "HNO3 to pH < 2",
                    "planned_bottle_code": codes[1],
                },
            ],
            relinquished_by="Overnight courier (synthetic)",
            client_sample_id=RECEIPT_COPY_RECEIVED,
            matrix="water",
            source_type="surface_water",
            collection_type="grab",
            collection_started_at=None,
            collected_at=collected_at,
            collector_name="Synthetic Sampler",
            collection_location=declared[RECEIPT_COPY_RECEIVED],
            received_at=received_at,
            cooler_temperature=Decimal("4.1"),
            cooler_temperature_original="4.1",
            coolant="ice_packs",
            temperature_instrument="Synthetic IR thermometer DEMO-IR-01",
            seal_condition="Intact",
            preservation_check="Synthetic: pH < 2 checked on the intact bottle",
            discrepancy=RECEIPT_COPY_DISCREPANCY,
            disposition="qualify",
            disposition_note=RECEIPT_COPY_DISPOSITION_NOTE,
            current_location="Receipt bench",
        )
    # Corrected later the same day, at the real time of seeding.
    corrections.correct_sample(
        actor=week.custodian,
        sample_id=sample.pk,
        expected_revision=sample.revision,
        section="observations",
        reason=RECEIPT_COPY_CORRECTION,
        coolant="wet_ice",
    )
    return True


# The second client's portal account (#234), so the portal can show one client refused another
# client's records: demo_client cannot open this client's records, nor this account theirs. Its
# draft submission is a record only this client sees (staff do not see client drafts). Later
# portal features for a second client build on this account; keep its name stable.

SEWER_ACCOUNT = "demo_sewer_client"
SEWER_DRAFT_TOKEN = uuid.UUID("2b7e4d19-6c0a-4f83-a5d2-9e1f0c3b4a75")


def seed_second_sampler(password):
    """An independent account for transfers, even on an existing demonstration."""
    client = Client.objects.get(name=UTILITIES)
    sampler, new = User.objects.get_or_create(
        username="demo_sampler",
        defaults={
            "email": "sampler@example.invalid",
            "first_name": "Synthetic",
            "last_name": "Field Sampler",
            "client": client,
        },
    )
    if (
        sampler.client_id != client.pk
        or not User.objects.filter(username="demo_client", client=client).exists()
    ):
        raise ValidationError("The demo samplers must both belong to Example Utilities.")
    if new:
        sampler.set_password(password)
        sampler.save()
    return sampler


def seed_second_client_account(week, password):
    """Create SEWER_ACCOUNT for the second client once, like demo_client, and its draft.

    An existing account keeps its password and client; the draft is added once (its token) and
    only while the account still belongs to the second client."""
    sewer = Client.objects.get(name=SEWER)
    account, new = User.objects.get_or_create(
        username=SEWER_ACCOUNT,
        defaults={
            "email": "sewer-client@example.invalid",
            "first_name": "Synthetic",
            "last_name": "Plant Operator",
            "client": sewer,
        },
    )
    if new:
        account.set_password(password)
        account.save()
    if account.client_id != sewer.pk or Submission.objects.filter(token=SEWER_DRAFT_TOKEN).exists():
        return new
    with _Clock(week.ago(minutes=30)):  # started a little before seeding, one step at a time
        draft = submissions.create_submission(
            actor=account,
            token=SEWER_DRAFT_TOKEN,
            project=week.plant,
            coc_reference="CSD-COC-2026-0101",
            expected_arrival=week.today + timedelta(days=2),
            carrier="Synthetic courier",
            cooler_count=1,
            contact_name="Synthetic Plant Operator",
            contact_phone="555-0140",
            special_instructions="Synthetic demonstration shipment.",
        )
    with _Clock(week.ago(minutes=27)):
        submissions.save_sample(
            actor=account,
            submission_id=draft.pk,
            expected_revision=Submission.objects.get(pk=draft.pk).revision,
            tests=week.tests("DEMO-METALS-AQ", "wastewater")[:2],
            containers=[
                {"description": "1 L HDPE", "preservation": "HNO3 to pH < 2", "quantity": 1}
            ],
            client_sample_id="P2-EFF-0102",
            matrix="wastewater",
            source_type="effluent",
            collection_type="grab",
            collection_started_at=None,
            collected_at=None,
            planned_collection_on=week.today + timedelta(days=1),
            collector_name="Synthetic Plant Operator",
            collection_location="Synthetic Plant 2 effluent channel",
            field_notes="",
        )
    return new
