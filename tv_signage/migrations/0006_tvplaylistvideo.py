import uuid
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("facility", "0001_initial"),
        ("tv_signage", "0005_tvpairingsession"),
    ]

    operations = [
        migrations.CreateModel(
            name="TvPlaylistVideo",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("title", models.CharField(max_length=160)),
                ("video_file", models.FileField(upload_to="tv_videos/")),
                ("original_filename", models.CharField(blank=True, default="", max_length=255)),
                ("duration_seconds", models.PositiveIntegerField(default=0)),
                ("display_order", models.PositiveSmallIntegerField(default=0)),
                ("is_active", models.BooleanField(default=True)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("converting", "Convirtiendo a WebM"),
                            ("ready", "Listo"),
                            ("failed", "Error"),
                        ],
                        default="converting",
                        max_length=20,
                    ),
                ),
                ("error_message", models.CharField(blank=True, default="", max_length=255)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "facility",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="tv_playlist_videos",
                        to="facility.facility",
                    ),
                ),
            ],
            options={
                "verbose_name": "Video de programación TV",
                "verbose_name_plural": "Videos de programación TV",
                "ordering": ["display_order", "created_at"],
            },
        ),
    ]
