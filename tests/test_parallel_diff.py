from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

import test_integration as integration
sys.path.insert(0, str(integration.PROJECT_ROOT / "src"))
import git_ac as ac


class NumstatTests(unittest.TestCase):
    def test_matches_nul_delimited_paths_not_display_names_or_order(self):
        changes = [
            ac.FileChange("R094", ("old\nfile", "new\tfile")),
            ac.FileChange("M", ("old\nfile -> new\tfile",)),
            ac.FileChange("C100", ("a", "b")),
        ]
        raw = b"1\t2\told\nfile -> new\tfile\0-\t-\t\0a\0b\0-\t-\t\0old\nfile\0new\tfile\0"
        self.assertEqual(ac.binary_changes(raw, changes), {changes[0].paths, changes[2].paths})

    def test_rejects_malformed_missing_duplicate_and_unexpected_entries(self):
        for raw in (b"", b"0\t1\tx", b"-\t2\tx\0", b"0\t1\t\0x\0", b"1\t0\ty\0",
                    b"0\t1\tx\0-\t-\tx\0"):
            with self.subTest(raw=raw), self.assertRaises(ac.GitAcError):
                ac.binary_changes(raw, [ac.FileChange("M", ("x",))])


class ParallelDiffTests(unittest.TestCase):
    setUp = integration.GitAcIntegrationTests.setUp
    tearDown = integration.GitAcIntegrationTests.tearDown
    git = integration.GitAcIntegrationTests.git
    run_cli = integration.GitAcIntegrationTests.run_cli
    model_calls = integration.GitAcIntegrationTests.model_calls
    commit_count = integration.GitAcIntegrationTests.commit_count

    def stage_files(self, count):
        for i in range(count):
            (self.repo / f"file-{i:03}.txt").write_text(f"FACT_INPUT_{i}\n" * 100)
        self.git("add", "-A")
        source = ac.staged_diff_source(self.repo)
        return source, ac.list_changes(self.repo, source)

    def test_cancellation_poll_does_not_lose_partial_output(self):
        code = "import time; print('first',flush=True); time.sleep(0.45); print('last')"
        with ac.analysis_time_limit(5):
            result = ac.run_external(
                [sys.executable, "-c", code], cancelled=threading.Event(),
                cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        self.assertEqual(result.stdout, b"first\nlast\n")

    def test_bounded_out_of_order_reads_preserve_evidence_and_plans(self):
        source, changes = self.stage_files(35)
        original_read = ac.read_change_diff
        original_make = ac.make_diff_unit
        expected = [
            original_make(change, None, original_read(self.repo, change, source))
            for change in changes
        ]
        first_wave = threading.Barrier(8, timeout=5)
        release_first = threading.Event()
        consumed = []
        submitted = []

        class CountingPool(ac.ThreadPoolExecutor):
            def submit(pool, fn, repo, change, *args, **kwargs):
                submitted.append(change)
                self.assertLessEqual(len(submitted) - len(consumed), 8)
                return super().submit(fn, repo, change, *args, **kwargs)

        def read(repo, change, *args, **kwargs):
            if change in changes[:8]:
                first_wave.wait()
            if change == changes[0]:
                self.assertTrue(release_first.wait(5))
            return original_read(repo, change, *args, **kwargs)

        def consume(change, *args):
            consumed.append(change)
            release_first.set()
            return original_make(change, *args)

        with patch.object(ac, "ThreadPoolExecutor", CountingPool), \
             patch.object(ac, "read_change_diff", read), patch.object(ac, "make_diff_unit", consume):
            actual = ac.build_diff_units(self.repo, changes, source)
        self.assertEqual(submitted, changes)
        self.assertNotEqual(consumed[0], changes[0])
        self.assertEqual(actual, expected)
        for build in (ac.build_fast_plan, ac.build_message_plan):
            self.assertEqual(build(actual, 24000), build(expected, 24000))

    def test_classification_handles_renames_literal_paths_and_exclusions(self):
        (self.repo / "old\tname").write_text("original\n" * 20)
        (self.repo / "deleted").write_text("deleted\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        (self.repo / "old\tname").rename(self.repo / "new\nname")
        (self.repo / "deleted").unlink()
        (self.repo / ".gitattributes").write_text("generated.* linguist-generated=true\nforced -diff\n")
        (self.repo / "generated.bin").write_bytes(b"\0generated")
        (self.repo / "generated.txt").write_text("generated contents\n")
        (self.repo / "forced").write_text("text marked binary\n")
        (self.repo / "picture.txt").write_bytes(b"\0image")
        (self.repo / "package-lock.json").write_text("lock\n")
        (self.repo / "small.min.js").write_text("minified\n")
        (self.repo / "fake.png").write_text("normal text\n")
        (self.repo / "a*.txt").write_text("literal path\n")
        (self.repo / "another.txt").write_text("separate file\n")
        (self.repo / ":(exclude)*").write_text("literal magic\n")
        source, changes = self.stage_files(0)
        (self.repo / "fake.png").write_bytes(b"\0unstaged")
        with patch.object(ac, "read_change_diff", wraps=ac.read_change_diff) as reader:
            units = ac.build_diff_units(self.repo, changes, source)
        calls = [call.args[1].paths[-1] for call in reader.call_args_list]
        self.assertCountEqual(calls, [".gitattributes", "new\nname", "generated.txt", "fake.png",
                                      "a*.txt", "another.txt", ":(exclude)*"])
        by_name = {unit.source: unit for unit in units}
        self.assertIn("old\tname -> new\nname", by_name)
        self.assertIn("literal path", by_name["a*.txt"].text)
        self.assertNotIn("separate file", by_name["a*.txt"].text)
        self.assertIn("literal magic", by_name[":(exclude)*"].text)
        self.assertIn("normal text", by_name["fake.png"].text)
        self.assertEqual(by_name["generated.bin"].exclusion_reason, "linguist-generated 建置產物")
        self.assertNotIn("generated contents", by_name["generated.txt"].text)
        self.assertGreater(by_name["generated.txt"].original_bytes, ac.utf8_size(by_name["generated.txt"].text))
        for name in ("picture.txt", "forced"):
            self.assertEqual(by_name[name].exclusion_reason, "二進位檔案")
        self.assertEqual(by_name["deleted"].exclusion_reason, "刪除檔案")
        self.assertEqual(by_name["package-lock.json"].exclusion_reason, "lockfile")
        self.assertEqual(by_name["small.min.js"].exclusion_reason, "minified 檔案")

    def test_binary_rename_mode_and_generated_headers_match_individual_diffs(self):
        for name in ("old\tname", "mode", "other"):
            (self.repo / name).write_bytes(b"\0" + name.encode())
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        (self.repo / "old\tname").rename(self.repo / "new\nname")
        (self.repo / "mode").chmod(0o755)
        (self.repo / "other").write_bytes(b"\0changed")
        (self.repo / ".gitattributes").write_text("built.bin linguist-generated\n")
        (self.repo / "built.bin").write_bytes(b"\0built")
        source, changes = self.stage_files(0)
        expected = [
            ac.make_diff_unit(c, "linguist-generated 建置產物" if c.paths[-1] == "built.bin" else None,
                              ac.read_change_diff(self.repo, c, source))
            for c in changes
        ]
        with patch.object(ac, "read_change_diff", wraps=ac.read_change_diff) as reader:
            self.assertEqual(ac.build_diff_units(self.repo, changes, source), expected)
        self.assertEqual([call.args[1].paths[-1] for call in reader.call_args_list], [".gitattributes"])

    def test_large_binary_snapshot_skips_every_individual_patch_and_limits_output(self):
        for i in range(256):
            (self.repo / f"asset-{i:03}.dat").write_bytes(b"\0" + str(i).encode())
        source, changes = self.stage_files(0)
        with patch.object(ac, "read_diff_list", wraps=ac.read_diff_list) as listing, \
             patch.object(ac, "read_change_diff", side_effect=AssertionError("unexpected patch")), \
             patch.object(ac, "ThreadPoolExecutor", side_effect=AssertionError("unexpected pool")):
            units = ac.build_diff_units(self.repo, changes, source)
        self.assertEqual(listing.call_count, 1)
        self.assertEqual(listing.call_args.args[-1], "--numstat")
        self.assertTrue(all(u.exclusion_reason == "二進位檔案" for u in units))
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commit_count(), 1)
        self.assertEqual(self.git("rev-parse", "HEAD^{tree}").stdout.strip(), source.snapshot)
        self.assertIn("二進位 256", result.stderr)
        self.assertIn("另有 246 個檔案未列出", result.stderr)
        self.assertEqual(result.stderr.count(".dat"), 10)
        self.assertIn("git show --summary", result.stdout)
        self.assertLessEqual(len(result.stdout.splitlines()), 13)

    def test_simulation_preview_estimate_and_reword_keep_separate_sources(self):
        (self.repo / "text").write_text("FACT_SOURCE\n")
        (self.repo / "media").write_bytes(b"\0binary")
        for flag in ("-p", "-e"):
            result = self.run_cli(flag)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("二進位 1 個，需讀取 diff 1 個", result.stderr)
            self.assertIn("分析完成", result.stderr)
            self.assertNotIn("正在", result.stdout)
            self.assertEqual(self.git("diff", "--cached", "--name-only").stdout, "")
        self.assertEqual(len(self.model_calls()), 1)
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        (self.repo / "media").write_text("FACT_STAGED\n")
        self.git("add", "-A")
        before = self.git("write-tree").stdout
        result = self.run_cli("-r", "-p")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("二進位 1 個，需讀取 diff 1 個", result.stderr)
        self.assertEqual(self.model_calls()[-1]["input_fact_markers"], ["FACT_SOURCE"])
        self.assertEqual(self.git("write-tree").stdout, before)

    def git_wrapper(self, action):
        # Only the isolated CLI sees this shim. Run real Git for everything but patch reads.
        real_git = shutil.which("git")
        wrapper = self.case_dir / "git"
        wrapper.write_text(f"""#!/usr/bin/env python3
import os, signal, subprocess, sys, time
from pathlib import Path
if '--unified=3' not in sys.argv:
    os.execv({real_git!r}, ['git', *sys.argv[1:]])
if {action!r} == 'mutate':
    if sys.argv[-1] == 'file-000.txt':
        Path('added.txt').write_text('concurrent edit')
        subprocess.run([{real_git!r}, 'add', 'added.txt'], check=True)
    os.execv({real_git!r}, ['git', *sys.argv[1:]])
pid_file = Path(__file__).with_name('child.pid')
if sys.argv[-1] == 'file-000.txt':
    child = subprocess.Popen([sys.executable, '-c', 'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(15)'])
    pid_file.write_text(str(child.pid))
elif sys.argv[-1] == 'file-001.txt':
    for _ in range(300):
        if pid_file.exists():
            break
        time.sleep(0.01)
    if {action!r} == 'fail':
        sys.exit(7)
    if {action!r} == 'cancel':
        os.kill(os.getppid(), signal.SIGINT)
time.sleep(15)
""")
        wrapper.chmod(0o700)
        return {"PATH": os.pathsep.join((str(self.case_dir), str(integration.FAKE_BIN), os.environ["PATH"]))}

    def test_index_mutation_during_parallel_read_prevents_generation(self):
        self.stage_files(12)
        result = self.run_cli(extra_env=self.git_wrapper("mutate"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("分析期間 staged snapshot 已改變", result.stderr)
        self.assertEqual(self.model_calls(), [])
        self.assertEqual(self.commit_count(), 0)
        self.assertEqual(self.git("show", ":added.txt").stdout, "concurrent edit")

    def check_cleanup(self, action):
        source, _ = self.stage_files(20)
        env = self.git_wrapper(action)
        limit = "2" if action == "timeout" else "10"
        started = time.monotonic()
        result = self.run_cli("-T", limit, "-m", "PRIVATE_GUIDANCE", "-p", extra_env=env)
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual(result.returncode, 130 if action == "cancel" else 1, result.stderr)
        self.assertNotIn("PRIVATE_GUIDANCE", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.model_calls(), [])
        self.assertEqual(self.git("write-tree").stdout.strip(), source.snapshot)
        pid = int((self.case_dir / "child.pid").read_text())
        for _ in range(40):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail("diff child survived cleanup")
        return result.stderr

    def test_worker_failure_cancels_running_siblings(self):
        self.assertIn("讀取 diff 失敗", self.check_cleanup("fail"))

    def test_interrupt_cancels_running_siblings(self):
        self.assertIn("已取消", self.check_cleanup("cancel"))

    def test_diff_timeout_reports_phase_count_and_redacted_retry(self):
        error = self.check_cleanup("timeout")
        self.assertIn("逾時階段：讀取 diff 與整理文字 0/20", error)
        self.assertIn("模型呼叫次數：0", error)
        self.assertNotIn("模型程序已清理", error)
        self.assertIn("可重試：git ac -T 300 --message <原參考資訊> -p", error)
