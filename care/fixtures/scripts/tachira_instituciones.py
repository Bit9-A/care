"""Seed: instituciones de salud del estado Táchira agrupadas por ASIC.

Registra cada establecimiento del listado oficial como un ``Facility`` cuyo
``geo_organization`` es el ASIC al que pertenece. Los 25 ASIC ya existen como
organizaciones ``govt`` bajo Táchira (ver ``tachira_asics.py``); este script los
reutiliza y, si falta alguno, lo crea antes de cargar las instituciones.

Fuente: presentación "Distribución ASIC Estado Táchira con parroquias"
(láminas 6 a 30, dirección estadal de salud, datos ~2017-2018). Los nombres se
transcriben tal como aparecen en la fuente, incluidos sus errores de escritura;
no deben usarse para contacto ni verificación oficial.

Los hospitales cuyo tipo la fuente no indica se guardan con
``classification=None`` ("sin dato"), por eso la creación usa el ORM en lugar
de la API: el contrato de creación exige un Tipo I-IV para hospitales y CPT.

Uso:
    python manage.py load_fixtures --path care/fixtures/scripts/tachira_instituciones.py
"""

from care.emr.models.organization import Organization
from care.facility.models import Facility
from care.facility.models.facility import (
    CLASSIFIED_FACILITY_TYPES,
    REVERSE_REVERSE_FACILITY_TYPES,
)
from care.fixtures.context import care_fixture_context
from care.fixtures.scripts.tachira_asics import ASICS, ensure_govt_chain

GOVT = "govt"

# Clave de sección -> etiqueta exacta de FACILITY_TYPES.
SECTION_TYPES = {
    "hospitales": "Hospital",
    "consultorios": "Consultorio Popular (CPT)",
    "cdi": "Centro de Diagnóstico Integral (CDI)",
    "sri": "Sala de Rehabilitación Integral (SRI)",
    "cop": "Consultorio Odontológico Popular (COP)",
    "optica": "Óptica Popular (OP)",
    "clinica": "Clínica Popular (CP)",
    "cat": "Centro de Alta Tecnología (CAT)",
}

# Secciones cuyos registros llevan clasificación por complejidad (Tipo 1-4).
CLASSIFIED_SECTIONS = frozenset({"hospitales", "consultorios"})

SOURCE_NOTE = (
    "Fuente: distribución ASIC del estado Táchira (MPPS, datos ~2017-2018). "
    "Nombres transcritos de la fuente."
)

