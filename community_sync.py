"""Community Data Sync Engine (EDDN, EDSM, Ananke) for EDLogistics."""

from __future__ import annotations

import datetime
import glob
import hashlib
import json
import logging
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("EDLogisticsWebView2.CommunitySync")

try:
    from enhanced_ingest import EnhancedIngest
except Exception:  # pragma: no cover
    EnhancedIngest = None  # type: ignore[assignment,misc]

EDDN_UPLOAD_URL = "https://eddn.edcd.io:4430/upload/"
EDSM_JOURNAL_URL = "https://www.edsm.net/api-journal-v1"
EDSM_DISCARD_URL = "https://www.edsm.net/api-journal-v1/discard"
EDSM_RANKS_URL = "https://www.edsm.net/api-commander-v1/get-ranks"
ANANKE_HEALTH_URL = "https://gdr.projectgaltea.org/api/health"
ANANKE_EDMC_BATCH_URL = "https://gdr.projectgaltea.org/api/edmc/batch"
ANANKE_V2_INGEST_URL = "https://gdr.projectgaltea.org/api/v2/ingest/batch"

ANANKE_DISALLOWED_KEYS = {
    "Commander", "FID", "Credits", "Loan", "ShipID", "SquadronName",
    "ActiveFine", "Wanted", "MyReputation", "HomeSystem", "HappiestSystem",
    "SquadronFaction", "BoostUsed", "FuelLevel", "FuelUsed", "CockpitBreach",
}

_UTC_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
_INVALID_VERSION_RE = re.compile(r"(beta|alpha|test|gamma)", re.IGNORECASE)
_OUTFITTING_MODULE_RE = re.compile(r"^(?:int|hpt|armour)_", re.IGNORECASE)

EDDN_DISALLOWED_KEYS = {
    "ActiveFine", "BoostUsed", "CockpitBreach", "FuelLevel", "FuelUsed",
    "JumpDist", "Latitude", "Longitude", "Wanted", "MyReputation",
    "SquadronFaction", "HappiestSystem", "HomeSystem", "Credits", "Loan",
    "Bounty", "Fines", "OnFoot", "InSRV",
}

EDDN_JOURNAL1_EVENTS = {"Docked", "FSDJump", "Location", "Scan", "CarrierJump"}

EDDN_JOURNAL_EVENTS = EDDN_JOURNAL1_EVENTS | {
    "FSSDiscoveryScan", "FSSAllBodiesFound", "FSSBodySignals",
    "ScanBaryCentre", "SAASignalsFound", "ApproachSettlement", "CodexEntry",
}


def _is_valid_utc_timestamp(ts: Any) -> bool:
    return isinstance(ts, str) and bool(_UTC_TS_RE.match(ts.strip()))


def _is_valid_live_gameversion(gv: Any) -> bool:
    s = str(gv or "").strip()
    if not s or not s.startswith("4."):
        return False
    if _INVALID_VERSION_RE.search(s):
        return False
    return True


def _is_valid_star_pos(pos: Any) -> bool:
    if not isinstance(pos, (list, tuple)) or len(pos) != 3:
        return False
    return all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in pos)


def sanitize_ananke_payload(obj: Any) -> Any:
    """Recursively strip *_Localised, None values, and PII/disallowed keys from an Ananke payload."""
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            if k.endswith("_Localised") or v is None or k in ANANKE_DISALLOWED_KEYS:
                continue
            out[k] = sanitize_ananke_payload(v)
        return out
    if isinstance(obj, list):
        return [sanitize_ananke_payload(x) for x in obj]
    return obj


def sanitize_eddn_message(obj: Any, preserve_keys: Optional[Set[str]] = None) -> Any:
    """Recursively strip *_Localised, None values, and private/disallowed keys from an EDDN payload."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if v is None or k.endswith("_Localised"):
                continue
            if k in EDDN_DISALLOWED_KEYS and (not preserve_keys or k not in preserve_keys):
                continue
            out[k] = sanitize_eddn_message(v, preserve_keys=preserve_keys)
        return out
    if isinstance(obj, list):
        return [sanitize_eddn_message(x, preserve_keys=preserve_keys) for x in obj]
    return obj


def _clean_eddn_commodity_name(raw: Any) -> str:
    s = str(raw or "").strip()
    if s.startswith("$"):
        s = s[1:]
    if s.lower().endswith("_name;"):
        s = s[:-6]
    elif s.endswith(";"):
        s = s[:-1]
    return s.lower()


def _normalize_eddn_bracket(val: Any) -> Any:
    if val == "":
        return ""
    try:
        iv = int(val)
        return iv if iv in (0, 1, 2, 3) else 0
    except (TypeError, ValueError):
        return 0


def _transform_market_to_commodity3(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    sys_name = str(data.get("StarSystem") or "").strip()
    st_name = str(data.get("StationName") or "").strip()
    market_id = data.get("MarketID")
    ts = str(data.get("timestamp") or "").strip()
    if not sys_name or not st_name or market_id is None or not _is_valid_utc_timestamp(ts):
        return None
    commodities = []
    for it in (data.get("Items") or []):
        if not isinstance(it, dict):
            continue
        cat_raw = str(it.get("Category") or "").strip().lower()
        cat_name = str(it.get("categoryname") or it.get("Category_Localised") or "").strip().lower()
        if cat_raw == "$market_category_nonmarketable;" or cat_name == "nonmarketable":
            continue
        if str(it.get("legality") or it.get("Legality") or "").strip():
            continue
        cname = _clean_eddn_commodity_name(it.get("Name"))
        if not cname or cname in ("drones", "limpets"):
            continue
        stock_b = _normalize_eddn_bracket(it.get("StockBracket", 0))
        demand_b = _normalize_eddn_bracket(it.get("DemandBracket", 0))
        entry: Dict[str, Any] = {
            "name": cname,
            "meanPrice": int(it.get("MeanPrice") or 0),
            "buyPrice": int(it.get("BuyPrice") or 0),
            "stock": int(it.get("Stock") or 0),
            "stockBracket": stock_b,
            "sellPrice": int(it.get("SellPrice") or 0),
            "demand": int(it.get("Demand") or 0),
            "demandBracket": demand_b,
        }
        status_flags = it.get("StatusFlags") or it.get("statusFlags")
        if isinstance(status_flags, list):
            cleaned_flags = [str(f).strip() for f in status_flags if str(f).strip()]
            if cleaned_flags:
                entry["statusFlags"] = cleaned_flags
        commodities.append(entry)
    if not commodities:
        return None
    out: Dict[str, Any] = {
        "systemName": sys_name,
        "stationName": st_name,
        "marketId": int(market_id),
        "timestamp": ts,
        "commodities": commodities,
    }
    st_type = str(data.get("StationType") or "").strip()
    if st_type:
        out["stationType"] = st_type
    dock_access = str(data.get("CarrierDockingAccess") or "").strip()
    if dock_access:
        out["carrierDockingAccess"] = dock_access
    return out


def _transform_shipyard_to_shipyard2(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    sys_name = str(data.get("StarSystem") or "").strip()
    st_name = str(data.get("StationName") or "").strip()
    market_id = data.get("MarketID")
    ts = str(data.get("timestamp") or "").strip()
    if not sys_name or not st_name or market_id is None or not _is_valid_utc_timestamp(ts):
        return None
    ships = []
    for it in (data.get("PriceList") or []):
        if isinstance(it, dict) and it.get("ShipType"):
            sname = _clean_eddn_commodity_name(it["ShipType"])
            if sname:
                ships.append(sname)
    if not ships:
        return None
    return {
        "systemName": sys_name,
        "stationName": st_name,
        "marketId": int(market_id),
        "timestamp": ts,
        "ships": ships,
    }


def _transform_outfitting_to_outfitting2(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    sys_name = str(data.get("StarSystem") or "").strip()
    st_name = str(data.get("StationName") or "").strip()
    market_id = data.get("MarketID")
    ts = str(data.get("timestamp") or "").strip()
    if not sys_name or not st_name or market_id is None or not _is_valid_utc_timestamp(ts):
        return None
    modules = []
    for it in (data.get("Items") or []):
        if isinstance(it, dict) and it.get("Name"):
            m = str(it["Name"]).strip()
            if m and _OUTFITTING_MODULE_RE.match(m):
                modules.append(m)
    if not modules:
        return None
    return {
        "systemName": sys_name,
        "stationName": st_name,
        "marketId": int(market_id),
        "timestamp": ts,
        "modules": modules,
    }


def _transform_navroute_to_navroute1(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    ts = str(data.get("timestamp") or "").strip()
    route = data.get("Route")
    if not _is_valid_utc_timestamp(ts) or not isinstance(route, list) or not route:
        return None
    cleaned_route = []
    for hop in route:
        if not isinstance(hop, dict):
            continue
        if not hop.get("StarSystem") or hop.get("SystemAddress") is None or not _is_valid_star_pos(hop.get("StarPos")):
            continue
        cleaned_route.append({
            "StarSystem": str(hop["StarSystem"]),
            "SystemAddress": int(hop["SystemAddress"]),
            "StarPos": list(hop["StarPos"]),
            "StarClass": str(hop.get("StarClass") or ""),
        })
    if not cleaned_route:
        return None
    return {
        "timestamp": ts,
        "Route": cleaned_route,
    }


def _read_matching_companion_json(
    jdir: str,
    fname: str,
    ev: Dict[str, Any],
    attempts: int = 3,
    delay: float = 0.15,
) -> Optional[Dict[str, Any]]:
    """Read companion JSON with retry-on-truncation and stale-file verification against journal event."""
    path = os.path.join(jdir, fname)
    ev_market_id = ev.get("MarketID")
    ev_station = str(ev.get("StationName") or "").strip()
    ev_system = str(ev.get("StarSystem") or "").strip()

    for i in range(attempts):
        data = None
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = None

        if isinstance(data, dict):
            matched = True
            if ev_market_id is not None and data.get("MarketID") != ev_market_id:
                matched = False
            if ev_station and str(data.get("StationName") or "").strip() != ev_station:
                matched = False
            if ev_system and str(data.get("StarSystem") or "").strip() != ev_system:
                matched = False
            if matched:
                return data
            logger.debug(
                "Stale %s (attempt %d/%d): file=(%s, %s, %s) != event=(%s, %s, %s)",
                fname,
                i + 1,
                attempts,
                data.get("MarketID"),
                data.get("StationName"),
                data.get("StarSystem"),
                ev_market_id,
                ev_station,
                ev_system,
            )
        if i < attempts - 1:
            time.sleep(delay)
    return None


def _has_localised_or_disallowed(
    obj: Any,
    disallowed: Set[str],
) -> Optional[str]:
    """Recursively check for *_Localised or disallowed keys anywhere in an EDDN message."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.endswith("_Localised"):
                return f"forbidden key {k}"
            if k in disallowed:
                return f"disallowed personal key {k}"
            nested = _has_localised_or_disallowed(v, disallowed)
            if nested:
                return nested
    elif isinstance(obj, list):
        for item in obj:
            nested = _has_localised_or_disallowed(item, disallowed)
            if nested:
                return nested
    return None


