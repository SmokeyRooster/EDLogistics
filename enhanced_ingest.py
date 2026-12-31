"""GDR enhanced ingest (GDN Uplink): live journal events, live map & historical import.

Implements the Ananke / GDR GDN Uplink specification (v5):
- GET  /api/health           (capability & limit discovery, no key required)
- GET  /api/enhanced/consent (per-commander shared classes)
- POST /api/enhanced/ingest  (whole journal lines: scans, visits, location, market, reserve)
- GET/POST /api/enhanced/live (1s live map + Status.json stream when map is open)
- POST /api/enhanced/import  (historical journals > 30 days old, oldest first)

Sends with the player's own key (X-Api-Key), X-Commander-FID (journal FID, with the F)
and X-Commander-Name (percent-encoded), one commander per request, one queue per FID on disk.
No key -> no requests (except /api/health); events remain queued on disk until a key is pasted.
Journals are only read, never written.
"""

from __future__ import annotations

import datetime
import glob
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("EDLogisticsWebView2.EnhancedIngest")

BASE_URL = "https://gdr.projectgaltea.org"
HEALTH_URL = BASE_URL + "/api/health"
INGEST_URL = BASE_URL + "/api/enhanced/ingest"
IMPORT_URL = BASE_URL + "/api/enhanced/import"
CONSENT_URL = BASE_URL + "/api/enhanced/consent"
LIVE_URL = BASE_URL + "/api/enhanced/live"
PLACES_URL = BASE_URL + "/api/enhanced/places"

SEND_COMMANDER_HEADERS = True

HEALTH_TTL_S = 600.0
SEND_GAP_S = 0.1            # one request at a time for each commander, as fast as lines come
BATCH_DELAY_S = 0.1         # lines written in the same moment go together
FRESH_S = 60.0              # lines this young go before any backlog
CONSENT_TTL_S = 600.0
DEFAULT_MAX_LINES = 500
DEFAULT_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_LINE = 262144
MAX_AGE_S = 30 * 86400 - 3600
MAX_QUEUED = 20000
COMPANION_WAIT_S = 5.0  # how long a line waits for its file beside the journal
LIVE_MAX_LINES = 60
LIVE_MAX_BYTES = 256 * 1024

_INVALID_VERSION_RE = re.compile(r"(beta|alpha|test|gamma)", re.IGNORECASE)

CLASS_EVENTS = {
    "scans": {
        "Scan", "ScanBaryCentre", "FSSDiscoveryScan", "FSSAllBodiesFound",
        "FSSBodySignals", "FSSSignalDiscovered", "SAAScanComplete", "SAASignalsFound",
        "NavBeaconScan", "CodexEntry", "ScanOrganic", "DiscoveryScan",
        "ProspectedAsteroid", "ColonisationConstructionDepot",
    },
    "visits": {"FSDJump", "CarrierJump"},
    "location": {
        "Location", "Docked", "Undocked", "Touchdown", "Liftoff",
        "SupercruiseEntry", "SupercruiseExit", "ApproachSettlement",
    },
}
EVENT_CLASS = {e: c for c, evs in CLASS_EVENTS.items() for e in evs}

STRIP_KEYS = {
    "Commander", "Cmdr", "FID", "Ship", "Ship_Localised", "ShipID", "ShipName",
    "ShipIdent", "Wanted", "ActiveFine", "CockpitBreach", "MyReputation",
    "SquadronFaction", "HappiestSystem", "HomeSystem", "FuelUsed", "FuelLevel",
    "BoostUsed", "JumpDist", "Latitude", "Longitude", "Taxi", "Multicrew",
    "PlayerControlled",
}

MARKET_EVENTS = {"Market", "Outfitting", "Shipyard"}
NO_OWNER_MESSAGE = "This key belongs to no commander. Paste your own key from Atlas, My panel, API key."
SHARING_OFF_MESSAGE = "Sharing is switched off for this commander in Atlas."

# Companion JSON files whose contents are merged into matching journal lines (Entry 2)
COMPANION_MERGE = {
    "NavRoute": ("NavRoute.json", ("Route",)),
    "Cargo": ("Cargo.json", ("Inventory",)),
    "ModuleInfo": ("ModulesInfo.json", ("Modules",)),
    "ShipLocker": ("ShipLocker.json", ("Items", "Components", "Consumables", "Data")),
    "Backpack": ("Backpack.json", ("Items", "Components", "Consumables", "Data")),
    "FCMaterials": ("FCMaterials.json", ("Items", "CarrierID", "CarrierName")),
    "Market": ("Market.json", ("Items",)),
    "Outfitting": ("Outfitting.json", ("Items",)),
    "Shipyard": ("Shipyard.json", ("PriceList",)),
}

LIVE_MAP_EVENTS = {
    "NavRoute", "NavRouteClear", "FSDTarget", "StartJump", "FSDJump",
    "SupercruiseEntry", "SupercruiseExit", "Docked", "Undocked",
    "Touchdown", "Liftoff", "LoadGame", "Shutdown", "ShutDown",
    "CarrierLocation", "CarrierJump", "CarrierStats",
}

IMMEDIATE_FLUSH_EVENTS = {"CarrierLocation", "CarrierJump", "NavRoute", "NavRouteClear", "FSDTarget"}


def _is_valid_live_gameversion(gv: Any) -> bool:
    s = str(gv or "").strip()
    if not s:
        return True  # allow if Fileheader/LoadGame hasn't been seen yet
    if not s.startswith("4."):
        return False
    if _INVALID_VERSION_RE.search(s):
        return False
    return True


def _strip(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip(v) for k, v in obj.items() if k not in STRIP_KEYS}
    if isinstance(obj, list):
        return [_strip(v) for v in obj]
    return obj


def _ts(s: Any) -> Optional[int]:
    try:
        raw = str(s or "").strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return None


def _retry_after(headers: Any) -> float:
    if not headers:
        return 0.0
    v = headers.get("Retry-After")
    if v is None:
        return 0.0
    s = str(v).strip()
    if not s:
        return 0.0
    try:
        val = float(s)
        if math.isfinite(val):
            return max(1.0, min(900.0, val))
    except Exception:
        pass
    try:
        dt = parsedate_to_datetime(s)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            delta = dt.timestamp() - time.time()
            return max(1.0, min(900.0, delta))
    except Exception:
        pass
    return 0.0


def _read_matching_json(folder: str, filename: str, ev_ts: str) -> Optional[Dict[str, Any]]:
    if not folder or not filename:
        return None
    path = os.path.join(folder, filename)
    if not os.path.isfile(path):
        return None
    for _ in range(3):
        try:
            with open(path, "r", encoding="utf-8") as f:
                doc = json.load(f)
            if not isinstance(doc, dict):
                return None
            if ev_ts and doc.get("timestamp") and str(doc.get("timestamp")).strip() != ev_ts:
                return None
            return doc
        except Exception:
            time.sleep(0.03)
    return None


def _wire(item: Dict[str, Any]) -> Dict[str, Any]:
    """Queue item without the local bookkeeping keys ("_wait", "_file")."""
    return {k: v for k, v in item.items() if not k.startswith("_")}


def _import_wire(item: Dict[str, Any]) -> Dict[str, Any]:
    """The import is strict: systemId64 must be present (null if unknown), pos is three numbers or absent."""
    out = _wire(item)
    out.setdefault("systemId64", None)
    # Lines queued by an earlier version can name the system being left: send the address only
    if (out.get("data") or {}).get("event") == "FSSSignalDiscovered" and not item.get("_named"):
        out["system"] = None
        out.pop("pos", None)
    pos = out.get("pos")
    if "pos" in out and not (isinstance(pos, list) and len(pos) == 3
                             and all(isinstance(v, (int, float)) for v in pos)):
        del out["pos"]
    return out


