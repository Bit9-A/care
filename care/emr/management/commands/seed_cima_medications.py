import json
import urllib.parse
import urllib.request

from django.core.management.base import BaseCommand
from django.db import transaction

from care.emr.models.product_knowledge import ProductKnowledge

CIMA_API_URL = "https://cima.aemps.es/cima/rest/medicamentos"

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
UCUM_ML = {
    "code": "mL",
    "display": "milliliter",
    "system": "http://unitsofmeasure.org",
}
UCUM_DROP = {
    "code": "[drp]",
    "display": "drop",
    "system": "http://unitsofmeasure.org",
}

# (principio_activo_cima, sinonimos_ve, control_type)
ACTIVE_INGREDIENTS = [
    ("paracetamol", ["Acetaminofén", "Paracetamol", "Tachipirín", "Atamel"], None),
    ("ibuprofeno", ["Ibuprofeno", "Brugesic"], None),
    ("amoxicilina", ["Amoxicilina"], None),
    ("azitromicina", ["Azitromicina"], None),
    ("losartan", ["Losartán", "Losartan"], None),
    ("enalapril", ["Enalapril"], None),
    ("metformina", ["Metformina"], None),
    ("omeprazol", ["Omeprazol"], None),
    ("salbutamol", ["Salbutamol", "Ventolin"], None),
    ("diazepam", ["Diazepam", "Valium"], "psychotropic"),
    ("fenobarbital", ["Fenobarbital"], "psychotropic"),
    ("tramadol", ["Tramadol"], "psychotropic"),
]


def infer_base_unit(forma_simple: str) -> dict:
    upper = (forma_simple or "").upper()
    if any(k in upper for k in ("COMPRIMIDO", "CÁPSULA", "CAPSULA", "TABLETA")):
        return UCUM_TABLET
    if "GOTA" in upper:
        return UCUM_DROP
    if any(k in upper for k in ("JARABE", "SOLUCIÓN ORAL", "SOLUCION ORAL", "SUSPENSIÓN", "SUSPENSION")):
        return UCUM_COUNT
    return UCUM_COUNT


def fetch_cima_by_active(active: str) -> list[dict]:
    params = urllib.parse.urlencode({"practiv1": active, "comerc": 1, "pagina": 1})
    url = f"{CIMA_API_URL}?{params}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "SPNS-Care-Seed/1.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("resultados", [])


class Command(BaseCommand):
    help = (
        "Importa medicamentos reales en español desde la API pública CIMA (AEMPS) "
        "al catálogo nacional (facility=None) de ProductKnowledge."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--per-active",
            type=int,
            default=12,
            help="Máximo de presentaciones por principio activo (default: 12).",
        )

    def handle(self, *args, **options):
        per_active = options["per_active"]
        created_total = 0
        updated_total = 0

        for active, synonyms, control_type in ACTIVE_INGREDIENTS:
            try:
                results = fetch_cima_by_active(active)
            except Exception as exc:
                self.stderr.write(f"Error consultando CIMA para '{active}': {exc}")
                continue

            # Priorizar variedad de formas farmacéuticas (jarabes, soluciones, comprimidos, etc.)
            selected = []
            seen_forms: dict[str, int] = {}
            for item in results:
                forma = (
                    (item.get("formaFarmaceuticaSimplificada") or {}).get("nombre")
                    or (item.get("formaFarmaceutica") or {}).get("nombre")
                    or "OTRO"
                )
                count_for_form = seen_forms.get(forma, 0)
                if count_for_form >= 3:
                    continue
                seen_forms[forma] = count_for_form + 1
                selected.append(item)
                if len(selected) >= per_active:
                    break

            with transaction.atomic():
                for item in selected:
                    nregistro = str(item.get("nregistro") or "").strip()
                    nombre = (item.get("nombre") or "").strip()
                    if not nregistro or not nombre:
                        continue

                    forma_obj = (
                        item.get("formaFarmaceuticaSimplificada")
                        or item.get("formaFarmaceutica")
                        or {}
                    )
                    forma_nombre = (forma_obj.get("nombre") or "").strip()
                    forma_id = str(forma_obj.get("id") or forma_nombre or "other")
                    vias = [
                        {
                            "code": str(v.get("id") or v.get("nombre")),
                            "display": v.get("nombre") or "",
                            "system": "https://cima.aemps.es/vias",
                        }
                        for v in (item.get("viasAdministracion") or [])
                        if v.get("nombre")
                    ]

                    slug = ProductKnowledge.calculate_slug_from_instance(
                        f"cima-{nregistro}"
                    )
                    names_list = [
                        {"name_type": "alias", "name": s} for s in synonyms
                    ]
                    if forma_nombre:
                        names_list.append({"name_type": "alias", "name": forma_nombre})

                    defaults = {
                        "facility": None,
                        "alternate_identifier": f"CIMA-{nregistro}",
                        "status": "active",
                        "product_type": "medication",
                        "name": nombre[:255],
                        "names": names_list,
                        "names_cache": " ".join([*synonyms, forma_nombre, active]),
                        "code": {
                            "code": nregistro,
                            "display": nombre[:255],
                            "system": "https://cima.aemps.es",
                        },
                        "base_unit": infer_base_unit(forma_nombre),
                        "min_stock": 20,
                        "control_type": control_type,
                        "definitional": {
                            "dosage_form": (
                                {
                                    "code": forma_id,
                                    "display": forma_nombre,
                                    "system": "https://cima.aemps.es/formas",
                                }
                                if forma_nombre
                                else None
                            ),
                            "intended_routes": vias,
                            "ingredients": [],
                            "nutrients": [],
                            "drug_characteristic": [],
                        },
                    }

                    _, created = ProductKnowledge.objects.update_or_create(
                        slug=slug,
                        defaults=defaults,
                    )
                    if created:
                        created_total += 1
                    else:
                        updated_total += 1

            self.stdout.write(
                f"  {active}: {len(selected)} presentaciones procesadas "
                f"({', '.join(sorted(seen_forms.keys()))})"
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"Catálogo nacional CIMA sincronizado: {created_total} creados, {updated_total} actualizados."
            )
        )
