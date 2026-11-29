from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.utils.translation import gettext_lazy as _


class FacilityWorkingHours(models.Model):
    """Opening hours of a facility for a single weekday.

    Times are local wall-clock values: no timezone conversion and no overnight
    ranges. A 24-hour facility uses ``is_24_hours`` instead of a 00:00-23:59
    range.
    """

    facility = models.ForeignKey(
        "facility.Facility", on_delete=models.CASCADE, related_name="working_hours"
    )
    # 0 = Monday .. 6 = Sunday (ISO weekday)
    day_of_week = models.PositiveSmallIntegerField()
    is_closed = models.BooleanField(default=False)
    is_24_hours = models.BooleanField(default=False)
    open_time = models.TimeField(null=True, blank=True)
    close_time = models.TimeField(null=True, blank=True)

    class Meta:
        verbose_name_plural = "Facility Working Hours"
        ordering = ["day_of_week"]
        unique_together = ("facility", "day_of_week")
        constraints = [
            models.CheckConstraint(
                condition=~Q(is_closed=True, is_24_hours=True),
                name="facility_working_hours_not_closed_and_24h",
            ),
            models.CheckConstraint(
                condition=(
                    Q(is_closed=True)
                    | Q(is_24_hours=True)
                    | (
                        Q(open_time__isnull=False)
                        & Q(close_time__isnull=False)
                        & Q(open_time__lt=F("close_time"))
                    )
                ),
                name="facility_working_hours_times_required",
            ),
        ]

    def __str__(self):
        return f"{self.facility_id} - day {self.day_of_week}"

    def clean(self):
        """Mirror the DB check constraints with readable messages.

        The API validates the same rules through ``FacilityWorkingHoursSpec``;
        this covers the backoffice and direct model usage.
        """
        errors = {}
        if self.is_closed and self.is_24_hours:
            errors["is_closed"] = _("A day cannot be both closed and open 24 hours.")
        elif self.is_closed or self.is_24_hours:
            if self.open_time is not None or self.close_time is not None:
                errors["open_time"] = _(
                    "Closed or 24 hour days cannot have opening and closing times."
                )
        elif self.open_time is None or self.close_time is None:
            errors["open_time"] = _(
                "Opening and closing times are required for open days."
            )
        elif self.open_time >= self.close_time:
            errors["close_time"] = _("Closing time must be after opening time.")

        if errors:
            raise ValidationError(errors)
