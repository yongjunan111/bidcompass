from django.db import migrations


INDEX_NAME = "g2b_bidcontract_history_uniq"


class Migration(migrations.Migration):
    """쓰기를 막지 않고 4열 unique index를 만든다.

    이전 실행이 중단되면 invalid 또는 완성된 동명 index가 남을 수
    있으므로, 재실행 때 먼저 지우고 다시 만든다.
    """

    atomic = False

    dependencies = [
        ("g2b", "0008_bidcontract_contract_ord_history"),
    ]

    operations = [
        migrations.RunSQL(
            sql=f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX_NAME};",
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.RunSQL(
            sql=f"""
                CREATE UNIQUE INDEX CONCURRENTLY {INDEX_NAME}
                ON g2b_bidcontract
                (bid_ntce_no, bid_ntce_ord, contract_no, contract_ord);
            """,
            reverse_sql=f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX_NAME};",
        ),
    ]
