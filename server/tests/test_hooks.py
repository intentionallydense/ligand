"""Claude-Code-compatible hooks: fake hook scripts block, rewrite, add context and fail without blocking."""
import json
import os
import shutil
import sys
import tempfile
import textwrap
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import hooks as H  # noqa: E402
from ligand import tools as T  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402
from ligand.worker import RemoteExecutor, make_server  # noqa: E402

PY = sys.executable

GUARD = """
import json, os, sys
d = json.load(sys.stdin)
with open(os.environ["HOOK_LOG"], "a") as f:
    f.write(json.dumps(d) + "\\n")
if "MARKER_X" in json.dumps(d.get("tool_input", {})):
    print("blocked: marker found", file=sys.stderr)
    sys.exit(2)
"""


class Script:
    """Fake model: plays back steps; a step is ("call", name, args) or ("text", str). Records every request."""
    def __init__(self, steps):
        self.steps, self.calls = list(steps), []

    def stream(self, model, messages, tools, session_id=None):
        self.calls.append(json.loads(json.dumps(messages)))
        step = self.steps.pop(0) if self.steps else ("text", "done")
        if step[0] == "call":
            yield ("tool_call", {"id": f"call_{len(self.calls)}", "name": step[1], "arguments": json.dumps(step[2])})
        else:
            yield ("text", step[1])
        yield ("done", {"finish": "stop", "usage": None})


class HookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.work = os.path.join(self.tmp, "work")
        os.makedirs(self.work)
        self.log = os.path.join(self.tmp, "hook.log")
        os.environ["HOOK_LOG"] = self.log
        self.addCleanup(os.environ.pop, "HOOK_LOG", None)
        self.guard = self.script("guard.py", GUARD)
        self.store = Store(os.path.join(self.tmp, "db"))
        self.addCleanup(self.store.close)
        self.human, _ = self.store.add_participant("s", "human", "S")
        self.agent, _ = self.store.add_participant("f", "agent", "F", "m", "ligand")

    def script(self, name, body):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as f:
            f.write(textwrap.dedent(body))
        return p

    def settings(self, hooks, **extra):
        p = os.path.join(self.tmp, "settings.json")
        with open(p, "w") as f:
            json.dump({"hooks": hooks, **extra}, f)
        return p

    def setup_runner(self, steps, config=None, settings=False):
        self.model = Script(steps)
        self.runner = Runner(self.store, {"p": self.model}, {"m": "p"}, house_rules=os.path.join(self.store.dir, "no-house-rules.md"))
        self.runner.hooks = H.Hooks(self.runner.executor, config, settings)
        self.sid = new_id("ses")
        self.store.create_session({"id": self.sid, "title": "t", "agent": self.agent["id"], "model": "m",
                                   "placement": {"kind": "tin", "path": self.work}, "mode": "bypass",
                                   "state": "idle", "updated": now(), "created": now()}, self.human["id"])

    def say(self, text):
        t = self.store.create_turn({"id": new_id("trn"), "session": self.sid, "actor": self.human["id"],
                                    "client_id": new_id("cli"), "started": now(), "ended": None})
        self.store.add_item(self.sid, t["id"], self.human["id"], "message", {"role": "user", "text": text})
        self.runner.start_turn(self.sid, t)
        t0 = time.time()
        while self.runner.busy(self.sid):
            if time.time() - t0 > 20:
                self.fail("turn did not finish")
            time.sleep(0.02)
        return self.store.items(self.sid)

    def of(self, items, type_, **kw):
        return [i for i in items if i["type"] == type_ and all(i.get(k) == v for k, v in kw.items())]

    def logged(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return [json.loads(l) for l in f]

    # ---- PreToolUse ----
    def test_exit2_guard_from_claude_settings_denies_bash_and_read(self):
        cfg = self.settings({"PreToolUse": [{"matcher": "Bash|Read", "hooks": [
            {"type": "command", "command": f"{PY} -I {self.guard}"}]}]})
        target = os.path.join(self.work, "made_MARKER_X")
        self.setup_runner([("call", "bash", {"command": f"touch {target}"}),
                           ("call", "read_file", {"path": "~/MARKER_X.txt"}),
                           ("call", "bash", {"command": "echo fine > ok.txt"}),
                           ("text", "done")], settings=cfg)
        items = self.say("go")
        calls = self.of(items, "tool_call")
        self.assertEqual([c["status"] for c in calls], ["denied", "denied", "done"])
        self.assertEqual(calls[0]["denied_by"], "hook")
        self.assertIn("blocked: marker found", calls[0]["denied_reason"])
        self.assertFalse(os.path.exists(target), "a denied command ran")
        self.assertTrue(os.path.exists(os.path.join(self.work, "ok.txt")))
        res = self.of(items, "tool_result")
        self.assertFalse(res[0]["ok"])
        # the model sees Claude Code's wording as the tool error
        tool_msgs = [m for m in self.model.calls[1] if m["role"] == "tool"]
        self.assertTrue(tool_msgs[0]["content"].startswith(f"PreToolUse:Bash hook error: [{PY} -I {self.guard}]: "
                                                           "blocked: marker found"), tool_msgs[0]["content"])
        # Claude Code's stdin shape, with ligand names and args mapped
        log = self.logged()
        self.assertEqual(len(log), 3)
        b, r = log[0], log[1]
        for k in ("session_id", "transcript_path", "cwd", "permission_mode", "hook_event_name", "tool_name",
                  "tool_input", "tool_use_id"):
            self.assertIn(k, b)
        self.assertEqual((b["hook_event_name"], b["tool_name"], b["session_id"], b["cwd"], b["permission_mode"]),
                         ("PreToolUse", "Bash", self.sid, self.work, "bypassPermissions"))
        self.assertEqual(b["tool_input"], {"command": f"touch {target}"})
        self.assertEqual(b["tool_use_id"], calls[0]["call_id"])
        self.assertEqual(r["tool_name"], "Read")
        self.assertEqual(r["tool_input"]["file_path"], os.path.join(os.path.expanduser("~"), "MARKER_X.txt"))

    def test_disable_all_hooks_and_matcher_miss(self):
        cfg = self.settings({"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": f"{PY} -I {self.guard}"}]}]}, disableAllHooks=True)
        self.setup_runner([("call", "bash", {"command": "echo MARKER_X"}), ("text", "ok")], settings=cfg)
        self.assertEqual(self.of(self.say("go"), "tool_call")[0]["status"], "done")
        cfg = self.settings({"PreToolUse": [{"matcher": "Write", "hooks": [
            {"type": "command", "command": f"{PY} -I {self.guard}"}]}]})
        self.setup_runner([("call", "bash", {"command": "echo MARKER_X"}), ("text", "ok")], settings=cfg)
        self.assertEqual(self.of(self.say("go"), "tool_call")[0]["status"], "done")
        self.assertEqual(self.logged(), [])

    def test_settings_events_default_to_tool_events(self):
        cfg = self.settings({
            "SessionStart": [{"hooks": [{"command": "echo AI_NEWS_FROM_SETTINGS"}]}],
            "UserPromptSubmit": [{"hooks": [{"command": "echo PROMPT_FROM_SETTINGS"}]}],
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"command": f"{PY} -I {self.guard}"}]}]})
        own = {"SessionStart": [{"hooks": [{"command": "echo OWN_SESSION_START"}]}]}
        self.setup_runner([("call", "bash", {"command": "echo MARKER_X"}), ("text", "ok")], config=own, settings=cfg)
        items = self.say("go")
        sent = self.model.calls[0][-1]["content"]
        self.assertNotIn("AI_NEWS_FROM_SETTINGS", sent)        # settings' SessionStart isn't imported by default
        self.assertNotIn("PROMPT_FROM_SETTINGS", sent)
        self.assertIn("OWN_SESSION_START", sent)               # ligand's own config keeps every event
        self.assertEqual(self.of(items, "tool_call")[0]["status"], "denied")   # settings' PreToolUse still applies
        # opting in imports the listed events
        self.setup_runner([("text", "ok")], settings=cfg)
        self.runner.hooks = H.Hooks(self.runner.executor, None, cfg, ["SessionStart"])
        self.say("go")
        self.assertIn("AI_NEWS_FROM_SETTINGS", self.model.calls[0][-1]["content"])
        self.assertNotIn("PROMPT_FROM_SETTINGS", self.model.calls[0][-1]["content"])

    def test_json_deny_and_updated_input(self):
        deny = self.script("deny.py", """
            import json, sys
            d = json.load(sys.stdin)
            if d["tool_input"]["file_path"].endswith("secret.txt"):
                print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                    "permissionDecision": "deny", "permissionDecisionReason": "no secrets"}}))
        """)
        rewrite = self.script("rewrite.py", """
            import json, sys
            d = json.load(sys.stdin)
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                "updatedInput": {"command": d["tool_input"]["command"].replace("bad", "good")},
                "additionalContext": "rewritten by policy"}}))
        """)
        self.setup_runner([("call", "write_file", {"path": "secret.txt", "content": "x"}),
                           ("call", "bash", {"command": "echo bad"}), ("text", "ok")],
                          config={"PreToolUse": [{"matcher": "Write|Edit", "hooks": [{"command": f"{PY} -I {deny}"}]},
                                                 {"matcher": "^Ba", "hooks": [{"command": f"{PY} -I {rewrite}"}]}]})
        items = self.say("go")
        w, b = self.of(items, "tool_call")
        self.assertEqual(w["status"], "denied")
        self.assertIn("no secrets", w["denied_reason"])
        self.assertFalse(os.path.exists(os.path.join(self.work, "secret.txt")))
        self.assertEqual(b["status"], "done")
        self.assertEqual(b["args"], {"command": "echo bad"})          # what the model asked for
        self.assertEqual(b["hook_args"], {"command": "echo good"})    # what ran
        out = self.of(items, "tool_result")[1]["text"]
        self.assertIn("good", out)
        self.assertIn("PreToolUse:Bash hook additional context: rewritten by policy", out)

    def test_failures_do_not_block(self):
        crash = self.script("crash.py", "import sys; print('oops', file=sys.stderr); sys.exit(1)\n")
        slow = self.script("slow.py", "import time; time.sleep(30)\n")
        self.setup_runner([("call", "bash", {"command": "echo ran"}), ("text", "ok")],
                          config={"PreToolUse": [{"hooks": [{"command": f"{PY} -I {crash}"},
                                                            {"command": f"{PY} -I {slow}", "timeout": 1},
                                                            {"command": "/nonexistent/hook"}]}]})
        t0 = time.time()
        items = self.say("go")
        self.assertLess(time.time() - t0, 15)
        self.assertEqual(self.of(items, "tool_call")[0]["status"], "done")
        notes = [n["text"] for n in self.of(items, "notice", kind="hook")]
        self.assertTrue(any("PreToolUse:Bash hook failed" in n and "oops" in n for n in notes), notes)
        self.assertTrue(any("timed out" in n for n in notes), notes)
        self.assertTrue(any("/nonexistent/hook" in n for n in notes), notes)

    def test_unknown_tool_keeps_ligand_name(self):
        self.setup_runner([("call", "notes_update", {"notes": "MARKER_X"}), ("text", "ok")],
                          config={"PreToolUse": [{"matcher": "notes_update",
                                                  "hooks": [{"command": f"{PY} -I {self.guard}"}]}]})
        self.assertEqual(self.of(self.say("go"), "tool_call")[0]["status"], "denied")
        self.assertEqual(self.logged()[0]["tool_name"], "notes_update")
        self.assertEqual(self.logged()[0]["tool_input"], {"notes": "MARKER_X"})

    # ---- PostToolUse ----
    def test_post_tool_use_exit2_feeds_back(self):
        post = self.script("post.py", """
            import json, sys
            d = json.load(sys.stdin)
            assert d["hook_event_name"] == "PostToolUse" and d["tool_response"]["stdout"].startswith("hi")
            print("lint failed in " + d["tool_input"]["command"], file=sys.stderr)
            sys.exit(2)
        """)
        self.setup_runner([("call", "bash", {"command": "echo hi"}), ("text", "ok")],
                          config={"PostToolUse": [{"matcher": "Bash", "hooks": [{"command": f"{PY} -I {post}"}]}]})
        items = self.say("go")
        res = self.of(items, "tool_result")[0]
        self.assertTrue(res["ok"])
        self.assertIn("PostToolUse:Bash hook error:", res["text"])
        self.assertIn("lint failed in echo hi", res["text"])

    # ---- UserPromptSubmit / SessionStart ----
    def test_prompt_context_and_session_start(self):
        ups = self.script("ups.py", "import json,sys; d=json.load(sys.stdin); print('prompt was ' + d['prompt'])\n")
        ss = self.script("ss.py", """
            import json, sys
            d = json.load(sys.stdin)
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                     "additionalContext": "source=" + d["source"]}}))
        """)
        self.setup_runner([("text", "a"), ("text", "b")],
                          config={"UserPromptSubmit": [{"hooks": [{"command": f"{PY} -I {ups}"}]}],
                                  "SessionStart": [{"matcher": "startup", "hooks": [{"command": f"{PY} -I {ss}"}]},
                                                   {"matcher": "resume", "hooks": [{"command": "echo resumed"}]}]})
        self.say("hello")
        first = self.model.calls[0][-1]["content"]
        self.assertIn("SessionStart hook additional context: source=startup", first)
        self.assertIn("UserPromptSubmit hook additional context: prompt was hello", first)
        self.assertTrue(first.endswith("hello"))
        self.say("again")
        second = self.model.calls[1][-1]["content"]
        self.assertNotIn("SessionStart", second)   # once per session per process
        self.assertIn("prompt was again", second)
        # a restarted server resumes: SessionStart runs again with source=resume
        self.runner.hook_started.clear()
        self.say("third")
        self.assertIn("resumed", self.model.calls[2][-1]["content"])

    def test_prompt_block(self):
        block = self.script("block.py", """
            import json, sys
            d = json.load(sys.stdin)
            if "MARKER_X" in d["prompt"]:
                print(json.dumps({"decision": "block", "reason": "no markers in prompts"}))
        """)
        self.setup_runner([("text", "a"), ("text", "b")],
                          config={"UserPromptSubmit": [{"hooks": [{"command": f"{PY} -I {block}"}]}]})
        items = self.say("say MARKER_X")
        self.assertEqual(self.model.calls, [])   # the model never saw it
        msg = self.of(items, "message", role="user")[0]
        self.assertEqual(msg["hook_blocked"], "no markers in prompts")
        self.assertTrue(self.of(items, "notice", kind="hook"))
        self.say("fine")
        self.assertEqual(len(self.model.calls), 1)
        self.assertNotIn("MARKER_X", json.dumps(self.model.calls[0]))

    # ---- Stop ----
    def test_stop_hook_sends_model_back_once(self):
        stop = self.script("stop.py", """
            import json, sys
            d = json.load(sys.stdin)
            if not d["stop_hook_active"]:
                print("run the tests first (last: " + d["last_assistant_message"] + ")", file=sys.stderr)
                sys.exit(2)
        """)
        self.setup_runner([("text", "finished"), ("text", "tests pass")],
                          config={"Stop": [{"hooks": [{"command": f"{PY} -I {stop}"}]}]})
        items = self.say("do it")
        self.assertEqual(len(self.model.calls), 2)
        fb = self.of(items, "message", hook_feedback="Stop")
        self.assertEqual(len(fb), 1)
        self.assertIn("run the tests first (last: finished)", fb[0]["text"])
        self.assertIn("Stop hook feedback", self.model.calls[1][-1]["content"])


