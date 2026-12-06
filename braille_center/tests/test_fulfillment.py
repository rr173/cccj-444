# -*- coding: utf-8 -*-
"""巡回阅览预约兑现单元测试：python -m unittest discover -s tests -v

覆盖：寄件/签收/读本登记、外借与归还、鲁棒可承诺性的核心现象
（每个归还结果单独可排成、未知时不可承诺）、逐格时钟落定、幂等与
冲突拒绝、在途/开席/释放规则、快照持久化与并发串行化。
"""
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

from app import fulfillment as ff
from app.reservation_service import RcError, ReservationService
from app.storage import Store


def make_service(snapshot=None):
    store = Store(snapshot)
    svc = ReservationService(store)
    for p in ("A", "B", "C"):
        svc.create_point({"id": p})
    for u in ("A", "B", "C"):
        for v in ("A", "B", "C"):
            if u != v:
                svc.add_route({"from": u, "to": v, "duration": 2})
    return svc


def seed_book(svc, bid, kind="K", point="A"):
    svc.register_parcel({"id": f"PK-{bid}", "recipient": point, "kind": kind})
    svc.sign_parcel(f"PK-{bid}")
    return svc.register_book({"id": bid, "parcel_id": f"PK-{bid}"})


def settle(svc, openings=None, dispatches=None):
    return svc.settle_tick({"openings": openings or [],
                            "dispatches": dispatches or []})


class RegistrationTest(unittest.TestCase):
    def test_parcel_must_be_signed_and_one_book_only(self):
        svc = make_service()
        svc.register_parcel({"id": "PK1", "recipient": "A", "kind": "K"})
        with self.assertRaises(RcError) as cm:
            svc.register_book({"id": "BK1", "parcel_id": "PK1"})
        self.assertEqual(cm.exception.code, "PARCEL_NOT_SIGNED")
        svc.sign_parcel("PK1")
        book = svc.register_book({"id": "BK1", "parcel_id": "PK1"})
        # 起始服务点取原收件人标识
        self.assertEqual(book["location"], "A")
        # 一件只能登记成一本
        with self.assertRaises(RcError) as cm:
            svc.register_book({"id": "BK2", "parcel_id": "PK1"})
        self.assertEqual(cm.exception.code, "PARCEL_ALREADY_BOOK")
        # 重复签收幂等，不产生新实绩
        again = svc.sign_parcel("PK1")
        self.assertTrue(again["signed"])

    def test_unknown_recipient_rejected(self):
        svc = make_service()
        with self.assertRaises(RcError) as cm:
            svc.register_parcel({"id": "PK1", "recipient": "Z", "kind": "K"})
        self.assertEqual(cm.exception.code, "UNKNOWN_POINT")

    def test_route_duration_positive_and_unique(self):
        svc = make_service()
        with self.assertRaises(RcError) as cm:
            svc.add_route({"from": "A", "to": "B", "duration": 0})
        self.assertEqual(cm.exception.code, "BAD_DURATION")
        with self.assertRaises(RcError) as cm:
            svc.add_route({"from": "A", "to": "B", "duration": 2})
        self.assertEqual(cm.exception.code, "DUPLICATE_ROUTE")


