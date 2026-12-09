"""Pure-stdlib SIBO Excel catalog reader, normalizer, filter, and WHO ATC mapper."""

from __future__ import annotations

import posixpath
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

SPREADSHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

ATC_SYSTEM = "http://www.whocc.no/atc"
ATC_CODE_RE = re.compile(r"^[A-Z]\d{2}[A-Z]{2}\d{2}$")
MIN_PRODUCT_NAME_LENGTH = 3
MAX_SIBO_ID_SLUG_LEN = 45
_SLUG_SAFE_RE = re.compile(r"[^a-zA-Z0-9_-]+")

_CELL_COL_RE = re.compile(r"^([A-Z]+)")


def _parse_xml_bytes(data: bytes) -> ET.Element:
    """Parse XML bytes from a local XLSX archive (stdlib-only requirement)."""
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        msg = "XML con declaraciones DTD/ENTITY no permitido."
        raise ValueError(msg)
    return ET.fromstring(data)  # noqa: S314


@dataclass(frozen=True)
class AtcEntry:
    atc_code: str
    display: str
    synonyms: tuple[str, ...]
    is_combination: bool = False


@dataclass(frozen=True)
class ParsedSiboMedication:
    sibo_id: str
    raw_name: str
    normalized_name: str
    name: str
    atc_entry: AtcEntry | None
    concentration: str | None
    presentation: str | None
    dosage_form_code: str | None
    dosage_form_display: str | None
    base_unit_code: str
    names: list[dict[str, str]]


# ---------------------------------------------------------------------------
# Pure-stdlib XLSX reader (zipfile + xml.etree.ElementTree)
# ---------------------------------------------------------------------------


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _normalize_header_token(raw: str) -> str:
    decomposed = unicodedata.normalize("NFKD", (raw or "").replace("\xa0", " "))
    ascii_text = decomposed.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", ascii_text).strip().upper()


def _resolve_first_sheet_path(zf: zipfile.ZipFile) -> str:
    fallback = "xl/worksheets/sheet1.xml"
    names = set(zf.namelist())
    if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
        return fallback

    try:
        wb_root = _parse_xml_bytes(zf.read("xl/workbook.xml"))
        sheet_el = wb_root.find(f".//{{{SPREADSHEET_NS}}}sheets/{{{SPREADSHEET_NS}}}sheet")
        if sheet_el is None:
            return fallback
        rel_id = sheet_el.attrib.get(f"{{{REL_NS}}}id")
        if not rel_id:
            return fallback

        rels_root = _parse_xml_bytes(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in rels_root.findall(f".//{{{PKG_REL_NS}}}Relationship"):
            if rel.attrib.get("Id") == rel_id:
                target = rel.attrib.get("Target", "").strip()
                if not target:
                    break
                if target.startswith("/"):
                    resolved = posixpath.normpath(target.lstrip("/"))
                else:
                    resolved = posixpath.normpath(posixpath.join("xl", target))
                if resolved in names:
                    return resolved
                break
    except ET.ParseError:
        return fallback

    return fallback


def _load_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = _parse_xml_bytes(zf.read("xl/sharedStrings.xml"))
    t_tag = f"{{{SPREADSHEET_NS}}}t"
    strings: list[str] = []
    for si in root.findall(f"{{{SPREADSHEET_NS}}}si"):
        strings.append("".join(el.text or "" for el in si.iter(t_tag)))
    return strings


def _extract_cell_text(cell: ET.Element, shared_strings: list[str]) -> str:
    cell_type = cell.attrib.get("t")
    if cell_type == "inlineStr":
        is_el = cell.find(f"{{{SPREADSHEET_NS}}}is")
        t_tag = f"{{{SPREADSHEET_NS}}}t"
        return "" if is_el is None else "".join(el.text or "" for el in is_el.iter(t_tag))

    v_el = cell.find(f"{{{SPREADSHEET_NS}}}v")
    raw_val = "" if (v_el is None or v_el.text is None) else v_el.text
    if cell_type == "s":
        try:
            idx = int(raw_val.strip())
        except ValueError:
            return ""
        return shared_strings[idx] if 0 <= idx < len(shared_strings) else ""
    return raw_val


def _extract_row_cells(
    row_el: ET.Element, shared_strings: list[str]
) -> dict[int, str]:
    cell_tag = f"{{{SPREADSHEET_NS}}}c"
    col_map: dict[int, str] = {}
    seq_col = 0
    for cell_el in row_el.findall(cell_tag):
        ref = cell_el.attrib.get("r", "")
        match = _CELL_COL_RE.match(ref)
        col_idx = _col_letters_to_index(match.group(1)) if match else seq_col
        seq_col = col_idx + 1
        col_map[col_idx] = _extract_cell_text(cell_el, shared_strings)
    return col_map


def _find_header_columns(
    rows: list[ET.Element], shared_strings: list[str]
) -> tuple[int, int, int]:
    for row_idx, row_el in enumerate(rows[:10]):
        raw_cols = _extract_row_cells(row_el, shared_strings)
        norm_cols = {
            idx: _normalize_header_token(val) for idx, val in raw_cols.items()
        }
        if {"ID", "PRODUCTO"}.issubset(norm_cols.values()):
            id_col = next(idx for idx, tok in norm_cols.items() if tok == "ID")
            prod_col = next(idx for idx, tok in norm_cols.items() if tok == "PRODUCTO")
            return row_idx, id_col, prod_col

    msg = "El archivo XLSX no contiene las columnas requeridas {'ID', 'PRODUCTO'}."
    raise ValueError(msg)


def iter_xlsx_rows(path: Path) -> Iterator[tuple[str, str]]:
    """Stream (id, producto) string pairs from the first worksheet of an .xlsx file."""
    with zipfile.ZipFile(path) as zf:
        shared_strings = _load_shared_strings(zf)
        sheet_path = _resolve_first_sheet_path(zf)
        if sheet_path not in zf.namelist():
            msg = f"No se encontró la hoja principal '{sheet_path}' en {path}"
            raise ValueError(msg)

        sheet_root = _parse_xml_bytes(zf.read(sheet_path))
        row_tag = f"{{{SPREADSHEET_NS}}}row"
        rows = sheet_root.findall(f".//{{{SPREADSHEET_NS}}}sheetData/{row_tag}")
        if not rows:
            msg = "La hoja de cálculo no contiene filas."
            raise ValueError(msg)

        header_row_idx, id_col, prod_col = _find_header_columns(rows, shared_strings)

        for row_el in rows[header_row_idx + 1 :]:
            col_map = _extract_row_cells(row_el, shared_strings)
            yield col_map.get(id_col, "").strip(), col_map.get(prod_col, "")


# ---------------------------------------------------------------------------
# Text normalization & typo fixes
# ---------------------------------------------------------------------------

_TYPO_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bACETAMIBOFEN\b"), "ACETAMINOFEN"),
    (re.compile(r"\bIBUPROFEN\b"), "IBUPROFENO"),
    (re.compile(r"\bFLUMACENIL\b"), "FLUMAZENIL"),
    (re.compile(r"\bCIPROHERTADINA\b"), "CIPROHEPTADINA"),
    (re.compile(r"\bAMOXICILINA\s+CLAVULONATO\b"), "AMOXICILINA CLAVULANATO"),
    (re.compile(r"\bCLAVULONATO\b"), "CLAVULANATO"),
    (re.compile(r"\bACIDO\s+CLAVULONICO\b"), "ACIDO CLAVULANICO"),
    (re.compile(r"\bOMEPRAZOLE\b"), "OMEPRAZOL"),
    (re.compile(r"\bAMOXICILIN\b"), "AMOXICILINA"),
    (re.compile(r"\bAZITROMICIN\b"), "AZITROMICINA"),
    (re.compile(r"\bCEFTRIAXON\b"), "CEFTRIAXONA"),
    (re.compile(r"\bCIPROFLOXACIN\b"), "CIPROFLOXACINA"),
    (re.compile(r"\bMETRONIDAZOLE\b"), "METRONIDAZOL"),
    (re.compile(r"\bDICLOFENACO\b"), "DICLOFENAC"),
)


def normalize_product_text(raw: str) -> str:
    """Normalize SIBO product text to clean uppercase ASCII and fix known typos."""
    cleaned = (raw or "").replace("\xa0", " ").replace("\u200b", " ")
    decomposed = unicodedata.normalize("NFKD", cleaned)
    ascii_text = decomposed.encode("ascii", "ignore").decode("ascii")
    collapsed = re.sub(r"\s+", " ", ascii_text).strip().upper()
    for pattern, replacement in _TYPO_REPLACEMENTS:
        collapsed = pattern.sub(replacement, collapsed)
    return collapsed


# ---------------------------------------------------------------------------
# Non-medication exclusion rules
# ---------------------------------------------------------------------------

_PURE_NUMERIC_RE = re.compile(r"^[\d\s.,/\-+]+$")

