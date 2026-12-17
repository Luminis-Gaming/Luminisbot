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

def _find_turnstile(node):
    """Depth-first search of a pierced DOM tree for the Turnstile iframe."""
    if node.get("nodeName") == "IFRAME":
        attrs = node.get("attributes") or []
        src = dict(zip(attrs[::2], attrs[1::2])).get("src", "")
        if "challenges.cloudflare.com" in src:
            return node
    kids = (node.get("children") or []) + (node.get("shadowRoots") or [])
    if node.get("contentDocument"):
        kids.append(node["contentDocument"])
    for kid in kids:
        found = _find_turnstile(kid)
        if found:
            return found
    return None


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


async def _click_challenge(ws):
    pos = await _challenge_pos(ws)
    if not pos:
        return False
    x, y = pos
    await _cdp(ws, "Input.dispatchMouseEvent", type="mouseMoved", x=x - 40, y=y + 15)
    await asyncio.sleep(0.15)
    await _cdp(ws, "Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
    await asyncio.sleep(0.1)
    for t in ("mousePressed", "mouseReleased"):
        await _cdp(ws, "Input.dispatchMouseEvent", type=t, x=x, y=y, button="left", clickCount=1)
        if t == "mousePressed":
            await asyncio.sleep(0.08)
    return True


# ---------------------------------------------------------------------------
# Visit a report page and read the table
# ---------------------------------------------------------------------------

async def _visit(ws, target, parse_table, *, admin):
    is_home = target == ORIGIN + "/"

    async def read():
        return await _eval(ws, _CHECK_CF if is_home else _read_js(target))

    page = await read()
    nav_count = 0
    if page in (None, "blank", "other", "loading"):
        await _cdp(ws, "Page.navigate", url=target)
        nav_count += 1
        await asyncio.sleep(2)

    clicked = False
    for tick in range(50):  # ~25 s
        page = await read()

        if page == "challenge":
            # Retry the click every ~5 s: Turnstile sometimes re-renders after a failed attempt.
            if tick >= 4 and tick % 10 == 4:
                if await _click_challenge(ws):
                    clicked = True
                    print("[DEBUG] WCL: clicked Cloudflare challenge")
            await asyncio.sleep(0.5)
            continue

        if is_home and page == "ok":
            return "home", {}

        if not is_home and isinstance(page, str) and page.lstrip().startswith("<"):
            data = await parse_table(page)
            return ("ready" if data else "empty"), data

        if page == "other" and nav_count < 2:
            await _cdp(ws, "Page.navigate", url=target)
            nav_count += 1
            await asyncio.sleep(1)
            continue

        await asyncio.sleep(0.5)

    final = await read()
    if final == "challenge":
        title = await _eval(ws, "document.title")
        url = await _eval(ws, "location.href")
        has_iframe = await _challenge_pos(ws) is not None
        print(f"[WARN] WCL: Cloudflare challenge not resolved after ~25 s "
              f"(title={title!r}, url={url!r}, iframe={has_iframe}, clicked={clicked})")
        return "manual", {}
    return ("home" if is_home else "empty"), {}


async def fetch(code, fight_id, metric, parse_table, *, admin=False):
    """Return (state, parses). Cloudflare challenges are handled automatically."""
    async with _lock:
        try:
            target = ORIGIN + "/" if fight_id is None else report_url(code, fight_id, metric)
            async with asyncio.timeout(45), aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30), cookie_jar=aiohttp.DummyCookieJar()
            ) as http:
                ws_url = await _tab_ws(http)
                async with http.ws_connect(ws_url, headers=_CDP_HEADERS) as ws:
                    return await _visit(ws, target, parse_table, admin=admin)
        except Exception as exc:
            print(f"[WARN] WCL desktop unavailable ({type(exc).__name__}: {exc})")
            return "offline", {}
