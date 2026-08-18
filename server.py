from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import websocket
from fastmcp import FastMCP


SERVER_NAME = "Nik-Browser"
ROOTS_ENV = "MCP_BROWSER_ALLOWED_ROOTS"
DEFAULT_CDP_URL = os.environ.get("MCP_BROWSER_CDP_URL", "http://127.0.0.1:9333")
BASE_DIR = Path(__file__).resolve().parent
PROFILE_DIR = BASE_DIR / "browser-profile"
BROWSER_RUNTIME_DIR = BASE_DIR / "browser-runtime"
SCREENSHOT_DIR = BASE_DIR / "screenshots"
MAX_PAGE_TEXT = 60_000

mcp = FastMCP(SERVER_NAME)
_launched_processes: list[subprocess.Popen[Any]] = []


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def _allowed_roots() -> list[Path]:
    raw = os.environ.get(ROOTS_ENV, "")
    if raw.strip():
        roots = [Path(item.strip()).expanduser().resolve() for item in raw.split(";") if item.strip()]
    else:
        home = Path.home()
        roots = [home / "Desktop", home / "Documents", home / "Downloads"]
    return [root.resolve() for root in roots if root.exists()]


def _allowed_path(value: str, *, must_exist: bool = True) -> Path:
    path = Path(value).expanduser().resolve(strict=False)
    if must_exist and not path.exists():
        raise FileNotFoundError(f"Path does not exist: {path}")
    for root in _allowed_roots():
        try:
            path.relative_to(root)
            return path
        except ValueError:
            pass
    raise PermissionError(f"Path is outside {ROOTS_ENV}: {path}")


def _cdp_base(cdp_url: str) -> str:
    parsed = urllib.parse.urlparse(cdp_url.strip().rstrip("/"))
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("Only a local CDP endpoint (127.0.0.1/localhost) is allowed")
    if parsed.port is None:
        raise ValueError("CDP URL must include a port, for example http://127.0.0.1:9333")
    return cdp_url.strip().rstrip("/")


def _http_json(url: str, *, method: str = "GET", timeout: int = 5) -> Any:
    request = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _targets(cdp_url: str) -> list[dict[str, Any]]:
    data = _http_json(_cdp_base(cdp_url) + "/json")
    return [item for item in data if item.get("type") == "page"]


def _target(cdp_url: str, target_id: str = "") -> dict[str, Any]:
    pages = _targets(cdp_url)
    if not pages:
        raise RuntimeError("No browser tabs found")
    if target_id:
        for page in pages:
            if page.get("id") == target_id:
                return page
        raise ValueError(f"Unknown target_id: {target_id}")
    return pages[0]


def _cdp(command: str, params: dict[str, Any] | None = None, *, target_id: str = "", cdp_url: str = DEFAULT_CDP_URL, timeout: int = 15) -> Any:
    page = _target(cdp_url, target_id)
    socket_url = page.get("webSocketDebuggerUrl")
    if not socket_url:
        raise RuntimeError("The browser did not expose a WebSocket debugger URL")
    ws = websocket.create_connection(socket_url, timeout=timeout, suppress_origin=True)
    try:
        request_id = 1
        ws.send(json.dumps({"id": request_id, "method": command, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            reply = json.loads(ws.recv())
            if reply.get("id") != request_id:
                continue
            if "error" in reply:
                raise RuntimeError(f"CDP {command} failed: {reply['error']}")
            return reply.get("result", {})
        raise TimeoutError(f"CDP {command} timed out")
    finally:
        ws.close()

def _set_file_input_files(expression: str, files: list[str], *, target_id: str = "", cdp_url: str = DEFAULT_CDP_URL, timeout: int = 30) -> None:
    """Resolve a file input and attach files within one CDP session."""
    page = _target(cdp_url, target_id)
    socket_url = page.get("webSocketDebuggerUrl")
    if not socket_url:
        raise RuntimeError("The browser did not expose a WebSocket debugger URL")
    ws = websocket.create_connection(socket_url, timeout=timeout, suppress_origin=True)
    try:
        ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {"expression": expression, "returnByValue": False}}))
        object_id = ""
        while True:
            reply = json.loads(ws.recv())
            if reply.get("id") != 1:
                continue
            if "error" in reply:
                raise RuntimeError(f"CDP Runtime.evaluate failed: {reply['error']}")
            object_id = reply.get("result", {}).get("result", {}).get("objectId", "")
            break
        if not object_id:
            raise RuntimeError("File input ref could not be resolved")
        ws.send(json.dumps({"id": 2, "method": "DOM.setFileInputFiles", "params": {"files": files, "objectId": object_id}}))
        while True:
            reply = json.loads(ws.recv())
            if reply.get("id") != 2:
                continue
            if "error" in reply:
                raise RuntimeError(f"CDP DOM.setFileInputFiles failed: {reply['error']}")
            return
    finally:
        ws.close()