_EXCLUSION_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Junk / short internal markers
    re.compile(r"\bTMB\b"),
    # Antibiogram discs & microbiology media
    re.compile(r"\b(?:DISCO|DISCOS|DISC|ANTIBIOGRAMA|ANTIBIOGRAMAS|SENSIDISCO)\b"),
    # Lab reagents, agars, controls, serology, molecular tests
    re.compile(
        r"\b(?:REACTIVO|REACTIVOS|AGAR|CALDO|CONTROL|CONTROLES|CALIBRADOR|"
        r"CALIBRADORES|ELISA|PCR|ANTISUERO|ANTIGENO|ANTICUERPO|COLORANTE|"
        r"TINCION|BUFFER|TAMPON|HEMOCULTIVO|GENOTYPE|ABSAB)\b"
    ),
    re.compile(r"\b(?:TIRA|TIRAS)\s+REACTIVA"),
    re.compile(r"\b(?:TEST|PRUEBA)\s+RAPID[AO]"),
    re.compile(r"\bGENO\s+TYPE\b"),
    re.compile(r"\bMEDIO\s+DE\s+CULTIVO\b"),
    # Kits
    re.compile(r"\bKITS?\b"),
    # Printouts, books, stationery, toys
    re.compile(
        r"\b(?:AFICHE|AFICHES|MANUAL|MANUALES|LIBRO|LIBROS|AGENDA|AGENDAS|"
        r"FOLLETO|FOLLETOS|TRIPTICO|CARTILLA|CUADERNO|BOLIGRAFO|LAPIZ|"
        r"CARPETA|ETIQUETA|ETIQUETAS|FORMULARIO|PLANILLA|CALENDARIO|"
        r"POSTER|PENDON|PANCARTA|JUGETE|JUGUETE)\b"
    ),
    re.compile(r"\bHISTORIA\s+CLINICA\b"),
    re.compile(r"\bBABY\s+WALKER\b"),
    # Electronics, batteries, adapters, cables, sensors, monitors, spare parts
    re.compile(
        r"\b(?:BATERIA|BATERIAS|PILA|PILAS|ADAPTADOR|ADAPTADORES|CABLE|"
        r"CABLES|CABLEADO|SENSOR|SENSORES|MONITOR|MONITORES|ELECTRODO|"
        r"ELECTRODOS|CONECTOR|CONECTORES|INTERRUPTOR|LCD|PROBE|TRANSDUCTOR|"
        r"FUSIBLE|CARGADOR|BOMBILLO|LAMPARA|LED|ABRAZADERA|MANGUERA|"
        r"REPUESTO|ACCESORIO|ACCESORIOS|VALVULA)\b"
    ),
    re.compile(r"\bFUENTE\s+DE\s+(?:PODER|ALIMENTACION)\b"),
    re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:V|VOLT|VOLTIOS)\b"),
    re.compile(r"\b(?:12V|24V|110V|220V|DC|AC)\b.*\b\d+(?:[.,]\d+)?\s*AMP\b"),
    # Implants & osteosynthesis
    re.compile(r"\bOST\d*\b"),
    re.compile(
        r"\b(?:TORNILLO|TORNILLOS|PLACA|PLACAS|CLAVO|CLAVOS|FIJADOR|"
        r"FIJADORES|IMPLANTE|IMPLANTES|PROTESIS|OSTEOSINTESIS|KIRSCHNER|"
        r"INTRAMEDULAR|BROCA|MECHA|GRAPA|GRAPAS)\b"
    ),
    # Sutures
    re.compile(
        r"\b(?:CATGUT|NYLON|SUTURA|SUTURAS|VICRYL|PROLENE|MONOCRYL|"
        r"ETHILON|MERSILENE|DEXON|POLIGLACTINA|POLIDIOXANONA|POLIPROPILENO)\b"
    ),
    re.compile(r"\bACIDO\s+POLIGLICOLICO\b"),
    re.compile(r"\bSEDA\s+(?:QUIRURGICA|NEGRA)\b"),
    # Dental & acrylics
    re.compile(
        r"\b(?:ACRILICO|ACRILICOS|DENTAL|ODONTOLOGIC\w*|AMALGAMA|IONOMERO|"
        r"ALGINATO|BRACKET|BRACKETS|GUTAPERCHA)\b"
    ),
    re.compile(r"\bRESINA\s+(?:COMPOSITE|FOTOCURABLE)\b"),
    re.compile(r"\b(?:YESO|FRESA|CEMENTO)\s+DENTAL\b"),
    # Disposables, medical devices, hospital furniture
    re.compile(
        r"\b(?:JERINGA|JERINGAS|AGUJA|AGUJAS|CATETER|CATETERES|CANULA|"
        r"CANULAS|SONDA|SONDAS|GUANTE|GUANTES|GASA|GASAS|VENDA|VENDAS|"
        r"APOSITO|APOSITOS|MASCARILLA|MASCARILLAS|TAPABOCA|TAPABOCAS|"
        r"BATA|BATAS|GORRO|GORROS|CUBRECALZADO|PIPETA|PIPETAS|MICROPIPETA|"
        r"ESPECULO|BISTURI|LANCETA|LANCETAS|ALGODON|TORUNDA|ESPARADRAPO|"
        r"MICROPORE|MACROGOTERO|MICROGOTERO|SCALP|JELCO|LENCERIA|SABANA|"
        r"MUEBLE|MUEBLES|CAMA|CAMAS|CAMILLA|SILLA|SILLAS|MESA|MESAS|"
        r"ESCRITORIO|ESTANTE|ARCHIVADOR|GABINETE|VITRINA|MULETA|ANDADERA|"
        r"BASTON|TERMOMETRO|TENSIOMETRO|ESTETOSCOPIO|OXIMETRO|GLUCOMETRO|"
        r"NEBULIZADOR|PRESERVATIVO|CONDON|PANAL|CEPILLO|DETERGENTE)\b"
    ),
    re.compile(r"\bBOLSA\s+(?:RECOLECTORA|DE\s+COLOSTOMIA|DE\s+ORINA|PARA)\b"),
    re.compile(
        r"\bTUBO\s+(?:ENDOTRAQUEAL|DE\s+ENSAYO|VACUTAINER|CON|SIN|PARA|DE\s+TRAQUEOSTOMIA)\b"
    ),
    re.compile(r"\bEQUIPO\s+DE\s+(?:INFUSION|VENOCLISIS)\b"),
    re.compile(r"\bLLAVE\s+DE\s+(?:TRES|3)\s+VIAS\b"),
    re.compile(r"\bCAMPO\s+QUIRURGICO\b"),
    re.compile(r"\bBOTAS?\s+QUIRURGICAS?\b"),
    # Labware, disinfectants, ultrasound gels, hygiene, office/industrial supplies
    re.compile(
        r"\b(?:PETRI|PORCELANA|FORMOL|GLUTARALDEHIDO|DESINFECTANTE|CONDUCTOR|"
        r"ECOGRAFIA|ULTRASONIDO|LUBRICANTE|ANTIBACTERIAL|MANILA|SILICA|JABON|"
        r"DETERGENTE|SHAMPOO|CEMENTO|PINTURA|REVELADOR|FIJADOR|CLORO|"
        r"HIPOCLORITO)\b"
    ),
    re.compile(r"\bCREMA\s+DENTAL\b"),
    re.compile(r"\bALCOHOL\s+(?:ABSOLUTO|DE\s+QUEMAR|ISOPROPILICO)\b"),
    re.compile(r"\bAGUA\s+OXIGENADA\b"),
)


def is_excluded_non_medication(norm_upper: str) -> bool:
    """Return True if the normalized SIBO product string is not a medication."""
    if not norm_upper or len(norm_upper) < MIN_PRODUCT_NAME_LENGTH:
        return True
    if _PURE_NUMERIC_RE.match(norm_upper):
        return True
    return any(pattern.search(norm_upper) for pattern in _EXCLUSION_PATTERNS)


# ---------------------------------------------------------------------------
# Curated WHO ATC Catalog (all verified 7-character codes)
# ---------------------------------------------------------------------------

