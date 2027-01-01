# 📅 HK Cycle Timetable Bot

**聽日 Day 幾？要唔要帶 PE 衫？** 在 Discord 輸入 `/timetable`，就能查看下一個上課天的循環日、每節時間、課室和要帶的物品。

[**➕ 加到我的 Discord**](https://discord.com/oauth2/authorize?client_id=1579055736342716499&integration_type=1&scope=applications.commands) · [加入班別伺服器](https://discord.com/oauth2/authorize?client_id=1579055736342716499&integration_type=0&scope=bot%20applications.commands) · [English](README.en.md) · [自行部署](#自行部署)

[![CI](https://github.com/cdopkr114/hk-cycle-timetable-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/cdopkr114/hk-cycle-timetable-bot/actions/workflows/ci.yml)
[![Python 3.11 / 3.12](https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB?logo=python&logoColor=white)](.github/workflows/ci.yml)
[![MIT](https://img.shields.io/badge/License-MIT-22C55E.svg)](LICENSE)

HKTT 為香港中小學而設。班代表可以一次更新全班課表，同學各自選科、設定提醒。在 `/setup` 可切換繁體中文、簡體中文和英文。

[使用邀請碼](#收到同學的邀請) · [發布全班課表](#發布全班課表) · [匯入自己的課表](#校曆與匯入) · [私隱與刪除](#私隱與刪除)

## 在 Discord 試用

自己用就選「加到我的 Discord」，毋須把機器人加入班群。上方兩個安裝連結均連到維護者營運的公益實例，資料存放在該主機。使用前可先查閱[私隱政策](PRIVACY.md)和[使用條款](TERMS.md)。

1. 私訊機器人，輸入 `/timetable`。首次使用可按「一鍵載入虛構示例體驗」，毋須上傳檔案。
2. 在課表卡片按「查日期」，輸入 `Day 3`，看看[示例 4A 班](examples/timetable.example.json)上午有甚麼課。

> **📚 4A · Day 3 · 上午節錄**<br>
> `P1 08:30–09:15`　🔤 英文 · R301<br>
> `P2 09:30–10:15`　👕 體育 · GYM<br>
> `P3 10:20–11:05`　👕 體育 · GYM
>
> 💡 今天有體育課，記得帶體育服、運動鞋和水壺！

再查 `Day 1`，會看到第一節化學改在 **R302** 上課。

想知道明天是否放假？在 `/timetable` 的「選項」選「明天」。留空會跳過假期，找出下一個上課天。也可一次查看未來七天。

## 收到同學的邀請

**六位短碼**請在發碼的機器人使用。收到 **HKTT NETWORK** 邀請時，可在已連接來源的機器人開啟 `/setup` →「跨服邀請」→「輸入邀請」，貼上包含 `@網域` 的整段邀請。核對來源、學校及班別後才確認。

| 代碼 | 使用方法 |
| --- | --- |
| `CLS-…` | **跟隨班別更新**　到 `/class` →「加入班別同步」貼上代碼或整段班別邀請，核對班別後加入。 |
| `HK-…` | **複製一份課表**　到 `/setup` →「輸分享碼」。找不到按鈕時先按「分享更多」。日後的修改不會同步。 |
| `CAL-…` | **只採用校曆**　到 `/setup` →「校曆設定」→「校曆庫」→「搜尋校曆庫」，核對學年後採用快照。科目和課室要另行匯入。 |

### 發布全班課表

1. 班代表先[設定校曆和課表](#校曆與匯入)，再用 `/class` →「發布託管班別」。
2. 核對預覽並確認發布，按「複製邀請」傳給同班同學。
3. 日後改好課表，回到 `/class` 按「推送課表更新」。同學會保留個人選修和提醒，退出同步後也會保留現有課表。

只想分享一份副本，可用 `/setup` →「分享更多」→「生分享碼」。只想傳送安裝連結，輸入 `/share` 即可。

同學各用不同機器人時，在 `/setup` 或 `/class` 選「跨服邀請」。發佈前請先檢查附件，確認後把邀請私下傳給同學。跨服課表及校曆副本有效七天，班別則定期同步。此功能預設關閉，需由營運者[設定中轉站或直連節點](docs/network.md)。

## 校曆與匯入

**校曆決定哪一天是 Day 3，課表決定 Day 3 上甚麼課。** 在 `/setup` 依次設定兩者。

試過示例？先按「管理校曆」→「更換校曆」。已有課表時，「課表匯入」會顯示為「更新課表」。

1. **設定校曆。** 按「校曆設定」。學校有公開校曆可選「官網/.ics」。如找不到循環日，選「離線循環」，填入循環天數和一個已知的上課日，例如 `6` 天、`2026-09-01 Day 1`。也支援「小學固定週」（星期一至五）和「單雙周」（Week A/B）。
2. **匯入課表。** 按「課表匯入」→「上傳 PDF/JSON」。PDF 須有可選取的文字，上限 **2 MiB、3 頁**。掃描圖片或複雜表格可先整理成 JSON 再上傳，上限 **512 KiB**。
3. **核對課節。** 如有選修組別，先確認選科，再查一個有連堂的日子。課室有誤可在「更新課表」→「微調單節」修正。午飯後時間有誤可在「編輯鐘點」核對常規及壓縮時間表。

如學校按年級停課，請填寫可辨識的班別（如 `4A` 或 `中四甲`），否則會沿用全校安排。

### 每晚提醒與停課安排

- **收取明天的課表**　匯入後在 `/setup` 按「每晚私訊」。有選修組別的同學先按「個人提醒」。可選香港時間 20:00 至 22:30 之間的整點或半點，開啟後可按「立即試發一次私訊」。只在常規上課日前一晚推送。
- **颱風或黑雨後**　按學校通告用 `/calibrate` 校準復課日的 Day 或 Week A/B。固定星期制可標記停課日期，星期次序維持不變。班代表可用 `/class` →「全班停課校準」。考試及復課安排以學校通告為準。

### 私隱與刪除

- 上傳前請遮去姓名、學號及聯絡資料，校曆只用公開網址。機器人在主機解析 PDF，毋須 AI 金鑰。若自行使用外部轉換工具，對方會收到你提供的內容。
- 在群組查課表，預設只有自己看得到。按「公開預覽」並確認後，頻道只會收到日期或循環日、節次和時間。課表分享碼則可包含教師和課室資料，請只傳給預期的同學。
- `/setup` →「分享更多」可選「匯出備份」或「刪除資料」。刪除會移除現用資料庫中的個人檔案。舊備份會保留至輪替，已發出的訊息及他人取得的副本仍可存在。詳見[資料保留說明](PRIVACY.md)。

## 自行部署

使用 **Python 3.11 或 3.12**，或選用 **Docker Compose**。每個資料庫只運行一個機器人程序。

### 準備 Discord 應用程式

1. 在 [Discord Developer Portal](https://discord.com/developers/applications) 建立應用程式，從 **Bot** 頁面取得 Token。毋須開啟特權 Intents 或授予 Administrator。
2. 按 [Discord 安裝指南](https://docs.discord.com/developers/quick-start/getting-started) 設定 **Installation**。User Install 選 `applications.commands`，Guild Install 選 `bot` 和 `applications.commands`。保留自己的安裝連結，稍後測試會用到。
3. HKTT 透過 [Gateway 接收指令](https://docs.discord.com/developers/interactions/receiving-and-responding)，請將 **Interactions Endpoint URL** 留空。

```bash
git clone https://github.com/cdopkr114/hk-cycle-timetable-bot.git
cd hk-cycle-timetable-bot
umask 077
[ -e .env ] || cp .env.example .env
chmod 600 .env
```

用編輯器在 `.env` 填寫 `DISCORD_BOT_TOKEN`。將 `DEV_GUILD_ID` 留空即可註冊全域指令。切勿提交 `.env`。

### Python

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python src/bot.py
```

Linux 如用 systemd 使用者服務，安裝依賴後可執行 `./bot_ctl.sh check` 和 `./bot_ctl.sh start`。如已在前景運行，請先停止該程序。

### Docker Compose

```bash
docker compose up -d --build
docker compose logs --tail 30 hk-timetable-bot
```

預設 SQLite 資料庫為 `data/timetable.db`。Compose 將 `timetable_data` 卷掛載到 `/app/data`。用 `docker compose down` 停止服務時請保留資料卷。

### 驗證部署

看到 `HK Cycle Timetable Bot online` 後，用**自己應用程式的安裝連結**加入機器人，私訊測試 `/setup` 和 `/timetable`。本頁頂部的連結會安裝公益實例。

<details>
<summary>營運設定、備份與學校目錄</summary>

- **政策連結**　`/setup` 預設連到本專案的[私隱政策](PRIVACY.md)和[使用條款](TERMS.md)。開放予他人使用前，請按實際做法撰寫文件，把公開 HTTPS 網址填入 `PRIVACY_POLICY_URL` 和 `TERMS_OF_SERVICE_URL`。另須在 Discord Developer Portal 設定這兩個網址。
- **備份**　機器人會定期備份 SQLite，預設保留最近 **7 份**。手動備份可用 `./bot_ctl.sh backup`，容器內則用 `docker compose exec hk-timetable-bot python src/db.py backup`。請妥善保管資料庫、備份、匯出檔及日誌。
- **學校目錄（選用）**　新實例的目錄為空。執行 `./bot_ctl.sh refresh-directory` 會讀取香港特別行政區政府教育局經 `data.gov.hk` 發布的 `SCH_LOC_EDB.json` 及學校公開網站。使用 systemd 時，`./bot_ctl.sh install-timers` 會同時啟用每日備份和每週目錄更新。
- 本專案與教育局或任何學校均無隸屬關係。網管可[申請修正校曆或退出收錄](https://github.com/cdopkr114/hk-cycle-timetable-bot/issues/new?template=school_calendar_request.yml)，營運者可在 `.env` 設定 `OPT_OUT_HOSTS`。

</details>

## 開發與測試

按 [Python](#python) 一節的步驟建立虛擬環境並安裝依賴後，在專案根目錄執行測試。測試毋須 Discord Token，也毋須啟動機器人。

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
```

[貢獻指南](CONTRIBUTING.md) · [架構與模組分工](docs/refactoring.md) · [更新日誌](CHANGELOG.md) · [私下回報安全問題](SECURITY.md) · [行為準則](CODE_OF_CONDUCT.md) · [MIT 授權](LICENSE)
