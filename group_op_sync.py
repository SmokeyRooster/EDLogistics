"""Group Op Speedrun Multi-Carrier Coordinator client for EDLogistics.

Integrates with a deployed Google Apps Script Web App (`Code.gs`) for
multi-carrier colonization speedruns, handling:
- Apps Script `doGet` / `doPost` requests with 302 redirect & retry/jitter backoff
- Background status polling (20–30s with random jitter)
- Multibox commander roster registration and ALL/SINGLE manifest claims
- Live-only journal automation (`Loadout`, `MarketBuy`, `Cargo.json`,
  `ColonisationContribution`, `ColonisationConstructionDepot`, `Died`)
- Redaction-safe verbose logging via `EDLogisticsWebView2.GroupOpSync`
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import math
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("EDLogisticsWebView2.GroupOpSync")

DEFAULT_GROUP_OP_CONFIG: Dict[str, Any] = {
    "web_app_url": "https://gdr.projectgaltea.org/api/group-op",
    "op_code": "",
    "discord_name": "",
    "selected_cmdrs": [],
    "cargo_overrides": {},
    "auto_claim_on_deliver": True,
}


def _norm_comm(name: Any) -> str:
    """Normalize an Elite Dangerous commodity key/name to lowercase stripped form."""
    s = str(name or "").strip().lower()
    if s.startswith("$"):
        s = s[1:]
    if s.endswith("_name;"):
        s = s[:-6]
    elif s.endswith(";"):
        s = s[:-1]
    s = re.sub(r"[^a-z0-9]", "", s)
    return s


def _mask_secret(val: str) -> str:
    s = str(val or "").strip()
    if not s:
        return "<empty>"
    if len(s) <= 4:
        return "****"
    return f"****{s[-4:]}"


class _AppsScriptRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Handle Google Apps Script 302 redirects cleanly for GET and POST."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if code in (301, 302, 303):
            new_headers = {
                k: v for k, v in req.headers.items()
                if k.lower() not in ("content-length", "content-type")
            }
            return urllib.request.Request(
                newurl,
                headers=new_headers,
                origin_req_host=req.origin_req_host,
                unverifiable=True,
                method="GET",
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class JournalCommanders:
    """Which commander each journal file belongs to. Several games can write into one folder."""

    RECENT_S = 600.0  # a journal untouched for longer no longer counts as a running game

    def __init__(self) -> None:
        self._by_path: Dict[str, str] = {}

    def note(self, path: str, ev: Dict[str, Any]) -> None:
        name = ""
        if ev.get("event") == "Commander":
            name = str(ev.get("Name") or "")
        elif ev.get("event") == "LoadGame":
            name = str(ev.get("Commander") or "")
        if name.strip() and self._by_path.get(path) != name.strip():
            self._by_path[path] = name.strip()
            logger.debug("GroupOp journal %s belongs to %r", os.path.basename(path), name.strip())

    def get(self, path: str) -> str:
        return self._by_path.get(path, "")

    def shared(self, folder: str, now: Optional[float] = None) -> bool:
        """True when more than one commander has a recently written journal in this folder."""
        now = time.time() if now is None else now
        names = set()
        for path, name in list(self._by_path.items()):
            if os.path.normcase(os.path.dirname(path)) != os.path.normcase(folder):
                continue
            try:
                if now - os.path.getmtime(path) <= self.RECENT_S:
                    names.add(name.lower())
            except OSError:
                continue
        return len(names) > 1


class GroupOpSyncEngine:
    """Thread-safe coordinator for Group Op speedrun multi-carrier ops."""

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        on_config_change: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_state_update: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_death_detected: Optional[Callable[[Dict[str, Any]], None]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        opener: Optional[urllib.request.OpenerDirector] = None,
        api_key: str = "",
    ) -> None:
        self.lock = threading.RLock()
        self._on_config_change = on_config_change
        self._on_state_update = on_state_update
        self._on_death_detected = on_death_detected
        self._sleep_fn = sleep_fn or time.sleep
        # Shared rate-limit state: no request is sent before this monotonic time (set by 429/503 Retry-After).
        self._blocked_until = 0.0
        self._rl_lock = threading.Lock()
        self._opener = opener or urllib.request.build_opener(_AppsScriptRedirectHandler())
        self._api_key: str = str(api_key or "").strip()

        self._config: Dict[str, Any] = dict(DEFAULT_GROUP_OP_CONFIG)
        if isinstance(config, dict):
            self.update_config(config, persist=False)

        self.connected: bool = False
        self.last_status: Dict[str, Any] = {}
        self.last_status_sig: str = ""
        self.last_error: str = ""
        self.last_poll_ts: float = 0.0

        # Live per-CMDR tracking
        self.cmdr_capacities: Dict[str, int] = {}
        self.cmdr_docked_market: Dict[str, Tuple[Optional[int], str]] = {}
        self.cmdr_last_folder: Dict[str, str] = {}
        self._pickup_inflight: set[str] = set()
        self._last_reconcile_ts: float = 0.0
        self._pending_death_alerts: List[Dict[str, Any]] = []
        # assignment id -> {commodity key: {"commodity", "qty"}} actually bought for that assignment
        self._bought: Dict[str, Dict[str, Dict[str, Any]]] = {}
        # Loads watched from the start in this run; after a restart earlier purchases are unknown
        self._watched_loads: set[str] = set()
        self._corrected_loads: set[str] = set()  # the server has been told a load differs

        self._poll_stop = threading.Event()
        self._poll_wake = threading.Event()  # set to read status at once (own change, or tab opened)
        self._view_active = False            # Group Op tab showing and window not minimised
        self._op_closed = False              # a change was refused because the op is closed
        self._poll_thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------
    def get_config(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "web_app_url": str(self._config.get("web_app_url") or ""),
                "op_code": str(self._config.get("op_code") or ""),
                "discord_name": str(self._config.get("discord_name") or ""),
                "selected_cmdrs": list(self._config.get("selected_cmdrs") or []),
                "cargo_overrides": dict(self._config.get("cargo_overrides") or {}),
                "auto_claim_on_deliver": bool(self._config.get("auto_claim_on_deliver", True)),
            }

    def update_config(self, patch: Dict[str, Any], persist: bool = True) -> Dict[str, Any]:
        if not isinstance(patch, dict):
            return self.get_config()
        with self.lock:
            # Group ops run only on the Project Galtea server; a saved or supplied address is ignored
            self._config["web_app_url"] = DEFAULT_GROUP_OP_CONFIG["web_app_url"]
            if "op_code" in patch:
                self._config["op_code"] = str(patch.get("op_code") or "").strip()
            if "discord_name" in patch:
                self._config["discord_name"] = str(patch.get("discord_name") or "").strip()
            if "selected_cmdrs" in patch and isinstance(patch.get("selected_cmdrs"), list):
                self._config["selected_cmdrs"] = [
                    str(c).strip() for c in patch["selected_cmdrs"] if str(c).strip()
                ]
            if "cargo_overrides" in patch and isinstance(patch.get("cargo_overrides"), dict):
                cleaned: Dict[str, int] = {}
                for k, v in patch["cargo_overrides"].items():
                    name = str(k or "").strip()
                    if not name:
                        continue
                    try:
                        cap = int(v)
                        if cap > 0:
                            cleaned[name] = cap
                    except (TypeError, ValueError):
                        continue
                self._config["cargo_overrides"] = cleaned
            if "auto_claim_on_deliver" in patch:
                self._config["auto_claim_on_deliver"] = bool(patch.get("auto_claim_on_deliver"))
            snapshot = self.get_config()
        if persist and self._on_config_change:
            try:
                self._on_config_change(snapshot)
            except Exception as exc:
                logger.warning("GroupOp config persist callback failed: %s", exc)
        return snapshot

    def set_api_key(self, api_key: str) -> None:
        """Update the Atlas/GDR X-Api-Key used for non-Apps-Script Group Op endpoints."""
        with self.lock:
            self._api_key = str(api_key or "").strip()
            logger.debug("GroupOp X-Api-Key updated (%s)", _mask_secret(self._api_key))

    # ------------------------------------------------------------------
    # Rate limiting (Retry-After) - one limiter shared by every Group Op call
    # ------------------------------------------------------------------
    MAX_INLINE_WAIT_S = 30.0   # never block a request longer than this; fail fast instead
    MAX_RETRY_AFTER_S = 900.0

    @staticmethod
    def _parse_retry_after(value: Optional[str]) -> Optional[float]:
        """Retry-After as seconds (int) or HTTP-date. Returns None if absent/unparseable."""
        v = str(value or "").strip()
        if not v:
            return None
        try:
            parsed = float(v)
            if not math.isfinite(parsed):
                return None
            return min(GroupOpSyncEngine.MAX_RETRY_AFTER_S, max(0.0, parsed))
        except ValueError:
            pass
        try:
            from email.utils import parsedate_to_datetime
            import datetime as _dt
            dt = parsedate_to_datetime(v)
            now = _dt.datetime.now(dt.tzinfo) if dt.tzinfo else _dt.datetime.utcnow()
            secs = (dt - now).total_seconds()
            if not math.isfinite(secs):
                return None
            return min(GroupOpSyncEngine.MAX_RETRY_AFTER_S, max(0.0, secs))
        except Exception:
            return None

    def _note_blocked(self, seconds: float, why: str) -> None:
        seconds = min(max(0.0, seconds), self.MAX_RETRY_AFTER_S)
        with self._rl_lock:
            self._blocked_until = max(self._blocked_until, time.monotonic() + seconds)
        logger.warning("GroupOp rate limit (%s): no requests for %.1fs", why, seconds)

    def _wait_for_limiter(self, action_label: str) -> Optional[float]:
        """Sleep out a short block. Returns None to proceed, or seconds remaining if the block is
        too long to wait inline (caller should fail fast and NOT contact the server)."""
        for _ in range(3):
            with self._rl_lock:
                remaining = self._blocked_until - time.monotonic()
            if remaining <= 0:
                return None
            if remaining > self.MAX_INLINE_WAIT_S:
                return remaining
            logger.debug("GroupOp %s waiting %.1fs for rate-limit window", action_label, remaining)
            self._sleep_fn(remaining + 0.05)
        with self._rl_lock:
            remaining = self._blocked_until - time.monotonic()
        return remaining if remaining > 0 else None

    def get_rate_limit_remaining(self) -> float:
        with self._rl_lock:
            return max(0.0, self._blocked_until - time.monotonic())

    # ------------------------------------------------------------------
    # HTTP Transport (302 Redirects + 1-4s Jitter Retry)
    # ------------------------------------------------------------------
    def _request_json(
        self,
        method: str,
        url: str,
        payload: Optional[Dict[str, Any]] = None,
        max_retries: int = 3,
        timeout: float = 25.0,
    ) -> Dict[str, Any]:
        target_url = str(url or "").strip()
        if not target_url:
            return {"ok": False, "error": "Web App URL is required."}

        headers = {
            "Accept": "application/json",
            "User-Agent": "EDLogistics/2.5.1",
        }
        action_label = str((payload or {}).get("action") or method.upper())
        with self.lock:
            api_key = str(self._api_key or "").strip()
        if api_key:
            host = urllib.parse.urlparse(target_url).netloc.lower().split(":", 1)[0]
            if not host.endswith("script.google.com") and not host.endswith("script.googleusercontent.com"):
                headers["X-Api-Key"] = api_key
                logger.debug("GroupOp %s attaching X-Api-Key (%s)", action_label, _mask_secret(api_key))

        data_bytes: Optional[bytes] = None
        if method.upper() == "POST":
            headers["Content-Type"] = "application/json; charset=utf-8"
            data_bytes = json.dumps(payload or {}).encode("utf-8")

        last_err = "Request failed"

        for attempt in range(max_retries + 1):
            blocked_for = self._wait_for_limiter(action_label)
            if blocked_for is not None:
                msg = f"Rate limited by the Group Op server. Try again in about {int(blocked_for) + 1} s."
                logger.warning("GroupOp %s not sent: %s", action_label, msg)
                return {"ok": False, "error": msg, "rate_limited": True, "retry_after": int(blocked_for) + 1}
            req = urllib.request.Request(
                target_url,
                data=data_bytes,
                headers=headers,
                method=method.upper(),
            )
            try:
                with self._opener.open(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    resp_hdrs = getattr(resp, "headers", None)
                    req_id = (resp_hdrs.get("X-Request-Id") if resp_hdrs else None) or "-"
                    status_code = getattr(resp, "status", 200)
                logger.log(
                    logging.DEBUG if method.upper() == "GET" else logging.INFO,
                    "GroupOp %s -> HTTP %s X-Request-Id=%s (%d bytes)",
                    action_label,
                    status_code,
                    req_id,
                    len(raw),
                )
                stripped = raw.lstrip()
                if stripped.startswith("<"):
                    title_m = re.search(r"<title>(.*?)</title>", stripped, re.IGNORECASE | re.DOTALL)
                    page_title = re.sub(r"\s+", " ", title_m.group(1)).strip() if title_m else "HTML page"
                    logger.warning("GroupOp %s received HTML instead of JSON (%s)", action_label, page_title)
                    return {
                        "ok": False,
                        "error": f"Server returned HTML ({page_title}) instead of JSON. Verify the Web App URL ends in /exec and Apps Script deployment access is set to 'Anyone'.",
                    }
                parsed = json.loads(raw) if stripped else {}
                if not isinstance(parsed, dict):
                    parsed = {"ok": False, "error": "Invalid JSON response from Group Op server."}
                if parsed.get("retry") is True and attempt < max_retries:
                    delay = random.uniform(1.0, 4.0)
                    logger.debug(
                        "GroupOp %s returned retry=true (attempt %d/%d); backing off %.2fs",
                        action_label,
                        attempt + 1,
                        max_retries + 1,
                        delay,
                    )
                    self._sleep_fn(delay)
                    continue
                return parsed
            except urllib.error.HTTPError as exc:
                body = ""
                logger.warning(
                    "GroupOp %s HTTP %d X-Request-Id=%s Retry-After=%s",
                    action_label,
                    exc.code,
                    (exc.headers.get("X-Request-Id") if exc.headers else None) or "-",
                    (exc.headers.get("Retry-After") if exc.headers else None) or "-",
                )
                try:
                    body = exc.read().decode("utf-8", errors="replace")
                except Exception:
                    body = ""
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
                last_err = f"HTTP {exc.code}: {exc.reason}"
                if body.strip():
                    try:
                        err_json = json.loads(body)
                        if isinstance(err_json, dict) and err_json.get("error"):
                            last_err = str(err_json["error"])
                    except Exception:
                        pass
                if exc.code in (429, 500, 502, 503, 504):
                    ra = self._parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
                    if exc.code in (429, 503) and ra is not None:
                        delay = ra
                        self._note_blocked(ra, f"HTTP {exc.code} Retry-After")
                    elif exc.code == 429:
                        delay = min(30.0, 2.0 * (2 ** attempt)) + random.uniform(0.0, 1.0)
                        self._note_blocked(delay, "HTTP 429 without Retry-After")
                    else:
                        delay = min(30.0, 1.5 * (2 ** attempt)) + random.uniform(0.0, 1.0)
                    if attempt < max_retries and delay <= self.MAX_INLINE_WAIT_S:
                        logger.warning(
                            "GroupOp %s transient HTTP %d (attempt %d/%d); retrying in %.2fs",
                            action_label, exc.code, attempt + 1, max_retries + 1, delay,
                        )
                        self._sleep_fn(delay)
                        continue
                    if exc.code in (429, 503):
                        if delay > self.MAX_INLINE_WAIT_S:
                            last_err = f"{last_err} (server asked to wait {int(delay)} s; not retrying)"
                        return {"ok": False, "error": last_err, "rate_limited": True, "retry_after": int(delay)}
                logger.warning("GroupOp %s failed: %s", action_label, last_err)
                return {"ok": False, "error": last_err, "http_status": exc.code}
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, json.JSONDecodeError, OSError) as exc:
                raw_err = str(exc)
                last_err = re.sub(r"op_code=[^&\s]+", "op_code=<REDACTED>", raw_err)
                if attempt < max_retries:
                    delay = random.uniform(1.0, 4.0)
                    logger.warning(
                        "GroupOp %s transport error (%s, attempt %d/%d); retrying in %.2fs",
                        action_label,
                        type(exc).__name__,
                        attempt + 1,
                        max_retries + 1,
                        delay,
                    )
                    self._sleep_fn(delay)
                    continue
                logger.warning("GroupOp %s failed after retries: %s", action_label, last_err)
                return {"ok": False, "error": last_err}

        return {"ok": False, "error": last_err}

    def _do_get(self, params: Dict[str, str], max_retries: int = 2) -> Dict[str, Any]:
        with self.lock:
            base_url = str(self._config.get("web_app_url") or "").strip()
        if not base_url:
            return {"ok": False, "error": "Web App URL is not configured."}
        sep = "&" if "?" in base_url else "?"
        qs = urllib.parse.urlencode(params)
        return self._request_json("GET", f"{base_url}{sep}{qs}", max_retries=max_retries)

    def _do_post(self, body: Dict[str, Any], max_retries: int = 3) -> Dict[str, Any]:
        with self.lock:
            base_url = str(self._config.get("web_app_url") or "").strip()
            op_code = str(self._config.get("op_code") or "").strip()
        if not base_url:
            return {"ok": False, "error": "Web App URL is not configured."}
        if not op_code:
            return {"ok": False, "error": "Op Join Code is not configured."}
        payload = dict(body)
        payload["op_code"] = op_code
        res = self._request_json("POST", base_url, payload=payload, max_retries=max_retries)
        if res.get("ok") and payload.get("action") != "register":
            self._poll_wake.set()  # claim, pickup, delivery, release, admin change: read it back at once
        elif res.get("http_status") == 409 and "closed" in str(res.get("error") or "").lower():
            with self.lock:
                self._op_closed = True
            logger.info("GroupOp change refused: the op is closed; reading status once a minute")
        return res

    # ------------------------------------------------------------------
    # Background Polling (20-30s Jitter)
    # ------------------------------------------------------------------
    def start_polling(self) -> None:
        with self.lock:
            if self._poll_thread and self._poll_thread.is_alive():
                return
            self._poll_stop.clear()
            self._poll_thread = threading.Thread(
                target=self._poll_loop,
                name="GroupOpPollThread",
                daemon=True,
            )
            self._poll_thread.start()
            logger.info("GroupOp background status polling started")

    def stop_polling(self) -> None:
        self._poll_stop.set()
        self._poll_wake.set()
        with self.lock:
            t = self._poll_thread
            self._poll_thread = None
        if t and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=1.5)
        logger.debug("GroupOp background status polling stopped")

    def set_view_active(self, active: bool) -> None:
        """The UI reports whether the Group Op tab is on screen, which sets how often status is read."""
        active = bool(active)
        with self.lock:
            if active == self._view_active:
                return
            self._view_active = active
        logger.debug("GroupOp view %s", "visible" if active else "hidden")
        if active:
            self._poll_wake.set()

    def _is_op_closed(self) -> bool:
        with self.lock:
            st = self.last_status or {}
            flag = str(st.get("status") or "").strip().upper()
            if flag:
                return flag == "CLOSED"
            if self._op_closed:
                return True
            # No status field from the server yet: an op closes itself once the build is complete
            totals = st.get("totals") or {}
            return (totals.get("remaining") == 0 and totals.get("in_flight") == 0
                    and not st.get("active_assignments"))

    def _poll_delay(self, res: Optional[Dict[str, Any]]) -> float:
        """Seconds until the next status read (intervals agreed with the GDR server's limits)."""
        with self.lock:
            active = self._view_active
        if res is not None and not res.get("ok"):
            if res.get("rate_limited"):
                return float(res.get("retry_after") or 10.0)
            # No such op: asking quickly would get this address held back
            return 60.0 if res.get("http_status") == 404 else 10.0
        if self._is_op_closed():
            return 60.0
        return (5.0 if active else 15.0) + random.uniform(0.0, 1.0)

    def _poll_loop(self) -> None:
        res: Optional[Dict[str, Any]] = None
        while not self._poll_stop.is_set():
            woken = self._poll_wake.wait(self._poll_delay(res))
            # A very short pause lets changes made together share one read
            if self._poll_stop.wait(0.3 if woken else 0.0):
                break
            self._poll_wake.clear()
            with self.lock:
                is_conn = self.connected
            if not is_conn:
                res = None
                continue
            res = self.fetch_status(quiet=True)
            if res.get("http_status") == 404:
                self._emit_state_update()  # so the UI can say the op was not found

    # ------------------------------------------------------------------
    # State & Operations
    # ------------------------------------------------------------------
    def get_state(self) -> Dict[str, Any]:
        with self.lock:
            alerts = list(self._pending_death_alerts)
            return {
                "connected": self.connected,
                "config": self.get_config(),
                "status": dict(self.last_status),
                "last_error": self.last_error,
                "last_poll_ts": self.last_poll_ts,
                "cmdr_capacities": dict(self.cmdr_capacities),
                "pending_death_alerts": alerts,
                "load_changes": self._load_changes(),
            }

    def _load_changes(self) -> Dict[str, List[Dict[str, Any]]]:
        """Assignments whose purchases include something not on the manifest (call with lock held)."""
        changes = {}
        for a in (self.last_status.get("my_assignments") or []):
            if not isinstance(a, dict):
                continue
            aid = str(a.get("id") or "").strip()
            bought = self._bought.get(aid)
            if not bought:
                continue
            manifest = {_norm_comm(m.get("commodity")) for m in (a.get("manifest") or []) if isinstance(m, dict)}
            if any(k not in manifest for k in bought):
                changes[aid] = [dict(v) for v in bought.values()]
        return changes

    def _track_purchase(self, cmdr: str, ev: Dict[str, Any]) -> str:
        """Record what was really bought for this commander's active assignment."""
        asn = self._find_my_assignment(cmdr, statuses=("CLAIMED", "IN_FLIGHT"))
        aid = str((asn or {}).get("id") or "").strip()
        if not aid:
            return ""
        key = _norm_comm(ev.get("Type") or ev.get("Type_Localised"))
        try:
            qty = int(ev.get("Count") or 0)
            ev_mid = int(ev.get("MarketID") or 0)
        except (TypeError, ValueError):
            return ""
        if not key or qty <= 0:
            return ""
        manifest = {_norm_comm(m.get("commodity")) for m in (asn.get("manifest") or []) if isinstance(m, dict)}
        assigned_mid = self._get_carrier_market_id(str(asn.get("callsign") or ""))
        # Only goods from the assigned carrier belong to the load (manifest goods if its market is unknown)
        if (assigned_mid and ev_mid != assigned_mid) or (not assigned_mid and key not in manifest):
            return ""
        if str(asn.get("status") or "").upper() == "CLAIMED":
            self._watched_loads.add(aid)
        name = str(ev.get("Type_Localised") or ev.get("Type") or "").strip()
        if name.islower():
            name = name.title()
        with self.lock:
            bought = self._bought.setdefault(aid, {})
            row = bought.get(key) or {"commodity": name, "qty": 0}
            row["qty"] += qty
            bought[key] = row
        if key not in manifest:
            logger.warning("GroupOp %s bought %d t of %r, not on assignment %s", cmdr, qty, name, aid)
        else:
            logger.debug("GroupOp %s bought %d t of %r for assignment %s", cmdr, qty, name, aid)
        self._emit_state_update()
        return aid

    def _op_commodity_name(self, key: str, asn: Dict[str, Any], fallback: str) -> str:
        """The server's own spelling of a commodity, where the op already names it."""
        with self.lock:
            needs = list(self.last_status.get("build_needs") or [])
        for row in list(asn.get("assigned") or []) + list(asn.get("manifest") or []) + needs:
            if isinstance(row, dict) and _norm_comm(row.get("commodity")) == key:
                return str(row.get("commodity"))
        return fallback

    def _send_load(self, cmdr: str, assignment_id: str, final: bool = False) -> None:
        """Tell the server the real load when it differs from the assignment.

        A wrong commodity or too much is sent at once. A smaller load may just be a hauler still
        buying, so it is sent when they leave the carrier (final).
        """
        aid = str(assignment_id or "")
        asn = self._find_my_assignment(cmdr, statuses=("CLAIMED", "IN_FLIGHT"))
        if not asn or str(asn.get("id") or "") != aid or aid not in self._watched_loads:
            return

        def totals(rows):
            out: Dict[str, int] = {}
            for row in rows or []:
                if isinstance(row, dict):
                    key = _norm_comm(row.get("commodity"))
                    out[key] = out.get(key, 0) + int(row.get("qty") or 0)
            return out

        with self.lock:
            bought = {k: dict(v) for k, v in (self._bought.get(aid) or {}).items()}
        load = {k: v["qty"] for k, v in bought.items()}
        if not load or load == totals(asn.get("manifest")):
            return
        assigned = totals(asn.get("assigned") or asn.get("manifest"))
        wrong = any(qty > assigned.get(key, 0) for key, qty in load.items())
        if not (final or wrong or aid in self._corrected_loads):
            return
        items = [{"commodity": self._op_commodity_name(k, asn, v["commodity"]), "qty": v["qty"]}
                 for k, v in bought.items()]
        self.pickup_assignment(cmdr, aid, items)

    def pop_death_alerts(self) -> List[Dict[str, Any]]:
        with self.lock:
            alerts = list(self._pending_death_alerts)
            self._pending_death_alerts.clear()
            return alerts

    def _emit_state_update(self) -> None:
        if self._on_state_update:
            try:
                self._on_state_update(self.get_state())
            except Exception as exc:
                logger.debug("GroupOp on_state_update callback failed: %s", exc)

    def _apply_status_response(self, res: Dict[str, Any], quiet: bool = False) -> bool:
        if not res or not res.get("ok"):
            err = str((res or {}).get("error") or "Failed to fetch Group Op status")
            with self.lock:
                self.last_error = err
            return False

        sig = json.dumps(res, sort_keys=True, default=str)
        with self.lock:
            if not self.connected:
                return False
            changed = sig != self.last_status_sig
            self.last_status = dict(res)
            self.last_status_sig = sig
            self.last_error = ""
            self.last_poll_ts = time.time()
        if changed:
            if not quiet:
                logger.info(
                    "GroupOp status updated: build=%r carriers=%d my_assignments=%d",
                    res.get("build_name") or "",
                    len(res.get("carriers") or []),
                    len(res.get("my_assignments") or []),
                )
            self._emit_state_update()
        return True

    def fetch_status(self, quiet: bool = False) -> Dict[str, Any]:
        with self.lock:
            op_code = str(self._config.get("op_code") or "").strip()
            discord_name = str(self._config.get("discord_name") or "").strip()
        if not op_code:
            return {"ok": False, "error": "Op Join Code is required."}
        params = {"op_code": op_code, "discord_name": discord_name}
        # Background polls with an admin code use the light admin view (no ended loads / audit);
        # explicit refreshes (quiet=False) fetch the full admin block.
        if quiet and self.get_role() == "admin":
            params["admin"] = "summary"
            logger.debug("GroupOp admin poll using admin=summary")
        res = self._do_get(params)
        self._apply_status_response(res, quiet=quiet)
        return res

    def connect_and_register(
        self,
        web_app_url: str,
        op_code: str,
        discord_name: str,
        cmdrs: List[Dict[str, Any]],
        claim_mode: str = "ALL",
    ) -> Dict[str, Any]:
        selected = [
            str(c.get("cmdr") or "").strip()
            for c in (cmdrs or [])
            if isinstance(c, dict) and c.get("active", True) and str(c.get("cmdr") or "").strip()
        ]
        overrides: Dict[str, int] = {}
        payload_cmdrs: List[Dict[str, Any]] = []
        for c in (cmdrs or []):
            if not isinstance(c, dict):
                continue
            cname = str(c.get("cmdr") or "").strip()
            if not cname:
                continue
            try:
                cap = max(1, int(c.get("cargo_capacity") or 784))
            except (TypeError, ValueError):
                cap = 784
            overrides[cname] = cap
            payload_cmdrs.append({
                "cmdr": cname,
                "cargo_capacity": cap,
                "active": bool(c.get("active", True)),
            })

        with self.lock:
            self._op_closed = False
        self.update_config({
            "web_app_url": web_app_url,
            "op_code": op_code,
            "discord_name": discord_name,
            "selected_cmdrs": selected,
            "cargo_overrides": overrides,
        })

        logger.info(
            "GroupOp connecting & registering roster: discord=%r cmdrs=%d op_code=%s",
            discord_name,
            len(payload_cmdrs),
            _mask_secret(op_code),
        )
        res = self._do_post({
            "action": "register",
            "discord_name": str(discord_name or "").strip(),
            "claim_mode": str(claim_mode or "ALL").upper(),
            "cmdrs": payload_cmdrs,
        })
        if not res.get("ok"):
            with self.lock:
                self.connected = False
                self.last_error = str(res.get("error") or "Registration failed.")
            self._emit_state_update()
            return res

        with self.lock:
            self.connected = True
            self.last_error = ""
        self.fetch_status(quiet=False)
        self.start_polling()
        self._emit_state_update()
        return res

    def disconnect(self) -> Dict[str, Any]:
        self.stop_polling()
        with self.lock:
            self.connected = False
            self.last_status = {}
            self.last_status_sig = ""
            self.last_error = ""
            self._pickup_inflight.clear()
        logger.info("GroupOp disconnected")
        self._emit_state_update()
        return {"ok": True}

    def claim_manifests(
        self,
        mode: str = "ALL",
        cmdrs: Optional[List[Dict[str, Any]]] = None,
        preferred_callsign: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self.lock:
            discord_name = str(self._config.get("discord_name") or "").strip()
            selected = list(self._config.get("selected_cmdrs") or [])
            overrides = dict(self._config.get("cargo_overrides") or {})
            caps = dict(self.cmdr_capacities)

        if cmdrs is None:
            cmdrs_payload = [
                {
                    "cmdr": cname,
                    "cargo_capacity": int(overrides.get(cname) or caps.get(cname) or 784),
                }
                for cname in selected
            ]
        else:
            cmdrs_payload = [
                {
                    "cmdr": str(c.get("cmdr") or "").strip(),
                    "cargo_capacity": max(1, int(c.get("cargo_capacity") or overrides.get(str(c.get("cmdr") or "").strip()) or 784)),
                }
                for c in cmdrs
                if isinstance(c, dict) and str(c.get("cmdr") or "").strip()
            ]

        if not cmdrs_payload:
            return {"ok": False, "error": "No active commanders selected to claim manifests."}

        body: Dict[str, Any] = {
            "action": "claim",
            "discord_name": discord_name,
            "mode": str(mode or "ALL").upper(),
            "cmdrs": cmdrs_payload,
        }
        if preferred_callsign:
            body["preferred_callsign"] = str(preferred_callsign).strip().upper()

        logger.info(
            "GroupOp claiming manifests: mode=%s ships=%d preferred=%s",
            body["mode"],
            len(cmdrs_payload),
            body.get("preferred_callsign") or "Auto",
        )
        res = self._do_post(body)
        if res.get("ok"):
            new_assignments = res.get("assignments") or []
            logger.info(
                "GroupOp claim succeeded: %d assigned, %d skipped",
                len(new_assignments),
                len(res.get("skipped") or []),
            )
            for asn in new_assignments:
                if not isinstance(asn, dict):
                    continue
                items = asn.get("manifest") or asn.get("items") or []
                logger.debug(
                    "GroupOp claim assignment: cmdr=%r carrier=%s status=%s lines=%d total_t=%s expires_at=%s",
                    asn.get("cmdr"),
                    asn.get("callsign") or asn.get("carrier"),
                    asn.get("status"),
                    len(items) if isinstance(items, list) else 0,
                    sum(int(i.get("qty", 0) or 0) for i in items if isinstance(i, dict)) if isinstance(items, list) else "?",
                    asn.get("expires_at"),
                )
            for sk in res.get("skipped") or []:
                logger.debug("GroupOp claim skipped: %s", sk)
            self._merge_local_assignments(new_assignments)
        else:
            with self.lock:
                self.last_error = str(res.get("error") or "Claim failed.")
            self._emit_state_update()
        return res

    def pickup_assignment(
        self, cmdr: str, assignment_id: str, items: Optional[List[Dict[str, Any]]] = None
    ) -> Dict[str, Any]:
        c_name = str(cmdr or "").strip()
        aid = str(assignment_id or "").strip()
        if not c_name or not aid:
            return {"ok": False, "error": "cmdr and assignment_id are required."}
        logger.info("GroupOp pickup: cmdr=%r assignment=%s items=%s", c_name, aid,
                    ", ".join(f"{i['commodity']} {i['qty']}" for i in items) if items else "as assigned")
        body: Dict[str, Any] = {"action": "pickup", "cmdr": c_name, "assignment_id": aid}
        if items:
            body["items"] = items
        self._watched_loads.add(aid)
        res = self._do_post(body)
        if res.get("ok"):
            self._update_local_assignment_status(aid, "IN_FLIGHT")
            if items:
                self._corrected_loads.add(aid)
                logger.info("GroupOp pickup load accepted: assignment=%s changed=%s", aid, res.get("changed"))
                if isinstance(res.get("assignment"), dict):
                    self._merge_local_assignments([res["assignment"]])
        elif items:
            logger.warning("GroupOp pickup load refused for %s: %s", aid, res.get("error"))
        return res

    def deliver_assignment(
        self,
        cmdr: str,
        assignment_id: str,
        cargo_capacity: Optional[int] = None,
        items: Optional[List[Dict[str, Any]]] = None,
        auto_claim_next: Optional[bool] = None,
    ) -> Dict[str, Any]:
        c_name = str(cmdr or "").strip()
        aid = str(assignment_id or "").strip()
        with self.lock:
            discord_name = str(self._config.get("discord_name") or "").strip()
            overrides = dict(self._config.get("cargo_overrides") or {})
            caps = dict(self.cmdr_capacities)
            if auto_claim_next is None:
                auto_claim_next = bool(self._config.get("auto_claim_on_deliver", True))

        cap = int(cargo_capacity or overrides.get(c_name) or caps.get(c_name) or 784)
        clean_items = []
        for it in (items or []):
            if not isinstance(it, dict):
                continue
            comm = str(it.get("commodity") or "").strip()
            try:
                qty = int(it.get("qty", 0))
            except (TypeError, ValueError):
                qty = 0
            if comm and qty > 0:
                clean_items.append({"commodity": comm, "qty": qty})

        logger.info(
            "GroupOp deliver: cmdr=%r assignment=%s items=%d auto_claim_next=%s",
            c_name,
            aid,
            len(clean_items),
            bool(auto_claim_next),
        )
        res = self._do_post({
            "action": "deliver",
            "discord_name": discord_name,
            "cmdr": c_name,
            "assignment_id": aid,
            "cargo_capacity": cap,
            "items": clean_items,
            "auto_claim_next": bool(auto_claim_next),
        })
        if res.get("ok"):
            logger.debug(
                "GroupOp deliver response: delivered_qty=%s next_assignments=%d keys=%s",
                res.get("delivered_qty"),
                len(res.get("next_assignments") or []),
                sorted(res.keys()),
            )
            self._remove_local_assignment(aid)
            next_list = res.get("next_assignments") or []
            if next_list:
                self._merge_local_assignments(next_list)
        return res

    def release_assignment(self, cmdr: Optional[str] = None) -> Dict[str, Any]:
        with self.lock:
            discord_name = str(self._config.get("discord_name") or "").strip()
        body: Dict[str, Any] = {
            "action": "release",
            "discord_name": discord_name,
        }
        if cmdr:
            body["cmdr"] = str(cmdr).strip()
        logger.info("GroupOp release: cmdr=%r", body.get("cmdr") or "ALL")
        res = self._do_post(body)
        if res.get("ok"):
            with self.lock:
                self.last_status_sig = ""
            self._emit_state_update()
        return res

    # ------------------------------------------------------------------
    # Organizer / admin role (admin join code + valid X-Api-Key required)
    # Server shapes proposed by Project Management; the server enforces roles.
    # ------------------------------------------------------------------
    def get_role(self) -> str:
        with self.lock:
            return str((self.last_status or {}).get("role") or "member").lower()

    def _admin_post(self, body: Dict[str, Any], label: str) -> Dict[str, Any]:
        if self.get_role() != "admin":
            logger.warning("GroupOp %s refused locally: connected code is not an admin code", label)
            return {"ok": False, "error": "This connection is not using an admin code."}
        with self.lock:
            has_key = bool(str(self._api_key or "").strip())
        if not has_key:
            logger.warning("GroupOp %s refused locally: admin actions need an Atlas API key", label)
            return {"ok": False, "error": "Admin actions need an Atlas API key (set it in Setup)."}
        res = self._do_post(body)
        if res.get("ok"):
            logger.info("GroupOp %s ok: applied=%s released=%s", label, res.get("applied"), res.get("released"))
            with self.lock:
                self.last_status_sig = ""
            self.fetch_status(quiet=True)
            self._emit_state_update()
        else:
            logger.warning("GroupOp %s failed: %s", label, res.get("error"))
        return res

    def create_op(self, spec: Dict[str, Any], web_app_url: str = "") -> Dict[str, Any]:
        """DRAFT create_op call. Needs an Atlas API key whose commander holds "Group ops (temporary)".

        The response carries the member and admin codes ONCE. They are returned to the caller for display
        only: never logged, never stored in config or in last_status.
        """
        sp = dict(spec or {})
        body: Dict[str, Any] = {"action": "create_op"}
        try:
            name = str(sp.get("build_name") or "").strip()
            if not 1 <= len(name) <= 80:
                return {"ok": False, "error": "Build name is required (1-80 characters)."}
            body["build_name"] = name
            body["test"] = bool(sp.get("test"))
            res_list = []
            seen = set()
            for r in (sp.get("resources") or []):
                c = str((r or {}).get("commodity") or "").strip()
                if not c:
                    continue
                if c.lower() in seen:
                    return {"ok": False, "error": f"Commodity '{c}' is listed twice."}
                seen.add(c.lower())
                q = int((r or {}).get("required"))
                if not 0 <= q <= 100_000_000:
                    return {"ok": False, "error": f"Required for {c} must be 0-100,000,000."}
                res_list.append({"commodity": c, "required": q})
            if not 1 <= len(res_list) <= 100:
                return {"ok": False, "error": "Add 1-100 commodities with a required amount."}
            body["resources"] = res_list
            cars = []
            cs_seen = set()
            for c in (sp.get("carriers") or []):
                c = c or {}
                cs = str(c.get("callsign") or "").strip().upper()
                if not re.fullmatch(r"[A-Z0-9-]{3,16}", cs):
                    return {"ok": False, "error": f"Carrier callsign '{cs}' must be 3-16 letters, digits or dashes."}
                if cs in cs_seen:
                    return {"ok": False, "error": f"Carrier {cs} is listed twice."}
                cs_seen.add(cs)
                tier = str(c.get("tier") or "PRIMARY").strip().upper()
                if tier not in ("PRIMARY", "BACKUP"):
                    return {"ok": False, "error": f"Carrier {cs}: tier must be PRIMARY or BACKUP."}
                entry: Dict[str, Any] = {"name": str(c.get("name") or cs).strip()[:80] or cs, "callsign": cs, "tier": tier}
                mid = c.get("market_id")
                if mid not in (None, "", 0, "0"):
                    entry["market_id"] = int(mid)
                st = []
                st_seen = set()
                for line in (c.get("stock") or []):
                    k = str((line or {}).get("commodity") or "").strip()
                    if not k:
                        continue
                    if k.lower() in st_seen:
                        return {"ok": False, "error": f"Carrier {cs}: stock lists '{k}' twice."}
                    st_seen.add(k.lower())
                    q = int((line or {}).get("qty"))
                    if not 0 <= q <= 60000:
                        return {"ok": False, "error": f"Carrier {cs}: stock for {k} must be 0-60,000."}
                    st.append({"commodity": k, "qty": q})
                entry["stock"] = st
                cars.append(entry)
            if not 1 <= len(cars) <= 30:
                return {"ok": False, "error": "Add 1-30 carriers."}
            if not any(c["tier"] == "PRIMARY" for c in cars):
                return {"ok": False, "error": "At least one carrier must be PRIMARY."}
            body["carriers"] = cars
            if sp.get("lease_minutes") not in (None, ""):
                v = int(sp["lease_minutes"])
                if not 1 <= v <= 240:
                    return {"ok": False, "error": "Claim lease must be 1-240 minutes."}
                body["lease_minutes"] = v
            if "inflight_minutes" in sp:
                v = sp["inflight_minutes"]
                if v in (None, "", 0, "0"):
                    body["inflight_minutes"] = None
                else:
                    v = int(v)
                    if not 1 <= v <= 1440:
                        return {"ok": False, "error": "In-flight lease must be blank (never) or 1-1440 minutes."}
                    body["inflight_minutes"] = v
            if sp.get("pack"):
                pack_val = str(sp["pack"]).strip().lower()
                if pack_val not in ("single_first", "mixed", "greedy"):
                    return {"ok": False, "error": "Pack must be single_first, mixed or greedy."}
                body["pack"] = pack_val
            for k in ("tail_packing", "spread_players", "require_key"):
                if k in sp:
                    body[k] = bool(sp[k])
            bu = str(sp.get("build_url") or "").strip()
            if bu:
                if not bu.lower().startswith("https://ravencolonial.com/") or len(bu) > 200:
                    return {"ok": False, "error": "Build link must start with https://ravencolonial.com/ and be at most 200 characters."}
                body["build_url"] = bu
            note = str(sp.get("note") or "").strip()
            if note:
                body["note"] = note[:500]
            hook = str(sp.get("webhook") or "").strip()
            if hook:
                if not re.match(r"^https://(?:www\.|canary\.|ptb\.)?(?:discord|discordapp)\.com/api/(?:v\d+/)?webhooks/\S+$", hook, re.IGNORECASE):
                    return {"ok": False, "error": "Webhook must be a Discord webhook address (https://discord.com/api/webhooks/...)."}
                body["webhook"] = hook  # sealed by the server; never logged or shown again
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error": f"Invalid number in the form: {exc}"}

        with self.lock:
            has_key = bool(str(self._api_key or "").strip())
            url = str(web_app_url or self._config.get("web_app_url") or "").strip()
        url = url or DEFAULT_GROUP_OP_CONFIG["web_app_url"]
        if not has_key:
            logger.warning("GroupOp create_op refused locally: no Atlas API key set")
            return {"ok": False, "error": "Creating an op needs an Atlas API key (set it in Setup)."}
        logger.info(
            "GroupOp create_op: name=%r test=%s resources=%d carriers=%d pack=%s",
            body["build_name"], body["test"], len(body["resources"]), len(body["carriers"]), body.get("pack", "(default)"),
        )
        res = self._request_json("POST", url, body, max_retries=1)
        res = self._explain_create_error(res)
        # Never log the codes. Log only the outcome.
        if res.get("ok"):
            logger.info("GroupOp create_op ok: op_id=%s test=%s open_ops=%s/%s (codes returned to UI only)",
                        res.get("op_id"), res.get("test"), res.get("open_ops"), res.get("max_open_ops"))
        else:
            logger.warning("GroupOp create_op failed: %s", res.get("error"))
        return res

    @staticmethod
    def _explain_create_error(res: Dict[str, Any]) -> Dict[str, Any]:
        """Add a plain hint for the known create_op refusals (the server error text is kept)."""
        if res.get("ok"):
            return res
        err = str(res.get("error") or "")
        low = err.lower()
        hint = ""
        if "invalid api key" in low:
            hint = "Your Atlas API key was not accepted (wrong or revoked). Check it in Setup."
        elif "needs an atlas api key" in low:
            hint = "No Atlas API key is set. Add yours in Setup."
        elif "may not create group ops" in low:
            hint = "This key's commander does not have the \"Group ops (temporary)\" permission, or the key is not a commander key, or the commander is banned. Ask an owner."
        elif "open ops" in low:
            hint = "Close one of your open ops first (Admin Panel > Close op)."
        elif res.get("rate_limited") or "too many" in low:
            hint = "Creating ops is limited to 10 per hour. Wait a while and try again."
        if hint:
            res = dict(res)
            res["hint"] = hint
        return res

    def admin_close_op(self, reason: str = "") -> Dict[str, Any]:
        body: Dict[str, Any] = {"action": "close_op"}
        r = str(reason or "").strip()
        if r:
            body["reason"] = r[:200]
        return self._admin_post(body, "close_op")

    def admin_set_params(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Send only validated fields; the server re-validates and applies none on error."""
        p = dict(params or {})
        clean: Dict[str, Any] = {}
        try:
            if "claim_lease_minutes" in p:
                v = int(p["claim_lease_minutes"])
                if not 1 <= v <= 240:
                    return {"ok": False, "error": "claim_lease_minutes must be 1-240."}
                clean["claim_lease_minutes"] = v
            if "inflight_lease_minutes" in p:
                v = p["inflight_lease_minutes"]
                if v in (None, "", 0, "0"):
                    clean["inflight_lease_minutes"] = None
                else:
                    v = int(v)
                    if not 1 <= v <= 1440:
                        return {"ok": False, "error": "inflight_lease_minutes must be blank (never) or 1-1440."}
                    clean["inflight_lease_minutes"] = v
            if "pack" in p:
                if str(p["pack"]).lower() not in ("single_first", "mixed", "greedy"):
                    return {"ok": False, "error": "pack must be single_first, mixed or greedy."}
                clean["pack"] = str(p["pack"]).lower()
            if "tail_packing" in p:
                clean["tail_packing"] = bool(p["tail_packing"])
            if "spread_players" in p:
                clean["spread_players"] = bool(p["spread_players"])
            if "targets" in p:
                tg = []
                seen_tg = set()
                for t in p["targets"] or []:
                    cname = str(t.get("commodity") or "").strip()
                    if not cname or cname.lower() in seen_tg:
                        return {"ok": False, "error": "targets need unique non-empty commodity names."}
                    seen_tg.add(cname.lower())
                    req = int(t.get("required"))
                    if not 0 <= req <= 100000000:
                        return {"ok": False, "error": "target required must be 0-100000000."}
                    tg.append({"commodity": cname, "required": req})
                clean["targets"] = tg
            if "carriers" in p:
                cs = []
                if len(p["carriers"] or []) > 30:
                    return {"ok": False, "error": "carriers: at most 30 per op."}
                for c in p["carriers"] or []:
                    cs_name = str(c.get("callsign") or "").strip().upper()
                    if not 3 <= len(cs_name) <= 16 or not all(ch.isalnum() or ch == "-" for ch in cs_name):
                        return {"ok": False, "error": "carrier callsign must be 3-16 letters, digits or dashes."}
                    entry: Dict[str, Any] = {"callsign": cs_name}
                    if c.get("remove"):
                        entry["remove"] = True
                    else:
                        if c.get("tier") not in (None, ""):
                            tier = str(c.get("tier")).upper()
                            if tier not in ("PRIMARY", "BACKUP"):
                                return {"ok": False, "error": "carrier tier must be PRIMARY or BACKUP."}
                            entry["tier"] = tier
                        if c.get("name"):
                            entry["name"] = str(c["name"]).strip()[:64]
                        if "active" in c:
                            entry["active"] = bool(c["active"])
                        if c.get("market_id") not in (None, ""):
                            entry["market_id"] = int(c["market_id"])
                    cs.append(entry)
                clean["carriers"] = cs
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error": f"Invalid parameter value: {exc}"}
        if not clean:
            return {"ok": False, "error": "No parameters to change."}
        logger.info("GroupOp admin set_params: fields=%s", sorted(clean.keys()))
        return self._admin_post({"action": "set_params", "params": clean}, "set_params")

    def admin_set_stock(self, stock: List[Dict[str, Any]], mode: str = "replace") -> Dict[str, Any]:
        """Non-destructive carrier stock change (admin code + key). mode: replace | add."""
        mode = str(mode or "replace").lower()
        if mode not in ("replace", "add"):
            return {"ok": False, "error": "mode must be replace or add."}
        clean: List[Dict[str, Any]] = []
        seen = set()
        for c in stock or []:
            cs_name = str(c.get("callsign") or "").strip().upper()
            if not cs_name or cs_name in seen:
                return {"ok": False, "error": "stock needs a unique callsign per carrier."}
            seen.add(cs_name)
            lines, seen_c = [], set()
            for s in c.get("stock") or []:
                name = str(s.get("commodity") or "").strip()
                try:
                    q = int(s.get("qty"))
                except (TypeError, ValueError):
                    return {"ok": False, "error": "stock qty must be a whole number."}
                if not name or name.lower() in seen_c or not 0 <= q <= 60000:
                    return {"ok": False, "error": "stock lines need a unique commodity and qty 0-60000."}
                seen_c.add(name.lower())
                lines.append({"commodity": name, "qty": q})
            clean.append({"callsign": cs_name, "stock": lines})
        if not clean:
            return {"ok": False, "error": "No stock to set."}
        logger.info("GroupOp admin set_stock: mode=%s carriers=%d", mode, len(clean))
        return self._admin_post({"action": "set_stock", "mode": mode, "stock": clean}, "set_stock")

    def admin_reset_test(self, stock: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """Reset a TEST op (server refuses with 409 on a real op). Optional per-carrier stock replacement."""
        body: Dict[str, Any] = {"action": "reset_test"}
        if stock:
            clean: List[Dict[str, Any]] = []
            seen_cs = set()
            for c in stock:
                cs_name = str(c.get("callsign") or "").strip().upper()
                if not cs_name or cs_name in seen_cs:
                    return {"ok": False, "error": "stock needs a unique callsign per carrier."}
                seen_cs.add(cs_name)
                lines, seen_c = [], set()
                for s in (c.get("stock") or []):
                    cname = str(s.get("commodity") or "").strip()
                    try:
                        q = int(s.get("qty"))
                    except (TypeError, ValueError):
                        return {"ok": False, "error": "stock qty must be a whole number."}
                    if not cname or cname.lower() in seen_c or not 0 <= q <= 60000:
                        return {"ok": False, "error": "stock lines need a unique commodity and qty 0-60000."}
                    seen_c.add(cname.lower())
                    lines.append({"commodity": cname, "qty": q})
                clean.append({"callsign": cs_name, "stock": lines})
            body["stock"] = clean
        logger.warning("GroupOp admin reset_test requested (restock carriers=%d)", len(body.get("stock") or []))
        return self._admin_post(body, "reset_test")

    def admin_release(self, assignment_id: Optional[str] = None, discord_name: Optional[str] = None, cmdr: Optional[str] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"action": "admin_release"}
        if assignment_id:
            body["assignment_id"] = str(assignment_id)
        elif discord_name:
            body["discord_name"] = str(discord_name)
            if cmdr:
                body["cmdr"] = str(cmdr)
        else:
            return {"ok": False, "error": "assignment_id or discord_name is required."}
        logger.info("GroupOp admin release: assignment=%s discord=%s", assignment_id, bool(discord_name))
        return self._admin_post(body, "admin_release")

    def admin_reassign(self, assignment_id: str, to_callsign: Optional[str] = None) -> Dict[str, Any]:
        aid = str(assignment_id or "").strip()
        if not aid:
            return {"ok": False, "error": "assignment_id is required."}
        body: Dict[str, Any] = {"action": "admin_reassign", "assignment_id": aid}
        if to_callsign:
            body["to_callsign"] = str(to_callsign).strip().upper()
        logger.info("GroupOp admin reassign: assignment=%s to=%s", aid, body.get("to_callsign") or "auto")
        return self._admin_post(body, "admin_reassign")

    def emergency_drop(
        self,
        cmdrs: List[str],
        cargo_picked_up: bool,
        reason: str,
        auto_reclaim: bool = False,
        reclaim_cmdrs: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        with self.lock:
            discord_name = str(self._config.get("discord_name") or "").strip()
            overrides = dict(self._config.get("cargo_overrides") or {})
            caps = dict(self.cmdr_capacities)

        clean_cmdrs = [str(c).strip() for c in (cmdrs or []) if str(c).strip()]
        body: Dict[str, Any] = {
            "action": "emergency_drop",
            "discord_name": discord_name,
            "cmdrs": clean_cmdrs,
            "cargo_picked_up": bool(cargo_picked_up),
            "reason": str(reason or "").strip() or "Emergency Drop",
            "auto_reclaim": bool(auto_reclaim),
        }
        if auto_reclaim:
            if reclaim_cmdrs is not None:
                body["reclaim_cmdrs"] = reclaim_cmdrs
            else:
                body["reclaim_cmdrs"] = [
                    {
                        "cmdr": c,
                        "cargo_capacity": int(overrides.get(c) or caps.get(c) or 784),
                    }
                    for c in clean_cmdrs
                ]

        logger.warning(
            "GroupOp emergency_drop: cmdrs=%s picked_up=%s auto_reclaim=%s reason=%r",
            clean_cmdrs,
            bool(cargo_picked_up),
            bool(auto_reclaim),
            body["reason"],
        )
        res = self._do_post(body)
        if res.get("ok"):
            drop_set = {c.lower() for c in clean_cmdrs}
            with self.lock:
                cur = list(self.last_status.get("my_assignments") or [])
                self.last_status["my_assignments"] = [
                    a for a in cur
                    if not (isinstance(a, dict) and str(a.get("cmdr") or "").strip().lower() in drop_set)
                ]
                self.last_status_sig = ""
            repl = res.get("replacement_assignments") or []
            if repl:
                self._merge_local_assignments(repl)
            else:
                self._emit_state_update()
        return res

    def reconcile_depot(self, resources: List[Dict[str, Any]], force: bool = False) -> Dict[str, Any]:
        now = time.time()
        with self.lock:
            if not self.connected:
                return {"ok": False, "skipped": "not_connected"}
            if not force and (now - self._last_reconcile_ts) < 60.0:
                return {"ok": True, "throttled": True}
            self._last_reconcile_ts = now

        clean_res = []
        for r in (resources or []):
            if not isinstance(r, dict):
                continue
            comm = str(r.get("commodity") or "").strip()
            if not comm:
                continue
            try:
                req_amt = int(r.get("required") or 0)
                prov_amt = int(r.get("provided") or 0)
            except (TypeError, ValueError):
                continue
            clean_res.append({
                "commodity": comm,
                "required": req_amt,
                "provided": prov_amt,
            })
        if not clean_res:
            return {"ok": False, "error": "No depot resources to reconcile."}

        logger.info("GroupOp reconciling depot: %d resource entries", len(clean_res))
        res = self._do_post({
            "action": "reconcile_depot",
            "resources": clean_res,
        })
        if res.get("ok"):
            with self.lock:
                self.last_status_sig = ""
            self._emit_state_update()
        return res

    # ------------------------------------------------------------------
    # Local Assignment Helpers
    # ------------------------------------------------------------------
    def _find_my_assignment(self, cmdr: str, statuses: Optional[Tuple[str, ...]] = None) -> Optional[Dict[str, Any]]:
        target = str(cmdr or "").strip().lower()
        if not target:
            return None
        with self.lock:
            my_list = self.last_status.get("my_assignments") or []
            for a in my_list:
                if not isinstance(a, dict):
                    continue
                if str(a.get("cmdr") or "").strip().lower() != target:
                    continue
                st = str(a.get("status") or "").strip().upper()
                if statuses and st not in statuses:
                    continue
                return dict(a)
        return None

    def _get_carrier_market_id(self, callsign: str) -> Optional[int]:
        cs = str(callsign or "").strip().upper()
        if not cs:
            return None
        with self.lock:
            for c in (self.last_status.get("carriers") or []):
                if isinstance(c, dict) and str(c.get("callsign") or "").strip().upper() == cs:
                    try:
                        mid = int(c.get("market_id") or 0)
                        return mid if mid > 0 else None
                    except (TypeError, ValueError):
                        return None
        return None

    def _merge_local_assignments(self, new_items: List[Dict[str, Any]]) -> None:
        if not new_items:
            return
        with self.lock:
            cur = list(self.last_status.get("my_assignments") or [])
            by_cmdr = {
                str(a.get("cmdr") or "").strip().lower(): a
                for a in cur
                if isinstance(a, dict) and a.get("cmdr")
            }
            for item in new_items:
                if isinstance(item, dict) and item.get("cmdr"):
                    by_cmdr[str(item["cmdr"]).strip().lower()] = dict(item)
            self.last_status["my_assignments"] = list(by_cmdr.values())
            self.last_status_sig = ""
        self._emit_state_update()

    def _update_local_assignment_status(self, assignment_id: str, new_status: str) -> None:
        with self.lock:
            cur = list(self.last_status.get("my_assignments") or [])
            for a in cur:
                if isinstance(a, dict) and str(a.get("id") or "") == str(assignment_id):
                    a["status"] = new_status
            self.last_status["my_assignments"] = cur
            self.last_status_sig = ""
        self._emit_state_update()

    def _remove_local_assignment(self, assignment_id: str) -> None:
        with self.lock:
            cur = list(self.last_status.get("my_assignments") or [])
            self.last_status["my_assignments"] = [
                a for a in cur if not (isinstance(a, dict) and str(a.get("id") or "") == str(assignment_id))
            ]
            self.last_status_sig = ""
        self._emit_state_update()

    # ------------------------------------------------------------------
    # Live Journal & Companion File Hooks (is_live=True ONLY)
    # ------------------------------------------------------------------
    def on_journal_event(
        self,
        ev: Dict[str, Any],
        folder: str = "",
        cmdr_name: str = "",
        is_live: bool = False,
    ) -> None:
        """Process a single journal event. Historical/startup lines (is_live=False) are ignored."""
        if not is_live or not isinstance(ev, dict):
            return

        ev_name = str(ev.get("event") or "").strip()
        cmdr = str(cmdr_name or ev.get("Commander") or ev.get("Name") or "").strip()
        if folder and cmdr:
            with self.lock:
                self.cmdr_last_folder[folder] = cmdr

        if ev_name == "Loadout":
            cap = ev.get("CargoCapacity")
            if cmdr and cap is not None:
                try:
                    cap_i = int(cap)
                    if cap_i > 0:
                        with self.lock:
                            self.cmdr_capacities[cmdr] = cap_i
                        logger.debug("GroupOp updated Loadout capacity for %r: %d t", cmdr, cap_i)
                except (TypeError, ValueError):
                    pass
            return

        if ev_name == "Docked":
            if cmdr:
                try:
                    mid = int(ev.get("MarketID") or 0) or None
                except (TypeError, ValueError):
                    mid = None
                st_name = str(ev.get("StationName") or "").strip()
                with self.lock:
                    self.cmdr_docked_market[cmdr] = (mid, st_name)
            return

        with self.lock:
            is_conn = self.connected
        if not is_conn or not cmdr:
            return

        if ev_name == "Undocked":
            asn = self._find_my_assignment(cmdr, statuses=("CLAIMED", "IN_FLIGHT"))
            if asn:
                docked_mid, _ = self.cmdr_docked_market.get(cmdr, (None, ""))
                try:
                    left_mid = int(ev.get("MarketID") or 0) or docked_mid
                except (TypeError, ValueError):
                    left_mid = docked_mid
                assigned_mid = self._get_carrier_market_id(str(asn.get("callsign") or ""))
                if not (assigned_mid and left_mid and assigned_mid != left_mid):
                    self._send_load(cmdr, str(asn.get("id") or ""), final=True)
            return

        if ev_name == "MarketBuy":
            tracked = self._track_purchase(cmdr, ev)
            if tracked:
                self._send_load(cmdr, tracked)
            asn = self._find_my_assignment(cmdr, statuses=("CLAIMED",))
            if not asn:
                return
            aid = str(asn.get("id") or "").strip()
            if not aid:
                return
            bought_norm = _norm_comm(ev.get("Type") or ev.get("Type_Localised"))
            manifest_norms = {
                _norm_comm(m.get("commodity"))
                for m in (asn.get("manifest") or [])
                if isinstance(m, dict)
            }
            docked_mid, _ = self.cmdr_docked_market.get(cmdr, (None, ""))
            try:
                ev_mid = int(ev.get("MarketID") or 0) or docked_mid
            except (TypeError, ValueError):
                ev_mid = docked_mid
            assigned_mid = self._get_carrier_market_id(str(asn.get("callsign") or ""))

            matches_manifest = bool(bought_norm and bought_norm in manifest_norms)
            matches_carrier = bool(assigned_mid and ev_mid and assigned_mid == ev_mid)
            if matches_manifest or matches_carrier:
                with self.lock:
                    if aid in self._pickup_inflight:
                        return
                    self._pickup_inflight.add(aid)
                try:
                    self.pickup_assignment(cmdr, aid)
                finally:
                    with self.lock:
                        self._pickup_inflight.discard(aid)
            return

        if ev_name == "ColonisationContribution":
            asn = self._find_my_assignment(cmdr, statuses=("IN_FLIGHT", "CLAIMED"))
            if not asn:
                return
            aid = str(asn.get("id") or "").strip()
            if not aid:
                return
            items = []
            for contrib in (ev.get("Contributions") or []):
                if not isinstance(contrib, dict):
                    continue
                cname = str(contrib.get("Name_Localised") or contrib.get("Name") or "").strip()
                if not cname:
                    continue
                # Normalize $steel_name; -> Steel if Localised wasn't provided
                if cname.startswith("$") and cname.lower().endswith("_name;"):
                    cname = cname[1:-6].replace("_", " ").title()
                try:
                    qty = int(contrib.get("Amount") or 0)
                except (TypeError, ValueError):
                    qty = 0
                if qty > 0:
                    items.append({"commodity": cname, "qty": qty})
            if items:
                self.deliver_assignment(cmdr=cmdr, assignment_id=aid, items=items)
            return

        if ev_name == "ColonisationConstructionDepot":
            resources = []
            for r in (ev.get("ResourcesRequired") or []):
                if not isinstance(r, dict):
                    continue
                cname = str(r.get("Name_Localised") or r.get("Name") or "").strip()
                if not cname:
                    continue
                if cname.startswith("$") and cname.lower().endswith("_name;"):
                    cname = cname[1:-6].replace("_", " ").title()
                try:
                    req_amt = int(r.get("RequiredAmount") or 0)
                    prov_amt = int(r.get("ProvidedAmount") or 0)
                except (TypeError, ValueError):
                    continue
                resources.append({
                    "commodity": cname,
                    "required": req_amt,
                    "provided": prov_amt,
                })
            if resources:
                self.reconcile_depot(resources)
            return

        if ev_name == "Died":
            asn = self._find_my_assignment(cmdr, statuses=("IN_FLIGHT",))
            if not asn:
                return
            alert = {
                "cmdr": cmdr,
                "assignment": asn,
                "cargo_picked_up": True,
                "reason": "Ship Destroyed (auto-detected)",
                "detected_at": time.time(),
            }
            logger.warning("GroupOp auto-death detected for IN_FLIGHT cmdr=%r assignment=%s", cmdr, asn.get("id"))
            with self.lock:
                self._pending_death_alerts.append(alert)
            if self._on_death_detected:
                try:
                    self._on_death_detected(alert)
                except Exception as exc:
                    logger.debug("GroupOp on_death_detected callback failed: %s", exc)

    def on_cargo_file(
        self,
        cargo_data: Dict[str, Any],
        folder: str = "",
        cmdr_name: str = "",
        is_live: bool = False,
    ) -> None:
        """Check live Cargo.json inventory to trigger pickup for CLAIMED assignments."""
        if not is_live or not isinstance(cargo_data, dict):
            return
        with self.lock:
            is_conn = self.connected
            cmdr = str(cmdr_name or (self.cmdr_last_folder.get(folder) if folder else "") or "").strip()
        if not is_conn or not cmdr:
            return

        asn = self._find_my_assignment(cmdr, statuses=("CLAIMED",))
        if not asn:
            return
        aid = str(asn.get("id") or "").strip()
        if not aid:
            return

        manifest_norms = {
            _norm_comm(m.get("commodity"))
            for m in (asn.get("manifest") or [])
            if isinstance(m, dict)
        }
        inv_norms = set()
        for it in (cargo_data.get("Inventory") or []):
            if not isinstance(it, dict):
                continue
            try:
                cnt = int(it.get("Count") or 0)
            except (TypeError, ValueError):
                cnt = 0
            if cnt > 0:
                inv_norms.add(_norm_comm(it.get("Name")))
        if not (manifest_norms & inv_norms):
            return

        docked_mid, _ = self.cmdr_docked_market.get(cmdr, (None, ""))
        assigned_mid = self._get_carrier_market_id(str(asn.get("callsign") or ""))
        if assigned_mid and docked_mid and assigned_mid != docked_mid:
            return

        with self.lock:
            if aid in self._pickup_inflight:
                return
            self._pickup_inflight.add(aid)
        try:
            self.pickup_assignment(cmdr, aid)
        finally:
            with self.lock:
                self._pickup_inflight.discard(aid)
