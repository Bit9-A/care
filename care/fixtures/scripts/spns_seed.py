"""Seed completo del SPNS: estructura, sedes, personal e identificadores.

Un solo comando deja el sistema listo para operar, **sin datos de
demostración** (no crea pacientes ni citas):

    1. Organizaciones de rol (Personal, Médico, Enfermero, …)
    2. ASIC del Táchira como organizaciones de gobierno
    3. Hospitales de referencia (con coordenadas para el mapa)
    4. Instituciones de salud como sedes, colgando de su ASIC
    5. Dedupe de sedes: cero homónimos por ASIC (soft-delete + sufijo de tipo)
    6. Departamentos y profesionales con agenda pública
    7. Identificadores de paciente (cédula V/E) y etiquetas en español

Es idempotente: cada bloque salta lo que ya existe, así que se puede correr
en cada despliegue sin duplicar nada.

Uso:
    python manage.py load_fixtures --path care/fixtures/scripts/spns_seed.py
"""

from care.emr.models.organization import Organization
from care.fixtures.context import care_fixture_context
from care.fixtures.scripts.tachira_asics import load_tachira_asics
from care.fixtures.scripts.tachira_dedupe import load_tachira_dedupe
from care.fixtures.scripts.tachira_departamentos_profesionales import (
    load_tachira_departamentos_profesionales,
)
from care.fixtures.scripts.tachira_hospitals import load_tachira
from care.fixtures.scripts.tachira_identificadores import load_identificadores_ve
from care.fixtures.scripts.tachira_instituciones import load_tachira_institutions

#: Organizaciones de rol que el alta de personal y departamentos necesita.
ROLE_ORGANIZATIONS = [
    "Personal",
    "Médico",
    "Enfermero",
    "Farmacéutico",
    "Administrador de Establecimiento",
    "Administrador general",
]


def log(message):
    print(message)  # noqa: T201


def ensure_role_organizations(base):
    """Crea las organizaciones de rol que `default_fixtures` solía aportar."""
    created = 0
    for name in ROLE_ORGANIZATIONS:
        if Organization.objects.filter(
            org_type="role", name=name, parent__isnull=True
        ).exists():
            continue
        base.create_organization(org_type="role", name=name)
        created += 1
    log(
        f"  Organizaciones de rol: {created} nuevas, "
        f"{len(ROLE_ORGANIZATIONS) - created} ya existían"
    )


def load_spns_seed(base):
    log("\n[1/7] Organizaciones de rol")
    ensure_role_organizations(base)

    log("\n[2/7] Estructura: ASIC del Táchira")
    load_tachira_asics(base)

    log("\n[3/7] Sedes: hospitales de referencia")
    load_tachira(base)

    log("\n[4/7] Sedes: instituciones de salud por ASIC")
    load_tachira_institutions(base)

    log("\n[5/7] Dedupe: cero nombres repetidos por ASIC")
    load_tachira_dedupe(base)

    log("\n[6/7] Personal: departamentos y profesionales")
    load_tachira_departamentos_profesionales(base)

    log("\n[7/7] Identificadores de paciente (cédula V/E)")
    load_identificadores_ve(base)

    log("\n== Seed SPNS completo ==")


if __name__ == "__main__":
    with care_fixture_context() as base:
        load_spns_seed(base)
