# -*- coding: utf-8 -*-
"""核心规则单元测试：python -m unittest discover -s tests -v"""
import unittest

from app.geometry import PaperType, feasible_offsets, transform_point, verify_faces
from app.service import ApiError, BrailleService
from app.storage import Store


def paper(**kw):
    base = dict(id="P1", name="t", width=8, height=6,
                allowed_offsets=[-1, 0, 1], min_distance=2,
                binding_margin={"left": 1, "right": 0, "top": 0, "bottom": 0})
    base.update(kw)
    return PaperType.from_dict(base)


class GeometryTest(unittest.TestCase):
    def test_back_mirror_then_offset(self):
        # 背面先 W-1-x 再按读向加偏移；LTR: (3,2) W=8 -> (4+off, 2)
        self.assertEqual(transform_point([3, 2], "back", 1, 8, "LTR"), (5, 2))
        # RTL 时偏移沿 -x
        self.assertEqual(transform_point([3, 2], "back", 1, 8, "RTL"), (3, 2))
        # 正面 LTR 直接加偏移
        self.assertEqual(transform_point([3, 2], "front", 1, 8, "LTR"), (4, 2))

    def test_out_of_bounds(self):
        r = verify_faces(paper(), [[7, 0]], [], 1, 0)
        self.assertFalse(r["ok"])
        self.assertEqual(r["errors"][0]["code"], "OUT_OF_BOUNDS")

    def test_binding_margin(self):
        r = verify_faces(paper(), [[0, 0]], [], 0, 0)
        self.assertFalse(r["ok"])
        self.assertEqual(r["errors"][0]["code"], "BINDING_MARGIN")

    def test_equal_distance_is_allowed(self):
        # 最小距离 2：等于 2 可用，低于 2 冲突
        r_ok = verify_faces(paper(), [[3, 2]], [[2, 2]], 0, 0)
        self.assertTrue(r_ok)
        self.assertEqual(r_ok["min_observed_distance"], 2)
        r_bad = verify_faces(paper(), [[3, 2]], [[3, 2]], 0, 0)
        self.assertFalse(r_bad["ok"])
        self.assertTrue(any(e["code"] == "DOT_REPULSION" for e in r_bad["errors"]))

    def test_independent_face_offsets(self):
        # 同一夹具两面可使用不同偏移（该点集在 9 种组合下均合格）
        schemes = feasible_offsets(paper(),
                                   [[3, 2], [4, 2]], [[2, 4], [1, 0]])
        pairs = {(s["front_offset"], s["back_offset"]) for s in schemes}
        self.assertIn((1, -1), pairs)
        self.assertTrue(any(a != b for a, b in pairs))

    def test_fixed_face_locked_in_enumeration(self):
        schemes = feasible_offsets(paper(),
                                   [[3, 3], [5, 3]], [[2, 1], [4, 5]],
                                   fixed_front=-1)
        self.assertTrue(schemes)
        self.assertTrue(all(s["front_offset"] == -1 for s in schemes))


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.svc = BrailleService(Store())
        self.svc.create_paper_type({
            "id": "P1", "width": 8, "height": 6, "allowed_offsets": [-1, 0, 1],
            "min_distance": 2,
            "binding_margin": {"left": 1, "right": 0, "top": 0, "bottom": 0}})
        self.svc.create_paper_type({
            "id": "P2", "width": 10, "height": 6, "allowed_offsets": [0, 2],
            "min_distance": 2, "binding_margin": {"left": 0, "right": 0,
                                                  "top": 0, "bottom": 0}})
        self.svc.intake_page({"content_id": "C1", "page_order": 1})
        self.svc.intake_page({"content_id": "C1", "page_order": 2})
        self.sheet_dots = dict(
            content_id="C1", paper_type_id="P1",
            front_dots=[[3, 2], [4, 2]], back_dots=[[2, 4], [1, 0]])

    def _sheet(self, sid, order, page, dots=None):
        d = dict(self.sheet_dots, id=sid, order_no=order, page_order=page)
        if dots:
            d.update(dots)
        return self.svc.intake_sheet(d)

    def test_paper_changeable_only_before_any_emboss(self):
        s = self._sheet("S1", 1, 1)
        plan = self.svc.plan_offsets(
            "S1", {"candidate_paper_type_ids": ["P1", "P2"], "apply": True})
        self.assertTrue(plan["paper_type_changeable"])
        # P2 的方案被选中也可能；至少两纸型都参与枚举
        self.assertEqual(set(plan["schemes_by_paper_type"]), {"P1", "P2"})
        self.svc.emboss_face("S1", {"front": {"offset": plan["chosen"]["front_offset"]},
                                    "back": {"offset": plan["chosen"]["back_offset"]}})
        plan2 = self.svc.plan_offsets(
            "S1", {"candidate_paper_type_ids": ["P1", "P2"]})
        self.assertFalse(plan2["paper_type_changeable"])
        self.assertEqual(list(plan2["schemes_by_paper_type"]), [s["paper_type_id"]])

    def test_embossed_offset_cannot_change(self):
        self._sheet("S1", 1, 1)
        self.svc.emboss_face("S1", {"front": {"offset": 1}, "back": {"offset": -1}})
        with self.assertRaises(ApiError) as cm:
            self.svc.emboss_face("S1", {"front": {"offset": 0}})
        self.assertEqual(cm.exception.code, "OFFSET_LOCKED")

    def test_unqualified_sheet_scrapped_not_shippable(self):
        self._sheet("SB", 9, 2, dots={
            "front_dots": [[2, 1], [3, 1]], "back_dots": [[2, 1], [5, 1]]})
        self.assertEqual(self.svc.plan_offsets("SB")["schemes"], [])
        self.svc.scrap_sheet("SB", "无可行定位")
        with self.assertRaises(ApiError) as cm:
            self.svc.plan_offsets("SB")
        self.assertEqual(cm.exception.code, "ALREADY_SCRAPPED")

    def test_pair_requires_adjacency_and_same_revision(self):
        self._sheet("S1", 1, 1)
        self._sheet("S2", 2, 2)
        self._sheet("S9", 9, 2, dots={
            "front_dots": [[3, 3], [5, 3]], "back_dots": [[2, 1], [4, 5]]})
        for sid, fo, bo in (("S1", 1, -1), ("S2", -1, 1), ("S9", -1, 1)):
            self.svc.emboss_face(sid, {"front": {"offset": fo},
                                       "back": {"offset": bo}})
        ok_pair = self.svc.check_pair("S1", "S2")
        self.assertTrue(ok_pair["ok"])
        bad_pair = self.svc.check_pair("S2", "S9")
        self.assertFalse(bad_pair["ok"])
        self.assertFalse(next(c for c in bad_pair["checks"]
                              if c["check"] == "adjacent_order")["ok"])

    def test_reissue_only_for_old_receipt_and_missing_new(self):
        # R1 与 R2 各订一册；只给 R1 出货并签收旧版
        self._sheet("S1", 1, 1)
        self._sheet("S2", 2, 2, dots={
            "front_dots": [[3, 3], [5, 3]], "back_dots": [[2, 1], [4, 5]]})
        for sid, fo, bo in (("S1", 1, -1), ("S2", -1, 1)):
            self.svc.emboss_face(sid, {"front": {"offset": fo},
                                       "back": {"offset": bo}})
        for rid in ("R1", "R2"):
            self.svc.create_subscription({
                "id": f"SUB_{rid}", "resident_id": rid, "paper_type_id": "P1",
                "required_pages": [{"content_id": "C1", "page_order": 1},
                                   {"content_id": "C1", "page_order": 2}]})
        ship = self.svc.ship_fascicle({
            "subscription_id": "SUB_R1", "sheet_ids": ["S1", "S2"]})
        self.svc.confirm_receipt({"shipment_id": ship["id"]})

        # 纠正第2页 -> rev2
        self.svc.intake_page({"content_id": "C1", "page_order": 2})
        self.svc.register_correction({"content_id": "C1", "page_order": 2})
        # 没有新版印张前：依据在列但不能发
        basis = self.svc.reissue_basis()
        self.assertEqual([i["subscription_id"] for i in basis["reissues"]],
                         ["SUB_R1"])
        self.assertFalse(basis["reissues"][0]["can_ship"])

        self._sheet("S4", 2, 2, dots={
            "front_dots": [[3, 3], [5, 3]], "back_dots": [[2, 1], [4, 5]]})
        self.svc.emboss_face("S4", {"front": {"offset": -1},
                                    "back": {"offset": 1}})
        basis = self.svc.reissue_basis()
        self.assertEqual(basis["reissues"][0]["candidate_sheet_id"], "S4")
        rship = self.svc.ship_reissue({
            "subscription_id": "SUB_R1", "content_id": "C1",
            "page_order": 2, "sheet_id": "S4"})

        # 已发补件不能重复占用
        self._sheet("S5", 2, 2, dots={
            "front_dots": [[3, 3], [5, 3]], "back_dots": [[2, 1], [4, 5]]})
        self.svc.emboss_face("S5", {"front": {"offset": -1},
                                    "back": {"offset": 1}})
        with self.assertRaises(ApiError) as cm:
            self.svc.ship_reissue({
                "subscription_id": "SUB_R1", "content_id": "C1",
                "page_order": 2, "sheet_id": "S5"})
        self.assertEqual(cm.exception.code, "REISSUE_OCCUPIED")

        # R2 从未收旧页，不构成补发，只能走正常队列
        self.assertEqual(
            [i["subscription_id"] for i in self.svc.reissue_basis()["reissues"]],
            [])

        # 签收明细保留，且包含 rev1 与 rev2 两个版本的同页记录
        self.svc.confirm_receipt({"shipment_id": rship["id"]})
        rows = [r for r in self.svc.store.receipts
                if r["subscription_id"] == "SUB_R1"
                and r["content_id"] == "C1" and r["page_order"] == 2]
        self.assertEqual(sorted(r["revision"] for r in rows), [1, 2])

    def test_subscription_change_keeps_receipts_and_recomputes_queue(self):
        self._sheet("S1", 1, 1)
        self._sheet("S2", 2, 2, dots={
            "front_dots": [[3, 3], [5, 3]], "back_dots": [[2, 1], [4, 5]]})
        for sid, fo, bo in (("S1", 1, -1), ("S2", -1, 1)):
            self.svc.emboss_face(sid, {"front": {"offset": fo},
                                       "back": {"offset": bo}})
        self.svc.create_subscription({
            "id": "SUB_X", "resident_id": "X", "paper_type_id": "P1",
            "required_pages": [{"content_id": "C1", "page_order": 1},
                               {"content_id": "C1", "page_order": 2}]})
        ship = self.svc.ship_fascicle({
            "subscription_id": "SUB_X", "sheet_ids": ["S1", "S2"]})
        self.svc.confirm_receipt({"shipment_id": ship["id"]})
        self.svc.update_subscription("SUB_X", {"status": "cancelled"})
        self.assertEqual(self.svc.build_queue("SUB_X"), [])
        self.assertEqual(len(self.svc.store.receipts), 2)  # 已签收明细保留

    def test_old_revision_cannot_ship_after_correction(self):
        self._sheet("S1", 1, 1)
        self._sheet("S2", 2, 2, dots={
            "front_dots": [[3, 3], [5, 3]], "back_dots": [[2, 1], [4, 5]]})
        for sid, fo, bo in (("S1", 1, -1), ("S2", -1, 1)):
            self.svc.emboss_face(sid, {"front": {"offset": fo},
                                       "back": {"offset": bo}})
        self.svc.create_subscription({
            "id": "SUB_Y", "resident_id": "Y", "paper_type_id": "P1",
            "required_pages": [{"content_id": "C1", "page_order": 1},
                               {"content_id": "C1", "page_order": 2}]})
        self.svc.intake_page({"content_id": "C1", "page_order": 2})  # rev2
        with self.assertRaises(ApiError) as cm:
            self.svc.ship_fascicle({
                "subscription_id": "SUB_Y", "sheet_ids": ["S1", "S2"]})
        self.assertEqual(cm.exception.code, "REVISION_MISMATCH")


if __name__ == "__main__":
    unittest.main()
