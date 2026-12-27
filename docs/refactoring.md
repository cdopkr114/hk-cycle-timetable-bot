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

## 拆分后的入口

```text
bot → ui_setup → _ui_calendar_menu → _ui_calendar_forms
                                   → _ui_calendar_library
                                   → _ui_calibration
               → _ui_sharing → _ui_lesson_editor
                             → _ui_timetable_import
ui_setup_editors、ui_setup_library → ui_setup
设置视图 → ui_setup_common → profile_guard → db
设置视图 → timetable_service → class_sync_service → calendar_rules
校历表单 → calendar_service → profile_guard
提醒设置、bot → notification_service → profile_guard
schedule_engine → class_sync_service
                → calendar_rules
db → _db_schools、_db_profiles、_db_classes → _db_core
```

这张图只列出主要导入。`ui_setup` 在创建公开视图时提供冻结的 `SetupDependencies` 实例，子视图沿用同一组导航目标、时钟、PDF 解析器和校历接口。业务代码从 `ui_setup` 引用完整视图，原来的编辑器和校历库导入路径仍可用。`_ui_*` 文件是内部实现，不能单独用作应用入口。

数据库调用方继续构造 `db.TimetableDB`。连接、建表、事务及备份由 `SQLiteStore` 管理，学校、档案、班别操作共享同一个连接。跨表的校历采用、分享码与删档保留在 `TimetableDB`。独立备份继续使用 `bot_ctl.sh backup`，脚本调用 `db.py backup` 后仅加载连接与备份所需的代码。

## 回归检查

- `tests/test_module_dependencies.py` 遍历项目根目录 Python 模块的导入语句，含回调内的导入。它检查循环依赖、展示层直接访问数据库以及核心服务反向依赖界面的情况。
- `tests/test_setup_navigation.py` 检查主页返回、课表菜单、语言和用户上下文。
- `tests/test_storage_composition.py` 在一次事务中写入学校、用户和班别，主动中断，确认所有写入一起回滚且下一次写入正常。
- 使用 `python -m unittest discover -s tests` 在 Python 3.11、3.12 分别验收。覆盖率属于主进程语句覆盖率，独立备份子进程由运维脚本测试直接验证。

## 设置与服务边界

- 使用原有公开构造函数即可获得默认依赖。测试可用 `dataclasses.replace(DEFAULT_SETUP, local_now=...)` 替换单个会话的时钟，再通过 `setup=` 传给视图。新增子视图时在 `ui_setup._SCREEN_TYPES` 中登记对应的公开类型。
- 官网探测在数据库事务外完成。`calendar_service` 在同一事务中复核表单版本并保存校历，负责共享校历的私有副本、快照发布与采用。发布后无法采用时会回滚。
- `notification_service` 负责提醒版本、推送时段和回执规则。官网刷新失败且没有可用循环日时保留重试机会，明确空课日跳过并记账。Discord 的发送、限流和取消处理留在 Bot 中。

## 渐进式类型检查

在开发虚拟环境中安装 `python -m pip install -r requirements.txt -r requirements-dev.txt`，然后运行 `python -m mypy`。CI 会按 Python 版本分别运行检查。生产环境继续只安装 `requirements.txt`。

`models.py` 描述数据库解码结果、课节、校历事件和排课输出。通过 `kind` 区分未配置、错误、整周、循环日和单日结果。类型声明不改变运行时的字典，也不替代外部输入校验。

首次纳入检查的模块列在 `mypy.ini`。检查器读取其余模块的接口，暂不报告那些文件内部的诊断。新增检查范围时应先解决对应模块的类型问题。运行 `tests/test_models.py` 对应的单元测试可以核对实际输出键与模型声明。
