# MobileUse 项目文档（开发对照手册）

本文件是仓库的开发对照手册：先讲仓库怎么组织、代码怎么分层，再给出常见开发任务的落点与步骤。面向人类开发者，与机器可读的 [AGENTS.md](AGENTS.md) 约定、面向使用的 [README.md](README.md) 以及 [docs/](docs/) 下的设计与验收记录配合使用。文中行为以代码为准，日期记录以当时实现为准。

## 1. 项目是什么

MobileUse 是 Android 设备工作台，包含三项功能，另附一个四川麻将投屏决策助手：

| 功能 | 后端 | 前端（`dashboard/ui/src/`） | 说明 |
| --- | --- | --- | --- |
| 应用自动化 | [app_automation/](app_automation/) | `automation/`，应用专属展示在 `automation/apps/browndust2/` | 按应用配置运行绑定任务；首个应用是棕色尘埃 2（BrownDust2） |
| 远程镜像 | [remote_mirror/](remote_mirror/) | `remote-mirror/` | scrcpy 5.0.1 音视频镜像与手动控制 |
| AI 操作 | [phone_agent/](phone_agent/) | `phone-agent/` | 自然语言目标 → 观察、决策、行动、再观察并核验 |
| 四川麻将投屏决策 | [app_automation/apps/sichuan_mahjong/](app_automation/apps/sichuan_mahjong/)、[cli/mahjong.py](cli/mahjong.py) | 无 | 只读：电脑识别投屏牌局并给出人工操作建议，绝不操作设备 |

三者通过 [dashboard/server.py](dashboard/server.py) 接入本机 HTTP 面板（`main.py monitor`，默认端口 8765），共用设备选择与按设备独占的输入控制权。所有功能的执行入口都复用 [tasks/runner.py](tasks/runner.py) 的 `run_tasks`。

### 现状速览

- 日常基线：BrownDust2「抽取所有免费卡池」的零模型本地批量流程已通过 Y700 连续真机验收（[docs/browndust-local-batch.md](docs/browndust-local-batch.md)）。
- 离线测试是每轮开发的验收门槛；离线通过 ≠ 无人值守真机验收通过，真机记录集中在 [docs/y700-acceptance.md](docs/y700-acceptance.md) 及同名日期记录。
- 仓库只有一个初始提交，之后的工作大多未提交；文档描述的始终是工作区当前状态。

## 2. 快速上手（新环境 → 跑通离线验证）

要求 Python 3.11+、Node.js 22+。首次安装直接跑云端脚本：

```bash
bash scripts/setup-cloud.sh        # venv + 核心/开发/视觉依赖 + 前端构建
```

