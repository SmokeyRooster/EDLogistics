"""Galtean Dispatch JSON API client for EDLogistics.

Implements the https://portal.projectgaltea.org/api/v1 REST API with:
- Authorization: Bearer <key> authentication (never X-API-Key)
- ETag / If-None-Match caching with 304 Not Modified handling
- 60-second minimum poll interval enforcement for GET endpoints
- Idempotency-Key (UUID v4) generation and 504 retry key preservation for POST writes
- Verbose logging without exposing raw API keys
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Dict, Optional

logger = logging.getLogger("EDLogisticsWebView2.GalteaDispatch")

GALTEA_DISPATCH_API_BASE = "https://portal.projectgaltea.org/api/v1"
DEFAULT_POLL_INTERVAL_SEC = 60.0
_CALLSIGN_RE = re.compile(r"\b([A-Z0-9]{3}-[A-Z0-9]{3})\b", re.IGNORECASE)
_PAREN_CALLSIGN_RE = re.compile(r"\(([A-Z0-9]{3,8})\)", re.IGNORECASE)
_RAW_SHORT_CALLSIGN_RE = re.compile(r"^[A-Z0-9]{3,8}$", re.IGNORECASE)


def mask_api_key(key: str) -> str:
    """Return a masked representation of a Galtean Dispatch API key for safe logging/UI."""
    k = str(key or "").strip()
    if not k:
        return ""
    if len(k) <= 10:
        return "***"
    return f"{k[:6]}...{k[-4:]}"


def extract_carrier_callsign(name_or_id: str) -> str:
    """Extract an uppercase carrier callsign (XXX-XXX or Squadron parenthesized/raw) from a name or ID."""
    s = str(name_or_id or "").strip()
    if not s:
        return ""
    m = _CALLSIGN_RE.search(s)
    if m:
        return m.group(1).upper()
    parens = _PAREN_CALLSIGN_RE.findall(s)
    if parens:
        return parens[-1].upper()
    if _RAW_SHORT_CALLSIGN_RE.match(s) and not s.isdigit():
        return s.upper()
    return ""


def _normalize_refuel(refuel: Any) -> str:
    """Normalize refuel option to a non-empty string (max 32 chars) per OpenAPI ReloadIn/HubReloadIn."""
    if isinstance(refuel, bool):
        return "Yes" if refuel else "No"
    val = str(refuel or "").strip()[:32]
    return val or "No"


class GalteaDispatchClient:
    """Thread-safe client for the Galtean Dispatch JSON API (/api/v1)."""

    def __init__(
        self,
        api_key: str = "",
        app_version: str = "2.5.1",
        base_url: str = GALTEA_DISPATCH_API_BASE,
        timeout: float = 15.0,
        write_timeout: float = 45.0,
    ):
        self._lock = threading.RLock()
        self._api_key = str(api_key or "").strip()
        self._app_version = str(app_version or "2.5.1")
        self._base_url = str(base_url or GALTEA_DISPATCH_API_BASE).rstrip("/")
        self._timeout = float(timeout or 15.0)
        self._write_timeout = float(write_timeout or 45.0)
        self._etags: Dict[str, str] = {}
        self._cache: Dict[str, Any] = {}
        self._last_poll_ts: Dict[str, float] = {}
        self._retry_after_until: float = 0.0

    def set_api_key(self, api_key: str) -> None:
        """Update the Bearer API key and clear cached ETags/responses if changed."""
        new_key = str(api_key or "").strip()
        with self._lock:
            if new_key != self._api_key:
                self._api_key = new_key
                self._etags.clear()
                self._cache.clear()
                self._last_poll_ts.clear()
                self._retry_after_until = 0.0
                logger.info("GalteaDispatch API key updated (%s)", mask_api_key(new_key) or "cleared")

    def has_api_key(self) -> bool:
        with self._lock:
            return bool(self._api_key)

    def _request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        idempotency_key: Optional[str] = None,
        force: bool = False,
        min_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
        require_auth: bool = True,
    ) -> Dict[str, Any]:
        """Execute an HTTP request against the Galtean Dispatch API."""
        method_u = str(method or "GET").upper()
        norm_path = path if path.startswith("/") else f"/{path}"
        url = f"{self._base_url}{norm_path}"

        with self._lock:
            api_key = self._api_key
            if require_auth and not api_key:
                return {"ok": False, "status": 401, "error": "Galtean Dispatch API key is not configured."}

            now = time.monotonic()
            if now < self._retry_after_until:
                wait_s = max(1, int(self._retry_after_until - now))
                if method_u == "GET" and norm_path in self._cache:
                    logger.debug("Rate-limited (%ds left); returning cached %s", wait_s, norm_path)
                    return {
                        "ok": True,
                        "status": 200,
                        "cached": True,
                        "not_modified": True,
                        "rate_limited": True,
                        "data": self._cache[norm_path],
                    }
                return {"ok": False, "status": 429, "error": f"Rate limited. Retry after {wait_s}s."}

            if method_u == "GET" and not force and norm_path in self._cache:
                elapsed = now - self._last_poll_ts.get(norm_path, 0.0)
                if elapsed < float(min_interval_sec):
                    logger.debug("Poll throttle active for %s (%.1fs < %.1fs); returning cached",
                                 norm_path, elapsed, min_interval_sec)
                    return {
                        "ok": True,
                        "status": 200,
                        "cached": True,
                        "not_modified": True,
                        "data": self._cache[norm_path],
                    }

            headers: Dict[str, str] = {
                "Accept": "application/json",
                "User-Agent": f"EDLogistics/{self._app_version}",
            }
            if require_auth and api_key:
                headers["Authorization"] = f"Bearer {api_key}"

            if method_u == "GET":
                etag = self._etags.get(norm_path)
                if etag:
                    headers["If-None-Match"] = etag

            idem_key = None
            raw_data = None
            if method_u == "POST":
                idem_key = str(idempotency_key or uuid.uuid4())
                headers["Idempotency-Key"] = idem_key
                headers["Content-Type"] = "application/json"
                raw_data = json.dumps(body if body is not None else {}).encode("utf-8")

        req = urllib.request.Request(url, data=raw_data, headers=headers, method=method_u)
        logger.debug("GalteaDispatch %s %s%s", method_u, norm_path,
                     f" [idem={idem_key[:8]}]" if idem_key else "")

        req_timeout = self._write_timeout if method_u == "POST" else self._timeout
        try:
            with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                resp_headers = resp.headers
                raw_body = resp.read().decode("utf-8", errors="replace") if resp else ""
                parsed = json.loads(raw_body) if raw_body.strip() else {}
                with self._lock:
                    if method_u == "GET":
                        self._last_poll_ts[norm_path] = time.monotonic()
                        self._cache[norm_path] = parsed
                        new_etag = resp_headers.get("ETag") if resp_headers else None
                        if new_etag:
                            self._etags[norm_path] = str(new_etag).strip()
                out: Dict[str, Any] = {
                    "ok": True,
                    "status": status,
                    "not_modified": False,
                    "data": parsed,
                }
                if idem_key:
                    out["idempotency_key"] = idem_key
                return out

        except urllib.error.HTTPError as exc:
            status = int(getattr(exc, "code", 0) or 0)
            if status == 304 and method_u == "GET":
                with self._lock:
                    self._last_poll_ts[norm_path] = time.monotonic()
                    cached = self._cache.get(norm_path)
                logger.debug("GalteaDispatch 304 Not Modified for %s", norm_path)
                return {
                    "ok": True,
                    "status": 304,
                    "not_modified": True,
                    "cached": True,
                    "data": cached,
                }

            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            err_msg = ""
            if err_body.strip():
                try:
                    err_json = json.loads(err_body)
                    if isinstance(err_json, dict):
                        if err_json.get("error"):
                            err_msg = str(err_json.get("error"))
                        elif err_json.get("detail") is not None:
                            detail = err_json.get("detail")
                            if isinstance(detail, list):
                                parts = []
                                for item in detail:
                                    if isinstance(item, dict):
                                        loc = ".".join(str(x) for x in item.get("loc", []) if x != "body")
                                        msg = str(item.get("msg", "")).strip()
                                        parts.append(f"{loc}: {msg}" if loc else msg)
                                    else:
                                        parts.append(str(item))
                                err_msg = "; ".join(p for p in parts if p)
                            else:
                                err_msg = str(detail)
                except Exception:
                    err_msg = err_body.strip()[:240]
            if not err_msg:
                err_msg = f"HTTP {status}: {getattr(exc, 'reason', 'Request failed')}"

            if status == 429:
                retry_hdr = ""
                try:
                    retry_hdr = exc.headers.get("Retry-After", "") if exc.headers else ""
                except Exception:
                    pass
                try:
                    retry_sec = max(1.0, float(retry_hdr or 60.0))
                except (TypeError, ValueError):
                    retry_sec = 60.0
                with self._lock:
                    self._retry_after_until = time.monotonic() + retry_sec
                logger.warning("GalteaDispatch 429 rate limit on %s (Retry-After=%ss)", norm_path, retry_sec)
            else:
                logger.warning("GalteaDispatch %s %s failed (%d): %s", method_u, norm_path, status, err_msg)

            out = {"ok": False, "status": status, "error": err_msg}
            if idem_key:
                out["idempotency_key"] = idem_key
            return out

        except Exception as exc:
            logger.warning("GalteaDispatch %s %s network error: %s", method_u, norm_path, exc)
            out = {"ok": False, "status": 0, "error": str(exc)}
            if idem_key:
                out["idempotency_key"] = idem_key
            return out

    # --- Read Endpoints ---

    def get_me(self, force: bool = False) -> Dict[str, Any]:
        return self._request("GET", "/me", force=force)

    def get_role_info(self, force: bool = False) -> Dict[str, Any]:
        """Return the authenticated user's server role ('moderator'|'member'), acts_as, and is_moderator flag."""
        res = self.get_me(force=force)
        data = res.get("data") if res.get("ok") and isinstance(res.get("data"), dict) else {}
        role = str(data.get("role") or "").strip().lower()
        acts_as = str(data.get("acts_as") or "").strip().lower()
        return {
            "ok": bool(res.get("ok")),
            "role": role,
            "acts_as": acts_as,
            "is_moderator": role == "moderator",
            "username": str(data.get("username") or "").strip(),
            "user_id": str(data.get("user_id") or "").strip(),
        }

    def is_moderator(self, force: bool = False) -> bool:
        """Return True if the authenticated Galtean Dispatch user has the 'moderator' server role."""
        return bool(self.get_role_info(force=force).get("is_moderator"))

    def get_fleet(self, force: bool = False) -> Dict[str, Any]:
        return self._request("GET", "/fleet", force=force)

    def get_reloads(self, force: bool = False) -> Dict[str, Any]:
        return self._request("GET", "/reloads", force=force)

    def get_bridge(self, colonised: bool = False, force: bool = False) -> Dict[str, Any]:
        path = "/bridge?colonised=true" if colonised else "/bridge"
        return self._request("GET", path, force=force)

    def get_hubs(self, force: bool = False) -> Dict[str, Any]:
        return self._request("GET", "/hubs", force=force)

    def get_hub(self, system_name: str, force: bool = False) -> Dict[str, Any]:
        sys_enc = urllib.parse.quote(str(system_name or "").strip(), safe="")
        if not sys_enc:
            return {"ok": False, "status": 400, "error": "Hub system_name is required."}
        return self._request("GET", f"/hubs/{sys_enc}", force=force)

    def get_taxi_board(self, force: bool = False) -> Dict[str, Any]:
        return self._request("GET", "/taxi/board", force=force, require_auth=False)

    def refresh_all(self, selected_hub: str = "", force: bool = False) -> Dict[str, Any]:
        """Fetch /fleet, /bridge, /hubs, /reloads, and the active/selected /hubs/{system_name}."""
        errors: list[str] = []
        me_res = self.get_me(force=force)
        fleet_res = self.get_fleet(force=force)
        bridge_res = self.get_bridge(colonised=False, force=force)
        hubs_res = self.get_hubs(force=force)
        reloads_res = self.get_reloads(force=force)

        for label, res in (("fleet", fleet_res), ("bridge", bridge_res), ("hubs", hubs_res), ("reloads", reloads_res)):
            if not res.get("ok"):
                errors.append(f"{label}: {res.get('error') or 'failed'}")
        me_data = me_res.get("data") if me_res.get("ok") and isinstance(me_res.get("data"), dict) else None
        me_role = str((me_data or {}).get("role") or "").strip().lower()
        me_acts_as = str((me_data or {}).get("acts_as") or "").strip().lower()

        hubs_data = hubs_res.get("data") if hubs_res.get("ok") else None
        target_hub = str(selected_hub or "").strip()
        if not target_hub and isinstance(hubs_data, dict):
            target_hub = str(
                hubs_data.get("active")
                or hubs_data.get("current_hub")
                or hubs_data.get("active_hub")
                or hubs_data.get("working_hub")
                or ""
            ).strip()
            if not target_hub:
                hub_list = hubs_data.get("hubs") or hubs_data.get("systems") or []
                if isinstance(hub_list, list) and hub_list:
                    active_item = next(
                        (h for h in hub_list if isinstance(h, dict) and h.get("active") is True),
                        None,
                    )
                    first = active_item if active_item is not None else hub_list[0]
                    target_hub = str(first.get("system_name") or first.get("name") or first) if isinstance(first, dict) else str(first)
        elif not target_hub and isinstance(hubs_data, list) and hubs_data:
            first = hubs_data[0]
            target_hub = str(first.get("system_name") or first.get("name") or first) if isinstance(first, dict) else str(first)

        hub_detail_res: Dict[str, Any] = {}
        if target_hub:
            hub_detail_res = self.get_hub(target_hub, force=force)
            if not hub_detail_res.get("ok"):
                errors.append(f"hub({target_hub}): {hub_detail_res.get('error') or 'failed'}")

        return {
            "ok": len(errors) == 0,
            "fetched_at": time.time(),
            "me": me_data,
            "role": me_role,
            "acts_as": me_acts_as,
            "is_moderator": me_role == "moderator",
            "fleet": fleet_res.get("data") if fleet_res.get("ok") else None,
            "bridge": bridge_res.get("data") if bridge_res.get("ok") else None,
            "hubs": hubs_data,
            "selected_hub": target_hub,
            "hub_detail": hub_detail_res.get("data") if hub_detail_res.get("ok") else None,
            "reloads": reloads_res.get("data") if reloads_res.get("ok") else None,
            "errors": errors,
        }

    # --- Write Endpoints ---

    def create_reload(
        self,
        carrier_name: str,
        callsign: str,
        build_type: str,
        loading_system: str,
        loading_location: str,
        refuel: Any = "No",
        raven_url: str = "",
        side: bool = False,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        path = "/side-reloads" if side else "/reloads"
        payload = {
            "carrier_name": str(carrier_name or "").strip(),
            "callsign": str(callsign or "").strip().upper(),
            "build_type": str(build_type or "").strip(),
            "loading_system": str(loading_system or "").strip(),
            "loading_location": str(loading_location or "").strip(),
            "refuel": _normalize_refuel(refuel),
            "raven_url": str(raven_url or "").strip(),
        }
        return self._request("POST", path, body=payload, idempotency_key=idempotency_key)

    def cancel_reload(
        self,
        request_id: str,
        reason: str = "",
        side: bool = False,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        rid = urllib.parse.quote(str(request_id or "").strip(), safe="")
        if not rid:
            return {"ok": False, "status": 400, "error": "request_id is required."}
        prefix = "/side-reloads" if side else "/reloads"
        payload = {"reason": str(reason or "").strip()} if str(reason or "").strip() else {}
        return self._request("POST", f"{prefix}/{rid}/cancel", body=payload, idempotency_key=idempotency_key)

    def update_reload(
        self,
        request_id: str,
        loading_system: Optional[str] = None,
        loading_location: Optional[str] = None,
        build_type: Optional[str] = None,
        raven_url: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        rid = urllib.parse.quote(str(request_id or "").strip(), safe="")
        if not rid:
            return {"ok": False, "status": 400, "error": "request_id is required."}
        payload: Dict[str, Any] = {}
        if loading_system is not None:
            payload["loading_system"] = str(loading_system).strip()
        if loading_location is not None:
            payload["loading_location"] = str(loading_location).strip()
        if build_type is not None:
            payload["build_type"] = str(build_type).strip()
        if raven_url is not None:
            payload["raven_url"] = str(raven_url).strip()
        if not payload:
            return {"ok": False, "status": 400, "error": "At least one field must be provided to update."}
        return self._request("POST", f"/reloads/{rid}/update", body=payload, idempotency_key=idempotency_key)

    def deploy_bridge(
        self,
        carrier_name: str,
        callsign: str,
        system_name: str,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        cs = str(callsign or "").strip().upper()
        cname = str(carrier_name or "").strip()
        if cs and cname:
            cleaned = re.sub(rf"\s*\(\s*{re.escape(cs)}\s*\)\s*$", "", cname, flags=re.IGNORECASE).strip()
            if cleaned and cleaned != cname:
                logger.debug("deploy_bridge normalized carrier_name %r -> %r for %s", cname, cleaned, cs)
                cname = cleaned
        payload = {
            "carrier_name": cname,
            "callsign": cs,
            "system_name": str(system_name or "").strip(),
        }
        return self._request("POST", "/bridge/deploy", body=payload, idempotency_key=idempotency_key)

    def claim_hub_job(
        self,
        job_id: str,
        callsign: str,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        jid = urllib.parse.quote(str(job_id or "").strip(), safe="")
        if not jid:
            return {"ok": False, "status": 400, "error": "job_id is required."}
        payload = {"callsign": str(callsign or "").strip().upper()}
        return self._request("POST", f"/hubs/jobs/{jid}/claim", body=payload, idempotency_key=idempotency_key)

    def reload_hub_job(
        self,
        callsign: str,
        loading_system: str,
        loading_location: str,
        refuel: Any = "No",
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload = {
            "callsign": str(callsign or "").strip().upper(),
            "loading_system": str(loading_system or "").strip(),
            "loading_location": str(loading_location or "").strip(),
            "refuel": _normalize_refuel(refuel),
        }
        return self._request("POST", "/hubs/jobs/reload", body=payload, idempotency_key=idempotency_key)

    def deployed_hub_job(
        self,
        callsign: str,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload = {"callsign": str(callsign or "").strip().upper()}
        return self._request("POST", "/hubs/jobs/deployed", body=payload, idempotency_key=idempotency_key)

    def release_hub_job(
        self,
        callsign: str,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload = {"callsign": str(callsign or "").strip().upper()}
        return self._request("POST", "/hubs/jobs/release", body=payload, idempotency_key=idempotency_key)

    def unclaim_hub_job(
        self,
        callsign: str,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload = {"callsign": str(callsign or "").strip().upper()}
        logger.debug("GalteaDispatch unclaim_hub_job for %s", payload["callsign"])
        return self._request("POST", "/hubs/jobs/unclaim", body=payload, idempotency_key=idempotency_key)
