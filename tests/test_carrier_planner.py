import unittest

import carrier_planner


class TestCarrierPlanner(unittest.TestCase):
    def test_build_type_cost_lookup(self):
        comms, disp, total = carrier_planner.get_build_type_commodities("no_truss")
        self.assertGreater(total, 40000)
        self.assertIn("steel", comms)
        self.assertIn("Coriolis", disp)

    def test_rule1_multi_builds_same_body_one_carrier(self):
        builds = [
            {"site_id": "s1", "build_name": "Hub A", "build_type": "outpost", "body_num": 3, "body_name": "B 3", "commodities": {"steel": 6000, "titanium": 4000}},
            {"site_id": "s2", "build_name": "Hub B", "build_type": "outpost", "body_num": 3, "body_name": "B 3", "commodities": {"steel": 5000, "aluminium": 5000}},
        ]
        carriers = [
            {"callsign": "AAA-111", "name": "Carrier A", "is_squadron": False, "max_capacity": 25000},
            {"callsign": "BBB-222", "name": "Carrier B", "is_squadron": False, "max_capacity": 25000},
        ]
        res = carrier_planner.plan_carrier_loads("Eorl Auwsy Test", builds, carriers)
        self.assertEqual(len(res["slots"]), 1)
        slot = res["slots"][0]
        self.assertEqual(slot["total_tons"], 20000)
        self.assertEqual(len(slot["builds"]), 2)
        self.assertFalse(slot["multi_body_warning"])
        self.assertEqual(slot["mission_name"], "Eorl Auwsy Test Carrier 01 Body B 3")

    def test_rule4_never_combines_different_bodies(self):
        builds = [
            {"site_id": "s1", "build_name": "Hub A", "build_type": "outpost", "body_num": 1, "body_name": "B 1", "commodities": {"steel": 8000}},
            {"site_id": "s2", "build_name": "Hub B", "build_type": "outpost", "body_num": 2, "body_name": "B 2", "commodities": {"steel": 8000}},
        ]
        carriers = [
            {"callsign": "AAA-111", "name": "Carrier A", "is_squadron": False, "max_capacity": 25000},
            {"callsign": "BBB-222", "name": "Carrier B", "is_squadron": False, "max_capacity": 25000},
        ]
        res = carrier_planner.plan_carrier_loads("TestSys", builds, carriers)
        self.assertEqual(len(res["slots"]), 2)
        for sl in res["slots"]:
            self.assertEqual(len(sl["builds"]), 1)
            self.assertFalse(sl["multi_body_warning"])

    def test_rule3_large_build_prefers_squadron_and_balances_commodities(self):
        comms = {
            "steel": 30000,
            "cmmcomposite": 20000,
            "aluminium": 15000,
            "titanium": 10000,
            "polymers": 500,
            "water": 400,
            "copper": 300,
            "semiconductors": 200,
            "superconductors": 150,
            "powergenerators": 100,
        }
        builds = [
            {"site_id": "s1", "build_name": "Big Port", "build_type": "orbs", "body_num": 4, "body_name": "TestSys C 4", "commodities": comms},
        ]
        carriers = [
            {"callsign": "REG-111", "name": "Regular 1", "is_squadron": False, "max_capacity": 25000},
            {"callsign": "SFC-111", "name": "Squadron 1", "is_squadron": True, "max_capacity": 60000},
            {"callsign": "REG-222", "name": "Regular 2", "is_squadron": False, "max_capacity": 25000},
        ]
        res = carrier_planner.plan_carrier_loads("TestSys", builds, carriers)
        self.assertGreaterEqual(len(res["slots"]), 2)
        self.assertEqual(res["slots"][0]["callsign"], "SFC-111")
        for sl in res["slots"]:
            self.assertFalse(sl["over_capacity_warning"])
        # Verify total sum across all slots equals original build commodities
        totals = {}
        for sl in res["slots"]:
            for k, v in sl["commodities"].items():
                totals[k] = totals.get(k, 0) + v
        self.assertEqual(totals, comms)

    def test_bodies_match(self):
        self.assertTrue(carrier_planner.bodies_match("Eorl Auwsy BE-T d3-1975 C 7 d", "C 7 d", "Eorl Auwsy BE-T d3-1975"))
        self.assertFalse(carrier_planner.bodies_match("Eorl Auwsy BE-T d3-1975 C 7 e", "C 7 d", "Eorl Auwsy BE-T d3-1975"))

    def test_virtual_carrier_planner_unassigned_manifests(self):
        builds = [
            {"site_id": "s1", "build_name": "Small 1", "build_type": "outpost", "body_num": 1, "body_name": "B 1", "commodities": {"steel": 8000}},
            {"site_id": "s2", "build_name": "Huge Port", "build_type": "orbs", "body_num": 2, "body_name": "B 2", "commodities": {"steel": 50000, "cmmcomposite": 30000, "aluminium": 20000}},
            {"site_id": "s3", "build_name": "Small 2", "build_type": "outpost", "body_num": 1, "body_name": "B 1", "commodities": {"titanium": 9000}},
        ]
        res = carrier_planner.plan_virtual_carrier_loads("TestSys", builds, fc_capacity=25000, sfc_capacity=60000)
        slots = res["slots"]
        self.assertEqual(len(slots), 3)
        for sl in slots:
            self.assertEqual(sl["callsign"], "")
            self.assertEqual(sl["carrier_name"], "Awaiting Carrier Assignment")
        # First slot (in build order) starts with Small 1 and packs same-body Small 2 into 1 FC (17,000 <= 25,000)
        self.assertEqual(slots[0]["slot_type"], "FC")
        self.assertEqual(len(slots[0]["builds"]), 2)
        # Huge Port (100,000 t) follows in build order across SFCs (60,000 + 60,000)
        self.assertEqual(slots[1]["slot_type"], "SFC")
        self.assertEqual(slots[2]["slot_type"], "SFC")

    def test_max_build_gap_splits_distant_same_body_builds(self):
        builds = [
            {"build_num": 1, "site_id": "s1", "build_name": "Quebec Papa", "build_type": "outpost", "body_num": 1, "body_name": "B 1", "commodities": {"steel": 5000}},
            {"build_num": 2, "site_id": "s2", "build_name": "Xray November", "build_type": "outpost", "body_num": 1, "body_name": "B 1", "commodities": {"steel": 5000}},
            # 8 builds between #2 and #11 on Body 2
            *[
                {"build_num": n, "site_id": f"m{n}", "build_name": f"Mid {n}", "build_type": "outpost", "body_num": 2, "body_name": "B 2", "commodities": {"steel": 20000}}
                for n in range(3, 11)
            ],
            {"build_num": 11, "site_id": "s11", "build_name": "Oscar Papa", "build_type": "outpost", "body_num": 1, "body_name": "B 1", "commodities": {"steel": 5000}},
        ]
        res = carrier_planner.plan_virtual_carrier_loads("TestSys", builds, fc_capacity=25000, sfc_capacity=60000, max_build_gap=5)
        slots = res["slots"]
        # Slot 0 has Quebec Papa (#1) + Xray November (#2)
        self.assertEqual([b["build_num"] for b in slots[0]["builds"]], [1, 2])
        self.assertFalse(slots[0]["build_gap_warning"])
        # Oscar Papa (#11) is 8 builds after #2 (> max_build_gap=5), so it moves to its own carrier slot
        oscar_slot = next(sl for sl in slots if any(b["build_name"] == "Oscar Papa" for b in sl["builds"]))
        self.assertEqual([b["build_num"] for b in oscar_slot["builds"]], [11])

    def test_csv_export_and_import_roundtrip(self):
        slots = [
            {
                "slot_num": 1,
                "slot_type": "SFC",
                "is_squadron": True,
                "mission_url": "",
                "builds": [{"build_num": 1, "build_name": "Primary 3 e", "build_type": "apollo"}],
                "commodities": {"steel": 53723},
            },
            {
                "slot_num": 7,
                "slot_type": "FC",
                "is_squadron": False,
                "mission_url": "",
                "builds": [
                    {"build_num": 2, "build_name": "QP 3", "build_type": "soter"},
                    {"build_num": 3, "build_name": "XN 3", "build_type": "ichnaea"},
                ],
                "commodities": {"aluminium": 2355, "cmmcomposite": 183},
            },
        ]
        disp_map = {"steel": "Steel", "aluminium": "Aluminium", "cmmcomposite": "CMM Composite"}
        csv_text = carrier_planner.export_plan_csv(slots, display_name_map=disp_map)
        self.assertIn("Carrier Name & Callsign,Raven Link,Build Number & Types,Required Commodities", csv_text)
        self.assertIn("SFC 53,723 t", csv_text)
        self.assertIn("C07\n2 QP 3 (soter)\n3 XN 3 (ichnaea)", csv_text)
        self.assertIn("Steel 53,723", csv_text)

        imported = carrier_planner.import_plan_csv(csv_text, system_name="Shrogaae VO-R d4-1909")
        self.assertEqual(len(imported["slots"]), 2)
        self.assertEqual(imported["slots"][0]["slot_type"], "SFC")
        self.assertEqual(imported["slots"][0]["commodities"]["steel"], 53723)
        self.assertEqual(imported["slots"][1]["slot_num"], 7)
        self.assertEqual(len(imported["slots"][1]["builds"]), 2)
        self.assertEqual(imported["slots"][1]["commodities"]["cmmcomposite"], 183)


if __name__ == "__main__":
    unittest.main()
