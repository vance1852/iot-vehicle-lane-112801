"""检测站应用：接收设备消息、接续分线、核对窗口交件。

模块只依赖标准库，站点与车型约定全部来自 site.json，下回导入另一组
车型和车道配置时无需改代码。处理入口是 :meth:`InspectionStation.handle_message`，
它接受与 device_feed 回放相同的设备信封（cursor/device/event/payload）。

领域要点：

* 车架码、可拆货箱、轴型、电池模块各有独立识别；人工构型确认按版本递增，
  车型资料的 change_invalidates 规定哪种更换使哪类证据失效。
* 轴秤原始读数按同一次完整轮位经过的顺序组合，误差按各轮位不确定度合成；
  轮位不全的一趟只能作为待补线索，不能据此复用重量。
* 外廓门架的测量区间必须落在有效自检的时间窗内；尺寸闭区间跨阈值时按
  适用规则记为待补，而不是合格或不合格。
* 车道板按实际占用、读头在线状态和通过方向裁决，共用转入段不会同时交给
  不兼容的车辆；隔离路线上的其他车辆不受影响。
* 窗口按受理号分别核对上牌资料与限时通行资料；已签件保留原依据，仅在
  依据受累时附加待复核提示，不被静默改写。
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from pathlib import Path
from urllib.request import Request, urlopen

# 证据范围与车型资料 change_invalidates 的取值对应。
SCOPE_GROSS = "gross"
SCOPE_ENVELOPE = "envelope"
SCOPE_AXLE = "axle"

# 办理用途：上牌登记与限时通行，各自的车型证明范围不同。
USE_REGISTRATION = "registration"
USE_ROAD = "road"

# 证据/资料项状态。
STATUS_PASS = "pass"
STATUS_MISSING = "missing"
STATUS_BORDERLINE = "borderline"
STATUS_FAIL = "fail"
STATUS_STALE = "stale"


@dataclass
class Mount:
    """一次人工构型确认（版本化的实车装配快照）。"""

    vin: str
    chassis: str
    box: str
    axles: str
    battery: str
    version: int

    def as_dict(self):
        return {
            "vin": self.vin,
            "chassis": self.chassis,
            "box": self.box,
            "axles": self.axles,
            "battery": self.battery,
            "version": self.version,
        }


@dataclass
class WeightEvidence:
    """同一趟完整轮位经过组合出的称重证据。"""

    evidence_id: str
    vin: str
    run: str
    device: str
    version: int
    wheels: list[int]
    complete: bool
    nominal_kg: int | None
    low_kg: int | None
    high_kg: int | None
    limit_kg: int
    status: str
    detail: str

    def as_dict(self):
        return dict(self.__dict__)


@dataclass
class EnvelopeEvidence:
    """门架在一次通过中观测到的实车外廓闭区间。"""

    evidence_id: str
    vin: str
    run: str
    zone: str
    version: int
    width_mm: list[int]
    height_mm: list[int]
    at_s: int
    selfcheck_reference: str | None
    status: str
    borderline_uses: list[str]
    detail: str

    def as_dict(self):
        return dict(self.__dict__)


@dataclass
class IssuedRecord:
    """柜台实际签出的历史件，签发后不可改写。"""

    case: str
    use: str
    cert_id: str
    version: int
    basis: list[dict]
    review_note: str | None = None

    def as_dict(self):
        return dict(self.__dict__)


@dataclass
class CaseRecord:
    """窗口受理号及其申请用途。"""

    case: str
    vin: str
    uses: list[str]
    issued: dict[str, IssuedRecord] = field(default_factory=dict)

    def as_dict(self):
        return {
            "case": self.case,
            "vin": self.vin,
            "uses": list(self.uses),
            "issued": {use: record.as_dict() for use, record in self.issued.items()},
        }


class LaneBoard:
    """按场地 lanes 配置维护占用、读头在线状态和接续裁决。"""

    def __init__(self, lanes: dict[str, list[str]]):
        self.lanes = {name: list(zones) for name, zones in lanes.items()}
        self.occupancy: dict[str, dict] = {}
        self.runs: dict[str, dict] = {}
        self.offline_nodes: dict[str, int] = {}
        self.decisions: list[dict] = []

    def _lane_capability(self, zones):
        """从区段名推断路线能力，保持配置驱动。"""
        capability = []
        if any(zone.startswith("scale") for zone in zones):
            capability.append("weighing")
        if any("portal" in zone for zone in zones):
            capability.append("envelope")
        return capability

    def decide(self, vin, lane_name, direction):
        """裁决某车能否以给定方向进入该路线，不改动现场状态。"""
        if lane_name not in self.lanes:
            return {
                "vin": vin,
                "lane": lane_name,
                "direction": direction,
                "allowed": False,
                "reason": "unknown_lane",
            }
        zones = self.lanes[lane_name]
        offline = [zone for zone in zones if zone in self.offline_nodes]
        if offline:
            # 读头断线时无法证明区段清空，宁可不交。
            return {
                "vin": vin,
                "lane": lane_name,
                "direction": direction,
                "allowed": False,
                "reason": "reader_offline",
                "zones": offline,
            }
        conflicts = []
        for zone in zones:
            holder = self.occupancy.get(zone)
            if holder is None or holder["vin"] == vin:
                continue
            conflicts.append({
                "zone": zone,
                "reason": "oncoming_traffic" if holder["direction"] != direction else "zone_occupied",
                "holder_vin": holder["vin"],
                "holder_run": holder["run"],
            })
        if conflicts:
            return {
                "vin": vin,
                "lane": lane_name,
                "direction": direction,
                "allowed": False,
                "reason": "conflict",
                "conflicts": conflicts,
            }
        decision = {
            "vin": vin,
            "lane": lane_name,
            "direction": direction,
            "allowed": True,
            "capability": self._lane_capability(zones),
        }
        if "portal" in "".join(zones):
            # 长车道称量时门架对面不能有对向车辆进入。
            decision["constraints"] = ["portal_no_oncoming_traffic"]
        return decision

    def _release_run(self, run):
        state = self.runs.pop(run, None)
        if state is None:
            return
        for zone in state["zones"]:
            if self.occupancy.get(zone, {}).get("run") == run:
                self.occupancy.pop(zone, None)

    def apply_ack(self, payload):
        """入口放行读回：裁决并登记一趟接续。"""
        decision = self.decide(payload["vin"], payload["lane"], payload["direction"])
        decision.update({"source": "ack", "ticket": payload["ticket"], "run": payload["run"]})
        if decision["allowed"]:
            zones = self.lanes[payload["lane"]]
            # 同一车辆的新趟接续前，先收回上一趟仍保留的区段，避免覆盖式残留。
            for existing_run in [run for run, state in list(self.runs.items())
                                 if state["vin"] == payload["vin"]]:
                self._release_run(existing_run)
            self.runs[payload["run"]] = {
                "vin": payload["vin"],
                "lane": payload["lane"],
                "direction": payload["direction"],
                "zones": zones,
                "position": 0,
            }
            for zone in zones:
                self.occupancy[zone] = {
                    "vin": payload["vin"],
                    "run": payload["run"],
                    "direction": payload["direction"],
                }
        self.decisions.append(decision)
        return decision

    def apply_reroute_request(self, payload):
        """临时换线请求：只裁决并留痕，是否放行由裁决结果决定。"""
        decision = self.decide(payload["vin"], payload["lane"], payload["direction"])
        decision.update({"source": "reroute_request"})
        self.decisions.append(decision)
        return decision

    def apply_passage(self, payload):
        """车辆驶过读回：沿路线释放后方区段，到达末端则整趟结束。"""
        run = payload["run"]
        state = self.runs.get(run)
        if state is None:
            return {"source": "passage", "run": run, "accepted": False, "reason": "unknown_run"}
        zones = state["zones"]
        zone = payload["zone"]
        if zone not in zones:
            return {"source": "passage", "run": run, "accepted": False, "reason": "zone_not_on_route"}
        index = zones.index(zone)
        state["position"] = index
        # 释放本趟后方区段；被更新趟次占用的区段不属本趟，跳过。
        for behind in zones[:index]:
            if self.occupancy.get(behind, {}).get("run") == run:
                self.occupancy.pop(behind, None)
        if self.occupancy.get(zone, {}).get("run") in (None, run):
            self.occupancy[zone] = {
                "vin": state["vin"],
                "run": run,
                "direction": state["direction"],
            }
        finished = index == len(zones) - 1
        if finished:
            self._release_run(run)
        return {
            "source": "passage",
            "run": run,
            "zone": zone,
            "accepted": True,
            "finished": finished,
        }

    def set_offline(self, payload):
        self.offline_nodes[payload["node"]] = payload["boot"]
        return {"source": "offline", "node": payload["node"], "boot": payload["boot"]}

    def set_online(self, payload):
        if self.offline_nodes.get(payload["node"]) == payload["boot"]:
            self.offline_nodes.pop(payload["node"], None)
        return {"source": "online", "node": payload["node"], "boot": payload["boot"]}

    def candidate_lanes(self, vin, direction):
        """为补验安排列出当前可用路线及各自的阻挡原因或约束。"""
        return [
            self.decide(vin, lane_name, direction)
            for lane_name in sorted(self.lanes)
        ]

    def snapshot(self):
        return {
            "occupancy": {zone: dict(holder) for zone, holder in sorted(self.occupancy.items())},
            "offline_nodes": dict(self.offline_nodes),
            "active_runs": sorted(self.runs),
            "decisions": list(self.decisions),
        }


class InspectionStation:
    """设备消息的总入口，聚合构型、证据、车道板和窗口资料。"""

    def __init__(self, site: dict):
        self.site = site
        self.models = site["models"]
        self.vehicles = site["vehicles"]
        self.board = LaneBoard(site["lanes"])
        self.mounts: dict[str, list[Mount]] = {}
        self.weights: list[WeightEvidence] = []
        self.envelopes: list[EnvelopeEvidence] = []
        self.cases: dict[str, CaseRecord] = {}
        self.runs: dict[str, dict] = {}
        self.selfchecks: dict[str, list[dict]] = {}
        self.anomalies: list[dict] = []
        self.last_cursor = 0
        self.last_direction: dict[str, str] = {}

    # ------------------------------------------------------------------
    # 消息分派
    # ------------------------------------------------------------------
    def handle_message(self, message: dict) -> dict:
        self.last_cursor = message["cursor"]
        device, event, payload = message["device"], message["event"], message["payload"]
        # 轴秤通道名由站点配置决定（scale1/scale2/…），按事件而非设备名分派。
        is_scale = "scale" in device and event in ("axle", "complete")
        handler = {
            ("checker", "mount"): self._on_mount,
            ("portal", "selfcheck"): self._on_selfcheck,
            ("portal", "opening"): self._on_opening,
            ("lane", "ack"): self._on_ack,
            ("lane", "passage"): self._on_passage,
            ("lane", "reroute_request"): self._on_reroute,
            ("lane", "offline"): self.board.set_offline,
            ("lane", "online"): self.board.set_online,
            ("desk", "submit"): self._on_submit,
            ("desk", "issued"): self._on_issued,
        }.get((device, event))
        if is_scale:
            handler = self._on_axle if event == "axle" else self._on_complete
        if handler is None:
            self._anomaly(message, "未登记的设备事件")
            return {"accepted": False, "reason": "unknown_event"}
        if handler in (self.board.set_offline, self.board.set_online):
            return handler(payload)
        if is_scale:
            return handler(payload, device)
        return handler(payload)

    def _anomaly(self, message, reason):
        self.anomalies.append({
            "cursor": message["cursor"],
            "device": message["device"],
            "event": message["event"],
            "reason": reason,
        })

    # ------------------------------------------------------------------
    # 人工构型确认
    # ------------------------------------------------------------------
    def _current_mount(self, vin) -> Mount | None:
        history = self.mounts.get(vin)
        return history[-1] if history else None

    def _on_mount(self, payload):
        vin = payload["vin"]
        history = self.mounts.setdefault(vin, [])
        expected_version = (history[-1].version + 1) if history else 1
        mount = Mount(
            vin=vin,
            chassis=payload["chassis"],
            box=payload["box"],
            axles=payload["axles"],
            battery=payload["battery"],
            version=payload["version"],
        )
        if mount.version != expected_version:
            self._anomaly({"cursor": self.last_cursor, "device": "checker",
                           "event": "mount", "payload": payload},
                          f"构型版本须从 {expected_version} 递增，收到 {mount.version}")
        registered_chassis = self.vehicles.get(vin, {}).get("chassis")
        if registered_chassis is not None and mount.chassis != registered_chassis:
            self._anomaly({"cursor": self.last_cursor, "device": "checker",
                           "event": "mount", "payload": payload},
                          f"车架码 {mount.chassis} 与登记 {registered_chassis} 不符")
        if history and history[-1].chassis != mount.chassis:
            self._anomaly({"cursor": self.last_cursor, "device": "checker",
                           "event": "mount", "payload": payload},
                          "同一车辆的车架码在两次构型确认间发生变化")
        history.append(mount)
        return {"accepted": True, "vin": vin, "version": mount.version}

    def _changed_parts(self, vin, from_version: int, to_version: int) -> set[str]:
        """返回两个构型版本之间发生更换的部件类别（比较区间两端的快照）。"""
        history = self.mounts.get(vin, [])
        by_version = {mount.version: mount for mount in history}
        start = by_version.get(from_version)
        end = by_version.get(to_version)
        if end is None or start is None:
            return set()
        part_attr = {"box": "box", "battery": "battery", "axle": "axles"}
        return {part for part, attr in part_attr.items()
                if getattr(start, attr) != getattr(end, attr)}

    def _is_reusable(self, vin, scope: str, evidence_version: int,
                     current_version: int | None = None) -> tuple[bool, str | None]:
        """证据能否沿用到当前构型：只看车型规则列明受累的更换。"""
        if current_version is None:
            current = self._current_mount(vin)
            current_version = current.version if current else evidence_version
        rules = self.models[self.vehicles[vin]["model"]]["change_invalidates"]
        for part in self._changed_parts(vin, evidence_version, current_version):
            if scope in rules.get(part, []):
                return False, f"版本 {evidence_version} 后的 {part} 更换使{scope}证据失效"
        return True, None

    # ------------------------------------------------------------------
    # 轴秤：原始读数按完整轮位经过组合，保留设备误差
    # ------------------------------------------------------------------
    def _on_ack(self, payload):
        # 新趟次建立前，把只有部分轮位读数的上一趟物化为待补证据，版本取自当时构型。
        self._materialize_partial()
        self.runs[payload["run"]] = {
            "vin": payload["vin"],
            "lane": payload["lane"],
            "direction": payload["direction"],
            "wheels": {},
            "complete": False,
        }
        self.last_direction[payload["vin"]] = payload["direction"]
        return self.board.apply_ack(payload)

    def _materialize_partial(self, vin=None):
        """把只有部分轮位读数、未收到 complete 的趟次登记为待补称重证据。"""
        existing = {evidence.run for evidence in self.weights}
        for run, state in self.runs.items():
            if state["complete"] or not state["wheels"] or run in existing:
                continue
            if vin is not None and state["vin"] != vin:
                continue
            mount = self._current_mount(state["vin"])
            model = self.models[self.vehicles[state["vin"]]["model"]]
            observed_wheels = sorted(state["wheels"])
            self.weights.append(WeightEvidence(
                f"{state.get('device', 'scale')}:{run}", state["vin"], run,
                state.get("device", "scale"),
                mount.version if mount else 0, observed_wheels, False,
                None, None, None, model["gross_kg"], STATUS_MISSING,
                f"完整轮位序列应为 {list(range(1, model['axles'] + 1))}，"
                f"本趟仅观测到 {observed_wheels}，需补测缺失轮位",
            ))

    def _on_passage(self, payload):
        run = self.runs.get(payload["run"])
        if run is not None:
            self.last_direction[run["vin"]] = payload["direction"]
        return self.board.apply_passage(payload)

    def _on_reroute(self, payload):
        self.last_direction[payload["vin"]] = payload["direction"]
        return self.board.apply_reroute_request(payload)

    def _on_axle(self, payload, device):
        run_state = self.runs.get(payload["run"])
        if run_state is None:
            self._anomaly({"cursor": self.last_cursor, "device": device,
                           "event": "axle", "payload": payload},
                          f"轮位读数属于未知趟次 {payload['run']}")
            return {"accepted": False, "reason": "unknown_run"}
        run_state["device"] = device
        run_state["wheels"][payload["wheel"]] = (
            payload["reading_kg"], payload["uncertainty_kg"])
        return {"accepted": True, "run": payload["run"], "wheel": payload["wheel"]}

    def _on_complete(self, payload, device):
        run = payload["run"]
        run_state = self.runs.get(run)
        if run_state is None:
            self._anomaly({"cursor": self.last_cursor, "device": device,
                           "event": "complete", "payload": payload},
                          f"完整轮位事件属于未知趟次 {run}")
            return {"accepted": False, "reason": "unknown_run"}
        run_state["complete"] = True
        vin = run_state["vin"]
        evidence = self._combine_weight(vin, run, run_state, payload, run_state.get("device", device))
        self.weights.append(evidence)
        return {"accepted": True, "evidence": evidence.evidence_id, "status": evidence.status}

    def _combine_weight(self, vin, run, run_state, complete_payload, device):
        model = self.models[self.vehicles[vin]["model"]]
        observed = run_state["wheels"]
        observed_wheels = sorted(observed)
        expected_wheels = list(range(1, model["axles"] + 1))
        mount = self._current_mount(vin)
        version = mount.version if mount else 0
        evidence_id = f"{device}:{run}"
        if observed_wheels != complete_payload["wheels"] or sorted(complete_payload["wheels"]) != expected_wheels:
            return WeightEvidence(
                evidence_id, vin, run, device, version, observed_wheels, False,
                None, None, None, model["gross_kg"],
                STATUS_MISSING,
                f"完整轮位序列应为 {expected_wheels}，本趟仅观测到 {observed_wheels}，需补测缺失轮位",
            )
        # 按轮位经过顺序求和；不确定度保守地线性合成，留出设备误差。
        nominal = sum(observed[wheel][0] for wheel in expected_wheels)
        uncertainty = sum(observed[wheel][1] for wheel in expected_wheels)
        low, high = nominal - uncertainty, nominal + uncertainty
        limit = model["gross_kg"]
        if low >= limit:
            status, detail = STATUS_FAIL, f"误差下限 {low}kg 仍达到或超过限值 {limit}kg"
        elif high <= limit:
            status, detail = STATUS_PASS, f"含误差区间 [{low}, {high}]kg 均低于限值 {limit}kg"
        else:
            status, detail = STATUS_BORDERLINE, f"含误差区间 [{low}, {high}]kg 跨限值 {limit}kg，按规则待补"
        return WeightEvidence(
            evidence_id, vin, run, device, version, expected_wheels, True,
            nominal, low, high, limit, status, detail,
        )

    # ------------------------------------------------------------------
    # 门架：有效自检及基准解释测量区间
    # ------------------------------------------------------------------
    def _on_selfcheck(self, payload):
        window = {
            "valid_s": list(payload["valid_s"]),
            "reference": payload["reference"],
        }
        self.selfchecks.setdefault(payload["zone"], []).append(window)
        return {"accepted": True, "zone": payload["zone"], "reference": payload["reference"]}

    def _covering_selfcheck(self, zone, at_s):
        for window in self.selfchecks.get(zone, []):
            low, high = window["valid_s"]
            if low <= at_s <= high:
                return window
        return None

    def _on_opening(self, payload):
        vin = payload["vin"]
        version = payload["version"]
        mount = self._current_mount(vin)
        if mount is None or mount.version != version:
            self._anomaly({"cursor": self.last_cursor, "device": "portal",
                           "event": "opening", "payload": payload},
                          f"门架构型版本 {version} 与当前人工确认不一致")
        window = self._covering_selfcheck("portal", payload["at_s"])
        evidence_id = f"portal:{payload['run']}"
        width = list(payload["width_mm"])
        if window is None:
            evidence = EnvelopeEvidence(
                evidence_id, vin, payload["run"], "portal", version,
                width, list(payload["height_mm"]), payload["at_s"], None,
                STATUS_MISSING, [],
                f"测量时刻 {payload['at_s']}s 未被任何有效自检区间覆盖，外廓证据需补测",
            )
        else:
            borderline_uses, detail = self._classify_width(vin, width)
            evidence = EnvelopeEvidence(
                evidence_id, vin, payload["run"], "portal", version,
                width, list(payload["height_mm"]), payload["at_s"],
                window["reference"],
                STATUS_BORDERLINE if borderline_uses else STATUS_PASS,
                borderline_uses, detail,
            )
        self.envelopes.append(evidence)
        return {"accepted": True, "evidence": evidence_id, "status": evidence.status}

    def _classify_width(self, vin, width):
        model = self.models[self.vehicles[vin]["model"]]
        low, high = width
        thresholds = {
            USE_REGISTRATION: model["registration_width_mm"],
            USE_ROAD: model["road_width_mm"],
        }
        borderline = []
        for use, threshold in thresholds.items():
            if low < threshold < high:
                borderline.append(use)
        detail = f"宽度闭区间 {width}mm"
        if borderline:
            detail += " 在 " + "、".join(borderline) + " 阈值附近跨越，按适用规则待补"
        return borderline, detail

    def _width_status_for_use(self, evidence: EnvelopeEvidence, use: str):
        model = self.models[self.vehicles[evidence.vin]["model"]]
        threshold = model["registration_width_mm" if use == USE_REGISTRATION else "road_width_mm"]
        low, high = evidence.width_mm
        if high <= threshold:
            return STATUS_PASS, f"宽度上限 {high}mm 不超过 {use} 阈值 {threshold}mm"
        if low >= threshold:
            return STATUS_FAIL, f"宽度下限 {low}mm 已达到 {use} 阈值 {threshold}mm"
        return STATUS_BORDERLINE, f"宽度区间跨越 {use} 阈值 {threshold}mm，待补"

    # ------------------------------------------------------------------
    # 窗口受理与签件
    # ------------------------------------------------------------------
    def _on_submit(self, payload):
        if payload["vin"] not in self.vehicles:
            self._anomaly({"cursor": self.last_cursor, "device": "desk",
                           "event": "submit", "payload": payload},
                          f"未知车辆识别码 {payload['vin']}")
            return {"accepted": False, "reason": "unknown_vin"}
        unknown_uses = [use for use in payload["use"] if use not in (USE_REGISTRATION, USE_ROAD)]
        if unknown_uses:
            self._anomaly({"cursor": self.last_cursor, "device": "desk",
                           "event": "submit", "payload": payload},
                          f"未知办理用途 {unknown_uses}")
        self.cases[payload["case"]] = CaseRecord(
            case=payload["case"], vin=payload["vin"], uses=list(payload["use"]))
        return {"accepted": True, "case": payload["case"]}

    def _latest_complete_weight(self, vin):
        complete = [e for e in self.weights if e.vin == vin and e.complete]
        return complete[-1] if complete else None

    def _latest_envelope(self, vin):
        measured = [e for e in self.envelopes if e.vin == vin]
        return measured[-1] if measured else None

    def _axle_item(self, vin):
        mount = self._current_mount(vin)
        model = self.models[self.vehicles[vin]["model"]]
        if mount is None:
            return {"kind": SCOPE_AXLE, "status": STATUS_MISSING, "detail": "尚无人工构型确认，轴型无证明"}
        expected = f"{model['axles']}x"
        if mount.axles == expected:
            # 换箱前在有效区间内测定的轴型证明可沿用到未换轴的当前构型。
            return {"kind": SCOPE_AXLE, "status": STATUS_PASS,
                    "version": mount.version, "detail": f"当前构型轴型 {mount.axles} 与车型 {expected} 一致"}
        return {"kind": SCOPE_AXLE, "status": STATUS_FAIL,
                "version": mount.version, "detail": f"当前构型轴型 {mount.axles} 与车型 {expected} 不符"}

    def _gross_item(self, vin):
        self._materialize_partial(vin)
        mount = self._current_mount(vin)
        current_version = mount.version if mount else None
        evidence = self._latest_complete_weight(vin)
        incomplete = [e for e in self.weights if e.vin == vin and not e.complete]
        if evidence is None:
            detail = "没有完整轮位组合出的称重证据"
            if incomplete:
                detail += "；未完成趟次：" + "、".join(
                    f"{e.run}（仅轮位{e.wheels}）" for e in incomplete)
            return {"kind": SCOPE_GROSS, "status": STATUS_MISSING, "detail": detail}
        reusable, note = self._is_reusable(vin, SCOPE_GROSS, evidence.version, current_version)
        if not reusable:
            # 旧完整证据受累于构型更换：当前构型仍缺可复用重量，台账更新不能替代重新称重。
            detail = f"{note}；{evidence.evidence_id} 不能复用，需按当前构型重新称重"
            if incomplete:
                detail += "；未完成趟次：" + "、".join(
                    f"{e.run}（仅轮位{e.wheels}）" for e in incomplete)
            return {"kind": SCOPE_GROSS, "status": STATUS_MISSING,
                    "stale_evidence": evidence.evidence_id,
                    "stale_version": evidence.version, "detail": detail}
        item = {"kind": SCOPE_GROSS, "status": evidence.status,
                "evidence": evidence.evidence_id, "version": evidence.version,
                "detail": evidence.detail}
        if incomplete:
            item["superseded_incomplete_runs"] = [e.run for e in incomplete]
        return item

    def _envelope_item(self, vin, use):
        self._materialize_partial(vin)
        mount = self._current_mount(vin)
        current_version = mount.version if mount else None
        evidence = self._latest_envelope(vin)
        if evidence is None:
            return {"kind": SCOPE_ENVELOPE, "status": STATUS_MISSING, "detail": "尚无门架外廓测量"}
        if evidence.status == STATUS_MISSING:
            return {"kind": SCOPE_ENVELOPE, "status": STATUS_MISSING,
                    "evidence": evidence.evidence_id, "detail": evidence.detail}
        reusable, note = self._is_reusable(vin, SCOPE_ENVELOPE, evidence.version, current_version)
        if not reusable:
            return {"kind": SCOPE_ENVELOPE, "status": STATUS_MISSING,
                    "stale_evidence": evidence.evidence_id,
                    "stale_version": evidence.version,
                    "detail": f"{note}；旧外廓证据不能复用，需按当前构型重测"}
        status, detail = self._width_status_for_use(evidence, use)
        return {"kind": SCOPE_ENVELOPE, "status": status,
                "evidence": evidence.evidence_id, "version": evidence.version,
                "selfcheck_reference": evidence.selfcheck_reference, "detail": detail}

    def _requirements(self, use):
        items = [SCOPE_GROSS, SCOPE_ENVELOPE]
        if use == USE_REGISTRATION:
            items.append(SCOPE_AXLE)
        return items

    def evaluate_use(self, vin, use):
        """逐项核对某用途的办理依据。"""
        items = []
        for requirement in self._requirements(use):
            if requirement == SCOPE_GROSS:
                items.append(self._gross_item(vin))
            elif requirement == SCOPE_ENVELOPE:
                items.append(self._envelope_item(vin, use))
            else:
                items.append(self._axle_item(vin))
        if all(item["status"] == STATUS_PASS for item in items):
            overall = "issuable"
        elif any(item["status"] == STATUS_FAIL for item in items):
            overall = "rejected"
        else:
            overall = "pending_supplement"
        return {"use": use, "overall": overall, "items": items}

    def _on_issued(self, payload):
        case = self.cases.get(payload["case"])
        if case is None:
            self._anomaly({"cursor": self.last_cursor, "device": "desk",
                           "event": "issued", "payload": payload},
                          f"签件对应未知受理号 {payload['case']}")
            return {"accepted": False, "reason": "unknown_case"}
        use = payload["use"]
        if use not in case.uses:
            self._anomaly({"cursor": self.last_cursor, "device": "desk",
                           "event": "issued", "payload": payload},
                          f"受理号 {case.case} 未申请用途 {use}")
            return {"accepted": False, "reason": "use_not_requested"}
        evaluation = self.evaluate_use(case.vin, use)
        if evaluation["overall"] != "issuable":
            self._anomaly({"cursor": self.last_cursor, "device": "desk",
                           "event": "issued", "payload": payload},
                          f"用途 {use} 尚不具备核发条件：{evaluation}")
            return {"accepted": False, "reason": "not_supported", "evaluation": evaluation}
        basis = [
            {"kind": item["kind"], "evidence": item.get("evidence"),
             "version": item.get("version"), "status": item["status"]}
            for item in evaluation["items"]
        ]
        case.issued[use] = IssuedRecord(
            case=case.case, use=use, cert_id=payload["id"],
            version=payload["version"], basis=basis)
        return {"accepted": True, "case": case.case, "use": use, "cert_id": payload["id"]}

    def case_status(self, case_id):
        """窗口查询：上牌资料与限时通行资料各自缺什么。"""
        case = self.cases[case_id]
        vin = case.vin
        uses = []
        for use in case.uses:
            evaluation = self.evaluate_use(vin, use)
            issued_record = case.issued.get(use)
            entry = {"use": use, "issued": issued_record is not None, "evaluation": evaluation}
            if issued_record is not None:
                review_notes = self._review_notes(vin, issued_record)
                entry["cert_id"] = issued_record.cert_id
                entry["basis_version"] = issued_record.version
                entry["overall"] = "issued_pending_review" if review_notes else "issued"
                entry["review_notes"] = review_notes
            else:
                entry["overall"] = evaluation["overall"]
            uses.append(entry)
        return {"case": case_id, "vin": vin, "uses": uses}

    def _review_notes(self, vin, issued_record: IssuedRecord):
        """已签件只附加待复核提示，原依据保留不动。"""
        notes = []
        for basis_item in issued_record.basis:
            scope = basis_item["kind"]
            reusable, note = self._is_reusable(vin, scope, basis_item["version"])
            if not reusable:
                notes.append(f"{issued_record.cert_id} 原依据 {basis_item.get('evidence') or scope} "
                             f"（版本 {basis_item['version']}）{note}，需复核但签件保留")
        return notes

    # ------------------------------------------------------------------
    # 补验安排与总览
    # ------------------------------------------------------------------
    def open_deficiencies(self):
        """仍需补测的证据线索；已被后续完整趟次取代的旧缺项不再挂账。"""
        self._materialize_partial()
        deficiencies = []
        for vin in sorted(self.vehicles):
            mount = self._current_mount(vin)
            current_version = mount.version if mount else None
            latest_complete = self._latest_complete_weight(vin)
            for evidence in self.weights:
                if evidence.vin != vin or evidence.complete:
                    continue
                # 同版本或更新构型下取得的完整称重，取代此前的部分轮位缺项。
                superseded = latest_complete is not None and latest_complete.version >= evidence.version
                if not superseded:
                    deficiencies.append({
                        "vin": vin,
                        "kind": SCOPE_GROSS,
                        "run": evidence.run,
                        "status": STATUS_MISSING,
                        "detail": evidence.detail,
                    })
            gross = self._gross_item(vin)
            if gross["status"] != STATUS_PASS:
                entry = {"vin": vin, "kind": SCOPE_GROSS, "status": gross["status"],
                         "detail": gross["detail"]}
                if gross.get("stale_evidence"):
                    entry["stale_evidence"] = gross["stale_evidence"]
                deficiencies.append(entry)
            for evidence in self.envelopes:
                if evidence.vin != vin:
                    continue
                reusable, _ = self._is_reusable(vin, SCOPE_ENVELOPE, evidence.version, current_version)
                if evidence.status == STATUS_MISSING or not reusable:
                    deficiencies.append({
                        "vin": vin,
                        "kind": SCOPE_ENVELOPE,
                        "run": evidence.run,
                        "status": STATUS_STALE if not reusable and evidence.status != STATUS_MISSING else STATUS_MISSING,
                        "detail": evidence.detail if evidence.status == STATUS_MISSING else "外廓证据受累于构型更换",
                    })
                elif evidence.borderline_uses:
                    deficiencies.append({
                        "vin": vin,
                        "kind": SCOPE_ENVELOPE,
                        "run": evidence.run,
                        "status": STATUS_BORDERLINE,
                        "uses": evidence.borderline_uses,
                        "detail": evidence.detail,
                    })
        return deficiencies

    def follow_up_plan(self, vin):
        """发现上一趟只完成单轴等情况后，按实地位置和可复用证据安排补验。"""
        if vin not in self.vehicles:
            raise KeyError(vin)
        mount = self._current_mount(vin)
        case_uses = sorted({use for case in self.cases.values() if case.vin == vin for use in case.uses})
        needed = [self.evaluate_use(vin, use) for use in case_uses] or [
            self.evaluate_use(vin, use) for use in (USE_REGISTRATION, USE_ROAD)]
        missing = []
        for evaluation in needed:
            for item in evaluation["items"]:
                if item["status"] != STATUS_PASS:
                    missing.append({"use": evaluation["use"], **item})
        reusable_evidence = []
        if mount is not None:
            for evidence in self.weights:
                if evidence.vin == vin and evidence.complete:
                    ok, _ = self._is_reusable(vin, SCOPE_GROSS, evidence.version, mount.version)
                    if ok:
                        reusable_evidence.append({"evidence": evidence.evidence_id, "scope": SCOPE_GROSS})
            for evidence in self.envelopes:
                if evidence.vin == vin and evidence.status != STATUS_MISSING:
                    ok, _ = self._is_reusable(vin, SCOPE_ENVELOPE, evidence.version, mount.version)
                    if ok:
                        reusable_evidence.append({"evidence": evidence.evidence_id, "scope": SCOPE_ENVELOPE})
        direction = self.last_direction.get(vin, "out")
        return {
            "vin": vin,
            "current_version": mount.version if mount else None,
            "direction": direction,
            "missing": missing,
            "reusable_evidence": reusable_evidence,
            "candidate_lanes": self.board.candidate_lanes(vin, direction),
        }

    def snapshot(self):
        return {
            "last_cursor": self.last_cursor,
            "vehicles": {
                vin: {
                    "current": self._current_mount(vin).as_dict() if self._current_mount(vin) else None,
                    "weight_evidence": [e.as_dict() for e in self.weights if e.vin == vin],
                    "envelope_evidence": [e.as_dict() for e in self.envelopes if e.vin == vin],
                }
                for vin in sorted(self.vehicles)
            },
            "cases": {case_id: self.case_status(case_id) for case_id in sorted(self.cases)},
            "open_deficiencies": self.open_deficiencies(),
            "lanes": self.board.snapshot(),
            "follow_up": {vin: self.follow_up_plan(vin) for vin in sorted(self.vehicles)},
            "anomalies": list(self.anomalies),
        }


def load_site(path) -> dict:
    site = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in ("models", "vehicles", "lanes", "device_channels"):
        if key not in site:
            raise ValueError(f"站点配置缺少 {key}")
    return site


def replay(trace_path, site_path):
    station = InspectionStation(load_site(site_path))
    for line in Path(trace_path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            station.handle_message(json.loads(line))
    return station


def run_feed(base_url, site_path, outbox_path=None, limit=50):
    """从 device_feed HTTP 服务按游标接续读取，并把换线裁决发回 outbox。"""
    station = InspectionStation(load_site(site_path))
    outbox = Path(outbox_path) if outbox_path else None
    after = 0
    while True:
        with urlopen(f"{base_url}/events?after={after}&limit={limit}", timeout=5) as response:
            page = json.load(response)
        events = page["events"]
        if not events:
            break
        for message in events:
            result = station.handle_message(message)
            if message["device"] == "lane" and message["event"] == "reroute_request" and outbox:
                command = {"device": "lane",
                           "payload": {"event": "reroute_decision", **result}}
                request = Request(base_url + "/outbox", method="POST",
                                  data=json.dumps(command, ensure_ascii=False).encode("utf-8"),
                                  headers={"Content-Type": "application/json"})
                with urlopen(request, timeout=5) as response:
                    if response.status != 202:
                        raise RuntimeError("发件被回放服务拒绝")
        after = page["after"]
    return station


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", default="fixtures/site.json")
    parser.add_argument("--trace", default="fixtures/shift.ndjson")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("replay", help="回放整班设备消息并打印站点状态")
    case_parser = sub.add_parser("case", help="按受理号查询两份资料各缺什么")
    case_parser.add_argument("--case", required=True)
    follow_parser = sub.add_parser("follow-up", help="按车辆识别码给出补验安排")
    follow_parser.add_argument("--vin", required=True)
    feed_parser = sub.add_parser("feed", help="从 device_feed HTTP 服务接续读取")
    feed_parser.add_argument("--url", default="http://127.0.0.1:9060")
    feed_parser.add_argument("--outbox", default=None)
    feed_parser.add_argument("--limit", type=int, default=50)
    args = parser.parse_args()

    if args.action == "feed":
        station = run_feed(args.url, args.site, args.outbox, args.limit)
        print(json.dumps(station.snapshot(), ensure_ascii=False, indent=2, sort_keys=True))
        return
    station = replay(args.trace, args.site)
    if args.action == "case":
        print(json.dumps(station.case_status(args.case), ensure_ascii=False, indent=2, sort_keys=True))
    elif args.action == "follow-up":
        print(json.dumps(station.follow_up_plan(args.vin), ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(json.dumps(station.snapshot(), ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
