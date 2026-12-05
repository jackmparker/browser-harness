import asyncio, json, time

import pytest

from browser_harness import watch


@pytest.fixture
def locks(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "LOCK_ROOT", tmp_path)
    (tmp_path / "agents").mkdir()

    def claim(client, target_id):
        (tmp_path / "agents" / f"client-{client}.state").write_text(json.dumps({"targetId": target_id, "owned": True}))
    return claim


# --- which tab a session watches ---

def test_resolve_follows_the_sessions_current_claim(locks):
    pages = [{"id": "T1", "type": "page", "url": "https://a/"}, {"id": "T2", "type": "page", "url": "https://b/"}]
    locks("s1", "T1")
    assert watch.resolve(9333, "agents", "s1", pages)[1]["url"] == "https://a/"
    locks("s1", "T2")  # a new claim_tab() window, for example after an agent Chrome restart
    assert watch.resolve(9333, "agents", "s1", pages)[1]["url"] == "https://b/"


def test_resolve_states(locks):
    assert watch.resolve(9333, "agents", "s1", [])[0] == "no-tab"  # never claimed, or released
    locks("s1", "GONE")
    assert watch.resolve(9333, "agents", "s1", [{"id": "T1", "type": "page"}])[0] == "no-tab"
    # a worker target with the same id is not a tab
    assert watch.resolve(9333, "agents", "s1", [{"id": "GONE", "type": "service_worker"}])[0] == "no-tab"
    assert watch.resolve(1, "agents", "s1")[0] == "chrome-down"  # nothing answers on port 1


def test_parse_rejects_names_that_could_leave_the_lock_folder():
    assert watch._parse("/w/agents/abc-1_2?port=9400") == ("w", 9400, "agents", "abc-1_2")
    for bad in ("/w/../etc?port=9333", "/w/agents/..%2Fx?port=9333", "/w/agents/a.b?port=9333",
                "/w/agents/a?port=nope", "/w/agents/a?port=70000", "/x/agents/a", "/w/agents"):
        assert watch._parse(bad) is None, bad


# --- the screencast against a fake page connection ---

class FakePage:
    """A CDP page connection: sends `frames` screencast frames, records what the server sends."""
    def __init__(self, frames, close_after=False):
        self.frames, self.close_after, self.sent, self.ack_times = list(frames), close_after, [], []
        self.starts = []  # the params of each Page.startScreencast
        self.inbox = asyncio.Queue()

    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False

    async def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg["method"])
        if msg["method"] == "Page.startScreencast":
            self.starts.append(msg["params"])
        if msg["method"] == "Page.screencastFrameAck":
            self.ack_times.append(time.monotonic())
        if msg["method"] in ("Page.startScreencast", "Page.screencastFrameAck"):
            if self.frames:
                data = self.frames.pop(0)
                await self.inbox.put(json.dumps({"method": "Page.screencastFrame", "params": {
                    "data": __import__("base64").b64encode(data).decode(), "sessionId": 1}}))
            elif self.close_after:
                await self.inbox.put(None)

    async def recv(self):
        item = await self.inbox.get()
        if item is None:
            raise ConnectionError("tab closed")
        return item


def _run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


def test_frames_reach_the_viewer_and_acks_cap_the_frame_rate(locks, monkeypatch):
    locks("s1", "T1")
    monkeypatch.setattr(watch, "FPS", 10.0)
    monkeypatch.setattr(watch, "_page_list", lambda port: [{"id": "T1", "type": "page", "webSocketDebuggerUrl": "ws://x/devtools/page/T1"}])
    page = FakePage([b"f1", b"f2", b"f3", b"f4"])

    async def go():
        cast = watch.Screencast(9333, "agents", "s1", connect=lambda *a, **k: page)
        q = cast.add()
        got = [await q.get() for _ in range(4)]
        cast.remove(q)
        await asyncio.wait_for(cast.task, 5)
        return got
    assert _run(go()) == [b"f1", b"f2", b"f3", b"f4"]
    gaps = [b - a for a, b in zip(page.ack_times, page.ack_times[1:])]
    assert gaps and min(gaps) >= 0.09  # 10 frames a second at most
    assert page.sent[-1] == "Page.stopScreencast"  # no frames once the last viewer left


