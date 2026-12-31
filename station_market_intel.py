"""Station Body/Distance & Market Data capture + Manifest Optimization for EDLogistics."""

from __future__ import annotations

import glob
import json
import logging
import math
import os
import threading
import time
from typing import Any, Callable

logger = logging.getLogger("EDLogisticsWebView2.StationMarketIntel")

_GROUND_STATION_TYPES = {
    "crateroutpost",
    "craterport",
    "surfacestation",
    "onfootsettlement",
}


def normalize_commodity_key(name: str) -> str:
    """Normalize an Elite Dangerous / Raven Colonial commodity name to a canonical key."""
    s = str(name or "").strip().lower()
    if s.startswith("$"):
        s = s[1:]
    if s.endswith("_name;"):
        s = s[:-6]
    elif s.endswith("_name"):
        s = s[:-5]
    return "".join(ch for ch in s if ch.isalnum())


def _is_ground_station(station_type: str) -> bool:
    st = str(station_type or "").strip().lower()
    if not st:
        return False
    return st in _GROUND_STATION_TYPES or "surface" in st or "crater" in st


def _is_construction_or_colonisation_station(
    station_name: str,
    station_type: str = "",
    station_name_localised: str = "",
) -> bool:
    """Return True if station represents a construction site or colonisation ship."""
    st = str(station_type or "").strip().lower()
    if st in {"spaceconstructiondepot", "planetaryconstructiondepot", "colonisationship"}:
        return True
    if "constructiondepot" in st or "colonisationship" in st:
        return True
    for raw in (station_name, station_name_localised):
        s = str(raw or "").strip().lower()
        if not s:
            continue
        if (
            s.startswith("$ext_panel_colonisationship")
            or s.startswith("planetary construction site:")
            or s.startswith("orbital construction site:")
            or "colonisation ship" in s
            or "colonization ship" in s
            or "construction site" in s
        ):
            return True
    return False


