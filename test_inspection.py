"""检测站应用的领域规则与接续/交件测试。"""

import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from device_feed import DeviceFeed, load_messages
from inspection import (
    InspectionStation,
    LaneBoard,
    STATUS_BORDERLINE,
    STATUS_FAIL,
    STATUS_MISSING,
    STATUS_PASS,
    USE_REGISTRATION,
    USE_ROAD,
    load_site,
    replay,
    run_feed,
)

SITE_PATH = "fixtures/site.json"
TRACE_PATH = "fixtures/shift.ndjson"


def station_through(cursor, site=None):
    """回放合成班次到指定 cursor（含），返回站点。"""
    station = InspectionStation(copy.deepcopy(site or load_site(SITE_PATH)))
    for message in load_messages(TRACE_PATH):
        if message["cursor"] > cursor:
            break
        station.handle_message(message)
    return station


def envelope(cursor, run, vin, version, width, height, at_s, zone="portal"):
    return {"cursor": cursor, "device": "portal", "event": "opening",
            "payload": {"run": run, "vin": vin, "version": version,
                        "width_mm": width, "height_mm": height, "at_s": at_s}}


class WeightCombinationTests(unittest.TestCase):
    def test_complete_run_combines_readings_with_uncertainty(self):
        station = station_through(7)  # R1 两轮完整
        evidence = station.weights[-1]
        self.assertTrue(evidence.complete)
        self.assertEqual(evidence.wheels, [1, 2])
        self.assertEqual(evidence.nominal_kg, 6900)
        # 误差按各轮位不确定度线性合成：20 + 30 = 50。
        self.assertEqual((evidence.low_kg, evidence.high_kg), (6850, 6950))
        self.assertEqual(evidence.status, STATUS_PASS)
        self.assertEqual(evidence.version, 1)

    def test_gross_evidence_is_bound_to_current_mount_version(self):
        station = replay(TRACE_PATH, SITE_PATH)
        r3 = next(e for e in station.weights if e.run == "R3")
        self.assertEqual(r3.version, 2)
        self.assertEqual((r3.nominal_kg, r3.low_kg, r3.high_kg), (7450, 7400, 7500))

    def test_single_axle_run_is_deficient_until_superseded(self):
        station = station_through(19)  # R2 只有第一轮读数，R3 建立时把 R2 物化为待补
        r2 = next(e for e in station.weights if e.run == "R2")
        self.assertFalse(r2.complete)
        self.assertEqual(r2.status, STATUS_MISSING)
        self.assertIn("仅观测到 [1]", r2.detail)
        # v2 换箱后没有任何当前构型的完整称重，办理依据只能挂待补（R1 已因换箱失效）。
        gross = station._gross_item("V05")
        self.assertEqual(gross["status"], STATUS_MISSING)
        self.assertIn("R2", gross["detail"])
        # 完整趟次 R3 接续后，R2 的称重旧缺项不再挂账（门架 portal:R2 的外廓待补另计）。
        full = replay(TRACE_PATH, SITE_PATH)
        weight_runs = [d.get("run") for d in full.open_deficiencies() if d["kind"] == "gross"]
        self.assertNotIn("R2", weight_runs)

    def test_gross_fail_when_error_interval_never_below_limit(self):
        site = load_site(SITE_PATH)
        site["models"]["N2"]["gross_kg"] = 6800  # R1 区间 [6850,6950] 全部超限
        station = station_through(7, site)
        self.assertEqual(station.weights[-1].status, STATUS_FAIL)

    def test_gross_borderline_when_error_interval_straddles_limit(self):
        site = load_site(SITE_PATH)
        site["models"]["N2"]["gross_kg"] = 6900  # R1 区间 [6850,6950] 跨限值
        station = station_through(7, site)
        self.assertEqual(station.weights[-1].status, STATUS_BORDERLINE)


