"""Exercise the CDP-based desktop browser through a local stand-in for Chrome."""

import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from aiohttp import web
from aiohttp.test_utils import TestServer

import wcl_api
from discord_ui import WclLinkView
import wcl_desktop as desktop
import wcl_session_command as command
import wcl_web_scraper as scraper

TABLE = """
<table id="main-table-0"><tr id="main-table-row-0-1-2">
<td class="main-table-name"><a href="#">Raider</a></td>
<td class="main-table-performance"><a>92</a></td>
<td class="main-table-ilvl-performance"><a>0</a></td>
</tr></table>
"""

NO_PARSE_TABLE = """
<table id="main-table-0"><tr id="main-table-row-0-1-2">
<td class="main-table-name"><a href="#">Raider</a></td>
<td class="main-table-amount">1.2m</td>
</tr></table>
"""


class TestParseCell(unittest.IsolatedAsyncioTestCase):
    async def test_reads_numbers_with_or_without_a_link(self):
        html = """<table id="main-table-0">
        <tr id="main-table-row-0-1-1"><td class="main-table-performance"><span class="rare">87</span></td>
            <td class="main-table-name"><a href="#">Plain</a></td></tr>
        <tr id="main-table-row-0-1-2"><td class="main-table-performance"><a>92</a></td>
            <td class="main-table-name"><a href="#">Linked</a></td></tr>
        <tr id="main-table-row-0-1-3"><td class="main-table-performance"><span>-</span></td>
            <td class="main-table-name"><a href="#">Hidden</a></td></tr>
        </table>"""
        data = await scraper.parse_table_response(html)
        self.assertEqual(data["Plain"]["rankPercent"], 87)
        self.assertEqual(data["Linked"]["rankPercent"], 92)
        self.assertNotIn("Hidden", data)

    async def test_live_page_rows_with_names_linked_to_source(self):
        # Trimmed from the live report page: names link to "&source=N", not "#".
        def row(rid, parse, name, ilvl):
            return f"""<tr class="odd" id="main-table-row-{rid}-0-1">
            <td class="main-table-performance rank">{parse}</td>
            <td class="main-table-name report-table-name"><table cellspacing="0"><tbody><tr>
              <td style="border:none;padding:0"><img class="report-table-icon"></td>
              <td class="tooltip main-table-link"> <a class="
Priest
" href="/reports/X?fight=13&amp;type=healing&amp;source={rid}">{name}
</a></td></tr></tbody></table></td>
            <td class="main-table-ilvl-performance rank">{ilvl}</td></tr>"""
        link = lambda n: f'<a class="epic" href="/reports/X?fight=13&amp;graphperf=1">\n{n}\n</a>'
        html = f"""<table id="main-table-0"><tbody>
        {row(107, link(99), "Renwyn", link(100))}
        {row(13, link(59), "Boops", link('71<span style="font-size:10px">*</span>'))}
        {row(6, "-", "Zorromix", "-")}
        </tbody><tfoot><tr class="totals" id="main-table-row-totals-0">
          <td class="main-table-performance rank"><a href="#">100</a></td><td>Total</td></tr></tfoot></table>"""
        data = await scraper.parse_table_response(html)
        self.assertEqual(data, {"Renwyn": {"rankPercent": 99, "bracketPercent": 100},
                                "Boops": {"rankPercent": 59, "bracketPercent": 71}})


