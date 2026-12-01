"""Seed idempotente: departamentos y profesionales para los centros del Táchira.

Agrega departamentos (FacilityOrganization) a las instituciones del Táchira
y registra médicos, enfermeros y farmacéuticos vinculados a cada departamento,
con programación de consulta pública para los médicos.

Ejecutar con:

    python manage.py load_fixtures --path care/fixtures/scripts/tachira_departamentos_profesionales.py
"""

from datetime import timedelta

from django.utils import timezone

from care.emr.models.organization import FacilityOrganization, FacilityOrganizationUser, Organization
from care.emr.models.scheduling.schedule import Schedule
from care.emr.resources.user.spec import GenderChoices
from care.facility.models import Facility
from care.fixtures.constants import DEFAULT_AVAILABILITY
from care.fixtures.context import care_fixture_context
from care.users.models import User

PASSWORD = "Ohcn@123"

HOSPITAL_DEPARTMENTS = [
    "Medicina General",
    "Emergencias",
    "Laboratorio",
    "Farmacia",
    "Cardiología",
    "Pediatría",
    "Obstetricia y Ginecología",
    "Traumatología",
    "Neurología",
    "Dermatología",
    "Oftalmología",
    "Radiología",
    "Gastroenterología",
    "Endocrinología",
]

PEDIATRIC_DEPARTMENTS = [
    "Pediatría",
    "Emergencias",
    "Medicina General",
    "Laboratorio",
    "Farmacia",
    "Cardiología",
    "Neurología",
    "Traumatología",
    "Dermatología",
    "Oftalmología",
    "Radiología",
]

AMBULATORIO_DEPARTMENTS = [
    "Medicina General",
    "Emergencias",
    "Pediatría",
    "Obstetricia y Ginecología",
    "Laboratorio",
    "Farmacia",
]

FACILITY_DEPT_MAP = {
    "Fundahosta": HOSPITAL_DEPARTMENTS,
    "Hospital Central de San Cristóbal": HOSPITAL_DEPARTMENTS,
    "Hospital Pediátrico de San Cristóbal": PEDIATRIC_DEPARTMENTS,
    "Hospital General de Rubio": HOSPITAL_DEPARTMENTS,
    "Hospital de Delicias": AMBULATORIO_DEPARTMENTS + ["Traumatología", "Cardiología"],
    "Hospital de Lobatera": AMBULATORIO_DEPARTMENTS + ["Traumatología"],
    "Hospital de Ureña": AMBULATORIO_DEPARTMENTS + ["Cardiología", "Traumatología"],
    "Hospital de San Juan de Colón": AMBULATORIO_DEPARTMENTS + ["Cardiología", "Traumatología"],
    "Ambulatorio Urbano Tariba": AMBULATORIO_DEPARTMENTS,
    "Ambulatorio Urbano Michelena": AMBULATORIO_DEPARTMENTS,
}

# (username, first_name, last_name, gender, role_name, facility_name, department_name)
PROFESSIONALS = [
    # Fundahosta (Táriba)
    ("dr_perez_ped", "José Gregorio", "Pérez", GenderChoices.male.value, "Médico", "Fundahosta", "Pediatría"),
    ("dra_mendoza_card", "Carmen Elena", "Mendoza", GenderChoices.female.value, "Médico", "Fundahosta", "Cardiología"),
    ("dra_salazar_gin", "Andreína", "Salazar", GenderChoices.female.value, "Médico", "Fundahosta", "Obstetricia y Ginecología"),
    ("dr_morales_trau", "Rafael", "Morales", GenderChoices.male.value, "Médico", "Fundahosta", "Traumatología"),
    ("enf_suarez_tar", "Yelitza", "Suárez", GenderChoices.female.value, "Enfermero", "Fundahosta", "Emergencias"),
    ("farm_rojas_tar", "Eduardo", "Rojas", GenderChoices.male.value, "Farmacéutico", "Fundahosta", "Farmacia"),
    # Hospital Central de San Cristóbal
    ("dr_ramirez_card", "Carlos Eduardo", "Ramírez", GenderChoices.male.value, "Médico", "Hospital Central de San Cristóbal", "Cardiología"),
    ("dra_castillo_med", "Sofía", "Castillo", GenderChoices.female.value, "Médico", "Hospital Central de San Cristóbal", "Medicina General"),
    ("dr_alvarado_neuro", "Héctor", "Alvarado", GenderChoices.male.value, "Médico", "Hospital Central de San Cristóbal", "Neurología"),
    ("dra_bravo_emer", "Mariana", "Bravo", GenderChoices.female.value, "Médico", "Hospital Central de San Cristóbal", "Emergencias"),
    ("dra_chacon_derm", "Valeria", "Chacón", GenderChoices.female.value, "Médico", "Hospital Central de San Cristóbal", "Dermatología"),
    ("enf_molina_hc", "Norka", "Molina", GenderChoices.female.value, "Enfermero", "Hospital Central de San Cristóbal", "Emergencias"),
    ("farm_pineda_hc", "Andrés", "Pineda", GenderChoices.male.value, "Farmacéutico", "Hospital Central de San Cristóbal", "Farmacia"),
    # Hospital Pediátrico de San Cristóbal
    ("dra_vivas_ped", "Lucía", "Vivas", GenderChoices.female.value, "Médico", "Hospital Pediátrico de San Cristóbal", "Pediatría"),
    ("dr_contreras_ped", "Alejandro", "Contreras", GenderChoices.male.value, "Médico", "Hospital Pediátrico de San Cristóbal", "Cardiología"),
    ("enf_zambrano_ped", "Rosa", "Zambrano", GenderChoices.female.value, "Enfermero", "Hospital Pediátrico de San Cristóbal", "Emergencias"),
    # Ambulatorio Urbano Tariba
    ("dr_vargas_amb", "Luis Alberto", "Vargas", GenderChoices.male.value, "Médico", "Ambulatorio Urbano Tariba", "Medicina General"),
    ("dra_parra_amb", "Gabriela", "Parra", GenderChoices.female.value, "Médico", "Ambulatorio Urbano Tariba", "Obstetricia y Ginecología"),
    # Hospital General de Rubio
    ("dra_duarte_rub", "Valentina", "Duarte", GenderChoices.female.value, "Médico", "Hospital General de Rubio", "Medicina General"),
    ("dr_sanchez_rub", "Miguel Ángel", "Sánchez", GenderChoices.male.value, "Médico", "Hospital General de Rubio", "Traumatología"),
    # Otros hospitales y ambulatorios
    ("dra_useche_del", "Paola", "Useche", GenderChoices.female.value, "Médico", "Hospital de Delicias", "Medicina General"),
    ("dr_garcia_lob", "Fernando", "García", GenderChoices.male.value, "Médico", "Hospital de Lobatera", "Medicina General"),
    ("dra_mendez_mic", "Daniela", "Méndez", GenderChoices.female.value, "Médico", "Ambulatorio Urbano Michelena", "Pediatría"),
    ("dr_quintero_ure", "Ricardo", "Quintero", GenderChoices.male.value, "Médico", "Hospital de Ureña", "Medicina General"),
    ("dra_arias_col", "Camila", "Arias", GenderChoices.female.value, "Médico", "Hospital de San Juan de Colón", "Obstetricia y Ginecología"),
]


