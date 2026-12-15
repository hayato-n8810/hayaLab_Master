"""Node 計測のバッチサイズを決めるための calibration 実行 (Selakovic & Pradel 2016 §2.3 準拠).

step5 の `node_programs.jsonl` (require_block + program) から test ごとに calibration ハーネス
(`hayalab.jsperf.harness.build_calibration_harness`) を一時ディレクトリに作り、1 プロセスずつ
直列実行する (計測はコア競合を避けるため並列化しない)。npm 版の require 依存はコンテナ構築時に
/opt/npm へインストール済みで、NODE_PATH がその node_modules を指す (Dockerfile 参照)。
共通のバッチサイズの決定とハーネスの書き出しは decide_batch_size.py が行う。

実行結果の分類:
- success: プロセスが正常終了し結果ファイルが書かれた
- error: node が異常終了 / 結果ファイルが書かれなかった (program の実行時例外、OOM 等)
- timeout: 1 ラウンドが round_timeout_sec を超えた、またはプロセスが 15 ラウンド分の時間内に
  終わらなかった

`--num-shards N --shard i` でベンチ単位にシャード分割する (同一 slug_id は同一シャード = 同一コア)。
`--resume` は既存の calibration を読み取り専用で参照し、未完了のベンチだけを全シャードへ再配分して
`calibration_retry` 系列へ出力する。`--redo-status error` のように status を指定すると、その status の
レコードは完了済みでも未計測扱いにする。結果は完了順に逐次追記し、終了時に (slug_id, test_idx)
ソートの確定版を書き戻す。

入力: `outputs/jsperf/setup/step5/node_programs.jsonl`

出力: `outputs/jsperf/measure/Node/` (分割時は `.shard{i}`、`--resume` 時は `_retry` 系列)
- `calibration.jsonl`: (slug_id, test_idx, env, status, elapsed_sec, t_cold_ns, warmup_batch_size,
  t_warm_ns, required_batch_size, failed_error)
- `summary_calibration.json`: 集計 (status 内訳、経過時間)
"""

import argparse
import json
import tempfile
import time
from collections import Counter
from pathlib import Path

import hayalab
from hayalab.config import PathConfig
from hayalab.config.jsperf_config import ROUND_TIMEOUT_SEC
from hayalab.jsperf import harness as jsperf_harness
from hayalab.jsperf import measure as jsperf_measure

# --- Constants ------------------------------------------------------
PROGRESS_EVERY: int = 100


# --- Helpers (per-record worker) -----------------------------------
def _calibrate(rec: dict, round_timeout_sec: int) -> dict:
    """1 test の calibration ハーネスを一時ディレクトリに作って 1 プロセス実行する.

    Args:
        rec: node_programs.jsonl の 1 行 (slug_id, test_idx, require_block, program)。
        round_timeout_sec: 1 ラウンドのタイムアウト秒。

    Returns:
        calibration.jsonl の 1 行分の dict。
    """
    start = time.perf_counter()
    with tempfile.TemporaryDirectory() as tmp:
        harness = Path(tmp) / f"bench_{rec['test_idx']}.calibration.js"
        harness.write_text(jsperf_harness.build_calibration_harness(rec["require_block"], rec["program"]), encoding="utf-8")
        run = jsperf_measure.run_calibration_harness(harness, Path(tmp) / "calibration.result.json", round_timeout_sec)
    return {
        "slug_id": rec["slug_id"],
        "test_idx": rec["test_idx"],
        "env": "node",
        "status": run.status,
        "elapsed_sec": time.perf_counter() - start,
        "t_cold_ns": run.data.get("t_cold_ns"),
        "warmup_batch_size": run.data.get("warmup_batch_size"),
        "t_warm_ns": run.data.get("t_warm_ns"),
        "required_batch_size": run.data.get("required_batch_size"),
        "failed_error": run.error,
    }


