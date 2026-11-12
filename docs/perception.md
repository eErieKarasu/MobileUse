# 本地目标检测

2026-10-30：新增与应用无关的观察/元素/证据接口、模板观察适配器及旁路变化分析。模板检测的底层结果保留兼容，工作流统一消费 `ScreenObservation`。接口与第二个应用的合成回放见 [通用运行时](generic-runtime.md)。

基础能力是本地 OpenCV 多尺度模板匹配：输入 PNG 或 `Screenshot`，返回候选框；不调用大模型。它适用于已有外观样本的固定 UI，并不是已经训练好的通用目标检测模型。需要模板与截图外观相近；动画、遮挡、主题、旋转或未覆盖的缩放可能造成漏检或误检。

## 安装和使用

在项目根目录安装可选依赖：

```bash
.venv/bin/python -m pip install -r requirements-vision.txt
```

`requirements-vision.lock.txt` 记录本次验证的精确版本；核心依赖仍使用原有 requirements 文件。未安装检测依赖时，原有任务和截图能力可用，执行检测会报出安装提示。

已包含来自历史邮件截图的“全部领取”模板：

```bash
.venv/bin/python main.py detect \
  --image logs/2026-09-09/browndust2_supervised/191840_mail_reward_0fca1862/step_002.png \
  --manifest games/browndust2/resources/detectors/mail-claim-all/detector.yaml
```

历史日志属于本地数据，不保证其他 checkout 存在。可将 `--image` 替换为自己的 PNG。此示例模板对应 1904×3040 竖屏的按钮外观；检测到它不表示按钮可用、免费或当前允许点击。

从已有截图裁剪新模板：

```bash
.venv/bin/python main.py template \
  --image /absolute/path/screenshot.png \
  --box 100 200 300 260 \
  --label mail_entry \
  --output-dir games/my-game/resources/detectors/mail-entry
```

坐标必须根据原始截图选择，右/下边界不包含在框内；模板目录必须是新目录，防止覆盖已有资产。模板尽量覆盖完整稳定的 UI 控件。不要把按钮文字检测框直接当作完整按钮的安全校验区域。

`detect` 和 `template` 均在加载设备配置、`.env` 之前执行，不连接 ADB。`detect` 没有目标也会成功返回空列表，`truncated=true` 表示候选达到上限，结果不完整。结果不包含执行许可。

## 模板配置

`detector.yaml` 可使用 YAML 或 JSON 格式。多个模板可共享 label 表示同一类目标，id 必须唯一：

```yaml
version: 1
backend: template
nms_iou: 0.3
max_detections: 30
templates:
  - id: mail
    label: mail_entry
    image: mail.png
    threshold: 0.95
    scales: [0.9, 1.0, 1.1]
    roi: {left: 0, top: 0, right: 500, bottom: 600}
```

模板图必须位于 manifest 目录内，PNG 至少 4×4，有实际视觉细节。透明 PNG 按 RGB 处理，不支持透明掩膜。ROI 是原始截图像素的搜索区域，可省略以搜索全图。ROI 超出图片时报告错误，模板尺寸超过搜索区域时跳过该尺度。更小的 ROI 通常减少搜索工作量，但它必须覆盖当前分辨率下的实际目标位置。

匹配使用 `1 - TM_SQDIFF_NORMED`，score 是相似度而非识别正确概率。实现依据 [OpenCV 模板匹配公式](https://docs.opencv.org/4.0.0/df/dfb/group__imgproc__object.html)。同 label 的重叠框通过 IoU 合并，不同 label 保留各自结果，调用方需要处理歧义。每个模板尺度的搜索和最终返回数量都有上限。

## 程序调用

```python
from pathlib import Path
from perception.screenshot import Screenshot
from perception.template import TemplateDetector

detector = TemplateDetector(Path("games/browndust2/resources/detectors/mail-claim-all/detector.yaml"))
screen = Screenshot.from_png(Path("screenshot.png").read_bytes())
result = detector.detect(screen)
for target in result.detections:
    print(target.label, target.bounds, target.score)
```

实例可复用，不必每帧重新读取模板。未来采集器可将 `runtime.screenshot()` 返回值直接交给同一接口。`Detector` 协议是后续模型后端的入口；本版只提供模板后端，未实现训练、自动标注和自主采集调度。

所有输出框使用 `original_pixel_xyxy_exclusive`。现有动作 `TargetBounds` 采用包含式右/下边界，未来接入时需将 right/bottom 减 1 并重新走动作校验。`bounds.center` 只是几何中心，不保证该位置可点击。

## 数据与验证

每次检测在 `data/observations/<uuid>/` 创建独立目录：原始 `screenshot.png`、`predictions.json`、编号标注图 `annotated.png` 和 `record.json`。预览编号对应 JSON 的目标顺序，中文名称保存在 JSON 中。候选 ID 绑定截图、检测器配置与模板像素指纹；模板或画面发生变化时不会复用旧候选身份。

记录的 `annotation_status=unreviewed` 和 `ground_truth=null` 明确区分检测建议与人工真值。未来训练需要审核标注、数据集划分和独立评估后再导出，当前结果不能直接作为可靠训练标签。运行数据被 Git 忽略，已标定的游戏模板放在对应游戏的 `resources/detectors/`。

```bash
.venv/bin/python -m pytest tests/test_detection.py -q
.venv/bin/python -m pytest -q
```

测试覆盖多目标、ROI 坐标还原、多尺度、重复框合并、遮挡/缺失、指纹、错误配置、截断与纯离线命令。合成样本通过不代表真实游戏检测准确率；历史截图回放也不代表无人值守真机验收。

检测命令本身不会点击。2026-10-29 新增的可选普通邮件流程已通过 `run_tasks(..., local_workflow=True)` 使用模板候选、页面布局和动作后置条件；默认远端规划模式保持不变。详见 [邮件流程与回放](mail-workflow.md)。单纯添加检测不会消除现有 freshness 的动态背景拦截，新流程尚未真机验收。

## 目录职责

```text
main.py                 保持原 CLI 入口
cli/vision.py           检测与模板命令
perception/             截图值对象、检测协议、模板检测、数据输出
mobile/                 ADB、设备操作；screenshot.py 保留旧导入兼容
games/<game>/resources/ 游戏专用模板、页面清单与控件参考
data/observations/      本地截图与未审核检测建议
tasks/                  原有 run_tasks 与任务技能绑定
skills/                 原有 MobileUse 运行时资源
docs/                   功能说明
tests/                  离线验证
```
