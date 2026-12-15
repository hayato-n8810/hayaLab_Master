#!/usr/bin/env bash
# jsPerf 計測ドライバ。
# Node -> Playwright の順に (環境間は直列で)、各環境内は複数シャード (Node 16 / Playwright 8) を
# 別々の物理コアに pin した Docker コンテナで擬似並列に計測する。同一ベンチ (ペア) は同一シャード
# に割り当てられるため、ペア内の相対比較の妥当性は保たれる。結果の結合は merge_shards.py で行う。
#
# 使い方:
#   bash run.sh                                # 全フェーズ (Node, Playwright 両方)
#   bash run.sh Node                           # 指定環境のみ (複数指定可)
#   bash run.sh --resume                       # 各フェーズの本計測をスキップし、再計測 -> 結合のみ
#   bash run.sh --resume --redo-status error   # 再計測で error レコードも対象にする
#
# Python / uv はホストに不要。merge_shards.py なども各環境の計測用イメージ内で実行する。
#
# Node (Selakovic & Pradel 2016 準拠、実行時間 + 割り当て量):
#   0. CPU 周波数設定 (governor / ターボ) を <outdir>/cpu_freq.txt に記録し、
#      detect_cpu_topology.py で物理コアを検出して Node/.env に NODE_SHARD*_CPUS を書く
#   1. calibration フェーズ (Node/run_calibration.py): テストごとにバッチサイズを決めるための実行を
#      1 プロセス -> calibration.jsonl
#   2. Node/decide_batch_size.py: ベンチマークで共通のバッチサイズを決め、それを埋め込んだハーネス
#      (bench_<i>.time.js / bench_<i>.mem.js) を data/jsPerf/Node/harness/ へ書き出す -> batch_plan.jsonl
#   3. measure フェーズ (Node/run_measure.py): 書き出したハーネスで time 10 プロセス + mem 10 プロセス
#      -> results.jsonl
#   calibration / measure の各フェーズは「本計測 -> 再計測 -> 結合」からなる。再計測は error を常に
#   対象にする (--redo-status で上書き可)。ログは run_<phase>.log / run_<phase>_retry.log。
#
# Playwright (従来の計測):
#   本計測 -> 再計測 -> 結合。--redo-status 指定時のみ error などを再計測。ログは run.log / run_retry.log。
#
# 各フェーズ:
#   - 本計測 (--resume 指定時はスキップ): 全ベンチを計測し <results>.shard*.jsonl を出力。
#   - 再計測 (常に実行): 既存 results を読み取り専用で参照し、未完了ベンチ (本計測の取りこぼし +
#     redo 対象の status) だけを全シャードへ再配分して計測し、<results>_retry 系列へ分離出力する。
#     開始前に中断セッションの残骸を merge_shards.py --consolidate-retry で畳み込む。
#   - 結合 (常に実行): merge_shards.py で再計測を本計測へ上書き適用し、確定版を作る。
#
# 進捗の確認方法 (実行中): 別ターミナルで各シャードの完了件数を数える:
#   wc -l outputs/jsperf/measure/Node/calibration*.shard*.jsonl outputs/jsperf/measure/Node/results*.shard*.jsonl
#   wc -l outputs/jsperf/measure/Playwright/results*.shard*.jsonl
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
MERGE="$HERE/merge_shards.py"

# --- 引数パース (フラグ + 対象環境) ---
RESUME_ONLY=0
REDO_STATUS="${REDO_STATUS:-}"   # 環境変数でも指定可。--redo-status が優先
ENVS=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --resume) RESUME_ONLY=1 ;;
    --redo-status) shift; REDO_STATUS="${1:-}" ;;
    Node | Playwright) ENVS="$ENVS $1" ;;
    *) echo "[run] 不明な引数: $1 (使い方はスクリプト冒頭のコメント参照)" >&2; exit 1 ;;
  esac
  shift
done
[ -z "$ENVS" ] && ENVS="Node Playwright"

# 1 フェーズ分の docker compose up (環境変数で各シャードのスクリプトへ追加引数を渡す)
# $1 name, $2 compose, $3 outdir, $4 measure_args, $5 log_suffix
_up () {
  case "$1" in
    Node) NODE_MEASURE_ARGS="$4" docker compose -f "$2" up 2>&1 | tee "$3/run$5.log" ;;
    Playwright) PW_MEASURE_ARGS="$4" docker compose -f "$2" up 2>&1 | tee "$3/run$5.log" ;;
  esac
  docker compose -f "$2" down
}

# experiments/ 配下のスクリプトを計測用イメージの 1 サービスで使い捨て起動して実行する
# $1 compose, $2 ホスト側スクリプト, $3 以降 スクリプトへの引数
_run_py () {
  local compose="$1" script="$2"; shift 2
  local rel="${script#"$ROOT"/}"
  # nohup 配下では stdin が読めないため、TTY を割り当てず stdin を /dev/null に向ける
  docker compose -f "$compose" run --rm --no-deps -T \
    -v "$script:/workspace/$rel:ro" \
    "$(docker compose -f "$compose" config --services | head -n 1)" \
    uv run python "$rel" "$@" < /dev/null
}

