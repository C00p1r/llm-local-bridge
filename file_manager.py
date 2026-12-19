import ast
import base64
import io
import stat
import subprocess
from pathlib import Path
from typing import Optional
from config import WORKSPACE_DIR, resolve_scoped_path, get_scoped_workspace_dir

IMAGE_EXTENSIONS = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}

_DIRECT_PASS_MIME_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
_MAX_RAW_IMAGE_INPUT_BYTES = 50 * 1024 * 1024  # 50 MB safety cap
_MAX_ENCODED_IMAGE_BYTES = 3 * 1024 * 1024     # ~4 MB base64 cap for MCP payloads

def _resolve_and_guard(path: str = "") -> tuple[Path, Optional[dict]]:
    """根據當前 scoped project 解析目標路徑並實施沙盒邊界隔離防護"""
    target_path, base_scope = resolve_scoped_path(path)
    if not str(target_path).startswith(str(base_scope)):
        return target_path, {"status": "error", "output": f"[Bridge Security] Path traversal detected: 路徑超出當前工作專案邊界 ({base_scope})", "exit_code": -1}
    return target_path, None

def _ensure_writable(path_obj: Path):
    """嘗試解除 Docker root 產生的唯讀標記或修復權限"""
    try:
        if path_obj.exists():
            current_mode = path_obj.stat().st_mode
            path_obj.chmod(current_mode | stat.S_IWRITE | stat.S_IREAD)
    except Exception:
        pass

def validate_python_syntax(file_path: str, code_content: str) -> Optional[str]:
    """若為 .py 檔，檢查 Python AST 語法合法性，避免語法錯誤落地"""
    if file_path.endswith(".py"):
        try:
            ast.parse(code_content, filename=file_path)
        except SyntaxError as se:
            return f"[Bridge] Python 語法驗證失敗 (行 {se.lineno}, 列 {se.offset}): {se.msg}"
    return None

def write_workspace_file(path: str, content: str) -> dict:
    try:
        target_path, err = _resolve_and_guard(path)
        if err:
            return err
        
        normalized_content = content.replace("\r\n", "\n").replace("\r", "\n")
        
        syntax_err = validate_python_syntax(path, normalized_content)
        if syntax_err:
            return {"status": "error", "output": syntax_err, "exit_code": -1}

        target_path.parent.mkdir(parents=True, exist_ok=True)
        _ensure_writable(target_path)
        target_path.write_text(normalized_content, encoding='utf-8', newline='\n')
        return {"status": "success", "output": f"File {path} written successfully", "exit_code": 0}
    except PermissionError:
        return {"status": "error", "output": f"[Bridge] 檔案權限不足 (PermissionDenied): {path}，可能是 Docker root 鎖定，請檢查權限。", "exit_code": -1}
    except Exception as e:
        return {"status": "error", "output": f"[Bridge] Failed to write file: {str(e)}", "exit_code": -1}

