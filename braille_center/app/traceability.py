# -*- coding: utf-8 -*-
"""原纸批次追溯与召回（纯领域逻辑，不依赖 HTTP）。

领域对象（全部 JSON 可序列化，由 Store 持有）
--------------------------------------------
- ``paper_batches``：供货批次 {id, paper_type_id}
- ``paper_packs``：纸包（含已退出使用的旧包）
  {id, paper_type_id, batch_id(混装输出包为 None), size, remaining,
   status: active/retired, created_via: intake/move, ...}
  包内张位从取纸端起固定编号 1..size，领纸只从 1 号位取，领走后号位保留可查。
- ``paper_moves``：换包记录。有序换包保存完整张位映射；无序换包只记录
  输入/输出包与各自张数，具体去向由可行去向记录（flow）刻画。
- ``paper_draws``：领纸记录 draw_id -> {sheet_id, pack_id, position, paper_type_id}
- ``paper_evidence``：补录证据 [ {pack_id, position, batch_id} ]
- ``recalls``：召回 {id, batch_id, status: active/released}

语义要点
--------
- 换包一次用尽输入包的**在库剩余**张：输入包退役，输出包为新包；张数守恒、
  纸型相同。每个纸包至多被一次换包消耗，血缘是一片合并/拆分森林。
- 有序换包：按提交的旧包次序、包内取纸方向拼接，再按新包次序与取纸方向
  分装，映射固定。无序换包：输入张可任意排列进新包，每个输出张位可以是
  任意一张输入张（容量 1 的二部匹配），每张只去一处。
- 证据给某个（包, 原始张位）钉死供货批次，对该张位后续整条链路上的同一物理
  纸生效；与全部既有记录不可同时成立则拒绝登记。
- 召回判定按批次做单位容量流：
  * 确定命中：该终端节点在任意完整可行去向记录中都属于召回批次；
  * 可能命中：存在一份可行去向记录使其属于召回批次；
  * 排除：没有任何可行去向记录能让召回批次的纸到达该节点。
  库存纸包/已出货包裹的命中张数上下界由同一流网络算出，且每个界都由一份
  完整可行的流量分配（即一份完整去向记录）达到。
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone

from .storage import new_id


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TraceError(Exception):
    def __init__(self, code: str, message: str, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


# ----------------------------------------------------------------------
# 单位容量 Dinic 最大流
# ----------------------------------------------------------------------
class _Edge:
    __slots__ = ("to", "rev", "cap", "init_cap", "tag")

    def __init__(self, to: int, rev: int, cap: int, tag=None):
        self.to = to
        self.rev = rev
        self.cap = cap
        self.init_cap = cap
        self.tag = tag  # ('term', group) / ('ev', pack, pos) / None


class _Dinic:
    def __init__(self, n: int):
        self.g: list[list[_Edge]] = [[] for _ in range(n)]
        self.level = [-1] * n
        self.it = [0] * n

    def add_edge(self, u: int, v: int, cap: int, tag=None) -> _Edge:
        f = _Edge(v, len(self.g[v]), cap, tag)
        r = _Edge(u, len(self.g[u]), 0, None)
        self.g[u].append(f)
        self.g[v].append(r)
        return f

    def _bfs(self, s: int, t: int) -> bool:
        self.level = [-1] * len(self.g)
        self.level[s] = 0
        q = deque([s])
        while q:
            u = q.popleft()
            for e in self.g[u]:
                if e.cap > 0 and self.level[e.to] < 0:
                    self.level[e.to] = self.level[u] + 1
                    q.append(e.to)
        return self.level[t] >= 0

    def _dfs(self, u: int, t: int, f: int) -> int:
        if u == t:
            return f
        while self.it[u] < len(self.g[u]):
            e = self.g[u][self.it[u]]
            if e.cap > 0 and self.level[e.to] == self.level[u] + 1:
                d = self._dfs(e.to, t, min(f, e.cap))
                if d > 0:
                    e.cap -= d
                    self.g[e.to][e.rev].cap += d
                    return d
            self.it[u] += 1
        return 0

    def max_flow(self, s: int, t: int) -> int:
        flow = 0
        INF = 10**9
        while self._bfs(s, t):
            self.it = [0] * len(self.g)
            while True:
                f = self._dfs(s, t, INF)
                if f == 0:
                    break
                flow += f
        return flow

    def edge_used(self, e: _Edge) -> bool:
        return e.cap < e.init_cap


# ----------------------------------------------------------------------
# 追溯台账
# ----------------------------------------------------------------------
class PaperLedger:
    """所有方法都假定调用方已持有 Store.lock。"""

    def __init__(self, store):
        self.s = store

    # ================= 批次 =================
    def create_batch(self, d: dict) -> dict:
        bid = str(d.get("id") or new_id("batch"))
        paper_type_id = str(d["paper_type_id"])
        if paper_type_id not in self.s.paper_types:
            raise TraceError("PAPER_NOT_FOUND", f"纸型不存在: {paper_type_id}")
        if bid in self.s.paper_batches:
            raise TraceError("DUPLICATE_ID", f"供货批次 {bid} 已存在")
        batch = {"id": bid, "paper_type_id": paper_type_id,
                 "note": d.get("note", ""), "created_at": _now()}
        self.s.paper_batches[bid] = batch
        self.s.save()
        return batch

    def list_batches(self) -> list[dict]:
        return list(self.s.paper_batches.values())

    # ================= 纸包入库 =================
    def intake_pack(self, d: dict) -> dict:
        pid = str(d.get("id") or new_id("pack"))
        batch_id = str(d["batch_id"])
        size = int(d["size"])
        if size <= 0:
            raise TraceError("BAD_PACK", "张数必须为正整数")
        batch = self.s.paper_batches.get(batch_id)
        if batch is None:
            raise TraceError("BATCH_NOT_FOUND", f"供货批次不存在: {batch_id}")
        if pid in self.s.paper_packs:
            raise TraceError("DUPLICATE_ID", f"纸包 {pid} 已存在")
        pack = {
            "id": pid,
            "paper_type_id": batch["paper_type_id"],
            "batch_id": batch_id,
            "size": size,
            "remaining": size,
            "status": "active",
            "created_via": "intake",
            "created_at": _now(),
            "retired_at": None,
            "retired_move_id": None,
        }
        self.s.paper_packs[pid] = pack
        self.s.save()
        return pack

    def list_packs(self) -> list[dict]:
        return list(self.s.paper_packs.values())

    def get_pack(self, pack_id: str) -> dict:
        pack = self.s.paper_packs.get(pack_id)
        if pack is None:
            raise TraceError("PACK_NOT_FOUND", f"纸包不存在: {pack_id}")
        return pack

    def _remaining_positions(self, pack: dict) -> list[int]:
        return list(range(pack["size"] - pack["remaining"] + 1, pack["size"] + 1))

    def _drawn_positions(self, pack: dict) -> list[int]:
        return list(range(1, pack["size"] - pack["remaining"] + 1))

    # ================= 换包（合装/分装） =================
    def repack(self, d: dict) -> dict:
        input_ids = [str(x) for x in d["inputs"]]
        outputs_raw = d["outputs"]
        ordered = bool(d.get("ordered", False))
        if not input_ids:
            raise TraceError("BAD_REPACK", "至少需要一个输入纸包")
        if not outputs_raw:
            raise TraceError("BAD_REPACK", "至少需要一个输出纸包")
        inputs, outputs = [], []
        for pid in input_ids:
            pack = self.get_pack(pid)
            if pack["status"] != "active":
                raise TraceError("PACK_NOT_ACTIVE",
                                 f"纸包 {pid} 已退出使用，不能再参与换包")
            inputs.append(pack)
        paper_type_id = inputs[0]["paper_type_id"]
        if any(p["paper_type_id"] != paper_type_id for p in inputs):
            raise TraceError("PAPER_TYPE_MISMATCH", "换包各包纸型必须相同")
        seen = set()
        for item in outputs_raw:
            opid = str(item.get("id") or new_id("pack"))
            osize = int(item["size"])
            if osize <= 0:
                raise TraceError("BAD_REPACK", "输出包张数必须为正整数")
            if opid in self.s.paper_packs or opid in seen:
                raise TraceError("DUPLICATE_ID", f"输出纸包号已存在: {opid}")
            seen.add(opid)
            outputs.append({"id": opid, "size": osize})
        in_total = sum(p["remaining"] for p in inputs)
        out_total = sum(o["size"] for o in outputs)
        if in_total != out_total:
            raise TraceError("COUNT_MISMATCH",
                             "换包张数不守恒",
                             {"input_remaining": in_total, "output_total": out_total})

        move_id = new_id("move")
        seq = self.s.paper_next_move_seq
        # 有序：按提交的输入包次序、包内取纸方向拼接所有剩余张
        sequence: list[list[str]] = []
        if ordered:
            for pack in inputs:
                for pos in self._remaining_positions(pack):
                    sequence.append([pack["id"], pos])
            if len(sequence) != in_total:
                raise TraceError("BAD_REPACK", "有序序列长度异常")
        # 按提交的输出包次序、包内取纸方向依次分装
        mapping: list[list[str]] = []
        if ordered:
            idx = 0
            for o in outputs:
                for _ in range(o["size"]):
                    mapping.append(sequence[idx])
                    idx += 1
        record = {
            "id": move_id,
            "seq": seq,
            "ordered": ordered,
            "paper_type_id": paper_type_id,
            "inputs": [{"pack_id": p["id"],
                        "size": p["size"],
                        "remaining_at_move": p["remaining"]} for p in inputs],
            "outputs": [{"pack_id": o["id"], "size": o["size"]} for o in outputs],
            # 仅有序换包有固定映射：扁平化的输出张位 -> 来源[包,张位]
            "sequence": sequence,
            "mapping": mapping,
            "created_at": _now(),
        }
        self.s.paper_moves.append(record)
        self.s.paper_next_move_seq += 1

        # 建输出包（混装包没有唯一供货批次）
        cursor = 0
        for o in outputs:
            self.s.paper_packs[o["id"]] = {
                "id": o["id"],
                "paper_type_id": paper_type_id,
                "batch_id": None,
                "size": o["size"],
                "remaining": o["size"],
                "status": "active",
                "created_via": "move",
                "created_at": _now(),
                "retired_at": None,
                "retired_move_id": None,
                "born_move_id": move_id,
            }
            if ordered:
                for pos in range(1, o["size"] + 1):
                    origin = mapping[cursor]
                    cursor += 1
                    record.setdefault("output_origins", []).append(
                        {"pack_id": o["id"], "position": pos,
                         "origin_pack": origin[0], "origin_position": origin[1]})
        # 输入包退役，原记录与位置仍可查
        for pack in inputs:
            pack["status"] = "retired"
            pack["retired_at"] = _now()
            pack["retired_move_id"] = move_id
        self.s.save()
        return record

    def list_moves(self) -> list[dict]:
        return list(self.s.paper_moves)

    # ================= 领纸 =================
    def draw_paper(self, pack_id: str, sheet_id: str,
                   paper_type_id: str) -> dict:
        pack = self.get_pack(pack_id)
        if pack["status"] != "active":
            raise TraceError("PACK_NOT_ACTIVE",
                             f"纸包 {pack_id} 已退出使用，不能领纸")
        if pack["paper_type_id"] != paper_type_id:
            raise TraceError("PAPER_TYPE_MISMATCH",
                             f"纸包纸型 {pack['paper_type_id']} 与印张要求 "
                             f"{paper_type_id} 不符")
        if pack["remaining"] <= 0:
            raise TraceError("PACK_EMPTY", f"纸包 {pack_id} 已无在库张")
        if sheet_id in self.s.paper_draws_by_sheet:
            raise TraceError("SHEET_ALREADY_DRAWN",
                             f"印张 {sheet_id} 已固定来源张位，不能重复领纸")
        position = pack["size"] - pack["remaining"] + 1  # 取纸端 = 当前 1 号位
        # 召回拦截：确定或可能命中的纸不得领用
        hits = self.position_recall_hits(pack_id, position)
        blocked = [h for h in hits if h["hit"] in ("definite", "possible")]
        if blocked:
            raise TraceError("RECALL_HOLD",
                             f"纸包 {pack_id} 张位 {position} 被未解除召回拦截",
                             blocked)
        draw_id = new_id("draw")
        draw = {"id": draw_id, "sheet_id": sheet_id, "pack_id": pack_id,
                "position": position, "paper_type_id": pack["paper_type_id"],
                "created_at": _now()}
        self.s.paper_draws[draw_id] = draw
        self.s.paper_draws_by_sheet[sheet_id] = draw_id
        pack["remaining"] -= 1
        self.s.save()
        return draw

    def list_draws(self) -> list[dict]:
        return list(self.s.paper_draws.values())

    # ================= 证据 =================
    def add_evidence(self, d: dict) -> dict:
        pack_id = str(d["pack_id"])
        position = int(d["position"])
        batch_id = str(d["batch_id"])
        pack = self.get_pack(pack_id)
        if not (1 <= position <= pack["size"]):
            raise TraceError("BAD_POSITION",
                             f"张位须在 1..{pack['size']} 之间")
        if batch_id not in self.s.paper_batches:
            raise TraceError("BATCH_NOT_FOUND", f"供货批次不存在: {batch_id}")
        for ev in self.s.paper_evidence:
            if ev["pack_id"] == pack_id and ev["position"] == position:
                if ev["batch_id"] == batch_id:
                    return ev  # 同一事实重复补录，幂等
                raise TraceError(
                    "EVIDENCE_CONFLICT",
                    f"张位 {pack_id}#{position} 已有证据指向批次 "
                    f"{ev['batch_id']}，与 {batch_id} 矛盾")
        # 必须与全部已有记录同时成立：该批次的纸能在某份完整去向记录中到达此节点
        if not self._batch_can_reach(batch_id, pack_id, position):
            raise TraceError(
                "EVIDENCE_CONFLICT",
                f"证据不可登记：批次 {batch_id} 的纸在现有换包/领纸/证据记录下 "
                f"不可能到达 {pack_id}#{position}")
        ev = {"id": new_id("ev"), "pack_id": pack_id, "position": position,
              "batch_id": batch_id, "note": d.get("note", ""),
              "created_at": _now()}
        self.s.paper_evidence.append(ev)
        self.s.save()
        return ev

    def list_evidence(self) -> list[dict]:
        return list(self.s.paper_evidence)

    # ================= 召回 =================
    def start_recall(self, d: dict) -> dict:
        batch_id = str(d["batch_id"])
        if batch_id not in self.s.paper_batches:
            raise TraceError("BATCH_NOT_FOUND", f"供货批次不存在: {batch_id}")
        rid = str(d.get("id") or new_id("recall"))
        if rid in self.s.recalls:
            raise TraceError("DUPLICATE_ID", f"召回 {rid} 已存在")
        for r in self.s.recalls.values():
            if r["batch_id"] == batch_id and r["status"] == "active":
                raise TraceError("RECALL_ALREADY_ACTIVE",
                                 f"批次 {batch_id} 已有生效中的召回 {r['id']}")
        rec = {"id": rid, "batch_id": batch_id, "status": "active",
               "note": d.get("note", ""), "created_at": _now(),
               "released_at": None}
        self.s.recalls[rid] = rec
        self.s.save()
        return rec

    def release_recall(self, rid: str, d: dict | None = None) -> dict:
        rec = self.s.recalls.get(rid)
        if rec is None:
            raise TraceError("RECALL_NOT_FOUND", f"召回不存在: {rid}")
        if rec["status"] == "released":
            return rec
        rec["status"] = "released"
        rec["released_at"] = _now()
        rec["release_note"] = (d or {}).get("note", "")
        self.s.save()
        return rec

    def list_recalls(self) -> list[dict]:
        return list(self.s.recalls.values())

    def _active_recalls(self) -> list[dict]:
        return [r for r in self.s.recalls.values() if r["status"] == "active"]

    # ------------------------------------------------------------------
    # 流网络：把入库叶张 -> 换包路由 -> 终端（在库张位/领纸）建成单位容量 DAG
    # ------------------------------------------------------------------
    def _evidence_list(self, extra: tuple | None = None) -> list[dict]:
        evs = list(self.s.paper_evidence)
        if extra is not None:
            pack_id, position, batch_id = extra
            evs = evs + [{"pack_id": pack_id, "position": position,
                          "batch_id": batch_id}]
        return evs

    def _build_network(self, color_batch: str | None,
                       open_terminal_groups: set | None,
                       required_probes: list | None = None,
                       probes_only: bool = False):
        """构造单颜色（供货批次）流网络，采用节点分裂 + 串联探针，保证精确。

        每个张位拆成 ``in -> out``（容量 1，表达“每张纸只去一处”）。
        若该张位有证据/探针固定为批次 X：
        - 在当前颜色 == X 的网络里，``in->out`` 这条边带 ``probe`` 标记，
          流量要继续沿下游/终端走就**必须**经过它，因此“该颜色经过此张位”
          被强制；纸的物理去向（下游路由、领纸、在库）不受影响；
        - 在当前颜色 != X 的网络里，``in->out`` 容量置 0，该颜色无法进入，
          其它颜色自然走不进来，颜色互斥由此精确落实。
        普通张位的 ``in->out`` 为容量 1 的无标记边。
        color_batch 为 None 时不过滤颜色（结构性校验）。
        """
        required_probes = required_probes or []
        all_evs = self._evidence_list()
        # 待验探针（可能含尚未持久化的一条，tuple 来自 _evidence_feasible）
        records = list(all_evs)
        for p in required_probes:
            if isinstance(p, dict):
                records.append(p)
            else:  # (pack_id, position, batch_id)
                records.append({"pack_id": p[0], "position": p[1],
                                "batch_id": p[2]})
        ev_map = {(ev["pack_id"], ev["position"]): ev["batch_id"]
                  for ev in records}

        nodes: dict = {}

        def nid(key) -> int:
            if key not in nodes:
                nodes[key] = len(nodes)
            return nodes[key]

        S, T = nid(("S",)), nid(("T",))
        for pid, pack in self.s.paper_packs.items():
            for pos in range(1, pack["size"] + 1):
                nid(("in", pid, pos))
                nid(("out", pid, pos))
        for did in self.s.paper_draws:
            nid(("draw", did))
        din = _Dinic(len(nodes))
        source_edges, terminal_edges, probe_edges = [], [], []

        def sin(pack_id, pos):
            return nid(("in", pack_id, pos))

        def sout(pack_id, pos):
            return nid(("out", pack_id, pos))

        # 张位 in->out：异色证据张位置 0；当前颜色证据张位带 probe 标记
        for pid, pack in self.s.paper_packs.items():
            for pos in range(1, pack["size"] + 1):
                fb = ev_map.get((pid, pos))
                if color_batch is not None and fb is not None \
                        and fb != color_batch:
                    cap, tag = 0, None
                elif fb is not None and (color_batch is None
                                         or fb == color_batch):
                    cap, tag = 1, ("probe", pid, pos)
                else:
                    cap, tag = 1, None
                e = din.add_edge(sin(pid, pos), sout(pid, pos), cap, tag=tag)
                if tag is not None:
                    probe_edges.append(e)

        # 入库叶张：S -> in，只开放当前颜色的叶张
        leaf_count = 0
        for pid, pack in self.s.paper_packs.items():
            if pack["created_via"] != "intake":
                continue
            for pos in range(1, pack["size"] + 1):
                if color_batch is None or pack["batch_id"] == color_batch:
                    e = din.add_edge(S, sin(pid, pos), 1)
                    source_edges.append(e)
                    leaf_count += 1

        # 换包路由：上游 out -> 下游 in（单位容量，全保留）
        for mv in self.s.paper_moves:
            if mv["ordered"]:
                for item in mv.get("output_origins", []):
                    din.add_edge(
                        sout(item["origin_pack"], item["origin_position"]),
                        sin(item["pack_id"], item["position"]), 1)
            else:
                out_slots = []
                for o in mv["outputs"]:
                    for pos in range(1, o["size"] + 1):
                        out_slots.append((o["pack_id"], pos))
                for inp in mv["inputs"]:
                    in_pack = self.s.paper_packs[inp["pack_id"]]
                    start = in_pack["size"] - inp["remaining_at_move"] + 1
                    for pos in range(start, start + inp["remaining_at_move"]):
                        u = sout(inp["pack_id"], pos)
                        for (opid, opos) in out_slots:
                            din.add_edge(u, sin(opid, opos), 1)

        term_meta = {}

        # 领纸终端：out -> draw -> T（可行性校验只留探针时屏蔽普通终端）
        for did, draw in self.s.paper_draws.items():
            pid, pos = draw["pack_id"], draw["position"]
            dnode = nid(("draw", did))
            din.add_edge(sout(pid, pos), dnode, 1)
            group = ("sheet", draw["sheet_id"])
            if not probes_only and (
                    open_terminal_groups is None or group in open_terminal_groups):
                e = din.add_edge(dnode, T, 1, tag=group)
                terminal_edges.append(e)
                term_meta[e] = group
        # 在库张位终端：out -> T
        for pid, pack in self.s.paper_packs.items():
            if pack["status"] != "active":
                continue
            for pos in self._remaining_positions(pack):
                if probes_only:
                    continue
                group = ("stock", pid, pos)
                if open_terminal_groups is None or group in open_terminal_groups:
                    e = din.add_edge(sout(pid, pos), T, 1, tag=group)
                    terminal_edges.append(e)
                    term_meta[e] = group
        # 可行性模式：每个当前颜色探针串接一条到 T 的边，使 max-flow 必须
        # 尽量占满探针；非探针张位无终端，流量只能经探针离开，占满即可行。
        terminal_probe_edges: dict[tuple[str, int], _Edge] = {}
        if probes_only:
            for (pid, pos), fb in ev_map.items():
                if color_batch is not None and fb != color_batch:
                    continue
                e = din.add_edge(sout(pid, pos), T, 1, tag=("probe", pid, pos))
                terminal_probe_edges[(pid, pos)] = e

        meta = {"leaf_count": leaf_count, "ev_map": ev_map,
                "term_meta": term_meta, "nodes": nodes,
                "slot_out": sout, "probe_edges": probe_edges,
                "terminal_probe_edges": terminal_probe_edges}
        return din, nid, source_edges, terminal_edges, meta

    def _evidence_feasible(self, extra: tuple | None = None) -> bool:
        """现有证据（可含一条待登记证据）能否与全部记录同时成立。

        逐批次做单位容量流：该批次每条证据对应一条串联的探针边，只有该颜色
        的纸经过对应张位时探针边才有流量。探针无法全部占满，说明存在争用
        同一叶张、或与入库批次/换包路由矛盾，判定为不可同时成立。
        """
        evs = self._evidence_list(extra)
        batches = {ev["batch_id"] for ev in evs}
        for batch_id in batches:
            probes = [{"pack_id": ev["pack_id"], "position": ev["position"],
                       "batch_id": ev["batch_id"]}
                      for ev in evs if ev["batch_id"] == batch_id]
            required_slots = {(p["pack_id"], p["position"]) for p in probes}
            din, nid, _, _, meta = self._build_network(
                batch_id, None, required_probes=probes, probes_only=True)
            if meta["leaf_count"] == 0:
                return False
            S, T = nid(("S",)), nid(("T",))
            din.max_flow(S, T)
            # 每个必需探针张位的终端边都必须占满（按张位去重，避免串联边重复计）
            tpe = meta["terminal_probe_edges"]
            if any(not din.edge_used(tpe[k]) for k in required_slots):
                return False
        return True

    def _batch_can_reach(self, batch_id: str, pack_id: str,
                         position: int) -> bool:
        return self._evidence_feasible((pack_id, position, batch_id))

    def _flow_to_group(self, batch_id: str,
                       groups: set | None) -> tuple[int, _Dinic, dict, list]:
        din, nid, _, terms, meta = self._build_network(batch_id, groups)
        S, T = nid(("S",)), nid(("T",))
        total = din.max_flow(S, T)
        used = [e.tag for e in terms if din.edge_used(e)]
        return total, din, meta, used

    def _max_hits(self, batch_id: str, groups: set) -> int:
        """该批次能到达给定终端组的最大张数（上界）。"""
        total, _, _, used = self._flow_to_group(batch_id, groups)
        return len(used)

    def _min_hits(self, batch_id: str, groups: set, all_terminal_groups: set) -> int:
        """该批次在给定终端组的最小张数（下界）= 总量 - 能躲到组外的最大量。"""
        leaf_total = sum(
            p["size"] for p in self.s.paper_packs.values()
            if p["created_via"] == "intake" and p["batch_id"] == batch_id)
        outside = all_terminal_groups - groups
        _, _, _, used_out = self._flow_to_group(batch_id, outside)
        return leaf_total - len(used_out)

    def _all_terminal_groups(self) -> set:
        groups = set()
        for draw in self.s.paper_draws.values():
            groups.add(("sheet", draw["sheet_id"]))
        for pid, pack in self.s.paper_packs.items():
            if pack["status"] == "active":
                for pos in self._remaining_positions(pack):
                    groups.add(("stock", pid, pos))
        return groups

    # ------------------------------------------------------------------
    # 单节点判定
    # ------------------------------------------------------------------
    def classify_node(self, batch_id: str, group) -> str:
        """对终端节点返回 definite / possible / excluded。"""
        all_groups = self._all_terminal_groups()
        if group not in all_groups:
            return "excluded"
        mx = self._max_hits(batch_id, {group})
        if mx == 0:
            return "excluded"
        mn = self._min_hits(batch_id, {group}, all_groups)
        return "definite" if mn >= 1 else "possible"

    def position_recall_hits(self, pack_id: str, position: int) -> list[dict]:
        out = []
        group = ("stock", pack_id, position)
        for rec in self._active_recalls():
            hit = self.classify_node(rec["batch_id"], group)
            out.append({"recall_id": rec["id"], "batch_id": rec["batch_id"],
                        "hit": hit})
        return out

    def sheet_recall_hits(self, sheet: dict) -> list[dict]:
        """印张对所有生效召回的命中情况；无来源记录的旧印张为 untraceable。"""
        origin = sheet.get("paper_origin")
        if not origin:
            return [{"recall_id": rec["id"], "batch_id": rec["batch_id"],
                     "hit": "untraceable"} for rec in self._active_recalls()]
        draw = self.s.paper_draws.get(origin["draw_id"])
        if draw is None:
            return [{"recall_id": rec["id"], "batch_id": rec["batch_id"],
                     "hit": "untraceable"} for rec in self._active_recalls()]
        group = ("sheet", sheet["id"])
        return [{"recall_id": rec["id"], "batch_id": rec["batch_id"],
                 "hit": self.classify_node(rec["batch_id"], group)}
                for rec in self._active_recalls()]

    def sheet_blocked(self, sheet: dict) -> list[dict]:
        """返回拦住该印张的生效召回（确定/可能/无法追溯都拦）。"""
        return [h for h in self.sheet_recall_hits(sheet)
                if h["hit"] in ("definite", "possible", "untraceable")]

    # ------------------------------------------------------------------
    # 召回全景查询
    # ------------------------------------------------------------------
    def recall_view(self, recall_id: str) -> dict:
        rec = self.s.recalls.get(recall_id)
        if rec is None:
            raise TraceError("RECALL_NOT_FOUND", f"召回不存在: {recall_id}")
        batch_id = rec["batch_id"]
        all_groups = self._all_terminal_groups()

        # ---- 在库纸包 ----
        stock_packs = []
        for pid, pack in self.s.paper_packs.items():
            if pack["status"] != "active" or pack["remaining"] == 0:
                continue
            positions = []
            gset = set()
            for pos in self._remaining_positions(pack):
                g = ("stock", pid, pos)
                gset.add(g)
                positions.append({"position": pos,
                                  "hit": self.classify_node(batch_id, g)})
            lo = self._min_hits(batch_id, gset, all_groups)
            hi = self._max_hits(batch_id, gset)
            stock_packs.append({
                "pack_id": pid, "paper_type_id": pack["paper_type_id"],
                "remaining": pack["remaining"], "positions": positions,
                "hit_bounds": {"min": lo, "max": hi},
                "definite_positions": [p["position"] for p in positions
                                       if p["hit"] == "definite"],
                "possible_positions": [p["position"] for p in positions
                                       if p["hit"] == "possible"],
            })

        # ---- 印张 ----
        sheet_rows = []
        for sid, sheet in self.s.sheets.items():
            hits = self.sheet_recall_hits(sheet)
            mine = next((h for h in hits if h["recall_id"] == recall_id), None)
            if mine is None:
                continue
            row = {"sheet_id": sid, "hit": mine["hit"],
                   "status": sheet["status"],
                   "paper_origin": sheet.get("paper_origin")}
            sheet_rows.append(row)

        # ---- 已出货包裹：仍可能命中（含无法追溯）才需通知 ----
        shipments = []
        for ship in self.s.shipments.values():
            entries, trace_groups = [], set()
            untraceable = 0
            for sid in ship["sheet_ids"]:
                sheet = self.s.sheets.get(sid)
                if sheet is None:
                    continue
                hits = self.sheet_recall_hits(sheet)
                mine = next((h for h in hits if h["recall_id"] == recall_id), None)
                if mine is None:
                    continue
                entries.append({"sheet_id": sid, "hit": mine["hit"],
                                "paper_origin": sheet.get("paper_origin")})
                if mine["hit"] in ("definite", "possible"):
                    trace_groups.add(("sheet", sid))
                elif mine["hit"] == "untraceable":
                    untraceable += 1
            if not any(e["hit"] in ("definite", "possible", "untraceable")
                       for e in entries):
                continue
            lo = self._min_hits(batch_id, trace_groups, all_groups) \
                if trace_groups else 0
            hi = self._max_hits(batch_id, trace_groups) \
                if trace_groups else 0
            shipments.append({
                "shipment_id": ship["id"], "kind": ship["kind"],
                "resident_id": ship["resident_id"],
                "subscription_id": ship["subscription_id"],
                "received": ship["received_at"] is not None,
                "received_at": ship["received_at"],
                "sheets": entries,
                "traceable_hit_bounds": {"min": lo, "max": hi},
                "untraceable_sheet_count": untraceable,
                "need_contact": True,
            })

        return {
            "recall": rec,
            "batch_id": batch_id,
            "active": rec["status"] == "active",
            "stock_packs": stock_packs,
            "sheets": sheet_rows,
            "shipments_to_contact": shipments,
            "note": "上下界针对有来源记录的纸；untraceable 为无来源旧印张，"
                    "按谨慎原则一并拦截/通知",
        }

    def pack_detail(self, pack_id: str) -> dict:
        pack = self.get_pack(pack_id)
        ev_map = {(ev["pack_id"], ev["position"]): ev["batch_id"]
                  for ev in self._evidence_list()}
        positions = []
        for pos in range(1, pack["size"] + 1):
            drawn = pos <= pack["size"] - pack["remaining"]
            row = {"position": pos, "in_stock": not drawn,
                   "evidence_batch": ev_map.get((pack_id, pos))}
            if pack["status"] == "active" and not drawn:
                row["recall_hits"] = self.position_recall_hits(pack_id, pos)
            positions.append(row)
        return {"pack": pack, "positions": positions}
