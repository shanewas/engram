# Engram sync contract

Normative spec. The implementation is `src/engram_sync/sync.py` (`engram sync pull|push`); `tests/test_sync.py` checks every rule below. Where code and this doc disagree, the code is wrong.

Repo root = the memory repo (`--repo`, else `$ENGRAM_HOME`, else `~/engram`). Hostname = `$ENGRAM_HOST` or the OS hostname, lowercased, `[^a-z0-9-]` → `-`.

## Invariants

1. **Never blocks a Claude session.** Always `exit 0`, on every path, including catastrophic failure.
2. **Never hangs.** Every remote git operation runs under the guards below. No interactive prompt can ever appear.
3. **Never silently diverges.** A node that cannot sync MUST escalate (see §5). Silent local-only state is forbidden — it is data loss in a memory system.
4. **Never commits outside the allowlist.** The model writes to this repo autonomously; blast radius is bounded structurally, not by prompt.

## 1. Guards (apply to every remote op)

Environment:

```
GIT_TERMINAL_PROMPT=0
GCM_INTERACTIVE=never
GIT_SSH_COMMAND=<ssh> -o BatchMode=yes -o ConnectTimeout=10
```

`<ssh>` is the repo's `core.sshCommand` when one is set, else `ssh`. `GIT_SSH_COMMAND` overrides `core.sshCommand`, so a guard that hardcoded `ssh` would drop a per-repo deploy key and every remote op would fail auth. A node that needs a deploy key sets it once: `git config core.sshCommand "ssh -i <key> -o IdentitiesOnly=yes"`.

Per-invocation config (`git -c ... <cmd>`):

```
credential.interactive=false
http.lowSpeedLimit=1000
http.lowSpeedTime=15
```

`GIT_TERMINAL_PROMPT=0` does **not** suppress Git Credential Manager's GUI dialog — `GCM_INTERACTIVE=never` + `credential.interactive=false` are what prevent the most likely real-world hang on Windows. Do **not** wrap git in background-kill timeout wrappers: killing the wrapper orphans `git.exe`, which leaves `index.lock` and a half-finished rebase behind. The wall-clock ceiling belongs at the hook layer (`timeout` in settings.json), not in the script.

## 2. Lock

`.git/engram-sync.lock`, containing the pid and an ISO-8601 UTC timestamp.

- Held → **exit 0 immediately** (do not wait). A concurrent sync is already doing the work.
- Stale (> 5 min old) → steal it. An unparseable stamp is judged by the lock file's mtime instead.
- Always released, including on error — but only while the file still holds the stamp this process wrote.

## 3. Paths

| Path | Meaning |
|---|---|
| `.git/engram-state` | `ok <iso8601>` or `err <iso8601> <reason>` — last sync outcome |
| `ALERT.md` | repo root, **gitignored**, local-only. Its existence means this node needs human/model attention. |
| `.engram/sync-paths.conf` | the commit allowlist — one path per line, `#` comments |
| `nodes/<host>.json` | this node's heartbeat: `host`, `os`, `version`, `agents`, `scheduled`, `synced` (iso8601), `head` (HEAD before the heartbeat commit). Always staged alongside the allowlist. |
| `archive/consolidate-log.md` | appended by the `consolidate` skill (`- YYYY-MM-DD <host>` per run); drives the maintenance nudge (§4 pull) |

Commit allowlist — nothing else is ever staged, apart from this node's own `nodes/<host>.json` heartbeat. Read from `.engram/sync-paths.conf` (one path per line, relative to the repo root, `#` starts a comment); entries that are absolute or contain `..` are ignored. If the conf is missing or yields no entries, the built-in default applies (`index.md projects/ global/ inbox/ archive/`). `engram init` seeds exactly that default.

The conf itself lives under `.engram/`, outside the allowlist, so changing what syncs always requires a deliberate manual commit. The same goes for any other file outside the allowlist (`.gitattributes`, user `skills/`). `consolidate` surfaces untracked strays.

**Union merge.** `.gitattributes` marks every memory path (`index.md`, `projects/**`, `global/**`, `inbox/**`, `archive/**`) `merge=union`. When two nodes change the same lines, the rebase keeps both versions in order instead of stopping: a duplicate or stale line is a consolidate-time cleanup, a blocked node is data loss waiting to happen. Consolidate dedupes `projects/`, `global/` and `index.md`. What still conflicts, and escalates per §5: modify/delete (one node archived or deleted a file another node edited) and anything outside the memory paths, which is code and is committed by hand anyway.

## 4. Modes

**Step 0, both modes** (after lock + self-heal): no `origin` remote configured → print a plain-language NOT CONNECTED warning to stdout (the SessionStart hook injects it into the session context), state = err (`no origin remote configured`), then skip to the final alert-print step and exit 0. A node with no remote is a standing configuration failure — it must never sit quiet while memory accumulates locally.

