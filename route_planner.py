"""One-click carrier route planning along the Galtean bridge.

The bridge is an ordered chain of systems. Hubs and 500 LY points on it are the
stops a carrier can jump between, so the app can work out a route without being
told which "last hub" or "500 LY" system to use. Ananke is only asked for legs
the chain cannot vouch for (off the bridge, or over 500 LY).
"""
import logging
import math

logger = logging.getLogger("EDLogisticsWebView2.RoutePlanner")

MAX_JUMP_LY = 500.0
# Landmarks normally sit ~35 bridge positions apart. A wider gap may be over one jump.
MAX_POSITION_GAP = 45


def _name(entry):
    return str((entry or {}).get("system_name") or "").strip()


def _position(entry):
    try:
        return int(entry.get("position"))
    except (TypeError, ValueError, AttributeError):
        return None


def _index(systems):
    return {
        _name(s).lower(): s
        for s in (systems or [])
        if isinstance(s, dict) and _name(s) and _position(s) is not None
    }


def system_name(name, systems):
    """Strip a nickname from a bridge system name ("Dryi ... d9-5130 Meridia").

    Galtean Dispatch names hubs that way; Ananke and the journals do not.
    Names that are not on the bridge are returned unchanged.
    """
    clean = str(name or "").strip()
    by_name = _index(systems)
    words = clean.split(" ")
    for end in range(len(words), 0, -1):
        entry = by_name.get(" ".join(words[:end]).lower())
        if entry:
            return _name(entry)
    return clean


def derive_landmarks(systems, active_hub=""):
    """Return (last_hub, last_500ly).

    last_hub is where free carriers go to reload: the furthest colonised hub
    short of the active one, which is still being built and is colonised too.
    Without a usable active hub it is the furthest colonised hub. last_500ly is
    any colonised 500 LY point past last_hub.
    """
    done = sorted(_index(systems).values(), key=_position)
    done = [s for s in done if s.get("colonised")]
    hubs = [s for s in done if s.get("hub")]
    active = _index(systems).get(system_name(active_hub, systems).lower())
    if active:
        hubs = [s for s in hubs if _position(s) < _position(active)] or hubs
    if not hubs:
        return "", ""
    hub = hubs[-1]
    past = [s for s in done if s.get("point_500ly") and _position(s) > _position(hub)]
    return _name(hub), _name(past[-1]) if past else ""


def chain_hops(start, dest, systems):
    """[start, landmarks between them..., dest]."""
    by_name = _index(systems)
    a = by_name.get(start.lower())
    b = by_name.get(dest.lower())
    mids = []
    if a and b:
        lo, hi = sorted((_position(a), _position(b)))
        mids = sorted(
            (s for s in by_name.values()
             if (s.get("hub") or s.get("point_500ly")) and lo < _position(s) < hi),
            key=_position,
            reverse=_position(a) > _position(b),
        )
    hops = []
    for hop in [start] + [_name(s) for s in mids] + [dest]:
        if hop and (not hops or hops[-1].lower() != hop.lower()):
            hops.append(hop)
    return hops


def leg_needs_solver(a, b, systems, coords):
    """True if the leg a -> b cannot be trusted as a single carrier jump."""
    ca = (coords or {}).get(a.lower())
    cb = (coords or {}).get(b.lower())
    if ca and cb:
        return math.dist(ca, cb) > MAX_JUMP_LY
    by_name = _index(systems)
    ea, eb = by_name.get(a.lower()), by_name.get(b.lower())
    if not (ea and eb):
        return True
    return abs(_position(ea) - _position(eb)) > MAX_POSITION_GAP


def plan_route(start, dest, systems, coords, solve):
    """Plan a carrier route.

    solve(a, b) returns {"systems": [...]} or {"error": "..."} (Ananke).
    Returns {"ok", "hops", "error"}. On failure "hops" is the unverified chain
    so the user can edit it.
    """
    start = system_name(start, systems)
    dest = system_name(dest, systems)
    if not dest:
        return {"ok": False, "hops": [], "error": "No destination system."}
    if not start or start.lower() == "unknown":
        return {"ok": False, "hops": [dest], "error": "The carrier's current system is not known."}
    hops = chain_hops(start, dest, systems)
    route = hops[:1]
    for a, b in zip(hops, hops[1:]):
        if not leg_needs_solver(a, b, systems, coords):
            route.append(b)
            continue
        res = solve(a, b) or {}
        leg = [str(s).strip() for s in res.get("systems") or [] if str(s).strip()]
        if not leg:
            error = str(res.get("error") or "Ananke returned no route.")
            logger.warning("No route for leg %s -> %s: %s", a, b, error)
            return {"ok": False, "hops": hops, "error": error}
        logger.debug("Leg %s -> %s solved by Ananke: %s", a, b, leg)
        if leg[0].lower() == a.lower():
            leg = leg[1:]
        if not leg or leg[-1].lower() != b.lower():
            leg.append(b)
        route.extend(leg)
    logger.info("Planned route: %s", " -> ".join(route))
    return {"ok": True, "hops": route, "error": ""}
