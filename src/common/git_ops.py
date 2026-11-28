#!/usr/bin/env python3
"""
git_ops.py — Centralized GitOps and Multi-Forge Engine for PiX OS.

Provides:
- Sovereign & multi-forge auth resolution via pix (Gitea, GitHub, GitLab, SSH).
- Provider-agnostic remote repository creation with graceful offline fallback.
- Scoped worktree pool lifecycle management (<repo>/wt/<slug>).
- Safe worktree publishing (push-wt) with upstream protection guardrails.
- Tiered promotion, soft-archival (wt/archive/<slug>), and workspace cleanup.
- Git repository drift detection and fleet synchronization.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PIX_STORE_PATH = Path.home() / ".config" / "pix" / "store.json"
PIXOS_CONFIG_DIR = Path.home() / ".config" / "pixos"


def load_pix_store() -> Dict[str, Any]:
    """Load ~/.config/pix/store.json safely."""
    if not PIX_STORE_PATH.exists():
        return {}
    try:
        with open(PIX_STORE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def get_active_forge(store: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Retrieve active git forge definition from pix store."""
    if store is None:
        store = load_pix_store()
    forges = store.get("forges", {})
    active_name = store.get("active_forge")
    if active_name and active_name in forges:
        res = dict(forges[active_name])
        res["name"] = active_name
        return res
    if forges:
        first_name = next(iter(forges.keys()))
        res = dict(forges[first_name])
        res["name"] = first_name
        return res
    return None


def get_forge_by_name(name: str, store: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Retrieve a specific git forge by nickname or domain."""
    if store is None:
        store = load_pix_store()
    forges = store.get("forges", {})
    if name in forges:
        res = dict(forges[name])
        res["name"] = name
        return res
    for fname, fdata in forges.items():
        if fdata.get("ssh_host") == name or name in fdata.get("url", ""):
            res = dict(fdata)
            res["name"] = fname
            return res
    return None


def get_forge_token(forge_name: Optional[str] = None) -> Optional[str]:
    """Resolve token for active or named forge from pix."""
    store = load_pix_store()
    target = get_forge_by_name(forge_name, store) if forge_name else get_active_forge(store)
    if target and target.get("token"):
        return target["token"]
    # Fallback to GITEA_TOKEN or GITHUB_TOKEN environment variable
    if forge_name in ("github", "gh") or (target and target.get("type") == "github"):
        return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    return os.environ.get("GITEA_TOKEN")


def get_keyring_identity(name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Retrieve keyring identity from pix store."""
    store = load_pix_store()
    keyring = store.get("keyring", {})
    identities = keyring.get("identities", {})
    active_id = name or keyring.get("active") or store.get("active", {}).get("git")
    if active_id and active_id in identities:
        res = dict(identities[active_id])
        res["account"] = active_id
        return res
    if identities:
        first_id = next(iter(identities.keys()))
        res = dict(identities[first_id])
        res["account"] = first_id
        return res
    return None


_GIT_ROOT_CACHE: Dict[str, str] = {}


def get_git_root(path: Optional[Path] = None) -> Optional[Path]:
    """Find the top-level root of the Git working tree.

    Positive hits cached per resolved path (see repo_toplevel);
    misses never cached.
    """
    target = str(path or os.getcwd())
    key = os.path.realpath(target)
    hit = _GIT_ROOT_CACHE.get(key)
    if hit is not None and os.path.isdir(hit):
        return Path(hit)
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=target, capture_output=True, text=True, timeout=5, check=False
        )
        if res.returncode == 0 and res.stdout.strip():
            top = str(Path(res.stdout.strip()).resolve())
            _GIT_ROOT_CACHE[key] = top
            return Path(top)
    except Exception:
        pass
    return None


def clear_git_root_cache() -> None:
    """Drop cached git roots (tests that relocate repos mid-process)."""
    _GIT_ROOT_CACHE.clear()


def get_base_trunk(repo_path: Optional[Path] = None) -> str:
    """Detect default branch or trunk for repository (live/prod, main, master, or current)."""
    target = str(repo_path or os.getcwd())
    try:
        # Check remote HEAD reference
        res = subprocess.run(
            ["git", "symbolic-ref", "refs/remotes/origin/HEAD"],
            cwd=target, capture_output=True, text=True, timeout=5, check=False
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip().split("/")[-1]

        # Check existing branches
        branches_res = subprocess.run(
            ["git", "branch", "--list"],
            cwd=target, capture_output=True, text=True, timeout=5, check=False
        )
        existing = [b.strip().lstrip("* ") for b in branches_res.stdout.splitlines() if b.strip()]
        for candidate in ("live/prod", "main", "master", "trunk"):
            if candidate in existing:
                return candidate

        # Current branch fallback
        curr_res = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=target, capture_output=True, text=True, timeout=5, check=False
        )
        curr = curr_res.stdout.strip()
        if curr:
            return curr
    except Exception:
        pass
    return "main"


