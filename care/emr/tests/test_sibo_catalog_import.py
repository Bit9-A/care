"""Tests for SIBO Excel catalog mapper and load_sibo_catalog management command."""

from __future__ import annotations

import csv
import io
import tempfile
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from care.emr.api.viewsets.inventory.product_knowledge import ProductKnowledgeFilters
from care.emr.models.product_knowledge import ProductKnowledge
from care.emr.resources.inventory.product_knowledge.spec import ProductKnowledgeReadSpec
from care.emr.services.sibo_catalog_mapper import (
    ATC_CATALOG,
    ATC_CODE_RE,
    classify_and_parse_sibo_row,
    extract_concentration,
    is_excluded_non_medication,
    iter_xlsx_rows,
    match_atc_entry,
    normalize_product_text,
)


def _col_index_to_letters(idx: int) -> str:
    letters = ""
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


def build_xlsx_bytes(
    rows: list[list[tuple[str, str] | str | int | None]],
    *,
    sheet_target: str = "worksheets/sheet1.xml",
) -> bytes:
    """Build a minimal valid .xlsx file in memory using only zipfile + XML.

    Each cell value can be:
    - None (omitted, creating sparse rows)
    - int (numeric cell without type attribute)
    - str (stored in sharedStrings.xml with t="s")
    - tuple(cell_type, value) where cell_type in {"s", "inlineStr", "str", "n"}
    """
    shared_strings: list[str] = []
    shared_index: dict[str, int] = {}

    def _intern(text: str) -> int:
        if text not in shared_index:
            shared_index[text] = len(shared_strings)
            shared_strings.append(text)
        return shared_index[text]

    sheet_rows_xml: list[str] = []
    for r_idx, row in enumerate(rows, start=1):
        cells_xml: list[str] = []
        for c_idx, raw_val in enumerate(row):
            if raw_val is None:
                continue
            ref = f"{_col_index_to_letters(c_idx)}{r_idx}"
            if isinstance(raw_val, tuple):
                cell_type, val = raw_val
            elif isinstance(raw_val, int):
                cell_type, val = "n", str(raw_val)
            else:
                cell_type, val = "s", str(raw_val)

            if cell_type == "s":
                ss_idx = _intern(val)
                cells_xml.append(f'<c r="{ref}" t="s"><v>{ss_idx}</v></c>')
            elif cell_type == "inlineStr":
                cells_xml.append(
                    f'<c r="{ref}" t="inlineStr"><is><t>{escape(val)}</t></is></c>'
                )
            elif cell_type == "str":
                cells_xml.append(f'<c r="{ref}" t="str"><v>{escape(val)}</v></c>')
            else:
                cells_xml.append(f'<c r="{ref}"><v>{escape(val)}</v></c>')
        sheet_rows_xml.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')

    ss_items = "".join(f"<si><t>{escape(s)}</t></si>" for s in shared_strings)
    shared_strings_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'count="{len(shared_strings)}" uniqueCount="{len(shared_strings)}">'
        f"{ss_items}</sst>"
    )
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{''.join(sheet_rows_xml)}</sheetData>"
        "</worksheet>"
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="CATALOGO" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="{sheet_target}"/>'
        "</Relationships>"
    )

    sheet_zip_path = (
        sheet_target.lstrip("/")
        if sheet_target.startswith("/")
        else f"xl/{sheet_target}"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/sharedStrings.xml", shared_strings_xml)
        zf.writestr(sheet_zip_path, sheet_xml)
    return buf.getvalue()


class SiboCatalogMapperUnitTest(TestCase):
    def test_atc_catalog_codes_are_valid_7_char_who_atc_with_synonyms(self):
        self.assertGreaterEqual(len(ATC_CATALOG), 85)
        for key, entry in ATC_CATALOG.items():
            self.assertEqual(key, entry.atc_code)
            self.assertRegex(
                entry.atc_code,
                ATC_CODE_RE,
                f"Código ATC inválido: {entry.atc_code}",
            )
            self.assertTrue(entry.display.strip())
            self.assertGreater(
                len(entry.synonyms),
                0,
                f"Entrada ATC sin sinónimos: {entry.atc_code}",
            )
            for synonym in entry.synonyms:
                self.assertTrue(synonym.strip())

    def test_excludes_non_medications_and_preserves_real_medications(self):
        excluded_samples = [
            "",
            "0",
            "597",
            "AB",
            "TMB",
            "0129 DISC 150UG PAQUETE X 50",
            "DISCO ANTIBIOGRAMA AMOXICILINA",
            "AFICHE MISOPROSTOL",
            "MANUAL DE BIOSEGURIDAD",
            "BATERIA 12V/3.5 AMP",
            "ADAPTADOR DE FUENTE DE ALIMENTACION 5 AMP",
            "ACIDO POLIGLICOLICO 0 1/2 25MM PUNTA ROMA",
            "SUTURA NYLON 3-0",
            "REACTIVO HEMOGLOBINA ELISA",
            "KIT PRUEBA RAPIDA VIH",
            "OST123 PLACA DE OSTEOSINTESIS",
            "TORNILLO CORTICAL 4.5MM",
            "JERINGA DESCARTABLE 5ML",
            "GUANTES DE NITRILO TALLA M",
            "GEL DE ULTRASONIDO 250ML",
            "CAPSULA DE PETRI ESTERIL",
            "SOBRE MANILA TAMAÑO CARTA",
            "SOLUCION DESINFECTANTE GLUTARALDEHIDO 2%",
            "ALCOHOL ISOPROPILICO 70%",
            "AGUA OXIGENADA 10 VOL",
            "CREMA DENTAL FLUOR",
        ]
        for raw in excluded_samples:
            norm = normalize_product_text(raw)
            self.assertTrue(
                is_excluded_non_medication(norm),
                f"Debió excluirse como no medicamento: {raw!r}",
            )

        included_samples = [
            "ACIDO FOLICO 10MG/1ML AMP",
            "MISOPROSTOL 200MCG TABLETA",
            "ACETAMIBOFEN 500MG TABLETA",
            "AMOXICILINA/ACIDO CLAVULANICO 875MG/125MG TABLETA",
        ]
        for raw in included_samples:
            norm = normalize_product_text(raw)
            self.assertFalse(
                is_excluded_non_medication(norm),
                f"NO debió excluirse medicamento legítimo: {raw!r}",
            )

    def test_extract_concentration_edge_cases(self):
        self.assertEqual(
            extract_concentration(normalize_product_text("PARACETAMOL 120MG/5ML JARABE")),
            "120MG/5ML",
        )
        self.assertEqual(
            extract_concentration(
                normalize_product_text("PENICILINA BENZATINICA 1.200.000 U.I. VIAL")
            ),
            "1.200.000 U.I.",
        )
        self.assertEqual(
            extract_concentration(normalize_product_text("HIDROCORTISONA 1% CREMA")),
            "1%",
        )
        self.assertEqual(
            extract_concentration(normalize_product_text("ALPRAZOLAM 0,5MG TABLETA")),
            "0,5MG",
        )

    def test_iter_xlsx_rows_supports_sparse_and_inline_and_str_cells(self):
        xlsx_bytes = build_xlsx_bytes(
            [
                ["ID", "PRODUCTO", "LOTE"],
                [151, ("inlineStr", "ACETAMIBOFEN 500MG TABLETA"), None],
                [("str", "152"), None, "LOTE-X"],
                [153, ("str", "OMEPRAZOL 20MG CAPSULA")],
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.xlsx"
            path.write_bytes(xlsx_bytes)
            rows = list(iter_xlsx_rows(path))

        self.assertEqual(
            rows,
            [
                ("151", "ACETAMIBOFEN 500MG TABLETA"),
                ("152", ""),
                ("153", "OMEPRAZOL 20MG CAPSULA"),
            ],
        )

    def test_classify_and_parse_uses_alias_name_type(self):
        parsed = classify_and_parse_sibo_row("151", "ACETAMIBOFEN 500MG TABLETA")
        self.assertIsNotNone(parsed)
        self.assertIsNotNone(parsed.atc_entry)
        self.assertEqual(parsed.atc_entry.atc_code, "N02BE01")
        self.assertEqual(parsed.base_unit_code, "{tbl}")
        self.assertTrue(all(item["name_type"] == "alias" for item in parsed.names))

    def test_clinical_combinations_and_fail_closed_atc_matching(self):
        combo_cases = [
            ("AMOXICILINA / ACIDO CLAVU 875MG/125MG TABLETA", "J01CR02"),
            ("ARTICAINA AL 4% CON EPINEFRINA 1:100000 CARPULE", "N01BB58"),
            ("GLIBURIDA - CLORHIDRATO DE METFORMINA 5MG/500MG TABLETA", "A10BD02"),
            ("LIDOCAINA AL 2% CON ADRENALINA INYECTABLE", "N01BB52"),
        ]
        for raw, expected_atc in combo_cases:
            entry = match_atc_entry(normalize_product_text(raw))
            self.assertIsNotNone(entry, f"Esperaba ATC {expected_atc} para {raw!r}")
            self.assertEqual(entry.atc_code, expected_atc, f"ATC incorrecto para {raw!r}")

        # Fail-closed: uncatalogued combination of 2 distinct single-drug ATCs -> None
        uncatalogued = "IBUPROFENO + OMEPRAZOL 400MG/20MG CAPSULA"
        parsed = classify_and_parse_sibo_row("999", uncatalogued)
        self.assertIsNotNone(parsed)
        self.assertIsNone(parsed.atc_entry)

        # Single drug with multi-word synonym must still match (not falsely fail-closed)
        pen = match_atc_entry(
            normalize_product_text("BENCILPENICILINA BENZATINICA 1.200.000 UI VIAL")
        )
        self.assertIsNotNone(pen)
        self.assertEqual(pen.atc_code, "J01CE08")

    def test_non_atc_requires_both_form_and_concentration_and_sanitizes_id(self):
        # No ATC + form only (no concentration) -> rejected
        self.assertIsNone(classify_and_parse_sibo_row("701", "PRODUCTO GENERICO TABLETA"))
        # No ATC + concentration only (no form) -> rejected
        self.assertIsNone(classify_and_parse_sibo_row("702", "PRODUCTO GENERICO 500MG"))
        # ID sanitization for SlugType compatibility
        parsed = classify_and_parse_sibo_row(
            "  123 / ABC @ 456  ", "ACETAMINOFEN 500MG TABLETA"
        )
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.sibo_id, "123-ABC-456")


class SiboCatalogImportCommandTest(TestCase):
    def _write_sample_xlsx(self, directory: Path) -> Path:
        rows: list[list[tuple[str, str] | str | int | None]] = [
            ["ID", "PRODUCTO", "LOTE"],
            # Excluded non-medications
            [1, 0],
            [2, 597],
            [3, "TMB"],
            [4, "DISCO ANTIBIOGRAMA CIPROFLOXACINA"],
            [5, "AFICHE MISOPROSTOL"],
            [6, "BATERIA 12V/3.5 AMP"],
            [7, "ACIDO POLIGLICOLICO 0 1/2 25MM"],
            [8, "REACTIVO GLUCOSA ELISA"],
            [9, "KIT PRUEBA RAPIDA DENGUE"],
            [10, "OST99 PLACA TITANIO"],
            # Valid medications
            [151, "ACETAMIBOFEN 500MG TABLETA"],
            [200, "AMOXICILINA/ACIDO CLAVULANICO 875MG/125MG TABLETA"],
            [300, "ABEXOL EXTRACTO DE CERA DE ABEJAS 50MG TABLETAS"],
        ]
        path = directory / "sibo.xlsx"
        path.write_bytes(build_xlsx_bytes(rows))
        return path

    def test_import_typos_combinations_no_atc_no_mpps_collision_and_idempotency(self):
        # Pre-existing MPPS record with same numeric suffix 151 must not collide
        ProductKnowledge.objects.create(
            facility=None,
            slug=ProductKnowledge.calculate_slug_from_instance("mpps-151"),
            name="MPPS EXISTING 151",
            status="active",
            product_type="medication",
            alternate_identifier="N02-1",
            base_unit={
                "code": "{tbl}",
                "display": "tablets",
                "system": "http://unitsofmeasure.org",
            },
        )

        with tempfile.TemporaryDirectory() as tmp:
            xlsx_path = self._write_sample_xlsx(Path(tmp))
            stdout = io.StringIO()
            call_command("load_sibo_catalog", path=str(xlsx_path), stdout=stdout)
            output = stdout.getvalue()

            self.assertIn("13 leídos", output)
            self.assertIn("3 medicamentos filtrados", output)
            self.assertIn("3 creados", output)
            self.assertIn("2 mapeados a ATC", output)
            self.assertIn("10 omitidos", output)

            # MPPS record untouched
            self.assertTrue(
                ProductKnowledge.objects.filter(slug="i-mpps-151").exists()
            )
            self.assertEqual(
                ProductKnowledge.objects.filter(facility__isnull=True).count(), 4
            )

            acetaminofen = ProductKnowledge.objects.get(slug="i-sibo-151")
            self.assertEqual(acetaminofen.alternate_identifier, "SIBO-151")
            self.assertEqual(acetaminofen.code["code"], "N02BE01")
            self.assertEqual(acetaminofen.code["system"], "http://www.whocc.no/atc")
            self.assertEqual(acetaminofen.concentration, "500MG")
            self.assertEqual(acetaminofen.presentation, "Tableta")
            self.assertEqual(acetaminofen.base_unit["code"], "{tbl}")

            amox_clav = ProductKnowledge.objects.get(slug="i-sibo-200")
            self.assertEqual(amox_clav.code["code"], "J01CR02")

            no_atc = ProductKnowledge.objects.get(slug="i-sibo-300")
            self.assertIsNone(no_atc.code)

            # Second run: idempotent (0 created, 3 updated)
            stdout2 = io.StringIO()
            call_command("load_sibo_catalog", path=str(xlsx_path), stdout=stdout2)
            output2 = stdout2.getvalue()
            self.assertIn("0 creados", output2)
            self.assertIn("3 actualizados", output2)
            self.assertEqual(
                ProductKnowledge.objects.filter(facility__isnull=True).count(), 4
            )

    def test_dry_run_limit_and_missing_file_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            xlsx_path = self._write_sample_xlsx(Path(tmp))

            stdout_dry = io.StringIO()
            call_command(
                "load_sibo_catalog",
                path=str(xlsx_path),
                dry_run=True,
                stdout=stdout_dry,
            )
            self.assertIn("[DRY RUN]", stdout_dry.getvalue())
            self.assertFalse(
                ProductKnowledge.objects.filter(slug__startswith="i-sibo-").exists()
            )

            stdout_limit = io.StringIO()
            call_command(
                "load_sibo_catalog",
                path=str(xlsx_path),
                limit=11,
                stdout=stdout_limit,
            )
            self.assertIn("11 leídos", stdout_limit.getvalue())
            self.assertEqual(
                ProductKnowledge.objects.filter(slug__startswith="i-sibo-").count(), 1
            )

            with self.assertRaises(CommandError):
                call_command("load_sibo_catalog", path=str(xlsx_path), limit=0)

            with self.assertRaises(CommandError):
                call_command("load_sibo_catalog", path=str(Path(tmp) / "nope.xlsx"))

    def test_product_knowledge_filters_ranks_exact_and_supports_multitoken_and_accents(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            xlsx_path = self._write_sample_xlsx(Path(tmp))
            call_command("load_sibo_catalog", path=str(xlsx_path))

        # Add distractors that contain "151" or similar text
        for slug_suffix, alt_id, prod_name in (
            ("sibo-900", "SIBO-900", "DISTRACTOR 151 PARACETAMOL COMPUESTO"),
            ("sibo-14151", "SIBO-14151", "AMOXICILINA 500MG CAPSULA"),
        ):
            ProductKnowledge.objects.create(
                facility=None,
                slug=ProductKnowledge.calculate_slug_from_instance(slug_suffix),
                name=prod_name,
                status="active",
                product_type="medication",
                alternate_identifier=alt_id,
                base_unit={
                    "code": "{tbl}",
                    "display": "tablets",
                    "system": "http://unitsofmeasure.org",
                },
            )

        base_qs = ProductKnowledge.objects.filter(facility__isnull=True)

        # Ranking #1 for exact ID, bare numeric ID, and exact ATC code
        for query in ("SIBO-151", "151", "N02BE01"):
            filtered = ProductKnowledgeFilters(
                data={"name": query}, queryset=base_qs
            ).qs
            slugs = list(filtered.values_list("slug", flat=True))
            self.assertGreater(len(slugs), 0, f"Sin resultados para {query!r}")
            self.assertEqual(
                slugs[0],
                "i-sibo-151",
                f"Esperaba i-sibo-151 en posición #1 para {query!r}, obtuve {slugs}",
            )

        # Multi-word & accent-insensitive search
        for query, expected_slug in (
            ("acetaminofen 500", "i-sibo-151"),
            ("acido clavulanico", "i-sibo-200"),
            ("Paracetamol", "i-sibo-151"),
            ("Acetaminophen", "i-sibo-151"),
        ):
            filtered = ProductKnowledgeFilters(
                data={"name": query}, queryset=base_qs
            ).qs
            slugs = list(filtered.values_list("slug", flat=True))
            self.assertIn(
                expected_slug,
                slugs,
                f"ProductKnowledgeFilters(name={query!r}) no encontró {expected_slug}",
            )

    def test_conservative_merge_force_reconciliation_report_and_read_spec(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            xlsx_path = self._write_sample_xlsx(tmp_path)
            report_path = tmp_path / "skipped.csv"

            # Initial import with skipped report
            call_command(
                "load_sibo_catalog",
                path=str(xlsx_path),
                report_skipped=str(report_path),
            )
            self.assertTrue(report_path.is_file())
            with report_path.open(encoding="utf-8") as fh:
                skipped_rows = list(csv.DictReader(fh))
            self.assertEqual(len(skipped_rows), 10)
            self.assertEqual(
                set(skipped_rows[0].keys()), {"sibo_id", "raw_producto", "reason"}
            )

            # Verify ProductKnowledgeReadSpec.serialize() on every imported record
            for obj in ProductKnowledge.objects.filter(slug__startswith="i-sibo-"):
                serialized = ProductKnowledgeReadSpec.serialize(obj).to_json()
                self.assertEqual(serialized["slug"], obj.slug)
                self.assertTrue(serialized["is_instance_level"])

            # Mutate local alias, manually curated code, and retired status
            pk_151 = ProductKnowledge.objects.get(slug="i-sibo-151")
            pk_151.names = [
                *(pk_151.names or []),
                {"name_type": "alias", "name": "ALIAS LOCAL FARMACIA"},
            ]
            pk_151.status = "retired"
            pk_151.save()

            pk_300 = ProductKnowledge.objects.get(slug="i-sibo-300")
            pk_300.code = {
                "system": "http://www.whocc.no/atc",
                "code": "C10AX99",
                "display": "Curated local code",
            }
            pk_300.save()

            # Pre-existing active SIBO item no longer present in the Excel -> retired
            stale = ProductKnowledge.objects.create(
                facility=None,
                slug=ProductKnowledge.calculate_slug_from_instance("sibo-9999"),
                name="GEL DE ULTRASONIDO VIEJO",
                status="active",
                product_type="medication",
                alternate_identifier="SIBO-9999",
                base_unit={
                    "code": "{count}",
                    "display": "count",
                    "system": "http://unitsofmeasure.org",
                },
            )

            # Conservative re-import (without --force)
            stdout_conservative = io.StringIO()
            call_command(
                "load_sibo_catalog",
                path=str(xlsx_path),
                stdout=stdout_conservative,
            )
            self.assertIn("1 retirados", stdout_conservative.getvalue())

            pk_151.refresh_from_db()
            self.assertEqual(pk_151.status, "retired")
            self.assertIn(
                "ALIAS LOCAL FARMACIA",
                [n["name"] for n in (pk_151.names or [])],
            )

            pk_300.refresh_from_db()
            self.assertEqual(pk_300.code["code"], "C10AX99")

            stale.refresh_from_db()
            self.assertEqual(stale.status, "retired")

            # Re-import WITH --force overwrites status, names, and code
            call_command("load_sibo_catalog", path=str(xlsx_path), force=True)
            pk_151.refresh_from_db()
            self.assertEqual(pk_151.status, "active")
            self.assertNotIn(
                "ALIAS LOCAL FARMACIA",
                [n["name"] for n in (pk_151.names or [])],
            )

            pk_300.refresh_from_db()
            self.assertIsNone(pk_300.code)
