"""Seed: instituciones de salud del estado Táchira agrupadas por ASIC.

Registra cada establecimiento del listado oficial como un ``Facility`` cuyo
``geo_organization`` es el ASIC al que pertenece. Los 25 ASIC ya existen como
organizaciones ``govt`` bajo Táchira (ver ``tachira_asics.py``); este script los
reutiliza y, si falta alguno, lo crea antes de cargar las instituciones.

Los ``consultorios`` (Consultorio Popular — CPT, tipo 804) se cargan desde
``tachira_directorio_2026.py``: "Directorio Actualizado Febrero 2026" del MPPS,
con nombre, clasificación, dirección, correo, teléfono, estado y horario de cada
establecimiento.

El resto de las secciones (hospitales, CDI, SRI, COP, ópticas, clínicas y CAT)
sigue viniendo de la presentación "Distribución ASIC Estado Táchira con
parroquias" (láminas 6 a 30, dirección estadal de salud, datos ~2017-2018): son
infraestructuras que el directorio de consultorios no cubre.

El cargador es idempotente y compara nombres normalizados: la identidad de
una institución es ``(nombre base normalizado, geo_organization,
facility_type)``, donde el nombre base es el nombre sin el sufijo de
desambiguación. El nombre se compara normalizado (sin tildes, en mayúsculas y
sin puntuación) porque el directorio escribe ``EL OSO``/``NARANJALES`` y los
registros heredados ``El Oso``/``Naranjales``: comparar las cadenas tal cual
crea un duplicado por cada nombre. El ``alias`` curado se usa primero. La
política de desduplicación acordada (febrero 2026) es:

1. Un COP de la presentación 2017 cuyo nombre coincide (mismo ASIC, mismo
   nombre normalizado) con un consultorio del directorio duplica al
   consultorio: esas 31 entradas ya no viven en ``INSTITUTIONS`` (el
   directorio manda sobre los CPT). Los COP ``Fundahosta``, ``Peribeca``,
   ``Capacho``, ``Barrio Alianza`` y ``Genaro Méndez`` duplican consultorios
   heredados que no están en el directorio: se conservan en la lista como
   respaldo y el cargador los salta en tiempo de carga si el ASIC ya tiene un
   CPT con ese nombre (ver ``COP_SUPERSEDED_BY_LEGACY_CPT``).
2. Dos filas con el mismo ``(ASIC, nombre normalizado, tipo)`` son la misma
   institución: queda una sola (la más antigua o completa). Dentro del
   directorio no las hay: 273 registros producen 273 claves únicas.
3. Homónimos legítimos de distinta tipología (el consultorio, el CDI, el SRI,
   el hospital o la óptica de un mismo pueblo, p. ej. ``Rubio`` o ``Las
   Mesas``): se conservan todos, pero el nombre de display se desambigua con
   el sufijo del tipo — ``Las Mesas — CDI``, ``Las Mesas — SRI`` — y el
   nombre pelado queda con el CPT (el canónico del directorio) o, si no hay
   consultorio, con la primera entrada de la lista.

Las filas duplicadas que dejaron las siembras anteriores (la vieja sección
``consultorios`` y los COP 2017 ya creados en la base) las limpia
``tachira_dedupe.py``, que aplica esta misma política sobre la base cargada:
soft-delete de los duplicados, renombrado con sufijo de tipo y resumen.

Cuando la normalización encuentra varios candidatos para el mismo consultorio,
el canónico es el más antiguo (la fila heredada, la que conserva la ortografía
original) y los duplicados que creó una ejecución anterior de este seed se
marcan como borrados, salvo que tengan datos asociados: en ese caso se
reportan como conflicto y no se tocan. Las filas heredadas nunca se borran
desde este cargador.

Nunca se borra ni se desactiva un establecimiento ausente del directorio: los
consultorios heredados de la fuente anterior se conservan como están y sólo la
columna ACTIVO/INACTIVO del directorio decide el ``is_active`` de sus filas.
Las filas existentes tampoco se renombran ni se reescriben; sólo las filas
nuevas se crean con el nombre (o el nombre base del directorio) y la
ortografía del directorio.

Los horarios se guardan con la convención del directorio: los rangos aplican de
lunes a viernes y sábado/domingo se registran explícitamente como cerrados, para
que la semana quede completa (la API exige los 7 días y el formulario envía 7).
"24 HORAS" se marca como ``is_24_hours`` los 7 días. Los horarios que la planilla
no estructura ('texto') y los inactivos ('cerrado') no generan filas: el texto
original se conserva en ``extensions``.

Deuda conocida: los duplicados que marcó una ejecución anterior de este seed
conservan sus filas de ``FacilityWorkingHours``, porque el soft delete no
cascadea. No afecta a la aplicación (todo se lee por ``facility.working_hours``)
pero ensucia consultas directas. Ver
``docs/superpowers/specs/2026-12-02-tachira-seed-directory-2026.md``.

Uso:
    python manage.py load_fixtures --path care/fixtures/scripts/tachira_instituciones.py
"""

