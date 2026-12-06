# -*- coding: utf-8 -*-
"""巡回阅览预约域业务服务（无 HTTP 依赖，可独立单测）。

时钟语义（每刻度按固定顺序处理）：
  1. 接收入站调运；
  2. 释放到点结束的阅览；
  3. 登记本刻度到期的馆外归还（全部登记齐全前，不能办理新预约/新外借/
     查询或落定本刻度安排）；
  4. 到期归还登记齐全后，可办理新预约、新外借，或查询/提交本刻度的
     调运与开席安排；
  5. 整组安排落定后时钟进入下一刻度（逐格推进，一次只能走一格）。
"""
from __future__ import annotations

from copy import deepcopy

from . import fulfillment as ff
from .storage import Store, new_id


class RcError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details

    def to_dict(self) -> dict:
        d = {"error": {"code": self.code, "message": self.message}}
        if self.details is not None:
            d["error"]["details"] = self.details
        return d


def _require(d: dict, key: str):
    if key not in d or d[key] is None:
        raise RcError(400, "MISSING_FIELD", f"缺少必填字段: {key}")
    return d[key]


def _int(d: dict, key: str) -> int:
    v = _require(d, key)
    if not isinstance(v, int) or isinstance(v, bool):
        raise RcError(400, "BAD_VALUE", f"{key} 必须是整数")
    return v


def _ff(exc: ff.FulfillmentError) -> RcError:
    """引擎错误映射为接口错误：搜索保护性上限用 500，其余为 409 冲突。"""
    status = 500 if exc.code == "SEARCH_LIMIT" else 409
    return RcError(status, exc.code, exc.message, exc.details)


