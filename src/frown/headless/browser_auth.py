"""Zero-DevTools interactive browser popup for official Bandai Namco ID & Capy auth.

Uses the system's existing Microsoft Edge or Google Chrome in `--app=` window
mode with a tiny stdlib-only Chrome DevTools Protocol (CDP) WebSocket client.
Zero extra dependencies, zero user profile interference.

NEVER bypasses or auto-solves CAPTCHAs or logins:
  - `capture_capy_payload(capy_url)`: opens Bandai's official Capy page in a
    clean native window with `window.Unity.call` bridged back to Python. The
    user solves the puzzle manually and clicks OK; the callback payload is
    captured automatically and the window closes.
  - `capture_bnid_code(bnid_url)`: opens Bandai's official Namco ID login page
    in a clean native window. The user signs in manually; as soon as Bandai
    redirects to `https://dble.bn-ent.net/?code=...`, the OAuth code is
    captured automatically and the window closes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .auth import BNID_REDIRECT_URI, extract_bnid_code

CAPY_CONSOLE_PREFIX = "__FROWN_CAPY__:"
_UNITY_URI_RE = re.compile(r'unity:([A-Za-z0-9+/=_-]{20,})')

# Installed via Page.addScriptToEvaluateOnNewDocument before navigating to Capy URL
UNITY_BRIDGE_JS = f"""
(() => {{
  const emit = (msg) => {{
    try {{
      const s = typeof msg === 'string' ? msg : JSON.stringify(msg);
      window.__frownCapyPayload = s;
      console.debug({json.dumps(CAPY_CONSOLE_PREFIX)} + s);
    }} catch (e) {{}}
  }};
  window.Unity = {{ call: emit }};
  try {{
    window.webkit = window.webkit || {{}};
    window.webkit.messageHandlers = window.webkit.messageHandlers || {{}};
    window.webkit.messageHandlers.unityControl = {{ postMessage: emit }};
  }} catch (e) {{}}
}})();
"""


class BrowserAuthError(RuntimeError):
    """Raised when the browser popup cannot start or times out."""


class BrowserAuthCancelled(BrowserAuthError):
    """Raised when the user closes the auth window before finishing."""


def find_chromium_browser() -> str | None:
    """Locate an installed Edge or Chrome executable on Windows/macOS/Linux."""
    candidates: list[str] = []
    if os.name == "nt":
        env_dirs = [
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        rel_paths = [
            r"Microsoft\Edge\Application\msedge.exe",
            r"Google\Chrome\Application\chrome.exe",
            r"BraveSoftware\Brave-Browser\Application\brave.exe",
        ]
        for base in env_dirs:
            if not base:
                continue
            for rel in rel_paths:
                candidates.append(os.path.join(base, rel))
    else:
        candidates.extend(
            [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
            ]
        )

    for path in candidates:
        if path and os.path.isfile(path):
            return path

    for name in (
        "msedge",
        "microsoft-edge",
        "microsoft-edge-stable",
        "google-chrome",
        "google-chrome-stable",
        "chrome",
        "brave-browser",
        "brave-browser-stable",
        "brave",
        "chromium",
        "chromium-browser",
    ):
        found = shutil.which(name)
        if found:
            return found
    return None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def encode_ws_client_frame(text: str, *, opcode: int = 0x1, mask_key: bytes | None = None) -> bytes:
    """Build a single masked RFC 6455 client frame."""
    payload = text.encode("utf-8")
    mask = mask_key if mask_key is not None else secrets.token_bytes(4)
    length = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return bytes(header) + masked


class _SimpleCDPClient:
    """Minimal stdlib RFC 6455 WebSocket client for localhost Chrome DevTools Protocol."""

    def __init__(self, ws_url: str, *, timeout: float = 10.0):
        parsed = urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._buf = bytearray()
        self._next_id = 1

        ws_key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(req)

        # Read HTTP upgrade response headers
        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise BrowserAuthError("CDP WebSocket closed during handshake")
            self._buf.extend(chunk)
        hdr_end = self._buf.index(b"\r\n\r\n")
        hdr_text = bytes(self._buf[:hdr_end]).decode("latin1")
        del self._buf[: hdr_end + 4]
        if "101" not in hdr_text.splitlines()[0]:
            raise BrowserAuthError(f"CDP WebSocket handshake rejected: {hdr_text.splitlines()[0]}")

        expected = base64.b64encode(
            hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if expected not in hdr_text:
            raise BrowserAuthError("CDP WebSocket accept key mismatch")

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise EOFError("CDP WebSocket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def send_cmd(self, method: str, params: dict[str, Any] | None = None) -> int:
        cmd_id = self._next_id
        self._next_id += 1
        msg = {"id": cmd_id, "method": method}
        if params is not None:
            msg["params"] = params
        self._sock.sendall(encode_ws_client_frame(json.dumps(msg)))
        return cmd_id

    def recv_json(self, timeout: float = 0.5) -> dict[str, Any] | None:
        self._sock.settimeout(timeout)
        fragments: list[bytes] = []
        while True:
            try:
                hdr = self._read_exact(2)
            except socket.timeout:
                return None
            b0, b1 = hdr[0], hdr[1]
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else b""
            data = self._read_exact(length) if length else b""
            if masked:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))

            if opcode == 0x8:  # Close
                raise EOFError("CDP WebSocket closed by browser")
            if opcode == 0x9:  # Ping -> Pong
                self._sock.sendall(encode_ws_client_frame(data.decode("latin1"), opcode=0xA))
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x0, 0x1, 0x2):
                fragments.append(data)
                if fin:
                    raw = b"".join(fragments)
                    return json.loads(raw.decode("utf-8"))


def _wait_for_cdp_page_ws(port: int, *, timeout: float = 12.0) -> str:
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{port}/json/list"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                targets = json.loads(resp.read().decode("utf-8"))
            for t in targets:
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    return str(t["webSocketDebuggerUrl"])
        except Exception:
            pass
        time.sleep(0.15)
    raise BrowserAuthError("Timed out waiting for browser debug target")


def _launch_cdp_window(browser_exe: str, *, width: int = 520, height: int = 720) -> tuple[subprocess.Popen[Any], Path, _SimpleCDPClient]:
    port = _pick_free_port()
    profile_dir = Path(tempfile.mkdtemp(prefix="frown_auth_"))
    args = [
        browser_exe,
        "--app=data:text/html,<title>FROWN%20Auth</title><body style='background:#111;color:#eee;font-family:sans-serif;display:flex;align-items:center;justify-content:center;height:100vh'>Loading...</body>",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        f"--window-size={width},{height}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-background-networking",
    ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )
    try:
        ws_url = _wait_for_cdp_page_ws(port)
        cdp = _SimpleCDPClient(ws_url)
        return proc, profile_dir, cdp
    except Exception:
        _cleanup_window(proc, profile_dir, None)
        raise


def _cleanup_window(
    proc: subprocess.Popen[Any] | None,
    profile_dir: Path | None,
    cdp: _SimpleCDPClient | None,
) -> None:
    if cdp is not None:
        try:
            cdp.send_cmd("Browser.close")
        except Exception:
            pass
        cdp.close()
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    if profile_dir is not None:
        shutil.rmtree(profile_dir, ignore_errors=True)


def _extract_capy_from_text_or_url(text: str) -> str | None:
    """Extract base64 Capy payload from a `unity:<b64>` URI or post-solve HTML script."""
    if not text:
        return None
    m = _UNITY_URI_RE.search(text)
    if m:
        return m.group(1).strip()
    return None


def _extract_capy_from_cdp_event(msg: dict[str, Any]) -> str | None:
    """Return Capy payload from CDP console bridge or `unity:<b64>` navigation events."""
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "Runtime.consoleAPICalled":
        for arg in params.get("args") or []:
            val = arg.get("value")
            if isinstance(val, str) and val.startswith(CAPY_CONSOLE_PREFIX):
                payload = val[len(CAPY_CONSOLE_PREFIX) :].strip()
                if payload:
                    return payload
    elif method == "Network.requestWillBeSent":
        url = str((params.get("request") or {}).get("url") or "")
        return _extract_capy_from_text_or_url(url)
    elif method == "Page.frameRequestedNavigation":
        return _extract_capy_from_text_or_url(str(params.get("url") or ""))
    elif method == "Page.frameNavigated":
        return _extract_capy_from_text_or_url(str((params.get("frame") or {}).get("url") or ""))
    return None


def _extract_bnid_code_from_url(url: str, redirect_prefix: str = BNID_REDIRECT_URI) -> str | None:
    if not url:
        return None
    prefix = redirect_prefix.rstrip("/")
    if (url.startswith(prefix + "/") or url.startswith(prefix + "?")) and "code=" in url:
        try:
            return extract_bnid_code(url)
        except ValueError:
            return None
    return None


def capture_capy_payload(capy_url: str, *, timeout: float = 300.0) -> str:
    """Open Bandai's official Capy page in a clean popup window and capture `Unity.call` automatically."""
    browser = find_chromium_browser()
    if not browser:
        raise BrowserAuthError("No Edge or Chrome browser found for popup auth")

    proc, profile_dir, cdp = _launch_cdp_window(browser, width=520, height=720)
    try:
        cdp.send_cmd("Page.enable")
        cdp.send_cmd("Network.enable")
        cdp.send_cmd("Runtime.enable")
        cdp.send_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": UNITY_BRIDGE_JS})
        cdp.send_cmd("Page.navigate", {"url": capy_url})

        deadline = time.monotonic() + timeout
        last_poll = 0.0
        poll_cmd_id: int | None = None

        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise BrowserAuthCancelled("Capy verification window was closed before completing.")
            try:
                msg = cdp.recv_json(timeout=0.35)
            except EOFError:
                raise BrowserAuthCancelled("Capy verification window was closed before completing.")

            if msg is not None:
                payload = _extract_capy_from_cdp_event(msg)
                if payload:
                    return payload
                if poll_cmd_id is not None and msg.get("id") == poll_cmd_id:
                    val = (((msg.get("result") or {}).get("result")) or {}).get("value")
                    if isinstance(val, str) and val.strip():
                        # Either direct __frownCapyPayload or `unity:<b64>` found in post-solve script
                        extracted = _extract_capy_from_text_or_url(val) or val.strip()
                        return extracted
                    poll_cmd_id = None

            now = time.monotonic()
            if now - last_poll >= 0.45 and poll_cmd_id is None:
                poll_cmd_id = cdp.send_cmd(
                    "Runtime.evaluate",
                    {
                        "expression": (
                            "(function(){"
                            "if (window.__frownCapyPayload) return window.__frownCapyPayload;"
                            "var html = document.documentElement ? document.documentElement.innerHTML : '';"
                            "var m = html.match(/unity:([A-Za-z0-9+\\/=_-]{20,})/);"
                            "return m ? 'unity:' + m[1] : '';"
                            "})()"
                        ),
                        "returnByValue": True,
                    },
                )
                last_poll = now

        raise BrowserAuthError("Timed out waiting for Capy verification to complete.")
    finally:
        _cleanup_window(proc, profile_dir, cdp)


