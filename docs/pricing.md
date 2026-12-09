# Pricing, Plans & Value

myBurnRate never invents a dollar amount. Every figure is billed-exact, a published-rate equivalent (`≈`), operator-configured subscription proration, a labeled forecast, or unavailable (`—`). Runtime authority is the effective-dated YAML catalog under `pricing/`, evaluated by `PricingEngine` (`effective_to` is exclusive).

## Methodology

One rule produces every token count and API-equivalent dollar figure (HUD, hero total, burn rate, share card, analytics):

1. **Unit = one model request.** Claude Code and Codex record one request each; OpenCode a step; Grok Build per-call lines in `unified.jsonl` and completed turns in `updates.jsonl` (covered calls fold into the turn; incomplete turns keep their calls).
2. **Tokens = fresh input + cache reads + cache writes + output.** Reasoning counts once, inside output: Claude, Codex, Grok, Antigravity and Copilot CLI already include it; OpenCode Go, DeepSeek API and OpenRouter in OpenCode report it separately, so it is added. Cache reads and 1-hour cache writes are subsets, never added twice.
3. **Value = published API list price effective when the request ran,** with every modifier telemetry supports: long-context tiers per request (OpenAI > 272K, xAI ≥ 200K, Meta Muse Ember > 200K, Claude Haiku 5.5 > 100K), 5-minute vs. 1-hour cache-write rates, and weekday UTC peak hours (DeepSeek V4.1 Flash and V4 Pro: 01:00–04:00 and 06:00–10:00 UTC, Mon–Fri).
4. **An authoritative provider charge wins over the card:** OpenRouter's billed cost via Traycer, OpenAI/Anthropic admin cost reports, Grok Build's `costUsdTicks` (1 USD = `10^10` ticks, summed per call before turn aggregation), and GitHub Copilot CLI's embedded `copilotUsage.totalNanoAiu` (1 USD = `10^11` nano-AIU). Qoder credit-only proxied calls (`qmodel_latest` → Qwen4 Max, `mmodel_latest` → MiniMax M4, `xmodel` → MiMo-V2.6-Pro) have zero token counts and value `original_credits` at Qoder's published credit-pack list rate (`$20 / 1,500 credits = $0.013333.../credit`) as a derived (`≈`) list-value equivalent while keeping `billable` / discounted `credits` distinct from list value.
5. **A tool's own estimate never outranks a card.** OpenCode's per-step `cost` omits peak hours and is used only when no card exists and token telemetry is complete.
6. **Missing components are never zero.** Incomplete observations keep measured tokens while value stays unavailable (an unknown cache split is never billed as fresh input). If other events in the window have reliable values the subtotal is a known floor (`≥`); if none do it is `—`. A genuine measured zero stays `$0`.
7. **Revaluation and boundaries.** Adding a dated card revalues earlier unpriced events automatically. A request belongs to its completion instant; "Today" starts at local midnight (`SPEND_TIMEZONE`); rolling windows use elapsed UTC seconds.

## Exact, derived, unpriced & `$0`

Invoice-exact spend (`usage_events.is_exact = 1`) needs **both** a `source` in `codex_local`, `openai_admin`, `claude_local`, `anthropic_admin` **and** a matching card with `exactness: exact`. Everything else priced from a card is **derived** (`≈`, a published-rate equivalent, not a bill). Owner-asserted cards (for example Codex preview IDs with no official price page) must set `exactness: derived`, `source_policy: owner-asserted` and a `source_note`.

| State | Display |
| --- | --- |
| Priced + exact source + exact card | Plain currency |
| Priced + derived card | `≈` published-rate equivalent |
| Mixed priced + unpriced/incomplete | Known subtotal (`≥`) with unpriced models named |
| Unpriced model / expired promo | Stored in `unpriced_usage_events`; `—`, never `$0` |
| Measured zero (priced model, 0 tokens, or a real `$0` card) | `$0` |

Read-only audit of recorded model IDs and rate coverage (never migrates, never calls the network, never fills in a price):

```powershell
python -m spend_app.pricing_audit --database "C:\path\to\spend.db"
```

## What each field & cache metric means

| Field | Includes | Excludes |
| --- | --- | --- |
| **Billed-exact / published-rate value** | YAML-priced or provider-billed usage | Subscription fees, forecasts |
| **Today / burn rate / usage value** | Exact + published-rate usage | Subscription proration |
| **Effective cost / 1M tokens** | Token classes with reliable pricing | Unpriced tokens, subscriptions |
| **Cache hit rate** | `cache_read_input / total_input` | Incomplete telemetry (`—`, never estimated) |
| **Cache savings** | Per-event no-cache counterfactual minus actual cached-input cost | Blended averages; `—` if any cached event is unpriced or incomplete |
| **Forecast** | Labeled projection from paced usage | Complete projection when pricing is incomplete (becomes a known-spend floor) |

Anthropic 5-minute and 1-hour cache writes use separate rates when reported. OpenAI cache writes follow the 1.25× uncached-input convention. A provider with no billed cache-write class stores `0` ("not billed", not "unknown").

## Packaged price cards

Each file under `pricing/` declares `provider`, `exactness` and effective-dated rows with an HTTPS `source_url` on an official provider host (aggregators and Requesty are never rate authorities). Read each file's `source_url` for current numbers.

