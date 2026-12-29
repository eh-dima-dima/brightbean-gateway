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

## Broadcasts

One message to many people. `draft` → `scheduled` → `sending` → `sent`, or `cancelled`.

| Call | Effect |
| --- | --- |
| `GET /projects/{p}/broadcast-options` | Per channel: blocks, limits, message tags with Meta's rules, approved templates. |
| `POST …/broadcasts/audience` | `{"channel", "filter"` or `"segment", "message_tag", "template"}`: who would get it now. Stores nothing. |
| `GET …/broadcasts?status=&channel=&q=&offset=` | 50 at a time, newest first. |
| `POST …/broadcasts` | A draft. `name` and `channel`, the rest as in `PATCH`. |
| `GET`, `PATCH`, `DELETE …/broadcasts/{id}` | `PATCH` a draft: `name`, `channel`, `filter` or `segment`, `message` or `template`, `message_tag`, `send_at`. All of it is stored or nothing. Another channel drops the tag and the template. `message_tag: ""` removes the tag; `null` changes nothing. |
| `POST …/broadcasts/{id}/send` | `{"send_at": null}` is now, or a time with a time zone within a year. |
| `POST …/cancel`, `POST …/duplicate` | A cancel does not call back what is out. `duplicate` takes `{"name"}` and makes a draft. |

`send` answers 202 when this call started or scheduled it, and 200 with the broadcast as it
is when that had happened before. So a lost answer is repeated as it was; nothing goes out
twice. Everybody is counted again at this moment. A refusal is a 409:

| Code | Meaning |
| --- | --- |
| `no_content`, `no_audience` | The draft is not finished. |
| `audience_empty`, `nobody_reachable` | Nobody matches, or nobody may be written to. |
| `needs_tag`, `needs_template` | `detail.people` are outside the 24 hours. One of them is enough: set a tag or a template, or narrow the audience. |
| `template_not_approved`, `channel_off`, `plan_limit` | |
| `already_scheduled` | It has another time. Cancel and duplicate to move it. |
| `cancelled` | Duplicate it. |

Others: `not_draft`, `not_running` (cancel), `still_running` (delete) are 409. `invalid_message`,
`too_long` (`detail.max` is the limit), `file_not_supported`, `missing_variables`, `invalid_tag`, `in_the_past`, `too_far` are 422.

`message` is `{"blocks", "buttons", "quick_replies"}` of a `send_message` step in `GET /schema`.
Files are `https://` addresses. `template` is `{"id", "variables": {"body.1": "{{first_name}}"}}`
with a value for each of its `slots`. A `filter` of `{"match": "all", "rules": []}` is everybody.

    POST /projects/p1/broadcasts/audience
    {"total": 4, "reachable": 1, "skipped": [
      {"code": "needs_tag", "people": 2, "names": ["Late"]},
      {"code": "opted_out", "people": 1, "names": ["Gone"]}]}

    GET /projects/p1/broadcasts/{id}
    {"id": "…", "name": "News", "status": "sent",
     "channel": {"id": "…", "platform": "messenger", "name": "Page"},
     "send_at": "…", "started_at": "…", "finished_at": "…", "created_at": "…",
     "people": 4,
     "counts": {"waiting": 0, "sent": 3, "delivered": 2, "read": 1, "failed": 0, "skipped": 1, "cancelled": 0},
     "send_time_chosen": true, "filter": {"match": "all", "rules": []}, "segment": null,
     "message": {"blocks": [{"type": "text", "text": "Hello"}], "buttons": [], "quick_replies": []},
     "template": null, "message_tag": "ACCOUNT_UPDATE", "warnings": [], "expanding": false,
     "skipped": [{"code": "opted_out", "people": 1}], "clicks": 0}

The list has the fields up to `counts`. `delivered` and `read` are parts of `sent`, and stay 0
where the platform reports nothing. While `expanding` is true, `people` still grows. A draft has 0 people: ask `audience`.
`no_connection` in a preview are addresses from an import: sending takes them in.

