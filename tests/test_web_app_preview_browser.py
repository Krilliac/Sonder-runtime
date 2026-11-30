"""Drive app/web/preview/sandbox.html in a real headless Chromium-family browser.

The page is served with the real ``SANDBOX_HEADERS`` next to a parent page that
iframes it with ``sandbox="allow-scripts"`` and posts run messages, the way the
Flutter client does.  Results are read over the DevTools protocol with a minimal stdlib
WebSocket client.  Skipped when no Chrome/Edge is installed.
"""
from __future__ import annotations

import base64
import functools
import http.server
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from sonder_runtime.interfaces.http import web_app

_SANDBOX = Path(__file__).resolve().parents[1] / "app" / "web" / "preview" / "sandbox.html"


def _find_browser() -> str | None:
    candidates = [os.environ.get("CHROME"), os.environ.get("CHROME_EXECUTABLE")]
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"),
                 os.environ.get("LOCALAPPDATA")):
        if base:
            candidates += [
                os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
                os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
            ]
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
                 "chrome", "msedge", "microsoft-edge"):
        candidates.append(shutil.which(name))
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


BROWSER = _find_browser()
pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Chrome/Edge found")

_PARENT = r"""<!doctype html><body><script>
var R = [];
function frame() {
  var f = document.createElement('iframe');
  f.setAttribute('sandbox', 'allow-scripts');
  f.src = '/sandbox.html';
  document.body.appendChild(f);
  return f;
}
function watch(name, f, onReady) {
  window.addEventListener('message', function (e) {
    if (e.source !== f.contentWindow) { return; }
    R.push({name: name, d: e.data});
    if (e.data && e.data.type === 'sonder-preview-ready') { onReady(f); }
  });
}
function run(f, lang, code) {
  f.contentWindow.postMessage({type: 'sonder-preview-run', lang: lang, code: code}, '*');
}
var html = frame(), twice = frame(), js = frame(), cookie = frame(), pdoc = frame(), sib = frame(),
    wheel = frame(), plain = frame(), prevjs = frame(), prevhtml = frame(), shadow = frame();
wheel.style.cssText = 'position:fixed;left:0;top:0;width:300px;height:200px;z-index:9;border:0';
[plain, prevjs, prevhtml].forEach(function (f, i) {
  f.style.cssText = 'position:fixed;left:320px;top:' + (i * 200) + 'px;width:300px;height:180px;' +
    'z-index:9;border:0';
});
watch('html', html, function (f) { run(f, 'html', '<p style="height:300px">hi</p>'); });
watch('twice', twice, function (f) {
  // An unsupported language consumes the one run without replacing the document, so
  // the page (and any listener left on it) survives for the second message.
  run(f, 'bogus', 'x');
  run(f, 'html', '<p style="height:400px">second-run</p>');
});
watch('js', js, function (f) { run(f, 'js', 'console.error("x"); throw new Error("boom")'); });
watch('cookie', cookie, function (f) {
  run(f, 'js', 'try { document.cookie; } catch (e) { throw new Error("cookie:" + e.name); }');
});
watch('pdoc', pdoc, function (f) {
  run(f, 'js', 'try { parent.document.title; } catch (e) { throw new Error("parent:" + e.name); }');
});
watch('wheel', wheel, function (f) {
  run(f, 'js', 'for (var i = 0; i < 200; i++) { console.log("line " + i); }');
});
// Short pages (nothing to scroll): input is forwarded unless the page handled it.
watch('plain', plain, function (f) { run(f, 'js', 'console.log("short")'); });
watch('prevjs', prevjs, function (f) {
  run(f, 'js', 'console.log("short"); ' +
    'window.addEventListener("keydown", function (e) { e.preventDefault(); ' +
    'parent.postMessage({type: "sonder-preview-error", message: "seen-key"}, "*"); }); ' +
    'window.addEventListener("wheel", function (e) { e.preventDefault(); }, {passive: false});');
});
watch('prevhtml', prevhtml, function (f) {
  run(f, 'html', '<body style="margin:0"><p style="margin:0">short</p><script>window.addEventListener("load", function () {' +
    'window.addEventListener("keydown", function (e) { e.preventDefault();' +
    'parent.postMessage({type: "sonder-preview-error", message: "seen-key"}, "*"); });' +
    'window.addEventListener("wheel", function (e) { e.preventDefault(); }, {passive: false});' +
    '});<\/script>');
});
// Shadow content inside a scrollable div: the div can still scroll, so nothing is forwarded.
shadow.style.cssText = 'position:fixed;left:640px;top:0;width:150px;height:180px;z-index:9;border:0';
watch('shadow', shadow, function (f) {
  run(f, 'js', 'var host = document.createElement("my-list"); ' +
    'host.attachShadow({mode: "open"}).innerHTML = "<div style=\\"height:300px\\">x</div>"; ' +
    'var box = document.createElement("div"); box.style.cssText = "height:100px;overflow:auto"; ' +
    'box.appendChild(host); document.body.appendChild(box);');
});
// A sibling frame (not the sandbox's parent) tries to run code in the last frame.
var sibling = document.createElement('iframe');
sibling.setAttribute('sandbox', 'allow-scripts');
sibling.srcdoc = '<script>var n=0,t=setInterval(function(){' +
  'parent.frames[5].postMessage({type:"sonder-preview-run",lang:"js",' +
  'code:"throw new Error(\\"from-sibling\\")"},"*");' +
  'if(++n>40){clearInterval(t);}},25);<\/script>';
document.body.appendChild(sibling);
watch('sib', sib, function (f) {
  setTimeout(function () { run(f, 'html', '<p>real</p>'); }, 600);
});
window.R = R;
</script></body>"""


