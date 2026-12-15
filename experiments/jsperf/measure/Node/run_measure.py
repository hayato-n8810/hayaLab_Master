"""Node 環境の実行時間・割り当て量計測
decide_batch_size.py が書き出したハーネスを test ごとに直列実行する
実行時間計測用 `bench_<i>.time.js` と 割り当て量計測用 `bench_<i>.mem.js` を実行
全プロセスすべて成功した場合だけ success とし、失敗した時点でそのテストの残りのプロセスは実行しない。

実行結果の分類:
- success: 全プロセスが正常終了し結果ファイルが書かれた
- error: node が異常終了 / 結果ファイルが書かれなかった (program の実行時例外、OOM 等) / ハーネスがない
- timeout: 1 ラウンドが round_timeout_sec を超えた or プロセスが時間内に終わらなかった

入力:
- `outputs/jsperf/measure/Node/batch_plan.jsonl` (計測対象とバッチサイズ)`- `data/jsPerf/Node/harness/<slug_id>/bench_<i>.time.js`, `bench_<i>.mem.js`

出力: `outputs/jsperf/measure/Node/` (分割時は `.shard{i}`、`--resume` 時は `_retry` 系列)
- `results.jsonl`
- `summary.json`
"""

import argparse
import json
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path

import hayalab
from hayalab.config import PathConfig
from hayalab.config.jsperf_config import MEASURE_PROCESSES, MEASURE_ROUNDS, MEASURE_WARMUP_ROUNDS, NODE_BIN, ROUND_TIMEOUT_SEC
from hayalab.jsperf import measure as jsperf_measure

# --- Constants ------------------------------------------------------
PROGRESS_EVERY: int = 100
MODES = (
    # (モード名, ハーネスの拡張子, 実行関数)
    ("time", "time.js", jsperf_measure.run_time_harness),
    ("mem", "mem.js", jsperf_measure.run_mem_harness),
)


# --- Helpers (per-record worker) -----------------------------------
def _measure(slug_id: str, test_idx: int, batch_size: int, harness_root: Path, round_timeout_sec: int) -> dict:
    """1 test の time ハーネスを 10 プロセス、続けて mem ハーネスを 10 プロセス実行する.

    Args:
        slug_id: ベンチマークの slug_id。
        test_idx: test のインデックス。
        batch_size: ハーネスに埋め込まれたバッチサイズ (結果に記録する)。
        harness_root: ハーネスの置き場のルート。
        round_timeout_sec: 1 ラウンドのタイムアウト秒。

    Returns:
        results.jsonl の 1 行分の dict。
    """
    start = time.perf_counter()
    series: dict[str, dict[str, list[int]]] = {"time": {}, "mem": {}}
    status, failed_at, err = "success", "", ""
    with tempfile.TemporaryDirectory() as tmp:
        for mode, ext, run_harness in MODES:
            harness = harness_root / slug_id / f"bench_{test_idx}.{ext}"
            if not harness.exists():
                status, failed_at, err = "error", f"{mode}#1", f"harness not found: {harness}"
                break
            for k in range(1, MEASURE_PROCESSES + 1):
                run = run_harness(harness, Path(tmp) / f"{mode}.result.json", round_timeout_sec)
                if run.status != "success":
                    status, failed_at, err = run.status, f"{mode}#{k}", run.error
                    break
                series[mode][f"process{k:02d}"] = run.data["values"]
            if failed_at:
                break
    return {
        "slug_id": slug_id,
        "test_idx": test_idx,
        "env": "node",
        "status": status,
        "elapsed_sec": time.perf_counter() - start,
        "batch_size": batch_size,
        "warmup": MEASURE_WARMUP_ROUNDS,
        "rounds": MEASURE_ROUNDS,
        "time_ns": series["time"],
        "alloc_bytes": series["mem"],
        "failed_at": failed_at,
        "failed_error": err,
    }


def _is_done(r: dict, redo_status: set[str], batch_plan: dict[tuple[str, int], int]) -> bool:
    """--resume で計測済みとみなすレコードかを判定する.

    Args:
        r: results の 1 行。
        redo_status: 計測済みとみなさない status の集合。
        batch_plan: (slug_id, test_idx) -> バッチサイズ。

    Returns:
        status が redo_status になく、batch_size が batch_plan と一致するなら True。
    """
    return r["status"] not in redo_status and r.get("batch_size") == batch_plan.get((r["slug_id"], r["test_idx"]))


