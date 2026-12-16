"""单元测试与端到端测试：Freefall `/v1/session` 协议适配层（动作映射、边界钳位、Shadow KV、安全确认、Barge-In）。"""

from __future__ import annotations

import asyncio
import io
from typing import Any

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image, ImageDraw

from skydive_cloud.config import CloudConfig
from skydive_cloud.freefall_adapter import (
    FREEFALL_KIND_JPEG,
    FREEFALL_MEDIA_HEADER,
    action_wire_to_freefall,
    freefall_ax_to_skydive,
)
from skydive_cloud.server import SkydiveCloudServer
from tests.test_server_e2e import MockQwenClient


def _jpeg(w: int = 1280, h: int = 720, popup: bool = False) -> bytes:
    img = Image.new("RGB", (w, h), color=(244, 246, 250))
    d = ImageDraw.Draw(img)
    d.rectangle([860, 490, 1060, 550], fill=(22, 163, 74))
    if popup:
        d.rectangle([850, 420, 1100, 560], fill=(37, 99, 235))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def test_action_wire_to_freefall_verbs_and_bounds():
    # 边界坐标 (1000, 1000) 必须钳位在 [0..w-1, 0..h-1]，绝不越界触发 Swift CommandParser 拒绝
    line, tgt, term = action_wire_to_freefall({"action": "click", "x": 1000, "y": 1000}, 1280, 831, 1, "background")
    assert line == "click 1279 830"
    assert tgt == {"x": 1279, "y": 830, "display": 1}
    assert term is None

    assert action_wire_to_freefall({"action": "double_click", "px": 100, "py": 200}, 1280, 720, 1, "drive")[0] == "double 100 200"
    assert action_wire_to_freefall({"action": "triple_click", "px": 10, "py": 20}, 1280, 720, 1, "drive")[0] == "click 10 20 left x3"
    assert action_wire_to_freefall({"action": "right_click", "px": 30, "py": 40}, 1280, 720, 1, "drive")[0] == "click 30 40 right"
    assert action_wire_to_freefall({"action": "drag", "px": 10, "py": 20, "to_px": 300, "to_py": 400}, 1280, 720, 1, "drive")[0] == "drag 10 20 300 400"
    assert action_wire_to_freefall({"action": "scroll", "px": 500, "py": 300, "dx": 0, "dy": -120}, 1280, 720, 1, "drive")[0] == "scroll 500 300 0 -120"
    assert action_wire_to_freefall({"action": "type", "text": 'say "hi"\n'}, 1280, 720, 1, "drive")[0] == 'type "say \\"hi\\"\\n"'
    assert action_wire_to_freefall({"action": "press", "keys": ["Command", "Shift", "l"]}, 1280, 720, 1, "drive")[0] == "press cmd+shift+l"
    assert action_wire_to_freefall({"action": "press", "key": "BackSpace"}, 1280, 720, 1, "drive")[0] == "press delete"
    assert action_wire_to_freefall({"action": "focus_app", "app": "Safari"}, 1280, 720, 1, "background")[0] == 'open "Safari"'
    assert action_wire_to_freefall({"action": "done", "reason": "All set"}, 1280, 720, 1, "background") == ('done "All set"', None, "done")

    # Guide 模式必须降级为安全 point，绝不下发 click
    g_line, g_tgt, _ = action_wire_to_freefall({"action": "click", "px": 400, "py": 300}, 1280, 720, 1, "guide")
    assert g_line == 'point 400 300 "Here"'
    assert g_tgt == {"x": 400, "y": 300, "display": 1}


