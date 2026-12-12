#!/usr/bin/env python3
"""Disk audit & cleanup utility for agent-managed ~/dev projects, /tmp, Cargo caches, and VMs.

DRY-RUN BY DEFAULT. Pass --execute to actually delete selected items.

Scope & Safety Guarantees:
  1. /tmp (/private/tmp):
     - Only touches files/directories owned by the current user (os.getuid()).
     - Skips any path currently held open by a running process (checked via lsof).
     - Skips system/app allowlisted entries (com.apple.*, *.app, lockfiles, etc.).
     - Explicitly targets LLM / agent tool leftovers (Claude Code, Cursor, Grok,
       Antigravity/agy, SFW) including per-session subdirs inside /tmp/claude-<uid>/
       and /tmp/claude-<uid>/s/, plus stale user-owned scratch/build dirs older than
       --tmp-age-hours (or restrict strictly to LLM/agent paths with --tmp-agent-only).

  2. ~/dev projects (strictly scoped to subdirectories under ~/dev):
     - Discovers projects managed by an agentic tool by combining:
         * Claude Code (~/.claude/projects)
         * Cursor (~/.cursor/projects, ~/.cursor/worktrees)
         * Grok (~/.grok/trusted_folders.toml, ~/.grok/worktrees.db)
         * Antigravity / agy (~/.gemini/antigravity-cli/conversation_summaries.db)
         * In-repo agent markers (.claude, CLAUDE.md, .cursor, .cursorrules,
           .grok, GROK.md, .gemini, .agy, .antigravity, AGENTS.md)
     - NEVER treats ~/dev itself as a project, NEVER touches anything outside ~/dev,
       and NEVER deletes source code or git metadata.
     - Only cleans rebuildable caches inside those agent-managed projects:
         * Rust target/ directories (verified by sibling Cargo.toml or CACHEDIR.TAG)
         * Project-local .cargo-home/ directories
         * With --extra-caches: CMake build dirs (verified by CMakeCache.txt),
           __pycache__, .pytest_cache, .mypy_cache, .ruff_cache, .zig-cache, .turbo, .next/cache
     - Skips any project directory currently referenced by an active cargo/rustc process.

  3. Global Cargo caches (--cargo):
     - Cleans ~/.cargo/registry/src (re-extracted on demand), ~/.cargo/git/checkouts
       (re-cloned on demand), and ~/.cargo/registry/cache entries older than --cargo-age-days.
     - Never touches ~/.cargo/bin, config, credentials, or ~/.rustup.

  4. Unused VMs & Agent VM bundles:
     - Always audits Docker.raw, VirtualBox VMs, UTM, OrbStack, Lima, Colima, Tart,
       Parallels, and Claude Desktop VM bundles (~11 GiB).
     - Only deletes Claude Desktop VM bundles when --claude-vm --execute is explicitly
       passed AND Claude.app is not running. Never auto-deletes Docker/VirtualBox VMs.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import unquote, urlparse

HOME = Path.home()
UID = os.getuid()
TMP_ROOT = Path("/private/tmp") if Path("/private/tmp").exists() else Path("/tmp")

# Never touch these top-level names in /tmp
TMP_ALLOWLIST_PATTERNS = [
    "com.apple.*",
    "*.app",
    "MozillaUpdateLock-*",
    "powerlog*",
    "filesystemui.socket",
    "ssh-*",
    ".X*-lock",
    ".X11-unix",
    "launch-*",
    "mysql.sock*",
    "postgres*",
]

# Top-level /tmp patterns recognized as LLM / agentic tool artifacts
AGENT_TMP_PATTERNS: List[Tuple[str, str]] = [
    (f"claude-{UID}", "claude"),
    ("claude-*", "claude"),
    ("claude_*", "claude"),
    ("cc-socks", "claude"),
    (f"ccd-ssh.{UID}", "claude"),
    ("cursor-*", "cursor"),
    ("cursor_*", "cursor"),
    (".cursor*", "cursor"),
    ("vscode-*", "cursor"),
    ("exthost-*", "cursor"),
    ("grok-*", "grok"),
    ("grok_*", "grok"),
    ("agy-*", "agy"),
    ("agy_*", "agy"),
    ("antigravity-*", "agy"),
    ("gemini-*", "agy"),
    ("sfw-start.*", "sfw"),
    ("sessions", "agent-sessions"),
]

# Container directories in /tmp whose *children* (rather than the container itself)
# should be aged out individually so active sessions keep their container intact.
TMP_PER_CHILD_CONTAINERS = {
    f"claude-{UID}": True,  # also descend into claude-<uid>/s/
    f"grok-file-lock-{UID}": False,
    f"ccd-ssh.{UID}": False,
    "cc-socks": False,
    "sessions": False,
}

# In-repo files/directories indicating an agentic tool managed the project
IN_REPO_AGENT_MARKERS: Dict[str, str] = {
    ".claude": "claude",
    "CLAUDE.md": "claude",
    ".cursor": "cursor",
    ".cursorrules": "cursor",
    ".cursorignore": "cursor",
    ".grok": "grok",
    "GROK.md": "grok",
    ".gemini": "agy",
    ".agy": "agy",
    ".antigravity": "agy",
    "AGENTS.md": "agent",
    ".aider.conf.yml": "aider",
    ".windsurfrules": "windsurf",
    ".codex": "codex",
}

SKIP_WALK_DIRS = {
    ".git",
    "node_modules",
    "target",
    ".cargo-home",
    "venv",
    ".venv",
    "__pycache__",
    ".Trash",
    "Pods",
    "DerivedData",
}


@dataclass
class CleanCandidate:
    category: str        # tmp-agent, tmp-general, dev-rust, dev-extra, cargo, claude-vm
    tool: str            # claude, cursor, grok, agy, rust, etc.
    path: str
    size_bytes: int
    age_hours: float
    reason: str
    skipped: bool = False
    skip_reason: str = ""
    deleted: bool = False
    error: str = ""


@dataclass
class AgentProject:
    path: Path
    sources: Set[str] = field(default_factory=set)


def fmt_bytes(n: int) -> str:
    val = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(val) < 1024.0 or unit == "TiB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{n} B"


def dir_size_bytes(path: Path) -> int:
    """Fast allocated disk usage in bytes using st_blocks, deduplicating hard links like du."""
    try:
        st = path.lstat()
    except OSError:
        return 0
    if not path.is_dir() or path.is_symlink():
        return st.st_blocks * 512 if st.st_blocks else st.st_size

    total = 0
    seen_inodes: Set[Tuple[int, int]] = set()
    stack = [str(path)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        est = entry.stat(follow_symlinks=False)
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            if est.st_nlink > 1:
                                key = (est.st_dev, est.st_ino)
                                if key in seen_inodes:
                                    continue
                                seen_inodes.add(key)
                            total += est.st_blocks * 512 if est.st_blocks else est.st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def newest_mtime(path: Path, max_entries: int = 2000) -> float:
    """Return newest mtime among path and (up to max_entries) descendants."""
    try:
        newest = path.lstat().st_mtime
    except OSError:
        return 0.0
    if not path.is_dir() or path.is_symlink():
        return newest

    seen = 0
    stack = [str(path)]
    while stack and seen < max_entries:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    seen += 1
                    try:
                        est = entry.stat(follow_symlinks=False)
                        if est.st_mtime > newest:
                            newest = est.st_mtime
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                    except OSError:
                        pass
                    if seen >= max_entries:
                        break
        except OSError:
            pass
    return newest


def get_open_paths_in_tmp() -> Set[str]:
    """Return paths currently held open under /private/tmp or /tmp via lsof."""
    open_paths: Set[str] = set()
    try:
        res = subprocess.run(
            ["lsof", "-Fn", "+D", str(TMP_ROOT)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        for line in res.stdout.splitlines():
            if line.startswith("n"):
                p = line[1:]
                if p.startswith("/"):
                    open_paths.add(p)
    except Exception:
        pass
    return open_paths


def path_has_open_handle(path: Path, open_paths: Set[str]) -> bool:
    s = str(path)
    prefix = s.rstrip("/") + "/"
    for op in open_paths:
        if op == s or op.startswith(prefix):
            return True
    return False


def get_active_rust_cwds() -> Set[str]:
    """Return working directories / command lines of active cargo or rustc processes."""
    active: Set[str] = set()
    try:
        res = subprocess.run(
            ["ps", "-eo", "pid=,comm=,args="],
            capture_output=True,
            text=True,
            timeout=5,
        )
        pids = []
        for line in res.stdout.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) >= 2 and any(k in parts[1].lower() for k in ("cargo", "rustc", "rust-analyzer")):
                pids.append(parts[0])
                if len(parts) == 3:
                    active.add(parts[2])
        if pids:
            lsof_res = subprocess.run(
                ["lsof", "-a", "-d", "cwd", "-Fn", "-p", ",".join(pids)],
                capture_output=True,
                text=True,
                timeout=5,
            )
            for line in lsof_res.stdout.splitlines():
                if line.startswith("n/"):
                    active.add(line[1:])
    except Exception:
        pass
    return active


def is_process_running(name_substr: str) -> bool:
    try:
        res = subprocess.run(["pgrep", "-if", name_substr], capture_output=True, text=True, timeout=5)
        return res.returncode == 0 and bool(res.stdout.strip())
    except Exception:
        return False


def slugify_path(p: Path) -> str:
    """Match Claude Code / Cursor project slug encoding (non-alnum -> '-')."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(p))


