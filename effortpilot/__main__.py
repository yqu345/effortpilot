"""Command-line entry point for local previews, JSON rewriting and proxying."""

import argparse
import json
import sys
import webbrowser

from . import Router, __version__
from .server import make_server


def _parser():
    parser = argparse.ArgumentParser(prog="effortpilot", description="依据任务难度与模型倍率选择思考强度")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    codex = commands.add_parser("codex", help="一键接入已有的 Windows Codex 自定义提供商")
    codex.add_argument("action", choices=("install", "status", "start", "upgrade", "probe", "uninstall"))
    codex.add_argument("--confirm-cost", action="store_true",
                       help="仅用于 probe，确认最多 6 次可能计费的请求，每次输出上限 96 token")
    codex.add_argument("--port", type=int, default=18765, help="安装端口，默认 18765")
    codex.add_argument("--prices", help="安装时指定倍率表，默认检测本机 CC Switch")
    decide = commands.add_parser("decide", help="预览单个任务的判断")
    decide.add_argument("task", help="任务文本，或用 - 从标准输入读取")
    decide.add_argument("--model", default="demo-model", help="模型名，默认为 demo-model")
    decide.add_argument("--levels", help="本次可用的档位，用英文逗号分隔")
    apply = commands.add_parser("apply", help="从标准输入读取 JSON 请求并输出改写后的 JSON")
    apply.add_argument("--api", choices=("responses", "chat"), required=True)
    serve = commands.add_parser("serve", help="启动本地演示页和可选的 API 代理")
    serve.add_argument("--port", type=int, default=8765, help="本地端口，默认为 8765")
    serve.add_argument("--upstream", help="上游 API 根地址，包含版本路径，例如 https://api.openai.com/v1")
    serve.add_argument("--open", action="store_true", help="在默认浏览器打开演示页")
    for sub in (decide, apply, serve):
        config = sub.add_mutually_exclusive_group()
        config.add_argument("--config", help="TOML 配置路径")
        config.add_argument("--prices", help="本地 JSON 或公开 HTTPS 倍率表地址")
    for sub in (decide, apply):
        sub.add_argument("--multiplier", type=float, help="手动指定本次倍率")
    for sub in (apply, serve):
        sub.add_argument("--override", action="store_true", help="允许覆盖请求已指定的档位")
    return parser


def _read():
    return sys.stdin.buffer.read().decode("utf-8-sig")


def _output(data):
    print(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2))


def main():
    parser = _parser()
    args = parser.parse_args()
    if not sys.stdout.isatty() and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        if args.command == "codex":
            from .codex import manage
            return manage(args)
        router = Router.from_toml(args.config) if args.config else Router(pricing_source=args.prices)
        if args.command == "decide":
            levels = [k.strip() for k in args.levels.split(",")] if args.levels else None
            task = _read() if args.task == "-" else args.task
            _output(router.decide(task, args.model, multiplier=args.multiplier, levels=levels).to_dict())
        elif args.command == "apply":
            result, choice = router.route(json.loads(_read()), args.api, override=args.override,
                                          multiplier=args.multiplier)
            if choice:
                for warning in choice.warnings:
                    print(warning, file=sys.stderr)
            _output(result)
        else:
            with make_server(router, port=args.port, upstream=args.upstream,
                             override=args.override) as server:
                address = f"http://127.0.0.1:{server.server_port}"
                mode = "代理已启用" if args.upstream else "仅预览"
                print(f"EffortPilot  {address}  {mode}，按 Ctrl+C 停止", flush=True)
                if args.open:
                    webbrowser.open(address)
                server.serve_forever()
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RecursionError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    sys.exit(main())