ATC_CATALOG: dict[str, AtcEntry] = {
    # --- Combinations (evaluated first) ---
    "J01CR02": AtcEntry(
        atc_code="J01CR02",
        display="Amoxicillin and beta-lactamase inhibitor",
        synonyms=(
            "Amoxicilina/Ácido clavulánico",
            "Amoxicilina / Acido clavulanico",
            "Amoxicilina Acido clavulanico",
            "Amoxicilina + Acido clavulanico",
            "Amoxicilina/Clavulanato",
            "Amoxicilina Clavulanato",
            "Amoxicilina + Clavulanato",
            "Amoxicillin/Clavulanic acid",
            "Co-amoxiclav",
            "Augmentin",
        ),
        is_combination=True,
    ),
    "J01CR01": AtcEntry(
        atc_code="J01CR01",
        display="Ampicillin and beta-lactamase inhibitor",
        synonyms=(
            "Ampicilina/Sulbactam",
            "Ampicilina / Sulbactam",
            "Ampicilina Sulbactam",
            "Ampicilina + Sulbactam",
            "Ampicillin/Sulbactam",
            "Sultamicilina",
            "Unasyn",
        ),
        is_combination=True,
    ),
    "J01CR05": AtcEntry(
        atc_code="J01CR05",
        display="Piperacillin and beta-lactamase inhibitor",
        synonyms=(
            "Piperacilina/Tazobactam",
            "Piperacilina / Tazobactam",
            "Piperacilina Tazobactam",
            "Piperacilina + Tazobactam",
            "Piperacillin/Tazobactam",
            "Tazocin",
        ),
        is_combination=True,
    ),
    "J01EE01": AtcEntry(
        atc_code="J01EE01",
        display="Sulfamethoxazole and trimethoprim",
        synonyms=(
            "Trimetoprim/Sulfametoxazol",
            "Trimetoprim / Sulfametoxazol",
            "Trimetoprim Sulfametoxazol",
            "Trimetoprima/Sulfametoxazol",
            "Sulfametoxazol/Trimetoprim",
            "Sulfametoxazol Trimetoprim",
            "Sulfamethoxazole/Trimethoprim",
            "Cotrimoxazol",
            "Co-trimoxazole",
            "Bactrim",
        ),
        is_combination=True,
    ),
    "J05AR25": AtcEntry(
        atc_code="J05AR25",
        display="Lamivudine, tenofovir disoproxil and dolutegravir",
        synonyms=(
            "Tenofovir/Lamivudina/Dolutegravir",
            "Tenofovir Lamivudina Dolutegravir",
            "Lamivudina/Tenofovir/Dolutegravir",
            "Dolutegravir/Lamivudina/Tenofovir",
            "Tenofovir/Lamivudine/Dolutegravir",
        ),
        is_combination=True,
    ),
    "J05AR04": AtcEntry(
        atc_code="J05AR04",
        display="Zidovudine, lamivudine and abacavir",
        synonyms=(
            "Abacavir/Lamivudina/Zidovudina",
            "Abacavir Lamivudina Zidovudina",
            "Zidovudina/Lamivudina/Abacavir",
            "Abacavir/Lamivudine/Zidovudine",
            "Trizivir",
        ),
        is_combination=True,
    ),
    "J05AR13": AtcEntry(
        atc_code="J05AR13",
        display="Lamivudine, abacavir and dolutegravir",
        synonyms=(
            "Abacavir/Dolutegravir/Lamivudina",
            "Abacavir/Dolutegravir/Lamivudine",
            "Lamivudina/Abacavir/Dolutegravir",
            "Triumeq",
        ),
        is_combination=True,
    ),
    "J05AR02": AtcEntry(
        atc_code="J05AR02",
        display="Lamivudine and abacavir",
        synonyms=(
            "Abacavir/Lamivudina",
            "Abacavir Lamivudina",
            "Abacavir Sulfato Lamivudina",
            "Lamivudina/Abacavir",
            "Abacavir/Lamivudine",
            "Kivexa",
        ),
        is_combination=True,
    ),
    "J05AR01": AtcEntry(
        atc_code="J05AR01",
        display="Zidovudine and lamivudine",
        synonyms=(
            "Zidovudina/Lamivudina",
            "Zidovudina Lamivudina",
            "Lamivudina/Zidovudina",
            "Zidovudine/Lamivudine",
            "Combivir",
        ),
        is_combination=True,
    ),
    "J05AR03": AtcEntry(
        atc_code="J05AR03",
        display="Tenofovir disoproxil and emtricitabine",
        synonyms=(
            "Emtricitabina/Tenofovir",
            "Tenofovir/Emtricitabina",
            "Emtricitabina Tenofovir",
            "Tenofovir Emtricitabina",
            "Emtricitabine/Tenofovir",
            "Truvada",
        ),
        is_combination=True,
    ),
    "J05AR10": AtcEntry(
        atc_code="J05AR10",
        display="Lopinavir and ritonavir",
        synonyms=(
            "Lopinavir/Ritonavir",
            "Lopinavir Ritonavir",
            "Lopinavir + Ritonavir",
            "Kaletra",
        ),
        is_combination=True,
    ),
    "P01BF01": AtcEntry(
        atc_code="P01BF01",
        display="Artemether and lumefantrine",
        synonyms=(
            "Artemeter/Lumefantrina",
            "Artemeter Lumefantrina",
            "Artemeter + Lumefantrina",
            "Artemether/Lumefantrine",
            "Coartem",
        ),
        is_combination=True,
    ),
    "B03AD03": AtcEntry(
        atc_code="B03AD03",
        display="Ferrous sulfate and folic acid",
        synonyms=(
            "Sulfato ferroso/Ácido fólico",
            "Sulfato ferroso Acido folico",
            "Sulfato ferroso + Acido folico",
            "Hierro/Acido folico",
            "Ferrous sulfate/Folic acid",
        ),
        is_combination=True,
    ),
    "N02AJ06": AtcEntry(
        atc_code="N02AJ06",
        display="Codeine and paracetamol",
        synonyms=(
            "Paracetamol/Codeína",
            "Paracetamol/Codeina",
            "Acetaminofén/Codeína",
            "Acetaminofen/Codeina",
            "Acetaminofen Codeina",
            "Codeine/Paracetamol",
        ),
        is_combination=True,
    ),
    "N01BB52": AtcEntry(
        atc_code="N01BB52",
        display="Lidocaine, combinations",
        synonyms=(
            "Lidocaína/Epinefrina",
            "Lidocaina/Epinefrina",
            "Lidocaina con Epinefrina",
            "Lidocaina Epinefrina",
            "Lidocaína/Adrenalina",
            "Lidocaina/Adrenalina",
            "Lidocaina con Adrenalina",
            "Lidocaine/Epinephrine",
        ),
        is_combination=True,
    ),
    "N01BB58": AtcEntry(
        atc_code="N01BB58",
        display="Articaine, combinations",
        synonyms=(
            "Articaína/Epinefrina",
            "Articaina/Epinefrina",
            "Articaina con Epinefrina",
            "Articaina Epinefrina",
            "Articaína/Adrenalina",
            "Articaina/Adrenalina",
            "Articaina con Adrenalina",
            "Articaine/Epinephrine",
        ),
        is_combination=True,
    ),
    "A10BD02": AtcEntry(
        atc_code="A10BD02",
        display="Metformin and sulfonylureas",
        synonyms=(
            "Glibenclamida/Metformina",
            "Metformina/Glibenclamida",
            "Gliburida/Metformina",
            "Metformina/Gliburida",
            "Glyburide/Metformin",
            "Metformin/Glibenclamide",
        ),
        is_combination=True,
    ),
    "R03AL02": AtcEntry(
        atc_code="R03AL02",
        display="Salbutamol and ipratropium bromide",
        synonyms=(
            "Salbutamol/Ipratropio",
            "Salbutamol/Bromuro de ipratropio",
            "Ipratropio/Salbutamol",
            "Bromuro de ipratropio/Salbutamol",
            "Salbutamol/Ipratropium",
            "Combivent",
        ),
        is_combination=True,
    ),
    "C09DA01": AtcEntry(
        atc_code="C09DA01",
        display="Losartan and diuretics",
        synonyms=(
            "Losartán/Hidroclorotiazida",
            "Losartan/Hidroclorotiazida",
            "Losartan Hidroclorotiazida",
            "Losartan/Hydrochlorothiazide",
        ),
        is_combination=True,
    ),
    "C09BA02": AtcEntry(
        atc_code="C09BA02",
        display="Enalapril and diuretics",
        synonyms=(
            "Enalapril/Hidroclorotiazida",
            "Enalapril Hidroclorotiazida",
            "Enalapril/Hydrochlorothiazide",
        ),
        is_combination=True,
    ),
    "J04AM02": AtcEntry(
        atc_code="J04AM02",
        display="Rifampicin and isoniazid",
        synonyms=(
            "Rifampicina/Isoniazida",
            "Rifampicina Isoniazida",
            "Isoniazida/Rifampicina",
            "Rifampicin/Isoniazid",
        ),
        is_combination=True,
    ),
    "J04AM06": AtcEntry(
        atc_code="J04AM06",
        display="Rifampicin, pyrazinamide, ethambutol and isoniazid",
        synonyms=(
            "Rifampicina/Isoniazida/Pirazinamida/Etambutol",
            "Rifampicina Isoniazida Pirazinamida Etambutol",
        ),
        is_combination=True,
    ),
    # --- Analgesics, antipyretics & NSAIDs ---
    "N02BE01": AtcEntry(
        atc_code="N02BE01",
        display="Paracetamol",
        synonyms=("Paracetamol", "Acetaminofén", "Acetaminofen", "Acetaminophen"),
    ),
    "M01AE01": AtcEntry(
        atc_code="M01AE01",
        display="Ibuprofen",
        synonyms=("Ibuprofeno", "Ibuprofen"),
    ),
    "M01AB05": AtcEntry(
        atc_code="M01AB05",
        display="Diclofenac",
        synonyms=("Diclofenac", "Diclofenaco", "Diclofenac sodico", "Diclofenac potasico"),
    ),
    "M01AE02": AtcEntry(
        atc_code="M01AE02",
        display="Naproxen",
        synonyms=("Naproxeno", "Naproxen"),
    ),
    "M01AE03": AtcEntry(
        atc_code="M01AE03",
        display="Ketoprofen",
        synonyms=("Ketoprofeno", "Ketoprofen"),
    ),
    "M01AB15": AtcEntry(
        atc_code="M01AB15",
        display="Ketorolac",
        synonyms=("Ketorolac", "Ketorolaco"),
    ),
    "M01AC06": AtcEntry(
        atc_code="M01AC06",
        display="Meloxicam",
        synonyms=("Meloxicam",),
    ),
    "M01AH01": AtcEntry(
        atc_code="M01AH01",
        display="Celecoxib",
        synonyms=("Celecoxib",),
    ),
    "N02BB02": AtcEntry(
        atc_code="N02BB02",
        display="Metamizole sodium",
        synonyms=("Metamizol", "Dipirona", "Metamizole"),
    ),
    "B01AC06": AtcEntry(
        atc_code="B01AC06",
        display="Acetylsalicylic acid",
        synonyms=(
            "Ácido acetilsalicílico",
            "Acido acetilsalicilico",
            "Acetylsalicylic acid",
            "Aspirina",
            "Aspirin",
        ),
    ),
    "N02AX02": AtcEntry(
        atc_code="N02AX02",
        display="Tramadol",
        synonyms=("Tramadol",),
    ),
    "N02AA01": AtcEntry(
        atc_code="N02AA01",
        display="Morphine",
        synonyms=("Morfina", "Morphine"),
    ),
    "N01AH01": AtcEntry(
        atc_code="N01AH01",
        display="Fentanyl",
        synonyms=("Fentanilo", "Fentanyl"),
    ),
    "N02AA05": AtcEntry(
        atc_code="N02AA05",
        display="Oxycodone",
        synonyms=("Oxicodona", "Oxycodone"),
    ),
    # --- Antibiotics ---
    "J01CA04": AtcEntry(
        atc_code="J01CA04",
        display="Amoxicillin",
        synonyms=("Amoxicilina", "Amoxicillin"),
    ),
    "J01CA01": AtcEntry(
        atc_code="J01CA01",
        display="Ampicillin",
        synonyms=("Ampicilina", "Ampicillin"),
    ),
    "J01CE08": AtcEntry(
        atc_code="J01CE08",
        display="Benzathine benzylpenicillin",
        synonyms=(
            "Penicilina benzatínica",
            "Penicilina benzatinica",
            "Bencilpenicilina benzatinica",
            "Benzathine benzylpenicillin",
        ),
    ),
    "J01CE01": AtcEntry(
        atc_code="J01CE01",
        display="Benzylpenicillin",
        synonyms=(
            "Penicilina cristalina",
            "Penicilina G",
            "Bencilpenicilina",
            "Benzylpenicillin",
        ),
    ),
    "J01CF04": AtcEntry(
        atc_code="J01CF04",
        display="Oxacillin",
        synonyms=("Oxacilina", "Oxacillin"),
    ),
    "J01DB01": AtcEntry(
        atc_code="J01DB01",
        display="Cefalexin",
        synonyms=("Cefalexina", "Cefalexin", "Cephalexin"),
    ),
    "J01DB04": AtcEntry(
        atc_code="J01DB04",
        display="Cefazolin",
        synonyms=("Cefazolina", "Cefazolin"),
    ),
    "J01DB05": AtcEntry(
        atc_code="J01DB05",
        display="Cefadroxil",
        synonyms=("Cefadroxilo", "Cefadroxil"),
    ),
    "J01DC02": AtcEntry(
        atc_code="J01DC02",
        display="Cefuroxime",
        synonyms=("Cefuroxima", "Cefuroxime"),
    ),
    "J01DD04": AtcEntry(
        atc_code="J01DD04",
        display="Ceftriaxone",
        synonyms=("Ceftriaxona", "Ceftriaxone"),
    ),
    "J01DD01": AtcEntry(
        atc_code="J01DD01",
        display="Cefotaxime",
        synonyms=("Cefotaxima", "Cefotaxime"),
    ),
    "J01DD02": AtcEntry(
        atc_code="J01DD02",
        display="Ceftazidime",
        synonyms=("Ceftazidima", "Ceftazidime"),
    ),
    "J01DD08": AtcEntry(
        atc_code="J01DD08",
        display="Cefixime",
        synonyms=("Cefixima", "Cefixime"),
    ),
    "J01DE01": AtcEntry(
        atc_code="J01DE01",
        display="Cefepime",
        synonyms=("Cefepima", "Cefepime"),
    ),
    "J01DH02": AtcEntry(
        atc_code="J01DH02",
        display="Meropenem",
        synonyms=("Meropenem",),
    ),
    "J01FA10": AtcEntry(
        atc_code="J01FA10",
        display="Azithromycin",
        synonyms=("Azitromicina", "Azithromycin"),
    ),
    "J01FA09": AtcEntry(
        atc_code="J01FA09",
        display="Clarithromycin",
        synonyms=("Claritromicina", "Clarithromycin"),
    ),
    "J01FA01": AtcEntry(
        atc_code="J01FA01",
        display="Erythromycin",
        synonyms=("Eritromicina", "Erythromycin"),
    ),
    "J01FF01": AtcEntry(
        atc_code="J01FF01",
        display="Clindamycin",
        synonyms=("Clindamicina", "Clindamycin"),
    ),
    "J01MA02": AtcEntry(
        atc_code="J01MA02",
        display="Ciprofloxacin",
        synonyms=("Ciprofloxacina", "Ciprofloxacino", "Ciprofloxacin"),
    ),
    "J01MA12": AtcEntry(
        atc_code="J01MA12",
        display="Levofloxacin",
        synonyms=("Levofloxacina", "Levofloxacino", "Levofloxacin"),
    ),
    "J01MA14": AtcEntry(
        atc_code="J01MA14",
        display="Moxifloxacin",
        synonyms=("Moxifloxacina", "Moxifloxacino", "Moxifloxacin"),
    ),
    "J01AA02": AtcEntry(
        atc_code="J01AA02",
        display="Doxycycline",
        synonyms=("Doxiciclina", "Doxycycline"),
    ),
    "J01GB03": AtcEntry(
        atc_code="J01GB03",
        display="Gentamicin",
        synonyms=("Gentamicina", "Gentamicin"),
    ),
    "J01GB06": AtcEntry(
        atc_code="J01GB06",
        display="Amikacin",
        synonyms=("Amikacina", "Amikacin"),
    ),
    "J01XA01": AtcEntry(
        atc_code="J01XA01",
        display="Vancomycin",
        synonyms=("Vancomicina", "Vancomycin"),
    ),
    "J01XD01": AtcEntry(
        atc_code="J01XD01",
        display="Metronidazole",
        synonyms=("Metronidazol", "Metronidazole"),
    ),
    "J01XE01": AtcEntry(
        atc_code="J01XE01",
        display="Nitrofurantoin",
        synonyms=("Nitrofurantoína", "Nitrofurantoina", "Nitrofurantoin"),
    ),
    "J01XX08": AtcEntry(
        atc_code="J01XX08",
        display="Linezolid",
        synonyms=("Linezolid",),
    ),
    # --- Antifungals, antivirals, antiparasitics & antimycobacterials ---
    "J02AC01": AtcEntry(
        atc_code="J02AC01",
        display="Fluconazole",
        synonyms=("Fluconazol", "Fluconazole"),
    ),
    "J02AC02": AtcEntry(
        atc_code="J02AC02",
        display="Itraconazole",
        synonyms=("Itraconazol", "Itraconazole"),
    ),
    "A07AA02": AtcEntry(
        atc_code="A07AA02",
        display="Nystatin",
        synonyms=("Nistatina", "Nystatin"),
    ),
    "D01AC01": AtcEntry(
        atc_code="D01AC01",
        display="Clotrimazole",
        synonyms=("Clotrimazol", "Clotrimazole"),
    ),
    "D01AC08": AtcEntry(
        atc_code="D01AC08",
        display="Ketoconazole",
        synonyms=("Ketoconazol", "Ketoconazole"),
    ),
    "J02AA01": AtcEntry(
        atc_code="J02AA01",
        display="Amphotericin B",
        synonyms=("Anfotericina B", "Amphotericin B"),
    ),
    "J05AB01": AtcEntry(
        atc_code="J05AB01",
        display="Aciclovir",
        synonyms=("Aciclovir", "Acyclovir"),
    ),
    "J05AF06": AtcEntry(
        atc_code="J05AF06",
        display="Abacavir",
        synonyms=("Abacavir",),
    ),
    "J05AF05": AtcEntry(
        atc_code="J05AF05",
        display="Lamivudine",
        synonyms=("Lamivudina", "Lamivudine"),
    ),
    "J05AF01": AtcEntry(
        atc_code="J05AF01",
        display="Zidovudine",
        synonyms=("Zidovudina", "Zidovudine"),
    ),
    "J05AF07": AtcEntry(
        atc_code="J05AF07",
        display="Tenofovir disoproxil",
        synonyms=("Tenofovir", "Tenofovir disoproxil"),
    ),
    "J05AG03": AtcEntry(
        atc_code="J05AG03",
        display="Efavirenz",
        synonyms=("Efavirenz",),
    ),
    "J05AJ03": AtcEntry(
        atc_code="J05AJ03",
        display="Dolutegravir",
        synonyms=("Dolutegravir",),
    ),
    "P02CA03": AtcEntry(
        atc_code="P02CA03",
        display="Albendazole",
        synonyms=("Albendazol", "Albendazole"),
    ),
    "P02CA01": AtcEntry(
        atc_code="P02CA01",
        display="Mebendazole",
        synonyms=("Mebendazol", "Mebendazole"),
    ),
    "P02CF01": AtcEntry(
        atc_code="P02CF01",
        display="Ivermectin",
        synonyms=("Ivermectina", "Ivermectin"),
    ),
    "P01BA01": AtcEntry(
        atc_code="P01BA01",
        display="Chloroquine",
        synonyms=("Cloroquina", "Chloroquine"),
    ),
    "P01BA03": AtcEntry(
        atc_code="P01BA03",
        display="Primaquine",
        synonyms=("Primaquina", "Primaquine"),
    ),
    "J04AB02": AtcEntry(
        atc_code="J04AB02",
        display="Rifampicin",
        synonyms=("Rifampicina", "Rifampicin"),
    ),
    "J04AC01": AtcEntry(
        atc_code="J04AC01",
        display="Isoniazid",
        synonyms=("Isoniazida", "Isoniazid"),
    ),
    "J04AK01": AtcEntry(
        atc_code="J04AK01",
        display="Pyrazinamide",
        synonyms=("Pirazinamida", "Pyrazinamide"),
    ),
    "J04AK02": AtcEntry(
        atc_code="J04AK02",
        display="Ethambutol",
        synonyms=("Etambutol", "Ethambutol"),
    ),
    # --- Gastrointestinal ---
    "A02BC01": AtcEntry(
        atc_code="A02BC01",
        display="Omeprazole",
        synonyms=("Omeprazol", "Omeprazole"),
    ),
    "A02BC02": AtcEntry(
        atc_code="A02BC02",
        display="Pantoprazole",
        synonyms=("Pantoprazol", "Pantoprazole"),
    ),
    "A02BC05": AtcEntry(
        atc_code="A02BC05",
        display="Esomeprazole",
        synonyms=("Esomeprazol", "Esomeprazole"),
    ),
    "A02BC03": AtcEntry(
        atc_code="A02BC03",
        display="Lansoprazole",
        synonyms=("Lansoprazol", "Lansoprazole"),
    ),
    "A02BA02": AtcEntry(
        atc_code="A02BA02",
        display="Ranitidine",
        synonyms=("Ranitidina", "Ranitidine"),
    ),
    "A02BA03": AtcEntry(
        atc_code="A02BA03",
        display="Famotidine",
        synonyms=("Famotidina", "Famotidine"),
    ),
    "A03FA01": AtcEntry(
        atc_code="A03FA01",
        display="Metoclopramide",
        synonyms=("Metoclopramida", "Metoclopramide"),
    ),
    "A04AA01": AtcEntry(
        atc_code="A04AA01",
        display="Ondansetron",
        synonyms=("Ondansetrón", "Ondansetron"),
    ),
    "A03BB01": AtcEntry(
        atc_code="A03BB01",
        display="Butylscopolamine",
        synonyms=("Butilescopolamina", "Hioscina", "Buscapina", "Butylscopolamine"),
    ),
    "A07DA03": AtcEntry(
        atc_code="A07DA03",
        display="Loperamide",
        synonyms=("Loperamida", "Loperamide"),
    ),
    "A06AD11": AtcEntry(
        atc_code="A06AD11",
        display="Lactulose",
        synonyms=("Lactulosa", "Lactulose"),
    ),
    "A02BX02": AtcEntry(
        atc_code="A02BX02",
        display="Sucralfate",
        synonyms=("Sucralfato", "Sucralfate"),
    ),
    # --- Cardiovascular ---
    "C09CA01": AtcEntry(
        atc_code="C09CA01",
        display="Losartan",
        synonyms=("Losartán", "Losartan"),
    ),
    "C09CA03": AtcEntry(
        atc_code="C09CA03",
        display="Valsartan",
        synonyms=("Valsartán", "Valsartan"),
    ),
    "C09CA06": AtcEntry(
        atc_code="C09CA06",
        display="Candesartan",
        synonyms=("Candesartán", "Candesartan"),
    ),
    "C09CA04": AtcEntry(
        atc_code="C09CA04",
        display="Irbesartan",
        synonyms=("Irbesartán", "Irbesartan"),
    ),
    "C09AA02": AtcEntry(
        atc_code="C09AA02",
        display="Enalapril",
        synonyms=("Enalapril",),
    ),
    "C09AA01": AtcEntry(
        atc_code="C09AA01",
        display="Captopril",
        synonyms=("Captopril",),
    ),
    "C09AA03": AtcEntry(
        atc_code="C09AA03",
        display="Lisinopril",
        synonyms=("Lisinopril",),
    ),
    "C08CA01": AtcEntry(
        atc_code="C08CA01",
        display="Amlodipine",
        synonyms=("Amlodipina", "Amlodipino", "Amlodipine"),
    ),
    "C08CA05": AtcEntry(
        atc_code="C08CA05",
        display="Nifedipine",
        synonyms=("Nifedipina", "Nifedipino", "Nifedipine"),
    ),
    "C07AB03": AtcEntry(
        atc_code="C07AB03",
        display="Atenolol",
        synonyms=("Atenolol",),
    ),
    "C07AB02": AtcEntry(
        atc_code="C07AB02",
        display="Metoprolol",
        synonyms=("Metoprolol",),
    ),
    "C07AB07": AtcEntry(
        atc_code="C07AB07",
        display="Bisoprolol",
        synonyms=("Bisoprolol",),
    ),
    "C07AG02": AtcEntry(
        atc_code="C07AG02",
        display="Carvedilol",
        synonyms=("Carvedilol",),
    ),
    "C07AA05": AtcEntry(
        atc_code="C07AA05",
        display="Propranolol",
        synonyms=("Propranolol",),
    ),
    "C03CA01": AtcEntry(
        atc_code="C03CA01",
        display="Furosemide",
        synonyms=("Furosemida", "Furosemide"),
    ),
    "C03AA03": AtcEntry(
        atc_code="C03AA03",
        display="Hydrochlorothiazide",
        synonyms=("Hidroclorotiazida", "Hydrochlorothiazide"),
    ),
    "C03DA01": AtcEntry(
        atc_code="C03DA01",
        display="Spironolactone",
        synonyms=("Espironolactona", "Spironolactone"),
    ),
    "C10AA05": AtcEntry(
        atc_code="C10AA05",
        display="Atorvastatin",
        synonyms=("Atorvastatina", "Atorvastatin"),
    ),
    "C10AA01": AtcEntry(
        atc_code="C10AA01",
        display="Simvastatin",
        synonyms=("Simvastatina", "Simvastatin"),
    ),
    "C10AA07": AtcEntry(
        atc_code="C10AA07",
        display="Rosuvastatin",
        synonyms=("Rosuvastatina", "Rosuvastatin"),
    ),
    "C01AA05": AtcEntry(
        atc_code="C01AA05",
        display="Digoxin",
        synonyms=("Digoxina", "Digoxin"),
    ),
    "C01BD01": AtcEntry(
        atc_code="C01BD01",
        display="Amiodarone",
        synonyms=("Amiodarona", "Amiodarone"),
    ),
    "C01CA24": AtcEntry(
        atc_code="C01CA24",
        display="Epinephrine",
        synonyms=("Epinefrina", "Adrenalina", "Epinephrine", "Adrenaline"),
    ),
    "C01CA03": AtcEntry(
        atc_code="C01CA03",
        display="Norepinephrine",
        synonyms=("Norepinefrina", "Noradrenalina", "Norepinephrine"),
    ),
    "C01CA04": AtcEntry(
        atc_code="C01CA04",
        display="Dopamine",
        synonyms=("Dopamina", "Dopamine"),
    ),
    "C01CA07": AtcEntry(
        atc_code="C01CA07",
        display="Dobutamine",
        synonyms=("Dobutamina", "Dobutamine"),
    ),
    "A03BA01": AtcEntry(
        atc_code="A03BA01",
        display="Atropine",
        synonyms=("Atropina", "Atropine"),
    ),
    "C01EB10": AtcEntry(
        atc_code="C01EB10",
        display="Adenosine",
        synonyms=("Adenosina", "Adenosine"),
    ),
    "C02AB01": AtcEntry(
        atc_code="C02AB01",
        display="Methyldopa",
        synonyms=("Metildopa", "Alfa-metildopa", "Methyldopa"),
    ),
    "C01DA02": AtcEntry(
        atc_code="C01DA02",
        display="Glyceryl trinitrate",
        synonyms=("Nitroglicerina", "Glyceryl trinitrate", "Nitroglycerin"),
    ),
    "C01DA08": AtcEntry(
        atc_code="C01DA08",
        display="Isosorbide dinitrate",
        synonyms=("Dinitrato de isosorbida", "Isosorbida dinitrato", "Isosorbide dinitrate"),
    ),
    # --- Blood & Anticoagulants ---
    "B01AB05": AtcEntry(
        atc_code="B01AB05",
        display="Enoxaparin",
        synonyms=("Enoxaparina", "Enoxaparin"),
    ),
    "B01AB01": AtcEntry(
        atc_code="B01AB01",
        display="Heparin",
        synonyms=("Heparina", "Heparin"),
    ),
    "B01AA03": AtcEntry(
        atc_code="B01AA03",
        display="Warfarin",
        synonyms=("Warfarina", "Warfarin"),
    ),
    "B01AC04": AtcEntry(
        atc_code="B01AC04",
        display="Clopidogrel",
        synonyms=("Clopidogrel",),
    ),
    "B02AA02": AtcEntry(
        atc_code="B02AA02",
        display="Tranexamic acid",
        synonyms=("Ácido tranexámico", "Acido tranexamico", "Tranexamic acid"),
    ),
    "B03BB01": AtcEntry(
        atc_code="B03BB01",
        display="Folic acid",
        synonyms=("Ácido fólico", "Acido folico", "Folic acid"),
    ),
    "B03AA07": AtcEntry(
        atc_code="B03AA07",
        display="Ferrous sulfate",
        synonyms=("Sulfato ferroso", "Ferrous sulfate"),
    ),
    "B03BA01": AtcEntry(
        atc_code="B03BA01",
        display="Cyanocobalamin",
        synonyms=("Cianocobalamina", "Vitamina B12", "Cyanocobalamin"),
    ),
    # --- Endocrine, Diabetes & Corticosteroids ---
    "A10BA02": AtcEntry(
        atc_code="A10BA02",
        display="Metformin",
        synonyms=("Metformina", "Metformin"),
    ),
    "A10BB01": AtcEntry(
        atc_code="A10BB01",
        display="Glibenclamide",
        synonyms=("Glibenclamida", "Gliburida", "Glibenclamide", "Glyburide"),
    ),
    "A10BB12": AtcEntry(
        atc_code="A10BB12",
        display="Glimepiride",
        synonyms=("Glimepirida", "Glimepiride"),
    ),
    "A10AC01": AtcEntry(
        atc_code="A10AC01",
        display="Insulin (human) NPH",
        synonyms=("Insulina NPH", "Insulin NPH", "Insulina isofana"),
    ),
    "A10AE04": AtcEntry(
        atc_code="A10AE04",
        display="Insulin glargine",
        synonyms=("Insulina glargina", "Insulin glargine"),
    ),
    "A10AB01": AtcEntry(
        atc_code="A10AB01",
        display="Insulin (human)",
        synonyms=("Insulina cristalina", "Insulina regular", "Insulina humana"),
    ),
    "H03AA01": AtcEntry(
        atc_code="H03AA01",
        display="Levothyroxine sodium",
        synonyms=("Levotiroxina", "Levothyroxine"),
    ),
    "H02AB02": AtcEntry(
        atc_code="H02AB02",
        display="Dexamethasone",
        synonyms=("Dexametasona", "Dexamethasone"),
    ),
    "H02AB09": AtcEntry(
        atc_code="H02AB09",
        display="Hydrocortisone",
        synonyms=("Hidrocortisona", "Hydrocortisone"),
    ),
    "H02AB07": AtcEntry(
        atc_code="H02AB07",
        display="Prednisone",
        synonyms=("Prednisona", "Prednisone"),
    ),
    "H02AB06": AtcEntry(
        atc_code="H02AB06",
        display="Prednisolone",
        synonyms=("Prednisolona", "Prednisolone"),
    ),
    "H02AB04": AtcEntry(
        atc_code="H02AB04",
        display="Methylprednisolone",
        synonyms=("Metilprednisolona", "Methylprednisolone"),
    ),
    "H02AB01": AtcEntry(
        atc_code="H02AB01",
        display="Betamethasone",
        synonyms=("Betametasona", "Betamethasone"),
    ),
    "H01BB02": AtcEntry(
        atc_code="H01BB02",
        display="Oxytocin",
        synonyms=("Oxitocina", "Oxytocin"),
    ),
    "G02AD06": AtcEntry(
        atc_code="G02AD06",
        display="Misoprostol",
        synonyms=("Misoprostol",),
    ),
    # --- Respiratory & Allergy ---
    "R03AC02": AtcEntry(
        atc_code="R03AC02",
        display="Salbutamol",
        synonyms=("Salbutamol", "Albuterol"),
    ),
    "R03BB01": AtcEntry(
        atc_code="R03BB01",
        display="Ipratropium bromide",
        synonyms=("Bromuro de ipratropio", "Ipratropio", "Ipratropium bromide"),
    ),
    "R03BA02": AtcEntry(
        atc_code="R03BA02",
        display="Budesonide",
        synonyms=("Budesonida", "Budesonide"),
    ),
    "R03BA01": AtcEntry(
        atc_code="R03BA01",
        display="Beclometasone",
        synonyms=("Beclometasona", "Beclometasone", "Beclomethasone"),
    ),
    "R03BA05": AtcEntry(
        atc_code="R03BA05",
        display="Fluticasone",
        synonyms=("Fluticasona", "Fluticasone"),
    ),
    "R03DC03": AtcEntry(
        atc_code="R03DC03",
        display="Montelukast",
        synonyms=("Montelukast",),
    ),
    "R03DA05": AtcEntry(
        atc_code="R03DA05",
        display="Aminophylline",
        synonyms=("Aminofilina", "Aminophylline"),
    ),
    "R06AX13": AtcEntry(
        atc_code="R06AX13",
        display="Loratadine",
        synonyms=("Loratadina", "Loratadine"),
    ),
    "R06AE07": AtcEntry(
        atc_code="R06AE07",
        display="Cetirizine",
        synonyms=("Cetirizina", "Cetirizine"),
    ),
    "R06AX27": AtcEntry(
        atc_code="R06AX27",
        display="Desloratadine",
        synonyms=("Desloratadina", "Desloratadine"),
    ),
    "R06AB04": AtcEntry(
        atc_code="R06AB04",
        display="Chlorphenamine",
        synonyms=("Clorfenamina", "Clorfeniramina", "Chlorphenamine", "Chlorpheniramine"),
    ),
    "R06AA02": AtcEntry(
        atc_code="R06AA02",
        display="Diphenhydramine",
        synonyms=("Difenhidramina", "Diphenhydramine"),
    ),
    "R06AX02": AtcEntry(
        atc_code="R06AX02",
        display="Cyproheptadine",
        synonyms=("Ciproheptadina", "Cyproheptadine"),
    ),
    "R05CB01": AtcEntry(
        atc_code="R05CB01",
        display="Acetylcysteine",
        synonyms=("Acetilcisteína", "Acetilcisteina", "N-acetilcisteina", "Acetylcysteine"),
    ),
    "R05CB06": AtcEntry(
        atc_code="R05CB06",
        display="Ambroxol",
        synonyms=("Ambroxol",),
    ),
    # --- CNS, Neurology, Psychiatry, Anesthesia & Antidotes ---
    "N05BA01": AtcEntry(
        atc_code="N05BA01",
        display="Diazepam",
        synonyms=("Diazepam",),
    ),
    "N05CD08": AtcEntry(
        atc_code="N05CD08",
        display="Midazolam",
        synonyms=("Midazolam",),
    ),
    "N05BA06": AtcEntry(
        atc_code="N05BA06",
        display="Lorazepam",
        synonyms=("Lorazepam",),
    ),
    "N03AE01": AtcEntry(
        atc_code="N03AE01",
        display="Clonazepam",
        synonyms=("Clonazepam",),
    ),
    "N05BA12": AtcEntry(
        atc_code="N05BA12",
        display="Alprazolam",
        synonyms=("Alprazolam",),
    ),
    "N03AB02": AtcEntry(
        atc_code="N03AB02",
        display="Phenytoin",
        synonyms=("Fenitoína", "Fenitoina", "Difenilhidantoina", "Phenytoin"),
    ),
    "N03AF01": AtcEntry(
        atc_code="N03AF01",
        display="Carbamazepine",
        synonyms=("Carbamazepina", "Carbamazepine"),
    ),
    "N03AG01": AtcEntry(
        atc_code="N03AG01",
        display="Valproic acid",
        synonyms=("Ácido valproico", "Acido valproico", "Valproato", "Valproic acid"),
    ),
    "N03AX14": AtcEntry(
        atc_code="N03AX14",
        display="Levetiracetam",
        synonyms=("Levetiracetam",),
    ),
    "N03AA02": AtcEntry(
        atc_code="N03AA02",
        display="Phenobarbital",
        synonyms=("Fenobarbital", "Phenobarbital"),
    ),
    "N03AX12": AtcEntry(
        atc_code="N03AX12",
        display="Gabapentin",
        synonyms=("Gabapentina", "Gabapentin"),
    ),
    "N03AX16": AtcEntry(
        atc_code="N03AX16",
        display="Pregabalin",
        synonyms=("Pregabalina", "Pregabalin"),
    ),
    "N05AD01": AtcEntry(
        atc_code="N05AD01",
        display="Haloperidol",
        synonyms=("Haloperidol",),
    ),
    "N05AX08": AtcEntry(
        atc_code="N05AX08",
        display="Risperidone",
        synonyms=("Risperidona", "Risperidone"),
    ),
    "N05AH03": AtcEntry(
        atc_code="N05AH03",
        display="Olanzapine",
        synonyms=("Olanzapina", "Olanzapine"),
    ),
    "N05AH04": AtcEntry(
        atc_code="N05AH04",
        display="Quetiapine",
        synonyms=("Quetiapina", "Quetiapine"),
    ),
    "N06AB06": AtcEntry(
        atc_code="N06AB06",
        display="Sertraline",
        synonyms=("Sertralina", "Sertraline"),
    ),
    "N06AB03": AtcEntry(
        atc_code="N06AB03",
        display="Fluoxetine",
        synonyms=("Fluoxetina", "Fluoxetine"),
    ),
    "N06AA09": AtcEntry(
        atc_code="N06AA09",
        display="Amitriptyline",
        synonyms=("Amitriptilina", "Amitriptyline"),
    ),
    "N01BB02": AtcEntry(
        atc_code="N01BB02",
        display="Lidocaine",
        synonyms=("Lidocaína", "Lidocaina", "Lidocaine"),
    ),
    "N01BB01": AtcEntry(
        atc_code="N01BB01",
        display="Bupivacaine",
        synonyms=("Bupivacaína", "Bupivacaina", "Bupivacaine"),
    ),
    "N01BB08": AtcEntry(
        atc_code="N01BB08",
        display="Articaine",
        synonyms=("Articaína", "Articaina", "Articaine"),
    ),
    "N01AX10": AtcEntry(
        atc_code="N01AX10",
        display="Propofol",
        synonyms=("Propofol",),
    ),
    "N01AX03": AtcEntry(
        atc_code="N01AX03",
        display="Ketamine",
        synonyms=("Ketamina", "Ketamine"),
    ),
    "V03AB25": AtcEntry(
        atc_code="V03AB25",
        display="Flumazenil",
        synonyms=("Flumazenil", "Flumazenilo"),
    ),
    "V03AB15": AtcEntry(
        atc_code="V03AB15",
        display="Naloxone",
        synonyms=("Naloxona", "Naloxone"),
    ),
    # --- Electrolytes, IV Fluids & Vitamins ---
    "B05BB01": AtcEntry(
        atc_code="B05BB01",
        display="Electrolytes",
        synonyms=(
            "Solucion fisiologica",
            "Solución fisiológica",
            "Cloruro de sodio 0.9%",
            "Cloruro de sodio 0,9%",
            "Ringer lactato",
        ),
    ),
    "B05BA03": AtcEntry(
        atc_code="B05BA03",
        display="Carbohydrates",
        synonyms=("Dextrosa", "Solucion glucosada", "Dextrose"),
    ),
    "B05XA01": AtcEntry(
        atc_code="B05XA01",
        display="Potassium chloride",
        synonyms=("Cloruro de potasio", "Potassium chloride"),
    ),
    "B05XA05": AtcEntry(
        atc_code="B05XA05",
        display="Magnesium sulfate",
        synonyms=("Sulfato de magnesio", "Magnesium sulfate"),
    ),
    "B05XA02": AtcEntry(
        atc_code="B05XA02",
        display="Sodium bicarbonate",
        synonyms=("Bicarbonato de sodio", "Sodium bicarbonate"),
    ),
    "A12AA03": AtcEntry(
        atc_code="A12AA03",
        display="Calcium gluconate",
        synonyms=("Gluconato de calcio", "Calcium gluconate"),
    ),
    "A11GA01": AtcEntry(
        atc_code="A11GA01",
        display="Ascorbic acid (vitamin C)",
        synonyms=("Ácido ascórbico", "Acido ascorbico", "Vitamina C", "Ascorbic acid"),
    ),
    "A11DA01": AtcEntry(
        atc_code="A11DA01",
        display="Thiamine (vitamin B1)",
        synonyms=("Tiamina", "Vitamina B1", "Thiamine"),
    ),
    "A11HA02": AtcEntry(
        atc_code="A11HA02",
        display="Pyridoxine (vitamin B6)",
        synonyms=("Piridoxina", "Vitamina B6", "Pyridoxine"),
    ),
    "A11CC05": AtcEntry(
        atc_code="A11CC05",
        display="Colecalciferol",
        synonyms=("Colecalciferol", "Vitamina D3", "Cholecalciferol"),
    ),
}


