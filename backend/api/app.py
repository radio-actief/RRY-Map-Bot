"""
REST API for RRY-Map-Bot Web Map
Provides API endpoints for the frontend web map to access Belgian node data.
"""

import functools
import gzip
import json
import sys
import os
import re
import threading
import time
from collections import OrderedDict
from typing import Optional
from urllib.parse import urlparse
from flask import Flask, jsonify, request, send_from_directory, session, redirect, Response, make_response
from flask_cors import CORS
from flask_session import Session
import secrets

# Add parent directory to path for imports
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../..'))

from backend.database import (
    get_connection,
    init_database,
    dict_from_row
)
from backend.datetime_utils import normalize_node_timestamps
from backend.stats_history import build_stats_history
import backend.claims as claims
import backend.seo as seo
from config.config import SITE_TOOLS as config_site_tools, SITE_TOOL_SECRETS as config_site_tool_secrets
from config.config import LANG_COOKIE_DOMAIN, DATABASE_PATH, DEVICE_HUB_ORIGINS as config_hub_origins
from config.site_tools import (
    OWN_PAGES, host_page, old_path_target, own_page_origins, own_page_tools, page_links, shown_tools,
    tool_origins,
)
from backend.auth import (
    get_authorization_url,
    exchange_code_for_token,
    get_user_info,
    is_authenticated,
    get_current_user,
    user_from_session,
    login_required,
    generate_state,
    is_guild_member,
    verify_guild_membership_bot,
    DISCORD_SERVER_INVITE_URL
)
from backend.discord_queries import (
    update_ownership,
    verify_ownership,
    remove_ownership,
    get_node_by_key,
    _active_frequency_sql_params,
)
from backend.discord_notifications import (
    notify_node_claimed,
    notify_node_unclaimed
)

# Get project root directory (parent of backend directory)
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '../..'))

# Built configurator app (Vite output, produced by `npm run build`)
CONFIGURATOR_DIST = os.path.join(PROJECT_ROOT, 'dist', 'configurator')

# Built map, stats and region map pages (Vite output of web/site, produced by `npm run build`):
# the pages in dist/site, their files in dist/site/assets under names that carry a content hash
SITE_DIST = os.path.join(PROJECT_ROOT, 'dist', 'site')

# Static files are served by serve_static() below, from an allowlist only
app = Flask(__name__, static_folder=None)

# Public files: the pages, their favicons, these asset folders, and the
# .json/.geojson datasets directly inside data/ (never the database or logs)
STATIC_ROOT_FILES = {
    'index.html', 'stats.html', 'region-map.html',
    'favicon.ico', 'favicon.png', 'favicon-16.png', 'favicon-32.png', 'favicon-48.png',
}
STATIC_DIRS = ('css/', 'img/', 'lib/', 'src/')
DATA_SUFFIXES = ('.json', '.geojson')

def _secret_key(data_dir: str, env: str = 'FLASK_SECRET_KEY', filename: str = '.flask_secret_key') -> str:
    """The key that signs session cookies: FLASK_SECRET_KEY, or one made once and kept in the data
    directory, so a restart or deploy doesn't sign everyone out. (Also the partner subjects' key,
    from PARTNER_SUBJECT_SECRET or its own file.)"""
    key = os.getenv(env)
    if key:
        return key
    path = os.path.join(data_dir, filename)
    try:
        with open(path, encoding='utf-8') as f:
            kept = f.read().strip()
        if len(kept) >= 64:
            return kept
    except OSError:
        pass
    key = secrets.token_hex(32)
    try:
        os.makedirs(data_dir, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(key)
        os.chmod(path, 0o600)
    except OSError as e:
        print(f"Warning: could not keep the session key in {data_dir} ({e}); sign-ins end at restart")
    return key


# Configure session: key and session files in the data directory, which outlives deploys.
_DATA_DIR = os.path.dirname(os.path.abspath(os.getenv('DATABASE_PATH', 'data/belgian_nodes.db')))
app.config['SECRET_KEY'] = _secret_key(_DATA_DIR)
app.config['SESSION_FILE_DIR'] = os.path.join(_DATA_DIR, 'sessions')
import backend.tool_grants as tool_grants  # noqa: E402
tool_grants.GRANTS_DIR = os.path.join(_DATA_DIR, 'tool-grants')
import backend.account_sessions as account_sessions  # noqa: E402
account_sessions.INDEX_DIR = os.path.join(_DATA_DIR, 'session-index')
import backend.partners as partners  # noqa: E402
app.config['SESSION_TYPE'] = 'filesystem'
# Its own name, on this host only: the site's other tools sign in through the map instead
# (/auth/authorize), so no other address ever gets this cookie.
app.config['SESSION_COOKIE_NAME'] = 'bemesh_map_session'
app.config['SESSION_PERMANENT'] = False
app.config['SESSION_USE_SIGNER'] = True
app.config['SESSION_KEY_PREFIX'] = 'rry_map_bot:'
app.config['SESSION_COOKIE_SECURE'] = os.getenv('SESSION_COOKIE_SECURE', 'False').lower() == 'true'  # Set to True in production with HTTPS
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'


# Cookies stay on the map's own host: no Domain attribute, so no other address gets them.
app.config['SESSION_COOKIE_DOMAIN'] = None

# Initialize session
Session(app)

# Other sites may read the public API, never with the visitor's cookies: the map's own pages are
# on the same origin and need no CORS. Sign-in and claim endpoints are not shared at all.
CORS(app, resources={r"/api/v1/*": {"origins": "*"}}, supports_credentials=False, send_wildcard=True)


TOOL_SERVER_PATHS = ('/auth/token', '/auth/alive', '/auth/claimed', '/auth/node')


def _partner_subject_key():
    """The partner subjects' key (PARTNER_SUBJECT_SECRET, else made once in the data directory),
    read on first use."""
    if not partners.SUBJECT_KEY:
        partners.SUBJECT_KEY = _secret_key(_DATA_DIR, 'PARTNER_SUBJECT_SECRET', '.partner_subject_key')
    return partners.SUBJECT_KEY


OLD_PATH = re.compile(r'^/(stats|region-map|configurator)(/.*)?$')
OLD_PATH_KEYS = {path[1:]: key for key, path in OWN_PAGES.items() if key != 'map'}


@app.before_request
def _old_paths_to_their_address():
    """/stats, /region-map and /configurator (and anything under them) answer 301 to that page's own
    address, keeping what follows the old path and the query, once its tool list entry says
    "redirectOldPath": true (old_path_target). The configurator's built files under /configurator/
    keep answering here: its page loads them from there on every address."""
    if request.method not in ('GET', 'HEAD'):
        return None
    m = OLD_PATH.match(request.path)
    if not m:
        return None
    target = old_path_target(SITE_TOOLS, OLD_PATH_KEYS[m[1]])
    if not target:
        return None
    from urllib.parse import quote
    from werkzeug.security import safe_join
    rest = (m[2] or '/')[1:]
    if m[1] == 'configurator' and rest:
        built = safe_join(CONFIGURATOR_DIST, rest)
        if built and os.path.isfile(built):
            return None
    query = request.query_string.decode('latin-1')
    location = target + '/' + quote(rest, safe="/:@!$&'()*+,;=-._~") + (f'?{query}' if query else '')
    resp = redirect(location, code=301)
    # Don't let Werkzeug make it relative or change it: the browser gets exactly this address.
    resp.autocorrect_location_header = False
    return resp


@app.before_request
def _same_site_only():
    """Changes (claim, unclaim, logout) only from the map's own pages: the browser's Origin (or,
    failing that, Referer) must be this site, so another site can't act with the visitor's cookie.
    A proxy must keep the Host header and must not send Referrer-Policy: no-referrer (browsers then
    send Origin: null), see DEPLOYMENT.md."""
    if request.method in ('GET', 'HEAD', 'OPTIONS'):
        return None
    # The site's tools call these server to server with their secret, never with a cookie (they
    # refuse one), so there is no visitor's cookie to misuse.
    if request.path in TOOL_SERVER_PATHS:
        return None
    if _logout_from_its_tool():
        return None
    source = request.headers.get('Origin') or request.headers.get('Referer') or ''
    if urlparse(source).netloc != request.host:
        return jsonify({'error': 'cross_site_request'}), 403
    return None


def _logout_from_its_tool():
    """A log out a shown tool asked for on its own page, after its own question: POST /auth/logout
    whose Origin is that tool's own address and whose ?next= is that tool's listed address, exactly.
    The person then goes straight back to that tool. Any other site, a hidden tool, a tool on a path
    of this site (it passes as this site), or a way back to anywhere else stays refused."""
    if request.path != '/auth/logout':
        return False
    origin = request.headers.get('Origin')
    nxt = request.args.get('next')
    if not origin or not nxt:
        return False
    return any(tool['url'] == nxt and tool_origins([tool]) == [origin] for tool in shown_tools(SITE_TOOLS))


# Compression for every page, script, style and data answer the browser accepts it for (stdlib gzip,
# no extra dependency), and cache lifetimes for the configurator, the data files and the node list.
GZIP_MIN_BYTES = 1024
GZIP_TYPES = {
    'application/json', 'application/geo+json', 'application/javascript', 'text/javascript',
    'text/css', 'text/html', 'image/svg+xml', 'text/plain',
}
GZIP_CACHE_MAX_BYTES = 24 * 1024 * 1024
# (path, ETag) -> gzipped body, so a file or answer is compressed once per version
_gzip_cache: "OrderedDict[tuple, bytes]" = OrderedDict()
_gzip_cache_lock = threading.Lock()  # Flask serves requests on several threads


# A third-party script in lib/ whose name carries its version (apexcharts-3.45.1.min.js): a new
# version comes under a new name, so the old one may be kept for good.
_VERSIONED_LIB = re.compile(r'^/lib/[A-Za-z][\w.]*-\d+\.\d+\.\d+(?:\.min)?\.m?js$')


def _cache_policy(path: str) -> Optional[str]:
    """Cache-Control for the paths this layer looks after, or None to leave the response alone.

    Vite's hashed assets never change under the same name; the configurator page and the node
    list revalidate on every visit (ETag, so an unchanged one costs a 304); the data files are
    reused for an hour, then revalidated. (The map, stats and region map pages revalidate too:
    send_page() says so itself, as the map page also answers on other paths.)
    """
    if path.startswith(('/assets/', '/configurator/assets/', '/src/shared/fonts/', '/lib/css/fonts/')):
        return 'public, max-age=31536000, immutable'  # names carry their content hash
    if _VERSIONED_LIB.match(path):
        return 'public, max-age=31536000, immutable'  # the name carries the library's version
    if path in ('/configurator', '/configurator/', '/configurator/index.html'):
        return 'no-cache'
    if path.startswith('/img/'):
        return 'public, max-age=86400'  # icons and pictures: a changed one shows within a day
    if path.startswith('/data/'):
        return 'public, max-age=3600'
    if path in ('/api/v1/belgian-nodes', '/api/v1/node-changes', '/api/v1/stats-history', '/api/v1/sync-history'):
        return 'no-cache'
    return None


@app.after_request
def same_origin_opener(resp):
    """Every page: Cross-Origin-Opener-Policy same-origin, as the site's other tools send it: no
    window of another origin keeps a link to these pages. (In a frame, as the device hub is, it has
    no effect.)"""
    if resp.mimetype == 'text/html':
        resp.headers.setdefault('Cross-Origin-Opener-Policy', 'same-origin')
    return resp


# What a page may ask the browser for: the configurator talks to a radio over USB (Web Serial) and
# may ask for the visitor's location; nothing asks for the camera, the microphone or payments.
PERMISSIONS_POLICY = ', '.join((
    'camera=()', 'microphone=()', 'payment=()', 'serial=(self)', 'usb=(self)', 'geolocation=(self)',
))


@app.after_request
def page_privacy_headers(resp):
    """Every page: links to other sites carry only this site's origin (Referrer-Policy), and the
    browser features above (Permissions-Policy)."""
    if resp.mimetype == 'text/html':
        resp.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
        resp.headers.setdefault('Permissions-Policy', PERMISSIONS_POLICY)
    return resp


def csp_enabled():
    """CSP_ENABLED from the environment: on unless "false", "0", "off" or "no" (for local debugging only)."""
    return (os.getenv('CSP_ENABLED') or 'true').strip().lower() not in ('false', '0', 'off', 'no')


CSP_ENABLED = csp_enabled()

# What the pages load from elsewhere. Scripts: none, every script is a file of this site (the QR
# code and chart libraries are in lib/).
# Images: map tiles, and QR codes drawn as data: URLs.
# The map's coverage and profile tools fetch terrain (Mapterhorn) and forests and buildings
# (OpenFreeMap) while they compute, from the page and from their worker (a script of this site).
CSP_PLANNING_DATA = ('https://tiles.mapterhorn.com', 'https://tiles.openfreemap.org')
# The map page's base maps on MapLibre, which fetches styles, tiles, sprites and glyphs: OpenFreeMap
# (the default), VersaTiles, and the raster tiles of OpenStreetMap and Esri (the Leaflet map loads
# those two as images). Its worker is a script of this site, as the coverage tools' is.
CSP_MAP_TILES = (
    'https://tiles.openfreemap.org', 'https://tiles.versatiles.org',
    'https://tile.openstreetmap.org', 'https://server.arcgisonline.com',
)
CSP_IMAGES = (
    "'self'", 'data:', 'blob:',
    'https://tile.openstreetmap.org', 'https://*.tile.openstreetmap.org', 'https://server.arcgisonline.com',
)


def page_policy(form_to=(), links=None):
    """The Content-Security-Policy of the map's pages and the configurator. The shown tools on their
    own address may be asked for data (the popup's NodeBook lookup) and are where log out may return;
    `form_to` adds origins a page's form may lead to (the sign-out page of a hidden tool). Hidden tools
    are named nowhere else. A page on its own address (`links` from page_links, with "map") may also
    ask the map's address (who is signed in) and, when shown, frame its device hub."""
    tools = tool_origins(shown_tools(SITE_TOOLS))
    away = [links['map']] if links and links.get('map') else []
    directives = [
        ("default-src", ["'self'"]),
        ("script-src", ["'self'"]),
        ("style-src", ["'self'", "'unsafe-inline'"]),
        ("font-src", ["'self'"]),
        ("img-src", list(CSP_IMAGES)),
        ("connect-src", ["'self'", *dict.fromkeys([*tools, *away]), *dict.fromkeys([*CSP_PLANNING_DATA, *CSP_MAP_TILES])]),
        ("form-action", ["'self'", *dict.fromkeys([*tools, *form_to, *away])]),
        ("object-src", ["'none'"]),
        ("base-uri", ["'self'"]),
    ]
    if links and links.get('hub'):
        directives.append(("frame-src", ["'self'", links['map']]))
    return '; '.join(f"{name} {' '.join(sources)}" for name, sources in directives)


@app.after_request
def content_security_policy(resp):
    """Every HTML page gets page_policy(), unless it set its own (the device hub)."""
    if CSP_ENABLED and resp.mimetype == 'text/html' and 'Content-Security-Policy' not in resp.headers:
        resp.headers['Content-Security-Policy'] = page_policy(links=page_links(SITE_TOOLS, request.host))
    return resp


@app.after_request
def not_for_search_engines(resp):
    """The API, signing in, the account, invitations and the device hub: noindex, whatever they
    answer (robots.txt also asks every crawler to stay away from them)."""
    if request.path.startswith(seo.NOINDEX_PREFIXES):
        resp.headers['X-Robots-Tag'] = 'noindex'
    return resp


@app.after_request
def own_pages_ask_who(resp):
    """GET /auth/me from one of the map's own pages on its own address (stats, region map,
    configurator; hidden ones too): CORS with the visitor's cookie, for exactly that origin. Every
    other origin gets no CORS header, as before."""
    if request.path != '/auth/me':
        return resp
    origins = own_page_origins(SITE_TOOLS)
    if not origins:
        return resp
    resp.vary.add('Origin')
    origin = request.headers.get('Origin')
    if origin in origins:
        resp.headers['Access-Control-Allow-Origin'] = origin
        resp.headers['Access-Control-Allow-Credentials'] = 'true'
    return resp


@app.after_request
def compress_and_cache(resp):
    """gzip (when the browser accepts it) for every text answer of 1 KB or more, and Cache-Control
    for the paths of _cache_policy.

    An answer that may be cached gets an ETag of its body and answers a matching If-None-Match with
    304. A gzipped body carries the weak form of the same ETag, so either variant revalidates. An
    answer marked no-store is compressed but neither tagged nor kept.
    """
    policy = _cache_policy(request.path)
    if resp.status_code not in (200, 304):
        return resp
    if policy:
        resp.headers['Cache-Control'] = policy
    if resp.mimetype not in GZIP_TYPES:
        return resp
    resp.vary.add('Accept-Encoding')
    if resp.status_code != 200 or request.method not in ('GET', 'HEAD') or 'Content-Encoding' in resp.headers:
        return resp
    private = 'no-store' in (resp.headers.get('Cache-Control') or '')
    if not private and not resp.get_etag()[0]:
        resp.add_etag()
        resp.make_conditional(request)
        if resp.status_code == 304:
            return resp
    if request.accept_encodings['gzip'] <= 0:
        return resp
    etag = None if private else resp.get_etag()[0]
    key = (request.path, etag)
    body = None
    if etag:
        with _gzip_cache_lock:
            body = _gzip_cache.pop(key, None)
            if body is not None:
                _gzip_cache[key] = body  # back in as the most recently used
    if body is None:
        resp.direct_passthrough = False
        data = resp.get_data()
        if len(data) < GZIP_MIN_BYTES:
            return resp
        body = gzip.compress(data, 6)
        if etag and len(body) <= GZIP_CACHE_MAX_BYTES:
            with _gzip_cache_lock:
                _gzip_cache[key] = body
                while sum(len(v) for v in _gzip_cache.values()) > GZIP_CACHE_MAX_BYTES:
                    _gzip_cache.popitem(last=False)
    resp.direct_passthrough = False
    source = resp.response
    resp.set_data(body)
    if hasattr(source, 'close'):
        source.close()  # the file send_file opened
    resp.headers['Content-Encoding'] = 'gzip'
    resp.headers.pop('Accept-Ranges', None)
    if etag:
        resp.set_etag(etag, weak=True)
    return resp


# The stats page's data (change history, node changes, sync history) only changes when the database
# does (the sync every half hour, a claim): each answer is built once per database version and kept,
# per query. After a change, a kept answer under _STATS_DATA_STALE_S old still goes out at once while
# the new one is built in the background, so no visitor waits for the build after a sync.
_STATS_DATA_MAX = 16
_STATS_DATA_STALE_S = 3600
_stats_data_cache: "OrderedDict[tuple, tuple]" = OrderedDict()  # key -> (stamp, body, built at)
_stats_data_lock = threading.Lock()
_stats_data_building: set = set()  # keys being built in the background


def _db_stamp():
    """The database's version as the file system shows it: the modification times of the database
    and of its write-ahead log (0 when there is none). Any write changes one of them."""
    def mtime(path):
        try:
            return os.stat(path).st_mtime_ns
        except OSError:
            return 0
    return (mtime(DATABASE_PATH), mtime(DATABASE_PATH + '-wal'))


def _keep_json(key, stamp, build):
    """build() as JSON, kept under key for this database version. A failed build raises and keeps
    nothing."""
    body = json.dumps(build(), separators=(',', ':')).encode('utf-8')
    with _stats_data_lock:
        _stats_data_cache[key] = (stamp, body, time.monotonic())
        _stats_data_cache.move_to_end(key)
        while len(_stats_data_cache) > _STATS_DATA_MAX:
            _stats_data_cache.popitem(last=False)
    return body


def _in_background(work):
    threading.Thread(target=work, daemon=True).start()


def _rebuild_later(key, stamp, build):
    """Build key's answer for this database version in the background, once at a time per key."""
    with _stats_data_lock:
        if key in _stats_data_building:
            return
        _stats_data_building.add(key)

    def work():
        try:
            _keep_json(key, stamp, build)
        except Exception as e:  # the kept answer stays; the next visit tries again
            print(f"Error rebuilding {key[0]}: {e}")
        finally:
            with _stats_data_lock:
                _stats_data_building.discard(key)

    _in_background(work)


def _kept_json(build):
    """The JSON answer for this request: the kept one while the database is unchanged. After a
    change, a kept answer under _STATS_DATA_STALE_S old goes out as it is while build() makes the new
    one in the background; with none (or an older one) build() runs now. A failed build raises and
    keeps nothing. build() must not use the request: it may run after it."""
    key = (request.path, tuple(sorted(request.args.items(multi=True))))
    stamp = _db_stamp()
    with _stats_data_lock:
        hit = _stats_data_cache.get(key)
    if hit and hit[0] == stamp:
        body = hit[1]
    elif hit and time.monotonic() - hit[2] < _STATS_DATA_STALE_S:
        body = hit[1]
        _rebuild_later(key, stamp, build)
    else:
        body = _keep_json(key, stamp, build)
    return app.response_class(body, mimetype='application/json')


def get_all_belgian_nodes():
    """
    Get all active Belgian nodes from the database.
    Filters for is_active = TRUE only.
    
    Returns:
        List of node dictionaries in the format expected by the frontend.
    """
    conn = get_connection()
    cursor = conn.cursor()
    
    try:
        # Query all active nodes
        # The owner's "show my name" choice (on when they never changed it).
        cursor.execute("""
            SELECT b.*, ps.show_name AS owner_show_name
            FROM belgian_nodes b
            LEFT JOIN person_settings ps ON ps.discord_id = b.discord_owner_id
            WHERE b.is_active = 1
            ORDER BY b.adv_name
        """)
        
        rows = cursor.fetchall()
        nodes = []
        
        for row in rows:
            node_dict = dict_from_row(row)
            
            # Skip nodes without valid coordinates (they can't be displayed on the map)
            if node_dict.get('adv_lat') is None or node_dict.get('adv_lon') is None:
                continue
            
            # Format node data to match frontend expectations
            # The frontend expects specific field names and formats
            formatted_node = {
                'public_key': node_dict.get('public_key', ''),
                'type': node_dict.get('type'),
                'adv_name': node_dict.get('adv_name'),
                'adv_lat': node_dict.get('adv_lat'),
                'adv_lon': node_dict.get('adv_lon'),
                'last_advert': node_dict.get('last_advert'),
                'inserted_date': node_dict.get('inserted_date'),
                'updated_date': node_dict.get('updated_date'),
                'params': node_dict.get('params', {}),  # Already deserialized by dict_from_row
                'link': node_dict.get('link'),
                'source': node_dict.get('source'),
                'inserted_by': node_dict.get('inserted_by'),
                'updated_by': node_dict.get('updated_by'),
                # Additional fields added by our system
                'city': node_dict.get('city'),
                # Claimed or not, always; the owner's name only when they show it.
                'claimed': bool(node_dict.get('discord_owner_id')),
                'discord_owner_name': (node_dict.get('discord_owner_name')
                                       if node_dict.get('owner_show_name') != 0 else None),
                # Never the owner's Discord id: this list is public. Signed-in members get it for
                # the popup's message link from /api/v1/nodes/<key>/ownership.
            }
            
            # Add coords field for frontend compatibility (format: "lat, lon")
            formatted_node['coords'] = f"{node_dict['adv_lat']}, {node_dict['adv_lon']}"

            normalize_node_timestamps(formatted_node)
            nodes.append(formatted_node)
        
        return nodes
    finally:
        conn.close()


def _displayable_predicate(t: str = "b") -> str:
    """
    Active nodes with valid map coordinates. Used for the live map, header chips,
    and ``displayable_map_nodes`` counts.
    """
    return (
        f"({t}.is_active = 1 "
        f"AND {t}.adv_lat IS NOT NULL AND {t}.adv_lon IS NOT NULL)"
    )


def _chart_history_predicate(t: str = "b") -> str:
    """
    Nodes eligible for chart history replay: valid coordinates regardless of
    ``is_active``. Includes inactive (removed) nodes so add/remove/restore
    lifecycles stay visible; the running ledger still ends at the live map
    count when events are replayed completely.
    """
    return (
        f"({t}.adv_lat IS NOT NULL AND {t}.adv_lon IS NOT NULL)"
    )


def get_displayable_node_count():
    """Count of nodes that appear on the map (see _displayable_predicate)."""
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            f"SELECT COUNT(*) FROM belgian_nodes b WHERE {_displayable_predicate('b')}"
        )
        return cursor.fetchone()[0]
    finally:
        conn.close()


