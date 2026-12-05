import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "agent-workspace" / "agent_helpers.py"
_spec = importlib.util.spec_from_file_location("agent_helpers_under_test", _PATH)
ah = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ah)


def _chrome_like_cdp(calls):
    """Rejects what Chrome rejects: a NonSecure source scheme on an https url."""
    def cdp(method, cookies):
        calls.append(cookies)
        for c in cookies:
            if c.get("sourceScheme") == "NonSecure" and c.get("url", "").startswith("https://"):
                raise RuntimeError("Invalid cookie fields")
        return {}
    return cdp


def test_delete_of_a_cookie_the_local_app_set_over_http_uses_its_http_url(monkeypatch):
    calls = []
    monkeypatch.setattr(ah, "cdp", _chrome_like_cdp(calls))
    local = {"name": "op_admin", "domain": "wt1.localhost.observepointstaging.com", "path": "/", "secure": False,
             "httpOnly": False, "sourceScheme": "NonSecure", "sourcePort": 9004}
    ah._delete_cookies([local])
    assert calls[-1][0]["url"] == "http://wt1.localhost.observepointstaging.com:9004/"


def test_delete_of_an_https_cookie_keeps_the_https_url_without_a_port(monkeypatch):
    calls = []
    monkeypatch.setattr(ah, "cdp", _chrome_like_cdp(calls))
    staging = {"name": "op_admin", "domain": "master.observepointstaging.com", "path": "/", "secure": False,
               "httpOnly": False, "sourceScheme": "Secure", "sourcePort": 443}
    ah._delete_cookies([staging])
    assert calls[-1][0]["url"] == "https://master.observepointstaging.com/"


def test_rejected_cookie_error_names_the_cookie_and_the_field(monkeypatch):
    monkeypatch.setattr(ah, "cdp", _chrome_like_cdp([]))
    good = {"name": "user_id", "value": "1", "domain": ".observepointstaging.com", "path": "/"}
    bad = {"name": "op_admin", "value": "", "path": "/", "sourceScheme": "NonSecure", "sourcePort": 9004,
           "url": "https://wt1.localhost.observepointstaging.com/"}
    with pytest.raises(RuntimeError, match=r"cookie op_admin on https://wt1\.localhost.*field sourceScheme='NonSecure'"):
        ah._set_cookies([good, bad])


# --- sign-in copy and the opt-in sign-in setting ---

def _jwt(exp):
    import base64, json
    body = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"x.{body}.y"


def _key(domain, exp, secure=True, value=None):
    return {"name": "accessKey", "value": value or _jwt(exp), "domain": domain, "path": "/",
            "secure": secure, "httpOnly": False, "session": True}


class _FakeChrome:
    """cdp() of a worktree Chrome: records the cookies it sets."""
    def __init__(self, cookies):
        self.cookies, self.set = cookies, []

    def __call__(self, method, **kw):
        if method == "Storage.getCookies":
            return {"cookies": self.cookies}
        if method == "Storage.setCookies":
            self.set += [c for c in kw["cookies"] if c.get("expires") != 1]
        return {}


@pytest.fixture
def worktree(monkeypatch, tmp_path):
    monkeypatch.setenv("BU_AGENT_CHROME_PROFILE", str(Path.home() / ".chrome-agents-checkouts" / "wt-test"))
    monkeypatch.setattr(ah, "_SIGN_IN_FILE", str(tmp_path / "sign-in"))
    monkeypatch.delenv("BU_AGENT_CHROME_SIGN_IN", raising=False)
    return tmp_path


def _opt_in(monkeypatch):
    monkeypatch.setenv("BU_AGENT_CHROME_SIGN_IN", "someone@example.com")


def test_site_of_knows_staging_the_local_app_and_prod():
    assert ah._site_of("https://master.observepointstaging.com/x") == "observepointstaging.com"
    assert ah._site_of("http://wt3.localhost.observepointstaging.com:9004/") == "observepointstaging.com"
    assert ah._site_of("https://app.observepoint.com/login") == "observepoint.com"
    assert ah._site_of("https://observepoint.pagerduty.com/") is None


