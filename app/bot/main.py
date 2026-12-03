"""
Discord bot — Phase 2.

Requires PRESENCE_INTENT enabled in Discord Developer Portal.
Tracks game sessions for users who have logged into the app (exist in users table).
"""
import logging
import time
from collections.abc import Awaitable, Callable, Sequence

import discord
import structlog
from discord import app_commands
from discord.ext import tasks
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import layout, membership, replies
from app.bot.activity import PlayingActivity, playing_activities
from app.bot.interaction_guard import (
    Action,
    claim_cooldown,
    cooldown_remaining,
    release_followup,
    try_acquire_followup,
)
from app.bot.panel import PERSISTENT_VIEWS, PanelView
from app.bot.presence_tracker import (
    PresenceDecision,
    UserPresenceState,
    clear_presence_state,
    get_presence_state,
    match_ongoing_activity,
    presence_tracker_generation,
    reset_presence_tracker,
    resolve_transition,
    set_presence_state,
    state_from_activities,
    tracked_presence_user_ids,
)
from app.bot.session_lock import is_user_locked, locked_user_ids, user_session_lock
from app.bot.session_manager import get_user_if_tracked
from app.core.bot_heartbeat import (
    BOT_HEARTBEAT_KEY,
    BOT_STARTED_AT_KEY,
    HEARTBEAT_WINDOW_SECONDS,
)
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.logging import configure_logging, new_trace_id
from app.core.observability import init_sentry
from app.core.redis import get_redis
from app.services.game_aliases import note_application_id

logger = logging.getLogger(__name__)

# Periodic full rebuild of the bot-visibility snapshot (see _membership_rebuild_loop).
MEMBERSHIP_REBUILD_SECONDS = 300

@tasks.loop(seconds=30)
async def _heartbeat_loop() -> None:
    try:
        await get_redis().set(BOT_HEARTBEAT_KEY, int(time.time()), ex=HEARTBEAT_WINDOW_SECONDS)
    except Exception:
        logger.warning("Heartbeat write to Redis failed", exc_info=True)

intents = discord.Intents.default()
intents.presences = True
intents.members = True

bot = discord.Client(intents=intents)
tree = app_commands.CommandTree(bot)

# `on_ready` re-fires on every gateway reconnect, not just process start.
# Registering the same persistent views again on each reconnect would be
# harmless functionally (same custom_ids, same classes) but is still
# needless repeated work — guard it the same way `_heartbeat_loop.is_running()`
# guards the heartbeat loop below.
_views_registered = False
_startup_reconciliation_done = False
_startup_reconciliation_running = False


async def run_startup_reconciliation(db, guilds) -> None:
    """Run the startup pass once per process.

    A second call while the pass is still awaiting returns immediately.
    A raised scanner leaves the done flag false so the next ``on_ready`` retries.
    Command sync, ``bot:started_at``, and the heartbeat are not this function.
    """
    global _startup_reconciliation_done, _startup_reconciliation_running
    if _startup_reconciliation_done or _startup_reconciliation_running:
        return
    _startup_reconciliation_running = True
    from app.bot.self_healing import run_self_healing

    try:
        await run_self_healing(db, guilds)
    except Exception:
        raise
    else:
        _startup_reconciliation_done = True
    finally:
        _startup_reconciliation_running = False


@bot.event
async def on_ready():
    global _views_registered
    reset_presence_tracker()
    logger.info("Bot connected as %s", bot.user)
    await tree.sync()
    logger.info("Slash commands synced.")
    synced_guilds = 0
    for guild_id in settings.discord_guild_id_set:
        try:
            guild_obj = discord.Object(id=int(guild_id))
            tree.copy_global_to(guild=guild_obj)
            await tree.sync(guild=guild_obj)
            synced_guilds += 1
        except Exception:
            logger.warning("Guild command sync failed for guild_id=%s", guild_id, exc_info=True)
    logger.info("Slash commands synced to %d guild(s).", synced_guilds)
    if not _views_registered:
        for view_cls in PERSISTENT_VIEWS:
            bot.add_view(view_cls())
        _views_registered = True
        logger.info("Persistent panel views registered.")
    try:
        await get_redis().set(BOT_STARTED_AT_KEY, int(time.time()))
    except Exception:
        logger.warning("Failed to write bot:started_at to Redis", exc_info=True)
    if not _heartbeat_loop.is_running():
        _heartbeat_loop.start()
    # Every on_ready (reconnects included): events may have been missed while
    # disconnected, and started_at was just bumped, so the old snapshot is
    # untrusted until this rebuild stamps a newer synced_at.
    await _rebuild_membership()
    if not _membership_rebuild_loop.is_running():
        _membership_rebuild_loop.start()
    async with AsyncSessionLocal() as db:
        await run_startup_reconciliation(db, bot.guilds)