@app.route('/api/v1/belgian-nodes/count', methods=['GET'])
def get_belgian_nodes_count():
    """
    GET /api/v1/belgian-nodes/count

    Returns the count of nodes that are shown on the map (active with coordinates).
    Use this for the stats page "Current total" so it matches the map top bar.
    """
    try:
        count = get_displayable_node_count()
        return jsonify({"count": count}), 200
    except Exception as e:
        print(f"Error in get_belgian_nodes_count: {e}")
        return jsonify({"error": "Internal server error"}), 500


@app.route('/api/v1/belgian-nodes', methods=['GET'])
def get_belgian_nodes():
    """
    GET /api/v1/belgian-nodes
    
    Returns all active Belgian nodes as JSON array.
    
    Query Parameters:
        None
    
    Returns:
        JSON array of node objects
        
    Example Response:
        [
            {
                "public_key": "abc123...",
                "type": 1,
                "adv_name": "Node Name",
                "adv_lat": 50.8477,
                "adv_lon": 4.3572,
                "coords": "50.8477, 4.3572",
                "last_advert": "2025-01-01T12:00:00",
                "inserted_date": "2025-01-01T12:00:00",
                "updated_date": "2025-01-01T12:00:00",
                "params": {
                    "freq": 869.618,
                    "sf": 8,
                    "bw": 62.5,
                    "cr": 8
                },
                "link": "meshcore://...",
                "source": "app",
                "inserted_by": "hex_key",
                "updated_by": "hex_key",
                "city": "Brussels",
                "claimed": true,
                "discord_owner_name": "username"   # null when unclaimed or the owner hides it
            },
            ...
        ]
    """
    try:
        nodes = get_all_belgian_nodes()
        return jsonify(nodes), 200
    except Exception as e:
        print(f"Error in get_belgian_nodes endpoint: {e}")
        return jsonify({'error': 'Internal server error'}), 500


SOURCE_URL = 'https://github.com/radio-actief/RRY-Map-Bot'


@functools.lru_cache(maxsize=1)
def release_info() -> dict:
    """The release this site runs: package.json's version and its CHANGELOG.md section.

    Only what users may read: version, date, notes and the public repo's links; nothing about
    the server or how it was deployed.
    """
    with open(os.path.join(PROJECT_ROOT, 'package.json'), encoding='utf-8') as f:
        version = json.load(f)['version']
    info = {
        'version': version,
        'released': None,
        'intro': '',
        'changes': [],
        'notes_url': f'{SOURCE_URL}/blob/v{version}/CHANGELOG.md',
        'source_url': SOURCE_URL,
    }
    try:
        with open(os.path.join(PROJECT_ROOT, 'CHANGELOG.md'), encoding='utf-8') as f:
            changelog = f.read()
    except OSError:
        return info
    m = re.search(rf'^## {re.escape(version)} \(([^)]*)\)\n(.*?)(?=^## |\Z)', changelog, re.M | re.S)
    if not m:
        return info
    info['released'] = m.group(1)
    intro, group = [], None
    for line in m.group(2).splitlines():
        line = line.strip()
        if line.startswith('### '):
            group = {'group': line[4:], 'items': []}
            info['changes'].append(group)
        elif line.startswith('- ') and group is not None:
            group['items'].append(line[2:])
        elif line and group is None:
            intro.append(line)
    info['intro'] = ' '.join(intro)
    return info


@app.route('/api/v1/version', methods=['GET'])
def version_info():
    """GET /api/v1/version: the running release, for the ☰ menu's About box."""
    resp = jsonify(release_info())
    resp.headers['Cache-Control'] = 'public, max-age=300'
    return resp


@app.route('/api/v1/health', methods=['GET'])
def health_check():
    """
    GET /api/v1/health
    
    Health check endpoint to verify API is running.
    
    Returns:
        JSON object with status
    """
    return jsonify({
        'status': 'healthy',
        'service': 'RRY-Map-Bot API'
    }), 200


@app.route('/api/v1/health/sync', methods=['GET'])
def sync_health_check():
    """
    GET /api/v1/health/sync

    Age of the last sync run. 200 with ``status: "ok"``; 503 with
    ``status: "stale"`` when it is older than twice the sync interval, or
    ``status: "no_history"`` when no run has been logged yet.
    """
    from backend.sync_health import get_sync_health
    body, status = get_sync_health()
    return jsonify(body), status


