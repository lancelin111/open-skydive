"""端到端测试：POST /realtime/sd 预留预热 + 全双工 WS 二进制帧 + ROI + Guardian 安全确认 + Barge-In 打断。"""

from __future__ import annotations

import asyncio
import base64
import io
from typing import Any, AsyncIterator

import aiohttp
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image, ImageDraw

from skydive_cloud.config import CloudConfig, LLMBackendConfig
from skydive_cloud.inference import StreamEvent
from skydive_cloud.protocol import (
    FRAME_FLAG_FORCE_FULL,
    FRAME_FLAG_SHADOW_ONLY,
    FRAME_FLAG_TRIGGER_STEP,
    ROIRect,
    normalize_action,
    pack_binary_frame,
)
from skydive_cloud.server import SkydiveCloudServer


class MockQwenClient:
    """可控延迟与动作序列的 Mock 推理客户端，用于验证云端状态机、影子预填与并发取消边界。"""

    def __init__(self, scripted_turns: list[tuple[list[dict[str, Any]], float]]) -> None:
        self.cfg = LLMBackendConfig(model="mock-qwen3.8-flash-next")
        self.scripted_turns = list(scripted_turns)
        self.turn_idx = 0
        self.prewarm_calls = 0
        self.shadow_prewarm_calls = 0
        self.cancelled_calls = 0

    async def close(self) -> None:
        return None

    async def prewarm(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        self.prewarm_calls += 1
        last = messages[-1]["content"] if messages else ""
        has_img = isinstance(last, list) and any(p.get("type") == "image_url" for p in last)
        if has_img:
            self.shadow_prewarm_calls += 1
            return {"ok": True, "ms": 48.0, "in_tokens": 1117, "cached_tokens": 256}
        return {"ok": True, "ms": 12.3, "in_tokens": 260, "cached_tokens": 0}

    async def stream_actions(
        self,
        messages: list[dict[str, Any]],
        screen_width: int,
        screen_height: int,
        roi: ROIRect | None = None,
        ax_lookup: dict[str, tuple[int, int]] | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[StreamEvent]:
        idx = min(self.turn_idx, len(self.scripted_turns) - 1)
        self.turn_idx += 1
        raw_cmds, delay_s = self.scripted_turns[idx]
        try:
            if delay_s > 0:
                await asyncio.sleep(delay_s)
            for raw in raw_cmds:
                cmd = normalize_action(raw, screen_width, screen_height, roi=roi, ax_lookup=ax_lookup)
                assert cmd is not None
                yield StreamEvent(kind="action", action=cmd, ttft_ms=28.0, first_action_ms=42.0, backend_model=self.cfg.model)
                await asyncio.sleep(0.005)
            yield StreamEvent(
                kind="complete",
                ttft_ms=28.0,
                first_action_ms=42.0,
                total_ms=65.0,
                in_tokens=600,
                cached_tokens=520,
                out_tokens=24,
                decode_tps=430.0,
                raw_text="ok",
                backend_model=self.cfg.model,
            )
        except asyncio.CancelledError:
            self.cancelled_calls += 1
            raise


def _jpeg(popup: bool = False) -> bytes:
    img = Image.new("RGB", (1280, 720), color=(244, 246, 250))
    d = ImageDraw.Draw(img)
    d.rectangle([860, 490, 1060, 550], fill=(22, 163, 74))
    if popup:
        d.rectangle([850, 420, 1100, 560], fill=(37, 99, 235))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def test_full_ws_lifecycle_safety_and_barge_in():
    async def _run():
        mock_client = MockQwenClient(
            scripted_turns=[
                # Turn 1 (720p): 2 步流式连发安全动作
                ([{"action": "click", "x": 500, "y": 292}, {"action": "type", "text": "hello"}], 0.01),
                # Turn 2 (高危 Delete 按钮): 触发 Guardian Hold，等待用户批准后放行
                ([{"action": "click", "x": 250, "y": 722, "id": "ax_del"}], 0.01),
                # Turn 3 (慢请求 2.0s): 测试 Barge-In 打断立刻取消
                ([{"action": "click", "x": 750, "y": 722}], 2.0),
            ]
        )
        cfg = CloudConfig()
        srv = SkydiveCloudServer(cfg, fast_client=mock_client)
        async with TestClient(TestServer(srv.build_app())) as client:
            # 1. 预留会话并预热前缀缓存
            resp = await client.post("/realtime/sd", json={"goal": "Test flow", "screen_width": 1280, "screen_height": 720, "prewarm": True})
            assert resp.status == 201
            data = await resp.json()
            sid = data["session_id"]
            assert mock_client.prewarm_calls == 1
            assert data["prewarm"]["ok"] is True

            # 2. 全双工 WS 联调
            async with client.ws_connect(f"/realtime/sd/{sid}") as ws:
                ready = await ws.receive_json()
                assert ready["type"] == "session.ready"

                # Turn 1: 二进制帧 -> 两条动作依次流式到达
                await ws.send_bytes(pack_binary_frame(_jpeg(False), seq=1, width=1280, height=720, flags=FRAME_FLAG_FORCE_FULL | FRAME_FLAG_TRIGGER_STEP))
                got_cmds = []
                while True:
                    ev = await ws.receive_json(timeout=5)
                    if ev["type"] == "computer.commands":
                        got_cmds.extend(ev["commands"])
                    elif ev["type"] == "session.telemetry":
                        break
                assert [c["action"] for c in got_cmds] == ["click", "type"]

                # Turn 2: 发送带 Delete Cluster 的 AX 触发 Guardian Hold -> 用户批准 -> 下发动作
                ax = {"app": "Chrome", "elements": [{"id": "ax_del", "role": "AXButton", "title": "Delete Cluster", "frame": [220, 490, 200, 60]}]}
                await ws.send_json({"type": "computer.ax.diff", "seq": 2, "ax": ax, "trigger_step": True})
                saw_start = saw_finish = saw_cmd = False
                while True:
                    ev = await ws.receive_json(timeout=5)
                    if ev["type"] == "computer.safety.started":
                        saw_start = True
                        await ws.send_json({"type": "computer.safety.decision", "command_id": ev["command"]["command_id"], "approved": True})
                    elif ev["type"] == "computer.safety.finished":
                        saw_finish = True
                        assert ev["approved"] is True
                    elif ev["type"] == "computer.commands":
                        saw_cmd = True
                        assert ev["commands"][0]["action"] == "click"
                    elif ev["type"] == "session.telemetry":
                        break
                assert saw_start and saw_finish and saw_cmd

                # Turn 3: 发起慢推理后 40ms 立刻 Barge-In 打断 -> 推理流被取消，绝不下发过期动作
                await ws.send_bytes(pack_binary_frame(_jpeg(True), seq=3, width=1280, height=720, flags=FRAME_FLAG_TRIGGER_STEP))
                await asyncio.sleep(0.06)
                await ws.send_json({"type": "computer.interrupt", "reason": "user_mouse_move"})
                intr = await ws.receive_json(timeout=5)
                assert intr["type"] == "computer.interrupted"
                assert intr["epoch_id"] == 2
                assert intr["state"] == "USER_TAKEOVER"
                assert mock_client.cancelled_calls == 1

            # 3. 检查遥测汇总接口
            t_resp = await client.get(f"/realtime/sd/{sid}/telemetry")
            assert t_resp.status == 200
            telem = await t_resp.json()
            assert telem["steps"] == 2
            assert telem["safety_holds"] == 1
            assert telem["barge_ins"] == 1
            assert telem["prefix_cache_ratio"] > 0.8

    asyncio.run(_run())


def test_shadow_kv_prefill_and_trigger_reuse():
    """验证 WS 二进制影子帧预填 -> computer.shadow.ready -> computer.trigger 零 prep_ms 复用，以及 HTTP /shadow 接口。"""

    async def _run():
        mock_client = MockQwenClient(
            scripted_turns=[
                ([{"action": "click", "x": 750, "y": 722}], 0.005),
                ([{"action": "click", "x": 750, "y": 722}], 0.005),
            ]
        )
        srv = SkydiveCloudServer(CloudConfig(), fast_client=mock_client)
        async with TestClient(TestServer(srv.build_app())) as client:
            resp = await client.post("/realtime/sd", json={"goal": "Click Deploy", "screen_width": 1280, "screen_height": 720, "prewarm": True})
            assert resp.status == 201
            sid = (await resp.json())["session_id"]

            async with client.ws_connect(f"/realtime/sd/{sid}") as ws:
                await ws.receive_json()  # session.ready

                # 1. 发送二进制影子预填帧（720p），服务端后台静默算入 GPU KV Cache 并回传 computer.shadow.ready
                await ws.send_bytes(
                    pack_binary_frame(_jpeg(False), seq=10, width=1280, height=720, flags=FRAME_FLAG_SHADOW_ONLY | FRAME_FLAG_FORCE_FULL)
                )
                sh_ev = await ws.receive_json(timeout=5)
                assert sh_ev["type"] == "computer.shadow.ready"
                assert sh_ev["shadow"]["ok"] is True
                assert sh_ev["shadow"]["route"] == "full_720p"
                assert mock_client.shadow_prewarm_calls == 1

                # 2. 指令到达时通过 computer.trigger (use_shadow=True) 零 prep_ms 复用影子帧直接出招
                await ws.send_json({"type": "computer.trigger", "seq": 10, "goal": "Click Deploy", "use_shadow": True})
                got_cmds = []
                step_metrics = {}
                while True:
                    ev = await ws.receive_json(timeout=5)
                    if ev["type"] == "computer.commands":
                        got_cmds.extend(ev["commands"])
                    elif ev["type"] == "session.telemetry":
                        step_metrics = ev["step_metrics"]
                        break
                assert [c["action"] for c in got_cmds] == ["click"]
                assert step_metrics["route"] == "full_720p"
                assert step_metrics["prep_ms"] == 0.0

                # 3. 下一回合若收到新的全屏帧（哪怕视觉近似），绝不可误复用上一回合已失效的旧影子帧
                await ws.send_json({"type": "computer.frame", "seq": 11, "force_route": "medium_540p", "image_b64": base64.b64encode(_jpeg(False)).decode("ascii")})
                step2_metrics = {}
                while True:
                    ev = await ws.receive_json(timeout=5)
                    if ev["type"] == "session.telemetry":
                        step2_metrics = ev["step_metrics"]
                        break
                assert step2_metrics["route"] == "medium_540p"

            # 4. 同步 HTTP /shadow 端点验证
            sh_http = await client.post(
                f"/realtime/sd/{sid}/shadow",
                json={"image_b64": base64.b64encode(_jpeg(True)).decode("ascii"), "seq": 12, "force_full": False},
            )
            assert sh_http.status == 200
            sh_json = await sh_http.json()
            assert sh_json["ok"] is True
            assert mock_client.shadow_prewarm_calls == 2

            telem = await (await client.get(f"/realtime/sd/{sid}/telemetry")).json()
            assert telem["shadow_prefills"] == 2
            assert telem["shadow_kv_reuses"] == 1

    asyncio.run(_run())
