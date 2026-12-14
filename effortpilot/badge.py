"""A click-through Windows status strip for the foreground Codex desktop window."""

import ctypes as c
import sys
import threading
from collections.abc import Callable
from contextlib import ExitStack
from ctypes import wintypes as w
from decimal import Decimal, InvalidOperation
from pathlib import PureWindowsPath
from types import SimpleNamespace

_lock = threading.Lock()
_worker = None
_visible = False
_rendered = ()


def diagnostics():
    return dict(running=bool(_worker and _worker.is_alive()), visible=_visible,
                text=" · ".join(_rendered))


def _cost(state):
    label = {"ccswitch": "CC Switch", "estimate": "估算"}.get(state.get("cost_source"))
    try:
        amount = Decimal(str(state.get("usd")))
    except InvalidOperation:
        return "费用未知"
    if not label or not amount.is_finite() or amount < 0:
        return "费用未知"
    if amount == 0:
        return f"{label} $0.00"
    if amount < Decimal("0.000001"):
        return f"{label} <$0.000001"
    return f"{label} ${amount:.6f}".rstrip("0").rstrip(".")


def _parts(state):
    """Keep the latest request distinct from the provider's reported effort."""
    phase = state.get("phase", "ready")
    if phase == "ready":
        if state.get("unsupported_parameter"):
            return "跟随上游", "不支持指定思考强度"
        count = state.get("candidate_count", 0)
        return ("自动", f"已验证 {state.get('verified', 0)}/{count} 档" if count else "等待请求")
    effort = state.get("effort")
    prefix = "回报" if state.get("confirmed") else "已选"
    level = f"{prefix} {effort}" if effort else "沿用默认"
    if state.get("unsupported_parameter"):
        level = "不支持指定思考强度"
    requested = state.get("preferred") or state.get("requested")
    if requested and requested != effort and effort:
        level = f"{requested} → {level}"
    ratio = state.get("multiplier")
    if ratio is not None:
        level += f"  {ratio:.3g}×"
    if phase == "sending":
        active = state.get("active", 1)
        return level, f"{active} 个请求进行中" if active > 1 else "请求中…"
    if phase == "failed":
        return "请求失败", level
    incoming, outgoing = state.get("input_tokens"), state.get("output_tokens")
    tokens = "Token 未知" if None in (incoming, outgoing) else f"{incoming + outgoing:,} Token"
    return level, tokens, _cost(state)


def _is_codex(path, window_class):
    exe = PureWindowsPath(path.casefold())
    # Packaged desktop builds may use ChatGPT.exe. Never match standalone
    # ChatGPT, a browser tab titled Codex, or the terminal CLI.
    packaged = (exe.parent.name == "app" and exe.parent.parent.name.startswith("openai.codex_")
                and exe.parent.parent.parent.name == "windowsapps")
    return ((packaged and exe.name in ("chatgpt.exe", "codex.exe"))
            or (exe.name == "codex.exe" and window_class == "Chrome_WidgetWin_1"))


def _position(left, top, width, height, size, dpi, mouse):
    scale = dpi / 96
    bw, bh = size
    if width < max(760 * scale, bw + 380 * scale) or height < 360 * scale:
        return None
    x, y = left + (width - bw) // 2, top + round(5 * scale)
    mx, my = mouse
    pad = round(7 * scale)
    if x - pad <= mx <= x + bw + pad and y - pad <= my <= y + bh + pad:
        return None  # Reveal the title bar before the pointer reaches it.
    return x, y


