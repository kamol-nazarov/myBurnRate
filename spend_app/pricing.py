from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
import hashlib
from pathlib import Path

import yaml


MILLION = Decimal("1000000")

_EXACTNESS_VALUES = ("exact", "derived")
_SOURCE_POLICY_VALUES = ("official", "owner-asserted")
_OFFICIAL_SOURCE_PREFIXES = (
    "https://www.inceptionlabs.ai/",
    "https://developers.openai.com/",
    "https://platform.claude.com/",
    "https://cursor.com/",
    "https://docs.x.ai/",
    "https://docs.z.ai/",
    "https://openrouter.ai/",
    "https://opencode.ai/",
    "https://ai.google.dev/",
    "https://api-docs.deepseek.com/",
    "https://dev.meta.ai/",
    "https://research.meta.ai/",
)
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class UnpricedModelError(LookupError):
    pass


class UncertainAggregatePriceError(UnpricedModelError):
    """The card is available, but the bucket cannot prove a request tier."""


@dataclass(frozen=True)
class Price:
    model_key: str
    input_per_mtok: Decimal
    cached_input_per_mtok: Decimal
    cache_write_per_mtok: Decimal
    cache_write_1h_per_mtok: Decimal | None
    output_per_mtok: Decimal
    long_context_threshold: int | None
    long_input_multiplier: Decimal
    long_output_multiplier: Decimal
    effective_from: datetime
    effective_to: datetime | None
    source_url: str
    aliases: tuple[str, ...]
    provider: str
    is_exact: bool
    long_context_inclusive: bool = False
    # Anthropic Haiku 5.5 counts cache writes in the prompt length. Other
    # cards keep the historical check, which uses stored input tokens only.
    long_context_includes_cache_writes: bool = False
    # True when the card comes from a document declaring
    # `source_policy: owner-asserted`: the product owner vouches for the
    # figures and the source_url is not an official provider page. Only
    # allowed with `exactness: derived`.
    owner_asserted: bool = False
    # Time-of-day pricing ("peak hours"): every token class is multiplied by
    # peak_multiplier when a request runs inside one of the half-open UTC hour
    # ranges on one of the weekdays (0 = Monday).
    peak_hours_utc: tuple[tuple[int, int], ...] = ()
    peak_weekdays: frozenset[int] = frozenset()
    peak_multiplier: Decimal = Decimal(1)

    def is_peak(self, occurred_at: datetime) -> bool:
        if not self.peak_hours_utc:
            return False
        when = occurred_at.astimezone(UTC)
        return when.weekday() in self.peak_weekdays and any(
            start <= when.hour < end for start, end in self.peak_hours_utc
        )


def _parse_peak(row: dict, *, label: str, path: Path) -> dict:
    hours = row.get("peak_hours_utc")
    if hours is None:
        if row.get("peak_weekdays") is not None or row.get("peak_multiplier") is not None:
            raise ValueError(f"{path}: {label} peak_weekdays/peak_multiplier need peak_hours_utc")
        return {}
    ranges = []
    for item in hours:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError(f"{path}: {label} peak_hours_utc entries must be [start, end] hours")
        start, end = int(item[0]), int(item[1])
        if not 0 <= start < end <= 24:
            raise ValueError(f"{path}: {label} peak hour range {item!r} must satisfy 0 <= start < end <= 24")
        ranges.append((start, end))
    days = row.get("peak_weekdays")
    if not days:
        raise ValueError(f"{path}: {label} peak_hours_utc needs peak_weekdays")
    try:
        weekdays = frozenset(_WEEKDAYS.index(str(day).strip().lower()[:3]) for day in days)
    except ValueError as exc:
        raise ValueError(f"{path}: {label} peak_weekdays must be weekday names, got {days!r}") from exc
    multiplier = _parse_decimal(row.get("peak_multiplier"), field="peak_multiplier", label=label, path=path)
    if multiplier <= 0:
        raise ValueError(f"{path}: {label} peak_multiplier must be positive")
    return {"peak_hours_utc": tuple(ranges), "peak_weekdays": weekdays, "peak_multiplier": multiplier}