Archiving a project cancels its broadcasts and pauses its series.

## Series

A series writes to a person step by step, each step some time after the one before.
`draft` takes nobody in; `active` does. Going back to `draft` is a pause for new people
only: whoever is inside goes on. To stop them, remove them or delete the series.

| Call | Effect |
| --- | --- |
| `GET …/sequences?q=&offset=`, `POST …/sequences` | `{"name"}`; a name is taken once per project (409 `name_taken`). |
| `GET`, `PATCH`, `DELETE …/sequences/{id}` | `PATCH` takes `name` and `status`: `active` or `draft`. |
| `POST …/sequences/{id}/steps` | `position` (the next free place), `delay`, `window`, and `message`, `template` or `automation`. |
| `PATCH`, `DELETE …/steps/{step}` | Any of them. `position` moves the step. |
| `GET …/people?status=active|completed|unsubscribed&offset=` | |
| `POST …/people` | `{"contact"}`. 201: starts at step 1. 200: is or was in it, nothing happens. |
| `DELETE …/people/{contact}` | No further step. |

Every step call answers the whole series. The panel writes the words of a step in `message`,
the shape of a broadcast; the gateway keeps the automation that Brightbean needs behind it.
`automation` is the key of one of the panel's own, switched on, instead. `template` may
stand beside `message`, which then goes to people on other channels.

A repeated `POST …/steps` finds its place taken (`position_taken`). To start somebody
again, send the `id` of their last run as `after`; a repeat of that starts nothing either.

    GET /projects/p1/sequences/{id}
    {"id": "…", "name": "Welcome", "status": "active", "steps_count": 1, "updated_at": "…",
     "people": {"active": 1, "started": 5, "completed": 3},
     "steps": [{"id": "…", "position": 1, "delay": {"value": 2, "unit": "hours"},
       "window": {"days": ["mon"], "start": "09:00", "end": "17:00", "contact_timezone": true},
       "message": {"blocks": [{"type": "text", "text": "Hi"}], "buttons": [], "quick_replies": []},
       "template": null, "automation": null, "live": true, "waiting": 1}]}

    GET /projects/p1/sequences/{id}/people
    {"data": [{"id": "…", "contact": {"id": "…", "name": "Olena"}, "status": "active",
       "next_step": 1, "next_at": "…", "last_at": null, "added_at": "…"}], "total": 1, "next_offset": null}

409: `no_steps`, `step_not_live`, `last_step`, `position_taken`, `not_active`, `not_live`,
`no_channel`, `plan_limit`, `template_not_approved`. 422: `invalid_window`, `invalid_position` and
those of a message.

New words count from the next message on. A new delay does not move people who already wait.
The channel is the one the person wrote on last.

## WhatsApp templates

`GET …/whatsapp-templates?channel=&status=&offset=`, `POST …/whatsapp-templates`,
`GET`, `PUT`, `DELETE …/whatsapp-templates/{id}`, `POST …/{id}/submit`, `POST …/{id}/refresh`.

`{"channel", "name", "language", "category", "header", "body", "footer", "quick_replies",
"url_button": {"text", "url"}}` makes a draft. `submit` hands it to Meta; repeated, it changes
nothing. `status` is `draft`, `pending`, `approved` or `rejected`, which also covers a template Meta
paused or disabled; `rejected_reason` is Meta's word. Pending ones are asked about every
hour, approved ones only by `refresh`.

    {"id": "…", "channel": {"id": "…", "platform": "whatsapp", "name": "+49 …"}, "name": "order_shipped",
     "language": "de", "category": "utility", "status": "rejected", "rejected_reason": "PAUSED",
     "header": "", "body": "Hallo {{1}}", "footer": "", "quick_replies": ["Danke"],
     "url_button": null, "slots": ["body.1"], "updated_at": "…"}

