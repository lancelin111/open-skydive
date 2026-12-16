#!/usr/bin/env python3
"""Skydive + Freefall 本地 MCP Server（stdio 传输，适配 Claude Code / Codex / Cursor 等任意 MCP 客户端）。

通过本机 loopback HTTP (`SKYDIVE_CLOUD_URL`，默认 `http://127.0.0.1:8766`) 直接桥接到正在运行的
`skydive-cloud`（4+1× A100 Qwen3.8-Flash-Next）与 `Freefall.app` 原生 macOS 客户端，
让 Claude Code / Codex / Cursor 等本地 Agent 具备实时看屏（JPEG + AX）和百毫秒级 Mac 桌面操控能力。
"""

from __future__ import annotations

import json
import os
from typing import Any, Literal
from urllib.parse import quote

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ImageContent, TextContent

Mode = Literal["dry-run", "background", "drive", "guide"]

DEFAULT_BASE_URL = os.environ.get("SKYDIVE_CLOUD_URL", "http://127.0.0.1:8766").rstrip("/")


def _base_url() -> str:
    return os.environ.get("SKYDIVE_CLOUD_URL", DEFAULT_BASE_URL).rstrip("/")


async def _req(method: str, path: str, *, payload: dict[str, Any] | None = None, timeout: float = 60.0) -> dict[str, Any]:
    url = f"{_base_url()}{path}"
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            resp = await client.request(method, url, json=payload)
    except httpx.ConnectError as exc:
        raise RuntimeError(
            f"无法连接 skydive-cloud ({url})，请确认本地 skydive-cloud 服务与 Freefall.app 已启动。"
        ) from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"请求 skydive-cloud 失败 ({url}): {exc}") from exc

    try:
        data = resp.json()
    except Exception:
        data = {"raw": resp.text}

    if resp.status_code >= 400:
        msg = data.get("error") if isinstance(data, dict) else str(data)
        raise RuntimeError(f"skydive-cloud 返回错误 HTTP {resp.status_code}: {msg}")
    return data if isinstance(data, dict) else {"value": data}


def build_mcp() -> FastMCP:
    mcp = FastMCP("skydive")

    @mcp.tool()
    async def skydive_health() -> dict[str, Any]:
        """检查本地 skydive-cloud 引擎状态、当前推理模型与在线 Freefall.app 客户端数量。"""
        return await _req("GET", "/health", timeout=10.0)

    @mcp.tool()
    async def skydive_observe(include_image: bool = True, app: str | None = None) -> list[TextContent | ImageContent]:
        """获取当前 Mac 实时桌面截图（JPEG）、前台应用名、运行模式、实时 AX 控件树摘要和最近任务状态。

        - `include_image`: 是否附带实时 JPEG 截图（默认 `True`）。
        - `app`: 可选指定读取某个应用的 Accessibility 控件树（例如 `"Google Chrome"`），留空则读取当前前台应用。
        """
        path = "/mcp/observe"
        if app and app.strip():
            path = f"/mcp/observe?app={quote(app.strip(), safe='')}"
        data = await _req("GET", path, timeout=15.0)
        frame = data.get("frame")
        jpeg_b64: str | None = None
        if isinstance(frame, dict):
            jpeg_b64 = frame.pop("jpeg_b64", None)
        else:
            data["warning"] = "当前未收到屏幕画面（可能是刚锁屏唤醒或录屏采集尚未就绪），请勿猜测屏幕内容。"
        out: list[TextContent | ImageContent] = [
            TextContent(type="text", text=json.dumps(data, ensure_ascii=False)),
        ]
        if include_image and jpeg_b64:
            out.append(ImageContent(type="image", data=jpeg_b64, mimeType="image/jpeg"))
        return out

    @mcp.tool()
    async def skydive_run_task(
        text: str,
        mode: Mode | None = None,
        wait: bool = True,
        timeout_s: float = 45.0,
    ) -> dict[str, Any]:
        """向 Skydive + Freefall 派发自然语言桌面任务（由 Qwen3.8-Flash-Next 视觉闭环自动执行）。

        - `text`: 任务描述，例如「打开 Google Chrome 搜一下今天中概股走势并总结」。
        - `mode`: 可选临时切换模式（`drive` / `background` / `guide` / `dry-run`），默认沿用 Freefall 当前模式。
        - `wait`: 默认 `True` 同步等待任务结束并返回完整步骤与答案；设为 `False` 可立刻拿到 `task_id` 异步轮询。
        """
        payload: dict[str, Any] = {"text": text, "wait": wait, "timeout_s": timeout_s}
        if mode is not None:
            payload["mode"] = mode
        return await _req("POST", "/mcp/run_task", payload=payload, timeout=max(15.0, float(timeout_s) + 10.0))

    @mcp.tool()
    async def skydive_task_status(task_id: str) -> dict[str, Any]:
        """按任务 ID 查询单个 Skydive 桌面任务的执行步骤、耗时和最终回答。"""
        safe_id = quote(str(task_id).strip(), safe="")
        return await _req("GET", f"/mcp/task_status/{safe_id}", timeout=10.0)

    @mcp.tool()
    async def skydive_tasks() -> dict[str, Any]:
        """列出当前会话中正在运行与历史完成的 Skydive 桌面任务。"""
        return await _req("GET", "/mcp/tasks", timeout=10.0)

    @mcp.tool()
    async def skydive_act(lines: list[str]) -> dict[str, Any]:
        """直接在在线的 Freefall.app 客户端按顺序执行原子命令（坐标为最新观察帧的像素坐标）。

        常用语法示例：
        - `open "Google Chrome"`
        - `click 640 360` / `double 640 360` / `click 640 360 right`
        - `press cmd+l` / `press return` / `press escape`
        - `type "今天的天气"`
        - `scroll 640 360 0 -240`
        - `wait 500`
        """
        return await _req("POST", "/mcp/act", payload={"lines": lines}, timeout=30.0)

    @mcp.tool()
    async def skydive_stop() -> dict[str, Any]:
        """立即急停当前正在执行的 Skydive 桌面任务并释放挂起指令（硬件级 Barge-In）。"""
        return await _req("POST", "/mcp/stop", timeout=10.0)

    @mcp.tool()
    async def skydive_set_mode(mode: Mode) -> dict[str, Any]:
        """在当前 Freefall 会话已协商允许的模式内切换（如 drive 与 dry-run 之间互切，不能越权切换客户端未开启的模式）。"""
        return await _req("POST", "/mcp/set_mode", payload={"mode": mode}, timeout=10.0)

    return mcp


def main() -> None:
    build_mcp().run(transport="stdio")


if __name__ == "__main__":
    main()
