# MobileUse WebUI 设计系统

基础色、字号、间距和交互控件定义在 [design-system.css](src/shared/design-system.css)。工作区的标题栏、导航和响应式排布由 [style.css](src/workspace/style.css) 管理。页面样式通过 CSS 变量引用这两层约定。

## 前端目录

| 目录 | 职责 |
| --- | --- |
| [workspace](src/workspace) | 路由、侧栏，以及各页面与设备画面的组合 |
| [home](src/home)、[devices](src/devices) | 主页、活动列表、所选设备与连接状态 |
| [phone-agent](src/phone-agent) | AI 操作对话、执行步骤，以及只读画面上的点击指示 |
| [remote-mirror](src/remote-mirror) | 镜像会话、音视频播放、输入控制权与工具栏 |
| [automation](src/automation) | 应用任务目录与配置、启动、进度和历史截图 |
| [automation/apps](src/automation/apps) | 应用专属展示。棕色尘埃 2 的图标、任务文案和免费抽卡阶段位于 `browndust2/` |
| [shared](src/shared) | HTTP 读取、快照订阅和公共设计样式 |

任务可用性和启动参数以服务端绑定为准。新应用可以直接使用绑定中的名称、任务标题和通用进度视图。需要自定义展示时，在 `automation/apps/` 中按应用 ID 注册。

## 色彩与状态

| 用途 | 变量 | 基础色 |
| --- | --- | --- |
| 页面背景 | `--app-bg` | `#F2F2F5` |
| 卡片和工具栏 | `--surface` | `#FAFAFC` |
| 实时镜像帧、镜像占位和截图回看画布 | `--canvas` | `#1C1D23` |
| 标题和正文 | `--text` | `#202128` |
| 辅助图标和禁用状态 | `--text-muted` | `#85858F` |
| 卡片和控件边框 | `--border` | `#DCDCE4` |
| AI、选中项和焦点 | `--accent` | `#7868D9` |
| 已连接和成功 | `--success` | `#79B875` |
| 异常和失败 | `--danger` | `#C85C60` |

辅助说明使用 `--text-secondary`。状态文字使用对应的 `--accent-ink`、`--success-ink` 或 `--danger-ink`，搭配文字或图标说明状态。深色画布使用 `--on-canvas` 和 `--on-canvas-muted`。

## 尺寸

| 元素 | 规格 |
| --- | --- |
| 页面边距 | 桌面 24 px，窄屏 16 px |
| 卡片 | 间距 16 px，圆角 18 px，内边距桌面 20 px、窄屏 16 px |
| 常规按钮 | 高度至少 38 px，圆角 9 px，图标 20 px |
| 页面标题 | 桌面 28 px，窄屏 24 px |
| 模块标题、正文、辅助信息 | 18 px、14 px、12 px |

卡片以 1 px 边框区分层级。时间、耗时和百分比使用等宽数字，更新时保持对齐。窄屏将导航折入顶部菜单，设备画布和任务面板可按可用宽度上下排列。

远程镜像、实机画面和 AI 设备画面均按原比例居中显示完整设备屏幕。屏幕周围沿用面板底色，全屏时也使用同一底色。

主页的设备横幅、正在执行和最近活动纵向排列。设备横幅用浅色背景承托产品示意图，设备名称与参数以可选择的文字显示。任务卡用紫色标出当前队列位置，活动列表同时用文字与颜色标明结果。

AI 操作工作区左侧显示设备画面，右侧对话按轮次排列用户指令、执行步骤卡片和最终回复。每张卡片显示该轮状态和耗时。任务执行时，「停止执行」位于「对话记录」标题旁。任务结束后，「调整指令」位于用户消息旁。操作时间线用紫色旋转小圈标记当前动作，绿色对勾表示核验通过。灰色表示已发送或待核验，红色标记效果不符、拦截或失败。每个状态都提供读屏文字。搜索按实际回执展示输入与提交，单独显示结果页核验。核验异常时直接显示原因。每行显示单步耗时。点击缩略图按落点裁剪，结果页缩略图保留页面概览。桌面端悬停可预览完整画面，点击打开大图。展开「查看执行详情」时，详情与时间线共用操作顺序、标题、耗时和核验状态。成功项省略预期变化和重复的成功文案。操作回执和诊断记录可单独展开。

## 在组件中使用

工作区统一提供页面的 `h1`。模块从 `h2` 开始，卡片用 `.ui-card`，操作按钮用 `.ui-button`。主操作叠加 `.ui-primary`，画布上的实心与描边按钮分别叠加 `.ui-inverse` 和 `.ui-on-canvas`。

```tsx
<section className="ui-card task-setup" aria-labelledby="setup-title">
  <h2 id="setup-title">任务配置</h2>
  <button className="ui-button ui-primary" disabled={!ready} onClick={start}>
    开始执行
  </button>
</section>
```

独立的输入框和选择器使用 `.ui-field`，深色设备表单叠加 `.ui-field-on-canvas`。组件样式负责布局与业务特有状态。调整全局尺度时修改语义变量，例如用 `--card-gap` 控制面板间距，用 `--control-height` 保持控件对齐。