import re
import unicodedata
from collections import defaultdict
from datetime import time

from django.core.exceptions import ObjectDoesNotExist

from care.emr.models.organization import Organization
from care.facility.models import Facility, FacilityWorkingHours
from care.facility.models.facility import (
    CLASSIFIED_FACILITY_TYPES,
    FACILITY_CLASSIFICATION_ID_BY_LABEL,
    REVERSE_REVERSE_FACILITY_TYPES,
)
from care.fixtures.context import care_fixture_context
from care.fixtures.scripts.tachira_asics import ASICS, ensure_govt_chain
from care.fixtures.scripts.tachira_directorio_2026 import DIRECTORIO

GOVT = "govt"

CPT_TYPE = "Consultorio Popular (CPT)"
COP_TYPE = "Consultorio Odontológico Popular (COP)"

#: Ids resueltos una sola vez: la supersedencia y el dedupe los necesitan.
CPT_TYPE_ID = REVERSE_REVERSE_FACILITY_TYPES[CPT_TYPE]
COP_TYPE_ID = REVERSE_REVERSE_FACILITY_TYPES[COP_TYPE]

#: Separador y sufijo con el que se desambiguan los homónimos de distinta
#: tipología dentro del mismo ASIC: ``"Las Mesas — CDI"``. El CPT (o, si no
#: hay, la primera entrada de la lista) conserva el nombre pelado.
SUFFIX_SEPARATOR = " — "
DISAMBIGUATION_TAGS = {
    CPT_TYPE: "CPT",  # nunca se usa: el consultorio es el canónico pelado
    COP_TYPE: "COP",
    "Hospital": "Hospital",
    "Centro de Diagnóstico Integral (CDI)": "CDI",
    "Sala de Rehabilitación Integral (SRI)": "SRI",
    "Óptica Popular (OP)": "Óptica",
    "Clínica Popular (CP)": "Clínica",
    "Centro de Alta Tecnología (CAT)": "CAT",
}

#: Pares ``(ASIC, nombre normalizado)`` de entradas ``cop`` que duplican un
#: consultorio heredado (la vieja sección ``consultorios`` del seed 2017) que
#: no está en el directorio. El cargador las salta si el ASIC ya tiene un CPT
#: con ese nombre; si la base estuviera vacía, se crean como respaldo para no
#: perder los nombres que buscan otros scripts (``Fundahosta``).
COP_SUPERSEDED_BY_LEGACY_CPT = frozenset(
    {
        ("ASIC Cárdenas", "FUNDAHOSTA"),
        ("ASIC Independencia", "PERIBECA"),
        ("ASIC Independencia", "CAPACHO"),
        ("ASIC Jacinto Convit", "BARRIO ALIANZA"),
        ("ASIC Jacinto Convit", "GENARO MENDEZ"),
    }
)

#: Clave de ``Facility.extensions`` que marca las filas que administra el
#: directorio; la ausencia de la clave identifica un registro heredado.
DIRECTORY_KEY = "directorio_2026"

#: ``FacilityClassification`` sólo admite Tipo I-IV.
FACILITY_CLASSIFICATION_IDS = frozenset(FACILITY_CLASSIFICATION_ID_BY_LABEL.values())

#: Relaciones que no impiden consolidar un duplicado: los horarios los
#: administra este seed y la organización interna se crea automáticamente para
#: todo establecimiento en ``Facility.save``.
IGNORED_DEPENDENCY_MODELS = frozenset({"FacilityWorkingHours", "FacilityOrganization"})

# Clave de sección -> etiqueta exacta de FACILITY_TYPES.
SECTION_TYPES = {
    "hospitales": "Hospital",
    "cdi": "Centro de Diagnóstico Integral (CDI)",
    "sri": "Sala de Rehabilitación Integral (SRI)",
    "cop": "Consultorio Odontológico Popular (COP)",
    "optica": "Óptica Popular (OP)",
    "clinica": "Clínica Popular (CP)",
    "cat": "Centro de Alta Tecnología (CAT)",
}

# Secciones cuyos registros llevan clasificación por complejidad (Tipo 1-4).
CLASSIFIED_SECTIONS = frozenset({"hospitales"})

SOURCE_NOTE = (
    "Fuente: distribución ASIC del estado Táchira (MPPS, datos ~2017-2018). "
    "Nombres transcritos de la fuente."
)

# Nota de fuente de los consultorios, que ya no vienen de la presentación.
DIRECTORY_SOURCE_NOTE = "Fuente: Directorio Actualizado Febrero 2026 (MPPS)."

