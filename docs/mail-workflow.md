# 普通邮件：本地页面识别、状态流程与回放

2026-11-04 已迁移到通用固定流程。当前标定范围为历史 Y700 的 **1904×3040 竖屏**截图，验证范围为离线回放与测试。

## 运行方式

在项目根目录运行。页面识别使用现有可选视觉依赖：

```bash
.venv/bin/python -m pip install -r requirements-vision.txt
.venv/bin/python main.py replay
```

`replay` 在设备和模型初始化之前运行。全部样本、状态序列与变化检查符合标注时返回 0，出现识别差异时返回 1 并保留逐帧报告，数据或配置不合法时返回 2。

原始游戏截图和报告保存在被 Git 忽略的目录：

- `data/replays/browndust2-mail/dataset.json` 和 `screens/`：标注、来源、文件 SHA-256 与实际截图。
- `data/replay-results/<run>/report.json`：逐帧预测、目标 IoU、逐步候选动作、动作效果和汇总。
- `data/development/2026-10-29/baseline.json`：开发前源文件及锁定依赖的 SHA-256 指纹。

如果已有历史日志但尚未建立数据集，可运行：

```bash
.venv/bin/python scripts/build_mail_replay.py
```

构建器拒绝覆盖现有数据集。已有识别资产时，先在临时目录重建并逐文件核对，再输出新数据集，不改写现有资产。可用 `--output-dir` 指向新目录；模板要重建时使用新的 `--assets-dir`。历史日志没有随 checkout 分发，缺失时明确报错，不以合成图冒充真实截图。

查看绑定仍不接触设备：

```bash
.venv/bin/python main.py run browndust2 --task '邮箱物品领取' --show-skill
```

CLI 的 `--local-workflow` 或应用的 `run_tasks(..., local_workflow=True)` 选择固定流程。注册表使用 `workflow.id`、`workflow.perception.id` 和 `workflow.perception.resource` 验证并构造绑定。缺失、不匹配、资源在项目外或缺少可选依赖会报错。模板模式的普通导航和空邮箱完成可用本地证据核验，执行「全部领取」前需要独立审查；模型和凭据在首次需要时加载。语义事实模式的观察和审查仍需模型。

## 页面和完整目标

`perception/pages.py` 是模板标定后端，通过 `TemplatePageObserver` 转成通用 `ScreenObservation` 和 `VisualElement`；工作流不直接依赖模板检测器。匹配分数是模板相似度，不是安全概率。当前算法：

1. 只接受标定尺寸和方向。
2. 在明确 ROI 内匹配多个稳定锚点；拒绝缺失、歧义或候选截断。
3. 对整屏缩略布局做额外检查，以拒绝锚点外明显的新覆盖物。
4. 从本轮锚点位置及标注偏移恢复完整控件/证据区域，再从 exclusive xyxy 转成执行器的 inclusive 边界。

`games/browndust2/resources/detectors/mail-ui/` 包含 10 个锚点模板、4 个布局缩略图、配置和来源指纹。识别目标包括普通邮箱标题、选中页签、可用/禁用领取按钮、空邮箱文字和计数、奖励标题和返回提示。当前没有通用 OCR、任意分辨率缩放、餐厅导航或任意奖励列表的可靠泛化；不支持的情况进入 `unknown`。

默认邮箱观察器 `browndust2-mail-pages-v1` 另行核对动画大厅中的信封和多处菜单、普通邮箱的邮件行，以及奖励栏中的物品卡片。主页信封可以没有红点。对动态大厅入口、「全部领取」和按物品卡片识别的奖励展示，任务会请求独立整屏审查。输入前再核对前台、页面和完整目标。遇到未知页面时停止。

## 状态与动作效果

`app_automation/apps/browndust2/mail.py` 定义 `GraphWorkflow` 节点并向运行时提供动作提案。`tasks/mail.py` 提供导入兼容。执行和识别的边界见 [架构说明](architecture.md#固定流程与模型恢复)。

| 当前状态/事件 | 候选行为或结果 |
| --- | --- |
| 已知主页 | 打开普通邮箱 |
| 普通邮箱可领取 | 最多尝试一次全部领取 |
| 本轮领取后观察到奖励展示 | 关闭展示，继续观察 |
| 观察奖励并关闭后确认空邮箱 | `claimed` |
| 初始或导航后已为空邮箱 | `already_empty`，不能称本轮领取 |
| 领取后直接变空、没有奖励展示证据 | 停止，不确认领取完成 |
| 起始就是奖励页、无法证明来自本轮邮件 | 停止，不关闭未知来源奖励 |
| 输入后仍为原页面 | 最多两轮 `wait`，随后停止，不重复领取输入 |
| 未知页面或不允许的页面转移 | 停止 |

运行时在输入前记录请求。设备返回后用新观察核验期望的后继页面。输入超时或结果未知时，日志记录未知状态，流程停止等待核对。

运行日志包含工作流观察、节点、动作、效果和识别器指纹。需要审查时模型收到技能正文、当前页面证据和候选动作。模板模式的完成由最新画面的空邮箱条件验证，若本轮曾领取还须经过奖励展示。

`tap` 和 `finish` 的完整目标边界由动作 Schema、`SafetyPolicy` 和固定节点的当前帧检查共同验证。

## 回放证据的范围

当前有 7 张真实历史画面：4 张用于模板/布局标定，3 张是同账号、同布局的相邻帧。另有 14 个明确标记的合成异常。它们不构成独立测试集或真实游戏成功率。

10 条状态序列覆盖成功领取、原本为空、主页进入空邮箱、动作无效果、延迟奖励、奖励来源不明、缺少奖励展示、未知弹窗和错误页面转移。序列使用模拟输入回执，不调用模型审查；报告明确写出 `guard_evaluated=false`、`input_acknowledgements_simulated=true` 和 `unattended_device_verified=false`。

## MaaFramework 对比实验

`scripts/evaluate_mail_backend.py` 用同一份标注、ROI、阈值和布局检查比较两个识别后端。每个后端必须单独运行，避免 macOS 下两个 OpenCV 原生库同进程加载冲突。

```bash
.venv/bin/python scripts/evaluate_mail_backend.py --backend opencv \
  --output data/replay-results/backend-opencv-new.json

# 需在隔离运行目录提供 MaaFramework 5.14.3、StrEnum 0.4.15 和原生库；不安装到核心环境。
.venv/bin/python scripts/evaluate_mail_backend.py --backend maa \
  --runtime-dir /private/tmp/mobileuse-maafw-eval/runtime \
  --output data/replay-results/backend-maa-new.json
```

实验只绑定 Maa 资源并调用 `post_recognition`，不创建 Controller，不发现设备，不运行动作/任务流水线。该适配器固定版本，仅支持当前单尺度 ROI 资源，尚未作为真机执行后端开放。Maa 的 `method=10001` 才是与当前 OpenCV 实现一致的 `1 - TM_SQDIFF_NORMED`；`method=1` 的评分方向相反，不能照搬阈值。代码和测试检查高分方向及 exclusive 坐标转换。

依据：[Maa 5.14.3 识别协议](https://github.com/MaaXYZ/MaaFramework/blob/v5.14.3/docs/en_us/3.1-PipelineProtocol.md)、[Python Tasker 识别接口](https://github.com/MaaXYZ/MaaFramework/blob/v5.14.3/source/binding/Python/maa/tasker.py)。
