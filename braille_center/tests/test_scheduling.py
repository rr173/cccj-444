# -*- coding: utf-8 -*-
"""班次排产 / 领工 / 报工域单元测试：python -m unittest discover -s tests -v"""
import unittest

from app.service import ApiError, BrailleService
from app.storage import Store


# 24 刻度、3 台印机、3 个夹具、6 张纸的标准车间
PAPER = {
    "id": "P1", "width": 10, "height": 8,
    "allowed_offsets": [-1, 0, 1], "min_distance": 1,
    "binding_margin": {"left": 0, "right": 0, "top": 0, "bottom": 0},
}
# 点集稀疏，三种偏移下几何核验都通过，排产不受几何约束干扰
GOOD_DOTS = {"front_dots": [[2, 2]], "back_dots": [[7, 5]]}


class ShopTestBase(unittest.TestCase):
    def setUp(self):
        self.svc = BrailleService(Store())
        self.svc.create_paper_type(PAPER)
        self.svc.intake_page({"content_id": "C1", "page_order": 1})
        for i in range(1, 7):
            self.svc.intake_sheet(dict(
                id=f"S{i}", content_id="C1", page_order=1,
                paper_type_id="P1", order_no=i, **GOOD_DOTS))
        # 三台印机：M1/M2 全偏移，M3 仅支持偏移 0
        self.svc.register_machine({"id": "M1", "paper_types": ["P1"],
                                   "offsets": [-1, 0, 1], "downtimes": []})
        self.svc.register_machine({"id": "M2", "paper_types": ["P1"],
                                   "offsets": [-1, 0, 1], "downtimes": []})
        self.svc.register_machine({"id": "M3", "paper_types": ["P1"],
                                   "offsets": [0], "downtimes": []})
        for j in range(1, 4):
            self.svc.register_jig({"id": f"J{j}", "paper_types": ["P1"]})
        self.svc.set_shift({"id": "SH1", "start": 0, "end": 24})

    def _order(self, oid, sid, **kw):
        base = dict(id=oid, sheet_id=sid, earliest_start=0,
                    latest_finish=24, front_duration=2, back_duration=2,
                    min_wait=1)
        base.update(kw)
        return self.svc.intake_order(base)

    def _scheduled(self, view=None):
        view = view or self.svc.schedule_view()
        return {a["id"]: a for a in view["assignments"]}