# "Added" is based only on belgian_nodes.inserted_date (or created_at). Real sync_history/node_changes
# are used only for removed, restored, updated (to avoid double-counting when sync logged existing nodes as "added").


def _params_match_preset(params: Optional[dict], preset_name: str) -> bool:
    """Check if params dict matches the given preset name."""
    if not params or not preset_name or preset_name == 'all':
        return False
    if preset_name in ('Custom settings', 'Unknown'):
        return False
    from config.config import FREQUENCY_PRESETS
    preset = None
    for p in FREQUENCY_PRESETS:
        if p['name'] == preset_name:
            preset = p
            break
    if not preset:
        return False
    freq = params.get('freq')
    sf = params.get('sf')
    bw = params.get('bw')
    cr = params.get('cr')
    if freq is None or sf is None or bw is None or cr is None:
        return False
    return (abs(float(freq) - preset['freq']) < 0.001 and
            int(sf) == preset['sf'] and
            float(bw) == preset['bw'] and
            int(cr) == preset['cr'])


def _params_match_radio_partial(params: Optional[dict], custom: dict) -> bool:
    """True if node params match every field present in custom (subset of freq/sf/bw/cr)."""
    if not params or not custom:
        return False
    try:
        if "freq" in custom:
            pv = params.get("freq")
            if pv is None:
                return False
            if abs(float(pv) - float(custom["freq"])) >= 0.001:
                return False
        if "sf" in custom:
            pv = params.get("sf")
            if pv is None:
                return False
            if int(pv) != int(custom["sf"]):
                return False
        if "bw" in custom:
            pv = params.get("bw")
            if pv is None:
                return False
            if abs(float(pv) - float(custom["bw"])) >= 0.001:
                return False
        if "cr" in custom:
            pv = params.get("cr")
            if pv is None:
                return False
            if int(pv) != int(custom["cr"]):
                return False
        return True
    except (TypeError, ValueError):
        return False


def _params_from_event_data(
    old_data: Optional[dict],
    new_data: Optional[dict],
    change_type: Optional[str] = None,
) -> Optional[dict]:
    """Extract radio params from a node_changes event payload."""
    from backend.database import json_deserialize

    if change_type == "removed":
        data = old_data or new_data
    else:
        data = new_data or old_data
    if not isinstance(data, dict):
        return None
    params = data.get("params")
    if isinstance(params, str):
        params = json_deserialize(params) if params else None
    return params if isinstance(params, dict) else None


def _event_data_has_chart_coords(data: Optional[dict]) -> bool:
    """True when event JSON carries coordinates usable for chart playback."""
    if not isinstance(data, dict):
        return False
    lat, lon = data.get("adv_lat"), data.get("adv_lon")
    if lat is None or lon is None:
        return False
    try:
        float(lat)
        float(lon)
        return True
    except (TypeError, ValueError):
        return False


def _row_matches_frequency_filter(
    params: Optional[dict],
    frequency_preset: Optional[str],
    radio_custom: Optional[dict],
) -> bool:
    if radio_custom:
        return _params_match_radio_partial(params, radio_custom)
    # Unfiltered chart ("all"): include every row. ``_params_match_preset(..., '')`` is False
    # for all rows, which would make ``_get_sync_history_from_node_changes(None, None)`` empty.
    if not frequency_preset or str(frequency_preset).strip() in ('', 'all'):
        return True
    return _params_match_preset(params, frequency_preset)


def _parse_radio_custom_from_request():
    """
    Build a dict from optional query params freq, sf, bw, cr.
    At least one must be present and valid; invalid value for any present key → None.
    """
    out = {}
    raw_freq = request.args.get("freq")
    if raw_freq is not None and str(raw_freq).strip() != "":
        try:
            freq_f = float(raw_freq)
        except (TypeError, ValueError):
            return None
        if not (100 <= freq_f <= 1000):
            return None
        out["freq"] = freq_f
    raw_sf = request.args.get("sf")
    if raw_sf is not None and str(raw_sf).strip() != "":
        try:
            sf_i = int(raw_sf)
        except (TypeError, ValueError):
            return None
        if not (5 <= sf_i <= 13):
            return None
        out["sf"] = sf_i
    raw_bw = request.args.get("bw")
    if raw_bw is not None and str(raw_bw).strip() != "":
        try:
            bw_f = float(raw_bw)
        except (TypeError, ValueError):
            return None
        if not (30 <= bw_f <= 1000):
            return None
        out["bw"] = bw_f
    raw_cr = request.args.get("cr")
    if raw_cr is not None and str(raw_cr).strip() != "":
        try:
            cr_i = int(raw_cr)
        except (TypeError, ValueError):
            return None
        if not (4 <= cr_i <= 9):
            return None
        out["cr"] = cr_i
    return out if out else None


def _chart_day_expr(table_alias: str = "b") -> str:
    """
    Calendar day (YYYY-MM-DD) of a node's first-seen, used by the synthetic
    sync-history seed and timeline playback. After the reset every active row
    has an ``inserted_date``; ``created_at`` is the safety net for any future
    row inserted without one.
    """
    t = table_alias
    return (
        f"date(COALESCE(NULLIF(trim({t}.inserted_date), ''), {t}.created_at))"
    )