def _evaluate(expression: str, *, target_id: str = "", cdp_url: str = DEFAULT_CDP_URL, await_promise: bool = False) -> Any:
    result = _cdp(
        "Runtime.evaluate",
        {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": await_promise,
            "userGesture": True,
        },
        target_id=target_id,
        cdp_url=cdp_url,
    )
    value = result.get("result", {})
    if value.get("subtype") == "error":
        raise RuntimeError(value.get("description", "JavaScript evaluation failed"))
    return value.get("value")


def _wait_for_cdp(cdp_url: str, timeout: int = 20) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        try:
            return _http_json(_cdp_base(cdp_url) + "/json/version", timeout=2)
        except Exception as exc:  # browser needs a moment to start
            last_error = str(exc)
            time.sleep(0.25)
    raise RuntimeError(f"Browser did not expose CDP at {cdp_url}: {last_error}")


def _find_builtin_browser() -> Path:
    candidates = sorted(BROWSER_RUNTIME_DIR.rglob("chrome.exe"))
    candidates = [path for path in candidates if "headless" not in str(path).lower()]
    if not candidates:
        raise FileNotFoundError(
            "The private browser runtime is not installed. Call browser_install_runtime with confirm='INSTALL_BROWSER'."
        )
    return candidates[-1]


def _playwright_environment() -> dict[str, str]:
    env = os.environ.copy()
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(BROWSER_RUNTIME_DIR)
    env["PYTHONUTF8"] = "1"
    return env


@mcp.tool
def browser_install_runtime(confirm: str = "") -> str:
    """Download this MCP's private Chromium into browser-runtime. Requires confirm='INSTALL_BROWSER'."""
    if confirm != "INSTALL_BROWSER":
        raise PermissionError("Installation not confirmed. Set confirm='INSTALL_BROWSER'.")
    try:
        executable = _find_builtin_browser()
        return _json({"installed": True, "already_present": True, "executable": str(executable), "runtime_dir": str(BROWSER_RUNTIME_DIR)})
    except FileNotFoundError:
        pass

    BROWSER_RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    metadata = subprocess.run(
        [sys.executable, "-m", "playwright", "install", "--dry-run", "chromium"],
        cwd=str(BASE_DIR), env=_playwright_environment(), text=True,
        encoding="utf-8", errors="replace", capture_output=True, timeout=60, shell=False,
    )
    details = metadata.stdout + metadata.stderr
    match = re.search(r"Chrome for Testing ([0-9.]+) \(playwright chromium v([0-9]+)\)", details)
    if metadata.returncode or not match:
        raise RuntimeError("Could not determine the Chromium version from Playwright: " + details)
    version, build = match.groups()
    archive_dir = BROWSER_RUNTIME_DIR / "downloads"
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive = archive_dir / "chrome-win64.zip"
    destination = BROWSER_RUNTIME_DIR / f"chromium-{build}"
    url = f"https://storage.googleapis.com/chrome-for-testing-public/{version}/win64/chrome-win64.zip"
    curl = shutil.which("curl") or shutil.which("curl.exe")
    if not curl:
        raise FileNotFoundError("curl.exe was not found; install Chromium manually using the README command")
    downloaded = subprocess.run(
        [curl, "-L", "--retry", "20", "--retry-all-errors", "--retry-delay", "2", "--connect-timeout", "30", "--continue-at", "-", "--output", str(archive), url],
        cwd=str(BASE_DIR), text=True, encoding="utf-8", errors="replace",
        capture_output=True, timeout=1800, shell=False,
    )
    if downloaded.returncode:
        raise RuntimeError("Browser download failed: " + (downloaded.stderr or downloaded.stdout))
    destination.mkdir(parents=True, exist_ok=True)
    shutil.unpack_archive(str(archive), str(destination))
    archive.unlink(missing_ok=True)
    executable = _find_builtin_browser()
    return _json({"installed": True, "already_present": False, "executable": str(executable), "runtime_dir": str(BROWSER_RUNTIME_DIR)})

