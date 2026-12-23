from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("g2b", "0010_bidcontract_history_constraint"),
    ]

    operations = [
        migrations.AddField(
            model_name="bidannouncement",
            name="winning_enrichment_checked_at",
            field=models.DateTimeField(
                blank=True,
                null=True,
                verbose_name="낙찰결과 공고보충 최종조회일시",
            ),
        ),
    ]
