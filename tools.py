"""atlas / tools.py -- 工具注册表与执行（M1：17 个工具）。
对应 Atlas OS 的 tools.py + core.tools + core.process_safety + core.memory（工具化）。
文件类工具一律限制在 WORKSPACE 内；记忆工具通过 set_memory_backend() 注入 store。
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

WORKSPACE = Path(os.environ.get("ATLAS_WORKSPACE", Path(__file__).resolve().parent / "workspace")).resolve()
WORKSPACE.mkdir(parents=True, exist_ok=True)

# 只给「出网工具」用的代理（Clash 等）；模型调用路径不受影响
HTTP_PROXY = os.environ.get("ATLAS_HTTP_PROXY") or None

MAX_BYTES = 256 * 1024
MAX_OUTPUT = 16 * 1024
SHELL_TIMEOUT = 20
PY_TIMEOUT = 20
SHELL_DENY = re.compile(
    r"(?:^|[\s;&|()])(?:"
    r"rm\s+(?:-[^\s]+\s+)+/[^\s]*|"          # rm -rf /, rm -fr /etc, sudo rm -rf /
    r"mkfs(?:\s|$)|dd\s+if=|shutdown(?:\s|$)|reboot(?:\s|$)|"
    r":\(\)\s*\{|sudo\s+su(?:\s|$)|"
    r"chmod\s+-R\s+777\s+/[^\s]*"
    r")"
)

# 记忆后端由 app.py 注入（避免 tools 反过来 import store 形成环）
_MEM_SAVE = None
_MEM_RECALL = None


def set_memory_backend(save_fn, recall_fn):
    global _MEM_SAVE, _MEM_RECALL
    _MEM_SAVE, _MEM_RECALL = save_fn, recall_fn


def _resolve(rel: str) -> Path:
    p = Path(rel).expanduser()
    p = (WORKSPACE / p).resolve() if not p.is_absolute() else p.resolve()
    if p != WORKSPACE and WORKSPACE not in p.parents:
        raise ValueError(f"路径越界（仅允许 workspace 内）: {rel}")
    return p


def _clip(s: str, n: int = MAX_OUTPUT) -> str:
    return s if len(s) <= n else s[:n] + f"\n...[截断，共 {len(s)} 字符]"


# ---------- 文件 ----------
def t_read_file(path: str, start: int = 1, lines: int = 200) -> str:
    p = _resolve(path)
    if not p.is_file():
        return f"ERROR: 文件不存在: {path}"
    if p.stat().st_size > MAX_BYTES:
        return f"ERROR: 文件过大（>{MAX_BYTES} 字节），改用 read_document 或 run_shell 分片"
    text = p.read_text(encoding="utf-8", errors="replace").splitlines()
    chunk = text[start - 1: start - 1 + lines]
    return "\n".join(f"{i + start:5d}| {ln}" for i, ln in enumerate(chunk)) or "(空文件)"


def t_write_file(path: str, content: str) -> str:
    p = _resolve(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return f"OK: 已写入 {p.relative_to(WORKSPACE)}（{len(content)} 字符）"


def t_edit_file(path: str, old: str, new: str, replace_all: bool = False) -> str:
    p = _resolve(path)
    if not p.is_file():
        return f"ERROR: 文件不存在: {path}"
    text = p.read_text(encoding="utf-8")
    n = text.count(old)
    if n == 0:
        return "ERROR: 未找到待替换的原文（old_string 必须逐字匹配，含缩进）"
    if n > 1 and not replace_all:
        return f"ERROR: 原文出现 {n} 次，需 replace_all=true 或给出更长的唯一片段"
    p.write_text(text.replace(old, new, -1 if replace_all else 1), encoding="utf-8")
    return f"OK: 替换 {n if replace_all else 1} 处，文件 {p.relative_to(WORKSPACE)}"


def t_list_dir(path: str = ".") -> str:
    p = _resolve(path)
    if not p.is_dir():
        return f"ERROR: 目录不存在: {path}"
    rows = []
    for e in sorted(p.iterdir()):
        rows.append(f"{'d' if e.is_dir() else '-'} {e.name}" + ("" if e.is_dir() else f"  {e.stat().st_size}B"))
    return "\n".join(rows[:200]) or "(空目录)"


def t_make_dir(path: str) -> str:
    p = _resolve(path)
    p.mkdir(parents=True, exist_ok=True)
    return f"OK: 目录就绪 {p.relative_to(WORKSPACE)}"


def t_delete_path(path: str) -> str:
    p = _resolve(path)
    if p == WORKSPACE:
        return "ERROR: 拒绝删除 workspace 根目录"
    if not p.exists():
        return f"ERROR: 不存在: {path}"
    if p.is_dir():
        shutil.rmtree(p)
        return f"OK: 已删除目录 {p.relative_to(WORKSPACE)}"
    p.unlink()
    return f"OK: 已删除文件 {p.relative_to(WORKSPACE)}"


def t_move_path(src: str, dst: str) -> str:
    a, b = _resolve(src), _resolve(dst)
    if not a.exists():
        return f"ERROR: 源不存在: {src}"
    b.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(a), str(b))
    return f"OK: {a.relative_to(WORKSPACE)} -> {b.relative_to(WORKSPACE)}"


def t_copy_path(src: str, dst: str) -> str:
    a, b = _resolve(src), _resolve(dst)
    if not a.exists():
        return f"ERROR: 源不存在: {src}"
    b.parent.mkdir(parents=True, exist_ok=True)
    (shutil.copytree if a.is_dir() else shutil.copy2)(str(a), str(b))
    return f"OK: 已复制到 {b.relative_to(WORKSPACE)}"


def t_search_files(pattern: str, path: str = ".", max_hits: int = 30) -> str:
    root = _resolve(path)
    rg = shutil.which("rg")
    if rg:
        try:
            out = subprocess.run([rg, "-n", "--no-heading", "-m", str(max_hits), pattern, str(root)],
                                 capture_output=True, text=True, timeout=SHELL_TIMEOUT).stdout
            return _clip(out.strip() or "(无匹配)")
        except subprocess.SubprocessError:
            pass
    hits, rx = [], re.compile(pattern)
    for f in root.rglob("*"):
        if not f.is_file() or f.stat().st_size > MAX_BYTES:
            continue
        try:
            for i, ln in enumerate(f.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                if rx.search(ln):
                    hits.append(f"{f.relative_to(WORKSPACE)}:{i}: {ln.strip()[:200]}")
                    if len(hits) >= max_hits:
                        return _clip("\n".join(hits))
        except OSError:
            continue
    return _clip("\n".join(hits) or "(无匹配)")


# ---------- 执行 ----------
def t_run_shell(command: str) -> str:
    if SHELL_DENY.search(command):
        return "ERROR: 命中危险命令黑名单（对应 core.process_safety）"
    try:
        r = subprocess.run(command, shell=True, cwd=str(WORKSPACE), capture_output=True,
                           text=True, timeout=SHELL_TIMEOUT)
        return _clip(f"exit={r.returncode}\n--- stdout ---\n{r.stdout}\n--- stderr ---\n{r.stderr}")
    except subprocess.TimeoutExpired:
        return f"ERROR: 命令超时（>{SHELL_TIMEOUT}s）"


def t_run_python(code: str) -> str:
    try:
        # 用当前解释器（venv 里的那个），否则 pip 装的依赖在 system python 下不可见
        r = subprocess.run([sys.executable, "-c", code], cwd=str(WORKSPACE), capture_output=True,
                           text=True, timeout=PY_TIMEOUT)
        return _clip(f"exit={r.returncode}\n--- stdout ---\n{r.stdout}\n--- stderr ---\n{r.stderr}")
    except subprocess.TimeoutExpired:
        return f"ERROR: Python 超时（>{PY_TIMEOUT}s）"


def _bypass_proxy(url: str) -> bool:
    """回环/内网/局域网一律不走代理（否则本机端口会被 Clash 回 502）。"""
    m = re.match(r"^https?://([^/:]+)", url or "")
    if not m:
        return True
    host = m.group(1).lower()
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return True
    for pre in ("192.168.", "10.", "172.16.", "172.17.", "172.18.", "172.19.", "172.2",
                "172.30.", "172.31.", "100.64.", "169.254."):
        if host.startswith(pre):
            return True
    return False


def _web_client(url: str = ""):
    import httpx
    kw = {"timeout": 25, "follow_redirects": True,
          "headers": {
              "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                             "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
              "Accept-Language": "en-US,en;q=0.9"}}
    if HTTP_PROXY and not _bypass_proxy(url):
        kw["proxy"] = HTTP_PROXY
    return httpx.Client(**kw)


# ---------- 网络 ----------
def t_fetch_url(url: str, max_chars: int = 4000) -> str:
    if not re.match(r"^https?://", url):
        return "ERROR: 仅支持 http/https"
    try:
        import httpx
        with _web_client(url) as c:
            r = c.get(url)
        body = r.text
        title = ""
        m = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
        if m:
            title = re.sub(r"\s+", " ", m.group(1)).strip()
        text = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", body)
        text = re.sub(r"(?s)<[^>]+>", " ", text)
        text = re.sub(r"&nbsp;?", " ", text)
        text = re.sub(r"\s{2,}", " ", text).strip()
        return _clip(f"HTTP {r.status_code}  {url}\ntitle: {title}\n\n{text[:max_chars]}", max_chars + 400)
    except Exception as e:
        return f"ERROR: 抓取失败 {type(e).__name__}: {e}"


def t_web_search(query: str, max_results: int = 5) -> str:
    """经 r.jina.ai 服务端渲染抓 DuckDuckGo 结果（绕开 DDG 的 202 挑战 / Bing 的空 feed）。

    需要 ATLAS_HTTP_PROXY 指向可用代理；失败时如实返回 ERROR，不编造结果。
    """
    from urllib.parse import quote, parse_qs, urlparse
    target = "https://r.jina.ai/https://duckduckgo.com/html/?q=" + quote(query)
    try:
        with _web_client(target) as c:
            r = c.get(target)
        if r.status_code != 200:
            return (f"ERROR: 搜索不可用（HTTP {r.status_code}；r.jina.ai 对同一来源有速率限制）。"
                    "请改用 fetch_url 直接抓已知站点，或用 run_shell 执行 curl，不要反复重试同一查询。")
        lines = r.text.splitlines()
        out = []
        for i, ln in enumerate(lines):
            m = re.match(r"^##\s*\[(.*?)\]\((.*?)\)", ln.strip())
            if not m:
                continue
            title, url = m.group(1).strip(), m.group(2).strip()
            if "uddg=" in url:                      # DDG 跳转链接 → 还原真实地址
                qs = parse_qs(urlparse(url).query)
                if "uddg" in qs:
                    url = qs["uddg"][0]
            if not url.startswith("http") or "duckduckgo.com" in url:
                continue
            snippet = ""
            for nxt in lines[i + 1:i + 5]:
                s = nxt.strip()
                if s and not s.startswith(("[", "!", "##", "|")):
                    snippet = re.sub(r"\s+", " ", s)[:160]
                    break
            title = re.sub(r"\*\*|__", "", title)
            out.append(f"- {title}\n  {url}\n  {snippet}")
            if len(out) >= max_results:
                break
        return _clip("\n".join(out)) if out else "ERROR: 未解析到结果（页面结构可能变了）"
    except Exception as e:
        return f"ERROR: 搜索不可用 {type(e).__name__}: {e}"


# ---------- 文档 ----------
def t_read_document(path: str, max_chars: int = 6000) -> str:
    p = _resolve(path)
    if not p.is_file():
        return f"ERROR: 文件不存在: {path}"
    ext = p.suffix.lower()
    try:
        if ext in (".txt", ".md", ".json", ".csv", ".yaml", ".yml", ".log", ".ini", ".sh", ".py", ".js", ".html"):
            return _clip(p.read_text(encoding="utf-8", errors="replace")[:max_chars])
        if ext == ".pdf":
            from pypdf import PdfReader
            rd = PdfReader(str(p))
            txt = "\n".join((pg.extract_text() or "") for pg in rd.pages)
            return _clip(f"[pdf {len(rd.pages)} 页]\n" + txt[:max_chars])
        if ext == ".docx":
            import docx
            d = docx.Document(str(p))
            txt = "\n".join(x.text for x in d.paragraphs if x.text.strip())
            for t in d.tables:
                for row in t.rows:
                    txt += "\n| " + " | ".join(c.text.strip() for c in row.cells)
            return _clip(txt[:max_chars])
        if ext == ".xlsx":
            import openpyxl
            wb = openpyxl.load_workbook(str(p), read_only=True, data_only=True)
            out = []
            for ws in wb.worksheets[:3]:
                out.append(f"## sheet {ws.title} ({ws.max_row}x{ws.max_column})")
                for i, row in enumerate(ws.iter_rows(values_only=True)):
                    if i >= 40:
                        break
                    out.append(" | ".join("" if v is None else str(v) for v in row))
            return _clip("\n".join(out)[:max_chars])
        return f"ERROR: 不支持的文档类型 {ext}（支持 pdf/docx/xlsx/纯文本）"
    except ImportError as e:
        return f"ERROR: 缺依赖 {e.name}（在 venv 里 pip install pypdf python-docx openpyxl）"
    except Exception as e:
        return f"ERROR: 读取失败 {type(e).__name__}: {e}"


# ---------- 系统 ----------
def t_system_info() -> str:
    def sh(cmd, timeout=8):
        try:
            return subprocess.run(cmd, shell=True, capture_output=True, text=True,
                                  timeout=timeout).stdout.strip()
        except Exception:
            return ""
    parts = [
        "uname: " + sh("uname -srm"),
        "uptime: " + sh("uptime -p || uptime"),
        "disk: " + sh("df -h / | tail -1"),
        "mem: " + sh("free -h | head -2 | tail -1"),
        "top cpu: " + sh("ps -eo pcpu,pmem,comm --sort=-pcpu | head -6").replace("\n", " / "),
    ]
    return _clip("\n".join(parts))


# ---------- 记忆 ----------
def t_memory_save(text: str, kind: str = "fact") -> str:
    if _MEM_SAVE is None:
        return "ERROR: 记忆后端未初始化"
    _MEM_SAVE(text, kind)
    return f"OK: 已记住（{kind}）：{text[:120]}"


def t_memory_search(query: str, limit: int = 5) -> str:
    if _MEM_RECALL is None:
        return "ERROR: 记忆后端未初始化"
    hits = _MEM_RECALL(query, limit)
    return _clip("\n".join(f"- {h}" for h in hits) or "(没有相关记忆)")


# ---------- 注册表 ----------
def _fn(name, desc, props=None, required=None):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props or {}, "required": required or []}}}


TOOLS = [
    _fn("read_file", "读取 workspace 内文本文件（带行号）",
        {"path": {"type": "string"}, "start": {"type": "integer"}, "lines": {"type": "integer"}}, ["path"]),
    _fn("write_file", "写入/覆盖 workspace 内文本文件",
        {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
    _fn("edit_file", "把文件里的某段原文替换成新内容（逐字匹配，适合精确改代码）",
        {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"},
         "replace_all": {"type": "boolean"}}, ["path", "old", "new"]),
    _fn("list_dir", "列出 workspace 内目录", {"path": {"type": "string"}}, []),
    _fn("make_dir", "创建目录", {"path": {"type": "string"}}, ["path"]),
    _fn("delete_path", "删除 workspace 内的文件或目录（不可恢复）", {"path": {"type": "string"}}, ["path"]),
    _fn("move_path", "移动/重命名文件或目录",
        {"src": {"type": "string"}, "dst": {"type": "string"}}, ["src", "dst"]),
    _fn("copy_path", "复制文件或目录",
        {"src": {"type": "string"}, "dst": {"type": "string"}}, ["src", "dst"]),
    _fn("search_files", "在 workspace 内按正则搜索（优先 ripgrep）",
        {"pattern": {"type": "string"}, "path": {"type": "string"}}, ["pattern"]),
    _fn("run_shell", "在 workspace 内执行 shell 命令（20s 超时 + 危险命令拦截）",
        {"command": {"type": "string"}}, ["command"]),
    _fn("run_python", "用 python3 执行一段代码（20s 超时）", {"code": {"type": "string"}}, ["code"]),
    _fn("fetch_url", "抓取网页并抽取正文（去掉标签）", {"url": {"type": "string"}}, ["url"]),
    _fn("web_search", "网络搜索（DuckDuckGo HTML 端点）", {"query": {"type": "string"}}, ["query"]),
    _fn("read_document", "读取 pdf/docx/xlsx/纯文本 的内容",
        {"path": {"type": "string"}, "max_chars": {"type": "integer"}}, ["path"]),
    _fn("system_info", "查看本机 CPU/内存/磁盘/进程概况", {}, []),
    _fn("memory_save", "把值得长期记住的事写入记忆",
        {"text": {"type": "string"}, "kind": {"type": "string"}}, ["text"]),
    _fn("memory_search", "按关键词检索长期记忆", {"query": {"type": "string"}}, ["query"]),
]

_IMPL = {
    "read_file": t_read_file, "write_file": t_write_file, "edit_file": t_edit_file,
    "list_dir": t_list_dir, "make_dir": t_make_dir, "delete_path": t_delete_path,
    "move_path": t_move_path, "copy_path": t_copy_path, "search_files": t_search_files,
    "run_shell": t_run_shell, "run_python": t_run_python, "fetch_url": t_fetch_url,
    "web_search": t_web_search, "read_document": t_read_document, "system_info": t_system_info,
    "memory_save": t_memory_save, "memory_search": t_memory_search,
}


def run_tool(name: str, args: dict) -> str:
    fn = _IMPL.get(name)
    if not fn:
        return f"ERROR: 未知工具 {name}"
    try:
        return fn(**(args or {}))
    except TypeError as e:
        return f"ERROR: 参数不匹配: {e}"
    except ValueError as e:
        return f"ERROR: {e}"
    except Exception as e:
        return f"ERROR: {type(e).__name__}: {e}"