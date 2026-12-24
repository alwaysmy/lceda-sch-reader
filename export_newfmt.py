"""完善版导出：从运行中的 LCEDA 提取解密/在线工程内容 → 标准 .epro2。

用法:
  python export_newfmt.py --online [-o out.epro2] [--port 9222] [--window 关键字]
  python export_newfmt.py <工程.eprj2路径> [-o out.epro2] [--port 9222]

前提: lceda-pro.exe --remote-debugging-port=9222 已启动并打开目标工程。
产物: 标准 .epro2（Epro2DB / lceda_reader.py 可直接读取）。"""
import argparse
import os
import sys

from online_cdp import export_online_epro2


def main():
    ap = argparse.ArgumentParser(
        description="从运行中的立创 EDA 专业版导出标准 .epro2（支持纯在线模式与本地 .eprj2 混合模式）"
    )
    ap.add_argument("eprj", nargs="?", default=None,
                    help="本地 .eprj2 路径（与 --online 二选一；不再硬编码默认路径）")
    ap.add_argument("--online", action="store_true",
                    help="纯在线模式：直接从当前打开的云端/在线工程导出，不依赖本地 .eprj2")
    ap.add_argument("-o", "--output", default=None,
                    help="输出 .epro2 路径（缺省在同目录或当前目录自动命名）")
    ap.add_argument("--port", type=int, default=9222, help="CDP 调试端口（默认 9222）")
    ap.add_argument("--window", default=None, help="多窗口时按窗口标题子串过滤")
    args = ap.parse_args()

    if not args.online and not args.eprj:
        ap.error("请指定本地 <工程.eprj2路径>，或传 --online 从当前在线工程导出")
    if args.eprj and not os.path.isfile(args.eprj):
        ap.error(f"指定的 .eprj2 文件不存在: {args.eprj}")

    out_path = args.output
    if not out_path and args.eprj:
        stem = os.path.splitext(os.path.basename(args.eprj))[0]
        out_path = os.path.join(os.path.dirname(os.path.abspath(args.eprj)), stem + "_export.epro2")

    final_path, audit = export_online_epro2(
        out_path=out_path,
        port=args.port,
        window=args.window,
        local_eprj=None if args.online else args.eprj,
    )
    print(f"导出完成: {final_path}")
    print(f"客户端版本: V{audit.get('clientVersion') or 'unknown'} (已验证={audit.get('tested')})")
    print(f"统计: {audit.get('counts')}")


if __name__ == "__main__":
    main()

