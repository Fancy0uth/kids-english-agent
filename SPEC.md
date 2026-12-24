# IoT 儿童英语口语 AI 玩偶云服务 MVP —— 系统架构规范（SPEC.md）

> 当前软件作品版见 [项目说明](docs/PROJECT.md) 和 [PRD §12](docs/PRD.md)。下文保留 Phase 1–3 的底座设计。Phase 4 的完整契约、升级与验收以 [docs/PRD.md](docs/PRD.md) 为准。现有六张表，新增 highlight_clip，并扩展 child_memory 跟进字段。入口、协议、Webhook 与日常操作见 [运行手册](docs/OPERATIONS.md)。Phase 5 增加[百炼双模型和电脑麦克风联调](docs/OPERATIONS.md#bailian)，沿用现有设备协议、双链路和存储结构。

## 1. 产品与架构总览
- **定位**：创业立项 Demo，面向未来刷入实体玩具芯片（ESP32-S3 / 4G Cat.1）联网售卖的**纯英语口语陪伴 AI 玩偶云服务**（无游戏性，无花哨 C 端可视化前端）。
- **核心架构**：
  ```text
  [实体玩具芯片 ESP32-S3 / 命令行模拟端]
           │  WebSocket (/ws/device，兼容 xiaozhi-esp32 协议 + 音频流 + abort打断)
           ▼
  [云端 IoT 实时网关 & 会话协调器 (FastAPI)]
     ├── 快链路 ──► [端到端实时语音大模型 (OpenAI / Qwen-Omni Realtime 兼容协议)]
     │              (音频直进直出、情绪/语气/中英混说原生理解、实时 response.cancel 打断)
     ├── 慢链路 ──► [异步记忆与口语分析器 (LLM 摘要 → 长期记忆 + 薄弱表达库)]
     ├── 安全与控本 ► [每日时长锁 / 睡前宵禁 / 高危安全词告警 / 空闲超时断连省算力]
     └── 云端管理 ──► [极简管理后台 (/admin + /api/admin/...)]
  ```

---

## 2. 目录结构
```text
kids-english-agent/
├── AGENTS.md
├── SPEC.md
├── TASKS.md
├── .env.example
├── requirements.txt
├── README.md
├── app/
│   ├── main.py                         # FastAPI 入口：lifespan、/ws/device、/api/admin、/admin
│   ├── check_bailian.py               # 百炼本地配置检查及可选的联网验证（--live）
│   ├── config.py                       # Pydantic 配置（Realtime 模型、异步记忆模型、控本超时等）
│   ├── db/
│   │   ├── database.py                 # SQLite 异步引擎
│   │   └── models.py                   # 5 张核心表：DeviceProfile, ChildMemory, SpeakingNote, ConversationTurn, SafetyEvent
│   ├── core/
│   │   ├── prompt_engine.py            # 幼教级 System Prompt 构建（5大痛点解法 + L1/L2/L3 + 动态注入记忆与口语短板 + 支持后台自定义覆盖）
│   │   ├── safety.py                   # 每日时长锁、跨零点宵禁、高危内容检测与告警落库
│   │   ├── memory_extractor.py         # 慢链路异步任务：优先调 LLM 提取结构化记忆与口语薄弱点（Mock 模式自带干净 fallback）
│   │   ├── device_registry.py          # 内存级在线设备注册表（在线状态、活跃会话数、最近心跳、强制下线/配置热更新）
│   │   └── realtime_bridge.py          # 核心桥接引擎：连接玩具网关与上游实时语音模型，处理双向音频、转写落库、Barge-in、空闲超时释放
│   ├── realtime/
│   │   ├── base.py                     # RealtimeSession / RealtimeProvider 抽象接口与标准事件定义
│   │   ├── openai_realtime.py          # 标准 OpenAI / Qwen-Omni Realtime WebSocket 双向流式实现（session.update / input_audio_buffer / response.cancel）
│   │   └── mock_realtime.py            # 零 Key 本地实时语音模拟引擎（模拟双向事件、合成可识别 PCM16 静音/提示帧、支持打断测试）
│   ├── iot/
│   │   ├── codec.py                    # AudioCodec 抽象（PCM16 原生直通 + 可选 Opus 编解码优雅降级）
│   │   └── ws_device.py                # /ws/device 端点（兼容 xiaozhi-esp32 协议：hello/listen/abort/tts/binary audio + 文本调试帧）
│   └── api/
│       └── admin.py                    # 云端管理后台 REST API（/api/admin/...）
├── scripts/
│   ├── mock_toy_cli.py                 # 命令行模拟端（--mic 连续对话，--mic --manual 逐句按键）
│   ├── duplex.py                       # 电脑端播放暂停、恢复、回声过滤与响应时间估算
│   └── windows_audio.py                # 用 WinMM 录放 16 kHz 单声道 PCM16
├── static/
│   └── admin.html                      # 云服务器极简管理后台（设备在线状态、档案/Prompt/模型热配置、对话/记忆/安全日志）
└── tests/
    ├── test_realtime_core.py           # Phase 1：数据库、Prompt、安全、Realtime 桥接、异步记忆与空闲超时测试
    ├── test_iot_gateway.py             # Phase 2：xiaozhi-esp32 芯片协议握手、音频帧、打断与 CLI 模拟测试
    └── test_admin_e2e.py               # Phase 3：管理后台全套 API、热配置生效、宵禁/告警全链路测试
```

---

## 3. 数据库表设计（SQLite）
1. `device_profile`（每台联网玩偶的云端配置与档案）
   - `id`, `device_id` (unique, 如 `"toy-esp32-001"`), `device_name` (默认 `"英语陪伴玩偶 01"`), `child_nickname` (默认 `"乐乐"`), `child_age` (默认 6), `english_level` (`"L1"` / `"L2"` / `"L3"`), `realtime_model` (可为空，空则用全局配置), `realtime_voice` (首次注册取全局音色，百炼默认为 `Tina`), `custom_system_prompt` (可选，后台自定义补充指令), `daily_limit_minutes` (默认 30), `curfew_start` (默认 `"21:30"`), `curfew_end` (默认 `"07:00"`), `used_seconds_today` (默认 0), `last_reset_date`, `last_seen_at`, `created_at`
2. `child_memory`（大模型异步提炼的长期记忆）
   - `id`, `device_id`, `category` (`"interest"` | `"life_event"` | `"personality"`), `content`, `created_at`
3. `speaking_note`（大模型异步提炼的真实英语口语薄弱点/复练表达）
   - `id`, `device_id`, `expression`, `note` (如“常把 went 说成 goed，适合在聊天中自然示范”), `source` (`"llm_extracted"` | `"admin_assigned"`), `mastery_level` (0~5), `next_review_at`, `created_at`
4. `conversation_turn`（真实转写对话日志）
   - `id`, `device_id`, `role` (`"child"` | `"agent"`), `transcript`, `duration_seconds`, `created_at`
5. `safety_event`（未成年人保护与拦截日志）
   - `id`, `device_id`, `event_type` (`"safety_input"` | `"safety_output"` | `"curfew"` | `"daily_limit"` | `"idle_timeout"`), `detail`, `created_at`

---

## 4. IoT 芯片接入协议（`/ws/device` — 兼容 `xiaozhi-esp32`）
- **握手**：
  - 芯片 → 云端：`{"type": "hello", "version": 1, "transport": "websocket", "device_id": "toy-esp32-001", "audio_params": {"format": "pcm" | "opus", "sample_rate": 16000, "channels": 1, "frame_duration": 60}}`
  - 云端 → 芯片：`{"type": "hello", "transport": "websocket", "session_id": "...", "audio_params": {"format": "...", "sample_rate": 16000, "channels": 1, "frame_duration": 60}}`
- **交互控制帧**：
  - 芯片 → 云端：
    - `{"type": "listen", "state": "start" | "stop", "mode": "auto" | "manual"}`
    - 连续收音在 `listen.start` 中显式发送 `"mode":"auto","continuous":true`，一次开启可多轮双向收发。仅该模式允许指定 `silence_duration_ms`（200–6000 的整数毫秒）。电脑 `--mic` 协商 20 ms 的 PCM16 帧，发送 200 和 `adaptive:true`。Phase 11 的自适应策略与播放统计以 PRD §10 为准。客户端按有效话音结束和 WinMM 播放游标估算延迟，计时不参与判停，也不持久化音频。手动录音和命令行模拟器仍使用 60 ms 帧。自动模式省略判停阈值时沿用 `CHILD_VAD_SILENCE_MS`（默认 2200）。阈值随会话热更新保留，每次新 start 重新选择。暂停或结束时发送 abort 或 stop，未声明 continuous 的设备保留单轮行为。
    - `{"type": "abort", "reason": "wake_word_detected" | "button_pressed"}`
    - `{"type": "text_debug", "text": "..."}`（仅用于无麦克风/命令行快速联调）
    - Binary WebSocket frames：音频帧（PCM16 或 Opus）
  - 云端 → 芯片：
    - 仅连续模式下发 `{"type":"vad","state":"start"|"stop"}` 表示开口与自动提交。开口或收到 `tts.stop` 携带的 `discard_audio:true` 时，设备清空播放队列，继续上传声音。百炼在回答创建前收到下一次开口时，可能省略上一轮的响应事件。新一轮提交后，未创建的旧回答不再占用下一轮的回复位置。
    - `{"type": "stt", "text": "..."}`（孩子说的话的转写）
    - `{"type": "tts", "state": "start" | "sentence_start" | "stop", "text": "..."}`
    - `{"type": "blocked", "reason": "curfew" | "daily_limit" | "idle_timeout" | "safety", "message": "..."}`
    - Binary WebSocket frames：实时语音大模型生成的下行音频帧

---

## 5. 云端极简管理后台 API（`/api/admin/...`）
- `GET /api/admin/overview`：全局概览（已注册设备数、当前在线设备数、今日总对话轮次、安全事件数、当前运行的实时语音模式 Mock/Real）
- `GET /api/admin/devices`：所有设备列表（含实时在线状态、英语等级、今日已用时长、最近心跳）
- `GET /api/admin/devices/{device_id}`：单台设备完整详情（配置 + 记忆 + 口语薄弱点 + 最近 30 条对话 + 安全日志）
- `PUT /api/admin/devices/{device_id}`：在线热更新孩子档案、英语等级、Prompt、实时语音模型/音色、每日时长与宵禁设置
- `POST /api/admin/devices/{device_id}/notes`：后台手动添加重点陪练表达（`source="admin_assigned"`）
- `POST /api/admin/devices/{device_id}/reset-usage`：重置今日已用时长
- `POST /api/admin/devices/{device_id}/disconnect`：强制断开该设备当前实时会话（运维管控）


## 6. 软件作品版增量

- 入口统一使用 `app/api/access.py` 检查访问范围与管理员凭据，设备连接按 `hello` 中的 ID 核对 Bearer。设备在通过检查后才会登记并连接模型。
- `app/core/device_registry.py` 的预留范围覆盖握手后的整个连接和异步写入。`app/core/privacy.py` 在同一 worker 上独占目标设备清理本地历史，保留使用限制。已到期的原声在列表和播放时均会过滤。
- `app/core/realtime_bridge.py` 限制单会话待整理轮次和提取等待时间。`app/core/experience.py` 提供匿名运行统计。
- `scripts/demo.py` 配合 `scripts/local_service.py` 负责无外部依赖服务的临时演示。`scripts/check_release.py` 检查 Git 暂存快照。验收和边界见 [当前任务清单](TASKS.md)。
