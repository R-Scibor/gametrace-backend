# Discord Bot

The bot is the only writer of `source=BOT` sessions. It runs as the `bot` service in `docker-compose.yml` and shares the database with the API.

Source: `app/bot/main.py`, `app/bot/commands.py`, `app/bot/presence_tracker.py`, `app/bot/activity.py`, `app/bot/session_manager.py`, `app/bot/self_healing.py`.

## What it does

- Listens for Discord rich-presence updates (`on_presence_update`) on every guild it's in.
- Translates "user started / stopped / switched games" into `game_sessions` rows.
- On restart, reconciles every `ONGOING` session against current presence, and opens a session for registered players who are already in game with no `ONGOING` row (Self-Healing).
- Exposes `/register`, `/login`, and `/logout` slash commands for user onboarding and session management, plus `/stats`, `/recent`, and `/help` for read-only lookups, and an admin-only `/panel` that posts a button-driven onboarding panel (see [Onboarding panel](#onboarding-panel)) for channels where slash commands are unreachable. Until a user exists in the `users` table (via `/register`, `/login`, or the panel), the bot ignores their presence entirely.
- The read commands (`/stats`, `/recent`) never query Postgres directly for session/game data — they call the FastAPI service over HTTP (`app/bot/api_client.py`), so visibility rules (`library_only`, `is_ignored`, unaccepted `NEEDS_REVIEW`) stay defined in exactly one place, the API layer, instead of being reimplemented against the bot's own DB session.

## Intents and prerequisites

Required Discord intents (set in `app/bot/main.py` before client init):

- `presences` — needed to receive `on_presence_update`.
- `members` — needed for guild member lookups during Self-Healing.

Both are **privileged** and must be explicitly enabled in the Discord Developer Portal under *Bot → Privileged Gateway Intents*. Without them, `discord.py` will fail to connect.

The OAuth2 invite URL must include both `bot` and `applications.commands` scopes — the latter is required for slash commands to register. If the bot was invited without `applications.commands`, re-invite it (this does not remove it from existing servers).

## Slash commands

Seven commands total: `/register`, `/login`, `/logout` for onboarding and session management, plus `/stats`, `/recent`, `/help` for read-only lookups, and `/panel` (admin-only) to post the onboarding panel. All of them reply ephemerally (only the invoking user sees the reply), and all except `/panel` read `discord_id` and `username` from the interaction context (no user input — Discord supplies them). `/panel` is the one command that also posts a **public** message to the channel — the panel itself — alongside its ephemeral acknowledgement. Command logic lives in `app/bot/commands.py`; user-facing copy is isolated in `app/bot/replies.py` so tone/wording can be reviewed in one place independent of the calling code.

### `/register`

Upserts a `users` row (new users get `settings.default_timezone`, not the `UTC` model default):

- New user → INSERT, reply includes a short onboarding blurb about what GameTrace does (and a link to the web app, if `GAMETRACE_WEB_URL` is set).
- Existing user → sync the `username` field in case the user renamed on Discord; terse reply: "Już jesteś zarejestrowany."
- Existing user **scheduled for deletion** → the `users` row still exists (deletion is a grace-period sweep, not immediate), so the plain "already registered" reply would be actively misleading. Instead the reply states the account is scheduled for deletion and the purge date, and directs the user to log into the app **and then** cancel the deletion in settings — two explicit steps, never "already registered". Logging in alone does not cancel anything (see [`/profile/me/deletion`](api.md)).

Use this when a user wants to be tracked by the bot without logging into the mobile app yet.

### `/login`

Upserts the `users` row (same as `/register`, including the `default_timezone` on first creation), then issues a one-time login code stored in Redis (`LINK_CODE_SECRET` must be set):

- **6-digit code** — cryptographically random, displayed as `XXX XXX` (e.g. `482 193`).
- **5-minute TTL** — expires automatically after 300 seconds.
- **Single-use** — redeemed via `POST /api/v1/auth/link`; the code is deleted on successful redemption.
- **Re-run invalidates** — issuing a new `/login` deletes any previous pending code for that user.

Reply: `Twój kod logowania: **XXX XXX**. Wpisz go w aplikacji w ciągu 5 minut.` — first-time users (this call created the `users` row) get the same onboarding blurb as `/register` prepended before the code; returning users get just the terse code line. If `LINK_CODE_SECRET` is unset, reply: `Kody logowania nie są skonfigurowane.`

After running `/login`, the user enters the code in the mobile app to obtain a bearer token.

### `/logout`

Revokes **all** active app sessions for the user:

1. Deletes every `user_auth_tokens` row for the user's `discord_id`.
2. Discards any pending link code in Redis.

Reply: `Wylogowano. Unieważniono N tokenów logowania w aplikacji.` (or `Nie jesteś zarejestrowany.` if the user has no `users` row).

### `/stats`

Reports the caller's last 7 days, mirroring `GET /stats/summary?days=7`: total playtime, top 3 games, count of sessions needing a fix (`pending_errors`), and count of games awaiting review (`GET /games?status=NEEDS_REVIEW`).

- Unregistered caller → `NOT_REGISTERED` reply ("Nie jesteś zarejestrowany..."), no API call made.
- Registered but nothing played in the window → an encouraging "still watching, come back after you play" reply, not a bare empty state.
- Account scheduled for deletion → see [pending-deletion 403 handling](#read-commands-defer-degradation-and-access-path) below.
- Read-only — never creates a `users` row (unlike `/register`/`/login`).

### `/recent`

Reports the caller's last 5 non-ongoing sessions (`GET /sessions?status=COMPLETED&status=ERROR&library_only=true&limit=5`), each rendered with the game name, local start time (caller's `users.timezone`, resolved as described under [Timezone resolution](#timezone-resolution-in-recent) below), and duration (or "błąd, brak czasu trwania" for `ERROR` rows).

- Unregistered caller → `NOT_REGISTERED` reply, no API call made.
- Registered but no history yet → an encouraging empty-state reply, same bar as `/stats`.
- Account scheduled for deletion → see [pending-deletion 403 handling](#read-commands-defer-degradation-and-access-path) below.
- Requests `library_only=true`, so sessions on ignored games or unaccepted `NEEDS_REVIEW` stubs are excluded, matching what the Dashboard "Recents" tile shows.
- Read-only — never creates a `users` row.

### `/help`

Static orientation copy — no HTTP call, no DB lookup, no defer. Explains what GameTrace does for someone who noticed the bot and has no idea why it's there; it does not enumerate the other commands (Discord's own slash-command picker already does that with each command's description). Appends a link to the web app when `GAMETRACE_WEB_URL` is configured.

### `/panel` (admin)

Posts the onboarding panel (see [Onboarding panel](#onboarding-panel) below) as a **public** message in the channel it's invoked in — the one non-ephemeral message in the whole feature. Gated on Discord's own `manage_guild` permission (`app_commands.checks.has_permissions(manage_guild=True)`), not GameTrace's `is_admin` — who may post a message into a channel is a Discord-server question, not app RBAC, so there is no database lookup.

- Success → the panel is posted publicly, then the command acknowledges with an ephemeral confirmation so the admin isn't left guessing.
- Bot lacks **Send Messages** in the channel → the `send()` call raises `discord.Forbidden`, caught and replied to the admin ephemerally, naming the missing permission. Without this, a locked channel where the bot also can't post fails silently.
- Caller lacks `manage_guild` → Discord raises `app_commands.MissingPermissions` before the command body runs; a `@panel_command.error` handler replies with a clean ephemeral refusal instead of leaving a traceback in the logs.

### Read commands: defer, degradation, and access path

`/stats` and `/recent` call `interaction.response.defer(ephemeral=True)` before any I/O — a cold container's DB lookup plus the HTTP round-trip to the API can exceed Discord's ~3-second ack deadline, which would otherwise surface as a false "this interaction failed" to the user. `/help` does neither DB lookup nor defer since it has no I/O to wait on.

Both read commands call the API via `app/bot/api_client.py` using the [bot service credential](api.md#bot-service-credential-internal) (`X-Bot-Service-Secret` + `X-Discord-Id`), authenticated server-side by `get_bot_user`/`get_current_or_bot_user`. If the API is unreachable, times out (5s), or returns a non-2xx/non-JSON response, the command catches `BotApiError` and replies with a friendly Polish failure message (`Nie udało się pobrać statystyk...` / `Nie udało się pobrać ostatnich sesji...`) instead of raising. **This failure mode is isolated to the two read commands** — presence recording (`on_presence_update`) talks to Postgres directly and is completely unaffected by the API being down.

**Pending-deletion 403 is a distinct case, not a generic failure.** `get_bot_user` 403s an account scheduled for deletion with a structured body (`{"detail": {"detail": "Account scheduled for deletion", "purge_at": ..., "days_left": ...}}` — see [`/profile/me/deletion`](api.md)). `api_client._get` recognises this exact shape and raises `PendingDeletionError` (a `BotApiError` subclass) instead of the generic error; `stats_command`/`recent_command` catch it *before* the generic `except BotApiError` and reply with copy naming the purge date and directing the user to log into the app and cancel the deletion there explicitly, instead of the opaque "couldn't fetch" message. A 403 that doesn't match the marker shape (e.g. a genuine authorization failure) falls through to the generic `BotApiError` path unchanged — the distinction is made on body content, not status code alone.

### Timezone resolution in `/recent`

`/recent` resolves the caller's local time with a plain `ZoneInfo(user.timezone)` lookup, falling back to UTC when the value is missing or not a recognised IANA zone (`app/bot/replies.py::_resolve_tz`). This is a **different** rule from the voice pipeline's `resolve_timezone` (`app/services/voice_context.py`), which additionally treats the literal string `"UTC"` as "unset" and substitutes `DEFAULT_TIMEZONE` in that case. `/recent` has no reason to make that substitution — a user whose `users.timezone` is genuinely `"UTC"` should see times in UTC, not silently remapped to the server's default zone. Two distinct timezone-resolution semantics exist in the codebase by design; don't assume they match when touching either one.

## Onboarding panel

`app/bot/panel.py`. Discord requires the **Send Messages** permission to invoke a slash command, so a read-only announcement channel (`@everyone` denied Send Messages) can never offer `/login` or `/register` there. Buttons carry no such requirement, so this module reimplements the entry path — register, get a login code, check stats, view recent sessions, log out — as Components V2 buttons on a persistent message that `/panel` posts.

### Who posts it, and what happens

An admin runs `/panel` in the target channel (see [`/panel` (admin)](#panel-admin) above). This posts one **public** `PanelView` message — a title, body, and three buttons — the only non-ephemeral message anywhere in the feature. Everything a clicker sees after that is ephemeral, exactly like the slash-command replies.

Re-running `/panel` posts an **additional** panel; it does not replace or invalidate the previous one. Every panel's buttons share the same `custom_id`s and dispatch through the same registered views, so old panels keep working — a stale copy left behind after a re-run is cosmetic clutter to delete manually, never a broken button.

### Button map

| Button | Where | Does |
|---|---|---|
| `▶ START` | `PanelView` (public panel) | Looks up the clicker in `users` (read-only). No account → opens the English `NewUserView` disclosure, ephemeral. Existing account → opens the `MemberView` menu in `users.language` (`pl`, otherwise English), ephemeral. |
| `🇵🇱 Co to jest?` (`gt:panel:help`) | `PanelView` (public panel) | Polish orientation screen (`replies.panel_info_pl()`), ephemeral. No I/O. Kept on `gt:panel:help` deliberately — panels already posted to the live server carry a button with that exact `custom_id`, so keeping the id (rather than minting a new one for the Polish screen) means those existing panels keep working after this deploy. |
| `🇬🇧 What is it?` (`gt:panel:help:en`) | `PanelView` (public panel) | English mirror (`replies.panel_info_en()`), ephemeral. No I/O. New `custom_id` — only this button is new. |
| `✓ I agree and create my account` (`gt:new:accept:en`) | `NewUserView` | Creates the account with `language='en'`, then edits that message into the member menu. |
| `🇵🇱 Polski` (`gt:new:lang:pl`) | `NewUserView` | Edits the same message into `NewUserPolishView`. No database write. |
| `✓ Akceptuję i zakładam konto` (`gt:new:accept`) | `NewUserPolishView` | Creates the account with `language='pl'`, then edits that message into the member menu. This id is the one an already-open Polish disclosure has. |
| `🇬🇧 English` (`gt:new:lang:en`) | `NewUserPolishView` | Edits the same message back into `NewUserView`. No database write. |
| `🔑 Weź kod` / `🔑 Get a code` | `MemberView` | Same login-code facts as `/login`. The label follows the menu language. The id stays `gt:menu:code`. |
| `📊 Statystyki` / `📊 Stats` | `MemberView` | Same facts as `/stats`. Id `gt:menu:stats`. |
| `🕒 Ostatnie` / `🕒 Recent` | `MemberView` | Same facts as `/recent`. Id `gt:menu:recent`. |
| `🚪 Wyloguj` / `🚪 Log out` | `MemberView` | Same facts as `/logout`. Id `gt:menu:logout`. |

`/login` and the code button share a 30-second clock. Stats, recent, and logout each have a 5-second clock, shared with the matching slash command. A repeat press shows the remaining seconds and does not do the work. Eight of those second Discord calls may be in flight. The ninth gets the busy line. On an English menu that line is "Too many requests at once. Try again in a moment." Slash commands and the **▶ START** cap stay "Za dużo próśb naraz. Spróbuj ponownie za chwilę." A menu refusal edits the same private card. It does not open another message.

`PanelView`, `NewUserView`, `NewUserPolishView`, and `MemberView` each construct with no arguments and are registered once. The disclosure views carry their language in the button id. The member menu that gets sent is a separate `MemberView` built for that clicker's saved language. A later click reads `users.language` again for the card text. Button labels stay as they were on that message until the next **▶ START**.

### Persistence across restarts

`on_ready` registers every class in `panel.PERSISTENT_VIEWS` (`PanelView`, `NewUserView`, `NewUserPolishView`, `MemberView`) via `bot.add_view(cls())`, so their `custom_id`s keep dispatching after a bot restart without needing the original message. Because `on_ready` re-fires on every gateway reconnect (not just process start), registration is guarded by a module-level flag in `app/bot/main.py` — the same pattern `_heartbeat_loop.is_running()` uses to guard the heartbeat loop — so repeated reconnects don't re-register the same views.

**One owner per `custom_id`.** discord.py dispatches persistent components by `(component_type, custom_id)` in a single bucket, so if the same pair were ever registered on two views, the second registration would silently steal the first's callback. This is why `gt:menu:*` lives on `MemberView` alone — the accept path reaches it by editing the disclosure message into a `MemberView`, never by duplicating the button onto `NewUserView` or `NewUserPolishView`.

### Setting up a locked onboarding channel

This is the scenario the panel exists for: a channel where new members land, `@everyone` has **Send Messages** denied (so it stays clutter-free and slash commands are unreachable), and the panel is the only way in.

Required permissions in that channel:

- **The bot** needs **View Channel** and **Send Messages** — explicitly, since a channel-level or role-level deny for `@everyone` does not automatically extend to the bot's own role. Give the bot's role (or a channel-specific permission overwrite for the bot) both, even though `@everyone` has Send Messages off.
- **The invoking admin** needs the `manage_guild` (Manage Server) permission to run `/panel` at all — enforced by Discord itself, not looked up in GameTrace's `users.is_admin`.
- **Embed Links is not required.** Components V2 layouts are not embeds; nothing in this feature uses the embed system.

## Presence tracking

`on_presence_update` fires whenever any cached member changes activity across any mutual guild. Before calling `reconcile_user`, `app/bot/presence_tracker.py` deduplicates per-guild fan-out and stabilizes multi-activity sets under the per-user in-process lock (`app/bot/session_lock.py`, acquired before opening a DB session). Once a transition reaches `reconcile_user`, the handler does:

1. **Filter:** ignore bots and non-playing updates (empty before and after playing lists). When an unseeded same-set update carries a usable `application_id` on the first activity, store it on that name's alias if null and return without allocating a per-user lock.
2. **Gate:** look up the user in `users` via `get_user_if_tracked`. If they haven't run `/register` or `/login`, return — the bot is "blind" to non-registered users. Accounts scheduled for deletion (`purge_at IS NOT NULL`) are treated the same way — `get_user_if_tracked` returns `None` for them, so presence writes stop the instant a deletion is scheduled.
3. **Resolve game:** for an active game name, find or create a `games` row via `game_aliases.discord_process_name`. New games are inserted as a stub (just the process name) and queued for async enrichment via Celery.
4. **Apply transition** to the user's current `ONGOING` session (if any):

| `before` activity | `after` activity | Action |
|---|---|---|
| game | none | No open row: no-op. Open row's `game_id` matches the before alias: `complete_session`. Open row exists and does not match: `ERROR`, `end_time` stays null, note `Presence: open session did not match activity {before!r}.` |
| none | game | Open row is already that alias's `game_id`: leave it. Otherwise `ERROR` a different open row with the presence note naming the after string, then `start_or_resume_session`. |
| game A | game B, same `game_id` | Open row is that game: no-op. No open row: `start_or_resume_session` for that game. |
| game A | game B, different `game_id` | Open row matches A: `complete_session`, then `start_or_resume_session` for B. Open row exists and does not match A: `ERROR` with the presence note naming A, then start B. No open row: start B and do not call `error_session`. |
| same string | same string | Note the application id when the column is null. No session write. No enrich queue. |

Only one `ONGOING` session per user is allowed at a time — this is invariant the handler relies on.

### Multi-guild deduplication and multi-activity stack

- **Per-guild deduplication:** Discord dispatches `PRESENCE_UPDATE` once per mutual guild. Under `user_session_lock`, the first guild to deliver a transition reconciles with Postgres and updates the user's in-process `UserPresenceState`. Subsequent in-order guild copies see `after_names == tracked_names` and return with zero DB queries (so direct `A → B` switches never stamp the new `B` row `ERROR` or overwrite a stitch-resumed session). Lagging unchanged-set ticks (`before_names == after_names` on a seeded user) are also dropped with no DB writes.
- **Multi-activity recency stack:** `playing_activities` (`app/bot/activity.py`) extracts all playing activities in Discord order (first-seen wins per exact name) along with `created_at`. The tracker maintains a recency-ordered stack (`active: tuple[str, ...]`, sorted by `created_at` ascending on a cold seed or multi-add, falling back to index-0 only when `created_at` is absent). Reordering `member.activities` or closing an untracked background activity leaves the tracked session untouched; launching a new activity promotes it; closing the tracked activity falls back to the previous activity in the stack (e.g., exiting a modpack Rich Presence keeps the underlying game unbroken when both share `game_id`, or starts the remaining background app at `now`).
- **Lifecycle invalidation:** `on_ready` synchronously calls `reset_presence_tracker()` before any `await` and increments a monotonic generation counter so stale pre-reconnect state is discarded and in-flight pre-reset tasks cannot write back old state. `on_member_remove` and `on_guild_remove` check `is_visible` inside `user_session_lock` (including locked-but-unseeded users via `is_user_locked` / `locked_user_ids`) and clear tracker state when no remaining guild sees the user. On any exception inside `reconcile_user`, the user's tracker entry is cleared.

### Session start time

`start_session` takes an optional `started_at`, Discord's `timestamps.start` for the playing activity (`playing_started_at` in `app/bot/activity.py`). `usable_start` keeps it when it is not in the future and falls back to the current time otherwise. A naive value is read as UTC. There is no age limit: if Discord says the game has been running for 36 hours, the session starts 36 hours ago. If the earlier start would overlap another session (`excl_game_sessions_no_overlap`), the insert is retried once at the current time.

Which paths pass it:

- Live event with no `before` activity (first sighting, e.g. a user who joins the server mid-game): the activity start.
- Live switch from game A to game B: the current time. Rich Presence games can reset their start per match, so the start of B would not mean when B was launched.
- Self-Healing, both the switch path and the missed-session path below: the activity start.

### Flicker suppression and stitch-resume

Discord rich-presence is occasionally flaky: a single continuous play session can fragment into multiple short `ONGOING → COMPLETED` transitions if presence drops for a few seconds. The bot handles this in real time — no extra process, no background scan.

**Suppress at close:** when `complete_session` finishes, if the session is `source=BOT` and `duration_seconds < SESSION_SHORT_FLICKER_SECONDS` (default 180s), the row is flagged `is_flicker=true`. The session is kept in the database (history preserved) but excluded at every SELECT layer — it is invisible to the API, stats, games list, voice context candidates, and overlap validation. `source=MANUAL` sessions are never auto-flagged, regardless of duration.

**Stitch on resume:** when `start_session` would create a new row for game G, the bot first looks back for the most recent `source=BOT, status=COMPLETED` session for that game. If its `end_time` is within `SESSION_STITCH_WINDOW_SECONDS` (default 180s), the bot reopens that row instead of inserting a new one: `status → ONGOING`, `end_time → NULL`, `duration_seconds → NULL`, `is_flicker → false`. The session continues seamlessly; when it finally closes, `duration_seconds` spans the entire range including the dropout gap.

**Config invariant:** `SESSION_FLICKER_GC_MARGIN_SECONDS` (default 86400s) must exceed `SESSION_STITCH_WINDOW_SECONDS` at startup. This is enforced at boot and guarantees the daily GC task (`tasks.purge_flicker_sessions`) never removes a row that could still be a stitch target.

**Repeat start of the same game.** Discord sometimes redelivers a game-start presence update with an empty `before`, so the handler sees `none → game` while that same game is already `ONGOING`. The handler resolves the game first and, when it matches the live session, treats the event as a spurious repeat and leaves the session untouched — no ERROR, no new row. Without this guard the live session was errored and reopened, producing same-second same-game `ERROR` churn. Only a stale `ONGOING` for a *different* game is treated as an orphan and errored.

**Self-Healing is unaffected.** Self-Healing's ERROR path sets no clean `end_time` and never triggers the stitch check. ERROR sessions remain unaffected by flicker logic.

### Write-then-enrich

The bot writes session and stub-game rows immediately, regardless of any user preference (`is_ignored` filtering happens at the API layer, not the bot). It then fires a Celery task `enrich_game_{game_id}` to fetch metadata. The task id `enrich_game_{game_id}` is the Celery result key. It does not collapse duplicate messages. Enrichment failure never blocks session writes — the worst case is a `Game` row with `enrichment_status=PENDING` indefinitely, which is fine.

Game-name matching for enrichment is described in [game-matching.md](game-matching.md).

When the alias has an application id and the game's `external_api_id` is null, enrichment calls Discord's RPC endpoint for that id instead of searching by the presence name. One IGDB id is applied. No IGDB id and one Steam id is applied. Any other payload sets `NEEDS_REVIEW` unless the row is already `ENRICHED`. A row that already has `external_api_id` is left as it is. Clearing that column, then requeueing, is how an identified row is enriched again. A different application id on the same process name does not create a second game.

### What Discord's presence identifies

The bot stores the playing activity's `name`. A gateway `PRESENCE_UPDATE` can also carry `application_id`, `details`, `state`, `timestamps`, `assets`, `party`, `flags`, and button labels. It does not carry the executable path, an IGDB id, or a Steam id. Button URLs are not included. The profile link other people open is `https://discord.com/games/{application_id}`. That page is one profile: one title, one cover, one description. Discord's developer docs describe Rich Presence, which a game sends on purpose, and say automatic detection is a separate system. They do not publish the matcher. A staff reply on 12 January 2021 said a false match was fixed by making "path detection" more specific.

The client matches the running process against a catalog entry, then broadcasts that entry. One entry can list several executables and several store SKUs. The presence still has one `application_id`.

Lords of the Fallen is that case. Application `463425384893906944` is named "Lords of the Fallen" and its profile is the 2014 game. Both of these executables are on that entry:

- `lordsofthefallen.exe`
- `lords of the fallen/lotf2.exe`

The RPC payload for that id lists IGDB `4847` and `21593`, and Steam `265300` (2014) and `1501750` (2023). Playing either executable on 14 November 2026 opened `https://discord.com/games/463425384893906944`. The 2023 game was already reported as showing the 2014 icon the day after its release. `application_id` therefore repeats the game Discord displayed. It does not tell the two editions apart. A name alias already enriched to IGDB `21593` captures both launches, so the catalog row can be the 2023 game while Discord's profile is the 2014 game.

## Heartbeat and liveness

On `on_ready`, the bot writes `bot:started_at` to Redis (Unix timestamp). A background loop (`@tasks.loop(seconds=30)`) refreshes `bot:heartbeat` with the current timestamp and a 90s TTL.

`GET /api/v1/health` reads these keys to report `bot.status` (`online` / `offline` / `unknown`), `bot.uptime_seconds`, and `bot.last_heartbeat_seconds_ago`. If Redis is unreachable, health fails soft — `bot.status` becomes `"unknown"` instead of erroring. See [api.md](api.md#health).

**Docker Compose note:** the `bot` service does not declare `depends_on: redis` (unlike `api`). Redis usually wins the race on `docker compose up`, but if the bot starts before Redis is ready, the first `bot:started_at` write and a few heartbeat ticks may fail — the loops log a warning and retry every 30s. Until a heartbeat lands, `GET /api/v1/health` reports `bot.status: "offline"`. Session writes are unaffected (Postgres only).

## Self-Healing

`app/bot/self_healing.py`. The pass runs once per process, from `_startup_reconciliation_done` in `app/bot/main.py`, after the first successful `on_ready`. A raised pass leaves the flag false. A gateway reconnect does not run it. `_views_registered` is only the view-registration guard. Command sync, `bot:started_at`, and the heartbeat still run on every `on_ready`.

Bot downtime — restarts, deploys, container kills, network blips — leaves `ONGOING` rows in the database with no corresponding live presence event to close them. Self-Healing reconciles every such row. The order below is after the re-read inside the lock:

```
For each source=BOT, status=ONGOING, deleted_at IS NULL session:
  1. No user row, or purge_at is set → ERROR ("account scheduled for deletion").
     Do not start a session, including when the activity still matches.
  2. Member not in any guild → ERROR ("user not found in any guild after bot restart").
     This wins over the 12-hour check.
  3. The activity's alias resolves to the open game_id → keep ONGOING, including
     when the session is older than 12 hours. No note. No second row.
     Same game means that game_id, not games.primary_name. A second alias matches.
     The comparison is case-sensitive.
  4. The activity is set and does not resolve to the open game_id → ERROR with
     "switched from {primary_name} to {activity}", end_time stays null, then
     start_session for the new name at the activity's start. This path does not stitch. Age does not
     matter. primary_name is only the repair-screen label; a missing game row
     uses "unknown".
  5. Not playing, and NOW() - start_time > 12h → ERROR ("exceeded 12h threshold").
     No new row. Age is start_time.astimezone(UTC) against one clock taken at
     the start of the pass.
  6. Not playing, within 12h → ERROR ("no longer in-game").

Then, for every registered, non-bot guild member who is playing and had no
ONGOING row in the first pass (the demo account excluded):
  7. start_session at the activity's start (see Session start time). Live
     presence will not report the game again until it changes, so without this
     a game launched while the bot was down would never be recorded.
```

A row from the first pass that disappears before its lock is taken (for example the user closed it in the app) is not reopened. Only players who had no ONGOING row when the pass began get a new session. Inside `user_session_lock`, Self-Healing skips any user who already has tracker state in the current generation (reconciled live while `tree.sync()` or `_rebuild_membership()` was awaiting), merges playing activities across all mutual guilds, prefers any activity whose alias matches the open `ONGOING.game_id` (falling back to the latest `created_at` when none matches), and seeds the tracker (or clears it on exception).

Sessions transitioned to `ERROR` are surfaced to the user via the Dashboard banner (`pending_errors` in `/stats/dashboard` and `/stats/summary`). The user resolves them by either supplying an `end_time` (`PATCH /sessions/{id}` → `COMPLETED`) or discarding them (`DELETE /api/v1/sessions/{id}` → soft-deleted). PATCH is also bound by the 48h duration cap and the 5-minute future grace. A client that always sends `end_time=now` will 422 when `now - start_time > 48h`; trash the row instead.

The 12h ceiling is intentionally generous — it's a backstop for "user fell asleep / forgot to close the game / bot was down longer than expected", not a precision tool. Real sessions almost never reach it.

### Why this design

- **No graceful shutdown of `ONGOING` on bot stop.** A bot restart that closes sessions on the way down would split one continuous play session into two whenever the container redeploys — which it does often. Leaving ONGOING alone and reconciling on startup gives seamless continuation in the common case.
- **`notes` is system-owned.** Self-Healing writes the human-readable reason (`"switched from X to Y"`, `"no longer in-game"`, `"12h threshold"`) into `game_sessions.notes`. The frontend surfaces this read-only in the Napraw/Odrzuć flow so the user knows why a session needs attention.
- **`source=BOT` distinction.** Manual sessions (`source=MANUAL`) are written by the API, skip the state machine, and land directly as `COMPLETED`. Self-Healing only touches `source=BOT, status=ONGOING`.
- **Accounts scheduled for deletion never get a new `ONGOING` session.** Self-Healing never calls `get_user_if_tracked`, so it needs its own check. That check is first, for every startup row, including a matching activity: no user row, or `purge_at` set, marks the row `ERROR` ("account scheduled for deletion") and does not start a session. This closes a race the presence gate alone can't: a presence event already in flight when a deletion is scheduled can leave an `ONGOING` session behind, and a later bot restart would otherwise reopen it as a fresh session for an account queued for erasure.

## Failure modes worth knowing

| Failure | Behaviour |
|---|---|
| Discord rate-limits the bot | `discord.py` handles backoff internally; presence events queue up and replay |
| Database briefly unavailable | The handler raises and `discord.py` swallows it — the missed presence change is lost. Next restart's Self-Healing catches stuck `ONGOING` rows. |
| Celery / Redis down at session start | Enrichment task fails to enqueue; the session is still written. The session stays written; the game stays `PENDING` until the next event that commits a session for that game while it is still `PENDING`. A stop does not enqueue. A startup keep does not enqueue. `ENRICHED` and `NEEDS_REVIEW` are not enqueued. The task id is the Celery result key and does not collapse duplicates. A failed lookup leaves the enrichment status unchanged. |
| User leaves all guilds the bot is in | Their `ONGOING` session can no longer be reconciled; on next restart Self-Healing marks it `ERROR` with "user not found". |
| Discord rich-presence flicker | Handled by stitch-resume + flicker suppression (see above). Short BOT sessions are flagged `is_flicker=true` at close; if the same game resumes within `SESSION_STITCH_WINDOW_SECONDS`, the session is reopened and the flag is cleared. |
| `LINK_CODE_SECRET` unset | `/login` replies with an error message; `POST /auth/link` returns `503`. |
| API unreachable/timeout for `/stats` or `/recent` | The command replies with a friendly Polish failure message (see [Read commands: defer, degradation, and access path](#read-commands-defer-degradation-and-access-path)). Presence recording is unaffected — it never goes through the API. |
| `BOT_SERVICE_SECRET` unset | `/stats` and `/recent` still defer, call the API, and get back `401` from `get_bot_user` — surfaced to the user as the same generic failure message as any other `BotApiError`. |