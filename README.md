<div align="center">

# 📅 HK Cycle Timetable Bot

### 香港中學循環周 Discord 課表機器人（免電腦 · 20 秒上手）

*A zero-PC, multi-school Discord timetable bot tailored for Hong Kong secondary school rotating cycle days (Day 1–N), compressed timetables, and elective splits.*

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![discord.py](https://img.shields.io/badge/discord.py-2.x-5865F2?logo=discord&logoColor=white)](https://github.com/Rapptz/discord.py)
[![SQLite](https://img.shields.io/badge/Storage-SQLite-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-22C55E.svg)](LICENSE)

[**✨ 一鍵邀請公共版 Bot（免部署）**](#) · [**📱 20 秒手機上手**](#-普通同學-3-步上手免電腦免寫程式) · [**🛠️ 開發者自部署**](#️-開發者自部署指南) · [**🔒 隱私與安全**](#-隱私保護與公益免責說明)

</div>

---

> 📸 **效果預覽（待替換為無聲操作 GIF 與虛構示例截圖）**
>
> | 🎒 單日課表卡片（自動切換壓縮時間表 & 跑班高亮） | 📆 未來 7 天循環周速覽（連堂合併 & 零亂換行） |
> | :---: | :---: |
> | `![Single Day Preview](docs/preview_single.png)` | `![Week Overview Preview](docs/preview_week.png)` |

---

## 💡 為什麼做這個項目？

香港大部分中學都採用 **循環周（Cycle Day，如 Day 1–6 / Day 1–7 / Day 1–8）**，而不是歐美固定的星期一至五課表。每次遇到公眾假期、颱風停課、校慶活動、考試周或**壓縮時間表（Compressed Timetable）**，同學都要自己翻校曆對日期、算明天到底是什麼 Day、幾點放學、哪一節要跑班、要不要帶體育服。

市面上現有的課表 Discord Bot 幾乎全部只支援固定星期制，因此我開發了這個**專為香港中學而設、全程用手機就能完成設定的開源課表機器人**。

---

## ✨ 核心特色

- **🔍 自動探測學校官網校曆（`.ics`）**：只需貼上學校官網校曆網址，後台自動識別公開 Google Calendar / `.ics` 訂閱源並每 6 小時靜默同步；即使學校沒有公開日曆，亦支援「開學日＋假期」離線自動推算。
- **📄 拖進課表 PDF 自動識別選修（零 AI 費用）**：直接上傳學校派發的班別課表 PDF，自動解析節次、班房與選修對照表，在手機彈出下拉選單點選你的 `Elective 1 / 2 / 3` 即可生成個人課表，並**自動保留單節特例課室覆蓋**（如某節實驗課改在普通課室）。
- **⏱️ 壓縮時間表全自動切換**：當校曆標記當天為壓縮時間表日，卡片自動切換為壓縮節次起止時間與分段小息排版；放學後查詢預設「下一個上課天」會聰明自動跳到下一個上課日。
- **🎨 高顏值彩色 Embed 卡片 ＋ 雙下拉菜單**：依日期狀態自動切換色條（上課 / 壓縮或體育課 / 考試 / 假期），跑班課室加粗座標高亮；敲 `/timetable` 可下拉選視角，卡片底部亦內建下拉菜單原地切換，不刷屏。
- **🔗 同班 10 秒分享碼**：全班只需一位同學設定好班級課表並生成分享碼，其他同學複製匯入後改選自己的選修科即可，10 秒完工。
- **🏫 多校多用戶輕量隔離**：SQLite 雙層架構——同校同學共享一份 `.ics` 快取（不濫用學校官網流量），個人選修與課表按 Discord User ID 獨立隔離。

---

## 📱 普通同學 3 步上手（免電腦、免寫程式）

全程只需在手機或 iPad 的 Discord 內點幾下：

1. **邀請 Bot**：點擊頁頂的 **「一鍵邀請公共版 Bot」** 將機器人加入你的學習群組（或私人伺服器）。
2. **20 秒手機設定**：在頻道輸入 `/setup`，跟著按鈕操作：
   - 貼上學校官網校曆頁網址（自動挖出並驗證 `.ics` 循環日）；
   - 直接上傳學校的**課表 PDF**（或貼上同班同學的「分享碼」），在下拉選單點選你的選修科目；
   - 確認常規與壓縮時間表，點「✅ 完成」。
3. **隨時查課表**：
   - 直接輸入 `/timetable` 並送出 → 預設顯示 **🎒 下一個上課天**；
   - 透過指令下拉選單或卡片底部拉表，一鍵切換：**下一個上課天 / 今天 / 明天 / 後天 / 本周（未來 7 天）/ 立即刷新官網校曆**；
   - 亦支援可選參數查詢指定日期或循環日（如 `Day 5`、`12-11`）。

---

## 🧩 系統架構概覽

```mermaid
flowchart LR
    U["Discord 用戶 (手機 / iPad)"] -->|"/setup (網址 / PDF / 分享碼)"| B["Discord Bot (discord.py)"]
    U -->|"/timetable (雙下拉菜單)"| B
    B --> P["PDF 表格與選修解析引擎 (pdfplumber)"]
    B --> S["官網 .ics 探測與快取引擎 (標準庫 + 防 SSRF)"]
    P --> DB[("SQLite 雙層隔離\n🏫 schools 共享快取\n👤 users 個人課表")]
    S --> DB
    DB --> E["彩色 Embed 渲染器\n(常規 / 壓縮時間表自動切換)"]
    E --> U
```

---

## 🔒 隱私保護與公益免責說明

- **最小化數據收集**：僅儲存必要的 `Discord User ID`、所綁定的學校公開校曆連結及個人課表設定，**絕不讀取、不記錄任何頻道聊天訊息、真實姓名或學號**。
- **一鍵自助刪檔**：隨時可透過 `/setup` 點擊 **「🗑️ 刪除我的所有資料」**，立即從資料庫徹底清除你的全部記錄。
- **網路安全防護**：自動探測學校官網時強制校驗公開 `https://` 網域（封鎖內網 IP 防止 SSRF 攻擊），並對上傳 PDF 設有體積上限（`≤ 2 MB`）與操作冷卻限流。
- **公益託管說明**：公共版由香港中學生利用課餘時間個人開源公益託管，盡力保持穩定但不作商業級 SLA 承諾；若需要 100% 自主掌控，歡迎隨時依下方指南免費自部署。

---

## 🛠️ 開發者自部署指南

> 零外部付費 API 依賴，常駐記憶體僅約 **40–50 MB**，一般免費雲端主機或入門 VPS 即可 24/7 流暢運行。

```bash
# 1. 下載專案
git clone https://github.com/<your-username>/hk-cycle-timetable-bot.git
cd hk-cycle-timetable-bot

# 2. 建立虛擬環境並安裝依賴
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 3. 複製設定檔並填入你的 Discord Bot Token
cp .env.example .env
# 編輯 .env 填入 DISCORD_BOT_TOKEN=...

# 4. 啟動機器人
python bot.py
```

*(開源範例配置位於 `examples/timetable.example.json`，內含完全虛構的範例學校與班別資料，供參考與測試。)*

---

## 🗺️ 開發路線圖（Roadmap）

- [x] 核心循環日引擎、官網 `.ics` 即時抓取與本地快取降級
- [x] 官方壓縮時間表三段式自動切換與「下一個上課天」智慧推算
- [x] Discord 彩色 Embed 卡片與雙下拉菜單互動切換
- [ ] 多校多用戶 SQLite 雙層隔離架構與 `/setup` 全手機設定精靈
- [ ] 零成本標準課表 PDF 自動解析與選修下拉綁定
- [ ] 同班 10 秒分享碼匯出／匯入與一鍵刪檔
- [ ] 可選視覺模型外掛（相容截圖／拍照課表）與 Serverless 部署支援

---

## 📄 技術棧與開源協議

- **核心技術**：Python 3.11+ · `discord.py` · `pdfplumber` · SQLite · 標準庫 iCalendar (`.ics`) 解析器
- **開源協議**：本專案採用 [**MIT License**](LICENSE) 開源，歡迎各位同學、開發者 Fork、提 Issue 或提交 Pull Request 一起完善香港校園小工具！
