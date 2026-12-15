"""jsPerf 共通設定値"""

from __future__ import annotations

# --- 実行環境 ---
NODE_BIN: str = "node"

# --- エラー分類キー (classify_node_error の返り値と対応) ---
NODE_ERROR_TYPE_KEYS: tuple[str, ...] = (
    "ReferenceError",
    "TypeError",
    "SyntaxError",
    "RangeError",
    "ModuleNotFound",
    "OutOfMemory",
    "Timeout",
    "OtherError",
)
PLAYWRIGHT_ERROR_TYPE_KEYS: tuple[str, ...] = (
    "LoadFailed",
    "Timeout",
    "ScriptLoadFailed",
    "PageError",
    "ConsoleError",
    "DriverCrashed",
)

# --- ペア生成条件 ---
CONFIDENCE: float = 0.95

# --- 決定化条件 ---
DETERMINIZE_RANDOM_VALUE: float = 0.5
DETERMINIZE_TIMESTAMP: int = 1700000000000

# タイムアウトの基準: プログラムを 1 回実行するのに許す秒数
NODE_PROGRAM_TIMEOUT_SEC: float = 180.0
PLAYWRIGHT_PROGRAM_TIMEOUT_SEC: float = 180.0

# --- Node 計測 ---
# 1 ラウンド = 本体をバッチサイズ回呼ぶこと
MEASURE_WARMUP_ROUNDS: int = 5  # ウォームアップ回数
MEASURE_ROUNDS: int = 10  # 1回実行の計測回数
MEASURE_PROCESSES: int = 10  # time / mem それぞれの計測プロセス（ウォームアップ+計測を行う）数
TARGET_ROUND_NS: int = 5_000_000  # 目標の 1 ラウンド時間 (5ms)
MIN_ESTIMATE_NS: int = 1_000_000  # 1 回あたり時間の推定に使う最小合計時間 (1ms)
BATCH_SIZE_CAP: int = 1000  # バッチサイズ（計測単位）の上限
ROUND_TIMEOUT_SEC: int = 600  # 1 ラウンドのタイムアウト (JMH の 1 イテレーション既定値 10 分)
# mem 計測の node フラグ: インライン割り当てを止め、total_allocated_bytes をオブジェクト単位で数えさせる
MEM_NODE_FLAGS: tuple[str, ...] = ("--no-inline-new",)
