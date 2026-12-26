# Management API

`/api/manage/v1/` lets the server of a panel run this deployment, so its users
never open BrightBean Chat. It is separate from the public API of Brightbean: a public
key acts inside one workspace and cannot touch channels or automations.

## Switching it on

| Variable | Meaning |
| --- | --- |
| `MANAGEMENT_API_TOKEN` | At least 32 characters. Empty or shorter: every call answers 401. |
| `MANAGEMENT_API_RETURN_ORIGINS` | Comma-separated origins a Meta sign-in may return to. |

Send `Authorization: Bearer <token>` over HTTPS, from a server only.

## Limits of the token

The token reaches only projects it created with `PUT /projects/{project}`. A
workspace made by hand answers 404. Archiving a project keeps its data, takes its
automations offline and disables its channels. A later `PUT` brings the project
back; channels and automations are switched on again one by one.

## Channels

Telegram, WhatsApp, SMS and email take
`POST /projects/{p}/channels/{platform}/credentials` with `{"fields": {…}}`:

| Platform | Fields |
| --- | --- |
| `telegram` | `token` |
| `whatsapp` | `waba_id`, `phone_number_id`, `access_token` |
| `sms` | `account_sid`, `auth_token`, `from_number` or `messaging_service_sid` |
| `email` | `provider` (`smtp`, `resend`, `ses`) and the fields of that provider's page |

Instagram and Messenger use a browser:

1. `POST /projects/{p}/channels/{platform}/sign-in` with `return_url` answers `url` and `attempt_id`.
2. The person signs in at Meta and comes back to `return_url` with `connect`, `platform`,
   `status` (`ready`, `cancelled`, `failed`) and, when ready, a one-time `ticket`.
   The panel must check that this is the person who started `attempt_id`.
3. `POST /projects/{p}/sign-ins/{attempt}/accounts` with the ticket lists the accounts.
4. `POST /projects/{p}/sign-ins/{attempt}/finish` with the ticket and `account_id` connects that one.

Instagram also needs `PLATFORM_INSTAGRAM_CONFIG_ID` (Facebook Login for Business);
without it the sign-in answers `not_configured`.

Resend: the webhook's signing secret can only be given while connecting. Without it
bounce and complaint notices are rejected; sending works.

An attempt lives 15 minutes. The Meta app keeps its redirect addresses.

## Automations

`PUT /projects/{p}/automations/{key}` stores the whole automation. `key` is the
panel's own id, so a retry updates the same automation. Everything is stored or
nothing is.

- `activate: true` also switches it on.
- A live automation saved with `activate: false` gets a draft graph. Its triggers
  stay as they are (`triggers_applied: false`), because a trigger has no draft.

The list carries `runs` and `completed` of each automation, all time, tests excluded.
`POST …/test-link?platform=telegram` picks the channel of the test; without it the
first channel that can run one is taken.

`GET /schema` describes graphs and triggers. `POST …/automations/import` without
`mapping` returns the questions a file raises, and with it imports the file.

## Errors

The envelope of the public API: `{"error": {"code", "message", "detail"}}`.
`refused` carries a sentence meant for a person.

`brightbean_changed` (503): Brightbean and the gateway are on different versions. A 404
without the error envelope means the gateway is not running.
