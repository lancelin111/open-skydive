<p align="center">
  <img src="assets/hero-architecture.png" alt="Open-Skydive Architecture Banner" width="100%" />
</p>

<h1 align="center">Open-Skydive</h1>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-22c55e" alt="License: MIT"></a>
  <a href="https://github.com/walidboulanouar/freefall"><img src="https://img.shields.io/badge/built%20on-Freefall%20v0.2.0-0ea5e9" alt="Built on Freefall"></a>
  <img src="https://img.shields.io/badge/macOS-14%2B-black?logo=apple" alt="macOS 14+">
  <img src="https://img.shields.io/badge/Python-3.10%2B-3b82f6" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/Swift-6%20Native-f59e0b" alt="Swift 6 Native">
  <img src="https://img.shields.io/badge/tests-18%20Python%20%2B%20477%20Swift-a78bfa" alt="Tests Passing">
</p>

<p align="center">
  <b>Sub-100ms open-source real-time computer use for macOS. Talk, it acts. Touch your mouse, it yields.</b>
</p>

<p align="center">
  <b>English</b> &nbsp;|&nbsp; <a href="README_zh-CN.md">简体中文</a>
</p>

<p align="center">
  <img src="assets/demo-realtime.gif" alt="Live Open-Skydive demo: streaming search + click + 0.01ms Guardian safety hold with Qwen4-35B-A3B on consumer GPU" width="820" />
  <br />
  <sub><i>Live capture with self-hosted Qwen4-35B-A3B on a consumer GPU: 3-action streaming search (168 ms first action), cold 540p deploy click (218 ms, 0.0 px error), and 0.010 ms Guardian interception on "Delete Cluster".</i></sub>
</p>

