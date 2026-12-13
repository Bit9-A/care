import uuid
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("facility", "0001_initial"),
        ("tv_signage", "0006_tvplaylistvideo"),
    ]

    operations = [
        migrations.CreateModel(
            name="TvVideoPlaylist",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("name", models.CharField(max_length=120)),
                ("description", models.CharField(blank=True, default="", max_length=255)),
                ("is_default", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "facility",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="tv_video_playlists",
                        to="facility.facility",
                    ),
                ),
            ],
            options={
                "verbose_name": "Lista de programación TV",
                "verbose_name_plural": "Listas de programación TV",
                "ordering": ["-is_default", "name", "created_at"],
            },
        ),
        migrations.CreateModel(
            name="TvVideoPlaylistItem",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("display_order", models.PositiveSmallIntegerField(default=0)),
                (
                    "playlist",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="items",
                        to="tv_signage.tvvideoplaylist",
                    ),
                ),
                (
                    "video",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="playlist_items",
                        to="tv_signage.tvplaylistvideo",
                    ),
                ),
            ],
            options={
                "verbose_name": "Item de lista TV",
                "verbose_name_plural": "Items de lista TV",
                "ordering": ["display_order", "id"],
                "unique_together": {("playlist", "video")},
            },
        ),
        migrations.AddField(
            model_name="tvscreen",
            name="assigned_playlist",
            field=models.ForeignKey(
                blank=True,
                help_text="Plantilla/lista de videos asignada a esta pantalla.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="screens",
                to="tv_signage.tvvideoplaylist",
            ),
        ),
    ]
