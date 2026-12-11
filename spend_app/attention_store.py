"""Persisted evidence only: bounded reads and atomic attention-only transactions."""
import copy
import hashlib
import json
import logging
import math
import re
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from spend_app import cadence, codex_quota
from spend_app.attention_rules import initial, iso, stamp, identity, reduce, mutate, snapshot
from spend_app.diagnostics import collection_stale_after
from spend_app.connections import eligible as usage_eligible
from spend_app.connections import suppresses_default_profile
from spend_app.plans_value_store import load_source_health
from spend_app.pricing import UnpricedModelError
from spend_app.providers import REGISTRY
from spend_app.quotas import REQUIRED_LIMITS, PROVIDER_SOURCES
from spend_app.redact import redact
from spend_app.usage_evidence import evaluate_source

KEY = "attention.v1"
BATCH = 500
MAX_STATE_BYTES = 2_000_000


class Conflict(ValueError):
    pass


def safe_label(value):
    text = redact(str(value or ""), 120)
    if len(text) > 120 or re.search(r"(?i)(?:[a-z]:[/\\]|://|@)", text):
        return "Unidentified evidence"
    return text if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._:/()+-]*", text) else "Unidentified evidence"


def meta(connection, key, default=None):
    row = connection.execute("SELECT value FROM app_meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else copy.deepcopy(default)


def fact(family, subject, scope, now, observed=None, **changes):
    return {"key": identity(family, subject), "family": family, "scope": str(scope),
            "title": safe_label(subject), "observedAt": observed, "usableUntil": iso(now + timedelta(seconds=90)),
            "expiresAt": None, "scopeConfirmed":False, "eligibility": "awaiting", "condition": "awaiting", "severity": 1,
            "reasonCode": "awaiting_evidence", "evidence": {}, "actionType": {"quota":"capacity", "source":"connections", "pricing":"pricing"}[family], **changes}


def quota_fact(row, provenance, now, *, eligible_scope=True):
    provider, limit = row["provider_key"], row["limit_key"]
    pool = provenance.get("poolId") or "unknown"
    item = fact("quota", f"{provider}:{limit}:{pool}", provenance.get("scope", "unknown"), now,
                provenance.get("observedAt"), title=f"{safe_label(provider)} {safe_label(limit)} quota")
    value = row.get("pct")
    meaning = provenance.get("meaning", "used" if provider == "codex" and pool == "codex" else None)
    observed, reset = stamp(item["observedAt"]), stamp(row.get("resets_at"))
    valid_number = type(value) in (float, int) and math.isfinite(value) and 0 <= value <= 100
    if not eligible_scope or not provenance.get("scope") or pool == "unknown" or row.get("unit") != "pct" or not valid_number or meaning not in ("used", "remaining"):
        item["reasonCode"] = "not_eligible"
        return item
    if not observed or not reset or observed > now or reset <= observed:
        return item
    used = 100 - value if meaning == "remaining" else value
    until = min(reset, observed + timedelta(seconds=codex_quota.MAX_AGE_SECONDS))
    item.update(condition="breach", eligibility="eligible" if now < until else "awaiting",
                scopeConfirmed=True,
                expiresAt=iso(reset), usableUntil=iso(until), reasonCode="quota_high",
                evidence={"usedPercent":used, "pool":safe_label(pool), "provider":safe_label(provider), "window":safe_label(limit)})
    return item


def _latest_quota_row(connection, provider: str, limit_key: str) -> dict | None:
    """Return latest row for ``(provider, limit_key)`` preferring non-sync rows.

    Uses ``idx_quotas_lane_polled(provider_key, limit_key, polled_at DESC, id DESC)``
    to avoid scanning tens of thousands of historical quota rows every 30s while
    keeping exact timestamp + id tie-breaking across mixed ISO offsets.
    """
    for clause in ("AND source NOT LIKE 'sync:%'", ""):
        candidates = [
            dict(r)
            for r in connection.execute(
                f"SELECT * FROM quotas WHERE provider_key=? AND limit_key=? {clause} "
                "ORDER BY polled_at DESC, id DESC LIMIT 8",
                (provider, limit_key),
            )
        ]
        if candidates:
            def _rank(row: dict) -> tuple[float, int]:
                ts = stamp(row.get("polled_at"))
                return (ts.timestamp() if ts is not None else float("-inf"), int(row.get("id") or 0))
            return max(candidates, key=_rank)
    return None


def quota_facts(connection, config, now):
    # Each lookup seeks a declared provider/window in idx_quotas_lane_polled on real SQLite.
    pairs = [(provider, key) for provider, limits in REQUIRED_LIMITS.items() for key, _label in limits]
    if isinstance(connection, sqlite3.Connection):
        rows = []
        for provider, key in pairs:
            found = _latest_quota_row(connection, provider, key)
            if found is not None:
                rows.append(found)
    else:
        query = " UNION ALL ".join(
            "SELECT * FROM (SELECT * FROM quotas WHERE provider_key=? AND limit_key=? "
            "ORDER BY (source LIKE 'sync:%'), julianday(polled_at) DESC, id DESC LIMIT 1)"
            for _ in pairs
        )
        rows = [dict(r) for r in connection.execute(query, tuple(x for pair in pairs for x in pair))]
    provenance = meta(connection, codex_quota.KEY, {})
    # Reuse the released Codex scope/pool/freshness mask, restricted to these latest rows.
    # Its scope helper resolves configured path identity only; it does not discover/read telemetry.
    masked = codex_quota.read_rows(connection, now=now, rows=rows)
    codex_binding = config.get("bindings", {}).get("codex_local")
    default_suppressed = suppresses_default_profile("codex_local", codex_binding)
    output = []
    for row in masked:
        provider = row["provider_key"]
        eligible = provider == "codex" and row["source"] == PROVIDER_SOURCES["codex"] and not default_suppressed
        proof = provenance if provider == "codex" else {}
        item = quota_fact(row, proof, now, eligible_scope=eligible)
        if provider == "codex" and default_suppressed:
            item.update(eligibility="disabled" if codex_binding.get("enabled") is False else "awaiting",
                        scope="binding:"+str(codex_binding.get("revision")), scopeConfirmed=True)
        output.append(item)
    return output


def _condition_facts(connection, now, row, binding, base, timezone_name):
    """Stalled/store-gone facts for one source, sharing the base fact's gates."""
    source = row["source"]
    label = str(row["sourceLabel"]).removesuffix(" populated cache")
    kinds = (("stalled", f"{label} isn't being recorded", "source_stalled"),
             ("store_gone", f"{label}'s data folder is gone", "source_store_gone"))
    disabled = base["eligibility"] == "disabled"
    ineligible = not disabled and base["eligibility"] != "eligible"
    evidence = evaluate_source(connection, source, now=now, binding=binding,
                               timezone_name=timezone_name, latest=row) if not disabled and not ineligible else None
    out = []
    for suffix, title, code in kinds:
        item = fact("source", f"{source}:{suffix}", base["scope"], now, None, title=title,
                    scopeConfirmed=bool(binding))
        item["evidence"] = {"source": source}
        if evidence is not None:
            item["evidence"] = {
                "source": source,
                "lastRecordedAt": iso(evidence["last_recorded_at"]) if evidence["last_recorded_at"] else None,
                "newestInputAt": iso(evidence["newest_input_at"]) if evidence["newest_input_at"] else None,
                "goneSince": iso(evidence["gone_since"]) if evidence["gone_since"] else None,
                "lastAttemptAt": row["lastAttemptAt"],
            }
        if disabled:
            item.update(eligibility="disabled", reasonCode="source_disabled")
        elif ineligible:
            item["reasonCode"] = "not_eligible"
        elif evidence is None or not evidence["known"]:
            item["reasonCode"] = "awaiting_evidence"
        elif evidence["state"] == suffix:
            observed = evidence["newest_input_at"] if suffix == "stalled" else evidence["gone_since"]
            item.update(condition="breach", eligibility="eligible", reasonCode=code,
                        observedAt=iso(observed) if observed else None,
                        usableUntil=iso(now + timedelta(seconds=120)))
        else:
            attempt = stamp(row["lastAttemptAt"])
            if suffix == "stalled":
                candidates = [value for value in (evidence["last_recorded_at"], attempt) if value is not None]
                recovered = max(candidates) if candidates else None
            else:
                recovered = attempt or evidence["last_recorded_at"]
            if recovered is not None and recovered <= now:
                item.update(condition="clear", eligibility="eligible", reasonCode="recovered",
                            observedAt=iso(recovered), usableUntil=iso(now + timedelta(seconds=120)))
        out.append(item)
    return out


def source_facts(connection, config, now, health=None, timezone_name="UTC"):
    out = []
    # Failures whose evidence must stay usable until their source is next run: its interval is read
    # once, and only when there is one.
    breaches = []
    for row in (load_source_health(connection, as_of=now) if health is None else health):
        source = row["source"]
        spec = REGISTRY.get(source)
        if not spec or "usage" not in spec.capabilities or "admin" in spec.capabilities:
            continue
        binding = config.get("bindings", {}).get(source)
        legacy = source in config.get("legacy", []) or usage_eligible(spec, config) and row["lastSuccessAt"] is not None
        scope = str(binding["revision"]) if binding else "legacy"
        item = fact("source", source, scope, now, row["lastAttemptAt"], title=row["sourceLabel"] + " collection",
                    scopeConfirmed=bool(binding),
                    evidence={"source":source, "lastSuccessAt":row["lastSuccessAt"], "detail":row["reason"]})
        if binding and not binding.get("enabled"):
            item.update(eligibility="disabled", reasonCode="source_disabled")
        elif not binding and not legacy:
            item["reasonCode"] = "not_eligible"
        else:
            when = stamp(row["lastAttemptAt"])
            verified = stamp(binding.get("lastVerification")) if binding else None
            if binding and binding.get("importRevision") == binding["revision"] and binding.get("state") in ("receiving_usage", "waiting_activity"):
                when = stamp(binding.get("lastImport"))
                item.update(condition="clear", reasonCode="recovered", observedAt=iso(when) if when else None)
            elif row["status"] == "failed" and (not binding or binding.get("state") == "needs_attention" and verified and when and when >= verified):
                code = {"Access to local usage metadata was denied.":"source_permission",
                        "The source schema is incompatible with the supported format.":"source_schema",
                        "Source authentication failed.":"source_auth"}.get(row["reason"], "source_failed")
                item.update(condition="breach", reasonCode=code)
                breaches.append((item, source, when))
            elif not binding and row["status"] == "success":
                item.update(condition="clear", reasonCode="recovered")
            if when:
                item.update(
                    eligibility="eligible",
                    usableUntil=iso(when + timedelta(seconds=collection_stale_after(source))),
                )
        out.append(item)
        out.extend(_condition_facts(connection, now, row, binding, item, timezone_name))
    if breaches:
        # A source the pass reads every five minutes is not re-read for that long: its failure
        # stays current evidence until a run would be overdue, not just for the 15-second pass.
        intervals = cadence.intervals(connection)
        for item, source, when in breaches:
            if when:
                item["usableUntil"] = iso(
                    when + timedelta(seconds=collection_stale_after(source, intervals.get(source)))
                )
    return out


def pricing_revision(pricing):
    prices = getattr(pricing, "prices", ())
    cached = getattr(pricing, "_revision_sha256_cache", None)
    if cached is not None and isinstance(prices, tuple) and cached[0] is prices:
        return cached[1]
    digest = hashlib.sha256(repr(prices).encode()).hexdigest()
    if isinstance(prices, tuple):
        try:
            setattr(pricing, "_revision_sha256_cache", (prices, digest))
        except (AttributeError, TypeError):
            pass
    return digest


def pricing_facts(connection, pricing, state, now, health=None):
    """Bounded primary-key sweeps; complete unchanged scans are cached five minutes."""
    revision = pricing_revision(pricing)
    health = load_source_health(connection, as_of=now) if health is None else health
    evidence_stamp = identity(*[(row['source'],row['status'],row['lastAttemptAt'],row['lastSuccessAt']) for row in health])
    previous = state.get("pricingScan") or {}
    high = connection.execute("SELECT COALESCE(MAX(id),0) FROM unpriced_usage_events").fetchone()[0]
    recent_full = stamp(previous.get("fullCheckedAt")) and now < stamp(previous["fullCheckedAt"]) + timedelta(minutes=5)
    cached = previous.get("authoritative") and previous.get("revision") == revision and previous.get("high") == high and recent_full and previous.get('evidenceStamp') == evidence_stamp
    scan = copy.deepcopy(previous)
    if not cached:
        if scan.get("revision") != revision or not scan or scan.get("complete") and (not recent_full or high < scan["high"] or not scan.get('authoritative') or scan.get('evidenceStamp') != evidence_stamp and high == scan['high']):
            revision_at = scan.get("revisionAt") if scan.get("revision") == revision else iso(now)
            scan = {"revision":revision, "revisionAt":revision_at, "cursor":0, "groups":{}, "complete":False, "full":True, "evidenceStamp":evidence_stamp}
        elif scan.get("complete"):
            scan.update(complete=False, full=False)
        scan["high"] = high
        rows = list(connection.execute(
            "SELECT u.id,u.source,u.tool_key,u.model_key,u.occurred_at,u.ingested_at,u.input_tokens,u.cached_input_tokens,u.cache_write_tokens,u.cache_write_1h_tokens,u.output_tokens,u.unclassified_tokens,u.telemetry_complete,u.cost_usd,c.issue AS coverage_issue,p.model_key AS gap_model FROM unpriced_usage_events u LEFT JOIN coverage_gap_events c ON c.raw_id=u.raw_id LEFT JOIN pricing_gap_events p ON p.raw_id=u.raw_id WHERE u.id>? AND u.id<=? ORDER BY u.id LIMIT ?",
            (scan["cursor"], high, BATCH)))
        for raw in rows:
            row = dict(raw)
            scan["cursor"] = row["id"]
            source, model = row["source"], row["model_key"]
            spec = REGISTRY.get(source)
            when = stamp(row["occurred_at"])
            if not spec or "usage" not in spec.capabilities or "admin" in spec.capabilities or row.get("coverage_issue") or row.get("gap_model") not in (None,model) or not row["telemetry_complete"] or row["unclassified_tokens"] or not when or not stamp(row["ingested_at"]) or safe_label(model) != model or model.lower().startswith(("unknown", "unresolved")):
                continue
            if row["cached_input_tokens"] > row["input_tokens"] or row.get("cache_write_1h_tokens",0) > row["cache_write_tokens"]:
                continue
            tokens = row["input_tokens"] + row["cache_write_tokens"] + row["output_tokens"]
            if tokens <= 0:
                continue
            owners = {price.provider for price in getattr(pricing,"_index",{}).get(model,())}
            domain = next(iter(owners)) if len(owners)==1 else model.split(":",1)[0] if ":" in model else source
            key = identity(domain, model)
            group = scan["groups"].setdefault(key, {"sources":[], "model":model, "domain":domain, "tokens":0,
                                                  "from":row["occurred_at"], "to":row["occurred_at"], "observedAt":row["ingested_at"], "missing":0})
            group["observedAt"] = max(group["observedAt"], row["ingested_at"], key=stamp)
            group["checkedAt"] = iso(now)
            try:
                pricing.resolve(model, when)
            except UnpricedModelError:
                if not group["missing"]:
                    group["from"] = group["to"] = row["occurred_at"]
                group["missing"] += 1
                group["tokens"] += tokens
                group["from"] = min(group["from"], row["occurred_at"], key=stamp)
                group["to"] = max(group["to"], row["occurred_at"], key=stamp)
                group["sources"] = sorted(set(group["sources"]) | {source})
        scan["complete"] = len(rows) < BATCH or scan["cursor"] >= high
        scan["authoritative"] = scan["complete"] and scan["evidenceStamp"] == evidence_stamp
        if scan["complete"]:
            scan["completedAt"] = iso(now)
            if scan["full"]:
                scan["fullCheckedAt"] = iso(now)
    out = []
    for key, group in scan["groups"].items():
        if not group["missing"] and not scan["complete"]:
            continue
        checked = stamp(group["checkedAt"])
        item = fact("pricing", key, key, now, max(group["observedAt"],scan["revisionAt"],key=stamp), title=group["model"] + " pricing",
                    eligibility="eligible", condition="breach" if group["missing"] else "clear",
                    reasonCode="missing_rate" if group["missing"] else "pricing_restored",
                    usableUntil=iso(checked + timedelta(minutes=10)),
                    evidence={"model":group["model"], "rateDomain":group["domain"], "sources":group["sources"], "records":group["missing"],
                              "tokens":group["tokens"], "from":group["from"], "to":group["to"], "countsComplete":scan.get("authoritative",False), "pricingRevision":revision})
        if not group["missing"]:
            item["observedAt"] = scan["completedAt"]
            if not scan.get('authoritative'):
                item.update(eligibility='awaiting',condition='awaiting',reasonCode='awaiting_evidence')
        out.append(item)
    return out, scan


class Repository:
    def __init__(self, path):
        self.path = Path(path).absolute()

    @contextmanager
    def transaction(self, write=False):
        connection = sqlite3.connect(self.path.as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


def load_state(connection):
    state = meta(connection, KEY, initial())
    if not isinstance(state, dict) or state.get("schemaVersion") != 1 or not isinstance(state.get("current"), dict) or not isinstance(state.get("history"), list):
        raise ValueError("Unsupported attention state")
    return state


def save(connection, state):
    state["revision"] += 1
    encoded = json.dumps(state, allow_nan=False, separators=(",", ":"))
    if len(encoded.encode()) > MAX_STATE_BYTES:
        raise ValueError("Attention state capacity reached; unresolved items retained")
    connection.execute("INSERT INTO app_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (KEY, encoded))


class Service:
    def __init__(self, repository, pricing, timezone, clock=None):
        self.repository, self.pricing, self.timezone = repository, pricing, timezone
        self.clock = clock or (lambda: datetime.now(UTC))

    def view(self, connection, state, now, detail=True):
        state = copy.deepcopy(state)
        if meta(connection, KEY + ".error"):
            state["evaluation"] = {**state["evaluation"], "status":"error", "reasonCode":"persistence_failed"}
        return snapshot(state, now, self.timezone, detail=detail)

    def read(self, detail=True):
        with self.repository.transaction() as connection:
            return self.view(connection, load_state(connection), self.clock(), detail)

    def update(self, body):
        op = body.get("operation")
        allowed = {"operation", "requestId", "expectedRevision"} | ({"preferences"} if op == "preferences" else {"id", "hours"} if op == "snooze" else {"id"})
        if set(body) - allowed or type(body.get("expectedRevision")) is not int or body["expectedRevision"] < 0:
            raise ValueError("Invalid attention request")
        if str(UUID(body.get("requestId", ""))) != body["requestId"]:
            raise ValueError("Use a canonical UUID request identifier")
        digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        receipt = KEY + ".request." + identity(body["requestId"])
        now = self.clock()
        with self.repository.transaction(write=True) as connection:
            state = load_state(connection)
            previous = meta(connection, receipt)
            if previous is not None:
                prev_digest = previous.get("digest") if isinstance(previous, dict) else previous
                if prev_digest != digest:
                    raise Conflict("Retry identifier reused for a different request")
                return self.view(connection, state, now)
            if state["revision"] != body["expectedRevision"]:
                raise Conflict("Attention changed; refresh before retrying")
            state = mutate(state, body, now)
            save(connection, state)
            connection.execute(
                "INSERT INTO app_meta(key,value) VALUES(?,?)",
                (receipt, json.dumps({"digest": digest, "at": iso(now)})),
            )
            return self.view(connection, state, now)

    def evaluate(self):
        import os

        if os.getenv("BURNRATE_CENTRAL_SERVER", "").strip().lower() in {"1", "true", "yes"}:
            return True
        now = self.clock()
        try:
            with self.repository.transaction(write=True) as connection:
                state = load_state(connection)
                try:
                    from spend_app import profile_store
                    config = profile_store.load_config_if_present(connection)
                    if not isinstance(config, dict) or not isinstance(config.get("bindings"), dict) or not isinstance(config.get("legacy"), list):
                        raise ValueError("Connection evidence unavailable")
                except Exception:
                    config = None
                facts, complete, failures = [], [], []
                scan = state.get("pricingScan", {})
                try:
                    health = load_source_health(connection, as_of=now) if state['preferences']['source'] or state['preferences']['pricing'] else []
                except Exception:
                    health = None
                for family, loader in (("quota", quota_facts), ("source", source_facts), ("pricing", pricing_facts)):
                    if not state["preferences"][family]:
                        continue
                    try:
                        if family != "pricing" and config is None:
                            raise ValueError("Connection evidence unavailable")
                        if family in ('source','pricing') and health is None:
                            raise ValueError('Source snapshot unavailable')
                        if family == "pricing":
                            loaded, scan = loader(connection, self.pricing, state, now, health=health)
                        elif family == 'source':
                            loaded = loader(connection, config, now, health=health, timezone_name=self.timezone)
                        else:
                            loaded = loader(connection, config, now)
                        facts.extend(loaded)
                        complete.append(family)
                    except Exception:
                        failures.append(family)
                result = reduce(state, facts, now, complete=complete, failures=failures, pricing_complete=scan.get("authoritative", False))
                def _eligible(fact):
                    return (fact['eligibility']=='eligible' and stamp(fact.get('observedAt')) is not None
                            and stamp(fact['observedAt'])<=now and stamp(fact['usableUntil'])>now)
                eligibility = {}
                for family in ('quota','source','pricing'):
                    if family == 'source':
                        # One subject per source, however many condition facts it carries.
                        subjects = {}
                        for f in facts:
                            if f['family'] == family:
                                key = (f.get('evidence') or {}).get('source') or f['key']
                                subjects[key] = subjects.get(key, False) or _eligible(f)
                        eligibility[family] = {'enabled':state['preferences'][family],
                                                'eligible':sum(subjects.values()),
                                                'observedSubjects':len(subjects)}
                    else:
                        eligibility[family] = {'enabled':state['preferences'][family],
                                                'eligible':sum(f['family']==family and _eligible(f) for f in facts),
                                                'observedSubjects':sum(f['family']==family for f in facts)}
                result['evaluation']['eligibility'] = eligibility
                result["pricingScan"] = scan
                save(connection, result)
                connection.execute("DELETE FROM app_meta WHERE key=?", (KEY + ".error",))
        except Exception:
            logging.getLogger(__name__).warning("Attention evaluation could not persist; existing progress retained")
            try:
                with self.repository.transaction(write=True) as connection:
                    connection.execute("INSERT INTO app_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (KEY + ".error", json.dumps({"at":iso(now),"reasonCode":"persistence_failed"})))
            except Exception:
                pass  # Read-time lag still exposes loss of successful evaluation if storage is unavailable.
            return False
        return True


def register(scheduler, settings, pricing):
    service = Service(Repository(settings.database_path), pricing, settings.timezone)
    scheduler.add_job(service.evaluate, "interval", seconds=30, id="attention", coalesce=True, max_instances=1)
