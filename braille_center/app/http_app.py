# -*- coding: utf-8 -*-
"""基于标准库 ThreadingHTTPServer 的 JSON HTTP 后端。"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .service import ApiError, BrailleService
from .storage import Store


class Handler(BaseHTTPRequestHandler):
    server_version = "BrailleCenter/1.0"

    # ---- 工具 ----
    def _send(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            d = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as e:
            raise ApiError(400, "BAD_JSON", f"请求体不是合法 JSON: {e}")
        if not isinstance(d, dict):
            raise ApiError(400, "BAD_JSON", "请求体必须是 JSON 对象")
        return d

    def log_message(self, fmt, *args):  # 静音默认日志
        pass

    # ---- 路由 ----
    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def _dispatch(self, method: str):
        try:
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            svc: BrailleService = self.server.service  # type: ignore
            body = self._body() if method in ("POST", "PUT") else {}
            status, payload = self._route(method, path, body, svc)
            self._send(status, payload)
        except ApiError as e:
            self._send(e.status, e.to_dict())
        except Exception as e:  # 兜底，避免线程内崩溃无响应
            self._send(500, {"error": {"code": "INTERNAL", "message": str(e)}})

    @staticmethod
    def _route(method, path, body, svc: BrailleService):
        p = path.split("/")
        # /health
        if method == "GET" and path == "/health":
            return 200, {"status": "ok"}

        # 纸型
        if path == "/paper-types":
            if method == "POST":
                return 201, svc.create_paper_type(body)
            return 200, {"paper_types": svc.list_paper_types()}

        # 页次录入与纠正登记
        if path == "/pages":
            if method == "POST":
                return 201, svc.intake_page(body)
            return 200, {"pages": svc.list_pages()}
        if method == "POST" and path == "/corrections":
            return 201, svc.register_correction(body)

        # 印张
        if path == "/sheets":
            if method == "POST":
                return 201, svc.intake_sheet(body)
            return 200, {"sheets": svc.list_sheets(body.get("content_id"))}
        if len(p) == 3 and p[1] == "sheets":
            sid = p[2]
            if method == "GET":
                return 200, svc.get_sheet(sid)
        if len(p) == 4 and p[1] == "sheets":
            sid, action = p[2], p[3]
            if method == "POST" and action == "plan-offsets":
                return 200, svc.plan_offsets(sid, body)
            if method == "POST" and action == "verify":
                return 200, svc.verify_sheet(sid, body)
            if method == "POST" and action == "emboss":
                return 200, svc.emboss_face(sid, body)
            if method == "POST" and action == "scrap":
                return 200, svc.scrap_sheet(sid, str(body.get("reason", "")))

        # 拼册核对
        if method == "POST" and path == "/pair-check":
            return 200, svc.check_pair(str(body["sheet_a"]), str(body["sheet_b"]))

        # 订制
        if path == "/subscriptions":
            if method == "POST":
                return 201, svc.create_subscription(body)
            return 200, {"subscriptions": svc.list_subscriptions()}
        if len(p) == 3 and p[1] == "subscriptions" and method == "PUT":
            return 200, svc.update_subscription(p[2], body)

        # 待发队列
        if path == "/queue":
            return 200, {"queue": svc.build_queue(None)}
        if len(p) == 3 and p[1] == "queue":
            return 200, {"queue": svc.build_queue(p[2])}

        # 出货 / 签收
        if method == "POST" and path == "/shipments/fascicle":
            return 201, svc.ship_fascicle(body)
        if method == "POST" and path == "/shipments/reissue":
            return 201, svc.ship_reissue(body)
        if path == "/shipments":
            return 200, {"shipments": svc.list_shipments()}
        if method == "POST" and path == "/receipts":
            return 200, svc.confirm_receipt(body)

        # 补发依据
        if path == "/reissues":
            return 200, svc.reissue_basis(None)
        if len(p) == 3 and p[1] == "reissues":
            return 200, svc.reissue_basis(p[2])

        # ========== 班次排产 / 领工 / 报工域 ==========
        # 可控整数时钟与班次
        if method == "POST" and path == "/clock/advance":
            return 200, svc.advance_clock(body)
        if method == "GET" and path == "/clock":
            return 200, svc.get_clock()
        if method == "POST" and path == "/shift":
            return 200, svc.set_shift(body)

        # 印机 / 夹具
        if path == "/machines":
            if method == "POST":
                return 201, svc.register_machine(body)
            return 200, {"machines": svc.list_machines()}
        if len(p) == 4 and p[1] == "machines" and p[3] == "downtimes":
            if method == "POST":
                return 200, svc.add_downtime(p[2], body)
        if path == "/jigs":
            if method == "POST":
                return 201, svc.register_jig(body)
            return 200, {"jigs": svc.list_jigs()}

        # 生产单与排程
        if path == "/orders":
            if method == "POST":
                return 201, svc.intake_order(body)
            return 200, {"orders": svc.list_orders()}
        if method == "POST" and path == "/schedule/publish":
            return 200, svc.publish_schedule(body)
        if method == "GET" and path == "/schedule":
            return 200, svc.schedule_view()
        if method == "GET" and path == "/occupancy":
            return 200, svc.occupancy_view()
        if method == "GET" and path == "/assignments":
            return 200, svc.list_assignments()
        if len(p) == 4 and p[1] == "assignments":
            aid, action = p[2], p[3]
            if method == "POST" and action == "claim":
                return 200, svc.claim_assignment(aid, body)
            if method == "POST" and action == "report":
                return 200, svc.report_assignment(aid, body)

        # ========== 原纸批次追溯 / 召回域 ==========
        # 供货批次
        if path == "/paper-batches":
            if method == "POST":
                return 201, svc.create_paper_batch(body)
            return 200, {"batches": svc.list_paper_batches()}
        # 纸包入库 / 查看
        if path == "/paper-packs":
            if method == "POST":
                return 201, svc.intake_paper_pack(body)
            return 200, {"packs": svc.list_paper_packs()}
        if len(p) == 3 and p[1] == "paper-packs":
            if method == "GET":
                return 200, svc.get_paper_pack(p[2])
        # 换包
        if path == "/paper-repacks":
            if method == "POST":
                return 201, svc.repack_paper(body)
            return 200, {"moves": svc.list_paper_moves()}
        # 领纸记录
        if path == "/paper-draws":
            return 200, {"draws": svc.list_paper_draws()}
        # 补录证据
        if path == "/paper-evidence":
            if method == "POST":
                return 201, svc.add_paper_evidence(body)
            return 200, {"evidence": svc.list_paper_evidence()}
        # 召回
        if path == "/recalls":
            if method == "POST":
                return 201, svc.start_recall(body)
            return 200, {"recalls": svc.list_recalls()}
        if len(p) == 4 and p[1] == "recalls" and p[3] == "release":
            if method == "POST":
                return 200, svc.release_recall(p[2], body)
        if len(p) == 3 and p[1] == "recalls":
            if method == "GET":
                return 200, svc.recall_view(p[2])
        # 印张追溯视图
        if len(p) == 4 and p[1] == "sheets" and p[3] == "trace":
            if method == "GET":
                return 200, svc.sheet_trace(p[2])

        raise ApiError(404, "NOT_FOUND", f"无此接口: {method} {path}")


def build_server(host: str = "127.0.0.1", port: int = 8080,
                 snapshot_path: str | None = None) -> ThreadingHTTPServer:
    store = Store(snapshot_path)
    server = ThreadingHTTPServer((host, port), Handler)
    server.service = BrailleService(store)  # type: ignore[attr-defined]
    return server


def main(host: str = "127.0.0.1", port: int = 8080,
         snapshot_path: str | None = None) -> None:
    server = build_server(host, port, snapshot_path)
    print(f"盲文寄送服务监听 http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