| File | Exactness | Coverage |
| --- | --- | --- |
| `openai.yaml` | exact | Codex Desktop, OpenAI Admin |
| `anthropic.yaml` | exact | Claude Code, Anthropic Admin |
| `openai-auto-review.yaml`, `openai-daybreak.yaml` | derived *(owner-asserted)* | Codex IDs without a published price page |
| `copilot.yaml` | derived | GitHub Copilot CLI metered rates (e.g. `copilot:mai-code-2-flash`); embedded `totalNanoAiu` takes precedence |
| `deepseek.yaml` | derived | DeepSeek API (weekday UTC `peak_hours_utc` 2× on V4.1 Flash / V4 Pro) |
| `google.yaml` | derived | Antigravity IDE & T3 ACP Gemini equivalents (`ai.google.dev`) |
| `inception.yaml` | derived | Inception Mercury |
| `meta.yaml` | derived | Muse Code (`dev.meta.ai`, Ember 1.0 > 200K tier & Ember 1.1 flat list rate) |
| `opencode-go.yaml` | derived | OpenCode Go & Go Plus (incl. DeepSeek peak hours) |
| `openrouter.yaml` | derived | OpenRouter, MiniMax Agent, and Qoder model list rates (`qwen4-35b-a3b`, `minimax-m4`, etc.); promo rows close on `effective_to` |
| `xai.yaml` | derived | SuperGrok / Grok Build at xAI API rates |
| `zai.yaml` | derived | OpenCode / ZCode Z.AI Coding Plan (credits ≠ invoice USD) |
| `cursor.yaml` | derived | Legacy backup compatibility only |

To add a price revision, follow [CONTRIBUTING.md](../CONTRIBUTING.md#adding-a-price-revision).

## Configured subscriptions

A fresh `burnrate init` seeds no subscriptions. Manage plans in **Settings → Plans** (or **Manage** on the Plans card), or by CLI:

```powershell
burnrate subscription add --tool-key claude-code --name "Claude Code" --amount-usd 20 --cadence monthly --start-date 2026-09-01
burnrate subscription list
burnrate subscription apply --json '{"action": ...}'
```

- **Terms.** Each plan has an ID, version and nonoverlapping effective-dated terms. `start_date` and `end_date` (last active day) are both **inclusive**: a term starting Sep 15 closes its predecessor on Sep 14, and ending a plan today moves it to **Ended plans** while keeping charges through today.
- **Change price vs. Correct.** **Change price** is a real price change going forward and preserves earlier terms. **Correct** fixes a historical typo after a server-generated before/after preview with the affected-day count. Deletion is intentionally unavailable, and stale edits get a conflict until reloaded. **Correct** on an ended plan shows its last active day: keep it and the plan stays ended; empty it to reopen the plan (over the API, confirm with the `preview_token` of the preview's `reopen` entry).
- **Not a cancellation.** Ending a plan here never cancels the vendor subscription. Pay-as-you-go balances (OpenRouter, DeepSeek) set `is_payg=1` and never get an invented cap.
- **Hub adoption.** Signing in to a hub imports each dated local plan once so the hub owns shared plan history; later sign-ins keep hub edits and refresh linked local copies.

## Plans and value

Plans & Value (`/api/subscriptions/value`, the desktop Plans tab) puts **calendar-prorated plan cost** beside **API-equivalent reference usage** over the same half-open UTC interval `[start_utc, end_utc)` in `SPEND_TIMEZONE`: `this_month` is local month start through `asOf` (never mixed with a full-month fee); `last_month` is the full previous local month.

**Proration and grouping**

- Exact `Decimal` proration: each local day contributes `daily_rate × (overlap_seconds / day_duration_seconds)` using the day's real length (23, 24 or 25 hours across DST). Daily rates divide by the actual days in the month, quarter or year (365/366).
- Plans sharing inseparable telemetry form **one group**: **OpenCode and ZCode** share tool key `opencode`; legacy `cursor` plans group into `grok`. Group cost sums its accruals; each eligible event is matched to the **union** of active intervals and counted **once**. Usage outside any plan is **Unassigned / no configured plan**.
- Excluded from the reference-value numerator: admin/invoice streams (`openai_admin`, `anthropic_admin`, `provider_cost_buckets`), plan fees, and unpriced or incomplete events.

**Reference-value multiple** = reference value ÷ positive configured accrued group cost, over the same interval. It is **not** ROI, cash saved, profit or a downgrade recommendation.

| Condition | Display |
| --- | --- |
| Complete positive value ÷ complete positive cost | Exact ratio (`30.00×`) |
| Partial positive value ÷ complete positive cost | Lower bound (`≥ 30.00×`) |
| Zero/missing cost, no priced usage, or incompatible scope | Unavailable with reason; never `∞` or `0×` |

**Pricing coverage vs. collection evidence** are never collapsed. *Coverage*: how much of the recorded usage could be valued (complete, partial with named unpriced models, unavailable). *Evidence*: whether source health suggests history was actively captured (fresh, stale, partial, disabled, failing). Unrelated source failures never taint another group, and **Last month** health is a current snapshot, not proof of past completeness. Each group's **"Why this number?"** lists period bounds, contributing plans and accrual math, included tools, unpriced gaps, source freshness and the formula.
