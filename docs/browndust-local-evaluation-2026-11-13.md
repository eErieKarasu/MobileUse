# 2026-11-13 本地批量流程与真机记录

**今日两类免费抽取已通过恢复流程完成；从桌面一次连续运行的有机会真机验收未通过。** 服装、装备各实际免费抽取 2 次，付费钻石/免费钻石/抽卡券前后均为 `0 / 61627 / 186`，累计尝试与已核验均为 4，资源账本消耗全 0，没有待核验动作。最后的 `completed` 来自恢复运行，不能与此前停止的运行拼接为完整成功。

最终证据：`logs/y700-acceptance/2026-11-13/171605_recovery_local/acceptance.json`，生产运行 `logs/2026-11-13/browndust2/171608_autonomous_request_e04a8dc7/result.json`。机器汇总及各原件哈希在 `logs/y700-acceptance/2026-11-13/daily-recovery-summary.json`。

## 实际运行

用户重新连接 Y700 后共进行了下列独立尝试与恢复。每段均使用生产绑定及 `run_tasks`，模型调用 0，运行期间源码摘要未变。所有原始 result/actions、stopped/interrupted 和 pending 均保留，后续回执仅记录在恢复账本中。

| 记录 | 状态 | 秒数 | 本段新增免费抽取 |
| --- | --- | ---: | ---: |
| `160922_continuous_local` | interrupted | 106.994 | 0 |
| `161555_continuous_local` | interrupted | 240.023 | 0 |
| `162400_continuous_local` | stopped | 152.359 | 0 |
| `163132_continuous_local` | stopped | 220.484 | 0 |
| `163744_continuous_local` | interrupted | 49.604 | 0 |
| `164914_continuous_local` | stopped | 124.373 | 0 |
| `165913_continuous_local` | stopped | 133.588 | 2 |
| `170607_recovery_local` | stopped | 136.679 | 2 |
| `171026_recovery_local` | stopped | 83.912 | 0 |
| `171605_recovery_local` | completed | 33.388 | 0 |

第 7 次连续尝试实际完成服装 2 次并核验，切装备后因该帧完整金额未读出而停止。第一次恢复提交装备 2 次，但 `/1000` 结果锚未覆盖，保留原装备 pending；第二次恢复核验原装备结果，无新抽取，但终点 OCR 边框抖动使最终复拍失败。最后恢复仅切换一次分类，不新增抽取，分别在新 step1/2、step3/4 连续观察到两类入口区域为空，最终复拍与完整余额核验通过。

最后恢复 `resumed=true`、`coverage_complete=true`、`full_acceptance_passed=false`、`recovery_completed=true`。原服装 action-6 与装备 action-10 各仅一次提交；装备回执依据为 `local_workflow_recovered_receipt`。最后运行 `33.388` 秒，0 API，无 pending/transaction，方向设置已核验还原。此前服装/装备的原运行结果仍是 stopped，不能改成 completed。

## 实现与修复

- 视觉流程覆盖标题/加载、酒馆和竞技场回主页、登录活动、公告、预购宣传、进入抽抽乐、两类确认/动画/结果返回及终点核验。预购页仅在已知组合场景上执行返回，不点击宣传或“不再显示”。失效的叉号模板已移除。
- 按游戏适配要求临时准备竖屏，记录并还原原系统与窗口方向设置；通用传输、观察、图执行和持久化保持分层。
- 三项完整余额必须当前可读。小号付费零值用局部 OCR 补读；全图点号疑似千位分组必须同帧局部读出明确整数且数字位序一致，不能直接转换或借基线补数。任何数字冲突、低分、重复、超时或跨帧均拒绝；未知余额有界重新观察。
- 结果页支持当前已观测的 `/100` 与 `/1000` 计数，完整余额、白底/返回/进度及无抽取控件组合识别。卡数只作辅助，不能单独结算。
- 终点使用稳定标题容器，原始 OCR 框作为逐帧证据保留；分类、入口为空、无遮挡、完整余额与未结算动作条件均未放松。
- 原子写前保存、进程锁、分类提交与账本跨运行恢复；原资源 pending 只能用真实结果核验。仅完全无资源的失败导航可原状归档并显式取消普通导航 pending，含源/祖先日志哈希；验收入口强制 fresh，不能让恢复运行消耗机会后冒充连续通过。
- 2026-11-12 两笔历史 pending 已独立本地视觉重验，原始 stopped/pending 保留；它们不计入今日 4 次。

所有游戏图片仅在本机保存与 OCR/CV 回放，没有发送到远端模型。未读取 `.env` 或本地模型配置；验收/恢复入口不提供模型对象，阻止非本机网络。无手工代点，修复发生在各运行结束后。

## 离线验证

最终 `.venv/bin/python -m pytest -q`：**676 passed in 120.84s**。其中两个本机 HTTP 测试需本机回环端口权限；离线回归没有连接设备或真实模型。实际初帧/复拍与结果图仅做本地 OCR/CV 回放。`git diff --check` 通过。

## 后续验收

今日两类免费机会已用尽。需要下一次两类均有免费机会时，使用同一日志根目录，从桌面重新执行一次：

```bash
.venv/bin/python scripts/accept_browndust_free.py
```

设备需解锁、USB 授权、游戏已登录且无需更新。此目标仍未完成，不能用今日无机会空跑作为通过。恢复入口为 `--resume`，始终归类为 recovery，不算连续验收。当前改动保留在工作区，尚未提交 Git。

使用、状态与费用边界见 [本地每日免费抽取](browndust-local-batch.md)。
