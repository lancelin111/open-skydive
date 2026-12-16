"""Skydive 云端有状态会话收发器（Stateful Transceiver）。

单会话独立状态机：
- 1-slot Latest-Frame-Wins 邮箱（旧帧即时覆盖丢弃，零积压排队）
- 边解码边护栏边派发（单条动作 `}` 闭合即走 <0.5ms 安全检查并立刻下发）
- 真实 Barge-In 打断（epoch_id 栅栏 + asyncio 实时取消在途 SSE 流）
- 全链路毫秒级遥测账本（prep / ttft / first_action / wall / safety / cached_tokens / APM）
"""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import statistics
import time
import uuid
from typing import Any, Awaitable, Callable

from .config import CloudConfig
from .context import PrefixPreservingContext
from .inference import QwenRealtimeClient
from .perception import PreparedObservation, VisualTransceiver
from .protocol import ActionCommand, GuardianState, RouteMode, make_envelope
from .safety import GuardianSafetyGate

EmitCallback = Callable[[dict[str, Any]], Awaitable[None]]


@dataclasses.dataclass
class PendingObservationInput:
    """最新一帧待消费槽位（Latest-Frame-Wins）。"""

    frame_bytes: bytes | None
    frame_seq: int
    screen_width: int
    screen_height: int
    ax_snapshot: dict[str, Any] | None = None
    force_full: bool = False
    force_route: RouteMode | None = None
    use_shadow: bool = False
    extra_instruction: str = ""
    enqueued_at: float = dataclasses.field(default_factory=time.perf_counter)


