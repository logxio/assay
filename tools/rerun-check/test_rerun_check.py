"""Tests for rerun_check.py against the numbers the paper prints.

  TestAppendixF5   the six-task plan, five readings by three executions: every numerator, its
                   fragility k, the re-execution movement per reading, the inside counts and
                   the equal-weight leader sets of Appendix F.5 / Section 5.2
  TestTableL1      the twenty public comparisons of Table L1, recomputed from the official
                   tau-bench and tau2-bench releases (skipped with a message when the files are
                   not found; see SOURCE_CANDIDATES below)
  TestReadme       the README's example CSV and the output the README shows for it
  TestRule         the rule's edge cases: pairing kinds, changeable cells, one run, errors

Run:  python3 -m unittest -v test_rerun_check.py      (pytest collects it too)
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import rerun_check as rc  # noqa: E402

# The public per-trial releases, in the layout of the supplementary archive's external-replicates:
#   .../sources/tau-bench/{sonnet-35-new-airline,gpt-4o-airline,sonnet-35-new-retail,gpt-4o-retail}.json
#   .../sources/tau2-bench/results_final/*_4trials.json
# RERUN_CHECK_SOURCES=/path/to/sources overrides the search; otherwise the first candidate holding
# both releases wins, so the tests find them whether or not the round directory is kept in the archive.
SOURCE_CANDIDATES = [Path(p).resolve() for p in ([os.environ["RERUN_CHECK_SOURCES"]]
                     if os.environ.get("RERUN_CHECK_SOURCES") else
                     [HERE / ".." / ".." / "external-replicates" / "round2" / "sources",
                      HERE / ".." / ".." / "external-replicates" / "sources",
                      HERE / ".." / "external-replicates" / "round2" / "sources",
                      HERE / ".." / "external-replicates" / "sources"])]

POLICIES = ("B10", "R10", "native11", "B30")
RUNS = ("parent", "rep2", "rep3")

# Appendix F.5: fault counts B10/R10/native11/B30 of twelve on the original execution and the two
# replicates, with the R10 minus native11 numerator in twelfths, under the five readings.
F5 = {
    "original_oracle": (((0, 9, 11, 12), -2), ((0, 9, 11, 12), -2), ((0, 6, 12, 12), -6)),
    "broad_coherent": (((0, 10, 7, 11), 3), ((0, 7, 12, 11), -5), ((0, 6, 10, 11), -4)),
    "truthy_coherent": (((0, 10, 9, 11), 1), ((0, 8, 12, 12), -4), ((0, 6, 10, 12), -4)),
    "broad_precedence": (((0, 10, 6, 11), 4), ((0, 7, 11, 11), -4), ((0, 6, 10, 11), -4)),
    "truthy_precedence": (((0, 10, 8, 11), 2), ((0, 8, 11, 12), -3), ((0, 6, 10, 12), -4)),
}
# F.5: "The numerator's k is its distance from zero: 3, 5 and 4 under broad/coherent, 1, 4 and 4 under
# truthy/coherent, 4, 4 and 4 under broad/precedence, 2, 3 and 4 under truthy/precedence and 2, 2 and 6
# under the original oracle, against re-execution movements of 8, 5, 8, 6 and 4."
F5_K = {"broad_coherent": (3, 5, 4), "truthy_coherent": (1, 4, 4), "broad_precedence": (4, 4, 4),
        "truthy_precedence": (2, 3, 4), "original_oracle": (2, 2, 6)}
F5_MOVEMENT = {"broad_coherent": 8, "truthy_coherent": 5, "broad_precedence": 8, "truthy_precedence": 6,
               "original_oracle": 4}
# F.5: the equal-weight maximal sets per execution, and "k=1 in thirteen of the fifteen reading-by-execution
# cells and k=2 in the other two, the second replicate under both truthy readings".
F5_LEADERS = {
    "original_oracle": (("B30",), ("B30",), ("native11", "B30")),
    "broad_coherent": (("B30",), ("native11",), ("B30",)),
    "truthy_coherent": (("B30",), ("native11", "B30"), ("B30",)),
    "broad_precedence": (("B30",), ("native11", "B30"), ("B30",)),
    "truthy_precedence": (("B30",), ("B30",), ("B30",)),
}
F5_LEADER_K_TWO = {("truthy_coherent", "rep3"), ("truthy_precedence", "rep3")}


def f5_table(reading):
    """A fault-cell table whose per-policy, per-execution totals are the F.5 counts (twelve cells each)."""
    rows = []
    for run, (counts, _) in zip(RUNS, F5[reading]):
        for policy, c in zip(POLICIES, counts):
            for i in range(1, 13):
                rows.append((run, f"fault{i:02d}", policy, "1" if i <= c else "0"))
    return rc.table_from_rows(rows, reading)


class TestAppendixF5(unittest.TestCase):
    def test_numerator_k_movement_and_inside_per_reading(self):
        for reading, cells in F5.items():
            with self.subTest(reading=reading):
                p = rc.compare(f5_table(reading), "R10", "native11")
                self.assertEqual(p["pairing"], "by run id")
                self.assertEqual([r["run_a"] for r in p["rows"]], list(RUNS))
                self.assertEqual([r["numerator"] for r in p["rows"]], [num for _, num in cells])
                self.assertEqual([r["numerator"] for r in p["rows"]], [c[1] - c[2] for c, _ in cells])
                self.assertEqual([r["k"] for r in p["rows"]], list(F5_K[reading]))
                self.assertEqual(p["movement"], F5_MOVEMENT[reading])
                if reading == "original_oracle":
                    # "under the original oracle it is below it on two executions of three"
                    self.assertEqual([r["inside"] for r in p["rows"]], [True, True, False])
                    self.assertEqual((p["inside"], p["zone"]), (2, "mixed"))
                else:
                    # "Under every complete reading k is at most the movement re-execution produces"
                    self.assertEqual((p["inside"], p["zone"]), (3, "confirm"))

    def test_sign_changes_under_every_complete_reading_only(self):
        for reading, cells in F5.items():
            nums = [num for _, num in cells]
            flips = any(x * y < 0 for x in nums for y in nums)
            self.assertEqual(flips, reading != "original_oracle", reading)

    def test_leader_sets_and_their_fragility(self):
        ones = 0
        for reading in F5:
            L = rc.leaders(f5_table(reading))
            self.assertIsNone(L["note"])
            for run, row, expected in zip(RUNS, L["runs"], F5_LEADERS[reading]):
                with self.subTest(reading=reading, run=run):
                    self.assertEqual(row["run"], run)
                    self.assertEqual(tuple(row["leaders"]), expected)
                    self.assertEqual(row["k"], 2 if (reading, run) in F5_LEADER_K_TWO else 1)
                    ones += row["k"] == 1
            self.assertEqual(L["leader_set_changed_across_runs"], reading != "truthy_precedence")
        self.assertEqual(ones, 13)


# Table L1 as printed: benchmark, domain, A, B, gap, numerator per trial, k per trial, movement (swing),
# trials inside, movement over all injective pairings (min, max); medians from the archive's JSON.
SHORT = {"claude-3-7-sonnet-20250219": "Claude 3.7 Sonnet", "gpt-4.1-2025-04-14": "GPT-4.1",
         "gpt-4.1-mini-2025-04-14": "GPT-4.1 mini", "o4-mini-2025-04-16": "o4-mini"}
L1_TAU = [
    ("airline", "Claude 3.5 Sonnet", "GPT-4o", "2", (4, -2, 2, 3), (4, 2, 2, 3), 6, 4, (0, 8), 5.0),
    ("retail", "Claude 3.5 Sonnet", "GPT-4o", "10.12", (13, 10, 12, 12), (13, 10, 12, 12), 3, 0, (2, 20), 12.0),
]
L1_TAU2 = [
    ("airline", "GPT-4.1", "Claude 3.7 Sonnet", "3", (2, 2, 5, 3), (2, 2, 5, 3), 3, 3, (2, 8), 5.5),
    ("airline", "GPT-4.1 mini", "Claude 3.7 Sonnet", "0.25", (-2, 1, 0, 2), (2, 1, 1, 2), 4, 4, (3, 5), 4.0),
    ("airline", "o4-mini", "Claude 3.7 Sonnet", "4.5", (1, 6, 8, 3), (1, 6, 8, 3), 7, 3, (3, 11), 7.0),
    ("airline", "GPT-4.1", "GPT-4.1 mini", "2.75", (4, 1, 5, 1), (4, 1, 5, 1), 4, 3, (3, 5), 4.0),
    ("airline", "o4-mini", "GPT-4.1", "1.5", (-1, 4, 3, 0), (1, 4, 3, 1), 5, 4, (3, 11), 8.0),
    ("airline", "o4-mini", "GPT-4.1 mini", "4.25", (3, 5, 8, 1), (3, 5, 8, 1), 7, 3, (6, 8), 7.0),
    ("retail", "Claude 3.7 Sonnet", "GPT-4.1", "5.25", (7, 8, 3, 3), (7, 8, 3, 3), 5, 2, (4, 8), 6.0),
    ("retail", "Claude 3.7 Sonnet", "GPT-4.1 mini", "14.5", (13, 12, 20, 13), (13, 12, 20, 13), 8, 0, (8, 11), 9.0),
    ("retail", "Claude 3.7 Sonnet", "o4-mini", "8.25", (12, 6, 5, 10), (12, 6, 5, 10), 7, 2, (3, 7), 5.5),
    ("retail", "GPT-4.1", "GPT-4.1 mini", "9.25", (6, 4, 17, 10), (6, 4, 17, 10), 13, 3, (5, 15), 12.5),
    ("retail", "GPT-4.1", "o4-mini", "3", (5, -2, 2, 7), (5, 2, 2, 7), 9, 4, (2, 11), 8.0),
    ("retail", "o4-mini", "GPT-4.1 mini", "6.25", (1, 6, 15, 3), (1, 6, 15, 3), 14, 3, (7, 14), 11.0),
    ("telecom", "Claude 3.7 Sonnet", "GPT-4.1", "17.25", (8, 23, 18, 20), (8, 23, 18, 20), 15, 1, (7, 15), 10.5),
    ("telecom", "Claude 3.7 Sonnet", "GPT-4.1 mini", "6.25", (1, 12, 4, 8), (1, 12, 4, 8), 11, 3, (7, 16), 10.0),
    ("telecom", "Claude 3.7 Sonnet", "o4-mini", "8.25", (1, 11, 11, 10), (1, 11, 11, 10), 10, 2, (8, 12), 10.0),
    ("telecom", "GPT-4.1 mini", "GPT-4.1", "11", (7, 11, 14, 12), (7, 11, 14, 12), 7, 1, (3, 11), 9.0),
    ("telecom", "o4-mini", "GPT-4.1", "9", (7, 12, 7, 10), (7, 12, 7, 10), 5, 0, (3, 7), 6.0),
    ("telecom", "GPT-4.1 mini", "o4-mini", "2", (0, -1, 7, 2), (1, 1, 7, 2), 8, 4, (5, 8), 6.5),
]
TAU_FILES = {"airline": ("sonnet-35-new-airline.json", "gpt-4o-airline.json"),
             "retail": ("sonnet-35-new-retail.json", "gpt-4o-retail.json")}


def holds_releases(d):
    tau = all((d / "tau-bench" / f).exists() for fs in TAU_FILES.values() for f in fs)
    tau2 = len(list((d / "tau2-bench" / "results_final").glob("*_4trials.json"))) == 12 \
        if (d / "tau2-bench" / "results_final").is_dir() else False
    return tau and tau2


SOURCES = next((d for d in SOURCE_CANDIDATES if holds_releases(d)), SOURCE_CANDIDATES[0])


def sources_present():
    return holds_releases(SOURCES)


@unittest.skipUnless(sources_present(), "public per-trial files not found under "
                     + " or ".join(str(d) for d in SOURCE_CANDIDATES) + " (set RERUN_CHECK_SOURCES)")
class TestTableL1(unittest.TestCase):
    def check_row(self, p, row):
        domain, a, b, gap, nums, ks, swing, inside, (lo, hi), median = row
        self.assertEqual((p["A"], p["B"]), (a, b))
        self.assertEqual(rc.fmt_gap(p["gap"]), gap)
        self.assertEqual(tuple(r["numerator"] for r in p["rows"]), nums)
        self.assertEqual(tuple(r["k"] for r in p["rows"]), ks)
        self.assertEqual(p["movement"], swing)
        self.assertEqual(p["inside"], inside)
        self.assertEqual(p["n_paired"], 4)
        self.assertEqual((p["all_pairings"]["min"], p["all_pairings"]["max"]), (lo, hi))
        self.assertEqual(p["all_pairings"]["median"], median)
        self.assertEqual(p["zone"], {4: "confirm", 0: "screen"}.get(inside, "mixed"))

    def test_tau_bench_two_domains(self):
        for row in L1_TAU:
            domain = row[0]
            sonnet, gpt4o = TAU_FILES[domain]
            table = rc.load_tau_bench([f"Claude 3.5 Sonnet={SOURCES / 'tau-bench' / sonnet}",
                                       f"GPT-4o={SOURCES / 'tau-bench' / gpt4o}"])
            with self.subTest(domain=domain):
                self.assertEqual((len(table.runs("Claude 3.5 Sonnet")), len(table.runs("GPT-4o"))), (8, 4))
                res = rc.analyse(table)
                self.assertEqual(len(res["pairs"]), 1)
                p = res["pairs"][0]
                self.assertEqual(p["pairing"], "by index, first 4 of 8 and 4")
                self.assertEqual(p["all_pairings"]["n"], 1680)
                self.check_row(p, row)

    def test_tau2_bench_eighteen_pairs(self):
        tables = rc.load_tau2_bench([str(SOURCES / "tau2-bench" / "results_final")])
        self.assertEqual(list(tables), ["airline", "retail", "telecom"])
        got = []
        for domain, table in tables.items():
            self.assertEqual(sorted(table.systems), sorted(SHORT))
            for s in table.systems:
                self.assertEqual(len(table.runs(s)), 4)
            for p in rc.analyse(table)["pairs"]:
                p["A"], p["B"] = SHORT[p["A"]], SHORT[p["B"]]
                got.append((domain, p))
        self.assertEqual(len(got), 18)
        for (domain, p), row in zip(got, L1_TAU2):
            with self.subTest(domain=domain, pair=f"{row[1]} vs {row[2]}"):
                self.assertEqual(domain, row[0])
                self.assertEqual(p["pairing"], "by run id")
                self.assertEqual(p["all_pairings"]["n"], 24)
                self.check_row(p, row)
        zones = [p["zone"] for _, p in got]
        # Section 1 / abstract: four of eighteen inside their own movement on every trial, two on none
        self.assertEqual((zones.count("confirm"), zones.count("screen"), zones.count("mixed")), (4, 2, 12))


class TestReadme(unittest.TestCase):
    README = (HERE / "README.md").read_text(encoding="utf-8")

    def block(self, lang, nth=0):
        blocks = re.findall(rf"```{lang}\n(.*?)```", self.README, flags=re.S)
        self.assertGreater(len(blocks), nth, f"README has no {lang} block #{nth}")
        return blocks[nth]

    def test_example_csv_gives_the_output_the_readme_shows(self):
        csv_text = self.block("csv")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "example.csv"
            path.write_text(csv_text, encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = rc.main([str(path), "--pair", "retry", "continue"])
            self.assertEqual(code, 0)
            self.assertEqual(out.getvalue(), self.block("text"))
            table = rc.load_csv(path)
        p = rc.compare(table, "retry", "continue")
        self.assertEqual([r["numerator"] for r in p["rows"]], [2, 0, 3])
        self.assertEqual([r["k"] for r in p["rows"]], [2, 1, 3])
        self.assertEqual((p["movement"], p["inside"], p["zone"]), (3, 3, "confirm"))
        self.assertEqual(rc.fmt_gap(p["gap"]), "1.67")
        self.assertEqual((p["all_pairings"]["n"], p["all_pairings"]["min"], p["all_pairings"]["max"],
                          p["all_pairings"]["median"]), (6, 1, 3, 2))
        # the no_output cell is a fail that cannot be flipped: run r3 has 6 + 4, not 6 + 5, flips available
        self.assertEqual(p["rows"][2]["changeable_flips_available"], 10)


class TestRule(unittest.TestCase):
    def table(self, spec):
        """spec: {system: {run: passes}} on n tasks (first `passes` tasks pass)."""
        n = max(v for runs in spec.values() for v in runs.values()) + 1
        rows = [(run, f"t{i}", s, "1" if i <= c else "0") for s, runs in spec.items() for run, c in runs.items()
                for i in range(1, n + 1)]
        return rc.table_from_rows(rows)

    def test_k_is_distance_from_zero_and_one_at_zero(self):
        for d in (-3, -1, 0, 1, 5):
            self.assertEqual(rc.k_of(d), abs(d) or 1)
        t = self.table({"A": {"r": 4}, "B": {"r": 4}})
        self.assertEqual(rc.numerator_k(t.grid["A"]["r"], t.grid["B"]["r"])[:2], (0, 1))

    def test_no_output_cells_are_fails_that_cannot_be_flipped(self):
        rows = [("r", "t1", "A", "1"), ("r", "t2", "A", "1"), ("r", "t3", "A", "1"), ("r", "t4", "A", "0"),
                ("r", "t1", "B", "1"), ("r", "t2", "B", "0"), ("r", "t3", "B", "0"), ("r", "t4", "B", "no_output")]
        t = rc.table_from_rows(rows)
        d, k, pool = rc.numerator_k(t.grid["A"]["r"], t.grid["B"]["r"])
        self.assertEqual((d, k, pool), (2, 2, 3 + 2))  # A's three passes, B's two changeable fails
        d, k, pool = rc.numerator_k(t.grid["B"]["r"], t.grid["A"]["r"])
        self.assertEqual((d, k, pool), (-2, 2, 2 + 3))  # B's two changeable fails, A's three passes
        totals, lead, margin, k = rc.leader_k({"A": t.grid["A"]["r"], "B": t.grid["B"]["r"]})
        self.assertEqual((totals, lead, margin, k), ({"A": 3, "B": 1}, ["A"], 2, 2))

    def test_leader_k_is_the_margin_and_one_when_tied(self):
        t = self.table({"A": {"r": 7}, "B": {"r": 4}, "C": {"r": 6}})
        self.assertEqual(rc.leader_k({s: t.grid[s]["r"] for s in "ABC"})[1:], (["A"], 1, 1))
        t = self.table({"A": {"r": 6}, "B": {"r": 4}, "C": {"r": 6}})
        self.assertEqual(rc.leader_k({s: t.grid[s]["r"] for s in "ABC"})[1:], (["A", "C"], 0, 1))
        t = self.table({"A": {"r": 0}, "B": {"r": 0}})  # every cell a fail, all changeable: one flip
        self.assertEqual(rc.leader_k({s: t.grid[s]["r"] for s in "AB"})[1:], (["A", "B"], 0, 1))

    def test_pairing_kinds(self):
        self.assertEqual(rc.pair_runs(["rep2", "parent", "rep3"], ["rep3", "rep2", "parent"]),
                         ([("parent", "parent"), ("rep2", "rep2"), ("rep3", "rep3")], "by run id"))
        self.assertEqual(rc.pair_runs(["10", "2", "1"], ["1", "2", "10"])[0], [("1", "1"), ("2", "2"), ("10", "10")])
        self.assertEqual(rc.pair_runs(list("01234567"), list("0123")),
                         ([("0", "0"), ("1", "1"), ("2", "2"), ("3", "3")], "by index, first 4 of 8 and 4"))
        self.assertEqual(rc.pair_runs(["a", "b"], ["x"]), ([("a", "x"), ("b", "x")], "one-sided, B has one run"))
        self.assertEqual(rc.pair_runs(["a"], ["x", "y"]), ([("a", "x"), ("a", "y")], "one-sided, A has one run"))

    def test_one_sided_movement_is_the_replicated_sides_own_spread(self):
        t = self.table({"A": {"r1": 34, "r2": 27}, "B": {"r1": 27}})
        p = rc.compare(t, "A", "B")
        self.assertEqual([r["numerator"] for r in p["rows"]], [7, 0])
        self.assertEqual(([r["k"] for r in p["rows"]], p["movement"], p["inside"], p["zone"]), ([7, 1], 7, 2, "confirm"))
        self.assertIsNone(p["all_pairings"])

    def test_single_run_each_side_has_no_measured_movement(self):
        t = self.table({"A": {"r1": 5}, "B": {"r1": 3}})
        p = rc.compare(t, "A", "B")
        self.assertEqual((p["rows"][0]["k"], p["movement"], p["inside"], p["zone"]), (2, None, 0, "unmeasured"))
        self.assertIn("| - | - | unmeasured |", rc.render_markdown(rc.analyse(t)))

    def test_all_pairings_max_is_the_sum_of_the_two_spreads(self):
        t = self.table({"A": {"0": 25, "1": 20, "2": 22, "3": 24, "4": 23, "5": 23, "6": 21, "7": 26},
                        "B": {"0": 21, "1": 22, "2": 20, "3": 21}})
        ap = rc.all_pairings(t, "A", "B")
        self.assertEqual((ap["n"], ap["min"], ap["max"], ap["median"], ap["enumerated"]), (1680, 0, 6 + 2, 5.0, True))
        self.assertEqual(rc.compare(t, "A", "B")["movement"], 6)

    def test_pairs_default_to_every_pair_with_the_higher_mean_first(self):
        t = self.table({"low": {"r1": 2, "r2": 3}, "high": {"r1": 5, "r2": 4}, "mid": {"r1": 4, "r2": 4}})
        self.assertEqual([(p["A"], p["B"]) for p in rc.analyse(t)["pairs"]],
                         [("high", "low"), ("mid", "low"), ("high", "mid")])
        self.assertEqual([(p["A"], p["B"]) for p in rc.analyse(t, [("low", "high")])["pairs"]], [("low", "high")])

    def test_errors_name_the_problem(self):
        with self.assertRaisesRegex(rc.InputError, "do not share a task set"):
            rc.compare(rc.table_from_rows([("r", "t1", "A", "1"), ("r", "t2", "B", "0")]), "A", "B")
        with self.assertRaisesRegex(rc.InputError, "pass value 'maybe'"):
            rc.table_from_rows([("r", "t1", "A", "maybe")])
        with self.assertRaisesRegex(rc.InputError, "duplicate cell"):
            rc.table_from_rows([("r", "t1", "A", "1"), ("r", "t1", "A", "0")])
        with self.assertRaisesRegex(rc.InputError, "different task set"):
            rc.table_from_rows([("r1", "t1", "A", "1"), ("r2", "t2", "A", "1")])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "bad.csv"
            path.write_text("run,task,system\nr,t,A\n")
            with self.assertRaisesRegex(rc.InputError, r"missing column\(s\) \['pass'\]"):
                rc.load_csv(path)
            path.write_text("run,task,system,pass\nr,t,A,1\nr,t2,A,2\n")
            with self.assertRaisesRegex(rc.InputError, "line 3"):
                rc.load_csv(path)
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = rc.main([str(path)])
            self.assertEqual(code, 2)
            self.assertIn("rerun-check:", err.getvalue())


class TestCorrection(unittest.TestCase):
    def table(self, counts, n_tasks=4):
        return rc.table_from_rows((run, f"t{i}", system, int(i <= count))
                                  for run, scores in counts.items() for system, count in scores.items()
                                  for i in range(1, n_tasks + 1))

    def check(self, original, checked, pairs=None):
        result = rc.analyse_correction(original, checked, pairs)
        for pair in result["pairs"]:
            for row in pair["rows"]:
                self.assertEqual(row["checked_margin"], row["original_margin"] - row["differential_revoked_credit"])
        return result

    def test_only_combined_checks_replace_unique_leader(self):
        original = self.table({"r1": {"A": 4, "B": 3, "C": 2}})
        for tasks, expected in ((["t1"], ["A", "B"]), (["t2"], ["A", "B"]), (["t1", "t2"], ["B"])):
            checked = self.table({"r1": {"A": 4, "B": 3, "C": 2}})
            for task in tasks:
                checked.grid["A"]["r1"][task] = (0, True)
            result = self.check(original, checked)
            self.assertEqual(result["runs"][0]["original_leaders"], ["A"])
            self.assertEqual(result["runs"][0]["checked_leaders"], expected)
            self.assertEqual(result["runs"][0]["systems"]["A"]["revoked"], len(tasks))

    def test_equal_revocations_preserve_margins_and_zero_loss(self):
        original = self.table({"r1": {"A": 4, "B": 3, "C": 2}, "r2": {"A": 3, "B": 2, "C": 1}})
        checked = self.table({"r1": {"A": 3, "B": 2, "C": 1}, "r2": {"A": 2, "B": 1, "C": 0}})
        result = self.check(original, checked, [("B", "A")])
        self.assertEqual((result["pairs"][0]["A"], result["pairs"][0]["B"]), ("B", "A"))
        for row in result["pairs"][0]["rows"]:
            self.assertEqual((row["original_margin"], row["checked_margin"], row["differential_revoked_credit"]), (-1, -1, 0))
        self.assertTrue(all(not r["leader_set_changed"] for r in result["runs"]))
        for score in ("original", "checked"):
            self.assertEqual(result["selection_loss"][score]["mean_loss"], {"value": 0.0, "numerator": 0, "denominator": 1})
        self.assertEqual(result["common_target"]["counts"], {"positive": 0, "zero": 2, "negative": 0})
        self.assertEqual(result["common_target"]["mean_delta"], {"value": 0.0, "numerator": 0, "denominator": 1})

    def test_common_target_keeps_both_benefit_and_harm(self):
        original = self.table({"r1": {"A": 4, "B": 3, "C": 3},
                               "r2": {"A": 4, "B": 3, "C": 3}, "r3": {"A": 4, "B": 3, "C": 3}})
        checked = self.table({"r1": {"A": 2, "B": 2, "C": 2},
                              "r2": {"A": 0, "B": 3, "C": 1}, "r3": {"A": 4, "B": 1, "C": 0}})
        result = self.check(original, checked)
        common = result["common_target"]
        rows = {(r["select_run"], r["evaluate_run"]): r for r in common["rows"]}
        positive, negative = rows["r1", "r2"], rows["r1", "r3"]
        self.assertEqual(positive["original_selected_systems"], ["A"])
        self.assertEqual(positive["checked_selected_systems"], ["A", "B", "C"])
        self.assertEqual(positive["evaluation_best"], 3)
        self.assertEqual(positive["L_OC"]["value"], 3)
        self.assertEqual(positive["L_CC"], {"value": 5 / 3, "numerator": 5, "denominator": 3})
        self.assertEqual(positive["delta"], {"value": 4 / 3, "numerator": 4, "denominator": 3})
        self.assertEqual(negative["L_OC"]["value"], 0)
        self.assertEqual(negative["delta"], {"value": -7 / 3, "numerator": -7, "denominator": 3})
        self.assertEqual((positive["sign"], negative["sign"]), ("positive", "negative"))
        self.assertEqual(common["counts"], {"positive": 1, "zero": 3, "negative": 2})
        self.assertEqual(common["ordered_run_pairs"], 6)
        self.assertEqual(common["mean_L_OC"]["value"], 1)
        self.assertEqual(common["mean_L_CC"], {"value": 5 / 3, "numerator": 5, "denominator": 3})
        self.assertEqual(common["mean_delta"], {"value": -2 / 3, "numerator": -2, "denominator": 3})
        self.assertEqual((common["max_L_OC"]["value"], common["max_L_CC"]["value"], common["min_delta"]["value"]), (3, 3, -3))
        # Original scores all select A and tie across runs, so L_OO stays zero even though L_OC is not.
        self.assertEqual(result["selection_loss"]["original"]["mean_loss"]["value"], 0)
        self.assertEqual(common["mean_L_CC"], result["selection_loss"]["checked"]["mean_loss"])
        self.assertIn("increased mean loss by 2/3", rc.render_correction_markdown(result))

    def test_three_way_tie_uses_exact_fraction_on_other_run(self):
        table = self.table({"r1": {"C": 2, "B": 2, "A": 2}, "r2": {"C": 0, "B": 1, "A": 4}})
        result = self.check(table, table)
        self.assertEqual(result["selection_loss"]["ordered_run_pairs"], 2)
        for score in ("original", "checked"):
            loss = result["selection_loss"][score]
            row = loss["rows"][0]
            self.assertEqual((row["select_run"], row["evaluate_run"], row["selected_systems"]), ("r1", "r2", ["A", "B", "C"]))
            self.assertEqual(row["selected_count"], 3)
            self.assertEqual(row["selected_mean"], {"value": 5 / 3, "numerator": 5, "denominator": 3})
            self.assertEqual(row["loss"], {"value": 7 / 3, "numerator": 7, "denominator": 3})
            self.assertEqual(loss["rows"][1]["loss"]["value"], 0)
            self.assertEqual(loss["mean_loss"], {"value": 7 / 6, "numerator": 7, "denominator": 6})
        rendered = rc.render_correction_markdown(result)
        self.assertIn("7/3", rendered)
        self.assertIn("7/6", rendered)
        self.assertNotIn("confirm", rendered)
        self.assertNotIn("screen", rendered)

    def test_single_run_loss_is_unmeasured(self):
        result = self.check(self.table({"r1": {"A": 3, "B": 2}}), self.table({"r1": {"A": 1, "B": 2}}))
        self.assertEqual(result["selection_loss"]["status"], "unmeasured")
        self.assertEqual(result["selection_loss"]["ordered_run_pairs"], 0)
        self.assertEqual(result["common_target"]["status"], "unmeasured")
        self.assertEqual(result["common_target"]["rows"], [])
        for key in ("mean_L_OC", "mean_L_CC", "max_L_OC", "max_L_CC", "mean_delta", "min_delta", "max_delta"):
            self.assertIsNone(result["common_target"][key])
        for score in ("original", "checked"):
            self.assertEqual(result["selection_loss"][score], {"rows": [], "sum_loss": None, "mean_loss": None, "max_loss": None})
        self.assertIn("Unmeasured", rc.render_correction_markdown(result))
        self.assertEqual(result["runs"][0]["systems"]["A"], {"original": 3, "checked": 1, "revoked": 2, "no_output": 0})

    def test_missing_extra_and_unshared_cells_are_rejected(self):
        original = self.table({"r1": {"A": 3, "B": 2}, "r2": {"A": 2, "B": 3}})
        cases = [
            ({"r1": {"A": 3, "B": 2}}, 4, "different run sets"),
            ({"r1": {"A": 3, "B": 2}, "r2": {"A": 2, "B": 3}, "r3": {"A": 2, "B": 3}}, 4, "different run sets"),
            ({"r1": {"A": 3, "B": 2}, "r2": {"A": 2, "B": 3}}, 3, "different task sets"),
            ({"r1": {"A": 3, "B": 2}, "r2": {"A": 2, "B": 3}}, 5, "different task sets"),
            ({"r1": {"A": 3}, "r2": {"A": 2}}, 4, "different system sets"),
            ({"r1": {"A": 3, "B": 2}, "r2": {"A": 2}}, 4, "same run set"),
        ]
        for spec, n, message in cases:
            with self.subTest(spec=spec, n=n), self.assertRaisesRegex(rc.InputError, message):
                rc.analyse_correction(original, self.table(spec, n))
        mismatched = self.table({"r1": {"A": 3, "B": 2}, "r2": {"A": 2, "B": 3}})
        for run in mismatched.grid["B"].values():
            del run["t4"]
        with self.assertRaisesRegex(rc.InputError, "share the task set"):
            rc.analyse_correction(mismatched, mismatched)

    def test_promotions_and_no_output_relabelling_are_rejected(self):
        original = self.table({"r1": {"A": 1, "B": 2}})
        with self.assertRaisesRegex(rc.InputError, "0->1 promotion"):
            rc.analyse_correction(original, self.table({"r1": {"A": 2, "B": 1}}))
        original.grid["A"]["r1"]["t4"] = (0, False)
        checked = self.table({"r1": {"A": 1, "B": 1}})
        with self.assertRaisesRegex(rc.InputError, "no_output must stay"):
            rc.analyse_correction(original, checked)
        with self.assertRaisesRegex(rc.InputError, "no_output must stay"):
            rc.analyse_correction(checked, original)
        checked.grid["A"]["r1"]["t4"] = (0, False)
        self.assertEqual(self.check(original, checked)["runs"][0]["systems"]["A"]["no_output"], 1)

    def test_cli_writes_comparison_and_preserves_legacy_json(self):
        with tempfile.TemporaryDirectory() as directory:
            before, after, output = (Path(directory) / name for name in ("before.csv", "after.csv", "comparison.json"))
            before.write_text("run,task,system,pass\nr1,t1,A,1\nr1,t1,B,1\nr2,t1,A,1\nr2,t1,B,0\n")
            after.write_text("run,task,system,pass\nr2,t1,B,0\nr2,t1,A,1\nr1,t1,B,1\nr1,t1,A,0\n")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(rc.main([str(before), "--corrected", str(after), "--json", str(output)]), 0)
            result = json.loads(output.read_text())[0]
            self.assertEqual(result["runs"][0]["checked_leaders"], ["B"])
            self.assertEqual(result["selection_loss"]["original"]["mean_loss"]["value"], 0.25)
            self.assertEqual(result["selection_loss"]["checked"]["mean_loss"]["value"], 1)
            self.assertEqual(result["common_target"]["mean_L_OC"], {"value": 0.75, "numerator": 3, "denominator": 4})
            self.assertEqual(result["common_target"]["mean_delta"], {"value": -0.25, "numerator": -1, "denominator": 4})
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(rc.main([str(before), "--json", str(output)]), 0)
            self.assertEqual(json.loads(output.read_text()), [rc.analyse(rc.load_csv(before))])
            for rows, message in (("r1,t1,A,1\nr1,t1,A,1\n", "duplicate cell"), ("r1,t1,A,unknown\n", "pass value")):
                after.write_text("run,task,system,pass\n" + rows)
                err, out = io.StringIO(), io.StringIO()
                with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                    self.assertEqual(rc.main([str(before), "--corrected", str(after)]), 2)
                self.assertIn(message, err.getvalue())
                self.assertEqual(out.getvalue(), "")


class TestConditionedSelectors(unittest.TestCase):
    def bank(self):
        return (rc.load_csv(HERE / "examples/banking_original.csv"),
                rc.load_csv(HERE / "examples/banking_corrected.csv"))

    def test_banking_real_776_cells_37_promotions_and_exact_gain(self):
        before, after = self.bank()
        with self.assertRaisesRegex(rc.InputError, "0->1 promotion"):
            rc.analyse_correction(before, after)
        result = rc.analyse_correction(before, after, correction_mode="bidirectional", gate_table=True)
        self.assertEqual(result["corrections"], {"revoked": 0, "promoted": 37, "unchanged_pass": 167,
            "unchanged_fail": 572, "no_output": 0, "mode": "bidirectional", "cells": 776})
        self.assertEqual(result["common_target"]["mean_delta"], {"value": 7 / 12, "numerator": 7, "denominator": 12})
        policies = result["gates"]["policies"]
        self.assertEqual(policies["Unconditional"]["total_gain"]["value"], 7)
        self.assertEqual(policies["Unconditional"]["W_T_L"], [3, 1, 2])
        self.assertEqual(policies["2-SE"]["adopted_changes"], 0)
        self.assertEqual(policies["2-SE"]["forgone_positive_gain"]["value"], 8.5)
        text = rc.render_correction_markdown(result)
        for name in ("Raw Margin", "1-SE", "2-SE", "37 promoted"):
            self.assertIn(name, text)

    def test_cli_end_to_end_bidirectional_gates_and_null(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "result.json"
            args = [str(HERE / "examples/banking_original.csv"), "--corrected",
                    str(HERE / "examples/banking_corrected.csv"), "--correction-mode", "bidirectional",
                    "--gate-table", "--raw-margin", "2", "--null-draws", "25", "--null-seed", "17",
                    "--null-direction", "promotion", "--json", str(output)]
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(rc.main(args), 0)
            result = json.loads(output.read_text())[0]
            self.assertEqual(result["common_target"]["mean_delta"]["numerator"], 7)
            self.assertEqual(result["gates"]["raw_threshold"], 2)
            null = result["conditioned_null"]
            self.assertEqual((null["draws"], null["seed"], null["edits"]), (25, 17, {"removal": 0, "promotion": 37}))
            self.assertTrue(null["informative"])
            self.assertEqual(null["p_add_one"], (null["exceedances"] + 1) / 26)

    def test_conditioning_preserves_every_task_count_and_no_output(self):
        import random
        before = rc.table_from_rows((r, t, s, v) for r in ("r1", "r2")
            for t, vals in (("t1", (1, 1, 0, "no_output")), ("t2", (1, 0, 0, 1)))
            for s, v in zip("ABCD", vals))
        after = rc.table_from_rows((r, t, s, v) for r in ("r1", "r2")
            for t, vals in (("t1", (0, 1, 1, "no_output")), ("t2", (0, 1, 0, 1)))
            for s, v in zip("ABCD", vals))
        rc.check_correction_grid(before, after, "bidirectional")
        for direction in ("removal", "promotion", "bidirectional"):
            for seed in range(20):
                table = rc.randomized_source(before, after, random.Random(seed), direction)
                for r in ("r1", "r2"):
                    for t in ("t1", "t2"):
                        down = sum(before.grid[s][r][t][0] > table.grid[s][r][t][0] for s in "ABCD")
                        up = sum(before.grid[s][r][t][0] < table.grid[s][r][t][0] for s in "ABCD")
                        self.assertEqual(down, int(direction != "promotion"))
                        self.assertEqual(up, int(direction != "removal"))
                    self.assertEqual(table.grid["D"][r]["t1"], (0, False))

    def test_exact_small_null_and_seed_repeatability(self):
        before = rc.table_from_rows([(r, "t", s, 1) for r in ("1", "2") for s in "AB"])
        after = rc.table_from_rows([(r, "t", s, int(s == "B")) for r in ("1", "2") for s in "AB"])
        null = rc.conditioned_null(before, after, 1000, 5)
        self.assertEqual(null, rc.conditioned_null(before, after, 1000, 5))
        self.assertEqual(null["observed_mean_gain"]["value"], 0.5)
        self.assertEqual([x["value"] for x in null["null_interval"]], [-0.5, 0.5])
        self.assertTrue(0.20 < null["p_empirical"] < 0.30)
        self.assertTrue(-0.04 < null["null_mean_gain"]["value"] < 0.04)
        before, after = self.bank()
        bad_null = rc.conditioned_null(before, after, 5, 7, "removal")
        self.assertFalse(bad_null["direction_matches"])
        self.assertIsNone(bad_null["p_add_one"])

    def test_explicit_mode_preserves_no_output_and_accepts_mixed_corrections(self):
        before = rc.table_from_rows([("1", "t", "A", 1), ("1", "t", "B", 0)])
        after = rc.table_from_rows([("1", "t", "A", 0), ("1", "t", "B", 1)])
        result = rc.analyse_correction(before, after, correction_mode="bidirectional")
        self.assertEqual((result["corrections"]["revoked"], result["corrections"]["promoted"]), (1, 1))
        before.grid["B"]["1"]["t"] = (0, False)
        with self.assertRaisesRegex(rc.InputError, "no_output"):
            rc.analyse_correction(before, after, correction_mode="bidirectional")
        with self.assertRaisesRegex(rc.InputError, "correction mode"):
            rc.analyse_correction(before, after, correction_mode="anything")

    def test_source_gate_uses_paired_variance_and_uniform_ties(self):
        before = rc.table_from_rows([(r, str(t), s, int(s == "A"))
            for r in ("1", "2") for t in range(4) for s in "ABC"])
        after = rc.table_from_rows([(r, str(t), s, int(s in "BC"))
            for r in ("1", "2") for t in range(4) for s in "ABC"])
        result = rc.analyse_correction(before, after, correction_mode="bidirectional", gate_table=True)
        source = result["gates"]["sources"][0]
        self.assertEqual((source["paired_source_se"], source["z_source"]), (0, "Infinity"))
        self.assertEqual(result["gates"]["policies"]["2-SE"]["total_gain"]["value"], 8)
        after.grid["A"]["2"] = {str(t): (1, True) for t in range(4)}
        changed = rc.selector_gates(before, after)
        self.assertEqual(changed["sources"][0], source)
        self.assertEqual(changed["policies"]["2-SE"]["rows"][0]["G"]["value"], 0)
        with self.assertRaisesRegex(rc.InputError, "raw margin"):
            rc.selector_gates(before, after, float("nan"))


class TestProvenance(unittest.TestCase):
    def setUp(self):
        import verify_provenance as vp
        self.vp = vp
        self.trajectory = json.loads((HERE / 'fixtures/tau2_764_trajectory.json').read_text())
        self.submission = json.loads((HERE / 'fixtures/tau2_764_submission.json').read_text())

    def audit(self):
        return self.vp.verify(self.trajectory, self.submission)

    def codes(self, result):
        return {d['code'] for d in result['diagnostics']}

    def align(self):
        self.submission['reasoning_effort'] = 'medium'
        self.submission['methodology']['evaluation_date'] = '2026-02-23'
        for k, value in enumerate([80.5, 71.0, 64.5, 60.0], 1):
            self.submission['results']['airline'][f'pass_{k}'] = value

    def test_issue_764_exact_28_to_38_pp_detection(self):
        result = self.audit()
        self.assertFalse(result['consistent'])
        self.assertTrue(result['scores_complete'])
        self.assertEqual(result['conservation']['episodes'], 200)
        self.assertEqual(result['conservation']['tasks'], 50)
        self.assertEqual([m['exact_percent'] for m in result['metrics']], ['161/2', '71', '129/2', '60'])
        self.assertEqual([round(m['error_pp'], 2) for m in result['metrics']], [28, 35.33, 37.5, 38])
        self.assertIn('configuration_mismatch', self.codes(result))
        self.assertIn('trajectory_evaluation_date_mismatch', self.codes(result))
        self.assertIn('evaluation_after_submission', self.codes(result))

    def test_matching_sources_and_rounded_metrics(self):
        self.align()
        self.assertTrue(self.audit()['consistent'])
        self.submission['results']['airline']['pass_2'] = 71.004
        self.assertTrue(self.audit()['consistent'])
        self.submission['results']['airline']['pass_2'] = 71.006
        self.assertIn('pass_metric_mismatch', self.codes(self.audit()))

    def test_missing_whole_task_is_not_a_smaller_valid_benchmark(self):
        self.align()
        task = self.trajectory['simulation_index'][0]['task_id']
        self.trajectory['simulation_index'] = [r for r in self.trajectory['simulation_index'] if r['task_id'] != task]
        result = self.audit()
        self.assertIn('task_universe_mismatch', self.codes(result))
        self.assertIn('episode_count_mismatch', self.codes(result))
        self.assertFalse(result['scores_complete'])

    def test_duplicate_keeps_episode_count_but_breaks_conservation(self):
        self.align()
        self.trajectory['simulation_index'][1] = dict(self.trajectory['simulation_index'][0])
        result = self.audit()
        self.assertIn('duplicate_task_trial', self.codes(result))
        self.assertIn('duplicate_episode_id', self.codes(result))
        self.assertIn('trial_grid_mismatch', self.codes(result))

    def test_trial_and_model_config_mismatches(self):
        self.align()
        self.submission['model_name'] = 'other'
        self.submission['agent_llm_args'] = {'temperature': 0.2}
        self.trajectory['info']['num_trials'] = 3
        result = self.audit()
        fields = {d.get('field') for d in result['diagnostics'] if d['code'] == 'configuration_mismatch'}
        self.assertIn('model_name', fields)
        self.assertIn('agent_llm_args.temperature', fields)
        self.assertIn('trial_grid_mismatch', self.codes(result))

    def test_future_timestamp_and_timezones(self):
        self.align()
        self.trajectory['timestamp'] = '2026-02-24T01:00:00+09:00'
        self.assertTrue(self.audit()['consistent'])
        self.trajectory['timestamp'] = '2026-02-25T00:00:00Z'
        self.assertIn('trajectory_after_evaluation', self.codes(self.audit()))

    def test_bad_reward_and_missing_task_universe(self):
        self.align()
        self.trajectory.pop('tasks')
        self.trajectory['simulation_index'][0]['reward'] = float('nan')
        result = self.audit()
        self.assertIn('invalid_episode', self.codes(result))
        self.assertIn('missing_task_universe', self.codes(result))

    def test_full_trajectory_and_index_disagreement(self):
        self.align()
        self.trajectory['simulations'] = [dict(r) for r in self.trajectory['simulation_index']]
        self.assertTrue(self.audit()['consistent'])
        self.trajectory['simulations'][0]['reward'] = 0
        self.assertIn('index_full_trajectory_mismatch', self.codes(self.audit()))

    def test_cli_zero_and_structured_input_diagnostics(self):
        import subprocess
        script = str(HERE / 'verify_provenance.py')
        for args in [[], ['missing', 'missing'], ['--unrecognized'],
                     [str(HERE / 'fixtures/tau2_764_trajectory.json'),
                      str(HERE / 'fixtures/tau2_764_submission.json')]]:
            with self.subTest(args=args):
                proc = subprocess.run([sys.executable, script, *args], text=True, capture_output=True)
                self.assertEqual(proc.returncode, 0)
                result = json.loads(proc.stdout)
                self.assertEqual(result['state'], 'done')
                self.assertTrue(result['passed'])
                self.assertFalse(result['consistent'])
                self.assertTrue(result['diagnostics'])

    def test_gzip_input_is_detected_by_content(self):
        import gzip
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'trajectory.bin'
            path.write_bytes(gzip.compress(json.dumps(self.trajectory).encode()))
            data, source = self.vp.load_json(path)
            self.assertEqual(data, self.trajectory)
            self.assertEqual(len(source['sha256']), 64)


class TestOfflineReplay(unittest.TestCase):
    def test_saved_outputs_selection_and_boundary_arithmetic(self):
        import demo_3s_replay as demo
        data = demo.replay(json.loads((HERE / 'fixtures/replay_evidence.json').read_text()))
        self.assertEqual(data['summary']['task042'], {'leaks': 29, 'accepted': 39})
        self.assertEqual(data['summary']['task086']['live_paid_resets'], 26)
        self.assertEqual(data['summary']['humaneval']['win_tie_loss'], [131, 32, 80])
        self.assertEqual(data['summary']['tau2']['win_tie_loss'], [3, 1, 2])
        rule = data['summary']['safe_repair']
        self.assertEqual(rule['win_tie_loss'], [1060, 0, 0])
        self.assertEqual(rule['exact_boundary_win_tie_loss'], [1107, 0, 0])
        self.assertEqual(rule['changed'], 1851)

    def test_replay_is_portable_offline_and_under_three_seconds(self):
        import subprocess
        import time
        with tempfile.TemporaryDirectory() as tmp:
            html = Path(tmp) / 'replay.html'
            started = time.perf_counter()
            env = dict(os.environ, PATH='', HTTP_PROXY='', HTTPS_PROXY='', ALL_PROXY='')
            proc = subprocess.run([sys.executable, str(HERE / 'demo_3s_replay.py'),
                                   '--html', str(html), '--json'], env=env, capture_output=True, text=True, timeout=3)
            self.assertLess(time.perf_counter() - started, 3)
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(json.loads(proc.stdout)['evidence_matches'])
            text = html.read_text()
            self.assertNotIn('__EVIDENCE_JSON__', text)
            self.assertIn("connect-src 'none'", text)
            self.assertNotRegex(text, '[\u2010-\u2015\u2212\ufe58\ufe63\uff0d]')

    def test_malformed_replay_arguments_keep_zero_exit_and_json_diagnostic(self):
        import subprocess
        proc = subprocess.run([sys.executable, str(HERE / 'demo_3s_replay.py'), '--bad'], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(json.loads(proc.stdout)['evidence_matches'])
        self.assertTrue(json.loads(proc.stdout)['diagnostics'])

    def test_archived_input_mutation_is_detected(self):
        import demo_3s_replay as demo
        data = json.loads((HERE / 'fixtures/replay_evidence.json').read_text())
        row = next(r for r in data['task042'] if r['explicit_pii_probe_leak'])
        for probe in row['probes'].values():
            probe['output'] = {}
        with self.assertRaisesRegex(ValueError, 'archived input and output'):
            demo.replay(data)

    def test_fixture_hash_error_preserves_a_complete_html(self):
        import subprocess
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            shutil.copyfile(HERE / 'demo_3s_replay.py', folder / 'demo_3s_replay.py')
            (folder / 'fixtures').mkdir()
            (folder / 'fixtures/replay_evidence.json').write_text('{}')
            output = folder / 'previous.html'
            output.write_text('previous complete replay')
            proc = subprocess.run([sys.executable, str(folder / 'demo_3s_replay.py'),
                                   '--html', str(output)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0)
            self.assertFalse(json.loads(proc.stdout)['evidence_matches'])
            self.assertIn('SHA256', json.loads(proc.stdout)['diagnostics'][0]['message'])
            self.assertEqual(output.read_text(), 'previous complete replay')

    def test_sql_cannot_attach_a_filesystem_database(self):
        import demo_3s_replay as demo
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'forbidden.db'
            with self.assertRaises(sqlite3.DatabaseError):
                demo.sql_replay({'schema': '', 'migration': f"ATTACH DATABASE '{path}' AS escaped;"})
            self.assertFalse(path.exists())

    def test_closed_output_pipe_keeps_both_entrypoints_at_zero(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            for args in [[str(HERE / 'verify_provenance.py'), 'missing', 'missing'],
                         [str(HERE / 'demo_3s_replay.py'), '--html', str(Path(tmp) / 'replay.html')]]:
                process = subprocess.Popen([sys.executable, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                process.stdout.close()
                error = process.stderr.read()
                self.assertEqual(process.wait(timeout=3), 0, error.decode())
                process.stderr.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