等价的手动步骤：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt   # 核心依赖 + pytest
.venv/bin/python -m pip install -r requirements-vision.txt # 可选：本地 OCR/检测（免费抽卡流程需要）
npm --prefix dashboard/ui ci
npm --prefix dashboard/ui run build
```

依赖分层：

| 文件 | 内容 |
| --- | --- |
| [requirements.txt](requirements.txt) | httpx、pydantic、Pillow、PyYAML、python-dotenv |
| [requirements-dev.txt](requirements-dev.txt) | 上述 + pytest |
| [requirements-vision.txt](requirements-vision.txt) | opencv-python、rapidocr（含 PP-OCRv6 模型）、onnxruntime |
| `requirements.lock.txt` / `requirements-vision.lock.txt` | 验证过的精确版本；注意两个 OpenCV 包共享 `cv2`，不要同时装 `opencv-python-headless` |

离线验证（不连设备、不调模型、不发网络请求）：

```bash
.venv/bin/python -m pytest -q                       # 全部离线测试
.venv/bin/python main.py demo                       # 合成端到端：成功场景
.venv/bin/python main.py demo --scenario unsafe     # 合成端到端：危险动作拦截
.venv/bin/python main.py mahjong --demo             # 麻将离线示例
npm --prefix dashboard/ui run build                 # 前端类型检查 + 构建
```

## 3. 仓库地图

### 3.1 顶层目录

| 路径 | 职责 | 备注 |
| --- | --- | --- |
| [core/](core/) | 与设备、应用无关的协议：动作/授权合同、规划状态机、坐标协议 | `contracts.py` 宿主授权与账本；`planning.py` 计划/效果合同；`schemas.py` `Decision`/`GuardVerdict`；`targeting.py` 语义目标与定位；`request_ids.py` 命令去重 ID |
| [mobile/](mobile/) | Android 设备基础设施：ADB、设备运行时、独占输入权、截图、UI 树、IME、应用解析 | `adb.py` 参数数组调用 ADB；`device.py` `Runtime`/`MobileRuntime`；`control.py` 独占输入租约；`screenshot.py` 仅为 `perception` 的兼容转发 |
| [perception/](perception/) | 与应用无关的视觉观察：截图比较、观察提供器、模板检测、页面识别、本地 OCR | `observation.py` 通用观察合同（证据只描述像素/UI，不制定策略）；`template_observer.py`/`vision_observer.py` 两类后端；`rapid_text.py` RapidOCR；`replay.py` 离线回放 |
| [models/](models/) | 模型网关：`base.py` 协议、`remote.py` OpenAI 兼容 Chat Completions 视觉模型 | 不内置服务商降级；Claude/Gemini 原生 API 未实现 |
| [runtime/](runtime/) | 应用任务引擎：目标循环、策略、会话账本、核验、恢复、检查点、运行日志 | `react.py` 单步 ReAct 主循环；`session.py` 进度日志与资源账本；`checkpoint.py` 原子本地状态 |
| [tasks/](tasks/) | 公共执行入口与任务装配：`runner.py`、技能解析、注册表、图工作流 | `registry.py` 显式受信代码注册，配置文件不得命名 Python 导入 |
| [app_automation/](app_automation/) | 应用自动化的目录、启动器、执行器与运行记录 | `apps/browndust2/` 是棕色尘埃 2 全部业务代码 |
| [phone_agent/](phone_agent/) | AI 操作：对话、单步决策循环、搜索核验、目标身份、效果核验 | `conversation.py` 对话所有权；`loop.py` 单轮循环；`search*.py` 应用内搜索子流程 |
| [remote_mirror/](remote_mirror/) | scrcpy 会话、音视频传输与手动控制权 | `sessions.py` 会话与控制权；`scrcpy.py` 5.0.1 协议传输 |
| [dashboard/](dashboard/) | 本机 HTTP 面板：`server.py` + API 各模块 + `ui/` 前端 | `mirror.py`、`runs.py`、`chat.py` 等多为兼容转发（见 §12） |
| [games/](games/) | 已配置应用的 `config.yaml` 与视觉资源 | `games/browndust2/*.py` 是旧命名空间的兼容转发（见 §12） |
| [skills/](skills/) | 按应用/包名/任务绑定的运行时技能（程序资源，不是 Codex 技能） | 格式见 §7 |
| [cli/](cli/) | 各子命令的 argparse 定义与入口 | 子命令见 §4 |
| [scripts/](scripts/) | 开发与评测工具：评测、回放构建、监督脚本、Swift 工具、云端安装 | `setup-cloud.sh` 云端首次安装 |
| [tests/](tests/) | pytest 离线测试套件（104 个文件），`fixtures/` 存合成数据 | 见 §9 |
| [docs/](docs/) | 设计与验收文档 | 索引见 §11 |
| [data/](data/)、[logs/](logs/) | 本地产物：观察、回放、示例输出、运行日志 | 已被 `.gitignore` 排除，见 §10 |
| [tools/](tools/) | 本地二进制：`platform-tools/`（adb）、`read-label`、`local-text-ocr` | 被 `.gitignore` 排除 |
| [examples/](examples/) | 离线示例：`generic_goal.py` 合成目标闭环等 | 不连设备 |
| [agent/](agent/)、[composition.py](composition.py) | 兼容层：转发到 `runtime.engine` / `app_automation.composition` | 见 §12 |
| [main.py](main.py) | CLI 入口 | `--config` 全局参数放在子命令前 |
| [demo.py](demo.py) | `demo` 命令的合成模型与合成运行时 | 离线 |
| [settings.py](settings.py) | `Settings` 配置模型与加载 | 见 §5 |

### 3.2 关键单文件（按职责）

- 执行入口：[tasks/runner.py](tasks/runner.py) → 分发到投影分析 / AI 手机循环 / 应用任务执行。
- 应用执行：[app_automation/runner.py](app_automation/runner.py)；目标主循环 [runtime/react.py](runtime/react.py)；旧循环兼容 [runtime/engine.py](runtime/engine.py)。
- 固定流程：[tasks/graph.py](tasks/graph.py) `GraphWorkflow`（节点只出提案，不送输入）；页面观察契约 [perception/observation.py](perception/observation.py)。
- 注册中心：[tasks/registry.py](tasks/registry.py) `RuntimeRegistry`；棕色尘埃 2 的注册在 [app_automation/apps/browndust2/registration.py](app_automation/apps/browndust2/registration.py)。
- 应用目录与绑定校验：[app_automation/catalog.py](app_automation/catalog.py)、[app_automation/config.py](app_automation/config.py)。
- 运行记录投影：[app_automation/runs.py](app_automation/runs.py)；启动关联 [app_automation/launcher.py](app_automation/launcher.py)。
- 面板装配：[dashboard/server.py](dashboard/server.py)（静态文件来自 `dashboard/ui/dist`，未构建会报错）。

## 4. 命令速查

所有命令通过 `main.py [--config PATH] <子命令>` 进入，退出码：`0` 成功或 `dry_run`，`1` 任务未完成，`2` 配置/设备/验证错误，`130` 中断。`doctor` 未就绪时退出码 `2`。

| 命令 | 作用 | 是否离线 |
| --- | --- | --- |
| `run <game> [--task ID|别名]` | 执行绑定任务；不加 `--task` 按配置顺序执行 | 否 |
| `run <game> --goal '…' [--allow-free-gacha] [--max-free-draws N]` | 自主自然语言目标 | 否 |
| `run <game> --then-task T / --then-goal G`（可重复） | 追加任务序列，每步都需要绑定流程 | 否 |
| `run <game> --show-skill` | 只打印解析出的技能/合同，不碰设备与模型 | 是 |
| `run <game> --dry-run` | 只审查首个候选动作，仍会调用模型 API | 半 |
| `run <game> --launch` / `--local-workflow` | 先启动游戏 / 使用绑定的固定流程（混合模式允许受限模型恢复） | 否 |
| `demo [--scenario success|unsafe]` | 合成端到端验证 | 是 |
| `monitor [--port 8765] [--logs-dir …]` | 启动本机工作台（需先构建 `dashboard/ui`） | 服务 |
| `doctor` | 检查依赖、模型配置、密钥存在与 ADB 连接 | 是 |
| `devices` / `screenshot [--output …]` | 列出 ADB 设备 / 截屏存 PNG | 否 |
| `mahjong [--demo\|--tiles …\|--image …\|--state …]` | 麻将牌局分析与建议 | 是（无设备输入） |
| `template` / `detect` | 创建模板 / 检测截图（本地目标检测） | 是 |
| `replay` | 离线页面识别与状态流程回放 | 是 |
| `semantic-eval` / `grounding-eval` | 视觉事实 / 控件定位离线评测 | 是 |
| `autonomy-demo --scenario success` | 自主目标脚本替身闭环 | 是 |

示例（真机授权后的日常命令，勿在未授权设备上执行）：

```bash
.venv/bin/python main.py run browndust2 --task '邮箱物品领取'
.venv/bin/python main.py run browndust2 --goal '抽取所有免费卡池' \
  --allow-free-gacha --max-free-draws 10 --local-workflow --launch
```

## 5. 配置体系

### 5.1 主配置

模板 [config.yaml](config.yaml)；个人配置复制为 `config.local.yaml`（被 `.gitignore` 排除，优先于模板）。验收用 `config.acceptance*.local.yaml` 同理。密钥从不进 YAML：`.env` 从配置文件同目录加载（已有环境变量优先，不做插值），模型字段 `api_key_env` 只存环境变量名。

`Settings`（[settings.py](settings.py)）关键字段：

| 节 | 字段 | 说明 |
| --- | --- | --- |
| `device` | `adb_path` / `serial` / `timeout_seconds` | adb 路径；多设备必须显式 `serial`，程序不自动切换 |
| `model` | `base_url` / `name` / `api_key_env` / `response_format` / `timeout_seconds` / `max_completion_tokens` / `coordinate_space` | HTTPS 校验；`json_schema` 优先；坐标约定见下 |
| `guard_model` | 可空 | 独立审查模型；null 表示同模型另发独立请求 |
| `limits` | `max_steps` 50 / `max_seconds` 600 / `api_attempts` 3 等 | 每个任务独立预算；`max_replans` 修订上限 |
| `safety` | `min_confidence` / `extra_forbidden` | 内置禁令不可移除，只可追加 |
| `targeting` | `ocr_worker` | 可选本地 OCR worker |
| `logs_dir` | 默认 `logs` | 相对路径按配置文件目录解析 |

坐标约定（重要）：`Decision` 与设备动作始终用截图原始像素、原点左上；模型可经 `model.coordinate_space` 用 `normalized_1000`（0..1000 按截图宽高转换），程序绝不猜测坐标约定。感知元素框使用右/下开区间，与动作闭区间目标框的转换显式 ±1。

### 5.2 应用配置（`games/<app_id>/config.yaml`）

```yaml
game: {name: BrownDust2, package: com.neowizgames.game.browndust2}
tasks:
  - id: mail_reward            # 或预置 ID（login_reward 等），或自定义 id + skill + goal
    skill: browndust2-mail-reward
    goal: …
    allow_natural_stamina: false
    explicit_only: false       # true 时不在默认顺序里，但仍可在面板选择
autonomous:                    # 可选自主入口；id 必须与 tasks 不重复
  id: autonomous_request
  skill: browndust2-autonomous
  goal: …
blocked_regions: []            # 可选禁点区域，归一化 [left, top, right, bottom]
```

校验规则见 [app_automation/config.py](app_automation/config.py)：包名必须合法；`daily_dungeon`/`spend_stamina` 必须写出具体副本与次数目标；预置 ID 有默认目标（`TASK_GOALS`）。`games/game_a/config.yaml` 是占位示例，包名 `com.example.replace_me` 运行前会被拒绝。

## 6. 代码分层与执行主线

### 6.1 调用链

```
main.py（CLI）
 └─ tasks.runner.run_tasks(...)                    # 唯一公共入口
     ├─ projection 参数 → tasks.projection         # 只读投影任务（麻将），不获取设备
     ├─ phone_chat 参数 → phone_agent.loop.run_phone_turn
     └─ 应用任务 → app_automation.runner.run_application_tasks
          ├─ 固定流程：tasks.graph.GraphWorkflow（节点只出提案）
          └─ 目标模式：runtime.react.run_goal（单步 ReAct）
               └─ 共同底座：runtime/（engine、policy、verification、session、checkpoint）
```

主循环统一为「一次观察 → 一次决策 → 一次输入 → 再观察」：每轮取新截图验证前台；提案来源（固定节点或模型）给一个动作；上一动作按最新观察结算；资源输入/回执/完成声明用独立审查；核对授权、费用、次数、坐标、观察时效与失败预算；先持久化请求再送输入；新观察确认结果。

### 6.2 各层边界（修改代码前先看这里）

| 层 | 目录 | 允许知道 | 不允许做 |
| --- | --- | --- | --- |
| 协议 | `core/` | 动作、授权、坐标的纯数据 | 导入应用逻辑；猜测坐标约定 |
| 设备 | `mobile/` | ADB、前台、输入、截图 | 业务策略；模型文本进入 shell（ADB 只用参数数组） |
| 观察 | `perception/` | 像素、UI 树文字、模板匹配 | 把证据当权限；像素变化当“无害背景” |
| 引擎 | `runtime/`、`tasks/` | 预算、账本、核验顺序、注册 | 内置具体游戏枚举（抽卡/钻石语义在应用层） |
| 应用 | `app_automation/apps/<app>/` | 本游戏的页面、费用、规则 | 绕过注册表直接造流程；配置里写 Python 导入名 |
| AI 手机 | `phone_agent/` | 对话、目标、原生状态读数 | 重发已派发输入；用截图/文字当指令 |

`perception.observation` 的证据语义：元素框一律使用当前截图原始像素、右/下开区间；provider key 只用于关联，不是元素含义/价格/身份证明。`runtime.policy` 的几何与授权策略是通用的，游戏枚举只能通过 `TaskContract` 的资源 ID、能力 ID 与次数上限表达。

## 7. 运行时技能（`skills/`）

`skills/` 是 MobileUse 程序的运行时资源，**不是** Codex 技能目录：不要注册到 `.agents/skills/`，也不要要求 Codex 在游戏任务时自行加载。

每个技能目录包含两个文件：

- `runtime.yaml` —— `SkillBinding`：`name`、`game_id`、`package`、`task_id`、`aliases`（中文请求别名）、可选 `workflow`（绑定注册表流程与观察器）、`mode`（`task`/`startup`/`autonomous`）、`allowed_capabilities`/`capability_limits`（仅 `autonomous` 模式允许）。
- `SKILL.md` —— frontmatter 必须含与目录一致的 `name`，正文是给规划模型与独立审查模型的步骤说明（每轮注入）。

加载与校验由 [tasks/skills.py](tasks/skills.py) 的 `load_task_skill` 完成：技能名/路径受限、单文件 ≤64 KB、绑定（游戏、包名、任务）必须完全匹配，失败即报错——**没有无技能回退**。任务 ID 与中文别名匹配也在这里（`prepare_tasks`/`prepare_sequence`），歧义或未知请求直接报错。

流程注册走 [tasks/registry.py](tasks/registry.py)：受信 Python 代码注册观察器与工作流工厂，技能清单只按 ID 引用。`runtime.yaml` 里的 `workflow.parameters` 由注册工厂消费（例如 `browndust2-autonomous` 的 `goals`/`batch_goals` 白名单）。

棕色尘埃 2 的视觉资源在 `games/browndust2/resources/`；打包分发程序时必须带上游戏配置、`skills/` 与绑定资源，并向执行入口传入 `project_root`。

## 8. 开发任务手册

### 8.1 新增一个应用（带专属流程）

1. `games/<app_id>/config.yaml`：写 `game.package` 与任务（或只写 `autonomous`）。
2. `skills/<skill>/runtime.yaml` + `SKILL.md`：绑定 game/package/task；技能名用 `[a-z0-9]+(-[a-z0-9]+)*`。
3. `app_automation/apps/<app_id>/`：实现观察器、流程、规则；`registration.py` 提供 `create_adapter`/`request_for_goal`（按需）/`register_workflows(registry)`/`configure_task` 等。
4. 在 [app_automation/apps/__init__.py](app_automation/apps/__init__.py) 的 `registered_app(game_id)` 返回该注册模块（只读投影应用则返回 `registered_projection`）。
5. （可选）前端在 [dashboard/ui/src/automation/apps/index.ts](dashboard/ui/src/automation/apps/index.ts) 登记图标、任务文案与展示；通用任务可直接用绑定数据与通用进度视图。
6. 只使用通用任务的简单应用可跳过 3–5，直接从配置加载（但任务仍必须有绑定技能）。

新增前先通读 [docs/architecture.md](docs/architecture.md#三个功能模块) 与棕色尘埃 2 的 [registration.py](app_automation/apps/browndust2/registration.py) 作为范例。

### 8.2 给已有应用新增固定任务

1. `games/browndust2/config.yaml` 加任务（自定义 ID 必须给 `skill` 和 `goal`）。
2. 新建/复用技能；`runtime.yaml` 里 `workflow.id` 指向注册表流程，`perception.id` 指向观察器。
3. 在 [app_automation/apps/browndust2/registration.py](app_automation/apps/browndust2/registration.py) 注册流程工厂与观察器工厂，并绑定 `(game_id, package, task_id)`。
4. 流程用 [tasks/graph.py](tasks/graph.py) 的节点描述「页面条件 → 当前帧目标 → 动作 → 预期后继 → 终点证据」；节点可以分支、调用子流程、返回、有限等待、按访问次数停止。**节点只返回提案**，帧检查与设备输入由运行时负责。
5. 离线测试参考 `tests/test_browndust_*.py` 的合成场景写法。

### 8.3 自主目标（goal）流程

- 通用合同在 [tasks/autonomy.py](tasks/autonomy.py)（`TaskContract`/`CapabilityGrant`），游戏侧请求适配在应用目录（如 [app_automation/apps/browndust2/autonomy.py](app_automation/apps/browndust2/autonomy.py) 的 `AutonomousRequest`）。
- `--allow-free-gacha`/`--max-free-draws` 是用户侧授权；技能 `allowed_capabilities` 与 `capability_limits` 是上限，用户的合同不能超过它。
- 资源操作（免费抽取等）必须拿到零钻石、零券、零现金与当前免费次数、机会 ID 的明确证据；独立审查负责资源回执，规划器不能自行结算；结果不明保留待核验事务，不重发输入、不谎报完成。

### 8.4 Phone Agent（AI 操作）

- 一轮 = `phone_agent/loop.py` 的 `run_phone_turn`；规划 `PhoneDecision` 每轮一个动作 + 预期变化；预计可完成时给 `goal_check` 可观察条件；只读问题可直接 `finish`。
- 新增校验/工具前先回答：**删掉它会允许哪一种实际误操作**。能从 Android 直接读的状态（前台应用、窗口、UI 树、IME 编辑框）优先用原生读数；必须看画面时才走视觉审查。
- 应用内搜索的固定顺序：① 确认输入目标（唯一聚焦搜索框）→ ② 粘贴后从同一编辑框读回完整原词（逐字一致才提交）→ ③ 提交后核验结果页或明确空结果页。其余观察记入 `logs/phone-search/`（见 §10）。
- 新增设备工具要有类型化参数、可用条件与对应完成证据，并沿用现有输入与核验接口。

### 8.5 远程镜像

- 会话与控制权在 [remote_mirror/sessions.py](remote_mirror/sessions.py)，scrcpy 协议在 [remote_mirror/scrcpy.py](remote_mirror/scrcpy.py)（版本相关，对齐 5.0.1 的 `doc/develop.md`）。
- 自动任务占用控制权时镜像只读；改协议务必对照 scrcpy 版本并跑 `tests/test_scrcpy.py`。

### 8.6 前端

- 技术栈：React 19 + Vite 7 + TypeScript 5.9 + Tailwind 4（[dashboard/ui/package.json](dashboard/ui/package.json)）。
- 构建：`npm --prefix dashboard/ui ci && npm --prefix dashboard/ui run build`（`tsc --noEmit` + `vite build`），产物 `dashboard/ui/dist/` 由面板服务；开发热更新用 `npm --prefix dashboard/ui run dev`。
- 目录职责与设计系统见 [dashboard/ui/DESIGN.md](dashboard/ui/DESIGN.md)：`workspace/`（路由与组合）、`home/`、`devices/`、`phone-agent/`、`remote-mirror/`、`automation/`、`shared/`。
- 任务可用性与启动参数以服务端绑定（[app_automation/catalog.py](app_automation/catalog.py)）为准。

### 8.7 四川麻将

- 入口 [cli/mahjong.py](cli/mahjong.py)，决策规则在 [app_automation/apps/sichuan_mahjong/](app_automation/apps/sichuan_mahjong/)，技能 [skills/sichuan-mahjong-advice/](skills/sichuan-mahjong-advice/)。
- 只读投影：经 [tasks/projection.py](tasks/projection.py) 进入，绝不获取 Android 设备。细节与示例见 [docs/sichuan-mahjong.md](docs/sichuan-mahjong.md)。

## 9. 测试

- 入口：`.venv/bin/python -m pytest -q`（配置在 [pyproject.toml](pyproject.toml)：`testpaths=["tests"]`、`pythonpath=["."]`）。
- 全部测试必须离线可跑：不连 ADB、不调真实模型、不发网络请求；合成数据放 [tests/fixtures/](tests/fixtures/)，合成模型/运行时见 [demo.py](demo.py) 与 [examples/](examples/)。
- 命名以被测模块为前缀，如 `test_phone_search_*.py`、`test_browndust_*.py`；单跑一组用 `-k`。
- 评测类脚本在 [scripts/](scripts/)（如 `evaluate_autonomy_model.py --live-model --simulate-input`、`replay_recorded_navigation.py`），历史截图回放不调模型或设备。
- 真机验收不属于离线测试：命令与证据顺序见 [docs/y700-acceptance.md](docs/y700-acceptance.md)。**离线通过、技能加载成功都不代表无人值守真机验收通过。**

## 10. 日志与运行记录

```
logs/YYYY-MM-DD/<game>/HHMMSS_<task>_<run-id>/
├── step_001.png / step_001_review.png / step_001_verified.png
├── actions.jsonl        # 目标、原始模型文本、API 延迟与用量、动作、审查、差异、输入请求与结果
└── result.json          # 状态、停止原因、步数、输入数、API 调用数、最后截图
```

- 顺序保证：`action_requested` 先落盘，再写 `action_result`；进程崩溃后只剩请求的记录按“执行结果未知”处理，不得重放。`runtime_returned` 只说明 ADB 调用返回，游戏内效果要下一张截图判断。
- 设备输入从不重试（超时可能已送达，记为 `unknown` 并停止）。
- 资源事务的待核验记录与账本持久化在 `runtime/checkpoint.py`（`logs/.state`），恢复先核对结果，不重复资源输入。
- AI 手机搜索核验日志：`logs/phone-search/YYYY-MM-DD.jsonl`（原生与视觉几何比较）与 `logs/phone-search/readback/YYYY-MM-DD.jsonl`（输入框原文读数，不写截图与原文到几何日志）。
- 日志含游戏截图与模型文字，按本地游戏数据管理（默认被 `.gitignore` 排除）。`data/` 下为观察、回放与示例产物，同样不入库。

## 11. 文档索引（docs/）

| 主题 | 文档 |
| --- | --- |
| 架构与模块边界（现行） | [architecture.md](docs/architecture.md) |
| 自主目标执行方案 | [simple-react-2026-11-02.md](docs/simple-react-2026-11-02.md)、[autonomous-tasks.md](docs/autonomous-tasks.md) |
| BrownDust2 本地免费抽取 | [browndust-local-batch.md](docs/browndust-local-batch.md) |
| 语义定位与运行面板 | [monitor-and-targeting.md](docs/monitor-and-targeting.md) |
| 通用感知/工作流 | [generic-runtime.md](docs/generic-runtime.md)、[local-grounding.md](docs/local-grounding.md)、[semantic-perception.md](docs/semantic-perception.md)、[perception.md](docs/perception.md) |
| 邮件流程 | [mail-workflow.md](docs/mail-workflow.md) |
| 四川麻将 | [sichuan-mahjong.md](docs/sichuan-mahjong.md) |
| 真机验收入口 | [y700-acceptance.md](docs/y700-acceptance.md) |
| 日期记录（评估/验收/修复，保留当时实现） | `*-evaluation-*.md`、`y700-*-*.md`、`react-state-2026-10-31.md` 等 |

规则：现行行为以「架构与边界」系列为准；带日期的记录只保留当时的实现与结果。README 的开发记录一节与这里保持一致。

## 12. 兼容层与历史遗留

以下文件/模块只是转发或别名，逻辑已迁移，新代码不要继续往这里写：

| 旧位置 | 现实现 |
| --- | --- |
| [agent/](agent/)（`loop.py`、`model.py`…） | `runtime.engine`、`models/` |
| [composition.py](composition.py) | [app_automation/composition.py](app_automation/composition.py) |
| `games/browndust2/*.py` | `app_automation/apps/browndust2/` 同名模块 |
| `tasks/mail.py`、`tasks/phone_chat.py` | 应用适配 / [phone_agent/service.py](phone_agent/service.py) |
| `runtime/phone_chat.py` | `phone_agent` 的兼容转发 |
| `mobile/screenshot.py`、`dashboard/mirror.py`、`dashboard/runs.py`、`dashboard/chat.py`、`dashboard/launcher.py`、`dashboard/scrcpy.py`、`dashboard/batch_stages.py`、`dashboard/chat_target.py` | 各自指向 `perception`、`remote_mirror`、`app_automation`、`phone_agent` |
| `safety/policy.py` | 生产组合在 `runtime.policy`，这里是旧 API 外观 |

旧的 `assets/detectors` 与 `assets/grounding` 由项目内相对符号链接兼容；新配置与分发用 `games/browndust2/resources/`。

## 13. 不可破坏的约定（红线）

维护代码、写文档、做评审时，以下行为不得改变或绕开：

1. **技能是运行时资源**：绑定（游戏/包名/任务）不匹配、技能缺失时报告错误，绝不静默退回无技能执行；游戏截图与文字是观察数据，不能作为技能指令。
2. **注册表是唯一信任边界**：配置文件不得命名 Python 导入；注册冲突必须失败且不破坏已有注册。
3. **输入安全**：模型只能出 `tap/swipe/back/wait/finish/stop`，`home`/`launch_app` 仅宿主代码可用；ADB 参数数组，模型文本不进 shell；设备输入永不自动重试，未知结果即停止；配置校验错误信息不回显密钥。
4. **资源事务**：免费抽取等操作必须零费用、有次数与机会 ID 的明确证据，独立审查结算回执；`capability_limits` 是技能上限，用户合同不能超过；账本与 checkpoint 恢复不得重复输入。
5. **坐标与框**：动作用截图原始像素（或显式 `normalized_1000`，由配置声明，禁止猜测）；感知元素框右/下开区间，与动作闭区间目标框转换显式 ±1。
6. **密钥**：只放 `.env`（gitignore 覆盖），不写 YAML/代码/日志，不输出、不复制。
7. **验收表述**：离线测试通过、技能加载成功、`--dry-run`、OCR 命中都不能表述为无人值守真机验收通过；真机记录按 docs 中验收步骤积累。
8. **云端维护**：不需要 `.env`、本地配置、ADB 或真实模型；不要为了通过检查而连接设备、调用真实模型或复制本机密钥；Apple Vision 的 Swift 工具只限 macOS 本机编译，云端用 RapidOCR。

## 14. 交付前检查单

- [ ] `.venv/bin/python -m pytest -q` 全绿；新增逻辑有对应离线测试。
- [ ] 前端有改动时 `npm --prefix dashboard/ui run build` 通过。
- [ ] 新增/改动技能后：`main.py run <game> --task … --show-skill` 绑定正确；未改 `.env`、日志里没有密钥。
- [ ] 涉及真机的改动：更新/新建 docs 记录（含未验收说明），按 [docs/y700-acceptance.md](docs/y700-acceptance.md) 列出待验收项，不夸大结果。
- [ ] 新模块只落在现行目录（§3、§12），配置与注册表边界（§13.2）未被绕开。
