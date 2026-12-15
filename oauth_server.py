async def handle_unlink(request):
    """
    /unlink endpoint - allows a user to unlink and delete all their WoW data
    Query params: discord_id (required), confirm (optional, must be 'yes' to actually delete)
    """
    discord_id = request.query.get('discord_id')
    confirm = request.query.get('confirm')
    if not discord_id:
        return web.Response(text="Error: Missing discord_id parameter", status=400)

    if confirm != 'yes':
        # Show confirmation page
        return web.Response(
            text=f"""
            <html>
            <head><title>Unlink & Delete Data</title></head>
            <body style='font-family: Arial; text-align: center; padding: 50px;'>
                <h1>⚠️ Unlink & Delete Data</h1>
                <p>This will <b>permanently delete</b> your Battle.net connection and all stored WoW character data for Discord user <code>{discord_id}</code>.</p>
                <form method='get' action='/unlink'>
                    <input type='hidden' name='discord_id' value='{discord_id}' />
                    <input type='hidden' name='confirm' value='yes' />
                    <button type='submit' style='padding: 10px 30px; font-size: 1.2em; background: #c00; color: #fff; border: none; border-radius: 5px;'>Yes, delete everything</button>
                </form>
                <p style='margin-top: 30px;'><a href='/'>Cancel</a></p>
            </body>
            </html>
            """,
            content_type='text/html'
        )

    # Actually delete data
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM wow_characters WHERE discord_id = %s", (discord_id,))
        cursor.execute("DELETE FROM wow_connections WHERE discord_id = %s", (discord_id,))
        conn.commit()
        cursor.close()
        conn.close()
        logger.info(f"[Unlink] Deleted all data for Discord user {discord_id}")
        return web.Response(
            text=f"""
            <html>
            <head><title>Data Deleted</title></head>
            <body style='font-family: Arial; text-align: center; padding: 50px;'>
                <h1>✅ Data Deleted</h1>
                <p>Your Battle.net connection and all WoW character data have been deleted.</p>
                <p>You can now close this window or return to Discord.</p>
            </body>
            </html>
            """,
            content_type='text/html'
        )
    except Exception as e:
        logger.error(f"[Unlink] Error deleting data for {discord_id}: {e}")
        return web.Response(text="Error deleting data", status=500)
"""
OAuth Web Server for Battle.net Integration
Handles OAuth2 authorization flow for linking Discord users to WoW characters
"""

import os
import secrets
import asyncio
import aiohttp
from aiohttp import web
import wcl_viewer
from datetime import datetime, timedelta
from html import escape as html_escape
import psycopg2
from psycopg2.extras import RealDictCursor
import logging

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Environment variables
BLIZZARD_CLIENT_ID = os.getenv('BLIZZARD_CLIENT_ID')
BLIZZARD_CLIENT_SECRET = os.getenv('BLIZZARD_CLIENT_SECRET')
BLIZZARD_REDIRECT_URI = os.getenv('BLIZZARD_REDIRECT_URI', 'https://luminisbot.flipflix.no/callback')
OAUTH_STATE_SECRET = os.getenv('OAUTH_STATE_SECRET', secrets.token_urlsafe(32))

# Database connection
DB_HOST = os.getenv('DB_HOST', 'localhost')
DB_PORT = os.getenv('DB_PORT', '5432')
DB_NAME = os.getenv('DB_NAME', 'luminisbot')
DB_USER = os.getenv('DB_USER', 'postgres')
DB_PASSWORD = os.getenv('DB_PASSWORD')

# Current WoW max level - update this when a new expansion launches
WOW_MAX_LEVEL = 90

# Blizzard API endpoints (EU region)
BLIZZARD_OAUTH_AUTHORIZE = "https://oauth.battle.net/authorize"
BLIZZARD_OAUTH_TOKEN = "https://oauth.battle.net/token"
BLIZZARD_API_BASE = "https://eu.api.blizzard.com"

# Discord bot reference (for sending notifications)
discord_bot = None


class BattleNetAuthError(Exception):
    """Raised when Battle.net API returns an authorization error (403)"""
    pass


def get_db_connection():
    """Create database connection"""
    return psycopg2.connect(
        host=DB_HOST,
        port=DB_PORT,
        database=DB_NAME,
        user=DB_USER,
        password=DB_PASSWORD
    )


async def handle_authorize(request):
    """
    /authorize endpoint - generates OAuth URL and redirects user to Battle.net
    Query params: discord_id (required)
    """
    discord_id = request.query.get('discord_id')
    
    if not discord_id:
        return web.Response(
            text="Error: Missing discord_id parameter",
            status=400
        )
    
    # Generate secure state token
    state = secrets.token_urlsafe(32)
    
    # Store state in database with discord_id
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Clean up old states (older than 10 minutes)
        cursor.execute("""
            DELETE FROM oauth_states 
            WHERE created_at < NOW() - INTERVAL '10 minutes'
        """)
        
        # Insert new state
        cursor.execute("""
            INSERT INTO oauth_states (state_token, discord_id, created_at)
            VALUES (%s, %s, NOW())
        """, (state, discord_id))
        
        conn.commit()
        cursor.close()
        conn.close()
        
        logger.info(f"Generated OAuth state for Discord user {discord_id}")
        
    except Exception as e:
        logger.error(f"Database error storing state: {e}")
        return web.Response(text="Database error", status=500)
    
    # Build Battle.net OAuth URL
    oauth_url = (
        f"{BLIZZARD_OAUTH_AUTHORIZE}"
        f"?client_id={BLIZZARD_CLIENT_ID}"
        f"&redirect_uri={BLIZZARD_REDIRECT_URI}"
        f"&response_type=code"
        f"&scope=wow.profile"
        f"&state={state}"
        f"&prompt=consent"  # Force re-authorization even if previously authorized
    )
    
    # Redirect user to Battle.net authorization page
    raise web.HTTPFound(oauth_url)


async def handle_callback(request):
    """
    /callback endpoint - receives authorization code from Battle.net
    Query params: code, state
    """
    code = request.query.get('code')
    state = request.query.get('state')
    error = request.query.get('error')
    
    # Handle authorization errors
    if error:
        logger.error(f"OAuth error: {error}")
        return web.Response(
            text=f"Authorization failed: {html_escape(error)}. You can close this window.",
            content_type='text/html',
            status=400
        )
    
    if not code or not state:
        return web.Response(
            text="Error: Missing code or state parameter",
            status=400
        )
    
    # Verify state and get discord_id
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        cursor.execute("""
            SELECT discord_id 
            FROM oauth_states 
            WHERE state_token = %s 
            AND created_at > NOW() - INTERVAL '10 minutes'
        """, (state,))
        
        result = cursor.fetchone()
        
        if not result:
            cursor.close()
            conn.close()
            return web.Response(
                text="Error: Invalid or expired state token",
                status=400
            )
        
        discord_id = result['discord_id']
        
        # Delete used state token
        cursor.execute("DELETE FROM oauth_states WHERE state_token = %s", (state,))
        conn.commit()
        cursor.close()
        conn.close()
        
    except Exception as e:
        logger.error(f"Database error verifying state: {e}")
        return web.Response(text="Database error", status=500)
    
    # Exchange authorization code for access token
    try:
        async with aiohttp.ClientSession() as session:
            token_data = {
                'grant_type': 'authorization_code',
                'code': code,
                'redirect_uri': BLIZZARD_REDIRECT_URI
            }
            
            auth = aiohttp.BasicAuth(BLIZZARD_CLIENT_ID, BLIZZARD_CLIENT_SECRET)
            
            async with session.post(BLIZZARD_OAUTH_TOKEN, data=token_data, auth=auth) as resp:
                if resp.status != 200:
                    error_text = await resp.text()
                    logger.error(f"Token exchange failed: {error_text}")
                    return web.Response(
                        text="Failed to exchange authorization code",
                        status=500
                    )
                
                token_response = await resp.json()
                access_token = token_response['access_token']
                
        # Log token details for debugging (without exposing the actual token)
        logger.info(f"Successfully obtained access token for Discord user {discord_id}")
        logger.debug(f"Token response keys: {list(token_response.keys())}")
        if 'scope' in token_response:
            logger.info(f"Token scope for user {discord_id}: {token_response['scope']}")
        
    except Exception as e:
        logger.error(f"Error exchanging code for token: {e}")
        return web.Response(text="Token exchange error", status=500)
    
    # Fetch WoW account and character data
    try:
        characters = await fetch_wow_characters(access_token)
        
        if not characters:
            return web.Response(
                text="No WoW characters found on your account. You can close this window.",
                content_type='text/html'
            )
        
        # Store characters in database
        await store_characters(discord_id, characters, access_token)
        
        logger.info(f"Stored {len(characters)} characters for Discord user {discord_id}")
        
        # Send success notification to Discord (if bot is available)
        if discord_bot:
            asyncio.create_task(notify_user_success(discord_id, len(characters)))
        
        # Return success page
        return web.Response(
            text=f"""
            <html>
            <head><title>Success!</title></head>
            <body style="font-family: Arial; text-align: center; padding: 50px;">
                <h1>✅ Successfully Connected!</h1>
                <p>Linked {len(characters)} WoW character(s) to your Discord account.</p>
                <p>You can now close this window and return to Discord.</p>
                <p>Use <code>/mycharacters</code> to view your linked characters.</p>
            </body>
            </html>
            """,
            content_type='text/html'
        )
    
    except BattleNetAuthError as e:
        logger.error(f"Battle.net authorization error for Discord user {discord_id}: {e}")
        
        # Clean up any existing connection for this user so they can retry
        try:
            conn = get_db_connection()
            cursor = conn.cursor()
            
            # Delete any existing connection and characters
            cursor.execute("DELETE FROM wow_characters WHERE discord_id = %s", (discord_id,))
            cursor.execute("DELETE FROM wow_connections WHERE discord_id = %s", (discord_id,))
            
            conn.commit()
            cursor.close()
            conn.close()
            logger.info(f"Cleaned up failed connection for Discord user {discord_id}")
        except Exception as cleanup_error:
            logger.error(f"Error cleaning up failed connection: {cleanup_error}")
        
        # Return user-friendly error message
        return web.Response(
            text="""
            <html>
            <head><title>Authorization Failed</title></head>
            <body style="font-family: Arial; text-align: center; padding: 50px;">
                <h1>⚠️ Authorization Failed</h1>
                <p>Battle.net rejected the authorization (Error 403).</p>
                <p>This usually happens when:</p>
                <ul style="text-align: left; max-width: 500px; margin: 20px auto;">
                    <li>Your Battle.net account doesn't have active WoW game time</li>
                    <li>The authorization has expired or been revoked</li>
                    <li>There's a temporary issue with Battle.net services</li>
                </ul>
                <p><strong>Please try the following:</strong></p>
                <ol style="text-align: left; max-width: 500px; margin: 20px auto;">
                    <li>Make sure you have an active WoW subscription</li>
                    <li>Return to Discord and use <code>/connectwow</code> again</li>
                    <li>If the problem persists, contact a server administrator</li>
                </ol>
                <p>You can close this window.</p>
            </body>
            </html>
            """,
            content_type='text/html',
            status=403
        )
        
    except Exception as e:
        logger.error(f"Error fetching/storing characters: {e}")
        return web.Response(
            text=f"Error fetching character data: {str(e)}",
            status=500
        )


async def fetch_wow_characters(access_token):
    """Fetch WoW characters from Battle.net API (supports all regions)"""
    characters = []
    
    try:
        async with aiohttp.ClientSession() as session:
            headers = {'Authorization': f'Bearer {access_token}'}
            
            # First, get user info to determine their region
            region = 'eu'  # Default to EU
            try:
                async with session.get(
                    'https://eu.battle.net/oauth/userinfo',
                    headers=headers
                ) as userinfo_resp:
                    if userinfo_resp.status == 200:
                        userinfo = await userinfo_resp.json()
                        # Battle.net userinfo doesn't directly provide region, so we'll try all regions
                        logger.debug(f"User info: {userinfo}")
            except Exception as e:
                logger.warning(f"Could not fetch userinfo: {e}")
            
            # Try all regions to find where the user has WoW characters
            regions = ['eu', 'us', 'kr', 'tw', 'cn']
            api_endpoints = {
                'eu': 'https://eu.api.blizzard.com',
                'us': 'https://us.api.blizzard.com',
                'kr': 'https://kr.api.blizzard.com',
                'tw': 'https://tw.api.blizzard.com',
                'cn': 'https://gateway.battlenet.com.cn'
            }
            
            regions_with_characters = []
            all_403_errors = True  # Track if ALL regions returned 403
            
            # Check ALL regions and collect characters from each
            for region in regions:
                api_base = api_endpoints.get(region, api_endpoints['eu'])
                namespace = f'profile-{region}'
                url = f"{api_base}/profile/user/wow"
                masked_token = access_token[:6] + "..." + access_token[-4:] if len(access_token) > 10 else "***"
                logger.info(f"[BlizzOAuth] Trying region '{region}' URL: {url} with token: {masked_token}")
                try:
                    async with session.get(
                        url,
                        headers=headers,
                        params={'namespace': namespace, 'locale': 'en_US'},
                        timeout=aiohttp.ClientTimeout(total=5)
                    ) as resp:
                        resp_text = await resp.text()
                        logger.info(f"[BlizzOAuth] Region {region} status: {resp.status}")
                        logger.debug(f"[BlizzOAuth] Region {region} response body: {resp_text}")
                        
                        if resp.status == 200:
                            all_403_errors = False  # At least one region didn't return 403
                            try:
                                profile_data = await resp.json()
                            except Exception as e:
                                logger.error(f"[BlizzOAuth] Failed to parse JSON for region {region}: {e}")
                                continue
                            
                            wow_accounts = profile_data.get('wow_accounts')
                            if wow_accounts is None:
                                logger.warning(f"[BlizzOAuth] Region {region}: 'wow_accounts' missing in response!")
                            elif not wow_accounts:
                                logger.info(f"[BlizzOAuth] Region {region}: 'wow_accounts' is an empty list.")
                            else:
                                # Check if any account has characters
                                total_chars = sum(len(acc.get('characters', [])) for acc in wow_accounts)
                                if total_chars == 0:
                                    logger.info(f"[BlizzOAuth] Region {region}: All wow_accounts have 0 characters.")
                                else:
                                    logger.info(f"[BlizzOAuth] Found WoW profile in region: {region} with {total_chars} characters.")
                                    regions_with_characters.append({'region': region, 'data': profile_data})
                        elif resp.status == 403:
                            logger.warning(f"[BlizzOAuth] Region {region}: 403 Forbidden - {resp_text}")
                        elif resp.status == 404:
                            all_403_errors = False  # 404 is different from 403
                            logger.info(f"[BlizzOAuth] Region {region}: No WoW profile found (404)")
                        else:
                            all_403_errors = False
                            logger.info(f"[BlizzOAuth] Region {region}: Status {resp.status} - {resp_text}")
                except asyncio.TimeoutError:
                    all_403_errors = False
                    logger.warning(f"[BlizzOAuth] Region {region}: Request timeout")
                except Exception as e:
                    all_403_errors = False
                    logger.error(f"[BlizzOAuth] Region {region}: Error - {e}")
            
            # If we didn't find any characters in any region, raise an error
            if not regions_with_characters:
                if all_403_errors:
                    logger.error("[BlizzOAuth] Failed to fetch WoW profile: 403 in all regions")
                    raise BattleNetAuthError("Could not access WoW profile - please ensure you have an active WoW subscription and game time")
                else:
                    logger.error("[BlizzOAuth] Failed to fetch WoW profile: No characters found in any region")
                    raise BattleNetAuthError("No WoW characters found in any region")

            # Process characters from ALL regions that had them
            char_count = 0
            for region_info in regions_with_characters:
                region = region_info['region']
                profile_data = region_info['data']
                
                for wow_account in profile_data.get('wow_accounts', []):
                    chars = wow_account.get('characters', [])
                    if not chars:
                        logger.info(f"[BlizzOAuth] Account in region {region} has 0 characters: {wow_account}")
                    for character in chars:
                        char_info = {
                            'name': character.get('name'),
                            'realm': character.get('realm', {}).get('name'),
                            'realm_slug': character.get('realm', {}).get('slug'),
                            'level': character.get('level'),
                            'playable_class': character.get('playable_class', {}).get('name'),
                            'playable_race': character.get('playable_race', {}).get('name'),
                            'faction': character.get('faction', {}).get('type'),
                            'character_id': character.get('id'),
                            'region': region
                        }
                        characters.append(char_info)
                        char_count += 1
            
            regions_found = [r['region'] for r in regions_with_characters]
            if char_count == 0:
                logger.warning(f"[BlizzOAuth] Fetched 0 characters from Battle.net API (regions checked: {regions_found}). This means the API returned no characters in the response.")
            else:
                logger.info(f"[BlizzOAuth] Fetched {char_count} characters from Battle.net API across {len(regions_with_characters)} region(s): {regions_found}")
            return characters

    except Exception as e:
        logger.error(f"[BlizzOAuth] Error in fetch_wow_characters: {e}")
        raise


async def store_characters(discord_id, characters, access_token):
    """Store characters in database"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Update or insert wow_connections
        cursor.execute("""
            INSERT INTO wow_connections (discord_id, access_token, last_updated)
            VALUES (%s, %s, NOW())
            ON CONFLICT (discord_id) 
            DO UPDATE SET 
                access_token = EXCLUDED.access_token,
                last_updated = NOW()
        """, (discord_id, access_token))
        
        # Delete old characters for this user
        cursor.execute("DELETE FROM wow_characters WHERE discord_id = %s", (discord_id,))
        
        # Insert new characters
        for char in characters:
            cursor.execute("""
                INSERT INTO wow_characters (
                    discord_id, character_name, realm_name, realm_slug,
                    character_class, character_race, faction, level, character_id, region
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (
                discord_id,
                char['name'],
                char['realm'],
                char['realm_slug'],
                char['playable_class'],
                char['playable_race'],
                char['faction'],
                char['level'],
                char['character_id'],
                char.get('region', 'eu')
            ))
        
        conn.commit()
        cursor.close()
        conn.close()
        
    except Exception as e:
        logger.error(f"Error storing characters: {e}")
        raise


async def notify_user_success(discord_id, character_count):
    """Send success message to user in Discord (if bot is available)"""
    if not discord_bot:
        return
    
    try:
        user = await discord_bot.fetch_user(int(discord_id))
        await user.send(
            f"✅ Successfully linked {character_count} WoW character(s) to your Discord account!\n"
            f"Use `/mycharacters` to view them."
        )
    except Exception as e:
        logger.error(f"Could not send Discord notification: {e}")


async def handle_health(request):
    """Health check endpoint"""
    return web.Response(text="OK")


# ============================================================================
# API KEY AUTHENTICATION & RATE LIMITING
# ============================================================================

# In-memory rate limiting (use Redis in production for multi-instance deployments)
from collections import defaultdict
from time import time

rate_limit_data = defaultdict(list)
RATE_LIMIT_REQUESTS = 60  # requests
RATE_LIMIT_WINDOW = 60  # seconds

def check_rate_limit(identifier):
    """Check if identifier has exceeded rate limit"""
    now = time()
    # Clean old requests
    rate_limit_data[identifier] = [
        req_time for req_time in rate_limit_data[identifier] 
        if now - req_time < RATE_LIMIT_WINDOW
    ]
    
    # Check limit
    if len(rate_limit_data[identifier]) >= RATE_LIMIT_REQUESTS:
        return False
    
    # Add current request
    rate_limit_data[identifier].append(now)
    return True


def generate_api_key():
    """Generate a secure API key"""
    return secrets.token_urlsafe(32)


async def verify_api_key(request):
    """Middleware to verify API key"""
    # Get API key from header
    api_key = request.headers.get('X-API-Key')
    
    if not api_key:
        return web.json_response(
            {'error': 'Missing API key', 'message': 'X-API-Key header required'},
            status=401
        )
    
    # Verify API key in database
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        cursor.execute("""
            SELECT discord_user_id, guild_id, is_active, created_at, last_used
            FROM api_keys
            WHERE key_hash = %s AND is_active = true
        """, (api_key,))
        
        result = cursor.fetchone()
        
        if not result:
            cursor.close()
            conn.close()
            return web.json_response(
                {'error': 'Invalid API key'},
                status=401
            )
        
        discord_user_id = result['discord_user_id']
        guild_id = result['guild_id']
        
        # Verify user has connected their Battle.net account
        cursor.execute("""
            SELECT discord_id FROM wow_connections WHERE discord_id = %s
        """, (discord_user_id,))
        
        connection = cursor.fetchone()
        
        if not connection:
            cursor.close()
            conn.close()
            return web.json_response(
                {'error': 'Battle.net account not connected', 'message': 'Please connect your Battle.net account using /connectwow in Discord'},
                status=403
            )
        
        # Update last_used timestamp
        cursor.execute("""
            UPDATE api_keys 
            SET last_used = NOW(), request_count = request_count + 1
            WHERE key_hash = %s
        """, (api_key,))
        
        conn.commit()
        cursor.close()
        conn.close()
        
        # Rate limiting
        if not check_rate_limit(api_key):
            return web.json_response(
                {'error': 'Rate limit exceeded', 'message': f'Max {RATE_LIMIT_REQUESTS} requests per {RATE_LIMIT_WINDOW}s'},
                status=429
            )
        
        # Store user and guild info in request for later use
        request['discord_user_id'] = discord_user_id
        request['guild_id'] = guild_id
        request['api_key'] = api_key
        
        return None  # Success, continue to handler
        
    except Exception as e:
        logger.error(f"Error verifying API key: {e}")
        return web.json_response(
            {'error': 'Internal server error'},
            status=500
        )


# ============================================================================
# API ENDPOINTS FOR WOW ADDON
# ============================================================================

async def handle_get_events(request):
    """
    GET /api/v1/events
    Returns all future events for the guild associated with the API key
    """
    # Verify API key
    auth_error = await verify_api_key(request)
    if auth_error:
        return auth_error
    
    guild_id = request['guild_id']
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Get all future events for this guild
        cursor.execute("""
            SELECT DISTINCT ON (e.id)
                e.id,
                e.title,
                e.event_date,
                e.event_time,
                e.created_by,
                e.created_at,
                e.signups_closed,
                e.signup_deadline,
                wc.character_name as owner_character
            FROM raid_events e
            LEFT JOIN LATERAL (
                SELECT character_name
                FROM wow_characters
                WHERE discord_id = e.created_by::text
                LIMIT 1
            ) wc ON true
            WHERE e.guild_id = %s
                AND e.event_date >= CURRENT_DATE
            ORDER BY e.id, e.event_date, e.event_time
        """, (guild_id,))
        
        events = cursor.fetchall()
        
        # For each event, get signups
        result = []
        for event in events:
            cursor.execute("""
                SELECT 
                    rs.character_name as character,
                    wc.realm_slug as realm,
                    rs.character_class as class,
                    rs.role,
                    rs.spec,
                    rs.status
                FROM raid_signups rs
                LEFT JOIN wow_characters wc ON 
                    rs.discord_id = wc.discord_id 
                    AND rs.character_name = wc.character_name
                WHERE rs.event_id = %s
                ORDER BY 
                    CASE rs.status
                        WHEN 'signed' THEN 1
                        WHEN 'late' THEN 2
                        WHEN 'tentative' THEN 3
                        WHEN 'benched' THEN 4
                        WHEN 'absent' THEN 5
                    END,
                    rs.role, rs.character_class, rs.character_name
            """, (event['id'],))
            
            signups = cursor.fetchall()
            
            # Deduplicate signups by character name (keep first occurrence)
            seen_characters = set()
            unique_signups = []
            for signup in signups:
                char_key = signup['character'].lower() if signup['character'] else ''
                if char_key and char_key not in seen_characters:
                    seen_characters.add(char_key)
                    unique_signups.append(dict(signup))
            
            result.append({
                'id': event['id'],
                'title': event['title'],
                'date': event['event_date'].isoformat(),
                'time': event['event_time'].strftime('%H:%M:%S'),
                'created_by': event['created_by'],
                'owner_character': event.get('owner_character'),
                'signups_closed': bool(event.get('signups_closed')),
                'signup_deadline': event['signup_deadline'].isoformat() if event.get('signup_deadline') else None,
                'signups': unique_signups
            })
        
        cursor.close()
        conn.close()
        
        logger.info(f"API: Returned {len(result)} events for guild {guild_id}")
        
        return web.json_response({
            'success': True,
            'count': len(result),
            'events': result,
            'timestamp': datetime.utcnow().isoformat()
        })
        
    except Exception as e:
        logger.error(f"Error fetching events: {e}")
        return web.json_response(
            {'success': False, 'error': 'Internal server error'},
            status=500
        )


