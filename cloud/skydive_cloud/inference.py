"""Qwen3.8-Flash-Next (Flash-SM80) 长连接流式推理器 + 双模（Micro-DSL / JSON）零等待增量动作解析器。"""

from __future__ import annotations

import dataclasses
import json
import socket
import time
from typing import Any, AsyncIterator

import aiohttp

from .config import LLMBackendConfig
from .protocol import ActionCommand, ROIRect, normalize_action

# Micro-DSL 短动词映射表（全覆盖 17 桌面动作 + 2 终态）
_DSL_COORD_VERBS: dict[str, str] = {
    "c": "click",
    "click": "click",
    "dc": "double_click",
    "double_click": "double_click",
    "tc": "triple_click",
    "triple_click": "triple_click",
    "rc": "right_click",
    "right_click": "right_click",
    "mc": "middle_click",
    "middle_click": "middle_click",
    "mm": "mouse_move",
    "mouse_move": "mouse_move",
    "md": "mouse_down",
    "mouse_down": "mouse_down",
    "mu": "mouse_up",
    "mouse_up": "mouse_up",
}


def parse_dsl_line(line: str) -> dict[str, Any] | None:
    """将单行极简 Micro-DSL（如 `c 750 722 ax_10` / `t OOMKilled` / `k Command+l`）解析为标准动作字典。"""
    s = line.strip()
    if not s or s.startswith(("```", "#", "//")):
        return None
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            return None

    parts = s.split(None, 1)
    verb = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""

    if verb in _DSL_COORD_VERBS:
        toks = rest.split()
        if len(toks) < 2:
            return None
        try:
            x, y = float(toks[0]), float(toks[1])
        except ValueError:
            return None
        out: dict[str, Any] = {"action": _DSL_COORD_VERBS[verb], "x": x, "y": y}
        if len(toks) >= 3:
            out["id"] = toks[2]
        return out

    if verb in ("d", "drag"):
        toks = rest.split()
        if len(toks) < 4:
            return None
        try:
            return {
                "action": "drag",
                "x": float(toks[0]),
                "y": float(toks[1]),
                "to_x": float(toks[2]),
                "to_y": float(toks[3]),
            }
        except ValueError:
            return None

    if verb in ("s", "scroll"):
        toks = rest.split()
        if len(toks) < 3:
            return None
        try:
            x, y, dy = float(toks[0]), float(toks[1]), int(float(toks[2]))
            dx = int(float(toks[3])) if len(toks) >= 4 else 0
            return {"action": "scroll", "x": x, "y": y, "dx": dx, "dy": dy}
        except ValueError:
            return None

    if verb in ("t", "type"):
        if not rest:
            return None
        # 兼容模型偶尔带首尾引号
        if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in ('"', "'"):
            rest = rest[1:-1]
        return {"action": "type", "text": rest}

    if verb in ("k", "press", "key", "hotkey"):
        if not rest:
            return None
        if "+" in rest:
            keys = [k.strip() for k in rest.split("+") if k.strip()]
            return {"action": "press", "keys": keys}
        return {"action": "press", "key": rest.split()[0]}

    if verb in ("kd", "key_down") and rest:
        return {"action": "key_down", "key": rest.split()[0]}

    if verb in ("ku", "key_up") and rest:
        return {"action": "key_up", "key": rest.split()[0]}

    if verb in ("w", "wait"):
        try:
            ms = int(float(rest.split()[0])) if rest else 200
        except ValueError:
            ms = 200
        return {"action": "wait", "ms": ms}

    if verb in ("ss", "screenshot"):
        return {"action": "screenshot"}

    if verb in ("fa", "focus_app") and rest:
        return {"action": "focus_app", "app": rest}

    if verb == "done":
        return {"action": "done", "reason": rest or "completed"}

    if verb in ("ask", "ask_user"):
        return {"action": "ask_user", "reason": rest or "need confirmation"}

    return None


