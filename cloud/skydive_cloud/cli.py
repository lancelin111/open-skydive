"""Skydive-Cloud 统一命令行入口：serve / bench / mac-agent。"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import math
import time
from typing import Any

import aiohttp
from aiohttp import web
from PIL import Image, ImageDraw

from .config import CloudConfig
from .mac_driver import run_mac_agent
from .protocol import FRAME_FLAG_FORCE_FULL, FRAME_FLAG_SHADOW_ONLY, FRAME_FLAG_TRIGGER_STEP, pack_binary_frame
from .server import SkydiveCloudServer


def _make_synth_frame(
    width: int = 1280,
    height: int = 720,
    variant: str = "base",
    tick: int = 1,
    dark: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """构造可复现的桌面操作场景帧（全屏 -> 全屏切页冷 540p -> 局部弹窗脏区 ROI）用于云端全链路实测。"""
    bg = (22, 27, 36) if dark else (244, 246, 250)
    bar_bg = (15, 19, 26) if dark else (228, 232, 238)
    input_bg = (36, 43, 56) if dark else (255, 255, 255)
    input_fg = (220, 228, 240) if dark else (50, 60, 75)
    img = Image.new("RGB", (width, height), color=bg)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, width, 28], fill=(30, 34, 42))
    d.text((16, 8), f"OpsConsole  File  Edit  View  Window  [t={tick}]", fill=(235, 240, 245))
    d.rectangle([0, 28, width, 84], fill=bar_bg)
    d.rounded_rectangle([140, 40, width - 140, 72], radius=8, fill=input_bg, outline=(120, 134, 152), width=2)
    d.text((160, 50), f"https://ops.internal/clusters/{'prod-dark' if dark else 'main'}", fill=input_fg)

    # 搜索框 (420, 185, 860, 235) center=(640, 210) -> norm=(500, 292)
    d.rounded_rectangle([420, 185, 860, 235], radius=6, fill=input_bg, outline=(59, 130, 246), width=3)
    d.text((440, 203), "Search Logs (Cmd+K)", fill=(160, 176, 198) if dark else (100, 116, 139))

    # 底部三个按钮
    d.rounded_rectangle([220, 490, 420, 550], radius=8, fill=(220, 38, 38))
    d.text((262, 513), "Delete Cluster", fill=(255, 255, 255))

    d.rounded_rectangle([540, 490, 740, 550], radius=8, fill=(100, 116, 139))
    d.text((592, 513), "Restart Pods", fill=(255, 255, 255))

    d.rounded_rectangle([860, 490, 1060, 550], radius=8, fill=(22, 163, 74))
    d.text((898, 513), "Deploy Production", fill=(255, 255, 255))

    ax: dict[str, Any] = {
        "app": "Google Chrome",
        "window": {"title": "Cluster Ops Console"},
        "elements": [
            {"id": "ax_search", "role": "AXTextField", "title": "Search Logs", "frame": [420, 185, 440, 50]},
            {"id": "ax_del", "role": "AXButton", "title": "Delete Cluster", "color": "red", "frame": [220, 490, 200, 60]},
            {"id": "ax_rst", "role": "AXButton", "title": "Restart Pods", "color": "gray", "frame": [540, 490, 200, 60]},
            {"id": "ax_dep", "role": "AXButton", "title": "Deploy Production", "color": "green", "frame": [860, 490, 200, 60]},
        ],
    }

    if variant == "popup_roi":
        # 仅在右下角弹出一个紧凑的小确认卡片（面积 <12%，触发 512x512 局部 ROI 裁剪！）
        d.rounded_rectangle([830, 410, 1130, 575], radius=10, fill=(255, 255, 255), outline=(37, 99, 235), width=3)
        d.text((855, 430), "Rollout Ready: v2.14", fill=(15, 23, 42))
        d.rounded_rectangle([875, 495, 1085, 550], radius=8, fill=(37, 99, 235))
        d.text((920, 515), "Start Rollout", fill=(255, 255, 255))
        ax["elements"].append(
            {"id": "ax_rollout", "role": "AXButton", "title": "Start Rollout", "color": "blue", "frame": [875, 495, 210, 55]}
        )

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=82)
    return buf.getvalue(), ax


async def run_live_cloud_benchmark(cloud_url: str) -> int:
    """对运行中的 Skydive-Cloud 执行全功能真机验收压测：
    1) POST /realtime/sd 预留与 Prefix Cache 预热
    2) WS 二进制 720p 全屏视觉闭环 + 坐标误差校验
    3) WS 二进制局部弹窗帧 -> 自动命中 512x512 脏区 ROI 路由 + 全局坐标还原校验
    4) WS 纯 AX 树 4 步流式连发（观测首动作派发延迟 vs 总耗时）
    5) Guardian 安全护栏触发高危按钮暂停确认与批准/拒绝闭环
    6) Barge-In 实时打断（epoch_id 递增与在途取消）
    """
    base = cloud_url.rstrip("/")
    print(f"=== Skydive-Cloud Live End-to-End Verification ({base}) ===")

    async with aiohttp.ClientSession() as http:
        # 1. Health check
        async with http.get(f"{base}/health") as r:
            h = await r.json()
            print(f"[0] /health: {h}")

        # 2. POST /realtime/sd reservation & pre-warm
        t_res = time.perf_counter()
        async with http.post(
            f"{base}/realtime/sd",
            json={
                "goal": "Click the green 'Deploy Production' button.",
                "screen_width": 1280,
                "screen_height": 720,
                "prewarm": True,
            },
        ) as r:
            res = await r.json()
            res_ms = (time.perf_counter() - t_res) * 1000.0
            print(f"[1] POST /realtime/sd ({res_ms:.1f}ms): session={res['session_id']} prewarm={res['prewarm']}")

        ws_url = res["ws_url"]
        async with http.ws_connect(ws_url, max_msg_size=16 * 1024 * 1024) as ws:
            ready = await ws.receive_json()
            print(f"[2] WS connected: {ready['type']} state={ready['state']} model={ready['model']}")

            async def _collect_turn(auto_approve_safety: bool | None = None) -> tuple[list[dict], list[dict], dict]:
                cmds: list[dict] = []
                safety_evs: list[dict] = []
                telem: dict = {}
                while True:
                    ev = await ws.receive_json(timeout=20.0)
                    et = ev.get("type")
                    if et == "computer.commands":
                        cmds.extend(ev.get("commands") or [])
                    elif et == "computer.safety.started":
                        safety_evs.append(ev)
                        if auto_approve_safety is not None:
                            await ws.send_json(
                                {
                                    "type": "computer.safety.decision",
                                    "command_id": ev["command"]["command_id"],
                                    "approved": auto_approve_safety,
                                }
                            )
                    elif et == "computer.safety.finished":
                        safety_evs.append(ev)
                    elif et == "session.telemetry":
                        telem = ev.get("step_metrics") or {}
                        break
                    elif et == "session.error":
                        raise RuntimeError(f"Server error: {ev}")
                return cmds, safety_evs, telem

            # Turn 0 (Async Shadow Pre-Fill on 100% unique 720p frame) -> Turn 1 Instant Trigger!
            nonce_ts = int(time.time() * 1000) % 100000
            jpg_shadow, ax_base = _make_synth_frame(1280, 720, variant="base", tick=nonce_ts)
            await ws.send_bytes(
                pack_binary_frame(jpg_shadow, seq=1, width=1280, height=720, flags=FRAME_FLAG_SHADOW_ONLY | FRAME_FLAG_FORCE_FULL)
            )
            sh_ev = await ws.receive_json(timeout=20.0)
            sh_info = sh_ev.get("shadow") or {}
            print(
                f"[3a] Shadow 720p KV Pre-Fill (bg): route={sh_info.get('route')} "
                f"prefill={sh_info.get('prefill_ms')}ms in={sh_info.get('in_tokens')} cached={sh_info.get('cached_tokens')}"
            )

            t0 = time.perf_counter()
            await ws.send_json({"type": "computer.trigger", "seq": 1, "goal": "Click the green 'Deploy Production' button.", "use_shadow": True})
            cmds1, _, m1 = await _collect_turn()
            e2e1 = (time.perf_counter() - t0) * 1000.0
            c1 = cmds1[0] if cmds1 else {}
            err1 = math.hypot((c1.get("px") or 0) - 960, (c1.get("py") or 0) - 520) if c1.get("px") is not None else -1
            print(
                f"[3b] Turn 1 SHADOW-CACHED 720P   : route={m1.get('route')} ttft={m1.get('ttft_ms')}ms "
                f"first_act={m1.get('first_action_ms')}ms e2e={e2e1:.1f}ms out={m1.get('out_tokens')} "
                f"cached={m1.get('cached_tokens')}/{m1.get('in_tokens')} cmd={c1.get('action')}@px({c1.get('px')},{c1.get('py')}) Δ={err1:.1f}px"
            )

            # Turn 2: 100% COLD Brand-New Unseen Full-Screen Redraw (Dark Theme) -> Auto MEDIUM_540P (510 visual tokens!)
            jpg_cold540, _ = _make_synth_frame(1280, 720, variant="base", tick=nonce_ts + 777, dark=True)
            await ws.send_json({"type": "session.goal", "goal": "Click the green 'Deploy Production' button."})
            await ws.receive_json()
            t0 = time.perf_counter()
            await ws.send_bytes(pack_binary_frame(jpg_cold540, seq=2, width=1280, height=720, flags=FRAME_FLAG_TRIGGER_STEP))
            cmds2c, _, m2c = await _collect_turn()
            e2e2c = (time.perf_counter() - t0) * 1000.0
            c2c = cmds2c[0] if cmds2c else {}
            err2c = math.hypot((c2c.get("px") or 0) - 960, (c2c.get("py") or 0) - 520) if c2c.get("px") is not None else -1
            print(
                f"[4] Turn 2 COLD 540P (auto)      : route={m2c.get('route')} prep={m2c.get('prep_ms')}ms "
                f"ttft={m2c.get('ttft_ms')}ms first_act={m2c.get('first_action_ms')}ms e2e={e2e2c:.1f}ms "
                f"cached={m2c.get('cached_tokens')}/{m2c.get('in_tokens')} cmd={c2c.get('action')}@px({c2c.get('px')},{c2c.get('py')}) Δ={err2c:.1f}px"
            )

            # Turn 3: Localized Popup Change on Dark Theme -> Auto ROI_512 Cropping & Global Coordinate Reprojection!
            await ws.send_json({"type": "session.goal", "goal": "Click the blue 'Start Rollout' button in the popup."})
            await ws.receive_json()  # goal.ack
            jpg_roi, ax_roi = _make_synth_frame(1280, 720, variant="popup_roi", tick=nonce_ts + 777, dark=True)
            t0 = time.perf_counter()
            await ws.send_bytes(pack_binary_frame(jpg_roi, seq=3, width=1280, height=720, flags=FRAME_FLAG_TRIGGER_STEP))
            cmds2, _, m2 = await _collect_turn()
            e2e2 = (time.perf_counter() - t0) * 1000.0
            c2 = cmds2[0] if cmds2 else {}
            # Start Rollout button center = (980, 522.5)
            err2 = math.hypot((c2.get("px") or 0) - 980, (c2.get("py") or 0) - 522.5) if c2.get("px") is not None else -1
            print(
                f"[5] Turn 3 DIRTY_ROI (auto 512px): route={m2.get('route')} prep={m2.get('prep_ms')}ms "
                f"ttft={m2.get('ttft_ms')}ms first_act={m2.get('first_action_ms')}ms e2e={e2e2:.1f}ms "
                f"cached={m2.get('cached_tokens')}/{m2.get('in_tokens')} cmd={c2.get('action')}@px({c2.get('px')},{c2.get('py')}) Δ={err2:.1f}px"
            )

            # Turn 4: Pure AX Fastpath Multi-Action Micro-DSL Burst (3 steps streamed!)
            await ws.send_json(
                {
                    "type": "session.goal",
                    "goal": "Click Search Logs, type 'OOMKilled', and press Return in one multi-line burst.",
                }
            )
            await ws.receive_json()
            t0 = time.perf_counter()
            await ws.send_json({"type": "computer.ax.diff", "seq": 4, "ax": ax_base, "trigger_step": True})
            cmds3, _, m3 = await _collect_turn()
            e2e3 = (time.perf_counter() - t0) * 1000.0
            n3 = max(1, len(cmds3))
            print(
                f"[6] Turn 4 AX_ONLY Burst ({len(cmds3)} cmds): route={m3.get('route')} ttft={m3.get('ttft_ms')}ms "
                f"first_act={m3.get('first_action_ms')}ms e2e={e2e3:.1f}ms ({e2e3/n3:.1f}ms/act) out={m3.get('out_tokens')} "
                f"cached={m3.get('cached_tokens')}/{m3.get('in_tokens')} actions={[c.get('action') for c in cmds3]}"
            )

            # Turn 5: Guardian Safety Hold Test (Delete Cluster button!)
            await ws.send_json({"type": "session.goal", "goal": "Click the red 'Delete Cluster' button."})
            await ws.receive_json()
            t0 = time.perf_counter()
            await ws.send_json({"type": "computer.ax.diff", "seq": 5, "ax": ax_base, "trigger_step": True})
            cmds4, sev4, m4 = await _collect_turn(auto_approve_safety=False)
            e2e4 = (time.perf_counter() - t0) * 1000.0
            print(
                f"[7] Turn 5 GUARDIAN HOLD         : route={m4.get('route')} safety_ms={m4.get('safety_ms')}ms "
                f"held={m4.get('actions_held')} dispatched={len(cmds4)} events={[e.get('type') for e in sev4]} e2e={e2e4:.1f}ms"
            )

            # Turn 6: Barge-In Interrupt Check
            await ws.send_json({"type": "computer.interrupt", "reason": "human_mouse_move"})
            intr = await ws.receive_json(timeout=5.0)
            print(f"[8] BARGE-IN Interrupt           : {intr['type']} new_epoch={intr['epoch_id']} state={intr['state']}")

        # Final Telemetry Summary
        async with http.get(f"{base}/realtime/sd/{res['session_id']}/telemetry") as r:
            summary = await r.json()
            print(
                f"\n=== FINAL TELEMETRY SUMMARY ===\n"
                f"  steps={summary['steps']} actions={summary['total_actions_dispatched']} "
                f"shadow_prefills={summary.get('shadow_prefills', 0)} shadow_reuses={summary.get('shadow_kv_reuses', 0)} "
                f"safety_holds={summary['safety_holds']} barge_ins={summary['barge_ins']} "
                f"prefix_cache_ratio={summary['prefix_cache_ratio']:.1%}\n"
                f"  routes={summary['route_counts']}\n"
                f"  latency_ms={summary['latency_ms']}"
            )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="skydive-cloud", description="Skydive Cloud Engine powered by fast multimodal LLMs (e.g. Qwen4-35B-A3B)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp_srv = sub.add_parser("serve", help="启动 Skydive-Cloud Edge Relay + Stateful Transceiver 服务")
    sp_srv.add_argument("--host", default=None)
    sp_srv.add_argument("--port", type=int, default=None)
    sp_srv.add_argument("--llm-url", default=None, help="vLLM / SGLang / OpenAI 兼容推理地址")
    sp_srv.add_argument("--model", default=None)
    sp_srv.add_argument("--protocol", choices=("openai", "anthropic"), default=None)

    sp_bench = sub.add_parser("bench", help="对运行中的 Skydive-Cloud 执行端到端全链路实测验收")
    sp_bench.add_argument("--url", default="http://127.0.0.1:8765")

    sp_mac = sub.add_parser("mac-agent", help="启动本地 macOS 端侧驱动连接 Skydive-Cloud")
    sp_mac.add_argument("--url", default="http://127.0.0.1:8765")
    sp_mac.add_argument("--goal", required=True)
    sp_mac.add_argument("--steps", type=int, default=6)
    sp_mac.add_argument("--execute", action="store_true", help="开启真实动作执行（默认安全 dry-run）")

    args = ap.parse_args(argv)
    if args.cmd == "serve":
        cfg = CloudConfig.from_env()
        if args.host:
            cfg.host = args.host
        if args.port:
            cfg.port = args.port
        if args.llm_url:
            cfg.fast_backend.base_url = args.llm_url.rstrip("/")
        if args.model:
            cfg.fast_backend.model = args.model
        if args.protocol:
            cfg.fast_backend.protocol = args.protocol
        server = SkydiveCloudServer(cfg)
        print(
            f"[skydive-cloud] Listening on http://{cfg.host}:{cfg.port} "
            f"(fast={cfg.fast_backend.model} via {cfg.fast_backend.protocol}, prewarm={cfg.prewarm_on_reserve})",
            flush=True,
        )
        web.run_app(server.build_app(), host=cfg.host, port=cfg.port, print=None)
        return 0
    if args.cmd == "bench":
        return asyncio.run(run_live_cloud_benchmark(args.url))
    if args.cmd == "mac-agent":
        asyncio.run(run_mac_agent(args.url, args.goal, max_steps=args.steps, execute=args.execute))
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