`not_editable` (409): only a draft or a rejected one can be changed. `in_use` (409): a broadcast on
its way, a live automation or a step still sends it. `name_taken`, `not_submitted` (409),
`invalid_template` (422) with `detail.fields`, `meta_refused` (502).
Deleting removes it here even when Meta refuses.

Paths from here to "Errors" follow `/projects/{p}`.

## People of the panel

| Call | Effect |
| --- | --- |
| `PUT /people` | `{"people": [{"key", "name"}]}`, at most 200. The whole list of people who may be given a conversation. `key` is the panel's own id (1–64 of `[A-Za-z0-9_-]`, not `none`), never an address. Repeatable. Somebody missing from the list loses their conversations (nobody has them), their reminders go, the due ones too, and rules naming them lose that action; a rule left without actions is switched off. Answer `{"data": [{"key", "name"}]}`. |

An unknown `key` in any call below, `""` included: 422 `unknown_person`. Only `null` means nobody.

## Conversations: additions

- Every conversation (list and one) also has `"assignee": {"key", "name"} | null` and `"labels": [{"id", "name", "color"}]`.
- `GET /conversations` also takes `assignee=<key>` or `assignee=none`, and `label=<id>` (repeated: any of them).
- One conversation also has `"reminders": [{"id", "person": {"key", "name"}, "note", "at", "status": "waiting"|"due"}]`.

| Call | Effect |
| --- | --- |
| `PUT /conversations/{id}/assignee` | `{"person": "<key>" \| null}` → `{"assignee"}` |
| `PUT /conversations/{id}/labels/{label}` | → `{"labels"}`; twice changes nothing. 409 `too_many_labels` above 20. |
| `DELETE /conversations/{id}/labels/{label}` | → `{"labels"}`; twice changes nothing. |
| `POST /conversations/{id}/reminders` | `{"token": uuid, "person", "at", "note"}` (`note` ≤ 500) → 201, the reminder. 422 `in_the_past`, `too_far` (a year). Same `token`: the same reminder; 409 `cancelled` when it was put away. |
| `GET /reminders?person=<key>&offset=` | Waiting and due, due first, then by time; 50 at a time. Each also has `"conversation": {"id", "contact": {"id", "name"}, "channel"}`. → `{"data", "due": <number>, "next_offset"}`. Without `person`: of everybody. |
| `DELETE /reminders/{id}` | Cancels a waiting one or puts away a due one. 204; again 404. |

## Labels of conversations

| Call | Effect |
| --- | --- |
| `GET /labels` | `{"data": [{"id", "name", "color", "conversations": <number>}]}` by name |
| `POST /labels` | `{"name" ≤ 60, "color": "#rrggbb"}` → 201. 409 `name_taken`. |
| `PATCH /labels/{id}` | `name`, `color` → 200. 409 `name_taken`. |
| `DELETE /labels/{id}` | 204. Off every conversation; rules lose that action, a rule left without actions is switched off. |

## Rules for incoming messages

Every enabled rule that fits acts, in order. An assignment never takes a conversation from somebody.

    {"id", "name", "enabled", "conditions": {"channels": [<channel id>], "words": [{"text", "mode": "contains"|"exact"|"any_word"}], "contact": <filter>|null},
     "actions": {"labels": [<label id>], "person": "<key>"|null, "done": false}, "warnings": []}

| Call | Effect |
| --- | --- |
| `GET /rules` | `{"data": [rule]}` in their order |
| `POST /rules` | A rule at the end. `enabled` defaults to true → 201 |
| `PUT /rules/{id}` | The whole rule (without `id`, `warnings`) → 200 |
| `DELETE /rules/{id}` | 204 |
| `POST /rules/order` | `{"ids": [...]}` → `{"data"}` in the new order |
| `POST /rules/test` | `{"conditions"}` → `{"checked": 50, "matched": 3, "examples": [{"contact": {"id", "name"}, "text", "at"}]}` (≤ 5), over the last incoming messages. Changes nothing. |

