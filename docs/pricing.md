# Pricing, Plans & Value

myBurnRate never invents a dollar amount. Every displayed figure is billed-exact, a published-rate equivalent (`≈`), operator-configured subscription proration, a labeled forecast, or unavailable (`—`).

Runtime authority is the packaged effective-dated YAML catalog under `pricing/`, evaluated by `PricingEngine` (`effective_to` is exclusive: `when < effective_to`).

## Methodology

One rule produces every token count and API-equivalent dollar figure across the HUD, hero total, burn rate, weekly share card, and analytics:

1. **Unit = one model request.** Claude Code and Codex record one request each; OpenCode records a step; Grok Build records per-call lines in `unified.jsonl` and completed turns in `updates.jsonl` (covered calls fold into the completed turn so each request counts once; incomplete turns keep their call rows).
2. **Tokens = fresh input + cache reads + cache writes + output.** Reasoning counts once inside output: Claude, Codex, and Grok already include it there; OpenCode Go and DeepSeek report it separately, so it is added. Cache reads and 1-hour cache writes are subsets, never added twice.
3. **Value = published API list price effective when the request ran,** applying every published modifier supported by telemetry: long-context tiers per request (OpenAI > 272K, xAI ≥ 200K, Meta Muse Ember > 200K, Claude Haiku 5.5 > 100K), 5-minute vs. 1-hour cache-write rates, and weekday UTC peak hours (DeepSeek V4.1 Flash and V4 Pro: 01:00–04:00 and 06:00–10:00 UTC, Monday–Friday).
4. **Authoritative provider charge wins over the card.** OpenRouter's billed cost through Traycer, OpenAI/Anthropic admin cost reports, and Grok Build's `costUsdTicks` (1 USD = `10^10` ticks, summed per call by Grok Build before turn aggregation) take precedence over re-pricing the summed turn.
5. **A tool's own local estimate never outranks a card.** OpenCode's per-step `cost` omits peak hours and is used only when no YAML card exists and token telemetry is complete.
6. **Missing components are never zero.** Incomplete observations retain measured tokens while computed value stays unavailable (an unknown cache split is never billed as fresh input). When other events in the window have reliable values, the subtotal renders as a known floor (`≥`); when none do, it renders as `—`. A genuine measured zero remains `$0`.
7. **Revaluation & time boundaries.** Adding a dated price card revalues previously unpriced events automatically across totals, models, and repo breakdowns. A request belongs to its completion instant; "Today" starts at local midnight (`SPEND_TIMEZONE`), whereas rolling windows use elapsed UTC seconds.

## Exact, derived, unpriced & `$0`

Invoice-exact spend (`usage_events.is_exact = 1`) requires **both**:

1. `source` in `codex_local`, `openai_admin`, `claude_local`, `anthropic_admin`
2. A matching YAML card with `exactness: exact`

Everything else priced from a card is **derived** (`≈` — a published-rate equivalent, not a bill). Owner-asserted cards (such as Codex preview/auto-review IDs without an official price page yet) must set `exactness: derived`, `source_policy: owner-asserted`, and a `source_note`.

| State | Display & behavior |
| --- | --- |
| Priced + exact source + exact card | Plain currency |
| Priced + derived card | `≈` published-rate equivalent |
| Mixed priced + unpriced / incomplete | Partial known subtotal (`≥`) with unpriced models named |
| Unpriced model / expired promo window | Stored in `unpriced_usage_events`; spend stays `—` (never `$0`) |
| Measured zero (priced model, 0 tokens or genuine `$0` card) | `$0` |

Run a read-only audit of all recorded model IDs and historical rate coverage:

```powershell
python -m spend_app.pricing_audit --database "C:\path\to\spend.db"
```

The audit never migrates the database, calls a network endpoint, or fills in an unknown price.

## What each money field & cache metric means

| Field | Includes | Excludes |
| --- | --- | --- |
| **Billed-exact / published-rate value** | YAML-priced or provider-billed usage | Subscription fees, forecasts |
| **Today / burn rate / usage value** | Exact + published-rate equivalent usage | Subscription proration (not an invoice) |
| **Effective cost / 1M tokens** | Measured token classes with reliable pricing | Unpriced tokens, subscriptions |
| **Cache hit rate** | `cache_read_input / total_input` (writes and output excluded) | Incomplete telemetry (renders `—`, never estimated) |
| **Cache savings** | Per-event no-cache counterfactual minus actual cached-input cost | Blended averages; renders `—` if any cached event is unpriced or incomplete |
| **Forecast** | Labeled projection from paced usage | Complete projection when pricing is incomplete (becomes a known-spend floor) |

Anthropic 5-minute and 1-hour cache writes use separate YAML rates when reported. OpenAI cache writes follow the 1.25× uncached-input convention. Providers with no separately billed cache-write class store `0` ("not billed", not "unknown").

## Packaged price cards

Each file under `pricing/` declares `provider`, `exactness`, and effective-dated rows with an HTTPS `source_url` from an official provider host (third-party aggregators are not rate authorities; Requesty is forbidden).

