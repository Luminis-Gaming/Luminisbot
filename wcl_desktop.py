"""Read the rendered WCL table in a dedicated Chromium controlled via CDP.

No WebDriver or Selenium Grid — Chromium is launched as a plain browser with
--remote-debugging-port exposed.  The bot talks to it over the Chrome DevTools
Protocol, which Cloudflare cannot distinguish from a normal browser's DevTools.
When a Cloudflare challenge appears the bot waits for it to auto-resolve and,
if needed, clicks the Turnstile checkbox.
"""

import asyncio
import json
import os
import re
import time
from urllib.parse import urlparse

import aiohttp


def enabled():
    return os.getenv("WCL_DESKTOP") == "1"


ORIGIN = "https://www.warcraftlogs.com"
CDP_HOST = os.getenv("WCL_CDP_HOST", "wcl-browser")
CDP_PORT = os.getenv("WCL_CDP_PORT", "9222")
CDP_BASE = f"http://{CDP_HOST}:{CDP_PORT}"
_lock = asyncio.Lock()


def paused():
    return False


def report_url(code, fight_id, metric):
    if not re.fullmatch(r"[A-Za-z0-9]+", str(code or "")) or not re.fullmatch(r"[1-9][0-9]*", str(fight_id)):
        raise ValueError("Invalid fight")
    table = {"dps": "damage-done", "hps": "healing"}[metric]
    return f"{ORIGIN}/reports/{code}?fight={fight_id}&type={table}"


# ---------------------------------------------------------------------------
# CDP helpers
# ---------------------------------------------------------------------------

_msg_id = 0


async def _cdp(ws, method, **params):
    """Send a CDP command, return the result dict. Discards interleaved events."""
    global _msg_id
    _msg_id += 1
    mid = _msg_id
    await ws.send_json({"id": mid, "method": method, "params": params})
    while True:
        raw = await asyncio.wait_for(ws.receive(), timeout=20)
        if raw.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
            raise ConnectionError("CDP connection lost")
        data = json.loads(raw.data)
        if data.get("id") == mid:
            if "error" in data:
                raise RuntimeError(data["error"].get("message", str(data["error"])))
            return data.get("result", {})


async def _eval(ws, expression):
    """Evaluate JS in the page; returns the value or None on any error."""
    try:
        r = await _cdp(ws, "Runtime.evaluate", expression=expression, returnByValue=True)
        return r.get("result", {}).get("value")
    except Exception:
        return None


_CDP_HEADERS = {"Host": f"127.0.0.1:{CDP_PORT}"}


async def _tab_ws(http):
    """WebSocket URL for the first page tab (creates one if Chrome has none)."""
    async with http.get(f"{CDP_BASE}/json", headers=_CDP_HEADERS) as r:
        raw = await r.text()
        try:
            tabs = json.loads(raw)
        except json.JSONDecodeError:
            print(f"[DEBUG] WCL CDP /json bad response: status={r.status} "
                  f"len={len(raw)} body={raw[:300]!r}")
            raise
    for t in tabs:
        if t.get("type") == "page":
            p = urlparse(t["webSocketDebuggerUrl"])
            return f"ws://{CDP_HOST}:{CDP_PORT}{p.path}"
    async with http.put(f"{CDP_BASE}/json/new?about:blank", headers=_CDP_HEADERS) as r:
        raw = await r.text()
        t = json.loads(raw)
    p = urlparse(t["webSocketDebuggerUrl"])
    return f"ws://{CDP_HOST}:{CDP_PORT}{p.path}"


# ---------------------------------------------------------------------------
# Page reading — same DOM checks as the old WebDriver version
# ---------------------------------------------------------------------------

_READ_PAGE = """\
const target = new URL(TARGET_URL);
if (['about:blank', 'data:,', 'chrome://newtab/', 'chrome://new-tab-page/'].includes(location.href))
    return 'blank';
if (location.origin !== target.origin ||
    /human-challenge|login|sign-in|oauth/i.test(location.pathname) ||
    /just a moment|verify you are human|human verification|are you (a )?human/i.test(document.title) ||
    document.querySelector('iframe[src*="challenges.cloudflare.com"], #challenge-running, #challenge-form'))
    return 'challenge';
const params = new URLSearchParams(location.search);
if (location.pathname !== target.pathname ||
    ['fight','type'].some(k => params.get(k) !== target.searchParams.get(k))) return 'other';
const table = document.querySelector('table#main-table-0');
if (!table || !table.getClientRects().length || !table.querySelector('td.main-table-name'))
    return 'loading';
return table.outerHTML;
"""


