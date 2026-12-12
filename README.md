# agenttools

Utility scripts for managing disk space, caches, temporary artifacts, and developer environments across agentic coding tools (**Claude Code**, **Cursor**, **Grok**, **Antigravity (`agy`)**, **Codex**, **Aider**, **Windsurf**, etc.).

Zero external dependencies — standard library Python 3 only.

---

## Tools

### `scripts/clean_dev_disk.py`

Dry-run-by-default disk auditor and cleaner for macOS/Linux machines running multiple AI coding agents.

**What it cleans (only when `--execute` is passed):**

1. **`/tmp` stale LLM/agent leftovers & scratch files (`--tmp`, `--tmp-agent-only`)**
   - Recognizes Claude Code (`/tmp/claude-<uid>/`, `/tmp/claude-<uid>/s/*`, `cc-socks`, `ccd-ssh.<uid>`), Cursor (`cursor-*`, `vscode-*`, `exthost-*`), Grok (`grok-*`, `grok-file-lock-<uid>/*`), Antigravity/Gemini (`agy-*`, `antigravity-*`, `gemini-*`), and SFW/session temp files.
   - Ages out individual child entries inside active container dirs instead of removing the container itself.
   - Only touches files owned by the current UID, skips open file handles (`lsof`), and skips system/app allowlisted paths (`com.apple.*`, `*.app`, lockfiles, sockets).
2. **Build caches strictly inside agent-managed `~/dev` projects (`--projects`)**
   - Discovers projects strictly under `~/dev` (never `~/dev` itself or anything outside it) by combining local tool registries (`~/.claude/projects`, `~/.cursor/projects`, `~/.grok/trusted_folders.toml`, `~/.grok/worktrees.db`, `~/.gemini/antigravity-cli/conversation_summaries.db`) and in-repo agent markers (`.claude`, `CLAUDE.md`, `.cursor`, `.cursorrules`, `.grok`, `GROK.md`, `.gemini`, `.agy`, `AGENTS.md`, etc.; pass `--registry-only` to ignore in-repo markers).
   - Never touches source code or `.git`. Only removes verified rebuildable caches: Rust `target/` (verified by sibling `Cargo.toml` or `CACHEDIR.TAG`), project-local `.cargo-home/`, and with `--extra-caches`, CMake build dirs (`CMakeCache.txt`), `__pycache__`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `.zig-cache`, `.turbo`, and `.next/cache`.
   - Skips projects with active `cargo`/`rustc`/`rust-analyzer` processes and respects `--project-age-days` (default `1.0` day).
3. **Global Cargo caches (`--cargo`)**
   - Prunes `~/.cargo/registry/src`, `~/.cargo/git/checkouts`, and `~/.cargo/registry/cache/*.crate` older than `--cargo-age-days` (default `14`). Never touches `~/.cargo/bin`, config, credentials, or `~/.rustup`.
4. **VM & Container storage audit (always reported; `--claude-vm` optional)**
   - Reports allocated disk usage and running/stopped state for Docker Desktop (`Docker.raw`), Claude Desktop VM bundles (`vm_bundles`), VirtualBox VMs, OrbStack, Lima, Colima, Tart, UTM, and Parallels.
   - Never auto-deletes Docker or VirtualBox VMs. Removes Claude Desktop VM bundles only when `--claude-vm --execute` is explicitly passed and `Claude.app` is not running.

#### Usage

```bash
# Dry-run preview (default: --tmp --projects --cargo)
python3 scripts/clean_dev_disk.py

# Execute cleanup
python3 scripts/clean_dev_disk.py --execute

# Clean ONLY LLM/agent tool temp files in /tmp
python3 scripts/clean_dev_disk.py --tmp-agent-only --execute

# Strictly rely on local agent registries (ignore upstream CLAUDE.md/AGENTS.md in cloned repos)
python3 scripts/clean_dev_disk.py --projects --registry-only --execute

# Include CMake/Python/Zig/Turbo/Next caches + tighter Cargo cache retention
python3 scripts/clean_dev_disk.py --projects --extra-caches --cargo --cargo-age-days 3 --execute

# Also remove stopped Claude Desktop VM bundles
python3 scripts/clean_dev_disk.py --claude-vm --execute

# Write a full JSON report without deleting anything
python3 scripts/clean_dev_disk.py --audit --json /tmp/disk-audit.json
```

---

## License

MIT — see [LICENSE](./LICENSE).
