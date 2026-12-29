"""The panel's projects count hours in the panel's time zone, not in UTC."""

from django.db import migrations

SQL = """
SET LOCAL lock_timeout = '3s';
UPDATE organizations_organization SET default_timezone = 'Europe/Berlin'
 WHERE default_timezone = 'UTC' AND id IN (
   SELECT w.organization_id FROM workspaces_workspace w JOIN gateway_workspace m ON m.workspace_id = w.id);
"""


class Migration(migrations.Migration):
    dependencies = [
        ("gateway", "0005_names_of_earlier_contacts"),
        ("organizations", "0001_initial"),
        ("workspaces", "0001_initial"),
    ]
    operations = [migrations.RunSQL(SQL, migrations.RunSQL.noop)]
