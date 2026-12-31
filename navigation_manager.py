"""Navigation Manager for EDLogistics — Colonization & Neutron Route Plotters."""

from __future__ import annotations

import csv
import io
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
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("EDLogisticsWebView2.Navigation")

ANANKE_API_BASE = "https://ananke.projectgaltea.org"
SCOOPABLE_CLASSES = {"O", "B", "A", "F", "G", "K", "M"}


def _dist_3d(a: Optional[List[float]], b: Optional[List[float]]) -> Optional[float]:
    if not a or not b or len(a) < 3 or len(b) < 3:
        return None
    try:
        dx = float(a[0]) - float(b[0])
        dy = float(a[1]) - float(b[1])
        dz = float(a[2]) - float(b[2])
        return math.sqrt(dx * dx + dy * dy + dz * dz)
    except (TypeError, ValueError):
        return None


def _strip_system_prefix(body_name: str, system_name: str) -> str:
    b = str(body_name or "").strip()
    s = str(system_name or "").strip()
    if not b:
        return ""
    if s and b.lower().startswith(s.lower()):
        rem = b[len(s):].strip()
        return rem if rem else "Primary Star"
    return b


def _is_scoopable_star(star_class: str) -> bool:
    sc = str(star_class or "").strip().upper()
    if not sc:
        return False
    return sc[0] in SCOOPABLE_CLASSES


def _is_neutron_star(star_class: str) -> bool:
    sc = str(star_class or "").strip().upper()
    return sc == "N" or "NEUTRON" in sc