def replace_file_content(path: str, target: str, replacement: str) -> dict:
    """
    局部精確替換檔案內容：
    1. 驗證路徑安全性。
    2. 檢查檔案是否存在。
    3. 嚴格唯一性驗證：target 必須在原檔中剛好出現 1 次。
    4. 換行符統一正規化為 \n。
    5. 若為 Python 檔，內建語法驗證防護 (AST parse)，失敗則不寫入。
    """
    try:
        target_path, err = _resolve_and_guard(path)
        if err:
            return err
        if not target_path.exists() or not target_path.is_file():
            return {"status": "error", "output": f"[Bridge] File not found: {path}", "exit_code": -1}

        raw_file_content = target_path.read_text(encoding='utf-8')
        norm_file = raw_file_content.replace("\r\n", "\n").replace("\r", "\n")
        norm_target = target.replace("\r\n", "\n").replace("\r", "\n")
        norm_replacement = replacement.replace("\r\n", "\n").replace("\r", "\n")

        occurrences = norm_file.count(norm_target)
        if occurrences == 0:
            return {
                "status": "error",
                "output": f"[Bridge] 替換目標不存在 (0 次相符)。請確認 target 與檔案內容完全吻合。",
                "exit_code": -1
            }
        if occurrences > 1:
            return {
                "status": "error",
                "output": f"[Bridge] 替換目標不具唯一性 (出現 {occurrences} 次)。請提供更多上下文以確保精確匹配。",
                "exit_code": -1
            }

        updated_content = norm_file.replace(norm_target, norm_replacement, 1)
        
        syntax_err = validate_python_syntax(path, updated_content)
        if syntax_err:
            return {"status": "error", "output": syntax_err, "exit_code": -1}

        _ensure_writable(target_path)
        target_path.write_text(updated_content, encoding='utf-8', newline='\n')
        return {
            "status": "success",
            "output": f"File {path} updated successfully via replace_content",
            "exit_code": 0
        }
    except PermissionError:
        return {"status": "error", "output": f"[Bridge] 檔案權限不足 (PermissionDenied): {path}，可能是 Docker root 鎖定。", "exit_code": -1}
    except Exception as e:
        return {"status": "error", "output": f"[Bridge] Failed to replace file content: {str(e)}", "exit_code": -1}

def read_workspace_file(path: str, start_line: Optional[int] = None, end_line: Optional[int] = None) -> dict:
    """
    結構化讀取工作區檔案，支援指定行號範圍並附帶行號。
    """
    try:
        target_path, err = _resolve_and_guard(path)
        if err:
            return err
        if not target_path.exists() or not target_path.is_file():
            return {"status": "error", "output": f"[Bridge] File not found: {path}", "exit_code": -1}

        if target_path.suffix.lower() in IMAGE_EXTENSIONS:
            return {
                "status": "error",
                "output": f"[Bridge] '{path}' 是圖片檔案，請改用 read_image(path='{path}') 工具以視覺方式檢視圖片內容。",
                "exit_code": -1,
            }

        raw_content = target_path.read_text(encoding='utf-8')
        lines = raw_content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        total_lines = len(lines)

        s_idx = max(1, start_line) if start_line is not None else 1
        e_idx = min(total_lines, end_line) if end_line is not None else total_lines

        if s_idx > total_lines:
            return {"status": "error", "output": f"[Bridge] start_line ({s_idx}) 超出檔案總行數 ({total_lines})", "exit_code": -1}
        if s_idx > e_idx:
            return {"status": "error", "output": f"[Bridge] start_line ({s_idx}) 大於 end_line ({e_idx})", "exit_code": -1}

        selected_lines = lines[s_idx - 1:e_idx]
        formatted_output = [f"{i:>4} | {line}" for i, line in enumerate(selected_lines, start=s_idx)]
        raw_selected_text = "\n".join(selected_lines)

        res_output = "\n".join(formatted_output)
        # 軟性阻力引導 (Soft Friction)：當全檔讀取超過 120 行且未設定行號區間時，提醒使用精準搜尋工具
        if start_line is None and end_line is None and total_lines > 120:
            res_output += f"\n\n[導航提醒] 該檔案共 {total_lines} 行。若您正在尋找特定函式/類別，請使用 find_definition(symbol='...')；若尋找特定邏輯或字串，請使用 grep_code(query='...')。"

        return {
            "status": "success",
            "total_lines": total_lines,
            "range": [s_idx, e_idx],
            "output": res_output,
            "raw_content": raw_selected_text,
            "exit_code": 0
        }
    except Exception as e:
        return {"status": "error", "output": f"[Bridge] Failed to read file: {str(e)}", "exit_code": -1}