def test_freefall_ax_to_skydive():
    ax = freefall_ax_to_skydive(
        {
            "table": "t1",
            "frame_seq": 2,
            "frame": [1280, 720],
            "elements": [
                {"n": 1, "role": "AXButton", "title": "Delete Cluster", "x": 220, "y": 490, "w": 200, "h": 60},
                {"n": 2, "role": "AXTextField", "placeholder": "Search", "x": 420, "y": 185, "w": 440, "h": 50},
            ],
        },
        app_name="Safari",
    )
    assert ax["app"] == "Safari"
    assert len(ax["elements"]) == 2
    assert ax["elements"][0] == {
        "id": "el_1",
        "role": "AXButton",
        "title": "Delete Cluster",
        "frame": [220, 490, 200, 60],
    }
    assert ax["elements"][1]["title"] == "Search"


def test_freefall_ws_e2e_lifecycle_confirm_and_barge_in():
    """完整验证 `/v1/session` 握手、拒绝无同意 drive、13B 二进制帧 + 空闲影子预填、命令回执、安全确认与 NACK 打断。"""

    async def _run():
        mock_client = MockQwenClient(
            scripted_turns=[
                # Task 1 (dry-run): 安全点击 -> 立即派发并收到客户端 ack 后完成任务
                ([{"action": "click", "x": 750, "y": 722}], 0.01),
                # Task 2 (高危 Delete Cluster): 触发 confirm.request -> 客户端 approve -> 复用同 cmd_id 下发
                ([{"action": "click", "x": 250, "y": 722, "id": "el_1"}], 0.01),
                # Task 3 (慢推理 2s): 触发 computer.input.nack(escape) 立即取消并回到 Paused
                ([{"action": "click", "x": 500, "y": 500}], 2.0),
            ]
        )
        srv = SkydiveCloudServer(CloudConfig(), fast_client=mock_client)
        async with TestClient(TestServer(srv.build_app())) as client:
            # 0. 未带 drive_consent 的 drive 会话必须被 1008 拒绝
            async with client.ws_connect("/v1/session") as ws_bad:
                await ws_bad.send_json(
                    {
                        "type": "session.create",
                        "id": "evt_0",
                        "ts": 0.0,
                        "data": {"client": "test", "displays": [], "modes": ["dry-run", "drive"], "mode": "drive", "drive_consent": False},
                    }
                )
                msg = await ws_bad.receive(timeout=5)
                assert msg.type.name in ("CLOSE", "CLOSED")
                assert ws_bad.close_code == 1008

            # 1. 正常 dry-run 会话握手
            async with client.ws_connect("/v1/session") as ws:
                await ws.send_json(
                    {
                        "type": "session.create",
                        "id": "evt_1",
                        "ts": 0.0,
                        "data": {
                            "client": "Freefall.app/0.2",
                            "displays": [{"id": 1, "width_pt": 1280, "height_pt": 720, "scale": 2.0, "origin": [0, 0]}],
                            "modes": ["dry-run", "background"],
                            "mode": "dry-run",
                            "input_backend": "none",
                            "confirmations": True,
                            "platform": "macos",
                        },
                    }
                )
                created = await ws.receive_json(timeout=5)
                assert created["type"] == "session.created"
                assert created["data"]["brain"] == "skydive-cloud/0.2"
                lbl = await ws.receive_json(timeout=5)
                assert lbl["type"] == "computer.label.updated" and lbl["data"]["label"] == "Listening"

                # 2. 发送 13B Freefall 二进制 JPEG 帧 + media.frame.meta + ax.elements -> 触发后台空闲影子预填
                jpg = _jpeg()
                await ws.send_bytes(FREEFALL_MEDIA_HEADER.pack(FREEFALL_KIND_JPEG, 0.1, 1) + jpg)
                await ws.send_json(
                    {
                        "type": "media.frame.meta",
                        "id": "evt_2",
                        "ts": 0.11,
                        "data": {"seq": 1, "width": 1280, "height": 720, "display": 1, "scale": 2.0, "changed_rect": [0, 0, 1280, 720]},
                    }
                )
                await ws.send_json(
                    {
                        "type": "ax.elements",
                        "id": "evt_3",
                        "ts": 0.12,
                        "data": {
                            "table": "t1",
                            "frame_seq": 1,
                            "frame": [1280, 720],
                            "elements": [
                                {"n": 1, "role": "AXButton", "title": "Delete Cluster", "x": 220, "y": 490, "w": 200, "h": 60},
                                {"n": 2, "role": "AXButton", "title": "Deploy Production", "x": 860, "y": 490, "w": 200, "h": 60},
                            ],
                        },
                    }
                )
                await asyncio.sleep(0.08)
                assert mock_client.shadow_prewarm_calls >= 1

                # 3. Task 1: 下发文字任务 -> 收到 computer.commands -> 回复 command.results -> 收到 clock.report 与 task done
                await ws.send_json({"type": "input.text.append", "id": "evt_4", "ts": 0.2, "data": {"text": "Click Deploy"}})
                got_lines: list[str] = []
                saw_clock = False
                while True:
                    ev = await ws.receive_json(timeout=5)
                    t = ev["type"]
                    d = ev["data"]
                    if t == "computer.commands":
                        for c in d["cmds"]:
                            got_lines.append(c["line"])
                            await ws.send_json(
                                {
                                    "type": "computer.command.results",
                                    "id": "evt_ack1",
                                    "ts": 0.3,
                                    "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True, "at": 0.3}]},
                                }
                            )
                    elif t == "clock.report":
                        saw_clock = True
                    elif t == "task.updated" and d["state"] == "done":
                        break
                assert got_lines == ["click 960 520"]
                assert saw_clock is True

                # 4. Task 2: 高危 Delete Cluster -> 触发 confirm.request -> 客户端批准 -> 同 cmd_id 放行并执行
                await ws.send_json({"type": "input.text.append", "id": "evt_5", "ts": 0.4, "data": {"text": "Delete Cluster"}})
                confirm_cmd_id = None
                finished_cmd_id = None
                exec_cmd_id = None
                while True:
                    ev = await ws.receive_json(timeout=5)
                    t = ev["type"]
                    d = ev["data"]
                    if t == "confirm.request":
                        confirm_cmd_id = d["cmd_id"]
                        await ws.send_json(
                            {
                                "type": "confirm.reply",
                                "id": "evt_cfm",
                                "ts": 0.45,
                                "data": {"confirm_id": d["confirm_id"], "approved": True},
                            }
                        )
                    elif t == "computer.safety.finished":
                        finished_cmd_id = d["cmd_id"]
                        assert d["outcome"] == "allow"
                    elif t == "computer.commands":
                        c = d["cmds"][0]
                        exec_cmd_id = c["cmd_id"]
                        await ws.send_json(
                            {
                                "type": "computer.command.results",
                                "id": "evt_ack2",
                                "ts": 0.5,
                                "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True, "at": 0.5}]},
                            }
                        )
                    elif t == "task.updated" and d["state"] == "done":
                        break
                assert confirm_cmd_id is not None
                assert confirm_cmd_id == finished_cmd_id == exec_cmd_id

                # 5. Task 3: 慢推理中途发送 computer.input.nack(escape) -> 立即打断并切到 Paused
                await ws.send_json({"type": "input.text.append", "id": "evt_6", "ts": 0.6, "data": {"text": "Slow op"}})
                await asyncio.sleep(0.06)
                await ws.send_json(
                    {
                        "type": "computer.input.nack",
                        "id": "evt_nack",
                        "ts": 0.66,
                        "data": {"scope": "escape", "cmd_ids": [], "released": []},
                    }
                )
                saw_stopped = False
                saw_paused = False
                while not (saw_stopped and saw_paused):
                    ev = await ws.receive_json(timeout=5)
                    if ev["type"] == "task.updated" and ev["data"]["state"] == "stopped":
                        saw_stopped = True
                    elif ev["type"] == "computer.label.updated" and ev["data"]["label"] == "Paused":
                        saw_paused = True
                assert mock_client.cancelled_calls == 1

    asyncio.run(_run())


