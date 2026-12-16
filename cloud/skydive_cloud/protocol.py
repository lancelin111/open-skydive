"""Skydive 云端线协议定义：17 动作原语、统一 [0,1000] 坐标映射、二进制帧头与事件信封。"""

from __future__ import annotations

import dataclasses
import enum
import struct
import time
import uuid
from typing import Any

# Skydive 二进制帧封装头（免 Base64 传输开销）：
# [magic:1B='F'][flags:1B][seq:4B uint32][width:2B uint16][height:2B uint16][ts_ms:8B uint64] + JPEG/PNG bytes
BINARY_FRAME_MAGIC = 0x46  # 'F'
BINARY_FRAME_HEADER = struct.Struct("!BBHHQ")  # flags/seq 拆为下面完整头
FRAME_HEADER_STRUCT = struct.Struct("!BBIHHQ")  # 1+1+4+2+2+8 = 18 bytes
FRAME_FLAG_FORCE_FULL = 0x01
FRAME_FLAG_TRIGGER_STEP = 0x02
FRAME_FLAG_SHADOW_ONLY = 0x04  # 仅后台异步影子预填 ViT + GPU KV Prefix Cache，不立刻出动作

# 17 个逆向对齐的 Skydive 桌面操控动作原语 + 2 个控制终态动词
SKYDIVE_ACTION_VERBS: frozenset[str] = frozenset(
    {
        "click",
        "double_click",
        "triple_click",
        "right_click",
        "middle_click",
        "mouse_move",
        "mouse_down",
        "mouse_up",
        "drag",
        "scroll",
        "type",
        "press",
        "key_down",
        "key_up",
        "wait",
        "screenshot",
        "focus_app",
        # 控制终态
        "done",
        "ask_user",
    }
)

# 兼容别名归一化（例如大模型偶尔输出 hotkey/key/move）
VERB_ALIASES: dict[str, str] = {
    "left_click": "click",
    "tap": "click",
    "move": "mouse_move",
    "hover": "mouse_move",
    "key": "press",
    "hotkey": "press",
    "keypress": "press",
    "write": "type",
    "input": "type",
    "open_app": "focus_app",
    "sleep": "wait",
    "finish": "done",
    "complete": "done",
}


class RouteMode(str, enum.Enum):
    """单回合视觉/推理路由档位。"""

    SKIP_STATIC = "skip_static"
    AX_ONLY = "ax_only"
    COARSE_384P = "coarse_384p"
    ROI_512 = "roi_512"
    MEDIUM_540P = "medium_540p"
    FULL_720P = "full_720p"
    SLOW_RECOVERY = "slow_recovery"


class GuardianState(str, enum.Enum):
    """Skydive Guardian 会话状态机。"""

    IDLE = "IDLE"
    OBSERVING = "OBSERVING"
    PLANNING = "PLANNING"
    ACTING = "ACTING"
    GUARDIAN_HOLD = "GUARDIAN_HOLD"
    USER_TAKEOVER = "USER_TAKEOVER"


@dataclasses.dataclass(frozen=True)
class ROIRect:
    """局部 ROI 裁剪框（以原图逻辑分辨率为参考像素）。"""

    x1: int
    y1: int
    x2: int
    y2: int
    full_width: int
    full_height: int

    @property
    def width(self) -> int:
        return max(1, self.x2 - self.x1)

    @property
    def height(self) -> int:
        return max(1, self.y2 - self.y1)

    def local_norm_to_global_norm(self, nx: float, ny: float) -> tuple[int, int]:
        """将 ROI 局部 [0,1000] 坐标精确映射回全屏全局 [0,1000] 坐标。"""
        gx_px = self.x1 + (max(0.0, min(1000.0, nx)) / 1000.0) * self.width
        gy_px = self.y1 + (max(0.0, min(1000.0, ny)) / 1000.0) * self.height
        gx = int(round(max(0.0, min(1000.0, (gx_px / max(1, self.full_width)) * 1000.0))))
        gy = int(round(max(0.0, min(1000.0, (gy_px / max(1, self.full_height)) * 1000.0))))
        return gx, gy

    def to_dict(self) -> dict[str, int]:
        return {
            "x1": self.x1,
            "y1": self.y1,
            "x2": self.x2,
            "y2": self.y2,
            "full_width": self.full_width,
            "full_height": self.full_height,
        }


