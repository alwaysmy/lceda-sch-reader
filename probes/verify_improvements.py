"""回归验证：解密缓存 / pinmap --real-only / netfind 批量 / components part 字段。"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
READER = str(ROOT / "lceda_reader.py")
EX = ROOT.parent / "examples"


def run_cli(*args, env=None):
    return subprocess.run(
        [sys.executable, READER, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )


def main():
    # 1. 解密缓存（独立缓存目录，测冷启动 vs 热命中 + --no-cache）
    eprj_enc = str(EX / "Piezo_Driver.eprj2")
    with tempfile.TemporaryDirectory(prefix="lceda_cache_test_") as cdir:
        env = dict(os.environ, LCEDA_CACHE_DIR=cdir)
        t0 = time.perf_counter()
        r1 = run_cli("--eprj", eprj_enc, "--json", "list", env=env)
        t1 = time.perf_counter()
        r2 = run_cli("--eprj", eprj_enc, "--json", "list", env=env)
        t2 = time.perf_counter()
        r3 = run_cli("--eprj", eprj_enc, "--no-cache", "--json", "list", env=env)
        t3 = time.perf_counter()
        assert r1.returncode == 0 and r2.returncode == 0 and r3.returncode == 0
        assert r1.stdout == r2.stdout == r3.stdout
        assert "命中解密缓存" in r2.stderr, r2.stderr
        assert "命中解密缓存" not in r3.stderr, r3.stderr
        print(f"OK decrypt cache: cold={t1-t0:.2f}s warm={t2-t1:.2f}s no_cache={t3-t2:.2f}s")

    # 2. pinmap --real-only（过滤 PORT*/SHORT*，不破坏真实引脚连通域）
    eprj_v2 = str(EX / "涡流传感器.eprj2")
    r_all = run_cli("--eprj", eprj_v2, "--json", "pinmap", "板载温度")
    r_real = run_cli("--eprj", eprj_v2, "--json", "pinmap", "板载温度", "--real-only")
    assert r_all.returncode == 0 and r_real.returncode == 0
    all_rows = json.loads(r_all.stdout)
    real_rows = json.loads(r_real.stdout)
    assert len(real_rows) < len(all_rows), (len(real_rows), len(all_rows))
    for row in real_rows:
        assert not row["designator"].startswith(("PORT", "SHORT")), row["designator"]
        assert row.get("symbol_type") not in (18, 19, 22), row
        for pm in row["pins"]:
            for peer in pm["peers"] + pm["wire_peers"]:
                assert not peer.startswith(("PORT", "SHORT")), peer
    # 校验真实器件的 resolved_nets 与全量模式完全一致
    all_by_des = {r["designator"]: r["pins"] for r in all_rows
                  if not r["designator"].startswith(("PORT", "SHORT"))}
    for r in real_rows:
        orig_nets = [(p["pin"], p.get("resolved_nets")) for p in all_by_des[r["designator"]]]
        real_nets = [(p["pin"], p.get("resolved_nets")) for p in r["pins"]]
        assert orig_nets == real_nets, r["designator"]
    print(f"OK pinmap --real-only: all={len(all_rows)} -> real={len(real_rows)} (nets 100% identical)")

    # 3. netfind 批量查询（含未命中网络 + 单网络兼容）
    r_s = run_cli("--eprj", eprj_v2, "--json", "netfind", "+3.3V")
    r_b = run_cli("--eprj", eprj_v2, "--json", "netfind", "+3.3V", "GND", "NONEXISTENT_NET")
    assert r_s.returncode == 0 and r_b.returncode == 0
    s_rows = json.loads(r_s.stdout)
    b_obj = json.loads(r_b.stdout)
    assert isinstance(s_rows, list) and len(s_rows) > 0
    assert b_obj["results"]["+3.3V"] == s_rows
    assert len(b_obj["results"]["GND"]) > 0
    assert b_obj["not_found"] == ["NONEXISTENT_NET"]
    r_miss = run_cli("--eprj", eprj_v2, "--json", "netfind", "NO_SUCH_A", "NO_SUCH_B")
    assert r_miss.returncode == 2
    print(f"OK netfind batch: +3.3V={len(s_rows)}, GND={len(b_obj['results']['GND'])}, not_found={b_obj['not_found']}")

    # 4. components 多单元 part 字段（保留原 designator）
    r_c = run_cli("--eprj", eprj_v2, "--json", "components")
    assert r_c.returncode == 0
    comps = json.loads(r_c.stdout)
    mp = [(x["designator"], x["part"]) for x in comps if "part" in x]
    assert len(mp) > 0, "expected multi-part components in example"
    print(f"OK components part: total={len(comps)}, multi_part_rows={len(mp)}, sample={mp[:4]}")
    print("ALL: PASS")


if __name__ == "__main__":
    main()