# El directorio no indica días salvo 13 filas "LUNES A VIERNES": el rango se
# aplica de lunes a viernes y sábado/domingo se registran explícitamente como
# cerrados. La API exige los 7 días y el formulario siempre envía 7, así el seed
# y la UI representan la misma semana.
WEEKDAY_DAYS = range(5)
WEEKEND_DAYS = range(5, 7)
WEEK_DAYS = range(7)

# "24:00" cierra el día y no es representable como ``time``; se guarda el
# último minuto del día para no inventar un rango nocturno.
END_OF_DAY = time(23, 59)

# ASIC (nombre tal como se sembró) -> secciones de instituciones.
# En "hospitales" cada entrada es (nombre, tipo | None).
# En el resto, cada entrada es solo el nombre.
# Los consultorios (CPT) ya no viven acá: ver ``tachira_directorio_2026``.
INSTITUTIONS = {
    "ASIC Hugo Murzi": {
        "hospitales": [
            ("Sanatorio Antituberculoso", None),
            ("Capitán Dr. Guillermo Hernández Jacobsen", None),
            ("Dr. Patrocinio Peñuela Ruiz", None),
        ],
        "cdi": ["Antituberculoso"],
        "sri": ["Antituberculoso"],
        "cop": ["IDT", "Villa Olímpica", "Los Kioscos"],
        "optica": ["Antituberculoso"],
    },
    "ASIC Antonio Rómulo Costa": {
        "cdi": ["Las Mesas"],
        "sri": ["Las Mesas"],
        # "cop": ["Las Mesas", "Seboruco"] duplicaba los CPT del directorio.
    },
    "ASIC Andrés Bello": {
        "cdi": ["Cordero"],
        "sri": ["Cordero"],
        "cop": ["Cordero"],
    },
    "ASIC Ayacucho": {
        "hospitales": [
            ("Dr. Ernesto Segundo Paolini", None),
        ],
        "cdi": ["Colón"],
        "sri": ["Colón"],
        # El directorio 2026 cubre los consultorios odontológicos duplicados:
        # Las Flores, La San Juana, Los Chinatos, San Pedro del Río y San Félix
        # ya no viven en "cop" (superseded por sus CPT homónimos).
        "cop": [
            "Hospital Dr. Ernesto Segundo Paolini",
            "Luis Abad Buitriago",
        ],
    },
    "ASIC Bolívar": {
        "hospitales": [
            ("Dr. Samuel Darío Maldonado", None),
        ],
        "cdi": ["San Antonio"],
        "sri": ["San Antonio"],
        "cop": ["San Antonio", "Palotal"],
        "optica": ["Bolívar"],
    },
    "ASIC Cárdenas": {
        "hospitales": [
            ("Hospital General de Táriba", None),
        ],
        "cdi": ["Táriba"],
        "sri": ["Táriba"],
        # "La Florida" duplicaba al CPT homónimo del directorio.
        "cop": [
            "Unidad Sanitaria",
            "Palo Gordo I",
            "Palo Gordo II",
            "Fundahosta",
        ],
        # La fuente lo rotula "Consultorio Óptico Popular"; se registra como
        # Óptica Popular, el tipo equivalente del catálogo.
        "optica": ["Tucape", "Cárdenas"],
    },
    "ASIC Córdoba": {
        "cdi": ["Dr. Gerson Mancipe"],
        "sri": ["Dr. Gerson Mancipe"],
        "cop": ["Santa Ana I", "Santa Ana II"],
    },
    "ASIC José María Vargas": {
        "cat": ["Medarda Piñero"],
        "cdi": ["Cadela"],
        "sri": ["Villa Olímpica"],
        "cop": ["Puente Real", "Ipasme"],
        "optica": ["Cadela"],
    },
    "ASIC Fernández Feo": {
        "hospitales": [
            ("El Piñal", None),
        ],
        "cdi": ["Fernández Feo"],
        "sri": ["Fernández Feo"],
        # "Naranjales" duplicaba al CPT homónimo del directorio.
        "cop": [
            "Hospital El Piñal",
            "El Piñal",
            "Fundación",
            "27 de Febrero",
        ],
        "optica": ["Fernández Feo"],
    },
    "ASIC García de Hevia": {
        "cdi": ["La Fría"],
        "sri": ["La Fría"],
        # "Orope" duplicaba al CPT homónimo del directorio.
        "cop": ["La Fría I", "La Fría II"],
        "optica": ["García de Hevia"],
    },
    "ASIC Guásimos": {
        "cdi": ["Palmira"],
        "sri": ["Palmira"],
        "cop": ["Palmira", "Seminario de Palmira"],
    },
    "ASIC Jacinto Convit": {
        "hospitales": [
            ("Hospital Central", None),
            ("Hospital Oncológico", None),
        ],
        "cdi": ["Dr. Jacinto Convit"],
        "sri": ["CORE 1"],
        # "Barrio Sucre" duplicaba al CPT homónimo del directorio; Barrio
        # Alianza y Genaro Méndez se conservan como respaldo (ver
        # COP_SUPERSEDED_BY_LEGACY_CPT: el cargador los salta si el ASIC ya
        # tiene el consultorio heredado).
        "cop": [
            "Hospital Central de San Cristóbal",
            "Barrio Alianza",
            "Genaro Méndez",
            "El Liceo",
        ],
    },
    "ASIC Independencia": {
        "cdi": ["Independencia"],
        "sri": ["Independencia"],
        # "El Valle" duplicaba al CPT homónimo del directorio; Peribeca y
        # Capacho se conservan como respaldo (COP_SUPERSEDED_BY_LEGACY_CPT).
        "cop": ["Independencia", "Peribeca", "Capacho"],
        "optica": ["Independencia"],
    },
    "ASIC Jáuregui": {
        "hospitales": [
            ("Dr. Carlos Roa Moreno", None),
        ],
        "cdi": ["La Grita"],
        "sri": ["La Grita"],
        # Sabana Grande, Pueblo Hondo y El Cobre duplicaban a los CPT
        # homónimos del directorio.
        "cop": [
            "Hospital Dr. Carlos Roa Moreno",
            "La Grita",
        ],
        "optica": ["La Grita"],
    },
    "ASIC Junín": {
        "hospitales": [
            ("Pbro. Justo Pastor Arias", None),
        ],
        "cdi": ["Rubio"],
        "sri": ["Rubio"],
        # "Bramón" y "Delicias" duplicaban a los CPT homónimos del directorio;
        # "Rubio" se conserva: su CPT es un establecimiento propio del pueblo.
        "cop": [
            "Hospital Pbro. Justo Pastor Arias",
            "Rubio",
        ],
        "optica": ["Rubio"],
    },
    "ASIC Libertad": {
        "cdi": ["Libertad"],
        "sri": ["Libertad"],
        # "Aldea Monagas" duplicaba al CPT homónimo del directorio.
        "cop": ["Libertad"],
    },
    "ASIC Libertador": {
        "cdi": ["Abejales"],
        "sri": ["Abejales"],
        # "San Joaquín de Navay" duplicaba al CPT homónimo del directorio.
        "cop": ["Abejales I", "Abejales II"],
    },
    "ASIC Michelena": {
        "cdi": ["Michelena"],
        "sri": ["Michelena"],
        # Lobatera, Borota y Las Minas duplicaban a los CPT homónimos del
        # directorio.
        "cop": ["Michelena I", "Michelena II"],
    },
    "ASIC Panamericano": {
        "hospitales": [
            ("Coloncito", 1),
        ],
        "cdi": ["Coloncito"],
        "sri": ["Coloncito"],
        # "Umuquena" y "La Palmita" duplicaban a los CPT homónimos del
        # directorio; "Coloncito" se conserva (su CPT es propio del pueblo).
        "cop": ["Hospital I Coloncito", "Coloncito"],
        "optica": ["Coloncito"],
    },
    "ASIC Ureña": {
        "cdi": ["Ureña"],
        "sri": ["Ureña"],
        # "Tienditas" duplicaba al CPT homónimo del directorio.
        "cop": ["Ureña"],
        "optica": ["Ureña"],
    },
    # El COP "Sabaneta" duplicaba al CPT homónimo del directorio: la sección
    # entera desaparece porque el CDI/SRI se desambiguan con sufijo al cargar.
    "ASIC Sabaneta": {
        "cdi": ["Sabaneta"],
        "sri": ["Sabaneta"],
    },
    "ASIC Samuel Darío Maldonado": {
        "cdi": ["Samuel Darío Maldonado"],
        "sri": ["Samuel Darío Maldonado"],
        # "Hernández" y "San Simón" duplicaban a los CPT homónimos del
        # directorio.
        "cop": ["Tendida I", "Tendida II"],
    },
    "ASIC Torbes": {
        "cdi": ["San Josecito"],
        "sri": ["San Josecito"],
        # "Fuerte Murachí" duplicaba al CPT homónimo del directorio.
        "cop": [
            "San Josecito I",
            "San Josecito II",
            "Palmar de La Copé",
        ],
        "optica": ["San Josecito"],
    },
    "ASIC Sucre": {
        "cdi": ["Queniquea"],
        "sri": ["Queniquea"],
        # "San Pablo" y "San José de Bolívar" duplicaban a los CPT homónimos
        # del directorio.
        "cop": ["Queniquea I", "Queniquea II"],
    },
    "ASIC Uribante": {
        "hospitales": [
            ("San Roque", 1),
        ],
        "cdi": ["Uribante"],
        "sri": ["Uribante"],
        "cop": ["Hospital I San Roque", "Pregonero"],
    },
}