def _normalize_synonym_key(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_text = decomposed.encode("ascii", "ignore").decode("ascii").upper()
    return re.sub(r"\s+", " ", ascii_text).strip()


def _build_matcher_index() -> tuple[
    list[tuple[re.Pattern[str], AtcEntry]],
    list[tuple[re.Pattern[str], AtcEntry]],
]:
    """Build compiled regex matchers split into combinations and singles, longest first."""
    comb_items: list[tuple[int, re.Pattern[str], AtcEntry]] = []
    single_items: list[tuple[int, re.Pattern[str], AtcEntry]] = []
    seen_terms: set[tuple[str, str]] = set()
    for entry in ATC_CATALOG.values():
        candidate_terms = (*entry.synonyms, entry.display)
        for term in candidate_terms:
            norm = _normalize_synonym_key(term)
            if not norm or (entry.atc_code, norm) in seen_terms:
                continue
            seen_terms.add((entry.atc_code, norm))
            # Allow flexible separator (/ or + or whitespace) for combination terms
            if entry.is_combination:
                escaped = re.escape(norm)
                escaped = re.sub(r"\\/|\\\+|\\ ", r"[\\s/+\\-]+", escaped)
                pattern = re.compile(rf"(?<![A-Z0-9]){escaped}(?![A-Z0-9])")
                comb_items.append((len(norm), pattern, entry))
            else:
                pattern = re.compile(rf"(?<![A-Z0-9]){re.escape(norm)}(?![A-Z0-9])")
                single_items.append((len(norm), pattern, entry))

    comb_items.sort(key=lambda item: item[0], reverse=True)
    single_items.sort(key=lambda item: item[0], reverse=True)
    return (
        [(pattern, entry) for _, pattern, entry in comb_items],
        [(pattern, entry) for _, pattern, entry in single_items],
    )


_ATC_COMBINATION_MATCHERS, _ATC_SINGLE_MATCHERS = _build_matcher_index()

# Extra multi-token combination checks where ingredients may have doses in between,
# e.g. "ABACAVIR 300 MG LAMIVUDINA 150 MG ZIDOVUDINA 300 MG"
_COMBINATION_TOKEN_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("RIFAMPICINA", "ISONIAZIDA", "PIRAZINAMIDA", "ETAMBUTOL"), "J04AM06"),
    (("TENOFOVIR", "LAMIVUDINA", "DOLUTEGRAVIR"), "J05AR25"),
    (("ABACAVIR", "LAMIVUDINA", "ZIDOVUDINA"), "J05AR04"),
    (("ABACAVIR", "DOLUTEGRAVIR", "LAMIVUDIN"), "J05AR13"),
    (("AMOXICILINA", "CLAVU"), "J01CR02"),
    (("AMPICILINA", "SULBACTAM"), "J01CR01"),
    (("PIPERACILINA", "TAZOBACTAM"), "J01CR05"),
    (("TRIMETOPRIM", "SULFAMETOXAZOL"), "J01EE01"),
    (("ABACAVIR", "LAMIVUDIN"), "J05AR02"),
    (("ZIDOVUDINA", "LAMIVUDIN"), "J05AR01"),
    (("EMTRICITABINA", "TENOFOVIR"), "J05AR03"),
    (("LOPINAVIR", "RITONAVIR"), "J05AR10"),
    (("ARTEMETER", "LUMEFANTRINA"), "P01BF01"),
    (("SULFATO FERROSO", "ACIDO FOLICO"), "B03AD03"),
    (("PARACETAMOL", "CODEINA"), "N02AJ06"),
    (("ACETAMINOFEN", "CODEINA"), "N02AJ06"),
    (("LIDOCAINA", "EPINEFRINA"), "N01BB52"),
    (("LIDOCAINA", "ADRENALINA"), "N01BB52"),
    (("ARTICAINA", "EPINEFRINA"), "N01BB58"),
    (("ARTICAINA", "ADRENALINA"), "N01BB58"),
    (("GLIBENCLAMIDA", "METFORMINA"), "A10BD02"),
    (("GLIBURIDA", "METFORMINA"), "A10BD02"),
    (("SALBUTAMOL", "IPRATROPIO"), "R03AL02"),
    (("LOSARTAN", "HIDROCLOROTIAZIDA"), "C09DA01"),
    (("ENALAPRIL", "HIDROCLOROTIAZIDA"), "C09BA02"),
    (("RIFAMPICINA", "ISONIAZIDA"), "J04AM02"),
)


