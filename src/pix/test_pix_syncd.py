#!/usr/bin/env python3
"""Focused tests for pix-syncd (rotation + health daemon).

Runs sync/health passes against a tmp pix store and asserts
store updates, notifications, status output, and the
no-key-bytes rule. Run directly: python3 test_pix_syncd.py
"""
import base64
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
loader = importlib.machinery.SourceFileLoader(
    "pix_syncd", os.path.join(HERE, "pix-syncd"))
spec = importlib.util.spec_from_loader("pix_syncd", loader)
syncd = importlib.util.module_from_spec(spec)
loader.exec_module(syncd)

FAILURES = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name
          + ("" if cond else f" :: {detail}"))
    if not cond:
        FAILURES.append(name)


def jwt(email):
    payload = base64.urlsafe_b64encode(
        json.dumps({"email": email}).encode()).rstrip(
            b"=").decode()
    return f"header.{payload}.sig"


def blob(refresh, access="acc-1", email=None):
    return json.dumps(
        {"token": {"access_token": access,
                   "token_type": "Bearer",
                   "refresh_token": refresh},
         "auth_method": "consumer",
         "id_token": jwt(email) if email else "fake"})


def make_env(tmp):
    pix = syncd.load_pix()
    cli = os.path.join(tmp, "cli")
    os.makedirs(cli, exist_ok=True)
    pix_dir = os.path.join(tmp, "pix")
    patches = (
        patch.object(pix, "PIX_DIR", pix_dir),
        patch.object(pix, "KEYS_FILE",
                     os.path.join(pix_dir, "keys.json")),
        patch.object(pix, "AGY_CLI_DIR", cli),
        patch.object(pix, "AGY_TOKEN_FILE",
                     os.path.join(cli, "antigravity-oauth-token")),
        patch.object(pix, "AGY_USAGE_CACHE",
                     os.path.join(tmp, "agy-usage-cache.json")),
        patch.object(pix, "AGY_POLL_ON_SWITCH", False),
        patch.object(syncd, "STATUS_FILE",
                     os.path.join(tmp, "status.json")),
        patch.object(syncd, "STATE_FILE",
                     os.path.join(tmp, "state.json")),
        patch.object(syncd, "AUDIT_LOG",
                     os.path.join(tmp, "syncd.log")),
    )
    return pix, patches, cli


def seed(pix, account, provider, secret, tmp, type="api_key",
         expires_at=None):
    kf = os.path.join(tmp, f"seed-{account}-{provider}.txt")
    with open(kf, "w") as f:
        f.write(secret)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        pix.do_add(SimpleNamespace(
            account=account, provider=provider, file=kf,
            type=type, expires_at=expires_at, refresh=None))


def stack_env(tmp):
    pix, patches, cli = make_env(tmp)
    stack = contextlib.ExitStack()
    for p in patches:
        stack.enter_context(p)
    return pix, stack, cli


def test_active_rotation():
    with tempfile.TemporaryDirectory() as tmp:
        pix, stack, cli = stack_env(tmp)
        with stack:
            seed(pix, "a@x.com", "antigravity",
                 blob("rt-a", "acc-1", "a@x.com"), tmp,
                 type=None)
            store = pix.load_store()
            store["active"]["antigravity"] = "a@x.com"
            pix.save_store(store)
            token = os.path.join(cli, "antigravity-oauth-token")
            with open(token, "w") as f:
                f.write(blob("rt-a", "acc-2", "a@x.com"))
            res = syncd.sync_pass(pix)
            store = pix.load_store()
            check("active rotation syncs fresher bytes",
                  res["rotations"] == [
                      {"account": "a@x.com",
                       "source": "active"}]
                  and store["accounts"]["a@x.com"][
                      "antigravity"]["key"]
                  == blob("rt-a", "acc-2", "a@x.com")
                  and open(os.path.join(
                      cli, "antigravity-oauth-token.a@x.com")
                  ).read() == blob("rt-a", "acc-2", "a@x.com"),
                  res)
            audit = open(os.path.join(tmp, "syncd.log")).read()
            check("rotation audited without bytes",
                  "rotation" in audit and "a@x.com" in audit
                  and "rt-a" not in audit
                  and "acc-2" not in audit, audit)


