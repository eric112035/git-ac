"""Compare sequential patch reads with batch classification on an isolated fixture."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import git_ac as ac


def prepare(repo: Path, binaries: int, texts: int) -> None:
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    for index in range(binaries):
        (repo / f"image-{index:05}.dat").write_bytes(b"\0" + index.to_bytes(8) + b"x" * 4096)
    for index in range(texts):
        (repo / f"note-{index:05}.md").write_text(f"第 {index} 項設計規範\n" * 500, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)


def measure(repo: Path, *, sequential: bool) -> tuple[float, list[ac.DiffUnit], ac.MessagePlan]:
    started = time.monotonic()
    with ac.analysis_time_limit(600):
        source = ac.staged_diff_source(repo)
        changes = ac.list_changes(repo, source)
        if sequential:
            # The fixture contains only regular text and binary files, no path exclusions.
            units = [
                ac.make_diff_unit(change, None, ac.read_change_diff(repo, change, source))
                for change in changes
            ]
        else:
            units = ac.build_diff_units(repo, changes, source)
        ac.ensure_diff_source_unchanged(repo, source)
        plan = ac.build_fast_plan(units, ac.DEFAULT_AICHAT_PROMPT_BYTES)
        ac.analysis_metrics(units, plan, False, ac.FAST_MAX_CALLS, ac.FAST_MAX_TIME)
    return time.monotonic() - started, units, plan


def main() -> None:
    parser = argparse.ArgumentParser(description="離線比較逐檔循序讀取與批次分類、平行讀取，不呼叫模型。")
    parser.add_argument("--binary", type=ac.positive_integer, default=256)
    parser.add_argument("--text", type=ac.positive_integer, default=32)
    args = parser.parse_args()
    workspace = ROOT / ".test-workspace" / "tmp"
    workspace.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=workspace) as directory:
        repo = Path(directory) / "repo"
        repo.mkdir()
        for key in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR"):
            os.environ.pop(key, None)
        os.environ.update(HOME=directory, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, LC_ALL="C")
        prepare(repo, args.binary, args.text)
        before, reference, plan = measure(repo, sequential=True)
        after, units, new_plan = measure(repo, sequential=False)
        if len(units) != args.binary + args.text or sum(u.exclusion_reason is None for u in units) != args.text:
            raise SystemExit("合成案例的檔案分類或數量不符。")
        if units != reference or new_plan != plan:
            raise SystemExit("分析證據或快速模式選樣不一致。")
        print(f"二進位 {args.binary} 個，文字 {args.text} 個。分析證據和快速模式選樣一致。")
        print(f"逐檔循序 {before:.3f} 秒，批次分類及平行讀取 {after:.3f} 秒，加速 {before/after:.2f} 倍。")
        if new_plan.sampled:
            metrics = ac.analysis_metrics(units, new_plan, False, ac.FAST_MAX_CALLS, ac.FAST_MAX_TIME)
            if not metrics["sampled_lines"]:
                raise SystemExit("快速模式未選入任何合成文字的增刪內容。")
            print(f"代表片段涵蓋 {metrics['sampled_files']} 個檔案、{metrics['sampled_lines']} 行非空白增刪內容，"
                  f"共 {metrics['sampled_fragments']} 個片段。")


if __name__ == "__main__":
    main()