_NEGATED_INGREDIENT_RE = re.compile(
    r"\bSIN\s+(?:EPINEFRINA|ADRENALINA|CONSERVANTES|PARABENOS)\b"
)


def match_atc_entry(norm_upper: str) -> AtcEntry | None:
    """Match a normalized product name against WHO ATC combinations then singles.

    Fail-closed: if 2+ distinct single-drug ATC entries match without an explicit
    combination rule, return None rather than misclassifying a combination.
    """
    match_text = _NEGATED_INGREDIENT_RE.sub(" ", norm_upper)
    for required_tokens, atc_code in _COMBINATION_TOKEN_RULES:
        if all(token in match_text for token in required_tokens):
            return ATC_CATALOG[atc_code]

    for pattern, entry in _ATC_COMBINATION_MATCHERS:
        if pattern.search(match_text):
            return entry

    matched_singles: dict[str, AtcEntry] = {}
    matched_spans: list[tuple[int, int]] = []
    for pattern, entry in _ATC_SINGLE_MATCHERS:
        if entry.atc_code in matched_singles:
            continue
        match = pattern.search(match_text)
        if not match:
            continue
        start, end = match.span()
        if any(s <= start and end <= e for s, e in matched_spans):
            continue
        matched_spans.append((start, end))
        matched_singles[entry.atc_code] = entry
        if len(matched_singles) > 1:
            return None

    if len(matched_singles) == 1:
        return next(iter(matched_singles.values()))
    return None


