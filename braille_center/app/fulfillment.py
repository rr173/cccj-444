# -*- coding: utf-8 -*-
"""巡回阅览预约兑现核心（纯函数式引擎，无 HTTP / 存储依赖，可独立单测）。

## 领域模型

- **服务点 points**：整数时钟下的若干站点；点之间允许有向调运路线，
  路线耗时为正整数。两点间最短耗时用 Floyd 求（可经第三点中转）。
- **实物读本 books**：一件普通寄件签收后只能登记成一本，同一种（kind）
  的书彼此等价；起始服务点取原收件人标识。一本书同一时刻只能“在某点”
  或“在某段途中”。
- **馆外借出 loans**：必须使用本站空闲实物，记下未来约定归还刻度 due、
  两个**不同的**备选还书点。due 之前该书一律在馆外，不得视为任何点的
  库存；时钟走到 due、值班员登记实际还到哪个点之前，两个备选都仍可能。
- **阅览预约 appointments**：给出点、未来开始刻度 start 与更晚的结束
  刻度 end（半开区间 [start, end)）。每场占用一种书一本：start 在本站
  领到实物（开席），end 在本站释放，占用期间不得调运或另借。

## 鲁棒可兑现性（本模块的核心）

接预约或新外借时，必须保证**每一种尚可能发生的归还结果组合**都能兑现
全部已承诺场次。归还点揭晓之前作出的调书与开席决定必须在这些结果下
**共用**（信息约束），揭晓后才允许区别处理。调运一经发出不可改点、
提前到达或收回。

搜索在“信念状态”（一组尚未区分的归还场景）上递归：

- 刻度开始先统一应用确定性事件：在途书到站、占用结束的场次释放；
- 若本刻度有到期外借，则按每个外借的两个备选点枚举归还组合，**分叉**
  成各自的信念状态（揭晓之后允许区别处理），递归要求全部成立；
- 否则选择一组**对所有场景相同的**本刻度动作（开席绑定 + 发出调运），
  递归存在一组动作成立即可。动作只枚举“有用且按最短耗时可达”的候选，
  保证题设规模下毫秒级完成且结果可复现。
"""
from __future__ import annotations

from copy import deepcopy
from itertools import product

# 单信念状态下动作组合与递归节点的保护性上限（题设规模远用不到）
MAX_ACTIONS = 4000
MAX_NODES = 200000


