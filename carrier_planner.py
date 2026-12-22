"""Carrier Load Mission Planner & Raven Colonial Build-Type Cost Helpers."""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import sys
from typing import Any

logger = logging.getLogger("EDLogisticsWebView2.CarrierPlanner")

_COSTS_CACHE: dict[str, dict[str, Any]] | None = None
_COSTS_NORM_CACHE: dict[str, dict[str, Any]] | None = None


def _resolve_costs_path() -> str:
    """Resolve path to bundled colonization_costs2.json in source or PyInstaller build."""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, "data", "colonization_costs2.json"))
    here = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(here, "data", "colonization_costs2.json"))
    candidates.append(os.path.join(os.getcwd(), "data", "colonization_costs2.json"))
    for p in candidates:
        if os.path.isfile(p):
            return p
    return candidates[0]


def _norm_key(val: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(val or "").lower())


def load_colony_costs() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Load and index Raven Colonial colonization_costs2.json."""
    global _COSTS_CACHE, _COSTS_NORM_CACHE
    if _COSTS_CACHE is not None and _COSTS_NORM_CACHE is not None:
        return _COSTS_CACHE, _COSTS_NORM_CACHE

    exact_map: dict[str, dict[str, Any]] = {}
    norm_map: dict[str, dict[str, Any]] = {}
    path = _resolve_costs_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, list):
            raw = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            bt = str(entry.get("buildType") or "").strip().lower()
            if bt:
                exact_map.setdefault(bt, entry)
                norm_map.setdefault(_norm_key(bt), entry)
            for field in ("displayName", "displayName2"):
                dv = str(entry.get(field) or "").strip().lower()
                if dv:
                    exact_map.setdefault(dv, entry)
                    norm_map.setdefault(_norm_key(dv), entry)
            for lay in (entry.get("layouts") or []):
                lv = str(lay or "").strip().lower()
                if lv:
                    exact_map.setdefault(lv, entry)
                    norm_map.setdefault(_norm_key(lv), entry)
        logger.info("Loaded %d build-type cost definitions from %s", len(raw), path)
    except Exception as exc:
        logger.warning("Failed to load colonization_costs2.json from %s: %s", path, exc)

    _COSTS_CACHE = exact_map
    _COSTS_NORM_CACHE = norm_map
    return exact_map, norm_map


def get_build_type_commodities(build_type: str) -> tuple[dict[str, int], str, int]:
    """Return (commodities_dict, display_name, total_tons) for a Raven Colonial buildType."""
    bt_raw = str(build_type or "").strip()
    if not bt_raw:
        return {}, "", 0
    exact_map, norm_map = load_colony_costs()
    entry = exact_map.get(bt_raw.lower()) or norm_map.get(_norm_key(bt_raw))
    if not entry:
        logger.debug("No colonization cost match for buildType=%r", bt_raw)
        return {}, bt_raw, 0
    raw_cargo = entry.get("cargo") or {}
    cargo: dict[str, int] = {}
    for k, v in raw_cargo.items():
        ck = str(k or "").strip().lower()
        try:
            qty = int(v or 0)
        except (TypeError, ValueError):
            qty = 0
        if ck and qty > 0:
            cargo[ck] = qty
    disp = str(entry.get("displayName") or entry.get("buildType") or bt_raw).strip()
    total = sum(cargo.values())
    return cargo, disp, total


def normalize_body_label(body_name: str, system_name: str = "") -> str:
    """Strip leading system name from a body name when present (e.g., 'Sys C 7 d' -> 'C 7 d')."""
    b = str(body_name or "").strip()
    s = str(system_name or "").strip()
    if not b:
        return ""
    if s and b.lower().startswith(s.lower() + " "):
        trimmed = b[len(s):].strip()
        if trimmed:
            return trimmed
    return b


def bodies_match(carrier_body: str, target_body: str, system_name: str = "") -> bool:
    """Return True if carrier_body matches target_body (case-insensitive, stripping system prefix)."""
    cb = normalize_body_label(carrier_body, system_name).lower()
    tb = normalize_body_label(target_body, system_name).lower()
    if not tb or tb in ("unknown", "star", "primary"):
        return bool(cb) or not tb
    if not cb:
        return False
    if cb == tb:
        return True
    return cb.endswith(" " + tb) or tb.endswith(" " + cb)


def format_mission_name(system_name: str, slot_num: int, body_name: str = "") -> str:
    """Build standard naming convention: '<System Name> Carrier 01 <Body xxx>'."""
    sys_clean = str(system_name or "").strip() or "System"
    slot_label = f"Carrier {int(slot_num):02d}"
    body_clean = normalize_body_label(body_name, sys_clean)
    if body_clean and body_clean.lower() not in ("unknown", "none"):
        return f"{sys_clean} {slot_label} Body {body_clean}"
    return f"{sys_clean} {slot_label}"


def _build_body_key(b: dict[str, Any]) -> str:
    bnum = b.get("body_num")
    bname = str(b.get("body_name") or "").strip().lower()
    if bnum is not None:
        try:
            bn = int(bnum)
            if bn >= 0:
                return f"num:{bn}"
        except (TypeError, ValueError):
            pass
    return f"name:{bname}" if bname else "unknown"


def _split_commodities_across_carriers(
    commodities: dict[str, int],
    carrier_slots: list[dict[str, Any]],
) -> list[dict[str, int]]:
    """Split one build's commodities across N carrier_slots.

    Prioritizes keeping whole commodities together where possible, and distributes
    smaller-quantity commodities evenly so the count of distinct commodities is
    roughly equal across the assigned carriers.
    """
    n = len(carrier_slots)
    if n == 0:
        return []
    allocs: list[dict[str, int]] = [{} for _ in range(n)]
    rem_caps: list[int] = [max(0, int(c.get("max_capacity") or 0)) for c in carrier_slots]

    sorted_items = sorted(
        [(k, int(v)) for k, v in commodities.items() if int(v or 0) > 0],
        key=lambda kv: (-kv[1], kv[0]),
    )

    for comm_key, qty in sorted_items:
        # Try to place the entire commodity on a single carrier.
        # Among carriers that can hold the whole qty, choose the one with the
        # fewest distinct commodities so commodity variety stays balanced.
        fitting_indices = [i for i in range(n) if rem_caps[i] >= qty]
        if fitting_indices:
            best_i = min(fitting_indices, key=lambda i: (len(allocs[i]), -rem_caps[i], i))
            allocs[best_i][comm_key] = allocs[best_i].get(comm_key, 0) + qty
            rem_caps[best_i] -= qty
            continue

        # Commodity exceeds any single carrier's remaining capacity -> split across carriers
        # starting with the carrier that has the largest remaining capacity.
        left = qty
        order = sorted(range(n), key=lambda i: (-rem_caps[i], len(allocs[i]), i))
        for i in order:
            if left <= 0:
                break
            take = min(left, rem_caps[i])
            if take <= 0:
                continue
            allocs[i][comm_key] = allocs[i].get(comm_key, 0) + take
            rem_caps[i] -= take
            left -= take

        # Overflow fallback if total carrier capacity < build total tons
        if left > 0:
            best_i = min(range(n), key=lambda i: (len(allocs[i]), i))
            allocs[best_i][comm_key] = allocs[best_i].get(comm_key, 0) + left
            rem_caps[best_i] -= left

    return allocs


def _merge_build_commodities(builds: list[dict[str, Any]]) -> dict[str, int]:
    merged: dict[str, int] = {}
    for b in builds:
        for k, v in (b.get("commodities") or {}).items():
            qty = int(v or 0)
            if qty > 0:
                merged[k] = merged.get(k, 0) + qty
    return merged


def plan_carrier_loads(
    system_name: str,
    builds: list[dict[str, Any]],
    carriers: list[dict[str, Any]],
) -> dict[str, Any]:
    """Auto-plan carrier loading missions following the 4 priority rules:
    1. Multiple Builds, 1 Carrier (same body, fits completely).
    2. 1 Build, 1 Carrier (larger builds that fit in 1 carrier).
    3. 1 Build, Multiple Carriers (very large builds; prefer Squadron FCs first).
    4. Never combine builds from different bodies onto 1 carrier.
    """
    clean_builds: list[dict[str, Any]] = []
    for b in builds:
        if not isinstance(b, dict):
            continue
        comms = {
            str(k).strip().lower(): int(v or 0)
            for k, v in (b.get("commodities") or {}).items()
            if int(v or 0) > 0
        }
        total_tons = sum(comms.values())
        if total_tons <= 0:
            continue
        b_copy = dict(b)
        b_copy["commodities"] = comms
        b_copy["total_tons"] = total_tons
        b_copy["body_key"] = _build_body_key(b_copy)
        clean_builds.append(b_copy)

    pool: list[dict[str, Any]] = []
    for c in carriers:
        if not isinstance(c, dict):
            continue
        cap = max(0, int(c.get("max_capacity") or 0))
        if cap <= 0:
            continue
        pool.append({
            "callsign": str(c.get("callsign") or "").strip().upper(),
            "name": str(c.get("name") or c.get("callsign") or "").strip(),
            "is_squadron": bool(c.get("is_squadron", False)),
            "max_capacity": cap,
            "market_id": c.get("market_id"),
        })

    # Track available carriers by index
    available_indices = list(range(len(pool)))
    max_single_cap = max((c["max_capacity"] for c in pool), default=0)

    def _pop_best_single_carrier(needed_tons: int) -> dict[str, Any] | None:
        fitting = [i for i in available_indices if pool[i]["max_capacity"] >= needed_tons]
        if not fitting:
            return None
        # Prefer smallest fitting non-squadron carrier so Squadron FCs stay free for huge builds
        best_i = min(
            fitting,
            key=lambda i: (1 if pool[i]["is_squadron"] else 0, pool[i]["max_capacity"], i),
        )
        available_indices.remove(best_i)
        return pool[best_i]

    def _pop_multi_carriers(needed_tons: int) -> list[dict[str, Any]]:
        if not available_indices:
            return []
        # Rule 3: Prefer Squadron fleet carriers first, then largest capacity
        ranked = sorted(
            available_indices,
            key=lambda i: (0 if pool[i]["is_squadron"] else 1, -pool[i]["max_capacity"], i),
        )
        chosen_indices: list[int] = []
        acc = 0
        for idx in ranked:
            chosen_indices.append(idx)
            acc += pool[idx]["max_capacity"]
            if acc >= needed_tons:
                break
        for idx in chosen_indices:
            available_indices.remove(idx)
        return [pool[i] for i in chosen_indices]

    planned_slots: list[dict[str, Any]] = []
    unassigned_builds: list[dict[str, Any]] = []

    # Separate very large builds (exceed max single carrier capacity -> must use Rule 3)
    oversized_builds = [b for b in clean_builds if b["total_tons"] > max_single_cap]
    regular_builds = [b for b in clean_builds if b["total_tons"] <= max_single_cap]

    # Group regular builds by body_key (Rule 4: never mix bodies on 1 carrier)
    by_body: dict[str, list[dict[str, Any]]] = {}
    for b in regular_builds:
        by_body.setdefault(b["body_key"], []).append(b)

    # Sort bodies so bodies with multiple builds that can pack together run first (Rule 1)
    body_groups = sorted(
        by_body.values(),
        key=lambda grp: (-len(grp), -sum(x["total_tons"] for x in grp)),
    )

    remaining_single_builds: list[dict[str, Any]] = []
    for grp in body_groups:
        grp_sorted = sorted(grp, key=lambda x: (-x["total_tons"], str(x.get("build_name") or "")))
        if len(grp_sorted) >= 2:
            # First-fit decreasing bin packing within the same body
            bins: list[dict[str, Any]] = []
            for b in grp_sorted:
                placed = False
                for bn in bins:
                    if bn["tons"] + b["total_tons"] <= bn["cap"]:
                        bn["builds"].append(b)
                        bn["tons"] += b["total_tons"]
                        placed = True
                        break
                if not placed:
                    # Reserve a carrier that can fit at least b (preferring largest non-squadron or fitting cap)
                    # Try to pick a carrier that can hold b; if multiple builds remain, bigger non-squadron helps pack
                    fitting = [i for i in available_indices if pool[i]["max_capacity"] >= b["total_tons"]]
                    if fitting:
                        # Prefer non-squadron with largest capacity to maximize multi-build same-body packing (Rule 1)
                        best_i = min(
                            fitting,
                            key=lambda i: (1 if pool[i]["is_squadron"] else 0, -pool[i]["max_capacity"], i),
                        )
                        available_indices.remove(best_i)
                        c_obj = pool[best_i]
                        bins.append({
                            "carrier": c_obj,
                            "cap": c_obj["max_capacity"],
                            "tons": b["total_tons"],
                            "builds": [b],
                        })
                    else:
                        remaining_single_builds.append(b)
            for bn in bins:
                b_list = bn["builds"]
                merged = _merge_build_commodities(b_list)
                planned_slots.append({
                    "carrier": bn["carrier"],
                    "builds": b_list,
                    "commodities": merged,
                    "rule": "multi_build_same_body" if len(b_list) > 1 else "single_build_single_carrier",
                })
        else:
            remaining_single_builds.extend(grp_sorted)

    # Rule 2: 1 Build, 1 Carrier for remaining regular builds
    remaining_single_builds.sort(key=lambda x: (-x["total_tons"], str(x.get("build_name") or "")))
    needs_multi_carrier: list[dict[str, Any]] = []
    for b in remaining_single_builds:
        c_obj = _pop_best_single_carrier(b["total_tons"])
        if c_obj is not None:
            planned_slots.append({
                "carrier": c_obj,
                "builds": [b],
                "commodities": dict(b["commodities"]),
                "rule": "single_build_single_carrier",
            })
        else:
            needs_multi_carrier.append(b)

    # Rule 3: 1 Build, Multiple Carriers (oversized + any remaining that couldn't fit 1 carrier)
    for b in sorted(oversized_builds + needs_multi_carrier, key=lambda x: (-x["total_tons"], str(x.get("build_name") or ""))):
        chosen = _pop_multi_carriers(b["total_tons"])
        if not chosen:
            unassigned_builds.append(b)
            continue
        allocs = _split_commodities_across_carriers(b["commodities"], chosen)
        for c_obj, comm_map in zip(chosen, allocs):
            if not comm_map:
                continue
            planned_slots.append({
                "carrier": c_obj,
                "builds": [b],
                "commodities": comm_map,
                "rule": "single_build_multi_carrier",
            })

    # Finalize slot metadata, warnings, and naming convention
    final_slots: list[dict[str, Any]] = []
    for idx, sl in enumerate(planned_slots, start=1):
        c_obj = sl["carrier"]
        b_list = sl["builds"]
        comms = sl["commodities"]
        total_tons = sum(int(v or 0) for v in comms.values())
        body_keys = {_build_body_key(b) for b in b_list}
        body_names = []
        for b in b_list:
            bn = normalize_body_label(b.get("body_name") or "", system_name) or "Unknown"
            if bn not in body_names:
                body_names.append(bn)
        primary_body = body_names[0] if body_names else ""
        final_slots.append({
            "slot_num": idx,
            "slot_label": f"Carrier {idx:02d}",
            "mission_name": format_mission_name(system_name, idx, primary_body),
            "callsign": c_obj["callsign"],
            "carrier_name": c_obj["name"],
            "is_squadron": c_obj["is_squadron"],
            "max_capacity": c_obj["max_capacity"],
            "builds": [
                {
                    "site_id": b.get("site_id") or "",
                    "build_id": b.get("build_id") or "",
                    "build_name": b.get("build_name") or "",
                    "build_type": b.get("build_type") or "",
                    "body_num": b.get("body_num"),
                    "body_name": b.get("body_name") or "",
                    "total_tons": b.get("total_tons") or 0,
                    "commodities": b.get("commodities") or {},
                }
                for b in b_list
            ],
            "bodies": body_names,
            "multi_body_warning": len(body_keys) > 1,
            "over_capacity_warning": total_tons > c_obj["max_capacity"],
            "commodities": comms,
            "commodity_count": len(comms),
            "total_tons": total_tons,
            "rule": sl["rule"],
        })

    logger.info(
        "Planned %d carrier load mission(s) for %s (%d build(s), %d unassigned)",
        len(final_slots),
        system_name,
        len(clean_builds),
        len(unassigned_builds),
    )
    return {
        "system_name": system_name,
        "slots": final_slots,
        "unassigned_builds": unassigned_builds,
    }


def plan_virtual_carrier_loads(
    system_name: str,
    builds: list[dict[str, Any]],
    fc_capacity: int = 25000,
    sfc_capacity: int = 60000,
    max_build_gap: int = 5,
) -> dict[str, Any]:
    """Auto-plan fresh unassigned carrier manifests using FC and SFC default capacities.

    No specific user carriers are assigned here; manifests are created awaiting
    carrier assignment on the Dispatch tab.
    """
    fc_cap = max(1, int(fc_capacity or 25000))
    sfc_cap = max(fc_cap, int(sfc_capacity or 60000))
    max_gap = max(0, int(max_build_gap if max_build_gap is not None else 5))

    clean_builds: list[dict[str, Any]] = []
    for order_idx, b in enumerate(builds, start=1):
        if not isinstance(b, dict):
            continue
        comms = {
            str(k).strip().lower(): int(v or 0)
            for k, v in (b.get("commodities") or {}).items()
            if int(v or 0) > 0
        }
        total_tons = sum(comms.values())
        if total_tons <= 0:
            continue
        b_copy = dict(b)
        b_copy["commodities"] = comms
        b_copy["total_tons"] = total_tons
        b_copy["body_key"] = _build_body_key(b_copy)
        try:
            b_copy["build_num"] = int(b.get("build_num") or order_idx)
        except (TypeError, ValueError):
            b_copy["build_num"] = order_idx
        clean_builds.append(b_copy)

    planned_slots: list[dict[str, Any]] = []

    # Process builds in exact user/system build order while enforcing:
    # 1. Multiple Builds, 1 Carrier (same body, fits completely in 1 FC)
    # 2. 1 Build, 1 Carrier (FC if <= fc_cap, SFC if <= sfc_cap)
    # 3. 1 Build, Multiple Carriers (prefer SFC first)
    # 4. Never combine builds from different bodies onto 1 carrier
    for b in clean_builds:
        tons = b["total_tons"]
        b_body = b["body_key"]

        if tons <= fc_cap:
            # Rule 1: Try to pack into an existing FC slot on the SAME body within max_build_gap
            placed = False
            for sl in planned_slots:
                last_bnum = int(sl.get("last_build_num") or b["build_num"])
                gap = max(0, int(b["build_num"]) - last_bnum - 1)
                if (
                    sl["slot_type"] == "FC"
                    and sl.get("body_key") == b_body
                    and sl.get("tons", 0) + tons <= fc_cap
                    and gap <= max_gap
                ):
                    sl["builds"].append(b)
                    sl["tons"] += tons
                    sl["last_build_num"] = int(b["build_num"])
                    sl["commodities"] = _merge_build_commodities(sl["builds"])
                    sl["rule"] = "multi_build_same_body"
                    placed = True
                    break
            if not placed:
                planned_slots.append({
                    "slot_type": "FC",
                    "is_squadron": False,
                    "max_capacity": fc_cap,
                    "body_key": b_body,
                    "last_build_num": int(b["build_num"]),
                    "tons": tons,
                    "builds": [b],
                    "commodities": dict(b["commodities"]),
                    "rule": "single_build_single_carrier",
                })
        elif tons <= sfc_cap:
            planned_slots.append({
                "slot_type": "SFC",
                "is_squadron": True,
                "max_capacity": sfc_cap,
                "body_key": b_body,
                "tons": tons,
                "builds": [b],
                "commodities": dict(b["commodities"]),
                "rule": "single_build_single_carrier",
            })
        else:
            # Rule 3: Prefer Squadron fleet carriers first; use FC for final remainder if it fits
            virtual_carriers: list[dict[str, Any]] = []
            remaining = tons
            while remaining > 0:
                if remaining <= fc_cap:
                    virtual_carriers.append({"slot_type": "FC", "is_squadron": False, "max_capacity": fc_cap})
                    remaining -= fc_cap
                else:
                    virtual_carriers.append({"slot_type": "SFC", "is_squadron": True, "max_capacity": sfc_cap})
                    remaining -= sfc_cap

            allocs = _split_commodities_across_carriers(b["commodities"], virtual_carriers)
            for vc, comm_map in zip(virtual_carriers, allocs):
                if not comm_map:
                    continue
                planned_slots.append({
                    "slot_type": vc["slot_type"],
                    "is_squadron": vc["is_squadron"],
                    "max_capacity": vc["max_capacity"],
                    "body_key": b_body,
                    "tons": sum(comm_map.values()),
                    "builds": [b],
                    "commodities": comm_map,
                    "rule": "single_build_multi_carrier",
                })

    final_slots: list[dict[str, Any]] = []
    for idx, sl in enumerate(planned_slots, start=1):
        b_list = sl["builds"]
        comms = sl["commodities"]
        total_tons = sum(int(v or 0) for v in comms.values())
        body_keys = {_build_body_key(b) for b in b_list}
        body_names = []
        for b in b_list:
            bn = normalize_body_label(b.get("body_name") or "", system_name) or "Unknown"
            if bn not in body_names:
                body_names.append(bn)
        primary_body = body_names[0] if body_names else ""
        b_nums = sorted(int(b.get("build_num") or 0) for b in b_list if int(b.get("build_num") or 0) > 0)
        max_gap_found = max((b_nums[i + 1] - b_nums[i] - 1 for i in range(len(b_nums) - 1)), default=0)
        final_slots.append({
            "slot_num": idx,
            "slot_label": f"Carrier {idx:02d}",
            "mission_name": format_mission_name(system_name, idx, primary_body),
            "callsign": "",
            "carrier_name": "Awaiting Carrier Assignment",
            "slot_type": sl["slot_type"],
            "is_squadron": sl["is_squadron"],
            "max_capacity": sl["max_capacity"],
            "builds": [
                {
                    "build_num": b.get("build_num") or 0,
                    "site_id": b.get("site_id") or "",
                    "build_id": b.get("build_id") or "",
                    "build_name": b.get("build_name") or "",
                    "build_type": b.get("build_type") or "",
                    "body_num": b.get("body_num"),
                    "body_name": b.get("body_name") or "",
                    "total_tons": b.get("total_tons") or 0,
                    "commodities": b.get("commodities") or {},
                }
                for b in b_list
            ],
            "bodies": body_names,
            "multi_body_warning": len(body_keys) > 1,
            "build_gap": max_gap_found,
            "build_gap_warning": max_gap_found > max_gap,
            "over_capacity_warning": total_tons > sl["max_capacity"],
            "commodities": comms,
            "commodity_count": len(comms),
            "total_tons": total_tons,
            "rule": sl["rule"],
        })

    logger.info(
        "Planned %d unassigned carrier manifest(s) for %s (%d build(s), fc_cap=%d, sfc_cap=%d)",
        len(final_slots),
        system_name,
        len(clean_builds),
        fc_cap,
        sfc_cap,
    )
    return {
        "system_name": system_name,
        "slots": final_slots,
        "unassigned_builds": [],
    }


def _default_comm_display(key: str, display_name_map: dict[str, str] | None = None) -> str:
    nk = _norm_key(key)
    if display_name_map and nk in display_name_map:
        return display_name_map[nk]
    return str(key or "").strip().title()


def export_plan_csv(
    slots: list[dict[str, Any]],
    display_name_map: dict[str, str] | None = None,
) -> str:
    """Export planned carrier load missions to CSV matching the Raven/Hub seeding format."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["Carrier Name & Callsign", "Raven Link", "Build Number & Types", "Required Commodities"])

    for idx, sl in enumerate(slots or [], start=1):
        comms = sl.get("commodities") or {}
        clean_comms = [(k, int(v or 0)) for k, v in comms.items() if int(v or 0) > 0]
        total_tons = sum(q for _, q in clean_comms)
        slot_type = str(sl.get("slot_type") or ("SFC" if sl.get("is_squadron") else "FC")).upper()
        callsign = str(sl.get("callsign") or "").strip().upper()
        carrier_name = str(sl.get("carrier_name") or "").strip()
        if callsign:
            col1 = f"{carrier_name} ({callsign})" if carrier_name and callsign not in carrier_name.upper() else (carrier_name or callsign)
        else:
            col1 = f"{slot_type} {total_tons:,} t"

        col2 = str(sl.get("mission_url") or "").strip()

        slot_num = int(sl.get("slot_num") or idx)
        build_lines = [f"C{slot_num:02d}"]
        for b in (sl.get("builds") or []):
            bnum = int(b.get("build_num") or 0)
            bname = str(b.get("build_name") or "Build").strip()
            btype = str(b.get("build_type") or "").strip()
            prefix = f"{bnum} " if bnum > 0 else ""
            suffix = f" ({btype})" if btype else ""
            build_lines.append(f"{prefix}{bname}{suffix}")
        col3 = "\n".join(build_lines)

        comm_lines = []
        for ck, qty in sorted(clean_comms, key=lambda kv: _default_comm_display(kv[0], display_name_map).lower()):
            disp = _default_comm_display(ck, display_name_map)
            comm_lines.append(f"{disp} {qty:,}")
        col4 = "\n".join(comm_lines)

        writer.writerow([col1, col2, col3, col4])

    return buf.getvalue()