class StreamingActionExtractor:
    """双模零等待增量动作提取器（同时原生支持 Micro-DSL 逐行流式 + JSON/NDJSON/数组流式）。

    - Micro-DSL 模式：每收到一个换行符 `\n` 即刻解析该行并 yield，首动作无需等整句 `[DONE]`；
    - JSON 模式：实时追踪括号深度，单条 `{...}` 闭合瞬间即刻 yield；
    - 自动过滤 `<think>...</think>` 思考块；流结束时务必调用 `flush()` 收尾最后一行。
    """

    def __init__(self) -> None:
        self._in_string = False
        self._escape = False
        self._in_think = False
        self._tag_buf = ""
        self._depth = 0
        self._array_depth = 0
        self._wrapper_mode = False
        self._cur_buf: list[str] = []
        self._capturing_json = False
        self._capture_start_depth = 0
        self._line_buf: list[str] = []
        self._pending_done: dict[str, Any] | None = None

    def feed(self, delta: str) -> list[dict[str, Any]]:
        emitted: list[dict[str, Any]] = []
        for ch in delta:
            # 1. 过滤 <think>...</think>
            if self._in_think:
                self._tag_buf += ch
                if self._tag_buf.endswith("</think>"):
                    self._in_think = False
                    self._tag_buf = ""
                elif len(self._tag_buf) > 16:
                    self._tag_buf = self._tag_buf[-16:]
                continue

            if self._tag_buf:
                if ch == "\n":
                    # 行末遇到未闭合的 `<...`，把缓冲还回当前行并让下面的 `\n` 正常触发行解析
                    self._line_buf.append(self._tag_buf)
                    self._tag_buf = ""
                else:
                    self._tag_buf += ch
                    if self._tag_buf == "<think>":
                        self._in_think = True
                        self._tag_buf = ""
                        self._line_buf.clear()
                        continue
                    if not "<think>".startswith(self._tag_buf):
                        # 不是 <think>，若末尾又遇到新 `<` 则保留首段并重新起头
                        if ch == "<":
                            self._line_buf.append(self._tag_buf[:-1])
                            self._tag_buf = "<"
                        else:
                            self._line_buf.append(self._tag_buf)
                            self._tag_buf = ""
                    continue

            if not self._capturing_json and not self._in_string and ch == "<":
                self._tag_buf = "<"
                continue

            # 2. 若已在 JSON 捕获态或遇到顶层 `{`（且不在多行 done 续写态），走零等待 JSON 括号状态机
            if self._capturing_json or self._depth > 0 or (self._pending_done is None and ch == "{" and not "".join(self._line_buf).strip()):
                self._line_buf.clear()
                emitted.extend(self._feed_json_char(ch))
                continue

            # 3. Micro-DSL 逐行模式：遇到换行立刻解析并派发（done 暂存以吸收多行续写总结）
            if ch == "\n":
                line = "".join(self._line_buf)
                self._line_buf.clear()
                emitted.extend(self._process_dsl_line(line))
            else:
                self._line_buf.append(ch)

        return emitted

    def _process_dsl_line(self, line: str) -> list[dict[str, Any]]:
        s = line.strip()
        if not s or s.startswith("```"):
            return []
        parsed = parse_dsl_line(s)
        if self._pending_done is not None:
            if parsed is None:
                # 吸收模型在 done 后换行输出的多行要点（如多只股票报价列表），避免截断
                prev = str(self._pending_done.get("reason") or "")
                self._pending_done["reason"] = s if prev in ("", "completed") else f"{prev}\n{s}"
                return []
            if parsed.get("action") == "done":
                extra = str(parsed.get("reason") or "").strip()
                prev = str(self._pending_done.get("reason") or "")
                if extra and extra != "completed":
                    self._pending_done["reason"] = extra if prev in ("", "completed") else f"{prev}\n{extra}"
                return []
            flushed = self._pending_done
            self._pending_done = None
            return [flushed, parsed]

        if parsed is None:
            return []
        if parsed.get("action") == "done":
            self._pending_done = parsed
            return []
        return [parsed]

    def flush(self) -> list[dict[str, Any]]:
        """在 SSE 流结束时冲刷最后一行未带尾换行符的 Micro-DSL 与暂存的多行 done 回答。"""
        emitted: list[dict[str, Any]] = []
        if self._tag_buf and not self._in_think:
            self._line_buf.append(self._tag_buf)
            self._tag_buf = ""
        if self._line_buf:
            line = "".join(self._line_buf)
            self._line_buf.clear()
            emitted.extend(self._process_dsl_line(line))
        if self._pending_done is not None:
            emitted.append(self._pending_done)
            self._pending_done = None
        return emitted

    def _feed_json_char(self, ch: str) -> list[dict[str, Any]]:
        emitted: list[dict[str, Any]] = []
        if self._in_string:
            if self._capturing_json:
                self._cur_buf.append(ch)
            if self._escape:
                self._escape = False
            elif ch == "\\":
                self._escape = True
            elif ch == '"':
                self._in_string = False
            return emitted

        if ch == '"':
            self._in_string = True
            if self._capturing_json:
                self._cur_buf.append(ch)
            return emitted

        if ch == "[":
            self._array_depth += 1
            if self._depth == 1 and self._capturing_json:
                prefix = "".join(self._cur_buf)
                if '"commands"' in prefix or '"actions"' in prefix:
                    self._wrapper_mode = True
                    self._capturing_json = False
                    self._cur_buf.clear()
            elif self._capturing_json:
                self._cur_buf.append(ch)
            return emitted

        if ch == "]":
            self._array_depth = max(0, self._array_depth - 1)
            if self._capturing_json:
                self._cur_buf.append(ch)
            return emitted

        if ch == "{":
            self._depth += 1
            if not self._capturing_json:
                if (not self._wrapper_mode and self._depth == 1) or (self._wrapper_mode and self._depth == 2):
                    self._capturing_json = True
                    self._capture_start_depth = self._depth
                    self._cur_buf = ["{"]
                    return emitted
            if self._capturing_json:
                self._cur_buf.append(ch)
            return emitted

        if ch == "}":
            if self._capturing_json:
                self._cur_buf.append(ch)
                if self._depth == self._capture_start_depth:
                    raw_str = "".join(self._cur_buf)
                    self._capturing_json = False
                    self._cur_buf.clear()
                    try:
                        obj = json.loads(raw_str)
                        if isinstance(obj, dict):
                            if "action" in obj or "type" in obj:
                                emitted.append(obj)
                            else:
                                for key in ("commands", "actions"):
                                    arr = obj.get(key)
                                    if isinstance(arr, list):
                                        emitted.extend(x for x in arr if isinstance(x, dict))
                    except json.JSONDecodeError:
                        pass
            self._depth = max(0, self._depth - 1)
            if self._depth == 0:
                self._wrapper_mode = False
            return emitted

        if self._capturing_json:
            self._cur_buf.append(ch)
        return emitted


