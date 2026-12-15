"""Unit and concurrency tests for scripts/swarm_board.py (stdlib only)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import swarm_board  # noqa: E402


class SwarmBoardTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.swarm_home = Path(self.tmp.name) / "swarms"
        self.swarm_dir = self.swarm_home / "test-swarm"
        self.board = swarm_board.SwarmBoard(self.swarm_dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_init_and_idempotency(self) -> None:
        res1 = self.board.init("test-swarm", title="Auth refactor", workdir=self.tmp.name)
        self.assertEqual(res1["status"], "initialized")
        self.assertEqual(res1["swarm_id"], "test-swarm")
        self.assertEqual(res1["title"], "Auth refactor")
        self.assertTrue((self.swarm_dir / "swarm.json").exists())
        self.assertTrue((self.swarm_dir / "members.json").exists())
        self.assertTrue((self.swarm_dir / "board.jsonl").exists())

        res2 = self.board.init("test-swarm", title="Ignored")
        self.assertEqual(res2["status"], "already_initialized")
        self.assertEqual(res2["title"], "Auth refactor")

        upd = self.board.set_title("Auth refactor v2")
        self.assertEqual(upd["title"], "Auth refactor v2")

        with self.assertRaises(ValueError):
            swarm_board.get_swarm_dir("../escape")

    def test_add_workers_pools_and_validation(self) -> None:
        self.board.init("test-swarm", title="Multi-slice")

        single = self.board.add(
            "api",
            "Own src/api.py only.",
            workspace="share",
        )
        self.assertEqual(single["added"], ["api"])
        self.assertEqual(single["brief_seqs"], [1])

        pool = self.board.add(
            "worker",
            "Run lint slice.",
            n=2,
            workspace="inherit",
        )
        self.assertEqual(pool["added"], ["worker-1", "worker-2"])
        self.assertEqual(pool["brief_seqs"], [2, 3])

        sharded = self.board.add(
            "audit",
            "Audit assigned package.",
            tasks=["pkg/auth", "pkg/billing"],
        )
        self.assertEqual(sharded["added"], ["audit-1", "audit-2"])
        self.assertEqual(len(sharded["brief_seqs"]), 2)

        # Duplicate and reserved names rejected
        with self.assertRaises(ValueError):
            self.board.add("api", "Duplicate worker")
        with self.assertRaises(ValueError):
            self.board.add("coordinator", "Reserved")
        with self.assertRaises(ValueError):
            self.board.add("all", "Reserved")
        with self.assertRaises(ValueError):
            self.board.add("bad name!", "Invalid chars")

    def test_post_read_mentions_and_cursors(self) -> None:
        self.board.init("test-swarm")
        self.board.add("api", "Own api/")
        self.board.add("worker", "Pool work", n=2)
        self.board.add("verifier", "Verify slices", role="verifier")

        # Direct @name mention wakes only api
        p1 = self.board.post("coordinator", "@api please expose /health")
        self.assertIn("api", p1["woken"])
        self.assertNotIn("verifier", p1["woken"])

        # Group prefix @worker wakes both worker-1 and worker-2
        p2 = self.board.post("coordinator", "@worker sync schema")
        self.assertIn("worker-1", p2["woken"])
        self.assertIn("worker-2", p2["woken"])

        # @#main warning
        p3 = self.board.post("api", "@#main should warn and wake nobody")
        self.assertIn("warning", p3)

        # Read with --since and cursor advancement
        r1 = self.board.read(agent="verifier", since=0)
        self.assertEqual(len(r1["messages"]), r1["head"])
        st = self.board.status()
        verifier_row = next(m for m in st["members"] if m["name"] == "verifier")
        self.assertEqual(verifier_row["last_read_seq"], r1["head"])
        self.assertEqual(verifier_row["unread"], 0)

        # Exact seqs lookup
        r_seqs = self.board.read(seqs=[p1["seq"], p2["seq"]])
        self.assertEqual([m["seq"] for m in r_seqs["messages"]], [p1["seq"], p2["seq"]])

        # --no-advance preserves cursor
        self.board.post("api", "follow-up note")
        self.board.read(agent="verifier", since=0, advance_cursor=False)
        st2 = self.board.status()
        verifier_row2 = next(m for m in st2["members"] if m["name"] == "verifier")
        self.assertEqual(verifier_row2["unread"], 1)

    def test_channels_isolation_and_archive(self) -> None:
        self.board.init("test-swarm")
        c = self.board.channel_op("create", channel="backend", topic="API & DB")
        self.assertEqual(c["status"], "created")

        self.board.add("api", "Work in #backend", channels=["backend"])
        self.board.add("ui", "Work in main")

        # Post in #backend without tagging ui -> ui must NOT see it, coordinator MUST see it
        p_be = self.board.post("api", "DB migration ready", channel="backend")
        ui_view = self.board.read(agent="ui", since=0)
        ui_seqs = {m["seq"] for m in ui_view["messages"]}
        self.assertNotIn(p_be["seq"], ui_seqs)

        coord_view = self.board.read(agent="coordinator", since=0)
        coord_seqs = {m["seq"] for m in coord_view["messages"]}
        self.assertIn(p_be["seq"], coord_seqs)

        # Subscribe ui -> sees #backend posts after subscribing; @#backend wakes subscribers
        self.board.channel_op("subscribe", channel="backend", member_name="ui")
        p_wake = self.board.post("coordinator", "@#backend deploy freeze", channel="backend")
        self.assertIn("api", p_wake["woken"])
        self.assertIn("ui", p_wake["woken"])

        # Unsubscribe and archive
        self.board.channel_op("unsubscribe", channel="backend", member_name="ui")
        arch = self.board.channel_op("archive", channel="backend")
        self.assertEqual(arch["status"], "archived")

        with self.assertRaises(ValueError):
            self.board.post("api", "Cannot post to archived channel", channel="backend")

        listed = self.board.channel_op("list")
        self.assertEqual(len(listed["channels"]), 1)
        self.assertTrue(listed["channels"][0]["archived"])

    def test_stall_check_all_causes_and_dormancy(self) -> None:
        self.board.init("test-swarm")

        # No workers yet -> dormant
        sc0 = self.board.stall_check()
        self.assertFalse(sc0["stalled"])
        self.assertTrue(sc0["dormant"])
        self.assertEqual(sc0["reason"], "no_active_workers")

        self.board.add("api", "Implement endpoint")
        # Worker is working -> not stalled
        sc1 = self.board.stall_check()
        self.assertFalse(sc1["stalled"])
        self.assertEqual(sc1["reason"], "members_working")

        # Cause A1: unaddressed result while everyone waits
        self.board.read(agent="coordinator", since=0)
        self.board.post("api", "Finished endpoint without tagging anyone")
        self.board.set_state("coordinator", "waiting")
        self.board.set_state("api", "waiting")
        sc2 = self.board.stall_check()
        self.assertTrue(sc2["stalled"])
        self.assertEqual(sc2["cause"], "unaddressed_result")
        self.assertEqual(sc2["target"], "coordinator")

        # Cause A2: coordinator_unread (worker tagged @coordinator, coordinator hasn't read)
        self.board.read(agent="coordinator", since=0)
        self.board.post("api", "@coordinator [done] ready for merge")
        sc3 = self.board.stall_check()
        self.assertTrue(sc3["stalled"])
        self.assertEqual(sc3["cause"], "coordinator_unread")
        self.assertEqual(sc3["target"], "coordinator")

        # Cause B: unanswered_mention (coordinator mentions @api, both wait, api never posted after)
        self.board.read(agent="coordinator", since=0)
        self.board.post("coordinator", "@api please add a timeout test")
        sc4 = self.board.stall_check()
        self.assertTrue(sc4["stalled"])
        self.assertEqual(sc4["cause"], "unanswered_mention")
        self.assertEqual(sc4["target"], "api")

        # Cause C: all_waiting deadlock (api replies to coordinator, coordinator reads it, both wait)
        self.board.post("api", "@coordinator added timeout test")
        self.board.read(agent="coordinator", since=0)
        sc5 = self.board.stall_check()
        self.assertTrue(sc5["stalled"])
        self.assertEqual(sc5["cause"], "all_waiting")
        self.assertEqual(sc5["target"], "coordinator")

        # Dormancy on unaddressed coordinator [done]
        self.board.post("coordinator", "[done] All slices integrated and verified.")
        sc6 = self.board.stall_check()
        self.assertFalse(sc6["stalled"])
        self.assertTrue(sc6["dormant"])
        self.assertEqual(sc6["reason"], "coordinator_done")

    def test_kill_helper_ownership_and_orphans(self) -> None:
        self.board.init("test-swarm")
        self.board.add("lead", "Own module A")
        self.board.add("other", "Own module B")
        self.board.add("helper", "Assist lead", added_by="lead")

        # `other` cannot kill `helper`
        with self.assertRaises(PermissionError):
            self.board.kill("helper", by="other")

        # Killing `lead` reports orphaned `helper`
        res = self.board.kill("lead", by="coordinator")
        self.assertEqual(res["killed"], ["lead"])
        self.assertEqual(res["orphaned_helpers"], ["helper"])

        # Killed member cannot post or be revived or re-added
        with self.assertRaises(ValueError):
            self.board.post("lead", "Ghost post")
        with self.assertRaises(ValueError):
            self.board.add("lead", "Re-add killed name")

        # Coordinator cleans up orphan
        res2 = self.board.kill("helper", by="coordinator")
        self.assertEqual(res2["killed"], ["helper"])

    def test_wait_and_plan(self) -> None:
        self.board.init("test-swarm")
        self.board.add("worker", "Wait test")

        # Plan empty -> set -> read
        self.assertEqual(self.board.plan(None)["status"], "empty")
        plan_doc = {"goal": {"title": "Test"}, "tasks": {"worker": "Verify"}}
        self.board.plan(plan_doc)
        self.assertEqual(self.board.plan(None)["plan"], plan_doc)

        # Wait times out when no matching post exists
        head = self.board.status()["head"]
        w_timeout = self.board.wait("worker", since=head, timeout=0.05, poll_interval=0.02)
        self.assertFalse(w_timeout["woken"])
        self.assertTrue(w_timeout["timed_out"])

        # Wait wakes immediately when a mention arrives from another thread
        def _poster() -> None:
            self.board.post("coordinator", "@worker wake up now")

        t = threading.Thread(target=_poster)
        t.start()
        w_ok = self.board.wait("worker", since=head, timeout=2.0, poll_interval=0.02)
        t.join(timeout=2.0)
        self.assertTrue(w_ok["woken"])
        self.assertEqual(len(w_ok["triggered_seqs"]), 1)

    def test_atomic_locking_stale_recovery_and_concurrency(self) -> None:
        self.board.init("test-swarm")
        self.board.add("w", "Concurrent poster", n=4)

        # Simulate stale lock left by a non-existent PID
        self.board.lock_path.write_text(
            json.dumps({"pid": 99999999, "token": "dead:token", "at": "2020-01-01T00:00:00Z"}),
            encoding="utf-8",
        )
        res = self.board.post("w-1", "Recovered stale lock")
        self.assertEqual(res["status"], "posted")
        self.assertFalse(self.board.lock_path.exists())

        # Concurrent multi-threaded posts: 4 threads x 15 posts = 60 posts
        errors: list[Exception] = []
        posted_seqs: list[int] = []
        seq_guard = threading.Lock()

        def _spam(worker_name: str) -> None:
            try:
                for i in range(15):
                    out = self.board.post(worker_name, f"msg-{worker_name}-{i}")
                    with seq_guard:
                        posted_seqs.append(out["seq"])
            except Exception as exc:
                with seq_guard:
                    errors.append(exc)

        threads = [threading.Thread(target=_spam, args=(f"w-{k}",)) for k in range(1, 5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)

        self.assertEqual(errors, [])
        self.assertEqual(len(posted_seqs), 60)
        self.assertEqual(len(set(posted_seqs)), 60)  # Strictly unique monotonic seqs

        # Board JSONL must parse cleanly with contiguous sequences 1..head
        all_msgs = self.board.read(since=0, limit=0)["messages"]
        seqs = [m["seq"] for m in all_msgs]
        self.assertEqual(seqs, list(range(1, len(all_msgs) + 1)))
        self.assertFalse(self.board.lock_path.exists())

    def test_cli_end_to_end(self) -> None:
        env = dict(os.environ)
        env["SWARM_HOME"] = str(self.swarm_home)
        cli = [sys.executable, str(SCRIPTS_DIR / "swarm_board.py")]

        def _run(*args: str) -> dict:
            proc = subprocess.run(
                [*cli, *args],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            return json.loads(proc.stdout)

        init_out = _run("init", "--swarm", "cli-e2e", "--title", "CLI E2E")
        self.assertEqual(init_out["status"], "initialized")

        add_out = _run("add", "--swarm", "cli-e2e", "--name", "dev", "--brief", "Build CLI")
        self.assertEqual(add_out["added"], ["dev"])

        post_out = _run("post", "--swarm", "cli-e2e", "--agent", "dev", "--text", "@coordinator [done] built")
        self.assertEqual(post_out["status"], "posted")
        self.assertIn("coordinator", post_out["woken"])

        # Human output flag succeeds without crashing
        human = subprocess.run(
            [*cli, "status", "--swarm", "cli-e2e", "--human"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("cli-e2e", human.stdout)
        self.assertIn("dev", human.stdout)


if __name__ == "__main__":
    unittest.main()