def test_mcp_control_endpoints_e2e() -> None:
    """验证 /mcp/observe、/mcp/run_task、/mcp/tasks、/mcp/act、/mcp/set_mode 与 /mcp/stop 全链路闭环。"""
    async def _run() -> None:
        cfg = CloudConfig()
        mock_client = MockQwenClient(
            scripted_turns=[
                ([{"action": "click", "x": 750, "y": 722}, {"action": "done", "reason": "Deploy clicked"}], 0.01),
            ]
        )
        srv = SkydiveCloudServer(cfg, fast_client=mock_client)
        app = srv.build_app()

        async with TestServer(app) as ts, TestClient(ts) as client:
            # 未连接 Freefall 客户端时应返回 503
            r0 = await client.get("/mcp/observe")
            assert r0.status == 503

            async with client.ws_connect("/v1/session") as ws:
                await ws.send_json(
                    {
                        "type": "session.create",
                        "id": "evt_m1",
                        "ts": 0.0,
                        "data": {
                            "displays": [{"id": 1, "x": 0, "y": 0, "width_pt": 1280, "height_pt": 720, "scale": 2.0}],
                            "mode": "drive",
                            "modes": ["dry-run", "background", "drive", "guide"],
                            "drive_consent": True,
                            "capture": "screen",
                            "confirmations": False,
                            "platform": "macos",
                        },
                    }
                )
                assert (await ws.receive_json(timeout=5))["type"] == "session.created"
                assert (await ws.receive_json(timeout=5))["type"] == "computer.label.updated"

                await ws.send_bytes(FREEFALL_MEDIA_HEADER.pack(FREEFALL_KIND_JPEG, 0.1, 1) + _jpeg())
                await ws.send_json({"type": "client.state", "id": "evt_st", "ts": 0.11, "data": {"frontmost_app": "Google Chrome"}})
                await asyncio.sleep(0.05)

                # 后台消费客户端命令与 ax.query，验证 /mcp/observe(含实时 AX)、/mcp/act 与 /mcp/run_task(wait=True)
                async def _auto_ack() -> None:
                    while True:
                        ev = await ws.receive_json(timeout=5)
                        if ev["type"] == "ax.query":
                            await ws.send_json(
                                {
                                    "type": "ax.result",
                                    "id": "evt_axr",
                                    "ts": 0.15,
                                    "data": {
                                        "query_id": ev["data"]["query_id"],
                                        "app": ev["data"].get("app") or "Google Chrome",
                                        "elements": [
                                            {"role": "AXTextField", "title": "Address and search bar", "value": "https://example.com", "x": 200, "y": 40, "w": 600, "h": 28}
                                        ],
                                    },
                                }
                            )
                        elif ev["type"] == "computer.commands":
                            results = [{"cmd_id": c["cmd_id"], "ok": True, "at": 0.2} for c in ev["data"]["cmds"]]
                            await ws.send_json({"type": "computer.command.results", "id": "evt_ack", "ts": 0.2, "data": {"results": results}})

                ack_task = asyncio.create_task(_auto_ack())
                try:
                    # 1. observe（应同时带回实时帧和按需 ax.query 拉到的 AX 控件）
                    obs = await (await client.get("/mcp/observe")).json()
                    assert obs["connected"] is True
                    assert obs["mode"] == "drive"
                    assert obs["frontmost_app"] == "Google Chrome"
                    assert obs["frame"]["width"] == 1280
                    assert len(obs["frame"]["jpeg_b64"]) > 100
                    assert obs["ax"]["app"] == "Google Chrome"
                    assert len(obs["ax"]["elements"]) == 1
                    assert obs["ax"]["elements"][0]["title"] == "Address and search bar"

                    # 2. set_mode
                    sm = await (await client.post("/mcp/set_mode", json={"mode": "background"})).json()
                    assert sm["mode"] == "background"

                    # 3. /mcp/act 与 /mcp/run_task(wait=True)
                    act_res = await (await client.post("/mcp/act", json={"lines": ["click 640 360"]})).json()
                    assert act_res["results"][0]["line"] == "click 640 360"
                    assert act_res["results"][0]["ok"] is True

                    run_res = await (await client.post("/mcp/run_task", json={"text": "Click Deploy", "wait": True, "timeout_s": 5})).json()
                    assert run_res["state"] == "done"
                    assert run_res["steps"][0]["line"] == "click 960 520"

                    tasks_res = await (await client.get("/mcp/tasks")).json()
                    assert len(tasks_res["tasks"]) == 1
                    st_res = await (await client.get(f"/mcp/task_status/{run_res['task_id']}")).json()
                    assert st_res["state"] == "done"

                    # 4. 非法 JSON 必须返回 400（而非 500），高危命令在 /mcp/act 中必须被安全护栏拦截
                    bad_r1 = await client.post("/mcp/run_task", data="{broken", headers={"Content-Type": "application/json"})
                    assert bad_r1.status == 400
                    bad_r2 = await client.post("/mcp/act", data="not-json", headers={"Content-Type": "application/json"})
                    assert bad_r2.status == 400
                    bad_r3 = await client.post("/mcp/set_mode", data="[]", headers={"Content-Type": "application/json"})
                    assert bad_r3.status == 400

                    blk = await (await client.post("/mcp/act", json={"lines": ['type "sudo rm -rf /tmp/x"', "press cmd+q"]})).json()
                    assert len(blk["results"]) == 2
                    assert blk["results"][0]["ok"] is False and str(blk["results"][0]["error"]).startswith("blocked_by_safety:")
                    assert blk["results"][1]["ok"] is False and str(blk["results"][1]["error"]).startswith("blocked_by_safety:")
                finally:
                    ack_task.cancel()
                    try:
                        await ack_task
                    except (asyncio.CancelledError, Exception):
                        pass

    asyncio.run(_run())


