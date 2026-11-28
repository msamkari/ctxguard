import json
import os
import unittest

from test_ctxguard import Base, iso

SS = "mcp__ccd_session__start_session"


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
        for call in [(SS, {"initiation": "user_asked"}, "Started local_abc", False),
                     ("mcp__ccd_session__hand_off_to_session", {}, "Handed off", False),
                     ("SendMessage", {"to": "local_abc", "message": "handover: go"}, "sent", False),
                     ("Agent", {"prompt": "تسليم: continue"}, "done", False)]:
            self.assertEqual(self.stop(self.build(calls=[call])), "", call[0])

    def test_not_started_blocks(self):
        for call in [(SS, {"initiation": "own_initiative"}, "Card shown", False),
                     (SS, {"initiation": "offer"}, "The user chose Do it here", False),
                     (SS, {"initiation": "user_asked"}, "boom", True),
                     ("SendMessage", {"to": "local_abc", "message": "hi"}, "sent", False),
                     ("Agent", {"prompt": "handover", "subagent_type": "fork"}, "ok", False)]:
            self.assert_blocked(self.stop(self.build(calls=[call])))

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
