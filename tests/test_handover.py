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
        self.user_config({"handover_enabled": True})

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

    def test_fork_is_not_a_handover(self):
        for call in [("mcp__ccd_session__hand_off_to_session", {}, "Handed off to local_abc", False),
                     (SS, {"initiation": "user_asked", "context": "fork"}, STARTED, False),
                     ("Agent", {"prompt": "handover: x", "subagent_type": "Explore"}, "listed", False),
                     ("Agent", {"prompt": "handover: x"}, "I could not start a session", False)]:
            self.assert_blocked(self.stop(self.build(calls=[call])))

    def test_user_must_opt_in_and_can_leave(self):
        p = self.build()
        self.assertEqual(self.stop(p, env={"CONTEXT_GUARD_HANDOFF": "0"}), "")
        self.user_config({})
        self.assertEqual(self.stop(p), "")
        self.assert_blocked(self.stop(p, env={"CONTEXT_GUARD_HANDOFF": "200000"}))
        self.user_config({"handover_enabled": True})
        open(os.path.join(self.proj, ".claude", "ctxguard.override"), "w").close()
        self.assertEqual(self.stop(p), "")

    def remind(self, path, env=None):
        return json.loads(self.run_hook(path, env=env))

    def text_of(self, out):
        return out["hookSpecificOutput"]["additionalContext"]

    def test_override_and_done_stop_the_order(self):
        self.assertIn("This is an order", self.text_of(self.remind(self.build())))
        done = self.text_of(self.remind(self.build(calls=[(SS, {}, STARTED, False)])))
        self.assertIn("is recorded", done)
        self.assertNotIn("This is an order", done)
        agent = ("Agent", {"prompt": "handover: x"}, "Async agent launched", False)
        launched = self.text_of(self.remind(self.build(calls=[agent])))
        self.assertIn("do not launch a second one", launched)
        self.assertNotIn("This is an order", launched)
        open(os.path.join(self.proj, ".claude", "ctxguard.override"), "w").close()
        self.assertNotIn("This is an order", self.text_of(self.remind(self.build())))

    def test_optin_note_is_for_the_user_only(self):
        self.user_config({})
        out = self.remind(self.build())
        self.assertIn("only you can turn it on", out["systemMessage"])
        for word in ("handover", "ctxguard.json", "config invalid"):
            self.assertNotIn(word, self.text_of(out))

    def test_compact_boundary_cancels_small_limit(self):
        p = self.build(calls=[(SS, {}, STARTED, False)])
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n")
            fh.write(json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 260000}}}) + "\n")
        self.assert_blocked(self.stop(p))

    def test_busy_target_and_off_words(self):
        queued = '{"success":true,"message":"that session is holding it (a turn is in progress there)"}'
        call = ("SendMessage", {"to": "local_abc", "message": "handover: go"}, queued, False)
        self.assertEqual(self.stop(self.build(calls=[call])), "")
        for word in ("disabled", "none", "never"):
            self.assertEqual(self.stop(self.build(), env={"CONTEXT_GUARD_HANDOFF": word}), "")

    def test_unattended_is_never_ordered(self):
        for first, env in [("<scheduled-task>go", None), ("hi", {"CTXGUARD_UNATTENDED": "1"})]:
            # build() reuses one path, so build right before each run
            self.assertNotIn("This is an order", self.text_of(self.remind(self.build(first=first), env=env)))

    def test_more_off_values_and_failed_send(self):
        for value in ("-1", "0.0", "disable", "n"):
            self.assertEqual(self.stop(self.build(), env={"CONTEXT_GUARD_HANDOFF": value}), "", value)
        failed = '{"success":false,"message":"that session is holding it"}'
        call = ("SendMessage", {"to": "local_abc", "message": "handover: go"}, failed, False)
        self.assert_blocked(self.stop(self.build(calls=[call])))

    def test_block_output_carries_the_optin_note(self):
        self.user_config({"block_enabled": True})
        out = self.remind(self.build(600000))
        self.assertEqual(out["decision"], "block")
        self.assertIn("only you can turn it on", out["systemMessage"])

    def test_old_handover_does_not_survive_compaction(self):
        p = self.build(calls=[(SS, {}, STARTED, False)])
        with open(p, "a", encoding="utf-8") as fh:
            for n in (40000, 260000):
                fh.write(json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": n}}}) + "\n")
        self.assert_blocked(self.stop(p))

    def test_sidechain_usage_and_half_written_line(self):
        p = self.build(100000)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"isSidechain": True, "message": {"usage": {"input_tokens": 900000}}}) + "\n")
        self.assertEqual(self.stop(p), "")
        p = self.build(junk=0)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write('{"half')
        self.assert_blocked(self.stop(p))

    def test_meta_line_before_scheduled_prompt(self):
        p = self.build(first="<scheduled-task>go")
        text = open(p, encoding="utf-8").read()
        meta = json.dumps({"type": "user", "isMeta": True, "message": {"content": "note"}})
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(meta + "\n" + text)
        self.assertEqual(self.stop(p), "")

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
