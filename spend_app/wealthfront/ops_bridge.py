"""Window controls, H11 setup/settings, and H10 ops/plans bridge mixin."""

from __future__ import annotations

import base64
import logging
import math
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode
from uuid import uuid4

from spend_app.error_codes import format_error
from spend_app.native_desktop import DesktopError
from spend_app.native_onboarding import build_setup_scan_data
from spend_app.wealthfront import _wf_attr
from spend_app.wealthfront.clipboard import (
    _demo_freshness,
    _demo_health,
    _demo_week_share,
    _png_to_cf_dib,
    _write_win32_clipboard,
)
from spend_app.wealthfront.providers import EDGE_HITS

LOGGER = logging.getLogger("spend_app.wealthfront_window")


def _win32_resize_user32():
    """Return a private ``user32`` WinDLL handle with explicit 64-bit resize prototypes."""
    import ctypes
    from ctypes import wintypes

    # Preserve compatibility with Windows unit tests that monkeypatch ctypes.windll.
    windll = getattr(ctypes, "windll", None)
    loader = getattr(ctypes, "LibraryLoader", None)
    if windll is not None and loader is not None and not isinstance(windll, loader):
        return windll.user32

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.ReleaseCapture.argtypes = []
    user32.ReleaseCapture.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.PostMessageW.restype = wintypes.BOOL
    return user32


def _is_local_only_machines(machines: list | None) -> bool:
    """Return True when ``machines`` is empty or contains only the ``local`` placeholder."""
    if not machines:
        return True
    ids = [
        str(item.get("id") or "").strip()
        for item in machines
        if isinstance(item, dict)
    ]
    return not ids or all(mid == "local" for mid in ids)