class EnhancedIngest:
    def __init__(self, app_version: str, queue_path: str = ""):
        self.app_version = app_version
        self.queue_path = queue_path
        self.lock = threading.RLock()
        self.cfg: Dict[str, Any] = {}
        self.file_ctx: Dict[str, Dict[str, Any]] = {}
        self.queues: Dict[str, List[Dict[str, Any]]] = {}       # per FID (live / <30d)
        self.import_queues: Dict[str, List[Dict[str, Any]]] = {} # per FID (>30d)
        self.cmdr_by_fid: Dict[str, str] = {}
        self.ignored: Set[str] = set()              # FIDs the user does not want sent
        self.ignored_files: Dict[str, str] = {}     # journal skipped for an ignored FID -> that FID
        self.imported_files: Set[str] = set()
        self.consent_by_fid: Dict[str, Any] = {}
        self.blocked: Dict[str, float] = {}
        self.not_linked: Set[str] = set()     # commanders the server refused with 403
        self._deferred: Set[str] = set()      # journals to read on a later run
        self.auth_fp = ""
        self.key_fp = ""             # the key the state below belongs to
        self.no_owner_fp = ""        # key that belongs to no commander
        self.no_owner_until = 0.0
        self.backoff = 0.0
        self.next_try = 0.0
        self.last_save = 0.0
        self.dirty = False
        # Senders: one request per commander at a time, commanders side by side
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._busy: Set[str] = set()
        self._last_send: Dict[str, float] = {}
        # ("live"|"import", fid) -> {"suspect": n, "limit": n} while narrowing down a refused request
        self.probe: Dict[Tuple[str, str], Dict[str, int]] = {}

        # Health / capability state from GET /api/health
        self.last_health_ts = 0.0
        self.health: Dict[str, Any] = {
            "superIngest": True,
            "wholeLines": True,
            "maxLine": DEFAULT_MAX_LINE,
            "maxLines": DEFAULT_MAX_LINES,
            "maxBytes": DEFAULT_MAX_BYTES,
        }

        # Live map state (Entries 5 & 22)
        self.live_active = False
        self.live_next_poll_ts = 0.0
        self.live_last_post_ts = 0.0
        self.live_buffer: List[Dict[str, Any]] = []
        self._folder_cmdr: Dict[str, Tuple[str, str]] = {}   # journal folder -> who plays there
        self._status_sent: Dict[str, Tuple[Any, Any]] = {}  # folder -> (timestamp, flags) last sent
        self._status_last: Dict[str, float] = {}
        self._status_next_ts = 0.0        # wait asked for by the server
        self.live_last_known: Dict[str, Dict[str, Any]] = {}  # key -> event dict
        self.live_folder: str = ""
        self.live_fid: str = ""
        self.live_cmdr: str = ""

        # Historical import state (Entry 21)
        self.journal_dirs: Set[str] = set()
        self._live_paths: Set[str] = set()
        self._import_cursor_file: str = ""
        self._import_next_ts: float = 0.0

        # Lines read before the commander of their file is known
        self._pre_fid: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {}

        self.status: Dict[str, Any] = {
            "state": "off",
            "sent": 0,
            "held": 0,
            "last_error": "",
        }
        self._load()

    # ---- config -----------------------------------------------------------------
    def update_config(self, cfg: Dict[str, Any]) -> None:
        with self.lock:
            self.cfg = dict(cfg or {})
            self._apply_ignored(self.cfg.get("ignored_commanders") or {})
            for d in (self.cfg.get("journal_dirs") or []):
                ds = str(d or "").strip()
                if ds:
                    self.journal_dirs.add(os.path.normpath(ds))
            key = str(self.cfg.get("ananke_api_key") or "").strip()
            fp = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12] if key else ""
            if fp != self.key_fp:
                if self.key_fp or fp:
                    logger.info("Enhanced ingest: API key changed; asking consent again, queue kept")
                self.key_fp = fp
                self.consent_by_fid.clear()
                self.blocked.clear()
                self.not_linked.clear()
                self._deferred.clear()
                self.probe.clear()
                self.no_owner_fp = ""
                self.backoff = self.next_try = 0.0
                self._import_next_ts = self.live_next_poll_ts = 0.0
                self.status["last_error"] = ""
                self._wake.set()
            if fp and fp != self.auth_fp:
                self.auth_fp = ""
                if self.status.get("state") in ("key rejected", "no key"):
                    self.status["last_error"] = ""
                    self._wake.set()

    # ---- ignored commanders ------------------------------------------------------
    def _apply_ignored(self, mapping: Dict[str, str]) -> None:
        ignored = {str(f) for f in mapping}
        # Journals skipped for somebody who is back on "Send" are read again
        for path, fid in list(self.ignored_files.items()):
            if fid not in ignored:
                del self.ignored_files[path]
                self.imported_files.discard(path)
                self.dirty = True
        if ignored == self.ignored:
            return
        self.ignored = ignored
        for fid in ignored:
            self.blocked.pop(fid, None)
            self.not_linked.discard(fid)
            self.consent_by_fid.pop(fid, None)
            self.live_last_known.pop(fid, None)
            self.probe.pop(("live", fid), None)
            self.probe.pop(("import", fid), None)
        for folder, (fid, _) in list(self._folder_cmdr.items()):
            if fid in ignored:
                del self._folder_cmdr[folder]
        if self.live_fid in ignored:
            self.live_fid = self.live_cmdr = ""
            self.live_buffer = []
            self.live_active = False
        self.status["last_error"] = ""
        self._wake.set()
        logger.info("Enhanced ingest: ignoring %d commander(s): %s", len(ignored), sorted(ignored))

    def waiting_lines(self, fid: str) -> int:
        with self.lock:
            return len(self.queues.get(fid, [])) + len(self.import_queues.get(fid, []))

    def delete_waiting(self, fid: str) -> int:
        """Drop an ignored commander's queued lines. Their journals are read again after "Send"."""
        with self.lock:
            if fid not in self.ignored:
                return 0
            gone = self.queues.pop(fid, []) + self.import_queues.pop(fid, [])
            for item in gone:
                if item.get("_file"):
                    self.ignored_files[item["_file"]] = fid
            self.dirty = True
            self._save()
        logger.info("Enhanced ingest: deleted %d waiting line(s) of ignored commander %s", len(gone), fid)
        return len(gone)

    def _feature_enabled(self) -> bool:
        """On for everyone with a key, unless switched off."""
        choice = self.cfg.get("enhanced_enabled")
        return bool(self._has_key()) if choice is None else bool(choice)

    def _has_key(self) -> str:
        return str(self.cfg.get("ananke_api_key") or "").strip()

    def _own_cmdr(self) -> str:
        return str(self.cfg.get("enhanced_own_cmdr") or "").strip().lower()

    # ---- queue persistence ------------------------------------------------------
    def _load(self) -> None:
        if not self.queue_path or not os.path.isfile(self.queue_path):
            return
        try:
            with open(self.queue_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.queues = {str(k): list(v) for k, v in (data.get("queues") or {}).items()}
            self.import_queues = {str(k): list(v) for k, v in (data.get("import_queues") or {}).items()}
            self.cmdr_by_fid = dict(data.get("cmdr_by_fid") or {})
            self.imported_files = {str(x) for x in (data.get("imported_files") or []) if x}
            self.ignored_files = {str(k): str(v) for k, v in (data.get("ignored_files") or {}).items()}
            total = sum(len(v) for v in self.queues.values()) + sum(len(v) for v in self.import_queues.values())
            logger.info("Enhanced ingest: loaded %d queued event(s) from disk", total)
        except Exception as exc:
            logger.warning("Enhanced ingest: could not read queue file: %s", exc)

    def _save(self) -> None:
        if not self.queue_path:
            return
        try:
            tmp = self.queue_path + ".tmp"
            payload = {
                "queues": self.queues,
                "import_queues": self.import_queues,
                "cmdr_by_fid": self.cmdr_by_fid,
                "imported_files": sorted(self.imported_files),
                "ignored_files": self.ignored_files,
            }
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, separators=(",", ":"))
            os.replace(tmp, self.queue_path)
            self.dirty = False
        except Exception as exc:
            logger.warning("Enhanced ingest: could not save queue: %s", exc)

    def _partition_and_bound(self) -> None:
        """Move >30d events, and any overflow of the live queue, to import_queues. Nothing is dropped."""
        now = time.time()
        for fid in list(self.queues):
            live_q: List[Dict[str, Any]] = []
            old_q: List[Dict[str, Any]] = []
            for e in self.queues[fid]:
                (old_q if now - e.get("ts", now) >= MAX_AGE_S else live_q).append(e)
            if len(live_q) > MAX_QUEUED:
                extra = len(live_q) - MAX_QUEUED
                old_q.extend(live_q[:extra])
                live_q = live_q[extra:]
            if old_q:
                self.import_queues.setdefault(fid, []).extend(old_q)
                self.dirty = True
                logger.debug("Enhanced ingest: moved %d event(s) to the import queue for %s", len(old_q), fid)
            if live_q:
                self.queues[fid] = live_q
            else:
                self.queues.pop(fid, None)
        self.status["held"] = self._queued_total()

    def _queued_total(self) -> int:
        return sum(len(v) for v in self.queues.values()) + sum(len(v) for v in self.import_queues.values())

    # ---- files beside the journal -----------------------------------------------
    def _merge_companion(self, data: Dict[str, Any], wait: Dict[str, Any]) -> bool:
        """Put the file's content into the line. False while the file does not match it yet."""
        doc = _read_matching_json(wait["folder"], wait["file"], wait["ts"])
        if not doc:
            return False
        if data.get("event") in MARKET_EVENTS:
            mid = doc.get("MarketID")
            if mid != data.get("MarketID") or (wait.get("docked") is not None and mid != wait["docked"]):
                return False
        added = {k: doc[k] for k in wait["fields"] if doc.get(k) is not None}
        max_line = int(self.health.get("maxLine") or DEFAULT_MAX_LINE)
        if len(json.dumps({**data, **added}, separators=(",", ":")).encode("utf-8")) > max_line:
            logger.warning("Enhanced ingest: %s with file content exceeds maxLine; sending the line alone",
                           data.get("event"))
            return True
        data.update(added)
        return True

    def _resolve_waiting(self) -> None:
        """Retry lines whose file was late; after COMPANION_WAIT_S send them without its content."""
        now = time.time()
        with self.lock:
            for queues in (self.queues, self.import_queues):
                for qfid, q in queues.items():
                    for item in q:
                        wait = item.get("_wait")
                        if not wait:
                            continue
                        name = item["data"].get("event")
                        if self._merge_companion(item["data"], wait):
                            logger.debug("Enhanced ingest: %s got its file content", name)
                        elif now < wait["until"]:
                            continue
                        else:
                            logger.info("Enhanced ingest: no matching %s for %s; sending the line without it",
                                        wait["file"], name)
                        del item["_wait"]
                        self.dirty = True
                        if name in LIVE_MAP_EVENTS:
                            self._track_live(name, item["data"], qfid)
                        if name in IMMEDIATE_FLUSH_EVENTS:
                            self._wake.set()

    def _track_live(self, name: str, live_ev: Dict[str, Any], fid: str) -> None:
        """Remember the last known state for the live map (Entry 5) and stream it while the map is open."""
        live_ev = dict(live_ev)
        for key, names in (
            ("pos", ("Location", "FSDJump", "CarrierJump")),
            ("dock", ("Docked", "Undocked")),
            ("route", ("NavRoute", "NavRouteClear")),
            ("target", ("FSDTarget",)),
            ("carrier", ("CarrierLocation", "CarrierStats")),
        ):
            if name in names:
                self.live_last_known.setdefault(fid, {})[key] = live_ev
        if self.live_active and fid == self.live_fid:
            self.live_buffer.append(live_ev)

    # ---- refused requests --------------------------------------------------------
    def _line_limit(self, kind: str, fid: str) -> int:
        max_lines = int(self.health.get("maxLines") or DEFAULT_MAX_LINES)  # the server's number, no cap of ours
        probe = self.probe.get((kind, fid))
        return max(1, min(max_lines, probe["limit"])) if probe else max_lines

    def _narrow(self, kind: str, fid: str, batch: List[Dict[str, Any]], code: int) -> bool:
        """After a 400/413 split the request. True when one line is left and must be dropped."""
        if len(batch) > 1:
            self.probe[(kind, fid)] = {"suspect": len(batch), "limit": len(batch) // 2}
            logger.warning("Enhanced %s: HTTP %d for %d line(s); retrying in halves", kind, code, len(batch))
            return False
        self.probe.pop((kind, fid), None)
        data = batch[0].get("data") or {}
        logger.warning("Enhanced %s: HTTP %d for a single line; dropping %s of %s",
                       kind, code, data.get("event"), data.get("timestamp"))
        return True

    def _accepted(self, kind: str, fid: str, count: int) -> None:
        probe = self.probe.get((kind, fid))
        if probe:
            probe["suspect"] -= count
            if probe["suspect"] <= 0:
                del self.probe[(kind, fid)]
            else:
                probe["limit"] = min(probe["limit"], probe["suspect"])

    def _remove(self, queues: Dict[str, List[Dict[str, Any]]], fid: str, batch: List[Dict[str, Any]]) -> None:
        """Take lines off a queue; a journal file is done once none of its lines are queued."""
        gone = {id(e) for e in batch}
        rest = [e for e in queues.get(fid, []) if id(e) not in gone]
        if rest:
            queues[fid] = rest
        else:
            queues.pop(fid, None)
        files = {e["_file"] for e in batch if e.get("_file")}
        if files:
            still = {e.get("_file") for q in list(self.queues.values()) + list(self.import_queues.values()) for e in q}
            for path in files - still:
                self.imported_files.add(path)
                logger.info("Enhanced import: %s fully accepted, marked done", os.path.basename(path))
        self.dirty = True

    # ---- journal events ---------------------------------------------------------
    def on_event(self, ev: Dict[str, Any], journal_path: str, folder: str, is_live: bool) -> None:
        if not isinstance(ev, dict) or not journal_path:
            return
        name = str(ev.get("event") or "").strip()
        if not name or name == "Status":
            return

        with self.lock:
            ctx = self.file_ctx.get(journal_path)
            if ctx is None:
                ctx = self.file_ctx[journal_path] = {
                    "cmdr": "", "fid": "", "sysaddr": None, "sysname": "", "starpos": None,
                    "docked_mid": None, "ring": "", "gameversion": "",
                }
                self._seed_from_previous_part(journal_path, ctx)
            if name == "Fileheader":
                gv = str(ev.get("gameversion") or "").strip()
                if gv:
                    ctx["gameversion"] = gv
            elif name == "Commander":
                ctx["cmdr"] = str(ev.get("Name") or ctx["cmdr"])
                ctx["fid"] = str(ev.get("FID") or ctx["fid"])
            elif name == "LoadGame":
                ctx["cmdr"] = str(ev.get("Commander") or ctx["cmdr"])
                ctx["fid"] = str(ev.get("FID") or ctx["fid"])
                gv = str(ev.get("gameversion") or "").strip()
                if gv:
                    ctx["gameversion"] = gv
            elif name in ("Location", "FSDJump", "CarrierJump"):
                # Keep SystemAddress, StarSystem, StarPos atomically from the same line (Entry 1)
                if ev.get("SystemAddress") is not None:
                    ctx["sysaddr"] = ev.get("SystemAddress")
                    ctx["sysname"] = str(ev.get("StarSystem") or "")
                    ctx["starpos"] = ev.get("StarPos") if isinstance(ev.get("StarPos"), list) else None
                ctx["ring"] = ""
            elif name == "SupercruiseExit":
                if str(ev.get("BodyType") or "") == "PlanetaryRing" and ev.get("Body"):
                    ctx["ring"] = str(ev.get("Body"))
            elif name == "SupercruiseEntry":
                ctx["ring"] = ""
            elif name == "Docked":
                if ev.get("MarketID") is not None:
                    ctx["docked_mid"] = ev.get("MarketID")
            elif name == "Undocked":
                ctx["docked_mid"] = None

            if folder:
                self.journal_dirs.add(os.path.normpath(folder))

            self._live_paths.add(os.path.normpath(journal_path))
            if not self._feature_enabled():
                return

            if not _is_valid_live_gameversion(ctx.get("gameversion")):
                return

            fid, cmdr = ctx["fid"], ctx["cmdr"]
            if fid and fid in self.ignored:
                self._pre_fid.pop(journal_path, None)
                if folder:
                    self._folder_cmdr.pop(os.path.normpath(folder), None)
                return
            if not fid:
                # Fileheader and the like come before the commander: hold them until it is known
                held = self._pre_fid.setdefault(journal_path, [])
                if len(held) < 200:
                    held.append((name, ev))
                return

            if folder:
                self._folder_cmdr[os.path.normpath(folder)] = (fid, cmdr)
            if folder and (is_live or not self.live_fid):
                self.live_folder = folder
                self.live_fid = fid
                self.live_cmdr = cmdr

            for held_name, held_ev in self._pre_fid.pop(journal_path, []):
                self._queue_line(held_name, held_ev, folder, ctx)
            self._queue_line(name, ev, folder, ctx)

    def _queue_line(self, name: str, ev: Dict[str, Any], folder: str, ctx: Dict[str, Any]) -> None:
            fid = ctx["fid"]
            item = self._build_journal_item(name, ev, folder, ctx)
            if not item:
                return
            items = [item]

            self.cmdr_by_fid[fid] = ctx["cmdr"]
            self.queues.setdefault(fid, []).append(item)
            self.dirty = True
            self._wake.set()

            # A line still waiting for its file is handled by _resolve_waiting once it is complete
            if "_wait" not in items[0]:
                if name in LIVE_MAP_EVENTS:
                    self._track_live(name, items[0]["data"], fid)
                # Entry 4 / 5: carrier place, route and target go at once
                if name in IMMEDIATE_FLUSH_EVENTS or (
                    name == "Docked" and str(ev.get("StationType") or "") == "FleetCarrier"
                ):
                    self._wake.set()

            logger.debug("Enhanced ingest: queued %s for %s", name, fid)

    def _seed_from_previous_part(self, journal_path: str, ctx: Dict[str, Any]) -> None:
        """A continued journal (.02 and up) may not name the commander or the place: look in the part before."""
        match = re.match(r"^(.*\.)(\d+)(\.log)$", journal_path)
        if not match or int(match.group(2)) < 2:
            return
        prev = f"{match.group(1)}{int(match.group(2)) - 1:0{len(match.group(2))}d}{match.group(3)}"
        if not os.path.isfile(prev):
            return
        older = dict(ctx)
        self._seed_from_previous_part(prev, older)
        try:
            with open(prev, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    try:
                        ev = json.loads(line)
                        name = ev.get("event")
                    except Exception:
                        continue
                    if name in ("Commander", "LoadGame"):
                        older["cmdr"] = str(ev.get("Name") or ev.get("Commander") or older["cmdr"])
                        older["fid"] = str(ev.get("FID") or older["fid"])
                        older["gameversion"] = str(ev.get("gameversion") or older["gameversion"])
                    elif name in ("Location", "FSDJump", "CarrierJump") and ev.get("SystemAddress") is not None:
                        older.update(sysaddr=ev["SystemAddress"], sysname=str(ev.get("StarSystem") or ""),
                                     starpos=ev.get("StarPos"))
                        if older["fid"]:
                            self.live_last_known.setdefault(older["fid"], {})["pos"] = ev
                    elif name == "Docked":
                        older["docked_mid"] = ev.get("MarketID")
                    elif name == "Undocked":
                        older["docked_mid"] = None
            ctx.update(older)
            logger.debug("Enhanced ingest: continued journal, took commander and place from %s",
                         os.path.basename(prev))
        except OSError as exc:
            logger.debug("Enhanced ingest: could not read %s: %s", prev, exc)

    def _build_journal_item(
        self, name: str, ev: Dict[str, Any], folder: str, ctx: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        ts = _ts(ev.get("timestamp"))
        if ts is None:
            return None
        sysid = ev.get("SystemAddress")
        if sysid is None:
            sysid = ctx.get("sysaddr")

        data = dict(ev)
        ev_ts = str(ev.get("timestamp") or "").strip()

        # Merge companion JSON beside the journal if timestamp matches (Entry 2)
        wait: Optional[Dict[str, Any]] = None
        if name in COMPANION_MERGE and folder:
            fname, fields = COMPANION_MERGE[name]
            if fields[0] not in data:
                wait = {
                    "folder": folder, "file": fname, "fields": list(fields), "ts": ev_ts,
                    "docked": ctx.get("docked_mid"), "until": time.time() + COMPANION_WAIT_S,
                }
                if self._merge_companion(data, wait):
                    wait = None

        # Entry 9: ProspectedAsteroid ring from last SupercruiseExit(PlanetaryRing)
        if name == "ProspectedAsteroid" and ctx.get("ring") and "ring" not in data:
            data["ring"] = ctx["ring"]

        ev_class = "market" if name in MARKET_EVENTS else EVENT_CLASS.get(name, "reserve")
        whole_lines = bool(self.health.get("wholeLines", True))
        if not whole_lines and ev_class in ("scans", "visits", "location"):
            data = _strip(data)
            if name in ("Scan", "SAAScanComplete"):
                if "BodyName" in ev and "body" not in data:
                    data["body"] = ev["BodyName"]
                if ctx.get("sysname") and "systemName" not in data:
                    data["systemName"] = ctx["sysname"]

        max_line = int(self.health.get("maxLine") or DEFAULT_MAX_LINE)
        if len(json.dumps(data, separators=(",", ":")).encode("utf-8")) > max_line:
            logger.debug("Enhanced ingest: %s exceeds maxLine (%d), skipped", name, max_line)
            return None

        item: Dict[str, Any] = {"class": ev_class, "ts": ts, "data": data}
        if sysid is not None:
            item["systemId64"] = sysid
        if wait:
            item["_wait"] = wait
        return item

    def _not_linked_message(self) -> str:
        if self.cfg.get("ananke_hide_cmdr"):
            return ("The GDR could not match this commander. Allow sending the commander name, or sign in to Atlas with this commander once.")
        return "GDN Uplink: a commander is not linked to your key - link it on Atlas > Commander Manager."

    def _log_not_taken(self, kind: str, rid: str, res: Any) -> None:
        entries = res.get("notTaken") if isinstance(res, dict) else None
        if entries:
            logger.warning("Enhanced %s X-Request-Id=%s: %d entr(ies) not taken: %s", kind, rid,
                           len(entries), json.dumps(entries[:5] if isinstance(entries, list) else entries)[:800])

    # ---- HTTP helpers -----------------------------------------------------------
    def _headers(self, key: str, fid: str = "", cmdr: str = "") -> Dict[str, str]:
        h = {
            "User-Agent": f"EDLogistics/{self.app_version}",
            "Content-Type": "application/json",
        }
        if key:
            h["X-Api-Key"] = key
        if SEND_COMMANDER_HEADERS and fid:
            h["X-Commander-FID"] = fid
            if cmdr and not self.cfg.get("ananke_hide_cmdr"):
                h["X-Commander-Name"] = urllib.parse.quote(cmdr[:40], safe="")
        return h

    def _call(self, url: str, key: str, body: Optional[bytes], fid: str = "", cmdr: str = ""):
        req = urllib.request.Request(
            url,
            data=body,
            headers=self._headers(key, fid, cmdr),
            method="POST" if body is not None else "GET",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, resp.read().decode("utf-8", "ignore"), resp.headers

    def _refresh_health(self, force: bool = False) -> bool:
        now = time.time()
        if not force and (now - self.last_health_ts) < HEALTH_TTL_S:
            return bool(self.health.get("superIngest", True))
        self.last_health_ts = now
        try:
            req = urllib.request.Request(
                HEALTH_URL,
                headers={"User-Agent": f"EDLogistics/{self.app_version}"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8", "ignore") or "{}")
            ingest_cfg = data.get("ingest") if isinstance(data.get("ingest"), dict) else {}
            with self.lock:
                self.health = {
                    "superIngest": bool(data.get("superIngest", True)),
                    "wholeLines": bool(ingest_cfg.get("wholeLines", True)),
                    "maxLine": int(ingest_cfg.get("maxLine") or DEFAULT_MAX_LINE),
                    "maxLines": int(ingest_cfg.get("maxLines") or DEFAULT_MAX_LINES),
                    "maxBytes": int(ingest_cfg.get("maxBytes") or DEFAULT_MAX_BYTES),
                }
            logger.debug("Enhanced ingest health: superIngest=%s wholeLines=%s maxLines=%s",
                         self.health["superIngest"], self.health["wholeLines"], self.health["maxLines"])
        except Exception as exc:
            logger.debug("Enhanced ingest health probe failed: %s", exc)
        return bool(self.health.get("superIngest", True))

    def key_without_commander(self, key: str) -> bool:
        return (self.no_owner_fp == hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
                and time.time() < self.no_owner_until)

    def check_key_owner(self, key: str, fid: str, cmdr: str) -> bool:
        """False when the key belongs to no commander (used before the batch upload)."""
        if not self.key_without_commander(key):
            self._refresh_consent(key, fid, cmdr)
        return not self.key_without_commander(key)

    def _refresh_consent(self, key: str, fid: str, cmdr: str) -> Optional[Set[str]]:
        if fid in self.ignored:
            return None
        hit = self.consent_by_fid.get(fid)
        if hit and time.time() - hit[1] < CONSENT_TTL_S:
            return hit[0]
        # A 403 (not linked) or a failed request is not asked again before its wait is over,
        # however often the caller comes round
        now = time.time()
        if self.blocked.get(fid, 0) > now or now < self.next_try:
            return None
        try:
            _, text, hdrs = self._call(CONSENT_URL, key, None, fid, cmdr)
            data = json.loads(text or "{}")
            classes = {str(c) for c in (data.get("classes") or [])}
            # An explicit null owner: team or test key, nothing of a commander may go out with it
            if "commanderFid" in data and data["commanderFid"] is None:
                self.no_owner_fp = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
                self.no_owner_until = time.time() + CONSENT_TTL_S
                self.status.update(state="held", last_error=NO_OWNER_MESSAGE)
                logger.warning("Enhanced ingest: key belongs to no commander; queue kept")
                return None
            self.consent_by_fid[fid] = (classes, time.time())
            self.not_linked.discard(fid)
            logger.info(
                "Enhanced ingest: consent classes %s (X-Request-Id=%s)",
                sorted(classes),
                (hdrs.get("X-Request-Id") if hdrs else None) or "-",
            )
            return classes
        except urllib.error.HTTPError as exc:
            rid = (exc.headers.get("X-Request-Id") if exc.headers else None) or "-"
            if exc.code == 401:
                self._on_401(key, rid)
            elif exc.code == 403:
                try:
                    said = str(json.loads(exc.read().decode("utf-8", "ignore")).get("error") or "").strip()[:200]
                except Exception:
                    said = ""
                self.blocked[fid] = time.time() + 600
                self.not_linked.add(fid)
                self.status["last_error"] = f"{cmdr or fid}: {said}" if said else self._not_linked_message()
                logger.warning("Enhanced ingest: consent 403 (not linked) for %s %s X-Request-Id=%s - holding 10 min: %s",
                               fid, cmdr, rid, said)
            else:
                logger.warning("Enhanced ingest: consent HTTP %d X-Request-Id=%s", exc.code, rid)
                self.status["last_error"] = f"consent HTTP {exc.code}"
                self.next_try = time.time() + (_retry_after(exc.headers) or 60.0)
            try:
                exc.close()
            except Exception:
                pass
            return None
        except Exception as exc:
            logger.warning("Enhanced ingest: consent failed: %s", exc)
            self.next_try = time.time() + 60.0
            return None

    def _on_401(self, key: str, rid: str) -> None:
        self.auth_fp = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
        self.status["state"] = "key rejected"
        self.status["last_error"] = (
            "Not connected to the GDR. Paste your key from Atlas, My panel, API key."
        )
        logger.warning("Enhanced ingest: HTTP 401 X-Request-Id=%s - paused until key changes", rid)

    # ---- live map (Entries 5 & 22) ----------------------------------------------
    def _tick_live(self, key: str) -> None:
        now = time.time()
        if not self.live_fid or not key:
            return
        if self.blocked.get(self.live_fid, 0) > now:
            self.live_active = False
            return
        if now >= self.live_next_poll_ts:
            try:
                _, text, _ = self._call(LIVE_URL, key, None, self.live_fid, self.live_cmdr)
                data = json.loads(text or "{}")
                was_active = self.live_active
                self.live_active = bool(data.get("live", False))
                nxt = max(1.0, float(data.get("next") or 20.0))
                self.live_next_poll_ts = now + nxt
                if self.live_active and not was_active:
                    known = self.live_last_known.get(self.live_fid, {})
                    seed = [dict(v) for v in known.values() if isinstance(v, dict)]
                    if seed:
                        self.live_buffer = seed + self.live_buffer
            except Exception as exc:
                self.live_active = False
                self.live_next_poll_ts = now + 20.0
                logger.debug("Enhanced live poll skipped: %s", exc)
                return

        if not self.live_active or (now - self.live_last_post_ts) < 1.0:
            return

        events: List[Dict[str, Any]] = []
        with self.lock:
            if self.live_buffer:
                events.extend(self.live_buffer[:LIVE_MAX_LINES])
                self.live_buffer = self.live_buffer[LIVE_MAX_LINES:]
            folder = self.live_folder
            fid = self.live_fid
            cmdr = self.live_cmdr

        if not events:
            return

        body = json.dumps({"events": events[:LIVE_MAX_LINES]}, separators=(",", ":")).encode("utf-8")
        if len(body) > LIVE_MAX_BYTES:
            events = events[: max(1, len(events) // 2)]
            body = json.dumps({"events": events}, separators=(",", ":")).encode("utf-8")

        self.live_last_post_ts = now
        try:
            self._call(LIVE_URL, key, body, fid, cmdr)
        except Exception as exc:
            logger.debug("Enhanced live POST failed: %s", exc)

    # ---- ship status (Entry 22) --------------------------------------------------
    def _tick_status(self, key: str) -> None:
        """Send each journal folder's Status.json under the commander who plays there."""
        with self.lock:
            folders = list(self._folder_cmdr.items())
        for folder, (fid, cmdr) in folders:
            self._send_status(key, folder, fid, cmdr)

    def _send_status(self, key: str, folder: str, fid: str, cmdr: str) -> None:
        """At once when the flags change, else once a second, and only with a new timestamp."""
        now = time.time()
        with self.lock:
            consent = self.consent_by_fid.get(fid)
            if (not key or not self._feature_enabled() or now < self._status_next_ts
                    or now < self.next_try or not consent or not consent[0] or self.blocked.get(fid, 0) > now
                    or self.key_without_commander(key)
                    or self.auth_fp == hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]):
                return
        try:
            with open(os.path.join(folder, "Status.json"), "r", encoding="utf-8") as handle:
                doc = json.load(handle)
        except (OSError, ValueError):
            return  # missing, or being written: read again next round
        if not isinstance(doc, dict):
            return
        stamp = _ts(doc.get("timestamp"))
        flags = (doc.get("Flags"), doc.get("Flags2"))
        last = self._status_sent.get(folder)
        if stamp is None or last == (stamp, flags):
            return
        # A file left over from an earlier session (game closed) is never sent
        if last is None and now - stamp > FRESH_S:
            return
        changed = last is None or flags != last[1]
        if not changed and now - self._status_last.get(folder, 0.0) < 1.0:
            return
        doc["event"] = "Status"
        body = json.dumps({"events": [doc]}, separators=(",", ":")).encode("utf-8")
        self._status_last[folder] = now
        try:
            self._call(LIVE_URL, key, body, fid, cmdr)
            self._status_sent[folder] = (stamp, flags)
            if changed:
                logger.debug("Enhanced status: sent for %s, Flags=%s Flags2=%s", fid, *flags)
        except urllib.error.HTTPError as exc:
            rid = (exc.headers.get("X-Request-Id") if exc.headers else None) or "-"
            if exc.code == 401:
                self._on_401(key, rid)
            self._status_next_ts = now + (_retry_after(exc.headers) or (60.0 if exc.code in (429, 503) else 30.0))
            logger.warning("Enhanced status HTTP %d for %s X-Request-Id=%s", exc.code, fid, rid)
            try:
                exc.close()
            except Exception:
                pass
        except Exception as exc:
            self._status_next_ts = now + 10.0
            logger.debug("Enhanced status POST failed: %s", exc)

    # ---- old journals import (Entry 21) -----------------------------------------
    def _scan_next_old_journal(self) -> bool:
        """Read one un-imported Journal.*.log (oldest first, read-only) into import_queues."""
        with self.lock:
            dirs = sorted(self.journal_dirs)
            done = set(self.imported_files)
            live_paths = set(self._live_paths)
            done |= self._deferred | set(self.ignored_files)
            # Files whose lines are still queued are not read again
            done |= {e["_file"] for q in list(self.queues.values()) + list(self.import_queues.values())
                     for e in q if e.get("_file")}
            sendable = sum(len(v) for qs in (self.queues, self.import_queues)
                           for f, v in qs.items() if f not in self.not_linked and f not in self.ignored)
            if sendable >= MAX_QUEUED:
                logger.debug("Enhanced import: queue is full, reading pauses")
                return False
            whole_lines = bool(self.health.get("wholeLines", True))
            max_line = int(self.health.get("maxLine") or DEFAULT_MAX_LINE)
        if not dirs:
            return False

        candidates: List[Tuple[float, str]] = []
        for d in dirs:
            if not d or not os.path.isdir(d):
                continue
            for p in glob.glob(os.path.join(d, "Journal.*.log")):
                np = os.path.normpath(p)
                if np in done or np in live_paths:
                    continue
                try:
                    candidates.append((os.path.getmtime(np), np))
                except OSError:
                    continue
        if not candidates:
            return False
        candidates.sort(key=lambda x: (x[0], x[1]))
        target_path = candidates[0][1]

        fid = ""
        cmdr = ""
        gv = ""
        sys_rec: Optional[Dict[str, Any]] = None
        pending_pre_fid: List[Dict[str, Any]] = []
        queued: Dict[str, List[Dict[str, Any]]] = {}   # one queue per commander
        names: Dict[str, str] = {}
        skip_file = False
        systems: Dict[Any, Dict[str, Any]] = {}   # SystemAddress -> name and position, from this file

        try:
            with open(target_path, "r", encoding="utf-8", errors="ignore") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    name = str(ev.get("event") or "").strip()
                    if not name or name == "Status":
                        continue
                    if name == "Fileheader":
                        gv = str(ev.get("gameversion") or "").strip()
                        if gv and not _is_valid_live_gameversion(gv):
                            skip_file = True
                            break
                    elif name == "Commander":
                        cmdr = str(ev.get("Name") or cmdr)
                        fid = str(ev.get("FID") or fid)
                    elif name == "LoadGame":
                        cmdr = str(ev.get("Commander") or cmdr)
                        fid = str(ev.get("FID") or fid)
                        lgv = str(ev.get("gameversion") or "").strip()
                        if lgv:
                            gv = lgv
                            if not _is_valid_live_gameversion(gv):
                                skip_file = True
                                break
                    elif name in ("Location", "FSDJump", "CarrierJump"):
                        if ev.get("SystemAddress") is not None and ev.get("StarSystem"):
                            try:
                                sys_rec = {
                                    "id64": int(ev["SystemAddress"]),
                                    "name": str(ev["StarSystem"]).strip(),
                                    "pos": list(ev["StarPos"]) if isinstance(ev.get("StarPos"), list) and len(ev["StarPos"]) == 3 else None,
                                }
                                systems[sys_rec["id64"]] = sys_rec
                            except (TypeError, ValueError):
                                pass

                    ts = _ts(ev.get("timestamp"))
                    if ts is None:
                        continue
                    ev_class = EVENT_CLASS.get(name, "reserve")
                    if name in MARKET_EVENTS:
                        ev_class = "market"
                    data = dict(ev)
                    if not whole_lines and ev_class in ("scans", "visits", "location"):
                        data = _strip(data)
                        if name in ("Scan", "SAAScanComplete") and "BodyName" in ev and "body" not in data:
                            data["body"] = ev["BodyName"]
                        if (sys_rec and sys_rec.get("name") and "systemName" not in data
                                and data.get("SystemAddress", sys_rec["id64"]) == sys_rec["id64"]):
                            data["systemName"] = sys_rec["name"]
                    if len(json.dumps(data, separators=(",", ":")).encode("utf-8")) > max_line:
                        continue

                    item: Dict[str, Any] = {"class": ev_class, "ts": ts, "data": data, "_file": target_path}
                    if ev.get("SystemAddress") is not None:
                        item["systemId64"] = ev["SystemAddress"]
                    elif sys_rec is not None:
                        item["systemId64"] = sys_rec["id64"]

                    if fid:
                        names[fid] = cmdr
                        mine = queued.setdefault(fid, [])
                        if pending_pre_fid:
                            mine.extend(pending_pre_fid)
                            pending_pre_fid.clear()
                        mine.append(item)
                    else:
                        if len(pending_pre_fid) < 50:
                            pending_pre_fid.append(item)
        except Exception as exc:
            logger.debug("Enhanced import: failed reading %s: %s", os.path.basename(target_path), exc)
            return False

        # Filled in after reading: scan signals are written before the jump line that names their system
        for items in list(queued.values()) + [pending_pre_fid]:
            for item in items:
                rec = systems.get(item.get("systemId64"))
                item["system"] = rec["name"] if rec else None
                item["_named"] = True
                if rec and rec.get("pos"):
                    item["pos"] = rec["pos"]

        with self.lock:
            self.dirty = True
            for ignored_fid in [f for f in queued if f in self.ignored]:
                del queued[ignored_fid]
                self.ignored_files[target_path] = ignored_fid
                if not queued:
                    return True
            # An unlinked commander's queue is capped; the file is left for a later run
            if queued and all(f in self.not_linked and len(self.import_queues.get(f, [])) >= MAX_QUEUED
                              for f in queued):
                self._deferred.add(target_path)
                logger.debug("Enhanced import: %s left for later, commander not linked",
                             os.path.basename(target_path))
                return True
            if skip_file or not queued:
                self.imported_files.add(target_path)  # nothing to send from this file
                logger.debug("Enhanced import: marked %s done (skipped=%s, nothing to send)",
                             os.path.basename(target_path), skip_file)
                return False
            for qfid, items in queued.items():
                self.cmdr_by_fid[qfid] = names[qfid]
                self.import_queues.setdefault(qfid, []).extend(items)
                logger.info("Enhanced import: queued %d historical event(s) from %s for %s",
                            len(items), os.path.basename(target_path), qfid)
            return True

    def _tick_import(self, key: str) -> None:
        now = time.time()
        if now < self._import_next_ts or now < self.next_try:
            return

        def ready() -> List[str]:
            with self.lock:
                return [f for f, q in self.import_queues.items()
                        if any("_wait" not in e for e in q) and self.blocked.get(f, 0) <= now
                        and f not in self.ignored]

        fids = ready()
        if not fids and self._scan_next_old_journal():
            fids = ready()
        fid = ""
        for cand in fids:
            allowed = self._refresh_consent(key, cand, self.cmdr_by_fid.get(cand, ""))
            if allowed:
                fid = cand
                break
        if not fid:
            return
        with self.lock:
            cmdr = self.cmdr_by_fid.get(fid, "")
            max_bytes = int(self.health.get("maxBytes") or DEFAULT_MAX_BYTES)
            batch: List[Dict[str, Any]] = []
            total_b = 32
            for item in [e for e in self.import_queues.get(fid, []) if "_wait" not in e][: self._line_limit("import", fid)]:
                enc_len = len(json.dumps(_import_wire(item), separators=(",", ":")).encode("utf-8")) + 1
                if batch and total_b + enc_len > max_bytes:
                    break
                batch.append(item)
                total_b += enc_len
            if not batch:
                return
            body = json.dumps({"events": [_import_wire(e) for e in batch]}, separators=(",", ":")).encode("utf-8")

        try:
            status, text, hdrs = self._call(IMPORT_URL, key, body, fid, cmdr)
            rid = (hdrs.get("X-Request-Id") if hdrs else None) or "-"
            logger.info("Enhanced import POST -> HTTP %d X-Request-Id=%s sent=%d", status, rid, len(batch))
            try:
                self._log_not_taken("import", rid, json.loads(text or "{}"))
            except ValueError:
                pass
            with self.lock:
                self._accepted("import", fid, len(batch))
                self._remove(self.import_queues, fid, batch)
                # Round robin, so one commander cannot hold up the others
                if fid in self.import_queues:
                    self.import_queues[fid] = self.import_queues.pop(fid)
                self.status["sent"] += len(batch)
                self._import_next_ts = now + 1.0
        except urllib.error.HTTPError as exc:
            rid = (exc.headers.get("X-Request-Id") if exc.headers else None) or "-"
            code = exc.code
            if code == 401:
                self._on_401(key, rid)
            elif code == 403:
                self.consent_by_fid.pop(fid, None)
                self.blocked[fid] = now + 600.0
                self.not_linked.add(fid)
                logger.warning("Enhanced import HTTP 403 X-Request-Id=%s - holding 10 min", rid)
            elif code in (429, 503):
                self._import_next_ts = now + (_retry_after(exc.headers) or 60.0)
            elif code == 400:
                # A wrong request is our fault: keep every line and stop the import for a while
                try:
                    err = exc.read().decode("utf-8", "ignore").strip()[:200]
                except Exception:
                    err = ""
                self._import_next_ts = now + 600.0
                self.status["last_error"] = "GDN Uplink: old journals were refused (HTTP 400); lines kept."
                logger.warning("Enhanced import HTTP 400 X-Request-Id=%s - lines kept, import paused: %s", rid, err)
            elif code == 413:
                with self.lock:
                    if self._narrow("import", fid, batch, code):
                        self._remove(self.import_queues, fid, batch)
                    self._import_next_ts = now + 1.0
            else:
                self._import_next_ts = now + 60.0
                logger.warning("Enhanced import HTTP %d X-Request-Id=%s - lines kept", code, rid)
            try:
                exc.close()
            except Exception:
                pass
        except Exception as exc:
            logger.debug("Enhanced import error: %s", exc)
            self._import_next_ts = now + 60.0

    def get_places(
        self,
        fid: str = "",
        cmdr: str = "",
        system_id64: Optional[int] = None,
        since: Optional[int] = None,
    ) -> Dict[str, Any]:
        """GET /api/enhanced/places (Entry 16): read back slots, facilities, plans, and app entries."""
        with self.lock:
            key = self._has_key()
            target_fid = fid or self.live_fid or next((f for f in self.cmdr_by_fid if f not in self.ignored), "")
            if target_fid in self.ignored:
                return {"ok": False, "error": "This commander is set to Ignore."}
            target_cmdr = cmdr or self.cmdr_by_fid.get(target_fid, "") or self.live_cmdr
        if not key:
            return {"ok": False, "error": "Not connected to the GDR. Paste your key from Atlas, My panel, API key."}
        params: List[str] = []
        if system_id64 is not None:
            params.append(f"systemId64={int(system_id64)}")
        if since is not None:
            params.append(f"since={int(since)}")
        url = PLACES_URL + (("?" + "&".join(params)) if params else "")
        try:
            _, text, _ = self._call(url, key, None, target_fid, target_cmdr)
            data = json.loads(text or "{}")
            return {"ok": True, **data} if isinstance(data, dict) else {"ok": True, "data": data}
        except urllib.error.HTTPError as exc:
            rid = (exc.headers.get("X-Request-Id") if exc.headers else None) or "-"
            if exc.code == 401:
                self._on_401(key, rid)
            try:
                exc.close()
            except Exception:
                pass
            return {"ok": False, "error": f"HTTP {exc.code}"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ---- main tick --------------------------------------------------------------
    def tick(self) -> None:
        """Call regularly (every few seconds) from a worker thread."""
        now = time.time()
        self._resolve_waiting()
        with self.lock:
            self.status["has_key"] = bool(self._has_key())
            if self.dirty and now - self.last_save >= 2.0:
                self.last_save = now
                self._partition_and_bound()
                self._save()
            if not self._feature_enabled():
                self.status["state"] = "off"
                return
            key = self._has_key()
            if not key:
                # Entry 24: no key -> make no request except /api/health, keep queue, inform commander
                self.status["state"] = "no key"
                self.status["last_error"] = (
                    "Not connected to the GDR. Paste your key from Atlas, My panel, API key."
                )
                self._refresh_health(force=False)
                return


        if not self._refresh_health(force=False):
            with self.lock:
                self.status["state"] = "paused"
                self.status["last_error"] = "GDN Uplink paused by server (superIngest=false); queue kept."
            return

        # Live map polling & streaming (Entries 5 & 22)
        # Ask whose key this is before anything of the commander goes out
        if self.key_without_commander(key) or (
            self.live_fid and not self.check_key_owner(key, self.live_fid, self.live_cmdr)
        ):
            return
        self._tick_live(key)

        if self._thread is None:
            self._send_next(key)  # no sender thread: one request per tick
            self._tick_status(key)
        # Old journals and the backlog go beside the new lines
        if now >= self.next_try and self.auth_fp != hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]:
            self._tick_import(key)

    # ---- senders ------------------------------------------------------------------
    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="gdn-uplink", daemon=True)
            self._thread.start()
            logger.info("Enhanced ingest: instant sending started")

    def _run(self) -> None:
        last_tick = 0.0
        while not self._stop.is_set():
            if self._wake.wait(0.2):
                self._stop.wait(BATCH_DELAY_S)
                self._wake.clear()
            try:
                if time.time() - last_tick >= 1.0:
                    last_tick = time.time()
                    self.tick()
                self._resolve_waiting()
                self._dispatch()
                self._tick_status(self._has_key())
            except Exception as exc:
                logger.warning("Enhanced ingest sender error: %s", exc)

    def _dispatch(self) -> None:
        """Start a request for every commander who has lines, within the rate limits."""
        now = time.time()
        with self.lock:
            key = self._has_key()
            if (not key or not self._feature_enabled() or now < self.next_try or self.key_without_commander(key)
                    or not self.health.get("superIngest", True)
                    or self.auth_fp == hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]):
                return
            for fid, queued in list(self.queues.items()):
                if (fid in self.ignored or fid in self._busy or now - self._last_send.get(fid, 0.0) < SEND_GAP_S
                        or self.blocked.get(fid, 0) > now or not any("_wait" not in x for x in queued)):
                    continue
                self._busy.add(fid)
                self._last_send[fid] = now
                threading.Thread(target=self._send_thread, args=(key, fid), daemon=True).start()

    def _send_thread(self, key: str, fid: str) -> None:
        try:
            self._send_next(key, fid)
        except Exception as exc:
            logger.warning("Enhanced ingest send error for %s: %s", fid, exc)
        finally:
            with self.lock:
                self._busy.discard(fid)

    def _send_next(self, key: str, only: str = "") -> None:
        """Send one request of queued lines: for commander `only`, or for the first one who has any."""
        now = time.time()
        with self.lock:
            if now < self.next_try or self.auth_fp == hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]:
                return
            candidates = [f for f, q_ in self.queues.items()
                          if q_ and f not in self.ignored and self.blocked.get(f, 0) <= now
                          and (not only or f == only)]
            if not SEND_COMMANDER_HEADERS:
                own = self._own_cmdr()
                if not own:
                    self.status["state"] = "set your commander"
                    self.status["last_error"] = (
                        "GDN Uplink: enter the commander that owns your Atlas key in "
                        "Setup; events are held until then."
                    )
                    return
                candidates = [f for f in candidates if self.cmdr_by_fid.get(f, "").strip().lower() == own]

        # Each commander's queue is taken on its own: one who shares nothing does not hold up the others
        fid = cmdr = ""
        batch: List[Dict[str, Any]] = []
        eligible: List[Dict[str, Any]] = []
        for cand in candidates:
            cand_cmdr = self.cmdr_by_fid.get(cand, "")
            allowed = self._refresh_consent(key, cand, cand_cmdr)
            if allowed is None:
                if self.blocked.get(cand, 0) > now:
                    continue
                return
            if not allowed:
                # Section 3: empty classes -> send nothing, keep queue
                with self.lock:
                    self.status["state"] = "paused"
                    self.status["last_error"] = SHARING_OFF_MESSAGE
                continue
            with self.lock:
                eligible = [e for e in self.queues.get(cand, [])
                            if "_wait" not in e and (e.get("class") == "reserve" or e.get("class") in allowed)]
            if eligible:
                fid, cmdr = cand, cand_cmdr
                break

        if not fid:
            if not candidates and not only:
                self.status["state"] = "idle"
            return

        with self.lock:
            max_bytes = int(self.health.get("maxBytes") or DEFAULT_MAX_BYTES)
            total_b = 32
            # New lines always go first; a backlog fills the rest of the request
            eligible = sorted(eligible, key=lambda x: now - x.get("ts", 0) > FRESH_S)
            for item in eligible[: self._line_limit("live", fid)]:
                enc_len = len(json.dumps(_wire(item), separators=(",", ":")).encode("utf-8")) + 1
                if batch and total_b + enc_len > max_bytes:
                    break
                batch.append(item)
                total_b += enc_len
            if not batch:
                return
            body = json.dumps({"events": [_wire(e) for e in batch]}, separators=(",", ":")).encode("utf-8")

        try:
            status, text, hdrs = self._call(INGEST_URL, key, body, fid, cmdr)
            rid = (hdrs.get("X-Request-Id") if hdrs else None) or "-"
            try:
                res = json.loads(text or "{}")
            except Exception:
                res = {}
            self._log_not_taken("ingest", rid, res)
            logger.info(
                "Enhanced ingest POST -> HTTP %d X-Request-Id=%s sent=%d accepted=%s new=%s dropped=%s",
                status,
                rid,
                len(batch),
                res.get("accepted"),
                res.get("new"),
                res.get("dropped"),
            )
            with self.lock:
                self._accepted("live", fid, len(batch))
                self._remove(self.queues, fid, batch)
                if fid in self.queues:
                    self.queues[fid] = self.queues.pop(fid)  # round robin between commanders
                self.status.update(state="ok", last_error="")
                self.status["sent"] += len(batch)
                self.backoff = 0.0
                # Entry: measure from the line's own time to the 200
                delays = [time.time() - x["ts"] for x in batch if now - x.get("ts", 0) <= FRESH_S]
                if delays:
                    self.status["delay_s"] = round(max(delays), 1)
                    logger.info("Enhanced ingest: %d new line(s) arrived %.1fs after they were written",
                                len(delays), max(delays))
                if len(eligible) > len(batch):
                    self._wake.set()
        except urllib.error.HTTPError as exc:
            rid = (exc.headers.get("X-Request-Id") if exc.headers else None) or "-"
            code = exc.code
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", "ignore").strip()
            except Exception:
                pass
            with self.lock:
                if code in (400, 413):
                    logger.warning("Enhanced ingest HTTP %d X-Request-Id=%s: %s", code, rid, err_body[:200])
                    if self._narrow("live", fid, batch, code):
                        self._remove(self.queues, fid, batch)
                        self.status["last_error"] = f"GDN Uplink HTTP {code}: one line was refused and dropped"
                    self._wake.set()
                    self.next_try = time.time() + 2.0
                elif code == 401:
                    self._on_401(key, rid)
                elif code == 403:
                    is_not_linked = "notLinked" in err_body
                    self.consent_by_fid.pop(fid, None)
                    if is_not_linked:
                        self.blocked[fid] = time.time() + 600.0
                        self.not_linked.add(fid)
                        self.status.update(
                            state="held",
                            last_error=self._not_linked_message(),
                        )
                    else:
                        self.status.update(state="held", last_error="")  # consent is asked again
                    logger.warning("Enhanced ingest: HTTP 403 X-Request-Id=%s - holding", rid)
                elif code in (429, 503):
                    wait = _retry_after(exc.headers) or 60.0
                    self.next_try = time.time() + wait
                    logger.warning("Enhanced ingest: HTTP %d X-Request-Id=%s - waiting %ds", code, rid, int(wait))
                else:
                    self._backoff(f"HTTP {code} X-Request-Id={rid}")
            try:
                exc.close()
            except Exception:
                pass
        except Exception as exc:
            with self.lock:
                self._backoff(str(exc))

    def _backoff(self, why: str) -> None:
        self.backoff = 60.0 if self.backoff <= 0 else min(600.0, self.backoff * 2.0)
        self.next_try = time.time() + self.backoff
        self.status["last_error"] = f"GDN Uplink upload failed, retrying in {int(self.backoff)}s"
        logger.warning("Enhanced ingest: %s - batch kept, retry in %ds", why, int(self.backoff))

    def get_status(self) -> Dict[str, Any]:
        with self.lock:
            self._partition_and_bound()
            return dict(self.status)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=3.0)
        with self.lock:
            self._save()
