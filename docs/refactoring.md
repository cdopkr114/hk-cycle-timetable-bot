# HK Cycle Timetable Bot 架構與模組分工

本文件說明 **HK Cycle Timetable Bot** 現行的目錄佈局、模組邊界、依賴方向、型別檢查與資料庫遷移規則，供維護者與貢獻者參考。

## 目錄結構

應用程式原始碼統一置於 `src/`，根目錄僅保留專案文件、部署設定與工具腳本：

```text
.
├── src/          # 全部應用程式模組（Discord 介面、排課引擎、校曆解析、SQLite 持久化）
├── tests/        # 自動化單元測試與脫敏衛生檢查（tests/__init__.py 自動加入 src/ 路徑）
├── deploy/       # Linux systemd 使用者服務與計時器範本
├── examples/     # 虛構示例課表（4A 班）
├── docs/         # 架構與維護文件
├── bot_ctl.sh    # 本機 systemd 維運與備份腳本
└── Dockerfile / docker-compose.yml
```

主要執行入口如下：

- **Discord 機器人**：`python src/bot.py`（或 `./bot_ctl.sh start`）
- **獨立 SQLite 在線冷備**：`python src/db.py backup`（或 `./bot_ctl.sh backup`，只載入連線與備份所需程式碼）
- **選用全港校曆目錄掃描**：`python src/scan_hk_schools.py --workers 4`（或 `./bot_ctl.sh refresh-directory`）

## 核心模組依賴與入口

箭頭表示左側模組匯入右側模組（含函式內延遲匯入）；以下模組皆位於 `src/` 內：

```text
bot → bot_commands、interaction_router、ui_timetable_views
ui_setup → _ui_calendar_menu → _ui_calendar_forms
                             → _ui_calendar_library
                             → _ui_calibration
         → _ui_sharing → _ui_lesson_editor
                       → _ui_timetable_import
ui_setup_editors、ui_setup_library → ui_setup
設定視圖 → ui_setup_common → profile_guard → db
設定視圖 → timetable_service → class_sync_service → calendar_rules
課節編輯器 → lesson_service → profile_guard
校曆表單 → calendar_service → profile_guard
bot → reminder_dispatcher → notification_service → profile_guard
bot → background_tasks、bot_lifecycle
schedule_engine → calendar_discovery、calendar_refresh → calendar_feed
                → schedule_query → class_members → class_templates
                                 → schedule_payload → schedule_rules → school_days
                                                                     → calendar_events
class_sync_service → class_pack、class_members、class_templates
db → _db_schools、_db_profiles、_db_classes → _db_core
```

設計原則與邊界如下：

- **展示層與核心解耦**：`ui_embeds` 依卡片類型分派，維持 `build_timetable_embed(payload, config)` 介面，不直接存取資料庫；排課、校曆、解析與班別同步核心模組不依賴 `discord` 或任何 UI 模組。
- **設定面板依賴注入**：`ui_setup` 建立公開視圖時提供凍結的 `SetupDependencies` 實例，子視圖沿用同一組導覽目標、時鐘、PDF 解析器與校曆介面。業務程式碼從 `ui_setup` 引用完整視圖（原有 `ui_setup_editors` 與 `ui_setup_library` 匯入路徑仍保留）。`_ui_*` 為內部實作，不得單獨作為應用入口。
- **雙層持久化組合**：資料庫呼叫方繼續建構 `db.TimetableDB`。連線、建表、交易與在線冷備由 `SQLiteStore` 管理，學校、個人檔案與班別操作共享同一條連線；跨表的校曆採用、分享碼與刪檔邏輯保留在 `TimetableDB`。

## 邊界與回歸檢查

