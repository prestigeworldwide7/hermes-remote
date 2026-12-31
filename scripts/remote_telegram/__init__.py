"""Private /remote via authenticated gateway sockets or native Telegram updates."""
import contextlib
from functools import lru_cache
import http.client
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import socket
import ssl
import stat
import subprocess
import time
import threading
import traceback
from typing import Any
from urllib.parse import urlsplit

HOME = Path.home() / '.hermes'
PROJECT = Path.home() / 'Projects/desktop-remote'
LOOP = 'http://127.0.0.1:8799'
TELEGRAM = 'https://api.telegram.org'
LABEL = '🖥 Open Mac desktop'
CARD = ('🖥 Your Mac is ready · Tailscale required\n'
        'Open once within 90 s · don’t forward\n'
        'End anytime with /remote stop')
STARTING = '⏳ Connecting to your Mac… Waiting for a verified private link. No need to resend.'
STOPPED = '⏹ Session ended. Remote access is off and old links are dead.'
STOP_FAILED = '⚠️ Could not confirm the remote session stopped. Check the Mac, or run `hermes-remote stop` there.'
NOT_RUNNING = 'No remote session is running. Send /remote to start one.'
USAGE = 'Usage: /remote (open your Mac) · /remote watch · /remote status · /remote stop'
REFUSED = '🔒 No link sent: this command could not be verified as coming from you in a private chat with the bot. (R1)'
OWNER_ERROR = '🔒 No link sent: this chat is not the configured owner chat for this bot. (R2)'
TOPIC_ERROR = '🔒 No link sent: this conversation does not match the verified chat. Try /remote in your main private chat with the bot. (R3)'
CLAIM_ERROR = '⚠️ No link sent: the request could not be reserved safely. Send /remote again. (R4)'
PANEL_ERROR = '⚠️ No link sent: session or content verification failed. Check /remote status before using /remote stop. (R5-SAFETY)'
FAILURES = {
    1: 'The local launcher could not start safely. Check /remote status for a busy or conflicting session. (R5-LOCAL)',
    51: 'Check Tailscale MagicDNS on the Mac. (R5-DNS)',
    52: 'Tailscale HTTPS was unreachable. Check connectivity and try later. (R5-HTTPS)',
    54: 'TLS verification failed. Do not bypass certificate warnings. Check the Mac clock and network. (R5-TLS)',
    55: 'The private route did not serve the verified Mac page. Check /remote status. (R5-ROUTE)',
    56: 'The connection timed out. Check /remote status after the network recovers. (R5-TIMEOUT)',
    57: 'Check Tailscale on the Mac and retry /remote. No public fallback. (R5-CONNECTOR)',
    58: 'The recorded session changed or could not be verified. Check /remote status before stopping it. (R5-STATE)',
}
REJECTED = '⚠️ Telegram rejected the private desktop link. Send /remote again.'
AMBIGUOUS = 'Telegram did not confirm delivery (R8). If no link appears within 90 seconds, send /remote again; the earlier link will have expired.'
NO_ROUTE = '⚠️ No link sent: the Mac could not reach Telegram securely. Send /remote again. (R6)'
NO_RECEIPT = 'The Mac did not get a complete reply from Telegram (R7). If no link appears within 90 seconds, send /remote again.'
DUPLICATE = 'This command was already handled; no second link was sent. If no usable link appears within 90 seconds, send /remote again. (R9)'
ACTIONS = ('', 'watch', 'status', 'stop')
ALIASES = {'end': 'stop', 'off': 'stop', 'kill': 'stop'}
MAX_BODY = 128 * 1024
ISSUING = threading.Lock()
START_TIMEOUT = 90
SEAL = object()  # Not serializable into SessionSource, not taken from message metadata.


def require(ok):
    if not ok:
        raise ValueError('delivery gate failed')


def native_message(raw):
    from telegram import Message  # bundled with the native Telegram gateway adapter
    return isinstance(raw, Message)