@tasks.loop(seconds=MEMBERSHIP_REBUILD_SECONDS)
async def _membership_rebuild_loop() -> None:
    # Safety net: retries a failed on_ready rebuild, picks up users created
    # by the API (Discord OAuth login never reaches the bot), and repairs any
    # missed member event. Skips while the gateway is not ready.
    if bot.is_ready():
        await _rebuild_membership()


async def _rebuild_membership() -> None:
    try:
        async with AsyncSessionLocal() as db:
            await membership.rebuild_snapshot(db, get_redis(), bot.guilds)
    except Exception:
        logger.warning("Bot membership snapshot rebuild failed", exc_info=True)


@bot.event
async def on_member_join(member: discord.Member):
    async with AsyncSessionLocal() as db:
        await membership.on_member_join(db, get_redis(), member)


@bot.event
async def on_member_remove(member: discord.Member):
    uid = str(member.id)
    if get_presence_state(uid) is not None or is_user_locked(uid):
        async with user_session_lock(None, uid):
            if not membership.is_visible(bot.guilds, uid, exclude_guild_id=member.guild.id):
                clear_presence_state(uid)
    await membership.on_member_remove(get_redis(), bot.guilds, member)


@bot.event
async def on_guild_join(guild: discord.Guild):
    # Guilds joined at runtime are not always chunked; see membership.on_guild_join.
    await membership.on_guild_join(guild, _rebuild_membership)


@bot.event
async def on_guild_remove(guild: discord.Guild):
    # bot.guilds no longer contains the guild here (exclude_guild_id is defensive).
    candidates = set(tracked_presence_user_ids()) | set(locked_user_ids())
    for uid in candidates:
        async with user_session_lock(None, uid):
            if not membership.is_visible(bot.guilds, uid, exclude_guild_id=guild.id):
                clear_presence_state(uid)
    await _rebuild_membership()


@tree.command(name="register", description="Zarejestruj się w GameTrace")
async def register_command(interaction: discord.Interaction) -> None:
    discord_id = str(interaction.user.id)
    username = interaction.user.name

    async with AsyncSessionLocal() as db:
        from app.bot.commands import register_user

        msg = await register_user(db, discord_id, username)
    await membership.refresh_user(get_redis(), bot, discord_id)

    await interaction.response.send_message(
        view=layout.reply_view("Rejestracja", msg, layout.accent_for(msg)), ephemeral=True
    )


async def _refuse_slash(interaction: discord.Interaction, title: str, body: str) -> None:
    await interaction.response.send_message(view=layout.reply_view(title, body), ephemeral=True)


async def _guarded_slash(
    interaction: discord.Interaction,
    *,
    action: Action,
    title: str,
    capped: bool,
    wait: Callable[[int], str],
    success: Callable[[str], Awaitable[None]],
) -> None:
    """Cooldown, then ``success``. ``capped`` is false for /login and /logout.

    Those two share a clock with the matching menu button but must not take a
    follow-up slot. A refusal sends its own message and does not call ``success``.
    """
    discord_id = str(interaction.user.id)
    redis = get_redis()
    remaining = await cooldown_remaining(redis, discord_id, action)
    if remaining is not None:
        await _refuse_slash(interaction, title, wait(remaining))
        return
    acquired = False
    if capped:
        if not try_acquire_followup():
            await _refuse_slash(interaction, title, replies.followup_busy())
            return
        acquired = True
    try:
        lost = await claim_cooldown(redis, discord_id, action)
        if lost is not None:
            if acquired:
                release_followup()
                acquired = False
            await _refuse_slash(interaction, title, wait(lost))
            return
        await success(discord_id)
    finally:
        if acquired:
            release_followup()
            acquired = False


@tree.command(name="login", description="Uzyskaj kod logowania do aplikacji GameTrace")
async def login_command(interaction: discord.Interaction) -> None:
    async def success(discord_id: str) -> None:
        username = interaction.user.name

        async with AsyncSessionLocal() as db:
            from app.bot.commands import issue_login_code

            msg = await issue_login_code(db, get_redis(), discord_id, username)
        await membership.refresh_user(get_redis(), bot, discord_id)

        await interaction.response.send_message(
            view=layout.reply_view("Kod logowania", msg, layout.accent_for(msg)), ephemeral=True
        )

    await _guarded_slash(
        interaction,
        action=Action.CODE,
        title="Kod logowania",
        capped=False,
        wait=replies.code_wait,
        success=success,
    )


