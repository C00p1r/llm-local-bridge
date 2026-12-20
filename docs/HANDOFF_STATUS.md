# LLM Local Bridge — 現況與交接文件

> **最後更新**：2026-12-20 15:12 (UTC+8)  
> **倉庫與分支**：`C00p1r/llm-local-bridge` @ `main`  
> **當前 HEAD**：`e5ac36d` (`feat(mcp): add run_host_tool_async, async /health docker check, and multi-step instructions`)  
> **機密聲明**：本文件不含任何 Token、API Key 或 `.env` 實際值。

---

## 1. 目前運行狀態快照

- **Git 工作區**：已追蹤檔案完全乾淨，與 `origin/main` 同步（`e5ac36d`）。
  - 刻意未追蹤（不進 repo）：`.vscode/`、`backup-local-dev-2026-11-10/`、`board/`、`gm_relay/`，以及 `.gitignore` 內的 `.env`、`.mcp_oauth_state.json`、`.bridge_host_logs/`、`workspace/`。
- **啟動程序（實況）**：已透過 `mcp_launcher.py`（啟動時間 `2026-12-20 12:19:17`）同時管理：
  - `cloudflared.EXE` Quick Tunnel → `https://output-lovers-parliamentary-cooked.trycloudflare.com`（※ Quick Tunnel 每次重啟 `cloudflared` 會換網址）
  - `mcp_server.py` → `http://127.0.0.1:8001/mcp`（`auth_mode=oauth`、`stateless`、`tool_count=35`、`docker.available=true`）
- **OAuth 持久化狀態**（`.mcp_oauth_state.json`，僅存 SHA-256 雜湊 Token）：`clients=6`、`access_tokens=1`、`refresh_tokens=6`。
- **依賴環境**：`.venv`（Python 3.12）已安裝 `mcp 2.3.0`、`google-genai 3.12.0`、`pydantic 2.13.5`、`pillow 12.3.0`、`fastapi`、`uvicorn`、`httpx`、`rapidocr` 等；系統已裝 Docker Desktop（含 `llm-bridge-sandbox:latest` 映像）、Git、ripgrep (`rg`)、`cloudflared`。

---

## 2. 系統架構

```mermaid
flowchart LR
    GW["Gemini Web (gemini.google.com)"] -->|"Streamable HTTP /mcp + OAuth 2.1"| CF["Cloudflare Tunnel (HTTPS)"]
    CF -->|"127.0.0.1:8001"| MCP["mcp_server.py (stateless)"]
    ML["mcp_launcher.py / start_mcp.bat"] -->|"啟動與保活"| CF
    ML -->|"GitHub 60s 輪詢 / safe ff-only 重啟"| MCP
    MCP -->|"execute_command / run_script / execute_async"| DK["Docker Linux 沙盒 (--network none)"]
    MCP -->|"run_host_tool / run_host_tool_async"| HT["Windows 主機白名單 (shell=False)"]
    MCP -->|"file_* / read_image / search_*"| FS["workspace/ (防穿越)"]
    MCP -->|"git_*"| GH["Host Git CLI / GitHub API"]
```

- **舊版路徑（保留未破壞）**：`server.py`（port `8000`）+ `tampermonkey_script.js`（v4.17.0）+ `launcher.py` 仍完整保留。
- **新版路徑（主力）**：`start_mcp.bat` → `mcp_launcher.py` → `cloudflared` + `mcp_server.py`（port `8001`，`stateless` Streamable HTTP）。

---

## 3. 核心檔案清單