def _validate_eddn_payload(schema_ref: str, payload: Dict[str, Any]) -> Tuple[bool, str]:
    """Local pre-flight validator enforcing EDCD/EDDN, Inara, and Spansh compliance."""
    if not isinstance(payload, dict):
        return False, "payload is not a dict"
    base_schema = str(schema_ref or "").removesuffix("/test")

    header = payload.get("header")
    if not isinstance(header, dict):
        return False, "missing header"
    expected_hdr = {"uploaderID", "softwareName", "softwareVersion", "gameversion", "gamebuild"}
    if set(header.keys()) != expected_hdr:
        return False, f"invalid header keys {sorted(header.keys())}"
    if not str(header.get("uploaderID") or "").strip():
        return False, "empty header.uploaderID"
    if header.get("softwareName") != "EDLogistics":
        return False, "invalid header.softwareName"
    if not str(header.get("softwareVersion") or "").strip():
        return False, "empty header.softwareVersion"
    if not _is_valid_live_gameversion(header.get("gameversion")):
        return False, f"invalid or non-live gameversion {header.get('gameversion')!r}"
    if not str(header.get("gamebuild") or "").strip():
        return False, "empty header.gamebuild"

    msg = payload.get("message")
    if not isinstance(msg, dict):
        return False, "missing message"
    if not _is_valid_utc_timestamp(msg.get("timestamp")):
        return False, f"non-UTC or invalid timestamp {msg.get('timestamp')!r}"
    if not isinstance(msg.get("horizons"), bool) or not isinstance(msg.get("odyssey"), bool):
        return False, "horizons and odyssey must be explicit booleans"

    preserve: Set[str] = set()
    if base_schema == "https://eddn.edcd.io/schemas/approachsettlement/1":
        preserve = {"Latitude", "Longitude"}
    disallowed = set(EDDN_DISALLOWED_KEYS) - preserve
    if base_schema == "https://eddn.edcd.io/schemas/codexentry/1":
        disallowed |= {"VoucherAmount", "IsNewEntry", "NewTraitsDiscovered"}

    bad_key = _has_localised_or_disallowed(msg, disallowed)
    if bad_key:
        return False, bad_key

    if base_schema == "https://eddn.edcd.io/schemas/commodity/3":
        if not str(msg.get("systemName") or "").strip() or not str(msg.get("stationName") or "").strip():
            return False, "commodity/3 missing systemName or stationName"
        if not isinstance(msg.get("marketId"), int) or isinstance(msg.get("marketId"), bool):
            return False, "commodity/3 missing integer marketId"
        comms = msg.get("commodities")
        if not isinstance(comms, list) or not comms:
            return False, "commodity/3 commodities must be non-empty list"
        for opt_arr in ("economies", "prohibited"):
            if opt_arr in msg and (not isinstance(msg[opt_arr], list) or not msg[opt_arr]):
                return False, f"commodity/3 {opt_arr} must be omitted when empty"
        for opt_str in ("stationType", "carrierDockingAccess"):
            if opt_str in msg and (not isinstance(msg[opt_str], str) or not msg[opt_str].strip()):
                return False, f"commodity/3 {opt_str} must be non-empty string when present"
    elif base_schema == "https://eddn.edcd.io/schemas/shipyard/2":
        if not str(msg.get("systemName") or "").strip() or not str(msg.get("stationName") or "").strip():
            return False, "shipyard/2 missing systemName or stationName"
        if not isinstance(msg.get("marketId"), int):
            return False, "shipyard/2 missing marketId"
        if not isinstance(msg.get("ships"), list) or not msg["ships"]:
            return False, "shipyard/2 ships must be non-empty list"
    elif base_schema == "https://eddn.edcd.io/schemas/outfitting/2":
        if not str(msg.get("systemName") or "").strip() or not str(msg.get("stationName") or "").strip():
            return False, "outfitting/2 missing systemName or stationName"
        if not isinstance(msg.get("marketId"), int):
            return False, "outfitting/2 missing marketId"
        if not isinstance(msg.get("modules"), list) or not msg["modules"]:
            return False, "outfitting/2 modules must be non-empty list"
    elif base_schema == "https://eddn.edcd.io/schemas/navroute/1":
        if not isinstance(msg.get("Route"), list) or not msg["Route"]:
            return False, "navroute/1 Route must be non-empty list"
    elif base_schema == "https://eddn.edcd.io/schemas/journal/1":
        if msg.get("event") not in EDDN_JOURNAL1_EVENTS:
            return False, f"journal/1 disallowed event {msg.get('event')!r}"
        if "ActiveState" in msg:
            return False, "journal/1 top-level personal ActiveState not allowed"
        if not str(msg.get("StarSystem") or "").strip():
            return False, "journal/1 missing StarSystem"
        if msg.get("SystemAddress") is None or not isinstance(msg.get("SystemAddress"), int):
            return False, "journal/1 missing SystemAddress"
        if not _is_valid_star_pos(msg.get("StarPos")):
            return False, "journal/1 missing or invalid StarPos"
    elif base_schema in (
        "https://eddn.edcd.io/schemas/fssdiscoveryscan/1",
        "https://eddn.edcd.io/schemas/fssallbodiesfound/1",
        "https://eddn.edcd.io/schemas/fssbodysignals/1",
        "https://eddn.edcd.io/schemas/scanbarycentre/1",
        "https://eddn.edcd.io/schemas/saasignalsfound/1",
    ):
        if not str(msg.get("StarSystem") or "").strip():
            return False, f"{base_schema} missing StarSystem"
        if msg.get("SystemAddress") is None or not isinstance(msg.get("SystemAddress"), int):
            return False, f"{base_schema} missing SystemAddress"
        if not _is_valid_star_pos(msg.get("StarPos")):
            return False, f"{base_schema} missing or invalid StarPos"
    elif base_schema == "https://eddn.edcd.io/schemas/approachsettlement/1":
        for req_str in ("StarSystem", "BodyName", "Name"):
            if not str(msg.get(req_str) or "").strip():
                return False, f"approachsettlement/1 missing {req_str}"
        if msg.get("SystemAddress") is None or msg.get("BodyID") is None:
            return False, "approachsettlement/1 missing SystemAddress or BodyID"
        if not _is_valid_star_pos(msg.get("StarPos")):
            return False, "approachsettlement/1 missing or invalid StarPos"
        lat, lon = msg.get("Latitude"), msg.get("Longitude")
        if not isinstance(lat, (int, float)) or isinstance(lat, bool) or not isinstance(lon, (int, float)) or isinstance(lon, bool):
            return False, "approachsettlement/1 missing Latitude or Longitude"
    elif base_schema == "https://eddn.edcd.io/schemas/codexentry/1":
        for req_str in ("System", "Region", "Category", "SubCategory", "Name"):
            if not str(msg.get(req_str) or "").strip():
                return False, f"codexentry/1 missing {req_str}"
        if msg.get("SystemAddress") is None or not _is_valid_star_pos(msg.get("StarPos")):
            return False, "codexentry/1 missing SystemAddress or StarPos"
    else:
        return False, f"unsupported schema {schema_ref}"

    return True, ""