def ensure_git_exclude(repo_path: Path, pattern: str = "wt/") -> bool:
    """Ensure pattern exists in .git/info/exclude without dirtying .gitignore or working tree."""
    try:
        root = get_git_root(repo_path)
        if not root:
            return False
        res = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=str(root), capture_output=True, text=True, check=False
        )
        if res.returncode != 0:
            return False
        git_dir = Path(res.stdout.strip())
        if not git_dir.is_absolute():
            git_dir = (root / git_dir).resolve()
        exclude_file = git_dir / "info" / "exclude"
        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        content = ""
        if exclude_file.exists():
            content = exclude_file.read_text(encoding="utf-8")
        lines = [line.strip() for line in content.splitlines()]
        clean = pattern.strip()
        if clean not in lines and clean.rstrip("/") not in lines:
            with open(exclude_file, "a", encoding="utf-8") as f:
                if content and not content.endswith("\n"):
                    f.write("\n")
                f.write(f"{clean}\n")
        return True
    except Exception:
        return False


def resolve_repo_context(cwd_or_path: Optional[Any] = None) -> Dict[str, Any]:
    """
    Resolve full repository, worktree, remotes, and branch context for a directory.

    Returns:
      is_git: bool
      repo_root: str | None
      is_worktree: bool
      worktree_name: str | None
      worktree_path: str | None
      current_branch: str
      base_branch: str
      upstream_remote: str | None
      origin_remote: str | None
      is_vendor: bool
      vendor_name: str | None
    """
    target = Path(cwd_or_path).resolve() if cwd_or_path else Path.cwd().resolve()
    try:
        top_res = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(target), capture_output=True, text=True, check=False
        )
        if top_res.returncode != 0:
            return {"is_git": False, "repo_root": None, "is_worktree": False}
        top_path = Path(top_res.stdout.strip()).resolve()

        gd_res = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=str(target), capture_output=True, text=True, check=False)
        gcd_res = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=str(target), capture_output=True, text=True, check=False)
        git_dir = Path(gd_res.stdout.strip()) if gd_res.returncode == 0 else Path(".git")
        git_common = Path(gcd_res.stdout.strip()) if gcd_res.returncode == 0 else Path(".git")
        if not git_common.is_absolute():
            git_common = (top_path / git_common).resolve()
        if not git_dir.is_absolute():
            git_dir = (top_path / git_dir).resolve()

        dot_git = top_path / ".git"
        is_worktree = (dot_git.is_file()) or (git_dir != git_common) or (top_path.parent.name == "wt")

        if is_worktree:
            if git_common.name == ".git":
                repo_root = git_common.parent
            else:
                repo_root = top_path.parent.parent if top_path.parent.name == "wt" else top_path
            worktree_path = str(top_path)
            worktree_name = top_path.name
        else:
            repo_root = top_path
            worktree_path = None
            worktree_name = None

        br_res = subprocess.run(["git", "branch", "--show-current"], cwd=str(target), capture_output=True, text=True, check=False)
        curr_branch = br_res.stdout.strip() if br_res.returncode == 0 else ""
        if not curr_branch:
            spawn_meta = top_path / ".pixos-spawn.json"
            if spawn_meta.is_file():
                try:
                    s_meta = json.loads(spawn_meta.read_text(encoding="utf-8"))
                    curr_branch = (s_meta.get("wt_branch") or s_meta.get("branch") or "").strip()
                except Exception:
                    pass
        if not curr_branch:
            refs_res = subprocess.run(
                ["git", "for-each-ref", "--points-at", "HEAD", "--format=%(refname:short)", "refs/heads/"],
                cwd=str(target), capture_output=True, text=True, check=False
            )
            if refs_res.returncode == 0 and refs_res.stdout.strip():
                refs = [r.strip() for r in refs_res.stdout.splitlines() if r.strip()]
                if is_worktree:
                    non_base = [r for r in refs if r not in ("main", "master", "trunk", "live/prod") and not r.startswith("node/")]
                    curr_branch = non_base[0] if non_base else refs[0]
                else:
                    curr_branch = refs[0]

        def _get_remote(name):
            r = subprocess.run(["git", "config", "--get", f"remote.{name}.url"], cwd=str(repo_root), capture_output=True, text=True, check=False)
            return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None

        upstream_url = _get_remote("upstream")
        origin_url = _get_remote("origin")

        source_json = repo_root / "source.json"
        is_vendor = source_json.is_file() or ("Projects/vendor" in str(repo_root))
        vendor_name = None
        if is_vendor:
            if source_json.is_file():
                try:
                    with open(source_json, "r", encoding="utf-8") as f:
                        s_data = json.load(f)
                        vendor_name = s_data.get("name")
                except Exception:
                    pass
            if not vendor_name:
                vendor_name = repo_root.name

        if is_vendor:
            base_branch = "live/prod"
        else:
            base_branch = get_base_trunk(repo_root)

        return {
            "is_git": True,
            "repo_root": str(repo_root),
            "is_worktree": is_worktree,
            "worktree_name": worktree_name,
            "worktree_path": worktree_path,
            "current_branch": curr_branch,
            "base_branch": base_branch,
            "upstream_remote": upstream_url,
            "origin_remote": origin_url,
            "is_vendor": is_vendor,
            "vendor_name": vendor_name,
        }
    except Exception:
        return {"is_git": False, "repo_root": None, "is_worktree": False}



