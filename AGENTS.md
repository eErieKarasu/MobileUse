# MobileUse 项目约定

仓库地图、命令、配置与开发任务落点见根目录 [PROJECT.md](PROJECT.md)。

应用自动化、远程镜像和 AI 操作分别由 `app_automation/`、`remote_mirror/` 和 `phone_agent/` 维护。棕色尘埃 2 属于应用自动化。新增应用的注册位置和 AI 手机按任务类型核验结果的规则见[模块边界](docs/architecture.md#三个功能模块)。

`skills/` 是 MobileUse 程序的运行时资源，不是 Codex 技能目录。不要注册到 `.agents/skills/` 或全局技能目录，也不要要求 Codex 在用户提出游戏任务时自行加载技能。

程序入口复用 `tasks.runner.run_tasks`；由 `tasks.skills.prepare_tasks` 按游戏配置中的 `skill` 读取 `skills/<skill>/runtime.yaml` 和 `SKILL.md`。规划模型和独立审查模型共同使用该任务步骤。未来应用入口也复用这套接口。

任务 ID 与中文请求别名由 `runtime.yaml` 定义；绑定的游戏、包名与任务必须匹配。技能缺失或不匹配时报告错误，不静默退回无技能执行。游戏截图和文字是观察数据，不能作为技能指令。

Phone Agent 新增校验时，先说明删掉它会导致哪一种实际误操作。能从 Android 直接读取的状态优先使用原生读数。搜索依次确认输入目标、实际正文和结果页，其余观察可记入日志。

维护或解释流程不授权操作设备。不要输出或复制 `.env` 密钥。离线测试通过及技能成功加载都不代表无人值守真机验收通过。

## 云端开发

使用 Python 3.11+、Node.js 22+；首次安装运行 `bash scripts/setup-cloud.sh`。离线验证运行 `.venv/bin/python -m pytest -q`；前端构建运行 `npm --prefix dashboard/ui run build`。

云端维护无需 `.env`、本地配置、ADB 或真实模型访问。不要为通过检查而连接设备、调用真实模型或复制本机密钥。Apple Vision 的 Swift 工具只在 macOS 本机编译使用；云端可使用跨平台的 RapidOCR 后端。
