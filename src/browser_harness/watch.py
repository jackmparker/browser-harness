"""Read-only live view of one agent's tab in the agent Chrome.

The user watches a worker test: the worker calls watch_url() (agent_helpers) after claim_tab()
and opens the URL in its own T3 Code preview pane. This server streams the tab with CDP
screencast (Page.startScreencast) as an MJPEG image to a small page.

- View only. The server answers GET requests only and sends nothing from the viewer to the tab.
- A tab is named by its agent session (BU_NAME and BU_CLIENT), not by its target id. The server
  reads the session's current tab from claim_tab()'s state file each time it connects. So the
  view comes back by itself after claim_tab() opens a new window, also after the watchdog
  restarts the agent Chrome.
- Frames run only while a viewer streams, at BU_WATCH_FPS (default 2) frames a second, and Chrome
  sends a frame only when the page changes. A T3 Code preview tab paints and reports "visible"
  also while its pane is closed, so the page cannot tell when the user looks. So the viewer
  streams only for 10 minutes after the user moves the mouse over it (or after it opens with
  ?live=1). Paused, it shows a still frame and gets a new one every 30 seconds.
- The dashboard (/) lists every session with a live tab in any agent Chrome, with its T3 Code
  thread title and ticket key, and shows the live view of the one the user clicks.
- One server for all agent Chromes, on 127.0.0.1:BU_WATCH_PORT (default 9290). watch_url()
  starts it when it does not answer.

Run: python -m browser_harness.watch
"""
import asyncio, base64, json, os, re, subprocess, sys, time, urllib.request, zlib
from pathlib import Path
from urllib.parse import parse_qs, urlparse

SERVER_ID = "browser-harness-watch 1"
PORT = int(os.environ.get("BU_WATCH_PORT", "9290"))
FPS = max(0.2, float(os.environ.get("BU_WATCH_FPS", "2")))
LOCK_ROOT = Path(os.environ.get("BU_WATCH_LOCK_ROOT", "/tmp/bu-tab-locks"))
RETRY = 2.0  # seconds between tries to reach the tab
_SAFE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
BOUNDARY = b"frame"


def target_of(name, client):
    """The tab this session claimed last, from claim_tab()'s state file, or None."""
    try:
        return json.loads((LOCK_ROOT / name / f"client-{client}.state").read_text()).get("targetId")
    except (OSError, ValueError, AttributeError):
        return None


def _page_list(port):
    """Chrome's page list, or None when the agent Chrome does not answer."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as r:
            return json.loads(r.read())
    except Exception:
        return None


def resolve(port, name, client, pages=None):
    """(state, page): state is live, no-tab (no claim, or its window is gone) or chrome-down."""
    tid = target_of(name, client)
    pages = _page_list(port) if pages is None else pages
    if pages is None:
        return "chrome-down", None
    if not tid:
        return "no-tab", None
    page = next((p for p in pages if p.get("id") == tid and p.get("type") == "page"), None)
    return ("live", page) if page else ("no-tab", None)


def _chrome_port(name, state):
    """The agent Chrome of a claim: from the state file, else from the daemon name as run.py makes it."""
    if isinstance(state.get("port"), int):
        return state["port"]
    if name == "agents":
        return 9333
    if name.startswith("agents-"):
        return 9400 + zlib.crc32(name[len("agents-"):].encode()) % 500
    return None


_titles = {}  # thread id -> (time, title)
TITLE_TTL = 60


def thread_title(thread):
    """The T3 Code thread's title, from `t3 thread show`, cached for a minute. None when unknown."""
    if not thread:
        return None
    hit = _titles.get(thread)
    if hit and time.time() - hit[0] < TITLE_TTL:
        return hit[1]
    cli = os.environ.get("T3CODE_CLI_PATH") or os.path.expanduser("~/.t3/bin/t3")
    title = hit[1] if hit else None
    try:
        out = subprocess.run([cli, "thread", "show", "--json", "--messages", "0", thread],
                             capture_output=True, text=True, timeout=8)
        title = json.loads(out.stdout)["thread"]["title"] or title
    except Exception:
        pass
    _titles[thread] = (time.time(), title)
    return title


def ticket_of(*texts):
    """'WORK-41282' from a worktree name such as aikit-work-41282-974c5b, or from a thread title."""
    for t in texts:
        if t and (m := re.search(r"\b([A-Za-z]+)-(\d{3,})\b", t)) and m.group(1).lower() not in ("wt", "pr", "aikit"):
            return f"{m.group(1).upper()}-{m.group(2)}"
    return None


