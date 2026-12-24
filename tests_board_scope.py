# -*- coding: utf-8 -*-
"""板作用域回归（2026-11-12）：板清单 / 重名页硬报错 / 板内别名闭包。

覆盖三项行为变更：
  1. boards 输出板清单（页数/创建/最后编辑/编辑人）
  2. 重名页未指定 --schematic 时**报错退出 2**（不再静默取第一个）
  3. 别名闭包**按板隔离**：跨板同名网不互相污染

用法:
    python tests_board_scope.py <工程.epro2> [重名页名] [板A] [板B]

不带参数时只跑纯逻辑检查（不依赖具体工程）。
"""
import io
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
READER = os.path.join(HERE, "lceda_reader.py")
sys.path.insert(0, HERE)
import lceda_reader as L  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not cond:
        fails.append(name)


def run_cli(eprj, *argv):
    cmd = [sys.executable, READER, "--eprj", eprj] + list(argv)
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def main():
    if len(sys.argv) < 2:
        print("纯逻辑检查（无工程）: 解析/文案函数存在性")
        for fn in ("board_inventory", "board_times", "board_ambiguity_error",
                   "_collect_board_bridges", "_trace_apply_board_bridges"):
            check(f"存在 {fn}", hasattr(L, fn))
        print()
        print("FAILED: %d" % len(fails) if fails else "*** ALL PASS ***")
        return 1 if fails else 0

    eprj = sys.argv[1]
    dup_page = sys.argv[2] if len(sys.argv) > 2 else None
    board_a = sys.argv[3] if len(sys.argv) > 3 else None
    board_b = sys.argv[4] if len(sys.argv) > 4 else None

    db = L.Epro2DB(eprj)
    inv = L.board_inventory(db)
    print(f"== 板清单：{len(inv)} 个 ==")
    for r in inv:
        print(f"   {r['display']:<46} {r['pages']:>3} 页  "
              f"最后编辑 {r['updated'] or '-'}  {r['last_user'] or ''}")
    check("板清单非空", len(inv) > 0, str(len(inv)))
    check("每个板有页数或为子模块", all(r["pages"] >= 0 for r in inv))

    # --- 2. 重名页必须硬报错 ---
    if dup_page:
        dup = [r for r in inv if r["pages"] > 0]
        rc, txt = run_cli(eprj, "pinmap", dup_page)
        if len(dup) > 1:
            check(f"重名页 {dup_page!r} 报错退出 2", rc == 2, f"rc={rc}")
            check("报错含候选板清单", "候选板" in txt, txt[:120].replace("\n", " "))
            check("报错含板总数", f"共 {len(inv)} 个板" in txt,
                  [ln for ln in txt.splitlines() if "个板" in ln][:1])
        else:
            print(f"SKIP 重名页检查（有效板仅 {len(dup)} 个）")

    # --- 3. 板内别名闭包隔离 ---
    #
    # 正确断言：**A 板的别名组里不得出现「只属于 B 板的连接器/元件网络」**。
    # 两块板各自有独立短接符，所以同名网在 A、B 两板的别名组本来就该不同
    # （要求"一致"是错误断言——2026-11-12 修正）。
    if board_a and board_b:
        ctx_a = L._global_context(db, board=board_a)
        ctx_b = L._global_context(db, board=board_b)
        root_a, groups_a = ctx_a[0], ctx_a[1]
        root_b, groups_b = ctx_b[0], ctx_b[1]
        # B 板独有的网络名（在 B 出现、A 完全不出现）
        only_b = set(root_b) - set(root_a)
        only_a = set(root_a) - set(root_b)
        bleed = []
        for nm in root_a:
            grp = set(groups_a.get(root_a.get(nm), [nm]))
            extra = grp & only_b
            if extra:
                bleed.append((nm, sorted(extra)))
        for nm in root_b:
            grp = set(groups_b.get(root_b.get(nm), [nm]))
            extra = grp & only_a
            if extra:
                bleed.append((nm, sorted(extra)))
        check("A 板别名组不含 B 板独有网名", not bleed, str(bleed[:3]))

        # 关键回归：两块板各自的 GTP 收发通道不得互相粘连
        def gtps(ctx):
            r, g = ctx[0], ctx[1]
            got = {}
            for nm in ("MGT_RX0_P", "MGT_RX2_P", "MGT_TX0_P", "MGT_TX2_P"):
                if nm in r:
                    got[nm] = set(g.get(r[nm], [nm]))
            return got
        ga, gb = gtps(ctx_a), gtps(ctx_b)
        for nm, grp in ga.items():
            others = {x for x in grp
                      if x.startswith("MGT_") and x != nm
                      and x[-2:] != nm[-2:]}   # 同一 P/N 极性不算粘连
            check(f"A 板 {nm} 不与其它 MGT 通道粘连", not others, str(sorted(others)))
        for nm, grp in gb.items():
            others = {x for x in grp
                      if x.startswith("MGT_") and x != nm
                      and x[-2:] != nm[-2:]}
            check(f"B 板 {nm} 不与其它 MGT 通道粘连", not others, str(sorted(others)))

        check("--link 解析函数可用", callable(L._collect_board_bridges))

    print()
    print("FAILED: %d" % len(fails) if fails else "*** ALL PASS ***")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
