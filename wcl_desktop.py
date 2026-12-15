"""Read the rendered WCL table in a dedicated, operator-controlled Chromium desktop."""

import asyncio
import os
import re

import aiohttp


def enabled():
    return os.getenv("WCL_DESKTOP") == "1"


ORIGIN = "https://www.warcraftlogs.com"
DRIVER = "http://wcl-browser:4444"
_lock = asyncio.Lock()
_paused = False


def paused():
    return _paused


def report_url(code, fight_id, metric):
    if not re.fullmatch(r"[A-Za-z0-9]+", str(code or "")) or not re.fullmatch(r"[1-9][0-9]*", str(fight_id)):
        raise ValueError("Invalid fight")
    table = {"dps": "damage-done", "hps": "healing"}[metric]
    return f"{ORIGIN}/reports/{code}?fight={fight_id}&type={table}"


async def _request(http, path, payload=None):
    method = "GET" if payload is None else "POST"
    async with http.request(method, DRIVER + path, json=payload, allow_redirects=False) as response:
        response.raise_for_status()
        return (await response.json())["value"]


async def _browser(http):
    # Reattach after bot deployments. This Grid is private and has exactly one slot.
    status = await _request(http, "/status")
    for node in status["nodes"]:
        for slot in node["slots"]:
            if slot.get("session"):
                return "/session/" + slot["session"]["sessionId"]
    session = await _request(http, "/session", {"capabilities": {"alwaysMatch": {
        "browserName": "chrome",
        "pageLoadStrategy": "eager",
        "timeouts": {"pageLoad": 15000},
        "goog:chromeOptions": {"args": ["--user-data-dir=/home/seluser/wcl-profile"]},
    }}})
    return "/session/" + session["sessionId"]


# Read only the requested report's table. A verification or sign-in page belongs
# to the operator. Never interact with its controls or navigate away from it.
_READ_PAGE = """
const target = new URL(arguments[0]);
if (['about:blank', 'data:,', 'chrome://newtab/', 'chrome://new-tab-page/'].includes(location.href))
    return 'blank';
if (location.origin !== target.origin ||
    /human-challenge|login|sign-in|oauth/i.test(location.pathname) ||
    /just a moment|verify you are human|human verification|are you (a )?human/i.test(document.title) ||
    document.querySelector('iframe[src*="challenges.cloudflare.com"], #challenge-running, #challenge-form'))
    return 'manual';
const params = new URLSearchParams(location.search);
if (location.pathname !== target.pathname ||
    ['fight','type'].some(k => params.get(k) !== target.searchParams.get(k))) return 'other';
const table = document.querySelector('table#main-table-0');
if (!table || !table.getClientRects().length || !table.querySelector('td.main-table-name'))
    return 'loading';
return table.outerHTML;
"""


async def _visit(http, target, parse_table, *, admin):
    browser = await _browser(http)

    async def read():
        return await _request(http, browser + "/execute/sync", {"script": _READ_PAGE, "args": [target]})

    page = await read()
    # On another lookup, inspect the current page before doing any navigation.
    # A fresh browser after an interrupted check needs an explicit admin visit.
    if page == "manual" or (_paused and not admin and page == "blank"):
        return "manual", {}
    if page in ("blank", "other", "loading") or target == ORIGIN + "/":
        await _request(http, browser + "/url", {"url": target})
    # WCL renders the table after navigation. Poll the local DOM only.
    for _ in range(20):
        page = await read()
        if page == "manual":
            return "manual", {}
        if target == ORIGIN + "/":
            return "home", {}
        if page.lstrip().startswith("<"):
            data = await parse_table(page)
            return ("ready" if data else "empty"), data
        await asyncio.sleep(0.4)
    return "empty", {}


async def fetch(code, fight_id, metric, parse_table, *, admin=False):
    """Return (state, parses). Resume when the operator has cleared the prompt."""
    global _paused
    async with _lock:
        try:
            target = ORIGIN + "/" if fight_id is None else report_url(code, fight_id, metric)
            async with asyncio.timeout(35), aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=20), cookie_jar=aiohttp.DummyCookieJar()
            ) as http:
                state, data = await _visit(http, target, parse_table, admin=admin)
        except Exception as exc:
            # WebDriver exceptions can contain session URLs or page contents.
            print(f"[WARN] WCL desktop unavailable ({type(exc).__name__})")
            return "offline", {}
        _paused = state == "manual"
    return state, data
