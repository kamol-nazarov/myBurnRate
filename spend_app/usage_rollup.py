"""Compact, read-only facts for the dashboard. No derived data is written to SQLite."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal

from spend_app.pricing import MILLION
from spend_app.timeutil import epoch_micros, from_epoch_micros

HOUR_US = 3_600_000_000
DAY_US = 24 * HOUR_US


def segments(start, end, revisions, cuts=(), *, analytics=False):
    """Split ordered UTC revisions at the exact chart, rate and calendar cuts.

    Keep the most recent two days hourly for active and late writes. Older
    native and inventory data is grouped by day. The heavier analytical
    counters use six-hour blocks for the rest of the month and week-aligned
    blocks for distant history. Each key retains every intersecting hour's
    own revision, including moves and deletions.
    """
    start_us, end_us = epoch_micros(start), epoch_micros(end)
    edges = {epoch_micros(c) for c in cuts if start < c < end}
    if analytics:
        # The all-time chart's internal cuts move a few seconds at a time.
        # Isolate their hours so the rest of a block can be reused.
        for t in (*edges, start_us, end_us):
            floor = t // HOUR_US * HOUR_US
            if t != floor:
                edges.update((floor, floor + HOUR_US))
    boundaries = sorted(t for t in edges if start_us < t < end_us)
    today = end_us // DAY_US
    # A week that straddles the transition must belong wholly to one tier.
    weekly_until = (today - 120) // 7 * 7
    groups = {}
    for hour, revision in revisions:
        day = hour // 24
        if day >= today - 2:
            width = 1
        elif analytics and day >= today - 35:
            width = 6
        elif analytics and day < weekly_until:
            width = 7 * 24
        else:
            width = 24
        lo = hour // width * width * HOUR_US
        hi = lo + width * HOUR_US
        groups.setdefault((lo, hi), []).append((hour, revision))
    i = 0
    for (lo, hi), stamps in groups.items():
        a, b = max(lo, start_us), min(hi, end_us)
        while i < len(boundaries) and boundaries[i] <= a:
            i += 1
        while a < b:
            stop = min(b, boundaries[i]) if i < len(boundaries) else b
            first, last = a // HOUR_US, (stop - 1) // HOUR_US
            selected = tuple(s for s in stamps if first <= s[0] <= last)
            if selected:
                yield from_epoch_micros(a), from_epoch_micros(stop), selected
            if stop < b:
                i += 1
            a = stop


@dataclass(slots=True)
class CacheReadings:
    """Exact counterfactuals without keeping every priced row.

    Changing a fresh token into a cache hit leaves total input, writes,
    request length and time untouched. The same price tier and multiplier
    apply. Combining adjacent equal discounts preserves the original
    cumulative integer allocation, including when a rate changes mid-window.
    """

    fresh: int = 0
    cached: int = 0
    writes: int = 0
    saved: Decimal | None = Decimal(0)
    missing_fresh_price: bool = False
    runs: list[tuple[int, Decimal]] = field(default_factory=list)

    def _run(self, n, rate):
        if self.runs and self.runs[-1][1] == rate:
            self.runs[-1] = (self.runs[-1][0] + n, rate)
        else:
            self.runs.append((n, rate))

    def add(self, event, fresh):
        cached = event["cached_input_tokens"]
        self.fresh += fresh
        self.cached += cached
        self.writes += event["cache_write_tokens"]
        if not event["telemetry_complete"]:
            self.saved = None
            self.missing_fresh_price = True
            return
        if not (cached or fresh):
            return
        price = event["price"]
        mult = event["_input_multiplier"]
        if price is None or mult is None or event["computed_total"] is None:
            if cached:
                self.saved = None
            if fresh:
                self.missing_fresh_price = True
            return
        discount = (price.input_per_mtok - price.cached_input_per_mtok) * mult / MILLION
        if cached and discount > 0 and self.saved is not None:
            self.saved += discount * cached
        if fresh:
            self._run(fresh, discount)

    def merge(self, other):
        self.fresh += other.fresh
        self.cached += other.cached
        self.writes += other.writes
        self.saved = (
            None
            if self.saved is None or other.saved is None
            else self.saved + other.saved
        )
        self.missing_fresh_price |= other.missing_fresh_price
        for n, rate in other.runs:
            self._run(n, rate)

    def target(self, threshold):
        target = Decimal(str(threshold))
        prompt = self.fresh + self.cached + self.writes
        if not target.is_finite() or not prompt:
            return None
        tokens = int((prompt * target).to_integral_value(rounding=ROUND_CEILING))
        extra = min(self.fresh, max(0, tokens - self.cached))
        if not extra:
            return Decimal(0)
        if self.missing_fresh_price:
            return None
        value = Decimal(0)
        allocated = seen = 0
        for n, rate in self.runs:
            seen += n
            next_count = seen * extra // self.fresh
            value += (next_count - allocated) * rate
            allocated = next_count
        return max(Decimal(0), value)