async def handle_get_single_event(request):
    """
    GET /api/v1/events/{event_id}
    Returns a single event with all signups
    """
    # Verify API key
    auth_error = await verify_api_key(request)
    if auth_error:
        return auth_error
    
    guild_id = request['guild_id']
    event_id = request.match_info.get('event_id')
    
    try:
        event_id = int(event_id)
    except (ValueError, TypeError):
        return web.json_response(
            {'success': False, 'error': 'Invalid event ID'},
            status=400
        )
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Get event (verify it belongs to this guild)
        cursor.execute("""
            SELECT 
                e.id,
                e.title,
                e.event_date,
                e.event_time,
                e.created_by,
                e.signups_closed,
                e.signup_deadline,
                wc.character_name as owner_character
            FROM raid_events e
            LEFT JOIN LATERAL (
                SELECT character_name
                FROM wow_characters
                WHERE discord_id = e.created_by::text
                LIMIT 1
            ) wc ON true
            WHERE e.id = %s AND e.guild_id = %s
        """, (event_id, guild_id))
        
        event = cursor.fetchone()
        
        if not event:
            cursor.close()
            conn.close()
            return web.json_response(
                {'success': False, 'error': 'Event not found or unauthorized'},
                status=404
            )
        
        # Get signups
        cursor.execute("""
            SELECT 
                rs.character_name as character,
                wc.realm_slug as realm,
                rs.character_class as class,
                rs.role,
                rs.spec,
                rs.status
            FROM raid_signups rs
            LEFT JOIN wow_characters wc ON 
                rs.discord_id = wc.discord_id 
                AND rs.character_name = wc.character_name
            WHERE rs.event_id = %s
            ORDER BY rs.role, rs.character_class, rs.character_name
        """, (event_id,))
        
        signups = cursor.fetchall()
        
        # Deduplicate signups by character name (keep first occurrence)
        seen_characters = set()
        unique_signups = []
        for signup in signups:
            char_key = signup['character'].lower() if signup['character'] else ''
            if char_key and char_key not in seen_characters:
                seen_characters.add(char_key)
                unique_signups.append(dict(signup))
        
        cursor.close()
        conn.close()
        
        result = {
            'id': event['id'],
            'title': event['title'],
            'date': event['event_date'].isoformat(),
            'time': event['event_time'].strftime('%H:%M:%S'),
            'created_by': event['created_by'],
            'owner_character': event.get('owner_character'),
            'signups_closed': bool(event.get('signups_closed')),
            'signup_deadline': event['signup_deadline'].isoformat() if event.get('signup_deadline') else None,
            'signups': unique_signups
        }
        
        logger.info(f"API: Returned event {event_id} for guild {guild_id}")
        
        return web.json_response({
            'success': True,
            'event': result
        })
        
    except Exception as e:
        logger.error(f"Error fetching event: {e}")
        return web.json_response(
            {'success': False, 'error': 'Internal server error'},
            status=500
        )


async def handle_generate_api_key(request):
    """
    POST /api/v1/keys/generate
    Generate a new API key for a guild (requires admin verification)
    Body: { "guild_id": "123456789", "admin_token": "secret" }
    """
    try:
        data = await request.json()
    except:
        return web.json_response(
            {'error': 'Invalid JSON'},
            status=400
        )
    
    guild_id = data.get('guild_id')
    admin_token = data.get('admin_token')
    
    # Verify admin token (set in environment)
    ADMIN_TOKEN = os.getenv('API_ADMIN_TOKEN')
    if not ADMIN_TOKEN or admin_token != ADMIN_TOKEN:
        return web.json_response(
            {'error': 'Unauthorized'},
            status=401
        )
    
    if not guild_id:
        return web.json_response(
            {'error': 'Missing guild_id'},
            status=400
        )
    
    try:
        # Generate new API key
        api_key = generate_api_key()
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Store API key
        cursor.execute("""
            INSERT INTO api_keys (guild_id, key_hash, is_active, created_at, request_count)
            VALUES (%s, %s, true, NOW(), 0)
            RETURNING id
        """, (guild_id, api_key))
        
        key_id = cursor.fetchone()[0]
        
        conn.commit()
        cursor.close()
        conn.close()
        
        logger.info(f"Generated new API key (ID: {key_id}) for guild {guild_id}")
        
        return web.json_response({
            'success': True,
            'api_key': api_key,
            'guild_id': guild_id,
            'message': 'Save this key securely - it cannot be retrieved later'
        })
        
    except Exception as e:
        logger.error(f"Error generating API key: {e}")
        return web.json_response(
            {'success': False, 'error': 'Internal server error'},
            status=500
        )


# Security: Block common probe/scan paths
BLOCKED_PATHS = {
    '.env', '.git', '.secrets', 'phpinfo', '.php', 'swagger', 
    'config.json', 'server.js', '.credentials', 'backup', 
    'wp-admin', 'phpmyadmin', 'mysql', '.sql'
}

@web.middleware
async def security_middleware(request, handler):
    """Block suspicious requests and common vulnerability scans"""
    path = request.path.lower()
    
    # Block requests for sensitive files/paths
    if any(blocked in path for blocked in BLOCKED_PATHS):
        logger.warning(f"[SECURITY] Blocked suspicious request from {request.remote}: {request.path}")
        return web.Response(text="Forbidden", status=403)
    
    # Only allow specific routes
    allowed_prefixes = ('/authorize', '/callback', '/health', '/unlink', '/api/v1/', '/admin', '/characters',
                        '/raids',  # read-only raid analysis for raiders (raidanalysis.web)
                        '/ah')     # the public auction house browser (auctionhouse.web)
    if not any(path.startswith(prefix) for prefix in allowed_prefixes):
        logger.warning(f"[SECURITY] Invalid path from {request.remote}: {request.path}")
        return web.Response(text="Not Found", status=404)
    
    return await handler(request)


# CORS middleware for addon requests
@web.middleware
async def cors_middleware(request, handler):
    """Add CORS headers for WoW addon requests"""
    if request.path.startswith('/api/'):
        # Handle preflight
        if request.method == 'OPTIONS':
            return web.Response(
                headers={
                    'Access-Control-Allow-Origin': '*',
                    'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
                    'Access-Control-Allow-Headers': 'X-API-Key, Content-Type',
                    'Access-Control-Max-Age': '3600'
                }
            )
        
        # Handle actual request
        response = await handler(request)
        response.headers['Access-Control-Allow-Origin'] = '*'
        response.headers['Access-Control-Allow-Headers'] = 'X-API-Key, Content-Type'
        return response
    
    return await handler(request)


async def handle_update_signup(request):
    """
    POST /api/v1/events/{event_id}/signup
    Update or create a signup for an event
    """
    # Verify API key
    auth_error = await verify_api_key(request)
    if auth_error:
        return auth_error
    
    guild_id = request['guild_id']
    event_id = request.match_info.get('event_id')
    
    try:
        event_id = int(event_id)
    except (ValueError, TypeError):
        return web.json_response(
            {'success': False, 'error': 'Invalid event ID'},
            status=400
        )
    
    # Get request body
    try:
        data = await request.json()
    except Exception as e:
        return web.json_response(
            {'success': False, 'error': 'Invalid JSON'},
            status=400
        )
    
    character = data.get('character')
    realm = data.get('realm')
    status = data.get('status', 'signed')
    
    if not character:
        return web.json_response(
            {'success': False, 'error': 'Character name required'},
            status=400
        )
    
    # Get the discord_user_id from the API key (set by verify_api_key middleware)
    requester_discord_id = request.get('discord_user_id')
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Verify event exists and belongs to this guild
        cursor.execute("""
            SELECT e.id, e.created_by, e.signups_closed, e.signup_deadline
            FROM raid_events e
            WHERE e.id = %s AND e.guild_id = %s
        """, (event_id, guild_id))
        
        event = cursor.fetchone()
        if not event:
            cursor.close()
            conn.close()
            return web.json_response(
                {'success': False, 'error': 'Event not found or unauthorized'},
                status=404
            )
        
        # Check if signups are closed (event owners can still manage)
        is_event_owner = str(event['created_by']) == requester_discord_id
        signups_closed = event.get('signups_closed', False)
        if not signups_closed and event.get('signup_deadline'):
            from datetime import datetime, timezone
            if datetime.now(timezone.utc) >= event['signup_deadline']:
                signups_closed = True
        
        if signups_closed and not is_event_owner:
            cursor.close()
            conn.close()
            return web.json_response(
                {'success': False, 'error': 'Signups are closed for this event'},
                status=403
            )
        
        # Get the requester's characters to determine who is making the change
        cursor.execute("""
            SELECT character_name 
            FROM wow_characters 
            WHERE discord_id = %s
        """, (requester_discord_id,))
        
        requester_characters = [row['character_name'] for row in cursor.fetchall()]
        
        # Authorization check: user can either:
        # 1. Change their own character's status (character belongs to their account)
        # 2. Change anyone's status if they're the event owner
        is_own_character = character in requester_characters
        is_event_owner = str(event['created_by']) == requester_discord_id
        
        if not is_own_character and not is_event_owner:
            cursor.close()
            conn.close()
            logger.warning(f"API: Unauthorized status change attempt by Discord user {requester_discord_id} for {character}")
            return web.json_response(
                {'success': False, 'error': 'You can only change your own character status or, if you created the event, manage other players'},
                status=403
            )
        
        # Find the signup by character name (since we don't have discord_id from addon)
        cursor.execute("""
            SELECT discord_id, character_class, role, spec
            FROM raid_signups
            WHERE event_id = %s AND LOWER(character_name) = LOWER(%s)
            LIMIT 1
        """, (event_id, character))
        
        existing = cursor.fetchone()
        
        if existing:
            # Update existing signup status
            cursor.execute("""
                UPDATE raid_signups
                SET status = %s
                WHERE event_id = %s AND discord_id = %s
            """, (status, event_id, existing['discord_id']))
            
            conn.commit()
            cursor.close()
            conn.close()
            
            logger.info(f"API: Updated signup for {character} to {status} on event {event_id}")
            
            # Trigger Discord bot to update event message
            if discord_bot:
                try:
                    from raid_system import refresh_event_embed
                    asyncio.create_task(refresh_event_embed(discord_bot, event_id))
                except Exception as e:
                    logger.error(f"Failed to refresh event embed: {e}")
            
            return web.json_response({
                'success': True,
                'message': f'Updated {character} status to {status}'
            })
        else:
            cursor.close()
            conn.close()
            return web.json_response(
                {'success': False, 'error': f'Character {character} not found in signups'},
                status=404
            )
            
    except Exception as e:
        logger.error(f"Error updating signup: {e}")
        return web.json_response(
            {'success': False, 'error': 'Internal server error'},
            status=500
        )


# ============================================================================
# Admin Panel - User Authentication & Management
# ============================================================================

import bcrypt

# Session storage for admin logins
admin_sessions = {}


