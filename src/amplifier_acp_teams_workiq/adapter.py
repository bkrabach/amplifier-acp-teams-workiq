"""Core Teams <-> WorkIQ <-> Constellation ACP adapter daemon."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from amplifier_acp_teams_workiq.acp_client import (
    AcpTurnResult,
    build_turn_prompt,
    run_agent_turn,
)
from amplifier_acp_teams_workiq.config import (
    AdapterConfig,
    AgentConfig,
    ChatRuleConfig,
    PollingConfig,
)
from amplifier_acp_teams_workiq.logging_utils import ErrorDeduplicator
from amplifier_acp_teams_workiq.routing import (
    IncomingMessage,
    detect_adapter_marker,
    format_reply_html,
    format_working_html,
    html_to_text,
    route_message,
)
from amplifier_acp_teams_workiq.store import StateStore
from amplifier_acp_teams_workiq.workiq_client import (
    ChatSummary,
    RateLimitError,
    WorkIQAuthError,
    WorkIQClient,
    WorkIQError,
)

logger = logging.getLogger("amplifier_acp_teams_workiq")

AUTH_NOTIFY_INTERVAL_SECONDS = 3600.0

StatusCallback = Callable[[str], None]
AuthAlertCallback = Callable[[WorkIQAuthError], None]
TurnRunner = Callable[..., Awaitable[AcpTurnResult]]


def _send_macos_auth_notification(remedy: str) -> None:
    """Emit a single non-blocking macOS notification when WorkIQ needs re-auth."""
    if sys.platform != "darwin":
        return
    osascript = shutil.which("osascript")
    if not osascript:
        return
    safe_body = " ".join(remedy.split())[:200].replace("\\", "\\\\").replace('"', '\\"')
    script = (
        f'display notification "{safe_body}" '
        'with title "WorkIQ re-authentication required" '
        'subtitle "Teams WorkIQ adapter paused"'
    )
    try:
        subprocess.run([osascript, "-e", script], capture_output=True, timeout=5)
    except Exception:
        pass


async def _default_turn_runner(
    agent: AgentConfig,
    prompt_text: str,
    prior_session_id: str | None,
    *,
    on_status: StatusCallback | None = None,
) -> AcpTurnResult:
    return await run_agent_turn(
        agent,
        prompt_text=prompt_text,
        prior_session_id=prior_session_id,
        on_status=on_status,
    )


@dataclass(slots=True)
class PollStats:
    chats_checked: int = 0
    channels_checked: int = 0
    messages_observed: int = 0
    chat_messages_observed: int = 0
    channel_messages_observed: int = 0
    turns_dispatched: int = 0
    replies_sent: int = 0
    passed: int = 0
    errors: list[str] = field(default_factory=list)


class AdaptivePollSchedule:
    """Tracks per-surface idle poll cadence and snaps each surface back on activity."""

    def __init__(self, config: PollingConfig) -> None:
        self.config = config
        self.consecutive_idle_chat_polls: int = 0
        self.consecutive_idle_channel_polls: int = 0
        self.current_chat_interval: float = config.chat_poll_seconds
        self.current_channel_interval: float = config.channel_poll_seconds

    @property
    def is_chat_idle_backed_off(self) -> bool:
        return self.current_chat_interval > self.config.chat_poll_seconds

    @property
    def is_channel_idle_backed_off(self) -> bool:
        return self.current_channel_interval > self.config.channel_poll_seconds

    @property
    def is_idle_backed_off(self) -> bool:
        return self.is_chat_idle_backed_off or self.is_channel_idle_backed_off

    def record_chat_poll(self, *, had_activity: bool) -> float:
        """Update chat poll cadence and return the next chat interval."""
        if had_activity:
            self.consecutive_idle_chat_polls = 0
            self.current_chat_interval = self.config.chat_poll_seconds
            return self.current_chat_interval

        self.consecutive_idle_chat_polls += 1
        if (
            not self.config.adaptive_polling
            or self.consecutive_idle_chat_polls < self.config.idle_after_polls
        ):
            self.current_chat_interval = self.config.chat_poll_seconds
            return self.current_chat_interval

        self.current_chat_interval = min(
            self.current_chat_interval * self.config.idle_backoff_factor,
            self.config.effective_idle_chat_poll_seconds(),
        )
        return self.current_chat_interval

    def record_channel_poll(self, *, had_activity: bool) -> float:
        """Update channel poll cadence and return the next channel interval."""
        if had_activity:
            self.consecutive_idle_channel_polls = 0
            self.current_channel_interval = self.config.channel_poll_seconds
            return self.current_channel_interval

        self.consecutive_idle_channel_polls += 1
        if (
            not self.config.adaptive_polling
            or self.consecutive_idle_channel_polls < self.config.idle_after_polls
        ):
            self.current_channel_interval = self.config.channel_poll_seconds
            return self.current_channel_interval

        self.current_channel_interval = min(
            self.current_channel_interval * self.config.idle_backoff_factor,
            self.config.effective_idle_channel_poll_seconds(),
        )
        return self.current_channel_interval


def _normalize_graph_message(
    raw: dict[str, Any],
    *,
    kind: str,
    conversation_key: str,
    chat_id: str | None = None,
    team_id: str | None = None,
    channel_id: str | None = None,
    root_message_id: str | None = None,
) -> IncomingMessage | None:
    msg_id = raw.get("id")
    if not msg_id:
        return None
    from_obj = raw.get("from") or {}
    user = from_obj.get("user") or from_obj.get("application") or {}
    body = raw.get("body") or {}
    raw_html = str(body.get("content") or "")
    content_type = str(body.get("contentType") or "html")
    text = html_to_text(raw_html, content_type)
    return IncomingMessage(
        conversation_key=conversation_key,
        kind="channel" if kind == "channel" else "chat",
        message_id=str(msg_id),
        created_at=str(raw.get("createdDateTime") or ""),
        sender_id=str(user.get("id") or ""),
        sender_name=str(user.get("displayName") or user.get("id") or "Unknown"),
        raw_html=raw_html,
        text=text,
        chat_id=chat_id,
        team_id=team_id,
        channel_id=channel_id,
        root_message_id=root_message_id,
        message_type=str(raw.get("messageType") or "message"),
        is_deleted=bool(raw.get("deletedDateTime")) or bool(raw.get("isDeleted")),
    )


class _WorkingIndicator:
    """Manages Slack-style live 'working…' feedback in Teams (reaction + live-edited message)."""

    def __init__(
        self,
        adapter: TeamsWorkIQAdapter,
        msg: IncomingMessage,
        agent: AgentConfig,
    ) -> None:
        self._adapter = adapter
        self._msg = msg
        self._agent = agent
        mode = adapter.config.working_indicator
        self._use_reaction = (not adapter.dry_run) and mode in ("both", "reaction")
        self._use_message = (not adapter.dry_run) and mode in ("both", "message")
        self._min_interval = adapter.config.status_update_min_seconds
        self._reaction = adapter.config.working_reaction
        self.placeholder_id: str | None = None
        self.placeholder_created_at: str = ""
        self._reaction_set = False
        self._last_status = "Working…"
        self._last_patch_at = 0.0
        self._pending_status: str | None = None
        self._patch_task: asyncio.Task[None] | None = None
        self._finished = False

    async def start(self) -> None:
        if self._use_reaction:
            try:
                await self._adapter._set_reaction(self._msg, self._reaction)
                self._reaction_set = True
            except Exception as exc:
                logger.debug("Working reaction skipped (%s)", exc)

        if self._use_message:
            try:
                html_body = format_working_html(self._agent, "Working…")
                created = await self._adapter._send_reply(self._msg, html_body)
                pid = str(created.get("id") or "")
                if pid:
                    self.placeholder_id = pid
                    self.placeholder_created_at = str(created.get("createdDateTime") or "")
                    self._last_patch_at = time.monotonic()
                    # Record immediately in sent_messages so polling never treats it as human input.
                    self._adapter.store.record_sent(
                        message_id=pid,
                        conversation_key=self._msg.conversation_key,
                        agent_id=self._agent.id,
                        trigger_message_id=self._msg.message_id,
                        created_at=self.placeholder_created_at,
                        sender_id=self._adapter.my_user_id or "",
                        sender_name=self._agent.display_name,
                    )
            except Exception as exc:
                logger.warning("Could not post working placeholder (%s)", exc)

    def schedule_status(self, label: str) -> None:
        """Schedule a throttled live status update on the working placeholder."""
        if self._finished or not self.placeholder_id or label == self._last_status:
            return
        self._pending_status = label
        if self._patch_task is None or self._patch_task.done():
            self._patch_task = asyncio.create_task(self._flush_status_loop())

    async def _flush_status_loop(self) -> None:
        while not self._finished and self._pending_status and self.placeholder_id:
            wait_s = self._min_interval - (time.monotonic() - self._last_patch_at)
            if wait_s > 0:
                await asyncio.sleep(wait_s)
            if self._finished or not self._pending_status:
                return
            next_label = self._pending_status
            self._pending_status = None
            if next_label == self._last_status:
                continue
            try:
                await self._adapter._update_reply(
                    self._msg,
                    self.placeholder_id,
                    format_working_html(self._agent, next_label),
                )
                self._last_status = next_label
                self._last_patch_at = time.monotonic()
            except Exception as exc:
                logger.debug("Status placeholder update skipped (%s)", exc)
                return

    async def _stop_status_updates(self) -> None:
        self._finished = True
        self._pending_status = None
        if self._patch_task and not self._patch_task.done():
            self._patch_task.cancel()
            try:
                await self._patch_task
            except asyncio.CancelledError:
                pass

    async def _clear_reaction(self) -> None:
        if self._reaction_set:
            self._reaction_set = False
            try:
                await self._adapter._unset_reaction(self._msg, self._reaction)
            except Exception as exc:
                logger.debug("Clearing working reaction skipped (%s)", exc)

    async def finish_with_reply(self, html_reply: str) -> tuple[str, str]:
        """Deliver final reply (editing placeholder in-place when present, else posting fresh)."""
        await self._stop_status_updates()
        try:
            if self.placeholder_id:
                try:
                    await self._adapter._update_reply(self._msg, self.placeholder_id, html_reply)
                    return self.placeholder_id, self.placeholder_created_at
                except Exception as exc:
                    logger.warning("In-place edit failed (%s); posting fresh reply", exc)
            sent = await self._adapter._send_reply(self._msg, html_reply)
            return str(sent.get("id") or ""), str(sent.get("createdDateTime") or "")
        finally:
            await self._clear_reaction()

    async def finish_pass(self) -> None:
        await self._stop_status_updates()
        try:
            if self.placeholder_id:
                try:
                    await self._adapter._update_reply(
                        self._msg,
                        self.placeholder_id,
                        format_working_html(self._agent, "No reply needed."),
                    )
                except Exception as exc:
                    logger.debug("Updating pass placeholder skipped (%s)", exc)
        finally:
            await self._clear_reaction()

    async def finish_error(self) -> None:
        await self._stop_status_updates()
        try:
            if self.placeholder_id:
                try:
                    await self._adapter._update_reply(
                        self._msg,
                        self.placeholder_id,
                        format_working_html(
                            self._agent,
                            "Couldn't complete this turn — check adapter logs.",
                        ),
                    )
                except Exception as exc:
                    logger.debug("Updating error placeholder skipped (%s)", exc)
        finally:
            await self._clear_reaction()


class TeamsWorkIQAdapter:
    """Watches allowlisted Teams chats/channels via WorkIQ and pushes turns over ACP."""

    def __init__(
        self,
        config: AdapterConfig,
        *,
        workiq: WorkIQClient | None = None,
        store: StateStore | None = None,
        turn_runner: TurnRunner | None = None,
        on_auth_required: AuthAlertCallback | None = None,
        error_deduplicator: ErrorDeduplicator | None = None,
        clock: Callable[[], float] | None = None,
        dry_run: bool = False,
    ) -> None:
        self.config = config
        self._owns_workiq = workiq is None
        self.workiq = workiq or WorkIQClient(config.workiq)
        self._owns_store = store is None
        self.store = store or StateStore(config.db_path())
        self.turn_runner = turn_runner or _default_turn_runner
        self._on_auth_required = on_auth_required
        self._clock = clock or time.monotonic
        self.dry_run = dry_run
        self.my_user_id: str | None = None
        self.my_display_name: str = ""
        self._conv_locks: dict[str, asyncio.Lock] = {}
        self._next_chat_poll_at: float | None = None
        self._next_channel_poll_at: float | None = None
        self._auth_failed: bool = False
        self._last_auth_alert_at: float = 0.0
        self._poll_schedule = AdaptivePollSchedule(config.polling)
        self._error_dedup = error_deduplicator or ErrorDeduplicator(
            summary_interval_seconds=config.logging.error_summary_interval_seconds
        )

    def _auth_status_path(self) -> Path:
        return self.config.resolved_state_dir() / "workiq-auth-status.json"

    def _record_auth_required(self, exc: WorkIQAuthError) -> None:
        now = time.monotonic()
        should_notify = (not self._auth_failed) or (
            (now - self._last_auth_alert_at) >= AUTH_NOTIFY_INTERVAL_SECONDS
        )
        self._auth_failed = True
        status_path = self._auth_status_path()
        try:
            status_path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(
                {
                    "auth_required": True,
                    "error": str(exc)[:400],
                    "remedy": exc.remedy,
                    "updated_at": round(time.time(), 3),
                },
                indent=2,
            ) + "\n"
            tmp = status_path.with_suffix(".tmp")
            tmp.write_text(payload, encoding="utf-8")
            if os.name == "posix":
                os.chmod(tmp, 0o600)
            os.replace(tmp, status_path)
        except Exception as write_exc:
            logger.debug("Could not write WorkIQ auth status file (%s)", write_exc)

        if should_notify:
            self._last_auth_alert_at = now
            logger.error("WorkIQ re-authentication required: %s | %s", exc, exc.remedy)
            if self._on_auth_required is not None:
                self._on_auth_required(exc)
            elif not self.dry_run:
                _send_macos_auth_notification(exc.remedy)

    def _clear_auth_required(self) -> None:
        if not self._auth_failed:
            return
        self._auth_failed = False
        self._last_auth_alert_at = 0.0
        logger.info("WorkIQ authentication recovered; Teams polling resumed normally.")
        try:
            self._auth_status_path().unlink(missing_ok=True)
        except Exception:
            pass

    def _lock_for(self, conversation_key: str) -> asyncio.Lock:
        lock = self._conv_locks.get(conversation_key)
        if lock is None:
            lock = asyncio.Lock()
            self._conv_locks[conversation_key] = lock
        return lock

    async def close(self) -> None:
        if self._owns_workiq:
            await self.workiq.close()
        if self._owns_store:
            self.store.close()

    async def ensure_identity(self) -> None:
        if self.my_user_id is not None:
            return
        me = await self.workiq.get_me()
        self.my_user_id = str(me.get("id") or "")
        self.my_display_name = str(me.get("displayName") or "")
        logger.info("Authenticated WorkIQ Teams identity ready (displayName=%s)", self.my_display_name)

    def _next_poll_delay(self, now: float, *, has_chats: bool, has_channels: bool) -> float:
        deadlines: list[float] = []
        if has_chats and self._next_chat_poll_at is not None:
            deadlines.append(max(0.0, self._next_chat_poll_at - now))
        if has_channels and self._next_channel_poll_at is not None:
            deadlines.append(max(0.0, self._next_channel_poll_at - now))
        return min(deadlines) if deadlines else self.config.polling.chat_poll_seconds

    def _record_surface_poll(self, *, surface: str, active: bool, now: float) -> None:
        if surface == "chat":
            was_backed_off = self._poll_schedule.is_chat_idle_backed_off
            interval = self._poll_schedule.record_chat_poll(had_activity=active)
            self._next_chat_poll_at = now + interval
        else:
            was_backed_off = self._poll_schedule.is_channel_idle_backed_off
            interval = self._poll_schedule.record_channel_poll(had_activity=active)
            self._next_channel_poll_at = now + interval
        if active and was_backed_off:
            logger.debug(
                "%s activity detected; snapping %s poll interval back to %.1fs",
                surface.title(),
                surface,
                interval,
            )

    async def _poll_due(
        self, *, force_chats: bool = False, force_channels: bool = False
    ) -> tuple[PollStats, float]:
        """Run due chat and/or channel polls, update per-surface schedules, and return (stats, delay)."""
        await self.ensure_identity()
        stats = PollStats()

        chat_rules = self.config.chat_rules()
        channel_rules = self.config.channel_rules()
        now = self._clock()

        chat_due = bool(chat_rules) and (
            force_chats or self._next_chat_poll_at is None or now >= self._next_chat_poll_at
        )
        channel_due = bool(channel_rules) and (
            force_channels or self._next_channel_poll_at is None or now >= self._next_channel_poll_at
        )
        if not chat_due and not channel_due:
            chat_due = bool(chat_rules)
            channel_due = not chat_due and bool(channel_rules)

        if chat_due:
            await self._poll_chats(chat_rules, stats)
        if channel_due:
            await self._poll_channels(channel_rules, stats)

        after = self._clock()
        if chat_due:
            self._record_surface_poll(surface="chat", active=stats.chat_messages_observed > 0, now=after)
        if channel_due:
            self._record_surface_poll(
                surface="channel", active=stats.channel_messages_observed > 0, now=after
            )

        delay = self._next_poll_delay(
            after, has_chats=bool(chat_rules), has_channels=bool(channel_rules)
        )
        return stats, delay

    async def poll_once(self, *, force_channels: bool = False) -> PollStats:
        """Run one sync cycle across allowlisted chats and (on cadence) channels."""
        stats, _ = await self._poll_due(force_chats=True, force_channels=force_channels)
        return stats

    def _log_poll_error(
        self,
        exc: BaseException,
        *,
        delay: float,
        label: str,
        include_traceback: bool = False,
    ) -> None:
        decision = self._error_dedup.record_error(exc)
        if decision.previous_summary:
            logger.warning("%s", decision.previous_summary)
        if decision.action == "emit_full":
            if include_traceback:
                logger.exception("%s; retrying in %.1fs", label, delay)
            else:
                logger.warning("%s (%s); retrying in %.1fs", label, exc, delay)
        elif decision.action == "emit_summary":
            exc_type, msg = decision.key
            detail = f"{exc_type}: {msg}" if msg else exc_type
            logger.warning(
                "Repeated poll error (suppressed %dx in last %.0fs, total %dx): %s (retrying in %.1fs)",
                decision.suppressed_count,
                decision.elapsed_seconds,
                decision.total_count,
                detail,
                delay,
            )

    async def _run_poll_step(self, backoff: float) -> tuple[float, float]:
        """Run a single poll step and return ``(sleep_delay, next_error_backoff)``."""
        try:
            stats, delay = await self._poll_due()
            self._clear_auth_required()
            recovery = self._error_dedup.record_success()
            if recovery:
                logger.info("%s", recovery)
            if stats.turns_dispatched:
                logger.info(
                    "Poll cycle: observed=%d dispatched=%d replies=%d passed=%d",
                    stats.messages_observed,
                    stats.turns_dispatched,
                    stats.replies_sent,
                    stats.passed,
                )
            return delay, self.config.polling.chat_poll_seconds
        except WorkIQAuthError as exc:
            self._record_auth_required(exc)
            delay = self.config.polling.max_backoff_seconds
            return delay, delay
        except RateLimitError as exc:
            delay = min(max(exc.retry_after, backoff), self.config.polling.max_backoff_seconds)
            next_backoff = min(delay * 1.5, self.config.polling.max_backoff_seconds)
            self._log_poll_error(exc, delay=delay, label="Rate limited by Graph/WorkIQ")
            return delay, next_backoff
        except WorkIQError as exc:
            delay = min(backoff * 2.0, self.config.polling.max_backoff_seconds)
            self._log_poll_error(exc, delay=delay, label="WorkIQ poll error")
            return delay, delay
        except Exception as exc:
            delay = min(backoff * 2.0, self.config.polling.max_backoff_seconds)
            self._log_poll_error(
                exc,
                delay=delay,
                label="Unexpected poll failure",
                include_traceback=True,
            )
            return delay, delay

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """Continuously watch Teams with adaptive polling, 429 backoff, and error dedup."""
        stop = stop_event or asyncio.Event()
        backoff = self.config.polling.chat_poll_seconds
        try:
            await self.ensure_identity()
        except WorkIQAuthError as exc:
            self._record_auth_required(exc)
        logger.info(
            "Teams WorkIQ adapter started (%d chat rules, %d channel rules, poll=%.1fs, adaptive=%s)",
            len(self.config.chat_rules()),
            len(self.config.channel_rules()),
            self.config.polling.chat_poll_seconds,
            self.config.polling.adaptive_polling,
        )

        while not stop.is_set():
            delay, backoff = await self._run_poll_step(backoff)
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except TimeoutError:
                pass

    # -- Chat polling -------------------------------------------------------

    async def _poll_chats(self, rules: list[ChatRuleConfig], stats: PollStats) -> None:
        summaries = await self.workiq.list_recent_chats(top=self.config.polling.top_chats)
        by_id: dict[str, ChatSummary] = {s.chat_id: s for s in summaries}
        tasks: list[asyncio.Task[None]] = []

        for rule in rules:
            assert rule.chat_id
            stats.chats_checked += 1
            summary = by_id.get(rule.chat_id)
            baselined = self.store.is_baselined(rule.target_key)

            if not baselined:
                await self._baseline_chat(rule, summary)
                continue

            if summary is None:
                continue

            prev_id = self.store.get_last_preview_id(rule.target_key)
            if summary.last_message_id and summary.last_message_id == prev_id:
                continue

            tasks.append(asyncio.create_task(self._sync_chat(rule, summary, stats)))

        if tasks:
            await asyncio.gather(*tasks)

    async def _baseline_chat(self, rule: ChatRuleConfig, summary: ChatSummary | None) -> None:
        assert rule.chat_id
        raw_messages = await self.workiq.list_chat_messages(
            rule.chat_id, top=max(rule.history_limit, 10)
        )
        for raw in reversed(raw_messages):
            msg = _normalize_graph_message(
                raw,
                kind="chat",
                conversation_key=rule.target_key,
                chat_id=rule.chat_id,
            )
            if msg:
                self._record_seen_message(msg)
        newest_id = (
            summary.last_message_id
            if summary and summary.last_message_id
            else (str(raw_messages[0]["id"]) if raw_messages and raw_messages[0].get("id") else None)
        )
        self.store.mark_baselined(rule.target_key, newest_id)
        logger.info(
            "Baselined chat %s (%s) with %d historical messages (no agents woken)",
            rule.label or rule.chat_id,
            rule.trigger,
            len(raw_messages),
        )

    async def _sync_chat(
        self, rule: ChatRuleConfig, summary: ChatSummary, stats: PollStats
    ) -> None:
        assert rule.chat_id
        raw_messages = await self.workiq.list_chat_messages(rule.chat_id, top=20)
        new_messages: list[IncomingMessage] = []
        for raw in reversed(raw_messages):
            msg = _normalize_graph_message(
                raw,
                kind="chat",
                conversation_key=rule.target_key,
                chat_id=rule.chat_id,
            )
            if msg and self._record_seen_message(msg):
                new_messages.append(msg)

        if summary.last_message_id:
            self.store.set_last_preview_id(rule.target_key, summary.last_message_id)

        stats.messages_observed += len(new_messages)
        stats.chat_messages_observed += len(new_messages)
        for msg in new_messages:
            await self._handle_incoming(msg, rule, stats)

    # -- Channel polling ----------------------------------------------------

    async def _poll_channels(self, rules: list[ChatRuleConfig], stats: PollStats) -> None:
        for rule in rules:
            assert rule.team_id and rule.channel_id
            stats.channels_checked += 1
            baselined = self.store.is_baselined(rule.target_key)
            roots = await self.workiq.list_channel_messages(rule.team_id, rule.channel_id, top=15)

            for root in reversed(roots):
                root_id = str(root.get("id") or "")
                if not root_id:
                    continue
                thread_key = f"{rule.target_key}:{root_id}"
                root_msg = _normalize_graph_message(
                    root,
                    kind="channel",
                    conversation_key=thread_key,
                    team_id=rule.team_id,
                    channel_id=rule.channel_id,
                    root_message_id=root_id,
                )
                if root_msg and self._record_seen_message(root_msg) and baselined:
                    stats.messages_observed += 1
                    stats.channel_messages_observed += 1
                    await self._handle_incoming(root_msg, rule, stats)

                replies = await self.workiq.list_channel_replies(
                    rule.team_id, rule.channel_id, root_id, top=20
                )
                for reply in reversed(replies):
                    reply_msg = _normalize_graph_message(
                        reply,
                        kind="channel",
                        conversation_key=thread_key,
                        team_id=rule.team_id,
                        channel_id=rule.channel_id,
                        root_message_id=root_id,
                    )
                    if reply_msg and self._record_seen_message(reply_msg) and baselined:
                        stats.messages_observed += 1
                        stats.channel_messages_observed += 1
                        await self._handle_incoming(reply_msg, rule, stats)

            if not baselined:
                self.store.mark_baselined(rule.target_key)
                logger.info(
                    "Baselined channel %s (%d root threads, no agents woken)",
                    rule.label or rule.target_key,
                    len(roots),
                )

    # -- Routing & ACP dispatch ---------------------------------------------

    def _record_seen_message(self, msg: IncomingMessage) -> bool:
        marker_agent = detect_adapter_marker(msg.raw_html, msg.text)
        is_sent = self.store.is_sent_by_adapter(msg.message_id)
        return self.store.record_seen(
            conversation_key=msg.conversation_key,
            message_id=msg.message_id,
            created_at=msg.created_at,
            sender_id=msg.sender_id,
            sender_name=msg.sender_name,
            body_text=msg.text,
            is_agent_reply=bool(is_sent or marker_agent),
            agent_id=marker_agent,
        )

    async def _handle_incoming(
        self, msg: IncomingMessage, rule: ChatRuleConfig, stats: PollStats
    ) -> None:
        decision = route_message(
            msg,
            rule,
            self.config.agents,
            my_user_id=self.my_user_id,
            is_sent_by_adapter=self.store.is_sent_by_adapter(msg.message_id),
        )
        if not decision.should_handle or not decision.agent_id:
            logger.debug(
                "Ignored message %s in %s (%s)",
                msg.message_id,
                msg.conversation_key,
                decision.reason,
            )
            return

        agent = self.config.agents[decision.agent_id]
        async with self._lock_for(msg.conversation_key):
            await self._dispatch_turn(msg, rule, agent, decision.cleaned_text, decision.addressed, stats)

    async def _dispatch_turn(
        self,
        msg: IncomingMessage,
        rule: ChatRuleConfig,
        agent: AgentConfig,
        cleaned_text: str,
        addressed: bool,
        stats: PollStats,
    ) -> None:
        stats.turns_dispatched += 1
        delivery_id = self.store.start_delivery(
            conversation_key=msg.conversation_key,
            trigger_message_id=msg.message_id,
            agent_id=agent.id,
        )
        prior_session = self.store.get_session(msg.conversation_key, agent.id)
        history = self.store.recent_history(
            msg.conversation_key,
            limit=rule.history_limit,
            exclude_message_id=msg.message_id,
        )
        prompt = build_turn_prompt(
            message=msg,
            cleaned_text=cleaned_text,
            agent=agent,
            addressed=addressed,
            rule_label=rule.label or rule.target_key,
            rule_trigger=rule.trigger,
            history=history,
        )

        logger.info(
            "Dispatching turn to agent=%s for conversation=%s message=%s",
            agent.id,
            rule.label or msg.conversation_key,
            msg.message_id,
        )
        indicator = _WorkingIndicator(self, msg, agent)
        await indicator.start()
        try:
            result = await self._invoke_turn(agent, prompt, prior_session, indicator.schedule_status)
            self.store.bind_session(msg.conversation_key, agent.id, result.session_id)

            if result.passed or not result.text.strip():
                await indicator.finish_pass()
                stats.passed += 1
                self.store.finish_delivery(delivery_id, status="passed")
                return

            html_reply = format_reply_html(agent, result.text)
            if self.dry_run:
                logger.info("[DRY RUN] Would post reply from %s (%d chars)", agent.id, len(result.text))
                self.store.finish_delivery(delivery_id, status="dry_run")
                return

            sent_id, sent_created_at = await indicator.finish_with_reply(html_reply)
            if sent_id:
                self.store.record_sent(
                    message_id=sent_id,
                    conversation_key=msg.conversation_key,
                    agent_id=agent.id,
                    trigger_message_id=msg.message_id,
                    created_at=sent_created_at,
                    sender_id=self.my_user_id or "",
                    sender_name=agent.display_name,
                    body_text=result.text,
                )
            stats.replies_sent += 1
            self.store.finish_delivery(
                delivery_id,
                status="sent",
                reply_message_id=sent_id or None,
            )
            logger.info(
                "Posted reply from agent=%s to %s (reply_id=%s)",
                agent.id,
                rule.label or msg.conversation_key,
                sent_id or "unknown",
            )
        except Exception as exc:
            await indicator.finish_error()
            err = str(exc)
            stats.errors.append(f"{agent.id}/{msg.message_id}: {err}")
            self.store.finish_delivery(delivery_id, status="failed", error=err[:500])
            logger.error("Turn failed for agent=%s message=%s: %s", agent.id, msg.message_id, err)

    async def _invoke_turn(
        self,
        agent: AgentConfig,
        prompt: str,
        prior_session: str | None,
        on_status: StatusCallback,
    ) -> AcpTurnResult:
        try:
            return await self.turn_runner(agent, prompt, prior_session, on_status=on_status)
        except TypeError:
            return await self.turn_runner(agent, prompt, prior_session)

    async def _send_reply(self, msg: IncomingMessage, html_reply: str) -> dict[str, Any]:
        if msg.kind == "chat":
            assert msg.chat_id
            return await self.workiq.send_chat_message(msg.chat_id, html_reply)
        assert msg.team_id and msg.channel_id
        return await self.workiq.send_channel_message(
            msg.team_id,
            msg.channel_id,
            html_reply,
            reply_to_id=msg.root_message_id,
        )

    async def _update_reply(self, msg: IncomingMessage, message_id: str, html_reply: str) -> None:
        if msg.kind == "chat":
            assert msg.chat_id
            await self.workiq.update_chat_message(msg.chat_id, message_id, html_reply)
            return
        assert msg.team_id and msg.channel_id
        await self.workiq.update_channel_message(
            msg.team_id,
            msg.channel_id,
            message_id,
            html_reply,
            reply_to_id=msg.root_message_id,
        )

    async def _set_reaction(self, msg: IncomingMessage, reaction_type: str) -> None:
        if msg.kind == "chat":
            assert msg.chat_id
            await self.workiq.set_chat_reaction(msg.chat_id, msg.message_id, reaction_type)
            return
        assert msg.team_id and msg.channel_id
        await self.workiq.set_channel_reaction(
            msg.team_id,
            msg.channel_id,
            msg.message_id,
            reaction_type,
            reply_to_id=msg.root_message_id,
        )

    async def _unset_reaction(self, msg: IncomingMessage, reaction_type: str) -> None:
        if msg.kind == "chat":
            assert msg.chat_id
            await self.workiq.unset_chat_reaction(msg.chat_id, msg.message_id, reaction_type)
            return
        assert msg.team_id and msg.channel_id
        await self.workiq.unset_channel_reaction(
            msg.team_id,
            msg.channel_id,
            msg.message_id,
            reaction_type,
            reply_to_id=msg.root_message_id,
        )