class SchedulingTest(ShopTestBase):
    def test_shift_supports_six_sheets_three_machines_three_jigs(self):
        # 每张纸 2+1+2=5 刻度；3 夹具 -> 最多 3 张并行，6 张恰好 15 刻度内可完
        for i in range(1, 7):
            self._order(f"O{i}", f"S{i}")
        view = self.svc.publish_schedule()
        self.assertEqual(len(view["schedule"]["unscheduled"]), 0)
        asg = view["assignments"]
        # 6 张纸各两面 = 12 个面作业
        self.assertEqual(len(asg), 12)
        # 任一时刻每台印机至多一个作业
        for mid in ("M1", "M2", "M3"):
            iv = sorted((a["start"], a["end"]) for a in asg
                        if a["machine_id"] == mid)
            for x, y in zip(iv, iv[1:]):
                self.assertLessEqual(x[1], y[0])
        # 夹具整链独占：同夹具区间不得相交（属不同单时）
        holds = {}
        for a in asg:
            holds.setdefault(a["jig_id"], []).append(a)
        for jid, rows in holds.items():
            rows.sort(key=lambda a: a["start"])
            for x, y in zip(rows, rows[1:]):
                if x["order_id"] != y["order_id"]:
                    self.assertLessEqual(x["end"], y["start"])
        # 全部按期：背面完工 <= due
        for oid in [f"O{i}" for i in range(1, 7)]:
            back = next(a for a in asg if a["order_id"] == oid
                        and a["face"] == "back")
            self.assertLessEqual(back["end"], 24)

    def test_deterministic_republish(self):
        for i in range(1, 7):
            self._order(f"O{i}", f"S{i}")
        v1 = self.svc.publish_schedule()
        sig1 = sorted((a["id"], a["machine_id"], a["jig_id"], a["offset"],
                       a["start"], a["end"]) for a in v1["assignments"])
        v2 = self.svc.publish_schedule()
        sig2 = sorted((a["id"], a["machine_id"], a["jig_id"], a["offset"],
                       a["start"], a["end"]) for a in v2["assignments"])
        # 同一状态重发：旧安排失效，新安排时刻与资源选择完全一致（ID 代次变）
        self.assertEqual([(s[1:]) for s in sig1], [(s[1:]) for s in sig2])
        self.assertEqual(v2["schedule"]["generation"], 2)

    def test_due_date_is_hard_and_on_time_boundary(self):
        # O1 窗口只够勉强完成：最早 0，正面 2、等待 1、背面 [3,5)，due=5 恰好
        self._order("O1", "S1", earliest_start=0, latest_finish=5)
        view = self.svc.publish_schedule()
        self.assertEqual(view["schedule"]["unscheduled"], [])
        back = [a for a in view["assignments"] if a["face"] == "back"][0]
        self.assertEqual((back["start"], back["end"]), (3, 5))
        # due=4 时同一单排不进
        self.svc.publish_schedule()
        o = self.svc.list_orders()[0]
        o["latest_finish"] = 4
        view = self.svc.publish_schedule()
        self.assertEqual([u["order_id"] for u in view["schedule"]["unscheduled"]],
                         ["O1"])

    def test_downtime_moves_work_to_other_machine(self):
        self._order("O1", "S1", latest_finish=8)
        view = self.svc.publish_schedule()
        first_machine = view["assignments"][0]["machine_id"]
        # 让首选印机在整个班次停机，作业必须转到别的印机
        self.svc.add_downtime(first_machine, {"start": 0, "end": 24})
        view2 = self.svc.publish_schedule()
        machines = {a["machine_id"] for a in view2["assignments"]}
        self.assertNotIn(first_machine, machines)
        self.assertTrue(machines)

    def test_jig_shortage_blocks_start(self):
        # 每张纸夹具持有跨整班（正面2 + 等待20 + 背面2 = [0,24)），
        # 印机能力充足（每单仅占 4 机时）但 3 个夹具无法支撑第 4 张同时在场
        for i in range(1, 5):
            self._order(f"O{i}", f"S{i}", front_duration=2, back_duration=2,
                        min_wait=20, latest_finish=24)
        view = self.svc.publish_schedule()
        scheduled_orders = {a["order_id"] for a in view["assignments"]}
        # 只有 3 个夹具 -> 至多 3 张整纸排齐，第 4 张因夹具占用不能开工
        self.assertEqual(len(scheduled_orders), 3)
        self.assertEqual(len(view["schedule"]["unscheduled"]), 1)

    def test_offset_must_suit_machine(self):
        # M3 只支持偏移 0；给 M1/M2 加上全程停机后只剩 M3，仍应可排（用偏移0）
        self._order("O1", "S1")
        self.svc.add_downtime("M1", {"start": 0, "end": 24})
        self.svc.add_downtime("M2", {"start": 0, "end": 24})
        view = self.svc.publish_schedule()
        self.assertEqual(view["schedule"]["unscheduled"], [])
        self.assertTrue(all(a["machine_id"] == "M3"
                            for a in view["assignments"]))
        self.assertTrue(all(a["offset"] == 0 for a in view["assignments"]))

    def test_front_done_keeps_jig_and_reschedules_back(self):
        self._order("O1", "S1", latest_finish=12)
        view = self.svc.publish_schedule()
        front = next(a for a in view["assignments"] if a["face"] == "front")
        # 领工并回报正面
        self.svc.advance_clock({"tick": front["start"]})
        self.svc.claim_assignment(front["id"])
        self.svc.advance_clock({"tick": front["end"]})
        self.svc.report_assignment(front["id"])
        order = self.svc.store.orders["O1"]
        self.assertTrue(order["front"]["embossed"])
        self.assertEqual(order["jig_id"], front["jig_id"])  # 夹具留住
        # 正面印机释放；重排只排背面，且必须用原夹具、正面实绩定位
        view2 = self.svc.publish_schedule()
        backs = [a for a in view2["assignments"] if a["face"] == "back"]
        self.assertEqual(len(backs), 1)
        self.assertEqual(backs[0]["jig_id"], front["jig_id"])
        # 等待期从正面实绩确认时刻起算
        self.assertGreaterEqual(
            backs[0]["start"],
            order["front"]["confirmed_tick"] + order["min_wait"])