def log(message):
    print(message)  # noqa: T201


def ensure_asic_organizations(base):
    """Devuelve {nombre_asic: Organization}, creando los ASIC que falten."""
    tachira = ensure_govt_chain(base)
    organizations = {}
    for name, description in ASICS:
        org = Organization.objects.filter(
            org_type=GOVT, name=name, parent=tachira
        ).first()
        if not org:
            base.create_organization(
                org_type=GOVT,
                parent=tachira.external_id,
                name=name,
                description=description,
            )
            org = Organization.objects.get(org_type=GOVT, name=name, parent=tachira)
            log(f"  ASIC creado: {name}")
        organizations[name] = org
    return organizations


def create_institution(
    base, org, display_name, name, facility_type_label, tipo, municipio
):
    """Crea la fila heredada; la existencia la decide el cargador por nombre base.

    ``display_name`` puede llevar el sufijo de desambiguación (``"Ureña — SRI"``)
    mientras que ``name`` es el nombre de la fuente, que sigue mandando a la
    dirección: así la fila renombrada por ``tachira_dedupe.py`` y la creada en
    una base vacía describen el mismo establecimiento.
    """
    facility_type_id = REVERSE_REVERSE_FACILITY_TYPES[facility_type_label]
    classification = tipo if facility_type_id in CLASSIFIED_FACILITY_TYPES else None

    return Facility.objects.create(
        name=display_name,
        description=f"{facility_type_label} del {org.name}. {SOURCE_NOTE}",
        facility_type=facility_type_id,
        classification=classification,
        features=[],
        address=f"{name}, {municipio}, Táchira, Venezuela",
        pincode=None,
        phone_number="",
        latitude=None,
        longitude=None,
        is_public=True,
        geo_organization=org,
        created_by=base.user,
    )


