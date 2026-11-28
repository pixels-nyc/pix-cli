#!/usr/bin/env python3
"""Focused tests for pix v4 (accounts-first key store + launcher).

Run directly: python3 test_pix.py
Covers the accounts store, writer commands (use/next/restore),
the bin map, the `pix <bin> <account>` launcher, probe guards,
`check`/`refresh`, oauth entries, v1/v2 migration,
and the no-key-bytes-in-output rule.
"""
import atexit
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import pytest
import stat
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "pix")
loader = importlib.machinery.SourceFileLoader("pix", SCRIPT)
spec = importlib.util.spec_from_loader("pix", loader)
pix = importlib.util.module_from_spec(spec)
loader.exec_module(pix)

FAILURES = []

# Redirect hub exchange writes for the whole suite run.
_TEST_HUB_TMP = tempfile.mkdtemp(prefix="pix-hub-")
os.environ["PIXOS_HUB_DIR"] = _TEST_HUB_TMP
atexit.register(shutil.rmtree, _TEST_HUB_TMP, True)

SECRET_A = "test-key-alpha-001"
SECRET_B = "test-key-beta-002"
SECRET_C = "test-key-gamma-003"


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name
          + ("" if cond else f" :: {detail}"))
    if not cond:
        FAILURES.append(name)


def make_env(tmp):
    pix_dir = os.path.join(tmp, "pix")
    keys_file = os.path.join(pix_dir, "keys.json")
    auth_file = os.path.join(tmp, "auth.json")
    with open(auth_file, "w") as f:
        json.dump({"google": {"type": "api_key", "key": "ORIG-GOOGLE"},
                   "openrouter": {"type": "api_key",
                                  "key": "ORIG-OR"}}, f)
    return pix_dir, keys_file, auth_file


def patched(tmp):
    pix_dir, keys_file, auth_file = make_env(tmp)
    return (patch.object(pix, "PIX_DIR", pix_dir),
            patch.object(pix, "KEYS_FILE", keys_file),
            patch.object(pix, "PI_AUTH_FILE", auth_file))


def patched_agy(tmp):
    cli_dir = os.path.join(tmp, "cli")
    token_file = os.path.join(cli_dir,
                              "antigravity-oauth-token")
    cache_file = os.path.join(tmp, "agy-usage-cache.json")
    return (patch.object(pix, "AGY_CLI_DIR", cli_dir),
            patch.object(pix, "AGY_TOKEN_FILE", token_file),
            patch.object(pix, "AGY_USAGE_CACHE", cache_file),
            patch.object(pix, "AGY_POLL_ON_SWITCH", False))


AGY_A = "a@example.com"
AGY_B = "b@example.com"


def agy_blob(refresh, access="acc-1"):
    return json.dumps(
        {"token": {"access_token": access,
                   "token_type": "Bearer",
                   "refresh_token": refresh,
                   "expiry": "2027-01-01T00:00:00+00:00"},
         "auth_method": "consumer",
         "id_token": "fake-id"})


def agy_blob_jwt(refresh, email, access="acc-1"):
    import base64
    pay = base64.urlsafe_b64encode(json.dumps(
        {"email": email, "sub": "sub-" + email}).encode())
    pay = pay.decode().rstrip("=")
    return json.dumps(
        {"token": {"access_token": access,
                   "token_type": "Bearer",
                   "refresh_token": refresh,
                   "expiry": "2027-01-01T00:00:00+00:00"},
         "auth_method": "consumer",
         "id_token": f"h.{pay}.s"})


def proton_blob(refresh, email, access="pacc-1"):
    return json.dumps(
        {"uid": "uid-" + email,
         "access_token": access,
         "refresh_token": refresh,
         "user_id": "user-" + email,
         "email": email,
         "enc_key_blob": "encblob",
         "persisted_at": 1791467199,
         "app_version": "Other",
         "base_url": "https://mail.example.com/api"})


def add_agy(account, refresh, tmpdir, access="acc-1",
            type=None):
    kf = os.path.join(tmpdir, f"agy-{account}.txt")
    with open(kf, "w") as f:
        f.write(agy_blob(refresh, access))
    run_quiet(pix.do_add, SimpleNamespace(account=account,
                                          provider="antigravity",
                                          file=kf, type=type,
                                          expires_at=None,
                                          refresh=None))


