# wcl_web_scraper.py
# Web scraping functionality for WCL data

import asyncio
import hashlib
import os
import re
import time
from http.cookies import SimpleCookie

import aiohttp
import psycopg2
from bs4 import BeautifulSoup
from yarl import URL

import wcl_desktop

WCL_ORIGIN = URL('https://www.warcraftlogs.com')
DEFAULT_USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36'

# A rejected session isn't retried until this long after the rejection (or until new cookies
# are saved with /wcl_session), so a dead session doesn't hit WCL on every log view.
RETRY_REJECTED_AFTER = 6 * 3600
# How often a working session's "last worked" time is written to the database, at most.
LAST_OK_WRITE_INTERVAL = 3600

# ---------------------------------------------------------------------------------------------
# Browser session (wipe parses only exist on the website, behind WCL's human check)
#
# The cookies and user agent live in the wcl_browser_session table, set with the /wcl_session
# Discord command. WCL_SCRAPE_COOKIES / WCL_SCRAPE_USER_AGENT still work: they're used when
# the table is empty, and win whenever the env value changes (so editing .env still works).
# Cookies WCL rotates (wcl_session, XSRF-TOKEN, cf_clearance) are written back to the table
# after each successful scrape, so a restart or deploy doesn't revert to stale ones.
# When WCL rejects the session, store the status for /wcl_session.
# ---------------------------------------------------------------------------------------------

_session = None       # {'cookies', 'user_agent', 'updated_by', 'updated_at', 'last_ok_at', 'rejected_at', 'source'}
_browser_jar = None   # cookie jar shared across scrapes, seeded from _session['cookies']


