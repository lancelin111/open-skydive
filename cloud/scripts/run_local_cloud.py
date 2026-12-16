#!/usr/bin/env python3
"""Skydive-Cloud 本地按需启动脚本（不依赖临时目录，默认读取 ~/.config/skydive/cloud.env）。

用法：
  python3 cloud/scripts/run_local_cloud.py [port]
"""

from __future__ import annotations

import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aiohttp import web

from skydive_cloud.config import CloudConfig, LLMBackendConfig
from skydive_cloud.server import SkydiveCloudServer


def _load_env_file(path: pathlib.Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def main() -> int:
    _load_env_file(pathlib.Path.home() / ".config" / "skydive" / "cloud.env")

    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("SKYDIVE_PORT", "8766"))
    base_url = os.environ.get("SKYDIVE_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    api_key = os.environ.get("SKYDIVE_API_KEY", "").strip()
    model = os.environ.get("SKYDIVE_MODEL", "qwen3.8-flash-next").strip()
    max_tokens = int(os.environ.get("SKYDIVE_MAX_TOKENS", "384"))

    cfg = CloudConfig(
        host="127.0.0.1",
        port=port,
        prewarm_on_reserve=True,
        fast_backend=LLMBackendConfig(
            base_url=base_url,
            api_key=api_key,
            model=model,
            protocol=os.environ.get("SKYDIVE_PROTOCOL", "openai").strip() or "openai",
            temperature=0.0,
            max_tokens=max_tokens,
            disable_thinking=True,
            timeout_s=15.0,
        ),
    )
    server = SkydiveCloudServer(cfg)
    print(
        f"[skydive-cloud] Ready on http://127.0.0.1:{port} "
        f"(Skydive WS: /realtime/sd/{{id}} | Freefall WS: /v1/session | Model: {cfg.fast_backend.model} | max_tokens={max_tokens})",
        flush=True,
    )
    web.run_app(server.build_app(), host="127.0.0.1", port=port, print=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