def ensure_default_admin_exists():
    """Create default admin user if no users exist in the database"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Check if admin_users table exists and has any users
        cursor.execute("""
            SELECT EXISTS (
                SELECT FROM information_schema.tables 
                WHERE table_name = 'admin_users'
            );
        """)
        table_exists = cursor.fetchone()[0]
        
        if not table_exists:
            logger.info("[ADMIN] admin_users table doesn't exist yet, skipping default user creation")
            cursor.close()
            conn.close()
            return
        
        cursor.execute("SELECT COUNT(*) FROM admin_users")
        user_count = cursor.fetchone()[0]
        
        if user_count == 0:
            # Generate fresh bcrypt hash for 'admin'
            default_password = 'admin'
            password_hash = bcrypt.hashpw(default_password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
            
            cursor.execute("""
                INSERT INTO admin_users (username, password_hash, role, must_change_password, created_by)
                VALUES (%s, %s, 'admin', true, 'system')
            """, ('admin', password_hash))
            
            conn.commit()
            logger.info("[ADMIN] ✓ Created default admin user (username: admin, password: admin)")
        
        cursor.close()
        conn.close()
        
    except Exception as e:
        logger.error(f"[ADMIN] Error ensuring default admin exists: {e}")


def generate_session_token():
    """Generate a secure session token"""
    return secrets.token_urlsafe(32)

def hash_password(password):
    """Hash a password using bcrypt"""
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

def verify_password(password, password_hash):
    """Verify a password against its hash"""
    try:
        return bcrypt.checkpw(password.encode('utf-8'), password_hash.encode('utf-8'))
    except Exception:
        return False

def get_session(request):
    """Get session data from cookie, returns None if invalid/expired"""
    session_token = request.cookies.get('admin_session')
    if not session_token:
        return None
    
    session = admin_sessions.get(session_token)
    if not session:
        return None
    
    # Check if session is expired (24 hour expiry)
    if datetime.now() > session['expires']:
        del admin_sessions[session_token]
        return None
    
    return session

def require_auth(func):
    """Decorator to require authentication"""
    async def wrapper(request):
        session = get_session(request)
        if not session:
            raise web.HTTPFound('/admin/login')
        
        # Check if user must change password
        if session.get('must_change_password') and request.path != '/admin/change-password':
            raise web.HTTPFound('/admin/change-password')
        
        request['session'] = session
        return await func(request)
    return wrapper

def require_admin(func):
    """Decorator to require admin role"""
    async def wrapper(request):
        session = get_session(request)
        if not session:
            raise web.HTTPFound('/admin/login')
        
        if session.get('role') != 'admin':
            return web.Response(text="Access denied. Admin role required.", status=403)
        
        request['session'] = session
        return await func(request)
    return wrapper

def require_event_manager(func):
    """Decorator to require event manager permission"""
    async def wrapper(request):
        session = get_session(request)
        if not session:
            raise web.HTTPFound('/admin/login')
        
        if not session.get('is_event_manager'):
            return web.Response(text="Access denied. Event Manager permission required.", status=403)
        
        request['session'] = session
        return await func(request)
    return wrapper


# ============================================================================
# Shared CSS Styles
# ============================================================================

ADMIN_CSS = """
* { box-sizing: border-box; }
body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    background: linear-gradient(135deg, #1a1a2e 0%, #16213e 100%);
    min-height: 100vh;
    margin: 0;
    padding: 20px;
    color: #fff;
}
.container { max-width: 1400px; margin: 0 auto; }
.card {
    background: rgba(255,255,255,0.1);
    backdrop-filter: blur(10px);
    border-radius: 16px;
    padding: 30px;
    margin-bottom: 20px;
    box-shadow: 0 8px 32px rgba(0,0,0,0.3);
}
.card-center {
    max-width: 450px;
    margin: 80px auto;
    text-align: center;
}
h1, h2 { margin: 0 0 20px 0; }
.logo { font-size: 48px; margin-bottom: 20px; }
input[type="text"], input[type="password"], input[type="date"], select {
    width: 100%;
    padding: 14px;
    border: 2px solid rgba(255,255,255,0.2);
    border-radius: 8px;
    background: rgba(255,255,255,0.1);
    color: #fff;
    font-size: 16px;
    margin-bottom: 15px;
}
select {
    background: #2a2a4a;
}
select option {
    background: #2a2a4a;
    color: #fff;
}
input:focus, select:focus { outline: none; border-color: #5865F2; }
input::placeholder { color: rgba(255,255,255,0.5); }
.btn {
    padding: 14px 28px;
    border: none;
    border-radius: 8px;
    font-size: 16px;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.2s;
    text-decoration: none;
    display: inline-block;
}
.btn-primary { background: #5865F2; color: #fff; }
.btn-primary:hover { background: #4752C4; }
.btn-secondary { background: rgba(255,255,255,0.1); color: #fff; }
.btn-secondary:hover { background: rgba(255,255,255,0.2); }
.btn-danger { background: #dc3545; color: #fff; }
.btn-danger:hover { background: #c82333; }
.btn-sm { padding: 8px 16px; font-size: 14px; }
.error { color: #ff6b6b; margin-bottom: 20px; }
.success { color: #51cf66; margin-bottom: 20px; }
.nav {
    display: flex;
    gap: 15px;
    margin-bottom: 30px;
    flex-wrap: wrap;
    align-items: center;
}
.nav a { color: #fff; text-decoration: none; padding: 10px 20px; border-radius: 8px; background: rgba(255,255,255,0.1); }
.nav a:hover { background: rgba(255,255,255,0.2); }
.nav a.active { background: #5865F2; }
.nav .spacer { flex: 1; }
.nav .user-info { color: rgba(255,255,255,0.7); font-size: 14px; }
table { width: 100%; border-collapse: collapse; }
th, td { padding: 14px 16px; text-align: left; border-bottom: 1px solid rgba(255,255,255,0.1); }
th { background: rgba(88,101,242,0.3); font-weight: 600; text-transform: uppercase; font-size: 12px; }
tr:hover { background: rgba(255,255,255,0.05); }
code { background: rgba(0,0,0,0.3); padding: 4px 8px; border-radius: 4px; font-size: 12px; }
.badge { padding: 4px 12px; border-radius: 20px; font-size: 12px; font-weight: 600; }
.badge-admin { background: #5865F2; }
.badge-user { background: rgba(255,255,255,0.2); }
.stats { display: flex; gap: 20px; flex-wrap: wrap; }
.stat { background: rgba(255,255,255,0.1); padding: 20px; border-radius: 12px; text-align: center; min-width: 120px; }
.stat-value { font-size: 32px; font-weight: 700; color: #5865F2; }
.stat-label { font-size: 14px; color: rgba(255,255,255,0.7); margin-top: 5px; }
.form-group { margin-bottom: 20px; }
.form-group label { display: block; margin-bottom: 8px; font-weight: 500; }
.actions { display: flex; gap: 10px; }
.search-box { margin-bottom: 20px; }
.search-box input { max-width: 400px; }
.table-wrapper { overflow-x: auto; }
.warning-box { background: rgba(255,193,7,0.2); border: 1px solid #ffc107; border-radius: 8px; padding: 15px; margin-bottom: 20px; }
"""


async def handle_admin_login_page(request):
    """GET /admin/login - show login page"""
    next_field = '<input type="hidden" name="next" value="wcl">' if request.query.get('next') == 'wcl' else ''
    error = request.query.get('error', '')
    error_html = f'<p class="error">{html_escape(error)}</p>' if error else ''
    
    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>LuminisBot Admin - Login</title>
        <style>{ADMIN_CSS}</style>
    </head>
    <body>
        <div class="card card-center">
            <div class="logo">🔐</div>
            <h1>Admin Login</h1>
            {error_html}
            <form method="POST" action="/admin/login">
                {next_field}
                <input type="text" name="username" placeholder="Username" required autofocus>
                <input type="password" name="password" placeholder="Password" required>
                <button type="submit" class="btn btn-primary" style="width:100%">Login</button>
            </form>
        </div>
    </body>
    </html>
    """
    return web.Response(text=html, content_type='text/html')


async def handle_admin_login(request):
    """POST /admin/login - process login"""
    try:
        data = await request.post()
        username = data.get('username', '').strip()
        password = data.get('password', '')
        
        if not username or not password:
            raise web.HTTPFound('/admin/login?error=Username and password required')
        
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        cursor.execute("SELECT * FROM admin_users WHERE username = %s", (username,))
        user = cursor.fetchone()
        
        if not user or not verify_password(password, user['password_hash']):
            cursor.close()
            conn.close()
            logger.warning(f"Failed login attempt for username: {username}")
            retry = '&next=wcl' if data.get('next') == 'wcl' else ''
            raise web.HTTPFound('/admin/login?error=Invalid username or password' + retry)
        
        # Update last login
        cursor.execute("UPDATE admin_users SET last_login = NOW() WHERE id = %s", (user['id'],))
        conn.commit()
        cursor.close()
        conn.close()
        
        # Create session
        session_token = generate_session_token()
        admin_sessions[session_token] = {
            'user_id': user['id'],
            'username': user['username'],
            'role': user['role'],
            'is_event_manager': user.get('is_event_manager', False),
            'must_change_password': user['must_change_password'],
            'created': datetime.now(),
            'expires': datetime.now() + timedelta(hours=24)
        }
        
        logger.info(f"Successful login for user: {username}")
        
        # Redirect based on whether password change is required
        redirect_url = '/admin/change-password' if user['must_change_password'] else '/admin/characters'
        if data.get('next') == 'wcl' and wcl_viewer.allowed(admin_sessions[session_token]):
            redirect_url = wcl_viewer.PATH
        response = web.HTTPFound(redirect_url)
        # Secure: only ever sent over HTTPS (the site is behind HTTPS; plain-http logins won't stick).
        response.set_cookie('admin_session', session_token, max_age=86400, httponly=True, samesite='Lax',
                            secure=True)
        raise response
        
    except web.HTTPFound:
        raise
    except Exception as e:
        logger.error(f"Login error: {e}")
        raise web.HTTPFound('/admin/login?error=Login failed')


async def handle_change_password_page(request):
    """GET /admin/change-password - show password change page"""
    session = get_session(request)
    if not session:
        raise web.HTTPFound('/admin/login')
    
    error = request.query.get('error', '')
    success = request.query.get('success', '')
    
    warning_html = ''
    if session.get('must_change_password'):
        warning_html = '<div class="warning-box">⚠️ You must change your password before continuing.</div>'
    
    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>LuminisBot Admin - Change Password</title>
        <style>{ADMIN_CSS}</style>
    </head>
    <body>
        <div class="card card-center">
            <div class="logo">🔑</div>
            <h1>Change Password</h1>
            {warning_html}
            {'<p class="error">' + html_escape(error) + '</p>' if error else ''}
            {'<p class="success">' + html_escape(success) + '</p>' if success else ''}
            <form method="POST" action="/admin/change-password">
                <input type="password" name="current_password" placeholder="Current Password" required>
                <input type="password" name="new_password" placeholder="New Password (min 8 chars)" required minlength="8">
                <input type="password" name="confirm_password" placeholder="Confirm New Password" required>
                <button type="submit" class="btn btn-primary" style="width:100%">Change Password</button>
            </form>
            {'' if session.get('must_change_password') else '<p style="margin-top:20px"><a href="/admin/characters" class="btn btn-secondary">← Back</a></p>'}
        </div>
    </body>
    </html>
    """
    return web.Response(text=html, content_type='text/html')


async def handle_change_password(request):
    """POST /admin/change-password - process password change"""
    session = get_session(request)
    if not session:
        raise web.HTTPFound('/admin/login')
    
    try:
        data = await request.post()
        current_password = data.get('current_password', '')
        new_password = data.get('new_password', '')
        confirm_password = data.get('confirm_password', '')
        
        if new_password != confirm_password:
            raise web.HTTPFound('/admin/change-password?error=Passwords do not match')
        
        if len(new_password) < 8:
            raise web.HTTPFound('/admin/change-password?error=Password must be at least 8 characters')
        
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        cursor.execute("SELECT password_hash FROM admin_users WHERE id = %s", (session['user_id'],))
        user = cursor.fetchone()
        
        if not user or not verify_password(current_password, user['password_hash']):
            cursor.close()
            conn.close()
            raise web.HTTPFound('/admin/change-password?error=Current password is incorrect')
        
        # Update password
        new_hash = hash_password(new_password)
        cursor.execute("""
            UPDATE admin_users 
            SET password_hash = %s, must_change_password = false, updated_at = NOW() 
            WHERE id = %s
        """, (new_hash, session['user_id']))
        
        conn.commit()
        cursor.close()
        conn.close()
        
        # Update session
        session['must_change_password'] = False
        
        logger.info(f"Password changed for user: {session['username']}")
        
        raise web.HTTPFound('/admin/characters')
        
    except web.HTTPFound:
        raise
    except Exception as e:
        logger.error(f"Password change error: {e}")
        raise web.HTTPFound('/admin/change-password?error=Failed to change password')


async def handle_admin_logout(request):
    """GET /admin/logout - logout"""
    session_token = request.cookies.get('admin_session')
    if session_token and session_token in admin_sessions:
        del admin_sessions[session_token]
    
    response = web.HTTPFound('/admin/login')
    response.del_cookie('admin_session')
    raise response


def render_nav(session, active='characters'):
    """Render navigation bar"""
    viewer_link = '<a href="/admin/wcl-desktop">Open Chromium</a>' if wcl_viewer.allowed(session) else ''
    is_admin = session.get('role') == 'admin'
    is_event_manager = session.get('is_event_manager', False)
    em_badge = ' <span class="badge" style="background:#f97316;font-size:10px">EM</span>' if is_event_manager else ''
    return f"""
    <nav class="nav">
        <a href="/admin/characters" class="{'active' if active == 'characters' else ''}">🎮 All Characters</a>
        <a href="/admin/discord-users" class="{'active' if active == 'discord-users' else ''}">👥 Discord Users</a>
        <a href="/admin/events" class="{'active' if active == 'events' else ''}">📅 Events</a>
        <a href="/admin/mplus" class="{'active' if active == 'mplus' else ''}">🔑 Mythic+</a>
        <a href="/admin/raids" class="{'active' if active == 'raids' else ''}">⚔️ Raid Analysis</a>
        {viewer_link}
        {'<a href="/admin/users" class="' + ('active' if active == 'users' else '') + '">⚙️ Admin Users</a>' if is_admin else ''}
        <a href="/admin/change-password" class="{'active' if active == 'password' else ''}">🔑 Password</a>
        <div class="spacer"></div>
        <span class="user-info">👤 {session['username']} <span class="badge badge-{session['role']}">{session['role']}</span>{em_badge}</span>
        <a href="/admin/logout">🚪 Logout</a>
    </nav>
    """


@require_auth
async def handle_characters_page(request):
    """GET /admin/characters - show all characters"""
    session = request['session']
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        cursor.execute("""
            SELECT 
                wc.character_name, wc.realm_name, wc.character_class,
                wc.character_race, wc.faction, wc.level, wc.item_level,
                wc.discord_id, wc.created_at, wc.last_updated
            FROM wow_characters wc
            ORDER BY wc.last_updated DESC
        """)
        characters = cursor.fetchall()
        
        cursor.execute("SELECT COUNT(DISTINCT discord_id) as user_count FROM wow_characters")
        user_count = cursor.fetchone()['user_count']
        
        # Get unique classes for filter dropdown
        cursor.execute("SELECT DISTINCT character_class FROM wow_characters WHERE character_class IS NOT NULL ORDER BY character_class")
        classes = [row['character_class'] for row in cursor.fetchall()]
        
        cursor.close()
        conn.close()
        
        # Build class options
        class_options = '<option value="">All Classes</option>'
        for cls in classes:
            class_options += f'<option value="{cls}">{cls}</option>'
        
        rows_html = ""
        for char in characters:
            faction_emoji = "🔵" if char['faction'] == 'ALLIANCE' else "🔴" if char['faction'] == 'HORDE' else "⚪"
            faction_val = char['faction'] or ''
            created = char['created_at'].strftime('%Y-%m-%d %H:%M') if char['created_at'] else 'N/A'
            updated = char['last_updated'].strftime('%Y-%m-%d %H:%M') if char['last_updated'] else 'N/A'
            level = char['level'] or 0
            
            rows_html += f"""
            <tr data-level="{level}" data-faction="{faction_val}" data-class="{char['character_class'] or ''}">
                <td>{faction_emoji} {char['character_name']}</td>
                <td>{char['realm_name']}</td>
                <td>{char['character_class'] or 'N/A'}</td>
                <td>{char['character_race'] or 'N/A'}</td>
                <td>{level or 'N/A'}</td>
                <td>{char['item_level'] or 'N/A'}</td>
                <td><a href="/admin/discord-users/{char['discord_id']}" style="color:#5865F2">{char['discord_id']}</a></td>
                <td>{created}</td>
                <td>{updated}</td>
            </tr>
            """
        
        html = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <title>LuminisBot Admin - Characters</title>
            <style>
                {ADMIN_CSS}
                .filters {{ display: flex; gap: 15px; flex-wrap: wrap; margin-bottom: 20px; align-items: center; }}
                .filters select {{ padding: 10px 15px; min-width: 150px; }}
                .filters label {{ display: flex; align-items: center; gap: 8px; cursor: pointer; }}
                .filters input[type="checkbox"] {{ width: 18px; height: 18px; cursor: pointer; }}
                .filter-count {{ color: rgba(255,255,255,0.6); font-size: 14px; }}
            </style>
        </head>
        <body>
            <div class="container">
                {render_nav(session, 'characters')}
                
                <div class="stats">
                    <div class="stat">
                        <div class="stat-value">{len(characters)}</div>
                        <div class="stat-label">Total Characters</div>
                    </div>
                    <div class="stat">
                        <div class="stat-value">{user_count}</div>
                        <div class="stat-label">Linked Users</div>
                    </div>
                    <div class="stat">
                        <div class="stat-value" id="filteredCount">{len(characters)}</div>
                        <div class="stat-label">Showing</div>
                    </div>
                </div>
                
                <div class="card" style="margin-top:20px">
                    <div class="filters">
                        <input type="text" id="search" placeholder="Search..." onkeyup="applyFilters()" style="flex:1;min-width:200px;max-width:300px">
                        <select id="filterClass" onchange="applyFilters()">
                            {class_options}
                        </select>
                        <select id="filterFaction" onchange="applyFilters()">
                            <option value="">All Factions</option>
                            <option value="ALLIANCE">🔵 Alliance</option>
                            <option value="HORDE">🔴 Horde</option>
                        </select>
                        <select id="filterLevel" onchange="applyFilters()">
                            <option value="0">All Levels</option>
                            <option value="{WOW_MAX_LEVEL}">Level {WOW_MAX_LEVEL}+</option>
                            <option value="{WOW_MAX_LEVEL - 10}">Level {WOW_MAX_LEVEL - 10}+</option>
                            <option value="{WOW_MAX_LEVEL - 20}">Level {WOW_MAX_LEVEL - 20}+</option>
                        </select>
                        <label>
                            <input type="checkbox" id="filterMaxLevel" onchange="applyFilters()">
                            Max Level Only ({WOW_MAX_LEVEL})
                        </label>
                    </div>
                    <div class="table-wrapper">
                        {'<table id="charTable"><thead><tr><th>Character</th><th>Realm</th><th>Class</th><th>Race</th><th>Level</th><th>iLvl</th><th>Discord ID</th><th>Linked</th><th>Updated</th></tr></thead><tbody>' + rows_html + '</tbody></table>' if characters else '<p style="text-align:center;color:rgba(255,255,255,0.5)">No characters found. Users can link their accounts with /connectwow</p>'}
                    </div>
                </div>
            </div>
            <script>
                function applyFilters() {{
                    const search = document.getElementById('search').value.toLowerCase();
                    const filterClass = document.getElementById('filterClass').value;
                    const filterFaction = document.getElementById('filterFaction').value;
                    const filterLevel = parseInt(document.getElementById('filterLevel').value) || 0;
                    const maxLevelOnly = document.getElementById('filterMaxLevel').checked;
                    
                    const rows = document.querySelectorAll('#charTable tbody tr');
                    let visibleCount = 0;
                    
                    rows.forEach(row => {{
                        const level = parseInt(row.dataset.level) || 0;
                        const faction = row.dataset.faction || '';
                        const charClass = row.dataset.class || '';
                        const text = row.textContent.toLowerCase();
                        
                        let show = true;
                        
                        // Text search
                        if (search && !text.includes(search)) show = false;
                        
                        // Class filter
                        if (filterClass && charClass !== filterClass) show = false;
                        
                        // Faction filter
                        if (filterFaction && faction !== filterFaction) show = false;
                        
                        // Level filter
                        if (filterLevel > 0 && level < filterLevel) show = false;
                        
                        // Max level only
                        if (maxLevelOnly && level < {WOW_MAX_LEVEL}) show = false;
                        
                        row.style.display = show ? '' : 'none';
                        if (show) visibleCount++;
                    }});
                    
                    document.getElementById('filteredCount').textContent = visibleCount;
                }}
            </script>
        </body>
        </html>
        """
        return web.Response(text=html, content_type='text/html')
        
    except Exception as e:
        logger.error(f"Error fetching characters: {e}")
        return web.Response(text=f"Error: {e}", status=500)


async def get_discord_username_from_bot(discord_id):
    """Fetch Discord username from the bot if available (with timeout)"""
    try:
        if discord_bot and hasattr(discord_bot, 'get_user'):
            # First try cache (instant)
            user = discord_bot.get_user(int(discord_id))
            if user:
                return user.display_name, user.name, str(user.avatar.url) if user.avatar else None
            
            # Try fetching with timeout (don't hang the page)
            try:
                user = await asyncio.wait_for(
                    discord_bot.fetch_user(int(discord_id)),
                    timeout=2.0  # 2 second timeout
                )
                if user:
                    return user.display_name, user.name, str(user.avatar.url) if user.avatar else None
            except asyncio.TimeoutError:
                logger.debug(f"Timeout fetching Discord user {discord_id}")
            except Exception:
                pass
    except Exception as e:
        logger.debug(f"Could not fetch Discord user {discord_id}: {e}")
    return None, None, None


def get_stored_discord_info(cursor, discord_id):
    """Get stored Discord info from database"""
    cursor.execute("""
        SELECT discord_display_name, discord_username, discord_avatar_url 
        FROM wow_connections 
        WHERE discord_id = %s
    """, (discord_id,))
    row = cursor.fetchone()
    if row and row['discord_username']:
        return row['discord_display_name'], row['discord_username'], row['discord_avatar_url']
    return None, None, None


def store_discord_info(discord_id, display_name, username, avatar_url):
    """Store Discord info in database"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE wow_connections 
            SET discord_display_name = %s, discord_username = %s, discord_avatar_url = %s
            WHERE discord_id = %s
        """, (display_name, username, avatar_url, discord_id))
        conn.commit()
        cursor.close()
        conn.close()
        logger.debug(f"Stored Discord info for {discord_id}: {display_name}")
    except Exception as e:
        logger.error(f"Error storing Discord info for {discord_id}: {e}")


async def get_discord_username(discord_id):
    """Get Discord username from database only (use refresh button to update from bot)"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        display_name, username, avatar_url = get_stored_discord_info(cursor, discord_id)
        cursor.close()
        conn.close()
        return display_name, username, avatar_url
    except Exception as e:
        logger.error(f"Error getting Discord username for {discord_id}: {e}")
        return None, None, None


@require_auth
async def handle_discord_users_page(request):
    """GET /admin/discord-users - list all Discord users with linked characters"""
    session = request['session']
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Get all unique Discord users with character counts AND stored Discord info
        cursor.execute("""
            SELECT 
                wc.discord_id,
                COUNT(*) as character_count,
                MIN(wc.created_at) as first_linked,
                MAX(wc.last_updated) as last_updated,
                conn.discord_display_name,
                conn.discord_username,
                conn.discord_avatar_url,
                STRING_AGG(wc.character_name, ', ') as character_names
            FROM wow_characters wc
            LEFT JOIN wow_connections conn ON wc.discord_id = conn.discord_id
            GROUP BY wc.discord_id, conn.discord_display_name, conn.discord_username, conn.discord_avatar_url
            ORDER BY MAX(wc.last_updated) DESC
        """)
        discord_users = cursor.fetchall()
        
        cursor.close()
        conn.close()
        
        rows_html = ""
        for user in discord_users:
            display_name = user.get('discord_display_name')
            username = user.get('discord_username')
            avatar_url = user.get('discord_avatar_url')
            
            if display_name and username:
                name_html = f'<strong>{display_name}</strong> <span style="color:rgba(255,255,255,0.5)">@{username}</span>'
            elif username:
                name_html = f'<strong>@{username}</strong>'
            else:
                name_html = f'<span style="color:rgba(255,255,255,0.5)">Unknown User</span>'
            
            avatar_html = f'<img src="{avatar_url}" style="width:32px;height:32px;border-radius:50%;margin-right:10px;vertical-align:middle">' if avatar_url else '<span style="display:inline-block;width:32px;height:32px;border-radius:50%;background:rgba(255,255,255,0.1);margin-right:10px;vertical-align:middle;text-align:center;line-height:32px">👤</span>'
            
            first_linked = user['first_linked'].strftime('%Y-%m-%d') if user['first_linked'] else 'N/A'
            last_updated = user['last_updated'].strftime('%Y-%m-%d %H:%M') if user['last_updated'] else 'N/A'
            character_names = user.get('character_names', '') or ''
            
            rows_html += f"""
            <tr data-discord-id="{user['discord_id']}" onclick="window.location='/admin/discord-users/{user['discord_id']}'" style="cursor:pointer" data-characters="{character_names.lower()}">
                <td>{avatar_html}{name_html}</td>
                <td>
                    <code>{user['discord_id']}</code>
                    <button class="refresh-btn" onclick="event.stopPropagation(); refreshDiscordInfo('{user['discord_id']}', this)" title="Refresh Discord info">🔄</button>
                </td>
                <td style="text-align:center"><span class="badge" style="background:#5865F2">{user['character_count']}</span></td>
                <td>{first_linked}</td>
                <td>{last_updated}</td>
            </tr>
            """
        
        html = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <title>LuminisBot Admin - Discord Users</title>
            <style>{ADMIN_CSS}</style>
        </head>
        <body>
            <div class="container">
                {render_nav(session, 'discord-users')}
                
                <div class="stats">
                    <div class="stat">
                        <div class="stat-value">{len(discord_users)}</div>
                        <div class="stat-label">Linked Discord Users</div>
                    </div>
                </div>
                
                <div class="card" style="margin-top:20px">
                    <h2 style="margin-top:0">👥 Discord Users</h2>
                    <p style="color:rgba(255,255,255,0.6);margin-bottom:20px">Click on a user to view their linked WoW characters</p>
                    <div class="search-box">
                        <input type="text" id="search" placeholder="Search by Discord name, ID, or character name..." onkeyup="filterTable()">
                    </div>
                    <div class="table-wrapper">
                        {'<table id="userTable"><thead><tr><th>Discord User</th><th>Discord ID</th><th>Characters</th><th>First Linked</th><th>Last Updated</th></tr></thead><tbody>' + rows_html + '</tbody></table>' if discord_users else '<p style="text-align:center;color:rgba(255,255,255,0.5)">No Discord users have linked their Battle.net accounts yet.</p>'}
                    </div>
                </div>
            </div>
            <script>
                function filterTable() {{
                    const filter = document.getElementById('search').value.toLowerCase();
                    const rows = document.querySelectorAll('#userTable tbody tr');
                    rows.forEach(row => {{
                        const textMatch = row.textContent.toLowerCase().includes(filter);
                        const charMatch = (row.dataset.characters || '').includes(filter);
                        row.style.display = (textMatch || charMatch) ? '' : 'none';
                    }});
                }}
                
                async function refreshDiscordInfo(discordId, btn) {{
                    const originalText = btn.textContent;
                    btn.textContent = '⏳';
                    btn.disabled = true;
                    
                    try {{
                        const response = await fetch('/admin/api/refresh-discord-info/' + discordId, {{
                            method: 'POST'
                        }});
                        const data = await response.json();
                        
                        if (data.success) {{
                            // Update the row with new info
                            const row = btn.closest('tr');
                            const nameCell = row.querySelector('td:first-child');
                            
                            let avatarHtml = data.avatar_url 
                                ? '<img src="' + data.avatar_url + '" style="width:32px;height:32px;border-radius:50%;margin-right:10px;vertical-align:middle">'
                                : '<span style="display:inline-block;width:32px;height:32px;border-radius:50%;background:rgba(255,255,255,0.1);margin-right:10px;vertical-align:middle;text-align:center;line-height:32px">👤</span>';
                            
                            let nameHtml = '';
                            if (data.display_name && data.username) {{
                                nameHtml = '<strong>' + data.display_name + '</strong> <span style="color:rgba(255,255,255,0.5)">@' + data.username + '</span>';
                            }} else if (data.username) {{
                                nameHtml = '<strong>@' + data.username + '</strong>';
                            }} else {{
                                nameHtml = '<span style="color:rgba(255,255,255,0.5)">Unknown User</span>';
                            }}
                            
                            nameCell.innerHTML = avatarHtml + nameHtml;
                            btn.textContent = '✅';
                            setTimeout(() => {{ btn.textContent = '🔄'; }}, 2000);
                        }} else {{
                            btn.textContent = '❌';
                            setTimeout(() => {{ btn.textContent = '🔄'; }}, 2000);
                            alert(data.error || 'Failed to refresh');
                        }}
                    }} catch (err) {{
                        btn.textContent = '❌';
                        setTimeout(() => {{ btn.textContent = '🔄'; }}, 2000);
                        alert('Error: ' + err.message);
                    }} finally {{
                        btn.disabled = false;
                    }}
                }}
            </script>
            <style>
                .refresh-btn {{
                    background: none;
                    border: none;
                    cursor: pointer;
                    font-size: 14px;
                    padding: 2px 6px;
                    margin-left: 8px;
                    border-radius: 4px;
                    opacity: 0.6;
                    transition: opacity 0.2s, background 0.2s;
                }}
                .refresh-btn:hover {{
                    opacity: 1;
                    background: rgba(255,255,255,0.1);
                }}
                .refresh-btn:disabled {{
                    cursor: not-allowed;
                }}
            </style>
        </body>
        </html>
        """
        return web.Response(text=html, content_type='text/html')
        
    except Exception as e:
        logger.error(f"Error fetching discord users: {e}")
        return web.Response(text=f"Error: {e}", status=500)


@require_auth
async def handle_refresh_discord_info(request):
    """POST /admin/api/refresh-discord-info/{discord_id} - refresh Discord info from bot"""
    discord_id = request.match_info.get('discord_id')
    
    try:
        # Fetch from bot
        display_name, username, avatar_url = await get_discord_username_from_bot(discord_id)
        
        if username:
            # Store in database
            store_discord_info(discord_id, display_name, username, avatar_url)
            return web.json_response({
                'success': True,
                'display_name': display_name,
                'username': username,
                'avatar_url': avatar_url
            })
        else:
            return web.json_response({
                'success': False,
                'error': 'Could not fetch user info from Discord. User may not be in the server.'
            })
    except Exception as e:
        logger.error(f"Error refreshing Discord info for {discord_id}: {e}")
        return web.json_response({
            'success': False,
            'error': str(e)
        })


@require_auth
async def handle_character_details_api(request):
    """GET /admin/api/character-details/{character_id} - fetch detailed character info"""
    character_id = int(request.match_info.get('character_id'))
    force_refresh = request.query.get('refresh', 'false').lower() == 'true'
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Get character info
        cursor.execute("""
            SELECT id, character_name, realm_slug, realm_name, character_class, faction,
                   level, item_level, enrichment_cache, last_enriched, discord_id
            FROM wow_characters
            WHERE id = %s
        """, (character_id,))
        
        character = cursor.fetchone()
        cursor.close()
        conn.close()
        
        if not character:
            return web.json_response({'error': 'Character not found'}, status=404)
        
        # Check if we need to refresh (cache older than 6 hours or forced)
        needs_refresh = force_refresh
        if character['last_enriched']:
            # Make datetime timezone-aware if last_enriched is timezone-aware
            now = datetime.now(character['last_enriched'].tzinfo) if character['last_enriched'].tzinfo else datetime.now()
            age = now - character['last_enriched']
            if age > timedelta(hours=6):
                needs_refresh = True
        else:
            needs_refresh = True
        
        # Fetch fresh data if needed
        if needs_refresh:
            from character_enrichment import enrich_and_cache_character
            enriched_data = await enrich_and_cache_character(
                character_id,
                character['realm_slug'],
                character['character_name'],
                'eu'  # TODO: Add region column to database
            )
            
            if enriched_data:
                return web.json_response({
                    'success': True,
                    'data': enriched_data,
                    'cached': False
                })
        
        # Return cached data
        if character['enrichment_cache']:
            return web.json_response({
                'success': True,
                'data': character['enrichment_cache'],
                'cached': True,
                'cached_at': character['last_enriched'].isoformat() if character['last_enriched'] else None
            })
        
        return web.json_response({'error': 'No data available'}, status=404)
        
    except Exception as e:
        logger.error(f"Error fetching character details: {e}")
        import traceback
        traceback.print_exc()
        return web.json_response({'error': str(e)}, status=500)


@require_auth
async def handle_character_simc_api(request):
    """GET /admin/api/character-simc/{character_id} - generate SimulationCraft import string"""
    character_id = int(request.match_info.get('character_id'))
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Get character info
        cursor.execute("""
            SELECT id, character_name, realm_slug, realm_name, character_class, 
                   enrichment_cache, last_enriched, region
            FROM wow_characters
            WHERE id = %s
        """, (character_id,))
        
        character = cursor.fetchone()
        cursor.close()
        conn.close()
        
        if not character:
            return web.json_response({'error': 'Character not found'}, status=404)
        
        # Check if we have cached data
        if not character['enrichment_cache']:
            return web.json_response({'error': 'Character data not available. Please refresh character data first.'}, status=404)
        
        # Generate SimC string
        from character_enrichment import generate_simc_string
        import json
        
        # Parse JSON if it's a string
        cache_data = character['enrichment_cache']
        if isinstance(cache_data, str):
            try:
                cache_data = json.loads(cache_data)
            except json.JSONDecodeError as e:
                logger.error(f"Failed to parse enrichment_cache JSON: {e}")
                return web.json_response({'error': 'Invalid character data format'}, status=500)
        
        # Ensure cache_data is a dict
        if not isinstance(cache_data, dict):
            logger.error(f"enrichment_cache is not a dict, it's a {type(cache_data)}")
            return web.json_response({'error': 'Invalid character data structure'}, status=500)
        
        # Log the keys for debugging
        logger.info(f"Cache data keys: {list(cache_data.keys())}")
        
        try:
            simc_string = generate_simc_string(cache_data)
            
            if simc_string:
                return web.json_response({
                    'success': True,
                    'simc': simc_string,
                    'character_name': character['character_name'],
                    'realm': character['realm_name']
                })
            else:
                return web.json_response({'error': 'Failed to generate SimC string'}, status=500)
                
        except Exception as simc_error:
            logger.error(f"Error in generate_simc_string: {simc_error}")
            import traceback
            traceback.print_exc()
            return web.json_response({'error': f'SimC generation error: {str(simc_error)}'}, status=500)
        
    except Exception as e:
        logger.error(f"Error generating SimC string: {e}")
        import traceback
        traceback.print_exc()
        return web.json_response({'error': str(e)}, status=500)


@require_auth
async def handle_user_raid_stats_api(request):
    """GET /admin/api/user-raid-stats/{discord_id} - fetch raid event statistics for a Discord user"""
    discord_id = request.match_info.get('discord_id')
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Get all raid signups for this user with event details
        cursor.execute("""
            SELECT 
                rs.id,
                rs.event_id,
                rs.character_name,
                rs.realm_slug,
                rs.character_class,
                rs.role,
                rs.spec,
                rs.status,
                rs.signed_at,
                re.title as event_title,
                re.event_date,
                re.event_time,
                re.log_url,
                re.guild_id
            FROM raid_signups rs
            JOIN raid_events re ON rs.event_id = re.id
            WHERE rs.discord_id = %s
            ORDER BY re.event_date DESC, re.event_time DESC
            LIMIT 100
        """, (discord_id,))
        
        signups = cursor.fetchall()
        
        # Get total event count and statistics
        cursor.execute("""
            SELECT 
                COUNT(*) as total_events,
                COUNT(CASE WHEN status = 'signed' THEN 1 END) as signed_count,
                COUNT(CASE WHEN status = 'late' THEN 1 END) as late_count,
                COUNT(CASE WHEN status = 'tentative' THEN 1 END) as tentative_count,
                COUNT(CASE WHEN status = 'absent' THEN 1 END) as absent_count,
                COUNT(CASE WHEN status = 'benched' THEN 1 END) as benched_count,
                COUNT(CASE WHEN re.log_url IS NOT NULL THEN 1 END) as events_with_logs
            FROM raid_signups rs
            JOIN raid_events re ON rs.event_id = re.id
            WHERE rs.discord_id = %s
        """, (discord_id,))
        
        stats = cursor.fetchone()
        
        # Get role distribution
        cursor.execute("""
            SELECT 
                role,
                COUNT(*) as count
            FROM raid_signups rs
            JOIN raid_events re ON rs.event_id = re.id
            WHERE rs.discord_id = %s
            GROUP BY role
            ORDER BY count DESC
        """, (discord_id,))
        
        role_distribution = cursor.fetchall()
        
        # Get most played characters
        cursor.execute("""
            SELECT 
                character_name,
                realm_slug,
                character_class,
                COUNT(*) as event_count
            FROM raid_signups rs
            JOIN raid_events re ON rs.event_id = re.id
            WHERE rs.discord_id = %s
            GROUP BY character_name, realm_slug, character_class
            ORDER BY event_count DESC
            LIMIT 5
        """, (discord_id,))
        
        top_characters = cursor.fetchall()
        
        cursor.close()
        conn.close()
        
        # Convert to serializable format
        signups_list = []
        for signup in signups:
            signups_list.append({
                'id': signup['id'],
                'event_id': signup['event_id'],
                'character_name': signup['character_name'],
                'realm_slug': signup['realm_slug'],
                'character_class': signup['character_class'],
                'role': signup['role'],
                'spec': signup['spec'],
                'status': signup['status'],
                'signed_at': signup['signed_at'].isoformat() if signup['signed_at'] else None,
                'event_title': signup['event_title'],
                'event_date': signup['event_date'].isoformat() if signup['event_date'] else None,
                'event_time': signup['event_time'].strftime('%H:%M') if signup['event_time'] else None,
                'log_url': signup['log_url']
            })
        
        # Who actually showed up, from the analyzed raid logs (raidanalysis package)
        try:
            from raidanalysis.attendance import user_attendance
            attendance = user_attendance(discord_id)
        except Exception as e:
            logger.warning(f"[RAIDS] Attendance lookup failed for {discord_id}: {e}")
            attendance = None

        return web.json_response({
            'success': True,
            'stats': dict(stats),
            'attendance': attendance,
            'signups': signups_list,
            'role_distribution': [dict(r) for r in role_distribution],
            'top_characters': [dict(c) for c in top_characters]
        })
        
    except Exception as e:
        logger.error(f"Error fetching user raid stats: {e}")
        import traceback
        traceback.print_exc()
        return web.json_response({'error': str(e)}, status=500)


@require_auth
async def handle_discord_user_detail(request):
    """GET /admin/discord-users/{discord_id} - show characters for a specific Discord user"""
    session = request['session']
    discord_id = request.match_info.get('discord_id')
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Get all characters for this Discord user
        cursor.execute("""
            SELECT 
                id, character_name, realm_name, character_class,
                character_race, faction, level, item_level,
                created_at, last_updated
            FROM wow_characters
            WHERE discord_id = %s
            ORDER BY item_level DESC NULLS LAST, level DESC
        """, (discord_id,))
        characters = cursor.fetchall()
        
        cursor.close()
        conn.close()
        
        if not characters:
            raise web.HTTPFound('/admin/discord-users')
        
        # Get Discord user info
        display_name, username, avatar_url = await get_discord_username(discord_id)
        
        if display_name:
            user_html = f'''
                <div style="display:flex;align-items:center;gap:20px;margin-bottom:30px">
                    {'<img src="' + avatar_url + '" style="width:80px;height:80px;border-radius:50%">' if avatar_url else '<div style="width:80px;height:80px;border-radius:50%;background:rgba(255,255,255,0.1);display:flex;align-items:center;justify-content:center;font-size:40px">👤</div>'}
                    <div>
                        <h1 style="margin:0">{display_name}</h1>
                        <p style="margin:5px 0 0 0;color:rgba(255,255,255,0.6)">@{username} · <code>{discord_id}</code></p>
                    </div>
                </div>
            '''
        else:
            user_html = f'''
                <div style="margin-bottom:30px">
                    <h1 style="margin:0">Discord User</h1>
                    <p style="margin:5px 0 0 0;color:rgba(255,255,255,0.6)"><code>{discord_id}</code></p>
                </div>
            '''
        
        # Build character cards
        chars_html = ""
        for char in characters:
            faction_color = "#0078ff" if char['faction'] == 'ALLIANCE' else "#ff0000" if char['faction'] == 'HORDE' else "#888"
            faction_emoji = "🔵" if char['faction'] == 'ALLIANCE' else "🔴" if char['faction'] == 'HORDE' else "⚪"
            ilvl = char['item_level'] or 'N/A'
            updated = char['last_updated'].strftime('%Y-%m-%d %H:%M') if char['last_updated'] else 'N/A'
            
            chars_html += f"""
            <div class="card character-card" style="border-left:4px solid {faction_color}" data-character-id="{char['id']}">
                <div class="character-header" onclick="toggleCharacterDetails({char['id']})" style="cursor:pointer">
                    <div style="display:flex;justify-content:space-between;align-items:start;flex-wrap:wrap;gap:15px">
                        <div>
                            <h3 style="margin:0">{faction_emoji} {char['character_name']}</h3>
                            <p style="margin:5px 0;color:rgba(255,255,255,0.7)">{char['realm_name']}</p>
                        </div>
                        <div style="text-align:right">
                            <div style="font-size:24px;font-weight:700;color:#5865F2">{ilvl}</div>
                            <div style="font-size:12px;color:rgba(255,255,255,0.5)">Item Level</div>
                        </div>
                    </div>
                    <div style="display:flex;gap:20px;margin-top:15px;flex-wrap:wrap;align-items:center">
                        <div><strong>Class:</strong> {char['character_class'] or 'N/A'}</div>
                        <div><strong>Race:</strong> {char['character_race'] or 'N/A'}</div>
                        <div id="level-{char['id']}"><strong>Level:</strong> {char['level'] or 'N/A'}</div>
                        <span class="expand-indicator" style="margin-left:auto;color:rgba(255,255,255,0.5);font-size:14px">▼ Click to view details</span>
                    </div>
                </div>
                
                <div class="character-details" id="details-{char['id']}" style="display:none;margin-top:15px;padding-top:15px;border-top:1px solid rgba(255,255,255,0.1)">
                    <div class="loading" style="text-align:center;padding:20px;color:rgba(255,255,255,0.6)">⏳ Loading character data...</div>
                </div>
            </div>
            """
        
        html = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <title>LuminisBot Admin - User Characters</title>
            <style>
                {ADMIN_CSS}
                .character-card {{ transition: all 0.2s; }}
                .character-card:hover {{ background: rgba(255,255,255,0.02); }}
                .expand-indicator {{ transition: transform 0.2s; }}
                .character-card.expanded .expand-indicator {{ transform: rotate(180deg); }}
                .stat-box {{ 
                    background: rgba(255,255,255,0.05); 
                    padding: 12px; 
                    border-radius: 8px; 
                    text-align: center;
                }}
                .gear-grid {{
                    display: flex;
                    gap: 20px;
                    justify-content: center;
                    align-items: start;
                    flex-wrap: wrap;
                }}
                .gear-column {{
                    display: flex;
                    flex-direction: column;
                    gap: 6px;
                    min-width: 200px;
                }}
                .character-model {{
                    display: flex;
                    flex-direction: column;
                    align-items: center;
                    gap: 10px;
                }}
                .weapon-slots {{
                    display: flex;
                    gap: 6px;
                    justify-content: center;
                }}
                .gear-item {{
                    padding: 6px 8px;
                    background: rgba(255,255,255,0.05);
                    border-radius: 6px;
                    font-size: 13px;
                    border-left: 3px solid;
                    display: flex;
                    gap: 8px;
                    align-items: center;
                    transition: all 0.2s;
                }}
                .gear-item:hover {{
                    background: rgba(255,255,255,0.1);
                    transform: translateX(2px);
                }}
                .item-icon {{
                    width: 40px;
                    height: 40px;
                    border-radius: 4px;
                    border: 1px solid rgba(255,255,255,0.3);
                    flex-shrink: 0;
                    background: rgba(0,0,0,0.5);
                }}
                .talent-choice {{
                    padding: 6px 10px;
                    background: rgba(88, 101, 242, 0.2);
                    border-radius: 4px;
                    font-size: 13px;
                    display: inline-block;
                    margin: 4px;
                }}
                .dungeon-run {{
                    padding: 10px;
                    background: rgba(255,255,255,0.05);
                    border-radius: 6px;
                    font-size: 14px;
                }}
                .section-title {{
                    margin: 20px 0 10px 0;
                    color: #5865F2;
                    font-weight: 600;
                    font-size: 16px;
                    display: flex;
                    align-items: center;
                    gap: 8px;
                }}
                .item-tooltip {{
                    position: absolute;
                    background: linear-gradient(to bottom, rgba(20,20,30,0.98), rgba(10,10,20,0.98));
                    border: 1px solid rgba(255,255,255,0.2);
                    border-radius: 8px;
                    padding: 12px;
                    min-width: 250px;
                    max-width: 350px;
                    z-index: 10000;
                    pointer-events: none;
                    font-size: 13px;
                    box-shadow: 0 8px 32px rgba(0,0,0,0.8);
                    display: none;
                }}
                .gear-item {{
                    position: relative;
                    cursor: help;
                }}
            </style>
        </head>
        <body>
            <div class="container">
                {render_nav(session, 'discord-users')}
                
                <a href="/admin/discord-users" class="btn btn-secondary" style="margin-bottom:20px">← Back to Users</a>
                
                {user_html}
                
                <div class="stats" style="margin-bottom:20px">
                    <div class="stat">
                        <div class="stat-value">{len(characters)}</div>
                        <div class="stat-label">Characters</div>
                    </div>
                </div>
                
                <!-- Raid Event Attendance Section -->
                <div class="card" style="margin-bottom:20px" id="raid-stats-section">
                    <div onclick="toggleRaidStats()" style="cursor:pointer;display:flex;justify-content:space-between;align-items:center">
                        <h2 style="margin:0;color:#5865F2;display:flex;align-items:center;gap:10px">
                            🗓️ Raid Event Attendance
                        </h2>
                        <span class="expand-indicator" id="raid-stats-indicator" style="color:rgba(255,255,255,0.5);font-size:14px">▼ Click to view</span>
                    </div>
                    <div id="raid-stats-content" style="display:none;margin-top:15px;padding-top:15px;border-top:1px solid rgba(255,255,255,0.1)">
                        <div class="loading" style="text-align:center;padding:40px;color:rgba(255,255,255,0.6)">
                            ⏳ Loading raid statistics...
                        </div>
                    </div>
                </div>
                
                <div style="display:grid;gap:15px">
                    {chars_html}
                </div>
            </div>
            
            <script>
                let loadedCharacters = new Set();
                
                async function toggleCharacterDetails(characterId) {{
                    const detailsDiv = document.getElementById('details-' + characterId);
                    const card = document.querySelector('[data-character-id="' + characterId + '"]');
                    const indicator = card.querySelector('.expand-indicator');
                    
                    if (detailsDiv.style.display === 'none') {{
                        detailsDiv.style.display = 'block';
                        card.classList.add('expanded');
                        indicator.textContent = '▲ Click to collapse';
                        
                        if (!loadedCharacters.has(characterId)) {{
                            await loadCharacterDetails(characterId);
                        }}
                    }} else {{
                        detailsDiv.style.display = 'none';
                        card.classList.remove('expanded');
                        indicator.textContent = '▼ Click to view details';
                    }}
                }}
                
                async function loadCharacterDetails(characterId, forceRefresh = false) {{
                    const detailsDiv = document.getElementById('details-' + characterId);
                    
                    if (!forceRefresh) {{
                        detailsDiv.innerHTML = '<div class="loading" style="text-align:center;padding:20px;color:rgba(255,255,255,0.6)">⏳ Loading character data...</div>';
                    }}
                    
                    try {{
                        const url = '/admin/api/character-details/' + characterId + (forceRefresh ? '?refresh=true' : '');
                        const response = await fetch(url);
                        const result = await response.json();
                        
                        if (!result.success) {{
                            detailsDiv.innerHTML = '<p style="color:#ff6b6b;padding:20px;text-align:center">❌ Failed to load character data: ' + (result.error || 'Unknown error') + '</p>';
                            return;
                        }}
                        
                        const data = result.data;
                        loadedCharacters.add(characterId);
                        
                        detailsDiv.innerHTML = buildCharacterDetailsHTML(data, characterId, result.cached, result.cached_at);
                        
                        // Update item level in the header if available
                        if (data.average_item_level || data.item_level_equipped) {{
                            const card = document.querySelector(`[data-character-id="${{characterId}}"]`);
                            if (card) {{
                                const ilvlDisplay = card.querySelector('.character-header > div > div:last-child > div:first-child');
                                if (ilvlDisplay) {{
                                    const ilvl = Math.round(data.average_item_level || data.item_level_equipped);
                                    ilvlDisplay.textContent = ilvl;
                                }}
                            }}
                        }}
                        
                        // Update level in the header if available
                        if (data.level) {{
                            const levelEl = document.getElementById('level-' + characterId);
                            if (levelEl) {{
                                levelEl.innerHTML = '<strong>Level:</strong> ' + data.level;
                            }}
                        }}
                        
                    }} catch (err) {{
                        console.error(err);
                        detailsDiv.innerHTML = '<p style="color:#ff6b6b;padding:20px;text-align:center">❌ Error loading data: ' + err.message + '</p>';
                    }}
                }}
                
                async function getSimcString(characterId) {{
                    try {{
                        const response = await fetch('/admin/api/character-simc/' + characterId);
                        const result = await response.json();
                        
                        if (!result.success) {{
                            alert('Failed to generate SimC string: ' + (result.error || 'Unknown error'));
                            return;
                        }}
                        
                        // Create modal to display SimC string
                        const modal = document.createElement('div');
                        modal.id = 'simc-modal';
                        modal.style.cssText = `
                            position: fixed;
                            top: 0;
                            left: 0;
                            width: 100%;
                            height: 100%;
                            background: rgba(0,0,0,0.8);
                            display: flex;
                            align-items: center;
                            justify-content: center;
                            z-index: 10000;
                            padding: 20px;
                        `;
                        
                        const modalContent = document.createElement('div');
                        modalContent.style.cssText = `
                            background: linear-gradient(135deg, #1a1a2e 0%, #16213e 100%);
                            border-radius: 12px;
                            padding: 30px;
                            max-width: 800px;
                            width: 100%;
                            max-height: 80vh;
                            overflow: auto;
                            box-shadow: 0 20px 60px rgba(0,0,0,0.5);
                        `;
                        
                        modalContent.innerHTML = `
                            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:20px">
                                <h2 style="margin:0;color:#5865F2">📊 SimulationCraft String</h2>
                                <button onclick="closeSimcModal()" style="background:none;border:none;color:#fff;font-size:24px;cursor:pointer;padding:0;width:30px;height:30px">&times;</button>
                            </div>
                            <p style="margin-bottom:15px;color:rgba(255,255,255,0.7)">
                                Copy this string and paste it into <a href="https://www.raidbots.com/simbot" target="_blank" style="color:#5865F2">Raidbots</a> or SimulationCraft to simulate your character.
                            </p>
                            <div style="position:relative">
                                <textarea readonly id="simc-textarea" style="
                                    width: 100%;
                                    height: 400px;
                                    background: rgba(0,0,0,0.3);
                                    border: 1px solid rgba(255,255,255,0.2);
                                    border-radius: 8px;
                                    padding: 15px;
                                    color: #fff;
                                    font-family: 'Courier New', monospace;
                                    font-size: 13px;
                                    resize: vertical;
                                    box-sizing: border-box;
                                ">${{result.simc}}</textarea>
                                <button onclick="copySimcToClipboard()" style="
                                    position: absolute;
                                    top: 10px;
                                    right: 10px;
                                    background: #5865F2;
                                    color: white;
                                    border: none;
                                    padding: 8px 16px;
                                    border-radius: 6px;
                                    cursor: pointer;
                                    font-size: 14px;
                                    font-weight: 600;
                                " onmouseover="this.style.background='#4752C4'" onmouseout="this.style.background='#5865F2'">
                                    📋 Copy to Clipboard
                                </button>
                            </div>
                            <div style="margin-top:15px;padding:12px;background:rgba(88,101,242,0.1);border-radius:6px;font-size:13px">
                                <strong>Tip:</strong> Visit <a href="https://www.raidbots.com/simbot" target="_blank" style="color:#5865F2">Raidbots.com</a>, select "Quick Sim", paste this string, and click "Run Simulation" to see your DPS potential!
                            </div>
                        `;
                        
                        modal.appendChild(modalContent);
                        document.body.appendChild(modal);
                        
                        // Focus the textarea and select all text for easy copying
                        const textarea = document.getElementById('simc-textarea');
                        textarea.focus();
                        textarea.select();
                        
                    }} catch (err) {{
                        console.error(err);
                        alert('Error generating SimC string: ' + err.message);
                    }}
                }}
                
                function copySimcToClipboard() {{
                    const textarea = document.getElementById('simc-textarea');
                    textarea.select();
                    document.execCommand('copy');
                    
                    // Show feedback
                    const button = event.target;
                    const originalText = button.textContent;
                    button.textContent = '✅ Copied!';
                    button.style.background = '#43b581';
                    
                    setTimeout(() => {{
                        button.textContent = originalText;
                        button.style.background = '#5865F2';
                    }}, 2000);
                }}
                
                function closeSimcModal() {{
                    const modal = document.getElementById('simc-modal');
                    if (modal) {{
                        modal.remove();
                    }}
                }}
                
                function buildCharacterDetailsHTML(data, characterId, cached, cachedAt) {{
                    let html = '';
                    
                    // M+ Score Section
                    if (data.mythic_plus_score && data.mythic_plus_score > 0) {{
                        html += `
                            <div class="section-title">⚔️ Mythic+ Rating</div>
                            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:10px;margin-bottom:20px">
                                <div class="stat-box">
                                    <div style="font-size:24px;font-weight:700;color:#5865F2">${{Math.round(data.mythic_plus_score)}}</div>
                                    <div style="font-size:12px;color:rgba(255,255,255,0.6)">Overall</div>
                                </div>
                                <div class="stat-box">
                                    <div style="font-size:18px;font-weight:600">${{Math.round(data.mythic_plus_score_tank || 0)}}</div>
                                    <div style="font-size:12px;color:rgba(255,255,255,0.6)">Tank</div>
                                </div>
                                <div class="stat-box">
                                    <div style="font-size:18px;font-weight:600">${{Math.round(data.mythic_plus_score_healer || 0)}}</div>
                                    <div style="font-size:12px;color:rgba(255,255,255,0.6)">Healer</div>
                                </div>
                                <div class="stat-box">
                                    <div style="font-size:18px;font-weight:600">${{Math.round(data.mythic_plus_score_dps || 0)}}</div>
                                    <div style="font-size:12px;color:rgba(255,255,255,0.6)">DPS</div>
                                </div>
                            </div>
                        `;
                    }}
                    
                    // Raid Progress Section
                    if (data.raid_progression && Object.keys(data.raid_progression).length > 0) {{
                        html += '<div class="section-title">🏰 Raid Progression</div>';
                        
                        for (const [raidName, progress] of Object.entries(data.raid_progression)) {{
                            const normal = progress.normal_bosses_killed || 0;
                            const heroic = progress.heroic_bosses_killed || 0;
                            const mythic = progress.mythic_bosses_killed || 0;
                            const total = progress.total_bosses || 0;
                            
                            if (total > 0) {{
                                const raidDisplayName = raidName.replace(/-/g, ' ').split(' ').map(w => w.charAt(0).toUpperCase() + w.slice(1)).join(' ');
                                html += `
                                    <div style="margin-bottom:10px;padding:12px;background:rgba(255,255,255,0.05);border-radius:8px">
                                        <div style="font-weight:600;margin-bottom:8px">${{raidDisplayName}}</div>
                                        <div style="display:flex;gap:20px;font-size:14px;flex-wrap:wrap">
                                            <span style="color:#00ff00">Normal: ${{normal}}/${{total}}</span>
                                            <span style="color:#0088ff">Heroic: ${{heroic}}/${{total}}</span>
                                            <span style="color:#ff6b6b">Mythic: ${{mythic}}/${{total}}</span>
                                        </div>
                                    </div>
                                `;
                            }}
                        }}
                    }}
                    
                    // Best M+ Runs
                    if (data.mythic_plus_best_runs && data.mythic_plus_best_runs.length > 0) {{
                        html += `
                            <div class="section-title">🏆 Best Mythic+ Runs (Top 5)</div>
                            <div style="display:grid;gap:8px;margin-bottom:20px">
                        `;
                        
                        data.mythic_plus_best_runs.slice(0, 5).forEach(run => {{
                            const upgradeText = run.num_keystone_upgrades > 0 ? `+${{run.num_keystone_upgrades}} chest` : 'Timed';
                            html += `
                                <div class="dungeon-run">
                                    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px">
                                        <span style="font-weight:600">${{run.dungeon}}</span>
                                        <span style="color:#5865F2;font-weight:700;font-size:16px">+${{run.mythic_level}}</span>
                                    </div>
                                    <div style="color:rgba(255,255,255,0.6);font-size:12px">
                                        ${{upgradeText}} · Score: ${{Math.round(run.score)}} · ${{new Date(run.completed_at).toLocaleDateString()}}
                                    </div>
                                </div>
                            `;
                        }});
                        
                        html += '</div>';
                    }}
                    
                    // Character Info
                    if (data.active_spec || data.achievement_points || data.covenant) {{
                        html += '<div class="section-title">📊 Character Info</div>';
                        html += '<div style="display:grid;gap:10px;margin-bottom:20px;background:rgba(255,255,255,0.05);padding:15px;border-radius:8px">';
                        
                        if (data.active_spec) {{
                            html += `<div><strong>Active Spec:</strong> ${{data.active_spec}}</div>`;
                        }}
                        if (data.achievement_points) {{
                            html += `<div><strong>Achievement Points:</strong> ${{data.achievement_points.toLocaleString()}}</div>`;
                        }}
                        if (data.covenant) {{
                            html += `<div><strong>Covenant:</strong> ${{data.covenant}}${{data.renown ? ' (Renown ' + data.renown + ')' : ''}}</div>`;
                        }}
                        if (data.guild) {{
                            html += `<div><strong>Guild:</strong> ${{data.guild}}</div>`;
                        }}
                        
                        html += '</div>';
                    }}
                    
                    // Equipped Gear - WoW Character Panel Layout
                    if (data.equipped_items && data.equipped_items.length > 0) {{
                        html += '<div class="section-title">🎒 Equipped Gear</div>';
                        html += '<div class="gear-grid" style="margin-bottom:20px">';
                        
                        // Organize items by slot
                        const itemsBySlot = {{}};
                        data.equipped_items.forEach(item => {{
                            itemsBySlot[item.slot.type] = item;
                        }});
                        
                        // Helper function to create gear item HTML
                        const createGearItem = (slotType) => {{
                            const item = itemsBySlot[slotType];
                            if (!item) return '';
                            
                            const qualityColor = getQualityColor(item.quality.type);
                            const slotName = getSlotName(slotType);
                            const enchantText = item.enchantments ? ' 🌟' : '';
                            const socketText = item.sockets ? ' 💎' : '';
                            const iconUrl = getItemIconUrl(item);
                            
                            return `
                                <div class="gear-item" style="border-color: ${{qualityColor}}" 
                                     onmouseenter="showItemTooltip(event, ${{JSON.stringify(item).replace(/"/g, '&quot;')}})"
                                     onmouseleave="hideItemTooltip()">
                                    <img src="${{iconUrl}}" class="item-icon" alt="${{item.name}}" onerror="this.style.display='none'">
                                    <div style="flex:1;min-width:0">
                                        <div style="font-weight:600;color:${{qualityColor}};font-size:12px;margin-bottom:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${{item.name}}${{enchantText}}${{socketText}}</div>
                                        <div style="font-size:10px;color:rgba(255,255,255,0.5)">${{slotName}} · iLvl ${{item.level.value}}</div>
                                    </div>
                                </div>
                            `;
                        }};
                        
                        // Left Column (Head -> Wrist)
                        html += '<div class="gear-column">';
                        ['HEAD', 'NECK', 'SHOULDER', 'BACK', 'CHEST', 'WRIST'].forEach(slot => {{
                            html += createGearItem(slot);
                        }});
                        html += '</div>';
                        
                        // Center Column (Character Model + Weapons)
                        html += '<div class="character-model">';
                        if (data.character_render_url) {{
                            html += `<img src="${{data.character_render_url}}" 
                                         alt="Character" 
                                         style="max-width:300px;max-height:400px;border-radius:12px;box-shadow:0 8px 32px rgba(0,0,0,0.5)"
                                         onerror="this.style.display='none'">`;
                        }}
                        
                        // Weapon slots at bottom
                        html += '<div class="weapon-slots">';
                        html += createGearItem('MAIN_HAND');
                        html += createGearItem('OFF_HAND');
                        html += '</div>';
                        html += '</div>';
                        
                        // Right Column (Hands -> Trinkets)
                        html += '<div class="gear-column">';
                        ['HANDS', 'WAIST', 'LEGS', 'FEET', 'FINGER_1', 'FINGER_2', 'TRINKET_1', 'TRINKET_2'].forEach(slot => {{
                            html += createGearItem(slot);
                        }});
                        html += '</div>';
                        
                        html += '</div>';
                    }}
                    
                    // Talents/Specialization
                    if (data.active_specialization && data.active_specialization.talents) {{
                        html += '<div class="section-title">🌟 Active Talents</div>';
                        html += '<div style="margin-bottom:20px">';
                        
                        data.active_specialization.talents.forEach(talent => {{
                            html += `<span class="talent-choice">${{talent.talent.name}}</span>`;
                        }});
                        
                        html += '</div>';
                    }}
                    
                    // Links and Actions
                    html += '<div style="display:flex;gap:10px;margin-top:20px;flex-wrap:wrap">';
                    
                    if (data.raiderio_url) {{
                        html += `<a href="${{data.raiderio_url}}" target="_blank" class="btn btn-secondary" style="font-size:14px">View on Raider.IO</a>`;
                    }}
                    
                    // Warcraft Logs link
                    if (data.character_name && data.realm) {{
                        const wclRegion = data.region || 'eu';
                        const wclRealm = data.realm.replace(/'/g, '');
                        const wclName = data.character_name;
                        const wclUrl = `https://www.warcraftlogs.com/character/${{wclRegion}}/${{wclRealm}}/${{wclName}}`;
                        html += `<a href="${{wclUrl}}" target="_blank" class="btn btn-secondary" style="font-size:14px">View on Warcraft Logs</a>`;
                    }}
                    
                    // SimC button
                    html += `<button onclick="event.stopPropagation(); getSimcString(${{characterId}})" class="btn btn-secondary" style="font-size:14px">📊 Get SimC String</button>`;
                    
                    html += `<button onclick="event.stopPropagation(); loadCharacterDetails(${{characterId}}, true)" class="btn btn-secondary" style="font-size:14px">🔄 Refresh Data</button>`;
                    html += '</div>';
                    
                    if (cached && cachedAt) {{
                        const cachedTime = new Date(cachedAt).toLocaleString();
                        html += `<div style="margin-top:15px;padding:10px;background:rgba(255,255,255,0.03);border-radius:6px;font-size:12px;color:rgba(255,255,255,0.5)">📦 Cached data from ${{cachedTime}}</div>`;
                    }}
                    
                    return html;
                }}
                
                function getQualityColor(qualityType) {{
                    const colors = {{
                        'POOR': '#9d9d9d',
                        'COMMON': '#ffffff',
                        'UNCOMMON': '#1eff00',
                        'RARE': '#0070dd',
                        'EPIC': '#a335ee',
                        'LEGENDARY': '#ff8000',
                        'ARTIFACT': '#e6cc80',
                        'HEIRLOOM': '#00ccff'
                    }};
                    return colors[qualityType] || '#ffffff';
                }}
                
                function getSlotName(slotType) {{
                    const names = {{
                        'HEAD': 'Head',
                        'NECK': 'Neck',
                        'SHOULDER': 'Shoulder',
                        'BACK': 'Back',
                        'CHEST': 'Chest',
                        'WRIST': 'Wrist',
                        'HANDS': 'Hands',
                        'WAIST': 'Waist',
                        'LEGS': 'Legs',
                        'FEET': 'Feet',
                        'FINGER_1': 'Ring 1',
                        'FINGER_2': 'Ring 2',
                        'TRINKET_1': 'Trinket 1',
                        'TRINKET_2': 'Trinket 2',
                        'MAIN_HAND': 'Main Hand',
                        'OFF_HAND': 'Off Hand'
                    }};
                    return names[slotType] || slotType;
                }}
                
                function getItemIconUrl(item) {{
                    // Use the icon URL we fetched in Python if available
                    if (item.icon_url) {{
                        return item.icon_url;
                    }}
                    
                    // Fallback: create a colored placeholder based on quality
                    const qualityColor = getQualityColor(item.quality.type);
                    
                    // Create SVG placeholder with quality color and item level
                    const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="56" height="56">
                        <rect width="56" height="56" fill="${{qualityColor}}" opacity="0.3"/>
                        <rect width="56" height="56" fill="none" stroke="${{qualityColor}}" stroke-width="2"/>
                        <text x="28" y="32" text-anchor="middle" fill="${{qualityColor}}" font-size="16" font-weight="bold">${{item.level.value}}</text>
                    </svg>`;
                    
                    return 'data:image/svg+xml,' + encodeURIComponent(svg);
                }}
                
                let tooltipElement = null;
                
                function showItemTooltip(event, itemData) {{
                    if (!tooltipElement) {{
                        tooltipElement = document.createElement('div');
                        tooltipElement.className = 'item-tooltip';
                        document.body.appendChild(tooltipElement);
                    }}
                    
                    const item = typeof itemData === 'string' ? JSON.parse(itemData) : itemData;
                    const qualityColor = getQualityColor(item.quality.type);
                    const iconUrl = getItemIconUrl(item);
                    
                    let tooltipHTML = `
                        <div style="display:flex;gap:10px;margin-bottom:10px;align-items:start">
                            <img src="${{iconUrl}}" style="width:48px;height:48px;border-radius:6px;border:2px solid ${{qualityColor}};flex-shrink:0" alt="${{item.name}}" onerror="this.style.display='none'">
                            <div style="flex:1">
                                <div style="color:${{qualityColor}};font-weight:700;font-size:14px;margin-bottom:4px">${{item.name}}</div>
                                <div style="color:rgba(255,255,255,0.7);font-size:12px">Item Level ${{item.level.value}}</div>
                            </div>
                        </div>
                    `;
                    
                    // Show item binding
                    if (item.binding && item.binding.name) {{
                        tooltipHTML += `<div style="color:rgba(255,255,255,0.6);font-size:11px;margin-bottom:4px">${{item.binding.name}}</div>`;
                    }}
                    
                    // Show slot
                    if (item.slot) {{
                        tooltipHTML += `<div style="color:rgba(255,255,255,0.6);font-size:11px;margin-bottom:8px">${{item.slot.name}}</div>`;
                    }}
                    
                    // Show armor/weapon info
                    if (item.armor) {{
                        tooltipHTML += `<div style="color:rgba(255,255,255,0.8);margin-bottom:4px">${{item.armor.display.display_string}}</div>`;
                    }}
                    if (item.weapon) {{
                        const dmg = item.weapon.damage;
                        const dps = item.weapon.dps;
                        tooltipHTML += `<div style="color:rgba(255,255,255,0.8);margin-bottom:4px">
                            ${{dmg.display_string}}<br>
                            (${{dps.display_string}})
                        </div>`;
                    }}
                    
                    // Show stats
                    if (item.stats && item.stats.length > 0) {{
                        tooltipHTML += '<div style="border-top:1px solid rgba(255,255,255,0.2);margin:8px 0;padding-top:8px">';
                        item.stats.forEach(stat => {{
                            const statColor = stat.is_negated ? '#ff6b6b' : '#00ff88';
                            tooltipHTML += `<div style="color:${{statColor}};font-size:12px;margin-bottom:2px">
                                +${{stat.display.display_string}}
                            </div>`;
                        }});
                        tooltipHTML += '</div>';
                    }}
                    
                    // Show enchantments
                    if (item.enchantments && item.enchantments.length > 0) {{
                        tooltipHTML += '<div style="border-top:1px solid rgba(255,255,255,0.2);margin:8px 0;padding-top:8px">';
                        item.enchantments.forEach(ench => {{
                            tooltipHTML += `<div style="color:#00ff88;font-size:12px;margin-bottom:2px">
                                🌟 ${{ench.display_string}}
                            </div>`;
                        }});
                        tooltipHTML += '</div>';
                    }}
                    
                    // Show sockets
                    if (item.sockets && item.sockets.length > 0) {{
                        tooltipHTML += '<div style="border-top:1px solid rgba(255,255,255,0.2);margin:8px 0;padding-top:8px">';
                        item.sockets.forEach(socket => {{
                            if (socket.item) {{
                                tooltipHTML += `<div style="color:#8888ff;font-size:12px;margin-bottom:2px">
                                    💎 ${{socket.item.name}}
                                </div>`;
                            }} else {{
                                tooltipHTML += `<div style="color:rgba(255,255,255,0.5);font-size:12px;margin-bottom:2px">
                                    ◇ Empty Socket
                                </div>`;
                            }}
                        }});
                        tooltipHTML += '</div>';
                    }}
                    
                    // Show spells (on-use, on-equip effects)
                    if (item.spells && item.spells.length > 0) {{
                        tooltipHTML += '<div style="border-top:1px solid rgba(255,255,255,0.2);margin:8px 0;padding-top:8px">';
                        item.spells.forEach(spell => {{
                            const spellText = spell.description || spell.spell.name;
                            tooltipHTML += `<div style="color:#00ff88;font-size:12px;margin-bottom:4px;line-height:1.4">
                                ${{spellText}}
                            </div>`;
                        }});
                        tooltipHTML += '</div>';
                    }}
                    
                    // Show description
                    if (item.description) {{
                        tooltipHTML += `<div style="border-top:1px solid rgba(255,255,255,0.2);margin:8px 0;padding-top:8px">
                            <div style="color:#ffd700;font-size:11px;font-style:italic;line-height:1.4">${{item.description}}</div>
                        </div>`;
                    }}
                    
                    // Show item set
                    if (item.set) {{
                        tooltipHTML += `<div style="border-top:1px solid rgba(255,255,255,0.2);margin:8px 0;padding-top:8px">
                            <div style="color:#ffd700;font-size:12px;margin-bottom:4px">${{item.set.item_set.name}}</div>
                        </div>`;
                    }}
                    
                    tooltipElement.innerHTML = tooltipHTML;
                    tooltipElement.style.display = 'block';
                    
                    // Position tooltip
                    const rect = event.target.closest('.gear-item').getBoundingClientRect();
                    const tooltipRect = tooltipElement.getBoundingClientRect();
                    
                    let left = rect.right + 10;
                    let top = rect.top;
                    
                    // Keep tooltip on screen
                    if (left + tooltipRect.width > window.innerWidth) {{
                        left = rect.left - tooltipRect.width - 10;
                    }}
                    if (top + tooltipRect.height > window.innerHeight) {{
                        top = window.innerHeight - tooltipRect.height - 10;
                    }}
                    
                    tooltipElement.style.left = left + 'px';
                    tooltipElement.style.top = top + window.scrollY + 'px';
                }}
                
                function hideItemTooltip() {{
                    if (tooltipElement) {{
                        tooltipElement.style.display = 'none';
                    }}
                }}
                
                // Load raid statistics
                async function loadRaidStats() {{
                    const discordId = '{discord_id}';
                    const container = document.getElementById('raid-stats-content');
                    
                    try {{
                        const response = await fetch('/admin/api/user-raid-stats/' + discordId);
                        const result = await response.json();
                        
                        if (!result.success) {{
                            container.innerHTML = '<p style="color:#ff6b6b;padding:20px;text-align:center">❌ No raid event data found</p>';
                            return;
                        }}
                        
                        const {{ stats, signups, role_distribution, top_characters, attendance }} = result;

                        // Build stats overview
                        let html = '<div class="stats" style="margin-bottom:20px">';
                        html += `
                            <div class="stat">
                                <div class="stat-value">${{stats.total_events || 0}}</div>
                                <div class="stat-label">Total Events</div>
                            </div>
                            <div class="stat">
                                <div class="stat-value">${{stats.signed_count || 0}}</div>
                                <div class="stat-label">Signed up</div>
                            </div>
                        `;
                        // Real attendance from analyzed raid logs (absent / benched signups excluded)
                        if (attendance && attendance.tracked > 0) {{
                            const rate = Math.round(100 * attendance.present / attendance.tracked);
                            const missed = attendance.no_shows.map(n => n.title + (n.date ? ' (' + n.date + ')' : '')).join('\\n');
                            html += `
                                <div class="stat" title="Signed / late / tentative signups whose character was in the raid log">
                                    <div class="stat-value">${{attendance.present}}/${{attendance.tracked}}</div>
                                    <div class="stat-label">Showed up (${{rate}}%)</div>
                                </div>
                                <div class="stat" title="${{missed || 'None'}}">
                                    <div class="stat-value" style="color:${{attendance.no_shows.length ? '#ff6b6b' : '#51cf66'}}">${{attendance.no_shows.length}}</div>
                                    <div class="stat-label">No-shows</div>
                                </div>
                            `;
                        }}
                        html += '</div>';
                        
                        // Status breakdown
                        if (stats.total_events > 0) {{
                            html += '<div style="margin-bottom:20px">';
                            html += '<h3 style="margin:0 0 10px 0;color:rgba(255,255,255,0.8);font-size:14px">Status Breakdown</h3>';
                            html += '<div style="display:flex;gap:10px;flex-wrap:wrap">';
                            
                            const statusColors = {{
                                signed: '#28a745',
                                late: '#ffc107',
                                tentative: '#17a2b8',
                                absent: '#dc3545',
                                benched: '#6c757d'
                            }};
                            
                            const statusLabels = {{
                                signed: 'Signed',
                                late: 'Late',
                                tentative: 'Tentative',
                                absent: 'Absent',
                                benched: 'Benched'
                            }};
                            
                            ['signed', 'late', 'tentative', 'benched', 'absent'].forEach(status => {{
                                const count = stats[status + '_count'] || 0;
                                if (count > 0) {{
                                    const percentage = Math.round((count / stats.total_events) * 100);
                                    html += `
                                        <div style="background:rgba(255,255,255,0.05);padding:8px 12px;border-radius:6px;border-left:3px solid ${{statusColors[status]}}">
                                            <div style="font-weight:600;color:${{statusColors[status]}}">${{count}} ${{statusLabels[status]}}</div>
                                            <div style="font-size:11px;color:rgba(255,255,255,0.5)">${{percentage}}%</div>
                                        </div>
                                    `;
                                }}
                            }});
                            
                            html += '</div>';
                            html += '</div>';
                        }}
                        
                        // Role distribution
                        if (role_distribution.length > 0) {{
                            html += '<div style="margin-bottom:20px">';
                            html += '<h3 style="margin:0 0 10px 0;color:rgba(255,255,255,0.8);font-size:14px">Role Distribution</h3>';
                            html += '<div style="display:flex;gap:10px;flex-wrap:wrap">';
                            
                            const roleEmojis = {{
                                tank: '🛡️',
                                healer: '💚',
                                melee: '⚔️',
                                ranged: '🏹',
                                dps: '⚔️'
                            }};
                            
                            role_distribution.forEach(role => {{
                                const emoji = roleEmojis[role.role] || '⚔️';
                                const percentage = Math.round((role.count / stats.total_events) * 100);
                                html += `
                                    <div style="background:rgba(255,255,255,0.05);padding:8px 12px;border-radius:6px">
                                        <div style="font-weight:600">${{emoji}} ${{role.role.charAt(0).toUpperCase() + role.role.slice(1)}}</div>
                                        <div style="font-size:11px;color:rgba(255,255,255,0.5)">${{role.count}} events (${{percentage}}%)</div>
                                    </div>
                                `;
                            }});
                            
                            html += '</div>';
                            html += '</div>';
                        }}
                        
                        // Top characters
                        if (top_characters.length > 0) {{
                            html += '<div style="margin-bottom:20px">';
                            html += '<h3 style="margin:0 0 10px 0;color:rgba(255,255,255,0.8);font-size:14px">Most Played Characters</h3>';
                            html += '<div style="display:flex;gap:10px;flex-wrap:wrap">';
                            
                            top_characters.forEach(char => {{
                                html += `
                                    <div style="background:rgba(255,255,255,0.05);padding:8px 12px;border-radius:6px">
                                        <div style="font-weight:600">${{char.character_name}}</div>
                                        <div style="font-size:11px;color:rgba(255,255,255,0.5)">${{char.character_class}} • ${{char.event_count}} events</div>
                                    </div>
                                `;
                            }});
                            
                            html += '</div>';
                            html += '</div>';
                        }}
                        
                        // Recent events
                        if (signups.length > 0) {{
                            html += '<div>';
                            html += '<h3 style="margin:0 0 10px 0;color:rgba(255,255,255,0.8);font-size:14px">Recent Events</h3>';
                            html += '<div style="display:grid;gap:10px">';
                            
                            const statusColors = {{
                                signed: '#28a745',
                                late: '#ffc107',
                                tentative: '#17a2b8',
                                absent: '#dc3545',
                                benched: '#6c757d'
                            }};
                            
                            const statusEmojis = {{
                                signed: '✅',
                                late: '🕐',
                                tentative: '⚖️',
                                absent: '❌',
                                benched: '📋'
                            }};
                            
                            signups.slice(0, 10).forEach(signup => {{
                                const statusColor = statusColors[signup.status] || '#888';
                                const statusEmoji = statusEmojis[signup.status] || '✓';
                                const hasLog = signup.log_url ? '📊' : '';
                                
                                html += `
                                    <div style="background:rgba(255,255,255,0.05);padding:10px;border-radius:6px;border-left:3px solid ${{statusColor}}">
                                        <div style="display:flex;justify-content:space-between;align-items:start;gap:10px;flex-wrap:wrap">
                                            <div>
                                                <div style="font-weight:600;margin-bottom:4px">${{signup.event_title}}</div>
                                                <div style="font-size:12px;color:rgba(255,255,255,0.6)">
                                                    ${{signup.character_name}} • ${{signup.character_class}} • ${{signup.role}}${{signup.spec ? ' (' + signup.spec + ')' : ''}}
                                                </div>
                                            </div>
                                            <div style="text-align:right">
                                                <div style="font-size:12px;color:rgba(255,255,255,0.7)">${{signup.event_date}} ${{signup.event_time}}</div>
                                                <div style="font-size:12px;margin-top:4px">
                                                    <span style="background:${{statusColor}};padding:2px 8px;border-radius:4px;color:#fff">
                                                        ${{statusEmoji}} ${{signup.status}}
                                                    </span>
                                                    ${{hasLog ? '<span style="margin-left:4px">' + hasLog + '</span>' : ''}}
                                                </div>
                                            </div>
                                        </div>
                                        ${{signup.log_url ? '<div style="margin-top:8px"><a href="' + signup.log_url + '" target="_blank" style="color:#5865F2;font-size:12px">View Logs →</a></div>' : ''}}
                                    </div>
                                `;
                            }});
                            
                            html += '</div>';
                            
                            if (signups.length > 10) {{
                                html += `<p style="margin-top:10px;color:rgba(255,255,255,0.5);font-size:12px;text-align:center">Showing 10 of ${{signups.length}} events</p>`;
                            }}
                            
                            html += '</div>';
                        }}
                        
                        container.innerHTML = html;
                        
                    }} catch (err) {{
                        console.error(err);
                        container.innerHTML = '<p style="color:#ff6b6b;padding:20px;text-align:center">❌ Error loading raid data: ' + err.message + '</p>';
                    }}
                }}
                
                // Toggle raid stats section
                let raidStatsLoaded = false;
                function toggleRaidStats() {{
                    const content = document.getElementById('raid-stats-content');
                    const indicator = document.getElementById('raid-stats-indicator');
                    const section = document.getElementById('raid-stats-section');
                    
                    if (content.style.display === 'none') {{
                        content.style.display = 'block';
                        section.classList.add('expanded');
                        indicator.textContent = '▲ Click to collapse';
                        
                        // Load data on first expand
                        if (!raidStatsLoaded) {{
                            loadRaidStats();
                            raidStatsLoaded = true;
                        }}
                    }} else {{
                        content.style.display = 'none';
                        section.classList.remove('expanded');
                        indicator.textContent = '▼ Click to view';
                    }}
                }}
            </script>
        </body>
        </html>
        """
        return web.Response(text=html, content_type='text/html')
        
    except web.HTTPFound:
        raise
    except Exception as e:
        logger.error(f"Error fetching user characters: {e}")
        return web.Response(text=f"Error: {e}", status=500)


# ============================================================================
# Events History Page
# ============================================================================

@require_auth
async def handle_events_page(request):
    """GET /admin/events - show raid events history with filtering"""
    import json
    
    session = request['session']
    
    # Get filter parameters
    from_date = request.query.get('from', '')
    to_date = request.query.get('to', '')
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Build query with optional date filters
        query = """
            SELECT 
                e.id,
                e.guild_id,
                e.title,
                e.description,
                e.event_date,
                e.event_time,
                e.created_by,
                e.created_at,
                e.log_url,
                e.log_detected_at,
                e.signups_closed,
                e.signup_deadline,
                COUNT(rs.id) as signup_count
            FROM raid_events e
            LEFT JOIN raid_signups rs ON e.id = rs.event_id
            WHERE 1=1
        """
        params = []
        
        if from_date:
            query += " AND e.event_date >= %s"
            params.append(from_date)
        
        if to_date:
            query += " AND e.event_date <= %s"
            params.append(to_date)
        
        query += """
            GROUP BY e.id
            ORDER BY e.event_date DESC, e.event_time DESC
            LIMIT 100
        """
        
        cursor.execute(query, params)
        events = cursor.fetchall()

        # Which attached logs have a raid analysis (raidanalysis package) to link to
        import re
        log_codes = {}
        for e in events:
            match = re.search(r'reports/([A-Za-z0-9]{16})', e['log_url'] or '')
            if match:
                log_codes[e['id']] = match.group(1)
        try:
            from raidanalysis.attendance import event_attendance
            from raidanalysis.db import analyzed_codes
            analyzed = analyzed_codes(set(log_codes.values()))
            attendance = event_attendance(events)
        except Exception as e:
            logger.warning(f"[RAIDS] Could not look up analyzed logs: {e}")
            analyzed, attendance = set(), {}

        # Get all signups for these events with Discord user info
        event_ids = [e['id'] for e in events]
        signups_by_event = {}
        reservations_by_event = {}
        
        if event_ids:
            # Get character signups
            cursor.execute("""
                SELECT 
                    rs.event_id,
                    rs.discord_id,
                    rs.character_name,
                    rs.realm_slug,
                    rs.character_class,
                    rs.role,
                    rs.spec,
                    rs.status,
                    rs.signed_at,
                    wc.discord_display_name,
                    wc.discord_username
                FROM raid_signups rs
                LEFT JOIN wow_connections wc ON rs.discord_id = wc.discord_id
                WHERE rs.event_id = ANY(%s)
                ORDER BY 
                    CASE rs.status
                        WHEN 'signed' THEN 1
                        WHEN 'late' THEN 2
                        WHEN 'tentative' THEN 3
                        WHEN 'benched' THEN 4
                        WHEN 'absent' THEN 5
                    END,
                    rs.role, rs.character_name
            """, (event_ids,))
            
            for signup in cursor.fetchall():
                event_id = signup['event_id']
                if event_id not in signups_by_event:
                    signups_by_event[event_id] = []
                signups_by_event[event_id].append(dict(signup))
            
            # Get emoji reservations (✅ reactions without character signup)
            cursor.execute("""
                SELECT 
                    rr.event_id,
                    rr.discord_id,
                    rr.added_at,
                    wc.discord_display_name,
                    wc.discord_username
                FROM raid_reservations rr
                LEFT JOIN wow_connections wc ON rr.discord_id = wc.discord_id
                WHERE rr.event_id = ANY(%s)
                ORDER BY rr.added_at
            """, (event_ids,))
            
            for reservation in cursor.fetchall():
                event_id = reservation['event_id']
                if event_id not in reservations_by_event:
                    reservations_by_event[event_id] = []
                reservations_by_event[event_id].append(dict(reservation))
        
        # For users without stored Discord info, try to get it from the bot
        # Collect all discord IDs that need fetching
        discord_ids_to_fetch = set()
        
        for event_id, signups in signups_by_event.items():
            for signup in signups:
                if not signup.get('discord_display_name') and not signup.get('discord_username'):
                    discord_ids_to_fetch.add(signup['discord_id'])
        
        for event_id, reservations in reservations_by_event.items():
            for reservation in reservations:
                if not reservation.get('discord_display_name') and not reservation.get('discord_username'):
                    discord_ids_to_fetch.add(reservation['discord_id'])
        
        # Fetch Discord user info for all IDs at once
        discord_user_cache = {}
        if discord_bot and discord_ids_to_fetch:
            for discord_id in discord_ids_to_fetch:
                try:
                    # First try cache (instant)
                    user = discord_bot.get_user(int(discord_id))
                    if user:
                        discord_user_cache[discord_id] = {
                            'display_name': user.display_name,
                            'username': user.name
                        }
                    else:
                        # Fetch from API with timeout
                        try:
                            user = await asyncio.wait_for(
                                discord_bot.fetch_user(int(discord_id)),
                                timeout=2.0
                            )
                            if user:
                                discord_user_cache[discord_id] = {
                                    'display_name': user.display_name,
                                    'username': user.name
                                }
                        except asyncio.TimeoutError:
                            logger.debug(f"Timeout fetching Discord user {discord_id}")
                        except Exception:
                            pass
                except Exception:
                    pass
        
        # Apply fetched Discord info to signups
        for event_id, signups in signups_by_event.items():
            for signup in signups:
                if not signup.get('discord_display_name') and not signup.get('discord_username'):
                    discord_id = signup['discord_id']
                    if discord_id in discord_user_cache:
                        signup['discord_display_name'] = discord_user_cache[discord_id]['display_name']
                        signup['discord_username'] = discord_user_cache[discord_id]['username']
        
        # Apply fetched Discord info to reservations
        for event_id, reservations in reservations_by_event.items():
            for reservation in reservations:
                if not reservation.get('discord_display_name') and not reservation.get('discord_username'):
                    discord_id = reservation['discord_id']
                    if discord_id in discord_user_cache:
                        reservation['discord_display_name'] = discord_user_cache[discord_id]['display_name']
                        reservation['discord_username'] = discord_user_cache[discord_id]['username']
        
        # Get stats
        cursor.execute("SELECT COUNT(*) as total FROM raid_events")
        total_events = cursor.fetchone()['total']
        
        cursor.close()
        conn.close()
        
        # Build event data for JavaScript (for addon export)
        events_data_for_js = {}
        for event in events:
            events_data_for_js[str(event['id'])] = {
                'id': event['id'],
                'title': event['title'],
                'date': event['event_date'].isoformat() if event['event_date'] else None,
                'time': event['event_time'].isoformat() if event['event_time'] else None,
                'signups': [
                    {
                        'name': s['character_name'],
                        'realm': s['realm_slug'],
                        'class': s['character_class'],
                        'role': s['role'],
                        'spec': s.get('spec', ''),
                        'status': s['status']
                    }
                    for s in signups_by_event.get(event['id'], [])
                ]
            }
        
        # Build events HTML
        events_html = ""
        for event in events:
            event_id = event['id']
            signups = signups_by_event.get(event_id, [])
            reservations = reservations_by_event.get(event_id, [])
            
            event_date = event['event_date'].strftime('%Y-%m-%d') if event['event_date'] else 'N/A'
            event_time = event['event_time'].strftime('%H:%M') if event['event_time'] else 'N/A'
            
            # Determine if event is in the past, today, or future
            from datetime import date
            today = date.today()
            if event['event_date'] < today:
                date_badge = '<span class="badge" style="background:rgba(255,255,255,0.2)">Past</span>'
            elif event['event_date'] == today:
                date_badge = '<span class="badge" style="background:#ffc107;color:#000">Today</span>'
            else:
                date_badge = '<span class="badge" style="background:#28a745">Upcoming</span>'
            
            # Signups closed badge
            signups_closed_badge = ''
            is_signups_closed = event.get('signups_closed', False)
            if not is_signups_closed and event.get('signup_deadline'):
                from datetime import datetime as dt_cls, timezone as tz_cls
                if dt_cls.now(tz_cls.utc) >= event['signup_deadline']:
                    is_signups_closed = True
            if is_signups_closed:
                signups_closed_badge = ' <span class="badge" style="background:#dc3545">🔒 Signups Closed</span>'
            
            # Log link
            log_html = ''
            if event['log_url']:
                log_html = f'<a href="{event["log_url"]}" target="_blank" class="btn btn-sm" style="background:#f97316;color:#fff;margin-left:10px">📊 View Logs</a>'
                if log_codes.get(event['id']) in analyzed:
                    log_html += (f'<a href="/admin/raids/report/{log_codes[event["id"]]}" class="btn btn-sm" '
                                 f'style="background:#5865F2;color:#fff;margin-left:6px">⚔️ Analysis</a>')
            
            # Build signups table
            signups_html = ""
            if signups:
                signups_html = """
                <table style="margin-top:15px;font-size:14px">
                    <thead>
                        <tr>
                            <th>Character</th>
                            <th>Discord User</th>
                            <th>Class</th>
                            <th>Role</th>
                            <th>Spec</th>
                            <th>Status</th>
                        </tr>
                    </thead>
                    <tbody>
                """
                for signup in signups:
                    # Get Discord display name
                    discord_display = ''
                    if signup.get('discord_display_name'):
                        discord_display = f"{signup['discord_display_name']}"
                        if signup.get('discord_username'):
                            discord_display += f" <span style='color:rgba(255,255,255,0.5)'>@{signup['discord_username']}</span>"
                    elif signup.get('discord_username'):
                        discord_display = f"@{signup['discord_username']}"
                    else:
                        discord_display = f"<code style='font-size:11px'>{signup['discord_id']}</code>"
                    
                    # Status badge colors
                    status = signup['status'] or 'signed'
                    status_colors = {
                        'signed': '#28a745',
                        'late': '#ffc107',
                        'tentative': '#17a2b8',
                        'benched': '#6c757d',
                        'absent': '#dc3545'
                    }
                    status_color = status_colors.get(status, '#6c757d')
                    
                    # Role emoji
                    role_emojis = {'tank': '🛡️', 'healer': '💚', 'dps': '⚔️'}
                    role_emoji = role_emojis.get(signup['role'], '')
                    
                    signups_html += f"""
                    <tr>
                        <td><strong>{signup['character_name']}</strong> <span style="color:rgba(255,255,255,0.5)">({signup['realm_slug']})</span></td>
                        <td>{discord_display}</td>
                        <td>{signup['character_class'] or 'N/A'}</td>
                        <td>{role_emoji} {(signup['role'] or 'N/A').capitalize()}</td>
                        <td>{signup['spec'] or 'N/A'}</td>
                        <td><span class="badge" style="background:{status_color}">{status.capitalize()}</span></td>
                    </tr>
                    """
                signups_html += "</tbody></table>"
            else:
                signups_html = '<p style="color:rgba(255,255,255,0.5);margin-top:15px">No character signups for this event</p>'
            
            # Build reservations section (✅ emoji reactions)
            reservations_html = ""
            if reservations:
                reservations_html = """
                <div style="margin-top:20px;padding-top:15px;border-top:1px solid rgba(255,255,255,0.1)">
                    <h4 style="margin:0 0 10px 0;font-size:14px;color:rgba(255,255,255,0.7)">✅ Interested (no character selected)</h4>
                    <div style="display:flex;flex-wrap:wrap;gap:10px">
                """
                for reservation in reservations:
                    # Get Discord display name
                    discord_display = ''
                    if reservation.get('discord_display_name'):
                        discord_display = f"{reservation['discord_display_name']}"
                        if reservation.get('discord_username'):
                            discord_display += f" (@{reservation['discord_username']})"
                    elif reservation.get('discord_username'):
                        discord_display = f"@{reservation['discord_username']}"
                    else:
                        discord_display = f"ID: {reservation['discord_id']}"
                    
                    reservations_html += f"""
                    <span class="badge" style="background:rgba(255,255,255,0.15);padding:8px 12px;font-size:13px">{discord_display}</span>
                    """
                reservations_html += "</div></div>"
            
            # Combine signups and reservations
            details_content = signups_html + reservations_html
            if not signups and not reservations:
                details_content = '<p style="color:rgba(255,255,255,0.5);margin-top:15px">No signups or reservations for this event</p>'
            
            # Calculate total participants for badge
            total_participants = event['signup_count'] + len(reservations)
            participant_text = f"{event['signup_count']} signups"
            if reservations:
                participant_text += f" + {len(reservations)} interested"
            
            # Edit event button (event managers only)
            edit_event_btn = ''
            if session.get('is_event_manager'):
                edit_event_btn = f'<a href="/admin/events/{event_id}/manage" class="btn btn-sm" style="background:#f97316;color:#fff" title="Manage signups">✏️ Edit Event</a>'

            description_html = ''
            if event.get('description'):
                description_html = f'<p style="margin:5px 0;color:rgba(255,255,255,0.55);font-size:13px;white-space:pre-line">{html_escape(event["description"])}</p>'

            # Attendance from the analyzed log (absent / benched signups never count as no-shows)
            attendance_html = ''
            att = attendance.get(event_id)
            if att:
                parts = [f'👥 <strong>{len(att["present"])}/{att["expected"]}</strong> signed-up players showed up']
                if att['no_shows']:
                    parts.append(f'<span style="color:#ff8787">No-shows: {html_escape(", ".join(att["no_shows"]))}</span>')
                if att['unsigned']:
                    parts.append(f'<span style="color:rgba(255,255,255,0.6)">Played without signing up: '
                                 f'{html_escape(", ".join(att["unsigned"]))}</span>')
                attendance_html = f'<p style="margin:5px 0;font-size:13px">{" · ".join(parts)}</p>'

            events_html += f"""
            <div class="card event-card" data-event-id="{event_id}">
                <div style="display:flex;justify-content:space-between;align-items:start;flex-wrap:wrap;gap:10px">
                    <div>
                        <h3 style="margin:0">{event['title']}</h3>
                        <p style="margin:5px 0;color:rgba(255,255,255,0.7)">
                            📅 {event_date} at {event_time} {date_badge}{signups_closed_badge}
                        </p>
                        {attendance_html}
                        {description_html}
                    </div>
                    <div style="display:flex;align-items:center;gap:10px">
                        <span class="badge" style="background:#5865F2;font-size:14px">{participant_text}</span>
                        {log_html}
                        {edit_event_btn}
                        <button class="btn btn-sm" style="background:#28a745;color:#fff" onclick="copyEventString({event_id})" title="Copy import string for WoW addon">
                            🎮 Copy Event String
                        </button>
                        <button class="btn btn-secondary btn-sm toggle-details" onclick="toggleDetails({event_id})">
                            Show Details ▼
                        </button>
                    </div>
                </div>
                <div class="event-details" id="details-{event_id}" style="display:none">
                    {details_content}
                </div>
            </div>
            """
        
        if not events:
            events_html = '<div class="card"><p style="text-align:center;color:rgba(255,255,255,0.5)">No events found for the selected date range.</p></div>'
        
        # Convert event data to JSON string for JavaScript
        events_data_json = json.dumps(events_data_for_js)
        
        # Set default dates if not provided
        from datetime import timedelta
        if not from_date:
            from_date = (date.today() - timedelta(days=30)).isoformat()
        if not to_date:
            to_date = (date.today() + timedelta(days=30)).isoformat()
        
        html = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <title>LuminisBot Admin - Events History</title>
            <style>
                {ADMIN_CSS}
                .event-card {{ transition: all 0.2s; }}
                .event-card:hover {{ background: rgba(255,255,255,0.15); }}
                .event-details {{ border-top: 1px solid rgba(255,255,255,0.1); padding-top: 15px; margin-top: 15px; }}
                .filters {{ display: flex; gap: 15px; flex-wrap: wrap; margin-bottom: 20px; align-items: center; }}
                .filter-group {{ display: flex; flex-direction: column; gap: 5px; }}
                .filter-group label {{ font-size: 12px; color: rgba(255,255,255,0.7); }}
                .filter-group input {{ padding: 10px 15px; min-width: 150px; margin-bottom: 0; }}
            </style>
        </head>
        <body>
            <div class="container">
                {render_nav(session, 'events')}
                
                <div class="stats">
                    <div class="stat">
                        <div class="stat-value">{total_events}</div>
                        <div class="stat-label">Total Events</div>
                    </div>
                    <div class="stat">
                        <div class="stat-value">{len(events)}</div>
                        <div class="stat-label">Showing</div>
                    </div>
                </div>
                
                <div class="card" style="margin-top:20px">
                    <h2 style="margin-top:0">📅 Events History</h2>
                    <p style="color:rgba(255,255,255,0.6);margin-bottom:20px">View raid events with signups and Warcraft Logs</p>
                    
                    <form method="GET" action="/admin/events" class="filters">
                        <div class="filter-group">
                            <label>From Date</label>
                            <input type="date" name="from" value="{from_date}">
                        </div>
                        <div class="filter-group">
                            <label>To Date</label>
                            <input type="date" name="to" value="{to_date}">
                        </div>
                        <div class="filter-group">
                            <label>&nbsp;</label>
                            <button type="submit" class="btn btn-primary">Apply Filter</button>
                        </div>
                        <div class="filter-group">
                            <label>&nbsp;</label>
                            <a href="/admin/events" class="btn btn-secondary">Reset</a>
                        </div>
                    </form>
                </div>
                
                <div style="margin-top:20px;display:flex;flex-direction:column;gap:15px">
                    {events_html}
                </div>
            </div>
            
            <!-- Modal for Event String -->
            <div id="eventStringModal" style="display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,0.8);z-index:9999;justify-content:center;align-items:center">
                <div style="background:#1e1e2e;padding:30px;border-radius:10px;max-width:700px;width:90%;max-height:80vh;overflow-y:auto">
                    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:20px">
                        <h2 style="margin:0">🎮 WoW Addon Import String</h2>
                        <button onclick="closeEventStringModal()" style="background:none;border:none;color:#fff;font-size:24px;cursor:pointer;padding:0;line-height:1">&times;</button>
                    </div>
                    <div id="eventStringContent" style="margin-bottom:20px">
                        <div style="margin-bottom:15px">
                            <p style="color:rgba(255,255,255,0.8);margin-bottom:10px"><strong>How to use:</strong></p>
                            <ol style="color:rgba(255,255,255,0.7);margin:0;padding-left:20px">
                                <li>Click the "Copy to Clipboard" button below</li>
                                <li>In WoW, type: <code>/luminisbot</code> (or <code>/lb</code>) to open the addon</li>
                                <li>Go to the "Import String" tab</li>
                                <li>Paste the string and click "Import Event"</li>
                            </ol>
                        </div>
                        <div style="margin-bottom:15px">
                            <label style="display:block;margin-bottom:5px;color:rgba(255,255,255,0.8);font-weight:bold">Import String:</label>
                            <textarea id="eventStringTextarea" readonly style="width:100%;min-height:150px;padding:10px;background:#2a2a3e;color:#fff;border:1px solid rgba(255,255,255,0.2);border-radius:5px;font-family:monospace;font-size:12px;resize:vertical"></textarea>
                        </div>
                        <div id="eventStringInfo" style="padding:10px;background:rgba(40,167,69,0.2);border-radius:5px;margin-bottom:15px">
                            <p style="margin:0;color:rgba(255,255,255,0.9);font-size:14px"><strong id="eventStringTitle"></strong></p>
                            <p style="margin:5px 0 0 0;color:rgba(255,255,255,0.7);font-size:13px" id="eventStringDetails"></p>
                        </div>
                    </div>
                    <div style="display:flex;gap:10px;justify-content:flex-end">
                        <button onclick="closeEventStringModal()" class="btn btn-secondary">Close</button>
                        <button onclick="copyEventStringToClipboard()" class="btn btn-primary" style="background:#28a745">📋 Copy to Clipboard</button>
                    </div>
                </div>
            </div>

            <script>
                // Event data embedded in page
                const eventData = {events_data_json};

                function copyEventString(eventId) {{
                    const event = eventData[eventId];
                    if (!event) {{
                        alert('Event data not found!');
                        return;
                    }}

                    // Build event data structure (same as Discord bot)
                    const eventDataForAddon = {{
                        id: event.id,
                        title: event.title,
                        date: event.date,
                        time: event.time,
                        signups: event.signups
                    }};

                    // Encode to base64
                    const jsonStr = JSON.stringify(eventDataForAddon);
                    const encoded = btoa(unescape(encodeURIComponent(jsonStr)));

                    // Show modal with the string
                    document.getElementById('eventStringTextarea').value = encoded;
                    document.getElementById('eventStringTitle').textContent = event.title;
                    
                    const signupCount = event.signups.filter(s => s.status === 'signed').length;
                    const dateStr = event.date ? new Date(event.date).toLocaleDateString() : 'N/A';
                    const timeStr = event.time ? event.time.substring(0, 5) : 'N/A';
                    document.getElementById('eventStringDetails').textContent = '📅 ' + dateStr + ' at ' + timeStr + ' • ' + signupCount + ' signups';
                    
                    document.getElementById('eventStringModal').style.display = 'flex';
                }}

                function closeEventStringModal() {{
                    document.getElementById('eventStringModal').style.display = 'none';
                }}

                function copyEventStringToClipboard() {{
                    const textarea = document.getElementById('eventStringTextarea');
                    textarea.select();
                    textarea.setSelectionRange(0, 99999); // For mobile devices
                    
                    try {{
                        document.execCommand('copy');
                        const btn = event.target;
                        const originalText = btn.textContent;
                        btn.textContent = '✅ Copied!';
                        btn.style.background = '#28a745';
                        setTimeout(() => {{
                            btn.textContent = originalText;
                            btn.style.background = '#28a745';
                        }}, 2000);
                    }} catch (err) {{
                        alert('Failed to copy. Please select and copy manually.');
                    }}
                }}

                // Close modal when clicking outside
                document.getElementById('eventStringModal').addEventListener('click', function(e) {{
                    if (e.target === this) {{
                        closeEventStringModal();
                    }}
                }});

                // Close modal with Escape key
                document.addEventListener('keydown', function(e) {{
                    if (e.key === 'Escape') {{
                        closeEventStringModal();
                    }}
                }});

                function toggleDetails(eventId) {{
                    const details = document.getElementById('details-' + eventId);
                    const btn = document.querySelector('[data-event-id="' + eventId + '"] .toggle-details');
                    
                    if (details.style.display === 'none') {{
                        details.style.display = 'block';
                        btn.textContent = 'Hide Details ▲';
                    }} else {{
                        details.style.display = 'none';
                        btn.textContent = 'Show Details ▼';
                    }}
                }}
                
                // Expand all / collapse all functionality
                function expandAll() {{
                    document.querySelectorAll('.event-details').forEach(el => el.style.display = 'block');
                    document.querySelectorAll('.toggle-details').forEach(btn => btn.textContent = 'Hide Details ▲');
                }}
                
                function collapseAll() {{
                    document.querySelectorAll('.event-details').forEach(el => el.style.display = 'none');
                    document.querySelectorAll('.toggle-details').forEach(btn => btn.textContent = 'Show Details ▼');
                }}
            </script>
        </body>
        </html>
        """
        return web.Response(text=html, content_type='text/html')
        
    except Exception as e:
        logger.error(f"Error fetching events: {e}")
        import traceback
        traceback.print_exc()
        return web.Response(text=f"Error: {e}", status=500)


@require_admin
async def handle_users_page(request):
    """GET /admin/users - manage users (admin only)"""
    session = request['session']
    message = request.query.get('message', '')
    error = request.query.get('error', '')
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        cursor.execute("SELECT id, username, role, must_change_password, is_event_manager, created_at, last_login, created_by FROM admin_users ORDER BY created_at")
        users = cursor.fetchall()
        
        cursor.close()
        conn.close()
        
        rows_html = ""
        for user in users:
            created = user['created_at'].strftime('%Y-%m-%d %H:%M') if user['created_at'] else 'N/A'
            last_login = user['last_login'].strftime('%Y-%m-%d %H:%M') if user['last_login'] else 'Never'
            must_change = '⚠️' if user['must_change_password'] else ''
            
            # Can't delete yourself or the last admin
            delete_btn = ''
            if user['username'] != session['username']:
                delete_btn = f'''
                <form method="POST" action="/admin/users/delete" style="display:inline" 
                      onsubmit="return confirm('Delete user {user['username']}?')">
                    <input type="hidden" name="user_id" value="{user['id']}">
                    <button type="submit" class="btn btn-danger btn-sm">Delete</button>
                </form>
                '''
            
            rows_html += f"""
            <tr>
                <td>{user['username']} {must_change}</td>
                <td><span class="badge badge-{user['role']}">{user['role']}</span>{' <span class="badge" style="background:#f97316">EM</span>' if user.get('is_event_manager') else ''}</td>
                <td>{user['created_by'] or 'system'}</td>
                <td>{created}</td>
                <td>{last_login}</td>
                <td class="actions">
                    <a href="/admin/users/edit/{user['id']}" class="btn btn-secondary btn-sm">Edit</a>
                    {delete_btn}
                </td>
            </tr>
            """
        
        html = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <title>LuminisBot Admin - Users</title>
            <style>{ADMIN_CSS}</style>
        </head>
        <body>
            <div class="container">
                {render_nav(session, 'users')}
                
                {'<div class="success" style="background:rgba(81,207,102,0.2);padding:15px;border-radius:8px;margin-bottom:20px">' + message + '</div>' if message else ''}
                {'<div class="error" style="background:rgba(255,107,107,0.2);padding:15px;border-radius:8px;margin-bottom:20px">' + html_escape(error) + '</div>' if error else ''}
                
                <div class="card">
                    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:20px">
                        <h2 style="margin:0">👥 User Management</h2>
                        <a href="/admin/users/new" class="btn btn-primary">+ Add User</a>
                    </div>
                    <div class="table-wrapper">
                        <table>
                            <thead>
                                <tr><th>Username</th><th>Role</th><th>Created By</th><th>Created</th><th>Last Login</th><th>Actions</th></tr>
                            </thead>
                            <tbody>{rows_html}</tbody>
                        </table>
                    </div>
                </div>
            </div>
        </body>
        </html>
        """
        return web.Response(text=html, content_type='text/html')
        
    except Exception as e:
        logger.error(f"Error fetching users: {e}")
        return web.Response(text=f"Error: {e}", status=500)


@require_admin
async def handle_new_user_page(request):
    """GET /admin/users/new - add new user form"""
    session = request['session']
    error = request.query.get('error', '')
    
    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>LuminisBot Admin - Add User</title>
        <style>{ADMIN_CSS}</style>
    </head>
    <body>
        <div class="container">
            {render_nav(session, 'users')}
            
            <div class="card" style="max-width:500px">
                <h2>➕ Add New User</h2>
                {'<p class="error">' + html_escape(error) + '</p>' if error else ''}
                <form method="POST" action="/admin/users/new">
                    <div class="form-group">
                        <label>Username</label>
                        <input type="text" name="username" required pattern="[a-zA-Z0-9_]+" title="Letters, numbers, underscores only">
                    </div>
                    <div class="form-group">
                        <label>Password</label>
                        <input type="password" name="password" required minlength="8">
                    </div>
                    <div class="form-group">
                        <label>Role</label>
                        <select name="role">
                            <option value="user">User (read-only)</option>
                            <option value="admin">Admin (full access)</option>
                        </select>
                    </div>
                    <div class="form-group">
                        <label><input type="checkbox" name="must_change" checked> Require password change on first login</label>
                    </div>
                    <div class="form-group">
                        <label><input type="checkbox" name="is_event_manager"> Event Manager (can manage raid signups)</label>
                    </div>
                    <div class="actions">
                        <button type="submit" class="btn btn-primary">Create User</button>
                        <a href="/admin/users" class="btn btn-secondary">Cancel</a>
                    </div>
                </form>
            </div>
        </div>
    </body>
    </html>
    """
    return web.Response(text=html, content_type='text/html')


@require_admin
async def handle_new_user(request):
    """POST /admin/users/new - create new user"""
    session = request['session']
    
    try:
        data = await request.post()
        username = data.get('username', '').strip().lower()
        password = data.get('password', '')
        role = data.get('role', 'user')
        must_change = 'must_change' in data
        is_event_manager = 'is_event_manager' in data
        
        if not username or not password:
            raise web.HTTPFound('/admin/users/new?error=Username and password required')
        
        if len(password) < 8:
            raise web.HTTPFound('/admin/users/new?error=Password must be at least 8 characters')
        
        if role not in ('user', 'admin'):
            role = 'user'
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Check if username exists
        cursor.execute("SELECT id FROM admin_users WHERE username = %s", (username,))
        if cursor.fetchone():
            cursor.close()
            conn.close()
            raise web.HTTPFound(f'/admin/users/new?error=Username "{username}" already exists')
        
        # Create user
        password_hash = hash_password(password)
        cursor.execute("""
            INSERT INTO admin_users (username, password_hash, role, must_change_password, is_event_manager, created_by)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (username, password_hash, role, must_change, is_event_manager, session['username']))
        
        conn.commit()
        cursor.close()
        conn.close()
        
        logger.info(f"User '{username}' created by {session['username']}")
        
        raise web.HTTPFound(f'/admin/users?message=User "{username}" created successfully')
        
    except web.HTTPFound:
        raise
    except Exception as e:
        logger.error(f"Error creating user: {e}")
        raise web.HTTPFound(f'/admin/users/new?error=Failed to create user')


@require_admin
async def handle_edit_user_page(request):
    """GET /admin/users/edit/{id} - edit user form"""
    session = request['session']
    user_id = request.match_info.get('id')
    error = request.query.get('error', '')
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        cursor.execute("SELECT * FROM admin_users WHERE id = %s", (user_id,))
        user = cursor.fetchone()
        
        cursor.close()
        conn.close()
        
        if not user:
            raise web.HTTPFound('/admin/users?error=User not found')
        
        html = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <title>LuminisBot Admin - Edit User</title>
            <style>{ADMIN_CSS}</style>
        </head>
        <body>
            <div class="container">
                {render_nav(session, 'users')}
                
                <div class="card" style="max-width:500px">
                    <h2>✏️ Edit User: {user['username']}</h2>
                    {'<p class="error">' + html_escape(error) + '</p>' if error else ''}
                    <form method="POST" action="/admin/users/edit/{user_id}">
                        <div class="form-group">
                            <label>Username</label>
                            <input type="text" value="{user['username']}" disabled style="opacity:0.5">
                        </div>
                        <div class="form-group">
                            <label>New Password (leave empty to keep current)</label>
                            <input type="password" name="password" minlength="8">
                        </div>
                        <div class="form-group">
                            <label>Role</label>
                            <select name="role">
                                <option value="user" {'selected' if user['role'] == 'user' else ''}>User (read-only)</option>
                                <option value="admin" {'selected' if user['role'] == 'admin' else ''}>Admin (full access)</option>
                            </select>
                        </div>
                        <div class="form-group">
                            <label><input type="checkbox" name="must_change" {'checked' if user['must_change_password'] else ''}> Require password change on next login</label>
                        </div>
                        <div class="form-group">
                            <label><input type="checkbox" name="is_event_manager" {'checked' if user.get('is_event_manager') else ''}> Event Manager (can manage raid signups)</label>
                        </div>
                        <div class="actions">
                            <button type="submit" class="btn btn-primary">Save Changes</button>
                            <a href="/admin/users" class="btn btn-secondary">Cancel</a>
                        </div>
                    </form>
                </div>
            </div>
        </body>
        </html>
        """
        return web.Response(text=html, content_type='text/html')
        
    except web.HTTPFound:
        raise
    except Exception as e:
        logger.error(f"Error loading user: {e}")
        raise web.HTTPFound('/admin/users?error=Failed to load user')


@require_admin
async def handle_edit_user(request):
    """POST /admin/users/edit/{id} - update user"""
    session = request['session']
    user_id = request.match_info.get('id')
    
    try:
        data = await request.post()
        password = data.get('password', '')
        role = data.get('role', 'user')
        must_change = 'must_change' in data
        is_event_manager = 'is_event_manager' in data
        
        if role not in ('user', 'admin'):
            role = 'user'
        
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        cursor.execute("SELECT username FROM admin_users WHERE id = %s", (user_id,))
        user = cursor.fetchone()
        
        if not user:
            cursor.close()
            conn.close()
            raise web.HTTPFound('/admin/users?error=User not found')
        
        # Update user
        if password:
            if len(password) < 8:
                cursor.close()
                conn.close()
                raise web.HTTPFound(f'/admin/users/edit/{user_id}?error=Password must be at least 8 characters')
            
            password_hash = hash_password(password)
            cursor.execute("""
                UPDATE admin_users 
                SET password_hash = %s, role = %s, must_change_password = %s, is_event_manager = %s, updated_at = NOW()
                WHERE id = %s
            """, (password_hash, role, must_change, is_event_manager, user_id))
        else:
            cursor.execute("""
                UPDATE admin_users 
                SET role = %s, must_change_password = %s, is_event_manager = %s, updated_at = NOW()
                WHERE id = %s
            """, (role, must_change, is_event_manager, user_id))
        
        conn.commit()
        cursor.close()
        conn.close()
        
        logger.info(f"User '{user['username']}' updated by {session['username']}")
        
        raise web.HTTPFound(f'/admin/users?message=User "{user["username"]}" updated')
        
    except web.HTTPFound:
        raise
    except Exception as e:
        logger.error(f"Error updating user: {e}")
        raise web.HTTPFound(f'/admin/users/edit/{user_id}?error=Failed to update user')


@require_admin
async def handle_delete_user(request):
    """POST /admin/users/delete - delete user"""
    session = request['session']
    
    try:
        data = await request.post()
        user_id = data.get('user_id')
        
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        cursor.execute("SELECT username FROM admin_users WHERE id = %s", (user_id,))
        user = cursor.fetchone()
        
        if not user:
            cursor.close()
            conn.close()
            raise web.HTTPFound('/admin/users?error=User not found')
        
        # Can't delete yourself
        if user['username'] == session['username']:
            cursor.close()
            conn.close()
            raise web.HTTPFound('/admin/users?error=Cannot delete your own account')
        
        # Check if this is the last admin
        cursor.execute("SELECT COUNT(*) as count FROM admin_users WHERE role = 'admin'")
        admin_count = cursor.fetchone()['count']
        
        cursor.execute("SELECT role FROM admin_users WHERE id = %s", (user_id,))
        user_role = cursor.fetchone()['role']
        
        if user_role == 'admin' and admin_count <= 1:
            cursor.close()
            conn.close()
            raise web.HTTPFound('/admin/users?error=Cannot delete the last admin user')
        
        cursor.execute("DELETE FROM admin_users WHERE id = %s", (user_id,))
        conn.commit()
        cursor.close()
        conn.close()
        
        logger.info(f"User '{user['username']}' deleted by {session['username']}")
        
        raise web.HTTPFound(f'/admin/users?message=User "{user["username"]}" deleted')
        
    except web.HTTPFound:
        raise
    except Exception as e:
        logger.error(f"Error deleting user: {e}")
        raise web.HTTPFound('/admin/users?error=Failed to delete user')


# ============================================================================
# EVENT MANAGER - Drag & Drop Signup Management
# ============================================================================

# WoW class colors for the web UI
WEB_CLASS_COLORS = {
    'Death Knight': '#C41E3A',
    'Demon Hunter': '#A330C9',
    'Druid': '#FF7C0A',
    'Evoker': '#33937F',
    'Hunter': '#AAD372',
    'Mage': '#3FC7EB',
    'Monk': '#00FF98',
    'Paladin': '#F48CBA',
    'Priest': '#FFFFFF',
    'Rogue': '#FFF468',
    'Shaman': '#0070DD',
    'Warlock': '#8788EE',
    'Warrior': '#C69B6D',
}

WEB_CLASS_ORDER = [
    'Death Knight', 'Demon Hunter', 'Druid', 'Evoker', 'Hunter', 'Mage',
    'Monk', 'Paladin', 'Priest', 'Rogue', 'Shaman', 'Warlock', 'Warrior',
]

WEB_ROLE_EMOJIS = {'tank': '🛡️', 'healer': '💚', 'dps': '⚔️'}


@require_event_manager
async def handle_event_manage_page(request):
    """GET /admin/events/{event_id}/manage - event manager drag & drop page"""
    import json
    session = request['session']
    event_id = request.match_info.get('event_id')
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Get event details
        cursor.execute("""
            SELECT id, title, description, event_date, event_time, signups_closed
            FROM raid_events WHERE id = %s
        """, (event_id,))
        event = cursor.fetchone()
        
        if not event:
            cursor.close()
            conn.close()
            return web.Response(text="Event not found", status=404)
        
        # Get all signups with discord info
        cursor.execute("""
            SELECT 
                rs.id, rs.discord_id, rs.character_name, rs.realm_slug,
                rs.character_class, rs.role, rs.spec, rs.status,
                wc.discord_display_name, wc.discord_username
            FROM raid_signups rs
            LEFT JOIN wow_connections wc ON rs.discord_id = wc.discord_id
            WHERE rs.event_id = %s
            ORDER BY rs.character_class, rs.character_name
        """, (event_id,))
        signups = [dict(s) for s in cursor.fetchall()]
        
        # Get reservations
        cursor.execute("""
            SELECT 
                rr.discord_id, rr.added_at,
                wc.discord_display_name, wc.discord_username
            FROM raid_reservations rr
            LEFT JOIN wow_connections wc ON rr.discord_id = wc.discord_id
            WHERE rr.event_id = %s
            ORDER BY rr.added_at
        """, (event_id,))
        reservations = [dict(r) for r in cursor.fetchall()]
        
        cursor.close()
        conn.close()
        
        # Fetch missing discord names from bot
        discord_ids_to_fetch = set()
        for s in signups:
            if not s.get('discord_display_name') and not s.get('discord_username'):
                discord_ids_to_fetch.add(s['discord_id'])
        for r in reservations:
            if not r.get('discord_display_name') and not r.get('discord_username'):
                discord_ids_to_fetch.add(r['discord_id'])
        
        if discord_bot and discord_ids_to_fetch:
            for did in discord_ids_to_fetch:
                try:
                    user = discord_bot.get_user(int(did))
                    if not user:
                        user = await asyncio.wait_for(discord_bot.fetch_user(int(did)), timeout=2.0)
                    if user:
                        for s in signups:
                            if s['discord_id'] == did:
                                s['discord_display_name'] = user.display_name
                                s['discord_username'] = user.name
                        for r in reservations:
                            if r['discord_id'] == did:
                                r['discord_display_name'] = user.display_name
                                r['discord_username'] = user.name
                except Exception:
                    pass
        
        # Build JSON data for JavaScript
        signups_json = json.dumps([{
            'id': s['id'],
            'discord_id': s['discord_id'],
            'character_name': s['character_name'],
            'realm_slug': s['realm_slug'],
            'character_class': s['character_class'] or 'Unknown',
            'role': s['role'] or 'dps',
            'spec': s.get('spec') or '',
            'status': s['status'] or 'signed',
            'discord_display_name': s.get('discord_display_name') or s.get('discord_username') or s['discord_id'],
        } for s in signups])
        
        reservations_json = json.dumps([{
            'discord_id': r['discord_id'],
            'discord_display_name': r.get('discord_display_name') or r.get('discord_username') or r['discord_id'],
        } for r in reservations])
        
        event_date = event['event_date'].strftime('%Y-%m-%d') if event['event_date'] else ''
        event_time = event['event_time'].strftime('%H:%M') if event['event_time'] else ''

        event_description = html_escape(event.get('description') or '')

        from raid_system import DEFAULT_TIMEZONE, MAX_EVENT_DESCRIPTION_LENGTH
        class_colors_json = json.dumps(WEB_CLASS_COLORS)
        class_order_json = json.dumps(WEB_CLASS_ORDER)
        
        html = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <title>LuminisBot - Manage Event: {event['title']}</title>
            <style>
                {ADMIN_CSS}
                
                .event-header {{
                    display: flex;
                    justify-content: space-between;
                    align-items: center;
                    flex-wrap: wrap;
                    gap: 15px;
                    margin-bottom: 25px;
                }}
                .event-header h1 {{ margin: 0; }}
                .event-meta {{ color: rgba(255,255,255,0.7); font-size: 16px; }}

                /* Schedule editor */
                .schedule-editor {{
                    display: flex;
                    align-items: center;
                    flex-wrap: wrap;
                    gap: 10px;
                    margin-top: 10px;
                }}
                .schedule-editor input[type="date"],
                .schedule-editor input[type="time"] {{
                    width: auto;
                    padding: 8px 12px;
                    margin-bottom: 0;
                    font-size: 15px;
                    border: 2px solid rgba(255,255,255,0.2);
                    border-radius: 8px;
                    background: rgba(255,255,255,0.1);
                    color: #fff;
                    color-scheme: dark;
                }}
                .schedule-editor.has-changes input[type="date"],
                .schedule-editor.has-changes input[type="time"] {{
                    border-color: #f97316;
                }}
                .schedule-hint {{
                    color: rgba(255,255,255,0.45);
                    font-size: 12px;
                    margin-top: 6px;
                }}
                .schedule-status {{ font-size: 13px; }}

                /* Description editor */
                .description-editor {{ margin-top: 14px; max-width: 600px; }}
                .description-editor textarea {{
                    width: 100%;
                    min-height: 70px;
                    padding: 8px 12px;
                    margin-bottom: 6px;
                    font-size: 14px;
                    font-family: inherit;
                    border: 2px solid rgba(255,255,255,0.2);
                    border-radius: 8px;
                    background: rgba(255,255,255,0.1);
                    color: #fff;
                    resize: vertical;
                    box-sizing: border-box;
                }}
                .description-editor.has-changes textarea {{ border-color: #f97316; }}
                .description-actions {{
                    display: flex;
                    align-items: center;
                    flex-wrap: wrap;
                    gap: 10px;
                }}
                .description-count {{ color: rgba(255,255,255,0.45); font-size: 12px; }}

                .save-bar {{
                    position: sticky;
                    top: 0;
                    z-index: 100;
                    background: rgba(26, 26, 46, 0.95);
                    backdrop-filter: blur(10px);
                    padding: 15px 20px;
                    border-radius: 12px;
                    margin-bottom: 20px;
                    display: flex;
                    justify-content: space-between;
                    align-items: center;
                    border: 2px solid transparent;
                    transition: border-color 0.3s;
                }}
                .save-bar.has-changes {{
                    border-color: #f97316;
                }}
                .save-bar .change-indicator {{
                    color: rgba(255,255,255,0.5);
                    font-size: 14px;
                }}
                .save-bar.has-changes .change-indicator {{
                    color: #f97316;
                    font-weight: 600;
                }}
                
                /* Main roster zone */
                .roster-zone {{
                    background: rgba(255,255,255,0.05);
                    border: 2px dashed rgba(88,101,242,0.3);
                    border-radius: 16px;
                    padding: 20px;
                    margin-bottom: 25px;
                    min-height: 100px;
                    transition: border-color 0.2s, background 0.2s;
                }}
                .roster-zone.drag-over {{
                    border-color: #5865F2;
                    background: rgba(88,101,242,0.1);
                }}
                .roster-zone-title {{
                    font-size: 20px;
                    font-weight: 700;
                    margin-bottom: 5px;
                }}
                .roster-stats {{
                    color: rgba(255,255,255,0.7);
                    font-size: 14px;
                    margin-bottom: 15px;
                }}
                
                /* Class grid inside roster */
                .class-grid {{
                    display: flex;
                    flex-wrap: wrap;
                    gap: 12px;
                }}
                .class-group {{
                    background: rgba(0,0,0,0.2);
                    border-radius: 10px;
                    padding: 10px;
                    min-height: 50px;
                    flex: 1 1 calc(33.333% - 8px);
                    min-width: 0;
                    max-width: calc(33.333% - 8px);
                }}
                .class-group-header {{
                    font-size: 13px;
                    font-weight: 700;
                    margin-bottom: 8px;
                    display: flex;
                    align-items: center;
                    gap: 6px;
                }}
                
                /* Status columns below roster */
                .status-columns {{
                    display: grid;
                    grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
                    gap: 15px;
                    margin-bottom: 25px;
                }}
                .status-column {{
                    background: rgba(255,255,255,0.05);
                    border: 2px dashed rgba(255,255,255,0.15);
                    border-radius: 12px;
                    padding: 15px;
                    min-height: 80px;
                    transition: border-color 0.2s, background 0.2s;
                }}
                .status-column.drag-over {{
                    border-color: #5865F2;
                    background: rgba(88,101,242,0.1);
                }}
                .status-column-header {{
                    font-size: 16px;
                    font-weight: 700;
                    margin-bottom: 10px;
                    display: flex;
                    align-items: center;
                    gap: 8px;
                }}
                .status-count {{
                    font-size: 13px;
                    color: rgba(255,255,255,0.5);
                    font-weight: 400;
                }}
                
                /* Player cards */
                .player-card {{
                    background: rgba(255,255,255,0.08);
                    border-radius: 8px;
                    padding: 8px 12px;
                    margin-bottom: 6px;
                    cursor: grab;
                    display: flex;
                    align-items: center;
                    gap: 8px;
                    font-size: 14px;
                    transition: transform 0.15s, box-shadow 0.15s, opacity 0.15s;
                    user-select: none;
                    border-left: 3px solid transparent;
                }}
                .player-card:hover {{
                    background: rgba(255,255,255,0.12);
                    transform: translateY(-1px);
                    box-shadow: 0 4px 12px rgba(0,0,0,0.3);
                }}
                .player-card.dragging {{
                    opacity: 0.4;
                    transform: scale(0.95);
                }}
                .player-card .char-name {{
                    font-weight: 600;
                }}
                .player-card .char-spec {{
                    font-size: 12px;
                    color: rgba(255,255,255,0.5);
                }}
                .player-card .char-role {{
                    font-size: 12px;
                }}
                .player-card .discord-name {{
                    font-size: 11px;
                    color: rgba(255,255,255,0.4);
                    margin-left: auto;
                }}
                
                /* Reserve section (read-only) */
                .reserve-section {{
                    background: rgba(255,255,255,0.03);
                    border-radius: 12px;
                    padding: 15px;
                    margin-bottom: 25px;
                }}
                .reserve-section h3 {{
                    margin: 0 0 10px 0;
                    font-size: 16px;
                    color: rgba(255,255,255,0.7);
                }}
                .reserve-list {{
                    display: flex;
                    flex-wrap: wrap;
                    gap: 8px;
                }}
                .reserve-badge {{
                    background: rgba(255,255,255,0.1);
                    padding: 6px 14px;
                    border-radius: 20px;
                    font-size: 13px;
                }}
                
                .empty-placeholder {{
                    color: rgba(255,255,255,0.3);
                    font-style: italic;
                    font-size: 13px;
                    padding: 10px;
                    text-align: center;
                }}
            </style>
        </head>
        <body>
            <div class="container">
                {render_nav(session, 'events')}
                
                <div class="event-header">
                    <div>
                        <h1>✏️ Manage Event</h1>
                        <div class="event-meta">
                            <strong>{event['title']}</strong>
                        </div>
                        <div class="schedule-editor" id="scheduleEditor">
                            <span>📅</span>
                            <input type="date" id="eventDate" value="{event_date}" oninput="updateScheduleState()">
                            <span>🕐</span>
                            <input type="time" id="eventTime" value="{event_time}" oninput="updateScheduleState()">
                            <button class="btn btn-primary btn-sm" id="scheduleBtn" onclick="saveSchedule()" disabled style="opacity:0.5">💾 Update Time</button>
                            <button class="btn btn-secondary btn-sm" id="scheduleResetBtn" onclick="resetSchedule()" style="display:none">↩️ Reset</button>
                            <span class="schedule-status" id="scheduleStatus"></span>
                        </div>
                        <div class="schedule-hint">Times are in {DEFAULT_TIMEZONE}. Saving updates the Discord message (date &amp; countdown) and shifts any reminders and the signup deadline by the same amount.</div>
                        <div class="description-editor" id="descriptionEditor">
                            <textarea id="eventDescription" maxlength="{MAX_EVENT_DESCRIPTION_LENGTH}" placeholder="Description (optional), e.g. Starting at Lair, then Vexie and Cauldron" oninput="updateDescriptionState()">{event_description}</textarea>
                            <div class="description-actions">
                                <button class="btn btn-primary btn-sm" id="descriptionBtn" onclick="saveDescription()" disabled style="opacity:0.5">💾 Update Description</button>
                                <button class="btn btn-secondary btn-sm" id="descriptionResetBtn" onclick="resetDescription()" style="display:none">↩️ Reset</button>
                                <span class="description-count" id="descriptionCount"></span>
                                <span class="schedule-status" id="descriptionStatus"></span>
                            </div>
                        </div>
                    </div>
                    <a href="/admin/events" class="btn btn-secondary">← Back to Events</a>
                </div>
                
                <div class="save-bar" id="saveBar">
                    <span class="change-indicator" id="changeIndicator">No unsaved changes</span>
                    <div style="display:flex;gap:10px;align-items:center">
                        <button class="btn btn-secondary" id="resetBtn" onclick="resetChanges()" style="display:none">↩️ Reset</button>
                        <button class="btn btn-primary" id="saveBtn" onclick="saveChanges()" disabled style="opacity:0.5">💾 Save Changes</button>
                    </div>
                </div>
                
                <!-- Main Roster Drop Zone -->
                <div class="roster-zone" id="roster-signed"
                     ondragover="handleDragOver(event)" ondragleave="handleDragLeave(event)" ondrop="handleDrop(event, 'signed')">
                    <div class="roster-zone-title">✅ Main Roster <span class="status-count" id="count-signed">(0)</span></div>
                    <div class="roster-stats" id="rosterStats"></div>
                    <div class="class-grid" id="classGrid">
                        <!-- Class groups populated by JS -->
                    </div>
                </div>
                
                <!-- Status Columns -->
                <div class="status-columns">
                    <div class="status-column" id="column-late"
                         ondragover="handleDragOver(event)" ondragleave="handleDragLeave(event)" ondrop="handleDrop(event, 'late')">
                        <div class="status-column-header">🕐 Late <span class="status-count" id="count-late">(0)</span></div>
                        <div class="player-list" id="list-late"></div>
                    </div>
                    <div class="status-column" id="column-tentative"
                         ondragover="handleDragOver(event)" ondragleave="handleDragLeave(event)" ondrop="handleDrop(event, 'tentative')">
                        <div class="status-column-header">⚖️ Tentative <span class="status-count" id="count-tentative">(0)</span></div>
                        <div class="player-list" id="list-tentative"></div>
                    </div>
                    <div class="status-column" id="column-benched"
                         ondragover="handleDragOver(event)" ondragleave="handleDragLeave(event)" ondrop="handleDrop(event, 'benched')">
                        <div class="status-column-header">🪑 Benched <span class="status-count" id="count-benched">(0)</span></div>
                        <div class="player-list" id="list-benched"></div>
                    </div>
                    <div class="status-column" id="column-absent"
                         ondragover="handleDragOver(event)" ondragleave="handleDragLeave(event)" ondrop="handleDrop(event, 'absent')">
                        <div class="status-column-header">❌ Absence <span class="status-count" id="count-absent">(0)</span></div>
                        <div class="player-list" id="list-absent"></div>
                    </div>
                </div>
                
                <!-- Reservations (read-only) -->
                <div class="reserve-section" id="reserveSection" style="display:none">
                    <h3>🤓 Reserve (interested, no character selected)</h3>
                    <div class="reserve-list" id="reserveList"></div>
                </div>
            </div>
            
            <script>
                const CLASS_COLORS = {class_colors_json};
                const CLASS_ORDER = {class_order_json};
                const ROLE_EMOJIS = {{'tank': '🛡️', 'healer': '💚', 'dps': '⚔️'}};
                const EVENT_ID = {event_id};
                
                let signups = {signups_json};
                const reservations = {reservations_json};
                
                // Track original state for reset
                const originalSignups = JSON.parse(JSON.stringify(signups));
                let hasChanges = false;
                
                // ---- Schedule editing ----

                let originalDate = document.getElementById('eventDate').value;
                let originalTime = document.getElementById('eventTime').value;
                let scheduleChanged = false;

                function updateScheduleState() {{
                    const dateInput = document.getElementById('eventDate');
                    const timeInput = document.getElementById('eventTime');
                    const editor = document.getElementById('scheduleEditor');
                    const btn = document.getElementById('scheduleBtn');
                    const resetBtn = document.getElementById('scheduleResetBtn');

                    scheduleChanged = (dateInput.value !== originalDate || timeInput.value !== originalTime);
                    const valid = dateInput.value !== '' && timeInput.value !== '';

                    if (scheduleChanged) {{
                        editor.classList.add('has-changes');
                        resetBtn.style.display = 'inline-block';
                    }} else {{
                        editor.classList.remove('has-changes');
                        resetBtn.style.display = 'none';
                        document.getElementById('scheduleStatus').textContent = '';
                    }}

                    btn.disabled = !(scheduleChanged && valid);
                    btn.style.opacity = btn.disabled ? '0.5' : '1';
                }}

                function resetSchedule() {{
                    document.getElementById('eventDate').value = originalDate;
                    document.getElementById('eventTime').value = originalTime;
                    updateScheduleState();
                }}

                async function saveSchedule() {{
                    const dateInput = document.getElementById('eventDate');
                    const timeInput = document.getElementById('eventTime');
                    const btn = document.getElementById('scheduleBtn');
                    const status = document.getElementById('scheduleStatus');

                    if (!scheduleChanged || !dateInput.value || !timeInput.value) return;

                    btn.disabled = true;
                    btn.style.opacity = '0.5';
                    status.style.color = 'rgba(255,255,255,0.6)';
                    status.textContent = '⏳ Saving...';

                    try {{
                        const resp = await fetch('/admin/api/events/' + EVENT_ID + '/schedule', {{
                            method: 'POST',
                            headers: {{ 'Content-Type': 'application/json' }},
                            body: JSON.stringify({{ event_date: dateInput.value, event_time: timeInput.value }})
                        }});
                        const result = await resp.json();

                        if (result.success) {{
                            originalDate = dateInput.value;
                            originalTime = timeInput.value;
                            updateScheduleState();
                            status.style.color = '#22c55e';
                            status.textContent = '✅ ' + (result.message || 'Time updated');
                            setTimeout(() => {{ if (!scheduleChanged) status.textContent = ''; }}, 5000);
                        }} else {{
                            status.style.color = '#ef4444';
                            status.textContent = '❌ ' + (result.error || 'Unknown error');
                            updateScheduleState();
                        }}
                    }} catch (err) {{
                        status.style.color = '#ef4444';
                        status.textContent = '❌ Network error: ' + err.message;
                        updateScheduleState();
                    }}
                }}

                // ---- Description editing ----

                const MAX_DESCRIPTION_LENGTH = {MAX_EVENT_DESCRIPTION_LENGTH};
                let originalDescription = document.getElementById('eventDescription').value;
                let descriptionChanged = false;

                function updateDescriptionState() {{
                    const input = document.getElementById('eventDescription');
                    const editor = document.getElementById('descriptionEditor');
                    const btn = document.getElementById('descriptionBtn');
                    const resetBtn = document.getElementById('descriptionResetBtn');

                    descriptionChanged = input.value !== originalDescription;
                    document.getElementById('descriptionCount').textContent = input.value.length + ' / ' + MAX_DESCRIPTION_LENGTH;

                    if (descriptionChanged) {{
                        editor.classList.add('has-changes');
                        resetBtn.style.display = 'inline-block';
                    }} else {{
                        editor.classList.remove('has-changes');
                        resetBtn.style.display = 'none';
                    }}

                    btn.disabled = !descriptionChanged;
                    btn.style.opacity = btn.disabled ? '0.5' : '1';
                }}

                function resetDescription() {{
                    document.getElementById('eventDescription').value = originalDescription;
                    document.getElementById('descriptionStatus').textContent = '';
                    updateDescriptionState();
                }}

                async function saveDescription() {{
                    const input = document.getElementById('eventDescription');
                    const btn = document.getElementById('descriptionBtn');
                    const status = document.getElementById('descriptionStatus');

                    if (!descriptionChanged) return;

                    btn.disabled = true;
                    btn.style.opacity = '0.5';
                    status.style.color = 'rgba(255,255,255,0.6)';
                    status.textContent = '⏳ Saving...';

                    try {{
                        const resp = await fetch('/admin/api/events/' + EVENT_ID + '/description', {{
                            method: 'POST',
                            headers: {{ 'Content-Type': 'application/json' }},
                            body: JSON.stringify({{ description: input.value }})
                        }});
                        const result = await resp.json();

                        if (result.success) {{
                            input.value = result.description;
                            originalDescription = result.description;
                            updateDescriptionState();
                            status.style.color = '#22c55e';
                            status.textContent = '✅ Description updated';
                            setTimeout(() => {{ if (!descriptionChanged) status.textContent = ''; }}, 5000);
                        }} else {{
                            status.style.color = '#ef4444';
                            status.textContent = '❌ ' + (result.error || 'Unknown error');
                            updateDescriptionState();
                        }}
                    }} catch (err) {{
                        status.style.color = '#ef4444';
                        status.textContent = '❌ Network error: ' + err.message;
                        updateDescriptionState();
                    }}
                }}

                updateDescriptionState();

                // ---- Rendering ----

                function renderAll() {{
                    renderRoster();
                    renderStatusColumn('late');
                    renderStatusColumn('tentative');
                    renderStatusColumn('benched');
                    renderStatusColumn('absent');
                    renderReservations();
                    updateCounts();
                    updateChangeState();
                }}
                
                function createPlayerCard(signup) {{
                    const color = CLASS_COLORS[signup.character_class] || '#888';
                    const roleEmoji = ROLE_EMOJIS[signup.role] || '⚔️';
                    const specText = signup.spec ? signup.spec : '';
                    
                    const card = document.createElement('div');
                    card.className = 'player-card';
                    card.draggable = true;
                    card.dataset.signupId = signup.id;
                    card.style.borderLeftColor = color;
                    
                    card.innerHTML = `
                        <span class="char-role">${{roleEmoji}}</span>
                        <span class="char-name" style="color:${{color}}">${{signup.character_name}}</span>
                        ${{specText ? '<span class="char-spec">' + specText + '</span>' : ''}}
                        <span class="discord-name">${{signup.discord_display_name}}</span>
                    `;
                    
                    card.addEventListener('dragstart', (e) => {{
                        e.dataTransfer.setData('text/plain', signup.id.toString());
                        e.dataTransfer.effectAllowed = 'move';
                        card.classList.add('dragging');
                    }});
                    card.addEventListener('dragend', () => {{
                        card.classList.remove('dragging');
                        // Clean up all drag-over states
                        document.querySelectorAll('.drag-over').forEach(el => el.classList.remove('drag-over'));
                    }});
                    
                    return card;
                }}
                
                function renderRoster() {{
                    const grid = document.getElementById('classGrid');
                    grid.innerHTML = '';
                    
                    const signed = signups.filter(s => s.status === 'signed');
                    
                    // Group by class
                    const groups = {{}};
                    for (const s of signed) {{
                        if (!groups[s.character_class]) groups[s.character_class] = [];
                        groups[s.character_class].push(s);
                    }}
                    
                    // Render in class order
                    for (const className of CLASS_ORDER) {{
                        const members = groups[className];
                        if (!members || members.length === 0) continue;
                        
                        const color = CLASS_COLORS[className] || '#888';
                        const group = document.createElement('div');
                        group.className = 'class-group';
                        
                        // Short display name for class header
                        const shortName = className.replace('Death Knight', 'DK').replace('Demon Hunter', 'DH');
                        group.innerHTML = '<div class="class-group-header"><span style="color:' + color + '">' + shortName + '</span> <span class="status-count">(' + members.length + ')</span></div>';
                        
                        for (const m of members) {{
                            group.appendChild(createPlayerCard(m));
                        }}
                        
                        grid.appendChild(group);
                    }}
                    
                    if (signed.length === 0) {{
                        grid.innerHTML = '<div class="empty-placeholder">Drag players here to add to main roster</div>';
                    }}
                    
                    // Update stats line
                    let tanks = 0, healers = 0, melee = 0, ranged = 0;
                    for (const s of signed) {{
                        if (s.role === 'tank') tanks++;
                        else if (s.role === 'healer') healers++;
                        else {{
                            // We'll approximate melee/ranged based on known specs
                            const meleeSpecs = {{
                                'Death Knight': ['Frost', 'Unholy'],
                                'Demon Hunter': ['Havoc'],
                                'Druid': ['Feral'],
                                'Evoker': ['Augmentation'],
                                'Hunter': ['Survival'],
                                'Monk': ['Windwalker'],
                                'Paladin': ['Retribution'],
                                'Rogue': ['Assassination', 'Outlaw', 'Subtlety'],
                                'Shaman': ['Enhancement'],
                                'Warrior': ['Arms', 'Fury'],
                            }};
                            const isMelee = meleeSpecs[s.character_class] && meleeSpecs[s.character_class].includes(s.spec);
                            if (isMelee) melee++;
                            else ranged++;
                        }}
                    }}
                    document.getElementById('rosterStats').textContent = 
                        `🛡️ ${{tanks}} Tanks | ⚔️ ${{melee}} Melee | 🏹 ${{ranged}} Ranged | 💚 ${{healers}} Healers`;
                }}
                
                function renderStatusColumn(status) {{
                    const list = document.getElementById('list-' + status);
                    list.innerHTML = '';
                    
                    const filtered = signups.filter(s => s.status === status);
                    if (filtered.length === 0) {{
                        list.innerHTML = '<div class="empty-placeholder">Drag players here</div>';
                        return;
                    }}
                    
                    for (const s of filtered) {{
                        list.appendChild(createPlayerCard(s));
                    }}
                }}
                
                function renderReservations() {{
                    const section = document.getElementById('reserveSection');
                    const list = document.getElementById('reserveList');
                    
                    if (reservations.length === 0) {{
                        section.style.display = 'none';
                        return;
                    }}
                    
                    section.style.display = 'block';
                    list.innerHTML = '';
                    for (const r of reservations) {{
                        const badge = document.createElement('span');
                        badge.className = 'reserve-badge';
                        badge.textContent = r.discord_display_name;
                        list.appendChild(badge);
                    }}
                }}
                
                function updateCounts() {{
                    const statuses = ['signed', 'late', 'tentative', 'benched', 'absent'];
                    for (const s of statuses) {{
                        const count = signups.filter(su => su.status === s).length;
                        document.getElementById('count-' + s).textContent = '(' + count + ')';
                    }}
                }}
                
                function updateChangeState() {{
                    hasChanges = false;
                    for (const s of signups) {{
                        const orig = originalSignups.find(o => o.id === s.id);
                        if (orig && orig.status !== s.status) {{
                            hasChanges = true;
                            break;
                        }}
                    }}
                    
                    const bar = document.getElementById('saveBar');
                    const indicator = document.getElementById('changeIndicator');
                    const saveBtn = document.getElementById('saveBtn');
                    const resetBtn = document.getElementById('resetBtn');
                    
                    if (hasChanges) {{
                        bar.classList.add('has-changes');
                        const changeCount = signups.filter(s => {{
                            const orig = originalSignups.find(o => o.id === s.id);
                            return orig && orig.status !== s.status;
                        }}).length;
                        indicator.textContent = `⚠️ ${{changeCount}} unsaved change${{changeCount > 1 ? 's' : ''}}`;
                        saveBtn.disabled = false;
                        saveBtn.style.opacity = '1';
                        resetBtn.style.display = 'inline-block';
                    }} else {{
                        bar.classList.remove('has-changes');
                        indicator.textContent = 'No unsaved changes';
                        saveBtn.disabled = true;
                        saveBtn.style.opacity = '0.5';
                        resetBtn.style.display = 'none';
                    }}
                }}
                
                // ---- Drag & Drop ----
                
                function handleDragOver(e) {{
                    e.preventDefault();
                    e.dataTransfer.dropEffect = 'move';
                    const zone = e.currentTarget;
                    zone.classList.add('drag-over');
                }}
                
                function handleDragLeave(e) {{
                    // Only remove if we're actually leaving the zone
                    const zone = e.currentTarget;
                    const rect = zone.getBoundingClientRect();
                    const x = e.clientX, y = e.clientY;
                    if (x < rect.left || x > rect.right || y < rect.top || y > rect.bottom) {{
                        zone.classList.remove('drag-over');
                    }}
                }}
                
                function handleDrop(e, newStatus) {{
                    e.preventDefault();
                    const zone = e.currentTarget;
                    zone.classList.remove('drag-over');
                    
                    const signupId = parseInt(e.dataTransfer.getData('text/plain'));
                    if (!signupId) return;
                    
                    const signup = signups.find(s => s.id === signupId);
                    if (!signup || signup.status === newStatus) return;
                    
                    signup.status = newStatus;
                    renderAll();
                }}
                
                // ---- Save / Reset ----
                
                function resetChanges() {{
                    for (const s of signups) {{
                        const orig = originalSignups.find(o => o.id === s.id);
                        if (orig) s.status = orig.status;
                    }}
                    renderAll();
                }}
                
                async function saveChanges() {{
                    if (!hasChanges) return;
                    
                    const saveBtn = document.getElementById('saveBtn');
                    saveBtn.disabled = true;
                    saveBtn.textContent = '⏳ Saving...';
                    
                    // Build list of changed signups only
                    const changes = [];
                    for (const s of signups) {{
                        const orig = originalSignups.find(o => o.id === s.id);
                        if (orig && orig.status !== s.status) {{
                            changes.push({{ signup_id: s.id, status: s.status }});
                        }}
                    }}
                    
                    try {{
                        const resp = await fetch('/admin/api/events/' + EVENT_ID + '/manage', {{
                            method: 'POST',
                            headers: {{ 'Content-Type': 'application/json' }},
                            body: JSON.stringify({{ changes: changes }})
                        }});
                        
                        const result = await resp.json();
                        
                        if (result.success) {{
                            // Update original state to match current
                            for (const s of signups) {{
                                const orig = originalSignups.find(o => o.id === s.id);
                                if (orig) orig.status = s.status;
                            }}
                            renderAll();
                            
                            saveBtn.textContent = '✅ Saved!';
                            setTimeout(() => {{ saveBtn.textContent = '💾 Save Changes'; }}, 2000);
                        }} else {{
                            alert('Error saving: ' + (result.error || 'Unknown error'));
                            saveBtn.textContent = '💾 Save Changes';
                            saveBtn.disabled = false;
                        }}
                    }} catch (err) {{
                        alert('Network error: ' + err.message);
                        saveBtn.textContent = '💾 Save Changes';
                        saveBtn.disabled = false;
                    }}
                }}
                
                // Warn before leaving with unsaved changes
                window.addEventListener('beforeunload', (e) => {{
                    if (hasChanges || scheduleChanged) {{
                        e.preventDefault();
                        e.returnValue = '';
                    }}
                }});
                
                // Initial render
                renderAll();
            </script>
        </body>
        </html>
        """
        return web.Response(text=html, content_type='text/html')
        
    except Exception as e:
        logger.error(f"Error loading event manage page: {e}")
        import traceback
        traceback.print_exc()
        return web.Response(text=f"Error: {e}", status=500)


@require_event_manager
async def handle_event_manage_save(request):
    """POST /admin/api/events/{event_id}/manage - save signup status changes"""
    import json
    session = request['session']
    event_id = request.match_info.get('event_id')
    
    try:
        data = await request.json()
        changes = data.get('changes', [])
        
        if not changes:
            return web.json_response({'success': True, 'message': 'No changes to save'})
        
        # Validate statuses
        valid_statuses = {'signed', 'late', 'tentative', 'benched', 'absent'}
        for change in changes:
            if change.get('status') not in valid_statuses:
                return web.json_response({'success': False, 'error': f"Invalid status: {change.get('status')}"}, status=400)
            if not isinstance(change.get('signup_id'), int):
                return web.json_response({'success': False, 'error': 'Invalid signup_id'}, status=400)
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Verify event exists
        cursor.execute("SELECT id FROM raid_events WHERE id = %s", (event_id,))
        if not cursor.fetchone():
            cursor.close()
            conn.close()
            return web.json_response({'success': False, 'error': 'Event not found'}, status=404)
        
        # Apply changes
        for change in changes:
            cursor.execute("""
                UPDATE raid_signups 
                SET status = %s 
                WHERE id = %s AND event_id = %s
            """, (change['status'], change['signup_id'], event_id))
        
        conn.commit()
        cursor.close()
        conn.close()
        
        logger.info(f"[EVENT MANAGER] {session['username']} updated {len(changes)} signups for event {event_id}")
        
        # Refresh Discord embed
        if discord_bot:
            from raid_system import refresh_event_embed
            asyncio.create_task(refresh_event_embed(discord_bot, int(event_id)))
        
        return web.json_response({'success': True, 'message': f'Updated {len(changes)} signups'})
        
    except json.JSONDecodeError:
        return web.json_response({'success': False, 'error': 'Invalid JSON'}, status=400)
    except Exception as e:
        logger.error(f"Error saving event changes: {e}")
        import traceback
        traceback.print_exc()
        return web.json_response({'success': False, 'error': str(e)}, status=500)


@require_event_manager
async def handle_event_schedule_save(request):
    """POST /admin/api/events/{event_id}/schedule - change the date/time of a raid event"""
    import json
    from zoneinfo import ZoneInfo
    from raid_system import DEFAULT_TIMEZONE

    session = request['session']
    event_id = request.match_info.get('event_id')

    try:
        data = await request.json()
        date_str = (data.get('event_date') or '').strip()
        time_str = (data.get('event_time') or '').strip()

        try:
            new_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            return web.json_response({'success': False, 'error': 'Invalid date (expected YYYY-MM-DD)'}, status=400)

        try:
            # <input type="time"> sends HH:MM, but can send HH:MM:SS in some browsers
            time_fmt = '%H:%M:%S' if time_str.count(':') == 2 else '%H:%M'
            new_time = datetime.strptime(time_str, time_fmt).time()
        except ValueError:
            return web.json_response({'success': False, 'error': 'Invalid time (expected HH:MM)'}, status=400)

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute("""
            SELECT id, title, event_date, event_time, signup_deadline
            FROM raid_events WHERE id = %s
        """, (event_id,))
        event = cursor.fetchone()

        if not event:
            cursor.close()
            conn.close()
            return web.json_response({'success': False, 'error': 'Event not found'}, status=404)

        if event['event_date'] == new_date and event['event_time'] == new_time:
            cursor.close()
            conn.close()
            return web.json_response({'success': True, 'message': 'No change'})

        # How far the event moved - reminders and the signup deadline follow along
        tz = ZoneInfo(DEFAULT_TIMEZONE)
        old_dt = datetime.combine(event['event_date'], event['event_time'], tzinfo=tz)
        new_dt = datetime.combine(new_date, new_time, tzinfo=tz)
        delta = new_dt - old_dt

        cursor.execute("""
            UPDATE raid_events
            SET event_date = %s, event_time = %s
            WHERE id = %s
        """, (new_date, new_time, event_id))

        # Shift pending reminders so they still fire the same amount of time before the raid
        cursor.execute("""
            UPDATE raid_reminders
            SET reminder_time = reminder_time + %s
            WHERE event_id = %s AND sent = FALSE
        """, (delta, event_id))
        reminders_shifted = cursor.rowcount

        # Keep the signup deadline at the same offset from the event start
        if event.get('signup_deadline'):
            cursor.execute("""
                UPDATE raid_events
                SET signup_deadline = signup_deadline + %s
                WHERE id = %s
            """, (delta, event_id))

        conn.commit()
        cursor.close()
        conn.close()

        logger.info(
            f"[EVENT MANAGER] {session['username']} rescheduled event {event_id} "
            f"from {old_dt.strftime('%Y-%m-%d %H:%M')} to {new_dt.strftime('%Y-%m-%d %H:%M')} "
            f"({reminders_shifted} reminders shifted)"
        )

        # Refresh Discord embed (updates both the date field and the relative countdown)
        if discord_bot:
            from raid_system import refresh_event_embed
            asyncio.create_task(refresh_event_embed(discord_bot, int(event_id)))

        return web.json_response({
            'success': True,
            'message': f"Moved to {new_dt.strftime('%Y-%m-%d %H:%M')}",
            'event_date': new_date.strftime('%Y-%m-%d'),
            'event_time': new_time.strftime('%H:%M'),
            'reminders_shifted': reminders_shifted,
        })

    except json.JSONDecodeError:
        return web.json_response({'success': False, 'error': 'Invalid JSON'}, status=400)
    except Exception as e:
        logger.error(f"Error rescheduling event: {e}")
        import traceback
        traceback.print_exc()
        return web.json_response({'success': False, 'error': str(e)}, status=500)


@require_event_manager
async def handle_event_description_save(request):
    """POST /admin/api/events/{event_id}/description - change the description of a raid event"""
    import json
    from raid_system import MAX_EVENT_DESCRIPTION_LENGTH

    session = request['session']
    event_id = request.match_info.get('event_id')

    try:
        data = await request.json()
        description = (data.get('description') or '').replace('\r\n', '\n').strip()

        if len(description) > MAX_EVENT_DESCRIPTION_LENGTH:
            return web.json_response(
                {'success': False, 'error': f'Description too long (max {MAX_EVENT_DESCRIPTION_LENGTH} characters)'},
                status=400
            )

        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("""
            UPDATE raid_events
            SET description = %s
            WHERE id = %s
        """, (description or None, event_id))
        updated = cursor.rowcount

        conn.commit()
        cursor.close()
        conn.close()

        if not updated:
            return web.json_response({'success': False, 'error': 'Event not found'}, status=404)

        logger.info(f"[EVENT MANAGER] {session['username']} updated description of event {event_id}")

        if discord_bot:
            from raid_system import refresh_event_embed
            asyncio.create_task(refresh_event_embed(discord_bot, int(event_id)))

        return web.json_response({'success': True, 'description': description})

    except json.JSONDecodeError:
        return web.json_response({'success': False, 'error': 'Invalid JSON'}, status=400)
    except Exception as e:
        logger.error(f"Error updating event description: {e}")
        import traceback
        traceback.print_exc()
        return web.json_response({'success': False, 'error': str(e)}, status=500)


# Legacy redirect for old /characters URL
async def handle_characters_redirect(request):
    """Redirect old /characters URL to new /admin/characters"""
    raise web.HTTPFound('/admin/characters')


async def handle_admin_redirect(request):
    """Redirect /admin to /admin/login"""
    raise web.HTTPFound('/admin/login')


def create_app(bot=None):
    """Create and configure the web application"""
    global discord_bot
    discord_bot = bot
    
    # Create app with security and CORS middleware (security first!). The path normaliser only acts
    # on URLs that match no route: '/raids/' -> '/raids' (308, keeps the method and query string).
    app = web.Application(middlewares=[security_middleware,
                                       web.normalize_path_middleware(append_slash=False, remove_slash=True),
                                       cors_middleware])
    
    # OAuth routes
    app.router.add_get('/authorize', handle_authorize)
    app.router.add_get('/callback', handle_callback)
    app.router.add_get('/health', handle_health)
    app.router.add_get('/unlink', handle_unlink)
    
    # Admin panel routes
    wcl_viewer.register_routes(app, get_session)
    app.router.add_get('/admin', handle_admin_redirect)
    app.router.add_get('/admin/login', handle_admin_login_page)
    app.router.add_post('/admin/login', handle_admin_login)
    app.router.add_get('/admin/logout', handle_admin_logout)
    app.router.add_get('/admin/change-password', handle_change_password_page)
    app.router.add_post('/admin/change-password', handle_change_password)
    app.router.add_get('/admin/characters', handle_characters_page)
    app.router.add_get('/admin/discord-users', handle_discord_users_page)
    app.router.add_get('/admin/discord-users/{discord_id}', handle_discord_user_detail)
    app.router.add_post('/admin/api/refresh-discord-info/{discord_id}', handle_refresh_discord_info)
    app.router.add_get('/admin/api/character-details/{character_id}', handle_character_details_api)
    app.router.add_get('/admin/api/character-simc/{character_id}', handle_character_simc_api)
    app.router.add_get('/admin/api/user-raid-stats/{discord_id}', handle_user_raid_stats_api)
    app.router.add_get('/admin/events', handle_events_page)
    app.router.add_get('/admin/events/{event_id}/manage', handle_event_manage_page)
    app.router.add_post('/admin/api/events/{event_id}/manage', handle_event_manage_save)
    app.router.add_post('/admin/api/events/{event_id}/schedule', handle_event_schedule_save)
    app.router.add_post('/admin/api/events/{event_id}/description', handle_event_description_save)
    app.router.add_get('/admin/users', handle_users_page)
    app.router.add_get('/admin/users/new', handle_new_user_page)
    app.router.add_post('/admin/users/new', handle_new_user)
    app.router.add_get('/admin/users/edit/{id}', handle_edit_user_page)
    app.router.add_post('/admin/users/edit/{id}', handle_edit_user)
    app.router.add_post('/admin/users/delete', handle_delete_user)
    
    # Mythic+ admin pages (routes live in the mythicplus package)
    from mythicplus.web import register_routes as register_mplus_routes
    register_mplus_routes(app)

    # Raid analysis pages (routes live in the raidanalysis package)
    from raidanalysis.web import register_routes as register_raid_routes
    register_raid_routes(app)

    # Auction house browser (routes live in the auctionhouse package)
    from auctionhouse.web import register_routes as register_ah_routes
    register_ah_routes(app)

    # Legacy redirect (old /characters URL)
    app.router.add_get('/characters', handle_characters_redirect)
    
    # API routes (v1)
    app.router.add_get('/api/v1/events', handle_get_events)
    app.router.add_get('/api/v1/events/{event_id}', handle_get_single_event)
    app.router.add_post('/api/v1/events/{event_id}/signup', handle_update_signup)
    app.router.add_post('/api/v1/keys/generate', handle_generate_api_key)
    
    return app


async def start_oauth_server(bot=None, port=8000):
    """Start the OAuth web server"""
    # Ensure default admin user exists
    ensure_default_admin_exists()
    
    app = create_app(bot)
    runner = web.AppRunner(app)
    await runner.setup()
    
    site = web.TCPSite(runner, '0.0.0.0', port)
    await site.start()
    
    logger.info(f"OAuth server started on port {port}")
    logger.info(f"Authorize endpoint: http://0.0.0.0:{port}/authorize")
    logger.info(f"Callback endpoint: http://0.0.0.0:{port}/callback")
    
    return runner


if __name__ == '__main__':
    """Run server standalone for testing"""
    ensure_default_admin_exists()
    web.run_app(create_app(), host='0.0.0.0', port=8000)