def ensure_schema(cursor):
    """Create the browser session table (called from run_migrations)."""
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS wcl_browser_session (
            id INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
            cookies TEXT NOT NULL,
            user_agent TEXT,
            updated_by TEXT,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            last_ok_at TIMESTAMP WITH TIME ZONE,
            rejected_at TIMESTAMP WITH TIME ZONE,
            env_hash TEXT
        );
    """)
    cursor.execute("GRANT ALL PRIVILEGES ON TABLE wcl_browser_session TO luminisbot;")


def _db_run(sql, params=(), fetch=False):
    conn = psycopg2.connect(
        host=os.getenv('DB_HOST', 'postgres'),
        port=os.getenv('DB_PORT', '5432'),
        database=os.getenv('DB_NAME', 'luminisbot'),
        user=os.getenv('DB_USER', 'luminisbot'),
        password=os.getenv('DB_PASSWORD', 'changeme123'),
        connect_timeout=5,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone() if fetch else None
        conn.commit()
        return row
    finally:
        conn.close()


def _env_cookies():
    return normalize_cookie_header(os.getenv('WCL_SCRAPE_COOKIES') or '')


def _env_user_agent():
    return (os.getenv('WCL_SCRAPE_USER_AGENT') or '').strip()


def _hash(text):
    return hashlib.sha256(text.encode()).hexdigest() if text else None


def normalize_cookie_header(raw):
    """
    A Cookie header as pasted from DevTools: drops a leading 'cookie' / 'Cookie:' label,
    line breaks and stray quotes, so a sloppy copy still works.
    """
    text = ' '.join((raw or '').split()).strip().strip('"\'')
    text = re.sub(r'^cookie\s*:?\s*', '', text, flags=re.IGNORECASE)
    parts = [p.strip() for p in text.split(';') if '=' in p]
    return '; '.join(parts)


def _parse_cookie_header(header):
    pairs = {}
    for part in (header or '').split(';'):
        if '=' in part:
            key, value = part.strip().split('=', 1)
            pairs[key] = value
    return pairs


DB_RETRY_SECONDS = 300  # with the database down, the env vars are used and the DB retried this often
_db_retry_at = 0.0


def _load_session():
    """The current session: from the database, else the env vars. Cached after a good DB read."""
    global _session, _browser_jar, _db_retry_at
    if _session is not None and not (_session['source'] == 'env' and time.time() >= _db_retry_at):
        return _session

    env_cookies, env_ua = _env_cookies(), _env_user_agent()
    try:
        row = _db_run("""
            SELECT cookies, user_agent, updated_by, EXTRACT(EPOCH FROM updated_at),
                   EXTRACT(EPOCH FROM last_ok_at), EXTRACT(EPOCH FROM rejected_at), env_hash
            FROM wcl_browser_session WHERE id = 1
        """, fetch=True)
    except Exception as e:
        print(f"[WARN] WCL session: database unavailable ({str(e).strip().splitlines()[0]}) - using WCL_SCRAPE_COOKIES")
        _db_retry_at = time.time() + DB_RETRY_SECONDS
        if _session is None or _session['source'] != 'env':
            _session = {'cookies': env_cookies, 'user_agent': env_ua, 'updated_by': None, 'updated_at': None,
                        'last_ok_at': None, 'rejected_at': None, 'source': 'env'}
            _browser_jar = None
        return _session

    if env_cookies and (not row or row[6] != _hash(env_cookies)):
        # New (or changed) env value: it wins over whatever the table holds
        try:
            _store(env_cookies, env_ua, 'env', env_hash=_hash(env_cookies))
            print("[DEBUG] WCL session: stored the cookies from WCL_SCRAPE_COOKIES")
            return _session
        except Exception as e:
            print(f"[WARN] WCL session: could not store WCL_SCRAPE_COOKIES ({e})")
            _db_retry_at = time.time() + DB_RETRY_SECONDS
            row = None

    if row and row[0]:
        _session = {'cookies': row[0], 'user_agent': row[1] or '', 'updated_by': row[2],
                    'updated_at': float(row[3]) if row[3] else None,
                    'last_ok_at': float(row[4]) if row[4] else None,
                    'rejected_at': float(row[5]) if row[5] else None, 'source': 'database'}
    else:
        _session = {'cookies': env_cookies, 'user_agent': env_ua, 'updated_by': None, 'updated_at': None,
                    'last_ok_at': None, 'rejected_at': None, 'source': 'env' if env_cookies else 'none'}
    _browser_jar = None
    return _session


def _store(cookies, user_agent, updated_by, env_hash=None):
    """Save a new session (resets the rejected status) and use it from now on."""
    global _session, _browser_jar
    _db_run("""
        INSERT INTO wcl_browser_session (id, cookies, user_agent, updated_by, updated_at, last_ok_at, rejected_at, env_hash)
        VALUES (1, %s, %s, %s, NOW(), NULL, NULL, %s)
        ON CONFLICT (id) DO UPDATE SET
            cookies = EXCLUDED.cookies, user_agent = EXCLUDED.user_agent, updated_by = EXCLUDED.updated_by,
            updated_at = NOW(), last_ok_at = NULL, rejected_at = NULL,
            env_hash = COALESCE(EXCLUDED.env_hash, wcl_browser_session.env_hash)
    """, (cookies, user_agent or None, updated_by, env_hash))
    _session = {'cookies': cookies, 'user_agent': user_agent or '', 'updated_by': updated_by,
                'updated_at': time.time(), 'last_ok_at': None, 'rejected_at': None, 'source': 'database'}
    _browser_jar = None


def save_session(cookies, user_agent, updated_by):
    """Store cookies (and the user agent of the browser they came from) set via /wcl_session."""
    cookies = normalize_cookie_header(cookies)
    if not cookies:
        raise ValueError("No cookies found in that text")
    _store(cookies, (user_agent or '').strip() or _load_session().get('user_agent') or '', str(updated_by))


def session_info():
    """For /wcl_session: what's configured and how it's doing."""
    s = dict(_load_session())
    s['status'] = session_status()
    s['cookie_names'] = sorted(_parse_cookie_header(s['cookies']))
    return s


def session_status():
    """'none' (no cookies), 'rejected' (WCL turned them down) or 'ok' (as far as we know)."""
    if wcl_desktop.enabled():
        return 'rejected' if wcl_desktop.paused() else 'ok'
    s = _load_session()
    if not s['cookies']:
        return 'none'
    return 'rejected' if s['rejected_at'] else 'ok'


def _scrape_cookies():
    """Raw Cookie header copied from a browser session that has passed WCL's human check."""
    return _load_session()['cookies']


