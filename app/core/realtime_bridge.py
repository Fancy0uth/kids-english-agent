"""One bridge per upstream connection. The gateway supplies async audio and control sinks."""

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import case, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, settings
from app.core import memory_extractor, webhooks
from app.core.emotion import mood
from app.core.highlights import save_highlight
from app.core.experience import current, voiced_ms
from app.core.pacing import Pacing, paced_events
from app.core.pcm import BUFFER_LIMIT, PCM_BYTES_PER_SECOND, has_signal
from app.core.prompt_engine import build_system_prompt
from app.core.safety import access_block, high_risk, log_event
from app.db.database import SessionLocal
from app.db.models import ChildMemory, ConversationTurn, DeviceProfile
from app.realtime.base import (
    AudioCommitted, AudioDelta, ErrorEvent, RealtimeEvent, RealtimeProvider, RealtimeSession,
    ResponseDone, SpeechStarted, TranscriptDelta, UserTranscript, create_voice_provider,
)

logger = logging.getLogger(__name__)

# Bound the number of turns retaining PCM while a slow service is degraded.
MAX_PENDING_SUMMARIES = 8
SUMMARY_TIMEOUT_SECONDS = 45


@dataclass
class _Turn:
    input_bytes: int = 0
    audio: bytearray | None = None
    clip_date: date | None = None
    output_bytes: int = 0
    child: str | None = None
    agent: str = ""
    speaking: bool = False
    done: bool = False
    voiced_output: float = 0


