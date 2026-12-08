# Civ6 AI Agent — 多智能体《文明6》神级全自动对战框架

[English README](./README_EN.md) | [系统架构文档](./playbook/architecture.md) | [Run #5 铁律手册](./playbook/active_rules_v5.md) | [巴比伦轰炸机路线](./playbook/bomber_beeline_playbook.md)

一个基于 **《文明6》原生 FireTuner TCP 接口** 与 **无状态四角色并行多智能体架构（Multi-Agent Swarm）** 的开源自动化框架。本仓库代码由 Gemini 辅助设计并迭代，在不读取战争迷雾、零读档的前提下，于第 5 轮正式局（Run #5）中全自动打穿了 **神级难度 · 马拉松速度 · 丧尸防御 + 蛮族氏族 + 垄断与公司** 模式的《文明6》。

---

## 实测战绩（Run #5，全部核对自游戏数据与运行日志）

| 项目 | 实测结果 |
| :--- | :--- |
| **游戏设定** | 巴比伦（汉谟拉比）· 神级（Deity）· 马拉松速度（300% 消耗）· 丧尸防御 + 蛮族氏族 + 垄断与公司 |
| **神级 AI 加成**（源自 `Leaders.xml`） | +80% 生产力与金币、+32% 科技/文化/信仰、额外开局单位及战斗力加成 |
| **最终结果** | **第 627 回合（游戏内公元 1462 年）征服胜利（Domination Victory）** |
| **运行耗时** | 约 **31 小时**，**0 次读档（0 Save Reloads）** |
| **终局规模** | **63 座城市** · 总分 **2,467** · 军事实力 **3,239** |
| **关键战损控制** | **0 架飞机损失** · **0 艘海军舰船损失** · 全图 AI 建成 **0 座宇航中心** |
| **多智能体协同** | Run #5 共享群聊共 **2,525 条消息**，完成 **23 次无状态上下文轮换** |
| **前序迭代** | 总计开局 6 次：第 1 局 T27 战败；Run #1–#4 分别在 T202 / T215 / T327 / T189 由人类导演叫停并升级工具链与架构；Run #5 在 T627 完胜 |

---

## 核心特性

- **零第三方依赖的核心控制引擎（`civ6_ai/`）**：纯 Python 标准库实现 FireTuner 二进制协议、跨进程文件互斥锁（`civ6_tuner_4318.lock`）、单连接 `batch` 批处理执行与 40+ 战局操作指令。
- **双 Lua 虚拟机隔离与防崩溃护盾**：`GameCore_Tuner` 只读查询（严格通过 `PlayersVisibility[pID]` 遵守战争迷雾公平原则）+ `InGame` 写操作；内置防 C++ 崩溃护盾，严格区分 `.Index` 与 `.Hash` API 参数并拦截 `GIVE_INFLUENCE_TOKEN`/`LEVY_MILITARY` 误用。
- **无状态 3 切片状态导出（3-Slice Architecture）**：每回合自动导出完整快照 `latest_turn_snapshot.json`，并拆分为 `slice_tactics.json`（军事）、`slice_economy.json`（内政）、`slice_diplomacy.json`（外交），让并行专家 Agent 只读自己领域的实时状态，每 25–30 回合彻底清空上下文轮换而不丢失任何状态。
- **脚本级硬门禁（Hard Invariants）**：
  - `end --strict` 强制检查 **ALL-UNITS-ACTED**（仍有满移动力未行动单位且未显式 `skip` 说明原因时拒绝结束回合）。
  - `UNIT_LOST` / `CRITICAL_HP < 45` 自动熔断，对比 `prev_units.json` 捕捉单位阵亡（自动排除耗尽次数的建造者）并立即中止批处理。
  - `--auto-next N --stop-turn T` 安全自动过回合：仅在无战争、无可见敌军/丧尸、无血量波动、无科技/市政/产能/交易变化的纯空回合自动点下一回合，一遇事件瞬间交回 AI。
  - `unitstats` 离线直查本地 `DebugGameplay.sqlite`，彻底杜绝大模型靠记忆编造单位射程、资源消耗或尤里卡条件。
- **防遮挡单窗口后台录屏工具（`recorder/`）**：基于纯 `ctypes`/`comtypes` 的 Windows Graphics Capture (WGC) + `PrintWindow` 自动回退，即使《文明6》窗口被浏览器或 IDE 遮挡，依然只录游戏画面，并支持分段防崩溃 `.mkv` + WASAPI 音频 `.wav` 与无损 `.mp4` 封装。

---

## 仓库目录结构

```text
civ6-ai-agent/
├── civ6_ai/
│   ├── __init__.py
│   ├── civ6_client.py            # FireTuner TCP 客户端 + 跨进程互斥锁
│   ├── civ6_cli.py               # 轻量级单文件状态查看 / Lua 读写工具
│   └── turn_helper.py            # v5 核心命令行与状态引擎（40+ 指令、batch、护栏、切片导出）
├── playbook/
│   ├── architecture.md           # 多智能体协同架构与工程复盘详解
│   ├── active_rules_v5.md        # Run #5 实战铁律与四角色协作协议
│   └── bomber_beeline_playbook.md# 马拉松神级巴比伦 9 步极速轰炸机尤里卡路线
├── recorder/
│   ├── window_capture.py         # 纯 ctypes WGC / PrintWindow 单窗口采集器
│   ├── record_screen.py          # 分段防崩溃 MKV + WAV 录屏守护进程
│   ├── start_record.ps1 / .cmd   # 后台静默启动录屏（不抢焦点）
│   ├── stop_record.ps1 / .cmd    # 优雅停止并刷盘
│   ├── remux_to_mp4.ps1          # 无损合成 faststart MP4
│   └── requirements.txt          # 录屏模块可选依赖
└── tests/
    └── test_turn_helper.py       # 离线核心护栏与切片导出单元测试
```

---

## 快速开始

### 1. 开启《文明6》FireTuner 端口

1. 关闭《文明6》，打开本地配置文件：
   - Windows: `%LOCALAPPDATA%\Firaxis Games\Sid Meier's Civilization VI\AppOptions.txt`
2. 找到 `EnableTuner` 并修改为：
   ```text
   EnableTuner 1
   ```
3. 重新启动《文明6》并进入一局游戏（FireTuner 默认监听 `127.0.0.1:4318`）。

### 2. 测试连接与导出状态（无需安装任何第三方库，Python 3.10+ 即可）

```bash
# 1. 测试 FireTuner 握手与 Lua 状态表
python -m civ6_ai.civ6_client

# 2. 查看当前回合精简战报
python -m civ6_ai.turn_helper summary

# 3. 导出完整快照 + 3 个领域切片到 ./run_state/
python -m civ6_ai.turn_helper snapshot

# 4. 离线查询游戏 SQLite 真实单位/科技数据
python -m civ6_ai.turn_helper unitstats UNIT_BOMBER
python -m civ6_ai.turn_helper unitstats TECH_FLIGHT
```

### 3. 单连接批处理与严格过回合示例

```bash
# 一条 TCP 连接内完成建造、移动、标记留守，并经过硬门禁检查后结束回合
python -m civ6_ai.turn_helper batch --cmds "build 65536 BUILDING_MONUMENT ;; move 1001 42 18 ;; skip 1002 GARRISON_DEFENSE ;; end --strict --auto-next 5 --stop-turn 50"
```

支持的常用环境变量（均可选）：

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `CIV6_HOST` / `CIV6_PORT` | `127.0.0.1` / `4318` | FireTuner 服务地址与端口 |
| `CIV6_RUN_DIR` | `./run_state` | 快照、3 切片与心跳文件输出目录 |
| `CIV6_SQLITE_PATH` | 自动检测本地缓存 | `DebugGameplay.sqlite` 自定义路径 |
| `CIV6_LOCK_PATH` | `civ6_ai/civ6_tuner_4318.lock` | FireTuner 跨进程锁路径 |
| `CIV6_RECORD_DIR` | `./recordings` | 录屏输出目录 |
| `FFMPEG_PATH` | 系统 `PATH` 中的 `ffmpeg` | 录屏与封装用 FFmpeg 路径 |

### 4. 运行离线单元测试

```bash
python tests/test_turn_helper.py
```

### 5. 可选：启动单窗口后台录屏（Windows）

```powershell
pip install -r recorder\requirements.txt
powershell -ExecutionPolicy Bypass -File recorder\start_record.ps1
# 结束后优雅停止并无损转 MP4：
powershell -ExecutionPolicy Bypass -File recorder\stop_record.ps1
powershell -ExecutionPolicy Bypass -File recorder\remux_to_mp4.ps1 -Latest
```

---

## 免责声明与许可

- 本项目为独立技术研究与玩家自动化工具，与 Firaxis Games / 2K / Take-Two Interactive 无任何官方关联。
- 仓库不包含任何《文明6》游戏本体文件、XML/SQLite 数据、美术或音频素材。
- 代码采用 [MIT License](./LICENSE) 开源。
