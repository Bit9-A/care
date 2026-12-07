import csv
import tempfile
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase

from care.emr.models.product_knowledge import ProductKnowledge

HEADER = [
    "ITEM",
    "ATC",
    "MEDICAMENTO",
    "CONCENTRACIÓN",
    "PRESENTACIÓN",
    "FORMA FARMACÉUTICA",
    "CONSUMO PROMEDIO MENSUAL",
    "INVENTARIO",
    "REQUERIMIENTO",
]

ROWS = [
    ["001", "A02-1", "OMEPRAZOL", "20 mg", "CAJA", "CAPSULAS", "1200", "0", "1200"],
    [
        "002",
        "A02-2",
        "OMEPRAZOL",
        "40 mg",
        "AMPOLLAS",
        "INYECTABLES",
        "2500",
        "270",
        "2230",
    ],
    # Sin nombre: debe omitirse.
    ["028", "A10-6", "", "", "", "", "", "", ""],
    # Duplicado real verificado: debe omitirse.
    [
        "330",
        "N02-4",
        "ACIDO ACETILSALICILICO",
        "100MG",
        "CAJA",
        "TABLETAS",
        "REPETIDO",
        "REPETIDO",
        "#VALUE!",
    ],
    # Sin ATC: code debe quedar en None.
    [
        "433",
        "",
        "ACETÓNIDA TRIAMCINOLONA",
        "10mg/mL",
        "AMPOLLAS",
        "INYECTABLES",
        "0",
        "0",
        "0",
    ],
    # FORMA FARMACÉUTICA que en realidad es presentación: definitional=None.
    ["999", "A02-9", "PRODUCTO DE PRUEBA", "1 mg", "CAJA", "FRASCO", "0", "0", "0"],
]


class MppsCatalogoImportTest(TestCase):
    def _write_csv(self, directory: Path) -> Path:
        path = directory / "catalogo.csv"
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(HEADER)
            writer.writerows(ROWS)
        return path

    def test_import_is_idempotent_and_skips_invalid_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = self._write_csv(Path(tmp))

            call_command("load_mpps_catalogo_oficial", csv=str(csv_path))

            qs = ProductKnowledge.objects.filter(facility__isnull=True)
            self.assertEqual(qs.count(), 4)
            self.assertFalse(qs.filter(slug="i-mpps-028").exists())
            self.assertFalse(qs.filter(slug="i-mpps-330").exists())

            omeprazol = qs.get(slug="i-mpps-001")
            self.assertEqual(omeprazol.name, "OMEPRAZOL")
            self.assertEqual(omeprazol.alternate_identifier, "A02-1")
            self.assertEqual(omeprazol.concentration, "20 mg")
            self.assertEqual(omeprazol.presentation, "CAJA")
            self.assertEqual(omeprazol.code["code"], "A02")
            self.assertEqual(omeprazol.code["system"], "http://www.whocc.no/atc")
            self.assertEqual(
                omeprazol.definitional["dosage_form"]["code"], "capsulas"
            )
            self.assertEqual(omeprazol.product_type, "medication")
            self.assertIsNone(omeprazol.facility_id)

            sin_atc = qs.get(slug="i-mpps-433")
            self.assertIsNone(sin_atc.code)

            forma_presentacion = qs.get(slug="i-mpps-999")
            self.assertIsNone(forma_presentacion.definitional)

            # Segunda corrida: no duplica, solo actualiza.
            call_command("load_mpps_catalogo_oficial", csv=str(csv_path))
            self.assertEqual(
                ProductKnowledge.objects.filter(facility__isnull=True).count(), 4
            )

    def test_dry_run_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = self._write_csv(Path(tmp))
            call_command(
                "load_mpps_catalogo_oficial", csv=str(csv_path), dry_run=True
            )
            self.assertFalse(
                ProductKnowledge.objects.filter(facility__isnull=True).exists()
            )
