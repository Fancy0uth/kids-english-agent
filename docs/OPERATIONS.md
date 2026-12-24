# 运行、配置与联调手册

[返回首页](../README.md) · [项目说明](PROJECT.md) · [产品需求](PRD.md)

下面的常规运行模式会读取本地 `.env` 并在指定位置保存数据。无密钥、无需持久化的演示请先运行 `python -m scripts.demo --serve`。以下命令均从项目根目录运行。

## 一条命令启动

在项目根目录使用 PowerShell 和已备好的 Python 3.11+ 虚拟环境。默认 `MOCK_MODE=true`，无需密钥。启动会自动建表，为旧 SQLite 数据库补充牵挂字段，保留原档案与历史记录。重要环境升级前先备份数据库及高光目录。

```powershell
.\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000 --no-proxy-headers
```

打开 [云端管理后台](http://127.0.0.1:8000/admin)。`/` 自动跳转，`/health` 返回运行状态，[接口文档](http://127.0.0.1:8000/docs) 列出管理 API。后台每 10 秒刷新，也可手动刷新。

## 访问模式与本地资料

### 默认仅本机

正常启动时，仅允许回环客户端，Host 必须是 `127.0.0.1`、`localhost` 或 `[::1]`，可带端口。跨站请求会被拒绝。默认不需要登录，本机其他进程也能访问数据。共享电脑建议开启凭据模式。不要直接将服务绑定到外网，也不要把开发服务器转发到公网。在线会话、清理互斥和统计共享一个事件循环，使用单个 worker。

### 单管理员与逐设备认证

需要受控演示时，可在本机 `.env` 同时填写 `TOY_ADMIN_PASSWORD` 和 `TOY_DEVICE_TOKENS`。两个字段均留在模板默认值时才是免登录的本机模式。前者是管理员密码，后者是从设备 ID 到独立令牌的 JSON 对象。只填一项、无效 ID、重复或过短的凭据都会阻止启动。每个值均使用独立随机串，长度 24–128，字符范围为英文字母、数字、短横线和下划线。

在私有终端运行下方命令生成两行配置，复制到本地 `.env`，不要把输出贴到聊天、截图、公开日志或版本库。已配置百炼时保留其他字段。

```powershell
.\.venv\Scripts\python.exe -c "import json,secrets; print('TOY_ADMIN_PASSWORD='+secrets.token_urlsafe(32)); print('TOY_DEVICE_TOKENS='+json.dumps({d:secrets.token_urlsafe(32) for d in ('toy-esp32-001','pc-mic-001')}))"
```

1. 重启服务。管理页用浏览器自带的 HTTP Basic 登录，用户名固定为 `admin`，密码是第一行。页面、静态入口、文档、健康检查、管理 API 及原声执行同一校验。浏览器可能缓存凭据，共用电脑请用独立浏览会话并在演示结束后关闭。
2. 设备在 WebSocket 握手中发送 `Authorization: Bearer <该设备令牌>`，随后发送原有 `hello`。服务在建档和连接模型前按 ID 核对。预注册只建立档案，不能签发令牌。变更令牌要重启服务。不要把令牌放在 URL、设备 ID 或查询参数中。
3. 电脑客户端显式加 `--use-token` 才会读取单设备环境变量 `TOY_DEVICE_TOKEN`。它不会自己打开服务器 `.env`。例如使用默认模拟器 ID 时，在私有 PowerShell 窗口按提示输入 `toy-esp32-001` 对应的令牌。请先检查该设备未进入宵禁。

```powershell
$secret = Read-Host '输入模拟设备令牌' -AsSecureString
try {
    $env:TOY_DEVICE_TOKEN = [System.Net.NetworkCredential]::new('', $secret).Password
    .\.venv\Scripts\python.exe -m scripts.mock_toy_cli --use-token --smoke
} finally {
    Remove-Item -LiteralPath Env:TOY_DEVICE_TOKEN -ErrorAction SilentlyContinue
    $secret.Dispose()
}
```

4. 若用 `--mic --use-token`，改用 `pc-mic-001` 的令牌。带凭据的客户端仅接受回环 WS 或 WSS，拒绝重定向。受控非本机测试还需要 HTTPS/WSS。反向代理必须隔离后端、校验 Host 并正确传递协议，只可信任明确指定的代理。仓库没有提供公网部署、设备激活或固件更新服务。

### 清理与保留

在后台选择目标设备，断开会话，等待“对话后整理”完成。页面最下方点击“清理本机资料”，核对并重新输入完整设备 ID。该操作不可撤销，请仅用于确认可以清除的测试设备。

- `POST /api/admin/devices/{device_id}/clear-history` 接受 `{"confirm_device_id":"与路径一致的设备 ID"}`。确认错误返回 422，不存在返回 404，在线或仍有写入返回 409。期间拒绝同设备的重连和新写入。
- 清理本服务的转写、入选 WAV、记忆、复练和安全事件，重置名称、昵称、年龄、英语等级、模型与音色覆盖、补充提示和最近上线时间。保留设备 ID、登记时间、每日限额、宵禁和已用时长。普通设备 DELETE 仍不开放。
- 只处理专用原声目录中该设备的规范文件。存储路径异常、权限不足或文件占用时可能返回 503。文件系统与数据库无法跨介质原子提交，部分音频可能已经移除。排查后用原 ID 重试即可。不要让多个实例共用该目录。
- 已发出的通知、上游模型侧数据、外部备份、浏览器已下载的副本不在清理范围。操作是应用层删除，不承诺物理介质擦除。请使用虚构资料演示。
- 入选音频超过保留期即不再出现在列表中，访问原 URL 返回 404。启动和成功写入新高光时另做物理清理。数据库文字记录不受这个天数自动清除，按需要显式清理。

### 异步处理状态

`/api/admin/experience` 的 `summaries_pending`、`summaries_done`、`summaries_failed`、`summaries_skipped` 是本次进程的匿名计数。每条会话最多同时保留 8 轮待整理的内容。提取超时上限 45 秒，音频文件替换在此超时之外。达到上限时仍单独写转写，跳过该轮提取、复练更新和选片，无持久队列重放。恢复后后续轮次继续整理。若需要定位问题，先看失败和跳过次数，再检查模型是否可用及本地存储权限。

## 无硬件演示

1. 点击「+ 预注册设备」，输入 `toy-esp32-001`。也可由玩偶首次握手自动注册。默认宵禁为服务器本地时间 21:30 至次日 07:00，夜间联调可先为测试设备清空两个时间并保存。
2. 在另一个 PowerShell 窗口运行以下命令。看到 `Smoke passed` 表示握手、文本和模拟音频往返通过。Mock 使用提示音和固定示例转写，记忆异步写入，稍后刷新可见。

   ```powershell
   .\.venv\Scripts\python.exe scripts/mock_toy_cli.py --smoke
   ```

3. 要保持在线并试用热更新，运行交互模式。输入 `I like trains.`，也可用 `/audio` 发送合成音、`/abort` 打断、`/quit` 退出。

   ```powershell
   .\.venv\Scripts\python.exe scripts/mock_toy_cli.py --device-id toy-esp32-001 --url ws://127.0.0.1:8000/ws/device
   ```

4. 在后台把等级改为 L2，保存并添加 `went to the park`。查看最近对话、复练来源和长期记忆。将宵禁设到覆盖当前时间，设备会收到 `blocked` 并断开，安全日志出现 `curfew`。解除宵禁后重新连入，可试用重置今日时长与强制断开。

### 演示原声、自动判停和复练

- 在交互模式输入 `/highlight`，或单独执行下方命令。它发出 1.8 秒的合成音。Mock 固定返回 `I like music.`，以模拟选片分 80 生成当天示例。等异步处理完成，在后台选中同一设备，刷新“每日高光英语原声”后试听。**这里听到的是模拟器上传的提示音**。普通 `/audio` 和 `--smoke` 的 0.6 秒音频太短，不会入选。重复同分不会替换。
- 输入 `/auto` 体验自动判停（模拟器追加 2.28 秒静音，适配默认阈值）。按键模式仍用 `/audio`，默认不自动抢话。
- 在后台添加 `I like trains.`，在交互模式原样输入一次，等一轮播完，查看掌握度和下次时间。输入 `Tomorrow I visit grandma.` 后等待记忆入库，重连并再次原样输入，可演示牵挂从“待跟进”变成“已跟进”。Mock 使用确定性演示规则，真实语义和幼教对话效果需要真实模型验收。

```powershell
.\.venv\Scripts\python.exe scripts/mock_toy_cli.py --highlight-test
```

### 配置与数据边界

| 配置项 | 默认值 | 作用 |
| --- | --- | --- |
| `VOICE_PIPELINE_MODE` | `realtime` | `cloud_cascade` 仅预留，选择时启动抛出 NotImplementedError |
| `CHILD_VAD_SILENCE_MS` | 2200 | 自动收音的默认静音阈值，200–6000 ms。电脑 `--mic` 自适应连续对话从 200 ms 起，手动模式不受影响 |
| `HIGHLIGHT_DIR` | `data/highlights` | 独立私有目录，不能与静态站点或其他应用共享。设备 MAC、大小写敏感 ID 与保留名映射到安全子目录 |
| `HIGHLIGHT_RETENTION_DAYS` | 30 | 保留含今天在内的自然日数。启动和写入后清理旧 WAV 及数据库行。只影响高光，不删除转写与学习记录 |
| `WEBHOOK_URL` / `WEBHOOK_SECRET` | 空 | 地址为空关闭推送，有密钥则加 `X-Webhook-Token`。仅配置已获授权的可信接收方 |
| `PUBLIC_BASE_URL` | 空 | 配置可信 HTTPS 基址可生成完整音频链接，留空返回相对路径。此项不提供鉴权，不能据此公开服务 |

按服务器本地时间计算。手动按住超过 20 秒仍完整流式上传，候选只在内存保留末尾 20 秒。首尾去低能量静音，少于 1.5 秒舍弃，超过 15 秒仅取前 15 秒。完成且通过安全检查的有效对话才进入慢链路。只有明确入选且分数至少 70 的孩子原声才写入磁盘，同日只让严格更高分替换。文件为 16 kHz 单声道 PCM16 WAV，转写对应完整发言。选片分仅供管理侧排序，文本模型无法测量发音准确度。请勿将含真实儿童信息的目录交给静态服务器或提交仓库。

<a id="bailian"></a>
## 百炼配置与 Windows 麦克风联调

### 1. 从同一业务空间取两项信息

建议先用华北 2（北京）。在[百炼 API Key 管理](https://bailian.console.aliyun.com/cn-beijing/model/settings/api-key)创建模型调用 API Key，保存弹窗里的密钥和 API Host。Host 也能在[业务空间管理](https://bailian.console.aliyun.com/cn-beijing/settings/workspace)复制。请确认这个空间有权调用下方两个模型，且有可用额度。境外项目也可选新加坡，密钥与地址必须同地域、同空间。详见[官方密钥指南](https://help.aliyun.com/zh/model-studio/get-api-key)及[域名与地域](https://help.aliyun.com/zh/model-studio/regions)。

| 用途 | 配置 | 本项目的调用方式 |
| --- | --- | --- |
| 默认快脑 | [qwen3.8-omni-flash-realtime](https://help.aliyun.com/zh/model-studio/qwen3-8-omni-flash-realtime) + Tina | 业务空间专属 WebSocket。PCM16 上行 16 kHz，模型输出 24 kHz，网关转换为 16 kHz。输入转写随会话启用 |
| 电脑低延迟快脑（可选） | [qwen3.5-omni-flash-realtime](https://help.aliyun.com/zh/model-studio/qwen3-5-omni-flash-realtime) + Tina | [按百炼协议](https://help.aliyun.com/zh/model-studio/client-events)请求 16 kHz PCM 原生输出。收到 24 kHz 协商结果时由网关转换 |
| 慢脑 | [qwen3.6-flash](https://help.aliyun.com/zh/model-studio/qwen3-6-flash) | OpenAI 兼容 Chat Completions，关闭思考，JSON 输出后用 Pydantic 校验 |

同一把有双方权限的百炼 API Key 就够用。无需另外申请 OpenAI、独立语音识别或语音合成密钥，也无需阿里云账号 AccessKey。OpenAI Python 包在这里用作兼容客户端。不要把密钥写进设备、命令行参数或聊天消息。

### 2. 配置仓库根目录的 .env

在 PowerShell 切换到项目目录。仅在本地文件不存在时从模板创建。

```powershell
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
notepad .env
```

替换下方两个空值，打开真实模式。Host 格式类似 `llm-xxxx.cn-beijing.maas.aliyuncs.com`，仅填控制台复制的域名，不加协议、路径或尖括号。修改后重启服务。

```dotenv
MOCK_MODE=false
VOICE_PIPELINE_MODE=realtime
DASHSCOPE_API_HOST=
DASHSCOPE_API_KEY=
REALTIME_MODEL=qwen3.8-omni-flash-realtime
REALTIME_VOICE=Tina
MEMORY_LLM_MODEL=qwen3.6-flash
```

- 共享配置自动生成 `wss://{API Host}/api-ws/v1/realtime?model=...` 和 `https://{API Host}/compatible-mode/v1`。Qwen3.8 实时模型必须使用业务空间专属域名。旧配置中的 `REALTIME_WS_URL` 和 `MEMORY_LLM_BASE_URL` 优先级更高，改用共享配置时请注释掉这两行。
- 若要分开核算费用，可分别配置 `REALTIME_API_KEY` 和 `MEMORY_LLM_API_KEY`。各自非空时优先。留空时只在相应的安全连接指向所填百炼专属域名时使用共享密钥。系统环境变量优先于 `.env`。
- 网关等到 `session.created` 后发送会话配置，收到 `session.updated` 后才接收首轮音频。手动收音收到 `input_audio_buffer.committed` 后请求回复，自动模式由上游判停。依据[官方接入时序](https://help.aliyun.com/zh/model-studio/omni-realtime-websocket-access)、[客户端事件](https://help.aliyun.com/zh/model-studio/client-events)、[服务端事件](https://help.aliyun.com/zh/model-studio/server-events)、[结构化输出](https://help.aliyun.com/zh/model-studio/qwen-structured-output)和[关闭思考](https://help.aliyun.com/zh/model-studio/deep-thinking)适配。

### 3. 本地检查与可选联网检查

```powershell
.\.venv\Scripts\python.exe -m app.check_bailian
.\.venv\Scripts\python.exe scripts/mock_toy_cli.py --audio-check
```

前者只检查配置。后者用 Windows WinMM 查询默认麦克风和播放设备是否支持项目音频格式，不打开录音，不联网。以下可选命令会连接百炼、确认语音会话并发送一段固定英文样例给慢脑，可能产生费用。不会录音、读取孩子档案或写入项目数据库。

```powershell
.\.venv\Scripts\python.exe -m app.check_bailian --live
```

应分别看到“语音会话确认通过”和“慢脑 JSON 校验通过”。这一步验证上游会话和结构化抽取，实际录放音请进行下一步。

### 4. 使用电脑充当玩偶

第一个 PowerShell 窗口运行服务。

```powershell
.\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000 --no-proxy-headers
```

第二个 PowerShell 窗口运行客户端。它通过与玩偶相同的 `/ws/device` 接入，默认设备 ID 为 `pc-mic-001`。客户端不读取服务端密钥。

```powershell
.\.venv\Scripts\python.exe scripts/mock_toy_cli.py --mic
```

**电脑体验配置**。首次注册的设备默认继承全局模型。若要使用本机验收的低延迟方案，在[管理后台](http://127.0.0.1:8000/admin)选择 `pc-mic-001`，将“实时模型”设为 `qwen3.5-omni-flash-realtime`，音色保留 `Tina`，保存即可。需要该业务空间有该模型的权限。清空“实时模型”并保存即可恢复全局默认值。这个选择仅影响该设备，慢脑独立配置。

**默认连续对话**。请优先戴耳机，保持终端前台。窗口启动时麦克风关闭，按一次 **回车** 并看到“正在收音”后，再开始说话。

1. 说 “I like trains.”，说完无需按键。电脑连续模式使用动态判停，流畅表达从 **0.2 秒** 开始判断。听到回答还需要网络、模型生成和播放时间。短暂停顿也可能被当成句末，可以直接续说。
2. 玩偶说话时直接开口，例如 “Actually, I love cats!”。电脑检测到约 80 ms 持续且不像回声的声音后先短暂停播。若在玩偶生成回答时就已继续说话，电脑会暂缓播放即将到达的旧回答。云端确认开口后丢弃旧播放队列。若 1.2 秒内未获确认，恢复播放。客户端提前打开播放设备，仅跳过每轮开头最多 80 ms 的全零填充，保留轻声和句中停顿。
3. **回车** 暂停并关闭麦克风，再按回车恢复。**Esc** 取消当前轮并继续听，**Q** 退出。空闲 45 秒后服务器释放会话并关闭收音，回车重连即可。前台服务窗口用 Ctrl+C 停止。
4. 在[管理后台](http://127.0.0.1:8000/admin)选择 `pc-mic-001`，检查实时模式、转写、兴趣记忆和复练表达。慢脑异步运行，每句不一定都有新记忆或高光。

**查看响应时间**。窗口显示“说完到开始播放约 … 秒”，从本地最近一段有效话音结束算到 Windows 播放进度进入回复的第一段有声音频。计时包含判停、网络、模型生成和播放排队。它只用于估算，环境噪声、音频驱动和蓝牙耳机都可能影响实际听感。遇到打断、无有效输入或驱动未提供进度时，可能跳过该轮。计时不额外保存语音。实测数据和方法见 [Phase 11 验收记录](../TASKS.md)。

连续对话开启后，即使在播放回复时也会以 20 ms 为一帧持续上传声音，可能包含周围人声。暂停前已经上传的帧无法撤回。客户端能过滤部分与播放声音高度相似的回声，房间混响、外放音量和麦克风位置仍可能造成误触发。如需按键录制单句，可改用 `--mic --manual`，一次回车开始，再按一次提交。

真实模式会把声音传给实时模型，双方转写和有限上下文传给慢脑。数据保留遵循上面的高光与转写规则。建议先由成年人用不含个人信息的内容测试。Mock 模式用电脑收音也只会返回提示音和固定示例转写，若输入达到入选条件，仍可能在本地保存所录音频。只检查硬件请使用 `--audio-check`。合成音 `--smoke` 用于 Mock，无法验证真实语音识别。

### 常见问题

| 现象 | 检查方法 |
| --- | --- |
| 连接失败、401 或 403 | 核对同地域、同空间的 Host 和 API Key，检查两个模型权限及额度，排除旧环境变量和独立端点覆盖。先跑 `--live` 分别定位 |
| 只有提示音或回复固定 | 检查 `MOCK_MODE=false` 并重启服务，确认后台为 REALTIME |
| 无法录音或没有声音 | 检查 Windows“系统 → 声音”的默认输入输出、“隐私和安全性 → 麦克风 → 允许桌面应用访问麦克风”，然后重跑 `--audio-check` |
| 提示 curfew、daily_limit 或 idle_timeout | 默认 21:30–07:00 宵禁、每天 30 分钟、45 秒空闲释放。检查测试设备档案和服务端时区。仅空闲断开时可在原窗口按回车恢复，宵禁或日限额仍会拦截 |
| 已有设备切换模型后没有声音 | 在后台清空该设备的模型与音色覆盖项，或设置为当前供应商支持的值。推荐首次使用独立的 pc-mic-001 |

## 其他实时模型与运行约定

**OpenAI Realtime**　参见 [WebSocket 接入](https://developers.openai.com/api/docs/guides/voice-websockets?voice-api=realtime)、[模型](https://developers.openai.com/api/docs/models/gpt-realtime)和[音色与会话限制](https://developers.openai.com/api/docs/guides/realtime-conversations)。

```dotenv
MOCK_MODE=false
REALTIME_WS_URL=wss://api.openai.com/v1/realtime?model=gpt-realtime
REALTIME_MODEL=gpt-realtime
REALTIME_VOICE=alloy
REALTIME_API_KEY=
IDLE_TIMEOUT_SECONDS=45
```

- 实时连接取设备模型或 `REALTIME_MODEL`，覆盖 URL 中的 `model` 参数。后台只能切换同一服务下可用的模型和音色。更换模型或真实音色会重建上游会话，保留芯片连接，当前发言可能中断。提示词和复练表达通过上游 `session.update` 更新。
- 可选配置 `MEMORY_LLM_BASE_URL`、`MEMORY_LLM_MODEL` 和 `MEMORY_LLM_API_KEY` 使用兼容 OpenAI Chat Completions 的文本模型提炼记忆。若需要真实自动选片、按语义跟进生活事件和复练提级，需同时配置慢链路。真实模式没有文本密钥时仅做保守摘要，不自动提级或留存原声。慢脑接收双方转写及少量待跟进、待复练上下文，按 [PRD §5.2](PRD.md) 输出完整结构化结果。兴趣和性格不能标成待跟进事件。若百炼返回这类冲突，丢弃原结果，按原始证据最多重新提取一次。其他校验错误或再次失败时跳过本轮提炼。
- 开场提示最多使用最近 7 天的两条待跟进事件，孩子回应后才关闭。每次载入最多 6 条到期表达，后台指定优先，再按到期时间升序、ID 降序。成功后按 1、3、7、14 天排期，达到 5 级停止，未答出不扣级。后台手写建议不会被自动改写。
- **控费**　默认 45 秒没有非静音音频或有效文本输入就释放会话，心跳不会重置空闲计时器。建议从 45 秒起按实际停顿调整，配置值必须为正数。每日默认上限 30 分钟，按连接时长计量，0 表示不限。宵禁支持跨午夜，两端相同或均留空可关闭。按服务器本地日期重置，部署时检查时区。
- **豆包**　当前没有原生豆包适配器。[豆包实时语音接入说明](https://docs.volcengine.com/docs/doubao-voice/access-must-read?lang=zh)对会话模型字段有独立要求。如已有兼容网关，将 `REALTIME_WS_URL`、`REALTIME_API_KEY`、`REALTIME_MODEL`、`REALTIME_VOICE` 设为网关提供的 OpenAI Realtime 兼容值，由网关转换鉴权、会话字段与音频事件。仅替换原生地址无法完成接入。

## ESP32-S3 后续联调参考（尚未实机验收）

使用 [xiaozhi-esp32](https://github.com/78/xiaozhi-esp32) 对应版本要求的 ESP-IDF 和匹配开发板的配置。以下按上游 [WebSocket 实现](https://github.com/78/xiaozhi-esp32/blob/main/main/protocols/websocket_protocol.cc)和 [OTA 配置读取逻辑](https://github.com/78/xiaozhi-esp32/blob/main/main/ota.cc) 对接。此服务提供设备 WebSocket，未提供 OTA 或激活服务。

1. 在固件源码目录执行 `idf.py set-target esp32s3` 和 `idf.py menuconfig`，选对板型。设备端需要能设置逐设备 Bearer 请求头，使用有可信证书的 WSS 网关。当前默认模式拒绝来自其他机器的直接明文连接。若有自管 OTA，在其响应中仅下发 WebSocket 协议配置，避免同时下发优先级更高的 MQTT 配置。

   ```json
   {"websocket":{"url":"wss://gateway.example.test/ws/device","version":1}}
   ```

2. 无 OTA 的测试固件可在 `Application` 初始化协议时选定 `WebsocketProtocol`，在 `OpenAudioChannel()` 里直接使用上述 URL 和版本 1。检查 `GetHelloMessage()`，本网关要求 JSON 顶层含 `device_id`。若原版只发 `Device-Id` 请求头，在创建根对象后补上 `cJSON_AddStringToObject(root, "device_id", SystemInfo::GetMacAddress().c_str());`，用同一 MAC 预注册。握手示例为

   ```json
   {"type":"hello","version":1,"transport":"websocket","device_id":"AA:BB:CC:DD:EE:FF","audio_params":{"format":"opus","sample_rate":16000,"channels":1,"frame_duration":60}}
   ```

3. Linux 云端使用 Opus 需系统 `libopus`（Debian/Ubuntu 的 `libopus0`）及 Python `opuslib`。未配齐时使用实际发送 PCM16 小端数据的固件或模拟器，握手填 `pcm`。两种格式都用 16 kHz 单声道。版本 1 每个二进制消息携带一帧裸音频。
4. 接上 USB，在 ESP-IDF 终端运行 `idf.py build`、`idf.py -p COM5 flash monitor`（替换串口号）。配网后用按键手动收音，检查 `hello` 回包及后台在线状态。按下发送 `{"type":"listen","state":"start","mode":"manual"}`，松开发送 `{"type":"listen","state":"stop"}`，播放期间用 `{"type":"abort","reason":"button_pressed"}` 打断并立即清空设备播放缓冲。双向语音的真实延迟、AEC 和打断响应需用目标板测量。
5. 自动模式发 `mode:"auto"`，说完后保持上传静音帧直至上游判停。单轮自动模式下每次新发言重发 start，上游自动提交并创建回复，设备 stop 不重复提交。电脑连续对话客户端只发一次 `{"type":"listen","state":"start","mode":"auto","continuous":true,"silence_duration_ms":200,"adaptive":true}`，持续送帧并处理 `vad.start`、`vad.stop`。`silence_duration_ms` 仅限连续自动模式，接受 200–6000 的整数毫秒。不传时使用 `CHILD_VAD_SILENCE_MS`。收到 `vad.start` 或带 `discard_audio:true` 的 `tts.stop` 时，仅清空旧播放队列，保留新一句输入。联网失败时收到脱敏 error，按键后重连。安全 blocked.message 可由固件映射到预录提示，芯片不用本地 TTS。
6. 有外设的固件可给 hello 增加 `"features":{"emotion":true,"mcp":true}`。表情帧为 `{"type":"llm","emotion":"happy"}`，其余值为 comforting、curious、loving、neutral。MCP 按 `initialize → tools/list → tools/call` 处理 JSON-RPC，原样回传请求 ID。要让灯亮，固件还需注册 `self.led.set_mood`，实现参数 `{"mood":"warm_happy","duration_ms":3000}`。未声明能力或工具缺失就只走音频。完整协议与限制见 [PRD §4.1、§6、§7](PRD.md)。

## 高光接口与事件通知

- `GET /api/admin/devices/{device_id}/highlights?limit=30` 按日期倒序，limit 为 1–100。结果含 id、日期、时长、转写、点评、选片分、理由、audio_url。设备不存在返回 404。
- `GET /api/admin/highlights/{clip_id}/audio` 返回 WAV，支持 Range 和 no-store，记录或文件缺失返回 404。文件不经 `/static` 暴露。
- Webhook 使用 POST JSON。公共字段为 UUID4 `event_id`、`event_type`、带时区 `timestamp`、`device_id`、`data`。新增或更高分替换发 `highlight_created`，包含 clip_id、clip_date、duration_seconds、transcript、parent_comment、score、audio_url。仅高危输入输出发 `safety_alert`，包含 event_type 和风险类别 detail。宵禁、限时、空闲不推送。
- HTTP 超时 5 秒，仅网络错误和 5xx 在 1 秒后重试一次，事件 ID 不变。失败记录 warning。接收端应按事件 ID 去重，同日覆盖还需按 clip_id 与 score 防止旧事件覆盖。推送为进程内尽力交付，没有持久队列。

## 接口约定与回归测试

- `PUT /api/admin/devices/{device_id}` 新建或按提交字段更新，空对象可预注册，已有字段保留。详情直接返回档案、在线字段、记忆、复练记录、最近 30 条转写及安全日志，时间倒序。概览的今日轮次按转写记录计，孩子与助手各一条，安全事件数为累计值。
- 未注册设备的有效 GET、POST 和 DELETE 请求返回 404。已注册设备不支持删除，返回 405。保存档案和添加表达返回 `session_refreshed`，表示是否已向在线上游发送刷新。离线、即时拦截或刷新失败时为 `false`，已保存的配置仍保留。
- 在项目根目录执行 `.\.venv\Scripts\pytest.exe -v`。测试使用临时数据库、模拟设备与本地协议替身，无需付费模型或实体芯片。

## Phase 11 电脑自适应对话与体验统计

- 说一句完整短句，再试 “I want a…（停顿 1.8 秒）blue car!”。若早到的转写看起来尚未说完，网关暂缓播放。当续说抢在旧回复放行前到达，网关丢弃旧回复，并将下一轮判停提高至 650 ms，流畅后回到 350、200 ms。模型仍可能分段，保留转写。已播放的声音无法撤回。
- 试着在播放时插话。开始、暂停、恢复仍用回车，Esc 取消并继续监听，Q 退出。硬件按键和固定自动模式不受影响。请优先戴耳机。想体验反向请教时，可在后台为某条复练词填写以简短中文释义和句号开头的提示。用简单问候开场，生活牵挂和情绪优先。
- `/admin` 上的体验统计在服务重启后清零。今日转写为双方记录行数，使用上限按连接时长。完整轮次为双方非空、正常完成且通过安全检查的转写对（含文字调试）。语音轮次以 10 ms 窗口估算有声时长，孩子仅取每轮末尾最多 20 秒，玩偶按下发估算，不能据此判断英语水平。电脑有声播放 P50、P95、1 秒内数量来自最近 200 个有效上报，缺失、暂停或取消可能无法测量。
- 按项目历史记录中的北京报价估算每百万 Token 人民币成本，实际以服务商账单为准。[3.5 Flash Realtime](https://help.aliyun.com/zh/model-studio/qwen3-5-omni-flash-realtime) 文本输入 3.3、音频输入 27、音频输出 107，伴随文本不另计，纯文本输出 20。[3.8 Flash Realtime](https://help.aliyun.com/zh/model-studio/qwen3-8-omni-flash-realtime) 对应 1.5、6、12，文本输出另计 4.5。[3.6 Flash](https://help.aliyun.com/zh/model-studio/qwen3-6-flash) 在输入至多 256000 时按输入 1.2、输出 7.2。仅汇总已返回的[用量字段](https://help.aliyun.com/zh/model-studio/server-events)，中断、失败、另行转写、缓存折扣等可能造成偏差。未计价与零费用不同，以实际账单为准。
- `BAILIAN_DIRECT=false` 默认使用系统路由。只有显式开启且地址匹配已配置百炼专属域名的 WSS 才在支持代理选项的 websockets 版本上直连，不影响慢脑或系统设置。
- 以下命令在仓库根目录运行。默认使用独立 Mock 服务。带 `--live` 会付费调用百炼，使用临时数据库、合成语音、低音量真实播放，关闭外部通知，不启动麦克风。可附加 `--direct` 单独对照网络。教学检查会打印待复核项，进程正常退出仅代表流程完成。实测人工复核见 TASKS.md。

```powershell
.\.venv\Scripts\python.exe -m scripts.phase11_eval
.\.venv\Scripts\python.exe -m scripts.phase11_eval --live
.\.venv\Scripts\python.exe -m scripts.phase11_eval --live --teaching-only
.\.venv\Scripts\python.exe -m scripts.phase11_eval --live --dynamic-only
```