def _parse_time(value: object, *, field: str, path: Path) -> datetime:
    if value is None:
        raise ValueError(f"{path}: missing required {field}")
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{path}: invalid {field}: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_optional_time(value: object, *, field: str, path: Path) -> datetime | None:
    if value is None:
        return None
    return _parse_time(value, field=field, path=path)


def _parse_decimal(value: object, *, field: str, label: str, path: Path) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except ArithmeticError as exc:
        raise ValueError(f"{path}: {label} has invalid {field}: {value!r}") from exc
    if not parsed.is_finite():
        raise ValueError(f"{path}: {label} {field} must be finite, got {parsed}")
    if parsed < 0:
        raise ValueError(f"{path}: {label} {field} must be nonnegative, got {parsed}")
    return parsed


def _validate(prices: tuple[Price, ...]) -> None:
    canonical_keys = {price.model_key for price in prices}
    by_model: dict[str, list[Price]] = {}
    alias_owners: dict[str, list[Price]] = {}
    for price in prices:
        if price.effective_to is not None and price.effective_to <= price.effective_from:
            raise ValueError(
                f"model {price.model_key!r} has an invalid effective interval: "
                f"effective_to {price.effective_to.isoformat()} must be after "
                f"effective_from {price.effective_from.isoformat()}"
            )
        if price.long_context_threshold is not None and price.long_context_threshold <= 0:
            raise ValueError(
                f"model {price.model_key!r} long_context_threshold must be positive, "
                f"got {price.long_context_threshold}"
            )
        if price.effective_from > datetime.now(UTC) and not any(
            price.source_url.startswith(prefix) for prefix in _OFFICIAL_SOURCE_PREFIXES
        ):
            raise ValueError(
                f"model {price.model_key!r} future-dated revision must name the official "
                "announcement that fixes the date"
            )
        by_model.setdefault(price.model_key, []).append(price)
        for alias in price.aliases:
            if alias in canonical_keys:
                raise ValueError(
                    f"alias {alias!r} collides with a canonical model_key of "
                    f"{price.model_key!r}"
                )
            alias_owners.setdefault(alias, []).append(price)
    for model_key, revisions in by_model.items():
        revisions.sort(key=lambda price: price.effective_from)
        for current, following in zip(revisions, revisions[1:]):
            if current.effective_to is None or following.effective_from < current.effective_to:
                raise ValueError(
                    f"model {model_key!r} has overlapping revisions: "
                    f"{current.effective_from.isoformat()}.."
                    f"{current.effective_to.isoformat() if current.effective_to else 'open'} "
                    f"overlaps revision effective from {following.effective_from.isoformat()}"
                )
    for alias, owners in alias_owners.items():
        owners.sort(key=lambda price: price.effective_from)
        for current, following in zip(owners, owners[1:]):
            if current.effective_to is None or following.effective_from < current.effective_to:
                raise ValueError(
                    f"alias {alias!r} resolves ambiguously between "
                    f"{current.model_key!r} and {following.model_key!r}"
                )


@dataclass(frozen=True)
class _PricingSnapshot:
    prices: tuple[Price, ...]
    index: dict[str, tuple[Price, ...]]
    single_open: dict[str, Price]