class AlternateSiteTests(unittest.TestCase):
    def test_another_model_and_lane_configuration_runs_without_code_change(self):
        site = {
            "models": {"M3": {"axles": 3, "gross_kg": 12000,
                              "road_width_mm": 2500, "registration_width_mm": 2550,
                              "change_invalidates": {"box": ["envelope"],
                                                      "battery": ["gross"],
                                                      "axle": ["gross", "axle"]}}},
            "vehicles": {"V9": {"model": "M3", "chassis": "C9"},
                         "V10": {"model": "M3", "chassis": "C10"}},
            "lanes": {"main": ["gate", "scale", "frame"], "side": ["frame"]},
            "device_channels": ["checker", "desk", "lane", "portal", "scale"],
        }
        station = InspectionStation(site)
        station.handle_message({"cursor": 1, "device": "checker", "event": "mount",
                                "payload": {"vin": "V9", "chassis": "C9", "box": "BX",
                                            "axles": "3x", "battery": "E", "version": 1}})
        station.handle_message({"cursor": 2, "device": "lane", "event": "ack",
                                "payload": {"ticket": "W", "run": "R", "vin": "V9",
                                            "lane": "main", "direction": "out"}})
        for wheel, reading in ((1, 4000), (2, 4000), (3, 3500)):
            station.handle_message({"cursor": 2 + wheel, "device": "scale", "event": "axle",
                                    "payload": {"run": "R", "wheel": wheel,
                                                "reading_kg": reading, "uncertainty_kg": 25}})
        station.handle_message({"cursor": 6, "device": "scale", "event": "complete",
                                "payload": {"run": "R", "wheels": [1, 2, 3]}})
        evidence = station.weights[-1]
        self.assertEqual((evidence.wheels, evidence.nominal_kg), ([1, 2, 3], 11500))
        self.assertEqual((evidence.low_kg, evidence.high_kg), (11425, 11575))
        self.assertEqual(evidence.status, STATUS_PASS)
        # 换箱只使外廓失效，称重仍可沿用；轴型证明同样不受影响。
        station.handle_message({"cursor": 7, "device": "checker", "event": "mount",
                                "payload": {"vin": "V9", "chassis": "C9", "box": "BX2",
                                            "axles": "3x", "battery": "E", "version": 2}})
        self.assertTrue(station._is_reusable("V9", "gross", 1, 2)[0])
        self.assertFalse(station._is_reusable("V9", "envelope", 1, 2)[0])
        self.assertEqual(station._axle_item("V9")["status"], STATUS_PASS)
        # 新车道拓扑由配置直接生效，frame 是两线共用区段，另一辆车不得进入。
        decision = station.board.decide("V10", "side", "in")
        self.assertFalse(decision["allowed"])
        self.assertEqual(decision["conflicts"][0]["zone"], "frame")
        self.assertEqual(decision["conflicts"][0]["reason"], "oncoming_traffic")


class PortalEnvelopeTests(unittest.TestCase):
    def test_opening_inside_selfcheck_window_uses_reference(self):
        station = station_through(16)
        evidence = station.envelopes[-1]
        self.assertEqual(evidence.selfcheck_reference, "g3")
        self.assertEqual(evidence.status, STATUS_BORDERLINE)

    def test_opening_outside_selfcheck_window_must_be_retaken(self):
        station = station_through(15)  # 只有自检，有效窗 [75,150]
        station.handle_message(envelope(900, "RX", "V05", 2, [2400, 2450], [2700, 2750], 160))
        evidence = station.envelopes[-1]
        self.assertIsNone(evidence.selfcheck_reference)
        self.assertEqual(evidence.status, STATUS_MISSING)
        item = station._envelope_item("V05", USE_ROAD)
        self.assertEqual(item["status"], STATUS_MISSING)

    def test_width_threshold_borderline_vs_clear_pass(self):
        station = replay(TRACE_PATH, SITE_PATH)
        road = station._envelope_item("V05", USE_ROAD)       # 阈值 2470 被 [2460,2480] 跨越
        registration = station._envelope_item("V05", USE_REGISTRATION)
        self.assertEqual(road["status"], STATUS_BORDERLINE)
        self.assertEqual(registration["status"], STATUS_PASS)


