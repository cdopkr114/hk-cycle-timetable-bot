<div align="center">

# 📅 HK Cycle Timetable Bot

### 香港中小學 B2C2B 循環課表資訊同步系統（免電腦 · 20 秒手機上手 · 繁／簡／英三語）

*A B2C2B, zero-PC, trilingual (繁體 / 简体 / English), multi-school timetable synchronization platform for Hong Kong Primary & Secondary schools — managers configure once, students sync automatically while keeping personal electives. Discord is the current delivery adapter over a decoupled Python + SQLite core.*

[![CI](https://github.com/cdopkr114/hk-cycle-timetable-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/cdopkr114/hk-cycle-timetable-bot/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![discord.py](https://img.shields.io/badge/discord.py-2.7%2B-5865F2?logo=discord&logoColor=white)](https://github.com/Rapptz/discord.py)
[![SQLite](https://img.shields.io/badge/Storage-SQLite-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-22C55E.svg)](LICENSE)

[**English README**](README.en.md) · [**📱 20 秒手機上手**](#-普通同學-3-步上手免電腦免寫程式) · [**🧩 系統架構**](#-系統架構概覽) · [**🛠️ 開發者自部署**](#️-開發者自部署指南) · [**🔒 隱私與條款**](PRIVACY.md) · [**🤝 參與貢獻**](CONTRIBUTING.md)

</div>

---

## 💡 為什麼做這個項目？

香港大部分中學都採用 **循環周（Cycle Day，如 Day 1–6 / Day 1–7 / Day 1–8）**，而不是歐美固定的星期一至五課表。每次遇到公眾假期、颱風或黑雨停課、校慶活動、考試周或**壓縮時間表（Compressed Timetable）**，同學都要自己翻校曆對日期、算明天到底是什麼 Day、幾點放學、哪一節要跑班、要不要帶體育服。

市面上現有的課表 Discord Bot 幾乎全部只支援固定星期制，因此我開發了這個**專為香港中小學而設、全程用手機就能完成設定、零外部付費 AI 依賴的開源課表機器人**。

---

## ✨ 核心特色

- **🌐 多學制校曆引擎（小學固定週 / 離線循環周 / 固定單雙周 / 官網 `.ics` / 校級校曆庫）＋ 繁／簡／英三語**：
  - **🏫 香港小學固定週（星期一至五）**：專為小學及固定星期制學校設計，免設基準日、遇到公眾假期絕不順延後續星期，內建小學常識（`GS`）、小學人文（`PH`）、小學科學（`PS`）、導修（`HW`）、早讀（`MR`）等 120+ 科目代碼與圖標，PDF 上傳亦原生支援 `Mon–Fri` / `週一至週五` 表頭；
  - **🌐 繁體中文 / 简体中文 / English 全鏈路三語切換**：除 `/setup` 一鍵切換介面語言（設定精靈、課表卡片、即時上課倒數、120+ 科目名稱、帶物小提醒與 AI Prompt）外，更內建 Discord 原生 `app_commands.Translator`，斜槓指令描述、參數名與下拉選項會隨用戶 Discord 客戶端語言自動顯示繁／簡／英；
  - **🏫 全港 300+ 校官方校曆目錄 ＋ 官網 `.ics` 自動探測（含嚴格防 SSRF 護盾＋12 秒限時預算）**：附帶教育局公開資料掃描器（`scan_hk_schools.py`），原生收錄全港三類官方校曆來源（完整循環日 `.ics`、活動／假期 `.ics`、官網動態網頁校曆），同學在「🏫 校曆庫」搜尋校名即可一鍵綁定；亦可直接貼上官網網址或 `.ics` 自動辨識 `Day 1–14`、`1-I~VI`、`Day A–H` 並每 6 小時靜默快取；
  - **離線循環周主引擎**：搭配內建 2025–2028 香港法定公眾假期離線精準推算全年，並可在「✏️ 假期與考試」隨時編輯學校假期、考試周與壓縮時間表日；
  - **固定單雙周（Week A / Week B）**：原生支援固定星期一至五配單雙周切換，遇到期中公眾假期不會誤把後續星期日錯位；
  - **校級不可變校曆快照庫（防投毒＋星期交叉校驗）**：按 `學校名稱 / 網域 + 學年` 一鍵搜尋套用同校同學建好的校曆（`CAL-XXXXXX`）；一鍵複製純文字校曆 Prompt 交給任意免費 AI 轉成單行 JSON 貼回建檔，系統自動執行「日期＋星期交叉指紋校驗」擋掉讀表串列幻覺，真正做到全站 **零外部付費 AI API 成本**。
- **🔔 每晚智能私訊推送次日課表**：可在 `/setup` 一鍵開關並調整每晚 HKT 推播時間（`20:00–22:30`），僅在明天有課時提醒（週末與假期前一晚自動靜音），支援重啟去重、45 分鐘彈性時間窗與即時試發測試！
- **🌀 颱風／黑雨後一鍵手動校準 Day**：八號風球或黑雨停課後，點一下 **`/calibrate`** 設定「自某日起實際為 Day X（或單雙周 Week A/B）」，亦支援一鍵恢復跟隨官網。
- **📄 課表匯入雙軌制 ＋ 自訂鐘點時間表（零 AI 伺服器成本，相容全港任何格式）**：
  - **軌道 A（彈窗直傳 PDF／本地 `pdfplumber` 解析）**：敲 `/setup` → `📄 課表匯入` → `📄 上傳 PDF` 直接在 Discord 彈窗選取班別課表 PDF（亦支援 `.json`），自動清洗粘連時間、支援 `Day 1–14`／`第一日`／`Day I–VIII`／`Day A–H`／`週一至週五`、橫向轉置課表（Day 在左欄）與無框線文字表回退，抓出學校真實每節時間、過濾小息午膳、保留雙老師／雙課室分班與**單節特例課室覆蓋**；
  - **軌道 B（一鍵複製純 Prompt → 免費 AI 轉單行 JSON）**：面對 eClass、aSc、WebSAMS、自製 Excel 或手機拍的課表照片，一鍵複製純文字 Prompt 丟給任何免費 AI 轉成單行緊湊 JSON 再貼回匯入（在機器人私訊 DM 使用 `/setup` 切 App 也不會消失），伺服器 **零 AI 費用**卻能 100% 吃下任何排版；
  - **貴校專屬鐘點、單節微調與 JSON 備份**：匯入課表後可隨時點 `⏱️ 編輯鐘點` 自訂本校常規與壓縮時間、點 `📝 微調單節` 速改單節課表或撰寫 Day 小提醒，亦可在「分享更多」點 `💾 匯出備份` 下載個人 `.json` 備份檔。
- **🏫 B2C2B 託管班別同步控制台（`/class` · 一次設定、全班同步）**：
  - 班別／學校管理者只需透過 `/setup` 設好一份校曆與班別課表，即可在 **`/class`** 發布帶版本號的託管班別（`CLS-XXXXXX`）；日後修改核心課堂或發布**全班統一颱風／停課校準**，一鍵即時同步給所有已加入同學，並顯示「已同步人數／省去重複設定次數／累計推送／匿名查詢次數」等零私隱聚合部署統計；
  - 同學輸入 `CLS-XXXXXX`（支援 `/setup` 或 `/class`）後即自動跟隨最新課表與版本號（`🏫 vN`），同時**完整保留各自的個人選修科、自訂提醒、語言與個人校準覆蓋**；退出或解散同步後亦保留全部個人課表；
  - 支援匯出／匯入零個人資料的 **`b2c2b_class_pack_v1`** 可攜式 JSON 部署包，並把核心平台邏輯（`class_sync_service.py`、`schedule_engine.py`、`db.py`）與 Discord 交付層徹底解耦。
- **🔗 同班分享碼**　在 `/setup` →「分享更多」→「生分享碼」後，長按訊息選「複製文字」，把個人安裝連結、操作步驟和課表分享碼（`HK-XXXXXX`）一起傳給同學。只想分享機器人可用 `/share`，要持續同步全班課表則用 `/class`（`CLS-XXXXXX`）。
- **🎨 彩色 Embed 卡片 ＋ 實時上課倒數 ＋ 持久化翻頁與直裝**：支援常規／壓縮時間表自動切換、上課日實時高亮 `▶️ 現正上課` 與 `⏭️ 下一節倒數／跑班課室`；`/timetable` 底部配備持久化拉表、`◀️`/`▶️` 翻天與 `🔎 查日期` 彈窗（隔夜或重啟 Bot 都不會變磚）；支援 **Discord User Install（個人直裝）**，群組內預設僅自己可見並附「📢 公開」按鈕。
- **🏫 務實單進程 SQLite 雙層隔離**：同校同學共享一份校曆快取與不可變校曆快照（保護學校官網流量），個人課表、選修、推送偏好與校準按 Discord User ID 獨立隔離，內建 WAL 並發鎖與每日在線冷備份（`./bot_ctl.sh backup`），整套程式常駐記憶體僅約 **40–60 MB**。

---

## 📱 普通同學 3 步上手（免電腦、免寫程式）

全程只需在手機或 iPad 的 Discord 內點幾下（所有設定面板僅自己可見）：

1. **開啟設定精靈**：直接輸入 **`/setup`** 按發送（零雜亂斜槓參數，全程按按鈕指引操作；在私訊 DM 開啟則持久保留不消失）。
2. **20 秒完成綁定**：
   - 收到同學的邀請？先用訊息內的連結安裝機器人，再到 `/setup` 按 **「🔗 輸分享碼」**，貼上整段邀請或單獨的分享碼。若首頁顯示「分享更多」，先點進去即可找到「輸分享碼」。
   - 或點 **「📅 校曆設定」**（推薦優先「📆 離線循環」或「🏫 校曆庫」，官網有公開日曆可用「🌐 官網/.ics」），再點 **「📄 課表匯入」** 彈窗上傳 PDF／貼入 AI 轉好的 JSON（亦可點「✨ 體驗示例」先試玩）。
3. **隨時查課表**：
   - 輸入 **`/timetable`** → 預設顯示 **🎒 下一個上課天**（放學後自動跳到下一天）；
   - 透過指令或卡片底部下拉選單切換：**下一個上課天 / 今天 / 明天 / 後天 / 本周（未來 7 天）/ 刷新官網校曆**；
   - 可選參數查詢指定日期或循環日（如 `Day 5`、`12-11`），亦可設定 `僅自己可見: True`。

---

## 🧩 系統架構概覽

```mermaid
flowchart LR
    M["B 端：班別／學校管理者\n(/setup + /class)"] -->|"發布課表版本 / 全班停課校準 / 部署包"| AD["交付介面層 (目前為 Discord Bot)\nbot.py · ui_setup · ui_class_admin"]
    C["C 端：學生\n(CLS-XXXXXX / /timetable)"] -->|"選修偏好 / 查詢 / 校準"| AD
    AD --> CORE["純 Python 解耦平台核心 (零 Discord 依賴)\nclass_sync_service.py · schedule_engine.py\ntimetable_parser.py · ics_utils.py · ssrf_guard.py"]
    CORE --> DB[("SQLite 雙層隔離\n🏫 schools 共享快取\n🏛️ managed_classes 版本與聚合統計\n👤 users 個人選修與校準\n🔗 share_codes / snapshots")]
    DB --> CORE --> AD --> C
```

---

## 🔒 隱私保護與公益免責說明

- **最小化數據收集**：僅儲存必要的 `Discord User ID`、所綁定的校曆設定與個人課表，**絕不讀取、不記錄任何頻道聊天訊息、真實姓名或學號**（詳見 [**隱私權保護政策 (PRIVACY.md)**](PRIVACY.md) 與 [**使用條款 (TERMS.md)**](TERMS.md)）。
- **一鍵徹底刪檔（保護共享校曆目錄）**：隨時可在 `/setup` 點擊 **「🗑️ 刪除我的所有資料」**，經二次確認後立即從 SQLite 徹底清除個人課表、校準與建立的分享碼，自動回收個人孤立學校快取，同時嚴格保留全港官方校曆目錄與其他同學使用中的校曆快照。
- **縱深網路與檔案防護**：自動探測學校官網時強制校驗公開 `https://` 443 埠、DNS 解析逐跳封鎖所有私有／回環／內網／雲中繼資料 IP 防止 SSRF 攻擊，限制重新導向次數與下載體積，並對上傳 PDF 設有體積上限（`≤ 2 MB`、最多 3 頁）及操作冷卻限流。
- **公益與開源說明**：本專案為純 Python + SQLite 單進程開源工具，與香港特別行政區政府教育局（EDB）或任何學校均無官方隸屬關係，可輕鬆部署在入門 VPS 或 Docker 主機上 24/7 穩定運行。
- **公開資料來源聲明（Data Attribution）**：選用校曆掃描工具（`scan_hk_schools.py`）所使用的全港中小學名錄資料源自**香港特別行政區政府教育局（EDB）公開資料集**（`SCH_LOC_EDB.json`，經 `data.gov.hk` 發布），僅作非商業公益學業參考用途。
- **學校網管退出收錄（Opt-Out）**：本機器人對學校官網僅存取公開可瀏覽之校曆頁面或 `.ics` 訂閱檔，全程遵守頻率限制並附上指向本專案的透明 `User-Agent`。若貴校網站管理員不希望公開校曆被自動探測或收錄，歡迎透過 GitHub Issue（School Calendar / Opt-Out 模板）通知，我們將立即移除並加入排除名單。

---

## 🛠️ 開發者自部署指南

### 方式一：本機 Python / Linux `systemd` 部署

```bash
# 1. 下載專案
git clone https://github.com/cdopkr114/hk-cycle-timetable-bot.git
cd hk-cycle-timetable-bot

# 2. 建立虛擬環境並安裝依賴
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 3. 複製設定檔並填入你的 Discord Bot Token（建議權限鎖定 chmod 600 .env）
cp .env.example .env
# 編輯 .env 填入 DISCORD_BOT_TOKEN=...

# 4. 啟動機器人（或使用 ./bot_ctl.sh 安裝 systemd 常駐服務與每日自動冷備／每週校曆目錄刷新計時器）
./bot_ctl.sh start
./bot_ctl.sh install-timers
./bot_ctl.sh timers-status
```

### 方式二：Docker Compose 一鍵部署

```bash
cp .env.example .env
# 編輯 .env 填入 DISCORD_BOT_TOKEN=...
docker compose up -d --build
```

*(虛構示例配置位於 [examples/timetable.example.json](examples/timetable.example.json)，內含 `elective_groups` 與 `room_override` 範例，可一鍵體驗。)*

---

## 🧪 執行自動化測試

```bash
python -m unittest discover -s tests -v
```

自動化測試套件（已接入 [GitHub Actions CI](.github/workflows/ci.yml)）涵蓋：SSRF 防護與 Cloudflare/登入牆偵測、SQLite 雙層隔離與刪檔／編輯不污染全港共享目錄保護、`.ics` 解析與 12 秒探測／小學固定週停課校準／離線循環周／颱風校準／實時上課高亮、中／小學 PDF 表格解析（含中文／羅馬／字母表頭與橫向轉置課表）與 120+ 三語科目及智能帶物提醒、視覺化單節微調／選修記憶／分享機器人／備份還原、繁／簡／英全介面與原生斜槓指令三語本地化，以及全倉庫密鑰與硬編碼路徑安全衛生掃描。

---

## 📄 技術棧、文件與開源協議

- **核心技術**：Python 3.11+ · `discord.py 2.7+`（支援 Modal `FileUpload`）· `pdfplumber` · SQLite (WAL) · 標準庫 iCalendar (`.ics`) 解析與防 SSRF 網路層
- **專案文件**：[隱私權政策 (PRIVACY.md)](PRIVACY.md) · [使用條款 (TERMS.md)](TERMS.md) · [安全披露 (SECURITY.md)](SECURITY.md) · [貢獻指南 (CONTRIBUTING.md)](CONTRIBUTING.md) · [行為準則 (CODE_OF_CONDUCT.md)](CODE_OF_CONDUCT.md) · [更新日誌 (CHANGELOG.md)](CHANGELOG.md)
- **開源協議**：本專案採用 [**MIT License**](LICENSE) 開源，歡迎各位同學與開發者 Fork、提 Issue 或提交 Pull Request！