def parse_time(value):
    """Convierte "HH:MM" de la planilla; "24:00" es el final del día."""
    if not value:
        return None
    if value == "24:00":
        return END_OF_DAY
    hours, minutes = (int(part) for part in value.split(":"))
    return time(hours, minutes)


def directory_working_hours(record):
    """Filas de ``FacilityWorkingHours`` que dicta el horario del directorio."""
    horario = record["horario"]
    tipo = horario["tipo"]

    if tipo == "24h":
        return [
            {
                "day_of_week": day,
                "is_closed": False,
                "is_24_hours": True,
                "open_time": None,
                "close_time": None,
                "open_time_2": None,
                "close_time_2": None,
            }
            for day in WEEK_DAYS
        ]

    if tipo != "rango":
        # 'texto' (horario no estructurado) y 'cerrado' (INACTIVO): sin filas.
        # El texto original ya se conserva en ``extensions``.
        return []

    open_time, close_time = (parse_time(value) for value in horario["rango"])
    second = horario.get("rango_2") or []
    open_time_2, close_time_2 = (
        (parse_time(second[0]), parse_time(second[1])) if second else (None, None)
    )
    open_rows = [
        {
            "day_of_week": day,
            "is_closed": False,
            "is_24_hours": False,
            "open_time": open_time,
            "close_time": close_time,
            "open_time_2": open_time_2,
            "close_time_2": close_time_2,
        }
        for day in WEEKDAY_DAYS
    ]
    # El fin de semana no viene en el directorio; se registra cerrado para que la
    # semana quede completa y coincida con lo que envía el formulario.
    closed_rows = [
        {
            "day_of_week": day,
            "is_closed": True,
            "is_24_hours": False,
            "open_time": None,
            "close_time": None,
            "open_time_2": None,
            "close_time_2": None,
        }
        for day in WEEKEND_DAYS
    ]
    return open_rows + closed_rows


def directory_extensions(record):
    """Datos del directorio que no tienen columna propia en ``Facility``."""
    data = {
        "nombre_directorio": record["directorio"],
        "tipologia": record["tipo"],
        "responsable": record["responsable"],
        "cedula": record["cedula"],
        "municipio": record["municipio"],
        "parroquia": record["parroquia"],
        "horario_texto": record["horario"].get("texto"),
        "notas": record.get("notas"),
    }
    return {
        DIRECTORY_KEY: {
            key: value for key, value in data.items() if value not in (None, "", {}, [])
        }
    }