def is_strict_subpath(child: Path, root: Path) -> bool:
    try:
        rel = child.resolve().relative_to(root.resolve())
        return len(rel.parts) >= 1
    except Exception:
        return False


def discover_agent_projects(dev_root: Path, max_depth: int = 4, registry_only: bool = False) -> Dict[Path, AgentProject]:
    """Find all projects strictly under dev_root managed by an agentic tool."""
    dev_root = dev_root.resolve()
    projects: Dict[Path, AgentProject] = {}

    def record(p: Path, source: str) -> None:
        try:
            rp = p.resolve()
        except OSError:
            return
        if not rp.exists() or not rp.is_dir():
            return
        if not is_strict_subpath(rp, dev_root):
            return
        if rp not in projects:
            projects[rp] = AgentProject(path=rp)
        projects[rp].sources.add(source)

    # 1. Build slug -> real directory map under dev_root (fast, unambiguous resolution)
    slug_map: Dict[str, Path] = {}
    root_depth = len(dev_root.parts)
    for cur_root, dirnames, filenames in os.walk(dev_root, followlinks=False):
        cur_path = Path(cur_root)
        depth = len(cur_path.parts) - root_depth
        # Prune heavy/non-project subtrees
        dirnames[:] = [d for d in dirnames if d not in SKIP_WALK_DIRS and not d.startswith(".git")]

        if depth >= 1:
            slug = slugify_path(cur_path)
            slug_map[slug] = cur_path
            slug_map[slug.lstrip("-")] = cur_path

            # 1a. Check in-repo agent markers (unless --registry-only)
            if not registry_only:
                entries = set(dirnames) | set(filenames)
                for marker, tool in IN_REPO_AGENT_MARKERS.items():
                    if marker in entries:
                        record(cur_path, f"marker:{tool}({marker})")

        if depth >= max_depth:
            dirnames[:] = []

    # 2. Claude Code registry (~/.claude/projects)
    claude_projects = HOME / ".claude" / "projects"
    if claude_projects.is_dir():
        for entry in claude_projects.iterdir():
            if not entry.is_dir():
                continue
            name = entry.name
            if name in slug_map:
                record(slug_map[name], "registry:claude")

    # 3. Cursor registry (~/.cursor/projects & ~/.cursor/worktrees)
    cursor_projects = HOME / ".cursor" / "projects"
    if cursor_projects.is_dir():
        for entry in cursor_projects.iterdir():
            if not entry.is_dir():
                continue
            name = entry.name
            if name in slug_map:
                record(slug_map[name], "registry:cursor")
            elif ("-" + name) in slug_map:
                record(slug_map["-" + name], "registry:cursor")

    # 4. Grok registry (~/.grok/trusted_folders.toml & ~/.grok/worktrees.db)
    grok_trusted = HOME / ".grok" / "trusted_folders.toml"
    if grok_trusted.is_file():
        try:
            text = grok_trusted.read_text(errors="ignore")
            for m in re.finditer(r'\[folders\."([^"]+)"\]', text):
                record(Path(m.group(1)), "registry:grok-trusted")
        except OSError:
            pass

    grok_wt_db = HOME / ".grok" / "worktrees.db"
    if grok_wt_db.is_file():
        try:
            con = sqlite3.connect(f"file:{grok_wt_db}?mode=ro", uri=True)
            for row in con.execute("SELECT path, source_repo FROM worktrees"):
                for col in row:
                    if col:
                        record(Path(col), "registry:grok-worktree")
            con.close()
        except Exception:
            pass

    # 5. Antigravity (agy) registry (~/.gemini/antigravity-cli/conversation_summaries.db)
    agy_db = HOME / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
    if agy_db.is_file():
        try:
            con = sqlite3.connect(f"file:{agy_db}?mode=ro", uri=True)
            for (uris_raw,) in con.execute("SELECT DISTINCT workspace_uris FROM conversation_summaries"):
                if not uris_raw:
                    continue
                try:
                    uris = json.loads(uris_raw)
                except Exception:
                    uris = [uris_raw]
                for u in uris:
                    if isinstance(u, str):
                        if u.startswith("file://"):
                            p = Path(unquote(urlparse(u).path))
                        else:
                            p = Path(u)
                        record(p, "registry:agy")
            con.close()
        except Exception:
            pass

    return projects