def test_marker_fix():
    with tempfile.TemporaryDirectory() as tmp:
        pix, stack, cli = stack_env(tmp)
        with stack:
            seed(pix, "a@x.com", "antigravity",
                 blob("rt-a", "acc-1", "a@x.com"), tmp,
                 type=None)
            seed(pix, "b@x.com", "antigravity",
                 blob("rt-b", "acc-1", "b@x.com"), tmp,
                 type=None)
            store = pix.load_store()
            store["active"]["antigravity"] = "a@x.com"
            pix.save_store(store)
            token = os.path.join(cli, "antigravity-oauth-token")
            with open(token, "w") as f:
                f.write(blob("rt-b", "acc-1", "b@x.com"))
            res = syncd.sync_pass(pix)
            store = pix.load_store()
            check("out-of-band switch reconciles marker",
                  res["marker_fix"] == {"account": "b@x.com",
                                        "previous": "a@x.com"}
                  and store["active"]["antigravity"]
                  == "b@x.com", res)


def test_unregistered_and_named():
    with tempfile.TemporaryDirectory() as tmp:
        pix, stack, cli = stack_env(tmp)
        with stack:
            seed(pix, "a@x.com", "antigravity",
                 blob("rt-a", "acc-1", "a@x.com"), tmp,
                 type=None)
            store = pix.load_store()
            store["active"]["antigravity"] = "a@x.com"
            pix.save_store(store)
            token = os.path.join(cli, "antigravity-oauth-token")
            with open(token, "w") as f:
                f.write(blob("rt-zzz", "acc-1", "z@x.com"))
            named_a = os.path.join(
                cli, "antigravity-oauth-token.a@x.com")
            with open(named_a, "w") as f:
                f.write(blob("rt-a", "acc-9", "a@x.com"))
            res = syncd.sync_pass(pix)
            store = pix.load_store()
            check("unknown active token flagged, store kept",
                  res["unregistered_active"] == "z@x.com"
                  and store["active"]["antigravity"]
                  == "a@x.com"
                  and store["accounts"]["a@x.com"][
                      "antigravity"]["key"]
                  == blob("rt-a", "acc-9", "a@x.com"), res)
            check("named wrapper sync-back stored",
                  {"account": "a@x.com", "source": "named"}
                  in res["rotations"], res)


def test_auto_add_and_mislabeled():
    with tempfile.TemporaryDirectory() as tmp:
        pix, stack, cli = stack_env(tmp)
        with stack:
            with open(os.path.join(
                    cli, "antigravity-oauth-token.c@x.com"),
                    "w") as f:
                f.write(blob("rt-c", "acc-1", "c@x.com"))
            with open(os.path.join(
                    cli, "antigravity-oauth-token.d@x.com"),
                    "w") as f:
                f.write(blob("rt-d", "acc-1", "evil@y.com"))
            with open(os.path.join(
                    cli, "antigravity-oauth-token.e@x.com"),
                    "w") as f:
                f.write("not-json")
            res = syncd.sync_pass(pix)
            store = pix.load_store()
            check("verified named blob auto-added as oauth",
                  res["auto_added"] == ["c@x.com"]
                  and store["accounts"]["c@x.com"][
                      "antigravity"]["type"] == "oauth"
                  and store["accounts"]["c@x.com"][
                      "antigravity"]["key"]
                  == blob("rt-c", "acc-1", "c@x.com"), res)
            check("mismatched and broken blobs skipped",
                  res["mislabeled"] == ["d@x.com"]
                  and "d@x.com" not in store["accounts"]
                  and "e@x.com" not in store["accounts"],
                  res)