- `tests/test_module_dependencies.py` 會掃描 `src/` 內所有應用程式 Python 模組的匯入語句（包含回呼函式內的匯入），強制驗證零循環依賴、展示層不直連資料庫、核心服務不反向依賴介面，以及排課計算層不觸及網路或持久化。
- `tests/test_timetable_snapshots.py` 固定時鐘並以合成資料核對 29 份 `Embed.to_dict()` 快照輸出，涵蓋繁／簡／英三語、班別同步提示、壓縮課表、空課表與長度限制。
- `tests/test_setup_navigation.py` 驗證主頁返回、課表選單、語言切換與用戶上下文隔離。
- `tests/test_storage_composition.py` 在單一交易內同時寫入學校、用戶與班別並主動中斷，驗證所有寫入一併回滾且後續寫入正常。
- 本機與 CI 在 Python 3.11、3.12 上均以 `python -m unittest discover -s tests -t .` 執行完整回歸與脫敏檢查，獨立備份子程序由 `tests/test_service_scripts.py` 直接驗證。

## 設定視圖與業務服務邊界

- 使用既有公開建構函式即可取得預設依賴；測試可用 `dataclasses.replace(DEFAULT_SETUP, local_now=...)` 替換單一工作階段的時鐘並透過 `setup=` 傳入視圖。新增子視圖時須於 `ui_setup._SCREEN_TYPES` 登記對應的公開型別。
- 學校官網探測在資料庫交易外執行；`calendar_service` 在同一交易內複核表單版本並寫入校曆，同時負責共享校曆的私有副本、快照發布與採用（發布後無法採用時整體回滾）。
- `notification_service` 負責提醒版本、推送時段與回執規則：官網刷新失敗且無可用循環日時保留重試機會，明確無課日則跳過並記帳；Discord 的傳送、限流與取消處理留在機器人層。

## 課節編輯與校曆匯入

- 課節表單負責預填、輸入提示與顯示結果。`lesson_service.save_lesson` 在同一交易內讀取最新課表、檢查衝突並同步課節、原始範本與自動提醒。新增課節須檢查目標節次是否已被佔用；編輯時亦會核對原課節與選修分組，容許同日其他課節獨立修改；未變更內容的提交不會寫入個人覆蓋值。
- `calendar_parser.validate_calendar_json_with_weekday_crosscheck` 依序檢查學校與學年、模式與循環長度、日期區間、循環日、基準日及星期交叉聲明（順序決定用戶最先看到的錯誤）。假期與循環日的重疊按日期去重，區間包含起止兩天。
- `calendar_events` 負責依學生班別與年級解讀學校共享校曆活動，區分全校停課、年級限定停課／考試、暫停課後活動及派發成績表等情境，避免誤停其他年級的正常課堂。
- `ics_utils.parse_ics_events` 先依 `UID` 與 `RECURRENCE-ID` 選取修訂版本，再處理取消、單次改期與後續系列改期。重複事件以原時區展開，查找後續改期規則時以原始發生時間為準，套用規則後才按顯示視窗篩選；事件數量與文字長度上限對整份訂閱生效。
- 執行 `python -m unittest tests.test_lesson_updates tests.test_calendar_import_rules tests.test_ics_series_updates tests.test_school_events` 可針對上述流程做回歸檢查。

## 漸進式型別檢查

在開發虛擬環境執行 `python -m pip install -r requirements.txt -r requirements-dev.txt` 後，即可直接執行 `python -m mypy`。`mypy.ini` 已設定 `mypy_path = src` 並指定納入檢查的核心模組清單，CI 會分別以 Python 3.11 與 3.12 執行檢查；生產環境僅需安裝 `requirements.txt`。

`src/models.py` 描述資料庫解碼結果、課節、校曆事件與排課輸出，並以 `kind` 區分未設定、錯誤、整週、循環日與單日結果。型別宣告不改變執行期的字典結構，也不取代對外部輸入的驗證。執行 `python -m unittest tests.test_models` 可核對實際輸出鍵名與模型定義。

## 查詢、匯入與維運設計