def classify_tmp_entry(name: str) -> Optional[str]:
    for pat, tool in AGENT_TMP_PATTERNS:
        if fnmatch.fnmatch(name, pat):
            return tool
    return None


def is_tmp_allowlisted(name: str) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in TMP_ALLOWLIST_PATTERNS)


def scan_tmp(age_hours: float, agent_only: bool) -> List[CleanCandidate]:
    now = time.time()
    cutoff = now - (age_hours * 3600.0)
    open_paths = get_open_paths_in_tmp()
    candidates: List[CleanCandidate] = []

    def evaluate_item(item: Path, category: str, tool: str, reason: str) -> None:
        try:
            st = item.lstat()
        except OSError:
            return
        if st.st_uid != UID:
            return
        if path_has_open_handle(item, open_paths):
            size = dir_size_bytes(item)
            if size >= 1024 * 1024:
                candidates.append(CleanCandidate(
                    category=category, tool=tool, path=str(item), size_bytes=size,
                    age_hours=(now - st.st_mtime) / 3600.0, reason=reason,
                    skipped=True, skip_reason="in use (open file handle)",
                ))
            return
        mt = newest_mtime(item)
        age_h = max(0.0, (now - mt) / 3600.0)
        if mt > cutoff:
            return
        size = dir_size_bytes(item)
        candidates.append(CleanCandidate(
            category=category, tool=tool, path=str(item), size_bytes=size,
            age_hours=age_h, reason=reason,
        ))

    if not TMP_ROOT.is_dir():
        return candidates

    for entry in sorted(TMP_ROOT.iterdir(), key=lambda p: p.name):
        name = entry.name
        if is_tmp_allowlisted(name):
            continue
        try:
            st = entry.lstat()
        except OSError:
            continue
        if st.st_uid != UID:
            continue

        agent_tool = classify_tmp_entry(name)

        # Handle per-child agent containers (e.g. /tmp/claude-502, /tmp/claude-502/s/*)
        if name in TMP_PER_CHILD_CONTAINERS and entry.is_dir() and not entry.is_symlink():
            tool = agent_tool or "agent"
            descend_s = TMP_PER_CHILD_CONTAINERS[name]
            for child in entry.iterdir():
                if descend_s and child.name == "s" and child.is_dir() and not child.is_symlink():
                    for sub in child.iterdir():
                        evaluate_item(sub, "tmp-agent", tool, f"{tool} sandbox/session subdir > {age_hours:g}h old")
                else:
                    evaluate_item(child, "tmp-agent", tool, f"{tool} temp entry > {age_hours:g}h old")
            continue

        if agent_tool:
            evaluate_item(entry, "tmp-agent", agent_tool, f"{agent_tool} temp artifact > {age_hours:g}h old")
        elif not agent_only:
            evaluate_item(entry, "tmp-general", "tmp", f"user temp artifact > {age_hours:g}h old")

    return candidates


