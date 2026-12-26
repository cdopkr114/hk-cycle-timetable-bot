# HKTT 重构基线

在 `148db0c` 上，Python 3.12 离线发现并通过 468 项 unittest。coverage.py 7.18.0 在主进程统计仓库内除 tests 以外的 Python 语句，共 12,011 条，覆盖 83.77%。其中 `ui_embeds.py` 覆盖 83.64%。此口径不统计分支覆盖率和子进程。

## 拆分前的依赖

箭头表示左侧模块导入右侧模块，包含函数内部的延迟导入。

```text
bot → ui_setup ⇄ ui_setup_common
              ⇄ ui_setup_editors
              ⇄ ui_setup_library
ui_embeds → schedule_engine ⇄ class_sync_service
          → hk_holidays
          → i18n
```

三个设置模块回引主面板，编辑器还回引课表菜单。排课入口按需同步班别，班别同步服务借用排课模块的校准和日期格式化函数。

## 目标与验证

- 展示层按卡片类型分派，保持 `build_timetable_embed(payload, config)` 接口，不直接依赖数据库。
- 设置界面通过业务服务写入。让导航由上层组合，共用规则由下层模块提供，避免子模块反向导入入口。
- 先解除反向依赖，再按业务边界拆分设置界面和持久化逻辑。每步保留原有测试及断言。
- `tests/test_timetable_snapshots.py` 固定时钟，用合成数据检查 29 份原版 `Embed.to_dict()` 输出，覆盖三语、同步提示、压缩课表、空课表和长度限制。测试只读快照，遇到差异先检查具体字段。