def import_plan_csv(
    csv_text: str,
    system_name: str = "",
    alias_map: dict[str, str] | None = None,
    fc_capacity: int = 25000,
    sfc_capacity: int = 60000,
) -> dict[str, Any]:
    """Import a carrier load plan CSV exported in the Raven/Hub seeding format."""
    reader = csv.DictReader(io.StringIO(str(csv_text or "")))
    slots: list[dict[str, Any]] = []
    builds_by_key: dict[str, dict[str, Any]] = {}

    for idx, row in enumerate(reader, start=1):
        if not isinstance(row, dict):
            continue
        col1 = str(row.get("Carrier Name & Callsign") or "").strip()
        col2 = str(row.get("Raven Link") or "").strip()
        col3 = str(row.get("Build Number & Types") or "").strip()
        col4 = str(row.get("Required Commodities") or "").strip()
        if not col1 and not col3 and not col4:
            continue

        is_sq = col1.upper().startswith("SFC")
        slot_type = "SFC" if is_sq else "FC"
        max_cap = int(sfc_capacity if is_sq else fc_capacity)

        # Parse Col 3: first line may be C01..C99, remaining lines are "<num> <name> (<type>)"
        slot_num = idx
        slot_builds: list[dict[str, Any]] = []
        for line_i, raw_line in enumerate(col3.splitlines()):
            line = raw_line.strip()
            if not line:
                continue
            if line_i == 0:
                m_c = re.match(r"^C(\d+)$", line, re.IGNORECASE)
                if m_c:
                    slot_num = int(m_c.group(1))
                    continue
            m_b = re.match(r"^(?:(\d+)\s+)?(.+?)(?:\s+\(([^()]+)\))?$", line)
            if m_b:
                b_num = int(m_b.group(1)) if m_b.group(1) else 0
                b_name = m_b.group(2).strip()
                b_type = (m_b.group(3) or "").strip()
                b_key = f"{b_num}:{b_name.lower()}:{b_type.lower()}"
                b_obj = {
                    "build_num": b_num,
                    "site_id": "",
                    "build_id": "",
                    "build_name": b_name,
                    "build_type": b_type,
                    "body_num": None,
                    "body_name": "",
                    "total_tons": 0,
                    "commodities": {},
                }
                slot_builds.append(b_obj)
                if b_key not in builds_by_key:
                    builds_by_key[b_key] = dict(b_obj)

        # Parse Col 4: "<Display Name> <qty>"
        comms: dict[str, int] = {}
        for raw_line in col4.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            m_q = re.match(r"^(.+?)\s+([\d,]+)$", line)
            if not m_q:
                continue
            raw_name = m_q.group(1).strip()
            qty_val = int(m_q.group(2).replace(",", ""))
            if qty_val <= 0:
                continue
            nk = _norm_key(raw_name)
            if alias_map and nk in alias_map:
                nk = alias_map[nk]
            if nk:
                comms[nk] = comms.get(nk, 0) + qty_val

        total_tons = sum(comms.values())
        if total_tons > max_cap:
            # Preserve imported capacity if the CSV row already exceeded default
            max_cap = max(max_cap, total_tons) if is_sq else max_cap

        # Distribute commodities to single build if slot has 1 build (so missing-check works)
        if len(slot_builds) == 1:
            slot_builds[0]["commodities"] = dict(comms)
            slot_builds[0]["total_tons"] = total_tons
            bk = f"{slot_builds[0]['build_num']}:{slot_builds[0]['build_name'].lower()}:{slot_builds[0]['build_type'].lower()}"
            if bk in builds_by_key:
                for ck, qv in comms.items():
                    builds_by_key[bk]["commodities"][ck] = builds_by_key[bk]["commodities"].get(ck, 0) + qv
                builds_by_key[bk]["total_tons"] = sum(builds_by_key[bk]["commodities"].values())

        slots.append({
            "slot_num": slot_num,
            "slot_label": f"Carrier {slot_num:02d}",
            "mission_name": format_mission_name(system_name, slot_num, ""),
            "mission_url": col2,
            "callsign": "",
            "carrier_name": "Awaiting Carrier Assignment",
            "slot_type": slot_type,
            "is_squadron": is_sq,
            "max_capacity": max_cap,
            "builds": slot_builds,
            "bodies": [],
            "multi_body_warning": False,
            "build_gap": 0,
            "build_gap_warning": False,
            "over_capacity_warning": total_tons > max_cap,
            "commodities": comms,
            "commodity_count": len(comms),
            "total_tons": total_tons,
            "rule": "imported_csv",
        })

    # Rebuild ordered builds list
    builds_out = sorted(builds_by_key.values(), key=lambda x: (int(x.get("build_num") or 9999), x.get("build_name", "")))
    for i, b in enumerate(builds_out, start=1):
        if not b.get("build_num"):
            b["build_num"] = i
        if not b.get("commodities") and b.get("build_type"):
            est_comms, disp_t, est_total = get_build_type_commodities(b["build_type"])
            if est_comms:
                b["commodities"] = est_comms
                b["total_tons"] = est_total
                b["build_type_display"] = disp_t
        b["build_type_display"] = b.get("build_type_display") or b.get("build_type") or ""

    logger.info("Imported %d carrier slot(s) and %d build(s) from CSV", len(slots), len(builds_out))
    return {
        "system_name": system_name,
        "builds": builds_out,
        "slots": slots,
    }
