# -*- coding: utf-8 -*-
"""原纸批次追溯 / 召回单元测试：python -m unittest discover -s tests -v

覆盖：
- 有序/无序换包的张数守恒、纸型一致、包退役与取纸端编号；
- 单位容量流给出的确定/可能/排除判定与可达上下界；
- 证据补录（含已取走/旧包张位）、矛盾证据拒绝、一条证据同时改判两处；
- 召回发起/解除对领料、普通出货、纠正页补发、待发队列的拦截；
- 多召回并存、无来源旧印张列为无法追溯、换包不解除召回；
- 快照持久化重启后续判。
"""
import os
import tempfile
import unittest

from app.service import ApiError, BrailleService
from app.storage import Store


def make_service(snapshot=None):
    svc = BrailleService(Store(snapshot))
    svc.create_paper_type({
        "id": "P1", "width": 8, "height": 6,
        "allowed_offsets": [-1, 0, 1], "min_distance": 2,
        "binding_margin": {"left": 1, "right": 0, "top": 0, "bottom": 0}})
    return svc


def batches(svc, *ids):
    for bid in ids:
        svc.create_paper_batch({"id": bid, "paper_type_id": "P1"})


def pack(svc, pid, bid, size):
    return svc.intake_paper_pack({"id": pid, "batch_id": bid, "size": size})


def sheet(svc, sid, order=1, draw_pack=None):
    d = {"id": sid, "content_id": "C1", "page_order": 1,
         "paper_type_id": "P1", "order_no": order}
    if draw_pack:
        d["draw"] = {"pack_id": draw_pack}
    svc.intake_sheet(d)
    svc.emboss_face(sid, {"front": {"offset": 0}, "back": {"offset": 0}})
    return sid


def page(svc):
    svc.intake_page({"content_id": "C1", "page_order": 1})


class RepackTest(unittest.TestCase):
    def setUp(self):
        self.svc = make_service()
        batches(self.svc, "B1", "B2")

    def test_intake_and_pack_positions(self):
        pack(self.svc, "K1", "B1", 3)
        detail = self.svc.get_paper_pack("K1")
        self.assertEqual(detail["pack"]["remaining"], 3)
        self.assertEqual([p["position"] for p in detail["positions"]], [1, 2, 3])
        self.assertTrue(all(p["in_stock"] for p in detail["positions"]))

    def test_repack_requires_conservation_and_same_type(self):
        pack(self.svc, "K1", "B1", 2)
        pack(self.svc, "K2", "B2", 2)
        with self.assertRaises(ApiError) as cm:
            self.svc.repack_paper({
                "inputs": ["K1", "K2"],
                "outputs": [{"id": "M1", "size": 3}]})
        self.assertEqual(cm.exception.code, "COUNT_MISMATCH")
        # 纸型不同拒绝
        self.svc.create_paper_type({
            "id": "P2", "width": 10, "height": 6, "allowed_offsets": [0],
            "min_distance": 2, "binding_margin": {}})
        self.svc.create_paper_batch({"id": "B3", "paper_type_id": "P2"})
        pack(self.svc, "K3", "B3", 1)
        with self.assertRaises(ApiError) as cm:
            self.svc.repack_paper({
                "inputs": ["K1", "K3"],
                "outputs": [{"id": "M2", "size": 3}]})
        self.assertEqual(cm.exception.code, "PAPER_TYPE_MISMATCH")

    def test_ordered_repack_fixed_mapping_and_retirement(self):
        pack(self.svc, "K1", "B1", 2)   # B1,B1
        pack(self.svc, "K2", "B2", 2)   # B2,B2
        move = self.svc.repack_paper({
            "inputs": ["K1", "K2"],
            "outputs": [{"id": "M1", "size": 3}, {"id": "M2", "size": 1}],
            "ordered": True})
        origins = {(o["pack_id"], o["position"]):
                   (o["origin_pack"], o["origin_position"])
                   for o in move["output_origins"]}
        # 按旧包次序、取纸方向拼接：M1#1..2 <- K1#1..2, M1#3 <- K2#1, M2#1 <- K2#2
        self.assertEqual(origins[("M1", 1)], ("K1", 1))
        self.assertEqual(origins[("M1", 3)], ("K2", 1))
        self.assertEqual(origins[("M2", 1)], ("K2", 2))
        # 旧包退役但记录可查
        self.assertEqual(self.svc.get_paper_pack("K1")["pack"]["status"],
                         "retired")
        self.assertEqual(self.svc.get_paper_pack("M1")["pack"]["status"],
                         "active")
        with self.assertRaises(ApiError) as cm:
            self.svc.repack_paper({
                "inputs": ["K1"], "outputs": [{"id": "X", "size": 2}]})
        self.assertEqual(cm.exception.code, "PACK_NOT_ACTIVE")


