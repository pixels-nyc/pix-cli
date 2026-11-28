#!/usr/bin/env python3
"""Dev env-bundle: hats + skills + MCP configs as one shippable unit.

The bundle is the "shared for development" piece of the `dev` hub: a
manifest of the local hats, agent skills, and MCP server configs that
make an offloaded agent feel at home on a remote node. `collect` builds
the manifest (hashes + sizes, never file contents); `sync` rsyncs the
source trees to the target node.

Sources (first existing wins per category):
  hats:   ~/pix-hats
  skills: ~/.agents/skills, <repo>/.agents/skills
  mcp:    ~/.config/pixos/mcp.json, ~/.gemini/antigravity-cli/mcp_config.json,
          ~/.vscode/mcp.json, ~/.cursor/mcp.json
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent

HAT_DIRS = (Path.home() / "pix-hats",)

SKILL_DIRS = (
    Path.home() / ".agents" / "skills",
    REPO_ROOT / ".agents" / "skills",
)

MCP_FILES = (
    Path.home() / ".config" / "pixos" / "mcp.json",
    Path.home() / ".gemini" / "antigravity-cli" / "mcp_config.json",
    Path.home() / ".gemini" / "config" / "mcp_config.json",
    Path.home() / ".vscode" / "mcp.json",
    Path.home() / ".cursor" / "mcp.json",
    # Last: fleet-staged copy. Lets post-sync nodes digest-match
    # (staged content == sender's active content) instead of
    # reporting phantom drift forever. Active configs always win.
    Path.home() / ".config" / "pixos" / "dev-mcp" / "mcp.json",
)

ENV_STATUS_TIMEOUT = 20

__all__ = [
    "HAT_DIRS",
    "SKILL_DIRS",
    "MCP_FILES",
    "ENV_STATUS_TIMEOUT",
    "collect_bundle",
    "bundle_summary",
    "bundle_digest",
    "compare_digest",
    "fetch_remote_digests",
    "sync_bundle",
]


def _sha256_file(path: Path) -> Optional[str]:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()[:16]
    except OSError:
        return None


def _scan_tree(root: Path) -> List[Dict[str, Any]]:
    """Relative file entries for a source tree (sorted, capped depth)."""
    entries: List[Dict[str, Any]] = []
    if not root.is_dir():
        return entries
    try:
        files = sorted(p for p in root.rglob("*") if p.is_file())
    except OSError:
        return entries
    for path in files[:2000]:
        try:
            size = path.stat().st_size
        except OSError:
            continue
        entries.append({
            "path": str(path.relative_to(root)),
            "bytes": size,
            "sha": _sha256_file(path),
        })
    return entries


def _first_existing(paths: Tuple[Path, ...]) -> Optional[Path]:
    for cand in paths:
        if cand.exists():
            return cand
    return None


def collect_bundle() -> Dict[str, Any]:
    """Build the env-bundle manifest from local sources."""
    hats_root = _first_existing(HAT_DIRS)
    skills_root = _first_existing(SKILL_DIRS)
    mcp_file = _first_existing(MCP_FILES)
    bundle: Dict[str, Any] = {
        "hats": {"root": str(hats_root) if hats_root else None, "files": []},
        "skills": {"root": str(skills_root) if skills_root else None, "files": []},
        "mcp": {"file": str(mcp_file) if mcp_file else None,
                "bytes": 0, "sha": None},
    }
    if hats_root and hats_root.is_dir():
        bundle["hats"]["files"] = _scan_tree(hats_root)
    if skills_root and skills_root.is_dir():
        bundle["skills"]["files"] = _scan_tree(skills_root)
    if mcp_file and mcp_file.is_file():
        try:
            bundle["mcp"]["bytes"] = mcp_file.stat().st_size
        except OSError:
            bundle["mcp"]["bytes"] = 0
        bundle["mcp"]["sha"] = _sha256_file(mcp_file)
    return bundle


def bundle_summary(bundle: Dict[str, Any]) -> Dict[str, Any]:
    """Compact counts for display / JSON status."""
    hats = bundle.get("hats", {})
    skills = bundle.get("skills", {})
    mcp = bundle.get("mcp", {})
    return {
        "hats": len(hats.get("files", [])),
        "hats_root": hats.get("root"),
        "skills": len(skills.get("files", [])),
        "skills_root": skills.get("root"),
        "mcp": bool(mcp.get("file")),
        "mcp_file": mcp.get("file"),
    }


def compare_digest(local: Dict[str, Any],
                   remote: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Drift verdict of one remote digest vs local (pure).

    Returns {"state", "drifted_parts"} where state is match, drift,
    missing (remote has no bundle data), or unknown (no remote
    digest to compare).
    """
    if remote is None:
        return {"state": "unknown", "drifted_parts": []}
    parts = [p for p in ("hats", "skills", "mcp")
             if local.get(p) != remote.get(p)]
    if not parts:
        return {"state": "match", "drifted_parts": []}
    if all(remote.get(p) in (None, "-") for p in ("hats", "skills", "mcp")):
        return {"state": "missing", "drifted_parts": parts}
    return {"state": "drift", "drifted_parts": parts}


