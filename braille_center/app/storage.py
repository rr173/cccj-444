# -*- coding: utf-8 -*-
"""线程安全的内存存储，可选 JSON 快照持久化。

业务上已经签收的明细在订制变更或印张报废后必须保留，因此 receipts /
shipments / corrections 只追加、不随队列重算而删除。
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
        }

    def _load(self) -> None:
        with open(self.snapshot_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        for k, v in data.items():
            setattr(self, k, v)

    def save(self) -> None:
        if not self.snapshot_path:
            return
        tmp = self.snapshot_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._dump(), f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.snapshot_path)
