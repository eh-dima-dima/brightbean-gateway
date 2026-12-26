"""The people who wrote before the gateway did."""

from django.db import migrations

SQL = """
SET LOCAL lock_timeout = '3s';
SELECT gateway_fill_name(contact_id, channel_connection_id, platform_user_id, extra)
  FROM messaging_contact_channel_identity WHERE extra ?| array['first_name', 'profile_name'];
"""


class Migration(migrations.Migration):
    dependencies = [("gateway", "0004_names_in_database")]
    operations = [migrations.RunSQL(SQL, migrations.RunSQL.noop)]
