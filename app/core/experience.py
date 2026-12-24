"""Anonymous single-worker counters. No device identifiers, transcripts or audio."""
from collections import Counter, deque
from contextvars import ContextVar
from math import ceil
from statistics import median

from app.core.pcm import WINDOW, MIN_RMS

current = ContextVar("experience", default=None)


def voiced_ms(pcm):
    samples = memoryview(pcm).cast("h")
    voiced = 0
    for i in range(0, len(samples), WINDOW):
        part = samples[i:i + WINDOW]
        if sum(s * s for s in part) >= len(part) * MIN_RMS ** 2:
            voiced += len(part)
    return voiced / 16


def quote(model, voice, usage, beijing):
    """Beijing public list prices per million tokens. See README for scope and sources."""
    prefix = "input" if voice else "prompt"
    suffix = "output" if voice else "completion"
    inp, out = (usage.get(k + "_tokens") for k in (prefix, suffix))
    if not all(type(n) is int and n >= 0 for n in (inp, out)):
        return 0, None
    total = inp + out
    if beijing and not voice and model == "qwen3.6-flash" and inp <= 256000:
        return total, (inp * 1.2 + out * 7.2) / 1e6
    if beijing and voice:
        parts = []
        for key, count in (("input", inp), ("output", out)):
            detail = usage.get(key + "_tokens_details") or usage.get(key + "_token_details")
            if not isinstance(detail, dict):
                return total, None
            # Bailian omits a zero modality. Accept only reconciled subtotals.
            a, t = detail.get("audio_tokens", 0), detail.get("text_tokens", 0)
            if not all(type(n) is int and n >= 0 for n in (a, t)) or a + t != count:
                return total, None
            parts.extend((a, t))
        if model == "qwen3.5-omni-flash-realtime":
            rates = (27, 3.3, 107, 0 if parts[2] else 20)
        elif model == "qwen3.8-omni-flash-realtime":
            rates = (6, 1.5, 12, 4.5)
        else:
            return total, None
        return total, sum(n * rate for n, rate in zip(parts, rates)) / 1e6
    return total, None


class Experience:
    def __init__(self):
        self.counts = Counter()
        self.latency = deque(maxlen=200)
        self.confirmed = deque(maxlen=32)

    def bill(self, model, voice, usage, beijing):
        kind = "voice" if voice else "memory"
        tokens, cost = quote(model, voice, usage if isinstance(usage, dict) else {}, beijing)
        self.counts[kind + "_calls"] += 1
        self.counts[kind + "_tokens"] += tokens
        if cost is None:
            self.counts["unpriced"] += 1
        else:
            self.counts["priced"] += 1
            self.counts["yuan"] += cost

    def snapshot(self):
        c = self.counts
        times = sorted(self.latency)
        return {
            **{k: c[k] for k in ("pairs", "voice_calls", "voice_tokens", "memory_calls",
                                  "memory_tokens", "unpriced", "priced", "continuations",
                                  "summaries_pending", "summaries_done", "summaries_failed", "summaries_skipped")},
            "estimated_yuan": round(c["yuan"], 6) if c["priced"] else None,
            "child_seconds": round(c["child_ms"] / 1000, 2),
            "agent_seconds": round(c["agent_ms"] / 1000, 2),
            "samples": len(times), "p50_ms": median(times) if times else None,
            "p95_ms": times[ceil(len(times) * .95) - 1] if times else None,
            "within_second": sum(t <= 1000 for t in times),
        }
