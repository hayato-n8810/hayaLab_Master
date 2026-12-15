"""CPU トポロジーから計測シャードの cpuset を決め、docker compose の .env 形式で標準出力へ書く.

`lscpu -p=CPU,CORE,SOCKET,NODE` から物理コアと論理コアの対応を求め、各シャードに 1 つの
物理コア (HT の全論理コア) を割り当てる。シャードはソケットへ均等に分け、ソケットはまたがない。
各ソケットでは番号の小さい物理コアから使い、少なくとも 1 物理コアを OS 用に残す。
残せない場合は割り当てずに終了コード 1 で止める。

出力 (標準出力): `<PREFIX><i>_CPUS=<論理 CPU のカンマ区切り>` をシャード順に 1 行ずつ
(例: `NODE_SHARD0_CPUS=0,24`)。run.sh が docker-compose.yml と同じディレクトリの .env へ書き出す。
"""

from __future__ import annotations

import argparse
import subprocess
from collections import defaultdict

# --- Main flow -----------------------------------------------------
if __name__ == "__main__":
    # --- Section 1: 引数 ---
    parser = argparse.ArgumentParser(description="シャードごとの cpuset を .env 形式で出力する.")
    parser.add_argument("--num-shards", type=int, required=True, help="シャード数")
    parser.add_argument("--prefix", default="NODE_SHARD", help="変数名の接頭辞 (<prefix><i>_CPUS)")
    args = parser.parse_args()

    # --- Section 2: トポロジー取得 (socket -> 物理コア -> 論理 CPU) ---
    lscpu = subprocess.run(["lscpu", "-p=CPU,CORE,SOCKET,NODE"], capture_output=True, text=True, check=True).stdout
    cores: dict[int, dict[int, list[int]]] = defaultdict(lambda: defaultdict(list))
    for line in lscpu.splitlines():
        if not line or line.startswith("#"):
            continue
        cpu, core, socket = (int(v) for v in line.split(",")[:3])
        cores[socket][core].append(cpu)
    sockets = sorted(cores)

    # --- Section 3: シャードをソケットへ均等に分け、物理コアを割り当てる ---
    base, extra = divmod(args.num_shards, len(sockets))
    assigned: list[list[int]] = []
    for s_idx, socket in enumerate(sockets):
        n = base + (1 if s_idx < extra else 0)
        socket_cores = sorted(cores[socket].values(), key=min)
        if n >= len(socket_cores):
            raise SystemExit(f"socket {socket}: {len(socket_cores)} physical cores cannot host {n} shards with >= 1 core left for the OS")
        assigned.extend(sorted(cpus) for cpus in socket_cores[:n])

    # --- Section 4: .env 形式で出力 ---
    for i, cpus in enumerate(assigned):
        print(f"{args.prefix}{i}_CPUS={','.join(map(str, cpus))}")