# ---------------------------------------------------------------------------
# Concentration & presentation/dosage-form extraction
# ---------------------------------------------------------------------------

_CONCENTRATION_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Ratios like 120MG/5ML, 500MG/125MG, 20MG/ML, 0,5 MG / 2 ML
    re.compile(
        r"\b\d+(?:[.,]\d+)?\s*(?:MG|MCG|UG|G|GR|MEQ|MMOL|U\.?\s*I\.?|I\.?\s*U\.?)"
        r"\s*/\s*\d*(?:[.,]\d+)?\s*(?:ML|L|G|MG|MCG|UG|DOSIS)(?!\w)"
    ),
    # International units with optional thousands separators: 1.000.000 U.I., 500UI
    re.compile(r"\b\d+(?:[.,]\d+)*\s*(?:U\.?\s*I\.?|I\.?\s*U\.?)(?!\w)"),
    # Percentages: 1%, 0,9%, 0.5 %
    re.compile(r"\b\d+(?:[.,]\d+)?\s*%(?!\w)"),
    # Simple mass/molar strengths: 500MG, 0,5MG, 1G, 250MCG, 40MEQ
    re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:MG|MCG|UG|GR|G|MEQ|MMOL)(?!\w)"),
)


def extract_concentration(norm_upper: str) -> str | None:
    """Extract the primary concentration/strength string from a normalized product name."""
    for pattern in _CONCENTRATION_PATTERNS:
        match = pattern.search(norm_upper)
        if match:
            return re.sub(r"\s+", " ", match.group(0)).strip()
    return None


