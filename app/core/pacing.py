"""Turn timing only. No lexical teaching rules or local speech models."""
import asyncio
import re
from collections import deque

from app.core.safety import high_risk
from app.realtime.base import (
    AudioCommitted, AudioDelta, ErrorEvent, ResponseDone, SpeechStarted, TranscriptDelta, UserTranscript,
)


def unfinished(text: str) -> bool:
    # ASR often punctuates fragments as sentences. Cues only delay handover.
    if text.rstrip().endswith(("…", "...", "，", ",")):
        return True
    tail = text.casefold().rstrip(" .!?。！？")
    return bool(re.search(
        r"(?:\b(?:um+|uh+|erm+|a|an|the|i|my|because|and|to|i want|i need|let me think)"
        r"|那个|嗯+|我想|让我想想|我要|然后|就是)$", tail))


class Pacing:
    """One instance per listen.start, with bounded output buffering per speculative reply."""
    def __init__(self, base_ms: int):
        self.base = self.target = base_ms
        self.early = False
        self.finished = None
        self.turn_id = None
        self.deadline = 0.0
        self.fragment = False
        self.started = False
        self.queue = deque()
        self.bytes = 0
        self.text = ""

    def next_threshold(self):
        if self.early:
            self.target = max(self.base, 650)
        elif self.target > self.base:
            self.target = max(self.base, 350 if self.target > 350 else self.base)
        self.early = False
        return self.target

    def reset(self):
        self.queue.clear()
        self.text = ""
        self.bytes = 0
        self.turn_id = None
        self.deadline = 0.0
        self.fragment = self.started = False

    def defer(self, event, now):
        if isinstance(event, (SpeechStarted, AudioCommitted)):
            if self.turn_id is not None and not self.started:
                self.early = True
            self.reset()
            if isinstance(event, AudioCommitted):
                self.turn_id = event.turn_id
                self.committed = now
                # Overlap ASR with model generation, never wait indefinitely for ASR.
                self.deadline = now + 0.32
            return False
        if isinstance(event, ErrorEvent) or event.turn_id != self.turn_id or self.started:
            return False
        if isinstance(event, UserTranscript):
            self.fragment = unfinished(event.text)
            self.deadline = self.committed + max(0, 2.55 - self.target / 1000) if self.fragment else 0.0
            return False
        if isinstance(event, ResponseDone):
            self.finished = event.turn_id
        if isinstance(event, ResponseDone) and event.status != "completed":
            self.early = True
            self.reset()
            return False
        if self.deadline > now or self.queue:
            if isinstance(event, TranscriptDelta):
                self.text += event.text
                if high_risk(self.text):
                    # Pass the full risky text straight to the ordinary safety path.
                    self.queue.clear()
                    self.deadline = 0
                    self.queue.append(TranscriptDelta(self.text, self.turn_id))
                    return True
            if isinstance(event, AudioDelta):
                self.bytes += len(event.audio)
            self.queue.append(event)
            if self.bytes >= 960000 or len(self.queue) >= 1024 or len(self.text) >= 4096:
                self.deadline = 0
            return True
        self.started = True
        return False


async def paced_events(source, current):
    """Never sleep in the upstream reader. Keep handling safety, cancellation and new speech."""
    stream = aiter(source)
    pending = None
    clock = asyncio.get_running_loop().time
    try:
        while True:
            policy = current()
            if policy and policy.queue:
                if pending is None:
                    pending = asyncio.ensure_future(anext(stream))
                wait = max(0, policy.deadline - clock())
                if wait and not pending.done():
                    await asyncio.wait([pending], timeout=wait)
                if current() is not policy:
                    continue
                if not pending.done() or not wait:
                    policy.started = True
                    while policy.queue and current() is policy:
                        yield policy.queue.popleft()
                    continue
            try:
                if pending is not None:
                    event = await pending
                    pending = None
                else:
                    event = await anext(stream)
            except StopAsyncIteration:
                return
            policy = current()
            if policy is None or not policy.defer(event, clock()):
                yield event
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