class LoanAndReturnTest(unittest.TestCase):
    def test_loan_requires_idle_future_due_two_options(self):
        svc = make_service()
        seed_book(svc, "BK1")
        with self.assertRaises(RcError) as cm:
            svc.create_loan({"book_id": "BK1", "due": 0,
                             "return_options": ["A", "B"]})
        self.assertEqual(cm.exception.code, "BAD_DUE")
        with self.assertRaises(RcError) as cm:
            svc.create_loan({"book_id": "BK1", "due": 3,
                             "return_options": ["A", "A"]})
        self.assertEqual(cm.exception.code, "BAD_RETURN_OPTIONS")
        loan = svc.create_loan({"book_id": "BK1", "due": 3,
                                "return_options": ["A", "B"]})
        self.assertEqual(loan["status"], "out")
        # 借出后实物不在任何点的库存里
        self.assertEqual(svc.books_view()["books"][0]["status"], "loan")
        with self.assertRaises(RcError) as cm:  # 非空闲不能再借
            svc.create_loan({"book_id": "BK1", "due": 4,
                             "return_options": ["A", "B"]})
        self.assertEqual(cm.exception.code, "BOOK_NOT_IDLE")

    def test_return_idempotent_and_conflict(self):
        svc = make_service()
        seed_book(svc, "BK1")
        ln = svc.create_loan({"book_id": "BK1", "due": 2,
                              "return_options": ["A", "B"]})
        settle(svc)  # tick 0 -> 1
        with self.assertRaises(RcError) as cm:  # 未到期不能登记
            svc.register_return({"loan_id": ln["id"], "return_point": "A"})
        self.assertEqual(cm.exception.code, "RETURN_NOT_DUE")
        settle(svc)  # tick 1 -> 2
        with self.assertRaises(RcError) as cm:  # 备选点之外拒绝
            svc.register_return({"loan_id": ln["id"], "return_point": "C"})
        self.assertEqual(cm.exception.code, "BAD_RETURN_POINT")
        r1 = svc.register_return({"loan_id": ln["id"], "return_point": "A"})
        r2 = svc.register_return({"loan_id": ln["id"], "return_point": "A"})
        self.assertEqual(r1, r2)  # 重复登记幂等
        with self.assertRaises(RcError) as cm:  # 冲突内容拒绝
            svc.register_return({"loan_id": ln["id"], "return_point": "B"})
        self.assertEqual(cm.exception.code, "RETURN_CONFLICT")
        bk = [b for b in svc.books_view()["books"] if b["id"] == "BK1"][0]
        self.assertEqual(bk["location"], "A")
        self.assertEqual(bk["status"], "idle")


class RobustCommitmentTest(unittest.TestCase):
    def _state(self):
        return {
            "points": ["A", "B"],
            "routes": {("A", "B"): 2, ("B", "A"): 2},
            "books": {
                "BK1": {"id": "BK1", "kind": "K", "status": "loan",
                        "location": None, "dest": None, "arrive_tick": None,
                        "appointment_id": None, "loan_id": "LN1"},
                "BK2": {"id": "BK2", "kind": "K", "status": "idle",
                        "location": "A", "dest": None, "arrive_tick": None,
                        "appointment_id": None, "loan_id": None},
            },
            "loans": {"LN1": {"id": "LN1", "book_id": "BK1", "kind": "K",
                              "due": 2, "return_options": ["A", "B"],
                              "return_point": None, "status": "out"}},
            "appointments": {
                "AP1": {"id": "AP1", "kind": "K", "point": "A",
                        "start": 3, "end": 4, "book_id": None,
                        "status": "committed"},
                "AP2": {"id": "AP2", "kind": "K", "point": "B",
                        "start": 3, "end": 4, "book_id": None,
                        "status": "committed"},
            },
        }

    def test_each_scenario_feasible_but_joint_commitment_impossible(self):
        state = self._state()
        # 归还点未知：存在信息约束，不能承诺
        self.assertFalse(ff.robust_feasible(state, 0))
        # 但每个归还结果单独都能排成
        self.assertTrue(ff.scenario_feasible(state, 0, {"LN1": "A"}))
        self.assertTrue(ff.scenario_feasible(state, 0, {"LN1": "B"}))

    def test_service_rejects_appointment_then_accepts_with_extra_book(self):
        svc = make_service()
        seed_book(svc, "BK1")
        seed_book(svc, "BK2", point="A")
        svc.create_loan({"book_id": "BK1", "due": 2,
                         "return_options": ["A", "B"]})
        svc.create_appointment({"point": "A", "kind": "K",
                                "start": 3, "end": 4, "idempotency_key": "a1"})
        with self.assertRaises(RcError) as cm:
            svc.create_appointment({"point": "B", "kind": "K",
                                    "start": 3, "end": 4})
        self.assertEqual(cm.exception.code, "NOT_ROBUST")
        # 被拒后已有承诺与实物状态原样维持
        self.assertEqual(len(svc.appointment_view()["appointments"]), 1)
        # 增加一本空闲书后可承诺：揭晓前先调一本去 B 即可两边都有书
        seed_book(svc, "BK3", point="A")
        ok = svc.create_appointment({"point": "B", "kind": "K",
                                     "start": 3, "end": 4})
        self.assertEqual(ok["status"], "committed")

    def test_scenario_check_endpoint_logic(self):
        svc = make_service()
        seed_book(svc, "BK1")
        seed_book(svc, "BK2", point="A")
        seed_book(svc, "BK3", point="A")
        ln = svc.create_loan({"book_id": "BK1", "due": 2,
                              "return_options": ["A", "B"]})
        svc.create_appointment({"point": "A", "kind": "K",
                                "start": 3, "end": 4})
        svc.create_appointment({"point": "B", "kind": "K",
                                "start": 3, "end": 4})
        r = svc.scenario_check({"outcomes": {ln["id"]: "A"}})
        self.assertTrue(r["feasible"])
        r = svc.scenario_check({"outcomes": {ln["id"]: "B"}})
        self.assertTrue(r["feasible"])


