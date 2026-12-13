#!/usr/bin/python3
"""Sends this Mac's AI plan usage to a team dashboard. Optional; the menu-bar apps never need it.

Reads the same numbers the menu-bar apps show (Claude through Claude Code's login, Codex and Antigravity through
their CLIs, with this repo's own readers) and posts only percentages, reset times and fixed status codes to
POST <url>/api/runner/ai-usage, authenticated with a device token from the Keychain. Logins, tokens, emails and CLI
output never leave this Mac and are never printed. launchd runs it every 30 minutes (see reporter/README.md).

  report_usage.py              read and send once
  report_usage.py --dry-run    read and print the report that would be sent; sends nothing
  report_usage.py --self-test  run the built-in checks
  report_usage.py --check-antigravity-again   clear a stopped Antigravity check (see below)
"""
import datetime, hashlib, importlib.util, json, os, re, subprocess, sys, unicodedata, urllib.error, urllib.request
from pathlib import Path

VERSION = '1.0.0'
REPO = Path(__file__).resolve().parent.parent
SUPPORT = Path.home() / 'Library/Application Support/Claude Usage'
CONFIG = SUPPORT / 'dashboard.json'
ACCOUNTS = SUPPORT / 'accounts.json'
# Antigravity: if agy ever runs /usage as a model turn, checks stop until the user clears this marker, like the app's
# Check Again, so the reporter can never spend the quota it reports.
AGY_HALTED = SUPPORT / 'reporter-antigravity-stopped'

DEFAULT_KEYCHAIN_SERVICE = 'studio.mangosteen.ai-usage-reporter'
KEYCHAIN_ACCOUNTS = {'device': 'device-token', 'client_id': 'cf-access-client-id', 'client_secret': 'cf-access-client-secret'}
SECURITY = '/usr/bin/security'
CLAUDE_USAGE_URL = 'https://api.anthropic.com/api/oauth/usage'
REPORT_PATH = '/api/runner/ai-usage'
TIMEOUT_S = 20
MAX_BODY = 1_000_000
MAX_LIMITS = 12
SECRET = re.compile(r'^[A-Za-z0-9._~+/=-]{1,512}$')
LABEL_EXTRA = set(" ._'()+&-")
KINDS = ('personal', 'shared')


class Failure(Exception):
    """A check that failed, with one of the dashboard's fixed reason codes (never provider or CLI text)."""
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


# ---------------------------------------------------------------- values

def iso(value):
    """A reset time as the dashboard's one format (2026-12-10T16:29:59.729Z), from ISO text or epoch seconds; else None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)) or (isinstance(value, str) and re.fullmatch(r'\d{9,11}(\.\d+)?', value)):
            moment = datetime.datetime.fromtimestamp(float(value), datetime.timezone.utc)
        elif isinstance(value, str):
            text = value.strip().replace('Z', '+00:00')
            # Python 3.9 parses at most 6 fractional digits.
            text = re.sub(r'(\.\d{6})\d+', r'\1', text)
            moment = datetime.datetime.fromisoformat(text)
            if moment.tzinfo is None:
                return None
            moment = moment.astimezone(datetime.timezone.utc)
        else:
            return None
    except (ValueError, OverflowError, OSError):
        return None
    return moment.strftime('%Y-%m-%dT%H:%M:%S.') + '%03dZ' % (moment.microsecond // 1000)


def percent(value):
    """A percentage in 0..100, or None for anything else (never a guessed 0)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
        return None
    return float(value)


def label(text, fallback):
    """A label the dashboard accepts: letters, digits and simple punctuation, at most 40 characters."""
    kept = ''.join(c for c in unicodedata.normalize('NFC', str(text or '')) if c.isalnum() or c in LABEL_EXTRA)
    kept = re.sub(r'\s+', ' ', kept).strip()[:40].strip()
    return kept or fallback


def ok_account(provider, kind, name, limits):
    return {'provider': provider, 'kind': kind, 'label': name, 'status': 'ok', 'reason': None, 'limits': limits[:MAX_LIMITS]}