def _handler(sandbox: bytes):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/":
                body, headers = _PARENT.encode(), [("Content-Type", "text/html; charset=utf-8")]
            elif self.path == "/sandbox.html":
                body = sandbox
                headers = [("Content-Type", "text/html; charset=utf-8"), *web_app.SANDBOX_HEADERS]
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


class _Cdp:
    """Just enough of a WebSocket client for DevTools: text frames, no extensions."""

    def __init__(self, url: str) -> None:
        match = re.fullmatch(r"ws://([^/:]+):(\d+)(/.*)", url)
        assert match, url
        self._sock = socket.create_connection((match.group(1), int(match.group(2))), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self._sock.sendall((
            f"GET {match.group(3)} HTTP/1.1\r\n"
            f"Host: {match.group(1)}:{match.group(2)}\r\n"
            f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self._sock.recv(1)
            assert chunk, "websocket handshake closed"
            head += chunk
        assert b" 101 " in head.split(b"\r\n", 1)[0], head
        self._next = 0

    def _read(self, count: int) -> bytes:
        data = b""
        while len(data) < count:
            chunk = self._sock.recv(count - len(data))
            assert chunk, "websocket closed"
            data += chunk
        return data

    def _message(self) -> str:
        payload = b""
        while True:
            first, second = self._read(2)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read(8))[0]
            payload += self._read(length)
            if first & 0x80:
                return payload.decode("utf-8")

    def call(self, method: str, **params) -> dict:
        self._next += 1
        body = json.dumps({"id": self._next, "method": method, "params": params}).encode()
        mask = os.urandom(4)
        header = bytes([0x81])
        if len(body) < 126:
            header += bytes([0x80 | len(body)])
        elif len(body) < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", len(body))
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", len(body))
        masked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(body))
        self._sock.sendall(header + mask + masked)
        while True:
            reply = json.loads(self._message())
            if reply.get("id") == self._next:
                return reply

    def close(self) -> None:
        self._sock.close()


def _drive_wheel_and_keys(cdp: "_Cdp") -> None:
    """Trusted wheel and key input over the 'wheel' frame (top-left, 300x200, 200 log lines).

    The frame's own document scrolls first; only input it cannot use is forwarded.
    """
    def messages(name: str = "wheel") -> list[dict]:
        reply = cdp.call("Runtime.evaluate", expression="JSON.stringify(window.R || [])",
                         returnByValue=True)
        return [m for m in json.loads(reply["result"]["result"]["value"]) if m["name"] == name]

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if any(m["d"].get("type") == "sonder-preview-size" and m["d"]["height"] >= 1000
               for m in messages()):
            break
        time.sleep(0.3)
    time.sleep(0.3)
    for _ in range(60):
        cdp.call("Input.dispatchMouseEvent", type="mouseWheel", x=50, y=50, deltaX=0, deltaY=100)
        time.sleep(0.03)
    time.sleep(0.5)
    for event_type in ("mousePressed", "mouseReleased"):
        cdp.call("Input.dispatchMouseEvent", type=event_type, x=50, y=50, button="left",
                 clickCount=1)
    for _ in range(5):
        cdp.call("Input.dispatchKeyEvent", type="rawKeyDown", key="ArrowDown", code="ArrowDown",
                 windowsVirtualKeyCode=40)
        cdp.call("Input.dispatchKeyEvent", type="keyUp", key="ArrowDown", code="ArrowDown",
                 windowsVirtualKeyCode=40)
        time.sleep(0.05)
    time.sleep(0.5)
    # Short pages at x=320.., y=0/200/400: click to focus, then 3 wheel steps and 3 ArrowDown.
    for name, top in (("plain", 0), ("prevjs", 200), ("prevhtml", 400)):
        end = time.monotonic() + 30
        while time.monotonic() < end and not any(
                m["d"].get("type") == "sonder-preview-size" for m in messages(name)):
            time.sleep(0.3)
        time.sleep(0.5)  # let a load listener in the page run
        x, y = 370, top + 50
        for event_type in ("mousePressed", "mouseReleased"):
            cdp.call("Input.dispatchMouseEvent", type=event_type, x=x, y=y, button="left",
                     clickCount=1)
        for _ in range(3):
            cdp.call("Input.dispatchMouseEvent", type="mouseWheel", x=x, y=y, deltaX=0,
                     deltaY=100)
            time.sleep(0.05)
        for _ in range(3):
            cdp.call("Input.dispatchKeyEvent", type="rawKeyDown", key="ArrowDown",
                     code="ArrowDown", windowsVirtualKeyCode=40)
            cdp.call("Input.dispatchKeyEvent", type="keyUp", key="ArrowDown", code="ArrowDown",
                     windowsVirtualKeyCode=40)
            time.sleep(0.05)
    # Shadow content inside a scrollable div (x=640.., y=0): wheel only.
    end = time.monotonic() + 30
    while time.monotonic() < end and not any(
            m["d"].get("type") == "sonder-preview-size" for m in messages("shadow")):
        time.sleep(0.3)
    time.sleep(0.5)
    for _ in range(3):
        cdp.call("Input.dispatchMouseEvent", type="mouseWheel", x=690, y=50, deltaX=0, deltaY=30)
        time.sleep(0.05)
    time.sleep(1.0)


@pytest.fixture(scope="module")
def results():
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(_handler(_SANDBOX.read_bytes())))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proc = None
    cdp = None
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
            proc = subprocess.Popen(
                [BROWSER, "--headless=new", "--disable-gpu", "--no-first-run",
                 "--disable-extensions", f"--user-data-dir={profile}",
                 "--remote-debugging-port=0", "about:blank"],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            port = None
            deadline = time.monotonic() + 60
            while port is None and time.monotonic() < deadline:
                line = proc.stderr.readline()
                if not line:
                    break
                found = re.search(r"ws://127\.0\.0\.1:(\d+)/", line)
                port = int(found.group(1)) if found else None
            assert port, "browser did not report a DevTools port"
            pages = []
            while not pages and time.monotonic() < deadline:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=10) as r:
                    pages = [t for t in json.load(r) if t.get("type") == "page"]
                time.sleep(0.2)
            cdp = _Cdp(pages[0]["webSocketDebuggerUrl"])
            cdp.call("Page.navigate", url=f"http://127.0.0.1:{server.server_address[1]}/")
            collected: list[dict] = []
            while time.monotonic() < deadline:
                time.sleep(0.5)
                reply = cdp.call("Runtime.evaluate", expression="JSON.stringify(window.R || [])",
                                 returnByValue=True)
                collected = json.loads(reply["result"]["result"].get("value", "[]"))
                if time.monotonic() > deadline - 50 and len(collected) >= 12:
                    break
                if sum(1 for m in collected if m["d"].get("type") == "sonder-preview-error") >= 3                         and any(m["name"] == "sib" and m["d"].get("type") == "sonder-preview-size"
                                for m in collected):
                    time.sleep(1.0)  # let a wrongly accepted second/sibling run show up
                    reply = cdp.call("Runtime.evaluate",
                                     expression="JSON.stringify(window.R || [])",
                                     returnByValue=True)
                    collected = json.loads(reply["result"]["result"]["value"])
                    break
            _drive_wheel_and_keys(cdp)
            reply = cdp.call("Runtime.evaluate", expression="JSON.stringify(window.R || [])",
                             returnByValue=True)
            collected = json.loads(reply["result"]["result"]["value"])
    finally:
        if cdp is not None:
            cdp.close()
        if proc is not None:
            proc.kill()
            proc.wait(timeout=30)
        server.shutdown()
    out: dict[str, list[dict]] = {}
    for item in collected:
        out.setdefault(item["name"], []).append(item["d"])
    return out