_PRESENTATION_FORM_RULES: tuple[
    tuple[re.Pattern[str], str, str | None, str | None, str], ...
] = (
    (
        re.compile(r"\b(?:TABLETA|TABLETAS|TAB)\b"),
        "Tableta",
        "tableta",
        "Tableta",
        "{tbl}",
    ),
    (
        re.compile(r"\b(?:COMPRIMIDO|COMPRIMIDOS|COMP)\b"),
        "Comprimido",
        "comprimido",
        "Comprimido",
        "{tbl}",
    ),
    (
        re.compile(r"\b(?:GRAGEA|GRAGEAS)\b"),
        "Gragea",
        "gragea",
        "Gragea",
        "{tbl}",
    ),
    (
        re.compile(r"\b(?:CAPSULA|CAPSULAS|CAPS|CAP)\b"),
        "Cápsula",
        "capsula",
        "Cápsula",
        "{tbl}",
    ),
    (
        re.compile(r"\b(?:FRASCO\s+AMPOLLA|FCO\s+AMP|VIAL|POLVO\s+LIOFILIZADO|INYECTABLE|INY)\b"),
        "Frasco ampolla",
        "solucion_inyectable",
        "Solución inyectable",
        "{count}",
    ),
    (
        re.compile(r"\b(?:AMPOLLA|AMPOLLAS|AMP)\b"),
        "Ampolla",
        "solucion_inyectable",
        "Solución inyectable",
        "{count}",
    ),
    (
        re.compile(r"\b(?:SUSPENSION|SUSP)\b"),
        "Suspensión",
        "suspension",
        "Suspensión",
        "{count}",
    ),
    (
        re.compile(r"\b(?:JARABE|JBE)\b"),
        "Jarabe",
        "jarabe",
        "Jarabe",
        "{count}",
    ),
    (
        re.compile(r"\bSOLUCION\s+ORAL\b"),
        "Solución oral",
        "solucion_oral",
        "Solución oral",
        "{count}",
    ),
    (
        re.compile(r"\b(?:SOLUCION\s+OFTALMICA|GOTAS\s+OFTALMICAS|COLIRIO)\b"),
        "Solución oftálmica",
        "solucion_oftalmica",
        "Solución oftálmica",
        "{count}",
    ),
    (
        re.compile(r"\bSOLUCION\s+TOPICA\b"),
        "Solución tópica",
        "solucion_topica",
        "Solución tópica",
        "{count}",
    ),
    (
        re.compile(r"\b(?:SOLUCION|SOL)\b"),
        "Solución",
        "solucion",
        "Solución",
        "{count}",
    ),
    (
        re.compile(r"\b(?:GOTAS|GTS)\b"),
        "Gotas",
        "gotas",
        "Gotas",
        "{count}",
    ),
    (
        re.compile(r"\bCREMA\b"),
        "Crema",
        "crema",
        "Crema",
        "{count}",
    ),
    (
        re.compile(r"\b(?:UNGUENTO|POMADA)\b"),
        "Ungüento",
        "unguento",
        "Ungüento",
        "{count}",
    ),
    (
        re.compile(r"\bGEL\b"),
        "Gel",
        "gel",
        "Gel",
        "{count}",
    ),
    (
        re.compile(r"\bLOCION\b"),
        "Loción",
        "locion",
        "Loción",
        "{count}",
    ),
    (
        re.compile(r"\b(?:SPRAY|AEROSOL|INHALADOR|INH)\b"),
        "Aerosol",
        "aerosol",
        "Aerosol",
        "{count}",
    ),
    (
        re.compile(r"\b(?:SUPOSITORIO|SUPOSITORIOS)\b"),
        "Supositorio",
        "supositorio",
        "Supositorio",
        "{count}",
    ),
    (
        re.compile(r"\b(?:OVULO|OVULOS)\b"),
        "Óvulo",
        "ovulo",
        "Óvulo",
        "{count}",
    ),
    (
        re.compile(r"\b(?:POLVO|SOBRES)\b"),
        "Polvo",
        "polvo",
        "Polvo",
        "{count}",
    ),
    (
        re.compile(r"\b(?:PARCHE|PARCHES)\b"),
        "Parche",
        "parche",
        "Parche",
        "{count}",
    ),
    (
        re.compile(r"\b(?:FRASCO|FCO)\b"),
        "Frasco",
        None,
        None,
        "{count}",
    ),
)


