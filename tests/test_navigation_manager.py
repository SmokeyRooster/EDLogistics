import tempfile
import unittest

from navigation_manager import NavigationManager


class TestNavigationManagerCmdrSystemTracking(unittest.TestCase):
    def test_case_insensitive_cmdr_resolution_and_system_tracking(self):
        with tempfile.TemporaryDirectory() as tmp:
            nm = NavigationManager(data_dir=tmp)
            nm.on_journal_event(
                {
                    "event": "Location",
                    "timestamp": "2026-12-20T10:00:00Z",
                    "StarSystem": "Sol",
                },
                cmdr_name="SmokeyRooster",
                is_live=True,
            )
            nm.set_active_cmdr("SMOKEYROOSTER")
            st = nm.get_state()
            self.assertEqual(st["neutron"]["active_cmdr"], "SmokeyRooster")
            self.assertEqual(st["neutron"]["telemetry"]["system"], "Sol")

    def test_carrier_jump_and_docked_update_system(self):
        with tempfile.TemporaryDirectory() as tmp:
            nm = NavigationManager(data_dir=tmp)
            nm.set_active_cmdr("CMDR One")
            nm.on_journal_event(
                {
                    "event": "CarrierJump",
                    "timestamp": "2026-12-20T10:05:00Z",
                    "StarSystem": "Colonia",
                    "Docked": True,
                },
                cmdr_name="CMDR One",
                is_live=True,
            )
            self.assertEqual(nm.get_state()["neutron"]["telemetry"]["system"], "Colonia")

            nm.on_journal_event(
                {
                    "event": "Docked",
                    "timestamp": "2026-12-20T10:10:00Z",
                    "StarSystem": "Jaques",
                    "StationName": "Jaques Station",
                },
                cmdr_name="CMDR One",
                is_live=True,
            )
            self.assertEqual(nm.get_state()["neutron"]["telemetry"]["system"], "Jaques")

    def test_historical_seed_does_not_overwrite_newer_live_system(self):
        with tempfile.TemporaryDirectory() as tmp:
            nm = NavigationManager(data_dir=tmp)
            nm.set_active_cmdr("CMDR One")
            nm.on_journal_event(
                {
                    "event": "FSDJump",
                    "timestamp": "2026-12-20T11:00:00Z",
                    "StarSystem": "New System",
                },
                cmdr_name="CMDR One",
                is_live=True,
            )
            # Simulate background historical seeding reading an older journal entry
            nm.on_journal_event(
                {
                    "event": "Location",
                    "timestamp": "2026-12-20T09:00:00Z",
                    "StarSystem": "Old System",
                },
                cmdr_name="CMDR One",
                is_live=False,
            )
            self.assertEqual(nm.get_state()["neutron"]["telemetry"]["system"], "New System")

    def test_multi_cmdr_isolation_and_switching(self):
        with tempfile.TemporaryDirectory() as tmp:
            nm = NavigationManager(data_dir=tmp)
            nm.on_journal_event(
                {"event": "FSDJump", "timestamp": "2026-12-20T10:00:00Z", "StarSystem": "Alpha"},
                cmdr_name="CMDR A",
                is_live=True,
            )
            nm.on_journal_event(
                {"event": "FSDJump", "timestamp": "2026-12-20T10:01:00Z", "StarSystem": "Beta"},
                cmdr_name="CMDR B",
                is_live=True,
            )
            nm.set_active_cmdr("CMDR A")
            self.assertEqual(nm.get_state()["neutron"]["telemetry"]["system"], "Alpha")
            nm.set_active_cmdr("CMDR B")
            self.assertEqual(nm.get_state()["neutron"]["telemetry"]["system"], "Beta")

    def test_colonization_csv_export_and_import_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            nm = NavigationManager(data_dir=tmp)
            cid = nm.active_chain_id
            with nm.lock:
                nm.chains[cid]["systems"] = [
                    {
                        "name": "Sol",
                        "scouted": True,
                        "primary_body": "3",
                        "primary_body_ls": 500.0,
                        "notes": "Start hub",
                        "hub": True,
                        "ly500": False,
                        "star_primary": False,
                    },
                    {
                        "name": "Alpha Centauri",
                        "scouted": False,
                        "primary_body": "",
                        "primary_body_ls": None,
                        "notes": "Next hop",
                        "hub": False,
                        "ly500": True,
                        "star_primary": True,
                    },
                ]
            csv_text = nm.export_colonization_csv()
            nm.create_chain("Roundtrip Target")
            res = nm.import_colonization_csv(csv_text)
            self.assertTrue(res["ok"])
            self.assertEqual(res["count"], 2)
            systems = res["state"]["active_chain"]["systems"]
            self.assertEqual(systems[0]["name"], "Sol")
            self.assertTrue(systems[0]["scouted"])
            self.assertTrue(systems[0]["hub"])
            self.assertEqual(systems[0]["primary_body"], "3")
            self.assertEqual(systems[0]["primary_body_ls"], 500.0)
            self.assertEqual(systems[0]["notes"], "Start hub")
            self.assertEqual(systems[1]["name"], "Alpha Centauri")
            self.assertTrue(systems[1]["ly500"])
            self.assertTrue(systems[1]["star_primary"])


if __name__ == "__main__":
    unittest.main()
