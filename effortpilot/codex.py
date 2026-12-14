"""Reversible Windows integration for existing Codex Responses providers."""

import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from pathlib import Path

from .badge import start_badge
from .live import Live
from .native import CATALOG, RECORD, reconnect_cc, restore_settings, sync_catalog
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


def _local_json(state, path, limit=65_536):
    try:
        with closing(HTTPConnection("127.0.0.1", state["port"], timeout=1)) as client:
            client.request("GET", path)
            with client.getresponse() as response:
                if response.status == 200:
                    raw = response.read(limit + 1)
                    if len(raw) <= limit:
                        data = json.loads(raw)
                        if isinstance(data, dict):
                            return data
    except (OSError, HTTPException, ValueError, RecursionError):
        pass
    return None


def _healthy(state):
    data = _local_json(state, "/health", 2048)
    return data is not None and data.get("instance") == state["instance"]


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


def _copy_package(destination):
    destination.mkdir(exist_ok=True)
    for item in Path(__file__).parent.iterdir():
        if item.is_file() and item.suffix in (".py", ".html"):
            shutil.copyfile(item, destination / item.name)


def _available(port):
    # A bind-only probe never sends data to another listener or enables reuse.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
        return True


def _wait_release(port):
    deadline = time.monotonic() + 6
    while not _available(port):
        if time.monotonic() >= deadline:
            raise ValueError("等待本机服务释放端口超时")
        time.sleep(0.1)


def upgrade(root):
    """Replace only the packaged runtime and rotate the running daemon's instance."""
    state_file = root / STATE
    raw = state_file.read_bytes()
    old = json.loads(raw)
    package = root / "effortpilot"
    if (not isinstance(old, dict) or not old.get("instance")
            or type(old.get("port")) is not int or not 1024 <= old["port"] <= 65535
            or not isinstance(old.get("python"), str) or not Path(old["python"]).is_file()
            or not (root / "run.py").is_file() or not package.is_dir() or package.is_symlink()):
        raise ValueError("安装不完整，请检查原有 Python 和运行目录")
    port = old["port"]
    state = {**old, "instance": secrets.token_hex(8)}
    updated = json.dumps(state).encode()
    workspace = Path(tempfile.mkdtemp(prefix=".upgrade-", dir=root))
    pending, previous = workspace / "new", workspace / "previous"
    committed = False
    try:
        _copy_package(pending)
        running = _healthy(old)
        if not running and not _available(port):
            raise ValueError("端口被占用，无法确认原有服务，未执行升级")
        # The old daemon checks this ID after each request or two-second poll.
        _save(state_file, updated, raw)
        try:
            _wait_release(port)
            if state_file.read_bytes() != updated:
                raise ValueError("升级期间安装状态发生改变")
            package.rename(previous)
            pending.rename(package)
            _launch(root, state)
            if not _healthy(state):
                raise ValueError("新版服务未通过检查")
            committed = True
            return state
        except BaseException as exc:
            # Rotate back before restarting. Never signal a process by PID or port.
            _save(state_file, raw, updated)
            if previous.exists():
                if package.exists():
                    package.rename(pending)
                previous.rename(package)
            if running and not _healthy(old):
                _wait_release(port)
                _launch(root, old)
            if isinstance(exc, Exception):
                raise ValueError(f"升级失败，已恢复原版本。{exc}") from exc
            raise
    finally:
        # Keep the only copy of the prior runtime if filesystem recovery failed.
        if committed or not previous.exists():
            shutil.rmtree(workspace, ignore_errors=True)


def _cc_directory(address):
    url = _upstream(address)
    if (url.scheme != "http" or url.hostname != "127.0.0.1"
            or not url.port or url.path.rstrip("/") != "/v1"):
        return None
    cc = Path.home() / ".cc-switch"
    try:
        uri = (cc / "cc-switch.db").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
            if db.execute("SELECT 1 FROM proxy_config WHERE app_type='codex' AND listen_port=?",
                          (url.port,)).fetchone():
                return cc
    except (OSError, sqlite3.Error):
        pass
    return None


def run_daemon(root):
    state = _read_state(root)
    try:
        router = Router.from_toml(root / "effortpilot.toml")
    except (ValueError, OSError):
        # A removed catalog or invalid local file must not disconnect the client.
        router = Router()
    try:
        model = _parse(Path(state["config"]).read_bytes()).get("model")
    except (ValueError, OSError):
        model = None
    cc = _cc_directory(state["upstream"])
    live = Live(router, state["upstream"], root=root, model=model, cc=cc)
    try:
        original = _parse(Path(state["backup"]).read_bytes()).get("model_reasoning_effort")
    except (ValueError, OSError, KeyError):
        original = None
    if isinstance(original, str):
        live.presets = (original,)
    try:
        saved = json.loads((root / RECORD).read_bytes())
        applied = saved.get("applied_effort") if isinstance(saved, dict) else None
        if isinstance(applied, str):
            live.presets += (applied,)
    except (ValueError, OSError, RecursionError):
        pass

    def synchronize(name, report):
        if (sync_catalog(root, state, name, report)
                or cc and _cc_directory(state["upstream"]) == cc
                and reconnect_cc(root, state, name, report)):
            data = json.loads((root / RECORD).read_bytes())
            live.presets = tuple(v for v in (data.get("original_effort"), data.get("applied_effort"))
                                 if isinstance(v, str))

    live.on_change = synchronize
    with make_server(router, port=state["port"], upstream=state["upstream"],
                     override=True, live=live) as server:
        server.instance = state["instance"]
        if cc and live.model:
            key = secrets.token_urlsafe(32)
            _save(root / "probe.key", key.encode("ascii"))
            server.probe_key = key
        start_badge(live.status)
        server.timeout = 2
        # Let the installer switch the URL after its health check succeeds.
        refresh_at = time.monotonic() + 1
        while (root / STATE).exists() and _read_state(root)["instance"] == server.instance:
            server.handle_request()
            if time.monotonic() >= refresh_at:
                live.refresh(live.scope())
                refresh_at = time.monotonic() + (6 if cc else 30)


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
    _copy_package(root / "effortpilot")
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
    restored = restore_settings(root, current)
    cleaned = restored
    if profile.get("base_url") == state["local"]:
        cleaned = replace_url(restored, name, state["local"], state["upstream"])
        backup = Path(state["backup"])
        if backup.is_file() and _parse(backup.read_bytes()) == _parse(cleaned):
            original = backup.read_bytes()
            # Preserve even formatting-only edits that the user made after installation.
            if replace_url(original, name, state["upstream"], state["local"]) == restored:
                cleaned = original
    if cleaned != current:
        _save(file, cleaned, current)
    link.unlink(missing_ok=True)
    (root / STATE).unlink()
    (root / "probe.key").unlink(missing_ok=True)
    if restored != current:
        (root / RECORD).unlink(missing_ok=True)
        (root / CATALOG).unlink(missing_ok=True)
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
    elif args.action == "upgrade":
        upgrade(root)
        print("已升级并启动 Codex 集成，现有配置、备份和登录启动设置已保留。")
    elif args.action == "probe":
        from .probe import probe
        print(json.dumps(probe(root, args.confirm_cost), ensure_ascii=False, indent=2))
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
        status = dict(running=_healthy(state), connected=active, startup=link.is_file(),
                      port=state["port"], backup=state["backup"])
        if status["running"]:
            live = _local_json(state, "/status")
            if live is not None and live.get("instance", state["instance"]) == state["instance"]:
                status["live"] = live
        print(json.dumps(status, ensure_ascii=False))
