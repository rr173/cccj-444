# -*- coding: utf-8 -*-
"""原纸批次召回端到端演示（真实 HTTP 服务，进程内起服务）。

完整复现题设主线：
1. 两个供货批次 B1/B2 的空白纸入库为 K1/K2，无序换包合装成 M1/M2
   （顺序无记录，每张只去一处，具体去向只能给出可行上下界）；
2. 从混装包领纸录入印张，一部分在库、一部分随包裹寄出（含签收/未签收）；
3. 值班员对批次 B1 发起召回：在库张位与印张给出 确定/可能/排除 判定，
   每个在库纸包与已出货包裹给出可达的命中张数上下界，并列联系人；
4. 一条补录证据同时把“在库张位”和“已出货印张”两处改判为确定命中，
   而互相矛盾的证据被拒绝、无法改变已知结果；
5. 召回拦截领料、普通出货与纠正页补发；解除召回后恢复办理。

运行：python3 -I demo/run_recall_demo.py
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
    print("\n" + "=" * 76)
    print(title)
    print("=" * 76)


def main():
    global BASE
    server = build_server("127.0.0.1", 0)
    port = server.server_address[1]
    BASE = f"http://127.0.0.1:{port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()

    # ---------- 1. 基础资料：纸型、内容页、两个供货批次 ----------
    step("1. 录入纸型、内容页与供货批次 B1/B2")
    call("POST", "/paper-types", {
        "id": "P1", "width": 8, "height": 6, "allowed_offsets": [-1, 0, 1],
        "min_distance": 2,
        "binding_margin": {"left": 1, "right": 0, "top": 0, "bottom": 0}})
    call("POST", "/pages", {"content_id": "C1", "page_order": 1})
    call("POST", "/paper-batches", {"id": "B1", "paper_type_id": "P1",
                                    "note": "供货批次一"})
    call("POST", "/paper-batches", {"id": "B2", "paper_type_id": "P1",
                                    "note": "供货批次二"})
    print(call("GET", "/paper-batches")[1])

    # ---------- 2. 原纸入库：每包 2 张，包内从取纸端起编号 ----------
    step("2. 原纸入库：K1(B1,2张)、K2(B2,2张)")
    call("POST", "/paper-packs", {"id": "K1", "batch_id": "B1", "size": 2})
    call("POST", "/paper-packs", {"id": "K2", "batch_id": "B2", "size": 2})
    print(call("GET", "/paper-packs")[1])

    # ---------- 3. 无序换包合装：4 张任意分进 M1、M2，张数守恒 ----------
    step("3. 换包（顺序无记录 ordered=false）：K1+K2 -> M1(2)+M2(2)，旧包退役")
    move = call("POST", "/paper-repacks", {
        "inputs": ["K1", "K2"],
        "outputs": [{"id": "M1", "size": 2}, {"id": "M2", "size": 2}],
        "ordered": False})[1]
    print("换包记录:", {k: move[k] for k in ("id", "ordered", "inputs",
                                              "outputs")})
    print("K1 状态:", call("GET", "/paper-packs/K1")[1]["pack"]["status"])

    # ---------- 4. 领纸录入印张：S1 来自 M1、S2 来自 M2，来源张位固定 ----------
    step("4. 从混装包取纸端领纸，录入印张 S1/S2 并双面压印合格")
    for sid, pk, order in (("S1", "M1", 1), ("S2", "M2", 2)):
        call("POST", "/sheets", {
            "id": sid, "content_id": "C1", "page_order": 1,
            "paper_type_id": "P1", "order_no": order,
            "front_dots": [[3, 2], [4, 2]], "back_dots": [[2, 4], [1, 0]],
            "draw": {"pack_id": pk}})
        call("POST", f"/sheets/{sid}/emboss",
             {"front": {"offset": 0}, "back": {"offset": 0}})
    print("S1 来源固定:", call("GET", "/sheets/S1/trace")[1]["paper_origin"])
    print("领纸记录:", call("GET", "/paper-draws")[1])

    # ---------- 5. 寄出：S1 给住户甲并签收；S2 给住户乙，尚未签收 ----------
    step("5. S1 整册寄出并签收，S2 整册寄出但尚未签收")
    for sub, resident in (("SUB_A", "住户甲"), ("SUB_B", "住户乙")):
        call("POST", "/subscriptions", {
            "id": sub, "resident_id": resident, "paper_type_id": "P1",
            "required_pages": [{"content_id": "C1", "page_order": 1}]})
    sh1 = call("POST", "/shipments/fascicle", {
        "subscription_id": "SUB_A", "sheet_ids": ["S1"],
        "idempotency_key": "SHIP1"})[1]
    call("POST", "/receipts", {"shipment_id": sh1["id"]})
    sh2 = call("POST", "/shipments/fascicle", {
        "subscription_id": "SUB_B", "sheet_ids": ["S2"],
        "idempotency_key": "SHIP2"})[1]
    print("已签收:", sh1["id"], " 未签收:", sh2["id"])

    # ---------- 6. 发起批次 B1 召回 ----------
    step("6. 值班员对供货批次 B1 发起召回 RC1")
    call("POST", "/recalls", {"id": "RC1", "batch_id": "B1",
                              "note": "供方通知 B1 不合格"})
    view = call("GET", "/recalls/RC1")[1]
    print("在库纸包命中（无序混装，每槽皆可能命中）:")
    for pk in view["stock_packs"]:
        print("  ", pk["pack_id"], "上下界", pk["hit_bounds"],
              "各张位", [(p["position"], p["hit"]) for p in pk["positions"]])
    print("印张判定:")
    for s in view["sheets"]:
        print("  ", s["sheet_id"], s["hit"], s["status"])
    print("需要联系的已出货包裹:")
    for sh in view["shipments_to_contact"]:
        print("  ", sh["shipment_id"], "收件人", sh["resident_id"],
              "已签收" if sh["received"] else "未签收",
              "涉及印张", [(x["sheet_id"], x["hit"]) for x in sh["sheets"]],
              "命中上下界", sh["traceable_hit_bounds"])

    # ---------- 7. 召回拦截：领料 / 普通出货 / 补发 ----------
    step("7. 未解除召回拦截一切确定或可能命中的纸")
    code, err = call("POST", "/sheets", {
        "id": "S3", "content_id": "C1", "page_order": 1,
        "paper_type_id": "P1", "order_no": 3,
        "front_dots": [[3, 2]], "back_dots": [[2, 4]],
        "draw": {"pack_id": "M1"}}, expect_error=True)
    print("从 M1 再领纸被拦: HTTP", code, "->", err["error"]["code"])
    # 无来源记录的旧印张同样按谨慎原则拦截（无法追溯）
    call("POST", "/sheets", {
        "id": "SH", "content_id": "C1", "page_order": 1,
        "paper_type_id": "P1", "order_no": 9,
        "front_dots": [[3, 2]], "back_dots": [[2, 4]]})
    call("POST", "/sheets/SH/emboss",
         {"front": {"offset": 0}, "back": {"offset": 0}})
    code, err = call("POST", "/shipments/fascicle", {
        "subscription_id": "SUB_A", "sheet_ids": ["SH"]}, expect_error=True)
    print("无来源旧印张普通出货被拦: HTTP", code, "->",
          err["error"]["code"], err["error"]["details"])
    print("待发队列不再把被拦印张列为可用:")
    for item in call("GET", "/queue")[1]["queue"]:
        print("  ", item["subscription_id"],
              [(g.get("sheet_ids") or g["reason"]) for g in item["groups"]])

    # ---------- 8. 补录证据：一条约束链同时改判在库与已出货两处 ----------
    step("8. 补录可靠批号记录：M2 的两个在库张位都属于 B2")
    call("POST", "/paper-evidence",
         {"pack_id": "M2", "position": 1, "batch_id": "B2",
          "note": "找回的换包台账"})
    call("POST", "/paper-evidence",
         {"pack_id": "M2", "position": 2, "batch_id": "B2"})
    view2 = call("GET", "/recalls/RC1")[1]
    print("证据后在库纸包:")
    for pk in view2["stock_packs"]:
        print("  ", pk["pack_id"], "上下界", pk["hit_bounds"],
              "各张位", [(p["position"], p["hit"]) for p in pk["positions"]])
    print("证据后印张判定（S1 与 M1 在库张位同时改判为确定命中）:")
    for s in view2["sheets"]:
        print("  ", s["sheet_id"], s["hit"])
    for sh in view2["shipments_to_contact"]:
        print("  联系人", sh["resident_id"],
              "已签收" if sh["received"] else "未签收",
              [(x["sheet_id"], x["hit"]) for x in sh["sheets"]],
              "上下界", sh["traceable_hit_bounds"])

    # ---------- 9. 矛盾证据拒绝，已知结果不变 ----------
    step("9. 互相矛盾的证据一律拒绝，无法改变已知结果")
    code, err = call("POST", "/paper-evidence", {
        "pack_id": "M2", "position": 1, "batch_id": "B1"}, expect_error=True)
    print("同张位改判其它批次: HTTP", code, "->", err["error"]["code"])
    code, err = call("POST", "/paper-evidence", {
        "pack_id": "K2", "position": 1, "batch_id": "B1"}, expect_error=True)
    print("与入库批次矛盾: HTTP", code, "->", err["error"]["code"])
    code, err = call("POST", "/paper-evidence", {
        "pack_id": "M1", "position": 2, "batch_id": "B2"}, expect_error=True)
    print("超过 B2 实际张数的全局矛盾: HTTP", code, "->", err["error"]["code"])
    print("现有证据仍为:",
          [(e["pack_id"], e["position"], e["batch_id"])
           for e in call("GET", "/paper-evidence")[1]["evidence"]])

    # ---------- 10. 解除召回后恢复办理，历史出货/签收保留 ----------
    step("10. 解除召回 RC1，拦截撤销；历史出货与签收照常保留")
    call("POST", "/recalls/RC1/release", {"note": "供方复核合格"})
    print("召回状态:", call("GET", "/recalls")[1]["recalls"][0]["status"])
    code, body = call("POST", "/sheets", {
        "id": "S4", "content_id": "C1", "page_order": 1,
        "paper_type_id": "P1", "order_no": 4,
        "front_dots": [[3, 2]], "back_dots": [[2, 4]],
        "draw": {"pack_id": "M1"}})
    print("解除后可正常领纸录入 S4: HTTP", code)
    print("历史出货单仍在:",
          [(s["id"], s["received_at"] is not None)
           for s in call("GET", "/shipments")[1]["shipments"]])
    print("\n全部演示完成。")
    server.shutdown()


if __name__ == "__main__":
    main()
