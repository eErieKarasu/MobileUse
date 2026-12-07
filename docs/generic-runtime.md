# 通用感知、工作流与旁路变化分析

2026-10-30：这次抽取的是可跨应用复用的接口、校验与执行组织。真实识别后端仍主要是已标定的模板；UI-tree 示例全部为合成快照，尚未实现真实 UI-tree 采集、通用 OCR 提供器或结构化视觉模型提供器。

## 数据与调用边界

```mermaid
flowchart LR
    A[本轮截图] --> B[ObservationProvider]
    B --> C[ScreenObservation]
    C --> D[注册的应用 Workflow]
    D --> E[Decision 候选动作]
    E --> F[原有策略与独立审查]
    F --> G[最新观察与目标连续性校验]
    G --> H[原有 freshness 与执行器]
    C -. 多帧证据 .-> I[ChangeAnalyzer 旁路日志]
    H --> A
```

核心执行循环只依赖 `Workflow` 与 `ObservationProvider`，没有 BrownDust2、邮件页面或任务 ID 分支。应用任务规则放在适配器；截图中的文字和工具返回内容都是观察数据，不能注册代码或成为技能指令。程序仍使用 `prepare_tasks` 和 `run_tasks`，运行时资源继续放在项目 `skills/`。

## 通用观察契约

实现入口为 `perception/observation.py`。

| 类型 | 内容 |
| --- | --- |
| `FrameInfo` | 截图指纹、原始宽高、采集单调时间 |
| `Evidence` | 来源 `template/ocr/ui_tree/vision/image`、提供器、所属截图、区域和原始工具分数 |
| `VisualElement` | 本帧元素 ID、提供器内的关联 key、角色、名称/文字、完整边界、enabled/occluded 三态、属性和来源证据 |
| `ScreenObservation` | 版本、帧、提供器 ID、候选场景及 known/unknown/ambiguous、覆盖层状态、元素与诊断 |
| `ObservationProvider` | `id`、`fingerprint`、`observe(screen)` |

场景 ID 由适配器定义，例如 `preferences.panel`；通用层没有游戏页面枚举。`unknown` 保留给未确认状态。候选场景可以保留局部目标证据，但 `scene_status=unknown` 不会变成已确认场景。

`overlay_state=not_observed` 仅表示提供器未观察到覆盖层，不能证明绝对没有弹窗。工具分数保留来源，不把不同算法的分数当作同一概率相加。相同元素 key 只帮助关联，不能证明含义、代价、位置未变。

所有边界统一为当前截图原始像素、右/下边界不包含。`CoordinateTransform` 支持提供器显式声明的裁剪/缩放映射，拒绝越界，不猜坐标约定。换分辨率或方向会被变化分析记录为几何变化；原执行器仍按既有规则停止任务中的旋转。

模型输出及审查 candidate 可以按模型配置使用 `normalized_1000`。观察证据保持明确标记的原始像素协议，模型适配器提示两者的区别，不把原始证据框当作归一化坐标。该传输协议有离线模拟 HTTP 测试，尚未验证实际视觉模型的理解效果。

执行循环在使用观察前重新验证帧、时间、元素唯一性、证据来源和边界。即使像素完全相同，旧采集时间的观察也不能用于新采集。提供器可以缓存识别计算，但必须重新绑定当前帧，不能返回过期观察。

## 模板后端迁移

`perception/pages.py` 保留为标定模板后端，页面 ID 改为配置字符串。其固定尺寸和布局约束属于该后端，不再进入通用观察契约。

`TemplatePageObserver` 将模板结果转为 `ScreenObservation`，并保留每个页面候选的缺失锚点、歧义锚点、布局差异和局部目标。页面整体不满足条件时，仍可报告某个稳定锚点的局部目标；发生冲突的 key 不通过挑最高分消歧。这些目标证据不会让未知页面自动执行。

`perception/types.py` 中原有的 `Detection.template_id` 是模板后端/旧 CLI 的兼容数据，不是新的通用元素协议。新后端输出 `VisualElement` 即可。

## 工作流契约与绑定

`tasks/workflow.py` 定义通用接口：

- `observer` 与 `target_key`：提供器和当前候选目标关联键。
- `propose(observation)`：产生候选 `Decision`。
- `validate_candidate(observation, decision)`：在最新观察上核对任务前提。
- `action_executed(decision)`：输入成功返回后登记待验证动作。
- `complete(observation)`：在最终观察上核对完成条件。
- `context()` / `result()`：输出可记录的任务进度和结果。

