# Changelog

## 3.3.0 — 2026-12-09

### Added

- **DeepSeek Harness (DSH) support**: `engram connect dsh` copies the skills to
  `~/.dsh/skills` and writes the instruction block into `~/.dsh/AGENTS.md`, which
  DSH loads whole (no `@import` line, no session hooks).
- `engram status --offline`: read local node state only — no pull, no network.
- Escalation parks commits on a timestamped `conflict/<host>-<UTC>` branch when
  `conflict/<host>` already holds an unresolved earlier alert, so parked commits
  are never overwritten; reuse is now a `--force-with-lease` push.
- `engram connect` reports a malformed agent settings file instead of raising.

### Fixed

- The crontab scheduling tests are skipped on Windows instead of failing, so the
  Windows CI job exercises the `schtasks` path meaningfully.

### Documented

- Windows background sync runs only while that user is logged on.
- Scratch-branch reuse rules in `docs/sync-contract.md` §5.
