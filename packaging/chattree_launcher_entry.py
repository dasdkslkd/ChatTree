from __future__ import annotations

import sys


def main() -> int:
    args = sys.argv[1:]
    # 打包后的 server start 使用同一可执行文件，以 serve 独立启动服务进程。
    if args and args[0] in {"server", "serve"}:
        from backend.server_cli import main as server_main

        return int(server_main(args[1:] if args[0] == "server" else args))

    from client_launcher.__main__ import main as launcher_main

    launcher_main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
