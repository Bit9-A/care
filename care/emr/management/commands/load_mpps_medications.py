from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from care.emr.models.organization import Organization
from care.emr.models.product_knowledge import ProductKnowledge
from care.emr.models.resource_category import ResourceCategory
from care.facility.models.facility import Facility

SPNS_SUPPLIERS = [
    ("SEFAR / Dotación MPPS", "Servicio Autónomo de Elaboraciones Farmacéuticas — Dotación oficial MPPS"),
    ("Corposalud Táchira", "Corporación de Salud del Estado Táchira"),
    ("MPPS — Almacén Regional", "Ministerio del Poder Popular para la Salud"),
    ("Carga Inicial de Inventario", "Registro de existencias iniciales del establecimiento"),
    ("Donación Humanitaria", "Donaciones institucionales / OPS / UNICEF / ONG"),
]

UCUM_TABLET = {
    "code": "{tbl}",
    "display": "tablets",
    "system": "http://unitsofmeasure.org",
}
UCUM_ML = {
    "code": "mL",
    "display": "milliliter",
    "system": "http://unitsofmeasure.org",
}
UCUM_COUNT = {
    "code": "{count}",
    "display": "count",
    "system": "http://unitsofmeasure.org",
}

MPPS_CATEGORIES = [
    ("mpps-analgesicos", "Analgésicos y Antipiréticos"),
    ("mpps-antibioticos", "Antibióticos"),
    ("mpps-cardiovasculares", "Antihipertensivos y Cardiovasculares"),
    ("mpps-antidiabeticos", "Antidiabéticos"),
    ("mpps-gastro-resp", "Gastrointestinal y Respiratorio"),
    ("mpps-prenatal-sol", "Prenatal, Vitaminas y Soluciones"),
    ("mpps-psicotropicos", "Psicotrópicos y Estupefacientes (MPPS)"),
]

MPPS_MEDICATIONS = [
    # Analgésicos y Antipiréticos
    ("mpps-analgesicos", "paracetamol-500mg-tab", "Paracetamol (Acetaminofén) 500mg Tableta", UCUM_TABLET, 50, "MPPS-001"),
    ("mpps-analgesicos", "ibuprofeno-400mg-tab", "Ibuprofeno 400mg Tableta", UCUM_TABLET, 40, "MPPS-002"),
    ("mpps-analgesicos", "diclofenac-50mg-tab", "Diclofenac Sódico 50mg Tableta", UCUM_TABLET, 30, "MPPS-003"),
    ("mpps-analgesicos", "dipirona-ampolla", "Dipirona (Metamizol) 500mg/mL Ampolla", UCUM_COUNT, 20, "MPPS-004"),
    # Antibióticos
    ("mpps-antibioticos", "amoxicilina-500mg-cap", "Amoxicilina 500mg Cápsula", UCUM_TABLET, 40, "MPPS-010"),
    ("mpps-antibioticos", "azitromicina-500mg-tab", "Azitromicina 500mg Tableta", UCUM_TABLET, 20, "MPPS-011"),
    ("mpps-antibioticos", "cefadroxilo-500mg-cap", "Cefadroxilo 500mg Cápsula", UCUM_TABLET, 25, "MPPS-012"),
    ("mpps-antibioticos", "ciprofloxacina-500mg-tab", "Ciprofloxacina 500mg Tableta", UCUM_TABLET, 25, "MPPS-013"),
    ("mpps-antibioticos", "metronidazol-500mg-tab", "Metronidazol 500mg Tableta", UCUM_TABLET, 30, "MPPS-014"),
    # Antihipertensivos y Cardiovasculares
    ("mpps-cardiovasculares", "losartan-50mg-tab", "Losartán Potásico 50mg Tableta", UCUM_TABLET, 60, "MPPS-020"),
    ("mpps-cardiovasculares", "enalapril-20mg-tab", "Enalapril 20mg Tableta", UCUM_TABLET, 50, "MPPS-021"),
    ("mpps-cardiovasculares", "amlodipina-5mg-tab", "Amlodipina 5mg Tableta", UCUM_TABLET, 50, "MPPS-022"),
    ("mpps-cardiovasculares", "hidroclorotiazida-25mg", "Hidroclorotiazida 25mg Tableta", UCUM_TABLET, 40, "MPPS-023"),
    ("mpps-cardiovasculares", "acido-acetilsalicilico-81", "Ácido Acetilsalicílico 81mg Tableta", UCUM_TABLET, 50, "MPPS-024"),
    # Antidiabéticos
    ("mpps-antidiabeticos", "metformina-850mg-tab", "Metformina 850mg Tableta", UCUM_TABLET, 60, "MPPS-030"),
    ("mpps-antidiabeticos", "glibenclamida-5mg-tab", "Glibenclamida 5mg Tableta", UCUM_TABLET, 40, "MPPS-031"),
    ("mpps-antidiabeticos", "insulina-nph-100ui", "Insulina NPH 100 UI/mL Frasco", UCUM_COUNT, 10, "MPPS-032"),
    # Gastrointestinal y Respiratorio
    ("mpps-gastro-resp", "omeprazol-20mg-cap", "Omeprazol 20mg Cápsula", UCUM_TABLET, 40, "MPPS-040"),
    ("mpps-gastro-resp", "sales-rehidratacion-oral", "Sales de Rehidratación Oral (Sobre)", UCUM_COUNT, 50, "MPPS-041"),
    ("mpps-gastro-resp", "salbutamol-inhalador", "Salbutamol 100mcg Inhalador", UCUM_COUNT, 15, "MPPS-042"),
    ("mpps-gastro-resp", "loratadina-10mg-tab", "Loratadina 10mg Tableta", UCUM_TABLET, 40, "MPPS-043"),
    # Prenatal, Vitaminas y Soluciones
    ("mpps-prenatal-sol", "acido-folico-5mg-tab", "Ácido Fólico 5mg Tableta", UCUM_TABLET, 60, "MPPS-050"),
    ("mpps-prenatal-sol", "sulfato-ferroso-300mg", "Sulfato Ferroso 300mg Tableta", UCUM_TABLET, 60, "MPPS-051"),
    ("mpps-prenatal-sol", "solucion-09-500ml", "Solución Fisiológica 0.9% 500mL", UCUM_COUNT, 30, "MPPS-052"),
    ("mpps-prenatal-sol", "ringer-lactato-500ml", "Solución Ringer Lactato 500mL", UCUM_COUNT, 20, "MPPS-053"),
    # Psicotrópicos y Estupefacientes (MPPS)
    ("mpps-psicotropicos", "diazepam-10mg-ampolla", "Diazepam 10mg/2mL Ampolla (Controlado MPPS)", UCUM_COUNT, 10, "MPPS-PSI-001"),
    ("mpps-psicotropicos", "fenobarbital-100mg-tab", "Fenobarbital 100mg Tableta (Controlado MPPS)", UCUM_TABLET, 15, "MPPS-PSI-002"),
    ("mpps-psicotropicos", "tramadol-50mg-cap", "Tramadol 50mg Cápsula (Controlado MPPS)", UCUM_TABLET, 15, "MPPS-PSI-003"),
]