def get_synthetic_sync_rows(
    frequency_preset: Optional[str] = None,
    radio_custom: Optional[dict] = None,
):
    """
    One row per day with ``nodes_added`` = count of chart-history nodes
    (active or inactive, with coordinates) whose effective first-seen day is
    that day.

    The effective day is ``date(COALESCE(trim(inserted_date), created_at))``
    (see ``_chart_day_expr``). Replay of removals/restores on top lands the
    running ledger on ``displayable_map_nodes``.
    """
    preset_sql, preset_params = _active_frequency_sql_params(
        frequency_preset, radio_custom
    )
    day_sql = _chart_day_expr("b")
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT sub.eff_day AS d, COUNT(*) AS cnt
            FROM (
                SELECT """
            + day_sql
            + """ AS eff_day
                FROM belgian_nodes b
                WHERE """
            + _chart_history_predicate("b")
            + """
                  AND (1=1"""
            + preset_sql
            + """)
            ) AS sub
            WHERE sub.eff_day IS NOT NULL AND trim(sub.eff_day) != ''
            GROUP BY sub.eff_day
            """,
            preset_params,
        )
        rows = cursor.fetchall()
        return [
            {
                "sync_date": row["d"],
                "nodes_added": row["cnt"],
                "nodes_removed": 0,
                "nodes_restored": 0,
                "nodes_updated": 0,
            }
            for row in rows
        ]
    finally:
        conn.close()


def get_sync_history(
    limit: int = 500,
    frequency_preset: Optional[str] = None,
    radio_custom: Optional[dict] = None,
):
    """
    Sync history feeding the stats chart and timeline playback.

    Two sources are merged per day:

    - **First-seen seed**: ``get_synthetic_sync_rows`` returns ``nodes_added``
      per first-seen day for all nodes with coordinates (including inactive).
    - **Forward changes**: ``_get_sync_history_from_node_changes`` aggregates
      removed / restored / updated events from ``node_changes``.

    The chart sums these per day; when lifecycle events are complete the
    running total lands on ``displayable_map_nodes``.

    ``limit`` is accepted for API compatibility but ignored: the returned list
    covers every synthetic day plus every change-event day.
    """
    _ = limit  # Request param kept for API compatibility; merge is not row-capped.
    synthetic = get_synthetic_sync_rows(
        frequency_preset=frequency_preset, radio_custom=radio_custom
    )
    for r in synthetic:
        r["from_sync"] = False

    real_rows = _get_sync_history_from_node_changes(
        frequency_preset, radio_custom
    )
    for r in real_rows:
        r["from_sync"] = True

    combined = synthetic + real_rows
    combined.sort(key=lambda r: (r.get("sync_date") or ""))
    return combined


def _get_sync_history_from_node_changes(
    frequency_preset: Optional[str] = None,
    radio_custom: Optional[dict] = None,
):
    """
    Aggregate removed / restored / updated events per day from ``node_changes``.

    Includes events for inactive nodes and orphan rows (no ``belgian_nodes``
    row) when the event payload carries coordinates. Frequency filtering uses
    params from the event snapshot, not the node's current row.
    """
    from backend.database import json_deserialize
    conn = get_connection()
    cursor = conn.cursor()
    by_day = {}
    try:
        cursor.execute(
            """
            SELECT nc.sync_date, nc.change_type, nc.old_data, nc.new_data,
                   b.adv_lat AS node_lat, b.adv_lon AS node_lon
            FROM node_changes nc
            LEFT JOIN belgian_nodes b ON b.public_key = nc.public_key
            WHERE nc.change_type IN ('removed', 'restored')
            ORDER BY nc.sync_date ASC
            """
        )
        for row in cursor.fetchall():
            d = dict_from_row(row)
            sync_date = (d.get("sync_date") or "")[:10]
            if not sync_date:
                continue
            change_type = d.get("change_type")
            old_data = d.get("old_data")
            new_data = d.get("new_data")
            if isinstance(old_data, str):
                old_data = json_deserialize(old_data) if old_data else None
            if isinstance(new_data, str):
                new_data = json_deserialize(new_data) if new_data else None

            node_has_coords = (
                d.get("node_lat") is not None and d.get("node_lon") is not None
            )
            event_data = new_data if change_type == "restored" else (
                old_data if change_type == "removed" else (new_data or old_data)
            )
            if not node_has_coords and not _event_data_has_chart_coords(event_data):
                continue

            params = _params_from_event_data(old_data, new_data, change_type)
            if not _row_matches_frequency_filter(
                params, frequency_preset, radio_custom
            ):
                continue
            if sync_date not in by_day:
                by_day[sync_date] = {"nodes_added": 0, "nodes_removed": 0, "nodes_restored": 0, "nodes_updated": 0}
            if change_type == "removed":
                by_day[sync_date]["nodes_removed"] += 1
            elif change_type == "restored":
                by_day[sync_date]["nodes_restored"] += 1

        cursor.execute(
            """
            SELECT nc.sync_date, nc.old_data, nc.new_data
            FROM node_changes nc
            LEFT JOIN belgian_nodes b ON b.public_key = nc.public_key
            WHERE nc.change_type = 'added' AND b.public_key IS NULL
            ORDER BY nc.sync_date ASC
            """
        )
        for row in cursor.fetchall():
            d = dict_from_row(row)
            sync_date = (d.get("sync_date") or "")[:10]
            if not sync_date:
                continue
            old_data = d.get("old_data")
            new_data = d.get("new_data")
            event_data = new_data or old_data
            if not _event_data_has_chart_coords(event_data):
                continue
            params = _params_from_event_data(old_data, new_data, "added")
            if not _row_matches_frequency_filter(
                params, frequency_preset, radio_custom
            ):
                continue
            if sync_date not in by_day:
                by_day[sync_date] = {
                    "nodes_added": 0,
                    "nodes_removed": 0,
                    "nodes_restored": 0,
                    "nodes_updated": 0,
                }
            by_day[sync_date]["nodes_added"] += 1
    finally:
        conn.close()
    return [{"sync_date": d, "nodes_added": 0, **rest, "from_sync": True}
             for d, rest in sorted(by_day.items())]


def _node_change_row(public_key: str, change_type: str, sync_date: str, data: dict) -> Optional[dict]:
    """Build one node_changes output dict from public_key, change_type, sync_date and data (with adv_lat, adv_lon, etc.)."""
    if not data:
        return None
    lat = data.get('adv_lat')
    lon = data.get('adv_lon')
    if lat is None or lon is None:
        return None
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    node_type = data.get('type')
    if node_type is not None:
        try:
            node_type = int(node_type)
        except (TypeError, ValueError):
            node_type = 1
    else:
        node_type = 1
    return {
        'public_key': public_key,
        'change_type': change_type,
        'sync_date': sync_date,
        'lat': lat,
        'lon': lon,
        'adv_name': (data.get('adv_name') or (public_key or '')[:8] + '…'),
        'type': node_type,
    }


def get_synthetic_node_changes(
    frequency_preset: Optional[str] = None,
    radio_custom: Optional[dict] = None,
):
    """
    One synthetic "added" event per chart-history node (coords, active or
    inactive) for timeline playback. ``sync_date`` is the effective first-seen
    day (see ``_chart_day_expr``).

    Real ``node_changes`` rows of type ``added`` are not replayed (avoids
    double-counting). ``frequency_preset`` / ``radio_custom`` filter the result.
    """
    preset_sql, preset_params = _active_frequency_sql_params(
        frequency_preset, radio_custom
    )
    day_col = _chart_day_expr("b")
    base_sql = (
        """
            SELECT b.public_key, b.type, b.adv_name, b.adv_lat, b.adv_lon,
                   """
        + day_col
        + """ AS d
            FROM belgian_nodes b
            WHERE """
        + _chart_history_predicate("b")
        + """
        """
    )
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(base_sql + preset_sql, preset_params)
        out = []
        for row in cursor.fetchall():
            d = row["d"]
            if not d:
                continue
            data = {
                "adv_lat": row["adv_lat"],
                "adv_lon": row["adv_lon"],
                "adv_name": row["adv_name"],
                "type": row["type"],
            }
            r = _node_change_row(row["public_key"], "added", d, data)
            if r:
                out.append(r)
        return out
    finally:
        conn.close()


def _process_node_change_rows(
    rows,
    out: list,
    frequency_preset: Optional[str] = None,
    radio_custom: Optional[dict] = None,
) -> None:
    """Append playback rows built from ``node_changes`` query results."""
    from backend.database import json_deserialize

    for row in rows:
        d = dict_from_row(row)
        old_data = d.get("old_data")
        new_data = d.get("new_data")
        if isinstance(old_data, str):
            old_data = json_deserialize(old_data) if old_data else None
        if isinstance(new_data, str):
            new_data = json_deserialize(new_data) if new_data else None
        change_type = d.get("change_type")
        if frequency_preset or radio_custom:
            params = _params_from_event_data(old_data, new_data, change_type)
            if not _row_matches_frequency_filter(
                params, frequency_preset, radio_custom
            ):
                continue
        event_data = new_data if change_type == "restored" else (
            old_data if change_type == "removed" else (new_data or old_data)
        )
        r = _node_change_row(
            d.get("public_key"),
            change_type,
            d.get("sync_date"),
            event_data or {},
        )
        if r:
            out.append(r)


def get_node_changes_since(
    since_date: Optional[str] = None,
    limit: int = 5000,
    frequency_preset: Optional[str] = None,
    radio_custom: Optional[dict] = None,
):
    """
    Node changes playback: synthetic "added" uses the same effective day as the stats chart
    (see ``get_synthetic_node_changes``). Real node_changes
    used only for removed, updated, restored (so we don't double-count real "added").

    Removed and restored rows are always fetched in full so they are not crowded out
    by routine ``updated`` rows when ``limit`` is applied.
    """
    synthetic = get_synthetic_node_changes(
        frequency_preset=frequency_preset, radio_custom=radio_custom
    )
    out = []
    conn = get_connection()
    cursor = conn.cursor()
    try:
        if since_date:
            cursor.execute(
                """
                SELECT public_key, change_type, sync_date, old_data, new_data
                FROM node_changes
                WHERE sync_date >= ? AND change_type IN ('removed', 'restored')
                ORDER BY sync_date ASC
                """,
                (since_date,),
            )
        else:
            cursor.execute(
                """
                SELECT public_key, change_type, sync_date, old_data, new_data
                FROM node_changes
                WHERE change_type IN ('removed', 'restored')
                ORDER BY sync_date ASC
                """
            )
        _process_node_change_rows(
            cursor.fetchall(), out, frequency_preset, radio_custom
        )

        cursor.execute(
            """
            SELECT nc.public_key, nc.change_type, nc.sync_date, nc.old_data, nc.new_data
            FROM node_changes nc
            LEFT JOIN belgian_nodes b ON b.public_key = nc.public_key
            WHERE nc.change_type = 'added' AND b.public_key IS NULL
            ORDER BY nc.sync_date ASC
            """
        )
        _process_node_change_rows(
            cursor.fetchall(), out, frequency_preset, radio_custom
        )

        if since_date:
            cursor.execute(
                """
                SELECT public_key, change_type, sync_date, old_data, new_data
                FROM node_changes
                WHERE sync_date >= ? AND change_type = 'updated'
                ORDER BY sync_date DESC  -- the newest within the limit; sorted by date below
                LIMIT ?
                """,
                (since_date, limit),
            )
        else:
            cursor.execute(
                """
                SELECT public_key, change_type, sync_date, old_data, new_data
                FROM node_changes
                WHERE change_type = 'updated'
                ORDER BY sync_date DESC  -- the newest within the limit; sorted by date below
                LIMIT ?
                """,
                (limit,),
            )
        _process_node_change_rows(
            cursor.fetchall(), out, frequency_preset, radio_custom
        )
    finally:
        conn.close()

    combined = synthetic + out
    combined.sort(key=lambda x: (x.get("sync_date") or ""))
    return combined


def _node_changes_query():
    """get_node_changes_since's arguments from the query: since, limit (default 5000, at most
    20000), frequency_preset, or a custom radio (freq, sf, bw, cr), which overrides the preset."""
    limit = request.args.get('limit', type=int) or 5000
    radio_custom = _parse_radio_custom_from_request()
    preset = request.args.get('frequency_preset')
    if preset == 'all' or radio_custom:
        preset = None
    return {
        'since_date': request.args.get('since'),
        'limit': min(max(1, limit), 20000),
        'frequency_preset': preset,
        'radio_custom': radio_custom,
    }


@app.route('/api/v1/node-changes', methods=['GET'])
def node_changes():
    """
    GET /api/v1/node-changes

    Returns node-level change log for historical stats playback (lat, lon, name per change).
    Query: since=YYYY-MM-DD (optional), limit (default 5000), frequency_preset (optional),
        or custom radio: any of freq (MHz), sf, bw (kHz), cr — combine as needed; overrides preset.
    """
    try:
        query = _node_changes_query()
        return _kept_json(lambda: get_node_changes_since(**query)), 200
    except Exception as e:
        print(f"Error in node_changes endpoint: {e}")
        return jsonify({'error': 'Internal server error'}), 500


@app.route('/api/v1/stats-history', methods=['GET'])
def stats_history():
    """
    GET /api/v1/stats-history

    The stats page's history from the same change list as /api/v1/node-changes (same query), replayed
    once on the server: the nodes shown per day by type, the repeater growth per day and the playback
    map's steps (see backend/stats_history.py). Kept per database version like the other stats data.
    """
    try:
        query = _node_changes_query()
        return _kept_json(lambda: build_stats_history(get_node_changes_since(**query))), 200
    except Exception as e:
        print(f"Error in stats_history endpoint: {e}")
        return jsonify({'error': 'Internal server error'}), 500


@app.route('/api/v1/sync-history', methods=['GET'])
def sync_history():
    """
    GET /api/v1/sync-history

    Returns sync history for the historical stats view: each run's date and
    counts (nodes_added, nodes_removed, nodes_restored, nodes_updated).
    Optional query: limit (default 500), frequency_preset (optional),
        or any subset of freq, sf, bw, cr (same units; overrides preset).
    """
    try:
        limit = request.args.get('limit', type=int) or 500
        limit = min(max(1, limit), 2000)
        radio_custom = _parse_radio_custom_from_request()
        preset = request.args.get('frequency_preset')
        if preset == 'all':
            preset = None
        if radio_custom:
            preset = None
        return _kept_json(lambda: get_sync_history(
            limit=limit, frequency_preset=preset, radio_custom=radio_custom
        )), 200
    except Exception as e:
        print(f"Error in sync_history endpoint: {e}")
        return jsonify({'error': 'Internal server error'}), 500


@app.route('/api/v1/stats', methods=['GET'])
def get_stats():
    """
    GET /api/v1/stats
    
    Query params:
        frequency_preset: Optional. Filter all stats by frequency preset name
            (e.g. "EU/UK (Narrow)"). Use "all" or omit for unfiltered stats.
        freq, sf, bw, cr: Optional custom radio filters (MHz, SF, bandwidth kHz, CR).
            Provide any combination; nodes must match all given fields. Overrides frequency_preset.
    
    Returns:
        JSON object with statistics
    """
    from backend.discord_queries import get_statistics

    radio_custom = _parse_radio_custom_from_request()
    frequency_preset = request.args.get('frequency_preset')
    if frequency_preset == 'all':
        frequency_preset = None
    if radio_custom:
        frequency_preset = None

    try:
        stats = get_statistics(
            frequency_preset=frequency_preset, radio_custom=radio_custom
        )
        stats['displayable_map_nodes'] = get_displayable_node_count()
        return jsonify(stats), 200
    except Exception as e:
        print(f"Error in get_stats endpoint: {e}")
        return jsonify({'error': 'Internal server error'}), 500


@app.route('/api/v1/config', methods=['GET'])
def get_config():
    """
    GET /api/v1/config
    
    Returns configuration including frequency presets.
    Matches official API format exactly (https://api.meshcore.nz/api/v1/config).
    
    Returns:
        JSON object with config structure:
        {
            "config": {
                "suggested_radio_settings": {
                    "entries": [
                        {
                            "title": "Australia",
                            "description": "915.800MHz / SF10 / BW250 / CR5",
                            "frequency": "915.800",  # String format (matches official API)
                            "bandwidth": "250",       # String format
                            "spreading_factor": "10", # String format
                            "coding_rate": "5"        # String format
                        },
                        ...
                    ]
                }
            }
        }
        
    Note: Numeric values are returned as strings to match official API format.
    Frontend handles conversion automatically.
    """
    try:
        from config.config import FREQUENCY_PRESETS
        
        # Transform our preset format to upstream format (matches official API exactly)
        # Note: Official API returns strings for numeric values
        presets = [
            {
                "title": p["name"],
                "description": f"{p['freq']}MHz / SF{p['sf']} / BW{p['bw']} / CR{p['cr']}",
                "frequency": str(p["freq"]),  # String format to match official API
                "bandwidth": str(p["bw"]),     # String format to match official API
                "spreading_factor": str(p["sf"]),  # String format to match official API
                "coding_rate": str(p["cr"])     # String format to match official API
            }
            for p in FREQUENCY_PRESETS
        ]
        
        return jsonify({
            "config": {
                "suggested_radio_settings": {
                    "entries": presets
                }
            }
        }), 200
    except Exception as e:
        print(f"Error in get_config endpoint: {e}")
        return jsonify({'error': 'Internal server error'}), 500


def _date_to_unix(date_val) -> int:
    """Convert DB date (TEXT, ISO or similar) to Unix timestamp. Returns 0 if missing or invalid."""
    from backend.datetime_utils import parse_utc

    dt = parse_utc(date_val)
    return int(dt.timestamp()) if dt else 0


def _get_contacts_by_type(node_type: int, filename: str):
    """
    Returns active nodes of the given type (1=companion, 2=repeater, 3=room server, 4=sensor)
    in contacts list JSON format. Output "type" is the node's actual type; flags=0.
    """
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT public_key, type, adv_name, adv_lat, adv_lon, last_advert, updated_date
            FROM belgian_nodes
            WHERE is_active = 1 AND type = ?
            ORDER BY adv_name
        """, (node_type,))
        rows = cursor.fetchall()
        contacts = []
        for row in rows:
            r = dict_from_row(row)
            pk = (r.get("public_key") or "").strip()
            if pk.startswith("0x"):
                pk = pk[2:]
            pk = pk.lower()
            last_advert = _date_to_unix(r.get("last_advert"))
            last_modified = _date_to_unix(r.get("updated_date")) or last_advert
            # Output actual node type (1=companion, 2=repeater, 3=room server, 4=sensor) to match reference format
            contacts.append({
                "type": node_type,
                "name": r.get("adv_name") or "",
                "custom_name": None,
                "public_key": pk,
                "flags": 0,
                "latitude": str(r.get("adv_lat") or "0.0"),
                "longitude": str(r.get("adv_lon") or "0.0"),
                "last_advert": last_advert,
                "last_modified": last_modified,
                "out_path": ""
            })
        payload = {"contacts": contacts}
        from datetime import datetime
        # Short date-time for filename: YYYYMMDD-HHmm (e.g. 20260214-1530)
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        base = filename.rsplit(".", 1)[0] if "." in filename else filename
        ext = filename.rsplit(".", 1)[1] if "." in filename else "json"
        download_name = f"{base}-{stamp}.{ext}"
        resp = Response(
            json.dumps(payload, ensure_ascii=False),
            mimetype="application/json"
        )
        resp.headers["Content-Disposition"] = f'attachment; filename="{download_name}"'
        return resp
    except Exception as e:
        print(f"Error in contacts by type (type={node_type}): {e}")
        return jsonify({"error": "Internal server error"}), 500
    finally:
        conn.close()


@app.route('/api/v1/repeaters/contacts', methods=['GET'])
def get_repeaters_contacts():
    """GET /api/v1/repeaters/contacts — active repeaters (type=2) as contacts JSON."""
    return _get_contacts_by_type(2, "BEMesh-repeaters.json")


@app.route('/api/v1/companions/contacts', methods=['GET'])
def get_companions_contacts():
    """GET /api/v1/companions/contacts — active companions (type=1) as contacts JSON."""
    return _get_contacts_by_type(1, "BEMesh-companions.json")


@app.route('/api/v1/room-servers/contacts', methods=['GET'])
def get_room_servers_contacts():
    """GET /api/v1/room-servers/contacts — active room servers (type=3) as contacts JSON."""
    return _get_contacts_by_type(3, "BEMesh-room-servers.json")


@app.route('/api/v1/sensors/contacts', methods=['GET'])
def get_sensors_contacts():
    """GET /api/v1/sensors/contacts — active sensors (type=4) as contacts JSON."""
    return _get_contacts_by_type(4, "BEMesh-sensors.json")


@app.errorhandler(404)
def not_found(error):
    """Handle 404 errors for API routes only."""
    from werkzeug.exceptions import NotFound
    
    # Check if this is an API route
    if request.path.startswith('/api/'):
        return jsonify({
            'error': 'Not found',
            'message': 'The requested API endpoint does not exist'
        }), 404
    
    # A path that leaves the site folder is a plain 404, before anything looks at the disk:
    # otherwise the answer would show whether a file exists elsewhere on the server.
    root = os.path.realpath(PROJECT_ROOT)
    target = os.path.realpath(os.path.join(root, request.path.lstrip('/')))
    if target != root and not target.startswith(root + os.sep):
        return NotFound()

    # Anything that looks like a file, or is one that isn't public, gets a
    # real 404 instead of the map page
    if (request.path.startswith(('/configurator/', '/assets/'))
            or '.' in request.path.rsplit('/', 1)[-1]
            or os.path.lexists(os.path.join(PROJECT_ROOT, request.path.lstrip('/')))):
        return NotFound()
    
    # For non-API routes (SPA routing), serve index.html
    try:
        return send_page('index.html')
    except Exception:
        return NotFound()


@app.errorhandler(500)
def internal_error(error):
    """Handle 500 errors."""
    return jsonify({
        'error': 'Internal server error',
        'message': 'An unexpected error occurred'
    }), 500


# OAuth2 Routes
NEXT_PAGES = ('/', '/stats', '/region-map', '/configurator', '/account')
# The site's other tools (config SITE_TOOLS_JSON); none on a site that only runs the map.
SITE_TOOLS = config_site_tools
# Extra origins that may frame the device hub (DEVICE_HUB_ORIGINS).
HUB_ORIGINS = config_hub_origins
# Their secrets for signing in through the map (config SITE_TOOL_SECRETS_JSON).
SITE_TOOL_SECRETS = config_site_tool_secrets


def _safe_next(value):
    """The page to return to after sign in or out: a map page, a manager invitation of this site or
    a listed tool, else None."""
    if value in NEXT_PAGES or any(value == tool['url'] for tool in SITE_TOOLS):
        return value
    if isinstance(value, str) and value.startswith('/invite/') and claims.is_invite_token(value[len('/invite/'):]):
        return value
    return None


@app.route('/api/v1/site-tools', methods=['GET'])
def site_tools():
    """The tools this site runs besides the map, for the pages' tool switcher; [] when none."""
    return jsonify(shown_tools(SITE_TOOLS)), 200


@app.route('/api/v1/site-links', methods=['GET'])
def site_links():
    """The ☰ menu's outside links (src/shared/bemesh-links.json) in menu order, each with its label and
    title in every site language, so the other tools' menus show the same links."""
    with open(os.path.join(PROJECT_ROOT, 'src', 'shared', 'bemesh-links.json'), encoding='utf-8') as f:
        links = json.load(f)
    texts = {lang: _shared_messages(lang) for lang in SIGNOUT_LANGS}
    return jsonify([{
        'key': link['key'], 'href': link['href'],
        'label': {lang: texts[lang].get(link['key'], link['label']) for lang in SIGNOUT_LANGS},
        'title': {lang: texts[lang].get(link['key'] + '.title', link.get('title', '')) for lang in SIGNOUT_LANGS},
    } for link in links]), 200


