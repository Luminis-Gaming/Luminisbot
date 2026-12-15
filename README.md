# 🤖 LuminisBot - Self-Hosted Discord Bot

A Discord bot for Warcraft Logs integration, raid event management, and guild coordination, optimized for self-hosted deployment.

## ✨ Features

- **📊 Warcraft Logs Integration** - Automatic log posting with DPS/HPS/Deaths analysis
- **🗓️ Raid Event System** - Create events with signup buttons and role selection
- **🎮 WoW Addon** - Display Discord events in-game with one-click invites
- **🔗 Battle.net Integration** - Link WoW characters to Discord accounts
- **📝 Auto Log Detection** - Automatically posts new logs to configured channels

## 🚀 Quick Setup

### Prerequisites
- Docker and Docker Compose
- A NAS or self-hosted server

### Deployment

1. **Clone the repository**
   ```bash
   git clone https://github.com/Luminis-Gaming/Luminisbot.git
   cd Luminisbot
   ```

2. **Configure environment**
   ```bash
   cp .env.template .env
   nano .env  # Fill in your credentials
   ```

3. **Deploy with auto-updates**
   ```bash
   docker-compose up -d
   ```

That's it! The bot will automatically update when you push changes to the main branch.

## 🔧 Configuration

Edit the `.env` file with your credentials:

- `DISCORD_BOT_TOKEN` - Your Discord bot token
- `WCL_CLIENT_ID` - Warcraft Logs API client ID
- `WCL_CLIENT_SECRET` - Warcraft Logs API client secret
- `BLIZZARD_CLIENT_ID` - Battle.net API client ID (for character linking)
- `BLIZZARD_CLIENT_SECRET` - Battle.net API client secret
- `BLIZZARD_REDIRECT_URI` - OAuth callback URL (your server)
- `POSTGRES_PASSWORD` - Database password
- `RECORDER_EMAIL` - Warcraft Recorder email (optional)
- `RECORDER_PASSWORD` - Warcraft Recorder password (optional)

### Private Chromium desktop for wipe parses

The bot uses the Warcraft Logs API first. When rankings are missing, it can read
the damage or healing table in a dedicated Chromium window. You handle sign-in
and any human checks in that window. The browser profile stays in the
`wcl_browser_home` Docker volume. Treat the volume and its backups as sensitive.

1. Deploy a bot image containing this change. For browser access without SSH,
   set these values in the NAS stack environment or `.env` once.

   | Setting | Value |
   | --- | --- |
   | `WCL_DESKTOP_ADMIN` | Your exact LuminisBot web admin username, case-sensitive |
   | `WCL_DESKTOP_PASSWORD` | A separate random alphanumeric password for the desktop |
   | `RAID_ANALYSIS_PUBLIC_URL` | Your usual HTTPS admin site origin, without a path |

   The existing HTTPS reverse proxy must preserve the Host header and support
   WebSocket upgrades on `/admin/wcl-desktop/socket`. Keep ports 7900 and 4444
   off the public internet. Only the named admin can open the viewer, and a
   required account password change must be completed first. Leave
   `WCL_SCRAPE_COOKIES` and `WCL_SCRAPE_USER_AGENT` empty. Desktop mode ignores
   any previously saved database session and leaves it untouched.
2. Use both Compose files for deployment and subsequent updates.

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.wcl.yml up -d
   ```

3. The bot opens or reconnects to Chromium automatically on startup. It tests
   the latest posted report's last wipe, a kill if there are no wipes, or the
   WCL home page if no fight is available. If the session works, you're done.
4. When a check appears, click **Open Chromium** on the admin site or in the
   private reply to `/wcl_session`. You can bookmark `/admin/wcl-desktop`.
   Sign in to the site if needed, enter the desktop password, complete any
   prompts in Chromium and click **Disconnect**. The viewer disconnects after
   ten minutes. Leave Chromium running. The next lookup resumes
   automatically after verification. Click **Test again** in Discord to check
   immediately. While verification is pending, the bot leaves the page alone
   and continues posting API data without sending session DMs.

If verification loops, stop retrying in the desktop. [Cloudflare lists Selenium
as unsupported for production challenges](https://developers.cloudflare.com/cloudflare-challenges/reference/supported-browsers/).
Use the damage or healing link below the Discord table to open the selected
pull in your usual browser. This does not authorize the bot or import percentiles.

Leaving `WCL_DESKTOP_ADMIN` blank disables the HTTPS viewer. The local viewer
at <http://127.0.0.1:7900/> remains available on the Docker host. Anyone with
desktop access can use the signed-in profile. Only sign in with an account
whose reports you intend the bot to access. If Chromium is unavailable, the
bot still posts the API data. Without the optional Compose file, the existing
manual session command remains available.

## 🎮 WoW Addon

LuminisBot includes a World of Warcraft addon that displays your Discord raid events in-game!

**Features:**
- View all upcoming events from Discord
- See all signups with roles and specs
- One-click invite all signed-up players
- Automatic cross-realm name formatting

**Installation:** See [`wow_addon/README.md`](wow_addon/README.md) for user instructions

**For Developers:** See [`wow_addon/SETUP.md`](wow_addon/SETUP.md) for technical details

## 📋 Services Included

- **LuminisBot** - The Discord bot application
- **PostgreSQL** - Database for storing configurations
- **Watchtower** - Automatic image updates

## 🔄 Auto-Updates

The setup includes Watchtower which automatically:
- Checks for new images every 5 minutes
- Pulls and restarts with updated versions
- Cleans up old Docker images

## 📊 Monitoring

```bash
# Check service status
docker-compose ps

# View bot logs
docker-compose logs -f luminisbot

# View all logs
docker-compose logs -f
```

## 🛠️ Development

For development, the repository includes:
- GitHub Actions for automatic image building
- Source code for the Discord bot
- Database migration scripts

When you push to `main`, GitHub Actions automatically builds and publishes a new Docker image, which Watchtower will deploy to your server within 5 minutes.

## 📦 Architecture

```
GitHub Push → GitHub Actions → Build Image → Push to GHCR → Watchtower Pulls → Auto-Deploy
```

This ensures your self-hosted bot is always running the latest version without manual intervention.