def extract_presentation_and_form(
    norm_upper: str,
) -> tuple[str | None, str | None, str | None, str]:
    """Return (presentation, dosage_form_code, dosage_form_display, base_unit_code)."""
    for pattern, presentation, form_code, form_display, base_unit in _PRESENTATION_FORM_RULES:
        if pattern.search(norm_upper):
            return presentation, form_code, form_display, base_unit
    return None, None, None, "{count}"


# ---------------------------------------------------------------------------
# Row classification & parsing
# ---------------------------------------------------------------------------


def _build_alias_names(
    display_name: str, normalized_name: str, atc_entry: AtcEntry | None
) -> list[dict[str, str]]:
    seen: set[str] = {display_name.casefold()}
    aliases: list[dict[str, str]] = []

    def _add(candidate: str) -> None:
        cleaned = candidate.strip()
        if not cleaned:
            return
        key = cleaned.casefold()
        if key in seen:
            return
        seen.add(key)
        aliases.append({"name_type": "alias", "name": cleaned})

    if normalized_name:
        _add(normalized_name)
    if atc_entry is not None:
        _add(atc_entry.display)
        for synonym in atc_entry.synonyms:
            _add(synonym)

    return aliases


def _sanitize_sibo_id(sibo_id: str) -> str:
    clean_id = (sibo_id or "").strip()
    if clean_id.endswith(".0") and clean_id[:-2].isdigit():
        clean_id = clean_id[:-2]
    return _SLUG_SAFE_RE.sub("-", clean_id).strip("-_")[:MAX_SIBO_ID_SLUG_LEN]


def explain_sibo_skip_reason(sibo_id: str, raw_producto: str) -> str:
    """Return a short machine-readable reason why a SIBO row was skipped."""
    if not _sanitize_sibo_id(sibo_id):
        return "invalid_or_empty_id"
    clean_raw = re.sub(r"\s+", " ", (raw_producto or "").replace("\xa0", " ")).strip()
    norm_upper = normalize_product_text(clean_raw)
    if is_excluded_non_medication(norm_upper):
        return "excluded_non_medication"
    atc_entry = match_atc_entry(norm_upper)
    concentration = extract_concentration(norm_upper)
    _, form_code, _, _ = extract_presentation_and_form(norm_upper)
    if atc_entry is None and (form_code is None or concentration is None):
        return "no_atc_and_missing_form_or_concentration"
    return "skipped"


def classify_and_parse_sibo_row(
    sibo_id: str, raw_producto: str
) -> ParsedSiboMedication | None:
    """Classify a SIBO catalog row; return ParsedSiboMedication or None if excluded."""
    clean_id = _sanitize_sibo_id(sibo_id)
    if not clean_id:
        return None

    clean_raw = re.sub(r"\s+", " ", (raw_producto or "").replace("\xa0", " ")).strip()
    norm_upper = normalize_product_text(clean_raw)
    if is_excluded_non_medication(norm_upper):
        return None

    atc_entry = match_atc_entry(norm_upper)
    concentration = extract_concentration(norm_upper)
    presentation, form_code, form_display, base_unit_code = (
        extract_presentation_and_form(norm_upper)
    )
    if atc_entry is None and (form_code is None or concentration is None):
        return None
    display_name = clean_raw[:255]
    names = _build_alias_names(display_name, norm_upper[:255], atc_entry)

    return ParsedSiboMedication(
        sibo_id=clean_id,
        raw_name=clean_raw,
        normalized_name=norm_upper,
        name=display_name,
        atc_entry=atc_entry,
        concentration=concentration,
        presentation=presentation,
        dosage_form_code=form_code,
        dosage_form_display=form_display,
        base_unit_code=base_unit_code,
        names=names,
    )
