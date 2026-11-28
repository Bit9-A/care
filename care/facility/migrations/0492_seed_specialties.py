from django.db import migrations

SPECIALTIES = [
    "Medicina General",
    "Medicina Familiar",
    "Medicina Interna",
    "Pediatría",
    "Ginecología y Obstetricia",
    "Cardiología",
    "Medicina de Emergencias",
    "Cirugía General",
    "Traumatología y Ortopedia",
    "Anestesiología",
    "Medicina Crítica",
    "Neumología",
    "Gastroenterología",
    "Nefrología",
    "Endocrinología y Metabolismo",
    "Neurología",
    "Psiquiatría",
    "Dermatología",
    "Oftalmología",
    "Otorrinolaringología",
    "Urología",
    "Cirugía Pediátrica",
    "Oncología Médica",
    "Hematología",
    "Reumatología",
    "Infectología",
    "Alergología e Inmunología",
    "Geriatría",
    "Medicina Física y Rehabilitación",
    "Cuidados Paliativos",
    "Odontología",
    "Cirugía Oral y Maxilofacial",
    "Psicología",
    "Nutrición y Dietética",
    "Genética Médica",
    "Medicina del Deporte",
    "Imagenología",
    "Laboratorio Clínico",
    "Anatomía Patológica",
    "Banco de Sangre",
    "Medicina Transfusional",
    "Endoscopia",
    "Hemodiálisis",
    "Medicina Nuclear",
    "Radioterapia",
    "Fisioterapia",
    "Terapia Ocupacional",
    "Fonoaudiología",
    "Optometría",
]


def seed_specialties(apps, schema_editor):
    Specialty = apps.get_model("facility", "Specialty")
    for index, name in enumerate(SPECIALTIES):
        if Specialty.objects.filter(name__iexact=name).exists():
            continue
        Specialty.objects.create(
            name=name,
            description="",
            sort_order=index,
            is_active=True,
        )


class Migration(migrations.Migration):
    dependencies = [
        ("facility", "0491_specialty_facility_specialties"),
    ]

    operations = [
        migrations.RunPython(seed_specialties, migrations.RunPython.noop),
    ]