def read_workspace_image(
    path: str,
    max_dimension: int = 1600,
    quality: int = 85,
) -> dict:
    """
    安全讀取工作區內的本地圖片，回傳 MCP ImageContent 所需的 base64 與 mime_type。
    支援自動依長邊縮放與壓縮以符合 MCP / Gemini Web 傳輸限制。
    """
    try:
        target_path, err = _resolve_and_guard(path)
        if err:
            return err
        try:
            _, base_scope = resolve_scoped_path("")
            target_path.relative_to(base_scope)
        except ValueError:
            return {
                "status": "error",
                "output": f"[Bridge Security] Path traversal detected: {path}",
                "exit_code": -1,
            }

        if not target_path.exists() or not target_path.is_file():
            return {"status": "error", "output": f"[Bridge] Image file not found: {path}", "exit_code": -1}

        suffix = target_path.suffix.lower()
        if suffix not in IMAGE_EXTENSIONS:
            supported = ", ".join(sorted(IMAGE_EXTENSIONS.keys()))
            return {
                "status": "error",
                "output": f"[Bridge] 不支援的圖片副檔名: '{suffix or '(無)'}'。支援格式: {supported}",
                "exit_code": -1,
            }

        raw_bytes = target_path.read_bytes()
        orig_size = len(raw_bytes)
        if orig_size == 0:
            return {"status": "error", "output": f"[Bridge] 圖片檔案為空: {path}", "exit_code": -1}
        if orig_size > _MAX_RAW_IMAGE_INPUT_BYTES:
            return {
                "status": "error",
                "output": f"[Bridge] 圖片檔案過大 ({orig_size / (1024 * 1024):.1f} MB，上限 {_MAX_RAW_IMAGE_INPUT_BYTES // (1024 * 1024)} MB): {path}",
                "exit_code": -1,
            }

        try:
            max_dim = max(0, int(max_dimension if max_dimension is not None else 1600))
        except Exception:
            max_dim = 1600
        try:
            q = max(1, min(95, int(quality if quality is not None else 85)))
        except Exception:
            q = 85

        try:
            from PIL import Image, ImageOps
        except ImportError:
            return {
                "status": "error",
                "output": "[Bridge] 缺少 Pillow 套件，無法驗證或處理圖片。請執行 pip install pillow。",
                "exit_code": -1,
            }

        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                img.load()
                orig_w, orig_h = img.size
                orig_fmt = (img.format or "").upper()
                mime_map = {
                    "PNG": "image/png",
                    "JPEG": "image/jpeg",
                    "JPG": "image/jpeg",
                    "WEBP": "image/webp",
                    "GIF": "image/gif",
                    "BMP": "image/bmp",
                    "TIFF": "image/tiff",
                }
                detected_mime = mime_map.get(orig_fmt, IMAGE_EXTENSIONS[suffix])
                needs_resize = max_dim > 0 and max(orig_w, orig_h) > max_dim
                can_passthrough = (
                    detected_mime in _DIRECT_PASS_MIME_TYPES
                    and not needs_resize
                    and orig_size <= _MAX_ENCODED_IMAGE_BYTES
                )

                if can_passthrough:
                    out_bytes = raw_bytes
                    out_mime = detected_mime
                    out_w, out_h = orig_w, orig_h
                    resized = False
                else:
                    worked = ImageOps.exif_transpose(img)
                    if max_dim > 0 and max(worked.size) > max_dim:
                        worked.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                        resized = True
                    else:
                        resized = False
                    out_w, out_h = worked.size

                    has_alpha = worked.mode in ("RGBA", "LA", "PA") or (
                        worked.mode == "P" and "transparency" in worked.info
                    )
                    out_bytes = b""
                    out_mime = "image/jpeg"

                    if has_alpha:
                        buf = io.BytesIO()
                        worked.save(buf, format="PNG", optimize=True)
                        candidate = buf.getvalue()
                        if len(candidate) <= _MAX_ENCODED_IMAGE_BYTES:
                            out_bytes = candidate
                            out_mime = "image/png"

                    if not out_bytes:
                        # Flatten alpha onto white background if JPEG fallback is needed
                        if has_alpha:
                            rgba = worked.convert("RGBA")
                            bg = Image.new("RGB", rgba.size, (255, 255, 255))
                            bg.paste(rgba, mask=rgba.split()[3])
                            rgb = bg
                        else:
                            rgb = worked.convert("RGB")

                        for attempt_q in (q, 75, 60, 45, 30):
                            if attempt_q > q:
                                continue
                            buf = io.BytesIO()
                            rgb.save(buf, format="JPEG", quality=attempt_q, optimize=True)
                            candidate = buf.getvalue()
                            out_bytes = candidate
                            out_mime = "image/jpeg"
                            if len(candidate) <= _MAX_ENCODED_IMAGE_BYTES:
                                break
        except Exception as img_err:
            return {
                "status": "error",
                "output": f"[Bridge] 無法解析圖片 '{path}': {img_err}",
                "exit_code": -1,
            }

        b64_data = base64.b64encode(out_bytes).decode("ascii")
        # Lightweight visual stats (runs in <5ms, helpful when MCP client strips ImageContent)
        stats_line = ""
        try:
            from PIL import ImageStat
            with Image.open(io.BytesIO(out_bytes)) as s_img:
                gray = s_img.convert("L")
                stat_obj = ImageStat.Stat(gray)
                mean_luma = stat_obj.mean[0]
                std_luma = stat_obj.stddev[0]
                ratio = round(orig_w / orig_h, 2) if orig_h else 0
                stats_line = (
                    f"\nStats: aspect={ratio}:1 | brightness={mean_luma:.1f}/255 | contrast_std={std_luma:.1f}"
                )
        except Exception:
            pass

        info_msg = (
            f"Image: {path}\n"
            f"Original: {orig_w}x{orig_h} ({orig_fmt or suffix}, {orig_size / 1024:.1f} KB)\n"
            f"Returned: {out_w}x{out_h} ({out_mime}, {len(out_bytes) / 1024:.1f} KB"
            f"{', resized' if resized else ''})"
            f"{stats_line}"
        )
        return {
            "status": "success",
            "output": info_msg,
            "images": [
                {
                    "data": b64_data,
                    "mime_type": out_mime,
                    "filename": target_path.name,
                }
            ],
            "exit_code": 0,
        }
    except Exception as e:
        return {"status": "error", "output": f"[Bridge] Failed to read image: {str(e)}", "exit_code": -1}