class PricingEngine:
    def __init__(self, prices: list[Price]) -> None:
        price_tuple = tuple(prices)
        _validate(price_tuple)
        # Candidate index by canonical key and alias. resolve() runs once per
        # event during aggregation, so scanning every card per event dominated
        # summary latency.
        index: dict[str, list[Price]] = {}
        for price in price_tuple:
            index.setdefault(price.model_key, []).append(price)
            for alias in price.aliases:
                index.setdefault(alias, []).append(price)
        frozen_index = {key: tuple(value) for key, value in index.items()}
        # Fast path for the common case: a model key/alias with a single open-ended revision.
        single_open: dict[str, Price] = {
            key: entries[0]
            for key, entries in frozen_index.items()
            if len(entries) == 1 and entries[0].effective_to is None
        }
        self._snapshot = _PricingSnapshot(
            prices=price_tuple,
            index=frozen_index,
            single_open=single_open,
        )
        self._is_snapshot_view = False

    @property
    def prices(self) -> tuple[Price, ...]:
        return self._snapshot.prices

    @property
    def _index(self) -> dict[str, tuple[Price, ...]]:
        return self._snapshot.index

    @property
    def _single_open(self) -> dict[str, Price]:
        return self._snapshot.single_open

    def snapshot_engine(self) -> "PricingEngine":
        """Return an immutable PricingEngine pinned to the current snapshot."""
        snap = self._snapshot
        cached = getattr(self, "_snapshot_view_cache", None)
        if cached is not None and cached._snapshot is snap:
            return cached
        view = PricingEngine.__new__(PricingEngine)
        view._snapshot = snap
        view._is_snapshot_view = True
        view._snapshot_view_cache = view
        self._snapshot_view_cache = view
        return view

    def replace_with(self, other: "PricingEngine") -> None:
        """Atomically swap the active pricing table with a non-empty replacement."""
        if getattr(self, "_is_snapshot_view", False):
            raise RuntimeError("Cannot mutate an immutable pricing snapshot view.")
        if not isinstance(other, PricingEngine):
            raise TypeError("other must be a PricingEngine")
        new_snapshot = other._snapshot
        if not new_snapshot.prices:
            raise ValueError("Refusing to replace pricing with empty rate table.")
        self._snapshot = new_snapshot

    @classmethod
    def load(cls, directory: Path) -> "PricingEngine":
        prices: list[Price] = []
        for path in sorted(Path(directory).glob("*.yaml")):
            document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            provider = str(document.get("provider") or "").strip()
            if not provider:
                raise ValueError(f"{path}: missing required top-level 'provider'")
            exactness = str(document.get("exactness") or "").strip()
            if exactness not in _EXACTNESS_VALUES:
                raise ValueError(
                    f"{path}: 'exactness' must be one of {_EXACTNESS_VALUES}, got {exactness!r}"
                )
            is_exact = exactness == "exact"
            source_policy = str(document.get("source_policy") or "official").strip()
            if source_policy not in _SOURCE_POLICY_VALUES:
                raise ValueError(
                    f"{path}: 'source_policy' must be one of {_SOURCE_POLICY_VALUES}, "
                    f"got {source_policy!r}"
                )
            owner_asserted = source_policy == "owner-asserted"
            if owner_asserted and is_exact:
                raise ValueError(
                    f"{path}: 'source_policy: owner-asserted' requires 'exactness: derived'; "
                    "owner-asserted figures are never exact"
                )
            for row in document.get("prices") or []:
                label = f"[{row.get('model_key', '?')}]"
                cache_write_1h = row.get("cache_write_1h_per_mtok")
                threshold = row.get("long_context_threshold")
                prices.append(
                    Price(
                        model_key=str(row["model_key"]),
                        input_per_mtok=_parse_decimal(
                            row["input_per_mtok"], field="input_per_mtok", label=label, path=path
                        ),
                        cached_input_per_mtok=_parse_decimal(
                            row["cached_input_per_mtok"],
                            field="cached_input_per_mtok",
                            label=label,
                            path=path,
                        ),
                        cache_write_per_mtok=_parse_decimal(
                            row["cache_write_per_mtok"],
                            field="cache_write_per_mtok",
                            label=label,
                            path=path,
                        ),
                        cache_write_1h_per_mtok=(
                            _parse_decimal(
                                cache_write_1h,
                                field="cache_write_1h_per_mtok",
                                label=label,
                                path=path,
                            )
                            if cache_write_1h is not None
                            else None
                        ),
                        output_per_mtok=_parse_decimal(
                            row["output_per_mtok"], field="output_per_mtok", label=label, path=path
                        ),
                        long_context_threshold=(
                            int(threshold) if threshold is not None else None
                        ),
                        long_input_multiplier=_parse_decimal(
                            row.get("long_input_multiplier", 1),
                            field="long_input_multiplier",
                            label=label,
                            path=path,
                        ),
                        long_output_multiplier=_parse_decimal(
                            row.get("long_output_multiplier", 1),
                            field="long_output_multiplier",
                            label=label,
                            path=path,
                        ),
                        effective_from=_parse_time(
                            row.get("effective_from"), field="effective_from", path=path
                        ),
                        effective_to=_parse_optional_time(
                            row.get("effective_to"), field="effective_to", path=path
                        ),
                        source_url=_require_source_url(
                            row, label=label, path=path, owner_asserted=owner_asserted
                        ),
                        aliases=tuple(str(alias) for alias in row.get("aliases", []) or []),
                        provider=provider,
                        is_exact=is_exact,
                        long_context_inclusive=bool(row.get("long_context_inclusive", False)),
                        long_context_includes_cache_writes=bool(
                            row.get("long_context_includes_cache_writes", False)
                        ),
                        owner_asserted=owner_asserted,
                        **_parse_peak(row, label=label, path=path),
                    )
                )
        return cls(prices)

    def resolve(self, model_key: str, occurred_at: datetime) -> Price:
        snap = self._snapshot
        when = occurred_at if occurred_at.tzinfo is UTC else occurred_at.astimezone(UTC)
        single = snap.single_open.get(model_key)
        if single is not None:
            if single.effective_from <= when:
                return single
            raise UnpricedModelError(f"No effective price for {model_key!r} at {when.isoformat()}")
        entries = snap.index.get(model_key)
        if not entries:
            raise UnpricedModelError(f"No effective price for {model_key!r} at {when.isoformat()}")
        best: Price | None = None
        for price in entries:
            if price.effective_from <= when and (price.effective_to is None or when < price.effective_to):
                if best is None or price.effective_from > best.effective_from:
                    best = price
        if best is None:
            raise UnpricedModelError(f"No effective price for {model_key!r} at {when.isoformat()}")
        return best

    def price_and_components(
        self,
        *,
        model_key: str,
        occurred_at: datetime,
        input_tokens: int,
        cached_input_tokens: int,
        cache_write_tokens: int,
        output_tokens: int,
        cache_write_1h_tokens: int = 0,
        request_bucket: bool = False,
        request_count: int | None = None,
    ) -> tuple[Price, dict[str, Decimal], Decimal]:
        if (
            type(input_tokens) is not int or input_tokens < 0
            or type(cached_input_tokens) is not int or cached_input_tokens < 0
            or type(cache_write_tokens) is not int or cache_write_tokens < 0
            or type(cache_write_1h_tokens) is not int or cache_write_1h_tokens < 0
            or type(output_tokens) is not int or output_tokens < 0
        ):
            for name, value in (
                ("input_tokens", input_tokens),
                ("cached_input_tokens", cached_input_tokens),
                ("cache_write_tokens", cache_write_tokens),
                ("cache_write_1h_tokens", cache_write_1h_tokens),
                ("output_tokens", output_tokens),
            ):
                if type(value) is not int or value < 0:
                    raise ValueError(f"{name} must be a nonnegative integer")
        if cached_input_tokens > input_tokens:
            raise ValueError("cached_input_tokens cannot exceed input_tokens")
        if cache_write_1h_tokens > cache_write_tokens:
            raise ValueError("cache_write_1h_tokens cannot exceed cache_write_tokens")
        price = self.resolve(model_key, occurred_at)
        fresh_input = input_tokens - cached_input_tokens
        prompt_tokens = input_tokens + (
            cache_write_tokens if price.long_context_includes_cache_writes else 0
        )
        # The total bounds every request above, but it does not establish its
        # request-length distribution. The aggregate can only select a tier
        # if all possible request lengths have the same effective price.
        first_long = price.long_context_threshold
        if first_long is not None and not price.long_context_inclusive:
            first_long += 1
        is_long = first_long is not None and prompt_tokens >= first_long
        if (
            is_long and request_bucket and request_count != 1
            and (price.long_input_multiplier != 1 or price.long_output_multiplier != 1)
        ):
            raise UncertainAggregatePriceError("Reporting bucket does not determine a request pricing tier.")
        input_multiplier = price.long_input_multiplier if is_long else Decimal(1)
        output_multiplier = price.long_output_multiplier if is_long else Decimal(1)
        if price.peak_hours_utc and price.is_peak(occurred_at):
            input_multiplier *= price.peak_multiplier
            output_multiplier *= price.peak_multiplier
        cache_write_5m_tokens = cache_write_tokens - cache_write_1h_tokens
        cache_write_1h_rate = (
            price.cache_write_per_mtok
            if price.cache_write_1h_per_mtok is None
            else price.cache_write_1h_per_mtok
        )
        return (
            price,
            {
                "fresh_input": Decimal(fresh_input) / MILLION * price.input_per_mtok * input_multiplier,
                "cached_input": Decimal(cached_input_tokens)
                / MILLION
                * price.cached_input_per_mtok
                * input_multiplier,
                "cache_write": (
                    Decimal(cache_write_5m_tokens) / MILLION * price.cache_write_per_mtok
                    + Decimal(cache_write_1h_tokens) / MILLION * cache_write_1h_rate
                )
                * input_multiplier,
                "output": Decimal(output_tokens) / MILLION * price.output_per_mtok * output_multiplier,
            },
            input_multiplier,
        )

    def compute(
        self,
        *,
        model_key: str,
        occurred_at: datetime,
        input_tokens: int,
        cached_input_tokens: int,
        cache_write_tokens: int,
        output_tokens: int,
        cache_write_1h_tokens: int = 0,
        request_bucket: bool = False,
        request_count: int | None = None,
    ) -> Decimal:
        _, comps, _ = self.price_and_components(
            model_key=model_key,
            occurred_at=occurred_at,
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            cache_write_tokens=cache_write_tokens,
            output_tokens=output_tokens,
            cache_write_1h_tokens=cache_write_1h_tokens,
            request_bucket=request_bucket,
            request_count=request_count,
        )
        return comps["fresh_input"] + comps["cached_input"] + comps["cache_write"] + comps["output"]

    def components(
        self,
        *,
        model_key: str,
        occurred_at: datetime,
        input_tokens: int,
        cached_input_tokens: int,
        cache_write_tokens: int,
        output_tokens: int,
        cache_write_1h_tokens: int = 0,
        request_bucket: bool = False,
        request_count: int | None = None,
    ) -> dict[str, Decimal]:
        _, comps, _ = self.price_and_components(
            model_key=model_key,
            occurred_at=occurred_at,
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            cache_write_tokens=cache_write_tokens,
            output_tokens=output_tokens,
            cache_write_1h_tokens=cache_write_1h_tokens,
            request_bucket=request_bucket,
            request_count=request_count,
        )
        return comps


