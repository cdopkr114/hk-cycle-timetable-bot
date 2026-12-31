# 📅 HK Cycle Timetable Bot

香港中小學的 Discord 課表機器人。輸入 `/timetable` 即可查看下一個上課天是 Day 幾、每節上課時間和課室。班代表可以更新全班課表，同學各自保留選修、提醒和個人校準。

[![CI](https://github.com/cdopkr114/hk-cycle-timetable-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/cdopkr114/hk-cycle-timetable-bot/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![discord.py](https://img.shields.io/badge/discord.py-2.7%2B-5865F2?logo=discord&logoColor=white)](https://github.com/Rapptz/discord.py)
[![SQLite](https://img.shields.io/badge/Storage-SQLite-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-22C55E.svg)](LICENSE)

[**➕ 加入 Discord（個人直裝）**](https://discord.com/oauth2/authorize?client_id=1579055736342716499&integration_type=1&scope=applications.commands) · [加入伺服器](https://discord.com/oauth2/authorize?client_id=1579055736342716499&integration_type=0&scope=bot%20applications.commands) · [English](README.en.md) · [自行部署](#自行部署) · [私隱與刪除](PRIVACY.md) · [安全回報](SECURITY.md) · [參與貢獻](CONTRIBUTING.md)

## 在 Discord 試用

- **直接使用公益實例（免自架）**：[**個人直裝（私訊及任意頻道自用，推薦）**](https://discord.com/oauth2/authorize?client_id=1579055736342716499&integration_type=1&scope=applications.commands) ｜ [**加入班別／學校伺服器**](https://discord.com/oauth2/authorize?client_id=1579055736342716499&integration_type=0&scope=bot%20applications.commands)
- 以上連結連向專案維護者營運的公益實例，資料由該主機管理（詳見[私隱與刪除](PRIVACY.md)）；如需獨立保管資料，亦可按下方教學[自行部署](#自行部署)。每台機器人的資料分開儲存，邀請碼要在發碼的機器人使用。

1. **試看示例**　新用戶可在私訊輸入 `/setup`，選「課表匯入」→「體驗示例」，再輸入 `/timetable`。示例使用[虛構的 4A 班課表](examples/timetable.example.json)。
2. **使用自己的課表**　有邀請碼可直接按「輸分享碼」貼上整段邀請。自行設定時，先選「校曆設定」，再用「課表匯入」或「更新課表」上傳 PDF 或 JSON。匯入後核對連堂、選修和午飯後的鐘點。
3. **查閱上課天**　`/timetable` 預設顯示下一個上課天，也可查今天、明天、未來七天、指定日期或 `Day 5`。想分享至頻道時，先按「公開預覽」檢查內容，再確認發布。

| 想做的事 | 使用方法 |
| --- | --- |
| 複製同學的課表 | 在 `/setup` 按「輸分享碼」（或在「分享更多」內）輸入 `HK-…`。這是一次性複製，原課表往後的修改不會同步。 |
| 全班一起更新 | 班代表先在 `/setup` 設定校曆和課表，再以 `/class` 發布。同學用 `CLS-…` 加入，退出後保留自己的課表。 |
| 共用學校校曆 | 在校曆庫按學校或學年搜尋，亦可採用 `CAL-…` 校曆快照。 |
| 停課後調整循環日 | 按學校最新通告，在 `/calibrate` 設定實際 Day 或 Week A/B。 |
| 每晚收取明天的課表 | 在 `/setup` 開啟私訊提醒，設定香港時間 20:00–22:30。有課才會提醒。 |
| 只分享機器人 | 使用 `/share` 取得安裝連結。 |

## 校曆與匯入

- 支援固定星期一至五、離線循環日、固定單雙周、學校公開 `.ics` 及校曆快照。新部署的學校目錄需要另行建立。使用年級限定的校曆時，請填寫可辨識的班別，例如 `4A` 或 `中四甲`。未能識別年級時沿用全校設定。
- 支援繁體中文、简体中文和 English。課表可設定常規及壓縮鐘點、單節課室和每日提醒。考試、臨時停課與復課安排以學校通告為準。
- PDF 上限為 **2 MiB、3 頁**。機器人在主機解析可選取文字的表格。掃描圖片或複雜排版可改用 JSON。使用外部轉換工具前，請遮去姓名、學號及聯絡資料。機器人本身無需 AI 金鑰。

## 自行部署

需要 Python 3.11 或 3.12，或使用 Docker Compose。按 [Discord 官方指南](https://docs.discord.com/developers/quick-start/getting-started) 建立應用程式並取得 Bot Token。在 Installation 設定中，個人安裝選 `applications.commands`，伺服器安裝選 `bot` 和 `applications.commands`。可關閉所有特權 Intents，毋須授予 Administrator。請將 Interactions Endpoint URL 留空，讓機器人透過 Gateway 接收指令。

```bash
git clone https://github.com/cdopkr114/hk-cycle-timetable-bot.git
cd hk-cycle-timetable-bot
umask 077
[ -e .env ] || cp .env.example .env
chmod 600 .env
```

用編輯器在 `.env` 填寫 `DISCORD_BOT_TOKEN`。一般部署將 `DEV_GUILD_ID` 留空。

`/setup` 首頁預設連到本項目的[私隱政策](PRIVACY.md)和[使用條款](TERMS.md)。如自行營運，請按實際資料處理方式撰寫文件，把兩個公開 HTTPS 網址填入 `PRIVACY_POLICY_URL` 和 `TERMS_OF_SERVICE_URL`，並另行在 [Discord Developer Portal](https://discord.com/developers/applications) 設定。修改 `.env` 只會更新機器人內的連結。

下列方式選一種運行，每個資料庫只啟動一個機器人程序。

### Python

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python src/bot.py
```

看到 `HK Cycle Timetable Bot online` 後，用 Discord 的安裝連結加入機器人，私訊測試 `/setup`。Linux 如使用 systemd 使用者服務，完成安裝依賴後可用 `./bot_ctl.sh check` 和 `./bot_ctl.sh start` 代替前景程序。先停止已在前景運行的同一機器人。

### Docker Compose

```bash
docker compose up -d --build
docker compose logs --tail 30 hk-timetable-bot
```

預設資料庫為 `data/timetable.db`。容器把 `/app/data` 存在 `timetable_data` 卷，請保留這個掛載。使用 `docker compose down` 停止服務時，保留資料卷。

### 備份、目錄與私隱

- 機器人運行期間會定期備份 SQLite，預設保留最近 **7 份**。手動備份可用 `./bot_ctl.sh backup`，容器內則用 `docker compose exec hk-timetable-bot python src/db.py backup`。請保護資料庫、備份、匯出檔及日誌。
- **選用**　`./bot_ctl.sh refresh-directory` 會連線讀取教育局資料和學校公開網站。使用 systemd 時，`./bot_ctl.sh install-timers` 會同時啟用每日備份和每週目錄更新。只需私人課表或離線校曆時可略過。
- 在 `/setup` →「分享更多」可匯出個人課表或刪除檔案。刪除會移除現用資料庫中的個人資料，舊備份會保留至輪替，已分享的副本仍可存在。詳見[私隱政策](PRIVACY.md)。
- 選用目錄工具採用香港特別行政區政府教育局經 `data.gov.hk` 發布的 `SCH_LOC_EDB.json`。本項目與教育局或任何學校均無隸屬關係。網管可用 School Calendar / Opt-Out 表格提出退出要求，營運者可在 `.env` 設定 `OPT_OUT_HOSTS`。

## 開發與測試

安裝依賴後即可在專案根目錄執行測試，毋須提供 Discord Token。

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
```

[架構與模組分工](docs/refactoring.md) · [貢獻指南](CONTRIBUTING.md) · [更新日誌](CHANGELOG.md) · [使用條款](TERMS.md) · [行為準則](CODE_OF_CONDUCT.md) · [MIT 授權](LICENSE)