@dataclasses.dataclass
class StreamEvent:
    """推理器向 Transceiver 推送的实时流事件。"""

    kind: str  # "action" | "complete"
    action: ActionCommand | None = None
    ttft_ms: float = 0.0
    first_action_ms: float | None = None
    total_ms: float = 0.0
    in_tokens: int = 0
    cached_tokens: int = 0
    out_tokens: int = 0
    decode_tps: float = 0.0
    raw_text: str = ""
    backend_model: str = ""


def _openai_msgs_to_anthropic(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    sys_parts: list[str] = []
    out: list[dict[str, Any]] = []
    for m in messages:
        role = m.get("role", "user")
        content = m.get("content", "")
        if role == "system":
            sys_parts.append(str(content))
            continue
        if isinstance(content, str):
            out.append({"role": role, "content": content})
        elif isinstance(content, list):
            blocks: list[dict[str, Any]] = []
            for p in content:
                if p.get("type") == "text":
                    blocks.append({"type": "text", "text": p.get("text", "")})
                elif p.get("type") == "image_url":
                    url = (p.get("image_url") or {}).get("url", "")
                    if url.startswith("data:") and ";base64," in url:
                        meta, data = url[5:].split(";base64,", 1)
                        blocks.append(
                            {
                                "type": "image",
                                "source": {"type": "base64", "media_type": meta or "image/jpeg", "data": data},
                            }
                        )
            out.append({"role": role, "content": blocks})
    return "\n\n".join(sys_parts), out


class QwenRealtimeClient:
    """基于 aiohttp 长连接池的 Qwen3.8-Flash-Next (Flash-SM80) 极速流式客户端。"""

    def __init__(self, cfg: LLMBackendConfig) -> None:
        self.cfg = cfg
        self._session: aiohttp.ClientSession | None = None

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(
                limit=32,
                keepalive_timeout=180.0,
                enable_cleanup_closed=True,
                ttl_dns_cache=300,
            )
            timeout = aiohttp.ClientTimeout(total=self.cfg.timeout_s, sock_connect=4.0)
            self._session = aiohttp.ClientSession(connector=connector, timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    def _build_request(self, messages: list[dict[str, Any]], max_tokens: int | None = None) -> tuple[str, dict[str, str], dict[str, Any]]:
        mt = max_tokens or self.cfg.max_tokens
        if self.cfg.protocol == "anthropic":
            url = f"{self.cfg.base_url}/v1/messages"
            headers = {
                "Content-Type": "application/json",
                "anthropic-version": "2023-06-01",
            }
            if self.cfg.api_key:
                headers["x-api-key"] = self.cfg.api_key
                headers["Authorization"] = f"Bearer {self.cfg.api_key}"
            sys_txt, anth_msgs = _openai_msgs_to_anthropic(messages)
            payload: dict[str, Any] = {
                "model": self.cfg.model,
                "max_tokens": mt,
                "stream": True,
                "temperature": self.cfg.temperature,
                "messages": anth_msgs,
            }
            if sys_txt:
                payload["system"] = sys_txt
            if self.cfg.disable_thinking:
                payload["thinking"] = {"type": "disabled"}
            return url, headers, payload

        url = f"{self.cfg.base_url}/v1/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"
            headers["x-api-key"] = self.cfg.api_key
        payload = {
            "model": self.cfg.model,
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": self.cfg.temperature,
            "max_tokens": mt,
            "messages": messages,
        }
        if self.cfg.disable_thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        return url, headers, payload

    async def prewarm(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        """执行 1-token 静默预填（用于会话静态前缀预热，以及异步影子多模态 KV 预填）。"""
        t0 = time.perf_counter()
        url, headers, payload = self._build_request(messages, max_tokens=1)
        session = await self._ensure_session()
        in_tok = cached_tok = 0
        try:
            async with session.post(url, headers=headers, json=payload) as resp:
                if resp.status >= 400:
                    err = (await resp.text())[:200]
                    return {"ok": False, "status": resp.status, "err": err, "ms": round((time.perf_counter() - t0) * 1000, 1)}
                async for raw_line in resp.content:
                    line = raw_line.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    body = line[5:].strip()
                    if not body or body == "[DONE]":
                        continue
                    try:
                        ev = json.loads(body)
                    except Exception:
                        continue
                    u = ev.get("usage") or (ev.get("message") or {}).get("usage") or {}
                    if u:
                        in_tok = int(u.get("prompt_tokens") or u.get("input_tokens") or in_tok)
                        ptd = u.get("prompt_tokens_details") or {}
                        cached_tok = int(ptd.get("cached_tokens") or u.get("cache_read_input_tokens") or cached_tok)
            return {
                "ok": True,
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "in_tokens": in_tok,
                "cached_tokens": cached_tok,
            }
        except Exception as exc:
            return {"ok": False, "err": f"{type(exc).__name__}: {exc}", "ms": round((time.perf_counter() - t0) * 1000, 1)}

    async def stream_actions(
        self,
        messages: list[dict[str, Any]],
        screen_width: int,
        screen_height: int,
        roi: ROIRect | None = None,
        ax_lookup: dict[str, tuple[int, int]] | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """发起 SSE 流式推理，每解析出一条完整动作即刻 yield，支持随时 asyncio 取消打断。"""
        url, headers, payload = self._build_request(messages, max_tokens=max_tokens)
        session = await self._ensure_session()
        extractor = StreamingActionExtractor()

        t0 = time.perf_counter()
        ttft_s: float | None = None
        first_action_s: float | None = None
        raw_parts: list[str] = []
        in_tok = cached_tok = out_tok = 0
        ret_model = self.cfg.model

        async with session.post(url, headers=headers, json=payload) as resp:
            if resp.connection and resp.connection.transport:
                sock = resp.connection.transport.get_extra_info("socket")
                if sock is not None:
                    try:
                        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except OSError:
                        pass

            if resp.status >= 400:
                body = (await resp.text())[:300]
                raise RuntimeError(f"LLM backend HTTP {resp.status}: {body}")

            async for raw_line in resp.content:
                line = raw_line.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                body = line[5:].strip()
                if not body or body == "[DONE]":
                    continue
                try:
                    ev = json.loads(body)
                except json.JSONDecodeError:
                    continue

                delta_txt = ""
                if self.cfg.protocol == "anthropic":
                    etype = ev.get("type")
                    if etype == "message_start":
                        msg = ev.get("message") or {}
                        ret_model = msg.get("model") or ret_model
                        u = msg.get("usage") or {}
                        in_tok = int(u.get("input_tokens") or in_tok)
                        cached_tok = int(u.get("cache_read_input_tokens") or cached_tok)
                    elif etype == "content_block_delta":
                        d = ev.get("delta") or {}
                        if d.get("type") == "text_delta":
                            delta_txt = d.get("text") or ""
                    elif etype == "message_delta":
                        u = ev.get("usage") or {}
                        out_tok = int(u.get("output_tokens") or out_tok)
                        cached_tok = int(u.get("cache_read_input_tokens") or cached_tok)
                else:
                    ret_model = ev.get("model") or ret_model
                    if ev.get("usage"):
                        u = ev["usage"]
                        in_tok = int(u.get("prompt_tokens") or in_tok)
                        out_tok = int(u.get("completion_tokens") or out_tok)
                        ptd = u.get("prompt_tokens_details") or {}
                        cached_tok = int(ptd.get("cached_tokens") or cached_tok)
                    for ch in ev.get("choices") or []:
                        d = ch.get("delta") or {}
                        c = d.get("content") or ""
                        if c:
                            delta_txt += c

                if delta_txt:
                    now = time.perf_counter() - t0
                    if ttft_s is None:
                        ttft_s = now
                    raw_parts.append(delta_txt)
                    for raw_obj in extractor.feed(delta_txt):
                        cmd = normalize_action(raw_obj, screen_width, screen_height, roi=roi, ax_lookup=ax_lookup)
                        if cmd is not None:
                            if first_action_s is None:
                                first_action_s = time.perf_counter() - t0
                            yield StreamEvent(
                                kind="action",
                                action=cmd,
                                ttft_ms=round((ttft_s or now) * 1000.0, 1),
                                first_action_ms=round(first_action_s * 1000.0, 1),
                                backend_model=ret_model,
                            )

        # 冲刷流末尾可能没有尾换行的最后一条 Micro-DSL 指令
        for raw_obj in extractor.flush():
            cmd = normalize_action(raw_obj, screen_width, screen_height, roi=roi, ax_lookup=ax_lookup)
            if cmd is not None:
                if first_action_s is None:
                    first_action_s = time.perf_counter() - t0
                yield StreamEvent(
                    kind="action",
                    action=cmd,
                    ttft_ms=round((ttft_s or first_action_s) * 1000.0, 1),
                    first_action_ms=round(first_action_s * 1000.0, 1),
                    backend_model=ret_model,
                )

        total_s = time.perf_counter() - t0
        ttft_final = ttft_s if ttft_s is not None else total_s
        dec_s = max(1e-4, total_s - ttft_final)
        dec_tps = round(out_tok / dec_s, 1) if out_tok > 1 else 0.0
        yield StreamEvent(
            kind="complete",
            ttft_ms=round(ttft_final * 1000.0, 1),
            first_action_ms=round(first_action_s * 1000.0, 1) if first_action_s is not None else None,
            total_ms=round(total_s * 1000.0, 1),
            in_tokens=in_tok,
            cached_tokens=cached_tok,
            out_tokens=out_tok,
            decode_tps=dec_tps,
            raw_text="".join(raw_parts).strip(),
            backend_model=ret_model,
        )