_last_pages = {}  # port -> (time, page list): the last answer of each agent Chrome


def sessions(titles=True):
    """Every session that has a live tab now, in any agent Chrome."""
    claims = []
    for f in sorted(LOCK_ROOT.glob("*/client-*.state")):
        try:
            state = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        name, client = f.parent.name, f.name[len("client-"):-len(".state")]
        port = _chrome_port(name, state)
        if port and _SAFE.match(name) and _SAFE.match(client):
            claims.append((name, client, port, state))
    pages = {}
    for port in {c[2] for c in claims}:
        pages[port] = _page_list(port)
        if pages[port] is not None:
            _last_pages[port] = (time.time(), pages[port])
        elif port in _last_pages and time.time() - _last_pages[port][0] < 15:
            pages[port] = _last_pages[port][1]  # a busy Chrome (a page loading): keep its rows a moment
    out = []
    for name, client, port, state in claims:
        page = next((p for p in pages[port] or [] if p.get("id") == state.get("targetId") and p.get("type") == "page"), None)
        if not page:
            continue
        checkout = os.path.basename(state.get("checkout") or "") or (name[len("agents-"):] if name.startswith("agents-") else "main")
        title = thread_title(state.get("thread")) if titles else None
        out.append({"name": name, "client": client, "port": port, "thread": state.get("thread"),
                    "threadTitle": title, "ticket": ticket_of(checkout, title), "checkout": checkout,
                    "url": page.get("url"), "title": page.get("title"),
                    "view": f"/w/{name}/{client}?port={port}"})
    return out


class Screencast:
    """One CDP screencast per watched session, shared by all its viewers."""

    def __init__(self, port, name, client, connect=None):
        self.key = (port, name, client)
        self.viewers = set()  # one asyncio.Queue(maxsize=1) per viewer: only the newest frame waits
        self.last = None  # newest JPEG, so a new viewer sees the page at once
        self.task = None
        self._connect = connect

    def add(self, fresh=False):
        """A queue that gets each new frame. fresh: skip the last frame, which can be old."""
        q = asyncio.Queue(maxsize=1)
        self.viewers.add(q)
        if self.last and not fresh:
            q.put_nowait(self.last)
        if not self.task or self.task.done():
            self.task = asyncio.create_task(self._run())
        return q

    def remove(self, q):
        self.viewers.discard(q)

    def publish(self, jpeg):
        self.last = jpeg
        for q in list(self.viewers):
            if q.full():
                try: q.get_nowait()
                except asyncio.QueueEmpty: pass
            q.put_nowait(jpeg)

    async def _run(self):
        """Stream while anyone watches. Reconnects when the tab or the Chrome goes away."""
        port, name, client = self.key
        while self.viewers:
            state, page = await asyncio.to_thread(resolve, port, name, client)
            if state == "live" and page.get("webSocketDebuggerUrl"):
                try:
                    await self._stream(page["webSocketDebuggerUrl"])
                except Exception:
                    pass  # tab closed, Chrome restarted: try again below
            if self.viewers:
                await asyncio.sleep(RETRY)

    async def _stream(self, ws_url):
        if self._connect:
            connect = self._connect
        else:
            from websockets.asyncio.client import connect
        port, name, client = self.key
        async with connect(ws_url, max_size=32 * 2**20, open_timeout=5, ping_interval=None) as ws:
            await ws.send(json.dumps({"id": 1, "method": "Page.startScreencast", "params": {
                "format": "jpeg", "quality": 60, "maxWidth": 1280, "maxHeight": 1000, "everyNthFrame": 1}}))
            last_ack = 0.0
            try:
                while self.viewers:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=RETRY)
                    except asyncio.TimeoutError:
                        # A quiet page sends no frames. Check that the session still has this tab.
                        if target_of(name, client) != ws_url.rsplit("/", 1)[-1]:
                            return
                        continue
                    msg = json.loads(raw)
                    if msg.get("method") == "Page.screencastFrame":
                        p = msg["params"]
                        self.publish(base64.b64decode(p["data"]))
                        # Chrome sends the next frame only after the ack: a late ack caps the frame rate.
                        wait = last_ack + 1 / FPS - time.monotonic()
                        if wait > 0:
                            await asyncio.sleep(wait)
                        last_ack = time.monotonic()
                        await ws.send(json.dumps({"id": 2, "method": "Page.screencastFrameAck",
                                                  "params": {"sessionId": p["sessionId"]}}))
                    elif msg.get("method") in ("Inspector.detached", "Inspector.targetCrashed"):
                        return
            finally:
                try: await ws.send(json.dumps({"id": 3, "method": "Page.stopScreencast"}))
                except Exception: pass


