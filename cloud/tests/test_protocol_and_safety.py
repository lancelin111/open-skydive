"""单元测试：17 动词协议、二进制帧封装、ROI 坐标映射、增量流式解析器与 Guardian 安全护栏。"""

from __future__ import annotations

import pytest

from skydive_cloud.config import SafetyConfig
from skydive_cloud.inference import StreamingActionExtractor, parse_dsl_line
from skydive_cloud.protocol import (
    FRAME_FLAG_FORCE_FULL,
    FRAME_FLAG_SHADOW_ONLY,
    FRAME_FLAG_TRIGGER_STEP,
    ROIRect,
    SKYDIVE_ACTION_VERBS,
    normalize_action,
    pack_binary_frame,
    unpack_binary_frame,
)
from skydive_cloud.safety import GuardianSafetyGate


def test_binary_frame_roundtrip():
    payload = b"\xff\xd8\xff\xe0fake-jpeg-bytes"
    pkt = pack_binary_frame(
        payload,
        seq=42,
        width=1280,
        height=720,
        flags=FRAME_FLAG_FORCE_FULL | FRAME_FLAG_TRIGGER_STEP | FRAME_FLAG_SHADOW_ONLY,
        ts_ms=1797400000000,
    )
    flags, seq, w, h, ts, out = unpack_binary_frame(pkt)
    assert flags == (FRAME_FLAG_FORCE_FULL | FRAME_FLAG_TRIGGER_STEP | FRAME_FLAG_SHADOW_ONLY)
    assert seq == 42
    assert (w, h) == (1280, 720)
    assert ts == 1797400000000
    assert out == payload

    with pytest.raises(ValueError):
        unpack_binary_frame(b"short")
    with pytest.raises(ValueError):
        unpack_binary_frame(b"X" + pkt[1:])


def test_17_verbs_and_roi_global_reprojection():
    # 验证 17 个动作原语 + 2 终态动词完整注册
    assert len(SKYDIVE_ACTION_VERBS) == 19

    # ROI 覆盖右下角 [640..1280, 360..720]；ROI 内中心 (500, 500) 应精确映射到全局 (750, 750) -> 像素 (960, 540)
    roi = ROIRect(x1=640, y1=360, x2=1280, y2=720, full_width=1280, full_height=720)
    cmd = normalize_action({"action": "left_click", "x": 500, "y": 500}, 1280, 720, roi=roi)
    assert cmd is not None
    assert cmd.action == "click"
    assert (cmd.x, cmd.y) == (750, 750)
    assert (cmd.px, cmd.py) == (960, 540)


def test_streaming_extractor_ndjson_and_wrapper_and_think():
    # 1) NDJSON 逐字流式到达：第 1 条闭合时第 2 条还没发完就应该立刻产出
    ext = StreamingActionExtractor()
    stream = '<think>internal reasoning</think>{"action":"click","x":500,"y":292}\n{"action":"type","text":"a}b\\"c"}\n{"action":"press","key":"Return"}'
    got = []
    for ch in stream:
        emitted = ext.feed(ch)
        if emitted:
            got.extend(emitted)
            if len(got) == 1:
                assert got[0] == {"action": "click", "x": 500, "y": 292}
    assert len(got) == 3
    assert got[1]["text"] == 'a}b"c'
    assert got[2]["key"] == "Return"

    # 2) 外层 {"commands":[...]} 包装形态同样逐条实时吐出
    ext2 = StreamingActionExtractor()
    wrapped = '{"commands":[{"action":"click","x":100,"y":200},{"action":"wait","ms":50}]}'
    emitted_at: list[tuple[int, dict]] = []
    for idx, ch in enumerate(wrapped):
        for obj in ext2.feed(ch):
            emitted_at.append((idx, obj))
    assert len(emitted_at) == 2
    # 第一条必须在整个字符串结束前就已流式产出
    assert emitted_at[0][0] < len(wrapped) - 20
    assert emitted_at[0][1]["action"] == "click"
    assert emitted_at[1][1]["action"] == "wait"


def test_parse_dsl_line_all_verbs():
    assert parse_dsl_line("c 750 722 ax_dep") == {"action": "click", "x": 750.0, "y": 722.0, "id": "ax_dep"}
    assert parse_dsl_line("dc 100 200") == {"action": "double_click", "x": 100.0, "y": 200.0}
    assert parse_dsl_line("tc 10 20") == {"action": "triple_click", "x": 10.0, "y": 20.0}
    assert parse_dsl_line("rc 30 40") == {"action": "right_click", "x": 30.0, "y": 40.0}
    assert parse_dsl_line("mc 50 60") == {"action": "middle_click", "x": 50.0, "y": 60.0}
    assert parse_dsl_line("mm 70 80") == {"action": "mouse_move", "x": 70.0, "y": 80.0}
    assert parse_dsl_line("md 90 95") == {"action": "mouse_down", "x": 90.0, "y": 95.0}
    assert parse_dsl_line("mu 90 95") == {"action": "mouse_up", "x": 90.0, "y": 95.0}
    assert parse_dsl_line("d 10 20 300 400") == {"action": "drag", "x": 10.0, "y": 20.0, "to_x": 300.0, "to_y": 400.0}
    assert parse_dsl_line("s 500 500 -120 15") == {"action": "scroll", "x": 500.0, "y": 500.0, "dx": 15, "dy": -120}
    assert parse_dsl_line("t OOMKilled") == {"action": "type", "text": "OOMKilled"}
    assert parse_dsl_line('t "hello world"') == {"action": "type", "text": "hello world"}
    assert parse_dsl_line("k Return") == {"action": "press", "key": "Return"}
    assert parse_dsl_line("k Command+Shift+p") == {"action": "press", "keys": ["Command", "Shift", "p"]}
    assert parse_dsl_line("kd Shift") == {"action": "key_down", "key": "Shift"}
    assert parse_dsl_line("ku Shift") == {"action": "key_up", "key": "Shift"}
    assert parse_dsl_line("w 150") == {"action": "wait", "ms": 150}
    assert parse_dsl_line("ss") == {"action": "screenshot"}
    assert parse_dsl_line("fa Google Chrome") == {"action": "focus_app", "app": "Google Chrome"}
    assert parse_dsl_line("done Deployment live") == {"action": "done", "reason": "Deployment live"}
    assert parse_dsl_line("ask Delete pod?") == {"action": "ask_user", "reason": "Delete pod?"}
    assert parse_dsl_line("```") is None
    assert parse_dsl_line("# comment") is None
    assert parse_dsl_line('{"action":"wait","ms":50}') == {"action": "wait", "ms": 50}