def norm_to_pixel(nx: float, ny: float, screen_width: int, screen_height: int) -> tuple[int, int]:
    """将统一 [0,1000] 归一化坐标转换为目标屏幕像素坐标。"""
    px = int(round(max(0.0, min(1000.0, nx)) * screen_width / 1000.0))
    py = int(round(max(0.0, min(1000.0, ny)) * screen_height / 1000.0))
    return px, py


def pixel_to_norm(px: float, py: float, screen_width: int, screen_height: int) -> tuple[int, int]:
    """将像素坐标转换为统一 [0,1000] 归一化坐标。"""
    nx = int(round(max(0.0, min(1000.0, px * 1000.0 / max(1, screen_width)))))
    ny = int(round(max(0.0, min(1000.0, py * 1000.0 / max(1, screen_height)))))
    return nx, ny


def pack_binary_frame(
    payload: bytes,
    seq: int,
    width: int,
    height: int,
    flags: int = FRAME_FLAG_TRIGGER_STEP,
    ts_ms: int | None = None,
) -> bytes:
    """打包零 Base64 二进制帧（18 字节定长头 + JPEG/PNG 载荷）。"""
    ts = int(time.time() * 1000) if ts_ms is None else ts_ms
    return FRAME_HEADER_STRUCT.pack(BINARY_FRAME_MAGIC, flags & 0xFF, seq & 0xFFFFFFFF, width & 0xFFFF, height & 0xFFFF, ts) + payload


def unpack_binary_frame(data: bytes) -> tuple[int, int, int, int, int, bytes]:
    """解包二进制帧，返回 (flags, seq, width, height, ts_ms, payload)。"""
    if len(data) < FRAME_HEADER_STRUCT.size:
        raise ValueError(f"Binary frame too short: {len(data)} bytes")
    magic, flags, seq, width, height, ts_ms = FRAME_HEADER_STRUCT.unpack_from(data, 0)
    if magic != BINARY_FRAME_MAGIC:
        raise ValueError(f"Invalid binary frame magic: 0x{magic:02x}")
    return flags, seq, width, height, ts_ms, data[FRAME_HEADER_STRUCT.size :]


@dataclasses.dataclass
class ActionCommand:
    """标准化后的单条 Skydive 操控动作（统一使用 [0,1000] 归一化坐标，并附带像素坐标）。"""

    action: str
    command_id: str = dataclasses.field(default_factory=lambda: f"cmd_{uuid.uuid4().hex[:10]}")
    x: int | None = None
    y: int | None = None
    to_x: int | None = None
    to_y: int | None = None
    px: int | None = None
    py: int | None = None
    to_px: int | None = None
    to_py: int | None = None
    ax_id: str | None = None
    text: str | None = None
    key: str | None = None
    keys: list[str] | None = None
    dx: int | None = None
    dy: int | None = None
    ms: int | None = None
    app: str | None = None
    reason: str | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"command_id": self.command_id, "action": self.action}
        for k in ("x", "y", "to_x", "to_y", "px", "py", "to_px", "to_py", "ax_id", "text", "key", "keys", "dx", "dy", "ms", "app", "reason"):
            v = getattr(self, k)
            if v is not None:
                out[k] = v
        return out

    def compact_summary(self) -> str:
        """用于 Prefix-Cache 友好的单行文本轨迹归档（~15-25 tokens）。"""
        parts = [self.action]
        if self.ax_id:
            parts.append(f"id={self.ax_id}")
        if self.x is not None and self.y is not None:
            parts.append(f"({self.x},{self.y})")
        if self.to_x is not None and self.to_y is not None:
            parts.append(f"->({self.to_x},{self.to_y})")
        if self.text is not None:
            preview = self.text[:32].replace("\n", "\\n")
            parts.append(f"text={preview!r}")
        if self.key:
            parts.append(f"key={self.key}")
        if self.keys:
            parts.append(f"keys={'+'.join(self.keys)}")
        if self.dy is not None or self.dx is not None:
            parts.append(f"delta=({self.dx or 0},{self.dy or 0})")
        if self.app:
            parts.append(f"app={self.app}")
        if self.reason:
            parts.append(f"note={self.reason[:40]}")
        return " ".join(parts)


