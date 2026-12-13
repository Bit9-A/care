from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed

from tv_signage.services.enrollment import verify_device_credentials


class DevicePrincipal:
    """Representa una pantalla TV autenticada mediante credencial de dispositivo."""

    is_authenticated = True
    is_anonymous = False

    def __init__(self, screen):
        self.screen = screen
        self.id = screen.device_id
        self.facility_id = screen.facility_id

    def __str__(self) -> str:
        return f"TvDevice({self.screen.code})"


class DeviceAuthentication(BaseAuthentication):
    """Autentica `Authorization: Device <device_id>:<secret>`."""

    keyword = "Device"
    expected_parts = 2

    def authenticate(self, request):
        auth_header = request.META.get("HTTP_AUTHORIZATION", "")
        if not auth_header:
            return None

        parts = auth_header.split(" ", 1)
        if len(parts) != self.expected_parts or parts[0] != self.keyword:
            return None

        credentials = parts[1].strip()
        if ":" not in credentials:
            raise AuthenticationFailed("Credencial de dispositivo inválida.")

        device_id, raw_secret = credentials.split(":", 1)
        screen = verify_device_credentials(device_id.strip(), raw_secret.strip())
        if screen is None:
            raise AuthenticationFailed("Dispositivo no autorizado o revocado.")

        return (DevicePrincipal(screen), screen)

    def authenticate_header(self, request):
        return self.keyword