class ConfigurationRuleTests(unittest.TestCase):
    def test_box_change_invalidates_gross_and_envelope(self):
        station = station_through(9)  # v2 换箱后
        reusable, note = station._is_reusable("V05", "gross", 1, 2)
        self.assertFalse(reusable)
        self.assertIn("box", note)
        reusable, _ = station._is_reusable("V05", "envelope", 1, 2)
        self.assertFalse(reusable)

    def test_battery_change_invalidates_only_gross(self):
        station = replay(TRACE_PATH, SITE_PATH)  # v3 换电池
        reusable_gross, _ = station._is_reusable("V05", "gross", 2, 3)
        reusable_envelope, _ = station._is_reusable("V05", "envelope", 2, 3)
        self.assertFalse(reusable_gross)
        self.assertTrue(reusable_envelope)
        gross = station._gross_item("V05")
        self.assertEqual(gross["status"], STATUS_MISSING)  # 当前构型缺可复用重量
        self.assertEqual(gross["stale_evidence"], "scale2:R3")
        self.assertIn("重新称重", gross["detail"])
        # 门架外廓不受电池更换影响，仍可沿用。
        self.assertEqual(station._envelope_item("V05", USE_ROAD)["status"], STATUS_BORDERLINE)

    def test_axle_proof_survives_box_and_battery_changes(self):
        station = replay(TRACE_PATH, SITE_PATH)
        axle = station._axle_item("V05")
        self.assertEqual(axle["status"], STATUS_PASS)
        self.assertEqual(axle["version"], 3)

    def test_axle_change_invalidates_gross_and_axle_proof(self):
        site = load_site(SITE_PATH)
        station = InspectionStation(site)
        station.handle_message({"cursor": 1, "device": "checker", "event": "mount",
                                "payload": {"vin": "V06", "chassis": "C6", "box": "BX-1",
                                            "axles": "2x", "battery": "E1", "version": 1}})
        station.handle_message({"cursor": 2, "device": "checker", "event": "mount",
                                "payload": {"vin": "V06", "chassis": "C6", "box": "BX-1",
                                            "axles": "3x", "battery": "E1", "version": 2}})
        self.assertFalse(station._is_reusable("V06", "gross", 1, 2)[0])
        self.assertFalse(station._is_reusable("V06", "axle", 1, 2)[0])
        self.assertEqual(station._axle_item("V06")["status"], STATUS_FAIL)

    def test_ledger_update_alone_does_not_revive_weight(self):
        station = replay(TRACE_PATH, SITE_PATH)
        gross = station._gross_item("V05")
        self.assertEqual(gross["status"], STATUS_MISSING)
        self.assertEqual(gross["stale_evidence"], "scale2:R3")
        self.assertIn("重新称重", gross["detail"])