def _remote_digest_cmd() -> str:
    """Remote shell: print this node's bundle digest as JSON.

    Prefers the deployed `dev` CLI; falls back to an inline stdlib
    re-implementation so skewed nodes still answer (same contract as
    bundle_digest: per-part + combined over sorted path/sha pairs).
    """
    fallback = (
        "import hashlib,json,os,pathlib\n"
        "def sha(p):\n"
        " h=hashlib.sha256()\n"
        " try:\n"
        "  f=open(p,'rb')\n"
        " except OSError:\n"
        "  return None\n"
        " with f:\n"
        "  for c in iter(lambda:f.read(65536),b''):\n"
        "   h.update(c)\n"
        " return h.hexdigest()[:16]\n"
        "def scan(r):\n"
        " r=pathlib.Path(r).expanduser()\n"
        " if not r.is_dir():return []\n"
        " try:fs=sorted(p for p in r.rglob('*') if p.is_file())\n"
        " except OSError:return []\n"
        " return [(str(p.relative_to(r)),sha(p)) for p in fs[:2000]]\n"
        "def part(files):\n"
        " ps=sorted(files)\n"
        " if not ps:return '-'\n"
        " h=hashlib.sha256()\n"
        " [h.update(f'{a}\\x00{b}\\x00'.encode()) for a,b in ps]\n"
        " return h.hexdigest()[:16]\n"
        "h=None\n"
        "for c in ('~/pix-hats',):\n"
        " p=pathlib.Path(c).expanduser()\n"
        " if p.exists():h=str(p);break\n"
        "s=None\n"
        "for c in ('~/.agents/skills',):\n"
        " p=pathlib.Path(c).expanduser()\n"
        " if p.exists():s=str(p);break\n"
        "m=None\n"
        "for c in ('~/.config/pixos/mcp.json','~/.gemini/antigravity-cli/mcp_config.json','~/.gemini/config/mcp_config.json','~/.vscode/mcp.json','~/.cursor/mcp.json','~/.config/pixos/dev-mcp/mcp.json'):\n"
        " p=pathlib.Path(c).expanduser()\n"
        " if p.is_file():m=str(p);break\n"
        "hp=part(scan(h)) if h else '-'\n"
        "sp=part(scan(s)) if s else '-'\n"
        "ms=hashlib.sha256(f'mcp\\x00{sha(m)}\\x00'.encode()).hexdigest()[:16] if m else '-'\n"
        "cb=hashlib.sha256(f'{hp}\\x00{sp}\\x00{ms}'.encode()).hexdigest()[:16]\n"
        "print(json.dumps({'hats':hp,'skills':sp,'mcp':ms,'combined':cb}))\n"
    )
    import base64
    blob = base64.b64encode(fallback.encode("utf-8")).decode("ascii")
    inline = ("python3 -c \"import base64;"
              f"exec(base64.b64decode('{blob}').decode('utf-8'))\"")
    return (
        "if command -v dev >/dev/null 2>&1 && "
        "dev env show --json >/dev/null 2>&1 && "
        "dev env digest 2>/dev/null; then true; else "
        + inline + "; fi")


