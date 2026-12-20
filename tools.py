SUPPORTED_TOOLS = [
    "execute_command",
    "run_script",
    "execute_async",
    "poll_job_status",
    "kill_job",
    "list_jobs",
    "file_read",
    "read_image",
    "file_write",
    "file_replace",
    "patch_and_test",
    "set_active_project",
    "get_workspace_state",
    "git_clone",
    "git_pull",
    "git_push",
    "git_diff",
    "git_status",
    "git_log",
    "git_blame",
    "git_branch",
    "git_checkout",
    "git_clean",
    "list_dir",
    "get_outline",
    "grep_code",
    "search_codebase",
    "find_definition",
    "find_references",
    "capture_memory",
    "list_tool",
    "list_host_tools",
    "run_host_tool",
    "run_host_tool_async",
    "get_colab_status",
    "create_colab_runtime",
    "inspect_colab_runtime",
    "stop_colab_runtime",
    "restart_colab_kernel",
    "interrupt_colab_kernel",
    "run_colab_code",
    "run_colab_shell",
    "run_colab_notebook",
    "install_colab_packages",
    "colab_list_files",
    "colab_upload_file",
    "colab_download_file",
    "colab_delete_file",
    "get_colab_web_url",
    "set_billing_day",
    "colab_run_async"
]

TOOL_HANDLERS = {}

def get_tool_definition(tool_name: str):
    """根據工具名稱取得 catalog 中的工具定義"""
    for category_tools in TOOL_CATALOG.values():
        for tool in category_tools:
            if tool.get("name") == tool_name:
                return tool
    return None

def validate_tool_parameters(tool_name: str, params: dict) -> tuple[bool, str]:
    """檢查工具呼叫是否缺失必要參數 (required: True)"""
    tool_def = get_tool_definition(tool_name)
    if not tool_def:
        return True, ""
    
    expected_params = tool_def.get("parameters", {})
    missing_keys = []
    for param_name, param_meta in expected_params.items():
        if param_meta.get("required", False):
            val = params.get(param_name)
            if val is None or (isinstance(val, str) and not val.strip()):
                missing_keys.append(param_name)
    
    if missing_keys:
        required_details = [
            f"{k} ({expected_params[k].get('type', 'any')}): {expected_params[k].get('description', '')}"
            for k in missing_keys
        ]
        error_msg = (
            f"[Bridge Parameter Error] 工具 '{tool_name}' 缺少必要參數: {missing_keys}。\n"
            f"必要參數規格:\n  - " + "\n  - ".join(required_details)
        )
        return False, error_msg
    return True, ""

def register_tool(name: str):
    """裝飾器：註冊工具處理常式"""
    def decorator(fn):
        TOOL_HANDLERS[name] = fn
        return fn
    return decorator

