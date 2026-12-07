# 通用视觉事实与邮件语义适配

2026-10-30 后续已加入作用域不确定项、只读 OCR 和完整控件定位；本文件保留首版语义后端说明，当前扩展与限制见 [本地证据接口](local-grounding.md)。旧无范围 uncertainties 仍作为全局阻塞处理。

## 边界

`perception/vision_observer.py` 实现 `ObservationProvider`。模型只返回 description、覆盖层状态、可见元素的 role/name/text/完整边界/enabled/occluded，以及 uncertainties。没有任务 ID、页面枚举、目标别名、动作、完成状态或安全许可。截图文字始终是数据。

程序生成元素 key、截图指纹、采集时间、证据来源和坐标变换。原像素和 normalized_1000 都明确采用 xyxy 右下不包含边界，超界拒绝，不钳位。元素 key 是关联线索，不能证明跨帧身份。结构化输出的所有字段必填；不确定状态用 null，符合 [OpenAI Structured Outputs 的 Schema 约束](https://developers.openai.com/api/docs/guides/structured-outputs#supported-schemas)。兼容网关的实际支持以调用结果为准。

`app_automation/apps/browndust2/mail_facts.py` 是游戏适配层：

- 信封入口及无覆盖层 → 可尝试打开邮箱。
- 普通邮箱标题、非零计数、启用的全部领取按钮 → 有邮件。
- REWARD 与明确返回提示、覆盖层存在 → 已识别的奖励展示；仍需本轮领取的状态链。
- 普通邮箱标题、无邮件提示、0/100、禁用领取按钮 → 空邮箱。

缺失、重复目标、遮挡不明、启用状态不明、未解释的不确定项、其他对话框均停止。奖励展示的 overlay_state 保持 present；适配器明确处理这个预期状态，没有将其改成“无弹窗”。`description` 和模型自报的 scene_id 不参与判断。原有领取一次、必须观察奖励、关闭后确认空邮箱的状态机继续复用。

## 调用与局部复核

客户端延迟到首次观察才创建，加载技能与验证注册不读取密钥、不连接服务。调用次数、单次超时和观察器总时长均有预算，失败也计入次数；不自动重试，不回退为无技能规划。Agent 向后端传入任务剩余时间，日志将观察请求和原规划/审查请求分别统计。

缓存以原始像素指纹和尺寸为键。完全相同的画面可复用事实，但采集时间和证据由程序重新绑定。`cached_observation` 是不发请求的探查接口，缓存未命中返回 unknown。`recheck_target` 在原分辨率比较完整目标，输出像素差异和是否需要新关键帧，**不输出动作许可，也不把旧语义搬到变化后的画面**。

目前运行时对每张不同的画面重新请求语义事实；review/final 画面若不同，仍可能各消耗一次请求。本轮没有宣称实现动态背景下每步只调用一次模型。局部复核和缓存接口已经可用，后续需要本地 OCR/图标证据或合并审查观察，才能在保留整屏检查的同时减少这些调用。不能仅用目标未变或变化分析的运动区域跳过观察。

## 绑定与默认行为

默认游戏配置继续绑定模板流程。实验资源位于 `skills/browndust2-mail-facts/`，通过同一个 `prepare_tasks`、注册表及 `run_tasks` 执行；游戏、包名和任务仍严格匹配。它是 MobileUse 运行时资源，不是 Codex 技能。

`default_registry(settings.model)` 注入可信模型配置，`vision-facts-v1` 只接受预算参数，不接受任意 Python 导入或外部资源地址。事实适配工作流 ID 为 `browndust2-mail-facts-v1`。这套绑定能被加载不代表真机验收通过；本轮没有启用它操作设备。

## 可复现离线评测

```bash
python scripts/build_mail_fact_dataset.py
python main.py semantic-eval --fixture
```

构建器只读历史日志，目标目录必须是新目录。11 张图按录制会话分组：1 张 development、3 张 session_holdout、7 张 regression。同会话或相同像素不得跨分组。既有两个动画失败帧属于 regression，没有改称新测试集。现有数据只有一个完整邮件领取会话，不能报告跨会话邮件流程泛化成功。

标注只覆盖任务关键事实，不能计算所有 UI 元素的完整 precision/recall。报告分别给出关键事实命中、覆盖层判断、任务阶段、错误的可操作阶段、目标边界 IoU、调用量与延迟。重复文字按标注位置区分；动作边界门槛保持 IoU≥0.95。这个严格门槛用于筛查，不意味着人工框每条边都精确到一个像素。

`--fixture` 使用标注构造事实响应，完全不加载 .env，不连接模型或 ADB。它验证契约和适配器，不能当作模型准确率。真实模型评测必须显式使用 `--live-model`，并将所选样本数控制在调用预算内，例如：

```bash
python main.py semantic-eval --live-model \
  --sample home_temporal --sample mail_temporal \
  --sample reward_temporal --sample mail_empty \
  --sample restaurant --sample other_menu \
  --max-calls 6 --max-seconds 240 --max-completion-tokens 4000
```

这会把所选历史 PNG 发给项目配置的服务。命令不创建 ADB，不输入。模型回复和报告只用于观察评测；独立动作审查、输入确认和无人值守运行均未验收。密钥仅由进程读取，不写入报告。

需要诊断服务耗时时，可显式用 `--request-seconds 90` 同时覆盖本次客户端与观察器单次预算；不改配置文件。首轮实际结果与限制见 [实测记录](semantic-perception-evaluation-2026-10-30.md)。同批模板对照可用 `scripts/compare_mail_fact_baseline.py --semantic-report <report.json> --output <new-file.json>` 生成，它本身不调用模型。