def create_remote_repo(
    repo_name: str,
    private: bool = True,
    forge_name: Optional[str] = None,
    description: str = "PiX OS Managed Repository"
) -> Dict[str, Any]:
    """
    Provider-agnostic remote repository creation.
    Supports Gitea, GitHub, GitLab, and generic SSH bare repos.
    Falls back gracefully if offline or unauthenticated.
    """
    store = load_pix_store()
    forge = get_forge_by_name(forge_name, store) if forge_name else get_active_forge(store)

    if not forge:
        return {
            "success": False,
            "offline": True,
            "error": "No Git forge configured in pix (see: pix forge add)",
            "clone_url": None
        }

    ftype = forge.get("type", "gitea")
    furl = forge.get("url", "").rstrip("/")
    token = forge.get("token") or get_forge_token(forge_name)
    user = forge.get("user")
    ssh_host = forge.get("ssh_host")

    # 1. Gitea / Forgejo REST API
    if ftype in ("gitea", "forgejo"):
        if not furl or not token:
            return {
                "success": False,
                "offline": True,
                "error": f"Forge '{forge.get('name')}' missing URL or token in pix store",
                "clone_url": None
            }
        api_url = f"{furl}/api/v1/user/repos"
        payload = json.dumps({
            "name": repo_name,
            "description": description,
            "private": private,
            "auto_init": False
        }).encode("utf-8")
        headers = {
            "Authorization": f"token {token}",
            "Content-Type": "application/json"
        }
        req = urllib.request.Request(api_url, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                ssh_url = data.get("ssh_url")
                if ssh_host and ssh_url and "@" in ssh_url:
                    # Substitute ssh_host if configured
                    parts = ssh_url.split(":", 1)
                    user_part = parts[0].split("@")[0]
                    ssh_url = f"{user_part}@{ssh_host}:{parts[1]}"
                return {
                    "success": True,
                    "provider": ftype,
                    "repo_name": repo_name,
                    "clone_url": ssh_url or data.get("clone_url"),
                    "http_url": data.get("html_url")
                }
        except urllib.error.HTTPError as e:
            if e.code == 409:  # Already exists
                ssh_url = f"git@{ssh_host or urllib.parse.urlparse(furl).netloc}:{user or 'super'}/{repo_name}.git"
                return {
                    "success": True,
                    "existing": True,
                    "provider": ftype,
                    "repo_name": repo_name,
                    "clone_url": ssh_url
                }
            return {"success": False, "error": f"Gitea API error {e.code}: {e.reason}", "clone_url": None}
        except Exception as e:
            return {"success": False, "offline": True, "error": str(e), "clone_url": None}

    # 2. GitHub
    elif ftype == "github":
        gh_bin = shutil.which("gh")
        if gh_bin:
            cmd = [gh_bin, "repo", "create", repo_name, "--description", description]
            cmd.append("--private" if private else "--public")
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode == 0:
                return {
                    "success": True,
                    "provider": "github",
                    "repo_name": repo_name,
                    "clone_url": f"git@github.com:{user or 'super'}/{repo_name}.git"
                }
        if token:
            api_url = "https://api.github.com/user/repos"
            payload = json.dumps({"name": repo_name, "private": private, "description": description}).encode("utf-8")
            headers = {"Authorization": f"Bearer {token}", "User-Agent": "PiX-OS-git-ops", "Content-Type": "application/json"}
            req = urllib.request.Request(api_url, data=payload, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    return {"success": True, "provider": "github", "clone_url": data.get("ssh_url")}
            except Exception as e:
                return {"success": False, "offline": True, "error": str(e), "clone_url": None}

    # 3. Generic SSH Bare Repository
    elif ftype == "ssh":
        host = ssh_host or forge.get("host") or "localhost"
        base_dir = forge.get("repos_base_dir", "/srv/git")
        remote_path = f"{base_dir}/{repo_name}.git"
        init_cmd = f"mkdir -p '{remote_path}' && git init --bare '{remote_path}'"
        proc = subprocess.run(["ssh", host, init_cmd], capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return {
                "success": True,
                "provider": "ssh",
                "repo_name": repo_name,
                "clone_url": f"git@{host}:{remote_path}"
            }
        return {"success": False, "error": proc.stderr.strip(), "clone_url": None}

    return {"success": False, "error": f"Unsupported forge type '{ftype}'", "clone_url": None}


def create_scoped_worktree(
    repo_path: Path,
    slug: str,
    base_branch: Optional[str] = None
) -> Dict[str, Any]:
    """
    Provisions an isolated worktree under <repo_path>/wt/<slug>.
    Checks out or creates branch wt/<slug> branched from base_branch.
    """
    root = get_git_root(repo_path)
    if not root:
        return {"success": False, "error": f"Not a git repository: {repo_path}"}

    base = base_branch or get_base_trunk(root)
    wt_dir = root / "wt" / slug
    branch_name = f"wt/{slug}"

    ensure_git_exclude(root, "wt/")

    if wt_dir.exists():
        return {
            "success": True,
            "existing": True,
            "worktree_path": str(wt_dir),
            "branch": branch_name,
            "base_branch": base
        }

    wt_dir.parent.mkdir(parents=True, exist_ok=True)

    # Check if branch exists
    chk_br = subprocess.run(
        ["git", "rev-parse", "--verify", branch_name],
        cwd=str(root), capture_output=True, text=True, check=False
    )
    if chk_br.returncode == 0:
        cmd = ["git", "worktree", "add", str(wt_dir), branch_name]
    else:
        cmd = ["git", "worktree", "add", "-b", branch_name, str(wt_dir), base]

    proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return {"success": False, "error": f"git worktree add failed: {proc.stderr.strip()}"}

    return {
        "success": True,
        "worktree_path": str(wt_dir),
        "branch": branch_name,
        "base_branch": base
    }


def unlink_worktree(repo_path: Path, slug: str, delete_branch: bool = False) -> Dict[str, Any]:
    """Remove a worktree under <repo>/wt/<slug> and optionally delete the branch."""
    root = get_git_root(repo_path)
    if not root:
        return {"success": False, "error": f"Not a git repository: {repo_path}"}

    wt_dir = root / "wt" / slug
    branch_name = f"wt/{slug}"

    if wt_dir.exists():
        subprocess.run(["git", "worktree", "remove", "--force", str(wt_dir)], cwd=str(root), capture_output=True, check=False)
        if wt_dir.exists():
            shutil.rmtree(wt_dir, ignore_errors=True)

    subprocess.run(["git", "worktree", "prune"], cwd=str(root), capture_output=True, check=False)

    if delete_branch:
        subprocess.run(["git", "branch", "-D", branch_name], cwd=str(root), capture_output=True, check=False)

    return {"success": True, "slug": slug, "pruned": True}


def push_worktree(
    repo_path: Optional[Path] = None,
    branch: Optional[str] = None,
    remote: str = "origin",
    force_upstream: bool = False
) -> Dict[str, Any]:
    """
    Pushes a worktree branch to target remote (default: origin).
    Enforces strict safety guardrails: blocks pushing worktrees to 'upstream'
    unless explicitly forced.
    """
    root = get_git_root(repo_path)
    if not root:
        return {"success": False, "error": f"Not a git repository: {repo_path or os.getcwd()}"}

    target_branch = branch
    if not target_branch:
        proc = subprocess.run(["git", "branch", "--show-current"], cwd=str(root), capture_output=True, text=True, check=False)
        target_branch = proc.stdout.strip()

    if not target_branch:
        return {"success": False, "error": "Cannot push detached HEAD. Check out a branch first."}

    if remote.lower() == "upstream" and not force_upstream:
        return {
            "success": False,
            "error": "Safety guardrail: Direct push of worktree branches to 'upstream' is rejected. Push to 'origin' instead."
        }

    # Verify remote configured
    rem_chk = subprocess.run(["git", "remote", "get-url", remote], cwd=str(root), capture_output=True, text=True, check=False)
    if rem_chk.returncode != 0:
        return {"success": False, "error": f"Remote '{remote}' is not configured for {root}"}

    push_res = subprocess.run(
        ["git", "push", "-u", remote, f"{target_branch}:{target_branch}"],
        cwd=str(root), capture_output=True, text=True, check=False
    )
    if push_res.returncode != 0:
        return {"success": False, "error": f"git push {remote} {target_branch} failed: {push_res.stderr.strip()}"}

    return {
        "success": True,
        "branch": target_branch,
        "remote": remote,
        "message": f"Successfully pushed {target_branch} -> {remote}/{target_branch}"
    }


def promote_worktree(
    repo_path: Optional[Path] = None,
    branch: Optional[str] = None,
    target_trunk: Optional[str] = None,
    dry_run: bool = False,
    full_test: bool = False,
    archive_prefix: str = "wt/archive"
) -> Dict[str, Any]:
    """
    Promote a worktree branch into canonical trunk (main/master/live/prod).
    - Runs pre-merge test checks.
    - Merges branch into target trunk.
    - Pushes trunk to origin.
    - Soft-archives remote ref to origin/<archive_prefix>/<slug>.
    - Prunes local worktree.
    """
    root = get_git_root(repo_path)
    if not root:
        return {"success": False, "error": f"Not a git repository: {repo_path or os.getcwd()}"}

    target_branch = branch
    if not target_branch:
        proc = subprocess.run(["git", "branch", "--show-current"], cwd=str(root), capture_output=True, text=True, check=False)
        target_branch = proc.stdout.strip()

    trunk = target_trunk or get_base_trunk(root)
    if target_branch == trunk:
        return {"success": False, "error": f"Branch '{target_branch}' is already the base trunk."}

    if dry_run:
        return {
            "success": True,
            "dry_run": True,
            "branch": target_branch,
            "target_trunk": trunk,
            "message": f"[DRY-RUN] Would merge {target_branch} into {trunk}, push origin, and soft-archive."
        }

    # Fast smoke gate if test script exists
    test_script = root / "test_smoke.sh"
    if test_script.is_file() and os.access(test_script, os.X_OK):
        t_res = subprocess.run([str(test_script)], cwd=str(root), capture_output=True, text=True, check=False)
        if t_res.returncode != 0:
            return {"success": False, "error": f"Pre-promotion smoke tests failed:\n{t_res.stderr.strip()}"}

    # Checkout trunk and merge
    co_res = subprocess.run(["git", "checkout", trunk], cwd=str(root), capture_output=True, text=True, check=False)
    if co_res.returncode != 0:
        return {"success": False, "error": f"Failed checking out {trunk}: {co_res.stderr.strip()}"}

    mg_res = subprocess.run(["git", "merge", "--no-ff", "-m", f"Promote {target_branch} into {trunk}", target_branch],
                            cwd=str(root), capture_output=True, text=True, check=False)
    if mg_res.returncode != 0:
        return {"success": False, "error": f"Merge conflict while merging {target_branch} into {trunk}:\n{mg_res.stderr.strip()}"}

    # Push to origin
    push_res = subprocess.run(["git", "push", "origin", trunk], cwd=str(root), capture_output=True, text=True, check=False)

    # Soft-archive remote ref
    slug = target_branch.split("/")[-1]
    archive_ref = f"{archive_prefix}/{slug}"
    archived = False
    arch_proc = subprocess.run(
        ["git", "push", "origin", f"{target_branch}:refs/heads/{archive_ref}"],
        cwd=str(root), capture_output=True, text=True, check=False
    )
    if arch_proc.returncode == 0:
        archived = True
        # Delete original remote branch
        subprocess.run(["git", "push", "origin", "--delete", target_branch], cwd=str(root), capture_output=True, check=False)

    # Unlink local worktree if path matches wt/<slug>
    unlink_worktree(root, slug, delete_branch=True)

    return {
        "success": True,
        "branch": target_branch,
        "target_trunk": trunk,
        "archived_branch": archive_ref if archived else None,
        "pruned_worktree": True,
        "message": f"Successfully promoted {target_branch} into {trunk} and pushed to origin."
    }


def get_repo_drift(
    repo_path: Optional[Path] = None,
    remote: str = "upstream",
    branch: Optional[str] = None
) -> Dict[str, Any]:
    """
    Calculates commit drift (ahead/behind) against a target remote.
    """
    root = get_git_root(repo_path)
    if not root:
        return {"success": False, "error": "Not a git repository"}

    target_branch = branch or get_base_trunk(root)

    # Fetch remote silently with 5s timeout
    subprocess.run(["git", "fetch", remote], cwd=str(root), capture_output=True, timeout=8, check=False)

    remote_ref = f"{remote}/{target_branch}"
    chk_ref = subprocess.run(["git", "rev-parse", "--verify", remote_ref], cwd=str(root), capture_output=True, check=False)
    if chk_ref.returncode != 0:
        # Try remote default branch
        for cand in ("master", "main"):
            if subprocess.run(["git", "rev-parse", "--verify", f"{remote}/{cand}"], cwd=str(root), capture_output=True, check=False).returncode == 0:
                remote_ref = f"{remote}/{cand}"
                break

    rev_res = subprocess.run(
        ["git", "rev-list", "--left-right", "--count", f"HEAD...{remote_ref}"],
        cwd=str(root), capture_output=True, text=True, check=False
    )
    if rev_res.returncode != 0:
        return {"success": False, "error": f"Cannot compare against {remote_ref}"}

    parts = rev_res.stdout.strip().split()
    ahead = int(parts[0]) if len(parts) > 0 else 0
    behind = int(parts[1]) if len(parts) > 1 else 0

    status = "synced"
    if ahead > 0 and behind > 0:
        status = "diverged"
    elif ahead > 0:
        status = "ahead"
    elif behind > 0:
        status = "behind"

    return {
        "success": True,
        "status": status,
        "ahead": ahead,
        "behind": behind,
        "remote_ref": remote_ref,
        "local_branch": target_branch
    }


# --- Forgeless short-pointer sharing (bundle-first) ---

def get_current_branch(repo_path: Optional[Path] = None) -> str:
    """Current branch name or '' when detached / not a repo."""
    target = str(repo_path or os.getcwd())
    try:
        proc = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=target, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return ""


def get_ref_sha(repo_path: Optional[Path] = None, ref: str = "HEAD",
                short: bool = True) -> Optional[str]:
    """Short (default 7) or full SHA for ref; None when unresolvable."""
    target = str(repo_path or os.getcwd())
    flag = "--short" if short else None
    cmd = ["git", "rev-parse"] + ([flag] if flag else []) + [ref]
    try:
        proc = subprocess.run(cmd, cwd=target, capture_output=True,
                              text=True, check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except Exception:
        pass
    return None


def slugify_branch(branch: str) -> str:
    """Filesystem-safe branch slug: '/' -> '-', keep word chars and dots."""
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", branch.strip().strip("/"))
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    return slug or "bundle"


def make_short_pointer(repo_name: str, branch: str, sha: str) -> str:
    """Very short share pointer: <repo>:<branch>@<7-char sha>."""
    return f"{repo_name}:{branch}@{sha[:7]}"


def parse_short_pointer(pointer: str) -> Dict[str, Any]:
    """Split <repo>:<branch>@<sha>; branch keeps any '/' segments."""
    text = (pointer or "").strip()
    if ":" not in text or "@" not in text:
        return {"success": False,
                "error": f"Not a short pointer (want <repo>:<branch>@<sha>): {text!r}"}
    repo, _, rest = text.partition(":")
    branch, _, sha = rest.rpartition("@")
    if not repo or not branch or not sha:
        return {"success": False,
                "error": f"Not a short pointer (want <repo>:<branch>@<sha>): {text!r}"}
    if not re.fullmatch(r"[0-9a-fA-F]{4,40}", sha):
        return {"success": False, "error": f"Bad sha in pointer: {sha!r}"}
    return {"success": True, "repo": repo, "branch": branch, "sha": sha[:7]}


def looks_like_pointer(source: str) -> bool:
    """True when source parses as a short pointer (not a path or URL)."""
    return bool(parse_short_pointer(source).get("success"))


def get_remote_url(repo_path: Optional[Path] = None,
                   remote: str = "origin") -> Optional[str]:
    """Fetch URL for a remote, or None when missing."""
    root = get_git_root(repo_path)
    if not root:
        return None
    proc = subprocess.run(["git", "remote", "get-url", remote], cwd=str(root),
                          capture_output=True, text=True, check=False)
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


def derive_web_url(clone_url: str,
                   forge_base_url: Optional[str] = None) -> Optional[str]:
    """Best-effort web page for a clone URL (forge base wins over guessing)."""
    url = (clone_url or "").strip()
    if not url:
        return None
    path = ""
    if "@" in url and ":" in url and "://" not in url:
        # scp-style: git@host:user/repo.git
        path = url.split(":", 1)[1]
    elif "://" in url:
        path = urllib.parse.urlparse(url).path.lstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if not path:
        return None
    if forge_base_url:
        return f"{forge_base_url.rstrip('/')}/{path}"
    if "://" in url:
        parsed = urllib.parse.urlparse(url)
        return f"{parsed.scheme}://{parsed.netloc}/{path}"
    return None


def _human_bytes(num: int) -> str:
    size = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{num} B"


def forge_share_links(repo_path: Optional[Path] = None,
                      remote: str = "origin",
                      branch: Optional[str] = None) -> Dict[str, Any]:
    """Short pointer plus forge clone/web links for one repo (small scope)."""
    ctx = resolve_repo_context(repo_path or os.getcwd())
    if not ctx.get("is_git"):
        return {"success": False,
                "error": f"Not a git repository: {repo_path or os.getcwd()}"}
    root = Path(ctx["repo_root"])
    current = branch or ctx.get("current_branch") or get_base_trunk(root)
    sha = get_ref_sha(root, current or "HEAD") or get_ref_sha(root, "HEAD")
    if not current or not sha:
        return {"success": False,
                "error": "No branch or commit to share yet (empty repo?)"}
    clone_url = get_remote_url(root, remote)
    forge_base = None
    try:
        forge = get_active_forge()
        if forge and forge.get("url"):
            forge_base = forge["url"]
    except Exception:
        forge_base = None
    web_url = derive_web_url(clone_url, forge_base) if clone_url else None
    pointer = make_short_pointer(root.name, current, sha)
    return {
        "success": True,
        "repo": root.name,
        "root": str(root),
        "branch": current,
        "sha": sha[:7],
        "pointer": pointer,
        "remote": remote,
        "clone_url": clone_url,
        "clone_cmd": f"git clone {clone_url}" if clone_url else None,
        "branch_clone_cmd": (f"git clone -b {current} {clone_url}"
                             if clone_url else None),
        "web_url": web_url,
        "bundle_hint": f"forge bundle --ref {current}",
    }


def create_scope_bundle(repo_path: Optional[Path] = None,
                        ref: Optional[str] = None,
                        out_dir: Optional[str] = None,
                        name: Optional[str] = None,
                        include_all: bool = False) -> Dict[str, Any]:
    """Export one branch (default: current) as a portable .bundle file."""
    ctx = resolve_repo_context(repo_path or os.getcwd())
    if not ctx.get("is_git"):
        return {"success": False,
                "error": f"Not a git repository: {repo_path or os.getcwd()}"}
    root = Path(ctx["repo_root"])
    workdir = Path(ctx.get("worktree_path") or ctx["repo_root"])
    target_ref = ref or ctx.get("current_branch") or "HEAD"
    chk = subprocess.run(["git", "rev-parse", "--verify", target_ref],
                         cwd=str(workdir), capture_output=True, check=False)
    if chk.returncode != 0:
        return {"success": False,
                "error": f"Unknown ref '{target_ref}' in {root.name}"}
    sha = get_ref_sha(workdir, target_ref) or ""
    label = "all" if include_all else slugify_branch(target_ref)
    filename = name or f"{root.name}-{label}-{sha[:7]}.bundle"
    if not filename.endswith(".bundle"):
        filename += ".bundle"
    dest_dir = Path(out_dir).expanduser() if out_dir else Path.cwd()
    dest_dir.mkdir(parents=True, exist_ok=True)
    bundle_path = (dest_dir / filename).resolve()
    if include_all:
        spec = ["--all"]
    elif target_ref in ("HEAD", ctx.get("current_branch")):
        # Record HEAD so `git clone file.bundle` checks out the branch
        # instead of landing on an empty default branch.
        spec = [target_ref, "HEAD"] if target_ref != "HEAD" else ["HEAD"]
    else:
        spec = [target_ref]
    made = subprocess.run(["git", "bundle", "create", str(bundle_path)] + spec,
                          cwd=str(workdir), capture_output=True, text=True,
                          check=False)
    if made.returncode != 0:
        return {"success": False,
                "error": f"git bundle create failed: {made.stderr.strip()}"}
    verify = subprocess.run(["git", "bundle", "verify", str(bundle_path)],
                            cwd=str(workdir), capture_output=True, text=True,
                            check=False)
    if verify.returncode != 0:
        return {"success": False,
                "error": f"Bundle failed verify: {verify.stderr.strip()}"}
    heads_proc = subprocess.run(["git", "bundle", "list-heads", str(bundle_path)],
                                cwd=str(workdir), capture_output=True, text=True,
                                check=False)
    heads = [ln.strip() for ln in heads_proc.stdout.splitlines() if ln.strip()]
    size = bundle_path.stat().st_size
    pointer = make_short_pointer(root.name, target_ref, sha) if sha else ""
    return {
        "success": True,
        "bundle": str(bundle_path),
        "size_bytes": size,
        "size_human": _human_bytes(size),
        "ref": target_ref,
        "sha": sha[:7],
        "pointer": pointer,
        "heads": heads,
        "friend_clone_cmd": f"git clone {bundle_path.name} {root.name}-{label}",
    }


def clone_source(source: str, dest: Optional[str] = None) -> Dict[str, Any]:
    """Clone from a .bundle file or git URL; bare pointers get guidance."""
    text = (source or "").strip()
    if not text:
        return {"success": False, "error": "Nothing to clone (empty source)."}
    if looks_like_pointer(text):
        parsed = parse_short_pointer(text)
        return {"success": False, "is_pointer": True,
                "error": (f"'{text}' is a short pointer label, not a fetchable URL. "
                          f"Ask the sender for the .bundle file "
                          f"({parsed.get('repo')}-{slugify_branch(parsed.get('branch', ''))}-"
                          f"{parsed.get('sha')}.bundle), then clone that file.")}
    cmd = ["git", "clone", text] + ([dest] if dest else [])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        err = (proc.stderr.strip() or proc.stdout.strip() or "unknown error")
        return {"success": False, "source": text, "error": f"git clone failed: {err}"}
    if dest:
        dest_dir = Path(dest)
    else:
        base = Path(text).name
        for suffix in (".bundle", ".git"):
            if base.endswith(suffix):
                base = base[:-len(suffix)]
        dest_dir = Path.cwd() / base
    checked_out = fixup_bundle_checkout(dest_dir)
    msg = f"Cloned {text}" + (f" -> {dest_dir}" if dest else f" -> {dest_dir.name}")
    if checked_out:
        msg += f" (checked out {checked_out})"
    return {"success": True, "source": text, "dest": str(dest_dir),
            "branch": checked_out, "message": msg}


def fixup_bundle_checkout(dest_dir: Path) -> Optional[str]:
    """Checkout the one origin branch when clone left HEAD unborn.

    Bundles made without HEAD (e.g. a non-current branch share) clone
    onto an empty default branch; the real tip sits at origin/<branch>.
    Returns the checked-out branch name, or None when nothing was needed.
    """
    try:
        head = subprocess.run(["git", "rev-parse", "--verify", "HEAD"],
                              cwd=str(dest_dir), capture_output=True,
                              check=False)
        if head.returncode == 0:
            return None
        branches = subprocess.run(
            ["git", "branch", "-r", "--format=%(refname:short)"],
            cwd=str(dest_dir), capture_output=True, text=True, check=False)
        candidates = [b.strip() for b in branches.stdout.splitlines()
                      if b.strip().startswith("origin/")
                      and "HEAD" not in b.strip()]
        if len(candidates) != 1:
            return None
        local = candidates[0].split("/", 1)[1]
        co = subprocess.run(["git", "checkout", local], cwd=str(dest_dir),
                            capture_output=True, check=False)
        return local if co.returncode == 0 else None
    except Exception:
        return None


def list_local_branches(repo_path: Optional[Path] = None) -> List[str]:
    """Sorted local branch names, current branch first when known."""
    target = str(repo_path or os.getcwd())
    try:
        proc = subprocess.run(["git", "branch", "--format=%(refname:short)"],
                              cwd=target, capture_output=True, text=True,
                              check=False)
        branches = sorted(b.strip() for b in proc.stdout.splitlines()
                          if b.strip() and "HEAD" not in b)
    except Exception:
        return []
    current = get_current_branch(repo_path)
    if current in branches:
        branches.remove(current)
        branches.insert(0, current)
    return branches


def prompt_share_plan(branches: List[str], current: str, interactive: bool,
                      input_fn=None, print_fn=None) -> Dict[str, Any]:
    """Branch + outputs + out-dir plan; defaults when not interactive."""
    if input_fn is None:
        input_fn = input
    if print_fn is None:
        print_fn = print
    plan: Dict[str, Any] = {"ref": current or "HEAD", "want_links": True,
                            "want_bundle": True, "out_dir": None}
    if not interactive:
        return plan
    options = branches or ([current] if current else ["HEAD"])
    print_fn("Branch to share:")
    for num, name in enumerate(options, 1):
        marker = " (current)" if name == current else ""
        print_fn(f"  [{num}] {name}{marker}")
    while True:
        try:
            answer = input_fn(f"Branch to share [1]: ").strip()
        except EOFError:
            answer = ""
        if not answer:
            break
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            plan["ref"] = options[int(answer) - 1]
            break
        if answer in options:
            plan["ref"] = answer
            break
        print_fn(f"Unknown branch '{answer}'; pick 1-{len(options)} or a name.")
    while True:
        try:
            mode = input_fn("Share as: [1] links + bundle  [2] links only  "
                            "[3] bundle only [1]: ").strip() or "1"
        except EOFError:
            mode = "1"
        if mode in ("1", "2", "3"):
            break
        print_fn("Pick 1, 2, or 3.")
    plan["want_links"] = mode in ("1", "2")
    plan["want_bundle"] = mode in ("1", "3")
    if plan["want_bundle"]:
        try:
            out = input_fn("Output dir [.]: ").strip()
        except EOFError:
            out = ""
        plan["out_dir"] = out or None
    return plan


def share_scope(repo_path: Optional[Path] = None,
                ref: Optional[str] = None,
                out_dir: Optional[str] = None,
                include_all: bool = False,
                want_links: bool = True,
                want_bundle: bool = True) -> Dict[str, Any]:
    """One-shot share: links and/or bundle for a single ref (small scope)."""
    ctx = resolve_repo_context(repo_path or os.getcwd())
    if not ctx.get("is_git"):
        return {"success": False,
                "error": f"Not a git repository: {repo_path or os.getcwd()}"}
    root = Path(ctx["repo_root"])
    target_ref = ref or ctx.get("current_branch") or "HEAD"
    chk = subprocess.run(["git", "rev-parse", "--verify", target_ref],
                         cwd=str(root), capture_output=True, check=False)
    if chk.returncode != 0:
        return {"success": False,
                "error": f"Unknown ref '{target_ref}' in {root.name}"}
    links = (forge_share_links(root, branch=target_ref) if want_links
             else None)
    if want_links and not (links or {}).get("success"):
        return {"success": False, "links": links, "bundle": None,
                "error": (links or {}).get("error") or "Could not build links."}
    bundle = (create_scope_bundle(root, ref=target_ref, out_dir=out_dir,
                                  include_all=include_all) if want_bundle
              else None)
    if want_bundle and not (bundle or {}).get("success"):
        return {"success": False, "links": links, "bundle": bundle,
                "error": (bundle or {}).get("error") or "Could not build bundle."}
    return {"success": True, "repo": root.name, "ref": target_ref,
            "links": links, "bundle": bundle}