- `bot_commands.SlashCommands` 負責五條斜槓指令的註冊與頻道限制，並複用同一次讀取的用戶檔案。課表卡片與公開預覽位於 `ui_timetable_views`，連線與資源註冊保留於 `src/bot.py`，程序訊號與優雅退出由 `bot_lifecycle` 處理。
- `timetable_parser` 維持統一匯入入口；PDF 與 JSON 解析分別位於 `timetable_pdf` 與 `timetable_json`，共用的儲存格、日期鍵、選修與鐘點規則由 `timetable_cells`、`timetable_keys`、`timetable_electives` 與 `timetable_bells` 維護。ICS 重複規則由 `ics_recurrence` 展開，修訂與取消由 `ics_utils` 處理。
- 課表資料中，缺少的日期鍵代表尚未匯入該日資料，空陣列代表已明確設為無課；刪除最後一節課時會保留該鍵，避免備份還原、班別同步或提醒誤將空課日當成漏導。
- `school_days.CalendarWindow` 在單次整週或下個上課日查詢內複用假期、補課與活動區間，每次查詢重新建立，確保不同用戶的校準互不干擾。
- 學校訂閱源抓取失敗後，自動刷新採指數退避（依序等待 60、120、240、480、900 秒，其後封頂 900 秒）；手動刷新受個人冷卻限制但可跳過自動等待，成功、換源或重啟後即清除等待狀態。每個資料庫實例最多快取 1,024 間學校。
- SQLite 初始化補齊欄位後會建立部分索引 `idx_due_reminders`（僅索引已開啟私訊提醒的記錄），跨午夜時分兩個時間區間查詢。日誌中的 `calendar_refresh` 與 `dm_batch` 僅記錄耗時、重試與發送統計，不含學校名稱、用戶 ID 或訂閱網址。
- 執行 `python -m unittest tests.test_module_dependencies tests.test_refresh_policy tests.test_school_days_window tests.test_reminder_index tests.test_bot_lifecycle` 可驗收模組依賴、斷網恢復、日期視窗、提醒索引與指令權限。

## 班別發布與部署包

- 全班發布在同一交易內讀取班別版本，依用戶編號每頁處理 16 名成員，以批次更新分別寫入完整課表與純校準變更；中途任何一頁失敗會整體回滾，包含已更新的成員資料與版本號。
- 相同選修組合的展開結果僅在單次發布內複用（最多快取 16 種組合），有個人課節微調的成員則略過快取，並完整保留成員身分、個人備註、校準來源、語言與私訊設定。
- `class_pack` 在交易外完成解析、校驗與匯出體積檢查，儲存前再核對管理權限與表單版本；匯出時先取得一致的班別與學校快照再釋放鎖並序列化 JSON，公開入口仍由 `class_sync_service` 提供。
- `calibration.parse_calibration` 負責個人與班別的停課日期、單雙周與循環日校驗。`domain_errors` 按錯誤碼選擇三語譯文；持久化互動面板使用帶版本與隨機後綴的元件識別碼恢復，舊訊息則回退至標題匹配，並於恢復前複核面板歸屬與可見範圍。

## 資料庫版本升級與驗收

`src/db.py` 內的 `_MIGRATIONS` 按版本號順序執行：未標記版本的資料庫由 0 開始，版本 1 建立相容基線，版本 2 將班別成員索引升級為「班別編號＋用戶編號」的複合索引。結構異動與 `PRAGMA user_version` 在同一交易提交，失敗即整體回滾；遇到高於程式支援範圍的版本號會停止開啟資料庫。日後新增遷移須嚴格保留既有項目順序。

執行以下命令可涵蓋查詢次數、交易競態、三語提示、重啟恢復、升級回滾與排課模組的間接依賴限制：

```bash
python -m unittest tests.test_class_integrity tests.test_audit_pack_integrity tests.test_calibration_contract tests.test_panel_routes tests.test_db_recovery tests.test_module_dependencies
```
