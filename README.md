# Kids English Agent

一款面向 4–9 岁儿童的英语口语陪练服务。孩子可以说半句话、停下来想词，也可以在回复中途改口。系统在对话结束后整理生活话题与待练表达，下一次见面时可接着聊。电脑可以代替玩偶，默认演示不需要硬件、麦克风或模型密钥。

**软件作品版 v1.1.0**　[项目说明](docs/PROJECT.md) · [使用手册](docs/OPERATIONS.md) · [需求与验收范围](docs/PRD.md) · [实测记录](TASKS.md)

## 先看一次完整演示

已备好虚拟环境时，在仓库根目录直接执行以下命令。服务只监听本机，使用临时数据库、测试音频和虚构资料，忽略常规 `.env`。正常退出会清理演示数据。

```powershell
.\.venv\Scripts\python.exe -m scripts.demo --serve
```

首次拿到源码时，准备 Python 3.11+ 和 Git。使用新的虚拟环境时按以下步骤安装仓库声明的依赖。已有环境可跳过。

```powershell
# Windows PowerShell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m scripts.demo --serve
```

```bash
# Linux 或 macOS 的模拟演示
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m scripts.demo --serve
```

1. 等终端显示“演示通过”，打开它打印的本机后台地址。端口由系统分配。选 `toy-esp32-001`，检查等级已改到 L2。
2. 在“每日高光英语原声”查看 1.8 秒测试片段，核对播放器、选片理由与点评。Mock 返回测试信号和固定示例转写，不执行真实语音识别。
3. 在“口语复练”找到 `I like trains.`，查看掌握度和下次练习时间。长期记忆中的看望奶奶计划已由“待跟进”转为“已跟进”。
4. 切到 `demo-safety`，检查隐私事件和空白对话记录。想自己发言时，另开终端，运行演示输出的模拟器命令。输入 `/abort` 取消，`/quit` 退出模拟器。用 Ctrl+C 关闭演示。

## 工程上的三个选择

| 场景 | 实现 | 为什么 |
| --- | --- | --- |
| 话没说完或临时改口 | 服务端动态判停，按轮次关联转写、回复和取消事件，播放端先暂停再确认 | 兼顾接话速度与思考时间，避免过期音频继续播放 |
| 模型整理速度跟不上 | 语音直通，异步整理记忆与复练。限制待处理任务、记录超时与跳过次数 | 慢请求不会让下一轮语音排队等待 |
| 多台设备共享服务 | 逐设备身份核对、记录分区、单设备清理互斥 | 防止错用其他设备的学习内容，避免清理后旧任务又写回 |

```mermaid
flowchart LR
    Toy["模拟器 / Windows 麦克风"] <-->|WebSocket| Gateway["FastAPI 语音网关"]
    Gateway <-->|音频流 / 取消| Voice["实时模型或 Mock"]
    Gateway -->|完成的对话| Memory["异步记忆与复练"]
    Memory --> DB[("SQLite 与精选原声")]
    DB -->|下次会话上下文| Gateway
    Admin["内网管理后台"] <-->|配置与回顾| Gateway
```

<a id="bailian"></a>
## 用真实语音体验

Windows 可用 `--mic` 代替实体设备。按[百炼配置与麦克风操作](docs/OPERATIONS.md#bailian)在本地设置模型、业务空间与密钥，另行启动常规后台和电脑客户端。模型会收到音频或文字，可能产生费用。不要用儿童真实资料演示。模拟演示始终使用 Mock。

## 验证结果

在已激活的项目环境执行以下命令。第一条会自动启动并关闭隔离服务，额外核对 16 个同时在线的模拟设备。最后一条检查 Git 暂存快照，适合分享前运行。

```bash
python -m scripts.demo --check --clients 16 --json
python -m pytest -v
python -m scripts.check_release
```

- **本地回归**　371 项测试通过，0 失败、0 跳过。16 台模拟设备分别发言并核对各自的转写、兴趣记忆和复练笔记。这是功能测试，不提供吞吐量或线上容量保证。
- **历史百炼测试**　同一组 4 句合成英文的回复等待中位数从 1,366 ms 降至 1,291 ms。该轮一次插话后约 75 ms 观察到电脑停止播放。测量口径与局限见 [Phase 11 实测](TASKS.md#phase-11)。
- **交付边界**　单进程、本机或受控环境。未进行实体玩偶声学验收、真实家庭试用或公网生产部署。不包含家长 App、商城、固件与量产流程。

## 从哪里读代码

| 入口 | 负责内容 |
| --- | --- |
| [设备协议](app/iot/ws_device.py) · [语音桥接](app/core/realtime_bridge.py) | 握手、二进制音频、轮次、打断、计时 |
| [动态判停](app/core/pacing.py) · [电脑播放](scripts/duplex.py) | 未完句等待、插话和播放延迟估算 |
| [教学提示](app/core/prompt_engine.py) · [记忆提取](app/core/memory_extractor.py) | 英语分级、自然复述、复练排期 |
| [设备后台](static/admin.html) · [管理 API](app/api/admin.py) | 管理设备、回听原声、使用保护、清理历史 |
| [访问控制](app/api/access.py) · [数据清理](app/core/privacy.py) | 管理员与设备身份、离线资料清理 |
| [演示脚本](scripts/demo.py) · [测试目录](tests/) | 独立复现、异常与回归验证 |
