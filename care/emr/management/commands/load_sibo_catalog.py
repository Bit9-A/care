"""Management command to import the SIBO medication catalog into ProductKnowledge."""

from __future__ import annotations

import csv
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from care.emr.models.product_knowledge import ProductKnowledge
from care.emr.services.sibo_catalog_mapper import (
    ATC_SYSTEM,
    ParsedSiboMedication,
    classify_and_parse_sibo_row,
    explain_sibo_skip_reason,
    iter_xlsx_rows,
)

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

DEFAULT_SIBO_XLSX_PATH = (
    Path(__file__).resolve().parents[4] / "data" / "catalogo_sibo.xlsx"
)


def _build_product_knowledge_defaults(parsed: ParsedSiboMedication) -> dict:
    code = None
    if parsed.atc_entry is not None:
        code = {
            "system": ATC_SYSTEM,
            "code": parsed.atc_entry.atc_code,
            "display": parsed.atc_entry.display,
        }

    base_unit = UCUM_TABLET if parsed.base_unit_code == "{tbl}" else UCUM_COUNT

    definitional = None
    if parsed.dosage_form_code and parsed.dosage_form_display:
        definitional = {
            "dosage_form": {
                "code": parsed.dosage_form_code,
                "display": parsed.dosage_form_display,
                "system": DOSAGE_FORM_SYSTEM,
            },
            "intended_routes": [],
            "ingredients": [],
            "nutrients": [],
            "drug_characteristic": [],
        }

    return {
        "facility": None,
        "name": parsed.name,
        "names": parsed.names,
        "status": "active",
        "product_type": "medication",
        "alternate_identifier": f"SIBO-{parsed.sibo_id}"[:255],
        "code": code,
        "concentration": (parsed.concentration or "")[:255] or None,
        "presentation": parsed.presentation,
        "spec_value": None,
        "base_unit": base_unit,
        "definitional": definitional,
    }


def _merge_product_names(
    existing_names: list | None, incoming_names: list[dict[str, str]]
) -> list[dict[str, str]]:
    """Preserve existing alias entries and append new ones without duplicates."""
    merged: list[dict[str, str]] = []
    seen: set[str] = set()

    for item in existing_names or []:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("name", "")).strip()
        if not raw_name:
            continue
        key = raw_name.casefold()
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)

    for item in incoming_names or []:
        raw_name = str(item.get("name", "")).strip()
        if not raw_name:
            continue
        key = raw_name.casefold()
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)

    return merged


def _upsert_product_knowledge(
    slug: str, defaults: dict, *, force: bool
) -> tuple[ProductKnowledge, bool]:
    """Create or update ProductKnowledge with conservative merge unless --force."""
    existing = ProductKnowledge.objects.filter(slug__iexact=slug).first()
    if existing is None:
        return ProductKnowledge.objects.create(slug=slug, **defaults), True

    if force:
        for field, value in defaults.items():
            setattr(existing, field, value)
    else:
        merged_names = _merge_product_names(existing.names, defaults["names"])
        preserved_code = (
            existing.code
            if isinstance(existing.code, dict) and existing.code.get("code")
            else defaults["code"]
        )
        preserved_status = (
            existing.status if existing.status == "retired" else defaults["status"]
        )
        for field, value in defaults.items():
            if field == "names":
                existing.names = merged_names
            elif field == "code":
                existing.code = preserved_code
            elif field == "status":
                existing.status = preserved_status
            else:
                setattr(existing, field, value)

    existing.save()
    return existing, False


def _write_skipped_report(
    report_path: Path, skipped_rows: list[tuple[str, str, str]]
) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sibo_id", "raw_producto", "reason"])
        writer.writerows(skipped_rows)


