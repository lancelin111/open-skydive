"""Freefall 原生客户端（macOS Swift / Windows & Linux Rust）`/v1/session` 协议适配层。

将 Freefall 客户端发来的标准协议（13 字节二进制 MediaFrame + Envelope JSON）无缝桥接到
`StatefulSessionTransceiver`（Qwen3.8-Flash-Next 百毫秒云端引擎）：
- 静置画面到达时自动防抖触发异步 64-Token 对齐 Shadow 多模态 KV 预填；
- 用户指令 (`input.text.append`) 到达时若命中最新影子帧直接零 `prep_ms` 极速出招；
- 自动把 Skydive 17 动词 + `[0,1000]` 归一化坐标精确映射并边界钳位到 Freefall 帧像素命令行；
- 双向桥接 Guardian 安全确认 (`confirm.request` / `confirm.reply`)、硬件级 Barge-In (`computer.input.nack`)、
  多步闭环任务 (`task.updated`) 以及实时耗时遥测 (`clock.report`)。
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import io
import json
import math
import re
import struct
import time
import uuid
from typing import Any

from aiohttp import WSMsgType, web
from PIL import Image

from .protocol import RouteMode
from .transceiver import StatefulSessionTransceiver

# Freefall 二进制帧头：big-endian [1B kind][8B float64 ts][4B uint32 seq]
FREEFALL_MEDIA_HEADER = struct.Struct(">BdI")
FREEFALL_KIND_JPEG = 1
FREEFALL_KIND_PCM16 = 2
FREEFALL_KIND_VOICE = 3

VALID_MODES = {"dry-run", "background", "drive", "guide"}

# 将 Skydive 键名映射到 Freefall `Keys.swift` 标准键名
_KEY_TO_FREEFALL: dict[str, str] = {
    "command": "cmd",
    "cmd": "cmd",
    "meta": "cmd",
    "super": "cmd",
    "control": "control",
    "ctrl": "control",
    "option": "option",
    "alt": "option",
    "shift": "shift",
    "return": "return",
    "enter": "return",
    "escape": "escape",
    "esc": "escape",
    "backspace": "delete",
    "delete": "delete",
    "forwarddelete": "forwarddelete",
    "tab": "tab",
    "space": "space",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "arrowup": "up",
    "arrowdown": "down",
    "arrowleft": "left",
    "arrowright": "right",
    "pageup": "pageup",
    "pagedown": "pagedown",
    "home": "home",
    "end": "end",
}


def freefall_quote(text: str) -> str:
    """按 Freefall `commands.py` / `Commands.swift` 规则转义并双引号包裹字符串。"""
    s = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\t", "\\t")
        .replace("\r", "")
    )
    return f'"{s}"'


def normalize_freefall_key(key: str) -> str:
    k = key.strip()
    if not k:
        return "return"
    return _KEY_TO_FREEFALL.get(k.lower(), k.lower())


def action_wire_to_freefall(
    cmd: dict[str, Any],
    frame_width: int,
    frame_height: int,
    display_id: int,
    mode: str,
) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """将 Skydive 下行动作字典转换为 (freefall_line, target_dict, terminal_kind)。

    - `terminal_kind` 为 `"done"` 或 `"ask_user"` 时表示本任务可结束并输出说明文本；
    - 所有像素坐标严格钳位在 `[0, frame_width-1] x [0, frame_height-1]`，确保通过 Swift `CommandParser` 边界检查；
    - Guide 模式下将指针动作自动降级为 `point X Y` 安全引导，绝不下发越权操作。
    """
    act = str(cmd.get("action") or "").lower()
    max_x = max(0, frame_width - 1)
    max_y = max(0, frame_height - 1)

    def _px(nx_key: str = "x", px_key: str = "px") -> int:
        if cmd.get(px_key) is not None:
            v = int(round(float(cmd[px_key])))
        elif cmd.get(nx_key) is not None:
            v = int(round((float(cmd[nx_key]) / 1000.0) * frame_width))
        else:
            v = frame_width // 2
        return max(0, min(max_x, v))

    def _py(ny_key: str = "y", py_key: str = "py") -> int:
        if cmd.get(py_key) is not None:
            v = int(round(float(cmd[py_key])))
        elif cmd.get(ny_key) is not None:
            v = int(round((float(cmd[ny_key]) / 1000.0) * frame_height))
        else:
            v = frame_height // 2
        return max(0, min(max_y, v))

    if act == "done":
        reason = str(cmd.get("reason") or "Task completed").strip()
        return f"done {freefall_quote(reason)}", None, "done"
    if act == "ask_user":
        reason = str(cmd.get("reason") or "Need your confirmation").strip()
        return f"say {freefall_quote(reason)}", None, "ask_user"
    if act == "screenshot":
        return None, None, None

    if mode == "guide":
        if act in ("click", "double_click", "triple_click", "right_click", "middle_click", "mouse_move", "drag"):
            x, y = _px(), _py()
            return f'point {x} {y} "Here"', {"x": x, "y": y, "display": display_id}, None
        if act == "wait":
            ms = max(0, min(5000, int(cmd.get("ms") or 200)))
            return f"wait {ms}", None, None
        return None, None, None

    if act == "click":
        x, y = _px(), _py()
        return f"click {x} {y}", {"x": x, "y": y, "display": display_id}, None
    if act == "double_click":
        x, y = _px(), _py()
        return f"double {x} {y}", {"x": x, "y": y, "display": display_id}, None
    if act == "triple_click":
        x, y = _px(), _py()
        return f"click {x} {y} left x3", {"x": x, "y": y, "display": display_id}, None
    if act == "right_click":
        x, y = _px(), _py()
        return f"click {x} {y} right", {"x": x, "y": y, "display": display_id}, None
    if act == "middle_click":
        x, y = _px(), _py()
        return f"click {x} {y} middle", {"x": x, "y": y, "display": display_id}, None
    if act == "mouse_move":
        x, y = _px(), _py()
        return f"move {x} {y}", {"x": x, "y": y, "display": display_id}, None
    if act == "mouse_down":
        return "hold mouse left", None, None
    if act == "mouse_up":
        return "release mouse", None, None
    if act == "drag":
        x1, y1 = _px("x", "px"), _py("y", "py")
        x2, y2 = _px("to_x", "to_px"), _py("to_y", "to_py")
        return f"drag {x1} {y1} {x2} {y2}", {"x": x1, "y": y1, "display": display_id}, None
    if act == "scroll":
        x, y = _px(), _py()
        dx = int(cmd.get("dx") or 0)
        dy = int(cmd.get("dy") or -120)
        return f"scroll {x} {y} {dx} {dy}", {"x": x, "y": y, "display": display_id}, None
    if act == "type":
        text = str(cmd.get("text") or "")
        if not text:
            return None, None, None
        return f"type {freefall_quote(text[:2000])}", None, None
    if act == "press":
        keys = cmd.get("keys")
        if isinstance(keys, list) and keys:
            combo = "+".join(normalize_freefall_key(str(k)) for k in keys if str(k).strip())
            return f"press {combo}", None, None
        key = str(cmd.get("key") or "return")
        return f"press {normalize_freefall_key(key)}", None, None
    if act == "key_down":
        key = str(cmd.get("key") or "")
        return (f"hold {normalize_freefall_key(key)}", None, None) if key else (None, None, None)
    if act == "key_up":
        key = str(cmd.get("key") or "all")
        return f"release {normalize_freefall_key(key)}", None, None
    if act == "wait":
        ms = max(0, min(10_000, int(cmd.get("ms") or 200)))
        return f"wait {ms}", None, None
    if act == "focus_app":
        app = str(cmd.get("app") or "").strip()
        return (f"open {freefall_quote(app)}", None, None) if app else (None, None, None)
    return None, None, None


def freefall_ax_to_skydive(
    ax_data: dict[str, Any],
    app_name: str = "",
) -> dict[str, Any]:
    """将 Freefall 的 `ax.elements` / `ax.result` 载荷转换为 Skydive 标准化 AX 树字典。"""
    elements_out: list[dict[str, Any]] = []
    for raw in ax_data.get("elements") or []:
        if not isinstance(raw, dict):
            continue
        n = raw.get("n")
        eid = f"el_{n}" if n is not None else str(raw.get("id") or "")
        title = str(raw.get("title") or raw.get("label") or raw.get("help") or raw.get("placeholder") or "")
        item: dict[str, Any] = {
            "id": eid,
            "role": str(raw.get("role") or ""),
            "title": title,
            "frame": [
                int(raw.get("x") or 0),
                int(raw.get("y") or 0),
                int(raw.get("w") or 0),
                int(raw.get("h") or 0),
            ],
        }
        if raw.get("value"):
            item["value"] = str(raw["value"])
        if raw.get("enabled") is False:
            item["enabled"] = False
        if raw.get("dialog"):
            item["dialog"] = str(raw["dialog"])
        elements_out.append(item)
    return {
        "app": str(ax_data.get("app") or app_name or ""),
        "elements": elements_out,
    }


@dataclasses.dataclass
class FreefallFrameRecord:
    seq: int
    jpeg: bytes
    width: int
    height: int
    display_id: int
    client_ts: float
    arrived_at: float
    changed_rect: list[int] | None = None
    is_heartbeat: bool = False


class FreefallSessionBridge:
    """单个 Freefall `/v1/session` WebSocket 连接的完整有状态桥接器。"""

    def __init__(
        self,
        ws: web.WebSocketResponse,
        transceiver: StatefulSessionTransceiver,
        *,
        mode: str,
        modes: set[str],
        drive_consent: bool,
        displays: list[dict[str, Any]],
        target_app: str | None,
        capture_mode: str,
        confirmations: bool,
        capabilities: set[str],
        platform: str | None,
        shadow_idle_enabled: bool = True,
        max_turns_per_task: int = 12,
    ) -> None:
        self.ws = ws
        self.tx = transceiver
        self.session_id = transceiver.session_id
        self.mode = mode
        self.modes = modes
        self.drive_consent = drive_consent
        self.displays = displays
        self.default_display_id = int(displays[0]["id"]) if displays and isinstance(displays[0], dict) and isinstance(displays[0].get("id"), int) else 0
        self.target_app = target_app
        self.capture_mode = capture_mode
        self.confirmations = confirmations
        self.capabilities = capabilities
        self.platform = platform or "macos"
        self.shadow_idle_enabled = shadow_idle_enabled
        self.max_turns_per_task = max_turns_per_task

        self._t0 = time.perf_counter()
        self._label = ""
        self._closed = False
        self._cmd_serial = 0
        self._task_serial = 0

        # 画面与 AX 缓冲
        self.latest_frame: FreefallFrameRecord | None = None
        self._frames_by_seq: dict[int, FreefallFrameRecord] = {}
        self._frame_event = asyncio.Event()
        self._changed_frame_event = asyncio.Event()
        self._latest_ax: dict[str, Any] | None = None
        self._latest_ax_ts: float = 0.0
        self._latest_ax_app: str = ""
        self._client_state: dict[str, Any] = {}
        self._memory_text: str = ""
        self._last_shadow_ts: float = 0.0
        self._last_shadow_seq: int = 0
        self._idle_shadow_interval_s: float = 30.0

        # 正在运行的任务与挂起的客户端回执
        self._task_runner: asyncio.Task[Any] | None = None
        self._active_task_id: str | None = None
        self._active_task_title: str = ""
        self._pending_cmd_acks: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._pending_ax_queries: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._pending_confirms: dict[str, str] = {}  # confirm_id -> skydive command_id
        self._cmd_dispatch_ts: dict[str, float] = {}
        self._step_terminal_reason: tuple[str, str] | None = None
        self._step_cmd_ids: list[str] = []
        self._step_cmd_errors: list[str] = []
        # MCP 可查的任务历史账本（保留最近 50 条）
        self.tasks_history: dict[str, dict[str, Any]] = {}

    def _clock_now(self) -> float:
        return round(time.perf_counter() - self._t0, 6)

    async def emit(self, event_type: str, **data: Any) -> None:
        if self.ws.closed:
            return
        env = {
            "type": event_type,
            "id": f"evt_{uuid.uuid4().hex[:20]}",
            "session": self.session_id,
            "ts": self._clock_now(),
            "data": data,
        }
        await self.ws.send_json(env)

    async def set_label(self, label: str, detail: str | None = None) -> None:
        if label == self._label and detail is None:
            return
        self._label = label
        payload: dict[str, Any] = {"label": label}
        if detail:
            payload["detail"] = detail
        await self.emit("computer.label.updated", **payload)

    def _next_cmd_id(self) -> str:
        self._cmd_serial += 1
        return f"c_{self._cmd_serial:012d}"

    async def send_handshake(self) -> None:
        await self.emit(
            "session.created",
            session=self.session_id,
            brain="skydive-cloud/0.2",
            provider=f"flash-sm80:{self.tx.cfg.fast_backend.model}",
            decider="guardian-v2",
            voice_local=True,
        )
        await self.set_label("Listening")

    async def handle_binary(self, raw: bytes) -> None:
        """处理 Freefall 13 字节二进制媒体帧（kind=1 JPEG, kind=2 PCM16）。"""
        if len(raw) < FREEFALL_MEDIA_HEADER.size:
            await self.emit("error", code="bad_event", message="Media frame too short")
            return
        kind, client_ts, seq = FREEFALL_MEDIA_HEADER.unpack_from(raw)
        if not math.isfinite(client_ts) or client_ts < 0:
            await self.emit("error", code="bad_event", message="Invalid media timestamp")
            return
        payload = raw[FREEFALL_MEDIA_HEADER.size :]

        if kind == FREEFALL_KIND_PCM16:
            # 语音流当前忽略（文字/外置 STT 通道），不中断会话
            return
        if kind != FREEFALL_KIND_JPEG or not payload:
            return
        if self.latest_frame is not None and seq <= self.latest_frame.seq:
            return

        # 复用上一帧完全相同字节的尺寸，避免心跳帧重复解码 JPEG
        if self.latest_frame is not None and payload == self.latest_frame.jpeg:
            w, h = self.latest_frame.width, self.latest_frame.height
            is_hb = True
        else:
            try:
                with Image.open(io.BytesIO(payload)) as im:
                    w, h = im.size
            except Exception:
                await self.emit("error", code="bad_event", message="Invalid JPEG frame")
                return
            if w <= 0 or h <= 0 or w * h > 16_000_000:
                await self.emit("error", code="bad_event", message="Frame dimensions out of range")
                return
            is_hb = False

        rec = FreefallFrameRecord(
            seq=seq,
            jpeg=payload,
            width=w,
            height=h,
            display_id=self.default_display_id,
            client_ts=client_ts,
            arrived_at=time.perf_counter(),
            is_heartbeat=is_hb,
        )
        self.latest_frame = rec
        self._frames_by_seq[seq] = rec
        if len(self._frames_by_seq) > 64:
            oldest = min(self._frames_by_seq)
            self._frames_by_seq.pop(oldest, None)

        self._frame_event.set()
        if not is_hb:
            self._changed_frame_event.set()
            # 空闲期防抖触发异步 64-Token 对齐 Shadow KV 预填，让随后到达的指令直接百毫秒命中视觉 KV！
            self._maybe_schedule_idle_shadow(rec)

    def _fresh_ax_for_step(self) -> dict[str, Any] | None:
        """返回与当前前台应用匹配且未过期的 AX 快照；防止全屏模式下旧应用 AX 污染推理或误触发 AX_ONLY。"""
        if self._latest_ax is None:
            return None
        if self.capture_mode == "app":
            return self._latest_ax
        if (time.perf_counter() - self._latest_ax_ts) > 5.0:
            return None
        frontmost = str(self._client_state.get("frontmost_app") or "").strip().lower()
        if frontmost and self._latest_ax_app and self._latest_ax_app.lower() != frontmost:
            return None
        return self._latest_ax

    def _trigger_shadow_prefill(self, rec: FreefallFrameRecord, *, force: bool = False) -> None:
        """以全屏 MEDIUM_540P 档位触发单次异步 Shadow KV 预填（避免预填无用的局部 ROI 或过期 AX）。"""
        if self._task_runner is not None and not self._task_runner.done():
            return
        now = time.perf_counter()
        if not force:
            if not self.shadow_idle_enabled:
                return
            # 仅首帧立即预热一次，后续空闲期限流至 30s 一次，避免正常办公时每 1.2s 空转轰炸 GPU
            if self._last_shadow_seq > 0 and (now - self._last_shadow_ts) < self._idle_shadow_interval_s:
                return
            if rec.seq == self._last_shadow_seq:
                return
        self._last_shadow_ts = now
        self._last_shadow_seq = rec.seq
        full_tier = (
            RouteMode.FULL_720P
            if self.tx.cfg.perception.default_full_tier == "full_720p"
            else RouteMode.MEDIUM_540P
        )
        self.tx.submit_shadow_frame(
            frame_bytes=rec.jpeg,
            frame_seq=rec.seq,
            screen_width=rec.width,
            screen_height=rec.height,
            ax_snapshot=self._fresh_ax_for_step(),
            force_full=(full_tier == RouteMode.FULL_720P),
            force_route=full_tier,
        )

    def _maybe_schedule_idle_shadow(self, rec: FreefallFrameRecord) -> None:
        self._trigger_shadow_prefill(rec, force=False)

    async def handle_json(self, raw_text: str) -> None:
        try:
            env = json.loads(raw_text)
        except json.JSONDecodeError:
            await self.emit("error", code="bad_event", message="Malformed JSON")
            return
        if not isinstance(env, dict) or not isinstance(env.get("data"), dict):
            await self.emit("error", code="bad_event", message="Invalid envelope")
            return
        etype = str(env.get("type") or "")
        data: dict[str, Any] = env["data"]

        if etype == "media.frame.meta":
            seq = data.get("seq")
            if isinstance(seq, int) and seq in self._frames_by_seq:
                rec = self._frames_by_seq[seq]
                if isinstance(data.get("display"), int):
                    rec.display_id = data["display"]
                if isinstance(data.get("width"), int) and data["width"] > 0:
                    rec.width = data["width"]
                if isinstance(data.get("height"), int) and data["height"] > 0:
                    rec.height = data["height"]
                cr = data.get("changed_rect")
                if isinstance(cr, list):
                    rec.changed_rect = cr
                    rec.is_heartbeat = len(cr) == 0
                    if len(cr) == 4:
                        self._changed_frame_event.set()
            return

        if etype == "ax.elements":
            if data.get("unchanged") is True:
                self._latest_ax_ts = time.perf_counter()
                return
            app_name = self.target_app or str(self._client_state.get("frontmost_app") or "")
            self._latest_ax = freefall_ax_to_skydive(data, app_name=app_name)
            self._latest_ax_ts = time.perf_counter()
            self._latest_ax_app = str(self._latest_ax.get("app") or app_name)
            self.tx.update_ax(self._latest_ax)
            return

        if etype == "ax.result":
            app_name = str(data.get("app") or self.target_app or "")
            self._latest_ax = freefall_ax_to_skydive(data, app_name=app_name)
            self._latest_ax_ts = time.perf_counter()
            self._latest_ax_app = str(self._latest_ax.get("app") or app_name)
            self.tx.update_ax(self._latest_ax)
            qid = str(data.get("query_id") or "")
            if qid:
                fut = self._pending_ax_queries.pop(qid, None)
                if fut is not None and not fut.done():
                    fut.set_result(self._latest_ax)
            return

        if etype == "client.state":
            prev_front = str(self._client_state.get("frontmost_app") or "").strip().lower()
            self._client_state.update(data)
            new_front = str(self._client_state.get("frontmost_app") or "").strip().lower()
            # 全屏模式下前台应用切换后立即作废旧应用的 AX 快照，杜绝跨应用旧控件污染
            if self.capture_mode == "screen" and new_front and prev_front and new_front != prev_front:
                self._latest_ax = None
                self._latest_ax_ts = 0.0
                self._latest_ax_app = ""
                self.tx._latest_ax = None
            if "drive_consent" in data:
                self.drive_consent = data["drive_consent"] is True
                if not self.drive_consent and self.mode == "drive":
                    await self.cancel_active_task(reason="drive_consent_revoked", paused=True)
                    self.mode = "dry-run"
            return

        if etype == "input.wake":
            # 用户按快捷键/遥控器唤起输入框或开始说话：趁说话 1~2s 间隙立刻做 1 次精准全屏 Shadow KV 预填
            if self.latest_frame is not None:
                self._trigger_shadow_prefill(self.latest_frame, force=True)
            return

        if etype == "memory.set":
            txt = data.get("text")
            if isinstance(txt, str):
                self._memory_text = txt.strip()[:1200]
            return

        if etype == "input.text.append":
            text = str(data.get("text") or "").strip()
            if not text:
                await self.emit("error", code="bad_event", message="Empty task text")
                return
            is_replay = data.get("replay") is True
            await self.start_task(text, origin="model" if is_replay else "user")
            return

        if etype == "answer.insert":
            text = str(data.get("text") or "").strip()
            if not text:
                await self.emit("error", code="insert", message="Nothing to insert")
                return
            await self.dispatch_single_line(f"type {freefall_quote(text[:2000])}", frame_seq=self.latest_frame.seq if self.latest_frame else None)
            return

        if etype == "computer.command.results":
            for item in data.get("results") or []:
                if not isinstance(item, dict):
                    continue
                cid = str(item.get("cmd_id") or "")
                fut = self._pending_cmd_acks.pop(cid, None)
                if fut is not None and not fut.done():
                    fut.set_result(item)
                self.tx.record_command_result(
                    cid,
                    bool(item.get("ok", False)),
                    str(item.get("error") or "ok"),
                )
            return

        if etype == "confirm.reply":
            cfid = str(data.get("confirm_id") or "")
            approved = data.get("approved") is True
            sd_cmd_id = self._pending_confirms.pop(cfid, None)
            if sd_cmd_id:
                self.tx.resolve_safety(sd_cmd_id, approved)
            return

        if etype == "computer.input.nack":
            scope = str(data.get("scope") or "user-input")
            await self.cancel_active_task(reason=scope, paused=(scope == "escape"))
            return

        if etype in ("task.dismiss", "task.finish"):
            tid = str(data.get("task_id") or "")
            if tid and tid == self._active_task_id:
                await self.cancel_active_task(reason=etype, paused=False)
            elif tid:
                await self.emit("task.updated", task_id=tid, state="done" if etype == "task.finish" else "stopped", title=self._active_task_title or "Task", origin="user")
            return

        if etype == "task.activate":
            if self._active_task_title:
                await self.start_task(self._active_task_title, origin="user")
            return

        if etype == "live.start":
            await self.emit("live.state", on=False, error="Skydive-Cloud uses text/vision loop; live audio is off.")
            return

        if etype == "live.stop":
            await self.emit("live.state", on=False)
            return

        if etype in ("routines.set", "draw.event", "input.audio.end"):
            if etype == "input.audio.end":
                await self.emit("error", code="audio", message="Voice STT is not configured on Skydive-Cloud; please type.")
            return

    async def dispatch_single_line(
        self,
        line: str,
        *,
        frame_seq: int | None,
        target: dict[str, Any] | None = None,
        cmd_id: str | None = None,
        inf_ms: float | None = None,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        """向 Freefall 客户端下发单条命令行并等待 `computer.command.results` 回执。"""
        cid = cmd_id or self._next_cmd_id()
        item: dict[str, Any] = {
            "cmd_id": cid,
            "line": line,
            "mode": self.mode,
        }
        if frame_seq is not None:
            item["frame_seq"] = frame_seq
        if target is not None:
            item["target"] = target

        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending_cmd_acks[cid] = fut
        t_send = time.perf_counter()
        self._cmd_dispatch_ts[cid] = t_send

        await self.set_label("Working")
        await self.emit("computer.commands", cmds=[item], frame_seq=frame_seq)
        try:
            res = await asyncio.wait_for(fut, timeout=timeout_s)
        except asyncio.TimeoutError:
            self._pending_cmd_acks.pop(cid, None)
            return {"cmd_id": cid, "ok": False, "error": "client_ack_timeout"}
        except asyncio.CancelledError:
            self._pending_cmd_acks.pop(cid, None)
            raise

        disp_ms = round((time.perf_counter() - t_send) * 1000.0, 1)
        clock_payload: dict[str, Any] = {"cmd_id": cid, "disp": disp_ms}
        if inf_ms is not None:
            clock_payload["inf"] = round(inf_ms, 1)
        await self.emit("clock.report", **clock_payload)
        return res

    async def start_task(self, goal: str, origin: str = "user") -> str:
        if self._task_runner is not None and not self._task_runner.done():
            await self.cancel_active_task(reason="replaced_by_new_task", paused=False)

        self._task_serial += 1
        task_id = str(self._task_serial)
        self._active_task_id = task_id
        self._active_task_title = goal
        self.tasks_history[task_id] = {
            "task_id": task_id,
            "title": goal,
            "state": "active",
            "mode": self.mode,
            "origin": origin,
            "steps": [],
            "answer": None,
            "notes": [],
            "started_at": round(time.time(), 3),
            "ended_at": None,
        }
        while len(self.tasks_history) > 50:
            oldest_tid = next(iter(self.tasks_history))
            if oldest_tid == task_id:
                break
            self.tasks_history.pop(oldest_tid, None)
        self.tx.resume()
        # 若账本非空（例如被新任务抢占）才清空；若上个任务结束后已清空（step_count==0），保留刚预填好的 Shadow KV 缓存直接命中！
        self.tx.set_goal(goal, reset_ledger=(self.tx.context.step_count > 0))

        await self.emit("task.updated", task_id=task_id, state="active", title=goal, origin=origin)
        await self.set_label("Thinking")

        self._task_runner = asyncio.create_task(
            self._run_task_loop(task_id=task_id, goal=goal, origin=origin),
            name=f"freefall-task-{self.session_id}-{task_id}",
        )
        return task_id

    async def cancel_active_task(self, reason: str, paused: bool) -> None:
        """响应客户端 `computer.input.nack`（Esc×2 / 鼠标打断）或新任务抢占。"""
        for cid, fut in list(self._pending_cmd_acks.items()):
            if not fut.done():
                fut.set_result({"cmd_id": cid, "ok": False, "error": f"interrupted:{reason}"})
            self._pending_cmd_acks.pop(cid, None)
        for cfid, sd_cid in list(self._pending_confirms.items()):
            self.tx.resolve_safety(sd_cid, False)
            self._pending_confirms.pop(cfid, None)

        await self.tx.interrupt(reason=reason, takeover=False)
        if self._task_runner is not None and not self._task_runner.done():
            self._task_runner.cancel()
            try:
                await self._task_runner
            except (asyncio.CancelledError, Exception):
                pass
        self._task_runner = None

        if self._active_task_id is not None:
            rec = self.tasks_history.get(self._active_task_id)
            if rec is not None:
                rec["state"] = "stopped"
                rec["notes"] = [f"Stopped ({reason})"]
                rec["ended_at"] = round(time.time(), 3)
            await self.emit(
                "task.updated",
                task_id=self._active_task_id,
                state="stopped",
                title=self._active_task_title,
                notes=[f"Stopped ({reason})"],
                origin="user",
            )
            self._active_task_id = None

        await self.set_label("Paused" if paused else "Listening")

    async def _run_task_loop(self, task_id: str, goal: str, origin: str) -> None:
        """执行 Freefall 多步闭环任务：每步流式边解码边派发到原生客户端，直至 done/ask_user/上限。"""
        final_state = "done"
        final_note = ""
        try:
            # 解决 AppState 建连后 2ms 即发 pendingText、但 ScreenCaptureKit 首帧尚未到达的竞态
            if self.latest_frame is None:
                try:
                    await asyncio.wait_for(self._frame_event.wait(), timeout=3.5)
                except asyncio.TimeoutError:
                    pass

            if self.latest_frame is None and (self.capture_mode == "screen" or self._latest_ax is None):
                await self.emit(
                    "error",
                    code="no_frame",
                    message="未收到屏幕画面（No screen frame received）：可能是刚锁屏唤醒或录屏流未启动，请稍候自动恢复或检查「隐私与安全性 → 录屏与系统录音」。",
                )
                final_state = "stopped"
                final_note = "No screen frame received (screen locked or Screen Recording inactive)"
                return

            max_turns = 1 if self.mode in ("dry-run", "guide") else self.max_turns_per_task
            extra_note = f"User memory: {self._memory_text}" if self._memory_text else ""
            last_turn_sig: tuple[str, ...] = ()
            stuck_repeats = 0
            same_sig_repeats = 0
            repeat_hint = ""

            for turn in range(1, max_turns + 1):
                frame = self.latest_frame
                fw = frame.width if frame else 1280
                fh = frame.height if frame else 720
                disp_id = frame.display_id if frame else self.default_display_id
                fseq = frame.seq if frame else 0

                self._step_terminal_reason = None
                self._step_cmd_ids = []
                self._step_cmd_errors = []
                turn_lines: list[str] = []
                sd_to_ff_cmd_id: dict[str, str] = {}

                # 挂载每步专属的实时流式桥接发射器：单条 Micro-DSL 到达即刻推送给 Freefall 原生端执行！
                step_t0 = time.perf_counter()
                last_action_end_ts = step_t0

                async def _bridge_emit(ev: dict[str, Any]) -> None:
                    nonlocal last_action_end_ts
                    etype = ev.get("type")
                    if etype == "computer.commands":
                        for raw_cmd in ev.get("commands") or []:
                            line, tgt, term = action_wire_to_freefall(raw_cmd, fw, fh, disp_id, self.mode)
                            if term is not None:
                                reason = str(raw_cmd.get("reason") or ("Done" if term == "done" else "Need confirmation"))
                                self._step_terminal_reason = (term, reason)
                                task_rec = self.tasks_history.get(task_id)
                                if task_rec is not None:
                                    task_rec["answer"] = reason
                                if line:
                                    await self.emit("say", text=reason)
                                continue
                            if not line:
                                continue
                            sd_cid = str(raw_cmd.get("command_id") or "")
                            already_gated = sd_cid in sd_to_ff_cmd_id
                            cid = sd_to_ff_cmd_id.pop(sd_cid) if already_gated else self._next_cmd_id()
                            self._step_cmd_ids.append(cid)
                            turn_lines.append(line)
                            if not already_gated:
                                await self.emit("computer.safety.started", cmd_id=cid, target=tgt, frame_seq=fseq)
                                await self.emit("computer.safety.finished", cmd_id=cid, outcome="allow", risk=0.0)
                            inf_ms = max(0.0, (time.perf_counter() - last_action_end_ts) * 1000.0)
                            ack = await self.dispatch_single_line(
                                line,
                                frame_seq=fseq if frame else None,
                                target=tgt,
                                cmd_id=cid,
                                inf_ms=inf_ms,
                            )
                            task_rec = self.tasks_history.get(task_id)
                            if task_rec is not None:
                                task_rec["steps"].append(
                                    {
                                        "cmd_id": cid,
                                        "line": line,
                                        "ok": bool(ack.get("ok", False)),
                                        "error": ack.get("error"),
                                        "think_ms": round(inf_ms, 1),
                                    }
                                )
                            if not ack.get("ok"):
                                self._step_cmd_errors.append(f"{line}: {ack.get('error') or 'failed'}")
                            elif line.startswith("open "):
                                # 切换/拉起目标应用后留足窗口激活与双屏 SCStream 切屏时间，避免下轮仍看到旧屏幕
                                target_opened = line[5:].strip().strip('"')
                                if target_opened and not target_opened.startswith(("http://", "https://")):
                                    self._client_state["frontmost_app"] = target_opened
                                self._changed_frame_event.clear()
                                await asyncio.sleep(0.25)
                                try:
                                    await asyncio.wait_for(self._changed_frame_event.wait(), timeout=0.45)
                                except asyncio.TimeoutError:
                                    pass
                            last_action_end_ts = time.perf_counter()
                    elif etype == "computer.safety.started":
                        raw_cmd = ev.get("command") or {}
                        verdict = ev.get("verdict") or {}
                        sd_cid = str(raw_cmd.get("command_id") or "")
                        line, tgt, _ = action_wire_to_freefall(raw_cmd, fw, fh, disp_id, self.mode)
                        cid = self._next_cmd_id()
                        if sd_cid:
                            sd_to_ff_cmd_id[sd_cid] = cid
                        await self.emit("computer.safety.started", cmd_id=cid, target=tgt, frame_seq=fseq)
                        if not self.confirmations and verdict.get("requires_confirmation"):
                            # 客户端显式关闭确认时直接放行（硬拦截 blocked 除外）
                            self.tx.resolve_safety(sd_cid, True)
                        elif verdict.get("requires_confirmation"):
                            cfid = f"cfm_{uuid.uuid4().hex[:12]}"
                            self._pending_confirms[cfid] = sd_cid
                            reasons = ", ".join(verdict.get("reasons") or [])
                            summary = f"{line or raw_cmd.get('action')} ({reasons})" if reasons else (line or "Confirm action")
                            await self.set_label("Waiting for you")
                            await self.emit(
                                "confirm.request",
                                confirm_id=cfid,
                                cmd_id=cid,
                                summary=summary[:180],
                                countdown_s=30.0,
                            )
                    elif etype == "computer.safety.finished":
                        approved = bool(ev.get("approved"))
                        risk_lv = str(ev.get("risk_level") or "high")
                        sd_cid = str(ev.get("command_id") or "")
                        cid = sd_to_ff_cmd_id.get(sd_cid, sd_cid)
                        if not approved:
                            sd_to_ff_cmd_id.pop(sd_cid, None)
                        await self.emit(
                            "computer.safety.finished",
                            cmd_id=cid,
                            outcome="allow" if approved else "block",
                            risk=0.2 if approved else 0.95,
                            reason=f"guardian:{risk_lv}",
                        )
                        if approved:
                            await self.set_label("Working")

                self.tx.attach_emitter(_bridge_emit)
                await self.set_label("Thinking")

                # 仅当同帧号空闲/唤起期影子预填已完成且位于当前步时零 prep_ms 复用，否则全屏走 MEDIUM_540P（卡死升档 720P），禁用易截瞎的局部 ROI 裁剪
                can_reuse_shadow = (
                    turn == 1
                    and frame is not None
                    and self.tx._shadow_obs is not None
                    and self.tx._shadow_obs.frame_seq == frame.seq
                    and self.tx._shadow_step_count == self.tx.context.step_count
                )
                step_ax = self._fresh_ax_for_step()
                # 全屏桌面任务默认强制走全屏档位（MEDIUM_540P，卡死连续 2 轮时升档 FULL_720P），杜绝顶栏时钟/加载动画触发 ROI_512 裁瞎或误走 AX_ONLY
                step_force_route: RouteMode | None = None
                if frame is not None and not can_reuse_shadow:
                    if self.tx.context.consecutive_stalls >= self.tx.context.stall_threshold or self.tx.cfg.perception.default_full_tier == "full_720p":
                        step_force_route = RouteMode.FULL_720P
                    else:
                        step_force_route = RouteMode.MEDIUM_540P
                # 每次都把真实前台应用名告诉模型，避免双屏下看到 Chrome 在副屏却往主屏 iTerm2 发 Cmd+L / 输入文字
                frontmost = str(self._client_state.get("frontmost_app") or "").strip() or "unknown"
                note_parts: list[str] = [f"Frontmost app: {frontmost}."]
                if turn == 1 and extra_note:
                    note_parts.append(extra_note)
                if self._step_cmd_errors:
                    note_parts.append("Previous errors: " + "; ".join(self._step_cmd_errors[-2:]))
                if repeat_hint:
                    note_parts.append(repeat_hint)
                step_note = " ".join(note_parts)

                self._changed_frame_event.clear()
                res = await self.tx.run_step(
                    frame_bytes=None if can_reuse_shadow else (frame.jpeg if frame else None),
                    frame_seq=fseq,
                    screen_width=fw,
                    screen_height=fh,
                    ax_snapshot=step_ax,
                    force_route=step_force_route,
                    use_shadow=can_reuse_shadow,
                    extra_instruction=step_note,
                    allow_skip_static=False,
                )

                if res.get("status") in ("interrupted", "user_takeover", "stale_epoch_dropped"):
                    final_state = "stopped"
                    final_note = "Interrupted"
                    return

                if self._step_terminal_reason is not None:
                    term_kind, reason = self._step_terminal_reason
                    final_state = "done" if term_kind == "done" else "stopped"
                    final_note = reason
                    return

                if res.get("held", 0) > 0 and not self._step_cmd_ids:
                    final_state = "stopped"
                    final_note = "Action declined by safety gate"
                    return

                if self.mode in ("dry-run", "guide"):
                    final_state = "done"
                    final_note = f"Planned {len(self._step_cmd_ids)} action(s) in {self.mode} mode"
                    return

                if not self._step_cmd_ids:
                    # 若模型偶发直接用自然语言回答而漏写 `done ` 前缀，保底把清洗后的回答返回给用户，不再丢弃
                    raw_fallback = re.sub(r"<think>.*?</think>", "", str(res.get("raw_text") or ""), flags=re.S)
                    raw_fallback = raw_fallback.replace("```", "").strip()
                    if raw_fallback:
                        task_rec = self.tasks_history.get(task_id)
                        if task_rec is not None:
                            task_rec["answer"] = raw_fallback
                        await self.emit("say", text=raw_fallback)
                        final_state = "done"
                        final_note = raw_fallback
                    else:
                        final_state = "done"
                        final_note = "No further actions needed"
                    return

                # 等待目标应用响应后的下一帧变化：若本轮提交了搜索/回车，多留网页加载时间，避免页面加载中重复触发 Cmd+L
                submitted_nav = any(line == "press return" for line in turn_lines) and any(
                    line.startswith("type ") for line in turn_lines
                )
                frame_changed = False
                try:
                    await asyncio.wait_for(self._changed_frame_event.wait(), timeout=0.90 if submitted_nav else 0.50)
                    frame_changed = True
                except asyncio.TimeoutError:
                    pass
                if submitted_nav and frame_changed:
                    # 导航刚起帧往往还是白屏/加载中，再给 700ms 让搜索结果渲染出来
                    await asyncio.sleep(0.70)

                # 死循环熔断：不仅拦截无变化画面，也拦截光标闪烁欺骗 frame_changed 导致的反复同一组动作
                sig = tuple(turn_lines)
                is_passive_repeat = bool(turn_lines) and all(line.startswith(("wait ", "scroll ")) for line in turn_lines)
                if sig and sig == last_turn_sig:
                    if not frame_changed:
                        stuck_repeats += 1
                    else:
                        stuck_repeats = 0
                    if not is_passive_repeat:
                        same_sig_repeats += 1
                    if stuck_repeats >= 2 or same_sig_repeats >= 3:
                        msg = "连续重复相同操作但界面无有效进展，已自动停止。可检查前台窗口或稍后重试。"
                        await self.emit("say", text=msg)
                        final_state = "stopped"
                        final_note = "Stopped after repeated no-progress actions"
                        return
                    if not is_passive_repeat and same_sig_repeats >= 1:
                        repeat_hint = (
                            "Warning: You already ran the exact same action(s) on the previous turn. "
                            "Do NOT repeat them again; wait for loading (w 1000), try a different element/approach, or finish with done."
                        )
                else:
                    stuck_repeats = 0
                    same_sig_repeats = 0
                    repeat_hint = ""
                    last_turn_sig = sig

            final_state = "stopped"
            final_note = f"Reached max turns ({max_turns})"
        except asyncio.CancelledError:
            return
        except Exception as exc:
            await self.emit("error", code="brain_error", message=f"{type(exc).__name__}: {exc}"[:240])
            final_state = "stopped"
            final_note = f"Error: {type(exc).__name__}"
        finally:
            self.tx.attach_emitter(None)
            # 任务收尾即清空动作账本，确保后续唤起/空闲期预填的 Shadow KV 基于干净的 step_count=0，供下一任务第 1 轮直接命中
            self.tx.set_goal("", reset_ledger=True)
            task_rec = self.tasks_history.get(task_id)
            if task_rec is not None and task_rec.get("state") == "active":
                task_rec["state"] = final_state
                task_rec["notes"] = [final_note] if final_note else []
                task_rec["ended_at"] = round(time.time(), 3)
            if not self._closed and self._active_task_id == task_id:
                notes = [final_note] if final_note else None
                await self.emit(
                    "task.updated",
                    task_id=task_id,
                    state=final_state,
                    title=goal,
                    notes=notes,
                    origin=origin,
                )
                self._active_task_id = None
                await self.set_label("Listening")

    # ---- MCP 控制桥接方法（仅本地 loopback 端点调用） ----

    async def query_ax(self, app: str | None = None, timeout_s: float = 0.6) -> dict[str, Any] | None:
        """按需向在线 Freefall 客户端发送 `ax.query`，实时拉取前台（或指定）应用的 Accessibility 控件树。"""
        if self._closed or self.ws.closed:
            return self._latest_ax
        qid = f"axq_{uuid.uuid4().hex[:10]}"
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending_ax_queries[qid] = fut
        payload: dict[str, Any] = {"query_id": qid}
        if app and app.strip():
            payload["app"] = app.strip()
        try:
            await self.emit("ax.query", **payload)
            return await asyncio.wait_for(fut, timeout=max(0.1, min(3.0, float(timeout_s))))
        except (asyncio.TimeoutError, Exception):
            self._pending_ax_queries.pop(qid, None)
            return self._latest_ax

    def observe_snapshot(self) -> dict[str, Any]:
        """返回最新桌面帧（Base64 JPEG）、当前前台应用、AX 摘要与会话状态。"""
        frame = self.latest_frame
        ax = self._latest_ax or {}
        ax_elements = (ax.get("elements") or [])[:40]
        return {
            "session_id": self.session_id,
            "connected": not self._closed and not self.ws.closed,
            "mode": self.mode,
            "modes": sorted(self.modes),
            "drive_consent": self.drive_consent,
            "label": self._label or "Listening",
            "frontmost_app": str(self._client_state.get("frontmost_app") or ""),
            "target_app": self.target_app,
            "active_task_id": self._active_task_id,
            "frame": (
                {
                    "seq": frame.seq,
                    "width": frame.width,
                    "height": frame.height,
                    "display_id": frame.display_id,
                    "age_ms": round((time.perf_counter() - frame.arrived_at) * 1000.0, 1),
                    "jpeg_b64": base64.b64encode(frame.jpeg).decode("ascii"),
                }
                if frame is not None
                else None
            ),
            "ax": {"app": ax.get("app") or "", "elements": ax_elements},
            "recent_tasks": self.list_tasks()[:5],
        }

    def list_tasks(self) -> list[dict[str, Any]]:
        return list(reversed(list(self.tasks_history.values())))

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        return self.tasks_history.get(str(task_id))

    def set_mode_mcp(self, mode: str) -> dict[str, Any]:
        m = str(mode or "").strip().lower()
        if m not in VALID_MODES:
            raise ValueError(f"Unsupported mode: {m} (allowed: {sorted(VALID_MODES)})")
        if m not in self.modes:
            raise ValueError(
                f"Mode '{m}' is not negotiated by the active Freefall.app session "
                f"(active session allows: {sorted(self.modes)}; switch mode in Freefall.app first)"
            )
        if m == "drive" and not self.drive_consent:
            raise ValueError("Drive mode requires drive_consent enabled in Freefall.app")
        if self._task_runner is not None and not self._task_runner.done():
            raise ValueError("Cannot switch mode while a task is running; call stop first.")
        self.mode = m
        return {"session_id": self.session_id, "mode": self.mode, "modes": sorted(self.modes), "drive_consent": self.drive_consent}

    async def run_task_mcp(
        self,
        text: str,
        *,
        mode: str | None = None,
        wait: bool = True,
        timeout_s: float = 45.0,
    ) -> dict[str, Any]:
        goal = text.strip()
        if not goal:
            raise ValueError("Task text must not be empty")
        if mode:
            m = str(mode).strip().lower()
            if m not in VALID_MODES:
                raise ValueError(f"Unsupported mode: {m} (allowed: {sorted(VALID_MODES)})")
            if m not in self.modes:
                raise ValueError(
                    f"Mode '{m}' is not negotiated by the active Freefall.app session "
                    f"(active session allows: {sorted(self.modes)}; switch mode in Freefall.app first)"
                )
            if m == "drive" and not self.drive_consent:
                raise ValueError("Drive mode requires drive_consent enabled in Freefall.app")
            if self._task_runner is not None and not self._task_runner.done():
                await self.cancel_active_task(reason="mcp_mode_preempt", paused=False)
            self.mode = m
        task_id = await self.start_task(goal, origin="user")
        if wait and self._task_runner is not None:
            runner = self._task_runner
            try:
                await asyncio.wait_for(asyncio.shield(runner), timeout=max(1.0, min(180.0, float(timeout_s))))
            except asyncio.TimeoutError:
                pass
        rec = self.get_task(task_id) or {"task_id": task_id, "title": goal, "state": "active"}
        return dict(rec)

    def _safety_check_mcp_line(self, line: str, fw: int, fh: int) -> str | None:
        """对 MCP 直接下发的原子命令行做 Guardian 安全检查，拦截高危命令与密码框注入。"""
        from .protocol import ActionCommand, pixel_to_norm

        parts = line.split(None, 1)
        if not parts:
            return None
        verb = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        cmd: ActionCommand | None = None
        if verb == "type":
            txt = rest
            if len(txt) >= 2 and txt[0] == '"' and txt[-1] == '"':
                try:
                    txt = json.loads(txt)
                except Exception:
                    txt = txt[1:-1]
            cmd = ActionCommand(command_id="mcp_act", action="type", text=txt)
        elif verb == "press" and rest:
            toks = [k.strip() for k in rest.split("+") if k.strip()]
            cmd = ActionCommand(command_id="mcp_act", action="press", keys=tuple(toks), key=toks[0] if len(toks) == 1 else None)
        elif verb in ("click", "double"):
            toks = rest.split()
            if len(toks) >= 2:
                try:
                    nx, ny = pixel_to_norm(float(toks[0]), float(toks[1]), fw, fh)
                    cmd = ActionCommand(command_id="mcp_act", action="click" if verb == "click" else "double_click", x=nx, y=ny)
                except ValueError:
                    pass
        if cmd is None:
            return None
        verdict = self.tx.safety.evaluate(cmd, self._latest_ax, fw, fh)
        if verdict.risk_level == "blocked":
            return f"blocked_by_safety:{','.join(verdict.reasons)}"
        if not verdict.approved and (
            self.confirmations
            or any(r.startswith(("sensitive_text_keyword:", "destructive_shortcut:")) for r in verdict.reasons)
        ):
            return f"blocked_by_safety:{','.join(verdict.reasons)}"
        return None

    async def act_lines_mcp(self, lines: list[str]) -> list[dict[str, Any]]:
        """直接按顺序在已连接的 Freefall 原生端执行命令列表（经过长度校验与 Guardian 安全拦截）。"""
        if not lines:
            return []
        if self._task_runner is not None and not self._task_runner.done():
            await self.cancel_active_task(reason="mcp_act", paused=False)
        frame = self.latest_frame
        fseq = frame.seq if frame is not None else None
        fw = frame.width if frame is not None else 1280
        fh = frame.height if frame is not None else 720
        results: list[dict[str, Any]] = []
        for raw in lines[:20]:
            line = str(raw).strip()
            if not line:
                continue
            if len(line) > 2000:
                results.append({"line": line[:80], "ok": False, "error": "line too long (>2000 chars)", "observed": None})
                continue
            safety_err = self._safety_check_mcp_line(line, fw, fh)
            if safety_err is not None:
                results.append({"line": line, "ok": False, "error": safety_err, "observed": None})
                continue
            ack = await self.dispatch_single_line(line, frame_seq=fseq)
            results.append({"line": line, "ok": bool(ack.get("ok", False)), "error": ack.get("error"), "observed": ack.get("observed")})
            if ack.get("ok") and line.startswith("open "):
                target_opened = line[5:].strip().strip('"')
                if target_opened and not target_opened.startswith(("http://", "https://")):
                    self._client_state["frontmost_app"] = target_opened
                await asyncio.sleep(0.35)
        await self.set_label("Listening")
        return results

    async def close(self) -> None:
        self._closed = True
        for cid, fut in list(self._pending_cmd_acks.items()):
            if not fut.done():
                fut.set_result({"cmd_id": cid, "ok": False, "error": "session_closed"})
        self._pending_cmd_acks.clear()
        for qid, fut in list(self._pending_ax_queries.items()):
            if not fut.done():
                fut.cancel()
        self._pending_ax_queries.clear()
        for cfid, sd_cid in list(self._pending_confirms.items()):
            self.tx.resolve_safety(sd_cid, False)
        self._pending_confirms.clear()
        if self._task_runner is not None and not self._task_runner.done():
            self._task_runner.cancel()
            try:
                await self._task_runner
            except (asyncio.CancelledError, Exception):
                pass
        await self.tx.close()


async def handle_freefall_ws(server: Any, request: web.Request) -> web.StreamResponse:
    """挂载到 SkydiveCloudServer 的 `/v1/session` Freefall 原生客户端 WebSocket 端点。"""
    ws = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024, heartbeat=20.0)
    await ws.prepare(request)

    # 1. 严格握手：10s 内必须收到首个文本消息 `session.create`
    try:
        first_msg = await asyncio.wait_for(ws.receive(), timeout=10.0)
    except asyncio.TimeoutError:
        await ws.close(code=1008, message=b"session.create timeout")
        return ws

    if first_msg.type != WSMsgType.TEXT:
        await ws.close(code=1008, message=b"expected session.create JSON")
        return ws

    try:
        env = json.loads(first_msg.data)
        if not isinstance(env, dict) or env.get("type") != "session.create" or not isinstance(env.get("data"), dict):
            raise ValueError("invalid session.create")
        data = env["data"]
        modes_raw = data.get("modes") or ["dry-run"]
        if not isinstance(modes_raw, list):
            raise ValueError("invalid modes")
        modes = VALID_MODES.intersection(str(m) for m in modes_raw) | {"dry-run"}
        mode = str(data.get("mode") or "dry-run")
        if mode not in VALID_MODES or mode not in modes:
            raise ValueError(f"unsupported mode: {mode}")
        drive_consent = data.get("drive_consent") is True
        if mode == "drive" and not drive_consent:
            raise ValueError("drive requires explicit app consent")
        displays = data.get("displays") or []
        if not isinstance(displays, list):
            raise ValueError("invalid displays")
        target_app = data.get("target_app")
        if target_app is not None and not isinstance(target_app, str):
            raise ValueError("invalid target_app")
        capture_mode = str(data.get("capture") or ("app" if target_app else "screen"))
        confirmations = data.get("confirmations") is not False
        capabilities = {str(c) for c in (data.get("capabilities") or []) if isinstance(c, str)}
        platform = str(data.get("platform") or "macos")
    except Exception as exc:
        await ws.close(code=1008, message=str(exc).encode("utf-8")[:100])
        return ws

    # 2. 创建底层 Skydive StatefulSessionTransceiver 并后台预热静态前缀
    session_id = f"ff_{uuid.uuid4().hex[:12]}"
    sw = int(displays[0].get("width_pt", 1280)) if displays and isinstance(displays[0], dict) else 1280
    sh = int(displays[0].get("height_pt", 720)) if displays and isinstance(displays[0], dict) else 720

    tx = StatefulSessionTransceiver(
        session_id=session_id,
        cfg=server.cfg,
        fast_client=server.fast_client,
        slow_client=server.slow_client,
        screen_width=max(320, sw),
        screen_height=max(240, sh),
    )
    server.sessions[session_id] = tx

    # 非阻塞预热系统静态前缀，确保 session.created 在 <2ms 内返回客户端
    prewarm_task = asyncio.create_task(tx.prewarm(), name=f"freefall-prewarm-{session_id}")

    bridge = FreefallSessionBridge(
        ws=ws,
        transceiver=tx,
        mode=mode,
        modes=modes,
        drive_consent=drive_consent,
        displays=displays,
        target_app=target_app.strip() if isinstance(target_app, str) and target_app.strip() else None,
        capture_mode=capture_mode,
        confirmations=confirmations,
        capabilities=capabilities,
        platform=platform,
    )
    if hasattr(server, "freefall_bridges"):
        server.freefall_bridges[session_id] = bridge
    await bridge.send_handshake()

    try:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                await bridge.handle_binary(msg.data)
            elif msg.type == WSMsgType.TEXT:
                await bridge.handle_json(msg.data)
            elif msg.type == WSMsgType.ERROR:
                break
    finally:
        if not prewarm_task.done():
            prewarm_task.cancel()
        if hasattr(server, "freefall_bridges"):
            server.freefall_bridges.pop(session_id, None)
        await bridge.close()
        server.sessions.pop(session_id, None)

    return ws