@tree.command(name="logout", description="Wyloguj się ze wszystkich urządzeń w aplikacji GameTrace")
async def logout_command(interaction: discord.Interaction) -> None:
    async def success(discord_id: str) -> None:
        async with AsyncSessionLocal() as db:
            from app.bot.commands import logout_user

            msg = await logout_user(db, get_redis(), discord_id)

        await interaction.response.send_message(
            view=layout.reply_view("Wylogowano", msg, layout.accent_for(msg)), ephemeral=True
        )

    await _guarded_slash(
        interaction,
        action=Action.LOGOUT,
        title="Wylogowano",
        capped=False,
        wait=replies.action_wait,
        success=success,
    )


@tree.command(name="stats", description="Łączny czas grania i najczęściej grane gry z ostatnich 7 dni")
async def stats_command_handler(interaction: discord.Interaction) -> None:
    async def success(discord_id: str) -> None:
        # Defer before the DB query. A cold container can exceed Discord's
        # ~3s ack deadline; the guard already ran, so a refusal never defers.
        await interaction.response.defer(ephemeral=True)

        async with AsyncSessionLocal() as db:
            from app.bot.commands import stats_command

            msg = await stats_command(db, discord_id)

        await interaction.followup.send(
            view=layout.reply_view("Statystyki", msg, layout.accent_for(msg)), ephemeral=True
        )

    await _guarded_slash(
        interaction,
        action=Action.STATS,
        title="Statystyki",
        capped=True,
        wait=replies.action_wait,
        success=success,
    )


@tree.command(name="recent", description="Ostatnie sesje: gra, kiedy grałeś i ile trwało")
async def recent_command_handler(interaction: discord.Interaction) -> None:
    async def success(discord_id: str) -> None:
        # Same defer rationale as /stats: the guard runs first, then this ack.
        await interaction.response.defer(ephemeral=True)

        async with AsyncSessionLocal() as db:
            from app.bot.commands import recent_command

            msg = await recent_command(db, discord_id)

        await interaction.followup.send(
            view=layout.reply_view("Ostatnie sesje", msg, layout.accent_for(msg)), ephemeral=True
        )

    await _guarded_slash(
        interaction,
        action=Action.RECENT,
        title="Ostatnie sesje",
        capped=True,
        wait=replies.action_wait,
        success=success,
    )


@tree.command(name="help", description="Czym jest GameTrace i jak zacząć")
async def help_command_handler(interaction: discord.Interaction) -> None:
    # No I/O — no defer, no registration check, unlike /stats and /recent.
    from app.bot.commands import help_command

    msg = help_command()

    await interaction.response.send_message(
        view=layout.reply_view("GameTrace", msg, layout.accent_for(msg)), ephemeral=True
    )


async def _panel_ack(interaction: discord.Interaction, body: str) -> None:
    """Ephemeral V2 reply for the /panel command itself — same rendering
    path (`layout.reply_view` + `layout.accent_for`) as every other slash
    command's reply, so PANEL_POSTED/PANEL_MISSING_PERMISSIONS/
    PANEL_REFUSED_NOT_ADMIN are never sent as bare positional strings."""
    await interaction.response.send_message(
        view=layout.reply_view("Panel", body, layout.accent_for(body)),
        ephemeral=True,
    )


@tree.command(
    name="panel",
    description="Opublikuj panel startowy GameTrace na tym kanale (dla adminów)",
)
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.guild_only()
async def panel_command(interaction: discord.Interaction) -> None:
    # Discord's own manage_guild permission gates who can post the panel —
    # this is a "who may post in this channel" question, not GameTrace RBAC,
    # so there is deliberately no is_admin/database lookup here.
    if not isinstance(interaction.channel, discord.abc.Messageable):
        # guild_only() makes this unlikely in practice, but interaction.channel
        # can still be None (e.g. an uncached channel) or a non-messageable channel
        # (forum/category) — send() on those would raise AttributeError, which the
        # Forbidden handler below can't catch.
        # Not a permissions problem — say so, or an admin goes hunting for a
        # Send Messages grant that is already in place.
        await _panel_ack(interaction, replies.PANEL_CHANNEL_UNAVAILABLE)
        return

    try:
        await interaction.channel.send(view=PanelView())
    except discord.Forbidden:
        # Realistic failure: a locked channel where the bot itself also
        # lacks Send Messages. Silent failure here is maddening to debug.
        await _panel_ack(interaction, replies.PANEL_MISSING_PERMISSIONS)
        return

    await _panel_ack(interaction, replies.PANEL_POSTED)


@panel_command.error
async def panel_command_error(
    interaction: discord.Interaction, error: app_commands.AppCommandError
) -> None:
    if isinstance(error, app_commands.MissingPermissions):
        await _panel_ack(interaction, replies.PANEL_REFUSED_NOT_ADMIN)
        return
    raise error