def failed_account(provider, kind, name, reason):
    return {'provider': provider, 'kind': kind, 'label': name, 'status': 'failed', 'reason': reason, 'limits': []}


def limit(window, scope, used, resets_at):
    return {'window': window, 'scope': scope, 'percent_used': percent(used), 'resets_at': iso(resets_at)}


# ---------------------------------------------------------------- configuration and Keychain

def https_origin(url):
    """The dashboard URL must be an https:// origin: no path, query, credentials or port."""
    m = re.fullmatch(r'https://([a-z0-9-]+(\.[a-z0-9-]+)+)/?', str(url or '').strip().lower())
    return 'https://' + m.group(1) if m else None


def load_config(path=CONFIG):
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        raise SystemExit('No %s. Run reporter/install.sh first.' % path)
    except ValueError:
        raise SystemExit('%s is not valid JSON.' % path)
    if not isinstance(raw, dict):
        raise SystemExit('%s must be a JSON object.' % path)
    url = https_origin(raw.get('url'))
    if not url:
        raise SystemExit('"url" in %s must be an https:// address with nothing after the host.' % path)
    service = raw.get('keychain_service') or DEFAULT_KEYCHAIN_SERVICE
    if not re.fullmatch(r'[a-z0-9.-]{1,64}', service):
        raise SystemExit('"keychain_service" in %s is not a valid name.' % path)
    providers = {}
    for provider, default in (('claude', 'personal'), ('codex', False), ('antigravity', False)):
        value = raw.get(provider, default)
        if value is not False and value not in KINDS:
            raise SystemExit('"%s" in %s must be "personal", "shared" or false.' % (provider, path))
        providers[provider] = value
    labels = raw.get('labels') if isinstance(raw.get('labels'), dict) else {}
    return {'url': url, 'service': service, 'providers': providers, 'labels': labels, 'all_claude_logins': raw.get('all_claude_logins') is True}