class TestSessionCommand(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, WCL_DESKTOP=""))
        client = discord.Client(intents=discord.Intents.none())
        tree = discord.app_commands.CommandTree(client)
        command.setup(tree)
        self.callback = tree.get_command("wcl_session").callback
        permissions = SimpleNamespace(administrator=True, manage_guild=False)
        self.interaction = Mock(response=AsyncMock(), followup=AsyncMock(),
                                user=SimpleNamespace(guild_permissions=permissions))

    async def test_fight_links_open_selected_table(self):
        for metric, table in (("dps", "damage-done"), ("hps", "healing")):
            button, = WclLinkView("ABC12", 9, metric).children
            self.assertEqual(button.url, f"https://www.warcraftlogs.com/reports/ABC12?fight=9&type={table}")
            self.assertIn(table.split("-")[0], button.label)

    async def test_acknowledges_before_first_database_lookup(self):
        def lookup():
            self.interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            return dict(status="none", source="none", cookie_names=[], user_agent="")

        with patch.object(scraper, "session_info", side_effect=lookup):
            await self.callback(self.interaction)
        self.interaction.response.send_message.assert_not_awaited()
        sent = self.interaction.followup.send.await_args.kwargs
        self.assertTrue(sent["ephemeral"])
        self.assertIsInstance(sent["view"], command.SessionView)
        self.assertIn("Manual session mode", sent["embed"].footer.text)

    async def test_failed_lookup_finishes_private_response(self):
        with patch.object(scraper, "session_info", side_effect=TimeoutError("sensitive details")):
            await self.callback(self.interaction)
        self.interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        sent = self.interaction.followup.send.await_args
        self.assertTrue(sent.kwargs["ephemeral"])
        self.assertIn("database", sent.args[0])
        self.assertNotIn("sensitive details", sent.args[0])


class _CDPStub:
    """Stand-in for Chrome's CDP endpoint. Tracks page URL and responds to
    /json (tab list) and WebSocket evaluate/navigate commands."""

    def __init__(self, content=TABLE):
        self.url = None
        self.content = content
        self.calls = []
        self.cookies_set = []
        self.reloads = 0
        self.after_reload = None

    def setup_routes(self, app):
        app.router.add_get("/json", self.json_handler)
        app.router.add_get("/devtools/page/stub", self.ws_handler)

    async def json_handler(self, request):
        self.calls.append("/json")
        tabs = [{"type": "page",
                 "webSocketDebuggerUrl": f"ws://0.0.0.0:9222/devtools/page/stub"}]
        return web.json_response(tabs)

    async def ws_handler(self, request):
        self.calls.append("/devtools/page/stub")
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            if msg.type != web.WSMsgType.TEXT:
                break
            data = json.loads(msg.data)
            mid = data["id"]
            method = data["method"]

            if method == "Page.navigate":
                self.url = data["params"]["url"]
                await ws.send_json({"id": mid, "result": {"frameId": "f"}})

            elif method == "Runtime.evaluate":
                value = self._evaluate(data["params"]["expression"])
                await ws.send_json({"id": mid, "result": {"result": {"type": "string", "value": value}}})

            elif method == "Input.dispatchMouseEvent":
                await ws.send_json({"id": mid, "result": {}})

            elif method == "Network.setCookie":
                self.cookies_set.append(data["params"]["name"])
                await ws.send_json({"id": mid, "result": {"success": True}})

            elif method == "Page.reload":
                self.reloads += 1
                if self.after_reload is not None:
                    self.content = self.after_reload
                await ws.send_json({"id": mid, "result": {}})

            else:
                await ws.send_json({"id": mid, "result": {}})
        return ws

    def _evaluate(self, expression):
        if "challenges.cloudflare.com" in expression and "getBoundingClientRect" in expression:
            return None
        if "challenges.cloudflare.com" in expression and "human-challenge" in expression and "return 'ok'" in expression:
            if self.content == "challenge":
                return "challenge"
            if self.url in (None, "about:blank"):
                return "blank"
            return "ok"
        if self.url in (None, "about:blank"):
            return "blank"
        if self.content == "challenge":
            return "challenge"
        # Check if the target URL in the JS matches the current URL.
        # The _read_js embeds the target as a JSON string.
        import re
        m = re.search(r'new URL\("([^"]+)"\)', expression)
        if m and m.group(1) != self.url:
            return "other"
        return self.content


