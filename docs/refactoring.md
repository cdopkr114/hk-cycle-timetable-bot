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
bot → bot_commands、interaction_router、ui_timetable_views
ui_setup → _ui_calendar_menu → _ui_calendar_forms
                             → _ui_calendar_library
                             → _ui_calibration
         → _ui_sharing → _ui_lesson_editor
                       → _ui_timetable_import
ui_setup_editors、ui_setup_library → ui_setup
设置视图 → ui_setup_common → profile_guard → db
设置视图 → timetable_service → class_sync_service → calendar_rules
课节编辑器 → lesson_service → profile_guard
校历表单 → calendar_service → profile_guard
bot → reminder_dispatcher → notification_service → profile_guard
bot → background_tasks、bot_lifecycle
schedule_engine → calendar_discovery、calendar_refresh → calendar_feed
                → schedule_query → class_members → class_templates
                                 → schedule_payload → schedule_rules → school_days
class_sync_service → class_pack、class_members、class_templates
db → _db_schools、_db_profiles、_db_classes → _db_core
```

这张图只列出主要导入。`ui_setup` 在创建公开视图时提供冻结的 `SetupDependencies` 实例，子视图沿用同一组导航目标、时钟、PDF 解析器和校历接口。业务代码从 `ui_setup` 引用完整视图，原来的编辑器和校历库导入路径仍可用。`_ui_*` 文件是内部实现，不能单独用作应用入口。

数据库调用方继续构造 `db.TimetableDB`。连接、建表、事务及备份由 `SQLiteStore` 管理，学校、档案、班别操作共享同一个连接。跨表的校历采用、分享码与删档保留在 `TimetableDB`。独立备份继续使用 `bot_ctl.sh backup`，脚本调用 `db.py backup` 后仅加载连接与备份所需的代码。

## 回归检查

- `tests/test_module_dependencies.py` 遍历 `src/` 下的应用 Python 模块导入语句，含回调内的导入。它检查循环依赖、展示层直接访问数据库以及核心服务反向依赖界面的情况。
- `tests/test_setup_navigation.py` 检查主页返回、课表菜单、语言和用户上下文。
- `tests/test_storage_composition.py` 在一次事务中写入学校、用户和班别，主动中断，确认所有写入一起回滚且下一次写入正常。
- 使用 `python -m unittest discover -s tests -t .` 在 Python 3.11、3.12 分别验收。覆盖率属于主进程语句覆盖率，独立备份子进程由运维脚本测试直接验证。

## 设置与服务边界

- 使用原有公开构造函数即可获得默认依赖。测试可用 `dataclasses.replace(DEFAULT_SETUP, local_now=...)` 替换单个会话的时钟，再通过 `setup=` 传给视图。新增子视图时在 `ui_setup._SCREEN_TYPES` 中登记对应的公开类型。
- 官网探测在数据库事务外完成。`calendar_service` 在同一事务中复核表单版本并保存校历，负责共享校历的私有副本、快照发布与采用。发布后无法采用时会回滚。
- `notification_service` 负责提醒版本、推送时段和回执规则。官网刷新失败且没有可用循环日时保留重试机会，明确空课日跳过并记账。Discord 的发送、限流和取消处理留在 Bot 中。

## 课节编辑与校历导入

- 课节表单负责预填、输入提示和显示结果。`lesson_service.save_lesson` 在同一个事务内读取最新课表、检查冲突并同步课节、原始模板与自动提醒。新增时要检查目标节次是否已被占用。编辑时还要核对原课节及选科分组，允许同一天的其他课节独立修改。确认未更改的表单时不会写入个人覆盖值。
- `calendar_parser.validate_calendar_json_with_weekday_crosscheck` 依次检查学校和学年、模式和长度、日期区间、循环日、基准日、星期声明。顺序影响用户最先看到的错误。假期与循环日的重叠按日期去重，区间包含起止两天。
- `ics_utils.parse_ics_events` 先按 UID 和 RECURRENCE-ID 选取修订版本，再处理取消、单次修改和后续改期。重复事件使用原时区展开。查找后续改期规则时以原始发生时间为准，应用规则后才按显示窗口筛选。事件数量与文本长度上限对整份订阅生效。
- 运行 `python -m unittest tests.test_lesson_updates tests.test_calendar_import_rules tests.test_ics_series_updates` 可检查上述流程。完整回归还包括选科继承、跨设备修改、夏令时和校历导入测试。

## 渐进式类型检查

在开发虚拟环境中安装 `python -m pip install -r requirements.txt -r requirements-dev.txt`，然后运行 `python -m mypy`。CI 会按 Python 版本分别运行检查。生产环境继续只安装 `requirements.txt`。

`models.py` 描述数据库解码结果、课节、校历事件和排课输出。通过 `kind` 区分未配置、错误、整周、循环日和单日结果。类型声明不改变运行时的字典，也不替代外部输入校验。

纳入检查的模块列在 `mypy.ini`。检查器读取其余模块的接口，暂不报告那些文件内部的诊断。新增检查范围时应先解决对应模块的类型问题。运行 `tests/test_models.py` 对应的单元测试可以核对实际输出键与模型声明。

## 查询、导入和运行维护

- `bot_commands.SlashCommands` 负责五条指令的注册和频道限制，复用同一次读取的用户档案。课表卡片和公开预览在 `ui_timetable_views`，连接和资源注册保留在 `bot.py`。进程信号和退出由 `bot_lifecycle` 处理。
- `timetable_parser` 保留原导入入口。PDF 和 JSON 解析分别位于 `timetable_pdf` 和 `timetable_json`，共用的单元格、日期键、选科和钟点表规则由同名前缀的 `cells`、`keys`、`electives`、`bells` 模块维护。ICS 的重复事件规则由 `ics_recurrence` 展开，修订和取消仍在 `ics_utils` 处理。
- 课表中缺失的日期键表示尚无该日资料，空列表表示已明确设为空课。删除最后一节课时保留该键，避免备份恢复、班别同步或提醒把空课误判成漏导。旧资料缺少的键保持原状。
- `school_days.CalendarWindow` 在一次整周或下个上课日查询内复用假期、补课和活动区间。每次查询重新创建，避免不同用户的校准互相影响。星期、循环日和单双周查询共用课节与提示生成逻辑。
- 学校订阅源失败后，自动刷新依次等待 60、120、240、480、900 秒，随后每次最多等待 900 秒。手动刷新仍受个人冷却限制，可以跳过自动等待。成功、换源或重启后清除等待状态。每个数据库实例最多记录 1,024 所学校，旧缓存保留上次同步时间。
- SQLite 初始化时会在旧表补齐字段后创建 `idx_due_reminders`，只索引启用提醒的记录。跨午夜按两个时间区间查找。日志中的 `calendar_refresh` 和 `dm_batch` 分别记录刷新和提醒批次的耗时、重试或发送统计，不含学校、用户或订阅地址。
- 运行 `python -m unittest tests.test_module_dependencies tests.test_refresh_policy tests.test_school_days_window tests.test_reminder_index tests.test_bot_lifecycle` 检查模块依赖、断网恢复、日期计算、提醒查询及命令权限。

## 班级发布与导入

- 全班发布从同一事务读取班级版本，按用户编号每页处理 16 名成员。每页用批量更新分别写入完整课表和纯校准变更。中途任一页失败会回滚整次发布，包括已写的成员资料和版本号。
- 相同选科结果只在一次发布内复用，最多缓存 16 种组合。个人课节修改绕过缓存。成员身份标记、私人备注、校准来源、语言和私信设置分别保留。
- `class_pack` 在事务外解析、校验和检查导出体积。保存时再检查管理权限与表单版本。导出先取得一致的班级和学校资料，再释放锁并生成 JSON。公开入口仍由 `class_sync_service` 提供。
- `calibration.parse_calibration` 负责个人与班级的停课日期、单双周和循环日校验。班级表单可只填停课日期，也可通过原确认流程清除校准。个人表单保留单独的清除按钮。
- `domain_errors` 按错误码选择译文。已知校历抓取错误保存原因码，旧缓存仍能显示原有提示。新面板使用带版本和随机后缀的组件标识恢复，旧消息回退到原来的标题匹配。恢复前仍检查面板归属和回复可见范围。

## 数据库升级与验收

`db.py` 中的 `_MIGRATIONS` 按顺序执行。未标记版本的数据库从 0 开始，版本 1 建立兼容基线，版本 2 将班级索引改为班级编号和用户编号的复合索引。结构修改和 `PRAGMA user_version` 一起提交，失败一起回滚。遇到超出支持范围的版本会停止打开数据库。以后追加迁移时保留既有条目的顺序。

`python -m unittest tests.test_class_integrity tests.test_audit_pack_integrity tests.test_calibration_contract tests.test_panel_routes tests.test_db_recovery tests.test_module_dependencies` 覆盖查询次数、事务竞态、三语提示、重启恢复、升级回滚和排课模块的间接依赖限制。性能测试使用固定输入，并将查询次数与耗时分开统计。