def test_screen_mode_missing_frame_with_ax_fails_fast_and_blink_loop_breaker() -> None:
    """验证两个真实线上缺陷的回归：
    1) screen 模式下仅有稀疏 ax.elements 但无屏幕帧时必须报 no_frame 并停止，绝不静默返回空 done；
    2) 即使画面每轮微变（如光标闪烁），连续重复同一组动作也会在 4 轮内熔断而不会空转 12 轮。
    """
    async def _run() -> None:
        cfg = CloudConfig()
        # 准备 8 轮重复点击，验证熔断在第 4 轮就会停下
        mock_client = MockQwenClient(
            scripted_turns=[([{"action": "click", "x": 500, "y": 40}], 0.005) for _ in range(8)]
        )
        srv = SkydiveCloudServer(cfg, fast_client=mock_client)
        async with TestServer(srv.build_app()) as ts, TestClient(ts) as client:
            async with client.ws_connect("/v1/session") as ws:
                await ws.send_json(
                    {
                        "type": "session.create",
                        "id": "evt_nf1",
                        "ts": 0.0,
                        "data": {
                            "displays": [{"id": 1, "x": 0, "y": 0, "width_pt": 1280, "height_pt": 720, "scale": 2.0}],
                            "mode": "drive",
                            "modes": ["dry-run", "drive"],
                            "drive_consent": True,
                            "capture": "screen",
                            "confirmations": False,
                            "platform": "macos",
                        },
                    }
                )
                assert (await ws.receive_json(timeout=5))["type"] == "session.created"
                assert (await ws.receive_json(timeout=5))["type"] == "computer.label.updated"

                # 未协商的模式（如 background）通过 /mcp/set_mode 必须返回 400，避免下发被客户端静默拒收的命令
                bad_mode_r = await client.post("/mcp/set_mode", json={"mode": "background"})
                assert bad_mode_r.status == 400

                # 只发稀疏 ax.elements，不发 JPEG 帧
                await ws.send_json(
                    {
                        "type": "ax.elements",
                        "id": "evt_ax_only",
                        "ts": 0.05,
                        "data": {"table": "t1", "frame_seq": 0, "frame": [1280, 720], "elements": [{"n": 1, "role": "AXGroup", "title": "Main", "x": 0, "y": 0, "w": 100, "h": 100}]},
                    }
                )
                await ws.send_json({"type": "input.text.append", "id": "evt_t1", "ts": 0.1, "data": {"text": "北京天气"}})
                saw_no_frame = False
                final_state = None
                while True:
                    ev = await ws.receive_json(timeout=8)
                    if ev["type"] == "error" and ev["data"].get("code") == "no_frame":
                        saw_no_frame = True
                    elif ev["type"] == "task.updated" and ev["data"]["state"] in ("done", "stopped"):
                        final_state = ev["data"]["state"]
                        break
                assert saw_no_frame is True
                assert final_state == "stopped"

                # 2) 发真实帧后验证：即使每次执行后都有微小的光标闪烁帧（frame_changed == True），连续重复同一点击也在 4 轮熔断
                def _caret_jpeg(caret_on: bool) -> bytes:
                    img = Image.new("RGB", (1280, 720), color=(244, 246, 250))
                    d = ImageDraw.Draw(img)
                    d.rectangle([860, 490, 1060, 550], fill=(22, 163, 74))
                    if caret_on:
                        d.rectangle([640, 32, 642, 48], fill=(15, 23, 42))
                    buf = io.BytesIO()
                    img.save(buf, format="JPEG", quality=80)
                    return buf.getvalue()

                await ws.send_bytes(FREEFALL_MEDIA_HEADER.pack(FREEFALL_KIND_JPEG, 1.0, 1) + _caret_jpeg(False))
                await asyncio.sleep(0.05)
                await ws.send_json({"type": "input.text.append", "id": "evt_t2", "ts": 1.1, "data": {"text": "重复点击测试"}})
                seq = 2
                cmd_count = 0
                loop_final_state = None
                loop_notes: list[str] = []
                while True:
                    ev = await ws.receive_json(timeout=8)
                    t = ev["type"]
                    d = ev["data"]
                    if t == "computer.commands":
                        cmd_count += len(d["cmds"])
                        results = [{"cmd_id": c["cmd_id"], "ok": True, "at": 1.2 + seq * 0.1} for c in d["cmds"]]
                        await ws.send_json({"type": "computer.command.results", "id": f"evt_ack_{seq}", "ts": 1.2, "data": {"results": results}})
                        # 每次都推送一帧带闪烁光标的图像（payload 不同导致 frame_changed == True）
                        await ws.send_bytes(FREEFALL_MEDIA_HEADER.pack(FREEFALL_KIND_JPEG, 1.2 + seq * 0.1, seq) + _caret_jpeg(seq % 2 == 0))
                        seq += 1
                    elif t == "task.updated" and d["state"] in ("done", "stopped"):
                        loop_final_state = d["state"]
                        loop_notes = d.get("notes") or []
                        break
                assert loop_final_state == "stopped"
                assert cmd_count == 4
                assert any("repeated" in n.lower() for n in loop_notes)

    asyncio.run(_run())


