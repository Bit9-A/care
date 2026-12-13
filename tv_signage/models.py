import uuid

from django.db import models


class TvScreen(models.Model):
    """Pantalla TV vinculada a una sede (Facility) para mostrar turnos y video."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    facility = models.ForeignKey(
        "facility.Facility",
        on_delete=models.CASCADE,
        related_name="tv_screens",
    )
    code = models.CharField(max_length=32)
    name = models.CharField(max_length=120)
    is_active = models.BooleanField(default=True)
    device_id = models.UUIDField(null=True, blank=True, unique=True)
    secret_hash = models.CharField(max_length=256, blank=True, default="")
    revoked_at = models.DateTimeField(null=True, blank=True)

    # Configuración de layout y comportamiento (MVP: 4 paneles, rotación 8-10s)
    panels = models.PositiveSmallIntegerField(default=4)
    rotation_s = models.PositiveSmallIntegerField(default=10)
    next_count = models.PositiveSmallIntegerField(default=5)
    idle_video_s = models.PositiveSmallIntegerField(default=25)
    auto_call_first = models.BooleanField(default=True)
    pin_hash = models.CharField(max_length=256, blank=True, default="")

    video_playlist_id = models.CharField(
        max_length=100, blank=True, default="institucional"
    )
    assigned_playlist = models.ForeignKey(
        "TvVideoPlaylist",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="screens",
        help_text="Plantilla/lista de videos asignada a esta pantalla.",
    )
    video_fallback = models.CharField(
        max_length=255, blank=True, default="institucional.mp4"
    )
    specialties = models.ManyToManyField(
        "DisplaySpecialty",
        blank=True,
        related_name="tv_screens",
        help_text="Especialidades visibles en esta pantalla (vacío = todas las de la sede).",
    )
    locations = models.ManyToManyField(
        "emr.FacilityLocation",
        blank=True,
        related_name="tv_screens",
        help_text="Salas o ubicaciones visibles en esta pantalla (vacío = todas).",
    )
    resources = models.ManyToManyField(
        "emr.SchedulableResource",
        blank=True,
        related_name="tv_screens",
        help_text="Agendas o consultorios visibles en esta pantalla (vacío = todos).",
    )

    last_heartbeat_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["facility_id", "code"]
        unique_together = [("facility", "code")]
        verbose_name = "Pantalla TV"
        verbose_name_plural = "Pantallas TV"

    def __str__(self) -> str:
        return f"{self.code} - {self.name}"


class TvEnrollmentCode(models.Model):
    """Código temporal de 6 caracteres para vincular una TV sin credenciales fijas."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    screen = models.ForeignKey(
        TvScreen,
        on_delete=models.CASCADE,
        related_name="enrollment_codes",
    )
    code_hash = models.CharField(max_length=128, db_index=True)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    max_attempts = models.PositiveSmallIntegerField(default=5)
    used_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        "users.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Código de vinculación TV"
        verbose_name_plural = "Códigos de vinculación TV"

    def __str__(self) -> str:
        return f"Código({self.screen.code})"


