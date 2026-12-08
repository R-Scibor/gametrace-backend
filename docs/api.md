# API Reference

All endpoints are prefixed `/api/v1/`. Auth uses `Authorization: Bearer <token>` issued by `POST /auth/link`, `POST /auth/login`, or `POST /auth/discord`. Pagination uses `?skip=0&limit=20` (default 20, max 100).

For full request/response schemas, hit the FastAPI interactive docs at `http://localhost:8010/docs` once the stack is running.

## HTTP status reference

Grouped by code — see endpoint sections below for path-specific detail. Authed routes return `401` when the `Authorization` header is absent, or when the bearer token is unknown or past `expires_at` (expired tokens are deleted on first use). `GET /sessions`, `GET /games`, and `GET /stats/summary` also accept an internal bot-service credential (see [Bot service credential](#bot-service-credential-internal) under Auth). A request to those three with no credentials at all still returns `401`.

| Code | When |
|---|---|
| `200` | Successful read or update (`GET`, `PATCH`, `PUT`, `POST /auth/link`, `POST /auth/login`, `POST /sessions/{id}/restore`). `GET /games/resolve` also returns `200` with body `null` on miss. `POST /games` returns `200` when the game already exists (deduplication by `igdb_id`). `POST /admin/games/{id}/aliases` returns `200` when the alias already exists on the same game (idempotent, no audit log). `DELETE /profile/me/deletion` — scheduled deletion cancelled. |
| `201` | `POST /sessions` — manual session created. `POST /games` — new game row created (either mode). `POST /reports` — feedback report stored. `POST /admin/games/{id}/aliases` — new alias attached. |
| `202` | `POST /admin/games/{id}/enrich` — Celery enrichment task re-queued (no row reset). `POST /profile/me/deletion` — account scheduled for deletion. |
| `204` | Successful delete with no body (`POST /auth/logout`, `DELETE /sessions/{id}`, `DELETE /user/preferences/{game_id}`, `DELETE /notifications/register-token`, `POST /admin/games/{id}/merge/{target_id}`, `DELETE /admin/reports/{id}`). |
| `400` | Client input rejected — e.g. self-merge (`POST /admin/games/{id}/merge/{target_id}`), empty audio upload (`POST /voice/transcribe`), `redirect_uri` not allowlisted (`POST /auth/discord`). |
| `401` | Missing `Authorization` header, or an invalid or expired bearer token (`get_current_user`). Also an unknown token on `POST /auth/logout`, an invalid or expired link code (`POST /auth/link`), or a bad/expired Discord code (`POST /auth/discord`). On `GET /sessions`, `GET /games`, and `GET /stats/summary`: also returned when the header is absent and the bot-service credential is missing, invalid, or unconfigured (see [Bot service credential](#bot-service-credential-internal)). |
| `403` | A valid but non-admin bearer token on any `/admin/*` route (`require_admin`), including `PUT /admin/games/{id}/cover`. Also `PATCH` or soft `DELETE` on an `ONGOING` session (bot-managed row). Also an admin account calling `POST /profile/me/deletion` — admins are seeded manually and cannot self-delete. Also every other authed route once the account is scheduled for deletion, with a nested body — see [Profile](#profile). |
| `404` | Resource not found or not owned by the caller — user not registered (`POST /auth/login`), session/game missing, game missing on preference upsert, report missing on triage (`PATCH /admin/reports/{id}`) or delete (`DELETE /admin/reports/{id}`, including a second delete of the same id), game missing on admin catalog writes (`POST /admin/games/{id}/enrich`, `POST /admin/games/{id}/igdb-link`, `POST /admin/games/{id}/aliases`), or IGDB id not found on `POST /admin/games/{id}/igdb-link`. Soft-deleting an already-trashed session also returns `404` (same as not found). `DELETE /profile/me/deletion` when the account has no deletion scheduled. |
| `409` | Session time overlap — `POST /sessions`, `PATCH /sessions/{id}`, `POST /sessions/{id}/restore` (body: `{detail: {detail, conflicting_session}}`). OpenAPI names that body `ConflictEnvelope`: `detail` is `ConflictResponse`, so a generated client reads `detail.detail` and `detail.conflicting_session`. `DELETE /sessions/{id}` uses the same envelope when another writer changed the row. IGDB id already linked to another game on `POST /admin/games/{id}/igdb-link` (body: `{detail: {message: "IGDB id already linked to another game"}}`, plus `conflicting_game_id` when the other row can be read; that key is omitted when the unique index fires and the other row cannot be re-read). Discord process name already owned by another game on `POST /admin/games/{id}/aliases` (body: `{detail: {conflicting_game_id}}`). Username matches more than one account on `POST /auth/login` — name-only login cannot disambiguate. |
| `422` | Semantic validation — bounds failures on `POST /sessions` and `PATCH /sessions/{id}` return `{"detail": "<string>"}` — one of `end_time must be after start_time`, `start_time is older than 30 days`, `session duration exceeds 48 hours`, `start_time cannot be in the future`, `end_time cannot be in the future`. POST ordering is no longer a Pydantic list. Parse/type failures on those routes stay Pydantic lists. A session `start_time` or `end_time` with no timezone offset is one of those parse failures (`datetime must include a timezone offset`). `DELETE /sessions/{id}?hard=true` on a non-trashed row, invalid IANA timezone, unsupported `language` (not `"pl"`/`"en"`), or an explicit JSON `null` on `PUT /profile/settings` (Pydantic; omit a key to leave it unchanged). Link `code` not exactly 6 digits (`POST /auth/link`, Pydantic). Blank/whitespace-only or over-4000-char `message`, or a missing `context` field, on `POST /reports` (Pydantic). Unsupported/invalid `extension` or malformed `image_base64` on `PUT /admin/games/{id}/cover`. Invalid `status` query value on `GET /admin/reports`, `GET /admin/reports/facets`, or `GET /admin/games`, or a body `status` other than `"open"`/`"triaged"`/`"closed"` on `PATCH /admin/reports/{id}` (Pydantic). `q` over 200 chars on `GET /admin/reports` (Pydantic). An empty body with neither `status` nor `admin_note` present, an explicit `"status": null`, or an `admin_note` over 4000 chars, on `PATCH /admin/reports/{id}`. Blank/whitespace-only `discord_process_name` on `POST /admin/games/{id}/aliases`. |
| `500` | Unhandled server error (global handler in `app/main.py`). |
| `502` | Upstream voice failure — OpenAI Whisper or Vertex Gemini error (`POST /voice/transcribe`). Discord OAuth upstream failure (`POST /auth/discord`). IGDB upstream error — non-rate-limit failure (`POST /games/match`, `POST /admin/games/match`). |
| `429` | Too many failed link-code attempts (`POST /auth/link`) — per-IP or global lockout; response includes `Retry-After` (seconds). Voice quota exceeded (`POST /voice/transcribe`) — per-user, 8/hour or 40/day; response includes `Retry-After` (seconds). Per-user rate limit exceeded on `POST /games/match` (20/hour) or `POST /games` (60/hour); response includes `Retry-After` (seconds). |
| `503` | Voice pipeline not configured — `OPENAI_API_KEY` or `GCP_PROJECT` unset (`POST /voice/transcribe`). Link codes not configured (`LINK_CODE_SECRET` unset) or Redis unreachable (`POST /auth/link`). IGDB rate-limited or auth expired (`POST /games/match`, `POST /games` with `igdb_id`, `POST /admin/games/match`, `POST /admin/games/{id}/igdb-link`). |

`GET /health` and `GET /api/v1/health` always return `200`; bot offline or Redis loss is reflected in the JSON payload (`bot.status`: `offline` / `unknown`), not the HTTP status.

## Auth

Three login paths exist: link code (`/auth/link` — primary mobile flow), legacy username (`/auth/login`), and Discord OAuth2 (`/auth/discord`). OAuth requires the user to be a member of a configured bot server for presence tracking to produce data; non-members can still log in but receive `needs_server_join: true`.

All three issue `LoginResponse.pending_deletion` — `null` for a normal account, or `{deletion_requested_at, purge_at, days_left, grace_days}` when the account is scheduled for deletion (`days_left` is a ceiling, never `0` while the account still exists; `grace_days` is the window this account was scheduled under — see [Profile](#profile)). Logging in on a scheduled account does **not** cancel the deletion — only `DELETE /profile/me/deletion` does. The client is expected to show a cancel-deletion dialog when this field is non-null.

### Discord OAuth2 setup

`POST /auth/discord` exchanges an authorization code (with PKCE) for a session token. The client supplies `redirect_uri` in the request body; the backend allowlists it against `DISCORD_OAUTH_REDIRECT_URIS` before calling Discord's token endpoint. **The same URI must be registered in two places** — missing either causes `400 redirect_uri not allowed`:

| Where | What to set |
|---|---|
| `.env` | `DISCORD_OAUTH_REDIRECT_URIS` — comma-separated allowlist (e.g. `gametrace://oauth`). The web app sends `${origin}/auth/discord/callback`, so each deployed origin is its own entry. See `example.env`. |
| Discord Developer Portal → OAuth2 → Redirects | Add every URI from the allowlist verbatim. Custom schemes such as `gametrace://oauth` are valid app deep links. `http://` is only accepted for `localhost` and `127.0.0.1`. |

Also required in `.env`: `DISCORD_CLIENT_ID` and `DISCORD_CLIENT_SECRET` (OAuth2 tab, same application as the bot), and `DISCORD_GUILD_IDS` (comma-separated guild ids for `needs_server_join`). The client must use the **same** `redirect_uri` when opening the Discord authorize URL and when posting to `/auth/discord`. The web client id is the same public `DISCORD_CLIENT_ID`, passed to the SPA as `VITE_DISCORD_CLIENT_ID`.

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/v1/auth/link` | Redeem a one-time 6-digit code from the Discord `/login` slash command — or the permanent reviewer code, see [below](#permanent-reviewer-login). Body `{code, timezone?}` — `code` must be exactly 6 digits (whitespace trimmed); `timezone` is optional IANA (default `UTC`, max 64 chars); non-`UTC` values are persisted on the user row. Issues a session token. Response: `token`, `discord_id`, `username`, `timezone`, `is_admin`, `pending_deletion`. `401` if the code is invalid or expired (or the user row is missing — same opaque message). `422` if `code` is not exactly 6 digits. `429` after too many failed attempts (per-IP or global lockout) with `Retry-After` header (seconds). `503` if `LINK_CODE_SECRET` is unset or Redis is unreachable. |
| `POST` | `/api/v1/auth/login` | **Dev-only** — login by Discord username (user must be pre-registered via `/login` or `/register` on Discord). Gated by a shared secret: disabled entirely (returns `404 Not Found`) unless `DEV_LOGIN_SECRET` is set, and when set the caller must send it in the `X-Dev-Login-Secret` header — a missing/wrong secret also returns `404` so the endpoint reveals nothing when the API is exposed. Once past the gate, issues a session token; returns `404` with "User not found. Run /login on Discord first." if the user isn't registered, or `409` if the username matches more than one account (`users.username` is not unique — a name alone cannot identify an account; use the link code instead). Accepts optional `timezone` (IANA); non-`UTC` values are persisted on the user row. Response: `token`, `discord_id`, `username`, `timezone`, `is_admin`, `pending_deletion`. |
| `POST` | `/api/v1/auth/logout` | Invalidate the current bearer token server-side. |
| `POST` | `/api/v1/auth/discord` | Discord OAuth2 login (code + PKCE). Body `{code, code_verifier, redirect_uri}`. Backend exchanges the code server-side, reads `/users/@me`, and issues a session token. Auto-creates the user on first login (verified `discord_id` + `username`). Response includes `is_admin`, `pending_deletion`, and `needs_server_join: true` when the user is in none of the configured bot servers — the app should prompt them to join so presence tracking works. `400` if `redirect_uri` is not allowlisted; `401` on a bad or expired code (Discord 400/401); `502` when Discord is unreachable, rate-limits the call, or returns any other non-2xx or an unusable body. |

Tokens expire after `SESSION_TOKEN_EXPIRE_DAYS` of inactivity (sliding window — every authenticated request bumps `expires_at`). On expiry the token row is deleted and subsequent calls return `401`.

### Permanent reviewer login

`POST /auth/link` also accepts a second, permanent code reserved for Google Play reviewers, configured as `DEMO_LINK_CODE` in `.env` (the actual value is never written to this repo — treat it as a live credential). When the submitted `code` matches it:

- The per-IP/global lockout check is skipped entirely — an IP that is currently locked out from failed ordinary attempts can still redeem the reviewer code successfully.
- The request never calls into the ordinary code-redemption path, so it does not touch Redis and does not depend on `LINK_CODE_SECRET` being set — it keeps working even when link codes are unconfigured or Redis is unreachable.
- It resolves to a fixed, non-admin demo account rather than any Discord-linked user, and is not a one-time code — it is never consumed and can be redeemed indefinitely.
- The submitted `timezone` is ignored for this account; its timezone is pinned so the account's nightly data restoration stays aligned.
- Sessions for the demo account are capped at 5 concurrently live tokens — redeeming the code again past that cap signs out the oldest existing session on that same account. No other account's sessions are ever affected.

**Rotating `DEMO_LINK_CODE` breaks every future Google Play review** that relies on it, until the Play Console App access listing is updated with the new code first. It must not be rotated as a security response to a suspected leak — the demo account is a non-admin account holding only already-consented sample data, and its blast radius is bounded by the token cap above, not by code secrecy.

### Bot service credential (internal)

`GET /sessions`, `GET /games`, and `GET /stats/summary` additionally accept a second, **internal-only** credential pair used exclusively by the Discord bot's `/stats` and `/recent` read commands (see [bot.md](bot.md)) to call the API instead of querying Postgres directly:

- `X-Bot-Service-Secret` — must match the `BOT_SERVICE_SECRET` env var exactly (constant-time compare). Unset `BOT_SERVICE_SECRET` disables this path entirely — the header is then never accepted, regardless of value (fail-closed).
- `X-Discord-Id` — the `discord_id` of the user to read as.

**This is not a public authentication option.** It is not registered in the OpenAPI security schemes, deliberately: it grants read access to *any* `discord_id` with no per-user token or session — whoever holds the secret can read any user's sessions, games, or stats by varying `X-Discord-Id`. It exists only for the bot's own container-to-container calls over the compose network and must never be handed to a web/mobile client or documented as a login method.

If both an `Authorization` bearer token and the bot headers are present, the bearer token always wins — the bot headers are only consulted when the `Authorization` header is absent entirely. An invalid or expired bearer token still fails with `401` and does not fall through to the bot check.

## Profile

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/v1/profile/me` | Current user's profile (`discord_id`, `username`, `timezone`, `language`, notification toggles, `is_admin`, bot-visibility fields — see [Bot visibility](#bot-visibility)). `language` is the mobile UI language (`"pl"`/`"en"`, default `"en"`). |
| `PUT` | `/api/v1/profile/settings` | Update `timezone`, `language`, notification toggles (`weekly_report_enabled`, `push_enabled`), and/or the bot-visibility reminder settings (`bot_visibility_reminders_enabled`, `bot_visibility_reminder_snoozed_until`). Partial update — omitted fields are left alone. An explicit JSON `null` on any of those fields is `422`, not a cleared column — except `bot_visibility_reminder_snoozed_until`, where `null` clears the snooze. `language` must be one of `"pl"`/`"en"` (else `422`). `timezone` must be an IANA name (else `422`). `bot_visibility_reminder_snoozed_until` must carry a timezone offset (else `422`), is stored and returned in UTC, and may be at most 366 days ahead (else `422`); a past value is accepted and simply means "not snoozed". Returns the same body as `GET /profile/me`. |
| `GET` | `/api/v1/profile/me/deletion` | Read the current account's deletion state. No request body. Always `200` `AccountDeletionState`: `{deletion_requested_at, purge_at, days_left, grace_days}` — the first three are `null` when no deletion is scheduled, since not-scheduled is a normal state rather than an error. `grace_days` is the window the account was scheduled under when a deletion is pending, otherwise the window that would apply if it scheduled one now. Exempt from the pending-deletion `403` (like `POST /auth/logout` and the two endpoints below), so it is readable throughout the grace period — which is how a client learns the deletion was cancelled or already purged on another device. |
| `POST` | `/api/v1/profile/me/deletion` | Schedule the current account for deletion. No request body. Stamps `deletion_requested_at = now`, `purge_at = now + ACCOUNT_DELETION_GRACE_DAYS` — a 7-day grace period — revokes every `UserAuthToken` and `UserDevice` for the user, transitions any `ONGOING` session to `ERROR`, and best-effort flushes any pending login-link code. `COMPLETED`/`ERROR` sessions are untouched. Idempotent — calling again while already scheduled returns the existing `deletion_requested_at`/`purge_at` unchanged, no re-work. `403` if the caller is an admin (see below). Returns `202` `DeletionStatusResponse`: `{deletion_requested_at, purge_at, days_left, grace_days}`. The account remains readable/usable during the grace period only via this endpoint and `POST /auth/logout`; every other authed route 403s once `purge_at` is set (see below). A nightly scheduled task permanently purges the row once `purge_at` passes — see [schema.md](schema.md#scheduled-tasks-celery-beat). |
| `DELETE` | `/api/v1/profile/me/deletion` | Cancel a scheduled deletion — the only thing that reverses one; logging in never cancels it implicitly. No request body. Clears `deletion_requested_at` and `purge_at` back to `null`, restoring normal access to every authed route immediately. Returns `200 {detail}`. `404` if the account has no deletion scheduled — clients must not report success for cancelling nothing. Does **not** restore what `POST /me/deletion` already destroyed: auth tokens and FCM device registrations stay revoked (the app must sign back in; push re-registers itself on next app start), and any session that was transitioned to `ERROR` when deletion was requested stays `ERROR`. |

### Bot visibility

`GET /profile/me` (and the `PUT /profile/settings` response) carry three fields for the web reminder "the bot cannot see you, join one of its servers":

| Field | Type | Meaning |
|---|---|---|
| `bot_can_see_user` | `bool \| null` | `true` — the running bot shares at least one guild with this Discord user (**any** guild the bot is in, not only `DISCORD_GUILD_IDS`). `false` — it shares none, so presence tracking cannot record sessions. `null` — unknown: bot offline or heartbeat older than 90s, no membership snapshot from the current bot process yet (`bot:membership_synced_at` older than `bot:started_at`), the last full scan was partial (a guild unavailable or not chunked, `bot:membership_complete` ≠ `1`) and the user is not in the set, the account was created less than 60s before the last full scan started or after it (e.g. a fresh Discord OAuth signup), Redis unreachable, or the demo account. `false` is returned only when a complete scan that covered this account proves the absence. |
| `bot_visibility_reminders_enabled` | `bool` | User opt-out for the reminder. Default `true`. |
| `bot_visibility_reminder_snoozed_until` | `datetime \| null` | UTC; reminder hidden until then. Default `null`. |

Clients should show the reminder **only** when `bot_can_see_user === false`, reminders are enabled, and the snooze is `null` or in the past. Never treat `null` as invisible.

Source: the API cannot read the bot's in-memory guild cache, so the bot publishes a Redis SET `bot:visible_users` containing only registered GameTrace `discord_id`s it can see (never full guild member lists). It is rebuilt atomically (one `MULTI`/`EXEC` that also stamps `bot:membership_synced_at`) on every `on_ready`, on `on_guild_join`/`on_guild_remove`, and every 5 minutes as a safety net. The periodic rebuild is what picks up users created by `POST /auth/discord`, because that login path never reaches the bot. While any guild is unavailable or not chunked, a rebuild only adds ids and marks the snapshot partial. A member leaving a guild is removed only if every other guild's cache is complete. `/register` and `/login` only add. All snapshot writers in the bot are serialized by a lock; `on_member_join`/`on_member_remove` and `/register`, `/login` (slash commands and panel buttons) update it incrementally. This covers users who logged in with a link code as well as OAuth users. Assumes a single, unsharded bot process.

Difference from `needs_server_join`: that flag is computed once, only on `POST /auth/discord`, from the user's OAuth guild list against `DISCORD_GUILD_IDS`, and is not stored. `bot_can_see_user` is live, covers all login paths and all of the bot's guilds. `needs_server_join` is unchanged.

Admins cannot self-delete: `is_admin` is seeded manually (no self-service toggle), so a self-deleting admin would leave the admin dashboard unreachable without direct `psql` access. `POST /profile/me/deletion` returns `403` for any caller with `is_admin: true`.

**While scheduled, every other authed route returns `403`** with a nested body instead of a plain string detail:

```json
{
  "detail": {
    "detail": "Account scheduled for deletion",
    "deletion_requested_at": "2026-08-04T12:00:00+00:00",
    "purge_at": "2026-08-11T12:00:00+00:00",
    "days_left": 7,
    "grace_days": 7
  }
}
```

`days_left` is a ceiling of the time remaining — it never reads `0` while the account still exists, and it's the same value carried in `LoginResponse.pending_deletion` (see [Auth](#auth)) and used by the Discord bot's pending-deletion replies (see [bot.md](bot.md)). `grace_days` is derived from the account's own `purge_at - deletion_requested_at`, **not** from the current `ACCOUNT_DELETION_GRACE_DAYS` setting: the setting is env-overridable, so changing it must not retroactively misreport the window an already-scheduled account is living under. `POST /auth/logout` is exempt from this guard and still works normally during the grace period, as are the three `/profile/me/deletion` methods.

The 7-day figure is the grace period, not the exact purge time: the sweeper that hard-deletes expired accounts runs once nightly, so an account can be purged up to ~24h after its `purge_at` timestamp, never before it. Purging removes the row from the live database only — any existing database backups taken before the purge expire on their own separate retention schedule, not this one.

## Sessions

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/v1/sessions` | List the caller's sessions across all games (paginated, `?skip=`/`?limit=`). Optional repeated `?status=` filter — e.g. `?status=COMPLETED&status=ERROR` for the Dashboard "Recents" tile. `library_only` (boolean, default `true`) applies `library_visible_filter()` — the same visibility rules `/stats` uses — hiding sessions on ignored games and unaccepted `NEEDS_REVIEW` stubs. `?library_only=false` is the opt-out and returns those sessions. Soft-deleted rows always excluded. Also reachable via the [bot service credential](#bot-service-credential-internal). |
| `GET` | `/api/v1/sessions/{id}` | Fetch a single session (must belong to the caller). |
| `GET` | `/api/v1/sessions/trash` | List the caller's trashed sessions. Paginated (`?skip=`/`?limit=`; max 100). Ordered by `deleted_at DESC`. Each row includes `purges_at = deleted_at + 7 days` — when the Hard Delete Sweeper will permanently remove it. |
| `POST` | `/api/v1/sessions` | Create a manual session as `COMPLETED`. Times must be `end > start`, duration ≤ 48h, `start_time` within the last 30 days, and both timestamps ≤ now + 5 minutes. `start_time` and `end_time` must include `Z` or a numeric offset; a datetime with no offset is `422` (Pydantic list, not the bounds string). Overlap → 409. Bounds → 422 string `detail`. |
| `POST` | `/api/v1/sessions/{id}/restore` | Clear `deleted_at` on a trashed session. Status is preserved — restoring an `ERROR` session brings it back as `ERROR` (still needs to be fixed via `PATCH`). For `COMPLETED`, overlap is re-validated; duration / lookback / future bounds are **not**. Returns `409 Conflict` (`ConflictEnvelope`: `{detail: {detail, conflicting_session}}`) on conflict. Returns `200 SessionResponse`. |
| `PATCH` | `/api/v1/sessions/{id}` | Edit `end_time` on `COMPLETED` or `ERROR` (sets `source=MANUAL` and, when the row was `ERROR`, clears `notes`). `end_time` must include `Z` or a numeric offset; a datetime with no offset is `422` (Pydantic list). Same duration cap and future-end grace; lookback is **not** re-applied (an `ERROR` older than 30 days can still be fixed if duration ≤ 48h). Applies to trashed rows too (overlap still skipped). To delete a session (`ERROR` or `COMPLETED`), use `DELETE /api/v1/sessions/{id}`. Editing `ONGOING` is forbidden — those are bot-managed (`403`). A concurrent status or trash change returns `409` with the same nested `ConflictResponse` (`{detail: {detail, conflicting_session}}`); the body is the reloaded row. Clients cannot set `notes`. |
| `DELETE` | `/api/v1/sessions/{id}` | Soft-delete a session. Sets `deleted_at = NOW()`. Allowed on `COMPLETED` and `ERROR`. `403` on `ONGOING` (bot-managed). `404` if already trashed or not found. Returns `204 No Content`. A concurrent status change on a row that is still live returns `409` with that same nested body. A row the other writer already trashed stays `404`. |
| `DELETE` | `/api/v1/sessions/{id}?hard=true` | Permanently remove a trashed session, bypassing the 7-day sweeper. The session must already be soft-deleted — `422` otherwise. Returns `204 No Content`. |

Flicker sessions (`is_flicker=true`) are excluded from `GET /sessions` (list and detail), all stats aggregates, `GET /games`, `GET /games/resolve`, the voice-context library candidates, and overlap validation — exactly like `ERROR` and soft-deleted rows. `GET /sessions/{id}`, `PATCH /sessions/{id}`, and `DELETE /sessions/{id}` return `404` for a flicker row. `is_flicker` is not exposed in `SessionResponse`.

A race that gets past the overlap `SELECT` on create, patch, or restore still returns that same nested 409. Postgres rejects the write with `excl_game_sessions_no_overlap`, and the handler fills `conflicting_session` from one follow-up `SELECT`.

Session state machine — see the [README session state machine](../README.md#session-state-machine).

## Games

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/v1/games` | List games the user has at least one session for. Main library excludes `is_ignored` games and unaccepted `NEEDS_REVIEW` stubs. `?in_library=false` returns the out-of-library tab (ignored ∪ unaccepted `NEEDS_REVIEW`). `?status=NEEDS_REVIEW` returns the Unrecognized inbox (`is_accepted` not true). `?is_ignored=true` returns hidden games only. Optional `?q=<string>` for server-side case-insensitive substring search on `primary_name` (a literal `%`/`_` matches that character, not a wildcard). Filterable by facet — `?genre=`, `?theme=`, `?developer=`, `?publisher=` (exact, case-sensitive), `?release_decade=2010s`. Sortable via `?sort=name\|playtime\|last_played` + `?order=asc\|desc`. Paginated (`?skip=`/`?limit=`, max 100). Response: `{"total": <int>, "items": [...]}` — each item includes `is_ignored`, `is_accepted`, `total_seconds`, and `last_played`. Also reachable via the [bot service credential](#bot-service-credential-internal). |
| `POST` | `/api/v1/games` | Create a new global `Game` row or link to an existing one. Two modes (exactly one): **igdb_id mode** — dedupes by `external_api_id` equal to `igdb:{id}` (a bare stored number does not match; returns `200` if that prefixed id is already known, with no IGDB call and no `query` alias, else fetches IGDB metadata and creates an `ENRICHED` row with `external_api_id = igdb:{id}` → `201`; IGDB miss → `404`; rate-limited → `503`; `igdb_id` < 1 → `422`). **Unrecognized mode** (`unrecognized: true` + non-blank `name`) — inserts a `NEEDS_REVIEW` stub using `name` as `primary_name`, no alias written → `201`. In igdb_id mode, optional `query` is stored as a `GameAlias` for future `/resolve` lookups (ignored in unrecognized mode — binding a string to a game is an admin action, see [Admin](#admin)). Both/neither mode active → `422`. `name` and `query` are trimmed of surrounding whitespace before storage, so `"  Foo  "` and `"Foo"` produce the same `primary_name` and the same alias; a whitespace-only value is treated as absent (blank `name` → `422`, blank `query` → no alias). |
| `GET` | `/api/v1/games/resolve?name=<string>` | Map a free-text name to `{game_id, name}` from the user's library (games with at least one non-soft-deleted session — `ERROR` counts, ignored games still resolve). Exact case-insensitive match on `primary_name`, then on `game_aliases.discord_process_name`. Returns `200` with body `null` on miss. Voice-flow prefill. |
| `GET` | `/api/v1/games/suggest?q=<string>` | Fuzzy-search the **global** games catalog (all users' games, not restricted to the caller's library), except a `NEEDS_REVIEW` game with no alias that the caller has never touched (no non-deleted session, no preference row) — that one row type is hidden; `PENDING` stays globally visible. Pre-filters by word-prefix match of every token on `primary_name` or aliases (falling back to any-token if nothing matches all), scores each candidate with `_confidence()` (max across name + aliases), drops score below the floor (0.3 strict / 0.7 fallback), sorts descending, paginates. Returns `{"total": <int>, "items": [<GameSuggestItem>]}` — each item includes `game_id`, `primary_name`, `cover_image_url`, `enrichment_status`, `score`. `422` if `q` is blank or whitespace. |
| `POST` | `/api/v1/games/match` | Synchronous IGDB candidate search — no DB write. Body: `{"query": "<string>"}`. Returns `list[IGDBCandidateOut]` (`igdb_id`, `name`, `year\|null`, `cover_url\|null`, `score`). Use when suggest has no usable match; pass the chosen `igdb_id` to `POST /games`. Rate limited to 20/hour per user (`429` + `Retry-After`). `503` rate-limited; `502` other IGDB error. |
| `GET` | `/api/v1/games/{id}` | Single game by id, same `GameResponse` shape as `GET /games` list items (`is_ignored`, `is_accepted`, `total_seconds`, `last_played`). Access is session-derived: `404` unless the caller has at least one visible session for the game (also covers a non-existent `id`). `is_ignored` / library-visibility filters do not apply — the caller navigated by id, so an ignored or `NEEDS_REVIEW` game still resolves. `total_seconds`/`last_played` match the library card: `total_seconds` counts COMPLETED sessions and the ONGOING one live, and `last_played` is counted from the session **end** (a running session counts as now, `ERROR` sessions are left out unless all sessions are `ERROR`). For deep links to `/library/:id` (refresh, bookmark, post-merge redirect) without needing to page the list. |
| `GET` | `/api/v1/games/{id}/sessions` | Paginated session list for a game. `is_ignored` does not apply — same visibility rules as other session reads (soft-deleted and flicker rows excluded). |
| `GET` | `/api/v1/games/{id}/stats` | Lifetime playtime stats for a single game — `total_seconds` (ONGOING counted live via `now() - start_time`), `session_count`, `first_played`, `last_played`. `404` when the caller has no visible sessions for the game (also covers a non-existent `game_id`). |

Game merging and custom cover uploads moved behind admin auth — see [Admin](#admin) → `POST /admin/games/{id}/merge/{target_id}` and `PUT /admin/games/{id}/cover`. The old public `POST /games/{id}/merge/{target_id}` and `PUT /games/{id}/cover` routes no longer exist (`404`).

### `GET /games` — library list

Paginated library for the current user. Only games with at least one visible session (`ERROR` counts; flicker and soft-deleted sessions do not). Main list excludes `is_ignored` games and `NEEDS_REVIEW` stubs the user has not accepted (`is_accepted` not `true`). `?in_library=false` returns the out-of-library union (ignored games + unaccepted `NEEDS_REVIEW` stubs, deduped). `?status=NEEDS_REVIEW` returns the Unrecognized inbox only. `?is_ignored=true` returns hidden games only. Default order is `primary_name` ascending (`sort=name`); also sortable by `playtime` and `last_played` (see below). Playtime is all-time — this endpoint has no time-window parameter.

**Query parameters**

| Param | Default | Description |
|---|---|---|
| `skip` | `0` | Pagination offset (≥ 0) |
| `limit` | `20` | Page size (1–100) |
| `status` | *(none)* | Filter by `enrichment_status` — e.g. `NEEDS_REVIEW` for the Unrecognized tab, `ENRICHED` for enriched-only |
| `in_library` | *(none)* | `false` — out-of-library tab (ignored ∪ unaccepted `NEEDS_REVIEW`). Omit or `true` — main library behaviour. |
| `is_ignored` | *(none)* | `true` — hidden games only. Takes precedence over `in_library`. Omit or `false` — no extra ignore filter. |
| `q` | *(none)* | Case-insensitive substring search on `primary_name`. Applied server-side before pagination. |
| `genre` | *(none)* | Exact, case-sensitive match — games whose `genres` array contains this value |
| `theme` | *(none)* | Exact, case-sensitive match on `themes` |
| `developer` | *(none)* | Exact, case-sensitive match on `developers` |
| `publisher` | *(none)* | Exact, case-sensitive match on `publishers` |
| `release_decade` | *(none)* | Decade bucket like `2010s` (regex `^\d{3}0s$`; invalid → `422`). Matches `first_release_date` in `[YYYY-01-01, YYYY+10-01-01)`; games with a NULL release date are excluded |
| `sort` | `name` | `name` \| `playtime` \| `last_played` (invalid → `422`) |
| `order` | *(per sort)* | `asc` \| `desc`. Defaults: `name`→asc, `playtime`/`last_played`→desc |

All filters combine (AND). Reset `skip` to `0` when any filter or sort changes.

Tapping a stats bar drills into the library: e.g. `?developer=<name>&sort=playtime` or `?genre=<name>&sort=playtime` lists the caller's matching games, most-played first.

**Response — `GameListResponse`**

```json
{ "total": <int>, "items": [<GameResponse>, …] }
```

- `total` — count of games matching the current filters across all pages (use for the Library header, not `items.length`).
- `items` — current page; each row is `GameResponse` (`id`, `primary_name`, `cover_image_url`, `cover_source`, `enrichment_status`, `is_ignored`, `is_accepted`, `total_seconds`, `last_played`).
- `cover_image_url` contract: a leading `/` (e.g. `/covers/{id}.jpg`, written by `PUT /admin/games/{id}/cover`) is relative and must be resolved against the API base URL; a `cover_source=EXTERNAL` value is an absolute IGDB CDN URL and is used as-is. Both cases can also be `null`.
- `total_seconds` — the caller's lifetime playtime for the game (seconds). `COMPLETED` sessions count their `duration_seconds`; the active `ONGOING` session counts live (`now() - start_time`); `ERROR` sessions count `0`. Soft-deleted and flicker sessions excluded.
- `last_played` — ISO-8601 timestamp of the most recent moment the game was played, counted from the session **end** (`end_time`). A session still running (`ONGOING`) counts as the current time. `ERROR` sessions are left out, as in `GET /games/{id}/stats`, so the library card and the game page agree when the game has at least one non-`ERROR` session. Only when all of a game's sessions are `ERROR` does the library list and `GET /games/{id}` fall back to them (an `ERROR` session without an end counts from its `start_time`), while `GET /games/{id}/stats` returns `404` in that case. A session that was running and turns `ERROR` without an `end_time` is not treated as running: it is an `ERROR` session and stays excluded whenever the game has a non-`ERROR` session. `null` when there is no visible session.

**Breaking change:** Previously returned a bare `GameResponse[]`. Mobile clients must read `items` and `total`.

Returns `401` without a valid bearer token. Also reachable via the [bot service credential](#bot-service-credential-internal); with no credentials at all this route returns `401`.

### `POST /games` — create or link game

Create a new global `Game` row or link to an existing one. Exactly one mode must be active.

**Mode 1 — igdb_id mode** (`igdb_id` set):
1. Deduplication check by `external_api_id == igdb:{id}`. A bare stored number does not match. If a row with this prefixed id already exists, returns it immediately with `200` (no IGDB call, and `query` is not stored).
2. Fetches game metadata from IGDB by id.
3. Inserts an `ENRICHED` row with `cover_source=EXTERNAL`, genres, themes, developers, publishers, and `first_release_date` → `201`.

**Mode 2 — unrecognized mode** (`unrecognized: true` + non-blank `name`):
Inserts a `NEEDS_REVIEW` stub using the provided name as `primary_name`. No alias written, no IGDB call → `201`. Use when the user confirms no IGDB match is correct (obscure indie, non-game activity, etc.). Binding a string to this row is an admin action — see [Admin](#admin) → `POST /admin/games/{id}/aliases`.

In igdb_id mode, optional `query` is stored as a `GameAlias` for future `/resolve` lookups. In unrecognized mode `query` is ignored — nothing is written to `game_aliases`.

**Request body**

| Field | Type | Required | Description |
|---|---|---|---|
| `igdb_id` | `int\|null` | Mode 1 | IGDB game identifier |
| `name` | `string\|null` | Mode 2 | Game name for the `NEEDS_REVIEW` stub |
| `unrecognized` | `bool` | Mode 2 | Must be `true` when supplying `name` |
| `query` | `string\|null` | Optional | Alias stored for future `/resolve` lookups (igdb_id mode only; ignored in unrecognized mode) |

**Response — `GameResponse`**

Fields: `id`, `primary_name`, `cover_image_url`, `cover_source`, `enrichment_status`, `is_ignored`, `is_accepted`.

`is_ignored` and `is_accepted` reflect the caller's preference for this game, but `POST /games` always returns them as `false` / `null` — use `GET /games` to read the real preference state.

**Status codes**

| Code | Condition |
|---|---|
| `200` | igdb_id mode — game already exists (deduplication) |
| `201` | New game row created (either mode) |
| `404` | IGDB has no record for the provided `igdb_id` |
| `422` | Both modes active, neither mode active, or `name` is blank with `unrecognized: true` |
| `429` | Caller exceeded 60 requests/hour (per user); `Retry-After` header in seconds |
| `503` | IGDB rate-limited or auth expired (igdb_id mode only) |

Rate limited to **60/hour per user**. Looser than `POST /games/match` because igdb_id mode deduplicates before calling IGDB and unrecognized mode never calls it — the cap bounds a looping client without blocking a genuine library backfill.

### `GET /games/suggest` — global catalog fuzzy search

Fuzzy-search the global games catalog by name. Scope is **all games** in the DB, not restricted to the caller's library — with one exception: a `NEEDS_REVIEW` game is hidden unless it has a `game_aliases` row or the caller has touched it (a non-deleted `game_sessions` row, or any `user_game_preferences` row, `is_ignored=true` included). `PENDING` games carry no such condition and stay globally visible regardless of enrichment state.

The exception exists because `POST /games` is writable by any authenticated user, so an unclaimed `NEEDS_REVIEW` stub can be free-text garbage nobody has bound to anything — without this rule it would surface in every caller's typeahead. A `NEEDS_REVIEW` row with an alias is not that case: the enrichment worker settles a bot-observed stub into `NEEDS_REVIEW` when both IGDB and Steam miss, and that row keeps the real Discord process-name alias the bot wrote, so hiding it would split a game's history between the stub and whatever separate enriched row a caller ends up creating instead. Intended as the first step in the manual game discovery wizard — before escalating to a live IGDB query.

Pre-filters candidates by **word-prefix match on every token**: `q` is split on whitespace, and a game is included only if *each* token matches the start of a word in `primary_name` or in at least one alias. So `the` matches "**The** Division" and "**The**me Park" but not "Wu*the*ring Waves". Prefix rather than whole-word, because the last token of a typeahead query is usually half-typed — `the div` still finds "The Division".

If no game matches every token, the filter retries once accepting **any** token, so a typo in one word does not empty the result set.

Survivors are scored with `_confidence()` (max over `primary_name` and all `game_aliases`), sorted descending by score, and paginated. The score floor depends on which pass produced the candidates: **0.3** for the strict all-token pass, **0.7** for the any-token fallback. The strict pass earns the low floor from its prefilter — every token matched, so a weak score is a loose-but-genuine hit. The fallback has no such guarantee: its noise measures 0.30–0.60 while genuine typo rescues (`hades zzzznomatch` → *Hades*) measure 0.75+, so the higher floor sits between the two bands. The top of the noise band is alias-admitted: a game can enter the fallback on a word-boundary match in one of its aliases and then be scored on its unrelated primary name.

The fallback floor has only **0.05 of headroom** and cannot simply be raised. A typeahead query rarely contains digits, so any match against a numbered title (*Hades II*, *Red Dead Redemption 2*) is capped at 0.75 by the enrichment scorer's sequel guard — however good the match. A floor of 0.8 would silently delete typo rescue for every numbered sequel in the catalog. See [game-matching.md](game-matching.md) § `_confidence` has two consumers.

Single-token queries never take the fallback path (it is gated on more than one token), so the 0.7 floor does not apply to them.

Precision comes from the prefilter, not the score floor. `_confidence()` is the enrichment scorer — tuned for `witcher3.exe` → canonical title, so it strips whitespace and leans on partial ratios. Short typeahead queries score generously against unrelated titles (`the division` vs "Wuthering Waves" = 0.48), and no single floor cleanly separates those from real hits, so raising the global floor is not a way to reduce noise here.

Note this endpoint has **no typo tolerance** on the strict pass: a prefilter match is mandatory, and scoring only re-ranks rows that already matched literally. An alias-based hit like `witcher` → *Wiedźmin* works only because an alias literally contains "witcher".

**Query parameters**

| Param | Default | Description |
|---|---|---|
| `q` | *(required)* | Search string — blank or whitespace-only → `422` |
| `skip` | `0` | Pagination offset (≥ 0) |
| `limit` | `20` | Page size (1–100) |

**Response — `GameSuggestResponse`**

```json
{ "total": <int>, "items": [<GameSuggestItem>, …] }
```

- `total` — number of candidates surviving the score floor across all pages.
- `items` — current page; each row is `GameSuggestItem`:

| Field | Type | Description |
|---|---|---|
| `game_id` | `int` | Internal game identifier |
| `primary_name` | `string` | Canonical game title |
| `cover_image_url` | `string\|null` | Cover art URL (IGDB-sourced or null) |
| `enrichment_status` | `string` | `ENRICHED`, `NEEDS_REVIEW`, or `PENDING` |
| `score` | `float` | Relevance score — at or above the applied floor (0.3 strict pass, 0.7 fallback pass), up to 1.0 |

Returns `401` without a valid bearer token. Returns `422` if `q` is blank or whitespace.

### `POST /games/match` — IGDB candidate search

Search IGDB synchronously and return ranked candidates for `query`. No DB write — callers display the pick-list and submit the chosen `igdb_id` to `POST /games`. Intended for the manual discovery wizard's "search online" step when the local catalog suggest has no usable match.

Returns **up to 10** candidates, relevance-ranked by IGDB. (The enrichment worker's separate search still takes 5 — see [game-matching.md](game-matching.md).)

**Request body**

| Field | Type | Required | Description |
|---|---|---|---|
| `query` | `string` | Yes (min length 1) | Free-text game name to search IGDB |

**Response — `list[IGDBCandidateOut]`**

| Field | Type | Description |
|---|---|---|
| `igdb_id` | `int` | IGDB game identifier |
| `name` | `string` | Canonical IGDB game title |
| `year` | `int\|null` | First release year (null if unknown) |
| `cover_url` | `string\|null` | IGDB cover art URL |
| `score` | `float` | Ranking confidence score |

Returns `401` without a valid bearer token. Returns `503` when IGDB is rate-limited or the Twitch auth token has expired. Returns `502` on any other IGDB failure (logged server-side).

Rate limited to **20/hour per user** — `429` + `Retry-After` past that. Every call spends one request from the IGDB budget, which Twitch throttles per Client ID and which the Celery enrichment worker draws from too, so one looping client would otherwise starve the whole deployment.

## Admin

All `/api/v1/admin/*` routes require `require_admin` (`users.is_admin = true`), enforced at router-include time — a new admin endpoint cannot forget the gate.

Auth semantics for these routes:
- `401` — no bearer token, or an invalid/expired one (same as any other authed route).
- `403` — a valid bearer token for a user whose `is_admin` is `false`.

Every write is logged via `log_admin_action()` (`app/core/observability.py`) — one JSON line per action with `event="admin_action"` and structured fields `admin_id`, `action`, `resource`, `before`, `after`, and an optional `detail`. `detail` carries context that would otherwise be lost when the row the log line references is hard-deleted. Plain stdlib logging, no dedicated audit table yet.

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/v1/admin/games/{id}/merge/{target_id}` | Transactional merge — reassigns aliases, sessions, preferences, and demo-seed rows from `id` to `target_id`, then deletes `id`. `target_id` is the survivor. When the survivor's `external_api_id` is null and the source's is set, the survivor takes that id verbatim plus `primary_name`, `enrichment_status`, genres, themes, developers, publishers, `first_release_date`, and the cover. A survivor whose `cover_source` is `CUSTOM` keeps its cover URL and `cover_source`. When both ids are non-null and different, including a bare value against a prefixed value, `409` with `{detail: {message: "Games have different external ids", conflicting_game_id}}` and no writes. `conflicting_game_id` is omitted when a unique-index violation fires and the holder cannot be re-read. `400` on self-merge, `404` if either game is missing. Returns `204`. Replaces the old public `POST /games/{id}/merge/{target_id}`, which is now `404`. |
| `PUT` | `/api/v1/admin/games/{id}/cover` | Uploads a custom cover for `id`. Body: `CoverUpload` (`image_base64`, `extension`, default `"jpg"`). `extension` (case-insensitive) must be one of `jpg`, `jpeg`, `png`, `webp` → `422` otherwise (also rejects path-like values, e.g. `../../etc/x`). `image_base64` is decoded with strict validation → `422` on malformed input. Writes the decoded bytes to `COVERS_DIR` (env var, default `/app/covers`) as `{id}.{extension}`, and sets `cover_image_url="/covers/{id}.{extension}"` (relative — see the `cover_image_url` contract under Games) and `cover_source=CUSTOM` on the `Game` row. Re-uploading overwrites the file and row in place. `404` if the game is missing. Returns `200` with the updated `GameResponse`. Replaces the old public `PUT /games/{id}/cover`, which is now `404`. The enrichment worker never overwrites a `CUSTOM` cover. |
| `GET` | `/api/v1/admin/games` | Global catalog review queue — paginated, filterable, searchable. Query params: `status` (optional — one of `PENDING`/`ENRICHED`/`NEEDS_REVIEW`, `422` if any other value; omit to span all statuses, which is what the merge target picker needs to search the whole catalog), `q` (optional case-insensitive substring on `primary_name` or any alias; a literal `%`/`_` matches that character, not a wildcard — blank/whitespace is ignored), `skip` (int ≥ 0, default `0`), `limit` (int 1–100, default `50`), `sort` (`sessions_desc` \| `id_asc` \| `name_asc`, default `sessions_desc`). Returns `{"total": <int>, "items": [<catalog item>]}` — see below. Read-only, no audit log. |
| `POST` | `/api/v1/admin/games/{id}/enrich` | Re-queue the Celery enrichment task for an existing game (no row reset). `404` if the game is missing. Returns `202` `{"queued": true}`. Audit action: `enrich_requeue`, resource `game:{id}`. |
| `POST` | `/api/v1/admin/games/match` | Synchronous IGDB candidate search — admin mirror of `POST /games/match`. Body: `{"query": "<string>"}` (min length 1). Returns `list[IGDBCandidateOut]` (`igdb_id`, `name`, `year\|null`, `cover_url\|null`, `score`). Read-only, no DB write, no audit log. `503` rate-limited; `502` other IGDB error. |
| `POST` | `/api/v1/admin/games/{id}/igdb-link` | Link an existing catalog row to a chosen IGDB game and apply its metadata (`primary_name`, genres, themes, developers, publishers, `first_release_date`, `external_api_id=igdb:{id}`, `enrichment_status=ENRICHED`). Body: `{"igdb_id": <int>}` with `igdb_id` >= 1 (`422` otherwise). `404` if the game is missing or IGDB returns no row for the id. A `CUSTOM` cover URL and `cover_source` are not overwritten; the other metadata still writes. `409` if another game already has that prefixed id — the row being linked is excluded, and a bare stored number is not a conflict. Body `{detail: {message: "IGDB id already linked to another game", conflicting_game_id: <int>}}` when that other row can be read. When the unique index fires and the other row cannot be re-read, `conflicting_game_id` is omitted. No audit log on `409`. `503` rate-limited. Returns `200` with the updated `GameResponse`. Audit action on success: `igdb_link`, resource `game:{id}`, with `before`/`after` snapshots of `primary_name`, `enrichment_status`, `external_api_id`, `cover_source`. Linking the same row to the same `igdb:{id}` again is `200`. |
| `POST` | `/api/v1/admin/games/{id}/aliases` | Attach an exact Discord process-name alias to an existing catalog row. Body: `{"discord_process_name": "<string>"}` — trimmed server-side; `422` if blank after trimming. `404` if the game is missing. `409` if the name is already owned by another game — body `{detail: {conflicting_game_id: <int>}}`. Returns `201` `{"game_id": <int>, "discord_process_name": "<string>"}` on create; `200` with the same body when the alias already exists on this game (idempotent, no audit log). Audit action on create only: `add_alias`, resource `game:{id}`. |
| `GET` | `/api/v1/admin/stats/overview` | Homelab-wide aggregate totals for the admin panel hub (read-only, no caching). Returns `AdminOverviewResponse` — see below. |
| `GET` | `/api/v1/admin/reports` | Admin reports inbox — paginated, newest-first. Query params: `status` (optional, one of `open`/`triaged`/`closed`; `422` if any other value), `q` (optional, ≤200 chars; case-insensitive substring match on `message`; a literal `%`/`_` matches that character, not a wildcard), `screen` / `platform` (optional; exact match on `context.screen` / `context.platform`), `skip` (int ≥ 0, default `0`), `limit` (int 1–100, default `50`). All filters AND-combine. Blank/whitespace-only `q`/`screen`/`platform` are treated as absent. Returns `{"total": <int>, "items": [<report item>]}` — `total` is the filtered count, not the table count — see below. |
| `GET` | `/api/v1/admin/reports/facets` | Distinct `context.screen` / `context.platform` values + counts across reports, for building filter dropdowns. Query param: `status` (optional, same `open`/`triaged`/`closed` values as the list endpoint; `422` if any other value). **Not** filtered by `q`/`screen`/`platform` — facet counts always reflect every value in the `status` bucket, so selecting one value never removes another from the dropdown. Reports where the context key is absent or JSON `null` are skipped (not surfaced as an empty-string facet). Returns `{"screens": [{"value": "<string>", "count": <int>}], "platforms": [...]}`, each list ordered by `count` descending then `value` ascending. Empty table → `{"screens": [], "platforms": []}` (not `404`). |
| `PATCH` | `/api/v1/admin/reports/{id}` | Partial update over two independent columns: `status` and `admin_note`. Body: `{"status"?: "open" \| "triaged" \| "closed", "admin_note"?: "<string, ≤4000 chars>" \| null}` — only keys actually present in the request are applied; a body with neither recognized key (e.g. `{}`) is rejected with `422`. `status`: any value may transition to any other, including reopening a `closed` or `triaged` report; any other string → `422`. `admin_note` is trimmed server-side; an explicit `null` and a trimmed-empty string (`""` or whitespace-only) both clear it to `NULL`; a status-only PATCH leaves an existing note untouched, and vice versa. A field set to the value it already holds is a no-op: `200` is returned but nothing is written or audited for that field. Returns `200` with the updated report item (same shape as a list item). `404` if `id` does not exist. Audit actions (only for fields that actually changed): `report_triage`, resource `report:{id}`, with `before`/`after` status; `report_note`, resource `report:{id}`, with `before`/`after` as `"set"`/`"empty"` (never the note's content). A request changing both emits both lines. |
| `DELETE` | `/api/v1/admin/reports/{id}` | Hard-delete a report — the row is gone, no soft-delete/trash. `404` if `id` does not exist, including a second delete of the same id. Returns `204` with no body. Audit action: `report_delete`, resource `report:{id}`, with `before` set to the report's `status` at deletion and `detail` set to `message[:80]` (first 80 characters of the report message, no ellipsis). Since this is a hard delete, `open_reports_count` on `GET /admin/stats/overview` simply reflects the row's absence — no extra filtering needed. |

`GET /admin/games` response — each item in `items`:

```json
{
  "id": 87,
  "primary_name": "hades.exe",
  "enrichment_status": "NEEDS_REVIEW",
  "cover_image_url": null,
  "cover_source": "EXTERNAL",
  "external_api_id": null,
  "aliases": ["hades.exe", "Hades"],
  "session_count": 12
}
```

| Field | Rule |
|---|---|
| `enrichment_status` | `PENDING`, `ENRICHED`, or `NEEDS_REVIEW`. |
| `cover_source` | `EXTERNAL` or `CUSTOM` — same contract as user-facing `GameResponse` (`cover_image_url` relative vs absolute). |
| `external_api_id` | `igdb:{id}` or `steam:{id}` when linked; `null` on unlinked stubs. The example above stays `null`. |
| `aliases` | All `game_aliases.discord_process_name` values for the row, sorted ascending. Empty array when none. |
| `session_count` | Distinct visible sessions across all users (excludes soft-deleted and flicker; includes `ONGOING` and `ERROR`). |

`sort=sessions_desc` orders by `session_count` descending, then `id` ascending (tie-break). `sort=id_asc` and `sort=name_asc` order by `games.id` or `primary_name` respectively. `total` is the unfiltered-by-pagination count matching the `status` and `q` filters.

`GET /admin/reports` response — each item in `items`:

```json
{
  "id": 42,
  "user_id": "111111111111111111",
  "username": "player",
  "message": "The dashboard tile is showing the wrong total.",
  "context": {
    "screen": "Dashboard",
    "platform": "android",
    "osVersion": "14",
    "appVersion": "1.4.2"
  },
  "status": "open",
  "created_at": "2026-07-09T18:22:00Z",
  "admin_note": "spam — closing"
}
```

`username` comes from a `LEFT JOIN` to `users` on `user_id` (`null` if the reporting user was since deleted). `context` is the same diagnostic blob stored by `POST /reports` (camelCase keys). Results are ordered by `created_at DESC`; `total` is the count matching all active filters (`status`, `q`, `screen`, `platform`), not the table count.

`GET /admin/stats/overview` response — all fields non-negative integers:

```json
{
  "user_count": 3,
  "session_count": 1240,
  "total_seconds": 4823100,
  "game_count": 87,
  "needs_review_count": 4,
  "pending_enrichment_count": 1,
  "open_reports_count": 2
}
```

| Field | Rule |
|---|---|
| `user_count` | `COUNT(*)` on `users`. |
| `session_count` | Visible sessions (excludes soft-deleted + flicker) — **includes** `ONGOING` and `ERROR`; total sessions ever logged. |
| `total_seconds` | `COALESCE(SUM(duration_seconds), 0)` over visible sessions with `status = COMPLETED` only — **excludes** `ONGOING` (no live end time) and `ERROR` (unknown end time). Matches the `/stats/summary` COMPLETED convention. |
| `game_count` | `COUNT(*)` on `games` — full catalog size, including unenriched stubs. |
| `needs_review_count` | `games` where `enrichment_status = NEEDS_REVIEW`. |
| `pending_enrichment_count` | `games` where `enrichment_status = PENDING`. |
| `open_reports_count` | `COUNT(*)` on `reports` where `status = 'open'` — see [Reports](#reports) and `GET /admin/reports` for the full triage inbox. |

`session_count` and `total_seconds` intentionally differ on which statuses they count — the former counts every visible session ever logged (live `ONGOING` and unresolved `ERROR` included), the latter sums only completed playtime. This is deliberate, not a bug.

## Stats

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/v1/stats/summary` | User-selectable window analytical view — `?days=N` (0–365, default 7; **`0` = all-time**). Returns `total_seconds`, full `per_game` breakdown, and `pending_errors`, plus insight fields: `avg_session_seconds` and `longest_session_seconds`/`longest_session_game_id`/`longest_session_game_name` (mean/max over COMPLETED sessions in the window; `0`/`null` when none), `previous_total_seconds` (COMPLETED total over the immediately preceding window of equal length — client computes the % delta), and `new_games_count` (games whose first-ever visible session falls inside the window). In all-time mode (`days=0`) `window_start` is `null` and `previous_total_seconds` is `0` (no preceding period). Reused by the weekly Celery report so push content matches the screen. Also reachable via the [bot service credential](#bot-service-credential-internal). |
| `GET` | `/api/v1/stats/dashboard` | Polling tile endpoint — `total_seconds_today` (wall-clock midnight in `users.timezone`) + `total_seconds_7d` + `total_seconds_30d`, the active `ONGOING` session brief (with `game_id` + `cover_image_url` for direct render), and `pending_errors`. No per-game breakdown. Designed for 30s polling on the Dashboard tab. The "Recents" list is fetched separately via `GET /api/v1/sessions?status=COMPLETED&status=ERROR`, which uses the default `library_only=true` filter, so ignored games and unaccepted `NEEDS_REVIEW` stubs stay out of that list. `pending_errors` on this payload is not part of that filter. |
| `GET` | `/api/v1/stats/heatmap` | 7×24 grid of seconds played, bucketed by day-of-week × hour in `users.timezone`. `?days=N` (0–365, default 90; **`0` = all-time**). Always returns 168 cells (zero-filled). Each session's seconds are split across every cell its local interval spans — a 23:00→02:00 session contributes 1h each to the 23:00, 00:00 and 01:00 cells (the latter two rolling onto the next day-of-week). Includes `ONGOING` sessions. |
| `GET` | `/api/v1/stats/streak` | `current_streak` and `longest_streak` (days). A play day is any session whose `start_time` falls on that local calendar date. `current_streak` survives a one-day grace if today is empty but yesterday played. |
| `GET` | `/api/v1/stats/trend` | Adaptive playtime trend — `?days=N` (0–365, default 7; **`0` = all-time**). Bucket size is derived from the window and returned as `granularity` (`"day"`/`"week"`/`"month"`): `days ≤ 30` → day, `≤ 120` → week, else (and all-time) → month. `buckets` is contiguous and zero-filled, oldest first; each `bucket_start` is the day itself (daily), the Monday (weekly), or the 1st (monthly) in `users.timezone`. All-time spans from the user's earliest session's bucket to the current one. **`COMPLETED` only** (matches `/summary` totals); each session's seconds are split across every calendar bucket it spans — a session crossing midnight / a month boundary contributes to both. |
| `GET` | `/api/v1/stats/genres` | Total seconds aggregated by genre tag (from `games.genres`). Sorted desc. **Sums can exceed total playtime** — multi-genre games count toward each tag. This is "tag exposure," not a partition. `?days=N` (0–365) restricts to a rolling window of the last N days; **`0` or omit = all-time**. |
| `GET` | `/api/v1/stats/themes` | Same shape as `/genres`, over `games.themes`. Same caveat. `?days=N` (0–365; `0` or omit = all-time). |
| `GET` | `/api/v1/stats/companies` | Top developers or publishers by total seconds played. `?role=developer\|publisher` (required), `?limit=N` (1–50, default 10). Returns `name`, `total_seconds`, `game_count`. Tie-break: name asc. `?days=N` (0–365; `0` or omit = all-time). |
| `GET` | `/api/v1/stats/release-years` | Total seconds bucketed by decade of `games.first_release_date` (e.g. `"2010s"`). Games with NULL release date are excluded. Sorted asc. `?days=N` (0–365; `0` or omit = all-time). |

**`days` convention.** `days=0` means **all-time** on every stats endpoint that accepts `days`. The four tag endpoints (`/genres`, `/themes`, `/companies`, `/release-years`) additionally treat an *omitted* `days` as all-time — there `days` is a narrowing filter on an aggregate that is all-time by default. `/summary` and `/heatmap` are different: `days` is the window itself, so omitting it falls back to their bounded default (7 / 90 days), and all-time must be requested explicitly with `days=0`. Net: **`days=0` is the universal all-time signal; never rely on omission for all-time on `/summary` or `/heatmap`.**

All stats endpoints exclude soft-deleted sessions, `ERROR` sessions, `is_flicker=true` sessions, and `is_ignored` games. `/stats/summary`, `/stats/dashboard`, and `/stats/trend` totals count only `COMPLETED` sessions (`duration_seconds`); dashboard also returns the active `ONGOING` session separately. Time-based and tag endpoints (`/heatmap`, `/streak`, `/genres`, `/themes`, `/companies`, `/release-years`) include `ONGOING` sessions using `now() - start_time` for duration. `GET /games/{id}/stats` follows the same exclusions and ONGOING-live convention, except it does not apply `is_ignored` — the caller navigated to the game by id rather than through a list view, so the real numbers are always returned.

## Voice

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/v1/voice/transcribe` | Multipart audio upload (m4a/wav/mp3/ogg/webm). The container sent to Whisper is taken from the file bytes, not the client filename. An ISO-BMFF image (`heic`, `avif`, `mif1`, including as a compatible brand) is `422` and does not spend quota. See pipeline below. Unknown fields come back as `null`. The user always confirms before saving — this endpoint only suggests values. After transcription, the frontend typically calls `GET /games/resolve?name=` to map the spoken game name to a library entry. `503` if `OPENAI_API_KEY` or `GCP_PROJECT` is unset. `429` when the per-user quota is exhausted — see below. |

### Transcribe pipeline

```
audio upload
  → OpenAI Whisper (verbose_json — transcript + detected language)
  → build context blocks (app/services/voice_context.py):
      • datetime anchor in users.timezone ("wczoraj", "an hour ago", "just finished" → concrete times)
      • top library candidates via rapidfuzz.partial_ratio over the user's game history
      • Whisper language hint
  → Gemini Flash via Vertex AI (structured output, response_schema)
  → {game, date, start_time, end_time, duration_minutes, raw_transcript}
```

### Quota

This is the only endpoint that spends money per call (Whisper + Gemini), so it carries a
per-user quota — **8 per hour and 40 per day**. Both windows are keyed on the user, not on
the bearer token: issuing a new token by logging in again, or holding several valid tokens
at once, grants no additional transcriptions. Over quota returns `429` with
`detail: "Voice quota exceeded"` and a `Retry-After` header in seconds.

The two windows are enforced differently, on purpose:

All per-user hourly quotas share one implementation (`app/core/rate_limit.py`,
Redis key `quota:{bucket}:{user_id}:h`), so re-logging in or holding several valid tokens
never grants extra budget on any of them. Voice adds a DB-backed daily cap on top:

| Window | Source | Counts | Notes |
|---|---|---|---|
| 40/day | `voice_usage` rows (indexed on `user_id`, `created_at`) | Paid calls | Survives a Redis restart. `Retry-After` = when the oldest counted call leaves the 24h window. |
| 8/hour | Redis counter `quota:voice:{user_id}:h` | Attempts | Bounds a loop of calls that never reach Whisper and so write no `voice_usage` row. `Retry-After` = key TTL. |

A `voice_usage` row is written as soon as Whisper returns — before the Gemini parse — so a
call that fails at the parse step (`502`) still counts against the daily cap. It cost real
Whisper money, and counting it only on full success would let a Gemini outage hand out far
more paid calls per day than the cap allows. Those rows carry `game_resolved=false` and
`fields_extracted=0`.

The daily cap is checked first and does not consume hourly budget, since a request it
blocks spends nothing. Requests rejected before the paid work (`400` empty upload, `422`
non-audio, `503` unconfigured) and Whisper failures themselves cost no quota. If Redis is
unavailable the hourly check fails open so voice stays usable; the DB-backed daily cap
still binds. Because the `voice_usage` insert is best-effort (it must never fail a request
the user already paid for), the daily count is a floor rather than an exact ledger.

Gemini uses `response_mime_type="application/json"` + `response_schema` — no markdown-fence stripping. A body that is not that object, or a known field of the wrong type, is the same `502` `Parsing failed.` A boolean `duration_minutes` is not coerced to `1`. Invalid `users.timezone` values fall back to `DEFAULT_TIMEZONE` (env, default `Europe/Warsaw`) with a warning log; users still at the DB default `UTC` also use `DEFAULT_TIMEZONE` for the voice datetime anchor.

## Preferences

| Method | Path | Description |
|---|---|---|
| `PUT` | `/api/v1/user/preferences/{game_id}` | Upsert a per-user preference (`is_ignored`, optional `is_accepted`, `custom_tag`). `is_accepted` only valid on `NEEDS_REVIEW` games — set `true` to accept an unrecognized stub into the main library. Ignored games disappear from `/stats/*` and the main `/games` list; sessions are preserved. |
| `DELETE` | `/api/v1/user/preferences/{game_id}` | Remove the preference row entirely (game returns to default visibility). |

## Notifications

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/v1/notifications/register-token` | Upsert an FCM device token for the current user. `ON CONFLICT (fcm_token)` reassigns the token if the same device logs in as a different user. |
| `DELETE` | `/api/v1/notifications/register-token` | Unregister an FCM token. Idempotent — silent OK if the token isn't on file. |

## Reports

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/v1/reports` | Store an in-app feedback report. Body: `{"message": "<string, 1–4000 chars>", "context": {"screen": "<string>", "platform": "<string>", "osVersion": "<string\|int>", "appVersion": "<string>"}}` — `message` is trimmed server-side and rejected (`422`) if blank after trimming or over 4000 chars; `context` is rejected (`422`) if any field is missing. Returns `201` `{"id": <int>, "created_at": <datetime>}`. New reports start in `open` status. No self-service list/read endpoint — see [Admin](#admin) → `GET /admin/reports` / `PATCH /admin/reports/{id}` for the triage inbox. |

## Health

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Plain liveness probe (no auth, no Redis hit). Returns `{"status": "ok"}`. Use this for container/orchestrator health checks. |
| `GET` | `/api/v1/health` | Rich status payload — version metadata, bot liveness, and the public `grace_days` product config. No auth. Safe to poll. Fails-soft on Redis loss (returns `bot.status: "unknown"` instead of erroring). |

`GET /api/v1/health` response shape:

```json
{
  "status": "ok",
  "version": "v1.4.2",
  "commit_sha": "a3f9c1",
  "build_time": "2026-05-01T12:34:56Z",
  "api": { "uptime_seconds": 4821 },
  "bot": {
    "status": "online",
    "uptime_seconds": 84213,
    "last_heartbeat_seconds_ago": 12
  },
  "grace_days": 7
}
```

`grace_days` is the account-deletion grace period (`ACCOUNT_DELETION_GRACE_DAYS`) — public product config rather than liveness, carried here because a logged-out client needs the number before any deletion exists and with no token to authenticate. An account already scheduled for deletion should use the `grace_days` on its own deletion payloads instead, which reports the window that account was actually scheduled under — see [Profile](#profile).

`bot.status` is `"online"` when Redis has a heartbeat key written within the last 90s, `"offline"` if the key is absent or stale, `"unknown"` if Redis is unreachable. `bot.uptime_seconds` is `now - bot:started_at` only while that heartbeat is fresh. A missing or stale heartbeat reports `uptime_seconds: null`, because `bot:started_at` has no TTL and would otherwise keep climbing after the process died. The bot writes `bot:started_at` on `on_ready` and refreshes `bot:heartbeat` every 30s with a 90s TTL. Version fields come from Docker build args (`GIT_SHA`, `BUILD_TIME`, `APP_VERSION`) — `"dev"` / `"unknown"` for local builds without those set.

## Static

`/covers/*` is a static-file mount (not an API endpoint) backed by the `covers` Docker volume, serving files written by `PUT /api/v1/admin/games/{id}/cover` (see Admin). `cover_image_url` values under this mount are relative (`/covers/{id}.{extension}`) — resolve against the API base URL, not against `/api/v1/`.
