"""Local HTTP and WebSocket tests, with an isolated stand-in for noVNC."""

import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from aiohttp import WSMsgType, WSServerHandshakeError, web
from aiohttp.test_utils import TestClient, TestServer

import oauth_server
import wcl_session_command
import wcl_viewer as viewer


SITE = "https://guild.example"
HEADERS = {"Host": "guild.example", "Cookie": "admin_session=test"}


class TestViewer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, WCL_DESKTOP="1", WCL_DESKTOP_ADMIN="operator",
                                     RAID_ANALYSIS_PUBLIC_URL=SITE))
        self.account = dict(username="operator", role="admin", must_change_password=False,
                            expires=datetime.now() + timedelta(hours=1))
        self.enterContext(patch.dict(oauth_server.admin_sessions, test=self.account))
        self.upstream_requests = []
        service = web.Application()
        service.router.add_get("/{resource:.*}", self.upstream)
        server = TestServer(service)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.enterContext(patch.object(viewer, "UPSTREAM", str(server.make_url("")).rstrip("/")))
        app = web.Application(middlewares=[oauth_server.security_middleware])
        viewer.register_routes(app, oauth_server.get_session)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def upstream(self, request):
        self.upstream_requests.append((request.path_qs, request.headers.get("Cookie")))
        if request.path == "/websockify":
            socket = web.WebSocketResponse(protocols=("binary",))
            await socket.prepare(request)
            async for message in socket:
                await socket.send_bytes(message.data)
            return socket
        return web.Response(text="export default class RFB {}")

    async def test_owner_page_and_links(self):
        result = await self.client.get(viewer.PATH, headers=HEADERS)
        self.assertEqual(result.status, 200)
        self.assertIn("viewer.js", await result.text())
        self.assertEqual(result.headers["Cache-Control"], "no-store")
        self.assertIn(viewer.PATH, oauth_server.render_nav(self.account))
        buttons = wcl_session_command.DesktopView().children
        self.assertEqual([b.url for b in buttons if b.url], [SITE + viewer.PATH])

    async def test_login_and_denied_accounts(self):
        result = await self.client.get(viewer.PATH, headers={"Host": "guild.example"}, allow_redirects=False)
        self.assertEqual(result.headers["Location"], "/admin/login?next=wcl")
        for change in (dict(username="other"), dict(role="viewer"), dict(must_change_password=True)):
            with patch.dict(self.account, change):
                self.assertNotIn(viewer.PATH, oauth_server.render_nav(self.account))
                for path in ("", "/socket", "/core/rfb.js"):
                    result = await self.client.get(viewer.PATH + path, headers=HEADERS)
                    self.assertEqual(result.status, 403)
        self.assertFalse(self.upstream_requests)

    async def test_viewer_off_by_default_and_requires_https(self):
        for change in (dict(WCL_DESKTOP_ADMIN=""), dict(WCL_DESKTOP="0"),
                       dict(RAID_ANALYSIS_PUBLIC_URL="http://guild.example")):
            with patch.dict(os.environ, change):
                self.assertIsNone(viewer.viewer_url())
                result = await self.client.get(viewer.PATH, headers=HEADERS)
                self.assertEqual(result.status, 404)

    async def test_only_modules_proxied_without_site_cookie_or_query(self):
        result = await self.client.get(viewer.PATH + "/core/rfb.js?ignored=1", headers=HEADERS)
        self.assertEqual(result.status, 200)
        for path in ("/status", "/app/config.json", "/websockify", "/core/secret.txt"):
            result = await self.client.get(viewer.PATH + path, headers=HEADERS)
            self.assertIn(result.status, (403, 404))
        self.assertEqual(self.upstream_requests, [("/core/rfb.js", None)])

    async def test_cross_origin_denied(self):
        with self.assertRaises(WSServerHandshakeError) as failure:
            await self.client.ws_connect(viewer.PATH + "/socket", headers=HEADERS, origin="https://other.example")
        self.assertEqual(failure.exception.status, 403)
        self.assertFalse(self.upstream_requests)

    async def test_binary_stream_ends_on_logout(self):
        async with self.client.ws_connect(viewer.PATH + "/socket", headers=HEADERS, origin=SITE) as socket:
            await socket.send_bytes(b"desktop")
            self.assertEqual(await socket.receive_bytes(timeout=2), b"desktop")
            self.assertEqual(self.upstream_requests, [("/websockify", None)])
            del oauth_server.admin_sessions["test"]
            self.assertEqual((await socket.receive(timeout=7)).type, WSMsgType.CLOSE)
