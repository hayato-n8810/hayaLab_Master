"""jsPerf 計測のシャード割当とハーネス実行のユニット群。

計測対象ベンチをシャード (= 専有 CPU コア) へ振り分ける純粋関数と、hayalab.jsperf.harness が
生成したハーネスを node で 1 プロセス実行して結果を回収する関数を提供する。
ハーネス・結果ファイルのパスの決定や結果の集約は呼び出し側 (experiments/jsperf/measure/**) に閉じる。
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import NamedTuple

from hayalab.config.jsperf_config import MEASURE_ROUNDS, MEASURE_WARMUP_ROUNDS, MEM_NODE_FLAGS, NODE_BIN

__all__ = [
    "assign_shard_slugs",
    "incomplete_slugs",
    "shard_test_keys",
    "HarnessRun",
    "run_calibration_harness",
    "run_time_harness",
    "run_mem_harness",
]

STDERR_HEAD_BYTES: int = 8192  # stderr の一時ファイルから読み出す先頭バイト数
ERROR_HEAD_CHARS: int = 1000  # HarnessRun.error に残す文字数


class HarnessRun(NamedTuple):
    """ハーネス 1 プロセスの実行結果.

    Attributes:
        status: "success" / "error" (異常終了・結果なし) / "timeout" (ラウンドまたはプロセスの時間切れ)。
        data: success のときの結果 (calibration は推定値、time / mem は {"values": [...]})。それ以外は空。
        error: error のときの stderr の先頭。それ以外は空文字。
    """

    status: str
    data: dict
    error: str


def _run_harness(harness: Path, out_path: Path, round_timeout_sec: int, node_flags: tuple[str, ...]) -> HarnessRun:
    """ハーネスを node で 1 プロセス実行して結果ファイルを回収する (プロセス全体は 15 ラウンド分で打ち切る)."""
    out_path.unlink(missing_ok=True)
    # 本体の stdout は捨て、stderr は一時ファイルへ逃がして先頭だけを読む
    with tempfile.TemporaryFile() as err_fp:
        try:
            proc = subprocess.run(
                [NODE_BIN, *node_flags, str(harness), str(out_path), str(round_timeout_sec)],
                stdout=subprocess.DEVNULL,
                stderr=err_fp,
                timeout=round_timeout_sec * (MEASURE_WARMUP_ROUNDS + MEASURE_ROUNDS),
            )
        except subprocess.TimeoutExpired:
            return HarnessRun("timeout", {}, "")
        if proc.returncode != 0 or not out_path.exists():
            err_fp.seek(0)
            return HarnessRun("error", {}, err_fp.read(STDERR_HEAD_BYTES).decode("utf-8", errors="replace")[:ERROR_HEAD_CHARS])
    data = json.loads(out_path.read_text(encoding="utf-8"))
    if data.get("round_timeout"):
        return HarnessRun("timeout", {}, "")
    return HarnessRun("success", data, "")


def run_calibration_harness(harness: Path, out_path: Path, round_timeout_sec: int) -> HarnessRun:
    """バッチサイズを決めるための calibration ハーネスを 1 プロセス実行する.

    Args:
        harness: `build_calibration_harness` の出力を書いたファイル。
        out_path: ハーネスが結果を書き出すパス (実行前に消す)。
        round_timeout_sec: 1 ラウンドのタイムアウト秒。

    Returns:
        実行結果。
    """
    return _run_harness(harness, out_path, round_timeout_sec, ())


def run_time_harness(harness: Path, out_path: Path, round_timeout_sec: int) -> HarnessRun:
    """実行時間計測ハーネスを 1 プロセス実行する.

    Args:
        harness: `build_time_harness` の出力を書いたファイル。
        out_path: ハーネスが結果を書き出すパス (実行前に消す)。
        round_timeout_sec: 1 ラウンドのタイムアウト秒。

    Returns:
        実行結果。
    """
    return _run_harness(harness, out_path, round_timeout_sec, ())


def run_mem_harness(harness: Path, out_path: Path, round_timeout_sec: int) -> HarnessRun:
    """割り当て量計測ハーネスを `MEM_NODE_FLAGS` (`--no-inline-new`) 付きで 1 プロセス実行する.

    Args:
        harness: `build_mem_harness` の出力を書いたファイル。
        out_path: ハーネスが結果を書き出すパス (実行前に消す)。
        round_timeout_sec: 1 ラウンドのタイムアウト秒。

    Returns:
        実行結果。
    """
    return _run_harness(harness, out_path, round_timeout_sec, MEM_NODE_FLAGS)


def assign_shard_slugs(slugs: Iterable[str], num_shards: int, shard: int) -> set[str]:
    """ベンチ (slug_id) をシャードへ均等に振り分け、指定シャードの担当分を返す.

    同一 slug_id は必ず単一のシャードへ入るため、ペア (同一ベンチ内の test 群) は
    同一シャード = 同一コアで計測され、ペア内の相対比較の妥当性が保たれる。

    Args:
        slugs: 割当対象の slug_id 群。順序が割当を決めるため、呼び出し側でソート済みを渡す。
        num_shards: 総シャード数。
        shard: 担当シャード番号 (0-based)。

    Returns:
        指定シャードが担当する slug_id の集合。

    Raises:
        ValueError: num_shards が 1 未満、または shard が範囲外のとき。
    """
    if num_shards < 1:
        raise ValueError(f"num_shards must be >= 1: {num_shards}")
    if not (0 <= shard < num_shards):
        raise ValueError(f"shard out of range: shard={shard} num_shards={num_shards}")
    return {s for idx, s in enumerate(slugs) if idx % num_shards == shard}


def incomplete_slugs(tests_by_slug: Mapping[str, Iterable[int]], done_keys: set[tuple[str, int]]) -> list[str]:
    """1 つでも未計測の test を含むベンチ (slug_id) をソート順で返す.

    ベンチ単位で未完了を判定するため、部分的に計測済みのベンチは全 test が再計測対象になる。
    これによりペア内の全 test が同一シャード・同一セッションで計測される状態を保てる。

    Args:
        tests_by_slug: slug_id -> その配下に存在する test_idx 群。
        done_keys: 計測済みの (slug_id, test_idx) 集合。

    Returns:
        未完了ベンチの slug_id を昇順に並べたリスト。
    """
    return sorted(slug for slug, idxs in tests_by_slug.items() if any((slug, i) not in done_keys for i in idxs))


def shard_test_keys(target_keys: Iterable[tuple[str, int]], num_shards: int, shard: int, done_keys: set[tuple[str, int]] | None = None) -> list[tuple[str, int]]:
    """指定シャードが計測する (slug_id, test_idx) を返す.

    done_keys を渡すと再計測とみなし、未完了のベンチ (1 つでも未計測の test を含むもの) だけを
    全シャードへ均等に再配分する。ベンチ単位で割り当てるため、同一ベンチの test は同一シャードに入る。

    Args:
        target_keys: 計測対象の (slug_id, test_idx) 群。
        num_shards: 総シャード数。
        shard: 担当シャード番号 (0-based)。
        done_keys: 計測済みの (slug_id, test_idx) 集合。None なら全ベンチを対象にする。

    Returns:
        担当する (slug_id, test_idx) を昇順に並べたリスト。
    """
    keys = sorted(target_keys)
    tests_by_slug: dict[str, list[int]] = {}
    for slug_id, test_idx in keys:
        tests_by_slug.setdefault(slug_id, []).append(test_idx)
    slugs = sorted(tests_by_slug) if done_keys is None else incomplete_slugs(tests_by_slug, done_keys)
    shard_slugs = assign_shard_slugs(slugs, num_shards, shard)
    return [k for k in keys if k[0] in shard_slugs]
