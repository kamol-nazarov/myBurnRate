"""Exact, optional credit measurements carried separately from dollar estimates.

Only the three allowlisted scalar fields travel between machines. Store decimal
strings to retain the source precision and use null for any absent measurement.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

QODER_USD_PER_CREDIT = Decimal(20) / Decimal(1500)


def _amount(raw: object) -> Decimal | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str, Decimal)):
        return None
    try:
        number = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    if (
        not number.is_finite()
        or not 0 <= number <= 10**12
        or number.as_tuple().exponent < -18
    ):
        return None
    return Decimal(0) if not number else number


@dataclass(frozen=True)
class CreditProvenance:
    billable: bool | None
    credits: Decimal | None
    original_credits: Decimal | None

    @property
    def list_credits(self) -> Decimal:
        return self.original_credits or self.credits or Decimal(0)

    @property
    def billed_credits(self) -> Decimal | None:
        if self.billable is None:
            return None
        return self.credits if self.billable else Decimal(0)

    @property
    def list_value_usd(self) -> Decimal:
        return self.list_credits * QODER_USD_PER_CREDIT

    @property
    def billed_value_usd(self) -> Decimal | None:
        amount = self.billed_credits
        return None if amount is None else amount * QODER_USD_PER_CREDIT

    def encode(self) -> str | None:
        if self.credits is None and self.original_credits is None:
            return None
        return json.dumps(
            [
                self.billable,
                *(
                    format(n, "f") if n is not None else None
                    for n in (self.credits, self.original_credits)
                ),
            ],
            separators=(",", ":"),
        )


def credit_provenance(usage: dict) -> CreditProvenance:
    flag = usage.get("billable")
    return CreditProvenance(
        flag if isinstance(flag, bool) else None,
        _amount(usage.get("credits")),
        _amount(usage.get("original_credits")),
    )


def decode_credit(raw: object) -> CreditProvenance | None:
    if not isinstance(raw, str) or len(raw) > 100:
        return None
    try:
        values = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(values, list) or len(values) != 3:
        return None
    flag, credits, original = values
    if flag is not None and not isinstance(flag, bool):
        return None
    value = CreditProvenance(flag, _amount(credits), _amount(original))
    # Reject arbitrary text, numeric coercions and noncanonical encodings.
    return value if value.encode() == raw else None


def reconcile_credit(
    readings: list[tuple[datetime, CreditProvenance, bool]],
) -> tuple[datetime, CreditProvenance, bool]:
    """Resolve one call, keeping list and billed quantities distinct.

    Smaller interim list values are superseded. Join complementary fields
    only at the same observation time. A contradictory reading is sticky
    across replay. Only a later complete measurement can resolve it.
    """
    listed = max(c.list_credits for _, c, _ in readings)
    batches = {}
    for at, credit, conflict in readings:
        batches.setdefault(at, []).append((credit, conflict))

    def candidates():
        for at, batch in batches.items():
            same = [(c, bad) for c, bad in batch if c.list_credits == listed]
            if not same:
                continue
            # A different explicit list price identifies an interim frame.
            # A charge-only frame can complete a list-only observation.
            if not any(c.credits is not None for c, _ in same):
                same.extend(
                    (c, bad)
                    for c, bad in batch
                    if c.original_credits is None and c.credits is not None
                )
            flags = {c.billable for c, _ in same if c.billable is not None}
            amounts = {c.credits for c, _ in same if c.credits is not None}
            conflict = any(bad for _, bad in same) or len(flags) > 1 or len(amounts) > 1
            # Equivalent decimals can carry different trailing zeros. Prefer
            # the most precise representation regardless of input order.
            original = min(
                (c.original_credits for c, _ in same if c.original_credits is not None),
                key=lambda n: n.as_tuple().exponent,
                default=None,
            )
            amount = min(
                (c.credits for c, _ in same if c.credits is not None),
                key=lambda n: n.as_tuple().exponent,
                default=None,
            )
            value = CreditProvenance(
                None if conflict else next(iter(flags), None),
                None if conflict and original else amount,
                original,
            )
            yield at, value, conflict

    return max(
        candidates(), key=lambda r: (r[2] or r[1].billed_credits is not None, r[0])
    )
