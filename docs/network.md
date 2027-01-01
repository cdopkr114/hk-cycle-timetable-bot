# 跨服邀請 · HKTT Network

## 給同學和班代表

各台機器人的資料庫仍然獨立。六位短碼只在原機器人使用。跨服邀請有 16 位英數字，以下為虛構示例。

```text
📅 HKTT NETWORK
CLS-ABCDEFGH234567XY@school.example.org
```

1. **發碼**　班代表先在 `/class` 發佈班別，再選「跨服邀請」→「分享班別」。要一次複製課表或校曆，可從 `/setup` →「跨服邀請」選相應按鈕。
2. **檢查**　核對節點網域及預覽附件，特別留意姓名、課室、老師與活動標題。按「確認發佈」才會送到節點。請私下轉交整段邀請。
3. **接收**　在自己的機器人用 `/setup` →「跨服邀請」→「輸入邀請」。核對網域和班別後才確認。`CLS` 也可貼到 `/class` 的加入表單，`CAL` 可貼到校曆庫搜尋欄。
4. **更新**　班代表按「推送課表更新」後，發碼及收碼機器人各按自己的週期同步。兩邊預設各 15 分鐘。收碼端可用 `/class` →「立即重新同步」。未推送的課表草稿不會跟隨班別發出。
5. **退出及撤銷**　同學可在 `/class` 退出並保留課表。發碼人可在「跨服邀請」複製或撤銷各類代碼。撤銷後可再發新碼。刪除個人檔案、解散班別或輪換班別碼時，相關邀請會排隊撤銷。跨服班別成員會保留最後一份課表，需要新邀請才可重新加入。

找不到「跨服邀請」時，這台機器人沒有啟用功能。只看到「輸入邀請」時，請確認是否已有可分享的課表、校曆或託管班別，以及營運者有否設定發佈權限。每人每類限一個有效邀請。

| 類型 | 收到甚麼 | 有效期 |
| --- | --- | --- |
| `HK` | 班別課表範本、選修選項及所附校曆。接收後核對自己的選科 | 7 天，複製後獨立使用 |
| `CAL` | 校曆日期、活動和計算規則。替換校曆時清除舊校準，保留課節 | 7 天，複製後獨立使用 |
| `CLS` | 已發佈的班別課表、校曆及全班校準，持續同步 | 發碼端定期續期，每次 3 小時 |

## 連線方式

| 模式 | 發佈位置 | 收碼方式 |
| --- | --- | --- |
| `local` | 預設關閉，原有功能照常 | 本機短碼 |
| `hub` | 共用中轉站 | 共用中轉站的跨服長碼或完整邀請 |
| `federation` | 自設節點 | 包含 `@網域` 的完整邀請 |
| `hybrid` | 自設節點，中轉站另存索引 | 完整邀請直連，或只貼 `@` 前的長碼經中轉站查找來源 |

收碼端須在 `HKTT_PEERS` 明確列出信任的來源，包括中轉站指向的自設節點。已設定的中轉站和自己的節點自動受信。只會跟隨一次中轉站指示，輸入的網址不會被當作任意下載連結。

混合模式在中轉站離線時仍可用完整邀請直連。預設中轉站只登記代碼、來源和版本等資料，持碼的營運者仍能自行讀取內容。若開啟 `HKTT_ALLOW_MIRROR`，班代表可另選「分享班別並存副本」。原節點暫時無法連線時，已訂閱的機器人可向自己的指定中轉站取回更新。新加入、撤銷確認及首次匯入仍須原節點回應。找不到節點或版本倒退時保留現有課表。

## 營運者設定

### 只接收

機器人的 `.env` 可只設定以下三項。所有 example.org 網域都要換成實際信任的營運者。只直連時改用 `federation` 並移除 `HKTT_HUB_URL`。

```dotenv
HKTT_NETWORK_MODE=hub
HKTT_HUB_URL=https://hub.example.org
HKTT_PEERS=https://school.example.org,https://second.example.org
```

### 設立中轉站或自設節點

