"""Reversible Windows integration for existing Codex Responses providers."""

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from pathlib import Path

from .router import Router
from .server import _upstream, make_server

LINK = "EffortPilot for Codex.lnk"
STATE = "codex.json"


def _parse(raw):
    return tomllib.loads(raw.decode("utf-8-sig"))


def provider(raw):
    config = _parse(raw)
    name = config.get("model_provider")
    providers = config.get("model_providers")
    profile = providers.get(name) if isinstance(providers, dict) and isinstance(name, str) else None
    if (not isinstance(profile, dict) or not isinstance(profile.get("base_url"), str)
            or not profile["base_url"] or profile.get("wire_api", "responses") != "responses"):
        raise ValueError("需要已有的 TOML 自定义 Responses 提供商，未修改配置")
    if profile.get("supports_websockets") or profile.get("query_params"):
        raise ValueError("当前提供商启用了 WebSocket 或查询参数，无法直接接入")
    address = profile["base_url"]
    _upstream(address)
    return name, address


def replace_url(raw, name, expected, target):
    """Patch one scalar. Check the entire TOML for unexpected semantic changes."""
    config = _parse(raw)
    table = config["model_providers"][name]
    if table.get("base_url") != expected:
        raise ValueError("上游地址已改变，拒绝覆盖")
    text = raw.decode("utf-8")
    lines = text.splitlines(keepends=True)
    inside = False
    for index, line in enumerate(lines):
        if line.strip().startswith("["):
            inside = bool(re.fullmatch(
                r"""\s*\[model_providers\.(?:{0}|"{0}"|'{0}')\]\s*(?:#.*)?""".format(re.escape(name)),
                line.strip(),
            ))
        elif inside:
            match = re.match(r"""^(\s*base_url\s*=\s*)(?:"[^"]*"|'[^']*')""", line)
            if match:
                lines[index] = match[1] + json.dumps(target) + line[match.end():]
                break
    update = "".join(lines).encode("utf-8")
    table["base_url"] = target
    if _parse(update) != config:
        raise ValueError("无法安全定位提供商的 base_url，未修改配置")
    return update


def _save(path, content, before=None):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        tmp = Path(temp.name)
        temp.write(content)
    try:
        if before is not None and path.read_bytes() != before:
            raise ValueError("配置已被其他程序更新，请重试")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _healthy(state):
    try:
        with closing(HTTPConnection("127.0.0.1", state["port"], timeout=1)) as client:
            client.request("GET", "/health")
            with client.getresponse() as response:
                return (response.status == 200
                        and json.loads(response.read(2048)).get("instance") == state["instance"])
    except (OSError, HTTPException, ValueError, AttributeError):
        return False


def _startup_link(link, exe, root):
    # A visible, removable per-user Startup shortcut. No service or administrator access.
    script = r"""
$ErrorActionPreference = 'Stop'
$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($env:EP_LINK)
$shortcut.TargetPath = $env:EP_PYTHON
$shortcut.Arguments = '-I -B "' + $env:EP_ENTRY + '"'
$shortcut.WorkingDirectory = $env:EP_DIR
$shortcut.Description = 'EffortPilot for Codex'
$shortcut.Save()
"""
    env = {**os.environ, "EP_LINK": str(link), "EP_PYTHON": str(exe),
           "EP_ENTRY": str(root / "run.py"), "EP_DIR": str(root)}
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle",
                    "Hidden", "-Command", script], check=True, env=env, timeout=20)


def _launch(root, state):
    exe = Path(state["python"])
    process = subprocess.Popen([str(exe), "-I", "-B", str(root / "run.py")],
                               cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, close_fds=True)
    for _ in range(80):
        if _healthy(state):
            return process
        if process.poll() is not None:
            break
        time.sleep(0.1)
    if process.poll() is None:
        process.terminate()
        process.wait(5)
    raise ValueError("本机服务未启动，请检查 Python、模型目录和端口是否可用")


def _read_state(root):
    return json.loads((root / STATE).read_text(encoding="utf-8"))


def run_daemon(root):
    state = _read_state(root)
    try:
        router = Router.from_toml(root / "effortpilot.toml")
    except (ValueError, OSError):
        # A removed catalog or invalid local file must not disconnect the client.
        router = Router()
    with make_server(router, port=state["port"], upstream=state["upstream"],
                     override=True) as server:
        server.instance = state["instance"]
        server.timeout = 2
        while (root / STATE).exists() and _read_state(root)["instance"] == server.instance:
            server.handle_request()