def log(message):
    print(message)  # noqa: T201


def load_tachira_departamentos_profesionales(base):
    roles = base.get_roles()
    default_role_org = Organization.objects.get(org_type="role", name="Personal")
    role_orgs = {
        name: Organization.objects.filter(org_type="role", name=name).first()
        or default_role_org
        for name in ("Médico", "Enfermero", "Farmacéutico")
    }

    dept_cache: dict[tuple[str, str], str] = {}
    created_depts = 0

    for facility_name, dept_names in FACILITY_DEPT_MAP.items():
        facility = Facility.objects.filter(name=facility_name).first()
        if not facility:
            log(f"  [omitido] Centro no encontrado: {facility_name}")
            continue

        facility_id = str(facility.external_id)
        existing = {
            org.name: str(org.external_id)
            for org in FacilityOrganization.objects.filter(facility=facility)
        }
        for dept_name in dept_names:
            if dept_name in existing:
                dept_cache[(facility_name, dept_name)] = existing[dept_name]
            else:
                created = base.create_facility_organization(facility_id, name=dept_name)
                dept_cache[(facility_name, dept_name)] = str(created.id)
                created_depts += 1

    log(f"Departamentos listos (nuevos creados: {created_depts})")

    now = timezone.now()
    valid_from = (now + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S")
    valid_to = (now + timedelta(days=30)).strftime("%Y-%m-%dT23:59:59")

    created_users = 0
    linked_users = 0
    created_schedules = 0

    role_user_type = {
        "Médico": "doctor",
        "Enfermero": "nurse",
        "Farmacéutico": "pharmacist",
    }

    for idx, (username, first_name, last_name, gender, role_name, facility_name, dept_name) in enumerate(PROFESSIONALS, start=1):
        facility = Facility.objects.filter(name=facility_name).first()
        if not facility or not facility.geo_organization:
            continue

        facility_id = str(facility.external_id)
        geo_id = str(facility.geo_organization.external_id)
        role = roles[role_name]
        role_org = role_orgs[role_name]

        user = User.objects.filter(username=username).first()
        if not user:
            extra_fields = {
                "user_type": role_user_type[role_name],
                "cedula": f"V-{15_200_000 + idx}",
            }
            if role_name == "Médico":
                extra_fields["mpps_code"] = f"MPPS-{42000 + idx}"
                extra_fields["doctor_medical_council_registration"] = f"CMT-{8100 + idx}"

            created_user = base.create_user(
                geo_id,
                role_orgs=[
                    {
                        "organization": str(role_org.external_id),
                        "role": str(role.id),
                    }
                ],
                username=username,
                first_name=first_name,
                last_name=last_name,
                email=f"{username}@spns.tachira.gob.ve",
                gender=gender,
                password=PASSWORD,
                **extra_fields,
            )
            user = User.objects.get(external_id=created_user.id)
            created_users += 1

        dept_ext_id = dept_cache.get((facility_name, dept_name))
        if dept_ext_id:
            dept_obj = FacilityOrganization.objects.get(external_id=dept_ext_id)
            if not FacilityOrganizationUser.objects.filter(
                organization=dept_obj, user=user
            ).exists():
                base.add_user_to_facility_organization(
                    facility_id,
                    dept_ext_id,
                    str(user.external_id),
                    str(role.id),
                )
                linked_users += 1

        if role_name == "Médico":
            has_schedule = Schedule.objects.filter(
                resource__facility=facility,
                resource__user=user,
            ).exists()
            if not has_schedule:
                base.create_schedule(
                    facility_id,
                    resource_type="practitioner",
                    resource_id=str(user.external_id),
                    name=f"Consulta de {dept_name}",
                    valid_from=valid_from,
                    valid_to=valid_to,
                    availabilities=[DEFAULT_AVAILABILITY],
                )
                created_schedules += 1

    log(
        f"Profesionales creados: {created_users} | "
        f"Vínculos a departamentos: {linked_users} | "
        f"Agendas creadas: {created_schedules}"
    )


if __name__ == "__main__":
    with care_fixture_context() as base:
        load_tachira_departamentos_profesionales(base)