兩者運行相同的 `src/network_node.py`。各用獨立目錄、資料庫和發佈憑證。在專案根目錄依 [README](../README.md#python) 安裝依賴後，建立只供該服務讀取的 `.env.node`。可用 `python -c "import secrets; print(secrets.token_hex(32))"` 在本機產生隨機憑證，透過安全渠道交給相應發碼端。切勿使用 Discord Token。

```dotenv
HKTT_NODE_URL=https://school.example.org
HKTT_NODE_PORT=8765
HKTT_NODE_DB=data/network.db
HKTT_NODE_TOKEN=
```

填入 `HKTT_NODE_TOKEN` 後執行 `python src/network_node.py`。節點只監聽 `127.0.0.1`。同機另開中轉站時選用另一個埠和資料庫，請勿共用節點的 SQLite 檔案。可在節點端以逗號列出多個獨立發佈憑證，每個發碼端只獲自己的一個。每個憑證至少 32 個無空格 ASCII 字元。

以反向代理在已設定網域的 HTTPS 443 提供 `POST /v1/hktt`，只將這條路徑轉發到該節點。保留 Authorization、Content-Type 和請求正文。設定個別來源的速率限制及 600 KiB 請求上限，禁止快取和記錄請求正文或 Authorization。使用有效憑證及公開 IP，機器人不跟隨 HTTP 重新導向。節點毋須 Discord 帳戶，也不應讀取機器人資料庫。

### 啟用發佈

機器人 `.env` 的混合模式範例。空白的兩項須各填入對應節點核發的專用憑證。共用中轉站模式只需 `HKTT_HUB_URL` 和 `HKTT_HUB_TOKEN`，直連模式只需 `HKTT_PUBLIC_URL` 和 `HKTT_PUBLISH_TOKEN`，並按模式設定 `HKTT_NETWORK_MODE` 及信任清單。

```dotenv
HKTT_NETWORK_MODE=hybrid
HKTT_PUBLIC_URL=https://school.example.org
HKTT_PUBLISH_TOKEN=
HKTT_HUB_URL=https://hub.example.org
HKTT_HUB_TOKEN=
HKTT_PEERS=https://second.example.org
HKTT_ALLOW_MIRROR=false
HKTT_SYNC_INTERVAL=900
```

重新啟動自己的測試機器人後以虛構示例核對。同步間隔接受 60 至 3600 秒。設定無效時跨服入口可能隱藏。關閉服務、搬遷或更換網域前，先逐項撤銷邀請，確認各節點已處理撤銷，才移除舊設定。停用網絡時，機器人不會送出待處理的撤銷。

### 資料和保留

- 邀請可轉交，持碼人及營運者可讀取分享內容。連線採 HTTPS，資料庫內的分享內容可供主機營運者讀取。請妥善保管 `.env`、`.env.node`、資料庫和備份。
- 機器人會傳送範本及所需的校曆資料。訂閱網址、Discord 使用者 ID、成員名單、個人選修結果、提醒及私人校準不會隨包傳送。自行填寫的名稱和活動標題仍可能含個人資料。預覽附件由 Discord 處理。
- 節點每五分鐘及存取時清理過期資料。撤銷會清除節點上的內容及讀取憑證，保留七天撤銷標記。節點離線時發碼端保留重試所需資料，撤銷生效前代碼可能仍有效。已匯入的副本、舊備份及 Discord 訊息須分別管理。詳見[私隱政策](../PRIVACY.md)。

## Operator quick start

1. Leave `HKTT_NETWORK_MODE=local` for isolated bots. A receiving bot can use `hub` with `HKTT_HUB_URL` or `federation` with a comma-separated `HKTT_PEERS` list. Explicitly trust each issuing origin, including sources returned by a hub. Readers need no publisher credential.
2. Run `python src/network_node.py` for each hub or direct node. Set `HKTT_NODE_URL` to its public HTTPS origin and `HKTT_NODE_TOKEN` to dedicated random writer credentials in a private `.env.node`. Give each writer a different token with at least 32 printable ASCII characters excluding spaces and commas. Use separate SQLite files and loopback ports per node. The defaults are `data/network.db` and `127.0.0.1:8765`.
3. Proxy only `POST /v1/hktt` over HTTPS on port 443. Preserve authorization and JSON bodies. Apply per-client rate limits, disable caching and keep bodies and credentials out of logs. Do not expose the loopback listener or reuse Discord credentials.
4. To publish from a bot, set the corresponding URL and credential in its `.env`. Use `HKTT_HUB_URL` and `HKTT_HUB_TOKEN` for `hub`, `HKTT_PUBLIC_URL` and `HKTT_PUBLISH_TOKEN` for `federation`, or both pairs with separate origins for `hybrid`. Restart your test bot and use the fictional demo. A full invite routes directly. A shared hub can resolve the part before `@`.
5. The hybrid directory sees the code and can redeem it. With `HKTT_ALLOW_MIRROR=true` a class rep can opt into a stored hub copy for existing subscribers during a source outage. New joins require the source. Both bots check for changes every 900 seconds by default. Revoke active invitations before disconnecting nodes. [Review retention and privacy](../PRIVACY.md).

Run `python -m unittest -v tests.test_network` for isolated loopback tests with synthetic data. They require neither public DNS nor Discord credentials.