def test_stream_comes_back_after_the_tab_goes_away(locks, monkeypatch):
    locks("s1", "T1")
    monkeypatch.setattr(watch, "RETRY", 0.05)
    monkeypatch.setattr(watch, "_page_list", lambda port: [{"id": "T1", "type": "page", "webSocketDebuggerUrl": "ws://x/devtools/page/T1"}])
    pages = [FakePage([b"before"], close_after=True), FakePage([b"after"])]

    async def go():
        cast = watch.Screencast(9333, "agents", "s1", connect=lambda *a, **k: pages.pop(0))
        q = cast.add()
        got = [await q.get(), await q.get()]
        cast.remove(q)
        return got
    assert _run(go()) == [b"before", b"after"]


def test_frame_size_follows_the_viewer_and_is_capped():
    assert watch.frame_size("/stream/agents/s1?port=9333&w=1000&h=700") == (1024, 704)
    assert watch.frame_size("/stream/agents/s1?port=9333&w=9000&h=9000") == watch.MAX_SIZE
    assert watch.frame_size("/stream/agents/s1?port=9333") == watch.DEFAULT_SIZE
    assert watch.frame_size("/stream/agents/s1?port=9333&w=x&h=1") == watch.DEFAULT_SIZE


def test_a_bigger_viewer_restarts_the_screencast_at_its_size(locks, monkeypatch):
    locks("s1", "T1")
    monkeypatch.setattr(watch, "RETRY", 0.05)
    monkeypatch.setattr(watch, "_page_list", lambda port: [{"id": "T1", "type": "page", "webSocketDebuggerUrl": "ws://x/devtools/page/T1"}])
    pages = [FakePage([b"small"]), FakePage([b"big"])]
    used = list(pages)

    async def go():
        cast = watch.Screencast(9333, "agents", "s1", connect=lambda *a, **k: pages.pop(0))
        q1 = cast.add(size=(640, 448))
        assert await q1.get() == b"small"
        q2 = cast.add(fresh=True, size=(1600, 1024))
        got = await q2.get()
        cast.remove(q1); cast.remove(q2)
        return got
    assert _run(go()) == b"big"
    assert (used[0].starts[0]["maxWidth"], used[0].starts[0]["maxHeight"]) == (640, 448)
    assert (used[1].starts[0]["maxWidth"], used[1].starts[0]["maxHeight"]) == (1600, 1024)
    assert used[1].starts[0]["quality"] == watch.QUALITY


def test_no_viewer_means_no_connection_to_the_chrome(locks, monkeypatch):
    locks("s1", "T1")
    opened = []
    monkeypatch.setattr(watch, "_page_list", lambda port: [{"id": "T1", "type": "page", "webSocketDebuggerUrl": "ws://x"}])

    async def go():
        watch.Screencast(9333, "agents", "s1", connect=lambda *a, **k: opened.append(1) or FakePage([]))
        await asyncio.sleep(0.1)
    _run(go())
    assert opened == []


# --- the HTTP server is view only ---

async def _http(port, raw):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(raw)
    await w.drain()
    data = await r.read()
    w.close()
    return data