class ClaimReportTest(ShopTestBase):
    def _publish_one(self):
        self._order("O1", "S1", latest_finish=12)
        view = self.svc.publish_schedule()
        return {a["face"]: a for a in view["assignments"]}

    def test_claim_requires_scheduled_time(self):
        # 最早开工为 4，排程起点落在 4；时钟仍在 0 时提前领工必须拒绝
        self._order("O1", "S1", earliest_start=4, latest_finish=12)
        faces = {a["face"]: a for a in self.svc.publish_schedule()["assignments"]}
        self.assertGreater(faces["front"]["start"], 0)
        with self.assertRaises(ApiError) as cm:
            self.svc.claim_assignment(faces["front"]["id"])
        self.assertEqual(cm.exception.code, "NOT_YET_TIME")

    def test_claim_report_happy_path_and_resource_release(self):
        faces = self._publish_one()
        f, b = faces["front"], faces["back"]
        self.svc.advance_clock({"tick": f["start"]})
        claimed = self.svc.claim_assignment(f["id"])
        self.assertEqual(claimed["expected_end"], f["end"])
        occ = self.svc.occupancy_view()
        self.assertTrue(any(m["occupied"] and f["machine_id"] == m["machine_id"]
                            for m in occ["machines"]))
        # 到预计结束前不能报工
        self.svc.advance_clock({"tick": f["end"] - 1})
        with self.assertRaises(ApiError) as cm:
            self.svc.report_assignment(f["id"])
        self.assertEqual(cm.exception.code, "TOO_EARLY")
        # 到点未报，资源仍占用
        self.svc.advance_clock({"tick": f["end"]})
        occ = self.svc.occupancy_view()
        self.assertTrue(any(m["occupied"] for m in occ["machines"]))
        # 回报正面：印机释放，夹具仍持有
        self.svc.report_assignment(f["id"])
        occ = self.svc.occupancy_view()
        self.assertFalse(any(m["occupied"] for m in occ["machines"]))
        jig_view = next(j for j in occ["jigs"] if j["jig_id"] == f["jig_id"])
        self.assertTrue(jig_view["occupied"])
        self.assertTrue(jig_view["held_by"]["front_done"])
        # 重复回报幂等
        again = self.svc.report_assignment(f["id"])
        self.assertTrue(again["idempotent"])

    def test_back_claim_checks_front_actual_and_wait(self):
        faces = self._publish_one()
        f, b = faces["front"], faces["back"]
        self.svc.advance_clock({"tick": f["start"]})
        self.svc.claim_assignment(f["id"])
        self.svc.advance_clock({"tick": f["end"]})
        self.svc.report_assignment(f["id"])
        order = self.svc.store.orders["O1"]
        ready = order["front"]["confirmed_tick"] + order["min_wait"]
        # 排程器同样强制等待期：背面起点不早于正面确认 + 最短等待
        view = self.svc.publish_schedule()
        back = next(a for a in view["assignments"] if a["face"] == "back")
        self.assertGreaterEqual(back["start"], ready)
        # 等待期未到领背面工 -> WAIT_NOT_MET（把时钟停在等待期内、开工之前）
        self.svc.advance_clock({"tick": min(ready - 1, back["start"] - 1)})
        with self.assertRaises(ApiError) as cm:
            self.svc.claim_assignment(back["id"])
        self.assertIn(cm.exception.code, ("WAIT_NOT_MET", "NOT_YET_TIME"))
        # 正面实绩是背面领工的前置
        self.assertTrue(self.svc.get_sheet("S1")["front"]["embossed"])
        self.svc.advance_clock({"tick": back["start"]})
        self.svc.claim_assignment(back["id"])
        self.svc.advance_clock({"tick": back["end"]})
        r = self.svc.report_assignment(back["id"])
        self.assertEqual(r["order_status"], "done")
        sheet = self.svc.get_sheet("S1")
        self.assertEqual(sheet["status"], "committed")
        # 两面完工后夹具释放
        occ = self.svc.occupancy_view()
        self.assertFalse(any(j["occupied"] for j in occ["jigs"]))

    def test_conflict_report_rejected(self):
        faces = self._publish_one()
        f = faces["front"]
        self.svc.advance_clock({"tick": f["start"]})
        self.svc.claim_assignment(f["id"])
        self.svc.advance_clock({"tick": f["end"]})
        with self.assertRaises(ApiError) as cm:
            self.svc.report_assignment(f["id"], {"offset": f["offset"] + 1})
        self.assertEqual(cm.exception.code, "CONFLICT_REPORT")
        # 被拒后原身份仍可按原指令回报
        self.svc.report_assignment(f["id"], {"offset": f["offset"]})

    def test_republish_replaces_unclaimed_but_keeps_claimed_identity(self):
        self._order("O1", "S1", latest_finish=12)
        self._order("O2", "S2", latest_finish=12)
        view = self.svc.publish_schedule()
        front1 = next(a for a in view["assignments"]
                      if a["order_id"] == "O1" and a["face"] == "front")
        self.svc.advance_clock({"tick": front1["start"]})
        self.svc.claim_assignment(front1["id"])
        # 重新发布：O1 的领工身份保留，其它未领工安排失效
        view2 = self.svc.publish_schedule()
        kept = self.svc.list_assignments()["assignments"]
        claimed = [a for a in kept if a["status"] == "claimed"]
        self.assertEqual([a["id"] for a in claimed], [front1["id"]])
        self.assertTrue(all(a["status"] != "scheduled" or
                            a["generation"] == 2 for a in kept))
        # 旧身份仍可按原指令回报
        self.svc.advance_clock({"tick": front1["end"]})
        r = self.svc.report_assignment(front1["id"])
        self.assertFalse(r["idempotent"])

    def test_downtime_invalidates_unclaimed_immediately(self):
        faces = self._publish_one()
        r = self.svc.add_downtime("M1", {"start": 0, "end": 24})
        self.assertIn(faces["front"]["id"], r["invalidated_assignments"])
        with self.assertRaises(ApiError) as cm:
            self.svc.claim_assignment(faces["front"]["id"])
        self.assertEqual(cm.exception.code, "ASSIGNMENT_INVALID")

    def test_in_progress_sheet_cannot_scrap(self):
        faces = self._publish_one()
        f = faces["front"]
        self.svc.advance_clock({"tick": f["start"]})
        self.svc.claim_assignment(f["id"])
        with self.assertRaises(ApiError) as cm:
            self.svc.scrap_sheet("S1", "想报废")
        self.assertEqual(cm.exception.code, "FACE_IN_PROGRESS")

    def test_production_sheet_cannot_emboss_or_ship_early(self):
        self._publish_one()
        with self.assertRaises(ApiError) as cm:
            self.svc.emboss_face("S1", {"front": {"offset": 0},
                                        "back": {"offset": 0}})
        self.assertEqual(cm.exception.code, "PRODUCTION_SHEET_LOCKED")
        # 两面完工前不能出货
        self.svc.create_subscription({
            "id": "SUB1", "resident_id": "R1", "paper_type_id": "P1",
            "required_pages": [{"content_id": "C1", "page_order": 1}]})
        with self.assertRaises(ApiError) as cm:
            self.svc.ship_fascicle({"subscription_id": "SUB1",
                                    "sheet_ids": ["S1"]})
        self.assertEqual(cm.exception.code, "PRODUCTION_NOT_FINISHED")

    def test_clock_only_moves_forward(self):
        self.svc.advance_clock({"tick": 5})
        with self.assertRaises(ApiError) as cm:
            self.svc.advance_clock({"tick": 4})
        self.assertEqual(cm.exception.code, "CLOCK_MOVES_FORWARD_ONLY")

    def test_scrap_releases_jig_after_front_done(self):
        faces = self._publish_one()
        f = faces["front"]
        self.svc.advance_clock({"tick": f["start"]})
        self.svc.claim_assignment(f["id"])
        self.svc.advance_clock({"tick": f["end"]})
        self.svc.report_assignment(f["id"])
        self.assertTrue(self.svc.occupancy_view()["jigs"][0]["occupied"])
        self.svc.scrap_sheet("S1", "背面做坏了")
        occ = self.svc.occupancy_view()
        self.assertFalse(any(j["occupied"] for j in occ["jigs"]))

    def test_open_jig_hold_blocks_other_order_in_republish(self):
        # O1 正面完工后不排/不做背面：J1 开放持有，新来的同夹具单只能用别的夹具
        self._order("O1", "S1", latest_finish=24)
        self._order("O2", "S2", latest_finish=24)
        view = self.svc.publish_schedule()
        f1 = next(a for a in view["assignments"]
                  if a["order_id"] == "O1" and a["face"] == "front")
        self.svc.advance_clock({"tick": f1["start"]})
        self.svc.claim_assignment(f1["id"])
        self.svc.advance_clock({"tick": f1["end"]})
        self.svc.report_assignment(f1["id"])
        # 模拟“本班排不上背面”：把 O1 的背面工时拉长到班次剩余时间容纳不下
        o1 = self.svc.store.orders["O1"]
        o1["back"]["duration"] = 23
        view2 = self.svc.publish_schedule()
        # O1 未排入但夹具仍由它持有
        self.assertIn("O1", {u["order_id"]
                             for u in view2["schedule"]["unscheduled"]})
        holder = self.svc._jig_holder(f1["jig_id"])
        self.assertEqual(holder, "O1")
        # O2 的任何作业都不能再用 J1
        self.assertTrue(all(a["jig_id"] != f1["jig_id"]
                            for a in view2["assignments"]
                            if a["order_id"] == "O2"))

    def test_actual_front_offset_used_in_reschedule_verify(self):
        # 正面实绩固定后：重排只枚举背面，且背面链沿用正面锁定的同一夹具
        self._order("O1", "S1", latest_finish=12)
        view = self.svc.publish_schedule()
        f = next(a for a in view["assignments"] if a["face"] == "front")
        self.svc.advance_clock({"tick": f["start"]})
        self.svc.claim_assignment(f["id"])
        self.svc.advance_clock({"tick": f["end"]})
        self.svc.report_assignment(f["id"])
        order = self.svc.store.orders["O1"]
        sheet = self.svc.get_sheet("S1")
        # 服务层重算可行对时，正面以实绩偏移为 fixed_front（几何层保证不变）
        pairs = self.svc._order_feasible_pairs(sheet, order)
        self.assertTrue(pairs)
        self.assertTrue(all(pair[0] == order["front"]["actual_offset"]
                            for pair in pairs))
        # 重排后的背面作业仍用正面锁定的夹具
        view2 = self.svc.publish_schedule()
        back = next(a for a in view2["assignments"] if a["face"] == "back")
        self.assertEqual(back["jig_id"], f["jig_id"])
        # 背面起点满足“从正面实绩确认时刻起算等待期”
        self.assertGreaterEqual(
            back["start"],
            order["front"]["confirmed_tick"] + order["min_wait"])

    def test_dedup_keeps_geometrically_feasible_offset_pair(self):
        # 直接构造 feasible_pairs 非矩形的场景：可行对只有 (1,-1) 与 (-1,1)，
        # 不存在 (-1,-1)/(1,1)。资源三元组折叠后代表必须落在真实可行对上。
        from app.scheduling import Scheduler
        order = {
            "id": "OX", "sheet_id": "S1", "paper_type_id": "P1",
            "paper_allowed_offsets": [-1, 0, 1],
            "earliest_start": 0, "latest_finish": 24, "min_wait": 0,
            "jig_id": None,
            "front": {"duration": 1, "embossed": False, "actual_offset": None,
                      "confirmed_tick": None},
            "back": {"duration": 1, "embossed": False, "actual_offset": None,
                     "confirmed_tick": None},
            "feasible_pairs": [[1, -1], [-1, 1]],
            "status": "open",
        }
        sch = Scheduler(
            now_tick=0, shift={"start": 0, "end": 24},
            machines={m["id"]: m for m in self.svc.list_machines()},
            jigs={j["id"]: j for j in self.svc.list_jigs()},
            orders=[order], busy_machines=set(), jig_busy=[],
            frozen_sheets=set())
        chains = sch._dedupe_chains(sch._chains_for_order(order))
        feasible = {tuple(p) for p in order["feasible_pairs"]}
        for c in chains:
            pair = (c["front"]["offset"], c["back"]["offset"])
            self.assertIn(pair, feasible,
                          f"折叠代表 {pair} 不是几何可行对")
        self.assertTrue(chains)

    def test_publish_is_identical_across_repeated_runs(self):
        # 全新存储上重复构造同一状态，两次排程指纹必须逐字段一致
        def build_and_publish():
            svc = BrailleService(Store())
            svc.create_paper_type(PAPER)
            svc.intake_page({"content_id": "C1", "page_order": 1})
            for i in range(1, 7):
                svc.intake_sheet(dict(
                    id=f"S{i}", content_id="C1", page_order=1,
                    paper_type_id="P1", order_no=i, **GOOD_DOTS))
            for mid, offs in (("M1", [-1, 0, 1]), ("M2", [-1, 0, 1]),
                              ("M3", [0])):
                svc.register_machine({"id": mid, "paper_types": ["P1"],
                                      "offsets": offs, "downtimes": []})
            for j in range(1, 4):
                svc.register_jig({"id": f"J{j}", "paper_types": ["P1"]})
            svc.set_shift({"start": 0, "end": 24})
            for i in range(1, 7):
                svc.intake_order({"id": f"O{i}", "sheet_id": f"S{i}",
                                  "earliest_start": 0, "latest_finish": 24,
                                  "front_duration": 2, "back_duration": 2,
                                  "min_wait": 1})
            v = svc.publish_schedule()
            return sorted((a["order_id"], a["face"], a["machine_id"],
                           a["jig_id"], a["offset"], a["start"], a["end"])
                          for a in v["assignments"])
        self.assertEqual(build_and_publish(), build_and_publish())


if __name__ == "__main__":
    unittest.main()
