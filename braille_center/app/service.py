# -*- coding: utf-8 -*-
"""盲文分册寄送核心业务服务（无 HTTP 依赖，可独立单测）。"""
from __future__ import annotations

from datetime import datetime, timezone

from .geometry import PaperType, feasible_offsets, verify_faces
from .scheduling import Scheduler
from .storage import Store, new_id
from .traceability import PaperLedger, TraceError


def _trace(exc: TraceError) -> ApiError:
    return ApiError(409, exc.code, exc.message, exc.details)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ApiError(Exception):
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
        raise ApiError(400, "MISSING_FIELD", f"缺少必填字段: {key}")
    return d[key]


def _dots(d: dict, key: str) -> list[list[int]]:
    v = d.get(key) or []
    return [[int(p[0]), int(p[1])] for p in v]


def _face_state(read_direction: str, planned_dots) -> dict:
    return {
        "read_direction": read_direction,
        "planned_dots": planned_dots,
        "selected_offset": None,   # 未压印面临时选定的偏移，尚可改
        "embossed": False,
        "actual_offset": None,     # 已压印面的实际夹具姿态，固定不可改
        "actual_dots": None,
        "embossed_at": None,
    }


class BrailleService:
    def __init__(self, store: Store):
        self.store = store
        self.ledger = PaperLedger(store)

    # ============ 纸型 ============
    def create_paper_type(self, d: dict) -> dict:
        pid = str(d.get("id") or new_id("paper"))
        paper = PaperType.from_dict({**d, "id": pid})
        if paper.width <= 0 or paper.height <= 0:
            raise ApiError(400, "BAD_PAPER", "纸型宽高必须为正整数")
        if not paper.allowed_offsets:
            raise ApiError(400, "BAD_PAPER", "allowed_offsets 不能为空")
        with self.store.lock:
            if pid in self.store.paper_types:
                raise ApiError(409, "DUPLICATE_ID", f"纸型 {pid} 已存在")
            self.store.paper_types[pid] = paper.to_dict()
            self.store.save()
        return self.store.paper_types[pid]

    def _paper(self, paper_type_id: str) -> PaperType:
        raw = self.store.paper_types.get(paper_type_id)
        if raw is None:
            raise ApiError(404, "PAPER_NOT_FOUND", f"纸型不存在: {paper_type_id}")
        return PaperType.from_dict(raw)

    def list_paper_types(self) -> list[dict]:
        with self.store.lock:
            return list(self.store.paper_types.values())

    # ============ 页次 / 内容版 ============
    def intake_page(self, d: dict) -> dict:
        content_id = str(_require(d, "content_id"))
        page_order = int(_require(d, "page_order"))
        key = Store.page_key(content_id, page_order)
        with self.store.lock:
            current = self.store.pages.get(key)
            revision = 1 if current is None else current["revision"] + 1
            page = {
                "content_id": content_id,
                "page_order": page_order,
                "revision": revision,
                "title": d.get("title", ""),
                "created_at": now(),
            }
            self.store.pages[key] = page
            self.store.save()
            return page

    def register_correction(self, d: dict) -> dict:
        content_id = str(_require(d, "content_id"))
        page_order = int(_require(d, "page_order"))
        key = Store.page_key(content_id, page_order)
        with self.store.lock:
            page = self.store.pages.get(key)
            if page is None:
                raise ApiError(404, "PAGE_NOT_FOUND",
                               f"页次不存在，无法登记纠正: {key}")
            old = self.store.corrections.get(key)
            correction = {
                "page_key": key,
                "content_id": content_id,
                "page_order": page_order,
                "from_revision": old["to_revision"] if old else page["revision"] - 1,
                "to_revision": page["revision"],
                "note": d.get("note", ""),
                "created_at": now(),
            }
            self.store.corrections[key] = correction
            self.store.save()
            return correction

    def list_pages(self) -> list[dict]:
        with self.store.lock:
            return list(self.store.pages.values())

    # ============ 印张 ============
    def intake_sheet(self, d: dict) -> dict:
        sid = str(d.get("id") or new_id("sheet"))
        content_id = str(_require(d, "content_id"))
        page_order = int(_require(d, "page_order"))
        paper_type_id = str(_require(d, "paper_type_id"))
        order_no = int(_require(d, "order_no"))
        with self.store.lock:
            if sid in self.store.sheets:
                raise ApiError(409, "DUPLICATE_ID", f"印张 {sid} 已存在")
            page = self.store.latest_page(content_id, page_order)
            if page is None:
                raise ApiError(404, "PAGE_NOT_FOUND",
                               f"请先录入页次 {content_id}#{page_order}")
            self._paper(paper_type_id)  # 校验纸型存在
            sheet = {
                "id": sid,
                "content_id": content_id,
                "page_order": page_order,
                "revision": page["revision"],
                "paper_type_id": paper_type_id,
                "order_no": order_no,
                "status": "open",
                # 非 None 表示该印张由车间生产单登记：压印实绩只能走领工/报工
                "production_order_id": None,
                "front": _face_state(d.get("front_read_direction", "LTR"),
                                     _dots(d, "front_dots")),
                "back": _face_state(d.get("back_read_direction", "LTR"),
                                    _dots(d, "back_dots")),
                "scrap_reason": None,
                # 原纸来源：无来源记录的旧印张为 None，召回查询列为无法追溯
                "paper_origin": None,
                "history": [{"at": now(), "action": "intake"}],
                "created_at": now(),
                "updated_at": now(),
            }
            self.store.sheets[sid] = sheet
            # 录入印张时可同时从某纸包取纸端领一张空白纸，纸型须相符；
            # 领纸后来源张位与纸型随印张编号固定
            draw_req = d.get("draw")
            if draw_req is not None:
                try:
                    draw = self.ledger.draw_paper(
                        str(draw_req["pack_id"]), sid, paper_type_id)
                except TraceError as e:
                    # 领纸失败需回滚尚未生效的印张
                    self.store.sheets.pop(sid, None)
                    raise _trace(e)
                sheet["paper_origin"] = {
                    "draw_id": draw["id"], "pack_id": draw["pack_id"],
                    "position": draw["position"],
                    "paper_type_id": draw["paper_type_id"]}
                self._log(sheet, "draw_paper", sheet["paper_origin"])
            self.store.save()
            return sheet

    def get_sheet(self, sid: str) -> dict:
        with self.store.lock:
            s = self.store.sheets.get(sid)
            if s is None:
                raise ApiError(404, "SHEET_NOT_FOUND", f"印张不存在: {sid}")
            return s

    def list_sheets(self, content_id: str | None = None) -> list[dict]:
        with self.store.lock:
            out = list(self.store.sheets.values())
        if content_id:
            out = [s for s in out if s["content_id"] == content_id]
        return out

    def _log(self, sheet: dict, action: str, detail: dict | None = None) -> None:
        sheet["history"].append({"at": now(), "action": action, "detail": detail or {}})
        sheet["updated_at"] = now()

    def scrap_sheet(self, sid: str, reason: str) -> dict:
        with self.store.lock:
            s = self.get_sheet(sid)
            if s["status"] == "shipped":
                raise ApiError(409, "ALREADY_SHIPPED", "已出货印张不能报废")
            if s["status"] == "scrapped":
                raise ApiError(409, "ALREADY_SCRAPPED", "印张已报废")
            # 正在压印（已领工尚未回报）的纸不能报废
            for a in self.store.assignments.values():
                if a["sheet_id"] != sid:
                    continue
                if a["status"] == "claimed":
                    raise ApiError(
                        409, "FACE_IN_PROGRESS",
                        f"面作业 {a['id']} 已领工尚未回报，正在压印的纸不能报废")
            # 生产单联动：未领工的排程安排立即失效，夹具在报废后释放
            order_id = s.get("production_order_id")
            if order_id and order_id in self.store.orders:
                order = self.store.orders[order_id]
                order["status"] = "scrapped"
                for a in self.store.assignments.values():
                    if a["order_id"] == order_id and a["status"] == "scheduled":
                        a["status"] = "invalid"
                        a["invalid_reason"] = "sheet_scrapped"
            s["status"] = "scrapped"
            s["scrap_reason"] = reason or "未注明"
            self._log(s, "scrap", {"reason": reason})
            self.store.save()
            return s

    # ---- 点位与偏移解析 ----
    @staticmethod
    def _face_points(sheet: dict, face: str) -> list[list[int]]:
        f = sheet[face]
        return f["actual_dots"] if f["embossed"] else f["planned_dots"]

    @staticmethod
    def _resolved_offset(f: dict):
        if f["embossed"]:
            return f["actual_offset"]
        return f["selected_offset"]

    def _sheet_verify(self, sheet: dict, front_offset, back_offset) -> dict:
        paper = self._paper(sheet["paper_type_id"])
        return verify_faces(
            paper,
            self._face_points(sheet, "front"),
            self._face_points(sheet, "back"),
            front_offset, back_offset,
            sheet["front"]["read_direction"], sheet["back"]["read_direction"],
        )

    def is_qualified(self, sheet: dict) -> tuple[bool, dict | None, str | None]:
        """印张合格判定：两面定位可解析且双面核验通过。"""
        if sheet["status"] not in ("open", "committed"):
            return False, None, f"印张状态 {sheet['status']} 不可发出"
        fo = self._resolved_offset(sheet["front"])
        bo = self._resolved_offset(sheet["back"])
        if fo is None or bo is None:
            missing = [name for name, off in (("front", fo), ("back", bo))
                       if off is None]
            return False, None, f"面 {','.join(missing)} 尚无定位偏移"
        r = self._sheet_verify(sheet, fo, bo)
        if not r["ok"]:
            return False, r, "双面核验未通过"
        return True, r, None

    def verify_sheet(self, sid: str, d: dict) -> dict:
        """显式给定两面偏移做一次双面核验（只读检查，不改变状态）。"""
        with self.store.lock:
            s = self.get_sheet(sid)
            fo = d.get("front_offset")
            bo = d.get("back_offset")
            if fo is None:
                fo = self._resolved_offset(s["front"])
            if bo is None:
                bo = self._resolved_offset(s["back"])
            if fo is None or bo is None:
                raise ApiError(400, "MISSING_OFFSET",
                               "必须为两面都提供偏移（已压印面可用其实际偏移）")
            r = self._sheet_verify(s, int(fo), int(bo))
            r["sheet_id"] = sid
            r["fixed_faces"] = [f for f in ("front", "back") if s[f]["embossed"]]
            return r

    def plan_offsets(self, sid: str, d: dict | None = None) -> dict:
        """从允许定位中选择可压印方案。

        三类对象分清：
        - 已压印面：偏移固定，只按实际姿态核验；
        - 未压印面、纸型已定：在当前纸型 allowed_offsets 中枚举；
        - 两面均未压印：尚可改纸型，可在 candidate_paper_type_ids 中逐纸型枚举。
        """
        d = d or {}
        with self.store.lock:
            s = self.get_sheet(sid)
            if s["status"] == "scrapped":
                raise ApiError(409, "ALREADY_SCRAPPED", "报废印张不可再排产")
            if s["status"] == "shipped":
                raise ApiError(409, "ALREADY_SHIPPED", "已出货印张不可再排产")

            any_embossed = s["front"]["embossed"] or s["back"]["embossed"]
            candidate_ids = [s["paper_type_id"]]
            # 生产单登记的印张纸型固定，不允许再枚举/改投别的纸型
            if not any_embossed and not s.get("production_order_id") \
                    and d.get("candidate_paper_type_ids"):
                candidate_ids = [str(x) for x in d["candidate_paper_type_ids"]]

            schemes = []
            per_paper = {}
            for pid in candidate_ids:
                paper = self._paper(pid)
                ff = s["front"]["actual_offset"] if s["front"]["embossed"] else None
                bf = s["back"]["actual_offset"] if s["back"]["embossed"] else None
                found = feasible_offsets(
                    paper,
                    self._face_points(s, "front"),
                    self._face_points(s, "back"),
                    s["front"]["read_direction"], s["back"]["read_direction"],
                    fixed_front=ff, fixed_back=bf,
                )
                per_paper[pid] = found
                for f in found:
                    schemes.append({"paper_type_id": pid, **f})

            chosen = schemes[0] if schemes else None
            if chosen and d.get("apply") and not any_embossed:
                # 仅登记未压印面的选定偏移，后续仍可改
                if chosen["paper_type_id"] != s["paper_type_id"]:
                    if s.get("production_order_id"):
                        raise ApiError(
                            409, "PAPER_TYPE_LOCKED",
                            "生产单登记的印张纸型在登记后固定，不得改投纸型")
                    s["paper_type_id"] = chosen["paper_type_id"]
                s["front"]["selected_offset"] = chosen["front_offset"]
                s["back"]["selected_offset"] = chosen["back_offset"]
                self._log(s, "select_offsets", chosen)
                self.store.save()
            return {
                "sheet_id": sid,
                "embossed_faces": [f for f in ("front", "back") if s[f]["embossed"]],
                "paper_type_changeable": not any_embossed,
                "schemes_by_paper_type": per_paper,
                "schemes": schemes,
                "chosen": chosen,
            }

    def emboss_face(self, sid: str, d: dict) -> dict:
        """生产端确认某面实际压过的点位与夹具姿态。

        已压印面的实际偏移不得再改；未压印面可独立选偏移，两面不必相同。
        压印前必须通过完整双面核验，不合格的半成品不得入库发货。
        """
        with self.store.lock:
            s = self.get_sheet(sid)
            if s["status"] == "scrapped":
                raise ApiError(409, "ALREADY_SCRAPPED", "报废印张不可压印")
            if s["status"] == "shipped":
                raise ApiError(409, "ALREADY_SHIPPED", "已出货印张不可压印")
            # 登记生产的纸只能通过领工/报工改变压印实绩
            if s.get("production_order_id"):
                raise ApiError(
                    409, "PRODUCTION_SHEET_LOCKED",
                    "生产单登记的印张只能凭领工身份通过 /assignments/{id}/report "
                    "回报压印实绩，不能直接 emboss")

            offsets = {}
            for face in ("front", "back"):
                f = s[face]
                if f["embossed"]:
                    offsets[face] = f["actual_offset"]
                elif face in d and d[face] is not None:
                    offsets[face] = int(_require(d[face], "offset"))
                else:
                    given = d.get(f"{face}_offset")
                    if given is None:
                        raise ApiError(
                            400, "MISSING_OFFSET",
                            f"未压印的 {face} 面需要给出核验用偏移（{face}_offset）",
                        )
                    offsets[face] = int(given)

            result = self._sheet_verify(s, offsets["front"], offsets["back"])
            if not result["ok"]:
                raise ApiError(422, "VERIFY_FAILED",
                               "双面核验未通过，禁止压印/入库", result["errors"])
            paper = self._paper(s["paper_type_id"])
            for face in ("front", "back"):
                if not s[face]["embossed"] and offsets[face] not in paper.allowed_offsets:
                    raise ApiError(
                        400, "OFFSET_NOT_ALLOWED",
                        f"{face} 面偏移 {offsets[face]} 不在纸型允许定位 "
                        f"{paper.allowed_offsets} 中")

            newly = []
            for face in ("front", "back"):
                f = s[face]
                if face in d and d[face] is not None:
                    payload = d[face]
                    off = int(_require(payload, "offset"))
                    if f["embossed"] and off != f["actual_offset"]:
                        raise ApiError(
                            409, "OFFSET_LOCKED",
                            f"{face} 面已压印，实际偏移 {f['actual_offset']} 不得改为 {off}",
                        )
                    dots = _dots(payload, "dots") if payload.get("dots") \
                        else f["planned_dots"]
                    f["embossed"] = True
                    f["actual_offset"] = off
                    f["actual_dots"] = dots
                    f["embossed_at"] = now()
                    newly.append(face)
                elif not f["embossed"]:
                    # 仅登记未压印面的选定偏移，仍然可改
                    f["selected_offset"] = offsets[face]

            if s["front"]["embossed"] and s["back"]["embossed"]:
                s["status"] = "committed"
            self._log(s, "emboss", {"newly_embossed": newly, "offsets": offsets,
                                    "verify": result})
            self.store.save()
            return {"sheet": s, "verify": result}

    # ============ 拼册 ============
    def check_pair(self, a_id: str, b_id: str) -> dict:
        with self.store.lock:
            a, b = self.get_sheet(a_id), self.get_sheet(b_id)
            checks = []

            def add(name, ok, detail):
                checks.append({"check": name, "ok": ok, "detail": detail})

            add("same_paper_type",
                a["paper_type_id"] == b["paper_type_id"],
                {"a": a["paper_type_id"], "b": b["paper_type_id"]})
            add("adjacent_order",
                abs(a["order_no"] - b["order_no"]) == 1,
                {"a_order": a["order_no"], "b_order": b["order_no"]})
            add("same_content",
                a["content_id"] == b["content_id"] and a["revision"] == b["revision"],
                {"a": [a["content_id"], a["revision"]],
                 "b": [b["content_id"], b["revision"]]})
            add("both_open",
                a["status"] in ("open", "committed")
                and b["status"] in ("open", "committed"),
                {"a_status": a["status"], "b_status": b["status"]})

            qa, ra, ma = self.is_qualified(a)
            qb, rb, mb = self.is_qualified(b)
            add("a_double_side_qualified", qa, ma or "")
            add("b_double_side_qualified", qb, mb or "")
            # 题设：两个合格印张的实际横向定位可以不同，故不比较偏移
            ok = all(c["ok"] for c in checks)
            return {
                "ok": ok,
                "sheet_a": a_id, "sheet_b": b_id,
                "checks": checks,
                "a_verify": ra, "b_verify": rb,
                "note": "合格印张两面实际横向定位允许不同，不要求偏移一致",
            }

    # ============ 住户与订制 ============
    def create_subscription(self, d: dict) -> dict:
        sub_id = str(d.get("id") or new_id("sub"))
        resident_id = str(_require(d, "resident_id"))
        paper_type_id = str(_require(d, "paper_type_id"))
        required = d.get("required_pages")
        if not required:
            raise ApiError(400, "MISSING_FIELD", "required_pages 不能为空")
        with self.store.lock:
            if sub_id in self.store.subscriptions:
                raise ApiError(409, "DUPLICATE_ID", f"订制 {sub_id} 已存在")
            self._paper(paper_type_id)
            norm = []
            for item in required:
                cid, order = str(item["content_id"]), int(item["page_order"])
                if self.store.latest_page(cid, order) is None:
                    raise ApiError(404, "PAGE_NOT_FOUND", f"页次不存在: {cid}#{order}")
                norm.append({"content_id": cid, "page_order": order})
            sub = {
                "id": sub_id,
                "resident_id": resident_id,
                "paper_type_id": paper_type_id,
                "required_pages": norm,
                "status": "active",
                "created_at": now(), "updated_at": now(),
            }
            self.store.subscriptions[sub_id] = sub
            self.store.save()
            return sub

    def update_subscription(self, sub_id: str, d: dict) -> dict:
        """变更订制：待发队列由查询时实时重算，已签收明细保留。"""
        with self.store.lock:
            sub = self.store.subscriptions.get(sub_id)
            if sub is None:
                raise ApiError(404, "SUBSCRIPTION_NOT_FOUND", f"订制不存在: {sub_id}")
            if "resident_id" in d:
                sub["resident_id"] = str(d["resident_id"])
            if "paper_type_id" in d:
                self._paper(str(d["paper_type_id"]))
                sub["paper_type_id"] = str(d["paper_type_id"])
            if "status" in d:
                if d["status"] not in ("active", "cancelled"):
                    raise ApiError(400, "BAD_STATUS", "status 仅支持 active/cancelled")
                sub["status"] = d["status"]
            if "required_pages" in d:
                if not d["required_pages"]:
                    raise ApiError(400, "BAD_REQUIRED_PAGES", "required_pages 不能为空")
                norm = []
                for item in d["required_pages"]:
                    cid, order = str(item["content_id"]), int(item["page_order"])
                    if self.store.latest_page(cid, order) is None:
                        raise ApiError(404, "PAGE_NOT_FOUND", f"页次不存在: {cid}#{order}")
                    norm.append({"content_id": cid, "page_order": order})
                sub["required_pages"] = norm
            sub["updated_at"] = now()
            self.store.save()
            return sub

    def list_subscriptions(self) -> list[dict]:
        with self.store.lock:
            return list(self.store.subscriptions.values())

    # ============ 队列（实时重算） ============
    def _usable_sheets(self, content_id, page_order, revision, paper_type_id,
                       used: set) -> list[dict]:
        """在库可用印张：open（尚有面未压印但定位已定且合格）或 committed
        （双面已压印合格），已出货/已报废的不参与。"""
        out = []
        for s in self.store.sheets.values():
            if s["id"] in used or s["status"] not in ("open", "committed"):
                continue
            if (s["content_id"] == content_id and s["page_order"] == page_order
                    and s["revision"] == revision
                    and s["paper_type_id"] == paper_type_id):
                ok, _, _ = self.is_qualified(s)
                if ok and s["id"] not in self._sheets_in_shipments() \
                        and not self._is_held(s):
                    out.append(s)
        out.sort(key=lambda x: (x["order_no"], x["id"]))
        return out

    def build_queue(self, subscription_id: str | None = None) -> list[dict]:
        with self.store.lock:
            subs = [self.store.subscriptions[subscription_id]] if subscription_id \
                else list(self.store.subscriptions.values())
            result = []
            for sub in subs:
                if sub["status"] != "active":
                    continue
                used = set()
                groups = []
                required = sorted(sub["required_pages"],
                                  key=lambda p: (p["content_id"], p["page_order"]))
                i = 0
                while i < len(required):
                    p1 = required[i]
                    p2 = required[i + 1] if i + 1 < len(required) else None
                    page1 = self.store.latest_page(p1["content_id"], p1["page_order"])
                    cands1 = self._usable_sheets(
                        p1["content_id"], p1["page_order"], page1["revision"],
                        sub["paper_type_id"], used)
                    if not cands1:
                        groups.append({"required": [p1], "available": False,
                                       "reason": "缺少合格在库印张"})
                        i += 1
                        continue
                    s1 = cands1[0]
                    if p2 is not None and p2["content_id"] == p1["content_id"]:
                        page2 = self.store.latest_page(p2["content_id"], p2["page_order"])
                        cands2 = self._usable_sheets(
                            p2["content_id"], p2["page_order"], page2["revision"],
                            sub["paper_type_id"], used | {s1["id"]})
                        pair = None
                        for s2 in cands2:
                            if abs(s1["order_no"] - s2["order_no"]) == 1:
                                pair = s2
                                break
                        if pair is not None:
                            used.add(s1["id"]); used.add(pair["id"])
                            groups.append({
                                "required": [p1, p2],
                                "available": True,
                                "sheet_ids": [s1["id"], pair["id"]],
                                "pair_check": self.check_pair(s1["id"], pair["id"]),
                            })
                            i += 2
                            continue
                    used.add(s1["id"])
                    groups.append({"required": [p1], "available": True,
                                   "sheet_ids": [s1["id"]],
                                   "reason": "无相邻合格配对，仅单张可发"})
                    i += 1
                result.append({
                    "subscription_id": sub["id"],
                    "resident_id": sub["resident_id"],
                    "paper_type_id": sub["paper_type_id"],
                    "groups": groups,
                    "ready": all(g["available"] for g in groups),
                })
            return result

    # ============ 出货 / 签收 ============
    def _ensure_not_used(self, sheet_id: str) -> None:
        for sh in self.store.shipments.values():
            if sheet_id in sh["sheet_ids"]:
                raise ApiError(409, "SHEET_ALREADY_USED",
                               f"印张 {sheet_id} 已随出货单 {sh['id']} 占用，不可重用")

    def _ensure_not_held(self, sheet: dict) -> None:
        """未解除召回拦住所有确定/可能命中（含无法追溯）的印张。"""
        blocked = self.ledger.sheet_blocked(sheet)
        if blocked:
            raise ApiError(
                409, "RECALL_HOLD",
                f"印张 {sheet['id']} 被生效召回拦截，不得普通出货或补发",
                blocked)

    def _is_held(self, sheet: dict) -> bool:
        return bool(self.ledger.sheet_blocked(sheet))

    def ship_fascicle(self, d: dict) -> dict:
        sub_id = str(_require(d, "subscription_id"))
        sheet_ids = list(_require(d, "sheet_ids"))
        with self.store.lock:
            sub = self.store.subscriptions.get(sub_id)
            if sub is None:
                raise ApiError(404, "SUBSCRIPTION_NOT_FOUND", f"订制不存在: {sub_id}")
            if sub["status"] != "active":
                raise ApiError(409, "SUBSCRIPTION_INACTIVE", "订制已停用，不能出货")
            if len(set(sheet_ids)) != len(sheet_ids):
                raise ApiError(400, "DUPLICATE_SHEET", "出货印张重复")
            sheets = [self.get_sheet(sid) for sid in sheet_ids]

            required = {(p["content_id"], p["page_order"])
                        for p in sub["required_pages"]}
            provided = {(s["content_id"], s["page_order"]) for s in sheets}
            if provided != required:
                raise ApiError(
                    400, "COVERAGE_MISMATCH",
                    "出货页次集合必须与订制要求完全一致",
                    {"required": sorted(required), "provided": sorted(provided)})
            for s in sheets:
                if s["status"] not in ("open", "committed"):
                    raise ApiError(409, "BAD_SHEET_STATE",
                                   f"印张 {s['id']} 状态 {s['status']}，不可出货")
                if s["paper_type_id"] != sub["paper_type_id"]:
                    raise ApiError(400, "PAPER_MISMATCH",
                                   f"印张 {s['id']} 纸型与订制不符")
                latest = self.store.latest_page(s["content_id"], s["page_order"])
                if s["revision"] != latest["revision"]:
                    raise ApiError(400, "REVISION_MISMATCH",
                                   f"印张 {s['id']} 是旧版 {s['revision']}，"
                                   f"当前要求 {latest['revision']}")
                self._ensure_not_used(s["id"])
                ok, _, why = self.is_qualified(s)
                if not ok:
                    raise ApiError(422, "UNQUALIFIED_SHEET",
                                   f"印张 {s['id']} 不合格: {why}")
                self._ensure_not_held(s)
                self._ensure_production_finished(s)
            # 相邻配对核验（同册条件）
            by_order = sorted(sheets, key=lambda x: x["order_no"])
            for x, y in zip(by_order, by_order[1:]):
                pair = self.check_pair(x["id"], y["id"])
                if not pair["ok"]:
                    raise ApiError(422, "PAIR_NOT_ALLOWED",
                                   f"{x['id']} 与 {y['id']} 不能同册", pair["checks"])

            ship_id = str(d.get("idempotency_key") or new_id("ship"))
            if ship_id in self.store.shipments:
                raise ApiError(409, "DUPLICATE_SHIPMENT", f"出货单 {ship_id} 已存在")
            ship = {
                "id": ship_id,
                "kind": "fascicle",
                "subscription_id": sub_id,
                "resident_id": sub["resident_id"],
                "sheet_ids": sheet_ids,
                "created_at": now(), "received_at": None,
            }
            self.store.shipments[ship_id] = ship
            for s in sheets:
                s["status"] = "shipped"
                self._log(s, "ship", {"shipment_id": ship_id})
                self.store.receipts.append({
                    "shipment_id": ship_id,
                    "subscription_id": sub_id,
                    "resident_id": sub["resident_id"],
                    "sheet_id": s["id"],
                    "content_id": s["content_id"],
                    "page_order": s["page_order"],
                    "revision": s["revision"],
                    "paper_type_id": s["paper_type_id"],
                    "received_at": None,
                })
            self.store.save()
            return ship

    def _reissue_key(self, sub_id: str, content_id: str, page_order: int,
                     revision: int) -> str:
        return f"{sub_id}:{Store.page_key(content_id, page_order)}:{revision}"

    def reissue_basis(self, subscription_id: str | None = None) -> dict:
        """查看补发依据：只给仍缺新版且已收旧页的住户，已发补件不重复占用。"""
        with self.store.lock:
            items = []
            sub_ids = [subscription_id] if subscription_id \
                else list(self.store.subscriptions)
            for sub_id in sub_ids:
                sub = self.store.subscriptions.get(sub_id)
                if sub is None:
                    raise ApiError(404, "SUBSCRIPTION_NOT_FOUND",
                                   f"订制不存在: {sub_id}")
                required = {(p["content_id"], p["page_order"])
                            for p in sub["required_pages"]}
                for key, corr in self.store.corrections.items():
                    if (corr["content_id"], corr["page_order"]) not in required:
                        continue
                    my_receipts = [r for r in self.store.receipts
                                   if r["subscription_id"] == sub_id
                                   and r["content_id"] == corr["content_id"]
                                   and r["page_order"] == corr["page_order"]]
                    old = [r for r in my_receipts
                           if r["revision"] < corr["to_revision"]]
                    new = [r for r in my_receipts
                           if r["revision"] >= corr["to_revision"]]
                    if not old or new:
                        # 没收到过旧页 -> 走正常待发队列，不属补发；已有新版 -> 不缺
                        continue
                    rkey = self._reissue_key(sub_id, corr["content_id"],
                                             corr["page_order"], corr["to_revision"])
                    occupied_ship = self.store.reissue_taken.get(rkey)
                    candidate = None
                    for s in self.store.sheets.values():
                        if s["status"] not in ("open", "committed"):
                            continue
                        if (s["content_id"] == corr["content_id"]
                                and s["page_order"] == corr["page_order"]
                                and s["revision"] == corr["to_revision"]
                                and s["paper_type_id"] == sub["paper_type_id"]):
                            ok, _, _ = self.is_qualified(s)
                            if ok and s["id"] not in self._sheets_in_shipments() \
                                    and not self._is_held(s):
                                candidate = s["id"]
                                break
                    items.append({
                        "subscription_id": sub_id,
                        "resident_id": sub["resident_id"],
                        "content_id": corr["content_id"],
                        "page_order": corr["page_order"],
                        "from_revision": corr["from_revision"],
                        "to_revision": corr["to_revision"],
                        "old_receipts": [r["sheet_id"] for r in old],
                        "missing_new_revision": True,
                        "reservation_key": rkey,
                        "occupied_by_shipment": occupied_ship,
                        "candidate_sheet_id": candidate,
                        "can_ship": candidate is not None and occupied_ship is None,
                    })
            return {"corrections": list(self.store.corrections.values()),
                    "reissues": items}

    def _sheets_in_shipments(self) -> set:
        used = set()
        for sh in self.store.shipments.values():
            used.update(sh["sheet_ids"])
        return used

    def ship_reissue(self, d: dict) -> dict:
        sub_id = str(_require(d, "subscription_id"))
        content_id = str(_require(d, "content_id"))
        page_order = int(_require(d, "page_order"))
        sheet_id = str(_require(d, "sheet_id"))
        with self.store.lock:
            sub = self.store.subscriptions.get(sub_id)
            if sub is None:
                raise ApiError(404, "SUBSCRIPTION_NOT_FOUND", f"订制不存在: {sub_id}")
            key = Store.page_key(content_id, page_order)
            corr = self.store.corrections.get(key)
            if corr is None:
                raise ApiError(404, "CORRECTION_NOT_FOUND",
                               f"该页无纠正登记: {key}")
            old = [r for r in self.store.receipts
                   if r["subscription_id"] == sub_id
                   and r["content_id"] == content_id
                   and r["page_order"] == page_order
                   and r["revision"] < corr["to_revision"]]
            if not old:
                raise ApiError(409, "NO_OLD_RECEIPT",
                               "住户未签收过旧版页，不满足补发条件（应走正常待发）")
            rkey = self._reissue_key(sub_id, content_id, page_order,
                                     corr["to_revision"])
            # 已发出的补件不能重复占用，优先拦截
            if rkey in self.store.reissue_taken:
                raise ApiError(409, "REISSUE_OCCUPIED",
                               f"该补件已由出货单 {self.store.reissue_taken[rkey]} 占用，"
                               "不能重复占用")
            if any(r["revision"] >= corr["to_revision"] for r in
                   self.store.receipts
                   if r["subscription_id"] == sub_id
                   and r["content_id"] == content_id
                   and r["page_order"] == page_order):
                raise ApiError(409, "ALREADY_HAS_NEW", "住户已收新版，无需补发")
            s = self.get_sheet(sheet_id)
            self._ensure_not_used(sheet_id)
            if s["status"] not in ("open", "committed"):
                raise ApiError(409, "BAD_SHEET_STATE",
                               f"印张状态 {s['status']}，不可出货")
            if not (s["content_id"] == content_id and s["page_order"] == page_order
                    and s["revision"] == corr["to_revision"]):
                raise ApiError(400, "SHEET_WRONG_VERSION",
                               "补件印张必须是纠正后的新版同页")
            if s["paper_type_id"] != sub["paper_type_id"]:
                raise ApiError(400, "PAPER_MISMATCH", "补件纸型与订制不符")
            ok, _, why = self.is_qualified(s)
            if not ok:
                raise ApiError(422, "UNQUALIFIED_SHEET", f"补件印张不合格: {why}")
            self._ensure_not_held(s)
            self._ensure_production_finished(s)

            ship_id = str(d.get("idempotency_key") or new_id("ship"))
            if ship_id in self.store.shipments:
                raise ApiError(409, "DUPLICATE_SHIPMENT", f"出货单 {ship_id} 已存在")
            ship = {
                "id": ship_id,
                "kind": "reissue",
                "subscription_id": sub_id,
                "resident_id": sub["resident_id"],
                "sheet_ids": [sheet_id],
                "correction": key,
                "created_at": now(), "received_at": None,
            }
            self.store.shipments[ship_id] = ship
            self.store.reissue_taken[rkey] = ship_id
            s["status"] = "shipped"
            self._log(s, "ship_reissue", {"shipment_id": ship_id})
            self.store.receipts.append({
                "shipment_id": ship_id,
                "subscription_id": sub_id,
                "resident_id": sub["resident_id"],
                "sheet_id": sheet_id,
                "content_id": content_id,
                "page_order": page_order,
                "revision": s["revision"],
                "paper_type_id": s["paper_type_id"],
                "received_at": None,
            })
            self.store.save()
            return ship

    def confirm_receipt(self, d: dict) -> dict:
        ship_id = str(_require(d, "shipment_id"))
        with self.store.lock:
            ship = self.store.shipments.get(ship_id)
            if ship is None:
                raise ApiError(404, "SHIPMENT_NOT_FOUND", f"出货单不存在: {ship_id}")
            if ship["received_at"] is None:
                ship["received_at"] = now()
                for r in self.store.receipts:
                    if r["shipment_id"] == ship_id:
                        r["received_at"] = ship["received_at"]
                self.store.save()
            return {"shipment": ship,
                    "receipts": [r for r in self.store.receipts
                                 if r["shipment_id"] == ship_id]}

    def list_shipments(self) -> list[dict]:
        with self.store.lock:
            return list(self.store.shipments.values())

    # ==================================================================
    # 班次排产 / 领工 / 报工域
    # ==================================================================
    # ---- 可控整数时钟 ----
    def advance_clock(self, d: dict) -> dict:
        """整数时钟只能向前走（含相等），不可回拨。"""
        tick = int(_require(d, "tick"))
        with self.store.lock:
            if tick < self.store.clock:
                raise ApiError(
                    409, "CLOCK_MOVES_FORWARD_ONLY",
                    f"时钟只能向前走：当前 {self.store.clock}，请求 {tick}")
            self.store.clock = tick
            self.store.save()
            return {"clock": self.store.clock}

    def get_clock(self) -> dict:
        with self.store.lock:
            return {"clock": self.store.clock,
                    "shift": self.store.shift}

    # ---- 班次 ----
    def set_shift(self, d: dict) -> dict:
        start = int(_require(d, "start"))
        end = int(_require(d, "end"))
        if end <= start:
            raise ApiError(400, "BAD_SHIFT", "班次终点必须大于起点（半开区间）")
        with self.store.lock:
            shift = {"id": str(d.get("id") or "SHIFT-1"),
                     "start": start, "end": end}
            self.store.shift = shift
            self.store.save()
            return shift

    # ---- 印机 ----
    def register_machine(self, d: dict) -> dict:
        mid = str(_require(d, "id"))
        paper_types = [str(x) for x in _require(d, "paper_types")]
        offsets = sorted(int(x) for x in _require(d, "offsets"))
        downtimes = self._norm_intervals(d.get("downtimes") or [])
        with self.store.lock:
            if mid in self.store.machines:
                raise ApiError(409, "DUPLICATE_ID", f"印机 {mid} 已存在")
            for pid in paper_types:
                self._paper(pid)
            machine = {"id": mid, "paper_types": paper_types,
                       "offsets": offsets, "downtimes": downtimes}
            self.store.machines[mid] = machine
            self.store.save()
            return machine

    def add_downtime(self, mid: str, d: dict) -> dict:
        """登记新停机区间；尚未领工的安排立即失效，等待重新发布。"""
        start = int(_require(d, "start"))
        end = int(_require(d, "end"))
        if end <= start:
            raise ApiError(400, "BAD_INTERVAL", "停机区间终点必须大于起点")
        with self.store.lock:
            m = self.store.machines.get(mid)
            if m is None:
                raise ApiError(404, "MACHINE_NOT_FOUND", f"印机不存在: {mid}")
            for ds, de in m["downtimes"]:
                if not (end <= ds or start >= de):
                    raise ApiError(409, "DOWNTIME_OVERLAP",
                                   f"新停机区间 [{start},{end}) 与既有 [{ds},{de}) 重叠")
            m["downtimes"].append([start, end])
            m["downtimes"].sort()
            invalidated = self._invalidate_unclaimed(
                reason="machine_downtime", machine_id=mid)
            self.store.save()
            return {"machine": m, "invalidated_assignments": invalidated}

    def list_machines(self) -> list[dict]:
        with self.store.lock:
            return list(self.store.machines.values())

    # ---- 夹具 ----
    def register_jig(self, d: dict) -> dict:
        jid = str(_require(d, "id"))
        paper_types = [str(x) for x in _require(d, "paper_types")]
        with self.store.lock:
            if jid in self.store.jigs:
                raise ApiError(409, "DUPLICATE_ID", f"夹具 {jid} 已存在")
            for pid in paper_types:
                self._paper(pid)
            jig = {"id": jid, "paper_types": paper_types}
            self.store.jigs[jid] = jig
            self.store.save()
            return jig

    def list_jigs(self) -> list[dict]:
        with self.store.lock:
            return list(self.store.jigs.values())

    # ---- 生产单 ----
    def intake_order(self, d: dict) -> dict:
        """以尚未压印的现有印张登记生产单；纸型在登记后固定。"""
        oid = str(d.get("id") or new_id("order"))
        sheet_id = str(_require(d, "sheet_id"))
        earliest = int(_require(d, "earliest_start"))
        latest = int(_require(d, "latest_finish"))
        front_dur = int(_require(d, "front_duration"))
        back_dur = int(_require(d, "back_duration"))
        min_wait = int(d.get("min_wait", 0))
        for name, val in (("earliest_start", earliest), ("latest_finish", latest),
                          ("front_duration", front_dur),
                          ("back_duration", back_dur), ("min_wait", min_wait)):
            if val < 0:
                raise ApiError(400, "BAD_ORDER", f"{name} 不能为负")
        if latest < earliest:
            raise ApiError(400, "BAD_ORDER", "最迟完工早于最早开工")
        with self.store.lock:
            if oid in self.store.orders:
                raise ApiError(409, "DUPLICATE_ID", f"生产单 {oid} 已存在")
            sheet = self.store.sheets.get(sheet_id)
            if sheet is None:
                raise ApiError(404, "SHEET_NOT_FOUND", f"印张不存在: {sheet_id}")
            if sheet.get("production_order_id"):
                raise ApiError(409, "SHEET_ALREADY_IN_ORDER",
                               f"印张 {sheet_id} 已登记生产单 "
                               f"{sheet['production_order_id']}")
            if sheet["front"]["embossed"] or sheet["back"]["embossed"]:
                raise ApiError(409, "SHEET_ALREADY_EMBOSSED",
                               "生产单只能登记尚未压印的印张")
            if sheet["status"] in ("scrapped", "shipped"):
                raise ApiError(409, "BAD_SHEET_STATE",
                               f"印张状态 {sheet['status']}，不可登记生产")
            paper = self._paper(sheet["paper_type_id"])
            order = {
                "id": oid,
                "sheet_id": sheet_id,
                "paper_type_id": sheet["paper_type_id"],
                "paper_allowed_offsets": list(paper.allowed_offsets),
                "earliest_start": earliest,
                "latest_finish": latest,
                "min_wait": min_wait,
                # 夹具：正面开工时锁定；此前为 None
                "jig_id": None,
                "front": {"duration": front_dur, "embossed": False,
                          "actual_offset": None, "confirmed_tick": None},
                "back": {"duration": back_dur, "embossed": False,
                         "actual_offset": None, "confirmed_tick": None},
                "feasible_pairs": [],
                "status": "open",   # open / scheduled / in_progress / done / scrapped
                "created_at": now(), "updated_at": now(),
            }
            order["feasible_pairs"] = self._order_feasible_pairs(sheet, order)
            if not order["feasible_pairs"]:
                raise ApiError(
                    422, "NO_FEASIBLE_OFFSET",
                    "该印张在现行两面定位与核验规则下无可行偏移组合，不能登记生产")
            self.store.orders[oid] = order
            sheet["production_order_id"] = oid
            self._log(sheet, "order_intake", {"order_id": oid})
            self.store.save()
            return order

    def list_orders(self) -> list[dict]:
        with self.store.lock:
            return list(self.store.orders.values())

    def _order_feasible_pairs(self, sheet: dict, order: dict) -> list[list[int]]:
        """按现行两面定位/核验规则预算可行 (front_offset, back_offset) 对。

        已压正面只使用实绩定位；两面偏移还须分别落在承做印机的可用偏移内
        （印机交集在排程枚举时再过滤，此处先保证几何/纸型可行）。
        """
        paper = self._paper(sheet["paper_type_id"])
        ff = sheet["front"]["actual_offset"] if sheet["front"]["embossed"] else None
        bf = sheet["back"]["actual_offset"] if sheet["back"]["embossed"] else None
        found = feasible_offsets(
            paper,
            self._face_points(sheet, "front"),
            self._face_points(sheet, "back"),
            sheet["front"]["read_direction"], sheet["back"]["read_direction"],
            fixed_front=ff, fixed_back=bf)
        return [[f["front_offset"], f["back_offset"]] for f in found]

    # ---- 排程发布 ----
    def publish_schedule(self, d: dict | None = None) -> dict:
        """发布从当前时刻到班次结束的排程；替换全部未领工安排。"""
        d = d or {}
        with self.store.lock:
            if self.store.shift is None:
                raise ApiError(409, "NO_SHIFT", "尚未登记班次")
            shift = self.store.shift
            now_tick = self.store.clock
            if now_tick >= shift["end"]:
                raise ApiError(409, "SHIFT_ENDED", "本班次已结束，不能再排程")

            # 正在压一面（已领工未回报）的印张与印机冻结
            busy_machines, frozen_sheets = set(), set()
            for a in self.store.assignments.values():
                if a["status"] == "claimed":
                    busy_machines.add(a["machine_id"])
                    frozen_sheets.add(a["sheet_id"])

            # 夹具既有占用（含正面已压背面未结的开放持有）
            jig_busy = self._current_jig_busy()

            # 重算每张候选单的几何可行偏移对（实绩可能在两次发布间变化）
            for order in self.store.orders.values():
                if order["status"] in ("done", "scrapped"):
                    continue
                sheet = self.store.sheets[order["sheet_id"]]
                order["feasible_pairs"] = self._order_feasible_pairs(sheet, order)

            scheduler = Scheduler(
                now_tick=now_tick, shift=shift,
                machines=self.store.machines, jigs=self.store.jigs,
                orders=list(self.store.orders.values()),
                busy_machines=busy_machines, jig_busy=jig_busy,
                frozen_sheets=frozen_sheets)
            result = scheduler.solve()

            # 旧的未领工安排立即失效；已领工身份保留
            invalidated = self._invalidate_unclaimed(reason="republish")
            self.store.schedule_gen += 1
            gen = self.store.schedule_gen

            assignments = []
            for oid in result["order_seq"]:
                chain = result["placed"][oid]
                order = self.store.orders[oid]
                sheet = self.store.sheets[order["sheet_id"]]
                spec = []
                for face, place in (("front", chain["front"]),
                                    ("back", chain["back"])):
                    if place is None:
                        continue
                    aid = f"{gen}-{oid}-{face[0].upper()}"
                    assignment = {
                        "id": aid,
                        "generation": gen,
                        "order_id": oid,
                        "sheet_id": order["sheet_id"],
                        "face": face,
                        "machine_id": place["machine_id"],
                        "jig_id": chain["jig_id"],
                        "offset": place["offset"],
                        "start": place["start"],
                        "end": place["end"],
                        "status": "scheduled",   # scheduled/claimed/reported/invalid
                        "claimed_tick": None,
                        "reported_tick": None,
                        "invalid_reason": None,
                        "created_at": now(),
                    }
                    self.store.assignments[aid] = assignment
                    assignments.append(assignment)
                    spec.append(assignment)
                # 发布即把两面选定定位写回印张（未压印面仍可由下一次发布改选）
                for face, place in (("front", chain["front"]),
                                    ("back", chain["back"])):
                    if place is None:
                        continue
                    if not sheet[face]["embossed"]:
                        sheet[face]["selected_offset"] = place["offset"]
                if order["status"] == "open":
                    order["status"] = "scheduled"
                self._log(sheet, "schedule",
                          {"generation": gen, "chain": {
                              "jig_id": chain["jig_id"],
                              "front": chain["front"], "back": chain["back"]}})

            self.store.schedule = {
                "generation": gen,
                "published_at_tick": now_tick,
                "shift_start": shift["start"], "shift_end": shift["end"],
                "assignment_ids": [a["id"] for a in assignments],
                "unscheduled": result["unscheduled"],
                "search_nodes": result["nodes"],
                "budget_hit": result["budget_hit"],
                "invalidated_previous": invalidated,
            }
            self.store.save()
            return self.schedule_view()

    def schedule_view(self) -> dict:
        with self.store.lock:
            meta = self.store.schedule
            current = []
            if meta:
                for aid in meta["assignment_ids"]:
                    a = self.store.assignments.get(aid)
                    if a is not None:
                        current.append(a)
            return {
                "clock": self.store.clock,
                "shift": self.store.shift,
                "schedule": meta,
                "assignments": current,
                "active_assignments": [
                    a for a in self.store.assignments.values()
                    if a["status"] in ("scheduled", "claimed")],
                "orders": list(self.store.orders.values()),
            }

    # ---- 领工 ----
    def claim_assignment(self, aid: str, d: dict | None = None) -> dict:
        """工人到排定时刻凭当前安排领工；成功即实际占用印机与夹具。"""
        d = d or {}
        with self.store.lock:
            a = self.store.assignments.get(aid)
            if a is None:
                raise ApiError(404, "ASSIGNMENT_NOT_FOUND",
                               f"领工身份不存在: {aid}")
            if a["status"] == "invalid":
                raise ApiError(
                    409, "ASSIGNMENT_INVALID",
                    f"安排已失效（{a.get('invalid_reason')}），请按最新排程领工")
            if a["status"] == "reported":
                raise ApiError(409, "ALREADY_REPORTED",
                               f"作业 {aid} 已完工回报")
            if a["status"] == "claimed":
                raise ApiError(409, "ALREADY_CLAIMED",
                               f"作业 {aid} 已被领工")
            # 必须是当前代排程里的有效安排
            meta = self.store.schedule
            if meta is None or a["generation"] != meta["generation"]:
                raise ApiError(409, "ASSIGNMENT_INVALID",
                               "该安排不属于当前排程，已被重新发布替换")
            tick = self.store.clock
            if tick < a["start"]:
                raise ApiError(
                    409, "NOT_YET_TIME",
                    f"未到排定开工时刻 {a['start']}（当前 {tick}），不能提前领工")
            if tick >= a["end"]:
                raise ApiError(
                    409, "WINDOW_CLOSED",
                    f"已过该作业排定区间 [{a['start']},{a['end']})，安排失效")
            order = self.store.orders.get(a["order_id"])
            sheet = self.store.sheets.get(a["sheet_id"])
            if order is None or sheet is None:
                raise ApiError(404, "ORDER_OR_SHEET_GONE", "生产单或印张已不存在")
            if order["status"] in ("done", "scrapped") or \
                    sheet["status"] == "scrapped":
                raise ApiError(409, "ORDER_NOT_ACTIVE",
                               f"生产单状态 {order['status']}，不能领工")

            # 实时占用核对：印机
            machine = self.store.machines.get(a["machine_id"])
            if machine is None:
                raise ApiError(404, "MACHINE_NOT_FOUND",
                               f"印机不存在: {a['machine_id']}")
            for other in self.store.assignments.values():
                if other["id"] == aid or other["status"] != "claimed":
                    continue
                if other["machine_id"] == a["machine_id"]:
                    raise ApiError(
                        409, "MACHINE_OCCUPIED",
                        f"印机 {a['machine_id']} 正被作业 {other['id']} 实际占用")
            for ds, de in machine["downtimes"]:
                if not (a["end"] <= ds or a["start"] >= de):
                    raise ApiError(
                        409, "MACHINE_DOWN",
                        f"印机停机区间 [{ds},{de}) 与作业区间冲突，安排已不可执行")

            # 实时占用核对：夹具（正面锁新夹具；背面必须仍是原夹具）
            holder = self._jig_holder(a["jig_id"])
            if a["face"] == "front":
                if holder is not None and holder != order["id"]:
                    raise ApiError(
                        409, "JIG_OCCUPIED",
                        f"夹具 {a['jig_id']} 仍被生产单 {holder} 占用，不能开工")
            else:
                if order["jig_id"] != a["jig_id"]:
                    raise ApiError(
                        409, "JIG_MISMATCH",
                        f"背面必须沿用正面锁定的夹具 {order['jig_id']}")
                if holder is not None and holder != order["id"]:
                    raise ApiError(409, "JIG_OCCUPIED",
                                   f"夹具 {a['jig_id']} 被其它单占用")

            # 前序实绩核对
            if a["face"] == "back":
                if not order["front"]["embossed"]:
                    raise ApiError(409, "FRONT_NOT_DONE",
                                   "正面尚无压印实绩，不能领背面工")
                ready_tick = order["front"]["confirmed_tick"] + order["min_wait"]
                if tick < ready_tick:
                    raise ApiError(
                        409, "WAIT_NOT_MET",
                        f"背面等待期未到：最早 {ready_tick}（当前 {tick}）")
                if not sheet["front"]["embossed"]:
                    raise ApiError(409, "FRONT_NOT_DONE", "印张正面实绩缺失")

            a["status"] = "claimed"
            a["claimed_tick"] = tick
            if a["face"] == "front":
                order["jig_id"] = a["jig_id"]  # 正面开工即锁定夹具
            if order["status"] != "in_progress":
                order["status"] = "in_progress"
            self._log(sheet, "claim", {"assignment_id": aid, "tick": tick})
            self.store.save()
            return {"assignment": a, "expected_end": a["end"],
                    "clock": tick}

    # ---- 报工 ----
    def report_assignment(self, aid: str, d: dict | None = None) -> dict:
        """按领工身份回报完工；重复回报同一事实只生效一次，冲突回报拒绝。"""
        d = d or {}
        with self.store.lock:
            a = self.store.assignments.get(aid)
            if a is None:
                raise ApiError(404, "ASSIGNMENT_NOT_FOUND",
                               f"领工身份不存在: {aid}")
            # 重复回报同一事实：幂等返回，不二次生效
            if a["status"] == "reported":
                return {"assignment": a, "idempotent": True,
                        "clock": self.store.clock}
            if a["status"] == "invalid":
                raise ApiError(
                    409, "ASSIGNMENT_INVALID",
                    f"该安排已失效（{a.get('invalid_reason')}），其完工回报不予受理")
            if a["status"] != "claimed":
                raise ApiError(409, "NOT_CLAIMED",
                               "作业尚未领工，不能回报完工")
            tick = self.store.clock
            # 报工不得早于领工时给出的预计结束时刻；到点未报，资源仍实际占用
            if tick < a["end"]:
                raise ApiError(
                    409, "TOO_EARLY",
                    f"未到预计结束时刻 {a['end']}（当前 {tick}），不能报工")

            order = self.store.orders[a["order_id"]]
            sheet = self.store.sheets[a["sheet_id"]]
            face = a["face"]

            # 回报按领工身份确认该面及其定位：偏移必须与领工指令一致
            given_offset = d.get("offset", a["offset"])
            if int(given_offset) != a["offset"]:
                raise ApiError(
                    409, "CONFLICT_REPORT",
                    f"冲突回报：领工定位偏移 {a['offset']}，回报 {given_offset}")
            if order[face]["embossed"]:
                # 同一面已有实绩且身份不一致才算冲突；同身份上面已幂等拦截
                raise ApiError(409, "FACE_ALREADY_EMBOSSED",
                               f"{face} 面已有压印实绩，冲突回报拒绝")

            # 用领工定位做完整双面核验（另一面未压时用其选定定位参与核验）
            offsets = {}
            for fname in ("front", "back"):
                if sheet[fname]["embossed"]:
                    offsets[fname] = sheet[fname]["actual_offset"]
                elif fname == face:
                    offsets[fname] = a["offset"]
                else:
                    selected = sheet[fname]["selected_offset"]
                    if selected is None:
                        raise ApiError(409, "NO_OFFSET_FOR_VERIFY",
                                       f"另一面 {fname} 尚无定位，无法双面核验")
                    offsets[fname] = selected
            result = self._sheet_verify(sheet, offsets["front"], offsets["back"])
            if not result["ok"]:
                raise ApiError(422, "VERIFY_FAILED",
                               "回报定位双面核验未通过，拒绝确认实绩",
                               result["errors"])

            # 写入压印实绩（登记生产的纸只能经此路径改变实绩）
            f = sheet[face]
            f["embossed"] = True
            f["actual_offset"] = a["offset"]
            f["actual_dots"] = f["planned_dots"]
            f["embossed_at"] = now()
            order[face]["embossed"] = True
            order[face]["actual_offset"] = a["offset"]
            order[face]["confirmed_tick"] = tick

            a["status"] = "reported"
            a["reported_tick"] = tick
            # 正面实绩确认后释放印机；夹具仍持有（背面等待期从该时刻起算）
            if sheet["front"]["embossed"] and sheet["back"]["embossed"]:
                sheet["status"] = "committed"
                order["status"] = "done"
                self._log(sheet, "order_done", {"order_id": order["id"]})
            self._log(sheet, "report", {"assignment_id": aid, "face": face,
                                        "tick": tick, "offset": a["offset"]})
            self.store.save()
            return {"assignment": a, "verify": result, "idempotent": False,
                    "order_status": order["status"], "sheet_status": sheet["status"]}

    def list_assignments(self) -> dict:
        with self.store.lock:
            return {"assignments": list(self.store.assignments.values())}

    # ---- 实时占用视图 ----
    def occupancy_view(self) -> dict:
        with self.store.lock:
            machines = []
            for mid, m in self.store.machines.items():
                claimed = [a["id"] for a in self.store.assignments.values()
                           if a["machine_id"] == mid and a["status"] == "claimed"]
                machines.append({
                    "machine_id": mid, "downtimes": m["downtimes"],
                    "claimed_assignments": claimed,
                    "occupied": bool(claimed),
                })
            jigs = []
            for jid in self.store.jigs:
                holder = self._jig_holder(jid)
                held_by = None
                if holder is not None:
                    order = self.store.orders[holder]
                    held_by = {
                        "order_id": holder, "sheet_id": order["sheet_id"],
                        "front_done": order["front"]["embossed"],
                        "back_done": order["back"]["embossed"],
                    }
                jigs.append({"jig_id": jid, "held_by": held_by,
                             "occupied": held_by is not None})
            return {"clock": self.store.clock,
                    "machines": machines, "jigs": jigs}

    # ---- 车间域辅助 ----
    def _invalidate_unclaimed(self, reason: str,
                              machine_id: str | None = None) -> list[str]:
        """使所有未领工的排程安排失效（重新发布或新停机时调用）。"""
        out = []
        for a in self.store.assignments.values():
            if a["status"] != "scheduled":
                continue
            if machine_id is not None and a["machine_id"] != machine_id:
                continue
            a["status"] = "invalid"
            a["invalid_reason"] = reason
            out.append(a["id"])
        return out

    def _jig_holder(self, jig_id: str):
        """返回当前实际持有该夹具的生产单 id；无持有者返回 None。

        持有自正面领工起，到背面实绩确认或印张报废为止。已领工未回报的
        正面作业、正面已压背面未结（含等待/在途背面）都算持有。
        """
        for order in self.store.orders.values():
            if order["jig_id"] != jig_id or order["status"] in (
                    "done", "scrapped"):
                continue
            if order["front"]["embossed"] and order["back"]["embossed"]:
                continue
            return order["id"]
        return None

    def _current_jig_busy(self) -> list[tuple]:
        """构造调度器输入的夹具历史占用列表。

        元组 (jig_id, start, end, order_id)：
        - 已领工正面未回报：[claim, None) 开放持有；
        - 正面已压背面未结：[正面确认刻度, None) 开放持有；
        - 已领工背面未回报：[正面确认/开工, None)（同上开放持有）。
        开放持有 end=None 表示在班次剩余时间内不外借。
        """
        busy = []
        for order in self.store.orders.values():
            jig_id = order["jig_id"]
            if not jig_id or order["status"] in ("done", "scrapped"):
                continue
            if order["front"]["embossed"] and order["back"]["embossed"]:
                continue
            start = order["front"]["confirmed_tick"]
            if start is None:
                # 正面已领工但尚未回报：以领工时刻为占用起点
                claimed = [a for a in self.store.assignments.values()
                           if a["order_id"] == order["id"]
                           and a["face"] == "front" and a["status"] == "claimed"]
                start = claimed[0]["claimed_tick"] if claimed else self.store.clock
            busy.append((jig_id, start, None, order["id"]))
        return busy

    @staticmethod
    def _norm_intervals(raw: list) -> list[list[int]]:
        out = []
        for item in raw:
            s, e = int(item[0]), int(item[1])
            if e <= s:
                raise ApiError(400, "BAD_INTERVAL",
                               f"停机区间 [{s},{e}) 终点必须大于起点")
            out.append([s, e])
        out.sort()
        for x, y in zip(out, out[1:]):
            if y[0] < x[1]:
                raise ApiError(400, "BAD_INTERVAL",
                               f"停机区间重叠: {x} 与 {y}")
        return out

    def _ensure_production_finished(self, sheet: dict) -> None:
        """登记生产的纸两面完工前不能出货。"""
        if not sheet.get("production_order_id"):
            return
        if not (sheet["front"]["embossed"] and sheet["back"]["embossed"]):
            raise ApiError(
                409, "PRODUCTION_NOT_FINISHED",
                f"印张 {sheet['id']} 的生产单 {sheet['production_order_id']} "
                "尚未两面完工，不能出货")

    # ==================================================================
    # 原纸批次追溯 / 召回域（委托 PaperLedger，统一 ApiError 与锁）
    # ==================================================================
    def create_paper_batch(self, d: dict) -> dict:
        with self.store.lock:
            try:
                return self.ledger.create_batch(d)
            except TraceError as e:
                raise _trace(e)

    def list_paper_batches(self) -> list[dict]:
        with self.store.lock:
            return self.ledger.list_batches()

    def intake_paper_pack(self, d: dict) -> dict:
        with self.store.lock:
            try:
                return self.ledger.intake_pack(d)
            except TraceError as e:
                raise _trace(e)

    def list_paper_packs(self) -> list[dict]:
        with self.store.lock:
            return self.ledger.list_packs()

    def get_paper_pack(self, pack_id: str) -> dict:
        with self.store.lock:
            try:
                return self.ledger.pack_detail(pack_id)
            except TraceError as e:
                raise _trace(e)

    def repack_paper(self, d: dict) -> dict:
        with self.store.lock:
            try:
                return self.ledger.repack(d)
            except TraceError as e:
                raise _trace(e)

    def list_paper_moves(self) -> list[dict]:
        with self.store.lock:
            return self.ledger.list_moves()

    def list_paper_draws(self) -> list[dict]:
        with self.store.lock:
            return self.ledger.list_draws()

    def add_paper_evidence(self, d: dict) -> dict:
        with self.store.lock:
            try:
                return self.ledger.add_evidence(d)
            except TraceError as e:
                raise _trace(e)

    def list_paper_evidence(self) -> list[dict]:
        with self.store.lock:
            return self.ledger.list_evidence()

    def start_recall(self, d: dict) -> dict:
        with self.store.lock:
            try:
                return self.ledger.start_recall(d)
            except TraceError as e:
                raise _trace(e)

    def release_recall(self, rid: str, d: dict) -> dict:
        with self.store.lock:
            try:
                return self.ledger.release_recall(rid, d)
            except TraceError as e:
                raise _trace(e)

    def list_recalls(self) -> list[dict]:
        with self.store.lock:
            return self.ledger.list_recalls()

    def recall_view(self, rid: str) -> dict:
        with self.store.lock:
            try:
                return self.ledger.recall_view(rid)
            except TraceError as e:
                raise _trace(e)

    def sheet_trace(self, sid: str) -> dict:
        """印张的原纸来源与各生效召回命中（无来源记录列为 untraceable）。"""
        with self.store.lock:
            s = self.store.sheets.get(sid)
            if s is None:
                raise ApiError(404, "SHEET_NOT_FOUND", f"印张不存在: {sid}")
            return {
                "sheet_id": sid,
                "paper_origin": s.get("paper_origin"),
                "traceable": s.get("paper_origin") is not None,
                "recall_hits": self.ledger.sheet_recall_hits(s),
                "blocked": bool(self.ledger.sheet_blocked(s)),
            }
