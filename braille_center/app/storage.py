# -*- coding: utf-8 -*-
"""线程安全的内存存储，可选 JSON 快照持久化。

业务上已经签收的明细在订制变更或印张报废后必须保留，因此 receipts /
shipments / corrections 只追加、不随队列重算而删除。

班次排产域（时钟、班次、印机、夹具、生产单、排程、领工身份）同样落入快照，
保证服务重启后班次、已领工身份和夹具占用可以继续使用。
"""
from __future__ import annotations

import json
import os
import threading
import uuid


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class Store:
    def __init__(self, snapshot_path: str | None = None):
        self._lock = threading.RLock()
        self.snapshot_path = snapshot_path
        self.paper_types: dict[str, dict] = {}
        # 页次 key = content_id + "#" + page_order -> 最新版 page 对象
        self.pages: dict[str, dict] = {}
        self.sheets: dict[str, dict] = {}
        self.subscriptions: dict[str, dict] = {}
        self.shipments: dict[str, dict] = {}
        self.receipts: list[dict] = []
        # 编辑纠正登记：page_key -> correction 对象
        self.corrections: dict[str, dict] = {}
        # 已经发出的补件占用：reservation_key -> shipment_id，防止重复占用
        self.reissue_taken: dict[str, str] = {}

        # ---- 原纸批次追溯 / 召回域 ----
        # 供货批次 id -> {id, paper_type_id, note, created_at}
        self.paper_batches: dict[str, dict] = {}
        # 纸包（含退役旧包）id -> pack 对象，张位 1..size 从取纸端起固定编号
        self.paper_packs: dict[str, dict] = {}
        # 换包记录（只追加）
        self.paper_moves: list[dict] = []
        # 换包序号
        self.paper_next_move_seq: int = 0
        # 领纸记录 draw_id -> draw；sheet_id -> draw_id 反查
        self.paper_draws: dict[str, dict] = {}
        self.paper_draws_by_sheet: dict[str, str] = {}
        # 补录证据（只追加）：[{pack_id, position, batch_id, ...}]
        self.paper_evidence: list[dict] = []
        # 召回 id -> {id, batch_id, status: active/released, ...}
        self.recalls: dict[str, dict] = {}

        # ---- 巡回阅览预约域 ----
        # 可控整数时钟（与班次域时钟独立；逐格推进，只能向前）
        self.rc_clock: int = 0
        # 服务点 id -> {"id"}；有向调运路线 (from,to) -> 正整数耗时
        self.rc_points: dict[str, dict] = {}
        self.rc_routes: dict[tuple[str, str], int] = {}
        # 实物读本 id -> 登记对象（含 kind、寄件来源、当前状态）
        self.rc_books: dict[str, dict] = {}
        # 普通寄件（已签收才能登记成读本，原寄件记录与签收继续可查）
        self.rc_parcels: dict[str, dict] = {}
        # 馆外借出 id -> 借出对象（due、两个备选点、实际归还点）
        self.rc_loans: dict[str, dict] = {}
        # 阅览预约 id -> 预约对象（点、[start,end)、绑定书、状态）
        self.rc_appointments: dict[str, dict] = {}
        # 已落定刻度记录（只追加）：tick -> 落定的安排，重送不产生实绩
        self.rc_settled_ticks: dict[int, dict] = {}
        # 归还登记幂等：loan_id -> 首次登记内容（重复登记冲突拒绝）
        self.rc_returns: dict[str, dict] = {}
        # 通用幂等键：idempotency_key -> (路径, 响应指纹)
        self.rc_idem: dict[str, list] = {}
        # 自增序号
        self.rc_seq: int = 0

        # ---- 班次排产域 ----
        # 只能向前走的整数时钟（刻度）
        self.clock: int = 0
        # 有限班次 {"id", "start", "end"}，区间含起点不含终点
        self.shift: dict | None = None
        # 印机：id -> {"id","paper_types","offsets","downtimes":[[s,e],...]}
        self.machines: dict[str, dict] = {}
        # 夹具：id -> {"id","paper_types":[...]}
        self.jigs: dict[str, dict] = {}
        # 生产单：id -> order 对象（见 service.intake_order）
        self.orders: dict[str, dict] = {}
        # 领工身份（面作业）：assignment_id -> assignment 对象
        self.assignments: dict[str, dict] = {}
        # 排程代次：每次发布 +1，旧的未领工安排随代次失效
        self.schedule_gen: int = 0
        # 当前排程发布信息 {"generation","published_at","shift_end",...}
        self.schedule: dict | None = None

        if snapshot_path and os.path.exists(snapshot_path):
            self._load()

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    # ---- 页次辅助 ----
    @staticmethod
    def page_key(content_id: str, page_order: int) -> str:
        return f"{content_id}#{page_order}"

    def latest_page(self, content_id: str, page_order: int) -> dict | None:
        return self.pages.get(self.page_key(content_id, page_order))

    # ---- 快照 ----
    def _dump(self) -> dict:
        return {
            "paper_types": self.paper_types,
            "pages": self.pages,
            "sheets": self.sheets,
            "subscriptions": self.subscriptions,
            "shipments": self.shipments,
            "receipts": self.receipts,
            "corrections": self.corrections,
            "reissue_taken": self.reissue_taken,
            # 班次排产域
            "clock": self.clock,
            "shift": self.shift,
            "machines": self.machines,
            "jigs": self.jigs,
            "orders": self.orders,
            "assignments": self.assignments,
            "schedule_gen": self.schedule_gen,
            "schedule": self.schedule,
            # 原纸批次追溯 / 召回域
            "paper_batches": self.paper_batches,
            "paper_packs": self.paper_packs,
            "paper_moves": self.paper_moves,
            "paper_next_move_seq": self.paper_next_move_seq,
            "paper_draws": self.paper_draws,
            "paper_draws_by_sheet": self.paper_draws_by_sheet,
            "paper_evidence": self.paper_evidence,
            "recalls": self.recalls,
            # 巡回阅览预约域（路线键元组在 JSON 中编码为 "from\\0to"）
            "rc_clock": self.rc_clock,
            "rc_points": self.rc_points,
            "rc_routes": {f"{u}\x00{v}": w for (u, v), w in self.rc_routes.items()},
            "rc_books": self.rc_books,
            "rc_parcels": self.rc_parcels,
            "rc_loans": self.rc_loans,
            "rc_appointments": self.rc_appointments,
            "rc_settled_ticks": self.rc_settled_ticks,
            "rc_returns": self.rc_returns,
            "rc_idem": self.rc_idem,
            "rc_seq": self.rc_seq,
        }

    def _load(self) -> None:
        with open(self.snapshot_path, "r", encoding="utf-8") as f:
            raw = f.read().strip()
        if not raw:
            return  # 空快照文件视为全新存储
        data = json.loads(raw)
        defaults = {
            "clock": 0, "shift": None, "machines": {}, "jigs": {},
            "orders": {}, "assignments": {}, "schedule_gen": 0,
            "schedule": None,
            # 原纸批次追溯 / 召回域（兼容旧快照）
            "paper_batches": {}, "paper_packs": {}, "paper_moves": [],
            "paper_next_move_seq": 0, "paper_draws": {},
            "paper_draws_by_sheet": {}, "paper_evidence": [], "recalls": {},
            # 巡回阅览预约域（兼容旧快照）
            "rc_clock": 0, "rc_points": {}, "rc_routes": {},
            "rc_books": {}, "rc_parcels": {}, "rc_loans": {},
            "rc_appointments": {}, "rc_settled_ticks": {},
            "rc_returns": {}, "rc_idem": {}, "rc_seq": 0,
        }
        for k, v in data.items():
            setattr(self, k, v)
        # 兼容旧快照：补齐缺失字段
        for k, v in defaults.items():
            if not hasattr(self, k):
                setattr(self, k, v)
        # 路线键从 JSON 字符串还原为元组
        if self.rc_routes and isinstance(next(iter(self.rc_routes)), str):
            self.rc_routes = {
                tuple(k.split("\x00", 1)): w  # type: ignore[arg-type]
                for k, w in self.rc_routes.items()
            }
        # JSON 对象的整数键（已落定刻度）还原为 int
        if self.rc_settled_ticks:
            self.rc_settled_ticks = {
                int(k): v for k, v in self.rc_settled_ticks.items()
            }

    def save(self) -> None:
        if not self.snapshot_path:
            return
        tmp = self.snapshot_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._dump(), f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.snapshot_path)
