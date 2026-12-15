"""jsPerf Node 計測ハーネスの生成ユニット群。

program 本体を `function _iteration_unit() { ... }` に埋め込み (require ブロックはその外に 1 度だけ置く)、
1 ラウンド = `_iteration_unit()` をバッチサイズ回呼ぶ計測ハーネスの JavaScript ソースを返す。
いずれも `node <harness> <out.json> <round_timeout_sec>` で実行し、結果を out.json へ書き出す。
1 ラウンドが round_timeout_sec を超えると `{"round_timeout": true}` を書いて終了する。

- common: 引数の受け取り、require ブロック、本体、結果の書き出し、タイムアウト判定 (他の 3 つの土台)
- calibration: 呼び出し回数を倍々にして合計 >= MIN_ESTIMATE_NS で 1 回あたり時間 t_cold を推定し、
  warmup_batch_size = min(BATCH_SIZE_CAP, max(1, ceil(TARGET_ROUND_NS / t_cold))) で
  MEASURE_WARMUP_ROUNDS ラウンドのウォームアップ後、同様に t_warm を推定して
  required_batch_size = max(1, ceil(TARGET_ROUND_NS / t_warm)) を書き出す。
- time: バッチサイズを埋め込み、ウォームアップ後に各ラウンドの合計時間
  (`process.hrtime.bigint()` の差, ns 整数) を MEASURE_ROUNDS 個書き出す。
- mem: time と同じ流れで、各ラウンドの前後の `v8.getHeapStatistics().total_allocated_bytes`
  の差を書き出す。V8 はこのカウンタを割り当てバッファの確保時にバッファ全体の大きさで加算するため、
  `MEM_NODE_FLAGS` (`--no-inline-new`) を付けた node で実行する前提。

ハーネスの実行と書き出し先の決定は呼び出し側 (hayalab.jsperf.measure / experiments/jsperf/measure/**) が行う。
"""

from hayalab.config.jsperf_config import (
    BATCH_SIZE_CAP,
    MEASURE_ROUNDS,
    MEASURE_WARMUP_ROUNDS,
    MIN_ESTIMATE_NS,
    TARGET_ROUND_NS,
)

__all__ = [
    "build_common_harness",
    "build_calibration_harness",
    "build_time_harness",
    "build_mem_harness",
]

_TIME_ROUND = (
    "function __time_round(n) {\n  const t0 = process.hrtime.bigint();\n  for (let i = 0; i < n; i++) _iteration_unit();\n  const dt = process.hrtime.bigint() - t0;\n  __check(dt);\n  return dt;\n}\n"
)


def _measure_loop(round_fn: str, batch_size: int) -> str:
    """ウォームアップ → 計測ループ (time / mem 共通)."""
    return (
        f"for (let r = 0; r < {MEASURE_WARMUP_ROUNDS}; r++) {round_fn}({batch_size});\n"
        "const __values = [];\n"
        f"for (let r = 0; r < {MEASURE_ROUNDS}; r++) __values.push(Number({round_fn}({batch_size})));\n"
        "__write({ values: __values });\n"
    )


def build_common_harness(require_block: str, program: str) -> str:
    """3 種類のハーネスに共通する土台を生成する (非 strict で評価).

    引数 (`<out.json> <round_timeout_sec>`) の受け取り、require ブロック、`_iteration_unit()` に
    埋め込んだ本体、結果を書き出す `__write(obj)`、1 ラウンドのタイムアウト判定 `__check(dt_ns)` を含む。

    Args:
        require_block: npm の require ブロック (node 素版なら空文字)。
        program: step1 program の中身 (無加工)。

    Returns:
        ハーネスの土台の内容。
    """
    return (
        "const __fs = require('fs');\n"
        "const [__out_path, __round_timeout_arg] = process.argv.slice(2);\n"
        "const __ROUND_TIMEOUT_NS = BigInt(__round_timeout_arg) * 1000000000n;\n"
        f"{require_block}"
        "function _iteration_unit() {\n"
        f"{program}\n"
        "}\n"
        "function __write(obj) { __fs.writeFileSync(__out_path, JSON.stringify(obj)); }\n"
        "function __check(dt) { if (dt > __ROUND_TIMEOUT_NS) { __write({ round_timeout: true }); process.exit(0); } }\n"
    )


def build_calibration_harness(require_block: str, program: str) -> str:
    """バッチサイズを決めるための calibration ハーネスを生成する.

    Args:
        require_block: npm の require ブロック (node 素版なら空文字)。
        program: step1 program の中身 (無加工)。

    Returns:
        ハーネスの内容。結果は {t_cold_ns, warmup_batch_size, t_warm_ns, required_batch_size}。
    """
    return (
        build_common_harness(require_block, program) + _TIME_ROUND + "function __estimate() {\n"
        "  for (let n = 1; ; n *= 2) {\n"
        "    const dt = __time_round(n);\n"
        f"    if (dt >= {MIN_ESTIMATE_NS}n) return Number(dt) / n;\n"
        "  }\n"
        "}\n"
        "const t_cold_ns = __estimate();\n"
        f"const warmup_batch_size = Math.min({BATCH_SIZE_CAP}, Math.max(1, Math.ceil({TARGET_ROUND_NS} / t_cold_ns)));\n"
        f"for (let r = 0; r < {MEASURE_WARMUP_ROUNDS}; r++) __time_round(warmup_batch_size);\n"
        "const t_warm_ns = __estimate();\n"
        f"const required_batch_size = Math.max(1, Math.ceil({TARGET_ROUND_NS} / t_warm_ns));\n"
        "__write({ t_cold_ns, warmup_batch_size, t_warm_ns, required_batch_size });\n"
    )


def build_time_harness(require_block: str, program: str, batch_size: int) -> str:
    """バッチサイズを埋め込んだ実行時間計測ハーネスを生成する.

    Args:
        require_block: npm の require ブロック (node 素版なら空文字)。
        program: step1 program の中身 (無加工)。
        batch_size: 1 ラウンドの呼び出し回数。

    Returns:
        ハーネスの内容。結果は {"values": [各ラウンドの合計時間 ns]}。
    """
    return build_common_harness(require_block, program) + _TIME_ROUND + _measure_loop("__time_round", batch_size)


def build_mem_harness(require_block: str, program: str, batch_size: int) -> str:
    """バッチサイズを埋め込んだ割り当て量計測ハーネスを生成する.

    `MEM_NODE_FLAGS` (`--no-inline-new`) を付けた node で実行する前提。

    Args:
        require_block: npm の require ブロック (node 素版なら空文字)。
        program: step1 program の中身 (無加工)。
        batch_size: 1 ラウンドの呼び出し回数。

    Returns:
        ハーネスの内容。結果は {"values": [各ラウンドの割り当てバイト数]}。
    """
    return (
        build_common_harness(require_block, program) + "const __v8 = require('v8');\n"
        "function __alloc_round(n) {\n"
        "  const t0 = process.hrtime.bigint();\n"
        "  const a0 = __v8.getHeapStatistics().total_allocated_bytes;\n"
        "  for (let i = 0; i < n; i++) _iteration_unit();\n"
        "  const a1 = __v8.getHeapStatistics().total_allocated_bytes;\n"
        "  __check(process.hrtime.bigint() - t0);\n"
        "  return a1 - a0;\n"
        "}\n" + _measure_loop("__alloc_round", batch_size)
    )
