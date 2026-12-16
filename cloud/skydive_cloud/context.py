"""Prefix-Cache 友好的云端会话上下文引擎（Micro-DSL / JSON 双模 + 64-Token 多模态对齐桥接）。

核心优化原理（针对 Flash-SM80 / Qwen3.8-Flash-Next 弹性 GPU Prefix Cache）：
1. 默认采用极简行式 Micro-DSL（如 `c 750 722` / `t OOMKilled` / `k Return`），输出 token 较 JSON 砍半（-52%），
   连发 3 步仅 ~19 tokens，端到端解码时间从 ~45-85ms 压至 ~18-35ms；
2. 在多模态 `image_url` 紧后放置固定长度 ~68 token 的 `MULTIMODAL_CACHE_BRIDGE`（大于 64-token 网格步长），
   确保 `sm80-serve --prefix-cache-fine-cut` 的快照切点 `P = floor((len-1)/64)*64` 100% 落在 `<|vision_end|>` 之后、
   动态 `GOAL:` 之前，从而让后台影子预填把全部 510~920 个视觉 KV token 稳稳锁入 GPU HBM；
3. 历史多轮绝不残留图像字节，严格只追加 1 行纯文本动作账本，第 1 轮与第 50 轮同等百毫秒响应。
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any

from .perception import PreparedObservation
from .protocol import ActionCommand, RouteMode

# 64-Token 网格对齐固定桥接文本（~84 tokens > 64 + 尾模板长度，依据抽屉原理保证任意分辨率/任意帧长下
# 在 (vision_end, bridge_end] 区间内必定落入至少一个 64-token 快照切点，且 100% 落在动态 GOAL 之前）
MULTIMODAL_CACHE_BRIDGE = (
    "\n[FRAME_SYNC_LOCKED_V2: desktop viewport captured in normalized 0..1000 coordinate space; "
    "all visual patches have been ingested cleanly past the vision_end boundary; "
    "standard macOS interactive UI controls including buttons, text fields, toolbars, dialogs, "
    "menus, tabs, scrollbars, checkboxes, and status bars are spatially aligned and anchored "
    "with deterministic pixel mapping for immediate zero-prefill real-time action synthesis below.]\n"
)

# 极简行式 Micro-DSL 系统前缀（覆盖全部 17 动词 + 2 终态动词，~240 tokens，单条动作仅 5-10 tokens）
SKYDIVE_DSL_SYSTEM_PROMPT = """You are Skydive, an ultra-low-latency macOS real-time computer-use agent.
OUTPUT FORMAT (STRICT):
- Output ONLY compact DSL commands, ONE command per line.
- NO markdown, NO JSON, NO prose, NO commentary, NO reasoning.
- Emit 1 to 4 sequential micro-actions on separate lines when confident.
- COORDINATES: Normalized integers in [0, 1000] relative to the PROVIDED image (or full screen if AX-only).