def _after_auth_target(next_page, home_query):
    """Where to send the user after a successful sign in or out."""
    if next_page and next_page != '/':
        return next_page
    return '/?' + home_query


# Started sign-ins (each with its OAuth state and where it goes afterwards) live in a short-lived
# signed cookie, not in the server-side session store: anonymous /auth/login requests then create no
# session files, so they can't push signed-in users' sessions out of the store. Up to
# OAUTH_MAX_PENDING wait at once (two tabs, or a map tab and a tool), each for OAUTH_MAX_AGE_S.
OAUTH_COOKIE = 'rry_oauth'
OAUTH_MAX_AGE_S = 600
OAUTH_MAX_PENDING = 3


def _oauth_serializer():
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(app.config['SECRET_KEY'], salt='oauth-login')


def _oauth_entries(value):
    """The sign-ins in this browser's cookie, oldest first, each a dict with its 'state' and the time
    'at' it started; also ones that no longer wait (see _waiting). [] if missing, forged or too old."""
    from itsdangerous import BadSignature
    if not value:
        return []
    try:
        data, signed = _oauth_serializer().loads(value, max_age=OAUTH_MAX_AGE_S, return_timestamp=True)
    except BadSignature:
        return []
    if isinstance(data, dict) and isinstance(data.get('state'), str):
        # One sign-in, as the cookie held it before several could wait.
        data = {'pending': [{**data, 'at': signed.timestamp()}]}
    entries = data.get('pending') if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [e for e in entries[-OAUTH_MAX_PENDING:]
            if isinstance(e, dict) and isinstance(e.get('state'), str) and isinstance(e.get('at'), (int, float))]


def _waiting(entry):
    """Whether a started sign-in still waits for its callback (it started less than OAUTH_MAX_AGE_S ago)."""
    return 0 <= time.time() - entry['at'] <= OAUTH_MAX_AGE_S


def _same_state(entry, state):
    import hmac
    return hmac.compare_digest(entry['state'].encode('utf-8'), state.encode('utf-8'))


def read_oauth_pending(value, state=None):
    """A sign-in started in this browser that still waits: the one with this OAuth state, or the
    newest; None if there is none (missing, forged or too old)."""
    entries = [e for e in _oauth_entries(value) if _waiting(e)]
    if state is None:
        return entries[-1] if entries else None
    return next((e for e in entries if _same_state(e, state)), None)


def _set_oauth_cookie(resp, entries):
    """Keeps these sign-ins (the newest OAUTH_MAX_PENDING) in the cookie, or removes it when there are none."""
    if not entries:
        resp.delete_cookie(OAUTH_COOKIE, path='/auth/')
        return
    resp.set_cookie(
        OAUTH_COOKIE,
        _oauth_serializer().dumps({'pending': entries[-OAUTH_MAX_PENDING:]}),
        max_age=OAUTH_MAX_AGE_S,
        path='/auth/',
        secure=app.config['SESSION_COOKIE_SECURE'],
        httponly=True,
        samesite='Lax',
    )


@app.route('/auth/login')
def auth_login():
    """Initiate Discord OAuth2 login flow."""
    return _start_discord_sign_in({'next': _safe_next(request.args.get('next'))})


def _start_discord_sign_in(pending):
    """Off to Discord, with the sign-in's state and where it goes afterwards added to the signed
    cookie; sign-ins this browser started before keep waiting (the oldest goes beyond the limit)."""
    state = generate_state()
    resp = redirect(get_authorization_url(state=state))
    entries = _oauth_entries(request.cookies.get(OAUTH_COOKIE))
    _set_oauth_cookie(resp, [*entries, {**pending, 'state': state, 'at': time.time()}])
    return resp


@app.route('/auth/callback')
def auth_callback():
    """Handle Discord OAuth2 callback: the sign-in with this state finishes (or fails); the other
    sign-ins this browser started keep waiting."""
    entries = _oauth_entries(request.cookies.get(OAUTH_COOKIE))
    state = request.args.get('state')
    if state:
        entry = next((e for e in entries if _same_state(e, state)), None)
    else:
        # No state (Discord stopped early): the newest sign-in that waits, for its way back.
        entry = next((e for e in reversed(entries) if _waiting(e)), None)
    resp = _auth_callback(entry, bool(entry) and _waiting(entry))
    _set_oauth_cookie(resp, [e for e in entries if e is not entry])
    return resp


def _auth_callback(entry, waiting):
    """`entry` is this browser's sign-in with the callback's state (or, without a state, the newest
    waiting one), None when the browser has none; `waiting` whether it still waits."""
    code = request.args.get('code')
    state = request.args.get('state')
    error = request.args.get('error')
    next_page = _safe_next((entry or {}).get('next'))
    # A sign-in a tool asked for (/auth/authorize): its key and the tool's own state.
    tool = _sign_in_tool((entry or {}).get('tool'))
    tool_state = (entry or {}).get('tool_state') if tool else None
    if tool and not _good_tool_state(tool_state):
        tool = tool_state = None

    def failed(reason):
        return _signin_failed(reason, next_page, tool and tool['key'], tool_state)

    # Discord says why it stopped: access_denied is the visitor pressing Cancel.
    if error:
        return failed('cancelled' if error == 'access_denied' else 'failed')

    # Verify state: a sign-in this browser started that still waits. Else (another browser's, one
    # that finished already, or too old) it fails, unless this browser is signed in by now: then the
    # person goes on to where that sign-in was going, or to the map. Nothing is signed in here.
    if not state or not entry or not waiting or not _same_state(entry, state):
        if state and is_authenticated():
            if tool:
                return _continue_to_tool(tool, tool_state)
            return redirect(next_page or '/')
        return failed('expired')

    # Exchange code for token
    if not code:
        return failed('failed')

    token_response = exchange_code_for_token(code)
    access_token = (token_response or {}).get('access_token')
    if not access_token:
        return failed('failed')

    # Get user info
    user_info = get_user_info(access_token)
    if not user_info:
        return failed('failed')

    # Check if user is a member of the Discord server
    from backend.auth import is_guild_member

    is_member = is_guild_member(access_token)

    # Store user info in session
    session['user_id'] = str(user_info['id'])
    session['username'] = user_info.get('username', 'Unknown')
    session['global_name'] = user_info.get('global_name')
    session['discriminator'] = user_info.get('discriminator', '0000')
    session['avatar'] = user_info.get('avatar')
    session['is_guild_member'] = is_member
    # A new session id from here on: one planted in this browser beforehand (the cookie domain can
    # be shared by the site's tools) never becomes a signed-in session.
    app.session_interface.regenerate(session)
    # Kept under the person, so "Log out everywhere" finds this session again.
    account_sessions.remember(session['user_id'], app.session_interface._get_store_id(session.sid),
                              app.permanent_session_lifetime.total_seconds())

    # Back to the tool that asked, with a code (a partner after the person's consent); the tool
    # decides what membership means to it.
    if tool:
        return _continue_to_tool(tool, tool_state)

    # Signed in, but not on the server yet: the page with the invite, then back.
    if not is_member:
        return _signin_failed('not_member', next_page)

    # Back to the page the sign in started on
    return redirect(_after_auth_target(next_page, 'login=success'))


SIGNIN_FAILED_REASONS = ('cancelled', 'expired', 'failed', 'not_member')


def _signin_failed(reason, next_page, tool_key=None, tool_state=None):
    from urllib.parse import quote
    target = f'/auth/failed?reason={reason}'
    if tool_key:
        target += f'&tool={tool_key}&state={tool_state}'
    elif next_page:
        target += f'&next={quote(next_page, safe="")}'
    return redirect(target)


# Signing in for the site's other tools. A tool sends the person to /auth/authorize; the map sends
# them back to the tool's listed address + "auth/callback" with a one-time code, which the tool's
# server swaps (/auth/token) for a handle and the person; /auth/alive tells it later whether that
# map session is still signed in. The map's cookie never leaves the map's address.
_TOOL_STATE = re.compile(r'^[A-Za-z0-9._~-]{1,128}$')


def _sign_in_tool(key):
    """The listed tool with this key that has a secret, else None."""
    if not isinstance(key, str) or key not in SITE_TOOL_SECRETS:
        return None
    return next((t for t in SITE_TOOLS if t['key'] == key), None)


def _good_tool_state(value):
    return isinstance(value, str) and bool(_TOOL_STATE.fullmatch(value))


def _tool_callback(tool):
    return tool['url'] + 'auth/callback'


def _back_to_tool_with_code(tool, tool_state):
    from urllib.parse import urlencode
    code = tool_grants.issue_code(tool['key'], app.session_interface._get_store_id(session.sid), session.get('user_id'))
    return redirect(_tool_callback(tool) + '?' + urlencode({'code': code, 'state': tool_state}))


def _needs_consent(tool):
    """A partner tool the signed-in person hasn't allowed yet."""
    return bool(tool.get('partner')) and not partners.has_consent(session.get('user_id'), tool['key'])


def _continue_to_tool(tool, tool_state):
    """Signed in: back to the tool with a code, or for a partner not allowed yet, the consent page
    first."""
    from urllib.parse import urlencode
    if _needs_consent(tool):
        return redirect('/auth/consent?' + urlencode({'tool': tool['key'], 'state': tool_state}))
    return _back_to_tool_with_code(tool, tool_state)


def _plain_400(text):
    resp = make_response(text + '\n', 400)
    resp.mimetype = 'text/plain'
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/auth/authorize')
def auth_authorize():
    """A tool asks who is signed in on the map: back to the tool with a one-time code, after a
    Discord sign-in when needed (and for a partner, after the person's consent, asked once);
    with ?prompt=none and nobody signed in, back at once with error=login_required (a partner
    not allowed yet: error=consent_required)."""
    from urllib.parse import urlencode
    tool = _sign_in_tool(request.args.get('tool'))
    tool_state = request.args.get('state')
    if not tool or not _good_tool_state(tool_state):
        return _plain_400('Unknown tool or state.')
    if is_authenticated():
        if request.args.get('prompt') == 'none' and _needs_consent(tool):
            return redirect(_tool_callback(tool) + '?' + urlencode({'error': 'consent_required', 'state': tool_state}))
        return _continue_to_tool(tool, tool_state)
    if request.args.get('prompt') == 'none':
        return redirect(_tool_callback(tool) + '?' + urlencode({'error': 'login_required', 'state': tool_state}))
    return _start_discord_sign_in({'next': tool['url'], 'tool': tool['key'], 'tool_state': tool_state})


def _tool_call():
    """The calling tool's key for a server-to-server call (Bearer secret, JSON body), or the
    response that refuses it. A call from a browser (an Origin or a cookie) is refused."""
    import hmac
    if request.headers.get('Origin') or request.cookies:
        return None, (jsonify({'error': 'invalid_request'}), 400)
    body = request.get_json(silent=True)
    key = body.get('tool') if isinstance(body, dict) else None
    secret = SITE_TOOL_SECRETS.get(key) if isinstance(key, str) else None
    given = request.headers.get('Authorization', '')
    if not secret or not given.startswith('Bearer ') or not hmac.compare_digest(
            given[len('Bearer '):].encode('utf-8'), secret.encode('utf-8')):
        return None, (jsonify({'error': 'invalid_client'}), 401)
    return (key, body), None


def _partner_by_secret():
    """The partner tool whose secret this request's Bearer header carries, else None."""
    import hmac
    given = request.headers.get('Authorization', '')
    if not given.startswith('Bearer '):
        return None
    given = given[len('Bearer '):].encode('utf-8')
    found = None
    for tool in SITE_TOOLS:
        secret = SITE_TOOL_SECRETS.get(tool['key']) if tool.get('partner') else None
        if secret and hmac.compare_digest(given, secret.encode('utf-8')):
            found = tool
    return found


@app.route('/api/v1/partner/claims', methods=['GET'])
def partner_claims_feed():
    """Contract v1, phase 1 (docs/PARTNERS.md): who owns or manages which node, for a partner's
    server. Bearer secret of a partner tool; a call from a browser (an Origin or a cookie) is
    refused. Only people who share their nodes with partner tools; a pairwise subject per person;
    displayName and discordUrl (their Discord profile) null when the person hides their name.
    ETag / If-None-Match: 304."""
    import hashlib
    from backend.datetime_utils import utc_now_iso
    if request.headers.get('Origin') or request.cookies:
        return _no_store(jsonify({'error': 'invalid_request'}), 400)
    partner = _partner_by_secret()
    if not partner:
        resp, status = _no_store(jsonify({'error': 'invalid_client'}), 401)
        resp.headers['WWW-Authenticate'] = 'Bearer'
        return resp, status
    _partner_subject_key()
    entries = partners.feed_claims(partner['key'])
    etag = hashlib.sha256(json.dumps(entries, sort_keys=True).encode('utf-8')).hexdigest()[:32]
    if request.if_none_match.contains_weak(etag):
        resp = make_response('', 304)
    else:
        resp = jsonify({'version': 1, 'generatedAt': utc_now_iso(), 'claims': entries})
    resp.set_etag(etag)
    resp.headers['Cache-Control'] = 'private, no-cache'
    resp.vary.add('Authorization')
    return resp


def _no_store(resp, status):
    resp.headers['Cache-Control'] = 'no-store'
    return resp, status


def _signed_in_user(store_id, user_id):
    """The person of a stored map session when it is still signed in as `user_id`, else None."""
    data = app.session_interface._retrieve_session_data(store_id)
    if not isinstance(data, dict) or not data.get('username') or data.get('user_id') != user_id:
        return None
    return user_from_session(data)


def _is_partner(key):
    return any(t['key'] == key and t.get('partner') for t in SITE_TOOLS)


def _tool_may_know(key, user):
    """Our own tools always; a partner only while the person allows it."""
    return not _is_partner(key) or partners.has_consent(user['id'], key)


def _user_for_tool(key, user):
    """The person as the tool gets them: our own tools as the map's session holds them; a partner
    {subject, displayName, isMember} only (docs/PARTNERS.md)."""
    if not _is_partner(key):
        return user
    _partner_subject_key()
    return partners.partner_user(key, user)


