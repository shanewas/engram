"""Contract tests for docs/sync-contract.md. Hermetic: temp bare origin + clones, no network."""
import datetime
import os
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from engram_sync.sync import Sync, iso_now


def git(cwd, *args, check=True):
    r = subprocess.run(['git'] + list(args), cwd=str(cwd), capture_output=True, encoding='utf-8', errors='replace')
    if check and r.returncode != 0:
        raise AssertionError('git %s failed: %s' % (' '.join(args), r.stderr))
    return r.stdout.strip()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='engram-test-'))
        self.origin = self.tmp / 'origin.git'
        git(self.tmp, 'init', '-q', '--bare', '-b', 'main', str(self.origin))
        seed = self.tmp / 'seed'
        git(self.tmp, 'clone', '-q', '-c', 'core.autocrlf=false', str(self.origin), str(seed))
        self.ident(seed)
        write(seed / 'index.md', '# index\n')
        write(seed / '.gitattributes', 'inbox/** merge=union\nprojects/** merge=union\n')
        write(seed / '.gitignore', 'ALERT.md\n')
        git(seed, 'add', '-A')
        git(seed, 'commit', '-q', '-m', 'seed')
        git(seed, 'push', '-q', '-u', 'origin', 'main')
        self.a = self.clone('a')
        self.b = self.clone('b')

    def tearDown(self):
        shutil.rmtree(self.tmp, onerror=lambda f, p, e: (os.chmod(p, 0o700), f(p)))

    def ident(self, repo):
        git(repo, 'config', 'user.name', 'test')
        git(repo, 'config', 'user.email', 'test@example.com')
        git(repo, 'config', 'core.autocrlf', 'false')

    def clone(self, name):
        path = self.tmp / name
        git(self.tmp, 'clone', '-q', '-c', 'core.autocrlf=false', str(self.origin), str(path))
        self.ident(path)
        return path

    def sync(self, repo, mode, host='node'):
        out = []
        os.environ['ENGRAM_HOST'] = host
        Sync(repo, out=out.append).run(mode)
        return '\n'.join(out)

    def state(self, repo):
        return (repo / '.git' / 'engram-state').read_text(encoding='utf-8')

    def origin_files(self):
        return git(self.origin, 'ls-tree', '-r', '--name-only', 'main').splitlines()