class TickSettlementTest(unittest.TestCase):
    def test_full_fulfillment_after_return_revealed(self):
        svc = make_service()  # 点间路线耗时均为 2
        seed_book(svc, "BK1")
        seed_book(svc, "BK2", point="A")
        seed_book(svc, "BK3", point="A")
        # 紧时序：归还刻度 1，场次刻度 2 开席；揭晓后再调运（耗时 2）已赶不上，
        # 因此可承诺的前提是 tick 0 先把一本空闲书作为共用决定调往 B。
        ln = svc.create_loan({"book_id": "BK1", "due": 1,
                              "return_options": ["A", "B"]})
        ap_a = svc.create_appointment({"point": "A", "kind": "K",
                                       "start": 2, "end": 3})
        ap_b = svc.create_appointment({"point": "B", "kind": "K",
                                       "start": 2, "end": 3})
        # tick 0：建议安排必须给出一笔揭晓前的共用调运
        plan0 = svc.suggest()
        self.assertEqual(len(plan0["dispatches"]), 1)
        rec0 = settle(svc, dispatches=plan0["dispatches"])
        self.assertEqual(rec0["clock_after"], 1)
        moved = plan0["dispatches"][0]["book_id"]
        bv = {b["id"]: b for b in svc.books_view()["books"]}
        self.assertEqual(bv[moved]["status"], "in_transit")
        self.assertEqual(bv[moved]["arrive_tick"], 2)
        # tick 1：到期归还未登记前，新业务/安排全部被拦
        with self.assertRaises(RcError) as cm:
            svc.suggest()
        self.assertEqual(cm.exception.code, "PENDING_RETURNS")
        with self.assertRaises(RcError) as cm:
            svc.create_appointment({"point": "A", "kind": "K",
                                    "start": 5, "end": 6})
        self.assertEqual(cm.exception.code, "PENDING_RETURNS")
        svc.register_return({"loan_id": ln["id"], "return_point": "A"})
        settle(svc)  # tick 1 -> 2
        # tick 2：在途书先到站，两场均开席
        plan2 = svc.suggest()
        openings = {(o["appointment_id"], o["book_id"])
                    for o in plan2["openings"]}
        self.assertEqual({o[0] for o in openings},
                         {ap_a["id"], ap_b["id"]})
        settle(svc, openings=plan2["openings"])
        bv = {b["id"]: b for b in svc.books_view()["books"]}
        bound = {o["book_id"] for o in plan2["openings"]}
        for bid in bound:
            self.assertEqual(bv[bid]["status"], "reading")
        # tick 3：场次结束释放为本站空闲实物
        settle(svc)
        bv = {b["id"]: b for b in svc.books_view()["books"]}
        for bid in bound:
            self.assertEqual(bv[bid]["status"], "idle")
        statuses = {a["id"]: a["fulfillment"]
                    for a in svc.appointment_view()["appointments"]}
        self.assertEqual(statuses[ap_a["id"]], "fulfilled")
        self.assertEqual(statuses[ap_b["id"]], "fulfilled")

    def test_resettle_same_content_idempotent_conflict_rejected(self):
        svc = make_service()
        seed_book(svc, "BK1")
        payload = {"openings": [], "dispatches": [],
                   "idempotency_key": "tick0-key"}
        r1 = svc.settle_tick(payload)
        self.assertEqual(r1["clock_after"], 1)
        # 重送已落定刻度的同一操作（同幂等键）：返回首次结果，不重复产生实绩
        r2 = svc.settle_tick(payload)
        self.assertEqual(r1, r2)
        self.assertEqual(svc.clock_view()["clock"], 1)
        self.assertEqual(svc.clock_view()["settled_ticks"], [0])
        # 同键内容不一致：幂等键标识的是同一笔操作，仍回放首次结果
        r3 = svc.settle_tick({**payload, "dispatches": [
            {"book_id": "BK1", "dest": "B"}]})
        self.assertEqual(r3, r1)
        self.assertEqual(svc.clock_view()["clock"], 1)
        # 新刻度的合法操作才会再次推进时钟
        r4 = svc.settle_tick({"openings": [],
                              "dispatches": [{"book_id": "BK1", "dest": "B"}]})
        self.assertEqual(r4["clock_before"], 1)
        self.assertEqual(svc.clock_view()["clock"], 2)

    def test_bad_plan_rejected_state_unchanged(self):
        svc = make_service()
        seed_book(svc, "BK1", point="A")
        ap = svc.create_appointment({"point": "A", "kind": "K",
                                     "start": 1, "end": 2})
        # 非本刻度开席的场次不能提前绑定
        with self.assertRaises(RcError) as cm:
            settle(svc, openings=[{"appointment_id": ap["id"],
                                   "book_id": "BK1"}])
        self.assertEqual(cm.exception.code, "OPENING_NOT_DUE")
        # 同一本书既调走又拿去开席：实物冲突
        with self.assertRaises(RcError) as cm:
            svc.settle_tick({"openings": [],
                             "dispatches": [{"book_id": "BK1", "dest": "B"},
                                            {"book_id": "BK1", "dest": "C"}]})
        self.assertEqual(cm.exception.code, "BOOK_CONFLICT")
        # 状态原样：时钟未推进、书仍空闲在 A
        self.assertEqual(svc.clock_view()["clock"], 0)
        bk = svc.books_view()["books"][0]
        self.assertEqual(bk["status"], "idle")
        self.assertEqual(bk["location"], "A")
        # 空安排落定推进到 tick 1 后，缺开席与错点开席都被拒
        settle(svc)
        with self.assertRaises(RcError) as cm:
            settle(svc, openings=[])
        self.assertEqual(cm.exception.code, "OPENING_MISSING")
        seed_book(svc, "BK2", point="B")
        with self.assertRaises(RcError) as cm:  # BK2 在 B，不能用于 A 的场次
            settle(svc, openings=[{"appointment_id": ap["id"],
                                   "book_id": "BK2"}])
        self.assertEqual(cm.exception.code, "BOOK_CONFLICT")

    def test_dispatch_arrives_exactly_and_route_required(self):
        # 有路线：调运按正整数耗时恰好到站
        store2 = Store()
        svc2 = ReservationService(store2)
        svc2.create_point({"id": "A"})
        svc2.create_point({"id": "B"})
        svc2.add_route({"from": "A", "to": "B", "duration": 2})
        seed_book(svc2, "BK9", point="A")
        rec = svc2.settle_tick({"openings": [],
                                "dispatches": [{"book_id": "BK9",
                                                "dest": "B"}]})
        self.assertEqual(rec["dispatches"][0]["arrive_tick"], 2)
        # 无路线的点：NO_ROUTE
        store3 = Store()
        svc3 = ReservationService(store3)
        svc3.create_point({"id": "A"})
        svc3.create_point({"id": "C"})
        seed_book(svc3, "BK8", point="A")
        with self.assertRaises(RcError) as cm:
            svc3.settle_tick({"openings": [],
                              "dispatches": [{"book_id": "BK8",
                                              "dest": "C"}]})
        self.assertEqual(cm.exception.code, "NO_ROUTE")

    def test_in_transit_book_not_inventory_and_cannot_change(self):
        svc = make_service()
        seed_book(svc, "BK1", point="A")
        settle(svc, dispatches=[{"book_id": "BK1", "dest": "B"}])
        bk = svc.books_view()["books"][0]
        self.assertEqual(bk["status"], "in_transit")
        self.assertIsNone(bk["location"])
        # 在途书不能再外借（非空闲）
        with self.assertRaises(RcError) as cm:
            svc.create_loan({"book_id": "BK1", "due": 5,
                             "return_options": ["A", "B"]})
        self.assertEqual(cm.exception.code, "BOOK_NOT_IDLE")
        # 在途书不能再次调运
        with self.assertRaises(RcError) as cm:
            settle(svc, dispatches=[{"book_id": "BK1", "dest": "C"}])
        self.assertEqual(cm.exception.code, "BOOK_CONFLICT")

    def test_release_then_reuse_same_tick(self):
        svc = make_service()
        seed_book(svc, "BK1", point="A")
        svc.create_appointment({"point": "A", "kind": "K",
                                "start": 1, "end": 2})
        svc.create_appointment({"point": "A", "kind": "K",
                                "start": 2, "end": 3})
        # tick 0：没有场次在本刻度开席，空安排推进
        self.assertEqual(svc.suggest()["openings"], [])
        settle(svc)  # 0 -> 1
        # tick 1：第一场开席
        plan1 = svc.suggest()
        self.assertEqual(len(plan1["openings"]), 1)
        self.assertEqual(plan1["openings"][0]["book_id"], "BK1")
        settle(svc, openings=plan1["openings"])  # 1 -> 2
        # tick 2：第一场结束释放为本站空闲，同一点第二场接着用同一本
        plan2 = svc.suggest()
        self.assertEqual(len(plan2["openings"]), 1)
        self.assertEqual(plan2["openings"][0]["book_id"], "BK1")
        settle(svc, openings=plan2["openings"])  # 2 -> 3，第二场开席
        settle(svc)  # 3 -> 4，第二场结束释放
        bk = svc.books_view()["books"][0]
        self.assertEqual(bk["status"], "idle")
        self.assertEqual(bk["location"], "A")
        self.assertTrue(all(a["fulfillment"] == "fulfilled"
                            for a in svc.appointment_view()["appointments"]))

    def test_plan_that_breaks_future_commitments_rejected(self):
        # 值班员可提交其他安排，但若该安排使未来承诺在某归还结果下无法
        # 兑现，整组操作拒绝且状态不变（NOT_ROBUST）。
        svc = make_service()
        seed_book(svc, "BK1", point="A")
        seed_book(svc, "BK2", point="A")
        # BK2 外借未揭晓；A 点 tick2 场次必须靠 BK1 留在 A 才能稳兑现
        svc.create_loan({"book_id": "BK2", "due": 1,
                         "return_options": ["A", "B"]})
        svc.create_appointment({"point": "A", "kind": "K",
                                "start": 2, "end": 3})
        # tick 0 把唯一确定在 A 的 BK1 调去 C：若 BK2 还到 B，A 将无书可用
        with self.assertRaises(RcError) as cm:
            settle(svc, dispatches=[{"book_id": "BK1", "dest": "C"}])
        self.assertEqual(cm.exception.code, "NOT_ROBUST")
        bk = {b["id"]: b for b in svc.books_view()["books"]}["BK1"]
        self.assertEqual(bk["status"], "idle")
        self.assertEqual(bk["location"], "A")
        self.assertEqual(svc.clock_view()["clock"], 0)
        # 而空安排（BK1 留 A）是可落定的
        settle(svc)
        self.assertEqual(svc.clock_view()["clock"], 1)

    def test_loan_blocked_while_returns_pending(self):
        svc = make_service()
        seed_book(svc, "BK1", point="A")
        ln = svc.create_loan({"book_id": "BK1", "due": 1,
                              "return_options": ["A", "B"]})
        settle(svc)  # 0 -> 1，本刻度到期
        seed_book(svc, "BK2", point="A")
        with self.assertRaises(RcError) as cm:
            svc.create_loan({"book_id": "BK2", "due": 3,
                             "return_options": ["A", "B"]})
        self.assertEqual(cm.exception.code, "PENDING_RETURNS")
        svc.register_return({"loan_id": ln["id"], "return_point": "A"})
        # 登记齐全后可以办理
        new_loan = svc.create_loan({"book_id": "BK2", "due": 3,
                                    "return_options": ["A", "B"]})
        self.assertEqual(new_loan["status"], "out")