class NavigationManager:
    """Thread-safe manager for Colonization chains, Neutron routes, and CMDR telemetry."""

    def __init__(self, data_dir: str, on_low_fuel: Optional[Callable[[str, float], None]] = None):
        self.data_dir = str(data_dir)
        self.lock = threading.RLock()
        self.state_file = os.path.join(self.data_dir, "navigation_state.json")
        self.bodies_file = os.path.join(self.data_dir, "navigation_bodies_cache.json")
        self.on_low_fuel = on_low_fuel

        self.chains: Dict[str, Dict[str, Any]] = {}
        self.active_chain_id: str = ""
        self.scouted_systems: set = set()
        self.bodies_cache: Dict[str, List[Dict[str, Any]]] = {}

        # Neutron state
        self.neutron_route: List[Dict[str, Any]] = []
        self.neutron_next_idx: int = 0
        self.neutron_detour_paused: bool = False
        self.neutron_detour_system: str = ""
        self.neutron_auto_copy: bool = False
        self.active_cmdr: str = ""
        self.cmdr_telemetry: Dict[str, Dict[str, Any]] = {}
        self._low_fuel_latched: Dict[str, bool] = {}
        self._plot_cancel_flag: bool = False
        self._cmdr_file_stats: Dict[Tuple[str, str], Tuple[int, int]] = {}

        self._load_state()
        self._load_bodies_cache()

    def _load_state(self) -> None:
        with self.lock:
            if os.path.isfile(self.state_file):
                try:
                    with open(self.state_file, "r", encoding="utf-8") as f:
                        data = json.load(f) or {}
                    self.chains = dict(data.get("chains") or {})
                    self.active_chain_id = str(data.get("active_chain_id") or "")
                    self.neutron_route = list(data.get("neutron_route") or [])
                    self.neutron_next_idx = int(data.get("neutron_next_idx") or 0)
                    self.neutron_auto_copy = bool(data.get("neutron_auto_copy", False))
                    self.active_cmdr = str(data.get("active_cmdr") or "")
                    self.scouted_systems = {
                        str(s).strip().lower()
                        for s in (data.get("scouted_systems") or [])
                        if str(s).strip()
                    }
                except Exception as exc:
                    logger.warning("Failed loading navigation_state.json: %s", exc)
            if not self.chains:
                cid = "default"
                self.chains[cid] = {"id": cid, "name": "Default Chain", "systems": []}
                self.active_chain_id = cid
            elif self.active_chain_id not in self.chains:
                self.active_chain_id = next(iter(self.chains.keys()))

    def _save_state(self) -> None:
        with self.lock:
            try:
                os.makedirs(self.data_dir, exist_ok=True)
                payload = {
                    "chains": self.chains,
                    "active_chain_id": self.active_chain_id,
                    "neutron_route": self.neutron_route,
                    "neutron_next_idx": self.neutron_next_idx,
                    "neutron_auto_copy": self.neutron_auto_copy,
                    "active_cmdr": self.active_cmdr,
                    "scouted_systems": sorted(self.scouted_systems),
                }
                with open(self.state_file, "w", encoding="utf-8") as f:
                    json.dump(payload, f, indent=2)
            except Exception as exc:
                logger.warning("Failed saving navigation_state.json: %s", exc)

    def _load_bodies_cache(self) -> None:
        with self.lock:
            if os.path.isfile(self.bodies_file):
                try:
                    with open(self.bodies_file, "r", encoding="utf-8") as f:
                        data = json.load(f) or {}
                    if isinstance(data, dict):
                        self.bodies_cache = data
                except Exception as exc:
                    logger.warning("Failed loading navigation_bodies_cache.json: %s", exc)

    def _save_bodies_cache(self) -> None:
        with self.lock:
            try:
                os.makedirs(self.data_dir, exist_ok=True)
                with open(self.bodies_file, "w", encoding="utf-8") as f:
                    json.dump(self.bodies_cache, f)
            except Exception as exc:
                logger.warning("Failed saving navigation_bodies_cache.json: %s", exc)

    # ------------------------------------------------------------------
    # 500 LY Anchor Calculation
    # ------------------------------------------------------------------
    @staticmethod
    def recalc_500ly_anchors(systems: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not systems:
            return systems
        has_any_coords = any(s.get("coords") and len(s["coords"]) >= 3 for s in systems)
        if not has_any_coords:
            return systems
        for s in systems:
            s["ly500"] = False
        n = len(systems)
        anchor_idx = 0
        systems[0]["ly500"] = True
        while anchor_idx < n - 1:
            anchor_pos = systems[anchor_idx].get("coords")
            if not anchor_pos or len(anchor_pos) < 3:
                anchor_idx += 1
                continue
            furthest_idx = None
            for j in range(anchor_idx + 1, n):
                pos_j = systems[j].get("coords")
                if not pos_j or len(pos_j) < 3:
                    continue
                d = _dist_3d(anchor_pos, pos_j)
                if d is not None and d <= 500.0:
                    furthest_idx = j
            if furthest_idx is None:
                # Next system is >500 LY away or missing coords; advance cleanly without infinite loop
                anchor_idx += 1
                systems[anchor_idx]["ly500"] = True
            else:
                systems[furthest_idx]["ly500"] = True
                anchor_idx = furthest_idx
        return systems

    # ------------------------------------------------------------------
    # Colonization Chain Management
    # ------------------------------------------------------------------
    def get_state(self) -> Dict[str, Any]:
        with self.lock:
            chain = self.chains.get(self.active_chain_id) or {"id": "", "name": "", "systems": []}
            systems = chain.get("systems") or []
            for s in systems:
                s_low = str(s.get("name") or "").strip().lower()
                if s_low and s_low in self.scouted_systems:
                    s["scouted"] = True
            total = len(systems)
            scouted = sum(1 for s in systems if s.get("scouted"))
            rem_dist = 0.0
            prev_pos = None
            for s in systems:
                pos = s.get("coords")
                if prev_pos and pos:
                    d = _dist_3d(prev_pos, pos)
                    if d is not None and not s.get("scouted"):
                        rem_dist += d
                if pos:
                    prev_pos = pos
            active_key = self._resolve_cmdr_key(self.active_cmdr)
            current_systems: List[str] = []
            if active_key and active_key in self.cmdr_telemetry:
                sys_a = str(self.cmdr_telemetry[active_key].get("system") or "").strip()
                if sys_a:
                    current_systems.append(sys_a)
            for tel in self.cmdr_telemetry.values():
                sys_t = str((tel or {}).get("system") or "").strip()
                if sys_t and sys_t not in current_systems:
                    current_systems.append(sys_t)
            active_sys_lower = {
                str(s.get("name") or "").strip().lower()
                for s in systems
                if str(s.get("name") or "").strip()
            }
            filtered_bodies = {
                k: v
                for k, v in self.bodies_cache.items()
                if str(k or "").strip().lower() in active_sys_lower
            }
            return {
                "chains": [{"id": cid, "name": c.get("name", cid), "count": len(c.get("systems") or [])} for cid, c in self.chains.items()],
                "active_chain_id": self.active_chain_id,
                "active_chain": chain,
                "current_systems": current_systems,
                "progress": {
                    "total": total,
                    "scouted": scouted,
                    "remaining": max(0, total - scouted),
                    "remaining_ly": round(rem_dist, 1),
                },
                "bodies_cache": filtered_bodies,
                "neutron": {
                    "route": self.neutron_route,
                    "next_idx": self.neutron_next_idx,
                    "detour_paused": self.neutron_detour_paused,
                    "detour_system": self.neutron_detour_system,
                    "auto_copy": self.neutron_auto_copy,
                    "active_cmdr": active_key or self.active_cmdr,
                    "cmdrs": sorted(self.cmdr_telemetry.keys()),
                    "telemetry": {
                        k: v
                        for k, v in (self.cmdr_telemetry.get(active_key) or {}).items()
                        if k != "last_loadout"
                    },
                },
            }

    def create_chain(self, name: str) -> Dict[str, Any]:
        clean = str(name or "").strip() or f"Chain {len(self.chains) + 1}"
        cid = f"chain_{int(time.time() * 1000)}"
        with self.lock:
            self.chains[cid] = {"id": cid, "name": clean, "systems": []}
            self.active_chain_id = cid
            self._save_state()
        return self.get_state()

    def rename_chain(self, chain_id: str, new_name: str) -> Dict[str, Any]:
        clean = str(new_name or "").strip()
        with self.lock:
            if chain_id in self.chains and clean:
                self.chains[chain_id]["name"] = clean
                self._save_state()
        return self.get_state()

    def delete_chain(self, chain_id: str) -> Dict[str, Any]:
        with self.lock:
            if chain_id in self.chains and len(self.chains) > 1:
                del self.chains[chain_id]
                if self.active_chain_id == chain_id:
                    self.active_chain_id = next(iter(self.chains.keys()))
                self._save_state()
        return self.get_state()

    def select_chain(self, chain_id: str) -> Dict[str, Any]:
        with self.lock:
            if chain_id in self.chains:
                self.active_chain_id = chain_id
                self._save_state()
        return self.get_state()

    def _find_cached_body(self, sys_name: str, body_name: str) -> Optional[Dict[str, Any]]:
        sys_low = str(sys_name or "").strip().lower()
        body_low = str(body_name or "").strip().lower()
        if not sys_low or not body_low:
            return None
        for k_sys, b_list in self.bodies_cache.items():
            if str(k_sys or "").strip().lower() == sys_low:
                for b in (b_list or []):
                    if str(b.get("name") or "").strip().lower() == body_low:
                        return b
                break
        return None

    def update_system_row(self, idx: int, fields: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            chain = self.chains.get(self.active_chain_id)
            if chain and 0 <= idx < len(chain.get("systems") or []):
                row = chain["systems"][idx]
                for k in ("scouted", "primary_body", "star_primary", "notes", "hub", "ly500"):
                    if k in fields:
                        row[k] = fields[k]
                # Auto-update Star Primary and distance_ls from Primary Port Body selection
                if "primary_body" in fields:
                    pb = str(fields["primary_body"] or "").strip()
                    pb_low = pb.lower()
                    matched = self._find_cached_body(str(row.get("name") or ""), pb)
                    if "star_primary" not in fields:
                        matched_star = bool(matched.get("is_primary_star")) if matched else False
                        if not matched_star and pb_low and (pb_low in ("primary star", "a") or pb_low.endswith(" a")):
                            matched_star = True
                        row["star_primary"] = matched_star
                    row["primary_body_ls"] = matched.get("distance_ls") if matched else None
                self._save_state()
        return self.get_state()

    def _set_chain_systems(self, raw_systems: List[Dict[str, Any]]) -> Dict[str, Any]:
        systems = []
        prev_pos = None
        for i, item in enumerate(raw_systems):
            name = str(item.get("system") or item.get("name") or "").strip()
            if not name:
                continue
            coords = item.get("coords")
            leg_ly = None
            if prev_pos and coords:
                d = _dist_3d(prev_pos, coords)
                if d is not None:
                    leg_ly = round(d, 2)
            if coords:
                prev_pos = coords
            systems.append({
                "index": i + 1,
                "name": name,
                "coords": coords,
                "star_class": str(item.get("star_class") or ""),
                "leg_ly": leg_ly,
                "scouted": bool(item.get("scouted", False)) or (name.lower() in self.scouted_systems),
                "primary_body": str(item.get("primary_body") or ""),
                "star_primary": bool(item.get("star_primary", False)),
                "notes": str(item.get("notes") or ""),
                "hub": bool(item.get("hub", False)),
                "ly500": bool(item.get("ly500", False)),
            })
        self.recalc_500ly_anchors(systems)
        with self.lock:
            chain = self.chains.setdefault(self.active_chain_id, {"id": self.active_chain_id, "name": "Default Chain", "systems": []})
            chain["systems"] = systems
            self._save_state()
        return self.get_state()

    def import_colonization_text_or_url(self, raw_text: str) -> Dict[str, Any]:
        txt = str(raw_text or "").strip()
        if not txt:
            return {"ok": False, "error": "Paste an Atlas URL, JSON, or system list."}
        parsed: List[Dict[str, Any]] = []
        if txt.startswith("{") or txt.startswith("["):
            try:
                obj = json.loads(txt)
                arr = obj.get("route") if isinstance(obj, dict) else obj
                if isinstance(arr, list):
                    for it in arr:
                        if isinstance(it, str):
                            parsed.append({"name": it})
                        elif isinstance(it, dict):
                            coords = it.get("coords") or it.get("StarPos")
                            if isinstance(coords, dict):
                                coords = [coords.get("x"), coords.get("y"), coords.get("z")]
                            parsed.append({
                                "name": it.get("system") or it.get("StarSystem") or it.get("name") or "",
                                "coords": coords,
                                "star_class": it.get("StarClass") or "",
                            })
            except Exception as exc:
                return {"ok": False, "error": f"Invalid JSON: {exc}"}
        elif "http://" in txt or "https://" in txt:
            u = urllib.parse.urlparse(txt)
            qs = urllib.parse.parse_qs(u.query)
            if "systems" in qs:
                for s in qs["systems"][0].split(","):
                    if s.strip():
                        parsed.append({"name": s.strip()})
            elif "source" in qs and "destination" in qs:
                return {"ok": False, "error": "URL contains source/destination; use Plot with Ananke instead."}
        if not parsed:
            for line in txt.splitlines():
                s = line.strip()
                if s:
                    parsed.append({"name": s})
        if not parsed:
            return {"ok": False, "error": "No systems found."}
        state = self._set_chain_systems(parsed)
        return {"ok": True, "state": state}

    def _load_latest_navroute_entries(self, journal_dirs: List[str]) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
        best_path = None
        best_mtime = -1.0
        for d in (journal_dirs or []):
            p = os.path.join(d, "NavRoute.json")
            if os.path.isfile(p):
                mt = os.path.getmtime(p)
                if mt > best_mtime:
                    best_mtime = mt
                    best_path = p
        if not best_path:
            return None, "No NavRoute.json found in configured journal directories."
        try:
            with open(best_path, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
            route = data.get("Route") or []
            if not route:
                return None, "NavRoute.json is empty."
            parsed = [
                {
                    "name": r.get("StarSystem") or "",
                    "coords": r.get("StarPos"),
                    "star_class": r.get("StarClass") or "",
                }
                for r in route if isinstance(r, dict) and r.get("StarSystem")
            ]
            if not parsed:
                return None, "NavRoute.json has no systems."
            return parsed, None
        except Exception as exc:
            return None, f"Failed reading NavRoute.json: {exc}"

    def import_latest_navroute(self, journal_dirs: List[str]) -> Dict[str, Any]:
        parsed, err = self._load_latest_navroute_entries(journal_dirs)
        if err:
            return {"ok": False, "error": err}
        state = self._set_chain_systems(parsed or [])
        return {"ok": True, "state": state, "count": len(parsed or [])}

    def reroute_from_navroute(self, idx: int, journal_dirs: List[str]) -> Dict[str, Any]:
        """Keep systems before idx and replace systems[idx:] with the latest NavRoute.json route."""
        with self.lock:
            chain = self.chains.get(self.active_chain_id) or {}
            systems = list(chain.get("systems") or [])
        if idx <= 0 or idx >= len(systems):
            return {"ok": False, "error": "Select a system after the starting system to re-route."}
        parsed, err = self._load_latest_navroute_entries(journal_dirs)
        if err:
            return {"ok": False, "error": err}
        parsed = parsed or []
        prefix = [dict(s) for s in systems[:idx]]
        anchor_name = str(prefix[-1].get("name") or "").strip()
        anchor_low = anchor_name.lower()
        skip_name = str(systems[idx].get("name") or "").strip()

        # If NavRoute.json includes the anchor system, slice after it; otherwise strip any leading prefix systems.
        start_pos = 0
        for k, entry in enumerate(parsed):
            if str(entry.get("name") or "").strip().lower() == anchor_low:
                start_pos = k + 1
                break
        else:
            prefix_low = {str(s.get("name") or "").strip().lower() for s in prefix}
            while start_pos < len(parsed) and str(parsed[start_pos].get("name") or "").strip().lower() in prefix_low:
                start_pos += 1

        tail_raw = parsed[start_pos:]
        if not tail_raw:
            return {"ok": False, "error": "NavRoute.json has no new systems after the current prefix."}

        existing_by_low = {
            str(s.get("name") or "").strip().lower(): s
            for s in systems
            if str(s.get("name") or "").strip()
        }
        tail = []
        for entry in tail_raw:
            h_name = str(entry.get("name") or "").strip()
            prev_meta = existing_by_low.get(h_name.lower()) or {}
            tail.append({
                "name": h_name,
                "coords": entry.get("coords"),
                "star_class": entry.get("star_class") or prev_meta.get("star_class") or "",
                "scouted": bool(prev_meta.get("scouted", False)),
                "primary_body": str(prev_meta.get("primary_body") or ""),
                "primary_body_ls": prev_meta.get("primary_body_ls"),
                "star_primary": bool(prev_meta.get("star_primary", False)),
                "notes": str(prev_meta.get("notes") or ""),
                "hub": bool(prev_meta.get("hub", False)),
                "ly500": bool(prev_meta.get("ly500", False)),
            })

        combined = prefix + tail
        state = self._set_chain_systems(combined)
        logger.info("Re-routed from %s (replacing %s) using NavRoute.json: %d new hop(s), %d total", anchor_name, skip_name, len(tail), len(combined))
        return {"ok": True, "state": state, "skipped": skip_name, "count": len(tail), "totalJumps": len(combined)}

    def export_colonization_csv(self) -> str:
        with self.lock:
            chain = self.chains.get(self.active_chain_id) or {}
            systems = chain.get("systems") or []
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["Scouted", "Colonized", "System Name", "Notes", "Hub", "500LY", "Star Primary"])
        for s in systems:
            body = str(s.get("primary_body") or "").strip()
            notes = str(s.get("notes") or "").strip()
            dist_ls = s.get("primary_body_ls")
            if dist_ls is None and body:
                matched = self._find_cached_body(str(s.get("name") or ""), body)
                if matched:
                    dist_ls = matched.get("distance_ls")
            primary_str = ""
            if body:
                if dist_ls is not None:
                    try:
                        primary_str = f"{body} ({float(dist_ls):,.1f} LS)"
                    except (TypeError, ValueError):
                        primary_str = body
                else:
                    primary_str = body
            if primary_str and notes:
                combined_notes = f"{primary_str} | {notes}"
            elif primary_str:
                combined_notes = primary_str
            else:
                combined_notes = notes
            writer.writerow([
                "true" if s.get("scouted") else "false",
                "false",
                s.get("name") or "",
                combined_notes,
                "true" if s.get("hub") else "false",
                "true" if s.get("ly500") else "false",
                "true" if s.get("star_primary") else "false",
            ])
        return buf.getvalue()

    def import_colonization_csv(self, csv_text: str) -> Dict[str, Any]:
        """Import a colonization chain from CSV (round-trips export_colonization_csv and common system CSVs)."""
        raw = str(csv_text or "").lstrip("\ufeff")
        if not raw.strip():
            return {"ok": False, "error": "CSV file is empty."}
        reader = csv.reader(io.StringIO(raw))
        rows = [r for r in reader if any(str(c or "").strip() for c in r)]
        if not rows:
            return {"ok": False, "error": "No rows found in CSV."}

        def _parse_bool(val: Any) -> bool:
            return str(val or "").strip().lower() in ("true", "1", "yes", "y", "x")

        header_low = [str(c or "").strip().lower() for c in rows[0]]
        known_headers = {"system name", "system", "name", "starsystem", "scouted", "notes", "hub", "500ly", "500 ly", "star primary", "primary body", "body"}
        has_header = any(h in known_headers for h in header_low)
        data_rows = rows[1:] if has_header else rows

        col_idx: Dict[str, int] = {}
        if has_header:
            for i, h in enumerate(header_low):
                col_idx[h] = i

        def _get_col(row: List[str], *names: str, default: str = "") -> str:
            for nm in names:
                idx = col_idx.get(nm)
                if idx is not None and idx < len(row):
                    return str(row[idx] or "").strip()
            return default

        primary_re = re.compile(
            r"^(?:Primary:\s*(.+?)(?:\s*\(([0-9.,]+)\s*LS\))?|(.+?)\s*\(([0-9.,]+)\s*LS\))(?:\s*\|\s*(.*))?$",
            re.IGNORECASE,
        )
        parsed: List[Dict[str, Any]] = []
        for row in data_rows:
            if has_header:
                sys_name = _get_col(row, "system name", "system", "starsystem", "name")
            else:
                sys_name = str(row[0] or "").strip()
            if not sys_name:
                continue

            raw_notes = _get_col(row, "notes", "note") if has_header else ""
            primary_body = _get_col(row, "primary body", "body") if has_header else ""
            primary_body_ls: Optional[float] = None
            notes = raw_notes

            if raw_notes and not primary_body:
                m = primary_re.match(raw_notes)
                if m:
                    primary_body = str(m.group(1) or m.group(3) or "").strip()
                    ls_raw = m.group(2) or m.group(4)
                    if ls_raw:
                        try:
                            primary_body_ls = float(ls_raw.replace(",", ""))
                        except ValueError:
                            primary_body_ls = None
                    notes = str(m.group(5) or "").strip()

            leg_ly = None
            raw_leg = _get_col(row, "leg ly", "distance", "dist", "leg_ly") if has_header else ""
            if raw_leg:
                try:
                    leg_ly = float(raw_leg.replace(",", ""))
                except ValueError:
                    leg_ly = None

            scouted = _parse_bool(_get_col(row, "scouted")) if has_header else False
            hub = _parse_bool(_get_col(row, "hub")) if has_header else False
            ly500 = _parse_bool(_get_col(row, "500ly", "500 ly")) if has_header else False
            star_primary = _parse_bool(_get_col(row, "star primary", "star_primary")) if has_header else False

            parsed.append({
                "name": sys_name,
                "scouted": scouted,
                "primary_body": primary_body,
                "primary_body_ls": primary_body_ls,
                "notes": notes,
                "hub": hub,
                "ly500": ly500,
                "star_primary": star_primary,
                "leg_ly": leg_ly,
            })

        if not parsed:
            return {"ok": False, "error": "No valid system rows found in CSV."}

        with self.lock:
            if not self.active_chain_id or self.active_chain_id not in self.chains:
                cid = f"chain_{int(time.time() * 1000)}"
                self.chains[cid] = {"id": cid, "name": "Imported CSV", "systems": parsed}
                self.active_chain_id = cid
            else:
                self.chains[self.active_chain_id]["systems"] = parsed
            self._save_state()
        logger.info("Imported %d colonization system(s) from CSV into chain %s", len(parsed), self.active_chain_id)
        return {"ok": True, "count": len(parsed), "state": self.get_state()}

    # ------------------------------------------------------------------
    # Ananke API Plotters
    # ------------------------------------------------------------------
    def _ananke_headers(self, api_key: str) -> Dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "EDLogistics/2.5.1",
        }
        k = str(api_key or "").strip()
        if k:
            h["Authorization"] = f"Bearer {k}"
            h["X-Api-Key"] = k
        return h

    def cancel_plot(self) -> None:
        self._plot_cancel_flag = True

    def plot_colonization_ananke(self, source: str, destination: str, api_key: str = "") -> Dict[str, Any]:
        src = str(source or "").strip()
        dst = str(destination or "").strip()
        if not src or not dst:
            return {"ok": False, "error": "Source and Destination are required."}
        self._plot_cancel_flag = False
        url = f"{ANANKE_API_BASE}/api/route?source={urllib.parse.quote(src)}&destination={urllib.parse.quote(dst)}"
        req = urllib.request.Request(url, headers=self._ananke_headers(api_key), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=105) as resp:
                if self._plot_cancel_flag:
                    return {"ok": False, "error": "Plot cancelled."}
                data = json.loads(resp.read().decode("utf-8"))
            route = data.get("route") or []
            parsed = []
            for hop in route:
                coords = hop.get("coords")
                if isinstance(coords, dict):
                    coords = [coords.get("x"), coords.get("y"), coords.get("z")]
                parsed.append({"name": hop.get("system") or "", "coords": coords})
            state = self._set_chain_systems(parsed)
            return {"ok": True, "state": state, "totalJumps": data.get("totalJumps", len(parsed))}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:200]
            return {"ok": False, "error": f"Ananke HTTP {exc.code}: {body}"}
        except Exception as exc:
            return {"ok": False, "error": f"Ananke request failed: {exc}"}

    def plot_neutron_ananke(
        self,
        source: str,
        destination: str,
        jump_range: float,
        supercharge_type: str = "standard",
        primary_only: bool = False,
        api_key: str = "",
    ) -> Dict[str, Any]:
        src = str(source or "").strip()
        dst = str(destination or "").strip()
        if not src or not dst or float(jump_range or 0) <= 0:
            return {"ok": False, "error": "Source, Destination, and positive Jump Range are required."}
        self._plot_cancel_flag = False
        payload = {
            "source": src,
            "destination": dst,
            "range": float(jump_range),
            "supercharge_type": str(supercharge_type or "standard"),
            "primary_only": bool(primary_only),
        }
        req = urllib.request.Request(
            f"{ANANKE_API_BASE}/api/neutron-route",
            data=json.dumps(payload).encode("utf-8"),
            headers=self._ananke_headers(api_key),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=105) as resp:
                if self._plot_cancel_flag:
                    return {"ok": False, "error": "Plot cancelled."}
                data = json.loads(resp.read().decode("utf-8"))
            route = []
            for hop in (data.get("route") or []):
                route.append({
                    "system": hop.get("system") or "",
                    "jump_distance": hop.get("jump_distance"),
                    "distance_to_destination": hop.get("distance_to_destination"),
                    "is_neutron": bool(hop.get("is_neutron", False)),
                    "used_neutron_boost": bool(hop.get("used_neutron_boost", False)),
                    "scoopable": bool(hop.get("scoopable", False)),
                    "refuel": bool(hop.get("refuel", False)),
                    "star_class": "N" if hop.get("is_neutron") else ("Scoopable" if hop.get("scoopable") else ""),
                })
            with self.lock:
                self.neutron_route = route
                self.neutron_next_idx = 1 if len(route) > 1 else 0
                self.neutron_detour_paused = False
                self.neutron_detour_system = ""
                self._save_state()
            logger.info("Neutron route %s -> %s: %d hop(s)", src, dst, len(route))
            return {"ok": True, "state": self.get_state()}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:200]
            logger.warning("Neutron plot %s -> %s failed: HTTP %d %s", src, dst, exc.code, body)
            return {"ok": False, "error": f"Ananke HTTP {exc.code}: {body}"}
        except Exception as exc:
            logger.warning("Neutron plot %s -> %s failed: %s", src, dst, exc)
            return {"ok": False, "error": f"Ananke request failed: {exc}"}

    # ------------------------------------------------------------------
    # Neutron Route Helpers
    # ------------------------------------------------------------------
    def import_neutron_share_link_or_text(self, raw_text: str, api_key: str = "") -> Dict[str, Any]:
        """Import a Neutron route from an Ananke share URL, JSON payload, or newline-separated system list."""
        txt = str(raw_text or "").strip()
        if not txt:
            return {"ok": False, "error": "Clipboard is empty."}
        if txt.startswith("http://") or txt.startswith("https://"):
            u = urllib.parse.urlparse(txt)
            params: Dict[str, List[str]] = {}
            for part in (u.query, u.fragment.lstrip("?")):
                if not part:
                    continue
                for k, v in urllib.parse.parse_qs(part).items():
                    params.setdefault(k, []).extend(v)
            raw_route = (params.get("route") or params.get("systems") or [""])[0].strip()
            if raw_route:
                if raw_route.startswith("[") or raw_route.startswith("{"):
                    return self.import_neutron_text_or_url(raw_route)
                try:
                    import base64
                    padded = raw_route + "=" * (-len(raw_route) % 4)
                    decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="ignore").strip()
                    if decoded.startswith("[") or decoded.startswith("{"):
                        return self.import_neutron_text_or_url(decoded)
                except Exception:
                    pass
                systems_list = [s.strip() for s in raw_route.replace("\n", ",").split(",") if s.strip()]
                if systems_list:
                    return self.import_neutron_text_or_url("\n".join(systems_list))
            src = (params.get("source") or params.get("src") or [""])[0].strip()
            dst = (params.get("destination") or params.get("dst") or [""])[0].strip()
            if src and dst:
                raw_rng = (params.get("range") or params.get("jump_range") or ["65"])[0]
                try:
                    rng = float(raw_rng)
                except (TypeError, ValueError):
                    rng = 65.0
                sc = (params.get("supercharge_type") or params.get("supercharge") or params.get("boost") or ["standard"])[0].strip() or "standard"
                po_raw = (params.get("primary_only") or params.get("primaryOnly") or ["false"])[0].strip().lower()
                po = po_raw in ("1", "true", "yes")
                res = self.plot_neutron_ananke(src, dst, rng, sc, po, api_key=api_key)
                if res.get("ok"):
                    res["params"] = {
                        "source": src,
                        "destination": dst,
                        "range": rng,
                        "supercharge_type": sc,
                        "primary_only": po,
                    }
                return res
            if "projectgaltea.org" in (u.netloc or "").lower() and "/route/" in (u.path or "").lower():
                try:
                    req = urllib.request.Request(
                        txt,
                        headers={"User-Agent": "EDLogistics/2.5.1", "Accept": "text/html,application/json"},
                        method="GET",
                    )
                    with urllib.request.urlopen(req, timeout=20) as resp:
                        body = resp.read().decode("utf-8", errors="replace")
                    m = re.search(r"sharedRoute\s*:\s*\{", body)
                    if not m:
                        return {"ok": False, "error": "No sharedRoute data found on Atlas route page."}
                    brace_pos = body.find("{", m.start())
                    sr_obj, _ = json.JSONDecoder().raw_decode(body, brace_pos)
                    sr_data = sr_obj.get("data") if isinstance(sr_obj, dict) and isinstance(sr_obj.get("data"), dict) else sr_obj
                    if not isinstance(sr_data, dict) or not (sr_data.get("route")):
                        return {"ok": False, "error": "Shared route page contained no route hops."}
                    res = self.import_neutron_text_or_url(json.dumps(sr_data))
                    if res.get("ok"):
                        res["params"] = {
                            "source": str(sr_data.get("source") or "").strip(),
                            "destination": str(sr_data.get("destination") or "").strip(),
                            "range": sr_data.get("_range") or sr_data.get("range") or "",
                            "supercharge_type": str(sr_data.get("_supercharge_type") or sr_data.get("supercharge_type") or "").strip(),
                            "primary_only": bool(sr_data.get("primary_only", False)),
                        }
                    return res
                except Exception as exc:
                    return {"ok": False, "error": f"Failed loading Atlas route link: {exc}"}
            if "ananke" in (u.netloc or "").lower() and u.path.startswith("/api/"):
                try:
                    req = urllib.request.Request(txt, headers=self._ananke_headers(api_key), method="GET")
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        body = resp.read().decode("utf-8", errors="replace")
                    return self.import_neutron_text_or_url(body)
                except Exception as exc:
                    return {"ok": False, "error": f"Failed fetching Ananke link: {exc}"}
            return {"ok": False, "error": "Unrecognized Ananke route share link."}
        return self.import_neutron_text_or_url(txt)

    def import_neutron_text_or_url(self, raw_text: str) -> Dict[str, Any]:
        txt = str(raw_text or "").strip()
        if not txt:
            return {"ok": False, "error": "Paste a JSON route or system list."}
        route = []
        if txt.startswith("{") or txt.startswith("["):
            try:
                obj = json.loads(txt)
                arr = obj.get("route") if isinstance(obj, dict) else obj
                if isinstance(arr, list):
                    for hop in arr:
                        if isinstance(hop, str):
                            route.append({"system": hop})
                        elif isinstance(hop, dict):
                            route.append({
                                "system": hop.get("system") or hop.get("StarSystem") or hop.get("name") or "",
                                "jump_distance": hop.get("jump_distance"),
                                "distance_to_destination": hop.get("distance_to_destination"),
                                "is_neutron": bool(hop.get("is_neutron", False)),
                                "used_neutron_boost": bool(hop.get("used_neutron_boost", False)),
                                "scoopable": bool(hop.get("scoopable", False)),
                                "refuel": bool(hop.get("refuel", False)),
                                "star_class": hop.get("StarClass") or ("N" if hop.get("is_neutron") else ""),
                            })
            except Exception as exc:
                return {"ok": False, "error": f"Invalid JSON: {exc}"}
        if not route:
            for line in txt.splitlines():
                s = line.strip()
                if s:
                    route.append({"system": s})
        with self.lock:
            self.neutron_route = route
            self.neutron_next_idx = 1 if len(route) > 1 else 0
            self.neutron_detour_paused = False
            self.neutron_detour_system = ""
            self._save_state()
        return {"ok": True, "state": self.get_state()}

    def reverse_neutron_route(self) -> Dict[str, Any]:
        with self.lock:
            self.neutron_route.reverse()
            self.neutron_next_idx = 1 if len(self.neutron_route) > 1 else 0
            self.neutron_detour_paused = False
            self.neutron_detour_system = ""
            self._save_state()
        return self.get_state()

    def clear_neutron_route(self) -> Dict[str, Any]:
        with self.lock:
            self.neutron_route = []
            self.neutron_next_idx = 0
            self.neutron_detour_paused = False
            self.neutron_detour_system = ""
            self._save_state()
        logger.info("Cleared Neutron route")
        return self.get_state()

    def set_neutron_next_idx(self, idx: int) -> Dict[str, Any]:
        with self.lock:
            if 0 <= idx < len(self.neutron_route):
                self.neutron_next_idx = idx
                self.neutron_detour_paused = False
                self.neutron_detour_system = ""
                self._save_state()
        return self.get_state()

    def set_neutron_auto_copy(self, enabled: bool) -> Dict[str, Any]:
        with self.lock:
            self.neutron_auto_copy = bool(enabled)
            self._save_state()
        return self.get_state()

    def _resolve_cmdr_key(self, cmdr: str) -> str:
        """Return existing cmdr_telemetry key matching cmdr case-insensitively, or cleaned cmdr."""
        clean = str(cmdr or "").strip()
        if not clean:
            return ""
        if clean in self.cmdr_telemetry:
            return clean
        low = clean.lower()
        for existing in self.cmdr_telemetry.keys():
            if existing.lower() == low:
                return existing
        return clean

    def set_active_cmdr(self, cmdr: str) -> Dict[str, Any]:
        with self.lock:
            self.active_cmdr = self._resolve_cmdr_key(cmdr)
            self._save_state()
        return self.get_state()

    # ------------------------------------------------------------------
    # Journal & Companion File Ingestion
    # ------------------------------------------------------------------
    def on_journal_event(self, ev: Dict[str, Any], cmdr_name: str = "", journal_dir: str = "", is_live: bool = False) -> Optional[str]:
        """Process a journal event. Returns next system name to copy if auto-copy triggered."""
        if not isinstance(ev, dict):
            return None
        ev_name = ev.get("event")
        raw_cmdr = str(cmdr_name or ev.get("Commander") or "").strip()
        copy_target = None

        with self.lock:
            cmdr = self._resolve_cmdr_key(raw_cmdr)
            if cmdr:
                tel = self.cmdr_telemetry.setdefault(cmdr, {
                    "cmdr": cmdr,
                    "journal_dir": journal_dir,
                    "fuel_main": 0.0,
                    "fuel_cap": 0.0,
                    "fuel_pct": 100.0,
                    "fsd_health": 1.0,
                    "jump_range": 0.0,
                    "system": "",
                    "system_ts": "",
                })
                if journal_dir:
                    tel["journal_dir"] = journal_dir
                if not self.active_cmdr:
                    self.active_cmdr = cmdr

            if ev_name == "Scan":
                sys_name = str(ev.get("StarSystem") or "").strip()
                body_name = str(ev.get("BodyName") or "").strip()
                if sys_name and body_name:
                    short = _strip_system_prefix(body_name, sys_name)
                    raw_dist = ev.get("DistanceFromArrivalLS")
                    dist_ls: Optional[float] = None
                    if raw_dist is not None:
                        try:
                            dist_ls = round(float(raw_dist), 1)
                        except (TypeError, ValueError):
                            dist_ls = None
                    is_primary_star = (ev.get("BodyID") == 0 or (dist_ls is not None and dist_ls == 0.0))
                    lst = self.bodies_cache.setdefault(sys_name, [])
                    existing = next((b for b in lst if b.get("name") == short), None)
                    cache_dirty = False
                    if existing is None:
                        lst.append({
                            "name": short,
                            "is_primary_star": is_primary_star,
                            "distance_ls": dist_ls,
                        })
                        cache_dirty = True
                    elif dist_ls is not None and existing.get("distance_ls") != dist_ls:
                        existing["distance_ls"] = dist_ls
                        cache_dirty = True
                    if dist_ls is not None:
                        sys_low = sys_name.lower()
                        short_low = short.lower()
                        state_dirty = False
                        for ch in self.chains.values():
                            for row in (ch.get("systems") or []):
                                if (
                                    str(row.get("name") or "").strip().lower() == sys_low
                                    and str(row.get("primary_body") or "").strip().lower() == short_low
                                    and row.get("primary_body_ls") != dist_ls
                                ):
                                    row["primary_body_ls"] = dist_ls
                                    state_dirty = True
                        if state_dirty and is_live:
                            self._save_state()
                    if cache_dirty and is_live:
                        self._save_bodies_cache()

            elif ev_name in ("FSSAllBodiesFound", "FSSDiscoveryScan"):
                sys_name = str(ev.get("SystemName") or "").strip()
                done = (ev_name == "FSSAllBodiesFound") or (float(ev.get("Progress") or 0.0) >= 1.0)
                if sys_name and done:
                    sys_low = sys_name.lower()
                    added_scouted = sys_low not in self.scouted_systems
                    self.scouted_systems.add(sys_low)
                    changed = added_scouted
                    for ch in self.chains.values():
                        for row in (ch.get("systems") or []):
                            if str(row.get("name") or "").strip().lower() == sys_low and not row.get("scouted"):
                                row["scouted"] = True
                                changed = True
                    if changed and is_live:
                        self._save_state()

            elif ev_name in ("LoadGame", "Loadout") and cmdr:
                tel = self.cmdr_telemetry[cmdr]
                fc = ev.get("FuelCapacity")
                if isinstance(fc, dict) and fc.get("Main"):
                    tel["fuel_cap"] = float(fc["Main"])
                if ev.get("FuelLevel") is not None:
                    tel["fuel_main"] = float(ev["FuelLevel"])
                self._recalc_fuel_pct(cmdr, tel, trigger_chime=is_live)
                if ev_name == "Loadout":
                    tel["last_loadout"] = ev
                    jr = self._compute_current_jump_range(
                        ev,
                        fuel_main=tel.get("fuel_main"),
                        fuel_res=tel.get("fuel_res"),
                        cargo_tons=tel.get("cargo_tons", 0.0),
                    )
                    if jr > 0:
                        tel["jump_range"] = jr
                    for mod in (ev.get("Modules") or []):
                        item = str(mod.get("Item") or "").lower()
                        if item.startswith("int_hyperdrive"):
                            tel["fsd_health"] = float(mod.get("Health", 1.0))
                            break

            elif ev_name == "FuelScoop" and cmdr:
                tel = self.cmdr_telemetry[cmdr]
                if ev.get("Total") is not None:
                    tel["fuel_main"] = float(ev["Total"])
                    self._recalc_fuel_pct(cmdr, tel, trigger_chime=is_live)

            elif ev_name == "RefuelAll" and cmdr:
                tel = self.cmdr_telemetry[cmdr]
                cap = float(tel.get("fuel_cap") or 0.0)
                if cap > 0:
                    tel["fuel_main"] = cap
                    self._recalc_fuel_pct(cmdr, tel, trigger_chime=is_live)

            elif ev_name == "StartJump" and is_live and cmdr and self.active_cmdr and cmdr.lower() == self.active_cmdr.lower():
                if ev.get("JumpType") == "Hyperspace" and self.neutron_auto_copy and self.neutron_route:
                    jump_dest = str(ev.get("StarSystem") or "").strip().lower()
                    copy_idx = self.neutron_next_idx
                    if jump_dest:
                        for i, hop in enumerate(self.neutron_route):
                            if str(hop.get("system") or "").strip().lower() == jump_dest:
                                copy_idx = i + 1
                                break
                    if 0 <= copy_idx < len(self.neutron_route):
                        copy_target = self.neutron_route[copy_idx].get("system")

            elif ev_name in ("FSDJump", "Location", "CarrierJump", "Docked") and cmdr:
                sys_name = str(ev.get("StarSystem") or "").strip()
                ev_ts = str(ev.get("timestamp") or "").strip()
                tel = self.cmdr_telemetry[cmdr]
                if sys_name:
                    prev_sys = str(tel.get("system") or "").strip()
                    prev_ts = str(tel.get("system_ts") or "").strip()
                    should_update_sys = (
                        is_live
                        or not prev_sys
                        or not prev_ts
                        or (ev_ts and ev_ts >= prev_ts)
                    )
                    if should_update_sys:
                        tel["system"] = sys_name
                        if ev_ts:
                            tel["system_ts"] = ev_ts
                        if sys_name != prev_sys:
                            logger.debug(
                                "CMDR %s system updated (%s, live=%s): %s -> %s",
                                cmdr,
                                ev_name,
                                is_live,
                                prev_sys or "<none>",
                                sys_name,
                            )
                if ev.get("FuelLevel") is not None:
                    tel["fuel_main"] = float(ev["FuelLevel"])
                    self._recalc_fuel_pct(cmdr, tel, trigger_chime=is_live)
                if is_live and ev_name in ("FSDJump", "Location", "CarrierJump") and self.active_cmdr and cmdr.lower() == self.active_cmdr.lower() and sys_name and self.neutron_route:
                    matched_idx = None
                    for i, hop in enumerate(self.neutron_route):
                        if str(hop.get("system") or "").strip().lower() == sys_name.lower():
                            matched_idx = i
                            break
                    if matched_idx is not None:
                        self.neutron_next_idx = min(matched_idx + 1, len(self.neutron_route))
                        self.neutron_detour_paused = False
                        self.neutron_detour_system = ""
                    elif self.neutron_next_idx < len(self.neutron_route):
                        self.neutron_detour_paused = True
                        self.neutron_detour_system = sys_name
                    self._save_state()

        return copy_target

    def _recalc_fuel_pct(self, cmdr: str, tel: Dict[str, Any], trigger_chime: bool = True) -> None:
        cap = float(tel.get("fuel_cap") or 0.0)
        f_main = float(tel.get("fuel_main") or 0.0)
        if cap <= 0:
            return
        pct = max(0.0, min(100.0, (f_main / cap) * 100.0))
        tel["fuel_pct"] = round(pct, 1)
        if pct < 25.0:
            if trigger_chime and not self._low_fuel_latched.get(cmdr, False):
                self._low_fuel_latched[cmdr] = True
                if self.on_low_fuel:
                    self.on_low_fuel(cmdr, pct)
        else:
            self._low_fuel_latched[cmdr] = False

    @staticmethod
    def _compute_current_jump_range(
        loadout_ev: Dict[str, Any],
        fuel_main: Optional[float] = None,
        fuel_res: Optional[float] = None,
        cargo_tons: float = 0.0,
    ) -> float:
        """Compute current jump range from a Loadout event, current fuel (main + reserve), and current cargo tonnage."""
        if not isinstance(loadout_ev, dict):
            return 0.0
        try:
            max_jr = float(loadout_ev.get("MaxJumpRange") or 0.0)
        except (TypeError, ValueError):
            return 0.0
        if max_jr <= 0:
            return 0.0
        try:
            unladen = float(loadout_ev.get("UnladenMass") or 0.0)
            fc = loadout_ev.get("FuelCapacity") or {}
            cap_main = float(fc.get("Main") or 0.0) if isinstance(fc, dict) else 0.0
            cap_res = float(fc.get("Reserve") or 0.0) if isinstance(fc, dict) else 0.0
        except (TypeError, ValueError):
            return round(max_jr, 2)
        if unladen <= 0 or cap_main <= 0:
            return round(max_jr, 2)

        booster_ly = 0.0
        booster_map = {"1": 4.0, "2": 6.0, "3": 7.75, "4": 9.25, "5": 10.5}
        max_fuel_per_jump = 0.0
        fsd_default_fuel = {"2": 0.9, "3": 1.8, "4": 3.0, "5": 5.0, "6": 8.0, "7": 12.8, "8": 20.0}
        fsd_power = 2.0
        fsd_power_map = {"2": 2.0, "3": 2.15, "4": 2.3, "5": 2.45, "6": 2.6, "7": 2.75, "8": 2.9}

        for mod in (loadout_ev.get("Modules") or []):
            item = str((mod or {}).get("Item") or "").lower()
            if item.startswith("int_guardianfsdbooster_size"):
                sz = item.replace("int_guardianfsdbooster_size", "")[:1]
                booster_ly = booster_map.get(sz, 0.0)
            elif item.startswith("int_hyperdrive"):
                m_sz = re.search(r"_size(\d)", item)
                if m_sz:
                    sz = m_sz.group(1)
                    fsd_power = fsd_power_map.get(sz, 2.45)
                    if max_fuel_per_jump <= 0:
                        max_fuel_per_jump = fsd_default_fuel.get(sz, 5.0)
                eng = (mod or {}).get("Engineering") or {}
                for mf in (eng.get("Modifiers") or []):
                    if str((mf or {}).get("Label") or "") == "MaxFuelPerJump" and mf.get("Value") is not None:
                        try:
                            max_fuel_per_jump = float(mf["Value"])
                        except (TypeError, ValueError):
                            pass

        if max_fuel_per_jump <= 0:
            max_fuel_per_jump = min(cap_main, 5.0)

        f_main = cap_main if (fuel_main is None or float(fuel_main) <= 0) else float(fuel_main)
        f_res = cap_res if (fuel_res is None) else max(0.0, float(fuel_res))
        c_cur = max(0.0, float(cargo_tons or 0.0))

        # In Elite Dangerous, Loadout.MaxJumpRange is calculated at UnladenMass + MaxFuelPerJump (0 cargo).
        base_mass = unladen + max_fuel_per_jump
        cur_mass = unladen + f_main + f_res + c_cur
        if cur_mass <= 0:
            return round(max_jr, 2)
        fuel_factor = 1.0
        if f_main < max_fuel_per_jump and f_main > 0:
            fuel_factor = (f_main / max_fuel_per_jump) ** (1.0 / max(1.0, fsd_power))
        base_range = max(0.0, max_jr - booster_ly)
        cur_jr = base_range * (base_mass / cur_mass) * fuel_factor + booster_ly
        return round(max(0.0, cur_jr), 2)

    def refresh_active_cmdr_jump_range(self) -> Dict[str, Any]:
        """Re-read the active CMDR's newest Loadout event, Cargo.json, and Status.json to get current jump range."""
        self.poll_active_cmdr_files()
        with self.lock:
            cmdr = self._resolve_cmdr_key(self.active_cmdr)
            tel = self.cmdr_telemetry.get(cmdr) if cmdr else None
            jdir = tel.get("journal_dir") if tel else None
        if not cmdr or not jdir or not os.path.isdir(jdir):
            return {"ok": False, "error": "No active CMDR journal directory found."}

        cargo_t = 0.0
        cargo_path = os.path.join(jdir, "Cargo.json")
        if os.path.isfile(cargo_path):
            try:
                with open(cargo_path, "r", encoding="utf-8") as f:
                    c_data = json.load(f) or {}
                cargo_t = float(c_data.get("Count") or 0.0)
            except Exception:
                pass

        latest_loadout = None
        ship_name = ""
        try:
            logs = sorted(
                [fn for fn in os.listdir(jdir) if fn.startswith("Journal.") and fn.endswith(".log")],
                key=lambda fn: os.path.getmtime(os.path.join(jdir, fn)),
                reverse=True,
            )
            for fname in logs[:10]:
                fpath = os.path.join(jdir, fname)
                file_cmdr = ""
                file_loadout = None
                with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        if '"Commander"' not in line and '"LoadGame"' not in line and '"Loadout"' not in line:
                            continue
                        try:
                            ev = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        en = ev.get("event")
                        if en == "Commander" and ev.get("Name"):
                            file_cmdr = str(ev.get("Name") or "").strip()
                        elif en == "LoadGame" and ev.get("Commander"):
                            file_cmdr = str(ev.get("Commander") or "").strip()
                        elif en == "Loadout":
                            file_loadout = ev
                if file_loadout is not None and (not file_cmdr or file_cmdr.lower() == cmdr.lower()):
                    latest_loadout = file_loadout
                    ship_name = str(file_loadout.get("ShipName") or file_loadout.get("Ship") or "").strip()
                    break
        except Exception as exc:
            logger.warning("Failed reading latest Loadout for %s in %s: %s", cmdr, jdir, exc)

        with self.lock:
            tel = self.cmdr_telemetry.get(cmdr) or {}
            if latest_loadout is not None:
                tel["last_loadout"] = latest_loadout
                fc = latest_loadout.get("FuelCapacity")
                if isinstance(fc, dict) and fc.get("Main"):
                    tel["fuel_cap"] = float(fc["Main"])
            tel["cargo_tons"] = cargo_t
            lo = tel.get("last_loadout")
            jr = self._compute_current_jump_range(lo, fuel_main=tel.get("fuel_main"), fuel_res=tel.get("fuel_res"), cargo_tons=cargo_t) if lo else float(tel.get("jump_range") or 0.0)
            if jr > 0:
                tel["jump_range"] = jr
        logger.info(
            "Refreshed ship range for %s (ship=%s, cargo=%.1ft, fuel=%.1ft): %.2f LY",
            cmdr,
            ship_name or "unknown",
            cargo_t,
            float(tel.get("fuel_main") or 0.0),
            jr,
        )
        return {"ok": jr > 0, "jump_range": jr, "ship": ship_name, "cargo": cargo_t, "state": self.get_state()}

    def poll_active_cmdr_files(self) -> None:
        """Read Status.json, Cargo.json, and ModulesInfo.json for the active CMDR."""
        with self.lock:
            cmdr = self._resolve_cmdr_key(self.active_cmdr)
            tel = self.cmdr_telemetry.get(cmdr) if cmdr else None
            jdir = tel.get("journal_dir") if tel else None
        if not jdir or not os.path.isdir(jdir):
            return

        cargo_t = None
        cargo_changed = False
        cargo_path = os.path.join(jdir, "Cargo.json")
        try:
            st_cargo = os.stat(cargo_path)
            cargo_sig = (st_cargo.st_mtime_ns, st_cargo.st_size)
        except OSError:
            cargo_sig = None
        with self.lock:
            prev_cargo_sig = self._cmdr_file_stats.get((cmdr, cargo_path))
        if cargo_sig is not None and prev_cargo_sig != cargo_sig:
            try:
                with open(cargo_path, "r", encoding="utf-8") as f:
                    c_data = json.load(f) or {}
                if c_data.get("Count") is not None:
                    cargo_t = float(c_data.get("Count") or 0.0)
                with self.lock:
                    self._cmdr_file_stats[(cmdr, cargo_path)] = cargo_sig
                cargo_changed = True
            except Exception:
                pass

        status_changed = False
        f_main = None
        f_res = None
        status_path = os.path.join(jdir, "Status.json")
        try:
            st_status = os.stat(status_path)
            status_sig = (st_status.st_mtime_ns, st_status.st_size)
        except OSError:
            status_sig = None
        with self.lock:
            prev_status_sig = self._cmdr_file_stats.get((cmdr, status_path))
        if status_sig is not None and prev_status_sig != status_sig:
            try:
                with open(status_path, "r", encoding="utf-8") as f:
                    st = json.load(f) or {}
                fuel = st.get("Fuel")
                if isinstance(fuel, dict) and fuel.get("FuelMain") is not None:
                    f_main = float(fuel.get("FuelMain"))
                    f_res = float(fuel.get("FuelReservoir")) if fuel.get("FuelReservoir") is not None else None
                    status_changed = True
                with self.lock:
                    self._cmdr_file_stats[(cmdr, status_path)] = status_sig
            except Exception:
                pass

        if cargo_changed or status_changed:
            with self.lock:
                if cmdr in self.cmdr_telemetry:
                    tel = self.cmdr_telemetry[cmdr]
                    if status_changed and f_main is not None:
                        tel["fuel_main"] = f_main
                        if f_res is not None:
                            tel["fuel_res"] = f_res
                    if cargo_t is not None:
                        tel["cargo_tons"] = cargo_t
                    if status_changed and f_main is not None:
                        self._recalc_fuel_pct(cmdr, tel, trigger_chime=True)
                    if tel.get("last_loadout") and tel.get("fuel_main") is not None:
                        jr = self._compute_current_jump_range(
                            tel["last_loadout"],
                            fuel_main=float(tel["fuel_main"]),
                            fuel_res=tel.get("fuel_res"),
                            cargo_tons=tel.get("cargo_tons", 0.0),
                        )
                        if jr > 0:
                            tel["jump_range"] = jr

        mods_path = os.path.join(jdir, "ModulesInfo.json")
        try:
            st_mods = os.stat(mods_path)
            mods_sig = (st_mods.st_mtime_ns, st_mods.st_size)
        except OSError:
            mods_sig = None
        with self.lock:
            prev_mods_sig = self._cmdr_file_stats.get((cmdr, mods_path))
        if mods_sig is not None and prev_mods_sig != mods_sig:
            try:
                with open(mods_path, "r", encoding="utf-8") as f:
                    mi = json.load(f) or {}
                for mod in (mi.get("Modules") or []):
                    item = str(mod.get("Item") or "").lower()
                    if item.startswith("int_hyperdrive"):
                        with self.lock:
                            if cmdr in self.cmdr_telemetry:
                                self.cmdr_telemetry[cmdr]["fsd_health"] = float(mod.get("Health", 1.0))
                        break
                with self.lock:
                    self._cmdr_file_stats[(cmdr, mods_path)] = mods_sig
            except Exception:
                pass
