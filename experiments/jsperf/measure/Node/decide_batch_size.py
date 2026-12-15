"""ベンチマークで共通のバッチサイズを決め、計測用ハーネスを書き出す (プロセスは起動しない).

calibration が success のテストを対象に、ベンチマークごとに
batch_size = min(BATCH_SIZE_CAP, max(required_batch_size)) を求め、ベンチマーク内の全対象テストへ
同じバッチサイズを割り当てる (上限に当たったかは batch_size = BATCH_SIZE_CAP で分かる)。
対象のテストが 2 件未満のベンチマークはペアが作れないため除外し、理由を記録する。

決まったバッチサイズを埋め込んだ実行時間計測用 (`.time.js`) と割り当て量計測用 (`.mem.js`) の
ハーネスを test ごとに書き出す。書き出し先は毎回作り直すため、計測対象から外れたテストの古い
ハーネスは残らない。run_measure.py はこれらを実行するだけで、ハーネスは作らない。

入力:
- `outputs/jsperf/measure/Node/calibration.jsonl` (merge_shards.py --phase calibration の出力)
- `outputs/jsperf/setup/step5/node_programs.jsonl`

出力:
- `outputs/jsperf/measure/Node/batch_plan.jsonl`: (slug_id, test_idx, batch_size, batch_size_basis_tests)。
  (slug_id, test_idx) 昇順。batch_size_basis_tests はバッチサイズの決定に使ったテストの test_idx 昇順リスト
- `outputs/jsperf/measure/Node/batch_plan_excluded.jsonl`: (slug_id, reason, success_tests, failed_tests)。slug_id 昇順
- `data/jsPerf/Node/harness/<slug_id>/bench_<i>.time.js`, `bench_<i>.mem.js`
  (`node bench_<i>.time.js <out.json> <round_timeout_sec>`、
  `node --no-inline-new bench_<i>.mem.js <out.json> <round_timeout_sec>` で実行できる)
"""

import shutil
from collections import defaultdict
from pathlib import Path

import hayalab
from hayalab.config import PathConfig
from hayalab.config.jsperf_config import BATCH_SIZE_CAP
from hayalab.jsperf import harness as jsperf_harness

# --- Constants -----------------------------------------------------
MIN_TESTS: int = 2  # ペアに必要な最小テスト数

# --- Main flow -----------------------------------------------------
if __name__ == "__main__":
    # --- Section 1: パス解決 ---
    CONFIG = PathConfig()
    OUT: Path = CONFIG.outputs / "jsperf" / "measure" / "Node"
    CALIBRATION: Path = OUT / "calibration.jsonl"
    PROGRAMS: Path = CONFIG.outputs / "jsperf" / "setup" / "step5" / "node_programs.jsonl"
    HARNESS_ROOT: Path = CONFIG.data / "jsPerf" / "Node" / "harness"
    for p in (CALIBRATION, PROGRAMS):
        if not p.exists():
            raise SystemExit(f"missing input: {p}")

    # --- Section 2: ベンチマークごとに calibration 結果をまとめる ---
    by_slug: dict[str, list[dict]] = defaultdict(list)
    for r in hayalab.read_jsonl(CALIBRATION):
        by_slug[r["slug_id"]].append(r)

    # --- Section 3: 共通のバッチサイズの決定 ---
    plan: list[dict] = []
    excluded: list[dict] = []
    for slug_id in sorted(by_slug):
        tests = sorted(by_slug[slug_id], key=lambda r: r["test_idx"])
        ok = [r for r in tests if r["status"] == "success"]
        if len(ok) < MIN_TESTS:
            excluded.append(
                {
                    "slug_id": slug_id,
                    "reason": "insufficient_success_tests",
                    "success_tests": [r["test_idx"] for r in ok],
                    "failed_tests": [r["test_idx"] for r in tests if r["status"] != "success"],
                }
            )
            continue
        batch_size = min(BATCH_SIZE_CAP, max(r["required_batch_size"] for r in ok))
        basis = [r["test_idx"] for r in ok]
        plan.extend({"slug_id": slug_id, "test_idx": r["test_idx"], "batch_size": batch_size, "batch_size_basis_tests": basis} for r in ok)

    # --- Section 4: batch_plan の出力 ---
    hayalab.write_jsonl(OUT / "batch_plan.jsonl", plan)
    hayalab.write_jsonl(OUT / "batch_plan_excluded.jsonl", excluded)

    # --- Section 5: 計測用ハーネスの書き出し (書き出し先は作り直す) ---
    planned = {(r["slug_id"], r["test_idx"]): r["batch_size"] for r in plan}
    programs: dict[tuple[str, int], dict] = {(r["slug_id"], r["test_idx"]): r for r in hayalab.read_jsonl(PROGRAMS) if (r["slug_id"], r["test_idx"]) in planned}
    missing = sorted(set(planned) - set(programs))
    if missing:
        raise SystemExit(f"programs not found in {PROGRAMS}: {missing[:10]} ({len(missing)} tests)")
    # バインドマウントのため中身だけを消す (ディレクトリ自体はコンテナから消せない)
    HARNESS_ROOT.mkdir(parents=True, exist_ok=True)
    for child in HARNESS_ROOT.iterdir():
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    for (slug_id, test_idx), batch_size in sorted(planned.items()):
        rec = programs[(slug_id, test_idx)]
        dst = HARNESS_ROOT / slug_id
        dst.mkdir(exist_ok=True)
        (dst / f"bench_{test_idx}.time.js").write_text(jsperf_harness.build_time_harness(rec["require_block"], rec["program"], batch_size), encoding="utf-8")
        (dst / f"bench_{test_idx}.mem.js").write_text(jsperf_harness.build_mem_harness(rec["require_block"], rec["program"], batch_size), encoding="utf-8")

    # --- Section 6: 進捗レポート ---
    capped = len({r["slug_id"] for r in plan if r["batch_size"] == BATCH_SIZE_CAP})
    print(f"[decide-batch-size] benchmarks: {len(by_slug)}  planned: {len(by_slug) - len(excluded)} ({len(plan)} tests, capped: {capped})  excluded: {len(excluded)}")
    print(f"[decide-batch-size] outputs: {OUT / 'batch_plan.jsonl'}, {OUT / 'batch_plan_excluded.jsonl'}, {HARNESS_ROOT}")
