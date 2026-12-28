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

## Conversations

`GET /projects/{p}/conversations?state=open|done&channel=&q=&offset=` lists them, newest
first, with `open`, `done` and `unread` counts. `unread` stops at 99. `q` searches the person, not the texts. The
panel is one reader: `POST …/conversations/{id}/read` marks a conversation read for the
whole project. Asking for a conversation does not.

`GET …/conversations/{id}?limit=50` returns the newest messages, oldest first, and

- `reply`: whether an answer would go out now, the reason as a code, and until when;
- `accepts`, `max_text`: what this channel carries;
- `paused`, `paused_until`, `running`: the state of the automation. `paused` without a time
  means until a person switches it on again;
- `scheduled`: answers that wait, and those that failed when they were due.

A part of a message with `held: true` has no address. Its file is at
`…/messages/{message}/media/{index}`.

| Call | Effect |
| --- | --- |
| `POST …/messages` | `{"token", "text", "files": [{"kind", "url"}], "note"}`. An answer, or a note nobody outside sees. `token` is a UUID the panel makes per message; repeated, nothing is sent twice. |
| `POST …/messages/{id}/retry` | `{"token"}`. Only a person's own failed answer. |
| `POST …/scheduled`, `DELETE …/scheduled/{id}` | An answer for later: `send_at` with a time zone, within a year. |
| `POST …/state` | `{"state": "open"` or `"done"}`. |
| `POST …/automation` | `{"paused": true}` ends the running automation and leaves messages of this conversation to people until `false`. Rules, series and broadcasts still reach the person. |

A refused answer is not an error: it is a message with `status: failed` and a code in
`error`. Every answer and note
also pauses automations for 30 minutes and opens a closed conversation, which is Brightbean's
rule. On a channel that is off or needs a new sign-in, `reply.code` is `channel_off` and
answering is refused with 409.

## Contacts

`GET /projects/{p}/contacts?q=&channel=&tag=&subscription=&segment=&filter=&sort=&offset=`,
50 at a time. `filter` is a condition document as in a condition step.
`GET …/contact-options` has the tags, fields, segments and the words of a filter.

`GET`, `PATCH`, `DELETE …/contacts/{id}`; `POST …/tags` with `name`, `DELETE …/tags/{tag}`;
`PUT …/fields/{field}` with `value`; `POST …/channels/{id}/opt-out`;
`POST …/start` with `automation` and, from a conversation, `conversation`.
`DELETE` erases the person and all messages for good. 202 means it is being
done in the background: a long history, or a first try that stopped halfway. Either way the
person and their conversations are out of every list at once.

`POST`, `PUT`, `DELETE …/segments` with `name` and `filter`.

## Errors

The envelope of the public API: `{"error": {"code", "message", "detail"}}`.
`refused` carries a sentence meant for a person.

`brightbean_changed` (503): Brightbean and the gateway are on different versions. A 404
without the error envelope means the gateway is not running.