# 1 フェーズ分の 本計測 -> 再計測 -> 結合
# $1 name, $2 compose, $3 outdir, $4 各シャードのスクリプトの共通引数, $5 merge_shards.py の共通引数,
# $6 再計測の --redo-status, $7 log_suffix
_phase () {
  local retry_args="$4 --resume"
  [ -n "$6" ] && retry_args="$retry_args --redo-status $6"

  if [ "$RESUME_ONLY" = "0" ]; then
    echo "[run] === $1: 本計測 ($5 $4)。進捗は $3 の *.shard*.jsonl の行数で確認できます ==="
    _up "$1" "$2" "$3" "$4" "$7"
  fi

  echo "[run] === $1: 再計測の前処理 (consolidate-retry $5) ==="
  # shellcheck disable=SC2086  # $5 は意図的に単語分割する
  _run_py "$2" "$MERGE" --env "$1" $5 --consolidate-retry
  echo "[run] === $1: 再計測 ($5 $retry_args) ==="
  _up "$1" "$2" "$3" "$retry_args" "${7}_retry"

  echo "[run] === $1: 結合 (merge_shards.py $5) ==="
  # shellcheck disable=SC2086
  _run_py "$2" "$MERGE" --env "$1" $5
}

run_node () {
  local compose="$HERE/Node/docker-compose.yml"
  # NODE_PROGRAMS_JSONL / NODE_OUT_DIR / NODE_HARNESS_DIR (リポジトリルートからの相対パス) で
  # 入力・出力・measure 用ハーネスの置き場を差し替えられる
  local input="$ROOT/${NODE_PROGRAMS_JSONL:-outputs/jsperf/setup/step5/node_programs.jsonl}"
  local outdir="$ROOT/${NODE_OUT_DIR:-outputs/jsperf/measure/Node}"
  local harness_dir="$ROOT/${NODE_HARNESS_DIR:-data/jsPerf/Node/harness}"
  export NODE_PROGRAMS_JSONL="$input" NODE_OUT_DIR="$outdir" NODE_HARNESS_DIR="$harness_dir"

  if [ ! -s "$input" ]; then
    echo "[run] SKIP Node: 入力がありません ($input)。step5 を先に実行してください。"
    return
  fi
  mkdir -p "$outdir" "$harness_dir"

  # --- CPU 周波数設定の記録 (governor / ターボ。変更は root で事前に行う。governor が performance 以外なら警告) ---
  local cpufreq_log="$outdir/cpu_freq.txt"
  : > "$cpufreq_log"
  for f in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor /sys/devices/system/cpu/intel_pstate/no_turbo /sys/devices/system/cpu/cpufreq/boost; do
    if [ -r "$f" ]; then echo "$f: $(cat "$f")" >> "$cpufreq_log"; fi
  done
  if [ ! -s "$cpufreq_log" ]; then
    echo "[run] WARN: cpufreq の設定を読めません (仮想環境など)。周波数の固定を確認できません。"
  elif grep scaling_governor "$cpufreq_log" | grep -qv ': performance$'; then
    echo "[run] WARN: governor が performance でない CPU があります ($cpufreq_log)。"
  fi

  echo "[run] === Node: イメージビルド ==="
  docker compose -f "$compose" build

  # --- CPU トポロジーの検出 (compose の cpuset 既定値がこの機で無効でも動くよう docker run で直接起動) ---
  # NODE_SHARD0_CPUS が環境変数で指定済みなら検出しない (compose では環境変数が .env より優先される)
  if [ -n "${NODE_SHARD0_CPUS:-}" ]; then
    echo "[run] === Node: CPU トポロジー検出をスキップ (NODE_SHARD*_CPUS は環境変数で指定済み) ==="
  else
    echo "[run] === Node: CPU トポロジー検出 -> $HERE/Node/.env ==="
    docker run --rm -v "$HERE/detect_cpu_topology.py:/opt/detect_cpu_topology.py:ro" jsperf-measure-node \
      python /opt/detect_cpu_topology.py --num-shards 16 --prefix NODE_SHARD > "$HERE/Node/.env.tmp"
    mv "$HERE/Node/.env.tmp" "$HERE/Node/.env"
    cat "$HERE/Node/.env"
  fi

  # --- calibration -> decide_batch_size -> measure (error は常に再計測。NODE_SCRIPT で各シャードの実行スクリプトを選ぶ) ---
  export NODE_SCRIPT=run_calibration.py
  _phase Node "$compose" "$outdir" "" "--phase calibration" "${REDO_STATUS:-error}" "_calibration"

  echo "[run] === Node: 共通のバッチサイズの決定とハーネスの書き出し (decide_batch_size.py) ==="
  _run_py "$compose" "$HERE/Node/decide_batch_size.py"

  export NODE_SCRIPT=run_measure.py
  _phase Node "$compose" "$outdir" "" "--phase measure" "${REDO_STATUS:-error}" "_measure"

  echo "[run] === Node: 完了 ($outdir/results.jsonl) ==="
}

run_playwright () {
  local compose="$HERE/Playwright/docker-compose.yml"
  local input="$ROOT/data/jsPerf/Playwright/measure"
  local outdir="$ROOT/outputs/jsperf/measure/Playwright"

  if [ ! -d "$input" ] || [ -z "$(ls -A "$input" 2>/dev/null)" ]; then
    echo "[run] SKIP Playwright: 入力がありません ($input)。step6 を先に実行してください。"
    return
  fi
  mkdir -p "$outdir"

  echo "[run] === Playwright: イメージビルド ==="
  docker compose -f "$compose" build

  _phase Playwright "$compose" "$outdir" "" "" "$REDO_STATUS" ""

  echo "[run] === Playwright: 完了 ($outdir/results.jsonl) ==="
}

# 環境間は直列に実行する (ホスト全体でコア競合を避けるため同時起動しない)
for name in $ENVS; do
  case "$name" in
    Node) run_node ;;
    Playwright) run_playwright ;;
  esac
done
echo "[run] 全計測・結合完了 ($ENVS )"
