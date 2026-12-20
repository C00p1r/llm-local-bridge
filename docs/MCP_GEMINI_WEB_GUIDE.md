# LLM Local Bridge — MCP Connector 設定指南（Gemini Web）

本專案已提供完整的 **MCP Server** 轉接層（`mcp_server.py` + `mcp_auth.py`），直接重用既有的工具處理函式並補上 `git_fetch`、`list_host_tools`、`run_host_tool`、`run_host_tool_async`、`read_image`（共 **35 個 MCP 工具**），無需修改既有的 `server.py` 與 Tampermonkey 腳本。

## 提供的工具總覽（35 個）

| 類別 | 工具 |
| :--- | :--- |
| **Bash / 腳本 / 背景任務（Docker Linux 斷網沙盒）** | `execute_command`, `run_script`, `execute_async`, `poll_job_status`, `kill_job`, `list_jobs` |
| **Windows 主機白名單工具（Host 直跑）** | `list_host_tools`, `run_host_tool`（短指令）, `run_host_tool_async`（長任務，回傳 `host_*` job_id 搭配 `poll_job_status` / `kill_job` 查詢與中止） |
| **檔案讀寫、圖片檢視與修補** | `file_read`, `read_image`（回傳 `ImageContent` + 15 分鐘臨時預覽 URL `/img/<token>` + 亮度／對比統計）, `file_write`, `file_replace`, `patch_and_test` |
| **搜尋與程式碼導航** | `list_dir`, `get_outline`, `grep_code`, `search_codebase`, `find_definition`, `find_references` |
| **Git / GitHub** | `git_clone`, `git_fetch`, `git_pull`, `git_push`, `git_diff`, `git_status`, `git_log`, `git_blame`, `git_branch`, `git_checkout`, `git_clean` |
| **工作區與系統** | `set_active_project`, `get_workspace_state`, `capture_memory`, `list_tool` |

另外也提供唯讀 MCP Resource：`bridge://workspace/context`（檢視目前工作區結構與專案釘選狀態，不會寫入任何檔案到 `workspace/`）。

> **環境提醒**：`execute_command`、`run_script`、`execute_async` 與 `patch_and_test` 會透過 **Docker `--network none` 沙盒** 執行，使用前請先啟動 Docker Desktop。

---

## 一鍵啟動（推薦）：Cloudflare Tunnel + MCP Server + GitHub 自動更新

直接使用專案根目錄的 **`start_mcp.bat`**（雙擊即可），或在終端機執行：

```powershell
.\.venv\Scripts\python.exe mcp_launcher.py
```

啟動器會自動完成：
1. 啟動 Cloudflare Quick Tunnel 並自動擷取 `https://<random>.trycloudflare.com`（免手動複製貼上網址）。
2. 以 `.venv` Python 啟動 `mcp_server.py`（預設 `oauth` + `stateless` 模式，重啟不會讓 Gemini Web Session 掉線）。
3. 啟動時與每 **60 秒** 檢查 GitHub 遠端新 Commit：
   - **安全拉取（預設）**：只有追蹤檔案乾淨時才執行 `git pull --ff-only`，**不會**覆蓋你本地未提交的修改（若需舊版 `launcher.py` 的強制覆蓋行為，才自行加 `--force-reset`）。
   - 更新完成後**只重啟 `mcp_server.py`**，保留 `cloudflared` 隧道與原本 HTTPS 網址不中斷。
4. 按 `Ctrl+C` 會一次優雅關閉 `mcp_server.py` 與 `cloudflared`。

常用選項：
- `start_mcp.bat --no-auto-update`：關閉 GitHub 自動更新檢查。
- `start_mcp.bat --auth-mode bearer`：改用 Bearer Token 模式。
- `start_mcp.bat --public-url https://你的網域 --tunnel-name 隧道名`（或 `--no-tunnel`）：使用固定網域隧道。
- `start_mcp.bat --poll-interval 30`：調整檢查間隔秒數。

---

## Gemini Web Connector 連線需求

Gemini Web（`gemini.google.com` 的自訂連結應用程式 / Gemini Enterprise）對遠端 MCP Server 有兩個核心要求：

1. **傳輸協定必須是 Streamable HTTP**（端點預設為 `/mcp`，不支援 legacy SSE 與 `stdio`）。
2. **必須是公開可存取的 HTTPS 網址**（可使用 Cloudflare Tunnel、ngrok 或 Tailscale Funnel 將本機 `127.0.0.1:8001` 暴露為 HTTPS）。

---

## 步驟一：安裝依賴

若使用專案內的 `.venv`（已內建 `mcp 2.3.0`）：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

---

## 步驟二：啟動 HTTPS 隧道（以 Cloudflare Tunnel 為例）

先安裝 `cloudflared`（例如 `winget install Cloudflare.cloudflared`），或改用 `ngrok` / `tailscale funnel`。

### 方式 A：固定網域 Cloudflare Tunnel（推薦，OAuth 狀態可長期保留）
假設你的公開網址為 `https://mcp-bridge.yourdomain.com`，轉發至 `http://127.0.0.1:8001`。