def install(root, link, config, port, pricing=None):
    raw = config.read_bytes()
    name, address = provider(raw)
    local = f"http://127.0.0.1:{port}/v1"
    if not 1024 <= port <= 65535 or address == local:
        raise ValueError("请为本机服务选择其他 1024 到 65535 端口")
    updated = replace_url(raw, name, address, local)
    if (root / STATE).exists() or link.exists():
        raise ValueError("检测到已有安装，请先运行 codex status 或 codex uninstall")
    exe = Path(sys.executable).with_name("pythonw.exe")
    if not exe.exists():
        raise ValueError("请使用带有 pythonw.exe 的 Windows Python")
    root.mkdir(parents=True, exist_ok=True)
    # Backups always stay outside the Git checkout. Each installation has its own backup.
    instance = secrets.token_hex(8)
    backup = root / f"config-{instance}.toml.bak"
    state = dict(instance=instance, port=port, upstream=address, local=local,
                 config=str(config), provider=name, backup=str(backup), python=str(exe))
    settings = ["cache_seconds = 60"]
    if not pricing and (Path.home() / ".cc-switch" / "cc-switch.db").is_file():
        pricing = "ccswitch://2"
    if pricing:
        if "://" not in pricing:
            pricing = str(Path(pricing).expanduser().resolve())
        settings.append("pricing_source = " + json.dumps(pricing, ensure_ascii=False))
    catalog = _parse(raw).get("model_catalog_json")
    if catalog:
        path = config.parent / Path(catalog).expanduser()
        if path.is_file():
            settings.append("catalog = " + json.dumps(str(path), ensure_ascii=False))
    settings_file = root / "effortpilot.toml"
    settings_file.write_text("\n".join(settings) + "\n", encoding="utf-8")
    Router.from_toml(settings_file)
    package = root / "effortpilot"
    package.mkdir(exist_ok=True)
    for item in Path(__file__).parent.iterdir():
        if item.suffix in (".py", ".html"):
            shutil.copyfile(item, package / item.name)
    (root / "run.py").write_text(
        "import sys\nfrom pathlib import Path\nroot = Path(__file__).resolve().parent\n"
        "sys.path.insert(0, str(root))\nfrom effortpilot.codex import run_daemon\nrun_daemon(root)\n",
        encoding="utf-8",
    )
    backup.write_bytes(raw)
    _save(root / STATE, json.dumps(state).encode())
    try:
        _launch(root, state)
        _startup_link(link, exe, root)
        if not link.is_file() or not _healthy(state):
            raise ValueError("登录启动或服务检查失败")
        _save(config, updated, raw)
    except BaseException:
        if config.read_bytes() == updated:
            _save(config, raw, updated)
        link.unlink(missing_ok=True)
        (root / STATE).unlink(missing_ok=True)
        raise
    return state


def uninstall(root, link):
    state = _read_state(root)
    file = Path(state["config"])
    current = file.read_bytes()
    name = state["provider"]
    profiles = _parse(current).get("model_providers", {})
    if any(key != name and isinstance(value, dict) and value.get("base_url") == state["local"]
           for key, value in profiles.items()):
        raise ValueError("其他提供商仍在使用本服务，请先检查对应的 base_url")
    profile = profiles.get(name, {})
    if profile.get("base_url") == state["local"]:
        cleaned = replace_url(current, name, state["local"], state["upstream"])
        backup = Path(state["backup"])
        if backup.is_file() and _parse(backup.read_bytes()) == _parse(cleaned):
            original = backup.read_bytes()
            # Preserve even formatting-only edits that the user made after installation.
            if replace_url(original, name, state["upstream"], state["local"]) == current:
                cleaned = original
        _save(file, cleaned, current)
    link.unlink(missing_ok=True)
    (root / STATE).unlink()
    return state


def manage(args):
    if os.name != "nt":
        raise ValueError("Codex 一键安装当前支持 Windows，其他系统可使用 serve")
    root = Path(os.environ["LOCALAPPDATA"]) / "EffortPilot"
    link = (Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup" / LINK)
    config = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"
    if args.action == "install":
        state = install(root, link, config.resolve(), args.port, args.prices)
        print(f"已接入 Codex，新配置将在客户端重新读取设置后生效。备份位于 {state['backup']}")
    elif not (root / STATE).exists():
        print("尚未安装 Codex 集成")
    elif args.action == "uninstall":
        state = uninstall(root, link)
        print(f"已移除接入与登录启动，其他改动已保留。原始备份位于 {state['backup']}")
    else:
        state = _read_state(root)
        if args.action == "start" and not _healthy(state):
            _launch(root, state)
        config = _parse(Path(state["config"]).read_bytes())
        profile = config.get("model_providers", {}).get(state["provider"], {})
        active = (config.get("model_provider") == state["provider"]
                  and profile.get("base_url") == state["local"])
        print(json.dumps(dict(running=_healthy(state), connected=active, startup=link.is_file(),
                              port=state["port"], backup=state["backup"]), ensure_ascii=False))
