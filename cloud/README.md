# Skydive-Cloud

**Skydive 风格超低延迟云端桌面操控引擎**，提供标准 OpenAI / Anthropic 流式多模态模型接入、Freefall 原生客户端 `/v1/session` 协议桥接、以及本地 Loopback MCP Server。

核心能力：
- **视觉 KV 缓存预填（Shadow KV Prefill）**：结合 `input.wake` 信号与 64-Token 对齐桥接，在用户输入间隙提前预填当前屏幕视觉 KV，实测视觉缓存命中率达 **96%**（自建 A100 `Qwen3.8-Flash-Next` 首动作中位数 **`93.9 ms`**，冷切屏 540p **`225.7 ms`**）。
- **极简行式 Micro-DSL 零等待流式解析**：覆盖 17 个桌面原语 + 2 个终态动词，每收到换行符即刻解析、过安全护栏并派发执行（同时兼容标准 NDJSON 输出模式 `SKYDIVE_OUTPUT_FORMAT=json`）。
- **亚毫秒两级 Guardian 安全护栏**：`~0.012 ms` 确定性拦截密码框、高危按钮与破坏性快捷键，支持前端确认与 `<5 ms` 硬件级 Barge-In 中断。
- **Freefall 协议桥接与本地 MCP Server**：原生对接 `client/` 的 13 字节二进制帧与按需 `ax.query`，并暴露 8 个标准 stdio MCP 工具供 Claude Code / Codex / Cursor 调用。

## 快速运行

```bash
# 1. 安装依赖
pip install -e ".[mcp,dev]"

# 2. 配置环境变量或 ~/.config/skydive/cloud.env（参考 .env.example）
python3 scripts/run_local_cloud.py 8766

# 3. 运行测试（18 tests）
PYTHONPATH=. pytest tests -v
```