422: `no_conditions`, `blank_word`, `no_actions`, `invalid_filter`, `unknown_channel`, `unknown_label`, `unknown_person`. 409 `plan_limit`. A `contact` filter without lines is no condition.
`contact` is the filter document of segments. `warnings`: `unreadable_filter`, `unknown_channel` when something the rule names is gone.

## Contacts: additions

| Call | Effect |
| --- | --- |
| `POST /contacts/bulk` | `{"contacts": [ids ≤ 200], "action": "add_tag"\|"remove_tag"\|"subscribe_series"\|"erase", "tag": "<name>", "series": "<id>"}` → `{"changed", "unchanged", "failed"}`; `failed` are ids that are gone or refused. `erase` cannot be undone: the people are gone from every list at once, the rest is erased in the background. 409 `not_active` when the series is off. `add_tag` can start live automations that listen for "tag added", for every person who did not have the tag. |
| `POST /contacts/import` | One part of a file: `{"rows": [[...]] ≤ 200, "columns": {"0": "first_name", "2": "tags", "3": "field:<id>"}, "existing": "update"\|"skip", "write": false, "token": uuid}` → `{"created", "updated", "skipped", "errors": [{"row": 0, "column", "code", "message"}]}`. `write: false` stores nothing and says exactly what this part would do; it does not know the other parts of the file. `write: true` needs a `token`, one per part (422 without): the same token again answers the stored result and writes nothing, for 7 days. `row` counts from 0 within this part. Columns: `first_name`, `last_name`, `email`, `phone`, `tags` (split by `;` or `,`), `field:<id>`. Somebody is recognised by email, in a row without one by phone; a row with neither always makes a new person. Repeated spaces in the four system columns become one. An empty cell clears nothing. A boolean takes true/false, yes/no, ja/nein, так/ні, 1/0; a date takes 2026-08-21 or 21.08.2026. Error codes: `bad_email`, `bad_value`, `too_long` (names 150, email 254, phone 32, a tag 100 characters, or the whole row), `bad_character`, `refused` (the row could not be stored; the others are); `column` is the target (`email`, `field:<id>`) or empty. Writing can start live automations that listen for "contact created" or "tag added", for every row. 422 `no_columns`, `column_twice`, `unknown_field`. |
| `GET /contacts/export` | Same filters as `GET /contacts`. `text/csv; charset=utf-8` with a BOM, streamed; formulas neutralised. |
| `POST /fields` | `{"name" ≤ 100, "type": "text"\|"number"\|"boolean"\|"date"\|"datetime"}` → 201 `{"id", "name", "type"}`. 409 `name_taken`. |
| `PATCH /fields/{id}` | `{"name"}`; the type never changes |
| `DELETE /fields/{id}` | → `{"people": <number who had a value>}` |
| `PATCH /tags/{id}` | `{"name"}` → `{"id", "name"}`; 409 `name_taken` |
| `DELETE /tags/{id}` | → `{"people": <number>}` |

`GET /contact-options` also has `"people"` in every tag and every field: how many people carry it or have a value.

## Posts of a comment automation

| Call | Effect |
| --- | --- |
| `PUT /automations/{key}/posts` | `{"post_ids": [strings of 1–200, at most 50, each once]}`: from now on every comment trigger of this automation listens to these posts only, draft or live. Nothing else changes and a draft graph is not published. → `{"post_ids", "live": bool}`. An empty list is no post at all, never all of them. 409 `no_comment_trigger`, 404 for an unknown key. |

## Errors

The envelope of the public API: `{"error": {"code", "message", "detail"}}`.
`refused` carries a sentence meant for a person.

`brightbean_changed` (503): Brightbean and the gateway are on different versions. A 404
without the error envelope means the gateway is not running.
