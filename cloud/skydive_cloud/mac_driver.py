"""轻量级 macOS 端侧驱动（对接 Skydive-Cloud 二进制 WS，支持安全 dry-run 与真实动作回放）。"""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import aiohttp
from PIL import Image

from .protocol import FRAME_FLAG_TRIGGER_STEP, pack_binary_frame


def capture_macos_jpeg(max_w: int = 1280, max_h: int = 720, quality: int = 80) -> tuple[bytes, int, int]:
    """通过 macOS 原生 screencapture 抓取当前屏幕并压缩为 720p JPEG（后续可无缝替换为 ScreenCaptureKit Swift 桥）。"""
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
        tmp_path = Path(tf.name)
    try:
        subprocess.run(
            ["screencapture", "-x", "-t", "jpg", str(tmp_path)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        img = Image.open(tmp_path).convert("RGB")
        orig_w, orig_h = img.size
        if orig_w > max_w or orig_h > max_h:
            scale = min(max_w / orig_w, max_h / orig_h)
            img = img.resize((int(orig_w * scale), int(orig_h * scale)), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        return buf.getvalue(), orig_w, orig_h
    finally:
        tmp_path.unlink(missing_ok=True)


async def run_mac_agent(
    cloud_url: str,
    goal: str,
    max_steps: int = 6,
    interval_s: float = 0.35,
    execute: bool = False,
) -> None:
    """建立 Skydive-Cloud 预留会话 + 全双工 WS，驱动实时视觉操作闭环。"""
    base = cloud_url.rstrip("/")
    async with aiohttp.ClientSession() as http:
        async with http.post(
            f"{base}/realtime/sd",
            json={"goal": goal, "screen_width": 1280, "screen_height": 720, "prewarm": True},
        ) as r:
            res = await r.json()
            if r.status >= 400:
                raise RuntimeError(f"Reserve failed: {res}")
        print(f"[mac-driver] Reserved session={res['session_id']} prewarm={res.get('prewarm')}")

        ws_url = res["ws_url"]
        done_event = asyncio.Event()
        step_done = asyncio.Event()

        async with http.ws_connect(ws_url, max_msg_size=16 * 1024 * 1024) as ws:
            async def _reader():
                async for msg in ws:
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        continue
                    ev = json.loads(msg.data)
                    etype = ev.get("type")
                    if etype == "computer.commands":
                        for cmd in ev.get("commands") or []:
                            print(f"  [CMD route={ev.get('route')}] {cmd}")
                            if cmd.get("action") in ("done", "ask_user"):
                                done_event.set()
                            elif execute:
                                _exec_cmd_dry_safe(cmd)
                            await ws.send_json(
                                {
                                    "type": "computer.command.results",
                                    "command_id": cmd.get("command_id", ""),
                                    "ok": True,
                                    "note": "executed" if execute else "dry_run",
                                }
                            )
                    elif etype == "computer.safety.started":
                        print(f"  [GUARDIAN HOLD] {ev.get('command')} reasons={ev.get('verdict', {}).get('reasons')}")
                        # 默认保守拒绝，需人工在控制台或终端确认
                        await ws.send_json(
                            {
                                "type": "computer.safety.decision",
                                "command_id": ev["command"]["command_id"],
                                "approved": False,
                            }
                        )
                    elif etype == "session.telemetry":
                        m = ev.get("step_metrics") or {}
                        print(
                            f"  [TELEMETRY step={m.get('step')}] route={m.get('route')} "
                            f"ttft={m.get('ttft_ms')}ms first_act={m.get('first_action_ms')}ms "
                            f"wall={m.get('wall_ms')}ms cached={m.get('cached_tokens')}"
                        )
                        step_done.set()

            reader_task = asyncio.create_task(_reader())
            try:
                for seq in range(1, max_steps + 1):
                    if done_event.is_set():
                        break
                    step_done.clear()
                    t0 = time.perf_counter()
                    jpg, sw, sh = capture_macos_jpeg()
                    cap_ms = (time.perf_counter() - t0) * 1000.0
                    pkt = pack_binary_frame(jpg, seq=seq, width=sw, height=sh, flags=FRAME_FLAG_TRIGGER_STEP)
                    print(f"[mac-driver] Frame #{seq} ({len(jpg)//1024}KB, cap={cap_ms:.1f}ms) -> WS")
                    await ws.send_bytes(pkt)
                    try:
                        await asyncio.wait_for(step_done.wait(), timeout=12.0)
                    except asyncio.TimeoutError:
                        print(f"[mac-driver] Step #{seq} timed out")
                    await asyncio.sleep(interval_s)
            finally:
                reader_task.cancel()


def _exec_cmd_dry_safe(cmd: dict[str, Any]) -> None:
    """仅用于显式 --execute 模式下的轻量 macOS 键鼠桥接（复杂后台点击建议桥接 Freefall Swift Executor）。"""
    act = cmd.get("action")
    if act == "focus_app" and cmd.get("app"):
        subprocess.run(["osascript", "-e", f'tell application "{cmd["app"]}" to activate'], check=False)
    elif act == "type" and cmd.get("text"):
        safe = str(cmd["text"]).replace("\\", "\\\\").replace('"', '\\"')
        subprocess.run(["osascript", "-e", f'tell application "System Events" to keystroke "{safe}"'], check=False)
    elif act == "wait" and cmd.get("ms"):
        time.sleep(min(2.0, int(cmd["ms"]) / 1000.0))
