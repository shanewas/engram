"""Sync engine. Normative spec: docs/sync-contract.md.

Every entry point returns normally: a sync failure must never block an agent session.
"""
import datetime
import json
import os
import platform
import re
import socket
import subprocess
from pathlib import Path

from . import __version__

DEFAULT_ALLOW = ['index.md', 'projects', 'global', 'inbox', 'archive']
CONF = Path('.engram') / 'sync-paths.conf'
STALE_SECS = 300
NODES = 'nodes'  # per-node heartbeat files, always synced alongside the allowlist
HEARTBEAT_SECS = 6 * 3600
NUDGE_DAYS = 7
MARKER = 'engram:not-a-secret'
# Under pythonw (scheduled task) git would open its own console window and steal focus from fullscreen apps.
NO_WINDOW = 0x08000000 if os.name == 'nt' else 0

SECRET_PATTERNS = [
    (re.compile(r'(?:AKIA|ASIA)[0-9A-Z]{16}'), 'AWS access key'),
    (re.compile(r'gh[pousr]_[A-Za-z0-9]{36}'), 'GitHub token'),
    (re.compile(r'github_pat_[A-Za-z0-9_]{20,}'), 'GitHub fine-grained PAT'),
    (re.compile(r'xox[baprse]-[A-Za-z0-9.-]{10,}|xoxe\.[A-Za-z0-9.-]{10,}'), 'Slack token'),
    (re.compile(r'sk-proj-[A-Za-z0-9_-]{20,}'), 'OpenAI project key'),
    (re.compile(r'sk-[A-Za-z0-9]{20,}'), 'OpenAI-style key'),
    (re.compile(r'sk-ant-[A-Za-z0-9_-]{20,}'), 'Anthropic key'),
    (re.compile(r'[sr]k_(?:live|test)_[A-Za-z0-9]{16,}'), 'Stripe secret key'),
    (re.compile(r'\bSK[0-9a-fA-F]{32}\b'), 'Twilio API key'),
    (re.compile(r'SG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}'), 'SendGrid API key'),
    # Real nkey seeds are S + type letter + 56 base32 chars; 50+ also catches
    # a seed that lost a few characters to a bad copy/paste.
    (re.compile(r'\bS[AOU][A-Z2-7]{50,}\b'), 'NATS nkey seed'),
    (re.compile(r'AIza[0-9A-Za-z_-]{35}'), 'Google API key'),
    (re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----'), 'private key block'),
    (re.compile(r'eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.'), 'JWT'),
    # The lookahead exempts the textbook placeholder (username:password@).
    (re.compile(r'[a-zA-Z][a-zA-Z0-9+.-]*://(?!(?:username|user):(?:password|pass)@)'
                r'[^\s/:@]{1,64}:[^\s/@]{4,}@'), 'URL with embedded password'),
    (re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/-]{12,}={0,2}'), 'Bearer token'),
    # Password-family values are caught from 8 chars (short real passwords);
    # the wider keyword set keeps the 12-char floor, because words like
    # "token" also name ordinary variables in code and prose.
    (re.compile(r'(?i)(?:password|passwd|passphrase)\s*["\']?\s*[:=]\s*["\']?\S{8,}'),
     'generic credential-like string'),
    (re.compile(r'(?i)(?:secret|token|api[_-]?key|apikey|auth[_-]?token|private[_-]?key|bearer)'
                r'\s*["\']?\s*[:=]\s*["\']?\S{12,}'), 'generic credential-like string'),
    # Short keywords (pass, pwd) only count in env/JSON assignment shapes:
    # as bare words they are ordinary English ("regression pass: ...").
    (re.compile(r'(?i)(?:["\']?(?:[A-Za-z0-9]+_)?(?:pass|pwd)["\']?\s*=\s*["\']?\S{8,}'
                r'|["\'](?:pass|pwd)["\']\s*:\s*["\']\S{8,})'), 'generic credential-like string'),
    # A passphrase is a whole value of plain lowercase words and nothing
    # else; prose about passwords contains punctuation or capitals.
    (re.compile(r'(?i)(?:password|passwd|passphrase|pwd)\s*["\']?\s*[:=]\s*["\']?'
                r'(?:[a-z]{3,} ){2,4}[a-z]{3,}["\']?\s*$', re.M), 'generic passphrase-like string'),
]

# A long base64 blob assigned as a value, with the shapes that are public
# by design filtered out in _base64_blob_hit: SSH key fingerprints (they
# follow "SHA256:"), public keys, file content embedded as base64, hex
# digests, and anything containing "/" (URL and file paths).
_BASE64_TOKEN = re.compile(r'(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{32,64}={0,2}(?![A-Za-z0-9+/=])')
_BASE64_PUBLIC = re.compile(r'(?i)pubkey|public[_-]?key|fingerprint|contentbase64')


def _base64_blob_hit(line):
    if _BASE64_PUBLIC.search(line):
        return False
    for m in _BASE64_TOKEN.finditer(line):
        tok = m.group(0).rstrip('=')
        if '/' in tok or re.fullmatch(r'[0-9a-fA-F]+', tok):
            continue
        if not (re.search(r'[A-Z]', tok) and re.search(r'[a-z]', tok)
                and re.search(r'[0-9]', tok)):
            continue
        before = line[:m.start()].rstrip(' \t"\'')
        if 'SHA256' in before.upper()[-12:]:
            continue
        if before and before[-1] in ':=':
            return True
    return False

NOT_CONNECTED = """[engram] NOT CONNECTED: this memory repo has no 'origin' remote, so nothing
syncs to or from your other machines. Facts saved here stay on this machine
only. Fix it once: run `engram init <your-private-repo-url>`."""


def iso_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def age_secs(ts):
    """Seconds since an iso_now() stamp; unparseable counts as infinitely old."""
    try:
        then = datetime.datetime.strptime(ts, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return float('inf')
    return (datetime.datetime.now(datetime.timezone.utc) - then).total_seconds()


def host_name():
    raw = os.environ.get('ENGRAM_HOST') or socket.gethostname() or 'unknown-host'
    return re.sub(r'[^a-z0-9-]', '-', raw.lower())


def load_allowlist(repo):
    conf = Path(repo) / CONF
    out = []
    if conf.is_file():
        for line in conf.read_text(encoding='utf-8', errors='replace').splitlines():
            p = line.split('#', 1)[0].strip()
            if p and not os.path.isabs(p) and not p.startswith('/') and '..' not in p:
                out.append(p.rstrip('/'))
    return out or list(DEFAULT_ALLOW)


def _added_lines(diff_text):
    """(kept, marked) added lines of a diff; marked lines carry MARKER."""
    kept, marked = [], 0
    for l in diff_text.splitlines():
        if l.startswith('+') and not l.startswith('+++'):
            if MARKER in l:
                marked += 1
            else:
                kept.append(l)
    return kept, marked


def count_marked_lines(diff_text):
    """How many added lines the scan skipped because of the marker (F2)."""
    return _added_lines(diff_text)[1]


def scan_secrets(diff_text):
    added, _ = _added_lines(diff_text)
    blob = '\n'.join(added)
    hits = []
    for rx, label in SECRET_PATTERNS:
        if rx.search(blob) and label not in hits:
            hits.append(label)
    # A value wrapped across two diff lines matches neither line alone;
    # scan each pair of consecutive short added lines joined together.
    stripped = [l[1:].strip() for l in added]
    for a, b in zip(stripped, stripped[1:]):
        if len(a) > 200 or len(b) > 200:
            continue
        pair = a + b
        for rx, label in SECRET_PATTERNS:
            if label != 'generic passphrase-like string' \
                    and rx.search(pair) and label not in hits:
                hits.append(label)
    if 'long base64 blob' not in hits and any(_base64_blob_hit(l) for l in added):
        hits.append('long base64 blob')
    return hits


class Sync:
    def __init__(self, repo, out=print, refresh_skills=None, node_info=None):
        self.repo = Path(repo)
        self.git_dir = self.repo / '.git'
        self.out = out
        self.refresh_skills = refresh_skills
        self.node_info = node_info
        self.host = host_name()
        self.last_marked_lines = 0
        self.alert = self.repo / 'ALERT.md'
        self.lock = self.git_dir / 'engram-sync.lock'
        self.lock_ours = False
        self.lock_stamp = None

    # --- git ----------------------------------------------------------------
    def git(self, *args, remote=False):
        cmd = ['git']
        env = dict(os.environ)
        if remote:
            cmd += ['-c', 'credential.interactive=false',
                    '-c', 'http.lowSpeedLimit=1000', '-c', 'http.lowSpeedTime=15']
            env['GIT_TERMINAL_PROMPT'] = '0'
            env['GCM_INTERACTIVE'] = 'never'
            base = self.git('config', '--get', 'core.sshCommand')[1].strip() or 'ssh'
            env['GIT_SSH_COMMAND'] = base + ' -o BatchMode=yes -o ConnectTimeout=10'
        r = subprocess.run(cmd + list(args), cwd=str(self.repo), env=env,
                           stdin=subprocess.DEVNULL, capture_output=True,
                           encoding='utf-8', errors='replace', creationflags=NO_WINDOW)
        return r.returncode, (r.stdout or '') + (r.stderr or '')

    # --- state / lock -------------------------------------------------------
    def set_state(self, ok, reason=''):
        line = ('ok %s' % iso_now()) if ok else ('err %s %s' % (iso_now(), reason))
        try:
            (self.git_dir / 'engram-state').write_text(line + '\n', encoding='utf-8')
        except OSError as e:
            self.out('[engram] could not write sync state: %s' % e)

    def acquire_lock(self):
        stamp = '%d %s\n' % (os.getpid(), iso_now())
        try:
            fd = os.open(str(self.lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = age_secs(self.lock.read_text(encoding='utf-8').split()[1])
                if age == float('inf'):
                    raise ValueError('unparseable lock stamp')
            except (OSError, IndexError, ValueError):
                try:
                    age = datetime.datetime.now(datetime.timezone.utc).timestamp() - self.lock.stat().st_mtime
                except OSError:
                    age = STALE_SECS + 1
            if age <= STALE_SECS:
                return False
            tmp = self.lock.with_name('engram-sync.lock.%d' % os.getpid())
            tmp.write_text(stamp, encoding='utf-8')
            os.replace(str(tmp), str(self.lock))
            self.lock_ours = True
            self.lock_stamp = stamp
            return True
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(stamp)
        self.lock_ours = True
        self.lock_stamp = stamp
        return True

    def release_lock(self):
        if self.lock_ours:
            try:
                if self.lock.read_text(encoding='utf-8') == self.lock_stamp:
                    self.lock.unlink()
            except OSError:
                pass
            self.lock_ours = False
            self.lock_stamp = None

    def self_heal_rebase(self):
        if (self.git_dir / 'rebase-merge').exists() or (self.git_dir / 'rebase-apply').exists():
            self.git('rebase', '--abort')

    # --- outcomes -----------------------------------------------------------
    def print_alert(self):
        if self.alert.is_file():
            self.out(self.alert.read_text(encoding='utf-8', errors='replace').rstrip('\n'))

    def clear_alert(self):
        if self.alert.exists():
            self.alert.unlink()

    def report_offline(self, output):
        first = next((l for l in output.splitlines() if l.strip()), '')
        self.out('[engram] memory did not sync (offline?): %s' % first)

    def conflict_target(self):
        """Pick a safe scratch branch for this node's unpushable commits.

        Reusing ``conflict/<host>`` is only safe when that branch is an ancestor of
        HEAD (i.e. it holds this node's own earlier parked commits, so the new push
        fast-forwards over them). A parked branch from an unresolved earlier ALERT
        is not an ancestor; overwriting it would drop commits that were never
        consolidated, so a timestamped branch is used instead.
        """
        base = 'conflict/%s' % self.host
        rc, out = self.git('ls-remote', '--heads', 'origin', base, remote=True)
        if rc != 0:
            return self.timestamped_branch(base), False
        if not out.strip():
            return base, False
        remote_sha = out.split()[0]
        rc, _ = self.git('fetch', '-q', 'origin', 'refs/heads/' + base, remote=True)
        if rc == 0 and self.git('merge-base', '--is-ancestor', 'FETCH_HEAD', 'HEAD')[0] == 0:
            return base, remote_sha
        return self.timestamped_branch(base), False

    def timestamped_branch(self, base):
        return '%s-%s' % (base, datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ'))

    def escalate(self, reason):
        branch, lease = self.conflict_target()
        args = ['push']
        if lease:
            args.append('--force-with-lease=refs/heads/%s:%s' % (branch, lease))
        args += ['origin', 'HEAD:' + branch]
        rc, out = self.git(*args, remote=True)
        if rc == 0:
            head = ("**Your memory could not sync — but nothing is lost.** This machine's\n"
                    'changes are parked safely on the hub. To fix it, open your agent and\n'
                    'say: "consolidate memory".\n')
            tail = ('This node has commit(s) that could not be merged into origin/main.\n'
                    'They are safe: pushed to the scratch branch `%s` on origin.\n\n'
                    'Action required: run the consolidate skill to merge `%s` into main, '
                    'then delete the branch.\n' % (branch, branch))
        else:
            head = ('**Your memory could not sync, and parking the changes on the hub also\n'
                    'failed — they exist only on this machine right now.** Nothing is\n'
                    'deleted. Check your internet connection / git login, then re-run sync.\n')
            tail = ('This node has commit(s) that could not be merged into origin/main, AND\n'
                    'the fallback push to `%s` also failed:\n\n```\n%s\n```\n\n'
                    'These commits currently exist ONLY on this node. Check connectivity/auth '
                    'and re-run sync.\n' % (branch, out.strip()))
        self.alert.write_text(
            '# Engram sync ALERT\n\n%s\nDetails (for the fix):\n\n- node: %s\n- time: %s\n- reason: %s\n\n%s'
            % (head, self.host, iso_now(), reason, tail), encoding='utf-8')
        self.set_state(False, reason)

    def write_secret_alert(self, labels):
        self.alert.write_text(
            '# Engram sync ALERT\n\n'
            '**Upload stopped: something that looks like a password or key was found\n'
            'in your changes.** Nothing was uploaded and nothing is lost — the change\n'
            'is still in your files, just not synced yet.\n\n'
            'Details (for the fix):\n\n- node: %s\n- time: %s\n'
            '- reason: secret scan matched staged changes; commit refused\n\n'
            'Patterns matched:\n%s\n\n'
            'The change was NOT committed and remains unstaged in your working tree.\n'
            'To fix, open the file and either:\n\n'
            '- remove the secret (real secrets never belong in memory), or\n'
            '- if the line is a false alarm (e.g. already-redacted text), append\n'
            '  `<!-- engram:not-a-secret -->` to that exact line.\n\n'
            'Then re-run: engram sync push.\n'
            'Never work around this scan by committing manually.\n'
            % (self.host, iso_now(), '\n'.join('- ' + l for l in labels)), encoding='utf-8')

    def consolidate_nudge(self):
        log = self.repo / 'archive' / 'consolidate-log.md'
        if not log.is_file():
            return
        dates = re.findall(r'^- (\d{4}-\d{2}-\d{2})', log.read_text(encoding='utf-8', errors='replace'), re.M)
        last = None
        for d in reversed(dates):
            try:
                last = datetime.date.fromisoformat(d)
                break
            except ValueError:
                continue
        if last is None:
            return
        age = (datetime.datetime.now(datetime.timezone.utc).date() - last).days
        if age >= NUDGE_DAYS:
            self.out('[engram] Last memory consolidation was %d days ago — say "consolidate memory" when convenient.' % age)

    # --- steps --------------------------------------------------------------
    def pull_rebase(self):
        """0 = ok, 1 = conflict (aborted), 2 = network/auth failure."""
        rc, out = self.git('pull', '--rebase', '--autostash', remote=True)
        self.pull_output = out
        if rc == 0:
            return 0
        if (self.git_dir / 'rebase-merge').exists() or (self.git_dir / 'rebase-apply').exists():
            self.git('rebase', '--abort')
            return 1
        _, unmerged = self.git('diff', '--name-only', '--diff-filter=U')
        if unmerged.strip():
            return 1
        return 2

    def readonly(self):
        return (self.git_dir / 'engram-readonly').exists()

    def drain(self):
        if self.readonly():
            return
        rc, ahead = self.git('rev-list', '--count', '@{u}..HEAD')
        if rc != 0 or not ahead.strip().isdigit() or int(ahead) == 0:
            return
        rc, out = self.git('push', remote=True)
        if rc != 0:
            self.escalate('pull: draining %s unpushed commit(s) failed: %s' % (ahead.strip(), out.strip()[:200]))

    # --- trust watch (F4) ---------------------------------------------------
    # agents/registry.json is the link trust root and .engram/sync-paths.conf
    # bounds what auto-syncs; both change only by manual commit, so any
    # change arriving on pull is worth a human look. nodes/ changes on
    # nearly every pull (heartbeats), so only changes carried by a
    # non-sync commit count there.
    TRUST_FILES = ('agents/registry.json', '.engram/sync-paths.conf')

    def head_sha(self):
        rc, out = self.git('rev-parse', 'HEAD')
        return out.strip() if rc == 0 else ''

    def trust_changes(self, old_head):
        """Watched-path changes between old_head and HEAD, as report lines."""
        new_head = self.head_sha()
        if not old_head or not new_head or old_head == new_head:
            return []
        rng = '%s..%s' % (old_head, new_head)
        lines = []
        for path in self.TRUST_FILES:
            _, changed = self.git('diff', '--name-only', old_head, new_head, '--', path)
            if changed.strip():
                _, log = self.git('log', '--format=%s', rng, '--', path)
                subject = log.strip().splitlines()[0] if log.strip() else '(no commit)'
                lines.append('%s changed in "%s"' % (path, subject))
        _, log = self.git('log', '--format=%H %s', rng, '--', NODES)
        for entry in log.strip().splitlines():
            if not entry.strip():
                continue
            sha, _, subject = entry.partition(' ')
            if subject.startswith('sync('):
                continue
            _, changed = self.git('diff-tree', '--no-commit-id', '--name-only',
                                   '-r', sha, '--', NODES)
            for path in changed.strip().splitlines():
                if path.strip():
                    lines.append('%s changed in "%s"' % (path.strip(), subject))
        return lines

    def write_trust_alert(self, changes):
        self.alert.write_text(
            '# Engram sync ALERT\n\n'
            '**A trust-setting file changed in memory you just pulled.**\n'
            'Nothing is broken and nothing was blocked — but the agent\n'
            'registry decides whose signatures this machine trusts, and\n'
            'the sync allowlist decides what syncs, so check that you\n'
            'recognise this change before agents act on it.\n\n'
            'Details (for the fix):\n\n- node: %s\n- time: %s\n'
            '- reason: trust watch on pull\n\nChanges:\n%s\n\n'
            'If you recognise the change, delete this file. If not, say\n'
            '"consolidate memory" and investigate before the next sync.\n'
            % (self.host, iso_now(), '\n'.join('- ' + c for c in changes)),
            encoding='utf-8')

    def check_trust(self, old_head):
        changes = self.trust_changes(old_head)
        if changes:
            self.write_trust_alert(changes)
            self.out('[engram] trust watch: %s' % '; '.join(changes))

    def do_pull(self):
        old_head = self.head_sha()
        res = self.pull_rebase()
        if res == 0:
            if self.refresh_skills:
                self.refresh_skills(self.repo)
            self.clear_alert()
            self.set_state(True)
            self.drain()
            self.check_trust(old_head)
            self.consolidate_nudge()
        elif res == 1:
            self.escalate('pull: rebase onto origin/main conflicted')
        else:
            self.set_state(False, 'pull failed: ' + self.pull_output.strip()[:200])
            self.report_offline(self.pull_output)

    def heartbeat(self):
        """Rewrite nodes/<host>.json when this node's facts change or the last one is HEARTBEAT_SECS old."""
        path = self.repo / NODES / (self.host + '.json')
        if path.parent.is_symlink() or path.is_symlink():
            raise OSError('%s is a symlink; refusing to write through it' % path)
        info = {'host': self.host, 'os': '%s %s' % (platform.system(), platform.release()), 'version': __version__}
        if self.node_info:
            info.update(self.node_info())
        try:
            old = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            old = {}
        if not isinstance(old, dict):
            old = {}
        synced, _ = old.pop('synced', ''), old.pop('head', None)
        if old == info and age_secs(synced) < HEARTBEAT_SECS:
            return
        info['synced'] = iso_now()
        info['head'] = self.git('rev-parse', 'HEAD')[1].strip()
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(info, indent=2, sort_keys=True) + '\n', encoding='utf-8')

    def do_push(self):
        old_head = self.head_sha()
        try:
            self.heartbeat()
        except OSError as e:
            self.out('[engram] node heartbeat skipped: %s' % e)
        staged = []
        for p in load_allowlist(self.repo):
            if (self.repo / p).exists():
                self.git('add', '-A', '--', p)
                staged.append(p)
        heartbeat_path = '%s/%s.json' % (NODES, self.host)
        heartbeat_abs = self.repo / heartbeat_path
        if heartbeat_abs.exists() and not heartbeat_abs.is_symlink() and not heartbeat_abs.parent.is_symlink():
            self.git('add', '-A', '--', heartbeat_path)
            staged.append(heartbeat_path)
        _, diff = self.git('diff', '--cached', '-U0', '--text', '--', *staged) if staged else (0, '')
        self.last_marked_lines = count_marked_lines(diff)
        if self.last_marked_lines:
            self.out('[engram] secret scan skipped %d line(s) marked %s'
                     % (self.last_marked_lines, MARKER))
        hits = scan_secrets(diff)
        if hits:
            self.git('reset', '-q', '--', *staged)
            self.write_secret_alert(hits)
            self.set_state(False, 'secret scan hit')
            return
        if staged and self.git('diff', '--cached', '--quiet', '--', *staged)[0] != 0:
            rc, out = self.git('commit', '-q', '-m', 'sync(%s): %s' % (self.host, iso_now()), '--', *staged)
            if rc != 0:
                self.set_state(False, 'push: commit failed: ' + out.strip()[:200])
                return
        res = self.pull_rebase()
        if res == 1:
            self.escalate('push: rebase onto origin/main conflicted')
            return
        if res == 2:
            self.set_state(False, 'push: pull failed: ' + self.pull_output.strip()[:200])
            self.report_offline(self.pull_output)
            return
        rc, out = self.git('push', remote=True)
        if rc != 0:
            self.escalate('push: git push rejected: ' + out.strip()[:200])
            return
        self.clear_alert()
        self.set_state(True)
        self.check_trust(old_head)

    def run(self, mode):
        if not self.git_dir.is_dir():
            self.out('[engram] %s is not a git repo; run `engram init <repo-url>`' % self.repo)
            return
        if mode == 'push' and self.readonly():
            mode = 'pull'
        try:
            if not self.acquire_lock():
                return
        except OSError as e:
            self.out('[engram] could not take sync lock: %s' % e)
            return
        try:
            self.self_heal_rebase()
            if self.git('remote', 'get-url', 'origin')[0] != 0:
                self.out(NOT_CONNECTED)
                self.set_state(False, 'no origin remote configured')
            elif mode == 'push':
                self.do_push()
            else:
                self.do_pull()
            self.print_alert()
        except Exception as e:  # invariant 1: never raise into the agent session
            self.out('[engram] sync %s failed unexpectedly: %r' % (mode, e))
            self.set_state(False, 'unexpected: %r' % e)
        finally:
            self.release_lock()
