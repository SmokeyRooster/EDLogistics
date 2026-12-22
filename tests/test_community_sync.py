"""Unit tests for CommunitySyncEngine (EDDN & EDSM version/build handling)."""

import json
import os
import tempfile
import unittest
import urllib.parse
from unittest.mock import patch

from community_sync import CommunitySyncEngine, _validate_eddn_payload


class _FakeResp:
    def __init__(self, status: int, body: str):
        self.status = status
        self._body = body.encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class TestCommunitySync(unittest.TestCase):
    def test_fileheader_seed_populates_eddn_commodity3_and_blocks_non_live(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            market_path = os.path.join(tmpdir, "Market.json")
            exact_ts = "2026-12-14T05:00:00Z"
            with open(market_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "timestamp": exact_ts,
                        "MarketID": 3701234567,
                        "StationName": "Test Carrier",
                        "StarSystem": "Sol",
                        "Items": [
                            {
                                "id": 128049152,
                                "Name": "$steel_name;",
                                "Name_Localised": "Steel",
                                "Category": "$MARKET_category_metals;",
                                "MeanPrice": 4500,
                                "BuyPrice": 5000,
                                "Stock": 100,
                                "StockBracket": 2,
                                "SellPrice": 4000,
                                "Demand": 0,
                                "DemandBracket": 0,
                                "Producer": True,
                                "Rare": False,
                            },
                            {
                                "id": 128049153,
                                "Name": "$titanium_name;",
                                "Category": "$MARKET_category_metals;",
                                "MeanPrice": 1000,
                                "BuyPrice": 0,
                                "Stock": 0,
                                "StockBracket": 0,
                                "SellPrice": 0,
                                "Demand": 0,
                                "DemandBracket": 0,
                            },
                            {
                                "id": 128064001,
                                "Name": "$drones_name;",
                                "Category": "$MARKET_category_NonMarketable;",
                                "MeanPrice": 101,
                                "BuyPrice": 101,
                                "Stock": 999,
                                "StockBracket": 2,
                                "SellPrice": 0,
                                "Demand": 0,
                                "DemandBracket": 0,
                            },
                        ],
                    },
                    f,
                )

            cfg = {"eddn_enabled": True, "eddn_anonymize_cmdr": False, "eddn_test_mode": False}
            engine = CommunitySyncEngine(app_version="2.4.0", config=cfg)
            try:
                # Simulate Horizons not yet seen in LoadGame (only Odyssey=True in Fileheader)
                engine._get_ctx(tmpdir)["horizons"] = False
                captured = []

                def fake_urlopen(req, timeout=15):
                    captured.append((req.full_url, json.loads(req.data.decode("utf-8"))))
                    return _FakeResp(200, "OK")

                with patch("community_sync.urllib.request.urlopen", side_effect=fake_urlopen):
                    engine.seed_context_from_event(
                        tmpdir,
                        {"event": "Fileheader", "gameversion": "4.4.2.1", "build": "r334925/r0 ", "Odyssey": True},
                    )
                    engine.on_journal_event(
                        {"event": "LoadGame", "Commander": "Tester"},
                        journal_dir=tmpdir,
                        is_live=False,
                    )
                    self.assertEqual(len(captured), 0, "is_live=False must not trigger uploads")

                    engine._maybe_send_eddn(
                        {"event": "Market"},
                        dict(engine._get_ctx(tmpdir)),
                        tmpdir,
                        cfg,
                    )

                self.assertEqual(len(captured), 1)
                url, env = captured[0]
                self.assertIn("eddn.edcd.io", url)
                self.assertEqual(env["$schemaRef"], "https://eddn.edcd.io/schemas/commodity/3")
                self.assertEqual(env["header"]["gameversion"], "4.4.2.1")
                self.assertEqual(env["header"]["gamebuild"], "r334925/r0")
                self.assertEqual(env["header"]["uploaderID"], "Tester")
                self.assertEqual(env["message"]["timestamp"], exact_ts)
                self.assertIs(env["message"]["horizons"], True)
                self.assertIs(env["message"]["odyssey"], True)
                self.assertEqual([c["name"] for c in env["message"]["commodities"]], ["steel", "titanium"])
                comm = env["message"]["commodities"][0]
                self.assertEqual(
                    set(comm.keys()),
                    {"name", "meanPrice", "buyPrice", "stock", "stockBracket", "sellPrice", "demand", "demandBracket"},
                )
            finally:
                engine._stop_event.set()

    def test_missing_gameversion_skips_eddn_upload(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = {"eddn_enabled": True}
            engine = CommunitySyncEngine(app_version="2.4.0", config=cfg)
            try:
                with patch("community_sync.urllib.request.urlopen") as mock_open:
                    engine._maybe_send_eddn(
                        {
                            "event": "FSDJump",
                            "timestamp": "2026-12-14T05:00:00Z",
                            "StarSystem": "Sol",
                            "SystemAddress": 10477373803,
                            "StarPos": [0.0, 0.0, 0.0],
                        },
                        dict(engine._get_ctx(tmpdir)),
                        tmpdir,
                        cfg,
                    )
                    mock_open.assert_not_called()
            finally:
                engine._stop_event.set()

    def test_edsm_batch_sets_game_version_build_and_flags_msgnum_207(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = {"edsm_keys": {"Tester": {"api_key": "abc123", "enabled": True}}}
            engine = CommunitySyncEngine(app_version="2.4.0", config=cfg)
            engine._edsm_discard = {"Fileheader", "Friends"}
            try:
                engine.seed_context_from_event(
                    tmpdir,
                    {"event": "Fileheader", "gameversion": "4.4.2.1", "build": "r334925/r0 "},
                )
                engine.on_journal_event(
                    {"event": "LoadGame", "Commander": "Tester"},
                    journal_dir=tmpdir,
                    is_live=False,
                )
                with engine.lock:
                    ctx = dict(engine._get_ctx(tmpdir))
                    engine._edsm_buffers["Tester"] = [
                        {"ev": {"event": "Docked", "StationName": "Jameson Memorial"}, "ctx": ctx}
                    ]

                posted_forms = []

                def fake_urlopen_207(req, timeout=15):
                    posted_forms.append(urllib.parse.parse_qs(req.data.decode("utf-8")))
                    return _FakeResp(200, '{"msgnum":207,"msg":"Game\\/Build version not found"}')

                with patch("community_sync.urllib.request.urlopen", side_effect=fake_urlopen_207):
                    engine._flush_batches()

                self.assertEqual(len(posted_forms), 1)
                self.assertEqual(posted_forms[0]["fromGameVersion"], ["4.4.2.1"])
                self.assertEqual(posted_forms[0]["fromGameBuild"], ["r334925/r0"])

                st = engine.get_status()
                self.assertEqual(st["edsm_sent"], 0)
                self.assertIn("207", st["last_error"])
                self.assertFalse(st["recent_logs"][-1]["ok"])

                with engine.lock:
                    engine._edsm_buffers["Tester"] = [
                        {"ev": {"event": "Docked", "StationName": "Jameson Memorial"}, "ctx": ctx}
                    ]

                def fake_urlopen_100(req, timeout=15):
                    return _FakeResp(200, '{"msgnum":100,"msg":"OK"}')

                with patch("community_sync.urllib.request.urlopen", side_effect=fake_urlopen_100):
                    engine._flush_batches()

                st2 = engine.get_status()
                self.assertEqual(st2["edsm_sent"], 1)  # Docked only (Fileheader discarded)
                self.assertEqual(st2["last_error"], "")
                self.assertTrue(st2["recent_logs"][-1]["ok"])
            finally:
                engine._stop_event.set()

    def test_edsm_batch_fallbacks_and_skip_when_missing_version(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = {"edsm_keys": {"Tester": {"api_key": "abc123", "enabled": True}}}
            engine = CommunitySyncEngine(app_version="2.4.0", config=cfg)
            engine._edsm_discard = {"Fileheader", "Friends"}
            try:
                # 1) Empty ctx, but Fileheader present in batch items
                posted_forms = []

                def fake_urlopen_100(req, timeout=15):
                    posted_forms.append(urllib.parse.parse_qs(req.data.decode("utf-8")))
                    return _FakeResp(200, '{"msgnum":100,"msg":"OK"}')

                with engine.lock:
                    engine._edsm_buffers["Tester"] = [
                        {
                            "ev": {"event": "Fileheader", "gameversion": "4.4.2.1", "build": "r334925/r0 "},
                            "ctx": {},
                            "jdir": "",
                        },
                        {
                            "ev": {"event": "Docked", "StationName": "Jameson Memorial"},
                            "ctx": {},
                            "jdir": "",
                        },
                    ]
                with patch("community_sync.urllib.request.urlopen", side_effect=fake_urlopen_100):
                    engine._flush_batches()

                self.assertEqual(len(posted_forms), 1)
                self.assertEqual(posted_forms[0]["fromGameVersion"], ["4.4.2.1"])
                self.assertEqual(posted_forms[0]["fromGameBuild"], ["r334925/r0"])
                sent_msgs = json.loads(posted_forms[0]["message"][0])
                self.assertEqual([m["event"] for m in sent_msgs], ["Docked"])

                # 2) Empty ctx and no Fileheader/LoadGame in batch, fallback to Journal.*.log in jdir
                posted_forms.clear()
                jlog = os.path.join(tmpdir, "Journal.2026-12-14T000000.01.log")
                with open(jlog, "w", encoding="utf-8") as f:
                    f.write(json.dumps({"event": "Fileheader", "gameversion": "4.4.2.2", "build": "r335000/r0"}) + "\n")

                with engine.lock:
                    engine._edsm_buffers["Tester"] = [
                        {
                            "ev": {"event": "Docked", "StationName": "Jameson Memorial"},
                            "ctx": {},
                            "jdir": tmpdir,
                        }
                    ]
                with patch("community_sync.urllib.request.urlopen", side_effect=fake_urlopen_100):
                    engine._flush_batches()

                self.assertEqual(len(posted_forms), 1)
                self.assertEqual(posted_forms[0]["fromGameVersion"], ["4.4.2.2"])
                self.assertEqual(posted_forms[0]["fromGameBuild"], ["r335000/r0"])

                # 3) Empty ctx, no Fileheader/LoadGame in batch, and no journal in jdir -> skip
                posted_forms.clear()
                with tempfile.TemporaryDirectory() as empty_dir:
                    with engine.lock:
                        engine._edsm_buffers["Tester"] = [
                            {
                                "ev": {"event": "Docked", "StationName": "Jameson Memorial"},
                                "ctx": {},
                                "jdir": empty_dir,
                            }
                        ]
                    with patch("community_sync.urllib.request.urlopen", side_effect=fake_urlopen_100) as mock_open:
                        engine._flush_batches()
                        mock_open.assert_not_called()
            finally:
                engine._stop_event.set()

    def test_rejects_legacy_beta_empty_build_non_utc_and_cqc(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = {"eddn_enabled": True}
            engine = CommunitySyncEngine(app_version="2.4.0", config=cfg)
            try:
                base_ev = {
                    "event": "FSDJump",
                    "timestamp": "2026-12-14T05:00:00Z",
                    "StarSystem": "Sol",
                    "SystemAddress": 10477373803,
                    "StarPos": [0.0, 0.0, 0.0],
                }
                with patch("community_sync.urllib.request.urlopen") as mock_open:
                    # Legacy 3.8
                    engine._maybe_send_eddn(base_ev, {"gameversion": "3.8.0.0", "gamebuild": "r1"}, tmpdir, cfg)
                    # Beta 4.x
                    engine._maybe_send_eddn(base_ev, {"gameversion": "4.5.0.0 Beta", "gamebuild": "r1"}, tmpdir, cfg)
                    # Empty gamebuild
                    engine._maybe_send_eddn(base_ev, {"gameversion": "4.5.0.0", "gamebuild": ""}, tmpdir, cfg)
                    # CQC mode
                    engine._maybe_send_eddn(
                        base_ev,
                        {"gameversion": "4.5.0.0", "gamebuild": "r1", "game_mode": "CQC"},
                        tmpdir,
                        cfg,
                    )
                    # Non-UTC timestamp
                    bad_ts = dict(base_ev, timestamp="2026-12-14T05:00:00+02:00")
                    engine._maybe_send_eddn(bad_ts, {"gameversion": "4.5.0.0", "gamebuild": "r1"}, tmpdir, cfg)
                    mock_open.assert_not_called()
            finally:
                engine._stop_event.set()

    def test_commodity3_filtering_stale_market_and_60s_dedup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            market_path = os.path.join(tmpdir, "Market.json")
            market_data = {
                "timestamp": "2026-12-14T05:00:00Z",
                "MarketID": 3701234567,
                "StationName": "Test Carrier",
                "StationType": "FleetCarrier",
                "CarrierDockingAccess": "all",
                "StarSystem": "Sol",
                "Items": [
                    {
                        "id": 1,
                        "Name": "$steel_name;",
                        "Name_Localised": "Steel",
                        "Category": "$MARKET_category_metals;",
                        "MeanPrice": 4500,
                        "BuyPrice": 5000,
                        "Stock": 100,
                        "StockBracket": 2,
                        "SellPrice": 4000,
                        "Demand": 0,
                        "DemandBracket": 0,
                    },
                    {
                        "id": 2,
                        "Name": "$narcotics_name;",
                        "Category": "$MARKET_category_legal_drugs;",
                        "Legality": "Illegal",
                        "MeanPrice": 1000,
                        "BuyPrice": 1200,
                        "Stock": 10,
                        "StockBracket": 1,
                        "SellPrice": 900,
                        "Demand": 0,
                        "DemandBracket": 0,
                    },
                    {
                        "id": 3,
                        "Name": "$limpets_name;",
                        "Category": "$MARKET_category_NonMarketable;",
                        "MeanPrice": 101,
                        "BuyPrice": 101,
                        "Stock": 50,
                        "StockBracket": 2,
                        "SellPrice": 0,
                        "Demand": 0,
                        "DemandBracket": 0,
                    },
                ],
            }
            with open(market_path, "w", encoding="utf-8") as f:
                json.dump(market_data, f)

            cfg = {"eddn_enabled": True}
            engine = CommunitySyncEngine(app_version="2.4.0", config=cfg)
            try:
                ctx = {"cmdr": "Tester", "gameversion": "4.5.0.0", "gamebuild": "r337337/r0", "odyssey": True, "horizons": True}
                captured = []

                def fake_urlopen(req, timeout=15):
                    captured.append(json.loads(req.data.decode("utf-8")))
                    return _FakeResp(200, "OK")

                with patch("community_sync.urllib.request.urlopen", side_effect=fake_urlopen):
                    # Stale MarketID -> skipped
                    engine._maybe_send_eddn(
                        {"event": "Market", "MarketID": 999999, "StationName": "Test Carrier", "StarSystem": "Sol"},
                        ctx,
                        tmpdir,
                        cfg,
                    )
                    self.assertEqual(len(captured), 0)

                    # Matching MarketID -> uploaded once, second identical within 60s deduped
                    ev_ok = {"event": "Market", "MarketID": 3701234567, "StationName": "Test Carrier", "StarSystem": "Sol"}
                    engine._maybe_send_eddn(ev_ok, ctx, tmpdir, cfg)
                    engine._maybe_send_eddn(ev_ok, ctx, tmpdir, cfg)
                    self.assertEqual(len(captured), 1)
                    self.assertEqual([c["name"] for c in captured[0]["message"]["commodities"]], ["steel"])
                    self.assertEqual(captured[0]["message"]["stationType"], "FleetCarrier")
                    self.assertEqual(captured[0]["message"]["carrierDockingAccess"], "all")

                    # Stock changes -> immediate re-upload
                    market_data["Items"][0]["Stock"] = 90
                    with open(market_path, "w", encoding="utf-8") as f:
                        json.dump(market_data, f)
                    engine._maybe_send_eddn(ev_ok, ctx, tmpdir, cfg)
                    self.assertEqual(len(captured), 2)
                    self.assertEqual(captured[1]["message"]["commodities"][0]["stock"], 90)
            finally:
                engine._stop_event.set()

    def test_journal1_stripping_and_missing_location_block(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = {"eddn_enabled": True}
            engine = CommunitySyncEngine(app_version="2.4.0", config=cfg)
            try:
                ctx = {"cmdr": "Tester", "gameversion": "4.5.0.0", "gamebuild": "r337337/r0", "odyssey": True, "horizons": True}
                captured = []

                def fake_urlopen(req, timeout=15):
                    captured.append(json.loads(req.data.decode("utf-8")))
                    return _FakeResp(200, "OK")

                with patch("community_sync.urllib.request.urlopen", side_effect=fake_urlopen):
                    # Missing StarPos/SystemAddress -> blocked
                    engine._maybe_send_eddn(
                        {"event": "FSDJump", "timestamp": "2026-12-14T05:00:00Z", "StarSystem": "Sol"},
                        ctx,
                        tmpdir,
                        cfg,
                    )
                    self.assertEqual(len(captured), 0)

                    # Full FSDJump with personal & nested _Localised fields -> stripped cleanly
                    engine._maybe_send_eddn(
                        {
                            "event": "FSDJump",
                            "timestamp": "2026-12-14T05:00:00Z",
                            "StarSystem": "Sol",
                            "SystemAddress": 10477373803,
                            "StarPos": [0.0, 0.0, 0.0],
                            "FuelLevel": 24.5,
                            "JumpDist": 12.3,
                            "Latitude": 1.23,
                            "Longitude": 4.56,
                            "Bounty": 500,
                            "Fines": 100,
                            "OnFoot": False,
                            "InSRV": False,
                            "ActiveState": "Boom",
                            "SystemAllegiance": "Federation",
                            "SystemEconomy_Localised": "Service",
                            "Factions": [
                                {
                                    "Name": "Mother Gaia",
                                    "ActiveState": "Boom",
                                    "FactionState": "Boom",
                                    "MyReputation": 100.0,
                                    "HomeSystem": "Sol",
                                    "HappiestSystem": True,
                                    "SquadronFaction": True,
                                    "Government_Localised": "Democracy",
                                }
                            ],
                        },
                        ctx,
                        tmpdir,
                        cfg,
                    )
                self.assertEqual(len(captured), 1)
                msg = captured[0]["message"]
                for k in ("FuelLevel", "JumpDist", "Latitude", "Longitude", "Bounty", "Fines", "OnFoot", "InSRV", "ActiveState", "SystemEconomy_Localised"):
                    self.assertNotIn(k, msg)
                faction = msg["Factions"][0]
                self.assertEqual(faction["ActiveState"], "Boom")
                for fk in ("MyReputation", "HomeSystem", "HappiestSystem", "SquadronFaction", "Government_Localised"):
                    self.assertNotIn(fk, faction)
            finally:
                engine._stop_event.set()

    def test_approachsettlement_codexentry_shipyard_and_outfitting(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = {"eddn_enabled": True}
            engine = CommunitySyncEngine(app_version="2.4.0", config=cfg)
            try:
                ctx = {"cmdr": "Tester", "gameversion": "4.5.0.0", "gamebuild": "r337337/r0", "odyssey": True, "horizons": True}
                captured = []

                def fake_urlopen(req, timeout=15):
                    captured.append(json.loads(req.data.decode("utf-8")))
                    return _FakeResp(200, "OK")

                with patch("community_sync.urllib.request.urlopen", side_effect=fake_urlopen):
                    # ApproachSettlement keeps Latitude & Longitude
                    engine._maybe_send_eddn(
                        {
                            "event": "ApproachSettlement",
                            "timestamp": "2026-12-14T05:00:00Z",
                            "StarSystem": "Sol",
                            "SystemAddress": 10477373803,
                            "StarPos": [0.0, 0.0, 0.0],
                            "BodyID": 5,
                            "BodyName": "Earth",
                            "Name": "Abraham Lincoln",
                            "Name_Localised": "Abraham Lincoln",
                            "Latitude": 12.34,
                            "Longitude": 56.78,
                        },
                        ctx,
                        tmpdir,
                        cfg,
                    )
                    # CodexEntry strips VoucherAmount, IsNewEntry, NewTraitsDiscovered
                    engine._maybe_send_eddn(
                        {
                            "event": "CodexEntry",
                            "timestamp": "2026-12-14T05:00:00Z",
                            "System": "Sol",
                            "SystemAddress": 10477373803,
                            "StarPos": [0.0, 0.0, 0.0],
                            "Region": "$Codex_RegionName_18;",
                            "Region_Localised": "Inner Orion Spur",
                            "Category": "$Codex_Category_Biology;",
                            "SubCategory": "$Codex_SubCategory_Organic_Structures;",
                            "Name": "$Codex_Ent_BarkMounds_Name;",
                            "VoucherAmount": 50000,
                            "IsNewEntry": True,
                            "NewTraitsDiscovered": True,
                        },
                        ctx,
                        tmpdir,
                        cfg,
                    )
                    # Shipyard normalizes $adder_name; -> adder
                    with open(os.path.join(tmpdir, "Shipyard.json"), "w", encoding="utf-8") as f:
                        json.dump(
                            {
                                "timestamp": "2026-12-14T05:00:00Z",
                                "MarketID": 123,
                                "StationName": "Jameson",
                                "StarSystem": "Shinrarta Dezhra",
                                "PriceList": [{"ShipType": "$adder_name;"}],
                            },
                            f,
                        )
                    engine._maybe_send_eddn({"event": "Shipyard", "MarketID": 123}, ctx, tmpdir, cfg)

                    # Outfitting keeps only Int_/Hpt_/Armour_
                    with open(os.path.join(tmpdir, "Outfitting.json"), "w", encoding="utf-8") as f:
                        json.dump(
                            {
                                "timestamp": "2026-12-14T05:00:00Z",
                                "MarketID": 123,
                                "StationName": "Jameson",
                                "StarSystem": "Shinrarta Dezhra",
                                "Items": [{"Name": "Int_Hyperdrive_Size5_Class5"}, {"Name": "Decal_Something"}],
                            },
                            f,
                        )
                    engine._maybe_send_eddn({"event": "Outfitting", "MarketID": 123}, ctx, tmpdir, cfg)

                self.assertEqual(len(captured), 4)
                self.assertEqual(captured[0]["message"]["Latitude"], 12.34)
                self.assertEqual(captured[0]["message"]["Longitude"], 56.78)
                self.assertNotIn("Name_Localised", captured[0]["message"])
                for k in ("VoucherAmount", "IsNewEntry", "NewTraitsDiscovered", "Region_Localised"):
                    self.assertNotIn(k, captured[1]["message"])
                self.assertEqual(captured[2]["message"]["ships"], ["adder"])
                self.assertEqual(captured[3]["message"]["modules"], ["Int_Hyperdrive_Size5_Class5"])
            finally:
                engine._stop_event.set()

    def test_preflight_validator_blocks_empty_economies(self):
        ok, reason = _validate_eddn_payload(
            "https://eddn.edcd.io/schemas/commodity/3",
            {
                "$schemaRef": "https://eddn.edcd.io/schemas/commodity/3",
                "header": {
                    "uploaderID": "Tester",
                    "softwareName": "EDLogistics",
                    "softwareVersion": "2.4.0",
                    "gameversion": "4.5.0.0",
                    "gamebuild": "r337337/r0",
                },
                "message": {
                    "systemName": "Sol",
                    "stationName": "Galileo",
                    "marketId": 123,
                    "timestamp": "2026-12-14T05:00:00Z",
                    "horizons": True,
                    "odyssey": True,
                    "economies": [],
                    "commodities": [{"name": "steel"}],
                },
            },
        )
        self.assertFalse(ok)
        self.assertIn("economies", reason)

    def test_ananke_v1_batch_and_pii_sanitization(self):
        from community_sync import ANANKE_EDMC_BATCH_URL, ANANKE_HEALTH_URL, sanitize_ananke_payload

        cleaned = sanitize_ananke_payload({
            "name": "Sol",
            "Commander": "SecretCMDR",
            "FID": "F123456",
            "Credits": 999999,
            "SystemSecurity_Localised": "High Security",
            "factions": [{"Name": "Mother Gaia", "MyReputation": 100.0}],
        })
        self.assertEqual(cleaned["name"], "Sol")
        self.assertNotIn("Commander", cleaned)
        self.assertNotIn("FID", cleaned)
        self.assertNotIn("Credits", cleaned)
        self.assertNotIn("SystemSecurity_Localised", cleaned)
        self.assertNotIn("MyReputation", cleaned["factions"][0])

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = {"ananke_enabled": True, "ananke_api_key": "test-ananke-key"}
            engine = CommunitySyncEngine(app_version="2.5", config=cfg)
            try:
                ctx = {
                    "cmdr": "Tester",
                    "gameversion": "4.5.0.0",
                    "gamebuild": "r337337/r0",
                    "odyssey": True,
                    "horizons": True,
                    "system_name": "Sol",
                    "system_address": 10477373803,
                    "star_pos": [0.0, 0.0, 0.0],
                }
                engine._buffer_ananke_event(
                    {
                        "event": "FSDJump",
                        "timestamp": "2026-12-20T12:00:00Z",
                        "StarSystem": "Sol",
                        "SystemAddress": 10477373803,
                        "StarPos": [0.0, 0.0, 0.0],
                        "Population": 22780919531,
                        "Commander": "Tester",
                    },
                    ctx,
                    tmpdir,
                    cfg,
                )
                engine._buffer_ananke_event(
                    {
                        "event": "Scan",
                        "timestamp": "2026-12-20T12:00:05Z",
                        "StarSystem": "Sol",
                        "SystemAddress": 10477373803,
                        "BodyID": 3,
                        "BodyName": "Earth",
                        "PlanetClass": "Earthlike body",
                        "MassEM": 1.0,
                        "SemiMajorAxis": 149598023000.0,
                    },
                    ctx,
                    tmpdir,
                    cfg,
                )
                engine._buffer_ananke_event(
                    {
                        "event": "ProspectedAsteroid",
                        "timestamp": "2026-12-20T12:00:10Z",
                        "Content": "High",
                        "Materials": [{"Name": "Tritium", "Proportion": 32.5}],
                    },
                    ctx,
                    tmpdir,
                    cfg,
                )

                posts = []

                def fake_urlopen(req, timeout=15):
                    if req.full_url == ANANKE_HEALTH_URL:
                        return _FakeResp(200, json.dumps({"status": "ok", "version": "1.1.0"}))
                    posts.append((req.full_url, dict(req.header_items()), json.loads(req.data.decode("utf-8"))))
                    return _FakeResp(200, json.dumps({"ok": True}))

                with patch("community_sync.urllib.request.urlopen", side_effect=fake_urlopen):
                    engine._flush_ananke_batches()

                self.assertEqual(len(posts), 1)
                url, headers, body = posts[0]
                self.assertEqual(url, ANANKE_EDMC_BATCH_URL)
                self.assertEqual(headers.get("X-api-key"), "test-ananke-key")
                self.assertIsInstance(body, list)
                self.assertEqual(body[0]["id64"], 10477373803)
                self.assertEqual(body[0]["bodies"][0]["name"], "Earth")
                self.assertEqual(body[0]["bodies"][0]["semiMajorAxis"], 149598023000.0)
                self.assertNotIn("prospecting", body[0])
                self.assertEqual(engine.get_status()["ananke_sent"], 1)
            finally:
                engine._stop_event.set()

    def test_ananke_v2_probe_and_404_fallback(self):
        import urllib.error
        from community_sync import ANANKE_EDMC_BATCH_URL, ANANKE_HEALTH_URL, ANANKE_V2_INGEST_URL

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = {"ananke_enabled": True, "ananke_api_key": "k"}
            engine = CommunitySyncEngine(app_version="2.5", config=cfg)
            try:
                ctx = {
                    "cmdr": "Tester",
                    "gameversion": "4.5.0.0",
                    "gamebuild": "r337337/r0",
                    "system_name": "Sol",
                    "system_address": 10477373803,
                    "star_pos": [0.0, 0.0, 0.0],
                }
                engine._buffer_ananke_event(
                    {
                        "event": "ColonisationConstructionDepot",
                        "timestamp": "2026-12-20T12:05:00Z",
                        "MarketID": 555,
                        "ConstructionProgress": 0.42,
                        "ResourcesRequired": [{"Name": "$steel_name;", "RequiredAmount": 100, "ProvidedAmount": 42}],
                    },
                    ctx,
                    tmpdir,
                    cfg,
                )

                calls = []

                def fake_urlopen(req, timeout=15):
                    calls.append(req.full_url)
                    if req.full_url == ANANKE_HEALTH_URL:
                        return _FakeResp(200, json.dumps({"status": "ok", "version": "2.0.0", "superIngest": True}))
                    if req.full_url == ANANKE_V2_INGEST_URL:
                        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
                    return _FakeResp(200, json.dumps({"ok": True}))

                with patch("community_sync.urllib.request.urlopen", side_effect=fake_urlopen):
                    engine._flush_ananke_batches()

                self.assertEqual(calls, [ANANKE_HEALTH_URL, ANANKE_V2_INGEST_URL, ANANKE_EDMC_BATCH_URL])
                self.assertEqual(engine.get_status()["ananke_protocol"], "v1-edmc-batch")
                self.assertEqual(engine.get_status()["ananke_sent"], 1)
            finally:
                engine._stop_event.set()


if __name__ == "__main__":
    unittest.main()
