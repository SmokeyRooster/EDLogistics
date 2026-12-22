import json
import os
import tempfile
import unittest
import urllib.request
import zipfile
from io import BytesIO
from unittest.mock import patch

import EDLogistics_WebView2 as edl
from group_op_sync import GroupOpSyncEngine, _AppsScriptRedirectHandler


class _FakeResp:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeOpener:
    def __init__(self, responder):
        self._responder = responder
        self.calls = []
        self.headers = []

    def open(self, req, timeout=25.0):
        body = None
        if req.data:
            body = json.loads(req.data.decode("utf-8"))
        self.calls.append((req.get_method(), req.full_url, body))
        self.headers.append({k.lower(): v for k, v in req.header_items()})
        return _FakeResp(self._responder(req.get_method(), req.full_url, body, len(self.calls)))


class TestGroupOpSync(unittest.TestCase):
    def test_redirect_handler_converts_302_post_to_get(self):
        handler = _AppsScriptRedirectHandler()
        orig = urllib.request.Request(
            "https://script.google.com/macros/s/abc/exec",
            data=b'{"action":"claim"}',
            headers={"Content-Type": "application/json", "Content-Length": "18"},
            method="POST",
        )
        redir = handler.redirect_request(
            orig,
            BytesIO(b""),
            302,
            "Found",
            {},
            "https://script.googleusercontent.com/macros/echo?x=1",
        )
        self.assertEqual(redir.get_method(), "GET")
        self.assertNotIn("Content-type", redir.headers)
        self.assertNotIn("Content-length", redir.headers)

    def test_retry_on_busy_and_claim_all_and_single(self):
        sleeps = []
        attempt_counter = {"n": 0}

        def responder(method, url, body, call_idx):
            if method == "GET":
                return {
                    "ok": True,
                    "build_name": "Test Station",
                    "totals": {"required": 5000, "delivered": 0, "in_flight": 0, "remaining": 5000},
                    "carriers": [{"name": "Carrier One", "callsign": "AAA-111", "market_id": 3700000001, "tier": "PRIMARY", "status": "READY", "active_haulers": 0, "total_available": 5000}],
                    "my_assignments": [],
                    "recent_incidents": [],
                }
            action = (body or {}).get("action")
            if action == "register":
                return {"ok": True}
            if action == "claim":
                attempt_counter["n"] += 1
                if attempt_counter["n"] == 1:
                    return {"ok": False, "retry": True}
                return {
                    "ok": True,
                    "assignments": [
                        {
                            "id": "ASN-1",
                            "cmdr": "CmdrOne",
                            "callsign": (body or {}).get("preferred_callsign") or "AAA-111",
                            "carrier_name": "Carrier One",
                            "tier": "PRIMARY",
                            "manifest": [{"commodity": "Steel", "qty": 784}],
                            "total_qty": 784,
                            "status": "CLAIMED",
                        }
                    ],
                    "skipped": [],
                }
            return {"ok": True}

        opener = _FakeOpener(responder)
        eng = GroupOpSyncEngine(sleep_fn=lambda s: sleeps.append(s), opener=opener)
        reg = eng.connect_and_register(
            "https://script.google.com/macros/s/test/exec",
            "SECRET-OP",
            "Tester#1234",
            [{"cmdr": "CmdrOne", "cargo_capacity": 784, "active": True}],
        )
        self.assertTrue(reg["ok"])
        eng.stop_polling()

        res_all = eng.claim_manifests(mode="ALL")
        self.assertTrue(res_all["ok"])
        self.assertEqual(len(sleeps), 1)
        self.assertTrue(1.0 <= sleeps[0] <= 4.0)

        res_single = eng.claim_manifests(
            mode="SINGLE",
            cmdrs=[{"cmdr": "CmdrOne", "cargo_capacity": 784}],
            preferred_callsign="BBB-222",
        )
        self.assertTrue(res_single["ok"])
        claim_calls = [c for c in opener.calls if c[0] == "POST" and c[2].get("action") == "claim"]
        self.assertEqual(claim_calls[-1][2]["mode"], "SINGLE")
        self.assertEqual(claim_calls[-1][2]["preferred_callsign"], "BBB-222")

    def test_live_journal_transitions_and_historical_ignored(self):
        death_alerts = []

        def responder(method, url, body, call_idx):
            if method == "GET":
                return {"ok": True, "build_name": "Test Station", "carriers": [{"callsign": "AAA-111", "market_id": 3700000001}], "my_assignments": []}
            action = (body or {}).get("action")
            if action == "deliver":
                return {
                    "ok": True,
                    "delivered_qty": 784,
                    "next_assignments": [
                        {
                            "id": "ASN-2",
                            "cmdr": "CmdrOne",
                            "callsign": "AAA-111",
                            "carrier_name": "Carrier One",
                            "tier": "PRIMARY",
                            "manifest": [{"commodity": "Titanium", "qty": 784}],
                            "total_qty": 784,
                            "status": "CLAIMED",
                        }
                    ],
                }
            return {"ok": True}

        opener = _FakeOpener(responder)
        eng = GroupOpSyncEngine(
            config={
                "web_app_url": "https://script.google.com/macros/s/test/exec",
                "op_code": "SECRET-OP",
                "discord_name": "Tester",
                "selected_cmdrs": ["CmdrOne"],
                "auto_claim_on_deliver": True,
            },
            on_death_detected=lambda a: death_alerts.append(a),
            sleep_fn=lambda _: None,
            opener=opener,
        )
        eng.connected = True
        eng.last_status = {
            "ok": True,
            "carriers": [{"callsign": "AAA-111", "market_id": 3700000001}],
            "my_assignments": [
                {
                    "id": "ASN-1",
                    "cmdr": "CmdrOne",
                    "callsign": "AAA-111",
                    "manifest": [{"commodity": "Steel", "qty": 784}],
                    "total_qty": 784,
                    "status": "CLAIMED",
                }
            ],
        }

        # Historical (is_live=False) events must be completely ignored
        eng.on_journal_event({"event": "MarketBuy", "Type": "$steel_name;", "Count": 784}, cmdr_name="CmdrOne", is_live=False)
        eng.on_journal_event({"event": "ColonisationContribution", "Contributions": [{"Name": "$steel_name;", "Amount": 784}]}, cmdr_name="CmdrOne", is_live=False)
        eng.on_journal_event({"event": "Died"}, cmdr_name="CmdrOne", is_live=False)
        self.assertEqual(len(opener.calls), 0)
        self.assertEqual(len(death_alerts), 0)

        # Live MarketBuy -> pickup (CLAIMED -> IN_FLIGHT)
        eng.on_journal_event({"event": "MarketBuy", "Type": "$steel_name;", "Count": 784}, cmdr_name="CmdrOne", is_live=True)
        pickup_calls = [c for c in opener.calls if c[0] == "POST" and c[2].get("action") == "pickup"]
        self.assertEqual(len(pickup_calls), 1)
        self.assertEqual(pickup_calls[0][2]["assignment_id"], "ASN-1")
        self.assertEqual(eng.last_status["my_assignments"][0]["status"], "IN_FLIGHT")

        # Live Died while IN_FLIGHT -> triggers death alert
        eng.on_journal_event({"event": "Died"}, cmdr_name="CmdrOne", is_live=True)
        self.assertEqual(len(death_alerts), 1)
        self.assertTrue(death_alerts[0]["cargo_picked_up"])
        self.assertEqual(death_alerts[0]["reason"], "Ship Destroyed (auto-detected)")

        # Live ColonisationContribution -> deliver with auto_claim_next + next_assignments merged
        eng.on_journal_event(
            {"event": "ColonisationContribution", "Contributions": [{"Name_Localised": "Steel", "Amount": 784}]},
            cmdr_name="CmdrOne",
            is_live=True,
        )
        deliver_calls = [c for c in opener.calls if c[0] == "POST" and c[2].get("action") == "deliver"]
        self.assertEqual(len(deliver_calls), 1)
        self.assertEqual(deliver_calls[0][2]["items"], [{"commodity": "Steel", "qty": 784}])
        self.assertTrue(deliver_calls[0][2]["auto_claim_next"])
        self.assertEqual(eng.last_status["my_assignments"][0]["id"], "ASN-2")

    def test_emergency_drop_picked_up_and_pre_pickup(self):
        opener = _FakeOpener(lambda m, u, b, i: {"ok": True})
        eng = GroupOpSyncEngine(
            config={"web_app_url": "https://script.google.com/macros/s/test/exec", "op_code": "OP1", "discord_name": "Tester"},
            sleep_fn=lambda _: None,
            opener=opener,
        )
        eng.connected = True

        eng.emergency_drop(["CmdrOne"], cargo_picked_up=True, reason="Ship Destroyed", auto_reclaim=True)
        eng.emergency_drop(["CmdrTwo"], cargo_picked_up=False, reason="IRL Emergency", auto_reclaim=False)

        drops = [c[2] for c in opener.calls if c[0] == "POST" and c[2].get("action") == "emergency_drop"]
        self.assertEqual(len(drops), 2)
        self.assertTrue(drops[0]["cargo_picked_up"])
        self.assertTrue(drops[0]["auto_reclaim"])
        self.assertEqual(drops[0]["reclaim_cmdrs"][0]["cmdr"], "CmdrOne")
        self.assertFalse(drops[1]["cargo_picked_up"])
        self.assertFalse(drops[1]["auto_reclaim"])

    def test_export_diagnostics_redacts_group_op_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "user_config.json")
            log_dir = os.path.join(tmp, "logs")
            os.makedirs(log_dir, exist_ok=True)
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "ananke_api_key": "ank-secret",
                        "group_op": {
                            "web_app_url": "https://script.google.com/macros/s/secret-id/exec",
                            "op_code": "SUPER-SECRET-CODE",
                            "discord_name": "Tester",
                        },
                    },
                    f,
                )

            dummy = object.__new__(edl.WebView2Api)
            with patch.object(edl, "LOG_DIR", log_dir), \
                 patch.object(edl, "USER_CONFIG_FILE", cfg_path), \
                 patch.object(edl, "DATA_DIR", tmp), \
                 patch.object(edl, "webview", None):
                res = dummy.export_diagnostics_zip()
            self.assertIn("path", res)
            with zipfile.ZipFile(res["path"], "r") as zf:
                exported_cfg = json.loads(zf.read("user_config.json").decode("utf-8"))
            self.assertEqual(exported_cfg["ananke_api_key"], "<REDACTED>")
            self.assertEqual(exported_cfg["group_op"]["op_code"], "<REDACTED>")
            self.assertEqual(exported_cfg["group_op"]["web_app_url"], "<REDACTED>")
            self.assertEqual(exported_cfg["group_op"]["discord_name"], "Tester")

    def test_x_api_key_attached_only_for_non_apps_script_urls(self):
        opener = _FakeOpener(lambda m, u, b, i: {"ok": True})
        eng = GroupOpSyncEngine(
            config={"web_app_url": "https://gdr.projectgaltea.org/api/group-op", "op_code": "OP1", "discord_name": "Tester"},
            sleep_fn=lambda _: None,
            opener=opener,
            api_key="atlas-key-123",
        )
        eng.fetch_status()
        self.assertEqual(opener.headers[-1].get("x-api-key"), "atlas-key-123")

        eng.set_api_key("atlas-key-456")
        eng.fetch_status()
        self.assertEqual(opener.headers[-1].get("x-api-key"), "atlas-key-456")

        eng.update_config({"web_app_url": "https://script.google.com/macros/s/test/exec"}, persist=False)
        eng.fetch_status()
        self.assertNotIn("x-api-key", opener.headers[-1])


if __name__ == "__main__":
    unittest.main()