| File | Exactness | Typical coverage |
| --- | --- | --- |
| `pricing/openai.yaml` | exact | Codex Desktop, OpenAI Admin |
| `pricing/anthropic.yaml` | exact | Claude Code, Anthropic Admin |
| `pricing/openai-auto-review.yaml` | derived *(owner-asserted)* | Codex auto-review IDs without a published price page |
| `pricing/openai-daybreak.yaml` | derived *(owner-asserted)* | Codex CLI Daybreak preview ID |
| `pricing/deepseek.yaml` | derived | DeepSeek API (incl. weekday UTC `peak_hours_utc` 2× on V4.1 Flash / V4 Pro) |
| `pricing/google.yaml` | derived | Antigravity Gemini API-equivalent (`ai.google.dev`) |
| `pricing/inception.yaml` | derived | Inception Mercury models |
| `pricing/meta.yaml` | derived | Muse Code (`dev.meta.ai`, incl. >200K long-context tier) |
| `pricing/opencode-go.yaml` | derived | OpenCode Go & Go Plus (incl. DeepSeek peak hours) |
| `pricing/openrouter.yaml` | derived | OpenRouter-listed models; promo rows close on `effective_to` |
| `pricing/xai.yaml` | derived | SuperGrok / Grok Build at published xAI API rates |
| `pricing/zai.yaml` | derived | OpenCode / ZCode Z.AI Coding Plan (credits ≠ invoice USD) |
| `pricing/cursor.yaml` | derived | Legacy backup compatibility only (Cursor is no longer collected) |

Rates change; read each YAML file's `source_url` for current published numbers.

## Configured subscriptions

Fresh `burnrate init` creates no seeded subscriptions. Manage plans in the desktop app (**Settings → Plans** or **Manage** on the Plans card) or via the CLI:

```powershell
burnrate subscription add --tool-key claude-code --name "Claude Code" --amount-usd 20 --cadence monthly --start-date 2026-09-01
burnrate subscription list
burnrate subscription apply --json '{"action": ...}'
```

- **Effective-dated nonoverlapping terms:** Every logical plan has an ID, version, and nonoverlapping terms. `start_date` and `end_date` (last active day) are both **inclusive**: a new term starting Sep 15 closes its predecessor on Sep 14; ending a plan today moves it to **Ended plans** while keeping charges through today.
- **Change price vs. Correct:** Use **Change price** for a real price change going forward (preserves earlier terms). Use **Correct** to fix a historical typo after reviewing the server-generated before/after preview and affected-day count. Permanent deletion is intentionally unavailable; stale edits receive a conflict until reloaded. **Correct** on an ended plan shows its last active day: keep it and the plan stays ended, or empty it to make the plan active again (over the API, confirm with the `preview_token` of the preview's `reopen` entry).
- **Not a provider cancellation:** Ending a plan in myBurnRate never cancels your subscription with the vendor. Pay-as-you-go balances (OpenRouter, DeepSeek) set `is_payg=1` and never invent a plan cap.
- **Hub plan adoption:** Signing in to a hub imports each dated local plan once so the hub owns the shared plan history. Subsequent sign-ins preserve hub edits and refresh linked local copies.

## Plans and value

Plans & Value (`/api/subscriptions/value` and the desktop Plans tab) places **calendar-prorated configured plan cost** beside **API-equivalent reference usage** over the exact same half-open UTC interval `[start_utc, end_utc)` in `SPEND_TIMEZONE`:

- **`this_month`:** Local month-start (`00:00` on the 1st) through `asOf` (month-to-date, never mixed with a full-month plan fee).
- **`last_month`:** Full previous local calendar month.

### Proration & grouping rules

- **Exact `Decimal` calendar proration:** Each intersecting local day contributes `daily_rate × (overlap_seconds / day_duration_seconds)` using the day's real length across DST transitions (23, 24, or 25 hours). Daily rates divide by actual calendar days in that month, calendar quarter, or year (365/366).
- **Tool grouping:** Plans sharing inseparable telemetry form **one group** — **OpenCode and ZCode** share canonical tool key `opencode`, and legacy `cursor` plans group into `grok`. Group cost sums contributing accruals; each eligible event is matched to the **union** of active intervals and counted **once**. Usage outside configured plans appears under **Unassigned / no configured plan**.
- **Reference value exclusions:** Admin/invoice streams (`openai_admin`, `anthropic_admin`, `provider_cost_buckets`), configured plan fees, and unpriced/incomplete events are excluded from the reference-value numerator.

### Reference-value multiple

$$\text{multiple} = \frac{\text{reference value}}{\text{positive configured accrued group cost}}$$

This shows how recorded API-equivalent consumption compares to the fixed plan price accrued over the **same** interval — it is **not** ROI, cash saved, profit, or a cancel/downgrade recommendation.

| Condition | Display |
| --- | --- |
| Complete positive value ÷ complete positive cost | Exact ratio (e.g., `30.00×`) |
| Partial positive value ÷ complete positive cost | Qualified lower bound (e.g., `≥ 30.00×`) |
| Zero/missing cost, no priced usage, or incompatible scope | Unavailable with reason — never `∞` or fake `0×` |

### Pricing coverage vs. collection evidence

These two signals are never collapsed:

- **Pricing coverage** asks: of the usage *recorded* for this group, how much could be valued at documented rates (complete, partial with named unpriced models, or unavailable)?
- **Collection evidence** asks: does source health for the group's relevant tools suggest history was actively captured (fresh, stale, partial, disabled, or failing)? Unrelated source failures never taint another group, and **Last month** collection health is a current snapshot rather than proof of past completeness.

Each group's **"Why this number?"** breakdown lists exact period bounds, contributing plans and accrual math, included tools, unpriced gaps, source freshness, and the multiple formula.

## Adding a dated price revision

1. Confirm an official `https://` source URL (or `source_policy: owner-asserted` + `source_note` for derived-only cards).
2. Close the previous row with exclusive `effective_to` equal to the new row's `effective_from` (never back-date or silently extend an expired promo).
3. Add an offline fixture test covering the boundary (see [CONTRIBUTING.md](../CONTRIBUTING.md)).
