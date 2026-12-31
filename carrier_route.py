"""Carrier routes plotted in Atlas, read from the GDN (spec entry 28).

The app calls view() while the dashboard is on screen. That starts one reader per
commander: a waiting request where a route exists, an ordinary one a minute where
none does. Readers stop when the dashboard is no longer shown, unless the next
system is to be copied after each jump.
"""

import hashlib
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)

ROUTE_URL = "https://gdr.projectgaltea.org/api/enhanced/carrier-route"
WAIT_S = 25
TIMEOUT_S = 40
NO_ROUTE_GAP_S = 60.0
MIN_GAP_S = 5.0          # never ask again sooner than this after a quick answer
VIEW_TTL_S = 15.0        # the dashboard counts as shown this long after view()
NOT_LINKED_S = 3600.0


def _epoch(text: Any) -> float:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _retry_after(headers: Any, fallback: float = 60.0) -> float:
    try:
        return max(1.0, float(headers.get("Retry-After")))
    except (AttributeError, TypeError, ValueError):
        return fallback


def parse_carrier(carrier: Dict[str, Any], server_offset: float) -> Optional[Dict[str, Any]]:
    """What the card shows. server_offset is the PC's clock minus the server's."""
    market_id = carrier.get("marketId")
    route = carrier.get("route")
    if not market_id or not isinstance(route, dict):
        return None
    current = carrier.get("current") or {}
    nxt = carrier.get("next") or {}
    left = carrier.get("left") or {}
    tritium = carrier.get("tritium") or {}
    departs = _epoch(nxt.get("departsAt")) if nxt.get("requested") else 0.0
    return {
        "market_id": str(market_id),
        "callsign": str(carrier.get("callsign") or ""),
        "route_id": str(route.get("id") or ""),
        "destination": str(route.get("to") or ""),
        "arrived": bool(route.get("arrived")),
        "off": bool(current.get("off")),
        "unconfirmed": current.get("confirmed") is False,
        "current_n": current.get("n"),
        "next_system": str(nxt.get("system") or ""),
        "departs_ts": departs + server_offset if departs else 0.0,
        "departs_utc": str(nxt.get("departsAt") or "")[11:16] if departs else "",
        "left_jumps": left.get("jumps"),
        "left_ly": left.get("distance"),
        "tritium_tank": tritium.get("tank"),
        "tritium_needed": tritium.get("needed"),
        "tritium_enough": tritium.get("enough"),
        "tritium_short": tritium.get("short"),
        "stops": [
            {"system": str(s.get("system") or ""), "status": str(s.get("status") or "")}
            for s in (route.get("stops") or []) if isinstance(s, dict)
        ],
    }


