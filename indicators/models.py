from django.db import models


class MetricQuality(models.TextChoices):
    OK = "ok", "OK"
    PARTIAL = "partial", "Partial"
    NO_DATA = "no_data", "No Data"


class MetricSnapshot(models.Model):
    """Daily computed management metric snapshot for a single facility."""

    facility = models.ForeignKey(
        "facility.Facility",
        on_delete=models.CASCADE,
        related_name="metric_snapshots",
    )
    date = models.DateField()
    key = models.CharField(max_length=64)
    value = models.JSONField(default=dict)
    quality = models.CharField(
        max_length=16,
        choices=MetricQuality.choices,
        default=MetricQuality.OK,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["facility", "date", "key"],
                name="uniq_metric_snapshot_facility_date_key",
            ),
        ]
        indexes = [
            models.Index(fields=["key", "date"]),
            models.Index(fields=["facility", "date"]),
            models.Index(
                fields=["facility", "key", "-date"],
                name="idx_snap_fac_key_date_desc",
            ),
            models.Index(
                fields=["key", "facility", "-date"],
                name="idx_snap_key_fac_date_desc",
            ),
        ]
        ordering = ["-date", "key"]

    def __str__(self) -> str:
        return f"{self.facility_id}:{self.key}@{self.date} ({self.quality})"
