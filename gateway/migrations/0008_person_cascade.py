from django.db import migrations

# As in 0002: Brightbean does not know this table, so the database removes the rows itself.
CASCADE = """
DO $$
DECLARE row record;
BEGIN
  FOR row IN
    SELECT conname, pg_get_constraintdef(oid) AS def FROM pg_constraint
    WHERE contype = 'f' AND confdeltype = 'a' AND conrelid = 'gateway_person'::regclass
  LOOP
    EXECUTE format('ALTER TABLE gateway_person DROP CONSTRAINT %I', row.conname);
    EXECUTE format('ALTER TABLE gateway_person ADD CONSTRAINT %I %s', row.conname,
      replace(row.def, ' DEFERRABLE', ' ON DELETE CASCADE DEFERRABLE'));
  END LOOP;
END $$;
"""


class Migration(migrations.Migration):
    dependencies = [("gateway", "0007_person")]
    operations = [migrations.RunSQL(CASCADE, migrations.RunSQL.noop)]