工作流通过 `validate_target_continuity` 复核候选动作，由执行器下发输入。候选框必须精确匹配原帧的完整控件。复拍时核对观察器、画面尺寸、控件身份、文字、属性和遮挡状态。OCR 字框或模板匹配框发生轻微变化时，必须在两帧同一位置找到来自同一来源的局部视觉证据。每条边的偏移最多为对应控件尺寸的 1/12，上限为 12 个原图像素，且两框交并比至少为 0.85。原点击点或滑动端点必须留在两框交集内，并沿发生抖动的方向留出与偏移量相同的余量。点击点被其他按钮占用时，执行器丢弃候选并重新观察。资源操作还要通过任务自身的费用与回执核验。

邮件行为现在位于 `app_automation/apps/browndust2/mail.py`；`tasks/mail.py` 只保留导入兼容。直接调用邮件类时应传入观察提供器，并使用新的观察参数；稳定的程序入口仍是 `run_tasks`。

绑定使用代码注册的工厂，不从 YAML 导入 Python 模块：

```yaml
workflow:
  id: browndust2-mail-v1
  perception:
    id: browndust2-mail-pages-v1
    resource: games/browndust2/resources/detectors/mail-ui/pages.yaml
```

`RuntimeRegistry` 分别注册观察提供器和工作流。工作流注册声明允许的 `(game_id, package, task_id)` 集合，工厂得到观察提供器和已验证的参数。绑定时复制配置，每次创建独立的工作流/提供器实例，避免跨任务进度与可变参数泄漏。

`default_registry()` 是默认应用适配的组合点；宿主也可构造注册表并传给 `run_tasks(..., registry=..., local_workflow=True)`。缺失注册、绑定不符、资源缺失或越出项目时在设备操作前报错，不回退到无技能路径。新增 task ID 可以通过技能和明确目标接入，仍须与 `runtime.yaml` 一致，不需要修改全局任务枚举。

## 变化分析器的职责

`perception/changes.py` 消费两帧及其观察，输出 `ChangeReport(mode=shadow)`：

- 画面尺寸/提供器变化、场景证据变化。
- 元素新增、不再被观察到、位置变化、文字/可用状态/属性等证据变化。
- 提供器明确观察到的覆盖层。
- 完整目标区域的像素变化；定位丢失后仍保留旧区域检查。
- 整屏变化区域、与观察元素的关系以及尚未解释的部分。

“元素不再被观察到”不等于物理消失；“stable_evidence”也不等于可点击。像素运动统一保留为未解释变化，不自动标为无害背景。提供器没有弹窗证据时，像素分析不会凭空输出已识别弹窗。

执行循环在动作效果观察、审查前和最终输入前记录旁路报告。旁路结果不进入规划/审查上下文，不提供 `allow`、`safe` 或背景豁免。旁路分析失败只记录错误，原有独立审查、工作流复核和 freshness 继续决定是否执行。已验证无论旁路成功或失败，审查拒绝仍然阻止输入。

## 离线重跑

```bash
.venv/bin/python -m pytest -q

# 旧邮件回放保持可用；两个真实动画帧仍判 unknown，当前退出码为 1。
.venv/bin/python main.py replay

# 从已有本地数据集创建新变化断言清单，不改写旧清单/截图。
.venv/bin/python scripts/build_mail_change_replay.py
.venv/bin/python main.py replay \
  --dataset data/replays/browndust2-mail/dataset-changes-20261030.json

# 第二个应用/任务/观察后端：输出目录必须不存在。
.venv/bin/python -m examples.offline_preferences \
  --output-dir data/examples/preferences-new-landscape --width 720 --height 400
.venv/bin/python -m examples.offline_preferences \
  --output-dir data/examples/preferences-new-portrait --width 400 --height 600
```

第二个示例使用模拟 UI-tree 快照和脚本审查器，不依赖模板，不控制真实应用。它验证接口、绑定、状态、两种布局和保护链路，不能证明真实 UI-tree 提取或跨应用模型准确率。产物 `verification.json` 明确标记 `synthetic_offline`、无设备、无远端模型和未通过无人值守验收。

通用 `replay` 支持 `--game`、`--task`；Python 调用可向 `cli.replay.run` 或工作流工厂传入宿主注册表。报告版本为 2，包含观察契约与变化案例，识别/状态/变化断言分别计数。所有离线序列的输入回执都是模拟，模型审查没有被评估。