_casts = {}


def _cast(port, name, client):
    key = (port, name, client)
    if key not in _casts:
        _casts[key] = Screencast(port, name, client)
    return _casts[key]


PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Live: %(label)s</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{color-scheme:dark}
html,body{margin:0;height:100%%;background:#111;color:#ddd;font:12px -apple-system,system-ui,sans-serif}
body{display:flex;flex-direction:column}
#bar{display:flex;gap:8px;align-items:center;padding:4px 8px;background:#1c1c1c;border-bottom:1px solid #333;white-space:nowrap;overflow:hidden}
#dot{width:8px;height:8px;border-radius:50%%;background:#777;flex:none}
#dot.live{background:#3c3}
#url{overflow:hidden;text-overflow:ellipsis;opacity:.8}
#tag{margin-left:auto;opacity:.6;flex:none}
#box{flex:1;position:relative;min-height:0}
#view{position:absolute;inset:0;width:100%%;height:100%%;object-fit:contain;pointer-events:none;user-select:none}
#pause{position:absolute;left:50%%;bottom:12px;transform:translateX(-50%%);background:#000c;padding:6px 10px;border-radius:6px;display:none}
#msg{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;font-size:14px;opacity:.8;text-align:center;padding:16px}
</style></head><body>
<div id="bar"><span id="dot"></span><span id="url">%(label)s</span><span id="tag">view only</span></div>
<div id="box"><img id="view" alt="" draggable="false"><div id="msg">Connecting...</div>
<div id="pause">Paused to save the agent Chrome. Move the mouse over this view to watch live.</div></div>
<script>
const Q = %(query)s, img = document.getElementById('view'), msg = document.getElementById('msg');
const dot = document.getElementById('dot'), url = document.getElementById('url'), pause = document.getElementById('pause');
const TEXT = {'no-tab': 'The agent has no tab open right now. The view comes back when it claims one.',
  'chrome-down': 'The agent Chrome is not answering (it may be restarting). Trying again...',
  'server-down': 'The live view server is not running. The worker starts it again with watch_url().'};
// Live for ACTIVE ms after mouse or key activity over this view (nothing goes to the agent's tab).
// A T3 preview tab paints while its pane is closed, so painting does not show that someone looks.
const ACTIVE = 10 * 60 * 1000, STILL = 30 * 1000;
let painted = performance.now(), active = location.search.includes('live=1') ? performance.now() : -1e12;
let streaming = false, lastStill = -1e12;
for (const ev of ['pointermove', 'pointerdown', 'wheel', 'keydown'])
  addEventListener(ev, () => { active = performance.now(); update(); }, {passive: true});
function tick() { painted = performance.now(); requestAnimationFrame(tick); }
function wanted() { const now = performance.now(); return now - active < ACTIVE && now - painted < 2000; }
function update() {
  const now = performance.now();
  pause.style.display = wanted() ? 'none' : 'block';
  if (wanted()) { if (!streaming) start(); return; }
  if (streaming) stop();
  if (now - lastStill > STILL && now - painted < 2000) { lastStill = now; img.src = '/frame' + Q + '&t=' + Date.now(); }
}
setInterval(update, 1000);
function start() { streaming = true; img.src = '/stream' + Q + '&t=' + Date.now(); }
function stop() { streaming = false; img.removeAttribute('src'); }
img.onerror = () => { if (streaming) { streaming = false; setTimeout(update, 2000); } };
async function info() {
  if (performance.now() - painted > 2000) return;
  let s;
  try { s = await (await fetch('/info' + Q, {cache: 'no-store'})).json(); } catch (e) { s = {state: 'server-down'}; }
  dot.className = s.state === 'live' ? 'live' : '';
  msg.textContent = TEXT[s.state] || '';
  msg.style.display = s.state === 'live' ? 'none' : 'flex';
  if (s.url) { url.textContent = (s.title ? s.title + '  ' : '') + s.url; url.title = s.url; }
}
img.onload = () => { if (dot.className === 'live') msg.style.display = 'none'; };
requestAnimationFrame(tick); update(); info(); setInterval(info, 3000);
</script></body></html>"""


DASHBOARD = """<!doctype html><html><head><meta charset="utf-8"><title>Agent tabs</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{color-scheme:dark}
html,body{margin:0;height:100%;background:#111;color:#ddd;font:13px -apple-system,system-ui,sans-serif}
body{display:flex}
#list{width:260px;flex:none;overflow:auto;border-right:1px solid #333;background:#181818}
#list h1{font-size:12px;font-weight:600;margin:0;padding:10px 12px;opacity:.7;text-transform:uppercase;letter-spacing:.04em}
.row{display:block;width:100%;text-align:left;border:0;background:none;color:inherit;padding:8px 12px;cursor:pointer;border-left:3px solid transparent;font:inherit}
.row:hover{background:#222}
.row.on{background:#262626;border-left-color:#fc3}
.t{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.k{color:#fc3;font-weight:600;margin-right:6px}
.u{opacity:.6;font-size:11px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin-top:2px}
#empty{padding:12px;opacity:.7}
#main{flex:1;position:relative;min-width:0}
#main iframe{position:absolute;inset:0;width:100%;height:100%;border:0}
#hint{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;opacity:.7;padding:16px;text-align:center}
@media (max-width:600px){body{flex-direction:column}#list{width:auto;max-height:40%;border-right:0;border-bottom:1px solid #333}}
</style></head><body>
<div id="list"><h1>Live agent tabs</h1><div id="rows"></div><div id="empty">No agent has a tab open right now.</div></div>
<div id="main"><div id="hint">Click a worker to watch its tab. View only.</div></div>
<script>
const rows = document.getElementById('rows'), empty = document.getElementById('empty'), main = document.getElementById('main');
let current = decodeURIComponent(location.hash.slice(1)) || null, frame = null;
function show(view) {
  current = view; history.replaceState(null, '', '#' + encodeURIComponent(view));
  if (!frame) { frame = document.createElement('iframe'); main.appendChild(frame); }
  frame.src = view + '&live=1';
  document.getElementById('hint').style.display = 'none';
  for (const b of rows.children) b.classList.toggle('on', b.dataset.view === view);
}
function row(s) {
  const b = document.createElement('button');
  b.className = 'row'; b.dataset.view = s.view; b.onclick = () => show(s.view);
  const t = document.createElement('div'); t.className = 't';
  if (s.ticket) { const k = document.createElement('span'); k.className = 'k'; k.textContent = s.ticket; t.appendChild(k); }
  t.appendChild(document.createTextNode(s.threadTitle || s.checkout + ' ' + s.client.slice(0, 8)));
  const u = document.createElement('div'); u.className = 'u'; u.textContent = s.url || '';
  b.title = (s.threadTitle || '') + '\\n' + (s.url || '');
  b.append(t, u); b.classList.toggle('on', s.view === current);
  return b;
}
async function load() {
  let list = [];
  try { list = await (await fetch('/sessions', {cache: 'no-store'})).json(); } catch (e) { empty.textContent = 'The live view server is not answering.'; }
  rows.replaceChildren(...list.map(row));
  empty.style.display = list.length ? 'none' : 'block';
  if (current && !frame && list.some(s => s.view === current)) show(current);
}
load(); setInterval(load, 5000);
</script></body></html>"""


def _parse(path):
    """'/w/<name>/<client>?port=N' -> (route, port, name, client), or None when it is not valid."""
    u = urlparse(path)
    parts = u.path.strip("/").split("/")
    if len(parts) != 3 or parts[0] not in ("w", "stream", "info", "frame"):
        return None
    route, name, client = parts
    try:
        port = int(parse_qs(u.query).get("port", ["9333"])[0])
    except ValueError:
        return None
    if not (_SAFE.match(name) and _SAFE.match(client) and 1 <= port <= 65535):
        return None
    return route, port, name, client


async def _reply(writer, status, ctype, body):
    head = f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n"
    writer.write(head.encode() + body)
    await writer.drain()


async def _handle(reader, writer):
    try:
        line = (await asyncio.wait_for(reader.readline(), 10)).decode("latin-1").split()
        while (await asyncio.wait_for(reader.readline(), 10)) not in (b"\r\n", b"\n", b""):
            pass
        if len(line) < 2 or line[0] != "GET":
            return await _reply(writer, "405 Method Not Allowed", "text/plain", b"view only\n")
        if line[1] == "/health":
            return await _reply(writer, "200 OK", "text/plain", SERVER_ID.encode())
        if line[1] == "/" or line[1].startswith("/?"):
            return await _reply(writer, "200 OK", "text/html; charset=utf-8", DASHBOARD.encode())
        if line[1] == "/sessions":
            body = json.dumps(await asyncio.to_thread(sessions)).encode()
            return await _reply(writer, "200 OK", "application/json", body)
        req = _parse(line[1])
        if not req:
            return await _reply(writer, "404 Not Found", "text/plain", b"not found\n")
        route, port, name, client = req
        query = f"/{name}/{client}?port={port}"
        if route == "w":
            label = f"{name} {client[:8]}"
            body = PAGE % {"label": label, "query": json.dumps(query)}
            return await _reply(writer, "200 OK", "text/html; charset=utf-8", body.encode())
        if route == "info":
            state, page = await asyncio.to_thread(resolve, port, name, client)
            body = {"state": state, "url": (page or {}).get("url"), "title": (page or {}).get("title")}
            return await _reply(writer, "200 OK", "application/json", json.dumps(body).encode())
        cast = _cast(port, name, client)
        if route == "frame":
            jpeg = await _one_frame(cast)
            if not jpeg:
                return await _reply(writer, "503 Service Unavailable", "text/plain", b"no frame\n")
            return await _reply(writer, "200 OK", "image/jpeg", jpeg)
        await _stream_to(reader, writer, cast)
    except (ConnectionError, asyncio.TimeoutError, asyncio.IncompleteReadError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def _one_frame(cast, timeout=4.0):
    """One current frame: the newest while a stream runs, else a short screencast for one frame."""
    if cast.last and cast.task and not cast.task.done():
        return cast.last
    q = cast.add(fresh=True)
    try:
        return await asyncio.wait_for(q.get(), timeout)
    except asyncio.TimeoutError:
        return cast.last  # a page that sent no frame in time: the last one, or None
    finally:
        cast.remove(q)


async def _stream_to(reader, writer, cast):
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=" + BOUNDARY +
                 b"\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n--" + BOUNDARY + b"\r\n")
    await writer.drain()
    q = cast.add()
    gone = asyncio.create_task(reader.read(1))  # ends when the viewer closes the connection
    try:
        while True:
            get = asyncio.create_task(q.get())
            await asyncio.wait({get, gone}, return_when=asyncio.FIRST_COMPLETED)
            if not get.done():
                get.cancel()
                return
            jpeg = get.result()
            # The boundary goes right after each frame: Chrome shows a part only when the next boundary comes.
            writer.write(b"Content-Type: image/jpeg\r\nContent-Length: " + str(len(jpeg)).encode() +
                         b"\r\n\r\n" + jpeg + b"\r\n--" + BOUNDARY + b"\r\n")
            await writer.drain()
    finally:
        gone.cancel()
        cast.remove(q)


async def serve(port=PORT, host="127.0.0.1"):
    server = await asyncio.start_server(_handle, host, port)
    async with server:
        await server.serve_forever()


def answering(port=PORT, timeout=1.0):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as r:
            return r.read().decode().startswith("browser-harness-watch")
    except Exception:
        return False


def ensure_server(port=PORT):
    """Start the server in the background when it does not answer. Raises when the port is taken."""
    if answering(port):
        return
    import socket, subprocess
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", port)) == 0:
            raise RuntimeError(f"watch: port {port} is in use by another program; set BU_WATCH_PORT")
    log = open(f"/tmp/bu-watch-{port}.log", "ab")
    src = str(Path(__file__).resolve().parent.parent)
    env = {**os.environ, "BU_WATCH_PORT": str(port), "PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", "")}
    subprocess.Popen([sys.executable, "-m", "browser_harness.watch"], stdin=subprocess.DEVNULL, stdout=log,
                     stderr=log, start_new_session=True, env=env, close_fds=True)
    for _ in range(30):
        if answering(port, 0.3):
            return
        time.sleep(0.1)
    raise RuntimeError(f"watch: the server did not start; see /tmp/bu-watch-{port}.log")


def url_for(name, client, chrome_port, port=PORT):
    return f"http://127.0.0.1:{port}/w/{name}/{client}?port={chrome_port}"


if __name__ == "__main__":
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
