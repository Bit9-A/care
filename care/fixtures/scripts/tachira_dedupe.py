"""Fix: deduplica y desambigua las instituciones del Táchira ya cargadas.

Aplica sobre la base de datos la misma política que usa ahora el seed de
``tachira_instituciones.py`` (directorio 2026 como fuente autorizada de los
consultorios):

1. Un ``COP`` (805) cuyo nombre normalizado coincide con un ``CPT`` (804) del
   mismo ASIC duplica al consultorio cuando el nombre pertenece al directorio
   2026 o está en la tabla curada ``COP_SUPERSEDED_BY_LEGACY_CPT``
   (``Fundahosta``, ``Peribeca``, ``Capacho``, ``Barrio Alianza`` y
   ``Genaro Méndez``: consultorios heredados ausentes del directorio). El COP
   se marca borrado; el CPT conserva su nombre exacto — otros scripts buscan
   ``Facility.objects.get(name="Fundahosta")``.
2. Filas repetidas del mismo ``(ASIC, nombre normalizado, tipo)``: queda la
   más antigua (la canónica que el upsert del directorio también elige); las
   otras se marcan borradas.
3. Homónimos legítimos de otra tipología (el CDI/SRI/óptica/hospital/COP de un
   pueblo que comparte nombre con su consultorio, p. ej. ``Rubio`` x5): se
   conservan todos y el nombre de display se desambigua con el sufijo del tipo
   (``"Rubio — CDI"``, ``"Las Mesas — SRI"``). El CPT conserva el nombre
   pelado; sin CPT, lo conserva la fila más antigua.

Idempotente: renombrar parte siempre del nombre base (sin sufijo) y el soft
delete no revive, así que correr dos veces no cambia nada. Nunca se borra una
fila con datos asociados (pacientes, citas, facturación): se reporta como
conflicto y no se toca. Sólo actúa sobre organizaciones ``ASIC``; los hospitales
de ``tachira_hospitals.py`` cuelgan de organizaciones municipales y no se
tocan. Nunca se borra duro: ``BaseModel.delete`` marca ``deleted=True``.

Uso:
    python manage.py load_fixtures --path care/fixtures/scripts/tachira_dedupe.py
"""

from collections import defaultdict

from care.emr.models.organization import Organization
from care.facility.models import Facility
from care.facility.models.facility import REVERSE_REVERSE_FACILITY_TYPES
from care.fixtures.context import care_fixture_context
from care.fixtures.scripts.tachira_instituciones import (
    COP_SUPERSEDED_BY_LEGACY_CPT,
    COP_TYPE_ID,
    CPT_TYPE_ID,
    DISAMBIGUATION_TAGS,
    SUFFIX_SEPARATOR,
    base_name,
    dependent_records,
    directory_cpt_keys,
    log,
    normalize_name,
    normalized_base,
)

#: Etiqueta corta por ``facility_type`` para el sufijo (804/805/920/1010/...).
TAGS_BY_TYPE_ID = {
    REVERSE_REVERSE_FACILITY_TYPES[label]: tag
    for label, tag in DISAMBIGUATION_TAGS.items()
    if label in REVERSE_REVERSE_FACILITY_TYPES
}

#: A partir de cuántas filas homónimas en un grupo hay que desambiguar.
MIN_COLLISION_GROUP = 2


def group_facilities(facilities):
    """{(org_id, nombre_base_normalizado): {tipo_id: [filas, antigua primero]}}."""
    groups = defaultdict(lambda: defaultdict(list))
    for facility in facilities:
        key = (facility.geo_organization_id, normalized_base(facility.name))
        groups[key][facility.facility_type].append(facility)
    return groups


def consolidate_type(rows, counts, actions):
    """Deja una sola fila por tipo: la más antigua. Devuelve las conservadas."""
    canonical, duplicates = rows[0], rows[1:]
    kept = [canonical]
    for duplicate in duplicates:
        dependents = dependent_records(duplicate)
        if dependents:
            counts["conflicts"] += 1
            actions["conflicts"].append(
                f"#{duplicate.pk} '{duplicate.name}' tiene datos asociados "
                f"{dependents}: no se eliminó"
            )
            kept.append(duplicate)
            continue
        duplicate.delete()  # Soft delete: BaseModel.delete marca deleted=True.
        counts["deleted"] += 1
        actions["deleted"].append(
            f"#{duplicate.pk} '{duplicate.name}' (tipo {duplicate.facility_type}) "
            f"duplicaba a #{canonical.pk} '{canonical.name}'"
        )
    return kept