class RecallClassificationTest(unittest.TestCase):
    def setUp(self):
        self.svc = make_service()
        batches(self.svc, "B1", "B2")
        pack(self.svc, "K1", "B1", 2)
        pack(self.svc, "K2", "B2", 2)
        # 无序混装：4 张（2 B1 + 2 B2）任意分进 M1、M2
        self.svc.repack_paper({
            "inputs": ["K1", "K2"],
            "outputs": [{"id": "M1", "size": 2}, {"id": "M2", "size": 2}]})
        self.svc.start_recall({"id": "R1", "batch_id": "B1"})

    def test_unordered_each_slot_possible_and_bounds(self):
        view = self.svc.recall_view("R1")
        for pk in view["stock_packs"]:
            # 单包 2 个槽，B1 共 2 张：每槽可能命中，包内 0..2
            self.assertTrue(all(p["hit"] == "possible"
                                for p in pk["positions"]))
            self.assertEqual(pk["hit_bounds"], {"min": 0, "max": 2})
        # 全局 B1 命中总数恰好为 2（界可由完整去向记录达到）
        led = self.svc.ledger
        allg = led._all_terminal_groups()
        self.assertEqual(led._min_hits("B1", allg, allg), 2)
        self.assertEqual(led._max_hits("B1", allg), 2)

    def test_ordered_repack_gives_definite_and_excluded(self):
        svc = make_service()
        batches(svc, "B1", "B2")
        pack(svc, "A1", "B1", 2)
        pack(svc, "A2", "B2", 2)
        svc.repack_paper({
            "inputs": ["A1", "A2"],
            "outputs": [{"id": "N1", "size": 2}, {"id": "N2", "size": 2}],
            "ordered": True})
        svc.start_recall({"id": "RR", "batch_id": "B1"})
        view = svc.recall_view("RR")
        n1 = next(p for p in view["stock_packs"] if p["pack_id"] == "N1")
        n2 = next(p for p in view["stock_packs"] if p["pack_id"] == "N2")
        self.assertEqual([p["hit"] for p in n1["positions"]],
                         ["definite", "definite"])
        self.assertTrue(all(p["hit"] == "excluded" for p in n2["positions"]))
        self.assertEqual(n1["hit_bounds"], {"min": 2, "max": 2})
        self.assertEqual(n2["hit_bounds"], {"min": 0, "max": 0})


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.svc = make_service()
        batches(self.svc, "B1", "B2")
        pack(self.svc, "K1", "B1", 2)
        pack(self.svc, "K2", "B2", 2)
        self.svc.repack_paper({
            "inputs": ["K1", "K2"],
            "outputs": [{"id": "M1", "size": 2}, {"id": "M2", "size": 2}]})
        page(self.svc)
        sheet(self.svc, "S1", draw_pack="M1")   # 取走 M1#1
        self.svc.start_recall({"id": "R1", "batch_id": "B1"})

    def test_one_evidence_reclassifies_two_places(self):
        """补两条证据钉死 M2 全为 B2 后，M1 的两个终端（在库 M1#2 与
        已出货印张 S1）都被改判为确定命中——一条约束链同时改判两处。"""
        view0 = self.svc.recall_view("R1")
        s1_before = next(s for s in view0["sheets"] if s["sheet_id"] == "S1")
        m1_before = next(p for p in view0["stock_packs"]
                         if p["pack_id"] == "M1")
        self.assertEqual(s1_before["hit"], "possible")
        self.assertEqual(m1_before["positions"][0]["hit"], "possible")

        self.svc.add_paper_evidence(
            {"pack_id": "M2", "position": 1, "batch_id": "B2"})
        self.svc.add_paper_evidence(
            {"pack_id": "M2", "position": 2, "batch_id": "B2"})

        view1 = self.svc.recall_view("R1")
        s1_after = next(s for s in view1["sheets"] if s["sheet_id"] == "S1")
        m1_after = next(p for p in view1["stock_packs"]
                        if p["pack_id"] == "M1")
        self.assertEqual(s1_after["hit"], "definite")
        self.assertEqual(m1_after["positions"][0]["hit"], "definite")
        self.assertEqual(m1_after["hit_bounds"], {"min": 1, "max": 1})

    def test_contradictory_evidence_cannot_change_known_result(self):
        # 入库包 K2 整包属 B2，声称其张位是 B1 必须拒绝
        with self.assertRaises(ApiError) as cm:
            self.svc.add_paper_evidence(
                {"pack_id": "K2", "position": 1, "batch_id": "B1"})
        self.assertEqual(cm.exception.code, "EVIDENCE_CONFLICT")
        # 同一物理张位两种批次直接矛盾
        self.svc.add_paper_evidence(
            {"pack_id": "M2", "position": 1, "batch_id": "B2"})
        with self.assertRaises(ApiError) as cm:
            self.svc.add_paper_evidence(
                {"pack_id": "M2", "position": 1, "batch_id": "B1"})
        self.assertEqual(cm.exception.code, "EVIDENCE_CONFLICT")
        # 全局矛盾：B2 只有 2 张，却要求 3 个不同张位都是 B2
        self.svc.add_paper_evidence(
            {"pack_id": "M2", "position": 2, "batch_id": "B2"})
        with self.assertRaises(ApiError) as cm:
            self.svc.add_paper_evidence(
                {"pack_id": "M1", "position": 2, "batch_id": "B2"})
        self.assertEqual(cm.exception.code, "EVIDENCE_CONFLICT")
        # 已知结果不被改变：M2#1 仍是 B2
        self.assertTrue(any(
            e["pack_id"] == "M2" and e["position"] == 1
            and e["batch_id"] == "B2"
            for e in self.svc.list_paper_evidence()))

    def test_evidence_on_drawn_and_retired_slots(self):
        # 已取走的张位（M1#1 是 S1 的来源）可补证据
        self.svc.add_paper_evidence(
            {"pack_id": "M1", "position": 1, "batch_id": "B1"})
        # 退役旧包张位可补证据
        self.svc.add_paper_evidence(
            {"pack_id": "K2", "position": 1, "batch_id": "B2"})
        self.assertEqual(len(self.svc.list_paper_evidence()), 2)
        # 同事实重复补录幂等
        before = len(self.svc.list_paper_evidence())
        self.svc.add_paper_evidence(
            {"pack_id": "K2", "position": 1, "batch_id": "B2"})
        self.assertEqual(len(self.svc.list_paper_evidence()), before)