# ASIC (nombre tal como se sembró) -> secciones de instituciones.
# En "hospitales" y "consultorios" cada entrada es (nombre, tipo | None).
# En el resto, cada entrada es solo el nombre.
INSTITUTIONS = {
    "ASIC Hugo Murzi": {
        "hospitales": [
            ("Sanatorio Antituberculoso", None),
            ("Capitán Dr. Guillermo Hernández Jacobsen", None),
            ("Dr. Patrocinio Peñuela Ruiz", None),
        ],
        "consultorios": [
            ("Santa Teresa", 1),
            ("La Popita", 1),
            ("Cenacadet 1", 1),
            ("Las Mercedes", 1),
            ("EB Antonio Silva", 2),
            ("UBV", 2),
            ("Alberto Adriani", 3),
            ("UNEFA", 3),
            ("Niño Simón", 3),
        ],
        "cdi": ["Antituberculoso"],
        "sri": ["Antituberculoso"],
        "cop": ["IDT", "Villa Olímpica", "Los Kioscos"],
        "optica": ["Antituberculoso"],
    },
    "ASIC Antonio Rómulo Costa": {
        "consultorios": [
            ("Santa Clara", 1),
            ("Las Mesas", 2),
            ("José Gregorio Hernández", 2),
            ("Corazón de Jesús", 2),
            ("Potrerito", 2),
            ("Palmarito", 2),
            ("Guaina", 2),
            ("Base de Misiones Darío Vivas", 2),
            ("Seboruco", 3),
        ],
        "cdi": ["Las Mesas"],
        "sri": ["Las Mesas"],
        "cop": ["Las Mesas", "Seboruco"],
    },
    "ASIC Andrés Bello": {
        "consultorios": [
            ("Llano La Cruz", 2),
            ("La García", 2),
            ("Las Guamas", 2),
            ("El Fical", 2),
            ("Manuel Felipe Rugeles", 2),
            ("Mesa de Aura", 2),
            ("La Medicatura", 2),
            ("Pan de Azúcar", 2),
        ],
        "cdi": ["Cordero"],
        "sri": ["Cordero"],
        "cop": ["Cordero"],
    },
    "ASIC Ayacucho": {
        "hospitales": [
            ("Dr. Ernesto Segundo Paolini", None),
        ],
        "consultorios": [
            ("El Caliche", 1),
            ("El Topón", 2),
            ("9 de Diciembre", 3),
            ("Cristóbal Colón", 3),
            ("Lucateval", 3),
            ("Jesús de Nazareth", 3),
            ("Che Guevara", 3),
            ("La Trinidad", 3),
            ("Araguaney", 3),
        ],
        "cdi": ["Colón"],
        "sri": ["Colón"],
        "cop": [
            "Hospital Dr. Ernesto Segundo Paolini",
            "Las Flores",
            "La San Juana",
            "Los Chinatos",
            "Luis Abad Buitriago",
            "San Pedro del Río",
            "San Félix",
        ],
    },
    "ASIC Bolívar": {
        "hospitales": [
            ("Dr. Samuel Darío Maldonado", None),
        ],
        "consultorios": [
            ("Buena Vista", 1),
            ("El Recreo", 1),
            ("Alto Grande", 1),
            ("Peracal", 1),
            ("Las Adjuntas", 2),
            ("Palotal P/A", 2),
            ("Llano Jorge", 2),
            ("Bolivariana Rosa Inés", 2),
            ("José A. Páez", 2),
            ("La Popa", 2),
            ("Miranda", 2),
            ("Ruiz Pineda", 2),
            ("Lagunitas", 2),
            ("5 de Julio", 2),
            ("Tres Esquinas", 2),
            ("Pinto Salinas A y II", 2),
            ("Ezequiel Zamora I y II", 2),
            ("Corazón de mi Patria", 2),
            ("Libertadores de América", 2),
            ("Ocumare", 2),
            ("Cristo Rey", 2),
            ("A. Ricaurte", 2),
            ("Garrochal", 2),
            ("JJ Mora", 2),
            ("La Mulera", 2),
            ("Las Dantas", 2),
            ("El Palotal", 3),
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
        "consultorios": [
            ("Cuchilla del Carmen", 1),
            ("Las Margaritas", 2),
            ("El Diamante", 2),
            ("Mercado Mayorista", 2),
            ("Coconito", 2),
            ("El Junco", 2),
            ("Zorca", 2),
            ("La Florida", 2),
            ("San Rafael", 2),
            ("12 de Octubre", 2),
            ("Tucape", 2),
            ("Fundahosta", 2),
            ("Llanitos", 2),
            ("Hiranzo", 2),
            ("Gallardín I", 2),
            ("Gallardín II", 2),
            ("Palo Gordo", 3),
            ("Táriba", 3),
        ],
        "cdi": ["Táriba"],
        "sri": ["Táriba"],
        "cop": [
            "Unidad Sanitaria",
            "Palo Gordo I",
            "Palo Gordo II",
            "Fundahosta",
            "La Florida",
        ],
        # La fuente lo rotula "Consultorio Óptico Popular"; se registra como
        # Óptica Popular, el tipo equivalente del catálogo.
        "optica": ["Tucape", "Cárdenas"],
    },
    "ASIC Córdoba": {
        "consultorios": [
            ("Puente Salón", 1),
            ("La Laguna", 1),
            ("Santa Fe", 1),
            ("Veracruz", 2),
            ("Santa Ana", 2),
            ("Camping", 2),
            ("San Joaquín", 2),
            ("INAVI", 2),
            ("Centenario", 2),
            ("Dr. Anselmi Chávez", 3),
        ],
        "cdi": ["Dr. Gerson Mancipe"],
        "sri": ["Dr. Gerson Mancipe"],
        "cop": ["Santa Ana I", "Santa Ana II"],
    },
    "ASIC José María Vargas": {
        "consultorios": [
            ("Barrio El Río", 2),
            ("Riberas del Torbes", 2),
            ("Villa Olímpica", 2),
            ("El Paraíso", 2),
            ("4F", 2),
            ("Pasaje El Cambio", 2),
            ("Las Margaritas", 2),
            ("San Sebastián (23 de Enero)", 2),
            ("Bustamante", 2),
            ("Barrio Sucre", 2),
            ("La Tinta", 2),
            ("Santa Elena", 2),
            ("Pericos", 2),
            ("Monseñor Ramírez", 2),
            ("La Fapet", 2),
            ("Pozo Azul", 2),
            ("Zorca Providencia", 2),
            ("Lagunillas de Zorca", 2),
            ("Zorca San Isidro", 2),
            ("Zorca San Joaquín", 2),
            ("Barrancas parte alta", 2),
            ("Barrancas", 3),
            ("El Centro", 3),
            ("La Concordia", 3),
            ("La Popa", 3),
        ],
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
        "consultorios": [
            ("Teteo", 1),
            ("Caucaguita", 1),
            ("Las Cocuizas", 1),
            ("Chururu", 1),
            ("La Isla", 1),
            ("Colorada", 1),
            ("La Valeria", 1),
            ("Santo Domingo", 1),
            ("Jabillos", 1),
            ("El Jordán", 1),
            ("El Crisol", 1),
            ("Recta de Ayari", 1),
            ("El Monero", 1),
            ("El Pabellón", 2),
            ("San Lorenzo", 2),
            ("Naranjales", 3),
        ],
        "cdi": ["Fernández Feo"],
        "sri": ["Fernández Feo"],
        "cop": [
            "Hospital El Piñal",
            "El Piñal",
            "Naranjales",
            "Fundación",
            "27 de Febrero",
        ],
        "optica": ["Fernández Feo"],
    },
    "ASIC García de Hevia": {
        "consultorios": [
            ("Kilómetro 96", 1),
            ("La Carira", 1),
            ("Boca de Grita", 2),
            ("Orope", 2),
            ("San José de las Palmas", 2),
            ("Virgen de la Consolación", 2),
            ("El Legado de Chávez", 2),
            ("Manuel Reyes", 2),
            ("Por aquí pasó Chávez", 2),
            ("Che Guevara", 2),
            ("Unión Socialista", 2),
            ("Gral. Richard Torres", 2),
            ("Dr. José María Vargas", 2),
            ("La Fría", 3),
        ],
        "cdi": ["La Fría"],
        "sri": ["La Fría"],
        "cop": ["La Fría I", "La Fría II", "Orope"],
        "optica": ["García de Hevia"],
    },
    "ASIC Guásimos": {
        "consultorios": [
            ("Pueblo Chiquito", 1),
            ("Toiquito", 1),
            ("Santa Filomena", 2),
            ("La Victoria", 2),
            ("Palmira I", 2),
            ("Palmira II", 2),
            ("Patiecitos", 2),
            ("La Aduana", 2),
            ("El Abejal", 2),
            ("Toituna I", 2),
            ("La Blanca", 2),
            ("San Agatón", 2),
            ("Caneyes", 2),
            ("La Laguna", 2),
        ],
        "cdi": ["Palmira"],
        "sri": ["Palmira"],
        "cop": ["Palmira", "Seminario de Palmira"],
    },
    "ASIC Jacinto Convit": {
        "hospitales": [
            ("Hospital Central", None),
            ("Hospital Oncológico", None),
        ],
        "consultorios": [
            ("Caño Seco", 1),
            ("Mundo Nuevo", 1),
            ("La Palmita", 1),
            ("Mesa Rica", 1),
            ("La Ceiba", 1),
            ("Barrio Alianza", 1),
            ("Genaro Méndez", 1),
            ("Barrio Sucre", 1),
            ("La Guacara", 1),
            ("Telares", 1),
            ("Barrio Libertador", 1),
            ("Barrio Bolívar", 1),
            ("Barrio Sucre", 2),
            ("La Concordia (Cadela)", 2),
        ],
        "cdi": ["Dr. Jacinto Convit"],
        "sri": ["CORE 1"],
        "cop": [
            "Hospital Central de San Cristóbal",
            "Barrio Sucre",
            "Barrio Alianza",
            "Genaro Méndez",
            "El Liceo",
        ],
    },
    "ASIC Independencia": {
        "consultorios": [
            ("Peribeca", 1),
            ("La Laja", 1),
            ("Bellavista", 1),
            ("UNET", 1),
            ("Pueblo Nuevo", 1),
            ("Campo C", 1),
            ("El Llanito", 1),
            ("Cerro de la Laguna", 1),
            ("El Valle", 1),
            ("Tres Esquinas", 1),
            ("Caternica", 1),
            ("Santa Rita", 1),
            ("Mata de Guadua", 1),
            ("Páramo La Laja", 1),
            ("El Paraíso", 1),
            ("Capacho", 3),
        ],
        "cdi": ["Independencia"],
        "sri": ["Independencia"],
        "cop": ["Independencia", "Peribeca", "El Valle", "Capacho"],
        "optica": ["Independencia"],
    },
    "ASIC Jáuregui": {
        "hospitales": [
            ("Dr. Carlos Roa Moreno", None),
        ],
        "consultorios": [
            ("Venegara Abajo", 1),
            ("Venegara Arriba", 1),
            ("San Isidro de la Vega", 1),
            ("El Rosal", 1),
            ("Los Páramos", 1),
            ("Páramo el Verde", 1),
            ("Morretón", 1),
            ("Mesa del Palenque", 1),
            ("Santo Domingo", 1),
            ("Lagunitas", 1),
            ("Osorio", 1),
            ("Las Porqueras", 1),
            ("Llano Largo", 1),
            ("Pueblo Encima", 1),
            ("El Molino", 2),
            ("Simón Rodríguez", 2),
            ("San Agustín", 2),
            ("Santa Ana del Valle", 2),
            ("Babuquena", 2),
            ("Caricuena", 2),
            ("El Terminal", 2),
            ("Artes y Oficios", 2),
            ("Quebrada San José", 2),
            ("La Guanare", 2),
            ("Venegara", 2),
            ("Sabana Grande", 2),
            ("Pueblo Hondo", 2),
            ("El Cobre", 3),
        ],
        "cdi": ["La Grita"],
        "sri": ["La Grita"],
        "cop": [
            "Hospital Dr. Carlos Roa Moreno",
            "La Grita",
            "Sabana Grande",
            "Pueblo Hondo",
            "El Cobre",
        ],
        "optica": ["La Grita"],
    },
    "ASIC Junín": {
        "hospitales": [
            ("Pbro. Justo Pastor Arias", None),
        ],
        "consultorios": [
            ("La Plamita", 1),
            ("Fiquero", 1),
            ("La Sabana", 1),
            ("Bicentenario", 1),
            ("Cafetal", 2),
            ("Rosal", 2),
            ("Ruiz Pineda", 2),
            ("La Victoria", 2),
            ("El Poblado", 2),
            ("San Diego", 2),
            ("El Hoyito", 2),
            ("Bolivia", 2),
            ("Pórtico", 2),
            ("Baritalia", 2),
            ("El Guayabal", 2),
            ("Villa Bahareque", 2),
            ("Chicaro", 2),
            ("La Vega", 2),
            ("La Colina", 2),
            ("El Pabellón", 2),
            ("Cuqui", 2),
            ("Alineadero", 2),
            ("Buenos Aires", 2),
            ("Bramón", 3),
            ("Rubio", 3),
            ("Delicias", 3),
        ],
        "cdi": ["Rubio"],
        "sri": ["Rubio"],
        "cop": [
            "Hospital Pbro. Justo Pastor Arias",
            "Bramón",
            "Delicias",
            "Rubio",
        ],
        "optica": ["Rubio"],
    },
    "ASIC Libertad": {
        "consultorios": [
            ("Cedralito", 1),
            ("Santa Rita de Miraflores", 1),
            ("Barro Amarillo", 2),
            ("Palo Gordo", 2),
            ("Los Cacaos", 2),
            ("San Anita", 2),
            ("Santa Cruz de la Victoria", 2),
            ("Cipriano Castro", 2),
            ("Casa de los Abuelos", 2),
            ("Aldea Monagas", 2),
            ("Hato de la Virgen", 2),
        ],
        "cdi": ["Libertad"],
        "sri": ["Libertad"],
        "cop": ["Libertad", "Aldea Monagas"],
    },
    "ASIC Libertador": {
        "consultorios": [
            ("Campo Hermoso", 1),
            ("Buena Vista", 1),
            ("La Pita", 1),
            ("La Tala", 1),
            ("Km 22", 1),
            ("Coloradas", 1),
            ("Abejales", 1),
            ("Los Bancos", 1),
            ("La Pedrera", 2),
            ("El Milagro", 2),
            ("Campo Barinas", 2),
            ("Puerto Nuevo", 2),
            ("Abejales", 3),
            ("San Joaquín de Navay", 3),
        ],
        "cdi": ["Abejales"],
        "sri": ["Abejales"],
        "cop": ["Abejales I", "Abejales II", "San Joaquín de Navay"],
    },
    "ASIC Michelena": {
        "consultorios": [
            ("Los Loros", 1),
            ("Llano Grande", 1),
            ("La Montaña", 1),
            ("La Cúspide", 1),
            ("El Uvito", 2),
            ("La Alcaldía", 2),
            ("La Pradera", 2),
            ("El Molino", 2),
            ("Lobatera", 2),
            ("La Curva", 2),
            ("Boca de Monte", 2),
            ("Volador", 2),
            ("Potrero de las Casas", 2),
            ("La Llanada", 2),
            ("Cazadero", 2),
            ("Las Minas", 2),
            ("Michelena", 3),
            ("Lobatera", 3),
            ("Borota", 3),
        ],
        "cdi": ["Michelena"],
        "sri": ["Michelena"],
        "cop": ["Michelena I", "Michelena II", "Lobatera", "Borota", "Las Minas"],
    },
    "ASIC Panamericano": {
        "hospitales": [
            ("Coloncito", 1),
        ],
        "consultorios": [
            ("Caño Blanco", 1),
            ("Las Palmas", 1),
            ("23 de Enero", 1),
            ("La Palmita", 2),
            ("Caño Cucharón", 2),
            ("La Prefectura", 2),
            ("Barrio Bolívar", 2),
            ("Casco Central", 2),
            ("Mata de Guineo", 2),
            ("El Tesoro", 2),
            ("Umuquena", 3),
        ],
        "cdi": ["Coloncito"],
        "sri": ["Coloncito"],
        "cop": ["Hospital I Coloncito", "Coloncito", "Umuquena", "La Palmita"],
        "optica": ["Coloncito"],
    },
    "ASIC Ureña": {
        "consultorios": [
            ("El Palmar", 1),
            ("Integración", 2),
            ("Base de Misiones", 2),
            ("Cementerio", 2),
            ("Las Flores", 2),
            ("Gonzalo Castellanos", 2),
            ("Bolivariano", 2),
            ("El Palmar", 2),
            ("Tienditas", 2),
            ("La Mulata", 2),
            ("La Rinconada", 2),
            ("Ruiz Pineda", 2),
            ("Bloques", 2),
            ("Bonilla", 2),
            ("El Palmar", 3),
        ],
        "cdi": ["Ureña"],
        "sri": ["Ureña"],
        "cop": ["Ureña", "Tienditas"],
        "optica": ["Ureña"],
    },
    "ASIC Sabaneta": {
        "consultorios": [
            ("Cuesta El Trapiche I", 2),
            ("Cuesta El Trapiche II", 2),
            ("Sabaneta", 2),
            ("El Bolivariano", 2),
            ("Simón Bolívar", 2),
            ("Sabana Larga", 2),
            ("Amanecer (4 de Febrero)", 2),
            ("La Hortiza", 2),
            ("La Hortiza (Manuelita Sáenz)", 2),
            ("Invicto de América", 2),
            ("El Legado de Chávez", 2),
        ],
        "cdi": ["Sabaneta"],
        "sri": ["Sabaneta"],
        "cop": ["Sabaneta"],
    },
    "ASIC Samuel Darío Maldonado": {
        "consultorios": [
            ("Bocono", 1),
            ("Portachuelo", 1),
            ("El Salado", 2),
            ("Las Neblinas", 2),
            ("Tendida Baja", 2),
            ("Tendida Alta", 2),
            ("Las Cocuizas", 2),
            ("La Tendida", 3),
            ("Hernández", 3),
            ("San Simón", 3),
        ],
        "cdi": ["Samuel Darío Maldonado"],
        "sri": ["Samuel Darío Maldonado"],
        "cop": ["Tendida I", "Tendida II", "Hernández", "San Simón"],
    },
    "ASIC Torbes": {
        "consultorios": [
            ("El Bote", 1),
            ("Funda Común", 2),
            ("Walter Márquez", 2),
            ("Sector B", 2),
            ("Fuerte Murachí", 2),
            ("Palmar de La Copé", 2),
            ("El Corozo", 2),
            ("Agua Dulce", 2),
            ("Rincón de la Vega", 2),
            ("Palmar de La Copé", 3),
        ],
        "cdi": ["San Josecito"],
        "sri": ["San Josecito"],
        "cop": [
            "San Josecito I",
            "San Josecito II",
            "Fuerte Murachí",
            "Palmar de La Copé",
        ],
        "optica": ["San Josecito"],
    },
    "ASIC Sucre": {
        "consultorios": [
            ("La Colorada", 1),
            ("La Pérez", 1),
            ("San Antonio del Bojal", 1),
            ("Los Picachos", 1),
            ("Mesa de San Antonio", 1),
            ("La Polonia", 1),
            ("Río Azul", 1),
            ("Los Leones", 1),
            ("Las Palmas", 1),
            ("Mesa del Tigre", 1),
            ("La Blanca", 1),
            ("José Gregorio Hernández", 2),
            ("Las Tres Marías", 2),
            ("El Centro", 2),
            ("Queniquea", 3),
            ("San Pablo", 3),
            ("San José de Bolívar", 3),
        ],
        "cdi": ["Queniquea"],
        "sri": ["Queniquea"],
        "cop": ["San Pablo", "Queniquea I", "Queniquea II", "San José de Bolívar"],
    },
    "ASIC Uribante": {
        "hospitales": [
            ("San Roque", 1),
        ],
        "consultorios": [
            ("Los Mesones", 1),
            ("Tenegas", 1),
            ("Angelitos", 1),
            ("Santa Marta", 1),
            ("Las Abras", 1),
            ("Plan de Rubio", 1),
            ("San Miguel", 1),
            ("San Pedro", 1),
            ("San Francisco", 1),
            ("Laguna del Socorro", 2),
            ("Calle Nueva", 2),
            ("Laguna de García", 2),
            ("Corpoelec", 2),
            ("Santa Rosa", 2),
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


def create_institution(base, org, name, facility_type_label, tipo, municipio):
    facility_type_id = REVERSE_REVERSE_FACILITY_TYPES[facility_type_label]
    classification = tipo if facility_type_id in CLASSIFIED_FACILITY_TYPES else None

    if Facility.objects.filter(
        name=name,
        geo_organization=org,
        facility_type=facility_type_id,
        classification=classification,
    ).exists():
        return False

    Facility.objects.create(
        name=name,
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
    return True


def load_tachira_institutions(base):
    organizations = ensure_asic_organizations(base)
    descriptions = dict(ASICS)

    created = 0
    skipped = 0

    for asic_name, sections in INSTITUTIONS.items():
        org = organizations[asic_name]
        municipio = descriptions[asic_name]
        asic_created = 0

        for section, entries in sections.items():
            facility_type_label = SECTION_TYPES[section]
            for entry in entries:
                if section in CLASSIFIED_SECTIONS:
                    name, tipo = entry
                else:
                    name, tipo = entry, None
                if create_institution(
                    base, org, name, facility_type_label, tipo, municipio
                ):
                    asic_created += 1
                    created += 1
                else:
                    skipped += 1

        log(f"  {asic_name}: {asic_created} instituciones registradas")

    log(
        f"Seed de instituciones Táchira completado: {created} creadas, "
        f"{skipped} ya existían, en {len(INSTITUTIONS)} ASIC"
    )


if __name__ == "__main__":
    with care_fixture_context() as base:
        load_tachira_institutions(base)
