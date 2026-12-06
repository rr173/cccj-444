# -*- coding: utf-8 -*-
"""巡回阅览预约兑现端到端演示（真实 HTTP 服务 + 整数时钟，12 个刻度）。

试点规模：3 个服务点、8 本实物读本、4 笔尚未归还的馆外外借、8 场阅览预约。

演示主线：

1. 基础数据：普通寄件 -> 签收 -> 一件只能登记一本（起始点取原收件人标识）、
   点间有向调运路线（正整数耗时，这里均为 2 个刻度）；
2. **关键现象 A（鲁棒承诺）**：一场预约在“还到 A”和“还到 B”两个结果下
   各自都能单独排成，但归还点揭晓前没有任何共用的调书/开席决定能同时
   覆盖两种结果，因此中心拒绝承诺（NOT_ROBUST）；补一本空闲书后，
   揭晓前先调一本过去即可承诺；
3. **关键现象 B（揭晓后兑现）**：一场已承诺场次，在实物实际归还到点后，
   按建议安排开席、占用、到点释放的完整兑现过程；
4. 时钟纪律：每刻度“入站 -> 释放 -> 归还登记齐全 -> 安排 -> 落定推进”，
   重复归还幂等/冲突拒绝、重送已落定刻度不产生实绩、在途书不是库存；
5. 服务重启后快照续办。

运行：python3 -I demo/run_reservation_demo.py
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = ""

# 8 本读本的初始分布
LAYOUT = {"A": ["BK1", "BK2"], "B": ["BK3", "BK4"],
          "C": ["BK5", "BK6", "BK7", "BK8"]}
# 4 笔尚未归还的外借：读本、约定归还刻度、两个不同备选还书点
LOANS = [("BK1", 3, ["A", "B"]),
         ("BK3", 6, ["B", "C"]),
         ("BK7", 5, ["A", "C"]),
         ("BK8", 7, ["B", "A"])]
# 8 场预约（补入 BK9 后全部可承诺）
APPOINTMENTS = [
    ("C", 2, 5), ("C", 3, 6), ("C", 3, 5),   # 三场重叠，钉住 C 点两本空闲书
    ("A", 4, 5), ("B", 4, 5),                 # 现象 A/B 所在的紧时序两场
    ("A", 2, 3), ("A", 6, 7), ("B", 8, 9),
]


def call(method, path, body=None, expect_error=False):
    data = json.dumps(body or {}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        BASE + path, data=data if method != "GET" else None, method=method,
        headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        payload = json.loads(e.read().decode("utf-8"))
        if not expect_error:
            raise AssertionError(f"{method} {path} 意外失败: {payload}")
        return e.code, payload


def step(title):
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def settle(openings=None, dispatches=None, key=None, expect_error=False):
    body = {"openings": openings or [], "dispatches": dispatches or []}
    if key:
        body["idempotency_key"] = key
    return call("POST", "/rc/tick/settle", body, expect_error)


def clock():
    return call("GET", "/rc/clock")[1]["clock"]


def show_books():
    for b in call("GET", "/rc/books")[1]["books"]:
        print(f"    {b['id']:<5} [{b['kind']}] {b['state_text']}")


def seed_book(bid, point):
    pk = f"PK-{bid}"
    call("POST", "/rc/parcels", {"id": pk, "recipient": point, "kind": "K"})
    call("POST", "/rc/parcels/sign", {"parcel_id": pk})
    call("POST", "/rc/books", {"id": bid, "parcel_id": pk})


def main():
    tmpdir = tempfile.mkdtemp(prefix="rc_demo_")
    snapshot = os.path.join(tmpdir, "state.json")
    port = 8097
    proc = subprocess.Popen(
        [sys.executable, "-I", os.path.join(ROOT, "run_server.py"),
         "--port", str(port), "--snapshot", snapshot],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=ROOT)
    global BASE
    BASE = f"http://127.0.0.1:{port}"
    try:
        for _ in range(50):
            try:
                call("GET", "/health")
                break
            except OSError:
                time.sleep(0.1)

        # ----------------------------------------------------------
        step("1. 服务点与有向调运路线（3 个点，每条路线耗时 2 个刻度）")
        for p in ("A", "B", "C"):
            call("POST", "/rc/points", {"id": p, "name": f"服务点{p}"})
        for u in ("A", "B", "C"):
            for v in ("A", "B", "C"):
                if u != v:
                    call("POST", "/rc/routes",
                         {"from": u, "to": v, "duration": 2})
        print("  已登记路线:")
        for r in call("GET", "/rc/routes")[1]["routes"]:
            print(f"    {r['from']} -> {r['to']} 耗时 {r['duration']}")

        # ----------------------------------------------------------
        step("2. 普通寄件签收后登记实物读本：一件只能登记一本，共 8 本")
        for point, books in LAYOUT.items():
            for bid in books:
                seed_book(bid, point)
        parcels = call("GET", "/rc/parcels")[1]["parcels"]
        print(f"  {len(parcels)} 笔寄件全部签收并登记；原寄件/签收记录仍可查：")
        for p in parcels[:3]:
            print(f"    寄件 {p['id']} 原收件人={p['recipient']} "
                  f"签收刻度={p['signed_at']} 登记读本={p['book_id']}")
        print("    …")
        code, err = call("POST", "/rc/books",
                         {"id": "BK_DUP", "parcel_id": "PK-BK1"},
                         expect_error=True)
        print(f"  同一寄件再登记一本被拒: {code} {err['error']['code']}")
        show_books()

        # ----------------------------------------------------------
        step("3. 录入 4 笔尚未归还的馆外外借（未来刻度 + 两个不同备选点）")
        loan_ids = []
        for bid, due, opts in LOANS:
            _, ln = call("POST", "/rc/loans",
                         {"book_id": bid, "due": due, "return_options": opts})
            loan_ids.append(ln["id"])
            print(f"    {ln['id']}: {bid} 借出，刻度 {due} 到期，"
                  f"备选还书点 {opts}")
        print("  外借后这些书不再出现在任何点的库存中：")
        show_books()

        # ----------------------------------------------------------
        step("4. 关键现象 A：单场景都能排成、归还点未知时不能承诺")
        # 先录入三场重叠的 C 点预约，把 C 点仅有的两本空闲书钉在本地
        for i, (p, s, e) in enumerate(APPOINTMENTS[:3]):
            call("POST", "/rc/appointments",
                 {"point": p, "kind": "K", "start": s, "end": e,
                  "idempotency_key": f"c{i}"})
        # A 点紧时序场次可承诺（BK2 留 A）
        call("POST", "/rc/appointments",
             {"point": "A", "kind": "K", "start": 4, "end": 5,
              "idempotency_key": "ap-A4"})
        print("  预约 A[4,5) 已接办")
        # B 点同时刻场次：信息约束下不可承诺
        code, err = call("POST", "/rc/appointments",
                         {"point": "B", "kind": "K", "start": 4, "end": 5},
                         expect_error=True)
        print(f"  再约 B[4,5) 被拒绝: {code} {err['error']['code']}")
        print("  只读单场景对照（归还点视为事先已知）：")
        ln1 = loan_ids[0]
        for point in ("A", "B"):
            r = call("POST", "/rc/scenario-check",
                     {"outcomes": {ln1: point}})[1]
            print(f"    若 {ln1} 还到 {point}，全部场次可排成 = {r['feasible']}")
        apps = call("GET", "/rc/appointments")[1]["appointments"]
        print(f"  被拒后已承诺场次仍为 {len(apps)} 场，实物状态原样维持")

        # 补一本空闲书 BK9（新寄件签收登记到 A）
        seed_book("BK9", "A")
        _, ap_b = call("POST", "/rc/appointments",
                       {"point": "B", "kind": "K", "start": 4, "end": 5,
                        "idempotency_key": "ap-B4"})
        print(f"  补入 BK9 后同样的 B[4,5) 可以承诺: {ap_b['id']}"
              "（揭晓前先把一本空闲书调往 B）")

        # ----------------------------------------------------------
        step("5. 录入其余预约，凑满 8 场，全部通过鲁棒可兑现校验")
        for i, (p, s, e) in enumerate(APPOINTMENTS[5:]):
            call("POST", "/rc/appointments",
                 {"point": p, "kind": "K", "start": s, "end": e,
                  "idempotency_key": f"more-{i}"})
        apps = call("GET", "/rc/appointments")[1]["appointments"]
        print(f"  当前共 {len(apps)} 场已承诺预约：")
        for a in apps:
            print(f"    {a['id']}: {a['point']} 点 [{a['start']},{a['end']})"
                  f"  {a['fulfillment']}")
        assert len(apps) == 8

        # ----------------------------------------------------------
        step("6. 逐格推进 12 个刻度：调书、归还揭晓、开席、释放")
        loans_by_due = {}
        for ln in call("GET", "/rc/loans")[1]["loans"]:
            loans_by_due.setdefault(ln["due"], []).append(ln)

        for t in range(12):
            assert clock() == t
            # 6.1 先登记本刻度到期归还（这里统一登记到第一备选点）
            for ln in loans_by_due.get(t, []):
                code, blocked = call("GET", "/rc/plan", expect_error=True)
                assert blocked["error"]["code"] == "PENDING_RETURNS"
                call("POST", "/rc/returns",
                     {"loan_id": ln["id"],
                      "return_point": ln["return_options"][0]})
                # 重复登记同笔归还：幂等
                call("POST", "/rc/returns",
                     {"loan_id": ln["id"],
                      "return_point": ln["return_options"][0]})
                # 改登记到另一备选点：冲突拒绝
                code, err = call(
                    "POST", "/rc/returns",
                    {"loan_id": ln["id"],
                     "return_point": ln["return_options"][1]},
                    expect_error=True)
                assert err["error"]["code"] == "RETURN_CONFLICT"
                print(f"  tick {t}: 登记 {ln['id']} 实物还到 "
                      f"{ln['return_options'][0]}（重复幂等/改点冲突已验证）")
            # 6.2 查询一组能保住承诺的本刻度安排并落定
            plan = call("GET", "/rc/plan")[1]
            if plan["dispatches"]:
                for d in plan["dispatches"]:
                    print(f"  tick {t}: 调运 {d['book_id']} "
                          f"{d['from']}->{d['dest']}，刻度 {d['arrive_tick']} 到站")
            if plan["openings"]:
                for o in plan["openings"]:
                    print(f"  tick {t}: 开席 {o['appointment_id']} "
                          f"领用 {o['book_id']} @ {o['point']}")
            settle(openings=plan["openings"],
                   dispatches=plan["dispatches"], key=f"settle-{t}")
        print(f"  12 个刻度落定完毕，时钟 = {clock()}")

        # ----------------------------------------------------------
        step("7. 兑现情况与每本读本在手状态核查")
        apps = call("GET", "/rc/appointments")[1]["appointments"]
        fulfilled = [a for a in apps if a["fulfillment"] == "fulfilled"]
        print(f"  8 场预约全部兑现：{len(fulfilled)}/8")
        for a in apps:
            print(f"    {a['id']}: {a['point']} [{a['start']},{a['end']})"
                  f" -> {a['fulfillment']}")
        show_books()
        # 重放已落定刻度操作：同幂等键回放，不再次推进时钟
        before = clock()
        replay = call("POST", "/rc/tick/settle",
                      {"openings": [], "dispatches": [],
                       "idempotency_key": "settle-0"})[1]
        after = clock()
        print(f"  重放 tick 0 的已落定操作返回首次记录（刻度 {replay['tick']}），"
              f"时钟保持 {after} 未重复推进")
        assert after == before

        # ----------------------------------------------------------
        step("8. 重启服务：快照续办，时钟/实物/承诺/归还记录全部保留")
        proc.terminate()
        proc.wait(timeout=5)
        proc = subprocess.Popen(
            [sys.executable, "-I", os.path.join(ROOT, "run_server.py"),
             "--port", str(port), "--snapshot", snapshot],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=ROOT)
        for _ in range(50):
            try:
                call("GET", "/health")
                break
            except OSError:
                time.sleep(0.1)
        state = call("GET", "/rc/state")[1]
        print(f"  重启后时钟={state['clock']}，读本 {len(state['books'])} 本，"
              f"外借 {len(state['loans'])} 笔，预约 {len(state['appointments'])} 场，"
              f"已落定刻度 {state['settled_ticks']}")
        for b in state["books"][:5]:
            print(f"    {b['id']}: {b['state_text']}")
        settle()
        print(f"  重启后仍可落定新刻度，时钟 = {clock()}")

        print("\n演示完成：鲁棒承诺、揭晓后兑现、时钟纪律与快照续办均符合预期。")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    main()