class StationMarketIntel:
    """Tracks latest Docked/Location per journal_dir, carrier docking, and station Market.json data."""

    def __init__(self, cache_path: str = ""):
        self.cache_path = str(cache_path or "").strip()
        self.lock = threading.RLock()
        self.latest_by_dir: dict[str, dict[str, Any]] = {}
        # Several games can write into one folder, so location is also kept per commander.
        self.latest_by_cmdr: dict[str, dict[str, Any]] = {}
        self.carriers_docked: dict[str, dict[str, Any]] = {}
        self.stations: dict[str, dict[str, Any]] = {}
        self._load_cache()

    def _load_cache(self) -> None:
        if not self.cache_path or not os.path.isfile(self.cache_path):
            return
        try:
            with open(self.cache_path, "r", encoding="utf-8", errors="ignore") as f:
                data = json.load(f)
            if isinstance(data, dict):
                with self.lock:
                    if isinstance(data.get("latest_by_dir"), dict):
                        self.latest_by_dir = data["latest_by_dir"]
                    if isinstance(data.get("latest_by_cmdr"), dict):
                        self.latest_by_cmdr = data["latest_by_cmdr"]
                    if isinstance(data.get("carriers_docked"), dict):
                        self.carriers_docked = data["carriers_docked"]
                    if isinstance(data.get("stations"), dict):
                        raw_stations = data["stations"]
                        filtered_stations = {}
                        pruned_count = 0
                        for mid, st in raw_stations.items():
                            if isinstance(st, dict) and _is_construction_or_colonisation_station(
                                st.get("name", ""), st.get("station_type", "")
                            ):
                                pruned_count += 1
                                continue
                            filtered_stations[mid] = st
                        self.stations = filtered_stations
                        if pruned_count:
                            logger.info(
                                "Pruned %d construction/colonisation station(s) from station_market_cache",
                                pruned_count,
                            )
                logger.debug(
                    "Loaded station_market_cache: %d station(s), %d carrier(s), %d dir(s)",
                    len(self.stations),
                    len(self.carriers_docked),
                    len(self.latest_by_dir),
                )
        except Exception as exc:
            logger.warning("Failed to load station_market_cache %s: %s", self.cache_path, exc)

    def _save_cache(self) -> None:
        if not self.cache_path:
            return
        try:
            with self.lock:
                payload = {
                    "latest_by_dir": self.latest_by_dir,
                    "latest_by_cmdr": self.latest_by_cmdr,
                    "carriers_docked": self.carriers_docked,
                    "stations": self.stations,
                }
            parent = os.path.dirname(self.cache_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp_path = f"{self.cache_path}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp_path, self.cache_path)
        except Exception as exc:
            logger.warning("Failed to save station_market_cache %s: %s", self.cache_path, exc)

    def _note_commander(self, commander: str, location: dict[str, Any]) -> None:
        name = str(commander or "").strip().lower()
        if not name or not location.get("system"):
            return
        with self.lock:
            have = self.latest_by_cmdr.get(name) or {}
            if str(location.get("timestamp") or "") >= str(have.get("timestamp") or ""):
                self.latest_by_cmdr[name] = dict(location)

    def get_commander_location(self, commanders: list[str]) -> dict[str, Any]:
        """Newest location among these commanders; any commander's if none is known."""
        with self.lock:
            found = [dict(self.latest_by_cmdr[n]) for n in
                     {str(c or "").strip().lower() for c in commanders or []} if n in self.latest_by_cmdr]
        if not found:
            return self.get_latest_commander_location()
        return max(found, key=lambda e: str(e.get("timestamp") or ""))

    def on_journal_event(self, ev: dict[str, Any], folder: str = "", save: bool = True, commander: str = "") -> bool:
        """Capture Docked, Location, CarrierLocation, and CarrierJump metadata."""
        if not isinstance(ev, dict):
            return False
        event_name = ev.get("event", "")
        changed = False

        if event_name in ("Docked", "Location"):
            station_name = str(ev.get("StationName") or "").strip()
            market_id = ev.get("MarketID")
            sys_name = str(ev.get("StarSystem") or "").strip()
            sys_addr = ev.get("SystemAddress")
            body = str(ev.get("Body") or "").strip()
            body_id = ev.get("BodyID")
            station_type = str(ev.get("StationType") or "").strip()
            dist_ls = ev.get("DistFromStarLS")
            ts = str(ev.get("timestamp") or "").strip()

            if folder and (sys_name or station_name):
                with self.lock:
                    self.latest_by_dir[folder] = {
                        "system": sys_name,
                        "system_address": sys_addr,
                        "body": body,
                        "body_id": body_id,
                        "station_name": station_name,
                        "station_type": station_type,
                        "market_id": market_id,
                        "dist_from_star_ls": dist_ls,
                        "timestamp": ts,
                    }
                    self._note_commander(commander, self.latest_by_dir[folder])
                    changed = True

            if market_id and station_name:
                mid_str = str(market_id).strip()
                if station_type == "FleetCarrier":
                    with self.lock:
                        self.carriers_docked[mid_str] = {
                            "market_id": mid_str,
                            "station_name": station_name,
                            "system": sys_name,
                            "system_address": sys_addr,
                            "body": body,
                            "body_id": body_id,
                            "dist_from_star_ls": dist_ls,
                            "timestamp": ts,
                        }
                        changed = True
                    logger.debug(
                        "Captured carrier dock %s (%s) @ %s / %s (%.1f Ls)",
                        station_name,
                        mid_str,
                        sys_name,
                        body or "?",
                        float(dist_ls or 0.0),
                    )
                else:
                    station_name_loc = str(ev.get("StationName_Localised") or "").strip()
                    if _is_construction_or_colonisation_station(station_name, station_type, station_name_loc):
                        with self.lock:
                            if mid_str in self.stations:
                                self.stations.pop(mid_str, None)
                                changed = True
                        logger.debug(
                            "Skipping construction/colonisation station %s (%s, type=%s)",
                            station_name,
                            mid_str,
                            station_type or "?",
                        )
                    else:
                        econs = []
                        for ec in (ev.get("StationEconomies") or []):
                            if isinstance(ec, dict):
                                en = str(ec.get("Name_Localised") or ec.get("Name") or "").strip()
                                if en:
                                    econs.append(en)
                        if not econs and ev.get("StationEconomy_Localised"):
                            econs.append(str(ev.get("StationEconomy_Localised")).strip())
                        with self.lock:
                            existing = dict(self.stations.get(mid_str) or {})
                            existing.update({
                                "market_id": mid_str,
                                "name": station_name,
                                "system": sys_name or existing.get("system", ""),
                                "system_address": sys_addr if sys_addr is not None else existing.get("system_address"),
                                "body": body or existing.get("body", ""),
                                "body_id": body_id if body_id is not None else existing.get("body_id"),
                                "dist_from_star_ls": dist_ls if dist_ls is not None else existing.get("dist_from_star_ls"),
                                "station_type": station_type or existing.get("station_type", ""),
                                "is_ground": _is_ground_station(station_type or existing.get("station_type", "")),
                                "economies": econs or existing.get("economies") or [],
                                "last_seen": ts or existing.get("last_seen", ""),
                            })
                            existing.setdefault("commodities", {})
                            self.stations[mid_str] = existing
                            changed = True
                        logger.debug(
                            "Captured station %s (%s) @ %s / %s (%.1f Ls)",
                            station_name,
                            mid_str,
                            sys_name,
                            body or "?",
                            float(dist_ls or 0.0),
                        )

        elif event_name == "FSDJump":
            sys_name = str(ev.get("StarSystem") or "").strip()
            sys_addr = ev.get("SystemAddress")
            body = str(ev.get("Body") or "").strip()
            ts = str(ev.get("timestamp") or "").strip()
            if folder and sys_name:
                with self.lock:
                    self.latest_by_dir[folder] = {
                        "system": sys_name,
                        "system_address": sys_addr,
                        "body": body,
                        "body_id": ev.get("BodyID"),
                        "station_name": "",
                        "station_type": "",
                        "market_id": None,
                        "dist_from_star_ls": 0.0,
                        "timestamp": ts,
                    }
                    self._note_commander(commander, self.latest_by_dir[folder])
                    changed = True

        elif event_name in ("CarrierLocation", "CarrierJump"):
            cid = str(ev.get("CarrierID") or "").strip()
            sys_name = str(ev.get("StarSystem") or "").strip()
            body = str(ev.get("Body") or "").strip()
            ts = str(ev.get("timestamp") or "").strip()
            if cid and sys_name:
                with self.lock:
                    existing = dict(self.carriers_docked.get(cid) or {"market_id": cid})
                    existing["system"] = sys_name
                    if body:
                        existing["body"] = body
                    if ts:
                        existing["timestamp"] = ts
                    self.carriers_docked[cid] = existing
                    changed = True

        if changed and save:
            self._save_cache()
        return changed

    def on_market_file(self, market_data: dict[str, Any], folder: str = "", save: bool = True) -> bool:
        """Capture Market.json commodity stock for non-carrier stations."""
        if not isinstance(market_data, dict):
            return False
        station_type = str(market_data.get("StationType") or "").strip()
        if station_type == "FleetCarrier":
            return False
        market_id = market_data.get("MarketID")
        station_name = str(market_data.get("StationName") or "").strip()
        if not market_id or not station_name:
            return False
        station_name_loc = str(market_data.get("StationName_Localised") or "").strip()
        if _is_construction_or_colonisation_station(station_name, station_type, station_name_loc):
            logger.debug(
                "Skipping Market.json for construction/colonisation station %s (%s, type=%s)",
                station_name,
                market_id,
                station_type or "?",
            )
            return False

        mid_str = str(market_id).strip()
        sys_name = str(market_data.get("StarSystem") or "").strip()
        ts = str(market_data.get("timestamp") or "").strip() or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        commodities: dict[str, dict[str, Any]] = {}
        for item in (market_data.get("Items") or []):
            if not isinstance(item, dict):
                continue
            stock = int(item.get("Stock") or 0)
            buy_price = int(item.get("BuyPrice") or 0)
            if stock <= 0 or buy_price <= 0:
                continue
            disp = str(item.get("Name_Localised") or item.get("Name") or "").strip()
            keys = set()
            for raw_k in (item.get("Name"), item.get("Name_Localised")):
                nk = normalize_commodity_key(str(raw_k or ""))
                if nk:
                    keys.add(nk)
            for nk in keys:
                commodities[nk] = {
                    "stock": stock,
                    "buy_price": buy_price,
                    "display_name": disp,
                }

        with self.lock:
            existing = dict(self.stations.get(mid_str) or {})
            dir_ctx = self.latest_by_dir.get(folder) or {}
            same_mid = str(dir_ctx.get("market_id") or "") == mid_str
            body = existing.get("body") or (dir_ctx.get("body", "") if same_mid else "")
            body_id = existing.get("body_id") if existing.get("body_id") is not None else (dir_ctx.get("body_id") if same_mid else None)
            dist_ls = existing.get("dist_from_star_ls") if existing.get("dist_from_star_ls") is not None else (dir_ctx.get("dist_from_star_ls") if same_mid else None)
            eff_type = station_type or existing.get("station_type", "")

            existing.update({
                "market_id": mid_str,
                "name": station_name,
                "system": sys_name or existing.get("system", ""),
                "body": body,
                "body_id": body_id,
                "dist_from_star_ls": dist_ls,
                "station_type": eff_type,
                "is_ground": _is_ground_station(eff_type),
                "commodities": commodities,
                "market_updated_at": ts,
                "last_seen": ts,
            })
            self.stations[mid_str] = existing

        logger.info(
            "Captured market data for %s (%s, %s, %.1f Ls): %d commodity entries in stock",
            station_name,
            sys_name or "?",
            body or "?",
            float(dist_ls or 0.0),
            len(commodities),
        )
        if save:
            self._save_cache()
        return True

    def scan_journal_dirs(self, journal_dirs: list[str], max_logs_per_dir: int = 8) -> dict[str, int]:
        """Scan recent journals and Market.json files across configured journal_dirs."""
        dirs_scanned = 0
        for folder in (journal_dirs or []):
            if not folder or not os.path.isdir(folder):
                continue
            dirs_scanned += 1
            try:
                logs = sorted(
                    glob.glob(os.path.join(folder, "Journal.*.log")),
                    key=lambda p: os.path.getmtime(p),
                )[-max_logs_per_dir:]
                for jf in logs:
                    try:
                        with open(jf, "r", encoding="utf-8", errors="ignore") as f:
                            commander = ""
                            wanted = ('"Docked"', '"Location"', '"FSDJump"', '"CarrierLocation"', '"CarrierJump"', '"Commander"', '"LoadGame"')
                            for line in f:
                                s = line.strip()
                                if not s or not any(w in s for w in wanted):
                                    continue
                                try:
                                    ev = json.loads(s)
                                    if ev.get("event") == "Commander":
                                        commander = str(ev.get("Name") or "")
                                    elif ev.get("event") == "LoadGame":
                                        commander = str(ev.get("Commander") or "")
                                    self.on_journal_event(ev, folder=folder, save=False, commander=commander)
                                except Exception:
                                    continue
                    except Exception as exc:
                        logger.debug("scan_journal_dirs error reading %s: %s", jf, exc)

                market_path = os.path.join(folder, "Market.json")
                if os.path.isfile(market_path):
                    try:
                        with open(market_path, "r", encoding="utf-8", errors="ignore") as mf:
                            mdata = json.load(mf)
                        self.on_market_file(mdata, folder=folder, save=False)
                    except Exception as exc:
                        logger.debug("scan_journal_dirs error reading %s: %s", market_path, exc)
            except Exception as exc:
                logger.debug("scan_journal_dirs error in %s: %s", folder, exc)

        self._save_cache()
        with self.lock:
            market_count = sum(1 for st in self.stations.values() if st.get("commodities"))
            summary = {
                "dirs_scanned": dirs_scanned,
                "stations_count": len(self.stations),
                "market_stations_count": market_count,
                "carriers_count": len(self.carriers_docked),
            }
        logger.info("Station/Market journal scan complete: %s", summary)
        return summary

    def get_carrier_info(
        self,
        linked_fc_ids: list[Any] | None = None,
        carrier_last_systems: dict[str, str] | None = None,
        carrier_last_bodies: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Resolve target carrier system/body/distance for route scoring."""
        for raw_cid in (linked_fc_ids or []):
            cid = str(raw_cid).strip()
            if not cid:
                continue
            with self.lock:
                docked = dict(self.carriers_docked.get(cid) or {})
            sys_name = docked.get("system") or (carrier_last_systems or {}).get(cid, "")
            body_name = docked.get("body") or (carrier_last_bodies or {}).get(cid, "")
            dist_ls = docked.get("dist_from_star_ls")
            if sys_name or body_name:
                return {
                    "carrier_id": cid,
                    "system": str(sys_name or "").strip(),
                    "body": str(body_name or "").strip(),
                    "dist_from_star_ls": dist_ls,
                }
        return {}

    def get_latest_commander_location(self) -> dict[str, Any]:
        """Return the most recent commander location across watched journal directories."""
        with self.lock:
            entries = [dict(v) for v in self.latest_by_dir.values() if isinstance(v, dict) and v.get("system")]
        if not entries:
            return {}
        entries.sort(key=lambda e: str(e.get("timestamp") or ""), reverse=True)
        return entries[0]

    def get_captured_stations(self, station_priorities: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Return captured stations sorted by proximity to the commander, merged with override priorities."""
        prio_map = station_priorities or {}
        cmdr_loc = self.get_latest_commander_location()
        cmdr_sys = str(cmdr_loc.get("system") or "").strip().lower()
        cmdr_body = str(cmdr_loc.get("body") or "").strip().lower()
        cmdr_ls = cmdr_loc.get("dist_from_star_ls")

        out = []
        with self.lock:
            for mid, st in self.stations.items():
                if _is_construction_or_colonisation_station(st.get("name", ""), st.get("station_type", "")):
                    continue
                p_cfg = prio_map.get(mid) or prio_map.get(st.get("name", "")) or {}
                try:
                    prio_val = max(1, min(100, int(p_cfg.get("priority", 50))))
                except (TypeError, ValueError):
                    prio_val = 50
                excluded = bool(p_cfg.get("excluded", False))
                comms = st.get("commodities") or {}
                unique_names = {v.get("display_name") or k for k, v in comms.items()}

                st_sys = str(st.get("system") or "").strip().lower()
                st_body = str(st.get("body") or "").strip().lower()
                st_ls = st.get("dist_from_star_ls")
                same_sys = 0 if (cmdr_sys and st_sys and cmdr_sys == st_sys) else 1
                same_body = 0 if (same_sys == 0 and cmdr_body and st_body and cmdr_body == st_body) else 1
                if st_ls is not None:
                    try:
                        st_ls_f = float(st_ls)
                        prox_ls = abs(st_ls_f - float(cmdr_ls)) if (same_sys == 0 and cmdr_ls is not None) else st_ls_f
                    except (TypeError, ValueError):
                        prox_ls = 999999.0
                else:
                    prox_ls = 999999.0

                out.append({
                    "market_id": mid,
                    "name": st.get("name", ""),
                    "system": st.get("system", ""),
                    "body": st.get("body", ""),
                    "dist_from_star_ls": st_ls,
                    "station_type": st.get("station_type", ""),
                    "is_ground": bool(st.get("is_ground", False)),
                    "commodity_count": len(unique_names),
                    "market_updated_at": st.get("market_updated_at", ""),
                    "priority": prio_val,
                    "excluded": excluded,
                    "same_system": same_sys == 0,
                    "_sort_key": (same_sys, same_body, prox_ls, len(unique_names) == 0, st_sys, str(st.get("name") or "").lower()),
                })
        out.sort(key=lambda s: s["_sort_key"])
        for s in out:
            s.pop("_sort_key", None)
        return out

    def clear_market_cache(self) -> None:
        with self.lock:
            self.stations = {}
        self._save_cache()
        logger.info("Cleared captured station market cache")


def _station_priority_cfg(st: dict[str, Any], station_priorities: dict[str, Any]) -> tuple[int, bool]:
    mid = str(st.get("market_id") or "")
    name = str(st.get("name") or "")
    cfg = station_priorities.get(mid) or station_priorities.get(name) or {}
    try:
        prio = int(cfg.get("priority", 50))
    except (TypeError, ValueError):
        prio = 50
    return prio, bool(cfg.get("excluded", False))


def _station_route_cost(
    st: dict[str, Any],
    prio: int,
    target_carrier_info: dict[str, Any] | None,
) -> tuple:
    carrier_sys = str((target_carrier_info or {}).get("system") or "").strip().lower()
    carrier_body = str((target_carrier_info or {}).get("body") or "").strip().lower()
    carrier_ls = (target_carrier_info or {}).get("dist_from_star_ls")

    st_sys = str(st.get("system") or "").strip().lower()
    st_body = str(st.get("body") or "").strip().lower()
    st_ls = st.get("dist_from_star_ls")

    same_sys = 0 if (carrier_sys and st_sys and carrier_sys == st_sys) else 1
    same_body = 0 if (same_sys == 0 and carrier_body and st_body and carrier_body == st_body) else 1
    ground_pen = 1 if st.get("is_ground") else 0

    if st_ls is not None:
        try:
            st_ls_f = float(st_ls)
            if same_sys == 0 and carrier_ls is not None:
                dist_ls = abs(st_ls_f - float(carrier_ls))
            else:
                dist_ls = st_ls_f
        except (TypeError, ValueError):
            dist_ls = 999999.0
    else:
        dist_ls = 999999.0

    dist_ly = float(st.get("dist_ly") or 0.0)  # set for markets outside the commanders' system
    return (-prio, dist_ly, same_sys, same_body, dist_ls, ground_pen, str(st.get("name") or "").lower())


def optimize_manifest_with_market_data(
    items: list[dict[str, Any]],
    market_stations: list[dict[str, Any]],
    manual_stations: list[dict[str, Any]],
    ship_capacities: list[int],
    station_priorities: dict[str, Any] | None = None,
    target_carrier_info: dict[str, Any] | None = None,
    fallback_generator: Callable[[list[dict[str, Any]], list[dict[str, Any]], list[int]], dict[str, Any]] | None = None,
    commodity_order_map: dict[str, int] | None = None,
) -> dict[str, Any]:
    """
    Optimize multi-station manifest using captured Market.json data, body/distance metadata,
    and user override priorities. Falls back to manual Stations & Economies if no market data exists.
    """
    if not ship_capacities:
        ship_capacities = [1320]
    avg_cap = max(1.0, sum(max(1, int(c)) for c in ship_capacities) / len(ship_capacities))
    prio_map = station_priorities or {}

    eligible_stations: list[dict[str, Any]] = []
    for st in (market_stations or []):
        if not isinstance(st, dict) or not st.get("commodities"):
            continue
        if _is_construction_or_colonisation_station(st.get("name", ""), st.get("station_type", "")):
            continue
        prio, excluded = _station_priority_cfg(st, prio_map)
        if excluded:
            continue
        st_copy = dict(st)
        st_copy["_prio"] = prio
        st_copy["_route_cost"] = _station_route_cost(st, prio, target_carrier_info)
        eligible_stations.append(st_copy)

    if not eligible_stations:
        if fallback_generator is not None:
            res = fallback_generator(items, manual_stations, ship_capacities)
            res["source"] = "manual"
            return res
        return {"rows": [], "trip_rows": set(), "total_trips": 0, "total_tons": 0, "source": "manual"}

    station_by_mid = {str(s["market_id"]): s for s in eligible_stations}
    assigned_by_station: dict[str, list[dict[str, Any]]] = {}
    tons_by_station: dict[str, int] = {}
    unmatched_items: list[dict[str, Any]] = []

    single_source: list[tuple[dict[str, Any], str]] = []
    multi_source: list[tuple[dict[str, Any], list[str]]] = []

    for item in (items or []):
        comm_name = str(item.get("commodity") or "").strip()
        try:
            qty = int(item.get("quantity", 0))
        except (TypeError, ValueError):
            continue
        if not comm_name or qty <= 0:
            continue
        ckey = normalize_commodity_key(comm_name)
        candidates = []
        for st in eligible_stations:
            cinfo = (st.get("commodities") or {}).get(ckey)
            if cinfo and int(cinfo.get("stock") or 0) > 0:
                candidates.append((st, int(cinfo.get("stock") or 0)))

        if not candidates:
            unmatched_items.append(item)
            continue

        full_stock = [st for st, stk in candidates if stk >= qty]
        if full_stock:
            full_stock.sort(key=lambda s: s["_route_cost"])
            if len(full_stock) == 1:
                single_source.append(({"commodity": comm_name, "quantity": qty, "ckey": ckey}, str(full_stock[0]["market_id"])))
            else:
                multi_source.append(({"commodity": comm_name, "quantity": qty, "ckey": ckey}, [str(s["market_id"]) for s in full_stock]))
        else:
            # Split across stations if no single station has full stock
            candidates.sort(key=lambda pair: (pair[0]["_route_cost"], -pair[1]))
            rem = qty
            for st, stk in candidates:
                if rem <= 0:
                    break
                take = min(rem, stk)
                mid = str(st["market_id"])
                assigned_by_station.setdefault(mid, []).append({"commodity": comm_name, "quantity": take, "ckey": ckey, "multi": False})
                tons_by_station[mid] = tons_by_station.get(mid, 0) + take
                rem -= take
            if rem > 0:
                unmatched_items.append({**item, "quantity": rem})

    for it, mid in single_source:
        assigned_by_station.setdefault(mid, []).append({**it, "multi": False})
        tons_by_station[mid] = tons_by_station.get(mid, 0) + it["quantity"]

    # Stage 2: Assign multi-source commodities to minimize extra ship-runs and consolidate stations
    multi_source.sort(key=lambda pair: -pair[0]["quantity"])
    for it, cand_mids in multi_source:
        qty = it["quantity"]
        best_mid = None
        best_score = None
        for mid in cand_mids:
            st = station_by_mid[mid]
            cur_tons = tons_by_station.get(mid, 0)
            runs_before = math.ceil(cur_tons / avg_cap) if cur_tons > 0 else 0
            runs_after = math.ceil((cur_tons + qty) / avg_cap)
            delta_runs = runs_after - runs_before
            already_used = 0 if cur_tons > 0 else 1
            score = (-st["_prio"], delta_runs, already_used, st["_route_cost"])
            if best_score is None or score < best_score:
                best_score = score
                best_mid = mid
        if best_mid is not None:
            assigned_by_station.setdefault(best_mid, []).append({**it, "multi": True, "cands": cand_mids})
            tons_by_station[best_mid] = tons_by_station.get(best_mid, 0) + qty

    # Stage 3: Consolidate partial-ship remainders if moving reduces total ship-runs
    for mid in list(assigned_by_station.keys()):
        cur_tons = tons_by_station.get(mid, 0)
        if cur_tons <= 0:
            continue
        rem = cur_tons % avg_cap
        if rem == 0:
            continue
        for it in list(assigned_by_station.get(mid, [])):
            if not it.get("multi") or it["quantity"] > rem:
                continue
            src_prio = station_by_mid[mid]["_prio"]
            for alt_mid in it.get("cands", []):
                if alt_mid == mid:
                    continue
                alt_prio = station_by_mid[alt_mid]["_prio"]
                if alt_prio < src_prio:
                    continue
                alt_tons = tons_by_station.get(alt_mid, 0)
                if alt_tons <= 0:
                    continue
                before = math.ceil(cur_tons / avg_cap) + math.ceil(alt_tons / avg_cap)
                after = math.ceil((cur_tons - it["quantity"]) / avg_cap) + math.ceil((alt_tons + it["quantity"]) / avg_cap)
                if after < before:
                    assigned_by_station[mid].remove(it)
                    tons_by_station[mid] -= it["quantity"]
                    assigned_by_station.setdefault(alt_mid, []).append(it)
                    tons_by_station[alt_mid] += it["quantity"]
                    cur_tons = tons_by_station[mid]
                    rem = cur_tons % avg_cap if cur_tons > 0 else 0
                    break

    # Pack into ship_capacities
    ordered_mids = sorted(
        [m for m, lst in assigned_by_station.items() if lst],
        key=lambda m: (station_by_mid[m]["_route_cost"], -tons_by_station.get(m, 0)),
    )

    output_rows: list[tuple[str, str, str, str]] = []
    trip_row_indexes: set[int] = set()
    current_trip = 1
    current_ship_idx = 1
    current_ship_used = 0
    is_new_trip = True
    max_trip_seen = 0
    total_tons = 0
    num_ships = len(ship_capacities)

    for mid in ordered_mids:
        st_name = station_by_mid[mid]["name"]
        if commodity_order_map:
            fallback_idx = len(commodity_order_map)
            st_items = sorted(
                assigned_by_station[mid],
                key=lambda x: (
                    commodity_order_map.get(normalize_commodity_key(x["commodity"]), fallback_idx),
                    x["commodity"].lower(),
                ),
            )
            logger.debug("Ordered %d item(s) at %s using commodity_order_map", len(st_items), st_name)
        else:
            st_items = sorted(assigned_by_station[mid], key=lambda x: (-x["quantity"], x["commodity"].lower()))
        for item in st_items:
            rem_qty = item["quantity"]
            total_tons += rem_qty
            while rem_qty > 0:
                if is_new_trip:
                    trip_row_indexes.add(len(output_rows))
                    output_rows.append(("Trip Number", str(current_trip), "", ""))
                    max_trip_seen = current_trip
                    is_new_trip = False
                cap = max(1, int(ship_capacities[current_ship_idx - 1]))
                space_left = cap - current_ship_used
                fill_qty = min(rem_qty, space_left)
                output_rows.append((f"Ship {current_ship_idx}", st_name, item["commodity"], str(fill_qty)))
                rem_qty -= fill_qty
                current_ship_used += fill_qty
                if current_ship_used >= cap:
                    current_ship_used = 0
                    current_ship_idx += 1
                    if current_ship_idx > num_ships:
                        current_ship_idx = 1
                        current_trip += 1
                        is_new_trip = True
        if current_ship_used > 0:
            current_ship_used = 0
            current_ship_idx += 1
            if current_ship_idx > num_ships:
                current_ship_idx = 1
                current_trip += 1
                is_new_trip = True

    source_mode = "market"
    if unmatched_items and fallback_generator is not None:
        fb = fallback_generator(unmatched_items, manual_stations, ship_capacities)
        source_mode = "hybrid" if output_rows else "manual"
        for row in fb.get("rows", []):
            if row[0] == "Trip Number":
                max_trip_seen += 1
                trip_row_indexes.add(len(output_rows))
                output_rows.append(("Trip Number", str(max_trip_seen), "", ""))
            else:
                output_rows.append(row)
        total_tons += int(fb.get("total_tons") or 0)

    logger.info(
        "Optimized manifest (source=%s): %d station(s), %d trip(s), %d t total",
        source_mode,
        len(ordered_mids),
        max_trip_seen,
        total_tons,
    )
    return {
        "rows": output_rows,
        "trip_rows": trip_row_indexes,
        "total_trips": max_trip_seen,
        "total_tons": total_tons,
        "source": source_mode,
        "stations_used": [station_by_mid[m]["name"] for m in ordered_mids],
    }