def test_server_answers_only_get(locks):
    async def go():
        server = await asyncio.start_server(watch._handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            post = await _http(port, b"POST /w/agents/s1?port=9333 HTTP/1.1\r\nContent-Length: 0\r\n\r\n")
            health = await _http(port, b"GET /health HTTP/1.1\r\n\r\n")
            page = await _http(port, b"GET /w/agents/s1?port=9333 HTTP/1.1\r\n\r\n")
        finally:
            server.close()
        return post, health, page
    post, health, page = _run(go())
    assert post.startswith(b"HTTP/1.1 405")
    assert health.endswith(watch.SERVER_ID.encode())
    assert b"/agents/s1?port=9333" in page and b"pointer-events:none" in page


def test_ensure_server_refuses_a_port_another_program_holds():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        with pytest.raises(RuntimeError, match="in use by another program"):
            watch.ensure_server(s.getsockname()[1])


# --- the dashboard list ---

def test_sessions_lists_only_claims_whose_tab_is_live(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "LOCK_ROOT", tmp_path)
    monkeypatch.setattr(watch, "_last_pages", {})
    monkeypatch.setattr(watch, "thread_title", lambda t: {"th-1": "Start WORK-41282 grid fix"}.get(t))
    for name, client, state in [
        ("agents-aikit-work-41282-974c5b", "a", {"targetId": "T1", "port": 9401, "thread": "th-1"}),
        ("agents-aikit-work-41282-974c5b", "b", {"targetId": "GONE", "port": 9401}),  # released window
        ("agents", "c", {"targetId": "T9"}),  # an older claim: port from the daemon name
        ("agents-down", "d", {"targetId": "T5", "port": 9402}),  # its Chrome does not answer
    ]:
        (tmp_path / name).mkdir(exist_ok=True)
        (tmp_path / name / f"client-{client}.state").write_text(json.dumps(state))
    lists = {9401: [{"id": "T1", "type": "page", "url": "https://x/"}], 9333: [{"id": "T9", "type": "page", "url": "https://y/"}]}
    monkeypatch.setattr(watch, "_page_list", lambda port: lists.get(port))
    got = {s["client"]: s for s in watch.sessions()}
    assert sorted(got) == ["a", "c"]
    assert got["a"]["ticket"] == "WORK-41282" and got["a"]["threadTitle"] == "Start WORK-41282 grid fix"
    assert got["a"]["view"] == "/w/agents-aikit-work-41282-974c5b/a?port=9401" and got["a"]["short"] == "41282"
    assert got["c"]["port"] == 9333 and got["c"]["checkout"] == "main"


def test_a_busy_chrome_keeps_its_rows_for_a_moment(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "LOCK_ROOT", tmp_path)
    monkeypatch.setattr(watch, "_last_pages", {})
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "client-a.state").write_text(json.dumps({"targetId": "T1", "port": 9333}))
    answers = [[{"id": "T1", "type": "page"}], None]
    monkeypatch.setattr(watch, "_page_list", lambda port: answers.pop(0))
    assert len(watch.sessions(titles=False)) == 1
    assert len(watch.sessions(titles=False)) == 1  # no answer this time (a page loading): same rows


def test_ticket_key_from_worktree_or_title():
    assert watch.ticket_of("aikit-work-41282-974c5b") == "WORK-41282"
    assert watch.ticket_of("aikit-live-view-e10458", "Fix TAG-1234 now") == "TAG-1234"
    assert watch.ticket_of("main", "wt-123 pr-9622-check") is None


def test_short_label_is_ticket_digits_else_title_initials():
    assert watch.short_label("WORK-41548", "Start WORK-41548 grid fix") == "41548"
    assert watch.short_label(None, "Live view strip for the dashboard") == "LVS"
    assert watch.short_label(None, "Fix the tabs") == "T"
    assert watch.short_label(None, None, "main") == "MA"


def test_dashboard_is_the_strip_and_layout_list_brings_back_the_old_list(locks):
    async def go():
        server = await asyncio.start_server(watch._handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            strip = await _http(port, b"GET / HTTP/1.1\r\n\r\n")
            listed = await _http(port, b"GET /?layout=list HTTP/1.1\r\n\r\n")
        finally:
            server.close()
        return strip, listed
    strip, listed = _run(go())
    assert strip.endswith(watch.DASHBOARD.encode()) and b"#nav:hover" in strip
    assert listed.endswith(watch.DASHBOARD_LIST.encode()) and b"Live agent tabs</h1>" in listed


def test_stream_sends_its_first_frame_twice_so_a_still_page_shows(locks, monkeypatch):
    locks("s1", "T1")
    monkeypatch.setattr(watch, "_page_list", lambda port: [{"id": "T1", "type": "page", "webSocketDebuggerUrl": "ws://x/devtools/page/T1"}])
    monkeypatch.setattr(watch, "_casts", {})
    cast = None

    def fake_cast(port, name, client):
        nonlocal cast
        cast = cast or watch.Screencast(port, name, client, connect=lambda *a, **k: FakePage([b"STILL-FRAME"]))
        return cast
    monkeypatch.setattr(watch, "_cast", fake_cast)

    async def go():
        server = await asyncio.start_server(watch._handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"GET /stream/agents/s1?port=9333&w=800&h=600 HTTP/1.1\r\n\r\n")
        await w.drain()
        data = b""
        try:
            while data.count(b"STILL-FRAME") < 2:
                data += await asyncio.wait_for(r.read(4096), 2)
            await asyncio.sleep(0.2)
            try:
                data += await asyncio.wait_for(r.read(4096), 0.2)
            except asyncio.TimeoutError:
                pass
        finally:
            w.close()
            server.close()
        return data
    assert _run(go()).count(b"STILL-FRAME") == 2
