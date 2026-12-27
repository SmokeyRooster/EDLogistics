"""Credits held by your carriers and the commanders who own them, from the journals.

Ownership:
- A fleet carrier belongs to the commander whose journals show its CarrierStats.
- A squadron carrier's CarrierStats are also seen by officers and members, so it
  only counts when one of those commanders leads the squadron (rank 0).

Each journal is parsed once and again only when it changes.
"""
import collections
import glob
import json
import logging
import os
import threading

logger = logging.getLogger("EDLogisticsWebView2.FleetFinance")

CACHE_VERSION = 1
_WANTED = tuple(
    f'"event":"{name}"'.encode()
    for name in (
        "Commander", "LoadGame", "CarrierStats", "CarrierFinance", "CarrierBankTransfer",
        "SquadronStartup", "SquadronCreated", "LeftSquadron", "KickedFromSquadron",
    )
)


def _empty():
    return {"version": CACHE_VERSION, "files": {}, "carriers": {}, "commanders": {}}


def _newer(record, key, ts):
    """True if `ts` is at least as new as what `record` holds for `key`."""
    return ts >= str(record.get(key) or "")


class FleetFinance:
    def __init__(self, cache_path):
        self.cache_path = cache_path
        self.lock = threading.RLock()
        self.scanning = False
        self.progress = (0, 0)
        self.data = _empty()
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if loaded.get("version") == CACHE_VERSION:
                self.data = loaded
        except (OSError, ValueError, AttributeError) as exc:
            logger.debug("No finance cache yet: %s", exc)

    # ---- reading journals -------------------------------------------------
    def start_scan(self, dirs):
        """Read new or changed journals in the background."""
        with self.lock:
            if self.scanning:
                return
            self.scanning = True
        threading.Thread(target=self.scan, args=(list(dirs),), daemon=True).start()

    def scan(self, dirs):
        try:
            changed = []
            for folder in dirs:
                for path in glob.glob(os.path.join(glob.escape(folder), "Journal.*.log")):
                    try:
                        st = os.stat(path)
                    except OSError:
                        continue
                    signature = [st.st_size, st.st_mtime_ns]
                    if (self.data["files"].get(path) or {}).get("sig") != signature:
                        changed.append((st.st_mtime_ns, path, signature))
            changed.sort(reverse=True)  # newest first, so current balances show early
            self.progress = (0, len(changed))
            for done, (_, path, signature) in enumerate(changed, 1):
                try:
                    self.read_file(path, signature)
                except OSError as exc:
                    logger.debug("Could not read %s: %s", path, exc)
                self.progress = (done, len(changed))
            if changed:
                self._save()
                logger.info("Fleet finance read %d journal(s)", len(changed))
        except Exception:
            logger.exception("Fleet finance scan failed")
        finally:
            self.scanning = False

    def read_file(self, path, signature):
        with open(path, "rb") as f:
            lines = f.read().split(b"\n")
        fid = ""
        seen = set()
        for line in lines:
            if not any(w in line for w in _WANTED):
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            name = ev.get("event")
            if name in ("Commander", "LoadGame"):
                fid = str(ev.get("FID") or fid)
            with self.lock:
                self._apply(ev, name, fid, seen)
        with self.lock:
            self.data["files"][path] = {"sig": signature, "fid": fid, "carriers": sorted(seen)}

    def _commander(self, fid):
        return self.data["commanders"].setdefault(fid, {})

    def _apply(self, ev, name, fid, seen):
        ts = str(ev.get("timestamp") or "")
        if name in ("Commander", "LoadGame"):
            if not fid:
                return
            cmdr = self._commander(fid)
            who = ev.get("Name") if name == "Commander" else ev.get("Commander")
            if who and _newer(cmdr, "name_ts", ts):
                cmdr.update(name=who, name_ts=ts)
            if name == "LoadGame" and ev.get("Credits") is not None and _newer(cmdr, "credits_ts", ts):
                cmdr.update(credits=int(ev["Credits"]), loan=int(ev.get("Loan") or 0), credits_ts=ts)
        elif name in ("SquadronStartup", "SquadronCreated", "LeftSquadron", "KickedFromSquadron"):
            if fid and _newer(self._commander(fid), "squadron_ts", ts):
                rank = None
                if name == "SquadronCreated":
                    rank = 0
                elif name == "SquadronStartup":
                    rank = ev.get("CurrentRank")
                self._commander(fid).update(squadron_rank=rank, squadron_ts=ts)
        elif name in ("CarrierStats", "CarrierFinance", "CarrierBankTransfer"):
            cid = str(ev.get("CarrierID") or "")
            if not cid:
                return
            carrier = self.data["carriers"].setdefault(cid, {})
            if name == "CarrierStats":
                seen.add(cid)
                if _newer(carrier, "info_ts", ts):
                    carrier.update(
                        callsign=ev.get("Callsign") or "", name=ev.get("Name") or "",
                        type=ev.get("CarrierType") or "FleetCarrier", info_ts=ts,
                    )
            money = ev.get("Finance") if name == "CarrierStats" else ev
            balance = (money or {}).get("CarrierBalance")
            if balance is not None and _newer(carrier, "balance_ts", ts):
                carrier.update(balance=int(balance), available=money.get("AvailableBalance"), balance_ts=ts)
            if name == "CarrierBankTransfer" and fid and ev.get("PlayerBalance") is not None:
                cmdr = self._commander(fid)
                if _newer(cmdr, "credits_ts", ts):
                    cmdr.update(credits=int(ev["PlayerBalance"]), credits_ts=ts)

    def _save(self):
        tmp = self.cache_path + ".tmp"
        with self.lock:
            text = json.dumps(self.data)
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, self.cache_path)
        except OSError as exc:
            logger.warning("Failed to save finance cache: %s", exc)

    # ---- totals -------------------------------------------------------------
    def _owner(self, carrier, votes):
        if carrier.get("type") == "SquadronCarrier":
            votes = {
                fid: n for fid, n in votes.items()
                if (self.data["commanders"].get(fid) or {}).get("squadron_rank") == 0
            }
        return max(votes, key=votes.get) if votes else ""

    def summary(self, ignored=()):
        """Owned carriers grouped by commander, with totals.

        `ignored` FIDs are left out, along with the carriers they own.
        """
        with self.lock:
            votes = collections.defaultdict(collections.Counter)
            for info in self.data["files"].values():
                if info.get("fid"):
                    for cid in info.get("carriers") or []:
                        votes[cid][info["fid"]] += 1
            owned = collections.defaultdict(list)
            for cid, carrier in self.data["carriers"].items():
                owner = self._owner(carrier, votes.get(cid) or {})
                if owner and owner not in ignored and carrier.get("balance") is not None:
                    owned[owner].append({
                        "id": cid,
                        "callsign": carrier.get("callsign") or "",
                        "name": carrier.get("name") or carrier.get("callsign") or cid,
                        "squadron": carrier.get("type") == "SquadronCarrier",
                        "balance": carrier["balance"],
                        "available": carrier.get("available"),
                        "as_of": carrier.get("balance_ts") or "",
                    })
            commanders = []
            for fid, carriers in owned.items():
                cmdr = self.data["commanders"].get(fid) or {}
                carriers.sort(key=lambda c: c["name"].lower())
                commanders.append({
                    "name": cmdr.get("name") or fid,
                    "credits": cmdr.get("credits"),
                    "as_of": cmdr.get("credits_ts") or "",
                    "carriers": carriers,
                    "total": (cmdr.get("credits") or 0) + sum(c["balance"] for c in carriers),
                })
            commanders.sort(key=lambda c: c["total"], reverse=True)
            carrier_total = sum(c["balance"] for m in commanders for c in m["carriers"])
            commander_total = sum(m["credits"] or 0 for m in commanders)
            return {
                "ok": True,
                "scanning": self.scanning,
                "progress": list(self.progress),
                "commanders": commanders,
                "carrier_count": sum(len(m["carriers"]) for m in commanders),
                "carrier_total": carrier_total,
                "commander_total": commander_total,
                "grand_total": carrier_total + commander_total,
            }