| 檔案 | 職責 |
| :--- | :--- |
| [start_mcp.bat](file:///C:/Codes/Python/llm-local-bridge/start_mcp.bat) | Windows 一鍵雙擊入口（純 ASCII + CRLF，受 `.gitattributes` 保護）。 |
| [mcp_launcher.py](file:///C:/Codes/Python/llm-local-bridge/mcp_launcher.py) | 同時管理 `cloudflared` 與 `mcp_server.py`；啟動時與每 60s 輪詢 GitHub，預設安全 `git pull --ff-only`（有未提交追蹤檔會跳過保護），更新後只重啟 `mcp_server.py` 保留隧道不斷線。 |
| [mcp_server.py](file:///C:/Codes/Python/llm-local-bridge/mcp_server.py) | MCP 主伺服器：註冊 **35 個工具**、唯讀資源 `bridge://workspace/context`、`/health`（`asyncio.to_thread` 非同步查 Docker）、`/img/{img_key}` 記憶體臨時圖片預覽、OAuth 根路徑 RFC 9728 metadata、預設 `stateless_http=True`。 |
| [mcp_auth.py](file:///C:/Codes/Python/llm-local-bridge/mcp_auth.py) | 認證層：單一擁有者 OAuth 2.1（Auth Code + PKCE + DCR + Refresh 輪換 + Revocation + RFC 9207 `iss` + SHA-256 持久化）、Bearer Middleware（放行 `/health` 與 `/img/`）。 |
| [host_tools.py](file:///C:/Codes/Python/llm-local-bridge/host_tools.py) | Windows 主機白名單執行器：同步 `run_host_tool` 與非同步 `start_async_host_tool` / `poll_host_job` / `stop_host_job` / `list_host_jobs`；強制 `shell=False`、機密遮蔽（含 `.log` 落盤）、Windows `taskkill /F /T` 行程樹回收；日誌獨立存於 `.bridge_host_logs/`。 |
| [file_manager.py](file:///C:/Codes/Python/llm-local-bridge/file_manager.py) | 工作區讀寫、唯一性局部替換、Python AST 驗證，以及 `read_workspace_image`（Pillow 驗證/EXIF 轉正/縮放/RGBA 保留/亮度對比統計）。 |
| [handlers/core_handlers.py](file:///C:/Codes/Python/llm-local-bridge/handlers/core_handlers.py) | 核心工具 handler；含 `git` 與主機白名單工具誤走 `execute_command` 的導向攔截；`poll_job_status` / `kill_job` / `list_jobs` 自動分流 `host_*` 與 Docker `job_*`。 |
| [handlers/host_handlers.py](file:///C:/Codes/Python/llm-local-bridge/handlers/host_handlers.py) | 註冊 `list_host_tools`、`run_host_tool`、`run_host_tool_async`。 |
| [tools.py](file:///C:/Codes/Python/llm-local-bridge/tools.py) | 工具 Catalog 與參數校驗（注意：`SUPPORTED_TOOLS` 歷史遺留有兩筆 `"file_read"`，`mcp_server.py` 註冊時已去重）。 |
| [docs/MCP_GEMINI_WEB_GUIDE.md](file:///C:/Codes/Python/llm-local-bridge/docs/MCP_GEMINI_WEB_GUIDE.md) | 給使用者的啟動與 Gemini Web Connector 連線教學。 |

---

## 4. MCP 工具與主機工具清點

### 4.1 MCP 工具（共 35 個 + 1 個 Resource）

- **Docker Linux 斷網沙盒（6）**：`execute_command`, `run_script`, `execute_async`, `poll_job_status`, `kill_job`, `list_jobs`
  - *註*：`poll_job_status`、`kill_job`、`list_jobs` 同時支援 `host_*` 主機背景任務。
- **Windows 主機白名單（3）**：`list_host_tools`, `run_host_tool`, `run_host_tool_async`
- **檔案與圖片（5）**：`file_read`, `read_image`, `file_write`, `file_replace`, `patch_and_test`
- **搜尋與導航（6）**：`list_dir`, `get_outline`, `grep_code`, `search_codebase`, `find_definition`, `find_references`
- **Git / GitHub（11）**：`git_clone`, `git_fetch`, `git_pull`, `git_push`, `git_diff`, `git_status`, `git_log`, `git_blame`, `git_branch`, `git_checkout`, `git_clean`
- **系統與工作區（4）**：`set_active_project`, `get_workspace_state`, `capture_memory`, `list_tool`
- **Resource（1）**：`bridge://workspace/context`（唯讀目錄快照，不寫入 `workspace/`）

### 4.2 Windows 主機白名單（共 9 個，2026-12-20 實況）

| 工具名 | 狀態 | 實際路徑 |
| :--- | :---: | :--- |
| `gflow` | OK | `C:\Users\3660a\.local\bin\gflow.EXE` |
| `youtube-uploader` | OK | `C:\Codes\Python\llm-local-bridge\workspace\youtube-uploader\.venv\Scripts\youtube-uploader.exe` |
| `ffmpeg` | OK | `...\Gyan.FFmpeg_...\ffmpeg-9.1-full_build\bin\ffmpeg.EXE` |
| `ffprobe` | OK | `...\Gyan.FFmpeg_...\ffmpeg-9.1-full_build\bin\ffprobe.EXE` |
| `qa-vision` | OK | `C:\Codes\Python\llm-local-bridge\workspace\ai-slop\qa_vision.py`（預設 timeout `180s`，限定 `workspace/` 內路徑） |
| `yt-dlp` | **NOT FOUND** | 未安裝／不在 `PATH` 與 `~/.local/bin` |
| `ingest-sources` | OK | `C:\Codes\Python\llm-local-bridge\workspace\ai-slop\ingest_sources.py` |
| `split-and-score` | OK | `C:\Codes\Python\llm-local-bridge\workspace\ai-slop\split_and_score.py` |
| `bench-proxy-res` | OK | `C:\Codes\Python\llm-local-bridge\workspace\ai-slop\bench_proxy_res.py` |

*(可透過 `.env` 的 `HOST_TOOL_<NAME>` 覆寫路徑，或 `HOST_EXTRA_TOOLS` JSON 擴充。)*

---

## 5. HTTP 端點與認證

| 端點 | 認證 | 說明 |
| :--- | :--- | :--- |
| `GET /health` | 公開 | 回傳 `status`、`auth_mode`、`tool_count` (35)、`docker` 狀態 |
| `POST /mcp` | OAuth / Bearer | Streamable HTTP JSON-RPC（預設 `stateless`） |
| `GET/HEAD /img/{img_key}` | Capability URL | 192-bit 隨機臨時預覽圖（15 分鐘 TTL、RAM 上限 50 張 / 50 MB、`nosniff`、`noindex`） |
| `GET /.well-known/oauth-authorization-server` | 公開 | OAuth 2.1 metadata（含 `/register`, `/authorize`, `/token`, `/revoke`） |
| `GET /.well-known/oauth-protected-resource` 及 `/mcp` | 公開 | RFC 9728 metadata（兩者皆回 `200`） |
| `GET/POST /oauth/login` | Passphrase | 單一擁有者授權頁（密碼為 `MCP_AUTH_TOKEN`，未設時沿用 `SESSION_TOKEN`） |

---

## 6. 關鍵踩坑與已知限制（交接必看）

1. **Gemini Web 會濾掉 MCP `ImageContent`**：
   - `read_image` 實測只會把 `TextContent` 透傳給模型。目前採雙軌輸出（保留 `ImageContent` + 附上 15 分鐘 HTTPS 預覽 URL `/img/<token>`、Markdown 圖片語法、亮度/對比統計）。若模型本身需要「看懂」影片格/截圖做品管，請走 `run_host_tool(_async)` 呼叫 **`qa-vision`**。
2. **Cloudflare Quick Tunnel 單次請求逾時約 60–100s（易噴 502）**：
   - 長任務（`bench-proxy-res`、`split-and-score`、`ingest-sources`、`gflow`、`youtube-uploader`、重型 `ffmpeg`、多張 `qa-vision`）**一律用 `run_host_tool_async`**（< 50ms 回傳 `host_*` `job_id`），再以 `poll_job_status` 輪詢；勿同時併發多支重負載影音任務。
3. **重啟後 `unknown or expired session ID` (404 → 401)**：
   - 已於 `mcp_server.py` 將 **`stateless_http=True` 設為預設**，重啟後帶舊 `Mcp-Session-Id` 仍回 `200 OK`。
4. **Gemini Web 工具清單快取**：
   - 每當工具數或 Schema 變更（如 31→33→34→35），需在 Gemini Web 重新整理或開新對話（必要時到 Connected Apps 移除再重加）。
   - 若 Disconnect 後重連同一 Quick Tunnel URL 撞到 Google 舊 `user_bound_custom-mcp-*` 狀態，請：**徹底刪除**該 App + 刪除 `.mcp_oauth_state.json` + 重開 `cloudflared` 換新網址重綁。
5. **工具 Schema 相容性**：
   - Gemini Web 對 `anyOf: [{type: "array"}, {type: "null"}]` 相容性差；`mcp_server.py` 已將 `list` / `dict` 預設值改用 `default_factory` 輸出純 `type: "array"` / `"object"`。
6. **原生 MCP 沒有 Server Push 主動喚醒**：
   - 網頁版屬 pull-only，背景任務結束不會主動叫醒閒置對話；目前需在同一回合輪詢 `poll_job_status`，或由使用者跨回合詢問進度。
7. **Gemini Web「走一步停一步」**：
   - `_SERVER_INSTRUCTIONS` 已加入 `AUTONOMOUS MULTI-STEP EXECUTION` 指示；建議也在 Gemini Web 的「給 Gemini 的指示 / 專用 Gem」貼上對應指令（權重更高）。平台本身仍有單回合工具呼叫次數上限。
8. **`start_mcp.bat` 編碼與行尾**：
   - 必須維持 **純 ASCII + CRLF**（`.gitattributes` 已加 `*.bat text eol=crlf`）。
9. **安全版自動更新**：
   - `mcp_launcher.py` 預設 `git pull --ff-only`，若本地有任何已追蹤檔案未 commit 會**主動跳過拉取**以防覆蓋修改；需確認 commit/push 後自動更新才會繼續運作。
10. **近期提交紀錄**（由新到舊）：
    - `e5ac36d` `run_host_tool_async` + 非同步 `/health` Docker 檢查 + 多步驟指引
    - `bc1af03` `workspace/youtube-uploader` venv 候選路徑
    - `3b206cc` 白名單新增 `bench-proxy-res`
    - `ca6cc01` `start_mcp.bat` 純 ASCII + CRLF 修正
    - `c99da2d` 白名單新增 `yt-dlp`、`ingest-sources`、`split-and-score`
    - `726a9cb` MCP Server、OAuth 2.1、`host_tools`、`read_image`、`mcp_launcher.py`

---

## 7. 待辦與建議下一步（交接清單）

- [ ] **安裝 `yt-dlp`**：目前 `list_host_tools` 顯示 `yt-dlp [NOT FOUND]`，如需下載素材請安裝至 `PATH` 或 `%USERPROFILE%\.local\bin\yt-dlp.exe`。
- [ ] **（強烈推薦）新增 `wait_for_job(job_id, max_wait_sec=45)`**：長輪詢工具，讓 Gemini Web 不必空轉大量 `poll_job_status`（大幅省單回合工具呼叫次數，且安全避開 Cloudflare 逾時）。
- [ ] **（選配）背景任務完成通知**：於 `_host_job_supervisor` 完成時送 Windows Toast / Discord / Telegram Webhook，或同步寫入 `job_manager` 的 `/events/poll`。
- [ ] **（選配）改用 Cloudflare Named Tunnel（固定網域）**：避免 Quick Tunnel 重啟換網址與重新綁定 Gemini Web Connector。
- [ ] **清理/對齊文件**：將本文件 `docs/HANDOFF_STATUS.md` 視需要 commit & push（維持已追蹤工作區乾淨，避免擋住 `mcp_launcher.py` 自動更新）。
- [ ] **子專案提醒**：`workspace/ai-slop/.gitignore` 已補 `assests/` 與 `*.m4a`（屬獨立 repo，需於 `ai-slop` 內自行確認 commit）。
- [ ] **小瑕疵備忘**：`tools.py` 的 `SUPPORTED_TOOLS` 重複列出一次 `"file_read"`（目前 `mcp_server.py` 已去重，不影響運作，可順手清理）。

---

## 8. 常用指令速查

```powershell
# 一鍵啟動（Cloudflare Quick Tunnel + MCP Server + GitHub 自動更新）
.\start_mcp.bat

# 保留既有 cloudflared 網址只重啟 launcher/mcp_server
.\start_mcp.bat --no-tunnel --public-url https://<現有網址>.trycloudflare.com

# 本機健康檢查
Invoke-RestMethod http://127.0.0.1:8001/health | ConvertTo-Json -Depth 4

# 僅關閉自動更新檢查
.\start_mcp.bat --no-auto-update

# 本機 stdio 模式（給 Antigravity / Gemini CLI / Claude Desktop）
.\.venv\Scripts\python.exe mcp_server.py --transport stdio
```