def get_workspace_git_diff(path: str = "") -> dict:
    """
    檢視工作區相對於 Git 的 diff。
    """
    try:
        target_path = (Path(WORKSPACE_DIR) / path).resolve() if path else Path(WORKSPACE_DIR).resolve()
        workspace_path = Path(WORKSPACE_DIR).resolve()
        if not str(target_path).startswith(str(workspace_path)):
            return {"status": "error", "output": "[Bridge] Path out of workspace", "exit_code": -1}

        if target_path.is_file():
            cwd_dir = target_path.parent
            cmd = ["git", "diff", "HEAD", "--", target_path.name]
        else:
            cwd_dir = target_path
            cmd = ["git", "diff", "HEAD"]

        res = subprocess.run(
            cmd,
            cwd=str(cwd_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10
        )
        stdout_text = (res.stdout or "").strip()
        stderr_text = (res.stderr or "").strip()
        if res.returncode == 0:
            return {
                "status": "success",
                "output": stdout_text or "[No Git Diffs - Working tree clean]",
                "exit_code": 0
            }
        else:
            return {
                "status": "error",
                "output": f"[Bridge] git diff 執行失敗: {stderr_text or 'Exit code ' + str(res.returncode)}",
                "exit_code": res.returncode
            }
    except FileNotFoundError:
        return {
            "status": "error",
            "output": "[Bridge] 系統未安裝 git CLI，無法執行 git diff。",
            "exit_code": -1
        }
    except Exception as e:
        return {"status": "error", "output": f"[Bridge] 取得 git diff 異常: {str(e)}", "exit_code": -1}