### `pull`

1. Acquire lock (held → exit 0).
2. Self-heal: if `.git/rebase-merge` or `.git/rebase-apply` exists → `git rebase --abort`.
3. `git pull --rebase --autostash` (guarded).
   - success → refresh skills (§6); delete `ALERT.md`; state = ok; **drain**: if HEAD is ahead of `@{u}` (a previous push committed, then died before reaching the hub), `git push` (guarded) — the rebase just put those commits on top of origin/main, so this is safe; failure → **escalate** (§5); skipped on read-only nodes; **maintenance nudge**: if `archive/consolidate-log.md` exists and its last `- YYYY-MM-DD` entry is ≥ 7 days old, print a one-line "say consolidate memory" reminder to stdout. No log file → no nudge.
   - conflict → `git rebase --abort`; **escalate** (§5).
   - network/auth failure → state = err; print one line to stdout: `[engram] memory did not sync (offline?): <first non-empty line of git output>`. No escalation (transient; not divergence) — but not silent either: the SessionStart hook puts that line in front of the model, so it knows memory may be stale.
4. If `ALERT.md` exists, **print its contents to stdout**. SessionStart hook stdout is injected into the session context — this is how the model itself learns the node is broken.
5. `exit 0`.

### `push`

0. Read-only node (`.git/engram-readonly` exists) → run `pull` instead, exit 0.
1. Acquire lock (held → exit 0).
2. Self-heal rebase as above.
3. **Heartbeat**: rewrite `nodes/<host>.json` when any field other than `synced`/`head` changed, or `synced` is ≥ 6 h old. A write failure prints one line and the push continues. Then `git add --` over the allowlist plus `nodes/` (skip paths that don't exist).
4. **Secret scan** `git diff --cached` (§7). Hit → `git reset` (unstage), write `ALERT.md`, exit 0. Never commit a suspected secret.
5. Commit if the staged diff is non-empty. Message: `sync(<host>): <iso8601>`.
6. `git pull --rebase --autostash` (guarded). Conflict → `rebase --abort`; **escalate**; exit 0. Network/auth failure → state = err, print the same one-liner as pull step 3; exit 0.
7. `git push` (guarded). Failure → **escalate**; exit 0.
8. Delete `ALERT.md`; state = ok; `exit 0`.

## 5. Escalation (the anti-divergence mechanism)

Triggered when a rebase conflicts or a push is rejected — i.e. whenever this node holds commits it cannot get to `origin/main`.

1. Choose the scratch branch: `conflict/<host>` is reused only when `git ls-remote` shows it exists **and** it is an ancestor of HEAD (this node's own earlier parked commits, so the push fast-forwards). If it exists and is not an ancestor, an earlier ALERT was never consolidated: use `conflict/<host>-<UTC yyyymmddThhmmssZ>` so the older parked commits are never overwritten. If `ls-remote` itself fails, use the timestamped name (nothing can be verified). A reused branch is pushed with `--force-with-lease=refs/heads/<branch>:<remote sha>`; a new branch is pushed without force. **No local-only commit is ever stranded** — the work is on the hub even when main is blocked.
2. Write `ALERT.md` stating: what failed, that `conflict/<host>` holds this node's commits, and that `consolidate` must merge and delete it. Every ALERT (this one and §7's) MUST open with a plain-language paragraph a non-technical reader can act on: nothing is lost, and the fix is saying "consolidate memory" (or, for §7, redact / mark the line). Technical detail follows below it.
3. State = err.

Rationale: the failure is routed to the operator, and the operator is the model. `index.md` (always loaded) carries the standing instruction to act on `ALERT.md`; the pull hook prints it into context. A memory system that silently stops syncing while the user keeps writing to it is worse than one that loudly fails.

## 6. Skills refresh

Harness skill roots **must contain real directories, not symlinks/junctions** — skill discovery does not follow them. `engram connect` copies the bundled skills plus the memory repo's own `skills/*/` into each connected harness; every successful `pull` re-copies them, so a skill edited on one machine reaches every harness on the others. A copied dir carries a `.engram-sync` marker file; a same-named dir without the marker belongs to the user and is never replaced.

DSH is the exception: its `~/.dsh/skills` root takes precedence over a curated `~/.agents/skills`, so copying the repo's whole skills tree there by default would shadow that curated set. `engram connect dsh` therefore installs the bundled skills only; the repo's own skills are copied only with `--repo-skills`, which is remembered for later refreshes (marker `.engram-repo-skills` in `~/.dsh`). A default connect removes repo skills an earlier opt-in copied, and both modes print every skill copied with its destination — or state that repo skills were not copied and name the flag.

## 7. Secret scan patterns

Case-sensitive unless noted. Scan added lines only.

```
(AKIA|ASIA)[0-9A-Z]{16}                   AWS access key (incl. temporary ASIA)
gh[pousr]_[A-Za-z0-9]{36}                 GitHub token
github_pat_[A-Za-z0-9_]{20,}              GitHub fine-grained PAT
xox[baprse]-[A-Za-z0-9.-]{10,}            Slack token (incl. xoxe.)
sk-proj-[A-Za-z0-9_-]{20,}                OpenAI project key
sk-[A-Za-z0-9]{20,}                       OpenAI-style key
sk-ant-[A-Za-z0-9_-]{20,}                 Anthropic key
[sr]k_(live|test)_[A-Za-z0-9]{16,}        Stripe secret key
SK[0-9a-fA-F]{32}                         Twilio API key
SG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}  SendGrid API key
S[AOU][A-Z2-7]{50,}                       NATS nkey seed (canonical length 56 after the type letter; 50+ catches a damaged copy)
AIza[0-9A-Za-z_-]{35}                     Google API key
-----BEGIN [A-Z ]*PRIVATE KEY-----        private key
eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.  JWT
scheme://user:pass@host                   URL with embedded password (textbook username:password@ placeholder exempt)
(?i)Bearer\s+\S{12,}                      Bearer token
(?i)(password|passwd|passphrase)\s*"?\s*[:=]\s*"?\S{8,}    generic, password family
(?i)(secret|token|api[_-]?key|apikey|auth[_-]?token|private[_-]?key|bearer)\s*"?\s*[:=]\s*"?\S{12,}   generic
(?i)(pass|pwd) in env (DB_PASS=) or JSON ("pwd":) assignment shape only   generic, short keywords
(?i)(password|passwd|passphrase|pwd)[:=] a whole value of plain lowercase words   passphrase
long base64 blob assigned as a value (public shapes excluded: SHA256: fingerprints, public keys, embedded file content, hex digests, paths/URLs)   generic
```

Generic patterns allow one optional quote between keyword and colon and before the value, so JSON (`{"api_key": "..."}`) is covered. A credential value wrapped across two diff lines is caught by also scanning each pair of consecutive short added lines joined together.

The allowlist bounds *which files* sync; the scan catches a secret pasted *into* an allowed `.md`. Both are needed.

**False-positive escape hatch:** an added line containing the literal marker `engram:not-a-secret` (conventionally as `<!-- engram:not-a-secret -->`) is excluded from the scan. This is the ONLY sanctioned way past a false positive — e.g. already-redacted text like `token: cfat_[REDACTED]` that still matches the generic pattern. The secret ALERT must name the marker so the operator (usually the model) marks the line instead of learning to bypass the scan; committing around the scan manually is forbidden. Marker use stays visible: every push whose staged diff contains marked lines prints how many lines the scan skipped because of the marker.

**Trust watch:** a successful pull (or the pull inside a push) compares the pre-pull HEAD with the new HEAD. Any change to `agents/registry.json` or `.engram/sync-paths.conf`, and any `nodes/` change carried by a commit whose subject does not start with `sync(`, writes a trust ALERT.md naming the paths and commit subjects. Heartbeat-only `nodes/` changes from sync commits do not alert.

## 8. Hook wiring

| Hook | Command | Why |
|---|---|---|
| SessionStart | `engram sync pull`, synchronous, `timeout: 20` | Must finish before the session works; bounded so it can't wedge startup. |
| SessionEnd | `engram sync push --detach`: the CLI re-launches itself as a detached process (new session on POSIX, `DETACHED_PROCESS` on Windows) and returns at once | SessionEnd hooks can be killed before a network push completes. Detaching makes truncation irrelevant: the hook returns instantly, the push outlives it. If it still dies, the next pull's drain step finishes the job. |
| Scheduled (30 min) | `engram sync push`: Windows task `engram-sync` running `pythonw` (no console flash), crontab line tagged `# engram-sync` elsewhere | The real durability guarantee. Treat SessionEnd as best-effort. On Windows the task runs only while that user is logged on (no `/RU` or `/RL` is set), so a logged-off machine stalls until the next logon; cron keeps running. |

## 9. Known Claude Code behaviours designed around

- `@import` in `~/.claude/CLAUDE.md` must use **forward slashes** on Windows (`@C:/Users/yourname/engram/index.md`) — backslash paths hit a path-parsing bug. Hook commands use forward slashes too.
- Imports resolve at session start. A `pull` in SessionStart may land *after* the index is read, so the always-loaded index can be one session stale. Acceptable: the 30-min sync means the tree is nearly always fresh already, and `projects/*.md` are lazy-read *during* the session — after the pull — so the actual content is current.
- `settings.json` must be written **UTF-8 without BOM**; connect reads it BOM-tolerant and writes it without one.
