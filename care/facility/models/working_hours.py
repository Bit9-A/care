from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.utils.translation import gettext_lazy as _


class FacilityWorkingHours(models.Model):
    """Opening hours of a facility for a single weekday.

    Times are local wall-clock values: no timezone conversion and no overnight
    ranges. A 24-hour facility uses ``is_24_hours`` instead of a 00:00-23:59
    range. ``open_time_2``/``close_time_2`` hold the optional second range of a
    split shift, which starts when the first range is over.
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
    # Optional second range of the same day ("jornada partida"), e.g.
    # 08:00-12:00 and 13:00-16:00. Kept in the same row so a weekday still maps
    # to a single object; both times are either set or both null.
    open_time_2 = models.TimeField(null=True, blank=True)
    close_time_2 = models.TimeField(null=True, blank=True)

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
            models.CheckConstraint(
                condition=(
                    (Q(open_time_2__isnull=True) & Q(close_time_2__isnull=True))
                    | (Q(open_time_2__isnull=False) & Q(close_time_2__isnull=False))
                ),
                name="facility_working_hours_second_range_paired",
            ),
            models.CheckConstraint(
                condition=(
                    (Q(open_time_2__isnull=True) & Q(close_time_2__isnull=True))
                    | (
                        Q(open_time__isnull=False)
                        & Q(close_time__isnull=False)
                        & Q(open_time_2__isnull=False)
                        & Q(close_time_2__isnull=False)
                        & Q(open_time_2__lt=F("close_time_2"))
                        # Split shifts do not overlap: the second range starts
                        # when the first one is over (touching is allowed).
                        & Q(open_time_2__gte=F("close_time"))
                    )
                ),
                name="facility_working_hours_second_range_ordered",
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
            if (
                self.open_time is not None
                or self.close_time is not None
                or self.open_time_2 is not None
                or self.close_time_2 is not None
            ):
                errors["open_time"] = _(
                    "Closed or 24 hour days cannot have opening and closing times."
                )
        elif self.open_time is None or self.close_time is None:
            errors["open_time"] = _(
                "Opening and closing times are required for open days."
            )
        elif self.open_time >= self.close_time:
            errors["close_time"] = _("Closing time must be after opening time.")
        elif (self.open_time_2 is None) != (self.close_time_2 is None):
            errors["open_time_2"] = _("Both times of the second range are required.")
        elif self.open_time_2 is not None:
            if self.open_time_2 >= self.close_time_2:
                errors["close_time_2"] = _(
                    "Second range closing time must be after its opening time."
                )
            elif self.open_time_2 < self.close_time:
                errors["open_time_2"] = _(
                    "The second range cannot start before the first one ends."
                )

        if errors:
            raise ValidationError(errors)