class CarrierRouteWatcher:
    def __init__(self, app_version: str, get_key: Callable[[], str],
                 get_commanders: Callable[[], Dict[str, str]],
                 copy: Optional[Callable[[str], Any]] = None,
                 hide_name: Callable[[], bool] = lambda: False,
                 auto_copy: bool = False, fetch: Optional[Callable] = None):
        self.app_version = app_version
        self.get_key = get_key
        self.get_commanders = get_commanders
        self.copy = copy
        self.hide_name = hide_name
        self.auto_copy = bool(auto_copy)
        self.fetch = fetch or self._fetch
        self.lock = threading.RLock()
        self.states: Dict[str, Dict[str, Any]] = {}    # per FID
        self.copied: Dict[str, Any] = {"seq": 0, "system": ""}
        self._threads: Dict[str, threading.Thread] = {}
        self._stop = threading.Event()
        self._viewed = 0.0
        self._key_fp = ""
        self._bad_key = ""

    # ---- what the app calls ------------------------------------------------------
    def view(self) -> Dict[str, Any]:
        """The routes known now; keeps the readers going."""
        self._viewed = time.time()
        key = str(self.get_key() or "").strip()
        fp = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12] if key else ""
        with self.lock:
            if fp != self._key_fp:
                self._key_fp, self._bad_key = fp, ""
                self.states.clear()
        if key and fp != self._bad_key:
            self._start_readers()
        with self.lock:
            routes: Dict[str, Any] = {}
            for state in self.states.values():
                routes.update(state.get("routes") or {})
            return {"routes": routes, "copied": dict(self.copied), "auto_copy": self.auto_copy}

    def set_auto_copy(self, enabled: bool) -> bool:
        self.auto_copy = bool(enabled)
        logger.info("Atlas routes: copying the next system after a jump is %s", "on" if enabled else "off")
        return self.auto_copy

    def stop(self) -> None:
        self._stop.set()

    # ---- readers -----------------------------------------------------------------
    def _start_readers(self) -> None:
        commanders = self.get_commanders() or {}
        with self.lock:
            for fid in list(self.states):
                if fid not in commanders:
                    del self.states[fid]
            for fid, name in commanders.items():
                thread = self._threads.get(fid)
                if thread and thread.is_alive():
                    continue
                if self.states.get(fid, {}).get("blocked_until", 0) > time.time():
                    continue
                thread = threading.Thread(target=self._run, args=(fid, name),
                                          name=f"atlas-route-{fid}", daemon=True)
                self._threads[fid] = thread
                thread.start()

    def _wanted(self, fid: str) -> bool:
        if fid not in (self.get_commanders() or {}):
            return False
        if time.time() - self._viewed < VIEW_TTL_S:
            return True
        with self.lock:
            return self.auto_copy and bool(self.states.get(fid, {}).get("routes"))

    def _run(self, fid: str, name: str) -> None:
        while not self._stop.is_set() and self._wanted(fid):
            delay = self.poll(fid, name)
            if delay is None or self._stop.wait(delay):
                return

    def poll(self, fid: str, name: str) -> Optional[float]:
        """One request. Returns the seconds to wait before the next, or None to stop."""
        key = str(self.get_key() or "").strip()
        if not key:
            return None
        with self.lock:
            state = self.states.setdefault(fid, {"rev": "", "routes": {}})
            rev, has_route = state["rev"], bool(state["routes"])
        url = ROUTE_URL
        if rev:
            query = {"since": rev}
            if has_route:
                query["wait"] = WAIT_S
            url += "?" + urllib.parse.urlencode(query)
        headers = {"User-Agent": f"EDLogistics/{self.app_version}", "X-Api-Key": key, "X-Commander-FID": fid}
        if name and not self.hide_name():
            headers["X-Commander-Name"] = urllib.parse.quote(name[:40], safe="")
        started = time.time()
        try:
            data = self.fetch(url, headers)
        except urllib.error.HTTPError as exc:
            return self._refused(fid, name, key, exc)
        except Exception as exc:
            logger.debug("Atlas routes: no answer for %s: %s", name or fid, exc)
            return NO_ROUTE_GAP_S
        if data is None:          # 304, nothing changed
            data = {}
        self._take(fid, name, data)
        with self.lock:
            has_route = bool(self.states.get(fid, {}).get("routes"))
        if not has_route:
            return NO_ROUTE_GAP_S
        return max(0.0, MIN_GAP_S - (time.time() - started))

    def _refused(self, fid: str, name: str, key: str, exc: urllib.error.HTTPError) -> Optional[float]:
        if exc.code == 401:
            with self.lock:
                self._bad_key = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
                self.states.clear()
            logger.warning("Atlas routes: the API key was not accepted (401); not asking again with it")
            return None
        if exc.code == 403:
            with self.lock:
                self.states[fid] = {"rev": "", "routes": {}, "blocked_until": time.time() + NOT_LINKED_S}
            logger.info("Atlas routes: %s is not linked with this key (403); asking again in an hour", name or fid)
            return None
        wait = 300.0 if exc.code == 400 else _retry_after(exc.headers)
        logger.warning("Atlas routes: HTTP %s for %s; waiting %.0f s", exc.code, name or fid, wait)
        return wait

    def _take(self, fid: str, name: str, data: Dict[str, Any]) -> None:
        rev = str(data.get("rev") or "")
        if not rev:
            return
        server = _epoch(data.get("server_time"))
        offset = time.time() - server if server else 0.0
        copy_system = ""
        with self.lock:
            state = self.states.setdefault(fid, {"rev": "", "routes": {}})
            if rev == state["rev"]:
                return
            old = state["routes"]
            routes = {}
            for carrier in data.get("carriers") or []:
                parsed = parse_carrier(carrier, offset) if isinstance(carrier, dict) else None
                if not parsed:
                    continue
                routes[parsed["market_id"]] = parsed
                before = old.get(parsed["market_id"])
                jumped = (before and before["route_id"] == parsed["route_id"]
                          and before["current_n"] is not None and parsed["current_n"] is not None
                          and parsed["current_n"] > before["current_n"])
                if jumped and self.auto_copy and parsed["next_system"]:
                    copy_system = parsed["next_system"]
                logger.info("Atlas routes: %s %s at stop %s, next %s%s", name or fid, parsed["callsign"],
                            parsed["current_n"], parsed["next_system"] or "-",
                            " (requested)" if parsed["departs_ts"] else "")
            state["rev"], state["routes"] = rev, routes
        if copy_system and self.copy:
            self.copy(copy_system)
            with self.lock:
                self.copied = {"seq": self.copied["seq"] + 1, "system": copy_system}
            logger.info("Atlas routes: copied the next system, %s", copy_system)

    def _fetch(self, url: str, headers: Dict[str, str]) -> Optional[Dict[str, Any]]:
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                return None
            raise