def is_verified_rust_target(target_dir: Path) -> bool:
    """Confirm target_dir is a Cargo build output directory."""
    if not target_dir.is_dir() or target_dir.is_symlink():
        return False
    if (target_dir.parent / "Cargo.toml").is_file():
        return True
    tag = target_dir / "CACHEDIR.TAG"
    if tag.is_file():
        try:
            if "cargo" in tag.read_text(errors="ignore").lower():
                return True
        except OSError:
            pass
    return False


def scan_dev_projects(
    projects: Dict[Path, AgentProject],
    age_days: float,
    include_extra_caches: bool,
) -> List[CleanCandidate]:
    now = time.time()
    cutoff = now - (age_days * 86400.0)
    active_rust = get_active_rust_cwds()
    candidates: List[CleanCandidate] = []
    seen_targets: Set[Path] = set()

    extra_cache_names = {
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".zig-cache",
        ".turbo",
    }

    # Walk each discovered agent-managed project (depth-bounded, avoiding redundant walks if nested)
    sorted_proj_paths = sorted(projects.keys(), key=lambda p: len(p.parts))
    covered_roots: List[Path] = []
    effective_projects: List[AgentProject] = []
    for p in sorted_proj_paths:
        # Keep nested projects' sources merged into top covered root only if same; otherwise walk each
        if any(is_strict_subpath(p, r) for r in covered_roots):
            continue
        covered_roots.append(p)
        effective_projects.append(projects[p])

    for proj in effective_projects:
        proj_root = proj.path
        sources_str = ", ".join(sorted(proj.sources))
        is_rust_active = any(str(proj_root) in a for a in active_rust)

        root_depth = len(proj_root.parts)
        for cur_root, dirnames, filenames in os.walk(proj_root, followlinks=False):
            cur = Path(cur_root)
            depth = len(cur.parts) - root_depth

            prune: List[str] = []
            for d in list(dirnames):
                child = cur / d
                if d in {".git", "node_modules", "venv", ".venv"}:
                    prune.append(d)
                    continue

                # 1. Rust target/
                if d == "target" and is_verified_rust_target(child):
                    prune.append(d)
                    rc = child.resolve()
                    if rc in seen_targets:
                        continue
                    seen_targets.add(rc)
                    size = dir_size_bytes(child)
                    if size < 1024 * 1024:  # ignore tiny <1 MiB targets
                        continue
                    mt = newest_mtime(child)
                    age_h = max(0.0, (now - mt) / 3600.0)
                    if is_rust_active:
                        candidates.append(CleanCandidate(
                            category="dev-rust", tool="cargo", path=str(child), size_bytes=size,
                            age_hours=age_h, reason=f"agent-managed ({sources_str})",
                            skipped=True, skip_reason="active cargo/rustc process in project",
                        ))
                    elif age_days > 0 and mt > cutoff:
                        candidates.append(CleanCandidate(
                            category="dev-rust", tool="cargo", path=str(child), size_bytes=size,
                            age_hours=age_h, reason=f"agent-managed ({sources_str})",
                            skipped=True, skip_reason=f"modified {age_h/24:.1f}d ago (< {age_days:g}d cutoff)",
                        ))
                    else:
                        candidates.append(CleanCandidate(
                            category="dev-rust", tool="cargo", path=str(child), size_bytes=size,
                            age_hours=age_h, reason=f"Rust target/ in agent-managed repo ({sources_str})",
                        ))
                    continue

                # 2. Project-local .cargo-home/
                if d == ".cargo-home" and child.is_dir() and not child.is_symlink():
                    prune.append(d)
                    rc = child.resolve()
                    if rc in seen_targets:
                        continue
                    seen_targets.add(rc)
                    size = dir_size_bytes(child)
                    if size < 1024 * 1024:
                        continue
                    mt = newest_mtime(child)
                    age_h = max(0.0, (now - mt) / 3600.0)
                    if is_rust_active:
                        candidates.append(CleanCandidate(
                            category="dev-rust", tool="cargo", path=str(child), size_bytes=size,
                            age_hours=age_h, reason=f"project .cargo-home ({sources_str})",
                            skipped=True, skip_reason="active cargo/rustc process",
                        ))
                    elif age_days > 0 and mt > cutoff:
                        candidates.append(CleanCandidate(
                            category="dev-rust", tool="cargo", path=str(child), size_bytes=size,
                            age_hours=age_h, reason=f"project .cargo-home ({sources_str})",
                            skipped=True, skip_reason=f"modified {age_h/24:.1f}d ago (< {age_days:g}d cutoff)",
                        ))
                    else:
                        candidates.append(CleanCandidate(
                            category="dev-rust", tool="cargo", path=str(child), size_bytes=size,
                            age_hours=age_h, reason=f"local .cargo-home/ in agent-managed repo ({sources_str})",
                        ))
                    continue

                # 3. Optional extra build caches (--extra-caches)
                if include_extra_caches:
                    is_cmake_build = (d in {"build", "cmake-build-debug", "cmake-build-release"} and (child / "CMakeCache.txt").is_file())
                    is_next_cache = (d == ".next" and (child / "cache").is_dir())
                    if d in extra_cache_names or is_cmake_build or is_next_cache:
                        target_cache = (child / "cache") if is_next_cache else child
                        prune.append(d)
                        rc = target_cache.resolve()
                        if rc in seen_targets:
                            continue
                        seen_targets.add(rc)
                        size = dir_size_bytes(target_cache)
                        if size < 1024 * 1024:
                            continue
                        mt = newest_mtime(target_cache)
                        age_h = max(0.0, (now - mt) / 3600.0)
                        if age_days > 0 and mt > cutoff:
                            continue
                        candidates.append(CleanCandidate(
                            category="dev-extra", tool=d.lstrip("."), path=str(target_cache),
                            size_bytes=size, age_hours=age_h,
                            reason=f"build cache in agent-managed repo ({sources_str})",
                        ))
                        continue

            for d in prune:
                if d in dirnames:
                    dirnames.remove(d)
            if depth >= 5:
                dirnames[:] = []

    return candidates


