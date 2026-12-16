"""Skydive-Cloud Edge Relay + Stateful Transceiver 全双工 HTTP/WebSocket 服务器。

对外暴露 Skydive 同款实时会话端点：
- POST /realtime/sd                  -> 会话预留 + Qwen3.8-Flash-Next 静态前缀缓存预热
- WS   /realtime/sd/{session_id}     -> 全双工低延迟二进制帧 + JSON 动作/安全/打断双通道
- POST /realtime/sd/{session_id}/step -> 单步同步调试/压测接口
- GET  /realtime/sd/{session_id}/telemetry -> 实时延迟分位数与动作速率遥测
- GET  /health                       -> 服务健康与后端配置（脱敏，绝不回传 API Key）
- GET  /                             -> 内置零依赖实时遥测控制台
"""

from __future__ import annotations

import base64
import json
import pathlib
import uuid
from typing import Any

from aiohttp import WSMsgType, web

from .config import CloudConfig
from .freefall_adapter import handle_freefall_ws
from .inference import QwenRealtimeClient
from .protocol import (
    FRAME_FLAG_FORCE_FULL,
    FRAME_FLAG_SHADOW_ONLY,
    RouteMode,
    make_envelope,
    unpack_binary_frame,
)
from .transceiver import StatefulSessionTransceiver

DASHBOARD_PATH = pathlib.Path(__file__).parent / "dashboard.html"


