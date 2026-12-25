"""What EDLogistics knows that the game does not write, shaped for the GDR (spec entries 15, 16, 23).

Only the commander's own choices are turned into entries. Nothing is estimated, and fields that are
not known are left out. No ``share`` field is set, so only the commander sees them.
"""

from __future__ import annotations

import glob
import json
import os
import re
from typing import Any, Dict, List, Optional

MAX_BODY_ID = 1023


def _body(value: Any) -> Optional[int]:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def body_id(value: Any) -> Optional[int]:
    """A game BodyID, or None for anything that cannot be one."""
    number = _body(value)
    return number if number is not None and number <= MAX_BODY_ID else None


def plan_entry(plan: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The load planner's builds, in their order, as one build plan of the system."""
    sites: List[Dict[str, Any]] = []
    for build in plan.get("builds") or []:
        kind = str(build.get("build_type_display") or build.get("build_type") or "").strip()
        name = str(build.get("build_name") or "").strip()
        if not (kind or name):
            continue
        site: Dict[str, Any] = {"order": len(sites) + 1}
        if kind:
            site["kind"] = kind
        if name and name != "Unnamed Build":
            site["name"] = name
        if not (site.get("kind") or site.get("name")):
            continue
        if body_id(build.get("body_num")) is not None:
            site["bodyId"] = body_id(build.get("body_num"))
        sites.append(site)
    if not sites or not plan.get("system_address"):
        return None
    return {
        "id": f"edl-plan-{int(plan['system_address'])}",
        "name": f"EDLogistics plan {plan.get('system_name') or ''}".strip(),
        "sites": sites,
    }


def mission_targets(missions: List[Dict[str, Any]]) -> Dict[tuple, List[Dict[str, Any]]]:
    """What each carrier linked to a loading mission should have on board, grouped by system."""
    totals: Dict[tuple, Dict[str, int]] = {}
    for mission in missions or []:
        market = _body(mission.get("linked_market_id"))
        address = _body(mission.get("system_address"))
        name = str(mission.get("system_name") or "").strip()
        if mission.get("status") == "deployed" or not market or not address or not name:
            continue
        items = totals.setdefault((address, name, market), {})
        for commodity, amount in (mission.get("commodities") or {}).items():
            if int(amount or 0) > 0:
                items[commodity] = items.get(commodity, 0) + int(amount)
    out: Dict[tuple, List[Dict[str, Any]]] = {}
    for (address, name, market), items in sorted(totals.items()):
        if items:
            out.setdefault((address, name), []).append({
                "kind": "carrier_target", "marketId": market,
                "items": [{"name": n, "count": c} for n, c in sorted(items.items())],
            })
    return out


def facility_entry(build_type_name: str, build_name: str, market_id: Any, body_num: Any,
                   site_id: str = "") -> Optional[Dict[str, Any]]:
    """A construction site the commander has just registered from the app."""
    market = _body(market_id)
    entry: Dict[str, Any] = {"id": str(site_id or (f"edl-m{market}" if market else "")), "state": "building"}
    if build_type_name:
        entry["kind"] = str(build_type_name)
    if build_name:
        entry["name"] = str(build_name)
    if market:
        entry["marketId"] = market
    if body_id(body_num) is not None:
        entry["bodyId"] = body_id(body_num)
    if not entry["id"] or not any(k in entry for k in ("bodyId", "marketId", "name", "kind")):
        return None
    return entry


def slot_count(value: Any) -> Optional[int]:
    """A slot count typed by the commander: 0 to 40, or None for "not looked at"."""
    text = str(value if value is not None else "").strip()
    if not text.isdigit():
        return None
    number = int(text)
    return number if number <= 40 else None


def slot_entry(number: Any, record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Entry 15: slots of one body as read in the game's system map."""
    body = body_id(number)
    counts = {k: record[k] for k in ("orbital", "ground") if record.get(k) is not None}
    if body is None or not counts or not record.get("timestamp"):
        return None
    return {"bodyId": body, **counts, "seen": "map", "timestamp": record["timestamp"]}


# ---- real body numbers ---------------------------------------------------------
# Raven Colonial numbers a body it has no game number for from a range of its own. The game's
# BodyID is never above MAX_BODY_ID, so such a body has to be found again by its name.

def _same_body(found: Any, wanted: str, system_name: str) -> bool:
    a = " ".join(str(found or "").split()).lower()
    b = " ".join(str(wanted or "").split()).lower()
    system = " ".join(str(system_name or "").split()).lower()
    if not a or not b:
        return False
    return a == b or a == f"{system} {b}" or b == f"{system} {a}"


def body_id_in_rows(data: Any, name: str, system_name: str) -> Optional[int]:
    """Look through a GDR body list, whatever its wrapping, for the body of that name."""
    if isinstance(data, list):
        for item in data:
            hit = body_id_in_rows(item, name, system_name)
            if hit is not None:
                return hit
    elif isinstance(data, dict):
        if "bodyId" in data and _same_body(data.get("name") or data.get("bodyName"), name, system_name):
            return body_id(data["bodyId"])
        for value in data.values():
            if isinstance(value, (list, dict)):
                hit = body_id_in_rows(value, name, system_name)
                if hit is not None:
                    return hit
    return None


def body_id_in_journals(folders: List[str], address: int, name: str, system_name: str) -> Optional[int]:
    """Find BodyID from the commander's own journal lines about that system, newest first."""
    marker = str(int(address))
    paths = [p for folder in folders for p in glob.glob(os.path.join(folder, "Journal.*.log"))]
    for path in sorted(paths, key=os.path.getmtime, reverse=True):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as handle:
                for line in handle:
                    if marker not in line or '"BodyID"' not in line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if str(ev.get("SystemAddress")) != marker:
                        continue
                    found = str(ev.get("BodyName") or ev.get("Body") or "")
                    if _same_body(found, name, system_name):
                        return body_id(ev.get("BodyID"))
                    # A belt is never scanned itself: its clusters name it as their parent "Ring"
                    belt = re.sub(r"\s+Cluster\s+\d+$", "", found)
                    parents = ev.get("Parents") or [{}]
                    if belt != found and "Ring" in parents[0] and _same_body(belt, name, system_name):
                        return body_id(parents[0]["Ring"])
        except OSError:
            continue
    return None
