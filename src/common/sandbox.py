"""
PiX OS Tiered Sandboxing Engine.

Provides lightweight namespace and cgroup isolation for agent runs
via Bubblewrap (bwrap) or systemd-run without full VM/container overhead.
"""

import os
import shutil
from typing import List, Optional


def is_bwrap_available() -> bool:
    """Check if bwrap (Bubblewrap) executable is present on host."""
    return shutil.which("bwrap") is not None


def is_systemd_run_available() -> bool:
    """Check if systemd-run executable is present on host."""
    return shutil.which("systemd-run") is not None


def normalize_sandbox_argv(argv: List[str]) -> List[str]:
    """Normalize non-standard or legacy bwrap flags (e.g. '--ro-bind-src' -> '--ro-bind')."""
    if not argv:
        return []
    normalized: List[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--ro-bind-src":
            normalized.append("--ro-bind")
        elif arg == "--bind-src":
            normalized.append("--bind")
        elif arg == "--ro-bind-try-src":
            normalized.append("--ro-bind-try")
        else:
            normalized.append(arg)
        i += 1
    return normalized


def probe_bwrap_capabilities() -> dict:
    """Pre-flight probe Bubblewrap capabilities and user namespace isolation."""
    import subprocess

    bwrap_path = shutil.which("bwrap")
    if not bwrap_path:
        return {
            "available": False,
            "bwrap_path": "",
            "version": "",
            "userns_supported": False,
            "ro_bind_supported": False,
            "error": "bwrap binary not found",
        }

    version = ""
    userns_ok = False
    ro_bind_ok = False
    try:
        ver_proc = subprocess.run([bwrap_path, "--version"], capture_output=True, text=True, timeout=2.0)
        if ver_proc.returncode == 0:
            version = ver_proc.stdout.strip()
    except Exception:
        pass

    try:
        test_cmd = [bwrap_path]
        for p in ("/usr", "/lib64", "/lib", "/bin", "/etc"):
            if os.path.exists(p):
                test_cmd.extend(["--ro-bind", p, p])
        test_cmd.extend(["--dev", "/dev", "--proc", "/proc", "--", "/usr/bin/true"])
        probe_proc = subprocess.run(test_cmd, capture_output=True, text=True, timeout=2.0)
        if probe_proc.returncode == 0:
            ro_bind_ok = True
            userns_ok = True
    except Exception:
        pass

    return {
        "available": True,
        "bwrap_path": bwrap_path,
        "version": version,
        "userns_supported": userns_ok,
        "ro_bind_supported": ro_bind_ok,
        "error": "" if ro_bind_ok else "bwrap execution or bind probe failed",
    }


def build_sandboxed_command(
    cmd_args: List[str],
    mode: str = "none",
    allow_network: bool = True,
    extra_ro_paths: Optional[List[str]] = None,
    extra_rw_paths: Optional[List[str]] = None,
) -> List[str]:
    """Wrap command arguments inside requested sandbox isolation.
    
    Modes:
    - "none": Return command unmodified.
    - "bwrap": User namespace sandbox with ro-bind root, dev/proc, and scratch rw binds.
    - "systemd": systemd-run user scope with memory/CPU limits.
    """
    if mode == "none" or not mode:
        return list(cmd_args)

    if mode == "bwrap":
        bwrap = shutil.which("bwrap") or "bwrap"
        notes_dir = os.path.expanduser("~/notes")
        home_dir = os.path.expanduser("~")

        sandbox_args = [
            bwrap,
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/tmp",
            "--bind", notes_dir, notes_dir,
            "--unshare-pid",
        ]

        if not allow_network:
            sandbox_args.append("--unshare-net")

        for p in extra_ro_paths or []:
            if os.path.exists(p):
                sandbox_args.extend(["--ro-bind", p, p])

        for p in extra_rw_paths or []:
            if os.path.exists(p):
                sandbox_args.extend(["--bind", p, p])

        return normalize_sandbox_argv(sandbox_args + list(cmd_args))

    if mode == "systemd":
        systemd_run = shutil.which("systemd-run") or "systemd-run"
        sandbox_args = [
            systemd_run,
            "--user",
            "--scope",
            "-p", "MemoryMax=8G",
            "-p", "CPUQuota=400%",
        ]
        return sandbox_args + list(cmd_args)

    return list(cmd_args)


def _sandbox_parent_dirs(path, tmpfs_roots):
    """Ancestor dirs of path that live under one of the
    jail tmpfs roots (they start empty and need --dir)."""
    path = os.path.realpath(path)
    out = []
    for root in tmpfs_roots:
        root = os.path.realpath(root)
        if path == root or not path.startswith(root + os.sep):
            continue
        rel = os.path.relpath(path, root)
        parts = rel.split(os.sep)
        for i in range(1, len(parts)):
            out.append(os.path.join(root, *parts[:i]))
    return out


DEGRADE_CPU_QUOTA = "200%"
DEGRADE_RAM_MAX = "4G"
DEGRADE_TASKS_MAX = "250"
DEGRADE_SLICE = "agy.slice"


def build_systemd_scope_argv(spawn_env, program, cargs, workdir):
    """Fallback scope argv when bwrap is unavailable (planning/49 D1).

    systemd-run user scope with quota only — no filesystem isolation.
    Env is stamped via --setenv; workdir via --working-directory.
    Returns argv starting with 'systemd-run'.
    """
    prog = (program if os.path.isabs(program)
            else (shutil.which(program) or program))
    scope_argv = ["systemd-run", "--user", "--scope",
                  f"--slice={DEGRADE_SLICE}",
                  "-p", f"CPUQuota={DEGRADE_CPU_QUOTA}",
                  "-p", f"MemoryMax={DEGRADE_RAM_MAX}",
                  "-p", f"TasksMax={DEGRADE_TASKS_MAX}"]
    for var in sorted(spawn_env or {}):
        scope_argv += ["--setenv", f"{var}={spawn_env[var]}"]
    if workdir and os.path.isdir(workdir):
        scope_argv += ["--working-directory",
                       os.path.abspath(workdir)]
    scope_argv += ["--quiet", "--",
                   os.path.realpath(prog)] + list(cargs or [])
    return scope_argv


def build_run_jail(spawn_env, program, cargs, binds,
                   workdir, harness_key="", account=None,
                   credential_files=None, degrade=False):
    """Strict bwrap jail argv for agent runs (pix semantics).

    Tmpfs home/tmp/shm, ro system binds, required workdir + binds
    (refuses `/`), harness credential/token remaps, credentials via
    --setenv only. Network stays shared (agents call cloud APIs).
    Returns argv starting with 'bwrap'. Raises RuntimeError when
    bwrap, a bind, or the program is missing.

    With degrade=True (planning/49 D1) the return is (argv, posture)
    where posture is {"backend": "bwrap"|"systemd", "warning": str}:
    missing bwrap falls back to a quota-only systemd scope with a
    loud warning instead of raising; missing systemd-run too refuses
    with a remediation hint. degrade=False preserves the strict
    legacy contract (argv only, raise without bwrap).

    credential_files carries caller-resolved paths (or None):
    agy_named_token, agy_token_file, muse_auth, muse_active.
    """
    if not shutil.which("bwrap"):
        if not degrade:
            raise RuntimeError("bwrap not found in PATH "
                               "(install bubblewrap or drop --sandbox)")
        if not shutil.which("systemd-run"):
            raise RuntimeError(
                "sandbox unavailable: neither bwrap nor systemd-run "
                "found in PATH (install bubblewrap, or run on a "
                "systemd host, or drop --sandbox)")
        argv = build_systemd_scope_argv(spawn_env, program, cargs,
                                       workdir)
        return argv, {"backend": "systemd",
                     "warning": ("bwrap not found; degraded to quota-only "
                                 "systemd scope (no filesystem isolation)")}  # noqa: E501
    home = os.path.expanduser("~")
    tmpfs_roots = [home, "/tmp", "/dev/shm"]
    # --clearenv first: without it bwrap inherits the host env and
    # --setenv only adds, leaking host secrets (found by live probe).
    argv = ["bwrap", "--unshare-uts", "--unshare-ipc",
           "--die-with-parent", "--clearenv"]
    for root in ("/usr", "/bin", "/sbin", "/lib", "/lib64",
                 "/etc"):
        if os.path.exists(root):
            argv += ["--ro-bind", root, root]
    argv += ["--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/tmp", "--tmpfs", "/dev/shm",
            "--tmpfs", home]
    resolved_binds = []
    for b in [workdir] + list(binds or []):
        if not b:
            continue
        if os.path.realpath(b) == "/":
            raise RuntimeError("refusing to bind / into the "
                               "sandbox")
        if not os.path.exists(b):
            raise RuntimeError(f"sandbox bind missing: {b}")
        resolved_binds.append(os.path.realpath(b))
    if harness_key == "agy":
        for cred_dir in (
                os.path.join(home, ".gemini",
                             "antigravity-cli"),
                os.path.join(home, ".config", "agy")):
            if os.path.isdir(cred_dir):
                resolved_binds.append(
                    os.path.realpath(cred_dir))
    prog = (program if os.path.isabs(program)
            else (shutil.which(program) or program))
    if not prog or not os.path.exists(prog):
        raise RuntimeError(f"sandbox program missing: "
                           f"{program}")
    ro_files = [os.path.realpath(prog)]
    if os.path.realpath(prog) != os.path.abspath(prog):
        ro_files.append(os.path.abspath(prog))
    if os.path.basename(prog) == "agy":
        sibling = os.path.join(os.path.dirname(
            os.path.abspath(prog)), "agy.bin")
        if os.path.exists(sibling):
            ro_files.append(os.path.realpath(sibling))
    creds = credential_files or {}
    if harness_key == "agy" and account:
        named_tok = creds.get("agy_named_token")
        token_file = creds.get("agy_token_file")
        if named_tok and token_file and os.path.isfile(named_tok):
            ro_files.append((os.path.realpath(named_tok),
                             os.path.realpath(token_file)))
    if harness_key in ("muse", "muse-code", "meta") and account:
        prof_auth = creds.get("muse_auth")
        active_auth = creds.get("muse_active")
        if prof_auth and active_auth and os.path.isfile(prof_auth):
            ro_files.append((os.path.realpath(prof_auth),
                             os.path.realpath(active_auth)))
    parents = []
    for b in resolved_binds:
        parents += _sandbox_parent_dirs(b, tmpfs_roots)
    for f in ro_files:
        path = f[1] if isinstance(f, tuple) else f
        parents += _sandbox_parent_dirs(path, tmpfs_roots)
    for d in sorted(set(parents), key=len):
        argv += ["--dir", d]
    for b in resolved_binds:
        argv += ["--bind", b, b]
    for f in ro_files:
        if isinstance(f, tuple):
            argv += ["--ro-bind", f[0], f[1]]
        else:
            argv += ["--ro-bind", f, f]
    for var in sorted(spawn_env):
        argv += ["--setenv", var, str(spawn_env[var])]
    argv += ["--setenv", "HOME", home,
            "--setenv", "PATH", "/usr/bin:/bin"]
    if harness_key == "agy":
        argv += ["--setenv", "AGY_SKIP_SYSTEMD", "1"]
    argv += [os.path.realpath(prog)] + list(cargs)
    argv = normalize_sandbox_argv(argv)
    if degrade:
        return argv, {"backend": "bwrap", "warning": ""}
    return argv


# Env vars the jail builder always stamps beyond the spawn manifest.
AUDIT_ALWAYS_ENV = frozenset({"HOME", "PATH", "AGY_SKIP_SYSTEMD"})


def audit_sandbox_argv(argv, manifest):
    """Pure argv-vs-manifest audit (planning/49 D2). No execution.

    manifest: {"spawn_env": {var: val}, "binds": [paths],
               "program": realpath}. Returns a list of problem strings
    ([] when clean): every manifest bind must appear as a --bind
    target, every --setenv var must come from the manifest or the
    always-stamped set, and the program must be ro-bound.
    """
    problems = []
    argv = normalize_sandbox_argv(list(argv or []))
    manifest = manifest or {}
    want_env = dict(manifest.get("spawn_env") or {})
    want_binds = {os.path.realpath(b) for b in (manifest.get("binds") or [])
                  if b}
    want_prog = manifest.get("program")

    setenv_vars = {}
    i = 0
    while i < len(argv):
        if argv[i] == "--setenv" and i + 2 < len(argv):
            setenv_vars[argv[i + 1]] = argv[i + 2]
            i += 3
        else:
            i += 1
    for var in sorted(setenv_vars):
        if var not in want_env and var not in AUDIT_ALWAYS_ENV:
            problems.append(f"env var not in spawn manifest: {var}")

    bind_targets = set()
    i = 0
    while i < len(argv):
        if argv[i] == "--bind" and i + 2 < len(argv):
            try:
                bind_targets.add(os.path.realpath(argv[i + 2]))
            except Exception:
                bind_targets.add(argv[i + 2])
            i += 3
        else:
            i += 1
    for b in sorted(want_binds):
        if b not in bind_targets:
            problems.append(f"manifest bind missing from argv: {b}")

    if want_prog:
        ro_targets = set()
        i = 0
        while i < len(argv):
            if argv[i] == "--ro-bind" and i + 2 < len(argv):
                ro_targets.add(argv[i + 1])
                ro_targets.add(argv[i + 2])
                i += 3
            else:
                i += 1
        if os.path.realpath(want_prog) not in ro_targets:
            problems.append(
                f"program not ro-bound into jail: {want_prog}")
    return problems