def fetch_remote_digests(hosts: List[str],
                         timeout: int = ENV_STATUS_TIMEOUT,
                         runner=None) -> Dict[str, Dict[str, Any]]:
    """Per-host bundle digests over SSH (never raises, never aborts).

    Returns {host: {"digest": {...}|None, "error": str|None}}. The
    `dev env digest` path prints canonical JSON; the inline fallback
    prints the same shape. Tests inject `runner`.
    """
    try:
        from remote import remote as remote_mod
        build = remote_mod.build_ssh_args
    except Exception:
        build = None

    def _one(host: str) -> Dict[str, Any]:
        cmd = _remote_digest_cmd()
        if build is not None:
            try:
                argv = build(host, cmd, multiplex=True)
            except Exception:
                argv = None
        else:
            argv = None
        if argv is None:
            argv = ["ssh", "-T", "-o", "BatchMode=yes",
                   "-o", "ConnectTimeout=10",
                   "-o", "StrictHostKeyChecking=accept-new", host, cmd]
        run = runner or subprocess.run
        try:
            proc = run(argv, capture_output=True, text=True,
                       timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return {"digest": None, "error": f"ssh to {host} timed out"}
        except OSError as e:
            return {"digest": None, "error": str(e)[:120]}
        if proc.returncode != 0:
            err = (proc.stderr or "").strip().splitlines()
            hint = err[-1] if err else f"ssh to {host} failed"
            if "Could not resolve" in hint or \
                    "Connection timed out" in hint:
                hint = f"unreachable: {host}"
            if "Permission denied" in hint:
                hint = f"ssh auth failed: {host}"
            return {"digest": None, "error": hint[:120]}
        try:
            data = json.loads((proc.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"digest": None, "error": "unparseable digest output"}
        if not isinstance(data, dict) or "combined" not in data:
            return {"digest": None, "error": "unparseable digest output"}
        return {"digest": data, "error": None}

    out: Dict[str, Dict[str, Any]] = {}
    if not hosts:
        return out
    if len(hosts) == 1:
        out[hosts[0]] = _one(hosts[0])
        return out
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(
            max_workers=min(8, len(hosts))) as pool:
        for host, res in zip(hosts, pool.map(_one, hosts)):
            out[host] = res
    return out


def _rsync_tree(src: Path, node: str, dest: str) -> Tuple[bool, str]:
    return _rsync(src, node, dest, is_dir=True)


def _rsync_file(src: Path, node: str, dest: str) -> Tuple[bool, str]:
    # Resolve symlinks: the staged copy must be content, never a
    # dangling remote link (e.g. mcp_config.json -> ../config/...).
    try:
        src = src.resolve()
    except OSError:
        pass
    return _rsync(src, node, dest, is_dir=False)


def _rsync(src: Path, node: str, dest: str,
           is_dir: bool) -> Tuple[bool, str]:
    # mkdir -p first: rsync creates only the leaf, and fresh nodes
    # lack parents (~/.agents/, ~/.config/pixos/). For file dests
    # only the parent is created — never the dest itself.
    if is_dir:
        mkdir_target = dest.rstrip("/") or "."
    else:
        mkdir_target = dest.rsplit("/", 1)[0] if "/" in dest else "."
    mkdir_argv = ["ssh", "-T", "-o", "BatchMode=yes",
                  "-o", "ConnectTimeout=10",
                  "-o", "StrictHostKeyChecking=accept-new",
                  node, f"mkdir -p {mkdir_target}"]
    try:
        subprocess.run(mkdir_argv, capture_output=True, text=True,
                       timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass  # rsync below reports the real failure
    src_arg = f"{src}/" if is_dir else str(src)
    cmd = ["rsync", "-az", "--delete", src_arg, f"{node}:{dest}"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=120, check=False)
    except FileNotFoundError:
        return False, "rsync not installed"
    except subprocess.TimeoutExpired:
        return False, f"rsync to {node} timed out"
    except OSError as e:
        return False, str(e)
    if proc.returncode != 0:
        err = (proc.stderr or "").strip().splitlines()
        msg = err[-1] if err else f"rsync rc={proc.returncode}"
        if "code 127" in msg or "command not found" in msg:
            msg = f"rsync missing on {node} ({msg})"
        return False, msg
    return True, "synced"


def sync_bundle(node: str, bundle: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Rsync hats/skills/MCP sources to a fleet node. Returns per-part status."""
    manifest = bundle or collect_bundle()
    result: Dict[str, Any] = {"node": node, "parts": {}}
    hats_root = manifest.get("hats", {}).get("root")
    if hats_root:
        ok, detail = _rsync_tree(Path(hats_root), node, "~/pix-hats/")
        result["parts"]["hats"] = {"ok": ok, "detail": detail}
    else:
        result["parts"]["hats"] = {"ok": False, "detail": "no local hats dir"}
    skills_root = manifest.get("skills", {}).get("root")
    if skills_root:
        ok, detail = _rsync_tree(Path(skills_root), node, "~/.agents/skills/")
        result["parts"]["skills"] = {"ok": ok, "detail": detail}
    else:
        result["parts"]["skills"] = {"ok": False, "detail": "no local skills dir"}
    mcp_file = manifest.get("mcp", {}).get("file")
    if mcp_file:
        # Single file only: the parent dir may hold credentials
        # (e.g. ~/.gemini/antigravity-cli/ OAuth tokens) that must
        # never fan out to the fleet.
        ok, detail = _rsync_file(Path(mcp_file), node,
                                 "~/.config/pixos/dev-mcp/mcp.json")
        result["parts"]["mcp"] = {"ok": ok, "detail": detail,
                                  "note": "staged under ~/.config/pixos/dev-mcp/"}
    else:
        result["parts"]["mcp"] = {"ok": False, "detail": "no local MCP config"}
    result["ok"] = all(p.get("ok") for p in result["parts"].values())
    return result


def manifest_json(bundle: Optional[Dict[str, Any]] = None) -> str:
    """Pretty JSON manifest (for --json output and tests)."""
    return json.dumps(bundle or collect_bundle(), indent=2)


def bundle_digest(bundle: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Stable per-part digests for drift comparison (slice B).

    Returns {"hats", "skills", "mcp", "combined"}: each part hashes
    its sorted (path, sha) pairs; combined hashes the three part
    digests. Missing sources digest as "-" so absent-vs-present
    always reads as drift. Pure function of the manifest.
    """
    manifest = bundle if bundle is not None else collect_bundle()

    def _part(section: str) -> str:
        files = (manifest.get(section, {}) or {}).get("files", []) or []
        pairs = sorted((str(f.get("path", "")), str(f.get("sha", "")))
                       for f in files if isinstance(f, dict))
        if not pairs:
            return "-"
        h = hashlib.sha256()
        for path, sha in pairs:
            h.update(f"{path}\0{sha}\0".encode("utf-8"))
        return h.hexdigest()[:16]

    def _mcp() -> str:
        mcp = manifest.get("mcp", {}) or {}
        if not mcp.get("file"):
            return "-"
        h = hashlib.sha256()
        h.update(f"mcp\0{mcp.get('sha', '')}\0".encode("utf-8"))
        return h.hexdigest()[:16]

    parts = {"hats": _part("hats"), "skills": _part("skills"),
             "mcp": _mcp()}
    combined = hashlib.sha256(
        f"{parts['hats']}\0{parts['skills']}\0{parts['mcp']}".encode(
            "utf-8")).hexdigest()[:16]
    parts["combined"] = combined
    return parts
