"""云端引擎零硬编码配置模块（支持环境变量与命令行覆盖）。"""

from __future__ import annotations

import dataclasses
import os


def _env_bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() not in ("0", "false", "no", "off", "")


@dataclasses.dataclass
class LLMBackendConfig:
    """上游推理引擎配置（默认对接 Flash-SM80 / OpenAI 兼容 SSE 流式接口）。"""

    base_url: str = "http://127.0.0.1:8000"
    api_key: str = ""
    model: str = "qwen3.8-flash-next"
    protocol: str = "openai"  # "openai" (/v1/chat/completions 直通省一层转换) | "anthropic" (/v1/messages)
    temperature: float = 0.0
    max_tokens: int = 384
    disable_thinking: bool = True
    timeout_s: float = 15.0

    @property
    def configured(self) -> bool:
        return bool(self.base_url.strip())


@dataclasses.dataclass
class PerceptionConfig:
    """三档视觉路由与脏区 ROI 裁剪参数。"""

    full_max_width: int = 1280
    full_max_height: int = 720
    medium_max_width: int = 960
    medium_max_height: int = 544
    coarse_max_width: int = 640
    coarse_max_height: int = 384
    default_full_tier: str = "medium_540p"  # "medium_540p" (510 tok, 冷帧 ~168-216ms) | "full_720p" (920 tok)
    roi_size: int = 512
    jpeg_quality: int = 80
    static_diff_threshold: float = 0.0025  # 像素变化占比 <0.25% 视为静帧跳过
    roi_area_ratio_max: float = 0.38       # 脏区面积占比 <=38% 走 512x512 局部 ROI 快路径 (~180ms)
    pixel_delta_threshold: int = 14        # 单通道像素差 >14 判定为脏像素
    ax_fastpath_enabled: bool = True       # AX 树完整且界面微变时走纯 AX 极速路径 (~113ms)


@dataclasses.dataclass
class SafetyConfig:
    """两级 Guardian 安全护栏策略。"""

    enabled: bool = True
    strict_confirm_keywords: tuple[str, ...] = (
        "delete",
        "remove",
        "drop database",
        "format",
        "purchase",
        "checkout",
        "pay now",
        "transfer",
        "wire",
        "sudo ",
        "rm -rf",
        "mkfs",
        "shutdown",
        "reboot",
        "kill -9",
        "删除",
        "清空",
        "转账",
        "支付",
        "付款",
        "确认下单",
    )
    confirm_timeout_s: float = 30.0
    block_secure_fields: bool = True


@dataclasses.dataclass
class CloudConfig:
    """Skydive-Cloud 完整服务配置。"""

    host: str = "127.0.0.1"
    port: int = 8765
    prewarm_on_reserve: bool = True
    output_format: str = "dsl"             # "dsl" (极简微动作行协议, -52% token) | "json" (NDJSON)
    max_history_entries: int = 40
    stall_upgrade_threshold: int = 2       # 连续 2 步界面无变化则自动升档（AX->ROI->540p->720p->慢脑）
    fast_backend: LLMBackendConfig = dataclasses.field(default_factory=LLMBackendConfig)
    slow_backend: LLMBackendConfig | None = None  # 可选慢脑兜底（如自建 DS-V4.1-Flash-1214-Fast）
    perception: PerceptionConfig = dataclasses.field(default_factory=PerceptionConfig)
    safety: SafetyConfig = dataclasses.field(default_factory=SafetyConfig)

    @classmethod
    def from_env(cls) -> "CloudConfig":
        fast = LLMBackendConfig(
            base_url=os.environ.get("SKYDIVE_LLM_BASE_URL", "http://127.0.0.1:8000").rstrip("/"),
            api_key=os.environ.get("SKYDIVE_LLM_API_KEY", ""),
            model=os.environ.get("SKYDIVE_LLM_MODEL", "qwen3.8-flash-next"),
            protocol=os.environ.get("SKYDIVE_LLM_PROTOCOL", "openai").strip().lower(),
            temperature=float(os.environ.get("SKYDIVE_LLM_TEMPERATURE", "0.0")),
            max_tokens=int(os.environ.get("SKYDIVE_LLM_MAX_TOKENS", "192")),
            disable_thinking=_env_bool("SKYDIVE_DISABLE_THINKING", True),
            timeout_s=float(os.environ.get("SKYDIVE_LLM_TIMEOUT_S", "15.0")),
        )
        slow: LLMBackendConfig | None = None
        slow_url = os.environ.get("SKYDIVE_SLOW_LLM_BASE_URL", "").strip()
        if slow_url:
            slow = LLMBackendConfig(
                base_url=slow_url.rstrip("/"),
                api_key=os.environ.get("SKYDIVE_SLOW_LLM_API_KEY", ""),
                model=os.environ.get("SKYDIVE_SLOW_LLM_MODEL", "DeepSeek-V4.1-Flash-Fast"),
                protocol=os.environ.get("SKYDIVE_SLOW_LLM_PROTOCOL", "openai").strip().lower(),
                temperature=0.0,
                max_tokens=256,
                disable_thinking=True,
                timeout_s=float(os.environ.get("SKYDIVE_SLOW_LLM_TIMEOUT_S", "20.0")),
            )
        return cls(
            host=os.environ.get("SKYDIVE_HOST", "127.0.0.1"),
            port=int(os.environ.get("SKYDIVE_PORT", "8765")),
            prewarm_on_reserve=_env_bool("SKYDIVE_PREWARM", True),
            output_format=os.environ.get("SKYDIVE_OUTPUT_FORMAT", "dsl").strip().lower(),
            max_history_entries=int(os.environ.get("SKYDIVE_MAX_HISTORY", "40")),
            stall_upgrade_threshold=int(os.environ.get("SKYDIVE_STALL_THRESHOLD", "2")),
            fast_backend=fast,
            slow_backend=slow,
            perception=PerceptionConfig(
                default_full_tier=os.environ.get("SKYDIVE_FULL_TIER", "medium_540p").strip().lower(),
                ax_fastpath_enabled=_env_bool("SKYDIVE_AX_FASTPATH", True),
                jpeg_quality=int(os.environ.get("SKYDIVE_JPEG_QUALITY", "80")),
            ),
            safety=SafetyConfig(
                enabled=_env_bool("SKYDIVE_SAFETY_ENABLED", True),
            ),
        )