class ReservationService:
    def __init__(self, store: Store):
        self.store = store

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _state(self) -> dict:
        """返回与存储完全隔离的深拷贝，试用状态的任何修改都不会泄漏。"""
        s = self.store
        return {
            "points": list(s.rc_points.keys()),
            "routes": dict(s.rc_routes),
            "books": deepcopy(s.rc_books),
            "loans": deepcopy(s.rc_loans),
            "appointments": deepcopy(s.rc_appointments),
        }

    def _next_seq(self, prefix: str) -> str:
        self.store.rc_seq += 1
        return f"{prefix}{self.store.rc_seq:04d}"

    def _point(self, pid: str) -> dict:
        p = self.store.rc_points.get(pid)
        if p is None:
            raise RcError(404, "UNKNOWN_POINT", f"服务点 {pid} 不存在")
        return p

    # ---- 引擎薄包装：FulfillmentError 统一映射为接口错误 ----
    def _feasible(self, trial: dict, tick: int) -> bool:
        try:
            return ff.robust_feasible(trial, tick)
        except ff.FulfillmentError as e:
            raise _ff(e)

    def _suggest(self, state: dict, tick: int) -> dict:
        try:
            return ff.suggest_plan(state, tick)
        except ff.FulfillmentError as e:
            raise _ff(e)

    def _validate(self, state: dict, tick: int, action: dict) -> dict:
        try:
            return ff.validate_plan(state, tick, action)
        except ff.FulfillmentError as e:
            raise _ff(e)

    def _scenario(self, state: dict, tick: int, outcomes: dict) -> bool:
        try:
            return ff.scenario_feasible(state, tick, outcomes)
        except ff.FulfillmentError as e:
            raise _ff(e)

    def _book(self, bid: str) -> dict:
        b = self.store.rc_books.get(bid)
        if b is None:
            raise RcError(404, "UNKNOWN_BOOK", f"读本 {bid} 不存在")
        return b

    def _due_pending(self) -> list[dict]:
        t = self.store.rc_clock
        return [ln for ln in self.store.rc_loans.values()
                if ln["due"] == t and ln.get("return_point") is None]

    def _require_returns_complete(self) -> None:
        pending = self._due_pending()
        if pending:
            raise RcError(
                409, "PENDING_RETURNS",
                f"本刻度尚有 {len(pending)} 笔到期外借未登记归还点",
                {"loan_ids": [ln["id"] for ln in pending]})

    def _idem_get(self, key: str | None, path: str):
        if not key:
            return None
        hit = self.store.rc_idem.get(key)
        if hit is None:
            return None
        if hit[0] != path:
            raise RcError(409, "IDEMPOTENCY_CONFLICT",
                          "幂等键已用于其他操作")
        return hit[1]

    def _idem_put(self, key: str | None, path: str, resp: dict) -> None:
        if key:
            self.store.rc_idem[key] = [path, resp]

    # ------------------------------------------------------------------
    # 服务点与调运路线
    # ------------------------------------------------------------------
    def create_point(self, d: dict) -> dict:
        pid = str(d.get("id") or self._next_seq("PT"))
        with self.store.lock:
            if pid in self.store.rc_points:
                raise RcError(409, "DUPLICATE_ID", f"服务点 {pid} 已存在")
            point = {"id": pid, "name": d.get("name") or pid}
            self.store.rc_points[pid] = point
            self.store.save()
            return deepcopy(point)

    def list_points(self) -> dict:
        with self.store.lock:
            return {"points": [deepcopy(p) for p in self.store.rc_points.values()]}

    def add_route(self, d: dict) -> dict:
        frm = str(_require(d, "from"))
        to = str(_require(d, "to"))
        dur = _int(d, "duration")
        if dur <= 0:
            raise RcError(400, "BAD_DURATION", "调运耗时必须为正整数")
        with self.store.lock:
            self._point(frm)
            self._point(to)
            key = (frm, to)
            if key in self.store.rc_routes:
                raise RcError(409, "DUPLICATE_ROUTE",
                              f"路线 {frm}->{to} 已登记")
            self.store.rc_routes[key] = dur
            self.store.save()
            return {"from": frm, "to": to, "duration": dur}

    def list_routes(self) -> dict:
        with self.store.lock:
            return {"routes": [{"from": u, "to": v, "duration": w}
                               for (u, v), w in sorted(self.store.rc_routes.items())]}

    # ------------------------------------------------------------------
    # 寄件与实物读本登记
    # ------------------------------------------------------------------
    def register_parcel(self, d: dict) -> dict:
        """登记普通寄件；必须先签收，签收后才能用于登记实物读本。"""
        pid = str(d.get("id") or self._next_seq("PK"))
        recipient = str(_require(d, "recipient"))  # 起始服务点标识
        kind = str(_require(d, "kind"))
        with self.store.lock:
            if pid in self.store.rc_parcels:
                raise RcError(409, "DUPLICATE_ID", f"寄件 {pid} 已登记")
            if recipient not in self.store.rc_points:
                raise RcError(404, "UNKNOWN_POINT",
                               f"原收件人标识 {recipient} 不是已登记服务点")
            parcel = {
                "id": pid, "recipient": recipient, "kind": kind,
                "signed": False, "signed_at": None, "book_id": None,
                "note": d.get("note"),
            }
            self.store.rc_parcels[pid] = parcel
            self.store.save()
            return deepcopy(parcel)

    def sign_parcel(self, parcel_id: str) -> dict:
        with self.store.lock:
            parcel = self.store.rc_parcels.get(parcel_id)
            if parcel is None:
                raise RcError(404, "UNKNOWN_PARCEL",
                              f"寄件 {parcel_id} 不存在")
            if parcel["signed"]:  # 重复签收幂等，不产生新实绩
                return deepcopy(parcel)
            parcel["signed"] = True
            parcel["signed_at"] = self.store.rc_clock
            self.store.save()
            return deepcopy(parcel)

    def register_book(self, d: dict) -> dict:
        """一件已签收寄件只能登记成一本读本；起始点取原收件人标识。"""
        parcel_id = str(_require(d, "parcel_id"))
        with self.store.lock:
            parcel = self.store.rc_parcels.get(parcel_id)
            if parcel is None:
                raise RcError(404, "UNKNOWN_PARCEL",
                              f"寄件 {parcel_id} 不存在")
            if not parcel["signed"]:
                raise RcError(409, "PARCEL_NOT_SIGNED",
                               "寄件尚未签收，不能登记实物读本")
            if parcel["book_id"]:
                raise RcError(409, "PARCEL_ALREADY_BOOK",
                              f"寄件 {parcel_id} 已登记为读本 "
                              f"{parcel['book_id']}，一件只能登记一本")
            bid = str(d.get("id") or self._next_seq("BK"))
            if bid in self.store.rc_books:
                raise RcError(409, "DUPLICATE_ID", f"读本 {bid} 已存在")
            book = {
                "id": bid, "kind": parcel["kind"],
                "parcel_id": parcel_id,
                "status": "idle",            # idle/reading/loan/in_transit
                "location": parcel["recipient"],
                "dest": None, "arrive_tick": None,
                "appointment_id": None, "loan_id": None,
            }
            self.store.rc_books[bid] = book
            parcel["book_id"] = bid
            self.store.save()
            return deepcopy(book)

    def list_parcels(self) -> dict:
        with self.store.lock:
            return {"parcels": [deepcopy(p)
                                for p in self.store.rc_parcels.values()]}

    # ------------------------------------------------------------------
    # 馆外借出与归还
    # ------------------------------------------------------------------
    def create_loan(self, d: dict) -> dict:
        bid = str(_require(d, "book_id"))
        due = _int(d, "due")
        opts = _require(d, "return_options")
        key = d.get("idempotency_key")
        if (not isinstance(opts, list) or len(opts) != 2
                or opts[0] == opts[1]):
            raise RcError(400, "BAD_RETURN_OPTIONS",
                          "必须提供两个不同的备选还书点")
        opts = [str(x) for x in opts]
        with self.store.lock:
            cached = self._idem_get(key, "/loans")
            if cached is not None:
                return cached
            self._require_returns_complete()
            b = self._book(bid)
            t = self.store.rc_clock
            if due <= t:
                raise RcError(400, "BAD_DUE", "归还刻度必须是未来刻度")
            for p in opts:
                self._point(p)
            if b["status"] != "idle":
                raise RcError(409, "BOOK_NOT_IDLE",
                               f"读本 {bid} 当前 {b['status']}，不能外借")
            lid = self._next_seq("LN")
            loan = {
                "id": lid, "book_id": bid, "kind": b["kind"],
                "origin_point": b["location"], "due": due,
                "return_options": opts, "return_point": None,
                "status": "out", "created_tick": t,
            }
            # 试用：接下外借后每种归还结果都仍能兑现全部承诺
            trial = self._state()
            trial["loans"][lid] = deepcopy(loan)
            tb = trial["books"][bid]
            tb["status"] = "loan"
            tb["location"] = None
            tb["loan_id"] = lid
            if not self._feasible(trial, t):
                raise RcError(409, "NOT_ROBUST",
                               "接下该外借后，存在无法兑现全部承诺的归还结果")
            self.store.rc_loans[lid] = loan
            b["status"] = "loan"
            b["location"] = None
            b["loan_id"] = lid
            resp = deepcopy(loan)
            self._idem_put(key, "/loans", resp)
            self.store.save()
            return resp

    def register_return(self, d: dict) -> dict:
        lid = str(_require(d, "loan_id"))
        point = str(_require(d, "return_point"))
        with self.store.lock:
            ln = self.store.rc_loans.get(lid)
            if ln is None:
                raise RcError(404, "UNKNOWN_LOAN", f"外借 {lid} 不存在")
            t = self.store.rc_clock
            if ln["due"] != t:
                raise RcError(409, "RETURN_NOT_DUE",
                               f"外借 {lid} 约定归还刻度为 {ln['due']}，"
                               f"当前刻度 {t}")
            if point not in ln["return_options"]:
                raise RcError(400, "BAD_RETURN_POINT",
                               f"{point} 不是外借 {lid} 的备选还书点")
            if ln.get("return_point") is not None:
                # 重复登记：内容一致幂等返回，不一致冲突拒绝
                if ln["return_point"] == point:
                    return deepcopy(ln)
                raise RcError(409, "RETURN_CONFLICT",
                               f"外借 {lid} 已登记还到 {ln['return_point']}，"
                               "不能改登记到别处")
            b = self.store.rc_books[ln["book_id"]]
            b["status"] = "idle"
            b["location"] = point
            b["loan_id"] = None
            ln["return_point"] = point
            ln["status"] = "returned"
            self.store.rc_returns[lid] = {
                "loan_id": lid, "return_point": point, "tick": t}
            self.store.save()
            return deepcopy(ln)

    # ------------------------------------------------------------------
    # 阅览预约
    # ------------------------------------------------------------------
    def create_appointment(self, d: dict) -> dict:
        point = str(_require(d, "point"))
        kind = str(_require(d, "kind"))
        start = _int(d, "start")
        end = _int(d, "end")
        key = d.get("idempotency_key")
        with self.store.lock:
            cached = self._idem_get(key, "/appointments")
            if cached is not None:
                return cached
            self._require_returns_complete()
            self._point(point)
            t = self.store.rc_clock
            if start <= t:
                raise RcError(400, "BAD_WINDOW", "开始刻度必须是未来刻度")
            if end <= start:
                raise RcError(400, "BAD_WINDOW",
                               "结束刻度必须晚于开始刻度")
            aid = self._next_seq("AP")
            app = {
                "id": aid, "point": point, "kind": kind,
                "start": start, "end": end, "book_id": None,
                "status": "committed", "created_tick": t,
            }
            # 试用：全部归还结果下都能兑现才接办，否则状态原样维持
            trial = self._state()
            trial["appointments"][aid] = deepcopy(app)
            if not self._feasible(trial, t):
                raise RcError(409, "NOT_ROBUST",
                               "该预约在某些归还结果下无法兑现，拒绝接办")
            self.store.rc_appointments[aid] = app
            resp = deepcopy(app)
            self._idem_put(key, "/appointments", resp)
            self.store.save()
            return resp

    def appointment_view(self) -> dict:
        with self.store.lock:
            apps = []
            for a in self.store.rc_appointments.values():
                x = deepcopy(a)
                if x["status"] == "released":
                    x["fulfillment"] = "fulfilled"
                elif x["book_id"]:
                    x["fulfillment"] = "open"
                else:
                    x["fulfillment"] = "committed_pending"
                apps.append(x)
            return {"appointments": sorted(apps, key=lambda a: a["id"])}

    def scenario_check(self, d: dict) -> dict:
        """只读对照：给定每个未揭晓外借的归还点，单场景能否兑现。"""
        outcomes = dict(d.get("outcomes", {}))
        with self.store.lock:
            self._require_returns_complete()
            feasible = self._scenario(
                self._state(), self.store.rc_clock,
                {str(k): str(v) for k, v in outcomes.items()})
            return {"feasible": feasible, "outcomes": outcomes}

    # ------------------------------------------------------------------
    # 本刻度安排：查询建议 / 值班员提交落定
    # ------------------------------------------------------------------
    def suggest(self) -> dict:
        with self.store.lock:
            self._require_returns_complete()
            t = self.store.rc_clock
            if t in self.store.rc_settled_ticks:
                return deepcopy(self.store.rc_settled_ticks[t])
            return self._suggest(self._state(), t)

    def settle_tick(self, d: dict) -> dict:
        """落定整组安排并逐格推进时钟；重送已落定刻度不产生实绩。"""
        key = d.get("idempotency_key")
        with self.store.lock:
            t = self.store.rc_clock
            if t in self.store.rc_settled_ticks:
                # 已落定：同内容幂等返回，不同内容冲突拒绝
                settled = self.store.rc_settled_ticks[t]
                same = _same_plan(d, settled)
                if not same:
                    raise RcError(409, "TICK_ALREADY_SETTLED",
                                   f"刻度 {t} 的操作已落定，冲突内容拒绝")
                return deepcopy(settled)
            cached = self._idem_get(key, "/tick/settle")
            if cached is not None:
                return cached
            self._require_returns_complete()
            action = {"openings": d.get("openings", []),
                      "dispatches": d.get("dispatches", [])}
            plan = self._validate(self._state(), t, action)

            # 全部校验通过，把动作写入实物/场次状态
            try:
                state = self._state()
                dist = ff.shortest_durations(state["routes"], state["points"])
                view = ff.build_view(state, t)
                ff._apply_tick_entry(view, t)
                norm = ff._normalize_action(action, view, t, dist)
                ff._apply_action(view, norm, t, dist)
            except ff.FulfillmentError as e:
                raise _ff(e)
            for bid, b in view["books"].items():
                self.store.rc_books[bid] = deepcopy(b)
            for aid, a in view["appointments"].items():
                self.store.rc_appointments[aid] = deepcopy(a)
            for lid, ln in view["loans"].items():
                self.store.rc_loans[lid] = deepcopy(ln)

            record = {**plan, "settled": True, "clock_before": t,
                      "clock_after": t + 1}
            self.store.rc_settled_ticks[t] = record
            self.store.rc_clock = t + 1
            self._idem_put(key, "/tick/settle", record)
            self.store.save()
            return deepcopy(record)

    # ------------------------------------------------------------------
    # 查询视图
    # ------------------------------------------------------------------
    def clock_view(self) -> dict:
        with self.store.lock:
            t = self.store.rc_clock
            return {
                "clock": t,
                "due_pending_returns": [
                    ln["id"] for ln in self._due_pending()],
                "settled": t in self.store.rc_settled_ticks,
                "settled_ticks": sorted(self.store.rc_settled_ticks.keys()),
            }

    def books_view(self) -> dict:
        with self.store.lock:
            out = []
            for b in self.store.rc_books.values():
                x = deepcopy(b)
                if x["status"] == "in_transit":
                    x["state_text"] = (
                        f"在途 {x['dest']}，刻度 {x['arrive_tick']} 到站")
                elif x["status"] == "reading":
                    x["state_text"] = f"阅览占用（场次 {x['appointment_id']}）"
                elif x["status"] == "loan":
                    x["state_text"] = f"馆外借出（外借 {x['loan_id']}）"
                else:
                    x["state_text"] = f"在 {x['location']} 空闲"
                out.append(x)
            return {"clock": self.store.rc_clock,
                    "books": sorted(out, key=lambda b: b["id"])}

    def loans_view(self) -> dict:
        with self.store.lock:
            return {"loans": sorted(
                (deepcopy(ln) for ln in self.store.rc_loans.values()),
                key=lambda ln: ln["id"])}

    def full_state(self) -> dict:
        with self.store.lock:
            return {
                "clock": self.store.rc_clock,
                "points": list(self.store.rc_points.keys()),
                "routes": [{"from": u, "to": v, "duration": w}
                           for (u, v), w in sorted(self.store.rc_routes.items())],
                "books": self.books_view()["books"],
                "loans": sorted((deepcopy(ln)
                                 for ln in self.store.rc_loans.values()),
                                key=lambda ln: ln["id"]),
                "appointments": self.appointment_view()["appointments"],
                "due_pending_returns": [
                    ln["id"] for ln in self._due_pending()],
                "settled_ticks": sorted(self.store.rc_settled_ticks.keys()),
            }


def _same_plan(submitted: dict, settled: dict) -> bool:
    def norm(plan):
        return {
            "openings": sorted(
                (str(o.get("appointment_id")), str(o.get("book_id")))
                for o in plan.get("openings", [])),
            "dispatches": sorted(
                (str(d.get("book_id")), str(d.get("dest")))
                for d in plan.get("dispatches", [])),
        }
    return norm(submitted) == norm(settled)