@app.route('/auth/token', methods=['POST'])
def auth_token():
    """A tool's server swaps a one-time code for a handle and the signed-in person."""
    call, refused = _tool_call()
    if refused:
        return refused
    key, body = call
    record = tool_grants.redeem_code(key, body.get('code'))
    user = record and _signed_in_user(record['store_id'], record['user_id'])
    if not user or not _tool_may_know(key, user):
        return _no_store(jsonify({'error': 'invalid_grant'}), 400)
    handle = tool_grants.issue_handle(key, record['store_id'], record['user_id'],
                                      app.permanent_session_lifetime.total_seconds())
    return _no_store(jsonify({'handle': handle, 'user': _user_for_tool(key, user)}), 200)


@app.route('/auth/alive', methods=['POST'])
def auth_alive():
    """A tool's server asks whether the map session behind a handle is still signed in."""
    call, refused = _tool_call()
    if refused:
        return refused
    key, body = call
    record = tool_grants.find_handle(key, body.get('handle'))
    user = record and _signed_in_user(record['store_id'], record['user_id'])
    if not user or not _tool_may_know(key, user):
        return _no_store(jsonify({'alive': False}), 200)
    return _no_store(jsonify({'alive': True, 'user': _user_for_tool(key, user)}), 200)


def _own_tool_call():
    """(tool key, body) of a server-to-server call from one of our own tools, else (None, the
    response): see _tool_call; a partner is refused (403)."""
    call, refused = _tool_call()
    if refused:
        return None, refused
    if _is_partner(call[0]):
        return None, _no_store(jsonify({'error': 'unauthorized_client'}), 403)
    return call, None


def _handle_person(key, body):
    """The person behind the call's handle while its map session is signed in, else None."""
    record = tool_grants.find_handle(key, body.get('handle'))
    return record and _signed_in_user(record['store_id'], record['user_id'])


@app.route('/auth/claimed', methods=['POST'])
def auth_claimed():
    """One of our own tools asks which active nodes the person behind a handle owns or manages:
    {"alive": true, "nodes": [{public_key, name, type, lat, lon, role: "owner"|"manager"}]}. A dead
    or unknown handle: 200 {"alive": false}, as /auth/alive answers it."""
    call, refused = _own_tool_call()
    if refused:
        return refused
    user = _handle_person(*call)
    if not user:
        return _no_store(jsonify({'alive': False}), 200)
    return _no_store(jsonify({'alive': True, 'nodes': claims.nodes_of(user['id'])}), 200)


@app.route('/auth/node', methods=['POST'])
def auth_node():
    """One of our own tools asks about one node for the person behind a handle: {"alive": true,
    "status": "not_on_map"|"unclaimed"|"yours"|"managed"|"claimed"[, "owner_name"]}. owner_name only
    for "claimed", and only when that owner shows their name. A key that isn't 64 hex: 400; a dead
    or unknown handle: 200 {"alive": false}."""
    call, refused = _own_tool_call()
    if refused:
        return refused
    public_key = claims.normalize_key(call[1].get('public_key'))
    if not public_key:
        return _no_store(jsonify({'error': 'invalid_request'}), 400)
    user = _handle_person(*call)
    if not user:
        return _no_store(jsonify({'alive': False}), 200)
    return _no_store(jsonify({'alive': True, **claims.node_status(public_key, user['id'])}), 200)


def _after_logout_target(next_page, done):
    """Where log out goes: a map page with ?logout=<done> (the page says it worked), also one of the
    map's pages on its own address, or another listed tool as it is (the tool says so itself). The
    account page needs a sign-in, so it goes to the map."""
    if next_page in NEXT_PAGES:
        page = '/' if next_page == '/account' else next_page
        return f'{page}?logout={done}'
    if next_page and next_page in {t['url'] for t in own_page_tools(SITE_TOOLS)}:
        return f'{next_page}?logout={done}'
    return next_page or f'/?logout={done}'


@app.route('/auth/logout', methods=['POST'])
def auth_logout():
    """Logout user and clear session. A POST from the map's own pages, or from a shown tool's page
    back to that tool (_logout_from_its_tool), so a link elsewhere can't sign someone out."""
    session.clear()
    return redirect(_after_logout_target(_safe_next(request.args.get('next')), 'success'))


@app.route('/auth/logout-everywhere', methods=['POST'])
def auth_logout_everywhere():
    """Log out on every device: every map session this person signed in with ends, with the tool
    handles that point at those sessions. A POST from the map's own pages only, like log out.
    Sessions that already ended or expired are skipped; another person's session is never touched."""
    user_id = session.get('user_id') if is_authenticated() else None
    if user_id:
        here = app.session_interface._get_store_id(session.sid)
        for store_id in dict.fromkeys([*account_sessions.take_all(user_id), here]):
            data = app.session_interface._retrieve_session_data(store_id)
            if isinstance(data, dict) and data.get('user_id') == user_id:
                app.session_interface._delete_session(store_id)
                tool_grants.end_session(store_id)
    session.clear()
    return redirect('/?logout=everywhere')


# The tools that have an account part of their own, and where it is (after the tool's address).
ACCOUNT_PARTS = {'nodebook': '#/account'}


@app.route('/api/v1/account', methods=['GET'])
def account_data():
    """The account page's data: the person's name, the nodes they own or manage (each with its role;
    an owned node with its managers), their choices, and the shown tools that have an account part.
    Never a Discord id."""
    if not is_authenticated():
        return _no_store(jsonify({'error': 'Authentication required'}), 401)
    user = get_current_user()
    nodes = []
    for n in claims.nodes_of(user['id']):
        node = {'public_key': n['public_key'], 'name': n['name'], 'type': n['type'], 'role': n['role']}
        if n['role'] == 'owner':
            node['managers'] = [{'id': m['id'], 'name': m['name']} for m in claims.managers_of(n['public_key'])]
        nodes.append(node)
    tools = [
        {'key': t['key'], 'label': t['label'], 'url': t['url'] + ACCOUNT_PARTS[t['key']]}
        for t in shown_tools(SITE_TOOLS) if t['key'] in ACCOUNT_PARTS
    ]
    resp, status = _no_store(jsonify({'name': user.get('global_name') or user.get('username'),
                                      'nodes': nodes, 'tools': tools,
                                      'settings': claims.get_settings(user['id']),
                                      'partners': _allowed_partners(user['id'])}), 200)
    resp.vary.add('Cookie')
    return resp, status


def _tool_host(tool):
    """The host name of a tool's registered address ("analyzer.example"), from the tool list, never
    from the request; None for a tool on a path of this site."""
    return urlparse(tool['url']).hostname if tool['url'].startswith(('https://', 'http://')) else None


def _allowed_partners(user_id):
    """The partner tools this person allowed to sign them in that are still listed: {key, label,
    host}."""
    listed = {t['key']: t for t in SITE_TOOLS if t.get('partner')}
    return [{'key': c['key'], 'label': listed[c['key']]['label'], 'host': _tool_host(listed[c['key']])}
            for c in partners.consents_of(user_id) if c['key'] in listed]


@app.route('/api/v1/account/settings', methods=['POST'])
def account_settings():
    """Saves the person's choices: {"show_name": bool, "share_partners": bool}, either or both.
    A POST from the map's own pages only (_same_site_only)."""
    if not is_authenticated():
        return _no_store(jsonify({'error': 'Authentication required'}), 401)
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store(jsonify({'error': 'invalid_request'}), 400)
    given = {k: body[k] for k in ('show_name', 'share_partners') if k in body}
    if not given or any(not isinstance(v, bool) for v in given.values()):
        return _no_store(jsonify({'error': 'invalid_request'}), 400)
    settings = claims.save_settings(get_current_user()['id'], **given)
    return _no_store(jsonify({'settings': settings}), 200)


def _signed_in_or_401():
    """The signed-in person, or None and the 401 to answer with."""
    if not is_authenticated():
        return None, _no_store(jsonify({'error': 'Authentication required'}), 401)
    return get_current_user(), None


@app.route('/api/v1/my-node-roles', methods=['GET'])
def my_node_roles():
    """For the map's markers and buttons: {"roles": {public_key: "owner"|"manager"}} of the
    signed-in person's active nodes; empty when signed out."""
    roles = {}
    if is_authenticated():
        roles = {n['public_key']: n['role'] for n in claims.nodes_of(get_current_user()['id'])}
    resp, status = _no_store(jsonify({'roles': roles}), 200)
    resp.vary.add('Cookie')
    return resp, status


@app.route('/api/v1/nodes/<public_key>/invites', methods=['POST'])
def invite_manager(public_key):
    """The owner makes a one-time invitation link to manage the node: {"path", "expires_at"}."""
    user, refused = _signed_in_or_401()
    if refused:
        return refused
    key = claims.normalize_key(public_key)
    if not key:
        return _no_store(jsonify({'error': 'invalid_key'}), 400)
    made = claims.create_invite(key, user['id'])
    if made is None:
        return _no_store(jsonify({'error': 'not_owner'}), 403)
    if made == 'too_many':
        return _no_store(jsonify({'error': 'too_many_invites'}), 429)
    return _no_store(jsonify({'path': '/invite/' + made['token'], 'expires_at': made['expires_at']}), 200)


@app.route('/api/v1/nodes/<public_key>/managers/<int:manager_id>/remove', methods=['POST'])
def remove_node_manager(public_key, manager_id):
    """The owner removes one of the node's managers."""
    user, refused = _signed_in_or_401()
    if refused:
        return refused
    key = claims.normalize_key(public_key)
    if not key or claims.role_of(key, user['id']) != 'owner':
        return _no_store(jsonify({'error': 'not_owner'}), 403)
    if not claims.remove_manager(key, user['id'], manager_id):
        return _no_store(jsonify({'error': 'not_found'}), 404)
    return _no_store(jsonify({'success': True}), 200)


@app.route('/api/v1/nodes/<public_key>/leave', methods=['POST'])
def leave_node(public_key):
    """A manager stops managing the node."""
    user, refused = _signed_in_or_401()
    if refused:
        return refused
    key = claims.normalize_key(public_key)
    if not key or not claims.leave(key, user['id']):
        return _no_store(jsonify({'error': 'not_manager'}), 404)
    return _no_store(jsonify({'success': True}), 200)


@app.route('/account')
def account_page():
    """The site's one account page (the site's tools link here); signed out, sign in first."""
    if not is_authenticated():
        return redirect('/auth/login?next=/account')
    resp = _page(PROJECT_ROOT, 'account.html')
    resp.headers['Cache-Control'] = 'no-store'
    return resp


SIGNOUT_LANGS = ('en', 'nl', 'fr')


def _shared_messages(lang):
    """The shared page texts (src/shared/i18n/shared.<lang>.json) over the English ones."""
    texts = {}
    for name in dict.fromkeys(('en', lang)):
        try:
            with open(os.path.join(PROJECT_ROOT, 'src', 'shared', 'i18n', f'shared.{name}.json'), encoding='utf-8') as f:
                texts.update(json.load(f))
        except (OSError, ValueError):
            pass
    return texts


# The visitor's language choice, shared by the site's tools: a plain cookie holding only a code,
# readable by every tool's page code (not HttpOnly), set only when a person picks a language.
LANG_COOKIE = 'bemesh_lang'
LANG_COOKIE_MAX_AGE = 365 * 24 * 3600


def _page_lang():
    """A known ?lang=, else the shared choice, else the browser's first known language, else English."""
    for asked in (request.args.get('lang'), request.cookies.get(LANG_COOKIE)):
        if asked in SIGNOUT_LANGS:
            return asked
    # In the browser's order (highest weight first), by main tag: nl-BE counts as nl. Werkzeug's
    # best_match would take a later exact "en" over an earlier "nl-BE".
    for tag, weight in request.accept_languages:
        main = tag.replace('_', '-').split('-')[0].lower()
        if weight > 0 and main in SIGNOUT_LANGS:
            return main
    return 'en'


def _lang_cookie_domain():
    """LANG_COOKIE_DOMAIN when this host is inside it (a browser drops a cookie for another
    domain), else None: the cookie stays on this host."""
    domain = LANG_COOKIE_DOMAIN
    host = request.host.rsplit(':', 1)[0].lower() if not request.host.startswith('[') else ''
    if domain and (host == domain or host.endswith('.' + domain)):
        return domain
    return None


@app.route('/api/v1/lang', methods=['POST'])
def save_lang():
    """A person picked a language in a tool: keep it for all the site's tools for a year."""
    body = request.get_json(silent=True)
    lang = body.get('lang') if isinstance(body, dict) else None
    lang = lang.lower() if isinstance(lang, str) else None
    if lang not in SIGNOUT_LANGS:
        return jsonify({'error': 'unknown_language'}), 400
    resp = make_response('', 204)
    resp.set_cookie(
        LANG_COOKIE, lang, max_age=LANG_COOKIE_MAX_AGE, path='/', domain=_lang_cookie_domain(),
        secure=app.config['SESSION_COOKIE_SECURE'] or request.is_secure, httponly=False, samesite='Lax',
    )
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@functools.lru_cache(maxsize=1)
def _ui_font_file():
    """The Figtree file the pages preload (its name carries its content hash), from fonts.css."""
    try:
        with open(os.path.join(PROJECT_ROOT, 'src', 'shared', 'fonts.css'), encoding='utf-8') as f:
            found = re.search(r'fonts/(figtree-latin-normal-[0-9a-f]+\.woff2)', f.read())
    except OSError:
        return None
    return found and found.group(1)


# The map's own pages in the top bar's switcher, as on every page of the map.
BAR_PAGES = (('/', 'page.map'), ('/stats', 'page.stats'), ('/region-map', 'page.regionMap'),
             ('/configurator', 'page.configurator'))


def _top_bar(texts):
    """The site's top bar without the account part (these pages are about signing in and out):
    the word mark, the map's pages, then the language switch, ☰ and the theme, which
    src/shared/topbar.js and theme.js fill and run as on the other pages. The site's shown tools
    join the switcher there."""
    from html import escape

    def text(key, fallback):
        return escape(texts.get(key, fallback))
    pages = ''.join(f'<a href="{href}" data-i18n="{key}">{text(key, key)}</a>' for href, key in BAR_PAGES)
    return (
        '<header class="topbar">\n'
        '<span class="wordmark"><b>#BE</b><span>mesh</span></span>\n'
        f'<nav class="switcher" aria-label="{text("top.pages", "Pages")}" data-i18n-attr="aria-label:top.pages">{pages}</nav>\n'
        '<span class="spacer"></span>\n'
        '<span data-lang-switch></span>\n'
        '<span class="menu-wrap" data-page-menu data-no-account>'
        f'<button type="button" class="icon" aria-label="{text("menu.label", "Menu")}" data-i18n-attr="aria-label:menu.label">'
        '<i class="bi bi-list" aria-hidden="true"></i></button>'
        f'<nav class="menu page-menu" aria-label="{text("menu.label", "Menu")}" data-i18n-attr="aria-label:menu.label" hidden></nav>'
        '</span>\n'
        '<button type="button" class="icon" data-theme-toggle aria-label="Theme"><i class="bi bi-circle-half" aria-hidden="true"></i></button>\n'
        '</header>\n'
    )


