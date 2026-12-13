import copy
import logging
import os

from django.conf import settings
from django.core.mail import EmailMessage, get_connection
from django.core.mail.backends.base import BaseEmailBackend
from django.core.mail.backends.smtp import EmailBackend as SmtpEmailBackend

logger = logging.getLogger(__name__)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


class FallbackEmailBackend(BaseEmailBackend):
    """SMTP backend con proveedor secundario automático (ej. Brevo -> Resend)."""

    def send_messages(self, email_messages):
        if not email_messages:
            return 0

        primary = SmtpEmailBackend(
            host=settings.EMAIL_HOST,
            port=settings.EMAIL_PORT,
            username=settings.EMAIL_HOST_USER,
            password=settings.EMAIL_HOST_PASSWORD,
            use_tls=settings.EMAIL_USE_TLS,
            use_ssl=getattr(settings, "EMAIL_USE_SSL", False),
            timeout=getattr(settings, "EMAIL_TIMEOUT", 5),
            fail_silently=False,
        )

        primary_exc: Exception | None = None
        try:
            sent = primary.send_messages(email_messages)
            if sent:
                return sent
        except Exception as exc:
            primary_exc = exc
            logger.warning(
                "SMTP primario (%s) falló (%s); intentando respaldo.",
                settings.EMAIL_HOST,
                exc,
            )

        fallback_host = os.environ.get("EMAIL_FALLBACK_HOST", "").strip()
        if not fallback_host:
            if self.fail_silently:
                return 0
            if primary_exc is not None:
                raise primary_exc
            return 0

        fallback_from = os.environ.get("EMAIL_FALLBACK_FROM", "").strip()
        messages_to_send = email_messages
        if fallback_from:
            messages_to_send = []
            for msg in email_messages:
                cloned = copy.copy(msg)
                cloned.from_email = fallback_from
                messages_to_send.append(cloned)

        fallback = SmtpEmailBackend(
            host=fallback_host,
            port=_env_int("EMAIL_FALLBACK_PORT", 587),
            username=os.environ.get("EMAIL_FALLBACK_USER", ""),
            password=os.environ.get("EMAIL_FALLBACK_PASSWORD", ""),
            use_tls=_env_bool("EMAIL_FALLBACK_USE_TLS", True),
            use_ssl=_env_bool("EMAIL_FALLBACK_USE_SSL", False),
            timeout=getattr(settings, "EMAIL_TIMEOUT", 5),
            fail_silently=self.fail_silently,
        )
        return fallback.send_messages(messages_to_send)


def send_patient_email(
    *,
    subject: str,
    message: str,
    recipient_list: list[str],
    fail_silently: bool = False,
) -> bool:
    """Envía correo de paciente usando FallbackEmailBackend cuando está activo SMTP."""
    if settings.EMAIL_BACKEND == "django.core.mail.backends.smtp.EmailBackend":
        connection = FallbackEmailBackend(fail_silently=fail_silently)
    else:
        connection = get_connection(fail_silently=fail_silently)

    email = EmailMessage(
        subject=subject,
        body=message,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=recipient_list,
        connection=connection,
    )
    sent = email.send(fail_silently=fail_silently)
    return bool(sent)
