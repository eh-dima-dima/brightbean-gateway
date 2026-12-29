from django.db import migrations

# As in 0002: Brightbean does not know these tables, so the database removes the rows itself.
CASCADE = """
DO $$
DECLARE row record;
BEGIN
  FOR row IN
    SELECT conname, conrelid::regclass AS tbl, pg_get_constraintdef(oid) AS def FROM pg_constraint
    WHERE contype = 'f' AND confdeltype = 'a' AND conrelid IN ('gateway_person'::regclass, 'gateway_import_part'::regclass)
  LOOP
    EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', row.tbl, row.conname);
    EXECUTE format('ALTER TABLE %s ADD CONSTRAINT %I %s', row.tbl, row.conname,
      replace(row.def, ' DEFERRABLE', ' ON DELETE CASCADE DEFERRABLE'));
  END LOOP;
END $$;
"""


class Migration(migrations.Migration):
    dependencies = [("gateway", "0007_person")]
    operations = [migrations.RunSQL(CASCADE, migrations.RunSQL.noop)]
