# 大厅邮件入口模板

四张模板来自 1904 × 3040 竖屏中的信封、好友、任务和背包。任务使用清单图标，九月和十一月的大厅均显示此图标。校准帧为 `logs/2026-11-28/browndust2/145530_start_game_496bb02b/step_011.png`，SHA-256 为 `07310f5c81e3456765eff10afe87cd5253c707097ee200612b3e323529895997`。

`mail_lobby.py` 记录各模板的原图裁剪起点。模板保留 RGB 三个通道都至少为 220 的像素。匹配时用笔画上的亮色占比减去距笔画 2 至 3 像素处的亮色占比，兼顾外框与内部空隙。紧贴笔画的抗锯齿像素和更远的动画背景不参与评分。四处控件都要达到 0.96。信封裁剪区域位于通知红点下方，点击前还需整屏审查和复拍。

回归用的 `tests/fixtures/browndust2-mail/lobby-menu-crops.png` 只保留另一张大厅截图中的四处控件及周围 12 像素。原图为 `logs/2026-11-27/browndust2/171315_start_game_b5bcb1b5/step_011.png`，SHA-256 为 `f04780a01b4e719aee64b3b17d6f6287df637fbd6919657273b1a3db67104e8b`。

`tests/fixtures/browndust2-mail/bright-lobby-menu-crops.png` 来自浅色大厅中邮箱任务停止时的原图 `logs/2026-12-01/browndust2/163910_mail_reward_834333d3/step_001.png`，原文件 SHA-256 为 `21ba77a50fce598aa52b838978f5d18637479360c6ad4a78b818151de8225d37`。该样本在原坐标保留四处控件及邻近的铃铛，其他区域填黑。铃铛用于检验误把相邻图标当作信封的情况。