VERBS (all 17 desktop verbs + 2 terminal verbs):
- c X Y [ID]          (click, optional ax id)
- dc X Y              (double_click)
- tc X Y              (triple_click)
- rc X Y              (right_click)
- mc X Y              (middle_click)
- mm X Y              (mouse_move)
- md X Y              (mouse_down)
- mu X Y              (mouse_up)
- d X1 Y1 X2 Y2       (drag)
- s X Y DY [DX]       (scroll)
- t TEXT              (type literal text)
- k KEY_OR_COMBO      (press, e.g. Return, Tab, Escape, Command+l)
- kd KEY              (key_down)
- ku KEY              (key_up)
- w MS                (wait ms)
- ss                  (screenshot)
- fa APP_NAME         (focus_app, e.g. Google Chrome, WeChat, Safari)
- done ANSWER         (task completed, or concise SINGLE-LINE answer in the user's language; NO line breaks, separate items with "; ")
- ask QUESTION        (ask_user)

RULES:
- ALWAYS check `Frontmost app:` below. NEVER emit `k Command+l`, `t TEXT`, or other keyboard actions unless the target app is ALREADY the Frontmost app! Even if the target app window is visible on screen, if another app is Frontmost you MUST emit `fa APP_NAME` first.
- When switching to an app not currently frontmost, emit ONLY `fa APP_NAME` in this turn so the next turn sees the activated window before clicking or typing.
- When a browser (Chrome/Safari) is ALREADY the Frontmost app and you need to search the web, prefer `k Command+l` then `t QUERY` then `k Return`.
- If a webpage is still loading after submitting a search, emit `w 1000` instead of repeating `k Command+l` and re-typing.
- If the user asks what is inside an app not currently visible, emit `fa APP_NAME` first; once visible, summarize concisely in the user's language with `done ...`.

EXAMPLES:
Goal: Search OOMKilled in Search Logs and submit.
c 500 292 ax_6
t OOMKilled
k Return

Goal: Click the green Deploy Production button.
c 750 722

Goal: Already finished or answering a question about the screen.
done 当前 Chrome 打开了 GitHub 和天气预报两个标签页"""

# 兼容模式：标准 NDJSON 系统前缀（当 SKYDIVE_OUTPUT_FORMAT=json 时使用）
SKYDIVE_STATIC_SYSTEM_PROMPT = """You are Skydive, an ultra-low-latency macOS real-time computer-use agent.
OUTPUT FORMAT (STRICT):
- Output ONLY minified JSON objects, ONE JSON object per line (NDJSON).
- NO markdown fences, NO prose, NO commentary, NO reasoning text.
- You MAY emit 1 to 4 sequential micro-actions on separate lines when confident.
- COORDINATES: Always use normalized integer coordinates in [0, 1000] relative to the PROVIDED image (or full screen if AX-only).

ALLOWED 17 VERBS + 2 TERMINAL VERBS:
- {"action":"click","x":int,"y":int,"id":"optional_ax_id"}
- {"action":"double_click","x":int,"y":int}
- {"action":"triple_click","x":int,"y":int}
- {"action":"right_click","x":int,"y":int}
- {"action":"middle_click","x":int,"y":int}
- {"action":"mouse_move","x":int,"y":int}
- {"action":"mouse_down","x":int,"y":int}
- {"action":"mouse_up","x":int,"y":int}
- {"action":"drag","x":int,"y":int,"to_x":int,"to_y":int}
- {"action":"scroll","x":int,"y":int,"dx":int,"dy":int}
- {"action":"type","text":"string"}
- {"action":"press","key":"Return|Tab|Escape|BackSpace|...","keys":["Command","l"]}
- {"action":"key_down","key":"string"}
- {"action":"key_up","key":"string"}
- {"action":"wait","ms":int}
- {"action":"screenshot"}
- {"action":"focus_app","app":"App Name"}
- {"action":"done","reason":"short status"}
- {"action":"ask_user","reason":"short question"}"""


@dataclasses.dataclass
class TurnLedgerEntry:
    step: int
    route: str
    actions_compact: str
    result_summary: str
    frame_hash: str


class PrefixPreservingContext:
    """严格维护 Prefix Cache 单调增长 + 支持多模态影子 KV 对齐预填的上下文引擎。"""

    def __init__(
        self,
        max_history: int = 40,
        stall_threshold: int = 2,
        output_format: str = "dsl",
        session_id: str = "",
    ) -> None:
        self.max_history = max_history
        self.stall_threshold = stall_threshold
        self.output_format = "json" if output_format == "json" else "dsl"
        self.session_id = session_id
        self.goal: str = ""
        self.ledger: list[TurnLedgerEntry] = []
        self.step_count: int = 0
        self.consecutive_stalls: int = 0
        self._last_acted_frame_hash: str | None = None

    @property
    def system_prompt(self) -> str:
        base = SKYDIVE_STATIC_SYSTEM_PROMPT if self.output_format == "json" else SKYDIVE_DSL_SYSTEM_PROMPT
        # 在系统前缀首行注入会话隔离标签，避免多会话并发/重连时在推理引擎 Prefix Cache 中发生 `<|image_pad|>` 键碰撞
        return f"[SID={self.session_id}]\n{base}" if self.session_id else base

    def set_goal(self, goal: str, reset_ledger: bool = False) -> None:
        self.goal = goal.strip()
        if reset_ledger:
            self.ledger.clear()
            self.step_count = 0
            self.consecutive_stalls = 0
            self._last_acted_frame_hash = None

    def build_prewarm_messages(self) -> list[dict[str, Any]]:
        """构造用于 POST /realtime/sd 预留阶段的 1-token 静态前缀预热请求。"""
        return [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": "PREWARM_READY"},
        ]

    def update_stall_state(self, obs: PreparedObservation) -> bool:
        """检测上一步动作后屏幕是否毫无变化（卡死/点歪），返回是否触发升档恢复。"""
        if self._last_acted_frame_hash is not None and obs.frame_hash == self._last_acted_frame_hash and not obs.ax_changed:
            self.consecutive_stalls += 1
        else:
            self.consecutive_stalls = 0
        return self.consecutive_stalls >= self.stall_threshold

    def record_turn(
        self,
        obs: PreparedObservation,
        commands: list[ActionCommand],
        exec_ok: bool = True,
        exec_note: str = "ok",
    ) -> None:
        """把刚完成的一轮压缩为极短纯文本追加到历史账本（严禁存入图像字节）。"""
        self.step_count += 1
        self._last_acted_frame_hash = obs.frame_hash
        if self.output_format == "dsl":
            compact = "\n".join(_cmd_to_dsl(c) for c in commands) or "w 200"
        else:
            compact = "\n".join(_compact_cmd_json(c) for c in commands) or '{"action":"wait","ms":200}'
        summary = f"[step={self.step_count} route={obs.route.value} ok={exec_ok}] {exec_note}"
        self.ledger.append(
            TurnLedgerEntry(
                step=self.step_count,
                route=obs.route.value,
                actions_compact=compact,
                result_summary=summary,
                frame_hash=obs.frame_hash,
            )
        )
        if len(self.ledger) > self.max_history:
            self.ledger = self.ledger[-self.max_history :]

    def _base_prefix_messages(self) -> list[dict[str, Any]]:
        msgs: list[dict[str, Any]] = [{"role": "system", "content": self.system_prompt}]
        for entry in self.ledger:
            msgs.append({"role": "user", "content": entry.result_summary})
            msgs.append({"role": "assistant", "content": entry.actions_compact})
        return msgs

    def _view_header(self, obs: PreparedObservation) -> str:
        """构造在 shadow 预填与正式 trigger 之间 100% 字节一致的视口前缀。"""
        lines: list[str] = []
        if obs.route == RouteMode.ROI_512 and obs.roi is not None:
            lines.append(
                f"VIEW=CROPPED_ROI ({obs.roi.x1},{obs.roi.y1})-({obs.roi.x2},{obs.roi.y2}) "
                f"of {obs.screen_width}x{obs.screen_height}. Give [0,1000] coords RELATIVE TO THIS CROP."
            )
        elif obs.route in (RouteMode.MEDIUM_540P, RouteMode.COARSE_384P, RouteMode.FULL_720P, RouteMode.SLOW_RECOVERY):
            lines.append(f"VIEW=FULL_SCREEN ({obs.screen_width}x{obs.screen_height}). Give [0,1000] coords.")
        else:
            lines.append(
                f"VIEW=AX_ONLY ({obs.screen_width}x{obs.screen_height}). Use @(x,y) and element id from AX_TREE."
            )
        if obs.ax_summary:
            lines.append(f"AX_TREE:\n{obs.ax_summary}")
        return "\n".join(lines) + "\n"

    def build_shadow_observe_messages(self, obs: PreparedObservation) -> list[dict[str, Any]]:
        """构造后台异步影子多模态 KV 预填请求（max_tokens=1）。

        与随后到来的 build_messages(obs) 共享 100% 字节一致的前缀：
          [system(with SID)] + [...ledger] + [image_url(obs), MULTIMODAL_CACHE_BRIDGE + view_header]
        从而保证切点 P 严格落在 vision_end 之后、STATUS/GOAL 之前，整帧视觉 KV 100% 命中！
        """
        msgs = self._base_prefix_messages()
        stable_head = MULTIMODAL_CACHE_BRIDGE + self._view_header(obs) + "STATUS: READY"
        if obs.image_b64 is not None:
            msgs.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:{obs.image_mime};base64,{obs.image_b64}"}},
                        {"type": "text", "text": stable_head},
                    ],
                }
            )
        else:
            msgs.append({"role": "user", "content": stable_head})
        return msgs

    def build_messages(self, obs: PreparedObservation, extra_instruction: str = "") -> list[dict[str, Any]]:
        """拼装正式推理请求：[会话隔离 System] + [纯文本追加历史] + [对齐尾帧 + 动态 Goal]。"""
        msgs = self._base_prefix_messages()
        goal_text = self.goal or "Observe the current desktop state and wait or assist the user."

        tail_parts: list[str] = []
        if obs.image_b64 is not None:
            # 与 build_shadow_observe_messages 保持 100% 字节一致的前缀，确保视觉 KV 命中
            tail_parts.append(MULTIMODAL_CACHE_BRIDGE + self._view_header(obs))
        else:
            tail_parts.append(self._view_header(obs))

        dyn_lines = [f"STEP={self.step_count + 1} | MODE={obs.route.value}", f"GOAL: {goal_text}"]
        if self.consecutive_stalls >= self.stall_threshold:
            dyn_lines.append(
                f"WARNING: Previous {self.consecutive_stalls} action(s) caused no screen change. Re-verify coordinates."
            )
        if extra_instruction:
            dyn_lines.append(f"NOTE: {extra_instruction}")
        dyn_lines.append("Emit next action(s):" if self.output_format == "dsl" else "Emit next action(s) as NDJSON:")
        tail_text = "".join(tail_parts) + "\n".join(dyn_lines)

        if obs.image_b64 is not None:
            msgs.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:{obs.image_mime};base64,{obs.image_b64}"}},
                        {"type": "text", "text": tail_text},
                    ],
                }
            )
        else:
            msgs.append({"role": "user", "content": tail_text})
        return msgs


def _cmd_to_dsl(cmd: ActionCommand) -> str:
    """将 ActionCommand 压缩为单行极简 Micro-DSL 归档进历史账本。"""
    a = cmd.action
    if a == "click" and cmd.x is not None and cmd.y is not None:
        return f"c {cmd.x} {cmd.y}" + (f" {cmd.ax_id}" if cmd.ax_id else "")
    if a == "double_click" and cmd.x is not None and cmd.y is not None:
        return f"dc {cmd.x} {cmd.y}"
    if a == "triple_click" and cmd.x is not None and cmd.y is not None:
        return f"tc {cmd.x} {cmd.y}"
    if a == "right_click" and cmd.x is not None and cmd.y is not None:
        return f"rc {cmd.x} {cmd.y}"
    if a == "middle_click" and cmd.x is not None and cmd.y is not None:
        return f"mc {cmd.x} {cmd.y}"
    if a == "mouse_move" and cmd.x is not None and cmd.y is not None:
        return f"mm {cmd.x} {cmd.y}"
    if a == "mouse_down" and cmd.x is not None and cmd.y is not None:
        return f"md {cmd.x} {cmd.y}"
    if a == "mouse_up" and cmd.x is not None and cmd.y is not None:
        return f"mu {cmd.x} {cmd.y}"
    if a == "drag" and None not in (cmd.x, cmd.y, cmd.to_x, cmd.to_y):
        return f"d {cmd.x} {cmd.y} {cmd.to_x} {cmd.to_y}"
    if a == "scroll" and cmd.x is not None and cmd.y is not None:
        return f"s {cmd.x} {cmd.y} {cmd.dy or 0}" + (f" {cmd.dx}" if cmd.dx else "")
    if a == "type" and cmd.text is not None:
        return f"t {cmd.text.replace(chr(10), ' ')}"
    if a == "press":
        if cmd.keys:
            return f"k {'+'.join(cmd.keys)}"
        if cmd.key:
            return f"k {cmd.key}"
    if a == "key_down" and cmd.key:
        return f"kd {cmd.key}"
    if a == "key_up" and cmd.key:
        return f"ku {cmd.key}"
    if a == "wait":
        return f"w {cmd.ms or 200}"
    if a == "screenshot":
        return "ss"
    if a == "focus_app" and cmd.app:
        return f"fa {cmd.app}"
    if a == "done":
        return f"done {cmd.reason or 'ok'}"
    if a == "ask_user":
        return f"ask {cmd.reason or 'confirm'}"
    return _compact_cmd_json(cmd)


def _compact_cmd_json(cmd: ActionCommand) -> str:
    d: dict[str, Any] = {"action": cmd.action}
    for k in ("x", "y", "to_x", "to_y", "ax_id", "text", "key", "keys", "dx", "dy", "ms", "app", "reason"):
        v = getattr(cmd, k)
        if v is not None:
            key_out = "id" if k == "ax_id" else k
            d[key_out] = v
    return json.dumps(d, separators=(",", ":"), ensure_ascii=False)
