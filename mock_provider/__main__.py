"""`python -m mock_provider --port 8099` 启动 ChatTree 测试用 Mock 上游服务。"""

from __future__ import annotations

import argparse

import uvicorn

from .server import create_app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mock_provider",
        description="ChatTree 测试用 OpenAI Chat Completions 模拟上游服务",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8099)
    args = parser.parse_args(argv)
    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