def test_health_expiry_and_verify():
    import datetime
    today = datetime.date.today()
    past = (today - datetime.timedelta(days=1)).isoformat()
    near = (today + datetime.timedelta(days=2)).isoformat()
    far = (today + datetime.timedelta(days=60)).isoformat()
    with tempfile.TemporaryDirectory() as tmp:
        pix, stack, _cli = stack_env(tmp)
        with stack:
            seed(pix, "old", "anthropic", "SECRET-old", tmp,
                 type="oauth", expires_at=past)
            seed(pix, "soon", "xai", "SECRET-soon", tmp,
                 expires_at=near)
            seed(pix, "fine", "xai", "SECRET-fine", tmp,
                 expires_at=far)
            seed(pix, "w", "google", "SECRET-g", tmp)
            with patch.object(
                    pix, "verify_target",
                    lambda p: ("valid", "ok")):
                issues = syncd.health_pass(pix)
            kinds = {(i["kind"], i["account"], i["provider"])
                     for i in issues}
            check("expiry issues detected",
                  ("expired", "old", "anthropic") in kinds
                  and ("expiring", "soon", "xai") in kinds
                  and not any(
                      k[1] == "fine" for k in kinds), issues)
            check("no secret bytes in issues",
                  "SECRET" not in json.dumps(issues), issues)
            with patch.object(
                    pix, "verify_target",
                    lambda p: ("invalid", "bad creds")):
                issues = syncd.health_pass(pix)
            verify = [i for i in issues
                      if i["kind"] == "verify"]
            check("verify failure flagged with active",
                  len(verify) == 1
                  and verify[0]["provider"] == "google"
                  and "bad creds" in verify[0]["detail"],
                  issues)


def test_diff_and_notify():
    notes = []
    state = {}
    issues = [{"kind": "expired", "account": "old",
               "provider": "gh", "detail": "credential expired"}]
    state, n1 = syncd.diff_and_notify(
        issues, state, notify_fn=lambda t, b: notes.append(
            (t, b)))
    state, n2 = syncd.diff_and_notify(
        issues, state, notify_fn=lambda t, b: notes.append(
            (t, b)))
    check("new issue notifies once",
          len(n1) == 1 and n2 == [] and len(notes) == 1
          and "expired" in notes[0][0], (n1, n2, notes))
    state, n3 = syncd.diff_and_notify(
        [], state, notify_fn=lambda t, b: notes.append((t, b)))
    check("resolution notifies and clears",
          len(n3) == 1 and "resolved" in notes[-1][0]
          and state.get("notified") == {}, (n3, state))


def test_run_once():
    with tempfile.TemporaryDirectory() as tmp:
        pix, stack, cli = stack_env(tmp)
        with stack:
            seed(pix, "a@x.com", "antigravity",
                 blob("rt-a", "acc-1", "a@x.com"), tmp,
                 type=None)
            store = pix.load_store()
            store["active"]["antigravity"] = "a@x.com"
            pix.save_store(store)
            with open(os.path.join(
                    cli, "antigravity-oauth-token"), "w") as f:
                f.write(blob("rt-a", "acc-1", "a@x.com"))
            notes = []
            with patch.object(
                    syncd, "notify",
                    lambda t, b: notes.append((t, b))):
                status, _state = syncd.run_once(pix, {})
            check("run_once writes status shape",
                  sorted(status) == sorted(
                      ["ts", "rotations", "marker_fix",
                       "auto_added", "unregistered_active",
                       "mislabeled", "errors", "issues"])
                  and status["issues"] == []
                  and json.load(open(os.path.join(
                      tmp, "status.json")))["ts"]
                  == status["ts"], status)
            check("quiet run notifies nothing, leaks nothing",
                  notes == []
                  and "rt-a" not in json.dumps(status)
                  and "rt-a" not in open(os.path.join(
                      tmp, "syncd.log")).read()
                  if os.path.exists(os.path.join(
                      tmp, "syncd.log")) else True)


if __name__ == "__main__":
    test_active_rotation()
    test_marker_fix()
    test_unregistered_and_named()
    test_auto_add_and_mislabeled()
    test_health_expiry_and_verify()
    test_diff_and_notify()
    test_run_once()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