class Command(BaseCommand):
    help = (
        "Carga idempotente del catálogo SIBO (.xlsx) filtrando medicamentos "
        "y mapeando códigos WHO ATC como ProductKnowledge con facility=None."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--path",
            type=str,
            default=str(DEFAULT_SIBO_XLSX_PATH),
            help="Ruta al archivo XLSX del catálogo SIBO.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Valida, clasifica y cuenta sin persistir cambios en la base de datos.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Número máximo de filas del Excel a procesar (debe ser >= 1).",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Sobrescribe todos los campos incluyendo status y code existente.",
        )
        parser.add_argument(
            "--report-skipped",
            type=str,
            default=None,
            help="Ruta CSV donde escribir las filas omitidas (sibo_id, raw_producto, reason).",
        )

    def _write_errors(self, errors: list[str]) -> None:
        if not errors:
            return
        for error in errors[:20]:
            self.stderr.write(self.style.WARNING(error))
        self.stderr.write(
            self.style.WARNING(f"{len(errors)} errores de importación.")
        )

    def _import_rows(
        self,
        xlsx_path: Path,
        *,
        limit: int | None,
        dry_run: bool,
        force: bool,
        collect_skipped: bool,
    ) -> tuple[dict[str, int], list[tuple[str, str, str]], list[str]]:
        stats = {
            "rows_read": 0,
            "medications_filtered": 0,
            "created": 0,
            "updated": 0,
            "retired": 0,
            "atc_mapped": 0,
            "skipped": 0,
        }
        seen_slugs: set[str] = set()
        skipped_rows: list[tuple[str, str, str]] = []
        errors: list[str] = []

        row_iterator = iter_xlsx_rows(xlsx_path)
        with transaction.atomic():
            for sibo_id, raw_producto in row_iterator:
                if limit is not None and stats["rows_read"] >= limit:
                    break
                stats["rows_read"] += 1

                parsed = classify_and_parse_sibo_row(sibo_id, raw_producto)
                if parsed is None:
                    stats["skipped"] += 1
                    if collect_skipped:
                        skipped_rows.append(
                            (
                                sibo_id,
                                raw_producto,
                                explain_sibo_skip_reason(sibo_id, raw_producto),
                            )
                        )
                    continue

                stats["medications_filtered"] += 1
                if parsed.atc_entry is not None:
                    stats["atc_mapped"] += 1

                slug = ProductKnowledge.calculate_slug_from_instance(
                    f"sibo-{parsed.sibo_id}"
                )
                defaults = _build_product_knowledge_defaults(parsed)

                try:
                    with transaction.atomic():
                        obj, was_created = _upsert_product_knowledge(
                            slug, defaults, force=force
                        )
                except Exception as exc:  # pragma: no cover - surfaced in output
                    errors.append(f"SIBO-{parsed.sibo_id}: {exc}")
                    continue

                seen_slugs.add(obj.slug)
                stats["created" if was_created else "updated"] += 1

            if limit is None:
                stats["retired"] = (
                    ProductKnowledge.objects.filter(
                        slug__startswith="i-sibo-", status="active"
                    )
                    .exclude(slug__in=seen_slugs)
                    .update(status="retired")
                )

            if dry_run:
                transaction.set_rollback(True)

        return stats, skipped_rows, errors

    def handle(self, *args, **options):
        xlsx_path = Path(options["path"])
        if not xlsx_path.is_file():
            msg = f"No existe el archivo: {xlsx_path}"
            raise CommandError(msg)

        limit = options["limit"]
        if limit is not None and limit < 1:
            msg = "El parámetro --limit debe ser un entero mayor o igual a 1."
            raise CommandError(msg)

        dry_run = bool(options["dry_run"])
        force = bool(options["force"])
        report_skipped = options["report_skipped"]

        try:
            stats, skipped_rows, errors = self._import_rows(
                xlsx_path,
                limit=limit,
                dry_run=dry_run,
                force=force,
                collect_skipped=bool(report_skipped),
            )
        except (
            ValueError,
            OSError,
            EOFError,
            RuntimeError,
            zlib.error,
            zipfile.BadZipFile,
            ET.ParseError,
        ) as exc:
            msg = f"Error leyendo archivo XLSX '{xlsx_path}': {exc}"
            raise CommandError(msg) from exc

        if report_skipped:
            _write_skipped_report(Path(report_skipped), skipped_rows)

        prefix = "[DRY RUN] " if dry_run else ""
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Catálogo SIBO: {stats['rows_read']} leídos, "
                f"{stats['medications_filtered']} medicamentos filtrados, "
                f"{stats['created']} creados, {stats['updated']} actualizados, "
                f"{stats['retired']} retirados, "
                f"{stats['atc_mapped']} mapeados a ATC ({stats['skipped']} omitidos)."
            )
        )
        self._write_errors(errors)
