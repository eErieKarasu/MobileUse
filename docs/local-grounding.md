# 本地文字／完整控件定位与作用域不确定项

## 本轮实现

`ScreenObservation.uncertainty_items` 描述 scope（scene、element、region）和 aspect（identity、text、bounds、enabled、occluded、overlay、other）。模型只提供元素数组下标或声明坐标系中的区域；程序检查下标、转换区域、绑定元素 key。排序元素后仍按原数组下标关联，避免错绑到另一个元素。

旧 `uncertainties: list[str]` 保持为全局阻塞；不会靠解释旧句子将其归为无关项。新请求使用结构化对象。scene 或 overlay 不确定始终阻塞；元素／区域不确定按任务所依赖的全部事实判断，覆盖标题、计数、按钮状态和目标，而非只检查点击目标。无关元素的 identity 不确定会保留在观察里供审查，但不会单独阻塞这个任务的阶段推导。

邮件适配投影保留非目标元素和不确定项，仅重映射目标别名。共享目标复核检查相关不确定项；旁路变化分析新增 uncertainty_changed 事件，目标有未解不确定项时报告 unresolved。

## 通用本地证据接口

- `perception/text.py`：`TextBackend.recognize(screen, timeout)` 返回与当前帧绑定的文字、原像素框和原始 OCR score。内置 macOS Vision 后端；其他平台可以实现同一接口。当前默认语言为简体中文、繁体中文、英语，没有接入 Android 原生 OCR。
- `scripts/local_text_ocr.swift`：新的独立只读 worker，只从 stdin 接收 PNG，向 stdout 输出 JSON。没有游戏词表、路径解释、网络或设备输入 API。没有复用或扩大旧 `tools/read-label` 的监督导航例外。识别采用 [Apple Vision 文字识别接口](https://developer.apple.com/documentation/vision/vnrecognizetextrequest)。
- `perception/grounding.py`：`LocalGrounder` 合并 OCR 和显式标定的完整控件参考。`GroundedObservationProvider` 包装通用观察器，仍实现 `ObservationProvider`。局部识别受超时约束，缓存只复用相同像素，采集时间重新绑定。
- `ReferenceLocator` 复用已有多尺度图形检测器。参考目录是应用资源；通用代码里没有邮件页名、固定游戏坐标或背景忽略区域。多个匹配、截断或状态冲突均保留为不确定，不按最高分选一个。

OCR 只验证文字和文字框。按钮／图标必须有完整控件参考才能改变其完整边界，不能把一行文字的紧框扩成可点击按钮。参考只提供视觉证据，不能补齐模型未知的 enabled/occluded，也不能清除覆盖层。OCR 未确认文字时，保留模型候选并增加局部不确定项，不进行模糊替字、数字纠错或静默放行。

整屏 OCR 未匹配到候选文字时，可以在明确的候选区域裁剪放大再识别，结果通过声明的 crop/resize 变换映射回当前原图。依然按明确文本匹配，不把 5/100、0/100、O/100 视为相同文字。

## 资源、构建与绑定

macOS 上从项目根目录执行：

```bash
mkdir -p data/development/local-grounding/swift-cache
swiftc -O -module-cache-path data/development/local-grounding/swift-cache \
  scripts/local_text_ocr.swift -o tools/local-text-ocr
python scripts/build_local_references.py
```

需要本机 Swift SDK、Vision framework 和项目现有视觉依赖。worker 二进制沿用本地忽略规则，不自动下载或安装。在当前执行环境，沙箱内 Vision 初始化失败，沙箱外只读识别成功；这不是设备连接或截图权限。

三个首批控件参考在 `games/browndust2/resources/grounding/mail/`：邮件入口、启用领取按钮、禁用领取按钮。来源、指纹和完整标定区域记录在 provenance.json；构建器只读已有历史标定截图，不修改原模板页面阈值。它们目前只标定历史 1904×3040 布局和 1.0 scale，不能宣称适配了任意游戏、主题或分辨率。

实验绑定为 `skills/browndust2-mail-grounded/`：工作流 `browndust2-mail-facts-v1`、观察器 `local-grounded-facts-v1`。通过 `prepare_tasks`、受控注册表及 `run_tasks` 使用，仍检查游戏、包名、任务。注册只允许项目内显式资源，不接受截图／模型提供的可执行路径或 Python 导入。后端初始化不调用模型或 OCR。

默认 `games/browndust2/config.yaml` 未切换。本轮没有用新绑定访问设备，也没有进行无人值守验收。新后端不能替代独立整屏审查或 freshness；不同关键帧仍可能触发远端观察请求，尚未实现动态页面每步只调用一次模型。

## 离线评测命令

```bash
# 语义候选来自标注并带小幅边界偏差；OCR／图形检测是真实本地执行。
python main.py grounding-eval --fixture

# 原样重放上一轮保存的模型观察，图像指纹必须完全相符；不重问模型。
python main.py grounding-eval --from-report \
  data/replay-results/mail-facts/20261030_154452_070c03c3/report.json
```

命令在 .env、远端客户端和 ADB 初始化前分派。报告记录 semantic_source、model_requeried=false、本地耗时、每个元素的文字／控件复核状态。阶段判断未全部通过时退出 1，报告仍保存。标注候选模式不代表远端模型准确率；重放模式也不是新模型调用或当前设备观察。

本轮结果与限制见 [本地证据评测](local-grounding-evaluation-2026-10-30.md)。
