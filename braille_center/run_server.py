# -*- coding: utf-8 -*-
"""隔离模式（python -I）友好的服务启动器。

`python -I -m app` 在隔离模式下不会把当前目录加入 sys.path，因此提供本
启动器：先把项目根目录加入 sys.path，再走 app 包的标准入口。
用法与 python -m app 完全一致：
    python3 -I run_server.py --host 127.0.0.1 --port 8080 --snapshot state.json
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.http_app import main  # noqa: E402

if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="盲文分册寄送/班次排产 HTTP 后端")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--snapshot", default=None, help="可选 JSON 快照持久化路径")
    args = ap.parse_args()
    main(args.host, args.port, args.snapshot)
