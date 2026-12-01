"""Seed: identificador de paciente «Cédula de Identidad» (V/E) para Venezuela.

Crea (idempotentemente) el ``PatientIdentifierConfig`` de instancia
(``facility = None``) con el sistema ``system.care.ohc.network/ve-cedula``.

Sin este registro el buscador de pacientes solo ofrece el número de teléfono:
las píldoras de búsqueda se generan a partir de los identificadores activos y
«Patient Name» queda excluido a propósito en el frontend. Con el registro, la
píldora «Cédula de Identidad» aparece primera y la búsqueda es exacta por
cédula normalizada (``V-12345678`` / ``E-81234567``).

``retrieve_with_year_of_birth`` está activo para que la búsqueda devuelva
``PatientPartialSpec`` (sin datos sensibles) cuando no hay coincidencia exacta,
igual que el identificador de teléfono.

Uso:
    python manage.py load_fixtures --path care/fixtures/scripts/tachira_identificadores.py
"""

from django.conf import settings

from care.emr.models.patient import PatientIdentifierConfig
from care.emr.resources.patient_identifier.spec import PatientIdentifierStatus
from care.fixtures.context import care_fixture_context

CEDULA_SYSTEM = "system.care.ohc.network/ve-cedula"

CEDULA_CONFIG = {
    "use": "official",
    "display": "Cédula de Identidad",
    "description": "Cédula de identidad venezolana con guion: V-12345678 o E-81234567.",
    "system": CEDULA_SYSTEM,
    "required": False,
    "unique": True,
    "regex": r"^(V|E)-[1-9][0-9]{4,8}$",
    "default_value": None,
    "auto_maintained": False,
    "retrieve_config": {
        "retrieve_with_dob": False,
        "retrieve_with_year_of_birth": True,
        "retrieve_with_otp": False,
        "retrieve_partial_search": False,
    },
}


#: Etiquetas en español de los identificadores automáticos (creados por señales
#: sobre ``Patient``). El código ya las crea así; esto corrige filas existentes.
AUTO_DISPLAYS = {
    "system.care.ohc.network/patient-phone-number": "Número de teléfono",
    "system.care.ohc.network/patient-name": "Nombre del paciente",
}


def log(message):
    print(message)  # noqa: T201


def ensure_auto_displays():
    """Traduce las etiquetas de los identificadores automáticos. Devuelve cuántas cambió."""
    fixed = 0
    for system, display in AUTO_DISPLAYS.items():
        for config in PatientIdentifierConfig.objects.filter(config__system=system):
            if config.config.get("display") == display:
                continue
            config.config = {**config.config, "display": display}
            config.save()
            fixed += 1
    return fixed


def ensure_cedula_config():
    """Crea o corrige el identificador de cédula. Devuelve ``(config, creado)``."""
    system = getattr(settings, "CEDULA_IDENTIFIER_SYSTEM", CEDULA_SYSTEM)
    config = CEDULA_CONFIG | {"system": system}

    existing = PatientIdentifierConfig.objects.filter(
        facility__isnull=True, config__system=system
    ).first()

    if existing:
        existing.config = config
        existing.status = PatientIdentifierStatus.active.value
        existing.save()
        return existing, False

    created = PatientIdentifierConfig.objects.create(
        status=PatientIdentifierStatus.active.value,
        facility=None,
        config=config,
    )
    return created, True


def load_identificadores_ve(base=None):
    fixed = ensure_auto_displays()
    log(f"  Etiquetas de identificadores automáticos corregidas: {fixed}")

    obj, created = ensure_cedula_config()
    accion = "creado" if created else "actualizado"
    log(f"  Identificador «Cédula de Identidad» {accion}: {obj.external_id}")
    return obj


if __name__ == "__main__":
    with care_fixture_context() as base:
        load_identificadores_ve(base)
