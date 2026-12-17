import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask, g

from benchmarks import text_to_sql as bench


def response(sql):
    return json.dumps({"sql": sql, "rationale": "test"})


class TextToSQLBenchmarkTests(unittest.TestCase):
    def setUp(self):
        context = Flask(__name__).app_context()
        context.push()
        self.addCleanup(context.pop)
        self.db = g.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE persons (person_type TEXT)")
        self.db.execute("INSERT INTO persons VALUES ('Employee'), ('Volunteer')")
        self.db.commit()
        self.case = {"id": "04a", "question": "How many personnel records are there?", "expected": 2}

    def evaluate(self):
        contexts, enums = bench.build_contexts(self.db)
        return bench.evaluate_question(self.db, self.case, contexts, enums, "test-model", 200)

    def test_workbook_questions_and_reference_preflight(self):
        bank = json.loads(bench.BANK.read_text(encoding="utf-8"))
        questions = [q for item in bank for q in item["questions"]]
        self.assertEqual(len(set(questions)), 48)
        self.assertEqual(questions[0], "How many persennel are also donors?")
        self.assertIn('"is_absent\t"', bank[14]["sql"])
        with patch.object(bench.agent, "_call_openrouter") as call:
            with self.assertRaisesRegex(ValueError, "01"):
                bench.load_questions(self.db, 200)  # The fixture has no donors table.
            call.assert_not_called()

    @patch.object(bench.agent, "_call_openrouter")
    def test_contexts_and_repair_of_the_same_c_draft(self, call):
        draft = "SELECT COUNT(*) FROM persons p WHERE LOWER(p.person_type) = 'staff'"
        call.side_effect = [
            response("SELECT 0"), response("SELECT 2"), response(draft),
            response("SELECT COUNT(*) FROM persons"),
        ]
        row = self.evaluate()
        a, b, c, repair = [entry.args[0] for entry in call.call_args_list]
        self.assertIn("persons: person_type TEXT", a)
        self.assertNotIn("Business semantic notes", a)
        self.assertNotIn("Employee", a)
        self.assertIn("Business semantic notes", b)
        self.assertIn("Employee, Volunteer", b)
        self.assertNotIn("Business concept aliases", b)
        self.assertNotIn("BI metadata context", b)
        self.assertIn("Business concept aliases", c)
        self.assertIn("BI metadata context", c)
        self.assertIn(draft, repair)
        self.assertIn("entity synonym 'staff'", repair)
        self.assertEqual([row[s]["value"] for s in "ABCD"], [0, 2, 0, 2])
        self.assertTrue(row["D"]["correct"])
        self.assertEqual([entry.kwargs["temperature"] for entry in call.call_args_list],
                         [0.1, 0.1, 0.1, 0])

    @patch.object(bench.agent, "_call_openrouter")
    def test_json_retry_and_no_extra_generation_for_d(self, call):
        call.side_effect = ["not JSON"] + [response("SELECT 2")] * 3
        row = self.evaluate()
        self.assertEqual(call.call_count, 4)
        self.assertNotIn("Employee", call.call_args_list[1].args[0])
        self.assertFalse(row["repair_issues"])
        self.assertEqual(row["C"], row["D"])

    @patch.object(bench.agent, "_call_openrouter")
    def test_failed_c_generation_is_also_a_failure_for_d(self, call):
        call.side_effect = [response("SELECT 2"), response("SELECT 2"), "bad", "bad"]
        row = self.evaluate()
        self.assertEqual(call.call_count, 4)
        self.assertEqual(row["C"]["status"], "format_error")
        self.assertEqual(row["C"], row["D"])

    def test_readonly_snapshot_and_strict_scalar_scoring(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fixture.db"
            original = sqlite3.connect(path)
            original.execute("CREATE TABLE t (n INTEGER)")
            original.close()
            bench.snapshot(path, self.db)
            with self.assertRaises(sqlite3.OperationalError):
                self.db.execute("INSERT INTO t VALUES (1)")
            self.assertTrue(bench.score_sql(self.db, "SELECT COUNT(*) FROM t", 0, 200)["correct"])
            for sql, status in [
                ("SELECT 0 WHERE 0", "wrong_shape"),
                ("SELECT 0, 1", "wrong_shape"),
                ("SELECT 0 UNION ALL SELECT 1", "wrong_shape"),
                ("SELECT NULL", "non_numeric"),
                ("DELETE FROM t", "rejected"),
                ("SELECT * FROM missing_table", "sql_error"),
            ]:
                with self.subTest(sql=sql):
                    self.assertEqual(bench.score_sql(self.db, sql, 0, 200)["status"], status)

    def test_net_gain_regression_repair_denominator_and_repeats(self):
        rows = []
        for turn in (1, 2):
            for suffix, before, after in [("a", 0, 1), ("b", 0, 1), ("c", 1, 0)]:
                row = {"round": turn, "id": "01" + suffix, "repair_issues": ["issue"]}
                for stage, value in zip("ABCD", (1, 0, before, after)):
                    row[stage] = bench.score_sql(self.db, f"SELECT {value}", 1, 200)
                rows.append(row)
        summary = bench.summarize(rows)
        self.assertEqual(summary["stages"]["A"]["all_three_correct"], 2)
        self.assertEqual(summary["stages"]["D"]["robustness_pct"], 0)
        self.assertEqual(summary["changes"]["C->D"]["delta_pp"], 33.33)
        self.assertEqual(summary["repair"]["fixed"], 4)
        self.assertEqual(summary["repair"]["regressed"], 2)
        self.assertEqual(summary["repair"]["success_pct"], 100)
