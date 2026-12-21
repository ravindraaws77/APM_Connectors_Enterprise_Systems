# Connector API contract — `/tools/*`

This is the stable contract this package exposes over HTTP
(`src/apm_connectors/api/tools_routes.py`, mounted by
`src/apm_connectors/api/app.py`). It's written for whatever consumes
it — a reasoning/orchestration layer, a script, an agent framework —
deployed separately from this package. This package has **no reasoning
of its own**: no free-text entry point, no LLM call anywhere in this
process. A caller decides exactly what to read and what write to
propose; this package only executes reads, gates writes behind human
approval, and keeps the audit trail.

For the Python-level connector contract (how to add or change a
connector, `dry_run`, capability flags) see
`.claude/skills/tool-integration/SKILL.md` and
`src/apm_connectors/tools/base.py`. For per-tool auth/setup/known gaps,
see `docs/capability-map.md`. This doc is the HTTP surface only.

## Base URL

Wherever `uvicorn apm_connectors.api.app:app` is running, e.g.
`http://127.0.0.1:8000` locally. See `docs/running-locally.md`.

## Conventions that hold for every route below

- **`process_id` is optional on every call** (read or write). It's only
  an audit-trail grouping label (`StateStore.log_event`), not something
  a caller has to look up or invent first — a calling agent generally
  won't have an internal APM process/case id to hand, and doesn't need
  one just to call a connector. Pass one if you *do* want related calls
  to show up together under `GET /processes/{id}/history` (e.g. reusing
  `"order-4521"` across a whole business case); omit it and the server
  generates one internally per call so it's still logged, just not
  grouped with anything else. **For a write**, don't confuse this with
  the id you need for the decision call below — that one always comes
  back from the server as `action_id`, whether you passed a
  `process_id` or not.
- **Reads execute immediately** and return the tool's data directly, no
  approval step — read is always allowed.
- **Writes never execute immediately.** Every write route returns a
  `RunOutcomeResponse` with `pending_action` set and `final_result:
  null` — the action is recorded but not run. Nothing happens in the
  real system until a human decision arrives via the matching decision
  route. This is the one non-negotiable rule of this package, enforced
  at the connector layer (`BaseTool.require_dry_run_guard`) as well as
  here — there is no flag or parameter anywhere in this API that skips
  it.
- **Errors:**
  - `503` — the tool isn't configured on this server (e.g. no
    `APM_EXCEL_WORKBOOK_PATH` set). Returned before anything is
    recorded — a write call that 503s creates no pending action.
  - `502` — the tool call itself failed (a network error, an exhausted
    retry, an upstream API error). `detail` carries a readable message;
    the server logs the full traceback. On the decision route this means
    the write was approved but failed when run; the action is then
    finished (see "Outcome status" below), and deciding it again never
    retries it.
  - `409` — a write route was called with a `process_id` whose previous
    write is still waiting for a decision. Decide that one first, or
    use another `process_id`. Nothing new is recorded.
  - `422` — the request body didn't match the schema (standard FastAPI
    validation).
  - `401` — only once auth is enabled (see below): a missing or invalid
    `Authorization` header.
- **Auth is opt-in, off by default.** With no `APM_API_KEYS` set, every
  route below (and `/processes/*`) behaves exactly as before — this API
  assumes a trusted internal caller, no credentials needed. Set
  `APM_API_KEYS` (see `.env.example`) before exposing a deployment
  beyond a network boundary it doesn't already trust, and every request
  then needs `Authorization: Bearer <key>` matching one of the
  configured keys, or gets a 401 — `/health` is the one exception,
  always reachable with no credentials (a load balancer's health check
  carries none). Each key is tied to a caller name, which flows into
  the audit trail: a write route records it as `proposed_by`, and
  `POST /tools/actions/{action_id}/decision` records it as
  `decided_by` — two independent identities, since the human deciding
  a write is often not whatever proposed it. A read route (`gmail_search`,
  `salesforce_query`, etc.) records it too, as the audit event's
  `caller` field. All of these are `null` with auth off. See
  `docs/security-guardrails.md`.

