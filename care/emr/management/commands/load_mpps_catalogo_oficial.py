import csv
import re
import unicodedata
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from care.emr.models.product_knowledge import ProductKnowledge

ATC_SYSTEM = "http://www.whocc.no/atc"
DOSAGE_FORM_SYSTEM = "https://mpps.gob.ve/formas"

UCUM_TABLET = {
    "code": "{tbl}",
    "display": "tablets",
    "system": "http://unitsofmeasure.org",
}
UCUM_COUNT = {
    "code": "{count}",
    "display": "count",
    "system": "http://unitsofmeasure.org",
}

# Filas sin nombre en el archivo oficial: no son productos importables.
BLANK_ITEMS = {"028", "029"}

# Duplicados reales verificados contra el resto del catálogo:
#   330 = 037 (Ácido acetilsalicílico 100 mg)
#   332 = 312 (Fentanilo 0,05 mg/mL)
#   333 = 293 (Lisina clonixinato 100 mg/2 mL)
# Nota: el marcador "REPETIDO" del archivo NO es fiable; no se usa aquí.
DUPLICATE_ITEMS = {"330", "332", "333"}

# Valores que el archivo pone en FORMA FARMACÉUTICA pero que en realidad
# son presentaciones (no formas farmacéuticas).
PRESENTATION_AS_FORM = {"FRASCO", "CAJA", "AMPOLLAS", "SOBRE", "BOLSA", "BLISTER"}

ATC_PATTERN = re.compile(r"^(?P<prefix>[A-Z]\d{2})(?:-\d+)?$")


def _norm_key(value: str) -> str:
    """Normaliza encabezados a ASCII para tolerar acentos/encoding."""
    decomposed = unicodedata.normalize("NFKD", value or "")
    ascii_value = decomposed.encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", ascii_value).strip().upper()


def _infer_base_unit(dosage_form: str) -> dict:
    form = (dosage_form or "").upper()
    if any(
        token in form
        for token in ("TABLETA", "CAPSULA", "COMPRIMIDO", "GRAGEA")
    ):
        return UCUM_TABLET
    return UCUM_COUNT


def _infer_dosage_form(dosage_form: str) -> dict | None:
    form = (dosage_form or "").strip()
    if not form or form.upper() in PRESENTATION_AS_FORM:
        return None
    code = re.sub(r"[^a-z0-9]+", "_", form.lower()).strip("_") or "other"
    return {
        "code": code,
        "display": form,
        "system": DOSAGE_FORM_SYSTEM,
    }


def _atc_coding(atc_local: str) -> dict | None:
    match = ATC_PATTERN.match((atc_local or "").strip().upper())
    if not match:
        return None
    prefix = match.group("prefix")
    return {
        "code": prefix,
        "display": prefix,
        "system": ATC_SYSTEM,
    }


class Command(BaseCommand):
    help = (
        "Carga idempotente del catálogo nacional de medicamentos MPPS "
        "(archivo oficial de 433 ítems) como ProductKnowledge con facility=None."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--csv",
            type=str,
            default=str(
                Path(settings.BASE_DIR) / "data" / "mpps_catalogo_oficial.csv"
            ),
            help="Ruta al CSV oficial del catálogo MPPS.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Valida y cuenta sin escribir en la base de datos.",
        )

    def handle(self, *args, **options):
        csv_path = Path(options["csv"])
        if not csv_path.exists():
            msg = f"No existe el archivo: {csv_path}"
            raise CommandError(msg)

        created = 0
        updated = 0
        skipped_blank = 0
        skipped_duplicate = 0
        skipped_invalid = 0
        errors = []

        with csv_path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            fieldnames = {_norm_key(name) for name in (reader.fieldnames or [])}
            expected = {"ITEM", "ATC", "MEDICAMENTO"}
            if not expected.issubset(fieldnames):
                msg = (
                    "El CSV no tiene las columnas esperadas "
                    f"{sorted(expected)}; encontradas: {reader.fieldnames}"
                )
                raise CommandError(msg)

            with transaction.atomic():
                for raw_row in reader:
                    row = {_norm_key(key): value for key, value in raw_row.items()}
                    item = (row.get("ITEM") or "").strip()
                    name = (row.get("MEDICAMENTO") or "").strip()
                    atc_local = (row.get("ATC") or "").strip()

                    if not item:
                        skipped_invalid += 1
                        continue
                    if item in BLANK_ITEMS or not name:
                        skipped_blank += 1
                        continue
                    if item in DUPLICATE_ITEMS:
                        skipped_duplicate += 1
                        continue

                    dosage_form = (row.get("FORMA FARMACEUTICA") or "").strip()
                    full_slug = ProductKnowledge.calculate_slug_from_instance(
                        f"mpps-{item}"
                    )
                    defaults = {
                        "facility": None,
                        "name": name,
                        "status": "active",
                        "product_type": "medication",
                        "alternate_identifier": atc_local or None,
                        "code": _atc_coding(atc_local),
                        "concentration": (row.get("CONCENTRACION") or "").strip()
                        or None,
                        "presentation": (row.get("PRESENTACION") or "").strip()
                        or None,
                        "spec_value": None,
                        "base_unit": _infer_base_unit(dosage_form),
                        "definitional": (
                            {
                                "dosage_form": _infer_dosage_form(dosage_form),
                                "intended_routes": [],
                                "ingredients": [],
                                "nutrients": [],
                                "drug_characteristic": [],
                            }
                            if _infer_dosage_form(dosage_form)
                            else None
                        ),
                        "control_type": None,
                        "min_stock": None,
                        "category": None,
                    }

                    try:
                        _, was_created = ProductKnowledge.objects.update_or_create(
                            slug=full_slug,
                            defaults=defaults,
                        )
                    except Exception as exc:  # pragma: no cover - surfaced in output
                        errors.append(f"ITEM {item}: {exc}")
                        continue

                    if was_created:
                        created += 1
                    else:
                        updated += 1

                if options["dry_run"]:
                    transaction.set_rollback(True)

        prefix = "[DRY RUN] " if options["dry_run"] else ""
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Catálogo MPPS: {created} creados, {updated} actualizados, "
                f"{skipped_blank} vacíos omitidos, "
                f"{skipped_duplicate} duplicados omitidos, "
                f"{skipped_invalid} inválidos omitidos."
            )
        )
        if errors:
            for error in errors[:20]:
                self.stderr.write(self.style.WARNING(error))
            self.stderr.write(
                self.style.WARNING(f"{len(errors)} errores de importación.")
            )
