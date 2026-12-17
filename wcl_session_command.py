# wcl_session_command.py
"""
/wcl_session - the bot's Warcraft Logs browser session, managed from Discord.

With docker-compose.wcl.yml the bot controls a dedicated Chromium via CDP and
handles Cloudflare challenges automatically.  Without it the bot uses the legacy
workflow and borrows cookies from an admin's browser (see wcl_web_scraper).
Admins can check the session on demand.  The bot sends no session alerts.
"""

import asyncio

import aiohttp
import discord
from discord import app_commands

import wcl_desktop
import wcl_web_scraper as scraper

HOW_TO_COPY = (
    "1. Log in to warcraftlogs.com (tick *remember me*) and open any report; pass the check if it shows one.\n"
    "2. F12 → **Network** → reload → click the top request to warcraftlogs.com → **Request Headers**.\n"
    "3. Copy the whole **Cookie** value, and the **User-Agent** value, from that same browser.\n"
    "4. Run `/wcl_session` here → **Paste new cookies**."
)


def _is_admin(interaction: discord.Interaction) -> bool:
    perms = getattr(interaction.user, 'guild_permissions', None)
    return bool(perms and (perms.administrator or perms.manage_guild))


def _ago(epoch):
    return f"<t:{int(epoch)}:R>" if epoch else "never"


def _status_embed(info, test=None):
    status = info['status']
    if status == 'none':
        line, color = "➖ **Not set** - wipes show no parses", 0x95a5a6
    elif status == 'rejected':
        line, color = f"⚠️ **Rejected by Warcraft Logs** {_ago(info['rejected_at'])} - wipes show no parses", 0xe67e22
    else:
        line, color = "✅ **Set**" + (f" - last worked {_ago(info['last_ok_at'])}" if info['last_ok_at'] else
                                      " - not used since it was set"), 0x2ecc71

    embed = discord.Embed(title="Warcraft Logs browser session", description=line, color=color)
    embed.set_footer(text="Manual session mode • Use docker-compose.wcl.yml to enable automatic Chromium.")
    if test is not None:
        ok, detail = test
        verdict = ("✅ Test passed" if ok else "⚠️ Test failed: Warcraft Logs still shows its human check" if ok is False
                   else "❔ Test inconclusive")
        embed.add_field(name=verdict, value=detail[:1000], inline=False)
        if ok is False:
            embed.add_field(name="Usually this means", value=(
                "• the **User-Agent** doesn't exactly match the browser the cookies came from, or\n"
                "• the cookies were copied before passing the check, or\n"
                "• Cloudflare won't accept the session from the bot's server at all - then wipe parses "
                "can't be fetched and only kills will show them."), inline=False)

    if info['source'] == 'database' and info['updated_by'] and str(info['updated_by']).isdigit():
        source = f"Set with /wcl_session by <@{info['updated_by']}> {_ago(info['updated_at'])}"
    elif info['source'] == 'database':
        source = f"From the WCL_SCRAPE_COOKIES env var {_ago(info['updated_at'])}"
    elif info['source'] == 'env':
        source = "WCL_SCRAPE_COOKIES env var (database unavailable)"
    else:
        source = "-"
    embed.add_field(name="Source", value=source, inline=False)
    if info['cookie_names']:
        names = ', '.join(n if len(n) <= 24 else n[:21] + '…' for n in info['cookie_names'])
        embed.add_field(name="Cookies", value=names[:1000], inline=False)
    embed.add_field(name="User agent", value=f"`{(info['user_agent'] or 'default (not set)')[:200]}`", inline=False)
    if status != 'ok':
        embed.add_field(name="How to refresh it", value=HOW_TO_COPY, inline=False)
    return embed