def directory_facility_fields(org, record, warnings):
    """Valores que el directorio impone al ``Facility`` del consultorio."""
    classification = record["clasificacion"]
    if classification not in FACILITY_CLASSIFICATION_IDS:
        # Tipo V y otras tipologías de la planilla no existen en el catálogo:
        # se guarda "sin clasificación" y la tipología cruda queda en extensions.
        warnings.append(
            f"{org.name}: '{record['nombre']}' tiene tipología '{record['tipo']}' "
            f"({classification}) fuera de Tipo I-IV; se guarda sin clasificación"
        )
        classification = None
    return {
        # ``alias`` es el nombre con el que el consultorio ya existe en la base.
        "name": record["alias"] or record["nombre"],
        "description": (
            f"Consultorio Popular (CPT) del {org.name}. {DIRECTORY_SOURCE_NOTE}"
        ),
        "facility_type": REVERSE_REVERSE_FACILITY_TYPES[CPT_TYPE],
        "classification": classification,
        "features": [],
        "address": record["direccion"],
        "email": record["email"],
        "phone_number": record["telefono"],
        "is_active": record["activo"],
        "is_public": True,
        "geo_organization": org,
        "pincode": None,
        "latitude": None,
        "longitude": None,
        "extensions": directory_extensions(record),
    }


def normalize_name(value):
    """Clave de comparación de nombres: sin tildes, mayúsculas ni puntuación.

    El directorio escribe los nombres en mayúsculas y sin tildes (``EL OSO``,
    ``NARANJALES``) mientras que los registros heredados usan el formato de la
    presentación anterior (``El Oso``, ``Naranjales``). Comparar las cadenas
    tal cual crea un duplicado por cada nombre; esta clave los une.
    """
    decomposed = unicodedata.normalize("NFKD", value or "")
    without_marks = "".join(
        character for character in decomposed if not unicodedata.combining(character)
    )
    alphanumeric = "".join(
        character if character.isalnum() else " " for character in without_marks.upper()
    )
    return " ".join(alphanumeric.split())


# ``" — CDI"`` &c.: el sufijo que este seed añade a los homónimos de distinta
# tipología. Se construye desde DISAMBIGUATION_TAGS para que sobren y faltan
# siempre las mismas etiquetas.
_SUFFIX_TAGS = "|".join(
    sorted(
        (re.escape(tag) for tag in DISAMBIGUATION_TAGS.values() if tag),
        key=len,
        reverse=True,
    )
)
_SUFFIX_PATTERN = re.compile(
    rf"\s*{re.escape(SUFFIX_SEPARATOR.strip())}\s*(?:{_SUFFIX_TAGS}|\d+)\s*$"
)


def base_name(value):
    """Nombre sin el sufijo de desambiguación (``"Rubio — CDI"`` -> ``"Rubio"``)."""
    return _SUFFIX_PATTERN.sub("", value or "").strip()


def normalized_base(value):
    """Clave de identidad: nombre normalizado sin sufijo de tipología."""
    return normalize_name(base_name(value))


def directory_cpt_keys():
    """{asic: {nombre normalizado}} de los consultorios del directorio.

    El CPT canónico reclama el nombre pelado: cualquier entrada heredada con
    el mismo nombre normalizado en el mismo ASIC debe desambiguarse con el
    sufijo del tipo (o, si es un COP, ceder ante el consultorio).
    """
    keys = defaultdict(set)
    for record in DIRECTORIO:
        keys[record["asic"]].add(normalize_name(record["alias"] or record["nombre"]))
    return keys


def is_seed_row(facility):
    """``True`` si la fila la escribió este seed, no la fuente anterior."""
    return DIRECTORY_KEY in (facility.extensions or {})


def dependent_records(facility):
    """Registros que impiden consolidar ``facility`` como duplicado.

    Recorre las relaciones reales del modelo: si el establecimiento ya tiene
    encuentros, facturas, agendas, personal, etc., borrarlo perdería datos.
    """
    dependents = {}
    # ``_meta`` es la API de introspección de Django: no hay equivalente público.
    for relation in facility._meta.related_objects:  # noqa: SLF001
        if relation.related_model.__name__ in IGNORED_DEPENDENCY_MODELS:
            continue
        try:
            related = getattr(facility, relation.get_accessor_name())
        except ObjectDoesNotExist:
            continue
        if relation.one_to_one:
            dependents[relation.related_model._meta.label] = 1  # noqa: SLF001
            continue
        count = related.count()
        if count:
            dependents[relation.related_model._meta.label] = count  # noqa: SLF001
    # La organización interna raíz se genera sola; cualquier otra sí es data.
    extra_departments = facility.facilityorganization_set.filter(
        system_generated=False
    ).count()
    if extra_departments:
        dependents["FacilityOrganization (interna)"] = extra_departments
    return dependents


HOURS_FIELDS = (
    "day_of_week",
    "is_closed",
    "is_24_hours",
    "open_time",
    "close_time",
    "open_time_2",
    "close_time_2",
)