Open-Skydive pairs **[Freefall](https://github.com/walidboulanouar/freefall)**'s native macOS Swift client with a purpose-built, ultra-low-latency cloud control engine (**Skydive-Cloud**) and a local **MCP server**. It brings OpenAI Skydive-class responsiveness to open-weight multimodal models on **consumer GPUs**—hitting **`93.9 ms` median first-action latency** with **`Qwen4-35B-A3B`** (MoE) and **`~150–350 ms`** across common RTX 4090 / 5090 or Apple Silicon setups (`Qwen2.5-VL-7B`, `Qwen3-VL-8B`, `UI-TARS-7B`).

---

## Quick Start

Requires **macOS 14+** (Apple Silicon recommended), **Xcode Command Line Tools** (`xcode-select --install`, no full Xcode needed), **Python 3.10+**, and any OpenAI- or Anthropic-compatible streaming vision model.

```bash
git clone https://github.com/lancelin111/open-skydive && cd open-skydive

# 1. Install the cloud engine + MCP dependencies
python3 -m venv .venv && source .venv/bin/activate
pip install -e "./cloud[mcp,dev]"

# 2. Configure your model endpoint (local vLLM / SGLang / MLX / Ollama or cloud API)
mkdir -p ~/.config/skydive
cp cloud/.env.example ~/.config/skydive/cloud.env && chmod 600 ~/.config/skydive/cloud.env
# Edit ~/.config/skydive/cloud.env with SKYDIVE_BASE_URL, SKYDIVE_API_KEY, SKYDIVE_MODEL

# 3. Start Skydive-Cloud (WebSocket /v1/session + Web console + loopback /mcp/*)
python3 cloud/scripts/run_local_cloud.py 8766
```

In a second terminal, build and launch the native macOS app with a **stable local signing identity** (so macOS keeps all privacy permissions across rebuilds):

```bash
FREEFALL_CONFIG=debug FREEFALL_LOCAL_SIGN=1 client/scripts/bundle.sh
open client/build/Freefall.app
```

Point Freefall's Brain URL to `ws://127.0.0.1:8766/v1/session`, switch to **Drive** mode, and press **`⇧⌥Space`** from any app to speak or type a task. Open `http://127.0.0.1:8766/` in your browser for live latency telemetry and Guardian safety approvals.

---

## Background: Skydive, Freefall, and Why We Built Open-Skydive

### OpenAI Skydive & How It Achieves Real-Time Control

On **December 14, 2026**, OpenAI introduced **Skydive** alongside the *GPT-6.1 Terra System Card (Skydive Appendix)* and macOS ChatGPT (`com.openai.sky.dive`). Compared to traditional screenshot-and-poll GUI agents (2–5 seconds per step), Skydive delivered a **17×–26× single-step speedup** (`~150–300 ms` per step, up to ~300 actions/min) with instant human takeover.

Architecture analysis (see [docs/](docs/)) shows that Skydive's 43 MB macOS app ships **zero local ML weights**. Instead, its speed comes from eliminating every serial bottleneck across client, network, and cloud:
- **Zero-copy capture & native execution:** `ScreenCaptureKit` + hardware `VideoToolbox` H.264/HEVC encoding (`~1.3–1.5 ms/frame`), macOS Accessibility (`AXUIElement`) deltas, 48 kHz Opus audio, native `CGEvent`/HID actions, and a hardware `CGEventTap` arbiter ("Your Mouse Wins").
- **Pre-warmed low-jitter transport:** `LiveKitWebRTC` with idle session reservation (`rtc_reservation`), stateless Edge Relays, and stateful cloud transceivers multiplexing media and control on one connection.
- **Streaming multimodal cloud & inline safety:** A single streaming multimodal model reusing continuous visual KV state, paired with synchronous activation probes instead of slow post-hoc safety calls.

### Standing on the Shoulders of Freefall

In the open-source ecosystem, **[walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)** is the gold standard for native macOS computer-use clients. Its Swift 6 three-layer architecture (`FreefallCore` / `FreefallClient` / `FreefallApp`), 470+ unit tests, machine-readable protocol spec ([protocol/freefall-protocol.v1.json](protocol/freefall-protocol.v1.json)), `ScreenCaptureKit` change-gated capture, `CGEventField(91/92)` background click delivery, password-field protections, and hardware `UserInputTap` Barge-In are genuinely remarkable craftsmanship. **Open-Skydive's entire macOS client builds directly on Freefall's foundation.**

Because Freefall is designed first for universal out-of-the-box compatibility with public commercial APIs, its default cloud path faces inherent public-API latency ceilings:
- **Sequential speech pipeline:** Local silence detection (`500 ms` hangover) + standalone STT (`~300 ms`) spend ~800 ms before planning even starts.
- **Full-image recomputation every turn:** Stateless HTTP APIs re-encode and re-prefill the full screenshot on every step (`700–1,200 ms`).
- **Serial safety-model calls:** Calling an external safety decider model adds another `~400 ms` to regular clicks.
- **No true video track in public Realtime APIs:** Public Realtime endpoints lack real video streams, forcing image polling down to `0.5 FPS`.

Stacked together, standard public-API pipelines typically land around **~1.5–2.5 seconds per step**. Open-Skydive plugs directly into Freefall's clean `/v1/session` protocol with a dedicated low-latency cloud engine that removes those serial bottlenecks—while staying 100% open-source and model-agnostic.

---

## Comparison with Mainstream Models & Solutions

<p align="center">
  <img src="assets/en/latency-comparison.png" alt="Open-Skydive vs Mainstream Computer-Use Models and Stacks" width="100%" />
</p>

<details open>
<summary><b>Live End-to-End Benchmark Output (<code>python3 -m skydive_cloud bench</code> with Qwen4-35B-A3B on Consumer GPU)</b></summary>
<p align="center">
  <img src="assets/live-benchmark-proof.png" alt="Live terminal output of skydive_cloud bench showing 87.4ms TTFT P50, 130.3ms First Action P50, 0.025ms Guardian safety hold, and Barge-In interrupt" width="100%" />
</p>
</details>

| Solution / Model Stack | Typical First-Action Latency | Vision & Caching Strategy | Safety Gate | Hardware & Openness | Everyday macOS Ergonomics |
| :--- | :---: | :--- | :---: | :--- | :--- |
| **Flagship Commercial APIs**<br/>*(Claude Sonnet 4 / GPT-5)* | `~1,500 – 3,000 ms` | Discrete full screenshots per turn; cloud RTT + JSON overhead | App-specific | Zero local GPU; closed-source API | Requires custom client & permissions |
| **Fast Commercial Vision APIs**<br/>*(Gemini Flash / Claude Haiku)* | `~800 – 1,400 ms` | Discrete full screenshots; faster TTFT, no persistent visual KV | App-specific | Zero local GPU; low API cost | Requires custom client & permissions |
| **Freefall Default Public-API Mode**<br/>*(Native client + public LLMs)* | `~1,500 – 2,000 ms` | Change-gated stream + discrete cloud LLM (Live preview `0.5 FPS`) | `~400 ms` serial Decider | Zero local GPU; MIT open-source | Best-in-class native app, 4 modes, Esc×2 |
| **OpenAI Skydive**<br/>*(GPT-6.1 Terra, closed-source)* | **`~150 – 300 ms`** | Native H.264 WebRTC stream + continuous visual KV cache | Inline activation probes | Closed-source, subscription-bound | Full-duplex voice/video, overlays, Barge-In |
| **Open-Skydive (Consumer GPU · 7B Dense)**<br/>*(RTX 4070 Ti S / 4080 / Mac 16–24 GB)* | **`~180 – 380 ms`** | Wake-triggered Shadow KV + 540p/720p full view + live AX | **`0.012 ms`** local Guardian | Mainstream consumer GPU or Mac; MIT | On-device voice, multi-monitor, MCP |
| **Open-Skydive (Consumer GPU · MoE Measured)**<br/>*(RTX 4090 / 5090 + Qwen4-35B-A3B)* | **`93.9 ms`** *(KV hit)*<br/>**`225.7 ms`** *(cold screen)* | **96%** visual KV cache hit + zero-wait Micro-DSL stream | **`0.012 ms`** local Guardian | Enthusiast consumer GPU; MIT | On-device voice, remote, multi-monitor, MCP |

---

## How It Works

```mermaid
flowchart LR
    I[Voice / Hotkey / Remote / MCP] --> C
    subgraph Mac["macOS Native Client (Freefall Swift 6)"]
        C[ScreenCaptureKit + Live AX<br/>dual-monitor auto-follow]
        E[Executor + UserInputTap<br/>Drive / Background / Guide / Dry-run]
    end
    C -->|"WS /v1/session<br/>13B JPEG + input.wake"| S
    subgraph Cloud["Skydive-Cloud Engine (Python)"]
        S[Stateful Transceiver<br/>1-slot mailbox + Shadow KV] --> M[Fast Multimodal LLM<br/>Micro-DSL SSE stream]
        M -->|"each line on \\n"| G[Guardian Safety Gate<br/>0.012ms policy + AX check]
    end
    G -->|computer.commands| E
    E -->|fresh frames & acks| C
    U[You: Esc x2 or move mouse] -.->|< 5ms Barge-In| E
```

<p align="center">
  <img src="assets/en/architecture-flow.png" alt="Open-Skydive End-to-End Architecture" width="100%" />
</p>

- **Wake-triggered visual KV prefill.** The moment you open the command box or press your voice hotkey (`input.wake`), the cloud engine pre-warms the current viewport into the model's prefix cache while you speak (1–2 seconds). A fixed-length alignment bridge anchors the cache boundary cleanly after the vision tokens, yielding **96% visual KV cache hit** when your request arrives.
- **Micro-DSL zero-wait streaming.** Instead of verbose JSON tool calls, the planner streams compact one-line commands (`c 750 722`, `t weather today`, `k Command+l`, `fa Google Chrome`, `done summary`)—cutting output tokens by over 50%. Each line is parsed, safety-checked, and dispatched the instant `\n` arrives (`~35 ms/action` in multi-step bursts).
- **Sub-millisecond Guardian safety.** Deterministic policy rules + Accessibility bounding-box checks run in **`0.012 ms`**, blocking password fields, destructive commands (`sudo rm -rf`, `Cmd+Q`), and sensitive UI targets (Delete / Pay / Transfer) unless confirmed—with zero serial safety-model latency.
- **Imageless monotonic turn ledger.** Multi-step history stores only compact one-line text summaries, never old image bytes, so turn 10 runs just as fast as turn 1. Built-in frontmost-app grounding and stuck-repeat circuit breaking keep long runs reliable.

---

## Consumer GPU & Model Guide

`skydive-cloud` speaks standard **OpenAI and Anthropic SSE streaming APIs**. Our sub-100ms benchmark runs on **consumer GPUs with `Qwen4-35B-A3B`** (sparse MoE with only 3B active parameters per token), and any fast open-weight vision model served with **prefix caching** works out of the box:

| Consumer Hardware Tier | Recommended Open-Weight Vision / GUI Models | Serving Engine (Enable Prefix Cache) | Expected First-Action Latency |
| :--- | :--- | :--- | :---: |
| **Flagship Consumer GPU (RTX 4090 / 5090, 24–32 GB)**<br/>or **Apple Silicon (32–64 GB Unified Memory)** | **`Qwen4-35B-A3B` (MoE INT4, benchmarked)**, `Qwen3-VL-30B-A3B (MoE)`, `Qwen3-VL-8B`, `Qwen2.5-VL-7B-Instruct (FP16)`, `UI-TARS-1.5-7B` | `vLLM --enable-prefix-caching` / `SGLang` / `mlx-vlm` | **`~95 – 260 ms`** |
| **Mid-Range Consumer GPU (RTX 4060 Ti / 4070 Ti S / 4080 16 GB / 3090 24 GB)**<br/>or **Apple Silicon (16–24 GB)** | **`Qwen2.5-VL-7B-Instruct (AWQ/INT4)`**, `Qwen3-VL-4B`, `UI-TARS-7B (INT4)`, `GUI-Owl-7B`, `InternVL3-8B (INT4)` | `vLLM (AWQ + prefix-caching)` / `SGLang` / `llama.cpp` | **`~180 – 380 ms`** |
| **Entry Consumer GPU (RTX 3060 12 GB / 4060 8 GB)** | **`Qwen2.5-VL-3B-Instruct`**, `Qwen3-VL-2B / 4B (4-bit)`, `UI-TARS-2B`, `MiniCPM-V` | `llama.cpp server` / `Ollama` / `vLLM` | **`~250 – 550 ms`** |
| **No Local GPU (Cloud API)** | Any fast OpenAI/Anthropic-compatible vision API (`Gemini 2.5 Flash`, `Claude Haiku`, cloud `Qwen-VL Flash`) | Set URL & key in `~/.config/skydive/cloud.env` | Depends on RTT + provider TTFT |

> **Example — serving `Qwen4-35B-A3B` (or `Qwen2.5-VL-7B-Instruct`) on a single RTX 4090 / 5090 with `vLLM`:**
> ```bash
> vllm serve Qwen/Qwen4-35B-A3B \
>   --port 8000 --enable-prefix-caching --limit-mm-per-prompt '{"image": 1}'
> ```
> Then set `SKYDIVE_BASE_URL=http://127.0.0.1:8000` and `SKYDIVE_MODEL=Qwen/Qwen4-35B-A3B` in `~/.config/skydive/cloud.env`.

---

## Features

- **Native macOS app (`client/`).** Menu-bar & floating command panel built in Swift 6 on top of Freefall v0.2.0. Four execution modes: **Dry-run**, **Background** (AX/PID actions without moving your cursor), **Drive** (native HID), and **Guide** (visual overlay annotations only).
- **Multi-monitor auto-follow & sleep resilience.** Automatically detects and switches `ScreenCaptureKit` to whichever display holds the frontmost or newly opened app, recovers seamlessly after macOS screen lock/sleep, and auto-reconnects if the local server restarts.
- **Voice that stays on your Mac.** Built-in on-device speech recognition via Apple `SFSpeechRecognizer` + `AVAudioEngine` (automatically skipping virtual loopback mics like `MiRemoteV` or `BlackHole`). Press `⇧⌥Space` (or hold a Bluetooth remote key mapped via SayAll) to speak from anywhere; release to send, or tap once for hands-free auto-submit.
- **Zero focus stealing.** Before running any real keyboard or mouse command (including MCP calls), the client dismisses its floating command box and calls `NSApp.deactivate()` so keystrokes never land in Freefall's own input field.
- **Hardware Barge-In.** Move the mouse or double-tap `Esc` at any moment to halt execution, release all held modifier keys, and cancel the in-flight cloud SSE stream in `<5 ms`.
- **Built-in telemetry console.** Visit `http://127.0.0.1:8766/` for real-time P50 latency KPIs, prefix-cache hit ratios, streaming Micro-DSL logs, and interactive Guardian confirmation dialogs.

<p align="center">
  <img src="assets/en/dashboard-preview.png" alt="Skydive-Cloud Telemetry Console and Floating Voice Command Box" width="100%" />
</p>

---

## Use It from Other Agents (MCP)

Open-Skydive includes a loopback-only (`127.0.0.1`) stdio **MCP server** (`cloud/skydive_cloud/mcp_server.py`) that gives coding agents real-time eyes and hands on your Mac:

```bash
# Example for Claude Code CLI (Codex / Cursor use the exact same stdio command)
claude mcp add -s user skydive \
  -e SKYDIVE_CLOUD_URL=http://127.0.0.1:8766 \
  -- "$(pwd)/.venv/bin/python" "$(pwd)/cloud/skydive_cloud/mcp_server.py"
```

| MCP Tool | Purpose |
| :--- | :--- |
| `skydive_health` | Check cloud engine status, active model, and connected macOS clients |
| `skydive_observe` | Return a live `1280×720` JPEG screenshot + on-demand Accessibility tree (`ax.query`) of the frontmost or specified app |
| `skydive_run_task` | Delegate a natural-language desktop task to the visual closed-loop engine |
| `skydive_task_status` / `skydive_tasks` | Inspect task steps, timings, and final answers |
| `skydive_act` | Execute atomic commands (`open`, `click`, `type`, `press`, `scroll`, `wait`) gated by Guardian safety rules |
| `skydive_stop` | Immediately trigger emergency stop (hardware Barge-In) |
| `skydive_set_mode` | Switch between session-negotiated execution modes (e.g., `drive` / `dry-run`) |

---

## Permissions & Safety

On first launch, grant macOS privacy permissions once in **System Settings → Privacy & Security**. Using `FREEFALL_LOCAL_SIGN=1` signs every rebuild with a persistent local certificate in its own keychain so macOS never resets your permissions.

| Permission | Why it is needed |
| :--- | :--- |
| **Screen & System Audio Recording** | Streams live display frames to the local engine via `ScreenCaptureKit` |
| **Accessibility** | Reads UI element trees (`ax.query`), executes Background AX actions, and checks password fields |
| **Input Monitoring** | Runs the listen-only `UserInputTap` so moving the mouse or double-tapping `Esc` stops the agent immediately |
| **Microphone & Speech Recognition** | Captures on-device voice dictation when you press the wake shortcut |

- **Loopback isolation:** `/mcp/*` HTTP endpoints strictly reject non-loopback peers.
- **No hardcoded secrets:** API keys live only in `~/.config/skydive/cloud.env` (`chmod 600`) or environment variables and are never exposed by `/health` or telemetry.
- **Password protection:** Focused or targeted macOS secure text fields are unconditionally hard-blocked by Guardian.

---

## Project Layout & Tests

```text
open-skydive/
├── cloud/                  # Skydive-Cloud engine, Freefall /v1/session adapter, MCP server, dashboard (18 pytest tests)
├── client/                 # Native macOS Swift 6 client built on Freefall v0.2.0 (477 Swift tests; see client/PATCHES.md)
├── protocol/               # Machine-readable Freefall v1 wire contract (freefall-protocol.v1.json)
├── docs/                   # Deep-dive architecture & latency analysis reports
├── assets/                 # English & Chinese architecture diagrams, benchmark charts, UI previews
├── Makefile                # One-command test, bundle, serve, and benchmark shortcuts
├── LICENSE                 # MIT License
└── THIRD_PARTY_NOTICES.md  # Upstream Freefall attribution & license notice
```

Run the full regression suite (18 Python tests + 477 Swift tests):

```bash
make test
```

---

## Acknowledgments & License

- **Huge thanks to [walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)** (`v0.2.0`, MIT License). The entire native macOS client (`client/`) and wire protocol specification (`protocol/`) are built directly upon the extraordinary engineering of Walid Boulanouar and the Freefall contributors. If you find Open-Skydive useful, please go star **[Freefall](https://github.com/walidboulanouar/freefall)** too!
- Released under the **MIT License**. See [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for details.
