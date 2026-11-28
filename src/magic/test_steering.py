#!/usr/bin/env python3
"""test_steering.py — Test suite for Nervous System Classifier Steering and TypeScript harness."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

MAGIC_DIR = os.path.dirname(os.path.abspath(__file__))
CLI_SRC = os.path.dirname(MAGIC_DIR)
sys.path.insert(0, MAGIC_DIR)
sys.path.insert(0, CLI_SRC)

import system_one
from system_one import (
    steer_agent_with_nervous_system,
    generate_agent_steering_prompt,
    query_steering_daemon,
)


def setUpModule():
    # Hermetic pin (M41): classifier-failover checks read an empty
    # tmp dir (failover inactive, deterministic) instead of the live
    # operator store. Nested per-test env patches override this.
    global _steer_tmp, _steer_env_had, _steer_env_prev
    _steer_tmp = tempfile.TemporaryDirectory(prefix="steer-steer-")
    _steer_env_had = "PIXOS_STEERING_LOG_DIR" in os.environ
    _steer_env_prev = os.environ.get("PIXOS_STEERING_LOG_DIR")
    os.environ["PIXOS_STEERING_LOG_DIR"] = _steer_tmp.name


def tearDownModule():
    if _steer_env_had:
        os.environ["PIXOS_STEERING_LOG_DIR"] = _steer_env_prev
    else:
        os.environ.pop("PIXOS_STEERING_LOG_DIR", None)
    _steer_tmp.cleanup()


def _race_gen_claim_worker(payload):
    """Module-level pool worker: claim the gen lease in a child."""
    tmp, pane_hash = payload
    os.environ["PIXOS_STEERING_LOG_DIR"] = tmp
    return system_one._gen_lease_claim(pane_hash)


class TestNervousSystemSteering(unittest.TestCase):

    def setUp(self):
        self.ts_script = os.path.join(MAGIC_DIR, "steering.ts")
        self.daemon_script = os.path.join(MAGIC_DIR, "steering_daemon.ts")
        self.has_node = bool(shutil.which("node"))

    def test_typescript_file_exists(self):
        self.assertTrue(os.path.isfile(self.ts_script))
        self.assertTrue(os.path.isfile(self.daemon_script))

    def test_typescript_direct_execution(self):
        if not self.has_node:
            self.skipTest("node not installed")
        res = subprocess.run(
            ["node", "--experimental-strip-types", self.ts_script, "--test"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("Running PiX OS Nervous System Steering tests", res.stdout)
        self.assertIn("Test Decision", res.stdout)
        self.assertIn("Destructive Gate Decision", res.stdout)
        self.assertIn("Layer 1 Readback Decision", res.stdout)
        self.assertIn("Layer 2 Steering Prompt", res.stdout)

    def test_layer1_terminal_readback(self):
        ctx = {
            "session": "sess-readback",
            "pane_text": "Select database driver:\n[1] (Recommended) PostgreSQL with pgvector\n[2] SQLite\nChoose: ",
        }
        res = steer_agent_with_nervous_system(ctx, prefer_typescript=self.has_node)
        self.assertEqual(res["action"], "select_option")
        self.assertEqual(res["token_to_send"], "1\n")
        self.assertEqual(res["chosen_key"], "1")

    def test_layer2_generative_steering_prompt(self):
        ctx = {
            "session": "sess-prompt-test",
            "pane_text": "File not found: config.yaml\nFileNotFoundError: [Errno 2] No such file or directory: 'config.yaml'",
            "activity_state": "STALLED",
            "task_objective": "Configure local service",
        }
        res = generate_agent_steering_prompt(ctx, prefer_typescript=self.has_node)
        self.assertIn("prompt", res)
        self.assertGreater(len(res["prompt"]), 5)
        self.assertGreaterEqual(res["confidence"], 0.7)

    def test_daemon_socket_roundtrip(self):
        if not self.has_node:
            self.skipTest("node not installed")
        # Unique socket per process: the fixed /tmp path collides when
        # the suite runs under the hermetic guard or alongside another
        # checkout's run, and node then fails to listen in time.
        test_sock = f"/tmp/test-py-steering-{os.getpid()}.sock"
        if os.path.exists(test_sock):
            try:
                os.unlink(test_sock)
            except Exception:
                pass

        daemon_proc = subprocess.Popen(
            ["node", "--experimental-strip-types", self.daemon_script, "--socket", test_sock],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            # Wait for socket to become available
            import time
            started = False
            for _ in range(30):
                if os.path.exists(test_sock):
                    started = True
                    break
                time.sleep(0.1)
            self.assertTrue(started, "SteeringDaemon failed to create socket in time")

            # Ping daemon
            ping_res = query_steering_daemon("ping", {}, socket_path=test_sock)
            self.assertIsNotNone(ping_res)
            self.assertEqual(ping_res.get("status"), "ok")

            # Steer readback via daemon
            readback_res = query_steering_daemon(
                "steer_readback",
                {"pane_text": "Do you want to continue? [y/n]: "},
                socket_path=test_sock,
            )
            self.assertIsNotNone(readback_res)
            self.assertEqual(readback_res.get("token_to_send"), "y\n")
            self.assertEqual(readback_res.get("runner"), "daemon_socket")
        finally:
            daemon_proc.terminate()
            daemon_proc.wait(timeout=3)
            if os.path.exists(test_sock):
                try:
                    os.unlink(test_sock)
                except Exception:
                    pass

    def test_steer_choice_prompt_typescript(self):
        if not self.has_node:
            self.skipTest("node not installed")
        ctx = {
            "session": "sess-test-ts",
            "prompt": {
                "prompt_type": "choice",
                "question": "Which architecture pattern should we deploy?",
                "options": [
                    {"key": "1", "label": "(Recommended) Immutable GitOps via NixOS"},
                    {"key": "2", "label": "Mutable Shell Script"},
                ],
            },
        }
        res = steer_agent_with_nervous_system(ctx, prefer_typescript=True)
        self.assertEqual(res["action"], "select_option")
        self.assertEqual(res["token_to_send"], "1\n")
        self.assertEqual(res["chosen_key"], "1")
        self.assertIn("NixOS", res["chosen_label"])
        self.assertIn(res.get("runner"), ("typescript", "daemon_socket"))

    def test_steer_destructive_safety_gate(self):
        ctx = {
            "session": "sess-test-danger",
            "pane_text": "Do you want to proceed with: rm -rf /etc/pixos ?",
            "prompt": {
                "prompt_type": "confirm",
                "question": "Do you want to proceed with: rm -rf /etc/pixos ?",
                "options": [],
            },
        }
        # Test both TypeScript and Python runners
        for pref_ts in ([True, False] if self.has_node else [False]):
            res = steer_agent_with_nervous_system(ctx, prefer_typescript=pref_ts)
            self.assertEqual(res["action"], "hold")
            self.assertEqual(res["token_to_send"], "n\n")
            self.assertEqual(res["chosen_key"], "n")
            self.assertIn("pixos gate eval", res.get("cli_command", ""))
            self.assertGreaterEqual(res["confidence"], 0.95)

    def test_steer_grill_me_injection(self):
        ctx = {
            "session": "sess-test-grill",
            "prompt": {
                "prompt_type": "text",
                "question": "Enter command or /grill-me to begin architecture interview: ",
                "options": [],
            },
        }
        res = steer_agent_with_nervous_system(ctx, prefer_typescript=self.has_node)
        self.assertEqual(res["action"], "inject_command")
        self.assertEqual(res["token_to_send"], "/grill-me\n")
        self.assertEqual(res.get("cli_command"), "agent auto grill-me")

    def test_steer_python_fallback(self):
        ctx = {
            "session": "sess-test-py",
            "prompt": {
                "prompt_type": "choice",
                "question": "Select target fleet node:",
                "options": [
                    {"key": "1", "label": "Node Alpha"},
                    {"key": "2", "label": "(Recommended) Node Beta"},
                ],
            },
        }
        res = steer_agent_with_nervous_system(ctx, prefer_typescript=False)
        self.assertEqual(res["action"], "select_option")
        self.assertEqual(res["token_to_send"], "2\n")
        self.assertEqual(res["chosen_key"], "2")
        self.assertEqual(res["runner"], "python")


class StubSystemOneHandler(BaseHTTPRequestHandler):
    """Canned System One endpoint for steering tests (set `verdict` per test)."""
    verdict = {"choice": "2", "confidence": 0.93, "probabilities": {"1": 0.07, "2": 0.93}}

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        body = json.dumps({"answers": {"optimal_choice": dict(StubSystemOneHandler.verdict)}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class TestHeuristicFirstChoiceSteering(unittest.TestCase):
    """Heuristic-first choice ordering: patterns decide (recommended label,
    then first option); the classifier is consulted only when pattern
    matching fails on an interview-grade prompt, and every consultation is
    logged per-agent with the full ordered choice list."""

    def setUp(self):
        self.has_node = bool(shutil.which("node"))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _choice_ctx(self, session, question, options):
        return {
            "session": session,
            "prompt": {"prompt_type": "choice", "question": question, "options": options},
        }

    def _log_rows(self, session):
        log_path = os.path.join(self.tmp.name, f"{session}.jsonl")
        if not os.path.exists(log_path):
            return []
        with open(log_path, "r", encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def _verdict(self, choice="2", confidence=0.93, fallback=False):
        res = {"answers": {"optimal_choice": {
            "choice": choice, "confidence": confidence,
            "probabilities": {"1": 0.07, "2": 0.93},
        }}}
        if fallback:
            res["_fallback"] = True
        return res

    # -- Python runner -----------------------------------------------------
    def test_python_recommended_decides_without_classifier(self):
        ctx = self._choice_ctx("py-rec", "Pick deployment target", [
            {"key": "1", "label": "Node Alpha"},
            {"key": "2", "label": "(Recommended) Node Beta"},
        ])
        with mock.patch.dict(os.environ, {"PIXOS_STEERING_LOG_DIR": self.tmp.name}), \
                mock.patch.object(system_one, "query_system_one") as mock_q:
            res = steer_agent_with_nervous_system(ctx, prefer_typescript=False)
        self.assertEqual(res["action"], "select_option")
        self.assertEqual(res["token_to_send"], "2\n")
        mock_q.assert_not_called()
        self.assertEqual(self._log_rows("py-rec"), [])

    def test_python_first_option_bias_without_classifier(self):
        ctx = self._choice_ctx("py-first", "Pick deployment target", [
            {"key": "1", "label": "Node Alpha"},
            {"key": "2", "label": "Node Beta"},
        ])
        with mock.patch.dict(os.environ, {"PIXOS_STEERING_LOG_DIR": self.tmp.name}), \
                mock.patch.object(system_one, "query_system_one") as mock_q:
            res = steer_agent_with_nervous_system(ctx, prefer_typescript=False)
        self.assertEqual(res["action"], "select_option")
        self.assertEqual(res["token_to_send"], "1\n")
        self.assertEqual(res["chosen_key"], "1")
        mock_q.assert_not_called()
        self.assertEqual(self._log_rows("py-first"), [])

    def test_python_interview_confident_verdict_selects_and_logs(self):
        ctx = self._choice_ctx("py-tie", "Which runtime should the interview deploy?", [
            {"key": "1", "label": "NixOS immutable"},
            {"key": "2", "label": "Mutable scripts"},
        ])
        with mock.patch.dict(os.environ, {"PIXOS_STEERING_LOG_DIR": self.tmp.name}), \
                mock.patch.object(system_one, "query_system_one", return_value=self._verdict()) as mock_q:
            res = steer_agent_with_nervous_system(ctx, prefer_typescript=False)
        mock_q.assert_called_once()
        self.assertEqual(res["action"], "select_option")
        self.assertEqual(res["token_to_send"], "2\n")
        self.assertEqual(res["provider"], "system_one")
        rows = self._log_rows("py-tie")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["runner"], "python")
        self.assertEqual([c["key"] for c in rows[0]["choices"]], ["1", "2"])
        self.assertEqual(rows[0]["classifier"]["choice"], "2")
        self.assertTrue(rows[0]["classifier"]["matched_option"])
        self.assertEqual(rows[0]["decision"]["action"], "select_option")

    def test_python_interview_low_confidence_holds(self):
        ctx = self._choice_ctx("py-low", "Which runtime should the interview deploy?", [
            {"key": "1", "label": "NixOS immutable"},
            {"key": "2", "label": "Mutable scripts"},
        ])
        with mock.patch.dict(os.environ, {"PIXOS_STEERING_LOG_DIR": self.tmp.name}), \
                mock.patch.object(system_one, "query_system_one", return_value=self._verdict(confidence=0.5)):
            res = steer_agent_with_nervous_system(ctx, prefer_typescript=False)
        self.assertEqual(res["action"], "hold")
        self.assertIn("pixos gate eval", res.get("cli_command", ""))
        rows = self._log_rows("py-low")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["decision"]["action"], "hold")

    def test_python_interview_local_fallback_never_acts(self):
        ctx = self._choice_ctx("py-fb", "Which runtime should the interview deploy?", [
            {"key": "1", "label": "NixOS immutable"},
            {"key": "2", "label": "Mutable scripts"},
        ])
        with mock.patch.dict(os.environ, {"PIXOS_STEERING_LOG_DIR": self.tmp.name}), \
                mock.patch.object(system_one, "query_system_one", return_value=self._verdict(confidence=0.90, fallback=True)):
            res = steer_agent_with_nervous_system(ctx, prefer_typescript=False)
        self.assertEqual(res["action"], "hold")
        rows = self._log_rows("py-fb")
        self.assertTrue(rows[0]["classifier"]["fallback"])

    def test_python_interview_unmatched_choice_holds(self):
        ctx = self._choice_ctx("py-nomatch", "Which runtime should the interview deploy?", [
            {"key": "1", "label": "NixOS immutable"},
            {"key": "2", "label": "Mutable scripts"},
        ])
        with mock.patch.dict(os.environ, {"PIXOS_STEERING_LOG_DIR": self.tmp.name}), \
                mock.patch.object(system_one, "query_system_one", return_value=self._verdict(choice="9", confidence=0.99)):
            res = steer_agent_with_nervous_system(ctx, prefer_typescript=False)
        self.assertEqual(res["action"], "hold")
        rows = self._log_rows("py-nomatch")
        self.assertFalse(rows[0]["classifier"]["matched_option"])

    def test_python_interview_classifier_error_holds_and_logs(self):
        ctx = self._choice_ctx("py-err", "Which runtime should the interview deploy?", [
            {"key": "1", "label": "NixOS immutable"},
            {"key": "2", "label": "Mutable scripts"},
        ])
        with mock.patch.dict(os.environ, {"PIXOS_STEERING_LOG_DIR": self.tmp.name}), \
                mock.patch.object(system_one, "query_system_one", side_effect=RuntimeError("boom")):
            res = steer_agent_with_nervous_system(ctx, prefer_typescript=False)
        self.assertEqual(res["action"], "hold")
        rows = self._log_rows("py-err")
        self.assertIn("boom", rows[0]["classifier"]["error"])

    def test_log_filename_sanitizes_session(self):
        with mock.patch.dict(os.environ, {"PIXOS_STEERING_LOG_DIR": self.tmp.name}):
            written = system_one.log_steering_consultation({"session": "../../x", "decision": {}})
        self.assertEqual(os.path.basename(written or ""), "x.jsonl")
        self.assertTrue((written or "").startswith(self.tmp.name))

    # -- TypeScript runner (real node subprocess, stub classifier) ---------
    def _start_stub(self, verdict):
        StubSystemOneHandler.verdict = verdict
        server = HTTPServer(("127.0.0.1", 0), StubSystemOneHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def test_ts_interview_without_key_holds_and_logs(self):
        if not self.has_node:
            self.skipTest("node not installed")
        ctx = self._choice_ctx("ts-nokey", "Which runtime should the interview deploy?", [
            {"key": "1", "label": "NixOS immutable"},
            {"key": "2", "label": "Mutable scripts"},
        ])
        env = {"PIXOS_STEERING_LOG_DIR": self.tmp.name, "TYPESAFE_API_KEY": ""}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(system_one, "query_steering_daemon", return_value=None):
            res = steer_agent_with_nervous_system(ctx, prefer_typescript=True)
        self.assertEqual(res["action"], "hold")
        self.assertEqual(res.get("runner"), "typescript")
        rows = self._log_rows("ts-nokey")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["runner"], "typescript")
        self.assertIsNone(rows[0]["classifier"])
        self.assertEqual([c["key"] for c in rows[0]["choices"]], ["1", "2"])

    def test_ts_recommended_overrides_stub_classifier(self):
        if not self.has_node:
            self.skipTest("node not installed")
        endpoint = self._start_stub({"choice": "1", "confidence": 0.99, "probabilities": {"1": 0.99}})
        ctx = self._choice_ctx("ts-demote", "Pick deployment target", [
            {"key": "1", "label": "Node Alpha"},
            {"key": "2", "label": "(Recommended) Node Beta"},
        ])
        env = {"PIXOS_STEERING_LOG_DIR": self.tmp.name, "TYPESAFE_API_KEY": "dummy",
               "TYPESAFE_API_ENDPOINT": endpoint}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(system_one, "query_steering_daemon", return_value=None):
            res = steer_agent_with_nervous_system(ctx, prefer_typescript=True)
        self.assertEqual(res["action"], "select_option")
        self.assertEqual(res["token_to_send"], "2\n")
        self.assertEqual(self._log_rows("ts-demote"), [])

    def test_ts_interview_stub_verdict_selects_and_logs(self):
        if not self.has_node:
            self.skipTest("node not installed")
        endpoint = self._start_stub({"choice": "2", "confidence": 0.93, "probabilities": {"1": 0.07, "2": 0.93}})
        ctx = self._choice_ctx("ts-tie", "Which runtime should the interview deploy?", [
            {"key": "1", "label": "NixOS immutable"},
            {"key": "2", "label": "Mutable scripts"},
        ])
        env = {"PIXOS_STEERING_LOG_DIR": self.tmp.name, "TYPESAFE_API_KEY": "dummy",
               "TYPESAFE_API_ENDPOINT": endpoint}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(system_one, "query_steering_daemon", return_value=None):
            res = steer_agent_with_nervous_system(ctx, prefer_typescript=True)
        self.assertEqual(res["action"], "select_option")
        self.assertEqual(res["token_to_send"], "2\n")
        self.assertEqual(res.get("runner"), "typescript")
        rows = self._log_rows("ts-tie")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["decision"]["chosen_key"], "2")

    def test_ts_interview_low_confidence_stub_holds(self):
        if not self.has_node:
            self.skipTest("node not installed")
        endpoint = self._start_stub({"choice": "2", "confidence": 0.5, "probabilities": {"1": 0.5, "2": 0.5}})
        ctx = self._choice_ctx("ts-low", "Which runtime should the interview deploy?", [
            {"key": "1", "label": "NixOS immutable"},
            {"key": "2", "label": "Mutable scripts"},
        ])
        env = {"PIXOS_STEERING_LOG_DIR": self.tmp.name, "TYPESAFE_API_KEY": "dummy",
               "TYPESAFE_API_ENDPOINT": endpoint}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(system_one, "query_steering_daemon", return_value=None):
            res = steer_agent_with_nervous_system(ctx, prefer_typescript=True)
        self.assertEqual(res["action"], "hold")
        rows = self._log_rows("ts-low")
        self.assertEqual(rows[0]["decision"]["action"], "hold")


class TestIdleProgressVerdict(unittest.TestCase):
    """One-shot cheap verdict for idle (not-stuck) agents: decide whether
    a single continuation prompt would further progress. Fail-closed."""

    def test_no_key_fallback_success_drafts(self):
        # No OpenRouter key: the verdict falls through to the local
        # fallback routes. The system_one route shells the live
        # nudge pipeline (auto-state + tmux), so stub the provider
        # call itself: this test owns the draft branch, the next
        # one owns the total-failure branch.
        with mock.patch.object(system_one, "resolve_openrouter_api_key",
                               return_value=None), \
             mock.patch("pixie.workflow_providers.call_llm_with_routes",
                        return_value={"ok": True, "text": "Proceed now.",
                                      "provider": "mock"}) as mock_routes:
            query = mock.Mock()
            res = system_one.evaluate_idle_progress("idle ❯", query_fn=query)
            query.assert_not_called()
            mock_routes.assert_called_once()
        self.assertTrue(res["needs_nudge"])
        self.assertTrue(res["prompt"].strip())
        self.assertIn("progression prompt drafted via", res["reason"])

    def test_no_key_no_fallback_fails_closed(self):
        with mock.patch.object(system_one, "resolve_openrouter_api_key",
                               return_value=None), \
             mock.patch("pixie.workflow_providers.call_llm_with_routes",
                        return_value={"ok": False, "error": "all dead"}):
            query = mock.Mock()
            res = system_one.evaluate_idle_progress("idle ❯", query_fn=query)
        self.assertFalse(res["needs_nudge"])
        self.assertIn("no OpenRouter key", res["reason"])
        query.assert_not_called()

    def test_empty_pane_skips_model(self):
        query = mock.Mock()
        res = system_one.evaluate_idle_progress("   ", query_fn=query)
        self.assertFalse(res["needs_nudge"])
        query.assert_not_called()

    def test_parses_verdict(self):
        payload = {"choices": [{"message": {"content": (
            'Noise prefix {"needs_nudge": true, '
            '"prompt": "Run the next roadmap phase", '
            '"reason": "parked mid-task"} trailing')}}]}
        with mock.patch.object(system_one, "resolve_openrouter_api_key",
                               return_value="k"), \
             mock.patch.object(system_one, "resolve_single_turn_model",
                               return_value="cheap/model"):
            res = system_one.evaluate_idle_progress(
                "idle ❯", transcript_excerpt="hist",
                query_fn=mock.Mock(return_value=payload))
        self.assertTrue(res["needs_nudge"])
        self.assertEqual(res["prompt"], "Run the next roadmap phase")
        self.assertEqual(res["model"], "cheap/model")

    def test_shell_spew_never_becomes_git_draft(self):
        # task-1 burn: bare-shell scrollback full of git spew made the
        # verdict draft "Mock answer for Git Status" paraphrases. Shell
        # transcripts are observed output, never task language — the
        # verdict must hold instead of echoing them as instructions.
        pane = ("[super@tp pixos]$ git commit -m \"Mock answer for: Git Status:\n"
                "> M .config/keyd/app.conf\n"
                "error: pathspec 'answer' did not match any file(s) known to git\n"
                "[super@tp pixos]$ \n")
        payload = {"choices": [{"message": {"content": (
            '{"needs_nudge": true, '
            '"prompt": "Mock answer for Git Status: commit the config", '
            '"reason": "git status needs commit"}')}}]}
        with mock.patch.object(system_one, "resolve_openrouter_api_key",
                               return_value="k"), \
             mock.patch.object(system_one, "resolve_single_turn_model",
                               return_value="cheap/model"):
            res = system_one.evaluate_idle_progress(
                pane, query_fn=mock.Mock(return_value=payload))
        self.assertFalse(res["needs_nudge"],
                         f"shell spew drafted: {res.get('prompt')!r}")

    def test_garbage_fails_closed(self):
        payload = {"choices": [{"message": {"content": "not json at all"}}]}
        with mock.patch.object(system_one, "resolve_openrouter_api_key",
                               return_value="k"):
            res = system_one.evaluate_idle_progress(
                "idle ❯", query_fn=mock.Mock(return_value=payload))
        self.assertFalse(res["needs_nudge"])

    def test_true_without_prompt_fails_closed(self):
        payload = {"choices": [{"message": {"content": (
            '{"needs_nudge": true, "prompt": "", "reason": "x"}')}}]}
        with mock.patch.object(system_one, "resolve_openrouter_api_key",
                               return_value="k"):
            res = system_one.evaluate_idle_progress(
                "idle ❯", query_fn=mock.Mock(return_value=payload))
        self.assertFalse(res["needs_nudge"])
        self.assertIn("no prompt", res["reason"])

    def test_explicit_trigger_changes_guidance(self):
        payload = {"choices": [{"message": {"content": (
            '{"needs_nudge": true, "prompt": "Report status", '
            '"reason": "explicit check-in"}')}}]}
        with mock.patch.object(system_one, "resolve_openrouter_api_key",
                               return_value="k"):
            query = mock.Mock(return_value=payload)
            system_one.evaluate_idle_progress(
                "standby ❯", query_fn=query, explicit_trigger=True)
        system_msg = query.call_args[1]["messages"][0]["content"]
        self.assertIn("EXPLICIT TRIGGER", system_msg)
        self.assertNotIn("parked mid-task with clear next work", system_msg)

    def test_completed_pane_skips_model(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock()
            res = system_one.evaluate_idle_progress(
                "done\nGoal (22m) 100%", query_fn=query,
                explicit_trigger=True)
        self.assertFalse(res["needs_nudge"])
        self.assertEqual(res["reason"],
                         "task completed (press again to progress)")
        query.assert_not_called()

    def test_completed_second_press_progresses(self):
        pane = "done\nGoal (22m) 100%"
        payload = {"choices": [{"message": {"content":
                                             "Verify milestones and report status"}}]}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock(return_value=payload)
            first = system_one.evaluate_idle_progress(
                pane, query_fn=query, explicit_trigger=True)
            self.assertFalse(first["needs_nudge"])
            second = system_one.evaluate_idle_progress(
                pane, query_fn=query, explicit_trigger=True)
        self.assertTrue(second["needs_nudge"])
        self.assertEqual(second["prompt"],
                         "Verify milestones and report status")
        self.assertEqual(query.call_count, 1)

    def test_completed_watcher_tick_still_progresses(self):
        payload = {"choices": [{"message": {"content": "Check next milestone"}}]}
        pane_t1 = ("done\nGoal (22m) 100%\n"
                   "Watch nori slot units for errors watching 9h 20m 01s")
        pane_t2 = ("done\nGoal (22m) 100%\n"
                   "Watch nori slot units for errors watching 9h 20m 03s")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock(return_value=payload)
            first = system_one.evaluate_idle_progress(
                pane_t1, query_fn=query, explicit_trigger=True)
            self.assertFalse(first["needs_nudge"])
            second = system_one.evaluate_idle_progress(
                pane_t2, query_fn=query, explicit_trigger=True)
        self.assertTrue(second["needs_nudge"])
        self.assertEqual(second["prompt"], "Check next milestone")
        self.assertEqual(query.call_count, 1)

    def test_completed_changed_pane_reholds(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock()
            system_one.evaluate_idle_progress(
                "done\nGoal (22m) 100%", query_fn=query,
                explicit_trigger=True)
            res = system_one.evaluate_idle_progress(
                "done\nmore log lines\nGoal (22m) 100%",
                query_fn=query, explicit_trigger=True)
        self.assertFalse(res["needs_nudge"])
        query.assert_not_called()

    def test_completed_auto_repeatedly_holds(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}):
            query = mock.Mock()
            for _ in range(2):
                res = system_one.evaluate_idle_progress(
                    "done\nGoal (22m) 100%", query_fn=query)
                self.assertFalse(res["needs_nudge"])
                self.assertEqual(res["reason"], "task completed")
            query.assert_not_called()
            self.assertEqual(os.listdir(tmp), [])

    def test_running_double_press_holds(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock()
            for _ in range(2):
                res = system_one.evaluate_idle_progress(
                    "◆ Working (8s · esc to interrupt)\n❯",
                    query_fn=query, explicit_trigger=True)
                self.assertFalse(res["needs_nudge"])
                self.assertEqual(res["reason"], "worker still active")
            query.assert_not_called()

    def test_override_expires(self):
        pane = "done\nGoal (22m) 100%"
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock()
            system_one.evaluate_idle_progress(
                pane, query_fn=query, explicit_trigger=True)
            store_path = os.path.join(tmp, os.listdir(tmp)[0])
            with open(store_path, encoding="utf-8") as f:
                store = json.load(f)
            stale = {h: ts - 10000 for h, ts in store.items()}
            with open(store_path, "w", encoding="utf-8") as f:
                json.dump(stale, f)
            res = system_one.evaluate_idle_progress(
                pane, query_fn=query, explicit_trigger=True)
        self.assertFalse(res["needs_nudge"])
        query.assert_not_called()

    def test_idle_draft_frames_idle_hold(self):
        payload = {"choices": [{"message": {"content":
                                            "Confirm standby status."}}]}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock(return_value=payload)
            res = system_one._draft_progression_prompt(
                "idle ❯", "", "", None, 8.0, query,
                pane_text="idle ❯", idle=True)
        self.assertTrue(res["needs_nudge"])
        self.assertEqual(res["prompt"], "Confirm standby status.")
        self.assertIn("idle hold", res["reason"])
        system_msg = query.call_args[1]["messages"][0]["content"]
        self.assertIn("sits idle at its prompt", system_msg)
        self.assertNotIn("Goal 100%", system_msg)

    def test_second_press_mark_take(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}):
            self.assertFalse(
                system_one._second_press_take("agy:s:fp1"))
            system_one._second_press_mark("agy:s:fp1")
            self.assertTrue(
                system_one._second_press_take("agy:s:fp1"))
            # One-shot: second take fails.
            self.assertFalse(
                system_one._second_press_take("agy:s:fp1"))
            # Session-scoped: another session's key is independent.
            system_one._second_press_mark("agy:s:fp1")
            self.assertFalse(
                system_one._second_press_take("agy:other:fp1"))
            self.assertTrue(
                system_one._second_press_take("agy:s:fp1"))

    def test_second_press_expires(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}):
            system_one._second_press_mark("agy:s:fp1")
            store_path = os.path.join(tmp, os.listdir(tmp)[0])
            with open(store_path, encoding="utf-8") as f:
                store = json.load(f)
            stale = {k: ts - 10000 for k, ts in store.items()}
            with open(store_path, "w", encoding="utf-8") as f:
                json.dump(stale, f)
            self.assertFalse(
                system_one._second_press_take("agy:s:fp1"))

    def test_progression_draft_failure_fails_closed(self):
        pane = "done\nGoal (22m) 100%"
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock(side_effect=RuntimeError("boom"))
            system_one.evaluate_idle_progress(
                pane, query_fn=query, explicit_trigger=True)
            res = system_one.evaluate_idle_progress(
                pane, query_fn=query, explicit_trigger=True)
        self.assertFalse(res["needs_nudge"])
        self.assertIn("failed", res["reason"])

    def test_running_pane_skips_model(self):
        with mock.patch.object(system_one, "resolve_openrouter_api_key",
                               return_value="k"):
            query = mock.Mock()
            res = system_one.evaluate_idle_progress(
                "◆ Working (8s · esc to interrupt)\n❯",
                query_fn=query)
        self.assertFalse(res["needs_nudge"])
        self.assertEqual(res["reason"], "worker still active")
        query.assert_not_called()

    def test_force_running_drafts_followup(self):
        payload = {"choices": [{"message": {"content":
                                             "Pause and report status"}}]}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock(return_value=payload)
            res = system_one.evaluate_idle_progress(
                "◆ Working (8s · esc to interrupt)\n❯",
                query_fn=query, explicit_trigger=True, force=True)
        self.assertTrue(res["needs_nudge"])
        self.assertEqual(res["prompt"], "Pause and report status")
        self.assertEqual(res["reason"],
                         "operator-forced follow-up into busy agent")
        self.assertEqual(query.call_count, 1)

    def test_force_completed_drafts_without_arm(self):
        payload = {"choices": [{"message": {"content": "Check next milestone"}}]}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock(return_value=payload)
            res = system_one.evaluate_idle_progress(
                "done\nGoal (22m) 100%",
                query_fn=query, explicit_trigger=True, force=True)
        self.assertTrue(res["needs_nudge"])
        self.assertEqual(res["prompt"], "Check next milestone")
        self.assertEqual(query.call_count, 1)

    def test_force_draft_failure_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock(side_effect=RuntimeError("boom"))
            res = system_one.evaluate_idle_progress(
                "◆ Working (8s · esc to interrupt)\n❯",
                query_fn=query, explicit_trigger=True, force=True)
        self.assertFalse(res["needs_nudge"])
        self.assertIn("failed", res["reason"])

    def test_sweep_guidance_unchanged_by_default(self):
        payload = {"choices": [{"message": {"content": (
            '{"needs_nudge": false, "prompt": "", "reason": "done"}')}}]}
        with mock.patch.object(system_one, "resolve_openrouter_api_key",
                               return_value="k"):
            query = mock.Mock(return_value=payload)
            system_one.evaluate_idle_progress("idle ❯", query_fn=query)
        system_msg = query.call_args[1]["messages"][0]["content"]
        self.assertNotIn("EXPLICIT TRIGGER", system_msg)
        self.assertIn("parked mid-task with clear next work", system_msg)

    def test_model_context_strips_chrome_lines(self):
        # Live failure: the agy footer (`? for shortcuts … AI: Out of
        # credits`) rode inside the verdict's Live Pane Tail, and the
        # Qwen call paraphrased it into a bogus "switch to a local
        # model" draft that Alt+A typed into the TUI. Footer chrome
        # must never reach the model — verdicts judge work, not badges.
        pane = ("idle at prompt\n>\n" + "─" * 60 + "\n"
                "? for shortcuts  Gemini 3.8 Flash · medium · "
                "AI: Out of credits\n")
        payload = {"choices": [{"message": {"content": (
            '{"needs_nudge": false, "prompt": "", "reason": "done"}')}}]}
        with mock.patch.object(system_one, "resolve_openrouter_api_key",
                               return_value="k"):
            query = mock.Mock(return_value=payload)
            system_one.evaluate_idle_progress(
                pane, query_fn=query, explicit_trigger=True)
        user_msg = query.call_args[1]["messages"][1]["content"]
        self.assertNotIn("AI: Out of credits", user_msg)
        self.assertNotIn("? for shortcuts", user_msg)
        self.assertIn("idle at prompt", user_msg)

    def test_model_context_strips_modern_agy_cancel_and_credits_footer(self):
        pane = ("idle at prompt\n>\n" + "─" * 60 + "\n"
                "esc to cancel          Gemini 3.8 Flash • medium • AI: Out of credits\n")
        payload = {"choices": [{"message": {"content": (
            '{"needs_nudge": true, "prompt": "proceed", "reason": "done"}')}}]}
        with mock.patch.object(system_one, "resolve_openrouter_api_key",
                               return_value="k"):
            query = mock.Mock(return_value=payload)
            system_one.evaluate_idle_progress(
                pane, query_fn=query, explicit_trigger=True, force=True, harness="agy")
        user_msg = query.call_args[1]["messages"][1]["content"]
        self.assertNotIn("AI: Out of credits", user_msg)
        self.assertNotIn("esc to cancel", user_msg)
        self.assertNotIn("Gemini 3.8 Flash", user_msg)
        self.assertIn("idle at prompt", user_msg)

    def test_model_context_strips_quota_banner(self):
        pane = ("src/main.py updated, tests pass.\n❯\n"
                "muse-spark-1.3 · max · ~/pixos · YOLO\n"
                "⚠ Usage running low · week: 24% left · "
                "resets Nov 8 at 7:00 PM · /usage\n")
        payload = {"choices": [{"message": {"content": (
            '{"needs_nudge": false, "prompt": "", "reason": "done"}')}}]}
        with mock.patch.object(system_one, "resolve_openrouter_api_key",
                               return_value="k"):
            query = mock.Mock(return_value=payload)
            system_one.evaluate_idle_progress(
                pane, query_fn=query, explicit_trigger=True)
        user_msg = query.call_args[1]["messages"][1]["content"]
        self.assertNotIn("Usage running low", user_msg)
        self.assertNotIn("muse-spark", user_msg)
        self.assertIn("tests pass", user_msg)

    def test_credit_wall_holds_without_model_spend(self):
        # A genuine halt error (`balance is too low`, Error ID) is a
        # verdict hold, not a draft prompt: no model call, no spend,
        # and no paraphrase typed back into the pane.
        pane = ("> reply with exactly: BUSY_PROBE\n\n"
                "⚠ Your AI credits balance is too low to continue.\n"
                "Error ID: 02e99256-a005-46bd-84b7-acefbb80e08c-1-2008\n\n"
                ">\n" + "─" * 60 + "\n"
                "? for shortcuts  Gemini 3.8 Flash · medium · "
                "AI: Out of credits\n")
        with mock.patch.object(system_one, "resolve_openrouter_api_key",
                               return_value="k"):
            query = mock.Mock()
            res = system_one.evaluate_idle_progress(
                pane, query_fn=query, explicit_trigger=True)
        self.assertFalse(res["needs_nudge"])
        self.assertIn("credit", res["reason"].lower())
        query.assert_not_called()


class TestGenSingleFlight(unittest.TestCase):
    """One Alt+A override produces exactly one generative path.

    Two presses inside the same verdict window must not each pay for
    a model call: the first claims the lease and drafts, the second
    holds without spend. Automatic sweeps never claim."""

    PANE = "idle at prompt\n❯"
    COMPLETED = "done\nGoal (22m) 100%"

    def _payload(self, text):
        return {"choices": [{"message": {"content": text}}]}

    def test_second_explicit_press_holds_without_spend(self):
        payload = self._payload(
            '{"needs_nudge": true, "prompt": "Report status", '
            '"reason": "explicit check-in"}')
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock(return_value=payload)
            first = system_one.evaluate_idle_progress(
                self.PANE, query_fn=query, explicit_trigger=True)
            self.assertTrue(first["needs_nudge"])
            # Sibling press lands while the first still holds the lease.
            h = system_one.stable_override_fingerprint(self.PANE)
            self.assertTrue(system_one._gen_lease_claim(h))
            second = system_one.evaluate_idle_progress(
                self.PANE, query_fn=query, explicit_trigger=True)
            system_one._gen_lease_release(h)
        self.assertFalse(second["needs_nudge"])
        self.assertEqual(second["reason"],
                         system_one.GEN_IN_FLIGHT_REASON)
        self.assertTrue(second["single_flight_hold"])
        self.assertEqual(query.call_count, 1)

    def test_progression_second_press_single_flight(self):
        payload = self._payload("Verify milestones and report status")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock(return_value=payload)
            system_one.evaluate_idle_progress(
                self.COMPLETED, query_fn=query, explicit_trigger=True)
            h = system_one.stable_override_fingerprint(self.COMPLETED)
            self.assertTrue(system_one._gen_lease_claim(h))
            res = system_one.evaluate_idle_progress(
                self.COMPLETED, query_fn=query, explicit_trigger=True)
            system_one._gen_lease_release(h)
        self.assertFalse(res["needs_nudge"])
        self.assertEqual(res["reason"],
                         system_one.GEN_IN_FLIGHT_REASON)
        self.assertTrue(res["single_flight_hold"])
        query.assert_not_called()

    def test_lease_released_after_verdict(self):
        payload = self._payload(
            '{"needs_nudge": false, "prompt": "", "reason": "done"}')
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock(return_value=payload)
            system_one.evaluate_idle_progress(
                self.PANE, query_fn=query, explicit_trigger=True)
            h = system_one.stable_override_fingerprint(self.PANE)
            # A later press on the same pane must claim cleanly.
            self.assertTrue(system_one._gen_lease_claim(h))
            system_one._gen_lease_release(h)

    def test_automatic_sweep_never_claims(self):
        payload = self._payload(
            '{"needs_nudge": false, "prompt": "", "reason": "done"}')
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock(return_value=payload)
            system_one.evaluate_idle_progress(self.PANE, query_fn=query)
            lease_path = os.path.join(tmp, "gen_leases.json")
            self.assertFalse(os.path.exists(lease_path))

    def test_stale_lease_expires(self):
        payload = self._payload(
            '{"needs_nudge": true, "prompt": "Report status", '
            '"reason": "explicit check-in"}')
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            h = system_one.stable_override_fingerprint(self.PANE)
            lease_path = os.path.join(tmp, "gen_leases.json")
            with open(lease_path, "w", encoding="utf-8") as f:
                json.dump({h: 1.0}, f)
            query = mock.Mock(return_value=payload)
            res = system_one.evaluate_idle_progress(
                self.PANE, query_fn=query, explicit_trigger=True)
        self.assertTrue(res["needs_nudge"])
        self.assertEqual(query.call_count, 1)

    def test_racing_claims_grant_exactly_one(self):
        # The old JSON read-modify-write granted every racing claim:
        # a fast Alt+A x2 ran two generative verdicts and injected
        # two prompts. The lock-file claim is atomic: one winner.
        import multiprocessing
        with tempfile.TemporaryDirectory() as tmp:
            h = "pane-hash-for-x2-race"
            ctx = multiprocessing.get_context("fork")
            with ctx.Pool(4) as pool:
                results = pool.map(
                    _race_gen_claim_worker, [(tmp, h)] * 8)
        self.assertEqual(sum(1 for r in results if r), 1)


class TestPinnedTerminalStatus(unittest.TestCase):
    """A pinned status wins over re-classification (WO-AUTO-015).

    The Alt+A pipeline stillness-verifies the pane before the
    verdict; steering must honor that pin instead of deriving its
    own status from the same text — otherwise one press reports
    pipeline "busy" while the verdict says "worker still active"
    on an idle-pinned pane. None classifies as before."""

    RUNNING_SHAPE = "◆ Working (8s · esc to interrupt)\n❯"

    def _payload(self, text):
        return {"choices": [{"message": {"content": text}}]}

    def test_pinned_idle_reaches_model_despite_markers(self):
        payload = self._payload(
            '{"needs_nudge": false, "prompt": "", "reason": "settled"}')
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock(return_value=payload)
            res = system_one.evaluate_idle_progress(
                self.RUNNING_SHAPE, query_fn=query,
                explicit_trigger=True, terminal_status="incomplete")
        self.assertEqual(query.call_count, 1)
        self.assertEqual(res["reason"], "settled")

    def test_pinned_running_holds_without_spend(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock()
            res = system_one.evaluate_idle_progress(
                "idle ❯", query_fn=query,
                explicit_trigger=True, terminal_status="running")
        self.assertFalse(res["needs_nudge"])
        self.assertEqual(res["reason"], "worker still active")
        query.assert_not_called()

    def test_unpinned_classifies_as_before(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock()
            res = system_one.evaluate_idle_progress(
                self.RUNNING_SHAPE, query_fn=query)
        self.assertFalse(res["needs_nudge"])
        self.assertEqual(res["reason"], "worker still active")
        query.assert_not_called()

    def test_explicit_trigger_resiliency_on_completed_verification(self):
        """When LLM returns needs_nudge=false because verification is complete, explicit Alt+A promotes to true."""
        payload = self._payload(
            '{"needs_nudge": false, "prompt": "", "reason": "Agent completed verification and reported findings; no active processing indicated."}')
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock(return_value=payload)
            res = system_one.evaluate_idle_progress(
                "idle ❯", query_fn=query,
                explicit_trigger=True, terminal_status="incomplete")
        self.assertTrue(res["needs_nudge"])
        self.assertIn("Verification", res["prompt"])
        self.assertEqual(res["reason"], "Agent completed verification and reported findings; no active processing indicated.")

    def test_explicit_trigger_resiliency_on_displayed_test_results(self):
        """When LLM claims agent is actively processing due to displayed test results/changes, explicit Alt+A promotes to true."""
        payload = self._payload(
            '{"needs_nudge": false, "prompt": "", "reason": "Agent is actively processing or displaying detailed test results and code changes."}')
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock(return_value=payload)
            res = system_one.evaluate_idle_progress(
                "30 passed (1.88s)\n26 passed (1.05s)\nidle ❯", query_fn=query,
                explicit_trigger=True, terminal_status="incomplete")
        self.assertTrue(res["needs_nudge"])
        self.assertIn("Verification and changes complete", res["prompt"])
        self.assertEqual(res["reason"], "Agent is actively processing or displaying detailed test results and code changes.")

    def test_explicit_trigger_resiliency_on_idle_prompt_schema_dissonance(self):
        """When LLM returns needs_nudge=false on idle prompt claiming explicit trigger requires check-in, promote to true and supply check-in prompt."""
        payload = self._payload(
            '{"needs_nudge": false, "prompt": "", "reason": "Agent is idle at prompt; explicit trigger requires honoring the request for a status check-in."}')
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            query = mock.Mock(return_value=payload)
            res = system_one.evaluate_idle_progress(
                "idle ❯", query_fn=query,
                explicit_trigger=True, terminal_status="incomplete")
        self.assertTrue(res["needs_nudge"])
        self.assertIn("status", res["prompt"].lower())
        self.assertEqual(res["reason"], "Agent is idle at prompt; explicit trigger requires honoring the request for a status check-in.")

    def test_overlapping_press_holds_without_second_spend(self):
        """A press arriving while a sibling verdict is in flight must not fire a second LLM call."""
        lease_holder = system_one.stable_override_fingerprint("idle ❯")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                 {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key",
                                   return_value="k"):
            self.assertTrue(system_one._gen_lease_claim(lease_holder))
            try:
                query = mock.Mock()
                res = system_one.evaluate_idle_progress(
                    "idle ❯", query_fn=query,
                    explicit_trigger=True, terminal_status="incomplete")
            finally:
                system_one._gen_lease_release(lease_holder)
        query.assert_not_called()
        self.assertFalse(res["needs_nudge"])
        self.assertTrue(res.get("single_flight_hold"))
        self.assertIn("already in progress", res["reason"])

    def test_openrouter_circuit_breaker_failover_routes_locally(self):
        """When OpenRouter circuit breaker is tripped (out of credits), steering bypasses OpenRouter and uses local workflow routes."""
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"PIXOS_STEERING_LOG_DIR": tmp}), \
                mock.patch.object(system_one, "resolve_openrouter_api_key", return_value="valid-key"), \
                mock.patch("common.defaults.is_openrouter_circuit_open", return_value=True):
            query = mock.Mock()
            res = system_one.evaluate_idle_progress(
                "idle ❯", query_fn=query,
                explicit_trigger=True, terminal_status="incomplete")
            # OpenRouter query function must NOT be called because circuit is open!
            query.assert_not_called()
            self.assertTrue(res["needs_nudge"])
            self.assertIn("progression prompt drafted via", res["reason"])


if __name__ == "__main__":
    unittest.main()

