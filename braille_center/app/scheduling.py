# -*- coding: utf-8 -*-
"""班次排产的纯算法部分（无状态、可独立单测）。

时间模型
--------
整数时钟只能向前走；所有时间区间都含起点、不含终点（[start, end)），
恰好到期算按时。班次 [shift_start, shift_end) 同样半开。

资源约束
--------
1. 每台印机同一时段只能做一面；印机另有停机区间（半开），作业区间与停机
   区间不得相交（端点相接允许：[a,b) 与 [b,c) 不相交）。
2. 每个夹具从正面开工到背面实绩确认期间始终被同一张纸独占，等待或转机
   也不能外借。排程时按 [正面开工, 背面完工) 整体检测夹具区间冲突。
3. 一张纸先正面、再背面；背面开工 >= 正面实绩确认时刻 + 最短等待。
   排程阶段没有实绩时刻，用正面计划完工时刻代替（实际领工回报后重排会以
   实绩确认时刻为准）。
4. 面作业的印机必须支持该纸型且支持该面选定的横向偏移；夹具必须支持
   该纸型。已压正面的单使用正面实绩定位。
5. 每张入选的单必须把剩余工序一次排齐（只剩背面则背面必须排上），
   最迟完工时刻为硬约束（背面完工 <= due，恰等于 due 算按时）。

目标与可复现性
--------------
在以上约束下最大化“本班次内两面按期做完的整纸张数”；并列时按完全确定的
字典序择优，因此同一状态下结果可复现。算法采用 EDD（最迟完工优先）顺序的
深度优先搜索 + 分支定界，并先把每单的结构链按“资源三元组（夹具×正面机×
背面机）”无损折叠（同三元组下不同偏移的时间与资源占用完全等价），使分支
因子与偏移对数量解耦。题设规模（个位数印机/夹具、六张纸）下毫秒级完成，
且保证找到最大按期整纸数。
"""
from __future__ import annotations

from typing import Optional

# DFS 安全节点预算：题设规模经资源三元组折叠后远不会触达，仅作兜底
NODE_BUDGET = 50000