class RecallHoldTest(unittest.TestCase):
    def setUp(self):
        self.svc = make_service()
        batches(self.svc, "B1", "B2")
        pack(self.svc, "K1", "B1", 3)
        pack(self.svc, "K2", "B2", 3)
        self.svc.repack_paper({
            "inputs": ["K1", "K2"],
            "outputs": [{"id": "M1", "size": 3}, {"id": "M2", "size": 3}]})
        page(self.svc)
        sheet(self.svc, "S1", draw_pack="M1")
        sheet(self.svc, "S2", order=2, draw_pack="M2")
        # 无来源记录的旧印张
        sheet(self.svc, "S0", order=3)
        self.svc.create_subscription({
            "id": "SUB", "resident_id": "R", "paper_type_id": "P1",
            "required_pages": [{"content_id": "C1", "page_order": 1}]})
        self.svc.start_recall({"id": "R1", "batch_id": "B1"})

    def test_draw_from_held_pack_blocked(self):
        with self.assertRaises(ApiError) as cm:
            sheet(self.svc, "S3", order=4, draw_pack="M1")
        self.assertEqual(cm.exception.code, "RECALL_HOLD")

    def test_shipment_and_queue_blocked_including_untraceable(self):
        for sid in ("S1", "S0"):
            with self.assertRaises(ApiError) as cm:
                self.svc.ship_fascicle(
                    {"subscription_id": "SUB", "sheet_ids": [sid]})
            self.assertEqual(cm.exception.code, "RECALL_HOLD")
        # 待发队列不把被拦印张当可用
        group = self.svc.build_queue("SUB")[0]["groups"][0]
        self.assertFalse(group["available"])
        # 无来源印张列为无法追溯且被拦
        trace = self.svc.sheet_trace("S0")
        self.assertFalse(trace["traceable"])
        self.assertEqual(trace["recall_hits"][0]["hit"], "untraceable")
        self.assertTrue(trace["blocked"])

    def test_reissue_candidate_reflects_hold(self):
        # 先解除召回，正常出货并签收旧版 S1
        self.svc.release_recall("R1", {})
        ship = self.svc.ship_fascicle(
            {"subscription_id": "SUB", "sheet_ids": ["S1"]})
        self.svc.confirm_receipt({"shipment_id": ship["id"]})
        # 纠正出新版本
        self.svc.intake_page({"content_id": "C1", "page_order": 1})
        self.svc.register_correction({"content_id": "C1", "page_order": 1})
        sheet(self.svc, "S4", order=4, draw_pack="M2")
        # 重新召回后，补发候选不得是被拦印张
        self.svc.start_recall({"id": "R2", "batch_id": "B1"})
        item = self.svc.reissue_basis()["reissues"][0]
        self.assertIsNone(item["candidate_sheet_id"])
        self.assertFalse(item["can_ship"])
        with self.assertRaises(ApiError) as cm:
            self.svc.ship_reissue({
                "subscription_id": "SUB", "content_id": "C1",
                "page_order": 1, "sheet_id": "S4"})
        self.assertEqual(cm.exception.code, "RECALL_HOLD")

    def test_repack_during_recall_keeps_recall_and_bounds(self):
        # 在库纸仍可换包以隔开确认无问题的纸，召回不解除
        self.svc.repack_paper({
            "inputs": ["M1"],
            "outputs": [{"id": "N1", "size": 2}]})
        self.assertEqual(self.svc.list_recalls()[0]["status"], "active")
        view = self.svc.recall_view("R1")
        n1 = next(p for p in view["stock_packs"] if p["pack_id"] == "N1")
        self.assertEqual(n1["hit_bounds"], {"min": 0, "max": 2})

    def test_release_lifts_hold_and_multiple_recalls(self):
        # 两批次同时召回
        self.svc.start_recall({"id": "R2", "batch_id": "B2"})
        self.assertTrue(self.svc.sheet_trace("S1")["blocked"])
        # 只解除 B1，S1 对 B2 仍可能命中，继续被拦
        self.svc.release_recall("R1", {})
        self.assertTrue(self.svc.sheet_trace("S1")["blocked"])
        self.svc.release_recall("R2", {})
        self.assertFalse(self.svc.sheet_trace("S1")["blocked"])
        ship = self.svc.ship_fascicle(
            {"subscription_id": "SUB", "sheet_ids": ["S1"]})
        self.assertIn(ship["id"], {s["id"] for s in self.svc.list_shipments()})


