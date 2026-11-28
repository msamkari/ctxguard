import json
import os
import unittest

from test_ctxguard import Base, iso

SS = "mcp__ccd_session__start_session"
STARTED = 'Started session "x" (session_id: local_abc, name: x). It runs on its own'
DELIVERED = '{"success":true,"message":"Message delivered to session local_abc"}'


class TestHandover(Base):
    def setUp(self):
        super().setUp()
        self.config({"handover": 200000})

    def build(self, tokens=250000, calls=(), first="hi", junk=0):
        p = os.path.join(self.tmp.name, "h.jsonl")
        rows = [{"type": "user", "timestamp": iso(0.1), "message": {"content": first}},
                {"type": "assistant", "message": {"usage": {"input_tokens": tokens}}}]
        for i, (name, inp, result, err) in enumerate(calls):
            rows.append({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t%d" % i, "name": name, "input": inp}]}})
            rows.append({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t%d" % i, "is_error": err, "content": result}]}})
        with open(p, "w", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(r) + "\n" for r in rows) + "{broken\n" * junk)
        return p

    def stop(self, path, active=False, env=None):
        payload = json.dumps({"hook_event_name": "Stop", "transcript_path": path, "session_id": "s1",
                              "cwd": self.proj, "stop_hook_active": active})
        return self.run_hook(path, stdin=payload, env=env)

    def assert_blocked(self, out):
        self.assertEqual(json.loads(out)["decision"], "block")

    def test_under_limit(self):
        self.assertEqual(self.stop(self.build(150000)), "")

    def test_over_limit_blocks_once(self):
        p = self.build()
        self.assert_blocked(self.stop(p))
        self.assertEqual(self.stop(p, active=True), "")

    def test_started_continuation_passes(self):
        for call in [(SS, {"initiation": "user_asked"}, STARTED, False),
                     (SS, {"proposal_id": "task_1"}, STARTED, False),
                     ("mcp__ccd_session__hand_off_to_session", {}, "Handed off to local_abc", False),
                     ("SendMessage", {"to": "local_abc", "message": "handover: go"}, DELIVERED, False),
                     ("Agent", {"prompt": "تسليم: continue"}, "launched", False)]:
            self.assertEqual(self.stop(self.build(calls=[call])), "", call[0])

    def test_not_started_blocks(self):
        for call in [(SS, {"initiation": "own_initiative"}, 'Proposed "x" (task_id: task_1). nothing runs', False),
                     (SS, {"initiation": "offer"}, "No card was shown: do the task in this session", False),
                     (SS, {"initiation": "offer"}, "The user did not answer the card. The offer is closed", False),
                     (SS, {"initiation": "user_asked"}, "nothing was started", True),
                     ("SendMessage", {"to": "local_abc", "message": "read handover.md"}, DELIVERED, False),
                     ("SendMessage", {"to": "local_abc", "message": "handover: go"}, '{"success":false}', False),
                     ("Agent", {"prompt": "Read MDs/" + "HAND" + "OVER.md first"}, "done", False),
                     ("Agent", {"prompt": "handover: x", "subagent_type": "fork"}, "ok", False)]:
            self.assert_blocked(self.stop(self.build(calls=[call])))

    def test_advisor_turn_is_not_double_counted(self):
        p = os.path.join(self.tmp.name, "a.jsonl")
        usage = {"input_tokens": 370000, "iterations": [
            {"type": "message", "input_tokens": 180000},
            {"type": "advisor_message", "input_tokens": 185000},
            {"type": "message", "input_tokens": 188000}]}
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "timestamp": iso(0.1), "message": {"content": "hi"}}) + "\n")
            fh.write(json.dumps({"type": "assistant", "message": {"usage": usage}}) + "\n")
        self.assertEqual(self.stop(p), "")
        self.assertIn("188k", self.ctx(self.run_hook(p)))

    def test_no_key_is_old_behaviour(self):
        self.config({})
        p = self.build(400000)
        self.assertEqual(self.stop(p), "")
        self.assertIn("STRONG RULE", self.ctx(self.run_hook(p)))

    def test_damaged_passes_with_warning(self):
        self.assertIn("systemMessage", self.stop(self.build(junk=5)))

    def test_unattended_never_blocked(self):
        self.assertEqual(self.stop(self.build(first="<scheduled-task name=\"x\">go")), "")
        self.assertEqual(self.stop(self.build(), env={"CTXGUARD_UNATTENDED": "1"}), "")

    def test_floor_and_order_text(self):
        self.config({"handover": 5})
        p = self.build()
        self.assertEqual(self.stop(p), "")
        self.config({"handover": 200000})
        self.assertIn("Handover limit", self.ctx(self.run_hook(p, sid="s2")))


if __name__ == "__main__":
    unittest.main()
