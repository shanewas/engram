"""Connect agent harnesses to the memory repo: skills, instruction block, hooks."""
import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

BEGIN = '<!-- engram-sync:begin -->'
END = '<!-- engram-sync:end -->'
OWNED = '.engram-sync'  # marker file inside every skill dir this tool copied
REPO_SKILLS = '.engram-repo-skills'  # harness-root marker: this harness opted into repo skills
PKG_SKILLS = Path(__file__).parent / 'skills'


def home():
    return Path(os.environ.get('ENGRAM_USER_HOME') or Path.home())


def codex_home():
    return Path(os.environ['CODEX_HOME']) if os.environ.get('CODEX_HOME') else home() / '.codex'


def registry():
    h = home()
    return {
        'claude': {'name': 'Claude Code', 'bins': ['claude'], 'root': h / '.claude',
                   'skills': h / '.claude' / 'skills', 'memory': h / '.claude' / 'CLAUDE.md',
                   'import': True, 'settings': h / '.claude' / 'settings.json'},
        'codex': {'name': 'Codex', 'bins': ['codex'], 'root': codex_home(),
                  'skills': codex_home() / 'skills', 'memory': codex_home() / 'AGENTS.md'},
        # OpenCode reads ~/.claude/CLAUDE.md only while its own AGENTS.md is absent, so
        # creating that file would silently drop the user's Claude rules from OpenCode.
        'opencode': {'name': 'OpenCode', 'bins': ['opencode'], 'root': h / '.config' / 'opencode',
                     'skills': h / '.config' / 'opencode' / 'skills',
                     'memory': h / '.config' / 'opencode' / 'AGENTS.md', 'memory_if_exists': True},
        'antigravity': {'name': 'Antigravity', 'bins': ['agy'], 'root': h / '.gemini',
                        'skills': h / '.gemini' / 'config' / 'skills',
                        'memory': h / '.gemini' / 'rules' / 'engram.md'},
        'muse': {'name': 'Muse', 'bins': ['muse'], 'root': h / '.config' / 'muse',
                 'skills': h / '.config' / 'muse' / 'skills', 'memory': None},
        # DSH (DeepSeek Harness) loads ~/.dsh/AGENTS.md whole, so there is no @import
        # line, and it has no session hooks: the 30-minute background sync is the
        # only pull/push trigger. ~/.dsh/skills is a scanned skill root.
        'dsh': {'name': 'DeepSeek Harness', 'bins': ['dsh'], 'root': h / '.dsh',
                'skills': h / '.dsh' / 'skills', 'memory': h / '.dsh' / 'AGENTS.md',
                # DSH prefers ~/.dsh/skills over the curated ~/.agents/skills, so a
                # full repo-skill copy here shadows that curated set. Copy repo skills
                # only when the user asks with --repo-skills.
                'repo_skills_default': False},
    }


def detected(spec):
    return spec['root'].is_dir() or any(shutil.which(b) for b in spec['bins'])


def fwd(path):
    return str(path).replace('\\', '/')


def engram_cmd(repo, verb):
    return '"%s" -m engram_sync --repo "%s" %s' % (fwd(sys.executable), fwd(repo), verb)


def _write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.', suffix='.tmp')
    try:
        if path.exists():
            os.chmod(tmp, stat.S_IMODE(path.stat().st_mode))
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- instruction block --------------------------------------------------------

def block(repo, with_import):
    lines = [BEGIN, '# Engram memory', '',
             'Shared cross-machine memory lives in `%s`. Read `%s/index.md` at the start of '
             'every session and follow it. Save durable facts with the `engram-remember` skill. '
             'Never store secrets there.' % (fwd(repo), fwd(repo))]
    if with_import:
        lines += ['', '@%s/index.md' % fwd(repo)]
    return '\n'.join(lines + [END]) + '\n'


def upsert_block(path, text):
    old = path.read_text(encoding='utf-8') if path.exists() else ''
    begin = old.find(BEGIN)
    end = old.find(END, begin + len(BEGIN)) if begin >= 0 else -1
    if end >= 0:
        new = old[:begin] + text.rstrip('\n') + old[end + len(END):]
    else:
        new = old + ('\n' if old and not old.endswith('\n') else '') + ('\n' if old else '') + text
    if new != old:
        _write_text(path, new)