# --- Main flow -----------------------------------------------------
if __name__ == "__main__":
    # --- Section 1: 引数・パス解決・実行環境の確認 ---
    parser = argparse.ArgumentParser(description="Node 実行時間・割り当て量計測 (ベンチ単位シャード対応).")
    parser.add_argument("--shard", type=int, default=0, help="担当シャード番号 (0-based)")
    parser.add_argument("--num-shards", type=int, default=1, help="総シャード数 (1 = 分割なし)")
    parser.add_argument("--resume", action="store_true", help="既存 results を参照し、未計測分のみを results_retry へ出力する")
    parser.add_argument("--redo-status", default="", help="--resume 時に再計測対象へ含める status のカンマ区切り (例: error)")
    parser.add_argument("--round-timeout-sec", type=int, default=ROUND_TIMEOUT_SEC, help="1 ラウンドのタイムアウト秒")
    args = parser.parse_args()
    if not (0 <= args.shard < args.num_shards):
        raise SystemExit(f"invalid shard: shard={args.shard} num_shards={args.num_shards}")

    CONFIG = PathConfig()
    OUT: Path = CONFIG.outputs / "jsperf" / "measure" / "Node"
    BATCH_PLAN: Path = OUT / "batch_plan.jsonl"
    HARNESS_ROOT: Path = CONFIG.data / "jsPerf" / "Node" / "harness"
    if not BATCH_PLAN.exists():
        raise SystemExit(f"missing input: {BATCH_PLAN}")

    probe = subprocess.run(
        [NODE_BIN, "-p", "process.version + ' ' + typeof require('v8').getHeapStatistics().total_allocated_bytes"],
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0 or not probe.stdout.strip().endswith(" number"):
        raise SystemExit(f"v8.getHeapStatistics().total_allocated_bytes is unavailable: {probe.stdout.strip()} {probe.stderr.strip()}")
    print(f"[measure-node] node {probe.stdout.split()[0]}: total_allocated_bytes available")

    suffix = f".shard{args.shard}" if args.num_shards > 1 else ""
    results_path = OUT / f"results{suffix}.jsonl"
    summary_path = OUT / f"summary{suffix}.json"

    # --- Section 2: 計測対象の列挙 ---
    batch_plan: dict[tuple[str, int], int] = {(r["slug_id"], r["test_idx"]): r["batch_size"] for r in hayalab.read_jsonl(BATCH_PLAN)}

    # --- Section 3: 担当テストの決定 (同一 slug_id は同一シャード = 同一コア) ---
    redo_status: set[str] = {s.strip() for s in args.redo_status.split(",") if s.strip()}
    done_keys: set[tuple[str, int]] | None = None
    if args.resume:
        # 本計測の成果物は参照のみ。再計測分は別系列へ出して原本を保全する
        results_path = OUT / f"results_retry{suffix}.jsonl"
        summary_path = OUT / f"summary_retry{suffix}.json"
        # 全シャードが同じ done 集合を見るよう、参照元は全コンテナ共通のファイルに限る
        done_keys = set()
        for path in (*sorted(OUT.glob("results.shard*.jsonl")), OUT / "results.jsonl", OUT / "result_retry.jsonl"):
            if path.exists():
                done_keys |= {(r["slug_id"], r["test_idx"]) for r in hayalab.read_jsonl(path) if _is_done(r, redo_status, batch_plan)}
        print(f"[measure-node] shard {args.shard}: resume: done {len(done_keys)} tests (redo_status={sorted(redo_status)})")

    shard_keys = jsperf_measure.shard_test_keys(batch_plan, args.num_shards, args.shard, done_keys)
    if args.resume and results_path.exists():
        # 同一セッション内で自分が落ちた場合の再開分だけを取り除く (シャード割当には影響しない)
        mine = {(r["slug_id"], r["test_idx"]) for r in hayalab.read_jsonl(results_path) if _is_done(r, redo_status, batch_plan)}
        shard_keys = [k for k in shard_keys if k not in mine]
    print(f"[measure-node] shard {args.shard}/{args.num_shards}: {len(shard_keys)} tests (round timeout={args.round_timeout_sec}s)")

    # --- Section 4: 直列実行 (逐次追記) ---
    # --resume で既存の再計測分があるときは追記モードにし、途中まで計測済みの分を失わない
    append = args.resume and results_path.exists()
    start = time.perf_counter()
    results: list[dict] = []
    with open(results_path, "a" if append else "w", encoding="utf-8") as fp:
        for i, (slug_id, test_idx) in enumerate(shard_keys, 1):
            rec = _measure(slug_id, test_idx, batch_plan[(slug_id, test_idx)], HARNESS_ROOT, args.round_timeout_sec)
            results.append(rec)
            fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fp.flush()
            if i % PROGRESS_EVERY == 0:
                print(f"[measure-node] shard {args.shard}: {i}/{len(shard_keys)}  {dict(Counter(r['status'] for r in results))}")
    elapsed_sec = time.perf_counter() - start

    # --- Section 5: 確定版 (重複排除 + ソート) 書き戻し ---
    # 追記モードでは過去分も含めてファイルから読み直し、同一キーは後勝ちで一意化する
    if append:
        results = list(hayalab.read_jsonl(results_path))
    by_key = {(r["slug_id"], r["test_idx"]): r for r in results}
    results = sorted(by_key.values(), key=lambda r: (r["slug_id"], r["test_idx"]))
    hayalab.write_jsonl(results_path, results)

    # --- Section 6: 集計 (summary) ---
    status_counts: Counter[str] = Counter(r["status"] for r in results)
    summary = {
        "env": "node",
        "phase": "measure",
        "shard": args.shard,
        "num_shards": args.num_shards,
        "round_timeout_sec": args.round_timeout_sec,
        "elapsed_sec": elapsed_sec,
        "total_tests": len(results),
        "status_counts": {k: status_counts.get(k, 0) for k in ("success", "error", "timeout")},
    }
    hayalab.write_json(summary_path, summary)

    # --- Section 7: 進捗レポート ---
    print(f"[measure-node] shard {args.shard}/{args.num_shards} done, elapsed: {elapsed_sec:.1f}s")
    print(f"[measure-node] status_counts: {summary['status_counts']}")
    print(f"[measure-node] outputs: {results_path}")
