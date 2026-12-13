from django.apps import AppConfig


class PatientAuthConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "patient_auth"
    verbose_name = "Patient Email OTP & Password Auth"