def remove_block(path):
    if not path or not path.exists():
        return
    old = path.read_text(encoding='utf-8')
    begin = old.find(BEGIN)
    end = old.find(END, begin + len(BEGIN)) if begin >= 0 else -1
    if end < 0:
        return
    head, rest = old[:begin], old[end + len(END):]
    new = (head.rstrip('\n') + '\n' + rest.lstrip('\n')).lstrip('\n')
    _write_text(path, new)


def has_block(path):
    return bool(path) and path.exists() and BEGIN in path.read_text(encoding='utf-8', errors='replace')


# --- skills -------------------------------------------------------------------

def skill_sources(repo, include_repo=True):
    # later roots win on a name clash; .claude/skills is the pre-package repo layout
    return _scan([PKG_SKILLS] + (repo_skill_roots(repo) if include_repo else []))


def repo_skill_roots(repo):
    return [Path(repo) / 'skills', Path(repo) / '.claude' / 'skills']


def repo_skill_sources(repo):
    """The memory repo's own skills, ignoring the bundled harness skills."""
    return _scan(repo_skill_roots(repo))


def _scan(roots):
    out = {}
    for root in roots:
        if root.is_dir():
            for d in sorted(root.iterdir()):
                if (d / 'SKILL.md').is_file():
                    out[d.name] = d
    return out


def copy_skills(repo, dest_root, out=print, adopt=False, include_repo=True):
    """Copy skills as real dirs. Replaces a dir this tool did not create only when adopt is set.

    Returns the names copied, in ascending order. With include_repo false, managed
    skills that only the memory repo provided are removed rather than re-copied.
    """
    dest_root.mkdir(parents=True, exist_ok=True)
    sources = skill_sources(repo, include_repo)
    copied = []
    for name, src in sources.items():
        dest = dest_root / name
        foreign = dest.is_symlink() or (dest.exists() and not (dest / OWNED).exists())
        if foreign and not adopt:
            out('[engram] skip skill %s: %s exists and is not managed by engram-sync (use --adopt)' % (name, dest))
            continue
        tmp = Path(tempfile.mkdtemp(dir=dest_root, prefix='.%s.tmp-' % name))
        tmp.rmdir()
        try:
            shutil.copytree(src, tmp, ignore=shutil.ignore_patterns('__pycache__', '.git'))
            (tmp / OWNED).write_text('managed by engram-sync; edits here are overwritten\n', encoding='utf-8')
        except BaseException:
            if tmp.is_symlink() or tmp.is_file():
                tmp.unlink()
            elif tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
            raise
        if dest.is_symlink():
            dest.unlink()
        elif dest.exists():
            rmtree(dest)
        os.replace(tmp, dest)
        copied.append(name)
    repo_only = set(repo_skill_sources(repo)) - set(sources) if not include_repo else set()
    for d in sorted(dest_root.iterdir()):
        if d.name not in sources and (d / OWNED).exists():
            if d.name in repo_only:
                out('[engram] remove repo skill %s: not copied without --repo-skills' % d.name)
            else:
                out('[engram] remove stale skill %s: no longer provided' % d.name)
            rmtree(d)
    return copied


def remove_skills(dest_root):
    if not dest_root.is_dir():
        return
    for d in dest_root.iterdir():
        if (d / OWNED).exists():
            rmtree(d)


def rmtree(path):
    # Windows refuses to unlink read-only files, e.g. git pack files copied in by older versions.
    def writable(func, p, _):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=writable)
    else:
        shutil.rmtree(path, onerror=writable)


# --- Claude Code hooks ----------------------------------------------------------

def _is_engram_hook(cmd):
    # second clause matches the pre-package sync.sh / sync.ps1 hooks so connect replaces them
    return 'engram_sync' in cmd or ('engram' in cmd and ('sync.sh' in cmd or 'sync.ps1' in cmd))


def _bad_settings(path, detail):
    return ValueError('invalid settings file %s: %s' % (path, detail))


def _load_settings(path):
    if not path.exists():
        return {}
    try:
        settings = json.loads(path.read_text(encoding='utf-8-sig') or '{}')
    except json.JSONDecodeError as e:
        raise _bad_settings(path, e) from e
    if not isinstance(settings, dict):
        raise _bad_settings(path, 'top level must be a JSON object')
    return settings