## Gmail

| Route | Kind | Request body | Returns |
|---|---|---|---|
| `POST /tools/gmail/search` | read | `{process_id?, query, max_results?: 10}` | `[{message_id, thread_id, sender, subject, snippet, received_at}, ...]` |
| `POST /tools/gmail/read` | read | `{process_id?, message_id}` | `{message_id, thread_id, sender, subject, snippet, received_at}` |
| `POST /tools/gmail/send` | **write** | `{process_id?, to, subject, body}` | `RunOutcomeResponse` (see below) |

`query` uses Gmail's search syntax (e.g. `"from:customer@example.com
newer_than:14d"`). `send` refuses outright — even after approval — if
`to` is an RFC 2606 reserved/placeholder domain (`example.com` and
similar); see `gmail_tool.py`'s `RESERVED_PLACEHOLDER_DOMAINS`.

## Google Calendar

| Route | Kind | Request body | Returns |
|---|---|---|---|
| `POST /tools/calendar/search` | read | `{process_id?, query?, time_min?, time_max?, max_results?: 10}` | `[{event_id, title, start, end, attendees, location}, ...]` |
| `POST /tools/calendar/read` | read | `{process_id?, event_id}` | `{event_id, title, start, end, attendees, location}` |
| `POST /tools/calendar/create-event` | **write** | `{process_id?, title, start, end, attendees?, location?}` | `RunOutcomeResponse` |

`start`/`end` are RFC3339 datetimes (e.g. `"2026-09-10T15:00:00Z"`).
Only single, non-recurring events — no recurrence support.

## Excel (local file or Google Drive `.xlsx`)

| Route | Kind | Request body | Returns |
|---|---|---|---|
| `POST /tools/excel/worksheets` | read | `{process_id?}` | `["Sheet1", "Renewals", ...]` |
| `POST /tools/excel/read` | read | `{process_id?, sheet_name?, address?}` | `{sheet_name, address, values: [[...], ...]}` |
| `POST /tools/excel/write` | **write** | `{process_id?, sheet_name, address, values: [[...], ...]}` | `RunOutcomeResponse` |

One workbook per running server (`APM_EXCEL_WORKBOOK_PATH` or
`APM_EXCEL_DRIVE_FILE_ID` — see `docs/capability-map.md`); if neither
is set, every Excel route 503s. `read`'s `sheet_name`/`address` default
to the workbook's first worksheet and its whole used range when
omitted — pass them explicitly for anything more specific.

## Drive documents

| Route | Kind | Request body | Returns |
|---|---|---|---|
| `POST /tools/drive/list` | read | `{process_id?, name_contains?, max_results?: 20}` | `[{file_id, name, mime_type, modified_time, web_view_link}, ...]` |
| `POST /tools/drive/read` | read | `{process_id?, file_id}` | `{file_id, name, mime_type, size, content_base64}` |
| `POST /tools/drive/upload` | **write** | `{process_id?, name, content_base64, mime_type}` | `RunOutcomeResponse` |
| `POST /tools/drive/update` | **write** | `{process_id?, file_id, content_base64}` | `RunOutcomeResponse` |

Distinct from Excel above: this is for arbitrary documents (contracts,
POs, signed agreements), not `.xlsx` cell ranges. Every operation is
scoped to one Drive folder (`APM_DRIVE_FOLDER_ID` — see
`docs/capability-map.md`); if unset, every Drive route 503s. `read`
502s immediately (naming the file) if `file_id` isn't actually inside
that folder — this connector refuses to touch anything outside it,
regardless of what the broader OAuth scope could otherwise reach. For
`update`, the same check runs against the real file only once a human
approves the write, not on the initial propose call — the dry-run
proposal always succeeds (it just echoes `file_id` back); an
out-of-folder `file_id` surfaces as a 502 on the
`POST /tools/actions/{action_id}/decision` call instead.