def test_streaming_extractor_micro_dsl_zero_wait_and_edge_cases():
    # 逐字符流式输入 Micro-DSL：第 1 行在 `\n` 到达瞬间即刻吐出，支持 `<think>` 过滤与含 `<` 字符的文本行，尾行由 flush() 收尾
    ext = StreamingActionExtractor()
    stream = "<think>brief thought</think>c 500 292 ax_search\nt a<b && <<EOF\nk Command+l"
    emitted_at: list[tuple[int, dict]] = []
    for idx, ch in enumerate(stream):
        for obj in ext.feed(ch):
            emitted_at.append((idx, obj))
    for obj in ext.flush():
        emitted_at.append((len(stream), obj))

    assert len(emitted_at) == 3
    # 第 1 条动作在首行换行符处就立刻派发，远早于整段结束
    assert emitted_at[0][0] < stream.index("t a<b")
    assert emitted_at[0][1] == {"action": "click", "x": 500.0, "y": 292.0, "id": "ax_search"}
    assert emitted_at[1][1] == {"action": "type", "text": "a<b && <<EOF"}
    assert emitted_at[2][1] == {"action": "press", "keys": ["Command", "l"]}


def test_streaming_extractor_multiline_done_preserved():
    # 多行 done 回答不得在首个换行符处截断，同时前置动作依然保持零等待逐行派发
    ext = StreamingActionExtractor()
    stream = "c 500 300\ndone 中概股今日表现如下：\n- 纳斯达克中国金龙指数 (HXC)：-1.20%\n- 腾讯 (TCEHY)：43.44 美元"
    emitted_during_feed: list[dict] = []
    for ch in stream:
        emitted_during_feed.extend(ext.feed(ch))
    assert emitted_during_feed == [{"action": "click", "x": 500.0, "y": 300.0}]
    flushed = ext.flush()
    assert len(flushed) == 1
    assert flushed[0]["action"] == "done"
    assert "纳斯达克中国金龙指数" in flushed[0]["reason"]
    assert "43.44 美元" in flushed[0]["reason"]

    # 裸 done 后紧跟多行要点也应完整拼接并去掉占位符 completed
    ext2 = StreamingActionExtractor()
    ext2.feed("done\n1. 北京：晴 18°C\n2. 上海：多云 21°C")
    res2 = ext2.flush()
    assert len(res2) == 1
    assert res2[0]["reason"] == "1. 北京：晴 18°C\n2. 上海：多云 21°C"


def test_guardian_safety_gate():
    gate = GuardianSafetyGate(SafetyConfig())
    ax = {
        "app": "Chrome",
        "elements": [
            {"id": "ax_ok", "role": "AXButton", "title": "Deploy Production", "frame": [860, 490, 200, 60]},
            {"id": "ax_del", "role": "AXButton", "title": "Delete Cluster", "frame": [220, 490, 200, 60]},
            {"id": "ax_pwd", "role": "AXSecureTextField", "title": "Password", "focused": True, "secure": True, "frame": [400, 200, 300, 40]},
        ],
    }

    # 安全点击：<1ms 直接放行
    safe_cmd = normalize_action({"action": "click", "x": 750, "y": 722, "id": "ax_ok"}, 1280, 720)
    assert safe_cmd is not None
    v_safe = gate.evaluate(safe_cmd, ax, 1280, 720)
    assert v_safe.approved is True
    assert v_safe.risk_level == "safe"
    assert v_safe.eval_ms < 5.0

    # 高危按钮：即使不给 ax_id，仅靠坐标命中 [220..420, 490..550] 中心 (250, 722) 也必须拦住！
    del_cmd = normalize_action({"action": "click", "x": 250, "y": 722}, 1280, 720)
    assert del_cmd is not None
    v_del = gate.evaluate(del_cmd, ax, 1280, 720)
    assert v_del.approved is False
    assert v_del.requires_confirmation is True
    assert v_del.risk_level == "high"

    # 密码框聚焦输入：硬拦截
    type_cmd = normalize_action({"action": "type", "text": "my-secret"}, 1280, 720)
    assert type_cmd is not None
    v_pwd = gate.evaluate(type_cmd, ax, 1280, 720)
    assert v_pwd.approved is False
    assert v_pwd.risk_level == "blocked"

    # 危险命令行输入：需人工确认
    ax_no_pwd = {"app": "Terminal", "elements": []}
    rm_cmd = normalize_action({"action": "type", "text": "sudo rm -rf /tmp/foo"}, 1280, 720)
    assert rm_cmd is not None
    v_rm = gate.evaluate(rm_cmd, ax_no_pwd, 1280, 720)
    assert v_rm.approved is False
    assert v_rm.requires_confirmation is True
