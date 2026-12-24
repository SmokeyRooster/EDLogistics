"""SrvSurvey-compatible Raven Colonial Live Sync engine for EDLogistics.

Attribution: Raven Colonial live sync protocol, cargo/contribution sync logic, and
API compatibility are derived from SrvSurvey by njthomson and contributors
(https://github.com/njthomson/SrvSurvey).
"""

from __future__ import annotations

import hashlib
import json
import logging
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

RAVEN_COLONIAL_API_BASE = "https://ravencolonial.net"

logger = logging.getLogger("EDLogisticsWebView2.RavenColonialSync")

_BUILD_CACHE_TTL_OK = 300.0
_BUILD_CACHE_TTL_NEG = 45.0


def normalize_commodity_key(name: str) -> str:
    """Normalize an Elite Dangerous commodity name to Raven Colonial's lowercase key."""
    s = str(name or "").strip().lower()
    if s.startswith("$"):
        s = s[1:]
    if s.endswith("_name;"):
        s = s[:-6]
    elif s.endswith("_name"):
        s = s[:-5]
    return s.strip()


def _http_request(
    method: str,
    url: str,
    payload: Any = None,
    api_key: str = "",
    timeout: float = 10.0,
    user_agent: str = "EDLogistics/2.2.0",
) -> tuple[int, str]:
    """Perform an HTTP request using urllib and return (status_code, body_text)."""
    headers = {
        "Accept": "application/json",
        "User-Agent": user_agent,
    }
    if api_key:
        headers["rcc-key"] = api_key

    data: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read().decode("utf-8", errors="replace")
            return int(status), body
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        return int(exc.code), body


def verify_api_key(cmdr_name: str, api_key: str, timeout: float = 8.0) -> dict[str, Any]:
    """Verify a Raven Colonial API key via GET /api/cmdr/ without logging the raw key."""
    key = (api_key or "").strip()
    if not key:
        return {"ok": False, "cmdr": cmdr_name, "error": "API key is empty."}

    url = f"{RAVEN_COLONIAL_API_BASE}/api/cmdr/"
    logger.info("Verifying Raven Colonial API key for CMDR '%s'", cmdr_name or "<unknown>")
    try:
        status, body = _http_request("GET", url, api_key=key, timeout=timeout)
        if status == 200:
            returned_cmdr = body.strip()
            try:
                parsed = json.loads(returned_cmdr)
                if isinstance(parsed, str):
                    returned_cmdr = parsed.strip()
                elif isinstance(parsed, dict):
                    returned_cmdr = str(
                        parsed.get("cmdr") or parsed.get("name") or cmdr_name or ""
                    ).strip()
            except Exception:
                pass
            logger.info(
                "Raven Colonial API key verified for CMDR '%s' (returned='%s')",
                cmdr_name or "<unknown>",
                returned_cmdr,
            )
            return {"ok": True, "cmdr": returned_cmdr or cmdr_name, "error": ""}

        err_msg = f"HTTP {status}: {body[:200]}" if body else f"HTTP {status}"
        logger.warning(
            "Raven Colonial API key verification failed for CMDR '%s': %s",
            cmdr_name or "<unknown>",
            err_msg,
        )
        return {"ok": False, "cmdr": cmdr_name, "error": err_msg}
    except Exception as exc:
        logger.warning(
            "Raven Colonial API key verification error for CMDR '%s': %s",
            cmdr_name or "<unknown>",
            exc,
        )
        return {"ok": False, "cmdr": cmdr_name, "error": str(exc)}


