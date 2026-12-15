"""Admin-only noVNC viewer for the dedicated WCL browser on the Docker network."""

import asyncio
import os
import re
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

import wcl_desktop


PATH = "/admin/wcl-desktop"
UPSTREAM = "http://wcl-browser:7900"


def viewer_url():
    """Opt in with an explicit web admin and the existing HTTPS site origin."""
    if not wcl_desktop.enabled() or not os.getenv("WCL_DESKTOP_ADMIN", "").strip():
        return None
    site = urlsplit(os.getenv("RAID_ANALYSIS_PUBLIC_URL", ""))
    if (site.scheme != "https" or not site.hostname or site.username is not None
            or site.path.strip("/") or site.query or site.fragment):
        return None
    return f"https://{site.netloc.lower()}{PATH}"


def allowed(session):
    return bool(viewer_url() and session and session.get("role") == "admin"
                and not session.get("must_change_password", True)
                and session.get("username") == os.environ["WCL_DESKTOP_ADMIN"].strip())


_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "clipboard-read=(), clipboard-write=()",
}

_PAGE = """<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Warcraft Logs · LuminisBot</title>
<style>
body {margin:0;background:#10131b;color:#eef2ff;font:16px system-ui;display:flex;
      height:100dvh;flex-direction:column}
header {padding:12px 16px;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
a {color:#b6c7ff} button,input {padding:9px;border-radius:6px;border:0;font:inherit}
button {background:#b6c7ff;cursor:pointer} #screen {flex:1;min-height:0}
</style>
<header><a href="/admin/raids">← Raid analysis</a><strong>Warcraft Logs</strong>
<span role="status" id="status">Connecting to Chromium…</span>
<form hidden id="auth"><label>Desktop password <input type="password" required id="password"
 autocomplete="off"></label> <button>Connect</button></form>
<button id="close" hidden>Disconnect</button></header>
<div id="screen"></div>
<script type="module" src="/admin/wcl-desktop/viewer.js"></script></html>"""

_SCRIPT = """
const el = id => document.getElementById(id);
const status = el('status');
try {
    const {default: RFB} = await import('./core/rfb.js');
    const desktop = new RFB(el('screen'), 'wss://' + location.host + '/admin/wcl-desktop/socket');
    desktop.scaleViewport = true;
    desktop.addEventListener('credentialsrequired', () => {
        status.textContent = '';
        el('auth').hidden = false;
        el('password').focus();
    });
    el('auth').onsubmit = event => {
        event.preventDefault();
        desktop.sendCredentials({password: el('password').value});
        el('auth').reset();
        el('auth').hidden = true;
    };
    desktop.addEventListener('connect', () => {
        status.textContent = 'Complete the check in Chromium, then disconnect. The bot resumes automatically.';
        el('close').hidden = false;
        desktop.focus();
    });
    el('close').onclick = () => desktop.disconnect();
    desktop.addEventListener('disconnect', event => {
        el('auth').hidden = el('close').hidden = true;
        status.textContent = event.detail.clean ? 'Disconnected. Reload to reconnect.' :
            'Connection failed. Check the desktop password and WebSocket proxy, then reload.';
    });
} catch {
    status.textContent = 'Viewer unavailable. Check the wcl-browser service and reload.';
}
"""


async def _relay(source, destination):
    async for message in source:
        if message.type != aiohttp.WSMsgType.BINARY:
            break
        await destination.send_bytes(message.data)


async def _socket(request, http, get_session, origin):
    if request.headers.get("Origin") != origin:
        raise web.HTTPForbidden()
    viewer = web.WebSocketResponse(heartbeat=25, compress=False)
    if not viewer.can_prepare(request).ok:
        raise web.HTTPBadRequest(text="WebSocket upgrade required")
    async with http.ws_connect(UPSTREAM + "/websockify", protocols=("binary",)) as desktop:
        await viewer.prepare(request)

        async def check_session():
            while allowed(get_session(request)):
                await asyncio.sleep(5)

        tasks = [asyncio.create_task(coro) for coro in
                 (_relay(viewer, desktop), _relay(desktop, viewer), check_session())]
        try:
            # End the connection on logout, expiry, disconnect or after ten minutes.
            await asyncio.wait(tasks, timeout=600, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await viewer.close()
    return viewer


def register_routes(app, get_session):
    async def handle(request):
        url = viewer_url()
        if not url or request.host.lower() != urlsplit(url).netloc:
            raise web.HTTPNotFound()
        resource = request.match_info.get("resource", "")
        session = get_session(request)
        if not session and not resource:
            raise web.HTTPFound("/admin/login?next=wcl")
        if not allowed(session):
            raise web.HTTPForbidden()
        origin = url.removesuffix(PATH)
        if not resource:
            policy = ("default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
                      "img-src data: blob:; connect-src " + origin.replace("https:", "wss:") +
                      "; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            return web.Response(text=_PAGE, content_type="text/html",
                                headers={**_HEADERS, "Content-Security-Policy": policy})
        if resource == "viewer.js":
            return web.Response(text=_SCRIPT, content_type="application/javascript", headers=_HEADERS)
        # Only noVNC's JS modules and the binary display stream are reachable.
        # Never pass the site's cookies, headers, or query parameters upstream.
        if resource != "socket" and not re.fullmatch(r"(core|vendor)/([\w-]+/)*[\w.-]+\.js", resource):
            raise web.HTTPNotFound()
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10),
                                             cookie_jar=aiohttp.DummyCookieJar()) as http:
                if resource == "socket":
                    return await _socket(request, http, get_session, origin)
                async with http.get(UPSTREAM + "/" + resource, allow_redirects=False) as response:
                    if response.status != 200:
                        raise web.HTTPBadGateway()
                    return web.Response(body=await response.read(), content_type="application/javascript",
                                        headers=_HEADERS)
        except (aiohttp.ClientError, TimeoutError):
            raise web.HTTPBadGateway(text="Chromium desktop unavailable")

    app.router.add_get(PATH, handle)
    app.router.add_get(PATH + "/{resource:.*}", handle)
