"""Step 5: ベンチマーク単位の計測環境振り分け + ハーネス前プログラムの単一ファイル化.

Step 4 までの成功タグ (node_success / npm_success / playwright_success) をもとに、
各ベンチマークを計測環境へ振り分け、ハーネスを付ける前のプログラムを実行環境ごとに
1 つの JSONL (1 行 = 1 test) へまとめる。

振り分けルール:
1. どの環境の成功タグも付かない test を除外する。
2. 除外後に残った test が 2 未満のベンチマークは除外する (ペア不成立)。
3. 残った test 全体が同一環境で成功しているベンチマークを、その環境へ振り分ける
   (上から順に判定。プログラムのソースはベンチマーク内で統一される):
   - 全 test が node_success → Node 計測 (env = "node"、step1 の素版 program)
   - 全 test が npm_success → Node 計測 (env = "npm"、step1 の素版 program + step3 の require ブロック)
   - 全 test が playwright_success → Playwright 計測 (env = "playwright"、
     step1 の素版 program + page_html.html)
4. いずれの環境でも「全 test 成功」にならない (環境が混在する) ベンチマークは除外する。
5. 振り分け後、step1 program が空 (空白のみ) の test を除外し、残りが 2 未満になった
   ベンチマークは除外する。

プログラム JSONL の 1 行 (test 単位、(slug_id, test_idx) 昇順):
- `slug_id`, `slug`, `test_idx`
- `env`: "node" / "npm" / "playwright"
- `require_block`: step3 program から step1 program を末尾一致で除いた require ブロック
  (env = "npm" のみ。それ以外と分離失敗時は空文字。step6 と同一の分離方法)
- `program`: step1 の program_<i>.js の内容 (無加工)
- `html`: step1 の page_html.html の内容 (無ければ空文字)
- `inline_scripts`, `setup`, `test_code`, `teardown`: program を構成する分離版の各部
  (`setup` / `test_code` / `teardown` は元データの値。`inline_scripts` は step1 program から
  それら 3 部の結合を末尾一致で除いた残り。空白のみでない部分をこの順に改行で結合し
  末尾に改行を付けたものが `program` と一致する)

`program` と `html` (npm は `require_block` も) から step6_harness.py と同一形式の計測
ハーネスを組み立てられる。

入力:
- `outputs/jsperf/setup/step4/tags.jsonl` (全ベンチマークの成功タグ)
- `outputs/jsperf/setup/step1/benchmark/<slug_id>/(program_<i>.js, page_html.html)`
- `outputs/jsperf/setup/step3/benchmark/<slug_id>/program_<i>.js` (npm 振り分け時のみ)
- `data/processed/benchmarks_latest_revision.json` (setup / test_code / teardown の取得元。slug_id = 配列インデックス)

出力: `outputs/jsperf/setup/step5/`
- `node_programs.jsonl`: Node 計測対象プログラム (env = "node" / "npm")
- `playwright_programs.jsonl`: Playwright 計測対象プログラム (env = "playwright")
- `node_bench.jsonl`: Node 計測対象 (per-bench、ソース program パス付き)
- `playwright_bench.jsonl`: Playwright 計測対象 (同上)
- `excluded_js.jsonl`: 除外された test と理由
- `excluded_benchmarks.jsonl`: 除外ベンチマークと理由
- `summary.json`: 件数集計
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path

import hayalab
from hayalab.config import PathConfig


# --- Helpers (per-test 処理) ----------------------------------------
def _extract_require_block(step3_text: str, step1_text: str) -> str | None:
    """step3 program (= require_block + step1 program) から require ブロックを分離する.

    Args:
        step3_text: step3 の require 注入済み program の中身.
        step1_text: 同一 test の step1 素版 program の中身.

    Returns:
        require ブロック文字列。step3 が step1 を末尾に含まない (想定外) 場合は None.
    """
    if step3_text.endswith(step1_text):
        return step3_text[: len(step3_text) - len(step1_text)]
    return None


def _split_inline_scripts(program: str, setup: str, test_code: str, teardown: str) -> str | None:
    """step1 program から setup / test_code / teardown の結合部を末尾一致で除き inline_scripts を得る.

    step1 の program は「inline_scripts, setup, test_code, teardown のうち空白のみでない部分を
    改行で結合し末尾に改行を付けたもの」であるため、後ろ 3 部の結合を末尾から取り除いた残りが
    inline_scripts になる。

    Args:
        program: step1 の program_<i>.js の内容 (空白のみでないこと).
        setup: ベンチマークの setup.
        test_code: test の code.
        teardown: ベンチマークの teardown.

    Returns:
        inline_scripts 文字列 (無ければ空文字)。program が上記の構成に合致しない場合は None.
    """
    tail_segments = [s for s in (setup, test_code, teardown) if s.strip()]
    if not tail_segments:
        inline_scripts = program[:-1] if program.endswith("\n") else None
        return inline_scripts if inline_scripts is not None and inline_scripts.strip() else None
    tail = "\n".join(tail_segments) + "\n"
    if program == tail:
        return ""
    if program.endswith("\n" + tail):
        inline_scripts = program[: len(program) - len(tail) - 1]
        return inline_scripts if inline_scripts.strip() else None
    return None


# --- Main flow -----------------------------------------------------
if __name__ == "__main__":
    # --- Section 1: パス解決 ---
    CONFIG = PathConfig()
    REPO_ROOT: Path = CONFIG.root
    SETUP_ROOT: Path = CONFIG.outputs / "jsperf" / "setup"
    STEP1_BENCH: Path = SETUP_ROOT / "step1" / "benchmark"
    STEP3_BENCH: Path = SETUP_ROOT / "step3" / "benchmark"
    STEP4_TAGS: Path = SETUP_ROOT / "step4" / "tags.jsonl"
    RAW_JSON: Path = CONFIG.processed / "benchmarks_latest_revision.json"
    STEP5_OUT: Path = SETUP_ROOT / "step5"
    STEP5_OUT.mkdir(parents=True, exist_ok=True)
    NODE_PROGRAMS: Path = STEP5_OUT / "node_programs.jsonl"
    PW_PROGRAMS: Path = STEP5_OUT / "playwright_programs.jsonl"

    for p in (STEP1_BENCH, STEP4_TAGS, RAW_JSON):
        if not p.exists():
            raise SystemExit(f"missing input: {p}")

    # --- Section 2: タグ・元データ読み込み ---
    tags: list[dict] = hayalab.read_jsonl(STEP4_TAGS)
    bench_tags: dict[str, list[dict]] = defaultdict(list)
    for t in tags:
        bench_tags[t["slug_id"]].append(t)
    print(f"[step5] benchmarks total: {len(bench_tags)}  tests total: {len(tags)}")

    raw_benchmarks: list[dict] = hayalab.read_json(RAW_JSON)["benchmarks"]
    print(f"[step5] raw benchmarks loaded: {len(raw_benchmarks)}")

    # --- Section 3: ベンチマーク単位の振り分け + プログラム JSONL 書き出し ---
    node_benches: list[dict] = []
    pw_benches: list[dict] = []
    excluded_js: list[dict] = []
    excluded_benches: list[dict] = []
    require_split_failed = 0

    with open(NODE_PROGRAMS, "w", encoding="utf-8") as node_fp, open(PW_PROGRAMS, "w", encoding="utf-8") as pw_fp:
        for slug_id in sorted(bench_tags):
            tests = sorted(bench_tags[slug_id], key=lambda r: r["test_idx"])
            slug = tests[0]["slug"]

            # 無タグ test を除外し、残った test で環境を判定する
            kept = [t for t in tests if t["node_success"] or t["npm_success"] or t["playwright_success"]]
            for t in tests:
                if t not in kept:
                    excluded_js.append({"slug_id": slug_id, "slug": slug, "test_idx": t["test_idx"], "reason": "no_success_tag"})

            if len(kept) < 2:
                excluded_benches.append({"slug_id": slug_id, "slug": slug, "n_tests": len(tests), "n_kept": len(kept), "reason": "insufficient_pair"})
                for t in kept:
                    excluded_js.append({"slug_id": slug_id, "slug": slug, "test_idx": t["test_idx"], "reason": "benchmark_excluded"})
                continue

            if all(t["node_success"] for t in kept):
                env = "node"
            elif all(t["npm_success"] for t in kept):
                env = "npm"
            elif all(t["playwright_success"] for t in kept):
                env = "playwright"
            else:
                excluded_benches.append({"slug_id": slug_id, "slug": slug, "n_tests": len(tests), "n_kept": len(kept), "reason": "mixed_env"})
                for t in kept:
                    excluded_js.append({"slug_id": slug_id, "slug": slug, "test_idx": t["test_idx"], "reason": "mixed_env"})
                continue

            # 分離版の取得元 (slug_id は元データの配列インデックス; slug で対応を検証)
            raw = raw_benchmarks[int(slug_id)]
            raw_tests: list[dict] = raw.get("tests") or []
            if raw["slug"] != slug or len(raw_tests) != len(tests):
                raise SystemExit(f"raw benchmark mismatch at {slug_id}: tags=({slug!r}, {len(tests)} tests) raw=({raw['slug']!r}, {len(raw_tests)} tests)")
            setup: str = raw.get("setup") or ""
            teardown: str = raw.get("teardown") or ""

            page_html_path = STEP1_BENCH / slug_id / "page_html.html"
            html = page_html_path.read_text(encoding="utf-8") if page_html_path.exists() else ""

            # test 単位のレコード組み立て (ファイル欠損・空 program は除外して記録)
            bench_src = STEP3_BENCH if env == "npm" else STEP1_BENCH
            tests_out: list[dict] = []
            program_records: list[dict] = []
            n_empty = 0
            for t in kept:
                test_idx: int = t["test_idx"]
                step1_path = STEP1_BENCH / slug_id / f"program_{test_idx}.js"
                step3_path = STEP3_BENCH / slug_id / f"program_{test_idx}.js"
                if not step1_path.exists() or (env == "npm" and not step3_path.exists()):
                    excluded_js.append({"slug_id": slug_id, "slug": slug, "test_idx": test_idx, "reason": "missing_program_file"})
                    continue
                program = step1_path.read_text(encoding="utf-8")
                if not program.strip():
                    excluded_js.append({"slug_id": slug_id, "slug": slug, "test_idx": test_idx, "reason": "empty_program"})
                    n_empty += 1
                    continue

                test_code: str = raw_tests[test_idx].get("code") or ""
                inline_scripts = _split_inline_scripts(program, setup, test_code, teardown)
                if inline_scripts is None:
                    raise SystemExit(f"step1 program does not end with raw setup/test/teardown: {slug_id}/program_{test_idx}.js")

                require_block = ""
                if env == "npm":
                    extracted = _extract_require_block(step3_path.read_text(encoding="utf-8"), program)
                    if extracted is None:
                        require_split_failed += 1
                    require_block = extracted or ""

                tests_out.append({"test_idx": test_idx, "program": (bench_src / slug_id / f"program_{test_idx}.js").relative_to(REPO_ROOT).as_posix()})
                program_records.append(
                    {
                        "slug_id": slug_id,
                        "slug": slug,
                        "test_idx": test_idx,
                        "env": env,
                        "require_block": require_block,
                        "program": program,
                        "html": html,
                        "inline_scripts": inline_scripts,
                        "setup": setup,
                        "test_code": test_code,
                        "teardown": teardown,
                    }
                )

            if len(tests_out) < 2:
                reason = "insufficient_pair_after_empty" if n_empty > 0 else "programs_missing"
                excluded_benches.append({"slug_id": slug_id, "slug": slug, "n_tests": len(tests), "n_kept": len(kept), "reason": reason})
                for r in tests_out:
                    excluded_js.append({"slug_id": slug_id, "slug": slug, "test_idx": r["test_idx"], "reason": "benchmark_excluded"})
                continue

            fp = pw_fp if env == "playwright" else node_fp
            for rec in program_records:
                fp.write(json.dumps(rec, ensure_ascii=False) + "\n")

            record = {"slug_id": slug_id, "slug": slug, "env": "playwright" if env == "playwright" else "node", "dispatch_rule": env, "tests": tests_out}
            if env == "playwright":
                record["page_html"] = page_html_path.relative_to(REPO_ROOT).as_posix() if page_html_path.exists() else None
                pw_benches.append(record)
            else:
                node_benches.append(record)

    # --- Section 4: メタデータ書き出し ---
    hayalab.write_jsonl(STEP5_OUT / "node_bench.jsonl", node_benches)
    hayalab.write_jsonl(STEP5_OUT / "playwright_bench.jsonl", pw_benches)
    excluded_js.sort(key=lambda x: (x["slug_id"], x["test_idx"]))
    hayalab.write_jsonl(STEP5_OUT / "excluded_js.jsonl", excluded_js)
    hayalab.write_jsonl(STEP5_OUT / "excluded_benchmarks.jsonl", excluded_benches)

    # --- Section 5: 集計 (summary.json) ---
    rule_counts = Counter(r["dispatch_rule"] for r in node_benches + pw_benches)
    excluded_js_reasons = Counter(r["reason"] for r in excluded_js)
    excluded_bench_reasons = Counter(r["reason"] for r in excluded_benches)
    test_hist = Counter(len(r["tests"]) for r in node_benches + pw_benches)

    summary = {
        "benchmarks_total": len(bench_tags),
        "node_benchmarks": len(node_benches),
        "playwright_benchmarks": len(pw_benches),
        "excluded_benchmarks": len(excluded_benches),
        "dispatch_rule_counts": dict(sorted(rule_counts.items())),
        "measured_tests_node": sum(len(r["tests"]) for r in node_benches),
        "measured_tests_playwright": sum(len(r["tests"]) for r in pw_benches),
        "excluded_js_total": len(excluded_js),
        "excluded_js_reasons": dict(sorted(excluded_js_reasons.items())),
        "excluded_benchmark_reasons": dict(sorted(excluded_bench_reasons.items())),
        "measured_test_count_hist": {str(k): v for k, v in sorted(test_hist.items())},
        "require_block_split_failed": require_split_failed,
    }
    hayalab.write_json(STEP5_OUT / "summary.json", summary)

    # --- Section 6: 進捗レポート ---
    print(f"[step5] node benchmarks:       {len(node_benches)}  (rules: {dict(sorted(rule_counts.items()))})")
    print(f"[step5] playwright benchmarks: {len(pw_benches)}")
    print(f"[step5] excluded benchmarks:   {len(excluded_benches)}  ({dict(sorted(excluded_bench_reasons.items()))})")
    print(f"[step5] excluded js:           {len(excluded_js)}  ({dict(sorted(excluded_js_reasons.items()))})")
    print(f"[step5] require block split failed: {require_split_failed}")
    print(f"[step5] programs: {NODE_PROGRAMS}  /  {PW_PROGRAMS}")
    print(f"[step5] metadata outputs: {STEP5_OUT}")
