# MobileUse

2026-11-04（固定流程后端）：固定流程和自主模型共享执行入口。已知页面按本地节点运行，未知页面可在原任务中由模型导航恢复。普通邮件已接入固定流程，BrownDust2 竖屏免费单抽已接入两阶段事务。使用方式和覆盖范围见 [固定流程与模型恢复](docs/architecture.md#固定流程与模型恢复)。

2026-11-04（逐池免费抽取）：按 MFABD2 的免费路线将卡池发现、选池、免费单抽、结果返回和页签切换纳入自有流程。使用方式和支持范围见 [BrownDust2 逐池免费抽取](docs/architecture.md#browndust2-逐池免费抽取)。

2026-11-02（定位版本真机验收）：运行面板已用于 Y700 实测，四次尝试累计约 30 分钟执行、57 次模型请求、3 次导航点击、0 次抽取，验收未通过。期间修复 OCR 亚像素边界、标题误关联及归一化坐标 Schema 上界/恢复，407 项回归通过。末轮坐标协议合法，但审查器自身的位置误差反复阻断弹窗关闭，最终超时。见 [本轮完整记录](docs/y700-targeting-acceptance-2026-11-02.md)。

2026-11-02（语义定位与运行面板）：自主远程模型入口分离语义规划与控件定位，独立审查返回自身定位框，宿主比较几何位置；加入本机 OCR 文字证据及无效果恢复预算。新增本机只读实时面板，查看指令、当前步骤、截图落点、模型决策说明、审查与效果，也支持历史回放。391 项离线回归通过；上次真机四个偏移提案均被本机证据检查拒绝。本轮没有操作设备或请求真实模型，仍需真机验收。见 [实现与使用](docs/monitor-and-targeting.md)。

2026-10-31（ReAct 状态协议修复）：当前待核验动作由宿主限定，陈旧回报触发有限状态同步与重新规划；计划和页面判断可修订，历史输入与资源预算保留。370 项测试通过，配置模型纯合成闭环以 8 次请求、3 次模拟操作完成。前次真机失败报文已在本地复现恢复路径，本轮没有操作真机。见 [修复与验证记录](docs/react-state-2026-10-31.md)。

2026-10-31（重构后真机验收）：已在 Y700 横屏运行正式自主免费抽卡任务。开始页动画通过最终语义复核，实际执行 1 次开始页点击；加载转为段位提示后重新规划时，模型再次回报已结算的旧动作，因宿主状态不匹配停止。有效运行 184.080 秒、7 次模型请求、0 抽取，验收未通过。见 [真机验收记录](docs/y700-acceptance-2026-10-31.md)。

2026-10-31（架构重构）：通用合同、Android 操作、感知、唯一运行时与模型网关已分层；BrownDust2 请求、资源规则、覆盖范围和提示词放到游戏适配目录。新任务仍走 `tasks.runner.run_tasks` 和绑定的运行时技能。目标模式遇到像素变化会复核当前动作前提，已确认效果独立于下一步批准。349 项离线测试通过；配置模型在纯合成 UI 中以 8 次请求、3 次模拟点击完成闭环。历史真机三帧仅做本地标注回放，本轮没有操作设备。见 [架构与边界](docs/architecture.md)、[本轮验证](docs/architecture-evaluation-2026-10-31.md)、[Y700 验收入口](docs/y700-acceptance.md)。

以下带日期的进展记录保留当时的实现与结果；当前行为以上述架构说明为准。

2026-10-30（首次自主真机尝试）：已在 USB 连接的 Y700 上启动 BrownDust2 并运行每日免费抽卡目标。任务在 TOUCH TO START 页面因动画导致完整目标区域像素变化而停止，8 次模型请求，0 次游戏输入、0 次抽取。未放宽检查或手工代点，真实任务未完成。见 [真机记录](docs/y700-autonomous-trial-2026-10-30.md)。

2026-10-30（自主任务阶段）：新增显式自然语言 `--goal` 入口，复用原执行器，绑定通用规划技能；模型维护子目标，宿主仅登记独立审查确认的动作效果。任务级免费抽取授权、零资源核验和次数预算已接入，旧邮件模式不变。329 项离线测试通过；配置模型在合成页面中以 8 次请求、3 次模拟点击完成免费抽取及结果确认，没有使用抽卡专用生产状态机。尚未在真实 BrownDust2／Y700 验收。见 [自主任务入口](docs/autonomous-tasks.md)、[模型闭环评测](docs/autonomous-evaluation-2026-10-30.md)。

2026-10-30（本地证据阶段）：新增按场景／元素／区域标注的不确定项、通用本地 OCR 与完整控件定位后端，仍复用原任务入口和独立审查。281 项离线测试通过；11 张真实截图配合标注语义候选的本地回放为 8/11 个阶段正确，三个邮箱页面因特殊字体识别失败而停止。旧模型回复中领取按钮的边界 IoU 从约 0.937 提升到 1.0，本地处理约 1.8 秒；这没有消除远端模型延迟。默认流程保持原版，未操作设备。见 [接口与构建](docs/local-grounding.md)、[评测结果](docs/local-grounding-evaluation-2026-10-30.md)。

2026-10-30（视觉事实阶段）：新增通用 `vision-facts-v1`、邮件事实适配、截图级缓存、调用预算和局部像素复核接口。11 张历史截图的标注事实回放通过，245 项离线测试通过。配置模型的实测空邮箱关键事实 4/4 命中，但约 40.9 秒耗时、不确定项粒度与目标边界仍是阻碍；默认流程尚未切换，未操作设备。见 [接口与评测命令](docs/semantic-perception.md)、[实测结果与后续优先级](docs/semantic-perception-evaluation-2026-10-30.md)。

2026-10-30：已抽出通用观察与工作流接口、受控适配器注册表和旁路变化分析器，邮件流程迁移到游戏适配目录。新增不同任务 ID、不同布局、采用模拟 UI-tree 证据的离线示例；真实 UI-tree/OCR 采集尚未接入。变化分析只记录证据，不参与动作放行。接口、配置与验证方法见 [通用运行时](docs/generic-runtime.md)，结果见 [本轮离线验收](docs/generic-runtime-evaluation-2026-10-30.md)。

2026-10-29：新增普通邮件的实验性本地页面识别、状态流程和离线 `replay` 命令；点击/完成动作现强制要求完整目标边界。新流程通过 `run_tasks(..., local_workflow=True)` 或 CLI `--local-workflow` 显式启用，独立视觉审查与原有 freshness 保护继续执行。当前 21 个回放画面有 19 个符合标注，两个真实动画帧被保守判为未知；尚未进行新版本真机验收。使用方式见 [邮件流程与回放](docs/mail-workflow.md)，取舍与证据见 [首批开发评估](docs/mail-evaluation-2026-10-29.md)。

已增加本地目标检测基础能力：多模板、多尺度、搜索区域、重复框合并，以及 JSON/标注图/未审核数据记录。安装 `requirements-vision.txt` 后使用 `python main.py template` 创建模板，`python main.py detect` 检测已有截图。详情见 [本地目标检测](docs/perception.md)。检测命令本身不输入；可选邮件流程通过原执行器使用检测结果，尚未实现训练。

面向 Android 手游日常任务的 Python MVP：**截图 → 远端视觉模型 → 安全审查 → ADB 单步操作 → 重新观察**。Y700 只运行游戏，电脑负责 Agent 和模型调用。

当前实现适合验证邮件领取、签到、挂机奖励等 UI 工作流。默认只启用 `mail_reward`。没有 APK、UI Tree、实时战斗、Web UI 或调度系统。默认流程不调用 OCR；新本地证据后端通过实验绑定显式启用。旧监督探索的导航标签工具保持原范围。

## 当前状态

- ADB 控制层、图片 API 适配、严格动作 Schema、独立视觉审查、任务循环和日志已实现。
- 可用离线合成场景验证成功流程和危险动作拦截。
- 已连接 Y700，并在 Codex 逐步视觉监督下通过 MobileRuntime 完成 BrownDust2 的 5 封普通邮件奖励领取：打开邮件、全部领取、关闭奖励展示，最终邮箱显示 `0/100`。监督日志位于 `logs/2026-09-09/browndust2_supervised/191840_mail_reward_0fca1862/`。
- **无人值守 Agent 尚未通过真机验收。** 历史自动规划曾给出错误的邮件图标纵坐标，由监督者在点击前中断；成功领取来自逐步监督操作，不能当作豆包自主闭环已经可靠的证据。当前重构版本 349 项离线测试通过。
- 支持 OpenAI 兼容的 Chat Completions 图片接口。Claude/Gemini 原生 API 尚未实现；只有兼容该协议的网关才能使用这个适配器。

## 项目内可复用技能

MobileUse 程序的普通邮件领取步骤保存在 [browndust2-mail-reward](skills/browndust2-mail-reward/SKILL.md)。`games/browndust2/config.yaml` 的 `mail_reward.skill` 绑定它；运行任务时程序自动读取，无需手动指定技能名或依赖 Codex。

从项目根目录执行：

```bash
# 只展示匹配的技能与步骤，不连接设备、不读取密钥、不调用模型
.venv/bin/python main.py run browndust2 --task '领取邮箱奖励' --show-skill

# 真机执行：自动加载技能，再走规划、独立审查、单步输入与重新观察
.venv/bin/python main.py run browndust2 --task '领取邮箱奖励'
```

原有 `--task mail_reward` 和不指定任务时的配置任务执行也会自动加载同一技能。中文请求按技能 `runtime.yaml` 中的明确别名匹配；目前不做任意自然语言意图识别。未知或歧义请求报错，绑定的技能缺失、包名或任务不匹配时也报错，不退回无技能执行。

`tasks.skills.prepare_tasks` 负责解析与加载，`tasks.runner.run_tasks` 是 CLI 和未来应用共用的执行入口。每轮规划模型和独立审查模型都会收到技能正文；任务日志与结果记录技能名称、项目相对路径、内容摘要 SHA-256。下次运行会重新读取文件，更新技能即可更新流程。打包程序时应包含游戏配置、`skills/` 和技能绑定的视觉资源，并向执行入口传入包含这些资源的 `project_root`。

BrownDust2 的视觉模板、页面清单和控件参考集中在 `games/browndust2/resources/`，游戏专用的演示和评估实现在 `games/browndust2/cli/`。原命令继续从 `main.py` 进入。旧的 `assets/detectors/browndust2` 和 `assets/grounding/browndust2-mail` 由项目内相对符号链接兼容。新配置及不保留符号链接的分发使用游戏目录下的资源路径。

这些文件是程序资源，不注册为 Codex 技能，也不要求 Codex 自动读取。`scripts/mail_step.py` 和监督记录说明保留为开发调试工具，不参与程序的自动技能加载。技能接入不代表无人值守模型已通过真机验收。

离线测试覆盖请求匹配、技能缺失和错误绑定、项目迁移、文件更新、每轮 API 提示注入与审查、日志记录，以及监督脚本的截图过期和重复输入保护。

## 安装与离线运行

Python 3.11 或以上。在项目目录执行：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip install pytest

python main.py demo
python main.py demo --scenario unsafe
python -m pytest -q
```

Windows 的虚拟环境激活命令为 `.venv\Scripts\activate`。本工作区已经准备好 `.venv`，可直接使用 `.venv/bin/python`。

`requirements.lock.txt` 保存了验证环境的精确依赖版本；需要复现时可用 `python -m pip install -r requirements.lock.txt`。成功与危险动作拦截两个离线场景均已通过；设备实时状态请用 `doctor` 检查。

`demo` 使用本地生成的三张示意页面和脚本模型，不连接设备、不发起网络请求，也不验证真实视觉识别能力。成功场景经过两次点击、三次观察及审查后完成；危险场景在第一次输入前被模拟审查拒绝。两种场景的验收通过均返回退出码 0。

## 连接 Y700

1. 平板安装游戏并完成登录。打开开发者选项和 USB 调试。
2. 使用数据线连接电脑，在平板确认这台电脑的调试授权。
3. 安装 [Google 官方 Platform-Tools](https://developer.android.com/tools/releases/platform-tools)，让 `adb` 位于 PATH，或设置 `device.adb_path` 为其绝对路径。不需要 Android Studio。
4. 打开游戏，保持固定方向、全屏、屏幕常亮；任务运行期间让 Agent 独占设备输入。

```bash
python main.py devices
python main.py screenshot --output logs/device.png
python main.py doctor
```

`devices` 应看到一台状态为 `device` 的设备。`unauthorized` 需要在平板授权；`offline` 需要检查连接。多设备时必须显式配置 `device.serial`，程序不会自行切换设备。

`doctor` 只检查配置、密钥是否存在和 ADB 连接，不显示密钥，不调用付费 API。未就绪时退出码为 2。不能据此断言账户支持所选模型。

## 配置第一个任务

复制 `config.yaml` 为 `config.local.yaml`，填写：

```yaml
device:
  adb_path: adb
  serial: null

model:
  base_url: https://api.openai.com/v1
  name: "填你的视觉模型 ID"
  api_key_env: OPENAI_API_KEY
  response_format: json_schema
```

其余字段可保留模板值，省略的字段也有默认值。默认优先读取项目中的 `config.local.yaml`，不存在时读取 `config.yaml`。本工作区已下载 macOS Platform-Tools 到 `tools/platform-tools/`，本地配置指向它，不依赖系统 PATH。密钥从配置文件同目录的 `.env` 加载到环境变量，已有环境变量优先；不执行 Shell 或变量插值。`.env` 已被 Git 忽略。不要把真实密钥写进 YAML、代码或日志。

`games/game_a/config.yaml` 是包名和任务占位示例；替换包名后还须创建并绑定匹配游戏/包名/任务的运行时技能，无绑定会在连接设备前报错。另一个应用的完整离线示例见 `examples/generic_goal.py`。绑定完成、游戏已在前台时可执行：

```bash
# 只截图、调用规划与审查 API，检查一个动作，不输入、不启动应用
python main.py --config config.local.yaml run game_a --task mail_reward --dry-run

# 执行真实任务
python main.py --config config.local.yaml run game_a --task mail_reward

# 可选：先启动已配置的游戏，再执行
python main.py --config config.local.yaml run game_a --launch
```

`--config` 是全局参数，需要放在子命令前。`--dry-run` 仍然会发送截图到配置的模型 API 并产生 API 用量；它只保证不向设备输入。

没有 `--task` 时按游戏配置顺序执行。任一任务停止、失败或中断后不继续下一个任务。每个任务独立受步骤与时间限制；这些限制不是整组日常的共享预算。

## 运行边界与安全

模型输出 `Decision.move`，只允许 `tap`、`swipe`、`back`、`wait`、`finish`、`stop`。例如：

```json
{
  "move": {"action": "tap", "args": {"x": 450, "y": 300}},
  "reason": "领取邮件奖励",
  "observation": "邮件页面有免费的可领取奖励",
  "target": "一键领取",
  "target_bounds": {"left": 400, "top": 270, "right": 500, "bottom": 330},
  "confidence": 0.98,
  "risks": [],
  "completion_evidence": ""
}
```

执行器的坐标始终使用截图原始像素，原点左上。模型接口可通过 `model.coordinate_space` 显式选择 `original_pixel`（默认）或 `normalized_1000`。后者将模型的 0..1000 坐标按截图宽高转换成像素；独立审查会收到其自身配置所要求的坐标，不根据数值大小猜测坐标约定。本地豆包配置使用 `normalized_1000`。日志中的 `api_reply.raw` 保留原始坐标与坐标类型，`decision` 和实际动作使用像素坐标。`swipe.duration` 单位为毫秒，`wait.seconds` 单位为秒。`home` 和 `launch_app` 仅供宿主代码使用，模型无权调用。

执行需要依次通过：

1. Pydantic 严格校验：拒绝未知动作、额外字段、字符串坐标、越界坐标和非法时长。
2. 本地策略：风险非空、低置信度、缺少目标或完成证据均停止；可配置额外禁点区域。
3. 自主目标使用单步 ReAct：一次模型决策同时给出动作、目标框与落点；执行后由下一轮观察判断结果。普通导航取消独立定位、盲审查与最终大模型复核。资源操作、资源结果、费用不明场景和完成声明保留专门核验。
4. 自主导航不以全屏像素差拒绝背景动画；输入前检查前台、方向、时效和可用的结构化/OCR 证据。资源目标保留局部变化检查，变化时丢弃候选重新观察。已有任务/邮件工作流保留原审查及像素检查。详见 [当前执行方案](docs/simple-react-2026-11-02.md)。
5. 明确的动作分派器调用 MobileRuntime；ADB 使用参数数组，模型文本不能进入 Shell。

旧任务模式继续禁止充值、购买、钻石买体力、抽卡（包括免费抽）、出售、分解、删除、稀有道具、账号密码修改和退公会等操作。自主模式只在本轮合同及绑定技能共同允许时接受明确零成本的免费抽取，不能消耗钻石、券或现金。自然恢复体力必须在对应任务中显式启用 `allow_natural_stamina: true`。副本或体力任务必须写出具体副本与次数目标；次数目标目前由视觉任务上下文约束，没有资源计数器。

混有付费商品的商店页面会被拒绝，所以部分游戏的“免费商店礼包”第一版可能无法自动领取。默认任务只处理邮件，后续逐个验证其他任务。

**视觉识别依然有漏判可能。** 本地规则能强制执行已识别风险和结构化边界，不能从像素确定性地证明按钮免费。两次模型调用也不是形式化安全保证；截图复核与最终输入之间仍有很短的时间窗口。动画可能触发保守停止，微小变化也可能低于检测阈值。需要通过具体游戏的真机记录评估感知、动作有效性和任务完成率；局部工具及已知流程作为可选能力。

动态背景校验将完整目标和外围区域分开：独立审查先读取参考图与新图，核对完整按钮、文字、可用状态和资源代价；完整目标仍使用原来的细粒度像素阈值。仅当审查确认同页、目标未变且变化全是背景动画时，才允许外围区域变化。点击前的第三张图再次检查完整目标，以及整屏和目标周边的新增变化。目标内部的动画仍可能触发停止，不能靠运动掩码排除价格或按钮文字。阈值没有提高。

`scripts/free_draw_step.py` 是本次用户明确授权的 BrownDust2 免费抽取探索工具，复用同一校验函数。它每次保存两张整屏观察图，由 Codex 分别检查后才提交单次点击；`--background-reviewed` 只记录监督者对此图对的判断，不是自动识别动画。它不调用远端审查模型，不是 `run_tasks` 的无技能回退路径，也不代表已注册免费抽取运行时任务。程序的正式任务绑定和禁止规则保持不变。

监督导航可选使用 `--navigation-label`，仅适用于人工已检查整屏且确认不消耗资源的“抽抽乐”导航文字，不能和 `--free` 一起使用。本地 macOS Vision 必须在三张原始截图中识别出完全相同的标签，置信度至少 0.95，位置漂移不超过 2 个原始像素；证据绑定到截图指纹及目标边界。识别失败、组件缺失、资源不是 `none`、新弹窗或外围新增变化仍停止。免费抽取按钮保持完整目标像素校验，不使用导航例外。Apple Vision 需要 macOS；可在项目根目录编译可选组件：

```bash
xcrun swiftc -module-cache-path /private/tmp/mobileuse-swift-cache scripts/read_label.swift -o tools/read-label
```

2026-09-09 本轮真机验证已识别“抽抽乐”标签，但主界面后续动画超出了先前图对覆盖的变化区域，仍被新增变化检查拦截；本轮没有发出设备点击，免费抽取为 0 次。不能将这次离线验证或 OCR 成功表述为导航、免费抽取或无人值守验收通过。证据保存在 `logs/2026-09-09/free_draw_supervised_v2/`。


背景运动区域来自两张经过审查的截图之间的像素差异，并适度扩大边缘以容忍连续动画。它不能区分同一运动区域内出现的所有新内容，因此仍依赖视觉审查和完整目标区域的稳定性。测试覆盖背景动画、按钮文字变化/移动/遮挡，以及审查后在其他区域新出现的弹窗；不代表对所有游戏页面的无误触保证。全局与目标差异阈值保持原值，没有为通过真机测试而提高阈值。

默认每个任务最多 50 步、600 秒；API 最多尝试 3 次。401/400、拒绝回答、响应截断等立即停止；临时网络故障、429、部分 5xx 和非法 JSON 有限重试。**设备输入从不重试**：超时可能意味着动作已经送达，因此记为 `unknown` 并停止。

任务截止后不再发起新的 ADB 命令；已发送的输入无法撤回。HTTP 的超时是网络阶段超时，不是强制终止整个请求的实时计时器；等待中的请求可能晚于任务截止返回，但晚到结果不会执行。`Ctrl+C` 停止后写入结果。

不变化检测使用低分辨率图像平均差异；动作循环检测覆盖单动作及 2～4 步的短循环。长循环仍受最大步骤/时间限制。完成需要当前截图中的可见证据，并由视觉审查再次确认；这是模型验证结果，不是读取游戏后台状态。

## 日志

```text
logs/YYYY-MM-DD/game_a/HHMMSS_mail_reward_<run-id>/
├── step_001.png
├── step_001_review.png
├── step_001_verified.png
├── step_002.png
├── ...
├── actions.jsonl
└── result.json
```

每次运行使用独立目录。JSONL 保存任务目标、原始模型文本、API 延迟和用量、解析后的动作、独立审查结果、截图差异、实际输入请求及执行结果。`result.json` 保存状态、停止原因、步数、实际输入数、API 调用数和最后截图。

输入前的 `action_requested` 先落盘，再写 `action_result`。若进程崩溃留下只有请求的记录，应按执行结果未知处理，不能直接重放。`runtime_returned` 仅表示 ADB 调用成功返回，游戏中的效果需要下一张截图判断。

运行前的配置错误通过命令行报错，此时尚未建立任务日志；强制杀进程、磁盘写入失败也无法保证最终结果文件完整。日志含游戏截图与模型文字，请按本地游戏数据管理，默认已被 `.gitignore` 排除。

## 项目结构

```text
core/         通用动作、计划、授权与资源声明合同
mobile/       Android/ADB 操作、设备选择、坐标与输入分派
perception/   帧、元素、证据、不确定性及可选感知后端
runtime/      执行循环、提案来源、进度与事务账本、策略、复核、日志
models/       模型 HTTP/图片/结构化协议和通用提示词
games/        应用配置；BrownDust2 业务请求、规则、提示词与流程经验
skills/       程序运行时资源，按游戏/包名/任务严格绑定
tasks/        任务解析、技能加载、固定流程图、注册接口和 run_tasks 公共入口
composition.py 已安装应用与提供器的可信组合位置
agent/        旧模块路径的中性导入兼容
cli/          命令行适配
examples/     无设备示例；明确区分脚本替身与真实模型评测
tests/        分层、授权、效果、动态界面与异常回归
```

## 真机验收

重构版本每日免费抽卡的完整命令与验收条件见 [Y700 验收步骤](docs/y700-acceptance.md)。本轮未进行真机输入。

离线测试通过后，按以下顺序记录证据：

- `devices` 识别已授权 Y700，截图方向与分辨率正确。
- 填入真实游戏和模型配置，`--dry-run` 的目标坐标及审查结论正确。
- 完成一次真实邮件奖励领取，日志显示点击后重新观察并确认完成。
- 连续运行 5～10 分钟的已限定 UI 任务，统计停止原因和 API 调用量。
- 使用可控的已知页面检查购买/充值识别，先以 `--dry-run` 验证，不执行危险操作。

完成这些之后再加入更完整的日常配置、Game Skills、模板匹配或调度。

## 接口依据

图片输入格式依据 [OpenAI 官方视觉输入文档](https://developers.openai.com/api/docs/guides/images-vision)，结构化返回依据 [Structured Outputs 文档](https://developers.openai.com/api/docs/guides/structured-outputs)。优先使用 `json_schema`；仅在所选兼容网关明确不支持时配置 `json_object`，本地严格校验始终保留。适配器不会自动降级或切换服务商。
# 本地运行面板

在项目根目录执行 `.venv/bin/python main.py monitor`，打开 `http://127.0.0.1:8765`，可实时查看指令、当前阶段、子目标、截图、点击落点、模型决策说明、独立审查和动作效果，也能回放已有日志。面板只读，打开页面不连接设备或调用模型。

首次构建：`npm --prefix dashboard/ui ci`、`npm --prefix dashboard/ui run build`。任务继续复用原有 `run` 入口。通用语义定位协议、失败恢复、验证边界和配置见 [运行面板与定位说明](docs/monitor-and-targeting.md)。
