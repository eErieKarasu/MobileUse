# BrownDust2 普通邮件领取

目标：在已连接、已登录的 Android 设备上，打开普通邮箱，领取明确免费的邮件奖励，并用领取结果和空邮箱画面验证完成。

这是 **Codex 逐步看图监督** 的流程。脚本负责 MobileRuntime、参数与目标区域校验、单次输入和日志；Codex 负责理解最新整屏画面、判断目标含义以及验证完成。脚本不会自己识别购买按钮，也不调用豆包。不要把脚本返回成功解释成游戏奖励已经到账。

用户要求领取邮件即授权相应的打开菜单、免费领取和关闭奖励展示，不要逐次重复请求确认。仅创建/修改本技能、询问流程、只读检查或用户明确限制输入时，不执行点击。技能本身不授予额外操作权限。

## 环境与入口

- 本技能随 MobileUse 项目保存在 `skills/browndust2-mail-reward/`；脚本默认从自身位置向上定位包含 `main.py` 和 `mobile/device.py` 的项目根目录。
- Python：该项目的 `.venv/bin/python`。脚本通过项目已有模块操作 ADB，不另装 APK。
- 游戏包名：`com.neowizgames.game.browndust2`。
- ADB 路径和序列号读取项目 `config.local.yaml`，没有时读取 `config.yaml`；不要把旧设备序列号写死在技能里。
- 整个项目迁移后自动使用新根目录；需要覆盖时用 `--project` 指定路径。项目缺失、设备未授权/断开、锁屏或游戏不在前台时，报告具体缺项并停止依赖该状态的输入。不要用 `--launch` 自动启动其他应用。
- 不读取、打印或复制 `.env` 内容。本监督流程不需要 API 密钥；保持用户原来的模型配置。

使用本技能目录里的 [scripts/mail_step.py](../scripts/mail_step.py)。在 MobileUse 项目根目录执行以下命令；无需全局安装技能：

```bash
GAME_PROJECT="$PWD"
MAIL_SKILL="$GAME_PROJECT/skills/browndust2-mail-reward"
"$GAME_PROJECT/.venv/bin/python" "$MAIL_SKILL/scripts/mail_step.py" --project "$GAME_PROJECT" observe
```

它返回 `run`、`screenshot` 和原始图片宽高。**用 `view_image` 打开返回的截图后才能决定动作。** 不用 `capture_screen_context`，也不依赖电脑桌面当前前台应用。

## 每次输入都遵循同一循环

1. 读取并视觉检查本轮最新截图的**整个画面**：确认仍是预期游戏页面、没有购买/抽卡/删除等风险确认框；定位完整目标按钮及文字/图标。
2. 从截图实际尺寸确定原始像素坐标，填写一个点击点和完整按钮边界框。坐标原点左上，边界框格式为 `left top right bottom`，点击点必须在框内。
3. 用最新截图路径作为 `--reference`，执行一个 `tap`。例如下面的数值必须由当前画面填写，不能照抄历史坐标：

```text
<project-python> <skill>/scripts/mail_step.py --project <project> tap
  --run <returned-run> --reference <latest-viewed-screenshot>
  --intent <navigate-mail|claim-all|dismiss-rewards>
  --x <pixel-x> --y <pixel-y> --bounds <left> <top> <right> <bottom>
  --note <当前可见目标及操作安全依据>
```

4. 脚本会再次确认游戏前台、截取当前画面，并比较**完整按钮加周边**与参考图。目标移动、文字变化、遮挡、方向变化、参考过期或已经使用过，会停止且不发送输入。不要抬高阈值、缩小边界框只保留空白像素、修改截图或重复旧命令以求通过。
5. 输入成功后脚本自动保存新截图；再次用 `view_image` 看图，决定下一步。**不要把多个点击放进一条命令、固定延时脚本或盲目循环。**

需要重新观察时：

```bash
"$GAME_PROJECT/.venv/bin/python" "$MAIL_SKILL/scripts/mail_step.py" --project "$GAME_PROJECT" observe --run "$MAIL_RUN"
```

`MAIL_RUN`、`MAIL_FRAME` 等变量必须来自本轮脚本返回值。每个参考图最多用于一次输入；超时/断线可能意味着输入已送达，先查看新画面确认结果，不能重放旧点击。脚本最多允许本轮 12 次输入，并受项目步骤/时间限制；达到限制后先复核状态，不自动开新会话绕过限制。

### 坐标注意事项

图片工具可能把原始 PNG 缩小显示。若根据显示图估计坐标，先按 `原始宽/显示宽`、`原始高/显示高` 分别换算；保持点击点和边界框同一坐标系。输入脚本一律用**原始像素**，不能把 0～1000 归一化坐标直接传入。

之前真机分辨率是 `1904×3040`，但每次以新截图为准。豆包曾输出错误的纵坐标，且曾把归一化坐标当作像素；高置信度字段和合法 JSON 都不能替代看图核对。此技能不要自动调用 `main.py run browndust2` 代替监督流程。

## 页面判断与完成证据

按上级 [SKILL.md](../SKILL.md) 中的通用步骤判断页面。

最后用最新已查看的截图登记结果：

```text
<project-python> <skill>/scripts/mail_step.py --project <project> finish
  --run <returned-run> --reference <latest-viewed-screenshot>
  --outcome <claimed|already-empty>
  --evidence <当前可见的领取结果和邮箱状态>
```

`finish` 只记录 Codex 的视觉验证结论，不自行识别图像。最终回复简要说明是否领取、邮箱状态，以及这是监督操作。链接 `result.json` 或领取结果截图即可，不必展示所有过程图片。

## 这次成功记录的用途

2026-09-09 的监督操作共 3 次输入：打开普通邮箱 → 全部领取 → 关闭奖励展示。5 封邮件汇总成 4 种奖励，最终显示 `0/100`。日志在项目的 `logs/2026-09-09/browndust2_supervised/191840_mail_reward_0fca1862/`；仅在排查界面或复盘时读取。**历史奖励数量、按钮位置和空邮箱状态不是本次运行的事实。**

本次技能运行会另建 `logs/日期/browndust2_skill/运行目录/`，保存新截图、JSONL、会话元数据和最终结果。不要覆盖历史记录。背景动画会导致整屏差异很大，因此监督流程必须以最新整屏视觉判断配合目标区域稳定性检查；目标区域稳定本身不证明整屏安全。
