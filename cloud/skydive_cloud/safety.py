"""两级 Guardian 安全护栏（<0.5ms 一级确定性策略拦截 + 高危动作暂停确认 + epoch_id 隔离）。"""

from __future__ import annotations

import dataclasses
import math
import time
from typing import Any

from .config import SafetyConfig
from .protocol import ActionCommand, pixel_to_norm


@dataclasses.dataclass(frozen=True)
class SafetyVerdict:
    """单条动作的 Guardian 安全评审结论。"""

    command_id: str
    approved: bool
    requires_confirmation: bool
    risk_level: str  # "safe" | "medium" | "high" | "blocked"
    reasons: tuple[str, ...]
    eval_ms: float

    def to_wire(self) -> dict[str, Any]:
        return {
            "command_id": self.command_id,
            "approved": self.approved,
            "requires_confirmation": self.requires_confirmation,
            "risk_level": self.risk_level,
            "reasons": list(self.reasons),
            "eval_ms": self.eval_ms,
        }


class GuardianSafetyGate:
    """亚毫秒级确定性安全护栏：消除 Freefall 串行 400ms Decider 延迟，同时守住高危底线。"""

    def __init__(self, cfg: SafetyConfig) -> None:
        self.cfg = cfg
        self._keywords = tuple(k.lower() for k in cfg.strict_confirm_keywords)

    def _find_target_ax_element(
        self,
        cmd: ActionCommand,
        ax_snapshot: dict[str, Any] | None,
        screen_width: int,
        screen_height: int,
    ) -> dict[str, Any] | None:
        if not ax_snapshot:
            return None
        elements = ax_snapshot.get("elements") or []
        # 1. 优先精确匹配 ax_id
        if cmd.ax_id:
            for el in elements:
                if isinstance(el, dict) and str(el.get("id") or "") == cmd.ax_id:
                    return el
        # 2. 按坐标空间命中检测（判断是否点进敏感按钮框内或距离中心 <= 45 归一化单位）
        if cmd.x is not None and cmd.y is not None:
            best_el = None
            best_dist = 45.0
            for el in elements:
                if not isinstance(el, dict):
                    continue
                frame = el.get("frame") or el.get("bounds")
                if isinstance(frame, (list, tuple)) and len(frame) == 4:
                    fx, fy, fw, fh = [float(v) for v in frame]
                    nx1, ny1 = pixel_to_norm(fx, fy, screen_width, screen_height)
                    nx2, ny2 = pixel_to_norm(fx + fw, fy + fh, screen_width, screen_height)
                    if nx1 <= cmd.x <= nx2 and ny1 <= cmd.y <= ny2:
                        return el
                    cx, cy = (nx1 + nx2) / 2.0, (ny1 + ny2) / 2.0
                    dist = math.hypot(cmd.x - cx, cmd.y - cy)
                    if dist < best_dist:
                        best_dist = dist
                        best_el = el
            return best_el
        return None

    def evaluate(
        self,
        cmd: ActionCommand,
        ax_snapshot: dict[str, Any] | None = None,
        screen_width: int = 1280,
        screen_height: int = 720,
    ) -> SafetyVerdict:
        t0 = time.perf_counter()
        if not self.cfg.enabled:
            return SafetyVerdict(
                command_id=cmd.command_id,
                approved=True,
                requires_confirmation=False,
                risk_level="safe",
                reasons=(),
                eval_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            )

        reasons: list[str] = []
        blocked = False

        # 只读/导航/终态动作直接零延迟放行
        if cmd.action in ("mouse_move", "scroll", "wait", "screenshot", "done", "ask_user"):
            return SafetyVerdict(
                command_id=cmd.command_id,
                approved=True,
                requires_confirmation=False,
                risk_level="safe",
                reasons=(),
                eval_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            )

        # 1. 检查文本输入是否命中危险命令或安全密码框
        if cmd.action == "type" and cmd.text:
            low_text = cmd.text.lower()
            for kw in self._keywords:
                if kw in low_text:
                    reasons.append(f"sensitive_text_keyword:{kw}")
            # 检查当前聚焦元素是否为密码框
            if self.cfg.block_secure_fields and ax_snapshot:
                for el in ax_snapshot.get("elements") or []:
                    if not isinstance(el, dict):
                        continue
                    role = str(el.get("role") or "").lower()
                    if (el.get("focused") and (el.get("secure") or "secure" in role)):
                        reasons.append("secure_password_field_focused")
                        blocked = True

        # 2. 检查点击目标是否落在危险按钮或密码框上
        if cmd.action in ("click", "double_click", "triple_click", "right_click", "mouse_down"):
            target_el = self._find_target_ax_element(cmd, ax_snapshot, screen_width, screen_height)
            if target_el is not None:
                role = str(target_el.get("role") or "").lower()
                label = " ".join(
                    str(target_el.get(k) or "") for k in ("title", "label", "name", "value")
                ).lower()
                if self.cfg.block_secure_fields and (target_el.get("secure") or "secure" in role):
                    reasons.append("target_is_secure_field")
                    blocked = True
                for kw in self._keywords:
                    if kw in label:
                        reasons.append(f"sensitive_ui_target:{kw}")

        # 3. 检查高危系统快捷键
        if cmd.action == "press" and cmd.keys:
            norm_keys = {k.lower() for k in cmd.keys}
            if {"command", "q"}.issubset(norm_keys) or {"cmd", "q"}.issubset(norm_keys):
                reasons.append("destructive_shortcut:Cmd+Q")
            if {"command", "option", "escape"}.issubset(norm_keys):
                reasons.append("destructive_shortcut:ForceQuit")

        eval_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        if blocked:
            return SafetyVerdict(
                command_id=cmd.command_id,
                approved=False,
                requires_confirmation=False,
                risk_level="blocked",
                reasons=tuple(reasons),
                eval_ms=eval_ms,
            )
        if reasons:
            return SafetyVerdict(
                command_id=cmd.command_id,
                approved=False,
                requires_confirmation=True,
                risk_level="high",
                reasons=tuple(reasons),
                eval_ms=eval_ms,
            )
        return SafetyVerdict(
            command_id=cmd.command_id,
            approved=True,
            requires_confirmation=False,
            risk_level="safe",
            reasons=(),
            eval_ms=eval_ms,
        )
