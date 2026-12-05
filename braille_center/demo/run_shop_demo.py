# -*- coding: utf-8 -*-
"""班次排产 / 领工 / 报工端到端演示（真实 HTTP 服务 + 可控整数时钟）。

一个 24 刻度班次、三台印机、三个夹具、六张纸（两种纸型），演示：

A. 印机临时停用后，剩余工序改排到别的印机并最终完工（换机完成）；
B. 夹具在背面实绩确认前始终独占：排程期的“排不进”与领工时的
   JIG_OCCUPIED 拒绝（另一张因夹具仍占用而不能开工）；
C. 重排后两种旧安排的不同处理：已领工身份保留、可按原指令回报；
   未领工旧安排立即失效，领工/回报均被拒；
D. 服务重启后，时钟、班次、已领工身份与夹具占用仍能继续使用（快照持久化）。

运行：python3 -I demo/run_shop_demo.py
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
    print("\n" + "=" * 76)
    print(title)
    print("=" * 76)


def tick(t):
    # 时钟只能向前走：目标时刻不晚于当前时刻时保持不动
    cur = call("GET", "/clock")[1]["clock"]
    if t <= cur:
        return
    r = call("POST", "/clock/advance", {"tick": t})[1]
    print(f"  时钟推进到 {r['clock']}")


def find(view, order_id, face, status=None):
    for a in view["assignments"]:
        if a["order_id"] == order_id and a["face"] == face:
            if status is None or a["status"] == status:
                return a
    raise AssertionError(f"找不到 {order_id}/{face} status={status}")


def print_schedule(view):
    print(f"  代次 {view['schedule']['generation']}，"
          f"未排入 {len(view['schedule']['unscheduled'])} 张：")
    for a in sorted(view["assignments"], key=lambda x: (x["start"], x["id"])):
        print(f"    {a['id']:>10}  {a['order_id']} {a['face']:<5} "
              f"机={a['machine_id']} 夹具={a['jig_id']} 偏移={a['offset']} "
              f"[{a['start']:>2},{a['end']:>2}) 状态={a['status']}")
    for u in view["schedule"]["unscheduled"]:
        print(f"    未排入 {u['order_id']}（{u['sheet_id']}）：{u['reason']}")


def start_server(port, snapshot):
    proc = subprocess.Popen(
        [sys.executable, "-I", os.path.join(ROOT, "run_server.py"),
         "--host", "127.0.0.1", "--port", str(port),
         "--snapshot", snapshot],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            call("GET", "/health")
            return proc
        except OSError:
            time.sleep(0.15)
    proc.kill()
    raise RuntimeError("服务启动超时")


def main():
    global BASE
    port = int(os.environ.get("DEMO_PORT", "8099"))
    BASE = f"http://127.0.0.1:{port}"
    snapshot = os.path.join(tempfile.mkdtemp(prefix="braille_shop_"),
                            "shop_state.json")

    # ================= 第一次进程：建数据并跑到一半 =================
    proc = start_server(port, snapshot)
    try:
        step("1. 车间录入：24 刻度班次 / 3 台印机 / 3 个夹具 / 2 种纸型 / 6 张纸")
        call("POST", "/paper-types", {
            "id": "P1", "name": "标准纸", "width": 10, "height": 8,
            "allowed_offsets": [-1, 0, 1], "min_distance": 1,
            "binding_margin": {"left": 0, "right": 0, "top": 0, "bottom": 0}})
        call("POST", "/paper-types", {
            "id": "P2", "name": "特型纸", "width": 10, "height": 8,
            "allowed_offsets": [0], "min_distance": 1,
            "binding_margin": {"left": 0, "right": 0, "top": 0, "bottom": 0}})
        call("POST", "/pages", {"content_id": "C1", "page_order": 1})
        call("POST", "/pages", {"content_id": "C2", "page_order": 1})
        # P1 印张 S1..S4；P2 印张 S5、S6
        for i in range(1, 5):
            call("POST", "/sheets", {
                "id": f"S{i}", "content_id": "C1", "page_order": 1,
                "paper_type_id": "P1", "order_no": i,
                "front_dots": [[2, 2]], "back_dots": [[7, 5]]})
        for i in (5, 6):
            call("POST", "/sheets", {
                "id": f"S{i}", "content_id": "C2", "page_order": 1,
                "paper_type_id": "P2", "order_no": i,
                "front_dots": [[3, 3]], "back_dots": [[6, 4]]})
        # M1/M2 承做两种纸型、全偏移；M3 只做 P1、只支持偏移 0
        call("POST", "/machines", {"id": "M1", "paper_types": ["P1", "P2"],
                                   "offsets": [-1, 0, 1], "downtimes": []})
        call("POST", "/machines", {"id": "M2", "paper_types": ["P1", "P2"],
                                   "offsets": [-1, 0, 1], "downtimes": []})
        call("POST", "/machines", {"id": "M3", "paper_types": ["P1"],
                                   "offsets": [0], "downtimes": []})
        # J1/J2 只夹 P1；J3 是唯一能夹 P2 的夹具
        call("POST", "/jigs", {"id": "J1", "paper_types": ["P1"]})
        call("POST", "/jigs", {"id": "J2", "paper_types": ["P1"]})
        call("POST", "/jigs", {"id": "J3", "paper_types": ["P1", "P2"]})
        call("POST", "/shift", {"id": "SH1", "start": 0, "end": 24})

        step("2. 登记 6 张生产单（P2 两张都要用唯一夹具 J3，初始只能排进一张）")
        call("POST", "/orders", {"id": "O1", "sheet_id": "S1",
                                 "earliest_start": 0, "latest_finish": 24,
                                 "front_duration": 1, "back_duration": 1,
                                 "min_wait": 1})
        call("POST", "/orders", {"id": "O2", "sheet_id": "S2",
                                 "earliest_start": 0, "latest_finish": 24,
                                 "front_duration": 1, "back_duration": 1,
                                 "min_wait": 1})
        for oid, sid in (("O3", "S3"), ("O4", "S4")):
            call("POST", "/orders", {"id": oid, "sheet_id": sid,
                                     "earliest_start": 0, "latest_finish": 24,
                                     "front_duration": 1, "back_duration": 1,
                                     "min_wait": 1})
        for oid, sid in (("O5", "S5"), ("O6", "S6")):
            call("POST", "/orders", {"id": oid, "sheet_id": sid,
                                     "earliest_start": 0, "latest_finish": 24,
                                     "front_duration": 2, "back_duration": 2,
                                     "min_wait": 1})

        step("3. 发布代次 1 排程（6 张全部排齐；P2 两张共用唯一夹具 J3 先后衔接）")
        view = call("POST", "/schedule/publish", {})[1]
        print_schedule(view)
        assert view["schedule"]["unscheduled"] == []
        j3_orders = sorted({a["order_id"] for a in view["assignments"]
                            if a["jig_id"] == "J3" and a["order_id"] in ("O5", "O6")})
        assert j3_orders == ["O5", "O6"], "P2 两单都只能用 J3"
        gen1_o3_front = find(view, "O3", "front")  # 留作后面验证旧安排失效

        step("4. O1 正面领工并回报：印机释放，夹具继续留住等背面")
        o1f = find(view, "O1", "front")
        tick(o1f["start"])
        print(" ", call("POST", f"/assignments/{o1f['id']}/claim", {})[1])
        tick(o1f["end"])
        call("POST", f"/assignments/{o1f['id']}/report", {})
        occ = call("GET", "/occupancy")[1]
        print("  回报后实时占用：")
        for m in occ["machines"]:
            print(f"    印机 {m['machine_id']} occupied={m['occupied']}")
        for j in occ["jigs"]:
            print(f"    夹具 {j['jig_id']} occupied={j['occupied']} "
                  f"held_by={j['held_by'] and j['held_by']['order_id']}")
        o1_jig = o1f["jig_id"]
        assert next(j for j in occ["jigs"] if j["jig_id"] == o1_jig)["occupied"]

        step("5. 验证（二）：夹具仍占用，另一张同夹具的纸按时领工也不能开工")
        view = call("GET", "/schedule")[1]
        gen1_o3_front = find(view, "O3", "front")  # 留作后面验证旧安排失效
        # 找到排在 O1 之后、同样使用 J1 的最早正面作业
        victim = next(a for a in sorted(view["assignments"],
                                        key=lambda x: x["start"])
                      if a["face"] == "front" and a["jig_id"] == o1_jig
                      and a["order_id"] != "O1")
        tick(victim["start"])
        code, err = call("POST", f"/assignments/{victim['id']}/claim",
                         {}, expect_error=True)
        print(f"  {victim['order_id']} 正面按排定时刻 {victim['start']} "
              f"领工 -> HTTP {code} {err['error']['code']}")
        print(f"  原因：{err['error']['message']}")
        assert err["error"]["code"] == "JIG_OCCUPIED"
        print(f"  （O1 正面已压、背面未结，夹具 {o1_jig} "
              "在背面实绩确认前不外借）")

        step("6. 调度员登记 O1 背面原承做印机的停机区间，未领工安排立即失效")
        o1b_old = find(view, "O1", "back")
        down_machine = o1b_old["machine_id"]
        # 停机覆盖班次剩余全部时间 -> 该印机本代无法再承接，剩余工序只能换机
        r = call("POST", f"/machines/{down_machine}/downtimes",
                 {"start": o1b_old["start"], "end": 24})[1]
        print(f"  停机：{down_machine} {r['machine']['downtimes']}")
        print(f"  立即失效的未领工安排 {len(r['invalidated_assignments'])} 个："
              f"{r['invalidated_assignments']}")
        assert o1b_old["id"] in r["invalidated_assignments"]

        step("7. 重新发布（代次 2）：O1 背面换机换定位，剩余工序排给别的印机")
        view2 = call("POST", "/schedule/publish", {})[1]
        print_schedule(view2)
        o1b_new = find(view2, "O1", "back")
        print(f"\n  O1 背面：{o1b_old['machine_id']}(偏移{o1b_old['offset']}) "
              f"-> {o1b_new['machine_id']}(偏移{o1b_new['offset']})")
        assert o1b_new["machine_id"] != down_machine

        step("8. O1 在新印机上领背面工并回报：整张纸换机完成，夹具释放")
        if call("GET", "/clock")[1]["clock"] < o1b_new["start"]:
            tick(o1b_new["start"])
        call("POST", f"/assignments/{o1b_new['id']}/claim", {})
        tick(o1b_new["end"])
        r = call("POST", f"/assignments/{o1b_new['id']}/report", {})[1]
        print(f"  O1 完工：order_status={r['order_status']} "
              f"sheet_status={r['sheet_status']}")
        assert r["order_status"] == "done"
        sheet = call("GET", "/sheets/S1")[1]
        print(f"  两面实绩定位：正面={sheet['front']['actual_offset']} "
              f"背面={sheet['back']['actual_offset']}（不同印机、不同定位）")
        occ = call("GET", "/occupancy")[1]
        assert not next(j for j in occ["jigs"] if j["jig_id"] == o1b_new["jig_id"])["occupied"]

        step("9. O2 正面领工后暂不回报（到预计结束也不报）：印机进入冻结")
        # 上一步结束后旧窗口可能已过，按当前时刻重新发布拿有效安排
        view2 = call("POST", "/schedule/publish", {})[1]
        o2f = find(view2, "O2", "front")
        tick(o2f["start"])
        call("POST", f"/assignments/{o2f['id']}/claim", {})
        tick(o2f["end"])  # 到预计结束而未报工：印机和夹具仍实际占用
        occ = call("GET", "/occupancy")[1]
        assert next(m for m in occ["machines"]
                    if m["machine_id"] == o2f["machine_id"])["occupied"]

        step("10. 再发布（代次 3）：在途印机不接新活；重排后旧安排两种处理")
        view3 = call("POST", "/schedule/publish", {})[1]
        print_schedule(view3)
        gen3_machines = {a["machine_id"] for a in view3["assignments"]}
        assert o2f["machine_id"] not in gen3_machines, "在途印机不应接到新工作"
        assert all(a["order_id"] != "O2" for a in view3["assignments"])
        print("  10a. 未领工的旧安排（代次1）领工/回报均被拒：")
        code, err = call("POST", f"/assignments/{gen1_o3_front['id']}/claim",
                         {}, expect_error=True)
        print(f"    旧安排 claim -> HTTP {code} {err['error']['code']}")
        code, err = call("POST", f"/assignments/{gen1_o3_front['id']}/report",
                         {}, expect_error=True)
        print(f"    旧安排 report -> HTTP {code} {err['error']['code']}")
        assert err["error"]["code"] == "ASSIGNMENT_INVALID"
        print("  10b. 已领工的旧身份（O2 正面，旧代次）保留，按原指令回报成功：")
        r = call("POST", f"/assignments/{o2f['id']}/report", {})[1]
        print(f"    {o2f['id']} -> status={r['assignment']['status']}，"
              f"单状态={r['order_status']}")
        assert r["assignment"]["generation"] == o2f["generation"]
        assert r["idempotent"] is False
        print("  10c. 重复回报同一事实只生效一次（幂等）：")
        r = call("POST", f"/assignments/{o2f['id']}/report", {})[1]
        print(f"    再次回报 -> idempotent={r['idempotent']}")
        assert r["idempotent"] is True

        step("11. O3/O4 接续排产，演示冲突回报被拒、原指令仍有效")
        for oid in ("O3", "O4"):
            # 每张纸先按当前时刻重新发布，避免拿到已经过期的旧窗口
            viewx = call("POST", "/schedule/publish", {})[1]
            for face in ("front", "back"):
                a = find(viewx, oid, face)
                if call("GET", "/clock")[1]["clock"] < a["start"]:
                    tick(a["start"])
                call("POST", f"/assignments/{a['id']}/claim", {})
                tick(a["end"])
                if oid == "O4" and face == "front":
                    code, err = call(
                        "POST", f"/assignments/{a['id']}/report",
                        {"offset": a["offset"] + 99}, expect_error=True)
                    print(f"  O4 正面冲突回报 -> HTTP {code} "
                          f"{err['error']['code']}：{err['error']['message']}")
                    assert err["error"]["code"] == "CONFLICT_REPORT"
                call("POST", f"/assignments/{a['id']}/report", {})
        orders = {o["id"]: o for o in call("GET", "/orders")[1]["orders"]}
        assert orders["O3"]["status"] == "done"
        assert orders["O4"]["status"] == "done"
        print("  O3、O4 全部两面完工（冲突回报被拒后原指令回报正常生效）")

        step("12. 生产单印张两面完工前不能出货（原有寄送链路继续生效）")
        call("POST", "/subscriptions", {
            "id": "SUB1", "resident_id": "R1", "paper_type_id": "P1",
            "required_pages": [{"content_id": "C1", "page_order": 1}]})
        # S2 的生产单 O2 背面尚未做 -> 不能出货
        code, err = call("POST", "/shipments/fascicle",
                         {"subscription_id": "SUB1", "sheet_ids": ["S2"]},
                         expect_error=True)
        print(f"  S2 尚未两面完工 -> HTTP {code} {err['error']['code']}")
        assert err["error"]["code"] == "PRODUCTION_NOT_FINISHED"

        step("13. 重启前留一个已领工未回报的作业（O2 背面），随后关停进程")
        view5 = call("POST", "/schedule/publish", {})[1]
        o2b = find(view5, "O2", "back")
        tick(o2b["start"])
        call("POST", f"/assignments/{o2b['id']}/claim", {})
        print(f"  待续身份 {o2b['id']}（代次 {o2b['generation']}，"
              f"预计结束 {o2b['end']}）；时钟={call('GET', '/clock')[1]['clock']}")
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    # ================= 第二次进程：同一快照重启 =================
    step("14. 服务重启：时钟、班次、已领工身份与夹具占用必须原样恢复")
    proc2 = start_server(port, snapshot)
    try:
        clock = call("GET", "/clock")[1]
        print("  恢复时钟/班次：", clock)
        assert clock["clock"] == o2b["start"] and clock["shift"]["end"] == 24
        occ = call("GET", "/occupancy")[1]
        held = [(j["jig_id"], j["held_by"]["order_id"]) for j in occ["jigs"]
                if j["occupied"]]
        print("  恢复后的夹具占用：", held)
        assert (o2b["jig_id"], "O2") in held
        machine_occ = [m["machine_id"] for m in occ["machines"] if m["occupied"]]
        print("  恢复后的印机占用：", machine_occ)
        assert o2b["machine_id"] in machine_occ
        kept = call("GET", "/assignments")[1]["assignments"]
        alive = next(a for a in kept if a["id"] == o2b["id"])
        print(f"  领工身份恢复：{alive['id']} status={alive['status']} "
              f"claimed_tick={alive['claimed_tick']}")
        assert alive["status"] == "claimed"

        step("15. 重启后凭原身份继续回报，O2 完工、夹具释放")
        tick(o2b["end"])
        r = call("POST", f"/assignments/{o2b['id']}/report", {})[1]
        print(f"  回报结果：status={r['assignment']['status']} "
              f"order={r['order_status']} sheet={r['sheet_status']}")
        assert r["order_status"] == "done"
        occ = call("GET", "/occupancy")[1]
        assert not any(j["occupied"] for j in occ["jigs"]
                       if j["held_by"] and j["held_by"]["order_id"] == "O2")

        step("16. 夹具占用闭环：O5 在途时 O6 重排落选；O5 完工释放 J3 后 O6 排进")
        view = call("POST", "/schedule/publish", {})[1]
        o5f = find(view, "O5", "front")
        tick(o5f["start"])
        call("POST", f"/assignments/{o5f['id']}/claim", {})
        tick(o5f["end"])
        call("POST", f"/assignments/{o5f['id']}/report", {})
        # O5 背面领工后不回报：J3 被在途作业持续实际占用
        view = call("POST", "/schedule/publish", {})[1]
        o5b = find(view, "O5", "back")
        tick(o5b["start"])
        call("POST", f"/assignments/{o5b['id']}/claim", {})
        blocked = call("POST", "/schedule/publish", {})[1]
        print("  O5 背面在途（J3 实际占用）时重排：")
        print_schedule(blocked)
        unsched = {u["order_id"]: u["reason"]
                   for u in blocked["schedule"]["unscheduled"]}
        assert "O6" in unsched
        print(f"  O6 落选原因：{unsched['O6']}")
        # O5 回报完工，J3 释放
        tick(o5b["end"])
        call("POST", f"/assignments/{o5b['id']}/report", {})
        view = call("POST", "/schedule/publish", {})[1]
        print_schedule(view)
        o6f = next((a for a in view["assignments"] if a["order_id"] == "O6"),
                   None)
        assert o6f is not None, "J3 释放后 O6 应能排入"
        print(f"  O6 获得安排：{o6f['id']} 夹具={o6f['jig_id']} "
              f"[{o6f['start']},{o6f['end']})")
        for face in ("front", "back"):
            a = find(view, "O6", face)
            if call("GET", "/clock")[1]["clock"] < a["start"]:
                tick(a["start"])
            call("POST", f"/assignments/{a['id']}/claim", {})
            tick(a["end"])
            call("POST", f"/assignments/{a['id']}/report", {})
        orders = {o["id"]: o for o in call("GET", "/orders")[1]["orders"]}
        assert all(o["status"] == "done" for o in orders.values())
        print("  O6 两面完工；班次内 6 张纸全部按期做完。")
        print("\n全部演示完成。")
    finally:
        proc2.terminate()
        proc2.wait(timeout=10)


if __name__ == "__main__":
    main()