class TestTurnstileSearch(unittest.TestCase):
    def test_finds_iframe_inside_closed_shadow_root(self):
        frame = {"nodeName": "IFRAME", "backendNodeId": 7,
                 "attributes": ["src", "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/x"]}
        tree = {"nodeName": "#document", "children": [
            {"nodeName": "HTML", "children": [
                {"nodeName": "DIV", "shadowRoots": [{"nodeName": "#document-fragment", "children": [frame]}]},
            ]},
        ]}
        self.assertIs(desktop._find_turnstile(tree), frame)

    def test_ignores_other_iframes(self):
        tree = {"nodeName": "#document", "children": [
            {"nodeName": "IFRAME", "attributes": ["src", "https://example.com/"]},
        ]}
        self.assertIsNone(desktop._find_turnstile(tree))


class TestDesktop(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cdp = _CDPStub()
        app = web.Application()
        self.cdp.setup_routes(app)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        host = f"127.0.0.1:{server.port}"
        self.enterContext(patch.dict(os.environ, WCL_DESKTOP="1"))
        self.enterContext(patch.object(desktop, "CDP_HOST", "127.0.0.1"))
        self.enterContext(patch.object(desktop, "CDP_PORT", str(server.port)))
        self.enterContext(patch.object(desktop, "CDP_BASE", f"http://{host}"))
        self.legacy = self.enterContext(patch.object(scraper, "_load_session", side_effect=AssertionError))

    async def scrape(self, metric="dps"):
        return await scraper.scrape_wcl_web_data(None, "ABC12", 3, 0, 5000, 1, metric)

    async def test_wipe_and_healing_share_desktop_without_legacy_credentials(self):
        details = {"rankings": {"data": []}, "fights": [{"id": 3, "startTime": 0, "endTime": 5000}]}
        with patch.object(wcl_api, "get_fight_details_with_compare_type", return_value=details):
            result = await wcl_api.get_fight_details(None, None, "ABC12", 3, 1, 5, "dps")
        self.assertEqual(result["scraped_parses"]["Raider"], {"rankPercent": 92, "bracketPercent": 0})
        self.assertIn("damage-done", self.cdp.url)
        await self.scrape("hps")
        self.assertIn("healing", self.cdp.url)
        self.legacy.assert_not_called()

    async def test_challenge_auto_resolves(self):
        self.cdp.content = "challenge"

        async def resolve_after_delay():
            await asyncio.sleep(0.5)
            self.cdp.content = TABLE

        task = asyncio.create_task(resolve_after_delay())
        result = await self.scrape()
        await task
        self.assertIn("Raider", result)

    async def test_logged_out_table_adds_saved_login_once(self):
        self.cdp.content = NO_PARSE_TABLE
        self.cdp.after_reload = TABLE
        saved = "remember_web_59ba=abc; cf_clearance=xyz; __cf_bm=q; wcl_session=s1"
        self.enterContext(patch.object(desktop, "_injected", None))
        with patch.object(scraper, "_scrape_cookies", return_value=saved):
            result = await self.scrape()
            self.assertEqual(result["Raider"]["rankPercent"], 92)
            self.assertEqual(self.cdp.cookies_set, ["remember_web_59ba", "wcl_session"])
            self.assertEqual(self.cdp.reloads, 1)

            # Same saved cookies and still logged out: no second attempt.
            self.cdp.content = NO_PARSE_TABLE
            with patch.object(desktop, "PARSE_WAIT_SECONDS", 1):
                self.assertEqual(await self.scrape(), {})
            self.assertEqual(self.cdp.reloads, 1)
        self.legacy.assert_not_called()

    async def test_waits_for_parses_filled_in_after_the_table(self):
        self.cdp.content = NO_PARSE_TABLE

        async def fill_in_parses():
            await asyncio.sleep(2)
            self.cdp.content = TABLE

        task = asyncio.create_task(fill_in_parses())
        with patch.object(scraper, "_scrape_cookies", return_value=""):
            result = await self.scrape()
        await task
        self.assertEqual(result["Raider"]["rankPercent"], 92)
        self.assertEqual(self.cdp.reloads, 0)

    async def test_persistent_challenge_returns_empty(self):
        self.cdp.content = "challenge"
        with patch.object(desktop, "_click_challenge", new_callable=AsyncMock, return_value=False), \
                patch.object(desktop, "CHALLENGE_SECONDS", 3):
            result = await self.scrape()
        self.assertEqual(result, {})
        self.assertFalse(desktop.paused())

    async def test_api_rankings_do_not_start_browser(self):
        details = {"rankings": {"data": [{"roles": {}}]}}
        with patch.object(wcl_api, "get_fight_details_with_compare_type", return_value=details):
            result = await wcl_api.get_fight_details(None, None, "ABC12", 3, 1, 5, "dps", is_kill=True)
        self.assertIs(details, result)
        self.assertFalse(self.cdp.calls)

    async def test_offline_never_falls_back_to_cookies(self):
        with patch.object(desktop, "_tab_ws", side_effect=TimeoutError):
            self.assertEqual(await self.scrape(), {})
        self.legacy.assert_not_called()

    async def test_startup_handles_slow_browser(self):
        client = SimpleNamespace()
        attempt = 0

        async def slow_fetch(*args, **kwargs):
            nonlocal attempt
            attempt += 1
            if attempt <= 1:
                return "offline", {}
            return "home", {}

        with patch.object(command, "_test_fight", return_value=("ABC12", {"id": 3})), \
                patch.object(desktop, "fetch", side_effect=slow_fetch), \
                patch.object(command.asyncio, "sleep", new_callable=AsyncMock):
            command.start_desktop(client)
            command.start_desktop(client)
            await client.wcl_startup_task
        self.assertFalse(desktop.paused())

    async def test_disabled_desktop_does_not_start(self):
        client = SimpleNamespace()
        with patch.dict(os.environ, WCL_DESKTOP=""):
            command.start_desktop(client)
        self.assertFalse(hasattr(client, "wcl_startup_task"))

    async def test_no_report_and_invalid_report(self):
        state, _ = await desktop.fetch(None, None, "dps", scraper.parse_table_response, admin=True)
        self.assertEqual(state, "home")
        self.assertEqual(self.cdp.url, "https://www.warcraftlogs.com/")
        with self.assertRaises(ValueError):
            desktop.report_url("../login", 1, "dps")

    async def test_command_permissions_and_private_recheck(self):
        client = discord.Client(intents=discord.Intents.none())
        tree = discord.app_commands.CommandTree(client)
        command.setup(tree)
        callback = tree.get_command("wcl_session").callback
        permissions = SimpleNamespace(administrator=False, manage_guild=False)
        interaction = Mock(response=AsyncMock(), followup=AsyncMock(),
                           user=SimpleNamespace(guild_permissions=permissions))
        await callback(interaction)
        interaction.response.send_message.assert_awaited_once()
        self.assertFalse(self.cdp.calls)
        permissions.manage_guild = True
        with patch.object(command, "_test_fight", return_value=("ABC12", {"id": 3, "kill": False})):
            await callback(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        sent = interaction.followup.send.await_args
        self.assertTrue(sent.kwargs["ephemeral"])
        buttons = sent.kwargs["view"].children
        self.assertEqual([button.label for button in buttons], ["Test again", "Log in with cookies"])
        interaction.response.defer.reset_mock()
        with patch.object(command, "_test_fight", return_value=("ABC12", {"id": 3, "kill": False})):
            await buttons[0].callback(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        permissions.manage_guild = False
        await buttons[0].callback(interaction)
        await buttons[1].callback(interaction)
        self.assertEqual(interaction.response.send_message.await_count, 3)
        interaction.response.send_modal.assert_not_awaited()
        self.legacy.assert_not_called()