def test_shadow_kv_reuse_on_turn1_stale_ax_invalidation_and_no_blind_roi() -> None:
    """验证本次 Review 的核心云端修复：
    1) 空闲/input.wake 预填后的 Shadow KV 在 Turn 1 必须真实命中（shadow_kv_reuses >= 1），不被 start_task 清空；
    2) 前台应用切换后旧应用的 AX 快照必须立即作废，防止跨应用污染或误触发 AX_ONLY；
    3) 多步任务遇到局部小变化时保持全屏 MEDIUM_540P，不再被 ROI_512 裁瞎。
    """
    async def _run() -> None:
        cfg = CloudConfig()
        mock_client = MockQwenClient(
            scripted_turns=[
                ([{"action": "click", "x": 500, "y": 500}], 0.005),
                ([{"action": "done", "reason": "All done"}], 0.005),
            ]
        )
        srv = SkydiveCloudServer(cfg, fast_client=mock_client)
        async with TestServer(srv.build_app()) as ts, TestClient(ts) as client:
            async with client.ws_connect("/v1/session") as ws:
                await ws.send_json(
                    {
                        "type": "session.create",
                        "id": "evt_sh1",
                        "ts": 0.0,
                        "data": {
                            "displays": [{"id": 1, "x": 0, "y": 0, "width_pt": 1280, "height_pt": 720, "scale": 2.0}],
                            "mode": "drive",
                            "modes": ["dry-run", "drive"],
                            "drive_consent": True,
                            "capture": "screen",
                            "confirmations": False,
                            "platform": "macos",
                        },
                    }
                )
                created = await ws.receive_json(timeout=5)
                sid = created["data"]["session"]
                assert (await ws.receive_json(timeout=5))["type"] == "computer.label.updated"

                # 1. 发送帧 + 旧应用 AX + 切换前台应用（应立即清空旧 AX）+ 发送 input.wake 触发精准 Shadow KV 预填
                await ws.send_json({"type": "client.state", "id": "evt_s1", "ts": 0.02, "data": {"frontmost_app": "Slack"}})
                await ws.send_json(
                    {
                        "type": "ax.result",
                        "id": "evt_ax1",
                        "ts": 0.03,
                        "data": {
                            "query_id": "q1",
                            "app": "Slack",
                            "elements": [
                                {"id": "a1", "role": "AXButton", "title": "旧按钮1", "x": 10, "y": 10, "w": 50, "h": 20},
                                {"id": "a2", "role": "AXButton", "title": "旧按钮2", "x": 70, "y": 10, "w": 50, "h": 20},
                                {"id": "a3", "role": "AXButton", "title": "旧按钮3", "x": 130, "y": 10, "w": 50, "h": 20},
                            ],
                        },
                    }
                )
                await ws.send_json({"type": "client.state", "id": "evt_s2", "ts": 0.04, "data": {"frontmost_app": "Google Chrome"}})
                await ws.send_bytes(FREEFALL_MEDIA_HEADER.pack(FREEFALL_KIND_JPEG, 0.05, 1) + _jpeg(popup=False))
                await ws.send_json({"type": "input.wake", "id": "evt_w1", "ts": 0.06, "data": {}})
                await asyncio.sleep(0.08)

                bridge = srv.freefall_bridges[sid]
                assert bridge._latest_ax is None  # 切前台应用后旧 AX 必须已被清空
                assert bridge.tx.shadow_prefills >= 1

                # 2. 启动两步任务：Turn 1 应直接复用 Shadow KV；Turn 2 收到局部弹窗帧仍应走全屏 MEDIUM_540P 而非 ROI_512
                await ws.send_json({"type": "input.text.append", "id": "evt_run1", "ts": 0.1, "data": {"text": "点中间再完成"}})
                while True:
                    ev = await ws.receive_json(timeout=5)
                    if ev["type"] == "computer.commands":
                        results = [{"cmd_id": c["cmd_id"], "ok": True, "at": 0.2} for c in ev["data"]["cmds"]]
                        await ws.send_json({"type": "computer.command.results", "id": "evt_ack", "ts": 0.2, "data": {"results": results}})
                        # 推送仅右下角弹窗变化的帧（此前会误触发 ROI_512）
                        await ws.send_bytes(FREEFALL_MEDIA_HEADER.pack(FREEFALL_KIND_JPEG, 0.22, 2) + _jpeg(popup=True))
                    elif ev["type"] == "task.updated" and ev["data"]["state"] in ("done", "stopped"):
                        assert ev["data"]["state"] == "done"
                        break

                tel = bridge.tx.telemetry_summary()
                assert tel["shadow_kv_reuses"] >= 1
                assert "roi_512" not in tel["route_counts"]
                assert "ax_only" not in tel["route_counts"]

    asyncio.run(_run())