class _OpsBridgeMixin:
    """Window controls, H11 setup/settings/notifications, and H10 ops/plans methods."""

    def minimize_window(self) -> None:
        if self._window is not None:
            self._window.minimize()

    def show_tab(self) -> dict:
        """Shrink to the tab: hide this window and show the always-on-top tab."""
        if self._surfaces is None:
            LOGGER.warning("Shrink to tab was asked for but no tab is attached; minimizing instead")
            self.minimize_window()
            return {"ok": False, "fallback": "minimize"}
        LOGGER.info("Shrink to tab requested")
        self._surfaces.show_tab()
        return {"ok": True}

    def close_window(self) -> dict:
        """The X button: hide to the tray when allowed, otherwise quit."""
        if self._host is not None:
            return {"ok": True, "hidden": self._host.close()}
        if self._window is not None:
            self._window.destroy()
        return {"ok": True, "hidden": False}

    def begin_resize(self, edge: str) -> None:
        if sys.platform != "win32":
            return
        hit = EDGE_HITS.get(str(edge or "").lower())
        hwnd = self._hwnd_getter() if hasattr(self, "_hwnd_getter") else 0
        if not hit or not hwnd:
            return
        try:
            user32 = _win32_resize_user32()
            user32.ReleaseCapture()
            user32.PostMessageW(hwnd, 0xA1, hit, 0)  # WM_NCLBUTTONDOWN
        except OSError:
            pass

    # -- H11 settings ------------------------------------------------------

    def _ensure_ready(self) -> None:
        with self._lock:
            if self._demo or self._service_ready:
                return
            client = self._client
        client.ensure_service()
        with self._lock:
            self._service_ready = True

    @staticmethod
    def _h11_error(exc: BaseException, fallback_code: str = "APP-901") -> dict:
        code = getattr(exc, "code", None) or fallback_code
        msg = str(exc) if isinstance(exc, DesktopError) and str(exc) else format_error(code)
        return {"ok": False, "code": code, "error": msg}

    def get_setup_scan(self) -> dict:
        try:
            self._ensure_ready()
            return _wf_attr("build_setup_scan_data", build_setup_scan_data)(
                self._client, demo=self._demo
            )
        except DesktopError as exc:
            return self._h11_error(exc)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "code": "APP-901", "error": format_error("APP-901")}

    def run_setup_scan(self) -> dict:
        scan_builder = _wf_attr("build_setup_scan_data", build_setup_scan_data)
        if self._demo:
            data = scan_builder(self._client, demo=True)
            data["started"] = data.get("checkedAt")
            return data
        try:
            self._ensure_ready()
            scan_res = self._client.request("/api/setup/scan", {})
            data = scan_builder(self._client, demo=False)
            if isinstance(scan_res, dict):
                data["started"] = scan_res.get("started")
                data["harnesses"] = scan_res.get("harnesses") or []
            return data
        except DesktopError as exc:
            return self._h11_error(exc)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "code": "APP-901", "error": format_error("APP-901")}

    def get_setup_progress(self) -> dict:
        if self._demo:
            progress = (
                _wf_attr("build_setup_scan_data", build_setup_scan_data)(
                    self._client, demo=True
                ).get("progress")
                or {}
            )
            return {
                "ok": True,
                "heartbeat": progress.get("heartbeat") or {},
                "sources": progress.get("sources") or [],
            }
        try:
            self._ensure_ready()
            res = self._client.request("/api/setup/progress")
            return {
                "ok": True,
                "heartbeat": res.get("heartbeat") or {},
                "sources": res.get("sources") or [],
            }
        except DesktopError as exc:
            return self._h11_error(exc)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "code": "APP-901", "error": format_error("APP-901")}

    def set_setup_consent(self, key: str, enabled: bool) -> dict:
        if self._demo:
            return {"ok": False, "error": "Settings changes are disabled in demo mode."}
        clean_key = str(key or "").strip()
        if not clean_key:
            return {"ok": False, "error": "Choose a setting to change."}
        try:
            self._ensure_ready()
            res = self._client.request(
                "/api/setup/consent", {"switches": {clean_key: bool(enabled)}}
            )
            return {
                "ok": True,
                "consent": res.get("consent") or [],
                "warning": res.get("warning"),
            }
        except DesktopError as exc:
            return self._h11_error(exc)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "code": "APP-901", "error": format_error("APP-901")}

    def complete_onboarding(self, computer_name: str = "") -> dict:
        if self._demo:
            return {"ok": True, "setup": {"completed": True}}
        body: dict = {}
        clean_name = str(computer_name or "").strip()
        if clean_name:
            body["computerName"] = clean_name
        try:
            self._ensure_ready()
            res = self._client.request("/api/setup/complete", body)
            return {"ok": True, "setup": res.get("setup") or {}}
        except DesktopError as exc:
            return self._h11_error(exc)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "code": "APP-901", "error": format_error("APP-901")}

    def defer_onboarding(self) -> dict:
        if self._demo:
            return {"ok": True, "setup": {}}
        try:
            self._ensure_ready()
            res = self._client.request("/api/setup/defer", {})
            return {"ok": True, "setup": res.get("setup") or {}}
        except DesktopError as exc:
            return self._h11_error(exc)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "code": "APP-901", "error": format_error("APP-901")}

    def get_notification_settings(self) -> dict:
        if self._demo:
            from spend_app.notify import KINDS

            return {
                "ok": True,
                "available": False,
                "kinds": [{"key": k, "label": lbl, "on": True} for k, lbl in KINDS],
            }
        try:
            self._ensure_ready()
            res = self._client.request("/api/setup/notifications")
            return {
                "ok": True,
                "available": bool(res.get("available")),
                "kinds": res.get("kinds") or [],
            }
        except DesktopError as exc:
            return self._h11_error(exc)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "code": "APP-901", "error": format_error("APP-901")}

    def set_notification_kind(self, key: str, enabled: bool) -> dict:
        if self._demo:
            return {"ok": False, "error": "Notification changes are disabled in demo mode."}
        clean_key = str(key or "").strip()
        if not clean_key:
            return {"ok": False, "error": "Choose a notification to change."}
        try:
            self._ensure_ready()
            res = self._client.request(
                "/api/setup/notifications", {"kinds": {clean_key: bool(enabled)}}
            )
            self._service_alerts = None
            kinds = res.get("kinds") or []
            if clean_key in {"threshold", "dry"}:
                plan_on = any(
                    bool(item.get("on"))
                    for item in kinds
                    if isinstance(item, dict) and item.get("key") in {"threshold", "dry"}
                )
                self._low_quota_alerts = plan_on
                self._write_preferences()
            return {
                "ok": True,
                "available": bool(res.get("available")),
                "kinds": kinds,
                "lowQuotaAlerts": self._low_quota_alerts,
            }
        except DesktopError as exc:
            return self._h11_error(exc)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "code": "APP-901", "error": format_error("APP-901")}

    def send_test_notification(self) -> dict:
        if self._demo:
            return {"ok": False, "error": "Test notifications are disabled in demo mode."}
        try:
            self._ensure_ready()
            self._client.request("/api/setup/notifications/test", {})
            return {"ok": True}
        except DesktopError as exc:
            if exc.status_code == 502 and getattr(exc, "code", None) == "HUB-501":
                return {
                    "ok": False,
                    "error": "Windows did not show the test notification. Check Windows notification settings for BURNRATE.",
                }
            return self._h11_error(exc)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "code": "APP-901", "error": format_error("APP-901")}

    def get_diagnostics_report(self) -> dict:
        if self._demo:
            return {"ok": False, "error": "Diagnostics are disabled in demo mode."}
        try:
            self._ensure_ready()
            res = self._client.request("/api/setup/diagnostics", {})
            return {"ok": True, "text": str(res.get("text") or "")}
        except DesktopError as exc:
            return self._h11_error(exc)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "code": "APP-901", "error": format_error("APP-901")}

    def trigger_sync(self) -> dict:
        if self._demo:
            return {"ok": False, "error": "Sync is disabled in demo mode."}
        try:
            self._ensure_ready()
            raw_res = self._client.request("/api/sync/trigger", {})
            res = raw_res if isinstance(raw_res, dict) else {}
            sync_res = res.get("syncResult") if isinstance(res.get("syncResult"), dict) else None
            sync_failed = res.get("ok") is False or (
                sync_res is not None and sync_res.get("ok") is False
            )
            raw_setup = res.get("setup")
            setup_payload = raw_setup if isinstance(raw_setup, dict) and raw_setup else None
            spoke_cfg = (
                setup_payload.get("spokeConfig")
                if isinstance(setup_payload, dict)
                and isinstance(setup_payload.get("spokeConfig"), dict)
                else {}
            )
            has_owner_session = bool(self._owner_session_status().get("hasOwnerSession"))
            is_spoke_or_cloud = bool(
                has_owner_session
                or (isinstance(setup_payload, dict) and setup_payload.get("role") == "spoke")
                or spoke_cfg.get("enabled")
                or spoke_cfg.get("hubConfigured")
                or spoke_cfg.get("hasOwnerSession")
                or spoke_cfg.get("hasToken")
            )
            if not is_spoke_or_cloud:
                is_spoke_or_cloud = bool(self._get_machine_token())

            raw_machines = res.get("machines") if isinstance(res.get("machines"), list) else None
            machines_payload: list | None = None
            if is_spoke_or_cloud and _is_local_only_machines(raw_machines):
                if not sync_failed:
                    try:
                        listed = self.list_computers()
                    except Exception:
                        listed = None
                    if (
                        isinstance(listed, dict)
                        and listed.get("ok")
                        and isinstance(listed.get("machines"), list)
                        and not _is_local_only_machines(listed.get("machines"))
                    ):
                        machines_payload = listed["machines"]
            elif isinstance(raw_machines, list):
                machines_payload = raw_machines

            if sync_failed:
                raw_err = str((sync_res or {}).get("error") or res.get("error") or "sync_failed")
                code = (sync_res or {}).get("code") or (
                    "NET-001"
                    if raw_err == "hub_unreachable"
                    else "AUTH-101"
                    if raw_err == "hub_rejected"
                    else "SYNC-201"
                )
                out = {
                    "ok": False,
                    "code": code,
                    "error": format_error(code),
                    "rawError": raw_err,
                    "triggeredAt": res.get("triggeredAt"),
                    "syncResult": sync_res,
                }
                if setup_payload is not None:
                    out["setup"] = setup_payload
                if machines_payload is not None:
                    out["machines"] = machines_payload
                return out
            with self._owner_session_lock:
                self._sync_gen += 1
                self._sync_status = "ok"
                self._sync_error_code = None
                self._sync_error_message = None
            out = {
                "ok": True,
                "triggeredAt": res.get("triggeredAt"),
                "syncResult": sync_res,
            }
            if setup_payload is not None:
                out["setup"] = setup_payload
            if machines_payload is not None:
                out["machines"] = machines_payload
            return out
        except DesktopError as exc:
            return self._h11_error(exc, fallback_code="SYNC-201")
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "code": "SYNC-201", "error": format_error("SYNC-201")}


    # H10 ops/hud

    def set_hud_mini(self, enabled: bool) -> dict:
        """Retired with the in-page mini bar; kept so a stale page never throws."""
        return {"ok": True, "hudMini": False}

    def set_hud_density(self, density: str) -> dict:
        val = str(density or "").strip().lower()
        self._hud_density = val if val in {"compact", "comfortable"} else "compact"
        self._write_preferences()
        return {"ok": True, "hudDensity": self._hud_density}

    def copy_image_to_clipboard(self, data_url: str) -> dict:
        if not isinstance(data_url, str) or not data_url.startswith("data:image/png;base64,"):
            return {"ok": False, "error": "Expected a PNG data URL."}
        b64 = data_url.split(",", 1)[1].strip()
        if not b64 or len(b64) > 16_000_000:
            return {"ok": False, "error": "Image payload size out of bounds."}
        try:
            png_bytes = base64.b64decode(b64, validate=True)
            dib_bytes = _wf_attr("_png_to_cf_dib", _png_to_cf_dib)(png_bytes)
            _wf_attr("_write_win32_clipboard", _write_win32_clipboard)(png_bytes, dib_bytes)
        except Exception as exc:  # noqa: BLE001 -- surfaced cleanly to UI
            LOGGER.debug("Copy image to clipboard failed", exc_info=True)
            return {"ok": False, "error": str(exc) or "Could not copy image to clipboard."}
        return {"ok": True}

    def get_diagnostics_data(self) -> dict:
        with self._lock:
            demo = self._demo
            client = self._client
            need_ensure = not self._service_ready
        if demo:
            return {
                "ok": True,
                "health": _wf_attr("_demo_health", _demo_health)(),
                "freshness": _wf_attr("_demo_freshness", _demo_freshness)(),
                "pendingRevokeCount": 0,
            }
        try:
            if need_ensure:
                client.ensure_service()
                with self._lock:
                    self._service_ready = True
            health = self._safe_request("/api/spend/health", client=client)
            freshness = self._safe_request("/api/spend/freshness", client=client)
            if health is None and freshness is None:
                return {"ok": False, "error": "Diagnostics unavailable."}
            out = {"ok": True, "health": health, "freshness": freshness}
            db_path = self._db_path()
            from spend_app.connection_secrets import (
                has_revoke_retention_warning,
                pending_revoke_count,
            )

            if db_path is not None or self._vault is not None:
                out["pendingRevokeCount"] = pending_revoke_count(
                    db_path, vault=self._resolve_vault()
                )
            if has_revoke_retention_warning():
                out["pendingRevokeRetentionWarning"] = True
            return out
        except DesktopError as exc:
            return {"ok": False, "error": str(exc)}
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "error": "Could not load diagnostics."}

    def get_week_share_data(self, machine: str = "all") -> dict:
        with self._lock:
            demo = self._demo
            client = self._client
            need_ensure = not self._service_ready
        if demo:
            return {"ok": True, "week": _wf_attr("_demo_week_share", _demo_week_share)()}
        use_machine = machine or "all"
        try:
            if need_ensure:
                client.ensure_service()
                with self._lock:
                    self._service_ready = True
            data = client.request(
                "/api/spend/share/week?" + urlencode({"machine": use_machine})
            )
            return {"ok": True, "week": data}
        except DesktopError as exc:
            return {"ok": False, "error": str(exc)}
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "error": "Could not build weekly share card."}

    def get_setup_check(self) -> dict:
        with self._lock:
            demo = self._demo
            client = self._client
            need_ensure = not self._service_ready
        if demo:
            return {"ok": True, "check": {"plans": {"active": [], "suggestions": []}}}
        try:
            if need_ensure:
                client.ensure_service()
                with self._lock:
                    self._service_ready = True
            data = self._safe_request("/api/setup/check", client=client)
            if not isinstance(data, dict):
                return {"ok": False, "error": "Setup check unavailable."}
            return {"ok": True, "check": data}
        except DesktopError as exc:
            return {"ok": False, "error": str(exc)}
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "error": "Could not check suggested plans."}

    def _request_plan_settings(self, path: str, body: dict | None = None) -> dict:
        with self._lock:
            demo = self._demo
            client = self._client
            need_ensure = not self._service_ready
        if demo:
            return {"ok": False, "error": "Plan settings are unavailable in sample data."}
        try:
            if need_ensure:
                client.ensure_service()
                with self._lock:
                    self._service_ready = True
            response = client.request(path) if body is None else client.request(path, body)
            if body is None and (
                not isinstance(response.get("plans"), list)
                or not isinstance(response.get("tools"), (list, tuple))
                or not isinstance(response.get("cadences"), (list, tuple))
                or not response.get("today")
                or not response.get("authority")
            ):
                return {"ok": False, "error": "Could not read the plan settings from this service."}
            return {"ok": True, "result": response}
        except DesktopError as exc:
            if exc.status_code == 409:
                return {"ok": False, "error": "These plans changed. Reload plans before trying again."}
            if body is None and exc.status_code == 503:
                return {"ok": False, "error": "Connect to your hub and sign in to load plans."}
            if body is not None and exc.status_code == 422:
                return {"ok": False, "error": "Check the plan price and dates. Plan terms must have valid dates and cannot overlap."}
            return {"ok": False, "error": str(exc)}
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "error": "Could not load or save plans."}

    def get_plan_settings(self) -> dict:
        return self._request_plan_settings("/api/subscriptions?manage=true")

    def change_plan(self, authority: str, mutation: dict) -> dict:
        if not isinstance(authority, str) or not re.fullmatch(r"local|hub-[0-9a-f]{64}", authority):
            return {"ok": False, "error": "Reload plans before saving."}
        if not isinstance(mutation, dict) or mutation.get("operation") not in ("add", "schedule", "end", "correct"):
            return {"ok": False, "error": "Invalid plan change."}
        return self._request_plan_settings("/api/subscriptions?" + urlencode({"authority": authority}), mutation)

    def confirm_suggested_plan(self, suggestion: dict) -> dict:
        from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

        if self._demo:
            return {"ok": False, "error": "Plan changes are disabled in demo mode."}
        if not isinstance(suggestion, dict):
            return {"ok": False, "error": "Invalid plan suggestion."}
        name = str(suggestion.get("name") or "").strip()
        tool_key = str(suggestion.get("tool_key") or "").strip()
        cadence = str(suggestion.get("cadence") or "monthly").strip() or "monthly"
        raw_amount = suggestion.get("amount_usd")
        if isinstance(raw_amount, bool) or raw_amount is None:
            return {"ok": False, "error": "Invalid plan amount or provider."}
        if isinstance(raw_amount, float) and not math.isfinite(raw_amount):
            return {"ok": False, "error": "Invalid plan amount or provider."}
        try:
            amount = Decimal(str(raw_amount).strip())
        except (InvalidOperation, ValueError, TypeError):
            return {"ok": False, "error": "Invalid plan amount or provider."}
        if (
            not name
            or not tool_key
            or not amount.is_finite()
            or amount < Decimal("0.01")
            or amount > Decimal("1000000")
        ):
            return {"ok": False, "error": "Invalid plan amount or provider."}
        formatted_amount = str(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        if formatted_amount == "0.00":
            return {"ok": False, "error": "Invalid plan amount or provider."}
        now_utc = datetime.now(UTC)
        month_start = f"{now_utc.year:04d}-{now_utc.month:02d}-01"
        body = {
            "operation": "add",
            "request_id": f"desktop-hud-plan-{uuid4()}",
            "values": {
                "name": name,
                "tool_key": tool_key,
                "amount_usd": formatted_amount,
                "cadence": cadence,
                "start_date": month_start,
                "end_date": None,
            },
        }
        try:
            self._ensure_ready()
            res = self._client.request("/api/subscriptions", body)
            return {"ok": True, "result": res}
        except DesktopError as exc:
            return {"ok": False, "error": str(exc)}
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "error": "Could not save plan."}

    # -- Wave 2 reliability & usability ops --------------------------------

    def restart_service(self) -> dict:
        with self._lock:
            demo = self._demo
            client = self._client
            if not demo:
                self._service_ready = False
        if demo:
            return {
                "ok": False,
                "port": None,
                "error": "Service restart is disabled in demo mode.",
                "code": None,
            }
        try:
            restart_fn = getattr(client, "restart_service", None)
            if callable(restart_fn):
                res = restart_fn()
                if isinstance(res, dict) and res.get("ok") is False:
                    code = res.get("code") or "APP-901"
                    return {
                        "ok": False,
                        "port": res.get("port", getattr(client, "port", None)),
                        "error": str(res.get("error") or format_error(code)),
                        "code": code,
                    }
            else:
                client.ensure_service()
            with self._lock:
                self._service_ready = True
            return {
                "ok": True,
                "port": getattr(client, "port", None),
                "error": None,
                "code": None,
            }
        except DesktopError as exc:
            code = getattr(exc, "code", None) or "APP-901"
            msg = str(exc) or format_error(code)
            return {
                "ok": False,
                "port": getattr(client, "port", None),
                "error": msg,
                "code": code,
            }
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {
                "ok": False,
                "port": getattr(client, "port", None),
                "error": format_error("APP-901"),
                "code": "APP-901",
            }

    def hotkey_state(self) -> dict:
        if getattr(self, "_hotkey", None) is not None:
            return self._hotkey.state()
        from spend_app import native_hotkey as _native_hotkey

        hotkey_mod = _wf_attr("native_hotkey", _native_hotkey)
        saved = self._prefs.read() if self._prefs is not None else {}
        fallback = getattr(self, "_quick_peek_hotkey", hotkey_mod.DEFAULT_SHORTCUT)
        shortcut = hotkey_mod.normalize_shortcut(
            saved.get(hotkey_mod.PREF_KEY, fallback)
        )
        return {
            "ok": True,
            "supported": sys.platform == "win32",
            "enabled": shortcut != hotkey_mod.DEFAULT_SHORTCUT,
            "shortcut": shortcut,
            "registered": False,
            "conflict": False,
            "presets": hotkey_mod.presets_list(),
            "error": None,
        }

    def set_quick_peek_hotkey(self, shortcut: str) -> dict:
        from spend_app import native_hotkey as _native_hotkey

        hotkey_mod = _wf_attr("native_hotkey", _native_hotkey)
        normalized = hotkey_mod.normalize_shortcut(shortcut)
        self._quick_peek_hotkey = normalized
        if getattr(self, "_hotkey", None) is not None:
            return self._hotkey.set_shortcut(normalized)
        if self._prefs is not None:
            self._prefs.update({hotkey_mod.PREF_KEY: normalized})
        return self.hotkey_state()

    def run_diagnostics_health(self) -> dict:
        if self._demo:
            from spend_app.db import utc_now

            return {
                "ok": True,
                "checkedAt": utc_now(),
                "checks": [
                    {
                        "id": "database",
                        "name": "Local database",
                        "status": "ok",
                        "detail": "Sample data mode (no local database touched).",
                    },
                    {
                        "id": "wal",
                        "name": "Write-ahead log",
                        "status": "ok",
                        "detail": "Sample data mode.",
                    },
                    {
                        "id": "pricing",
                        "name": "Pricing cards",
                        "status": "ok",
                        "detail": "Sample pricing cards loaded; 0 unpriced models.",
                    },
                    {
                        "id": "service",
                        "name": "Local service",
                        "status": "ok",
                        "detail": "Sample data mode.",
                    },
                    {
                        "id": "backups",
                        "name": "Database backups",
                        "status": "ok",
                        "detail": "Sample data mode.",
                    },
                ],
                "dbSizeBytes": 0,
                "walSizeBytes": 0,
                "unpricedModels": 0,
                "lastRecovery": None,
                "error": None,
            }
        settings = getattr(self._client, "settings", None)
        if settings is None:
            return {
                "ok": False,
                "checkedAt": None,
                "checks": [],
                "dbSizeBytes": None,
                "walSizeBytes": None,
                "unpricedModels": 0,
                "lastRecovery": None,
                "error": "Diagnostics settings unavailable.",
            }
        try:
            from spend_app import diagnostics_repair

            return diagnostics_repair.run_health_check(
                settings,
                port=getattr(self._client, "port", None),
                client=self._client,
            )
        except Exception:
            LOGGER.debug("Diagnostics health check failed", exc_info=True)
            return {
                "ok": False,
                "checkedAt": None,
                "checks": [],
                "dbSizeBytes": None,
                "walSizeBytes": None,
                "unpricedModels": 0,
                "lastRecovery": None,
                "error": "Could not run diagnostics health check.",
            }

    def run_diagnostics_repair(self, action: str = "all_safe") -> dict:
        if self._demo:
            return {
                "ok": False,
                "actions": [],
                "health": None,
                "error": "Diagnostics repair is disabled in demo mode.",
            }
        settings = getattr(self._client, "settings", None)
        if settings is None:
            return {
                "ok": False,
                "actions": [],
                "health": None,
                "error": "Diagnostics settings unavailable.",
            }
        try:
            from spend_app import diagnostics_repair

            if action == "restart_service":
                with self._lock:
                    self._service_ready = False
            result = diagnostics_repair.run_repair_action(
                settings, action, client=self._client
            )
            if action == "restart_service" and result.get("ok"):
                with self._lock:
                    self._service_ready = True
            return result
        except Exception:
            LOGGER.debug("Diagnostics repair failed", exc_info=True)
            return {
                "ok": False,
                "actions": [],
                "health": None,
                "error": "Could not run diagnostics repair.",
            }

    def export_support_bundle(self) -> dict:
        if self._demo:
            return {
                "ok": False,
                "cancelled": False,
                "filename": None,
                "bytes": None,
                "error": "Support bundle export is disabled in demo mode.",
            }
        if self._window is None:
            return {
                "ok": False,
                "cancelled": False,
                "filename": None,
                "bytes": None,
                "error": "Window is not ready for support bundle export.",
            }
        settings = getattr(self._client, "settings", None)
        if settings is None:
            return {
                "ok": False,
                "cancelled": False,
                "filename": None,
                "bytes": None,
                "error": "Diagnostics settings unavailable.",
            }
        default_name = f"burnrate-support-{datetime.now(UTC).strftime('%Y%m%d')}.zip"
        prev_busy = self._ui_busy
        self._ui_busy = True
        selected = None
        try:
            import webview

            selected = self._window.create_file_dialog(
                webview.FileDialog.SAVE,
                save_filename=default_name,
                file_types=("ZIP archives (*.zip)",),
            )
        except (ImportError, OSError, AttributeError, RuntimeError) as exc:
            LOGGER.debug("Support bundle save dialog skipped: %s", exc)
            return {
                "ok": False,
                "cancelled": False,
                "filename": None,
                "bytes": None,
                "error": "Could not open save dialog.",
            }
        finally:
            self._ui_busy = prev_busy

        chosen = ""
        if isinstance(selected, str):
            chosen = selected.strip()
        elif isinstance(selected, (list, tuple)) and len(selected) > 0:
            chosen = str(selected[0] or "").strip()
        if not chosen:
            return {
                "ok": False,
                "cancelled": True,
                "filename": None,
                "bytes": None,
                "error": None,
            }

        try:
            from spend_app import diagnostics_repair

            res = diagnostics_repair.build_support_bundle_zip(
                settings, Path(chosen), client=self._client
            )
            if not res.get("ok"):
                return {
                    "ok": False,
                    "cancelled": False,
                    "filename": None,
                    "bytes": None,
                    "error": res.get("error") or "Could not create support bundle.",
                }
            return {
                "ok": True,
                "cancelled": False,
                "filename": res.get("filename"),
                "bytes": res.get("bytes"),
                "error": None,
            }
        except Exception:
            LOGGER.debug("Support bundle export failed", exc_info=True)
            return {
                "ok": False,
                "cancelled": False,
                "filename": None,
                "bytes": None,
                "error": "Could not create support bundle.",
            }

    def connect_all_detected(self) -> dict:
        if self._demo:
            return {
                "ok": False,
                "connected": [],
                "skipped": [],
                "failed": [],
                "error": "Connecting sources is disabled in demo mode.",
            }
        try:
            self._ensure_ready()
        except DesktopError as exc:
            return {
                "ok": False,
                "connected": [],
                "skipped": [],
                "failed": [],
                "error": str(exc) or format_error(getattr(exc, "code", None) or "APP-901"),
            }
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {
                "ok": False,
                "connected": [],
                "skipped": [],
                "failed": [],
                "error": format_error("APP-901"),
            }

        onboarding = self.get_onboarding_data()
        if not isinstance(onboarding, dict) or onboarding.get("ok") is False:
            return {
                "ok": False,
                "connected": [],
                "skipped": [],
                "failed": [],
                "error": str((onboarding or {}).get("error") or "Could not read detected tools."),
            }

        tools = [t for t in (onboarding.get("tools") or []) if isinstance(t, dict)]
        needs_fallback = any(
            ("location" not in t or "revision" not in t or "detectedProfiles" not in t)
            for t in tools
        )
        conns_by_source: dict[str, dict] = {}
        if needs_fallback:
            conns_res = self._safe_request("/api/connections") or {}
            for row in conns_res.get("connections") or []:
                if isinstance(row, dict) and row.get("source"):
                    conns_by_source[str(row["source"])] = row

        connected: list[dict] = []
        skipped: list[dict] = []
        failed: list[dict] = []

        for tool in tools:
            source = str(tool.get("source") or "").strip()
            if not source:
                continue
            name = str(tool.get("name") or source)
            conn_row = conns_by_source.get(source) or {}
            is_detected = bool(tool.get("detected"))
            is_active = bool(tool.get("active"))
            manual_only = bool(tool.get("manualOnly"))
            location = str(tool.get("location") or conn_row.get("location") or "").strip()
            raw_rev = tool.get("revision")
            if raw_rev is None:
                raw_rev = conn_row.get("revision")
                if raw_rev is None:
                    profs = [
                        p for p in (conn_row.get("profiles") or []) if isinstance(p, dict)
                    ]
                    raw_rev = profs[0].get("revision") if profs else 0
            try:
                revision = int(raw_rev or 0)
            except (TypeError, ValueError):
                revision = 0
            if "canConnect" in tool:
                can_connect = bool(tool.get("canConnect"))
            else:
                conn_state = str(conn_row.get("state") or "").strip().lower()
                profs = [
                    p for p in (conn_row.get("profiles") or []) if isinstance(p, dict)
                ]
                def_prof = next(
                    (p for p in profs if p.get("key") == "default"),
                    profs[0] if profs else None,
                )
                prof_state = str((def_prof or {}).get("state") or "").strip().lower()
                blocked = {"not_found", "disabled", "externally_managed"}
                can_connect = (
                    bool(location)
                    and conn_state not in blocked
                    and prof_state not in blocked
                )
            if "defaultFolderExists" in tool and not tool.get("defaultFolderExists"):
                can_connect = False

            detected_profiles = (
                tool.get("detectedProfiles")
                if isinstance(tool.get("detectedProfiles"), list)
                else (
                    conn_row.get("detected")
                    if isinstance(conn_row.get("detected"), list)
                    else []
                )
            )

            if is_detected and not is_active:
                if manual_only or not can_connect or not location:
                    skipped.append(
                        {
                            "source": source,
                            "name": name,
                            "reason": "manual_only" if manual_only else "no_default_location",
                        }
                    )
                else:
                    res = self.connect_source(source, False, location, revision=revision)
                    if isinstance(res, dict) and res.get("ok"):
                        connected.append(
                            {"source": source, "name": name, "profile": "default"}
                        )
                    else:
                        failed.append(
                            {
                                "source": source,
                                "name": name,
                                "profile": "default",
                                "error": str(
                                    (res or {}).get("error") or "Could not connect source."
                                ),
                            }
                        )
            elif is_active:
                skipped.append(
                    {"source": source, "name": name, "reason": "already_connected"}
                )

            if manual_only or not (is_detected or is_active or detected_profiles):
                continue

            for cand in detected_profiles:
                if not isinstance(cand, dict):
                    continue
                cand_id = str(cand.get("candidateId") or "").strip()
                cand_folder = str(cand.get("folder") or cand.get("location") or "").strip()
                cand_name = str(cand.get("name") or "").strip()
                cand_state = str(cand.get("state") or "").strip().lower()
                if cand.get("connected") or cand.get("active") or cand_state in {
                    "receiving",
                    "added",
                    "already_monitored",
                    "awaiting_ingest",
                    "waiting_activity",
                    "receiving_usage",
                }:
                    skipped.append(
                        {
                            "source": source,
                            "name": name,
                            "candidateId": cand_id or None,
                            "reason": "already_connected",
                        }
                    )
                    continue
                if cand.get("sameAccountAs"):
                    skipped.append(
                        {
                            "source": source,
                            "name": name,
                            "candidateId": cand_id or None,
                            "reason": "duplicate_account",
                        }
                    )
                    continue
                if not cand_id and not cand_folder:
                    skipped.append(
                        {
                            "source": source,
                            "name": name,
                            "reason": "missing_candidate",
                        }
                    )
                    continue
                pres = self.add_profile(
                    source,
                    candidate_id=cand_id,
                    location=cand_folder,
                    name=cand_name,
                )
                if isinstance(pres, dict) and pres.get("ok"):
                    connected.append(
                        {
                            "source": source,
                            "name": name,
                            "candidateId": cand_id or None,
                            "profile": "detected",
                        }
                    )
                else:
                    failed.append(
                        {
                            "source": source,
                            "name": name,
                            "candidateId": cand_id or None,
                            "error": str(
                                (pres or {}).get("error") or "Could not add profile."
                            ),
                        }
                    )

        ok = bool(connected or not failed)
        return {
            "ok": ok,
            "connected": connected,
            "skipped": skipped,
            "failed": failed,
            "error": (
                None
                if ok
                else str(failed[0].get("error") or "Could not connect detected sources.")
            ),
        }

    def refresh_pricing(self) -> dict:
        if self._demo:
            return {
                "ok": False,
                "repriced": 0,
                "remainingUnpriced": 0,
                "expiringSoon": [],
                "updateAvailable": False,
                "error": "Pricing refresh is disabled in demo mode.",
            }
        cached_update = bool((getattr(self, "_last_update_info", None) or {}).get("available"))
        try:
            self._ensure_ready()
            res = self._client.request("/api/spend/pricing/refresh", {})
            if not isinstance(res, dict):
                return {
                    "ok": False,
                    "repriced": 0,
                    "remainingUnpriced": 0,
                    "expiringSoon": [],
                    "updateAvailable": cached_update,
                    "error": format_error("APP-901"),
                }
            if res.get("ok") is False:
                return {
                    "ok": False,
                    "repriced": int(res.get("repriced") or 0),
                    "remainingUnpriced": int(res.get("remainingUnpriced") or 0),
                    "expiringSoon": list(res.get("expiringSoon") or []),
                    "updateAvailable": bool(res.get("updateAvailable") or cached_update),
                    "error": str(res.get("error") or "Could not refresh pricing."),
                }
            return {
                "ok": True,
                "repriced": int(res.get("repriced") or 0),
                "remainingUnpriced": int(res.get("remainingUnpriced") or 0),
                "expiringSoon": list(res.get("expiringSoon") or []),
                "updateAvailable": bool(res.get("updateAvailable") or cached_update),
                "error": None,
            }
        except DesktopError as exc:
            code = getattr(exc, "code", None) or "APP-901"
            return {
                "ok": False,
                "repriced": 0,
                "remainingUnpriced": 0,
                "expiringSoon": [],
                "updateAvailable": cached_update,
                "error": str(exc) or format_error(code),
            }
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {
                "ok": False,
                "repriced": 0,
                "remainingUnpriced": 0,
                "expiringSoon": [],
                "updateAvailable": cached_update,
                "error": format_error("APP-901"),
            }

