from django.db import migrations


NEW_UNIQUE_NAME = "g2b_bidcontract_history_uniq"
ROLLBACK_UNIQUE_NAME = "g2b_bidcontract_legacy_uniq"


ATTACH_NEW_UNIQUE = f"""
ALTER TABLE g2b_bidcontract
ADD CONSTRAINT {NEW_UNIQUE_NAME}
UNIQUE USING INDEX {NEW_UNIQUE_NAME};
"""

DROP_NEW_UNIQUE = f"""
ALTER TABLE g2b_bidcontract
DROP CONSTRAINT IF EXISTS {NEW_UNIQUE_NAME};
"""

DROP_LEGACY_UNIQUE = """
DO $$
DECLARE
    legacy_constraint_name text;
BEGIN
    SELECT constraint_row.conname
      INTO legacy_constraint_name
      FROM pg_constraint AS constraint_row
     WHERE constraint_row.conrelid = 'g2b_bidcontract'::regclass
       AND constraint_row.contype = 'u'
       AND (
            SELECT array_agg(attribute_row.attname::text ORDER BY key_column.ordinality)
              FROM unnest(constraint_row.conkey) WITH ORDINALITY
                   AS key_column(attnum, ordinality)
              JOIN pg_attribute AS attribute_row
                ON attribute_row.attrelid = constraint_row.conrelid
               AND attribute_row.attnum = key_column.attnum
       ) = ARRAY['bid_ntce_no', 'bid_ntce_ord', 'contract_no']::text[]
     LIMIT 1;

    IF legacy_constraint_name IS NOT NULL THEN
        EXECUTE format(
            'ALTER TABLE g2b_bidcontract DROP CONSTRAINT %I',
            legacy_constraint_name
        );
    END IF;
END
$$;
"""

RESTORE_LEGACY_UNIQUE = f"""
ALTER TABLE g2b_bidcontract
ADD CONSTRAINT {ROLLBACK_UNIQUE_NAME}
UNIQUE (bid_ntce_no, bid_ntce_ord, contract_no);
"""


class Migration(migrations.Migration):
    """이미 검증된 index를 constraint로 붙이고 예전 3열 제약을 제거한다.

    두 DB 작업은 한 transaction에 묶여 있어 중간 실패 시 둘 다
    되돌아간다. concurrent index 작업과 분리했기 때문에 재실행도 안전하다.
    """

    dependencies = [
        ("g2b", "0009_bidcontract_history_index"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=ATTACH_NEW_UNIQUE,
                    reverse_sql=DROP_NEW_UNIQUE,
                ),
                migrations.RunSQL(
                    sql=DROP_LEGACY_UNIQUE,
                    reverse_sql=RESTORE_LEGACY_UNIQUE,
                ),
            ],
            state_operations=[
                migrations.AlterUniqueTogether(
                    name="bidcontract",
                    unique_together={
                        (
                            "bid_ntce_no",
                            "bid_ntce_ord",
                            "contract_no",
                            "contract_ord",
                        )
                    },
                ),
            ],
        ),
    ]