class FulfillmentError(Exception):
    def __init__(self, code: str, message: str, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


# ---------------------------------------------------------------------------
# 视图构造与最短路径
# ---------------------------------------------------------------------------
def shortest_durations(routes: dict[tuple[str, str], int],
                       points: list[str]) -> dict[tuple[str, str], int]:
    """Floyd 求点对最短调运耗时；无边即不可达。同点耗时 0。"""
    dist: dict[tuple[str, str], int] = {(p, p): 0 for p in points}
    for (u, v), w in routes.items():
        if (u, v) not in dist or w < dist[(u, v)]:
            dist[(u, v)] = w
    for k in points:
        for i in points:
            for j in points:
                a, b = dist.get((i, k)), dist.get((k, j))
                if a is not None and b is not None:
                    cand = a + b
                    if (i, j) not in dist or cand < dist[(i, j)]:
                        dist[(i, j)] = cand
    return dist


def build_view(state: dict, now: int) -> dict:
    """把落定状态整理成求解视图（函数式：不修改 state）。

    视图中的书：
      {"id","kind","status": idle/reading/loan/in_transit,
       "location": 点（idle/reading/loan 揭晓后）或 None,
       "arrive_tick"/"dest"/"appointment_id"/"loan_id" 等}
    未揭晓外借（due >= now 且未登记归还点）保持 loan 状态、location=None，
    其两个备选点由 loans[*].return_options 表达。
    """
    books = {bid: {**b} for bid, b in state["books"].items()}
    for b in books.values():
        b.setdefault("location", None)
        b.setdefault("dest", None)
        b.setdefault("arrive_tick", None)
        b.setdefault("appointment_id", None)
        b.setdefault("loan_id", None)
    apps = {aid: {**a} for aid, a in state["appointments"].items()}
    loans = {lid: {**ln} for lid, ln in state["loans"].items()}
    return {"clock": now, "books": books, "appointments": apps,
            "loans": loans, "points": list(state["points"])}


def _apply_tick_entry(view: dict, tick: int) -> None:
    """刻度开始的确定性事件：在途到站 + 场次结束释放（原地修改视图）。"""
    for b in view["books"].values():
        if b["status"] == "in_transit" and b["arrive_tick"] == tick:
            b["status"] = "idle"
            b["location"] = b["dest"]
            b["dest"] = None
            b["arrive_tick"] = None
    for a in view["appointments"].values():
        if a.get("book_id") and a["end"] == tick:
            b = view["books"][a["book_id"]]
            # 阅览占用在本站结束并释放为本站空闲实物
            b["status"] = "idle"
            b["location"] = a["point"]
            b["appointment_id"] = None
            a["book_id"] = None
            a["status"] = "released"


def _due_loans(view: dict, tick: int) -> list[dict]:
    return [ln for ln in view["loans"].values()
            if ln["due"] == tick and ln.get("return_point") is None]


def _apply_return(view: dict, loan: dict, point: str) -> None:
    """登记一笔外借实物还到 point（揭晓后的视图内变更）。"""
    b = view["books"][loan["book_id"]]
    b["status"] = "idle"
    b["location"] = point
    b["loan_id"] = None
    loan["return_point"] = point
    loan["status"] = "returned"


# ---------------------------------------------------------------------------
# 信念状态签名（记忆化）与动作枚举
# ---------------------------------------------------------------------------
def _view_signature(view: dict) -> tuple:
    books = tuple(sorted(
        (bid, b["kind"], b["status"], b["location"], b["dest"],
         b["arrive_tick"], b["appointment_id"], b["loan_id"])
        for bid, b in view["books"].items()))
    apps = tuple(sorted(
        (aid, a["kind"], a["point"], a["start"], a["end"],
         a.get("book_id"), a["status"])
        for aid, a in view["appointments"].items()))
    loans = tuple(sorted(
        (lid, ln["book_id"], ln["due"],
         tuple(ln["return_options"]), ln.get("return_point"))
        for lid, ln in view["loans"].items()))
    return books, apps, loans


def _idle_by_point(view: dict) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {p: [] for p in view["points"]}
    for b in view["books"].values():
        if b["status"] == "idle":
            out[b["location"]].append(b)
    return out


def _starting_apps(view: dict, tick: int) -> list[dict]:
    return sorted((a for a in view["appointments"].values()
                   if a["start"] == tick and not a.get("book_id")),
                  key=lambda a: a["id"])


def _useful_dests(b: dict, view: dict, tick: int,
                  dist: dict[tuple[str, str], int]) -> list[str]:
    """空闲书的有用调运目的地候选：存在一种同种场次，书按时赶到才有用。

    只保留从当前点按最短耗时可达、且能在某场 start 前（含恰好）到站的
    目的地；不可达或赶不上任何场次的调运不枚举（发了也不可能帮助兑现）。
    """
    out = []
    for p in view["points"]:
        if p == b["location"]:
            continue
        d = dist.get((b["location"], p))
        if d is None:
            continue
        for a in view["appointments"].values():
            if a["kind"] != b["kind"]:
                continue
            # 已绑定书的场次不再需要候选
            if a.get("book_id"):
                continue
            if tick + d <= a["start"] and a["point"] == p:
                out.append(p)
                break
    return out


def _enum_bindings(starting: list[dict], idle: dict[str, list[dict]]):
    """枚举本刻度开席的全部“场次 -> 本站空闲同种书”双射绑定。

    同点同种类的空闲书等价，按 id 排序后只产生确定的代表性绑定，避免
    等价分支爆炸。任一场无书可绑时返回空（本信念状态无解）。
    """
    if not starting:
        yield {}
        return
    groups: dict[str, list[dict]] = {}
    for a in starting:
        groups.setdefault(a["id"], [])
        cands = [b for b in idle.get(a["point"], []) if b["kind"] == a["kind"]]
        if not cands:
            return
        groups[a["id"]] = sorted(cands, key=lambda b: b["id"])
    keys = list(groups)

    def gen(i, used, acc):
        if i == len(keys):
            yield dict(acc)
            return
        aid = keys[i]
        for b in groups[aid]:
            if b["id"] in used:
                continue
            acc[aid] = b["id"]
            used.add(b["id"])
            yield from gen(i + 1, used, acc)
            used.discard(b["id"])
            del acc[aid]

    yield from gen(0, set(), {})


def _enum_actions(view: dict, tick: int, dist: dict[tuple[str, str], int]):
    """枚举本刻度全部共用动作组合：开席绑定 × 每本剩余空闲书的调运选择。"""
    idle = _idle_by_point(view)
    starting = _starting_apps(view, tick)
    bindings = list(_enum_bindings(starting, idle))
    if not bindings:
        return
    # 每本“未被开席占用”的空闲书：留在原地，或发往一个有用目的地
    free_books = sorted((b for b in view["books"].values()
                        if b["status"] == "idle"), key=lambda b: b["id"])
    choices_per_book: list[list[tuple[str, object]]] = []
    for b in free_books:
        opts: list[tuple[str, object]] = [("stay", None)]
        for dest in _useful_dests(b, view, tick, dist):
            opts.append(("move", dest))
        choices_per_book.append(opts)

    count = 0
    for binding in bindings:
        bound_books = set(binding.values())
        for combo in product(*choices_per_book):
            moves = {}
            for (kind, val), b in zip(combo, free_books):
                if b["id"] in bound_books:
                    continue
                if kind == "move":
                    moves[b["id"]] = val
            count += 1
            if count > MAX_ACTIONS:
                return
            yield {"binding": binding, "moves": moves}


def _apply_action(view: dict, action: dict, tick: int,
                  dist: dict[tuple[str, str], int]) -> None:
    """应用一组本刻度动作（开席 + 发出调运），原地修改视图。"""
    for aid, bid in action["binding"].items():
        a = view["appointments"][aid]
        b = view["books"][bid]
        if b["status"] != "idle" or b["location"] != a["point"]:
            raise FulfillmentError("BOOK_CONFLICT",
                                   f"开席失败：{bid} 不在 {a['point']} 空闲")
        b["status"] = "reading"
        b["appointment_id"] = aid
        b["location"] = a["point"]
        a["book_id"] = bid
        a["status"] = "open"
    for bid, dest in action["moves"].items():
        b = view["books"][bid]
        if b["status"] != "idle":
            raise FulfillmentError("BOOK_CONFLICT",
                                   f"调运失败：{bid} 不是空闲实物")
        d = dist.get((b["location"], dest))
        if d is None:
            raise FulfillmentError("NO_ROUTE",
                                   f"{b['location']} 到 {dest} 无允许路线")
        b["status"] = "in_transit"
        b["dest"] = dest
        b["arrive_tick"] = tick + d
        b["location"] = None


# ---------------------------------------------------------------------------
# 鲁棒可兑现性搜索
# ---------------------------------------------------------------------------
def _necessary_capacity_ok(state: dict) -> bool:
    """信息约束下的必要条件快速剪枝（只剪必然无解的状态，不漏可行解）。

    对每笔尚未揭晓的外借，设其归还刻度为 due、两个备选点为 x/y。考察
    紧接揭晓之后的窗口：在 due 当天或之后开始、且开始时刻早于“从对方
    备选点调运可达的最早时刻”的场次，其用书在揭晓后已无法靠对方点的
    实物补足，因此在两个归还结果下分别必须已经备在 x、y 本站。这两个
    下界之和若超过所有**非该外借**实物的总量，则不存在共用的揭晓前
    决定，立即判负。
    """
    dist = shortest_durations(state["routes"], state["points"])
    total_by_kind: dict[str, int] = {}
    for b in state["books"].values():
        total_by_kind[b["kind"]] = total_by_kind.get(b["kind"], 0) + 1

    # 1) 宽松总量剪枝：任一点同种同时进行的场次不超过全网该种总数
    events: dict[tuple[str, str], list[tuple[int, int]]] = {}
    for a in state["appointments"].values():
        events.setdefault((a["point"], a["kind"]), []).append(
            (a["start"], a["end"]))
    for (point, kind), ivs in events.items():
        ivs.sort()
        for s, _ in ivs:
            if sum(1 for (x, y) in ivs if x <= s < y) > total_by_kind.get(kind, 0):
                return False

    # 2) 信息约束下界剪枝
    for ln in state["loans"].values():
        if ln.get("return_point") is not None:
            continue
        x, y = ln["return_options"]
        kind = ln["kind"]
        # 两个备选点之间的调运耗时：不可达时视为无穷（任何场次都来不及补）
        d_xy = dist.get((x, y))
        d_yx = dist.get((y, x))
        # 备选点 x 在“还到 y”结果下，必须自行备妥的紧窗口场次数
        need_x = _local_must_hold(state, kind, x, ln["due"],
                                  d_yx)
        need_y = _local_must_hold(state, kind, y, ln["due"],
                                  d_xy)
        # 这些书只能来自除该外借实物之外的同种类实物（借出实物揭晓前
        # 不属于任何点，且它本身就是不确定来源，不能预先计入任一点）
        available = total_by_kind.get(kind, 0) - 1
        if need_x + need_y > available:
            return False
    return True


def _local_must_hold(state: dict, kind: str, point: str, due: int,
                     other_to_here: int | None) -> int:
    """揭晓后无法由另一备选点调入补足、必须已在本站的重叠场次数上界。"""
    ivs = [(a["start"], a["end"]) for a in state["appointments"].values()
           if a["kind"] == kind and a["point"] == point and a["start"] >= due]
    if not ivs:
        return 0
    # 从另一备选点最晚必须发出的时刻：due 之后、到站须 <= start；
    # 不可达（other_to_here is None）时所有揭晓后的场次都得自备。
    if other_to_here is None:
        cutoff = None  # 全部场次都无法靠对方补
    else:
        # 对方点在 due 才能用，最早到站 due + other_to_here；
        # start < 该到站时刻的场次无法等对方调入
        cutoff = due + other_to_here
    tight = [(s, e) for (s, e) in ivs if cutoff is None or s < cutoff]
    if not tight:
        return 0
    # 紧窗口内的最大同时重叠数即本站必须同时持有的书量下界
    tight.sort()
    peak = 0
    for s, _ in tight:
        peak = max(peak, sum(1 for (x, y) in tight if x <= s < y))
    return peak


def robust_feasible(state: dict, now: int,
                    horizon: int | None = None) -> bool:
    """当前落定状态下，全部已承诺场次是否在每种归还结果下都能兑现。"""
    if not _necessary_capacity_ok(state):
        return False
    dist = shortest_durations(state["routes"], state["points"])
    if horizon is None:
        ends = [a["end"] for a in state["appointments"].values()]
        dues = [ln["due"] for ln in state["loans"].values()
                if ln.get("return_point") is None]
        horizon = max([now] + ends + dues)
    # 三态记忆：签名 -> True(已证可行)/False(已证不可行)，未登记即未知
    memo: dict[tuple, bool] = {}
    nodes = [0]

    def search(view: dict, tick: int) -> bool:
        nodes[0] += 1
        if nodes[0] > MAX_NODES:
            raise FulfillmentError("SEARCH_LIMIT", "可行解搜索超过保护性上限")

        _apply_tick_entry(view, tick)
        due = _due_loans(view, tick)
        sig = (tick,) + _view_signature(view)
        cached = memo.get(sig)
        if cached is not None:
            return cached

        if tick >= horizon:
            # 越过最后一个相关刻度：入站/释放已处理，所有场次都应已释放
            ok = all(a.get("book_id") is None
                     for a in view["appointments"].values())
            memo[sig] = ok
            return ok
        if due:
            # 信息分叉：每个到期外借在两个备选点上揭晓，所有组合都须成立
            options = [ln["return_options"] for ln in due]
            ok = True
            for combo in product(*options):
                v2 = deepcopy(view)
                for ln, point in zip(due, combo):
                    ln2 = v2["loans"][ln["id"]]
                    _apply_return(v2, ln2, point)
                # 揭晓之后仍在同一刻度：开席/调运可按场景区别处理
                if not search(v2, tick):
                    ok = False
                    break
            memo[sig] = ok
            return ok

        # 没有未揭晓到期外借：选择一组所有场景共用的本刻度动作
        ok = False
        for action in _enum_actions(view, tick, dist):
            v2 = deepcopy(view)
            _apply_action(v2, action, tick, dist)
            if search(v2, tick + 1):
                ok = True
                break
        memo[sig] = ok
        return ok
    return search(build_view(state, now), now)


def scenario_feasible(state: dict, now: int, outcomes: dict[str, str]) -> bool:
    """单场景判定：预先指定每个未揭晓外借的归还点，检查能否兑现。

    用于解释“每个归还结果单独都能排成、合起来却不能承诺”的区别：
    这里没有信息约束（归还点视为事先已知），与 robust_feasible 对照。
    """
    trial = deepcopy(state)
    for lid, point in outcomes.items():
        ln = trial["loans"].get(lid)
        if ln is None:
            raise FulfillmentError("UNKNOWN_LOAN", f"外借 {lid} 不存在")
        if point not in ln["return_options"]:
            raise FulfillmentError("BAD_RETURN_POINT",
                                   f"{point} 不是外借 {lid} 的备选还书点")
        ln["return_point"] = point
        ln["status"] = "returned"
        b = trial["books"][ln["book_id"]]
        b["status"] = "idle"
        b["location"] = point
        b["loan_id"] = None
    # 全部归还点已知后，鲁棒搜索退化为确定性可行判定
    return robust_feasible(trial, now)


def suggest_plan(state: dict, now: int) -> dict:
    """返回一组当前刻度可落定、且未来仍能保住承诺的调运与开席安排。"""
    dist = shortest_durations(state["routes"], state["points"])
    view = build_view(state, now)
    _apply_tick_entry(view, now)
    if _due_loans(view, now):
        raise FulfillmentError("PENDING_RETURNS",
                               "本刻度尚有到期外借未登记归还点，不能安排")
    for action in _enum_actions(view, now, dist):
        origins = {bid: b["location"]
                   for bid, b in view["books"].items()
                   if bid in action["moves"]}
        trial = deepcopy(state)
        v2 = build_view(trial, now)
        _apply_tick_entry(v2, now)
        _apply_action(v2, action, now, dist)
        # 把动作写实到 trial 状态后，验证后续仍鲁棒可行
        _materialize(trial, v2)
        if robust_feasible(trial, now + 1):
            return _plan_payload(action, v2, now, origins)
    raise FulfillmentError("NO_FEASIBLE_PLAN",
                           "找不到能保住全部承诺的本刻度安排")


def validate_plan(state: dict, now: int, action: dict) -> dict:
    """校验值班员提交的安排：开席齐全、无实物冲突、未来仍鲁棒可行。"""
    dist = shortest_durations(state["routes"], state["points"])
    view = build_view(state, now)
    _apply_tick_entry(view, now)
    if _due_loans(view, now):
        raise FulfillmentError("PENDING_RETURNS",
                               "本刻度尚有到期外借未登记归还点，不能落定")
    norm = _normalize_action(action, view, now, dist)
    origins = {bid: b["location"]
               for bid, b in view["books"].items()
               if bid in norm["moves"]}
    trial = deepcopy(state)
    v2 = build_view(trial, now)
    _apply_tick_entry(v2, now)
    _apply_action(v2, norm, now, dist)
    _materialize(trial, v2)
    if not robust_feasible(trial, now + 1):
        raise FulfillmentError("NOT_ROBUST",
                               "该安排无法在全部归还结果下保住未来承诺")
    return _plan_payload(norm, v2, now, origins)


def _normalize_action(action: dict, view: dict, tick: int,
                      dist: dict[tuple[str, str], int]) -> dict:
    """把外部提交的安排归一化为 {binding, moves} 并做硬约束校验。"""
    binding: dict[str, str] = {}
    starting = _starting_apps(view, tick)
    opens = action.get("openings", [])
    if not isinstance(opens, list):
        raise FulfillmentError("BAD_PLAN", "openings 必须是数组")
    start_ids = {a["id"] for a in starting}
    seen_apps, seen_books = set(), set()
    for op in opens:
        aid, bid = str(op.get("appointment_id")), str(op.get("book_id"))
        if aid not in start_ids:
            raise FulfillmentError("OPENING_NOT_DUE",
                                   f"场次 {aid} 不在本刻度开席")
        a = view["appointments"][aid]
        b = view["books"].get(bid)
        if b is None:
            raise FulfillmentError("UNKNOWN_BOOK", f"读本 {bid} 不存在")
        if b["status"] != "idle" or b["location"] != a["point"]:
            raise FulfillmentError("BOOK_CONFLICT",
                                   f"{bid} 不在 {a['point']} 空闲，不能开席")
        if b["kind"] != a["kind"]:
            raise FulfillmentError("KIND_MISMATCH",
                                   f"{bid} 种类与场次 {aid} 不符")
        if aid in seen_apps or bid in seen_books:
            raise FulfillmentError("BOOK_CONFLICT", "安排中存在重复绑定")
        seen_apps.add(aid)
        seen_books.add(bid)
        binding[aid] = bid
    missing = start_ids - seen_apps
    if missing:
        raise FulfillmentError("OPENING_MISSING",
                               "本刻度全部开席必须成立，缺场: "
                               + ",".join(sorted(missing)))
    moves: dict[str, str] = {}
    dispatches = action.get("dispatches", [])
    if not isinstance(dispatches, list):
        raise FulfillmentError("BAD_PLAN", "dispatches 必须是数组")
    for dp in dispatches:
        bid, dest = str(dp.get("book_id")), str(dp.get("dest"))
        b = view["books"].get(bid)
        if b is None:
            raise FulfillmentError("UNKNOWN_BOOK", f"读本 {bid} 不存在")
        if dest not in view["points"]:
            raise FulfillmentError("UNKNOWN_POINT", f"服务点 {dest} 不存在")
        if b["status"] != "idle":
            raise FulfillmentError("BOOK_CONFLICT",
                                   f"{bid} 不是空闲实物，不能调运")
        if bid in seen_books or bid in moves:
            raise FulfillmentError("BOOK_CONFLICT", f"{bid} 被重复安排")
        if (b["location"], dest) not in dist:
            raise FulfillmentError("NO_ROUTE",
                                   f"{b['location']} 到 {dest} 无允许路线")
        seen_books.add(bid)
        moves[bid] = dest
    return {"binding": binding, "moves": moves}


def _materialize(state: dict, view: dict) -> None:
    """把求解视图中的当前实物/场次状态写回落定状态（loans 已在视图内更新）。"""
    for bid, b in view["books"].items():
        state["books"][bid] = deepcopy(b)
    for aid, a in view["appointments"].items():
        state["appointments"][aid] = deepcopy(a)
    for lid, ln in view["loans"].items():
        state["loans"][lid] = deepcopy(ln)


def _plan_payload(action: dict, view: dict, tick: int,
                  origins: dict | None = None) -> dict:
    openings = []
    for aid, bid in sorted(action["binding"].items()):
        a = view["appointments"][aid]
        openings.append({"appointment_id": aid, "book_id": bid,
                         "point": a["point"], "start": a["start"],
                         "end": a["end"]})
    dispatches = []
    for bid, dest in sorted(action["moves"].items()):
        b = view["books"][bid]
        dispatches.append({"book_id": bid,
                           "from": (origins or {}).get(bid),
                           "dest": dest, "arrive_tick": b["arrive_tick"]})
    return {"tick": tick, "openings": openings, "dispatches": dispatches}