class LaneBoardTests(unittest.TestCase):
    def test_offline_reader_blocks_transfer_and_recovers(self):
        station = station_through(14)  # merge 读头断线期间的换线请求
        decision = station.board.decisions[-1]
        self.assertFalse(decision["allowed"])
        self.assertEqual(decision["reason"], "reader_offline")
        self.assertEqual(decision["zones"], ["merge"])
        # 读头恢复后同一换线不再被读头阻挡（此时 long 上 V05 仍占用 merge）。
        station.handle_message({"cursor": 17, "device": "lane", "event": "online",
                                "payload": {"node": "merge", "boot": 5}})
        recovered = station.board.decide("V06", "return", "in")
        self.assertEqual(recovered["reason"], "conflict")
        self.assertEqual(recovered["conflicts"][0]["zone"], "merge")
        self.assertEqual(recovered["conflicts"][0]["reason"], "oncoming_traffic")

    def test_shared_segment_not_handed_to_incompatible_vehicle(self):
        board = LaneBoard({"long": ["entry", "merge", "scale2", "portal", "door"],
                           "return": ["merge", "ramp"]})
        self.assertTrue(board.apply_ack({"ticket": "W", "run": "R", "vin": "V05",
                                         "lane": "long", "direction": "out"})["allowed"])
        decision = board.decide("V06", "return", "in")
        self.assertFalse(decision["allowed"])
        self.assertEqual(decision["conflicts"][0]["holder_vin"], "V05")

    def test_isolated_route_proceeds_while_main_lane_busy(self):
        station = replay(TRACE_PATH, SITE_PATH)
        r4 = next(d for d in station.board.decisions if d.get("run") == "R4")
        self.assertTrue(r4["allowed"])  # portal-b 与 portal 隔离，V06 仍可检
        self.assertEqual(r4["capability"], ["envelope"])

    def test_long_lane_carries_oncoming_constraint(self):
        station = station_through(9)
        decision = station.board.decisions[-1]
        self.assertIn("portal_no_oncoming_traffic", decision["constraints"])

    def test_passage_frees_behind_zones_and_finishes_route(self):
        board = LaneBoard({"short": ["entry", "scale1", "door"]})
        board.apply_ack({"ticket": "W1", "run": "R1", "vin": "V05",
                         "lane": "short", "direction": "out"})
        board.apply_passage({"run": "R1", "zone": "scale1", "direction": "out", "vin": "V05"})
        self.assertNotIn("entry", board.occupancy)
        self.assertIn("scale1", board.occupancy)
        result = board.apply_passage({"run": "R1", "zone": "door", "direction": "out", "vin": "V05"})
        self.assertTrue(result["finished"])
        self.assertEqual(board.occupancy, {})
        self.assertNotIn("R1", board.runs)

    def test_new_run_of_same_vehicle_releases_old_occupancy(self):
        board = LaneBoard({"short": ["entry", "scale1", "door"],
                           "long": ["entry", "merge", "scale2", "portal", "door"]})
        board.apply_ack({"ticket": "W1", "run": "R1", "vin": "V05",
                         "lane": "short", "direction": "out"})
        board.apply_passage({"run": "R1", "zone": "door", "direction": "out", "vin": "V05"})
        board.apply_ack({"ticket": "W2", "run": "R2", "vin": "V05",
                         "lane": "long", "direction": "out"})
        holders = {holder["run"] for holder in board.occupancy.values()}
        self.assertEqual(holders, {"R2"})


class DeskCaseTests(unittest.TestCase):
    def test_two_uses_have_independent_support(self):
        station = station_through(22)  # 证据齐但尚未签件
        status = station.case_status("A5")
        by_use = {entry["use"]: entry for entry in status["uses"]}
        self.assertEqual(by_use[USE_REGISTRATION]["overall"], "issuable")
        self.assertEqual(by_use[USE_ROAD]["overall"], "pending_supplement")

    def test_issued_certificate_keeps_basis_and_gains_review_note(self):
        at_issue = station_through(23)  # CERT5 在 v2 下签出
        entry = next(u for u in at_issue.case_status("A5")["uses"] if u["use"] == USE_REGISTRATION)
        self.assertEqual(entry["overall"], "issued")
        self.assertEqual(entry["review_notes"], [])
        self.assertEqual(entry["basis_version"], 2)

        after_change = replay(TRACE_PATH, SITE_PATH)  # v3 换电池后
        entry = next(u for u in after_change.case_status("A5")["uses"] if u["use"] == USE_REGISTRATION)
        self.assertEqual(entry["overall"], "issued_pending_review")
        self.assertEqual(entry["cert_id"], "CERT5")
        self.assertTrue(entry["review_notes"])
        self.assertIn("CERT5", entry["review_notes"][0])
        self.assertIn("需复核但签件保留", entry["review_notes"][0])

    def test_unsupported_issue_is_rejected(self):
        station = replay(TRACE_PATH, SITE_PATH)
        result = station.handle_message(
            {"cursor": 900, "device": "desk", "event": "issued",
             "payload": {"case": "A5", "use": "road", "id": "ROAD5", "version": 3}})
        self.assertFalse(result["accepted"])
        self.assertEqual(result["reason"], "not_supported")
        self.assertNotIn("road", station.cases["A5"].issued)
        self.assertTrue(station.anomalies)

    def test_issue_for_unrequested_use_rejected(self):
        station = station_through(13)
        result = station.handle_message(
            {"cursor": 901, "device": "desk", "event": "issued",
             "payload": {"case": "A6", "use": "road", "id": "X", "version": 1}})
        self.assertEqual(result["reason"], "use_not_requested")

    def test_case_lists_missing_materials_for_bare_submission(self):
        station = replay(TRACE_PATH, SITE_PATH)
        status = station.case_status("A6")
        kinds = {item["kind"] for item in status["uses"][0]["evaluation"]["items"]}
        self.assertEqual(kinds, {"gross", "envelope", "axle"})
        self.assertTrue(all(item["status"] == STATUS_MISSING
                            for item in status["uses"][0]["evaluation"]["items"]))


