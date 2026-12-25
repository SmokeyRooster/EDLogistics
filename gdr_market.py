"""Where to buy each commodity: GDR market data first, the app's captured markets second.

Order for every commodity:
  1. GDR markets in the commanders' system
  2. markets captured by this app in that system
  3. only if the system does not sell it: the nearest market outside (GDR, then captured)
  4. nothing here, so the manual Stations & Economies list is used
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from station_market_intel import (
    _is_construction_or_colonisation_station,
    _is_ground_station,
    normalize_commodity_key,
)

logger = logging.getLogger("EDLogisticsWebView2.GdrMarket")

BASE_URL = "https://gdr.projectgaltea.org"
CACHE_S = 600.0
RETRY_S = 60.0
LARGE_SHIP_T = 450  # hauls above this need a large pad


def _same(a: Any, b: Any) -> bool:
    return str(a or "").strip().lower() == str(b or "").strip().lower()


class GdrMarket:
    def __init__(self, get_api_key: Callable[[], str], user_agent: str = "EDLogistics"):
        self._get_key = get_api_key
        self._agent = user_agent
        self._cache: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()
        self.last_outside: dict[str, dict] = {}

    # -- requests ---------------------------------------------------------
    def _get(self, path: str, params: dict) -> Any:
        """Answer as JSON, {} for 'not found', None when the GDR could not be asked."""
        key = str(self._get_key() or "").strip()
        if not key:
            return None
        url = f"{BASE_URL}{path}?{urllib.parse.urlencode(params)}"
        with self._lock:
            hit = self._cache.get(url)
        if hit and time.time() < hit[0]:
            return hit[1]
        keep, data = CACHE_S, None
        try:
            req = urllib.request.Request(url, headers={"X-Api-Key": key, "User-Agent": self._agent})
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.load(resp)
            logger.debug("GDR %s %s", path, params)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                data = {}
            else:
                keep = RETRY_S
                logger.warning("GDR %s answered HTTP %s", path, exc.code)
        except Exception as exc:
            keep = RETRY_S
            logger.warning("GDR %s failed: %s", path, exc)
        with self._lock:
            self._cache[url] = (time.time() + keep, data)
        return data

    def _offers(self, system: str, item: dict) -> list[dict]:
        """Markets selling one commodity, nearest to the system first (fleet carriers left out)."""
        names = [item.get("key"), item.get("commodity")]
        for name in dict.fromkeys(str(n).strip() for n in names if n):
            data = self._get("/api/v1/market/buy", {
                "commodity": name, "system": system, "sort": "distance", "carriers": "false", "limit": 50})
            if data is None:
                return []
            if data:
                return list(data.get("results") or [])
        return []

    def system_stations(self, system: str) -> dict[str, dict]:
        """Stations of a system (not carriers) with the commodities they have in stock."""
        data = self._get("/api/v1/system/stations", {"systemName": system})
        out: dict[str, dict] = {}
        for st in (data or {}).get("stations") or []:
            mid = str(st.get("marketId") or "")
            if not mid or "carrier" in str(st.get("type") or "").lower():
                continue
            stock = {}
            for c in (st.get("market") or {}).get("commodities") or []:
                if int(c.get("supply") or 0) > 0:  # stock, as this address calls it
                    stock[normalize_commodity_key(c.get("name"))] = int(c["supply"])
            out[mid] = {
                "market_id": mid,
                "name": str(st.get("name") or ""),
                "system": system,
                "dist_from_star_ls": st.get("distanceToArrival"),
                "station_type": str(st.get("type") or ""),
                "stock": stock,
            }
        return out

    def prefetch(self, items: list[dict], system: str) -> None:
        """Ask for everything at once, so packing afterwards reads from the cache."""
        if not system or not items or not self._get_key():
            return
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda it: self._offers(system, it), items))
            pool.submit(self.system_stations, system).result()

    # -- choosing ---------------------------------------------------------
    def select(
        self,
        items: list[dict],
        system: str,
        cached: list[dict],
        priorities: dict,
        max_capacity: int,
        have_manual: bool,
    ) -> list[dict]:
        """Station records for the optimizer, each offering only what it should be used for."""
        self.prefetch(items, system)
        listed = self.system_stations(system)
        known = {str(s.get("market_id")): s for s in cached if s.get("commodities")}
        local = [s for s in known.values() if _same(s.get("system"), system)]
        system_has_data = (bool(local) or any(s["stock"] for s in listed.values())
                           or any(_same(r.get("system"), system) for i in items for r in self._offers(system, i)))
        chosen: dict[str, dict] = {}
        outside: dict[str, dict] = {}

        def prio(mid: str, name: str) -> tuple[int, bool]:
            cfg = priorities.get(mid) or priorities.get(name) or {}
            try:
                value = int(cfg.get("priority", 50))
            except (TypeError, ValueError):
                value = 50
            return value, bool(cfg.get("excluded", False))

        def from_offer(row: dict) -> dict | None:
            mid = str(row.get("marketId") or "")
            have = known.get(mid) or {}
            name = str(have.get("name") or row.get("station") or "")
            if not mid or not name or prio(mid, name)[1]:
                return None
            if max_capacity > LARGE_SHIP_T and str(row.get("pad") or "").upper() in ("S", "M"):
                return None
            kind = str(row.get("type") or have.get("station_type") or (listed.get(mid) or {}).get("station_type") or "")
            if not have and _is_construction_or_colonisation_station(name, kind):
                return None
            ls = row.get("distanceLs")
            if ls is None:
                ls = have.get("dist_from_star_ls", (listed.get(mid) or {}).get("dist_from_star_ls"))
            return {
                "market_id": mid, "name": name, "system": str(row.get("system") or ""),
                "body": have.get("body", ""), "dist_from_star_ls": ls, "station_type": kind,
                "is_ground": row.get("kind") == "planetary" or _is_ground_station(kind),
                "dist_ly": float(row.get("distanceLy") or 0.0), "stock": int(row.get("quantity") or 0),
                "buy_price": int(row.get("price") or 0),
            }

        def from_cache(st: dict, ckey: str) -> dict | None:
            info = (st.get("commodities") or {}).get(ckey) or {}
            mid = str(st.get("market_id") or "")
            if int(info.get("stock") or 0) <= 0 or prio(mid, str(st.get("name") or ""))[1]:
                return None
            if _is_construction_or_colonisation_station(st.get("name", ""), st.get("station_type", "")):
                return None
            return {**st, "market_id": mid, "stock": int(info["stock"]),
                    "buy_price": int(info.get("buy_price") or 0),
                    "dist_ly": 0.0 if _same(st.get("system"), system) else 1e9}

        def offer(entry: dict, ckey: str) -> None:
            stock, price = entry.pop("stock"), entry.pop("buy_price", 0)
            mid = entry["market_id"]
            away = not _same(entry.get("system"), system)
            rec = chosen.get(mid)
            if rec is None:
                rec = chosen[mid] = {**entry, "commodities": {}}
                if away:
                    rec["name"] = f"{entry['name']} ({entry.get('system') or '?'})"
            rec["commodities"][ckey] = {"stock": stock, "buy_price": price}
            if away:
                view = outside.setdefault(mid, {**rec, "offers": []})
                view["offers"].append(ckey)

        for item in items:
            name = str(item.get("commodity") or "").strip()
            qty = int(item.get("quantity") or 0)
            ckey = normalize_commodity_key(name)
            if not ckey or qty <= 0:
                continue
            rows = self._offers(system, item)
            here = [e for e in (from_offer(r) for r in rows if _same(r.get("system"), system)) if e and e["stock"] > 0]
            tier = "GDR"
            if not here:
                here = [e for e in (from_cache(s, ckey) for s in local) if e]
                tier = "captured"
            if here:
                for entry in here:
                    offer(entry, ckey)
                logger.debug("%s: %d market(s) in %s (%s)", name, len(here), system, tier)
                continue
            if not system_has_data and have_manual:
                logger.debug("%s: no market data for %s, using the manual station list", name, system)
                continue
            away = [e for e in (from_offer(r) for r in rows if not _same(r.get("system"), system)) if e and e["stock"] > 0]
            if not away:
                away = [e for e in (from_cache(s, ckey) for s in known.values()) if e]
            away.sort(key=lambda e: (-prio(e["market_id"], e["name"])[0], e["dist_ly"],
                                     float(e.get("dist_from_star_ls") or 1e9)))
            left = qty
            for entry in away:
                if left <= 0:
                    break
                left -= entry["stock"]
                logger.info("%s is not sold in %s: using %s in %s (%.0f ly)",
                            name, system, entry["name"], entry.get("system"), entry["dist_ly"])
                offer(entry, ckey)

        self.last_outside.update(outside)
        wanted = {normalize_commodity_key(str(i.get("commodity") or "")) for i in items}
        for mid, view in list(self.last_outside.items()):  # drop ones no longer needed
            if mid not in outside and wanted & set(view["offers"]):
                del self.last_outside[mid]
        return list(chosen.values())

    # -- the list on screen -----------------------------------------------
    def listed_stations(self, system: str, captured: list[dict]) -> list[dict]:
        """Markets to show: those in the system, plus outside ones the manifest needs."""
        out = {str(s["market_id"]): s for s in captured if _same(s.get("system"), system)}
        for mid, st in self.system_stations(system).items():
            if mid in out or not st["stock"]:
                continue
            if _is_construction_or_colonisation_station(st["name"], st["station_type"]):
                continue
            out[mid] = {**st, "commodity_count": len(st["stock"]), "body": "",
                        "is_ground": _is_ground_station(st["station_type"])}
        for mid, st in self.last_outside.items():
            out[mid] = {**st, "commodity_count": len(st["offers"]), "outside": True}
        rows = [{k: v for k, v in s.items() if k not in ("stock", "commodities")} for s in out.values()]
        rows.sort(key=lambda s: (bool(s.get("outside")), float(s.get("dist_ly") or 0),
                                 float(s.get("dist_from_star_ls") or 1e9), str(s.get("name"))))
        return rows