def _types(results, name):
    return [m.get("type") for m in results.get(name, [])]


def _errors(results, name):
    return [m["message"] for m in results.get(name, []) if m.get("type") == "sonder-preview-error"]


def test_every_frame_announces_ready(results):
    for name in ("html", "twice", "js", "cookie", "pdoc", "sib"):
        assert "sonder-preview-ready" in _types(results, name), name


def test_html_run_reports_a_size(results):
    sizes = [m["height"] for m in results["html"] if m.get("type") == "sonder-preview-size"]
    assert sizes and max(sizes) >= 300


def test_js_error_is_reported_as_preview_error(results):
    assert any("boom" in e for e in _errors(results, "js")), _errors(results, "js")


def test_second_run_message_is_ignored(results):
    assert any("Unsupported language" in e for e in _errors(results, "twice"))
    # The second (html) message would report a size if the one-run guard were missing. The
    # `consumed` flag and removeEventListener are redundant with each other: this test fails
    # only when both are removed (verified by mutation), not when either one alone is.
    assert "sonder-preview-size" not in _types(results, "twice")


def test_message_from_a_non_parent_source_is_ignored(results):
    assert not any("from-sibling" in e for e in _errors(results, "sib"))
    assert "sonder-preview-size" in _types(results, "sib")


def test_cookie_and_parent_document_access_throw(results):
    assert any("cookie:SecurityError" in e for e in _errors(results, "cookie"))
    assert any("parent:SecurityError" in e for e in _errors(results, "pdoc"))