@dataclasses.dataclass
class StepMetrics:
    step: int
    epoch_id: int
    route: str
    backend_model: str
    prep_ms: float
    ttft_ms: float
    first_action_ms: float | None
    wall_ms: float
    safety_ms: float
    in_tokens: int
    cached_tokens: int
    out_tokens: int
    decode_tps: float
    actions_dispatched: int
    actions_held: int
    changed_ratio: float
    ts_ms: int = dataclasses.field(default_factory=lambda: int(time.time() * 1000))

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class StatefulSessionTransceiver:
    """对标 OpenAI Skydive Stateful Transceiver 的单会话实时执行引擎。"""

    def __init__(
        self,
        session_id: str,
        cfg: CloudConfig,
        fast_client: QwenRealtimeClient,
        slow_client: QwenRealtimeClient | None = None,
        screen_width: int = 1280,
        screen_height: int = 720,
    ) -> None:
        self.session_id = session_id
        self.reservation_id = f"res_{uuid.uuid4().hex[:12]}"
        self.cfg = cfg
        self.fast_client = fast_client
        self.slow_client = slow_client
        self.screen_width = screen_width
        self.screen_height = screen_height

        self.created_at = time.time()
        self.state = GuardianState.IDLE
        self.epoch_id = 1

        self.perception = VisualTransceiver(cfg.perception)
        self.context = PrefixPreservingContext(
            max_history=cfg.max_history_entries,
            stall_threshold=cfg.stall_upgrade_threshold,
            output_format=cfg.output_format,
            session_id=session_id,
        )
        self.safety = GuardianSafetyGate(cfg.safety)

        # 最新帧单槽邮箱 + 后台反应循环 + 影子多模态 KV 预填状态
        self._latest_ax: dict[str, Any] | None = None
        self._pending: PendingObservationInput | None = None
        self._frame_event = asyncio.Event()
        self._step_lock = asyncio.Lock()
        self._active_task: asyncio.Task[Any] | None = None
        self._loop_task: asyncio.Task[Any] | None = None
        self._shadow_obs: PreparedObservation | None = None
        self._shadow_step_count: int = -1
        self._shadow_task: asyncio.Task[Any] | None = None
        self._closed = False

        # 安全审批挂起表: command_id -> Future[bool]
        self._safety_waiters: dict[str, asyncio.Future[bool]] = {}
        # 端侧动作执行结果缓存: command_id -> note
        self._command_results: dict[str, tuple[bool, str]] = {}

        # 下行推送回调（WebSocket 挂载后生效）
        self._emit: EmitCallback | None = None

        # 遥测统计
        self.prewarm_info: dict[str, Any] | None = None
        self.frames_received: int = 0
        self.frames_dropped: int = 0
        self.frames_skipped_static: int = 0
        self.shadow_prefills: int = 0
        self.shadow_kv_reuses: int = 0
        self.barge_ins: int = 0
        self.safety_holds: int = 0
        self.total_actions_dispatched: int = 0
        self.metrics_history: collections.deque[StepMetrics] = collections.deque(maxlen=200)

    def attach_emitter(self, emitter: EmitCallback | None) -> None:
        self._emit = emitter

    async def _send(self, event_type: str, **payload: Any) -> None:
        if self._emit is not None:
            env = make_envelope(event_type, self.session_id, self.epoch_id, **payload)
            await self._emit(env)

    async def prewarm(self) -> dict[str, Any]:
        """预留期执行静态前缀 1-token 预热，确保用户首帧直击 Prefix Cache。"""
        if not self.cfg.prewarm_on_reserve:
            self.prewarm_info = {"ok": True, "skipped": True, "ms": 0.0}
            return self.prewarm_info
        msgs = self.context.build_prewarm_messages()
        self.prewarm_info = await self.fast_client.prewarm(msgs)
        return self.prewarm_info

    def set_goal(self, goal: str, reset_ledger: bool = False) -> None:
        self.context.set_goal(goal, reset_ledger=reset_ledger)
        if reset_ledger:
            self.perception.reset()
            self._shadow_obs = None
            self._shadow_step_count = -1
        if self.state == GuardianState.USER_TAKEOVER:
            self.state = GuardianState.IDLE

    async def shadow_observe(
        self,
        frame_bytes: bytes,
        frame_seq: int = 0,
        screen_width: int | None = None,
        screen_height: int | None = None,
        ax_snapshot: dict[str, Any] | None = None,
        force_full: bool = True,
        force_route: RouteMode | None = None,
    ) -> dict[str, Any]:
        """后台异步影子多模态 KV 预填：趁界面静置或用户说话间隙，提前把整帧视觉 KV 算进 GPU HBM。

        随后用户指令到达时复用同一份 PreparedObservation，64-Token 对齐桥接保证 100% 视觉 KV 命中，
        将 720p 全屏触发延迟压至 ~126-141ms！
        """
        sw = screen_width or self.screen_width
        sh = screen_height or self.screen_height
        ax_use = ax_snapshot if ax_snapshot is not None else self._latest_ax
        obs = self.perception.process_frame(
            frame_bytes=frame_bytes,
            frame_seq=frame_seq,
            ax_snapshot=ax_use,
            screen_width=sw,
            screen_height=sh,
            force_full=force_full,
            force_route=force_route,
        )
        shadow_msgs = self.context.build_shadow_observe_messages(obs)
        res = await self.fast_client.prewarm(shadow_msgs)
        if res.get("ok"):
            self._shadow_obs = obs
            self._shadow_step_count = self.context.step_count
            self.shadow_prefills += 1
        info = {
            "ok": bool(res.get("ok")),
            "route": obs.route.value,
            "frame_seq": frame_seq,
            "frame_hash": obs.frame_hash,
            "prep_ms": obs.prep_ms,
            "prefill_ms": res.get("ms", 0.0),
            "in_tokens": res.get("in_tokens", 0),
            "cached_tokens": res.get("cached_tokens", 0),
        }
        await self._send("computer.shadow.ready", shadow=info)
        return info

    def submit_shadow_frame(
        self,
        frame_bytes: bytes,
        frame_seq: int = 0,
        screen_width: int | None = None,
        screen_height: int | None = None,
        ax_snapshot: dict[str, Any] | None = None,
        force_full: bool = True,
        force_route: RouteMode | None = None,
    ) -> None:
        """非阻塞提交后台影子预填帧（新帧覆盖旧在途影子预填，绝不阻塞 WS 接收循环）。"""
        if ax_snapshot is not None:
            self._latest_ax = ax_snapshot
        if self._shadow_task is not None and not self._shadow_task.done():
            self._shadow_task.cancel()
        self._shadow_task = asyncio.create_task(
            self.shadow_observe(
                frame_bytes=frame_bytes,
                frame_seq=frame_seq,
                screen_width=screen_width,
                screen_height=screen_height,
                ax_snapshot=ax_snapshot,
                force_full=force_full,
                force_route=force_route,
            ),
            name=f"skydive-shadow-{self.session_id}-{frame_seq}",
        )

    def update_ax(self, ax_snapshot: dict[str, Any]) -> None:
        self._latest_ax = ax_snapshot

    def record_command_result(self, command_id: str, ok: bool, note: str = "") -> None:
        self._command_results[command_id] = (ok, note or ("ok" if ok else "failed"))

    def resolve_safety(self, command_id: str, approved: bool) -> bool:
        fut = self._safety_waiters.pop(command_id, None)
        if fut is not None and not fut.done():
            fut.set_result(bool(approved))
            return True
        return False

    async def interrupt(self, reason: str = "user_takeover", takeover: bool = True) -> int:
        """真实 Barge-In 打断：原子递增 epoch_id、即刻取消在途 SSE 流与待审批安全门。"""
        self.epoch_id += 1
        self.barge_ins += 1
        self._pending = None
        if takeover:
            self.state = GuardianState.USER_TAKEOVER
        else:
            self.state = GuardianState.IDLE

        # 取消所有正在等待用户审批的 Guardian Future
        for cid, fut in list(self._safety_waiters.items()):
            if not fut.done():
                fut.set_result(False)
            self._safety_waiters.pop(cid, None)

        # 立刻取消在途 LLM 推理任务
        if self._active_task is not None and not self._active_task.done():
            self._active_task.cancel()
            try:
                await self._active_task
            except (asyncio.CancelledError, Exception):
                pass

        await self._send("computer.interrupted", reason=reason, state=self.state.value)
        return self.epoch_id

    def resume(self) -> None:
        if self.state == GuardianState.USER_TAKEOVER:
            self.state = GuardianState.IDLE

    def submit_observation(
        self,
        frame_bytes: bytes | None,
        frame_seq: int,
        screen_width: int | None = None,
        screen_height: int | None = None,
        ax_snapshot: dict[str, Any] | None = None,
        force_full: bool = False,
        force_route: RouteMode | None = None,
        use_shadow: bool = False,
        extra_instruction: str = "",
    ) -> bool:
        """向 1-slot 最新帧邮箱投递一帧（若旧帧尚未被消费，直接覆盖丢弃）。"""
        self.frames_received += 1
        if ax_snapshot is not None:
            self._latest_ax = ax_snapshot
        if self.state == GuardianState.USER_TAKEOVER:
            self.frames_dropped += 1
            return False
        if self._pending is not None:
            self.frames_dropped += 1
        self._pending = PendingObservationInput(
            frame_bytes=frame_bytes,
            frame_seq=frame_seq,
            screen_width=screen_width or self.screen_width,
            screen_height=screen_height or self.screen_height,
            ax_snapshot=ax_snapshot if ax_snapshot is not None else self._latest_ax,
            force_full=force_full,
            force_route=force_route,
            use_shadow=use_shadow,
            extra_instruction=extra_instruction,
        )
        self._frame_event.set()
        return True

    def start_background_loop(self) -> None:
        if self._loop_task is None or self._loop_task.done():
            self._loop_task = asyncio.create_task(self._reaction_loop(), name=f"skydive-loop-{self.session_id}")

    async def close(self) -> None:
        self._closed = True
        self._frame_event.set()
        if self._shadow_task is not None and not self._shadow_task.done():
            self._shadow_task.cancel()
        if self._active_task is not None and not self._active_task.done():
            self._active_task.cancel()
        if self._loop_task is not None and not self._loop_task.done():
            self._loop_task.cancel()
            try:
                await self._loop_task
            except (asyncio.CancelledError, Exception):
                pass
        for fut in self._safety_waiters.values():
            if not fut.done():
                fut.set_result(False)
        self._safety_waiters.clear()

    async def _reaction_loop(self) -> None:
        """持续监听最新帧邮箱的云端反应循环。"""
        while not self._closed:
            await self._frame_event.wait()
            self._frame_event.clear()
            while not self._closed and self._pending is not None:
                if self.state == GuardianState.USER_TAKEOVER:
                    self._pending = None
                    break
                item = self._pending
                self._pending = None
                try:
                    await self.run_step(
                        frame_bytes=item.frame_bytes,
                        frame_seq=item.frame_seq,
                        screen_width=item.screen_width,
                        screen_height=item.screen_height,
                        ax_snapshot=item.ax_snapshot,
                        force_full=item.force_full,
                        force_route=item.force_route,
                        use_shadow=item.use_shadow,
                        extra_instruction=item.extra_instruction,
                        allow_skip_static=not item.use_shadow,
                    )
                except asyncio.CancelledError:
                    if self._closed:
                        return
                except Exception as exc:
                    self.state = GuardianState.IDLE
                    await self._send("session.error", error=f"{type(exc).__name__}: {exc}")

    async def run_step(
        self,
        frame_bytes: bytes | None = None,
        frame_seq: int = 0,
        screen_width: int | None = None,
        screen_height: int | None = None,
        ax_snapshot: dict[str, Any] | None = None,
        force_full: bool = False,
        force_route: RouteMode | None = None,
        use_shadow: bool = False,
        extra_instruction: str = "",
        allow_skip_static: bool = False,
    ) -> dict[str, Any]:
        """执行单次端到端云端观测 -> 路由 -> 流式推理 -> 护栏 -> 派发闭环。"""
        if self.state == GuardianState.USER_TAKEOVER:
            return {"status": "user_takeover", "epoch_id": self.epoch_id, "commands": []}

        # 若后台影子预填刚在途，先轻量汇合确保 GPU KV 快照落盘后再命中
        if use_shadow and self._shadow_task is not None and not self._shadow_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._shadow_task), timeout=1.5)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                pass

        async with self._step_lock:
            my_epoch = self.epoch_id
            sw = screen_width or self.screen_width
            sh = screen_height or self.screen_height
            ax_use = ax_snapshot if ax_snapshot is not None else self._latest_ax

            self.state = GuardianState.OBSERVING
            reused_shadow = False
            shadow_valid = (
                self._shadow_obs is not None
                and self._shadow_step_count == self.context.step_count
            )
            if use_shadow and frame_bytes is None and shadow_valid and self._shadow_obs is not None:
                obs = self._shadow_obs
                reused_shadow = True
                self.shadow_kv_reuses += 1
            else:
                obs = self.perception.process_frame(
                    frame_bytes=frame_bytes,
                    frame_seq=frame_seq,
                    ax_snapshot=ax_use,
                    screen_width=sw,
                    screen_height=sh,
                    force_full=force_full,
                    force_route=force_route,
                    allow_skip_static=allow_skip_static,
                )
                # 仅当同一步内收到字节级完全一致的帧且未显式指定其他路由时，复用影子载荷直击 GPU 视觉 KV Cache
                if (
                    shadow_valid
                    and self._shadow_obs is not None
                    and (force_route is None or force_route == self._shadow_obs.route)
                    and obs.image_b64 is not None
                    and obs.content_digest
                    and obs.content_digest == self._shadow_obs.content_digest
                    and obs.ax_summary == self._shadow_obs.ax_summary
                ):
                    obs = self._shadow_obs
                    reused_shadow = True
                    self.shadow_kv_reuses += 1

            if obs.route == RouteMode.SKIP_STATIC:
                self.frames_skipped_static += 1
                self.state = GuardianState.IDLE
                return {"status": "skipped_static", "route": obs.route.value, "prep_ms": obs.prep_ms, "commands": []}

            # 卡死检测与阶梯升档（AX/ROI -> 540p -> 720p -> 可选慢脑接管）
            stalled = self.context.update_stall_state(obs)
            client = self.fast_client
            if stalled and frame_bytes is not None and not reused_shadow:
                if self.slow_client is not None and obs.route == RouteMode.FULL_720P:
                    obs = self.perception.process_frame(
                        frame_bytes=frame_bytes,
                        frame_seq=frame_seq,
                        ax_snapshot=ax_use,
                        screen_width=sw,
                        screen_height=sh,
                        force_route=RouteMode.SLOW_RECOVERY,
                    )
                    client = self.slow_client
                elif obs.route in (RouteMode.AX_ONLY, RouteMode.ROI_512, RouteMode.COARSE_384P):
                    obs = self.perception.process_frame(
                        frame_bytes=frame_bytes,
                        frame_seq=frame_seq,
                        ax_snapshot=ax_use,
                        screen_width=sw,
                        screen_height=sh,
                        force_route=RouteMode.MEDIUM_540P,
                    )
                elif obs.route == RouteMode.MEDIUM_540P:
                    obs = self.perception.process_frame(
                        frame_bytes=frame_bytes,
                        frame_seq=frame_seq,
                        ax_snapshot=ax_use,
                        screen_width=sw,
                        screen_height=sh,
                        force_full=True,
                    )

            messages = self.context.build_messages(obs, extra_instruction=extra_instruction)
            self.state = GuardianState.PLANNING

            task = asyncio.create_task(
                self._execute_streaming_inference(
                    client, obs, messages, ax_use, my_epoch, reused_shadow=reused_shadow
                ),
                name=f"skydive-infer-{self.session_id}-{my_epoch}",
            )
            self._active_task = task
            try:
                return await task
            except asyncio.CancelledError:
                self.state = GuardianState.USER_TAKEOVER if self.state == GuardianState.USER_TAKEOVER else GuardianState.IDLE
                return {"status": "interrupted", "epoch_id": self.epoch_id, "commands": []}
            finally:
                if self._active_task is task:
                    self._active_task = None

    async def _execute_streaming_inference(
        self,
        client: QwenRealtimeClient,
        obs: PreparedObservation,
        messages: list[dict[str, Any]],
        ax_snapshot: dict[str, Any] | None,
        my_epoch: int,
        reused_shadow: bool = False,
    ) -> dict[str, Any]:
        t_step0 = time.perf_counter()
        dispatched: list[ActionCommand] = []
        held_count = 0
        safety_total_ms = 0.0
        ttft_ms = 0.0
        first_action_ms: float | None = None
        in_tok = cached_tok = out_tok = 0
        dec_tps = 0.0
        raw_text = ""
        backend_model = client.cfg.model

        async for ev in client.stream_actions(
            messages=messages,
            screen_width=obs.screen_width,
            screen_height=obs.screen_height,
            roi=obs.roi,
            ax_lookup=obs.ax_lookup,
        ):
            if my_epoch != self.epoch_id:
                return {"status": "stale_epoch_dropped", "epoch_id": self.epoch_id, "commands": []}

            if ev.kind == "action" and ev.action is not None:
                cmd = ev.action
                ttft_ms = ev.ttft_ms
                if first_action_ms is None:
                    first_action_ms = ev.first_action_ms
                backend_model = ev.backend_model

                verdict = self.safety.evaluate(cmd, ax_snapshot, obs.screen_width, obs.screen_height)
                safety_total_ms += verdict.eval_ms

                if verdict.approved:
                    self.state = GuardianState.ACTING
                    dispatched.append(cmd)
                    self.total_actions_dispatched += 1
                    await self._send(
                        "computer.commands",
                        commands=[cmd.to_wire()],
                        route=obs.route.value,
                        streaming_index=len(dispatched) - 1,
                        safety=verdict.to_wire(),
                    )
                elif verdict.requires_confirmation:
                    held_count += 1
                    self.safety_holds += 1
                    self.state = GuardianState.GUARDIAN_HOLD
                    await self._send(
                        "computer.safety.started",
                        command=cmd.to_wire(),
                        verdict=verdict.to_wire(),
                    )
                    # 若挂了实时前端（WebSocket），等待端侧审批；无 WS 连接时（如 HTTP 单步）直接上报拦截
                    approved = False
                    if self._emit is not None:
                        fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
                        self._safety_waiters[cmd.command_id] = fut
                        try:
                            approved = await asyncio.wait_for(fut, timeout=self.cfg.safety.confirm_timeout_s)
                        except asyncio.TimeoutError:
                            approved = False
                        finally:
                            self._safety_waiters.pop(cmd.command_id, None)

                    await self._send(
                        "computer.safety.finished",
                        command_id=cmd.command_id,
                        approved=approved,
                        risk_level=verdict.risk_level,
                    )
                    if approved and my_epoch == self.epoch_id:
                        self.state = GuardianState.ACTING
                        dispatched.append(cmd)
                        self.total_actions_dispatched += 1
                        await self._send(
                            "computer.commands",
                            commands=[cmd.to_wire()],
                            route=obs.route.value,
                            streaming_index=len(dispatched) - 1,
                            safety={**verdict.to_wire(), "approved": True, "user_confirmed": True},
                        )
                    else:
                        # 拒绝高危动作后终止本回合后续连发，防止误执行后续连锁动作
                        break
                else:
                    # 硬拦截（例如密码框）
                    held_count += 1
                    self.safety_holds += 1
                    await self._send("computer.safety.started", command=cmd.to_wire(), verdict=verdict.to_wire())
                    await self._send(
                        "computer.safety.finished",
                        command_id=cmd.command_id,
                        approved=False,
                        risk_level="blocked",
                    )
                    break

            elif ev.kind == "complete":
                ttft_ms = ev.ttft_ms
                if first_action_ms is None:
                    first_action_ms = ev.first_action_ms
                in_tok = ev.in_tokens
                cached_tok = ev.cached_tokens
                out_tok = ev.out_tokens
                dec_tps = ev.decode_tps
                raw_text = ev.raw_text
                backend_model = ev.backend_model

        effective_prep_ms = 0.0 if reused_shadow else obs.prep_ms
        wall_ms = round((time.perf_counter() - t_step0) * 1000.0 + effective_prep_ms, 1)
        self.state = GuardianState.IDLE

        if my_epoch != self.epoch_id:
            return {"status": "stale_epoch_dropped", "epoch_id": self.epoch_id, "commands": []}

        # 将本轮结果压缩为 1 行纯文本写入账本（保住 Prefix Cache，绝不存图），并使旧步影子缓存失效
        note = "dispatched" if dispatched else ("safety_held" if held_count else "no_op")
        self.context.record_turn(obs, dispatched, exec_ok=bool(dispatched), exec_note=note)
        self._shadow_obs = None
        self._shadow_step_count = -1

        metrics = StepMetrics(
            step=self.context.step_count,
            epoch_id=my_epoch,
            route=obs.route.value,
            backend_model=backend_model,
            prep_ms=effective_prep_ms,
            ttft_ms=ttft_ms,
            first_action_ms=first_action_ms,
            wall_ms=wall_ms,
            safety_ms=round(safety_total_ms, 3),
            in_tokens=in_tok,
            cached_tokens=cached_tok,
            out_tokens=out_tok,
            decode_tps=dec_tps,
            actions_dispatched=len(dispatched),
            actions_held=held_count,
            changed_ratio=obs.changed_ratio,
        )
        self.metrics_history.append(metrics)
        await self._send("session.telemetry", step_metrics=metrics.to_dict(), summary=self.telemetry_summary())

        return {
            "status": "ok",
            "epoch_id": my_epoch,
            "route": obs.route.value,
            "roi": obs.roi.to_dict() if obs.roi else None,
            "commands": [c.to_wire() for c in dispatched],
            "held": held_count,
            "raw_text": raw_text,
            "metrics": metrics.to_dict(),
        }

    def telemetry_summary(self) -> dict[str, Any]:
        """汇总当前会话的延迟分位数、Prefix Cache 命中率与实时动作速率（actions/min）。"""
        hist = list(self.metrics_history)
        walls = [m.wall_ms for m in hist]
        ttfts = [m.ttft_ms for m in hist]
        first_acts = [m.first_action_ms for m in hist if m.first_action_ms is not None]
        elapsed_min = max(1e-3, (time.time() - self.created_at) / 60.0)
        tot_in = sum(m.in_tokens for m in hist)
        tot_cached = sum(m.cached_tokens for m in hist)

        def _p(vals: list[float], pct: float) -> float:
            if not vals:
                return 0.0
            s = sorted(vals)
            idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
            return round(s[idx], 1)

        route_counts: dict[str, int] = {}
        for m in hist:
            route_counts[m.route] = route_counts.get(m.route, 0) + 1

        return {
            "session_id": self.session_id,
            "reservation_id": self.reservation_id,
            "state": self.state.value,
            "epoch_id": self.epoch_id,
            "goal": self.context.goal,
            "steps": self.context.step_count,
            "frames_received": self.frames_received,
            "frames_dropped": self.frames_dropped,
            "frames_skipped_static": self.frames_skipped_static,
            "shadow_prefills": self.shadow_prefills,
            "shadow_kv_reuses": self.shadow_kv_reuses,
            "barge_ins": self.barge_ins,
            "safety_holds": self.safety_holds,
            "total_actions_dispatched": self.total_actions_dispatched,
            "actions_per_min": round(self.total_actions_dispatched / elapsed_min, 1),
            "prefix_cache_ratio": round(tot_cached / max(1, tot_in), 3) if tot_in else 0.0,
            "prewarm": self.prewarm_info,
            "route_counts": route_counts,
            "latency_ms": {
                "wall_p50": round(statistics.median(walls), 1) if walls else 0.0,
                "wall_p95": _p(walls, 95),
                "ttft_p50": round(statistics.median(ttfts), 1) if ttfts else 0.0,
                "first_action_p50": round(statistics.median(first_acts), 1) if first_acts else 0.0,
            },
            "recent_steps": [m.to_dict() for m in hist[-12:]],
        }