def _scrape_user_agent():
    """Should match the browser the cookies came from - Cloudflare ties clearance to the UA."""
    return _load_session()['user_agent'] or DEFAULT_USER_AGENT


def scrape_configured():
    """True when a browser session is configured, so scraping has a chance of working."""
    return wcl_desktop.enabled() or bool(_scrape_cookies())


def _get_browser_jar():
    global _browser_jar
    if _browser_jar is None:
        cookie = SimpleCookie()
        for key, value in _parse_cookie_header(_scrape_cookies()).items():
            cookie[key] = value
        _browser_jar = aiohttp.CookieJar()
        _browser_jar.update_cookies(cookie, response_url=WCL_ORIGIN)
        print(f"[DEBUG] Seeded WCL browser session with {len(cookie)} cookies")
    return _browser_jar


def _jar_cookie_header():
    """The cookies the jar now sends to WCL, as a Cookie header (picks up rotated values)."""
    if _browser_jar is None:
        return ''
    return '; '.join(f"{k}={m.value}" for k, m in _browser_jar.filter_cookies(WCL_ORIGIN).items())


async def _session_worked():
    """WCL accepted the session: persist rotated cookies, clear a rejection, note when it last worked."""
    s = _load_session()
    current = _jar_cookie_header()
    rotated = current and _parse_cookie_header(current) != _parse_cookie_header(s['cookies'])
    stale_ok = not s['last_ok_at'] or time.time() - s['last_ok_at'] > LAST_OK_WRITE_INTERVAL
    if not (rotated or s['rejected_at'] or stale_ok):
        return
    if rotated:
        s['cookies'] = current
    s['rejected_at'] = None
    s['last_ok_at'] = time.time()
    try:
        await asyncio.to_thread(_db_run, """
            UPDATE wcl_browser_session SET cookies = %s, last_ok_at = NOW(), rejected_at = NULL WHERE id = 1
        """, (s['cookies'],))
    except Exception as e:
        print(f"[WARN] WCL session: could not save its state ({e})")


async def _session_rejected():
    """Record the rejection for the status command and retry cooldown."""
    s = _load_session()
    s['rejected_at'] = time.time()
    try:
        await asyncio.to_thread(_db_run, "UPDATE wcl_browser_session SET rejected_at = NOW() WHERE id = 1")
    except Exception as e:
        print(f"[WARN] WCL session: could not save its state ({e})")


def _skip_rejected():
    """True while a rejected session waits out RETRY_REJECTED_AFTER."""
    rejected_at = _load_session()['rejected_at']
    return bool(rejected_at) and time.time() - rejected_at < RETRY_REJECTED_AFTER


def _is_bot_challenge(url, html_content):
    """
    Detect WCL's human-verification page and Cloudflare's interstitial, both of
    which are served with HTTP 200 and would otherwise parse as "no data".
    """
    if 'human-challenge' in (url or ''):
        return True
    markers = ('Just a moment...', 'challenges.cloudflare.com', 'cf-challenge', '__cf_chl')
    return any(marker in html_content for marker in markers)


def _table_url(metric_type, report_code, fight_id, start_time, end_time):
    return (f"https://www.warcraftlogs.com/reports/table/{metric_type}/{report_code}/{fight_id}/"
            f"{start_time}/{end_time}/source/0/0/0/0/0/0/-1.0.-1.-1/-1/Any/Any/0/3014")