class ShipmentContactTest(unittest.TestCase):
    def test_contact_list_and_bounds_after_evidence(self):
        svc = make_service()
        batches(svc, "B1", "B2")
        pack(svc, "K1", "B1", 2)
        pack(svc, "K2", "B2", 2)
        svc.repack_paper({
            "inputs": ["K1", "K2"],
            "outputs": [{"id": "M1", "size": 2}, {"id": "M2", "size": 2}]})
        page(svc)
        sheet(svc, "S1", draw_pack="M1")
        svc.create_subscription({
            "id": "SUB", "resident_id": "收件人甲", "paper_type_id": "P1",
            "required_pages": [{"content_id": "C1", "page_order": 1}]})
        ship = svc.ship_fascicle(
            {"subscription_id": "SUB", "sheet_ids": ["S1"],
             "idempotency_key": "SH1"})
        svc.confirm_receipt({"shipment_id": ship["id"]})
        svc.start_recall({"id": "R1", "batch_id": "B1"})
        # 证据改判 S1 为确定命中
        svc.add_paper_evidence(
            {"pack_id": "M2", "position": 1, "batch_id": "B2"})
        svc.add_paper_evidence(
            {"pack_id": "M2", "position": 2, "batch_id": "B2"})
        view = svc.recall_view("R1")
        self.assertEqual(len(view["shipments_to_contact"]), 1)
        row = view["shipments_to_contact"][0]
        self.assertEqual(row["resident_id"], "收件人甲")
        self.assertTrue(row["received"])           # 已签收
        self.assertEqual([x["sheet_id"] for x in row["sheets"]], ["S1"])
        self.assertEqual(row["traceable_hit_bounds"], {"min": 1, "max": 1})
        # 历史出货与签收保留
        self.assertEqual(svc.list_shipments()[0]["received_at"],
                         ship["received_at"])


class PersistenceTest(unittest.TestCase):
    def test_recall_state_survives_restart(self):
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        try:
            svc = make_service(path)
            batches(svc, "B1", "B2")
            pack(svc, "K1", "B1", 2)
            pack(svc, "K2", "B2", 2)
            svc.repack_paper({
                "inputs": ["K1", "K2"],
                "outputs": [{"id": "M1", "size": 2}, {"id": "M2", "size": 2}]})
            svc.add_paper_evidence(
                {"pack_id": "M2", "position": 1, "batch_id": "B2"})
            svc.start_recall({"id": "R1", "batch_id": "B1"})

            svc2 = BrailleService(Store(path))  # 重新加载快照
            view = svc2.recall_view("R1")
            packs = {p["pack_id"]: p["hit_bounds"] for p in view["stock_packs"]}
            # M2#1 已钉为 B2，M2 至多再容 1 张 B1，故 M1 至少有 1 张 B1
            self.assertEqual(packs["M1"], {"min": 1, "max": 2})
            self.assertEqual(packs["M2"], {"min": 0, "max": 1})
            self.assertEqual(svc2.list_recalls()[0]["status"], "active")
            # 重启后矛盾证据仍被拒绝
            with self.assertRaises(ApiError) as cm:
                svc2.add_paper_evidence(
                    {"pack_id": "M2", "position": 1, "batch_id": "B1"})
            self.assertEqual(cm.exception.code, "EVIDENCE_CONFLICT")
        finally:
            os.remove(path)


if __name__ == "__main__":
    unittest.main()