def sync_working_hours(facility, rows):
    """Deja los horarios del consultorio iguales a ``rows``.

    Devuelve ``True`` sólo si hubo que reescribirlos, para que la segunda
    ejecución del seed no duplique filas ni toque las que ya coinciden.
    """
    current = list(facility.working_hours.order_by("day_of_week").values(*HOURS_FIELDS))
    expected = sorted(rows, key=lambda row: row["day_of_week"])
    if current == expected:
        return False

    facility.working_hours.all().delete()
    if expected:
        FacilityWorkingHours.objects.bulk_create(
            [FacilityWorkingHours(facility=facility, **row) for row in expected]
        )
    return True


def group_cpt_facilities(organizations):
    """Una sola consulta: ASIC -> nombre base normalizado -> consultorios vigentes."""
    index = defaultdict(lambda: defaultdict(list))
    for facility in Facility.objects.filter(
        facility_type=REVERSE_REVERSE_FACILITY_TYPES[CPT_TYPE],
        geo_organization__in=list(organizations.values()),
    ):
        index[facility.geo_organization_id][normalized_base(facility.name)].append(
            facility
        )
    return index


def upsert_consultorio(base, org, record, candidates, counts, warnings):
    """Crea o actualiza el consultorio del directorio dentro de ``org``.

    La identidad es ``(nombre normalizado, geo_organization, facility_type)``:
    el tipo forma parte de la clave para no pisar el CDI/SRI/COP homónimo y el
    nombre se compara normalizado para no duplicar el registro heredado.

    Si hay varios candidatos, el canónico es el más antiguo (la fila heredada)
    y los duplicados que creó este seed se marcan como borrados. Las filas
    heredadas nunca se borran: se reportan como advertencia.

    Devuelve ``"created"``, ``"updated"`` o ``"unchanged"``.
    """
    fields = directory_facility_fields(org, record, warnings)
    key = normalize_name(fields["name"])
    matches = candidates.get(key) or []

    if not matches:
        facility = Facility(**fields, created_by=base.user)
        facility.save()
        sync_working_hours(facility, directory_working_hours(record))
        candidates[key] = [facility]
        return "created"

    canonical = min(matches, key=lambda facility: (facility.created_date, facility.pk))
    # El nombre no se reescribe: los registros heredados conservan su
    # ortografía y los nuevos ya se crearon con la del directorio.
    changes = {
        field: value
        for field, value in fields.items()
        if field != "name" and getattr(canonical, field) != value
    }
    if changes:
        for field, value in changes.items():
            setattr(canonical, field, value)
        canonical.save()
    hours_changed = sync_working_hours(canonical, directory_working_hours(record))

    kept = [canonical]
    for duplicate in matches:
        if duplicate.pk == canonical.pk:
            continue
        # Sólo se elimina lo que agregó este seed: una fila marcada por el
        # directorio y posterior al canónico. Una fila heredada nunca se borra.
        added_by_seed = is_seed_row(duplicate) and (
            duplicate.created_date > canonical.created_date
        )
        if not added_by_seed:
            # Duplicado anterior a este seed: se conserva y se avisa.
            warnings.append(
                f"{org.name}: '{duplicate.name}' (id {duplicate.pk}) duplica a "
                f"'{canonical.name}' (id {canonical.pk}); se conserva por ser "
                "registro heredado"
            )
            kept.append(duplicate)
            continue
        dependents = dependent_records(duplicate)
        if dependents:
            counts["conflicts"] += 1
            warnings.append(
                f"{org.name}: no se eliminó el duplicado '{duplicate.name}' "
                f"(id {duplicate.pk}) de '{canonical.name}': tiene datos "
                f"asociados {dependents}"
            )
            kept.append(duplicate)
            continue
        duplicate.delete()  # Soft delete: BaseModel.delete marca deleted=True.
        counts["soft_deleted"] += 1

    candidates[key] = kept
    return "updated" if changes or hours_changed else "unchanged"


def legacy_entry_plan(asic_name, directory_bases, db_cpt_bases):
    """Lista efectiva de entradas heredadas con su nombre de display.

    Devuelve ``(nombre_fuente, nombre_display, etiqueta_tipo, tipo, clave)``.
    El nombre pelado lo reclama el consultorio (CPT del directorio o CPT ya
    creado en la base); entre entradas heredadas homónimas sin CPT, se lo
    queda la primera de la lista y el resto carga con el sufijo del tipo
    (``"Cordero — SRI"``).
    """
    grouped = defaultdict(list)
    for section, entries in INSTITUTIONS.get(asic_name, {}).items():
        label = SECTION_TYPES[section]
        for entry in entries:
            name, tipo = entry if section in CLASSIFIED_SECTIONS else (entry, None)
            grouped[normalize_name(name)].append((name, label, tipo))

    planned = []
    for key, group in grouped.items():
        bare_slots = 0 if (key in directory_bases or key in db_cpt_bases) else 1
        for position, (name, label, tipo) in enumerate(group):
            if position < bare_slots:
                display = name
            else:
                display = f"{name}{SUFFIX_SEPARATOR}{DISAMBIGUATION_TAGS[label]}"
            planned.append((name, display, label, tipo, key))
    return planned