async def _test_fight():
    """The latest posted report and one of its boss fights, so the test hits a real damage table."""
    try:
        from database import get_db_connection
        from wcl_api import get_fights_from_report, get_wcl_token

        def latest_code():
            conn = get_db_connection()
            if not conn:
                return None
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT log_code FROM posted_logs ORDER BY posted_at DESC LIMIT 1")
                    row = cur.fetchone()
                return row[0] if row else None
            finally:
                conn.close()

        code = await asyncio.to_thread(latest_code)
        if not code:
            return None, None
        async with aiohttp.ClientSession() as session:
            token = await get_wcl_token(session)
            fights = await get_fights_from_report(session, token, code) if token else []
        fights = [f for f in fights or [] if f.get('encounterID')]
        if wcl_desktop.enabled():
            wipes = [f for f in fights if f.get('kill') is False]
            fights = wipes or fights
        return code, (fights[-1] if fights else None)
    except Exception as e:
        print(f"[WARN] /wcl_session: no report to test with ({e})")
        return None, None


class SessionModal(discord.ui.Modal, title="Warcraft Logs browser session"):
    def __init__(self, current_user_agent):
        super().__init__()
        self.cookies = discord.ui.TextInput(
            label="Cookie header", style=discord.TextStyle.paragraph, max_length=4000, required=True,
            placeholder="remember_web_…=…; human_verified=…; cf_clearance=…; XSRF-TOKEN=…; wcl_session=…")
        self.cookies_more = discord.ui.TextInput(
            label="Cookie header, continued (only if cut off)", style=discord.TextStyle.paragraph,
            max_length=4000, required=False, placeholder="The rest, if the header was over 4000 characters")
        self.user_agent = discord.ui.TextInput(
            label="User agent of that same browser", style=discord.TextStyle.paragraph, max_length=500,
            required=False, default=((current_user_agent or '')[:500] or None),
            placeholder="Mozilla/5.0 (Windows NT 10.0; Win64; x64) … Chrome/… Safari/537.36")
        for item in (self.cookies, self.cookies_more, self.user_agent):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        if not _is_admin(interaction):
            await interaction.response.send_message("Only server admins can change this.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        raw = self.cookies.value.strip() + self.cookies_more.value.strip()
        user_agent = ' '.join(self.user_agent.value.split())
        try:
            await asyncio.to_thread(scraper.save_session, raw, user_agent, interaction.user.id)
        except ValueError:
            await interaction.followup.send("❌ Couldn't find any cookies in that - paste the whole `Cookie` "
                                            "header value (`name=value; name=value; …`).", ephemeral=True)
            return
        except Exception as e:
            print(f"[ERROR] /wcl_session: saving failed: {e}")
            await interaction.followup.send(f"❌ Couldn't save the session: {e}", ephemeral=True)
            return
        print(f"[CMD] WCL browser session updated by {interaction.user} ({interaction.user.id})")

        if wcl_desktop.enabled():
            await _check_desktop(interaction)
            return
        code, fight = await _test_fight()
        test = await scraper.test_session(code, fight)
        info = await asyncio.to_thread(scraper.session_info)
        await interaction.followup.send(content="Saved - it's used from now on, and kept across restarts.",
                                        embed=_status_embed(info, test), ephemeral=True)


class SessionView(discord.ui.View):
    def __init__(self, current_user_agent):
        super().__init__(timeout=600)
        self.current_user_agent = current_user_agent

    @discord.ui.button(label="Paste new cookies", style=discord.ButtonStyle.primary, emoji="🍪")
    async def paste(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not _is_admin(interaction):
            await interaction.response.send_message("Only server admins can change this.", ephemeral=True)
            return
        await interaction.response.send_modal(SessionModal(self.current_user_agent))

    @discord.ui.button(label="Test now", style=discord.ButtonStyle.secondary, emoji="🔎")
    async def test(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not _is_admin(interaction):
            await interaction.response.send_message("Only server admins can do this.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        code, fight = await _test_fight()
        test = await scraper.test_session(code, fight)
        info = await asyncio.to_thread(scraper.session_info)
        await interaction.followup.send(embed=_status_embed(info, test), ephemeral=True)


def _desktop_help():
    return ("The bot handles Cloudflare challenges automatically. "
            "If the browser container isn't reachable, check that the wcl-browser "
            "service is running (`docker compose ps wcl-browser`).")


DESKTOP_LOGIN_HELP = (
    "The damage table loaded without its **Parse %** column, so the bot's browser is most likely "
    "not logged in to Warcraft Logs. To log it in once:\n"
    "1. Log in to warcraftlogs.com in your own browser (tick *remember me*).\n"
    "2. F12 → **Network** → reload → click the top request to warcraftlogs.com → **Request Headers**.\n"
    "3. Copy the whole **Cookie** value, press **Log in with cookies** below and paste it "
    "(the user agent field can stay empty).\n"
    "The bot copies only the login cookies into its browser, which keeps them from then on."
)


async def _open_on_startup():
    code, fight = await _test_fight()
    # The browser container can take longer to start than the bot.
    for delay in (0, 5, 15, 30):
        if delay:
            await asyncio.sleep(delay)
        state, _ = await scraper.read_desktop(code, fight and fight['id'], 'dps')
        if state != 'offline':
            break
    print(f"[WCL] Chromium startup check: {state}")


def start_desktop(client):
    """Start once per process, even when Discord reconnects."""
    if wcl_desktop.enabled() and not hasattr(client, 'wcl_startup_task'):
        client.wcl_startup_task = asyncio.create_task(_open_on_startup())


async def _check_desktop(interaction):
    code, fight = await _test_fight()
    state, data = await scraper.read_desktop(code, fight and fight['id'], 'dps', admin=True)
    kind = "kill" if fight and fight.get('kill') else "wipe"
    message = {
        'manual': "Cloudflare challenge didn't auto-resolve. The bot will keep trying on the next request.",
        'offline': "Couldn't reach the browser. Check the wcl-browser service.",
        'home': "Browser is online. No posted boss fight was available to test.",
        'empty': DESKTOP_LOGIN_HELP,
        'ready': f"Read damage parses for **{len(data)} players** from a {kind}.",
    }[state]
    if state == 'ready' and kind == 'kill':
        message += " No wipe was available to test."
    if state not in ('ready', 'home', 'empty'):
        message += "\n\n" + _desktop_help()
    await interaction.followup.send(message, view=DesktopView(), ephemeral=True)


class DesktopView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=600)

    @discord.ui.button(label="Test again", style=discord.ButtonStyle.primary)
    async def test(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not _is_admin(interaction):
            await interaction.response.send_message("Only server admins can do this.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await _check_desktop(interaction)

    @discord.ui.button(label="Log in with cookies", style=discord.ButtonStyle.secondary, emoji="🍪")
    async def log_in(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not _is_admin(interaction):
            await interaction.response.send_message("Only server admins can do this.", ephemeral=True)
            return
        await interaction.response.send_modal(SessionModal(None))


def setup(tree: app_commands.CommandTree):
    """Register the on-demand session check."""

    @tree.command(name="wcl_session",
                  description="Admin: open and test the Warcraft Logs browser session for wipe parses")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def wcl_session_command(interaction: discord.Interaction):
        if not _is_admin(interaction):
            await interaction.response.send_message("Only server admins can use this.", ephemeral=True)
            return
        # A fresh session lookup can take longer than Discord's initial response window.
        await interaction.response.defer(ephemeral=True, thinking=True)
        if wcl_desktop.enabled():
            await _check_desktop(interaction)
            return
        try:
            info = await asyncio.wait_for(asyncio.to_thread(scraper.session_info), timeout=20)
        except Exception as exc:
            print(f"[WARN] /wcl_session: status lookup failed ({type(exc).__name__})")
            await interaction.followup.send("Couldn't load the saved session. Check the database and try again.",
                                            ephemeral=True)
            return
        await interaction.followup.send(embed=_status_embed(info), view=SessionView(info['user_agent']),
                                        ephemeral=True)