def _ajax_headers(main_page_url, user_agent):
    return {
        'User-Agent': user_agent,
        'Accept': '*/*',
        'Accept-Language': 'en-US,en;q=0.9',
        'Accept-Encoding': 'gzip, deflate, br, zstd',
        'Cache-Control': 'no-cache',
        'Pragma': 'no-cache',
        'Priority': 'u=1, i',
        'Referer': main_page_url,
        'Sec-Ch-Ua': '"Not)A;Brand";v="8", "Chromium";v="138", "Google Chrome";v="138"',
        'Sec-Ch-Ua-Mobile': '?0',
        'Sec-Ch-Ua-Platform': '"Windows"',
        'Sec-Fetch-Dest': 'empty',
        'Sec-Fetch-Mode': 'cors',
        'Sec-Fetch-Site': 'same-origin',
        'X-Requested-With': 'XMLHttpRequest'
    }


async def _handle_table_response(table_response, browser_session=False):
    """Validate the table endpoint response and parse it. Returns {} on any problem."""
    html_content = await table_response.text()

    # Cloudflare's challenge comes as a 403, WCL's own human check as a 200: test before the status
    if _is_bot_challenge(str(table_response.url), html_content):
        if browser_session:
            print("[WARN] WCL rejected the configured browser session (bot challenge). "
                  "Paste fresh cookies with /wcl_session in Discord.")
            await _session_rejected()
        else:
            print("[DEBUG] Table endpoint served a bot challenge - set a browser session with /wcl_session")
        return {}

    if table_response.status != 200:
        print(f"[ERROR] Table endpoint failed with status {table_response.status}")
        return {}

    if browser_session:
        await _session_worked()

    if "Use the API at /v1/docs instead of scraping HTML" in html_content:
        print("[DEBUG] Got anti-scraping message from table endpoint")
        return {}

    if len(html_content) < 500:
        print("[DEBUG] Table endpoint response too short, likely not valid data")
        return {}

    return await parse_table_response(html_content)


async def _scrape_with_browser_session(report_code, fight_id, start_time, end_time, metric_type, main_page_url):
    """Fetch the table using the stored browser session (see _browser_jar)."""
    table_url = _table_url(metric_type, report_code, fight_id, start_time, end_time)
    headers = _ajax_headers(main_page_url, _scrape_user_agent())

    async with aiohttp.ClientSession(cookie_jar=_get_browser_jar()) as session:
        async with session.get(table_url, headers=headers, allow_redirects=True) as table_response:
            return await _handle_table_response(table_response, browser_session=True)


async def _scrape_anonymously(session, report_code, fight_id, start_time, end_time, metric_type, main_page_url):
    """
    Original two-step flow: load the report page for a session cookie, then call the
    table endpoint. Kept for when WCL isn't challenging anonymous traffic.
    """
    initial_headers = {
        'User-Agent': DEFAULT_USER_AGENT,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,image/apng,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9',
        'Accept-Encoding': 'gzip, deflate, br, zstd',
        'DNT': '1',
        'Connection': 'keep-alive',
        'Upgrade-Insecure-Requests': '1',
        'Sec-Fetch-Dest': 'document',
        'Sec-Fetch-Mode': 'navigate',
        'Sec-Fetch-Site': 'none',
        'Sec-Fetch-User': '?1',
        'Cache-Control': 'no-cache',
        'Pragma': 'no-cache',
        'Priority': 'u=0, i',
        'Sec-Ch-Ua': '"Not)A;Brand";v="8", "Chromium";v="138", "Google Chrome";v="138"',
        'Sec-Ch-Ua-Mobile': '?0',
        'Sec-Ch-Ua-Platform': '"Windows"'
    }

    async with session.get(main_page_url, headers=initial_headers, allow_redirects=True) as initial_response:
        if initial_response.status != 200:
            print(f"[ERROR] Failed to get initial page, status: {initial_response.status}")
            return {}

        if _is_bot_challenge(str(initial_response.url), await initial_response.text()):
            print("[DEBUG] Main page served a bot challenge - set a browser session with /wcl_session")
            return {}

        print(f"[DEBUG] Successfully loaded main page: {main_page_url}")

    cookies = {c.key: c.value for c in session.cookie_jar if c.key in ('wcl_session', 'XSRF-TOKEN')}
    if not cookies.get('wcl_session') or not cookies.get('XSRF-TOKEN'):
        print("[ERROR] Failed to extract required cookies")
        return {}

    await asyncio.sleep(1)  # Small delay to mimic human behavior

    table_url = _table_url(metric_type, report_code, fight_id, start_time, end_time)
    async with session.get(table_url, headers=_ajax_headers(main_page_url, DEFAULT_USER_AGENT), allow_redirects=True) as table_response:
        return await _handle_table_response(table_response)