def test_wheel_the_frame_cannot_use_is_forwarded_to_the_parent(results):
    # 60 wheel steps of 100px over a frame whose own document scrolls about 3400px: the
    # first ~35 are used by the frame, so only the rest may be forwarded.
    wheel = [m for m in results["wheel"] if m.get("type") == "sonder-preview-wheel"]
    assert wheel, results["wheel"]
    assert all(isinstance(m["dy"], (int, float)) and m["dy"] > 0 for m in wheel), wheel
    steps_forwarded_by_wheel = [m for m in wheel if m["dy"] == 100]
    assert 10 <= len(steps_forwarded_by_wheel) <= 40, len(steps_forwarded_by_wheel)


def test_scroll_keys_at_the_end_are_forwarded_with_the_key_step(results):
    keys = [m for m in results["wheel"] if m.get("type") == "sonder-preview-wheel" and m["dy"] == 40]
    assert len(keys) >= 3, results["wheel"]


def _wheel_msgs(results, name):
    return [m for m in results.get(name, []) if m.get("type") == "sonder-preview-wheel"]


def test_input_on_a_short_page_is_forwarded(results):
    # Control for the next two tests: with nothing to scroll and no handler, both the wheel
    # steps (100) and the key steps (40) reach the parent.
    sent = [m["dy"] for m in _wheel_msgs(results, "plain")]
    assert sent.count(100) >= 2 and sent.count(40) >= 2, sent


def test_input_the_page_handled_in_its_own_listener_is_not_forwarded(results):
    # The page's listener was added after the sandbox's own, so preventDefault() is only
    # visible once dispatch has finished.
    assert "seen-key" in _errors(results, "prevjs")  # the key did reach the page
    assert _wheel_msgs(results, "prevjs") == []


def test_listener_added_on_load_in_an_html_run_is_respected(results):
    assert "seen-key" in _errors(results, "prevhtml")  # the key did reach the page
    assert _wheel_msgs(results, "prevhtml") == []


def test_scrollable_ancestor_of_a_shadow_host_counts_as_scrollable(results):
    # The wheel lands on shadow content with no scroller of its own; its host sits in a div
    # that can still scroll, so the browser scrolls that div and nothing is forwarded.
    assert "sonder-preview-size" in _types(results, "shadow")
    assert _wheel_msgs(results, "shadow") == []
