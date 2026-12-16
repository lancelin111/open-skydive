"""单元测试：自适应视觉路由（静帧跳过 / 512px ROI / 默认 540p / 720p 全屏）与 64-Token 对齐影子上下文。"""

from __future__ import annotations

import io

from PIL import Image, ImageDraw

from skydive_cloud.config import PerceptionConfig
from skydive_cloud.context import MULTIMODAL_CACHE_BRIDGE, PrefixPreservingContext
from skydive_cloud.perception import VisualTransceiver
from skydive_cloud.protocol import RouteMode, normalize_action


def _jpeg_frame(popup: bool = False) -> bytes:
    img = Image.new("RGB", (1280, 720), color=(240, 244, 248))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 1280, 32], fill=(32, 36, 44))
    d.rectangle([860, 490, 1060, 550], fill=(22, 163, 74))
    if popup:
        # 仅在右下角画一个小弹窗（面积 <10%）
        d.rectangle([850, 420, 1100, 560], fill=(37, 99, 235))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_visual_transceiver_three_tier_routing():
    vt = VisualTransceiver(PerceptionConfig())
    f1 = _jpeg_frame(popup=False)
    f2 = _jpeg_frame(popup=True)

    # 1. 第 1 帧（默认档位）自动走 MEDIUM_540P（~510 visual tokens，冷全屏提速 ~35%）
    obs1 = vt.process_frame(f1, frame_seq=1, screen_width=1280, screen_height=720)
    assert obs1.route == RouteMode.MEDIUM_540P
    assert obs1.image_b64 is not None
    assert obs1.roi is None
    assert obs1.encoded_width <= 960 and obs1.encoded_height <= 544

    # 2. 显式 force_full=True 升档走 FULL_720P；force_route=COARSE_384P 走极速 384p
    obs_720 = vt.process_frame(f1, frame_seq=2, screen_width=1280, screen_height=720, force_full=True)
    assert obs_720.route == RouteMode.FULL_720P
    assert obs_720.encoded_width == 1280 and obs_720.encoded_height == 720

    obs_384 = vt.process_frame(f1, frame_seq=3, screen_width=1280, screen_height=720, force_route=RouteMode.COARSE_384P)
    assert obs_384.route == RouteMode.COARSE_384P
    assert obs_384.encoded_width <= 640 and obs_384.encoded_height <= 384

    # 3. 完全相同的帧允许跳过时应走 SKIP_STATIC
    obs_same = vt.process_frame(f1, frame_seq=4, screen_width=1280, screen_height=720, allow_skip_static=True)
    assert obs_same.route == RouteMode.SKIP_STATIC
    assert obs_same.image_b64 is None

    # 4. 局部弹窗变化应自动触发 ROI_512 裁剪并携带精确 ROI 框
    obs_roi = vt.process_frame(f2, frame_seq=5, screen_width=1280, screen_height=720)
    assert obs_roi.route == RouteMode.ROI_512
    assert obs_roi.roi is not None
    assert obs_roi.encoded_width <= 512 and obs_roi.encoded_height <= 512
    # 验证 ROI 框覆盖了弹窗区域 [850..1100, 420..560]
    assert obs_roi.roi.x1 <= 850 and obs_roi.roi.x2 >= 1100
    assert obs_roi.roi.y1 <= 420 and obs_roi.roi.y2 >= 560


def test_prefix_preserving_context_monotonic_and_imageless_history():
    ctx = PrefixPreservingContext(max_history=20, stall_threshold=2, output_format="dsl")
    ctx.set_goal("Click Deploy then Start Rollout")
    vt = VisualTransceiver(PerceptionConfig())

    f1 = _jpeg_frame(popup=False)
    obs1 = vt.process_frame(f1, frame_seq=1, screen_width=1280, screen_height=720)
    msgs1 = ctx.build_messages(obs1)
    assert isinstance(msgs1[-1]["content"], list)  # 尾帧带图
    assert MULTIMODAL_CACHE_BRIDGE in msgs1[-1]["content"][-1]["text"]

    cmd1 = normalize_action({"action": "click", "x": 750, "y": 722}, 1280, 720)
    assert cmd1 is not None
    ctx.record_turn(obs1, [cmd1])
    # Micro-DSL 历史账本极简压缩（仅 1 行 `c 750 722`）
    assert ctx.ledger[-1].actions_compact == "c 750 722"

    # 第 2 轮即使中途切换新 Goal，System 前缀依然完全字节一致，且历史消息绝对不包含 image_url！
    ctx.set_goal("Now click Start Rollout")
    f2 = _jpeg_frame(popup=True)
    obs2 = vt.process_frame(f2, frame_seq=2, screen_width=1280, screen_height=720)
    msgs2 = ctx.build_messages(obs2)
    assert msgs2[0] == msgs1[0]  # system 字节级完全一致（切换 Goal 也不破坏 Prefix Cache）
    for hist_msg in msgs2[:-1]:
        assert isinstance(hist_msg["content"], str)  # 历史 100% 纯文本，绝不残留旧图

    # 连续两帧相同哈希触发卡死升档信号
    assert ctx.update_stall_state(obs1) is False  # 第 1 次无变化
    assert ctx.update_stall_state(obs1) is True   # 第 2 次触发升档


def test_shadow_observe_prefix_byte_equality():
    """验证影子预填与正式 trigger 共享 100% 字节一致的 [system(SID) + ledger + image_url + BRIDGE + view_header] 前缀。"""
    ctx = PrefixPreservingContext(output_format="dsl", session_id="sd_test01")
    ctx.set_goal("Click the green Deploy Production button.")
    vt = VisualTransceiver(PerceptionConfig())

    obs = vt.process_frame(_jpeg_frame(popup=False), frame_seq=1, screen_width=1280, screen_height=720, force_full=True)
    shadow_msgs = ctx.build_shadow_observe_messages(obs)
    trigger_msgs = ctx.build_messages(obs)

    assert shadow_msgs[0]["content"].startswith("[SID=sd_test01]\n")
    assert shadow_msgs[:-1] == trigger_msgs[:-1]
    s_parts = shadow_msgs[-1]["content"]
    t_parts = trigger_msgs[-1]["content"]
    assert isinstance(s_parts, list) and isinstance(t_parts, list)
    # 图像 Data URL 100% 位等价
    assert s_parts[0] == t_parts[0]
    # 紧随 image_url 之后的固定桥接段 + 视口头 100% 字节一致，且桥接长度足够跨过 64-token 网格切点
    assert len(MULTIMODAL_CACHE_BRIDGE) > 220
    shared_head = MULTIMODAL_CACHE_BRIDGE + ctx._view_header(obs)
    assert s_parts[1]["text"].startswith(shared_head)
    assert t_parts[1]["text"].startswith(shared_head)