def observe(*, event, gateway=None, **_):
    """Pre-auth hook: attest native Telegram provenance ONLY, no I/O or delivery.

    Auth and command policy still run. The registered slash handler must later
    receive the very same source object; replayed/serialized sources lose this seal.
    """
    text = event.text if isinstance(event.text, str) else ''
    if text != '/remote' and not text.startswith('/remote '):
        return
    action = parse_action(text[len('/remote'):])
    if action is None:
        return
    try:
        s, m = event.source, event.raw_message
        require(native_message(m) and not event.internal and event.allow_gateway_control is True and not event.edit_revision)
        require(s.platform.value == 'telegram' and s.chat_type == 'dm' and not s.is_bot
                and not s.delivered_via_upstream_relay and not s.profile_route_rejected and s.profile in (None, 'default'))
        require(m.text == text and m.chat.type == 'private' and m.from_user.is_bot is False
                and not any(getattr(m, key, None) for key in
                ('forward_origin', 'forward_date', 'is_automatic_forward', 'edit_date', 'sender_chat',
                 'via_bot', 'business_connection_id', 'sender_business_bot', 'sender_guest_bot')))
        chat, user, thread, anchor, bot = m.chat.id, m.from_user.id, m.message_thread_id, m.message_id, m.get_bot().id
        if thread is None:
            # Telegram can omit the thread on the first command of a new DM topic.
            # Accept only the native adapter's recorded decision for THIS message;
            # do not consult the latest topic, or trust source.thread_id on its own.
            decided = None
            if gateway is not None:
                adapter = gateway._adapter_for_source(s)
                decided = vars(adapter).get('_topic_follow_decisions', {}).get((str(chat), anchor))
            if decided is None and not s.thread_id and not getattr(m, 'is_topic_message', None):
                pass  # An ordinary private chat with the bot: no topic at all.
            else:
                require(isinstance(decided, str) and re.fullmatch('[1-9][0-9]*', decided) and decided == s.thread_id)
                thread = int(decided)
        else:
            require(m.is_topic_message is True)
        require(all(type(n) is int and n > 0 for n in (chat, user, anchor, bot)))
        require(thread is None or (type(thread) is int and thread > 0))
        require(str(chat) == s.chat_id == str(user) == s.user_id
                and (str(thread) == s.thread_id if thread is not None else not s.thread_id)
                and str(anchor) == s.message_id == event.message_id)
        s._private_remote_receipt = (SEAL, time.monotonic(), s.chat_id, s.thread_id or None, s.message_id, str(bot),
                                     gateway._session_key_for_source(s) if gateway is not None else None, action)
    except Exception:
        return  # Missing raw fields, synthetic event, or unsupported transport: never authorize.


def parse_action(rest):
    """'' | 'status' | 'stop' for an exact, argument-free sub-command; None otherwise."""
    word = rest.strip().lower()
    if rest and not rest.startswith(' '):
        return None
    word = ALIASES.get(word, word)
    return word if word in ACTIONS else None


def config():
    # Values already loaded by the gateway for its transport. No wildcard allowance.
    from gateway.platform_env import getenv
    from hermes_constants import get_hermes_home
    require(Path(get_hermes_home()).resolve() == HOME.resolve())
    return (getenv('TELEGRAM_HOME_CHANNEL'),
            {v.strip() for v in (getenv('TELEGRAM_ALLOWED_USERS') or '').split(',') if v.strip()},
            getenv('TELEGRAM_BOT_TOKEN'))


def bound(chat, thread, session_id, session_key, *, native_key=None):
    if not session_key or (native_key is not None and session_key != native_key):
        return False
    if thread is None:
        # An ordinary private chat has no topic binding. Identity is the native
        # event (owner chat == sender, allowlisted); the independently derived
        # gateway key must still match the one recorded at ingress.
        return bool(native_key) and native_key == session_key
    with contextlib.closing(sqlite3.connect((HOME / 'state.db').as_uri() + '?mode=ro', uri=True)) as db:
        rows = db.execute('SELECT profile_name,user_id,session_id,session_key FROM telegram_dm_topic_bindings '
                          'WHERE chat_id=? AND thread_id=?', (chat, thread)).fetchall()
    if rows:
        return bool(session_id) and rows == [('default',chat,session_id,session_key)]
    # New topic: slash dispatch only looks up an agent session; it never creates it.
    # The authorized native event and the independently derived gateway key must agree.
    return bool(native_key) and native_key == session_key


