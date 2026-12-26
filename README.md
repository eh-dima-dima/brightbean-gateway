# Brightbean gateway

A small service beside [BrightBean Chat](https://github.com/brightbeanxyz/brightbean-chat).
It lets a panel's server manage projects, channels and automations with one token.
Brightbean itself is not changed.

    panel's server --token--> gateway --> Brightbean's database <-- Brightbean

The gateway loads Brightbean's code at the commit in `BRIGHTBEAN_VERSION` and uses
its functions and checks. Its own data is in the `gateway_*` tables.
The calls are described in [docs/api.md](docs/api.md).

## Updating Brightbean

Both must run the same version. When only Brightbean was updated and its database
changed, the gateway answers `503 brightbean_changed` within 30 seconds and writes nothing
more. This also stops Meta sign-ins made on Brightbean's own pages. A change that leaves the database alone is only found by the tests, so run
them before every update:

    python scripts/get_brightbean.py <new commit> .brightbean-new
    pip install -r .brightbean-new/requirements/dev.txt
    PYTHONPATH=.:.brightbean-new python -m pytest

Green: put the commit into `BRIGHTBEAN_VERSION`, update Brightbean, then the gateway.
Red: the failing test names what to adapt.

## Deployment

`docker-compose.yml` lists the settings. The proxy sends three paths of
Brightbean's domain here: `/api/manage/v1/` and the two Meta return addresses.
The addresses registered at Meta stay the same. Running automations do not depend on
the gateway: when it is stopped or unhealthy, Brightbean answers these paths itself. A 404
without the JSON error envelope means "gateway unavailable", never "no such project".

## The name of a person

`{{first_name}}` comes from the contact card, and Brightbean leaves that field empty for
somebody who writes in. The gateway fills it, for automations made in Brightbean too:

- Telegram, WhatsApp: the name comes with the message. A trigger in the database copies it.
- Instagram, Messenger: off by default, because Meta sends no name and does not always
  tell it. To try it, set `ASK_META_FOR_NAMES=true` and add
  ``|| Path(`/webhooks/instagram/`) || Path(`/webhooks/messenger/`)`` to the proxy's rule.
  The gateway then asks when a delivery passes through, and hands the delivery on
  unchanged. `BRIGHTBEAN_URL` is Brightbean's app
  inside the docker network. Meta has to allow it: *Business Asset User Profile Access*
  for Messenger, the message permission for Instagram.

Switched on, `TRUSTED_PROXIES` of **Brightbean** must cover the gateway's docker network, because
these deliveries now reach it from there. Otherwise it takes all of them for one sender,
and a few forged ones lock out Meta for minutes. Check the subnet with `docker network inspect`.

Only an empty name is filled. Without a name the message arrives all the same, so the
templates are handed out without `{{first_name}}`: "Hi , thanks" looks like a mistake.
To remove it: `python manage.py migrate gateway 0002`, before the gateway is deleted.
The trigger lives in Brightbean's database.

## Templates

Brightbean's templates are handed out in German. The texts are in `gateway/templates_de.py`,
by Brightbean's English text. After an update a test names the ones still missing.

## Development

    python scripts/get_brightbean.py "$(cat BRIGHTBEAN_VERSION)" .brightbean
    PYTHONPATH=.:.brightbean DATABASE_URL=postgres://… python -m pytest

License: AGPL-3.0, like Brightbean.
