from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower, Trim

from care.utils.models.base import BaseModel


class Specialty(BaseModel):
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    is_active = models.BooleanField(default=True)
    sort_order = models.IntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "name"]
        verbose_name_plural = "Specialties"
        constraints = [
            # Partial so a soft-deleted row never reserves its name: without the
            # condition, re-creating a retired specialty would fail at the DB.
            models.UniqueConstraint(
                Lower(Trim("name")),
                condition=Q(deleted=False),
                name="unique_specialty_name_ci",
            )
        ]

    def __str__(self):
        return self.name