def _read_js(target):
    body = _READ_PAGE.replace("TARGET_URL", json.dumps(target))
    return f"(function(){{{body}}})()"


_CHECK_CF = """\
(function(){
    if (['about:blank', 'data:,', 'chrome://newtab/', 'chrome://new-tab-page/'].includes(location.href))
        return 'blank';
    if (/human-challenge|login|sign-in|oauth/i.test(location.pathname) ||
        /just a moment|verify you are human|human verification|are you (a )?human/i.test(document.title) ||
        document.querySelector('iframe[src*="challenges.cloudflare.com"], #challenge-running, #challenge-form'))
        return 'challenge';
    return 'ok';
})()
"""


# ---------------------------------------------------------------------------
# Cloudflare challenge auto-click
# ---------------------------------------------------------------------------

def _iframes(node):
    """Every iframe in a pierced DOM tree (shadow roots and frame documents included)."""
    if node.get("nodeName") == "IFRAME":
        yield node
    kids = (node.get("children") or []) + (node.get("shadowRoots") or [])
    if node.get("contentDocument"):
        kids.append(node["contentDocument"])
    for kid in kids:
        yield from _iframes(kid)


def _src(node):
    attrs = node.get("attributes") or []
    return dict(zip(attrs[::2], attrs[1::2])).get("src", "")


def _find_turnstile(node):
    return next((f for f in _iframes(node) if "challenges.cloudflare.com" in _src(f)), None)


async def _challenge_pos(ws):
    """Checkbox position of the Turnstile widget. Cloudflare puts the iframe in a
    closed shadow root, so page JS cannot see it; CDP's pierced DOM can."""
    try:
        doc = await _cdp(ws, "DOM.getDocument", depth=-1, pierce=True)
        frame = _find_turnstile(doc.get("root") or {})
        if not frame:
            return None
        box = await _cdp(ws, "DOM.getBoxModel", backendNodeId=frame["backendNodeId"])
        q = box["model"]["border"]
        if q[2] - q[0] <= 0:
            return None
        return round(q[0] + 30), round((q[1] + q[5]) / 2)
    except Exception:
        return None


CLICK_PORT = int(os.getenv("WCL_CLICK_PORT", "9224"))
_WINDOW = ("JSON.stringify([window.screenX, window.screenY, "
           "window.outerWidth - window.innerWidth, window.outerHeight - window.innerHeight])")


async def _os_click(ws, x, y):
    """Click with the real X11 pointer in the browser container. Events sent through
    CDP have screenX == clientX, which no real mouse produces and Turnstile rejects."""
    sx, sy, dw, dh = json.loads(await _eval(ws, _WINDOW))
    screen = f"{sx + dw // 2 + x} {sy + dh + y}\n"
    reader, writer = await asyncio.wait_for(asyncio.open_connection(CDP_HOST, CLICK_PORT), 5)
    try:
        writer.write(screen.encode())
        await writer.drain()
        reply = (await asyncio.wait_for(reader.readline(), 5)).decode().strip()
    finally:
        writer.close()
    if reply != "ok":
        raise RuntimeError(reply or "no reply")


# WCL's own /human-challenge page ("One Quick Check") has an "I am a human and
# not a bot" control. Take the deepest visible element whose text starts that way.
_HUMAN_BUTTON = """\
(function(){
    var re = /^\\s*i('| a)m (a )?human/i;
    var els = document.querySelectorAll('body *');
    for (var i = 0; i < els.length; i++) {
        var e = els[i], t = e.innerText || e.value || e.getAttribute('aria-label') || '';
        if (!re.test(t)) continue;
        if (Array.prototype.some.call(e.children, function(c){ return re.test(c.innerText || ''); })) continue;
        var r = e.getBoundingClientRect();
        if (!r.width || !r.height) continue;
        return [Math.round(r.x + r.width / 2), Math.round(r.y + r.height / 2)];
    }
    return null;
})()
"""


async def _human_button_pos(ws):
    pos = await _eval(ws, _HUMAN_BUTTON)
    return tuple(pos) if isinstance(pos, list) and len(pos) == 2 else None