def _infer_mpps_dosage_form(name: str) -> tuple[str, str]:
    lower_name = name.lower()
    rules = (
        (("jarabe", "suspensión", "suspension"), ("syrup", "Jarabe / Suspensión")),
        (("ampolla", "inyectable"), ("ampoule", "Ampolla inyectable")),
        (("inhalador",), ("inhaler", "Inhalador")),
        (("solución", "solucion", "ringer"), ("iv_solution", "Solución IV")),
        (("sobre",), ("sachet", "Sobre (Polvo oral)")),
        (("cápsula", "capsula"), ("capsule", "Cápsula")),
        (("vial", "insulina"), ("vial", "Frasco / Vial")),
    )
    for keywords, result in rules:
        if any(k in lower_name for k in keywords):
            return result
    return ("tablet", "Tableta")


class Command(BaseCommand):
    help = "Carga idempotente del Cuadro Básico de Medicamentos MPPS (Venezuela) en uno o todos los establecimientos."

    def add_arguments(self, parser):
        parser.add_argument(
            "--facility",
            type=str,
            default=None,
            help="UUID (external_id) del establecimiento. Si se omite, carga en todos.",
        )

    def handle(self, *args, **options):
        facility_uuid = options["facility"]
        if facility_uuid:
            facilities = list(Facility.objects.filter(external_id=facility_uuid))
            if not facilities:
                msg = f"Establecimiento no encontrado: {facility_uuid}"
                raise CommandError(msg)
        else:
            facilities = list(Facility.objects.all())

        total_created = 0
        total_updated = 0
        suppliers_created = 0

        for supplier_name, supplier_desc in SPNS_SUPPLIERS:
            _, s_created = Organization.objects.get_or_create(
                name=supplier_name,
                org_type="product_supplier",
                defaults={"active": True, "description": supplier_desc},
            )
            if s_created:
                suppliers_created += 1

        for facility in facilities:
            with transaction.atomic():
                cat_map = {}
                for cat_slug_val, cat_title in MPPS_CATEGORIES:
                    full_cat_slug = ResourceCategory.calculate_slug_from_facility(
                        facility.external_id, cat_slug_val
                    )
                    cat_obj, _ = ResourceCategory.objects.update_or_create(
                        slug=full_cat_slug,
                        defaults={
                            "facility": facility,
                            "title": cat_title,
                            "resource_type": "product_knowledge",
                            "resource_sub_type": "all:other",
                        },
                    )
                    cat_map[cat_slug_val] = cat_obj

                for (
                    cat_key,
                    slug_val,
                    name,
                    base_unit,
                    min_stock,
                    alt_id,
                ) in MPPS_MEDICATIONS:
                    full_pk_slug = ProductKnowledge.calculate_slug_from_facility(
                        facility.external_id, slug_val
                    )
                    control_type = (
                        "psychotropic" if cat_key == "mpps-psicotropicos" else None
                    )
                    form_code, form_label = _infer_mpps_dosage_form(name)

                    _, created = ProductKnowledge.objects.update_or_create(
                        slug=full_pk_slug,
                        defaults={
                            "facility": facility,
                            "name": name,
                            "status": "active",
                            "product_type": "medication",
                            "base_unit": base_unit,
                            "min_stock": min_stock,
                            "control_type": control_type,
                            "alternate_identifier": alt_id,
                            "code": {
                                "code": alt_id,
                                "display": name,
                                "system": "https://mpps.gob.ve/cuadro-basico",
                            },
                            "definitional": {
                                "dosage_form": {
                                    "code": form_code,
                                    "display": form_label,
                                    "system": "https://mpps.gob.ve/formas",
                                },
                                "intended_routes": [],
                                "ingredients": [],
                                "nutrients": [],
                                "drug_characteristic": [],
                            },
                            "category": cat_map[cat_key],
                        },
                    )
                    if created:
                        total_created += 1
                    else:
                        total_updated += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Cuadro Básico MPPS cargado en {len(facilities)} establecimiento(s): "
                f"{total_created} creados, {total_updated} actualizados, "
                f"{suppliers_created} proveedores institucionales creados."
            )
        )