def normalize_action(
    raw: dict[str, Any],
    screen_width: int,
    screen_height: int,
    roi: ROIRect | None = None,
    ax_lookup: dict[str, tuple[int, int]] | None = None,
) -> ActionCommand | None:
    """校验并归一化模型吐出的动作 JSON，完成 ROI->全屏与 [0,1000]->像素映射。"""
    if not isinstance(raw, dict):
        return None
    verb = str(raw.get("action") or raw.get("type") or "").strip().lower()
    verb = VERB_ALIASES.get(verb, verb)
    if verb not in SKYDIVE_ACTION_VERBS:
        return None

    ax_id = raw.get("id") or raw.get("ax_id")
    ax_id_str = str(ax_id) if ax_id is not None else None

    def _parse_coord(vx: Any, vy: Any) -> tuple[int | None, int | None]:
        if vx is None or vy is None:
            return None, None
        try:
            fx, fy = float(vx), float(vy)
        except (TypeError, ValueError):
            return None, None
        if roi is not None:
            return roi.local_norm_to_global_norm(fx, fy)
        return int(round(max(0.0, min(1000.0, fx)))), int(round(max(0.0, min(1000.0, fy))))

    x, y = _parse_coord(raw.get("x"), raw.get("y"))
    to_x, to_y = _parse_coord(raw.get("to_x"), raw.get("to_y"))

    # 若模型给出有效 ax_id 且本地 AX 查找表有精确中心坐标，优先用 AX 精确坐标防漂移
    if ax_id_str and ax_lookup and ax_id_str in ax_lookup and x is None:
        x, y = ax_lookup[ax_id_str]

    px = py = to_px = to_py = None
    if x is not None and y is not None:
        px, py = norm_to_pixel(x, y, screen_width, screen_height)
    if to_x is not None and to_y is not None:
        to_px, to_py = norm_to_pixel(to_x, to_y, screen_width, screen_height)

    keys_val = raw.get("keys")
    keys_list = [str(k) for k in keys_val] if isinstance(keys_val, list) else None

    def _opt_int(val: Any) -> int | None:
        if val is None:
            return None
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    return ActionCommand(
        action=verb,
        x=x,
        y=y,
        to_x=to_x,
        to_y=to_y,
        px=px,
        py=py,
        to_px=to_px,
        to_py=to_py,
        ax_id=ax_id_str,
        text=str(raw["text"]) if raw.get("text") is not None else None,
        key=str(raw["key"]) if raw.get("key") is not None else None,
        keys=keys_list,
        dx=_opt_int(raw.get("dx")),
        dy=_opt_int(raw.get("dy")),
        ms=_opt_int(raw.get("ms")),
        app=str(raw["app"]) if raw.get("app") is not None else None,
        reason=str(raw["reason"]) if raw.get("reason") is not None else None,
    )


def make_envelope(event_type: str, session_id: str, epoch_id: int, **payload: Any) -> dict[str, Any]:
    """构造 Skydive 风格的 SCTP/WS JSON 控制信封。"""
    env: dict[str, Any] = {
        "type": event_type,
        "session_id": session_id,
        "epoch_id": epoch_id,
        "ts_ms": int(time.time() * 1000),
    }
    env.update(payload)
    return env