@mcp.tool
def browser_launch(url: str = "about:blank", port: int = 9333) -> str:
    """Launch this MCP's private Chromium with its own persistent profile."""
    port = int(port)
    if not 1024 <= port <= 65535:
        raise ValueError("port must be between 1024 and 65535")
    cdp_url = f"http://127.0.0.1:{port}"
    try:
        version = _wait_for_cdp(cdp_url, timeout=1)
        return _json({"status": "already_running", "cdp_url": cdp_url, "browser": version.get("Browser")})
    except RuntimeError:
        pass

    executable = _find_builtin_browser()
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    command = [
        str(executable),
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run",
        "--disable-default-apps",
        url,
    ]
    process = subprocess.Popen(
        command,
        cwd=str(BASE_DIR),
        env=_playwright_environment(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _launched_processes.append(process)
    version = _wait_for_cdp(cdp_url)
    return _json({"status": "launched", "engine": "private-chromium", "pid": process.pid, "cdp_url": cdp_url, "browser": version.get("Browser"), "profile": str(PROFILE_DIR)})

@mcp.tool
def browser_status(cdp_url: str = DEFAULT_CDP_URL) -> str:
    """Check the local browser connection and report its version and tabs."""
    try:
        version = _http_json(_cdp_base(cdp_url) + "/json/version")
        pages = _targets(cdp_url)
        return _json({"connected": True, "browser": version.get("Browser"), "protocol": version.get("Protocol-Version"), "tabs": len(pages)})
    except Exception as exc:
        return _json({"connected": False, "cdp_url": cdp_url, "error": str(exc)})


@mcp.tool
def browser_list_tabs(cdp_url: str = DEFAULT_CDP_URL) -> str:
    """List browser tabs. Use target_id from the result in subsequent calls."""
    return _json([{"target_id": p.get("id"), "title": p.get("title"), "url": p.get("url")} for p in _targets(cdp_url)])


@mcp.tool
def browser_open_tab(url: str = "about:blank", cdp_url: str = DEFAULT_CDP_URL) -> str:
    """Open a new tab and return its target_id."""
    encoded = urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%")
    return _json(_http_json(_cdp_base(cdp_url) + "/json/new?" + encoded, method="PUT"))


@mcp.tool
def browser_close_tab(target_id: str, cdp_url: str = DEFAULT_CDP_URL) -> str:
    """Close one tab by target_id."""
    return _json(_http_json(_cdp_base(cdp_url) + "/json/close/" + urllib.parse.quote(target_id), method="PUT"))


@mcp.tool
def browser_navigate(url: str, target_id: str = "", cdp_url: str = DEFAULT_CDP_URL) -> str:
    """Navigate a tab to an HTTP(S) URL."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https", "about"}:
        raise ValueError("Only http, https and about URLs are allowed")
    result = _cdp("Page.navigate", {"url": url}, target_id=target_id, cdp_url=cdp_url)
    return _json(result)


_SNAPSHOT_JS = r"""
(() => {
  const visible = e => { const r=e.getBoundingClientRect(), s=getComputedStyle(e); return r.width>0 && r.height>0 && s.visibility!=='hidden' && s.display!=='none'; };
  document.querySelectorAll('[data-nik-mcp-ref]').forEach(e => e.removeAttribute('data-nik-mcp-ref'));
  const selector='a,button,input,textarea,select,[role="button"],[role="link"],[contenteditable="true"]';
  const elements=[];
  [...document.querySelectorAll(selector)].filter(e => e.type==='file' || visible(e)).slice(0,300).forEach((e,i) => {
    const ref='e'+(i+1); e.setAttribute('data-nik-mcp-ref',ref);
    const label=(e.innerText||e.getAttribute('aria-label')||e.getAttribute('placeholder')||e.getAttribute('title')||e.value||'').trim().replace(/\s+/g,' ').slice(0,300);
    elements.push({ref,tag:e.tagName.toLowerCase(),type:e.getAttribute('type')||'',label,href:e.href||'',disabled:!!e.disabled});
  });
  return {title:document.title,url:location.href,text:(document.body?.innerText||'').slice(0,60000),elements};
})()
"""


@mcp.tool
def browser_snapshot(target_id: str = "", cdp_url: str = DEFAULT_CDP_URL) -> str:
    """Read the page text and visible interactive elements. Refresh after navigation or major page changes."""
    return _json(_evaluate(_SNAPSHOT_JS, target_id=target_id, cdp_url=cdp_url))


def _ref_expression(ref: str, action: str) -> str:
    if not re.fullmatch(r"e[1-9][0-9]{0,2}", ref):
        raise ValueError("Invalid ref; call browser_snapshot and use a returned ref")
    return f"(() => {{ const e=document.querySelector('[data-nik-mcp-ref={json.dumps(ref)}]'); if(!e) throw new Error('Ref expired; take a new snapshot'); {action} }})()"


@mcp.tool
def browser_click(ref: str, target_id: str = "", cdp_url: str = DEFAULT_CDP_URL) -> str:
    """Click an element ref returned by browser_snapshot."""
    result = _evaluate(_ref_expression(ref, "e.scrollIntoView({block:'center'}); e.click(); return true;"), target_id=target_id, cdp_url=cdp_url)
    return _json({"clicked": result, "ref": ref})


@mcp.tool
def browser_fill(ref: str, text: str, target_id: str = "", cdp_url: str = DEFAULT_CDP_URL) -> str:
    """Replace text in an input, textarea, select, or editable element."""
    encoded = json.dumps(text)
    action = f"e.focus(); if(e.isContentEditable) e.textContent={encoded}; else {{ const p=Object.getPrototypeOf(e); const s=Object.getOwnPropertyDescriptor(p,'value')?.set; if(s) s.call(e,{encoded}); else e.value={encoded}; }} e.dispatchEvent(new InputEvent('input',{{bubbles:true,inputType:'insertText',data:{encoded}}})); e.dispatchEvent(new Event('change',{{bubbles:true}})); return true;"
    result = _evaluate(_ref_expression(ref, action), target_id=target_id, cdp_url=cdp_url)
    return _json({"filled": result, "ref": ref})

@mcp.tool
def browser_select_option(ref: str, value: str, target_id: str = "", cdp_url: str = DEFAULT_CDP_URL) -> str:
    """Select an option in a select element by its value."""
    encoded = json.dumps(value)
    action = f"if(e.tagName!=='SELECT') throw new Error('Ref is not a select'); e.value={encoded}; e.dispatchEvent(new Event('input',{{bubbles:true}})); e.dispatchEvent(new Event('change',{{bubbles:true}})); return e.value;"
    selected = _evaluate(_ref_expression(ref, action), target_id=target_id, cdp_url=cdp_url)
    return _json({"ref": ref, "selected": selected})


@mcp.tool
def browser_set_checked(ref: str, checked: bool = True, target_id: str = "", cdp_url: str = DEFAULT_CDP_URL) -> str:
    """Set a checkbox or radio element to the requested state."""
    wanted = "true" if checked else "false"
    action = f"if(!['checkbox','radio'].includes(e.type)) throw new Error('Ref is not a checkbox or radio'); if(e.checked!=={wanted}) e.click(); return e.checked;"
    result = _evaluate(_ref_expression(ref, action), target_id=target_id, cdp_url=cdp_url)
    return _json({"ref": ref, "checked": result})

@mcp.tool
def browser_press_key(key: str, target_id: str = "", cdp_url: str = DEFAULT_CDP_URL) -> str:
    """Press a safe keyboard key such as Enter, Tab, Escape, ArrowDown or Backspace."""
    allowed = {"Enter", "Tab", "Escape", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Backspace", "Delete", "Home", "End", "PageUp", "PageDown"}
    if key not in allowed:
        raise ValueError(f"Unsupported key. Allowed: {', '.join(sorted(allowed))}")
    code = "\r" if key == "Enter" else ""
    for kind in ("keyDown", "keyUp"):
        _cdp("Input.dispatchKeyEvent", {"type": kind, "key": key, "text": code if kind == "keyDown" else ""}, target_id=target_id, cdp_url=cdp_url)
    return _json({"pressed": key})


@mcp.tool
def browser_screenshot(target_id: str = "", output_path: str = "", full_page: bool = True, cdp_url: str = DEFAULT_CDP_URL) -> str:
    """Save a PNG screenshot inside allowed local roots and return its path."""
    if output_path:
        destination = _allowed_path(output_path, must_exist=False)
    else:
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        destination = SCREENSHOT_DIR / f"page-{time.strftime('%Y%m%d-%H%M%S')}.png"
    if destination.suffix.lower() != ".png":
        raise ValueError("output_path must end with .png")
    destination.parent.mkdir(parents=True, exist_ok=True)
    params: dict[str, Any] = {"format": "png", "captureBeyondViewport": bool(full_page)}
    data = _cdp("Page.captureScreenshot", params, target_id=target_id, cdp_url=cdp_url).get("data", "")
    destination.write_bytes(base64.b64decode(data))
    return _json({"path": str(destination), "bytes": destination.stat().st_size})


@mcp.tool
def browser_upload_files(ref: str, paths: list[str], confirm_external_upload: bool = False, include_directory_contents: bool = True, target_id: str = "", cdp_url: str = DEFAULT_CDP_URL) -> str:
    """Attach files or folders to any site's file input. Supports GitHub, cloud drives and ordinary forms."""
    if not confirm_external_upload:
        raise PermissionError("External upload not confirmed. Review destination and set confirm_external_upload=true.")
    if not paths or len(paths) > 100:
        raise ValueError("Provide between 1 and 100 paths")
    requested = [_allowed_path(item) for item in paths]
    resolved: list[Path] = []
    ignored = {".git", ".venv", "venv", "node_modules", "__pycache__"}
    for item in requested:
        if item.is_file():
            resolved.append(item)
        elif item.is_dir() and include_directory_contents:
            resolved.extend(
                path for path in item.rglob("*")
                if path.is_file() and not any(part in ignored for part in path.relative_to(item).parts)
            )
        else:
            raise ValueError(f"Directory requires include_directory_contents=true: {item}")
    if not resolved:
        raise ValueError("No files found for upload")
    if len(resolved) > 2000:
        raise ValueError("Upload contains more than 2000 files; split it into smaller batches")
    sensitive = [str(path) for path in resolved if _SECRET_NAME_RE.search(path.name)]
    for path in resolved:
        try:
            if path.stat().st_size <= 1_000_000 and _SECRET_VALUE_RE.search(path.read_text(encoding="utf-8", errors="ignore")):
                sensitive.append(str(path))
        except OSError:
            pass
    if sensitive:
        raise PermissionError("Upload blocked: possible secrets found:\n" + "\n".join(sensitive[:30]))

    info = _evaluate(
        _ref_expression(ref, "if(e.type!=='file') throw new Error('Ref is not a file input'); return {directory:!!e.webkitdirectory,multiple:!!e.multiple};"),
        target_id=target_id,
        cdp_url=cdp_url,
    )
    cdp_paths = resolved
    if len(requested) == 1 and requested[0].is_dir() and info.get("directory"):
        cdp_paths = [requested[0]]
    elif len(resolved) > 1 and not info.get("multiple"):
        raise ValueError("This site accepts only one file in the selected input")

    expression = _ref_expression(ref, "return e;")
    _set_file_input_files(expression, [str(item) for item in cdp_paths], target_id=target_id, cdp_url=cdp_url)
    return _json({"attached_count": len(resolved), "attached": [str(item) for item in resolved[:100]], "list_truncated": len(resolved) > 100, "directory_mode": len(cdp_paths) == 1 and cdp_paths[0].is_dir(), "submit_required": True})

_SECRET_NAME_RE = re.compile(r"(^|/)(\.env($|\.)|id_rsa|id_ed25519|.*\.(pem|p12|pfx|key)|credentials\.json)$", re.I)
_SECRET_VALUE_RE = re.compile(r"(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|AKIA[0-9A-Z]{16}|-----BEGIN (RSA |OPENSSH |EC )?PRIVATE KEY-----)")


def _secret_findings(project: Path) -> list[str]:
    findings: list[str] = []
    ignored = {".git", ".venv", "venv", "node_modules", "__pycache__", "dist", "build"}
    for path in project.rglob("*"):
        if any(part in ignored for part in path.relative_to(project).parts) or not path.is_file():
            continue
        relative = path.relative_to(project).as_posix()
        if _SECRET_NAME_RE.search(relative):
            findings.append(f"sensitive filename: {relative}")
            continue
        try:
            if path.stat().st_size <= 1_000_000:
                text = path.read_text(encoding="utf-8", errors="ignore")
                if _SECRET_VALUE_RE.search(text):
                    findings.append(f"possible secret: {relative}")
        except OSError:
            pass
        if len(findings) >= 30:
            break
    return findings


def _run(command: list[str], cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, cwd=str(cwd), text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=timeout, shell=False)


@mcp.tool
def git_project_status(project_path: str) -> str:
    """Inspect a local project before publication and scan for common secrets."""
    project = _allowed_path(project_path)
    if not project.is_dir():
        raise ValueError("project_path must be a directory")
    git = shutil.which("git")
    if not git:
        raise FileNotFoundError("git.exe was not found")
    status = _run([git, "status", "--short", "--branch"], project) if (project / ".git").exists() else None
    return _json({
        "project": str(project),
        "is_git_repository": (project / ".git").is_dir(),
        "git_status": status.stdout.strip() if status else "not initialized",
        "secret_findings": _secret_findings(project),
        "allowed_roots": [str(p) for p in _allowed_roots()],
    })

def _find_gh() -> Path | None:
    located = shutil.which("gh")
    candidates = [Path(located)] if located else []
    candidates.append(Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "GitHub CLI/gh.exe")
    return next((path for path in candidates if path.is_file()), None)


@mcp.tool
def github_cli_status() -> str:
    """Check whether GitHub CLI is installed and logged in. Browser uploads do not require it."""
    gh = _find_gh()
    if not gh:
        return _json({"installed": False, "authenticated": False})
    result = subprocess.run([str(gh), "auth", "status"], text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=30, shell=False)
    return _json({"installed": True, "path": str(gh), "authenticated": result.returncode == 0, "details": (result.stdout + result.stderr).strip()})


@mcp.tool
def github_cli_install(confirm: str = "") -> str:
    """Install GitHub CLI with winget. Optional; requires confirm='INSTALL_GH'."""
    if confirm != "INSTALL_GH":
        raise PermissionError("Installation not confirmed. Set confirm='INSTALL_GH'.")
    winget = shutil.which("winget")
    if not winget:
        raise FileNotFoundError("winget.exe was not found; install GitHub CLI manually from https://cli.github.com/")
    result = subprocess.run(
        [winget, "install", "--id", "GitHub.cli", "--exact", "--source", "winget", "--accept-package-agreements", "--accept-source-agreements", "--silent"],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=600,
        shell=False,
    )
    if result.returncode:
        raise RuntimeError("GitHub CLI installation failed: " + (result.stderr or result.stdout))
    return _json({"installed": True, "next_step": "Run gh auth login once in PowerShell, or publish through the browser."})

@mcp.tool
def github_publish_project(project_path: str, repository_name: str, visibility: str = "private", description: str = "", commit_message: str = "Initial publication", confirm: str = "") -> str:
    """Create and push a GitHub repository with gh. Requires confirm='PUBLISH'; blocks common secrets."""
    if confirm != "PUBLISH":
        raise PermissionError("Publication not confirmed. Inspect git_project_status, then set confirm='PUBLISH'.")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", repository_name) or repository_name in {".", ".."}:
        raise ValueError("Invalid GitHub repository_name")
    visibility = visibility.lower().strip()
    if visibility not in {"private", "public"}:
        raise ValueError("visibility must be private or public")
    project = _allowed_path(project_path)
    if not project.is_dir():
        raise ValueError("project_path must be a directory")
    findings = _secret_findings(project)
    if findings:
        raise PermissionError("Publication blocked by secret scan:\n" + "\n".join(findings))
    git = shutil.which("git")
    gh_path = _find_gh()
    gh = str(gh_path) if gh_path else ""
    if not git or not gh_path:
        raise FileNotFoundError("git.exe and GitHub CLI (gh.exe) are required")
    auth = _run([gh, "auth", "status"], project)
    if auth.returncode:
        raise RuntimeError("GitHub CLI is not logged in. Run: gh auth login\n" + auth.stderr)
    if not (project / ".git").exists():
        init = _run([git, "init", "-b", "main"], project)
        if init.returncode:
            raise RuntimeError(init.stderr)
    add = _run([git, "add", "-A"], project)
    if add.returncode:
        raise RuntimeError(add.stderr)
    diff = _run([git, "diff", "--cached", "--quiet"], project)
    if diff.returncode == 1:
        commit = _run([git, "commit", "-m", commit_message], project)
        if commit.returncode:
            raise RuntimeError("Commit failed: " + commit.stderr)
    remote = _run([git, "remote", "get-url", "origin"], project)
    if remote.returncode == 0:
        raise RuntimeError(f"origin already exists: {remote.stdout.strip()}. Refusing to replace it automatically.")
    command = [gh, "repo", "create", repository_name, f"--{visibility}", "--source", str(project), "--remote", "origin", "--push"]
    if description.strip():
        command.extend(["--description", description.strip()])
    published = _run(command, project, timeout=300)
    if published.returncode:
        raise RuntimeError("GitHub publication failed: " + (published.stderr or published.stdout))
    url = published.stdout.strip().splitlines()[-1] if published.stdout.strip() else ""
    return _json({"published": True, "repository": repository_name, "visibility": visibility, "url": url})


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