# The scripts of the shared top bar, in the order the other pages load them; all from this site.
AUTH_PAGE_SCRIPTS = ('/src/shared/about.js', '/src/shared/menu-place.js', '/src/shared/topbar.js')


def _card_page(lang, texts, title, paragraphs, actions, host=None):
    """A small page on the shared look: the site's top bar, then one card with a title, some text
    and its buttons. `actions` is already-escaped HTML; no inline scripts, so the strict CSP holds.
    `host`: an address shown under the title (the partner on the consent page)."""
    from html import escape
    font = _ui_font_file()
    body = (
        '<!doctype html>\n'
        f'<html lang="{lang}">\n<head>\n<meta charset="utf-8">\n{_links_meta()}'
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">\n'
        '<meta name="robots" content="noindex">\n'
        f'<title>{escape(title)} – #BEmesh</title>\n'
        '<link rel="icon" href="/favicon.ico" sizes="any">\n'
        + (f'<link rel="preload" href="/src/shared/fonts/{font}" as="font" type="font/woff2" crossorigin>\n' if font else '')
        + '<link rel="stylesheet" href="/src/shared/fonts.css">\n'
        '<link rel="stylesheet" href="/lib/css/bootstrap-icons.css">\n'
        '<link rel="stylesheet" href="/src/shared/bemesh-tokens.css">\n'
        '<link rel="stylesheet" href="/src/shared/bemesh-shell.css">\n'
        '<script src="/src/shared/i18n.js" data-i18n-page="shared"></script>\n'
        '<script src="/src/shared/theme.js"></script>\n'
        '</head>\n<body class="signout-page">\n'
        + _top_bar(texts)
        + '<main class="signout-main">\n<section class="card signout">\n'
        f'<h1>{escape(title)}</h1>\n'
        + (f'<p class="signout-host">{escape(host)}</p>\n' if host else '')
        + ''.join(f'<p>{escape(p)}</p>\n' for p in paragraphs if p)
        + f'<div class="signout-actions">{actions}</div>\n'
        '</section>\n</main>\n'
        + ''.join(f'<script src="{src}"></script>\n' for src in AUTH_PAGE_SCRIPTS)
        + '</body>\n</html>\n'
    )
    resp = make_response(body, 200)
    resp.mimetype = 'text/html'
    resp.headers['Cache-Control'] = 'no-store'
    resp.vary.add('Accept-Language')
    resp.vary.add('Cookie')
    return resp


@app.route('/auth/signout')
def auth_signout():
    """A page on this site with one button that logs out (a POST from here, so the Origin check
    passes) and then goes to ?next= when it is a map page or a listed tool, and Cancel back there
    (or to the map). For a tool that can't post the log out itself (see _logout_from_its_tool)."""
    from html import escape
    from urllib.parse import quote
    lang = _page_lang()
    texts = _shared_messages(lang)
    next_page = _safe_next(request.args.get('next'))
    action = '/auth/logout' + (f'?next={quote(next_page, safe="")}' if next_page else '')
    form = (
        # The main action on the right, Cancel to its left, as in the site's dialogs.
        f'<a class="btn" href="{escape(next_page or "/")}">{escape(texts.get("signout.cancel", "Cancel"))}</a>'
        f'<form method="post" action="{escape(action)}">'
        f'<button type="submit" class="btn primary">{escape(texts.get("menu.logOut", "Log out"))}</button></form>'
    )
    resp = _card_page(lang, texts, texts.get('signout.title', 'Log out'), [texts.get('signout.text', '')], form)
    # Log out redirects to ?next=; a browser checks that against the form's page policy.
    if CSP_ENABLED and next_page:
        resp.headers['Content-Security-Policy'] = page_policy(tool_origins([{'url': next_page}]))
    return resp


@app.route('/auth/failed')
def auth_failed():
    """Where a sign in that did not work ends: what happened in plain words, Try again, and the
    way back to the page (or listed tool) it started on. A Discord account that is not on the
    #BEmesh server is signed in and gets the invite here."""
    from html import escape
    from urllib.parse import quote
    from config.config import DISCORD_SERVER_INVITE_URL
    lang = _page_lang()
    texts = _shared_messages(lang)
    reason = request.args.get('reason')
    if reason not in SIGNIN_FAILED_REASONS:
        reason = 'failed'
    next_page = _safe_next(request.args.get('next'))
    retry = '/auth/login' + (f'?next={quote(next_page, safe="")}' if next_page else '')
    back = next_page or '/'
    # A sign-in a tool asked for: Try again asks again for that tool, Back goes to the tool.
    tool = _sign_in_tool(request.args.get('tool'))
    tool_state = request.args.get('state')
    if tool and _good_tool_state(tool_state):
        retry = f'/auth/authorize?tool={tool["key"]}&state={tool_state}'
        back = tool['url']
    key = 'signin.notMember' if reason == 'not_member' else 'signin.failed'
    # Back on the left, the main action on the right, as in the site's dialogs.
    actions = (
        f'<a class="btn" href="{escape(back)}">{escape(texts.get("signin.back", "Back"))}</a>'
        f'<a class="btn{"" if reason == "not_member" else " primary"}" href="{escape(retry)}">'
        f'{escape(texts.get("signin.retry", "Try again"))}</a>'
    )
    if reason == 'not_member' and DISCORD_SERVER_INVITE_URL.startswith('https://'):
        actions += (
            f'<a class="btn primary" href="{escape(DISCORD_SERVER_INVITE_URL)}" target="_blank" rel="noopener">'
            f'{escape(texts.get("signin.join", "Join the Discord server"))}</a>'
        )
    text = texts.get(f'signin.{"notMember" if reason == "not_member" else reason}.text', '')
    return _card_page(lang, texts, texts.get(f'{key}.title', 'Sign in'), [text], actions)


def _invite_card(lang, texts, state, node_name=None, token=None, status=200):
    """The invitation page in one of its states: 'ok' (Become manager?), 'gone', 'own',
    'already' or 'not_member'."""
    from html import escape
    from config.config import DISCORD_SERVER_INVITE_URL

    def text(key, fallback=''):
        return texts.get(key, fallback).replace('{node}', node_name or '')

    if state == 'ok':
        actions = (
            f'<a class="btn" href="/account">{escape(texts.get("signout.cancel", "Cancel"))}</a>'
            f'<form method="post" action="/invite/{escape(token)}">'
            f'<button type="submit" class="btn primary">{escape(text("invite.accept", "Become manager"))}</button></form>'
        )
        resp = _card_page(lang, texts, text('invite.title', 'Become manager of {node}?'), [text('invite.text')], actions)
    elif state == 'not_member':
        actions = f'<a class="btn" href="/">{escape(text("invite.openMap", "Open the map"))}</a>'
        if DISCORD_SERVER_INVITE_URL.startswith('https://'):
            actions += (f'<a class="btn primary" href="{escape(DISCORD_SERVER_INVITE_URL)}" target="_blank" rel="noopener">'
                        f'{escape(text("signin.join", "Join the Discord server"))}</a>')
        resp = _card_page(lang, texts, text('signin.notMember.title', 'Not on the #BEmesh server yet'),
                          [text('invite.notMember.text')], actions)
    else:
        target = ('/', 'invite.openMap', 'Open the map') if state == 'gone' else ('/account#my-nodes', 'invite.myNodes', 'Open My nodes')
        actions = f'<a class="btn primary" href="{target[0]}">{escape(text(target[1], target[2]))}</a>'
        resp = _card_page(lang, texts, text(f'invite.{state}.title'), [text(f'invite.{state}.text')], actions)
    resp.status_code = status
    # The link's token stays on this site: no other site gets it as a referrer.
    resp.headers['Referrer-Policy'] = 'same-origin'
    return resp


@app.route('/invite/<token>', methods=['GET', 'POST'])
def manager_invite(token):
    """An owner's invitation link to manage their node. Signed out: sign in first, then back here.
    GET asks "Become manager of <node>?"; the POST of that page accepts (members of the #BEmesh
    server only, checked as when claiming) and goes to My nodes."""
    from urllib.parse import quote
    lang = _page_lang()
    texts = _shared_messages(lang)
    if not claims.is_invite_token(token):
        return _invite_card(lang, texts, 'gone', status=404)
    if not is_authenticated():
        return redirect('/auth/login?next=' + quote('/invite/' + token, safe=''))
    user = get_current_user()
    info = claims.invite_info(token, user['id'])
    node_name = info.get('node_name') or (info.get('public_key') or '')[:8].upper()
    if info['state'] != 'ok':
        return _invite_card(lang, texts, info['state'], node_name, status=404 if info['state'] == 'gone' else 200)
    if request.method == 'GET':
        if not session.get('is_guild_member'):
            return _invite_card(lang, texts, 'not_member', node_name, status=403)
        return _invite_card(lang, texts, 'ok', node_name, token)
    if not verify_guild_membership_bot(user['id']):
        session['is_guild_member'] = False
        return _invite_card(lang, texts, 'not_member', node_name, status=403)
    done = claims.accept_invite(token, user['id'], user.get('global_name') or user.get('username'))
    if done['state'] == 'ok':
        return redirect('/account#my-nodes')
    return _invite_card(lang, texts, done['state'], node_name, status=404 if done['state'] == 'gone' else 200)


def _consent_target():
    """The partner tool and state of a consent request (query or form), or (None, None)."""
    source = request.form if request.method == 'POST' else request.args
    tool = _sign_in_tool(source.get('tool'))
    tool_state = source.get('state')
    if not tool or not tool.get('partner') or not _good_tool_state(tool_state):
        return None, None
    return tool, tool_state


@app.route('/auth/consent', methods=['GET', 'POST'])
def auth_consent():
    """Before a partner tool signs someone in for the first time: "<partner> asks for: your
    display name, and the nodes you share with partner tools", Cancel or Allow. Allow (a POST from
    this page) is remembered per person and partner, and withdrawn on the account page."""
    from html import escape
    from urllib.parse import urlencode
    tool, tool_state = _consent_target()
    if not tool:
        return _plain_400('Unknown tool or state.')
    if not is_authenticated():
        return redirect('/auth/authorize?' + urlencode({'tool': tool['key'], 'state': tool_state}))
    if request.method == 'POST':
        partners.grant_consent(session['user_id'], tool['key'])
        return _back_to_tool_with_code(tool, tool_state)
    if not _needs_consent(tool):
        return _back_to_tool_with_code(tool, tool_state)
    lang = _page_lang()
    texts = _shared_messages(lang)

    def text(key, fallback):
        return texts.get(key, fallback).replace('{partner}', tool['label'])
    cancel = _tool_callback(tool) + '?' + urlencode({'error': 'access_denied', 'state': tool_state})
    actions = (
        f'<a class="btn" href="{escape(cancel)}">{escape(texts.get("signout.cancel", "Cancel"))}</a>'
        '<form method="post" action="/auth/consent">'
        f'<input type="hidden" name="tool" value="{escape(tool["key"])}">'
        f'<input type="hidden" name="state" value="{escape(tool_state)}">'
        f'<button type="submit" class="btn primary">{escape(texts.get("consent.allow", "Allow"))}</button></form>'
    )
    resp = _card_page(lang, texts, text('consent.title', 'Sign in to {partner} with #BEmesh?'),
                      [text('consent.asks', ''), text('consent.never', '')], actions, host=_tool_host(tool))
    # Allow redirects to the partner; a browser checks that against the form's page policy.
    if CSP_ENABLED:
        resp.headers['Content-Security-Policy'] = page_policy(tool_origins([tool]))
    return resp


@app.route('/api/v1/account/partners/<key>/remove', methods=['POST'])
def withdraw_partner(key):
    """The person withdraws a partner tool's consent: it can no longer sign them in (its handles
    are no longer alive) until they allow it again."""
    user, refused = _signed_in_or_401()
    if refused:
        return refused
    if not partners.withdraw_consent(user['id'], key):
        return _no_store(jsonify({'error': 'not_found'}), 404)
    return _no_store(jsonify({'success': True}), 200)


@app.route('/auth/me')
def auth_me():
    """Get current authenticated user info."""
    if not is_authenticated():
        return jsonify({'authenticated': False}), 200
    
    user = get_current_user()
    return jsonify({
        'authenticated': True,
        'user': user
    }), 200


# Authenticated API Endpoints
@app.route('/api/v1/nodes/<public_key>/claim', methods=['POST'])
@login_required
def claim_node(public_key: str):
    """
    Claim ownership of an unclaimed node.
    
    Requires authentication and Discord server membership.
    """
    user = get_current_user()
    if not user:
        return jsonify({'error': 'Not authenticated'}), 401
    
    # Real-time check: Verify user is still a member of the Discord server
    # This prevents users who were banned/kicked from claiming nodes
    is_member = verify_guild_membership_bot(user['id'])
    
    if not is_member:
        # Also clear the session flag if it was incorrectly set
        session['is_guild_member'] = False
        return jsonify({
            'error': 'You must be a member of our Discord server to claim nodes. Please join the server and log out/log back in.',
            'discord_invite_url': DISCORD_SERVER_INVITE_URL
        }), 403
    
    # Normalize public key
    public_key_normalized = public_key.replace(' ', '').replace('-', '').lower()
    
    # Claim the node
    success = update_ownership(
        public_key_normalized,
        user['id'],
        user['username'],
        source='web',
    )
    
    if not success:
        return jsonify({
            'error': 'Failed to claim node. Node may not exist, may already be claimed, or may be inactive.'
        }), 400
    
    # Get the updated node data for Discord notification
    node = get_node_by_key(public_key_normalized)
    if node:
        # Send Discord notification (non-blocking - don't fail if notification fails)
        try:
            notify_node_claimed(node, user['id'], user['username'])
        except Exception as e:
            print(f"Error sending Discord notification for claim: {e}")
            # Continue even if notification fails
    
    return jsonify({
        'success': True,
        'message': 'Node claimed successfully'
    }), 200