def _api():
    # Bind pointer-sized arguments explicitly, including GDI handles on Win64.
    u, g, k = (c.WinDLL(name) for name in ("user32", "gdi32", "kernel32"))
    api = SimpleNamespace()
    H, I, D, S = c.c_void_p, c.c_int, w.DWORD, w.LPCWSTR

    def bind(lib, name, result, *args):
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = result, args
        setattr(api, name, fn)

    bind(u, "SetThreadDpiAwarenessContext", H, H)
    bind(u, "GetDpiForWindow", D, H)
    bind(u, "GetForegroundWindow", H)
    bind(u, "GetWindowThreadProcessId", D, H, H)
    bind(u, "GetClassNameW", I, H, w.LPWSTR, I)
    bind(k, "OpenProcess", H, D, I, D)
    bind(k, "QueryFullProcessImageNameW", I, H, D, w.LPWSTR, H)
    bind(k, "CloseHandle", I, H)
    bind(u, "GetClientRect", I, H, H)
    bind(u, "ClientToScreen", I, H, H)
    bind(u, "GetCursorPos", I, H)
    bind(u, "IsIconic", I, H)
    bind(u, "IsWindowVisible", I, H)
    bind(u, "CreateWindowExW", H, D, S, S, D, I, I, I, I, H, H, H, H)
    bind(u, "DestroyWindow", I, H)
    bind(u, "SetWindowTextW", I, H, S)
    bind(u, "SetWindowPos", I, H, H, I, I, I, I, D)
    bind(u, "ShowWindow", I, H, I)
    bind(u, "UpdateLayeredWindow", I, H, H, H, H, H, H, D, H, D)
    bind(u, "GetDC", H, H)
    bind(u, "ReleaseDC", I, H, H)
    bind(g, "CreateCompatibleDC", H, H)
    bind(g, "DeleteDC", I, H)
    bind(g, "CreateCompatibleBitmap", H, H, I, I)
    bind(g, "CreateFontW", H, I, I, I, I, I, D, D, D, D, D, D, D, D, S)
    bind(g, "GetTextExtentPoint32W", I, H, S, I, H)
    bind(g, "CreateSolidBrush", H, D)
    bind(g, "GetStockObject", H, I)
    bind(g, "SelectObject", H, H, H)
    bind(g, "DeleteObject", I, H)
    bind(g, "PatBlt", I, H, I, I, I, I, D)
    bind(g, "RoundRect", I, H, I, I, I, I, I, I)
    bind(g, "SetBkMode", I, H, I)
    bind(g, "SetTextColor", D, H, D)
    bind(g, "TextOutW", I, H, I, I, S, I)
    bind(u, "SetWinEventHook", H, D, D, H, H, D, D, D)
    bind(u, "UnhookWinEvent", I, H)
    bind(u, "PeekMessageW", I, H, H, D, D, D)
    bind(u, "DispatchMessageW", c.c_ssize_t, H)
    bind(u, "MsgWaitForMultipleObjectsEx", D, D, H, D, D, D)
    return api


def _matches(api, hwnd):
    pid = w.DWORD()
    if not api.GetWindowThreadProcessId(hwnd, c.byref(pid)):
        return False
    process = api.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
    if not process:
        return False
    try:
        path, cls = c.create_unicode_buffer(2048), c.create_unicode_buffer(128)
        count = w.DWORD(len(path))
        if not api.QueryFullProcessImageNameW(process, 0, path, c.byref(count)):
            return False
        api.GetClassNameW(hwnd, cls, len(cls))
        return _is_codex(path.value, cls.value)
    finally:
        api.CloseHandle(process)


