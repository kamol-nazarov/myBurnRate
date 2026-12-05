"""Hub account, Cloud auth/pairing, vault, and machine management bridge mixin."""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

from spend_app.error_codes import (
    HUB_PROTOCOL_VERSION,
    CodedError,
    error_message,
    format_error,
    map_http_error,
    map_transport_error,
)
from spend_app.native_desktop import DesktopError
from spend_app.redact import redact_hub_urls
from spend_app.wealthfront import _wf_attr

LOGGER = logging.getLogger("spend_app.wealthfront_window")

_CREDENTIAL_UNSET = object()


class _StaleOwnerLifecycle(Exception):
    """Raised inside a credential transaction when a newer lifecycle took over."""


class _AccountBridgeMixin:
    """H5 Hub account, Cloud auth, pairing, vault, and machine management methods."""

    OWNER_SESSION_VAULT_REF = "burnrate-owner-session"
    MACHINE_TOKEN_VAULT_REF = "burnrate-machine-token"
    PENDING_REVOKE_VAULT_REF = "burnrate-pending-revoke"

    def connect_hub_account(
        self,
        username: str,
        password: str,
        computer_name: str = "",
        mode: str = "login",
        setup_token: str = "",
    ) -> dict:
        if self._demo:
            return {"ok": False, "error": "Hub sign-in is disabled in demo mode."}
        clean_user = (username or "").strip()
        if not clean_user:
            return {
                "ok": False,
                "code": "AUTH-106",
                "error": format_error("AUTH-106"),
            }
        auth_mode = (
            "register" if str(mode or "").strip().lower() == "register" else "login"
        )
        if auth_mode == "register":
            from spend_app.setup_wizard import MIN_PASSWORD_LENGTH, normalize_email

            normalized = normalize_email(clean_user)
            if normalized is None:
                return {
                    "ok": False,
                    "code": "AUTH-106",
                    "error": format_error("AUTH-106"),
                }
            clean_user = normalized
            if len(password) < MIN_PASSWORD_LENGTH:
                return {
                    "ok": False,
                    "code": "AUTH-105",
                    "error": format_error("AUTH-105"),
                }
        elif not password:
            return {
                "ok": False,
                "code": "AUTH-101",
                "error": format_error("AUTH-101"),
            }
        clean_comp = (computer_name or "").strip()
        try:
            res = self._client.request(
                "/api/setup/account",
                {
                    "mode": auth_mode,
                    "username": clean_user,
                    "password": password,
                    "computerName": clean_comp,
                    "testSync": True,
                },
            )
            try:
                self._client.request("/api/setup/defer", {})
            except DesktopError:
                pass
            with self._owner_session_lock:
                self._owner_session = None
                self._owner_session_expires_at = None
                self._owner_session_gen = None
                self._machine_token = None
                self._machine_token_gen = None
            self._get_owner_session_info()
            self._get_machine_token()
            self._clear_quota_cache()
            out = {
                "ok": True,
                "account": res.get("account") or {},
                "setup": res.get("setup") or {},
            }
            sync_res = res.get("syncResult")
            if isinstance(sync_res, dict) and sync_res.get("ok") is False:
                warn_code = sync_res.get("code") or "SYNC-201"
                out["warningCode"] = warn_code
                out["warning"] = format_error(warn_code)
                out["syncResult"] = sync_res
            if res.get("subscriptionHistoryPending"):
                from spend_app.setup_wizard import PLAN_HISTORY_PENDING

                out["warning"] = PLAN_HISTORY_PENDING
            return out
        except DesktopError as exc:
            code = getattr(exc, "code", None)
            if code:
                return {"ok": False, "code": code, "error": str(exc)}
            return {"ok": False, "code": "HUB-501", "error": format_error("HUB-501")}
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "code": "HUB-501", "error": format_error("HUB-501")}

    def set_account_email(self, email: str, password: str) -> dict:
        if self._demo:
            return {"ok": False, "error": "Account changes are disabled in demo mode."}
        from spend_app.setup_wizard import normalize_email

        normalized = normalize_email(email)
        if normalized is None:
            return {
                "ok": False,
                "code": "AUTH-106",
                "error": format_error("AUTH-106"),
            }
        if not password:
            return {
                "ok": False,
                "code": "AUTH-101",
                "error": format_error("AUTH-101"),
            }
        try:
            res = self._client.request(
                "/api/setup/account/email",
                {"email": normalized, "password": password},
            )
            return {
                "ok": True,
                "account": res.get("account") or {},
                "setup": res.get("setup") or {},
            }
        except DesktopError as exc:
            code = getattr(exc, "code", None)
            if code:
                return {"ok": False, "code": code, "error": str(exc)}
            return {"ok": False, "code": "HUB-501", "error": format_error("HUB-501")}
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "code": "HUB-501", "error": format_error("HUB-501")}

    def dismiss_email_prompt(self) -> dict:
        if self._demo:
            return {"ok": True}
        try:
            res = self._client.request("/api/setup/account/dismiss-email-prompt", {})
            return {"ok": True, "setup": res.get("setup") or {}}
        except DesktopError as exc:
            code = getattr(exc, "code", None)
            if code:
                return {"ok": False, "code": code, "error": str(exc)}
            return {"ok": False, "code": "HUB-501", "error": format_error("HUB-501")}
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "code": "HUB-501", "error": format_error("HUB-501")}


    def _db_path(self) -> Path | None:
        settings = getattr(self._client, "settings", None)
        path = getattr(settings, "database_path", None)
        return Path(path) if path is not None else None

    def _resolve_vault(self):
        if self._demo:
            return None
        if self._vault is not None:
            return self._vault
        db_path = self._db_path()
        if db_path is None:
            return None
        from spend_app.connection_secrets import get_vault

        return get_vault(db_path)

    def _migrate_legacy_secrets(self) -> None:
        if self._demo or self._vault is not None:
            return
        db_path = self._db_path()
        if db_path is None or not db_path.is_file():
            return
        try:
            from spend_app.sync import migrate_legacy_spoke_secrets

            migrate_legacy_spoke_secrets(db_path)
        except Exception:
            LOGGER.debug("Legacy spoke secret migration skipped", exc_info=True)

    def _capture_owner_session_with_gen(self) -> tuple[str | None, str | None, int | None]:
        db_path = self._db_path()
        db_token: str | None = None
        db_expires_at: str | None = None
        db_gen: int | None = None
        requires_sign_in = False
        if db_path is not None and db_path.is_file():
            try:
                from spend_app.db import connect
                from spend_app.setup_wizard import read_setup_state

                with connect(db_path) as conn:
                    state = read_setup_state(conn)
                spoke = state.get("spokeConfig") or {}
                db_gen = int(spoke.get("credentialGeneration") or 0)
                requires_sign_in = bool(spoke.get("requiresHubSignIn"))
                db_token = str(spoke.get("ownerSession") or "").strip() or None
                db_expires_at = spoke.get("ownerSessionExpiresAt")
            except Exception:
                db_token = None
                db_expires_at = None
                db_gen = None

        with self._owner_session_lock:
            if requires_sign_in:
                self._owner_session = None
                self._owner_session_expires_at = None
                self._owner_session_gen = db_gen
                return None, None, db_gen
            if (
                db_gen is not None
                and self._owner_session_gen is not None
                and db_gen != self._owner_session_gen
            ):
                self._owner_session = None
                self._owner_session_expires_at = None
                self._owner_session_gen = None
            if self._owner_session and (db_gen is None or self._owner_session_gen == db_gen):
                return (
                    self._owner_session,
                    self._owner_session_expires_at or db_expires_at,
                    self._owner_session_gen,
                )

            vault = self._resolve_vault()
            if vault is not None:
                try:
                    vault_token = vault.get(self.OWNER_SESSION_VAULT_REF)
                    if isinstance(vault_token, str) and vault_token.strip():
                        self._owner_session = vault_token.strip()
                        self._owner_session_expires_at = db_expires_at
                        self._owner_session_gen = db_gen
                        return self._owner_session, self._owner_session_expires_at, self._owner_session_gen
                except Exception:
                    pass

            if db_token:
                self._owner_session = db_token
                self._owner_session_expires_at = db_expires_at
                self._owner_session_gen = db_gen
                return db_token, db_expires_at, db_gen

            self._owner_session_gen = db_gen
        return None, None, db_gen

    def _get_owner_session_info(self) -> tuple[str | None, str | None]:
        token, expires_at, _gen = self._capture_owner_session_with_gen()
        return token, expires_at

    def _get_owner_session_token(self) -> str | None:
        token, _ = self._get_owner_session_info()
        return token

    def _clear_owner_session(
        self,
        *,
        expected_token: object = _CREDENTIAL_UNSET,
        expected_gen: int | None = None,
    ) -> None:
        with self._owner_session_lock:
            vault = self._resolve_vault()
            db_path = self._db_path()
            if db_path is not None and db_path.is_file():
                try:
                    from spend_app.connection_secrets import clear_spoke_credentials, read_vault_secret
                    from spend_app.sync import clear_hub_proxy_cache

                    def _prepare(_conn, current_state):
                        sp = current_state.get("spokeConfig") or {}
                        cur_gen = int(sp.get("credentialGeneration") or 0)
                        if expected_gen is not None and cur_gen != expected_gen:
                            raise _StaleOwnerLifecycle()
                        if expected_token is not _CREDENTIAL_UNSET:
                            cur_tok = (
                                read_vault_secret(db_path, self.OWNER_SESSION_VAULT_REF, vault=vault)
                                or str(sp.get("ownerSession") or "").strip()
                            )
                            if cur_tok != str(expected_token or "").strip():
                                raise _StaleOwnerLifecycle()

                    prepare_fn = (
                        _prepare
                        if (expected_token is not _CREDENTIAL_UNSET or expected_gen is not None)
                        else None
                    )
                    clear_spoke_credentials(
                        db_path,
                        clear_owner_session=True,
                        vault=vault,
                        prepare_state=prepare_fn,
                    )
                    clear_hub_proxy_cache()
                    if expected_token is _CREDENTIAL_UNSET or (self._owner_session or "") == str(
                        expected_token or ""
                    ).strip():
                        self._owner_session = None
                        self._owner_session_expires_at = None
                        self._owner_session_gen = None
                    return
                except _StaleOwnerLifecycle:
                    return
                except Exception:
                    pass
            if expected_token is not _CREDENTIAL_UNSET and (self._owner_session or "") != str(
                expected_token or ""
            ).strip():
                return
            if vault is not None:
                try:
                    vault.delete(self.OWNER_SESSION_VAULT_REF)
                except Exception:
                    pass
            self._owner_session = None
            self._owner_session_expires_at = None
            self._owner_session_gen = None

    def _resolve_hub_origin(self) -> tuple[str | None, dict | None]:
        from spend_app.config import resolve_hub_url
        from spend_app.db import connect
        from spend_app.hub_origin import hub_origin
        from spend_app.setup_wizard import read_setup_state

        raw_hub_url = ""
        try:
            raw_hub_url = resolve_hub_url()
        except ValueError as exc:
            code = "NET-003" if "HTTPS" in str(exc) else "NET-001"
            return None, {"ok": False, "code": code, "error": format_error(code)}

        if not raw_hub_url:
            db_path = self._db_path()
            if db_path is not None and db_path.is_file():
                try:
                    with connect(db_path) as conn:
                        state = read_setup_state(conn)
                    raw_hub_url = str((state.get("spokeConfig") or {}).get("hubUrl") or "").strip()
                except Exception:
                    raw_hub_url = ""

        if not raw_hub_url:
            return None, {"ok": False, "code": "NET-001", "error": format_error("NET-001")}

        try:
            return hub_origin(raw_hub_url), None
        except ValueError as exc:
            code = "NET-003" if "HTTPS" in str(exc) else "NET-001"
            return None, {"ok": False, "code": code, "error": format_error(code)}

    def _call_hub(
        self,
        hub_url: str,
        method: str,
        path: str,
        *,
        json_body: dict | None = None,
        token: str | None = None,
        handshake: bool = False,
        fresh_session: bool = False,
        flush_pending: bool = True,
    ) -> tuple[dict | None, object | None, dict | None]:
        import httpx
        from spend_app.connection_secrets import credential_origin_allowed
        from spend_app.setup_wizard import _hub_protocol_handshake
        from spend_app.sync import _HUB_TEST_CLIENTS

        test_client = _HUB_TEST_CLIENTS.get(hub_url)
        headers = {
            "X-BURNRATE-Request": "1",
            "X-BURNRATE-Protocol": str(HUB_PROTOCOL_VERSION),
        }
        if json_body is not None:
            headers["Content-Type"] = "application/json"

        if token and not fresh_session:
            db_path = self._db_path()
            if db_path is not None and db_path.is_file():
                from spend_app.db import connect
                from spend_app.setup_wizard import read_setup_state

                try:
                    with connect(db_path) as connection:
                        spoke = read_setup_state(connection)["spokeConfig"]
                    if not credential_origin_allowed(db_path, token, hub_url, spoke, vault=self._resolve_vault()):
                        raise ValueError("Hub credential is outside its issuing origin.")
                except (OSError, ValueError):
                    return None, None, {"ok": False, "code": "AUTH-107",
                                        "error": format_error("AUTH-107")}
        try:
            if handshake:
                _hub_protocol_handshake(hub_url, test_client)
            if flush_pending and path != "/api/auth/logout":
                try:
                    from spend_app.connection_secrets import flush_pending_revokes

                    flush_pending_revokes(
                        self._db_path(),
                        hub_url,
                        vault=self._resolve_vault(),
                        client=test_client,
                    )
                except Exception:
                    pass
            if token and not fresh_session and path not in {"/api/auth/session/rotate", "/api/auth/logout"}:
                db_path = self._db_path()
                if db_path is not None and db_path.is_file():
                    from spend_app.sync import ensure_fresh_owner_session

                    fresh_token = ensure_fresh_owner_session(
                        db_path,
                        hub_url,
                        token,
                        vault=self._resolve_vault(),
                        client=test_client,
                    )
                    if fresh_token != token:
                        with self._owner_session_lock:
                            if self._owner_session == token:
                                self._owner_session = fresh_token
                                self._owner_session_gen = None
                        token = fresh_token
            if token:
                headers["Authorization"] = f"Bearer {token}"
            if test_client is not None:
                cookies = getattr(test_client, "cookies", None)
                saved_jar = (
                    list(cookies.jar)
                    if cookies is not None and hasattr(cookies, "jar")
                    else None
                )
                if cookies is not None:
                    cookies.clear()
                try:
                    if method == "GET":
                        try:
                            res = test_client.get(path, headers=headers, follow_redirects=False)
                        except TypeError:
                            res = test_client.get(path, headers=headers)
                    else:
                        try:
                            res = test_client.post(path, json=json_body, headers=headers, follow_redirects=False)
                        except TypeError:
                            res = test_client.post(path, json=json_body, headers=headers)
                finally:
                    if cookies is not None and saved_jar is not None:
                        cookies.clear()
                        for cookie in saved_jar:
                            cookies.jar.set_cookie(cookie)
            else:
                from spend_app.hub_response import bounded_request

                with httpx.Client(timeout=10.0, trust_env=False, follow_redirects=False) as http:
                    url = f"{hub_url}{path}"
                    if method == "GET":
                        res = bounded_request(http, "GET", url, headers=headers)
                    else:
                        res = bounded_request(http, "POST", url, json=json_body, headers=headers)
        except CodedError as exc:
            if token and not fresh_session and exc.code == "AUTH-107":
                with self._owner_session_lock:
                    if self._owner_session == token:
                        self._owner_session = None
                        self._owner_session_expires_at = None
                        self._owner_session_gen = None
            msg = redact_hub_urls(error_message(exc.code, retry_after=exc.retry_after))
            return None, None, {
                "ok": False,
                "code": exc.code,
                "message": msg,
                "error": redact_hub_urls(str(exc)),
                "retryAfter": exc.retry_after,
            }
        except Exception as exc:
            code, _ = map_transport_error(exc)
            return None, None, {
                "ok": False,
                "code": code,
                "message": redact_hub_urls(error_message(code)),
                "error": redact_hub_urls(format_error(code)),
            }

        try:
            data = res.json() if getattr(res, "content", b"") else {}
        except ValueError:
            data = None

        if 300 <= res.status_code < 400:
            return None, res, {
                "ok": False,
                "code": "HUB-501",
                "message": error_message("HUB-501"),
                "error": format_error("HUB-501"),
            }

        if res.status_code >= 400:
            mapped = map_http_error(
                res.status_code,
                data,
                headers=getattr(res, "headers", None),
                endpoint_path=path,
            )
            if token and not fresh_session and mapped.code == "AUTH-107":
                self._clear_owner_session(expected_token=token)
            return None, res, {
                "ok": False,
                "code": mapped.code,
                "message": redact_hub_urls(error_message(mapped.code, retry_after=mapped.retry_after)),
                "error": redact_hub_urls(str(mapped)),
                "retryAfter": mapped.retry_after,
            }

        if not isinstance(data, dict):
            return None, res, {
                "ok": False,
                "code": "HUB-501",
                "message": error_message("HUB-501"),
                "error": format_error("HUB-501"),
            }

        return data, res, None

    # -- H5 desktop account & computers -----------------------------------

    @staticmethod
    def _default_computer_name() -> str:
        import socket

        for candidate in (
            socket.gethostname() or "",
            os.environ.get("COMPUTERNAME", ""),
        ):
            clean = str(candidate).strip()
            if clean:
                return clean[:64]
        return "My computer"

    @staticmethod
    def _h5_err(
        code: str,
        *,
        retry_after: int | None = None,
        message: str | None = None,
    ) -> dict:
        resolved = code if code else "HUB-501"
        raw_msg = message if message is not None else error_message(resolved, retry_after=retry_after)
        return {
            "ok": False,
            "code": resolved,
            "message": redact_hub_urls(str(raw_msg)),
        }

    @classmethod
    def _h5_err_from_call(cls, call_err: dict) -> dict:
        code = str(call_err.get("code") or "HUB-501")
        retry_after = call_err.get("retryAfter")
        msg = call_err.get("message")
        return cls._h5_err(
            code,
            retry_after=retry_after if isinstance(retry_after, int) else None,
            message=str(msg) if msg else None,
        )

    def _get_machine_token(self) -> str | None:
        db_path = self._db_path()
        db_tok: str | None = None
        db_gen: int | None = None
        if db_path is not None and db_path.is_file():
            try:
                from spend_app.db import connect
                from spend_app.setup_wizard import read_setup_state

                with connect(db_path) as conn:
                    spoke = (read_setup_state(conn).get("spokeConfig") or {})
                    db_gen = int(spoke.get("credentialGeneration") or 0)
                    db_tok = str(spoke.get("token") or "").strip() or None
            except Exception:
                db_tok = None
                db_gen = None
        with self._owner_session_lock:
            if (
                db_gen is not None
                and self._machine_token_gen is not None
                and db_gen != self._machine_token_gen
            ):
                self._machine_token = None
                self._machine_token_gen = None
            if self._machine_token and (db_gen is None or self._machine_token_gen == db_gen):
                return self._machine_token
            vault = self._resolve_vault()
            if vault is not None:
                try:
                    token = vault.get(self.MACHINE_TOKEN_VAULT_REF)
                    if isinstance(token, str) and token.strip():
                        self._machine_token = token.strip()
                        self._machine_token_gen = db_gen
                        return self._machine_token
                except Exception:
                    pass
            if db_tok:
                self._machine_token = db_tok
                self._machine_token_gen = db_gen
                return db_tok
            self._machine_token_gen = db_gen
        return None

    def _local_machine_id(self) -> str:
        db_path = self._db_path()
        if db_path is not None and db_path.is_file():
            try:
                from spend_app.db import connect
                from spend_app.setup_wizard import read_setup_state

                with connect(db_path) as conn:
                    state = read_setup_state(conn)
                return str((state.get("account") or {}).get("machineId") or "").strip()
            except Exception:
                return ""
        return ""

    @staticmethod
    def _annotate_machines(
        machines: list[dict] | None, current_machine_id: str = ""
    ) -> list[dict]:
        rows: list[dict] = []
        for item in machines or []:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("id") or "").strip()
            if not mid:
                continue
            is_cur = bool(item.get("isCurrent") or (current_machine_id and mid == current_machine_id))
            rows.append(
                {
                    "id": mid,
                    "name": str(item.get("name") or mid),
                    "os": str(item.get("os") or ""),
                    "online": item.get("online", True),
                    "lastSeenAt": item.get("lastSeenAt"),
                    "registeredAt": item.get("registeredAt"),
                    "isCurrent": is_cur,
                }
            )
        rows.sort(key=lambda r: (0 if r["isCurrent"] else 1))
        return rows

    def _enrich_account_payload(
        self, payload: dict, *, fetch_remote_machines: bool = False
    ) -> dict:
        if not isinstance(payload, dict):
            return payload
        if self._demo:
            payload.setdefault("hasOwnerSession", False)
            payload.setdefault("accountEmail", "")
            payload.setdefault("computerName", "Sample Desktop")
            payload.setdefault("syncState", {"status": "idle", "code": None, "message": None})
            return payload

        current_mid = self._local_machine_id()
        has_session = bool(self._owner_session_status().get("hasOwnerSession"))

        if fetch_remote_machines and has_session:
            listed = self.list_computers()
            if listed.get("ok") and isinstance(listed.get("machines"), list):
                payload["machines"] = listed["machines"]
            else:
                has_session = bool(self._owner_session_status().get("hasOwnerSession"))

        setup = dict(payload.get("setup") or {}) if isinstance(payload.get("setup"), dict) else {}
        account = dict(setup.get("account") or {}) if isinstance(setup.get("account"), dict) else {}
        spoke = dict(setup.get("spokeConfig") or {}) if isinstance(setup.get("spokeConfig"), dict) else {}

        spoke["hasOwnerSession"] = has_session
        spoke["hasToken"] = bool(self._get_machine_token() or spoke.get("hasToken"))
        if self._owner_session_expires_at and not spoke.get("ownerSessionExpiresAt"):
            spoke["ownerSessionExpiresAt"] = self._owner_session_expires_at
        setup["spokeConfig"] = spoke
        setup["account"] = account

        comp_name = str(
            setup.get("computerName")
            or payload.get("computerName")
            or self._default_computer_name()
        ).strip()
        setup["computerName"] = comp_name

        acct_email = str(
            account.get("email")
            or account.get("username")
            or payload.get("accountEmail")
            or ""
        ).strip()

        with self._owner_session_lock:
            sync_state = {
                "status": self._sync_status,
                "code": self._sync_error_code,
                "message": self._sync_error_message,
            }

        payload["setup"] = setup
        payload["hasOwnerSession"] = has_session
        payload["accountEmail"] = acct_email
        payload["computerName"] = comp_name
        payload["syncState"] = sync_state
        from spend_app.config import cloud_hub_url, resolve_hub_url

        payload["cloudUrl"] = cloud_hub_url()
        try:
            configured_hub = resolve_hub_url()
        except ValueError:
            configured_hub = ""
        owner_tok_cur = self._get_owner_session_token() or ""
        stored_mode = str(spoke.get("hubMode") or "").strip().lower()
        if stored_mode in {"cloud", "self_hosted"}:
            payload["hubMode"] = stored_mode
        elif owner_tok_cur.startswith("br_cs_"):
            payload["hubMode"] = "cloud"
        elif configured_hub:
            payload["hubMode"] = "self_hosted"
        else:
            payload["hubMode"] = "cloud"
        payload["passwordAuthenticated"] = bool(spoke.get("passwordAuthenticated", True))
        hub, _error = self._resolve_hub_origin()
        if hub:
            from urllib.parse import urlsplit

            payload["hubHost"] = urlsplit(hub).netloc
        if "machines" in payload and isinstance(payload["machines"], list):
            payload["machines"] = self._annotate_machines(payload["machines"], current_mid)
        return payload

    def _reset_local_sync_backoff(self, db_path: Path | None) -> None:
        """Clear in-process and local-service spoke sync backoff after auth changes."""
        if db_path is not None:
            try:
                from spend_app.sync_backoff import reset_spoke_sync_backoff

                reset_spoke_sync_backoff(db_path)
            except Exception:
                LOGGER.debug("In-process sync backoff reset skipped", exc_info=True)
        if self._demo or self._client is None:
            return
        request_fn = getattr(self._client, "request", None)
        if not callable(request_fn):
            return
        allow_bearer_fn = getattr(self._client, "_allow_bearer_for_port", None)
        if callable(allow_bearer_fn):
            target_port = getattr(self._client, "port", None)
            if not self._service_ready and (
                not isinstance(target_port, int) or not allow_bearer_fn(target_port)
            ):
                return
        try:
            request_fn("/api/sync/backoff/reset", {})
        except Exception:
            LOGGER.debug("Local service sync backoff reset skipped", exc_info=True)

    def _run_background_first_sync(
        self,
        *,
        sync_gen: int,
        hub_url: str,
        machine_token: str,
        machine_name: str,
        db_path: Path | None,
    ) -> None:
        try:
            from spend_app.config import load_settings
            from spend_app.pricing import PricingEngine
            from spend_app.sync import _HUB_TEST_CLIENTS, clear_hub_proxy_cache, sync_once

            client_settings = getattr(self._client, "settings", None)
            if client_settings is None and db_path is not None:
                client_settings = load_settings(database_path=db_path)
            sync_succeeded = True
            sync_res = None
            sync_token = machine_token
            vault = None
            if client_settings is not None:
                pricing = getattr(self._client, "pricing", None)
                if pricing is None:
                    pricing_dir = getattr(client_settings, "pricing_path", None)
                    pricing = (
                        PricingEngine.load(pricing_dir)
                        if pricing_dir is not None and Path(pricing_dir).is_dir()
                        else PricingEngine([])
                    )
                sync_token = None
                vault = self._resolve_vault()
                if vault is not None:
                    try:
                        val = vault.get(self.MACHINE_TOKEN_VAULT_REF)
                        if isinstance(val, str) and val.strip():
                            sync_token = val.strip()
                    except Exception:
                        sync_token = None
                if not sync_token:
                    sync_token = machine_token
                test_client = _HUB_TEST_CLIENTS.get(hub_url)
                sync_res = sync_once(
                    client_settings,
                    pricing,
                    hub_url=hub_url,
                    token=sync_token,
                    machine_name=machine_name,
                    collect_local=False,
                    client=test_client,
                )
                clear_hub_proxy_cache()
                sync_succeeded = not (
                    isinstance(sync_res, dict) and sync_res.get("ok") is False
                )
            with self._owner_session_lock:
                if self._sync_gen == sync_gen:
                    if sync_succeeded and client_settings is not None:
                        target_db = db_path or getattr(client_settings, "database_path", None)
                        if target_db is not None and Path(target_db).is_file():
                            try:
                                from spend_app.db import connect, utc_now
                                from spend_app.setup_wizard import (
                                    read_setup_state,
                                    write_setup_state,
                                )
                                from spend_app.sync_backoff import (
                                    record_spoke_sync_success,
                                    token_fingerprint,
                                )

                                with connect(target_db) as conn:
                                    conn.execute("BEGIN IMMEDIATE")
                                    latest = read_setup_state(conn)
                                    latest_spoke = dict(latest.get("spokeConfig") or {})
                                    latest_tok = str(latest_spoke.get("token") or "").strip()
                                    if not latest_tok and vault is not None:
                                        try:
                                            vtok = vault.get(self.MACHINE_TOKEN_VAULT_REF)
                                            if isinstance(vtok, str) and vtok.strip():
                                                latest_tok = vtok.strip()
                                        except Exception:
                                            latest_tok = ""
                                    if (
                                        latest.get("role") == "spoke"
                                        and bool(latest_spoke.get("enabled"))
                                        and (not latest_tok or latest_tok == sync_token)
                                    ):
                                        latest_spoke["lastSyncError"] = None
                                        latest_spoke["lastSyncAt"] = utc_now()
                                        latest["spokeConfig"] = latest_spoke
                                        write_setup_state(conn, latest)
                                        if sync_token:
                                            record_spoke_sync_success(
                                                target_db,
                                                hub_url,
                                                token_fingerprint(sync_token),
                                            )
                            except Exception:
                                LOGGER.debug(
                                    "Could not clear lastSyncError after first sync",
                                    exc_info=True,
                                )
                    if sync_succeeded:
                        self._sync_status = "ok"
                        self._sync_error_code = None
                        self._sync_error_message = None
                    else:
                        from spend_app.error_codes import ERROR_CATALOG

                        raw_code = (
                            str(sync_res.get("code") or "").strip()
                            if isinstance(sync_res, dict)
                            else ""
                        )
                        err_code = raw_code if raw_code in ERROR_CATALOG else "SYNC-201"
                        self._sync_status = "error"
                        self._sync_error_code = err_code
                        self._sync_error_message = redact_hub_urls(
                            error_message(err_code)
                        )
        except Exception:
            LOGGER.debug("Background first sync failed (SYNC-201)", exc_info=True)
            with self._owner_session_lock:
                if self._sync_gen == sync_gen:
                    self._sync_status = "error"
                    self._sync_error_code = "SYNC-201"
                    self._sync_error_message = redact_hub_urls(error_message("SYNC-201"))

    def _authenticate_and_register(
        self,
        *,
        endpoint: str,
        email: str,
        password: str,
        computer_name: str = "",
        setup_token: str = "",
        hub_url_override: str = "",
    ) -> dict:
        if self._demo:
            return self._h5_err("HUB-501", message="Account actions are disabled in demo mode.")

        from spend_app.plan_service import PlanError
        from spend_app.setup_wizard import (
            MIN_PASSWORD_LENGTH,
            PLAN_HISTORY_PENDING,
            complete_deferred_history,
            normalize_email,
            receive_sign_in_history,
        )
        from spend_app.subscription_transfer import attach_sign_in_history, export_history

        raw_email = (email or "").strip()
        if endpoint == "/api/account/register":
            normalized = normalize_email(raw_email)
            if normalized is None:
                return self._h5_err("AUTH-106")
            clean_user = normalized
            if len(str(password or "")) < MIN_PASSWORD_LENGTH:
                return self._h5_err("AUTH-105")
        else:
            if not raw_email:
                return self._h5_err("AUTH-106")
            if "@" in raw_email:
                normalized = normalize_email(raw_email)
                if normalized is None:
                    return self._h5_err("AUTH-106")
                clean_user = normalized
            else:
                clean_user = raw_email
            if not password:
                return self._h5_err("AUTH-101")

        if str(hub_url_override or "").strip():
            from spend_app.hub_origin import hub_origin

            try:
                hub_url, err = hub_origin(str(hub_url_override).strip()), None
            except ValueError as exc:
                code = "NET-003" if "HTTPS" in str(exc) else "NET-001"
                return self._h5_err(code)
        else:
            hub_url, err = self._resolve_hub_origin()
        if err is not None:
            return self._h5_err(str(err.get("code") or "NET-001"))

        db_path = self._db_path()
        initial_gen: int | None = None
        initial_signed_out = False
        mem_initial_gen = self._owner_session_gen
        local_history = None
        settings = getattr(self._client, "settings", None)
        if db_path is not None:
            try:
                from zoneinfo import ZoneInfo

                from spend_app.db import connect, initialize
                from spend_app.setup_wizard import read_setup_state

                initialize(db_path)
                with connect(db_path) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    sp_init = read_setup_state(conn)["spokeConfig"]
                    today = datetime.now(UTC).astimezone(ZoneInfo(settings.timezone)).date()
                    local_history = export_history(conn, today, native_only=True)
                initial_gen = int(sp_init.get("credentialGeneration") or 0)
                initial_signed_out = bool(sp_init.get("signedOut"))
            except Exception:
                LOGGER.debug("Could not read setup state snapshot before sign-in", exc_info=True)
                return self._h5_err("APP-903")

        clean_comp = (computer_name or "").strip() or self._default_computer_name()
        auth_body = {
            "username": clean_user,
            "password": password,
            "computerName": clean_comp,
            "deviceLabel": clean_comp,
        }
        if endpoint == "/api/account/register" and setup_token:
            auth_body["setupToken"] = setup_token
        deferred_history = attach_sign_in_history(auth_body, local_history) if local_history is not None else False
        auth_data, auth_res, call_err = self._call_hub(
            hub_url,
            "POST",
            endpoint,
            json_body=auth_body,
            handshake=True,
        )
        if call_err is not None:
            return self._h5_err_from_call(call_err)
        remote_history = auth_data.get("subscriptionHistory")

        from spend_app.auth_model import extract_cookie
        from spend_app.connection_secrets import (
            revoke_or_queue_machine_token,
            revoke_or_queue_owner_session,
        )
        from spend_app.sync import _HUB_TEST_CLIENTS, HubMutationError

        session_token = extract_cookie(auth_res)
        if not session_token:
            return self._h5_err("HUB-501")

        hub_client = _HUB_TEST_CLIENTS.get(hub_url)
        vault_for_cleanup = self._resolve_vault()

        device_id: str | None = None
        if db_path is not None:
            try:
                from spend_app.sync import get_or_create_device_id

                device_id = get_or_create_device_id(db_path)
            except Exception:
                device_id = None

        reg_body: dict[str, object] = {
            "action": "register",
            "name": clean_comp,
            "os": sys.platform,
        }
        if device_id:
            reg_body["deviceId"] = device_id

        reg_data, _, reg_err = self._call_hub(
            hub_url,
            "POST",
            "/api/machines",
            json_body=reg_body,
            token=session_token,
            fresh_session=True,
        )
        if reg_err is not None:
            try:
                revoke_or_queue_owner_session(
                    db_path,
                    hub_url,
                    session_token,
                    vault=vault_for_cleanup,
                    client=hub_client,
                )
            except CodedError as q_exc:
                return self._h5_err(q_exc.code)
            return self._h5_err_from_call(reg_err)

        machine = reg_data.get("machine") if isinstance(reg_data.get("machine"), dict) else {}
        machine_id = str(machine.get("id") or "").strip()
        machine_token = str(reg_data.get("token") or "").strip()
        if not machine_token:
            try:
                revoke_or_queue_owner_session(
                    db_path,
                    hub_url,
                    session_token,
                    vault=vault_for_cleanup,
                    client=hub_client,
                )
            except CodedError as q_exc:
                return self._h5_err(q_exc.code)
            return self._h5_err("HUB-501")

        expires_at = auth_data.get("expiresAt")
        acct_raw = dict(auth_data.get("account") or {}) if isinstance(auth_data.get("account"), dict) else {}
        acct_email = str(acct_raw.get("email") or acct_raw.get("username") or clean_user).strip()
        account_meta = {
            "username": str(acct_raw.get("username") or acct_email),
            "email": acct_email,
            "needsEmail": bool(acct_raw.get("needsEmail", False)),
            "machineId": machine_id,
        }

        def _cleanup_issued_pair() -> str | None:
            q_code: str | None = None
            try:
                revoke_or_queue_machine_token(
                    db_path,
                    hub_url,
                    machine_token,
                    machine_id=machine_id or None,
                    vault=vault_for_cleanup,
                    client=hub_client,
                )
            except CodedError as qe:
                q_code = qe.code
            try:
                revoke_or_queue_owner_session(
                    db_path,
                    hub_url,
                    session_token,
                    vault=vault_for_cleanup,
                    client=hub_client,
                )
            except CodedError as qe:
                q_code = q_code or qe.code
            return q_code

        with self._owner_session_lock:
            vault = vault_for_cleanup
            try:
                if db_path is not None:
                    from spend_app.connection_secrets import publish_spoke_credentials
                    from spend_app.sync import clear_hub_proxy_cache, prepare_spoke_sync_tx

                    def _prepare_auth_state(_conn, state):
                        sp = state.get("spokeConfig") or {}
                        cur_gen = int(sp.get("credentialGeneration") or 0)
                        if initial_gen is None or cur_gen != initial_gen or (
                            not initial_signed_out and sp.get("signedOut")
                        ):
                            raise _StaleOwnerLifecycle()

                    def _apply_auth_state(conn, state):
                        receive_sign_in_history(
                            conn, settings.timezone, hub_url, remote_history, auth_data.get("subscriptions")
                        )
                        state["role"] = "spoke"
                        state["computerName"] = clean_comp
                        state["account"] = account_meta
                        spoke = dict(state.get("spokeConfig") or {})
                        spoke.pop("token", None)
                        spoke.pop("ownerSession", None)
                        spoke.pop("lastSyncError", None)
                        if str(hub_url_override or "").strip():
                            spoke["hubUrl"] = hub_url
                            spoke["hubMode"] = "self_hosted"
                        else:
                            spoke.pop("hubUrl", None)
                        spoke["enabled"] = True
                        spoke["hubConfigured"] = True
                        spoke["ownerSessionExpiresAt"] = expires_at
                        spoke["ownerSessionRotationRequired"] = False
                        spoke["rotationRequired"] = False
                        state["spokeConfig"] = spoke
                        prepare_spoke_sync_tx(conn, hub_url, machine_token)

                    saved_auth = publish_spoke_credentials(
                        db_path,
                        owner_session=session_token,
                        machine_token=machine_token,
                        authenticated_origin=hub_url,
                        vault=vault,
                        prepare_state=_prepare_auth_state,
                        apply_state=_apply_auth_state,
                    )
                    clear_hub_proxy_cache()
                    saved_gen = int(
                        ((saved_auth.get("spokeConfig") or {}).get("credentialGeneration")) or 0
                    )
                else:
                    from spend_app.connection_secrets import _restore_vault_secret, verified_vault_put

                    if self._owner_session_gen != mem_initial_gen:
                        raise _StaleOwnerLifecycle()
                    prev_owner = None
                    if vault is not None:
                        try:
                            raw_prev = vault.get(self.OWNER_SESSION_VAULT_REF)
                            if isinstance(raw_prev, str) and raw_prev.strip():
                                prev_owner = raw_prev.strip()
                        except Exception:
                            prev_owner = None
                    verified_vault_put(vault, session_token, self.OWNER_SESSION_VAULT_REF)
                    try:
                        verified_vault_put(vault, machine_token, self.MACHINE_TOKEN_VAULT_REF)
                    except Exception:
                        _restore_vault_secret(vault, self.OWNER_SESSION_VAULT_REF, prev_owner)
                        raise
                    saved_gen = (self._owner_session_gen or 0) + 1
            except _StaleOwnerLifecycle:
                q_code = _cleanup_issued_pair()
                return self._h5_err(q_code or "AUTH-107")
            except CodedError as exc:
                LOGGER.debug("Credential vault publication failed (%s)", exc.code, exc_info=True)
                q_code = _cleanup_issued_pair()
                return self._h5_err(q_code or exc.code)
            except Exception:
                LOGGER.debug("Credential vault publication failed (APP-903)", exc_info=True)
                q_code = _cleanup_issued_pair()
                return self._h5_err(q_code or "APP-903")

            self._owner_session = session_token
            self._owner_session_expires_at = expires_at
            self._owner_session_gen = saved_gen
            self._machine_token = machine_token
            self._machine_token_gen = saved_gen

        self._reset_local_sync_backoff(db_path)
        self._clear_quota_cache()
        pending_history = bool(local_history and local_history["plans"]) and (remote_history is None or deferred_history)
        if deferred_history and remote_history is not None:
            try:
                complete_deferred_history(settings, saved_auth, hub_url, local_history, remote_history["store"])
                pending_history = False
            except (PlanError, HubMutationError, KeyError, OSError):
                pass

        with self._owner_session_lock:
            self._sync_gen += 1
            sync_gen = self._sync_gen
            self._sync_status = "syncing"
            self._sync_error_code = None
            self._sync_error_message = None

        _wf_attr("threading", threading).Thread(
            target=self._run_background_first_sync,
            kwargs={
                "sync_gen": sync_gen,
                "hub_url": hub_url,
                "machine_token": machine_token,
                "machine_name": clean_comp,
                "db_path": db_path,
            },
            name="burnrate-first-sync",
            daemon=True,
        ).start()

        safe_machines = self._annotate_machines(reg_data.get("machines") or [], machine_id)
        result = {
            "ok": True,
            "account": account_meta,
            "computerName": clean_comp,
            "machines": safe_machines,
            "syncStarted": True,
            "syncState": {
                "status": "syncing",
                "code": None,
                "message": None,
            },
        }
        if pending_history:
            result["warning"] = PLAN_HISTORY_PENDING
        return result

    def sign_in(
        self,
        email: str,
        password: str,
        computer_name: str = "",
        hub_url: str = "",
    ) -> dict:
        return self._authenticate_and_register(
            endpoint="/api/account/login",
            email=email,
            password=password,
            computer_name=computer_name,
            hub_url_override=hub_url,
        )

    def create_account(
        self,
        email: str,
        password: str,
        computer_name: str = "",
        setup_token: str = "",
        hub_url: str = "",
    ) -> dict:
        return self._authenticate_and_register(
            endpoint="/api/account/register",
            email=email,
            password=password,
            computer_name=computer_name,
            setup_token=setup_token,
            hub_url_override=hub_url,
        )

    def sign_out(self) -> dict:
        if self._demo:
            return self._h5_err("HUB-501", message="Account actions are disabled in demo mode.")

        from spend_app.connection_secrets import (
            ack_pending_revokes,
            clear_spoke_credentials,
            flush_pending_revokes,
            read_pending_revokes,
            response_is_terminal_revoke,
        )
        from spend_app.sync import _HUB_TEST_CLIENTS, clear_hub_proxy_cache

        db_path = self._db_path()
        vault = self._resolve_vault()

        def _apply_signout(_conn, state):
            if state.get("role") == "spoke":
                state["role"] = "local"
            state["account"] = {}
            spoke = dict(state.get("spokeConfig") or {})
            spoke.pop("lastSyncError", None)
            spoke.pop("hubUrl", None)
            spoke.pop("hubMode", None)
            spoke.pop("passwordAuthenticated", None)
            spoke["enabled"] = False
            state["spokeConfig"] = spoke

        with self._owner_session_lock:
            mem_owner = self._owner_session
            mem_machine = self._machine_token
            pre_hub, pre_err = self._resolve_hub_origin()
            pre_hub_url = pre_hub if pre_err is None else None
            pre_client = _HUB_TEST_CLIENTS.get(pre_hub_url) if pre_hub_url else None
            try:
                cleared = clear_spoke_credentials(
                    db_path,
                    clear_owner_session=True,
                    clear_machine_token=True,
                    mark_signed_out=True,
                    vault=vault,
                    apply_state=_apply_signout,
                    queue_revokes_mode="full_sign_out",
                    hub_url=pre_hub_url,
                    extra_owner_tokens=[mem_owner] if mem_owner else None,
                    extra_machine_tokens=[mem_machine] if mem_machine else None,
                    client=pre_client,
                    allow_flush_on_overflow=True,
                )
            except CodedError as exc:
                return self._h5_err(exc.code)
            except Exception:
                LOGGER.debug("Could not clear local spoke state", exc_info=True)
                return self._h5_err("APP-903")

            if db_path is not None and db_path.is_file():
                clear_hub_proxy_cache()

            self._owner_session = None
            self._owner_session_expires_at = None
            self._owner_session_gen = None
            self._machine_token = None
            self._machine_token_gen = None
            self._sync_gen += 1
            self._sync_status = "idle"
            self._sync_error_code = None
            self._sync_error_message = None

        self._reset_local_sync_backoff(db_path)
        self._clear_quota_cache()
        owner_tokens = list(cleared.get("ownerTokens") or [])
        local_mid = str(cleared.get("machineId") or "").strip()
        queued_tasks = list(cleared.get("queuedTasks") or [])
        existing_pending = read_pending_revokes(db_path, vault=vault)
        if not queued_tasks and not existing_pending:
            return {"ok": True}

        hub_url, err = self._resolve_hub_origin()
        if err is not None:
            return self._h5_err(str(err.get("code") or "NET-001"))

        test_client = _HUB_TEST_CLIENTS.get(hub_url)
        acked_ids: list[str] = []
        first_err: dict | None = None

        machine_tasks = [
            t for t in queued_tasks if t.get("kind") in {"machine_self_revoke", "machine_revoke_owner"}
        ]
        owner_tasks = [t for t in queued_tasks if t.get("kind") == "owner_logout"]

        machine_revoked = False
        machine_err: dict | None = None
        if local_mid and owner_tokens:
            for tok in owner_tokens:
                _, rev_res, rev_err = self._call_hub(
                    hub_url,
                    "POST",
                    "/api/machines",
                    json_body={"action": "revoke", "id": local_mid},
                    token=tok,
                    fresh_session=True,
                    flush_pending=False,
                )
                if response_is_terminal_revoke("machine_revoke_owner", rev_res, rev_err):
                    machine_revoked = True
                    break
                machine_err = rev_err or self._h5_err("HUB-501")

        if machine_revoked:
            acked_ids.extend(str(t["id"]) for t in machine_tasks if t.get("id"))
        else:
            self_tasks = [t for t in machine_tasks if t.get("kind") == "machine_self_revoke"]
            if self_tasks:
                for task in self_tasks:
                    _, self_res, self_err = self._call_hub(
                        hub_url,
                        "POST",
                        "/api/machines/self/revoke",
                        json_body={},
                        token=str(task.get("token") or ""),
                        fresh_session=True,
                        flush_pending=False,
                    )
                    if response_is_terminal_revoke("machine_self_revoke", self_res, self_err):
                        if task.get("id"):
                            acked_ids.append(str(task["id"]))
                    elif first_err is None:
                        first_err = self_err or self._h5_err("HUB-501")
            elif any(t.get("kind") == "machine_revoke_owner" for t in machine_tasks):
                if first_err is None:
                    first_err = machine_err or self._h5_err("HUB-501")

        for task in owner_tasks:
            _, res, call_err = self._call_hub(
                hub_url,
                "POST",
                "/api/auth/logout",
                json_body={},
                token=str(task.get("token") or ""),
                fresh_session=True,
                flush_pending=False,
            )
            if response_is_terminal_revoke("owner_logout", res, call_err):
                if task.get("id"):
                    acked_ids.append(str(task["id"]))
            elif first_err is None:
                first_err = call_err or self._h5_err("HUB-501")

        if acked_ids:
            try:
                ack_pending_revokes(db_path, acked_ids, vault=vault)
            except CodedError as exc:
                return self._h5_err(exc.code)

        if first_err is not None:
            return self._h5_err_from_call(first_err)

        if read_pending_revokes(db_path, vault=vault):
            try:
                flushed = flush_pending_revokes(
                    db_path,
                    hub_url,
                    vault=vault,
                    client=test_client,
                    ignore_backoff=True,
                )
            except CodedError as exc:
                return self._h5_err(exc.code)
            if not flushed:
                return self._h5_err("NET-001")

        return {"ok": True}

    def change_password(self, current_password: str, new_password: str) -> dict:
        if self._demo:
            return self._h5_err("HUB-501", message="Account actions are disabled in demo mode.")
        if not current_password:
            return self._h5_err("AUTH-101")
        from spend_app.setup_wizard import MIN_PASSWORD_LENGTH

        if len(str(new_password or "")) < MIN_PASSWORD_LENGTH:
            return self._h5_err("AUTH-105")
        hub_url, err = self._resolve_hub_origin()
        if err is not None:
            return self._h5_err(str(err.get("code") or "NET-001"))
        token = self._get_owner_session_token()
        if not token:
            return self._h5_err("AUTH-107")
        endpoint = "/api/cloud/password/change" if token.startswith("br_cs_") else "/api/account/password"
        _, _, call_err = self._call_hub(
            hub_url,
            "POST",
            endpoint,
            json_body={
                "currentPassword": current_password,
                "newPassword": str(new_password),
            },
            token=token,
        )
        if call_err is not None:
            return self._h5_err_from_call(call_err)
        return {"ok": True}

    # -- Hosted myBurnRate Cloud bridge methods -------------------------------

    def _resolve_cloud_origin(self, override_url: str = "") -> tuple[str | None, dict | None]:
        from spend_app.config import cloud_hub_url
        from spend_app.hub_origin import hub_origin

        raw = str(override_url or "").strip()
        if raw:
            try:
                return hub_origin(raw), None
            except ValueError as exc:
                code = "NET-003" if "HTTPS" in str(exc) else "NET-001"
                return None, self._h5_err(code)
        hub, err = self._resolve_hub_origin()
        if hub and err is None:
            return hub, None
        try:
            return hub_origin(cloud_hub_url()), None
        except ValueError as exc:
            code = "NET-003" if "HTTPS" in str(exc) else "NET-001"
            return None, self._h5_err(code)

    def _snapshot_pre_auth_state(self) -> tuple[int | None, bool, int | None, dict | None, dict | None]:
        from zoneinfo import ZoneInfo

        from spend_app.db import connect, initialize
        from spend_app.setup_wizard import read_setup_state
        from spend_app.subscription_transfer import export_history

        db_path = self._db_path()
        mem_initial_gen = self._owner_session_gen
        if db_path is None:
            return None, False, mem_initial_gen, None, None
        settings = getattr(self._client, "settings", None)
        tz = getattr(settings, "timezone", "UTC") if settings is not None else "UTC"
        try:
            initialize(db_path)
            with connect(db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                sp_init = read_setup_state(conn)["spokeConfig"]
                today = datetime.now(UTC).astimezone(ZoneInfo(tz)).date()
                local_history = export_history(conn, today, native_only=True)
            return (
                int(sp_init.get("credentialGeneration") or 0),
                bool(sp_init.get("signedOut")),
                mem_initial_gen,
                local_history,
                None,
            )
        except Exception:
            LOGGER.debug("Could not read setup state snapshot before cloud auth", exc_info=True)
            return None, False, mem_initial_gen, None, self._h5_err("APP-903")

    def _commit_cloud_credentials(
        self,
        hub_url: str,
        auth_data: dict,
        *,
        clean_comp: str,
        initial_gen: int | None,
        initial_signed_out: bool,
        mem_initial_gen: int | None,
        local_history: dict | None,
        deferred_history: bool,
    ) -> dict:
        from spend_app.connection_secrets import (
            publish_spoke_credentials,
            revoke_or_queue_machine_token,
            revoke_or_queue_owner_session,
        )
        from spend_app.plan_service import PlanError
        from spend_app.setup_wizard import PLAN_HISTORY_PENDING, complete_deferred_history, receive_sign_in_history
        from spend_app.sync import _HUB_TEST_CLIENTS, HubMutationError, clear_hub_proxy_cache, prepare_spoke_sync_tx

        session_token = str(auth_data.get("sessionToken") or "").strip()
        machine_token = str(auth_data.get("machineToken") or "").strip()
        machine = auth_data.get("machine") if isinstance(auth_data.get("machine"), dict) else {}
        machine_id = str(machine.get("id") or "").strip()
        user_obj = auth_data.get("user") if isinstance(auth_data.get("user"), dict) else {}
        acct_email = str(user_obj.get("email") or "").strip()
        expires_at = auth_data.get("sessionExpiresAt")
        remote_history = auth_data.get("subscriptionHistory")
        password_authenticated = not bool(auth_data.get("paired"))

        if not session_token or not machine_token or not machine_id:
            return self._h5_err("HUB-501")

        db_path = self._db_path()
        settings = getattr(self._client, "settings", None)
        tz = getattr(settings, "timezone", "UTC") if settings is not None else "UTC"
        vault = self._resolve_vault()
        hub_client = _HUB_TEST_CLIENTS.get(hub_url)
        account_meta = {
            "username": acct_email,
            "email": acct_email,
            "needsEmail": False,
            "machineId": machine_id,
        }

        def _cleanup_issued() -> str | None:
            q_code: str | None = None
            try:
                revoke_or_queue_machine_token(
                    db_path, hub_url, machine_token, machine_id=machine_id, vault=vault, client=hub_client
                )
            except CodedError as qe:
                q_code = qe.code
            try:
                revoke_or_queue_owner_session(
                    db_path, hub_url, session_token, vault=vault, client=hub_client
                )
            except CodedError as qe:
                q_code = q_code or qe.code
            return q_code

        with self._owner_session_lock:
            try:
                if db_path is not None:
                    def _prepare_state(_conn, state):
                        sp = state.get("spokeConfig") or {}
                        cur_gen = int(sp.get("credentialGeneration") or 0)
                        if initial_gen is None or cur_gen != initial_gen or (
                            not initial_signed_out and sp.get("signedOut")
                        ):
                            raise _StaleOwnerLifecycle()

                    def _apply_state(conn, state):
                        receive_sign_in_history(conn, tz, hub_url, remote_history, None)
                        state["role"] = "spoke"
                        state["computerName"] = clean_comp
                        state["account"] = account_meta
                        spoke = dict(state.get("spokeConfig") or {})
                        spoke.pop("token", None)
                        spoke.pop("ownerSession", None)
                        spoke.pop("lastSyncError", None)
                        spoke["hubUrl"] = hub_url
                        spoke["hubMode"] = "cloud"
                        spoke["passwordAuthenticated"] = password_authenticated
                        spoke["enabled"] = True
                        spoke["hubConfigured"] = True
                        spoke["ownerSessionExpiresAt"] = expires_at
                        spoke["ownerSessionRotationRequired"] = False
                        spoke["rotationRequired"] = False
                        state["spokeConfig"] = spoke
                        prepare_spoke_sync_tx(conn, hub_url, machine_token)

                    saved_auth = publish_spoke_credentials(
                        db_path,
                        owner_session=session_token,
                        machine_token=machine_token,
                        authenticated_origin=hub_url,
                        vault=vault,
                        prepare_state=_prepare_state,
                        apply_state=_apply_state,
                    )
                    clear_hub_proxy_cache()
                    saved_gen = int(((saved_auth.get("spokeConfig") or {}).get("credentialGeneration")) or 0)
                else:
                    from spend_app.connection_secrets import _restore_vault_secret, verified_vault_put

                    if self._owner_session_gen != mem_initial_gen:
                        raise _StaleOwnerLifecycle()
                    prev_owner = None
                    if vault is not None:
                        try:
                            raw_prev = vault.get(self.OWNER_SESSION_VAULT_REF)
                            if isinstance(raw_prev, str) and raw_prev.strip():
                                prev_owner = raw_prev.strip()
                        except Exception:
                            prev_owner = None
                    verified_vault_put(vault, session_token, self.OWNER_SESSION_VAULT_REF)
                    try:
                        verified_vault_put(vault, machine_token, self.MACHINE_TOKEN_VAULT_REF)
                    except Exception:
                        _restore_vault_secret(vault, self.OWNER_SESSION_VAULT_REF, prev_owner)
                        raise
                    saved_auth = {}
                    saved_gen = (self._owner_session_gen or 0) + 1
            except _StaleOwnerLifecycle:
                q_code = _cleanup_issued()
                return self._h5_err(q_code or "AUTH-107")
            except CodedError as exc:
                q_code = _cleanup_issued()
                return self._h5_err(q_code or exc.code)
            except Exception:
                q_code = _cleanup_issued()
                return self._h5_err(q_code or "APP-903")

            self._owner_session = session_token
            self._owner_session_expires_at = expires_at
            self._owner_session_gen = saved_gen
            self._machine_token = machine_token
            self._machine_token_gen = saved_gen

        self._reset_local_sync_backoff(db_path)
        self._clear_quota_cache()
        pending_history = bool(local_history and local_history["plans"]) and (
            remote_history is None or deferred_history
        )
        if deferred_history and remote_history is not None and settings is not None:
            try:
                complete_deferred_history(settings, saved_auth, hub_url, local_history, remote_history["store"])
                pending_history = False
            except (PlanError, HubMutationError, KeyError, OSError):
                pass

        with self._owner_session_lock:
            self._sync_gen += 1
            sync_gen = self._sync_gen
            self._sync_status = "syncing"
            self._sync_error_code = None
            self._sync_error_message = None

        _wf_attr("threading", threading).Thread(
            target=self._run_background_first_sync,
            kwargs={
                "sync_gen": sync_gen,
                "hub_url": hub_url,
                "machine_token": machine_token,
                "machine_name": clean_comp,
                "db_path": db_path,
            },
            name="burnrate-cloud-first-sync",
            daemon=True,
        ).start()

        listed = self.list_computers()
        safe_machines = listed.get("machines") if listed.get("ok") else self._annotate_machines([machine], machine_id)
        result = {
            "ok": True,
            "mode": "cloud",
            "paired": not password_authenticated,
            "passwordAuthenticated": password_authenticated,
            "account": account_meta,
            "computerName": clean_comp,
            "machines": safe_machines,
            "syncStarted": True,
            "syncState": {"status": "syncing", "code": None, "message": None},
        }
        if pending_history:
            result["warning"] = PLAN_HISTORY_PENDING
        return result

    def cloud_register_start(self, email: str, password: str, hub_url: str = "") -> dict:
        if self._demo:
            return self._h5_err("HUB-501", message="Account actions are disabled in demo mode.")
        from spend_app.setup_wizard import MIN_PASSWORD_LENGTH, normalize_email

        clean_email = normalize_email(str(email or "").strip())
        if clean_email is None:
            return self._h5_err("AUTH-106")
        if len(str(password or "")) < MIN_PASSWORD_LENGTH:
            return self._h5_err("AUTH-105")
        origin, err = self._resolve_cloud_origin(hub_url)
        if err is not None or origin is None:
            return err or self._h5_err("NET-001")
        data, _, call_err = self._call_hub(
            origin,
            "POST",
            "/api/cloud/register",
            json_body={"email": clean_email, "password": str(password)},
            handshake=True,
        )
        if call_err is not None:
            return self._h5_err_from_call(call_err)
        return {
            "ok": True,
            "verificationRequired": True,
            "email": clean_email,
            "message": str((data or {}).get("message") or "Check your email for a 6-digit verification code."),
        }

    def cloud_register_verify(
        self,
        email: str,
        code: str,
        computer_name: str = "",
        hub_url: str = "",
    ) -> dict:
        if self._demo:
            return self._h5_err("HUB-501", message="Account actions are disabled in demo mode.")
        from spend_app.setup_wizard import normalize_email
        from spend_app.subscription_transfer import attach_sign_in_history
        from spend_app.sync import get_or_create_device_id

        clean_email = normalize_email(str(email or "").strip())
        clean_code = str(code or "").strip()
        if clean_email is None:
            return self._h5_err("AUTH-106")
        if not re.fullmatch(r"\d{6}", clean_code):
            return self._h5_err("AUTH-108")
        origin, err = self._resolve_cloud_origin(hub_url)
        if err is not None or origin is None:
            return err or self._h5_err("NET-001")

        initial_gen, initial_signed_out, mem_gen, local_history, snap_err = self._snapshot_pre_auth_state()
        if snap_err is not None:
            return snap_err
        clean_comp = (computer_name or "").strip() or self._default_computer_name()
        db_path = self._db_path()
        device_id = get_or_create_device_id(db_path) if db_path is not None else None
        body: dict[str, object] = {
            "email": clean_email,
            "code": clean_code,
            "computerName": clean_comp,
            "os": sys.platform,
        }
        if device_id:
            body["deviceId"] = device_id
        deferred = attach_sign_in_history(body, local_history) if local_history is not None else False
        data, _, call_err = self._call_hub(origin, "POST", "/api/cloud/register/verify", json_body=body, handshake=True)
        if call_err is not None or not isinstance(data, dict):
            return self._h5_err_from_call(call_err or {"code": "HUB-501"})
        return self._commit_cloud_credentials(
            origin,
            data,
            clean_comp=clean_comp,
            initial_gen=initial_gen,
            initial_signed_out=initial_signed_out,
            mem_initial_gen=mem_gen,
            local_history=local_history,
            deferred_history=deferred,
        )

    def cloud_login(
        self,
        email: str,
        password: str,
        computer_name: str = "",
        hub_url: str = "",
    ) -> dict:
        if self._demo:
            return self._h5_err("HUB-501", message="Account actions are disabled in demo mode.")
        from spend_app.setup_wizard import normalize_email
        from spend_app.subscription_transfer import attach_sign_in_history
        from spend_app.sync import get_or_create_device_id

        clean_email = normalize_email(str(email or "").strip())
        if clean_email is None:
            return self._h5_err("AUTH-106")
        if not password:
            return self._h5_err("AUTH-101")
        origin, err = self._resolve_cloud_origin(hub_url)
        if err is not None or origin is None:
            return err or self._h5_err("NET-001")

        initial_gen, initial_signed_out, mem_gen, local_history, snap_err = self._snapshot_pre_auth_state()
        if snap_err is not None:
            return snap_err
        clean_comp = (computer_name or "").strip() or self._default_computer_name()
        db_path = self._db_path()
        device_id = get_or_create_device_id(db_path) if db_path is not None else None
        body: dict[str, object] = {
            "email": clean_email,
            "password": str(password),
            "computerName": clean_comp,
            "os": sys.platform,
        }
        if device_id:
            body["deviceId"] = device_id
        deferred = attach_sign_in_history(body, local_history) if local_history is not None else False
        data, _, call_err = self._call_hub(origin, "POST", "/api/cloud/login", json_body=body, handshake=True)
        if call_err is not None or not isinstance(data, dict):
            return self._h5_err_from_call(call_err or {"code": "HUB-501"})
        return self._commit_cloud_credentials(
            origin,
            data,
            clean_comp=clean_comp,
            initial_gen=initial_gen,
            initial_signed_out=initial_signed_out,
            mem_initial_gen=mem_gen,
            local_history=local_history,
            deferred_history=deferred,
        )

    def cloud_create_pairing_code(self) -> dict:
        if self._demo:
            return self._h5_err("HUB-501", message="Account actions are disabled in demo mode.")
        hub_url, err = self._resolve_hub_origin()
        if err is not None or hub_url is None:
            return self._h5_err(str((err or {}).get("code") or "NET-001"))
        token = self._get_owner_session_token()
        if not token:
            return self._h5_err("AUTH-107")
        data, _, call_err = self._call_hub(hub_url, "POST", "/api/cloud/pairing-code", json_body={}, token=token)
        if call_err is not None or not isinstance(data, dict):
            return self._h5_err_from_call(call_err or {"code": "HUB-501"})
        return {
            "ok": True,
            "code": str(data.get("code") or ""),
            "expiresAt": data.get("expiresAt"),
            "expiresInSeconds": int(data.get("expiresInSeconds") or 300),
        }

    def cloud_redeem_pairing_code(
        self,
        code: str,
        computer_name: str = "",
        hub_url: str = "",
    ) -> dict:
        if self._demo:
            return self._h5_err("HUB-501", message="Account actions are disabled in demo mode.")
        from spend_app.subscription_transfer import attach_sign_in_history
        from spend_app.sync import get_or_create_device_id

        clean_code = str(code or "").strip()
        if len(re.sub(r"[^A-Za-z0-9]", "", clean_code)) != 8:
            return self._h5_err("AUTH-108")
        origin, err = self._resolve_cloud_origin(hub_url)
        if err is not None or origin is None:
            return err or self._h5_err("NET-001")

        initial_gen, initial_signed_out, mem_gen, local_history, snap_err = self._snapshot_pre_auth_state()
        if snap_err is not None:
            return snap_err
        clean_comp = (computer_name or "").strip() or self._default_computer_name()
        db_path = self._db_path()
        device_id = get_or_create_device_id(db_path) if db_path is not None else None
        body: dict[str, object] = {
            "code": clean_code,
            "computerName": clean_comp,
            "os": sys.platform,
        }
        if device_id:
            body["deviceId"] = device_id
        deferred = attach_sign_in_history(body, local_history) if local_history is not None else False
        data, _, call_err = self._call_hub(origin, "POST", "/api/cloud/pair", json_body=body, handshake=True)
        if call_err is not None or not isinstance(data, dict):
            return self._h5_err_from_call(call_err or {"code": "HUB-501"})
        return self._commit_cloud_credentials(
            origin,
            data,
            clean_comp=clean_comp,
            initial_gen=initial_gen,
            initial_signed_out=initial_signed_out,
            mem_initial_gen=mem_gen,
            local_history=local_history,
            deferred_history=deferred,
        )

    def cloud_password_reset_request(self, email: str, hub_url: str = "") -> dict:
        if self._demo:
            return self._h5_err("HUB-501", message="Account actions are disabled in demo mode.")
        from spend_app.setup_wizard import normalize_email

        clean_email = normalize_email(str(email or "").strip())
        if clean_email is None:
            return self._h5_err("AUTH-106")
        origin, err = self._resolve_cloud_origin(hub_url)
        if err is not None or origin is None:
            return err or self._h5_err("NET-001")
        data, _, call_err = self._call_hub(
            origin,
            "POST",
            "/api/cloud/password-reset/request",
            json_body={"email": clean_email},
            handshake=True,
        )
        if call_err is not None:
            return self._h5_err_from_call(call_err)
        return {
            "ok": True,
            "message": str((data or {}).get("message") or "If an account exists for that email, a reset code was sent."),
        }

    def cloud_password_reset_confirm(
        self,
        email: str,
        code: str,
        new_password: str,
        disconnect_devices: bool = False,
        hub_url: str = "",
    ) -> dict:
        if self._demo:
            return self._h5_err("HUB-501", message="Account actions are disabled in demo mode.")
        from spend_app.setup_wizard import MIN_PASSWORD_LENGTH, normalize_email

        clean_email = normalize_email(str(email or "").strip())
        clean_code = str(code or "").strip()
        if clean_email is None:
            return self._h5_err("AUTH-106")
        if not re.fullmatch(r"\d{6}", clean_code):
            return self._h5_err("AUTH-108")
        if len(str(new_password or "")) < MIN_PASSWORD_LENGTH:
            return self._h5_err("AUTH-105")
        origin, err = self._resolve_cloud_origin(hub_url)
        if err is not None or origin is None:
            return err or self._h5_err("NET-001")
        data, _, call_err = self._call_hub(
            origin,
            "POST",
            "/api/cloud/password-reset/confirm",
            json_body={
                "email": clean_email,
                "code": clean_code,
                "newPassword": str(new_password),
                "disconnectDevices": bool(disconnect_devices),
            },
            handshake=True,
        )
        if call_err is not None or not isinstance(data, dict):
            return self._h5_err_from_call(call_err or {"code": "HUB-501"})
        return {
            "ok": True,
            "revokedSessions": int(data.get("revokedSessions") or 0),
            "revokedDevices": int(data.get("revokedDevices") or 0),
        }

    def cloud_email_change_request(self, password: str, new_email: str) -> dict:
        if self._demo:
            return self._h5_err("HUB-501", message="Account actions are disabled in demo mode.")
        from spend_app.setup_wizard import normalize_email

        clean_new = normalize_email(str(new_email or "").strip())
        if clean_new is None:
            return self._h5_err("AUTH-106")
        if not password:
            return self._h5_err("AUTH-101")
        hub_url, err = self._resolve_hub_origin()
        if err is not None or hub_url is None:
            return self._h5_err(str((err or {}).get("code") or "NET-001"))
        token = self._get_owner_session_token()
        if not token:
            return self._h5_err("AUTH-107")
        data, _, call_err = self._call_hub(
            hub_url,
            "POST",
            "/api/cloud/email-change/request",
            json_body={"password": str(password), "newEmail": clean_new},
            token=token,
        )
        if call_err is not None:
            return self._h5_err_from_call(call_err)
        return {"ok": True, "targetEmail": str((data or {}).get("targetEmail") or clean_new)}

    def cloud_email_change_confirm(self, code: str) -> dict:
        if self._demo:
            return self._h5_err("HUB-501", message="Account actions are disabled in demo mode.")
        clean_code = str(code or "").strip()
        if not re.fullmatch(r"\d{6}", clean_code):
            return self._h5_err("AUTH-108")
        hub_url, err = self._resolve_hub_origin()
        if err is not None or hub_url is None:
            return self._h5_err(str((err or {}).get("code") or "NET-001"))
        token = self._get_owner_session_token()
        if not token:
            return self._h5_err("AUTH-107")
        data, _, call_err = self._call_hub(
            hub_url,
            "POST",
            "/api/cloud/email-change/confirm",
            json_body={"code": clean_code},
            token=token,
        )
        if call_err is not None or not isinstance(data, dict):
            return self._h5_err_from_call(call_err or {"code": "HUB-501"})
        new_email = str(data.get("email") or "").strip()
        db_path = self._db_path()
        if db_path is not None and db_path.is_file() and new_email:
            try:
                from spend_app.db import connect
                from spend_app.setup_wizard import read_setup_state, write_setup_state

                with connect(db_path) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    state = read_setup_state(conn)
                    acct = dict(state.get("account") or {})
                    acct["email"] = new_email
                    acct["username"] = new_email
                    state["account"] = acct
                    write_setup_state(conn, state)
            except Exception:
                pass
        return {"ok": True, "email": new_email}

    def cloud_delete_account(self, password: str, confirm: str = "") -> dict:
        if self._demo:
            return self._h5_err("HUB-501", message="Account actions are disabled in demo mode.")
        if str(confirm or "").strip() != "DELETE":
            return self._h5_err("APP-901", message="Type DELETE to permanently delete your cloud account.")
        if not password:
            return self._h5_err("AUTH-101")
        hub_url, err = self._resolve_hub_origin()
        if err is not None or hub_url is None:
            return self._h5_err(str((err or {}).get("code") or "NET-001"))
        token = self._get_owner_session_token()
        if not token:
            return self._h5_err("AUTH-107")
        _, _, call_err = self._call_hub(
            hub_url,
            "POST",
            "/api/cloud/account/delete",
            json_body={"password": str(password), "confirm": "DELETE"},
            token=token,
        )
        if call_err is not None:
            return self._h5_err_from_call(call_err)

        from spend_app.connection_secrets import clear_spoke_credentials
        from spend_app.sync import clear_hub_proxy_cache

        db_path = self._db_path()
        vault = self._resolve_vault()

        def _reset_local(_conn, state):
            if state.get("role") == "spoke":
                state["role"] = "local"
            state["account"] = {}
            spoke = dict(state.get("spokeConfig") or {})
            spoke.pop("lastSyncError", None)
            spoke.pop("hubUrl", None)
            spoke.pop("hubMode", None)
            spoke.pop("passwordAuthenticated", None)
            spoke["enabled"] = False
            state["spokeConfig"] = spoke

        with self._owner_session_lock:
            try:
                clear_spoke_credentials(
                    db_path,
                    clear_owner_session=True,
                    clear_machine_token=True,
                    mark_signed_out=True,
                    vault=vault,
                    apply_state=_reset_local,
                )
            except Exception:
                LOGGER.debug("Could not clear local credentials after cloud deletion", exc_info=True)
            if db_path is not None and db_path.is_file():
                clear_hub_proxy_cache()
            self._owner_session = None
            self._owner_session_expires_at = None
            self._owner_session_gen = None
            self._machine_token = None
            self._machine_token_gen = None
            self._sync_gen += 1
            self._sync_status = "idle"
            self._sync_error_code = None
            self._sync_error_message = None
        self._reset_local_sync_backoff(db_path)
        self._clear_quota_cache()
        return {"ok": True, "deleted": True}

    def list_computers(self) -> dict:
        if self._demo:
            try:
                res = self._client.request("/api/machines")
                return {
                    "ok": True,
                    "machines": self._annotate_machines(res.get("machines") or [], ""),
                }
            except Exception:
                return {"ok": True, "machines": []}
        hub_url, err = self._resolve_hub_origin()
        if err is not None:
            return self._h5_err(str(err.get("code") or "NET-001"))
        token = self._get_owner_session_token()
        if not token:
            return self._h5_err("AUTH-107")
        data, _, call_err = self._call_hub(
            hub_url,
            "GET",
            "/api/machines",
            token=token,
        )
        if call_err is not None:
            return self._h5_err_from_call(call_err)
        return {
            "ok": True,
            "machines": self._annotate_machines(
                data.get("machines") or [], self._local_machine_id()
            ),
        }

    def remove_computer(self, machine_id: str) -> dict:
        if self._demo:
            return self._h5_err("HUB-501", message="Account actions are disabled in demo mode.")
        clean_id = str(machine_id or "").strip()
        if not clean_id:
            return self._h5_err("DEV-302", message="Choose a computer to remove.")
        local_mid = self._local_machine_id()
        if clean_id in {"local", "all"} or (local_mid and clean_id == local_mid):
            return self._h5_err("DEV-302", message="Use Sign out to disconnect this computer.")
        hub_url, err = self._resolve_hub_origin()
        if err is not None:
            return self._h5_err(str(err.get("code") or "NET-001"))
        token = self._get_owner_session_token()
        if not token:
            return self._h5_err("AUTH-107")
        data, _, call_err = self._call_hub(
            hub_url,
            "POST",
            "/api/machines",
            json_body={"action": "revoke", "id": clean_id},
            token=token,
        )
        if call_err is not None:
            return self._h5_err_from_call(call_err)
        return {
            "ok": True,
            "machines": self._annotate_machines(data.get("machines") or [], local_mid),
        }

    def _owner_session_status(self) -> dict:
        if self._demo:
            return {"ok": True, "hasOwnerSession": False, "expiresAt": None}
        token, expires_at, captured_gen = self._capture_owner_session_with_gen()
        if not token:
            return {"ok": True, "hasOwnerSession": False, "expiresAt": None}
        if expires_at:
            from spend_app.auth_model import moment, parse

            parsed = parse(expires_at)
            if parsed is not None and parsed <= moment():
                self._clear_owner_session(expected_token=token, expected_gen=captured_gen)
                return {"ok": True, "hasOwnerSession": False, "expiresAt": None}
        return {"ok": True, "hasOwnerSession": True, "expiresAt": expires_at}