def scan_cargo_cache(age_days: float) -> List[CleanCandidate]:
    now = time.time()
    cutoff = now - (age_days * 86400.0)
    cargo_home = Path(os.environ.get("CARGO_HOME", str(HOME / ".cargo")))
    candidates: List[CleanCandidate] = []
    rust_busy = bool(get_active_rust_cwds())

    # 1. Extracted crate sources (~/.cargo/registry/src/*) — always re-extracted from cache
    reg_src = cargo_home / "registry" / "src"
    if reg_src.is_dir():
        for idx_dir in reg_src.iterdir():
            if not idx_dir.is_dir():
                continue
            for crate_dir in idx_dir.iterdir():
                mt = newest_mtime(crate_dir, max_entries=50)
                if age_days > 0 and mt > cutoff:
                    continue
                size = dir_size_bytes(crate_dir)
                candidates.append(CleanCandidate(
                    category="cargo", tool="cargo-src", path=str(crate_dir), size_bytes=size,
                    age_hours=max(0.0, (now - mt) / 3600.0),
                    reason=f"extracted crate source > {age_days:g}d old",
                    skipped=rust_busy, skip_reason="active cargo/rustc process running" if rust_busy else "",
                ))

    # 2. Downloaded .crate archives (~/.cargo/registry/cache/*)
    reg_cache = cargo_home / "registry" / "cache"
    if reg_cache.is_dir():
        for idx_dir in reg_cache.iterdir():
            if not idx_dir.is_dir():
                continue
            for crate_file in idx_dir.iterdir():
                try:
                    st = crate_file.lstat()
                except OSError:
                    continue
                if age_days > 0 and st.st_mtime > cutoff:
                    continue
                size = st.st_blocks * 512 if st.st_blocks else st.st_size
                candidates.append(CleanCandidate(
                    category="cargo", tool="cargo-cache", path=str(crate_file), size_bytes=size,
                    age_hours=max(0.0, (now - st.st_mtime) / 3600.0),
                    reason=f"cached .crate archive > {age_days:g}d old",
                    skipped=rust_busy, skip_reason="active cargo/rustc process running" if rust_busy else "",
                ))

    # 3. Git checkouts (~/.cargo/git/checkouts/*)
    git_co = cargo_home / "git" / "checkouts"
    if git_co.is_dir():
        for repo_dir in git_co.iterdir():
            mt = newest_mtime(repo_dir, max_entries=50)
            if age_days > 0 and mt > cutoff:
                continue
            size = dir_size_bytes(repo_dir)
            candidates.append(CleanCandidate(
                category="cargo", tool="cargo-git", path=str(repo_dir), size_bytes=size,
                age_hours=max(0.0, (now - mt) / 3600.0),
                reason=f"cargo git checkout > {age_days:g}d old",
                skipped=rust_busy, skip_reason="active cargo/rustc process running" if rust_busy else "",
            ))

    return candidates