async def test_session(report_code=None, fight=None):
    """
    Try the stored browser session right away (for /wcl_session). With a fight
    ({'id', 'startTime', 'endTime'}) it fetches that fight's damage table - exactly what
    the parse scrape does - else the report page (or WCL's front page).
    Returns (ok, detail): ok is True / False (WCL's human check) / None (couldn't tell).
    """
    if not scrape_configured():
        return None, "no cookies are set"
    if report_code and fight:
        url = _table_url('damage-done', report_code, fight['id'], fight['startTime'], fight['endTime'])
        headers = _ajax_headers(f"https://www.warcraftlogs.com/reports/{report_code}", _scrape_user_agent())
        what = f"the damage table of report {report_code}"
    else:
        url = f"https://www.warcraftlogs.com/reports/{report_code}" if report_code else "https://www.warcraftlogs.com/"
        headers = {'User-Agent': _scrape_user_agent(), 'Accept': 'text/html,application/xhtml+xml,*/*;q=0.8',
                   'Accept-Language': 'en-US,en;q=0.9'}
        what = f"report {report_code}" if report_code else "the WCL front page"
    try:
        async with aiohttp.ClientSession(cookie_jar=_get_browser_jar()) as session:
            async with session.get(url, headers=headers, allow_redirects=True,
                                   timeout=aiohttp.ClientTimeout(total=20)) as response:
                body = await response.text()
                if _is_bot_challenge(str(response.url), body):
                    await _session_rejected()
                    return False, f"WCL showed its human check on {what} (HTTP {response.status})"
                if response.status != 200:
                    return None, f"WCL answered HTTP {response.status} for {what}"
                if fight and not await parse_table_response(body):
                    return None, f"got through to {what}, but found no parse numbers in it"
                await _session_worked()
                return True, f"fetched {what}"
    except Exception as e:
        return None, f"request failed: {e}"


async def _saved_login_cookies():
    return await asyncio.to_thread(_scrape_cookies)


async def read_desktop(report_code, fight_id, metric, *, admin=False):
    return await wcl_desktop.fetch(report_code, fight_id, metric, parse_table_response, admin=admin,
                                   login_cookies=_saved_login_cookies)


async def scrape_wcl_web_data(session, report_code, fight_id, start_time, end_time, encounter_id, metric):
    """
    Scrape parse/ilvl percentages from the WCL website. Used when the GraphQL API has no
    rankings for a fight (wipes). Prefers a configured browser session (/wcl_session),
    otherwise tries anonymously.
    """
    print(f"[DEBUG] Scraping WCL web data for fight {fight_id}")

    if wcl_desktop.enabled():
        _, data = await read_desktop(report_code, fight_id, metric)
        return data

    metric_type = "damage-done" if metric == "dps" else "healing"
    main_page_url = f"https://www.warcraftlogs.com/reports/{report_code}?fight={fight_id}&type={metric_type}"

    try:
        if scrape_configured():
            if _skip_rejected():
                print("[DEBUG] WCL browser session was rejected - skipping the scrape until /wcl_session refreshes it")
                return {}
            print(f"[DEBUG] Scraping URL: {main_page_url}")
            return await _scrape_with_browser_session(report_code, fight_id, start_time, end_time, metric_type, main_page_url)
        return await _scrape_anonymously(session, report_code, fight_id, start_time, end_time, metric_type, main_page_url)
    except Exception as e:
        print(f"[ERROR] Web scraping failed: {e}")
        return {}