def overlaps(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    """半开区间相交判定：端点相接（a_end == b_start）不算相交。"""
    return a_start < b_end and b_start < a_end


def machine_available(machine: dict, start: int, end: int) -> bool:
    """作业 [start,end) 是否避开该印机全部停机区间。"""
    for ds, de in machine["downtimes"]:
        if overlaps(start, end, ds, de):
            return False
    return True


def machine_supports(machine: dict, paper_type_id: str, offset: int) -> bool:
    return (paper_type_id in machine["paper_types"]
            and offset in machine["offsets"])


class Scheduler:
    """单班次确定性排程器。

    构造参数均为只读快照（dict/list），排程结果不回写任何输入对象。
    """

    def __init__(self, *, now_tick: int, shift: dict, machines: dict,
                 jigs: dict, orders: list[dict],
                 busy_machines: set, jig_busy: list[tuple],
                 frozen_sheets: set):
        self.now = now_tick
        self.shift_start = int(shift["start"])
        self.shift_end = int(shift["end"])
        self.machines = machines
        self.jigs = jigs
        # 可参与重排的候选单：未报废、两面未齐、未处于正在压印冻结态
        self.orders = [
            o for o in orders
            if o["status"] not in ("done", "scrapped")
            and not (o["front"]["embossed"] and o["back"]["embossed"])
            and o["sheet_id"] not in frozen_sheets
        ]
        # 正在压一面的印机：本代排程完全不安排新工作
        self.busy_machines = set(busy_machines)
        # 夹具既有占用：(jig_id, start, end, order_id)；end=None 表示开放持有
        # （正面已压背面未结，或背面在途）。order_id 用于跳过本单自身的持有。
        self.jig_busy = list(jig_busy)
        self.nodes = 0

    # ---------- 资源台账（搜索过程中增量维护） ----------
    def _initial_machine_busy(self) -> dict:
        """印机时间线：已领工未回报的作业区间 + 全程冻结标记。"""
        busy: dict[str, list] = {}
        for mid in self.busy_machines:
            busy.setdefault(mid, [])  # 冻结机仅通过候选过滤体现
        return busy

    def _jig_free(self, jig_id: str, start: int, end: int,
                  jig_holds: dict, owner_order_id: Optional[str] = None) -> bool:
        """夹具在 [start,end) 是否空闲：既看历史占用，也看本代排程。

        owner_order_id 给定时跳过该单自身的历史持有（本单背面续用自己的
        正面夹具，不属于冲突）。
        """
        for jid, bs, be, oid in self.jig_busy:
            if jid != jig_id or oid == owner_order_id:
                continue
            if be is None:
                # 开放持有：与班次内任何其它单的新需求都冲突
                if overlaps(start, end, self.shift_start, self.shift_end):
                    return False
            elif overlaps(start, end, bs, be):
                return False
        for bs, be in jig_holds.get(jig_id, []):
            if overlaps(start, end, bs, be):
                return False
        return True

    # ---------- 单个单的可行链枚举 ----------
    @staticmethod
    def _dedupe_chains(chains: list[dict]) -> list[dict]:
        """按资源三元组无损折叠结构链。

        同一 (夹具, 正面印机, 背面印机) 下不同偏移产出的链，时间区间与资源
        占用完全相同，对“最大按期整纸数”目标完全等价。折叠时只能在**真实
        枚举出来的可行链**中挑选（每条链的两面偏移都来自同一几何可行对），
        取偏移对字典序最小的整条代表，避免把两个分属不同可行对的偏移拼成
        几何不可行的组合。折叠后每单链数上界 = 夹具数 × 印机数²，与偏移对
        数量解耦。
        """
        best: dict[tuple, dict] = {}
        for c in chains:
            key = (c["jig_id"],
                   c["front"]["machine_id"] if c["front"] else None,
                   c["back"]["machine_id"])
            cur = best.get(key)
            if cur is None:
                best[key] = c
                continue
            cur_pair = (cur["front"]["offset"] if cur["front"] else None,
                        cur["back"]["offset"])
            new_pair = (c["front"]["offset"] if c["front"] else None,
                        c["back"]["offset"])
            if new_pair < cur_pair:
                best[key] = c
        return list(best.values())

    def _chains_for_order(self, order: dict) -> list[dict]:
        """枚举该单在“最早可开工时刻”下的全部可行工序链。

        链 = {"front": {...}|None, "back": {...}, "jig_id"}。
        front 为 None 表示正面已压（只剩背面）。偏移组合取自服务层按现行
        两面定位/核验规则预算好的 feasible_pairs（已压正面使用实绩定位）。
        """
        pid = order["paper_type_id"]
        front_done = order["front"]["embossed"]
        front_dur = int(order["front"]["duration"])
        back_dur = int(order["back"]["duration"])
        min_wait = int(order["min_wait"])
        earliest = max(int(order["earliest_start"]), self.now,
                       self.shift_start)
        due = min(int(order["latest_finish"]), self.shift_end)
        chains = []

        jig_ids = sorted(jid for jid, j in self.jigs.items()
                         if pid in j["paper_types"])
        machine_ids = sorted(mid for mid, m in self.machines.items()
                             if mid not in self.busy_machines
                             and pid in m["paper_types"])
        # 几何可行的 (front_offset, back_offset) 组合
        pairs = [tuple(x) for x in order["feasible_pairs"]]

        if front_done:
            # 只剩背面：夹具是正面实绩锁定的原夹具
            jig_id = order["jig_id"]
            if jig_id is None or pid not in self.jigs.get(jig_id, {}).get(
                    "paper_types", []):
                return []
            wait_base = int(order["front"]["confirmed_tick"])
            back_earliest = max(earliest, wait_base + min_wait)
            back_offsets = sorted({bo for _fo, bo in pairs})
            for mid in machine_ids:
                for bo in back_offsets:
                    if bo not in self.machines[mid]["offsets"]:
                        continue
                    bs = back_earliest
                    be = bs + back_dur
                    if be > due:
                        continue
                    chains.append({
                        "jig_id": jig_id, "front": None,
                        "back": {"machine_id": mid, "offset": bo,
                                 "start": bs, "end": be},
                    })
            return chains

        # 两面都未压：枚举 可行偏移对 × 正面印机 × 背面印机 × 夹具
        for jig_id in jig_ids:
            for fo, bo in pairs:
                for fmid in machine_ids:
                    if fo not in self.machines[fmid]["offsets"]:
                        continue
                    fs = earliest
                    fe = fs + front_dur
                    if fe > self.shift_end:
                        continue
                    for bmid in machine_ids:
                        if bo not in self.machines[bmid]["offsets"]:
                            continue
                        bs = max(fe + min_wait, earliest)
                        be = bs + back_dur
                        if be > due:
                            continue
                        chains.append({
                            "jig_id": jig_id,
                            "front": {"machine_id": fmid, "offset": fo,
                                      "start": fs, "end": fe},
                            "back": {"machine_id": bmid, "offset": bo,
                                     "start": bs, "end": be},
                        })
        return chains

    # ---------- 最早可行落点（按当前资源台账逐档后移） ----------
    def _place_face(self, face: dict, machine: dict, not_before: int,
                    machine_busy: dict) -> Optional[dict]:
        """在指定印机上寻找 >= not_before 的最早不冲突落点。"""
        dur = face["end"] - face["start"]
        t = not_before
        guard = 0
        while t + dur <= self.shift_end:
            guard += 1
            if guard > self.shift_end - self.shift_start + 2:
                return None
            end = t + dur
            clash = False
            for bs, be in machine_busy.get(machine["id"], []):
                if overlaps(t, end, bs, be):
                    t = be  # 跳到该占用之后再试
                    clash = True
                    break
            if clash:
                continue
            if not machine_available(machine, t, end):
                # 落到停机区间：跳到该停机区间之后
                hit = None
                for ds, de in machine["downtimes"]:
                    if overlaps(t, end, ds, de):
                        hit = de
                        break
                t = hit if hit is not None else t + 1
                continue
            return {"machine_id": machine["id"], "offset": face["offset"],
                    "start": t, "end": end}
        return None

    def _place_chain(self, chain: dict, order: dict,
                     machine_busy: dict, jig_holds: dict) -> Optional[dict]:
        """把一条结构链在当前资源台账上落地，返回带具体时刻的链。"""
        due = min(int(order["latest_finish"]), self.shift_end)
        earliest = max(int(order["earliest_start"]), self.now,
                       self.shift_start)
        jig_id = chain["jig_id"]
        placed = {"jig_id": jig_id, "front": None, "back": None}

        if chain["front"] is None:
            # 背面-only
            b0 = chain["back"]
            bp = self._place_face(
                {"id": None, "offset": b0["offset"],
                 "end": b0["end"], "start": b0["start"]},
                self.machines[b0["machine_id"]],
                max(earliest,
                    int(order["front"]["confirmed_tick"])
                    + int(order["min_wait"])),
                machine_busy)
            if bp is None or bp["end"] > due:
                return None
            if not self._jig_free(jig_id, bp["start"], bp["end"], jig_holds,
                                  owner_order_id=order["id"]):
                return None
            placed["back"] = bp
            return placed

        f0, b0 = chain["front"], chain["back"]
        fp = self._place_face(
            {"id": None, "offset": f0["offset"],
             "end": f0["end"], "start": f0["start"]},
            self.machines[f0["machine_id"]], earliest, machine_busy)
        if fp is None:
            return None
        bp = self._place_face(
            {"id": None, "offset": b0["offset"],
             "end": b0["end"], "start": b0["start"]},
            self.machines[b0["machine_id"]],
            fp["end"] + int(order["min_wait"]), machine_busy)
        if bp is None or bp["end"] > due:
            return None
        # 夹具整链占用 [正面开工, 背面完工)
        if not self._jig_free(jig_id, fp["start"], bp["end"], jig_holds,
                              owner_order_id=order["id"]):
            return None
        placed["front"] = fp
        placed["back"] = bp
        return placed

    # ---------- 主入口 ----------
    def solve(self) -> dict:
        """确定性 DFS + 分支定界，最大化按期做完整张纸的数量。

        - EDD（最迟完工升序、单号并列）固定枚举次序；
        - 每单结构链先按资源三元组无损折叠，分支因子与偏移对数量解耦；
        - 分支定界：剩余单全入选也无法超过当前最优时立即回退；
        - 并列方案按完全确定的字典序择优，同状态结果可复现。
        """
        orders = sorted(self.orders,
                        key=lambda o: (int(o["latest_finish"]), o["id"]))
        chain_cache = {o["id"]: self._dedupe_chains(
            self._chains_for_order(o)) for o in orders}

        machine_busy = self._initial_machine_busy()
        jig_holds: dict[str, list] = {}
        best: dict = {"count": -1, "placed": {}, "order_seq": []}
        self.nodes = 0
        budget_hit = False
        upper_bound = len(orders)  # 最优不可能超过候选单总数

        def canon(placed: dict, seq: list) -> list:
            rows = []
            for oid in seq:
                c = placed[oid]
                fr = c["front"] or {"machine_id": "-", "start": -1}
                rows.append((oid, c["jig_id"], fr["machine_id"], fr["start"],
                             c["back"]["machine_id"], c["back"]["start"],
                             c["back"]["end"]))
            return rows

        def dfs(idx: int, placed: dict, seq: list, included: int):
            nonlocal budget_hit
            self.nodes += 1
            if self.nodes > NODE_BUDGET:
                budget_hit = True
                return
            # 已达到理论上界（全部候选单排齐），不可能再有更优解
            if best["count"] == upper_bound:
                return
            # 分支定界：剩余单全部入选也无法超越当前最优
            if included + (len(orders) - idx) < best["count"]:
                return
            if idx == len(orders):
                if included > best["count"] or (
                        included == best["count"]
                        and canon(placed, seq) < canon(best["placed"],
                                                       best["order_seq"])):
                    best["count"] = included
                    best["placed"] = {k: v for k, v in placed.items()}
                    best["order_seq"] = list(seq)
                return

            order = orders[idx]
            landed, seen_sig = [], set()
            for chain in chain_cache[order["id"]]:
                p = self._place_chain(chain, order, machine_busy, jig_holds)
                if p is None:
                    continue
                fr = p["front"]
                sig = (p["jig_id"],
                       (fr["machine_id"], fr["start"]) if fr else None,
                       (p["back"]["machine_id"], p["back"]["start"]))
                if sig in seen_sig:
                    continue
                seen_sig.add(sig)
                fs = fr["start"] if fr else -1
                fm = fr["machine_id"] if fr else "-"
                landed.append(((fs, p["back"]["start"], p["jig_id"], fm,
                                p["back"]["machine_id"],
                                p["back"]["offset"],
                                fr["offset"] if fr else -1), p))
            landed.sort(key=lambda x: x[0])

            # 先尝试“入选”分支，尽快拿到高基数解以强化剪枝
            for _key, p in landed:
                self._apply(p, order, machine_busy, jig_holds)
                placed[order["id"]] = p
                dfs(idx + 1, placed, seq + [order["id"]], included + 1)
                self._rollback(p, order, machine_busy, jig_holds)
                placed.pop(order["id"], None)
                if budget_hit:
                    return
            # 再尝试“不入选”分支
            dfs(idx + 1, placed, seq, included)

        dfs(0, {}, [], 0)

        unscheduled = []
        for order in orders:
            if order["id"] in best["placed"]:
                continue
            unscheduled.append({
                "order_id": order["id"],
                "sheet_id": order["sheet_id"],
                "reason": self._diagnose(order, chain_cache[order["id"]]),
            })
        return {
            "placed": best["placed"],
            "order_seq": best["order_seq"],
            "unscheduled": unscheduled,
            "nodes": self.nodes,
            "budget_hit": budget_hit,
        }

    def _apply(self, placed: dict, order: dict,
               machine_busy: dict, jig_holds: dict) -> None:
        for face in (placed["front"], placed["back"]):
            if face is None:
                continue
            machine_busy.setdefault(face["machine_id"], []).append(
                (face["start"], face["end"]))
        span_start = (placed["front"]["start"] if placed["front"]
                      else placed["back"]["start"])
        jig_holds.setdefault(placed["jig_id"], []).append(
            (span_start, placed["back"]["end"]))

    def _rollback(self, placed: dict, order: dict,
                  machine_busy: dict, jig_holds: dict) -> None:
        for face in (placed["front"], placed["back"]):
            if face is None:
                continue
            machine_busy[face["machine_id"]].remove(
                (face["start"], face["end"]))
        span_start = (placed["front"]["start"] if placed["front"]
                      else placed["back"]["start"])
        jig_holds[placed["jig_id"]].remove(
            (span_start, placed["back"]["end"]))

    def _diagnose(self, order: dict, chains: list) -> str:
        """未排入原因诊断（取第一道不满足的约束，供调度员排查）。"""
        pid = order["paper_type_id"]
        if not any(pid in m["paper_types"]
                   for m in self.machines.values()
                   if m["id"] not in self.busy_machines):
            return "无可用印机承做该纸型（全部停用或冻结）"
        if not any(pid in j["paper_types"] for j in self.jigs.values()):
            return "无适用夹具"
        if not chains:
            if order["front"]["embossed"]:
                return ("背面无可行定位/等待期内无法在最迟完工前结束"
                        "（含正面实绩定位核验）")
            return "工时与等待期之和超出最迟完工或班次，无可行链"
        return "资源争用：印机/夹具时段已被占用，本代未能排齐剩余工序"
