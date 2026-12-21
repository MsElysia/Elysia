import importlib.util
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch


def _load_timeline_memory():
    source = (
        Path(__file__).resolve().parents[1]
        / "project_guardian"
        / "timeline_memory.py"
    )
    spec = importlib.util.spec_from_file_location(
        "timeline_memory_bounded_history_test",
        source,
    )
    if spec is None or spec.loader is None:
        raise ImportError("unable to load timeline_memory test module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TimelineBoundedHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.module = _load_timeline_memory()
        database = Path(self.temporary_directory.name) / "timeline.db"
        self.timeline = self.module.TimelineMemory(str(database))

    def _insert_event(self, timestamp, summary, payload=None):
        with sqlite3.connect(self.timeline.db_path) as connection:
            connection.execute(
                """
                INSERT INTO events
                    (timestamp, event_type, summary, payload, module)
                VALUES (?, 'synthetic', ?, ?, 'bounded-test')
                """,
                (timestamp, summary, payload),
            )

    def _insert_task(
        self,
        task_id,
        started_at,
        *,
        created_at="2026-01-01 00:00:00",
        result=None,
    ):
        with sqlite3.connect(self.timeline.db_path) as connection:
            connection.execute(
                """
                INSERT INTO task_history
                    (task_id, status, started_at, result, module, created_at)
                VALUES (?, 'completed', ?, ?, 'bounded-test', ?)
                """,
                (task_id, started_at, result, created_at),
            )

    def test_filters_task_history_before_limit(self):
        self._insert_task("before", "2026-01-01T09:00:00")
        self._insert_task("inside", "2026-01-01T12:00:00")
        self._insert_task("newer-outside", "2026-01-01T15:00:00")

        result = self.timeline.get_timeline(
            start_time=datetime(2026, 1, 1, 11),
            end_time=datetime(2026, 1, 1, 13),
            limit=1,
        )

        self.assertEqual(
            [(item["type"], item["data"]["task_id"]) for item in result],
            [("task", "inside")],
        )

    def test_start_end_and_both_bounds_are_inclusive(self):
        for task_id, timestamp in (
            ("before", "2026-01-01T09:59:59"),
            ("start", "2026-01-01T10:00:00"),
            ("middle", "2026-01-01T11:00:00"),
            ("end", "2026-01-01T12:00:00"),
            ("after", "2026-01-01T12:00:01"),
        ):
            self._insert_task(task_id, timestamp)

        start_only = self.timeline.get_timeline(
            start_time=datetime(2026, 1, 1, 10),
            limit=10,
        )
        end_only = self.timeline.get_timeline(
            end_time=datetime(2026, 1, 1, 12),
            limit=10,
        )
        bounded = self.timeline.get_timeline(
            start_time=datetime(2026, 1, 1, 10),
            end_time=datetime(2026, 1, 1, 12),
            limit=10,
        )

        self.assertEqual(
            [item["data"]["task_id"] for item in start_only],
            ["after", "end", "middle", "start"],
        )
        self.assertEqual(
            [item["data"]["task_id"] for item in end_only],
            ["end", "middle", "start", "before"],
        )
        self.assertEqual(
            [item["data"]["task_id"] for item in bounded],
            ["end", "middle", "start"],
        )

    def test_mixed_events_and_tasks_share_bounds_order_and_limit(self):
        self._insert_event("2026-01-01T10:30:00", "inside event")
        self._insert_event("2026-01-01T14:00:00", "outside event")
        self._insert_task("inside-task", "2026-01-01T11:30:00")
        self._insert_task("outside-task", "2026-01-01T15:00:00")

        result = self.timeline.get_timeline(
            start_time=datetime(2026, 1, 1, 10),
            end_time=datetime(2026, 1, 1, 12),
            limit=2,
        )

        self.assertEqual(
            [
                (
                    item["type"],
                    item["data"].get("task_id") or item["data"].get("summary"),
                )
                for item in result
            ],
            [("task", "inside-task"), ("event", "inside event")],
        )

    def test_null_started_at_uses_created_at_for_filter_and_order(self):
        self._insert_event("2026-01-01T12:00:00", "later event")
        self._insert_task(
            "created-fallback",
            None,
            created_at="2026-01-01 11:00:00",
            result='{"source": "created_at"}',
        )
        self._insert_task(
            "outside-fallback",
            None,
            created_at="2026-01-01 15:00:00",
        )

        result = self.timeline.get_timeline(
            start_time=datetime(2026, 1, 1, 10),
            end_time=datetime(2026, 1, 1, 13),
            limit=10,
        )

        self.assertEqual(
            [
                item["data"].get("summary") or item["data"].get("task_id")
                for item in result
            ],
            ["later event", "created-fallback"],
        )
        self.assertEqual(result[1]["timestamp"], "2026-01-01 11:00:00")
        self.assertEqual(result[1]["data"]["result"], {"source": "created_at"})

    def test_unbounded_history_and_stable_ties_are_preserved(self):
        self._insert_event("2026-01-01T12:00:00", "same-time event")
        self._insert_task("same-time-task", "2026-01-01T12:00:00")
        self._insert_task("older-task", "2026-01-01T11:00:00")

        result = self.timeline.get_timeline(limit=3)

        self.assertEqual(
            [
                (
                    item["type"],
                    item["data"].get("summary") or item["data"].get("task_id"),
                )
                for item in result
            ],
            [
                ("event", "same-time event"),
                ("task", "same-time-task"),
                ("task", "older-task"),
            ],
        )

    def test_invalid_or_empty_interval_and_zero_limit_return_empty(self):
        self._insert_event("2026-01-01T12:00:00", "event")
        self._insert_task("task", "2026-01-01T12:00:00")

        invalid = self.timeline.get_timeline(
            start_time=datetime(2026, 1, 1, 13),
            end_time=datetime(2026, 1, 1, 11),
            limit=10,
        )
        empty = self.timeline.get_timeline(
            start_time=datetime(2026, 1, 2),
            end_time=datetime(2026, 1, 3),
            limit=10,
        )

        self.assertEqual(invalid, [])
        self.assertEqual(empty, [])
        self.assertEqual(self.timeline.get_timeline(limit=0), [])

    def test_direct_task_history_keeps_existing_filters_with_time_bounds(self):
        self._insert_task("wanted", "2026-01-01T12:00:00")
        self._insert_task("other", "2026-01-01T12:30:00")

        result = self.timeline.get_task_history(
            task_id="wanted",
            status="completed",
            module="bounded-test",
            start_time=datetime(2026, 1, 1, 11),
            end_time=datetime(2026, 1, 1, 13),
            limit=1,
        )

        self.assertEqual([record["task_id"] for record in result], ["wanted"])

        # Keep the preexisting fourth positional argument as the result limit.
        positional_limit = self.timeline.get_task_history(None, None, None, 1)
        self.assertEqual(len(positional_limit), 1)

    def test_writer_microseconds_are_exact_before_bounds_and_limit(self):
        for offset in (100, 1100, 499100, 999100):
            with self.subTest(offset=offset), tempfile.TemporaryDirectory() as directory:
                timeline = self.module.TimelineMemory(
                    str(Path(directory) / "timeline.db")
                )
                base = datetime(2026, 1, 1, 12, 0, 0, offset)
                old, middle, new = (
                    base,
                    base + timedelta(microseconds=100),
                    base + timedelta(microseconds=200),
                )

                # Reverse timestamp order relative to row ids so an SQL tie
                # cannot accidentally satisfy the expected top-N result.
                timeline.record_task_execution(
                    "new", "completed", started_at=new
                )
                timeline.record_task_execution(
                    "old", "completed", started_at=old
                )

                class Clock(datetime):
                    @classmethod
                    def now(cls):
                        return middle

                with patch.object(self.module, "datetime", Clock):
                    timeline.log_event("synthetic", task_id="middle")

                def task_ids(start=None, end=None, limit=10):
                    return [
                        item["data"]["task_id"]
                        for item in timeline.get_timeline(start, end, limit)
                    ]

                self.assertEqual(task_ids(old, old), ["old"])
                self.assertEqual(task_ids(middle), ["new", "middle"])
                self.assertEqual(task_ids(None, middle), ["middle", "old"])
                self.assertEqual(task_ids(new, old), [])
                self.assertEqual(task_ids(limit=1), ["new"])
                self.assertEqual(
                    [
                        item["task_id"]
                        for item in timeline.get_task_history(
                            None, None, None, 1
                        )
                    ],
                    ["new"],
                )
                self.assertEqual(task_ids(limit=2), ["new", "middle"])

    def test_offset_aware_bounds_and_merged_order_use_actual_chronology(self):
        old = datetime.fromisoformat("2026-01-01T12:00:00+02:00")
        middle = datetime.fromisoformat("2026-01-01T10:30:00+00:00")
        new = datetime.fromisoformat("2026-01-01T11:00:00+00:00")

        self.timeline.record_task_execution("old", "completed", started_at=old)
        self.timeline.record_task_execution("new", "completed", started_at=new)

        class Clock(datetime):
            @classmethod
            def now(cls):
                return middle

        with patch.object(self.module, "datetime", Clock):
            self.timeline.log_event("synthetic", task_id="middle")

        result = self.timeline.get_timeline(
            start_time=datetime.fromisoformat("2026-01-01T09:59:59+00:00"),
            end_time=datetime.fromisoformat("2026-01-01T11:00:00+00:00"),
            limit=3,
        )

        self.assertEqual(
            [item["data"]["task_id"] for item in result],
            ["new", "middle", "old"],
        )

    def test_naive_values_keep_wall_time_and_invalid_values_sort_last(self):
        self._insert_task("invalid", "")
        self._insert_task("offset", "2026-01-01T12:00:00+02:00")
        self._insert_task("naive", "2026-01-01T11:00:00")

        unbounded = self.timeline.get_task_history(limit=3)
        bounded = self.timeline.get_task_history(
            start_time=datetime(2026, 1, 1, 10),
            end_time=datetime(2026, 1, 1, 11),
            limit=3,
        )

        self.assertEqual(
            [record["task_id"] for record in unbounded],
            ["naive", "offset", "invalid"],
        )
        self.assertEqual(
            [record["task_id"] for record in bounded],
            ["naive", "offset"],
        )

    def test_loader_does_not_register_an_extra_module(self):
        module_name = "timeline_memory_bounded_history_test"
        before = sys.modules.get(module_name)
        _load_timeline_memory()
        self.assertIs(sys.modules.get(module_name), before)


if __name__ == "__main__":
    unittest.main()