def scan_claude_vm() -> List[CleanCandidate]:
    now = time.time()
    claude_running = is_process_running("/Applications/Claude.app")
    candidates: List[CleanCandidate] = []
    base = HOME / "Library" / "Application Support" / "Claude"
    for sub in ("vm_bundles", "claude-code-vm"):
        p = base / sub
        if p.exists():
            size = dir_size_bytes(p)
            mt = newest_mtime(p, max_entries=200)
            candidates.append(CleanCandidate(
                category="claude-vm", tool="claude-desktop", path=str(p), size_bytes=size,
                age_hours=max(0.0, (now - mt) / 3600.0),
                reason="Claude Desktop VM bundle (re-downloaded if Claude Desktop is used again)",
                skipped=claude_running,
                skip_reason="Claude.app is currently running" if claude_running else "",
            ))
    return candidates


def audit_vms() -> List[Dict[str, object]]:
    """Read-only inventory of VM disk images and hypervisor storage."""
    results: List[Dict[str, object]] = []

    running_vbox: Set[str] = set()
    try:
        res = subprocess.run(["VBoxManage", "list", "runningvms"], capture_output=True, text=True, timeout=5)
        for line in res.stdout.splitlines():
            m = re.match(r'^"([^"]+)"', line.strip())
            if m:
                running_vbox.add(m.group(1))
    except Exception:
        pass

    docker_running = is_process_running("Docker.app") or is_process_running("com.docker.backend")

    checks = [
        ("Docker Desktop (Docker.raw)", HOME / "Library/Containers/com.docker.docker/Data/vms/0/data/Docker.raw", "running" if docker_running else "stopped", "Run `docker system prune -a --volumes` or reclaim disk in Docker Desktop"),
        ("Claude Desktop VM bundles", HOME / "Library/Application Support/Claude/vm_bundles", "running" if is_process_running("/Applications/Claude.app") else "stopped", "Pass --claude-vm --execute to remove"),
        ("OrbStack", HOME / ".orbstack", "unknown", "Run `orb delete <vm>` / `docker system prune`"),
        ("Lima VMs", HOME / ".lima", "unknown", "Run `limactl list` & `limactl delete <name>`"),
        ("Colima", HOME / ".colima", "unknown", "Run `colima delete`"),
        ("Tart VMs", HOME / ".tart", "unknown", "Run `tart list` & `tart delete <name>`"),
        ("UTM VMs", HOME / "Library/Containers/com.utmapp.UTM/Data/Documents", "unknown", "Remove unused .utm bundles in UTM"),
        ("Parallels VMs", HOME / "Parallels", "unknown", "Remove unused .pvm bundles in Parallels"),
    ]
    for label, path, state, hint in checks:
        if path.exists():
            size = dir_size_bytes(path)
            if size >= 10 * 1024 * 1024:
                results.append({
                    "name": label,
                    "path": str(path),
                    "size_bytes": size,
                    "state": state,
                    "hint": hint,
                })

    vbox_root = HOME / "VirtualBox VMs"
    if vbox_root.is_dir():
        for vm_dir in sorted(vbox_root.iterdir()):
            if not vm_dir.is_dir():
                continue
            size = dir_size_bytes(vm_dir)
            if size < 1024 * 1024:
                continue
            state = "running" if vm_dir.name in running_vbox else "stopped"
            results.append({
                "name": f"VirtualBox VM: {vm_dir.name}",
                "path": str(vm_dir),
                "size_bytes": size,
                "state": state,
                "hint": f'Remove in VirtualBox or `VBoxManage unregistervm "{vm_dir.name}" --delete`',
            })

    results.sort(key=lambda r: int(r["size_bytes"]), reverse=True)
    return results


def delete_path(path: Path) -> Optional[str]:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
        return None
    except Exception as e:
        return str(e)