@app.route('/api/v1/nodes/<public_key>/unclaim', methods=['POST'])
@login_required
def unclaim_node(public_key: str):
    """
    Unclaim a node (remove ownership).
    
    Requires authentication and ownership.
    """
    user = get_current_user()
    if not user:
        return jsonify({'error': 'Not authenticated'}), 401
    
    # Normalize public key
    public_key_normalized = public_key.replace(' ', '').replace('-', '').lower()
    
    # Verify ownership
    if not verify_ownership(public_key_normalized, user['id']):
        return jsonify({
            'error': 'You do not own this node.'
        }), 403
    
    # Get node data before unclaiming (for Discord notification)
    node = get_node_by_key(public_key_normalized, include_inactive=True)
    if not node:
        return jsonify({
            'error': 'Node not found.'
        }), 404
    
    # Remove ownership
    success = remove_ownership(public_key_normalized, user['id'], source='web')
    
    if not success:
        return jsonify({
            'error': 'Failed to unclaim node.'
        }), 400
    
    # Send Discord notification (non-blocking - don't fail if notification fails)
    try:
        notify_node_unclaimed(node, user['id'], user['username'])
    except Exception as e:
        print(f"Error sending Discord notification for unclaim: {e}")
        # Continue even if notification fails
    
    return jsonify({
        'success': True,
        'message': 'Node unclaimed successfully'
    }), 200


@app.route('/api/v1/nodes/<public_key>/ownership', methods=['GET'])
def check_ownership(public_key: str):
    """
    The signed-in person and this node: {"owned", "role", "authenticated"}; signed out
    {"owned": false, "authenticated": false}. For a member of the #BEmesh server, also
    "owner_discord_id" when someone else owns it and shows their name: the popup's link to send
    them a message. The public node list never holds Discord ids.
    """
    if not is_authenticated():
        return jsonify({
            'owned': False,
            'authenticated': False
        }), 200

    user = get_current_user()
    key = claims.normalize_key(public_key)
    role = claims.role_of(key, user['id']) if key else None
    answer = {'owned': role == 'owner', 'role': role, 'authenticated': True}
    if key and role != 'owner' and session.get('is_guild_member'):
        owner = claims.shown_owner_id(key)
        if owner:
            answer['owner_discord_id'] = owner
    resp, status = _no_store(jsonify(answer), 200)
    resp.vary.add('Cookie')
    return resp, status


@app.route('/api/v1/my-nodes', methods=['GET'])
@login_required
def get_my_nodes():
    """
    Get all nodes owned by the current authenticated user.
    
    Requires authentication.
    """
    user = get_current_user()
    if not user:
        return jsonify({'error': 'Not authenticated'}), 401
    
    from backend.discord_queries import get_user_nodes
    
    # Get user's nodes (active only for display)
    user_nodes = get_user_nodes(user['id'], include_inactive=False)
    
    # Format nodes similar to get_all_belgian_nodes format
    formatted_nodes = []
    for node_dict in user_nodes:
        # Skip nodes without valid coordinates
        if node_dict.get('adv_lat') is None or node_dict.get('adv_lon') is None:
            continue
        
        formatted_node = {
            'public_key': node_dict.get('public_key', ''),
            'type': node_dict.get('type'),
            'adv_name': node_dict.get('adv_name'),
            'adv_lat': node_dict.get('adv_lat'),
            'adv_lon': node_dict.get('adv_lon'),
            'last_advert': node_dict.get('last_advert'),
            'inserted_date': node_dict.get('inserted_date'),
            'updated_date': node_dict.get('updated_date'),
            'params': node_dict.get('params', {}),
            'link': node_dict.get('link'),
            'source': node_dict.get('source'),
            'city': node_dict.get('city'),
            'discord_owner_name': node_dict.get('discord_owner_name'),
        }
        
        formatted_node['coords'] = f"{node_dict['adv_lat']}, {node_dict['adv_lon']}"
        normalize_node_timestamps(formatted_node)
        formatted_nodes.append(formatted_node)
    
    return jsonify(formatted_nodes), 200


SITE_PAGES = ('index.html', 'stats.html', 'region-map.html')


LINKS_META = 'bemesh-site'


def _links_meta():
    """<meta name="bemesh-site"> with the four pages' links for this host (page_links), which the top
    bars read; "" while no page has an address of its own."""
    from html import escape
    links = page_links(SITE_TOOLS, request.host)
    if links is None:
        return ''
    return f'<meta name="{LINKS_META}" content="{escape(json.dumps(links, separators=(",", ":")))}">'


def _page(directory, name, seo_key=None):
    """The page `name` of `directory`, with _links_meta() right after <head>. Without any page on its
    own address the file goes out as it is.

    One of the four public pages (`seo_key`: map, stats, regionMap, configurator) also gets its
    search-engine head (seo.render_page): <html lang>, title and description in the language served
    (?lang=, else the shared choice, else the browser's), its public address, its languages, the share
    card and what it is; the answer then varies with the language cookie and the browser's languages."""
    meta = _links_meta()
    if not meta and not seo_key:
        return send_from_directory(directory, name)
    from werkzeug.exceptions import NotFound
    from werkzeug.security import safe_join
    path = safe_join(directory, name)
    if not path or not os.path.isfile(path):
        raise NotFound()
    with open(path, encoding='utf-8') as f:
        html = f.read()
    if seo_key:
        asked = request.args.get('lang')
        html = seo.render_page(
            html, seo_key, _page_lang(), seo.page_urls(SITE_TOOLS, request.url_root)[seo_key],
            asked if asked in seo.LANGS else None, after_head=meta, discord_url=DISCORD_SERVER_INVITE_URL,
        )
    else:
        html = re.sub(r'<head(\s[^>]*)?>', lambda m: m.group(0) + meta, html, count=1)
    out = make_response(html)
    out.mimetype = 'text/html'
    if seo_key:
        out.vary.add('Cookie')
        out.vary.add('Accept-Language')
    return out


def send_page(name):
    """A page of SITE_PAGES: as built (dist/site, its files under /assets/) when the build is there,
    else as it is in the repository, loading its files one by one (development, no build needed).

    The browser asks again on every visit (ETag, so an unchanged page costs a 304): a built page
    names files that exist only in its own release, so a kept copy must never outlive a deploy.
    """
    built = os.path.isfile(os.path.join(SITE_DIST, name))
    resp = _page(SITE_DIST if built else PROJECT_ROOT, name, seo_key=seo.PAGE_FILES.get(name))
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


HOST_PAGES = {'stats': 'stats.html', 'regionMap': 'region-map.html'}


@app.route('/')
def index():
    """The page of this host name: the map, or on a page's own address (SITE_TOOLS_JSON, see
    host_page) the stats, the region map or the configurator. A host not listed gets the map."""
    key = host_page(SITE_TOOLS, request.host)
    if key == 'configurator':
        resp = configurator_page()
        resp.headers['Cache-Control'] = 'no-cache'
        return resp
    return send_page(HOST_PAGES.get(key, 'index.html'))


@app.route('/robots.txt')
def robots_txt():
    """Per address: AI crawlers nowhere, search engines everywhere but the API, signing in, the
    account and other non-pages, and this address's sitemap (the map's, on another name for the map)."""
    origin = seo.host_origin(SITE_TOOLS, request.host, request.url_root)
    if origin is None:
        origin = seo.origin_of(seo.page_urls(SITE_TOOLS, request.url_root)['map'])
    resp = make_response(seo.robots_txt(origin + '/sitemap.xml'))
    resp.mimetype = 'text/plain'
    resp.headers['Cache-Control'] = 'public, max-age=3600'
    return resp


@app.route('/sitemap.xml')
def sitemap_xml():
    """The public pages on this address, each in its three languages. Another name for the map
    (one the tool list doesn't name) answers with the map's sitemap address."""
    urls = seo.page_urls(SITE_TOOLS, request.url_root)
    origin = seo.host_origin(SITE_TOOLS, request.host, request.url_root)
    if origin is None:
        resp = redirect(seo.origin_of(urls['map']) + '/sitemap.xml', code=301)
        resp.autocorrect_location_header = False
        return resp
    resp = make_response(seo.sitemap_xml([u for u in urls.values() if seo.origin_of(u) == origin]))
    resp.mimetype = 'application/xml'
    resp.headers['Cache-Control'] = 'public, max-age=3600'
    return resp


@app.route('/stats')
def stats_page():
    """Serve the historical node stats page (sync history, charts, playback)."""
    return send_page('stats.html')


@app.route('/assets/<path:path>')
def site_asset(path):
    """Serve files of the built pages (404 if missing)."""
    mimetype = 'application/javascript' if path.endswith(('.js', '.mjs')) else None
    return send_from_directory(os.path.join(SITE_DIST, 'assets'), path, mimetype=mimetype)


@app.route('/configurator')
def configurator_page():
    """Serve the built configurator app."""
    return _page(CONFIGURATOR_DIST, 'index.html', seo_key='configurator')


def _configurator_url(fragment: str = '') -> str:
    """/configurator (its own address once its old path answers there, see old_path_target),
    carrying a known ?lang= only; everything else in the query is dropped."""
    lang = request.args.get('lang')
    query = f'?lang={lang}' if lang in COMPANION_LANGS else ''
    target = old_path_target(SITE_TOOLS, 'configurator')
    return f'{target + "/" if target else "/configurator"}{query}{fragment}'


@app.route('/configurator.html')
def configurator_html_redirect():
    """Old bookmarks of the previous configurator page."""
    return redirect(_configurator_url(), code=301)


@app.route('/configurator/')
def configurator_slash_redirect():
    """/configurator/ is the same page; one URL keeps the cache and the app's routes simple."""
    return redirect(_configurator_url(), code=301)


@app.route('/configurator/<path:path>')
def configurator_asset(path):
    """Serve files of the built configurator app (404 if missing)."""
    return send_from_directory(CONFIGURATOR_DIST, path)


COMPANION_LANGS = ('en', 'nl', 'fr')


@app.route('/join', strict_slashes=False)
@app.route('/visit', strict_slashes=False)
def companion_short_link():
    """Short links for locals and visitors: the configurator's Companion page.

    Only a known ?lang= is carried over; everything else in the query is dropped.
    """
    return redirect(_configurator_url('#companion'), code=302)


@app.route('/region-configurator')
def region_configurator_redirect():
    """Redirect legacy region-configurator URL to the configurator."""
    return redirect(_configurator_url(), code=301)


@app.route('/region-configurator.html')
def region_configurator_html_redirect():
    """Redirect legacy static filename to the configurator."""
    return redirect(_configurator_url(), code=301)


@app.route('/device-hub.html')
def device_hub_page():
    """The device hub: the site's tools on other addresses frame it to share the device convention
    with the configurator (src/device-hub.js). Only the listed tools, the map and the extra origins
    of DEVICE_HUB_ORIGINS may frame it; the page names the extra ones for the hub's script."""
    extra = [o for o in HUB_ORIGINS if o not in tool_origins(shown_tools(SITE_TOOLS))]
    if extra:
        with open(os.path.join(PROJECT_ROOT, 'device-hub.html'), encoding='utf-8') as f:
            page = f.read()
        meta = f'<meta name="bemesh-hub-origins" content="{" ".join(extra)}" />'
        page = page.replace('<meta charset="utf-8" />', '<meta charset="utf-8" />\n    ' + meta, 1)
        resp = app.response_class(page, mimetype='text/html')
        resp.headers['Cache-Control'] = 'no-cache'
    else:
        resp = send_from_directory(PROJECT_ROOT, 'device-hub.html')
    ancestors = ' '.join(["'self'"] + tool_origins(shown_tools(SITE_TOOLS)) + extra)
    resp.headers['Content-Security-Policy'] = f"default-src 'self'; frame-ancestors {ancestors}"
    # A tool that isolates itself (COEP require-corp, e.g. for threads in a web app) may still frame it.
    resp.headers['Cross-Origin-Resource-Policy'] = 'cross-origin'
    resp.headers['Cross-Origin-Embedder-Policy'] = 'require-corp'
    return resp


@app.route('/region-map')
def region_map_page():
    """Serve the #BEmesh region codes map page."""
    return send_page('region-map.html')


def _is_public_path(path: str) -> bool:
    """True when ``path`` (relative, already normalised) may be served."""
    if path in STATIC_ROOT_FILES or path.startswith(STATIC_DIRS):
        return True
    if path.startswith('data/'):
        name = path[len('data/'):]
        return '/' not in name and name.endswith(DATA_SUFFIXES)
    return False


@app.route('/<path:path>')
def serve_static(path):
    """Serve allowlisted static files (pages, css/, img/, lib/, src/, data/*.json) with correct MIME types."""
    from werkzeug.exceptions import NotFound
    if '..' in path.split('/') or '\\' in path or not _is_public_path(path):
        raise NotFound()
    if path in SITE_PAGES:
        return send_page(path)
    full_path = os.path.join(PROJECT_ROOT, path)
    if not os.path.isfile(full_path):
        raise NotFound()
    mimetype = None
    if path.endswith('.js') or path.endswith('.mjs'):
        mimetype = 'application/javascript'
    elif path.endswith('.json'):
        mimetype = 'application/json'
    elif path.endswith('.geojson'):
        mimetype = 'application/geo+json'
    elif path.endswith('.ico'):
        mimetype = 'image/x-icon'
    return send_from_directory(PROJECT_ROOT, path, mimetype=mimetype)


if __name__ == '__main__':
    # Ensure database is initialized before starting API
    print("Initializing database...")
    init_database()
    print("Database ready.\n")
    port = int(os.getenv('FLASK_PORT', os.getenv('API_PORT', 8000)))
    host = os.getenv('FLASK_HOST', os.getenv('API_HOST', '0.0.0.0'))
    debug = os.getenv('FLASK_DEBUG', 'False').lower() == 'true'
    
    print(f"Starting RRY-Map-Bot API server on {host}:{port}")
    print(f"API endpoint: http://{host}:{port}/api/v1/belgian-nodes")

    if debug:
        # Flask's own server, with reloading and the debugger: for development only.
        app.run(host=host, port=port, debug=True)
    else:
        # A production server (Waitress: pure Python, no extra system packages).
        from waitress import serve
        serve(app, host=host, port=port, threads=int(os.getenv('API_THREADS', '8')), ident='meshmap')