## Salesforce

| Route | Kind | Request body | Returns |
|---|---|---|---|
| `POST /tools/salesforce/query` | read | `{process_id?, soql}` | `[{record_id, object_type, fields: {...}}, ...]` |
| `POST /tools/salesforce/read` | read | `{process_id?, object_name, record_id}` | `{record_id, object_type, fields: {...}}` |
| `POST /tools/salesforce/create` | **write** | `{process_id?, object_name, fields: {...}}` | `RunOutcomeResponse` |
| `POST /tools/salesforce/update` | **write** | `{process_id?, object_name, record_id, fields: {...}}` | `RunOutcomeResponse` |

`soql` is a full SOQL query string (e.g. `"SELECT Id, Name, StageName
FROM Opportunity WHERE StageName = 'Negotiation' LIMIT 20"`) — cap result
size with SOQL's own `LIMIT` clause; this connector doesn't follow
Salesforce's `nextRecordsUrl` pagination beyond the first page.
`object_name` is a Salesforce object API name (e.g. `"Lead"`,
`"Opportunity"`, `"Contact"`). Requires `SALESFORCE_CLIENT_ID`/
`SALESFORCE_CLIENT_SECRET`/`SALESFORCE_DOMAIN` — see
`docs/capability-map.md`; if unset, every Salesforce route 503s.

## Jira

| Route | Kind | Request body | Returns |
|---|---|---|---|
| `POST /tools/jira/search` | read | `{process_id?, jql, max_results?}` | `[{issue_key, issue_type, fields: {...}}, ...]` |
| `POST /tools/jira/read` | read | `{process_id?, issue_key}` | `{issue_key, issue_type, fields: {...}}` |
| `POST /tools/jira/create` | **write** | `{process_id?, fields: {...}}` | `RunOutcomeResponse` |
| `POST /tools/jira/update` | **write** | `{process_id?, issue_key, fields: {...}}` | `RunOutcomeResponse` |

`jql` is a full JQL query string (e.g. `"project = OPS AND status =
'In Progress' ORDER BY updated DESC"`) — cap result size with
`max_results` (default 50); this connector doesn't follow Jira's
pagination beyond the first page. `fields` on `create`/`update` is the
Jira `fields` payload as-is, e.g. `{"project": {"key": "OPS"},
"summary": "Fix the thing", "issuetype": {"name": "Bug"}}`. Requires
`JIRA_BASE_URL`/`JIRA_EMAIL`/`JIRA_API_TOKEN` — see
`docs/capability-map.md`; if unset, every Jira route 503s.

## Approving or rejecting a write

Every write route above returns a paused `RunOutcomeResponse`. Its
`action_id` is the id to use for the decision call — the server
generated it here because this example's `/tools/gmail/send` call
didn't pass a `process_id`; had it passed one, `action_id` would be
that value instead. Either way, the caller takes `action_id` from
*this* response — it's never something to construct or guess in
advance:

```json
{
  "action_id": "3f0a9e21-6b7a-4e3d-9c0e-2a5f6d8b1c44",
  "summary": null,
  "pending_action": {
    "type": "approval_request",
    "action_id": "…",
    "tool": "gmail",
    "method": "send_email",
    "description": "Send email to customer@realcorp.io: 'Update'",
    "payload": {"to": "customer@realcorp.io", "subject": "Update", "body": "…"},
    "category": "manual",
    "proposed_by": null
  },
  "final_result": null
}
```

`proposed_by` is `null` here since this example has no auth configured
(`APM_API_KEYS` unset) — with it set, this is the caller name behind
whichever key authenticated the `/tools/gmail/send` call, so a human
reviewing this pending action sees who's asking.

Resolve it with:

```
POST /tools/actions/{action_id}/decision
{"approved": true}
```

