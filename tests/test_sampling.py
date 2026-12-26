from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import time
import tracemalloc
import unittest
from unittest.mock import patch

import run_real_backend_eval as evaluation
import test_integration as integration

sys.path.insert(0, str(integration.PROJECT_ROOT / "src"))
import git_ac as ac


class SamplingTests(unittest.TestCase):
    def test_byte_boundary_includes_separators_and_reserved_repair(self):
        guidance = ac.PromptGuidance(message="多語頁面🙂")
        units = [ac.DiffUnit("a", "狀態"), ac.DiffUnit("b", "@@ -1 +1 @@\n-old\n+新🙂\n")]
        complete = "\n\n".join(unit.text for unit in units)
        exact = max(
            ac.utf8_size(ac.prompt_for("final", complete, guidance)),
            ac.utf8_size(ac.prompt_for("repair", complete, guidance, validation_error="x" * 160)),
        )
        fitted = ac.build_fast_plan(units, exact, guidance)
        self.assertFalse(fitted.sampled)
        self.assertEqual(fitted.full_payload, complete)
        self.assertEqual(ac.analysis_metrics(units, fitted, False, 2, 120)["omitted_bytes"], 0)
        self.assertFalse(ac.final_payload_fits(complete, exact - 1, guidance))

    def test_oversized_snapshot_does_not_allocate_whole_payload_or_line(self):
        text = "@@ -0,0 +1 @@\n+start" + "x" * (4 * 1024 * 1024) + "end\n"
        units = [ac.DiffUnit(f"{i}.txt", text) for i in range(12)]
        tracemalloc.start()
        try:
            plan = ac.build_fast_plan(units, 24000)
            stats = ac.analysis_metrics(units, plan, False, 2, 120)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 4 * 1024 * 1024)
        self.assertEqual(stats["prepared_bytes"], len(text) * len(units) + 22)
        self.assertEqual(stats["included_bytes"] + stats["omitted_bytes"], len(text) * len(units))
        self.assertEqual(stats["sampled_lines"], 12)
        self.assertEqual(stats["sampled_files"], 12)
        self.assertEqual(stats["sampled_fragments"], 12)
        self.assertIn("+start", plan.full_payload)
        self.assertIn("end\n", plan.full_payload)
        self.assertIn("單行省略", plan.full_payload)

    def test_hunk_coordinates_and_true_change_lines_only(self):
        unit = ac.DiffUnit("a\nb.md", (
            "diff --git a/file b/file\n--- a/file\n+++ b/file\n"
            "@@ -1,2 +1,2 @@ method\n context only\n-old\n+new\n"
            "+  \n-\t\n---deleted\n+++added\n"
            "diff --git a/next b/next\n--- a/next\n+++ b/next\n"
            "@@ -8 +8 @@ other\n+tail"
        ))
        fragments = list(ac.sample_fragments(unit))
        self.assertEqual(len(fragments), 3)
        self.assertIn("文字行 6-7；@@ -1,2 +1,2 @@ method", fragments[0][0])
        self.assertIn("文字行 16-16；@@ -8 +8 @@ other", fragments[1][0])
        self.assertEqual([part.split("\n", 1)[1] for part, _ in fragments],
                         ["-old\n+new\n", "+tail", "---deleted\n+++added\n"])
        for part, size in fragments:
            self.assertEqual(ac.utf8_size(part.split("\n", 1)[1]), size)
            self.assertIn(r'a\nb.md', part)
            self.assertNotIn("context only", part)
            self.assertLessEqual(ac.utf8_size(part), 1024)

    def test_mixed_groups_are_stable_and_not_starved_by_path_order(self):
        def changed(name, status, marker):
            body = "@@ -0,0 +1 @@\n+" + marker + "🙂" * 1000 + "尾端\n"
            return ac.DiffUnit(name, body, status=status)

        units = [changed(f"a{i:03}.md", "A", "docs") for i in range(300)]
        units.extend([
            changed("z.HTML", "A", "markup"), changed("z.md", "M", "edited"),
            changed("z.svg", "A", "icon"), changed("old.md -> z.py", "R090", "renamed"),
            ac.DiffUnit("z.dat", "@@ -0,0 +1 @@\n+hidden\n", exclusion_reason="二進位檔案"),
        ])
        plan = ac.build_fast_plan(units, 12000)
        self.assertEqual(plan.full_payload, ac.build_fast_plan(units[::-1], 12000).full_payload)
        self.assertTrue(ac.final_payload_fits(plan.full_payload, 12000))
        for marker in ("docs", "markup", "edited", "icon", "renamed"):
            self.assertIn("+" + marker, plan.full_payload)
        self.assertNotIn("hidden", plan.full_payload)
        self.assertNotIn("�", plan.full_payload)
        self.assertIn("尾端", plan.full_payload)
        self.assertEqual(plan.included_bytes[-1], 0)
        self.assertGreater(plan.omitted_paths, 0)

    def test_metadata_only_and_empty_hunks_never_fabricate_evidence(self):
        units = [ac.DiffUnit(f"old{i} -> new{i}", "diff --git a/a b/b\nrename to b\n", status="R100")
                 for i in range(500)]
        units.append(ac.DiffUnit("blank", "@@ -1 +1 @@\n- \n+\n"))
        plan = ac.build_fast_plan(units, 8000)
        self.assertTrue(plan.sampled)
        self.assertIn("R100", plan.full_payload)
        self.assertEqual(plan.sampled_lines, 0)
        self.assertEqual(sum(plan.included_bytes), 0)
        self.assertNotIn("[來源：", plan.full_payload)

    def test_full_mode_keeps_middle_content_without_sampling(self):
        unit = ac.DiffUnit("rules", "@@ -1 +1 @@\n" + "+first\n" * 2000 + "+middle\n" + "+last\n" * 2000)
        with patch.object(ac, "sample_fragments", side_effect=AssertionError("unexpected sampling")):
            plan = ac.build_message_plan([unit], 8000)
        self.assertGreater(len(plan.map_groups), 1)
        self.assertEqual("".join(group.partition("\n")[2] for group in plan.map_groups), unit.text)
        stats = ac.analysis_metrics([unit], plan, True, 12, 300)
        self.assertEqual(stats["omitted_bytes"], 0)
        self.assertEqual(stats["payload_bytes"], ac.utf8_size(unit.text))

    def test_token_counter_checks_complete_templates_before_sampling(self):
        units = [ac.DiffUnit("a", "中文🙂" * 8000), ac.DiffUnit("b", "tail")]
        guidance = ac.PromptGuidance(message="保留數字 10%")
        complete = "\n\n".join(unit.text for unit in units)
        calls = []

        def count_parts(parts):
            calls.append("".join(parts))
            return 1000

        plan = ac.build_fast_plan(units, ac.TokenBudget(lambda _: 1000, count_parts=count_parts), guidance)
        self.assertEqual(plan.full_payload, complete)
        self.assertEqual(calls, [ac.prompt_for("final", complete, guidance),
                                 ac.prompt_for("repair", complete, guidance, validation_error="")])
        with patch.dict(os.environ, {"PATH": f"{integration.FAKE_BIN}{os.pathsep}{os.environ['PATH']}",
                                     "GIT_AC_FAKE_FM_MODE": "success"}):
            with ac.analysis_time_limit(5):
                count = ac.AfmBackend.count_parts(iter(calls))
        self.assertEqual(count, sum(map(len, calls)))

    def test_streamed_token_counter_respects_repair_reserve_and_deadline(self):
        units = [ac.DiffUnit("a.txt", "@@ -0,0 +1 @@\n+" + "字" * 10000)]
        counts = iter((1000, 3001 - ac.MAX_REPAIR_VALIDATION_ERROR_BYTES))
        budget = ac.TokenBudget(lambda _: 1000, count_parts=lambda _: next(counts))
        self.assertTrue(ac.build_fast_plan(units, budget).sampled)

        with patch.dict(os.environ, {"PATH": f"{integration.FAKE_BIN}{os.pathsep}{os.environ['PATH']}",
                                     "GIT_AC_FAKE_FM_MODE": "token-stalled"}):
            started = time.monotonic()
            with ac.analysis_time_limit(1), self.assertRaises(ac.AnalysisTimeoutError):
                ac.AfmBackend.count_parts(iter(["x" * (4 * 1024 * 1024)]))
            self.assertLess(time.monotonic() - started, 3)

    def test_large_ground_truth_facts_and_travel_evidence_reach_final(self):
        cases = [evaluation.ground_truth_cases(180)[-1], evaluation.synthetic_travel_case()]
        for case in cases:
            with self.subTest(case=case.name), tempfile.TemporaryDirectory(dir=integration.TEST_WORKSPACE) as temp:
                repo, tree = evaluation.initialize_repo(Path(temp), case)
                source = ac.staged_diff_source(repo)
                units = ac.build_diff_units(repo, ac.list_changes(repo, source), source)
                guidance = ac.PromptGuidance(message=case.guidance)
                plan = ac.build_fast_plan(units, 24000, guidance)
                self.assertTrue(plan.sampled)
                self.assertTrue(ac.final_payload_fits(plan.full_payload, 24000, guidance))
                self.assertEqual(ac.staged_snapshot(repo), tree)
                if case.required_facts:
                    self.assertEqual(set(evaluation.FACT_RE.findall(plan.full_payload)), set(case.required_facts))
                else:
                    for value in ("zh-TW", '"en"', '"it"', "44px", "switchLanguage", "切換語言", "尚未執行"):
                        self.assertIn(value, plan.full_payload)
                    self.assertNotIn("data:font", plan.full_payload)
                    self.assertNotIn("未變更上下文", plan.full_payload)

    def test_reversed_first_last_markers_do_not_count_as_a_range(self):
        facts = ("FACT_A", "FACT_B", "FACT_C")
        self.assertEqual(evaluation.covered_facts("FACT_C 到 FACT_A", facts), {"FACT_A", "FACT_C"})
        self.assertEqual(evaluation.covered_facts("FACT_A 到 FACT_C", facts), set(facts))