def verify_edsm_key(cmdr_name: str, api_key: str, app_version: str = "2.5.1") -> Dict[str, Any]:
    cmdr = str(cmdr_name or "").strip()
    key = str(api_key or "").strip()
    if not cmdr or not key:
        return {"ok": False, "error": "Commander name and EDSM API key are required."}
    q = urllib.parse.urlencode({"commanderName": cmdr, "apiKey": key})
    req = urllib.request.Request(
        f"{EDSM_RANKS_URL}?{q}",
        headers={"User-Agent": f"EDLogistics/{app_version}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if int(data.get("msgnum", 0)) == 100:
            return {"ok": True}
        return {"ok": False, "error": data.get("msg") or "EDSM rejected key."}
    except urllib.error.HTTPError as exc:
        try:
            exc.close()
        except Exception:
            pass
        return {"ok": False, "error": f"HTTP {exc.code}: {exc.reason}"}
    except Exception as exc:
        return {"ok": False, "error": re.sub(r"apiKey=[^&\s]+", "apiKey=<REDACTED>", str(exc))}


NOT_MATCHED = ("The GDR could not match this commander. Allow sending the commander name, or sign in to Atlas with this commander once.")


def _public_parts(rec: Dict[str, Any]) -> Dict[str, Any]:
    """A system record without anything personal: system, stations, market, outfitting, shipyard."""
    out = {k: v for k, v in rec.items() if k not in ("_v2", "bodies", "stations", "_cmdr")}
    if rec.get("stations"):
        out["stations"] = [{k: v for k, v in st.items() if k != "bartender"} for st in rec["stations"]]
    return out


def _merge_system(old: Dict[str, Any], new: Dict[str, Any]) -> Dict[str, Any]:
    """Combine two queued records of one system without losing entries; `new` wins on conflicts."""
    out = dict(old)
    for key, val in new.items():
        if key == "_v2":
            extras = {k: list(v) for k, v in (old.get("_v2") or {}).items()}
            for name, items in (val or {}).items():
                extras.setdefault(name, []).extend(items)
            out["_v2"] = extras
        elif key in ("stations", "bodies"):
            id_key = "marketId" if key == "stations" else "bodyId"
            rows = [dict(r) for r in old.get(key) or []]
            for row in val or []:
                ident = row.get(id_key) if row.get(id_key) is not None else row.get("name")
                hit = next((r for r in rows
                            if (r.get(id_key) if r.get(id_key) is not None else r.get("name")) == ident), None)
                if hit is None:
                    rows.append(dict(row))
                else:
                    hit.update(row)
            out[key] = rows
        else:
            out[key] = val
    return out


def _split_batch(systems: List[Dict[str, Any]], max_systems: int, max_entries: int,
                 max_bytes: int) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return (records for this request, records that stay queued)."""
    taken: List[Dict[str, Any]] = []
    rest: List[Dict[str, Any]] = []
    entries_left = max_entries
    bytes_left = max_bytes - 1024  # room for the envelope
    for rec in systems:
        if len(taken) >= max_systems:
            rest.append(rec)
            continue
        now_part: Dict[str, List[Any]] = {}
        later: Dict[str, List[Any]] = {}
        for name, items in (rec.get("_v2") or {}).items():
            fits = list(items)[:entries_left]
            entries_left -= len(fits)
            if fits:
                now_part[name] = fits
            if len(items) > len(fits):
                later[name] = list(items)[len(fits):]
        part = dict(rec, _v2=now_part)
        size = len(json.dumps(part, separators=(",", ":")).encode("utf-8")) + 1
        if taken and size > bytes_left:
            rest.append(rec)
            entries_left += sum(len(v) for v in now_part.values())
            continue
        bytes_left -= size
        taken.append(part)
        if later:
            base = {k: v for k, v in rec.items() if k not in ("stations", "bodies", "_v2")}
            rest.append(dict(base, _v2=later))
    return taken, rest


class CommunitySyncEngine:
    """Background worker for live EDDN and EDSM uploads."""

    def __init__(self, app_version: str = "2.5.1", config: Optional[Dict[str, Any]] = None):
        self.app_version = app_version
        self.lock = threading.RLock()
        self.config: Dict[str, Any] = dict(config or {})
        self.contexts: Dict[str, Dict[str, Any]] = {}
        self._queue: queue.Queue = queue.Queue()
        self._edsm_buffers: Dict[str, List[Dict[str, Any]]] = {}
        self._edsm_discard: Optional[set] = None
        self._ananke_buffers: Dict[Tuple[str, int], Dict[str, Any]] = {}  # (commander FID, id64)
        self._ananke_blocked: Dict[str, float] = {}  # FID -> held until, after a 403
        self._ananke_v2_supported: bool = False
        self._ananke_last_probe_ts: float = 0.0
        self._ananke_last_flush_ts: float = time.time()
        self._ananke_system_records: Dict[int, Dict[str, Any]] = {}
        self._ananke_health: Dict[str, Any] = {
            "superIngest": True,
            "lists": {"prospecting", "exobiology", "codex", "settlements", "colonisation_depots",
                      "signals", "communityGoals", "corridors", "slots", "facilities", "plans", "app"},
            "stationLists": {"market", "outfitting", "shipyard", "bartender"},
            "appKinds": {"carrier_target", "hauling", "trip", "note"},
            "batchSystems": 250,
            "batchBytes": 8 * 1024 * 1024,
            "batchEntries": 500,
        }
        # After a 401 we stop sending until the key changes.
        self._ananke_auth_fp: str = ""
        self._ananke_auth_until: float = 0.0
        # System updates are kept on disk until the server accepts them (entry 24)
        queue_dir = os.path.dirname(str(self.config.get("enhanced_queue_path") or ""))
        self._ananke_queue_path = os.path.join(queue_dir, "ananke_batch_queue.json") if queue_dir else ""
        self._ananke_dirty = False
        self._ananke_fresh = False  # something new to send
        self._ananke_saved_ts = 0.0
        self._ananke_next_try = 0.0
        self._ananke_limit: Dict[str, Dict[str, int]] = {}  # per FID, smaller limits after a 400/413
        self._ananke_flush_lock = threading.Lock()
        self._load_ananke_queue()
        self._commodity_dedup_cache: Dict[int, Tuple[str, float]] = {}
        self.stats: Dict[str, Any] = {
            "eddn_sent": 0,
            "edsm_sent": 0,
            "ananke_sent": 0,
            "ananke_protocol": "v1-edmc-batch",
            "last_upload_ts": 0.0,
            "last_error": "",
        }
        self._recent_logs: List[Dict[str, Any]] = []
        self.enhanced = None
        if EnhancedIngest is not None:
            try:
                self.enhanced = EnhancedIngest(app_version, str(self.config.get("enhanced_queue_path") or ""))
                self.enhanced.update_config(self.config)
                if self.config.get("enhanced_queue_path"):
                    self.enhanced.start()
            except Exception as exc:
                logger.warning("Enhanced ingest unavailable: %s", exc)
        self._stop_event = threading.Event()
        self._worker = threading.Thread(target=self._run_loop, daemon=True)
        self._worker.start()

    def stop(self) -> None:
        """Stop the background worker and flush pending Ananke/EDSM batches."""
        self._stop_event.set()
        if self._worker is not threading.current_thread():
            self._worker.join(timeout=3.0)
        if self.enhanced is not None:
            try:
                self.enhanced.stop()
            except Exception:
                pass
        try:
            self._flush_ananke_batches()
        except Exception:
            pass
        self._save_ananke_queue()
        try:
            self._flush_batches()
        except Exception:
            pass

    def update_config(self, config: Dict[str, Any]) -> None:
        with self.lock:
            self.config = dict(config or {})
            api_key = str(self.config.get("ananke_api_key") or "").strip()
            fp = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12] if api_key else ""
            if fp and fp != self._ananke_auth_fp:
                self._ananke_auth_fp = ""
                self._ananke_auth_until = 0.0
            if self.enhanced is not None:
                keep = self.enhanced.cfg.get("enhanced_queue_path")
                merged = dict(self.config)
                merged.setdefault("enhanced_queue_path", keep)
                self.enhanced.update_config(merged)

    def _record_log(self, provider: str, target: str, ok: bool, status: int, detail: str) -> None:
        entry = {
            "ts": time.time(),
            "provider": provider,
            "target": target,
            "ok": bool(ok),
            "status": int(status or 0),
            "detail": str(detail or "").strip(),
        }
        with self.lock:
            self._recent_logs.append(entry)
            if len(self._recent_logs) > 50:
                self._recent_logs = self._recent_logs[-50:]

    def get_status(self) -> Dict[str, Any]:
        with self.lock:
            out = dict(self.stats)
            out["recent_logs"] = list(self._recent_logs)
            if self.enhanced is not None:
                enh_st = self.enhanced.get_status()
                out["enhanced"] = enh_st
                if not out.get("last_error") and self.config.get("enhanced_enabled") and enh_st.get("last_error"):
                    out["last_error"] = enh_st["last_error"]
            return out

    def queue_places_update(
        self,
        system_id64: int,
        system_name: str,
        cmdr: str = "",
        pos: Any = None,
        slots: Optional[List[Dict[str, Any]]] = None,
        facilities: Optional[List[Dict[str, Any]]] = None,
        plans: Optional[List[Dict[str, Any]]] = None,
        app: Optional[List[Dict[str, Any]]] = None,
        fid: str = "",
    ) -> None:
        """Queue app-known system data (Entries 15, 16, 23) for /api/v2/ingest/batch."""
        if system_id64 is None or not system_name:
            return
        try:
            id64 = int(system_id64)
        except (TypeError, ValueError):
            return
        with self.lock:
            fid = str(fid or "").strip() or self._fid_for(cmdr)
            if self._is_ignored(fid, cmdr):
                return
            sys_rec = self._ananke_buffers.setdefault((fid, id64), {
                "id64": id64,
                "name": str(system_name).strip(),
                "_fid": fid,
                "_v2": {},
            })
            if isinstance(pos, list) and len(pos) == 3:
                try:
                    sys_rec["coords"] = {"x": float(pos[0]), "y": float(pos[1]), "z": float(pos[2])}
                except (TypeError, ValueError):
                    pass
            if cmdr:
                sys_rec["_cmdr"] = str(cmdr).strip()
            for lname, entries in (("slots", slots), ("facilities", facilities), ("plans", plans), ("app", app)):
                if isinstance(entries, list) and entries:
                    sys_rec.setdefault("_v2", {}).setdefault(lname, []).extend(entries)
            self._ananke_dirty = True

    def get_enhanced_places(
        self,
        system_id64: Optional[int] = None,
        since: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Read back slots, facilities, plans, and app entries via GET /api/enhanced/places."""
        if self.enhanced is None:
            return {"ok": False, "error": "Enhanced ingest unavailable."}
        return self.enhanced.get_places(system_id64=system_id64, since=since)

    def _get_ctx(self, journal_dir: str) -> Dict[str, Any]:
        return self.contexts.setdefault(journal_dir, {
            "cmdr": "",
            "fid": "",
            "gameversion": "",
            "gamebuild": "",
            "fileheader": None,
            "horizons": True,
            "odyssey": True,
            "system_name": "",
            "system_address": None,
            "star_pos": None,
            "station_name": "",
            "market_id": None,
            "ship_id": None,
            "game_mode": "",
            "in_main_menu": False,
        })

    def seed_context_from_event(self, journal_dir: str, ev: Dict[str, Any]) -> None:
        """Seed per-folder session context from a historical/startup journal event without uploading."""
        self.on_journal_event(ev, journal_dir=journal_dir, is_live=False)

    def _fallback_seed_fileheader(self, ctx: Dict[str, Any], jdir: str) -> None:
        """Attempt to read the first line (Fileheader) of the latest Journal.*.log in jdir."""
        if not jdir or not os.path.isdir(jdir):
            return
        try:
            files = sorted(
                glob.glob(os.path.join(jdir, "Journal.*.log")),
                key=lambda p: os.path.getmtime(p),
                reverse=True,
            )
            if not files:
                return
            with open(files[0], "r", encoding="utf-8", errors="ignore") as f:
                first_line = f.readline().strip()
            if not first_line:
                return
            ev = json.loads(first_line)
            if not isinstance(ev, dict) or ev.get("event") != "Fileheader":
                return
            gv = str(ev.get("gameversion") or "").strip()
            gb = str(ev.get("build") or "").strip()
            if gv and not ctx.get("gameversion"):
                ctx["gameversion"] = gv
            if gb and not ctx.get("gamebuild"):
                ctx["gamebuild"] = gb
            if "Horizons" in ev:
                ctx["horizons"] = bool(ev["Horizons"])
            if "Odyssey" in ev:
                ctx["odyssey"] = bool(ev["Odyssey"])
            if not ctx.get("fileheader"):
                ctx["fileheader"] = dict(ev)
            with self.lock:
                live_ctx = self._get_ctx(jdir)
                if gv and not live_ctx.get("gameversion"):
                    live_ctx["gameversion"] = gv
                if gb and not live_ctx.get("gamebuild"):
                    live_ctx["gamebuild"] = gb
                if "Horizons" in ev:
                    live_ctx["horizons"] = bool(ev["Horizons"])
                if "Odyssey" in ev:
                    live_ctx["odyssey"] = bool(ev["Odyssey"])
                if not live_ctx.get("fileheader"):
                    live_ctx["fileheader"] = dict(ev)
        except Exception as exc:
            logger.debug("Fallback Fileheader read failed for %s: %s", jdir, exc)

    def on_journal_event(self, ev: Dict[str, Any], journal_dir: str = "", is_live: bool = False,
                         journal_path: str = "") -> None:
        if not isinstance(ev, dict):
            return
        if self.enhanced is not None and journal_path:
            try:
                self.enhanced.on_event(ev, journal_path, journal_dir, is_live)
            except Exception as exc:
                logger.debug("Enhanced ingest event error: %s", exc)
        ev_name = ev.get("event")
        with self.lock:
            ctx = self._get_ctx(journal_dir)
            if ev_name == "Fileheader":
                gv = str(ev.get("gameversion") or "").strip()
                gb = str(ev.get("build") or "").strip()
                if gv:
                    ctx["gameversion"] = gv
                if gb:
                    ctx["gamebuild"] = gb
                if "Horizons" in ev:
                    ctx["horizons"] = bool(ev["Horizons"])
                if "Odyssey" in ev:
                    ctx["odyssey"] = bool(ev["Odyssey"])
                ctx["fileheader"] = dict(ev)
            elif ev_name == "LoadGame":
                ctx["cmdr"] = str(ev.get("Commander") or ctx["cmdr"])
                ctx["fid"] = str(ev.get("FID") or ctx["fid"])
                gv = str(ev.get("gameversion") or "").strip()
                gb = str(ev.get("build") or "").strip()
                if gv:
                    ctx["gameversion"] = gv
                if gb:
                    ctx["gamebuild"] = gb
                if "Horizons" in ev:
                    ctx["horizons"] = bool(ev["Horizons"])
                if "Odyssey" in ev:
                    ctx["odyssey"] = bool(ev["Odyssey"])
                if ev.get("ShipID") is not None:
                    ctx["ship_id"] = ev.get("ShipID")
                gm = str(ev.get("GameMode") or "").strip()
                if gm:
                    ctx["game_mode"] = gm
                ctx["in_main_menu"] = False
            elif ev_name == "Music":
                track = str(ev.get("MusicTrack") or "").strip().lower()
                if track == "mainmenu":
                    ctx["in_main_menu"] = True
                elif track in ("cqc", "cqcmenu"):
                    ctx["game_mode"] = "CQC"
            elif ev_name == "Commander":
                ctx["cmdr"] = str(ev.get("Name") or ctx["cmdr"])
                ctx["fid"] = str(ev.get("FID") or ctx["fid"])
            elif ev_name in ("Location", "FSDJump", "CarrierJump"):
                ctx["in_main_menu"] = False
                if ev.get("SystemAddress") is not None and ev.get("StarSystem"):
                    try:
                        rec_id64 = int(ev.get("SystemAddress"))
                        rec_name = str(ev.get("StarSystem") or "").strip()
                        rec_pos = ev.get("StarPos")
                        rec = {"id64": rec_id64, "name": rec_name}
                        if _is_valid_star_pos(rec_pos):
                            rec["pos"] = list(rec_pos)
                        ctx["system_record"] = rec
                        self._ananke_system_records[rec_id64] = rec
                        ctx["system_name"] = rec_name
                        ctx["system_address"] = rec_id64
                        if "pos" in rec:
                            ctx["star_pos"] = rec["pos"]
                    except (TypeError, ValueError):
                        pass
            elif ev_name == "Docked":
                ctx["in_main_menu"] = False
                ctx["station_name"] = str(ev.get("StationName") or ctx["station_name"])
                if ev.get("MarketID") is not None:
                    ctx["market_id"] = ev.get("MarketID")
            elif ev_name == "Undocked":
                ctx["station_name"] = ""
                ctx["market_id"] = None

        if not is_live:
            return
        with self.lock:
            ctx_snap = dict(ctx)
        if (not ctx_snap.get("gameversion") or not ctx_snap.get("gamebuild")) and journal_dir:
            self._fallback_seed_fileheader(ctx_snap, journal_dir)

        self._queue.put(("journal", dict(ev), ctx_snap, journal_dir))

    def _run_loop(self) -> None:
        last_flush = time.time()
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=0.5)
                kind, ev, ctx, jdir = item
                if kind == "journal":
                    self._handle_live_event(ev, ctx, jdir)
            except queue.Empty:
                pass
            except Exception as exc:
                logger.warning("CommunitySync worker error: %s", exc)
            if self.enhanced is not None and self.enhanced._thread is None:
                try:
                    self.enhanced.tick()
                except Exception as exc:
                    logger.warning("Enhanced ingest tick error: %s", exc)
            # A changed system, station or market goes at once; held records are retried every 15 s
            waited = time.time() - self._ananke_last_flush_ts
            if waited >= 15.0 or (self._ananke_fresh and self._ananke_queue_path and waited >= 1.0):
                self._ananke_fresh = False
                self._flush_ananke_batches()
                self._ananke_last_flush_ts = time.time()
            if self._ananke_dirty and time.time() - self._ananke_saved_ts >= 5.0:
                self._save_ananke_queue()
            if time.time() - last_flush >= 60.0:
                self._flush_batches()
                last_flush = time.time()

    @staticmethod
    def _lookup_cmdr_cfg(keys_map: Any, cmdr: str) -> Dict[str, Any]:
        """Look up per-CMDR sync config with case-insensitive fallback."""
        if not isinstance(keys_map, dict) or not cmdr:
            return {}
        exact = keys_map.get(cmdr)
        if isinstance(exact, dict):
            return exact
        target = str(cmdr).strip().lower()
        for k, v in keys_map.items():
            if isinstance(k, str) and k.strip().lower() == target and isinstance(v, dict):
                return v
        return {}

    def _handle_live_event(self, ev: Dict[str, Any], ctx: Dict[str, Any], jdir: str) -> None:
        with self.lock:
            cfg = dict(self.config)
        if cfg.get("eddn_enabled"):
            self._maybe_send_eddn(ev, ctx, jdir, cfg)
        if cfg.get("ananke_enabled"):
            self._buffer_ananke_event(ev, ctx, jdir, cfg)
        cmdr = ctx.get("cmdr") or ""
        if cmdr:
            edsm_cfg = self._lookup_cmdr_cfg(cfg.get("edsm_keys"), cmdr)
            if edsm_cfg.get("enabled") and edsm_cfg.get("api_key"):
                with self.lock:
                    self._edsm_buffers.setdefault(cmdr, []).append({"ev": ev, "ctx": ctx, "jdir": jdir})
        if ev.get("event") == "Shutdown":
            self._flush_ananke_batches()
            self._flush_batches()

    def _maybe_send_eddn(self, ev: Dict[str, Any], ctx: Dict[str, Any], jdir: str, cfg: Dict[str, Any]) -> None:
        if (not str(ctx.get("gameversion") or "").strip() or not str(ctx.get("gamebuild") or "").strip()) and jdir:
            self._fallback_seed_fileheader(ctx, jdir)

        gv_val = str(ctx.get("gameversion") or "").strip()
        gb_val = str(ctx.get("gamebuild") or "").strip()
        if not _is_valid_live_gameversion(gv_val):
            logger.warning("Skipping EDDN upload: invalid/legacy/beta gameversion %r for %s", gv_val, jdir or "-")
            return
        if not gb_val:
            logger.warning("Skipping EDDN upload: missing gamebuild for %s", jdir or "-")
            return
        gm_lower = str(ctx.get("game_mode") or "").strip().lower()
        if ctx.get("in_main_menu") or gm_lower in ("cqc", "training", "arena"):
            logger.warning("Skipping EDDN upload: commander in Main Menu / CQC / Training (%s)", ctx.get("game_mode") or "MainMenu")
            return

        ev_name = ev.get("event")
        schema_ref = None
        msg = None
        commodity_dedup_key: Optional[Tuple[int, str]] = None

        if ev_name in EDDN_JOURNAL_EVENTS:
            schema_map = {
                "FSSDiscoveryScan": "https://eddn.edcd.io/schemas/fssdiscoveryscan/1",
                "FSSAllBodiesFound": "https://eddn.edcd.io/schemas/fssallbodiesfound/1",
                "FSSBodySignals": "https://eddn.edcd.io/schemas/fssbodysignals/1",
                "ScanBaryCentre": "https://eddn.edcd.io/schemas/scanbarycentre/1",
                "SAASignalsFound": "https://eddn.edcd.io/schemas/saasignalsfound/1",
                "ApproachSettlement": "https://eddn.edcd.io/schemas/approachsettlement/1",
                "CodexEntry": "https://eddn.edcd.io/schemas/codexentry/1",
            }
            schema_ref = schema_map.get(ev_name, "https://eddn.edcd.io/schemas/journal/1")
            preserve_keys = {"Latitude", "Longitude"} if ev_name == "ApproachSettlement" else None
            msg = sanitize_eddn_message(dict(ev), preserve_keys=preserve_keys)
            if ev_name in EDDN_JOURNAL1_EVENTS:
                msg.pop("ActiveState", None)
            if ev_name == "CodexEntry":
                for k in ("VoucherAmount", "IsNewEntry", "NewTraitsDiscovered"):
                    msg.pop(k, None)
                if ctx.get("system_name") and not str(msg.get("System") or "").strip():
                    msg["System"] = ctx["system_name"]
            else:
                if ctx.get("system_name") and not str(msg.get("StarSystem") or "").strip():
                    msg["StarSystem"] = ctx["system_name"]
            if ctx.get("system_address") is not None and "SystemAddress" not in msg:
                msg["SystemAddress"] = ctx["system_address"]
            if ctx.get("star_pos") is not None and "StarPos" not in msg:
                msg["StarPos"] = ctx["star_pos"]
        elif ev_name in ("Market", "Shipyard", "Outfitting", "NavRoute") and jdir:
            file_map = {
                "Market": ("Market.json", "https://eddn.edcd.io/schemas/commodity/3", _transform_market_to_commodity3),
                "Shipyard": ("Shipyard.json", "https://eddn.edcd.io/schemas/shipyard/2", _transform_shipyard_to_shipyard2),
                "Outfitting": ("Outfitting.json", "https://eddn.edcd.io/schemas/outfitting/2", _transform_outfitting_to_outfitting2),
                "NavRoute": ("NavRoute.json", "https://eddn.edcd.io/schemas/navroute/1", _transform_navroute_to_navroute1),
            }
            fname, schema_ref, transformer = file_map[ev_name]
            data = _read_matching_companion_json(jdir, fname, ev)
            if not data:
                logger.warning("Skipping EDDN upload (%s): %s missing, truncated, or mismatched", schema_ref, fname)
                return
            msg = transformer(data)
            if msg and ev_name == "Market":
                snap_hash = hashlib.sha256(
                    json.dumps(msg["commodities"], sort_keys=True, separators=(",", ":")).encode("utf-8")
                ).hexdigest()
                mkt_id = int(msg["marketId"])
                now = time.time()
                with self.lock:
                    cached = self._commodity_dedup_cache.get(mkt_id)
                    if cached and cached[0] == snap_hash and (now - cached[1]) < 60.0:
                        logger.debug("Skipping duplicate EDDN commodity/3 for marketId=%d within 60s", mkt_id)
                        return
                commodity_dedup_key = (mkt_id, snap_hash)

        if not schema_ref or not msg:
            return
        if cfg.get("eddn_test_mode"):
            schema_ref += "/test"
        odyssey_flag = bool(ctx.get("odyssey", False))
        horizons_flag = bool(ctx.get("horizons", False)) or odyssey_flag or gv_val.startswith("4.")
        msg["horizons"] = horizons_flag
        msg["odyssey"] = odyssey_flag
        uploader = str(ctx.get("cmdr") or "EDLogistics")
        if cfg.get("eddn_anonymize_cmdr"):
            uploader = hashlib.sha256(uploader.encode("utf-8")).hexdigest()[:16]

        header = {
            "uploaderID": uploader,
            "softwareName": "EDLogistics",
            "softwareVersion": self.app_version,
            "gameversion": gv_val,
            "gamebuild": gb_val,
        }
        envelope = {
            "$schemaRef": schema_ref,
            "header": header,
            "message": msg,
        }
        ok_valid, reason = _validate_eddn_payload(schema_ref, envelope)
        if not ok_valid:
            logger.warning("EDDN pre-flight blocked %s: %s", schema_ref, reason)
            return
        try:
            req = urllib.request.Request(
                EDDN_UPLOAD_URL,
                data=json.dumps(envelope).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": f"EDLogistics/{self.app_version}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp_body = resp.read().decode("utf-8", errors="ignore").strip()
                if 200 <= resp.status < 300:
                    short_schema = schema_ref.replace("https://eddn.edcd.io/schemas/", "")
                    station_lbl = msg.get("stationName") or msg.get("StationName") or "-"
                    items_lbl = len(msg["commodities"]) if isinstance(msg.get("commodities"), list) else "-"
                    logger.debug(
                        "EDDN %s -> %d (gv=%s, gb=%s, station=%s, items=%s)",
                        short_schema, resp.status, gv_val, gb_val, station_lbl, items_lbl,
                    )
                    logger.info("EDDN response [%d] (%s): %s", resp.status, schema_ref, resp_body or "OK")
                    with self.lock:
                        if commodity_dedup_key is not None:
                            self._commodity_dedup_cache[commodity_dedup_key[0]] = (commodity_dedup_key[1], time.time())
                        self.stats["eddn_sent"] += 1
                        self.stats["last_upload_ts"] = time.time()
                        self.stats["last_error"] = ""
                    self._record_log("EDDN", schema_ref, True, resp.status, resp_body or "OK")
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="ignore").strip()
            except Exception:
                pass
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            err_msg = f"HTTP {exc.code}: {body or exc.reason}"
            logger.warning("EDDN response [%d] (%s): %s", exc.code, schema_ref, body or exc.reason)
            with self.lock:
                self.stats["last_error"] = f"EDDN: {err_msg}"
            self._record_log("EDDN", schema_ref, False, exc.code, body or str(exc.reason))
        except Exception as exc:
            logger.warning("EDDN upload failed (%s): %s", schema_ref, exc)
            with self.lock:
                self.stats["last_error"] = f"EDDN: {exc}"
            self._record_log("EDDN", schema_ref, False, 0, str(exc))

    def _probe_ananke_capabilities(self, force: bool = False) -> bool:
        """Check GET /api/health every 10 minutes to detect Ananke v2 Super-Ingest support."""
        now = time.time()
        with self.lock:
            if not force and (now - self._ananke_last_probe_ts) < 600.0:
                return self._ananke_v2_supported
            self._ananke_last_probe_ts = now
        try:
            req = urllib.request.Request(
                ANANKE_HEALTH_URL,
                headers={"User-Agent": f"EDLogistics/{self.app_version}"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore") or "{}")
            ver = str(data.get("version") or "")
            ingest_cfg = data.get("ingest") if isinstance(data.get("ingest"), dict) else {}
            v2_ok = bool(data.get("superIngest")) or bool(ingest_cfg.get("v2")) or ver.startswith("2.")
            proto_str = "v2-super-ingest" if v2_ok else "v1-edmc-batch"
            with self.lock:
                self._ananke_v2_supported = v2_ok
                self.stats["ananke_protocol"] = proto_str
                self._ananke_health = {
                    "superIngest": bool(data.get("superIngest", True)),
                    "lists": set(ingest_cfg.get("lists") or self._ananke_health["lists"]),
                    "stationLists": set(ingest_cfg.get("stationLists") or self._ananke_health["stationLists"]),
                    "appKinds": set(ingest_cfg.get("appKinds") or self._ananke_health["appKinds"]),
                    "batchSystems": int(ingest_cfg.get("batchSystems") or 250),
                    "batchBytes": int(ingest_cfg.get("batchBytes") or (8 * 1024 * 1024)),
                    "batchEntries": int(ingest_cfg.get("batchEntries") or 500),
                }
            logger.debug("Ananke health probe: version=%s superIngest=%s -> protocol=%s", ver or "?", data.get("superIngest"), proto_str)
        except Exception as exc:
            logger.debug("Ananke health probe skipped/failed: %s", exc)
        with self.lock:
            return self._ananke_v2_supported

    def _buffer_ananke_event(self, ev: Dict[str, Any], ctx: Dict[str, Any], jdir: str, cfg: Dict[str, Any]) -> None:
        """Extract Spansh-style + v2 telemetry from a live journal/companion event into per-system Ananke buffers."""
        if self._is_ignored(ctx.get("fid"), ctx.get("cmdr")):
            return
        if (not str(ctx.get("gameversion") or "").strip() or not str(ctx.get("gamebuild") or "").strip()) and jdir:
            self._fallback_seed_fileheader(ctx, jdir)

        gv_val = str(ctx.get("gameversion") or "").strip()
        if not _is_valid_live_gameversion(gv_val):
            return
        gm_lower = str(ctx.get("game_mode") or "").strip().lower()
        if ctx.get("in_main_menu") or gm_lower in ("cqc", "training", "arena"):
            return

        ev_name = str(ev.get("event") or "").strip()
        # Entry 1: id64, name and coords MUST come from one atomic jump/location line
        id64: Optional[int] = None
        sys_name: str = ""
        pos: Any = None
        if ev_name in ("Location", "FSDJump", "CarrierJump"):
            if ev.get("SystemAddress") is None or not ev.get("StarSystem"):
                return
            try:
                id64 = int(ev.get("SystemAddress"))
            except (TypeError, ValueError):
                return
            sys_name = str(ev.get("StarSystem") or "").strip()
            if _is_valid_star_pos(ev.get("StarPos")):
                pos = list(ev["StarPos"])
            with self.lock:
                rec_entry: Dict[str, Any] = {"id64": id64, "name": sys_name}
                if pos is not None:
                    rec_entry["pos"] = pos
                self._ananke_system_records[id64] = rec_entry
        elif ev.get("SystemAddress") is not None:
            try:
                id64 = int(ev.get("SystemAddress"))
            except (TypeError, ValueError):
                return
            with self.lock:
                rec = self._ananke_system_records.get(id64)
            if not rec or not rec.get("name"):
                return
            sys_name = str(rec["name"])
            pos = rec.get("pos")
        else:
            rec = ctx.get("system_record")
            if isinstance(rec, dict) and rec.get("id64") is not None and rec.get("name"):
                id64 = int(rec["id64"])
                sys_name = str(rec["name"])
                pos = rec.get("pos")
            elif ctx.get("system_address") is not None and ctx.get("system_name"):
                try:
                    id64 = int(ctx["system_address"])
                except (TypeError, ValueError):
                    return
                sys_name = str(ctx["system_name"]).strip()
                if _is_valid_star_pos(ctx.get("star_pos")):
                    pos = list(ctx["star_pos"])
            else:
                return

        if not sys_name:
            return

        ev_ts = str(ev.get("timestamp") or "").strip()
        flush_now = ev_name in ("CarrierLocation", "CarrierJump") or (
            ev_name == "Docked" and str(ev.get("StationType") or "") == "FleetCarrier"
        )

        # Read any companion JSON / Status.json BEFORE acquiring self.lock
        comp_data = None
        comp_key_name = ""
        if ev_name in ("Market", "Shipyard", "Outfitting", "FCMaterials") and jdir:
            fname_map = {
                "Market": ("Market.json", "market"),
                "Shipyard": ("Shipyard.json", "shipyard"),
                "Outfitting": ("Outfitting.json", "outfitting"),
                "FCMaterials": ("FCMaterials.json", "bartender"),
            }
            fname, comp_key_name = fname_map[ev_name]
            comp_data = _read_matching_companion_json(jdir, fname, ev)
        nav_data = None
        if ev_name == "NavRoute" and jdir:
            nav_data = _read_matching_companion_json(jdir, "NavRoute.json", ev)
        status_coords = None
        if ev_name == "ScanOrganic" and jdir:
            try:
                with open(os.path.join(jdir, "Status.json"), "r", encoding="utf-8") as sf:
                    st_json = json.load(sf) or {}
                status_coords = {
                    dk: st_json.get(sk)
                    for sk, dk in (("Latitude", "lat"), ("Longitude", "lon"), ("Altitude", "alt"))
                    if st_json.get(sk) is not None
                }
            except Exception:
                pass

        with self.lock:
            _ctx_fid = str(ctx.get("fid") or "").strip() or self._fid_for(ctx.get("cmdr"))
            sys_rec = self._ananke_buffers.setdefault((_ctx_fid, id64), {
                "id64": id64,
                "name": sys_name,
                "_fid": _ctx_fid,
                "_v2": {},
            })
            if ev_ts:
                sys_rec["date"] = ev_ts
            _ctx_cmdr = str(ctx.get("cmdr") or "").strip()
            if _ctx_cmdr:
                sys_rec["_cmdr"] = _ctx_cmdr  # v2-only; stripped from v1 at flush

            if isinstance(pos, list) and len(pos) == 3:
                try:
                    sys_rec["coords"] = {"x": float(pos[0]), "y": float(pos[1]), "z": float(pos[2])}
                except (TypeError, ValueError):
                    pass

            if ev_name in ("FSDJump", "Location", "CarrierJump"):
                for src_k, dst_k in (
                    ("Population", "population"),
                    ("SystemAllegiance", "allegiance"),
                    ("SystemGovernment", "government"),
                    ("SystemEconomy", "primaryEconomy"),
                    ("SystemSecondEconomy", "secondaryEconomy"),
                    ("SystemSecurity", "security"),
                    ("ControllingPower", "controllingPower"),
                    ("PowerplayState", "powerState"),
                    ("PowerplayStateControlProgress", "powerStateControlProgress"),
                    ("PowerplayStateReinforcement", "powerStateReinforcement"),
                    ("PowerplayStateUndermining", "powerStateUndermining"),
                ):
                    if ev.get(src_k) is not None:
                        sys_rec[dst_k] = ev.get(src_k)
                if isinstance(ev.get("Factions"), list):
                    sys_rec["factions"] = sanitize_ananke_payload(ev["Factions"])
                if isinstance(ev.get("ThargoidWar"), dict):
                    sys_rec["thargoidWar"] = sanitize_ananke_payload(ev["ThargoidWar"])
                if isinstance(ev.get("PowerplayConflictProgress"), list):
                    sys_rec["powerConflictProgress"] = sanitize_ananke_payload(ev["PowerplayConflictProgress"])

            elif ev_name == "FSSDiscoveryScan":
                if ev.get("BodyCount") is not None:
                    try:
                        sys_rec["bodyCount"] = int(ev["BodyCount"])
                    except (TypeError, ValueError):
                        pass
            elif ev_name == "FSSAllBodiesFound":
                sys_rec["allBodiesFound"] = True
                if ev.get("Count") is not None:
                    try:
                        sys_rec["bodyCount"] = int(ev["Count"])
                    except (TypeError, ValueError):
                        pass

            elif ev_name == "Scan":
                body_id = ev.get("BodyID")
                body_name = str(ev.get("BodyName") or "").strip()
                body_type = "Star" if ev.get("StarType") else ("Planet" if ev.get("PlanetClass") else "Barycentre")
                body_rec: Dict[str, Any] = {
                    "bodyId": body_id,
                    "name": body_name,
                    "type": body_type,
                    "subType": ev.get("StarType") or ev.get("PlanetClass") or "",
                    "updateTime": ev_ts,
                }
                field_map = {
                    "StarType": "spectralClass",
                    "Luminosity": "luminosity",
                    "StellarMass": "solarMasses",
                    "Radius": "radius",
                    "AbsoluteMagnitude": "absoluteMagnitude",
                    "Age_MY": "age",
                    "MassEM": "earthMasses",
                    "SurfaceGravity": "gravity",
                    "SurfaceTemperature": "surfaceTemperature",
                    "SurfacePressure": "surfacePressure",
                    "AtmosphereType": "atmosphereType",
                    "AtmosphereComposition": "atmosphereComposition",
                    "Composition": "solidComposition",
                    "Volcanism": "volcanismType",
                    "TerraformState": "terraformingState",
                    "Parents": "parents",
                    "Rings": "rings",
                    "Belts": "belts",
                    "Materials": "materials",
                    "WasDiscovered": "wasDiscovered",
                    "WasMapped": "wasMapped",
                    "SemiMajorAxis": "semiMajorAxis",
                    "Eccentricity": "orbitalEccentricity",
                    "OrbitalInclination": "orbitalInclination",
                    "Periapsis": "argOfPeriapsis",
                    "AscendingNode": "ascendingNode",
                    "MeanAnomaly": "meanAnomaly",
                    "OrbitalPeriod": "orbitalPeriod",
                    "RotationPeriod": "rotationalPeriod",
                    "TidalLock": "rotationalPeriodTidallyLocked",
                    "AxialTilt": "axialTilt",
                    "DistanceFromArrivalLS": "distanceToArrival",
                }
                for src_k, dst_k in field_map.items():
                    if ev.get(src_k) is not None:
                        body_rec[dst_k] = sanitize_ananke_payload(ev[src_k])
                bodies = sys_rec.setdefault("bodies", [])
                existing = next((b for b in bodies if (body_id is not None and b.get("bodyId") == body_id) or (body_name and b.get("name") == body_name)), None)
                if existing is not None:
                    existing.update(body_rec)
                else:
                    bodies.append(body_rec)

            elif ev_name in ("SAASignalsFound", "FSSBodySignals"):
                body_id = ev.get("BodyID")
                body_name = str(ev.get("BodyName") or "").strip()
                sigs = sanitize_ananke_payload(ev.get("Signals") or [])
                if sigs:
                    bodies = sys_rec["bodies"]
                    existing = next((b for b in bodies if (body_id is not None and b.get("bodyId") == body_id) or (body_name and b.get("name") == body_name)), None)
                    if existing is not None:
                        existing["signals"] = sigs
                        if ev_ts:
                            existing["updateTime"] = ev_ts
                    else:
                        bodies.append({"bodyId": body_id, "name": body_name, "signals": sigs, "updateTime": ev_ts})

            elif ev_name == "SAAScanComplete":
                body_id = ev.get("BodyID")
                body_name = str(ev.get("BodyName") or "").strip()
                bodies = sys_rec.setdefault("bodies", [])
                existing = next((b for b in bodies if (body_id is not None and b.get("bodyId") == body_id) or (body_name and b.get("name") == body_name)), None)
                if existing is not None:
                    existing["wasMapped"] = True
                else:
                    bodies.append({"bodyId": body_id, "name": body_name, "wasMapped": True, "updateTime": ev_ts})

            elif ev_name == "Docked":
                mkt_id = ev.get("MarketID")
                st_name = str(ev.get("StationName") or "").strip()
                st_rec: Dict[str, Any] = {
                    "marketId": mkt_id,
                    "name": st_name,
                    "type": ev.get("StationType") or None,
                    "distanceToArrival": ev.get("DistFromStarLS"),
                    "landingPads": sanitize_ananke_payload(ev.get("LandingPads")),
                    "services": sanitize_ananke_payload(ev.get("StationServices")) or None,
                    "economies": sanitize_ananke_payload(ev.get("StationEconomies")) or None,
                    "carrierDockingAccess": ev.get("CarrierDockingAccess"),
                    "updateTime": ev_ts or None,
                }
                st_rec = {k: v for k, v in st_rec.items() if v is not None and v != ""}
                stations = sys_rec.setdefault("stations", [])
                existing = next((s for s in stations if (mkt_id is not None and s.get("marketId") == mkt_id) or (st_name and s.get("name") == st_name)), None)
                if existing is not None:
                    existing.update(st_rec)
                else:
                    stations.append(st_rec)

            elif ev_name in ("Market", "Shipyard", "Outfitting", "FCMaterials") and comp_data:
                mkt_id = comp_data.get("MarketID")
                docked_mid = ctx.get("market_id")
                if ev_name in ("Market", "Shipyard", "Outfitting") and docked_mid is not None and mkt_id is not None and mkt_id != docked_mid:
                    pass
                else:
                    st_name = str(comp_data.get("StationName") or "").strip()
                    comp_ts = str(comp_data.get("timestamp") or ev_ts or "").strip()
                    stations = sys_rec.setdefault("stations", [])
                    existing = next((s for s in stations if (mkt_id is not None and s.get("marketId") == mkt_id) or (st_name and s.get("name") == st_name)), None)
                    if existing is None:
                        existing = {k: v for k, v in (("marketId", mkt_id), ("name", st_name)) if v is not None and v != ""}
                        stations.append(existing)
                    if ev_name == "Market":
                        comms = []
                        for it in (comp_data.get("Items") or []):
                            if not isinstance(it, dict):
                                continue
                            cname = _clean_eddn_commodity_name(it.get("Name"))
                            if not cname:
                                continue
                            comms.append({
                                "name": cname,
                                "buyPrice": int(it.get("BuyPrice") or 0),
                                "sellPrice": int(it.get("SellPrice") or 0),
                                "stock": int(it.get("Stock") or 0),
                                "demand": int(it.get("Demand") or 0),
                                "stockBracket": _normalize_eddn_bracket(it.get("StockBracket", 0)),
                                "demandBracket": _normalize_eddn_bracket(it.get("DemandBracket", 0)),
                            })
                        if comms and comp_ts:
                            existing["market"] = {"timestamp": comp_ts, "commodities": comms}
                    elif ev_name == "Shipyard":
                        ships = [_clean_eddn_commodity_name(it.get("ShipType")) for it in (comp_data.get("PriceList") or []) if isinstance(it, dict) and it.get("ShipType")]
                        ships = [s for s in ships if s]
                        if ships and comp_ts:
                            existing["shipyard"] = {"timestamp": comp_ts, "ships": ships}
                    elif ev_name == "Outfitting":
                        mods = [str(it.get("Name") or "").strip() for it in (comp_data.get("Items") or []) if isinstance(it, dict) and it.get("Name")]
                        mods = [m for m in mods if m]
                        if mods and comp_ts:
                            existing["outfitting"] = {"timestamp": comp_ts, "modules": mods}
                    elif ev_name == "FCMaterials":
                        bar_items = []
                        for it in (comp_data.get("Items") or []):
                            if not isinstance(it, dict):
                                continue
                            bname = _clean_eddn_commodity_name(it.get("Name"))
                            if not bname:
                                continue
                            entry = {
                                "name": bname,
                                "price": int(it.get("Price") or 0),
                                "stock": int(it.get("Stock") or 0),
                                "demand": int(it.get("Demand") or 0),
                            }
                            if it.get("id") is not None:
                                entry["id"] = it.get("id")
                            bar_items.append(entry)
                        if bar_items and comp_ts:
                            bar_obj: Dict[str, Any] = {"timestamp": comp_ts, "items": bar_items}
                            cname = str(comp_data.get("CarrierName") or st_name or "").strip()
                            if cname:
                                bar_obj["carrierName"] = cname
                            existing["bartender"] = bar_obj
                            existing.setdefault("type", "FleetCarrier")
                    if ev_ts:
                        existing["updateTime"] = ev_ts

            elif ev_name == "ProspectedAsteroid":
                sys_rec["_v2"].setdefault("prospecting", []).append(sanitize_ananke_payload({
                    "content": ev.get("Content"),
                    "motherlodeMaterial": ev.get("MotherlodeMaterial"),
                    "materials": ev.get("Materials") or [],
                    "remaining": ev.get("Remaining"),
                    "timestamp": ev_ts,
                }))

            elif ev_name == "ScanOrganic":
                rec: Dict[str, Any] = {
                    "bodyId": ev.get("Body"),
                    "genus": ev.get("Genus"),
                    "species": ev.get("Species"),
                    "variant": ev.get("Variant"),
                    "scanType": ev.get("ScanType"),
                    "timestamp": ev_ts,
                }
                if status_coords:
                    rec.update(status_coords)
                sys_rec["_v2"].setdefault("exobiology", []).append(sanitize_ananke_payload(rec))

            elif ev_name == "CodexEntry":
                sys_rec["_v2"].setdefault("codex", []).append(sanitize_ananke_payload({
                    "entryId": ev.get("EntryID"),
                    "name": ev.get("Name"),
                    "category": ev.get("Category"),
                    "subCategory": ev.get("SubCategory"),
                    "region": ev.get("Region"),
                    "bodyId": ev.get("BodyID"),
                    "lat": ev.get("Latitude"),
                    "lon": ev.get("Longitude"),
                    "timestamp": ev_ts,
                }))

            elif ev_name in ("ApproachSettlement", "Touchdown"):
                sys_rec["_v2"].setdefault("settlements", []).append(sanitize_ananke_payload({
                    "name": ev.get("Name"),
                    "marketId": ev.get("MarketID"),
                    "bodyId": ev.get("BodyID"),
                    "lat": ev.get("Latitude"),
                    "lon": ev.get("Longitude"),
                    "timestamp": ev_ts,
                }))

            elif ev_name in ("ColonisationConstructionDepot", "ColonisationBeaconDeployed", "ColonisationSystemClaim"):
                sys_rec["_v2"].setdefault("colonisation_depots", []).append(sanitize_ananke_payload({
                    "event": ev_name,
                    "marketId": ev.get("MarketID"),
                    "systemId64": id64,
                    "constructionProgress": ev.get("ConstructionProgress"),
                    "isComplete": ev.get("ConstructionComplete"),
                    "failed": ev.get("ConstructionFailed"),
                    "resourcesRequired": ev.get("ResourcesRequired") or [],
                    "timestamp": ev_ts,
                }))

            elif ev_name in ("FSSSignalDiscovered", "NavBeaconScan", "CarrierStats"):
                sys_rec["_v2"].setdefault("signals", []).append(sanitize_ananke_payload({
                    "event": ev_name,
                    "signalName": ev.get("SignalName"),
                    "signalType": ev.get("SignalType"),
                    "threatLevel": ev.get("ThreatLevel"),
                    "isStation": ev.get("IsStation"),
                    "timestamp": ev_ts,
                }))

            elif ev_name == "CommunityGoal":
                cg_items = sanitize_ananke_payload(ev.get("CurrentGoals") or [])
                if cg_items:
                    sys_rec["_v2"].setdefault("communityGoals", []).extend(cg_items)

            elif ev_name == "NavRoute" and nav_data:
                route = nav_data.get("Route") or []
                corridors = []
                for i in range(len(route) - 1):
                    if not isinstance(route[i], dict) or not isinstance(route[i + 1], dict):
                        continue
                    a_id = route[i].get("SystemAddress")
                    b_id = route[i + 1].get("SystemAddress")
                    if a_id is not None and b_id is not None:
                        corridors.append({"from_id64": a_id, "to_id64": b_id})
                if corridors:
                    sys_rec["_v2"].setdefault("corridors", []).extend(corridors)

            self._ananke_dirty = True
            self._ananke_fresh = True
            if len(self._ananke_buffers) >= 25:
                flush_now = True

        if flush_now:
            self._flush_ananke_batches()

    def _is_ignored(self, fid: Any = "", cmdr: Any = "") -> bool:
        """True for a commander the user set to Ignore (by FID, or by name while the FID is unknown)."""
        ignored = self.config.get("ignored_commanders") or {}
        if not ignored:
            return False
        if fid:
            return str(fid) in ignored
        name = str(cmdr or "").strip().lower()
        return bool(name) and name in {str(n).strip().lower() for n in ignored.values()}

    def delete_waiting(self, fid: str) -> int:
        """Drop everything queued for an ignored commander."""
        if not self._is_ignored(fid):
            return 0
        with self.lock:
            gone = [k for k in self._ananke_buffers if k[0] == fid]
            for key in gone:
                del self._ananke_buffers[key]
            self._ananke_dirty = True
        return len(gone) + (self.enhanced.delete_waiting(fid) if self.enhanced is not None else 0)

    def queue_ananke_places(self, system_id64: int, system_name: str, cmdr: str = "", fid: str = "",
                            **lists: Any) -> bool:
        """Queue app-known slots, facilities, plans, or app entries (Entries 15, 16, 23) for the next batch."""
        try:
            id64 = int(system_id64)
        except (TypeError, ValueError):
            return False
        name = str(system_name or "").strip()
        if not name:
            return False
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.lock:
            if not self.config.get("ananke_enabled"):
                return False
            allowed_lists = self._ananke_health.get("lists") or set()
            allowed_kinds = self._ananke_health.get("appKinds") or set()
            fid = str(fid or "").strip() or self._fid_for(cmdr)
            if self._is_ignored(fid, cmdr):
                return False
            sys_rec = self._ananke_buffers.setdefault((fid, id64), {
                "id64": id64,
                "name": name,
                "_fid": fid,
                "_v2": {},
            })
            if cmdr:
                sys_rec["_cmdr"] = str(cmdr).strip()
            for lname in ("slots", "facilities", "plans", "app"):
                items = lists.get(lname)
                if not isinstance(items, list) or not items:
                    continue
                if allowed_lists and lname not in allowed_lists:
                    continue
                cleaned = []
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    if lname == "app" and allowed_kinds and it.get("kind") and it.get("kind") not in allowed_kinds:
                        continue
                    entry = dict(it)
                    if not entry.get("timestamp"):
                        entry["timestamp"] = now_iso
                    cleaned.append(sanitize_ananke_payload(entry))
                if cleaned:
                    sys_rec.setdefault("_v2", {}).setdefault(lname, []).extend(cleaned)
            self._ananke_dirty = True
            self._ananke_fresh = True
            queued = any(sys_rec.get("_v2", {}).get(n) for n in ("slots", "facilities", "plans", "app"))
            logger.debug("Ananke: app data queued for %s: %s", name,
                         {n: len(v) for n, v in (sys_rec.get("_v2") or {}).items()})
            return queued

    def _load_ananke_queue(self) -> None:
        if not self._ananke_queue_path or not os.path.isfile(self._ananke_queue_path):
            return
        try:
            with open(self._ananke_queue_path, "r", encoding="utf-8") as f:
                for rec in json.load(f).get("systems") or []:
                    rec["_fid"] = str(rec.get("_fid") or "")
                    self._ananke_buffers[(rec["_fid"], int(rec["id64"]))] = rec
                    if rec.get("name"):
                        known = {"id64": int(rec["id64"]), "name": rec["name"]}
                        self._ananke_system_records[known["id64"]] = known
            logger.info("Ananke: loaded %d queued system(s) from disk", len(self._ananke_buffers))
        except Exception as exc:
            logger.warning("Ananke: could not read queue file: %s", exc)

    def _save_ananke_queue(self) -> None:
        if not self._ananke_queue_path:
            return
        with self.lock:
            try:
                tmp = self._ananke_queue_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"systems": list(self._ananke_buffers.values())}, f, separators=(",", ":"))
                os.replace(tmp, self._ananke_queue_path)
                self._ananke_dirty = False
                self._ananke_saved_ts = time.time()
                logger.debug("Ananke: saved %d queued system(s)", len(self._ananke_buffers))
            except Exception as exc:
                logger.warning("Ananke: could not save queue: %s", exc)

    def _requeue_ananke_systems(self, systems: List[Dict[str, Any]]) -> None:
        """Put unsent systems back at the front; anything that arrived meanwhile is newer."""
        with self.lock:
            newer = self._ananke_buffers
            merged: Dict[Tuple[str, int], Dict[str, Any]] = {}
            for rec in systems:
                sid = (str(rec.get("_fid") or ""), rec.get("id64"))
                merged[sid] = _merge_system(merged[sid], rec) if sid in merged else rec
            for sid, rec in newer.items():
                merged[sid] = _merge_system(merged[sid], rec) if sid in merged else rec
            self._ananke_buffers = merged
            self._ananke_dirty = True

    def _flush_ananke_batches(self) -> None:
        """Send accumulated Ananke system updates via v2 Super-Ingest (if live) or v1 /api/edmc/batch."""
        with self._ananke_flush_lock:
            with self.lock:
                self._assign_fids()
                fids = list(dict.fromkeys(fid for fid, _ in self._ananke_buffers))
            for fid in fids:
                self._flush_ananke_commander(fid)

    def _fid_for(self, cmdr: Any) -> str:
        """FID of a commander name, as seen in the journals."""
        name = str(cmdr or "").strip().lower()
        if not name:
            return ""
        for ctx in list(self.contexts.values()):
            if str(ctx.get("cmdr") or "").strip().lower() == name and ctx.get("fid"):
                return str(ctx["fid"])
        if self.enhanced is not None:
            for fid, known in list(self.enhanced.cmdr_by_fid.items()):
                if str(known).strip().lower() == name:
                    return fid
        return ""

    def _assign_fids(self) -> None:
        """Move records queued without a FID to their commander once the name is known."""
        for key in [k for k in self._ananke_buffers if not k[0]]:
            fid = self._fid_for(self._ananke_buffers[key].get("_cmdr"))
            if not fid:
                continue
            rec = self._ananke_buffers.pop(key)
            rec["_fid"] = fid
            old = self._ananke_buffers.get((fid, key[1]))
            self._ananke_buffers[(fid, key[1])] = _merge_system(old, rec) if old else rec

    def _flush_ananke_commander(self, fid: str) -> None:
        now = time.time()
        if now < self._ananke_next_try or now < self._ananke_blocked.get(fid, 0.0) or self._is_ignored(fid):
            return
        with self.lock:
            cfg = dict(self.config)
            if not cfg.get("ananke_enabled") or not self._ananke_buffers:
                return
            raw_systems = [self._ananke_buffers.pop(k) for k in [k for k in self._ananke_buffers if k[0] == fid]]
        if not raw_systems:
            return
        if not fid:
            # Commander unknown: only the public parts, never the personal lists
            raw_systems = [_public_parts(r) for r in raw_systems]
            logger.info("Ananke: %d system(s) without a known commander; sending public parts only", len(raw_systems))
        cmdr = next((str(r["_cmdr"]) for r in raw_systems if r.get("_cmdr")), "")
        hide_name = bool(cfg.get("ananke_hide_cmdr"))

        api_key = str(cfg.get("ananke_api_key") or "").strip()
        if not api_key:
            # Entry 24: no key -> make no request, keep buffer, inform commander
            self._requeue_ananke_systems(raw_systems)
            with self.lock:
                self.stats["last_error"] = "Not connected to the GDR. Paste your key from Atlas, My panel, API key."
            return

        key_fp = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]
        with self.lock:
            paused = (self._ananke_auth_fp == key_fp)
        if paused:
            logger.debug("Ananke upload paused: key was rejected (401); waiting for a new key")
            self._requeue_ananke_systems(raw_systems)
            return
        if self.enhanced is not None and not self.enhanced.check_key_owner(api_key, fid, next(
                (str(r["_cmdr"]) for r in raw_systems if r.get("_cmdr")), "")):
            self._requeue_ananke_systems(raw_systems)
            with self.lock:
                self.stats["last_error"] = self.enhanced.status.get("last_error") or ""
            return
        use_v2 = self._probe_ananke_capabilities()
        with self.lock:
            health_snap = dict(self._ananke_health)
        if not health_snap.get("superIngest", True):
            self._requeue_ananke_systems(raw_systems)
            return

        def _post_ananke(url: str, payload_obj: Any) -> Tuple[bool, int, str]:
            body_bytes = json.dumps(payload_obj, separators=(",", ":")).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "User-Agent": f"EDLogistics/{self.app_version}",
            }
            if api_key:
                headers["X-Api-Key"] = api_key
            if fid:
                headers["X-Commander-FID"] = fid
            if cmdr and not hide_name:
                headers["X-Commander-Name"] = urllib.parse.quote(cmdr[:40], safe="")
            req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp_text = resp.read().decode("utf-8", errors="ignore").strip()
                resp_hdrs = getattr(resp, "headers", None)
                req_id = (resp_hdrs.get("X-Request-Id") if resp_hdrs else None) or "-"
                logger.info("Ananke POST %s -> HTTP %d X-Request-Id=%s (%d bytes sent)",
                            url, resp.status, req_id, len(body_bytes))
                try:
                    places = json.loads(resp_text).get("places")
                except (ValueError, AttributeError):
                    places = None
                if places:  # slots, facilities, plans, app: what was taken, new or dropped
                    logger.info("Ananke X-Request-Id=%s places: %s", req_id, json.dumps(places)[:600])
                return (200 <= resp.status < 300), resp.status, (resp_text or "OK")

        allowed_lists = health_snap.get("lists") or set()
        allowed_st_lists = health_snap.get("stationLists") or set()
        allowed_app_kinds = health_snap.get("appKinds") or set()
        max_batch_sys = int(health_snap.get("batchSystems") or 250)
        max_batch_entries = int(health_snap.get("batchEntries") or 500)
        max_batch_bytes = int(health_snap.get("batchBytes") or (8 * 1024 * 1024))
        max_batch_sys = max(1, min(max_batch_sys, self._ananke_limit.get(fid, {}).get("systems", max_batch_sys)))
        max_batch_entries = max(1, min(max_batch_entries, self._ananke_limit.get(fid, {}).get("entries", max_batch_entries)))

        # Take what fits in one request; everything else stays queued
        taken, rest = _split_batch(raw_systems, max_batch_sys, max_batch_entries, max_batch_bytes)
        if rest:
            self._requeue_ananke_systems(rest)
            logger.debug("Ananke: %d system record(s) wait for the next request", len(rest))
        raw_systems = taken

        def _requeue_ananke() -> None:
            self._requeue_ananke_systems(raw_systems)

        v1_systems: List[Dict[str, Any]] = []
        v2_systems: List[Dict[str, Any]] = []
        for s in raw_systems:
            s_copy = dict(s)
            v2_extras = s_copy.pop("_v2", {}) or {}
            sys_cmdr = str(s_copy.pop("_cmdr", "") or "").strip()
            s_copy.pop("_fid", None)
            # Strip v2-only station field (bartender) for v1 Spansh-style array
            s_v1 = dict(s_copy)
            if s_v1.get("stations"):
                s_v1["stations"] = [{k: v for k, v in st.items() if k != "bartender"} for st in s_v1["stations"]]
            v1_systems.append(sanitize_ananke_payload(s_v1))
            s_v2 = dict(s_copy)
            if s_v2.get("stations") and allowed_st_lists:
                filtered_st = []
                for st in s_v2["stations"]:
                    st_c = dict(st)
                    for st_lk in ("market", "outfitting", "shipyard", "bartender"):
                        if st_lk in st_c and st_lk not in allowed_st_lists:
                            st_c.pop(st_lk, None)
                    filtered_st.append(st_c)
                s_v2["stations"] = filtered_st
            for k, v in v2_extras.items():
                if not v or (allowed_lists and k not in allowed_lists):
                    continue
                items_list = list(v) if isinstance(v, list) else v
                if k == "app" and isinstance(items_list, list) and allowed_app_kinds:
                    items_list = [e for e in items_list if isinstance(e, dict) and e.get("kind") in allowed_app_kinds]
                if items_list:
                    s_v2[k] = items_list
            if sys_cmdr and not cfg.get("ananke_hide_cmdr"):
                s_v2["cmdr"] = sys_cmdr
                logger.debug("Ananke v2: attaching cmdr to system %s", s_v2.get("name"))
            elif sys_cmdr:
                logger.debug("Ananke v2: commander name suppressed (opt-out) for system %s", s_v2.get("name"))
            v2_systems.append(sanitize_ananke_payload(s_v2))

        try:
            if use_v2:
                envelope = {
                    "schema": "ananke-super-ingest/v2",
                    "client": f"EDLogistics/{self.app_version}",
                    "sent_at_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "systems": v2_systems,
                }
                if cmdr and not hide_name:
                    envelope["cmdr"] = cmdr
                try:
                    ok, status, detail = _post_ananke(ANANKE_V2_INGEST_URL, envelope)
                    proto = "v2-super-ingest"
                except urllib.error.HTTPError as exc:
                    code = exc.code
                    logger.info("Ananke v2 HTTP %d X-Request-Id=%s",
                                code, (exc.headers.get("X-Request-Id") if exc.headers else None) or "-")
                    if code in (404, 405):
                        try:
                            exc.close()
                        except Exception:
                            pass
                        logger.info("Ananke v2 returned HTTP %d; falling back to /api/edmc/batch", code)
                        with self.lock:
                            self._ananke_v2_supported = False
                            self.stats["ananke_protocol"] = "v1-edmc-batch"
                        ok, status, detail = _post_ananke(ANANKE_EDMC_BATCH_URL, v1_systems)
                        proto = "v1-edmc-batch"
                    else:
                        raise
            else:
                ok, status, detail = _post_ananke(ANANKE_EDMC_BATCH_URL, v1_systems)
                proto = "v1-edmc-batch"

            if ok:
                logger.info("Ananke %s -> %d (%d system(s)): %s", proto, status, len(raw_systems), detail[:120])
                with self.lock:
                    self.stats["ananke_sent"] += len(raw_systems)
                    self.stats["ananke_protocol"] = proto
                    self.stats["last_upload_ts"] = time.time()
                    if not any(until > time.time() for until in self._ananke_blocked.values()):
                        self.stats["last_error"] = ""  # keep the warning while a commander is held
                    self._ananke_limit.pop(fid, None)
                    self._ananke_dirty = True
                self._record_log("Ananke", f"{proto} ({len(raw_systems)} sys)", True, status, detail[:160])
            else:
                _requeue_ananke()
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="ignore").strip()
            except Exception:
                pass
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            if exc.code in (400, 413):
                entries = sum(len(v) for r in raw_systems for v in (r.get("_v2") or {}).values())
                if len(raw_systems) > 1:
                    self._ananke_limit.setdefault(fid, {})["systems"] = len(raw_systems) // 2
                    _requeue_ananke()
                elif entries > 1:
                    self._ananke_limit.setdefault(fid, {})["entries"] = entries // 2
                    _requeue_ananke()
                else:
                    self._ananke_limit.pop(fid, None)
                    self._ananke_dirty = True
                    logger.warning("Ananke: HTTP %d for a single record; dropping system %s",
                                   exc.code, raw_systems[0].get("id64") if raw_systems else "?")
            elif exc.code == 403:
                # Hold this commander only; the others carry on
                _requeue_ananke()
                self._ananke_blocked[fid] = time.time() + 600.0
            else:
                _requeue_ananke()
                if exc.code != 401:
                    wait = 60.0
                    try:
                        wait = float((exc.headers or {}).get("Retry-After") or 60)
                    except (TypeError, ValueError):
                        pass
                    self._ananke_next_try = time.time() + max(1.0, min(900.0, wait))
            if exc.code == 401:
                with self.lock:
                    self._ananke_auth_fp = key_fp
                    self._ananke_auth_until = float("inf")
                    self.stats["last_error"] = "Not connected to the GDR. Paste your key from Atlas, My panel, API key."
                logger.warning("Ananke ingest 401: pausing uploads until the key changes; batch kept")
                self._record_log("Ananke", "ingest", False, 401,
                                 "Not connected to the GDR. Paste your key from Atlas, My panel, API key.")
                return
            logger.warning("Ananke ingest HTTP %d X-Request-Id=%s: %s", exc.code,
                           (exc.headers.get("X-Request-Id") if exc.headers else None) or "-",
                           err_body or exc.reason)
            with self.lock:
                self.stats["last_error"] = f"Ananke: HTTP {exc.code}"
                if exc.code == 403 and "notLinked" in err_body:
                    self.stats["last_error"] = NOT_MATCHED if hide_name else (
                        "GDN: link this commander on Atlas > Commander Manager.")
            self._record_log("Ananke", "ingest", False, exc.code, err_body or str(exc.reason))
        except Exception as exc:
            _requeue_ananke()
            logger.warning("Ananke ingest failed: %s", exc)
            with self.lock:
                self.stats["last_error"] = f"Ananke: {exc}"
            self._record_log("Ananke", "ingest", False, 0, str(exc))

    def _flush_batches(self) -> None:
        with self.lock:
            cfg = dict(self.config)
            edsm_items = self._edsm_buffers
            self._edsm_buffers = {}

        for cmdr, items in edsm_items.items():
            if not items:
                continue
            ecfg = self._lookup_cmdr_cfg(cfg.get("edsm_keys"), cmdr)
            key = ecfg.get("api_key") or ""
            if not key:
                continue
            if self._edsm_discard is None:
                try:
                    dreq = urllib.request.Request(EDSM_DISCARD_URL, headers={"User-Agent": f"EDLogistics/{self.app_version}"}, method="GET")
                    with urllib.request.urlopen(dreq, timeout=10) as resp:
                        self._edsm_discard = set(json.loads(resp.read().decode("utf-8")) or [])
                except Exception:
                    self._edsm_discard = {"Music", "ReceiveText", "SendText", "Fileheader", "Friends"}
                self._edsm_discard.update({"Fileheader", "Friends"})
            msgs = []
            for it in items:
                ev = dict(it["ev"])
                if ev.get("event") in self._edsm_discard:
                    continue
                ctx = it["ctx"]
                ev["_systemName"] = ctx.get("system_name") or ""
                ev["_systemAddress"] = ctx.get("system_address")
                ev["_systemCoordinates"] = ctx.get("star_pos")
                ev["_stationName"] = ctx.get("station_name") or ""
                ev["_marketId"] = ctx.get("market_id")
                ev["_shipId"] = ctx.get("ship_id")
                if ctx.get("gameversion"):
                    ev["_gameversion"] = ctx["gameversion"]
                if ctx.get("gamebuild"):
                    ev["_build"] = ctx["gamebuild"]
                msgs.append(ev)
            if not msgs:
                continue

            gv_batch = ""
            gb_batch = ""
            for it in items:
                c = it.get("ctx") or {}
                if not gv_batch:
                    gv_batch = str(c.get("gameversion") or "").strip()
                if not gb_batch:
                    gb_batch = str(c.get("gamebuild") or "").strip()
                if gv_batch and gb_batch:
                    break

            if not gv_batch or not gb_batch:
                for it in items:
                    iev = it.get("ev") or {}
                    if iev.get("event") in ("Fileheader", "LoadGame"):
                        if not gv_batch:
                            gv_batch = str(iev.get("gameversion") or "").strip()
                        if not gb_batch:
                            gb_batch = str(iev.get("build") or "").strip()
                        if gv_batch and gb_batch:
                            break

            if not gv_batch or not gb_batch:
                for it in items:
                    jdir = it.get("jdir") or ""
                    if jdir:
                        ctx_copy = dict(it.get("ctx") or {})
                        self._fallback_seed_fileheader(ctx_copy, jdir)
                        if not gv_batch:
                            gv_batch = str(ctx_copy.get("gameversion") or "").strip()
                        if not gb_batch:
                            gb_batch = str(ctx_copy.get("gamebuild") or "").strip()
                        if gv_batch and gb_batch:
                            break

            if not gv_batch or not gb_batch:
                logger.debug("Skipping EDSM batch for %s: missing gameversion or gamebuild (gv=%r, gb=%r)", cmdr, gv_batch, gb_batch)
                continue

            for m in msgs:
                if gv_batch and not m.get("_gameversion"):
                    m["_gameversion"] = gv_batch
                if gb_batch and not m.get("_build"):
                    m["_build"] = gb_batch

            logger.debug(
                "EDSM batch sending (%s, %d ev): fromGameVersion=%r, fromGameBuild=%r, events=%s",
                cmdr,
                len(msgs),
                gv_batch,
                gb_batch,
                [m.get("event") for m in msgs],
            )
            payload = {
                "commanderName": cmdr,
                "apiKey": key,
                "fromSoftware": "EDLogistics",
                "fromSoftwareVersion": self.app_version,
                "fromGameVersion": gv_batch,
                "fromGameBuild": gb_batch,
                "message": json.dumps(msgs),
            }
            try:
                req = urllib.request.Request(
                    EDSM_JOURNAL_URL,
                    data=urllib.parse.urlencode(payload).encode("utf-8"),
                    headers={"User-Agent": f"EDLogistics/{self.app_version}"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=15) as resp:
                    resp_body = resp.read().decode("utf-8", errors="ignore").strip()
                    msgnum = 100 if (200 <= resp.status < 300) else 0
                    resp_msg = resp_body or "OK"
                    try:
                        parsed = json.loads(resp_body) if resp_body else {}
                        if isinstance(parsed, dict) and "msgnum" in parsed:
                            msgnum = int(parsed.get("msgnum") or 0)
                            resp_msg = str(parsed.get("msg") or resp_body)
                    except Exception:
                        pass
                    if msgnum == 100:
                        logger.info("EDSM response [%d] (%s, %d event(s)): %s", resp.status, cmdr, len(msgs), resp_body or "OK")
                        with self.lock:
                            self.stats["edsm_sent"] += len(msgs)
                            self.stats["last_upload_ts"] = time.time()
                            self.stats["last_error"] = ""
                        self._record_log("EDSM", f"{cmdr} ({len(msgs)} ev)", True, resp.status, resp_body or "OK")
                    else:
                        err_detail = f"msgnum {msgnum}: {resp_msg}"
                        logger.warning("EDSM batch rejected [%d] (%s): %s", resp.status, cmdr, err_detail)
                        with self.lock:
                            self.stats["last_error"] = f"EDSM ({cmdr}): {err_detail}"
                        self._record_log("EDSM", f"{cmdr} ({len(msgs)} ev)", False, resp.status, resp_body or err_detail)
            except Exception as exc:
                logger.warning("EDSM batch failed for %s: %s", cmdr, exc)
                with self.lock:
                    self.stats["last_error"] = f"EDSM ({cmdr}): {exc}"
                self._record_log("EDSM", cmdr, False, 0, str(exc))
