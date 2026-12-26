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
the gateway. When it is stopped, Brightbean answers these paths itself: a 404 without
the JSON error envelope means "gateway unavailable", never "no such project".

## Development

    python scripts/get_brightbean.py "$(cat BRIGHTBEAN_VERSION)" .brightbean
    PYTHONPATH=.:.brightbean DATABASE_URL=postgres://… python -m pytest

License: AGPL-3.0, like Brightbean.