def supersed_cop(survivors, asic_name, key, directory_bases, counts, actions):
    """Borra los COP que duplican al consultorio del mismo nombre (política 1)."""
    cpt_rows = survivors.get(CPT_TYPE_ID)
    cop_rows = survivors.get(COP_TYPE_ID)
    if not cpt_rows or not cop_rows:
        return
    if (
        key not in directory_bases
        and (asic_name, key) not in COP_SUPERSEDED_BY_LEGACY_CPT
    ):
        return
    canonical_cpt = cpt_rows[0]
    kept_cops = []
    for duplicate in cop_rows:
        dependents = dependent_records(duplicate)
        if dependents:
            counts["conflicts"] += 1
            actions["conflicts"].append(
                f"#{duplicate.pk} '{duplicate.name}' (COP de '{key}') tiene datos "
                f"asociados {dependents}: no se eliminó"
            )
            kept_cops.append(duplicate)
            continue
        duplicate.delete()
        counts["superseded"] += 1
        actions["superseded"].append(
            f"#{duplicate.pk} '{duplicate.name}' (COP) superseded por el "
            f"consultorio #{canonical_cpt.pk} '{canonical_cpt.name}'"
        )
    survivors[COP_TYPE_ID] = kept_cops


def disambiguate(survivors, counts, actions):
    """Sufija el tipo en los homónimos legítimos (política 3)."""
    rows = [row for bucket in survivors.values() for row in bucket]
    if len(rows) < MIN_COLLISION_GROUP:
        return
    if survivors.get(CPT_TYPE_ID):
        owner = survivors[CPT_TYPE_ID][0]
    else:
        owner = min(rows, key=lambda row: (row.created_date, row.pk))
    for row in rows:
        if row is owner:
            continue
        tag = TAGS_BY_TYPE_ID.get(row.facility_type) or str(row.facility_type)
        expected = f"{base_name(row.name)}{SUFFIX_SEPARATOR}{tag}"
        if row.name == expected:
            continue
        actions["renamed"].append(f"#{row.pk} '{row.name}' -> '{expected}'")
        row.name = expected
        row.save(update_fields=["name"])
        counts["renamed"] += 1


def load_tachira_dedupe(base):
    organizations = {
        org.id: org
        for org in Organization.objects.filter(org_type="govt", name__startswith="ASIC")
    }
    facilities = list(
        Facility.objects.filter(geo_organization_id__in=list(organizations)).order_by(
            "created_date", "id"
        )
    )
    before = len(facilities)
    directory_bases = directory_cpt_keys()

    counts = {"deleted": 0, "superseded": 0, "renamed": 0, "conflicts": 0}
    actions = defaultdict(list)

    for (org_id, key), by_type in sorted(
        group_facilities(facilities).items(),
        key=lambda item: (organizations[item[0][0]].name, item[0][1]),
    ):
        if sum(len(rows) for rows in by_type.values()) < MIN_COLLISION_GROUP:
            continue
        asic_name = organizations[org_id].name
        survivors = {
            type_id: consolidate_type(rows, counts, actions)
            for type_id, rows in by_type.items()
        }
        supersed_cop(
            survivors,
            asic_name,
            key,
            directory_bases.get(asic_name, set()),
            counts,
            actions,
        )
        disambiguate(survivors, counts, actions)

    for category, title in (
        ("deleted", "Duplicados del mismo tipo marcados borrados"),
        ("superseded", "COP superseded por su consultorio, marcados borrados"),
        ("renamed", "Filas desambiguadas con sufijo de tipo"),
        ("conflicts", "Conflictos conservados por tener datos asociados"),
    ):
        if actions[category]:
            log(f"\n{title} ({len(actions[category])}):")
            for action in actions[category]:
                log(f"  - {action}")

    after = Facility.objects.filter(geo_organization_id__in=list(organizations)).count()
    log(
        f"\nDedupe completado: {before} filas activas antes, {after} después "
        f"({counts['deleted']} duplicados borrados, "
        f"{counts['superseded']} COP superseded borrados, "
        f"{counts['renamed']} renombradas, {counts['conflicts']} conflictos)."
    )

    # Invariante: dos filas activas no comparten (ASIC, nombre normalizado).
    seen = defaultdict(list)
    for facility in Facility.objects.filter(
        geo_organization_id__in=list(organizations)
    ).order_by("id"):
        seen[(facility.geo_organization_id, normalize_name(facility.name))].append(
            facility.pk
        )
    remaining = {key: ids for key, ids in seen.items() if len(ids) > 1}
    if remaining:
        log("ADVERTENCIA: aún hay nombres normalizados repetidos:")
        for (org_id, name), ids in remaining.items():
            log(f"  - {organizations[org_id].name} | {name}: {ids}")
    else:
        log("Invariantes OK: cero nombres normalizados repetidos por ASIC.")
    fundahosta = list(
        Facility.objects.filter(name="Fundahosta").values_list("id", flat=True)
    )
    log(f"Fundahosta exacto: {fundahosta} ({len(fundahosta)} fila(s)).")


if __name__ == "__main__":
    with care_fixture_context() as base:
        load_tachira_dedupe(base)