def keychain_secret(service, account):
    """A stored token, or None. Read through /usr/bin/security; the value goes to this process only."""
    try:
        done = subprocess.run([SECURITY, 'find-generic-password', '-s', service, '-a', account, '-w'],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = done.stdout.decode('utf-8', 'replace').strip() if done.returncode == 0 else ''
    return value if SECRET.fullmatch(value) else None


# ---------------------------------------------------------------- Claude

def claude_service(config_dir):
    """Claude Code's Keychain item: plus '-' and 8 hex digits of SHA-256 of CLAUDE_CONFIG_DIR when one is set."""
    if not config_dir:
        return 'Claude Code-credentials'
    path = unicodedata.normalize('NFC', os.path.expanduser(config_dir))
    return 'Claude Code-credentials-' + hashlib.sha256(path.encode()).hexdigest()[:8]


def claude_slots(all_logins, path=ACCOUNTS):
    """The default Claude Code login, or with all_logins every login in accounts.json (at most 4). Labels are fixed
    ("Claude Code", "Claude Code 2", ...): the labels and badges people type there are never sent."""
    if not all_logins:
        return [('Claude Code', None)]
    try:
        accounts = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        accounts = None
    if not isinstance(accounts, list) or not accounts:
        return [('Claude Code', None)]
    dirs = [a.get('configDir') or None for a in accounts[:4] if isinstance(a, dict)]
    return [('Claude Code' if i == 0 else 'Claude Code %d' % (i + 1), d) for i, d in enumerate(dirs)] or [('Claude Code', None)]


def claude_login(service):
    try:
        done = subprocess.run([SECURITY, 'find-generic-password', '-s', service, '-a', os.environ.get('USER', ''), '-w'],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        raise Failure('login_required')
    if done.returncode != 0:
        raise Failure('login_required')
    text = done.stdout.decode('utf-8', 'replace').strip()
    try:
        if not text.startswith('{'):
            text = bytes.fromhex(text).decode('utf-8')   # `security -w` prints non-printable data as hex
        oauth = json.loads(text)['claudeAiOauth']
        token, expires = oauth['accessToken'], oauth.get('expiresAt')
    except (ValueError, KeyError, TypeError):
        raise Failure('login_required')
    if not isinstance(token, str) or not token:
        raise Failure('login_required')
    if isinstance(expires, (int, float)) and expires / 1000 <= datetime.datetime.now(datetime.timezone.utc).timestamp():
        raise Failure('login_expired')   # the menu-bar app or Claude Code renews it; nothing is renewed here
    return token


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None   # a redirect is answered as an error, never followed


OPENER = urllib.request.build_opener(NoRedirect)
HTTP_REASON = {401: 'login_expired', 403: 'access_denied', 429: 'rate_limited'}


def get_json(url, headers):
    request = urllib.request.Request(url, headers=dict(headers, **{'Accept': 'application/json', 'User-Agent': 'ai-usage-reporter/' + VERSION}))
    try:
        with OPENER.open(request, timeout=TIMEOUT_S) as response:
            body = response.read(MAX_BODY + 1)
    except urllib.error.HTTPError as e:
        raise Failure(HTTP_REASON.get(e.code, 'endpoint_unavailable'))
    except TimeoutError:
        raise Failure('timeout')
    except (urllib.error.URLError, OSError) as e:
        raise Failure('timeout' if 'timed out' in str(getattr(e, 'reason', e)) else 'network_error')
    if len(body) > MAX_BODY:
        raise Failure('unexpected_output')
    try:
        return json.loads(body)
    except ValueError:
        raise Failure('unexpected_output')


def claude_limits(body):
    """5-hour and weekly use of the plan, plus weekly limits per model (Claude's own 'weekly_scoped' entries)."""
    if not isinstance(body, dict) or 'five_hour' not in body or 'seven_day' not in body:
        raise Failure('unexpected_output')
    limits = []
    for window in ('five_hour', 'seven_day'):
        w = body.get(window)
        if isinstance(w, dict):
            limits.append(limit(window, None, w.get('utilization'), w.get('resets_at')))
    scoped = [e for e in body.get('limits') or [] if isinstance(e, dict) and e.get('kind') == 'weekly_scoped']
    for e in scoped:
        model = ((e.get('scope') or {}).get('model') or {}).get('display_name')
        name = label(model, '')
        if name and not any(l['scope'] == name for l in limits):
            limits.append(limit('seven_day', name, e.get('percent'), e.get('resets_at')))
    return limits


def claude_account(kind, name, config_dir):
    try:
        token = claude_login(claude_service(config_dir))
        body = get_json(CLAUDE_USAGE_URL, {'Authorization': 'Bearer ' + token, 'anthropic-beta': 'oauth-2025-04-20'})
        return ok_account('claude', kind, name, claude_limits(body))
    except Failure as f:
        return failed_account('claude', kind, name, f.reason)


# ---------------------------------------------------------------- Codex and Antigravity (this repo's readers)

def load_reader(folder):
    spec = importlib.util.spec_from_file_location(folder.replace('-', '_') + '_reader', str(REPO / folder / 'read_usage.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def reason_from_message(message):
    """The readers' messages are fixed English sentences; map them to the dashboard's codes."""
    m = str(message).lower()
    for needle, reason in (('install', 'cli_missing'), ('too old', 'cli_outdated'), ('timed out', 'timeout'), ('did not answer', 'timeout'),
                           ('did not respond', 'timeout'), ('sign in', 'login_required'), ('sign-in', 'login_required')):
        if needle in m:
            return reason
    return 'unexpected_output'


def windows_to_limits(result, scope=None):
    out = []
    for window in ('five_hour', 'seven_day'):
        w = result.get(window) if isinstance(result, dict) else None
        if isinstance(w, dict):
            out.append(limit(window, scope, w.get('utilization'), w.get('resets_at')))
    return out


def codex_account(kind, name):
    try:
        return ok_account('codex', kind, name, windows_to_limits(load_reader('codex-usage').fetch()))
    except RuntimeError as e:
        return failed_account('codex', kind, name, reason_from_message(e))
    except Exception:
        return failed_account('codex', kind, name, 'unexpected_output')


def antigravity_account(kind, name):
    if AGY_HALTED.exists():
        return failed_account('antigravity', kind, name, 'check_halted')
    try:
        reader = load_reader('antigravity-usage')
    except Exception:
        return failed_account('antigravity', kind, name, 'unexpected_output')
    try:
        groups = reader.fetch().get('groups') or []
    except reader.Halt:
        AGY_HALTED.parent.mkdir(parents=True, exist_ok=True)
        AGY_HALTED.touch(mode=0o600)
        return failed_account('antigravity', kind, name, 'check_halted')
    except RuntimeError as e:
        return failed_account('antigravity', kind, name, reason_from_message(e))
    except Exception:
        return failed_account('antigravity', kind, name, 'unexpected_output')
    limits = []
    for g in groups:
        limits += windows_to_limits(g, label(g.get('name'), 'Models'))
    return ok_account('antigravity', kind, name, limits)


# ---------------------------------------------------------------- report

def build_report(config):
    accounts = []
    p, labels = config['providers'], config['labels']
    if p['claude']:
        for name, config_dir in claude_slots(config.get('all_claude_logins', False)):
            accounts.append(claude_account(p['claude'], name, config_dir))
    if p['codex']:
        accounts.append(codex_account(p['codex'], label(labels.get('codex'), 'ChatGPT')))
    if p['antigravity']:
        accounts.append(antigravity_account(p['antigravity'], label(labels.get('antigravity'), 'Antigravity')))
    return {'reporter_version': VERSION, 'accounts': accounts}


def send(config, report):
    token = keychain_secret(config['service'], KEYCHAIN_ACCOUNTS['device'])
    if not token:
        raise SystemExit('No device token in the Keychain (service %s). Run reporter/install.sh.' % config['service'])
    headers = {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json', 'Accept': 'application/json',
               'User-Agent': 'ai-usage-reporter/' + VERSION}
    client_id = keychain_secret(config['service'], KEYCHAIN_ACCOUNTS['client_id'])
    client_secret = keychain_secret(config['service'], KEYCHAIN_ACCOUNTS['client_secret'])
    if client_id and client_secret:
        headers.update({'CF-Access-Client-Id': client_id, 'CF-Access-Client-Secret': client_secret})
    request = urllib.request.Request(config['url'] + REPORT_PATH, data=json.dumps(report).encode(), headers=headers, method='POST')
    try:
        with OPENER.open(request, timeout=TIMEOUT_S) as response:
            return response.status
    except urllib.error.HTTPError as e:
        hint = {401: 'the device token was refused (revoked, pending or wrong)', 302: 'Cloudflare Access sent a login redirect (Access service token missing or wrong)',
                400: 'the dashboard refused the report format', 403: 'the request was refused', 429: 'too many reports this hour'}.get(e.code, 'the dashboard answered an error')
        raise SystemExit('Report not sent: HTTP %d, %s.' % (e.code, hint))
    except (urllib.error.URLError, OSError):
        raise SystemExit('Report not sent: the dashboard could not be reached.')


def summary(report):
    parts = []
    for a in report['accounts']:
        parts.append('%s/%s %s' % (a['provider'], a['label'], 'ok' if a['status'] == 'ok' else a['reason']))
    return ', '.join(parts)


# ---------------------------------------------------------------- self-test

def self_test():
    assert iso('2026-12-10T16:29:59.729272+00:00') == '2026-12-10T16:29:59.729Z'
    assert iso('2026-12-10T16:29:59Z') == '2026-12-10T16:29:59.000Z'
    assert iso(1767225600) == '2026-01-01T00:00:00.000Z' and iso('1767225600') == '2026-01-01T00:00:00.000Z'
    assert iso('2026-12-10T16:29:59') is None and iso('soon') is None and iso(True) is None and iso(None) is None
    assert percent(12) == 12.0 and percent(101) is None and percent(-1) is None and percent(True) is None and percent('5') is None
    assert label('Work account (default Claude Code login)', 'x') == 'Work account (default Claude Code login)'
    assert label('<b>hi</b>', 'x') == 'bhib' and label('', 'Claude Code') == 'Claude Code' and len(label('a' * 80, 'x')) == 40
    assert https_origin('https://growth.example.com') == 'https://growth.example.com' == https_origin('https://growth.example.com/')
    for bad in ('http://growth.example.com', 'https://growth.example.com/api', 'https://u:p@growth.example.com', 'https://growth.example.com:8443', 'https://localhost'):
        assert https_origin(bad) is None, bad
    assert claude_slots(False) == [('Claude Code', None)]
    assert claude_service(None) == 'Claude Code-credentials'
    assert re.fullmatch(r'Claude Code-credentials-[0-9a-f]{8}', claude_service('~/.claude-second'))
    body = {'five_hour': {'utilization': 12.0, 'resets_at': '2026-12-10T16:29:59.729272+00:00'}, 'seven_day': {'utilization': 9.0, 'resets_at': None},
            'limits': [{'kind': 'session', 'percent': 12}, {'kind': 'weekly_scoped', 'percent': 2, 'resets_at': '2026-12-16T07:59:59.729519+00:00',
                                                            'scope': {'model': {'display_name': 'Fable'}}}]}
    assert claude_limits(body) == [
        {'window': 'five_hour', 'scope': None, 'percent_used': 12.0, 'resets_at': '2026-12-10T16:29:59.729Z'},
        {'window': 'seven_day', 'scope': None, 'percent_used': 9.0, 'resets_at': None},
        {'window': 'seven_day', 'scope': 'Fable', 'percent_used': 2.0, 'resets_at': '2026-12-16T07:59:59.729Z'},
    ]
    assert claude_limits({'five_hour': None, 'seven_day': None}) == []
    try:
        claude_limits({}); raise AssertionError('schema drift accepted')
    except Failure as f:
        assert f.reason == 'unexpected_output'
    assert reason_from_message('Install Codex CLI and sign in using codex login.') == 'cli_missing'
    assert reason_from_message('agy 1.2.0 is too old; run agy update') == 'cli_outdated'
    assert reason_from_message('Codex usage request timed out.') == 'timeout'
    assert reason_from_message('No Antigravity quota returned. Run agy in Terminal to sign in.') == 'login_required'
    assert reason_from_message('Unexpected usage value.') == 'unexpected_output'
    assert windows_to_limits({'five_hour': {'utilization': 31.0, 'resets_at': '1767225600'}, 'seven_day': None}, 'Gemini models') == [
        {'window': 'five_hour', 'scope': 'Gemini models', 'percent_used': 31.0, 'resets_at': '2026-01-01T00:00:00.000Z'}]
    assert failed_account('codex', 'shared', 'ChatGPT', 'timeout')['limits'] == []
    report = {'reporter_version': VERSION, 'accounts': [ok_account('claude', 'personal', 'Claude Code', [])]}
    assert summary(report) == 'claude/Claude Code ok'
    assert 'Bearer' not in json.dumps(report)


if __name__ == '__main__':
    args = set(sys.argv[1:])
    if '--self-test' in args:
        self_test(); print('ok'); sys.exit(0)
    if '--check-antigravity-again' in args:
        AGY_HALTED.unlink(missing_ok=True)
        print('Antigravity checks will run again.'); sys.exit(0)
    cfg = load_config()
    rep = build_report(cfg)
    if not rep['accounts']:
        raise SystemExit('Nothing to report: every provider is off in %s.' % CONFIG)
    if '--dry-run' in args:
        print(json.dumps(rep, indent=2)); sys.exit(0)
    status = send(cfg, rep)
    print('%s sent (HTTP %d): %s' % (datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC'), status, summary(rep)))