class DisplaySpecialty(models.Model):
    """Mapeo de especialidad visible en TV hacia servicio/categoría de CARE."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    facility = models.ForeignKey(
        "facility.Facility",
        on_delete=models.CASCADE,
        related_name="tv_specialties",
    )
    name = models.CharField(max_length=120)
    shorthand = models.CharField(max_length=16)
    healthcare_service = models.ForeignKey(
        "emr.HealthcareService",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    token_category = models.ForeignKey(
        "emr.TokenCategory",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    room_label = models.CharField(max_length=80, blank=True, default="Consultorio")
    avg_consult_min = models.PositiveSmallIntegerField(default=15)
    min_consult_min = models.PositiveSmallIntegerField(default=10)
    max_consult_min = models.PositiveSmallIntegerField(default=20)
    is_sensitive = models.BooleanField(default=False)
    display_order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["facility_id", "display_order", "name"]
        verbose_name = "Especialidad en TV"
        verbose_name_plural = "Especialidades en TV"

    def __str__(self) -> str:
        return f"[{self.facility.name}] {self.shorthand} - {self.name}"

    def public_name(self) -> str:
        return "Consulta" if self.is_sensitive else self.name


class TvCallEvent(models.Model):
    """Registro del estado de llamado actual/reciente para la pantalla TV."""

    STATUS_LLAMADO = "LLAMADO"
    STATUS_EN_CONSULTA = "EN_CONSULTA"
    STATUS_FINALIZADO = "FINALIZADO"
    STATUS_CHOICES = [
        (STATUS_LLAMADO, "Llamado"),
        (STATUS_EN_CONSULTA, "En consulta"),
        (STATUS_FINALIZADO, "Finalizado"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    facility = models.ForeignKey(
        "facility.Facility",
        on_delete=models.CASCADE,
        related_name="tv_call_events",
    )
    booking = models.ForeignKey(
        "emr.TokenBooking",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tv_call_events",
    )
    token = models.ForeignKey(
        "emr.Token",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tv_call_events",
    )
    resource = models.ForeignKey(
        "emr.SchedulableResource",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    specialty_name = models.CharField(max_length=120)
    room_label = models.CharField(max_length=80, blank=True, default="")
    token_display = models.CharField(max_length=32)
    id_masked = models.CharField(max_length=32)
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_LLAMADO,
    )
    called_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-called_at"]
        indexes = [
            models.Index(
                fields=["facility", "status", "-called_at"],
                name="tv_call_fac_status_idx",
            )
        ]
        verbose_name = "Evento de llamado TV"
        verbose_name_plural = "Eventos de llamado TV"

    def __str__(self) -> str:
        return f"{self.token_display} ({self.status})"


class TvAuditLog(models.Model):
    """Auditoría de vinculación, revocación y llamados de TV."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    facility = models.ForeignKey(
        "facility.Facility",
        on_delete=models.CASCADE,
        related_name="tv_audit_logs",
    )
    screen = models.ForeignKey(
        TvScreen,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    action = models.CharField(max_length=64)
    actor = models.ForeignKey(
        "users.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    detail = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Auditoría TV"
        verbose_name_plural = "Auditorías TV"

    def __str__(self) -> str:
        return f"{self.action} ({self.created_at:%Y-%m-%d %H:%M})"


class TvPairingSession(models.Model):
    """Sesión temporal creada por una TV sin vincular para emparejarse vía QR."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    poll_secret_hash = models.CharField(max_length=128)
    screen = models.ForeignKey(
        TvScreen,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="pairing_sessions",
    )
    issued_credentials = models.JSONField(null=True, blank=True)
    expires_at = models.DateTimeField()
    claimed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Sesión QR TV"
        verbose_name_plural = "Sesiones QR TV"

    def __str__(self) -> str:
        return f"Pairing({self.id})"


class TvPlaylistVideo(models.Model):
    """Videos institucionales/educativos para la programación de sala de espera."""

    STATUS_CONVERTING = "converting"
    STATUS_READY = "ready"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [
        (STATUS_CONVERTING, "Convirtiendo a WebM"),
        (STATUS_READY, "Listo"),
        (STATUS_FAILED, "Error"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    facility = models.ForeignKey(
        "facility.Facility",
        on_delete=models.CASCADE,
        related_name="tv_playlist_videos",
    )
    title = models.CharField(max_length=160)
    video_file = models.FileField(upload_to="tv_videos/")
    original_filename = models.CharField(max_length=255, blank=True, default="")
    duration_seconds = models.PositiveIntegerField(default=0)
    display_order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_CONVERTING,
    )
    error_message = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["display_order", "created_at"]
        verbose_name = "Video de programación TV"
        verbose_name_plural = "Videos de programación TV"

    def __str__(self) -> str:
        return f"{self.title} ({self.status})"


class TvVideoPlaylist(models.Model):
    """Plantilla reutilizable de programación de videos para una o más pantallas TV."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    facility = models.ForeignKey(
        "facility.Facility",
        on_delete=models.CASCADE,
        related_name="tv_video_playlists",
    )
    name = models.CharField(max_length=120)
    description = models.CharField(max_length=255, blank=True, default="")
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-is_default", "name", "created_at"]
        verbose_name = "Lista de programación TV"
        verbose_name_plural = "Listas de programación TV"

    def __str__(self) -> str:
        return f"{self.name} ({self.facility.name})"


class TvVideoPlaylistItem(models.Model):
    """Video incluido en una lista de programación con su orden."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    playlist = models.ForeignKey(
        TvVideoPlaylist,
        on_delete=models.CASCADE,
        related_name="items",
    )
    video = models.ForeignKey(
        TvPlaylistVideo,
        on_delete=models.CASCADE,
        related_name="playlist_items",
    )
    display_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        unique_together = (("playlist", "video"),)
        ordering = ["display_order", "id"]
        verbose_name = "Item de lista TV"
        verbose_name_plural = "Items de lista TV"

    def __str__(self) -> str:
        return f"{self.playlist.name} -> {self.video.title}"