TOOL_CATALOG = {
    "core": [
        {
            "name": "execute_command",
            "description": "執行短指令與環境檢查",
            "parameters": {
                "command": {"type": "str", "required": True, "description": "要執行的 Shell 指令"},
                "timeout": {"type": "int", "required": False, "default": 30, "description": "逾時秒數"}
            }
        },
        {
            "name": "run_script",
            "description": "在沙盒內執行暫存腳本",
            "parameters": {
                "code": {"type": "str", "required": True, "description": "腳本程式碼內容"},
                "language": {"type": "str", "required": False, "default": "python", "description": "支援 python, bash/sh, javascript/node"},
                "timeout": {"type": "int", "required": False, "default": 30, "description": "逾時秒數"}
            }
        },
        {
            "name": "execute_async",
            "description": "非同步背景執行命令或腳本，立即回傳 job_id 以供後續追蹤",
            "parameters": {
                "command": {"type": "str", "required": True, "description": "要執行的 Shell 指令或腳本"},
                "job_name": {"type": "str", "required": False, "description": "自訂任務標籤名稱"},
                "log_file": {"type": "str", "required": False, "description": "日誌輸出檔案路徑"},
                "timeout": {"type": "int", "required": False, "description": "任務超時限制 (秒)"},
                "notify_on_complete": {"type": "bool", "required": False, "default": True, "description": "任務完成時是否觸發事件通知"}
            }
        },
        {
            "name": "poll_job_status",
            "description": "輪詢指定背景任務狀態、執行耗時與讀取最新 stdout/stderr 日誌",
            "parameters": {
                "job_id": {"type": "str", "required": True, "description": "背景任務 ID"}
            }
        },
        {
            "name": "kill_job",
            "description": "強制終止正在執行的背景任務並清理相關資源",
            "parameters": {
                "job_id": {"type": "str", "required": True, "description": "背景任務 ID"}
            }
        },
        {
            "name": "list_jobs",
            "description": "列出當前系統中所有的背景任務清單與狀態資訊",
            "parameters": {
                "limit": {"type": "int", "required": False, "default": 10, "description": "最大取得筆數"}
            }
        },
        {
            "name": "file_read",
            "description": "結構化讀取已知路徑與行號範圍的檔案。重要規範：嚴禁在不知道目標位置時逐一讀檔盲目導航；若要尋找特定函式、類別、變數或錯誤字串，必須優先使用 grep_code 或 find_definition。",
            "parameters": {
                "path": {"type": "str", "required": True, "description": "檔案相對路徑"},
                "start_line": {"type": "int", "required": False, "description": "起始行號 (從 1 開始)"},
                "end_line": {"type": "int", "required": False, "description": "結束行號"}
            }
        },
        {
            "name": "read_image",
            "description": "檢視工作區內的本地圖片（支援 .png、.jpg、.jpeg、.webp、.gif、.bmp、.tif、.tiff），直接以 MCP ImageContent 多模態影像回傳給 Gemini Web。過大圖片會自動等比例縮放與壓縮。",
            "parameters": {
                "path": {"type": "str", "required": True, "description": "圖片相對路徑（相對於目前工作區專案）"},
                "max_dimension": {"type": "int", "required": False, "default": 1600, "description": "長邊最大像素（超過時等比例縮小，0 代表保留原尺寸）"},
                "quality": {"type": "int", "required": False, "default": 85, "description": "壓縮轉檔品質（1-95，僅在需要重新編碼 JPEG 時套用）"}
            }
        },
        {
            "name": "file_write",
            "description": "建立新檔案或全量重構",
            "parameters": {
                "path": {"type": "str", "required": True, "description": "檔案相對路徑"},
                "content": {"type": "str", "required": True, "description": "欲寫入的檔案完整內容"}
            }
        },
        {
            "name": "file_replace",
            "description": "精確局部替換檔案內容",
            "parameters": {
                "path": {"type": "str", "required": True, "description": "檔案相對路徑"},
                "target": {"type": "str", "required": True, "description": "被替換的原始文字區塊 (需具唯一性)"},
                "replacement": {"type": "str", "required": True, "description": "替換後的新文字內容"}
            }
        },
        {
            "name": "patch_and_test",
            "description": "原子化修改與即時測試",
            "parameters": {
                "path": {"type": "str", "required": True, "description": "檔案相對路徑"},
                "target": {"type": "str", "required": True, "description": "被替換的原始文字區塊"},
                "replacement": {"type": "str", "required": True, "description": "替換後的新文字內容"},
                "test_command": {"type": "str", "required": True, "description": "修改後執行的測試指令"},
                "timeout": {"type": "int", "required": False, "default": 30, "description": "測試指令逾時秒數"},
                "auto_rollback": {"type": "bool", "required": False, "default": False, "description": "測試失敗時是否自動還原檔案"}
            }
        },
        {
            "name": "list_tool",
            "description": "核心管控入口，支援 category 條件查詢",
            "parameters": {
                "category": {"type": "str", "required": False, "default": "", "description": "指定分類 (core, search, git, system)，為空時列出全部"}
            }
        }
    ],
    "search": [
        {
            "name": "list_dir",
            "description": "結構化目錄樹掃描",
            "parameters": {
                "path": {"type": "str", "required": False, "default": "", "description": "要掃描的相對目錄路徑"},
                "max_depth": {"type": "int", "required": False, "default": 3, "description": "最大遍歷深度"}
            }
        },
        {
            "name": "get_outline",
            "description": "AST 提取 Python 檔案大綱",
            "parameters": {
                "path": {"type": "str", "required": True, "description": "Python 檔案路徑 (.py)"}
            }
        },
        {
            "name": "grep_code",
            "description": "在程式碼庫中精準定位目標位置 (函式呼叫、字串、錯誤訊息、設定鍵)。【優先使用時機】當你不知道某個邏輯或符號存在於哪個檔案或哪一行時，第一步必須使用此工具，禁止逐檔盲讀。回傳包含檔名、行號、enclosing 符號與前後上下文。",
            "parameters": {
                "query": {"type": "str", "required": True, "description": "搜尋關鍵字或正則表達式"},
                "path": {"type": "str", "required": False, "default": "", "description": "限定檢索的相對目錄路徑"},
                "include_pattern": {"type": "str", "required": False, "default": "", "description": "檔案過濾 pattern (如 *.py, *.c)"},
                "fixed_strings": {"type": "bool", "required": False, "default": False, "description": "設為 true 時作為字面字串查詢（搜尋含括號或點號等符號時推薦啟用）"},
                "case_sensitive": {"type": "bool", "required": False, "default": None, "description": "大小寫敏感度：null 為 smart-case、true 為區分、false 為不區分"},
                "context_lines": {"type": "int", "required": False, "default": 2, "description": "匹配行前後上下文行數 (預設 2)"},
                "offset": {"type": "int", "required": False, "default": 0, "description": "分頁位移偏移量"},
                "max_results": {"type": "int", "required": False, "default": 50, "description": "最多回傳結果數"}
            }
        },
        {
            "name": "find_definition",
            "description": "精確尋找指定符號 (函式、類別、介面、Asm label) 的定義位置。當你需要閱讀或修改某個特定函式/類別，但不知道它定義在哪個檔案時優先使用。",
            "parameters": {
                "symbol": {"type": "str", "required": True, "description": "欲尋找定義的符號名稱 (如函式名、類別名、label)"},
                "path": {"type": "str", "required": False, "default": "", "description": "搜尋範圍目錄 (預設全工作區)"},
                "file_type": {"type": "str", "required": False, "default": "", "description": "限定副檔名 (如 py, c, h, s, inc)"}
            }
        },
        {
            "name": "search_codebase",
            "description": "[別名相容工具，等同 grep_code] 全專案全文關鍵字與正則檢索。",
            "parameters": {
                "query": {"type": "str", "required": True, "description": "搜尋關鍵字或正則表達式"},
                "path": {"type": "str", "required": False, "default": "", "description": "限定檢索的相對目錄路徑"},
                "include_pattern": {"type": "str", "required": False, "default": "", "description": "檔案過濾 pattern (如 *.py)"},
                "fixed_strings": {"type": "bool", "required": False, "default": False, "description": "設為 true 時作為字面字串查詢"},
                "case_sensitive": {"type": "bool", "required": False, "default": None, "description": "大小寫敏感度"},
                "context_lines": {"type": "int", "required": False, "default": 2, "description": "匹配行前後上下文行數 (預設 2)"},
                "offset": {"type": "int", "required": False, "default": 0, "description": "分頁位移偏移量"},
                "max_results": {"type": "int", "required": False, "default": 50, "description": "最多回傳結果數"}
            }
        },
        {
            "name": "find_references",
            "description": "尋找符號定義與調用點",
            "parameters": {
                "symbol": {"type": "str", "required": True, "description": "欲查詢的函式、類別或變數名稱"},
                "file_type": {"type": "str", "required": False, "default": "", "description": "限定副檔名 (如 py, js, ts)"},
                "scope_dir": {"type": "str", "required": False, "default": "", "description": "搜尋範圍目錄"}
            }
        }
    ],
    "git": [
        {
            "name": "git_clone",
            "description": "複製遠端儲存庫",
            "parameters": {
                "repo_url": {"type": "str", "required": True, "description": "Git 儲存庫 URL"},
                "target_subfolder": {"type": "str", "required": False, "default": "", "description": "目標子資料夾路徑"}
            }
        },
        {
            "name": "git_pull",
            "description": "拉取遠端更新",
            "parameters": {
                "subfolder": {"type": "str", "required": False, "default": "", "description": "工作區子資料夾"},
                "remote": {"type": "str", "required": False, "default": "origin", "description": "遠端主機名稱"},
                "branch": {"type": "str", "required": False, "default": "main", "description": "分支名稱"},
                "force_reset": {"type": "bool", "required": False, "default": False, "description": "是否強制 reset --hard 至遠端"}
            }
        },
        {
            "name": "git_push",
            "description": "推送異動至 GitHub",
            "parameters": {
                "repo": {"type": "str", "required": True, "description": "目標儲存庫 (owner/repo)"},
                "branch": {"type": "str", "required": False, "default": "main", "description": "目標分支"},
                "message": {"type": "str", "required": False, "default": "Update from LLM Bridge", "description": "Commit 訊息"},
                "subfolder": {"type": "str", "required": False, "default": "", "description": "要推送的子資料夾"}
            }
        },
        {
            "name": "git_diff",
            "description": "檢視 Git diff",
            "parameters": {
                "path": {"type": "str", "required": False, "default": "", "description": "單一檔案或子目錄相對路徑 (為空比對整個工作區)"}
            }
        },
        {
            "name": "git_status",
            "description": "查詢工作區狀態",
            "parameters": {
                "subfolder": {"type": "str", "required": False, "default": "", "description": "工作區子資料夾"}
            }
        },
        {
            "name": "git_log",
            "description": "檢視 Commit 歷史",
            "parameters": {
                "subfolder": {"type": "str", "required": False, "default": "", "description": "工作區子資料夾"},
                "max_count": {"type": "int", "required": False, "default": 10, "description": "回傳最大 Commit 筆數"},
                "oneline": {"type": "bool", "required": False, "default": True, "description": "是否採用單行格式顯示"},
                "file_path": {"type": "str", "required": False, "default": "", "description": "限定特定檔案的歷史"}
            }
        },
        {
            "name": "git_blame",
            "description": "追蹤檔案行修訂紀錄",
            "parameters": {
                "file_path": {"type": "str", "required": True, "description": "檔案相對路徑"},
                "start_line": {"type": "int", "required": False, "description": "起始行號"},
                "end_line": {"type": "int", "required": False, "description": "結束行號"},
                "subfolder": {"type": "str", "required": False, "default": "", "description": "工作區子資料夾"}
            }
        },
        {
            "name": "git_branch",
            "description": "分支管理",
            "parameters": {
                "action": {"type": "str", "required": False, "default": "list", "description": "操作模式: list, checkout, create"},
                "branch_name": {"type": "str", "required": False, "default": "", "description": "分支名稱 (checkout/create 時必填)"},
                "subfolder": {"type": "str", "required": False, "default": "", "description": "工作區子資料夾"}
            }
        },
        {
            "name": "git_checkout",
            "description": "切換分支或單檔復原",
            "parameters": {
                "branch_name": {"type": "str", "required": False, "default": "", "description": "切換的目標分支名稱"},
                "create_branch": {"type": "bool", "required": False, "default": False, "description": "是否建立並切換新分支 (-b)"},
                "file_path": {"type": "str", "required": False, "default": "", "description": "若要單檔復原可指定檔案路徑"},
                "subfolder": {"type": "str", "required": False, "default": "", "description": "工作區子資料夾"}
            }
        },
        {
            "name": "git_clean",
            "description": "清理未追蹤檔案",
            "parameters": {
                "subfolder": {"type": "str", "required": False, "default": "", "description": "工作區子資料夾"},
                "dry_run": {"type": "bool", "required": False, "default": False, "description": "若為 True 僅預覽待清理檔案 (-nd)，不實際刪除"}
            }
        }
    ],
    "system": [
        {
            "name": "capture_memory",
            "description": "捕捉專案架構快照",
            "parameters": {}
        },
        {
            "name": "set_active_project",
            "description": "釘選當前工作子專案路徑，後續所有指令與工具邊界將自動切換至該專案下 (避免路徑漂移與跨專案誤操作)",
            "parameters": {
                "project_path": {"type": "str", "required": True, "description": "子專案相對目錄 (傳入空字串或 '.' 則重設回工作區根目錄)"}
            }
        },
        {
            "name": "get_workspace_state",
            "description": "查詢當前釘選的工作專案、絕對路徑與 Git 版控即時狀態",
            "parameters": {}
        }
    ],
    "host": [
        {
            "name": "list_host_tools",
            "description": "列出可直接於 Windows 主機執行的白名單 CLI 工具（如 gflow、youtube-uploader、ffmpeg、ffprobe、qa-vision）及其安裝路徑與可用狀態。",
            "parameters": {}
        },
        {
            "name": "run_host_tool",
            "description": "直接於 Windows 主機（非 Docker Linux 沙盒）同步執行白名單內的 CLI 工具，適合短時間（<45s）完成的操作，支援 gflow、youtube-uploader、ffmpeg、ffprobe、qa-vision、yt-dlp、ingest-sources、split-and-score、bench-proxy-res。長時間任務請優先改用 run_host_tool_async 以避免 Cloudflare/HTTP 逾時或 502。",
            "parameters": {
                "tool": {"type": "str", "required": True, "description": "主機白名單工具名稱（先用 list_host_tools 查看）"},
                "args": {"type": "list[str]", "required": False, "default": [], "description": "傳遞給執行檔的參數陣列（例如 [\"-i\", \"input.mp4\", \"output.mp4\"] 或 [\"ai-slop/clips/A2_v2/shot4_v2_timeline.jpg\", \"--action\", \"...\"]）"},
                "cwd": {"type": "str", "required": False, "default": "", "description": "相對目前 workspace 專案的子目錄（留空為當前專案根目錄）"},
                "timeout": {"type": "int", "required": False, "default": 180, "description": "逾時秒數（預設 180，上限 3600）"}
            }
        },
        {
            "name": "run_host_tool_async",
            "description": "在 Windows 主機背景非同步啟動長時間執行的白名單工具（如 bench-proxy-res、split-and-score、ingest-sources、gflow、youtube-uploader、大型 ffmpeg 轉檔、多張 qa-vision），立即回傳 host_* job_id 以避免 Cloudflare 逾時/502。之後用 poll_job_status(job_id) 查詢進度與輸出、kill_job(job_id) 終止。",
            "parameters": {
                "tool": {"type": "str", "required": True, "description": "主機白名單工具名稱（先用 list_host_tools 查看）"},
                "args": {"type": "list[str]", "required": False, "default": [], "description": "傳遞給執行檔的參數陣列"},
                "cwd": {"type": "str", "required": False, "default": "", "description": "相對目前 workspace 專案的子目錄（留空為當前專案根目錄）"},
                "timeout": {"type": "int", "required": False, "default": 600, "description": "背景任務逾時秒數（預設 600，上限 3600）"},
                "job_name": {"type": "str", "required": False, "default": "", "description": "自訂任務標籤名稱（選填）"}
            }
        }
    ],
    "colab": [
        {
            "name": "get_colab_status",
            "description": "查詢 Google Colab 算力單位 (Compute Units) 餘額、每小時燃燒率、可用 GPU/TPU、費率表、續期倒數與目前運行中的雲端實例。任務結束停止實例後務必呼叫以確認燃燒率歸零 (0.00/hr)。",
            "parameters": {
                "refresh_pricing": {"type": "bool", "required": False, "default": False, "description": "是否強制同步最新費率表"},
                "check_update": {"type": "bool", "required": False, "default": False, "description": "是否檢查 Colab Monitor 插件更新"},
                "account": {"type": "str", "required": False, "default": "", "description": "指定帳號 email 或備註（留空為當前啟用帳號）"},
                "all_accounts": {"type": "bool", "required": False, "default": False, "description": "是否同時整理所有已綁定帳號餘額與活躍實例"}
            }
        },
        {
            "name": "create_colab_runtime",
            "description": "直接建立並啟動新的 Google Colab 雲端實例（不需 VS Code）。請合理選型：設定/除錯用 CPU，一般 GPU 用 T4/L4，僅重度 VRAM 需求用 A100/H100。長初始化請改用 colab_run_async。",
            "parameters": {
                "accelerator": {"type": "str", "required": False, "default": "CPU", "description": "硬體型號：CPU, T4, L4, G4, A100, H100, V5E1, V6E1"},
                "name": {"type": "str", "required": False, "default": "", "description": "自訂 session 名稱（選填）"},
                "high_mem": {"type": "bool", "required": False, "default": False, "description": "是否啟用 High-RAM"},
                "init_kernel": {"type": "bool", "required": False, "default": True, "description": "是否預熱 kernel 並探測 GPU/RAM/CPU/Disk 規格"},
                "work_dir": {"type": "str", "required": False, "default": "", "description": "初始工作目錄（預設 /content）"},
                "packages": {"type": "list[str]", "required": False, "default": [], "description": "啟動時自動安裝的 pip 套件清單"},
                "env": {"type": "dict", "required": False, "default": {}, "description": "啟動環境變數鍵值對"},
                "startup_code": {"type": "str", "required": False, "default": "", "description": "啟動後執行的 Python 程式碼"},
                "account": {"type": "str", "required": False, "default": "", "description": "指定帳號 email 或備註"}
            }
        },
        {
            "name": "inspect_colab_runtime",
            "description": "探測運行中 Colab 實例的即時硬體規格與使用率（GPU 型號/VRAM/使用率/溫度、RAM、vCPU、/content 磁碟與 Python/CUDA/PyTorch 版本）。",
            "parameters": {
                "session": {"type": "str", "required": False, "default": "", "description": "session 名稱或 endpoint（留空為預設活躍實例）"},
                "account": {"type": "str", "required": False, "default": "", "description": "指定帳號 email 或備註"}
            }
        },
        {
            "name": "stop_colab_runtime",
            "description": "停止並釋放指定的 Google Colab 雲端實例以停止 Compute Units 計費（釋放前請先確認需要的輸出已下載或存至 Google Drive）。",
            "parameters": {
                "endpoint_or_name": {"type": "str", "required": True, "description": "endpoint ID (例如 m-s-...) 或 session 名稱"},
                "account": {"type": "str", "required": False, "default": "", "description": "指定帳號 email 或備註"}
            }
        },
        {
            "name": "restart_colab_kernel",
            "description": "重啟運行中 Colab VM 的 Jupyter Python kernel（清空變數與 GPU VRAM，但保留 VM 不關機）。",
            "parameters": {
                "session": {"type": "str", "required": False, "default": "", "description": "session 名稱或 endpoint"},
                "account": {"type": "str", "required": False, "default": "", "description": "指定帳號 email 或備註"}
            }
        },
        {
            "name": "interrupt_colab_kernel",
            "description": "對運行中的 Colab kernel 送出 SIGINT 中斷訊號，停止當前執行但保留變數與 VM。",
            "parameters": {
                "session": {"type": "str", "required": False, "default": "", "description": "session 名稱或 endpoint"},
                "account": {"type": "str", "required": False, "default": "", "description": "指定帳號 email 或備註"}
            }
        },
        {
            "name": "run_colab_code",
            "description": "在 Google Colab 執行 Python/IPython 程式碼（可傳字串或工作區內 .py 檔路徑）。一次性任務建議設 auto_stop=True 自動關機；預期超過 45 秒的訓練/推論請改用 colab_run_async 以避免 Cloudflare 逾時/502。",
            "parameters": {
                "code": {"type": "str", "required": False, "default": "", "description": "內嵌 Python 程式碼"},
                "file_path": {"type": "str", "required": False, "default": "", "description": "工作區內 .py 檔案相對路徑（限 WORKSPACE_DIR 內）"},
                "session": {"type": "str", "required": False, "default": "", "description": "session 名稱或 endpoint"},
                "accelerator": {"type": "str", "required": False, "default": "", "description": "自動建立時使用的硬體（CPU/T4/L4/A100 等）"},
                "high_mem": {"type": "bool", "required": False, "default": False, "description": "自動建立時是否啟用 High-RAM"},
                "auto_create": {"type": "bool", "required": False, "default": True, "description": "無活躍實例時是否自動建立"},
                "auto_stop": {"type": "bool", "required": False, "default": False, "description": "執行完畢後是否自動停止並釋放 VM"},
                "timeout": {"type": "float", "required": False, "default": 180.0, "description": "逾時秒數"},
                "save_images_dir": {"type": "str", "required": False, "default": "", "description": "輸出圖片儲存目錄（限 WORKSPACE_DIR 內）"},
                "env": {"type": "dict", "required": False, "default": {}, "description": "額外環境變數鍵值對"},
                "account": {"type": "str", "required": False, "default": "", "description": "指定帳號 email 或備註"}
            }
        },
        {
            "name": "run_colab_shell",
            "description": "在 Google Colab VM 執行 Bash/Shell 指令（如 nvidia-smi、ls、df -h）。長任務請改用 colab_run_async；一次性任務建議 auto_stop=True。",
            "parameters": {
                "command": {"type": "str", "required": True, "description": "要在 Colab VM 執行的 Shell 指令"},
                "session": {"type": "str", "required": False, "default": "", "description": "session 名稱或 endpoint"},
                "accelerator": {"type": "str", "required": False, "default": "", "description": "自動建立時使用的硬體"},
                "high_mem": {"type": "bool", "required": False, "default": False, "description": "自動建立時是否啟用 High-RAM"},
                "auto_create": {"type": "bool", "required": False, "default": True, "description": "無活躍實例時是否自動建立"},
                "auto_stop": {"type": "bool", "required": False, "default": False, "description": "執行完畢後是否自動停止並釋放 VM"},
                "timeout": {"type": "float", "required": False, "default": 180.0, "description": "逾時秒數"},
                "cwd": {"type": "str", "required": False, "default": "", "description": "Colab VM 內的工作目錄"},
                "account": {"type": "str", "required": False, "default": "", "description": "指定帳號 email 或備註"}
            }
        },
        {
            "name": "run_colab_notebook",
            "description": "直接於 Google Colab 執行工作區內的 Jupyter Notebook (.ipynb) 並將輸出寫回檔案。通常耗時較久，強烈建議改用 colab_run_async 以避免 Cloudflare 逾時/502。",
            "parameters": {
                "notebook_path": {"type": "str", "required": True, "description": "工作區內 .ipynb 檔案路徑（限 WORKSPACE_DIR 內）"},
                "session": {"type": "str", "required": False, "default": "", "description": "session 名稱或 endpoint"},
                "accelerator": {"type": "str", "required": False, "default": "", "description": "自動建立時使用的硬體"},
                "high_mem": {"type": "bool", "required": False, "default": False, "description": "自動建立時是否啟用 High-RAM"},
                "auto_create": {"type": "bool", "required": False, "default": True, "description": "無活躍實例時是否自動建立"},
                "auto_stop": {"type": "bool", "required": False, "default": False, "description": "執行完畢後是否自動停止並釋放 VM"},
                "in_place": {"type": "bool", "required": False, "default": True, "description": "是否覆寫原 .ipynb"},
                "output_path": {"type": "str", "required": False, "default": "", "description": "另存輸出 .ipynb 路徑（限 WORKSPACE_DIR 內）"},
                "cell_indices": {"type": "list[int]", "required": False, "default": [], "description": "選填：只執行指定 cell 索引"},
                "stop_on_error": {"type": "bool", "required": False, "default": True, "description": "遇錯是否停止"},
                "timeout": {"type": "float", "required": False, "default": 300.0, "description": "逾時秒數"},
                "save_images_dir": {"type": "str", "required": False, "default": "", "description": "圖片輸出目錄（限 WORKSPACE_DIR 內）"},
                "account": {"type": "str", "required": False, "default": "", "description": "指定帳號 email 或備註"}
            }
        },
        {
            "name": "install_colab_packages",
            "description": "在 Google Colab 實例透過 uv/pip 安裝 Python 套件（支援 packages 清單或工作區內的 requirements.txt）。大型套件安裝建議改用 colab_run_async。",
            "parameters": {
                "packages": {"type": "list[str]", "required": False, "default": [], "description": "要安裝的套件清單"},
                "requirements_file": {"type": "str", "required": False, "default": "", "description": "工作區內的 requirements.txt 路徑（限 WORKSPACE_DIR 內）"},
                "session": {"type": "str", "required": False, "default": "", "description": "session 名稱或 endpoint"},
                "accelerator": {"type": "str", "required": False, "default": "", "description": "自動建立時使用的硬體"},
                "high_mem": {"type": "bool", "required": False, "default": False, "description": "自動建立時是否啟用 High-RAM"},
                "auto_create": {"type": "bool", "required": False, "default": True, "description": "無活躍實例時是否自動建立"},
                "timeout": {"type": "float", "required": False, "default": 300.0, "description": "逾時秒數"},
                "account": {"type": "str", "required": False, "default": "", "description": "指定帳號 email 或備註"}
            }
        },
        {
            "name": "colab_list_files",
            "description": "列出運行中 Google Colab VM 上的檔案與目錄（預設 /content）。",
            "parameters": {
                "path": {"type": "str", "required": False, "default": "/content", "description": "Colab VM 目錄路徑"},
                "session": {"type": "str", "required": False, "default": "", "description": "session 名稱或 endpoint"},
                "account": {"type": "str", "required": False, "default": "", "description": "指定帳號 email 或備註"}
            }
        },
        {
            "name": "colab_upload_file",
            "description": "將工作區內的檔案或資料夾上傳至 Google Colab VM（限制只能讀取 WORKSPACE_DIR 內路徑以防機密外洩）。",
            "parameters": {
                "local_path": {"type": "str", "required": True, "description": "工作區內的檔案或資料夾路徑（限 WORKSPACE_DIR 內）"},
                "remote_path": {"type": "str", "required": False, "default": "", "description": "Colab VM 目標路徑（預設 /content/<名稱>）"},
                "session": {"type": "str", "required": False, "default": "", "description": "session 名稱或 endpoint"},
                "accelerator": {"type": "str", "required": False, "default": "", "description": "自動建立時使用的硬體"},
                "high_mem": {"type": "bool", "required": False, "default": False, "description": "自動建立時是否啟用 High-RAM"},
                "auto_create": {"type": "bool", "required": False, "default": True, "description": "無活躍實例時是否自動建立"},
                "account": {"type": "str", "required": False, "default": "", "description": "指定帳號 email 或備註"}
            }
        },
        {
            "name": "colab_download_file",
            "description": "從 Google Colab VM 下載檔案或資料夾至本機工作區（local_path 留空預設存入當前工作區專案根目錄，方便後續用 file_read / read_image 檢視）。",
            "parameters": {
                "remote_path": {"type": "str", "required": True, "description": "Colab VM 來源路徑"},
                "local_path": {"type": "str", "required": False, "default": "", "description": "工作區目標路徑（限 WORKSPACE_DIR 內，留空存至當前專案根目錄）"},
                "session": {"type": "str", "required": False, "default": "", "description": "session 名稱或 endpoint"},
                "account": {"type": "str", "required": False, "default": "", "description": "指定帳號 email 或備註"}
            }
        },
        {
            "name": "colab_delete_file",
            "description": "刪除運行中 Google Colab VM 上的指定檔案。",
            "parameters": {
                "remote_path": {"type": "str", "required": True, "description": "Colab VM 上的檔案路徑"},
                "session": {"type": "str", "required": False, "default": "", "description": "session 名稱或 endpoint"},
                "account": {"type": "str", "required": False, "default": "", "description": "指定帳號 email 或備註"}
            }
        },
        {
            "name": "get_colab_web_url",
            "description": "取得可直接在瀏覽器附掛至現有運行中 Colab VM 的網頁連結（不會多開第二台 VM）。",
            "parameters": {
                "session": {"type": "str", "required": False, "default": "", "description": "session 名稱或 endpoint"},
                "account": {"type": "str", "required": False, "default": "", "description": "指定帳號 email 或備註"}
            }
        },
        {
            "name": "set_billing_day",
            "description": "設定 Colab 每月額度發放日 (1-31，0 清除) 與每月額度 (CU) 以計算續期倒數與 FIFO 到期額度。",
            "parameters": {
                "day_of_month": {"type": "int", "required": True, "description": "每月發放日 1-31（0 為清除）"},
                "monthly_grant_units": {"type": "int", "required": False, "default": 0, "description": "每月發放 CU 數（例如 Pro=100, AI Pro=200, Pro+=500）"},
                "account": {"type": "str", "required": False, "default": "", "description": "指定帳號 email 或備註"}
            }
        },
        {
            "name": "colab_run_async",
            "description": "在背景非同步執行耗時的 Google Colab 操作（run_colab_code、run_colab_shell、run_colab_notebook、install_colab_packages、create_colab_runtime、inspect_colab_runtime、colab_upload_file、colab_download_file、stop_colab_runtime、restart_colab_kernel），立即回傳 colab_* job_id 以避開 Cloudflare 60-100s 逾時/502。之後用 poll_job_status(job_id) 輪詢進度、kill_job(job_id) 中斷 kernel。",
            "parameters": {
                "tool": {"type": "str", "required": True, "description": "要背景執行的 Colab 工具名稱"},
                "args": {"type": "dict", "required": False, "default": {}, "description": "傳遞給該 Colab 工具的參數物件"},
                "timeout": {"type": "float", "required": False, "default": 900.0, "description": "背景任務逾時秒數（預設 900，上限 3600）"},
                "job_name": {"type": "str", "required": False, "default": "", "description": "自訂任務標籤名稱（選填）"}
            }
        }
    ]
}