### 方式 B：臨時 Quick Tunnel（免綁網域，測試用）
```powershell
cloudflared tunnel --url http://127.0.0.1:8001
```
記下終端機印出的 `https://<random>.trycloudflare.com`。

---

## 步驟三：啟動 MCP Server

### 模式 1：OAuth 2.1 模式（推薦給 Gemini Web）

內建單一擁有者 OAuth 2.1 授權伺服器（支援 **Authorization Code + PKCE + Dynamic Client Registration + Refresh Token + Revocation**），瀏覽器開啟授權頁時只需輸入你的 `MCP_AUTH_TOKEN`（若未設定則自動沿用 `.env` 的 `SESSION_TOKEN`）。

```powershell
.\.venv\Scripts\python.exe mcp_server.py `
  --auth-mode oauth `
  --public-url https://<你的公開HTTPS網址> `
  --port 8001
```

若使用動態隧道且 Host 可能會變動，可加上 `--allow-any-host`。

> 授權成功後，Client 資訊與 **SHA-256 雜湊後的 Token** 會持久化於 `.mcp_oauth_state.json`（已加入 `.gitignore`），重啟伺服器不必重新登入 Gemini Web。

### 模式 2：Bearer Token 模式（適合支援自訂 Header 的 MCP 用戶端）

```powershell
.\.venv\Scripts\python.exe mcp_server.py --auth-mode bearer --port 8001
```

呼叫時需帶上：
```text
Authorization: Bearer <MCP_AUTH_TOKEN 或 SESSION_TOKEN>
```
（也接受 `X-API-Key` header；`/health` 端點保持公開以便健康檢查。）

### 模式 3：本機 `stdio` 模式（Antigravity / Gemini CLI / Claude Desktop）

```powershell
.\.venv\Scripts\python.exe mcp_server.py --transport stdio
```

---

## 步驟四：在 Gemini Web 加入 Connector

### 個人版 `gemini.google.com`
1. 開啟 [gemini.google.com](https://gemini.google.com)。
2. 進入 **Settings → Connected Apps**（個人化智慧 / 已連結的應用程式）。
3. 點選 **Add a custom app / Add MCP Server**。
4. 填入：
   ```text
   https://<你的公開HTTPS網址>/mcp
   ```
5. 依照畫面完成 OAuth 登入，於授權頁面輸入你的 `MCP_AUTH_TOKEN`（或 `SESSION_TOKEN`）並點選「**授權並連線**」。
6. 在對話中輸入 `@llm-local-bridge`（或你設定的名稱）即可呼叫 Bash、讀寫檔案與 Git/GitHub 工具。

### Gemini Enterprise / Team Console
1. 前往 **Google Cloud Console → Gemini Enterprise → Connected Data Stores → New Data Store**。
2. MCP Server URL 填入 `https://<你的公開HTTPS網址>/mcp`。
3. 驗證方式選擇 OAuth 2.0：
   - 可直接使用 DCR，或於 `.env` 設定 `MCP_OAUTH_CLIENT_ID` 與 `MCP_OAUTH_CLIENT_SECRET`（預設允許的 redirect URI 為 `https://vertexaisearch.cloud.google.com/oauth-redirect`）。

### 除錯工具
可使用 `https://gemini.google.com/devmode` 檢視實際的 JSON-RPC 請求、回應內容與 Tool Schema。

---

## 常用 CLI 參數與環境變數

| 參數 | 環境變數 | 預設值 | 說明 |
| :--- | :--- | :--- | :--- |
| `--transport` | `MCP_TRANSPORT` | `streamable-http` | `streamable-http` / `sse` / `stdio` |
| `--host` | `MCP_HOST` | `127.0.0.1` | 監聽位址 |
| `--port` | `MCP_PORT` | `8001` | 監聽埠號 |
| `--path` | `MCP_PATH` | `/mcp` | Streamable HTTP 端點路徑 |
| `--auth-mode` | `MCP_AUTH_MODE` | `bearer` | `oauth` / `bearer` / `none` |
| `--public-url` | `MCP_PUBLIC_URL` | 空 | 公開 HTTPS 網域（不含尾斜線） |
| `--allowed-hosts` | `MCP_ALLOWED_HOSTS` | 空 | 允許的額外 Host（`*` 可停用檢查） |
| `--stateless` | — | `false` | 啟用 Stateless Streamable HTTP |
| `--json-response` | — | `false` | 回傳 JSON 而非 SSE 串流 |

---

## 安全注意事項

- **切勿**在公開網址使用 `--auth-mode none`，否則任何人都能對你的工作區執行指令與讀寫檔案。
- **請勿**把 `.env`、`.mcp_oauth_state.json` 或任何 Token 提交到 Git。
- `execute_command` 仍受到 Docker `--network none` 與 `workspace/` 路徑防穿越保護；`git_*` 操作透過宿主機執行並沿用 `.env` 中的 `GITHUB_TOKEN`。
- 建議將 `MCP_AUTH_TOKEN` 設為與 `SESSION_TOKEN` 不同的長隨機字串，方便獨立撤銷或輪換。