def private_read(name):
    fd = os.open(PROJECT / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as f:
        st = os.fstat(f.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_nlink == 1 and stat.S_IMODE(st.st_mode) == 0o600)
        data = f.read(MAX_BODY + 1)
        require(len(data) <= MAX_BODY)
        return data


def claim(bot_id, chat, anchor):
    # Empty, owner-only tombstones. The same Telegram update cannot send twice,
    # even across workers/restarts or if the first response was lost.
    directory = HOME / 'runtime/remote-telegram-claims'
    directory.mkdir(mode=0o700, exist_ok=True)
    st = directory.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o700)
    try:
        fd = os.open(directory / f'{bot_id}-{chat}-{anchor}', os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    os.close(fd)
    return True


def landing_bytes():
    return (PROJECT / 'open.html').read_bytes()


@lru_cache(maxsize=1)
def lifecycle():
    # Use the panel's lifecycle implementation without changing gateway sys.path.
    spec = importlib.util.spec_from_file_location('_remote_panel_lifecycle', PROJECT / 'lifecycle.py')
    if spec is None or spec.loader is None:
        raise ImportError('panel lifecycle unavailable')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ensure_started(notify=None):
    api = lifecycle()
    try:
        state = api.read_record(PROJECT / 'state.json')
    except FileNotFoundError:
        pass
    else:
        if not api.all_absent(state):
            return state  # carry this exact observation into any attempted repair
    start_command(notify)


def start_command(notify, *args):
    if notify is not None:
        notify(STARTING)  # cold start: tunnel provisioning can take a while
    # The launcher holds its lifecycle lock and independently checks stale state
    # and port availability. Do not pass Telegram or provider credentials to it.
    #
    subprocess.run([str(PROJECT / 'hermes-remote'), 'start', *args], check=True, timeout=START_TIMEOUT,
                   cwd=PROJECT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   env={'HOME':str(Path.home()), 'PATH':'/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'})


def panel():
    api = lifecycle()
    state = api.read_record(PROJECT / 'state.json')
    base = state['public_url']
    require(isinstance(base, str) and api.TAIL_ORIGIN.fullmatch(base))
    require(type(state['port']) is int and state['port'] == 8799)
    for role in ('pid', 'tunnel_pid'):
        pid = state[role]
        require(type(pid) is int and 1 < pid <= 2**31-1 and api.identity(pid) == state['identities'][role])
    require(state['pid'] != state['tunnel_pid'] and api.owns_listener(state['pid'], state['port']))
    require(api.tail_verified(base, state['port']))
    master = private_read('token.txt').decode('ascii').strip()
    require(re.fullmatch(r'[A-Za-z0-9_-]{43}', master) and master not in base and state['token'] == master)
    return base, master, state['pid'], state['identities']['pid'], state['tunnel_pid'], state['identities']['tunnel_pid']


class NoTelegramRoute(OSError):
    pass


def telegram_connection():
    # Same IPv4 seeds as Hermes' Telegram adapter. Only TCP routing changes;
    # certificate verification, SNI and HTTP Host always use api.telegram.org.
    host = 'api.telegram.org'
    ctx = ssl.create_default_context()
    for target in (host, '149.154.166.110', '149.154.167.220'):
        conn = http.client.HTTPSConnection(host, timeout=3, context=ctx)
        try:
            # No bot credential, invitation or HTTP bytes until one route is verified.
            with socket.create_connection((target, 443), timeout=3) as raw:
                conn.sock = ctx.wrap_socket(raw, server_hostname=host)
            conn.auto_open = False
            conn.sock.settimeout(15)
            return conn
        except OSError:
            conn.close()
    raise NoTelegramRoute() from None


def request(base, path, data=None, *, verify=None):
    """One HTTP request. No proxy, redirect, cookie jar, HTTP replay or logging."""
    u = urlsplit(base)
    cls = http.client.HTTPConnection if base == LOOP else http.client.HTTPSConnection
    conn = telegram_connection() if base == TELEGRAM else cls(u.hostname, u.port, timeout=6)
    try:
        if base == LOOP:
            if verify is None or not callable(verify):
                raise ValueError('missing listener verification')
            conn.connect()  # Pin the socket before checking; send no credential yet.
            conn.auto_open = False  # never replace the verified connection
            verify()
        body = json.dumps(data).encode() if data is not None else None
        conn.request('POST' if body is not None else 'GET', path, body=body,
                     headers={'Content-Type': 'application/json'} if body is not None else {})
        r = conn.getresponse()
        content = r.read(MAX_BODY + 1)
        require(len(content) <= MAX_BODY)
        return r.status, r.headers.get_content_type(), content
    finally:
        conn.close()


class RouteDown(OSError):
    pass


def edge_request(base, path):
    result = request(base, path)
    if 500 <= result[0] < 600:
        raise RouteDown()
    return result


def verify_edge(base):
    status, kind, data = edge_request(base, '/')
    require(status == 401 and kind == 'application/json' and isinstance(json.loads(data), dict))
    status, kind, data = edge_request(base, '/open')
    require(status == 200 and kind == 'text/html' and b'/redeem' in data and data == landing_bytes())


def check_route(base):
    # Only retry credential-free GETs. Never retry a redemption, invitation or send.
    for delay in (0, 1, 2):
        if delay:
            time.sleep(delay)
        try:
            return verify_edge(base)
        except ssl.SSLError:
            raise  # certificate failures must not trigger a provider switch
        except (OSError, http.client.HTTPException):
            if delay == 2:
                raise


def ready_panel(notify):
    previous = ensure_started(notify)
    try:
        if isinstance(previous, dict) and previous.get('repair_pending') is True:
            raise ProcessLookupError()
        snapshot = panel()
    except ProcessLookupError:
        if not isinstance(previous, dict):
            raise
    else:
        try:
            check_route(snapshot[0])
            return snapshot
        except ssl.SSLError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            if not isinstance(previous, dict):
                raise
            if isinstance(exc, socket.gaierror):
                raise
            if not isinstance(exc, RouteDown):
                require(lifecycle().tail_origin() == snapshot[0])
            require(previous.get('public_url') == snapshot[0] and previous.get('tunnel_pid') == snapshot[4])
    # One recovery only. The launcher rechecks generation, roles, token and
    # listener under the same lock used by start, stop and rotation.
    start_command(notify, '--repair', lifecycle().generation(previous))
    snapshot = panel()
    verify_edge(snapshot[0])
    return snapshot


def launch(notify=None, *, watch=False):
    snapshot = ready_panel(notify)
    base, master = snapshot[:2]

    def local(path, payload=None):
        status, kind, data = request(LOOP, path + '?t=' + master, payload, verify=lambda: require(panel() == snapshot))
        require(status == 200 and kind == 'application/json')
        return json.loads(data)

    def owner(response):
        require(response['ok'] is True and 'error' not in response)
        return response['control']['mode']

    human = ('human', 'awaiting_human')
    mode = owner(local('/status'))
    if mode == 'agent' and not watch:
        # Same handoff action as `hermes-remote yield`; the server preserves an
        # awaiting_human prompt under its control lock if ownership changed.
        require(owner(local('/control', {'action':'take_over'})) in human)
        mode = owner(local('/status'))
    require(mode in human or (watch and mode == 'agent'))
    result = local('/launch', {})
    ticket, ttl = result['ticket'], result['expires_in']
    require(isinstance(ticket, str) and re.fullmatch(r'[A-Za-z0-9_-]{32,128}', ticket) and master not in ticket
            and type(ttl) is int and 0 < ttl <= 90)
    return base + '/open#' + ticket


def notice(bot, chat, thread, anchor, text):
    """Best-effort plain status message (no credential in it). Never raises."""
    payload = {'chat_id': chat, 'text': text, 'link_preview_options': {'is_disabled': True},
               'reply_parameters': {'message_id': anchor, 'allow_sending_without_reply': True}}
    if thread is not None:
        payload['message_thread_id'] = thread
    try:
        request(TELEGRAM, '/bot' + bot + '/sendMessage', payload)
    except Exception:
        pass


def no_preview_possible(message):
    """True when the delivered message cannot render a link preview.

    Telegram reports ``link_preview_options`` only when it applied them to
    that message. A card whose text carries no link has nothing to preview,
    so the field is absent from the receipt. An absent field must not be
    read as "previews on", and a present one counts as safe only when
    previews are disabled. An absent field is safe only when the body
    demonstrably carries no link.
    """
    options = message.get('link_preview_options')
    if options is not None:
        return options.get('is_disabled') is True
    if any(entity.get('type') in ('url', 'text_link')
           for entity in (message.get('entities') or [])):
        return False
    return 'http' not in (message.get('text') or '').lower()


def send(bot, chat, thread, anchor, url):
    markup = {'inline_keyboard': [[{'text': LABEL, 'url': url}]]}
    payload = {'chat_id': chat, 'text': CARD, 'reply_markup': markup, 'protect_content': True,
               'link_preview_options': {'is_disabled': True},
               'reply_parameters': {'message_id': anchor, 'allow_sending_without_reply': False}}
    if thread is not None:
        payload['message_thread_id'] = thread
    # Everything after dispatch is ambiguous unless Telegram expressly rejected
    # the request or returned a matching receipt. Never include raw errors.
    try:
        status, kind, data = request(TELEGRAM, '/bot' + bot + '/sendMessage', payload)
    except NoTelegramRoute:
        return NO_ROUTE
    except Exception:
        return NO_RECEIPT
    try:
        require(kind == 'application/json')
        response = json.loads(data)
        if 400 <= status < 500 and response.get('ok') is False and response.get('error_code') == status:
            return REJECTED
        require(status == 200 and response['ok'] is True)
        m = response['result']
        button = m['reply_markup']['inline_keyboard'][0][0]
        require(type(m['message_id']) is int and m['message_id'] > 0 and m['chat']['type'] == 'private'
                and type(m['chat']['id']) is int and m['chat']['id'] == chat
                and (m.get('message_thread_id') is None if thread is None
                     else type(m['message_thread_id']) is int and m['message_thread_id'] == thread)
                and type(m['reply_to_message']['message_id']) is int and m['reply_to_message']['message_id'] == anchor
                and m['text'] == CARD and m['has_protected_content'] is True
                and len(m['reply_markup']['inline_keyboard']) == 1 and len(m['reply_markup']['inline_keyboard'][0]) == 1
                and button['text'] == LABEL and button['url'] == url
                and no_preview_possible(m))
    except Exception:
        return AMBIGUOUS
    return None  # suppress the ordinary gateway response


def failure_text(exc):
    """Map a delivery failure to a stage without exposing any value.

    A stage the panel could not verify is a SAFETY failure: the session may
    not be the one that was observed, so the human is told to check the
    session rather than to simply try again. A launcher that would not start
    is a LOCAL failure. Everything else is named by its own stage code.
    """
    if isinstance(exc, subprocess.CalledProcessError):
        code = exc.returncode
    elif isinstance(exc, ssl.SSLError):
        code = 54
    elif isinstance(exc, socket.gaierror):
        code = 51
    elif isinstance(exc, RouteDown):
        code = 55
    elif isinstance(exc, subprocess.TimeoutExpired):
        code = 56
    elif isinstance(exc, (ProcessLookupError, FileNotFoundError, PermissionError)):
        code = 58
    elif isinstance(exc, (ConnectionError, http.client.HTTPException)):
        code = 52
    elif isinstance(exc, (ValueError, KeyError)):
        # A gate the panel could not verify: the session is not provably the
        # one that was observed.
        return PANEL_ERROR
    else:
        code = 1
    return 'No link sent. ' + FAILURES[code] if code in FAILURES else PANEL_ERROR


def issue(target, watch):
    """Provision the tunnel and deliver the card, off the update lane.

    Verify Tailscale and deliver without blocking the Telegram update lane.
    Returns what the human was told: None when the card was delivered.
    """
    try:
        url = launch(notify=lambda text: notice(*target, text), watch=watch)
        outcome = send(*target, url)
    except Exception as exc:
        outcome = failure_text(exc)
    finally:
        ISSUING.release()
    if outcome:
        notice(*target, outcome)
    return outcome


# Only a server-created AuthorityConnection can enter this task-local scope.
# The original dispatcher still owns parsing, admission, permissions and routing.
from contextvars import ContextVar

_MOBILE: ContextVar[Any] = ContextVar('remote_mobile', default=None)   # replaced by the shared slot on bind
MOBILE_SLOT, MOBILE_BASE = '_remote_mobile_ticket', '_remote_mobile_base'
MOBILE_DENIED = '🔒 Use a new Hermes Mobile chat signed into this Mac over Tailscale, or the private Telegram bot. (M1)'


def bind_mobile(api):
    """Scope each Mobile `/remote` to its authenticated connection. One boundary per process.

    One gateway serves several profiles, and a cloned profile carries its own copy of
    this plugin: a separate module that binds this same process-wide dispatcher. The
    ticket therefore lives on the dispatcher's module, not in whichever copy bound
    last. Otherwise the copy that wraps and the copy whose handler runs disagree and
    every request is refused. The base is found through every earlier boundary, and
    `_remote_original` is not offered: a stale copy that registers later then wraps
    this boundary instead of replacing it.
    """
    global _MOBILE
    slot = getattr(api, MOBILE_SLOT, None)
    if not isinstance(slot, ContextVar):
        slot = ContextVar('remote_mobile', default=None)
        setattr(api, MOBILE_SLOT, slot)
    _MOBILE = slot
    original = api.execute_command
    for _ in range(64):
        inner = getattr(original, MOBILE_BASE, None) or getattr(original, '_remote_original', None)
        if inner is None:
            break
        original = inner

    async def routed(connection, ref, params, *, dispatch=False):
        text = params.get('name' if dispatch else 'command') if isinstance(params, dict) else None
        parts = text.strip().split(None, 1) if isinstance(text, str) else []
        if not parts or parts[0] not in ('remote', '/remote') or params.get('attachments'):
            return await original(connection, ref, params, dispatch=dispatch)
        arg = params.get('arg', '') if dispatch else (parts[1] if len(parts) > 1 else '')
        # Only this invocation's verified handler can populate this return slot.
        link = []
        ticket = [(connection, ref, arg, time.monotonic(), link)]
        token = slot.set(ticket)
        try:
            result = await original(connection, ref, params, dispatch=dispatch)
            if link and await private_reply(connection, ref, *link[0]):
                # A successful private reply is the entire UI. slash.exec permits
                # an empty acknowledgement; command.dispatch requires a type.
                return {'type': 'exec', 'output': ''} if dispatch else {}
            return result
        finally:
            link.clear()
            ticket.clear()
            slot.reset(token)

    setattr(routed, MOBILE_BASE, original)
    api.execute_command = routed


def verify_mobile(connection, ref, source, session_id):
    actor, authority = connection.actor, connection.authority
    require(ref.profile_id == actor.profile_id == authority.profile_id == str(HOME))
    require(session_id and ref.session_id == session_id and authority.sessions[session_id].source is source)
    require(source.platform.value == 'local' and {'session:read','session:operator','session:control'} <= actor.capabilities)
    transport = connection.transport
    identity = transport.auth_identity
    require(identity.get('user_id') and identity.get('provider') not in (None, '', 'session-token'))
    require(identity.get('profile_scope') == 'host' and identity.get('profile_id', ref.profile_id) == ref.profile_id
            and identity.get('instance_id', authority.instance_id) == authority.instance_id)
    ws = transport._ws
    require(ws.scope['type'] == 'websocket' and ws.scope['path'] == '/api/ws')
    h = ws.headers
    require(h.get('x-forwarded-proto') == 'https' and h.get('tailscale-user-login'))
    ts = lifecycle()
    host = urlsplit(ts.tail_origin()).hostname
    require(host and h.get('host') in (host, host + ':443') and h.get('x-forwarded-host') == h.get('host'))
    route = ts.ts_json('serve', 'status')
    key = host + ':443'
    require(route['TCP']['443'] == {'HTTPS': True} and not route.get('AllowFunnel', {}).get(key)
            and route['Web'][key] == {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:9120'}}})
    status = ts.ts_json('status')
    uid = status['Self']['UserID']
    require(uid and h['tailscale-user-login'] == status['User'][str(uid)]['LoginName'])
    ip = h['x-forwarded-for'].split(',')[-1].strip()
    require(any(peer.get('UserID') == uid and peer.get('OS') == 'iOS' and peer.get('Online') is True
                and ip in peer['TailscaleIPs'] for peer in status['Peer'].values()))


async def private_reply(connection, ref, source, url, minted) -> bool:
    """Ephemeral assistant text for one socket. No producer, replay ring or transcript.

    The terminal renderer settles UI state, so never send during an agent turn.
    A command-only viewer can still read the original RPC result. No retry.
    """
    log = logging.getLogger('remote-telegram')
    try:
        sid = ref.session_id
        authority, actor, transport = connection.authority, connection.actor, connection.transport
        live = authority.sessions[sid]
        sub = connection.subscriptions.get(sid)
        def current():
            return bool(sub and not transport.closed and not getattr(authority, 'retired', False)
                        and authority.events.get(actor.transport_id) is transport
                        and connection.subscriptions.get(sid) == sub and live.subscribers.get(sub) == actor
                        and authority.sessions.get(sid) is live and live.source is source
                        and not live.event_stream.execution and time.monotonic() - minted < 85)

        if not current() or authority._handle(ref).execution_state != 'idle':
            log.info('remote mobile: command only (busy or unattached)')
            return False
        text = f'[🖥 Open Mac desktop]({url}) · One use, 90 seconds. End with `/remote stop`.'
        frame = {'jsonrpc': '2.0', 'method': 'event', 'params': {
            'session_id': sid, 'type': 'message.complete', 'payload': {'text': text, 'status': 'complete'}}}
        # Check again inside the socket's send lock. Never use event_stream.publish:
        # that fans the link out to other viewers and retains it for reconnects.
        # The transport returns True even when a stale guard skips the frame:
        # its return value only tells us whether the socket stayed open.
        sent = False
        def guard():
            nonlocal sent
            sent = current()
            return sent

        open_socket = await transport.write_many_if_current_async([frame], guard)
        return bool(open_socket and sent)
    except Exception:
        log.warning('remote mobile: private display unavailable')
        return False


def mobile_command(raw_args, source, session_id):
    try:
        connection, ref, arg, when, link = _MOBILE.get().pop()
        require(0 <= time.monotonic() - when <= 30 and arg == raw_args)
        verify_mobile(connection, ref, source, session_id)
    except Exception as exc:
        # Which gate refused, never what it compared: (M1) alone cannot be diagnosed.
        gate = [f for f in traceback.extract_tb(exc.__traceback__) if f.name in ('mobile_command', 'verify_mobile')][-1]
        logging.getLogger('remote-telegram').info(
            'remote mobile: refused at %s:%d (%s)', gate.name, gate.lineno, type(exc).__name__)
        return MOBILE_DENIED
    action = parse_action(' ' + arg)
    if action is None:
        return USAGE
    if action == 'status':
        return session_status()
    if action == 'stop':
        return stop_session()
    if not ISSUING.acquire(blocking=False):
        return 'Another /remote is connecting. Wait for its reply.'
    try:
        url = launch(watch=action == 'watch')
        origin = 'https://' + connection.transport._ws.headers['host'].removesuffix(':443')
        require(re.fullmatch(re.escape(origin) + r':8443/open#[A-Za-z0-9_-]{32,128}', url))
        link.append((source, url, time.monotonic()))
        return 'Open once within 90 seconds · /remote stop to end access\n' + url
    except Exception as exc:
        return failure_text(exc)
    finally:
        ISSUING.release()


def command(raw_args, *, source: Any = None, session_id='', session_key='', platform=''):
    # Keep sync: GatewayInboundHooksMixin._hm_run_plugin_handler dispatches sync
    # handlers via _run_in_executor_with_context. Never start in the ingress hook.
    if platform == 'local':
        return mobile_command(raw_args, source, session_id)
    refusal = REFUSED
    try:
        proof = vars(source).pop('_private_remote_receipt', None)
        require(platform == 'telegram' and proof and proof[0] is SEAL
                and 0 <= time.monotonic() - proof[1] <= 30)
        _, _, chat, thread, anchor, bot_id, native_key, action = proof
        # The sub-command must be the one sealed from the native update at ingress.
        require(parse_action(' ' + (raw_args or '')) == action)
        require(source.platform.value == platform and source.chat_type == 'dm' and source.profile in (None, 'default')
                and not source.profile_route_rejected and not source.delivered_via_upstream_relay and not source.is_bot
                and source.chat_id == source.user_id == chat and (source.thread_id or None) == thread
                and source.message_id == anchor)
        refusal = OWNER_ERROR
        home, allowed, bot = config()
        require(home == chat and chat in allowed and isinstance(bot, str)
                and re.fullmatch(bot_id + r':[A-Za-z0-9_-]+', bot))
        refusal = TOPIC_ERROR
        require(bound(chat, thread, session_id, session_key, native_key=native_key))
        refusal = CLAIM_ERROR
        if not claim(bot_id, chat, anchor):
            return DUPLICATE
        target = (bot, int(chat), int(thread) if thread is not None else None, int(anchor))
        if action == 'stop':
            return stop_session()
        if action == 'status':
            return session_status()
        refusal = PANEL_ERROR
        if not ISSUING.acquire(blocking=False):
            return 'Another /remote is already connecting. Wait for its reply. (R5-BUSY)'
        try:
            # The worker owns the issuing lock from here: a second /remote
            # must not start a second tunnel while the first is still coming up.
            threading.Thread(target=issue, args=(target, action == 'watch'), daemon=True).start()
        except Exception:
            ISSUING.release()
            raise
        return None  # the worker reports progress and the card on its own
    except Exception as exc:
        if refusal != PANEL_ERROR:
            return refusal
        return failure_text(exc)


def _cli(*args, timeout=60):
    return subprocess.run([str(PROJECT / 'hermes-remote'), *args], timeout=timeout, cwd=PROJECT,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          env={'HOME': str(Path.home()), 'PATH': '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'})


def stop_session():
    """Kill switch from Telegram: server, tunnel and display assertion all stop."""
    try:
        out = _cli('stop')
    except Exception:
        return STOP_FAILED
    if out.returncode != 0:
        return STOP_FAILED
    return NOT_RUNNING if 'no recorded panel' in out.stdout else STOPPED


def session_status():
    try:
        snapshot = panel()
    except FileNotFoundError:
        return NOT_RUNNING
    except Exception:
        return '⚠️ A remote session record exists but could not be verified. Send /remote stop to clear it.'
    base, master = snapshot[:2]
    try:
        verify_edge(base)
    except Exception:
        return '⚠️ Remote link unavailable. Send /remote for automatic recovery or /remote stop to end the session.'
    try:
        status, kind, data = request(LOOP, '/status?t=' + master, verify=lambda: require(panel() == snapshot))
        require(status == 200 and kind == 'application/json')
        info = json.loads(data)
        mode = info['control']['mode']
        minutes = max(0, int(info.get('remaining_s', 0)) // 60)
    except Exception:
        return '⚠️ The remote session is not answering. Send /remote stop, then /remote.'
    who = {'agent': 'the agent', 'human': 'you', 'awaiting_human': 'you (the agent is waiting for you)'}.get(mode, mode)
    paused = info['control'].get('agent_paused')
    fence = '' if mode == 'agent' else (' · agent paused' if paused else ' · ⚠️ agent NOT paused' if paused is False else '')
    return f'🟢 Remote session is live. In control: {who}{fence}. Ends in at most {minutes} min. Send /remote stop to end it now.'


def register(ctx):
    logging.getLogger('remote-telegram').info('registered build=1.5.2 pid=%d', os.getpid())
    try:
        from gateway import session_commands
        bind_mobile(session_commands)
        logging.getLogger('remote-telegram').info('mobile boundary active pid=%d', os.getpid())
    except (ImportError, AttributeError):
        logging.getLogger('remote-telegram').warning('Mobile command boundary unavailable')
    ctx.register_hook('pre_gateway_dispatch', observe)
    ctx.register_command('remote', handler=command,
                         description='Open your Mac · /remote watch · /remote status · /remote stop')
