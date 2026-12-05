# -*- coding: utf-8 -*-
"""盲文分册寄送核心业务服务（无 HTTP 依赖，可独立单测）。"""
from __future__ import annotations

from datetime import datetime, timezone

from .geometry import PaperType, feasible_offsets, verify_faces
from .storage import Store, new_id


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
                "front": _face_state(d.get("front_read_direction", "LTR"),
                                     _dots(d, "front_dots")),
                "back": _face_state(d.get("back_read_direction", "LTR"),
                                    _dots(d, "back_dots")),
                "scrap_reason": None,
                "history": [{"at": now(), "action": "intake"}],
                "created_at": now(),
                "updated_at": now(),
            }
            self.store.sheets[sid] = sheet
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
            if not any_embossed and d.get("candidate_paper_type_ids"):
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
                if ok and s["id"] not in self._sheets_in_shipments():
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
                            if ok and s["id"] not in self._sheets_in_shipments():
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
