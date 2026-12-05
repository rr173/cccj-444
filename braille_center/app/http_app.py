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