def snapshot_pricing(pricing: PricingEngine | None):
    snapshot_fn = getattr(pricing, "snapshot_engine", None)
    if callable(snapshot_fn):
        return snapshot_fn()
    return pricing


def pricing_digest(pricing) -> str:
    prices = getattr(pricing, "prices", ())
    cached = getattr(pricing, "_content_digest_cache", None)
    if cached is not None and isinstance(prices, tuple) and cached[0] is prices:
        return cached[1]
    digest = hashlib.blake2b(repr(prices).encode("utf-8"), digest_size=8).hexdigest()
    if isinstance(prices, tuple):
        try:
            setattr(pricing, "_content_digest_cache", (prices, digest))
        except (AttributeError, TypeError):
            pass
    return digest


def _require_source_url(
    row: dict, *, label: str, path: Path, owner_asserted: bool = False
) -> str:
    source_url = str(row.get("source_url") or "").strip()
    if not source_url.startswith("https://"):
        raise ValueError(
            f"{path}: {label} source_url must be an official https URL, got {source_url!r}"
        )
    if owner_asserted:
        # The owner vouches for the figures; the URL records where they were
        # seen and a note must say so, but no official-host check applies.
        if not str(row.get("source_note") or "").strip():
            raise ValueError(
                f"{path}: {label} owner-asserted card must carry a source_note "
                "explaining who supplied the figures and when"
            )
        return source_url
    canonical = source_url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    if canonical.endswith("/compare") or "/compare/" in canonical + "/":
        raise ValueError(
            f"{path}: {label} source_url must be the model's own official page, "
            f"not a comparison page: {source_url!r}"
        )
    if not any(source_url.startswith(prefix) for prefix in _OFFICIAL_SOURCE_PREFIXES):
        raise ValueError(
            f"{path}: {label} source_url must be the provider's own official page, got {source_url!r}"
        )
    return source_url