class AnomalyTests(unittest.TestCase):
    def test_version_must_increment(self):
        station = InspectionStation(load_site(SITE_PATH))
        station.handle_message({"cursor": 1, "device": "checker", "event": "mount",
                                "payload": {"vin": "V05", "chassis": "C5", "box": "B",
                                            "axles": "2x", "battery": "E", "version": 1}})
        station.handle_message({"cursor": 2, "device": "checker", "event": "mount",
                                "payload": {"vin": "V05", "chassis": "C5", "box": "B",
                                            "axles": "2x", "battery": "E", "version": 9}})
        self.assertTrue(any("版本" in a["reason"] for a in station.anomalies))

    def test_chassis_mismatch_flagged(self):
        station = InspectionStation(load_site(SITE_PATH))
        station.handle_message({"cursor": 1, "device": "checker", "event": "mount",
                                "payload": {"vin": "V05", "chassis": "C9", "box": "B",
                                            "axles": "2x", "battery": "E", "version": 1}})
        self.assertTrue(any("车架码" in a["reason"] for a in station.anomalies))

    def test_axle_reading_for_unknown_run_rejected(self):
        station = InspectionStation(load_site(SITE_PATH))
        result = station.handle_message(
            {"cursor": 1, "device": "scale1", "event": "axle",
             "payload": {"run": "GHOST", "wheel": 1, "reading_kg": 1000, "uncertainty_kg": 10}})
        self.assertFalse(result["accepted"])


class FeedIntegrationTests(unittest.TestCase):
    def test_http_feed_matches_file_replay_and_posts_reroute_decision(self):
        messages = load_messages(TRACE_PATH)
        with TemporaryDirectory() as directory:
            outbox = Path(directory) / "sent.ndjson"
            with DeviceFeed(0, messages, outbox) as service:
                thread = Thread(target=service.serve_forever, args=(0.01,), daemon=True)
                thread.start()
                root = f"http://127.0.0.1:{service.server_address[1]}"
                try:
                    fed = run_feed(root, SITE_PATH, outbox)
                finally:
                    service.shutdown()
                    thread.join(timeout=2)
            posted = ([json.loads(line) for line in outbox.read_text(encoding="utf-8").splitlines()]
                      if outbox.exists() else [])
            self.assertEqual(len(posted), 1)
            self.assertEqual(posted[0]["device"], "lane")
            self.assertFalse(posted[0]["payload"]["allowed"])
            self.assertEqual(posted[0]["payload"]["reason"], "reader_offline")
        file_station = replay(TRACE_PATH, SITE_PATH)
        self.assertEqual(
            json.dumps(fed.snapshot(), sort_keys=True, ensure_ascii=False),
            json.dumps(file_station.snapshot(), sort_keys=True, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