(Also `null` here for the same reason: with auth on, whoever's
authenticated on *this* call is recorded as `decided_by` on the
resolved action and its audit event — independently of `proposed_by`,
since the approver is often a different identity than the proposer.)

On approval, the response's `final_result` is set (`pending_action:
null`):

```json
{
  "action_id": "3f0a9e21-6b7a-4e3d-9c0e-2a5f6d8b1c44",
  "summary": null,
  "pending_action": null,
  "final_result": {
    "executed": true,
    "description": "Send email to customer@realcorp.io: 'Update'",
    "details": {"to": "customer@realcorp.io", "subject": "Update", "message_id": "…"}
  }
}
```

On rejection: `final_result: {"executed": false, "reason": "rejected"}`
— nothing was sent/created/written.

If the approved write fails when it runs, the decision call answers
`502`, and the recorded outcome is `{"executed": false, "reason":
"failed", "description": …, "error": …}`. The action is finished: a
second decision on the same `action_id` returns that outcome and runs
nothing.

### Outcome status (`GET /processes/{action_id}/status`)

How a caller that doesn't hold the decision response (a poller, say)
finds out what happened to a write:

- `404` — no outcome yet: the write is still waiting for a decision.
- `200` with `result` — the write is resolved. `result` is the same
  object as the decision's `final_result`: `executed: true` (done),
  `reason: "rejected"`, `reason: "failed"`, or `executed: false` with no
  reason (approved, but the connector declined to run it — for example
  Gmail refusing an `example.com` recipient; `description` says why).

Proposing a new write under a `process_id` clears that id's previous
outcome, so the status route goes back to `404` until the new write is
decided. Reusing one `process_id` across a case's writes, one after
another, is therefore safe to poll; the audit history keeps every
write.

## Worked example (Gmail send)

Without a `process_id` — the common case for a calling agent that has
no APM-internal id to give:

```
POST /tools/gmail/search
{"query": "newer_than:14d order 4521"}
→ 200, list of matching emails

POST /tools/gmail/send
{"to": "customer@realcorp.io", "subject": "Update", "body": "Your order is delayed."}
→ 200, pending_action set, action_id: "3f0a9e21-…" — nothing sent yet

...human approves...

POST /tools/actions/3f0a9e21-…/decision
{"approved": true}
→ 200, final_result.executed == true — now it's actually sent
```

With a `process_id` — when the caller *does* want related calls
grouped under one audit-trail thread (e.g. a reasoning layer that
tracks its own case ids and wants them to double as the APM one):

```
POST /tools/gmail/search
{"process_id": "order-4521", "query": "newer_than:14d order 4521"}
→ 200, list of matching emails

POST /tools/gmail/send
{"process_id": "order-4521", "to": "customer@realcorp.io", "subject": "Update", "body": "Your order is delayed."}
→ 200, pending_action set, action_id: "order-4521" (echoes process_id back verbatim)

...human approves...

POST /tools/actions/order-4521/decision
{"approved": true}
→ 200, final_result.executed == true
```

`GET /processes/{id}/history` and `GET /processes/{id}/pending` work
the same for any id — whichever `process_id`/`action_id` string ended
up being used, caller-supplied or generated — since the audit trail and
pending-action store are shared infrastructure
(`src/apm_connectors/state/store.py`'s `StateStoreProtocol` —
Postgres-backed via `DATABASE_URL`, required to run this API; see
`docs/deployment.md`).

`GET /processes/pending` (no id) lists pending actions across *every*
process — the feed a human-approval UI or reviewer polls when it
doesn't already know which process ids are in flight, rather than
having to enumerate `GET /processes` first and call
`GET /processes/{id}/pending` per id.

## Stability

Treat this as the contract a reasoning/orchestration layer codes
against: request/response shapes here
(`src/apm_connectors/api/schemas.py`) shouldn't change casually. Adding
a new tool or a new read/write method is additive and safe; changing an
existing route's request/response shape is a breaking change for
anything already built against it.