async def _note_and_commit(
    activity: PlayingActivity | None,
    db: AsyncSession | None = None,
) -> None:
    """Persist ``activity.application_id`` if present, using ``db`` or opening a short session."""
    if activity is None or activity.application_id is None:
        return
    if db is not None:
        await note_application_id(db, activity.name, activity.application_id)
        await db.commit()
        return
    async with AsyncSessionLocal() as session:
        await note_application_id(session, activity.name, activity.application_id)
        await session.commit()


async def _reconcile_and_track(
    db: AsyncSession,
    discord_id: str,
    decision: PresenceDecision,
    expected_generation: int,
) -> None:
    """Run ``reconcile_user`` for ``decision`` and update tracker state (or clear on error)."""
    with structlog.contextvars.bound_contextvars(trace_id=new_trace_id()):
        from app.bot.reconcile import reconcile_user

        after = decision.after_activity
        try:
            await reconcile_user(
                db,
                discord_id,
                before_name=decision.before_name,
                before_application_id=None,
                after_name=after.name if after is not None else None,
                after_application_id=after.application_id if after is not None else None,
                after_started_at=after.started_at if after is not None else None,
                gap=False,
            )
        except Exception:
            clear_presence_state(discord_id)
            raise
        set_presence_state(
            discord_id,
            decision.next_state,
            expected_generation=expected_generation,
        )


async def _seed_unseeded_multi_before(
    db: AsyncSession,
    discord_id: str,
    before_acts: Sequence[PlayingActivity],
    after_names: frozenset[str],
) -> UserPresenceState:
    """Seed pre-event tracker state from DB for an unseeded multi-activity transition.

    When the live ONGOING session matches a ``before`` activity, ``tracked_application_id``
    is left ``None`` so ``resolve_transition`` still surfaces an unseen ``application_id``
    via ``note_activity``. When nothing matches (stale ONGOING row), pin an exited
    ``before`` activity as ``fallback`` so ``_live`` detects the mismatch and marks the
    stale row ``ERROR`` rather than falsely completing it.
    """
    matched = await match_ongoing_activity(db, discord_id, before_acts)
    if matched is not None:
        return UserPresenceState(
            state_from_activities(before_acts, tracked=matched).active,
            None,
        )
    fallback = next(
        (act for act in before_acts if act.name not in after_names),
        before_acts[0],
    )
    return state_from_activities(before_acts, tracked=fallback)


@bot.event
async def on_presence_update(before: discord.Member, after: discord.Member):
    # Ignore bots
    if after.bot:
        return

    before_acts = playing_activities(before)
    after_acts = playing_activities(after)
    if not before_acts and not after_acts:
        return

    discord_id = str(after.id)
    before_names = frozenset(act.name for act in before_acts)
    after_names = frozenset(act.name for act in after_acts)

    # Pre-lock fast path for unseeded same-set ticks: preserve untracked-user
    # lock isolation while still noting an arriving application_id.
    if get_presence_state(discord_id) is None and before_names == after_names:
        await _note_and_commit(after_acts[0])
        return

    async with user_session_lock(None, discord_id):
        gen = presence_tracker_generation()
        prev = get_presence_state(discord_id)

        if prev is None and len(before_acts) > 1 and before_names != after_names:
            async with AsyncSessionLocal() as db:
                if await get_user_if_tracked(db, discord_id) is None:
                    return
                prev = await _seed_unseeded_multi_before(
                    db, discord_id, before_acts, after_names
                )
                decision = resolve_transition(prev, before_acts, after_acts)
                if not decision.reconcile:
                    await _note_and_commit(decision.note_activity, db)
                    set_presence_state(
                        discord_id, decision.next_state, expected_generation=gen
                    )
                    return
                await _reconcile_and_track(db, discord_id, decision, gen)
                return

        decision = resolve_transition(prev, before_acts, after_acts)
        if not decision.reconcile:
            await _note_and_commit(decision.note_activity)
            if prev is not None:
                set_presence_state(
                    discord_id, decision.next_state, expected_generation=gen
                )
            return

        async with AsyncSessionLocal() as db:
            if await get_user_if_tracked(db, discord_id) is None:
                clear_presence_state(discord_id)
                return
            await _reconcile_and_track(db, discord_id, decision, gen)


if __name__ == "__main__":
    configure_logging(settings.log_component or "bot", settings.log_level)
    init_sentry("bot")
    if not settings.discord_bot_token:
        raise RuntimeError("DISCORD_BOT_TOKEN is not set")
    bot.run(settings.discord_bot_token)