def _paint(api, window, dpi, parts):
    """Render a single offscreen bitmap. Pure black is the transparent key."""
    def px(n):
        return round(n * dpi / 96)

    with ExitStack() as cleanup:
        screen = api.GetDC(None)
        cleanup.callback(api.ReleaseDC, None, screen)
        dc = api.CreateCompatibleDC(screen)
        cleanup.callback(api.DeleteDC, dc)

        def select(obj):
            if not obj:
                raise OSError("GDI allocation failed")
            cleanup.callback(api.DeleteObject, obj)
            cleanup.callback(api.SelectObject, dc, api.SelectObject(dc, obj))

        select(api.CreateFontW(-px(12), 0, 0, 0, 550, 0, 0, 0, 1, 0, 0, 4, 0, "Microsoft YaHei UI"))
        runs = []
        x, height = px(11), px(25)
        for i, text in enumerate(parts):
            text = ("●  " if not i else "") + text
            size = w.SIZE()
            api.GetTextExtentPoint32W(dc, text, len(text), c.byref(size))
            runs.append((x, (height - size.cy) // 2, text))
            x += size.cx + px(19)
        width = x - px(8)
        select(api.CreateCompatibleBitmap(screen, width, height))
        api.PatBlt(dc, 0, 0, width, height, 0x42)  # BLACKNESS
        api.SelectObject(dc, api.GetStockObject(8))  # NULL_PEN
        select(api.CreateSolidBrush(0x373F10))  # COLORREF is BGR.
        api.RoundRect(dc, 0, 0, width, height, px(16), px(16))
        api.SetBkMode(dc, 1)
        accent = 0x93C6FF if parts[0] == "请求失败" else 0x98F4C0
        for i, (x, y, text) in enumerate(runs):
            if i:
                api.SetTextColor(dc, 0x84AE9A)
                api.TextOutW(dc, x - px(12), y, "·", 1)
            api.SetTextColor(dc, 0xECF2DE if i else accent)
            api.TextOutW(dc, x, y, text, len(text))
        api.SetWindowTextW(window, "EffortPilot · " + " · ".join(parts))
        if not api.UpdateLayeredWindow(window, screen, None, c.byref(w.SIZE(width, height)),
                                       dc, c.byref(w.POINT()), 0, None, 1):
            raise OSError("Cannot update status strip")
        return width, height


def _run(read):
    global _visible, _rendered
    api = _api()
    api.SetThreadDpiAwarenessContext(-4)  # Per-monitor v2, only on this thread.
    # NOACTIVATE | LAYERED | TOOLWINDOW | TRANSPARENT. Never use TOPMOST.
    style = 0x08000000 | 0x80000 | 0x80 | 0x20
    window = api.CreateWindowExW(style, "Static", "EffortPilot", 0x80000000,
                                 0, 0, 1, 1, None, None, None, None)
    if not window:
        return
    target = frame = last = None
    matches = False

    def hide(*_):
        global _visible
        nonlocal last
        if last is not None:
            api.ShowWindow(window, 0)
            _visible = False
            last = None

    # Foreground notifications run in this thread, never inside another process.
    callback = c.WINFUNCTYPE(None, w.HANDLE, w.DWORD, w.HWND, w.LONG, w.LONG,
                             w.DWORD, w.DWORD)(hide)
    hook = api.SetWinEventHook(3, 3, None, callback, 0, 0, 2)
    msg, rect, origin, cursor = w.MSG(), w.RECT(), w.POINT(), w.POINT()
    try:
        while True:
            while api.PeekMessageW(c.byref(msg), None, 0, 0, 1):
                if msg.message == 0x12:  # WM_QUIT
                    return
                api.DispatchMessageW(c.byref(msg))
            hwnd = api.GetForegroundWindow()
            if hwnd != target:
                hide()
                target = hwnd
                matches = bool(hwnd and _matches(api, hwnd))
            position = None
            origin.x = origin.y = 0
            if (matches and api.IsWindowVisible(hwnd) and not api.IsIconic(hwnd)
                    and api.GetClientRect(hwnd, c.byref(rect))
                    and api.ClientToScreen(hwnd, c.byref(origin)) and api.GetCursorPos(c.byref(cursor))):
                dpi = api.GetDpiForWindow(hwnd) or 96
                parts = _parts(read())
                if frame != (dpi, parts):
                    size = _paint(api, window, dpi, parts)
                    _rendered = parts
                    frame = dpi, parts
                position = _position(origin.x, origin.y, rect.right, rect.bottom,
                                     size, dpi, (cursor.x, cursor.y))
            if position is None or api.GetForegroundWindow() != target:
                hide()
            elif position != last:
                # SHOWWINDOW | NOACTIVATE | NOSIZE. Use ordinary z-order.
                if api.SetWindowPos(window, None, *position, 0, 0, 0x51):
                    last = position
                    _visible = bool(api.IsWindowVisible(window))
            api.MsgWaitForMultipleObjectsEx(0, None, 90 if matches else 500, 0x04FF, 4)
    finally:
        _visible = False
        if hook:
            api.UnhookWinEvent(hook)
        api.DestroyWindow(window)


def start_badge(read: Callable[[], dict]) -> None:
    """Start at most one optional UI worker. Never block the request router."""
    global _worker
    if sys.platform != "win32":
        return

    def worker():
        try:
            _run(read)
        except (OSError, AttributeError, c.ArgumentError):
            pass  # Unsupported Windows API or a session without a desktop.

    with _lock:
        if not _worker or not _worker.is_alive():
            _worker = threading.Thread(target=worker, name="EffortPilot badge", daemon=True)
            _worker.start()
