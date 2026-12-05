# -*- coding: utf-8 -*-
"""小栅格样本端到端演示（真实 HTTP 调用，进程内起服务）。

复现两条主线：
A. 同版换页：编辑纠正页次后，只给“仍缺新版且已收旧页”的住户补正确张，
   已发出的补件不能重复占用；
B. 压印冲突：已压印面偏移固定、未压印面独立选偏移，正反面曼哈顿距离
   低于纸型最小值时无可行定位，印张只能报废，不能当半成品发货。

运行：python demo/run_demo.py
"""
import json
import os
import sys
import threading
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.http_app import build_server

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
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def main():
    global BASE
    server = build_server("127.0.0.1", 0)
    port = server.server_address[1]
    BASE = f"http://127.0.0.1:{port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()

    # ---------- 1. 纸型：8x6 栅格，留白 left=1，允许偏移 {-1,0,1} ----------
    step("1. 录入纸型（宽8 高6 装订留白左1 最小曼哈顿距离2）")
    paper = {
        "id": "P1", "name": "8x6标准纸", "width": 8, "height": 6,
        "allowed_offsets": [-1, 0, 1], "min_distance": 2,
        "binding_margin": {"left": 1, "right": 0, "top": 0, "bottom": 0},
    }
    print(call("POST", "/paper-types", paper)[1])

    # ---------- 2. 内容版与页次 ----------
    step("2. 编辑录入内容版 C1 的两页（顺序 1、2）")
    call("POST", "/pages", {"content_id": "C1", "page_order": 1, "title": "第1页"})
    call("POST", "/pages", {"content_id": "C1", "page_order": 2, "title": "第2页"})
    print(call("GET", "/pages")[1])

    # ---------- 3. 正常印张：选可压印定位并双面压印 ----------
    step("3. 印张 S1/S2 录入（含正背面点位、读向、顺序号），枚举可行定位")
    s1 = {
        "id": "S1", "content_id": "C1", "page_order": 1, "paper_type_id": "P1",
        "order_no": 1,
        "front_read_direction": "LTR", "back_read_direction": "LTR",
        "front_dots": [[3, 2], [4, 2]],
        "back_dots": [[2, 4], [1, 0]],
    }
    s2 = dict(s1, id="S2", page_order=2, order_no=2,
              front_dots=[[3, 3], [5, 3]], back_dots=[[2, 1], [4, 5]])
    call("POST", "/sheets", s1)
    call("POST", "/sheets", s2)
    plan1 = call("POST", "/sheets/S1/plan-offsets", {})[1]
    print("S1 全部可行方案（两面偏移可不同）:")
    for sc in plan1["schemes"]:
        print("  ", sc)
    print("S1 是否还能改纸型:", plan1["paper_type_changeable"])

    # 同一夹具两面独立选偏移：front=1, back=-1
    print("\nS1 双面压印（front=1, back=-1），实际偏移此后固定")
    print(call("POST", "/sheets/S1/emboss", {
        "front": {"offset": 1}, "back": {"offset": -1}})[1]["verify"]["offsets"])
    print("S2 双面压印（front=-1, back=1）")
    call("POST", "/sheets/S2/emboss", {
        "front": {"offset": -1}, "back": {"offset": 1}})
    print(call("GET", "/sheets/S1")[1]["front"])

    # ---------- 4. 压印冲突样本 ----------
    step("4. 压印冲突：S3 两面凸点在任何允许定位下曼哈顿距离都 < 2")
    s3 = dict(s1, id="S3", page_order=2, order_no=5,
              front_dots=[[2, 1], [3, 1]], back_dots=[[2, 1], [5, 1]])
    call("POST", "/sheets", s3)
    plan3 = call("POST", "/sheets/S3/plan-offsets", {})[1]
    print("可行方案数量:", len(plan3["schemes"]), "（0 即无定位可压印）")
    code, err = call("POST", "/sheets/S3/emboss",
                     {"front": {"offset": 0}, "back": {"offset": 0}},
                     expect_error=True)
    print("强行压印被拒 HTTP", code, "->", err["error"]["code"])
    for e2 in err["error"]["details"][:3]:
        print("  ", e2["message"])
    print("\n先压一面后再排产：已压印面固定，只枚举另一面")
    # 改用一张不冲突的新印张 S3b 演示“一面已压印、另一面运行时选”
    s3b = dict(s1, id="S3b", page_order=2, order_no=6,
               front_dots=[[3, 3], [5, 3]], back_dots=[[2, 1], [4, 5]])
    call("POST", "/sheets", s3b)
    call("POST", "/sheets/S3b/emboss",
         {"front": {"offset": -1}, "back_offset": 1})
    plan3b = call("POST", "/sheets/S3b/plan-offsets", {})[1]
    print("已压印面:", plan3b["embossed_faces"],
          " 还能改纸型:", plan3b["paper_type_changeable"])
    print("剩余可行方案:", plan3b["schemes"])
    call("POST", "/sheets/S3b/emboss", {"back": {"offset": 1}})
    print("已压印面偏移不得再改:")
    code, err = call("POST", "/sheets/S3b/emboss",
                     {"front": {"offset": 0}}, expect_error=True)
    print("  HTTP", code, "->", err["error"]["code"], err["error"]["message"])
    print("S3 无救，报废（不合格半成品不得入库发货）")
    print(call("POST", "/sheets/S3/scrap", {"reason": "双面凸点排斥，无可行定位"})[1])

    # ---------- 5. 拼册核对 ----------
    step("5. 拼册：S1/S2 同纸型、相邻、同版、各自双面合格 -> 可同册")
    pair = call("POST", "/pair-check", {"sheet_a": "S1", "sheet_b": "S2"})[1]
    for c in pair["checks"]:
        print(f"  [{'OK' if c['ok'] else 'X '}] {c['check']}: {c['detail']}")
    print("S2 与 S3b 顺序号不相邻 -> 不可同册")
    bad_pair = call("POST", "/pair-check", {"sheet_a": "S2", "sheet_b": "S3b"})[1]
    print("  结论 ok =", bad_pair["ok"],
          "（实际横向定位不同不影响配对，偏移不参与比较）")

    # ---------- 6. 订制与待发队列 ----------
    step("6. 住户订制与实时待发队列（队列每次查询重算）")
    sub_r1 = {"id": "SUB_R1", "resident_id": "R1", "paper_type_id": "P1",
              "required_pages": [{"content_id": "C1", "page_order": 1},
                                 {"content_id": "C1", "page_order": 2}]}
    sub_r2 = dict(sub_r1, id="SUB_R2", resident_id="R2")
    sub_r3 = dict(sub_r1, id="SUB_R3", resident_id="R3")
    call("POST", "/subscriptions", sub_r1)
    call("POST", "/subscriptions", sub_r2)
    call("POST", "/subscriptions", sub_r3)
    q = call("GET", "/queue")[1]["queue"]
    for item in q:
        print(f"  {item['subscription_id']} ready={item['ready']} "
              f"groups={[g.get('sheet_ids') or g['reason'] for g in item['groups']]}")

    # ---------- 7. 出货 + 签收 ----------
    step("7. R1 整册出货并签收；已用印张不可再发给 R2")
    ship = call("POST", "/shipments/fascicle", {
        "subscription_id": "SUB_R1", "sheet_ids": ["S1", "S2"]})[1]
    print("出货单:", ship["id"], ship["kind"])
    print(call("POST", "/receipts", {"shipment_id": ship["id"]})[1]["receipts"])
    code, err = call("POST", "/shipments/fascicle", {
        "subscription_id": "SUB_R2", "sheet_ids": ["S1", "S2"]}, expect_error=True)
    print("重用已出货印张被拒 HTTP", code, "->", err["error"]["code"])

    # ---------- 8. 同版换页（补发主线） ----------
    step("8. 编辑纠正 C1 第2页 -> 修订版 rev2，登记纠正")
    call("POST", "/pages", {"content_id": "C1", "page_order": 2,
                            "title": "第2页（勘误）"})
    corr = call("POST", "/corrections", {
        "content_id": "C1", "page_order": 2, "note": "影响读者的点位错误"})[1]
    print(corr)
    print("此时旧版 S2 印张不再满足 R2 的待发要求（版次不符）")
    q2 = [x for x in call("GET", "/queue")[1]["queue"]
          if x["subscription_id"] == "SUB_R2"][0]
    print("  ", [(g["required"], g.get("reason")) for g in q2["groups"]])

    print("\n生产新版正确张 S4（rev2）并压印")
    s4 = dict(s2, id="S4",
              front_dots=[[3, 3], [5, 3]], back_dots=[[2, 1], [4, 5]])
    call("POST", "/sheets", s4)
    call("POST", "/sheets/S4/emboss", {
        "front": {"offset": -1}, "back": {"offset": 1}})

    print("\n补发依据：R1 已收旧页且缺新版 -> 在列；R3 从未收过 -> 不在列")
    basis = call("GET", "/reissues")[1]
    for it in basis["reissues"]:
        print("  ", {k: it[k] for k in ("subscription_id", "old_receipts",
                                        "to_revision", "candidate_sheet_id",
                                        "can_ship")})
    assert {it["subscription_id"] for it in basis["reissues"]} == {"SUB_R1"}

    print("\nR1 补发正确张并签收")
    rship = call("POST", "/shipments/reissue", {
        "subscription_id": "SUB_R1", "content_id": "C1",
        "page_order": 2, "sheet_id": "S4"})[1]
    print("  补件出货单:", rship)
    call("POST", "/receipts", {"shipment_id": rship["id"]})
    print("重复补件被拒（已发出的补件不能重复占用）:")
    s5 = dict(s4, id="S5")
    call("POST", "/sheets", s5)
    call("POST", "/sheets/S5/emboss", {
        "front": {"offset": -1}, "back": {"offset": 1}})
    code, err = call("POST", "/shipments/reissue", {
        "subscription_id": "SUB_R1", "content_id": "C1",
        "page_order": 2, "sheet_id": "S5"}, expect_error=True)
    print("  HTTP", code, "->", err["error"]["code"], err["error"]["message"])
    print("R1 已收新版后补发依据中消失:")
    print("  在列住户:", [it["subscription_id"]
                         for it in call("GET", "/reissues")[1]["reissues"]])

    # ---------- 9. 报废/订制变更触发队列重算，签收明细保留 ----------
    step("9. 报废与订制变更后队列重算；历史签收明细仍保留")
    print("签收明细（含正常册与补件，共 3 条）:")
    for r in call("GET", "/shipments")[1]["shipments"]:
        print("  ", r["id"], r["kind"], r["sheet_ids"], "received=",
              r["received_at"] is not None)
    call("POST", "/sheets/S3b/scrap", {"reason": "演示报废触发队列重算"})
    call("PUT", "/subscriptions/SUB_R3", {"status": "cancelled"})
    q3 = call("GET", "/queue")[1]["queue"]
    print("重算后队列:")
    for item in q3:
        print(f"  {item['subscription_id']} ready={item['ready']} "
              f"groups={[g.get('sheet_ids') or g['reason'] for g in item['groups']]}")
    print("\n全部演示完成。")
    server.shutdown()


if __name__ == "__main__":
    main()
