"""Let the database itself remove the gateway's rows.

Brightbean does not know these tables. Without this, deleting a workspace, a
channel or a flow there would fail on a row of ours.
"""

from django.db import migrations

SQL = """
DO $$
DECLARE row record;
BEGIN
  FOR row IN
    SELECT conname, conrelid::regclass AS tbl, pg_get_constraintdef(oid) AS def
    FROM pg_constraint
    WHERE contype = 'f' AND confdeltype = 'a' AND conrelid IN (
      'gateway_workspace'::regclass, 'gateway_automation'::regclass,
      'gateway_connect_attempt'::regclass, 'gateway_dead_channel'::regclass)
  LOOP
    EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', row.tbl, row.conname);
    EXECUTE format('ALTER TABLE %s ADD CONSTRAINT %I %s', row.tbl, row.conname,
      replace(row.def, ' DEFERRABLE', ' ON DELETE CASCADE DEFERRABLE'));
  END LOOP;
END $$;
"""


class Migration(migrations.Migration):
    dependencies = [("gateway", "0001_initial")]
    operations = [migrations.RunSQL(SQL, migrations.RunSQL.noop)]