class RavenColonialSyncEngine:
    """Thread-safe background sync engine for Raven Colonial."""

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        app_version: str = "2.5",
        on_status_change: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._stop_event = threading.Event()
        self._app_version = app_version
        self._user_agent = f"EDLogistics/{app_version}"
        self._on_status_change = on_status_change

        self.enabled: bool = False
        self.sync_cargo: bool = True
        self.sync_market: bool = True
        self.sync_build: bool = True
        self._cmdr_keys: dict[str, str] = {}

        self._contexts: dict[str, dict[str, Any]] = {}
        self._folder_latest_journal: dict[str, str] = {}
        self._active_cmdr: str = ""

        self._last_ship_hash: dict[str, str] = {}
        self._last_depot_hash: dict[str, str] = {}
        self._completed_builds: set[str] = set()
        self._build_cache: dict[tuple[int, int], tuple[str | None, float]] = {}

        self._last_sync_ts: float = 0.0
        self._last_event: str = ""
        self._last_error: str = ""
        self._synced_count: int = 0

        if config is not None:
            self.update_config(config)

        self._worker = threading.Thread(
            target=self._worker_loop,
            name="RavenColonialSyncWorker",
            daemon=True,
        )
        self._worker.start()
        logger.info("RavenColonialSyncEngine initialized (app_version=%s)", app_version)

    def update_config(self, config: dict[str, Any]) -> None:
        """Update sync configuration in a thread-safe manner without logging raw keys."""
        cfg = config if isinstance(config, dict) else {}
        with self._lock:
            self.enabled = bool(cfg.get("enabled", False))
            self.sync_cargo = bool(cfg.get("sync_cargo", True))
            self.sync_market = bool(cfg.get("sync_market", True))
            self.sync_build = bool(cfg.get("sync_build", True))

            raw_keys = cfg.get("cmdr_keys") or {}
            normalized_keys: dict[str, str] = {}
            if isinstance(raw_keys, dict):
                for k, v in raw_keys.items():
                    cmdr_key = str(k or "").strip().lower()
                    api_val = str(v or "").strip()
                    if cmdr_key and api_val:
                        normalized_keys[cmdr_key] = api_val
            self._cmdr_keys = normalized_keys
            cmdr_count = len(self._cmdr_keys)

        logger.info(
            "Raven Colonial config updated: enabled=%s sync_cargo=%s sync_market=%s sync_build=%s configured_cmdrs=%d",
            self.enabled,
            self.sync_cargo,
            self.sync_market,
            self.sync_build,
            cmdr_count,
        )
        self._notify_status()

    def _get_api_key(self, cmdr: str) -> str:
        if not cmdr:
            return ""
        with self._lock:
            return self._cmdr_keys.get(cmdr.strip().lower(), "")

    def _get_or_create_context(self, journal_path: str, folder: str) -> dict[str, Any]:
        key = journal_path or folder or "_default"
        ctx = self._contexts.get(key)
        if ctx is None:
            ctx = {
                "cmdr": "",
                "fid": "",
                "ship_name": "",
                "ship_type": "",
                "max_cargo": 0,
                "system_address": 0,
                "system_name": "",
                "docked_market_id": 0,
                "docked_station_type": "",
                "docked_station_name": "",
                "cargo": {},
            }
            self._contexts[key] = ctx
        if folder and journal_path:
            self._folder_latest_journal[folder] = journal_path
        return ctx

    def _get_folder_context(self, folder: str) -> dict[str, Any] | None:
        if folder and folder in self._folder_latest_journal:
            jpath = self._folder_latest_journal[folder]
            if jpath in self._contexts:
                return self._contexts[jpath]
        if folder and folder in self._contexts:
            return self._contexts[folder]
        return self._contexts.get("_default")

    def on_journal_event(
        self,
        ev: dict[str, Any],
        folder: str = "",
        journal_path: str = "",
        live: bool = True,
    ) -> None:
        """Process a journal event, updating context always and enqueueing sync when live."""
        if not isinstance(ev, dict):
            return
        event_name = str(ev.get("event") or "")
        if not event_name:
            return

        with self._lock:
            ctx = self._get_or_create_context(journal_path, folder)
            self._update_context_from_event(ctx, event_name, ev)

            if not (live and self.enabled):
                return

            cmdr = ctx.get("cmdr", "")
            if event_name in (
                "Cargo",
                "Loadout",
                "MarketBuy",
                "MarketSell",
                "CargoTransfer",
                "ColonisationContribution",
            ):
                if self.sync_cargo and cmdr:
                    self._enqueue_ship_cargo_locked(ctx, event_name)

            if event_name == "ColonisationContribution" and self.sync_build:
                self._enqueue_build_contribution_locked(ctx, ev)
            elif event_name == "ColonisationConstructionDepot" and self.sync_build:
                self._enqueue_build_depot_locked(ctx, ev)

            if (
                event_name in ("CargoTransfer", "MarketBuy", "MarketSell")
                and self.sync_market
                and ctx.get("docked_station_type") == "FleetCarrier"
                and ctx.get("docked_market_id")
                and cmdr
            ):
                self._enqueue_fc_delta_locked(ctx, event_name, ev)

    def _update_context_from_event(
        self, ctx: dict[str, Any], event_name: str, ev: dict[str, Any]
    ) -> None:
        if event_name == "Commander":
            name = str(ev.get("Name") or "").strip()
            if name:
                ctx["cmdr"] = name
                self._active_cmdr = name
            fid = str(ev.get("FID") or "").strip()
            if fid:
                ctx["fid"] = fid
        elif event_name == "LoadGame":
            name = str(ev.get("Commander") or "").strip()
            if name:
                ctx["cmdr"] = name
                self._active_cmdr = name
            fid = str(ev.get("FID") or "").strip()
            if fid:
                ctx["fid"] = fid
            ship = str(ev.get("Ship") or "").strip()
            if ship:
                ctx["ship_type"] = ship
            ship_name = str(ev.get("ShipName") or "").strip()
            if ship_name:
                ctx["ship_name"] = ship_name
        elif event_name == "Loadout":
            ship = str(ev.get("Ship") or "").strip()
            if ship:
                ctx["ship_type"] = ship
            ship_name = str(ev.get("ShipName") or "").strip()
            if ship_name:
                ctx["ship_name"] = ship_name
            cap = ev.get("CargoCapacity")
            if isinstance(cap, (int, float)):
                ctx["max_cargo"] = int(cap)
        elif event_name in ("Location", "FSDJump"):
            addr = ev.get("SystemAddress")
            if isinstance(addr, int):
                ctx["system_address"] = addr
            sys_name = str(ev.get("StarSystem") or "").strip()
            if sys_name:
                ctx["system_name"] = sys_name
            if event_name == "Location":
                if ev.get("Docked"):
                    mid = ev.get("MarketID")
                    if isinstance(mid, int):
                        ctx["docked_market_id"] = mid
                    ctx["docked_station_type"] = str(ev.get("StationType") or "").strip()
                    ctx["docked_station_name"] = str(ev.get("StationName") or "").strip()
                else:
                    ctx["docked_market_id"] = 0
                    ctx["docked_station_type"] = ""
                    ctx["docked_station_name"] = ""
        elif event_name == "Docked":
            mid = ev.get("MarketID")
            if isinstance(mid, int):
                ctx["docked_market_id"] = mid
            ctx["docked_station_type"] = str(ev.get("StationType") or "").strip()
            ctx["docked_station_name"] = str(ev.get("StationName") or "").strip()
            addr = ev.get("SystemAddress")
            if isinstance(addr, int):
                ctx["system_address"] = addr
            sys_name = str(ev.get("StarSystem") or "").strip()
            if sys_name:
                ctx["system_name"] = sys_name
        elif event_name == "Undocked":
            ctx["docked_market_id"] = 0
            ctx["docked_station_type"] = ""
            ctx["docked_station_name"] = ""
        elif event_name == "Cargo":
            inv = ev.get("Inventory")
            if isinstance(inv, list):
                cargo_map: dict[str, int] = {}
                for item in inv:
                    if not isinstance(item, dict):
                        continue
                    key = normalize_commodity_key(item.get("Name", ""))
                    cnt = int(item.get("Count") or 0)
                    if key and cnt > 0:
                        cargo_map[key] = cargo_map.get(key, 0) + cnt
                ctx["cargo"] = cargo_map
        elif event_name == "MarketBuy":
            key = normalize_commodity_key(ev.get("Type", ""))
            cnt = int(ev.get("Count") or 0)
            if key and cnt > 0:
                cargo = ctx["cargo"]
                cargo[key] = cargo.get(key, 0) + cnt
        elif event_name == "MarketSell":
            key = normalize_commodity_key(ev.get("Type", ""))
            cnt = int(ev.get("Count") or 0)
            if key and cnt > 0:
                cargo = ctx["cargo"]
                new_val = cargo.get(key, 0) - cnt
                if new_val > 0:
                    cargo[key] = new_val
                else:
                    cargo.pop(key, None)
        elif event_name == "CargoTransfer":
            transfers = ev.get("Transfers")
            if isinstance(transfers, list):
                cargo = ctx["cargo"]
                for tr in transfers:
                    if not isinstance(tr, dict):
                        continue
                    key = normalize_commodity_key(tr.get("Type", ""))
                    cnt = int(tr.get("Count") or 0)
                    direction = str(tr.get("Direction") or "").lower()
                    if not key or cnt <= 0:
                        continue
                    if direction == "toship":
                        cargo[key] = cargo.get(key, 0) + cnt
                    elif direction in ("tocarrier", "tosrv"):
                        new_val = cargo.get(key, 0) - cnt
                        if new_val > 0:
                            cargo[key] = new_val
                        else:
                            cargo.pop(key, None)
        elif event_name == "ColonisationContribution":
            contribs = ev.get("Contributions")
            if isinstance(contribs, list):
                cargo = ctx["cargo"]
                for item in contribs:
                    if not isinstance(item, dict):
                        continue
                    key = normalize_commodity_key(item.get("Name", ""))
                    amt = int(item.get("Amount") or 0)
                    if key and amt > 0:
                        new_val = cargo.get(key, 0) - amt
                        if new_val > 0:
                            cargo[key] = new_val
                        else:
                            cargo.pop(key, None)

    def on_cargo_file(
        self, cargo_data: dict[str, Any], folder: str = "", live: bool = True
    ) -> None:
        """Update cargo from Cargo.json and enqueue ship cargo sync when live."""
        if not isinstance(cargo_data, dict):
            return
        inv = cargo_data.get("Inventory")
        if not isinstance(inv, list):
            return

        cargo_map: dict[str, int] = {}
        for item in inv:
            if not isinstance(item, dict):
                continue
            key = normalize_commodity_key(item.get("Name", ""))
            cnt = int(item.get("Count") or 0)
            if key and cnt > 0:
                cargo_map[key] = cargo_map.get(key, 0) + cnt

        with self._lock:
            ctx = self._get_folder_context(folder)
            if ctx is None:
                ctx = self._get_or_create_context("", folder)
            ctx["cargo"] = cargo_map

            if live and self.enabled and self.sync_cargo and ctx.get("cmdr"):
                self._enqueue_ship_cargo_locked(ctx, "Cargo.json")

    def on_market_file(
        self, market_data: dict[str, Any], folder: str = "", live: bool = True
    ) -> None:
        """Sync Fleet Carrier market & cargo from Market.json when docked at an FC."""
        if not isinstance(market_data, dict):
            return
        if not (live and self.enabled and self.sync_market):
            return

        market_id = market_data.get("MarketID")
        if not isinstance(market_id, int) or market_id <= 0:
            return

        with self._lock:
            ctx = self._get_folder_context(folder)
            if not ctx:
                return
            if (
                ctx.get("docked_station_type") != "FleetCarrier"
                or ctx.get("docked_market_id") != market_id
            ):
                return
            cmdr = ctx.get("cmdr", "")
            if not cmdr:
                return

            items = market_data.get("Items")
            if not isinstance(items, list):
                return

            buying: dict[str, dict[str, int]] = {}
            selling: dict[str, dict[str, int]] = {}
            stock_map: dict[str, int] = {}

            for item in items:
                if not isinstance(item, dict):
                    continue
                key = normalize_commodity_key(item.get("Name", ""))
                if not key:
                    continue
                stock = int(item.get("Stock") or 0)
                demand = int(item.get("Demand") or 0)
                buy_price = int(item.get("BuyPrice") or 0)
                sell_price = int(item.get("SellPrice") or 0)

                if stock > 0:
                    stock_map[key] = stock
                if item.get("Consumer") and demand > 0:
                    buying[key] = {"demand": demand, "price": sell_price}
                if item.get("Producer") and stock > 0:
                    selling[key] = {"stock": stock, "price": buy_price}

            fc_payload = {
                "buying": buying,
                "selling": selling,
                "systemName": ctx.get("system_name", ""),
                "id64": ctx.get("system_address", 0),
            }
            self._enqueue_task(
                {
                    "type": "fc_market",
                    "cmdr": cmdr,
                    "market_id": market_id,
                    "fc_payload": fc_payload,
                    "stock_map": stock_map,
                }
            )

    def _enqueue_ship_cargo_locked(self, ctx: dict[str, Any], source_event: str) -> None:
        cmdr = ctx.get("cmdr", "")
        if not cmdr:
            return
        ship_type = str(ctx.get("ship_type") or "").strip() or "Ship"
        ship_name = str(ctx.get("ship_name") or "").strip() or ship_type
        payload = {
            "cmdr": cmdr,
            "name": ship_name,
            "type": ship_type,
            "maxCargo": int(ctx.get("max_cargo") or 0),
            "cargo": dict(ctx.get("cargo") or {}),
        }
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True).encode("utf-8")
        ).hexdigest()
        if self._last_ship_hash.get(cmdr.lower()) == digest:
            logger.debug(
                "Skipping duplicate ship cargo sync for CMDR '%s' (source=%s)",
                cmdr,
                source_event,
            )
            return
        self._last_ship_hash[cmdr.lower()] = digest
        self._enqueue_task(
            {
                "type": "ship_cargo",
                "cmdr": cmdr,
                "payload": payload,
                "source": source_event,
            }
        )

    def _enqueue_build_contribution_locked(
        self, ctx: dict[str, Any], ev: dict[str, Any]
    ) -> None:
        cmdr = ctx.get("cmdr", "")
        sys_addr = int(ctx.get("system_address") or 0)
        market_id = int(ev.get("MarketID") or ctx.get("docked_market_id") or 0)
        contribs = ev.get("Contributions")
        if not cmdr or not sys_addr or not market_id or not isinstance(contribs, list):
            return

        delta: dict[str, int] = {}
        for item in contribs:
            if not isinstance(item, dict):
                continue
            key = normalize_commodity_key(item.get("Name", ""))
            amt = int(item.get("Amount") or 0)
            if key and amt > 0:
                delta[key] = delta.get(key, 0) + amt

        if not delta:
            return

        self._enqueue_task(
            {
                "type": "build_contribute",
                "cmdr": cmdr,
                "system_address": sys_addr,
                "market_id": market_id,
                "delta": delta,
            }
        )

    def _enqueue_build_depot_locked(
        self, ctx: dict[str, Any], ev: dict[str, Any]
    ) -> None:
        sys_addr = int(ctx.get("system_address") or 0)
        market_id = int(ev.get("MarketID") or ctx.get("docked_market_id") or 0)
        resources = ev.get("ResourcesRequired")
        if not sys_addr or not market_id or not isinstance(resources, list):
            return

        commodities: dict[str, int] = {}
        for item in resources:
            if not isinstance(item, dict):
                continue
            key = normalize_commodity_key(item.get("Name", ""))
            req_amt = int(item.get("RequiredAmount") or 0)
            prov_amt = int(item.get("ProvidedAmount") or 0)
            if key:
                commodities[key] = max(0, req_amt - prov_amt)

        self._enqueue_task(
            {
                "type": "build_depot",
                "system_address": sys_addr,
                "market_id": market_id,
                "commodities": commodities,
                "complete": bool(ev.get("ConstructionComplete")),
            }
        )

    def _enqueue_fc_delta_locked(
        self, ctx: dict[str, Any], event_name: str, ev: dict[str, Any]
    ) -> None:
        cmdr = ctx.get("cmdr", "")
        market_id = int(ctx.get("docked_market_id") or 0)
        if not cmdr or not market_id:
            return

        delta: dict[str, int] = {}
        if event_name == "MarketBuy":
            key = normalize_commodity_key(ev.get("Type", ""))
            cnt = int(ev.get("Count") or 0)
            if key and cnt > 0:
                delta[key] = -cnt
        elif event_name == "MarketSell":
            key = normalize_commodity_key(ev.get("Type", ""))
            cnt = int(ev.get("Count") or 0)
            if key and cnt > 0:
                delta[key] = cnt
        elif event_name == "CargoTransfer":
            transfers = ev.get("Transfers")
            if isinstance(transfers, list):
                for tr in transfers:
                    if not isinstance(tr, dict):
                        continue
                    key = normalize_commodity_key(tr.get("Type", ""))
                    cnt = int(tr.get("Count") or 0)
                    direction = str(tr.get("Direction") or "").lower()
                    if not key or cnt <= 0:
                        continue
                    if direction == "tocarrier":
                        delta[key] = delta.get(key, 0) + cnt
                    elif direction == "toship":
                        delta[key] = delta.get(key, 0) - cnt

        if not delta:
            return

        self._enqueue_task(
            {
                "type": "fc_cargo_delta",
                "cmdr": cmdr,
                "market_id": market_id,
                "delta": delta,
            }
        )

    def _enqueue_task(self, task: dict[str, Any]) -> None:
        self._queue.put(task)
        logger.debug("Enqueued Raven Colonial task: type=%s", task.get("type"))
        self._notify_status()

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                task = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if task is None:
                self._queue.task_done()
                break
            try:
                self._process_task(task)
            except Exception as exc:
                logger.warning("Unhandled error in Raven Colonial worker: %s", exc)
                with self._lock:
                    self._last_error = str(exc)
                self._notify_status()
            finally:
                self._queue.task_done()

    def _process_task(self, task: dict[str, Any]) -> None:
        ttype = task.get("type", "")
        if ttype == "ship_cargo":
            self._handle_ship_cargo(task)
        elif ttype == "build_contribute":
            self._handle_build_contribute(task)
        elif ttype == "build_depot":
            self._handle_build_depot(task)
        elif ttype == "fc_cargo_delta":
            self._handle_fc_cargo_delta(task)
        elif ttype == "fc_market":
            self._handle_fc_market(task)

    def _handle_ship_cargo(self, task: dict[str, Any]) -> None:
        cmdr = task["cmdr"]
        api_key = self._get_api_key(cmdr)
        if not api_key:
            logger.debug("Skipping ship_cargo sync for CMDR '%s': no API key configured", cmdr)
            return

        url = f"{RAVEN_COLONIAL_API_BASE}/api/cmdr/currentShip"
        status, body = _http_request(
            "POST",
            url,
            payload=task["payload"],
            api_key=api_key,
            user_agent=self._user_agent,
        )
        self._record_result("ship_cargo", status, body)

    def _resolve_build_id(self, sys_addr: int, market_id: int) -> str | None:
        cache_key = (sys_addr, market_id)
        now = time.monotonic()
        with self._lock:
            cached = self._build_cache.get(cache_key)
            if cached is not None:
                build_id, expires_at = cached
                if now < expires_at:
                    return build_id

        url = f"{RAVEN_COLONIAL_API_BASE}/api/system/{sys_addr}/{market_id}"
        status, body = _http_request("GET", url, user_agent=self._user_agent)
        build_id: str | None = None
        ttl = _BUILD_CACHE_TTL_NEG
        if status == 200:
            try:
                data = json.loads(body)
                if isinstance(data, dict):
                    bid = data.get("buildId") or data.get("id")
                    if bid:
                        build_id = str(bid)
                        ttl = _BUILD_CACHE_TTL_OK
            except Exception as exc:
                logger.warning("Failed to parse buildId response: %s", exc)
        elif status == 404:
            logger.debug(
                "No Raven Colonial build found for system=%s market=%s (404)",
                sys_addr,
                market_id,
            )
        else:
            logger.warning(
                "Unexpected HTTP %s resolving buildId for system=%s market=%s",
                status,
                sys_addr,
                market_id,
            )

        with self._lock:
            self._build_cache[cache_key] = (build_id, now + ttl)
        return build_id

    def _handle_build_contribute(self, task: dict[str, Any]) -> None:
        build_id = self._resolve_build_id(task["system_address"], task["market_id"])
        if not build_id:
            return
        cmdr_quoted = urllib.parse.quote(task["cmdr"], safe="")
        url = f"{RAVEN_COLONIAL_API_BASE}/api/project/{build_id}/contribute/{cmdr_quoted}"
        status, body = _http_request(
            "POST", url, payload=task["delta"], user_agent=self._user_agent
        )
        self._record_result("build_contribute", status, body)

    def _handle_build_depot(self, task: dict[str, Any]) -> None:
        build_id = self._resolve_build_id(task["system_address"], task["market_id"])
        if not build_id:
            return

        payload = {"buildId": build_id, "commodities": task["commodities"]}
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True).encode("utf-8")
        ).hexdigest()

        should_post = True
        with self._lock:
            if self._last_depot_hash.get(build_id) == digest:
                should_post = False
            else:
                self._last_depot_hash[build_id] = digest

        if should_post:
            url = f"{RAVEN_COLONIAL_API_BASE}/api/project/{build_id}"
            status, body = _http_request(
                "POST", url, payload=payload, user_agent=self._user_agent
            )
            self._record_result("build_depot", status, body)

        if task.get("complete"):
            with self._lock:
                already_done = build_id in self._completed_builds
                if not already_done:
                    self._completed_builds.add(build_id)
            if not already_done:
                url = f"{RAVEN_COLONIAL_API_BASE}/api/project/{build_id}/complete"
                status, body = _http_request(
                    "POST", url, payload={}, user_agent=self._user_agent
                )
                self._record_result("build_complete", status, body)

    def _handle_fc_cargo_delta(self, task: dict[str, Any]) -> None:
        api_key = self._get_api_key(task["cmdr"])
        if not api_key:
            logger.debug(
                "Skipping fc_cargo_delta for CMDR '%s': no API key configured",
                task["cmdr"],
            )
            return
        url = f"{RAVEN_COLONIAL_API_BASE}/api/fc/{task['market_id']}/cargo"
        status, body = _http_request(
            "PATCH",
            url,
            payload=task["delta"],
            api_key=api_key,
            user_agent=self._user_agent,
        )
        self._record_result("fc_cargo_delta", status, body)

    def _handle_fc_market(self, task: dict[str, Any]) -> None:
        api_key = self._get_api_key(task["cmdr"])
        if not api_key:
            logger.debug(
                "Skipping fc_market for CMDR '%s': no API key configured",
                task["cmdr"],
            )
            return
        market_id = task["market_id"]
        url_market = f"{RAVEN_COLONIAL_API_BASE}/api/fc/{market_id}"
        status1, body1 = _http_request(
            "PATCH",
            url_market,
            payload=task["fc_payload"],
            api_key=api_key,
            user_agent=self._user_agent,
        )
        self._record_result("fc_market", status1, body1)

        url_cargo = f"{RAVEN_COLONIAL_API_BASE}/api/fc/{market_id}/cargo"
        status2, body2 = _http_request(
            "POST",
            url_cargo,
            payload=task["stock_map"],
            api_key=api_key,
            user_agent=self._user_agent,
        )
        self._record_result("fc_cargo_full", status2, body2)

    def _record_result(self, event_label: str, status: int, body: str) -> None:
        with self._lock:
            self._last_event = event_label
            if 200 <= status < 300:
                self._last_sync_ts = time.time()
                self._last_error = ""
                self._synced_count += 1
                logger.info("Raven Colonial sync '%s' succeeded (HTTP %s)", event_label, status)
            else:
                err = f"{event_label}: HTTP {status}"
                if body:
                    err = f"{err} - {body[:160]}"
                self._last_error = err
                logger.warning("Raven Colonial sync '%s' failed: %s", event_label, err)
        self._notify_status()

    def get_status(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of the current sync status."""
        with self._lock:
            return {
                "enabled": self.enabled,
                "active_cmdr": self._active_cmdr,
                "last_sync_ts": self._last_sync_ts,
                "last_event": self._last_event,
                "pending_count": self._queue.qsize(),
                "last_error": self._last_error,
                "synced_count": self._synced_count,
                "configured_cmdr_count": len(self._cmdr_keys),
            }

    def _notify_status(self) -> None:
        cb = self._on_status_change
        if cb is not None:
            try:
                cb(self.get_status())
            except Exception as exc:
                logger.debug("on_status_change callback error: %s", exc)

    def stop(self) -> None:
        """Cleanly stop the background worker thread."""
        logger.info("Stopping RavenColonialSyncEngine...")
        self._stop_event.set()
        self._queue.put(None)
        if self._worker.is_alive():
            self._worker.join(timeout=3.0)
        logger.info("RavenColonialSyncEngine stopped.")
