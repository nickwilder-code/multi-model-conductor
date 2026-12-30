import hashlib
import json
import sqlite3
import unittest
from unittest import mock

from test_p0 import Case
import events  # noqa: E402


def _expected_digest(payload):
    return hashlib.sha256(
        json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
            ensure_ascii=True,
        ).encode("utf-8")
    ).hexdigest()


class EventsTest(Case):
    def setUp(self):
        super().setUp()
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)

    def test_ensure_events_schema_and_idempotency(self):
        events.ensure_events(self.db)
        events.ensure_events(self.db)
        cols = [
            (row[1], row[2], row[3], row[5])
            for row in self.db.execute("PRAGMA table_info(run_events)").fetchall()
        ]
        self.assertEqual(
            cols,
            [
                ("run", "TEXT", 1, 1),
                ("event_id", "TEXT", 1, 2),
                ("seq", "INTEGER", 1, 0),
                ("payload_digest", "TEXT", 1, 0),
            ],
        )
        # Ensure no raw content/evidence columns exist
        self.assertEqual(len(cols), 4)

    def test_new_event_returns_next_seq_and_record_event(self):
        events.ensure_events(self.db)
        payload = {"command": "start", "task": "api", "reserve": "0.50"}
        res = events.check_event(
            self.db, "run-1", "evt-1", payload, expected_seq=1, current_seq=1
        )
        expected = _expected_digest(payload)
        self.assertEqual(
            res,
            {"duplicate": False, "seq": 2, "payload_digest": expected},
        )
        digest = events.record_event(self.db, "run-1", "evt-1", payload, seq=2)
        self.assertEqual(digest, expected)
        rows = self.db.execute(
            "SELECT run, event_id, seq, payload_digest FROM run_events"
        ).fetchall()
        self.assertEqual(rows, [("run-1", "evt-1", 2, expected)])

    def test_duplicate_notification_after_seq_advances(self):
        events.ensure_events(self.db)
        payload = {"command": "start", "task": "api", "reserve": "1.25"}
        digest = events.record_event(self.db, "run-1", "evt-1", payload, seq=2)
        # Even after current_seq advances and caller retries with stale expected_seq
        for expected_seq in (1, 2, 5):
            res = events.check_event(
                self.db,
                "run-1",
                "evt-1",
                payload,
                expected_seq=expected_seq,
                current_seq=5,
            )
            self.assertEqual(
                res,
                {"duplicate": True, "seq": 2, "payload_digest": digest},
            )
        count = self.db.execute("SELECT COUNT(*) FROM run_events").fetchone()[0]
        self.assertEqual(count, 1)

    def test_reused_event_id_with_modified_payload_raises(self):
        events.ensure_events(self.db)
        original = {"command": "start", "task": "api", "reserve": "1.00"}
        modified = {"command": "start", "task": "api", "reserve": "2.00"}
        events.record_event(self.db, "run-1", "evt-1", original, seq=2)

        with self.assertRaises(ValueError):
            events.check_event(
                self.db, "run-1", "evt-1", modified, expected_seq=2, current_seq=2
            )
        # Must still raise payload-mismatch even when expected_seq is stale
        with self.assertRaisesRegex(ValueError, "different payload"):
            events.check_event(
                self.db, "run-1", "evt-1", modified, expected_seq=1, current_seq=5
            )

    def test_attempt_mismatch_on_reused_event_id_raises(self):
        events.ensure_events(self.db)
        payload_v1 = {
            "command": "complete",
            "task": "api",
            "attempt": 1,
            "artifact": "a" * 64,
        }
        payload_v2 = {
            "command": "complete",
            "task": "api",
            "attempt": 2,
            "artifact": "a" * 64,
        }
        events.record_event(self.db, "run-1", "evt-complete", payload_v1, seq=3)

        with self.assertRaises(ValueError):
            events.check_event(
                self.db,
                "run-1",
                "evt-complete",
                payload_v2,
                expected_seq=2,
                current_seq=3,
            )

    def test_new_event_id_with_stale_seq_raises(self):
        events.ensure_events(self.db)
        payload = {"command": "start", "task": "api"}
        events.record_event(self.db, "run-1", "evt-1", payload, seq=2)

        for expected_seq in (1, 3):
            with self.assertRaisesRegex(ValueError, "Stale sequence"):
                events.check_event(
                    self.db,
                    "run-1",
                    "evt-2",
                    payload,
                    expected_seq=expected_seq,
                    current_seq=2,
                )
        count = self.db.execute("SELECT COUNT(*) FROM run_events").fetchone()[0]
        self.assertEqual(count, 1)

    def test_canonical_digest_canonicalization_and_rejections(self):
        a = {"z": 1, "a": {"d": 4, "c": 3}, "label": "中文"}
        b = {"label": "中文", "a": {"c": 3, "d": 4}, "z": 1}
        self.assertEqual(events.canonical_digest(a), _expected_digest(a))
        self.assertEqual(events.canonical_digest(a), events.canonical_digest(b))

        # Bool vs int stay distinct
        self.assertNotEqual(
            events.canonical_digest({"flag": True}),
            events.canonical_digest({"flag": 1}),
        )

        # NaN / Infinity / -Infinity rejected
        for bad in (
            float("nan"),
            float("inf"),
            float("-inf"),
            {"x": float("nan")},
            {"nested": [1, float("inf")]},
            {"nested": {"y": float("-inf")}},
        ):
            with self.assertRaises(ValueError):
                events.canonical_digest(bad)

        # Unserializable objects and incomparable keys rejected with ValueError
        for bad in (object(), {1, 2}, b"bytes", {1: "a", "b": 2}):
            with self.assertRaises(ValueError):
                events.canonical_digest(bad)

        # Deeply nested structures and encoder RecursionError raise ValueError across Python versions
        deep = []
        cur = deep
        for _ in range(1100):
            nxt = []
            cur.append(nxt)
            cur = nxt
        with self.assertRaises(ValueError):
            events.canonical_digest({"nested": deep})

        with mock.patch.object(
            events.json, "dumps", side_effect=RecursionError("depth exceeded")
        ):
            with self.assertRaises(ValueError):
                events.canonical_digest({"nested": "ok"})

        # Duplicate check respects canonical key order
        events.ensure_events(self.db)
        events.record_event(self.db, "run-1", "evt-ord", a, seq=2)
        res = events.check_event(
            self.db, "run-1", "evt-ord", b, expected_seq=1, current_seq=4
        )
        self.assertTrue(res["duplicate"])
        self.assertEqual(res["seq"], 2)

        # Business payload excludes output/paths/expected_seq: caller passes expected_seq
        # out-of-band, and identical business payload deduplicates across different expected_seq
        business = {"command": "verify", "task": "api", "attempt": 1, "artifact": "b" * 64}
        events.record_event(self.db, "run-1", "evt-biz", business, seq=3)
        raw_with_meta = dict(
            business, output="verbose", plan_path="/tmp/plan.json", expected_seq=2
        )
        self.assertNotEqual(
            events.canonical_digest(business),
            events.canonical_digest(raw_with_meta),
        )
        res_biz = events.check_event(
            self.db, "run-1", "evt-biz", business, expected_seq=99, current_seq=10
        )
        self.assertEqual(
            res_biz,
            {
                "duplicate": True,
                "seq": 3,
                "payload_digest": events.canonical_digest(business),
            },
        )

    def test_rollback_atomicity_in_memory(self):
        self.db.execute("CREATE TABLE runs (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        self.db.execute(
            "INSERT INTO runs VALUES (?, ?)",
            ("run-1", json.dumps({"schema_version": 3, "seq": 1, "tasks": {}})),
        )
        events.ensure_events(self.db)
        self.db.commit()

        # Failure before record_event rolls back runs update
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute(
                "UPDATE runs SET data=? WHERE id=?",
                (json.dumps({"schema_version": 3, "seq": 2, "tasks": {}}), "run-1"),
            )
            raise RuntimeError("boom before record_event")
        except RuntimeError:
            self.db.rollback()

        self.assertEqual(
            json.loads(
                self.db.execute("SELECT data FROM runs WHERE id='run-1'").fetchone()[0]
            )["seq"],
            1,
        )
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM run_events").fetchone()[0], 0
        )

        # Failure after record_event rolls back BOTH runs and run_events
        payload = {"command": "start", "task": "api"}
        self.db.execute("BEGIN IMMEDIATE")
        try:
            check = events.check_event(
                self.db, "run-1", "evt-1", payload, expected_seq=1, current_seq=1
            )
            self.db.execute(
                "UPDATE runs SET data=? WHERE id=?",
                (
                    json.dumps(
                        {"schema_version": 3, "seq": check["seq"], "tasks": {}}
                    ),
                    "run-1",
                ),
            )
            events.record_event(self.db, "run-1", "evt-1", payload, seq=check["seq"])
            raise RuntimeError("boom after record_event")
        except RuntimeError:
            self.db.rollback()

        self.assertEqual(
            json.loads(
                self.db.execute("SELECT data FROM runs WHERE id='run-1'").fetchone()[0]
            )["seq"],
            1,
        )
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM run_events").fetchone()[0], 0
        )

    def test_events_never_commit_or_open_second_connection(self):
        db_path = self.root / "atomicity.sqlite3"
        writer = sqlite3.connect(db_path)
        reader = sqlite3.connect(db_path)
        self.addCleanup(writer.close)
        self.addCleanup(reader.close)

        writer.execute("CREATE TABLE runs (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        writer.execute(
            "INSERT INTO runs VALUES (?, ?)",
            ("run-1", json.dumps({"schema_version": 3, "seq": 1})),
        )
        events.ensure_events(writer)
        writer.commit()

        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "UPDATE runs SET data=? WHERE id=?",
            (json.dumps({"schema_version": 3, "seq": 2}), "run-1"),
        )
        events.record_event(
            writer, "run-1", "evt-uncommitted", {"command": "start"}, seq=2
        )

        # Uncommitted state must NOT be visible to another connection
        self.assertEqual(
            json.loads(
                reader.execute("SELECT data FROM runs WHERE id='run-1'").fetchone()[0]
            )["seq"],
            1,
        )
        self.assertEqual(
            reader.execute("SELECT COUNT(*) FROM run_events").fetchone()[0], 0
        )

        writer.rollback()
        self.assertEqual(
            json.loads(
                reader.execute("SELECT data FROM runs WHERE id='run-1'").fetchone()[0]
            )["seq"],
            1,
        )
        self.assertEqual(
            reader.execute("SELECT COUNT(*) FROM run_events").fetchone()[0], 0
        )

    def test_cross_run_event_id_reuse(self):
        events.ensure_events(self.db)
        payload_a = {"command": "start", "task": "api"}
        payload_b = {"command": "start", "task": "ui"}

        da = events.record_event(self.db, "run-a", "evt-shared", payload_a, seq=2)
        db_ = events.record_event(self.db, "run-b", "evt-shared", payload_b, seq=2)
        self.assertNotEqual(da, db_)

        self.assertEqual(
            events.check_event(
                self.db, "run-a", "evt-shared", payload_a, expected_seq=1, current_seq=5
            ),
            {"duplicate": True, "seq": 2, "payload_digest": da},
        )
        self.assertEqual(
            events.check_event(
                self.db, "run-b", "evt-shared", payload_b, expected_seq=1, current_seq=9
            ),
            {"duplicate": True, "seq": 2, "payload_digest": db_},
        )
        with self.assertRaises(ValueError):
            events.check_event(
                self.db, "run-a", "evt-shared", payload_b, expected_seq=5, current_seq=5
            )

    def test_unique_run_seq_and_pk_enforcement(self):
        events.ensure_events(self.db)
        payload = {"command": "start", "task": "api"}
        events.record_event(self.db, "run-a", "evt-1", payload, seq=2)

        # Same (run, seq) with different event_id must fail
        with self.assertRaises(sqlite3.IntegrityError):
            events.record_event(self.db, "run-a", "evt-2", payload, seq=2)

        # Same (run, event_id) with different seq must fail
        with self.assertRaises(sqlite3.IntegrityError):
            events.record_event(self.db, "run-a", "evt-1", payload, seq=3)

        # Different run with same seq succeeds
        events.record_event(self.db, "run-b", "evt-2", payload, seq=2)

    def test_validation_errors(self):
        events.ensure_events(self.db)
        valid_payload = {"command": "start", "task": "api"}

        invalid_ids = [
            "",
            " leading",
            "trailing ",
            ".dotstart",
            "a/b",
            "a b",
            "a\nb",
            "a" * 129,
            None,
            123,
            True,
            "中文",
        ]
        for bad_id in invalid_ids:
            with self.assertRaises(ValueError):
                events.check_event(
                    self.db, bad_id, "evt-1", valid_payload, expected_seq=1, current_seq=1
                )
            with self.assertRaises(ValueError):
                events.check_event(
                    self.db, "run-1", bad_id, valid_payload, expected_seq=1, current_seq=1
                )
            with self.assertRaises(ValueError):
                events.record_event(self.db, bad_id, "evt-1", valid_payload, seq=2)
            with self.assertRaises(ValueError):
                events.record_event(self.db, "run-1", bad_id, valid_payload, seq=2)

        invalid_seqs = [0, -1, True, False, 1.0, "1", None]
        for bad_seq in invalid_seqs:
            with self.assertRaises(ValueError):
                events.check_event(
                    self.db, "run-1", "evt-1", valid_payload, expected_seq=bad_seq, current_seq=1
                )
            with self.assertRaises(ValueError):
                events.check_event(
                    self.db, "run-1", "evt-1", valid_payload, expected_seq=1, current_seq=bad_seq
                )
            with self.assertRaises(ValueError):
                events.record_event(self.db, "run-1", "evt-1", valid_payload, seq=bad_seq)

        invalid_payloads = [None, [], "str", 123, True, {"x": float("nan")}]
        for bad_payload in invalid_payloads:
            with self.assertRaises(ValueError):
                events.check_event(
                    self.db, "run-1", "evt-1", bad_payload, expected_seq=1, current_seq=1
                )
            with self.assertRaises(ValueError):
                events.record_event(self.db, "run-1", "evt-1", bad_payload, seq=2)


if __name__ == "__main__":
    unittest.main()