async def _click_challenge(ws):
    pos = await _challenge_pos(ws) or await _human_button_pos(ws)
    if not pos:
        return False
    x, y = pos
    try:
        await _os_click(ws, x, y)
        return "os"
    except Exception as exc:
        print(f"[WARN] WCL: X11 click unavailable ({type(exc).__name__}: {exc}), using CDP click")
    await _cdp(ws, "Input.dispatchMouseEvent", type="mouseMoved", x=x - 40, y=y + 15)
    await asyncio.sleep(0.15)
    await _cdp(ws, "Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
    await asyncio.sleep(0.1)
    for t in ("mousePressed", "mouseReleased"):
        await _cdp(ws, "Input.dispatchMouseEvent", type=t, x=x, y=y, button="left", clickCount=1)
        if t == "mousePressed":
            await asyncio.sleep(0.08)
    return "cdp"


# ---------------------------------------------------------------------------
# Visit a report page and read the table
# ---------------------------------------------------------------------------

CHALLENGE_SECONDS = 30
LOAD_SECONDS = 40
PARSE_WAIT_SECONDS = 15

_FINGERPRINT = """\
(function(){
    var gl = document.createElement('canvas').getContext('webgl');
    var dbg = gl && gl.getExtension('WEBGL_debug_renderer_info');
    return JSON.stringify({
        ua: navigator.userAgent,
        webdriver: navigator.webdriver,
        webgl: dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : (gl ? 'no-debug-info' : 'none'),
        text: ((document.body && document.body.innerText) || '').replace(/\\s+/g, ' ').slice(0, 200),
        form: ((document.querySelector('form') || document.body || {}).outerHTML || '').replace(/\\s+/g, ' ').slice(0, 600)
    });
})()
"""


_TABLE_SHAPE = """\
(function(){
    var t = document.querySelector('table#main-table-0');
    if (!t) return 'no table';
    var heads = Array.prototype.map.call(t.querySelectorAll('thead th'),
        function(h){ return h.innerText.trim(); }).filter(Boolean);
    var row = t.querySelector('tbody tr');
    var cells = row ? Array.prototype.map.call(row.querySelectorAll('td'),
        function(d){ return d.className.split(' ')[0]; }) : [];
    var perf = row && row.querySelector('td.main-table-performance');
    return JSON.stringify({
        headers: heads,
        firstRowCells: cells,
        parseCell: perf ? perf.innerHTML.replace(/\\s+/g, ' ').trim().slice(0, 300) : null,
        loginLink: !!document.querySelector('a[href*="/login"], a[href*="oauth"]'),
        user: ((document.querySelector('#user-menu, .user-name, [class*="username"]') || {}).innerText || '').trim().slice(0, 40)
    });
})()
"""


# Cloudflare's cookies are tied to the browser and IP they were issued to; never copy them in.
_SKIP_COOKIES = {"cf_clearance", "__cf_bm", "_cfuvid", "cf_chl_rc_m"}
_injected = None  # the saved Cookie header last put into the browser


async def _add_login_cookies(ws, header):
    """Put a logged-in WCL session (a Cookie header) into the browser. Returns how many were set."""
    count = 0
    expires = time.time() + 400 * 86400  # WCL replaces these with its own expiry on the next response
    for part in header.split(";"):
        name, sep, value = part.strip().partition("=")
        if not sep or not name or name in _SKIP_COOKIES:
            continue
        await _cdp(ws, "Network.setCookie", name=name, value=value, url=ORIGIN + "/",
                   secure=True, sameSite="Lax", expires=expires)
        count += 1
    return count


async def _log_in(ws, login_cookies):
    """The table has no parse column: the browser isn't logged in. Add the saved WCL login
    once per saved cookie set. Returns True when it added cookies and the page should be reloaded."""
    global _injected
    if not login_cookies:
        return False
    try:
        header = await login_cookies()
    except Exception as exc:
        print(f"[WARN] WCL: couldn't load the saved login cookies ({type(exc).__name__}: {exc})")
        return False
    if not header or header == _injected:
        return False
    _injected = header
    count = await _add_login_cookies(ws, header)
    print(f"[DEBUG] WCL: browser isn't logged in - added {count} saved WCL login cookies, reloading")
    return count > 0


async def _log_challenge(ws, clicked):
    url = await _eval(ws, "location.href")
    info = await _eval(ws, _FINGERPRINT)
    try:
        doc = await _cdp(ws, "DOM.getDocument", depth=-1, pierce=True)
        frames = [_src(f)[:80] for f in _iframes(doc.get("root") or {})]
    except Exception as exc:
        frames = f"error: {exc}"
    print(f"[WARN] WCL: Cloudflare challenge not resolved after {CHALLENGE_SECONDS} s "
          f"(url={url!r}, clicked={clicked}, iframes={frames})")
    print(f"[WARN] WCL: browser as Cloudflare sees it: {info}")


async def _visit(ws, target, parse_table, *, admin, progress, login_cookies=None):
    is_home = target == ORIGIN + "/"
    clock = asyncio.get_running_loop().time
    tried_login = False
    table_since = None

    async def read():
        return await _eval(ws, _CHECK_CF if is_home else _read_js(target))

    page = await read()
    nav_count = 0
    if page in (None, "blank", "other", "loading"):
        progress["phase"] = "navigating"
        await _cdp(ws, "Page.navigate", url=target)
        nav_count += 1
        await asyncio.sleep(2)

    clicked = False
    challenge_since = None
    last_click = 0.0
    # The challenge and the (heavy) report page each get their own time window.
    deadline = clock() + CHALLENGE_SECONDS
    while clock() < deadline:
        page = await read()

        if page == "challenge":
            progress["phase"] = "challenge"
            now = clock()
            if challenge_since is None:
                challenge_since = now
            # Leave ~8 s between clicks so a "Verifying..." state is not interrupted.
            if now - challenge_since >= 2 and now - last_click >= 8:
                last_click = now
                how = await _click_challenge(ws)
                if how:
                    clicked = progress["clicked"] = True
                    print(f"[DEBUG] WCL: clicked Cloudflare challenge ({how})")
            await asyncio.sleep(0.5)
            continue

        if challenge_since is not None:
            print(f"[DEBUG] WCL: Cloudflare challenge passed after {clock() - challenge_since:.0f} s")
            challenge_since = None
            deadline = clock() + LOAD_SECONDS
            # The challenge redirect can drop ?fight=&type=, so allow fresh navigations.
            nav_count = 0

        if is_home and page == "ok":
            return "home", {}

        if not is_home and isinstance(page, str) and page.lstrip().startswith("<"):
            progress["phase"] = "parsing"
            data = await parse_table(page)
            if not data and not tried_login:
                tried_login = True
                if await _log_in(ws, login_cookies):
                    await _cdp(ws, "Page.reload", ignoreCache=True)
                    await asyncio.sleep(3)
                    deadline = max(deadline, clock() + LOAD_SECONDS)
                    table_since = None
                    continue
            if not data:
                # WCL fills Parse % in after the table renders (wipe parses are computed
                # separately), so give the column a while before calling it empty.
                if table_since is None:
                    table_since = clock()
                    deadline = max(deadline, table_since + PARSE_WAIT_SECONDS + 2)
                if clock() - table_since < PARSE_WAIT_SECONDS:
                    progress["phase"] = "waiting for parses"
                    await asyncio.sleep(1)
                    continue
            if data and table_since is not None:
                print(f"[DEBUG] WCL: parses filled in {clock() - table_since:.0f} s after the table")
            if not data:
                shape = await _eval(ws, _TABLE_SHAPE)
                print(f"[DEBUG] WCL: damage table found but no parses in it ({len(page)} chars): {shape}")
            return ("ready" if data else "empty"), data

        progress["phase"] = f"waiting for page ({page})"
        if page == "other" and nav_count < 2:
            await _cdp(ws, "Page.navigate", url=target)
            nav_count += 1
            await asyncio.sleep(1)
            continue

        await asyncio.sleep(0.5)

    if await read() == "challenge":
        await _log_challenge(ws, clicked)
        return "manual", {}
    if not is_home:
        url = await _eval(ws, "location.href")
        print(f"[DEBUG] WCL: no damage table before timing out "
              f"(last state={page!r}, url={url!r}, navigations={nav_count})")
    return ("home" if is_home else "empty"), {}


async def fetch(code, fight_id, metric, parse_table, *, admin=False, login_cookies=None):
    """Return (state, parses). Cloudflare challenges are handled automatically.
    login_cookies: async callable returning a saved WCL Cookie header, used only when the
    table comes back without a parse column (the browser isn't logged in)."""
    async with _lock:
        progress = {"phase": "connecting", "clicked": False}
        try:
            target = ORIGIN + "/" if fight_id is None else report_url(code, fight_id, metric)
            async with asyncio.timeout(CHALLENGE_SECONDS + LOAD_SECONDS + PARSE_WAIT_SECONDS + 20), aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30), cookie_jar=aiohttp.DummyCookieJar()
            ) as http:
                ws_url = await _tab_ws(http)
                async with http.ws_connect(ws_url, headers=_CDP_HEADERS) as ws:
                    return await _visit(ws, target, parse_table, admin=admin, progress=progress,
                                        login_cookies=login_cookies)
        except Exception as exc:
            print(f"[WARN] WCL desktop unavailable ({type(exc).__name__}: {exc}; "
                  f"phase={progress['phase']}, clicked={progress['clicked']})")
            return "offline", {}
