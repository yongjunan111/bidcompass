from django.db import migrations, models


class Migration(migrations.Migration):
    """계약 차수 컬럼만 먼저 추가한다.

    이 작업은 atomic migration으로 따로 두어, 다음 concurrent index
    작업이 중단되더라도 컬럼 추가를 중복 실행하지 않게 한다.
    """

    dependencies = [
        ("g2b", "0007_fix_status_varchar_and_indexes"),
    ]

    operations = [
        migrations.AddField(
            model_name="bidcontract",
            name="contract_ord",
            field=models.CharField(
                blank=True,
                default="",
                max_length=10,
                verbose_name="계약차수",
            ),
        ),
    ]
