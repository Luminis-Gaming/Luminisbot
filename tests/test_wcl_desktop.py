"""Exercise the private desktop through a local stand-in for Selenium Grid."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from aiohttp import web
from aiohttp.test_utils import TestServer

import wcl_api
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


class TestDesktop(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.url = None
        self.content = TABLE
        self.calls = []
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.grid)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.enterContext(patch.dict(os.environ, WCL_DESKTOP="1", WCL_DESKTOP_ADMIN=""))
        self.enterContext(patch.object(desktop, "DRIVER", str(server.make_url("")).rstrip("/")))
        self.enterContext(patch.object(desktop, "_paused", False))
        self.legacy = self.enterContext(patch.object(scraper, "_load_session", side_effect=AssertionError))

    async def grid(self, request):
        self.calls.append(request.path)
        if request.path == "/status":
            active = {"sessionId": "one"} if self.url else None
            value = {"nodes": [{"slots": [{"session": active}]}]}
        elif request.path == "/session":
            self.url = "blank"
            value = {"sessionId": "one"}
        elif request.path == "/session/one/url":
            self.url = (await request.json())["url"]
            value = None
        elif request.path == "/session/one/execute/sync":
            target, = (await request.json())["args"]
            if self.url == "blank" or self.content == "manual":
                value = "blank" if self.url == "blank" else "manual"
            else:
                value = self.content if target == self.url else "other"
        else:
            raise web.HTTPNotFound()
        return web.json_response({"value": value})

    async def scrape(self, metric="dps"):
        return await scraper.scrape_wcl_web_data(None, "ABC12", 3, 0, 5000, 1, metric)

    async def test_wipe_and_healing_share_desktop_without_legacy_credentials(self):
        details = {"rankings": {"data": []}, "fights": [{"id": 3, "startTime": 0, "endTime": 5000}]}
        with patch.object(wcl_api, "get_fight_details_with_compare_type", return_value=details):
            result = await wcl_api.get_fight_details(None, None, "ABC12", 3, 1, 5, "dps")
        self.assertEqual(result["scraped_parses"]["Raider"], {"rankPercent": 92, "bracketPercent": 0})
        self.assertEqual(self.url, "https://www.warcraftlogs.com/reports/ABC12?fight=3&type=damage-done")
        await self.scrape("hps")
        self.assertTrue(self.url.endswith("fight=3&type=healing"))
        self.assertEqual(self.calls.count("/session"), 1)
        self.legacy.assert_not_called()

    async def test_check_pauses_until_admin_verifies_without_leaving_the_page(self):
        self.content = "manual"
        self.assertEqual(await self.scrape(), {})
        self.assertEqual(scraper.session_status(), "rejected")
        count = len(self.calls)
        await self.scrape("hps")
        self.assertEqual(self.calls[count:], ["/status", "/session/one/execute/sync"])
        state, _ = await desktop.fetch("ABC12", 4, "dps", scraper.parse_table_response, admin=True)
        self.assertEqual(state, "manual")
        self.assertEqual(self.calls.count("/session/one/url"), 1)
        self.content = TABLE
        self.assertIn("Raider", await self.scrape())
        self.assertFalse(desktop.paused())
        self.assertIn("Raider", await self.scrape("hps"))

    async def test_interrupted_verification_waits_for_admin_on_new_browser(self):
        self.content = "manual"
        await self.scrape()
        self.url = None
        self.content = TABLE
        self.assertEqual(await self.scrape(), {})
        self.assertEqual(self.calls.count("/session/one/url"), 1)
        state, _ = await scraper.read_desktop("ABC12", 3, "dps", admin=True)
        self.assertEqual(state, "ready")

    async def test_api_rankings_do_not_start_browser(self):
        details = {"rankings": {"data": [{"roles": {}}]}}
        with patch.object(wcl_api, "get_fight_details_with_compare_type", return_value=details):
            result = await wcl_api.get_fight_details(None, None, "ABC12", 3, 1, 5, "dps", is_kill=True)
        self.assertIs(details, result)
        self.assertFalse(self.calls)

    async def test_driver_failure_never_falls_back_to_cookies(self):
        with patch.object(desktop, "_browser", side_effect=TimeoutError):
            self.assertEqual(await self.scrape(), {})
        self.legacy.assert_not_called()

    async def test_startup_handles_slow_grid_and_stops_at_human_check(self):
        client = SimpleNamespace()
        self.content = "manual"
        with patch.object(command, "_test_fight", return_value=("ABC12", {"id": 3})) as latest, \
                patch.object(desktop, "_browser", side_effect=[TimeoutError, "/session/one"]), \
                patch.object(command.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            command.start_desktop(client)
            command.start_desktop(client)
            await client.wcl_startup_task
            latest.assert_awaited_once()
            sleep.assert_awaited_once_with(5)
        self.assertTrue(desktop.paused())

    async def test_disabled_desktop_does_not_start(self):
        client = SimpleNamespace()
        with patch.dict(os.environ, WCL_DESKTOP=""):
            command.start_desktop(client)
        self.assertFalse(hasattr(client, "wcl_startup_task"))

    async def test_no_report_and_invalid_report(self):
        state, _ = await desktop.fetch(None, None, "dps", scraper.parse_table_response, admin=True)
        self.assertEqual(state, "home")
        self.assertEqual(self.url, "https://www.warcraftlogs.com/")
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
        self.assertFalse(self.calls)
        permissions.manage_guild = True
        with patch.object(command, "_test_fight", return_value=("ABC12", {"id": 3, "kill": False})):
            await callback(interaction)
        sent = interaction.followup.send.await_args
        self.assertTrue(sent.kwargs["ephemeral"])
        self.assertIn("wipe", sent.args[0])
        buttons = sent.kwargs["view"].children
        self.assertEqual([button.label for button in buttons], ["Test again"])
        permissions.manage_guild = False
        await buttons[0].callback(interaction)
        self.assertEqual(interaction.response.send_message.await_count, 2)
        self.legacy.assert_not_called()
