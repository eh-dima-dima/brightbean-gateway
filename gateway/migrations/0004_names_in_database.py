"""Copy a person's name into the empty name of their contact card.

Runs inside the transaction in which Brightbean stores the contact, so the name
is there before an automation answers. Brightbean's code and columns stay as they
are. The trigger names no column, so it blocks no migration of Brightbean, and an
error in it is swallowed: it may cost a name, never a message.
"""

from django.db import migrations

SQL = """
-- rather fail and be tried again (start.sh) than hold up messages
SET LOCAL lock_timeout = '3s';
CREATE OR REPLACE FUNCTION gateway_fill_name(p_contact uuid, p_channel uuid, p_person text, p_extra jsonb)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
  v_first text := btrim(coalesce(p_extra->>'first_name', ''));
  v_last text := btrim(coalesce(p_extra->>'last_name', ''));
  v_full text := btrim(coalesce(p_extra->>'profile_name', ''));
BEGIN
  IF v_first = '' AND v_full <> '' THEN
    v_first := split_part(v_full, ' ', 1);
    v_last := btrim(substr(v_full, length(v_first) + 1));
  END IF;
  IF v_first = '' THEN
    DELETE FROM gateway_profile WHERE channel_id = p_channel AND platform_user_id = p_person AND first_name <> ''
      RETURNING first_name, last_name INTO v_first, v_last;
  END IF;
  IF coalesce(v_first, '') <> '' THEN
    UPDATE contacts_contact
      SET first_name = left(v_first, 150),
          last_name = CASE WHEN last_name = '' THEN left(coalesce(v_last, ''), 150) ELSE last_name END,
          updated_at = now()
      WHERE id = p_contact AND first_name = '';
  END IF;
END $$;

CREATE OR REPLACE FUNCTION gateway_on_identity() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  BEGIN
    IF TG_OP = 'INSERT' OR NEW.extra IS DISTINCT FROM OLD.extra THEN
      PERFORM gateway_fill_name(NEW.contact_id, NEW.channel_connection_id, NEW.platform_user_id, NEW.extra);
    END IF;
  EXCEPTION WHEN OTHERS THEN
    RAISE WARNING 'gateway: no name was copied (%)', SQLSTATE;
  END;
  RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS gateway_name ON messaging_contact_channel_identity;
CREATE TRIGGER gateway_name AFTER INSERT OR UPDATE ON messaging_contact_channel_identity
  FOR EACH ROW EXECUTE FUNCTION gateway_on_identity();
"""

UNDO = """
DROP TRIGGER IF EXISTS gateway_name ON messaging_contact_channel_identity;
DROP FUNCTION IF EXISTS gateway_on_identity();
DROP FUNCTION IF EXISTS gateway_fill_name(uuid, uuid, text, jsonb);
"""


class Migration(migrations.Migration):
    dependencies = [
        ("gateway", "0003_names"),
        ("contacts", "0001_initial"),
        ("messaging", "0001_initial"),
    ]
    operations = [migrations.RunSQL(SQL, UNDO)]
