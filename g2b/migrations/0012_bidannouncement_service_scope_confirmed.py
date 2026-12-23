from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("g2b", "0011_bidannouncement_winning_enrichment_checked_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="bidannouncement",
            name="service_scope_confirmed",
            field=models.BooleanField(
                default=False,
                verbose_name="서비스 업종·가격·낙찰방법 범위 확인",
            ),
        ),
    ]