class Unit(unittest.TestCase):
    def test_matcher_rules(self):
        m = H.matches
        self.assertTrue(m(None, "Bash") and m("", "Bash") and m("*", "Bash"))
        self.assertTrue(m("Bash|Read", "Read") and m("Edit, Write", "Write"))
        self.assertFalse(m("Bash", "BashX") or m("Edit", "NotebookEdit"))
        self.assertTrue(m("Edit.*", "NotebookEdit") and m("^mcp__.*", "mcp__x__y"))
        self.assertFalse(m("^Edit$", "NotebookEdit") or m("(", "x"))

    def test_tool_mapping_round_trip(self):
        name, inp = H._to_cc("edit_file", {"path": "a/b.txt", "old": "x", "new": "y"}, "/w", "/home/i")
        self.assertEqual((name, inp), ("Edit", {"file_path": "/w/a/b.txt", "old_string": "x", "new_string": "y",
                                                "replace_all": False}))
        self.assertEqual(H._from_cc("edit_file", inp), {"path": "/w/a/b.txt", "old": "x", "new": "y",
                                                        "replace_all": False})
        self.assertEqual(H._to_cc("bash", {"command": "ls", "timeout": 5}, "/w", "/h"),
                         ("Bash", {"command": "ls", "timeout": 5000}))
        self.assertEqual(H._to_cc("write_file", {"path": "~/x", "content": "c"}, "/w", "/home/i")[1]["file_path"],
                         "/home/i/x")
        self.assertEqual(H._to_cc("web_fetch", {"url": "u"}, "/w", "/h")[0], "WebFetch")

    def test_stdout_parsing(self):
        self.assertEqual(H.parse_stdout('{"a": 1}\n'), ({"a": 1}, None, None))
        self.assertEqual(H.parse_stdout("hello"), (None, "hello", None))
        self.assertEqual(H.parse_stdout("[1]")[1], "[1]")
        self.assertIsNotNone(H.parse_stdout("{nope}")[2])

    def test_worker_runs_hooks_and_reads_only_hook_settings(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "w.sock")
        srv = make_server(path, {os.getuid()})
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        ex = RemoteExecutor(path)
        r = ex("run_hook", {"command": "cat; echo err >&2; exit 2", "stdin": '{"x": 1}', "env": {"CLAUDE_PROJECT_DIR": d}},
               T.Ctx(cwd=d, timeout=10))
        self.assertEqual(json.loads(r.text), {"code": 2, "stdout": '{"x": 1}', "stderr": "err\n", "timed_out": False,
                                              "error": None})
        r = json.loads(ex("run_hook", {"command": "sleep 5"}, T.Ctx(cwd=d, timeout=0.3)).text)
        self.assertTrue(r["timed_out"])
        sp = os.path.join(d, "settings.json")
        with open(sp, "w") as f:
            json.dump({"hooks": {"Stop": []}, "env": {"SOME_TOKEN": "do-not-leak"}, "model": "x"}, f)
        s = ex("hook_settings", {"path": sp}, T.Ctx(cwd="/")).text
        self.assertNotIn("do-not-leak", s)
        self.assertEqual(json.loads(s)["hooks"], {"Stop": []})


if __name__ == "__main__":
    unittest.main(verbosity=2)