def create_legacy_institutions(
    base, org, asic_name, descriptions, directory_bases, counts, warnings
):
    """Crea las secciones heredadas de la presentación anterior.

    Hospitales, CDI, SRI, COP, ópticas, clínicas y CAT no vienen del directorio
    de consultorios: siguen saliendo de ``INSTITUTIONS``. La identidad es
    ``(ASIC, nombre base normalizado, tipo)`` — no el nombre exacto — para que
    las filas renombradas con sufijo por ``tachira_dedupe.py`` se reconozcan y
    no se dupliquen, y para que "El Oso" y "EL OSO" sean la misma fila.

    Los COP que supersede el directorio se quitaron de ``INSTITUTIONS``; los
    que supersede un CPT heredado (``COP_SUPERSEDED_BY_LEGACY_CPT``) se saltan
    sólo si el consultorio ya existe en la base, y se crean como respaldo si
    no, para que nombres como ``Fundahosta`` sigan siendo encontrables.
    """
    municipio = descriptions[asic_name]
    facility_index = defaultdict(set)
    for facility in Facility.objects.filter(geo_organization=org):
        facility_index[(normalized_base(facility.name), facility.facility_type)].add(
            facility.pk
        )
    db_cpt_bases = {
        key for (key, facility_type) in facility_index if facility_type == CPT_TYPE_ID
    }

    for name, display, label, tipo, key in legacy_entry_plan(
        asic_name, directory_bases, db_cpt_bases
    ):
        facility_type_id = REVERSE_REVERSE_FACILITY_TYPES[label]
        cop_superseded = facility_type_id == COP_TYPE_ID and (
            key in directory_bases
            or (
                (asic_name, key) in COP_SUPERSEDED_BY_LEGACY_CPT and key in db_cpt_bases
            )
        )
        if cop_superseded:
            counts["superseded"] += 1
            if (key, facility_type_id) not in facility_index:
                log(f"  {org.name}: COP '{name}' superseded por su consultorio")
            continue
        if (key, facility_type_id) in facility_index:
            counts["unchanged"] += 1
            continue
        created = create_institution(base, org, display, name, label, tipo, municipio)
        facility_index[(key, facility_type_id)].add(created.pk)
        counts["created"] += 1


def load_tachira_institutions(base):
    organizations = ensure_asic_organizations(base)
    descriptions = dict(ASICS)

    directory_by_asic = defaultdict(list)
    for record in DIRECTORIO:
        directory_by_asic[record["asic"]].append(record)

    directory_bases = directory_cpt_keys()
    candidates = group_cpt_facilities(organizations)

    asic_names = list(dict.fromkeys([*descriptions, *INSTITUTIONS, *directory_by_asic]))
    totals = {
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "superseded": 0,
        "soft_deleted": 0,
        "conflicts": 0,
    }
    warnings = []

    for asic_name in asic_names:
        org = organizations.get(asic_name)
        if org is None:
            log(f"  {asic_name}: se omite, no está declarado en tachira_asics.py")
            continue

        counts = {
            "created": 0,
            "updated": 0,
            "unchanged": 0,
            "superseded": 0,
            "soft_deleted": 0,
            "conflicts": 0,
        }

        create_legacy_institutions(
            base,
            org,
            asic_name,
            descriptions,
            directory_bases.get(asic_name, set()),
            counts,
            warnings,
        )

        asic_candidates = candidates[org.id]
        for record in directory_by_asic[asic_name]:
            counts[
                upsert_consultorio(base, org, record, asic_candidates, counts, warnings)
            ] += 1

        for key, value in counts.items():
            totals[key] += value

        log(
            f"  {asic_name}: {counts['created']} creados, "
            f"{counts['updated']} actualizados, {counts['unchanged']} sin cambios, "
            f"{counts['superseded']} COP superseded, "
            f"{counts['soft_deleted']} duplicados eliminados, "
            f"{counts['conflicts']} conflictos"
        )

    log(
        f"Seed de instituciones Táchira completado: {totals['created']} creados, "
        f"{totals['updated']} actualizados, {totals['unchanged']} sin cambios, "
        f"{totals['superseded']} COP superseded, "
        f"{totals['soft_deleted']} duplicados eliminados, "
        f"{totals['conflicts']} conflictos, en {len(asic_names)} ASIC"
    )

    if warnings:
        log(f"\nAdvertencias ({len(warnings)}):")
        for warning in warnings:
            log(f"  - {warning}")


if __name__ == "__main__":
    with care_fixture_context() as base:
        load_tachira_institutions(base)
