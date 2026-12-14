"""
PhonePad PC 手柄调试器 —— 后端

职责：
  1. 用 pygame(SDL) 轮询本机识别到的游戏手柄（即手机通过蓝牙 HID 模拟出的手柄）
  2. 把轴 / 按键 / 十字键状态归一化后，通过 WebSocket 以约 60Hz 推送给浏览器
  3. 提供设备列表、Demo 模式开关等 HTTP 接口

运行：
  python server.py                 # 监听 0.0.0.0:8765
  python server.py --port 9000
  python server.py --no-demo       # 禁止通过接口开启 Demo 模式
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import threading
import time
from typing import Any

# SDL 在无显示器环境下需要 dummy 视频驱动，避免弹出额外窗口
os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

import pygame  # noqa: E402
from fastapi import FastAPI, WebSocket, WebSocketDisconnect  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
import uvicorn  # noqa: E402

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

SEND_INTERVAL = 1.0 / 60.0
RESCAN_INTERVAL = 1.0

app = FastAPI(title="PhonePad Gamepad Debugger")

# ---------------------------------------------------------------------------
# 共享状态（由采集线程写，由 WebSocket 协程读；赋值是原子的，无需加锁）
# ---------------------------------------------------------------------------
_latest: dict[str, Any] = {
    "connected": False,
    "device": None,
    "num_axes": 0,
    "num_buttons": 0,
    "num_hats": 0,
    "axes": [],
    "buttons": [],
    "hats": [],
    "ts": 0.0,
}
_devices: list[str] = []
_demo_mode = False
_demo_allowed = True
_running = True
_scan_ts = 0.0
_joystick: pygame.joystick.Joystick | None = None
_joy_lock = threading.Lock()  # 保护 joystick 的重建与读取，避免 SDL 并发访问崩溃


def _empty_state() -> dict[str, Any]:
    return {
        "connected": False,
        "device": None,
        "num_axes": 0,
        "num_buttons": 0,
        "num_hats": 0,
        "axes": [],
        "buttons": [],
        "hats": [],
        "ts": time.time(),
    }


def _demo_state() -> dict[str, Any]:
    """生成合成状态，用于在未连接真实手柄时验证前端显示。"""
    t = time.time()
    s = _empty_state()
    s.update(
        connected=True,
        device="DEMO 合成手柄",
        num_axes=6,
        num_buttons=16,
        num_hats=1,
        axes=[
            round(math.sin(t * 1.7), 3),
            round(math.cos(t * 1.3), 3),
            round(math.sin(t * 2.1 + 1.0), 3),
            round(math.cos(t * 1.9 + 0.5), 3),
            round((math.sin(t * 0.9) + 1) / 2, 3),
            round((math.cos(t * 1.1) + 1) / 2, 3),
        ],
        buttons=[(int(t * 3) % 16 == i) or (i in (0, 4) and math.sin(t * 5) > 0.7)
                 for i in range(16)],
        hats=[[1, 0] if math.sin(t * 0.7) > 0 else [0, 0]],
    )
    return s


def _read_joystick(joy: pygame.joystick.Joystick) -> dict[str, Any]:
    """把 pygame 手柄状态读成可序列化的字典。"""
    s = _empty_state()
    s["connected"] = True
    s["device"] = joy.get_name()
    s["num_axes"] = joy.get_numaxes()
    s["num_buttons"] = joy.get_numbuttons()
    s["num_hats"] = joy.get_numhats()
    s["axes"] = [round(joy.get_axis(i), 4) for i in range(s["num_axes"])]
    s["buttons"] = [bool(joy.get_button(i)) for i in range(s["num_buttons"])]
    s["hats"] = [[int(v) for v in joy.get_hat(i)] for i in range(s["num_hats"])]
    return s


def _rescan() -> None:
    """重新枚举手柄设备名称（轻量，不销毁/重建 joystick，避免 SDL 崩溃）。"""
    global _devices
    try:
        count = pygame.joystick.get_count()
        names: list[str] = []
        for i in range(count):
            try:
                names.append(pygame.joystick.Joystick(i).get_name())
            except pygame.error:
                names.append(f"设备{i}")
        _devices = names
    except pygame.error:
        pass


def collector_loop() -> None:
    """采集线程：读取手柄状态。pygame 已在主线程初始化，这里只做读取。"""
    global _latest, _scan_ts, _joystick
    _rescan()

    while _running:
        now = time.time()

        # 每秒刷新一次设备名称列表（轻量，不 quit/init）
        if now - _scan_ts >= RESCAN_INTERVAL:
            _scan_ts = now
            _rescan()

        if _demo_mode:
            _latest = _demo_state()
        else:
            # 用锁保护：读取 joystick 时不与其他线程重建操作冲突
            with _joy_lock:
                try:
                    count = pygame.joystick.get_count()
                    if count == 0:
                        _joystick = None
                        _latest = _empty_state()
                    else:
                        if _joystick is None:
                            _joystick = pygame.joystick.Joystick(0)
                            _joystick.init()
                        pygame.event.pump()
                        _latest = _read_joystick(_joystick)
                except Exception:
                    _joystick = None
                    _latest = _empty_state()

        time.sleep(SEND_INTERVAL)


# ---------------------------------------------------------------------------
# HTTP 路由
# ---------------------------------------------------------------------------
@app.get("/")
async def index() -> FileResponse:
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/api/devices")
async def devices() -> JSONResponse:
    return JSONResponse({"devices": _devices, "demo_mode": _demo_mode})


@app.post("/api/demo")
async def set_demo(on: bool = True) -> JSONResponse:
    global _demo_mode
    if on and not _demo_allowed:
        return JSONResponse({"ok": False, "reason": "demo disabled"}, status_code=403)
    _demo_mode = on
    return JSONResponse({"ok": True, "demo_mode": _demo_mode})


@app.get("/api/state")
async def state_once() -> JSONResponse:
    return JSONResponse(_latest)


@app.websocket("/ws")
async def ws_state(websocket: WebSocket) -> None:
    """每个连接独立推送当前最新状态。"""
    await websocket.accept()
    try:
        while True:
            await websocket.send_json(_latest)
            await asyncio.sleep(SEND_INTERVAL)
    except (WebSocketDisconnect, RuntimeError):
        pass


@app.on_event("startup")
async def on_startup() -> None:
    # pygame/SDL 必须在主线程初始化，否则在子线程里热插拔设备时易 segfault
    try:
        pygame.init()
        pygame.joystick.init()
    except Exception:
        pass
    threading.Thread(target=collector_loop, daemon=True, name="gamepad-collector").start()


@app.on_event("shutdown")
async def on_shutdown() -> None:
    global _running
    _running = False


def main() -> None:
    global _demo_allowed
    parser = argparse.ArgumentParser(description="PhonePad Gamepad Debugger")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-demo", action="store_true", help="禁止 Demo 合成模式")
    args = parser.parse_args()
    _demo_allowed = not args.no_demo

    print(f"PhonePad 手柄调试器已启动: http://localhost:{args.port}")
    print("按 Ctrl+C 停止")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