# --- Main flow -----------------------------------------------------
if __name__ == "__main__":
    # --- Section 1: 引数・パス解決 ---
    parser = argparse.ArgumentParser(description="Node 計測のバッチサイズを決めるための calibration 実行 (ベンチ単位シャード対応).")
    parser.add_argument("--shard", type=int, default=0, help="担当シャード番号 (0-based)")
    parser.add_argument("--num-shards", type=int, default=1, help="総シャード数 (1 = 分割なし)")
    parser.add_argument("--resume", action="store_true", help="既存 calibration を参照し、未計測分のみを calibration_retry へ出力する")
    parser.add_argument("--redo-status", default="", help="--resume 時に再計測対象へ含める status のカンマ区切り (例: error)")
    parser.add_argument("--round-timeout-sec", type=int, default=ROUND_TIMEOUT_SEC, help="1 ラウンドのタイムアウト秒")
    args = parser.parse_args()
    if not (0 <= args.shard < args.num_shards):
        raise SystemExit(f"invalid shard: shard={args.shard} num_shards={args.num_shards}")

    CONFIG = PathConfig()
    PROGRAMS: Path = CONFIG.outputs / "jsperf" / "setup" / "step5" / "node_programs.jsonl"
    OUT: Path = CONFIG.outputs / "jsperf" / "measure" / "Node"
    OUT.mkdir(parents=True, exist_ok=True)
    if not PROGRAMS.exists():
        raise SystemExit(f"missing input: {PROGRAMS}")

    suffix = f".shard{args.shard}" if args.num_shards > 1 else ""
    results_path = OUT / f"calibration{suffix}.jsonl"
    summary_path = OUT / f"summary_calibration{suffix}.json"

    # --- Section 2: 計測対象の列挙 ---
    programs: dict[tuple[str, int], dict] = {
        (r["slug_id"], r["test_idx"]): {"slug_id": r["slug_id"], "test_idx": r["test_idx"], "require_block": r["require_block"], "program": r["program"]} for r in hayalab.read_jsonl(PROGRAMS)
    }

    # --- Section 3: 担当テストの決定 (同一 slug_id は同一シャード = 同一コア) ---
    redo_status: set[str] = {s.strip() for s in args.redo_status.split(",") if s.strip()}
    done_keys: set[tuple[str, int]] | None = None
    if args.resume:
        # 本計測の成果物は参照のみ。再計測分は別系列へ出して原本を保全する
        results_path = OUT / f"calibration_retry{suffix}.jsonl"
        summary_path = OUT / f"summary_calibration_retry{suffix}.json"
        # 全シャードが同じ done 集合を見るよう、参照元は全コンテナ共通のファイルに限る
        done_keys = set()
        for path in (*sorted(OUT.glob("calibration.shard*.jsonl")), OUT / "calibration.jsonl", OUT / "calibration_retry.jsonl"):
            if path.exists():
                done_keys |= {(r["slug_id"], r["test_idx"]) for r in hayalab.read_jsonl(path) if r["status"] not in redo_status}
        print(f"[calibration-node] shard {args.shard}: resume: done {len(done_keys)} tests (redo_status={sorted(redo_status)})")

    shard_keys = jsperf_measure.shard_test_keys(programs, args.num_shards, args.shard, done_keys)
    if args.resume and results_path.exists():
        # 同一セッション内で自分が落ちた場合の再開分だけを取り除く (シャード割当には影響しない)
        mine = {(r["slug_id"], r["test_idx"]) for r in hayalab.read_jsonl(results_path) if r["status"] not in redo_status}
        shard_keys = [k for k in shard_keys if k not in mine]
    print(f"[calibration-node] shard {args.shard}/{args.num_shards}: {len(shard_keys)} tests (round timeout={args.round_timeout_sec}s)")

    # --- Section 4: 直列実行 (逐次追記) ---
    # --resume で既存の再計測分があるときは追記モードにし、途中まで計測済みの分を失わない
    append = args.resume and results_path.exists()
    start = time.perf_counter()
    results: list[dict] = []
    with open(results_path, "a" if append else "w", encoding="utf-8") as fp:
        for i, key in enumerate(shard_keys, 1):
            rec = _calibrate(programs[key], args.round_timeout_sec)
            results.append(rec)
            fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fp.flush()
            if i % PROGRESS_EVERY == 0:
                print(f"[calibration-node] shard {args.shard}: {i}/{len(shard_keys)}  {dict(Counter(r['status'] for r in results))}")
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
        "phase": "calibration",
        "shard": args.shard,
        "num_shards": args.num_shards,
        "round_timeout_sec": args.round_timeout_sec,
        "elapsed_sec": elapsed_sec,
        "total_tests": len(results),
        "status_counts": {k: status_counts.get(k, 0) for k in ("success", "error", "timeout")},
    }
    hayalab.write_json(summary_path, summary)

    # --- Section 7: 進捗レポート ---
    print(f"[calibration-node] shard {args.shard}/{args.num_shards} done, elapsed: {elapsed_sec:.1f}s")
    print(f"[calibration-node] status_counts: {summary['status_counts']}")
    print(f"[calibration-node] outputs: {results_path}")