class RealtimeBridge:
    def __init__(
        self, device_id: str, on_audio: Callable[[bytes], Awaitable[None]],
        on_event: Callable[[dict], Awaitable[None]], *,
        provider: RealtimeProvider | None = None,
        sessions: async_sessionmaker[AsyncSession] = SessionLocal,
        config: Settings = settings,
        now: Callable[[], datetime] = datetime.now,
        emotion: bool = False,
        milestone: Callable[[], Awaitable[None]] | None = None,
    ):
        self.device_id = device_id
        self.on_audio, self.on_event = on_audio, on_event
        self.sessions, self.config, self.now = sessions, config, now
        self.provider = provider or create_voice_provider(config)
        self.emotion, self.milestone = emotion, milestone
        self.pacing: Pacing | None = None
        self._silence_ms: int | None = None
        self._pending_auto: int | None = None
        self._continuous = self._in_speech = False
        self._input_audio = bytearray()
        self._has_signal = False
        self.session: RealtimeSession | None = None
        self.closed = asyncio.Event()
        self._wake_watchdog = asyncio.Event()
        self._meter_lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()
        self._closing: asyncio.Task | None = None
        self._reader: asyncio.Task | None = None
        self._watchdog: asyncio.Task | None = None
        self._delivery: asyncio.Task | None = None
        self._writes: set[asyncio.Task] = set()
        self._extractions: set[asyncio.Task] = set()
        self._pending_summaries = 0
        self._turns: dict[int, _Turn] = {}
        self._active: int | None = None
        self._sequence = self._input_bytes = 0

    async def _context(self) -> tuple[DeviceProfile, str | None, str]:
        now = self.now()
        async with self.sessions() as db:
            profile = await db.scalar(select(DeviceProfile).filter_by(device_id=self.device_id))
            if profile is None:
                raise LookupError("Register device before starting a realtime session")
            reason = access_block(profile, now)
            profile.last_seen_at = now
            prompt = ""
            if not reason:
                events, notes = await memory_extractor.learning_context(db, self.device_id, now)
                memories = await db.scalars(select(ChildMemory).filter_by(
                    device_id=self.device_id, follow_up_status="none",
                ).order_by(ChildMemory.id.desc()).limit(12))
                prompt = build_system_prompt(profile, memories, notes, events)
            await db.flush()
            db.expunge(profile)
            await db.commit()
            return profile, reason, prompt

    async def start(self) -> bool:
        if self._closing or self.session:
            raise RuntimeError("Use a new bridge for each connection")
        self.experience = current.get()
        self._profile, reason, prompt = await self._context()
        if reason:
            await self._stop(reason)
            return False
        self._model = self._profile.realtime_model or self.config.realtime_model
        self._voice = self._profile.realtime_voice or self.config.realtime_voice
        self.session = await self.provider.connect(self._model)
        self._meter = self._last_input = asyncio.get_running_loop().time()
        self._day = self.now().date()
        try:
            await self.session.update_session(prompt, self._voice)
            self._prompt = prompt
        except BaseException:
            await self.close()
            raise
        self._reader = asyncio.create_task(self._read(self.session))
        self._watchdog = asyncio.create_task(self._watch())
        return True

    async def refresh_session(self) -> bool:
        """Re-read profile, guardrails, memories and notes on an existing connection."""
        async with self._refresh_lock:
            return await self._refresh()

    async def _refresh(self) -> bool:
        if self._closing or not self.session:
            return False
        # Include unbilled seconds when an operator lowers the cap mid-session.
        await self._account()
        profile, reason, prompt = await self._context()
        if self._closing:
            return False
        self._profile = profile
        if reason:
            await self._stop(reason)
            return False
        self._wake_watchdog.set()
        model = profile.realtime_model or self.config.realtime_model
        voice = profile.realtime_voice or self.config.realtime_voice
        try:
            if model != self._model or (not self.config.mock_mode and voice != self._voice):
                await self._replace_upstream(model, prompt, voice)
            else:
                await self.session.update_session(prompt, voice, self._silence_ms)
            self._prompt = prompt
            self._model, self._voice = model, voice
            return not self._closing
        except Exception as exc:
            logger.warning("Session refresh failed (%s)", type(exc).__name__)
            await self.close()
            return False

    async def _replace_upstream(self, model: str, prompt: str, voice: str) -> None:
        """Model and some voices are connection-bound. Keep the device socket and meter."""
        replacement = await self.provider.connect(model)
        try:
            await replacement.update_session(prompt, voice, self._silence_ms)
            if self._closing:
                return
            previous, reader = self.session, self._reader
            speaking = self._active is not None
            self._turns.clear()
            if self.pacing:
                self.pacing.reset()
            self._active = None
            self._reset_input()
            self.session = replacement
            if self._pending_auto is not None:
                replacement.arm_auto_turn(self._pending_auto, continuous=self._continuous)
            self._reader = asyncio.create_task(self._read(replacement))
            reader.cancel()
            try:
                if speaking:
                    await self.on_event({"type": "tts", "state": "stop", "discard_audio": True})
            finally:
                await previous.close()
                await asyncio.gather(reader, return_exceptions=True)
        finally:
            if replacement is not self.session:
                await replacement.close()

    @property
    def is_closing(self) -> bool:
        return self._closing is not None

    def _connected(self) -> RealtimeSession:
        if self._closing or not self.session:
            raise RuntimeError("No active realtime session")
        return self.session

    def _arm_auto(self, session: RealtimeSession) -> None:
        self._sequence += 1
        self._pending_auto = self._sequence
        session.arm_auto_turn(self._pending_auto, continuous=self._continuous)

    async def start_listening(
        self, mode: str = "manual", *, continuous: bool = False, silence_ms: int | None = None,
        adaptive: bool = False,
    ) -> None:
        await self.abort()
        async with self._refresh_lock:
            session = self._connected()
            silence = None
            if mode == "auto":
                silence = silence_ms if continuous and silence_ms is not None else self.config.child_vad_silence_ms
            if silence != self._silence_ms:
                await session.update_session(self._prompt, self._voice, silence)
                self._silence_ms = silence
            self._continuous = bool(silence and continuous)
            if silence:
                if adaptive and self._continuous:
                    self.pacing = Pacing(silence)
                self._arm_auto(session)

    def _reset_input(self) -> None:
        self._in_speech = False
        self._input_bytes = 0
        self._input_audio = bytearray()
        self._has_signal = False

    async def append_audio(self, audio: bytes) -> None:
        if not audio:
            return
        if len(audio) % 2:
            raise ValueError("Expected complete PCM16 samples")
        session = self._connected()
        if self._silence_ms and self._pending_auto is None:
            return  # trailing frames after server VAD committed
        if has_signal(audio):
            self._has_signal = True
            # In full duplex, ambient noise alone must not keep the paid session alive.
            if not self._continuous or self._in_speech:
                self._last_input = asyncio.get_running_loop().time()
        self._input_bytes += len(audio)
        if len(audio) >= BUFFER_LIMIT:
            self._input_audio = bytearray(audio[-BUFFER_LIMIT:])
        else:
            excess = len(self._input_audio) + len(audio) - BUFFER_LIMIT
            if excess > 0:
                del self._input_audio[:excess]
            self._input_audio.extend(audio)
        await session.append_audio(audio)

    async def _begin(self, turn: _Turn, turn_id: int | None = None) -> int:
        if self._active is not None:
            await self.abort()
        if turn_id is None:
            self._sequence += 1
            turn_id = self._sequence
        self._active = turn_id
        self._turns[turn_id] = turn
        if len(self._turns) > 32:
            self._turns.pop(next(iter(self._turns)))
        return turn_id

    async def _begin_audio(self, turn_id: int | None = None) -> int:
        turn = _Turn(input_bytes=self._input_bytes, audio=self._input_audio, clip_date=self.now().date())
        self._reset_input()
        return await self._begin(turn, turn_id)

    async def commit_audio(self) -> None:
        session = self._connected()
        if self._silence_ms and self._pending_auto is None:
            return
        if not self._has_signal:
            await self.abort()
        elif self._silence_ms is None:
            turn_id = await self._begin_audio()
            await session.commit_audio(turn_id)
            await session.create_response(turn_id)
        # Auto: input_audio_buffer.committed is authoritative, even if stop arrives first.

    async def send_text(self, text: str) -> None:
        session = self._connected()
        if risk := high_risk(text):
            await self._stop("safety_input", risk)
            return
        if text.strip():
            if self._pending_auto is not None or self._input_bytes:
                await self.abort()
            self._last_input = asyncio.get_running_loop().time()
            turn_id = await self._begin(_Turn(child=text))
            self._record("child", text, 0)
            await session.send_text(text)
            await session.create_response(turn_id)

    async def _cancel_reply(self, session: RealtimeSession) -> None:
        """Cancel output only. The next utterance may already be in the input buffer."""
        if self._active is not None:
            finished = self.pacing and self.pacing.finished == self._active
            self._turns.pop(self._active, None)
            self._active = None
            if self._delivery:
                self._delivery.cancel()
            try:
                if not finished:
                    await session.cancel_response()
            finally:
                await self.on_event({"type": "tts", "state": "stop", "discard_audio": True})

    async def abort(self) -> None:
        """An explicit device abort stops both speech and listening."""
        session = self._connected()
        self._continuous = False
        if self._pending_auto is not None:
            self._pending_auto = None
            session.arm_auto_turn(None)
        clear = self._input_bytes > 0
        self._reset_input()
        await self._cancel_reply(session)
        self.pacing = None
        if clear:
            await session.clear_input_audio()

    def _launch(self, coroutine, tasks: set[asyncio.Task]) -> None:
        async def run():
            try:
                await coroutine
            except Exception as exc:
                # Avoid logging provider payloads or children's transcripts.
                logger.error("Background %s failed (%s)", coroutine.__name__, type(exc).__name__)

        task = asyncio.create_task(run())
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    def _record(self, role: str, text: str, size: int) -> None:
        row = ConversationTurn(device_id=self.device_id, role=role, transcript=text,
                               duration_seconds=size / PCM_BYTES_PER_SECOND, created_at=self.now())

        async def save():
            async with self.sessions.begin() as db:
                db.add(row)

        self._launch(save(), self._writes)

    async def wait_for_background(self) -> None:
        """For graceful process shutdown/tests. Closing the audio stream never waits for the LLM."""
        # A completed task may still be awaiting its discard callback. Gathering
        # only done tasks can return synchronously and starve that callback.
        while pending := [t for t in self._writes | self._extractions if not t.done()]:
            await asyncio.gather(*pending)

    async def _read(self, session: RealtimeSession) -> None:
        # A model hot swap may create this task from the admin HTTP request.
        current.set(self.experience)
        try:
            async for event in paced_events(session.events(), lambda: self.pacing):
                if self._closing or session is not self.session:
                    return
                await self._handle(event)
        except Exception as exc:
            logger.error("Realtime stream failed (%s)", type(exc).__name__)
        finally:
            if not self._closing and session is self.session:
                try:
                    await self.on_event({"type": "error", "code": "upstream_disconnected",
                                         "message": "连接暂时中断，请再按一下试试。"})
                finally:
                    await self.close()

    async def _adapt(self, policy: Pacing):
        async with self._refresh_lock:
            if policy is not self.pacing or self._closing:
                return
            if policy.early and (stats := current.get()):
                stats.counts["continuations"] += 1
            target = policy.next_threshold()
            if self._silence_ms != target:
                await self._connected().update_session(self._prompt, self._voice, target)
                self._silence_ms = target

    async def _handle(self, event: RealtimeEvent) -> None:
        if isinstance(event, ErrorEvent):
            if event.code == "response_cancel_not_active":
                return
            safe_code = event.code if event.code in ("invalid_request", "invalid_event") else "provider_error"
            await self.on_event({"type": "error", "code": safe_code,
                                 "message": "暂时听不到了，请再按一下试试。"})
            await self.close()
            return
        if isinstance(event, SpeechStarted):
            if self._continuous and event.turn_id == self._pending_auto and not self._in_speech:
                self._in_speech = True
                # Keep the beginning spoken during the VAD round trip, not the entire idle gap.
                prefix = PCM_BYTES_PER_SECOND * 3 // 2
                if len(self._input_audio) > prefix:
                    del self._input_audio[:-prefix]
                    self._input_bytes = len(self._input_audio)
                    self._has_signal = has_signal(self._input_audio)
                if self._has_signal:
                    self._last_input = asyncio.get_running_loop().time()
                # Bailian normally sends response.done(cancelled) first. If another
                # provider is still generating, cancel only that reply, never clear input.
                await self._cancel_reply(self._connected())
                if self._continuous and event.turn_id == self._pending_auto:
                    await self.on_event({"type": "vad", "state": "start"})
            return
        if isinstance(event, AudioCommitted):
            if event.turn_id == self._pending_auto:
                if self._continuous and self._active is not None:
                    await self._cancel_reply(self._connected())
                    if event.turn_id != self._pending_auto:
                        return
                self._pending_auto = None
                if self._has_signal:
                    await self._begin_audio(event.turn_id)
                elif self._continuous and self._in_speech:
                    # A short interjection can reach the provider before the
                    # preceding commit reaches us. Honor both VAD events, but
                    # never reuse a previous turn's PCM for a highlight.
                    self._reset_input()
                    await self._begin(_Turn(), event.turn_id)
                else:
                    self._reset_input()
                if self._continuous:
                    self._arm_auto(self._connected())
                    await self.on_event({"type": "vad", "state": "stop"})
                    if self.pacing:
                        await self._adapt(self.pacing)
            return
        turn = self._turns.get(event.turn_id)
        if not turn:
            return
        if isinstance(event, UserTranscript):
            if turn.child is not None:
                return
            if risk := high_risk(event.text):
                await self._stop("safety_input", risk)
                return
            turn.child = event.text.strip()
            if turn.child:
                self._record("child", turn.child, turn.input_bytes)
                await self.on_event({"type": "stt", "text": turn.child})
        elif event.turn_id != self._active:
            return
        elif isinstance(event, ResponseDone):
            self._active = None
            turn.done = True
            if turn.speaking:
                await self.on_event({"type": "tts", "state": "stop",
                                     "discard_audio": event.status != "completed"})
            if event.status != "completed":
                self._turns.pop(event.turn_id, None)
                return
            if turn.child is None:
                # Allow a late transcript but never hold raw PCM indefinitely.
                asyncio.get_running_loop().call_later(30, self._turns.pop, event.turn_id, None)
        else:
            if isinstance(event, TranscriptDelta):
                turn.agent += event.text
                if risk := high_risk(turn.agent):
                    await self._stop("safety_output", risk)
                    return
            if not turn.speaking:
                turn.speaking = True
                await self.on_event({"type": "tts", "state": "start"})
                if self.emotion and not self._closing and event.turn_id == self._active:
                    await self.on_event({"type": "llm", "emotion": mood(turn.agent)})
            if event.turn_id != self._active:
                return
            if isinstance(event, AudioDelta):
                turn.output_bytes += len(event.audio)
                if current.get():
                    turn.voiced_output += voiced_ms(event.audio)
                self._delivery = asyncio.create_task(self.on_audio(event.audio))
                try:
                    await self._delivery
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                finally:
                    self._delivery = None
            else:
                await self.on_event({"type": "tts", "state": "sentence_start", "text": event.text})

        if turn.done and turn.child is not None:
            self._turns.pop(event.turn_id, None)
            if turn.agent.strip() and turn.child:
                if stats := current.get():
                    stats.counts["pairs"] += 1
                    if turn.audio:
                        stats.counts["child_ms"] += voiced_ms(turn.audio)
                        stats.counts["agent_ms"] += turn.voiced_output
                self._record("agent", turn.agent, turn.output_bytes)
                self._schedule_summary(turn)

    def _schedule_summary(self, turn: _Turn) -> None:
        # The transcript writes are independent. Never queue unbounded audio,
        # or block the reply just because the text model has stopped responding.
        metrics = self.experience.counts if self.experience is not None else None
        if self._pending_summaries >= MAX_PENDING_SUMMARIES:
            if metrics is not None:
                metrics["summaries_skipped"] += 1
            logger.warning("Summary backlog full. Skipping this extraction")
            return
        self._pending_summaries += 1
        if metrics is not None:
            metrics["summaries_pending"] += 1

        async def summarize():
            outcome = "summaries_failed"
            try:
                await self._summarize(turn)
                outcome = "summaries_done"
            finally:
                self._pending_summaries -= 1
                if metrics is not None:
                    metrics["summaries_pending"] -= 1
                    metrics[outcome] += 1

        self._launch(summarize(), self._extractions)

    def _notify(self, kind: str, data: dict) -> None:
        if self.config.webhook_url:
            self._launch(webhooks.deliver(self.config, kind, self.device_id, data, self.now()),
                         self._extractions)

    async def _summarize(self, turn: _Turn) -> None:
        # Do not cancel a file swap halfway through; limit the extraction only.
        async with asyncio.timeout(SUMMARY_TIMEOUT_SECONDS):
            result = await memory_extractor.extract_memories(
                self.device_id, turn.child, turn.agent, self.sessions, self.config, self.now(),
            )
        if not result:
            return
        evaluation = result.highlight_eval
        if self.milestone and not self._closing and (evaluation.is_highlight or result.practiced_note_ids):
            self._launch(self.milestone(), self._extractions)
        if turn.audio and turn.clip_date and evaluation.is_highlight:
            clip = await save_highlight(self.sessions, self.config, self.device_id, turn.clip_date,
                                        self.now(), turn.child, turn.audio, evaluation)
            if clip:
                self._notify("highlight_created", clip)

    async def reset_usage(self) -> None:
        """Discard elapsed time before the reset, including the current partial checkpoint."""
        async with self._meter_lock:
            self._day = self.now().date()
            async with self.sessions.begin() as db:
                self._profile = (await db.scalars(update(DeviceProfile).where(
                    DeviceProfile.device_id == self.device_id,
                ).values(used_seconds_today=0, last_reset_date=self._day)
                    .returning(DeviceProfile))).one()
                db.expunge(self._profile)
            self._meter = asyncio.get_running_loop().time()
            self._wake_watchdog.set()

    async def _account(self, *, final: bool = False) -> None:
        async with self._meter_lock:
            await self._checkpoint(final)

    async def _checkpoint(self, final: bool) -> None:
        """Charge elapsed connection time once, carrying fractions across checkpoints."""
        tick = asyncio.get_running_loop().time()
        now = self.now()
        elapsed = tick - self._meter
        if self._day != now.date():
            elapsed = min(elapsed, (now - datetime.combine(now.date(), time.min)).total_seconds())
            self._meter = tick - elapsed
            self._day = now.date()
        seconds = math.ceil(elapsed) if final else int(elapsed)
        if final and self._profile.daily_limit_minutes and self._profile.last_reset_date == self._day:
            remaining = self._profile.daily_limit_minutes * 60 - self._profile.used_seconds_today
            seconds = min(seconds, max(0, remaining))
        profile = DeviceProfile
        usage = case((profile.last_reset_date == self._day, profile.used_seconds_today), else_=0)
        async with self.sessions.begin() as db:
            self._profile = (await db.scalars(update(profile).where(
                profile.device_id == self.device_id,
            ).values(used_seconds_today=usage + seconds, last_reset_date=self._day)
                .returning(profile))).one()
            db.expunge(self._profile)
        self._meter += seconds

    async def _watch(self) -> None:
        try:
            while not self._closing:
                self._wake_watchdog.clear()
                now = self.now()
                profile = self._profile
                if reason := access_block(profile, now):
                    await self._stop(reason)
                    return
                tick = asyncio.get_running_loop().time()
                idle = self.config.idle_timeout_seconds - (tick - self._last_input)
                if idle <= 0:
                    await self._stop("idle_timeout")
                    return
                delay = min(5, idle)
                if profile.daily_limit_minutes:
                    left = profile.daily_limit_minutes * 60 - profile.used_seconds_today
                    delay = min(delay, left - (tick - self._meter))
                if profile.curfew_start:
                    bedtime = datetime.combine(now.date(), time.fromisoformat(profile.curfew_start))
                    if bedtime <= now:
                        bedtime += timedelta(days=1)
                    delay = min(delay, (bedtime - now).total_seconds())
                # Wake on close without cancelling a SQLite commit in progress.
                try:
                    await asyncio.wait_for(self._wake_watchdog.wait(), timeout=max(0, delay))
                except TimeoutError:
                    await self._account()
        finally:
            if not self._closing:
                await self.close()

    async def close(self) -> None:
        await self._stop()

    async def _stop(self, reason: str | None = None, detail: str = "") -> None:
        if not self._closing:
            self._wake_watchdog.set()
            self._closing = asyncio.create_task(self._shutdown(asyncio.current_task(), reason, detail))
        await asyncio.shield(self._closing)

    async def _shutdown(self, caller: asyncio.Task, reason: str | None, detail: str) -> None:
        try:
            self.pacing = None
            self._reset_input()
            self._turns.clear()
            tasks = [t for t in (self._reader, self._watchdog) if t and t is not caller]
            if self._reader in tasks:
                self._reader.cancel()
            if self.session:
                # A lost socket must not prevent metering, alert logging or local cleanup.
                if self._active is not None:
                    try:
                        await self.session.cancel_response()
                    except Exception as exc:
                        logger.warning("Upstream cancellation failed (%s)", type(exc).__name__)
                try:
                    await self.session.close()
                except Exception as exc:
                    logger.warning("Upstream close failed (%s)", type(exc).__name__)
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.session:
                await self._account(final=True)
            await asyncio.gather(*self._writes)
            if reason:
                async with self.sessions() as db:
                    await log_event(db, self.device_id, reason, detail or reason, self.now())
                if reason in ("safety_input", "safety_output"):
                    self._notify("safety_alert", {"event_type": reason, "detail": detail})
            if self._active is not None:
                await self.on_event({"type": "tts", "state": "stop", "discard_audio": True})
            if reason:
                block = "safety" if reason.startswith("safety_") else reason
                message = ("我在这里陪你。请马上找身边信任的大人一起聊聊，好吗？"
                           if block == "safety" else "Let's take a little break.")
                await self.on_event({"type": "blocked", "reason": block, "message": message})
        finally:
            self.closed.set()