def _extract_player_name(row):
    """Extract player name from a table row."""
    name_cell = row.find('td', class_='main-table-name')
    if not name_cell:
        return None

    # The table endpoint links names with href="#"; the live page may link them elsewhere.
    name_link = name_cell.find('a', href='#') or next(
        (a for a in name_cell.find_all('a') if a.get_text(strip=True)), None)
    if not name_link:
        return None

    player_name = name_link.get_text(strip=True)
    return player_name if player_name else None

def _extract_percentage(row, cell_class):
    """Extract percentage value from a table cell."""
    cell = row.find('td', class_=cell_class)
    if not cell:
        return None

    link = cell.find('a')
    if not link:
        # Some views show the number without a link: take the first 0-100 number in the cell.
        match = re.search(r'\d+', cell.get_text(' ', strip=True))
        return int(match.group()) if match and int(match.group()) <= 100 else None

    text = link.get_text(strip=True)
    text_clean = ''.join(c for c in text if c.isdigit())
    return int(text_clean) if text_clean.isdigit() else None

async def parse_table_response(html_content):
    """
    Parse the HTML response from the table endpoint to extract player data.
    """
    try:
        soup = BeautifulSoup(html_content, 'html.parser')

        # Look for the main table with data
        main_table = soup.find('table', {'id': 'main-table-0'})
        if not main_table:
            # Try to find any table with data
            all_tables = soup.find_all('table')
            for table in all_tables:
                rows = table.find_all('tr')
                if len(rows) > 5:  # Table with meaningful data
                    main_table = table
                    break

        if not main_table:
            return {}

        # Look for table rows with data
        table_rows = main_table.find_all('tr', {'id': re.compile(r'main-table-row-\d+-\d+-\d+')})

        if len(table_rows) == 0:
            # Try alternative row selection - look for rows with specific classes
            table_rows = main_table.find_all('tr', class_=re.compile(r'(odd|even)'))
            table_rows = [row for row in table_rows if row.get('id') and 'totals' not in row.get('id', '')]

        if len(table_rows) == 0:
            # Last resort: any row with a player name cell.
            table_rows = [row for row in main_table.find_all('tr') if row.find('td', class_='main-table-name')
                          and 'totals' not in (row.get('id') or '')]

        if len(table_rows) == 0:
            return {}

        # Parse the table data
        scraped_data = {}

        for row in table_rows:
            try:
                player_name = _extract_player_name(row)
                if not player_name:
                    continue

                parse_percent = _extract_percentage(row, 'main-table-performance')
                ilvl_percent = _extract_percentage(row, 'main-table-ilvl-performance')

                # Store the data if we found percentages
                if parse_percent is not None or ilvl_percent is not None:
                    scraped_data[player_name] = {
                        'rankPercent': parse_percent,
                        'bracketPercent': ilvl_percent
                    }

            except Exception:
                continue

        if scraped_data:
            print(f"[DEBUG] Web scraping successful! Got data for {len(scraped_data)} players")
        else:
            first = table_rows[0]
            name_cell = first.find('td', class_='main-table-name')
            print(f"[DEBUG] WCL table parse: {len(table_rows)} rows, none readable. First row "
                  f"id={first.get('id')!r} class={first.get('class')!r} "
                  f"name cell={' '.join(str(name_cell).split())[:300] if name_cell else None!r}")

        return scraped_data

    except Exception as e:
        print(f"[ERROR] Failed to parse table response: {e}")
        return {}