def disk_free_str(path: str = "/System/Volumes/Data") -> str:
    p = path if os.path.exists(path) else "/"
    st = os.statvfs(p)
    total = st.f_blocks * st.f_frsize
    avail = st.f_bavail * st.f_frsize
    return f"{fmt_bytes(avail)} free of {fmt_bytes(total)}"


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Audit and clean stale /tmp agent files, Rust caches, and build artifacts in agent-managed ~/dev projects (DRY-RUN by default)."
    )
    ap.add_argument("--execute", action="store_true", help="Actually delete matched items (default is dry-run)")
    ap.add_argument("--audit", action="store_true", help="Audit mode: show disk breakdown & VMs without deleting")

    # Selectors
    ap.add_argument("--tmp", action="store_true", help="Clean stale /tmp files (LLM/agent tools + user scratch/build dirs)")
    ap.add_argument("--tmp-agent-only", action="store_true", help="Restrict /tmp cleaning strictly to LLM/agent tool files (claude, cursor, grok, agy, sfw)")
    ap.add_argument("--projects", action="store_true", help="Clean Rust target/ and .cargo-home/ ONLY inside agent-managed ~/dev projects")
    ap.add_argument("--extra-caches", action="store_true", help="With --projects, also clean CMake/Python/Zig/Turbo/Next caches inside agent-managed ~/dev projects")
    ap.add_argument("--cargo", action="store_true", help="Clean ~/.cargo/registry/src, old registry/cache crates, and git/checkouts")
    ap.add_argument("--claude-vm", action="store_true", help="Also remove Claude Desktop VM bundles (~11 GiB) if Claude.app is not running")
    ap.add_argument("--all", action="store_true", help="Enable --tmp, --projects, --cargo, and --claude-vm")

    # Tuning
    ap.add_argument("--tmp-age-hours", type=float, default=24.0, help="Only clean /tmp entries older than N hours (default: 24)")
    ap.add_argument("--project-age-days", type=float, default=1.0, help="Only clean ~/dev project caches not modified in N days (default: 1.0; use 0 for all idle targets)")
    ap.add_argument("--cargo-age-days", type=float, default=14.0, help="Only clean ~/.cargo cache entries older than N days (default: 14)")
    ap.add_argument("--dev-root", type=Path, default=HOME / "dev", help="Root dev directory (default: ~/dev)")
    ap.add_argument("--registry-only", action="store_true", help="Only treat ~/dev projects as agent-managed if listed in local Claude/Cursor/Grok/AGY registries (ignore in-repo CLAUDE.md/AGENTS.md markers)")
    ap.add_argument("--json", type=Path, default=None, help="Optional path to write full JSON report")
    ap.add_argument("--verbose", action="store_true", help="Print all discovered agent-managed projects and full candidate lists")
    args = ap.parse_args()

    if args.all:
        args.tmp = True
        args.projects = True
        args.cargo = True
        args.claude_vm = True
    elif args.tmp_agent_only and not (args.tmp or args.projects or args.cargo or args.claude_vm):
        args.tmp = True
    elif not (args.tmp or args.projects or args.cargo or args.claude_vm):
        # Sensible default selection matching the primary workflow
        args.tmp = True
        args.projects = True
        args.cargo = True

    execute = args.execute and not args.audit
    print(f"=== Dev Disk Cleanup ({'EXECUTE' if execute else 'DRY-RUN'}) ===")
    print(f"Time:       {datetime.now().astimezone().isoformat(timespec='seconds')}")
    print(f"Disk space: {disk_free_str()}")
    print(f"Dev root:   {args.dev_root.resolve()}")
    print()

    all_candidates: List[CleanCandidate] = []
    discovered_projects: Dict[Path, AgentProject] = {}

    # 1. /tmp
    if args.tmp:
        tmp_cands = scan_tmp(age_hours=args.tmp_age_hours, agent_only=args.tmp_agent_only)
        all_candidates.extend(tmp_cands)

    # 2. Agent-managed ~/dev projects
    if args.projects:
        discovered_projects = discover_agent_projects(args.dev_root, registry_only=args.registry_only)
        proj_cands = scan_dev_projects(
            discovered_projects,
            age_days=args.project_age_days,
            include_extra_caches=args.extra_caches,
        )
        all_candidates.extend(proj_cands)

    # 3. Global ~/.cargo caches
    if args.cargo:
        cargo_cands = scan_cargo_cache(age_days=args.cargo_age_days)
        all_candidates.extend(cargo_cands)

    # 4. Claude Desktop VM bundle (explicit opt-in)
    if args.claude_vm:
        all_candidates.extend(scan_claude_vm())

    # Print summary by category
    categories = [
        ("tmp-agent", f"/tmp LLM & Agent Tool Leftovers (> {args.tmp_age_hours:g}h)"),
        ("tmp-general", f"/tmp Other User Scratch/Build Files (> {args.tmp_age_hours:g}h)"),
        ("dev-rust", f"Agent-Managed ~/dev Rust Caches (discovered {len(discovered_projects)} agent projects)"),
        ("dev-extra", "Agent-Managed ~/dev Extra Build Caches"),
        ("cargo", f"Global ~/.cargo Caches (> {args.cargo_age_days:g}d)"),
        ("claude-vm", "Claude Desktop VM Bundles"),
    ]

    total_eligible = 0
    total_reclaimed = 0
    total_skipped = 0

    for cat_key, title in categories:
        items = [c for c in all_candidates if c.category == cat_key]
        if not items:
            continue
        eligible = [c for c in items if not c.skipped]
        skipped = [c for c in items if c.skipped]
        elig_bytes = sum(c.size_bytes for c in eligible)
        skip_bytes = sum(c.size_bytes for c in skipped)
        total_eligible += elig_bytes
        total_skipped += skip_bytes

        print(f"--- {title} ---")
        print(f"  Matched: {len(eligible)} item(s) ({fmt_bytes(elig_bytes)})" + (f" | Skipped: {len(skipped)} ({fmt_bytes(skip_bytes)})" if skipped else ""))

        # Sort largest first for readable output
        eligible.sort(key=lambda c: c.size_bytes, reverse=True)
        show_limit = len(eligible) if args.verbose else 20
        for c in eligible[:show_limit]:
            if execute:
                err = delete_path(Path(c.path))
                if err:
                    c.error = err
                    print(f"  [ERR]   {fmt_bytes(c.size_bytes):>10}  {c.path}  ({err})")
                else:
                    c.deleted = True
                    total_reclaimed += c.size_bytes
                    print(f"  [DEL]   {fmt_bytes(c.size_bytes):>10}  {c.path}")
            else:
                age_str = f"{c.age_hours/24:.1f}d" if c.age_hours >= 48 else f"{c.age_hours:.0f}h"
                print(f"  [DRY]   {fmt_bytes(c.size_bytes):>10}  ({age_str:>5}, {c.tool})  {c.path}")

        if len(eligible) > show_limit:
            rest = eligible[show_limit:]
            rest_bytes = sum(c.size_bytes for c in rest)
            if execute:
                for c in rest:
                    err = delete_path(Path(c.path))
                    if err:
                        c.error = err
                    else:
                        c.deleted = True
                        total_reclaimed += c.size_bytes
            print(f"  ... and {len(rest)} more item(s) totaling {fmt_bytes(rest_bytes)} (use --verbose to list all)")

        for c in skipped[:10]:
            print(f"  [SKIP]  {fmt_bytes(c.size_bytes):>10}  {c.path}  -- {c.skip_reason}")
        print()

    if args.verbose and discovered_projects:
        print(f"--- Discovered Agent-Managed Projects in {args.dev_root} ({len(discovered_projects)}) ---")
        for p in sorted(discovered_projects.keys()):
            srcs = ", ".join(sorted(discovered_projects[p].sources))
            print(f"  {p}  [{srcs}]")
        print()

    # Always show VM audit so unused VMs don't hide
    vms = audit_vms()
    if vms:
        vm_total = sum(int(v["size_bytes"]) for v in vms)
        print(f"--- VM & Container Storage Audit ({fmt_bytes(vm_total)} total, not auto-deleted unless --claude-vm) ---")
        for v in vms:
            print(f"  [{str(v['state']).upper():<7}] {fmt_bytes(int(v['size_bytes'])):>10}  {v['name']}")
            print(f"            path: {v['path']}")
            print(f"            tip:  {v['hint']}")
        print()

    print("=== Summary ===")
    if execute:
        print(f"Reclaimed:  {fmt_bytes(total_reclaimed)}")
        print(f"Skipped:    {fmt_bytes(total_skipped)}")
        print(f"Disk space: {disk_free_str()}")
    else:
        print(f"Would free: {fmt_bytes(total_eligible)} (dry-run; pass --execute to delete)")
        print(f"Skipped:    {fmt_bytes(total_skipped)}")
        if not args.claude_vm:
            cvm = scan_claude_vm()
            cvm_bytes = sum(c.size_bytes for c in cvm if not c.skipped)
            if cvm_bytes > 0:
                print(f"Note:       Pass --claude-vm to also reclaim {fmt_bytes(cvm_bytes)} in stopped Claude Desktop VM bundles")
        print(f"Disk space: {disk_free_str()}")

    if args.json:
        payload = {
            "timestamp": datetime.now().astimezone().isoformat(),
            "execute": execute,
            "dev_root": str(args.dev_root.resolve()),
            "discovered_agent_projects": {
                str(p): sorted(proj.sources) for p, proj in sorted(discovered_projects.items())
            },
            "candidates": [asdict(c) for c in all_candidates],
            "vms": vms,
            "total_eligible_bytes": total_eligible,
            "total_reclaimed_bytes": total_reclaimed,
            "total_skipped_bytes": total_skipped,
        }
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(payload, indent=2))
        print(f"JSON report written to: {args.json}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