def capture_bnid_code(bnid_url: str, *, redirect_prefix: str = BNID_REDIRECT_URI, timeout: float = 600.0) -> str:
    """Open Bandai Namco ID official login in a clean popup window and capture the redirect `code`."""
    browser = find_chromium_browser()
    if not browser:
        raise BrowserAuthError("No Edge or Chrome browser found for popup auth")

    proc, profile_dir, cdp = _launch_cdp_window(browser, width=540, height=760)
    try:
        cdp.send_cmd("Page.enable")
        cdp.send_cmd("Network.enable")
        cdp.send_cmd("Runtime.enable")
        cdp.send_cmd("Page.navigate", {"url": bnid_url})

        deadline = time.monotonic() + timeout
        last_poll = 0.0
        poll_cmd_id: int | None = None

        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise BrowserAuthCancelled("Bandai Namco ID login window was closed before completing.")
            try:
                msg = cdp.recv_json(timeout=0.35)
            except EOFError:
                raise BrowserAuthCancelled("Bandai Namco ID login window was closed before completing.")

            if msg is not None:
                method = msg.get("method")
                params = msg.get("params") or {}
                candidate_url = ""
                if method == "Page.frameNavigated":
                    candidate_url = str((params.get("frame") or {}).get("url") or "")
                elif method == "Page.navigatedWithinDocument":
                    candidate_url = str(params.get("url") or "")
                elif method == "Network.requestWillBeSent":
                    candidate_url = str((params.get("request") or {}).get("url") or "")
                elif poll_cmd_id is not None and msg.get("id") == poll_cmd_id:
                    candidate_url = str((((msg.get("result") or {}).get("result")) or {}).get("value") or "")
                    poll_cmd_id = None

                code = _extract_bnid_code_from_url(candidate_url, redirect_prefix=redirect_prefix)
                if code:
                    return code

            now = time.monotonic()
            if now - last_poll >= 0.6 and poll_cmd_id is None:
                poll_cmd_id = cdp.send_cmd(
                    "Runtime.evaluate",
                    {"expression": "window.location.href || ''", "returnByValue": True},
                )
                last_poll = now

        raise BrowserAuthError("Timed out waiting for Bandai Namco ID login.")
    finally:
        _cleanup_window(proc, profile_dir, cdp)