class TestContract(Base):
    def test_push_then_pull(self):
        write(self.a / 'projects' / 'x.md', '- fact\n')
        self.sync(self.a, 'push')
        self.assertIn('projects/x.md', self.origin_files())
        self.assertTrue(self.state(self.a).startswith('ok '))
        self.assertRegex(git(self.origin, 'log', '-1', '--format=%s', 'main'), r'^sync\(node\): \d{4}-')
        self.sync(self.b, 'pull')
        self.assertTrue((self.b / 'projects' / 'x.md').exists())

    def test_allowlist_blocks_other_paths(self):
        write(self.a / 'scripts' / 'evil.sh', 'x\n')
        write(self.a / 'notes.txt', 'x\n')
        write(self.a / 'inbox' / '2026-01.md', '- ok\n')
        self.sync(self.a, 'push')
        files = self.origin_files()
        self.assertIn('inbox/2026-01.md', files)
        self.assertNotIn('scripts/evil.sh', files)
        self.assertNotIn('notes.txt', files)

    def test_allowlist_deletion_syncs(self):
        write(self.a / 'projects' / 'gone.md', 'x\n')
        self.sync(self.a, 'push')
        (self.a / 'projects' / 'gone.md').unlink()
        self.sync(self.a, 'push')
        self.assertNotIn('projects/gone.md', self.origin_files())

    def test_secret_scan_refuses_and_alerts(self):
        for secret in ('AKIA' + 'ABCDEFGHIJKLMNOP', 'ghp_' + 'a' * 36, '-----BEGIN RSA PRIVATE KEY-----'):
            with self.subTest(secret=secret[:6]):
                write(self.a / 'inbox' / 's.md', '- %s\n' % secret)
                self.sync(self.a, 'push')
                self.assertNotIn('inbox/s.md', self.origin_files())
                self.assertEqual(git(self.a, 'diff', '--cached', '--name-only'), '')
                alert = (self.a / 'ALERT.md').read_text(encoding='utf-8')
                self.assertNotIn(secret, alert)
                self.assertIn('engram:not-a-secret', alert)

    def test_secret_marker_exempts_line(self):
        write(self.a / 'inbox' / 's.md', '- token: cfat_REDACTEDREDACTED <!-- engram:not-a-secret -->\n')
        self.sync(self.a, 'push')
        self.assertIn('inbox/s.md', self.origin_files())
        write(self.a / 'inbox' / 's.md', '- token: cfat_REDACTEDREDACTED <!-- engram:not-a-secret -->\n- token: cfat_REDACTEDREDACTED\n')
        self.sync(self.a, 'push')
        self.assertTrue((self.a / 'ALERT.md').exists())

    def test_union_merge_keeps_both_lines(self):
        write(self.a / 'inbox' / 'm.md', '- base\n')
        self.sync(self.a, 'push')
        self.sync(self.b, 'pull')
        write(self.a / 'inbox' / 'm.md', '- base\n- from a\n')
        write(self.b / 'inbox' / 'm.md', '- base\n- from b\n')
        self.sync(self.a, 'push', host='a')
        self.sync(self.b, 'push', host='b')
        self.assertFalse((self.b / 'ALERT.md').exists())
        merged = git(self.origin, 'show', 'main:inbox/m.md')
        self.assertIn('from a', merged)
        self.assertIn('from b', merged)

    def test_modify_delete_conflict_escalates(self):
        write(self.a / 'projects' / 'p.md', 'v1\n')
        self.sync(self.a, 'push', host='a')
        self.sync(self.b, 'pull', host='b')
        (self.a / 'projects' / 'p.md').unlink()
        self.sync(self.a, 'push', host='a')
        write(self.b / 'projects' / 'p.md', 'v2\n')
        out = self.sync(self.b, 'push', host='b')
        self.assertIn('conflict/b', git(self.origin, 'branch', '--list'))
        self.assertIn('nothing is lost', (self.b / 'ALERT.md').read_text(encoding='utf-8'))
        self.assertIn('Engram sync ALERT', out)
        self.assertTrue(self.state(self.b).startswith('err '))
        self.assertFalse((self.b / '.git' / 'rebase-merge').exists())

    def test_alert_printed_on_pull_and_cleared_on_success(self):
        write(self.a / 'ALERT.md', '# Engram sync ALERT\nstale\n')
        self.sync(self.a, 'pull')
        self.assertFalse((self.a / 'ALERT.md').exists())
        self.sync(self.a, 'pull')
        write(self.a / 'ALERT.md', '# Engram sync ALERT\nstill broken\n')
        git(self.a, 'remote', 'set-url', 'origin', str(self.tmp / 'missing.git'))
        self.assertIn('still broken', self.sync(self.a, 'pull'))

    def test_lock_fresh_blocks_stale_is_stolen(self):
        lock = self.a / '.git' / 'engram-sync.lock'
        write(lock, '1 %s\n' % iso_now())
        write(self.a / 'inbox' / 'l.md', '- x\n')
        self.sync(self.a, 'push')
        self.assertNotIn('inbox/l.md', self.origin_files())
        old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=10)).strftime('%Y-%m-%dT%H:%M:%SZ')
        write(lock, '1 %s\n' % old)
        self.sync(self.a, 'push')
        self.assertIn('inbox/l.md', self.origin_files())
        self.assertFalse(lock.exists())

    def test_lock_fresh_empty_blocks_and_unparseable_old_is_stolen(self):
        lock = self.a / '.git' / 'engram-sync.lock'
        write(lock, '')
        self.assertFalse(Sync(self.a, out=lambda m: None).acquire_lock())
        write(lock, 'garbage\n')
        old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=10)).timestamp()
        os.utime(lock, (old, old))
        s = Sync(self.a, out=lambda m: None)
        self.assertTrue(s.acquire_lock())
        s.release_lock()
        self.assertFalse(lock.exists())

    def test_release_lock_does_not_unlink_replaced_lock(self):
        lock = self.a / '.git' / 'engram-sync.lock'
        s = Sync(self.a, out=lambda m: None)
        self.assertTrue(s.acquire_lock())
        write(lock, '999 %s\n' % iso_now())
        s.release_lock()
        self.assertTrue(lock.exists())

    def test_release_lock_unlinks_own_untouched_lock(self):
        lock = self.a / '.git' / 'engram-sync.lock'
        s = Sync(self.a, out=lambda m: None)
        self.assertTrue(s.acquire_lock())
        s.release_lock()
        self.assertFalse(lock.exists())

    def test_readonly_node_never_pushes(self):
        write(self.a / '.git' / 'engram-readonly', '')
        write(self.a / 'inbox' / 'r.md', '- x\n')
        self.sync(self.a, 'push')
        self.assertNotIn('inbox/r.md', self.origin_files())
        self.assertEqual(git(self.a, 'log', '-1', '--format=%s'), 'seed')

    def test_unreachable_remote_reports_offline(self):
        git(self.a, 'remote', 'set-url', 'origin', str(self.tmp / 'missing.git'))
        out = self.sync(self.a, 'pull')
        self.assertIn('did not sync (offline?)', out)
        self.assertTrue(self.state(self.a).startswith('err '))
        self.assertFalse((self.a / 'ALERT.md').exists())

    def test_not_a_git_repo_returns(self):
        plain = self.tmp / 'plain'
        plain.mkdir()
        self.assertIn('not a git repo', self.sync(plain, 'pull'))

    def test_allowlist_conf_and_unsafe_entries(self):
        write(self.a / '.engram' / 'sync-paths.conf', 'notes/  # mine\n../outside\n/abs\n')
        write(self.a / 'notes' / 'n.md', 'x\n')
        write(self.a / 'inbox' / 'i.md', 'x\n')
        self.sync(self.a, 'push')
        files = self.origin_files()
        self.assertIn('notes/n.md', files)
        self.assertNotIn('inbox/i.md', files)

    def test_no_origin_warns(self):
        git(self.a, 'remote', 'remove', 'origin')
        self.assertIn('NOT CONNECTED', self.sync(self.a, 'push'))
        self.assertIn('no origin remote', self.state(self.a))

    def test_consolidate_nudge(self):
        old = (datetime.date.today() - datetime.timedelta(days=9)).isoformat()
        write(self.a / 'archive' / 'consolidate-log.md', '- %s a\n' % old)
        self.assertIn('consolidat', self.sync(self.a, 'pull'))
        write(self.a / 'archive' / 'consolidate-log.md', '- %s a\n' % datetime.date.today().isoformat())
        self.assertNotIn('consolidat', self.sync(self.a, 'pull'))

    def test_pull_drains_unpushed_commit(self):
        write(self.a / 'inbox' / 'd.md', '- x\n')
        git(self.a, 'add', '-A')
        git(self.a, 'commit', '-q', '-m', 'left behind')
        self.sync(self.a, 'pull')
        self.assertIn('inbox/d.md', self.origin_files())

    def test_remote_guard_keeps_core_sshcommand(self):
        # Repo-local config must not carry executable settings: hardened
        # git wrappers strip alias.* and core.sshCommand from .git/config
        # before git runs, because a repository must not select code to
        # execute. Pass both as caller-supplied config instead — the alias
        # via -c, core.sshCommand via the GIT_CONFIG_* environment, which
        # Sync.git reads back through `git config --get`. The assertion
        # (remote env built from the configured ssh command) is unchanged.
        # The warm-up call lets a wrapper scrub the clone's repo config
        # (core.autocrlf, set by ident()) before the measured call, so its
        # one-time notice cannot land in the captured output.
        git(self.a, 'rev-parse', '--git-dir')
        env = {'GIT_CONFIG_COUNT': '1',
               'GIT_CONFIG_KEY_0': 'core.sshCommand',
               'GIT_CONFIG_VALUE_0': 'myssh -i key'}
        with unittest.mock.patch.dict(os.environ, env):
            rc, out = Sync(self.a).git(
                '-c', 'alias.showssh=!echo "$GIT_SSH_COMMAND|$GIT_TERMINAL_PROMPT|$GCM_INTERACTIVE"',
                'showssh', remote=True)
        self.assertEqual(out.strip(), 'myssh -i key -o BatchMode=yes -o ConnectTimeout=10|0|never')

    def test_conflict_self_heal_aborts_leftover_rebase(self):
        write(self.b / 'index.md', '# from b\n')
        git(self.b, 'commit', '-q', '-am', 'b')
        git(self.b, 'push', '-q')
        write(self.a / 'index.md', '# from a\n')
        git(self.a, 'commit', '-q', '-am', 'a')
        git(self.a, 'pull', '-q', '--rebase', check=False)
        self.assertTrue((self.a / '.git' / 'rebase-merge').exists())
        self.sync(self.a, 'pull')
        self.assertFalse((self.a / '.git' / 'rebase-merge').exists())

    def test_refresh_skills_called_only_on_success(self):
        calls = []
        Sync(self.a, out=lambda m: None, refresh_skills=calls.append).run('pull')
        git(self.a, 'remote', 'set-url', 'origin', str(self.tmp / 'missing.git'))
        Sync(self.a, out=lambda m: None, refresh_skills=calls.append).run('pull')
        self.assertEqual(len(calls), 1)

    def test_push_writes_heartbeat_only_when_changed(self):
        self.sync(self.a, 'push', host='alpha')
        self.assertIn('nodes/alpha.json', self.origin_files())
        commits = git(self.origin, 'rev-list', '--count', 'main')
        self.sync(self.a, 'push', host='alpha')
        self.assertEqual(git(self.origin, 'rev-list', '--count', 'main'), commits)
        Sync(self.a, out=lambda m: None, node_info=lambda: {'agents': ['claude']}).run('push')
        self.assertGreater(int(git(self.origin, 'rev-list', '--count', 'main')), int(commits))


    def test_heartbeat_refuses_symlinked_nodes_dir(self):
        target = self.tmp / 'outside'
        target.mkdir()
        try:
            os.symlink(str(target), str(self.a / 'nodes'), target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks not permitted here')
        out = self.sync(self.a, 'push', host='alpha')
        self.assertIn('heartbeat skipped', out)
        self.assertEqual(list(target.iterdir()), [])

    def test_pre_staged_outside_allowlist_not_committed(self):
        write(self.a / 'notes.txt', 'x\n')
        git(self.a, 'add', '--', 'notes.txt')
        write(self.a / 'inbox' / 'i.md', '- ok\n')
        self.sync(self.a, 'push')
        self.assertNotIn('notes.txt', self.origin_files())
        self.assertIn('inbox/i.md', self.origin_files())
        self.assertEqual(git(self.a, 'diff', '--cached', '--name-only'), 'notes.txt')

    def test_other_node_heartbeat_not_committed(self):
        self.sync(self.b, 'push', host='other')
        self.sync(self.a, 'pull')
        write(self.a / 'nodes' / 'other.json', '{"host": "other", "changed": true}\n')
        self.sync(self.a, 'push', host='a')
        self.assertNotIn('"changed": true', git(self.origin, 'show', 'main:nodes/other.json'))
        self.assertIn('nodes/a.json', self.origin_files())
        self.assertEqual(git(self.a, 'diff', '--name-only', '--', 'nodes/other.json'), 'nodes/other.json')

    def test_pull_rebase_unmerged_without_rebase_is_conflict(self):
        # Constructed directly: a plain merge conflict leaves unmerged entries
        # with no rebase in progress, the state an autostash-apply conflict
        # leaves behind, rather than a full autostash-conflict setup.
        git(self.a, 'checkout', '-q', '-b', 'side')
        write(self.a / 'index.md', '# side\n')
        git(self.a, 'commit', '-q', '-am', 'side')
        git(self.a, 'checkout', '-q', 'main')
        write(self.a / 'index.md', '# main\n')
        git(self.a, 'commit', '-q', '-am', 'main')
        git(self.a, 'merge', 'side', check=False)
        self.assertTrue(git(self.a, 'diff', '--name-only', '--diff-filter=U'))
        self.assertFalse((self.a / '.git' / 'rebase-merge').exists())
        self.assertFalse((self.a / '.git' / 'rebase-apply').exists())
        self.assertEqual(Sync(self.a, out=lambda m: None).pull_rebase(), 1)

    def test_push_with_non_dict_heartbeat_file(self):
        write(self.a / 'nodes' / 'node.json', '[1]\n')
        self.sync(self.a, 'push')
        self.assertIn('nodes/node.json', self.origin_files())
        self.assertTrue(self.state(self.a).startswith('ok '))

    def test_consolidate_nudge_ignores_invalid_date(self):
        old = (datetime.date.today() - datetime.timedelta(days=9)).isoformat()
        write(self.a / 'archive' / 'consolidate-log.md', '- %s a\n- 2026-02-30 x\n' % old)
        out = []
        Sync(self.a, out=out.append).consolidate_nudge()
        self.assertIn('consolidat', '\n'.join(out))

    def test_escalation_never_overwrites_an_unresolved_parked_branch(self):
        park = self.tmp / 'park'
        git(self.tmp, 'clone', '-q', str(self.origin), str(park))
        self.ident(park)
        git(park, 'checkout', '-q', '--orphan', 'parked')
        git(park, 'rm', '-rq', '-f', '--cached', '.')
        write(park / 'note.md', 'parked\n')
        git(park, 'add', '-A')
        git(park, 'commit', '-q', '-m', 'parked')
        git(park, 'push', '-q', 'origin', 'HEAD:conflict/b')
        parked_sha = git(park, 'rev-parse', 'HEAD')

        write(self.a / 'projects' / 'q.md', 'v1\n')
        self.sync(self.a, 'push', host='a')
        self.sync(self.b, 'pull', host='b')
        (self.a / 'projects' / 'q.md').unlink()
        self.sync(self.a, 'push', host='a')
        write(self.b / 'projects' / 'q.md', 'v2\n')
        self.sync(self.b, 'push', host='b')

        branches = git(self.origin, 'branch', '--list', 'conflict/*')
        self.assertRegex(branches, r'conflict/b-\d{8}T\d{6}Z')
        self.assertEqual(git(self.origin, 'rev-parse', 'conflict/b'), parked_sha)
        self.assertIn('conflict/b-', (self.b / 'ALERT.md').read_text(encoding='utf-8'))


class TestScan(unittest.TestCase):
    def scan(self, *lines):
        from engram_sync.sync import scan_secrets
        return scan_secrets('\n'.join('+ ' + l for l in lines))

    def test_current_token_formats_flagged(self):
        cases = [
            'aws_access_key_id = ASIAIOSFODNN7EXAMPLE',
            'tok = github_pat_' + 'aB1_' * 10,
            'key = sk-proj-' + 'xY9' * 16,
            'stripe = sk_live_' + 'aB3d' * 6,
            'stripe = rk_test_' + 'aB3d' * 6,
            'sg = SG.' + 'aB' * 11 + '.' + 'cD' * 21 + 'e',
            'twilio = SK' + 'ab12' * 8,
            'seed: SUABCDEFGHIJKLMNOPQRSTUVWXYZ234567ABCDEFGHIJKLMNOPQRSTUV',
            'db = postgres://engramuser:Sup3rSecretPass@db.internal:5432/engram',
            'Authorization: Bearer abc123def456ghi789jkl012mno345pqr678',
        ]
        for line in cases:
            with self.subTest(line=line[:28]):
                self.assertTrue(self.scan(line), line)

    def test_generic_shapes_flagged(self):
        cases = [
            '{"password": "SixteenCharPass1"}',
            '{"api_key": "abcdefghijklmnop1234"}',
            'password=Ab1!xyz9',
            'password = correct horse battery staple',
            'DB_PASS=Sup3rSecretPass1',
            'private_key: MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKg=',
            'config: U2VjcmV0VmFsdWUxMjM0NTY3ODkwQUJD',
        ]
        for line in cases:
            with self.subTest(line=line[:28]):
                self.assertTrue(self.scan(line), line)

    def test_wrapped_value_flagged(self):
        self.assertTrue(self.scan('token: abcdefgh', 'ijklmnop9999'))

    def test_public_shapes_not_flagged(self):
        cases = [
            'proxy = http://username:password@proxyhost:port',
            'fingerprint SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU',
            '{"signing_pubkey": "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789ABCD"}',
            'Regression pass: the whole suite passed again today',
            '- an ordinary memory fact with no credentials in it',
        ]
        for line in cases:
            with self.subTest(line=line[:28]):
                self.assertEqual(self.scan(line), [], line)

    def test_marker_line_exempt_and_counted(self):
        from engram_sync.sync import count_marked_lines, scan_secrets
        diff = '+ password=<redacted> <!-- engram:not-a-secret -->\n+ - a fact\n'
        self.assertEqual(scan_secrets(diff), [])
        self.assertEqual(count_marked_lines(diff), 1)


class TestTrustWatch(Base):
    def manual_push(self, repo, path, text, subject):
        write(repo / path, text)
        git(repo, 'add', '-A')
        git(repo, 'commit', '-q', '-m', subject)
        git(repo, 'push', '-q')

    def test_registry_change_on_pull_alerts(self):
        self.manual_push(self.b, 'agents/registry.json', '{"agents": []}\n', 'enroll new agent')
        out = self.sync(self.a, 'pull')
        self.assertIn('trust watch', out)
        alert = (self.a / 'ALERT.md').read_text(encoding='utf-8')
        self.assertIn('agents/registry.json', alert)
        self.assertIn('enroll new agent', alert)

    def test_sync_paths_change_on_pull_alerts(self):
        self.manual_push(self.b, '.engram/sync-paths.conf', 'index.md\n', 'widen allowlist')
        self.sync(self.a, 'pull')
        self.assertIn('.engram/sync-paths.conf', (self.a / 'ALERT.md').read_text(encoding='utf-8'))

    def test_manual_nodes_change_on_pull_alerts(self):
        self.manual_push(self.b, 'nodes/beta.json', '{"host": "beta"}\n', 'swap node key')
        self.sync(self.a, 'pull')
        self.assertIn('nodes/beta.json', (self.a / 'ALERT.md').read_text(encoding='utf-8'))

    def test_sync_heartbeat_nodes_change_stays_quiet(self):
        write(self.b / 'inbox' / 'h.md', '- x\n')
        self.sync(self.b, 'push', host='beta')
        self.sync(self.a, 'pull')
        self.assertFalse((self.a / 'ALERT.md').exists())


class TestMarkerReport(Base):
    def test_marked_lines_reported_on_push(self):
        write(self.a / 'inbox' / 'm.md', '- token: cfat_REDACTEDREDACTED <!-- engram:not-a-secret -->\n')
        out = self.sync(self.a, 'push')
        self.assertIn('skipped 1 line(s) marked engram:not-a-secret', out)
        self.assertIn('inbox/m.md', self.origin_files())


class TestStatus(Base):
    def test_status_flags_stale_outdated_and_conflict(self):
        from engram_sync import cli
        self.sync(self.a, 'push', host='alpha')
        write(self.a / 'nodes' / 'beta.json', '{"host": "beta", "os": "Linux 6", "version": "0.9.0", '
                                             '"synced": "2020-01-01T00:00:00Z", "scheduled": true}\n')
        git(self.a, 'push', '-q', 'origin', 'HEAD:conflict/beta')
        out = []
        with unittest.mock.patch.object(cli, 'say', out.append):
            cli.print_status(self.a)
        beta = next(l for l in out if l.startswith('beta'))
        for flag in ('STALE', 'UPDATE', 'CONFLICT'):
            self.assertIn(flag, beta)
        write(self.a / 'nodes' / 'evil.json', '{"host": "evil", "head": "--output=x", "version": "3.0.0"}\n')
        write(self.a / 'nodes' / 'list.json', '[1]\n')
        out.clear()
        with unittest.mock.patch.object(cli, 'say', out.append):
            cli.print_status(self.a)
        self.assertIn('?', next(l for l in out if l.startswith('evil')))
        self.assertFalse((self.a / 'x').exists())
        alpha = next(l for l in out if l.startswith('alpha'))
        self.assertIn(' 0 ', alpha)
        self.assertNotIn('UPDATE', alpha)

    def test_status_tolerates_malformed_node_fields(self):
        from engram_sync import cli
        write(self.a / 'nodes' / 'bad1.json', '{"host": ["x"], "agents": [1]}\n')
        write(self.a / 'nodes' / 'bad2.json', '{"agents": 5}\n')
        out = []
        with unittest.mock.patch.object(cli, 'say', out.append):
            cli.print_status(self.a)
        self.assertTrue(any(l.startswith('?') for l in out))

    def test_status_offline_leaves_remote_state_alone(self):
        from engram_sync import cli
        self.sync(self.a, 'push', host='alpha')
        git(self.a, 'push', '-q', 'origin', 'HEAD:conflict/alpha')
        git(self.a, 'remote', 'set-url', 'origin', str(self.tmp / 'missing.git'))
        before = self.state(self.a)
        out = []
        with unittest.mock.patch.object(cli, 'say', out.append):
            rc = cli.main(['--repo', str(self.a), 'status', '--offline'])
        self.assertEqual(rc, 0)
        # a pull would have written err state; offline must not run one
        self.assertEqual(self.state(self.a), before)
        self.assertFalse(any('CONFLICT' in l for l in out))


if __name__ == '__main__':
    unittest.main()
