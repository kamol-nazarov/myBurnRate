"""Provider registry: identity, ingest callables, and capability reports.

I5/I6 own adapter modules and keep their ``ingest()`` signatures. This module
imports those callables and is the only place a new adapter is listed so the
scheduler (and later CLI/health) can iterate without per-provider branches.
``aggregate.py`` still holds display catalogs until I7; a new adapter must not
need a new conditional there once I7 reads this registry.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
import importlib
from pathlib import Path
import os
from typing import TYPE_CHECKING, Literal

from spend_app.config import Settings
from spend_app.db import RETIRED_SOURCES
from spend_app.pricing import PricingEngine

if TYPE_CHECKING:
    from spend_app.adapters.anthropic_admin import ingest as ingest_anthropic_admin
    from spend_app.adapters.antigravity_local import ingest as ingest_antigravity_local
    from spend_app.adapters.claude_local import ingest as ingest_claude_local
    from spend_app.adapters.codex_local import ingest as ingest_codex_local
    from spend_app.adapters.copilot_local import ingest as ingest_copilot_local
    from spend_app.adapters.grok_local import ingest as ingest_grok_local
    from spend_app.adapters.minimax_local import ingest as ingest_minimax_local
    from spend_app.adapters.muse_local import ingest as ingest_muse_local
    from spend_app.adapters.opencode_local import ingest as ingest_opencode_local
    from spend_app.adapters.openai_admin import ingest as ingest_openai_admin
    from spend_app.adapters.qoder_local import ingest as ingest_qoder_local
    from spend_app.adapters.traycer_local import ingest as ingest_traycer_local
    from spend_app.adapters.zcode_local import ingest as ingest_zcode_local


def _resolve_import_callable(import_path: str) -> IngestFn | None:
    if not import_path or ":" not in import_path:
        return None
    module_name, attr_name = import_path.split(":", 1)
    module = importlib.import_module(module_name)
    return getattr(module, attr_name)


_LAZY_EXPORT_IMPORTS: dict[str, str] = {
    "grok_coverage_start": "spend_app.adapters.grok_local:coverage_start",
    "ingest_anthropic_admin": "spend_app.adapters.anthropic_admin:ingest",
    "ingest_antigravity_local": "spend_app.adapters.antigravity_local:ingest",
    "ingest_claude_local": "spend_app.adapters.claude_local:ingest",
    "ingest_codex_local": "spend_app.adapters.codex_local:ingest",
    "ingest_copilot_local": "spend_app.adapters.copilot_local:ingest",
    "ingest_grok_local": "spend_app.adapters.grok_local:ingest",
    "ingest_minimax_local": "spend_app.adapters.minimax_local:ingest",
    "ingest_muse_local": "spend_app.adapters.muse_local:ingest",
    "ingest_opencode_local": "spend_app.adapters.opencode_local:ingest",
    "ingest_openai_admin": "spend_app.adapters.openai_admin:ingest",
    "ingest_qoder_local": "spend_app.adapters.qoder_local:ingest",
    "ingest_traycer_local": "spend_app.adapters.traycer_local:ingest",
    "ingest_zcode_local": "spend_app.adapters.zcode_local:ingest",
}


def __getattr__(name: str):
    target = _LAZY_EXPORT_IMPORTS.get(name)
    if target is not None:
        fn = _resolve_import_callable(target)
        globals()[name] = fn
        return fn
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

Capability = Literal["usage", "quota", "activity", "admin"]
Stability = Literal["official", "experimental"]
Exactness = Literal["exact", "derived", "partial", "unavailable"]
IngestKind = Literal["local", "admin", "manual"]
IngestFn = Callable[..., dict]
KwargsFn = Callable[..., dict]
SkipFn = Callable[[Settings], bool]

CAPABILITIES: frozenset[str] = frozenset({"usage", "quota", "activity", "admin"})
STABILITIES: frozenset[str] = frozenset({"official", "experimental"})
EXACTNESS: frozenset[str] = frozenset({"exact", "derived", "partial", "unavailable"})
CAPABILITY_NAMES: tuple[str, ...] = ("usage", "quota", "activity", "admin")


def _home() -> Path:
    return Path.home()


def default_codex_glob() -> str:
    return str(Path(os.getenv("CODEX_HOME") or _home() / ".codex").expanduser() / "sessions" / "**" / "*.jsonl")


def default_claude_glob() -> str:
    return str(Path(os.getenv("CLAUDE_CONFIG_DIR") or _home() / ".claude").expanduser() / "projects" / "**" / "*.jsonl")


def default_muse_glob() -> str:
    return str(Path(os.getenv("XDG_DATA_HOME") or _home() / ".local" / "share").expanduser() / "muse" / "**" / "*.jsonl")


def default_traycer_glob() -> str:
    # Host 1.4+ stores per-CLI turns in app-assets.db. Older hosts still use chat.db.
    return str(_home() / ".traycer" / "app-assets" / "app-assets.db")


def default_opencode_database() -> Path:
    return Path(os.getenv("XDG_DATA_HOME") or _home() / ".local" / "share").expanduser() / "opencode" / "opencode.db"


def default_zcode_database() -> Path:
    return _home() / ".zcode" / "cli" / "db" / "db.sqlite"


def default_grok_root() -> Path:
    return Path(os.getenv("GROK_HOME") or _home() / ".grok").expanduser()


def default_grok_log() -> Path:
    return default_grok_root() / "logs" / "unified.jsonl"


def default_t3_antigravity_acp_glob() -> str:
    return str(
        _home()
        / ".t3"
        / "userdata"
        / "providers"
        / "antigravity"
        / "*"
        / "antigravity-acp"
        / "conversations"
        / "*.db"
    )


def default_copilot_glob() -> str:
    return str(_home() / ".copilot" / "session-state" / "**" / "events.jsonl")


def default_qoder_glob() -> str:
    return str(_home() / ".qoder" / "projects" / "**" / "*.jsonl")


def default_minimax_database() -> Path:
    return _home() / ".minimax" / "v2" / "sqlite" / "runtime-state.sqlite"


def _base_kwargs(settings: Settings, pricing: PricingEngine) -> dict:
    return {"database_path": settings.database_path, "pricing": pricing}


def _codex_kwargs(settings: Settings, pricing: PricingEngine, **_: object) -> dict:
    return {**_base_kwargs(settings, pricing), "session_glob": default_codex_glob()}


def _claude_kwargs(settings: Settings, pricing: PricingEngine, **_: object) -> dict:
    return {**_base_kwargs(settings, pricing), "session_glob": default_claude_glob()}


def _muse_kwargs(settings: Settings, pricing: PricingEngine, **_: object) -> dict:
    return {**_base_kwargs(settings, pricing), "session_glob": default_muse_glob()}


def _copilot_kwargs(settings: Settings, pricing: PricingEngine, **_: object) -> dict:
    return {**_base_kwargs(settings, pricing), "session_glob": default_copilot_glob()}


def _qoder_kwargs(settings: Settings, pricing: PricingEngine, **_: object) -> dict:
    return {**_base_kwargs(settings, pricing), "session_glob": default_qoder_glob()}


def _minimax_kwargs(settings: Settings, pricing: PricingEngine, **_: object) -> dict:
    return {**_base_kwargs(settings, pricing), "source_database": default_minimax_database()}


def _traycer_kwargs(settings: Settings, pricing: PricingEngine, **_: object) -> dict:
    coverage_fn = globals().get("grok_coverage_start") or __getattr__("grok_coverage_start")

    return {
        **_base_kwargs(settings, pricing),
        "database_glob": default_traycer_glob(),
        "grok_covered_from": coverage_fn(
            default_grok_log(), settings.database_path
        ),
    }


def _pricing_only_kwargs(settings: Settings, pricing: PricingEngine, **_: object) -> dict:
    return _base_kwargs(settings, pricing)


def _opencode_kwargs(settings: Settings, pricing: PricingEngine, **_: object) -> dict:
    return {**_base_kwargs(settings, pricing), "source_database": default_opencode_database()}


def _zcode_kwargs(settings: Settings, pricing: PricingEngine, **_: object) -> dict:
    return {**_base_kwargs(settings, pricing), "source_database": default_zcode_database()}


def _grok_kwargs(settings: Settings, pricing: PricingEngine, **_: object) -> dict:
    return {**_base_kwargs(settings, pricing), "log_path": default_grok_root()}


def _openai_admin_kwargs(
    settings: Settings, pricing: PricingEngine, *, start, end, **_: object
) -> dict:
    return {
        **_base_kwargs(settings, pricing),
        "admin_key": settings.openai_admin_key,
        "start": start,
        "end": end,
    }


def _anthropic_admin_kwargs(
    settings: Settings, pricing: PricingEngine, *, start, end, **_: object
) -> dict:
    return {
        **_base_kwargs(settings, pricing),
        "admin_key": settings.anthropic_admin_key,
        "start": start,
        "end": end,
    }


@dataclass(frozen=True)
class ConnectionSpec:
    name: str
    argument: str
    default: Callable
    suffix: str = ""
    shape: str = "jsonl"
    home_name: str = ""
    child: str = ""
    table: str = ""
    columns: tuple = ()
    credential_env: str = ""
    credential_help: str = ""
    location_env: str = ""
    manual_only: bool = False


# Setup metadata extends the same registry used by dispatch.
CONNECTION_SPECS = {
    "codex_local": ConnectionSpec("Codex", "session_glob", default_codex_glob, "**/*.jsonl", home_name=".codex", child="", location_env="CODEX_HOME"),
    "claude_local": ConnectionSpec("Claude Code", "session_glob", default_claude_glob, "**/*.jsonl", home_name=".claude", child="", location_env="CLAUDE_CONFIG_DIR"),
    "traycer_local": ConnectionSpec("Traycer", "database_glob", default_traycer_glob, "app-assets/app-assets.db", "sqlite", ".traycer", "", "usage_analytics_facts", ("fact_id", "harness_id", "occurred_at", "uncached_input_tokens", "output_tokens")),
    "opencode_local": ConnectionSpec("OpenCode", "source_database", default_opencode_database, shape="opencode", home_name="opencode", child="", table="session", columns=("id", "project_id", "directory", "path", "model", "cost", "tokens_input", "tokens_output", "tokens_reasoning", "tokens_cache_read", "tokens_cache_write", "time_updated"), location_env="XDG_DATA_HOME"),
    "zcode_local": ConnectionSpec("ZCode", "source_database", default_zcode_database, shape="zcode", home_name=".zcode", child="", table="model_usage", columns=("id", "session_id", "provider_id", "model_id", "completed_at", "input_tokens", "output_tokens", "reasoning_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "raw_usage_json", "status")),
    "grok_local": ConnectionSpec("Grok Build", "log_path", default_grok_root, shape="grok", home_name=".grok", child="", location_env="GROK_HOME"),
    "muse_local": ConnectionSpec("Muse Code", "session_glob", default_muse_glob, "**/*.jsonl", home_name="muse", child=""),
    "copilot_local": ConnectionSpec("GitHub Copilot CLI", "session_glob", default_copilot_glob, "**/events.jsonl", home_name=".copilot", child="session-state"),
    "qoder_local": ConnectionSpec("Qoder", "session_glob", default_qoder_glob, "**/*.jsonl", home_name=".qoder", child="projects"),
    "minimax_local": ConnectionSpec("MiniMax Agent", "source_database", default_minimax_database, shape="sqlite", home_name=".minimax", child="v2/sqlite/runtime-state.sqlite", table="local_runtime_token_usage", columns=("id", "session_id", "model", "ts", "input_tokens", "output_tokens")),
    "antigravity_local": ConnectionSpec("Antigravity populated cache", "import_path", lambda: _home() / "BURNRATE-imports" / "antigravity", "*.jsonl", manual_only=True),
    "openai_admin": ConnectionSpec("OpenAI Admin", "admin_key", lambda: "", shape="api", credential_env="OPENAI_ADMIN_KEY", credential_help="Organization Admin API key created by an organization owner, with organization usage and cost read access. Not a ChatGPT subscription login."),
    "anthropic_admin": ConnectionSpec("Anthropic Admin", "admin_key", lambda: "", shape="api", credential_env="ANTHROPIC_ADMIN_KEY", credential_help="Claude Console organization Admin API key with usage and cost report access (admin role required to create it). Not a Claude subscription login."),
    "openrouter": ConnectionSpec("OpenRouter balance", "api_key", lambda: "", shape="api", credential_env="OPENROUTER_MANAGEMENT_KEY", credential_help="OpenRouter management key with credits access. Provides account balance only, not usage events or subscription quota."),
    "deepseek": ConnectionSpec("DeepSeek balance", "api_key", lambda: "", shape="api", credential_env="DEEPSEEK_BALANCE_KEY", credential_help="DeepSeek API key from platform.deepseek.com. Read only for the account balance; never used to run models."),
}


_LAZY_INGEST: object = object()


@dataclass(frozen=True)
class ProviderSpec:
    """One ingest source (or quota-only lane) and its capability report."""

    key: str
    ingest_import: str
    capabilities: frozenset[str]
    stability: str
    exactness: str
    enabled_by_default: bool
    ingest: IngestFn | None = None
    kind: IngestKind | None = None
    scheduler_alias: str | None = None
    ingest_kwargs: KwargsFn | None = None
    skip_if: SkipFn | None = None
    connection: ConnectionSpec | None = None
    capability_exactness: Mapping[str, str] | None = None
    # Canonical telemetry association(s) for read-only reporting.  This is
    # metadata for source health and Plans & Value; it does not identify an
    # account and is never used by collectors or dispatch.
    tool_keys: tuple[str, ...] = ()

    def __getattribute__(self, name: str):
        value = object.__getattribute__(self, name)
        if name == "ingest" and value is _LAZY_INGEST:
            import_path = object.__getattribute__(self, "ingest_import")
            resolved = _resolve_import_callable(import_path)
            object.__setattr__(self, "ingest", resolved)
            return resolved
        return value

    @property
    def has_ingest(self) -> bool:
        raw = object.__getattribute__(self, "ingest")
        if raw is _LAZY_INGEST:
            return bool(object.__getattribute__(self, "ingest_import"))
        return raw is not None

    def __post_init__(self) -> None:
        caps = frozenset(self.capabilities)
        unknown = caps - CAPABILITIES
        if unknown:
            raise ValueError(f"{self.key}: unknown capabilities {sorted(unknown)}")
        if self.stability not in STABILITIES:
            raise ValueError(f"{self.key}: stability must be official|experimental")
        if self.exactness not in EXACTNESS:
            raise ValueError(f"{self.key}: exactness must be exact|derived|partial|unavailable")
        extras = self.capability_exactness or {}
        bad = {name: value for name, value in extras.items() if value not in EXACTNESS}
        if bad:
            raise ValueError(f"{self.key}: invalid capability exactness {bad}")
        object.__setattr__(self, "capabilities", caps)
        keys = tuple(dict.fromkeys(str(key).strip().lower() for key in self.tool_keys if str(key).strip()))
        object.__setattr__(self, "tool_keys", keys)

    def exactness_for(self, capability: str) -> str:
        if capability not in CAPABILITIES:
            raise ValueError(f"unknown capability {capability!r}")
        if capability not in self.capabilities:
            return "unavailable"
        extras = self.capability_exactness or {}
        if capability in extras:
            return extras[capability]
        return self.exactness

    def as_report(self) -> dict:
        return {
            "key": self.key,
            "ingest": self.ingest_import or None,
            "capabilities": {name: self.exactness_for(name) for name in CAPABILITY_NAMES},
            "stability": self.stability,
            "exactness": self.exactness,
            "enabled_by_default": self.enabled_by_default,
        }

    def build_ingest_kwargs(self, settings: Settings, pricing: PricingEngine, **window) -> dict:
        if self.ingest_kwargs is None:
            return _base_kwargs(settings, pricing)
        return self.ingest_kwargs(settings, pricing, **window)


def _spec(
    key: str,
    ingest_import: str,
    capabilities: Iterable[str],
    *,
    stability: str,
    exactness: str,
    enabled_by_default: bool,
    tool_keys: Iterable[str] = (),
    ingest: IngestFn | None | object = _LAZY_INGEST,
    kind: str | None = None,
    scheduler_alias: str | None = None,
    ingest_kwargs: KwargsFn | None = None,
    skip_if: SkipFn | None = None,
    capability_exactness: Mapping[str, str] | None = None,
) -> ProviderSpec:
    resolved_ingest = (
        (_LAZY_INGEST if ingest_import else None)
        if ingest is _LAZY_INGEST
        else ingest
    )
    return ProviderSpec(
        key=key,
        connection=CONNECTION_SPECS.get(key),
        ingest_import=ingest_import,
        capabilities=frozenset(capabilities),
        stability=stability,
        exactness=exactness,
        enabled_by_default=enabled_by_default,
        tool_keys=tuple(tool_keys),
        ingest=resolved_ingest,  # type: ignore[arg-type]
        kind=kind,
        scheduler_alias=scheduler_alias,
        ingest_kwargs=ingest_kwargs,
        skip_if=skip_if,
        capability_exactness=capability_exactness,
    )


# Local ingest order is the current scheduler sequence and must stay stable:
# official readers, then experimental local sources that already run on the
# 15s job. enabled_by_default documents public intent; I2/I6 own runtime flags.
PROVIDERS: tuple[ProviderSpec, ...] = (
    _spec(
        "codex_local",
        "spend_app.adapters.codex_local:ingest",
        ("usage", "quota", "activity"),
        stability="official",
        exactness="exact",
        enabled_by_default=True,
        tool_keys=("codex",),
        kind="local",
        scheduler_alias="ingest_codex_local",
        ingest_kwargs=_codex_kwargs,
    ),
    _spec(
        "claude_local",
        "spend_app.adapters.claude_local:ingest",
        ("usage", "quota", "activity"),
        stability="official",
        exactness="exact",
        enabled_by_default=True,
        tool_keys=("claude-code",),
        kind="local",
        scheduler_alias="ingest_claude_local",
        ingest_kwargs=_claude_kwargs,
    ),
    _spec(
        "traycer_local",
        "spend_app.adapters.traycer_local:ingest",
        ("usage", "activity"),
        stability="experimental",
        exactness="partial",
        enabled_by_default=True,
        tool_keys=("claude-code", "codex", "grok", "opencode", "openrouter", "antigravity"),
        kind="local",
        scheduler_alias="ingest_traycer_local",
        ingest_kwargs=_traycer_kwargs,
    ),
    _spec(
        "opencode_local",
        "spend_app.adapters.opencode_local:ingest",
        ("usage", "quota"),
        stability="official",
        exactness="partial",
        enabled_by_default=True,
        tool_keys=("opencode",),
        kind="local",
        scheduler_alias="ingest_opencode_local",
        ingest_kwargs=_opencode_kwargs,
        capability_exactness={"quota": "exact"},
    ),
    _spec(
        "zcode_local",
        "spend_app.adapters.zcode_local:ingest",
        ("usage", "activity"),
        stability="official",
        exactness="derived",
        enabled_by_default=True,
        tool_keys=("opencode",),
        kind="local",
        scheduler_alias="ingest_zcode_local",
        ingest_kwargs=_zcode_kwargs,
        capability_exactness={"activity": "exact"},
    ),
    _spec(
        "grok_local",
        "spend_app.adapters.grok_local:ingest",
        ("usage", "quota", "activity"),
        stability="experimental",
        exactness="derived",
        enabled_by_default=True,
        tool_keys=("grok",),
        kind="local",
        scheduler_alias="ingest_grok_local",
        ingest_kwargs=_grok_kwargs,
        capability_exactness={"quota": "exact"},
    ),
    _spec(
        "antigravity_local",
        "spend_app.adapters.antigravity_local:ingest",
        ("usage", "quota", "activity"),
        stability="experimental",
        exactness="derived",
        enabled_by_default=True,
        tool_keys=("antigravity",),
        kind="local",
        scheduler_alias="ingest_antigravity_local",
        ingest_kwargs=_pricing_only_kwargs,
        capability_exactness={"quota": "exact", "activity": "exact"},
    ),
    _spec(
        "muse_local",
        "spend_app.adapters.muse_local:ingest",
        ("usage", "quota"),
        stability="experimental",
        exactness="partial",
        enabled_by_default=True,
        tool_keys=("muse",),
        kind="local",
        scheduler_alias="ingest_muse_local",
        ingest_kwargs=_muse_kwargs,
        capability_exactness={"quota": "exact"},
    ),
    _spec(
        "copilot_local",
        "spend_app.adapters.copilot_local:ingest",
        ("usage",),
        stability="experimental",
        exactness="derived",
        enabled_by_default=True,
        tool_keys=("copilot",),
        kind="local",
        scheduler_alias="ingest_copilot_local",
        ingest_kwargs=_copilot_kwargs,
    ),
    _spec(
        "qoder_local",
        "spend_app.adapters.qoder_local:ingest",
        ("usage",),
        stability="experimental",
        exactness="derived",
        enabled_by_default=True,
        tool_keys=("qoder",),
        kind="local",
        scheduler_alias="ingest_qoder_local",
        ingest_kwargs=_qoder_kwargs,
    ),
    _spec(
        "minimax_local",
        "spend_app.adapters.minimax_local:ingest",
        ("usage",),
        stability="experimental",
        exactness="derived",
        enabled_by_default=True,
        tool_keys=("minimax",),
        kind="local",
        scheduler_alias="ingest_minimax_local",
        ingest_kwargs=_minimax_kwargs,
    ),
    _spec(
        "openai_admin",
        "spend_app.adapters.openai_admin:ingest",
        ("usage", "admin"),
        stability="official",
        exactness="exact",
        enabled_by_default=True,
        tool_keys=("codex",),
        kind="admin",
        scheduler_alias="ingest_openai_admin",
        ingest_kwargs=_openai_admin_kwargs,
    ),
    _spec(
        "anthropic_admin",
        "spend_app.adapters.anthropic_admin:ingest",
        ("usage", "admin"),
        stability="official",
        exactness="exact",
        enabled_by_default=True,
        tool_keys=("claude-code",),
        kind="admin",
        scheduler_alias="ingest_anthropic_admin",
        ingest_kwargs=_anthropic_admin_kwargs,
    ),
    _spec(
        "openrouter",
        "",
        ("quota",),
        stability="official",
        exactness="exact",
        enabled_by_default=True,
        tool_keys=(),
    ),
    _spec(
        "deepseek",
        "",
        ("quota",),
        stability="official",
        exactness="exact",
        enabled_by_default=False,
        tool_keys=(),
    ),
    _spec(
        "xai",
        "",
        (),
        stability="experimental",
        exactness="unavailable",
        enabled_by_default=False,
        tool_keys=("xai",),
    ),
)


class ProviderRegistry:
    """Live view of ``PROVIDERS`` so tests can monkeypatch the tuple."""

    def __iter__(self):
        return iter(PROVIDERS)

    def __len__(self) -> int:
        return len(PROVIDERS)

    def get(self, key: str) -> ProviderSpec | None:
        for spec in PROVIDERS:
            if spec.key == key:
                return spec
        return None

    def local_ingest(self) -> tuple[ProviderSpec, ...]:
        return tuple(spec for spec in PROVIDERS if spec.kind == "local" and spec.has_ingest)

    def admin_ingest(self) -> tuple[ProviderSpec, ...]:
        return tuple(spec for spec in PROVIDERS if spec.kind == "admin" and spec.has_ingest)

    def reports(self) -> list[dict]:
        return [spec.as_report() for spec in PROVIDERS]


REGISTRY = ProviderRegistry()


def get_provider(key: str) -> ProviderSpec | None:
    return REGISTRY.get(key)


def capability_reports() -> list[dict]:
    return REGISTRY.reports()


def iter_local_ingest(
    settings: Settings, pricing: PricingEngine
) -> Sequence[tuple[ProviderSpec, dict]]:
    jobs = []
    for spec in REGISTRY.local_ingest():
        if spec.skip_if is not None and spec.skip_if(settings):
            continue
        jobs.append((spec, spec.build_ingest_kwargs(settings, pricing)))
    return tuple(jobs)


def iter_admin_ingest(
    settings: Settings, pricing: PricingEngine, *, start, end
) -> Sequence[tuple[ProviderSpec, dict]]:
    jobs = []
    for spec in REGISTRY.admin_ingest():
        if spec.skip_if is not None and spec.skip_if(settings):
            continue
        jobs.append((spec, spec.build_ingest_kwargs(settings, pricing, start=start, end=end)))
    return tuple(jobs)


__all__ = (
    "CAPABILITIES",
    "CAPABILITY_NAMES",
    "EXACTNESS",
    "PROVIDERS",
    "REGISTRY",
    "RETIRED_SOURCES",
    "STABILITIES",
    "Capability",
    "Exactness",
    "IngestKind",
    "ProviderRegistry",
    "ProviderSpec",
    "Stability",
    "capability_reports",
    "get_provider",
    "ingest_anthropic_admin",
    "ingest_antigravity_local",
    "ingest_claude_local",
    "ingest_codex_local",
    "ingest_copilot_local",
    "ingest_grok_local",
    "ingest_minimax_local",
    "ingest_muse_local",
    "ingest_opencode_local",
    "ingest_openai_admin",
    "ingest_qoder_local",
    "ingest_traycer_local",
    "ingest_zcode_local",
    "iter_admin_ingest",
    "iter_local_ingest",
)