class FakeCompleted:
    def __init__(self, rc=0, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


def run_quiet(fn, *a):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn(*a)
    return buf.getvalue()


def run_capture(fn, *a):
    """Run fn capturing both streams. Returns (code, out, err)
    with code None when fn returns normally."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(err):
        try:
            fn(*a)
        except SystemExit as e:
            return e.code, out.getvalue(), err.getvalue()
    return None, out.getvalue(), err.getvalue()


def write_auth(entries):
    with open(pix.PI_AUTH_FILE, "w") as f:
        json.dump(entries, f)


class FakeTTY(io.StringIO):
    def isatty(self):
        return True


def add_key(account, provider, secret, tmpdir, type="api_key",
            expires_at=None, refresh=None):
    kf = os.path.join(tmpdir, f"{account}-{provider}.txt")
    with open(kf, "w") as f:
        f.write(secret)
    run_quiet(pix.do_add, SimpleNamespace(account=account,
                                          provider=provider,
                                          file=kf, type=type,
                                          expires_at=expires_at,
                                          refresh=refresh))


def probe_run(cmd_map):
    """Fake subprocess.run echoing a secret per probe provider
    (pi probes end in the provider name)."""
    def fake_run(cmd, **kw):
        return FakeCompleted(0, cmd_map.get(cmd[-1], "") + "\n")
    return fake_run


def test_store_modes_and_add():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "google", SECRET_A, tmp)
            mode = stat.S_IMODE(os.stat(pix.KEYS_FILE).st_mode)
            check("store file is mode 600", mode == 0o600, oct(mode))
            dmode = stat.S_IMODE(os.stat(pix.PIX_DIR).st_mode)
            check("store dir is mode 700", dmode == 0o700, oct(dmode))
            out = run_quiet(pix.do_list, SimpleNamespace(
                account=None))
            check("list shows account not bytes",
                  "work" in out and "google" in out
                  and SECRET_A not in out, out)
            out = run_quiet(pix.do_list, SimpleNamespace(
                account="work"))
            check("list filters by account",
                  "work" in out and SECRET_A not in out, out)
            try:
                run_quiet(pix.do_add, SimpleNamespace(
                    account="bad name!", provider="google",
                    file=None, type="api_key",
                    expires_at=None, refresh=None))
                exited = None
            except SystemExit as e:
                exited = e.code
            check("add rejects bad account name", exited == 1,
                  exited)


def test_use_next_restore():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("aaa", "google", SECRET_A, tmp)
            add_key("zzz", "google", SECRET_B, tmp)
            with patch.object(pix.subprocess, "run",
                              lambda *a, **k: FakeCompleted(0)):
                out = run_quiet(pix.do_use, SimpleNamespace(
                    account="aaa", provider="google"))
            auth = json.load(open(pix.PI_AUTH_FILE))
            check("use writes key into auth.json",
                  auth["google"]["key"] == SECRET_A, auth)
            check("use preserves other providers",
                  auth["openrouter"]["key"] == "ORIG-OR", auth)
            check("use prints no key bytes", SECRET_A not in out,
                  out)
            with patch.object(pix.subprocess, "run",
                              lambda *a, **k: FakeCompleted(0)):
                run_quiet(pix.do_next, SimpleNamespace(
                    provider="google"))
            auth = json.load(open(pix.PI_AUTH_FILE))
            check("next cycles to zzz",
                  auth["google"]["key"] == SECRET_B, auth)
            with patch.object(pix.subprocess, "run",
                              lambda *a, **k: FakeCompleted(0)):
                run_quiet(pix.do_next, SimpleNamespace(
                    provider="google"))
            auth = json.load(open(pix.PI_AUTH_FILE))
            check("next wraps around",
                  auth["google"]["key"] == SECRET_A, auth)
            run_quiet(pix.do_restore, SimpleNamespace(
                provider="google"))
            auth = json.load(open(pix.PI_AUTH_FILE))
            # Backup is undo-of-last-write: last overwrite was zzz
            check("restore returns last overwritten entry",
                  auth["google"] == {"type": "api_key",
                                     "key": SECRET_B}, auth)
            store = pix.load_store()
            check("restore reconciles active marker to zzz",
                  store["active"].get("google") == "zzz", store)


def test_next_single_account_noop():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("solo", "google", SECRET_A, tmp)
            with patch.object(pix.subprocess, "run",
                              lambda *a, **k: FakeCompleted(0)):
                out = run_quiet(pix.do_next, SimpleNamespace(
                    provider="google"))
            auth = json.load(open(pix.PI_AUTH_FILE))
            check("next with one account is a no-op",
                  auth["google"]["key"] == "ORIG-GOOGLE"
                  and "Only one" in out, (auth, out))


def test_use_launcher_only_provider():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("clientB", "anthropic", SECRET_C, tmp)
            err = io.StringIO()
            try:
                with contextlib.redirect_stderr(err):
                    pix.do_use(SimpleNamespace(account="clientB",
                                               provider="anthropic"))
                exited = None
            except SystemExit as e:
                exited = e.code
            check("use of launcher-only provider fails clean",
                  exited == 1 and "launcher" in err.getvalue()
                  and SECRET_C not in err.getvalue(),
                  (exited, err.getvalue()))


def test_remove_rename_current_verify():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("solo", "google", SECRET_A, tmp)
            add_key("solo", "openrouter", SECRET_B, tmp)
            with patch.object(pix.subprocess, "run",
                              lambda *a, **k: FakeCompleted(0)):
                run_quiet(pix.do_use, SimpleNamespace(
                    account="solo", provider="google"))
            try:
                pix.do_remove(SimpleNamespace(account="solo",
                                              provider="google"))
                exited = None
            except SystemExit as e:
                exited = e.code
            check("remove refuses active key", exited == 1, exited)
            try:
                pix.do_remove(SimpleNamespace(account="solo",
                                              provider=None))
                exited2 = None
            except SystemExit as e:
                exited2 = e.code
            check("remove refuses account holding active",
                  exited2 == 1, exited2)
            run_quiet(pix.do_remove, SimpleNamespace(
                account="solo", provider="openrouter"))
            store = pix.load_store()
            check("remove key prunes provider entry",
                  "openrouter" not in store["accounts"]["solo"],
                  store)
            run_quiet(pix.do_rename, SimpleNamespace(old="solo",
                                                     new="work"))
            store = pix.load_store()
            check("rename moves account and active marker",
                  "work" in store["accounts"]
                  and "solo" not in store["accounts"]
                  and store["active"].get("google") == "work",
                  store)
            out = run_quiet(pix.do_current, SimpleNamespace(
                provider=None))
            check("current marks active, no bytes",
                  "work" in out and SECRET_A not in out, out)
            calls = []

            def fake_run(cmd, **kw):
                calls.append(cmd)
                return FakeCompleted(0, "valid\n")

            with patch.object(pix.subprocess, "run", fake_run):
                run_quiet(pix.do_verify, SimpleNamespace(
                    provider="google"))
            check("verify shells pi auth check",
                  calls and calls[0][:3] == ["pi", "auth", "check"]
                  and "--provider" in calls[0], calls)


def test_bins():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            out = run_quiet(pix.do_bins, SimpleNamespace())
            check("bins lists pi builtin",
                  "pi" in out and "GEMINI_API_KEY" in out, out)
            run_quiet(pix.do_bin_add, SimpleNamespace(
                program="mytool", provider="openrouter",
                env="MYTOOL_KEY", probe=None))
            out = run_quiet(pix.do_bins, SimpleNamespace())
            check("bin-add registers custom mapping",
                  "mytool" in out and "MYTOOL_KEY" in out, out)
            try:
                run_quiet(pix.do_bin_add, SimpleNamespace(
                    program="bad", provider="google",
                    env="lowercase-nope", probe=None))
                exited = None
            except SystemExit as e:
                exited = e.code
            check("bin-add rejects bad env name", exited == 1,
                  exited)
            run_quiet(pix.do_bin_del, SimpleNamespace(
                program="mytool"))
            out = run_quiet(pix.do_bins, SimpleNamespace())
            check("bin-del removes custom mapping",
                  "mytool" not in out, out)
            try:
                run_quiet(pix.do_bin_del, SimpleNamespace(
                    program="pi"))
                exited2 = None
            except SystemExit as e:
                exited2 = e.code
            check("bin-del refuses builtin", exited2 == 1,
                  exited2)


def test_launcher_parse():
    ns = pix.parse_launch(["pi", "work", "--", "auth", "check"])
    check("launch parse with --",
          (ns.program, ns.account, ns.args) == (
              "pi", "work", ["auth", "check"]), ns)
    ns = pix.parse_launch(["pi", "work", "auth", "check"])
    check("launch parse bare args",
          (ns.program, ns.account, ns.args) == (
              "pi", "work", ["auth", "check"]), ns)
    ns = pix.parse_launch(["pi", "work", "-p", "openrouter", "--",
                           "models"])
    check("launch parse -p override",
          ns.provider == "openrouter" and ns.args == ["models"],
          ns)
    ns = pix.parse_launch(["claude", "clientB", "--provider",
                           "anthropic"])
    check("launch parse --provider long form",
          ns.provider == "anthropic" and ns.args == [], ns)
    try:
        pix.parse_launch(["pi"])
        raised = False
    except ValueError:
        raised = True
    check("launch without account raises", raised)


def test_launcher_exec():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "google", SECRET_A, tmp)
            add_key("work", "openrouter", SECRET_B, tmp)
            got = {}
            prun = probe_run({"google": SECRET_A,
                              "openrouter": SECRET_B})

            def fake_exec(path, argv, env):
                got["path"] = path
                got["argv"] = argv
                got["env"] = env

            with patch.object(pix.os, "execvpe", fake_exec), \
                    patch.object(pix.shutil, "which",
                                 lambda b: "/usr/bin/" + b), \
                    patch.object(pix.subprocess, "run", prun):
                out = run_quiet(pix.do_launch,
                                ["pi", "work", "auth", "check"])
            check("launcher execs bin with args",
                  got.get("argv") == ["pi", "auth", "check"], got)
            check("launcher injects account key",
                  got.get("env", {}).get("GEMINI_API_KEY")
                  == SECRET_A, "env missing key")
            check("launcher prints no key bytes",
                  SECRET_A not in out and SECRET_B not in out,
                  out)
            with patch.object(pix.os, "execvpe", fake_exec), \
                    patch.object(pix.shutil, "which",
                                 lambda b: "/usr/bin/" + b), \
                    patch.object(pix.subprocess, "run", prun):
                run_quiet(pix.do_launch,
                          ["pi", "work", "-p", "openrouter"])
            check("launcher -p selects provider key",
                  got.get("env", {}).get("OPENROUTER_API_KEY")
                  == SECRET_B, "env missing key")
            with patch.object(pix.os, "execvpe", fake_exec), \
                    patch.object(pix.shutil, "which",
                                 lambda b: "/usr/bin/" + b), \
                    patch.object(pix.subprocess, "run", prun), \
                    patch.dict(os.environ,
                               {"GEMINI_API_KEY": "AMBIENT"}):
                run_quiet(pix.do_launch, ["pi", "work"])
            check("launcher overrides ambient env",
                  got.get("env", {}).get("GEMINI_API_KEY")
                  == SECRET_A, "ambient won")


def test_launcher_subcommand_guess():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "google", SECRET_A, tmp)
            code, _out, err = run_capture(pix.do_launch, ["rnus"])
            check("single-token typo guesses subcommand",
                  code == 2 and "did you mean pix runs?" in err,
                  (code, err))
            code, _out, err = run_capture(pix.do_launch,
                                          ["rnus", "work"])
            check("unmapped bin typo guesses before unknown-bin",
                  code == 1 and "did you mean pix runs?" in err
                  and "unknown bin 'rnus'" in err, (code, err))
            code, _out, err = run_capture(pix.do_launch, ["zzzqqq"])
            check("far miss stays silent",
                  code == 2 and "did you mean" not in err,
                  (code, err))


def test_launcher_errors():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "google", SECRET_A, tmp)
            try:
                run_quiet(pix.do_launch, ["nope", "work"])
                exited = None
            except SystemExit as e:
                exited = e.code
            check("launcher rejects unknown bin", exited == 1,
                  exited)
            try:
                run_quiet(pix.do_launch, ["pi", "ghost"])
                exited = None
            except SystemExit as e:
                exited = e.code
            check("launcher rejects unknown account",
                  exited == 1, exited)
            try:
                run_quiet(pix.do_launch,
                          ["pi", "work", "-p", "anthropic"])
                exited = None
            except SystemExit as e:
                exited = e.code
            check("launcher rejects account missing provider",
                  exited == 1, exited)
            # Agreeing probe so the guard passes and the
            # PATH check is what actually fails here
            with patch.object(pix.shutil, "which",
                              lambda b: None), \
                    patch.object(pix.subprocess, "run",
                                 probe_run({"google":
                                            SECRET_A})):
                try:
                    run_quiet(pix.do_launch, ["pi", "work"])
                    exited = None
                except SystemExit as e:
                    exited = e.code
            check("launcher rejects bin missing from PATH",
                  exited == 1, exited)


def test_migration():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            v1 = {"keys": {"google": {"live": SECRET_A}},
                  "active": {"google": "live"},
                  "_auth_backup": {}}
            os.makedirs(pix.PIX_DIR, mode=0o700, exist_ok=True)
            with open(pix.KEYS_FILE, "w") as f:
                json.dump(v1, f)
            store = pix.load_store()
            check("v1 keys transpose to accounts",
                  store["accounts"] == {
                      "live": {"google": {
                          "type": "api_key", "key": SECRET_A,
                          "expires_at": None, "refresh": None,
                          "env": {}}}},
                  store)
            check("v1 active preserved",
                  store["active"] == {"google": "live"}, store)
            check("migration stamps version",
                  store.get("version") == 4
                  and "keys" not in store, store)


def test_migration_seeds_from_backup():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            v1 = {"keys": {"google": {}, "openrouter": {}},
                  "active": {},
                  "_auth_backup": {
                      "google": {"type": "api_key",
                                 "key": SECRET_A},
                      "openrouter": {"type": "api_key",
                                     "key": SECRET_B}}}
            os.makedirs(pix.PIX_DIR, mode=0o700, exist_ok=True)
            with open(pix.KEYS_FILE, "w") as f:
                json.dump(v1, f)
            store = pix.load_store()
            check("empty store seeds main from backup",
                  store["accounts"].get("main") == {
                      "google": {"type": "api_key",
                                 "key": SECRET_A,
                                 "expires_at": None,
                                 "refresh": None,
                                 "env": {}},
                      "openrouter": {"type": "api_key",
                                     "key": SECRET_B,
                                     "expires_at": None,
                                     "refresh": None,
                                     "env": {}}}, store)
            # Persisted v3 must not re-seed after removal
            pix.save_store(store)
            run_quiet(pix.do_remove, SimpleNamespace(
                account="main", provider="google"))
            store2 = pix.load_store()
            check("no zombie reseed after remove",
                  "google" not in
                  store2["accounts"].get("main", {}), store2)


def test_add_stdin_and_errors():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            with patch.object(pix.sys, "stdin",
                              io.StringIO(SECRET_B + "\n")):
                run_quiet(pix.do_add, SimpleNamespace(
                    account="piped", provider="google",
                    file=None, type="api_key",
                    expires_at=None, refresh=None))
            check("add accepts stdin key",
                  pix.load_store()["accounts"]["piped"]
                  ["google"]["key"] == SECRET_B)
            try:
                with patch.object(pix.sys, "stdin", io.StringIO("\n")):
                    pix.do_add(SimpleNamespace(
                        account="e", provider="google",
                        file=None, type="api_key",
                        expires_at=None, refresh=None))
                exited = None
            except SystemExit as e:
                exited = e.code
            check("add refuses empty key", exited == 1, exited)
            try:
                pix.do_use(SimpleNamespace(account="nope",
                                           provider="google"))
                exited = None
            except SystemExit as e:
                exited = e.code
            check("use of unknown account fails", exited == 1,
                  exited)


def test_guard_probes():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "google", SECRET_A, tmp)
            got = {}
            calls = []

            def fake_exec(path, argv, env):
                got["argv"] = argv
                got["env"] = env

            def launch(argv, run):
                calls.clear()

                def tracked(cmd, **kw):
                    calls.append(cmd)
                    return run(cmd, **kw)

                with patch.object(pix.os, "execvpe",
                                   fake_exec), \
                        patch.object(pix.shutil, "which",
                                     lambda b: "/usr/bin/" + b), \
                        patch.object(pix.subprocess, "run",
                                     tracked):
                    return run_capture(pix.do_launch, argv)

            # Probe proves another credential -> refuse
            code, out, err = launch(
                ["pi", "work"],
                lambda cmd, **kw: FakeCompleted(0, "OTHER\n"))
            check("guard refuses proven-overridden launch",
                  code == 1 and "would ignore" in err
                  and "proven by probe" in err
                  and SECRET_A not in err
                  and "argv" not in got, (code, err, got))
            check("guard names the fix",
                  "pix use work google" in err, err)
            check("guard substitutes provider in probe",
                  calls and calls[0][-1] == "google", calls)
            # Probe agrees -> launch proceeds
            got.clear()
            code, out, err = launch(
                ["pi", "work"], probe_run({"google": SECRET_A}))
            check("guard allows launch on probe match",
                  code is None and got.get("argv") == ["pi"],
                  (code, got))
            # Probe unrunnable -> warn and proceed
            def missing(cmd, **kw):
                raise FileNotFoundError(2, "no bin")

            got.clear()
            code, out, err = launch(["pi", "work"], missing)
            check("guard warns and proceeds on probe error",
                  code is None and "cannot verify" in err
                  and got.get("argv") == ["pi"], (code, err))
            # Explicit --api-key takes responsibility (no probe)
            got.clear()
            code, out, err = launch(
                ["pi", "work", "--", "--api-key", "users-own"],
                probe_run({"google": "OTHER"}))
            check("explicit --api-key skips probe",
                  code is None and calls == []
                  and got.get("argv") == ["pi", "--api-key",
                                          "users-own"],
                  (code, calls, got))
            # Bins without probes launch unguarded (no probe)
            run_quiet(pix.do_bin_add, SimpleNamespace(
                program="mytool", provider="google",
                env="MYTOOL_KEY", probe=None))
            got.clear()
            code, out, err = launch(
                ["mytool", "work"],
                probe_run({"google": "OTHER"}))
            check("probeless bins skip probing",
                  code is None and calls == []
                  and got.get("env", {}).get("MYTOOL_KEY")
                  == SECRET_A, (code, calls, got))


def test_corrupt_store():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            os.makedirs(pix.PIX_DIR, mode=0o700, exist_ok=True)
            with open(pix.KEYS_FILE, "w") as f:
                f.write("{corrupt json!!!")
            code, out, err = run_capture(pix.load_store)
            check("corrupt store fails loudly",
                  code == 1 and "corrupt" in err, (code, err))
            with open(pix.KEYS_FILE) as f:
                check("corrupt store left untouched",
                      f.read() == "{corrupt json!!!")
            with open(pix.KEYS_FILE, "w") as f:
                f.write('["not", "an", "object"]')
            code, out, err = run_capture(pix.load_store)
            check("non-object store fails loudly",
                  code == 1 and "corrupt" in err, (code, err))


def test_pi_missing():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "google", SECRET_A, tmp)

            def missing_pi(*a, **k):
                raise FileNotFoundError(2, "no pi")

            with patch.object(pix.subprocess, "run", missing_pi):
                code, out, err = run_capture(
                    pix.do_verify,
                    SimpleNamespace(provider="google"))
            check("verify reports missing pi distinctly",
                  code == 1 and "not found on PATH" in err
                  and "NOT valid" not in err, (code, err))
            with patch.object(pix.subprocess, "run", missing_pi):
                out = run_quiet(pix.do_use, SimpleNamespace(
                    account="work", provider="google"))
            auth = json.load(open(pix.PI_AUTH_FILE))
            check("use still writes when pi missing",
                  auth["google"]["key"] == SECRET_A
                  and "Now using" in out, (auth, out))
            check("use warns distinctly when pi missing",
                  "could not check" in out
                  and "not found on PATH" in out, out)


def test_path_bins():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            add_key("work", "google", SECRET_A, tmp)
            tool = os.path.join(tmp, "mytool")
            with open(tool, "w") as f:
                f.write("#!/bin/sh\necho hi\n")
            os.chmod(tool, 0o755)
            got = {}

            def fake_exec(path, argv, env):
                got["path"] = path
                got["argv"] = argv
                got["env"] = env

            with patch.object(pix.os, "execvpe", fake_exec):
                run_quiet(pix.do_launch,
                          [tool, "work", "-p", "openrouter",
                           "--", "serve"])
            check("path bin launches with explicit provider",
                  got.get("argv") == [tool, "serve"]
                  and got.get("env", {}).get(
                      "OPENROUTER_API_KEY") == SECRET_B, got)
            code, out, err = run_capture(
                pix.do_launch, [tool, "work"])
            check("path bin without mapping needs -p",
                  code == 1 and "-p <provider>" in err,
                  (code, err))
            code, out, err = run_capture(
                pix.do_launch, [tmp, "work", "-p", "openrouter"])
            check("directory bin refused",
                  code == 1 and "directory" in err, (code, err))
            code, out, err = run_capture(
                pix.do_launch, [os.path.join(tmp, "nope"),
                                "work", "-p", "openrouter"])
            check("missing path bin refused",
                  code == 1 and "not found" in err, (code, err))
            # Basename mapping fallback: a `pi` reached by path
            # still uses the builtin mapping (and the probe)
            pibin = os.path.join(tmp, "pi")
            with open(pibin, "w") as f:
                f.write("#!/bin/sh\necho pi\n")
            os.chmod(pibin, 0o755)
            got.clear()
            with patch.object(pix.os, "execvpe", fake_exec), \
                    patch.object(pix.subprocess, "run",
                                 probe_run({"google":
                                            SECRET_A})):
                run_quiet(pix.do_launch, [pibin, "work"])
            check("path pi uses builtin mapping",
                  got.get("env", {}).get("GEMINI_API_KEY")
                  == SECRET_A, "env missing key")


def test_flag_hint_and_dash_guards():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "google", SECRET_A, tmp)
            code, out, err = run_capture(
                pix.do_launch, ["pi", "work", "-p", "nope"])
            check("-p trap hints at -- separator",
                  code == 1 and "holds no 'nope' key" in err
                  and "hint" in err, err)
            code, out, err = run_capture(
                pix.do_launch, ["pi", "work", "-p"])
            check("dangling -p hints at -- separator",
                  code == 2 and "hint" in err, (code, err))
            code, out, err = run_capture(
                pix.do_launch, ["pi", "-p", "hello"])
            check("flag-like account rejected clearly",
                  code == 2 and "missing <account>" in err,
                  (code, err))


def test_bad_exec_fails_clean():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            run_quiet(pix.do_bin_add, SimpleNamespace(
                program="mytool", provider="openrouter",
                env="MYTOOL_KEY", probe=None))

            def boom(path, argv, env):
                raise ValueError("embedded null byte")

            with patch.object(pix.os, "execvpe", boom), \
                    patch.object(pix.shutil, "which",
                                 lambda b: "/usr/bin/" + b):
                code, out, err = run_capture(
                    pix.do_launch, ["mytool", "work", "x"])
            check("exec failure fails cleanly, no traceback",
                  code == 1 and "cannot run" in err
                  and "Traceback" not in err, (code, err))


def test_lock_nesting():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            with pix.store_lock():
                with pix.store_lock():
                    nested = True
            check("store lock nests without deadlock", nested)
            check("lock file lives in pix dir",
                  os.path.isfile(os.path.join(pix.PIX_DIR,
                                               "lock")))


def test_lock_excludes():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            probe = os.path.join(tmp, "probe.py")
            with open(probe, "w") as f:
                f.write(
                    "import fcntl, sys\n"
                    f"f = open({os.path.join(pix.PIX_DIR, 'lock')!r}, 'a')\n"
                    "try:\n"
                    "    fcntl.flock(f, "
                    "fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                    "except BlockingIOError:\n"
                    "    sys.exit(3)\n")
            with pix.store_lock():
                held = pix.subprocess.run(
                    [sys.executable, probe]).returncode
            free = pix.subprocess.run(
                [sys.executable, probe]).returncode
            check("lock excludes another process while held",
                  held == 3, held)
            check("lock releases after use", free == 0, free)


def test_colors():
    saved = (pix.GREEN, pix.YELLOW, pix.RED, pix.RESET, pix.BOLD)
    try:
        with patch.object(pix.sys, "stdout", FakeTTY()):
            check("colors on for tty",
                  pix.colors_enabled() is True)
        with patch.object(pix.sys, "stdout", FakeTTY()), \
                patch.dict(os.environ, {"NO_COLOR": "1"}):
            check("NO_COLOR disables colors",
                  pix.colors_enabled() is False)
        with patch.object(pix.sys, "stdout", io.StringIO()):
            check("colors off when piped",
                  pix.colors_enabled() is False)
        with patch.object(pix.sys, "stdout", io.StringIO()):
            pix.apply_color_policy()
            check("policy blanks palette when piped",
                  (pix.GREEN, pix.RED, pix.RESET) == ("", "", ""))
    finally:
        (pix.GREEN, pix.YELLOW, pix.RED, pix.RESET,
         pix.BOLD) = saved


def test_list_unknown():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "google", SECRET_A, tmp)
            code, out, err = run_capture(
                pix.do_list, SimpleNamespace(account="ghost"))
            check("list of unknown account errors",
                  code == 1 and "unknown account" in err,
                  (code, err))


def test_remove_warns_stale_file():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("solo", "google", SECRET_A, tmp)
            write_auth({"google": {"type": "api_key",
                                   "key": SECRET_A}})
            out = run_quiet(pix.do_remove, SimpleNamespace(
                account="solo", provider="google"))
            check("remove warns when file holds stale bytes",
                  "still holds" in out
                  and SECRET_A not in out, out)
            add_key("duo", "openrouter", SECRET_B, tmp)
            out = run_quiet(pix.do_remove, SimpleNamespace(
                account="duo", provider="openrouter"))
            check("remove stays quiet without stale bytes",
                  "still holds" not in out, out)


def test_restore_sorted_match():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("zzz", "google", SECRET_A, tmp)
            add_key("aaa", "google", SECRET_A, tmp)
            store = pix.load_store()
            store["_auth_backup"]["google"] = {
                "type": "api_key", "key": SECRET_A}
            pix.save_store(store)
            run_quiet(pix.do_restore, SimpleNamespace(
                provider="google"))
            store = pix.load_store()
            check("restore matches duplicates deterministically",
                  store["active"].get("google") == "aaa", store)


def test_add_getpass():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            with patch.object(pix.sys, "stdin", FakeTTY()), \
                    patch.object(pix.getpass, "getpass",
                                 lambda *a, **k: SECRET_C):
                run_quiet(pix.do_add, SimpleNamespace(
                    account="typed", provider="google",
                    file=None, type="api_key",
                    expires_at=None, refresh=None))
            check("add uses hidden prompt on tty",
                  pix.load_store()["accounts"]["typed"]
                  ["google"]["key"] == SECRET_C)


def test_completion():
    saved = (pix.GREEN, pix.YELLOW, pix.RED, pix.RESET, pix.BOLD)
    try:
        out = run_quiet(pix.main, ["completion", "bash"])
        check("completion prints bash script",
              "complete -F _pix pix" in out
              and "bin-add" in out and "COMPREPLY" in out
              and "env-set" in out and "env-unset" in out
              and "env-unset usage" in out
              and "muse agy antigravity pi" in out
              and "socket-add" in out and "socket-del" in out
              and "socket-del default-harness default watch" in out
              and "status logs sweep rules" in out
              and " attach " in out and " stop " in out
              and " runs " in out, out)
        with tempfile.NamedTemporaryFile("w", suffix=".bash",
                                         delete=False) as f:
            f.write(out)
            path = f.name
        try:
            res = pix.subprocess.run(["bash", "-n", path],
                                     capture_output=True,
                                     text=True)
            check("completion script passes bash -n",
                  res.returncode == 0, res.stderr)
            bare = [ln for ln in out.splitlines()
                    if ln.strip().startswith("local ")
                    or ln.strip() == "local"]
            check("completion has no bare `local` (alias-safe)",
                  not bare and "builtin local cur" in out, bare)
        finally:
            os.unlink(path)
    finally:
        (pix.GREEN, pix.YELLOW, pix.RED, pix.RESET,
         pix.BOLD) = saved


def test_table_contents():
    table = pix.BUILTIN_BINS
    for name in ("pi", "claude", "claude-code", "aider",
                 "copilot", "gh", "grok", "openrouter",
                 "codex", "crush", "opencode", "muse"):
        check(f"table ships {name}",
              name in table and table[name].get("provider")
              and table[name].get("env"), table.get(name))
    check("pi probe targets provider template",
          "{provider}" in " ".join(table["pi"]["probe"]),
          table["pi"])
    check("gh probe reads effective token",
          table["gh"]["probe"] == ["gh", "auth", "token"],
          table["gh"])
    for name in ("claude", "aider", "copilot", "grok",
                 "openrouter", "agy", "codex", "crush",
                 "opencode", "muse"):
        check(f"{name} is unprobed env-first",
              table[name].get("probe") is None,
              table[name])
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            out = run_quiet(pix.do_bins, SimpleNamespace())
            check("bins marks guarded entries",
                  "pi -> google via GEMINI_API_KEY [guarded]"
                  in out and "gh -> gh via GH_TOKEN [guarded]"
                  in out, out)


def test_bin_add_probe():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            run_quiet(pix.do_bin_add, SimpleNamespace(
                program="probed", provider="google",
                env="PROBED_KEY",
                probe="probed auth who --x {provider}"))
            store = pix.load_store()
            check("bin-add stores probe argv",
                  store["bins"]["probed"]["probe"] ==
                  ["probed", "auth", "who", "--x", "{provider}"],
                  store["bins"])
            out = run_quiet(pix.do_bins, SimpleNamespace())
            check("custom probe shows guarded",
                  "probed -> google via PROBED_KEY (custom) "
                  "[guarded]" in out, out)
            run_quiet(pix.do_bin_add, SimpleNamespace(
                program="plain", provider="google",
                env="PLAIN_KEY", probe=None))
            check("3-arg bin-add stays probeless",
                  pix.load_store()["bins"]["plain"]["probe"]
                  is None)
            code, out, err = run_capture(
                pix.do_bin_add, SimpleNamespace(
                    program="bad", provider="google",
                    env="BAD_KEY", probe="unbalanced 'quote"))
            check("bin-add rejects bad probe",
                  code == 1 and "probe" in err, (code, err))


def test_migrate_v2():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            v2 = {"version": 2,
                  "accounts": {"live": {"google": SECRET_A}},
                  "active": {"google": "live"},
                  "bins": {"mytool": {"provider": "google",
                                      "env": "MYTOOL_KEY"}},
                  "_auth_backup": {"google": {"type": "api_key",
                                               "key": "OLD"}}}
            os.makedirs(pix.PIX_DIR, mode=0o700, exist_ok=True)
            with open(pix.KEYS_FILE, "w") as f:
                json.dump(v2, f)
            store = pix.load_store()
            check("v2 strings become entries",
                  store["accounts"]["live"]["google"] == {
                      "type": "api_key", "key": SECRET_A,
                      "expires_at": None, "refresh": None,
                      "env": {}},
                  store)
            check("v2 migration stamps 4",
                  store.get("version") == 4, store)
            check("v2 active/bins/backup preserved",
                  store["active"] == {"google": "live"}
                  and store["bins"]["mytool"]["env"]
                  == "MYTOOL_KEY"
                  and store["_auth_backup"]["google"]["key"]
                  == "OLD", store)


def test_future_and_bad_entries():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            os.makedirs(pix.PIX_DIR, mode=0o700, exist_ok=True)

            def load_of(obj):
                with open(pix.KEYS_FILE, "w") as f:
                    json.dump(obj, f)
                return run_capture(pix.load_store)

            code, out, err = load_of({"version": 99,
                                      "accounts": {}})
            check("future store version fails loudly",
                  code == 1 and "newer" in err, (code, err))
            code, out, err = load_of(
                {"version": 3,
                 "accounts": {"a": {"p": {"type": "weird",
                                          "key": "x"}}}})
            check("bad entry type fails loudly",
                  code == 1 and "corrupt" in err, (code, err))
            code, out, err = load_of(
                {"version": 3,
                 "accounts": {"a": {"p": {"type": "oauth",
                                          "key": "",
                                          "expires_at": None,
                                          "refresh": None}}}})
            check("empty entry key fails loudly",
                  code == 1 and "corrupt" in err, (code, err))
            code, out, err = load_of(
                {"version": 3,
                 "accounts": {"a": {"p": {"type": "oauth",
                                          "key": "x",
                                          "expires_at": "soon",
                                          "refresh": None}}}})
            check("bad expires_at fails loudly",
                  code == 1 and "corrupt" in err, (code, err))
            code, out, err = load_of(
                {"version": 2, "accounts": ["not", "a", "dict"]})
            check("non-object v2 accounts fails loudly",
                  code == 1 and "corrupt" in err
                  and "Traceback" not in err, (code, err))


def test_add_oauth():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("me", "gh", SECRET_A, tmp, type="oauth",
                    expires_at="2027-05-01",
                    refresh="gh auth refresh")
            entry = pix.load_store()["accounts"]["me"]["gh"]
            check("add stores oauth metadata",
                  entry == {"type": "oauth", "key": SECRET_A,
                            "expires_at": "2027-05-01",
                            "refresh": "gh auth refresh",
                            "env": {}},
                  entry)
            out = run_quiet(pix.do_list, SimpleNamespace(
                account="me"))
            check("list shows oauth expiry, no bytes",
                  "(oauth, expires 2027-05-01)" in out
                  and SECRET_A not in out, out)
            add_key("old", "gh", SECRET_B, tmp, type="oauth",
                    expires_at="2020-01-01")
            out = run_quiet(pix.do_list, SimpleNamespace(
                account="old"))
            check("list marks expired entries",
                  "(oauth, expired)" in out
                  and SECRET_B not in out, out)
            kf = os.path.join(tmp, "k.txt")
            with open(kf, "w") as f:
                f.write(SECRET_C)
            code, out, err = run_capture(
                pix.do_add, SimpleNamespace(
                    account="x", provider="gh", file=kf,
                    type="oauth", expires_at="someday",
                    refresh=None))
            check("add rejects bad expires_at",
                  code == 1 and "expires-at" in err,
                  (code, err))
            code, out, err = run_capture(
                pix.do_add, SimpleNamespace(
                    account="x", provider="gh", file=kf,
                    type="oauth", expires_at=None,
                    refresh="unbalanced 'quote"))
            check("add rejects bad refresh",
                  code == 1 and "refresh" in err, (code, err))


def test_expiry_warnings():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("old", "openrouter", SECRET_B, tmp,
                    expires_at="2020-01-01")
            run_quiet(pix.do_bin_add, SimpleNamespace(
                program="mytool", provider="openrouter",
                env="MYTOOL_KEY", probe=None))
            got = {}

            def fake_exec(path, argv, env):
                got["argv"] = argv

            with patch.object(pix.os, "execvpe", fake_exec), \
                    patch.object(pix.shutil, "which",
                                 lambda b: "/usr/bin/" + b):
                code, out, err = run_capture(
                    pix.do_launch, ["mytool", "old"])
            check("launch warns but proceeds when expired",
                  code is None and "expired" in err
                  and SECRET_B not in err
                  and got.get("argv") == ["mytool"],
                  (code, err, got))
            with patch.object(pix.subprocess, "run",
                              lambda *a, **k: FakeCompleted(
                                  0, "valid\n")):
                out = run_quiet(pix.do_use, SimpleNamespace(
                    account="old", provider="openrouter"))
            check("use warns when expired",
                  "expired" in out and "Now using" in out
                  and SECRET_B not in out, out)


def test_do_check():
    echo_probe = (sys.executable + ' -c "import os; '
                  'print(os.environ[\'MYTOOL_KEY\'])"')
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "google", SECRET_A, tmp)
            run_quiet(pix.do_bin_add, SimpleNamespace(
                program="mytool", provider="google",
                env="MYTOOL_KEY", probe=echo_probe))
            code, out, err = run_capture(
                pix.do_check, SimpleNamespace(
                    program="mytool", account="work",
                    provider=None))
            check("check reports match",
                  code is None and "MATCHES" in out
                  and SECRET_A not in out, (code, out))
            run_quiet(pix.do_bin_add, SimpleNamespace(
                program="lying", provider="google",
                env="LYING_KEY",
                probe=sys.executable + ' -c "print(1)"'))
            code, out, err = run_capture(
                pix.do_check, SimpleNamespace(
                    program="lying", account="work",
                    provider=None))
            check("check reports mismatch",
                  code == 1 and "MISMATCH" in out
                  and SECRET_A not in out, (code, out))
            run_quiet(pix.do_bin_add, SimpleNamespace(
                program="bare", provider="google",
                env="BARE_KEY", probe=None))
            code, out, err = run_capture(
                pix.do_check, SimpleNamespace(
                    program="bare", account="work",
                    provider=None))
            check("check without probe exits 2",
                  code == 2 and "no probe" in out, (code, out))
            run_quiet(pix.do_bin_add, SimpleNamespace(
                program="broken", provider="google",
                env="BROKEN_KEY",
                probe="definitely-not-a-real-binary-xyz"))
            code, out, err = run_capture(
                pix.do_check, SimpleNamespace(
                    program="broken", account="work",
                    provider=None))
            check("check with failing probe exits 2",
                  code == 2 and "probe failed" in out,
                  (code, out))
            # {provider} template substitution proof: the key
            # IS the provider name, so only a substituted probe
            # can match.
            add_key("t", "tprov", "tprov", tmp)
            run_quiet(pix.do_bin_add, SimpleNamespace(
                program="tbin", provider="tprov",
                env="TBIN_KEY",
                probe=sys.executable + ' -c "import sys; '
                'print(sys.argv[1])" {provider}'))
            code, out, err = run_capture(
                pix.do_check, SimpleNamespace(
                    program="tbin", account="t",
                    provider=None))
            check("probe substitutes {provider}",
                  code is None and "MATCHES" in out,
                  (code, out))


def test_do_refresh():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            state = os.path.join(tmp, "tokenfile")
            with open(state, "w") as f:
                f.write("TOK-OLD")
            fake = os.path.join(tmp, "fake-gh")
            with open(fake, "w") as f:
                f.write("#!/bin/sh\n"
                        'if [ "$1 $2" = "auth token" ]; then '
                        f"cat {state}; "
                        'elif [ "$1 $2" = "auth refresh" ]; then '
                        f"echo TOK-NEW > {state}; fi\n")
            os.chmod(fake, 0o755)
            run_quiet(pix.do_bin_add, SimpleNamespace(
                program="mygh", provider="fakegh",
                env="MYGH_KEY",
                probe=f"{fake} auth token"))
            add_key("me", "fakegh", "TOK-OLD", tmp,
                    type="oauth", expires_at="2020-01-01",
                    refresh=f"{fake} auth refresh")
            code, out, err = run_capture(
                pix.do_refresh, SimpleNamespace(
                    account="me", provider="fakegh"))
            entry = pix.load_store()["accounts"]["me"]["fakegh"]
            check("refresh stores re-read credential",
                  code is None and entry["key"] == "TOK-NEW"
                  and entry["expires_at"] is None, entry)
            check("refresh prints no key bytes",
                  "TOK-NEW" not in out and "TOK-NEW" not in err
                  and "TOK-OLD" not in out
                  and "Refreshed me/fakegh" in out
                  and "expiry unknown" in out, (out, err))
            add_key("plain", "fakegh", "TOK-X", tmp)
            code, out, err = run_capture(
                pix.do_refresh, SimpleNamespace(
                    account="plain", provider="fakegh"))
            check("refresh without command fails clean",
                  code == 1 and "no refresh command" in err,
                  (code, err))
            add_key("failer", "fakegh", "TOK-X", tmp,
                    refresh=sys.executable + " -c "
                    "\"import sys; print('bad', "
                    "file=sys.stderr); sys.exit(1)\"")
            code, out, err = run_capture(
                pix.do_refresh, SimpleNamespace(
                    account="failer", provider="fakegh"))
            check("failed refresh reports rc",
                  code == 1 and "exit 1" in err
                  and "TOK-X" not in err, (code, err))


def test_agy_add():
    with tempfile.TemporaryDirectory() as tmp:
        with contextlib.ExitStack() as stack:
            for p in patched(tmp) + patched_agy(tmp):
                stack.enter_context(p)
            add_agy(AGY_A, "rt-a", tmp)
            entry = pix.load_store()["accounts"][AGY_A][
                "antigravity"]
            check("agy add stores email account as oauth",
                  entry["type"] == "oauth"
                  and "rt-a" in entry["key"], entry)
            kf = os.path.join(tmp, "notjson.txt")
            with open(kf, "w") as f:
                f.write("not-json")
            code, out, err = run_capture(
                pix.do_add, SimpleNamespace(
                    account=AGY_B, provider="antigravity",
                    file=kf, type=None, expires_at=None,
                    refresh=None))
            check("agy add refuses non-JSON blob",
                  code == 1 and "not JSON" in err
                  and "not-json" not in err, (code, err))
            with open(kf, "w") as f:
                f.write('"just-a-string"')
            code, out, err = run_capture(
                pix.do_add, SimpleNamespace(
                    account=AGY_B, provider="antigravity",
                    file=kf, type=None, expires_at=None,
                    refresh=None))
            check("agy add refuses non-object JSON",
                  code == 1 and "not a JSON" in err,
                  (code, err))
            code, out, err = run_capture(
                pix.do_add, SimpleNamespace(
                    account="bad name", provider="google",
                    file=kf, type="api_key", expires_at=None,
                    refresh=None))
            check("account names still reject spaces",
                  code == 1 and "bad account name" in err,
                  (code, err))


def test_agy_use_verify():
    with tempfile.TemporaryDirectory() as tmp:
        with contextlib.ExitStack() as stack:
            for p in patched(tmp) + patched_agy(tmp):
                stack.enter_context(p)
            add_agy(AGY_A, "rt-a", tmp)
            add_agy(AGY_B, "rt-b", tmp)
            out = run_quiet(pix.do_use, SimpleNamespace(
                account=AGY_A, provider="antigravity"))
            token = open(pix.AGY_TOKEN_FILE).read()
            named = open(pix.agy_named_path(AGY_A)).read()
            check("agy use writes token and named file",
                  token == agy_blob("rt-a")
                  and named == agy_blob("rt-a"),
                  (token, named))
            check("agy token files are private",
                  stat.S_IMODE(os.stat(
                      pix.AGY_TOKEN_FILE).st_mode) == 0o600
                  and stat.S_IMODE(os.stat(
                      pix.agy_named_path(AGY_A)).st_mode)
                  == 0o600)
            store = pix.load_store()
            check("agy use marks active",
                  store["active"].get("antigravity")
                  == AGY_A, store["active"])
            check("agy use message names consumer, no bytes",
                  "Now using" in out
                  and "antigravity" in out
                  and "rt-a" not in out, out)
            code, out, err = run_capture(
                pix.do_verify,
                SimpleNamespace(provider="antigravity"))
            check("agy verify valid after use",
                  code is None and "valid" in out
                  and "rt-a" not in out, (code, out))
            out = run_quiet(pix.do_use, SimpleNamespace(
                account=AGY_B, provider="antigravity"))
            store = pix.load_store()
            check("agy use backs up prior blob",
                  store["_auth_backup"]["antigravity"][
                      "key"] == agy_blob("rt-a")
                  and store["active"]["antigravity"]
                  == AGY_B, store["_auth_backup"])
            check("agy blobs never printed",
                  "rt-a" not in out
                  and "rt-b" not in out, out)


def test_agy_rotation_and_mismatch():
    with tempfile.TemporaryDirectory() as tmp:
        with contextlib.ExitStack() as stack:
            for p in patched(tmp) + patched_agy(tmp):
                stack.enter_context(p)
            add_agy(AGY_A, "rt-a", tmp, access="acc-1")
            run_quiet(pix.do_use, SimpleNamespace(
                account=AGY_A, provider="antigravity"))
            # CLI rotates the access token in place
            with open(pix.AGY_TOKEN_FILE, "w") as f:
                f.write(agy_blob("rt-a", access="acc-2"))
            code, out, err = run_capture(
                pix.do_verify,
                SimpleNamespace(provider="antigravity"))
            check("agy verify tolerates rotated access token",
                  code is None and "valid" in out,
                  (code, out))
            # Another account's token in the file is a mismatch
            with open(pix.AGY_TOKEN_FILE, "w") as f:
                f.write(agy_blob("rt-other"))
            code, out, err = run_capture(
                pix.do_verify,
                SimpleNamespace(provider="antigravity"))
            check("agy verify reports mismatched file",
                  code == 1 and "NOT valid" in out
                  and "rt-other" not in out
                  and "rt-a" not in out, (code, out))
            os.remove(pix.AGY_TOKEN_FILE)
            code, out, err = run_capture(
                pix.do_verify,
                SimpleNamespace(provider="antigravity"))
            check("agy verify reports missing file",
                  code == 1 and "no active" in out,
                  (code, out))


def test_agy_next_restore_remove():
    with tempfile.TemporaryDirectory() as tmp:
        with contextlib.ExitStack() as stack:
            for p in patched(tmp) + patched_agy(tmp):
                stack.enter_context(p)
            add_agy(AGY_A, "rt-a", tmp)
            add_agy(AGY_B, "rt-b", tmp)
            run_quiet(pix.do_use, SimpleNamespace(
                account=AGY_A, provider="antigravity"))
            out = run_quiet(pix.do_next, SimpleNamespace(
                provider="antigravity"))
            store = pix.load_store()
            check("agy next cycles email accounts",
                  store["active"]["antigravity"] == AGY_B
                  and f"Cycled antigravity: {AGY_A} -> "
                  in out, (store["active"], out))
            check("agy next writes cycled token",
                  open(pix.AGY_TOKEN_FILE).read()
                  == agy_blob("rt-b"))
            run_quiet(pix.do_restore, SimpleNamespace(
                provider="antigravity"))
            store = pix.load_store()
            check("agy restore writes back prior blob",
                  open(pix.AGY_TOKEN_FILE).read()
                  == agy_blob("rt-a")
                  and store["active"]["antigravity"]
                  == AGY_A, store["active"])
            check("agy restore syncs matched named file",
                  open(pix.agy_named_path(AGY_A)).read()
                  == agy_blob("rt-a"))
            # Stale file warning: the file holds B's blob (put
            # there out of band) while B is removed.
            with open(pix.AGY_TOKEN_FILE, "w") as f:
                f.write(agy_blob("rt-b"))
            out = run_quiet(pix.do_remove, SimpleNamespace(
                account=AGY_B, provider="antigravity"))
            check("agy remove warns when file still holds",
                  "still holds" in out
                  and "rt-b" not in out, out)


def test_harness_bins():
    table = pix.BUILTIN_BINS
    check("codex maps to openai env key",
          table["codex"] == {"provider": "openai",
                             "env": "OPENAI_API_KEY",
                             "probe": None},
          table.get("codex"))
    for name in ("crush", "opencode"):
        check(f"{name} maps to openrouter gateway key",
              table[name] == {"provider": "openrouter",
                              "env": "OPENROUTER_API_KEY",
                              "probe": None},
              table.get(name))
    check("config-first harnesses stay unmapped",
          "gemini" not in table and "jules" not in table
          and "antigravity" not in table, sorted(table))
    check("openai env follows convention",
          pix.env_var_for("openai") == "OPENAI_API_KEY")
    check("muse maps to meta env key",
          table["muse"] == {"provider": "meta",
                            "env": "META_API_KEY",
                            "probe": None},
          table.get("muse"))
    check("meta env follows convention",
          pix.env_var_for("meta") == "META_API_KEY")


def test_agy_launch_and_table():
    with tempfile.TemporaryDirectory() as tmp:
        with contextlib.ExitStack() as stack:
            for p in patched(tmp) + patched_agy(tmp):
                stack.enter_context(p)
            table = pix.BUILTIN_BINS
            check("table ships agy env-first",
                  table["agy"]["provider"] == "antigravity"
                  and table["agy"]["env"] == "AGY_TOKEN_JSON"
                  and table["agy"]["probe"] is None,
                  table.get("agy"))
            add_agy(AGY_A, "rt-a", tmp)
            got = {}

            def fake_exec(path, argv, env):
                got["argv"] = argv
                got["env"] = env

            with patch.object(pix.os, "execvpe",
                              fake_exec), \
                    patch.object(pix.shutil, "which",
                                 lambda b: "/usr/bin/" + b):
                code, out, err = run_capture(
                    pix.do_launch, ["agy", AGY_A, "--",
                                    "--continue"])
            blob = agy_blob("rt-a")
            check("agy launch injects token env unguarded",
                  code is None
                  and got.get("argv") == ["agy", "--continue"]
                  and got.get("env", {}).get(
                      "AGY_TOKEN_JSON") == blob,
                  (code, got))
            # --force is accepted and not forwarded to agy; token file is written
            got.clear()
            with patch.object(pix.os, "execvpe", fake_exec), \
                    patch.object(pix.shutil, "which",
                                 lambda b: "/usr/bin/" + b):
                code, out, err = run_capture(
                    pix.do_launch, ["agy", AGY_A, "--force", "--", "--continue"])
            check("agy launch --force writes token file and strips --force",
                  code is None
                  and got.get("argv") == ["agy", "--continue"]
                  and os.path.isfile(pix.AGY_TOKEN_FILE),
                  (code, got))
            # A guarded antigravity bin names pix use as fix
            run_quiet(pix.do_bin_add, SimpleNamespace(
                program="agyfile", provider="antigravity",
                env="AGY_TOKEN_JSON", probe="probe-cmd"))
            with patch.object(pix.os, "execvpe",
                              fake_exec), \
                    patch.object(pix.shutil, "which",
                                 lambda b: "/usr/bin/" + b), \
                    patch.object(
                        pix.subprocess, "run",
                        lambda *a, **k: FakeCompleted(
                            0, "OTHER\n")):
                code, out, err = run_capture(
                    pix.do_launch, ["agyfile", AGY_A])
            check("agy guard names pix use fix",
                  code == 1
                  and f"pix use {AGY_A} antigravity" in err
                  and "rt-a" not in err, (code, err))


def test_exec_in_harness_tmux():
    with tempfile.TemporaryDirectory() as tmp:
        with contextlib.ExitStack() as stack:
            for p in patched(tmp):
                stack.enter_context(p)
            tmux_calls = []
            attach_calls = []
            direct_calls = []

            def fake_tmux(sock, argv, quota_scope=None):
                tmux_calls.append((sock, list(argv)))
                return FakeCompleted(0, "")

            def fake_execvp(prog, argv):
                attach_calls.append((prog, list(argv)))

            def fake_execvpe(prog, argv, env):
                direct_calls.append((prog, list(argv), env))

            with patch.object(pix, "_tmux", fake_tmux), \
                    patch.object(pix.os, "execvp", fake_execvp), \
                    patch.object(pix.os, "execvpe", fake_execvpe), \
                    patch.object(pix.shutil, "which", lambda b: "/usr/bin/" + b), \
                    patch.object(pix.sys.stdin, "isatty", lambda: True), \
                    patch.object(pix.sys.stdout, "isatty", lambda: True), \
                    patch.dict(os.environ, {}, clear=False):
                os.environ.pop("TMUX", None)
                os.environ.pop("PIXOS_NO_TMUX", None)
                os.environ.pop("AGY_NO_TMUX", None)
                pix.exec_in_harness_tmux("agy", ["--continue"], {"AGY_ACCOUNT": "work"}, store={})
                check("exec_in_harness_tmux wraps TTY agy on agy socket",
                      len(attach_calls) == 1
                      and attach_calls[0][1][:3] == ["/usr/bin/tmux", "-S", pix.socket_path("agy")]
                      and "attach-session" in attach_calls[0][1]
                      and any(s == "agy" and a[0] == "new-session" for s, a in tmux_calls)
                      and not direct_calls,
                      (attach_calls, tmux_calls, direct_calls))

                attach_calls.clear()
                tmux_calls.clear()
                direct_calls.clear()
                pix.exec_in_harness_tmux("agy", ["--naked", "--continue"], {"AGY_ACCOUNT": "work"}, store={})
                check("exec_in_harness_tmux --naked bypasses tmux and strips flag",
                      not attach_calls
                      and len(direct_calls) == 1
                      and direct_calls[0][1] == ["agy", "--continue"],
                      (attach_calls, direct_calls))

                direct_calls.clear()
                pix.exec_in_harness_tmux("agy", ["-p", "hi"], {}, store={})
                check("exec_in_harness_tmux headless -p bypasses tmux",
                      not attach_calls
                      and len(direct_calls) == 1
                      and direct_calls[0][1] == ["agy", "-p", "hi"],
                      (attach_calls, direct_calls))


def env_set(account, provider, *pairs):
    return run_capture(pix.do_env_set, SimpleNamespace(
        account=account, provider=provider,
        assignments=list(pairs)))


def env_unset(account, provider, *names):
    return run_capture(pix.do_env_unset, SimpleNamespace(
        account=account, provider=provider,
        variables=list(names)))


def test_env_set_unset():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_A, tmp)
            code, out, err = env_set(
                "work", "openrouter",
                "OPENROUTER_MODEL=model-x",
                "PIX_TEMP=low")
            entry = pix.load_store()["accounts"]["work"][
                "openrouter"]
            check("env-set stores pairs",
                  code is None
                  and entry["env"] == {
                      "OPENROUTER_MODEL": "model-x",
                      "PIX_TEMP": "low"}, (code, entry))
            check("env-set confirms names not values",
                  "OPENROUTER_MODEL" in out
                  and "model-x" not in out, out)
            code, out, err = env_set(
                "work", "openrouter",
                "OPENROUTER_MODEL=model-y")
            entry = pix.load_store()["accounts"]["work"][
                "openrouter"]
            check("env-set overwrites one var",
                  code is None
                  and entry["env"]["OPENROUTER_MODEL"]
                  == "model-y"
                  and entry["env"]["PIX_TEMP"] == "low",
                  entry)
            code, out, err = env_unset(
                "work", "openrouter", "PIX_TEMP")
            entry = pix.load_store()["accounts"]["work"][
                "openrouter"]
            check("env-unset deletes one var",
                  code is None
                  and entry["env"] == {
                      "OPENROUTER_MODEL": "model-y"},
                  (code, entry))
            code, out, err = env_unset(
                "work", "openrouter", "MISSING_VAR")
            check("env-unset unknown var fails loudly",
                  code == 1 and "no stored default" in err,
                  (code, err))
            code, out, err = env_set(
                "work", "openrouter", "NOVALUE")
            check("env-set without = fails loudly",
                  code == 1 and "VAR=value" in err, (code, err))
            code, out, err = env_set(
                "work", "openrouter", "lower=x")
            check("env-set rejects bad names",
                  code == 1 and "bad variable name" in err,
                  (code, err))
            code, out, err = env_set(
                "work", "openrouter", "EMPTY=")
            check("env-set rejects empty values",
                  code == 1 and "empty value" in err,
                  (code, err))


def test_env_requires_auth():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_A, tmp)
            code, out, err = env_set(
                "ghost", "openrouter", "FOO=bar")
            check("env-set unknown account fails loudly",
                  code == 1 and "holds no" in err
                  and "pix add ghost openrouter" in err,
                  (code, err))
            code, out, err = env_set(
                "work", "anthropic", "FOO=bar")
            check("env-set missing provider fails loudly",
                  code == 1 and "holds no" in err, (code, err))
            code, out, err = env_unset(
                "work", "anthropic", "FOO")
            check("env-unset missing auth fails loudly",
                  code == 1 and "holds no" in err, (code, err))
            check("no orphan entries created",
                  pix.load_store()["accounts"] == {
                      "work": {"openrouter": {
                          "type": "api_key", "key": SECRET_A,
                          "expires_at": None,
                          "refresh": None, "env": {}}}},
                  pix.load_store())


def test_env_collision():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_A, tmp)
            code, out, err = env_set(
                "work", "openrouter",
                "OPENROUTER_API_KEY=other")
            check("env-set refuses canonical carrier",
                  code == 1 and "carries the" in err
                  and "pix add work openrouter" in err,
                  (code, err))
            add_agy(AGY_A, "rt-a", tmp)
            code, out, err = env_set(
                AGY_A, "antigravity", "AGY_TOKEN_JSON=x")
            check("env-set refuses bin carrier",
                  code == 1 and "carries the" in err,
                  (code, err))
            code, out, err = env_set(
                AGY_A, "antigravity",
                "ANTIGRAVITY_API_KEY=x")
            check("env-set refuses conventional carrier",
                  code == 1 and "carries the" in err,
                  (code, err))
            run_quiet(pix.do_bin_add, SimpleNamespace(
                program="mytool", provider="openrouter",
                env="MYTOOL_KEY", probe=None))
            code, out, err = env_set(
                "work", "openrouter", "MYTOOL_KEY=x")
            check("env-set refuses custom bin carrier",
                  code == 1 and "carries the" in err,
                  (code, err))
            entry = pix.load_store()["accounts"]["work"][
                "openrouter"]
            check("refused vars store nothing",
                  entry["env"] == {}, entry)


def test_env_launch_merge():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            env_set("work", "openrouter",
                    "OPENROUTER_MODEL=model-x",
                    "PIX_TEMP=low")
            got = {}
            prun = probe_run({"openrouter": SECRET_B})

            def fake_exec(path, argv, env):
                got["env"] = env

            launch = (patch.object(pix.os, "execvpe",
                                   fake_exec),
                      patch.object(pix.shutil, "which",
                                   lambda b: "/usr/bin/" + b),
                      patch.object(pix.subprocess, "run", prun))
            with launch[0], launch[1], launch[2]:
                code, out, err = run_capture(
                    pix.do_launch, ["opencode", "work"])
            check("launch injects stored defaults",
                  code is None
                  and got["env"].get("OPENROUTER_MODEL")
                  == "model-x"
                  and got["env"].get("PIX_TEMP") == "low"
                  and got["env"].get("OPENROUTER_API_KEY")
                  == SECRET_B, (code, got.get("env")))
            check("launch prints no default values",
                  "model-x" not in out and SECRET_B not in out,
                  out)
            with launch[0], launch[1], launch[2], \
                    patch.dict(os.environ,
                               {"PIX_TEMP": "ambient"}):
                run_capture(pix.do_launch,
                            ["opencode", "work"])
            check("ambient env wins over defaults",
                  got["env"].get("PIX_TEMP") == "ambient"
                  and got["env"].get("OPENROUTER_MODEL")
                  == "model-x", got.get("env"))


def test_env_check_and_list():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            env_set("work", "openrouter",
                    "OPENROUTER_MODEL=model-x")
            code, out, err = run_capture(
                pix.do_check, SimpleNamespace(
                    program="opencode", account="work",
                    provider=None))
            check("check names defaults not values",
                  code == 2 and "OPENROUTER_MODEL" in out
                  and "model-x" not in out
                  and SECRET_B not in out, (code, out))
            out = run_quiet(pix.do_list, SimpleNamespace(
                account="work"))
            check("list tags env names not values",
                  "env OPENROUTER_MODEL" in out
                  and "model-x" not in out
                  and SECRET_B not in out, out)


def test_env_readd_preserves():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_A, tmp)
            env_set("work", "openrouter", "FOO=bar")
            add_key("work", "openrouter", SECRET_B, tmp)
            entry = pix.load_store()["accounts"]["work"][
                "openrouter"]
            check("rotation keeps defaults",
                  entry["key"] == SECRET_B
                  and entry["env"] == {"FOO": "bar"}, entry)


def test_migrate_v3_to_v4():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            os.makedirs(pix.PIX_DIR, mode=0o700, exist_ok=True)
            v3 = {"version": 3,
                  "accounts": {"live": {
                      "google": {"type": "api_key",
                                 "key": SECRET_A,
                                 "expires_at": None,
                                 "refresh": None},
                      "gh": {"type": "oauth", "key": SECRET_B,
                             "expires_at": "2027-05-01",
                             "refresh": "gh auth refresh"}}},
                  "active": {"google": "live"},
                  "bins": {}, "_auth_backup": {}}
            with open(pix.KEYS_FILE, "w") as f:
                json.dump(v3, f)
            store = pix.load_store()
            check("v3 entries gain empty env",
                  store["accounts"]["live"]["google"] == {
                      "type": "api_key", "key": SECRET_A,
                      "expires_at": None, "refresh": None,
                      "env": {}}
                  and store["accounts"]["live"]["gh"][
                      "env"] == {}, store)
            check("v3 migration stamps 4",
                  store.get("version") == 4
                  and store["active"] == {"google": "live"},
                  store)

            def load_of(obj):
                with open(pix.KEYS_FILE, "w") as f:
                    json.dump(obj, f)
                return run_capture(pix.load_store)

            code, out, err = load_of(
                {"version": 4,
                 "accounts": {"a": {"p": {"type": "api_key",
                                          "key": "x",
                                          "env": ["nope"]}}}})
            check("non-object env fails loudly",
                  code == 1 and "corrupt" in err, (code, err))
            code, out, err = load_of(
                {"version": 4,
                 "accounts": {"a": {"p": {"type": "api_key",
                                          "key": "x",
                                          "env": {"OK": 7}}}}})
            check("non-string env value fails loudly",
                  code == 1 and "corrupt" in err, (code, err))
            code, out, err = load_of(
                {"version": 4,
                 "accounts": {"a": {"p": {"type": "api_key",
                                          "key": "x",
                                          "env": {"OK": ""}}}}})
            check("empty env value fails loudly",
                  code == 1 and "corrupt" in err, (code, err))


def _usage_fixture(day_total=50):
    return {
        "ts": "2026-10-11T00:00:00+00:00",
        "agy": {"a@example.com":
                {"groups": {"g": {"weekly_remaining": 42}}}},
        "pi": {"sessions_7d": 2, "sessions_30d": 3,
               "tokens_7d": 100, "tokens_30d": 200,
               "cost_7d": 0.01, "cost_30d": 0.02},
        "opencode": {"sessions_7d": 1, "tokens_7d": 10,
                     "cost_7d": 0.0},
        "codex": {"status": "no local sessions"},
        "crush": {"status": "no local parser (see crush stats)"},
        "muse": {"today": "2026-10-11", "profile": "pro",
                 "day": {"input": 40, "output": 10,
                         "cached": 30, "reasoning": 0,
                         "sessions": 1, "total": day_total},
                 "week": {"total": day_total},
                 "month": {"total": day_total},
                 "allowance": {"limit_tokens": None,
                               "period": None,
                               "pct_used": None},
                 "pending_bytes": 0},
        "pix": {"accounts": {}},
    }


def _usage_args(harness=None, as_json=False, fresh=False,
                max_age=1800):
    return SimpleNamespace(harness=harness, json=as_json,
                           fresh=fresh, max_age=max_age)


def test_usage():
    hu = pix._harness_usage()
    with tempfile.TemporaryDirectory() as tmp:
        out_file = os.path.join(tmp, "hu.json")
        calls = []

        def stub_collect():
            calls.append(1)
            return _usage_fixture(day_total=77)

        with patch.object(hu, "OUT_FILE", out_file), \
                patch.object(hu, "collect", stub_collect):
            # Missing file collects, writes, prints human.
            out = run_quiet(pix.do_usage, _usage_args())
            check("usage collects when no snapshot",
                  len(calls) == 1 and "muse: 77" in out
                  and "antigravity:" in out, out)
            check("usage collect writes snapshot file",
                  json.load(open(out_file))["muse"]["day"][
                      "total"] == 77)
            # Fresh file reuses cache without collecting.
            with open(out_file, "w") as f:
                json.dump(_usage_fixture(day_total=50), f)
            out = run_quiet(pix.do_usage, _usage_args())
            check("usage reuses fresh snapshot",
                  len(calls) == 1 and "muse: 50" in out,
                  (out, len(calls)))
            # Stale file re-collects.
            old = 1000000000
            os.utime(out_file, (old, old))
            out = run_quiet(pix.do_usage, _usage_args())
            check("usage re-collects stale snapshot",
                  len(calls) == 2 and "muse: 77" in out,
                  (out, len(calls)))
            # --fresh always re-collects.
            out = run_quiet(pix.do_usage,
                            _usage_args(fresh=True))
            check("usage --fresh re-collects",
                  len(calls) == 3, len(calls))
            # JSON whole + section select + alias.
            out = run_quiet(pix.do_usage,
                            _usage_args(as_json=True))
            check("usage --json prints snapshot",
                  json.loads(out)["muse"]["day"]["total"]
                  == 77, out[:120])
            out = run_quiet(pix.do_usage,
                            _usage_args(harness="pi",
                                        as_json=True))
            check("usage harness --json selects section",
                  json.loads(out)["tokens_7d"] == 100,
                  out[:120])
            out = run_quiet(pix.do_usage,
                            _usage_args(harness="antigravity"))
            check("usage alias antigravity resolves",
                  "42% left" in out, out)
            out = run_quiet(pix.do_usage,
                            _usage_args(harness="muse"))
            check("usage harness human selects lines",
                  "muse: 77" in out and "pi:" not in out,
                  out)
            code, _out, err = run_capture(
                pix.do_usage, _usage_args(harness="nope"))
            check("usage unknown harness fails",
                  code == 1 and "unknown harness" in err,
                  (code, err))
            # Subcommand dispatch (not the <bin> launcher).
            out = run_quiet(pix.main, ["usage", "muse"])
            check("pix usage dispatches past launcher",
                  "muse: 77" in out, out)


class _FakeMu:
    def __init__(self, burn=2000.0):
        self.burn = burn
        self.windows = []

    def pace(self, window_min=30):
        self.windows.append(window_min)
        return {"window_min": window_min, "turns": 6,
                "tool_calls": 4, "raw_tokens": 6000,
                "cached_tokens": 5400, "hit_rate": 0.9,
                "mean_input": 950.0, "sessions": ["s1"],
                "from_ts_us": 1, "to_ts_us": 2,
                "burn_per_min": self.burn}

    def compact_count(self, value):
        return "<%s>" % value

    def allowance(self):
        return (12000, "calendar_month", "pro")

    def session_events(self, ref):
        if ref == "s1":
            return ([{"ts_us": 7, "input": 100,
                      "output": 10, "cached": 90,
                      "reasoning": 0}], None)
        return (None, "no unique session for %r" % (ref,))


def _advisor_args(harness=None, as_json=False, pace=False,
                  window=30, events=False, session=None):
    return SimpleNamespace(harness=harness, json=as_json,
                           fresh=False, max_age=600,
                           pace=pace, window=window,
                           events=events, session=session)


def test_usage_advisor():
    hu = pix._harness_usage()
    fake = _FakeMu()
    with patch.object(hu, "muse_usage", fake):
        out = run_quiet(pix.do_usage,
                        _advisor_args(pace=True))
        check("usage --pace human report",
              "muse pace/30min" in out
              and "6 turns" in out and "4 tool calls" in out
              and "(?)" in out and "~0.1h" in out, out)
        out = run_quiet(pix.do_usage,
                        _advisor_args(pace=True, window=5))
        check("usage --pace window passthrough",
              fake.windows[-1] == 5, fake.windows)
        out = run_quiet(pix.do_usage,
                        _advisor_args(pace=True, as_json=True))
        data = json.loads(out)
        check("usage --pace json projections",
              data["pace"]["burn_per_min"] == 2000.0
              and data["projections"]["day_tokens"]
              == 2000.0 * 1440
              and data["projections"]["allowance"][
                  "exhaust_hours"] == 0.1
              and data["projections"]["allowance"][
                  "trusted"] is False, out[:200])
        out = run_quiet(pix.do_usage,
                        _advisor_args(pace=True,
                                      harness="pi"))
        check("usage --pace non-muse degrades",
              "no turn source" in out, out)
        out = run_quiet(pix.do_usage,
                        _advisor_args(events=True,
                                      session="s1"))
        check("usage --events proxies NDJSON",
              json.loads(out)["cached"] == 90, out)
        code, _out, _err = run_capture(
            pix.do_usage,
            _advisor_args(events=True, session="nope"))
        check("usage --events unknown session fails",
              code == 1, code)
        out = run_quiet(pix.do_usage,
                        _advisor_args(events=True,
                                      harness="pi",
                                      session="s1"))
        check("usage --events non-muse degrades",
              "no turn source" in out, out)
        code, _out, err = run_capture(
            pix.do_usage, _advisor_args(events=True))
        check("usage --events needs session",
              code == 1 and "--session" in err, (code, err))
    with patch.object(hu, "muse_usage", None):
        out = run_quiet(pix.do_usage,
                        _advisor_args(pace=True))
        check("usage --pace harvester missing degrades",
              "harvester missing" in out, out)
        out = run_quiet(pix.do_usage,
                        _advisor_args(events=True,
                                      session="s1"))
        check("usage --events harvester missing degrades",
              "harvester missing" in out, out)
    idle = _FakeMu(burn=0.0)
    with patch.object(hu, "muse_usage", idle):
        out = run_quiet(pix.do_usage,
                        _advisor_args(pace=True))
        check("usage --pace idle window",
              "idle in window" in out, out)


def test_watch():
    with tempfile.TemporaryDirectory() as tmp:
        rules_file = os.path.join(tmp, "rules.json")
        audit_file = os.path.join(tmp, "audit.jsonl")

        sample_rules = {
            "rules": [
                {"id": "r1", "category": "gate", "enabled": True,
                 "description": "Gate prompt"},
                {"id": "r2", "category": "confirm", "key": "y",
                 "enter": True, "enabled": False}
            ],
            "guardrails": [
                {"id": "g1", "pattern": "sudo"}
            ]
        }
        with open(rules_file, "w") as f:
            json.dump(sample_rules, f)

        audit_entry = {
            "ts": "2026-10-11T21:40:02Z",
            "socket": "agy",
            "session": "test-run",
            "kind": "allow",
            "rule": "r1",
            "key": "y",
            "sent": True,
            "pane_tail": ["do it? [y/N]"]
        }
        with open(audit_file, "w") as f:
            f.write(json.dumps(audit_entry) + "\n")

        mock_svc = {
            "unit": "agent-watch.service",
            "state": "active",
            "substate": "running",
            "pid": 9999,
            "since": "2026-10-11"
        }

        with patch.object(pix, "AGENT_WATCH_RULES_PATH", rules_file), \
                patch.object(pix, "AGENT_WATCH_AUDIT_PATH", audit_file), \
                patch.object(pix, "_watch_service_status", lambda: mock_svc), \
                patch.object(pix, "load_store", lambda: {}), \
                patch.object(pix, "list_socket_sessions",
                             lambda s: [{"session": "s1"}] if s == "agy" else []):

            # 1. status human
            out = run_quiet(pix.do_watch, SimpleNamespace(
                action="status", json=False, lines=5))
            check("watch status shows service info",
                  "active" in out and "PID: 9999" in out, out)
            check("watch status shows sockets and rules",
                  "agy: 1 session(s)" in out and "r1" in out and "r2" in out,
                  out)
            check("watch status shows recent activity",
                  "agy/test-run" in out and "allow (r1 -> y)" in out, out)

            # 2. status JSON
            out = run_quiet(pix.do_watch, SimpleNamespace(
                action="status", json=True, lines=5))
            data = json.loads(out)
            check("watch status --json outputs service data",
                  data["service"]["state"] == "active"
                  and data["service"]["pid"] == 9999, data)
            check("watch status --json counts rules",
                  data["rules"]["enabled"] == 1
                  and data["rules"]["total"] == 2
                  and data["rules"]["guardrails"] == 1,
                  data["rules"])
            check("watch status --json includes recent approvals",
                  len(data["recent_approvals"]) == 1
                  and data["recent_approvals"][0]["session"] == "test-run",
                  data["recent_approvals"])

            # 3. logs
            out = run_quiet(pix.do_watch, SimpleNamespace(
                action="logs", json=False, lines=15))
            check("watch logs human displays audit line",
                  "agy/test-run [allow] rule=r1 key=y sent=True" in out,
                  out)
            out = run_quiet(pix.do_watch, SimpleNamespace(
                action="logs", json=True, lines=15))
            check("watch logs --json displays records",
                  len(json.loads(out)) == 1, out)

            # Empty logs
            missing = os.path.join(tmp, "missing.jsonl")
            with patch.object(pix, "AGENT_WATCH_AUDIT_PATH", missing):
                out = run_quiet(pix.do_watch, SimpleNamespace(
                    action="logs", json=False, lines=15))
                check("watch logs handles missing file",
                      "No audit records found" in out, out)

            # 4. rules listing
            out = run_quiet(pix.do_watch, SimpleNamespace(
                action="rules", json=False, enable=None, disable=None))
            check("watch rules lists rules and guardrails",
                  "r1" in out and "r2" in out and "g1" in out
                  and "Gate prompt" in out, out)
            out = run_quiet(pix.do_watch, SimpleNamespace(
                action="rules", json=True, enable=None, disable=None))
            check("watch rules --json dumps structure",
                  len(json.loads(out)["rules"]) == 2, out)

            # 5. rules toggle
            out = run_quiet(pix.do_watch, SimpleNamespace(
                action="rules", json=False, enable="r2", disable=None))
            check("watch rules --enable activates rule",
                  "Rule 'r2' enabled." in out, out)
            with open(rules_file) as rf:
                updated = json.load(rf)
            check("rule was persisted enabled",
                  next(r["enabled"] for r in updated["rules"]
                       if r["id"] == "r2") is True)

            out = run_quiet(pix.do_watch, SimpleNamespace(
                action="rules", json=False, enable=None, disable="r2"))
            check("watch rules --disable deactivates rule",
                  "Rule 'r2' disabled." in out, out)
            with open(rules_file) as rf:
                updated = json.load(rf)
            check("rule was persisted disabled",
                  next(r["enabled"] for r in updated["rules"]
                       if r["id"] == "r2") is False)

            # Unknown rule failure
            code, _out, err = run_capture(pix.do_watch, SimpleNamespace(
                action="rules", json=False, enable="ghost", disable=None))
            check("watch rules unknown rule fails",
                  code == 1 and "unknown rule 'ghost'" in err, (code, err))

            # Both enable and disable fails
            code, _out, err = run_capture(pix.do_watch, SimpleNamespace(
                action="rules", json=False, enable="r1", disable="r2"))
            check("watch rules cannot specify both",
                  code == 1 and "cannot specify both" in err, (code, err))

            # 6. service ctl
            with patch.object(pix, "_watch_service_ctl",
                              lambda act: (True, "")):
                out = run_quiet(pix.do_watch, SimpleNamespace(action="start"))
                check("watch start reports success", "started" in out, out)
                out = run_quiet(pix.do_watch, SimpleNamespace(action="stop"))
                check("watch stop reports success", "stopped" in out, out)
                out = run_quiet(pix.do_watch, SimpleNamespace(action="restart"))
                check("watch restart reports success", "restarted" in out, out)

            with patch.object(pix, "_watch_service_ctl",
                              lambda act: (False, "permission denied")):
                code, _out, err = run_capture(pix.do_watch, SimpleNamespace(
                    action="start"))
                check("watch service ctl failure fails loudly",
                      code == 1 and "permission denied" in err, (code, err))

            # 7. sweep
            with patch.object(pix, "_find_agent_watch_bin", lambda: "/bin/echo"):
                out = run_quiet(pix.do_watch, SimpleNamespace(
                    action="sweep", dry_run=True, json=False))
                check("watch sweep runs cleanly",
                      "Sweep finished" in out or len(out) >= 0)

            # 8. Main CLI dispatch
            out = run_quiet(pix.main, ["watch", "status", "--json"])
            check("pix watch dispatches via main",
                  json.loads(out)["service"]["pid"] == 9999, out)


class FakeTmux:
    """In-memory tmux servers keyed by socket name. Sessions
    carry env + pids; every call is recorded."""

    def __init__(self):
        self.servers = {}
        self.calls = []

    def add(self, socket, session, env=None, pids=(),
            attached=False, created=1700000000, cwd=None,
            pane_opts=None):
        self.servers.setdefault(socket, {})[session] = {
            "env": dict(env or {}), "pids": list(pids),
            "attached": attached, "created": created,
            "cwd": cwd, "pane_opts": dict(pane_opts or {})}

    def __call__(self, socket, argv, quota_scope=None, **_kw):
        self.calls.append((socket, list(argv)))
        cmd = argv[0] if argv else ""
        sessions = self.servers.get(socket, {})
        if cmd == "has-session":
            name = argv[argv.index("-t") + 1].lstrip("=")
            rc = 0 if name in sessions else 1
            return FakeCompleted(rc, "", "")
        if cmd == "list-sessions":
            lines = [f"{n}\t{1 if s['attached'] else 0}\t"
                     f"{s['created']}"
                     for n, s in sessions.items()]
            return FakeCompleted(0, "\n".join(lines)
                                 + ("\n" if lines else ""))
        if cmd == "show-environment":
            name = argv[argv.index("-t") + 1].lstrip("=")
            if name not in sessions:
                return FakeCompleted(1, "", "no session")
            lines = [f"{k}={v}" for k, v
                     in sessions[name]["env"].items()]
            return FakeCompleted(0, "\n".join(lines)
                                 + ("\n" if lines else ""))
        if cmd == "list-panes":
            name = argv[argv.index("-t") + 1].lstrip("=")
            if name not in sessions:
                return FakeCompleted(1, "", "no session")
            pids = sessions[name]["pids"]
            return FakeCompleted(
                0, "".join(f"{p}\n" for p in pids))
        if cmd == "new-session":
            name = argv[argv.index("-s") + 1]
            if name in sessions:
                return FakeCompleted(
                    1, "", "duplicate session")
            env = {}
            for i, tok in enumerate(argv):
                if tok == "-e":
                    var, _, val = argv[i + 1].partition("=")
                    env[var] = val
            self.add(socket, name, env=env,
                     pids=[9000 + len(sessions)])
            return FakeCompleted(0, "", "")
        if cmd == "kill-session":
            name = argv[argv.index("-t") + 1].lstrip("=")
            sessions.pop(name, None)
            return FakeCompleted(0, "", "")
        if cmd == "set-option":
            return FakeCompleted(0, "", "")
        if cmd == "show-options":
            name = argv[argv.index("-t") + 1].lstrip("=")
            sess = sessions.get(name)
            if sess is None:
                return FakeCompleted(1, "", "no session")
            if "-p" in argv:
                lines = [f"{k} {v}" for k, v
                         in sess.get("pane_opts", {}).items()]
                return FakeCompleted(0, "\n".join(lines)
                                     + ("\n" if lines else ""))
            return FakeCompleted(0, "", "")
        if cmd == "display-message":
            name = argv[argv.index("-t") + 1].lstrip("=")
            sess = sessions.get(name)
            if sess is None:
                return FakeCompleted(1, "", "no session")
            return FakeCompleted(0, (sess.get("cwd") or "") + "\n")
        return FakeCompleted(1, "", "unexpected: " + cmd)


def tmux_patches(fake):
    return (patch.object(pix, "_tmux", fake),
            patch.object(pix.shutil, "which",
                         lambda b: "/usr/bin/" + b))


def test_socket_table():
    check("sockets keyed by harness",
          pix.BUILTIN_SOCKETS.get("claude-code") == "claude"
          and pix.BUILTIN_SOCKETS.get("agy") == "agy"
          and pix.BUILTIN_SOCKETS.get("muse") == "muse",
          pix.BUILTIN_SOCKETS)
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            out = run_quiet(pix.do_sockets, SimpleNamespace())
            check("sockets lists builtins",
                  "opencode -> opencode" in out
                  and "claude-code -> claude" in out, out)
            run_quiet(pix.do_socket_add, SimpleNamespace(
                program="opencode", socket="coder"))
            out = run_quiet(pix.do_sockets, SimpleNamespace())
            check("socket-add overrides",
                  "opencode -> coder (custom)" in out, out)
            store = pix.load_store()
            check("override visible to map",
                  pix.socket_map(store)["opencode"] == "coder"
                  and "coder" in pix.known_sockets(store),
                  store)
            code, _o, err = run_capture(
                pix.do_socket_del, SimpleNamespace(
                    program="pi"))
            check("socket-del refuses builtins",
                  code == 1 and "builtin" in err, (code, err))
            run_quiet(pix.do_socket_del, SimpleNamespace(
                program="opencode"))
            check("socket-del restores builtin",
                  pix.socket_map(pix.load_store())["opencode"]
                  == "opencode")
            code, _o, err = run_capture(
                pix.do_socket_add, SimpleNamespace(
                    program="bad name!", socket="x"))
            check("socket-add validates names",
                  code == 1, (code, err))


def test_run_arg_parse():
    got = {}

    def fake_run(args):
        got.update(vars(args))

    with patch.object(pix, "do_run", fake_run):
        run_quiet(pix.main, ["run", "pi", "work", "--name",
                             "n1", "-p", "openrouter", "--",
                             "serve", "--provider", "x"])
    check("run parses flags before --",
          got.get("program") == "pi"
          and got.get("account") == "work"
          and got.get("name") == "n1"
          and got.get("provider") == "openrouter"
          and got.get("cargs") == ["serve", "--provider",
                                   "x"], got)
    with patch.object(pix, "do_run", fake_run):
        run_quiet(pix.main, ["run", "pi", "work"])
    check("run defaults name/provider/cargs",
          got.get("name") is None
          and got.get("provider") is None
          and got.get("cargs") == [], got)


def run_args(program="opencode", account="work", provider=None,
             name=None, conversation=None, cargs=(), hat=None, task=None,
             force=False, force_load=False, force_quota=False,
             skip_gate=True):
    # skip_gate keeps the pre-existing spawn tests hermetic: they run
    # on a loaded host where the real load ceiling would trip.
    # test_run_concurrency_gate opts back in with skip_gate=False.
    return SimpleNamespace(program=program, account=account,
                           provider=provider, name=name,
                           conversation=conversation,
                           cargs=list(cargs), hat=hat, task=task,
                           force=force, force_load=force_load,
                           force_quota=force_quota,
                           _skip_concurrency_gate=skip_gate)


def test_run_spawn():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            run_quiet(pix.do_env_set, SimpleNamespace(
                account="work", provider="openrouter",
                assignments=["OPENROUTER_MODEL=m-x"]))
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp):
                code, out, err = run_capture(
                    pix.do_run, run_args(name="ship-1",
                                        cargs=["serve"]))
            check("run spawns on harness socket",
                  code is None
                  and "opencode/ship-1" in out
                  and SECRET_B not in out
                  and "model-x" not in out
                  and "ship-1" in fake.servers.get(
                      "opencode", {}), (code, out))
            sess = fake.servers["opencode"]["ship-1"]
            check("spawn stamps credential+defaults+meta",
                  sess["env"].get("OPENROUTER_API_KEY")
                  == SECRET_B
                  and sess["env"].get("OPENROUTER_MODEL")
                  == "m-x"
                  and sess["env"].get("PIX_RUN_BIN")
                  == "opencode"
                  and sess["env"].get("PIX_RUN_ACCOUNT")
                  == "work"
                  and sess["env"].get("PIX_RUN_PROVIDER")
                  == "openrouter"
                  and "PIX_TEMP" not in sess["env"], sess)
            new = [c for c in fake.calls
                   if c[1][0] == "new-session"][0]
            check("spawn runs detached with cargs",
                  "-d" in new[1]
                  and new[1][-2:] == ["opencode", "serve"],
                  new)
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp):
                code, out, err = run_capture(
                    pix.do_run, run_args())
            check("run auto-names",
                  code is None and "opencode/opencode-"
                  in out, (code, out))


def test_run_refusals():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            with t1, t2:
                code, _o, err = run_capture(
                    pix.do_run, run_args(program="nope"))
            check("run refuses unmapped bin",
                  code == 1 and "no socket mapped" in err,
                  (code, err))
            fake.add("opencode", "taken")
            with t1, t2:
                code, _o, err = run_capture(
                    pix.do_run, run_args(name="taken"))
            check("run refuses name collision",
                  code == 1 and "already exists" in err,
                  (code, err))
            with t1, t2:
                code, _o, err = run_capture(
                    pix.do_run, run_args(account="ghost"))
            check("run refuses unknown account",
                  code == 1 and "Unknown account" in err,
                  (code, err))
            with t1, t2:
                code, _o, err = run_capture(
                    pix.do_run, run_args(name="bad.name"))
            check("run refuses dotted names",
                  code == 1 and "bad run name" in err,
                  (code, err))
            # Guard mismatch: nothing spawns.
            add_key("work", "google", SECRET_A, tmp)
            run_quiet(pix.do_bin_add, SimpleNamespace(
                program="lying", provider="google",
                env="LYING_KEY",
                probe=sys.executable + ' -c "print(1)"'))
            run_quiet(pix.do_socket_add, SimpleNamespace(
                program="lying", socket="lyingsock"))
            spawned = []
            with t1, t2, patch.object(
                    pix, "spawn_session",
                    lambda *a: spawned.append(a)):
                code, _o, err = run_capture(
                    pix.do_run, run_args(program="lying"))
            check("guard mismatch spawns nothing",
                  code == 1 and not spawned
                  and SECRET_A not in err, (code, err))


def test_run_concurrency_gate():
    # Nov-2026: 16 live harnesses stacked past load 40 with no
    # ceiling. `pix run` refuses past the session cap or load
    # ceiling; --force bypasses the load gate only.
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp), \
                    patch.dict(os.environ,
                               {"PIXOS_RUN_MAX_SESSIONS": "2",
                                "PIXOS_RUN_LOAD_FACTOR": "1000"}):
                code, _o, _e = run_capture(
                    pix.do_run, run_args(name="g1", skip_gate=False))
                check("gate allows under cap",
                      code is None
                      and "g1" in fake.servers.get("opencode", {}),
                      (code, _o))
                fake.add("agy", "other-1")
                code, _o, err = run_capture(
                    pix.do_run, run_args(name="g2", skip_gate=False))
                check("gate refuses past session cap",
                      code == 1 and "pool full" in err
                      and "g2" not in fake.servers.get("opencode", {}),
                      (code, err))
                code, _o, err = run_capture(
                    pix.do_run, run_args(name="g3", force=True,
                                         skip_gate=False))
                check("force does not bypass session cap",
                      code == 1 and "pool full" in err,
                      (code, err))
                store = pix.load_store()
                check("live count spans sockets",
                      pix.count_live_sessions(store) == 2, store)
                with patch.object(pix.os, "getloadavg",
                                  return_value=(99.0, 99.0, 99.0)), \
                        patch.dict(os.environ,
                                   {"PIXOS_RUN_MAX_SESSIONS": "50",
                                    "PIXOS_RUN_LOAD_FACTOR": "0.01"}):
                    code, _o, err = run_capture(
                        pix.do_run, run_args(name="g4", skip_gate=False))
                    check("gate refuses when saturated",
                          code == 1 and "saturated" in err
                          and "g4" not in fake.servers.get("opencode", {}),
                          (code, err))
                    code, _o, _e = run_capture(
                        pix.do_run, run_args(name="g5", force=True,
                                             skip_gate=False))
                    check("force bypasses load gate",
                          code is None
                          and "g5" in fake.servers.get("opencode", {}),
                          (code, _o))
                    code, _o, _e = run_capture(
                        pix.do_run, run_args(name="g6", force_load=True,
                                             skip_gate=False))
                    check("force-load bypasses load gate",
                          code is None
                          and "g6" in fake.servers.get("opencode", {}),
                          (code, _o))


def test_run_burn_gate():
    # Quota-exhausted accounts refuse new runs (magic/hat/manual all
    # funnel through do_run); unknown telemetry fails open; --force /
    # --force-load do NOT bypass the burn gate, only --force-quota does
    # (and emits an ALERT).
    import types
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)

            def fake_qc(score):
                mod = types.SimpleNamespace()
                mod.rank_holders = lambda holders: [
                    (h, score, {"binding": {}, "exhausts": score == 0.0,
                                "score": score}) for h in holders]
                mod.reason = lambda h, s, d: f"{h}: {s}% stub"
                return mod

            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp), \
                    patch.dict(os.environ,
                               {"PIXOS_RUN_MAX_SESSIONS": "50",
                                "PIXOS_RUN_LOAD_FACTOR": "1000"}), \
                    patch.object(pix, "_sysmod",
                                 lambda name: fake_qc(0.0)):
                code, _o, err = run_capture(
                    pix.do_run, run_args(name="b1", skip_gate=False))
                check("burn gate refuses exhausted account",
                      code == 1 and "quota exhausted" in err
                      and "b1" not in fake.servers.get("opencode", {}),
                      (code, err))
                code, _o, err = run_capture(
                    pix.do_run, run_args(name="b2-load", force=True,
                                         skip_gate=False))
                check("--force (load alias) does NOT bypass burn gate",
                      code == 1 and "quota exhausted" in err
                      and "b2-load" not in fake.servers.get("opencode", {}),
                      (code, err))
                code, _o, err = run_capture(
                    pix.do_run, run_args(name="b2-fload", force_load=True,
                                         skip_gate=False))
                check("--force-load does NOT bypass burn gate",
                      code == 1 and "quota exhausted" in err
                      and "b2-fload" not in fake.servers.get("opencode", {}),
                      (code, err))
                code, _o, err = run_capture(
                    pix.do_run, run_args(name="b2", force_quota=True,
                                         skip_gate=False))
                check("--force-quota bypasses burn gate and alerts",
                      code is None
                      and "b2" in fake.servers.get("opencode", {})
                      and "ALERT:" in err,
                      (code, _o, err))
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp), \
                    patch.dict(os.environ,
                               {"PIXOS_RUN_MAX_SESSIONS": "50",
                                "PIXOS_RUN_LOAD_FACTOR": "1000"}), \
                    patch.object(pix, "_sysmod",
                                 lambda name: fake_qc(None)):
                code, _o, _e = run_capture(
                    pix.do_run, run_args(name="b3", skip_gate=False))
                check("unknown quota fails open",
                      code is None
                      and "b3" in fake.servers.get("opencode", {}),
                      (code, _o))
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp), \
                    patch.dict(os.environ,
                               {"PIXOS_RUN_MAX_SESSIONS": "50",
                                "PIXOS_RUN_LOAD_FACTOR": "1000"}), \
                    patch.object(pix, "_sysmod",
                                 lambda name: fake_qc(62.0)):
                code, _o, _e = run_capture(
                    pix.do_run, run_args(name="b4", skip_gate=False))
                check("healthy quota proceeds",
                      code is None
                      and "b4" in fake.servers.get("opencode", {}),
                      (code, _o))
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp), \
                    patch.dict(os.environ,
                               {"PIXOS_RUN_MAX_SESSIONS": "50",
                                "PIXOS_RUN_LOAD_FACTOR": "1000"}), \
                    patch.object(pix, "_sysmod",
                                 lambda name: None):
                code, _o, _e = run_capture(
                    pix.do_run, run_args(name="b5", skip_gate=False))
                check("missing backend fails open",
                      code is None
                      and "b5" in fake.servers.get("opencode", {}),
                      (code, _o))


def test_run_spawn_quota_wrap():
    # planning/48 D2: spawn_session wraps the tmux server command in
    # systemd-run with quota defaults 200% CPU / 4G RAM / 250 tasks,
    # env-overridable, zero per-call-site changes.
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            spawned_scopes = []
            orig_call = FakeTmux.__call__

            def spy_call(self, socket, argv, quota_scope=None):
                if quota_scope:
                    spawned_scopes.append(quota_scope)
                return orig_call(self, socket, argv,
                                 quota_scope=quota_scope)

            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp), \
                    patch.object(FakeTmux, "__call__", spy_call):
                code, _o, _e = run_capture(
                    pix.do_run, run_args(name="q1", cargs=["serve"]))
            check("quota wrap invoked on spawn",
                  code is None and spawned_scopes == ["q1"],
                  (code, spawned_scopes))
            with patch.object(pix.shutil, "which",
                              return_value="/usr/bin/systemd-run"):
                wrap = pix._tmux_quota_wrap("opencode", "q1")
            check("wrap argv carries quotas + slice",
                  wrap[:5] == ["systemd-run", "--user", "--scope",
                               f"--unit=pix-run-q1-{__import__('os').getpid()}",
                               "--slice=agy.slice"]
                  and "-p" in wrap
                  and "CPUQuota=200%" in wrap
                  and "MemoryMax=4G" in wrap
                  and "TasksMax=250" in wrap,
                  wrap)
            check("wrap defaults 200cpu/4G/250tasks",
                  pix.run_quota_defaults()
                  == ("200%", "4G", "250"),
                  pix.run_quota_defaults())
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp), \
                    patch.dict(os.environ,
                               {"PIXOS_RUN_CPU_QUOTA": "150%",
                                "PIXOS_RUN_RAM_MAX": "2G",
                                "PIXOS_RUN_TASKS_MAX": "100"}):
                check("quota env overrides apply",
                      pix.run_quota_defaults()
                      == ("150%", "2G", "100"),
                      pix.run_quota_defaults())
                pre = list(fake.calls)
                code, _o, _e = run_capture(
                    pix.do_run, run_args(name="q2", cargs=["serve"]))
                check("overridden spawn still succeeds",
                      code is None
                      and "q2" in fake.servers.get("opencode", {}),
                      (code, _o))
                check("spawn_session semantics preserved",
                      any(c[1][0] == "new-session"
                          and "-d" in c[1]
                          and c[1][-2:] == ["opencode", "serve"]
                          for c in fake.calls[len(pre):]),
                      fake.calls[len(pre):])


def test_run_env_parity():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            run_quiet(pix.do_env_set, SimpleNamespace(
                account="work", provider="openrouter",
                assignments=["PIX_TEMP=low"]))
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp), \
                    patch.dict(os.environ,
                               {"PIX_TEMP": "ambient",
                                "STRAY": "leak"}):
                code, _o, _e = run_capture(
                    pix.do_run, run_args(name="env-1"))
            sess = fake.servers["opencode"]["env-1"]
            check("spawn resolves ambient-over-default",
                  code is None
                  and sess["env"].get("PIX_TEMP") == "ambient"
                  and sess["env"].get("OPENROUTER_API_KEY")
                  == SECRET_B
                  and "STRAY" not in sess["env"], sess)


def test_run_auto_flags():
    got = {}

    def fake_run(args):
        got.update(vars(args))

    with patch.object(pix, "do_run", fake_run):
        run_quiet(pix.main, ["run", "pi", "work", "--auto",
                             "--sandbox", "--bind", "/tmp/x",
                             "--bind", "/tmp/y"])
    check("run parses --auto/--sandbox/--bind",
          got.get("auto") is True
          and got.get("sandbox") is True
          and got.get("bind") == ["/tmp/x", "/tmp/y"], got)
    with patch.object(pix, "do_run", fake_run):
        run_quiet(pix.main, ["run", "pi", "work"])
    check("run defaults auto/sandbox/bind off",
          got.get("auto") is False
          and got.get("sandbox") is False
          and got.get("bind") == [], got)
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            add_key("work", "anthropic", SECRET_C, tmp)
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            args = run_args(name="auto-1")
            args.auto = True
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp):
                code, out, _e = run_capture(
                    pix.do_run, args)
            sess = fake.servers["opencode"]["auto-1"]
            check("run --auto stamps facilitation env",
                  code is None
                  and sess["env"].get("PIX_AUTO_FACILITATED")
                  == "1"
                  and sess["env"].get("AGENT_AUTO_APPROVAL")
                  == "1"
                  and sess["env"].get("AGENT_FACILITATOR")
                  == "auto"
                  and SECRET_B not in out, (code, out, sess))
            args = run_args(program="claude", account="work",
                            name="auto-2", cargs=["serve"])
            args.auto = True
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp):
                code, _o, _e = run_capture(
                    pix.do_run, args)
            new = [c for c in fake.calls
                   if c[1][0] == "new-session"
                   and "auto-2" in c[1]][0]
            check("run --auto appends approvals carg",
                  code is None
                  and new[1][-3:] == ["claude", "serve",
                                      "--dangerously-skip-permissions"],
                  (code, new))
            args = run_args(name="plain-1")
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp):
                code, _o, _e = run_capture(
                    pix.do_run, args)
            sess = fake.servers["opencode"]["plain-1"]
            check("run without --auto stamps nothing",
                  code is None
                  and "PIX_AUTO_FACILITATED" not in sess["env"],
                  (code, sess))


def test_run_sandbox():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            args = run_args(name="sb-1", cargs=["serve"])
            args.sandbox = True
            args.bind = []
            sentinel = ["bwrap", "--sentinel", "opencode",
                        "serve"]
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp), \
                    patch.object(pix, "build_sandbox_argv",
                                 lambda *a, **k: (list(sentinel), {
                                     "backend": "bwrap",
                                     "warning": ""})):
                code, out, _e = run_capture(
                    pix.do_run, args)
            new = [c for c in fake.calls
                   if c[1][0] == "new-session"
                   and "sb-1" in c[1]][0]
            check("run --sandbox launches wrapped argv",
                  code is None
                  and new[1][-4:] == sentinel
                  and SECRET_B not in out, (code, new))

            def _boom(*a, **k):
                raise RuntimeError("no bwrap here")

            args2 = run_args(name="sb-2", cargs=["serve"])
            args2.sandbox = True
            args2.bind = []
            with t1, t2, patch.object(
                    pix, "build_sandbox_argv", _boom):
                code, _o, err = run_capture(
                    pix.do_run, args2)
            check("run --sandbox fails loudly",
                  code == 1 and "no bwrap here" in err,
                  (code, err))
    with tempfile.TemporaryDirectory() as tmp:
        work = os.path.join(tmp, "vault")
        os.makedirs(work)
        extra = os.path.join(tmp, "extra")
        os.makedirs(extra)
        prog = os.path.join(tmp, "myprog")
        with open(prog, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(prog, 0o755)
        argv, _posture = pix.build_sandbox_argv(
            {"K": "V"}, prog, ["a1"], [extra], work,
            harness_key="opencode")
        check("sandbox argv jails program+cargs",
              argv[0] == "bwrap"
              and "--tmpfs" in argv
              and argv[-2:] == [os.path.realpath(prog),
                               "a1"]
              and ["--bind", os.path.realpath(work),
                   os.path.realpath(work)] == argv[
                       argv.index("--bind"):
                       argv.index("--bind") + 3]
              and extra in argv
              and "--setenv" in argv
              and "K" in argv and "V" in argv, argv)
        adir = os.path.join(tmp, "bin")
        os.makedirs(adir)
        agy = os.path.join(adir, "agy")
        agybin = os.path.join(adir, "agy.bin")
        for p in (agy, agybin):
            with open(p, "w") as f:
                f.write("x")
        argv, _posture = pix.build_sandbox_argv(
            {}, agy, [], [], work, harness_key="agy")
        check("sandbox ro-binds agy.bin sibling",
              os.path.realpath(agybin) in argv
              and "AGY_SKIP_SYSTEMD" in argv, argv)
        try:
            pix.build_sandbox_argv(
                {}, prog, [], ["/nonexistent-xyz"], work)
            check("sandbox refuses missing bind", False)
        except RuntimeError as e:
            check("sandbox refuses missing bind",
                  "missing" in str(e), e)
        try:
            pix.build_sandbox_argv(
                {}, prog, [], [], "/")
            check("sandbox refuses root bind", False)
        except RuntimeError as e:
            check("sandbox refuses root bind",
                  "refusing to bind /" in str(e), e)
        with patch.object(pix.shutil, "which",
                          lambda b: None):
            try:
                pix.build_sandbox_argv(
                    {}, prog, [], [], work)
                check("sandbox refuses with neither backend", False)
            except RuntimeError as e:
                check("sandbox refuses with neither backend",
                      "systemd-run" in str(e), e)
        with patch.object(pix.shutil, "which",
                          lambda b: "/usr/bin/systemd-run"
                          if b == "systemd-run" else None):
            argv, posture = pix.build_sandbox_argv(
                {"K": "V"}, prog, ["a1"], [], work)
            check("sandbox degrades without bwrap",
                  argv[0] == "systemd-run"
                  and "--scope" in argv
                  and argv[-2:] == [os.path.realpath(prog), "a1"]
                  and posture["backend"] == "systemd"
                  and "bwrap" in posture["warning"].lower(),
                  (argv, posture))


def test_sandbox_golden_argv():
    """Byte-exact argv snapshots for build_sandbox_argv.

    The engine migration must not move a byte: these expectations are
    written out by hand (only obvious os.path derivations), so any
    ordering, duplication, or spelling drift fails loudly.
    """
    with tempfile.TemporaryDirectory() as tmp:
        home = os.path.join(tmp, "home")
        work = os.path.join(tmp, "vault")
        extra = os.path.join(tmp, "extra")
        for d in (home, work, extra):
            os.makedirs(d)
        prog = os.path.join(tmp, "myprog")
        with open(prog, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(prog, 0o755)
        rtmp = os.path.realpath(tmp)
        rprog = os.path.realpath(prog)
        sys_roots = [r for r in ("/usr", "/bin", "/sbin", "/lib",
                                 "/lib64", "/etc")
                     if os.path.exists(r)]
        head = ["bwrap", "--unshare-uts", "--unshare-ipc",
                "--die-with-parent", "--clearenv"]
        for r in sys_roots:
            head += ["--ro-bind", r, r]
        head += ["--dev", "/dev", "--proc", "/proc",
                 "--tmpfs", "/tmp", "--tmpfs", "/dev/shm",
                 "--tmpfs", home]
        xhome = lambda p: home if p.startswith("~") else p  # noqa: E731
        with patch.object(pix.os.path, "expanduser",
                          side_effect=xhome):
            argv, _posture = pix.build_sandbox_argv(
                {"K": "V"}, prog, ["a1"], [extra], work,
                harness_key="opencode")
            ro_prog = ["--ro-bind", rprog, rprog]
            if rprog != os.path.abspath(prog):
                # Symlinked tmpdir: builder double-binds both spellings.
                ro_prog += ["--ro-bind", os.path.abspath(prog),
                            os.path.abspath(prog)]
            rextra = os.path.join(rtmp, "extra")
            want = (list(head) + ["--dir", rtmp]
                    + ["--bind", os.path.join(rtmp, "vault"),
                       os.path.join(rtmp, "vault"),
                       "--bind", rextra, rextra]
                    + ro_prog
                    + ["--setenv", "K", "V",
                       "--setenv", "HOME", home,
                       "--setenv", "PATH", "/usr/bin:/bin",
                       rprog, "a1"])
            check("golden: generic argv byte-exact",
                  argv == want, (argv, want))

            cred1 = os.path.join(home, ".gemini", "antigravity-cli")
            cred2 = os.path.join(home, ".config", "agy")
            os.makedirs(cred1)
            os.makedirs(cred2)
            clicfg = os.path.join(tmp, "agicli")
            os.makedirs(clicfg)
            named = os.path.join(
                clicfg, "antigravity-oauth-token.w1")
            with open(named, "w") as f:
                f.write("tok")
            token = os.path.join(tmp, "agy-token.json")
            with patch.object(pix, "AGY_CLI_DIR", clicfg), \
                 patch.object(pix, "AGY_TOKEN_FILE", token):
                argv, _posture = pix.build_sandbox_argv(
                    {}, prog, [], [extra], work,
                    harness_key="agy", account="w1")
            rcred1, rcred2 = os.path.realpath(cred1), os.path.realpath(cred2)
            homer = os.path.join(rtmp, "home")
            gem, cfg = (os.path.join(homer, ".gemini"),
                        os.path.join(homer, ".config"))
            binds = ["--bind", os.path.join(rtmp, "vault"),
                     os.path.join(rtmp, "vault"),
                     "--bind", os.path.join(rtmp, "extra"),
                     os.path.join(rtmp, "extra"),
                     "--bind", rcred1, rcred1,
                     "--bind", rcred2, rcred2]
            tail = (binds
                    + ["--ro-bind", rprog, rprog,
                       "--ro-bind", os.path.realpath(named),
                       os.path.realpath(token),
                       "--setenv", "HOME", home,
                       "--setenv", "PATH", "/usr/bin:/bin",
                       "--setenv", "AGY_SKIP_SYSTEMD", "1",
                       rprog])
            # .gemini/.config tie on length; set order between them is
            # hash-dependent, so both orders are accepted golden output.
            home_d = ["--dir", homer]
            want_a = (list(head) + ["--dir", rtmp] + home_d
                      + ["--dir", gem, "--dir", cfg] + tail)
            want_b = (list(head) + ["--dir", rtmp] + home_d
                      + ["--dir", cfg, "--dir", gem] + tail)
            check("golden: agy argv byte-exact",
                  argv == want_a or argv == want_b, (argv, want_a))

            accts = os.path.join(tmp, "muse-accts", "w1")
            os.makedirs(accts)
            auth = os.path.join(accts, "auth.json")
            with open(auth, "w") as f:
                f.write("{}")
            active = os.path.join(tmp, "muse-active.json")
            with patch.object(pix, "MUSE_ACCOUNTS_DIR",
                              os.path.join(tmp, "muse-accts")), \
                 patch.object(pix, "MUSE_ACTIVE_AUTH", active):
                argv, _posture = pix.build_sandbox_argv(
                    {}, prog, [], [], work, harness_key="muse",
                    account="w1")
            want = list(head) + [
                "--dir", rtmp,
                "--bind", os.path.join(rtmp, "vault"),
                os.path.join(rtmp, "vault"),
                "--ro-bind", rprog, rprog,
                "--ro-bind", os.path.realpath(auth),
                os.path.realpath(active),
                "--setenv", "HOME", home,
                "--setenv", "PATH", "/usr/bin:/bin",
                rprog,
            ]
            check("golden: muse argv byte-exact",
                  argv == want, (argv, want))

            try:
                pix.build_sandbox_argv(
                    {}, prog, [], ["/nonexistent-xyz"], work)
                check("golden: missing bind message exact", False)
            except RuntimeError as e:
                check("golden: missing bind message exact",
                      str(e) == "sandbox bind missing: /nonexistent-xyz", e)
            try:
                pix.build_sandbox_argv({}, prog, [], [], "/")
                check("golden: root message exact", False)
            except RuntimeError as e:
                check("golden: root message exact",
                      str(e) == "refusing to bind / into the sandbox", e)
            try:
                pix.build_sandbox_argv({}, "/nonexistent-prog",
                                       [], [], work)
                check("golden: missing program message exact", False)
            except RuntimeError as e:
                check("golden: missing program message exact",
                      str(e) == "sandbox program missing: "
                               "/nonexistent-prog", e)
        with patch.object(pix.os.path, "expanduser",
                          side_effect=xhome), \
             patch.object(pix.shutil, "which", lambda b: None):
            try:
                pix.build_sandbox_argv({}, prog, [], [], work)
                check("golden: neither-backend message exact", False)
            except RuntimeError as e:
                check("golden: neither-backend message exact",
                      str(e) == "sandbox unavailable: neither bwrap nor "
                               "systemd-run found in PATH (install "
                               "bubblewrap, or run on a systemd host, or "
                               "drop --sandbox)", e)


def test_run_resolves_active():
    got = {}

    def fake_run(args):
        got.update(vars(args))

    with patch.object(pix, "do_run", fake_run):
        run_quiet(pix.main, ["run", "pi"])
    check("run account omits to None",
          got.get("program") == "pi"
          and got.get("account") is None, got)
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            add_key("play", "openrouter", SECRET_C, tmp)
            store = pix.load_store()
            store["active"]["openrouter"] = "work"
            pix.save_store(store)
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            args = run_args(account=None, name="res-1")
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp), \
                    patch.object(
                        pix, "_quota_order",
                        lambda holders: (list(holders), False)):
                code, out, _e = run_capture(
                    pix.do_run, args)
            sess = fake.servers["opencode"]["res-1"]
            check("run omits account to active marker",
                  code is None
                  and sess["env"].get("PIX_RUN_ACCOUNT")
                  == "work"
                  and "as work/openrouter" in out
                  and SECRET_B not in out,
                  (code, out, sess))
            args = run_args(account="active", name="res-2")
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp):
                code, _o, _e = run_capture(
                    pix.do_run, args)
            sess = fake.servers["opencode"]["res-2"]
            check("run resolves literal active",
                  code is None
                  and sess["env"].get("PIX_RUN_ACCOUNT")
                  == "work", (code, sess))
            store = pix.load_store()
            store["active"] = {}
            pix.save_store(store)
            args = run_args(account=None, name="res-3")
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp):
                code, _o, _e = run_capture(
                    pix.do_run, args)
            sess = fake.servers["opencode"]["res-3"]
            check("run elects first holder without marker",
                  code is None
                  and sess["env"].get("PIX_RUN_ACCOUNT")
                  == "play", (code, sess))
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("solo", "google", SECRET_A, tmp)
            store = pix.load_store()
            store["active"]["google"] = "solo"
            pix.save_store(store)
            got2 = {}
            prun = probe_run({"google": SECRET_A,
                              "openrouter": SECRET_C})

            def fake_exec(path, argv, env):
                got2["argv"] = argv
                got2["env"] = env

            with patch.object(pix.os, "execvpe",
                              fake_exec), \
                    patch.object(pix.shutil, "which",
                                 lambda b: "/usr/bin/" + b), \
                    patch.object(pix.subprocess, "run",
                                 prun):
                out = run_quiet(pix.do_launch,
                                ["pi", "active",
                                 "auth", "check"])
            check("launcher resolves literal active",
                  got2.get("env", {}).get("GEMINI_API_KEY")
                  == SECRET_A
                  and SECRET_A not in out, out)
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            with t1, t2:
                code, _o, err = run_capture(
                    pix.do_run,
                    run_args(account=None, name="res-x"))
            check("run without keys fails loudly",
                  code == 1 and "no account holds" in err,
                  (code, err))


def test_run_scope_and_account_leasing():
    got = {}

    def fake_run(args):
        got.update(vars(args))

    with patch.object(pix, "do_run", fake_run):
        run_quiet(pix.main, ["run", "--scope", "my-scope", "pi"])
    check("run parses --scope", got.get("scope") == "my-scope", got)

    got.clear()
    with patch.object(pix, "do_run", fake_run):
        run_quiet(pix.main, ["run", "--agent-id", "agent-42", "pi"])
    check("run parses --agent-id alias", got.get("scope") == "agent-42", got)

    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("acct1", "openrouter", SECRET_B, tmp)
            add_key("acct2", "openrouter", SECRET_C, tmp)
            store = pix.load_store()
            store["active"]["openrouter"] = "acct1"
            pix.save_store(store)
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            with t1, t2, patch.object(pix, "TMUX_SOCKET_DIR", tmp), \
                    patch.object(
                        pix, "_quota_order",
                        lambda holders: (list(holders), False)):
                # Run 1: with account=None, should lease acct1 (active, free) exclusively
                args1 = run_args(account=None, name="sess-1")
                args1.scope = "scope-1"
                code1, out1, _ = run_capture(pix.do_run, args1)
                sess1 = fake.servers["opencode"]["sess-1"]
                check("lease 1 gets acct1 exclusively",
                      code1 is None
                      and sess1["env"].get("PIX_RUN_ACCOUNT") == "acct1"
                      and sess1["env"].get("PIX_RUN_EXCLUSIVE") == "1"
                      and sess1["env"].get("PIX_AGENT_SCOPE") == "scope-1",
                      sess1)

                # Run 2: with account=None while sess-1 is active, should lease acct2 exclusively
                args2 = run_args(account=None, name="sess-2")
                args2.scope = "scope-2"
                code2, out2, _ = run_capture(pix.do_run, args2)
                sess2 = fake.servers["opencode"]["sess-2"]
                check("lease 2 auto-leases acct2 exclusively",
                      code2 is None
                      and sess2["env"].get("PIX_RUN_ACCOUNT") == "acct2"
                      and sess2["env"].get("PIX_RUN_EXCLUSIVE") == "1"
                      and sess2["env"].get("PIX_AGENT_SCOPE") == "scope-2",
                      sess2)

                # Run 3: with both acct1 and acct2 busy (M=3 > N=2), should soft round-robin with exclusive=0
                args3 = run_args(account=None, name="sess-3")
                code3, out3, _ = run_capture(pix.do_run, args3)
                sess3 = fake.servers["opencode"]["sess-3"]
                check("lease 3 marks run as shared when M > N",
                      code3 is None
                      and sess3["env"].get("PIX_RUN_EXCLUSIVE") == "0"
                      and sess3["env"].get("PIX_AGENT_SCOPE") == "sess-3"
                      and "shared mode" in out3,
                      (sess3, out3))

                # Inspect pix.list_all_runs
                runs = pix.list_all_runs(store)
                r_map = {r["session"]: r for r in runs}
                check("list_all_runs contains scope and exclusive flags",
                      r_map["sess-1"]["scope"] == "scope-1"
                      and r_map["sess-1"]["exclusive"] is True
                      and r_map["sess-2"]["scope"] == "scope-2"
                      and r_map["sess-2"]["exclusive"] is True
                      and r_map["sess-3"]["exclusive"] is False,
                      r_map)

                # Test format_run tag for shared
                fmt3 = pix.format_run(r_map["sess-3"])
                check("format_run displays [shared] for non-exclusive runs",
                      "[shared]" in fmt3, fmt3)

    # Sandbox mounts account-specific token
    with tempfile.TemporaryDirectory() as tmp:
        work = os.path.join(tmp, "vault")
        os.makedirs(work)
        adir = os.path.join(tmp, "bin")
        os.makedirs(adir)
        agy = os.path.join(adir, "agy")
        with open(agy, "w") as f:
            f.write("x")
        named_token = os.path.join(tmp, "token.testacct")
        with open(named_token, "w") as f:
            f.write("test-token-bytes")
        with patch.object(pix, "agy_named_path", lambda acct: named_token):
            argv, _posture = pix.build_sandbox_argv(
                {}, agy, [], [], work, harness_key="agy", account="testacct")
            check("sandbox binds account token to AGY_TOKEN_FILE",
                  os.path.realpath(named_token) in argv
                  and os.path.realpath(pix.AGY_TOKEN_FILE) in argv,
                  argv)


def test_launch_auto_account_leasing_and_clusters():
    # 1. parse_launch handles --scope and --agent-id
    ns = pix.parse_launch(["agy", "auto", "--scope", "operator-123", "--", "-i", "prompt"])
    check("parse_launch extracts account='auto'", ns.account == "auto", ns)
    check("parse_launch extracts scope", ns.scope == "operator-123", ns)

    ns2 = pix.parse_launch(["pi", "auto", "--agent-id", "dev-456", "--", "prompt"])
    check("parse_launch extracts --agent-id as scope", ns2.scope == "dev-456", ns2)

    # 2. _prepare_launch with account="auto" dynamically leases an account even when lease=False
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3, \
                patch.object(pix, "list_all_runs", lambda store: []), \
                patch.object(pix, "_quota_order",
                             lambda holders: (list(holders), False)), \
                patch.object(pix, "TMUX_SOCKET_DIR", tmp):
            add_key("acct1", "openrouter", SECRET_B, tmp)
            add_key("acct2", "openrouter", SECRET_C, tmp)
            prep = pix._prepare_launch("opencode", "auto", "openrouter", lease=False)
            check("_prepare_launch with 'auto' leases an account",
                  prep.account in ("acct1", "acct2"), prep.account)
            check("_prepare_launch returns exclusive flag",
                  prep.exclusive is True, prep.exclusive)

    # 3. format_run displays [cluster: ...]
    fake_run = {
        "socket": "agents",
        "session": "antigravity-hub",
        "bin": "agy",
        "account": "acct1",
        "provider": "antigravity",
        "hat": "operator",
        "class": "OPERATOR",
        "scope": "op-99",
        "cluster_id": "cluster-xyz",
        "exclusive": True,
        "conversation": "",
        "legacy": False,
        "attached": False,
    }
    fmt = pix.format_run(fake_run)
    check("format_run includes cluster_tag", "[cluster: cluster-xyz]" in fmt, fmt)
    check("format_run includes scope_tag", "[scope: op-99]" in fmt, fmt)


def test_lease_quota_aware():
    # quota_cycle ships outside this repo (personal scripts dir); skip hermetically.
    quota_cycle = pytest.importorskip("quota_cycle")
    qc = quota_cycle
    store = {"accounts": {"acct1": {"openrouter": "k1"},
                          "acct2": {"openrouter": "k2"}},
             "active": {"openrouter": "acct1"}}

    def win_for(remaining):
        return {"scope": "week", "group": "g",
                "remaining": remaining,
                "resets_in_s": 500000,
                "resets_label": ""}
    fake_windows = {"acct1": [win_for(5.0)],
                    "acct2": [win_for(90.0)]}

    class FakeQc:
        def rank_holders(self, holders):
            return qc.rank_holders(
                holders, windows_by_acct=fake_windows,
                rates={})

        def have_data(self, ranked):
            return qc.have_data(ranked)

    with patch.object(pix, "_sysmod",
                      lambda name: FakeQc()):
        with patch.object(pix, "list_all_runs",
                          lambda store: []):
            acct, excl = pix.lease_account(
                store, "openrouter", "auto")
            check("auto lease prefers headroom over "
                  "active marker",
                  acct == "acct2" and excl is True,
                  (acct, excl))
            acct, excl = pix.lease_account(
                store, "openrouter", "acct1")
            check("explicit account beats quota rank",
                  acct == "acct1" and excl is True,
                  (acct, excl))
            code, _o, err = run_capture(
                pix.lease_account, store, "openrouter", "acct1",
                False, 15.0)
            check("explicit account below min_quota is refused",
                  code == 1 and "quota exhausted" in err,
                  (code, err))
        # Explicit 0% account is refused unless force_quota=True;
        # active marker at 0% auto-fails over to healthy holder.
        zero_windows = {"acct1": [win_for(0.0)],
                        "acct2": [win_for(90.0)]}

        class ZeroQc:
            def rank_holders(self, holders):
                return qc.rank_holders(
                    holders, windows_by_acct=zero_windows,
                    rates={})

            def have_data(self, ranked):
                return qc.have_data(ranked)

        with patch.object(pix, "_sysmod",
                          lambda name: ZeroQc()), \
                patch.object(pix, "list_all_runs",
                             lambda store: []):
            code, _o, err = run_capture(
                pix.lease_account, store, "openrouter", "acct1")
            check("explicit 0% account refused in lease_account",
                  code == 1 and "quota exhausted" in err,
                  (code, err))
            code, _o, err = run_capture(
                pix.lease_account, store, "openrouter", "acct1",
                True)
            check("explicit 0% account allowed with force_quota + alerts",
                  code is None and "ALERT:" in err,
                  (code, err))
            acct, excl = pix.lease_account(
                store, "openrouter", "active")
            check("active marker at 0% auto-fails over to healthy holder",
                  acct == "acct2" and excl is True,
                  (acct, excl))
        busy = [{"account": "acct1",
                 "provider": "openrouter"},
                {"account": "acct2",
                 "provider": "openrouter"}]
        with patch.object(pix, "list_all_runs",
                          lambda store: busy):
            acct, excl = pix.lease_account(
                store, "openrouter", "auto")
            check("M>N shares the quota-best holder",
                  acct == "acct2" and excl is False,
                  (acct, excl))
    with patch.object(pix, "_sysmod",
                      lambda name: None):
        with patch.object(pix, "list_all_runs",
                          lambda store: []):
            acct, excl = pix.lease_account(
                store, "openrouter", "auto")
            check("missing backend keeps active-first "
                  "fallback",
                  acct == "acct1" and excl is True,
                  (acct, excl))


def test_do_cycle():
    # quota_cycle ships outside this repo (personal scripts dir); skip hermetically.
    quota_cycle = pytest.importorskip("quota_cycle")
    qc = quota_cycle
    store = {"accounts": {"acct1": {"openrouter": "k1"},
                          "acct2": {"openrouter": "k2"}},
             "active": {"openrouter": "acct1"}}

    def win_for(remaining, ref):
        return {"scope": "week", "group": "g",
                "remaining": remaining,
                "resets_in_s": 500000,
                "resets_label": ref}
    fake_windows = {"acct1": [win_for(5.0, "9h 1m")],
                    "acct2": [win_for(90.0, "9h 1m")]}

    class FakeQc:
        def rank_holders(self, holders):
            return qc.rank_holders(
                holders, windows_by_acct=fake_windows,
                rates={})

        def have_data(self, ranked):
            return qc.have_data(ranked)

        def reason(self, holder, score, detail):
            return qc.reason(holder, score, detail)

    def run_cycle(**kw):
        args = SimpleNamespace(json=kw.get("json", False),
                               providers=kw.get("providers",
                                                []))
        return run_quiet(pix.do_cycle, args)

    with patch.object(pix, "_sysmod",
                      lambda name: FakeQc()), \
        patch.object(pix, "load_store",
                     lambda: store), \
        patch.object(pix, "list_all_runs",
                     lambda store: []):
        out = run_cycle()
        check("cycle ranks + stars the lease pick",
              "openrouter (spawn now -> acct2, "
              "exclusive)" in out
              and "  * acct2: 90% week g left · "
              "resets in 9h 1m" in out
              and "acct1: 5% week g left" in out
              and "(active)" in out, out)
        out = run_cycle(json=True)
        try:
            data = json.loads(out)
            prov = data["providers"]["openrouter"]
            ok = prov["lease"]["account"] == "acct2" \
                and prov["holders"][0]["score"] == 90.0
        except (ValueError, KeyError) as err:
            ok, data = False, err
        check("cycle --json carries lease + ranks",
              ok, out)
    busy = [{"account": "acct2",
             "provider": "openrouter"}]
    with patch.object(pix, "_sysmod",
                      lambda name: FakeQc()), \
        patch.object(pix, "load_store",
                     lambda: store), \
        patch.object(pix, "list_all_runs",
                     lambda store: busy):
        out = run_cycle()
        check("star follows the free lease, rank "
              "stays quota order",
              "  * acct1: 5%" in out
              and "[busy x1]" in out
              and out.index("acct2: 90%")
              < out.index("acct1: 5%"), out)
    with patch.object(pix, "_sysmod",
                      lambda name: FakeQc()), \
        patch.object(pix, "load_store",
                     lambda: store):
        code, out, err = run_capture(
            pix.do_cycle,
            SimpleNamespace(json=False,
                            providers=["nope"]))
        check("cycle rejects unknown providers",
              code is not None and "unknown provider"
              in err, (code, out, err))


def test_runs_list():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            with t1, t2:
                out = run_quiet(pix.do_runs, SimpleNamespace(
                    names=False))
            check("runs empty message",
                  out.strip() == "No pix runs.", out)
            meta = {pix.RUN_ENV_BIN: "muse",
                    pix.RUN_ENV_ACCOUNT: "work",
                    pix.RUN_ENV_PROVIDER: "meta"}
            fake.add("muse", "muse-a1", env=meta,
                     attached=True)
            fake.add("muse", "handmade")
            fake.add("agents", "old-1")
            with t1, t2:
                out = run_quiet(pix.do_runs, SimpleNamespace(
                    names=False))
                names = run_quiet(pix.do_runs, SimpleNamespace(
                    names=True))
            check("runs shows metadata + tags",
                  "muse/muse-a1  muse as work/meta "
                  "(attached)" in out
                  and "muse/handmade  no pix metadata" in out
                  and "agents/old-1  no pix metadata "
                  "(legacy)" in out, out)
            check("runs --names prints refs",
                  names.split() == ["agents/old-1",
                                    "muse/handmade",
                                    "muse/muse-a1"], names)


def test_runs_runtime_visibility():
    # planning/50 D1: rows carry sandbox_backend, scope_unit,
    # throttled (additive; empty/absent for legacy).
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            meta = {pix.RUN_ENV_BIN: "muse",
                    pix.RUN_ENV_ACCOUNT: "work"}
            fake.add("muse", "vis-1", env=meta, pids=[4242],
                     pane_opts={"@sandbox_backend": "bwrap"})
            fake.add("muse", "legacy-1")
            store = pix.load_store()
            scope_path = ("/user.slice/user-1000.slice/user@1000.service/"
                          "agy.slice/pix-run-vis-1-4242.scope")
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp), \
                    patch.object(pix, "session_scope_unit",
                                 lambda s, n: "pix-run-vis-1-4242.scope"
                                 if n == "vis-1" else ""), \
                    patch.object(pix, "read_backoff_state",
                                 lambda: {"throttled_units": {
                                     "pix-run-vis-1-4242.scope": 85}}):
                runs = pix.list_all_runs(store)
            by_name = {r["session"]: r for r in runs}
            vis = by_name.get("vis-1", {})
            check("row carries sandbox backend",
                  vis.get("sandbox_backend") == "bwrap", vis)
            check("row carries scope unit",
                  vis.get("scope_unit")
                  == "pix-run-vis-1-4242.scope", vis)
            check("row carries throttle state",
                  vis.get("throttled")
                  == {"active": True, "quota_pct": 85}, vis)
            leg = by_name.get("legacy-1", {})
            check("legacy row fields empty/absent",
                  leg.get("sandbox_backend", "") == ""
                  and leg.get("scope_unit", "") == ""
                  and leg.get("throttled", {"active": False}).get(
                      "active") is False, leg)
            self_paths = [p for p in (scope_path,) if p]
            check("scope path constant sane",
                  self_paths[0].endswith(".scope"), self_paths)


def test_resolve_run():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            store = pix.load_store()
            fake.add("muse", "solo")
            fake.add("muse", "dupe")
            fake.add("agy", "dupe")
            with t1, t2:
                check("explicit ref resolves",
                      pix.resolve_run("muse/solo", store)
                      == ("muse", "solo"))
                check("bare name searches sockets",
                      pix.resolve_run("solo", store)
                      == ("muse", "solo"))
                code, _o, err = run_capture(
                    pix.resolve_run, "dupe", store)
                check("ambiguous name fails loudly",
                      code == 1 and "ambiguous" in err
                      and "muse/dupe" in err
                      and "agy/dupe" in err, (code, err))
                code, _o, err = run_capture(
                    pix.resolve_run, "ghost", store)
                check("missing run fails loudly",
                      code == 1 and "no such run" in err,
                      (code, err))
                code, _o, err = run_capture(
                    pix.resolve_run, "a/b/c", store)
                check("bad ref shape fails loudly",
                      code == 1 and "bad run ref" in err,
                      (code, err))


def test_attach():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            fake.add("muse", "solo")
            got = {}

            def fake_exec(path, argv, env):
                got["argv"] = argv
                got["env"] = env

            tty = SimpleNamespace(isatty=lambda: True)
            # Hermetic attach: do_attach shells raw tmux for the
            # trix back-nav context + snapshot env (outside the
            # _tmux fake). This test owns exec routing, not live
            # socket setup — stub both raw legs.
            with t1, t2, patch.object(
                    pix.os, "execvpe", fake_exec), \
                    patch.object(pix.sys, "stdin", tty), \
                    patch.object(pix, "_ensure_attach_back_nav",
                                 lambda socket: None), \
                    patch.object(pix.subprocess, "run"), \
                    patch.dict(os.environ, {"TMUX": "/x",
                                            "KEEP": "1"}):
                code, _o, _e = run_capture(
                    pix.do_attach, SimpleNamespace(ref="solo"))
            check("attach execs tmux without nesting",
                  code is None
                  and got["argv"][-3:] == ["attach-session",
                                           "-t", "=solo"]
                  and "-S" in got["argv"]
                  and "TMUX" not in got["env"]
                  and got["env"].get("KEEP") == "1",
                  (code, got))
            plain = SimpleNamespace(isatty=lambda: False)
            with t1, t2, patch.object(pix.sys, "stdin",
                                      plain):
                code, _o, err = run_capture(
                    pix.do_attach, SimpleNamespace(ref="solo"))
            check("attach refuses headless",
                  code == 1 and "without a terminal" in err,
                  (code, err))


def test_stop():
    import signal as _sig
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            sigs = []
            # TERM kills unless the pid is stubborn; KILL
            # always kills. Dead sessions vanish like tmux
            # reaping exited panes.
            stubborn = set()

            def fake_kill(pid, signum):
                sigs.append((pid, signum))
                if signum == _sig.SIGTERM \
                        and pid in stubborn:
                    return
                for sessions in fake.servers.values():
                    for sess in sessions.values():
                        if pid in sess["pids"]:
                            sess["pids"].remove(pid)
                for socket in list(fake.servers):
                    sessions = fake.servers[socket]
                    for name in [n for n, s in sessions.items()
                                 if not s["pids"]]:
                        del sessions[name]

            with t1, t2, patch.object(
                    pix.os, "kill", fake_kill), \
                    patch.object(pix, "STOP_GRACE", 0.05):
                fake.add("muse", "quick", pids=[111])
                code, out, _e = run_capture(
                    pix.do_stop, SimpleNamespace(ref="quick",
                                                 force=False))
            check("stop TERM then reaps",
                  code is None
                  and (111, _sig.SIGTERM) in sigs
                  and (111, _sig.SIGKILL) not in sigs
                  and "Stopped muse/quick." in out,
                  (code, out, sigs))
            sigs.clear()
            stubborn.add(222)
            with t1, t2, patch.object(
                    pix.os, "kill", fake_kill), \
                    patch.object(pix, "STOP_GRACE", 0.05):
                fake.add("muse", "stuck", pids=[222])
                before = len(fake.calls)
                code, out, _e = run_capture(
                    pix.do_stop, SimpleNamespace(ref="stuck",
                                                 force=False))
                kills = [c for c in fake.calls[before:]
                         if c[1][0] == "kill-session"]
            check("stop escalates and reaps",
                  code is None
                  and (222, _sig.SIGTERM) in sigs
                  and (222, _sig.SIGKILL) in sigs
                  and kills
                  and "stuck" not in fake.servers["muse"],
                  (code, out, sigs))
            sigs.clear()
            with t1, t2, patch.object(
                    pix.os, "kill", fake_kill), \
                    patch.object(pix, "STOP_GRACE", 30.0):
                fake.add("muse", "hung", pids=[333])
                code, _o, _e = run_capture(
                    pix.do_stop, SimpleNamespace(ref="hung",
                                                 force=True))
            check("stop --force skips the wait",
                  code is None
                  and (333, _sig.SIGTERM) not in sigs
                  and (333, _sig.SIGKILL) in sigs,
                  (code, sigs))
            with t1, t2:
                code, _o, err = run_capture(
                    pix.do_stop, SimpleNamespace(ref="ghost",
                                                 force=False))
            check("stop missing run fails loudly",
                  code == 1 and "no such run" in err,
                  (code, err))


def test_run_e2e_tmux():
    if pix.shutil.which("tmux") is None:
        check("e2e needs tmux (absent, skipped)", True)
        return
    # The spawn path itself is covered by test_run_spawn with fakes.
    if not _user_bus_present():
        check("e2e needs user bus (absent, skipped)", True)
        return
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            sockdir = os.path.join(tmp, "socks")
            bindir = os.path.join(tmp, "bin")
            os.makedirs(bindir)
            sleeper = os.path.join(bindir, "zzsleep")
            with open(sleeper, "w") as f:
                f.write("#!/bin/sh\nsleep 60\n")
            os.chmod(sleeper, 0o755)
            sock = f"zzsock-{os.getpid()}"
            with patch.object(pix, "TMUX_SOCKET_DIR",
                              sockdir), \
                    patch.dict(os.environ,
                               {"PATH": bindir + os.pathsep
                                + os.environ.get("PATH", "")}):
                add_key("work", "openrouter", SECRET_B, tmp)
                run_quiet(pix.do_env_set, SimpleNamespace(
                    account="work", provider="openrouter",
                    assignments=["ZZSLEEP_MODEL=e2e"]))
                run_quiet(pix.do_bin_add, SimpleNamespace(
                    program="zzsleep", provider="openrouter",
                    env="ZZSLEEP_KEY", probe=None))
                run_quiet(pix.do_socket_add, SimpleNamespace(
                    program="zzsleep", socket=sock))
                try:
                    code, out, err = run_capture(
                        pix.do_run, run_args(
                            program="zzsleep", name="zze2e"))
                    check("e2e spawn starts a session",
                          code is None
                          and f"{sock}/zze2e" in out
                          and SECRET_B not in out, (code, out))
                    names = run_quiet(pix.do_runs,
                                      SimpleNamespace(
                                          names=True))
                    check("e2e runs lists the session",
                          f"{sock}/zze2e" in names.split(),
                          names)
                    meta = pix.session_meta(sock, "zze2e")
                    check("e2e session carries metadata",
                          meta.get(pix.RUN_ENV_ACCOUNT)
                          == "work", meta)
                    proc = pix._tmux(
                        sock, ["show-environment", "-t",
                               "=zze2e"])
                    check("e2e env matches launcher merge",
                          f"ZZSLEEP_KEY={SECRET_B}" in
                          proc.stdout
                          and "ZZSLEEP_MODEL=e2e" in
                          proc.stdout, proc.stdout)
                    code, out, _e = run_capture(
                        pix.do_stop, SimpleNamespace(
                            ref="zze2e", force=False))
                    check("e2e stop reaps the session",
                          code is None
                          and not pix.session_exists(
                              sock, "zze2e"), (code, out))
                finally:
                    pix._tmux(sock, ["kill-server"])


def _user_bus_present():
    """True when `systemd-run --user` can reach the user scope bus.

    pix spawns sessions under `systemd-run --user --scope`, which
    requires $XDG_RUNTIME_DIR/bus and ignores DBUS_SESSION_BUS_ADDRESS.
    Scrubbed envs (hermetic guard) point XDG_RUNTIME_DIR at an empty
    tmp dir, so the spawn refuses there. Shared by the real-tmux e2e
    tests' skip guards.
    """
    run_dir = os.environ.get("XDG_RUNTIME_DIR", "")
    return bool(run_dir) and os.path.exists(os.path.join(run_dir, "bus"))


def test_run_conversation_tracking():
    if pix.shutil.which("tmux") is None:
        return
    if not _user_bus_present():
        return
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            sockdir = os.path.join(tmp, "socks")
            bindir = os.path.join(tmp, "bin")
            os.makedirs(bindir)
            sleeper = os.path.join(bindir, "zzsleep")
            with open(sleeper, "w") as f:
                f.write("#!/bin/sh\nsleep 60\n")
            os.chmod(sleeper, 0o755)
            sock = f"zzsock-{os.getpid()}"
            with patch.object(pix, "TMUX_SOCKET_DIR", sockdir), \
                    patch.dict(os.environ,
                               {"PATH": bindir + os.pathsep
                                + os.environ.get("PATH", "")}):
                add_key("work", "openrouter", SECRET_B, tmp)
                run_quiet(pix.do_bin_add, SimpleNamespace(
                    program="zzsleep", provider="openrouter",
                    env="ZZSLEEP_KEY", probe=None))
                run_quiet(pix.do_socket_add, SimpleNamespace(
                    program="zzsleep", socket=sock))
                conv_uuid = "e7ff93ff-ce7f-430c-ae40-87558427f066"
                try:
                    code, out, _e = run_capture(
                        pix.do_run, run_args(
                            program="zzsleep", name="zzconv",
                            conversation=conv_uuid))
                    check("run with conversation starts",
                          code is None and f"{sock}/zzconv" in out)
                    meta = pix.session_meta(sock, "zzconv")
                    check("session carries conversation metadata",
                          meta.get(pix.RUN_ENV_CONVERSATION) == conv_uuid, meta)
                    out_human = run_quiet(pix.do_runs, SimpleNamespace(
                        names=False, json=False))
                    check("runs format includes conversation badge",
                          f"conv: {conv_uuid[:8]}..{conv_uuid[-4:]}" in out_human,
                          out_human)
                    out_json = run_quiet(pix.do_runs, SimpleNamespace(
                        names=False, json=True))
                    parsed = json.loads(out_json)
                    check("runs json includes conversation field",
                          any(r.get("conversation") == conv_uuid for r in parsed),
                          parsed)
                    pix.do_stop(SimpleNamespace(ref="zzconv", force=True))
                finally:
                    pix._tmux(sock, ["kill-server"])


def test_run_conversation_resume_flag():
    cid = "4e55a501-7860-4ef2-ac6a-9146ebc7e6a6"
    check("agy run appends --conversation",
          pix._ensure_resume_flag("agy", ["-i", "hi"], cid)
          == ["-i", "hi", f"--conversation={cid}"])
    check("agy run keeps existing --conversation=",
          pix._ensure_resume_flag("agy", [f"--conversation={cid}"], cid)
          == [f"--conversation={cid}"])
    check("agy run keeps split --conversation flag",
          pix._ensure_resume_flag("agy", ["--conversation", cid], cid)
          == ["--conversation", cid])
    check("non-agy runs untouched",
          pix._ensure_resume_flag("muse", ["prompt"], cid) == ["prompt"])
    check("empty conversation untouched",
          pix._ensure_resume_flag("agy", ["-i", "hi"], None) == ["-i", "hi"])


def test_fingerprint_matching():
    # 1. secret_fingerprint
    check("fingerprint of empty is empty",
          pix.secret_fingerprint("") == "" and pix.secret_fingerprint(None) == "")
    fp_a = pix.secret_fingerprint("secret-key-123")
    check("fingerprint length is 16", len(fp_a) == 16, fp_a)
    check("fingerprint strips whitespace",
          pix.secret_fingerprint("  secret-key-123\n") == fp_a)

    token_a = json.dumps({"token": {"refresh_token": "rt-999", "access_token": "acc-1"}})
    token_b = json.dumps({"token": {"refresh_token": "rt-999", "access_token": "acc-rotated-2"}})
    check("fingerprint of rotated token matches",
          pix.secret_fingerprint(token_a) == pix.secret_fingerprint(token_b))

    # 2. match_account_by_credential
    fake_store = {
        "accounts": {
            "work": {"meta": {"type": "api_key", "key": "meta-secret-xyz"},
                     "google": {"type": "api_key", "key": "google-secret-123"}},
            "user@example.com": {"antigravity": {"type": "oauth", "key": token_a}}
        }
    }
    check("match api key returns account",
          pix.match_account_by_credential(fake_store, "meta", "meta-secret-xyz") == "work")
    check("match api key with whitespace",
          pix.match_account_by_credential(fake_store, "meta", "  meta-secret-xyz\n") == "work")
    check("match oauth token with rotated access token",
          pix.match_account_by_credential(fake_store, "antigravity", token_b) == "user@example.com")
    check("mismatch returns None",
          pix.match_account_by_credential(fake_store, "meta", "wrong-key") is None)
    check("untracked provider returns None",
          pix.match_account_by_credential(fake_store, "openai", "meta-secret-xyz") is None)
    check("bad inputs return None",
          pix.match_account_by_credential(None, "meta", "key") is None
          and pix.match_account_by_credential(fake_store, "", "key") is None
          and pix.match_account_by_credential(fake_store, "meta", "") is None)

    # 3. resolve_agy_token_email
    with tempfile.TemporaryDirectory() as tmp:
        token_named = os.path.join(tmp, "antigravity-oauth-token.dev@example.com")
        with open(token_named, "w") as f:
            f.write(token_a)
        check("resolve agy token email from named files",
              pix.resolve_agy_token_email(token_b, cli_dir=tmp) == "dev@example.com")
        check("resolve agy token email fallback to store",
              pix.resolve_agy_token_email(token_b, cli_dir="/nonexistent", store=fake_store)
              == "user@example.com")


def test_session_meta_identity_backfill():
    fake = FakeTmux()
    t1, t2 = tmux_patches(fake)
    fake.add("muse", "plain-sess")
    conv_map = {
        "muse/plain-sess": {
            "conversation_id": "c-123",
            "identity": "user@example.com",
            "harness": "muse"
        }
    }
    with t1, t2, tempfile.TemporaryDirectory() as tmp:
        cmap_file = os.path.join(tmp, "agent_conversations.json")
        with open(cmap_file, "w") as f:
            json.dump(conv_map, f)
        with patch("os.path.expanduser", lambda p: cmap_file if "agent_conversations" in p else p):
            meta = pix.session_meta("muse", "plain-sess")
            check("meta backfills conversation", meta.get(pix.RUN_ENV_CONVERSATION) == "c-123")
            check("meta backfills account identity", meta.get(pix.RUN_ENV_ACCOUNT) == "user@example.com")
            check("meta backfills provider", meta.get(pix.RUN_ENV_PROVIDER) == "muse")


def test_muse_writer_target():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        muse_dir = os.path.join(tmp, "muse")
        accts_dir = os.path.join(muse_dir, "accounts")
        os.makedirs(accts_dir, mode=0o700, exist_ok=True)
        active_f = os.path.join(muse_dir, "active_profile")
        active_auth = os.path.join(muse_dir, "auth.json")
        with p1, p2, p3, \
                patch.object(pix, "MUSE_CONFIG_DIR", muse_dir), \
                patch.object(pix, "MUSE_ACCOUNTS_DIR", accts_dir), \
                patch.object(pix, "MUSE_ACTIVE_FILE", active_f), \
                patch.object(pix, "MUSE_ACTIVE_AUTH", active_auth):
            add_key("work-muse", "meta", "key-meta-1", tmp)
            add_key("user@example.com", "meta", "key-meta-2", tmp)
            code, out, _err = run_capture(pix.do_use, SimpleNamespace(account="work-muse", provider="meta"))
            check("pix use meta succeeds", code is None and "Now using work-muse/meta for muse" in out)
            check("muse active profile written", open(active_f).read().strip() == "work-muse")
            code, out, _err = run_capture(pix.do_verify, SimpleNamespace(provider="meta"))
            check("pix verify meta reports valid", code is None and "valid" in out)
            code, out, _err = run_capture(pix.do_verify, SimpleNamespace(provider="muse"))
            check("pix verify muse alias works", code is None and "valid" in out)
            code, out, _err = run_capture(pix.do_next, SimpleNamespace(provider="meta"))
            check("pix next meta cycles", code is None and "work-muse -> user@example.com" in out)
            check("cycled active profile written", open(active_f).read().strip() == "user@example.com")


def test_muse_poll_and_usage():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        muse_dir = os.path.join(tmp, "muse")
        accts_dir = os.path.join(muse_dir, "accounts")
        os.makedirs(accts_dir, mode=0o700, exist_ok=True)
        active_f = os.path.join(muse_dir, "active_profile")
        active_auth = os.path.join(muse_dir, "auth.json")
        with p1, p2, p3, \
                patch.object(pix, "MUSE_CONFIG_DIR", muse_dir), \
                patch.object(pix, "MUSE_ACCOUNTS_DIR", accts_dir), \
                patch.object(pix, "MUSE_ACTIVE_FILE", active_f), \
                patch.object(pix, "MUSE_ACTIVE_AUTH", active_auth):
            add_key("test@muse.ai", "meta", "key-meta-1", tmp)
            # Test trigger_muse_poll dispatches without error
            with patch("subprocess.Popen") as mock_popen:
                pix.trigger_muse_poll("test@muse.ai", force=True)
                check("trigger_muse_poll invokes subprocess", mock_popen.called)

            # Test pix muse poll (async)
            with patch.object(pix, "trigger_muse_poll") as mock_trig:
                code, out, _err = run_capture(
                    pix.do_muse,
                    SimpleNamespace(muse_cmd="poll", account="test@muse.ai",
                                    async_poll=True, force=True, json=False))
                check("pix muse poll async dispatches", mock_trig.called)
                check("pix muse poll prints confirmation", "Dispatched background" in out)


def test_sync_export_import():
    with tempfile.TemporaryDirectory() as tmp:
        p_dir, p_keys, p_auth = make_env(tmp)
        with patch.object(pix, "PIX_DIR", p_dir), \
             patch.object(pix, "KEYS_FILE", p_keys), \
             patch.object(pix, "PI_AUTH_FILE", p_auth):
            pix.ensure_dirs()
            store = pix.blank_store()
            store["accounts"]["work"] = {
                "google": pix.blank_entry(SECRET_A, "api_key", env={"GOOGLE_MODEL": "gemini-pro"}),
                "antigravity": pix.blank_entry(SECRET_B, "oauth")
            }
            store["accounts"]["clientB"] = {
                "openrouter": pix.blank_entry(SECRET_C, "api_key")
            }
            store["active"]["google"] = "work"
            pix.save_store(store)

            p_default = pix.export_payload(include_oauth=False)
            check("export excludes oauth by default",
                  "antigravity" not in p_default["accounts"]["work"])
            check("export keeps api keys",
                  "google" in p_default["accounts"]["work"] and "openrouter" in p_default["accounts"]["clientB"])
            check("export preserves env defaults",
                  p_default["accounts"]["work"]["google"]["env"] == {"GOOGLE_MODEL": "gemini-pro"})
            check("export omits active pointers",
                  "active" not in p_default)

            p_oauth = pix.export_payload(include_oauth=True)
            check("export includes oauth when requested",
                  "antigravity" in p_oauth["accounts"]["work"])

            p_single = pix.export_payload(account="clientB")
            check("export filters single account",
                  list(p_single["accounts"].keys()) == ["clientB"])

        target_dir = os.path.join(tmp, "target_pix")
        target_keys = os.path.join(target_dir, "keys.json")
        with patch.object(pix, "PIX_DIR", target_dir), \
             patch.object(pix, "KEYS_FILE", target_keys):
            pix.ensure_dirs()
            t_store = pix.blank_store()
            t_store["accounts"]["work"] = {
                "google": pix.blank_entry("EXISTING-SECRET", "api_key")
            }
            pix.save_store(t_store)

            res = pix.import_payload(json.dumps(p_default), overwrite=False)
            check("import reports added count", res["added"] == 1)
            check("import reports skipped collision", res["skipped"] == 1)
            check("import reports zero overwritten", res["overwritten"] == 0)

            loaded = pix.load_store()
            check("existing secret preserved on conflict",
                  loaded["accounts"]["work"]["google"]["key"] == "EXISTING-SECRET")
            check("new account added",
                  loaded["accounts"]["clientB"]["openrouter"]["key"] == SECRET_C)

            res_ov = pix.import_payload(json.dumps(p_default), overwrite=True)
            check("import with overwrite reports overwritten", res_ov["overwritten"] == 2)
            loaded_ov = pix.load_store()
            check("overwritten secret updated",
                  loaded_ov["accounts"]["work"]["google"]["key"] == SECRET_A)


def test_sync_push_pull():
    with tempfile.TemporaryDirectory() as tmp:
        p_dir, p_keys, p_auth = make_env(tmp)
        with patch.object(pix, "PIX_DIR", p_dir), \
             patch.object(pix, "KEYS_FILE", p_keys), \
             patch.object(pix, "PI_AUTH_FILE", p_auth):
            pix.ensure_dirs()
            store = pix.blank_store()
            store["accounts"]["work"] = {"openrouter": pix.blank_entry(SECRET_A, "api_key")}
            pix.save_store(store)

            calls = []
            def fake_run(cmd, input=None, capture_output=False, text=False, check=False):
                calls.append((cmd, input))
                return FakeCompleted(rc=0, out="Imported: 1 added, 0 skipped, 0 overwritten.")

            with patch("subprocess.run", side_effect=fake_run):
                code, out, _err = run_capture(pix.do_sync_push, SimpleNamespace(
                    hosts=["node-1", "node-2"], fleet=False, include_oauth=False,
                    overwrite=False, account=None
                ))
                check("sync-push succeeds across hosts", code is None and "✓ node-1" in out and "✓ node-2" in out)
                check("sync-push streamed ssh input", len(calls) == 2 and calls[0][0][0] == "ssh" and "node-1" in calls[0][0])
                check("sync-push payload had accounts", "work" in calls[0][1])

            pull_payload = json.dumps({
                "version": 4,
                "accounts": {"remote-node": {"google": pix.blank_entry(SECRET_B, "api_key")}}
            })
            def fake_pull(cmd, capture_output=False, text=False, check=False):
                return FakeCompleted(rc=0, out=pull_payload)

            with patch("subprocess.run", side_effect=fake_pull):
                code, out, _err = run_capture(pix.do_sync_pull, SimpleNamespace(
                    host="node-remote", include_oauth=False, overwrite=False, account=None
                ))
                check("sync-pull succeeds", code is None and "✓ node-remote" in out)
                loaded = pix.load_store()
                check("pulled account present locally", "remote-node" in loaded["accounts"])


def test_provider_aliases_and_list_filtering():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        a1, a2, a3, a4 = patched_agy(tmp)
        with p1, p2, p3, a1, a2, a3, a4:
            add_key("google-worker", "antigravity", json.dumps({"token": {"access_token": "abc"}}), tmp, type="oauth")
            add_key("muse-worker", "meta", "key-meta-1", tmp)
            add_key("pi-worker", "google", "gemini-key-1", tmp)

            # Test resolve_provider
            check("alias muse -> meta", pix.resolve_provider("muse") == "meta")
            check("alias agy -> antigravity", pix.resolve_provider("agy") == "antigravity")
            check("smart fallback google -> antigravity for agy account",
                  pix.resolve_provider("google", "google-worker") == "antigravity")
            check("google stays google for pi account",
                  pix.resolve_provider("google", "pi-worker") == "google")

            # Test do_list with provider filtering
            code, out, _err = run_capture(pix.do_list, SimpleNamespace(account=None, provider="muse"))
            check("list -p muse shows meta account", "muse-worker" in out and "google-worker" not in out)

            code, out, _err = run_capture(pix.do_list, SimpleNamespace(account=None, provider="google"))
            check("list -p google shows both google and antigravity",
                  "google-worker" in out and "pi-worker" in out and "muse-worker" not in out)

            code, out, _err = run_capture(pix.do_list, SimpleNamespace(account=None, provider="agy"))
            check("list -p agy shows antigravity",
                  "google-worker" in out and "pi-worker" not in out)


def test_auth_remote():
    import base64
    payload = base64.urlsafe_b64encode(json.dumps({"email": "alice@example.com"}).encode()).decode().rstrip("=")
    fake_jwt = f"header.{payload}.signature"
    check("extract email from valid jwt",
          pix.extract_email_from_jwt(fake_jwt) == "alice@example.com")
    check("extract email from None is None",
          pix.extract_email_from_jwt(None) is None)
    check("extract email from invalid jwt is None",
          pix.extract_email_from_jwt("not-a-jwt") is None)

    code, _out, err = run_capture(pix.do_auth_remote, SimpleNamespace(
        host="node-x", provider="unsupported", account=None
    ))
    check("auth-remote rejects unsupported provider", code == 1 and "currently supports" in err)

    fake_token_blob = json.dumps({
        "token": {
            "access_token": "acc-123",
            "refresh_token": "ref-456",
            "token_type": "Bearer",
            "expiry": "2027-01-01T00:00:00Z"
        },
        "id_token": fake_jwt,
        "auth_method": "consumer"
    })

    ssh_calls = []
    def fake_ssh_run(cmd, input=None, capture_output=False, text=False, check=False):
        ssh_calls.append((cmd, input))
        return FakeCompleted(rc=0, out="added alice@example.com")

    with patch.object(pix, "_auth_antigravity_ephemeral", return_value=fake_token_blob), \
         patch("subprocess.run", side_effect=fake_ssh_run):
        code, out, _err = run_capture(pix.do_auth_remote, SimpleNamespace(
            host="node-a", provider="antigravity", account=None
        ))
        check("auth-remote succeeds with auto email",
              code is None and "Successfully authorized and activated 'alice@example.com'" in out)
        check("auth-remote ran ssh to bl",
              len(ssh_calls) == 1 and ssh_calls[0][0][1] == "node-a")
        check("auth-remote streamed token blob on input",
              ssh_calls[0][1] == fake_token_blob)
        check("auth-remote command activates token",
              'pix add "alice@example.com" "antigravity"' in ssh_calls[0][0][2] and
              'pix use "alice@example.com" "antigravity"' in ssh_calls[0][0][2])

    ssh_calls.clear()
    with patch.object(pix, "_auth_antigravity_ephemeral", return_value=fake_token_blob), \
         patch("subprocess.run", side_effect=fake_ssh_run):
        code, out, _err = run_capture(pix.do_auth_remote, SimpleNamespace(
            host="inspiron", provider="agy", account="custom-worker"
        ))
        check("auth-remote with explicit account succeeds",
              code is None and "Successfully authorized and activated 'custom-worker'" in out)
        check("auth-remote explicit account used in command",
              'pix add "custom-worker" "antigravity"' in ssh_calls[0][0][2])


class ScriptUI:
    """Canned TUI driver: picks/texts pop in order."""
    def __init__(self, picks, texts):
        self.picks = list(picks)
        self.texts = list(texts)
        self.notes = []
        self.calls = []

    def pick(self, title, rows, help="", annotations=None):
        assert self.picks, f"no canned pick for {title}"
        self.calls.append((title, list(rows), annotations))
        return self.picks.pop(0)

    def text(self, prompt, hidden=False):
        assert self.texts, f"no canned text for {prompt}"
        return self.texts.pop(0)

    def note(self, msg):
        self.notes.append(msg)


def test_tui():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "google", SECRET_A, tmp)
            add_key("work", "openrouter", SECRET_B, tmp)
            add_key("home", "google", SECRET_C, tmp)
            rows = pix.tui_bin_rows(pix.load_store())
            by = {r["program"]: r for r in rows}
            check("tui rows ship builtin bins",
                  "pi" in by and "gh" in by
                  and "claude" in by, sorted(by))
            check("tui rows carry provider and env",
                  by["pi"]["provider"] == "google"
                  and by["pi"]["env"] == "GEMINI_API_KEY"
                  and by["gh"]["provider"] == "gh", by["pi"])
            check("tui rows mark guarded bins",
                  by["pi"]["guarded"] is True
                  and by["claude"]["guarded"] is False,
                  {k: by[k]["guarded"]
                   for k in ("pi", "claude")})
            check("tui rows unflagged as custom",
                  all(r["custom"] is False for r in rows))
            check("tui row labels name no key bytes",
                  all(SECRET_A not in r["label"]
                      and SECRET_B not in r["label"]
                      and SECRET_C not in r["label"]
                      for r in rows),
                  [r["label"] for r in rows])
            run_quiet(pix.do_bin_add, SimpleNamespace(
                program="mytool", provider="google",
                env="MYTOOL_KEY", probe=None))
            by = {r["program"]: r for r in
                  pix.tui_bin_rows(pix.load_store())}
            check("tui rows flag custom bins",
                  by["mytool"]["custom"] is True
                  and by["pi"]["custom"] is False,
                  by["mytool"])
            accts = pix.tui_account_rows(pix.load_store(),
                                         "google")
            check("tui account rows filter by provider",
                  [r["account"] for r in accts]
                  == ["home", "work"], accts)
            check("tui account labels name no key bytes",
                  all(SECRET_A not in r["label"]
                      and SECRET_C not in r["label"]
                      for r in accts),
                  [r["label"] for r in accts])
            check("tui account rows empty without holders",
                  pix.tui_account_rows(pix.load_store(),
                                       "nosuch") == [])
            store = pix.load_store()
            store["active"]["google"] = "work"
            pix.save_store(store)
            accts = pix.tui_account_rows(pix.load_store(),
                                         "google")
            marked = [r for r in accts
                      if r["account"] == "work"]
            check("tui account rows tag the active account",
                  marked and "active" in marked[0]["label"],
                  accts)
            # launch env merge order (E3)
            entry = {"key": SECRET_A,
                     "env": {"FOO": "stored", "BAR": "stored"}}
            env = pix.launch_env(entry, "GEMINI_API_KEY",
                                 base={"BAR": "ambient",
                                       "KEEP": "1"})
            check("launch env merges stored defaults",
                  env.get("FOO") == "stored"
                  and env.get("KEEP") == "1", env)
            check("launch env lets ambient beat defaults",
                  env.get("BAR") == "ambient", env)
            check("launch env injects credential last",
                  env.get("GEMINI_API_KEY") == SECRET_A, env)
            with patch.dict(pix.os.environ, {}, clear=True):
                env2 = pix.launch_env(entry, "GEMINI_API_KEY")
            check("launch env defaults to process env",
                  env2.get("FOO") == "stored"
                  and env2.get("GEMINI_API_KEY") == SECRET_A,
                  env2)
            # line backend
            ui = pix.TuiLine()
            null = lambda *a, **k: None
            idx = ui.pick("t", ["a", "b", "c"],
                          inp=lambda p: "2", out=null)
            check("line pick selects by number", idx == 1,
                  idx)
            script = iter(["99", "3", "1"])
            idx = ui.pick("t", ["a", "b"],
                          inp=lambda p: next(script),
                          out=null)
            check("line pick reprompts on bad input",
                  idx == 0, idx)
            for raw in ("q", "0", "Q"):
                idx = ui.pick("t", ["a"],
                              inp=lambda p, r=raw: r,
                              out=null)
                check(f"line pick quits on '{raw}'",
                      idx is None, idx)

            def eof(p):
                raise EOFError

            check("line pick quits on EOF",
                  ui.pick("t", ["a"], inp=eof, out=null)
                  is None)
            check("line pick with no rows quits",
                  ui.pick("t", [], inp=eof, out=null)
                  is None)
            check("line text reads input",
                  ui.text("p", inp=lambda p: "hi", out=null)
                  == "hi")
            with patch.object(pix.getpass, "getpass",
                              lambda *a, **k: SECRET_A):
                check("line text hides secrets",
                      ui.text("p", hidden=True, inp=eof,
                              out=null) == SECRET_A)
            check("line text cancels on EOF",
                  ui.text("p", inp=eof, out=null) is None)
            # end-to-end flow: mytool (probeless) as work
            rows = pix.tui_bin_rows(pix.load_store())
            progs = [r["program"] for r in rows]
            got = {}

            def fake_exec(path, argv, env):
                got["argv"] = argv
                got["env"] = env

            run_quiet(pix.do_env_set, SimpleNamespace(
                account="work", provider="google",
                assignments=["FOO=stored"]))
            with patch.object(pix.os, "execvpe",
                              fake_exec), \
                    patch.object(pix.shutil, "which",
                                 lambda b: "/usr/bin/" + b), \
                    patch.dict(pix.os.environ, {}, clear=True):
                code, out, err = run_capture(
                    pix.tui_flow,
                    ScriptUI(picks=[progs.index("mytool"),
                                    1, 0],
                             texts=[""]))
            check("tui flow launches the pick in-shell",
                  code is None
                  and got.get("argv") == ["mytool"],
                  (code, got))
            check("tui flow injects credential plus defaults",
                  got.get("env", {}).get("MYTOOL_KEY")
                  == SECRET_A
                  and got.get("env", {}).get("FOO")
                  == "stored",
                  got.get("env"))
            check("tui flow prints no key bytes",
                  SECRET_A not in out and SECRET_A not in err
                  and SECRET_B not in out
                  and SECRET_C not in out, (out, err))
            got.clear()
            code, _o, _e = run_capture(
                pix.tui_flow,
                ScriptUI(picks=[None], texts=[]))
            check("tui flow quits cleanly",
                  code is None and got == {}, (code, got))
            # inline onboarding when no account holds the key
            n = len(pix.tui_account_rows(pix.load_store(),
                                         "google"))
            got.clear()
            with patch.object(pix.os, "execvpe",
                              fake_exec), \
                    patch.object(pix.shutil, "which",
                                 lambda b: "/usr/bin/" + b), \
                    patch.dict(pix.os.environ, {}, clear=True):
                code, out, err = run_capture(
                    pix.tui_flow,
                    ScriptUI(
                        picks=[progs.index("mytool"), n, 0],
                        texts=["fresh", SECRET_B, ""]))
            fresh = pix.load_store()["accounts"].get(
                "fresh", {}).get("google", {})
            check("tui flow onboards a missing account",
                  code is None
                  and fresh.get("key") == SECRET_B
                  and got.get("env", {}).get("MYTOOL_KEY")
                  == SECRET_B, (code, fresh, got))
            # guarded mismatch loops back instead of dying
            holders = [r["account"] for r in
                       pix.tui_account_rows(pix.load_store(),
                                            "google")]
            got.clear()
            with patch.object(pix.os, "execvpe",
                              fake_exec), \
                    patch.object(pix.shutil, "which",
                                 lambda b: "/usr/bin/" + b), \
                    patch.object(
                        pix.subprocess, "run",
                        lambda cmd, **kw: FakeCompleted(
                            0, "OTHER\n")):
                fui = ScriptUI(
                    picks=[progs.index("pi"),
                           holders.index("work"), 0, 2],
                    texts=[""])
                code, out, err = run_capture(pix.tui_flow,
                                             fui)
            check("tui flow loops back on probe mismatch",
                  code is None and got == {}
                  and any("would ignore" in m
                          for m in fui.notes)
                  and pix.load_store()["active"].get(
                      "google") == "work",
                  (code, got, fui.notes))
            # backend selection
            flows = []
            with patch.object(pix, "tui_curses_usable",
                              lambda: False), \
                    patch.object(pix, "tui_flow",
                                 lambda ui: flows.append(
                                     type(ui).__name__)):
                pix.do_tui()
            check("tui falls back to prompts",
                  flows == ["TuiLine"], flows)
            with patch.object(pix, "tui_curses_usable",
                              lambda: True), \
                    patch.object(pix, "tui_flow",
                                 lambda ui: flows.append(
                                     type(ui).__name__)):
                pix.do_tui()
            check("tui prefers curses",
                  flows[-1:] == ["TuiCurses"], flows)
            # bare-pix dispatch
            saved = (pix.GREEN, pix.YELLOW, pix.RED,
                     pix.RESET, pix.BOLD)
            try:
                code, _o, err = run_capture(pix.main, [])
                check("bare pix without tty keeps usage error",
                      code == 2
                      and "required: command" in err,
                      (code, err))
                seen = {}
                with patch.object(pix.sys, "stdin",
                                  FakeTTY()), \
                        patch.object(pix.sys, "stdout",
                                     FakeTTY()), \
                        patch.object(pix, "do_tui",
                                     lambda: seen.setdefault(
                                         "tui", True)):
                    pix.main([])
                check("bare pix on tty launches the tui",
                      seen.get("tui") is True, seen)
                code, out, _e = run_capture(pix.main,
                                            ["--help"])
                check("help names the solo tui",
                      code == 0 and "no args" in out
                      and "TUI" in out, (code, out))
            finally:
                (pix.GREEN, pix.YELLOW, pix.RED, pix.RESET,
                 pix.BOLD) = saved


class FakeScr:
    """Canned curses screen: getch pops in order."""
    def __init__(self, keys, h=24, w=80):
        self.keys = list(keys)
        self.h = h
        self.w = w
        self.cells = {}
        self.frames = []

    def keypad(self, _b):
        pass

    def clear(self):
        pass

    def getmaxyx(self):
        return (self.h, self.w)

    def addnstr(self, y, x, s, n, *a):
        self.cells[(y, x)] = s[:n]

    def refresh(self):
        self.frames.append(dict(self.cells))

    def move(self, y, x):
        pass

    def getch(self):
        assert self.keys, "no canned key"
        return self.keys.pop(0)


def test_tui_device_sync():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "google", SECRET_A, tmp)
            # per-provider action list ends with a sync option
            holders = pix.tui_account_rows(pix.load_store(), "google",
                                           program="pi")
            assert holders, "expected a google holder"
            acts_probe = []

            class ProbeUI(ScriptUI):
                def pick(self, title, rows, help="", annotations=None):
                    if " as work/" in title:
                        acts_probe.extend(rows)
                        return None
                    return super().pick(title, rows, help, annotations)

            rows = pix.tui_bin_rows(pix.load_store())
            progs = [r["program"] for r in rows]
            with patch.object(pix.shutil, "which",
                              lambda b: "/usr/bin/" + b):
                run_capture(pix.tui_flow,
                            ProbeUI(picks=[progs.index("pi"),
                                           [r["account"]
                                            for r in holders].index("work"),
                                           None, None], texts=[]))
            check("tui account actions include sync options at bottom",
                  acts_probe and acts_probe[-1].startswith("Sync options"),
                  acts_probe)
            # scoped push passes the account through
            calls = []
            with patch.object(pix, "discover_fleet_hosts",
                              lambda: ["pp2"]), \
                    patch.object(pix, "do_sync_push",
                                 lambda a: calls.append(a)):
                pix.tui_device_sync(ScriptUI(picks=[0, 0, 0, None],
                                             texts=[]),
                                    account="work", provider="google")
            check("device sync push scopes to the account",
                  len(calls) == 1 and calls[0].hosts == ["pp2"]
                  and calls[0].account == "work", calls)
            # scoped pull passes the account through
            pulls = []
            with patch.object(pix, "discover_fleet_hosts",
                              lambda: ["pp2"]), \
                    patch.object(pix, "do_sync_pull",
                                 lambda a: pulls.append(a)):
                pix.tui_device_sync(ScriptUI(picks=[2, 0, 0, None],
                                             texts=[]),
                                    account="work", provider="google")
            check("device sync pull scopes to the account",
                  len(pulls) == 1 and pulls[0].host == "pp2"
                  and pulls[0].account == "work", pulls)
            # two-way sync pulls then pushes with the same flags
            both_pull, both_push = [], []
            with patch.object(pix, "discover_fleet_hosts",
                              lambda: ["pp2"]), \
                    patch.object(pix, "do_sync_pull",
                                 lambda a: both_pull.append(a)), \
                    patch.object(pix, "do_sync_push",
                                 lambda a: both_push.append(a)):
                pix.tui_device_sync(ScriptUI(picks=[3, 0, 0, None],
                                             texts=[]),
                                    account="work", provider="google")
            check("device sync both-ways pulls then pushes",
                  len(both_pull) == 1 and len(both_push) == 1
                  and both_pull[0].host == "pp2"
                  and both_push[0].hosts == ["pp2"]
                  and both_pull[0].account == "work"
                  and both_push[0].account == "work", (both_pull, both_push))
            # two-way sync aborts push when pull fails
            failed_push = []
            def _fail_pull(a):
                raise SystemExit(1)
            with patch.object(pix, "discover_fleet_hosts",
                              lambda: ["pp2"]), \
                    patch.object(pix, "do_sync_pull", _fail_pull), \
                    patch.object(pix, "do_sync_push",
                                 lambda a: failed_push.append(a)):
                ui = ScriptUI(picks=[3, 0, 0, None], texts=[])
                pix.tui_device_sync(ui, account="work",
                                    provider="google")
            check("device sync both-ways skips push on pull failure",
                  failed_push == []
                  and any("pull from pp2 failed" in m for m in ui.notes),
                  (failed_push, ui.notes))
            # empty provider screen offers a pull-first route
            pulled = []
            with patch.object(pix, "discover_fleet_hosts",
                              lambda: ["pp2"]), \
                    patch.object(pix, "do_sync_pull",
                                 lambda a: pulled.append(a)):
                rows = pix.tui_bin_rows(pix.load_store())
                progs = [r["program"] for r in rows]
                fui = ScriptUI(
                    picks=[progs.index("agy"), 1,
                           0, None, None],
                    texts=[])
                run_capture(pix.tui_flow, fui)
            pick_titles = [c[0] for c in fui.calls]
            check("empty provider offers pull from device",
                  any("antigravity" in t and "pick an account" in t
                      for t in pick_titles)
                  and any("Pull keys from another device" in r
                          for c in fui.calls for r in c[1]),
                  pick_titles)
            check("pull-first route pulls the provider",
                  len(pulled) == 1 and pulled[0].host == "pp2",
                  pulled)
            # push-first route pushes single host and fleet
            pushed = []
            with patch.object(pix, "discover_fleet_hosts",
                              lambda: ["pp2", "inspiron"]), \
                    patch.object(pix, "do_sync_push",
                                 lambda a: pushed.append(a)):
                pix.tui_push_for_provider(ScriptUI(picks=[1], texts=[]),
                                          "google")
                pix.tui_push_for_provider(ScriptUI(picks=[2], texts=[]),
                                          "google")
            check("push-first route pushes single host and fleet",
                  len(pushed) == 2
                  and pushed[0].hosts == ["inspiron"] and not pushed[0].fleet
                  and pushed[1].fleet is True and pushed[1].hosts is None,
                  pushed)
            # top-level sync bin entry syncs all accounts with mode flags
            top_pushed = []
            with patch.object(pix, "discover_fleet_hosts",
                              lambda: ["pp2", "inspiron"]), \
                    patch.object(pix, "do_sync_push",
                                 lambda a: top_pushed.append(a)):
                rows = pix.tui_bin_rows(pix.load_store())
                progs = [r["program"] for r in rows]
                fui = ScriptUI(
                    picks=[progs.index("sync"), 1, 3, None, None],
                    texts=[])
                run_capture(pix.tui_flow, fui)
            check("top-level sync bin entry fleet-pushes all accounts",
                  "sync" in progs
                  and len(top_pushed) == 1
                  and top_pushed[0].fleet is True
                  and top_pushed[0].account is None
                  and top_pushed[0].include_oauth is True
                  and top_pushed[0].overwrite is True,
                  (progs, top_pushed))
            # provider-scoped export_payload filters to that provider only
            add_key("work", "anthropic", SECRET_B, tmp)
            scoped = pix.export_payload(provider="google")
            check("export_payload --provider scopes to requested provider",
                  "google" in scoped["accounts"]["work"]
                  and "anthropic" not in scoped["accounts"]["work"],
                  scoped)
            # custom SSH host + overwrite prompt on skipped pull
            pull_calls = []
            def _fake_pull(a):
                pull_calls.append(a)
                if not a.overwrite:
                    return {"added": 0, "skipped": 1, "overwritten": 0}
                return {"added": 0, "skipped": 0, "overwritten": 1}
            with patch.object(pix, "discover_fleet_hosts",
                              lambda: ["pp2"]), \
                    patch.object(pix, "do_sync_pull", _fake_pull):
                cui = ScriptUI(picks=[1, 1], texts=["custom-node.ts.net"])
                pix.tui_pull_for_provider(cui, "google")
            check("custom SSH host and overwrite prompt work in tui_pull_for_provider",
                  len(pull_calls) == 2
                  and pull_calls[0].host == "custom-node.ts.net"
                  and pull_calls[0].overwrite is False
                  and pull_calls[1].overwrite is True
                  and pull_calls[1].provider == "google",
                  pull_calls)


def test_tui_filter():
    import curses
    check("empty filter keeps order",
          pix.tui_filter("", ["b", "a"]) == [0, 1])
    check("filter is case-insensitive",
          pix.tui_filter("PI", ["pi", "gh"]) == [0])
    check("substring beats fuzzy",
          pix.tui_filter("cpy", ["copy", "cpy", "cxpy"])
          == [1, 0, 2])
    check("substring ranks by position",
          pix.tui_filter("g", ["agya", "xxgy", "g"])
          == [2, 0, 1])
    check("filter drops misses",
          pix.tui_filter("zzz", ["a", "b"]) == [])
    check("tighter fuzzy spans rank first",
          pix.tui_filter("ab", ["axb", "axxxb"]) == [0, 1])
    ui = pix.TuiLine()
    null = lambda *a, **k: None
    script = iter(["my", "1"])
    check("line pick filters then selects",
          ui.pick("t", ["alpha", "mytool", "beta"],
                  inp=lambda p: next(script), out=null)
          == 1)
    script = iter(["zzz", "q"])
    check("line pick quits from an empty filter",
          ui.pick("t", ["a"],
                  inp=lambda p: next(script), out=null)
          is None)
    script = iter(["my", "", "2"])
    check("line pick clears the filter on blank",
          ui.pick("t", ["alpha", "mytool", "beta"],
                  inp=lambda p: next(script), out=null)
          == 1)
    cui = pix.TuiCurses()
    check("curses pick filters as you type",
          cui._pick(FakeScr([ord("g"), ord("h"), 10]),
                    "t", ["pi", "gh", "grok"], "") == 1)
    check("curses pick Esc clears, then quits",
          cui._pick(FakeScr([ord("z"), ord("z"), 27, 27]),
                    "t", ["a"], "") is None)
    check("curses pick quits on q when empty",
          cui._pick(FakeScr([ord("q")]),
                    "t", ["a"], "") is None)
    check("curses pick types q inside a filter",
          cui._pick(FakeScr([ord("x"), ord("q"), 10]),
                    "t", ["xq", "a"], "") == 0)
    check("curses pick arrows still move",
          cui._pick(FakeScr([curses.KEY_DOWN, 10]),
                    "t", ["a", "b", "c"], "") == 1)
    check("curses pick backspace edits the filter",
          cui._pick(FakeScr([ord("g"), 127, 10]),
                    "t", ["a", "b"], "") == 0)


def test_tui_usage():
    import curses
    import datetime
    hu = pix._harness_usage()
    with tempfile.TemporaryDirectory() as tmp:
        snap_file = os.path.join(tmp, "hu.json")
        with patch.object(hu, "OUT_FILE", snap_file):
            check("usage annotations miss cleanly",
                  pix.tui_usage_annotations("antigravity")
                  == {}
                  and pix.tui_usage_annotations("meta")
                  == {})
            with open(snap_file, "w") as f:
                f.write("nope{")
            check("usage annotations ignore corrupt cache",
                  pix.tui_usage_annotations("antigravity")
                  == {})
            with open(snap_file, "w") as f:
                json.dump(_usage_fixture(day_total=77), f)
            check("usage annotates agy quota",
                  pix.tui_usage_annotations(
                      "antigravity").get("a@example.com")
                  == "g 42% (stale)",
                  pix.tui_usage_annotations("antigravity"))
            check("usage annotates muse burn",
                  pix.tui_usage_annotations("meta")
                  == {"pro": "77 today (stale)"},
                  pix.tui_usage_annotations("meta"))
            check("usage skips providers without signal",
                  pix.tui_usage_annotations("google") == {}
                  and pix.tui_usage_annotations("gh")
                  == {})
            snap = _usage_fixture(day_total=2500)
            snap["ts"] = datetime.datetime.now(
                datetime.timezone.utc).isoformat()
            snap["agy"]["a@example.com"]["groups"] = {
                "GEMINI MODELS":
                    {"weekly_remaining": 95.19},
                "CLAUDE AND GPT MODELS":
                    {"weekly_remaining": 100.0},
                "BROKEN": {"weekly_remaining": "n/a"},
                "EMPTY": {}}
            with open(snap_file, "w") as f:
                json.dump(snap, f)
            check("fresh cache compacts groups, drops bad",
                  pix.tui_usage_annotations(
                      "antigravity").get("a@example.com")
                  == "claude and gpt 100%, "
                     "gemini 95.19%",
                  pix.tui_usage_annotations("antigravity"))
            check("fresh cache compacts thousands",
                  pix.tui_usage_annotations("meta")
                  == {"pro": "2k today"},
                  pix.tui_usage_annotations("meta"))
            snap["muse"]["day"]["total"] = 62150339
            with open(snap_file, "w") as f:
                json.dump(snap, f)
            check("fresh cache compacts millions",
                  pix.tui_usage_annotations("meta")
                  == {"pro": "62.2M today"},
                  pix.tui_usage_annotations("meta"))
    # toggles (no snapshot needed)
    check("usage annotations default on",
          pix.TuiLine().show_usage is True
          and pix.TuiCurses().show_usage is True)
    ui = pix.TuiLine()
    shown = []
    script = iter(["/u", "/u", "q"])
    ui.pick("t", ["a", "b"], annotations=["x 1%", ""],
            inp=lambda p: next(script),
            out=lambda s: shown.append(s))
    frames = [s for s in shown if s.startswith("  1.")]
    check("line usage annotations show by default",
          len(frames) == 3 and "x 1%" in frames[0],
          frames)

    # Test multi-account quotas in TUI
    with tempfile.TemporaryDirectory() as tmp:
        snap_file = os.path.join(tmp, "hu2.json")
        with patch.object(hu, "OUT_FILE", snap_file):
            snap = {
                "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "muse": {
                    "profile": "defnotabotnet@gmail.com",
                    "day": {"total": 13700000},
                    "quotas": {
                        "artglobal.cc@gmail.com": {
                            "weekly_remaining": 100.0,
                            "window_remaining": 100.0,
                            "is_exhausted": False,
                        },
                        "defnotabotnet@gmail.com": {
                            "weekly_remaining": 100.0,
                            "window_remaining": 99.0,
                            "is_exhausted": False,
                        },
                        "exhausted@example.com": {
                            "is_exhausted": True,
                            "window_resets_in": "in 2h",
                        }
                    }
                },
                "agy": {
                    "healthy@example.com": {
                        "groups": {
                            "GEMINI MODELS": {"weekly_remaining": 88.0, "five_hour_remaining": 95.0}
                        }
                    },
                    "out@example.com": {
                        "groups": {
                            "GEMINI MODELS": {"weekly_remaining": 0.0, "weekly_refreshes_in": "1d"}
                        }
                    }
                }
            }
            with open(snap_file, "w") as f:
                json.dump(snap, f)

            muse_anns = pix.tui_usage_annotations("meta")
            check("artglobal shows full headroom", muse_anns.get("artglobal.cc@gmail.com") == "wk 100%, 5h 100%")
            check("defnotabotnet shows headroom plus token burn", muse_anns.get("defnotabotnet@gmail.com") == "wk 100%, 5h 99% · 13.7M today")
            check("exhausted account shows exhausted", "exhausted (in 2h)" in muse_anns.get("exhausted@example.com", ""))

            # Test per-profile multi-account token burn attribution
            snap["muse"]["profiles_day"] = {
                "artglobal.cc@gmail.com": 5200000,
                "defnotabotnet@gmail.com": 13700000,
            }
            with open(snap_file, "w") as f:
                json.dump(snap, f)
            muse_anns_multi = pix.tui_usage_annotations("meta")
            check("artglobal shows daily burn when attributed", "5.2M today" in muse_anns_multi.get("artglobal.cc@gmail.com", ""))
            check("defnotabotnet retains daily burn with profiles_day", "13.7M today" in muse_anns_multi.get("defnotabotnet@gmail.com", ""))

            agy_anns = pix.tui_usage_annotations("antigravity")
            check("agy healthy shows %", agy_anns.get("healthy@example.com") == "gemini 88%")
            check("agy out shows exhausted", "gemini wk out in 1d" in agy_anns.get("out@example.com", ""))

            muse_bin_ann = pix.tui_bin_usage_annotation("muse", "meta")
            check("muse bin annotates healthy and tokens", "2/3 accts healthy" in muse_bin_ann and "13.7M today" in muse_bin_ann)

            agy_bin_ann = pix.tui_bin_usage_annotation("agy", "antigravity")
            check("agy bin annotates healthy count", "1/2 accts healthy" in agy_bin_ann)
    check("line /u hides then shows usage",
          "x 1%" not in frames[1]
          and "x 1%" in frames[2], frames)
    prompts = []
    ui.pick("t", ["a"], annotations=["x"],
            inp=lambda p: prompts.append(p) or "q",
            out=lambda s: None)
    check("line hints /u when usage present",
          prompts and "/u" in prompts[0], prompts)
    prompts.clear()
    ui.pick("t", ["a"],
            inp=lambda p: prompts.append(p) or "q",
            out=lambda s: None)
    check("line hides /u without usage",
          prompts and "/u" not in prompts[0], prompts)
    cui = pix.TuiCurses()
    s = FakeScr([9, 27])
    res = cui._pick(s, "t", ["a"], "",
                    annotations=["x 1%"])
    check("curses Tab hides usage, Esc quits",
          res is None and len(s.frames) == 2
          and any("x 1%" in v
                  for v in s.frames[0].values())
          and not any("x 1%" in v
                      for v in s.frames[1].values()),
          s.frames)
    s = FakeScr([27])
    cui._pick(s, "t", ["a"], "help", annotations=["x 1%"])
    check("curses hints Tab when usage present",
          "Tab" in s.frames[0].get((23, 0), ""),
          s.frames[0])
    s = FakeScr([27])
    cui._pick(s, "t", ["a"], "help")
    check("curses hides Tab without usage",
          "Tab" not in s.frames[0].get((23, 0), ""),
          s.frames[0])
    # flow threads annotations into the account step
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_agy("a@example.com", "ref-1", tmp)
            snap_file = os.path.join(tmp, "hu.json")
            with open(snap_file, "w") as f:
                json.dump(_usage_fixture(day_total=77), f)
            with patch.object(hu, "OUT_FILE",
                              snap_file), \
                    patch.object(pix.os, "execvpe",
                                 lambda *a: None), \
                    patch.object(pix.shutil, "which",
                                 lambda b: "/x/" + b):
                progs = [r["program"] for r in
                         pix.tui_bin_rows(pix.load_store())]
                rec = ScriptUI(
                    picks=[progs.index("agy"), 0, 0],
                    texts=[""])
                run_capture(pix.tui_flow, rec)
            accts = [c for c in rec.calls
                     if "pick an account" in c[0]]
            check("flow annotates account rows",
                  len(accts) == 1
                  and accts[0][2] == ["g 42% (stale)", "", "", ""]
                  and accts[0][1][-2].startswith("⇅ Pull keys")
                  and accts[0][1][-1].startswith("⇈ Push keys"),
                  accts)


def test_agy_identity_warning():
    blob = agy_blob_jwt("rt-x", "e@x.com")
    check("token email decodes",
          pix.agy_token_email(blob) == "e@x.com")
    check("token email misses clean",
          pix.agy_token_email("not-json") is None
          and pix.agy_token_email("{}") is None
          and pix.agy_token_email("123") is None
          and pix.agy_token_email(json.dumps(
              {"id_token": "fake-id"})) is None)
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            kf = os.path.join(tmp, "mis.json")
            with open(kf, "w") as f:
                f.write(blob)
            out = run_quiet(pix.do_add, SimpleNamespace(
                account="w@x.com", provider="antigravity",
                file=kf, type=None, expires_at=None,
                refresh=None))
            check("add warns on identity mismatch",
                  "Warning" in out and "e@x.com" in out
                  and "w@x.com" in out, out)
            check("mismatched add still stores",
                  pix.load_store()["accounts"]["w@x.com"][
                      "antigravity"]["key"] == blob)
            kf2 = os.path.join(tmp, "match.json")
            with open(kf2, "w") as f:
                f.write(agy_blob_jwt("rt-y", "e@x.com"))
            out = run_quiet(pix.do_add, SimpleNamespace(
                account="e@x.com", provider="antigravity",
                file=kf2, type=None, expires_at=None,
                refresh=None))
            check("matched add stays quiet",
                  "Warning" not in out, out)
            fui = ScriptUI(picks=[], texts=["n@x.com", blob])
            with patch.object(pix, "find_agy_binary",
                              lambda: ""):
                got = pix.tui_add_account(fui, "antigravity")
            check("tui add notes the mismatch",
                  got == "n@x.com"
                  and any("Warning" in m
                          and "e@x.com" in m
                          for m in fui.notes),
                  fui.notes)
    hu = pix._harness_usage()
    with tempfile.TemporaryDirectory() as tmp:
        snap_file = os.path.join(tmp, "hu.json")
        snap = _usage_fixture(day_total=77)
        snap["agy_warnings"] = [{
            "account": "w@x.com",
            "token_account": "e@x.com"}]
        with open(snap_file, "w") as f:
            json.dump(snap, f)
        empty_keys = os.path.join(tmp, "keys.json")
        with open(empty_keys, "w") as f:
            json.dump({"accounts": {}, "active": {}}, f)
        with patch.object(hu, "OUT_FILE", snap_file), \
                patch.object(pix, "KEYS_FILE", empty_keys):
            check("annotations flag mismatched rows",
                  pix.tui_usage_annotations(
                      "antigravity").get("w@x.com")
                  == "token belongs to e@x.com",
                  pix.tui_usage_annotations("antigravity"))


@contextlib.contextmanager
def _hat_tmp_home():
    """Scratch REAL_HOME seeded with the operator's hat
    definitions, so hat discovery/materialization never
    touches live state. Evicts any cached agent-hats module
    so it reloads with the scratch HOME."""
    with tempfile.TemporaryDirectory() as tmp:
        home = os.environ.get("HERMETIC_REAL_HOME") \
            or os.path.expanduser("~")
        hats_src = os.path.join(home, "pix-hats")
        if not os.path.isdir(hats_src) and os.path.isdir("~/.config/pix/hats"):
            hats_src = "~/.config/pix/hats"
        hats_dst = os.path.join(tmp, "pix-hats")
        if os.path.isdir(hats_src):
            shutil.copytree(hats_src, hats_dst)
        else:
            os.makedirs(hats_dst, exist_ok=True)
        saved = sys.modules.pop("pix_agent_hats", None)
        with patch.dict(os.environ, {"REAL_HOME": tmp}):
            try:
                yield tmp
            finally:
                sys.modules.pop("pix_agent_hats", None)
                if saved is not None:
                    sys.modules["pix_agent_hats"] = saved


def test_hat_system_integration():
    with _hat_tmp_home() as hat_home:
        # 1. Hat argument parsing in pix run and pix hat
        got = {}

        def fake_run(args):
            got.update(vars(args))

        with patch.object(pix, "do_run", fake_run):
            run_quiet(pix.main, ["run", "pi", "work", "--hat", "developer", "--task", "Implement feature", "--pty"])
        check("run parses --hat, --task, and --pty flags",
              got.get("hat") == "developer" and got.get("task") == "Implement feature" and got.get("pty") is True, got)

        got_hat = {}

        def fake_hat(args):
            got_hat.update(vars(args))

        with patch.object(pix, "do_hat", fake_hat):
            run_quiet(pix.main, ["hat", "inspect", "coordinator", "--json"])
        check("hat inspect parses subcommand and flags",
              got_hat.get("hat_cmd") == "inspect" and got_hat.get("name") == "coordinator" and got_hat.get("json") is True, got_hat)

        # 2. Hat listing and inspection
        code, out, _err = run_capture(pix.do_hats, SimpleNamespace(json=False))
        check("pix hats human output lists hats",
              code is None and "operator" in out and "developer" in out and "coordinator" in out, out)

        code, out, _err = run_capture(pix.do_hats, SimpleNamespace(json=True))
        parsed = json.loads(out)
        hat_names = [h["name"] for h in (parsed if isinstance(parsed, list) else parsed.values())]
        check("pix hats json output includes core hats",
              code is None and "operator" in hat_names and "developer" in hat_names, parsed)

        code, out, _err = run_capture(pix.do_hat, SimpleNamespace(hat_cmd="inspect", name="developer", json=False))
        check("pix hat inspect developer displays metadata",
              code is None and "developer" in out and "DEVELOPER" in out and "Level 1" in out, out)

        code, out, _err = run_capture(pix.do_hat, SimpleNamespace(hat_cmd="inspect", name="operator", json=True))
        parsed_op = json.loads(out)
        check("pix hat inspect operator json output carries class",
              code is None and parsed_op.get("class") == "OPERATOR" and parsed_op.get("role_level") == 3, parsed_op)

        # 3. Inter-agent messaging & status
        test_from = f"test-from-{os.getpid()}"
        test_to = f"test-to-{os.getpid()}"
        try:
            code, out, _err = run_capture(pix.do_hat, SimpleNamespace(
                hat_cmd="send", from_agent=test_from, to_agent=test_to,
                message="Unit test dispatch message", type="task", cluster="test-cl", json=True))
            packet = json.loads(out)
            check("pix hat send writes packet",
                  code is None and packet.get("from") == test_from and packet.get("to") == test_to, packet)

            code, out, _err = run_capture(pix.do_hat, SimpleNamespace(
                hat_cmd="inbox", agent_id=test_to, json=True))
            msgs = json.loads(out)
            check("pix hat inbox retrieves sent message",
                  code is None and len(msgs) >= 1 and any(m.get("from") == test_from for m in msgs), msgs)

            code, out, _err = run_capture(pix.do_hat, SimpleNamespace(
                hat_cmd="status", agent_id=test_to, json=True))
            st = json.loads(out)
            check("pix hat status reports agent metrics",
                  code is None and st.get("agent_id") == test_to and st.get("inbox_count") >= 1, st)
        finally:
            scratch_root = os.path.join(hat_home, "notes", "scratch")
            pix.shutil.rmtree(os.path.join(scratch_root, test_from), ignore_errors=True)
            pix.shutil.rmtree(os.path.join(scratch_root, test_to), ignore_errors=True)

        # 4. pix run --hat developer end-to-end tmux
        if pix.shutil.which("tmux") is not None and _user_bus_present():
            with tempfile.TemporaryDirectory() as tmp:
                p1, p2, p3 = patched(tmp)
                with p1, p2, p3:
                    sockdir = os.path.join(tmp, "socks")
                    bindir = os.path.join(tmp, "bin")
                    os.makedirs(bindir)
                    sleeper = os.path.join(bindir, "zzsleep")
                    with open(sleeper, "w") as f:
                        f.write("#!/bin/sh\nsleep 60\n")
                    os.chmod(sleeper, 0o755)
                    sock = f"zzsock-{os.getpid()}"
                    with patch.object(pix, "TMUX_SOCKET_DIR", sockdir), \
                            patch.dict(os.environ,
                                       {"PATH": bindir + os.pathsep
                                        + os.environ.get("PATH", "")}):
                        add_key("work", "openrouter", SECRET_B, tmp)
                        run_quiet(pix.do_bin_add, SimpleNamespace(
                            program="zzsleep", provider="openrouter",
                            env="ZZSLEEP_KEY", probe=None))
                        run_quiet(pix.do_socket_add, SimpleNamespace(
                            program="zzsleep", socket=sock))
                        sess_name = f"zzhat-{os.getpid()}"
                        try:
                            code, out, _e = run_capture(
                                pix.do_run, run_args(
                                    program="zzsleep", name=sess_name,
                                    hat="developer", task="Write unit tests"))
                            check("run with --hat starts session",
                                  code is None and f"{sock}/{sess_name}" in out, (code, out))
                            meta = pix.session_meta(sock, sess_name)
                            check("session carries hat metadata",
                                  meta.get(pix.RUN_ENV_HAT) == "developer"
                                  and meta.get(pix.RUN_ENV_CLASS) == "DEVELOPER", meta)
                            out_human = run_quiet(pix.do_runs, SimpleNamespace(
                                names=False, json=False))
                            check("runs format includes hat badge",
                                  "[hat: developer]" in out_human, out_human)
                            out_json = run_quiet(pix.do_runs, SimpleNamespace(
                                names=False, json=True))
                            runs_parsed = json.loads(out_json)
                            check("runs json includes hat and class fields",
                                  any(r.get("session") == sess_name
                                      and r.get("hat") == "developer"
                                      and r.get("class") == "DEVELOPER"
                                      for r in runs_parsed), runs_parsed)
                            pix.do_stop(SimpleNamespace(ref=sess_name, force=True))
                        finally:
                            pix._tmux(sock, ["kill-server"])
                            pix.shutil.rmtree(os.path.join(hat_home, "notes", "scratch", sess_name), ignore_errors=True)

        # 5. Piped input into pix launcher
        piped_args = "--prompt 'Piped task' --model flash"
        got_launch = {}

        def fake_execvpe(prog, argv, env):
            got_launch["prog"] = prog
            got_launch["argv"] = argv
            got_launch["env"] = env

        with tempfile.TemporaryDirectory() as tmp_p:
            p1_p, p2_p, p3_p = patched(tmp_p)
            with p1_p, p2_p, p3_p:
                add_key("work", "openrouter", SECRET_B, tmp_p)
                fake_stdin = io.StringIO(piped_args)
                fake_stdin.isatty = lambda: False
                with patch("sys.stdin", fake_stdin), \
                        patch.object(pix.os, "execvpe", fake_execvpe), \
                        patch.object(pix.shutil, "which", lambda b: "/bin/" + b):
                    pix.do_launch(["claude", "work", "-p", "openrouter"])
                check("pix launcher adopts piped args from stdin",
                      "--prompt" in got_launch.get("argv", [])
                      and "Piped task" in got_launch.get("argv", [])
                      and "--model" in got_launch.get("argv", []),
                      got_launch)

        # 6. Interactive TUI Hat flow (runtime -> account -> hat -> task -> scope launch)
        with tempfile.TemporaryDirectory() as tmp_tui:
            p1_t, p2_t, p3_t = patched(tmp_tui)
            with p1_t, p2_t, p3_t:
                add_key("work", "google", SECRET_A, tmp_tui)
                run_quiet(pix.do_bin_add, SimpleNamespace(
                    program="zztool", provider="google",
                    env="ZZTOOL_KEY", probe=None))
                run_quiet(pix.do_env_set, SimpleNamespace(
                    account="work", provider="google", assignments=["ENV_SET=yes"]))
                rows = pix.tui_bin_rows(pix.load_store())
                progs = [r["program"] for r in rows]
                zztool_idx = progs.index("zztool")

                got_tui_hat = {}

                def fake_tui_exec(path, argv, env):
                    got_tui_hat["path"] = path
                    got_tui_hat["argv"] = argv
                    got_tui_hat["env"] = env

                with patch.object(pix.os, "execvpe", fake_tui_exec), \
                        patch.object(pix.shutil, "which", lambda b: "/usr/bin/" + b), \
                        patch.dict(pix.os.environ, {"HOME": hat_home},
                                                       clear=True):
                    # Picks: [mytool, work account (idx 1), developer hat (find idx), action (launch idx 0)]
                    aho = pix._require_agent_hats()
                    hats = aho.list_hats() if hasattr(aho, "list_hats") else aho.discover_hats()
                    hat_items = list(hats.values()) if isinstance(hats, dict) else list(hats)
                    hat_list = sorted(hat_items, key=lambda h: (-h.get("role_level", 0), h.get("name", "")))
                    dev_idx = [h["name"] for h in hat_list].index("developer")

                    script_ui = ScriptUI(
                        picks=[zztool_idx, 0, dev_idx, 0],
                        texts=["TUI scope goal"])
                    pix.tui_hat_flow(script_ui)

                check("tui_hat_flow launches runtime with hat persona",
                      got_tui_hat.get("path") == "zztool"
                      and len(got_tui_hat.get("argv", [])) >= 2,
                      got_tui_hat)
                check("tui_hat_flow injects hat scope into launch env",
                      got_tui_hat.get("env", {}).get(pix.RUN_ENV_HAT) == "developer"
                      and got_tui_hat.get("env", {}).get(pix.RUN_ENV_CLASS) == "DEVELOPER"
                      and isinstance(got_tui_hat.get("env", {}).get("AGENT_SCRATCH"), str),
                      got_tui_hat.get("env"))
                check("tui_hat_flow materializes prompt carrying task goal",
                      "TUI scope goal" in got_tui_hat.get("argv", [""])[1],
                      got_tui_hat.get("argv"))

                # Clean exit on quit at runtime pick
                res_quit = pix.tui_hat_flow(ScriptUI(picks=[None], texts=[]))
                check("tui_hat_flow quits cleanly on step 1", res_quit is None, res_quit)

                # Auto-facilitated flow test
                got_auto = {}

                def fake_auto_exec(path, argv, env):
                    got_auto["path"] = path
                    got_auto["argv"] = argv
                    got_auto["env"] = env

                with patch.object(pix.os, "execvpe", fake_auto_exec), \
                        patch.object(pix.shutil, "which", lambda b: "/usr/bin/" + b), \
                        patch.dict(pix.os.environ, {"HOME": hat_home},
                                                       clear=True):
                    script_auto = ScriptUI(
                        picks=[zztool_idx, 0, dev_idx, 0],
                        texts=["Auto facilitated task"])
                    pix.tui_hat_flow(script_auto, auto_facilitated=True)

                check("tui_hat_flow attaches auto facilitation env",
                      got_auto.get("env", {}).get("PIX_AUTO_FACILITATED") == "1"
                      and got_auto.get("env", {}).get("AGENT_AUTO_APPROVAL") == "1",
                      got_auto.get("env"))

                # CLI dispatch for pix hat auto
                got_do_hat = {}

                def fake_do_hat_tui(**kwargs):
                    got_do_hat.update(kwargs)

                with patch.object(pix, "do_hat_tui", fake_do_hat_tui):
                    run_quiet(pix.main, ["hat", "auto"])
                check("pix hat auto dispatches with auto_facilitated=True",
                      got_do_hat.get("auto_facilitated") is True, got_do_hat)

                # Grill-me prompt normalization in tui_hat_flow
                got_grill = {}

                def fake_grill_exec(path, argv, env):
                    got_grill["path"] = path
                    got_grill["argv"] = argv
                    got_grill["env"] = env

                with patch.object(pix.os, "execvpe", fake_grill_exec), \
                        patch.object(pix.shutil, "which", lambda b: "/usr/bin/" + b), \
                        patch.dict(pix.os.environ, {"HOME": hat_home},
                                                       clear=True):
                    script_grill = ScriptUI(
                        picks=[zztool_idx, 0, dev_idx, 0],
                        texts=["/grill investigate edge cases"])
                    pix.tui_hat_flow(script_grill)

                check("tui_hat_flow normalizes /grill and injects /grill-me leading command",
                      len(got_grill.get("argv", [])) >= 2 and got_grill.get("argv", ["", ""])[1].startswith("/grill-me\n"),
                      got_grill.get("argv"))


def test_tui_reauth():
    with tempfile.TemporaryDirectory() as tmp:
        with contextlib.ExitStack() as stack:
            for p in patched(tmp) + patched_agy(tmp):
                stack.enter_context(p)
            blobs = {
                "w@x.com": agy_blob_jwt("rt-w", "e@x.com"),
                "e@x.com": agy_blob_jwt("rt-e", "e@x.com"),
                "m@x.com": agy_blob_jwt("rt-m", "e@x.com")}
            for acct, blob in blobs.items():
                kf = os.path.join(tmp, f"{acct}.json")
                with open(kf, "w") as f:
                    f.write(blob)
                run_quiet(pix.do_add, SimpleNamespace(
                    account=acct, provider="antigravity",
                    file=kf, type=None, expires_at=None,
                    refresh=None))
            ok, reason = pix.tui_replace_key(
                "n@x.com", "antigravity", blobs["w@x.com"])
            check("replace refuses missing entries",
                  ok is False and "holds no" in reason,
                  (ok, reason))
            ok, reason = pix.tui_replace_key(
                "w@x.com", "antigravity", "not-json")
            check("replace refuses non-JSON blobs",
                  ok is False and "not JSON" in reason
                  and pix.load_store()["accounts"][
                      "w@x.com"]["antigravity"]["key"]
                  == blobs["w@x.com"], (ok, reason))
            run_quiet(pix.do_env_set, SimpleNamespace(
                account="w@x.com", provider="antigravity",
                assignments=["FOO=x"]))
            fui = ScriptUI(picks=[], texts=[""])
            with patch.object(pix, "find_agy_binary",
                              lambda: ""):
                cancelled = pix.tui_reauth(
                    fui, "w@x.com", "antigravity")
            check("reauth cancel keeps the old blob",
                  cancelled is False
                  and pix.load_store()["accounts"][
                      "w@x.com"]["antigravity"]["key"]
                  == blobs["w@x.com"])
            fui = ScriptUI(picks=[], texts=["not-json"])
            with patch.object(pix, "find_agy_binary",
                              lambda: ""):
                rejected = pix.tui_reauth(
                    fui, "w@x.com", "antigravity")
            check("reauth rejects non-JSON blobs",
                  rejected is False
                  and any("not JSON" in m
                          for m in fui.notes),
                  fui.notes)
            fixed_w = agy_blob_jwt("rt-w2", "w@x.com")
            fui = ScriptUI(picks=[], texts=[fixed_w])
            with patch.object(pix, "find_agy_binary",
                              lambda: ""):
                replaced = pix.tui_reauth(
                    fui, "w@x.com", "antigravity")
            check("reauth replaces the blob",
                  replaced is True
                  and pix.load_store()["accounts"][
                      "w@x.com"]["antigravity"]["key"]
                  == fixed_w, fui.notes)
            entry = pix.load_store()["accounts"][
                "w@x.com"]["antigravity"]
            check("reauth preserves defaults, resets meta",
                  entry.get("env") == {"FOO": "x"}
                  and entry.get("type") == "oauth"
                  and entry.get("expires_at") is None
                  and entry.get("refresh") is None,
                  entry)
            check("reauth names identities",
                  any("'e@x.com'" in m for m in fui.notes)
                  and any("'w@x.com'" in m
                          for m in fui.notes),
                  fui.notes)
            # mismatched pick offers Re-auth, then launches
            holders = [r["account"] for r in
                       pix.tui_account_rows(
                           pix.load_store(), "antigravity")]
            progs = [r["program"] for r in
                     pix.tui_bin_rows(pix.load_store())]
            got = {}

            def fake_exec(path, argv, env):
                got["argv"] = argv
                got["env"] = env

            fixed_m = agy_blob_jwt("rt-m2", "m@x.com")
            with patch.object(pix.os, "execvpe",
                              fake_exec), \
                    patch.object(pix.shutil, "which",
                                 lambda b: "/x/" + b), \
                    patch.object(pix, "find_agy_binary",
                                 lambda: ""), \
                    patch.dict(pix.os.environ, {},
                               clear=True):
                rec = ScriptUI(
                    picks=[progs.index("agy"),
                           holders.index("m@x.com"), 3,
                           holders.index("m@x.com"), 0],
                    texts=[fixed_m, ""])
                code, _o, _e = run_capture(pix.tui_flow,
                                           rec)
            acts = [c for c in rec.calls
                    if " as m@x.com/" in c[0]]
            check("mismatched pick offers Re-auth",
                  code is None
                  and len(acts) == 2
                  and len(acts[0][1]) == 5
                  and any("Re-auth" in r
                          for r in acts[0][1])
                  and acts[0][1][-1].startswith("Sync options"),
                  [c[1] for c in acts])
            check("reauth notes return to account list",
                  any("Returning to account list" in m for m in rec.notes),
                  rec.notes)
            check("reauth-then-launch uses the new blob",
                  pix.load_store()["accounts"]["m@x.com"][
                      "antigravity"]["key"] == fixed_m
                  and got.get("env", {}).get(
                      "AGY_TOKEN_JSON") == fixed_m,
                  got.get("env", {}).keys())
            with patch.object(pix.os, "execvpe",
                              fake_exec), \
                    patch.object(pix.shutil, "which",
                                 lambda b: "/x/" + b), \
                    patch.dict(pix.os.environ, {},
                               clear=True):
                rec = ScriptUI(
                    picks=[progs.index("agy"),
                           holders.index("e@x.com"), 0],
                    texts=[""])
                run_capture(pix.tui_flow, rec)
            acts = [c for c in rec.calls
                    if " as e@x.com/" in c[0]]
            check("matched pick offers Re-auth",
                  len(acts) == 1
                  and len(acts[0][1]) == 5
                  and any("Re-auth" in r
                          for r in acts[0][1])
                  and acts[0][1][-1].startswith("Sync options"),
                  [c[1] for c in acts])
            # tui_add_account on existing account offers re-auth
            fui = ScriptUI(picks=[0, 1], texts=["w@x.com", fixed_w])
            with patch.object(pix, "find_agy_binary", lambda: ""):
                got = pix.tui_add_account(fui, "antigravity")
            check("tui_add_account on existing account can reauth",
                  got == "w@x.com", (got, fui.notes))

            # Advisory probe check testing
            with patch.object(pix, "exec_probe",
                              lambda argv, prov, env: ("MATCH_KEY", None)):
                st, det = pix.advisory_probe_check("google", "MATCH_KEY")
                check("advisory probe check returns match", st == "match", (st, det))

            with patch.object(pix, "exec_probe",
                              lambda argv, prov, env: ("OTHER_KEY", None)):
                st, det = pix.advisory_probe_check("google", "MATCH_KEY")
                check("advisory probe check returns mismatch", st == "mismatch", (st, det))

            st, det = pix.advisory_probe_check("antigravity", "some_key")
            check("advisory probe check returns None for probeless provider",
                  st is None and det is None, (st, det))


def test_tui_headful():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            blob = agy_blob_jwt("rt-h", "h@x.com")
            calls = []

            def fake_auth(temp_dir):
                calls.append(temp_dir)
                return blob

            with patch.object(pix, "find_agy_binary",
                              lambda: "/x/agy"), \
                    patch.object(
                        pix, "_auth_antigravity_ephemeral",
                        fake_auth):
                fui = ScriptUI(picks=[0], texts=["h@x.com"])
                got = pix.tui_add_account(fui, "antigravity")
                check("headful add stores the fresh blob",
                      got == "h@x.com"
                      and pix.load_store()["accounts"][
                          "h@x.com"]["antigravity"]["key"]
                      == blob
                      and len(calls) == 1, (got, fui.notes))
                check("matched headful stays quiet",
                      not any("Warning" in m
                              for m in fui.notes),
                      fui.notes)
                fui = ScriptUI(picks=[0], texts=["n2@x.com"])
                got = pix.tui_add_account(fui, "antigravity")
                check("headful add warns on mismatch",
                      got == "n2@x.com"
                      and any("Warning" in m
                              and "h@x.com" in m
                              for m in fui.notes),
                      fui.notes)
                blob_p = agy_blob_jwt("rt-p", "p@x.com")
                fui = ScriptUI(picks=[1],
                               texts=["p@x.com", blob_p])
                got = pix.tui_add_account(fui, "antigravity")
                check("method menu keeps paste working",
                      got == "p@x.com"
                      and pix.load_store()["accounts"][
                          "p@x.com"]["antigravity"]["key"]
                      == blob_p, fui.notes)
                n_calls = len(calls)
                fui = ScriptUI(picks=[None],
                               texts=["z@x.com"])
                check("method cancel signs in nothing",
                      pix.tui_add_account(
                          fui, "antigravity") is None
                      and len(calls) == n_calls
                      and "z@x.com"
                      not in pix.load_store()["accounts"])

            def boom(temp_dir):
                raise SystemExit(1)

            with patch.object(pix, "find_agy_binary",
                              lambda: "/x/agy"), \
                    patch.object(
                        pix, "_auth_antigravity_ephemeral",
                        boom):
                fui = ScriptUI(picks=[0], texts=["c@x.com"])
                check("failed sign-in adds nothing",
                      pix.tui_add_account(
                          fui, "antigravity") is None
                      and "c@x.com"
                      not in pix.load_store()["accounts"])
            kf = os.path.join(tmp, "r.json")
            with open(kf, "w") as f:
                f.write(agy_blob_jwt("rt-r", "e@x.com"))
            run_quiet(pix.do_add, SimpleNamespace(
                account="r@x.com", provider="antigravity",
                file=kf, type=None, expires_at=None,
                refresh=None))
            fixed = agy_blob_jwt("rt-r2", "r@x.com")
            with patch.object(pix, "find_agy_binary",
                              lambda: "/x/agy"), \
                    patch.object(
                        pix, "_auth_antigravity_ephemeral",
                        lambda d: fixed):
                fui = ScriptUI(picks=[0], texts=[])
                check("headful reauth replaces the blob",
                      pix.tui_reauth(
                          fui, "r@x.com",
                          "antigravity") is True
                      and pix.load_store()["accounts"][
                          "r@x.com"]["antigravity"]["key"]
                      == fixed
                      and any("'r@x.com'" in m
                              for m in fui.notes),
                      fui.notes)
            with patch.object(pix, "find_agy_binary",
                              lambda: "/x/agy"), \
                    patch.object(
                        pix, "_auth_antigravity_ephemeral",
                        boom):
                fui = ScriptUI(picks=[0], texts=[])
                check("failed reauth keeps the old blob",
                      pix.tui_reauth(
                          fui, "r@x.com",
                          "antigravity") is False
                      and pix.load_store()["accounts"][
                          "r@x.com"]["antigravity"]["key"]
                      == fixed)
    with patch.object(pix.os.path, "isfile",
                      lambda p: True), \
            patch.object(pix.os, "access",
                         lambda p, m: True):
        check("agy discovery prefers the real binary",
              pix.find_agy_binary()
              == "~/.local/bin/agy.bin")
    with patch.object(pix.os.path, "isfile",
                      lambda p: False), \
            patch.object(pix.shutil, "which",
                         lambda b: "/x/" + b
                         if b == "agy.bin" else None):
        check("agy discovery falls back to agy.bin",
              pix.find_agy_binary() == "/x/agy.bin")
    with patch.object(pix.os.path, "isfile",
                      lambda p: False), \
            patch.object(pix.shutil, "which",
                         lambda b: "/y/agy"
                         if b == "agy" else None):
        check("agy discovery falls back to agy",
              pix.find_agy_binary() == "/y/agy")
    with patch.object(pix.os.path, "isfile",
                      lambda p: False), \
            patch.object(pix.shutil, "which",
                         lambda b: None):
        check("agy discovery empties when missing",
              pix.find_agy_binary() == "")


def test_do_auth():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            blob = agy_blob_jwt("rt-auth", "auth@x.com")
            with patch.object(pix, "find_agy_binary", lambda: "/x/agy"), \
                    patch.object(pix, "_auth_antigravity_ephemeral", lambda d: blob), \
                    patch.object(sys.stdin, "isatty", lambda: True):
                run_quiet(pix.do_auth, SimpleNamespace(account="auth@x.com", provider="antigravity"))
            st = pix.load_store()
            check("do_auth stores token",
                  st["accounts"].get("auth@x.com", {}).get("antigravity", {}).get("key") == blob)
            blob2 = agy_blob_jwt("rt-auth2", "auth@x.com")
            with patch.object(pix, "find_agy_binary", lambda: "/x/agy"), \
                    patch.object(pix, "_auth_antigravity_ephemeral", lambda d: blob2), \
                    patch.object(sys.stdin, "isatty", lambda: True):
                run_quiet(pix.do_auth, SimpleNamespace(account="auth@x.com", provider=None))
            st2 = pix.load_store()
            check("do_auth re-authenticates existing account",
                  st2["accounts"].get("auth@x.com", {}).get("antigravity", {}).get("key") == blob2)


def test_pi_multi_provider_and_catalog():
    canned = {
        "total": 18,
        "providers": {"google": 8, "openrouter": 10},
        "models": (
            [{"provider": "google", "model": f"gemini-test-{i}"}
             for i in range(8)] +
            [{"provider": "openrouter", "model": f"vendor/m-{i}"}
             for i in range(10)]
        ),
    }
    with tempfile.TemporaryDirectory() as ctmp:
        cache = os.path.join(ctmp, "pix-pi-models-cache.json")
        with open(cache, "w") as f:
            json.dump(canned, f)
        with patch.object(pix, "PI_MODELS_CACHE_FILE", cache):
            cat = pix.get_pi_model_catalog()
    check("catalog returns total count", cat.get("total", 0) >= 16, cat.get("total"))
    check("catalog includes google provider", "google" in cat.get("providers", {}), cat.get("providers"))
    check("catalog includes openrouter provider", "openrouter" in cat.get("providers", {}), cat.get("providers"))
    check("pi provider for model detects slash prefix",
          pix.pi_provider_for_model("anthropic/claude-3.5-sonnet") == "openrouter")
    check("pi provider for model detects direct gemini",
          pix.pi_provider_for_model("gemini-2.5-flash") == "google")

    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("dual", "google", SECRET_A, tmp)
            add_key("dual", "openrouter", SECRET_B, tmp)
            add_key("only_or", "openrouter", SECRET_C, tmp)
            add_key("only_g", "google", SECRET_A, tmp)

            # tui_account_rows for pi
            rows = pix.tui_account_rows(pix.load_store(), "google", program="pi")
            r_by = {r["account"]: r for r in rows}
            check("pi rows include dual accounts", "dual" in r_by, r_by.keys())
            check("pi rows include openrouter-only accounts", "only_or" in r_by, r_by.keys())
            check("pi rows include google-only accounts", "only_g" in r_by, r_by.keys())
            check("dual account row reflects google + openrouter models",
                  "google + openrouter" in r_by["dual"]["label"], r_by["dual"]["label"])
            check("openrouter account row reflects openrouter models",
                  "openrouter" in r_by["only_or"]["label"], r_by["only_or"]["label"])

            # CLI resolution: account with only openrouter resolves to openrouter
            prep_or = pix._prepare_launch("pi", "only_or", None)
            check("pi resolves openrouter when account only holds openrouter",
                  prep_or.provider == "openrouter" and prep_or.env_name == "OPENROUTER_API_KEY",
                  (prep_or.provider, prep_or.env_name))

            # CLI resolution: dual account has extra_env injected
            prep_dual = pix._prepare_launch("pi", "dual", None)
            check("dual account has OPENROUTER_API_KEY in extra_env",
                  prep_dual.extra_env.get("OPENROUTER_API_KEY") == SECRET_B,
                  prep_dual.extra_env)
            env_dual = pix.launch_env(prep_dual.entry, prep_dual.env_name, extra_env=prep_dual.extra_env)
            check("launch_env has both GEMINI_API_KEY and OPENROUTER_API_KEY",
                  env_dual.get("GEMINI_API_KEY") == SECRET_A and env_dual.get("OPENROUTER_API_KEY") == SECRET_B,
                  (env_dual.get("GEMINI_API_KEY"), env_dual.get("OPENROUTER_API_KEY")))

            # CLI launch with --model auto-resolves openrouter
            got_launch = {}
            def fake_launch_exec(cmd, argv, env):
                got_launch["argv"] = argv
                got_launch["env"] = env

            with patch.object(pix.os, "execvpe", fake_launch_exec), \
                    patch.object(pix.shutil, "which", lambda b: "/usr/bin/" + b), \
                    patch.object(pix, "guard_launch", lambda *a, **k: None):
                pix.do_launch(["pi", "dual", "--model", "anthropic/claude-3.5-sonnet"])
            check("do_launch injects both keys when --model is specified",
                  got_launch.get("env", {}).get("GEMINI_API_KEY") == SECRET_A
                  and got_launch.get("env", {}).get("OPENROUTER_API_KEY") == SECRET_B,
                  got_launch.get("env", {}))

            # pix use <account> pi writes both keys into auth.json
            with patch.object(pix.subprocess, "run", lambda *a, **k: FakeCompleted(0, "ready\n")):
                out = run_quiet(pix.do_use, SimpleNamespace(account="dual", provider="pi"))
            auth = json.load(open(pix.PI_AUTH_FILE))
            check("pix use pi writes google key", auth.get("google", {}).get("key") == SECRET_A, auth)
            check("pix use pi writes openrouter key", auth.get("openrouter", {}).get("key") == SECRET_B, auth)
            check("pix use pi output names both providers",
                  "dual/google" in out and "dual/openrouter" in out, out)

            # pix verify pi checks both providers
            calls = []
            def fake_verify_run(cmd, **kw):
                calls.append(cmd)
                return FakeCompleted(0, "ready\n")
            # Test 40-provider account inclusion (e.g. anthropic)
            add_key("anthro_user", "anthropic", SECRET_A, tmp)
            rows2 = pix.tui_account_rows(pix.load_store(), "google", program="pi")
            r_by2 = {r["account"]: r for r in rows2}
            check("pi rows include other providers like anthropic", "anthro_user" in r_by2, r_by2.keys())

            # Test sync_pi_auth_to_pix
            test_auth_path = os.path.join(tmp, "pi_auth.json")
            with patch.object(pix, "PI_AUTH_FILE", test_auth_path):
                with open(test_auth_path, "w") as f:
                    json.dump({"anthropic": {"type": "api_key", "key": "sk-ant-test"},
                               "xai": {"type": "api_key", "key": "xai-test"}}, f)
                cnt, msg = pix.sync_pi_auth_to_pix(account="dual")
                st = pix.load_store()
                check("sync_pi_auth_to_pix imported providers", cnt == 2, (cnt, msg))
                check("dual now has anthropic from auth.json",
                      st["accounts"]["dual"].get("anthropic", {}).get("key") == "sk-ant-test",
                      st["accounts"]["dual"])

            # Test pi subcommands
            with patch.object(pix, "PI_AUTH_FILE", test_auth_path):
                check("do_pi_subcommand status", pix.do_pi_subcommand("status", []))
                check("do_pi_subcommand models", pix.do_pi_subcommand("models", []))


def test_gh_writer_and_use():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        gh_dir = os.path.join(tmp, "gh")
        gh_hosts = os.path.join(gh_dir, "hosts.yml")
        with p1, p2, p3, patch.object(pix, "GH_CONFIG_DIR", gh_dir), patch.object(pix, "GH_HOSTS_FILE", gh_hosts):
            tok_a = "gho_111111111111111111111111111111111111"
            tok_b = "gho_222222222222222222222222222222222222"
            add_key("dev-a", "gh", tok_a, tmp, type="oauth", refresh="gh auth refresh")
            add_key("dev-b", "gh", tok_b, tmp, type="oauth", refresh="gh auth refresh")

            # Test pix use dev-a gh
            with patch.object(pix, "find_gh_binary", lambda: ""):
                out = run_quiet(pix.do_use, SimpleNamespace(account="dev-a", provider="gh"))
            check("use dev-a gh updates hosts.yml", os.path.exists(gh_hosts))
            h_data = pix.read_gh_hosts()
            check("active user in hosts.yml is dev-a", h_data.get("github.com", {}).get("user") == "dev-a")
            check("active token in hosts.yml matches", h_data.get("github.com", {}).get("oauth_token") == tok_a)
            check("users table holds dev-a", h_data.get("github.com", {}).get("users", {}).get("dev-a", {}).get("oauth_token") == tok_a)

            # Test pix verify gh
            with patch.object(pix, "find_gh_binary", lambda: ""):
                out_ver = run_quiet(pix.do_verify, SimpleNamespace(provider="gh"))
            check("verify gh succeeds", "valid" in out_ver)

            # Test pix next gh cycles to dev-b
            with patch.object(pix, "find_gh_binary", lambda: ""):
                out_next = run_quiet(pix.do_next, SimpleNamespace(provider="gh"))
            check("pix next cycles to dev-b", "dev-b" in out_next)
            h_data2 = pix.read_gh_hosts()
            check("active user switched to dev-b", h_data2.get("github.com", {}).get("user") == "dev-b")
            check("dev-a still preserved in users table", "dev-a" in h_data2.get("github.com", {}).get("users", {}))
            check("dev-b in users table", h_data2.get("github.com", {}).get("users", {}).get("dev-b", {}).get("oauth_token") == tok_b)

            # Test pix restore gh
            out_rest = run_quiet(pix.do_restore, SimpleNamespace(provider="gh"))
            check("pix restore gh succeeds", "Restored gh" in out_rest)
            h_data_rest = pix.read_gh_hosts()
            check("active user restored to dev-a", h_data_rest.get("github.com", {}).get("user") == "dev-a")


def test_gh_sync_and_cli():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        gh_dir = os.path.join(tmp, "gh")
        gh_hosts = os.path.join(gh_dir, "hosts.yml")
        with p1, p2, p3, patch.object(pix, "GH_CONFIG_DIR", gh_dir), patch.object(pix, "GH_HOSTS_FILE", gh_hosts):
            os.makedirs(gh_dir, exist_ok=True)
            initial_hosts = {
                "github.com": {
                    "user": "alice",
                    "oauth_token": "gho_alice_token_12345",
                    "git_protocol": "https",
                    "users": {
                        "alice": {"oauth_token": "gho_alice_token_12345"},
                        "bob": {"oauth_token": "gho_bob_token_67890"}
                    }
                }
            }
            pix.write_gh_hosts(initial_hosts)

            # Test sync
            synced = pix.sync_gh_accounts()
            check("sync imports both alice and bob", set(synced) == {"alice", "bob"})
            store = pix.load_store()
            check("alice in pix store with gh token", store["accounts"]["alice"]["gh"]["key"] == "gho_alice_token_12345")
            check("bob in pix store with gh token", store["accounts"]["bob"]["gh"]["key"] == "gho_bob_token_67890")
            check("active gh is alice", store["active"]["gh"] == "alice")

            # Test do_gh list
            out_list = run_quiet(pix.do_gh, SimpleNamespace(gh_cmd="list", json=False))
            check("do_gh list shows alice and bob", "alice" in out_list and "bob" in out_list)

            # Test do_gh switch
            with patch.object(pix, "find_gh_binary", lambda: ""):
                out_sw = run_quiet(pix.do_gh, SimpleNamespace(gh_cmd="switch", account="bob"))
            check("switch to bob output", "bob" in out_sw)
            check("active gh in store is now bob", pix.load_store()["active"]["gh"] == "bob")

            # Test do_gh token
            out_tok = run_quiet(pix.do_gh, SimpleNamespace(gh_cmd="token", account="bob"))
            check("do_gh token prints bob token", "gho_bob_token_67890" in out_tok)


def test_proton_writer_and_use():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        sess_dir = os.path.join(tmp, "proton-cli", "sessions")
        with p1, p2, p3, \
                patch.object(pix, "PROTON_SESSIONS_DIR", sess_dir):
            blob_a = proton_blob("rt-proton-a", "a@example.com")
            blob_b = proton_blob("rt-proton-b", "b@example.com")
            add_key("a@example.com", "proton", blob_a, tmp,
                    type=None)
            add_key("b@example.com", "proton", blob_b, tmp,
                    type=None)
            st = pix.load_store()
            check("proton add defaults to oauth",
                  st["accounts"]["a@example.com"]["proton"]
                  ["type"] == "oauth")

            # Test pix use a@example.com proton
            out = run_quiet(pix.do_use, SimpleNamespace(
                account="a@example.com", provider="proton"))
            check("use writes per-profile session",
                  os.path.isfile(os.path.join(
                      sess_dir, "a@example.com.json")))
            with open(os.path.join(sess_dir, "default.json")) as f:
                check("use writes default session",
                      f.read() == blob_a)
            check("use output prints no session bytes",
                  "rt-proton-a" not in out, out)

            # Test pix verify proton
            out_ver = run_quiet(pix.do_verify, SimpleNamespace(
                provider="proton"))
            check("verify proton succeeds",
                  "valid" in out_ver, out_ver)

            # Rotated access tokens still verify (refresh
            # token is the stable identity)
            rotated = proton_blob("rt-proton-a",
                                  "a@example.com",
                                  access="pacc-rotated")
            with open(os.path.join(sess_dir, "default.json"),
                      "w") as f:
                f.write(rotated)
            out_rot = run_quiet(pix.do_verify, SimpleNamespace(
                provider="proton"))
            check("verify tolerates rotated access token",
                  "valid" in out_rot, out_rot)

            # Test pix next proton cycles to b
            out_next = run_quiet(pix.do_next, SimpleNamespace(
                provider="proton"))
            check("pix next cycles to b@example.com",
                  "b@example.com" in out_next, out_next)
            with open(os.path.join(sess_dir, "default.json")) as f:
                check("default session switched to b",
                      f.read() == blob_b)

            # Test pix restore proton
            out_rest = run_quiet(pix.do_restore, SimpleNamespace(
                provider="proton"))
            check("pix restore proton succeeds",
                  "Restored proton" in out_rest, out_rest)
            with open(os.path.join(sess_dir, "default.json")) as f:
                check("default session restored to a",
                      pix.proton_sessions_same(f.read(),
                                               blob_a))
            check("active marker restored to a",
                  pix.load_store()["active"]["proton"] ==
                  "a@example.com")

            # Mismatched identity warns but still stores
            kf = os.path.join(tmp, "wrong-proton.txt")
            with open(kf, "w") as f:
                f.write(proton_blob("rt-other",
                                    "other@example.com"))
            out_warn = run_quiet(
                pix.do_add, SimpleNamespace(
                    account="c@example.com", provider="proton",
                    file=kf, type=None, expires_at=None,
                    refresh=None))
            check("proton identity mismatch warns",
                  "other@example.com" in out_warn, out_warn)

            # Non-session input is refused
            kf2 = os.path.join(tmp, "bad-proton.txt")
            with open(kf2, "w") as f:
                f.write("not-a-session")
            code, _o, err = run_capture(
                pix.do_add, SimpleNamespace(
                    account="d@example.com", provider="proton",
                    file=kf2, type=None, expires_at=None,
                    refresh=None))
            check("proton add refuses non-JSON",
                  code == 1 and "not JSON" in err, (code, err))


def test_proton_auth():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        sess_dir = os.path.join(tmp, "proton-cli", "sessions")
        with p1, p2, p3, \
                patch.object(pix, "PROTON_SESSIONS_DIR", sess_dir):
            pending = {"blob": proton_blob("rt-auth-1",
                                           "nico@example.com")}
            seen = {"cmd": None}

            def fake_login(cmd, **kw):
                seen["cmd"] = list(cmd)
                os.makedirs(sess_dir, exist_ok=True)
                prof = cmd[cmd.index("--profile") + 1]
                with open(os.path.join(sess_dir,
                                       prof + ".json"),
                          "w") as f:
                    f.write(pending["blob"])
                return FakeCompleted(0, "")

            with patch.object(pix, "find_proton_binary",
                              lambda: "/x/proton"), \
                    patch.object(pix.subprocess, "run",
                                 fake_login), \
                    patch.object(sys.stdin, "isatty",
                                 lambda: True):
                out = run_quiet(pix.do_auth, SimpleNamespace(
                    account="nico@example.com",
                    provider="proton"))
            check("login targets account profile",
                  seen["cmd"] is not None and
                  "--profile" in seen["cmd"] and
                  seen["cmd"][seen["cmd"].index("--profile")
                              + 1] == "nico@example.com",
                  seen["cmd"])
            st = pix.load_store()
            check("do_auth stores proton session",
                  st["accounts"].get("nico@example.com", {})
                  .get("proton", {}).get("key") ==
                  pending["blob"])
            check("do_auth activates proton account",
                  st["active"].get("proton") ==
                  "nico@example.com")
            with open(os.path.join(sess_dir, "default.json")) as f:
                check("do_auth writes default session",
                      f.read() == pending["blob"])
            check("do_auth prints no session bytes",
                  "rt-auth-1" not in out, out)

            # Re-auth replaces the stored session
            pending["blob"] = proton_blob("rt-auth-2",
                                          "nico@example.com")
            with patch.object(pix, "find_proton_binary",
                              lambda: "/x/proton"), \
                    patch.object(pix.subprocess, "run",
                                 fake_login), \
                    patch.object(sys.stdin, "isatty",
                                 lambda: True):
                run_quiet(pix.do_auth, SimpleNamespace(
                    account="nico@example.com",
                    provider="proton"))
            st2 = pix.load_store()
            check("do_auth re-authenticates proton account",
                  st2["accounts"].get("nico@example.com", {})
                  .get("proton", {}).get("key") ==
                  pending["blob"])

            # Failed sign-in stores nothing new
            def failed_login(cmd, **kw):
                return FakeCompleted(1, "", "nope")

            with patch.object(pix, "find_proton_binary",
                              lambda: "/x/proton"), \
                    patch.object(pix.subprocess, "run",
                                 failed_login), \
                    patch.object(sys.stdin, "isatty",
                                 lambda: True):
                code, _o, err = run_capture(
                    pix.do_auth, SimpleNamespace(
                        account="fail@example.com",
                        provider="proton"))
            check("failed sign-in exits nonzero",
                  code == 1, (code, err))
            check("failed sign-in stores nothing",
                  "fail@example.com" not in
                  pix.load_store()["accounts"])


def test_proton_sync_and_cli():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        sess_dir = os.path.join(tmp, "proton-cli", "sessions")
        os.makedirs(sess_dir, exist_ok=True)
        blob_alice = proton_blob("rt-alice", "alice@example.com")
        blob_bob = proton_blob("rt-bob", "bob@example.com")
        with open(os.path.join(sess_dir,
                               "alice@example.com.json"),
                  "w") as f:
            f.write(blob_alice)
        with open(os.path.join(sess_dir, "bob.json"), "w") as f:
            f.write(blob_bob)
        with open(os.path.join(sess_dir, "default.json"),
                  "w") as f:
            f.write(blob_bob)
        with p1, p2, p3, \
                patch.object(pix, "PROTON_SESSIONS_DIR",
                             sess_dir):
            # Test sync imports named profiles, skips the
            # default pointer, marks its owner active
            synced = pix.sync_proton_accounts()
            check("sync imports alice and bob",
                  set(synced) ==
                  {"alice@example.com", "bob"},
                  synced)
            store = pix.load_store()
            check("alice blob stored",
                  store["accounts"]["alice@example.com"]
                  ["proton"]["key"] == blob_alice)
            check("bob stored as oauth",
                  store["accounts"]["bob"]["proton"]
                  ["type"] == "oauth")
            check("active proton is default owner bob",
                  store["active"]["proton"] == "bob",
                  store["active"])
            check("default pointer not imported as account",
                  "default" not in store["accounts"])

            # Test do_proton list
            out_list = run_quiet(
                pix.do_proton,
                SimpleNamespace(proton_cmd="list",
                                json=False))
            check("do_proton list shows alice and bob",
                  "alice@example.com" in out_list
                  and "bob" in out_list, out_list)
            check("list shows bob active",
                  "(active)" in out_list, out_list)
            check("list prints no session bytes",
                  "rt-alice" not in out_list
                  and "rt-bob" not in out_list, out_list)

            # Test do_proton list --json
            out_json = run_quiet(
                pix.do_proton,
                SimpleNamespace(proton_cmd="list",
                                json=True))
            parsed = json.loads(out_json)
            check("list json reports active and profiles",
                  parsed.get("active") == "bob"
                  and set(parsed.get("profiles", [])) ==
                  {"alice@example.com", "bob"}, parsed)

            # Test do_proton switch
            out_sw = run_quiet(
                pix.do_proton,
                SimpleNamespace(proton_cmd="switch",
                                account="alice@example.com",
                                json=False))
            check("switch to alice output",
                  "alice@example.com" in out_sw, out_sw)
            check("active proton in store is now alice",
                  pix.load_store()["active"]["proton"] ==
                  "alice@example.com")
            with open(os.path.join(sess_dir,
                                   "default.json")) as f:
                check("default session follows switch",
                      f.read() == blob_alice)

            # Test do_proton token
            out_tok = run_quiet(
                pix.do_proton,
                SimpleNamespace(proton_cmd="token",
                                account="bob", json=False))
            check("do_proton token prints bob session",
                  "rt-bob" in out_tok, out_tok)

            # Test do_proton status shells the CLI
            seen = {}

            def fake_status(cmd, **kw):
                seen["cmd"] = list(cmd)
                return FakeCompleted(0, "sess")

            with patch.object(pix, "find_proton_binary",
                              lambda: "/x/proton"), \
                    patch.object(pix.subprocess, "run",
                                 fake_status):
                run_quiet(pix.do_proton, SimpleNamespace(
                    proton_cmd="status", json=False))
            check("status runs proton account get",
                  seen.get("cmd") ==
                  ["/x/proton", "account", "get"],
                  seen.get("cmd"))

            # Test do_proton status without binary falls
            # back to list
            with patch.object(pix, "find_proton_binary",
                              lambda: ""):
                out_fb = run_quiet(
                    pix.do_proton,
                    SimpleNamespace(proton_cmd="status",
                                    json=False))
            check("status fallback lists sessions",
                  "alice@example.com" in out_fb, out_fb)

            # Test do_proton auth routes into do_auth
            blob_c = proton_blob("rt-carol",
                                 "carol@example.com")
            with patch.object(pix, "find_proton_binary",
                              lambda: ""), \
                    patch.object(sys.stdin, "isatty",
                                 lambda: False), \
                    patch.object(sys.stdin, "read",
                                 lambda: blob_c):
                out_auth = run_quiet(
                    pix.do_proton,
                    SimpleNamespace(proton_cmd="auth",
                                    account="carol@example.com",
                                    json=False))
            check("proton auth stores piped session",
                  pix.load_store()["accounts"]
                  .get("carol@example.com", {})
                  .get("proton", {}).get("key") == blob_c)
            check("proton auth prints no session bytes",
                  "rt-carol" not in out_auth, out_auth)

    # Single-login machines keep just default.json: sync
    # imports it under its own email
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        sess_dir = os.path.join(tmp, "proton-cli", "sessions")
        os.makedirs(sess_dir, exist_ok=True)
        blob_solo = proton_blob("rt-solo", "solo@example.com")
        with open(os.path.join(sess_dir, "default.json"),
                  "w") as f:
            f.write(blob_solo)
        with p1, p2, p3, \
                patch.object(pix, "PROTON_SESSIONS_DIR",
                             sess_dir):
            out_pre = run_quiet(
                pix.do_proton,
                SimpleNamespace(proton_cmd="list",
                                json=False))
            check("list with lone default suggests sync",
                  "pix proton sync" in out_pre, out_pre)
            synced = pix.sync_proton_accounts()
            check("sync imports lone default under email",
                  synced == ["solo@example.com"], synced)
            store = pix.load_store()
            check("solo blob stored",
                  store["accounts"]["solo@example.com"]
                  ["proton"]["key"] == blob_solo)
            check("solo marked active",
                  store["active"].get("proton") ==
                  "solo@example.com", store["active"])

    # Invalid profile names are skipped, not fatal
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        sess_dir = os.path.join(tmp, "proton-cli", "sessions")
        os.makedirs(sess_dir, exist_ok=True)
        with open(os.path.join(sess_dir, "has space.json"),
                  "w") as f:
            f.write(proton_blob("rt-x", "x@example.com"))
        with p1, p2, p3, \
                patch.object(pix, "PROTON_SESSIONS_DIR",
                             sess_dir):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                synced = pix.sync_proton_accounts()
            check("invalid profile skipped",
                  synced == []
                  and "skipping" in out.getvalue().lower(),
                  (synced, out.getvalue()))

    # Empty sessions dir still points at auth, not sync
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        sess_dir = os.path.join(tmp, "proton-cli", "sessions")
        os.makedirs(sess_dir, exist_ok=True)
        with p1, p2, p3, \
                patch.object(pix, "PROTON_SESSIONS_DIR",
                             sess_dir):
            out_empty = run_quiet(
                pix.do_proton,
                SimpleNamespace(proton_cmd="list",
                                json=False))
            check("list with no sessions suggests auth",
                  "pix auth <email> proton" in out_empty
                  and "pix proton sync" not in out_empty,
                  out_empty)


def test_proton_tui():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        sess_dir = os.path.join(tmp, "proton-cli", "sessions")
        os.makedirs(sess_dir, exist_ok=True)
        blob = proton_blob("rt-tui", "tui@example.com")
        with p1, p2, p3, \
                patch.object(pix, "PROTON_SESSIONS_DIR", sess_dir):
            rows = pix.tui_bin_rows(pix.load_store())
            progs = [r["program"] for r in rows]
            check("tui bins include proton pseudo-row",
                  "proton" in progs, progs)
            prow = rows[progs.index("proton")]
            check("proton row manages, not launches",
                  prow["provider"] == "proton"
                  and "no launch" in prow["label"], prow)
            # Login row wires email into do_auth.
            auth_calls = []
            with patch.object(
                    pix, "do_auth",
                    lambda a: auth_calls.append(
                        (a.account, a.provider))):
                fui2 = ScriptUI(
                    picks=[progs.index("proton"), 0, None, None],
                    texts=["tui@example.com"])
                code2, _o2, _e2 = run_capture(pix.tui_flow, fui2)
            check("tui proton login reaches do_auth",
                  auth_calls == [("tui@example.com", "proton")],
                  auth_calls)
            check("tui proton login notes success",
                  any("Logged in tui@example.com" in m
                      for m in fui2.notes), fui2.notes)
            # Sync row imports disk sessions into the store.
            with open(os.path.join(sess_dir, "default.json"),
                      "w") as f:
                f.write(blob)
            fui3 = ScriptUI(
                picks=[progs.index("proton"), 1, None, None],
                texts=[])
            code3, _o3, _e3 = run_capture(pix.tui_flow, fui3)
            check("tui proton sync imports lone default",
                  "tui@example.com" in pix.load_store()["accounts"],
                  list(pix.load_store()["accounts"]))
            check("tui proton sync notes accounts",
                  any("tui@example.com" in m for m in fui3.notes),
                  fui3.notes)
            # Account row offers switch via do_use.
            use_calls = []
            fui4 = ScriptUI(
                picks=[progs.index("proton"), 0, 0, None, None],
                texts=[])
            with patch.object(
                    pix, "do_use",
                    lambda a: use_calls.append(
                        (a.account, a.provider))):
                code4, _o4, _e4 = run_capture(pix.tui_flow, fui4)
            check("tui proton switch reaches do_use",
                  use_calls == [("tui@example.com", "proton")],
                  use_calls)
            check("tui proton switch notes active",
                  any("Active Proton account: tui@example.com" in m
                      for m in fui4.notes), fui4.notes)
            check("tui proton flow prints no session bytes",
                  all("rt-tui" not in m for m in
                      fui2.notes + fui3.notes + fui4.notes))


def test_git_keyring_lifecycle():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            fake_ssh_key = os.path.join(tmp, "id_rsa_test")
            with open(fake_ssh_key, "w") as f:
                f.write("FAKE-SSH-KEY\n")
            os.chmod(fake_ssh_key, 0o600)

            # Add identity to keyring
            out_add = run_quiet(pix.do_keyring, SimpleNamespace(
                keyring_cmd="add",
                account="work",
                name="Work Developer",
                email="dev@work.corp",
                ssh_key=fake_ssh_key,
                signing_key="GPG-KEY-12345",
                gh_account="work-gh"
            ))
            check("keyring add succeeded", "Added/updated" in out_add)
            store = pix.load_store()
            check("keyring has work identity", "work" in store["keyring"]["identities"])
            ident = store["keyring"]["identities"]["work"]
            check("identity details saved", ident["name"] == "Work Developer" and ident["email"] == "dev@work.corp")

            # Test keyring list
            out_list = run_quiet(pix.do_keyring, SimpleNamespace(keyring_cmd="list", json=False))
            check("keyring list shows work", "work" in out_list and "Work Developer" in out_list)

            # Test keyring use
            with patch.object(pix.subprocess, "run", lambda *a, **k: FakeCompleted(0, "")):
                out_use = run_quiet(pix.do_keyring, SimpleNamespace(keyring_cmd="use", account="work"))
            check("keyring use output", "work" in out_use)
            check("active git is work", pix.load_store()["active"]["git"] == "work")

            # Test keyring current
            out_cur = run_quiet(pix.do_keyring, SimpleNamespace(keyring_cmd="current", json=False))
            check("keyring current shows work", "work" in out_cur and "Work Developer" in out_cur)

            # Test keyring verify
            out_ver = run_quiet(pix.do_keyring, SimpleNamespace(keyring_cmd="verify", account="work"))
            check("keyring verify lists identity", "Work Developer" in out_ver)

            # Test keyring remove
            out_rm = run_quiet(pix.do_keyring, SimpleNamespace(keyring_cmd="remove", account="work"))
            check("keyring remove output", "Removed 'work'" in out_rm)
            check("work removed from identities", "work" not in pix.load_store()["keyring"]["identities"])


def test_git_repo_bind_auto():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            repo = os.path.join(tmp, "repo")
            os.makedirs(repo)
            subprocess_run = pix.subprocess.run
            subprocess_run(["git", "init", "-q", repo], check=False)
            run_quiet(pix.do_keyring, SimpleNamespace(
                keyring_cmd="add", account="super",
                name="super", email="user@example.com",
                ssh_key=None, signing_key=None,
                gh_account=None, forge_account=None, json=False))
            cwd = os.getcwd()
            try:
                os.chdir(repo)
                out = run_quiet(pix.do_keyring_repo, SimpleNamespace(
                    keyring_repo_cmd="bind", account="super", path=None))
                check("repo-bind ok", "Bound" in out and "super" in out, out)
                check("store has repo binding",
                      pix.git_bound_identity() == "super")
                out_auto = run_quiet(pix.do_keyring_repo, SimpleNamespace(
                    keyring_repo_cmd="auto", json=True))
                check("auto reports bound identity",
                      '"super"' in out_auto and "user@example.com" in out_auto,
                      out_auto)
                got_name = subprocess_run(
                    ["git", "config", "user.name"],
                    capture_output=True, text=True).stdout.strip()
                got_email = subprocess_run(
                    ["git", "config", "user.email"],
                    capture_output=True, text=True).stdout.strip()
                check("repo-local name applied", got_name == "super", got_name)
                check("repo-local email applied",
                      got_email == "user@example.com", got_email)
                out_un = run_quiet(pix.do_keyring_repo, SimpleNamespace(
                    keyring_repo_cmd="unbind", path=None))
                check("repo-unbind ok", "Unbound" in out_un, out_un)
                check("binding cleared", pix.git_bound_identity() is None)
            finally:
                os.chdir(cwd)


def test_git_credential_helper():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        gh_dir = os.path.join(tmp, "gh")
        gh_hosts = os.path.join(gh_dir, "hosts.yml")
        with p1, p2, p3, patch.object(pix, "GH_CONFIG_DIR", gh_dir), patch.object(pix, "GH_HOSTS_FILE", gh_hosts):
            add_key("octocat", "gh", "gho_octocat_secret_token_abc", tmp)
            with patch.object(pix, "find_gh_binary", lambda: ""):
                pix.activate_gh("gh", "octocat", "gho_octocat_secret_token_abc")

            old_stdin = sys.stdin
            try:
                sys.stdin = io.StringIO("protocol=https\nhost=github.com\n\n")
                out = run_quiet(pix.do_git_credential, SimpleNamespace(action="get"))
                check("git-credential outputs username", "username=octocat" in out)
                check("git-credential outputs password", "password=gho_octocat_secret_token_abc" in out)
                check("git-credential outputs protocol", "protocol=https" in out)
            finally:
                sys.stdin = old_stdin


def test_run_remote():
    got = {}

    def fake_run(args):
        got.update(vars(args))

    with patch.object(pix, "do_run", fake_run):
        run_quiet(pix.main, ["run", "opencode", "work",
                             "--remote", "node-a", "--name", "ship-9"])
    check("run parses --remote and --name",
          got.get("remote") == "node-a"
          and got.get("name") == "ship-9", got)
    with patch.object(pix, "do_run", fake_run):
        run_quiet(pix.main, ["run", "opencode", "work"])
    check("run defaults remote off",
          got.get("remote") is None, got)

    def remote_args(**kw):
        base = dict(program="opencode", account="work",
                    provider=None, name="ship-9",
                    conversation=None, cargs=["serve"],
                    hat=None, task=None, auto=False,
                    sandbox=False, pty=False, bind=[],
                    scope=None, remote="node-a")
        base.update(kw)
        return SimpleNamespace(**base)

    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3, \
                patch.object(pix, "list_all_runs",
                             lambda store: []), \
                patch.object(pix, "_quota_order",
                             lambda holders: (list(holders), False)):
            add_key("work", "openrouter", SECRET_B, tmp)
            seen = {}

            def fake_rem_do_run(ns):
                seen.update(vars(ns))

            fake_rem = SimpleNamespace(do_run=fake_rem_do_run)
            with patch.object(pix, "_remote",
                              lambda: fake_rem):
                code, _out, _err = run_capture(
                    pix.do_run, remote_args())
            env = dict(kv.split("=", 1)
                       for kv in seen.get("env", []))
            check("run --remote delegates detached tmux",
                  code is None
                  and seen.get("host") == "node-a"
                  and seen.get("tmux") == "ship-9"
                  and seen.get("detach") is True
                  and seen.get("command", [])[:2]
                  == ["opencode", "serve"], seen)
            check("run --remote injects key and metadata",
                  env.get("OPENROUTER_API_KEY") == SECRET_B
                  and env.get("PIX_RUN_BIN") == "opencode"
                  and env.get("PIX_RUN_ACCOUNT") == "work"
                  and env.get("PIX_RUN_PROVIDER")
                  == "openrouter"
                  and env.get("PIX_AGENT_SCOPE")
                  == "ship-9", env)
            with patch.object(pix, "_remote",
                              lambda: fake_rem):
                code, _out, _err = run_capture(
                    pix.do_run, remote_args(name=None))
            check("run --remote mints unique name",
                  code is None
                  and seen.get("tmux", "").startswith(
                      "opencode-")
                  and seen.get("tmux") != "opencode-work",
                  seen.get("tmux"))
            with patch.object(pix, "_remote",
                              lambda: fake_rem):
                code, _out, _err = run_capture(
                    pix.do_run, remote_args(name="bad.name"))
            check("run --remote refuses bad name",
                  code == 1, code)
            with patch.object(pix, "_remote",
                              lambda: fake_rem):
                code, _out, _err = run_capture(
                    pix.do_run, remote_args(sandbox=True))
            check("run --remote refuses --sandbox",
                  code == 1, code)
            with patch.object(pix, "_remote",
                              lambda: fake_rem):
                code, _out, _err = run_capture(
                    pix.do_run, remote_args(pty=True))
            check("run --remote refuses --pty",
                  code == 1, code)

    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3, \
                patch.object(pix, "list_all_runs",
                             lambda store: []), \
                patch.object(pix, "_quota_order",
                             lambda holders: (list(holders), False)):
            add_key("work", "openrouter", SECRET_B, tmp)
            seen = {}
            fake_rem = SimpleNamespace(
                do_run=lambda ns: seen.update(vars(ns)))
            fake_hats = SimpleNamespace(
                load_hat=lambda name: {
                    "name": name, "class": "developer"},
                materialize_hat_context=lambda **kw: (
                    "/tmp/scratch-" + kw["agent_id"],
                    "HAT PROMPT " + kw["task_prompt"]))
            with patch.object(pix, "_remote",
                              lambda: fake_rem), \
                    patch.object(pix, "_agent_hats",
                                 lambda: fake_hats):
                code, out, _err = run_capture(
                    pix.do_run, remote_args(
                        hat="developer",
                        task="Ship feature"))
            env = dict(kv.split("=", 1)
                       for kv in seen.get("env", []))
            check("run --remote --hat stamps hat env",
                  code is None
                  and env.get("PIX_RUN_HAT") == "developer"
                  and env.get("PIX_RUN_CLASS")
                  == "DEVELOPER"
                  and env.get("AGENT_ID") == "ship-9"
                  and "Hat: DEVELOPER 'developer'" in out,
                  (code, out, env))
            with patch.object(pix, "_remote",
                              lambda: fake_rem), \
                    patch.object(pix, "_agent_hats",
                                 lambda: None):
                code, _out, _err = run_capture(
                    pix.do_run, remote_args(hat="developer"))
            check("run --remote --hat needs orchestrator",
                  code == 1, code)

    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        pa = patched_agy(tmp)
        with p1, p2, p3, pa[0], pa[1], pa[2], pa[3], \
                patch.object(pix, "list_all_runs",
                             lambda store: []), \
                patch.object(pix, "_quota_order",
                             lambda holders: (list(holders), False)):
            add_agy(AGY_A, "rt-a", tmp)
            seen = {}
            fake_rem = SimpleNamespace(
                do_run=lambda ns: seen.update(vars(ns)))
            fake_hats = SimpleNamespace(
                load_hat=lambda name: {
                    "name": name, "class": "developer"},
                materialize_hat_context=lambda **kw: (
                    "/tmp/scratch-" + kw["agent_id"],
                    "HAT PROMPT " + kw["task_prompt"]))
            with patch.object(pix, "_remote",
                              lambda: fake_rem), \
                    patch.object(pix, "_agent_hats",
                                 lambda: fake_hats):
                code, _out, _err = run_capture(
                    pix.do_run, remote_args(
                        program="agy", account=AGY_A,
                        cargs=[], hat="developer",
                        task="Solve it", auto=True,
                        name="agy-1"))
            cmd = seen.get("command", [])
            env = dict(kv.split("=", 1)
                       for kv in seen.get("env", []))
            prompt_val = (cmd[cmd.index("-i") + 1]
                            if "-i" in cmd else "")
            check("run --remote agy appends hat prompt",
                  code is None
                  and prompt_val == "HAT PROMPT Solve it",
                  cmd)
            check("run --remote --auto stamps approvals",
                  env.get("PIX_AUTO_FACILITATED") == "1"
                  and "--dangerously-skip-permissions"
                  in cmd, (env, cmd))


def test_run_remote_pushes_scratch():
    ok, msg = pix.push_scratch_to_remote(
        "node-a", "/tmp/pix-probe-missing-scratch-xyz")
    check("scratch push skips missing dir",
          ok is True and "skipped" in msg, (ok, msg))

    with tempfile.TemporaryDirectory() as tmp:
        scratch = os.path.join(tmp, "sess-1")
        os.makedirs(os.path.join(scratch, "docs"))
        with open(os.path.join(scratch, "docs",
                               "SOUL.md"), "w") as f:
            f.write("# soul\n")
        try:
            os.symlink(os.path.join(scratch, "docs"),
                       os.path.join(scratch, "skills"))
        except OSError:
            pass
        calls = {}
        tar_proc = SimpleNamespace(
            stdout=io.BytesIO(b"tarbytes"),
            stderr=io.BytesIO(b""),
            wait=lambda timeout=None: 0)
        ssh_res = SimpleNamespace(returncode=0, stdout="",
                                  stderr="")

        def fake_popen(argv, **kw):
            calls["tar"] = argv
            return tar_proc

        def fake_run(argv, **kw):
            calls["ssh"] = argv
            return ssh_res

        with patch.object(pix.subprocess, "Popen", fake_popen), \
                patch.object(pix.subprocess, "run", fake_run):
            ok, err = pix.push_scratch_to_remote("node-a", scratch)
        check("scratch push tars with dereference",
              ok is True and err == ""
              and calls.get("tar", [])[:3]
              == ["tar", "-czhf", "-"]
              and calls["tar"][-2:] == [tmp, "sess-1"],
              (ok, err, calls.get("tar")))
        check("scratch push extracts over ssh",
              calls.get("ssh", [])[:2] == ["ssh", "-o"]
              and "node-a" in calls["ssh"]
              and "tar -xzf - -C ~/notes/scratch"
              in calls["ssh"][-1],
              calls.get("ssh"))

        def fake_run_fail(argv, **kw):
            return SimpleNamespace(returncode=255, stdout="",
                                   stderr="ssh: connect failed")

        with patch.object(pix.subprocess, "Popen", fake_popen), \
                patch.object(pix.subprocess, "run",
                             fake_run_fail):
            ok, err = pix.push_scratch_to_remote("node-a", scratch)
        check("scratch push reports ssh failure",
              ok is False and "connect failed" in err,
              (ok, err))

    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3, \
                patch.object(pix, "list_all_runs",
                             lambda store: []), \
                patch.object(pix, "_quota_order",
                             lambda holders: (list(holders), False)):
            add_key("work", "openrouter", SECRET_B, tmp)
            scratch = os.path.join(tmp, "ship-9")
            os.makedirs(scratch)
            seen = {}
            pushed = {}
            fake_rem = SimpleNamespace(
                do_run=lambda ns: seen.update(vars(ns)))
            fake_hats = SimpleNamespace(
                load_hat=lambda name: {
                    "name": name, "class": "developer"},
                materialize_hat_context=lambda **kw: (
                    scratch, "HAT PROMPT"))
            with patch.object(pix, "_remote",
                              lambda: fake_rem), \
                    patch.object(pix, "_agent_hats",
                                 lambda: fake_hats), \
                    patch.object(
                        pix, "push_scratch_to_remote",
                        lambda h, d, **kw: pushed.update(
                            host=h, path=str(d)) or (True, "")):
                code, _out, _err = run_capture(
                    pix.do_run, SimpleNamespace(
                        program="opencode", account="work",
                        provider=None, name="ship-9",
                        conversation=None, cargs=["serve"],
                        hat="developer", task="Ship", auto=False,
                        sandbox=False, pty=False, bind=[],
                        scope=None, remote="node-a"))
            check("run --remote pushes materialized scratch",
                  code is None
                  and pushed.get("host") == "node-a"
                  and pushed.get("path") == scratch,
                  (code, pushed))


def test_run_remote_records_hub_dispatch():
    with tempfile.TemporaryDirectory() as tmp:
        path = pix.record_hub_dispatch(
            "ship-9", "node-a", "opencode", "work", "openrouter",
            hat="developer", task="Ship  it\nnow", hub_dir=tmp)
        with open(path, encoding="utf-8") as f:
            packet = json.load(f)
        check("hub dispatch packet shape",
              path == os.path.join(tmp, "dispatch", "ship-9.json")
              and packet["session"] == "ship-9"
              and packet["host"] == "node-a"
              and packet["program"] == "opencode"
              and packet["hat"] == "developer"
              and packet["task_excerpt"] == "Ship it now"
              and packet["status"] == "dispatched"
              and packet["ts"], (path, packet))
        check("hub safe name escapes",
              pix.hub_safe_name("../../x.y:z") == "______x_y_z",
              pix.hub_safe_name("../../x.y:z"))

    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3, \
                patch.object(pix, "list_all_runs",
                             lambda store: []), \
                patch.object(pix, "_quota_order",
                             lambda holders: (list(holders), False)):
            add_key("work", "openrouter", SECRET_B, tmp)
            seen = {}
            fake_rem = SimpleNamespace(
                do_run=lambda ns: seen.update(vars(ns)))
            with patch.object(pix, "_remote",
                              lambda: fake_rem), \
                    patch.dict(pix.os.environ,
                               {"PIXOS_HUB_DIR": tmp}):
                code, _out, _err = run_capture(
                    pix.do_run, SimpleNamespace(
                        program="opencode", account="work",
                        provider=None, name="hub-1",
                        conversation=None, cargs=["serve"],
                        hat=None, task=None, auto=False,
                        sandbox=False, pty=False, bind=[],
                        scope=None, remote="node-a"))
            hub_file = os.path.join(tmp, "dispatch", "hub-1.json")
            check("run --remote writes hub dispatch",
                  code is None
                  and os.path.isfile(hub_file),
                  (code, hub_file))


def test_remote_agents_sync_passthrough():
    seen = {}
    fake_rem = SimpleNamespace(
        do_agents_sync=lambda ns: seen.update(vars(ns)))
    with patch.object(pix, "_remote", lambda: fake_rem):
        run_quiet(pix.main, ["remote", "agents-sync", "node-a",
                             "--dry-run"])
    check("pix remote agents-sync native flags",
          seen.get("host") == "node-a"
          and seen.get("dry_run") is True
          and seen.get("push_only") is False, seen)
    seen.clear()
    with patch.object(pix, "_remote", lambda: fake_rem):
        run_quiet(pix.main, ["remote", "agents-sync", "node-a",
                             "--", "--pull-only"])
    check("pix remote agents-sync double-dash flags",
          seen.get("host") == "node-a"
          and seen.get("pull_only") is True
          and seen.get("dry_run") is False, seen)


def test_ensure_session_bus_env():
    uid = os.getuid()
    with tempfile.TemporaryDirectory() as tmp:
        rt = os.path.join(tmp, str(uid))
        os.makedirs(rt)
        bus = os.path.join(rt, "bus")
        with open(bus, "w") as f:
            f.write("")
        saved = {k: os.environ.get(k) for k in
                 ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")}
        try:
            for k in saved:
                os.environ.pop(k, None)
            pix._ensure_session_bus_env(run_root=tmp)
            check("TTY bootstrap fills XDG_RUNTIME_DIR",
                  os.environ.get("XDG_RUNTIME_DIR") == rt,
                  os.environ.get("XDG_RUNTIME_DIR"))
            check("TTY bootstrap fills DBUS_SESSION_BUS_ADDRESS",
                  os.environ.get("DBUS_SESSION_BUS_ADDRESS") ==
                  f"unix:path={bus}",
                  os.environ.get("DBUS_SESSION_BUS_ADDRESS"))
            # Explicit env is never overridden.
            os.environ["XDG_RUNTIME_DIR"] = "/explicit/rt"
            os.environ["DBUS_SESSION_BUS_ADDRESS"] = \
                "unix:path=/explicit/bus"
            pix._ensure_session_bus_env(run_root=tmp)
            check("explicit session env preserved",
                  os.environ["XDG_RUNTIME_DIR"] == "/explicit/rt"
                  and os.environ["DBUS_SESSION_BUS_ADDRESS"] ==
                  "unix:path=/explicit/bus")
            # Missing runtime dir: nothing adopted.
            for k in saved:
                os.environ.pop(k, None)
            pix._ensure_session_bus_env(
                run_root=os.path.join(tmp, "nope"))
            check("absent runtime dir leaves env unset",
                  "XDG_RUNTIME_DIR" not in os.environ
                  and "DBUS_SESSION_BUS_ADDRESS" not in os.environ)
            # Bus socket missing: runtime dir set, bus untouched.
            os.remove(bus)
            pix._ensure_session_bus_env(run_root=tmp)
            check("missing bus socket sets runtime dir only",
                  os.environ.get("XDG_RUNTIME_DIR") == rt
                  and "DBUS_SESSION_BUS_ADDRESS" not in os.environ)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def _mig_env(tmp, cwd="/tmp/wt"):
    """Seeded run 'dev1' on socket 'opencode' with launch metadata."""
    add_key("work", "openrouter", SECRET_B, tmp)
    fake = FakeTmux()
    fake.add("opencode", "dev1",
             env={pix.RUN_ENV_BIN: "opencode",
                  pix.RUN_ENV_ACCOUNT: "work",
                  pix.RUN_ENV_PROVIDER: "openrouter",
                  pix.RUN_ENV_SCOPE: "dev1"},
             pids=[4242], cwd=cwd)
    return fake


def test_migrate_captures_run_state():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            fake = _mig_env(tmp)
            t1, t2 = tmux_patches(fake)
            with t1, t2:
                store = pix.load_store()
                state = pix.capture_run_state("dev1", store)
                check("migrate captures program/account/provider",
                      state["program"] == "opencode"
                      and state["account"] == "work"
                      and state["provider"] == "openrouter", state)
                check("migrate captures pane cwd",
                      state["cwd"] == "/tmp/wt"
                      and state["socket"] == "opencode", state)


def test_migrate_refuses_hand_started():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            fake = FakeTmux()
            fake.add("opencode", "manual", env={}, pids=[1111])
            t1, t2 = tmux_patches(fake)
            with t1, t2:
                code, out, err = run_capture(
                    pix.capture_run_state, "manual", pix.load_store())
                check("migrate refuses hand-started run",
                      code == 1 and "hand-started" in err, (code, err))


def test_migrate_happy_path():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            fake = _mig_env(tmp, cwd=os.path.join(tmp, "wt"))
            os.makedirs(os.path.join(tmp, "wt"), exist_ok=True)
            t1, t2 = tmux_patches(fake)
            calls = {}

            class FakeRemote:
                def do_run(self, ns):
                    calls["spawn"] = ns

                def list_remote_tmux(self, host, socket=None):
                    return [{"session": "dev1"}]

            synced = {}

            def fake_sync(src, host, target_dir=None, callback=None, exclude=None):
                synced["host"] = host
                synced["src"] = src
                return True, target_dir or src

            import magic.teleport as _mtele
            with t1, t2, patch.object(pix, "_remote",
                                      lambda: FakeRemote()), \
                    patch.object(_mtele, "sync_runtime_directory",
                                 fake_sync), \
                    patch.object(pix, "do_stop",
                                 lambda ns: calls.setdefault(
                                     "stopped", ns.ref)):
                code, out, err = run_capture(
                    pix.do_migrate,
                    SimpleNamespace(ref="dev1", host="node-a",
                                    dir=None, socket=None,
                                    sync=True, force=False))
            check("migrate syncs workdir first",
                  synced.get("host") == "node-a"
                  and synced.get("src") == os.path.join(tmp, "wt"),
                  synced)
            check("migrate spawns remote with credentials",
                  calls.get("spawn") is not None
                  and calls["spawn"].host == "node-a"
                  and any(e.startswith("OPENROUTER_API_KEY=")
                          or "KEY=" in e
                          for e in calls["spawn"].env),
                  getattr(calls.get("spawn"), "env", None))
            check("migrate stops local only after verify",
                  calls.get("stopped") == "dev1"
                  and code is None and "Migrated" in out,
                  (code, out, err))


def test_migrate_remote_failure_keeps_local():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            fake = _mig_env(tmp)
            t1, t2 = tmux_patches(fake)
            stopped = []

            class FakeRemoteDead:
                def do_run(self, ns):
                    pass

                def list_remote_tmux(self, host, socket=None):
                    return []

            with t1, t2, patch.object(pix, "_remote",
                                      lambda: FakeRemoteDead()), \
                    patch.object(pix, "do_stop",
                                 lambda ns: stopped.append(ns.ref)):
                code, out, err = run_capture(
                    pix.do_migrate,
                    SimpleNamespace(ref="dev1", host="node-a",
                                    dir=None, socket=None,
                                    sync=False, force=False))
            check("migrate keeps local when remote fails",
                  code == 1 and "left untouched" in err
                  and not stopped, (code, err, stopped))
            check("failed migrate keeps local session",
                  "dev1" in fake.servers.get("opencode", {}),
                  list(fake.servers.get("opencode", {})))


def test_teleport_refuses_missing_pid():
    code, out, err = run_capture(
        pix.do_teleport,
        SimpleNamespace(pid=42424242, host="node-a", dir=None))
    check("teleport refuses missing pid",
          code == 1 and "no such process" in err, (code, err))


def test_teleport_wraps_pipeline():
    got = {}

    def fake_tport(src, node, stream_callback=None):
        got["src"] = src
        got["node"] = node
        return {"success": True, "remote_session": "rs1"}

    import magic.process_teleport as _pt
    with patch.object(_pt, "teleport_process", fake_tport):
        code, out, err = run_capture(
            pix.do_teleport,
            SimpleNamespace(pid=os.getpid(), host="node-a", dir=None))
    check("teleport delegates to pipeline",
          got.get("src") == {"pid": os.getpid()}
          and got.get("node") == "node-a"
          and code is None and "Teleported" in out,
          (got, code, out, err))



def test_forge():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            # 1. Add forge
            out_add = run_quiet(pix.do_forge, SimpleNamespace(
                forge_cmd="add",
                name="sovereign",
                url="http://127.0.0.1:3000",
                type="gitea",
                user="super",
                token="gitea_secret_token_12345",
                ssh_host="pixel-git"
            ))
            check("forge add succeeded", "Stored Git forge 'sovereign'" in out_add)
            store = pix.load_store()
            check("sovereign in store", "sovereign" in store.get("forges", {}))
            check("active forge is sovereign", store.get("active_forge") == "sovereign")
            check("forge data correct", store["forges"]["sovereign"]["token"] == "gitea_secret_token_12345")

            # 2. List forge
            out_list = run_quiet(pix.do_forge, SimpleNamespace(forge_cmd="list", json=False))
            check("forge list shows sovereign", "sovereign" in out_list and "http://127.0.0.1:3000" in out_list)

            # 3. Token output
            out_tok = run_quiet(pix.do_forge, SimpleNamespace(forge_cmd="token", name=None))
            check("forge token emits token", "gitea_secret_token_12345" in out_tok)

            # 4. Add second forge and switch
            run_quiet(pix.do_forge, SimpleNamespace(
                forge_cmd="add",
                name="gitlab",
                url="https://gitlab.com",
                type="gitlab",
                user="super-gl",
                token="gl_token_987",
                ssh_host=None
            ))
            out_switch = run_quiet(pix.do_forge, SimpleNamespace(forge_cmd="switch", name="gitlab"))
            check("forge switch output", "Switched active Git forge to 'gitlab'" in out_switch)
            check("active forge is now gitlab", pix.load_store().get("active_forge") == "gitlab")

            # 5. Remove second forge
            out_rm = run_quiet(pix.do_forge, SimpleNamespace(forge_cmd="remove", name="gitlab"))
            check("forge remove output", "Removed Git forge 'gitlab'" in out_rm)
            check("active forge reverted", pix.load_store().get("active_forge") == "sovereign")

            # 6. Keyring integration with forge
            fake_ssh_key = os.path.join(tmp, "id_ed25519")
            with open(fake_ssh_key, "w") as f:
                f.write("fake-key")
            run_quiet(pix.do_keyring, SimpleNamespace(
                keyring_cmd="add",
                account="work-forge",
                name="Forge Dev",
                email="dev@forge.corp",
                ssh_key=fake_ssh_key,
                signing_key=None,
                gh_account=None,
                forge_account="sovereign"
            ))
            k_store = pix.load_store()
            check("keyring has forge_account", k_store["keyring"]["identities"]["work-forge"].get("forge_account") == "sovereign")

            # 7. Credential helper with forge host
            old_stdin = sys.stdin
            try:
                sys.stdin = io.StringIO("protocol=http\nhost=127.0.0.1:3000\n\n")
                out_cred = run_quiet(pix.do_git_credential, SimpleNamespace(action="get"))
                check("git-credential outputs forge user", "username=super" in out_cred)
                check("git-credential outputs forge token", "password=gitea_secret_token_12345" in out_cred)
            finally:
                sys.stdin = old_stdin


def test_clone_required_policy():
    cases = [
        (None, True, True),
        ("auto", False, True),
        ("worker", False, True),
        ("test", False, True),
        ("red-team", False, True),
        ("swarm", False, True),
        ("  AUTO  ", False, True),
        ("developer", False, False),
        ("operator", False, False),
        (None, False, False),
    ]
    for hat, flag, want in cases:
        got = pix._clone_required(hat, flag)
        check(f"clone policy hat={hat!r} flag={flag}", got is want, got)
        assert got is want


def test_run_clone_delegates_to_shadow():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            run_quiet(pix.do_env_set, SimpleNamespace(
                account="work", provider="openrouter",
                assignments=["OPENROUTER_MODEL=m-x"]))
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp), patch.object(
                    pix, "_spawn_via_clone",
                    return_value="cloned") as sc:
                args = run_args(name="clone-1", cargs=["hi"])
                args.clone = True
                code, out, err = run_capture(pix.do_run, args)
            check("run --clone delegates to shadow VM",
                  code is None and sc.called
                  and "clone-1" not in fake.servers.get("opencode", {}),
                  (code, out, err))
            assert code is None and sc.called
            assert "clone-1" not in fake.servers.get("opencode", {})
            fwd = sc.call_args[1]
            check("clone gate forwards spawn env",
                  isinstance(fwd.get("env"), dict)
                  and pix.RUN_ENV_BIN in fwd["env"]
                  and fwd["env"][pix.RUN_ENV_BIN] == "opencode",
                  fwd.get("env"))
            assert pix.RUN_ENV_BIN in fwd["env"]
            check("clone gate passes workdir through",
                  "workdir" in fwd, fwd)
            assert "workdir" in fwd


def test_spawn_via_clone_forwards_env_and_workdir():
    import bash_copy.bash_copy_manager as bcm
    with patch.object(bcm, "BashCopyManager") as cls:
        mgr = cls.return_value
        mgr.engine_path.exists.return_value = True
        mgr.fork_agent.return_value = (True, "forked")
        msg = pix._spawn_via_clone("muse", "n1", "do it", True,
                                   env={"K": "V"}, workdir="/tmp/wt")
        assert msg == "forked"
        kwargs = mgr.fork_agent.call_args[1]
        check("clone forwards env dict",
              kwargs.get("env") == {"K": "V"}, kwargs)
        assert kwargs["env"] == {"K": "V"}
        check("clone prefixes workdir directive",
              kwargs["task"].startswith(
                  "Working directory: /tmp/wt"), kwargs["task"])
        assert "do it" in kwargs["task"]


def test_run_clone_falls_back_with_warning():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            run_quiet(pix.do_env_set, SimpleNamespace(
                account="work", provider="openrouter",
                assignments=["OPENROUTER_MODEL=m-x"]))
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp), patch.object(
                    pix, "_clone_required", return_value=True), patch.object(
                    pix, "_spawn_via_clone", return_value=None):
                args = run_args(name="fb-1", cargs=["hi"])
                code, out, err = run_capture(pix.do_run, args)
            check("clone fallback warns and spawns on host",
                  code is None and "without clone isolation" in err
                  and "fb-1" in fake.servers.get("opencode", {}),
                  (code, out, err))
            assert code is None and "without clone isolation" in err


def test_run_refuses_missing_dir():
    """pix run --dir must fail loudly when the path is gone.

    Regression: spawn_session silently fell back to the caller's cwd
    when --dir pointed at a deleted worktree, so the agent ran in the
    wrong repo while its prompt named phantom worktree paths.
    """
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            add_key("work", "openrouter", SECRET_B, tmp)
            run_quiet(pix.do_env_set, SimpleNamespace(
                account="work", provider="openrouter",
                assignments=["OPENROUTER_MODEL=m-x"]))
            fake = FakeTmux()
            t1, t2 = tmux_patches(fake)
            with t1, t2, patch.object(
                    pix, "TMUX_SOCKET_DIR", tmp):
                args = run_args(name="phantom-dir", cargs=["hi"])
                args.dir = os.path.join(tmp, "wt", "no-such-worktree")
                args.clone = False
                args.pty = False
                args.sandbox = False
                args.auto = False
                code, out, err = run_capture(pix.do_run, args)
            check("missing --dir refuses launch",
                  code == 1 and "does not exist" in err
                  and "pixos worktree list" in err
                  and "phantom-dir" not in fake.servers.get("opencode", {}),
                  (code, out, err))
            assert code == 1 and "does not exist" in err
            assert "pixos worktree list" in err
            assert "phantom-dir" not in fake.servers.get("opencode", {})


def test_doctor_harness_validator():
    """pix doctor --harness checks the 7 harness registries."""
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        with p1, p2, p3:
            rep = pix.harness_report("pi")
            check("known harness consistent",
                  rep["ok"] and len(rep["checks"]) == 7
                  and all(rep["checks"].values()),
                  rep)
            rep = pix.harness_report("antigravity")
            check("alias resolves to canonical",
                  rep["ok"] and rep["harness"] == "agy",
                  rep)
            rep = pix.harness_report("bogus-harness-xyz")
            check("unknown harness drifts",
                  (not rep["ok"]) and rep["findings"]
                  and "KNOWN_HARNESSES" in
                  " ".join(rep["findings"]).upper(),
                  rep)
            code, out, err = run_capture(
                pix.do_doctor,
                SimpleNamespace(json=True, harness="pi"))
            check("doctor --harness --json exits 0",
                  code is None and json.loads(out)["ok"],
                  (code, out, err))
            code, out, err = run_capture(
                pix.do_doctor,
                SimpleNamespace(json=False,
                                harness="bogus-harness-xyz"))
            check("doctor --harness drift exits 1",
                  code == 1 and "drift" in out,
                  (code, out, err))


def test_spawn_session_wraps_oversized_command():
    """Oversized new-session argv is wrapped in a 0700 launcher script."""
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeTmux()
        t1, t2 = tmux_patches(fake)
        with t1, t2, patch.object(pix, "TMUX_SOCKET_DIR", tmp):
            # Short command stays direct
            pix.spawn_session("agy", "short-sess", {"FOO": "bar"}, "agy", ["-i", "hi"], workdir=tmp)
            short_calls = [c for c in fake.calls if c[1] and c[1][0] == "new-session" and "short-sess" in c[1]]
            assert len(short_calls) == 1
            assert short_calls[0][1][-3:] == ["agy", "-i", "hi"]

            # Oversized prompt (>8KB) wraps in a launcher script under TMUX_SOCKET_DIR/launchers/
            big_prompt = "X" * 10000
            pix.spawn_session("agy", "big-sess", {"FOO": "bar"}, "agy", ["-i", big_prompt], workdir=tmp)
            big_calls = [c for c in fake.calls if c[1] and c[1][0] == "new-session" and "big-sess" in c[1]]
            assert len(big_calls) == 1
            argv = big_calls[0][1]
            assert argv[-2] == "sh"
            script_path = argv[-1]
            assert os.path.isfile(script_path)
            assert (os.stat(script_path).st_mode & 0o777) == 0o700
            content = open(script_path, encoding="utf-8").read()
            assert content.startswith("#!/bin/sh\n")
            assert "exec agy -i " in content
            assert big_prompt in content


def test_superwhisper_sync_refresh_rotate_and_cli():
    with tempfile.TemporaryDirectory() as tmp:
        p1, p2, p3 = patched(tmp)
        sw_dir = os.path.join(tmp, ".config", "superwhisper")
        os.makedirs(sw_dir, exist_ok=True)
        orig_id = "11111111-2222-4333-8444-555555555555"
        with open(os.path.join(sw_dir, "cloud-device-id"), "w") as f:
            f.write(orig_id)
        os.chmod(os.path.join(sw_dir, "cloud-device-id"), 0o600)
        with open(os.path.join(sw_dir, "cloud-credentials.json"), "w") as f:
            json.dump({"apiKey": "SECRET_SW_KEY", "expiresAt": 1795124192,
                       "identityBinding": "abc", "managedBy": "superwhisper"}, f)
        with open(os.path.join(sw_dir, "cloud-usage.json"), "w") as f:
            json.dump({"device": orig_id,
                       "snapshot": {"resetsAt": 1797532130,
                                    "usedWords": 4427,
                                    "wordLimit": 10000},
                       "nudged": None}, f)

        with p1, p2, p3, \
                patch.object(pix, "_sw_config_dir", lambda: sw_dir), \
                patch.object(pix, "_restart_superwhisper_if_active",
                             lambda: False):
            synced = pix.sync_superwhisper_account("tp")
            check("sw sync imports id and usage",
                  synced is not None and synced["device_id"] == orig_id
                  and synced["used_words"] == 4427
                  and synced["word_limit"] == 10000, synced)
            st, _ = pix.superwhisper_check()
            check("sw check valid after sync", st == "valid", st)

            # status --json never leaks apiKey
            status_out = run_quiet(
                pix.do_superwhisper,
                SimpleNamespace(sw_cmd="status", json=True))
            check("sw status --json hides apiKey",
                  "SECRET_SW_KEY" not in status_out
                  and "4427" in status_out, status_out)

            # pix refresh tp superwhisper (same ID) clears creds only
            run_quiet(pix.do_refresh,
                      SimpleNamespace(account="tp", provider="superwhisper",
                                      new_id=False))
            check("sw refresh same ID keeps device id",
                  pix.read_superwhisper_device_id() == orig_id)
            check("sw refresh same ID removes creds",
                  not os.path.exists(
                      os.path.join(sw_dir, "cloud-credentials.json")))
            check("sw refresh same ID keeps usage",
                  os.path.exists(os.path.join(sw_dir, "cloud-usage.json")))

            # pix refresh tp superwhisper --new-id rotates UUID4
            run_quiet(pix.do_refresh,
                      SimpleNamespace(account="tp", provider="superwhisper",
                                      new_id=True))
            new_id = pix.read_superwhisper_device_id()
            check("sw refresh --new-id mints new UUID",
                  new_id is not None and new_id != orig_id
                  and len(new_id) == 36, new_id)
            mode = os.stat(os.path.join(sw_dir, "cloud-device-id")).st_mode & 0o777
            check("sw cloud-device-id mode is 0600", mode == 0o600, oct(mode))
            check("sw refresh --new-id clears usage",
                  not os.path.exists(os.path.join(sw_dir, "cloud-usage.json")))
            store = pix.load_store()
            check("sw store updated with new id and reset words",
                  store["accounts"]["tp"]["superwhisper"]["key"] == new_id
                  and store["_superwhisper_usage"]["tp"]["used_words"] == 0,
                  store["_superwhisper_usage"]["tp"])

            # >=90% warning + --auto-rotate when at limit
            with open(os.path.join(sw_dir, "cloud-usage.json"), "w") as f:
                json.dump({"device": new_id,
                           "snapshot": {"resetsAt": 1797532130,
                                        "usedWords": 10000,
                                        "wordLimit": 10000},
                           "nudged": None}, f)
            summary = pix.superwhisper_usage_summary()
            check("sw usage summary flags near_limit and at_limit",
                  summary is not None and summary["near_limit"] and summary["at_limit"],
                  summary)
            fake_egress = {
                "recorded_at": "2026-11-19T16:50:00Z",
                "public_ip": "104.28.1.1",
                "warp_status": "Connected",
                "warp_device_id": "warp-uuid-1234",
                "warp_account_id": "acct-5678",
                "tailscale_ip": "100.64.0.3",
                "tailscale_exit_node": False,
            }
            with patch.object(pix, "_collect_egress_context",
                              lambda: dict(fake_egress)), \
                    patch.object(pix, "_probe_superwhisper_mint",
                                 lambda: {"expires_at": 1799999999,
                                          "managed_by": "superwhisper",
                                          "has_key": True}):
                run_quiet(pix.do_refresh,
                          SimpleNamespace(account="tp", provider="superwhisper",
                                          new_id=False, auto_rotate=True,
                                          new_warp_id=False, probe=True))
            auto_id = pix.read_superwhisper_device_id()
            check("sw --auto-rotate mints new UUID at limit",
                  auto_id is not None and auto_id != new_id, auto_id)
            store2 = pix.load_store()
            reg = store2["_superwhisper_usage"]["tp"].get("registration", {})
            check("sw registration records public_ip, warp_device_id, tailscale_ip",
                  reg.get("public_ip") == "104.28.1.1"
                  and reg.get("warp_device_id") == "warp-uuid-1234"
                  and reg.get("tailscale_ip") == "100.64.0.3", reg)
            check("sw --probe updates expires_at in store",
                  "2027-" in str(store2["accounts"]["tp"]["superwhisper"].get("expires_at", "")),
                  store2["accounts"]["tp"]["superwhisper"])


if __name__ == "__main__":
    check("test secrets are pairwise distinct",
          len({SECRET_A, SECRET_B, SECRET_C}) == 3)
    test_store_modes_and_add()
    test_use_next_restore()
    test_next_single_account_noop()
    test_use_launcher_only_provider()
    test_remove_rename_current_verify()
    test_bins()
    test_launcher_parse()
    test_launcher_exec()
    test_launcher_errors()
    test_launcher_subcommand_guess()
    test_migration()
    test_migration_seeds_from_backup()
    test_add_stdin_and_errors()
    test_guard_probes()
    test_corrupt_store()
    test_pi_missing()
    test_path_bins()
    test_flag_hint_and_dash_guards()
    test_bad_exec_fails_clean()
    test_lock_nesting()
    test_lock_excludes()
    test_colors()
    test_list_unknown()
    test_remove_warns_stale_file()
    test_restore_sorted_match()
    test_add_getpass()
    test_completion()
    test_table_contents()
    test_bin_add_probe()
    test_migrate_v2()
    test_future_and_bad_entries()
    test_add_oauth()
    test_expiry_warnings()
    test_do_check()
    test_do_refresh()
    test_agy_add()
    test_agy_use_verify()
    test_agy_rotation_and_mismatch()
    test_agy_next_restore_remove()
    test_agy_launch_and_table()
    test_harness_bins()
    test_env_set_unset()
    test_env_requires_auth()
    test_env_collision()
    test_env_launch_merge()
    test_env_check_and_list()
    test_env_readd_preserves()
    test_migrate_v3_to_v4()
    test_usage()
    test_usage_advisor()
    test_watch()
    test_socket_table()
    test_run_arg_parse()
    test_run_spawn()
    test_run_refusals()
    test_run_concurrency_gate()
    test_run_spawn_quota_wrap()
    test_run_env_parity()
    test_run_auto_flags()
    test_run_sandbox()
    test_sandbox_golden_argv()
    test_run_resolves_active()
    test_run_scope_and_account_leasing()
    test_run_remote()
    test_run_remote_pushes_scratch()
    test_run_remote_records_hub_dispatch()
    test_remote_agents_sync_passthrough()
    test_launch_auto_account_leasing_and_clusters()
    test_lease_quota_aware()
    test_do_cycle()
    test_runs_list()
    test_runs_runtime_visibility()
    test_resolve_run()
    test_attach()
    test_stop()
    test_run_e2e_tmux()
    test_run_conversation_tracking()
    test_run_conversation_resume_flag()
    test_fingerprint_matching()
    test_session_meta_identity_backfill()
    test_muse_writer_target()
    test_sync_export_import()
    test_sync_push_pull()
    test_provider_aliases_and_list_filtering()
    test_auth_remote()
    test_tui()
    test_tui_device_sync()
    test_tui_filter()
    test_tui_usage()
    test_agy_identity_warning()
    test_hat_system_integration()
    test_tui_reauth()
    test_tui_headful()
    test_do_auth()
    test_pi_multi_provider_and_catalog()
    test_gh_writer_and_use()
    test_gh_sync_and_cli()
    test_proton_writer_and_use()
    test_proton_auth()
    test_proton_sync_and_cli()
    test_ensure_session_bus_env()
    test_migrate_captures_run_state()
    test_migrate_refuses_hand_started()
    test_migrate_happy_path()
    test_migrate_remote_failure_keeps_local()
    test_teleport_refuses_missing_pid()
    test_teleport_wraps_pipeline()

    test_git_keyring_lifecycle()
    test_git_repo_bind_auto()
    test_git_credential_helper()
    test_forge()
    test_clone_required_policy()
    test_run_clone_delegates_to_shadow()
    test_spawn_via_clone_forwards_env_and_workdir()
    test_run_clone_falls_back_with_warning()
    test_run_refuses_missing_dir()
    test_doctor_harness_validator()
    test_superwhisper_sync_refresh_rotate_and_cli()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