class SkydiveCloudServer:
    """管理多会话 StatefulSessionTransceiver 生命周期与复用上游长连接池。"""

    def __init__(
        self,
        cfg: CloudConfig,
        fast_client: QwenRealtimeClient | None = None,
        slow_client: QwenRealtimeClient | None = None,
    ) -> None:
        self.cfg = cfg
        self.fast_client = fast_client or QwenRealtimeClient(cfg.fast_backend)
        self.slow_client = slow_client or (QwenRealtimeClient(cfg.slow_backend) if cfg.slow_backend else None)
        self.sessions: dict[str, StatefulSessionTransceiver] = {}
        self.freefall_bridges: dict[str, Any] = {}

    def build_app(self) -> web.Application:
        app = web.Application(client_max_size=32 * 1024 * 1024)
        app.router.add_get("/", self.handle_dashboard)
        app.router.add_get("/health", self.handle_health)
        app.router.add_post("/realtime/sd", self.handle_reserve_session)
        app.router.add_get("/realtime/sd/{session_id}", self.handle_ws)
        app.router.add_get("/v1/session", self.handle_freefall_session)
        app.router.add_get("/v1/session/", self.handle_freefall_session)
        app.router.add_get("/mcp/observe", self.handle_mcp_observe)
        app.router.add_post("/mcp/run_task", self.handle_mcp_run_task)
        app.router.add_get("/mcp/tasks", self.handle_mcp_tasks)
        app.router.add_get("/mcp/task_status/{task_id}", self.handle_mcp_task_status)
        app.router.add_post("/mcp/act", self.handle_mcp_act)
        app.router.add_post("/mcp/stop", self.handle_mcp_stop)
        app.router.add_post("/mcp/set_mode", self.handle_mcp_set_mode)
        app.router.add_post("/realtime/sd/{session_id}/shadow", self.handle_http_shadow)
        app.router.add_post("/realtime/sd/{session_id}/step", self.handle_http_step)
        app.router.add_post("/realtime/sd/{session_id}/interrupt", self.handle_http_interrupt)
        app.router.add_get("/realtime/sd/{session_id}/telemetry", self.handle_telemetry)
        app.router.add_delete("/realtime/sd/{session_id}", self.handle_delete_session)
        app.on_shutdown.append(self.on_shutdown)
        return app

    async def on_shutdown(self, _app: web.Application) -> None:
        for sess in list(self.sessions.values()):
            await sess.close()
        self.sessions.clear()
        await self.fast_client.close()
        if self.slow_client is not None:
            await self.slow_client.close()

    async def handle_dashboard(self, _request: web.Request) -> web.Response:
        if DASHBOARD_PATH.is_file():
            return web.Response(text=DASHBOARD_PATH.read_text(encoding="utf-8"), content_type="text/html")
        return web.Response(text="Skydive-Cloud Running. POST /realtime/sd to reserve a session.")

    async def handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {
                "status": "ok",
                "active_sessions": len(self.sessions),
                "freefall_clients": len(self.freefall_bridges),
                "fast_backend": {
                    "model": self.cfg.fast_backend.model,
                    "protocol": self.cfg.fast_backend.protocol,
                    "disable_thinking": self.cfg.fast_backend.disable_thinking,
                },
                "slow_backend": (
                    {"model": self.cfg.slow_backend.model, "protocol": self.cfg.slow_backend.protocol}
                    if self.cfg.slow_backend
                    else None
                ),
                "safety_enabled": self.cfg.safety.enabled,
                "ax_fastpath_enabled": self.cfg.perception.ax_fastpath_enabled,
            }
        )

    async def handle_reserve_session(self, request: web.Request) -> web.Response:
        """Skydive POST /realtime/sd：创建有状态会话并立刻预热静态前缀 KV Cache。"""
        try:
            body = await request.json() if request.can_read_body else {}
        except Exception:
            body = {}

        session_id = str(body.get("session_id") or f"sd_{uuid.uuid4().hex[:12]}")
        screen_w = int(body.get("screen_width") or self.cfg.perception.full_max_width)
        screen_h = int(body.get("screen_height") or self.cfg.perception.full_max_height)
        goal = str(body.get("goal") or "")
        do_prewarm = bool(body.get("prewarm", self.cfg.prewarm_on_reserve))

        if session_id in self.sessions:
            await self.sessions[session_id].close()

        sess = StatefulSessionTransceiver(
            session_id=session_id,
            cfg=self.cfg,
            fast_client=self.fast_client,
            slow_client=self.slow_client,
            screen_width=screen_w,
            screen_height=screen_h,
        )
        if goal:
            sess.set_goal(goal)
        self.sessions[session_id] = sess

        prewarm_res = await sess.prewarm() if do_prewarm else {"ok": True, "skipped": True, "ms": 0.0}
        scheme = "wss" if request.secure else "ws"
        host = request.host or f"{self.cfg.host}:{self.cfg.port}"

        return web.json_response(
            {
                "type": "skydive",
                "session_id": session_id,
                "reservation_id": sess.reservation_id,
                "epoch_id": sess.epoch_id,
                "ws_url": f"{scheme}://{host}/realtime/sd/{session_id}",
                "telemetry_url": f"/realtime/sd/{session_id}/telemetry",
                "model": self.cfg.fast_backend.model,
                "prewarm": prewarm_res,
            },
            status=201,
        )

    async def handle_freefall_session(self, request: web.Request) -> web.StreamResponse:
        """Freefall 原生客户端（macOS Swift / Windows & Linux Rust）`/v1/session` 兼容入口。"""
        return await handle_freefall_ws(self, request)

    async def handle_ws(self, request: web.Request) -> web.StreamResponse:
        """全双工 WebSocket：二进制帧直传（免 Base64）+ Skydive JSON 事件通道。"""
        session_id = request.match_info["session_id"]
        sess = self.sessions.get(session_id)
        if sess is None:
            return web.json_response({"error": f"Unknown session_id: {session_id}"}, status=404)

        ws = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024, heartbeat=20.0)
        await ws.prepare(request)

        async def _emit(msg: dict[str, Any]) -> None:
            if not ws.closed:
                await ws.send_json(msg)

        sess.attach_emitter(_emit)
        sess.start_background_loop()
        await _emit(
            make_envelope(
                "session.ready",
                session_id,
                sess.epoch_id,
                reservation_id=sess.reservation_id,
                state=sess.state.value,
                model=self.cfg.fast_backend.model,
            )
        )

        try:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    try:
                        flags, seq, width, height, _ts_ms, payload = unpack_binary_frame(msg.data)
                    except ValueError as exc:
                        await _emit(make_envelope("session.error", session_id, sess.epoch_id, error=str(exc)))
                        continue
                    if flags & FRAME_FLAG_SHADOW_ONLY:
                        sess.submit_shadow_frame(
                            frame_bytes=payload,
                            frame_seq=seq,
                            screen_width=width or sess.screen_width,
                            screen_height=height or sess.screen_height,
                            force_full=bool(flags & FRAME_FLAG_FORCE_FULL),
                        )
                    else:
                        sess.submit_observation(
                            frame_bytes=payload,
                            frame_seq=seq,
                            screen_width=width or sess.screen_width,
                            screen_height=height or sess.screen_height,
                            force_full=bool(flags & FRAME_FLAG_FORCE_FULL),
                        )
                elif msg.type == WSMsgType.TEXT:
                    try:
                        obj = json.loads(msg.data)
                    except json.JSONDecodeError:
                        await _emit(make_envelope("session.error", session_id, sess.epoch_id, error="Malformed JSON"))
                        continue
                    await self._handle_ws_json(sess, obj, _emit)
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            sess.attach_emitter(None)
        return ws

    async def _handle_ws_json(self, sess: StatefulSessionTransceiver, obj: dict[str, Any], emit) -> None:
        etype = str(obj.get("type") or "")
        if etype == "session.goal":
            sess.set_goal(str(obj.get("goal") or ""), reset_ledger=bool(obj.get("reset", False)))
            await emit(make_envelope("session.goal.ack", sess.session_id, sess.epoch_id, goal=sess.context.goal))
            if obj.get("trigger_step"):
                sess.submit_observation(
                    frame_bytes=None,
                    frame_seq=int(obj.get("seq") or 0),
                    use_shadow=bool(obj.get("use_shadow", True)),
                    extra_instruction=str(obj.get("note") or ""),
                )
        elif etype == "computer.trigger":
            if obj.get("goal"):
                sess.set_goal(str(obj["goal"]), reset_ledger=bool(obj.get("reset", False)))
            sess.submit_observation(
                frame_bytes=None,
                frame_seq=int(obj.get("seq") or 0),
                use_shadow=bool(obj.get("use_shadow", True)),
                extra_instruction=str(obj.get("note") or ""),
            )
        elif etype == "computer.frame.shadow":
            raw_b64 = obj.get("image_b64")
            if raw_b64:
                sess.submit_shadow_frame(
                    frame_bytes=base64.b64decode(raw_b64),
                    frame_seq=int(obj.get("seq") or 0),
                    screen_width=int(obj.get("width") or sess.screen_width),
                    screen_height=int(obj.get("height") or sess.screen_height),
                    ax_snapshot=obj.get("ax"),
                    force_full=bool(obj.get("force_full", True)),
                )
        elif etype == "computer.ax.diff":
            ax = obj.get("ax") or {}
            if isinstance(ax, dict):
                sess.update_ax(ax)
            if obj.get("trigger_step"):
                sess.submit_observation(
                    frame_bytes=None,
                    frame_seq=int(obj.get("seq") or 0),
                    ax_snapshot=ax if isinstance(ax, dict) else None,
                    force_route=RouteMode.AX_ONLY,
                    extra_instruction=str(obj.get("note") or ""),
                )
        elif etype == "computer.frame":
            # 兼容 JSON Base64 帧上传（便于浏览器控制台直接联调）
            raw_b64 = obj.get("image_b64")
            frame_bytes = base64.b64decode(raw_b64) if raw_b64 else None
            route_val = obj.get("force_route")
            f_route = RouteMode(route_val) if route_val in {r.value for r in RouteMode} else None
            sess.submit_observation(
                frame_bytes=frame_bytes,
                frame_seq=int(obj.get("seq") or 0),
                screen_width=int(obj.get("width") or sess.screen_width),
                screen_height=int(obj.get("height") or sess.screen_height),
                ax_snapshot=obj.get("ax"),
                force_full=bool(obj.get("force_full", False)),
                force_route=f_route,
                extra_instruction=str(obj.get("note") or ""),
            )
        elif etype == "computer.command.results":
            cid = str(obj.get("command_id") or "")
            if cid:
                sess.record_command_result(cid, bool(obj.get("ok", True)), str(obj.get("note") or ""))
        elif etype == "computer.safety.decision":
            cid = str(obj.get("command_id") or "")
            ok = sess.resolve_safety(cid, bool(obj.get("approved", False)))
            await emit(make_envelope("computer.safety.decision.ack", sess.session_id, sess.epoch_id, command_id=cid, resolved=ok))
        elif etype == "computer.interrupt":
            await sess.interrupt(
                reason=str(obj.get("reason") or "user_barge_in"),
                takeover=bool(obj.get("takeover", True)),
            )
        elif etype == "session.resume":
            sess.resume()
            await emit(make_envelope("session.resumed", sess.session_id, sess.epoch_id, state=sess.state.value))
        elif etype == "session.telemetry.get":
            await emit(make_envelope("session.telemetry", sess.session_id, sess.epoch_id, summary=sess.telemetry_summary()))

    async def handle_http_shadow(self, request: web.Request) -> web.Response:
        """同步/异步触发后台影子多模态 KV 预填（64-Token 对齐，锁死全部视觉 KV）。"""
        session_id = request.match_info["session_id"]
        sess = self.sessions.get(session_id)
        if sess is None:
            return web.json_response({"error": f"Unknown session_id: {session_id}"}, status=404)
        body = await request.json()
        raw_b64 = body.get("image_b64")
        if not raw_b64:
            return web.json_response({"error": "image_b64 required"}, status=400)
        info = await sess.shadow_observe(
            frame_bytes=base64.b64decode(raw_b64),
            frame_seq=int(body.get("seq") or 0),
            screen_width=int(body.get("width") or sess.screen_width),
            screen_height=int(body.get("height") or sess.screen_height),
            ax_snapshot=body.get("ax"),
            force_full=bool(body.get("force_full", True)),
        )
        return web.json_response(info)

    async def handle_http_step(self, request: web.Request) -> web.Response:
        """同步单步调试与自动化压测端点。"""
        session_id = request.match_info["session_id"]
        sess = self.sessions.get(session_id)
        if sess is None:
            return web.json_response({"error": f"Unknown session_id: {session_id}"}, status=404)

        body = await request.json()
        if body.get("goal"):
            sess.set_goal(str(body["goal"]), reset_ledger=bool(body.get("reset", False)))

        frame_bytes = base64.b64decode(body["image_b64"]) if body.get("image_b64") else None
        route_val = body.get("force_route")
        f_route = RouteMode(route_val) if route_val in {r.value for r in RouteMode} else None

        res = await sess.run_step(
            frame_bytes=frame_bytes,
            frame_seq=int(body.get("seq") or 0),
            screen_width=int(body.get("width") or sess.screen_width),
            screen_height=int(body.get("height") or sess.screen_height),
            ax_snapshot=body.get("ax"),
            force_full=bool(body.get("force_full", False)),
            force_route=f_route,
            use_shadow=bool(body.get("use_shadow", False)),
            extra_instruction=str(body.get("note") or ""),
            allow_skip_static=bool(body.get("allow_skip_static", False)),
        )
        return web.json_response(res)

    async def handle_http_interrupt(self, request: web.Request) -> web.Response:
        session_id = request.match_info["session_id"]
        sess = self.sessions.get(session_id)
        if sess is None:
            return web.json_response({"error": f"Unknown session_id: {session_id}"}, status=404)
        body = await request.json() if request.can_read_body else {}
        epoch = await sess.interrupt(reason=str(body.get("reason") or "http_interrupt"), takeover=bool(body.get("takeover", True)))
        return web.json_response({"status": "interrupted", "epoch_id": epoch, "state": sess.state.value})

    async def handle_telemetry(self, request: web.Request) -> web.Response:
        session_id = request.match_info["session_id"]
        sess = self.sessions.get(session_id)
        if sess is None:
            return web.json_response({"error": f"Unknown session_id: {session_id}"}, status=404)
        return web.json_response(sess.telemetry_summary())

    async def handle_delete_session(self, request: web.Request) -> web.Response:
        session_id = request.match_info["session_id"]
        sess = self.sessions.pop(session_id, None)
        if sess is None:
            return web.json_response({"error": f"Unknown session_id: {session_id}"}, status=404)
        await sess.close()
        return web.json_response({"status": "deleted", "session_id": session_id})

    # ---- 本地 Loopback MCP 控制接口（供 skydive_cloud.mcp_server / Claude Code / Codex / Cursor 调用） ----

    @staticmethod
    def _ensure_loopback(request: web.Request) -> web.Response | None:
        remote = (request.remote or "").strip()
        if remote and remote not in ("127.0.0.1", "::1", "localhost"):
            return web.json_response({"error": "MCP control endpoints only accept loopback requests"}, status=403)
        return None

    def _active_freefall_bridge(self) -> Any | None:
        bridges = [b for b in self.freefall_bridges.values() if not b._closed and not b.ws.closed]
        if not bridges:
            return None
        # 优先选择已经收到屏幕帧且最近活跃的客户端连接
        with_frame = [b for b in bridges if b.latest_frame is not None]
        return (with_frame[-1] if with_frame else bridges[-1])

    async def handle_mcp_observe(self, request: web.Request) -> web.Response:
        denied = self._ensure_loopback(request)
        if denied is not None:
            return denied
        bridge = self._active_freefall_bridge()
        if bridge is None:
            return web.json_response({"error": "No Freefall desktop client connected to /v1/session"}, status=503)
        if request.query.get("refresh_ax") != "0":
            target_app = (request.query.get("app") or "").strip() or None
            await bridge.query_ax(app=target_app, timeout_s=0.6)
        return web.json_response(bridge.observe_snapshot())

    async def handle_mcp_run_task(self, request: web.Request) -> web.Response:
        denied = self._ensure_loopback(request)
        if denied is not None:
            return denied
        bridge = self._active_freefall_bridge()
        if bridge is None:
            return web.json_response({"error": "No Freefall desktop client connected to /v1/session"}, status=503)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("JSON body must be an object")
            res = await bridge.run_task_mcp(
                str(body.get("text") or ""),
                mode=body.get("mode"),
                wait=bool(body.get("wait", True)),
                timeout_s=float(body.get("timeout_s") or 45.0),
            )
            return web.json_response(res)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            return web.json_response({"error": f"Invalid request: {exc}"}, status=400)

    async def handle_mcp_tasks(self, request: web.Request) -> web.Response:
        denied = self._ensure_loopback(request)
        if denied is not None:
            return denied
        bridge = self._active_freefall_bridge()
        if bridge is None:
            return web.json_response({"error": "No Freefall desktop client connected to /v1/session"}, status=503)
        return web.json_response({"session_id": bridge.session_id, "tasks": bridge.list_tasks()})

    async def handle_mcp_task_status(self, request: web.Request) -> web.Response:
        denied = self._ensure_loopback(request)
        if denied is not None:
            return denied
        bridge = self._active_freefall_bridge()
        if bridge is None:
            return web.json_response({"error": "No Freefall desktop client connected to /v1/session"}, status=503)
        tid = request.match_info["task_id"]
        rec = bridge.get_task(tid)
        if rec is None:
            return web.json_response({"error": f"Unknown task_id: {tid}"}, status=404)
        return web.json_response(rec)

    async def handle_mcp_act(self, request: web.Request) -> web.Response:
        denied = self._ensure_loopback(request)
        if denied is not None:
            return denied
        bridge = self._active_freefall_bridge()
        if bridge is None:
            return web.json_response({"error": "No Freefall desktop client connected to /v1/session"}, status=503)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("JSON body must be an object")
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            return web.json_response({"error": f"Invalid JSON body: {exc}"}, status=400)
        lines = body.get("lines")
        if not isinstance(lines, list):
            return web.json_response({"error": "lines must be a list of command strings"}, status=400)
        res = await bridge.act_lines_mcp([str(x) for x in lines])
        return web.json_response({"session_id": bridge.session_id, "results": res})

    async def handle_mcp_stop(self, request: web.Request) -> web.Response:
        denied = self._ensure_loopback(request)
        if denied is not None:
            return denied
        bridge = self._active_freefall_bridge()
        if bridge is None:
            return web.json_response({"error": "No Freefall desktop client connected to /v1/session"}, status=503)
        await bridge.cancel_active_task(reason="mcp_stop", paused=False)
        return web.json_response({"session_id": bridge.session_id, "status": "stopped"})

    async def handle_mcp_set_mode(self, request: web.Request) -> web.Response:
        denied = self._ensure_loopback(request)
        if denied is not None:
            return denied
        bridge = self._active_freefall_bridge()
        if bridge is None:
            return web.json_response({"error": "No Freefall desktop client connected to /v1/session"}, status=503)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("JSON body must be an object")
            res = bridge.set_mode_mcp(str(body.get("mode") or ""))
            return web.json_response(res)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            return web.json_response({"error": f"Invalid request: {exc}"}, status=400)