def test_a_prod_sign_in_does_not_stop_the_staging_copy(worktree, monkeypatch):
    # 2026-12-01: a prod sign-in in a worktree Chrome counted as "its own staging sign-in".
    import time
    later = time.time() + 3600
    chrome = _FakeChrome([_key(".observepoint.com", later)])
    monkeypatch.setattr(ah, "cdp", chrome)
    monkeypatch.setattr(ah, "_main_cookies", lambda: [_key(".observepointstaging.com", later)])
    ah._sync_sign_in(ah._STAGING)
    assert [c["domain"] for c in chrome.set] == [".observepointstaging.com"]
    assert chrome.set[0]["secure"] is False  # staging: for the local app on http


def test_without_the_setting_prod_is_not_copied_and_main_is_not_signed_in(worktree, monkeypatch):
    import time
    chrome = _FakeChrome([])
    monkeypatch.setattr(ah, "cdp", chrome)
    monkeypatch.setattr(ah, "_main_cookies", lambda: [_key(".observepoint.com", time.time() + 3600)])
    monkeypatch.setattr(ah, "_sign_in_main", lambda site: pytest.fail("signed in without the setting"))
    ah._sync_sign_in(ah._PROD, sign_in_main=True)
    monkeypatch.setattr(ah, "_main_cookies", lambda: [])
    ah._sync_sign_in(ah._STAGING, sign_in_main=True)
    assert chrome.set == []


def test_with_the_setting_prod_is_copied_with_its_secure_flag(worktree, monkeypatch):
    import time
    _opt_in(monkeypatch)
    chrome = _FakeChrome([])
    monkeypatch.setattr(ah, "cdp", chrome)
    monkeypatch.setattr(ah, "_main_cookies", lambda: [_key(".observepoint.com", time.time() + 3600)])
    ah._sync_sign_in(ah._PROD)
    assert [(c["domain"], c["secure"]) for c in chrome.set] == [(".observepoint.com", True)]


def test_with_the_setting_main_is_signed_in_first_when_it_has_no_sign_in(worktree, monkeypatch):
    import time
    _opt_in(monkeypatch)
    chrome = _FakeChrome([])
    main = []
    monkeypatch.setattr(ah, "cdp", chrome)
    monkeypatch.setattr(ah, "_main_cookies", lambda: list(main))
    signed = []
    def sign_in_main(site):
        signed.append(site)
        main.append(_key(".observepointstaging.com", time.time() + 3600))
        return True
    monkeypatch.setattr(ah, "_sign_in_main", sign_in_main)
    ah._sync_sign_in(ah._STAGING, sign_in_main=False)
    assert signed == [] and chrome.set == []  # only for the site the agent goes to
    ah._sync_sign_in(ah._STAGING, sign_in_main=True)
    assert signed == ["observepointstaging.com"]
    assert [c["domain"] for c in chrome.set] == [".observepointstaging.com"]


def test_own_sign_in_is_kept(worktree, monkeypatch):
    import time
    _opt_in(monkeypatch)
    later = time.time() + 3600
    chrome = _FakeChrome([_key(".observepoint.com", later, value=_jwt(later) + "own")])
    monkeypatch.setattr(ah, "cdp", chrome)
    monkeypatch.setattr(ah, "_main_cookies", lambda: [_key(".observepoint.com", later)])
    ah._sync_sign_in(ah._PROD, sign_in_main=True)
    assert chrome.set == []


def test_sign_in_email_needs_an_email(worktree, monkeypatch):
    assert ah._sign_in_email() is None
    (worktree / "sign-in").write_text("  \n")
    assert ah._sign_in_email() is None
    (worktree / "sign-in").write_text("someone@example.com\n")
    assert ah._sign_in_email() == "someone@example.com"


# --- live view ---

def test_watch_url_names_this_sessions_chrome_and_starts_the_server(monkeypatch):
    from browser_harness import watch
    started = []
    monkeypatch.setattr(watch, "ensure_server", lambda *a: started.append(1))
    monkeypatch.setattr(ah, "ME", "sess-1")
    monkeypatch.setenv("BU_NAME", "agents-wt-x")
    monkeypatch.setenv("BU_CDP_URL", "http://127.0.0.1:9412")
    assert ah.watch_url() == f"http://127.0.0.1:{watch.PORT}/w/agents-wt-x/sess-1?port=9412"
    assert started == [1]