def set_claude_hooks(spec, repo, enable):
    path = spec['settings']
    settings = _load_settings(path)
    hooks = settings.setdefault('hooks', {})
    if not isinstance(hooks, dict):
        raise _bad_settings(path, 'hooks must be an object')
    for event in ('SessionStart', 'SessionEnd'):
        if not isinstance(hooks.get(event, []), list):
            raise _bad_settings(path, 'hooks.%s must be a list' % event)
        groups = []
        for g in hooks.get(event, []):
            if not isinstance(g, dict) or not isinstance(g.get('hooks', []), list):
                raise _bad_settings(path, 'hooks.%s entries must be objects with a hooks list' % event)
            if any(not isinstance(x, dict) for x in g.get('hooks', [])):
                raise _bad_settings(path, 'hooks.%s entries must be objects' % event)
            kept = [h for h in g.get('hooks', []) if not _is_engram_hook(h.get('command', ''))]
            if kept:
                groups.append(dict(g, hooks=kept))
        if enable:
            verb, timeout = ('sync pull', 20) if event == 'SessionStart' else ('sync push --detach', 10)
            groups.append({'matcher': '*', 'hooks': [
                {'type': 'command', 'command': engram_cmd(repo, verb), 'timeout': timeout}]})
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    if not hooks:
        settings.pop('hooks', None)
    _write_text(path, json.dumps(settings, indent=2, ensure_ascii=False) + '\n')


def has_claude_hooks(spec):
    try:
        hooks = _load_settings(spec['settings']).get('hooks', {})
    except (ValueError, AttributeError, TypeError):
        return False
    if not isinstance(hooks, dict):
        return False
    try:
        return all(any('engram_sync' in h.get('command', '') for g in hooks.get(e, []) for h in g.get('hooks', []))
                   for e in ('SessionStart', 'SessionEnd'))
    except (AttributeError, TypeError):
        return False


# --- connect / disconnect ---------------------------------------------------------

def repo_skills_opted_in(spec):
    """True when this harness should receive the memory repo's own skills."""
    if 'repo_skills_default' not in spec:
        return True
    return (spec['root'] / REPO_SKILLS).exists()


def connect(hid, repo, out=print, adopt=False, skills_only=False, repo_skills=None):
    spec = registry()[hid]
    include_repo = spec.get('repo_skills_default', True) if repo_skills is None else repo_skills
    copied = copy_skills(repo, spec['skills'], out, adopt, include_repo=include_repo)
    if 'repo_skills_default' in spec:
        marker = spec['root'] / REPO_SKILLS
        if include_repo:
            _write_text(marker, 'engram-sync: repo skills opted in with --repo-skills\n')
        elif marker.exists():
            marker.unlink()
        # say exactly what was copied and where: DSH scans this root, so the user has to
        # know which skills now win over another curated skill folder.
        for name in copied:
            out('[engram] copied skill %s -> %s' % (name, spec['skills'] / name))
        repo_names = repo_skill_sources(repo)
        if include_repo:
            out('[engram] repo skills copied (--repo-skills): %d from %s'
                % (sum(1 for name in copied if name in repo_names), Path(repo) / 'skills'))
        else:
            out('[engram] repo skills NOT copied: %d in %s; pass --repo-skills to copy them'
                % (len(repo_names), Path(repo) / 'skills'))
    if skills_only:
        out('[engram] connected %s (skills only)' % spec['name'])
        return
    mem = spec.get('memory')
    if mem and (mem.exists() or not spec.get('memory_if_exists')):
        upsert_block(mem, block(repo, spec.get('import', False)))
    if hid == 'claude':
        set_claude_hooks(spec, repo, True)
    out('[engram] connected %s' % spec['name'])


def disconnect(hid, repo, out=print):
    spec = registry()[hid]
    remove_skills(spec['skills'])
    remove_block(spec.get('memory'))
    if hid == 'claude' and spec['settings'].exists():
        set_claude_hooks(spec, repo, False)
    out('[engram] disconnected %s' % spec['name'])


def is_connected(hid):
    spec = registry()[hid]
    skills_ok = (spec['skills'] / 'engram' / OWNED).exists()
    if hid == 'claude':
        # the instructions block is optional: a dotfiles-managed CLAUDE.md may import index.md itself
        return skills_ok and has_claude_hooks(spec)
    return skills_ok


def refresh_connected(repo):
    """Re-copy skills into every connected harness; called after each successful pull."""
    for hid, spec in registry().items():
        if (spec['skills'] / 'engram' / OWNED).exists():
            copy_skills(repo, spec['skills'], out=lambda m: None,
                        include_repo=repo_skills_opted_in(spec))
