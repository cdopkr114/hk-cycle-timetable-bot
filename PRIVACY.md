# 私隱與資料保留 · Privacy and retention

2027-01-01

HK Cycle Timetable Bot 可由不同營運者自行架設。使用前，請先確認誰管理你使用的機器人。伺服器管理員如有權讀取主機或備份，便能讀取其中的資料。班別管理員在 `/class` 只會看到班別資料和統計數字。

## 上傳及分享前

- **課表**　Discord 接收你上傳的檔案，機器人在主機記憶體中解析 PDF，將匯入後的課表資料存入 SQLite。請遮去姓名、學號、聯絡資料及不打算分享的內容。機器人不會把檔案傳給外部 AI。自行使用其他工具時，對方會收到你貼上的內容。
- **校曆**　只填寫公開網址。學校網站會收到主機的讀取請求。校曆及活動快取可供多人使用，請勿貼私人訂閱連結、登入資料或含密鑰的網址。
- **分享**　課表範本可包含班別、教師欄、科目、課室和上課時間。請把分享碼和班別碼當作邀請連結，只傳給預期的同學。公開課表卡片前，先核對預覽。
- **跨服邀請**　此功能預設關閉。發佈前會以 Discord 附件顯示內容。確認後，指定節點可讀取課表或校曆，持碼者也可取得副本。班別分享會持續發送已發佈的更新及全班校準。混合模式的中轉站只登記代碼及來源，另選「分享班別並存副本」才會備存內容。輸入跨服碼預覽時，相關節點會收到代碼及機器人主機的連線資訊。詳見[跨服說明](docs/network.md)。
- **跨服保留期**　課表和校曆副本有效七天，班別每次續期三小時。撤銷或刪除資料後，節點處理前邀請可能仍有效。已取得的副本會保留。請聯絡相關營運者查詢日誌和備份。
- **刪除**　`/setup` →「分享更多」→「刪除資料」經確認後會刪除現用資料庫中的個人檔案。舊備份會保留至輪替，預設保留最近 **7 份**，並無固定刪除日期。已發出的訊息、匯出檔、同學取得的副本及仍在使用的共享校曆可繼續存在。保留的校曆會移除建立者 ID。

## What the bot stores

Each operator runs a separate instance. People with access to the host, database or backups can read those records. The bot uses Discord interactions without requesting the privileged Message Content intent. It does not archive general chat. Discord handles commands, messages and attachments on its own infrastructure.

- **Profile and delivery.** Your Discord user ID links your timetable, class and homeroom, lesson fields, electives, notes, packing reminders, language, school calendar, calibration, class membership and DM preferences. Delivery state and timestamps help avoid duplicate reminders.
- **Calendar data.** The instance can cache public source URLs, dates and event text. Requests go to school websites or calendar providers. Published calendar snapshots (`CAL-…`) can be found and adopted by others. Records include a creator ID, adoption count and a per-snapshot hash for each adopter.
- **Local sharing.** Local timetable codes (`HK-…`) expire after **180 days** by default. The bot stores the creator, shared template, usage count and expiry. Managed classes (`CLS-…`) store the manager, join code, template, calibration, version and counters. The management dashboard shows aggregate usage. Templates can include teacher and room fields. Check all free text before publishing or exporting.
- **Network invitations.** Disabled by default. Discord receives the preview attachment. Once confirmed, the selected node and anyone with the code can read the published data. Classes also send future published updates, including shared calibration. Hybrid hubs store a directory entry and can keep a class copy when the publisher selects that option. Preview requests disclose the code and the bot host's connection details to the contacted nodes. The protocol omits Discord IDs, rosters, personal selections, reminders and calendar feed URLs. Check free text for names or other identifiers.
- **Network retention.** Network snapshots expire after seven days. Class data expires three hours after the last renewal. The running node checks expiry on access and purges expired records every five minutes. Withdrawal clears the payload and keeps a revocation marker for seven days. The local bot keeps delivery details for pending withdrawals. Deleting a profile queues withdrawal. Invitations may still work until processed. Recipients retain existing copies. Ask each operator about logs and backups.
- **Uploads.** The bot parses PDF files in memory and stores imported timetable fields in SQLite. It does not save the original PDF to its database or forward uploads to an AI service. If you choose a separate conversion service, remove identifiers before sending it any material.

## Export and deletion

In `/setup`, open **More → Export** to download a personal timetable JSON file. It can contain private notes. Restoring it does not restore calendar bindings, calibrations, DM settings or managed class membership.

**More → Delete** asks for confirmation. It removes the profile and its calibration from the live database, revokes codes you created and removes your snapshot adoption records. Managed classes you own are disbanded. Members keep their own copies. A calendar snapshot still used by a profile, share code or managed class keeps its contents with the creator ID cleared. Aggregate counts and public directory entries may remain.

The built-in backup rotation normally keeps the **7 newest SQLite backups**. The running bot checks for a backup roughly daily. Manual backups, timers, downtime and host policies affect retention. Deletion leaves earlier backups intact until rotation. A restore can bring deleted records back. Operators should reapply deletions before reconnecting a restored database. Exported files, Discord messages, others' copies and independent host backups are outside this deletion process.

## Contact

Ask the operator of your instance privately about its backups, logs, access and deletion practices. Keep real timetables, identifiers, codes, logs and private links out of public issues. For a software security concern, follow [SECURITY.md](SECURITY.md).