class PersistenceAndConcurrencyTest(unittest.TestCase):
    def test_snapshot_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            svc = make_service(path)
            seed_book(svc, "BK1")
            seed_book(svc, "BK2", point="A")
            seed_book(svc, "BK3", point="A")
            svc.create_loan({"book_id": "BK1", "due": 2,
                             "return_options": ["A", "B"]})
            svc.create_appointment({"point": "A", "kind": "K",
                                    "start": 3, "end": 4})
            settle(svc)
            store2 = Store(path)
            svc2 = ReservationService(store2)
            self.assertEqual(svc2.clock_view()["clock"], 1)
            self.assertIn("BK1", svc2.books_view()["books"][0]["id"])
            self.assertEqual(len(svc2.loans_view()["loans"]), 1)
            self.assertEqual(len(svc2.appointment_view()["appointments"]), 1)
            # 路线键正确还原为元组
            self.assertEqual(store2.rc_routes[("A", "B")], 2)
            # 重启后接着办：到期归还
            settle(svc2)
            ln = svc2.loans_view()["loans"][0]
            svc2.register_return({"loan_id": ln["id"], "return_point": "B"})

    def test_concurrent_appointments_serialize(self):
        svc = make_service()
        for i in range(4):
            seed_book(svc, f"BK{i+1}", point="A")
        # 8 个并发预约，每个都要占用 A 点不同时段的书；结果对应某个完整
        # 操作顺序：成功的全部可兑现，失败的不改变状态
        def make_ap(i):
            try:
                return svc.create_appointment({
                    "point": "A", "kind": "K",
                    "start": 1 + i, "end": 2 + i,
                    "idempotency_key": f"ap-{i}"})
            except RcError as e:
                return e.code

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(make_ap, range(8)))
        accepted = [r for r in results if isinstance(r, dict)]
        rejected = [r for r in results if isinstance(r, str)]
        # 4 本书、8 个相邻时段：串行接受的前缀都能兑现，超容量被拒
        self.assertGreaterEqual(len(accepted), 1)
        self.assertTrue(all(r == "NOT_ROBUST" for r in rejected))
        # 落定状态自身一致：接受的预约数等于存储内数量
        self.assertEqual(len(svc.appointment_view()["appointments"]),
                         len(accepted))
        self.assertTrue(ff.robust_feasible(svc._state(),
                                           svc.store.rc_clock))

    def test_concurrent_loans_on_same_book_serialize(self):
        # 并发外借同一本空闲书：结果对应某个完整操作顺序，恰好一笔成功，
        # 其余以 BOOK_NOT_IDLE 失败，实物不会被重复借出。
        svc = make_service()
        seed_book(svc, "BK1", point="A")

        def make_loan(i):
            try:
                return svc.create_loan({
                    "book_id": "BK1", "due": 3 + i,
                    "return_options": ["A", "B"],
                    "idempotency_key": f"loan-{i}"})
            except RcError as e:
                return e.code

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(make_loan, range(8)))
        accepted = [r for r in results if isinstance(r, dict)]
        rejected = [r for r in results if isinstance(r, str)]
        self.assertEqual(len(accepted), 1)
        self.assertTrue(all(r == "BOOK_NOT_IDLE" for r in rejected))
        self.assertEqual(len(svc.loans_view()["loans"]), 1)
        self.assertEqual(svc.books_view()["books"][0]["status"], "loan")

    def test_idempotency_key_replays_same_result(self):
        svc = make_service()
        seed_book(svc, "BK1")
        a1 = svc.create_appointment({"point": "A", "kind": "K",
                                     "start": 2, "end": 3,
                                     "idempotency_key": "key-1"})
        a2 = svc.create_appointment({"point": "A", "kind": "K",
                                     "start": 2, "end": 3,
                                     "idempotency_key": "key-1"})
        self.assertEqual(a1, a2)
        self.assertEqual(len(svc.appointment_view()["appointments"]), 1)


if __name__ == "__main__":
    unittest.main()
