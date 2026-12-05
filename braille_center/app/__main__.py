# -*- coding: utf-8 -*-
"""python -m app [--host H] [--port P] [--snapshot FILE]"""
import argparse

from .http_app import main

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="盲文分册寄送 HTTP 后端")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--snapshot", default=None, help="可选 JSON 快照持久化路径")
    args = ap.parse_args()
    main(args.host, args.port, args.snapshot)
