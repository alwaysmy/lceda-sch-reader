#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
lceda_reader.py — 立创EDA专业版 (.eprj2) 原理图读取工具（通用格式工具）

针对立创EDA专业版工程格式（.eprj2 SQLite + 内置 NDJSON 文档流）的只读解析器，
不绑定特定工程/器件/网络名，可读取任何该格式的工程。仅依赖 Python 标准库。

文件格式（与官方规范一致，见 6_tools/lceda_sch_reader/reference/ 与
https://image.lceda.cn/files/lceda-pro-file-format-v3_2025.10.21.md）：
  .eprj2  = SQLite 数据库（非 zip）。表: schematics / documents / components /
            devices / attributes 等。
  documents.docType: 1=原理图页, 3=PCB 页。
  documents.dataStr = "base64" 前缀 + base64( gzip( NDJSON ) )：
      - 解码后为 NDJSON，每行一个 JSON 数组（旧版数组式记录），如
          ["DOCTYPE","SCH","1.1"]
          ["COMPONENT", id, title, x, y, rot, mirror, {}, flags]
          ["ATTR", attr_uuid, comp_id, attr_name, value, ...]
          ["WIRE", id, [[x1,y1,x2,y2],...], style, flags]
      - 网络连接：ATTR 记录 name="NET"/"Global Net Name" 挂在 WIRE 上，
        值即网络名（官方约定：导线必须带 NET 属性）。
      - 符号/引脚真源：components 表的 dataStr（DOCTYPE=SYMBOL），PIN 记录
        含相对坐标，ATTR NAME/NUMBER 给出引脚名/号。
  坐标单位：0.01 inch（官方约定，旋转角为角度制）。
  uuid 命名空间（两个表互斥，交集为 0）：
      Symbol uuid -> components 表（符号定义，含 PIN 引脚表）
      Device  uuid -> devices 表（器件型号/封装/描述，值真源）
      Device->Symbol 桥接：attributes 表 key='Symbol'

用法示例：
  python lceda_reader.py list
  python lceda_reader.py boards
  python lceda_reader.py components ["页名"]
  python lceda_reader.py nets "页名"
  python lceda_reader.py pins "页名"
  python lceda_reader.py netlist
  python lceda_reader.py trace U1 [--no-power] [--depth N]
  python lceda_reader.py find U1
  python lceda_reader.py search 器件型号
  python lceda_reader.py bom [--board 板名]
  python lceda_reader.py datasheets
  python lceda_reader.py attrs "页名"
  python lceda_reader.py devmap
  python lceda_reader.py raw "页名" [-o out.ndjson]
  python lceda_reader.py --json [--eprj PATH] <命令>
"""

import argparse
import atexit
import base64
import gzip
import io
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import zipfile
from abc import ABC, abstractmethod
from pathlib import Path


# ---------------------------------------------------------------- 基础层

class UnsupportedFormatError(Exception):
    """文件格式无法识别或暂不支持（message 面向用户给出可行路径）。"""


class SchemaBackend(ABC):
    """后端接口层（抽象基类）。

    约定：
    - ``sheets()`` 返回 (uuid, 标题, schematic_uuid, docType) 全量行
      （含非原理图文档），调用方自行过滤 docType==1；
    - ``sheet_records(uuid)`` 返回统一 V2 数组模型
      （COMPONENT/ATTR/WIRE[嵌套段]），格式差异在各自后端内归一化；
    - ``sheet_text``/``sheet_records`` 的实参一律为文档 uuid（同名页唯一键）；
    - 坐标统一为 V2 语义（Y 向下、0.01inch 或等效整数网格），格式差异
      （如 V3 的 Y 向上 mm 浮点）在后端内转换；
    - 缓存槽（_dmap_cache/_cbb_sym_map/_cbb_sig/_cbb_bn_map/_cbb_dom_cache）由基类
      初始化，通用函数可直接读写，禁止 getattr 动态贴属性。
    新增格式：继承本类实现全部 @abstractmethod，并在 detect_backend 登记
    内容特征即可，命令层零改动。"""

    FORMAT_NAME = "abstract"

    def __init__(self, path):
        self.path = Path(path)
        self._dmap_cache = None
        self._cbb_sym_map = None
        self._cbb_sig = None
        self._cbb_bn_map = None
        self._cbb_dom_cache = {}
        self.diagnostics = []    # 本次查询实际遇到的 CBB 引用/展开完整性问题

    def close(self):
        """释放后端持有的文件句柄（sqlite 游标/连接、zip）。幂等。

        Windows 下未关闭的句柄会锁住工程文件：进程内调用 main()（如
        portable 测试）时，SystemExit 的 traceback 会持有 dbs 引用，
        tearDown 删除临时工程文件会 WinError 32。CLI 进程退出时系统会
        回收，但显式关闭更安全（也便于把后端当库使用）。"""
        for attr in ("cur", "conn", "zip"):
            obj = getattr(self, attr, None)
            if obj is None:
                continue
            try:
                obj.close()
            except Exception:
                pass
            try:
                setattr(self, attr, None)
            except Exception:
                pass

    def project_name(self):
        """可读项目名：以文件名（去扩展名）为准——工程内 projects.name 为
        立创EDA默认名（New Project_日期），无实际意义。"""
        return self.path.stem

    def project_title(self):
        """工程内部名称（用户命名）；无意义/缺失返回 None。
        旧版 .eprj2 的 projects.name 为默认名，视为无名称；.epro 无该字段；
        新版 .eprj2/.epro2 有真实工程名。"""
        try:
            row = self.cur.execute("SELECT name FROM projects").fetchone()
            n = row[0] if row else None
            if n and not re.match(r"^New Project_\d{4}-\d{2}-\d{2}", n):
                return n
        except Exception:
            pass
        return None

    def texts_of(self, doc_key):
        """页内文本注释（TEXT 记录）。"""
        sh = self.parse_sheet_public(doc_key)
        return sh["texts"] if sh else []

    def parse_sheet_public(self, doc_key):
        return parse_sheet(self, doc_key)

    def decompress(self, ds):
        """dataStr 解码（ZIP 系后端恒等实现，SQLite 系覆盖）。"""
        return ds

    def cbb_symbol_board_map(self):
        """CBB 黑盒精确映射 {键: 模板板名}；键与该格式实例 Symbol 属性值
        同构（V2=uuid，V3=uuid/标题）。无原生映射的后端返回 {}，
        _expand_cbb 将回退 同目录.eprj2 blockSymbols > 端口集匹配。"""
        return {}

    PCB_SUPPORT = False

    def pcb_docs(self):
        """[(uuid, title)] 工程 PCB 文档列表；不支持的后端返回 []。"""
        return []

    def doc_metas(self):
        """文档元数据清单（含时间）：[{uuid,docType,title,schematic,
        created,updated,ticket,note}]。时间字段按格式能力如实提供——
        V2 SQLite=created_at/updated_at/ticket 全有；.epro=仅 ZIP 导出
        时间（note 标注）；.epro2=无墙钟时间（ticket/段数为编辑代理）。
        审查用途：编辑时间+ticket 是"当前版本 vs 历史残留副本页"的
        强判别信号（实测重名 DA输出：当前 ticket=81/updated 04-23，
        残留 ticket=7/updated 04-22）。"""
        return []

    def pcb_inventory(self):
        """解析全部 PCB 文档（V2 数组模型）。
        返回 [{"uuid","title","comps","nets","pads"}]：
          comps: [{"cid","uid","designator","device","footprint",
                   "layer","x","y","rot"}]
            uid = COMPONENT 内联属性 "Unique ID"（ggeN）——SCH↔PCB 全局
            唯一映射键（实测交集 100%）；32 位 hex 是 Device/Footprint
            uuid，不跨文档共享，勿混用。
          nets: [网络名]，pads: [{"comp","pin","net"}] 焊盘网络归属。
        仅旧版 .eprj2（SQLite documents.docType=3）支持。"""
        if not self.PCB_SUPPORT:
            raise UnsupportedFormatError(
                f"{self.FORMAT_NAME} 暂不支持 PCB 解析"
                "（当前仅旧版 .eprj2 SQLite 支持）")
        result = []
        for u, title in self.pcb_docs():
            recs = self.sheet_records(u, doc_type=3)
            if recs is None:
                continue
            inv = {"uuid": u, "title": title,
                   "comps": [], "nets": [], "pads": []}
            comps = {}
            for a in recs:
                if not isinstance(a, list) or len(a) < 2:
                    continue
                k = a[0]
                if k == "COMPONENT":
                    cid = str(a[1])
                    inline = a[7] if len(a) > 7 and isinstance(a[7], dict) \
                        else {}
                    # 官方布局(PCB文档格式 §10.1)：[id,分组(2),层(3),
                    # X(4),Y(5),旋转(6),自定义属性(7),锁定(8)]
                    comps[cid] = {
                        "cid": cid,
                        "uid": str(inline.get("Unique ID") or ""),
                        "designator": "", "device": "", "footprint": "",
                        "group": str(a[2]) if len(a) > 2 else "",
                        "layer": a[3] if len(a) > 3 else 0,
                        "x": a[4] if len(a) > 4 else 0,
                        "y": a[5] if len(a) > 5 else 0,
                        "rot": a[6] if len(a) > 6 else 0,
                    }
                elif k == "ATTR" and len(a) >= 9:
                    # PCB ATTR 布局（与 SCH 不同）：
                    # [type,id,?,parent,?,x,y,key,value,...]
                    pid, key = str(a[3]), str(a[7])
                    val = "" if a[8] is None else str(a[8])
                    c = comps.get(pid)
                    if c is not None:
                        if key == "Designator":
                            c["designator"] = val
                        elif key == "Device":
                            c["device"] = val
                        elif key == "Footprint":
                            c["footprint"] = val
                elif k == "NET" and len(a) >= 2 and a[1]:
                    inv["nets"].append(str(a[1]))
                elif k == "PAD_NET" and len(a) >= 5:
                    inv["pads"].append({"comp": str(a[1]), "pin": str(a[2]),
                                        "net": str(a[3])})
            for c in comps.values():
                if c["designator"] or c["uid"]:
                    inv["comps"].append(c)
            inv["comps"].sort(
                key=lambda c: natkey(c["designator"] or c["cid"]))
            inv["nets"] = sorted(set(inv["nets"]))
            result.append(inv)
        return result

    def symbol_records(self, symbol_uuid):
        """符号文档原始记录数组（V2 图形原语 POLY/RECT/CIRCLE/ARC/PIN/TEXT
        + LINESTYLE/FONTSTYLE 样式表），供渲染器使用；无原始图形的后端
        返回 None（渲染器退化为 bbox+引脚桩）。

        **坐标契约（B-P1）**：原始坐标**含**符号原点偏移（HEAD.originX/
        originY），由渲染器自行读取并扣除；而 `symbol_pins` 返回**已扣除
        origin 的实例相对坐标**（连通域/引脚匹配用）。两者分工不同，
        消费点按需选择，勿混用。"""
        return None

    @abstractmethod
    def schematics(self):
        """[(uuid, name, display_name)] 板级列表。"""

    @abstractmethod
    def schem_map(self):
        """{schematic_uuid: (display, name)}"""

    @abstractmethod
    def sheets(self, doc_type=1):
        """[(uuid, 标题, schematic_uuid, docType)] 全文档行。"""

    @abstractmethod
    def sheet_text(self, doc_key, doc_type=1):
        """单页原始文本（uuid 优先）；无此页返回 None。"""

    @abstractmethod
    def sheet_records(self, doc_key, doc_type=1):
        """单页 V2 数组记录；无此页返回 None。"""

    @abstractmethod
    def device_map(self):
        """{uuid: (title, 型号, 描述)}，uuid 含 Device 与 Symbol 两空间。"""

    @abstractmethod
    def device_attrs(self, device_uuid):
        """{key: value} 器件级属性。"""

    @abstractmethod
    def symbol_of_device(self, device_uuid):
        """Device uuid -> Symbol uuid（无桥接机制的后端返回 None）。"""

    @abstractmethod
    def symbol_pins(self, symbol_uuid):
        """符号引脚表 {pins:[{id,name,number,x,y,rot,part,...}], bbox,
        parts, symbol_type}；坐标为**已扣除符号原点 origin 的实例相对
        坐标**（三后端统一口径，B-P1）——消费点直接叠加实例位置/旋转/
        镜像即得页面坐标，勿再减 origin。"""

    @abstractmethod
    def datasheet_rows(self):
        """[{"device": 名, "url": Datasheet URL}]"""

    @abstractmethod
    def hierarchy(self):
        """工程内层级（立创EDA 工程面板语义）：
        {"project": 工程名,
         "boards": [{"uuid", "title",
                     "schematics": [{"uuid", "title",
                                     "pages": [{uuid,title}]}],
                     "pcbs": [{"uuid", "title"}]}],
         "free": {"schematics": [...], "pages": [...], "pcbs": [...]}}
        free = 未归属任何板的原理图/页/PCB；旧版 .eprj2 无板层数据时全部
        归 free（如实呈现，不虚构板）。"""

def out(s=""):
    print(s)


def outj(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=1))


def _multi_json(dbs, rows):
    """多工程 json 顶层结构：projects 给出 索引->项目名/文件 映射，
    rows 为命令结果（行内 eprj 字段与索引对应），供消费方区分数据来源。"""
    return {
        "projects": [{"eprj": i, "project": db.project_name(), "file": str(db.path)}
                     for i, db in enumerate(dbs)],
        "rows": rows,
    }


def find_eprj(path=None):
    """定位工程文件（通用，不绑定任何工程目录结构）：
    1) 显式 --eprj 优先；
    2) 否则搜索当前工作目录及其父目录的 *.eprj2——命中多个时列出并要求
       显式指定（避免 glob 顺序不确定导致静默读错工程）；
    3) 无 .eprj2 时退化为 *.epro 同样逻辑。"""
    import glob
    if path:
        return path
    bases = [os.getcwd()]
    d = bases[0]
    while True:
        parent = os.path.dirname(d)
        if parent == d:
            break
        bases.append(parent)
        d = parent
    for pattern in ("*.eprj2", "*.epro2", "*.epro", "*.eprj3"):
        hits = []
        for base in bases:
            hits.extend(glob.glob(os.path.join(base, pattern)))
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            out("发现多个工程文件，请用 --eprj 显式指定其一：")
            for h in sorted(set(hits)):
                out(f"  {h}")
            sys.exit(1)
    return None


def natkey(s):
    s = s or ""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s)]


# dom 网络集合的内部分隔符（UNICODE 分隔符，正常网络名不会包含）。
# 历史值可能为逗号拼接，net_tokens 同时兼容。
NET_SEP = "\u241f"


def net_tokens(v):
    """dom 网络字段 -> 网络名列表（兼容 NET_SEP 与历史逗号拼接）。"""
    v = str(v or "")
    if NET_SEP in v:
        return [t for t in v.split(NET_SEP) if t]
    return [t for t in v.split(",") if t]


def net_disp(v):
    """显示/JSON 输出：内部分隔符转逗号（保持既有消费方兼容）。"""
    return str(v or "").replace(NET_SEP, ", ")


# EDA 自动生成的引脚名（PD5/PB1/PA11 等）。仅用于挑"显示主名"，
# 不参与任何电气语义判断。
_PIN_LIKE_RE = re.compile(r"^[A-Z]{1,3}\d{1,3}$")


def _is_pin_like_name(name):
    return bool(_PIN_LIKE_RE.match(str(name or "").upper()))


def pick_primary_name(names, counts=None):
    """同一物理网络有多个名字时挑显示主名（确定性）：
    1) 非"引脚自动名"优先；2) 出现引脚数多者优先；3) 字典序兜底。"""
    uniq = sorted({n for n in names if n})
    if not uniq:
        return ""
    counts = counts or {}

    def key(n):
        return (1 if _is_pin_like_name(n) else 0, -int(counts.get(n, 0)), n)

    return sorted(uniq, key=key)[0]


def build_alias_groups(net_values):
    """别名闭包：把"同一连通域里共同出现的网络名"并成一组。

    入参为若干网络串（NET_SEP/历史逗号分隔的多值）。返回 ``(root_of, groups)``：
    ``root_of`` 为 name -> root，``groups`` 为 root -> 该组全部名字（有序）。
    网络名是工程级全局的，因此跨页共用同名会把两页的组自然合并。
    """
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for v in net_values:
        toks = [t for t in net_tokens(v) if t]
        for t in toks:
            find(t)
        for t in toks[1:]:
            union(toks[0], t)
    groups = {}
    for n in list(parent):
        groups.setdefault(find(n), []).append(n)
    root_of = {}
    out = {}
    for root, names in groups.items():
        names = sorted(set(names))
        for n in names:
            root_of[n] = root
        out[root] = names
    return root_of, out


def alias_suffix(names, primary):
    """文本输出用的别名后缀；无别名返回空串。"""
    others = [n for n in names if n and n != primary]
    return f"（别名: {', '.join(others)}）" if others else ""


def net_names_label(names):
    """文本显示：该物理网络的全部名字（逗号分隔）。

    官方约定网络名不含逗号，因此"逗号分隔"即表示同一根线的多个名字；
    不再只显示主名，避免读者以为只有一个名字。
    """
    return ", ".join(sorted({n for n in names if n}))


def _parse_name_attr(line):
    """搜索命中行 -> ``(parent_cid, key, value)``。

    只识别 ``Name`` / ``Global Net Name`` 的 ATTR 记录（端口/电源符号/网络标签
    的命名属性）；其它记录返回 None。用于 search 命中时补充"所在网络"。
    """
    try:
        a = json.loads(line)
    except (ValueError, TypeError):
        return None
    if not isinstance(a, list) or len(a) < 5 or a[0] != "ATTR":
        return None
    if a[3] not in ("Name", "Global Net Name"):
        return None
    return str(a[2]), str(a[3]), str(a[4])


def _page_net_context(db, sheet, uuid):
    """页内网络上下文：``(dom, root_of, groups, cid_names)``。

    仅在需要补充网络信息时调用（search 命中、polar 等），避免每条命令都建。
    """
    pinc = _collect_pinmap_data(db, sheet, uuid)
    if not pinc:
        return None
    comp_pins, wires, pt_wires, endp = pinc
    dom = resolve_nets_by_domain(db, sheet, comp_pins, wires, pt_wires, endp)
    root_of, groups = build_alias_groups(
        list(dom.values()) + [n["net"] for n in sheet["nets"] if n.get("net")])
    cid_names = {}
    for (des, cid), plist in comp_pins.items():
        names = set()
        for p in plist:
            names.update(net_tokens(
                dom.get((des, p.get("key") or p["pin"]), "")))
        cid_names[cid] = names
    return dom, root_of, groups, cid_names


def _net_members(dom, root_of, names):
    """给定一组网络名，返回该物理网络的连接点 ``designator.pin``（有序）。"""
    roots = {root_of.get(n, n) for n in names}
    got = set()
    for (des, pin), net in dom.items():
        if any(root_of.get(t, t) in roots for t in net_tokens(net)):
            got.add(f"{des}.{pin}")
    return sorted(got, key=natkey)


def _page_board(db, page_uuid):
    """返回指定页 uuid 所属的规范板键（sheets() 第 3 元素），未找到返回 None。"""
    for u, _title, sch, dt in db.sheets():
        if dt == 1 and u == page_uuid:
            return sch
    return None


def _global_context(db, board=None):
    """网络上下文：``(root_of, groups, members_by_root, pages_by_root, counts,
    cid_names)``，**默认按板隔离**。

    代价等同一次 netlist 扫描（parse + collect + resolve）。只在确实需要
    补充"名字所在网络"时调用（如 search 命中 Name 属性）。

    ⚠ **板边界 = 网络名空间边界**（2026-11-12 行为变更）。

    ``board``：板标识（可传 sheets() 第 3 元素，或板显示名/内部名）。给定时
    **精确匹配**该板（不做子串匹配，避免 ``Core.brd`` 误吞 ``Core.brd_1``），
    只在该板内做别名闭包并按板缓存。``cid_names`` 以 ``(page_uuid, cid)``
    为键，避免同板多页间 ``e1/e2...`` 局部 ID 撞车。
    """
    cache = getattr(db, "_alias_ctx_by_board", None)
    if cache is None:
        cache = {}
        try:
            setattr(db, "_alias_ctx_by_board", cache)
        except Exception:
            pass
    cache_key = None if board is None else str(board)
    if cache_key in cache:
        return cache[cache_key]

    sn = db.schem_map() if board is not None else {}
    target_l = str(board).lower() if board is not None else None

    def _same_board(sch):
        if target_l is None:
            return True
        if str(sch or "").lower() == target_l:
            return True
        dn = sn.get(sch)
        if dn:
            return any(k and str(k).lower() == target_l for k in dn)
        return False

    pages = []          # [(board_key, title, dom)]
    cid_names = {}      # {(page_uuid, cid): set(net_tokens)}
    for uuid, title, sch, dt in db.sheets():
        if dt != 1:
            continue
        if not _same_board(sch):
            continue
        bname = sch if sch is not None else "?"
        sh = parse_sheet(db, uuid)
        if sh is None:
            continue
        pinc = _collect_pinmap_data(db, sh, uuid)
        if not pinc:
            continue
        cp, ws, pw, ep = pinc
        dom = resolve_nets_by_domain(db, sh, cp, ws, pw, ep)
        pages.append((bname, title, dom))
        for (des, cid), plist in cp.items():
            names = set()
            for p in plist:
                names.update(net_tokens(
                    dom.get((des, p.get("key") or p["pin"]), "")))
            cid_names.setdefault((uuid, cid), set()).update(names)

    (root_of, groups, members_by_root, pages_by_root,
     counts) = _global_net_index(pages)
    ctx = (root_of, groups, members_by_root, pages_by_root, counts, cid_names)
    cache[cache_key] = ctx
    return ctx


def _wire_peers_for_pin(p, comp_pins, wires, pt_wires):
    """未命名网络上，与该引脚同导线记录（或同端点）的其它引脚。

    网络名为空不代表悬空：串阻/有源器件之间常是无名中间线段，需要靠
    "同线"关系说明它连着谁（polar 的连通性展示用）。
    """
    pt = (round(p.get("x", 0), 1), round(p.get("y", 0), 1))
    wids = set(pt_wires.get(pt) or ())
    if p.get("x2") is not None:
        pt2 = (round(p["x2"], 1), round(p["y2"], 1))
        wids |= set(pt_wires.get(pt2) or ())
    if not wids:
        return []
    pts = set()
    for wid, segs in wires:
        if wid in wids:
            for x1, y1, x2, y2 in _norm_segs(segs):
                pts.add((round(x1, 1), round(y1, 1)))
                pts.add((round(x2, 1), round(y2, 1)))
    got = set()
    for (odes, ocid), plist in comp_pins.items():
        for op in plist:
            if op is p:
                continue
            cand = {(round(op.get("x", 0), 1), round(op.get("y", 0), 1))}
            if op.get("x2") is not None:
                cand.add((round(op["x2"], 1), round(op["y2"], 1)))
            if cand & pts:
                got.add(f"{odes}.{op.get('key') or op['pin']}")
    return sorted(got, key=natkey)


def _board_of(db, sch):
    """板标识 -> 板显示名。

    ``sheets()`` 第 3 元素已经是板显示名，直接透传即可；
    这里只做 None 兜底（不查 schem_map，避免把板名当 uuid 查空）。
    """
    return str(sch) if sch else "?"


def _bdoms(page_doms, db=None, board_of=None):
    """把 ``[(title, dom)]`` 或 ``[(board, title, dom)]`` 归一化为三元组。"""
    out = []
    for row in page_doms:
        if len(row) == 3:
            out.append(row)
        else:
            title, dom = row
            out.append((None, title, dom))
    return out


def _global_net_index(pages):
    """``pages=[(板名, 页名, dom)]`` -> ``(root_of, groups, members_by_root,
    pages_by_root, counts)``。

    **别名闭包按板隔离**（2026-11-12 行为变更）。跨页（同一块板内）别名
    照常闭包；**跨板不闭包**——同名网在 A 板与 X 互为别名、在 B 板与 Y
    互为别名，不等于 X 与 Y 是同一网络（LCEDA 规则：跨板不连通）。

    返回的 ``root_of``/``groups`` 以 ``板名::网络名`` 为键，对外仍是
    "名字"语义；``counts`` 保留裸名字计数（供统计用）。
    """
    by_board = {}
    for row in pages:
        # 兼容两种入参：(页名, dom) 与 (板名, 页名, dom)。
        # 只有页名时板名为 None ⇒ 视作同一"板"（保持旧调用语义）。
        if len(row) == 3:
            bname, title, d = row
        else:
            title, d = row
            bname = None
        by_board.setdefault(bname, []).append((title, d))

    root_of, groups = {}, {}
    members, pages_by_root, counts = {}, {}, {}
    for bname, bp in by_board.items():
        b_root, b_groups = build_alias_groups(
            v for _t, d in bp for v in d.values())
        for name, root in b_root.items():
            root_of[name] = root
        groups.update(b_groups)

        for title, d in bp:
            for (des, pin), net in d.items():
                for tok in net_tokens(net):
                    r = b_root.get(tok, tok)
                    members.setdefault(r, set()).add(f"{des}.{pin}")
                    pages_by_root.setdefault(r, set()).add(title)
                    counts[tok] = counts.get(tok, 0) + 1
    return root_of, groups, members, pages_by_root, counts


class LcedaDB(SchemaBackend):
    """立创EDA 专业版 .eprj2（V2.2 SQLite，旧版保存格式）后端。"""

    FORMAT_NAME = "立创EDA .eprj2（V2.2 SQLite）"

    def __init__(self, path):
        super().__init__(path)
        self.conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        self.cur = self.conn.cursor()
        self._text_cache = {}

    def schematics(self):
        return list(self.cur.execute(
            "SELECT uuid, name, display_name FROM schematics"))

    def schem_map(self):
        return {r[0]: (r[1], r[2]) for r in self.schematics()}

    def sheets(self, doc_type=1):
        return list(self.cur.execute(
            "SELECT uuid, display_title, schematic_uuid, docType FROM documents"))

    PCB_SUPPORT = True

    def pcb_docs(self):
        return [(u, t) for u, t in self.cur.execute(
            "SELECT uuid, display_title FROM documents WHERE docType=3")]

    def doc_metas(self):
        sm = self.schem_map()
        # creator_uuid -> 昵称（users 表；跨工程对比用 uuid 本身）
        users = {}
        try:
            for uu, un, nn in self.cur.execute(
                    "SELECT uuid, username, nickname FROM users"):
                users[uu] = (un or "", nn or "")
        except Exception:
            pass
        # 旧格式 documents.creator_uuid 实测全 NULL——兜底用工程级
        # modifier_uuid（实测与 .epro2 DOCHEAD 编辑人 uuid 一致）
        proj_mod = ""
        try:
            r = self.cur.execute(
                "SELECT modifier_uuid FROM projects").fetchone()
            proj_mod = (r[0] if r else "") or ""
        except Exception:
            pass
        rows = []
        for u, t, dt, s, ca, ua, tk, cu in self.cur.execute(
                "SELECT uuid, display_title, docType, schematic_uuid, "
                "created_at, updated_at, ticket, creator_uuid "
                "FROM documents"):
            sd = sm.get(s, (s, s))
            note = ""
            if not cu and proj_mod:
                cu = proj_mod
                note = "编辑人=工程级modifier"
            un, nn = users.get(cu or "", ("", ""))
            rows.append({"uuid": u, "docType": dt, "title": t or "",
                         "schematic": sd[0] or sd[1] or "",
                         "created": ca or "", "updated": ua or "",
                         "ticket": tk, "user": nn or un,
                         "username": un, "user_uuid": cu or "",
                         "note": note})
        return rows

    @staticmethod
    def decompress(ds):
        """dataStr 解码。两种形态：'base64' 前缀 + base64(gzip(NDJSON))；
        或直接明文 NDJSON（官方示例工程实测）。"""
        if not ds:
            return ""
        if isinstance(ds, str) and ds.startswith("base64"):
            try:
                data = base64.b64decode(ds[6:])
            except Exception:
                if "decompress-b64" not in _WARN_ONCE:
                    _WARN_ONCE.add("decompress-b64")
                    print("[lceda_reader] 警告: dataStr base64 解码失败，"
                          "相关页内容可能缺失", file=sys.stderr)
                return ""
            try:
                return gzip.decompress(data).decode("utf-8")
            except Exception:
                return data.decode("utf-8", errors="replace")
        return ds

    def sheet_text(self, doc_key, doc_type=1):
        """取一页原始文本。doc_key 优先按 document uuid 精确查（同名页唯一）；
        查不到则回退按 display_title（兼容旧调用/旧工程）。"""
        key = (doc_type, doc_key)
        if key in self._text_cache:
            return self._text_cache[key]
        row = self.cur.execute(
            "SELECT dataStr FROM documents WHERE uuid=?", (doc_key,)).fetchone()
        if row is None:
            row = self.cur.execute(
                "SELECT dataStr FROM documents WHERE docType=? AND display_title=?",
                (doc_type, doc_key)).fetchone()
        text = self.decompress(row[0]) if row else None
        self._text_cache[key] = text
        return text

    def sheet_records(self, doc_key, doc_type=1):
        """取一页解析后的记录数组。doc_key 同 sheet_text（uuid 优先，title 回退）。
        契约：doc_type=1 只服务 docType=1 页——PCB(docType=3) 等文档
        返回 None（防误当 SCH 解析；PCB 走 pcb_inventory/doc_type=3）。"""
        key = (doc_type, doc_key, "recs")
        if key in self._text_cache:
            return self._text_cache[key]
        row = self.cur.execute(
            "SELECT docType, dataStr FROM documents WHERE uuid=?",
            (doc_key,)).fetchone()
        if row is None:
            row = self.cur.execute(
                "SELECT docType, dataStr FROM documents "
                "WHERE docType=? AND display_title=?",
                (doc_type, doc_key)).fetchone()
        if row is None:
            self._text_cache[key] = None
            return None
        if doc_type == 1 and row[0] != 1:
            # 类型不匹配（如 PCB uuid 误入）：明确 None
            self._text_cache[key] = None
            return None
        text = self.decompress(row[1])
        arrs = []
        bad = 0
        for ln in text.splitlines():
            if not ln.strip():
                continue
            try:
                arrs.append(json.loads(ln))
            except Exception:
                bad += 1
                continue
        _warn_bad_rows("页记录", doc_key, bad)
        self._text_cache[key] = arrs
        return arrs

    def device_map(self):
        """uuid -> (title, display_title, description)
        Symbol uuid -> components 表；Device uuid -> devices 表（两表互斥）。"""
        if self._dmap_cache is not None:
            return self._dmap_cache
        m = {}
        for r in self.cur.execute(
                "SELECT uuid, title, display_title, description FROM devices"):
            m[r[0]] = (r[1], r[2] or "", r[3] or "")
        for r in self.cur.execute(
                "SELECT uuid, title, display_title, description FROM components"):
            if r[0] not in m:
                m[r[0]] = (r[1], r[2] or "", r[3] or "")
        self._dmap_cache = m
        return m

    def device_attrs(self, device_uuid):
        """attributes 表 -> {key: value}（Datasheet/Manufacturer/Symbol 等）。
        key='Symbol' 的值是 device_uuid -> symbol_uuid 的桥。"""
        return {k: v for k, v in self.cur.execute(
            "SELECT key, value FROM attributes WHERE device_uuid=?",
            (device_uuid,)) if v}

    def symbol_of_device(self, device_uuid):
        """通过 attributes 表把 Device uuid 桥接到 Symbol uuid。"""
        r = self.cur.execute(
            "SELECT value FROM attributes WHERE device_uuid=? AND key='Symbol'",
            (device_uuid,)).fetchone()
        return r[0] if r else None

    def datasheet_rows(self):
        raw = list(self.cur.execute(
            "SELECT value, device_uuid FROM attributes "
            "WHERE key='Datasheet' AND value!=''"))
        name_map = self.device_map()
        return [{"device": name_map.get(du, ("", "", ""))[0] or
                 name_map.get(du, ("", "", ""))[1] or du, "url": v}
                for v, du in raw]

    def _load_structure_json(self):
        """读取旧版 .eprj2 的板层级元数据：优先 project_structures.structure
        （按活动 branch_uuid 与最新 ticket/id 选取），其次回退 projects.boards。"""
        tbls = {r[0] for r in self.cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        branch_uuid = None
        proj_boards = None
        if "projects" in tbls:
            cols = {r[1] for r in self.cur.execute("PRAGMA table_info(projects)")}
            sel = []
            if "branch_uuid" in cols:
                sel.append("branch_uuid")
            if "boards" in cols:
                sel.append("boards")
            if sel:
                row = self.cur.execute(
                    f"SELECT {', '.join(sel)} FROM projects LIMIT 1"
                ).fetchone()
                if row:
                    m = dict(zip(sel, row))
                    branch_uuid = m.get("branch_uuid")
                    if m.get("boards"):
                        try:
                            pb = json.loads(m["boards"])
                            if isinstance(pb, list) and pb:
                                proj_boards = pb
                        except Exception:
                            pass
        if "project_structures" in tbls:
            row = None
            if branch_uuid:
                row = self.cur.execute(
                    "SELECT structure FROM project_structures "
                    "WHERE branch_uuid=? ORDER BY ticket DESC, id DESC LIMIT 1",
                    (branch_uuid,),
                ).fetchone()
            if not row:
                row = self.cur.execute(
                    "SELECT structure FROM project_structures "
                    "ORDER BY ticket DESC, id DESC LIMIT 1"
                ).fetchone()
            if row and row[0]:
                try:
                    st = json.loads(row[0])
                    if isinstance(st, dict) and st.get("boards"):
                        return st, proj_boards
                except Exception:
                    pass
        return None, proj_boards

    def hierarchy(self):
        """旧版 .eprj2 板层级：从 project_structures.structure（回退
        projects.boards）构建 boards -> {schematics(pages), pcbs}，
        未归属任何板的原理图/PCB 归入 free；无板层表时退回全 free。"""
        pages_by_sch = {}
        sch_order = []
        seen_sch = set()
        sn = self.schem_map()
        for u, t, s, dt in self.sheets():
            if dt != 1:
                continue
            if s not in seen_sch:
                seen_sch.add(s)
                disp = sn.get(s, (s, s))
                sch_order.append({"uuid": s,
                                  "title": disp[0] or disp[1] or s,
                                  "pages": []})
            pages_by_sch.setdefault(s, []).append({"uuid": u, "title": t})
        sch_by_uuid = {}
        for ent in sch_order:
            ent["pages"] = pages_by_sch.get(ent["uuid"], [])
            sch_by_uuid[ent["uuid"]] = ent
        pcb_by_uuid = {
            u: {"uuid": u, "title": (t or u)}
            for u, t in self.cur.execute(
                "SELECT uuid, display_title FROM documents WHERE docType=3"
            )
        }

        st, proj_boards = self._load_structure_json()
        boards_out = []
        claimed_sch = set()
        claimed_pcb = set()

        if st and isinstance(st.get("boards"), dict):
            st_boards = sorted(
                st["boards"].values(),
                key=lambda b: (b.get("zIndex") or 0, b.get("title") or ""),
            )
            st_schs = st.get("schematics") or {}
            st_pcbs = st.get("pcbs") or {}
            for b in st_boards:
                bu = b.get("uuid") or ""
                bt = b.get("title") or bu
                bl_sch = []
                for su, sm in st_schs.items():
                    if sm.get("board") == bu and su in sch_by_uuid:
                        bl_sch.append(sch_by_uuid[su])
                        claimed_sch.add(su)
                bl_pcb = []
                for pu, pm in st_pcbs.items():
                    if pm.get("board") == bu and pu in pcb_by_uuid:
                        bl_pcb.append(pcb_by_uuid[pu])
                        claimed_pcb.add(pu)
                boards_out.append({
                    "uuid": bu, "title": bt,
                    "schematics": bl_sch, "pcbs": bl_pcb,
                })
        elif proj_boards:
            for idx, pb in enumerate(proj_boards):
                bt = pb.get("name") or f"Board{idx + 1}"
                su = pb.get("sch") or ""
                pu = pb.get("pcb") or ""
                bl_sch = []
                if su and su in sch_by_uuid:
                    bl_sch.append(sch_by_uuid[su])
                    claimed_sch.add(su)
                bl_pcb = []
                if pu and pu in pcb_by_uuid:
                    bl_pcb.append(pcb_by_uuid[pu])
                    claimed_pcb.add(pu)
                boards_out.append({
                    "uuid": pb.get("uuid") or su or f"board_{idx}",
                    "title": bt,
                    "schematics": bl_sch, "pcbs": bl_pcb,
                })

        free_sch = [e for e in sch_order if e["uuid"] not in claimed_sch]
        free_pcb = [e for u, e in pcb_by_uuid.items() if u not in claimed_pcb]
        return {"project": self.project_name(),
                "project_title": self.project_title(),
                "boards": boards_out,
                "free": {"schematics": free_sch, "pages": [],
                         "pcbs": free_pcb}}

    def symbol_records(self, symbol_uuid):
        row = self.cur.execute(
            "SELECT dataStr FROM components WHERE uuid=?", (symbol_uuid,)
        ).fetchone()
        if not row:
            return None
        text = self.decompress(row[0])
        arrs = []
        bad = 0
        for ln in text.splitlines():
            if not ln.strip():
                continue
            try:
                a = json.loads(ln)
            except Exception:
                bad += 1
                continue
            if isinstance(a, list):
                arrs.append(a)
        _warn_bad_rows("符号记录", symbol_uuid, bad)
        return arrs

    def symbol_pins(self, symbol_uuid):
        """components.dataStr（SYMBOL 定义）-> 引脚表
        [{id, name, number, x, y, rot, part}]（坐标 = 已扣除 HEAD 符号原点
        originX/Y 的实例相对坐标，与 EproDB/Epro2DB 口径统一）。"""
        row = self.cur.execute(
            "SELECT dataStr FROM components WHERE uuid=?", (symbol_uuid,)
        ).fetchone()
        if not row:
            return None
        text = self.decompress(row[0])
        pins = {}
        names, numbers = {}, {}
        pin_types = {}
        bbox = None
        cur_part = None
        symbol_type = None
        origin_x = origin_y = 0.0
        bad = 0
        for ln in text.splitlines():
            if not ln.strip():
                continue
            try:
                a = json.loads(ln)
            except Exception:
                bad += 1
                continue
            if not isinstance(a, list) or len(a) < 2:
                continue
            if a[0] == "HEAD" and len(a) > 1 and isinstance(a[1], dict):
                symbol_type = a[1].get("symbolType")
                # 符号原点：symbol_pins 返回"已扣 origin 的实例相对坐标"
                # （与 EproDB/Epro2DB 口径统一，B-P1）；实测 .eprj2 多为 0，
                # 减法为无损加固
                origin_x = float(a[1].get("originX", 0) or 0)
                origin_y = float(a[1].get("originY", 0) or 0)
            elif a[0] == "PART" and len(a) > 2 and isinstance(a[2], dict):
                cur_part = a[1]
                b = a[2].get("BBOX")
                if b and len(b) == 4:
                    # BBOX 顺序 [xmin, y1, xmax, y2]，y 可能倒序
                    bbox = [min(b[0], b[2]), min(b[1], b[3]),
                            max(b[0], b[2]), max(b[1], b[3])]
            elif a[0] == "PIN" and len(a) >= 8:
                pins[a[1]] = {"id": a[1],
                              "x": (a[4] or 0) - origin_x,
                              "y": (a[5] or 0) - origin_y,
                              "rot": a[7] if a[7] is not None else 0,
                              "part": cur_part,
                              "name": None, "number": None,
                              "pin_type": None}
            elif a[0] == "ATTR" and len(a) >= 5 and a[2] in pins:
                if a[3] == "NAME":
                    names[a[2]] = a[4]
                elif a[3] == "NUMBER":
                    numbers[a[2]] = str(a[4])
                elif a[3] == "Pin Type":
                    pin_types[a[2]] = a[4]
        for pid, p in pins.items():
            p["name"] = names.get(pid) or numbers.get(pid) or "1"
            p["number"] = numbers.get(pid)
            p["pin_type"] = pin_types.get(pid)
        _warn_bad_rows("符号引脚", symbol_uuid, bad)
        return {"pins": list(pins.values()), "bbox": bbox, "parts": sorted(
            {p["part"] for p in pins.values()}),
            "symbol_type": symbol_type}


class EproDB(SchemaBackend):
    """立创EDA ``.epro``（V2 ZIP 导出）后端。

    Implements the same duck-typed interface as :class:`LcedaDB` so the CLI
    commands (list/boards/components/nets/pinmap/pins/netfind/trace/...) can
    transparently read a ZIP export as well as the SQLite ``.eprj2`` format.
    """

    FORMAT_NAME = "立创EDA .epro（V2 ZIP 导出）"

    def __init__(self, path):
        super().__init__(path)
        self.zip = zipfile.ZipFile(self.path)
        self.obj = json.loads(self.zip.read("project.json"))
        self._devices = self.obj.get("devices", {})
        self._symbols = self.obj.get("symbols", {})
        self._boards = self.obj.get("boards", {})
        self._schematics = self.obj.get("schematics", {})
        self._names = set(self.zip.namelist())
        self._page_index = {}      # unique_title -> (schematic uuid, page id)
        self._records_cache = {}
        self._symbol_pin_cache = {}
        self._build_page_index()

    def _build_page_index(self):
        for board_name, board in self._boards.items():
            sch_uuid = board.get("schematic")
            if not sch_uuid:
                continue
            sch = self._schematics.get(sch_uuid, {})
            for page in sch.get("sheets", []):
                page_name = page.get("display_title") or page.get("name") or str(page.get("id"))
                key = f"{board_name}::{page_name}"
                self._page_index[key] = (sch_uuid, int(page["id"]))
                pu = page.get("uuid")
                if pu:
                    self._page_index.setdefault(pu, (sch_uuid, int(page["id"])))
        # CBB module schematics are also reachable through their own namespace.
        for sch_uuid, sch in self._schematics.items():
            sch_name = sch.get("name", sch_uuid)
            for page in sch.get("sheets", []):
                page_name = page.get("display_title") or page.get("name") or str(page.get("id"))
                key = f"CBBMOD::{sch_name}::{page_name}"
                self._page_index[key] = (sch_uuid, int(page["id"]))
                pu = page.get("uuid")
                if pu:
                    self._page_index.setdefault(pu, (sch_uuid, int(page["id"])))

    # -- lceda_reader-compatible API ----------------------------------------
    def schematics(self):
        return [(name, name, name) for name in self._boards]

    def schem_map(self):
        return {name: (name, name) for name in self._boards}

    def sheets(self, doc_type=1):
        rows = []
        for board_name, board in self._boards.items():
            sch_uuid = board.get("schematic")
            sch = self._schematics.get(sch_uuid, {})
            for page in sch.get("sheets", []):
                title = f"{board_name}::{page.get('display_title') or page.get('name') or page['id']}"
                rows.append((page.get("uuid"), title, board_name, 1))
        return rows

    def sheet_text(self, doc_key, doc_type=1):
        """取一页原始文本。doc_key 优先按 document uuid 精确查（同名页唯一）；
        查不到则回退按 "板名::页名" 复合标题查。doc_type=3 时读
        PCB/<uuid>.epcb（uuid 或 project.json pcbs 的文件名均可）。"""
        ck = ("text", doc_type, doc_key)
        if ck in self._records_cache:
            return self._records_cache[ck]
        text = None
        if doc_type == 3:
            pu = doc_key if f"PCB/{doc_key}.epcb" in self._names else None
            if pu is None:
                for u, t in self.obj.get("pcbs", {}).items():
                    if t == doc_key:
                        pu = u
                        break
            fname = f"PCB/{pu}.epcb" if pu else None
            if fname in self._names:
                text = self.zip.read(fname).decode("utf-8", errors="replace")
            self._records_cache[ck] = text
            return text
        key = self._page_index.get(doc_key)
        if key is None:
            self._records_cache[ck] = None
            return None
        sch_uuid, page_id = key
        fname = f"SHEET/{sch_uuid}/{page_id}.esch"
        if fname not in self._names:
            self._records_cache[ck] = None
            return None
        text = self.zip.read(fname).decode("utf-8", errors="replace")
        self._records_cache[ck] = text
        return text

    def sheet_records(self, doc_key, doc_type=1):
        """取一页解析后的记录数组。doc_key 同 sheet_text（uuid 优先，复合标题回退）。
        .epro 的 COMPONENT a[2] 是符号 uuid 引用（非 V2 的标题字符串），
        这里归一化为空串，实例名由 parse_sheet 从 Name 属性兜底。"""
        ck = (doc_key, doc_type)
        if ck in self._records_cache:
            cached = self._records_cache[ck]
            if isinstance(cached, list):
                return cached
        text = self.sheet_text(doc_key, doc_type)
        if text is None:
            return None
        records = []
        bad = 0
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                a = json.loads(line)
            except Exception:
                bad += 1
                continue
            if isinstance(a, list) and len(a) > 2 and a[0] == "COMPONENT":
                # .epro 的 COMPONENT a[2] 多数是真实 PART 名（如 OPA2189ID.2），
                # 仅图框/特殊符号为 16/32 位 hex 符号 uuid；只清空裸 hex uuid，
                # 保留 PART 名避免多单元器件丢失子单元信息。
                if isinstance(a[2], str) and re.fullmatch(r"[0-9a-f]{16,32}", a[2], re.I):
                    a = list(a)
                    a[2] = ""
            elif isinstance(a, list) and len(a) > 2 and a[0] == "WIRE":
                # B-P2：.epro 的 WIRE segs 是"平铺点链"（[[x1,y1,x2,y2,x3,y3,..]]），
                # 与 V2 嵌套段表示不同——在**后端内**归一为嵌套段
                # [[x1,y1,x2,y2],...]，使消费点只面对一种形状。
                a = list(a)
                a[2] = _canon_segs(a[2])
            records.append(a)
        _warn_bad_rows("页记录", doc_key, bad)
        self._records_cache[ck] = records
        return records

    PCB_SUPPORT = True

    def pcb_docs(self):
        """project.json pcbs: {uuid: 文件名(.brd)}；文件名即用户可见标题。"""
        return [(u, t or u) for u, t in self.obj.get("pcbs", {}).items()]

    def doc_metas(self):
        rows = []
        for u, t, s, dt in self.sheets():
            key = self._page_index.get(u)
            ts = ""
            if key:
                fname = f"SHEET/{key[0]}/{key[1]}.esch"
                if fname in self._names:
                    zi = self.zip.getinfo(fname)
                    ts = (f"{zi.date_time[0]:04d}-{zi.date_time[1]:02d}-"
                          f"{zi.date_time[2]:02d} "
                          f"{zi.date_time[3]:02d}:{zi.date_time[4]:02d}")
            rows.append({"uuid": u, "docType": dt, "title": t,
                         "schematic": s, "created": ts, "updated": ts,
                         "ticket": "", "note": "ZIP导出时间"})
        for u, t in self.pcb_docs():
            fname = f"PCB/{u}.epcb"
            ts = ""
            if fname in self._names:
                zi = self.zip.getinfo(fname)
                ts = (f"{zi.date_time[0]:04d}-{zi.date_time[1]:02d}-"
                      f"{zi.date_time[2]:02d} "
                      f"{zi.date_time[3]:02d}:{zi.date_time[4]:02d}")
            rows.append({"uuid": u, "docType": 3, "title": t,
                         "schematic": "", "created": ts, "updated": ts,
                         "ticket": "", "note": "ZIP导出时间"})
        return rows

    def symbol_records(self, symbol_uuid):
        if not symbol_uuid:
            return None
        fname = f"SYMBOL/{symbol_uuid}.esym"
        if fname not in self._names:
            return None
        text = self.zip.read(fname).decode("utf-8", errors="replace")
        arrs = []
        bad = 0
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                a = json.loads(line)
            except Exception:
                bad += 1
                continue
            if isinstance(a, list):
                arrs.append(a)
        _warn_bad_rows("符号记录", symbol_uuid, bad)
        return arrs

    def device_map(self):
        if self._dmap_cache is not None:
            return self._dmap_cache
        out = {}
        for uuid, dev in self._devices.items():
            if not isinstance(dev, dict):
                continue
            attrs = dev.get("attributes") or {}
            # display 位（型号列）优先取 MPN 类属性，Supplier Part 仅作兜底
            disp = ""
            for k in ("Manufacturer Part", "Manufacturer Part Number",
                      "MPN", "Part Number", "Supplier Part"):
                if attrs.get(k):
                    disp = attrs[k]
                    break
            out[uuid] = (dev.get("title") or "", disp,
                         attrs.get("Description") or dev.get("description") or "")
        for uuid, sym in self._symbols.items():
            if not isinstance(sym, dict) or uuid in out:
                continue
            out[uuid] = (sym.get("title") or "", "", "")
            self._dmap_cache = out
        return out

    def cbb_symbol_board_map(self):
        """CBB 黑盒精确映射（.epro 单文件即可，无需组合文件）：
        project.json.symbols[黑盒uuid].title == 模板板名（立创EDA 导入时的
        还原机制）。键 = 实例 Symbol 属性值（uuid），值 = 板名。"""
        if self._cbb_sym_map is None:
            m = {}
            for u, sym in self._symbols.items():
                if not isinstance(sym, dict):
                    continue
                t = sym.get("title") or ""
                if sym.get("docType") == 17 or (t and t in self._boards):
                    m[u] = t
            self._cbb_sym_map = m
        return self._cbb_sym_map

    def datasheet_rows(self):
        rows = []
        for uuid, dev in self._devices.items():
            if not isinstance(dev, dict):
                continue
            url = (dev.get("attributes") or {}).get("Datasheet")
            if url:
                d = self.device_map().get(uuid, ("", "", ""))
                rows.append({"device": d[1] or d[0] or uuid, "url": url})
        return rows

    def project_title(self):
        """V2 导出：project.json 无 title 字段（.epro 不含内部工程名），
        只能靠文件名——返回 None。"""
        return None

    def hierarchy(self):
        """板 → {原理图(页), PCB}；.epro 数据完备（boards 含 schematic+pcb），
        无游离实体时 free 为空。"""
        pcb_title = {}
        for u, p in (self.obj.get("pcbs") or {}).items():
            pcb_title[u] = (p.get("title") or p.get("name") or u
                            if isinstance(p, dict) else str(p))
        sch_title = {u: (s.get("name") or u)
                     for u, s in self._schematics.items()}
        # 页按 板 聚合（sheets() 行 = (page_uuid, "板::页", 板名, 1)）
        pages_by_board = {}
        for pu, title, bt, _dt in self.sheets():
            pages_by_board.setdefault(bt, []).append(
                {"uuid": pu, "title": title.split("::", 1)[-1]})
        boards, used_sch, used_pcb = [], set(), set()
        for bname, b in self._boards.items():
            su = b.get("schematic")
            pu_ = b.get("pcb")
            used_sch.add(su)
            used_pcb.add(pu_)
            boards.append({
                "uuid": bname, "title": bname,
                "schematics": [{"uuid": su,
                                "title": sch_title.get(su, su or ""),
                                "pages": sorted(
                                    pages_by_board.get(bname, []),
                                    key=lambda x: natkey(x["title"]))}],
                "pcbs": ([{"uuid": pu_, "title": pcb_title.get(pu_, pu_)}]
                         if pu_ else [])})
        free_sch = [{"uuid": u, "title": sch_title.get(u, u),
                     "pages": sorted(pages_by_board.get(
                         sch_title.get(u, u), []),
                         key=lambda x: natkey(x["title"]))}
                    for u in self._schematics if u not in used_sch]
        free_pcb = [{"uuid": u, "title": pcb_title.get(u, u)}
                    for u in pcb_title if u not in used_pcb]
        return {"project": self.project_name(),
        "project_title": self.project_title(), "boards": boards,
                "free": {"schematics": free_sch, "pages": [],
                         "pcbs": free_pcb}}

    def device_attrs(self, device_uuid):
        dev = self._devices.get(device_uuid)
        if isinstance(dev, dict):
            return dict(dev.get("attributes") or {})
        return {}

    def symbol_of_device(self, device_uuid):
        if not device_uuid:
            return None
        dev = self._devices.get(device_uuid)
        if isinstance(dev, dict) and isinstance(dev.get("attributes"), dict):
            return dev["attributes"].get("Symbol")
        return None

    def symbol_pins(self, symbol_uuid):
        """Parse SYMBOL/<uuid>.esym into lceda_reader's dict shape.

        ``HEAD.originX/Y`` is the symbol-local origin; instance coordinates are
        origin-relative, so pin coordinates subtract it.
        """
        if not symbol_uuid:
            return None
        if symbol_uuid in self._symbol_pin_cache:
            return self._symbol_pin_cache[symbol_uuid]
        fname = f"SYMBOL/{symbol_uuid}.esym"
        if fname not in self._names:
            return None
        text = self.zip.read(fname).decode("utf-8", errors="replace")
        pins, names, numbers, pin_types = {}, {}, {}, {}
        bbox = None
        cur_part = None
        symbol_type = None
        origin_x = origin_y = 0.0
        bad = 0
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                a = json.loads(line)
            except Exception:
                bad += 1
                continue
            if not isinstance(a, list) or len(a) < 2:
                continue
            if a[0] == "HEAD" and len(a) > 1 and isinstance(a[1], dict):
                symbol_type = a[1].get("symbolType")
                origin_x = float(a[1].get("originX", 0) or 0)
                origin_y = float(a[1].get("originY", 0) or 0)
            elif a[0] == "PART" and len(a) > 2 and isinstance(a[2], dict):
                cur_part = a[1]
                b = a[2].get("BBOX")
                if b and len(b) == 4:
                    bbox = [min(b[0], b[2]), min(b[1], b[3]),
                            max(b[0], b[2]), max(b[1], b[3])]
            elif a[0] == "PIN" and len(a) >= 8:
                pins[a[1]] = {"id": a[1], "x": (a[4] or 0) - origin_x,
                              "y": (a[5] or 0) - origin_y,
                              "rot": a[7] if a[7] is not None else 0,
                              "part": cur_part, "name": None,
                              "number": None, "pin_type": None}
            elif a[0] == "ATTR" and len(a) >= 5 and a[2] in pins:
                if a[3] == "NAME":
                    names[a[2]] = a[4]
                elif a[3] == "NUMBER":
                    numbers[a[2]] = str(a[4])
                elif a[3] == "Pin Type":
                    pin_types[a[2]] = a[4]
        for pid, p in pins.items():
            p["name"] = names.get(pid) or numbers.get(pid) or "1"
            p["number"] = numbers.get(pid)
            p["pin_type"] = pin_types.get(pid)
        result = {"pins": list(pins.values()), "bbox": bbox,
                  "parts": sorted({p["part"] for p in pins.values()}),
                  "symbol_type": symbol_type}
        _warn_bad_rows("符号引脚", symbol_uuid, bad)
        self._symbol_pin_cache[symbol_uuid] = result
        return result


class Epro2DB(SchemaBackend):
    """立创EDA ``.epro2``（V3 导出，project2.json + *.epru 增量日志）后端。

    epru 行格式 ``{header}||{body}|``：DOCHEAD 开启文档（docType BOARD/SCH/
    SCH_PAGE/SYMBOL/DEVICE/FOOTPRINT/PCB/INSTANCE/CONFIG），同 uuid 多段按
    ticket 最终一致合并。本后端把 V3 记录转换为 V2 数组模型供既有解析层
    复用：COMPONENT(x/y/rotation/isMirror)+ATTR(parentId,key,value)+
    WIRE(LINE.lineGroup 聚合为嵌套段)；坐标统一转换为 V2 语义（减 CANVAS
    原点 + Y 取反）。
    V3 特性：实例 ATTR ``Symbol``=符号文档 uuid（兼容按标题解析）；引脚名/
    号为 ATTR 键 ``Pin Name``/``Pin Number``；符号类型 = META.docType
    （17=CBB/18=电源/19=NetPort/22=Short/25=OffPage）；CBB 黑盒 title 即
    模板板名，source 指外部工程。"""

    FORMAT_NAME = "立创EDA .epro2（V3 ZIP 导出）"

    def __init__(self, path):
        super().__init__(path)
        self.zip = zipfile.ZipFile(self.path)
        eprus = [n for n in self.zip.namelist() if n.endswith(".epru")]
        if not eprus:
            raise ValueError(f"{path} 内无 .epru 日志")
        self.epru_name = eprus[0]
        try:
            self.pj2 = json.loads(self.zip.read("project2.json"))
        except Exception:
            self.pj2 = {}
        self._lines = None
        self._docs = {}          # uuid -> {"docType","segs":[(s,e,ticket)]}
        self._meta = {}          # uuid -> 最新 META body
        self._dh = {}            # uuid -> [DOCHEAD 编辑元数据(时间/人/版本)]
        self._boards = []        # (uuid, title, sort)
        self._schs = {}          # uuid -> {"title","board"}
        self._pages = {}         # uuid -> {"title","schematic","zIndex"}
        self._rec_cache = {}
        self._text_cache = {}
        self._sym_cache = {}
        self._index()

    # -- 索引 -------------------------------------------------------------
    def _lines_of(self):
        if self._lines is None:
            data = self.zip.read(self.epru_name).decode("utf-8",
                                                        errors="replace")
            self._lines = data.split("\n")
        return self._lines

    @staticmethod
    def _jl(s):
        try:
            return json.loads(s)
        except Exception:
            return None

    def _index(self):
        lines = self._lines_of()
        cur = None
        deleted = {}             # uuid -> ((段序, ticket), isDelete)
        for i, ln in enumerate(lines):
            head, _, body = ln.partition("||")
            # JSON object key order and whitespace are not format semantics.
            # 保守预筛：DOCHEAD/META/DELETE_DOC 与 \u 转义均不出现时，绝不可
            # 能是文档状态记录，跳过 json.loads（语义 100% 等价）。
            if ("DOCHEAD" not in head and "META" not in head
                    and "DELETE_DOC" not in head and "\\u" not in head):
                continue
            h = self._jl(head)
            if not h:
                continue
            t = h.get("type")
            b = self._jl(body.rstrip("|")) if t in ("DOCHEAD", "META", "DELETE_DOC") else None
            if t == "DOCHEAD" and b:
                u = b.get("uuid")
                if cur:
                    # 先闭合上一段（同 uuid 重开时避免旧段未闭合
                    # 吞掉文件尾部全部行）
                    self._docs[cur[0]]["segs"][-1] = \
                        (cur[1], i, cur[2])
                d = self._docs.get(u)
                if d is None:
                    d = self._docs[u] = {"docType": b.get("docType"),
                                         "segs": []}
                d["segs"].append((i, None, h.get("ticket", 0)))
                # DOCHEAD body 含编辑元数据（实证 439 例）：
                # updateTime(epoch ms)/version/editVersion/user
                # {uuid,nickname,username}——uuid 是跨工程稳定身份
                # （昵称可改），对比旧工程编辑人须用 uuid
                dh = self._dh.setdefault(u, [])
                uh = b.get("user") or {}
                dh.append({"updateTime": b.get("updateTime"),
                           "user": uh.get("nickname") or "",
                           "username": uh.get("username") or "",
                           "user_uuid": uh.get("uuid") or "",
                           "version": b.get("version") or "",
                           "editVersion": b.get("editVersion") or ""})
                cur = (u, i, h.get("ticket", 0))
            elif t == "META" and b is not None and cur:
                rank = (len(self._docs[cur[0]]["segs"]) - 1,
                        h.get("ticket", 0))
                old = self._meta.get(cur[0])
                if not old or rank >= old.get("_r", (-1, -1)):
                    b["_r"] = rank
                    b["_t"] = h.get("ticket", 0)
                    self._meta[cur[0]] = b
            elif t == "DELETE_DOC" and isinstance(b, dict) and cur:
                state = b.get("isDelete")
                if isinstance(state, bool):
                    rank = (len(self._docs[cur[0]]["segs"]) - 1,
                            h.get("ticket", 0))
                    old = deleted.get(cur[0])
                    if old is None or rank >= old[0]:
                        deleted[cur[0]] = (rank, state)
        if cur:
            self._docs[cur[0]]["segs"][-1] = (cur[1], len(lines), cur[2])
        # DELETE_DOC 是可撤销的文档状态，不是删除原子/删除日志。只从活动
        # 索引移除最终为已删除的文档；原始 _lines 保留，false 可恢复旧记录。
        for u, (_rank, is_deleted) in deleted.items():
            if is_deleted:
                self._docs.pop(u, None)
                self._meta.pop(u, None)
                self._dh.pop(u, None)
        # 结构树：BOARD / SCH(board) / SCH_PAGE(schematic)
        for u, d in self._docs.items():
            m = self._meta.get(u) or {}
            dt = d["docType"]
            if dt == "BOARD":
                self._boards.append((u, m.get("title") or u,
                                     m.get("zIndex") or 0))
            elif dt == "SCH":
                self._schs[u] = {"title": m.get("title") or u,
                                 "board": m.get("board")}
            elif dt == "SCH_PAGE":
                self._pages[u] = {"title": m.get("title") or u,
                                  "schematic": m.get("schematic") or m.get("schematic_uuid"),
                                  "zIndex": m.get("zIndex") or 0}
        self._boards.sort(key=lambda x: x[2])

    def _iter_doc_lines(self, uuid):
        """聚合某文档全部段，并按 V3 增量日志语义合并：同 (type,id) 记录
        以 (段序, ticket) 双键取最新——ticket 在各段内独立计数，不能全局
        比较；否则历史编辑轨迹叠加（新旧 LINE 全聚进同一 WIRE）或误覆盖。"""
        d = self._docs.get(uuid)
        if not d:
            return iter(())
        lines = self._lines_of()
        best = {}
        seq = 0
        for si, (s, e, _t) in enumerate(d["segs"]):
            for ln in lines[s:e]:
                head, _, body = ln.partition("||")
                h = self._jl(head)
                if not h:
                    continue
                key = (h.get("type"), str(h.get("id")))
                rank = (si, h.get("ticket", 0))
                old = best.get(key)
                if old is None or rank >= old[0]:
                    seq += 1
                    best[key] = (rank, seq, ln, h, body)
        ordered = sorted(best.values(), key=lambda x: x[1])
        # 墓碑过滤 + 几何组声明集：单遍解析 body 并复用 (ln, h, b)，
        # 避免对同一批 merged 行重复 partition/json.loads 3-4 遍。
        dead = set()
        declared = set()
        parsed = []
        for _r, _q, ln, h, body in ordered:
            b = self._jl(body.rstrip("|"))
            parsed.append((ln, h, b))
            if not b:
                dead.add(str(h.get("id")))
            elif h.get("type") in ("WIRE", "BUS"):
                declared.add(str(h.get("id")))
        orphans = 0
        if dead or declared:
            kept = []
            for ln, h, b in parsed:
                if str(h.get("id")) in dead:
                    continue
                bd = b if isinstance(b, dict) else {}
                ht = h.get("type")
                if ht == "LINE":
                    g = bd.get("lineGroup")
                    if g in dead:
                        continue
                    if declared and g and g not in declared:
                        orphans += 1
                        continue
                if ht == "ATTR" and bd.get("parentId") in dead:
                    continue
                kept.append(ln)
            merged = kept
        else:
            merged = [ln for ln, _h, _b in parsed]
        if orphans:
            wk = ("v3-orphan-line", str(uuid))
            if wk not in _WARN_ONCE:
                _WARN_ONCE.add(wk)
                print(f"[lceda_reader] 提示: 文档 {uuid} 有 {orphans} 段几何属于"
                      f"已删除的导线/总线（无 WIRE/BUS 记录），已忽略",
                      file=sys.stderr)
        return iter(merged)

    # -- duck-typed API ----------------------------------------------------
    def schematics(self):
        return [(u, t, t) for u, t, _ in self._boards]

    def schem_map(self):
        m = {t: (t, t) for _, t, _ in self._boards}
        board_uuids = {u for u, _, _ in self._boards}
        # 游离 SCH（无有效 board uuid）也登记到 schem_map，避免命令层显示 "?"
        # 且允许 --schematic 按游离 SCH 标题消歧选择页。
        for u, s in self._schs.items():
            if s.get("board") not in board_uuids:
                st = s.get("title") or u
                m.setdefault(st, (st, st))
        return m

    def sheets(self, doc_type=1):
        sch_board = {u: s["board"] for u, s in self._schs.items()}
        board_title = {u: t for u, t, _ in self._boards}
        # 权威归属仅为 SCH.META.board -> BOARD uuid；无有效 board 的游离 SCH
        # 直接保留自身 SCH 标题，不再靠去 .sch* 后缀按标题猜板。
        sch_free_label = {
            u: (s.get("title") or u)
            for u, s in self._schs.items()
            if s.get("board") not in board_title
        }
        rows = []
        for pu, p in self._pages.items():
            su = p["schematic"]
            bt = board_title.get(sch_board.get(su)) \
                or sch_free_label.get(su) or "?"
            rows.append((pu, f"{bt}::{p['title']}", bt, 1))
        rows.sort(key=lambda r: r[1])
        return rows

    def sheet_text(self, doc_key, doc_type=1):
        recs = self.sheet_records(doc_key)
        if recs is None:
            return None
        return "\n".join(json.dumps(r, ensure_ascii=False) for r in recs)

    def sheet_records(self, doc_key, doc_type=1):
        """V3 记录 -> V2 数组模型（COMPONENT/ATTR/WIRE 顺序输出，
        WIRE 段由 LINE.lineGroup 聚合为嵌套 [[x1,y1,x2,y2],...]）。
        TEXT 行（设计注释）一并转换。doc_type=3 时解析 PCB 文档并转换为
        V2 PCB 布局模型（ATTR key/value 在 [7]/[8]，与 LcedaDB 一致）。"""
        ck = (doc_key, doc_type)
        if ck in self._rec_cache:
            return self._rec_cache[ck]
        if doc_key not in self._docs:
            return None
        # 契约：doc_type=1 只服务原理图页——PCB/INSTANCE 等文档走
        # 各自路径（doc_type=3 / symbol_records），防误当 SCH 解析
        if doc_type == 1 and self._docs[doc_key].get("docType") \
                not in ("SCH_PAGE", None):
            self._rec_cache[ck] = None
            return None
        if doc_type == 3:
            out = []
            for ln in self._iter_doc_lines(doc_key):
                head, _, body = ln.partition("||")
                h = self._jl(head)
                if not h:
                    continue
                b = self._jl(body.rstrip("|")) or {}
                t = h.get("type")
                if t == "COMPONENT":
                    attrs = b.get("attrs")
                    # 官方 PCB COMPONENT 布局(PCB文档格式 §10.1)：
                    # [id,分组(2),层(3),X(4),Y(5),旋转(6),属性(7),锁定(8)]
                    out.append(["COMPONENT", h.get("id"), 0,
                                b.get("layerId") or 0,
                                b.get("x") or 0, b.get("y") or 0,
                                b.get("angle") or 0,
                                attrs if isinstance(attrs, dict) else {},
                                0])
                elif t == "ATTR":
                    k, v = b.get("key"), b.get("value")
                    if k and v is not None:
                        out.append(["ATTR", h.get("id") or "", "",
                                    b.get("parentId") or "", "",
                                    None, None, str(k), str(v)])
                elif t == "NET":
                    try:
                        nm = json.loads(h.get("id") or "null")[1]
                    except Exception:
                        wk = ("v3-net", h.get("id"))
                        if wk not in _WARN_ONCE:
                            _WARN_ONCE.add(wk)
                            print(f"[lceda_reader] 警告: V3 NET 记录 id 解析失败"
                                  f"({h.get('id')})，该导线网络名丢失",
                                  file=sys.stderr)
                        nm = None
                    if nm:
                        out.append(["NET", nm])
                elif t == "PAD_NET":
                    try:
                        cid, pin, pad = (json.loads(h.get("id"))or [None]*4)[1:4]
                    except Exception:
                        wk = ("v3-padnet", h.get("id"))
                        if wk not in _WARN_ONCE:
                            _WARN_ONCE.add(wk)
                            print(f"[lceda_reader] 警告: V3 PAD_NET 记录 id 解析失败"
                                  f"({h.get('id')})，引脚归属降级",
                                  file=sys.stderr)
                        cid = pin = pad = None
                    out.append(["PAD_NET", cid, pin,
                                b.get("padNet") or "", pad])
            self._rec_cache[ck] = out
            return out
        comps, attrs, wires, texts = [], [], {}, []
        bus_entries = []    # BUS.busEntry -> ["BUSENTRY", eid, bus_id, order, x, y, rot]
        # 页 CANVAS 原点（V3 符号/页坐标需先减原点再翻转 Y）
        ox = oy = 0.0
        for ln in self._iter_doc_lines(doc_key):
            if '"CANVAS"' in ln[:18]:
                b = self._jl(ln.partition("||")[2].rstrip("|")) or {}
                ox = b.get("originX") or 0
                oy = b.get("originY") or 0
                break
        for ln in self._iter_doc_lines(doc_key):
            head, _, body = ln.partition("||")
            h = self._jl(head)
            if not h:
                continue
            b = self._jl(body.rstrip("|"))
            if b is None:
                continue
            t = h.get("type")
            if t == "COMPONENT":
                cid = h.get("id")
                # a[2](title 位)放 partId：V3 的 partId 即符号内 PART 名
                # （如 "OPA2189ID.2"），比 Name 属性更完备可靠。
                # V3 为 Y 向上坐标系：先减 CANVAS 原点，再统一 Y 取反翻转
                # 为 V2 的 Y 向下语义。
                comps.append(["COMPONENT", cid, b.get("partId") or "",
                              (b.get("x") or 0) - ox,
                              -((b.get("y") or 0) - oy),
                              b.get("rotation") or 0,
                              1 if b.get("isMirror") else 0, {}, 0])
                for k, v in (b.get("attrs") or {}).items():
                    if v:
                        attrs.append(["ATTR", "", cid, k, str(v)])
            elif t == "ATTR":
                pid = b.get("parentId") or ""
                k = b.get("key")
                v = b.get("value")
                if k == "NO_CONNECT" and pid:
                    # V3 的 NO_CONNECT parentId 为 "实例cid-引脚id"（横杠复合），
                    # 归一化为 V2 的直接拼接形式供 parse_sheet 匹配
                    pid = pid.replace("-", "")
                if k and v is not None:
                    attrs.append(["ATTR", h.get("id") or "", pid, k, str(v)])
            elif t == "WIRE":
                wid = h.get("id")
                wires.setdefault(wid, [])
            elif t == "BUS":
                # V3 总线：busEntry 嵌在 BUS 记录体内（非独立 BUSENTRY 行）。
                # bus_id 同时是总线图形 LINE 的 lineGroup（生成同 id 的
                # WIRE 记录，NET 属性即总线组名，如 D[0:7]）。
                bid = h.get("id")
                for eid, e in (b.get("busEntry") or {}).items():
                    if not isinstance(e, dict):
                        continue
                    bus_entries.append(
                        ["BUSENTRY", eid, bid,
                         e.get("order") or 0,
                         (e.get("pointX") or 0) - ox,
                         -((e.get("pointY") or 0) - oy),
                         e.get("rotation") or 0])
            elif t == "LINE":
                g = b.get("lineGroup")
                if g:
                    wires.setdefault(g, []).append(
                        [(b.get("startX") or 0) - ox,
                         -((b.get("startY") or 0) - oy),
                         (b.get("endX") or 0) - ox,
                         -((b.get("endY") or 0) - oy)])
            elif t == "TEXT":
                v = b.get("value")
                if v:
                    texts.append(["TEXT", h.get("id") or "",
                                  (b.get("x") or 0) - ox,
                                  -((b.get("y") or 0) - oy),
                                  b.get("rotation") or 0, str(v)])
        recs = comps + attrs
        for wid, segs in wires.items():
            recs.append(["WIRE", wid,
                         [s for s in segs
                          if all(v is not None for v in s)]])
        recs.extend(texts)
        recs.extend(bus_entries)
        self._rec_cache[ck] = recs
        return recs

    PCB_SUPPORT = True

    def pcb_docs(self):
        return [(u, (self._meta.get(u) or {}).get("title") or u)
                for u, d in self._docs.items() if d.get("docType") == "PCB"]

    def doc_metas(self):
        """DOCHEAD.updateTime/user 实证存在（439 例）——创建=最早段
        时间，最后编辑=最晚段时间+编辑人。"""
        import datetime as _dt
        sm = self.schem_map()
        board_title = {u: t for u, t, _ in self._boards}

        def fmt(ms):
            if not ms:
                return ""
            try:
                return _dt.datetime.fromtimestamp(
                    ms / 1000).strftime("%Y-%m-%d %H:%M")
            except (ValueError, OSError, OverflowError):
                return ""

        rows = []
        for u, d in self._docs.items():
            dt = d.get("docType")
            if dt not in ("SCH_PAGE", "SCH", "PCB", "BOARD"):
                continue
            m = self._meta.get(u) or {}
            segs = d.get("segs", [])
            mt = max((t for _, _, t in segs), default=0)
            dhs = self._dh.get(u, [])
            times = [x.get("updateTime") for x in dhs
                     if x.get("updateTime")]
            created = fmt(min(times)) if times else ""
            updated = fmt(max(times)) if times else ""
            last_user = last_uuid = last_username = ""
            if times:
                last = max(dhs, key=lambda x: x.get("updateTime") or 0)
                last_user = last.get("user") or ""
                last_uuid = last.get("user_uuid") or ""
                last_username = last.get("username") or ""
            sch = ""
            if dt == "SCH_PAGE":
                su = m.get("schematic") or ""
                sd = sm.get(su, (su, su))
                sch = sd[0] or sd[1] or su
            elif dt == "PCB":
                sch = board_title.get(m.get("board") or "", "")
            rows.append({"uuid": u, "docType": dt,
                         "title": m.get("title") or u,
                         "schematic": sch, "created": created,
                         "updated": updated, "ticket": mt,
                         "user": last_user, "username": last_username,
                         "user_uuid": last_uuid,
                         "note": f"段数{len(segs)}"})
        return rows

    def device_map(self):
        """DEVICE 文档 META.attributes 为权威属性集；SYMBOL 文档兜底。"""
        if self._dmap_cache is not None:
            return self._dmap_cache
        out = {}
        for u, d in self._docs.items():
            if d["docType"] != "DEVICE":
                continue
            m = self._meta.get(u) or {}
            a = m.get("attributes") or {}
            disp = ""
            for k in ("Manufacturer Part", "Manufacturer Part Number",
                      "MPN", "Part Number", "Supplier Part"):
                if a.get(k):
                    disp = a[k]
                    break
            out[u] = (m.get("title") or "", disp,
                      a.get("Description") or m.get("description") or "")
        for u, d in self._docs.items():
            if d["docType"] == "SYMBOL" and u not in out:
                m = self._meta.get(u) or {}
                out[u] = (m.get("title") or "", "", "")
        # 实例 Device 值未命中 DEVICE 文档时（导出库不全），用页上实例
        # 自带属性（Manufacturer Part/LCSC Part Name/Description）合成条目
        have = set(out)
        inst_attrs = {}
        for u, d in self._docs.items():
            if d["docType"] != "SCH_PAGE":
                continue
            cur_dev = None
            ent = {}
            for ln in self._iter_doc_lines(u):
                if '"ATTR"' not in ln[:16]:
                    continue
                b = self._jl(ln.partition("||")[2].rstrip("|"))
                if not b:
                    continue
                k, v = b.get("key"), b.get("value")
                if k == "Device":
                    if cur_dev and ent:
                        inst_attrs.setdefault(cur_dev, ent)
                    cur_dev, ent = v, {}
                elif cur_dev is not None and k in (
                        "Manufacturer Part", "LCSC Part Name",
                        "Description", "Supplier Part"):
                    ent[k] = v
            if cur_dev and ent:
                inst_attrs.setdefault(cur_dev, ent)
        for du, ent in inst_attrs.items():
            if du and du not in have:
                disp = (ent.get("Manufacturer Part")
                        or ent.get("LCSC Part Name") or "")
                out[du] = ("", disp, ent.get("Description") or "")
        self._dmap_cache = out
        return out

    def device_attrs(self, device_uuid):
        m = self._meta.get(device_uuid)
        if m and isinstance(m.get("attributes"), dict):
            return dict(m["attributes"])
        return {}

    def symbol_of_device(self, device_uuid):
        """V3 桥接：DEVICE META.attributes['Symbol'] = 符号文档 uuid
        （部分实例缺 Symbol 属性时，靠此桥接解析引脚）。"""
        m = self._meta.get(device_uuid)
        if m:
            return (m.get("attributes") or {}).get("Symbol") or None
        return None

    def datasheet_rows(self):
        rows = []
        for u, d in self._docs.items():
            if d["docType"] != "DEVICE":
                continue
            m = self._meta.get(u) or {}
            url = (m.get("attributes") or {}).get("Datasheet")
            if url:
                dm = self.device_map().get(u, ("", "", ""))
                rows.append({"device": dm[1] or dm[0] or u, "url": url})
        return rows

    def project_title(self):
        """V3 导出：project2.json.title 为用户命名工程名。"""
        return self.pj2.get("title") or None

    def hierarchy(self):
        """板 → {原理图(页), PCB}；严格以 UUID 引用（SCH/PCB META.board）
        为唯一权威归板依据，不按标题去 .sch* 后缀猜测；无有效 board 的
        SCH/PCB 如实归入 free。"""
        board_uuid_title = {u: t for u, t, _ in self._boards}
        sch_of_board = {}
        free_sch = []
        for u, s in self._schs.items():
            bt = board_uuid_title.get(s.get("board"))
            entry = {"uuid": u, "title": s["title"] or u}
            if bt:
                sch_of_board.setdefault(bt, []).append(
                    (s.get("zIndex") or 0, entry))
            else:
                free_sch.append(entry)
        pages_by_sch = {}
        for pu, p in self._pages.items():
            pages_by_sch.setdefault(p["schematic"], []).append(
                {"uuid": pu, "title": p["title"]})
        pcb_meta = {u: (self._meta.get(u) or {})
                    for u, d in self._docs.items() if d["docType"] == "PCB"}
        boards = []
        claimed_pcb = set()
        for bu, bt, _z in self._boards:
            slst = []
            for _z, e in sorted(sch_of_board.get(bt, []),
                                key=lambda x: x[0]):
                e["pages"] = sorted(pages_by_sch.get(e["uuid"], []),
                                    key=lambda x: natkey(x["title"]))
                slst.append(e)
            plst = [{"uuid": u, "title": (m.get("title") or u)}
                    for u, m in sorted(pcb_meta.items())
                    if m.get("board") == bu]
            claimed_pcb.update(e["uuid"] for e in plst)
            boards.append({"uuid": bu, "title": bt,
                           "schematics": slst, "pcbs": plst})
        for e in free_sch:
            e["pages"] = sorted(pages_by_sch.get(e["uuid"], []),
                                key=lambda x: natkey(x["title"]))
        free_pcbs = [{"uuid": u, "title": (m.get("title") or u)}
                     for u, m in sorted(pcb_meta.items())
                     if u not in claimed_pcb]
        return {"project": self.project_name(),
        "project_title": self.project_title(), "boards": boards,
                "free": {"schematics": free_sch, "pages": [],
                         "pcbs": free_pcbs}}

    def symbol_pins(self, symbol_uuid):
        """SYMBOL 文档 -> 引脚表。键：ATTR 'Pin Name'/'Pin Number'/'Pin Type'
        （parentId=PIN id）；symbol_type 仅 CBB 黑盒可判（META docType=17）。
        symbol_uuid 实参兼容 文档uuid / 符号标题（V3 实例 Symbol 属性值为
        标题，同 title 多版本取最新 ticket 的文档）。"""
        if not symbol_uuid:
            return None
        if symbol_uuid in self._sym_cache:
            return self._sym_cache[symbol_uuid]
        result = {"pins": [], "bbox": None, "parts": [],
                  "symbol_type": None}
        d = self._docs.get(symbol_uuid)
        if d is None:
            # 标题 -> 最新文档 uuid 解析
            su = self._sym_uuid_by_title(symbol_uuid)
            d = self._docs.get(su) if su else None
            if d is not None:
                self._sym_cache[symbol_uuid] = self.symbol_pins(su)
                return self._sym_cache[symbol_uuid]
        meta = self._meta.get(symbol_uuid) or {}
        if d is None or d["docType"] != "SYMBOL":
            self._sym_cache[symbol_uuid] = result
            return result
        # V3 符号类型 = META.docType：17=CBB / 18=电源 / 19=NetPort /
        # 22=Short 短接符 / 25=Off-Page 跨页连接器（按 NetPort 语义处理）/
        # 2=普通器件符号
        mdt = meta.get("docType")
        if mdt in (17, 18, 19, 22):
            result["symbol_type"] = mdt
        elif mdt == 25:
            result["symbol_type"] = 19
        pins = {}
        names, numbers, ptypes = {}, {}, {}
        parts = []
        bbox = None
        # 符号 CANVAS 原点：V3 引脚坐标先减原点再翻转 Y（与页同规则）
        ox = oy = 0.0
        for ln in self._iter_doc_lines(symbol_uuid):
            if '"CANVAS"' in ln[:18]:
                b = self._jl(ln.partition("||")[2].rstrip("|")) or {}
                ox = b.get("originX") or 0
                oy = b.get("originY") or 0
                break
        for ln in self._iter_doc_lines(symbol_uuid):
            head, _, body = ln.partition("||")
            h = self._jl(head)
            if not h:
                continue
            b = self._jl(body.rstrip("|"))
            if b is None:
                continue
            t = h.get("type")
            if t == "PART":
                pid = h.get("id")
                parts.append(pid)
                bb = b.get("BBOX")
                if bb and len(bb) == 4 and bbox is None:
                    bbox = [min(bb[0], bb[2]), min(bb[1], bb[3]),
                            max(bb[0], bb[2]), max(bb[1], bb[3])]
            elif t == "PIN":
                pins[h.get("id")] = {
                    "id": h.get("id"),
                    "x": (b.get("x") or 0) - ox,
                    "y": -((b.get("y") or 0) - oy),
                    "rot": b.get("rotation") or 0,
                    # V3 实测（2026-09-04）：x/y 是引脚**根部**，电端点
                    # tip = 根部沿 rotation 方向缩 length（10K: ±20 → ±10）
                    "len": b.get("length"),
                    "part": b.get("partId"), "name": None,
                    "number": None, "pin_type": None}
            elif t == "ATTR":
                pid = b.get("parentId")
                k = b.get("key")
                # 最终日志中更新后的 PIN 可排在未改动 ATTR 之后。先独立
                # 收集属性，扫描结束后按 parentId 关联，不能依赖记录顺序。
                if k == "Pin Name":
                    names[pid] = b.get("value")
                elif k == "Pin Number":
                    value = b.get("value")
                    numbers[pid] = str(value) if value is not None else None
                elif k == "Pin Type":
                    ptypes[pid] = b.get("value")
        for pid, p in pins.items():
            p["name"] = names.get(pid) or numbers.get(pid) or "1"
            p["number"] = numbers.get(pid)
            p["pin_type"] = ptypes.get(pid)
        result["pins"] = list(pins.values())
        result["parts"] = sorted(parts)
        result["bbox"] = bbox
        self._sym_cache[symbol_uuid] = result
        return result

    def _sym_uuid_by_title(self, title):
        """符号标题 -> 最新 SYMBOL 文档 uuid（懒索引，同 title 取 ticket 最大）。"""
        idx = getattr(self, "_sym_title_idx", None)
        if idx is None:
            idx = {}
            for u, d in self._docs.items():
                if d["docType"] != "SYMBOL":
                    continue
                m = self._meta.get(u) or {}
                t = m.get("title")
                if not t:
                    continue
                seg = d["segs"][-1][2] if d["segs"] else 0
                old = idx.get(t)
                if old is None or seg >= old[1]:
                    idx[t] = (u, seg)
            idx = {t: u for t, (u, _) in idx.items()}
            self._sym_title_idx = idx
        return idx.get(title)

    def cbb_instances(self):
        """V3 复用块实例唯一精确映射（INSTANCE 文档）：
        {(母图页uuid, 实例cid): {"src": 模板页uuid,
                                  "members": {模板元件cid: 母图位号},
                                  "member_attrs": {模板元件cid: 覆盖属性dict}}}
        INSTANCE uuid 编码 = `<sch>_$<母图页>~<实例cid>_$<模板页>`；
        INSTANCE_ATTR.id = 模板页内元件 cid，值.Designator = 母图位号
        （实测 22/22 全中）。这是立创EDA 自身的展开对应关系，唯一无需推断。"""
        idx = getattr(self, "_cbb_inst_idx", None)
        if idx is None:
            idx = {}
            for u, d in self._docs.items():
                if d["docType"] != "INSTANCE":
                    continue
                parts = u.split("_$")
                if len(parts) < 3 or "~" not in parts[1]:
                    continue
                page = parts[1].split("~", 1)[0]
                inst_cid = parts[1].split("~", 1)[1]
                src = parts[2]
                members = {}
                member_attrs = {}
                for ln in self._iter_doc_lines(u):
                    if '"INSTANCE_ATTR"' not in ln[:24]:
                        continue
                    h = self._jl(ln.partition("||")[0])
                    b = self._jl(ln.partition("||")[2].rstrip("|"))
                    if h and isinstance(b, dict):
                        cid_m = h.get("id")
                        if cid_m:
                            member_attrs.setdefault(cid_m, {}).update(b)
                            if b.get("Designator"):
                                members[cid_m] = b["Designator"]
                if src:
                    idx[(page, inst_cid)] = {
                        "src": src, "members": members,
                        "member_attrs": member_attrs,
                    }
            self._cbb_inst_idx = idx
        return idx

    def cbb_symbol_board_map(self):
        """CBB 黑盒：SYMBOL META docType=17，title 即模板板名。
        实例 Symbol 属性值 = 符号文档 uuid（V3 实测），故同时提供
        uuid 键与标题键两种映射。"""
        if self._cbb_sym_map is None:
            m = {}
            for u, d in self._docs.items():
                if d["docType"] != "SYMBOL":
                    continue
                mt = self._meta.get(u) or {}
                if mt.get("docType") == 17 and mt.get("title"):
                    m[u] = mt["title"]
                    m.setdefault(mt["title"], mt["title"])
            self._cbb_sym_map = m
        return self._cbb_sym_map


# ---------------------------------------------------------------- 格式路由

class Eprj3DB(SchemaBackend):
    """立创EDA V4 文件夹工程（.eprj3）只读后端。

    目录：``<root>/<name>.eprj3``（工程索引 JSON）+ ``sch/<板>/<页>.esch2``
    + ``pcb/<板>.epcb2``。记录仍为 ``{type,id,ticket}||{data}|`` 行式 JSON。

    坐标：实测 V4 页面/符号坐标数值与 .epro2 存储值一致，减 CANVAS 原点后
    不取反、不取反旋转角（与 Epro2DB 的 Y 翻转规则不同，见类参数与
    probes/verify_eprj3_backend.py）；PCB 坐标单位 mil，只服务 pcbsch
    属性核对，不参与 SCH 几何。

    与 V3 的差异按 docs/eprj3与V4格式调研-2026-10-01.md 处理：
    docType 为字符串（SCH_PAGE/SYMBOL/DEVICE/FOOTPRINT/PCB/INSTANCE）、
    判优键为文档+归一化 id（ticket 大者胜）、布尔为 true/false。
    """

    FORMAT_NAME = "立创EDA .eprj3（V4 文件夹）"
    PCB_SUPPORT = True
    # 坐标/旋转换算参数（2026-10-19 8 组矩阵标定，勿随意改动）：
    # 实测 V4 页面/符号坐标数值与 .epro2 存储值一致（yAxisDirection=up
    # 不需要额外翻转），rotation 也直接沿用；三项保留用于回归标定。
    PAGE_Y_SIGN = 1
    SYM_Y_SIGN = 1
    ROT_NEGATE = False

    def __init__(self, path):
        super().__init__(path)
        p = Path(path)
        self.root = p if p.is_dir() else p.parent
        idx = None
        cands = []
        if p.is_file():
            cands.append(p)
        cands.append(self.root / (self.root.name + ".eprj3"))
        cands.extend(sorted(self.root.glob("*.eprj3")))
        for cand in cands:
            if cand is not None and Path(cand).is_file():
                idx = Path(cand)
                break
        self.idx = {}
        if idx is not None:
            try:
                self.idx = json.loads(idx.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.idx = {}
        self._docs = {}          # uuid -> 文档 dict
        self._doc_file = {}      # uuid -> 文件路径
        self._sym_cache = {}
        self._rec_cache = {}
        self._sym_title_idx = None
        self._cbb_inst_idx = None
        self._pcb_loaded = False
        self._load_sch()

    # ---------------------------------------------------------- 文件/记录层
    @staticmethod
    def _rank(doc):
        """文档新旧排序依据：DOCHEAD.updateTime，其次最大 ticket。"""
        head = doc.get("head") or {}
        tickets = [h.get("ticket") or 0 for h, _b in doc.get("records") or []]
        tickets.extend(m[0] for m in doc.get("delete_marks") or [])
        # 官方 V4 平票规则：ticket 相同取 client 字典序更大者。
        return (head.get("updateTime") or 0, max(tickets, default=0),
                str(head.get("client") or ""))

    @staticmethod
    def _merge_records(records):
        """同 id 多记录按 ticket 取最大（V4 判优键=文档+归一化 id，type 不参与；
        平票按后出现者优先，足够覆盖本地保存的单文件场景）。

        body 为 None 表示官方“空 body=删除”墓碑：它参与 ticket 竞争，
        消费点必须跳过；不能把它当空对象继续解析。
        """
        best = {}
        order = []
        for i, (h, b) in enumerate(records):
            rid = h.get("id")
            key = ("id", str(rid)) if rid is not None else ("noid", i)
            tk = h.get("ticket") or 0
            if key not in best:
                order.append(key)
                best[key] = (h, b, tk)
            elif tk >= best[key][2]:
                best[key] = (h, b, tk)
        return [(best[k][0], best[k][1]) for k in order]

    def _scan_file(self, path, kind):
        docs = []
        cur = None
        try:
            fh = io.open(path, encoding="utf-8")
        except OSError:
            return
        with fh:
            for line in fh:
                head, sep, body = line.rstrip("\n").partition("||")
                if not sep:
                    continue
                try:
                    h = json.loads(head)
                except ValueError:
                    continue
                # 行尾只允许一个记录终止符 '|'，不能用 rstrip 把 JSON 字符串
                # 末尾的字面 '|' 一并吃掉。空 body / 非对象载荷按墓碑处理。
                raw = body[:-1] if body.endswith("|") else body
                raw = raw.strip()
                if not raw:
                    b = None
                else:
                    try:
                        b = json.loads(raw)
                    except ValueError:
                        b = None
                    if b is not None and not isinstance(b, dict):
                        b = None
                t = h.get("type")
                if t == "DOCHEAD":
                    if b is None:
                        cur = None
                        continue
                    cur = {"uuid": b.get("uuid"), "docType": b.get("docType"),
                           "head": dict(b), "records": [], "meta": {},
                           "canvas": {}, "file": str(path), "kind": kind,
                           "board": Path(path).parent.name,
                           "delete_marks": []}
                    if cur["uuid"]:
                        docs.append(cur)
                    continue
                if cur is None:
                    continue
                if t == "META":
                    # 官方规定 META 不能用空 body 删除；空载荷时保留旧值。
                    if b is not None:
                        cur["meta"] = b
                elif t == "CANVAS":
                    if b is not None:
                        cur["canvas"] = b
                elif t == "DELETE_DOC":
                    # 文档删除标记：isDelete=false 可撤销；按 ticket 最高者生效。
                    if b is not None:
                        cur["delete_marks"].append(
                            (h.get("ticket") or 0, bool(b.get("isDelete"))))
                else:
                    cur["records"].append((h, b))
        for d in docs:
            d["records"] = self._merge_records(d["records"])
            marks = d.get("delete_marks") or []
            d["deleted"] = bool(marks and max(marks)[1])
            rank = self._rank(d)
            old = self._docs.get(d["uuid"])
            if old is not None and self._rank(old) >= rank:
                continue
            if d["deleted"]:
                self._docs.pop(d["uuid"], None)
                self._doc_file.pop(d["uuid"], None)
                continue
            self._docs[d["uuid"]] = d
            self._doc_file[d["uuid"]] = Path(path)

    def _load_sch(self):
        for f in sorted(self.root.glob("sch/*/*.esch2")):
            self._scan_file(f, "sch")

    def _load_pcb(self):
        if self._pcb_loaded:
            return
        for f in sorted(self.root.glob("pcb/*.epcb2")):
            self._scan_file(f, "pcb")
        self._pcb_loaded = True

    # ---------------------------------------------------------- 板/页
    def project_title(self):
        return self.idx.get("name") or None

    def project_name(self):
        # 文件夹工程名可能含点号（如 Fresnel_V2.1_...），Path.stem 会截断，
        # 以工程根目录名为准。
        return self.root.name

    def schematics(self):
        prof = self.idx.get("profile") or {}
        schs = prof.get("schematics") or {}
        rows = [(u, (v.get("name") or u), (v.get("name") or u))
                for u, v in schs.items()]
        if rows:
            return rows
        # 索引缺失时按 sch/<板> 文件夹兜底
        return [(d.name, d.name, d.name) for d in sorted(self.root.glob("sch/*"))
                if d.is_dir()]

    def schem_map(self):
        return {u: (name, name) for u, name, _disp in self.schematics()}

    def sheets(self, doc_type=1):
        prof = self.idx.get("profile") or {}
        if doc_type == 1:
            meta = prof.get("sheets") or {}
            sm = self.schem_map()
            rows = []
            for u, d in self._docs.items():
                if d["docType"] != "SCH_PAGE":
                    continue
                m = meta.get(u) or {}
                title = (m.get("title") or (d["meta"] or {}).get("title")
                         or Path(d["file"]).stem)
                sch = m.get("schematic_uuid") or ""
                bt = (sm.get(sch) or (None,))[0] or d.get("board") or "?"
                rows.append((u, f"{bt}::{title}", sch, 1))
            rows.sort(key=lambda r: (natkey(r[1].split("::")[0]),
                                     natkey(r[1])))
            return rows
        self._load_pcb()
        pcbs = prof.get("pcbs") or {}
        rows = []
        for u, d in self._docs.items():
            if d["docType"] != "PCB":
                continue
            m = pcbs.get(u) or {}
            rows.append((u, (m.get("title") or (d["meta"] or {}).get("title") or u),
                         m.get("board") or "", 3))
        rows.sort(key=lambda r: natkey(r[1]))
        return rows

    def pcb_docs(self):
        return [(u, t) for u, t, _b, _dt in self.sheets(3)]

    # ---------------------------------------------------------- CBB
    def cbb_instances(self):
        """V4 复用块实例映射（INSTANCE 文档）。

        INSTANCE uuid 编码与 V3 相同：
        ``<sch>_$<母图页>~<实例cid>_$<模板页>``；
        INSTANCE_ATTR.id = 模板页内元件 cid，
        INSTANCE_ATTR.Designator = 母图位号。
        返回 ``{(母图页uuid, 实例cid): {"src": 模板页uuid,
        "members": {模板元件cid: 母图位号},
        "member_attrs": {模板元件cid: 覆盖属性dict}}}``。
        """
        if self._cbb_inst_idx is not None:
            return self._cbb_inst_idx
        idx = {}
        for u, d in self._docs.items():
            if d["docType"] != "INSTANCE":
                continue
            parts = u.split("_$")
            if len(parts) < 3 or "~" not in parts[1]:
                continue
            page, inst_cid = parts[1].split("~", 1)
            src = parts[2]
            if not src:
                continue
            members = {}
            member_attrs = {}
            for h, b in d["records"]:
                if h.get("type") != "INSTANCE_ATTR":
                    continue
                if isinstance(b, dict):
                    cid_m = h.get("id")
                    if cid_m:
                        member_attrs.setdefault(cid_m, {}).update(b)
                        if b.get("Designator"):
                            members[cid_m] = b["Designator"]
            idx[(page, inst_cid)] = {
                "src": src, "members": members, "member_attrs": member_attrs,
            }
        self._cbb_inst_idx = idx
        return idx

    def cbb_symbol_board_map(self):
        """CBB 黑盒符号（SYMBOL META docType=17）：title 即模板板名。"""
        if self._cbb_sym_map is None:
            m = {}
            for u, d in self._docs.items():
                if d["docType"] != "SYMBOL":
                    continue
                mt = d["meta"] or {}
                if mt.get("docType") == 17 and mt.get("title"):
                    m[u] = mt["title"]
                    m.setdefault(mt["title"], mt["title"])
            self._cbb_sym_map = m
        return self._cbb_sym_map

    # ---------------------------------------------------------- 记录转换
    def _origin(self, d):
        c = d.get("canvas") or {}
        return c.get("originX") or 0, c.get("originY") or 0

    def sheet_records(self, doc_key, doc_type=1):
        ck = (doc_key, doc_type)
        if ck in self._rec_cache:
            return self._rec_cache[ck]
        if doc_type == 3:
            self._load_pcb()
        d = self._docs.get(doc_key)
        if d is None:
            return None
        want = "SCH_PAGE" if doc_type == 1 else "PCB"
        if d["docType"] != want:
            self._rec_cache[ck] = None
            return None
        if doc_type == 3:
            out = []
            for h, b in d["records"]:
                if b is None:       # 删除墓碑
                    continue
                t = h.get("type")
                if t == "COMPONENT":
                    out.append(["COMPONENT", h.get("id"), 0,
                                b.get("layerId") or 0, b.get("x") or 0,
                                b.get("y") or 0, b.get("angle") or 0,
                                b.get("attrs") if isinstance(b.get("attrs"), dict) else {},
                                0])
                elif t == "ATTR":
                    k, v = b.get("key"), b.get("value")
                    if k and v is not None:
                        out.append(["ATTR", h.get("id") or "", "",
                                    b.get("parentId") or "", "", None, None,
                                    str(k), str(v)])
                elif t == "NET":
                    try:
                        nm = json.loads(h.get("id") or "null")[1]
                    except Exception:
                        nm = None
                    if nm:
                        out.append(["NET", nm])
                elif t == "PAD_NET":
                    try:
                        cid, pin, pad = (json.loads(h.get("id")) or [None] * 4)[1:4]
                    except Exception:
                        cid = pin = pad = None
                    out.append(["PAD_NET", cid, pin, b.get("padNet") or "", pad])
            self._rec_cache[ck] = out
            return out

        ox, oy = self._origin(d)
        comps, attrs, texts = [], [], []
        wires = {}       # wire id -> [[x1,y1,x2,y2],...]
        wire_order = []
        bus_entries = []
        for h, b in d["records"]:
            if b is None:           # 删除墓碑（PIN/COMPONENT/WIRE/...）
                continue
            t = h.get("type")
            if t == "COMPONENT":
                # 页面/符号/旋转换算由类参数标定（见类头部注释）。
                rot = b.get("rotation") or 0
                if self.ROT_NEGATE:
                    rot = -rot
                comps.append(["COMPONENT", h.get("id"), b.get("partId") or "",
                              (b.get("x") or 0) - ox,
                              ((b.get("y") or 0) - oy) * self.PAGE_Y_SIGN,
                              rot % 360,
                              1 if b.get("isMirror") else 0, {}, 0])
                for k, v in (b.get("attrs") or {}).items():
                    if v:
                        attrs.append(["ATTR", "", h.get("id"), k, str(v)])
            elif t == "WIRE":
                wid = h.get("id")
                wires.setdefault(wid, [])
                wire_order.append(wid)
            elif t == "BUS":
                # V4 总线与 V3 同语义：BUS.busEntry 是嵌在 body 里的入口表，
                # bus id 同时是总线图形 LINE 的 lineGroup；合成同 id 的 WIRE
                # 记录，parse_sheet 再用 ATTR NET（如 BUS[0:5]）命名。
                bid = h.get("id")
                wires.setdefault(bid, [])
                wire_order.append(bid)
                be = b.get("busEntry")
                if isinstance(be, dict):
                    for eid, e in be.items():
                        if not isinstance(e, dict):
                            continue
                        ex = e.get("pointX")
                        if ex is None:
                            ex = e.get("x")
                        ey = e.get("pointY")
                        if ey is None:
                            ey = e.get("y")
                        bus_entries.append([
                            "BUSENTRY", eid, bid, e.get("order") or 0,
                            (ex or 0) - ox,
                            ((ey or 0) - oy) * self.PAGE_Y_SIGN,
                            e.get("rotation") or 0])
            elif t == "LINE":
                gid = b.get("lineGroup")
                if gid in wires:
                    wires[gid].append([
                        (b.get("startX") or 0) - ox,
                        ((b.get("startY") or 0) - oy) * self.PAGE_Y_SIGN,
                        (b.get("endX") or 0) - ox,
                        ((b.get("endY") or 0) - oy) * self.PAGE_Y_SIGN])
            elif t == "ATTR":
                pid = b.get("parentId") or ""
                k = b.get("key")
                v = b.get("value")
                if k == "NO_CONNECT" and pid:
                    pid = pid.replace("-", "")
                if k and v is not None:
                    attrs.append(["ATTR", h.get("id") or "", pid, k, str(v)])
            elif t == "TEXT":
                texts.append(["TEXT", h.get("id"), (b.get("x") or 0) - ox,
                              ((b.get("y") or 0) - oy) * self.PAGE_Y_SIGN,
                              b.get("rotation") or 0,
                              b.get("value") or "", None, 0])
        out = list(comps) + list(attrs)
        for wid in wire_order:
            segs = wires.get(wid) or []
            if segs:
                out.append(["WIRE", wid, segs, None, 0])
        out.extend(texts)
        out.extend(bus_entries)
        self._rec_cache[ck] = out
        return out

    def sheet_text(self, doc_key, doc_type=1):
        recs = self.sheet_records(doc_key, doc_type)
        if recs is None:
            return None
        return "\n".join(json.dumps(r, ensure_ascii=False) for r in recs)

    # ---------------------------------------------------------- 符号/器件
    def _sym_by_title(self, title):
        if self._sym_title_idx is None:
            idx = {}
            for u, d in self._docs.items():
                if d["docType"] != "SYMBOL":
                    continue
                t = (d["meta"] or {}).get("title")
                if not t:
                    continue
                rank = self._rank(d)
                if t not in idx or rank >= idx[t][0]:
                    idx[t] = (rank, u)
            self._sym_title_idx = {t: u for t, (_r, u) in idx.items()}
        return self._sym_title_idx.get(title)

    def symbol_pins(self, symbol_uuid):
        if not symbol_uuid:
            return None
        if symbol_uuid in self._sym_cache:
            return self._sym_cache[symbol_uuid]
        result = {"pins": [], "bbox": None, "parts": [], "symbol_type": None}
        u = symbol_uuid if symbol_uuid in self._docs else self._sym_by_title(symbol_uuid)
        d = self._docs.get(u) if u else None
        if d is None or d["docType"] != "SYMBOL":
            self._sym_cache[symbol_uuid] = result
            return result
        mdt = (d["meta"] or {}).get("docType")
        if mdt in (17, 18, 19, 22):
            result["symbol_type"] = mdt
        elif mdt == 25:
            result["symbol_type"] = 19
        ox, oy = self._origin(d)
        pins, names, numbers, ptypes, parts = {}, {}, {}, {}, []
        bbox = None
        for h, b in d["records"]:
            if b is None:           # 删除墓碑
                continue
            t = h.get("type")
            if t == "PART":
                parts.append(h.get("id"))
                bb = b.get("BBOX")
                if bb and len(bb) == 4 and bbox is None:
                    bbox = [min(bb[0], bb[2]), min(bb[1], bb[3]),
                            max(bb[0], bb[2]), max(bb[1], bb[3])]
            elif t == "PIN":
                pins[h.get("id")] = {
                    "id": h.get("id"),
                    "x": (b.get("x") or 0) - ox,
                    "y": ((b.get("y") or 0) - oy) * self.SYM_Y_SIGN,
                    "rot": b.get("rotation") or 0,
                    "len": b.get("length"),
                    "part": b.get("partId"), "name": None,
                    "number": None, "pin_type": None}
            elif t == "ATTR":
                pid = b.get("parentId")
                k = b.get("key")
                if k == "Pin Name":
                    names[pid] = b.get("value")
                elif k == "Pin Number":
                    v = b.get("value")
                    numbers[pid] = str(v) if v is not None else None
                elif k == "Pin Type":
                    ptypes[pid] = b.get("value")
        for pid, p in pins.items():
            p["name"] = names.get(pid) or numbers.get(pid) or "1"
            p["number"] = numbers.get(pid)
            p["pin_type"] = ptypes.get(pid)
        result["pins"] = list(pins.values())
        result["parts"] = sorted(parts)
        result["bbox"] = bbox
        self._sym_cache[symbol_uuid] = result
        return result

    def device_map(self):
        if self._dmap_cache is not None:
            return self._dmap_cache
        out = {}
        for u, d in self._docs.items():
            if d["docType"] == "DEVICE":
                m = d["meta"] or {}
                a = m.get("attributes") or {}
                disp = ""
                for k in ("Manufacturer Part", "Manufacturer Part Number",
                          "MPN", "Part Number", "Supplier Part"):
                    if a.get(k):
                        disp = a[k]
                        break
                out[u] = (m.get("title") or "", disp,
                          a.get("Description") or m.get("description") or "")
            elif d["docType"] == "SYMBOL":
                out.setdefault(u, ((d["meta"] or {}).get("title") or "", "", ""))
        self._dmap_cache = out
        return out

    def device_attrs(self, device_uuid):
        d = self._docs.get(device_uuid)
        if d and d["docType"] == "DEVICE":
            return dict((d["meta"] or {}).get("attributes") or {})
        return {}

    def symbol_of_device(self, device_uuid):
        return self.device_attrs(device_uuid).get("Symbol") or None

    def datasheet_rows(self):
        rows = []
        for u, d in self._docs.items():
            if d["docType"] != "DEVICE":
                continue
            url = (d["meta"] or {}).get("attributes", {}).get("Datasheet")
            if url:
                dm = self.device_map().get(u, ("", "", ""))
                rows.append({"device": dm[1] or dm[0] or u, "url": url})
        return rows

    def doc_metas(self):
        import datetime as _dt
        self._load_pcb()
        prof = self.idx.get("profile") or {}
        sm = self.schem_map()
        board_title = {u: t for u, t, _ in
                       [(k, v.get("title") or k, None)
                        for k, v in (prof.get("boards") or {}).items()]}

        def fmt(ms):
            if not ms:
                return ""
            try:
                return _dt.datetime.fromtimestamp(
                    ms / 1000).strftime("%Y-%m-%d %H:%M")
            except (ValueError, OSError, OverflowError):
                return ""

        rows = []
        for u, d in self._docs.items():
            dt = d["docType"]
            if dt not in ("SCH_PAGE", "PCB"):
                continue
            head = d.get("head") or {}
            m = d["meta"] or {}
            meta_row = ((prof.get("sheets") or {}).get(u)
                        or (prof.get("pcbs") or {}).get(u) or {})
            up = meta_row.get("updateTime") or head.get("updateTime")
            sch = ""
            if dt == "SCH_PAGE":
                su = meta_row.get("schematic_uuid") or ""
                sd = sm.get(su, (su, su))
                sch = sd[0] or sd[1] or su
            else:
                sch = board_title.get(meta_row.get("board") or "", "")
            user = head.get("user") or ""
            if isinstance(user, dict):
                user = user.get("uuid") or ""
            rows.append({"uuid": u, "docType": dt,
                         "title": meta_row.get("title") or m.get("title") or u,
                         "schematic": sch, "created": fmt(up),
                         "updated": fmt(up),
                         "ticket": max([h.get("ticket") or 0
                                        for h, _b in d["records"]], default=0),
                         "user": user, "username": "", "user_uuid": user,
                         "note": f"段数{len(d['records'])}"})
        return rows

    def hierarchy(self):
        prof = self.idx.get("profile") or {}
        boards = prof.get("boards") or {}
        schs = prof.get("schematics") or {}
        sheets = prof.get("sheets") or {}
        pcbs = prof.get("pcbs") or {}
        pages_by_sch = {}
        for pu, p in sheets.items():
            pages_by_sch.setdefault(p.get("schematic_uuid") or "", []).append(
                {"uuid": pu, "title": p.get("title") or pu})
        out_boards = []
        used_sch = set()
        used_pcb = set()
        for bu, b in boards.items():
            sl = []
            for su, s in schs.items():
                if s.get("board") != bu:
                    continue
                used_sch.add(su)
                sl.append({"uuid": su, "title": s.get("name") or su,
                           "pages": sorted(pages_by_sch.get(su, []),
                                           key=lambda x: natkey(x["title"]))})
            pl = [{"uuid": pu, "title": p.get("title") or pu}
                  for pu, p in pcbs.items() if p.get("board") == bu]
            used_pcb.update(p["uuid"] for p in pl)
            out_boards.append({"uuid": bu, "title": b.get("title") or bu,
                               "schematics": sl, "pcbs": pl})
        free_sch = [{"uuid": su, "title": s.get("name") or su,
                     "pages": sorted(pages_by_sch.get(su, []),
                                     key=lambda x: natkey(x["title"]))}
                    for su, s in schs.items() if su not in used_sch]
        free_pcb = [{"uuid": pu, "title": p.get("title") or pu}
                    for pu, p in pcbs.items() if pu not in used_pcb]
        return {"project": self.project_name(),
                "project_title": self.project_title(),
                "boards": out_boards,
                "free": {"schematics": free_sch, "pages": [],
                         "pcbs": free_pcb}}

    def close(self):
        self._rec_cache.clear()
        self._sym_cache.clear()


def _sniff_zip_backend(path):
    """ZIP 容器内容特征 -> 后端类（Epro2DB/EproDB/None）。"""
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
    if any(n.endswith(".epru") for n in names) or "project2.json" in names:
        return Epro2DB
    if "project.json" in names:
        return EproDB
    return None


_DECRYPT_CACHE_VER = "v2"
_DECRYPT_CACHE_MAX = 16


def _is_valid_decrypt_cache(cache_path):
    """校验缓存 .epro2 存在且含 project2.json 与至少一个 .epru 成员。"""
    if not os.path.isfile(cache_path):
        return False
    try:
        with zipfile.ZipFile(cache_path, "r") as zf:
            names = set(zf.namelist())
            return "project2.json" in names and any(n.endswith(".epru") for n in names)
    except Exception:
        return False


def _decrypt_cache_path(path):
    """按 (abspath, mtime_ns, size, ver) 计算本地解密缓存路径。"""
    import hashlib
    import tempfile
    ap = os.path.abspath(path)
    st = os.stat(ap)
    sig = f"{_DECRYPT_CACHE_VER}|{ap}|{st.st_mtime_ns}|{st.st_size}"
    digest = hashlib.sha256(sig.encode("utf-8")).hexdigest()[:24]
    base = (os.environ.get("LCEDA_CACHE_DIR")
            or os.path.join(os.environ.get("LOCALAPPDATA")
                            or tempfile.gettempdir(),
                            "lceda_sch_reader", "decrypt_cache"))
    stem = Path(ap).stem
    return base, os.path.join(base, f"{stem}_{digest}.epro2")


def _prune_decrypt_cache(cache_dir, keep=_DECRYPT_CACHE_MAX):
    import time
    try:
        items = sorted(
            (os.path.join(cache_dir, f) for f in os.listdir(cache_dir)
             if f.endswith(".epro2")),
            key=lambda p: os.path.getmtime(p),
            reverse=True,
        )
        for old in items[keep:]:
            try:
                os.remove(old)
            except OSError:
                pass
        # 顺带清理崩溃残留的孤儿 .lock 文件（>300s）
        now = time.time()
        for f in os.listdir(cache_dir):
            if f.endswith(".lock"):
                lp = os.path.join(cache_dir, f)
                try:
                    if now - os.path.getmtime(lp) > 300.0:
                        os.remove(lp)
                except OSError:
                    pass
    except OSError:
        pass


def _decrypt_new_eprj2(path, use_cache=True):
    """新版加密 .eprj2 → 解密 → 打包 .epro2 → 返回路径。
    算法: AES-128-GCM(key=project_history_<branch>.key, iv=history_data.uuid)
          → gzip 解压 → V3 epru 明文。
    默认按 (abspath, mtime_ns, size) 命中本地缓存，并使用 ZIP_STORED
    避免对几十 MB 明文二次压缩/解压；并发首读通过跨进程锁文件串行化，
    防止重复解密与替换竞态；传 use_cache=False (--no-cache) 则退回进程
    退出自动清理的临时目录。
    详见 docs/新版eprj2格式逆向与破解.md。"""
    import tempfile
    import time
    cache_dir = cache_path = lock_path = None
    lock_acquired = False
    if use_cache:
        try:
            cache_dir, cache_path = _decrypt_cache_path(path)
            if _is_valid_decrypt_cache(cache_path):
                print(f"[lceda_reader] 命中解密缓存 → {cache_path}",
                      file=sys.stderr)
                return cache_path
            os.makedirs(cache_dir, exist_ok=True)
            lock_path = cache_path + ".lock"
            stale_sec = 60.0
            deadline = time.monotonic() + 75.0
            while time.monotonic() < deadline:
                try:
                    fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    try:
                        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
                    finally:
                        os.close(fd)
                    lock_acquired = True
                    break
                except FileExistsError:
                    if _is_valid_decrypt_cache(cache_path):
                        print(f"[lceda_reader] 等待后命中解密缓存 → {cache_path}",
                              file=sys.stderr)
                        return cache_path
                    try:
                        if time.time() - os.path.getmtime(lock_path) > stale_sec:
                            # 先重命名再删，降低并发回收 stale 锁的 TOCTOU 风险
                            reap = f"{lock_path}.reap.{os.getpid()}"
                            try:
                                os.replace(lock_path, reap)
                                os.unlink(reap)
                            except OSError:
                                pass
                            continue
                    except OSError:
                        pass
                    time.sleep(0.15)
            # 拿锁后二次校验：可能刚被前一个进程写完
            if _is_valid_decrypt_cache(cache_path):
                if lock_acquired and lock_path:
                    try:
                        os.unlink(lock_path)
                    except OSError:
                        pass
                    lock_acquired = False
                print(f"[lceda_reader] 命中解密缓存 → {cache_path}",
                      file=sys.stderr)
                return cache_path
            # 等锁超时仍未拿到锁且缓存仍无效：放弃写共享缓存，回退到进程独享临时目录
            if not lock_acquired:
                cache_dir = cache_path = None
        except OSError:
            cache_dir = cache_path = None

    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)

        # Step 1: 找分支历史表获取密钥
        branch_tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name LIKE 'project_history_%'")]
        key_map = {}
        for tbl in branch_tables:
            for row in conn.execute(f"SELECT uuid, key FROM [{tbl}]"):
                if row[1]:
                    key_map[row[0]] = row[1]

        if not key_map:
            conn.close()
            raise UnsupportedFormatError(
                f"{path}: 新版格式但未找到解密密钥（无 project_history_* 表）")

        # Step 2: 解密全部 blob
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        all_text = []
        n_empty = n_nokey = 0
        for buuid_full, bdata in conn.execute(
                "SELECT uuid, dataStr FROM history_data ORDER BY id"):
            if not bdata:
                n_empty += 1
                continue
            buuid = buuid_full.split("-")[0]
            key_hex = key_map.get(buuid)
            if not key_hex:
                n_nokey += 1
                continue

            blob = base64.b64decode(bdata)
            iv = bytes.fromhex(buuid[:32])
            key = bytes.fromhex(key_hex)

            aesgcm = AESGCM(key)
            compressed = aesgcm.decrypt(iv, blob, None)
            plaintext = gzip.decompress(compressed).decode("utf-8")
            all_text.append(plaintext)

        if n_empty or n_nokey:
            print(f"[lceda_reader] 警告: 解密跳过空 blob {n_empty} 个、无密钥 "
                  f"{n_nokey} 个，对应增量段丢失", file=sys.stderr)

        # 工程名与活动分支（projects.name 优先，不误把首块 CBB 板名当工程名）
        proj_name = None
        branch_uuid = None
        try:
            pcols = {r[1] for r in conn.execute("PRAGMA table_info(projects)")}
            sel = [c for c in ("name", "branch_uuid") if c in pcols]
            if sel:
                prow = conn.execute(
                    f"SELECT {', '.join(sel)} FROM projects LIMIT 1"
                ).fetchone()
                if prow:
                    pm = dict(zip(sel, prow))
                    proj_name = pm.get("name") or None
                    branch_uuid = pm.get("branch_uuid") or None
        except Exception:
            pass

        # structure 树（按活动 branch_uuid + 最新 ticket/id 选取）
        st_row = None
        try:
            if branch_uuid:
                st_row = conn.execute(
                    "SELECT structure FROM project_structures "
                    "WHERE branch_uuid=? ORDER BY ticket DESC, id DESC LIMIT 1",
                    (branch_uuid,),
                ).fetchone()
            if not st_row:
                st_row = conn.execute(
                    "SELECT structure FROM project_structures "
                    "ORDER BY ticket DESC, id DESC LIMIT 1"
                ).fetchone()
        except Exception:
            pass
        conn.close()

        if not all_text:
            raise UnsupportedFormatError(f"{path}: history_data 无可解密内容")

        merged = "\n".join(all_text)

        # Step 3: 打包为 .epro2（ZIP_STORED 省去二次 zlib 压缩/解压开销）
        stem = Path(path).stem
        pj2 = {"title": proj_name or stem}

        if use_cache and cache_dir and cache_path:
            tmp_out = f"{cache_path}.{os.getpid()}.tmp"
            try:
                os.makedirs(cache_dir, exist_ok=True)
                with zipfile.ZipFile(tmp_out, "w", zipfile.ZIP_STORED) as zf:
                    zf.writestr("project2.json", json.dumps(pj2, ensure_ascii=False))
                    zf.writestr(stem + ".epru", merged)
                replaced = False
                for delay in (0.0, 0.05, 0.15):
                    if delay:
                        time.sleep(delay)
                    try:
                        os.replace(tmp_out, cache_path)
                        replaced = True
                        break
                    except OSError:
                        if _is_valid_decrypt_cache(cache_path):
                            replaced = True
                            break
                if replaced:
                    try:
                        if os.path.exists(tmp_out):
                            os.unlink(tmp_out)
                    except OSError:
                        pass
                    _prune_decrypt_cache(cache_dir)
                    return cache_path
            except OSError:
                pass
            finally:
                try:
                    if os.path.exists(tmp_out):
                        os.unlink(tmp_out)
                except OSError:
                    pass

        tmpdir = tempfile.mkdtemp(prefix="lceda_decrypt_")
        atexit.register(shutil.rmtree, tmpdir, ignore_errors=True)
        outpath = os.path.join(tmpdir, stem + "_decrypted.epro2")
        with zipfile.ZipFile(outpath, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr("project2.json", json.dumps(pj2, ensure_ascii=False))
            zf.writestr(stem + ".epru", merged)
        return outpath
    finally:
        if lock_acquired and lock_path:
            try:
                os.unlink(lock_path)
            except OSError:
                pass


def _sniff_sqlite_backend(path):
    """SQLite 内容特征 -> 后端类（LcedaDB/Epro2DB via 解密/None）。
    新版加密格式自动解密并返回 Epro2DB。"""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "documents" not in tables:
            return None
        n_docs = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        if n_docs:
            return LcedaDB
        if "project_structures" in tables and "history_data" in tables:
            # 新版加密格式：解密后用 Epro2DB 读取
            return "DECRYPT_NEW"
        return None
    finally:
        conn.close()


def _is_eprj3_project(path):
    """内容校验：.eprj3 索引 + 实际文件夹结构（或缺省时有效 profile）。

    仅凭扩展名/一个空 JSON 不宣称支持（回归 test_unknown_json_... 契约）。
    """
    p = Path(path)
    root = p if p.is_dir() else p.parent
    idx = None
    if p.is_file() and p.suffix.lower() == ".eprj3":
        idx = p
    else:
        hits = sorted(root.glob("*.eprj3"))
        idx = hits[0] if hits else None
    if idx is None or not idx.is_file():
        return False
    try:
        obj = json.loads(idx.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(obj, dict):
        return False
    if not (obj.get("format") == "folder" or "profile" in obj
            or "boards" in obj):
        return False
    prof = obj.get("profile") or {}
    has_meta = bool(prof.get("sheets") or prof.get("boards")
                    or prof.get("pcbs") or prof.get("schematics"))
    has_files = bool(list(root.glob("sch/*/*.esch2"))
                     or list(root.glob("pcb/*.epcb2")))
    return has_meta or has_files


def detect_backend(path):
    """格式路由：**内容特征优先**（ZIP magic / SQLite magic + 表结构），
    扩展名仅参考。支持 `.eprj2`(V2.2 SQLite/加密) / `.epro`(V2 ZIP) /
    `.epro2`(V3 ZIP 增量) / `.eprj3`(V4 文件夹，目录或索引文件)。
    返回后端类或字符串 "DECRYPT_NEW"（新版加密 .eprj2 需先解密）。
    无法识别/不支持时抛 UnsupportedFormatError。"""
    p = Path(path)
    if p.is_dir() or p.suffix.lower() == ".eprj3":
        if _is_eprj3_project(p):
            return Eprj3DB
        raise UnsupportedFormatError(
            f"{p}: 不是有效的 .eprj3 文件夹工程"
            f"（需要 *.eprj3 索引与 sch/*.esch2 或 pcb/*.epcb2）")
    if not p.is_file():
        raise UnsupportedFormatError(f"{p}: 文件不存在")
    with open(p, "rb") as f:
        magic = f.read(16)
    if magic[:4] == b"PK\x03\x04":
        cls = _sniff_zip_backend(p)
        if cls:
            return cls
        raise UnsupportedFormatError(
            f"{p}: ZIP 容器但不含立创EDA 工程特征"
            f"（需要 project.json 或 *.epru）")
    if magic == b"SQLite format 3\x00":
        cls = _sniff_sqlite_backend(p)
        if cls:
            return cls
        raise UnsupportedFormatError(
            f"{p}: SQLite 数据库但不含立创EDA 工程特征（documents 表）")
    raise UnsupportedFormatError(
        f"{p}: 无法识别内容特征（magic={magic[:4].hex()}）。支持格式："
        f".eprj2(V2.2 SQLite) / .epro(V2 ZIP) / .epro2(V3 ZIP)")


# ---------------------------------------------------------------- 解析层

def _canon_segs(segs):
    """走线段规范化（**后端 sheet_records 内调用**，B-P2）：把两种格式的
    表示统一为**嵌套段** ``[[x1,y1,x2,y2], ...]``：

      - V2 嵌套段 ``[[x1,y1,x2,y2], [x2,y2,x3,y3], ...]``：每元素 4 数，原样；
      - .epro 平铺点链 ``[[x1,y1,x2,y2,x3,y3,...], ...]``：相邻点成段
        （也兼容"顶层直接是一条链"的形态）。

    不合格元素（非列表 / 长度<4 / 奇数 / 非数值）跳过并 stderr 一次性告警。"""
    out = []
    if not isinstance(segs, list):
        _warn_seg_shape("segs 非列表")
        return out
    if segs and all(isinstance(v, (int, float)) for v in segs):
        segs = [segs]                     # 顶层直接是一条点链
    bad = 0
    for s in segs:
        if not isinstance(s, list) or len(s) < 4 or len(s) % 2 or \
                not all(isinstance(v, (int, float)) for v in s):
            bad += 1
            continue
        for i in range(0, len(s) - 2, 2):
            out.append([s[i], s[i + 1], s[i + 2], s[i + 3]])
    if bad:
        _warn_seg_shape(f"{bad} 条线段元素不合格")
    return out


def _warn_seg_shape(detail):
    if "seg-shape" not in _WARN_ONCE:
        _WARN_ONCE.add("seg-shape")
        print(f"[lceda_reader] 警告: 走线线段形状异常（{detail}），已跳过",
              file=sys.stderr)


def _norm_segs(segs):
    """消费点解包：**嵌套段** -> ``[(x1,y1,x2,y2), ...]``。

    契约（B-P2）：后端 `sheet_records` 已统一输出嵌套段；此处只解包，
    遇到非 4 数元素计数并告警（**不再做跨格式兼容**——那是后端职责）。
    """
    out = []
    bad = 0
    for s in (segs or []):
        if isinstance(s, list) and len(s) == 4 and \
                all(isinstance(v, (int, float)) for v in s):
            out.append((s[0], s[1], s[2], s[3]))
        else:
            bad += 1
    if bad:
        _warn_seg_shape(f"{bad} 条线段非规范形状（后端未归一）")
    return out


def _is_dnp(c):
    """器件未贴装判定（实例属性）：Add into BOM=no 或 Convert to PCB=no。
    两种标志都表示物理不存在（不上件 / PCB 无封装），手焊等后续流程不在
    本工具判定范围。典型场景：0Ω 跳线标不上BOM 表示 DNP——两脚物理不通。"""
    a = c.get("attrs") or {}
    for k, v in a.items():
        kl = str(k).strip().lower()
        vl = str(v).strip().lower()
        if vl != "no":
            continue
        if kl in ("add into bom", "convert to pcb"):
            return True
    return False


_NC_BOUNDARY = r"[\s_\-/()\[\]（）【】.,;+]"
_NC_VARIANT_RE = re.compile(
    rf"(?:^|{_NC_BOUNDARY})(?:NC|DNP)(?:$|{_NC_BOUNDARY})",
    re.I,
)
_DNP_ONLY_RE = re.compile(
    rf"(?:^|{_NC_BOUNDARY})DNP(?:$|{_NC_BOUNDARY})",
    re.I,
)
_NC_SWITCH_EXCLUSION_RE = re.compile(
    rf"(?:(?:^|{_NC_BOUNDARY})(?:SPST|SPDT|DPST|DPDT|NO|COM)(?:$|{_NC_BOUNDARY})"
    r"|\bNC\s*(?:CONTACT|SW|SWITCH|RELAY)\b)",
    re.I,
)


def _is_nc_marked(value):
    """器件值标 NC/DNP 变体（如 ``0Ω_NC``、``NC_0R``、``10k(NC)``、``10k（NC）``、
    ``10k.NC``、``10k_DNP``、``0R/DNP``、``DNP``）→ 视为不上件。兜底：正常工程用实例
    属性 Add into BOM=no 表达不上件；若只改了 Value 而漏设 DNP 标志，这里
    识别并在 parse_sheet / bom 告警，避免 0Ω 跳线被误当物理直连合并两侧网络。
    token 需分隔符界定，避免误伤 ``NCU1``/``RNC``/``DNPU`` 等型号串，并排除
    开关/继电器常闭触点标注（如 ``SPST-NC``、``NO/NC``、``NC contact``）。"""
    s = str(value or "")
    if not _NC_VARIANT_RE.search(s):
        return False
    if not _DNP_ONLY_RE.search(s) and _NC_SWITCH_EXCLUSION_RE.search(s):
        return False
    return True


def _is_unpopulated(c):
    """未贴装：DNP 标志（Add into BOM/Convert to PCB=no）或 NC 变体值。
    未贴装器件不参与 0Ω/SHORT 桥接（两侧网络保持独立）。"""
    return bool(c.get("dnp") or c.get("nc_marked"))


_BUS_SEG_RE = re.compile(r"([A-Za-z_]\w*)\[(\d+):(\d+)\]")


def expand_bus_net(bus_name, order):
    """按 BUSENTRY.order 展开总线组名为具体网络名。

    规范语义（TODO.md 预期 + 实测单段 D[0:7] order k → D_k）：
    多段名 `A[2:3]B[7:6]` 的 order 0/1/2/3 → A2B7/A2B6/A3B7/A3B6——
    即最后一段变化最快，各段取值按书写顺序（含降序）。无法展开返回 None。
    """
    if not bus_name:
        return None
    matches = list(_BUS_SEG_RE.finditer(bus_name))
    if not matches:
        return None
    sizes, values = [], []
    for m_seg in matches:
        lo, hi = int(m_seg.group(2)), int(m_seg.group(3))
        vals = list(range(lo, hi + 1)) if lo <= hi \
            else list(range(lo, hi - 1, -1))
        values.append(vals)
        sizes.append(len(vals))
    total = 1
    for s in sizes:
        total *= s
    if not (0 <= order < total):
        return None
    idxs = []
    n = order
    for s in reversed(sizes):
        idxs.append(n % s)
        n //= s
    idxs.reverse()
    result = []
    last = 0
    for m_seg, vals, ix in zip(matches, values, idxs):
        # 覆盖整个 "[m:n]" 段（含前置 '['），保留前缀名
        result.append(bus_name[last:m_seg.start(2) - 1])
        result.append(str(vals[ix]))
        last = m_seg.end()
    result.append(bus_name[last:])
    return "".join(result)


def parse_sheet(db, doc_key):
    """把一张原理图页解析为结构化 dict。doc_key 为 document uuid（或兼容的
    复合标题），sheet_records 内部会优先按 uuid 精确查。"""
    recs = db.sheet_records(doc_key)
    if recs is None:
        return None
    sheet = {"title": doc_key, "components": [], "nets": [], "attrs": {},
             "no_connect": set(), "texts": []}
    comps = {}      # cid -> component dict
    net_of = {}     # wire/comp id -> net name
    wires = []      # (net, segs)
    bus_entries = []
    for a in recs:
        if not isinstance(a, list) or len(a) < 2:
            continue
        kind = a[0]
        if kind == "COMPONENT":
            cid = a[1]
            comps[cid] = {"cid": cid,
                          "title": a[2] if len(a) > 2 else "",
                          "x": a[3] if len(a) > 3 else 0,
                          "y": a[4] if len(a) > 4 else 0,
                          "rot": a[5] if len(a) > 5 else 0,
                          "mirror": a[6] if len(a) > 6 else 0,
                          "attrs": {}}
        elif kind == "ATTR" and len(a) >= 5:
            cid, name, val = a[2], a[3], a[4]
            if name == "NO_CONNECT" and str(val).strip().lower() in ("yes", "1", "true"):
                # parentId 为 compId+pinId 复合编号（如 e130e198 = 实例 e130 + PIN e198）
                sheet["no_connect"].add(cid)
            if cid in comps:
                comps[cid]["attrs"][name] = val
            if name in ("NET", "Global Net Name"):
                net_of[cid] = val
        elif kind == "WIRE" and len(a) >= 3:
            wires.append((a[1], a[2]))
        elif kind == "BUSENTRY" and len(a) >= 7:
            # ["BUSENTRY", eid, bus_wire_id, order, x, y, rot]——
            # 分支导线与总线组的成员标记（见 expand_bus_net）
            bus_entries.append({"eid": a[1], "bus": a[2], "order": a[3],
                                "pt": (a[4], a[5]), "rot": a[6]})
        elif kind == "TEXT" and len(a) >= 6:
            # ["TEXT", id, x, y, rot, "文本", style, flags]——设计注释
            txt = str(a[5]).strip()
            if txt:
                sheet["texts"].append({"id": a[1], "x": a[2], "y": a[3],
                                       "rot": a[4], "text": txt})
    for c in comps.values():
        a = c["attrs"]
        if a.get("Designator") is not None:
            c["designator"] = a["Designator"]
        else:
            c["designator"] = None
        c["symbol_uuid"] = a.get("Symbol")
        c["device_uuid"] = a.get("Device")
        c["net"] = net_of.get(c["cid"]) or a.get("Name")
        # .epro 的 COMPONENT a[2] 是符号 uuid 引用（EproDB 已归一化为空），
        # 实例名在 Name 属性里——title 为空时以 Name 兜底
        if not c["title"]:
            c["title"] = str(a.get("Name") or "")
        c["dnp"] = _is_dnp(c)
        # NC 变体值兜底：Value 含 NC 标记（如 0Ω_NC）视为不上件，
        # 防止漏设 Add into BOM=no 时 0Ω 被误当物理直连合并网络。
        c["nc_marked"] = _is_nc_marked(
            a.get("Value") if a.get("Value") is not None else c.get("title"))
        if c["nc_marked"] and not c["dnp"]:
            wk = ("nc_marked", c.get("designator") or c["cid"])
            if wk not in _WARN_ONCE:
                _WARN_ONCE.add(wk)
                val = (a.get("Value") if a.get("Value") is not None
                       else c.get("title")) or ""
                print(f"[lceda_reader] 警告: 器件 {c.get('designator') or c['cid']}"
                      f"（{c.get('title') or ''}）值 {val!r} 含 NC 标记但未设"
                      f" Add into BOM/Convert to PCB=no，已按不上件处理"
                      f"（若是 0Ω/短接符则不参与桥接）——请与设计者确认",
                      file=sys.stderr)
        # 保留有 Symbol/Device 的实例（含 short 短接符/netport 等无 title 的）
        if c["title"] or c["designator"] or c["symbol_uuid"] or c["device_uuid"]:
            sheet["components"].append(c)
    # 总线组（BUS/BUSENTRY，2026-09-03 实测格式见 docs/CDP运行时操作探测）：
    # 入口点命中分支导线端点时——分支无网络名则按 order 展开组名命名；
    # 有名分支只记录组归属，不改名（总线是编组不是电气连接，D0/D1 不互连）
    if bus_entries:
        sheet["buses"] = {}
        wire_pts = {}
        for wid, segs in wires:
            pts = set()
            for x1, y1, x2, y2 in _norm_segs(segs):
                # 归一化（round 1 位）与入口点比对口径一致，避免浮点尾差
                # 导致入口命中不到导线端点（原实现入口 round、线端不 round）
                pts.add((round(x1, 1), round(y1, 1)))
                pts.add((round(x2, 1), round(y2, 1)))
            wire_pts[wid] = pts
        for e in bus_entries:
            bus_id = e["bus"]
            bnet = net_of.get(bus_id)
            if not bnet:
                continue
            info = sheet["buses"].setdefault(
                bus_id, {"net": bnet, "entries": []})
            info["entries"].append({"order": e["order"], "eid": e["eid"],
                                    "point": e["pt"]})
            ept = (round(e["pt"][0], 1), round(e["pt"][1], 1))
            for wid, segs in wires:
                if net_of.get(wid):
                    continue
                pts = wire_pts.get(wid)
                if pts and ept in pts:
                    expanded = expand_bus_net(bnet, e["order"])
                    if expanded:
                        net_of[wid] = expanded
        for info in sheet["buses"].values():
            info["entries"].sort(key=lambda x: x["order"])
    # stub 网络：NET 挂在 WIRE 上；无名 wire 保留为 net=None stub
    for wid, segs in wires:
        net = net_of.get(wid) or None
        pts = set()
        for x1, y1, x2, y2 in _norm_segs(segs):
            pts.add((x1, y1))
            pts.add((x2, y2))
        sheet["nets"].append({"net": net, "points": sorted(pts)})
    # 页标题块：以含 "@" 属性（@Board Name 等）的组件判定；兜底 cid=="e1"
    # （立创EDA 标题块通常是页内首个组件 e1，但不依赖该约定）
    tb = None
    for c in comps.values():
        if any(str(k).startswith("@") for k in c["attrs"]):
            tb = c
            break
    if tb is None and "e1" in comps:
        tb = comps["e1"]
    sheet["attrs"] = tb["attrs"] if tb else {}
    return sheet



def symbol_of(db, c):
    """取元件符号 uuid：优先 Symbol 属性，其次 Device->attributes 桥接。"""
    if c.get("symbol_uuid"):
        return c["symbol_uuid"]
    if c.get("device_uuid"):
        return db.symbol_of_device(c["device_uuid"])
    return None



def parse_value(description):
    """把器件描述解析为结构化字段。
    格式1: "10KΩ (1002) ±1%" / "12pF (120) ±5% 50V"
    格式2: "容值:12pF;精度:±5%;额定电压:50V;材质(温度系数):C0G;"
    """
    if not description:
        return {}
    r = {}
    if ";" in description and ":" in description:
        for kv in description.split(";"):
            kv = kv.strip()
            if ":" in kv:
                k, v = kv.split(":", 1)
                r[k.strip()] = v.strip()
    else:
        m = re.search(r"([\d.]+(?:[kKMGmΩuµnpfF]?)Ω?)", description)
        if m:
            r["value"] = m.group(1)
        m = re.search(r"\((\w+)\)", description)
        if m:
            r["code"] = m.group(1)
        m = re.search(r"±([\d.]+)%", description)
        if m:
            r["tolerance"] = f"±{m.group(1)}%"
        m = re.search(r"(\d+(?:\.\d+)?)(V|uF|nF|pF|mF)", description)
        if m:
            r[m.group(2).upper()] = f"{m.group(1)}{m.group(2)}"
    return r


# ---------------------------------------------------------------- 输出层

_GENERIC_PART_RE = re.compile(r"^(?:pid[0-9a-f]{8,}|[0-9a-f]{16})$", re.I)


def _display_title(c, dev):
    """元件可读名：官方生成器用固定/哈希 16hex partId 占位，
    真实名字在 COMPONENT.attrs.DeviceName 或 DEVICE META.title；
    真实客户端的 partId（如 ``CL05B104KB54PNC.1``）保持原样。"""
    title = c.get("title") or ""
    if not title or not _GENERIC_PART_RE.match(title):
        return title
    raw = (c.get("attrs") or {}).get("DeviceName")
    if raw:
        try:
            obj = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            obj = None
        if isinstance(obj, dict) and obj.get("name"):
            return str(obj["name"])
    d = dev.get(c.get("device_uuid") or c.get("symbol_uuid") or "",
                ("", "", ""))
    if d and d[0]:
        return str(d[0])
    return title


def _fmt_comp(c, dev, with_value=True):
    # 器件信息优先按 Device uuid 查（devices 表是型号/描述真源）；
    # Symbol uuid 仅作无 Device 属性实例的兜底——同一符号可被多个器件复用，
    # 按 Symbol 查会错并不同器件（实测本工程 5 个符号对应多个器件）。
    d = dev.get(c.get("device_uuid") or c.get("symbol_uuid") or "",
                ("", "", ""))
    row = {
        "designator": c.get("designator"),
        "title": _display_title(c, dev),
        "symbol_uuid": c.get("symbol_uuid"),
        "device_uuid": c.get("device_uuid"),
    }
    if with_value:
        row.update({
            "device": d[1],
            "description": d[2],
            "value": parse_value(d[2]),
        })
    return row


# ---------------------------------------------------------------- 命令

def cmd_list(db, args):
    sn = db.schem_map()
    if args.json:
        return outj([{"uuid": u, "name": n, "display": d}
                     for u, n, d in db.schematics()])
    ep = getattr(args, "eprj_paths", None)
    out(f"== SCHEMATICS（板） [工程: {ep[0] if ep else ''}] ==")
    for uuid, name, disp in db.schematics():
        out(f"  {disp:12s} ({name})")
    out("\n== SHEETS（页） ==")
    for uuid, title, sch, dt in db.sheets():
        if dt != 1:
            continue
        d, n = sn.get(sch, ("?", "?"))
        out(f"  [sch={d:12s}] {title}")
    out("\n== 非原理图文档 ==")
    for uuid, title in db.pcb_docs():
        out(f"  [docType=3] {title}")


def cmd_boards(db, args):
    """列板清单（含页数 / 创建 / 最后编辑 / 最后编辑人）。

    ⚠ 读原理图前**必须先看这个**：一个 .epro/.epro2 里可能有多块板
    （含历史副本），每块板是独立的物理 PCB、网络名空间互不连通。
    选错板得出的结论看起来正常但分析的是另一块板。
    """
    sn = db.schem_map()
    ep = getattr(args, "eprj_paths", None)
    ep_s = os.path.basename(ep[0]) if ep else ""
    inv = board_inventory(db)
    inv_by_key = {}
    for r in inv:
        for k in (r.get("uuid"), r.get("display"), r.get("name")):
            if k:
                inv_by_key.setdefault(k, r)

    # ---- 板汇总（新）----
    if not args.json:
        out(f"== 板清单 [工程: {ep_s}] —— 共 {len(inv)} 个板 ==")
        out(f"{'#':>3}  {'板名':<44} {'页数':>4}  {'最后编辑':<16} {'编辑人':<12} 创建")
        for i, r in enumerate(inv, 1):
            disp = r["display"] or r["name"] or r["uuid"]
            out(f"{i:>3}  {disp:<44} {r['pages']:>4}  "
                f"{(r['updated'] or '-'):<16} {(r['last_user'] or '-'):<12} "
                f"{r['created'] or '-'}")
        if len(inv) > 1:
            out("")
            out(f"⚠ 本工程有 {len(inv)} 个板：后续所有取页命令都必须带 "
                f"--schematic <板名>，否则重名页会直接报错。")
            out("   命名含 _1 / _bak / _备份 / 版本号递增的通常是历史副本，"
                "请与设计者确认当前主版。")
        out("")

    # ---- 逐页明细（保留原输出，追加板/时间）----
    rows = []
    for uuid, title, sch, dt in db.sheets():
        if dt != 1:
            continue
        sheet = parse_sheet(db, uuid)
        if sheet is None:
            continue
        info = {}
        for k in ("@Board Name", "@Schematic Name", "@Page Name", "Version",
                  "Description", "@Page No"):
            if k in sheet["attrs"] and sheet["attrs"][k]:
                info[k] = sheet["attrs"][k]
        d, n = sn.get(sch, (sch or "?", sch or "?"))
        br = inv_by_key.get(sch) or inv_by_key.get(d) or {}
        rows.append({"sheet": title, "schematic": d,
                     "board_updated": br.get("updated") or "",
                     "board_pages": br.get("pages") or 0,
                     "attrs": info})
        if not args.json:
            out(f"[{ep_s:20s}] [{d:12s}] {title:16s} {json.dumps(info, ensure_ascii=False)}")
    if args.json:
        outj(rows)


def cmd_components(db, args):
    sn = db.schem_map()
    dev = db.device_map()
    board_arg = getattr(args, "board", None)
    parsed = []
    sheet_meta = []
    for uuid, st, sch, dt in db.sheets():
        if dt != 1:
            continue
        sheet = parse_sheet(db, uuid)
        if sheet is None:
            continue
        _bk = _board_of(db, sch)
        bkey = f"?page:{uuid}" if (not sch or sch == "?" or _bk == "?") else _bk
        parsed.append((uuid, st, sch, bkey, sheet))
        sheet_meta.append((sch, bkey, sheet["attrs"].get("@Board Name", "")))
    matched_bkeys = None
    if board_arg:
        matched_bkeys, avail = _trace_match_board_bkeys(db, board_arg, sheet_meta)
        if not matched_bkeys:
            out(f"--board 未找到板 {board_arg!r}（本工程可用板: {', '.join(avail)}）")
            sys.exit(2)
    rows = []
    for uuid, st, sch, bkey, sheet in parsed:
        if matched_bkeys is not None and bkey not in matched_bkeys:
            continue
        if args.sheet and st != args.sheet and not st.endswith("::" + args.sheet):
            continue
        d, n = sn.get(sch, ("?", "?"))
        if not args.json:
            out(f"## {st} (sch={d})")
        for c in sorted(sheet["components"], key=lambda c: natkey(c.get("designator") or "")):
            if not c.get("designator"):
                continue
            fr = _fmt_comp(c, dev)
            # 多单元器件（如 U44 拆分为电源/逻辑两单元）：保留原 designator，
            # 额外输出 part 字段区分单元，避免破坏与 bom/pcbsch/pinmap 的映射。
            part = None
            sym_u = symbol_of(db, c)
            sp = db.symbol_pins(sym_u) if sym_u else None
            if sp and len(sp.get("parts") or []) > 1:
                part = _match_part(c.get("title") or "", sp["parts"])
            if args.json:
                item = {"sheet": st, "schematic": d, **fr}
                if part is not None:
                    item["part"] = part
                rows.append(item)
            else:
                sym = fr["device_uuid"] or fr["symbol_uuid"] or ""
                drec = dev.get(sym, ("", "", ""))
                ptag = f"\t{part}" if part is not None else ""
                out(f"{fr['designator']}\t{fr['title']}\t{drec[0]}\t{drec[1]}\t{drec[2]}{ptag}")
    if args.json:
        outj(rows)


# 0Ω 跳线判定（title 与 desc 双源，精确 token 匹配）：
# - "0R"/"0Ω"/"0ohm"：0 前不能是数字/小数点（排除 10R/50R0/10Ω），R 后不能是
#   字母数字（排除 "0710RL" 的 0R 后随 L、"50R0" 的 0R 后随 0）
# - "0000"：独立 token（阻值码/封装码，如 "0Ω (0000)"），排除 MPN 内嵌
#   （如 0603WAF0000T5E 的 0000 由 desc 阻值:0Ω 判定）
ZERO_VALUE_RE = re.compile(r"(?:^|[^0-9.])0(?:\.0)?(?:Ω|ohm|R(?![A-Za-z0-9]))",
                           re.I)
ZERO_CODE_RE = re.compile(r"(?:^|[^0-9A-Za-z])0000(?![0-9A-Za-z])", re.I)


def _is_zero_ohm(title, desc="", value=None):
    """0Ω 跳线判定。优先级：Value 属性（规范字段，实测 14/14 与
    description 正则一致且更稳）> title/description 文本正则（兜底，
    老工程/导出库缺 Value attr 时仍可用）。"""
    if value is not None and str(value).strip():
        v = str(value).strip()
        if re.fullmatch(r"0([.0]*)\s*(Ω|欧|R|ohm)?", v, re.I) or v == "0":
            return True
        if ZERO_VALUE_RE.search(v) or ZERO_CODE_RE.search(v):
            return True
        # Value 明确非 0（如 10kΩ）→ 不再看 title/desc，防误判
        if re.search(r"[1-9]", v):
            return False
    t = str(title or "")
    d = str(desc or "")
    return bool(ZERO_CODE_RE.search(t) or ZERO_VALUE_RE.search(t) or
                ZERO_VALUE_RE.search(d) or ZERO_CODE_RE.search(d))


def resolve_nets_by_domain(db, sheet, comp_pins, wires, pt_wires, endp,
                           _cbb_depth=0, domain_out=None):
    """基于走线连通域的网络名解析。

    ``domain_out``（可选）：传入 dict 时填充 ``{(designator, pin_key): 域标识}``
    ——**未命名网络也有域标识**（值为域根点，形如 ``"(x, y)"``），供需要
    "物理同一网络"而非"网络名"的消费点（如 netgraph 的受引导遍历）使用。
    纯加性出参，不影响返回值与既有调用。

    规则（修订版）：
      1) 同 WIRE 记录端点相接 = 同一连通域（物理网络）
      2) 0Ω 跳线 / SHORT 短接符 = 两脚连通域合并（脚本可识别的物理直连）
      3) 其他两脚无源器件（电阻/磁珠/LED...）**不自动合并**：每个引脚保留
         自己所在域的名字，器件本身保留为中间 hop，交给人/LLM 判断
      4) 芯片多引脚不参与"另一脚取网络"
    返回 ``{(designator, pin_key): net}``；重名引脚使用 ``name#number``。
    注意：comp_pins 键为 (des, cid) 时先按 des 合并（连通域只看坐标）。"""
    if comp_pins and not isinstance(next(iter(comp_pins)), str):
        merged = {}
        for (des, cid), plist in comp_pins.items():
            merged.setdefault(des, []).extend(plist)
        comp_pins = merged

    def pin_key(p):
        return p.get("key") or p.get("pin")
    # 并查集
    parent = {}
    # 立创EDA 格式保证引脚端点与 WIRE 端点精确重合（0.01 inch 网格）；
    # 坐标统一归一化消除浮点尾差（如 455.00000000000006），容差 2 作最后防御。
    def norm_pt(p):
        return (round(p[0], 1), round(p[1], 1))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    # 1) WIRE 记录内部端点相接 => 连通域（归一化后 union，避免尾差断链）
    wire_pts = {}   # wire_id -> set(points)
    for wid, segs in wires:
        pts = set()
        for x1, y1, x2, y2 in _norm_segs(segs):
            p1 = norm_pt((x1, y1))
            p2 = norm_pt((x2, y2))
            pts.add(p1)
            pts.add(p2)
        if not pts:
            continue
        wire_pts[wid] = pts
        for p in pts:
            parent.setdefault(p, p)
        first = next(iter(pts))
        for p in pts:
            union(p, first)

    # 2) 引脚命中点并入连通域——精确顶点匹配：引脚电气连接坐标必须与导线
    #    折线顶点重合（EDA 连线时在该处把导线断成顶点，不会让引脚落在段中段；
    #    实测全工程引脚命中点 100% 为折线顶点，度=1 自由端或度=2 拐点）。
    #    坐标归一化消除浮点尾差（引脚与导线同经 norm_pt，2 位小数坐标亦一致）。
    #    不命中 → 真悬空，不归属任何网络。V3 另有 tip 候选（见下）。
    pin_hit = {}   # (des,pin) -> [命中端点...]（重名引脚(如 VDD×5)各保留命中点，不互相覆盖）
    endp_net = {}
    endp_all = set()
    for n in sheet["nets"]:
        for px, py in n["points"]:
            npt = norm_pt((px, py))
            endp_all.add(npt)
            if n["net"] and npt not in endp_net:
                endp_net[npt] = n["net"]
    # 拓扑闭合：所有已知端点均注册为域节点（含 port_nets 补充的合成点，
    # 防止悬空端口引脚命中合成点时 domain 缺失）
    for p in endp_all:
        parent.setdefault(p, p)

    for des, plist in comp_pins.items():
        for p in plist:
            if p.get("no_connect"):
                continue
            pt = norm_pt((p["x"], p["y"]))
            if pt in endp_all:
                pin_hit.setdefault((des, pin_key(p)), []).append(pt)
                continue
            # 候选 2（V3 符号引脚电端点 tip=root+dir*len）：root 未命中
            # 时用 tip 再判一次（实测新格式符号 root≠tip，导线连 tip）
            if p.get("x2") is not None:
                pt2 = norm_pt((p["x2"], p["y2"]))
                if pt2 in endp_all:
                    pin_hit.setdefault((des, pin_key(p)), []).append(pt2)

    # 3) 0Ω 跳线 + Short Symbol(短接符 symbolType=22) 两脚物理直连合并
    #    （0Ω 判定用 title+desc 精确 token，见 _is_zero_ohm）
    #    DNP（Add into BOM=no / Convert to PCB=no）器件未贴装，两脚物理不通，
    #    不合并——两侧网络保持独立，输出以 [DNP] 标记供审计确认。
    jumpers = set()
    try:
        dmap = db.device_map() if db is not None else {}
    except Exception:
        if "devmap-fail" not in _WARN_ONCE:
            _WARN_ONCE.add("devmap-fail")
            print("[lceda_reader] 警告: device_map 读取失败，0Ω/短接符桥接"
                  "判定降级（描述匹配缺失），网络可能断裂", file=sys.stderr)
        dmap = {}
    for c in sheet["components"]:
        if _is_unpopulated(c):
            continue
        du = c.get("device_uuid") or c.get("symbol_uuid") or ""
        desc = dmap.get(du, ("", "", ""))[2] if du else ""
        _v = (c.get("attrs") or {}).get("Value")
        if not _v and c.get("device_uuid"):
            try:
                _v = (db.device_attrs(c["device_uuid"]) or {}).get("Value")
            except Exception:
                _v = None
        if _is_zero_ohm(c.get("title"), desc, value=_v):
            jumpers.add(c.get("designator"))
    # 位号 -> DNP 映射：除真实 Designator 外，同时映射合成位号
    # （SHORT{cid}/PORT{cid}——短接符/NetFlag 无 Designator 属性，
    #   否则 DNP 短接符查不到会被错误合并）
    des2dnp = {}
    for c in sheet["components"]:
        d = _is_unpopulated(c)
        des2dnp[c.get("designator")] = d
        des2dnp[f"SHORT{c['cid']}"] = d
        des2dnp[f"PORT{c['cid']}"] = d
    for des in jumpers:
        plist = comp_pins.get(des, [])
        if len(plist) == 2:
            k0 = (des, pin_key(plist[0]))
            k1 = (des, pin_key(plist[1]))
            if k0 in pin_hit and k1 in pin_hit:
                union(pin_hit[k0][0], pin_hit[k1][0])
    # Short Symbol（无 title 的合成 SHORT 实例，sym_type=22）：两脚同网络
    for key, plist in list(comp_pins.items()):
        des = key if isinstance(key, str) else key[0]
        if des2dnp.get(des):
            continue
        if len(plist) == 2 and any(p.get("sym_type") == 22 for p in plist):
            k0 = (des, pin_key(plist[0]))
            k1 = (des, pin_key(plist[1]))
            if k0 in pin_hit and k1 in pin_hit:
                union(pin_hit[k0][0], pin_hit[k1][0])

    # 4) 连通域 -> 域内引脚 + 已知网络名
    domain_of_pt = {}
    for p in parent:
        domain_of_pt[p] = find(p)
    dom_nets = {}   # domain -> set(net)
    for (des, pin), pts in pin_hit.items():
        for pt in pts:
            d = domain_of_pt[pt]
            for tok in net_tokens(endp_net.get(pt)):
                dom_nets.setdefault(d, set()).add(tok)
    # 引脚命中点自身所在域的已知网络（若命中点非命名端点）
    for (des, pin), pts in pin_hit.items():
        for pt in pts:
            d = domain_of_pt[pt]
            if d not in dom_nets:
                for n in sheet["nets"]:
                    if n["net"]:
                        for px, py in n["points"]:
                            np_ = norm_pt((px, py))
                            if np_ in parent and find(np_) == d:
                                for tok in net_tokens(n["net"]):
                                    dom_nets.setdefault(d, set()).add(tok)

    # 5) 网络名传播：两脚无源器件桥
    #    器件两脚分属两域，若一脚所在域有名，则另一域继承（仅限两脚器件）
    #    优先级：信号网络名 > 电源/地网络名（避免上拉电阻的 GND 掩盖信号名）
    #    电源/地判定复用模块级 POWER_NET_RE（trace 同源，避免两份正则漂移）
    # 5) 普通两脚无源器件不再传播网络名；两侧网络保持独立，器件作为中间 hop。

    # 同页显式同名网属于同一逻辑网络。某个物理域经有效短接已有 A/B
    # 别名时，另一处单独绘制的 A 也必须得到 B；仅闭包已有名称集合，
    # 不改变几何域、不跨普通有源件，也不把别名状态带到其它页。
    alias_parent = {}

    def alias_root(name):
        while alias_parent[name] != name:
            alias_parent[name] = alias_parent[alias_parent[name]]
            name = alias_parent[name]
        return name

    for names in dom_nets.values():
        ordered = sorted(names)
        for name in ordered:
            alias_parent.setdefault(name, name)
        for name in ordered[1:]:
            alias_parent[alias_root(name)] = alias_root(ordered[0])
    alias_groups = {}
    for name in alias_parent:
        alias_groups.setdefault(alias_root(name), set()).add(name)
    for domain, names in list(dom_nets.items()):
        if names:
            dom_nets[domain] = alias_groups[alias_root(next(iter(names)))]

    # 6) 汇总（重名引脚多命中点：合并所有命中点的域网络）
    result = {}
    for (des, pin), pts in pin_hit.items():
        ns = set()
        for pt in pts:
            ns |= dom_nets.get(domain_of_pt[pt], set())
        result[(des, pin)] = NET_SEP.join(sorted(ns))
        # 加性出参：域标识（未命名网络也可用，供 netgraph 物理连通性判断）
        if domain_out is not None and pts:
            domain_out[(des, pin)] = repr(domain_of_pt[pts[0]])
    # 7) CBB（复用块）展开：模板内部电路按端口映射进实例网络
    if _cbb_depth < 2:
        _expand_cbb(db, sheet, comp_pins, result, _cbb_depth)
    return result


# ---------------------------------------------------------------- CBB 展开

_CBB_MAP = {}   # --cbb-map 显式映射：实例位号 -> 模板页（uuid 或页名）


def _record_cbb_issue(db, code, **context):
    """记录已观察到的 CBB 覆盖缺口；不代表其它解析/电气语义已验证。"""
    issue = {"code": code, "severity": "warning",
             "affects_completeness": True, "context": context}
    if issue not in db.diagnostics:
        db.diagnostics.append(issue)


def _set_cbb_map(pairs):
    for p in pairs or []:
        if "=" in p:
            k, v = p.split("=", 1)
            _CBB_MAP[k.strip()] = v.strip()


def _cbb_sig(db):
    """懒缓存：每页 -> (端口名集合, 内容指纹, 页标题)。
    端口 = symbol_type 19 且无位号实例的 attrs.Name（优先，V3 title 为 partId）或 title；
    内容指纹 = (位号, title, 器件型号) 排序元组——用语义身份而非 uuid，
    使内容相同的副本页（如 _old 镜像，uuid 不同）归为等价。
    同时懒缓存 db._cbb_bn_map（@Board Name 小写 -> [page_uuid]）供回退解析复用。"""
    sig = db._cbb_sig
    if sig is None:
        dmap = db.device_map()
        sig = {}
        bn_map = {}
        for uuid, title, sch, dt in db.sheets():
            if dt != 1:
                continue
            sh = parse_sheet(db, uuid)
            if sh is None:
                continue
            ports = set()
            fp = []
            for c in sh["components"]:
                sym = symbol_of(db, c)
                sp = db.symbol_pins(sym) if sym else None
                st = sp.get("symbol_type") if sp else None
                if st == 19 and not c.get("designator") and c.get("title"):
                    # V3 .epro2 中 port 实例 title 为 partId，真实端口名在 attrs.Name
                    nm = (c.get("attrs") or {}).get("Name") or c["title"]
                    ports.add(nm)
                du = c.get("device_uuid") or c.get("symbol_uuid") or ""
                fp.append((c.get("designator") or "", c.get("title") or "",
                           dmap.get(du, ("", "", ""))[1] if du else ""))
            sig[uuid] = (frozenset(ports), tuple(sorted(fp)), title)
            bn = (sh["attrs"].get("@Board Name") or "").strip().lower()
            if bn:
                bn_map.setdefault(bn, []).append(uuid)
        db._cbb_sig = sig
        db._cbb_bn_map = bn_map
    return sig


def _cbb_dom(db, tmpl_uuid):
    """模板页连通域（懒缓存，嵌套 CBB 限深展开）。"""
    cache = db._cbb_dom_cache
    if cache is None:
        cache = {}
        db._cbb_dom_cache = cache
    if tmpl_uuid not in cache:
        t_sheet = parse_sheet(db, tmpl_uuid)
        if t_sheet is None:
            _record_cbb_issue(db, "CBB_TEMPLATE_UNAVAILABLE", template=tmpl_uuid)
            wk = ("cbb_missing_template", str(db.path), tmpl_uuid)
            if wk not in _WARN_ONCE:
                _WARN_ONCE.add(wk)
                print(f"[lceda_reader] 警告: CBB 模板页 {tmpl_uuid} 不存在或"
                      "不是原理图页，未展开；结果不包含该模板内部连接",
                      file=sys.stderr)
            cache[tmpl_uuid] = {}
            return cache[tmpl_uuid]
        t_pinc = _collect_pinmap_data(db, t_sheet, tmpl_uuid)
        if t_pinc is None:
            cache[tmpl_uuid] = {}
        else:
            cp, ws, pw, ep = t_pinc
            cache[tmpl_uuid] = resolve_nets_by_domain(
                db, t_sheet, cp, ws, pw, ep, _cbb_depth=1)
    return cache[tmpl_uuid]


def _cbb_symbol_map(db):
    """懒构建：实例 Symbol uuid -> 模板板名。
    来源 = db 同目录下各 .eprj2 的 project_structures.structure.blockSymbols
    （立创EDA 复用块登记表：uuid=黑盒符号, title=本地模板板名, source=外部
    CBB 工程引用）。.epro 导出不含该结构，但同目录常留有来源 .eprj2；
    新格式 .eprj2 的 structure 为明文 JSON，无需解密文档内容。"""
    m = db._cbb_sym_map
    if m is not None:
        return m
    m = {}
    db._cbb_sym_map = m
    try:
        import glob as _glob
        d = str(Path(db.path).parent)
        for f in sorted(_glob.glob(os.path.join(d, "*.eprj2"))):
            try:
                conn = sqlite3.connect(f"file:{f}?mode=ro", uri=True)
                row = conn.execute(
                    "SELECT structure FROM project_structures").fetchone()
                conn.close()
                if not row or not row[0]:
                    continue
                st = json.loads(row[0])
                n0 = len(m)
                for bs in (st.get("blockSymbols") or {}).values():
                    if isinstance(bs, dict) and bs.get("uuid") and \
                            bs.get("title"):
                        m[bs["uuid"]] = bs["title"]
                if len(m) > n0:
                    print(f"[lceda_reader] 从 {Path(f).name} structure 读取 "
                          f"CBB 块符号映射 {len(m) - n0} 条", file=sys.stderr)
            except Exception as e:
                wk = ("cbb-scan", f)
                if wk not in _WARN_ONCE:
                    _WARN_ONCE.add(wk)
                    print(f"[lceda_reader] 警告: CBB 映射扫描跳过 {Path(f).name}"
                          f"({type(e).__name__})，该文件模板可能无法展开",
                          file=sys.stderr)
                continue
    except Exception as e:
        if "cbb-scan-dir" not in _WARN_ONCE:
            _WARN_ONCE.add("cbb-scan-dir")
            print(f"[lceda_reader] 警告: CBB 同目录扫描失败"
                  f"({type(e).__name__})，仅显式 --cbb-map 有效",
                  file=sys.stderr)
    return m


def _resolve_cbb_target(db, sig, val, pin_names=None):
    """--cbb-map / 符号映射值解析：支持 页uuid / 页显示标题 / 板名
    （仅唯一命中时返回，绝不向 stdout 打印错误，绝不在歧义时静默取首项）；
    标题比较不区分大小写。"""
    if val in sig:
        return val
    lv = str(val).strip().lower()
    # 1) 无副作用直接查 db.sheets()（不调 resolve_page，避免向 stdout 打印歧义错误）
    exact_hits, prefix_hits = [], []
    for u, title, sch, dt in db.sheets():
        if dt != 1:
            continue
        if u == val:
            return u
        lt = str(title).lower()
        if lt == lv:
            exact_hits.append(u)
        elif lt.startswith(lv + "::") or lt.endswith("::" + lv):
            prefix_hits.append(u)
    if len(exact_hits) == 1:
        return exact_hits[0]
    if len(exact_hits) > 1:
        return None
    if len(prefix_hits) == 1:
        return prefix_hits[0]
    if len(prefix_hits) > 1:
        return None
    # 2) 回退匹配 sig 标题（同样仅唯一命中时返回）
    sig_hits = []
    for uuid, (_ports, _fp, title) in sig.items():
        lt = str(title).lower()
        if lt == lv or lt.startswith(lv + "::"):
            sig_hits.append(uuid)
    if len(sig_hits) == 1:
        return sig_hits[0]
    if len(sig_hits) > 1:
        return None
    # 3) 回退匹配页标题块 @Board Name（用户重命名 CBB 原理图名而块符号保留原名时）：
    #    直接复用 _cbb_sig 缓存的 @Board Name 索引（零额外解析），且要求候选页具备
    #    端口定义并与调用方 pin_names 一致（若提供），杜绝误命中普通母图页。
    bn_cands = list((db._cbb_bn_map or {}).get(lv, ()))
    if pin_names:
        bn_cands = [u for u in bn_cands if u in sig and sig[u][0] == pin_names]
    else:
        bn_cands = [u for u in bn_cands if u in sig and sig[u][0]]
    if len(bn_cands) == 1:
        return bn_cands[0]
    return None


def _resolve_cbb_instance(db, self_uuid, des, cid, sym_uuid, pin_names,
                          sig, inst_map):
    """解析单个 CBB 实例（symbol_type=17）到模板页 uuid 与成员覆盖映射。

    4 级解析链（与 _expand_cbb / cmd_bom 共享同一真源）：
      1) --cbb-map 显式指定；
      2) V3/V4 INSTANCE 文档（母图页+实例cid -> 模板页）；
      3) 后端原生符号映射（.epro symbols.title / .epro2 docType=17 / .eprj2 blockSymbols）；
      4) 端口名集合唯一匹配（仅唯一候选自动采用，多候选告警跳过）。
    返回 ``(tmpl_uuid_or_None, members_dict, member_attrs_dict, match_level)``，
    ``match_level`` 为 1/2/3/4（未命中时为 0）。"""
    if not pin_names:
        return None, {}, {}, 0
    tmpl = None
    members = {}
    member_attrs = {}
    level = 0
    explicit = _CBB_MAP.get(des)
    if explicit:
        tmpl = _resolve_cbb_target(db, sig, explicit)
        if tmpl is None:
            _record_cbb_issue(db, "CBB_EXPLICIT_TARGET_UNAVAILABLE",
                              page=self_uuid, instance=des, target=explicit)
            wk = ("cbb_badmap", des, explicit)
            if wk not in _WARN_ONCE:
                _WARN_ONCE.add(wk)
                print(f"[lceda_reader] CBB {des}: --cbb-map 指定的页 "
                      f"{explicit!r} 不存在", file=sys.stderr)
            return None, {}, {}, 0
        level = 1
    if tmpl is None:
        # ② V3/V4 INSTANCE 文档：母图页+实例cid -> 模板页（唯一精确）
        info = inst_map.get((self_uuid, cid))
        if info and info.get("src"):
            source = info["src"]
            if source in sig:
                tmpl = source
                members = info.get("members") or {}
                member_attrs = info.get("member_attrs") or {}
                level = 2
            else:
                _record_cbb_issue(db, "CBB_INSTANCE_TARGET_UNAVAILABLE",
                                  page=self_uuid, instance=des, target=source,
                                  member_overrides_applied=False,
                                  resolution="try_existing_mapping_chain")
                # 导出可保留指向已不存在模板的 INSTANCE。它不是有效的
                # 精确映射；不得把旧模板成员覆盖套到后续选中的另一个模板。
                # 后续仍按既有原生映射/唯一端口匹配规则查找，不猜对应关系。
                wk = ("cbb_stale_instance", str(db.path), self_uuid,
                      cid, source)
                if wk not in _WARN_ONCE:
                    _WARN_ONCE.add(wk)
                    print(f"[lceda_reader] 警告: CBB {des} 的 INSTANCE 引用"
                          f"模板页 {source} 不存在或不是原理图页；"
                          "未使用该成员位号覆盖，继续检查原生映射/唯一端口匹配",
                          file=sys.stderr)
    if tmpl is None:
        # ③ 后端原生符号映射（.epro symbols.title / .epro2 docType=17 /
        #    同目录 .eprj2 structure.blockSymbols）
        mapped = db.cbb_symbol_board_map().get(sym_uuid or "") if sym_uuid else None
        if mapped is None and sym_uuid:
            mapped = _cbb_symbol_map(db).get(sym_uuid)
        if mapped:
            tmpl = _resolve_cbb_target(db, sig, mapped, pin_names=pin_names)
            if tmpl is not None:
                level = 3
    if tmpl is None:
        # ④ 端口名集合匹配（兜底）：仅唯一候选自动采用——副本页内容
        #    可能不同（指纹不含连线），不做等价/多数决假设
        cands = [u for u, v in sig.items()
                 if v[0] == pin_names and u != self_uuid]
        if len(cands) == 1:
            tmpl = cands[0]
            level = 4
        elif len(cands) > 1:
            names = sorted(sig[u][2] for u in cands)
            _record_cbb_issue(db, "CBB_TEMPLATE_AMBIGUOUS", page=self_uuid,
                              instance=des, candidates=names)
            wk = ("cbb_ambig", des)
            if wk not in _WARN_ONCE:
                _WARN_ONCE.add(wk)
                print(f"[lceda_reader] CBB {des}: 端口匹配到多个候选模板 "
                      f"{names}，无法唯一确定，未展开；请用 --cbb-map "
                      f"{des}=<页名> 指定", file=sys.stderr)
        else:
            _record_cbb_issue(db, "CBB_TEMPLATE_NOT_FOUND", page=self_uuid,
                              instance=des)
            wk = ("cbb_nomatch", des, tuple(sorted(pin_names)))
            if wk not in _WARN_ONCE:
                _WARN_ONCE.add(wk)
                print(f"[lceda_reader] CBB {des}: 未找到端口集匹配的"
                      f"模板页，未展开", file=sys.stderr)
    return tmpl, members, member_attrs, level


def _expand_cbb(db, sheet, comp_pins, result, depth=0):
    """CBB（复用块，symbol_type=17）展开：模板页内部连通域按"端口名"映射
    进实例引脚所在网络。
    - 实例→模板匹配链（前三级为**唯一精确映射**，无需人工指定）：
      1) --cbb-map 显式指定；
      2) V3 INSTANCE 文档（Epro2DB）：uuid 编码 `<sch>_$<母图页>~<实例cid>_$
         <模板页>`，立创EDA 自身的展开对应关系；
      3) 后端原生符号映射（.epro symbols.title / .epro2 META docType=17 /
         同目录 .eprj2 blockSymbols）——符号标题与模板板名一一对应；
      4) 端口名集合匹配（仅兜底）：**仅唯一候选才自动采用**，多候选一律
         告警跳过（副本页内容可能不同，不做等价假设）。
    - 展开条目位号：**母图位号优先**（V3 INSTANCE_ATTR 提供模板元件cid→
      母图位号映射；分析母图按母图位号，分析模板页本身自然是模板位号），
      格式 "实例位号.成员位号"；无成员映射时回退模板位号。
    - net = 模板内部网络 ∪ 端口对应父网络（NET_SEP 并集）——netlist/trace/
      netfind 的同名归并据此贯通 CBB 内部电路。
    - 模板内部桥接多端口的域会把多个父网络经展开条目连通（正确语义）。"""
    if depth >= 2 or not comp_pins:
        return
    insts = {}
    for key, plist in comp_pins.items():
        des = key if isinstance(key, str) else key[0]
        for p in plist:
            if p.get("sym_type") == 17:
                insts.setdefault(des, set()).add(p.get("pin"))
    if not insts:
        return
    sig = _cbb_sig(db)
    self_uuid = sheet.get("title")
    # 实例位号 -> cid / Symbol uuid
    cid_of, sym_uuid_of = {}, {}
    for c in sheet.get("components", []):
        if c.get("designator"):
            cid_of[c["designator"]] = c.get("cid")
            sym_uuid_of[c["designator"]] = c.get("symbol_uuid")
    inst_map = db.cbb_instances() if hasattr(db, "cbb_instances") else {}
    for des, pin_names in sorted(insts.items()):
        tmpl, members, _mattrs, _lvl = _resolve_cbb_instance(
            db, self_uuid, des, cid_of.get(des), sym_uuid_of.get(des),
            pin_names, sig, inst_map)
        if not tmpl:
            continue
        t_dom = _cbb_dom(db, tmpl)
        if not t_dom:
            continue
        t_sheet = parse_sheet(db, tmpl)
        # 模板 designator -> 元件 cid（供母图位号映射）
        t_des2cid = {c.get("designator"): c.get("cid")
                     for c in t_sheet["components"] if c.get("designator")}
        # 模板端口名 -> 内部网络 token 集（经 PORT 合成位号反查）。
        # 端口名取 Name 属性优先（V3 实例 title 位是 partId），title 兜底。
        port_titles = {}
        for c in t_sheet["components"]:
            if not c.get("designator") and c.get("title"):
                nm = (c.get("attrs") or {}).get("Name") or c.get("title")
                port_titles[f"PORT{c['cid']}"] = nm
        port_net = {}
        for (tdes, tpin), net in t_dom.items():
            t = port_titles.get(tdes)
            if t:
                for tok in net_tokens(net):
                    port_net.setdefault(t, set()).add(tok)
        # 实例引脚 -> 父网络 token 集
        plist = next((v for k, v in comp_pins.items()
                      if (k if isinstance(k, str) else k[0]) == des), [])
        pin_parent = {}
        for p in plist:
            if p.get("sym_type") != 17:
                continue
            k = p.get("key") or p.get("pin")
            toks = set(net_tokens(result.get((des, k))))
            if toks:
                pin_parent[p["pin"]] = toks
        # 展开：模板引脚所在域触及端口内部网络 -> 并入对应父网络。
        # 条目位号 = 实例位号.成员位号（母图位号优先，回退模板位号）
        #
        # ⚠ **模板内部网络名不得泄漏成母图全局名**（2026-11-14 修）
        #
        # 现状问题：模板里的 `VIN`/`VOUT`/`HV_OPA_IN` 等是**模板内部**的
        # 网络名，每个 CBB 副本都叫一样。原实现把它们原样并进 result，
        # 之后 _global_net_index 的别名闭包会按"同名即同网"跨 CBB 打通：
        #   实测 Piezo_Driver：VCC_12V␟VIN（CBB1）与 VCC_-12V␟VIN（CBB4）
        #   因共享 `VIN` 被闭包 ⇒ 12 个电源轨（±1.25/±10.5/±12/3V3/5.3V/
        #   VEE/VIN/VOUT…）并成一组，pinmap 完全失真。
        #
        # 正确语义：**CBB 端口是唯一的连通出口**。模板内部名只在
        # 该实例内部有意义，对外只暴露父网络名。
        # 做法：父网络命中时只写父名；未命中（真正的内部网）写成
        # `实例位号.内部名` 的实例作用域名，避免跨实例撞名。
        for (tdes, tpin), net in t_dom.items():
            if tdes.startswith(("PORT", "SHORT")):
                continue
            toks = set(net_tokens(net))
            if not toks:
                continue
            hit = set()
            for pname, ptoks in port_net.items():
                if (toks & ptoks) and pname in pin_parent:
                    hit |= pin_parent[pname]
            if not hit:
                continue                      # 未连母图：本就不进 result
            mdes = members.get(t_des2cid.get(tdes) or "", tdes)
            # 只保留父网络名（hit）；模板内部名留作内部可见的 scoped 名，
            # 不参与全局别名闭包。
            scoped = {f"{des}.{t}" for t in toks if t not in hit}
            result[(f"{des}.{mdes}", tpin)] = NET_SEP.join(
                sorted(hit | scoped))


def collect_two_pin_bridges(db, sheet, comp_pins, pinmap, endp=None):
    """输出所有两脚中间器件，连通性分析不再吞掉这些器件。

    返回 ``[{designator, kind, direct, pin_a, number_a, net_a, pin_b,
    number_b, net_b, device}]``。
    ``kind``: short|jumper|passive；``direct`` 表示脚本可识别的物理直连
    （symbolType=22 SHORT，或器件 title 为 0000/0R 的 0Ω 跳线）。
    若提供 ``endp``（坐标->网络名），优先用该引脚自己的物理端点网络名，
    避免桥接后两侧都显示 alias 串。
    """
    rows = []
    if not comp_pins:
        return rows

    def _key(p):
        return p.get("key") or p.get("pin")

    def _direct_net(p, des):
        pt = (round(p.get("x", 0), 1), round(p.get("y", 0), 1))
        if endp and pt in endp:
            return endp[pt] or ""
        return pinmap.get((des, _key(p)), "")

    dev_map = db.device_map()
    for key, plist in comp_pins.items():
        des = key if isinstance(key, str) else key[0]
        if len(plist) != 2:
            continue
        a, b = plist
        sym_types = {p.get("sym_type") for p in plist}
        title = ""
        uuid = ""
        comp = None
        for cc in sheet.get("components", []):
            if cc.get("designator") == des:
                title = cc.get("title") or ""
                uuid = cc.get("device_uuid") or cc.get("symbol_uuid") or ""
                comp = cc
                break
        d = dev_map.get(uuid) if uuid else None
        device = (d[0] if d else "") or title
        is_short = 22 in sym_types
        # 0Ω 判定：Value 属性（规范字段，实例→device）优先，title+desc 兜底
        _v = ((comp or {}).get("attrs") or {}).get("Value")
        if not _v and comp and comp.get("device_uuid"):
            try:
                _v = (db.device_attrs(comp["device_uuid"]) or {}).get("Value")
            except Exception:
                _v = None
        is_zero = _is_zero_ohm(title, d[2] if d else "", value=_v)
        # 未贴装（DNP 标志或 NC 变体值）：direct 恒为 False（两脚不通）
        is_dnp = _is_unpopulated(comp) if comp else False
        kind = "short" if is_short else ("jumper" if is_zero else "passive")
        net_a = _direct_net(a, des)
        net_b = _direct_net(b, des)
        rows.append({
            "designator": des,
            "kind": kind,
            "direct": (is_short or is_zero) and not is_dnp,
            "dnp": is_dnp,
            "device": device or title,
            "title": title,
            "pin_a": _key(a), "number_a": a.get("number"),
            "net_a": net_a, "pos_a": [a.get("x"), a.get("y")],
            "pin_b": _key(b), "number_b": b.get("number"),
            "net_b": net_b, "pos_b": [b.get("x"), b.get("y")],
        })
    rows.sort(key=lambda r: (not r["direct"], r["kind"], natkey(r["designator"])))
    return rows


def resolve_page(db, page_name, schematic=None, strict=False):
    """按页名（+可选板名）解析页：解决同名页歧义。返回文档 uuid 或 None。

    EproDB 的页标题是 "板名::页名" 复合格式，这里做兼容匹配。

    ⚠ **歧义即报错，绝不静默挑一块板**（2026-11-12 行为变更）。
    历史行为是「取字母序第一个 + 一行 stderr 告警」，实测同一工程 8 块板
    都有 `USB&BTB` 页时永远选中 `XC7K35T_GTP_USB_Core.brd`——纯属板名
    字母序偶然，与「哪块是当前主版」无关；静默选错板得出的审查结论
    表面上完全正常，实际分析的是另一块板，属于最危险的一类错误。

    ``strict`` 为兼容旧调用保留，两种模式现在都直接报错退出 2。
    """
    target = schematic
    # 板标识（uuid / 内部名 / 显示名）-> 全部等价标识映射，兼容各后端 sheets()[2]
    # 可能是 uuid（LcedaDB/Eprj3DB）或板显示名（Epro2DB/EproDB）
    by_disp = {}
    for u_, name_, disp_ in db.schematics():
        aliases = tuple(k for k in (u_, name_, disp_) if k)
        for k in aliases:
            by_disp.setdefault(str(k).lower(), aliases)
    matches = []
    for uuid, title, sch, dt in db.sheets():
        if title == page_name or title.endswith("::" + page_name):
            if target is None:
                matches.append((uuid, sch))
            else:
                cand = {str(sch).lower()}
                for k in (by_disp.get(str(sch).lower()) or ()):
                    if k:
                        cand.add(str(k).lower())
                if target.lower() in cand:
                    return uuid
    if target is not None:
        # 指定了板名但没匹配到页：给出可用板名，便于纠正拼写
        out(f"错误: 在板 {target!r} 中找不到页 {page_name!r}")
        inv = board_inventory(db)
        if inv:
            out(f"本工程共 {len(inv)} 个板: "
                + ", ".join(r["display"] for r in inv))
        sys.exit(2)
    if matches:
        if len(matches) > 1:
            out(board_ambiguity_error(db, page_name, matches))
            sys.exit(2)
        return matches[0][0]
    return None


def _fmt_ms(ms):
    """DOCHEAD.updateTime（epoch ms）-> 'YYYY-MM-DD HH:MM'；无效返回 ''。"""
    import datetime as _dt
    if not ms:
        return ""
    try:
        return _dt.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")
    except (ValueError, OSError, OverflowError, TypeError):
        return ""


def board_times(db):
    """板（schematic / board）-> (created, updated, last_user)。

    ⚠ **板身份来自 LCEDA 的 BOARD/schematics 文档，不是文件名后缀**。
    板名 = BOARD.META.title（用户命名，可能自己带 .brd/.sch 之类的字样，
    那是名字的一部分，工具不得据此推断类型）。

    updateTime 取自该板所有关联文档（BOARD + SCH + SCH_PAGE + PCB）的
    DOCHEAD 编辑段（仅 Epro2DB 具备 `_dh`）：创建=最早，最后编辑=最晚；
    其余后端无 DOCHEAD 时间戳，安全返回空字典。
    """
    if not (hasattr(db, "_docs") and hasattr(db, "_meta") and hasattr(db, "_dh")):
        return {}
    out = {}
    schs = getattr(db, "_schs", None) or {}
    board_uuids = {u for u, _t, _ in (getattr(db, "_boards", None) or [])}

    def _owner_key(su):
        """将 SCH uuid 归属到其所属 BOARD uuid；游离 SCH 保留自身 uuid。"""
        if not su:
            return ""
        bu = (schs.get(su) or {}).get("board") or ""
        return bu if bu in board_uuids else su

    # owner_uuid (BOARD uuid 或游离 SCH uuid) -> 该板下所有关联文档 uuid
    owner_docs = {}
    for u, d in db._docs.items():
        if not isinstance(d, dict):
            continue
        dt = d.get("docType")
        meta = db._meta.get(u) or {}
        if dt == "SCH_PAGE":
            su = meta.get("schematic") or meta.get("schematic_uuid") or ""
            key = _owner_key(su)
            if key:
                owner_docs.setdefault(key, []).append(u)
        elif dt == "SCH":
            key = _owner_key(u)
            if key:
                owner_docs.setdefault(key, []).append(u)
        elif dt == "PCB":
            bu = meta.get("board") or ""
            if bu in board_uuids:
                owner_docs.setdefault(bu, []).append(u)
        elif dt == "BOARD":
            owner_docs.setdefault(u, []).append(u)

    for key, doc_ids in owner_docs.items():
        times, users = [], []
        for du in doc_ids:
            for x in (db._dh.get(du) or []):
                t = x.get("updateTime")
                if t:
                    times.append(t)
                    users.append((t, x.get("user") or x.get("username") or ""))
        if not times:
            out[key] = ("", "", "")
            continue
        last_user = max(users, key=lambda p: p[0])[1] if users else ""
        out[key] = (_fmt_ms(min(times)), _fmt_ms(max(times)), last_user)
    return out


def board_inventory(db):
    """工程内所有板（含游离原理图）的清单，按板名排序。

    返回 ``[{uuid, name, display, pages, created, updated, last_user}]``。
    板识别完全走 LCEDA 结构（BOARD/SCH 文档 + schematics 表），
    **不依赖文件名/后缀**。

    兼容各后端：``sheets()`` 第 3 元素在 LcedaDB/Eprj3DB 为 schematic uuid，
    在 Epro2DB/EproDB 为板显示名，因此按 uuid / display / name 依次匹配页数；
    Epro2DB 的游离 SCH（未绑定 BOARD）也会补充进清单，避免页数/候选数矛盾。
    """
    times = board_times(db)
    pages_by_sch = {}
    for uuid, title, sch, dt in db.sheets():
        if dt == 1:
            pages_by_sch[sch] = pages_by_sch.get(sch, 0) + 1
    rows = []
    seen_keys = set()
    for uuid, name, disp in db.schematics():
        c, u, who = times.get(uuid, ("", "", ""))
        cnt = (pages_by_sch.get(uuid)
               or pages_by_sch.get(disp)
               or pages_by_sch.get(name)
               or 0)
        rows.append({
            "uuid": uuid,
            "name": name,
            "display": disp,
            "pages": cnt,
            "created": c,
            "updated": u,
            "last_user": who,
        })
        for k in (uuid, disp, name):
            if k:
                seen_keys.add(k)
    # 补充未出现在 schematics() 中的游离原理图（如 Epro2DB 游离 SCH）
    free_sch_uuid = {}
    if hasattr(db, "_schs") and hasattr(db, "_boards"):
        bu_set = {u for u, _t, _ in (db._boards or [])}
        for su, s in (db._schs or {}).items():
            if s.get("board") not in bu_set:
                st = s.get("title") or su
                free_sch_uuid.setdefault(st, su)
    for sch, cnt in pages_by_sch.items():
        if not sch or sch in seen_keys:
            continue
        su = free_sch_uuid.get(sch, sch)
        c, u, who = times.get(su, ("", "", ""))
        rows.append({
            "uuid": su,
            "name": str(sch),
            "display": str(sch),
            "pages": cnt,
            "created": c,
            "updated": u,
            "last_user": who,
        })
        seen_keys.add(sch)
    rows.sort(key=lambda r: natkey(r["display"] or r["name"] or ""))
    return rows


def board_ambiguity_error(db, page_name, matches):
    """页名在多个板中重名时的统一报错文案。

    设计取向：**宁可直接失败，绝不静默挑一块板**。静默选错板得出的结论
    看起来完全正常，但分析的是另一块板 —— 这是最危险的一类错误。
    """
    inv_rows = board_inventory(db)
    inv = {}
    for r in inv_rows:
        for k in (r["uuid"], r.get("display"), r.get("name")):
            if k:
                inv.setdefault(k, r)
    lines = [f"错误: 页名 {page_name!r} 在 {len(matches)} 个板中重名，"
             f"必须用 --schematic 指定板名。", "", "候选板:"]
    for i, (uuid_, sch) in enumerate(matches, 1):
        r = inv.get(sch) or {}
        disp = r.get("display") or r.get("name") or sch
        bits = []
        if r.get("updated"):
            bits.append(f"最后编辑 {r['updated']}")
        if r.get("last_user"):
            bits.append(f"by {r['last_user']}")
        if r.get("pages"):
            bits.append(f"{r['pages']} 页")
        suffix = f"  ({', '.join(bits)})" if bits else ""
        lines.append(f"  [{i}] {disp}{suffix}")
    total = len(inv_rows)
    lines += ["",
              f"本工程共 {total} 个板/子模块。先跑 `boards` 看全量清单再指定。",
              "提示: 带 _1 / _bak / _备份 / 版本号递增的板通常是历史副本，"
              "请与设计者确认哪一块是当前主版。"]
    return "\n".join(lines)


def _synth_designator(db, c):
    """无 title/designator 的实例用合成 designator 保留。
    symbol_type=22 短接符无 title 无位号，两脚桥接跨网络（如 H_RESET↔RST）；
    symbol_type=18 NetFlag / 19 NetPort 为网络命名符号（端口名=网络名）。"""
    if c.get("designator"):
        return c["designator"]
    sym = symbol_of(db, c)
    sp = db.symbol_pins(sym) if sym else None
    if sp and sp.get("symbol_type") == 22:
        return f"SHORT{c['cid']}"
    if sp and sp.get("symbol_type") in (18, 19):
        return f"PORT{c['cid']}"
    return None


_WARN_ONCE = set()   # 进程级一次性告警（非90°旋转等）


def _warn_bad_rows(tag, ident, n):
    """NDJSON/记录坏行计数告警（空行不计）。同一 (tag, ident) 只报一次。"""
    if not n:
        return
    wk = (tag, ident)
    if wk not in _WARN_ONCE:
        _WARN_ONCE.add(wk)
        print(f"[lceda_reader] 警告: {tag} {ident} 有 {n} 行记录解析失败已跳过，"
              f"内容可能缺失", file=sys.stderr)


def _match_part(title, parts):
    """实例 title -> 符号 PART 名。Part 名不限于 ".1/.2" 数字后缀：支持
    完整 PART 名、字母名（XC7A35T....B0/B14/GTP/POWER）以及大小写差异。"""
    title = title or ""
    if title in parts:
        return title
    m = re.search(r"\.(\d+)$", title)
    if m:
        candidate = title[:-len(m.group(0))] + "." + m.group(1)
        if candidate in parts:
            return candidate
    for candidate in parts:
        if str(candidate).lower() == title.lower():
            return candidate
    if len(parts) == 1:
        return next(iter(parts))
    for candidate in parts:
        if str(candidate).endswith(title) or title.endswith(str(candidate)):
            return candidate
    return None


def _collect_pinmap_data(db, sheet, page_name):
    """提取 cmd_pinmap/trace 共用的引脚网络数据：
    返回 (comp_pins, wires, pt_wires, endp)。
    comp_pins 键为 (designator, cid)；wires 为 [(wire_id, segs)]；
    pt_wires 为 {(x,y): set(wire_id)}；endp 为 {(x,y): net}。"""
    def np_(p):
        return (round(p[0], 1), round(p[1], 1))

    endp = {}
    pt_wires = {}
    for n in sheet["nets"]:
        nm = n["net"]
        for px, py in n["points"]:
            k = np_((px, py))
            e = endp.setdefault(k, None)
            if e is None and nm:
                endp[k] = nm
            pt_wires.setdefault(k, set())
    recs = db.sheet_records(page_name)
    wires = []
    net_of = {}
    if recs:
        for a in recs:
            if not isinstance(a, list) or len(a) < 2:
                continue
            if a[0] == 'ATTR' and len(a) >= 5 and a[3] in ('NET', 'Global Net Name'):
                net_of[a[2]] = a[4]
            elif a[0] == 'WIRE' and len(a) >= 3:
                wires.append((a[1], a[2]))
        for wid, segs in wires:
            nm = net_of.get(wid)
            for x1, y1, x2, y2 in _norm_segs(segs):
                for p in (np_((x1, y1)), np_((x2, y2))):
                    if nm and endp.get(p) is None:
                        endp[p] = nm
                    pt_wires.setdefault(p, set()).add(wid)
    comp_pins = {}
    port_cids = set()   # symbol_type 18/19 实例 cid（端口命名只对这些实例生效）
    for c in sheet["components"]:
        des = _synth_designator(db, c)
        if not des:
            continue
        sym = symbol_of(db, c)
        sp = db.symbol_pins(sym) if sym else None
        if not sp or not sp["pins"]:
            continue
        if sp.get("symbol_type") in (18, 19):
            port_cids.add(c["cid"])
        # symbol_type=22: Short 短接符；17: CBB 复用模块；18/19: NetFlag/NetPort
        # 网络命名符号。CBB 实例没有 title，但其引脚必须参与连通域分析，否则
        # CBB 与母图之间的连接会被静默漏掉；NetFlag/NetPort 引脚参与连通域，
        # 网络名以 Global Net Name 补充（见下方端口命名）。
        if not c["title"] and sp.get("symbol_type") not in (17, 18, 19, 22):
            continue
        # Part 名匹配见 _match_part（多 PART 器件按 title 选子库）。
        part = _match_part(c.get("title") or "", sp["parts"])
        if part not in sp["parts"]:
            continue
        key = (des, c["cid"])
        plist = []
        rot360 = (c.get("rot") or 0) % 360
        if rot360 % 90:
            warn_key = ("odd_rot", page_name)
            if warn_key not in _WARN_ONCE:
                _WARN_ONCE.add(warn_key)
                print(f"[lceda_reader] 警告: 页 {page_name} 存在非90°倍数旋转 "
                      f"(rot={c.get('rot')})，引脚坐标按 {rot360}° 处理可能不准",
                      file=sys.stderr)
        for p in sp["pins"]:
            if p["part"] != part:
                continue
            rx, ry = p["x"], p["y"]
            # V3 符号引脚第二候选：PIN 记录坐标为引脚外端点（电端点，
            # 实证：体 bbox 边上 + 导线端点与 PIN 重合，如 U1.GND1；
            # V2 无 len 字段，x/y 即电端点，不加候选——保持既有行为零变化）。
            # tip_loc 实为体侧 joint 候选（root 未命中才试）：方向 (cos,+sin)
            #（与渲染引脚桩一致；实测 77 个竖直引脚 47 上边，
            # 用 -sin 仅 1 上边，见 probes/tmp/tip_sign.py）。
            tip_loc = None
            plen = p.get("len")
            if plen:
                import math as _math
                rad = _math.radians(p.get("rot") or 0)
                tip_loc = (p["x"] + round(_math.cos(rad) * plen, 4),
                           p["y"] + round(_math.sin(rad) * plen, 4))

            def _xform(x, y):
                # COMPONENT transform: rotation -> horizontal mirror ->
                # translation. Reversing the first two changes mirrored
                # 90/270-degree instances, even though 0/180 appear correct.
                for _ in range(int(rot360 // 90)):
                    x, y = -y, x
                if c.get("mirror"):
                    x = -x
                return c["x"] + x, c["y"] + y

            ax, ay = _xform(rx, ry)
            entry = {
                "pin": p["name"], "number": p["number"],
                "key": p["name"],
                "x": ax, "y": ay,
                "pin_type": p.get("pin_type"),
                "sym_type": sp.get("symbol_type"),
                "no_connect": (c["cid"] + (p.get("id") or "")) in sheet["no_connect"]}
            if tip_loc is not None:
                entry["x2"], entry["y2"] = _xform(*tip_loc)
            plist.append(entry)
        # 同一器件内重名引脚必须用 name#number 区分（SHORT 的 Pin1/Pin1、
        # ESD 保护件的 IN/IN、NC/NC），否则下游按 (designator, pin-name)
        # 键会错误合并两个物理网络。
        name_count = {}
        for p in plist:
            name_count[p["pin"]] = name_count.get(p["pin"], 0) + 1
        for p in plist:
            if name_count[p["pin"]] > 1:
                p["key"] = f"{p['pin']}#{p['number']}"
        comp_pins[key] = plist
    # NetFlag/NetPort 端口命名：Global Net Name 挂在 18/19 实例 cid 上，若其
    # 引脚命中端点无 wire 网络名，则以端口名补充（防御 wire 无 NET 仅靠端口
    # 命名的场景；补进 sheet["nets"] 使连通域解析与 pinmap 同时生效）。
    # 只认 18/19 实例——防止普通器件偶带 NET 属性时被误当端口命名。
    # 端口名有两个存放位：`Global Net Name`（网络标识/电源符号）与 `Name`
    # （网络端口符号，Symbol uuid 实测 a029f22680921aa0/ed17ac3692b0f0b6）。
    # 后者同样必须认——否则其 stub 线无 NET 时端口名整条丢失，网络退回
    # 立创自动名（实测本工程 I2C2_SDA/I2C2_SCL/EEPROM_WP/ADC_CS/ADC_SYNC
    # 退化成 PA8/PA9/PA10/PD2/PB3，跨页同名归并随之失效）。
    attrs_of = {c["cid"]: (c.get("attrs") or {}) for c in sheet["components"]}
    port_nets = {}
    for cid in port_cids:
        nm = net_of.get(cid) or attrs_of.get(cid, {}).get("Name")
        if nm:
            port_nets[cid] = nm
    if port_nets:
        # 端口命名传播到触点所在的导线：
        #   - 导线**未命名** -> 直接以端口名命名（原行为）；
        #   - 导线**已有 NET** -> 端口名作为**别名**并入（多值 NET_SEP），
        #     否则"同一根线两个名字"会只保留一个，netfind/netlist 被拆成两份。
        # 同步写 net_of / sheet["nets"] / endp（resolve 从这三处取命名点）。
        for (des, cid), plist in comp_pins.items():
            nm = port_nets.get(cid)
            if not nm:
                continue
            for p in plist:
                if p.get("no_connect"):
                    continue
                pt = (round(p["x"], 1), round(p["y"], 1))
                for wid2 in pt_wires.get(pt, ()):
                    segs2 = next((s for ww, s in wires if ww == wid2), None)
                    if not segs2:
                        continue
                    spts = sorted({np_((x1, y1)) for x1, y1, x2, y2
                                   in _norm_segs(segs2)}
                                  | {np_((x2, y2)) for x1, y1, x2, y2
                                     in _norm_segs(segs2)})
                    cur = net_of.get(wid2)
                    if cur:
                        toks = net_tokens(cur)
                        if nm in toks:
                            continue
                        merged = NET_SEP.join(sorted(set(toks) | {nm}))
                        net_of[wid2] = merged
                        # 覆盖同一段几何的既有 net 条目 -> 多值（nets 输出用）
                        for n in sheet["nets"]:
                            if not n.get("net"):
                                continue
                            nt = net_tokens(n["net"])
                            if nm in nt:
                                continue
                            npts = {(round(px, 1), round(py, 1))
                                    for px, py in (n.get("points") or [])}
                            if npts & set(spts):
                                n["net"] = NET_SEP.join(
                                    sorted(set(nt) | {nm}))
                        for spt in spts:
                            endp[spt] = merged
                        continue
                    net_of[wid2] = nm
                    sheet["nets"].append({"net": nm, "points": sorted(spts)})
                    for spt in spts:
                        endp[spt] = nm
        have = set()
        for n in sheet["nets"]:
            have.update((round(px, 1), round(py, 1)) for px, py in n["points"])
        by_net = {}
        for (des, cid), plist in comp_pins.items():
            nm = port_nets.get(cid)
            if not nm:
                continue
            for p in plist:
                if p.get("no_connect"):
                    continue
                pt = (round(p["x"], 1), round(p["y"], 1))
                if pt in have or endp.get(pt) is not None:
                    continue
                by_net.setdefault(nm, set()).add(pt)
        for nm, pts in by_net.items():
            sheet["nets"].append({"net": nm, "points": sorted(pts)})
            for pt in pts:
                endp[pt] = nm
                pt_wires.setdefault(pt, set())
    return comp_pins, wires, pt_wires, endp


def cmd_pinmap(db, args):
    """精确引脚网络表：对指定页，用 实例坐标+PIN相对坐标+旋转 精确匹配 WIRE
    端点网络名（100% 可靠，无几何近似）。每个元件输出 引脚名->网络名。
    对网络名为空的引脚，输出 same_wire 关联（同一 WIRE 记录端点上的其他
    引脚，**含同器件内短接/堆叠引脚**），用于识别串阻/耦合/晶体管间接连接
    （如 LED->R->+5V，或 ADN8834 数字 PID 的 IN2N–OUT2 短接）。
    --designator 只输出指定元件；--schematic 指定板名解决同名页。"""
    page = resolve_page(db, args.page, args.schematic, args.json)
    if page is None:
        out(f"未找到页: {args.page}" + (f" (schematic={args.schematic})" if args.schematic else ""))
        sys.exit(2)
    sheet = parse_sheet(db, page)
    if sheet is None:
        out(f"未找到页: {args.page}")
        sys.exit(2)
    comp_pins, wires, pt_wires, endp = _collect_pinmap_data(
        db, sheet, page)
    dev = db.device_map()

    # 预建点→引脚与导线→端点哈希索引，将 peers/wire_peers 从 O(P^2+P*W)
    # 降为 O(P+W)（FPGA 大页含数百引脚+数百 PORT 时收益显著，结果逐字节一致）。
    real_only = bool(getattr(args, "real_only", False))
    synth_types = (18, 19, 22)
    pt_to_pins = {}
    for (odes, _ocid), plist in comp_pins.items():
        for op in plist:
            op_st = op.get("sym_type")
            is_synth = op_st in synth_types
            tag = f"{odes}.{op.get('key') or op['pin']}"
            ent = (op, tag, is_synth)
            pt1 = (round(op["x"], 1), round(op["y"], 1))
            pt_to_pins.setdefault(pt1, []).append(ent)
            if op.get("x2") is not None:
                pt2 = (round(op["x2"], 1), round(op["y2"], 1))
                if pt2 != pt1:
                    pt_to_pins.setdefault(pt2, []).append(ent)
    wid_to_pts = {}
    for wid, segs in wires:
        pts = wid_to_pts.setdefault(wid, set())
        for x1, y1, x2, y2 in _norm_segs(segs):
            pts.add((round(x1, 1), round(y1, 1)))
            pts.add((round(x2, 1), round(y2, 1)))

    # 每个引脚 -> 最近 WIRE 端点（容差2）-> net + 同 wire 的其他引脚
    rows = []
    for c in sheet["components"]:
        des = _synth_designator(db, c)
        if not des:
            continue
        if args.designator and des != args.designator.upper():
            continue
        key = (des, c["cid"])
        if key not in comp_pins:
            continue
        sym_t = comp_pins[key][0].get("sym_type") if comp_pins[key] else None
        # --real-only 仅过滤输出层（comp_pins 完整保留供 resolve_nets_by_domain）
        if real_only and (not c.get("designator") or sym_t in synth_types):
            continue
        pinmap = []
        for p in comp_pins[key]:
            ax, ay = p["x"], p["y"]
            pt = (round(ax, 1), round(ay, 1))
            net = None
            hit_pt = None
            hit_wires = set()
            wids = pt_wires.get(pt)
            if wids:
                hit_pt = pt
                hit_wires |= wids
                net = endp.get(pt) or None
            # V3 符号 root 未命中时用电端点 tip 候选（x2/y2）再查
            if not hit_pt and p.get("x2") is not None:
                pt2 = (round(p["x2"], 1), round(p["y2"], 1))
                wids2 = pt_wires.get(pt2)
                if wids2:
                    pt = pt2
                    hit_pt = pt2
                    hit_wires |= wids2
                    net = endp.get(pt2) or None
            # 同物理连接点的其他引脚 + 同 WIRE 记录的其他端点引脚。
            # 只排除“本引脚自身”（op is p）；不能按 designator 整器件排除：
            # 同器件内引脚短接（如 ADN8834 数字 PID 的 IN2N–OUT2、堆叠的
            # PGND/EP 引脚）与多单元符号（AD7175 的 U600 多个 part 共用位号）
            # 都是真实连接，按 designator 排除会把它们显示成悬空。
            peers = set()
            wire_peers = set()
            if hit_pt:
                for op, tag, is_synth in pt_to_pins.get(hit_pt, ()):
                    if op is p or (real_only and is_synth):
                        continue
                    peers.add(tag)
            if hit_wires:
                wire_pts = set()
                for wid in hit_wires:
                    wire_pts.update(wid_to_pts.get(wid, ()))
                for wpt in wire_pts:
                    for op, tag, is_synth in pt_to_pins.get(wpt, ()):
                        if op is p or (real_only and is_synth):
                            continue
                        if tag not in peers:
                            wire_peers.add(tag)
            pinmap.append({
                "pin": p.get("key") or p["pin"], "number": p["number"],
                "net": net_disp(net),
                "nets": net_tokens(net),
                "not_connected": bool(p.get("no_connect")),
                "pin_type": p.get("pin_type"),
                "peers": sorted(peers),
                "wire_peers": sorted(wire_peers)})
        pinmap.sort(key=lambda x: natkey(x["number"] or ""))
        rows.append({"designator": des, "symbol": _display_title(c, dev),
                     "symbol_type": sym_t, "dnp": _is_unpopulated(c),
                     "pins": pinmap})
    # 连通域网络名解析：为 net 为空的引脚推断网络名（走线拓扑，无启发式噪声）。
    # 默认**跨页**合并别名，并标注该网络出现在哪些页（同一根线跨页很常见）；
    # --no-global 退回只在当前页合并（大工程提速用）。
    if not args.no_domain:
        dom = resolve_nets_by_domain(db, sheet, comp_pins, wires, pt_wires, endp)
        ctx = (None if getattr(args, "no_global", False)
               else _global_context(db, board=_page_board(db, page)))
        for row in rows:
            for pm in row["pins"]:
                key = (row["designator"], pm["pin"])
                local = ([] if pm["not_connected"]
                         else net_tokens(dom.get(key, "")))
                if ctx:
                    (root_of, groups, _m, pages_by_root,
                     counts, _cn) = ctx
                    roots = {root_of.get(x, x) for x in local}
                    names = sorted({y for r in roots
                                    for y in groups.get(r, [r])})
                    pages = sorted({p for r in roots
                                    for p in pages_by_root.get(r, set())})
                else:
                    names, pages = local, []
                pm["resolved_nets"] = names
                if len(names) > 1:
                    pm["aliases"] = names
                if pages:
                    pm["net_sheets"] = pages
                if pm["not_connected"]:
                    continue
                if not pm["net"]:
                    n = dom.get(key, "")
                    if n:
                        pm["net"] = net_disp(n)
                        pm["nets"] = net_tokens(n)
                        pm["net_inferred"] = True
    if not args.json:
        for row in rows:
            dtag = " [DNP]" if row.get("dnp") else ""
            out(f"== {row['designator']} ({row['symbol']}){dtag} ==")
            for pm in row["pins"]:
                peer = f"  <- {','.join(pm['peers'])}" if pm["peers"] else ""
                wp = f"  [wire: {','.join(pm['wire_peers'])}]" if pm["wire_peers"] else ""
                tag = "*" if pm.get("net_inferred") else ""
                nc = " [X]" if pm["not_connected"] else ""
                names = pm.get("aliases") or net_tokens(pm.get("net"))
                disp = net_names_label(names) if names else ""
                al = ""
                pgs = pm.get("net_sheets") or []
                if len(pgs) > 4:
                    pg = (f"  [跨页: {', '.join(pgs[:4])} …(+{len(pgs) - 4})]")
                elif len(pgs) > 1:
                    pg = f"  [跨页: {', '.join(pgs)}]"
                else:
                    pg = ""
                number = str(pm["number"]) if pm["number"] is not None else "?"
                out(f"  {pm['pin']:12s} (#{number:>3})  {disp or '(未命名)'}"
                    f"{tag}{nc}{al}{pg}{peer}{wp}")
    if args.json:
        outj(rows)


def cmd_tree(db, args):
    """工程层级树：工程 → 板 → {原理图(页), PCB} + 游离实体。
    对应立创EDA 工程面板语义；--json 输出 hierarchy 结构。
    工程内部名称（title）仅 .epro2/新版 .eprj2 提供，其余格式靠文件名。"""
    h = db.hierarchy()
    if args.json:
        h["file"] = str(db.path)
        outj(h)
        return
    pt = h.get("project_title")
    if pt and pt != h["project"]:
        out(f"工程: {pt}（文件: {h['project']}）")
    else:
        out(f"工程: {h['project']}（内部无独立工程名，以文件名为准）")
    for b in h["boards"]:
        out(f"├─ 板: {b['title']}")
        sl = b["schematics"]
        for i, s in enumerate(sl):
            pages = ", ".join(p["title"] for p in s["pages"])
            last_sch = (i == len(sl) - 1) and not b["pcbs"]
            pre = "│   └─ " if last_sch else "│   ├─ "
            out(f"{pre}原理图: {s['title']}（{len(s['pages'])} 页: {pages}）")
        for j, p in enumerate(b["pcbs"]):
            last = j == len(b["pcbs"]) - 1
            out(f"│   {'└─ ' if last else '├─ '}PCB: {p['title']}")
    fr = h["free"]
    items = ([("原理图", s["title"],
               f"（{len(s['pages'])} 页）" if s["pages"] else "")
              for s in fr["schematics"]]
             + [("PCB", p["title"], "") for p in fr["pcbs"]])
    if items:
        out("└─ 游离（未归属板）:")
        for kind, title, extra in items:
            out(f"    {kind}: {title}{extra}")


def cmd_texts(db, args):
    """页内文本注释（TEXT 记录）：设计意图/调试备注/网络说明。
    审查原理图时必须阅读——注释常含关键设计意图（如"OE接VCC或者悬空使能"）。
    --json 输出 [{id,x,y,rot,text}]。"""
    page = resolve_page(db, args.sheet, getattr(args, "schematic", None), args.json)
    if page is None:
        out(f"未找到页: {args.sheet}")
        sys.exit(2)
    sheet = parse_sheet(db, page)
    if sheet is None:
        out(f"未找到页: {args.sheet}")
        sys.exit(2)
    texts = sheet.get("texts", [])
    rows = [{"id": t["id"], "x": t["x"], "y": t["y"],
             "rot": t["rot"], "text": t["text"]} for t in texts]
    if args.json:
        outj(rows)
        return
    if not rows:
        out("(无文本注释)")
        return
    for t in rows:
        pos = f"({t['x']},{t['y']})"
        out(f"  {pos:16s} {t['text']}")


def cmd_nets(db, args):
    """页内网络连接：网络名 -> 归属元件（连通域精确方案，与 pinmap 同源）。"""
    page = resolve_page(db, args.sheet, getattr(args, "schematic", None), args.json)
    if page is None:
        out(f"未找到页: {args.sheet}")
        sys.exit(2)
    sheet = parse_sheet(db, page)
    if sheet is None:
        out(f"未找到页: {args.sheet}")
        sys.exit(2)
    pinc = _collect_pinmap_data(db, sheet, page)
    if pinc is None:
        out(f"未找到页: {args.sheet}")
        sys.exit(2)
    comp_pins, wires, pt_wires, endp = pinc
    dom = resolve_nets_by_domain(db, sheet, comp_pins, wires, pt_wires, endp)
    # 同一物理网络的多个名字先做别名闭包，输出按"网络组"聚合（不再重复成多行）。
    # 默认**全局**（跨页）闭包，与 pinmap/netlist/netfind 一致；--no-global 退回按页。
    if getattr(args, "no_global", False):
        root_of, groups = build_alias_groups(
            list(dom.values()) + [n["net"] for n in sheet["nets"] if n.get("net")])
        pages_by_root = {}
        counts = {}
        for (des, pin), net in dom.items():
            for tok in net_tokens(net):
                counts[tok] = counts.get(tok, 0) + 1
    else:
        (root_of, groups, _members, pages_by_root,
         counts, _cn) = _global_context(db, board=_page_board(db, page))
    # 网络 -> 元件（designator 去重合并）
    net_comps = {}
    for (des, pin), net in dom.items():
        if not net:
            continue
        for tok in net_tokens(net):
            net_comps.setdefault(tok, set()).add(des)
    # 网络 -> 端点坐标（按别名组合并）
    net_pts = {}
    for n in sheet["nets"]:
        if n["net"]:
            for tok in net_tokens(n["net"]):
                for px, py in n["points"]:
                    net_pts.setdefault(root_of.get(tok, tok), set()).add((px, py))
    comps_by_root = {}
    for tok, comps in net_comps.items():
        comps_by_root.setdefault(root_of.get(tok, tok), set()).update(comps)
    rows = []
    for root, comps in comps_by_root.items():
        names = groups.get(root, [root])
        net = pick_primary_name(names, counts)
        pts = " ".join(f"({x},{y})" for x, y in sorted(net_pts.get(root, []))[:8])
        row = {"net": net, "components": sorted(comps),
               "points": sorted(net_pts.get(root, []))}
        if len(names) > 1:
            row["aliases"] = names
        pgs = sorted(pages_by_root.get(root, set()))
        if pgs:
            row["net_sheets"] = pgs
        rows.append(row)
        if not args.json:
            label = net_names_label(names)
            if len(pgs) > 3:
                label += f" [跨页: {', '.join(pgs[:3])} …(+{len(pgs) - 3})]"
            elif len(pgs) > 1:
                label += f" [跨页: {', '.join(pgs)}]"
            out(f"{label:20s} <- {','.join(sorted(comps)):24s} {pts}")
    rows.sort(key=lambda r: r["net"])
    if args.json:
        outj(rows)


def cmd_pins(db, args):
    """引脚级网络表：designator.pin -> 网络（连通域精确方案，与 pinmap 同源）。
    输出设计符、引脚、网络、推断标记；网络为空时给出 wire 关联引脚。"""
    page = resolve_page(db, args.sheet, getattr(args, "schematic", None), args.json)
    if page is None:
        out(f"未找到页: {args.sheet}")
        sys.exit(2)
    sheet = parse_sheet(db, page)
    if sheet is None:
        out(f"未找到页: {args.sheet}")
        sys.exit(2)
    pinc = _collect_pinmap_data(db, sheet, page)
    if pinc is None:
        out(f"未找到页: {args.sheet}")
        sys.exit(2)
    comp_pins, wires, pt_wires, endp = pinc
    pin_dom = {}
    dom = resolve_nets_by_domain(db, sheet, comp_pins, wires, pt_wires, endp,
                                 domain_out=pin_dom)
    unnamed_dom_members = {}
    for (d_des, d_pin), d_net in dom.items():
        if not d_net:
            did = pin_dom.get((d_des, d_pin))
            if did:
                unnamed_dom_members.setdefault(did, []).append(f"{d_des}.{d_pin}")
    for did in unnamed_dom_members:
        unnamed_dom_members[did] = sorted(set(unnamed_dom_members[did]))
    # 默认全局（跨页）别名，与 netfind/pinmap/netlist 一致；--no-global 退回按页
    if getattr(args, "no_global", False):
        root_of, groups, pages_by_root, counts = {}, {}, {}, {}
        use_global = False
    else:
        (root_of, groups, _members, pages_by_root,
         counts, _cn) = _global_context(db, board=_page_board(db, page))
        use_global = True
    rows = []
    seen = set()
    for (des, pin), net in sorted(dom.items()):
        key = (des, pin, net)
        if key in seen:
            continue
        seen.add(key)
        local = net_tokens(net)
        if use_global:
            roots = {root_of.get(x, x) for x in local}
            names = sorted({y for r in roots for y in groups.get(r, [r])})
            pages = sorted({p for r in roots
                            for p in pages_by_root.get(r, set())})
        else:
            names, pages = local, []
        primary = pick_primary_name(names, counts) if names else ""
        peers = []
        if not names:
            did = pin_dom.get((des, pin))
            if did:
                self_tag = f"{des}.{pin}"
                peers = [m for m in unnamed_dom_members.get(did, []) if m != self_tag]
        row = {"designator": des, "pin": pin,
               "net": primary or "", "nets": names}
        if len(names) > 1:
            row["aliases"] = names
        if pages:
            row["net_sheets"] = pages
        if peers:
            row["wire_peers"] = peers
        rows.append(row)
        if not args.json:
            label = net_names_label(names) if names else ""
            peer_hint = f"  [同线: {', '.join(peers)}]" if peers else ""
            out(f"{des:10s} {pin:12s} {label or '(未命名)'}{peer_hint}")
    # NO_CONNECT 引脚：不参与连通域，单独列出（标记 X，net 恒为空）
    for (des, cid), plist in sorted(comp_pins.items()):
        for p in plist:
            if not p.get("no_connect"):
                continue
            key = (des, p.get("key") or p["pin"])
            if key in seen:
                continue
            seen.add(key)
            rows.append({"designator": des, "pin": p.get("key") or p["pin"],
                         "net": "", "not_connected": True})
            if not args.json:
                out(f"{des:10s} {p.get('key') or p['pin']:12s} [X] NO_CONNECT")
    if args.json:
        outj(rows)


def is_power_net(name):
    """电源/地网名判定（trace --no-power 用）。通用规则，不绑定具体工程：
    - 含 GND（AGND/DGND/PGND/GND_1...）；
    - 电源族前缀/全名：VCC/VDD/VSS/VBUS/VBAT/VPP/VREF 及其派生
      （AVDD/DVDD/VDDA/VCCA...）；
    - 数值电压式：5V/+3.3V/-15V/24V；
    - 拆分电压式：3V3/D3V3/1V8/+2V5。
    锚定全名匹配，不误伤 3V3_EN 之类使能信号。"""
    u = str(name).upper()
    if "GND" in u:
        return True
    if u in ("VCC", "VDD", "VSS", "VBUS", "VBAT", "VPP", "VREF") or \
            u.startswith(("VCC", "VDD", "VSS", "AVDD", "AVSS", "VDDA",
                          "VSSA", "VCCA", "VCCD", "VBUS", "VBAT")):
        return True
    if re.match(r"^[+-]?\d+(?:\.\d+)?V$", u):
        return True
    if re.match(r"^[+-]?D?\d+V\d+$", u):
        return True
    return False


def _parse_link_side(side):
    """解析 --link 单侧端点：
    - `工程索引:设计符`          -> ("proj", int, None, DES)
    - `工程索引:板名:设计符`      -> ("proj", int, board_name, DES)
    - `板名:设计符`              -> ("board", board_name, None, DES)
    """
    parts = [x.strip() for x in side.strip().split(":")]
    if len(parts) == 2 and parts[0] and re.fullmatch(r"[A-Za-z0-9_]+", parts[1]):
        if parts[0].isdigit():
            return ("proj", int(parts[0]), None, parts[1].upper())
        return ("board", parts[0], None, parts[1].upper())
    if (len(parts) == 3 and parts[0].isdigit() and parts[1]
            and re.fullmatch(r"[A-Za-z0-9_]+", parts[2])):
        return ("proj", int(parts[0]), parts[1], parts[2].upper())
    return None


def _collect_board_bridges(args, len_dbs):
    """解析 --link 里的「板名:设计符」写法（同工程跨板桥）。

    返回 ``(board_bridges, error_msg)``。``board_bridges`` 为
    ``[(board_a, des_a, board_b, des_b)]``；``error_msg`` 非空表示应中止。
    """
    board_bridges = []
    if not getattr(args, "link", None):
        return board_bridges, None
    for spec in args.link:
        if spec.count("<->") != 1:
            return board_bridges, (
                f"--link 格式无效: {spec}\n"
                f"  跨工程:     0:H2<->1:H2 或 0:主板:H2<->1:子板:H2\n"
                f"  同工程跨板: <板名>:H2<-><板名>:H2")
        left_s, right_s = spec.split("<->", 1)
        pl, pr = _parse_link_side(left_s), _parse_link_side(right_s)
        if not pl or not pr:
            return board_bridges, (
                f"--link 格式无效: {spec}\n"
                f"  跨工程:     0:H2<->1:H2 或 0:主板:H2<->1:子板:H2\n"
                f"  同工程跨板: <板名>:H2<-><板名>:H2")
        if pl[0] != pr[0]:
            return board_bridges, f"--link 不能混用工程索引与板名: {spec}"
        if pl[0] == "proj":
            continue                      # 跨工程写法，由 _trace_multi 处理
        board_bridges.append((pl[1], pl[3], pr[1], pr[3]))
    if board_bridges and len_dbs != 1:
        return board_bridges, (
            "--link 板名写法仅用于单个工程（多个 --eprj 时请用 工程索引[:板名]:设计符）")
    return board_bridges, None


def _trace_apply_board_bridges(db, root_of, groups, board_bridges):
    """把 --link 指定的板间**同名网络**打通（仅限两侧连接器所在网络）。

    跨板默认不连通（LCEDA 规则）。只有显式 --link 声明「板A 的 H2 插到
    板B 的 H3」之后，两侧连接器上同名网络才视为连通。

    ``root_of`` 与 ``groups`` 均以 ``(board_key, net_name)`` 为命名空间键，
    因此桥接只合并指定两块板上的交集网络，**绝不污染未参与 --link 的第三块板**。
    兼容所有后端（sheets()[2] 为 uuid 或显示名均可精确匹配）。
    """
    if not board_bridges:
        return 0

    inv = board_inventory(db)
    # 收集 sheets() 实际使用的板键，便于把用户输入的板名映射到规范 board_key
    sheet_sch_keys = set()
    for _u, _t, sch, dt in db.sheets():
        if dt == 1:
            sheet_sch_keys.add(_board_of(db, sch))

    # 小写别名（display / name / uuid）-> (规范 board_key, 显示名)
    known = {}
    avail_disp = []
    for r in inv:
        disp = str(r.get("display") or r.get("name") or r.get("uuid") or "")
        if disp:
            avail_disp.append(disp)
        cand_keys = [str(k) for k in (r.get("uuid"), r.get("display"), r.get("name")) if k]
        canon = next((k for k in cand_keys if k in sheet_sch_keys),
                     cand_keys[0] if cand_keys else "")
        for k in cand_keys:
            known.setdefault(k.lower(), (canon, disp))

    bad = [b for br in board_bridges for b in (br[0], br[2])
           if str(b).lower() not in known]
    if bad:
        out(f"--link 板名不存在: {sorted(set(bad))}\n"
            f"本工程可用板: {sorted(set(avail_disp))}")
        sys.exit(2)

    def conn_nets(bkey, des):
        """该板该设计符所在的所有网络名（裸名）。"""
        got = set()
        for uuid, title, sch, dt in db.sheets():
            if dt != 1:
                continue
            if _board_of(db, sch) != bkey:
                continue
            sh = parse_sheet(db, uuid)
            if sh is None:
                continue
            pinc = _collect_pinmap_data(db, sh, uuid)
            if not pinc:
                continue
            cp, ws, pw, ep = pinc
            dom = resolve_nets_by_domain(db, sh, cp, ws, pw, ep)
            for (d_, pin), net in dom.items():
                if d_.upper() == des:
                    got.update(t for t in net_tokens(net) if t)
        return got

    merged = 0
    for (ba, des_a, bb, des_b) in board_bridges:
        bka, _ = known[str(ba).lower()]
        bkb, _ = known[str(bb).lower()]
        na = conn_nets(bka, des_a)
        nb = conn_nets(bkb, des_b)
        shared = na & nb
        if not shared:
            print(f"[lceda_reader] 警告: --link {ba}:{des_a}<->{bb}:{des_b} "
                  f"两侧没有同名网络（{des_a}:{sorted(na)} / {des_b}:{sorted(nb)}），"
                  f"桥接无效", file=sys.stderr)
            continue
        for nm in sorted(shared):
            ka = (bka, nm)
            kb = (bkb, nm)
            ra = root_of.get(ka, ka)
            rb = root_of.get(kb, kb)
            if ra != rb:
                # 把所有指向 rb 的键整体改指 ra，保证两组完整合并无残留
                for k, v in list(root_of.items()):
                    if v == rb:
                        root_of[k] = ra
                root_of[ka] = ra
                root_of[kb] = ra
                groups[ra] = sorted(
                    set(groups.get(ra, [nm])) | set(groups.pop(rb, [nm])))
                merged += 1
        print(f"[lceda_reader] --link 板桥 {ba}:{des_a} <-> {bb}:{des_b} "
              f"打通 {len(shared)} 个同名网: {sorted(shared)}", file=sys.stderr)
    return merged


def cmd_trace(db_or_dbs, args):
    """链路追踪（BFS）：从指定设计符出发，沿网络展开所有相连元件。

    单工程：跨页归并；跨板默认**不连通**（LCEDA 规则），需要时用
    ``--link "板A:H2<->板B:H3"`` 显式声明连接器桥。
    多工程（--eprj 多次 + --link 连接器对）：跨工程沿连接器桥展开。
    --depth 限制跳数，--no-power 跳过电源网络。"""
    dbs = db_or_dbs if isinstance(db_or_dbs, list) else [db_or_dbs]
    board_bridges, err = _collect_board_bridges(args, len(dbs))
    if err:
        out(err)
        sys.exit(2)
    if len(dbs) == 1:
        db = dbs[0]
        return _trace_one(db, args, 0, {}, board_bridges=board_bridges)
    # 多工程：构建 网络->元件 索引（按工程隔离），--link 指定桥
    return _trace_multi(dbs, args)

def _trace_match_board_bkeys(db, board_arg, sheet_meta):
    """把 trace --board 映射到规范 bkey 集合（兼容 4 种后端）。

    优先匹配含原理图页的 schematic display/name/uuid/bkey（忽略首尾空白、
    不区分大小写），未命中时回退匹配页标题块 @Board Name。
    返回 ``(matched_bkeys, avail_names)``。"""
    sn = db.schem_map()
    avail = sorted({
        (sn.get(sch, ("", ""))[0] or sn.get(sch, ("", ""))[1] or str(bkey))
        for sch, bkey, _ba in sheet_meta if bkey
    })
    ab = (board_arg or "").strip().lower()
    if not ab:
        return None, avail
    by_sch = set()
    for sch, bkey, _ba in sheet_meta:
        disp, name = sn.get(sch, ("", ""))
        cands = [disp, name, str(sch or ""), str(bkey or "")]
        if any((c or "").strip().lower() == ab for c in cands):
            by_sch.add(bkey)
    if by_sch:
        return by_sch, avail
    by_attr = {bkey for _sch, bkey, ba in sheet_meta
               if (ba or "").strip().lower() == ab}
    return by_attr, avail


def _trace_one(db, args, eprj_idx=0, link_map=None, board_bridges=None):
    """单工程链路追踪（按板严格隔离命名空间）。

    ``board_bridges``：``[(board_a, des_a, board_b, des_b)]``，把显式声明的
    板间连接器上的同名网络打通；为空时跨板**绝不连通**（LCEDA 规则）。
    """
    sn = db.schem_map()
    dev = db.device_map()
    real_only = bool(getattr(args, "real_only", False))
    board_arg = getattr(args, "board", None)
    page_doms = []   # [(bkey, uuid, title, dom, pin_dom, real_des_set)]
    sheet_meta = []  # [(sch, bkey, board_attr)]
    des_locs = {}    # designator -> [(title, sch, bkey)]
    for uuid, title, sch, dt in db.sheets():
        if dt != 1:
            continue
        sheet = parse_sheet(db, uuid)
        if sheet is None:
            continue
        # 复用 pinmap 的连通域引脚网络解析
        pinc = _collect_pinmap_data(db, sheet, uuid)
        if pinc is None:
            continue
        comp_pins, wires, pt_wires, endp = pinc
        pin_dom = {}
        dom = resolve_nets_by_domain(db, sheet, comp_pins, wires, pt_wires, endp,
                                     domain_out=pin_dom)
        _bk = _board_of(db, sch)
        bkey = f"?page:{uuid}" if (not sch or sch == "?" or _bk == "?") else _bk
        real_des = {c["designator"].upper()
                    for c in sheet["components"] if c.get("designator")}
        page_doms.append((bkey, uuid, title, dom, pin_dom, real_des))
        sheet_meta.append((sch, bkey, sheet["attrs"].get("@Board Name", "")))
        for c in sheet["components"]:
            if c.get("designator"):
                des_locs.setdefault(c["designator"].upper(),
                                    []).append((title, sch, bkey))
        # CBB 展开后的子元件（如 CBB1.U3）也写入 des_locs，避免以子元件为起点报错
        # 或 BFS 经过子元件时因 des_locs 缺失而断链；排除合成 PORT* 伪位号。
        for (des_k, _pin), _net in dom.items():
            if des_k and "." in des_k:
                du = des_k.upper()
                loc = (title, sch, bkey)
                locs = des_locs.setdefault(du, [])
                if loc not in locs:
                    locs.append(loc)
    # 按板独立建别名闭包，所有网络键均带 (bkey, root) 命名空间，杜绝跨板串网
    by_board = {}
    for bkey, _u, title, dom, _pdom, _rdes in page_doms:
        by_board.setdefault(bkey, []).append((title, dom))
    root_of = {}     # (bkey, tok) -> (bkey, root)
    groups = {}      # (bkey, root) -> [names]
    counts = {}      # tok -> count
    for bkey, bp in by_board.items():
        b_root, b_groups = build_alias_groups(
            v for _t, d in bp for v in d.values())
        for name, root in b_root.items():
            root_of[(bkey, name)] = (bkey, root)
        for root, names in b_groups.items():
            groups[(bkey, root)] = names
        for _t, d in bp:
            for net in d.values():
                for tok in net_tokens(net):
                    counts[tok] = counts.get(tok, 0) + 1
    # 显式声明的板间连接器桥（--link "板A:H2<->板B:H3"）：跨板默认不连通
    _trace_apply_board_bridges(db, root_of, groups, board_bridges or [])
    net_index = {}   # net_key -> {(bkey, title): set(des_upper)}
    for bkey, uuid, title, dom, pin_dom, real_des in page_doms:
        local_doms = {}  # local_key -> set(des_upper)
        for (des, pin), net in dom.items():
            du = des.upper()
            # --real-only 过滤内部合成节点（PORT*/SHORT*），保留真实器件与 CBB 子器件；
            # 连通域与别名闭包已在完整图上算完，此处仅裁剪 BFS/输出节点。
            if real_only and "." not in du and du not in real_des and du.startswith(("PORT", "SHORT")):
                continue
            if not net:
                did = pin_dom.get((des, pin))
                if did:
                    lkey = (bkey, f"__LOCAL__:{uuid}:{did}")
                    local_doms.setdefault(lkey, set()).add(du)
                continue
            for tok in net_tokens(net):
                r = root_of.get((bkey, tok), (bkey, tok))
                net_index.setdefault(r, {}).setdefault(
                    (bkey, title), set()).add(du)
        # 未命名本地连线（同页连通域含 >=2 个不同器件）：纳入 BFS，避免无网络标局部连线断链
        for _li, (lkey, dset) in enumerate(sorted(local_doms.items()), 1):
            if len(dset) >= 2:
                net_index.setdefault(lkey, {})[(bkey, title)] = dset
                groups.setdefault(lkey, [f"(未命名#{_li}@{title})"])

    def _is_local_wire_key(nm):
        return isinstance(nm, tuple) and len(nm) >= 2 and str(nm[1]).startswith("__LOCAL__:")

    matched_bkeys = None
    if board_arg:
        matched_bkeys, avail = _trace_match_board_bkeys(db, board_arg, sheet_meta)
        if not matched_bkeys:
            out(f"--board 未找到板 {board_arg!r}（本工程可用板: {', '.join(avail)}）")
            sys.exit(2)

    start = args.designator.upper()
    if start not in des_locs:
        out(f"未找到 {args.designator}")
        sys.exit(2)
    # BFS 节点以 (bkey, des) 为键，避免不同板同位号（如板A的R1与板B的R1）串跳
    start_nodes = sorted({
        (bkey, start) for _t, _s, bkey in des_locs[start]
        if matched_bkeys is None or bkey in matched_bkeys
    })
    if not start_nodes:
        out(f"板 {board_arg!r} 中未找到 {args.designator}")
        sys.exit(2)
    visited_nodes = set(start_nodes)
    visited_net = set()
    frontier = list(start_nodes)
    hops = {n: 0 for n in start_nodes}
    edges = []   # (net_key, from_des, to_des)

    while frontier:
        cur_b, cur = frontier.pop(0)
        if hops[(cur_b, cur)] >= args.depth:
            continue
        cur_nets = set()
        for sheet_title, _sch, bkey in des_locs.get(cur, []):
            if bkey != cur_b:
                continue
            for nm, e in net_index.items():
                if (bkey, sheet_title) in e and cur in e[(bkey, sheet_title)]:
                    cur_nets.add(nm)
        for nm in sorted(cur_nets):
            if nm in visited_net:
                continue
            if (args.no_power and not _is_local_wire_key(nm)
                    and any(is_power_net(t)
                            for t in groups.get(nm, [nm[1]]))):
                continue
            visited_net.add(nm)
            for (nb, _sheet_title), des_set in net_index[nm].items():
                for nxt in sorted(des_set):
                    node = (nb, nxt.upper())
                    if node in visited_nodes:
                        continue
                    visited_nodes.add(node)
                    hops[node] = hops[(cur_b, cur)] + 1
                    edges.append((nm, cur, nxt.upper()))
                    frontier.append(node)

    def _label(r):
        return pick_primary_name(groups.get(r, [r[1]]), counts)

    def _names(r):
        return net_names_label(groups.get(r, [r[1]]))

    # 汇总到达元件（若同位号在多板命中取最小跳数，并记录实际到达的板集合）
    des_min_hop = {}
    reached_boards = {}
    for (b, d), h in hops.items():
        reached_boards.setdefault(d, set()).add(b)
        if d not in des_min_hop or h < des_min_hop[d]:
            des_min_hop[d] = h
    rows = [{"designator": d,
             "hops": des_min_hop[d],
             "nets": sorted({_label(nm) for nm, f, t in edges
                             if t == d or f == d})}
            for d in sorted(des_min_hop, key=lambda x: (des_min_hop[x], x))]
    if args.json:
        outj({"start": start, "edges": [
            {"net": _label(nm), "from": f, "to": t} for nm, f, t in edges],
            "designators": rows})
        return
    out(f"== {args.designator} 链路追踪 (BFS, 最大{args.depth}跳) ==")
    for nm, f, t in edges:
        out(f"  [{_names(nm)}] {f} -> {t}")
    out("== 到达的元件 ==")
    for r in rows:
        rb = reached_boards.get(r["designator"], set())
        locs = ",".join(f"{s}({sn.get(sch, (sch or '?', sch or '?'))[1]})"
                        for s, sch, b in des_locs.get(r["designator"], [])
                        if b in rb)
        out(f"  跳{r['hops']}  {r['designator']:10s}  {locs}")



def _trace_multi(dbs, args):
    """多工程链路追踪：各工程独立建网络索引（工程内亦按板隔离）；--link 指定连接器对作为跨工程桥。
    --link 格式: 工程索引:设计符<->工程索引:设计符（如 0:H2<->1:H2）。
    未指定 --link 时仅提示，不做跨工程合并（网络名跨工程不自动匹配）。"""
    real_only = bool(getattr(args, "real_only", False))
    board_arg = getattr(args, "board", None)
    # 1) 各工程建索引（按板隔离命名空间）
    per = []   # [{net_index, des_locs, sn, matched_bkeys, avail}]
    for di, db in enumerate(dbs):
        page_doms = []
        sheet_meta = []
        des_locs = {}
        for uuid, title, sch, dt in db.sheets():
            if dt != 1:
                continue
            sheet = parse_sheet(db, uuid)
            if sheet is None:
                continue
            pinc = _collect_pinmap_data(db, sheet, uuid)
            if pinc is None:
                continue
            comp_pins, wires, pt_wires, endp = pinc
            pin_dom = {}
            dom = resolve_nets_by_domain(db, sheet, comp_pins, wires, pt_wires, endp,
                                         domain_out=pin_dom)
            _bk = _board_of(db, sch)
            bkey = f"?page:{uuid}" if (not sch or sch == "?" or _bk == "?") else _bk
            real_des = {c["designator"].upper()
                        for c in sheet["components"] if c.get("designator")}
            page_doms.append((bkey, uuid, title, dom, pin_dom, real_des))
            sheet_meta.append((sch, bkey, sheet["attrs"].get("@Board Name", "")))
            for c in sheet["components"]:
                if c.get("designator"):
                    des_locs.setdefault(c["designator"].upper(), []).append((title, sch, bkey))
            for (des_k, _pin), _net in dom.items():
                if des_k and "." in des_k:
                    du = des_k.upper()
                    loc = (title, sch, bkey)
                    locs = des_locs.setdefault(du, [])
                    if loc not in locs:
                        locs.append(loc)
        by_board = {}
        for bkey, _u, title, dom, _pdom, _rdes in page_doms:
            by_board.setdefault(bkey, []).append((title, dom))
        root_of, groups, counts = {}, {}, {}
        for bkey, bp in by_board.items():
            b_root, b_groups = build_alias_groups(
                v for _t, d in bp for v in d.values())
            for name, root in b_root.items():
                root_of[(bkey, name)] = (bkey, root)
            for root, names in b_groups.items():
                groups[(bkey, root)] = names
            for _t, d in bp:
                for net in d.values():
                    for tok in net_tokens(net):
                        counts[tok] = counts.get(tok, 0) + 1
        net_index = {}
        for bkey, uuid, title, dom, pin_dom, real_des in page_doms:
            local_doms = {}
            for (des, pin), net in dom.items():
                du = des.upper()
                if real_only and "." not in du and du not in real_des and du.startswith(("PORT", "SHORT")):
                    continue
                if not net:
                    did = pin_dom.get((des, pin))
                    if did:
                        lkey = (bkey, f"__LOCAL__:{uuid}:{did}")
                        local_doms.setdefault(lkey, set()).add(du)
                    continue
                for tok in net_tokens(net):
                    r = root_of.get((bkey, tok), (bkey, tok))
                    net_index.setdefault(r, {}).setdefault(
                        (bkey, title), set()).add(du)
            for _li, (lkey, dset) in enumerate(sorted(local_doms.items()), 1):
                if len(dset) >= 2:
                    net_index.setdefault(lkey, {})[(bkey, title)] = dset
                    groups.setdefault(lkey, [f"(未命名#{_li}@{title})"])
        mb, avail = _trace_match_board_bkeys(db, board_arg, sheet_meta)
        per.append({"net_index": net_index, "des_locs": des_locs,
                    "sn": db.schem_map(), "groups": groups,
                    "counts": counts, "matched_bkeys": mb, "avail": avail})

    # 2) --link 解析连接器对。三种写法：
    #      「工程索引:设计符 <-> 工程索引:设计符」             跨工程（向后兼容）
    #      「工程索引:板名:设计符 <-> 工程索引:板名:设计符」   跨工程指定板（两端可混用）
    #      「板名:设计符     <-> 板名:设计符」                 同工程跨板
    #    以「首段是纯数字」区分跨工程 vs 同工程跨板。
    bridges = []        # (di_a, board_a_or_None, des_a, di_b, board_b_or_None, des_b)
    board_bridges = []  # (board_a, des_a, board_b, des_b)
    def _sn_names(sn, key):
        v = sn.get(key)
        if isinstance(v, (tuple, list)):
            return [str(x) for x in v if x]
        return [str(v)] if v else []

    def _match_board(pi, board_spec, sch, bkey):
        if not board_spec:
            return True
        bs = board_spec.lower()
        sn = per[pi]["sn"]
        cands = [str(bkey), str(sch)] + _sn_names(sn, sch) + _sn_names(sn, bkey)
        return any(c.lower() == bs for c in cands if c)

    if args.link:
        for spec in args.link:
            if spec.count("<->") != 1:
                out(f"--link 格式无效: {spec}\n"
                    f"  跨工程: 0:H2<->1:H2 或 0:主板:H2<->1:子板:H2\n"
                    f"  同工程跨板: <板名>:H2<-><板名>:H2")
                sys.exit(2)
            left_s, right_s = spec.split("<->", 1)
            pl, pr = _parse_link_side(left_s), _parse_link_side(right_s)
            if not pl or not pr:
                out(f"--link 格式无效: {spec}\n"
                    f"  跨工程: 0:H2<->1:H2 或 0:主板:H2<->1:子板:H2\n"
                    f"  同工程跨板: <板名>:H2<-><板名>:H2")
                sys.exit(2)
            if pl[0] != pr[0]:
                out(f"--link 不能混用工程索引与板名: {spec}")
                sys.exit(2)
            if pl[0] == "proj":
                di_a, ba, des_a = pl[1], pl[2], pl[3]
                di_b, bb, des_b = pr[1], pr[2], pr[3]
                if di_a >= len(dbs) or di_b >= len(dbs):
                    out(f"--link 工程索引越界: {spec}（本命令共 {len(dbs)} 个工程）")
                    sys.exit(2)
                bridges.append((di_a, ba, des_a, di_b, bb, des_b))
            else:
                board_bridges.append((pl[1], pl[3], pr[1], pr[3]))
        if board_bridges and len(dbs) != 1:
            out("--link 板名写法仅用于单个工程（多个 --eprj 时请用 工程索引[:板名]:设计符）")
            sys.exit(2)

    # 2b) BFS 前静态预校验所有跨工程 --link 端点的板名与连接器存在性（杜绝拼错静默空桥）
    for (di_a, ba, des_a, di_b, bb, des_b) in bridges:
        for pi, b_spec, des in ((di_a, ba, des_a), (di_b, bb, des_b)):
            all_locs = per[pi]["des_locs"].get(des, [])
            sn_p = per[pi]["sn"]
            # 收集该工程所有可用板 (sch, bkey)
            all_boards = sorted({
                (sc, bk) for locs in per[pi]["des_locs"].values()
                for _st, sc, bk in locs
            })
            if b_spec:
                if not any(_match_board(pi, b_spec, sc, bk) for sc, bk in all_boards):
                    avail = sorted({(_sn_names(sn_p, bk) or _sn_names(sn_p, sc) or [bk])[-1]
                                    for sc, bk in all_boards})
                    out(f"--link 工程{pi} 中未找到板 {b_spec!r}（可用板: {', '.join(avail)}）")
                    sys.exit(2)
                matched = [
                    (st, sc, bk) for st, sc, bk in all_locs
                    if _match_board(pi, b_spec, sc, bk)
                ]
                if not matched:
                    out(f"--link 工程{pi} 的板 {b_spec!r} 中未找到器件 {des}")
                    sys.exit(2)
            else:
                if not all_locs:
                    out(f"--link 工程{pi} 中未找到器件 {des}")
                    sys.exit(2)
                hit_boards = sorted({bk for _st, _sc, bk in all_locs})
                if len(hit_boards) > 1:
                    bnames = [(_sn_names(sn_p, b) or [b])[-1] for b in hit_boards]
                    print(
                        f"[lceda_reader] 警告: --link 端点 {pi}:{des} 在工程{pi} 命中多个板 "
                        f"{bnames}；如需精确限定请改用 {pi}:<板名>:{des}",
                        file=sys.stderr,
                    )

    # 3) BFS：节点以 (di, bkey, des) 为键，避免跨工程及同工程跨板串跳
    def gkey(di, bkey, des):
        return (di, bkey, des)

    if board_arg and not any(p["matched_bkeys"] for p in per):
        avail = sorted({a for p in per for a in p["avail"]})
        out(f"--board 未找到板 {board_arg!r}（可用板: {', '.join(avail)}）")
        sys.exit(2)

    start = args.designator.upper()
    start_nodes = sorted({
        gkey(di, bkey, start)
        for di, p in enumerate(per)
        for _t, _s, bkey in p["des_locs"].get(start, [])
        if p["matched_bkeys"] is None or bkey in p["matched_bkeys"]
    })
    if not start_nodes:
        if board_arg:
            out(f"板 {board_arg!r} 中未找到 {args.designator}")
        else:
            out(f"未找到 {args.designator}")
        sys.exit(2)

    visited = set(start_nodes)
    visited_net = set()
    frontier = [(n, 0) for n in start_nodes]
    hops = {n: 0 for n in start_nodes}
    edges = []   # (net, from, to)

    def _is_local_wire_key(nm):
        return isinstance(nm, tuple) and len(nm) >= 2 and str(nm[1]).startswith("__LOCAL__:")

    while frontier:
        (di, cur_b, cur), hop = frontier.pop(0)
        if hop >= args.depth:
            continue
        p = per[di]
        cur_nets = set()
        for sheet_title, _sch, bkey in p["des_locs"].get(cur, []):
            if bkey != cur_b:
                continue
            for nm, e in p["net_index"].items():
                if (bkey, sheet_title) in e and cur in e[(bkey, sheet_title)]:
                    cur_nets.add(nm)
        for nm in sorted(cur_nets):
            nk = (di, nm)
            if nk in visited_net:
                continue
            if (args.no_power and not _is_local_wire_key(nm)
                    and any(is_power_net(t)
                            for t in p["groups"].get(nm, [nm[1]]))):
                continue
            visited_net.add(nk)
            for (nb, _sheet_title), des_set in p["net_index"][nm].items():
                for nxt in sorted(des_set):
                    k = gkey(di, nb, nxt)
                    if k in visited:
                        continue
                    visited.add(k)
                    hops[k] = hop + 1
                    _lbl = net_names_label(p["groups"].get(nm, [nm[1]]))
                    edges.append((f"工程{di}:{_lbl}", f"{cur}", f"{nxt}"))
                    frontier.append((k, hop + 1))
        # 跨工程桥（双向：当前侧可能是 des_a 或 des_b；板名与存在性已在 BFS 前静态预校验）
        for (di_a, ba, des_a, di_b, bb, des_b) in bridges:
            if di == di_a and cur == des_a:
                src_i, src_b_spec, src_des = di_a, ba, des_a
                dst_i, dst_b_spec, dst_des = di_b, bb, des_b
            elif di == di_b and cur == des_b:
                src_i, src_b_spec, src_des = di_b, bb, des_b
                dst_i, dst_b_spec, dst_des = di_a, ba, des_a
            else:
                continue
            if src_b_spec and not any(
                bkey == cur_b and _match_board(src_i, src_b_spec, _sch, bkey)
                for _st, _sch, bkey in per[src_i]["des_locs"].get(src_des, [])
            ):
                continue
            # 查当前所在板（cur_b）源侧连接器所在网络 -> 桥到目标侧同网络
            b_net = set()
            for sheet_title, _sch, bkey in per[src_i]["des_locs"].get(src_des, []):
                if bkey != cur_b:
                    continue
                for nm, e in per[src_i]["net_index"].items():
                    if _is_local_wire_key(nm):
                        continue
                    if (bkey, sheet_title) in e and src_des in e[(bkey, sheet_title)]:
                        b_net.add(nm)
            dst_locs = [
                (st, sc, bk) for st, sc, bk in per[dst_i]["des_locs"].get(dst_des, [])
                if _match_board(dst_i, dst_b_spec, sc, bk)
            ]
            for nm in b_net:
                src_names = set(per[src_i]["groups"].get(nm, [nm[1]]))
                # 连接器桥只导通同名网络（引脚对齐：TEMP_IN_SCLK<->TEMP_IN_SCLK）；
                # 有别名时按"组内名字有交集"判断。未命名本地线不跨工程桥接。
                for sheet_title, _sch, bkey2 in dst_locs:
                    for nm2, e in per[dst_i]["net_index"].items():
                        if _is_local_wire_key(nm2):
                            continue
                        if not (set(per[dst_i]["groups"].get(nm2, [nm2[1]]))
                                & src_names):
                            continue
                        if (bkey2, sheet_title) in e and dst_des in e[(bkey2, sheet_title)]:
                            nk = (dst_i, nm2)
                            if nk in visited_net:
                                continue
                            if args.no_power and any(
                                    is_power_net(t)
                                    for t in per[dst_i]["groups"].get(nm2, [nm2[1]])):
                                continue
                            visited_net.add(nk)
                            for (nb2, _st2), ds2 in e.items():
                                for nxt in sorted(ds2):
                                    k = gkey(dst_i, nb2, nxt)
                                    if k in visited:
                                        continue
                                    visited.add(k)
                                    hops[k] = hop + 1
                                    _l1 = net_names_label(
                                        per[src_i]["groups"].get(nm, [nm[1]]))
                                    _l2 = net_names_label(
                                        per[dst_i]["groups"].get(nm2, [nm2[1]]))
                                    edges.append(
                                        (f"桥{_l1}->{_l2}",
                                         f"工程{src_i}:{src_des}", f"{nxt}"))
                                    frontier.append((k, hop + 1))

    des_min_hop = {}
    for (di, _b, d), h in hops.items():
        if (di, d) not in des_min_hop or h < des_min_hop[(di, d)]:
            des_min_hop[(di, d)] = h
    rows = [{"designator": d, "eprj": di, "hops": des_min_hop[(di, d)]}
            for (di, d) in sorted(des_min_hop, key=lambda x: (des_min_hop[x], x[1]))]
    if args.json:
        outj(_multi_json(dbs, rows))
        return
    out(f"== {args.designator} 链路追踪（多工程, 最大{args.depth}跳） ==")
    for nm, f, t in edges:
        out(f"  [{nm}] {f} -> {t}")
    out("== 到达的元件 ==")
    for r in rows:
        out(f"  工程{r['eprj']} 跳{r['hops']}  {r['designator']}")


def cmd_netlist(db, args):
    """跨页网络归并：网络名 -> 出现的页与归属元件（连通域精确方案，按板隔离）。
    同一板内同一物理网络的多个名字（导线 NET / 端口 Name 别名）合并为一行，
    不同板之间互不合并；行内 ``aliases`` 给出该板内全部名字。"""
    sn = db.schem_map()
    by_board = {}
    for uuid, title, sch, dt in db.sheets():
        if dt != 1:
            continue
        sheet = parse_sheet(db, uuid)
        if sheet is None:
            continue
        pinc = _collect_pinmap_data(db, sheet, uuid)
        if pinc is None:
            continue
        comp_pins, wires, pt_wires, endp = pinc
        dom = resolve_nets_by_domain(db, sheet, comp_pins, wires, pt_wires, endp)
        by_board.setdefault(sch, []).append((title, dom))
    multi_board = len(by_board) > 1
    rows = []
    for sch, pages in by_board.items():
        d, _n = sn.get(sch, (sch or "?", sch or "?"))
        counts = {}
        for _t, dom in pages:
            for net in dom.values():
                for tok in net_tokens(net):
                    counts[tok] = counts.get(tok, 0) + 1
        root_of, groups = build_alias_groups(
            v for _t, dom in pages for v in dom.values())
        agg = {}
        for title, dom in pages:
            for (des, pin), net in dom.items():
                if not net:
                    continue
                for tok in net_tokens(net):
                    e = agg.setdefault(root_of.get(tok, tok),
                                      {"sheets": [], "components": []})
                    if title not in e["sheets"]:
                        e["sheets"].append(title)
                    if des not in e["components"]:
                        e["components"].append(des)
        for root, e in agg.items():
            names = groups.get(root, [root])
            net = pick_primary_name(names, counts)
            row = {"net": net, "sheets": e["sheets"],
                   "components": sorted([c or "" for c in e["components"]], key=natkey)}
            if multi_board:
                row["schematic"] = d
            if len(names) > 1:
                row["aliases"] = names
            rows.append(row)
            if not args.json:
                label = net_names_label(names)
                btag = f"[{d}] " if multi_board else ""
                out(f"{btag}{str(label or '(未命名)'):24s}  {','.join(e['sheets']):28s}  "
                    f"{','.join(sorted([c or '' for c in e['components']], key=natkey))}")
    rows.sort(key=lambda r: (r.get("schematic") or "", r["net"] or ""))
    if args.json:
        outj(rows)


def cmd_find(db_or_dbs, args):
    """Designator 反查：定位元件所在页/板及网络（按板隔离别名闭包）。
    支持多工程（--eprj 多次），每条命中带 eprj 索引，json 顶层含 projects 映射。"""
    dbs = db_or_dbs if isinstance(db_or_dbs, list) else [db_or_dbs]
    multi = len(dbs) > 1
    des = args.designator.upper()
    hits = []
    for di, db in enumerate(dbs):
        sn = db.schem_map()
        dev = db.device_map()
        by_board_doms = {}
        for uuid, title, sch, dt in db.sheets():
            if dt != 1:
                continue
            sheet = parse_sheet(db, uuid)
            if sheet is None:
                continue
            pinc = None
            dom = {}
            if not args.raw:
                # 用 pinmap 连通域精确方案（替代旧 BBOX 近似，后者对经串阻/短接
                # 连接的引脚网络归属不全）
                pinc = _collect_pinmap_data(db, sheet, uuid)
                if pinc:
                    comp_pins, wires, pt_wires, endp = pinc
                    dom = resolve_nets_by_domain(db, sheet, comp_pins, wires, pt_wires, endp)
                    by_board_doms.setdefault(sch, []).append((title, dom))
            matched_direct = False
            for c in sheet["components"]:
                if (c.get("designator") or "").upper() == des:
                    matched_direct = True
                    d, n = sn.get(sch, ("?", "?"))
                    fr = _fmt_comp(c, dev)
                    nets = []
                    if not args.raw and pinc:
                        for (dkey, pin), net in dom.items():
                            if dkey.upper() == des and net:
                                nets.append(net)
                    hits.append({"eprj": di, "sheet": title, "schematic": d,
                                 "_sch_key": sch, **fr, "nets": nets})
            if not matched_direct and not args.raw and pinc and "." in des:
                cbb_nets = []
                orig_des = None
                for (dkey, _pin), net in dom.items():
                    if dkey.upper() == des:
                        if orig_des is None:
                            orig_des = dkey
                        if net:
                            cbb_nets.append(net)
                if orig_des is not None:
                    d, _n = sn.get(sch, ("?", "?"))
                    hits.append({"eprj": di, "sheet": title, "schematic": d,
                                 "_sch_key": sch, "designator": orig_des,
                                 "title": "(CBB展开)", "symbol_uuid": None,
                                 "device_uuid": None, "device": "",
                                 "description": "", "value": {},
                                 "cbb_expanded": True, "nets": cbb_nets})
        # 按命中元件所属板分别构建别名闭包与跨页集合（跨板不串网）
        if not args.raw and by_board_doms:
            board_idx = {}
            for h in hits:
                if h.get("eprj") != di:
                    continue
                sk = h.pop("_sch_key", None)
                if sk not in by_board_doms:
                    continue
                if sk not in board_idx:
                    board_idx[sk] = _global_net_index(by_board_doms[sk])
                (root_of, groups, _members, pages_by_root,
                 counts) = board_idx[sk]
                toks = {t for n in h.get("nets") or [] for t in net_tokens(n)}
                roots = {root_of.get(t, t) for t in toks}
                gs = []
                for r in roots:
                    names = groups.get(r, [r])
                    g = {"net": pick_primary_name(names, counts)}
                    if len(names) > 1:
                        g["aliases"] = names
                    pgs = sorted(pages_by_root.get(r, set()))
                    if pgs:
                        g["sheets"] = pgs
                    gs.append(g)
                gs.sort(key=lambda x: x["net"])
                if gs:
                    h["net_groups"] = gs
        else:
            for h in hits:
                h.pop("_sch_key", None)
    if not hits:
        out(f"未找到 {des}")
        sys.exit(2)
    if args.json:
        outj(_multi_json(dbs, hits) if multi else hits)
        return
    for h in hits:
        tag = f"工程{h['eprj']} " if multi else ""
        out(f"{tag}{des}: {h['sheet']} (sch={h['schematic']})  {h['title']}  {h['device']}")
        if h.get("net_groups"):
            out("    nets:")
            for g in h["net_groups"]:
                item = net_names_label(g.get("aliases") or [g["net"]])
                pgs = g.get("sheets") or []
                if len(pgs) > 3:
                    item += f"  [跨页: {', '.join(pgs[:3])} …(+{len(pgs) - 3})]"
                elif len(pgs) > 1:
                    item += f"  [跨页: {', '.join(pgs)}]"
                out(f"      {item}")
        elif h.get("nets"):
            uniq = sorted({t for n in h["nets"] for t in net_tokens(n)})
            out(f"    nets: {','.join(uniq)}")


def cmd_netfind(db_or_dbs, args):
    """全局同网络查询（引脚级）：支持单个或批量网络名 -> 所有页的 (器件, 引脚)。
    与立创EDA"网络高亮"等效——遍历全工程连通域解析（批量时仅建一次全工程
    索引），输出该网络的全部连接点。
    同一物理网络可能有多个名字（导线 NET / 端口 Name 别名）：按板隔离别名组，
    多板同时命中时分板输出各自独立的别名头（绝不跨板混拼别名）；支持 --board 过滤。
    支持多工程（--eprj 多次）：每个工程独立查询，输出标注工程来源，不跨工程合并。
    --json 输出结构化（单网络保持原列表结构；多网络返回 {results, not_found}）。"""
    dbs = db_or_dbs if isinstance(db_or_dbs, list) else [db_or_dbs]
    multi = len(dbs) > 1
    net_queries = list(dict.fromkeys(
        args.net if isinstance(args.net, list) else [args.net]
    ))
    batch = len(net_queries) > 1
    board_arg = getattr(args, "board", None)

    # 每工程只扫描一次全工程连通域，供全部查询网络复用
    per_db = []
    any_board_matched = False
    avail_all = []
    for db in dbs:
        m, matched_ok, avail = _netfind_many_scoped(db, net_queries, board_arg=board_arg)
        per_db.append(m)
        if matched_ok:
            any_board_matched = True
        avail_all.extend(avail)
    if board_arg and not any_board_matched:
        avail_uniq = sorted(set(avail_all))
        out(f"--board 未找到板 {board_arg!r}（可用板: {', '.join(avail_uniq)}）")
        sys.exit(2)

    def _print_rows(di, board_groups):
        tag = f"工程{di} " if multi else ""
        multi_boards = len(board_groups) > 1
        for b_label, names, rows in board_groups:
            btag = f"[{b_label}] " if multi_boards else ""
            out(f"== {tag}{btag}网络 {net_names_label(names)} ({len(rows)} 个连接点" +
                (", 多工程" if multi else "") + ") ==")
            cur = None
            for r in rows:
                key = (r.get("eprj"), r["sheet"], r["schematic"])
                if key != cur:
                    cur = key
                    tag2 = f"工程{r['eprj']} " if r.get("eprj") else ""
                    out(f"  [{tag2}{r['sheet']} (sch={r['schematic']})]")
                _o = r.get("other_side")
                _hint = ""
                if _o:
                    _on = _o.get("net") or "(未命名)"
                    _wp = _o.get("wire_peers") or []
                    _hint = f"  [两脚件·另一脚 {_o['pin']}={_on}"
                    if _wp:
                        _hint += f" 同线: {', '.join(_wp)}"
                    _hint += "]"
                out(f"    {r['designator']}.{r['pin']}{_hint}")

    if not batch:
        q = net_queries[0]
        results = []
        for di, m in enumerate(per_db):
            rows, bgroups = m[q]
            if multi:
                for r in rows:
                    r["eprj"] = di
            results.append((di, bgroups, rows))
        rows_all = [r for _di, _bg, rs in results for r in rs]
        if not rows_all:
            out(f"未找到网络: {q}")
            sys.exit(2)
        if args.json:
            outj(_multi_json(dbs, rows_all) if multi else rows_all)
            return
        for di, bgroups, rows in results:
            if rows:
                _print_rows(di, bgroups)
        return

    # 批量模式：合并多工程结果，保留 not_found 列表；仅全部未命中才返回 2
    by_q = {}
    not_found = []
    any_hit = False
    for q in net_queries:
        q_results = []
        for di, m in enumerate(per_db):
            rows, bgroups = m[q]
            if multi:
                for r in rows:
                    r["eprj"] = di
            q_results.append((di, bgroups, rows))
        q_rows = [r for _di, _bg, rs in q_results for r in rs]
        by_q[q] = (q_results, q_rows)
        if q_rows:
            any_hit = True
        else:
            not_found.append(q)
    if args.json:
        payload = {"results": {q: by_q[q][1] for q in net_queries},
                   "not_found": not_found}
        if multi:
            payload = {"projects": [str(db.path) for db in dbs], **payload}
        outj(payload)
        if not any_hit:
            sys.exit(2)
        return
    if not any_hit:
        out(f"未找到网络: {', '.join(net_queries)}")
        sys.exit(2)
    for q in net_queries:
        q_results, q_rows = by_q[q]
        if not q_rows:
            out(f"未找到网络: {q}")
            continue
        for di, bgroups, rows in q_results:
            if rows:
                _print_rows(di, bgroups)


def _netfind_many_scoped(db, net_names, board_arg=None):
    """单工程批量网络查询（按板隔离别名闭包，可选 --board 过滤）。
    返回 ``(out_map, board_matched, avail_boards)``，其中
    ``out_map[net_name] = (all_rows, [(board_label, names, board_rows), ...])``。"""
    sn = db.schem_map()
    pages = []          # [(bkey, sch_key, title, d, dom, comp_pins, wires, pt_wires)]
    sheet_meta = []     # [(sch, bkey, board_attr)]
    for uuid, title, sch, dt in db.sheets():
        if dt != 1:
            continue
        sheet = parse_sheet(db, uuid)
        if sheet is None:
            continue
        _bk = _board_of(db, sch)
        bkey = f"?page:{uuid}" if (not sch or sch == "?" or _bk == "?") else _bk
        sheet_meta.append((sch, bkey, sheet["attrs"].get("@Board Name", "")))
        pinc = _collect_pinmap_data(db, sheet, uuid)
        if pinc is None:
            continue
        comp_pins, wires, pt_wires, endp = pinc
        dom = resolve_nets_by_domain(db, sheet, comp_pins, wires, pt_wires, endp)
        d, _n = sn.get(sch, (sch or "?", sch or "?"))
        pages.append((bkey, sch, title, d, dom, comp_pins, wires, pt_wires))

    matched_bkeys, avail = _trace_match_board_bkeys(db, board_arg, sheet_meta)
    if board_arg and not matched_bkeys:
        return {q: ([], []) for q in net_names}, False, avail

    by_board = {}       # sch_key -> [page_idx, ...]
    board_labels = {}   # sch_key -> display label
    for idx, (bkey, sch, _t, d, _dom, _cp, _ws, _pw) in enumerate(pages):
        if matched_bkeys is not None and bkey not in matched_bkeys:
            continue
        by_board.setdefault(sch, []).append(idx)
        if sch not in board_labels:
            board_labels[sch] = d

    # 每块板独立构建别名闭包（跨板绝不传递合并）
    board_alias = {}    # sch_key -> (root_of, groups, upper_root)
    for sch, idxs in by_board.items():
        b_root, b_groups = build_alias_groups(
            v for i in idxs for v in pages[i][4].values())
        b_upper = {name.upper(): root for name, root in b_root.items()}
        board_alias[sch] = (b_root, b_groups, b_upper)

    # 预建每页位号引脚表（多网络查询共享）
    page_pmaps = []
    for _bk, _sch, title, d, dom, cp, ws, pw in pages:
        pmap = {}
        for (des, _cid), plist in cp.items():
            pmap.setdefault(des, []).extend(
                (p.get("key") or p["pin"],
                 dom.get((des, p.get("key") or p["pin"]), ""), p)
                for p in plist)
        page_pmaps.append(pmap)

    out_map = {}
    for net_name in net_names:
        q_up = net_name.upper()
        all_rows = []
        board_groups = []
        for sch, idxs in by_board.items():
            root_of, groups, upper_root = board_alias[sch]
            hit_root = upper_root.get(q_up)
            if hit_root is None:
                continue
            names = groups.get(hit_root, [])
            b_rows = []
            for idx in idxs:
                _bk, _s, title, d, dom, cp, ws, pw = pages[idx]
                matched = []
                for (des, pin), net in dom.items():
                    if not net:
                        continue
                    if any(root_of.get(t, t) == hit_root
                           for t in net_tokens(net)):
                        matched.append((des, pin))
                if not matched:
                    continue
                pmap = page_pmaps[idx]
                for des, pin in sorted(matched, key=lambda x: (x[0], str(x[1]))):
                    r = {"sheet": title, "schematic": d,
                         "designator": des, "pin": pin}
                    if len(names) > 1:
                        r["aliases"] = names
                    plist = pmap.get(des) or []
                    _pre = re.match(r"^[A-Z]+", des.upper())
                    _prefix = _pre.group(0) if _pre else ""
                    # 只对"串联类"两脚件提示（电阻/电感/磁珠/短接/二极管等）；
                    # 电容多为去耦，另一脚是 GND，提示只会造成噪声。
                    if len(plist) == 2 and _prefix != "C":
                        other = next((x for x in plist if x[0] != pin), None)
                        if other:
                            opin, onet, pobj = other
                            same_net = bool(onet) and any(
                                root_of.get(t, t) == hit_root
                                for t in net_tokens(onet))
                            if not same_net:
                                o = {"pin": opin,
                                     "net": net_disp(onet) if onet else ""}
                                peers = _wire_peers_for_pin(pobj, cp, ws, pw) \
                                    if not onet else []
                                if peers:
                                    o["wire_peers"] = peers
                                r["other_side"] = o
                    b_rows.append(r)
            if b_rows:
                all_rows.extend(b_rows)
                board_groups.append((board_labels.get(sch, str(sch)), sorted(names), b_rows))
        out_map[net_name] = (all_rows, board_groups)
    return out_map, True, avail


def _netfind_many(db, net_names):
    """兼容接口：返回 ``{net_name: (rows, alias_names)}``。"""
    m, _ok, _avail = _netfind_many_scoped(db, net_names, board_arg=None)
    return {
        q: (rows, sorted({n for _bl, ns, _br in bg for n in ns}))
        for q, (rows, bg) in m.items()
    }


def _netfind_one(db, net_name):
    """单工程单网络查询（保留兼容接口）。"""
    return _netfind_many(db, [net_name])[net_name]


def cmd_link_check(dbs, args):
    """多工程连接器对核对：对每对工程，找出网络名逐 pin 一致的连接器候选。"""
    if not isinstance(dbs, list) or len(dbs) < 2:
        out("link-check 需至少两个工程（--eprj 多次）")
        return
    results = []
    for i in range(len(dbs)):
        for j in range(i + 1, len(dbs)):
            pairs = _conn_pairs(dbs[i], dbs[j])
            for (des_a, des_b, common, diff, total) in pairs:
                results.append({
                    "eprj_a": i, "eprj_b": j,
                    "connector_a": des_a, "connector_b": des_b,
                    "pin_common": common, "pin_diff": diff, "pin_total": total,
                })
    if not results:
        out("未找到网络名逐 pin 一致的连接器对")
        sys.exit(2)
    if args.json:
        outj(_multi_json(dbs, results))
        return
    out("== 连接器对候选（网络名逐 pin 一致） ==")
    for r in results:
        status = "一致" if r["pin_diff"] == 0 else f"有{r['pin_diff']}差异"
        out(f"  工程{r['eprj_a']} {r['connector_a']} <-> 工程{r['eprj_b']} {r['connector_b']}: "
            f"{r['pin_common']}/{r['pin_total']} pin 网络一致 ({status})")


def _conn_pairs(db_a, db_b):
    """两工程间连接器网络映射对比，返回候选 (des_a, des_b, common, diff, total)。"""
    def conn_nets(db):
        """收集全工程连接器的网络映射。候选判定（仅产候选，最终靠网络名
        逐 pin 一致度确认）：
        - 位号前缀 H/J/P/CN/CON/XS；或器件描述含连接器关键词
          （插针/排针/排母/端子/座/header/connector——覆盖 RF1/USBC1 等
          非常规前缀）；
        - 排除合成位号 PORT*/SHORT*（NetFlag/NetPort/短接符，非物理连接器，
          否则会灌入数万假候选对）；
        - 排除 NetFlag 风格引脚名（Pin1）。"""
        res = {}
        for uuid, title, sch, dt in db.sheets():
            if dt != 1:
                continue
            sheet = parse_sheet(db, uuid)
            if sheet is None:
                continue
            pinc = _collect_pinmap_data(db, sheet, uuid)
            if pinc is None:
                continue
            comp_pins, wires, pt_wires, endp = pinc
            dom = resolve_nets_by_domain(db, sheet, comp_pins, wires,
                                         pt_wires, endp)
            dmap = db.device_map()
            descs = {}
            for c in sheet["components"]:
                if c.get("designator"):
                    du = c.get("device_uuid") or ""
                    descs[c["designator"]] = \
                        dmap.get(du, ("", "", ""))[2] if du else ""
            for (des, pin), net in dom.items():
                if not des or des.startswith(("PORT", "SHORT")):
                    continue
                if str(pin).lower().startswith("pin"):
                    continue
                is_conn = des[0] in ("H", "J", "P") or \
                    des.startswith(("CN", "CON", "XS")) or \
                    re.search(r"连接器|插针|排针|排母|端子|座|header|connector",
                              descs.get(des, ""), re.I)
                if is_conn and len(pin) <= 3:
                    res.setdefault(des, {}).setdefault(pin, set()).update(net_tokens(net) or [''])
        return res

    na = conn_nets(db_a)
    nb = conn_nets(db_b)
    pairs = []
    for des_a, pins_a in na.items():
        for des_b, pins_b in nb.items():
            # 需同 pin 数（对插连接器 pin 数一致）
            if len(pins_a) != len(pins_b):
                continue
            common = 0
            diff = 0
            total = 0
            for pin in pins_a:
                if pin not in pins_b:
                    continue
                total += 1
                nets_a = pins_a[pin]
                nets_b = pins_b[pin]
                if nets_a == nets_b and nets_a != {""}:
                    common += 1
                else:
                    diff += 1
            if total >= len(pins_a) // 2:
                pairs.append((des_a, des_b, common, diff, total))
    return pairs

def cmd_search(db_or_dbs, args):
    """跨页正则搜索。支持多工程（--eprj 多次），json 顶层含 projects 映射。

    命中 ``Name`` / ``Global Net Name`` 属性时，补充该名字**所在网络**
    （全局别名闭包）与连接点——端口名往往只是排查入口，只看属性行
    无法知道它连了谁。该补充需要一次全工程扫描（代价同 netlist）。
    """
    dbs = db_or_dbs if isinstance(db_or_dbs, list) else [db_or_dbs]
    multi = len(dbs) > 1
    try:
        pat = re.compile(args.pattern, re.I if not args.case else 0)
    except re.error as e:
        out(f"正则无效: {e}")
        return
    rows = []
    for di, db in enumerate(dbs):
        sn = db.schem_map()
        pages = []
        need_ctx = False
        for uuid, title, sch, dt in db.sheets():
            if dt != 1:
                continue
            text = db.sheet_text(uuid)
            if not text:
                continue
            hits = set()
            for ln in text.splitlines():
                if pat.search(ln):
                    hits.add(ln.strip()[:200])
            if not hits:
                continue
            d, n = sn.get(sch, ("?", "?"))
            hits = sorted(hits)
            pages.append((uuid, title, d, sch, hits))
            if not need_ctx and any(_parse_name_attr(h) for h in hits):
                need_ctx = True
        for uuid, title, d, sch, hits in pages:
            hints = []
            if need_ctx:
                (root_of, groups, members_by_root, _pgs, _cnts,
                 cid_names) = _global_context(db, board=sch)
                for h in hits:
                    pr = _parse_name_attr(h)
                    if not pr:
                        continue
                    cid, key, val = pr
                    names = cid_names.get((uuid, cid)) or set()
                    if not names:
                        continue
                    roots = {root_of.get(x, x) for x in names}
                    all_names = sorted({y for r in roots
                                        for y in groups.get(r, [r])})
                    members = sorted({m for r in roots
                                      for m in members_by_root.get(r, set())},
                                     key=natkey)
                    hint = {"attr_key": key, "attr_value": val,
                            "net": pick_primary_name(all_names),
                            "aliases": all_names,
                            "member_count": len(members),
                            "members": members[:50]}
                    if len(members) > 50:
                        hint["members_truncated"] = True
                    if hint not in hints:
                        hints.append(hint)
            row = {"eprj": di, "sheet": title, "schematic": d, "hits": hits}
            if hints:
                row["net_hints"] = hints
            if args.json:
                rows.append(row)
            else:
                tag = f"[工程{di}] " if multi else ""
                out(f"{tag}== {title} (sch={d}) ==")
                for h in hits:
                    out(f"  {h}")
                for hh in hints:
                    shown = ", ".join(hh["members"][:8])
                    extra = (f" …(+{hh['member_count'] - 8})"
                             if hh["member_count"] > 8 else "")
                    al = alias_suffix(hh["aliases"], hh["net"])
                    tail = f": {shown}{extra}" if shown else ""
                    out(f"     → {hh['attr_key']}={hh['attr_value']} "
                        f"所在网络: {hh['net']}{al}"
                        f"（{hh['member_count']} 个连接点）{tail}")
    if args.json:
        outj(_multi_json(dbs, rows) if multi else rows)


def cmd_bom(db, args):
    """按器件归并全工程物料；--board 按板过滤；--json 含结构化 value。
    --bom-only 只保留 Add into BOM=yes 的器件（排除框图符号与 DNP 实例）。
    --board 优先匹配含原理图页的 schematic display_name/name（忽略首尾空白、
    不区分大小写），未命中时回退匹配页标题块 @Board Name。
    CBB 实例（symbol_type=17）自动按实例递归展开内部子器件（位号 ``CBB1.R1``），
    应用 INSTANCE_ATTR 逐实例覆盖（位号/Value/Manufacturer Part/Supplier Part/
    Add into BOM 等），不输出黑盒符号本身；未指定 --board 时排除被引用或
    已识别为 CBB 模板的页，显式指定 --board <模板名> 时仍可单独查看模板 BOM。"""
    dev = db.device_map()
    sn = db.schem_map()
    bom = {}
    ab = (args.board or "").strip().lower()
    sheets = [s for s in db.sheets() if s[3] == 1]
    active_sch = {s[2] for s in sheets}
    sheet_info = {u: (t, sch) for u, t, sch, _dt in sheets}
    # 仅在含原理图页的 schematic 中判定原理图名命中，避免空壳 schematic 阻断
    # @Board Name 回退，同时避免跨板复制页残留旧标题块导致本板漏页或串入它板页。
    match_by_sch = bool(ab) and any(
        ab == (sn.get(sch, ("", ""))[0] or "").strip().lower()
        or ab == (sn.get(sch, ("", ""))[1] or "").strip().lower()
        for sch in active_sch
    )

    parsed_sheets = {}
    for uuid, _title, _sch, _dt in sheets:
        parsed_sheets[uuid] = parse_sheet(db, uuid)

    # 惰性初始化 CBB 索引：无 CBB 特征的工程零额外开销
    cbb_ctx = {"init": False, "sig": None, "inst_map": None, "sym_boards": None}

    def _ensure_cbb_ctx():
        if not cbb_ctx["init"]:
            cbb_ctx["sig"] = _cbb_sig(db)
            cbb_ctx["inst_map"] = (
                db.cbb_instances() if hasattr(db, "cbb_instances") else {}
            )
            cbb_ctx["sym_boards"] = {
                str(v).strip().lower()
                for v in (db.cbb_symbol_board_map() or {}).values() if v
            }
            cbb_ctx["init"] = True

    def _is_cbb_template_sheet(page_uuid):
        """判定某页是否为 CBB 模板页（用于保护第④级端口匹配不误伤普通页，
        以及在全工程 BOM 中排除未被实例引用的孤儿/旧副本 CBB 模板页）。"""
        info = sheet_info.get(page_uuid)
        if not info:
            return False
        title, sch = info
        _ensure_cbb_ctx()
        disp, name = sn.get(sch, ("", ""))
        cands = [disp, name, str(sch or "")]
        if "::" in str(title or ""):
            cands.append(str(title).split("::", 1)[0])
        low_cands = [str(x).strip().lower() for x in cands if x]
        if any(lc in cbb_ctx["sym_boards"] for lc in low_cands):
            return True
        has_ports = page_uuid in cbb_ctx["sig"] and bool(cbb_ctx["sig"][page_uuid][0])
        if has_ports and any(
            lc.startswith("_cbb_") or lc.endswith("_cbb")
            for lc in low_cands
        ):
            return True
        return False

    def _cbb_pin_names(c):
        sym = symbol_of(db, c)
        sp = db.symbol_pins(sym) if sym else None
        if not sp or sp.get("symbol_type") != 17:
            return None
        return {p["name"] for p in (sp.get("pins") or []) if p.get("name")}

    def _resolve_comp_cbb(page_uuid, c, pin_names):
        _ensure_cbb_ctx()
        tmpl, members, mattrs, level = _resolve_cbb_instance(
            db, page_uuid, c.get("designator"), c.get("cid"),
            c.get("symbol_uuid") or symbol_of(db, c),
            pin_names, cbb_ctx["sig"], cbb_ctx["inst_map"])
        # 第④级纯端口名匹配若落到普通非模板页，不得在 BOM 中将其当作 CBB 模板
        # 展开或整页排除（防止正常原理图页器件被改名/剔除）。
        if tmpl and level == 4 and not _is_cbb_template_sheet(tmpl):
            return None, {}, {}, 0
        return tmpl, members, mattrs, level

    # 第一遍：未指定 --board 时，收集被 CBB 实例引用的模板页（递归含嵌套）
    # 以及孤儿/旧副本 CBB 模板页，全工程 BOM 中统一跳过避免重复计数或污染。
    excluded_tmpls = set()
    _MAX_CBB_DEPTH = 16

    def _collect_refs(page_uuid, sheet_obj, depth=0, visited=frozenset()):
        if depth >= _MAX_CBB_DEPTH or not sheet_obj:
            return
        for c in sheet_obj["components"]:
            if not c.get("designator"):
                continue
            pnames = _cbb_pin_names(c)
            if pnames is None:
                continue
            tmpl, _members, _mattrs, _lvl = _resolve_comp_cbb(page_uuid, c, pnames)
            if tmpl and tmpl not in visited:
                excluded_tmpls.add(tmpl)
                t_sheet = parsed_sheets.get(tmpl) or parse_sheet(db, tmpl)
                _collect_refs(tmpl, t_sheet, depth + 1, visited | {tmpl})

    if not ab:
        has_cbb_hint = bool(db.cbb_symbol_board_map()) or any(
            "_cbb" in (sn.get(sch, ("", ""))[0] or "").lower()
            or "_cbb" in (sn.get(sch, ("", ""))[1] or "").lower()
            or "_cbb" in str(title or "").lower()
            for _u, title, sch, _dt in sheets
        )
        for uuid, _title, _sch, _dt in sheets:
            _collect_refs(uuid, parsed_sheets.get(uuid))
        if has_cbb_hint or excluded_tmpls:
            for uuid, _title, _sch, _dt in sheets:
                if _is_cbb_template_sheet(uuid):
                    excluded_tmpls.add(uuid)

    bom = {}
    conflicts = []
    seen_conflicts = set()

    def _add_bom_comp(c, des, title, board, ov=None):
        ov = ov or {}
        c_attrs = c.get("attrs") or {}
        eff_du = ov.get("Device") or c.get("device_uuid") or ""
        # BOM 按 Device uuid 归并（器件真源）；无 Device 属性时退化为
        # Symbol uuid。按 Symbol 归并会把共用符号的不同器件错并成一行。
        base_key = eff_du or c.get("symbol_uuid") or ""
        da = db.device_attrs(eff_du) if eff_du else {}
        eff_add_bom = (
            ov.get("Add into BOM")
            or c_attrs.get("Add into BOM")
            or da.get("Add into BOM")
            or ""
        ).strip()
        eff_add_pcb = (
            ov.get("Convert to PCB")
            or c_attrs.get("Convert to PCB")
            or da.get("Convert to PCB")
            or ""
        ).strip()
        # 官方 BOM 规则以 Add into BOM 为准（例如 Add into BOM=yes 但 Convert to PCB=no
        # 的结构件/线束，或 Value 标 NC 但仍设 Add into BOM=yes 的器件，官方 BOM 均保留）；
        # 若 INSTANCE_ATTR 显式标 dnp=True，或 Add into BOM 缺失时回退 c["dnp"]。
        eff_dnp = bool(ov.get("dnp")) or (
            (eff_add_bom.lower() == "no") if eff_add_bom else bool(c.get("dnp"))
        )
        eff_val_raw = (
            ov.get("Value")
            or c_attrs.get("Value")
            or da.get("Value")
            or ""
        ).strip()
        nc_probe = eff_val_raw if eff_val_raw else (c.get("title") or "")
        eff_nc = _is_nc_marked(nc_probe)
        excluded_by_nc = False
        if eff_nc and not eff_dnp and (not eff_add_bom or eff_add_bom.lower() == "yes"):
            ck = ("nc_in_bom", des, title)
            if ck not in seen_conflicts:
                seen_conflicts.add(ck)
                excluded_by_nc = bool(getattr(args, "exclude_nc", False))
                conflicts.append({
                    "kind": "nc_in_bom",
                    "designator": des,
                    "sheet": title,
                    "board": board,
                    "value": nc_probe,
                    "add_bom": eff_add_bom or "(default)",
                    "excluded": excluded_by_nc,
                    "message": (
                        f"{des} ({title}): 值含 NC/DNP 标记 ({nc_probe!r}) "
                        f"但 Add into BOM={eff_add_bom or '未设为no'}"
                        + (" [已按 --exclude-nc 剔除]" if excluded_by_nc else " [仍计入BOM，请核对]")
                    ),
                })
        elif eff_add_bom.lower() == "no" and eff_add_pcb.lower() == "yes" and not eff_nc:
            ck = ("bom_no_pcb_yes", des, title)
            if ck not in seen_conflicts:
                seen_conflicts.add(ck)
                conflicts.append({
                    "kind": "bom_no_pcb_yes",
                    "designator": des,
                    "sheet": title,
                    "board": board,
                    "value": nc_probe,
                    "add_bom": eff_add_bom,
                    "excluded": False,
                    "message": (
                        f"{des} ({title}): Add into BOM=no 但 Convert to PCB=yes "
                        f"且未标 NC/DNP ({nc_probe!r})，请确认是否刻意留焊盘不贴"
                    ),
                })
        if args.bom_only:
            if (eff_add_bom and eff_add_bom.lower() != "yes") or eff_dnp:
                return
        if getattr(args, "exclude_nc", False) and eff_nc:
            return
        # 有 INSTANCE_ATTR 覆盖，或无 Device uuid 的通用符号（按 Value+封装+料号联合分行，
        # 避免同阻值不同封装如 10k 0402 与 10k 0603 错并成一行）
        ov_val = (ov.get("Value") or ("" if eff_du else c_attrs.get("Value") or "")).strip()
        ov_fp = (ov.get("Footprint") or ("" if eff_du else c_attrs.get("Footprint") or "")).strip()
        ov_mpn = (ov.get("Manufacturer Part") or ("" if eff_du else c_attrs.get("Manufacturer Part") or "")).strip()
        ov_sup = (ov.get("Supplier Part") or ("" if eff_du else c_attrs.get("Supplier Part") or "")).strip()
        gkey = (base_key, ov_val, ov_fp, ov_mpn, ov_sup, eff_add_bom.lower())
        e = bom.setdefault(gkey, {"title": "", "device": "", "desc": "",
                                  "desigs": set(), "sheets": set(),
                                  "boards": set(), "value": {},
                                  "supplier": "", "add_bom": "",
                                  "nc_desigs": set()})
        e["desigs"].add(des)
        e["sheets"].add(title)
        if board:
            e["boards"].add(board)
        if eff_nc and not eff_dnp:
            e["nc_desigs"].add(des)
        if base_key in dev:
            t, d, ds = dev[base_key]
            e["title"] = t
            e["device"] = ov_mpn or d
            e["desc"] = ov_val or ds
            e["value"] = parse_value(ov_val or ds)
        else:
            if ov_mpn and not e["device"]:
                e["device"] = ov_mpn
            if ov_val and not e["desc"]:
                e["desc"] = ov_val
                e["value"] = parse_value(ov_val)
        if not e["supplier"]:
            e["supplier"] = ov_sup or da.get("Supplier Part", "")
        if not e["add_bom"]:
            e["add_bom"] = eff_add_bom

    def _emit_sheet_comps(page_uuid, sheet_obj, parent_title, parent_board,
                          prefix="", members=None, member_attrs=None,
                          depth=0, visited=frozenset()):
        if not sheet_obj:
            return
        members = members or {}
        member_attrs = member_attrs or {}
        for c in sheet_obj["components"]:
            raw_des = c.get("designator")
            if not raw_des:
                continue
            cid = c.get("cid") or ""
            mdes = members.get(cid, raw_des) if prefix else raw_des
            full_des = f"{prefix}.{mdes}" if prefix else mdes
            pnames = _cbb_pin_names(c)
            if pnames is not None:
                if depth < _MAX_CBB_DEPTH:
                    tmpl, child_members, child_mattrs, _lvl = _resolve_comp_cbb(
                        page_uuid, c, pnames)
                    if tmpl and tmpl not in visited:
                        t_sheet = parsed_sheets.get(tmpl) or parse_sheet(db, tmpl)
                        if t_sheet is not None:
                            _emit_sheet_comps(
                                tmpl, t_sheet, parent_title, parent_board,
                                prefix=full_des, members=child_members,
                                member_attrs=child_mattrs,
                                depth=depth + 1, visited=visited | {tmpl})
                # symbol_type=17 为复用块黑盒容器，非实际物理物料：已展开则输出
                # 内部子器件，未解析或达深度上限时不把黑盒符号本身计入 BOM。
                continue
            ov = member_attrs.get(cid) if prefix else None
            _add_bom_comp(c, full_des, parent_title, parent_board, ov=ov)

    for uuid, title, sch, dt in sheets:
        if not ab and uuid in excluded_tmpls:
            continue
        sheet = parsed_sheets.get(uuid)
        if sheet is None:
            continue
        board_attr = sheet["attrs"].get("@Board Name", "")
        disp, name = sn.get(sch, ("", ""))
        if ab:
            if match_by_sch:
                if (
                    ab != (disp or "").strip().lower()
                    and ab != (name or "").strip().lower()
                ):
                    continue
            elif (board_attr or "").strip().lower() != ab:
                continue
        board_disp = disp or name or board_attr
        _emit_sheet_comps(uuid, sheet, title, board_disp)
    rows = []
    for key in sorted(bom):
        e = bom[key]
        if args.bom_only and e["add_bom"] and e["add_bom"].lower() != "yes":
            continue
        desigs = ",".join(sorted(e["desigs"], key=natkey))
        row = {
            "designators": desigs,
            "device": e["device"],
            "description": e["desc"],
            "value": e["value"],
            "supplier_part": e["supplier"],
            "add_bom": e["add_bom"],
            "boards": sorted(e["boards"]),
            "sheets": sorted(e["sheets"]),
        }
        if e["nc_desigs"]:
            row["nc_designators"] = sorted(e["nc_desigs"], key=natkey)
        rows.append(row)
        if not args.json:
            sup = f" [{e['supplier']}]" if e["supplier"] else ""
            nctag = f" [!]NC/DNP冲突:{','.join(sorted(e['nc_desigs'], key=natkey))}" if e["nc_desigs"] else ""
            out(f"{desigs:44s} {e['device']:24s} {e['desc'][:60]}  [{','.join(sorted(e['sheets']))}]{sup}{nctag}")
    if conflicts:
        conflicts.sort(key=lambda x: (0 if x["kind"] == "nc_in_bom" else 1, natkey(x["designator"])))
        if args.json:
            nc_cnt = sum(1 for x in conflicts if x["kind"] == "nc_in_bom")
            other_cnt = len(conflicts) - nc_cnt
            nc_label = "NC/DNP已剔除" if getattr(args, "exclude_nc", False) else "NC/DNP仍在BOM"
            print(
                f"[lceda_reader] BOM 属性冲突提示: {nc_label} {nc_cnt} 处，"
                f"BOM=no且PCB=yes {other_cnt} 处（详见文本模式）",
                file=sys.stderr,
            )
        else:
            out(f"\n== 属性冲突提示 ({len(conflicts)} 处，请主动核对) ==")
            for cf in conflicts:
                out(f"  [{cf['kind']}] {cf['message']}")
    if args.json:
        outj(rows)


_POLAR_ANODE = {"A", "ANODE", "+", "PA"}
_POLAR_CATH = {"K", "C", "CATHODE", "-", "−", "NK"}

# 规范位号 = 字母前缀+数字（R1/LED2/USBC1…）；纯数字/缺数字/含非常规
# 字符视为不规范（实测样例：涡流 DA输出页位号就叫 "2"）
_DESIG_STD = re.compile(r"^[A-Za-z]+\d+$")


def _polar_of(name):
    """引脚名 -> 极性归一（阳极/阴极/None）。
    归一表来源：符号库实测（LED=A/K 与 A/C、极性电容=+/−、
    TVS 阵列=功能名不可归一）；数字名（BAV70 1/2/3）文件内无极性。"""
    n = str(name or "").strip().upper()
    if n in _POLAR_ANODE:
        return "阳极"
    if n in _POLAR_CATH:
        return "阴极"
    return None


def cmd_polar(db, args):
    """极性器件清单（D/LED/TVS 位号 + 引脚名含极性对的器件）：
    每器件输出各引脚的极性归一（阳极/阴极）与所在网络；引脚名
    不可归一（数字/功能名）的标"需查手册"并附 Datasheet URL。"""
    dmap = db.device_map()
    ds_url = {}
    try:
        for r in db.datasheet_rows():
            if r.get("url"):
                ds_url[r.get("device") or ""] = r["url"]
    except Exception:
        if "polar-ds" not in _WARN_ONCE:
            _WARN_ONCE.add("polar-ds")
            print("[lceda_reader] 警告: Datasheet 清单读取失败，polar 输出缺 URL",
                  file=sys.stderr)

    rows = []
    schem_disp = db.schem_map()   # {sch_uuid: (display, name)}
    # 两遍：先收齐各页域，再做全局别名闭包；随后补"两端网络 + 方向 +
    # 同网连接点"，供人工核对是否存在多个驱动源。极性判定口径不变。
    pages = []
    for u, t, s, dt in db.sheets():
        if dt != 1:
            continue
        sh = parse_sheet(db, u)
        if sh is None:
            continue
        pinc = _collect_pinmap_data(db, sh, u)
        if not pinc:
            continue
        cp, ws, pw, ep = pinc
        try:
            dom = resolve_nets_by_domain(db, sh, cp, ws, pw, ep)
        except Exception:
            wk = ("polar-dom", t)
            if wk not in _WARN_ONCE:
                _WARN_ONCE.add(wk)
                print(f"[lceda_reader] 警告: polar 在页 {t!r} 连通域解析失败，"
                      f"该页极性器件网络列为空", file=sys.stderr)
            dom = {}
        sd = schem_disp.get(s, (s, s))
        pages.append((t, sh, cp, dom, sd[0] or sd[1] or s, s, ws, pw))

    by_board_doms = {}
    for t, _sh, _cp, dom, _sn, sk, _ws, _pw in pages:
        by_board_doms.setdefault(sk, []).append((t, dom))
    board_idx = {sk: _global_net_index(bdoms)
                 for sk, bdoms in by_board_doms.items()}

    for t, sh, cp, dom, sch_name, sk, ws, pw in pages:
        root_of, groups, members_by_root, _pages_by_root, counts = board_idx[sk]
        for c in sh["components"]:
            des = _synth_designator(db, c)
            if not des:
                continue
            plist = cp.get((des, c["cid"]))
            if not plist:
                continue
            pre = re.match(r"^[A-Z]+", des.upper())
            prefix = pre.group(0) if pre else ""
            pin_pol = [(_polar_of(p.get("pin")), p) for p in plist]
            hit_prefix = prefix in ("D", "LED", "TVS")
            hit_pins = any(pol for pol, _ in pin_pol)
            if not (hit_prefix or hit_pins):
                continue
            du = c.get("device_uuid") or ""
            dtitle, ddisp, ddesc = dmap.get(du, ("", "", ""))
            mpn = ddisp or dtitle or c.get("title") or ""
            pins_out = []
            anode = cathode = None
            for pol, p in pin_pol:
                net = dom.get((des, p["key"])) or ""
                names = set(net_tokens(net))
                roots = {root_of.get(x, x) for x in names}
                aliases = sorted({y for r in roots
                                  for y in groups.get(r, [r])})
                members = sorted({m for r in roots
                                  for m in members_by_root.get(r, set())},
                                 key=natkey)
                entry = {"pin": p.get("pin"), "number": p.get("number"),
                         "polarity": pol, "net": net,
                         "no_connect": bool(p.get("no_connect"))}
                if not names:
                    peers = _wire_peers_for_pin(p, cp, ws, pw)
                    if peers:
                        entry["wire_peers"] = peers
                if len(aliases) > 1:
                    entry["net_aliases"] = aliases
                if members:
                    entry["net_member_count"] = len(members)
                    entry["net_members"] = members[:50]
                    if len(members) > 50:
                        entry["net_members_truncated"] = True
                pins_out.append(entry)
                if pol == "阳极":
                    anode = entry
                elif pol == "阴极":
                    cathode = entry
            unresolved = any(pol is None for pol, _ in pin_pol)
            url = ds_url.get(mpn) or ds_url.get(dtitle) or ""
            row = {
                "designator": des, "page": t, "schematic": sch_name,
                "device": mpn, "title": _display_title(c, dmap),
                "matched_by": "prefix" if hit_prefix else "pin-names",
                "pins": pins_out,
                "polarity_resolved": not unresolved,
                "designator_std": bool(_DESIG_STD.match(des)),
                "datasheet": url}
            if anode and cathode:
                row["direction"] = "A→K"
                row["anode_net"] = anode["net"]
                row["cathode_net"] = cathode["net"]
            rows.append(row)

    rows.sort(key=lambda r: (natkey(r["designator"]), r["page"]))
    if getattr(args, "json", False):
        outj({"count": len(rows), "items": rows})
        return
    n_ok = sum(1 for r in rows if r["polarity_resolved"])
    n_bad = sum(1 for r in rows if not r["designator_std"])
    out(f"极性器件: {len(rows)} 个（引脚极性可归一 {n_ok}，"
        f"需查手册 {len(rows) - n_ok}）"
        + (f"；⚠不规范位号 {n_bad} 个" if n_bad else ""))
    for r in rows:
        loc = str(r["page"])
        if not loc.startswith(str(r["schematic"]) + "::"):
            loc = f"{r['schematic']}::{loc}"
        out(f"\n{r['designator']}  {r['device'][:32]}  [{loc}]"
            + ("" if r["polarity_resolved"] else "  ⚠需查手册")
            + ("" if r["designator_std"] else "  ⚠位号不规范(应为字母+数字)"))
        for p in r["pins"]:
            pol = p["polarity"] or "?"
            nc = " [X]" if p["no_connect"] else ""
            names = p.get("net_aliases") or net_tokens(p.get("net"))
            if names:
                disp = net_names_label(names)
                al = ""
            else:
                disp, al = "(空)", ""
            cnt = p.get("net_member_count")
            tail = f"  [{cnt} 个连接点]" if cnt else ""
            wp = p.get("wire_peers") or []
            wpt = f"（同线: {', '.join(wp)}）" if wp else ""
            out(f"   {pol}  {p['pin']}(#{p['number']}) = {disp}{al}{nc}{tail}{wpt}")
            if cnt and cnt <= 12:
                out(f"        同网: {', '.join(p.get('net_members') or [])}")
        if r.get("direction"):
            out("   极性: A(阳极) → K(阴极)；正向 A→K 导通（TVS/稳压管按手册确认工作方向）")
        if not r["polarity_resolved"] and r["datasheet"]:
            out(f"   datasheet: {r['datasheet']}")


def cmd_review(db, args):
    """电气规则审查（R1~R4）。规则只面对统一模型（后端合成 + 语义量 + 净图），
    阈值外置 review_rules.json。依据 docs/电气规则层建议-2026-09-15.md。"""
    import lceda_rules as RULESMOD
    import lceda_blocks as BLK
    # --blocks-cap：只列能力注册表（无需建图，最快）
    if getattr(args, "blocks_cap", False):
        BLK.load_extensions()
        info = BLK.registry_info()
        vs = {"real": "已验证(真实工程)", "synthetic": "合成样本验证",
              "stub": "未验证"}
        if args.json:
            out(json.dumps(info, ensure_ascii=False, indent=1))
            return
        out("== 块识别能力注册表（第1层）==")
        out("  kind                 优先级  验证状态              来源")
        for r in info["recognizers"]:
            out(f"  {r['kind']:20s} {r['priority']:6d}  "
                f"{vs.get(r['verified'], r['verified']):20s} {r['source']}")
            if r.get("note"):
                out(f"      └ {r['note']}")
        out("")
        out("== 闭式公式注册表（第3层）==")
        out("  kind                 验证状态              来源")
        for f in info["formulas"]:
            out(f"  {f['kind']:20s} {vs.get(f['verified'], f['verified']):20s} "
                f"{f['source']}")
        out("")
        out("  扩展方式：在工具目录建 block_ext.py，顶层调用")
        out("    lceda_blocks.register_recognizer(kind, fn, priority, verified)")
        out("    lceda_blocks.register_formula(kind, fn, verified)")
        return

    pages = None
    if getattr(args, "pages", None):
        pages = {p.strip() for p in args.pages.split(",") if p.strip()}
    BLK.load_extensions()          # 加载可选扩展（block_ext.py），再建图
    graph = RULESMOD.NetGraph.build(db, sys.modules[__name__], pages=pages)
    cfg = RULESMOD.load_config(getattr(args, "config", None))
    only = None
    if getattr(args, "rules", None):
        only = {r.strip().upper() for r in args.rules.split(",") if r.strip()}
    findings = RULESMOD.run_rules(graph, cfg, sys.modules[__name__], only=only)

    # --netlist：第2层出口——导出指定驱动块的网表（不依赖识别成功）
    if getattr(args, "netlist", None):
        import lceda_blocks as BL
        import lceda_spice as SP
        blk = BL.recognize(graph, args.netlist)
        if blk is None:
            out(f"未找到驱动级 {args.netlist}")
            sys.exit(2)
        out(SP.emit_for_block(graph, blk, args.netlist))
        return

    table = RULESMOD.terminal_table(graph, cfg, sys.modules[__name__]) \
        if getattr(args, "table", False) else []
    blocks_out = None
    if getattr(args, "blocks", False):
        import lceda_blocks as BL
        blocks_out = []
        for b in BL.recognize_all(graph):
            d = b.as_dict()
            d["computed"] = BL.evaluate(b)      # 第3层：可闭式算的块直接给值
            blocks_out.append(d)

    if args.json:
        out(json.dumps({
            "findings": [f.as_dict() for f in findings],
            "terminal_table": table,
            "blocks": blocks_out,
            "graph": {"parts": len(graph.parts), "nets": len(graph.net_pins)},
        }, ensure_ascii=False, indent=1))
        if not findings:
            sys.exit(2)          # 查无 = 2（与 netfind/find 等约定一致）
        return

    sev_n = {"error": 0, "warn": 0, "info": 0}
    for f in findings:
        sev_n[f.severity] = sev_n.get(f.severity, 0) + 1
    out(f"== 电气规则审查（{len(graph.parts)} 元件 / "
        f"{len(graph.net_pins)} 网络；"
        f"{sev_n['error']} ERROR / {sev_n['warn']} WARN / {sev_n['info']} INFO）==")
    if not findings:
        out("  未发现（或所用规则未覆盖本工程形态）")
    for f in findings:
        out(f"  [{f.severity.upper():5s}] {f.rule}  {f.subject}")
        out(f"          {f.message}")
    if blocks_out:
        out("")
        out("== 电路块识别（第1层；认不出的交网表/LLM）==")
        _VS = {"real": "[已验证]", "synthetic": "[合成验证]",
               "stub": "[未验证]"}
        for b in blocks_out:
            ch = f"#{b['channel']}" if b.get("channel") else ""
            comp = b.get("computed") or {}
            cv = ""
            if comp.get("gain") is not None:
                cv = f"  增益={comp['gain']:.4g}"
            elif comp.get("fc_hz") is not None:
                cv = f"  fc={comp['fc_hz']:.4g}Hz Q={comp.get('q', 0):.3g}"
            elif comp.get("tau_s") is not None:
                cv = f"  τ={comp['tau_s']:.4g}s"
            vs = _VS.get(b.get("verified"), "")
            out(f"  {b['anchor']}{ch:4s} {b['kind']:18s} conf={b['confidence']:6s} "
                f"{vs:10s} 成员={','.join(b['members']) or '(未识别)'}{cv}")
            for e in b.get("evidence", [])[:1]:
                out(f"          {e}")

    if table:
        out("")
        out("== 端子电气包络表（R5 规格书雏形）==")
        out("  驱动    型号              增益   参考V  可达上限V  钳位件  VBR    钳位V  余量V  极性")
        for r in table:
            gain_s = f"{r['gain']:.3g}" if r["gain"] is not None else "?"
            vref_s = f"{r['vref']:.2f}" if r["vref"] is not None else "?"
            top_s = f"{r['top_v']:.2f}" if r["top_v"] is not None else "?"
            onset_s = (f"{r['clamp_onset_v']:.2f}"
                       if r["clamp_onset_v"] is not None else "-")
            margin_s = (f"{r['margin_v']:.2f}"
                        if r["margin_v"] is not None else "-")
            out(f"  {r['driver']:6s}  {r['part'][:16]:16s}  "
                f"{gain_s:5s}  {vref_s:5s}  {top_s:8s}  "
                f"{r['clamp']:5s}  {r['clamp_vbr']:6s}  {onset_s:5s}  "
                f"{margin_s:5s}  {'反相' if r['inverting'] else '同相'}")
    if not findings:
        sys.exit(2)


def cmd_pcbsch(db, args):
    """PCB↔SCH 器件核对：以 COMPONENT 内联 Unique ID(ggeN) 为全局键。
    输出：位号一致 / PCB 改名(反标清单) / 仅SCH(未布局) / 仅PCB(SCH无)。"""
    try:
        pcbs = db.pcb_inventory()
    except UnsupportedFormatError as e:
        out(f"PCB 解析不可用: {e}")
        sys.exit(1)

    # SCH 侧：uid -> {designator, page}（内联 Unique ID 优先，ATTR 兜底）
    sch_by_uid = {}
    for u, title, _schem, dt in db.sheets():
        if dt != 1:
            continue
        recs = db.sheet_records(u)
        if recs is None:
            continue
        tmp = {}
        for a in recs:
            if not isinstance(a, list):
                continue
            if a and a[0] == "COMPONENT" and len(a) >= 8 \
                    and isinstance(a[7], dict):
                v = a[7].get("Unique ID")
                if v:
                    tmp.setdefault(str(a[1]), {})["_iu"] = str(v)
            elif a and a[0] == "ATTR" and len(a) >= 5:
                pid, key = str(a[2]), str(a[3])
                val = "" if a[4] is None else str(a[4])
                d = tmp.setdefault(pid, {})
                if key == "Designator":
                    d["designator"] = val
                elif key == "Unique ID" and "_iu" not in d:
                    d["uid_attr"] = val
        for d in tmp.values():
            uid = d.get("_iu") or d.get("uid_attr")
            des = d.get("designator")
            if uid and des and uid not in sch_by_uid:
                sch_by_uid[uid] = {"designator": des, "page": title}

    report = []
    renamed_total = only_pcb_total = matched_total = 0
    # 板归属（有存储关联时标注；旧 .eprj2 boards 表空 → 启发式取主板）
    pcb_board = {}
    try:
        h = db.hierarchy()
        for b in h.get("boards", []):
            for p in b.get("pcbs", []):
                pcb_board[p["uuid"]] = b["title"]
    except Exception:
        if "pcbsch-hier" not in _WARN_ONCE:
            _WARN_ONCE.add("pcbsch-hier")
            print("[lceda_reader] 警告: hierarchy 读取失败，pcbsch 板归属"
                  "走启发式", file=sys.stderr)
    for inv in pcbs:
        puids = {}
        rows = []
        for c in inv["comps"]:
            uid, des = c["uid"], c["designator"]
            if not uid:
                continue
            puids[uid] = des
            s = sch_by_uid.get(uid)
            if s is None:
                status, sdes, spage = "only_pcb", None, None
            elif s["designator"] == des:
                status, sdes, spage = "match", s["designator"], s["page"]
            else:
                status, sdes, spage = "renamed", s["designator"], s["page"]
            rows.append({"uid": uid, "pcb": des, "sch": sdes,
                         "page": spage, "status": status,
                         "device": c["device"] or c["footprint"]})
        m = sum(1 for r in rows if r["status"] == "match")
        r = sum(1 for r in rows if r["status"] == "renamed")
        op = sum(1 for r in rows if r["status"] == "only_pcb")
        os_ = [{"uid": uid, "sch": s["designator"], "page": s["page"]}
               for uid, s in sorted(sch_by_uid.items(), key=lambda kv: natkey(kv[1]["designator"]))
               if uid not in puids]
        matched_total += m
        renamed_total += r
        only_pcb_total += op
        report.append({"pcb": inv["title"],
                       "board": pcb_board.get(inv["uuid"]),
                       "comps": len(inv["comps"]),
                       "nets": len(inv["nets"]),
                       "pads": len(inv["pads"]),
                       "matched": m, "renamed": r,
                       "only_sch": os_, "only_pcb": op,
                       "rows": rows})

    if args.json:
        outj({"sch_comps": len(sch_by_uid), "pcbs": report})
        return

    out(f"SCH 器件(uid): {len(sch_by_uid)}")
    # 多 PCB 文档（历史快照/副本）时，仅匹配数最多的主板打印
    # 仅SCH明细，其余只报数量，避免同清单重复刷屏
    main_idx = max(range(len(report)),
                   key=lambda i: report[i]["matched"]) if report else None
    for idx, rep in enumerate(report):
        bt = f"（板: {rep['board']}）" if rep.get("board") else ""
        out(f"\n== PCB「{rep['pcb']}」{bt}: 元件 {rep['comps']} 网络 "
            f"{rep['nets']} 焊盘 {rep['pads']}")
        out(f"   一致 {rep['matched']} | 改名 {rep['renamed']} | "
            f"仅PCB {rep['only_pcb']} | 仅SCH {len(rep['only_sch'])}")
        if rep["renamed"]:
            out("   PCB 反标清单 (SCH → PCB):")
            for row in rep["rows"]:
                if row["status"] == "renamed":
                    out(f"     {row['sch']:10s} → {row['pcb']:10s}"
                        f"  [{row['device'][:28]}]")
        if rep["only_sch"] and idx == main_idx:
            out(f"   仅SCH有/未布局到PCB ({len(rep['only_sch'])} 个):")
            for e in rep["only_sch"]:
                out(f"     {e['sch']:10s} [{e['page']}]")
        op_rows = [row for row in rep["rows"] if row["status"] == "only_pcb"]
        if op_rows:
            out(f"   仅PCB有/SCH中无 ({len(op_rows)} 个):")
            for row in op_rows:
                out(f"     {row['pcb']:10s} [{row['device'][:28]}]")
    if not pcbs:
        out("工程内无 PCB 文档")


# ---------------------------------------------------------------- 渲染

def _svg_esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _xf(x, y, ox, oy, rot, mirror):
    """符号相对坐标 -> 页面绝对坐标。与 _collect_pinmap_data 的引脚变换
    顺序一致：先旋转，再镜像 x，最后平移到实例原点。
    _collect_pinmap_data 的旋转仍限既有 90° 步进；此辅助函数使用三角函数。"""
    r = math.radians(rot or 0)
    c, s = math.cos(r), math.sin(r)
    x, y = x * c - y * s, x * s + y * c
    if mirror:
        x = -x
    return ox + x, oy + y


def _arc_pts(x1, y1, x2, y2, x3, y3, n=24):
    """三点圆弧（起点/弧上点/终点）-> 折线采样。LCEDA ARC 三点均在圆上，
    参数化折线规避 SVG sweep/large-arc 歧义；共线退化返回 None。"""
    d = 2.0 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-9:
        return None
    s1 = x1 * x1 + y1 * y1
    s2 = x2 * x2 + y2 * y2
    s3 = x3 * x3 + y3 * y3
    ux = (s1 * (y2 - y3) + s2 * (y3 - y1) + s3 * (y1 - y2)) / d
    uy = (s1 * (x3 - x2) + s2 * (x1 - x3) + s3 * (x2 - x1)) / d
    r = math.hypot(x1 - ux, y1 - uy)
    a0 = math.atan2(y1 - uy, x1 - ux)
    am = math.atan2(y2 - uy, x2 - ux)
    ae = math.atan2(y3 - uy, x3 - ux)

    def norm(t):
        while t < 0:
            t += 2 * math.pi
        while t >= 2 * math.pi:
            t -= 2 * math.pi
        return t

    dm = norm(am - a0)
    de = norm(ae - a0)
    total = dm if dm <= de else -(2 * math.pi - de)
    return [(ux + r * math.cos(a0 + total * i / n),
             uy + r * math.sin(a0 + total * i / n)) for i in range(n + 1)]


_RENDER_CFG_DEFAULTS = {
    # 全部参数的外置真源是工具目录 render_config.json（web 渲染可直接
    # fetch）；此处仅是 json 缺失时的兜底。依据标注见 json _note。
    # [实测] measure_theme.py：位号/值蓝=#000080、导线=#008800、
    # 结点=#cc0000、NC=#33cc33、符号红=#a00000（LINESTYLE 存储色）
    # [实测] measure_sizes2.py：线宽1/结点r2/NC臂3.5/默认字号10（单位）
    # [自创] dnp/fallback_box 标记为审查增强，EDA 无此显示
    "colors": {"wire": "#008800", "junction": "#cc0000",
               "nc": "#33cc33",
               "designator_fallback": "#000080",
               "value_fallback": "#000080",
               "text": "#000000", "label": "#000000",
               "dnp": "#cc00cc", "fallback": "#c0a000",
               "fallback_fill": "#fffbe6"},
    "sizes": {"default_font": 10.0, "line_width": 1.0,
              "junction_r": 2.0, "nc_arm": 3.5,
              "nc_width_factor": 1.2, "dnp_width_factor": 2.0,
              "designator_gap": 3.0, "value_gap": 10.0},
    "dash": {"1": "6 3", "2": "1 3", "3": "6 3 1 3"},
    "junction_min_wires": 3,
    "fonts": {"default_family": "Consolas, monospace"},
    "dnp": {"dasharray": "40,24", "label": "[DNP]"},
    "fallback_box": {"dasharray": "24,16"},
    "show": {"net_labels": True, "texts": True,
             "pin_names": True, "pin_numbers": False,
             "dnp": True, "nc": True, "fallback_box": True},
    "limits": {"max_labels": 500},
}


def _render_cfg(args):
    """渲染配置：默认值 <- 工具目录 render_config.json（存在则自动加载，
    类比 EDA 自身配置）<- --config 显式文件 <- 命令行开关。"""
    import copy
    cfg = copy.deepcopy(_RENDER_CFG_DEFAULTS)

    def merge(dst, src):
        for k, v in (src or {}).items():
            if str(k).startswith("_"):
                continue   # _note 等注释键不入配置
            if isinstance(v, dict) and isinstance(dst.get(k), dict):
                merge(dst[k], v)
            else:
                dst[k] = v

    paths = []
    auto = Path(__file__).with_name("render_config.json")
    if auto.exists():
        paths.append(auto)
    p = getattr(args, "config", None)
    if p:
        paths.append(Path(p))
    for pp in paths:
        try:
            merge(cfg, json.loads(pp.read_text(encoding="utf-8")))
        except Exception as e:
            print(f"[lceda_reader] 渲染配置 {pp} 解析失败({e})，忽略",
                  file=sys.stderr)
    if getattr(args, "no_labels", False):
        cfg["show"]["net_labels"] = False
    if getattr(args, "no_texts", False):
        cfg["show"]["texts"] = False
    if getattr(args, "pin_numbers", False):
        cfg["show"]["pin_numbers"] = True
    return cfg


def _font_of(fs_map, sid, cfg):
    """FONTSTYLE 引用 -> {size,color,bold,italic,halign,valign}。
    官方布局(原理图文档格式.pdf §2.1.1)：
    [id,颜色(2),背景色(3),字体名(4),大小(5),斜体(6),加粗(7),下划线(8),
     删除线(9),垂直对齐(10):0顶/1中/2底,水平对齐(11):0左/1中/2右]"""
    st = fs_map.get(sid) or {}
    return {
        "size": st.get("size") or cfg["sizes"]["default_font"],
        "color": st.get("color") or "#000000",
        "bold": bool(st.get("bold")),
        "italic": bool(st.get("italic")),
        "halign": st.get("halign"),
        "valign": st.get("valign"),
    }


def _parse_fs(a):
    """FONTSTYLE 记录 -> dict（字段语义见 _font_of，实测空值多=继承默认）。"""

    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    return {"color": a[2] if len(a) > 2 and a[2] else None,
            "family": a[4] if len(a) > 4 else None,
            "size": num(a[5]) if len(a) > 5 else None,
            "italic": a[6] if len(a) > 6 else None,
            "bold": a[7] if len(a) > 7 else None,
            "valign": num(a[10]) if len(a) > 10 else None,
            "halign": num(a[11]) if len(a) > 11 else None}


def cmd_render(db, args):
    """原理图页 -> SVG。
    坐标系（实证 2026-08-23）：文件为 **Y 向上**——EDA 中标题栏在图纸右下、
    直出 SVG（Y 向下）会整页上下镜像跑到右上；故渲染统一 Y 取反、
    rotate 角度取负。引脚桩方向 (cos rot, sin rot)*len 指向体内
    （DAC8562 符号全引脚实测，见 probes/dbg_pin_dir.py）。
    字体/文字位置取自工程存储：FONTSTYLE 样式表 + 实例 ATTR 显示坐标
    （官方规则 §2.3：未显示过的属性 X/Y 为 null），不做发明式排版。
    实例属性布局（§2.3）：[id,parent,key,value,showKey(5),showValue(6),
    X(7),Y(8),rot(9),styleId(10),locked(11)]。"""
    cfg = _render_cfg(args)
    page = resolve_page(db, args.sheet, getattr(args, "schematic", None), args.json)
    if page is None:
        out(f"未找到页: {args.sheet}")
        sys.exit(2)
    sh = parse_sheet(db, page)
    if sh is None:
        out(f"未找到页: {args.sheet}")
        sys.exit(2)
    recs = db.sheet_records(page) or []

    page_fs = {}
    for a in recs:
        if isinstance(a, list) and a and a[0] == "FONTSTYLE" and len(a) > 1:
            page_fs[a[1]] = _parse_fs(a)

    sym_cache = {}

    def get_sym(sym_uuid):
        """(原始记录, symbol_pins, 符号内 FS/LS 样式表)。"""
        if sym_uuid not in sym_cache:
            prims = db.symbol_records(sym_uuid) if sym_uuid else None
            sp = db.symbol_pins(sym_uuid) if sym_uuid else None
            sfs, sls = {}, {}
            for a in (prims or []):
                if not (isinstance(a, list) and a):
                    continue
                if a[0] == "FONTSTYLE" and len(a) > 1:
                    sfs[a[1]] = _parse_fs(a)
                elif a[0] == "LINESTYLE" and len(a) >= 6:
                    w = a[5]
                    try:
                        w = float(w) if w is not None else None
                    except (TypeError, ValueError):
                        w = None
                    sls[a[1]] = {"color": a[2] or "#000000",
                                 "dash": a[3], "fill": a[4], "width": w}
            sym_cache[sym_uuid] = (prims, sp, sfs, sls)
        return sym_cache[sym_uuid]

    bbox_all = [None, None, None, None]

    def grow(x, y):
        # bbox 与发射坐标同空间（SVG 的 Y 已翻转）
        y = -y
        b = bbox_all
        b[0] = x if b[0] is None else min(b[0], x)
        b[1] = y if b[1] is None else min(b[1], y)
        b[2] = x if b[2] is None else max(b[2], x)
        b[3] = y if b[3] is None else max(b[3], y)

    elems = []
    lw = cfg["sizes"]["line_width"]
    DASH = {float(k): v for k, v in cfg.get("dash", {}).items()}

    def ls_attrs(st):
        color = st.get("color", "#000000")
        dash = DASH.get(st.get("dash"))
        da = f' stroke-dasharray="{dash}"' if dash else ""
        fill = st.get("fill")
        fill_attr = fill if (isinstance(fill, str) and fill != "") \
            else "none"
        return color, da, fill_attr

    def txt(x, y, s, f, anchor=None, rot=None, fill=None):
        ha = f.get("halign")
        if anchor is None:
            anchor = {0.0: "start", 1.0: "middle",
                      2.0: "end"}.get(ha, "middle")
        va = {0.0: "text-before-edge", 1.0: "central",
              2.0: "auto"}.get(f.get("valign"), "")
        vb = f' dominant-baseline="{va}"' if va else ""
        if rot:
            rot = rot % 360
            if rot == 180:
                # EDA 行为（实测参考图）：180° 文本自动翻正保持可读，
                # 90/270 保留竖排
                rot = 0
        tr = f' transform="rotate({-rot:.0f} {x:.1f} {-y:.1f})"' \
            if rot else ""
        fw = ' font-weight="bold"' if f.get("bold") else ""
        fs_ = ' font-style="italic"' if f.get("italic") else ""
        fam = (f' font-family="{_svg_esc(f["family"])}"'
               if f.get("family") else "")
        return (f'<text x="{x:.1f}" y="{-y:.1f}" '
                f'font-size="{f["size"]:.0f}"{fw}{fs_}{fam} '
                f'fill="{fill or f["color"]}" text-anchor="{anchor}"'
                f'{vb}{tr}>{_svg_esc(s)}</text>')

    # ── 导线 / 结点 / 页文本 / 网络名（存储显示位）──
    net_of, wires = {}, []
    texts = []
    net_disp = []   # NET ATTR 自带显示位（官方同属性机制：X/Y=null=未显示）
    for a in recs:
        if not isinstance(a, list) or len(a) < 2:
            continue
        k = a[0]
        if k == "ATTR" and len(a) >= 11 and \
                a[3] in ("NET", "Global Net Name"):
            if a[4] and a[7] is not None and a[8] is not None:
                rotv = 0.0
                try:
                    rotv = float(a[9] or 0)
                except (TypeError, ValueError):
                    rotv = 0.0
                net_disp.append((float(a[7]), float(a[8]), rotv,
                                 str(a[4]), a[10]))
        elif k == "WIRE" and len(a) >= 3:
            wires.append((a[1], a[2]))
            if len(a) >= 5:
                pass
        elif k == "TEXT" and len(a) >= 7 and str(a[5]).strip():
            f = _font_of(page_fs, a[6], cfg)
            f["color"] = page_fs.get(a[6], {}).get("color") \
                or cfg["colors"]["text"]
            texts.append((a[2], a[3], a[4], str(a[5]), f))
    seg_count = {}
    for wid, segs in wires:
        for seg in _norm_segs(segs):
            x1, y1, x2, y2 = seg
            elems.append(
                f'<line x1="{x1:.1f}" y1="{-y1:.1f}" '
                f'x2="{x2:.1f}" y2="{-y2:.1f}" '
                f'stroke="{cfg["colors"]["wire"]}" stroke-width="{lw}"/>')
            grow(x1, y1)
            grow(x2, y2)
            for p in ((x1, y1), (x2, y2)):
                pt = (round(p[0], 1), round(p[1], 1))
                seg_count[pt] = seg_count.get(pt, 0) + 1

    # ── 实例属性显示信息（X/Y 非 null 才有显示位置）──
    attr_disp = {}
    for a in recs:
        if (isinstance(a, list) and a and a[0] == "ATTR" and len(a) >= 11
                and a[2] is not None):
            try:
                xr = None if a[7] is None else float(a[7])
                yr = None if a[8] is None else float(a[8])
            except (TypeError, ValueError):
                continue
            if xr is None or yr is None:
                continue
            rotv = None
            try:
                rotv = float(a[9]) if a[9] is not None else None
            except (TypeError, ValueError):
                rotv = None
            attr_disp[(str(a[2]), str(a[3]))] = {
                "x": xr, "y": yr, "rot": rotv, "sid": a[10],
                "show_key": a[5] in (1, True),
                "show_val": a[6] in (1, True)}

    # ── 元件 ──
    dmap = db.device_map()
    n_nograph = 0
    for c in sh["components"]:
        cx, cy = c["x"], c["y"]
        rot360 = int(c.get("rot") or 0) % 360
        mir = bool(c.get("mirror"))
        sym = symbol_of(db, c)
        prims, sp, sfs, sls = get_sym(sym)
        parts = (sp or {}).get("parts") or []
        part = _match_part(c.get("title"), parts) if parts else None

        draw_prims = []
        cur = None
        have_part_sec = False
        origin = [0.0, 0.0]
        pin_label_attrs = []
        # 符号模板内"已显示"的属性（X/Y 非 null）＝显示位置来源；
        # 实例同 Key 属性提供值覆盖（官方 §3.3：同名属性覆盖）。
        # 标题栏即此机制：模板存键与位置，实例只存值(X/Y=null)。
        sym_attr_disp = {}
        sym_attr_vals = {}   # 模板全部 ATTR key->value（公式兜底）
        for a in (prims or []):
            if not isinstance(a, list) or not a:
                continue
            k = a[0]
            if k == "HEAD" and len(a) > 1 and isinstance(a[1], dict):
                origin = [float(a[1].get("originX") or 0),
                          float(a[1].get("originY") or 0)]
            elif k == "PART":
                cur = a[1]
                have_part_sec = True
            elif k in ("POLY", "RECT", "CIRCLE", "ARC", "PIN", "TEXT"):
                if not have_part_sec or part is None or cur == part:
                    draw_prims.append((k, a))
            elif k == "ATTR" and len(a) >= 11 and \
                    a[3] not in ("NAME", "NUMBER"):
                if have_part_sec and part is not None and cur != part:
                    continue
                if a[3] not in sym_attr_vals:
                    sym_attr_vals[str(a[3])] = \
                        "" if a[4] is None else str(a[4])
                if a[7] is not None and a[8] is not None:
                    try:
                        sym_attr_disp[str(a[3])] = {
                            "x": float(a[7]), "y": float(a[8]),
                            "rot": float(a[9] or 0), "sid": a[10],
                            "show_key": a[5] in (1, True),
                            "show_val": a[6] in (1, True),
                            "tmpl": "" if a[4] is None else str(a[4])}
                    except (TypeError, ValueError):
                        pass
            elif k == "ATTR" and len(a) >= 12 and \
                    a[3] in ("NAME", "NUMBER"):
                if not have_part_sec or part is None or cur == part:
                    pin_label_attrs.append(a)

        def T(x, y):
            # 官方变换序（§3.3.2）：旋转 -> 镜像 -> 平移；
            # Y 翻转在 txt()/发射处统一做，此处保持文件坐标
            r = math.radians(rot360 or 0)
            cc, ss = math.cos(r), math.sin(r)
            rx_ = x * cc - y * ss
            ry_ = x * ss + y * cc
            if mir:
                rx_ = -rx_
            return cx + rx_, cy + ry_

        drew_graph = False
        comp_bbox = [None, None, None, None]

        def cgrow(x, y):
            b = comp_bbox
            b[0] = x if b[0] is None else min(b[0], x)
            b[1] = y if b[1] is None else min(b[1], y)
            b[2] = x if b[2] is None else max(b[2], x)
            b[3] = y if b[3] is None else max(b[3], y)

        for k, a in draw_prims:
            try:
                if k == "POLY" and len(a) >= 3 and isinstance(a[2], list):
                    pts = a[2]
                    xy = [T(pts[i], pts[i + 1])
                          for i in range(0, len(pts) - 1, 2)]
                    st = sls.get(a[-2], {}) if len(a) >= 5 else {}
                    closed = bool(a[3]) if len(a) > 3 else False
                    color, da, fillc = ls_attrs(st)
                    pstr = " ".join(
                        f"{px:.1f},{-py:.1f}" for px, py in xy)
                    tag = "polygon" if closed else "polyline"
                    if tag == "polyline":
                        pstr += f" {xy[0][0]:.1f},{-xy[0][1]:.1f}"
                    elems.append(
                        f'<{tag} points="{pstr}" fill="{fillc}" '
                        f'stroke="{color}" '
                        f'stroke-width="{st.get("width") or lw}"{da}/>')
                    for px, py in xy:
                        cgrow(px, py)
                    drew_graph = True
                elif k == "RECT" and len(a) >= 6:
                    rx1, ry1 = T(a[2], a[3])
                    rx2, ry2 = T(a[4], a[5])
                    st = sls.get(a[-2], {}) if len(a) >= 5 else {}
                    color, da, fillc = ls_attrs(st)
                    rrot = 0.0
                    if len(a) > 8 and a[8]:
                        try:
                            rrot = float(a[8])
                        except (TypeError, ValueError):
                            rrot = 0.0
                    rndx = 0.0
                    if len(a) > 6 and a[6]:
                        try:
                            rndx = float(a[6])
                        except (TypeError, ValueError):
                            rndx = 0.0
                    tr = (f' transform="rotate({-rrot:.0f} '
                          f'{rx1:.1f} {-ry1:.1f})"') if rrot % 360 else ""
                    elems.append(
                        f'<rect x="{min(rx1,rx2):.1f}" '
                        f'y="{-max(ry1,ry2):.1f}" '
                        f'width="{abs(rx2-rx1):.1f}" '
                        f'height="{abs(ry2-ry1):.1f}" rx="{rndx:.1f}" '
                        f'fill="{fillc}" stroke="{color}" '
                        f'stroke-width="{st.get("width") or lw}"{da}{tr}/>')
                    cgrow(rx1, ry1)
                    cgrow(rx2, ry2)
                    drew_graph = True
                elif k == "CIRCLE" and len(a) >= 5:
                    ccx, ccy = T(a[2], a[3])
                    r = float(a[4])
                    st = sls.get(a[-2], {}) if len(a) >= 5 else {}
                    color, da, fillc = ls_attrs(st)
                    elems.append(
                        f'<circle cx="{ccx:.1f}" cy="{-ccy:.1f}" '
                        f'r="{r:.1f}" fill="{fillc}" stroke="{color}" '
                        f'stroke-width="{st.get("width") or lw}"{da}/>')
                    cgrow(ccx - r, ccy - r)
                    cgrow(ccx + r, ccy + r)
                    drew_graph = True
                elif k == "ARC" and len(a) >= 9:
                    xy = _arc_pts(a[2], a[3], a[4], a[5], a[6], a[7])
                    if xy:
                        txy = [T(px, py) for px, py in xy]
                        pstr = " ".join(
                            f"{px:.1f},{-py:.1f}" for px, py in txy)
                        st = sls.get(a[-2], {}) if len(a) >= 5 else {}
                        color, da, _fc = ls_attrs(st)
                        elems.append(
                            f'<polyline points="{pstr}" fill="none" '
                            f'stroke="{color}" '
                            f'stroke-width="{st.get("width") or lw}"{da}/>')
                        for px, py in txy:
                            cgrow(px, py)
                        drew_graph = True
                elif k == "TEXT" and len(a) >= 7 and str(a[5]).strip():
                    tx_, ty_ = T(a[2], a[3])
                    f = _font_of(sfs, a[6], cfg)
                    trot = 0.0
                    try:
                        trot = float(a[4] or 0)
                    except (TypeError, ValueError):
                        trot = 0.0
                    elems.append(txt(tx_, ty_, str(a[5]), f,
                                     rot=trot if trot % 360 else None))
                    cgrow(tx_, ty_)
                    drew_graph = True
                elif k == "PIN" and sp and len(a) >= 8:
                    plen = 20.0
                    try:
                        plen = float(a[6]) if a[6] else 20.0
                    except (TypeError, ValueError):
                        plen = 20.0
                    prot = 0.0
                    try:
                        prot = float(a[7] or 0)
                    except (TypeError, ValueError):
                        prot = 0.0
                    for pp in sp["pins"]:
                        if pp["id"] != a[1]:
                            continue
                        ex, ey = T(pp["x"], pp["y"])
                        bx, by = T(pp["x"] + math.cos(math.radians(prot))
                                   * plen,
                                   pp["y"] + math.sin(math.radians(prot))
                                   * plen)
                        elems.append(
                            f'<line x1="{ex:.1f}" y1="{-ey:.1f}" '
                            f'x2="{bx:.1f}" y2="{-by:.1f}" '
                            f'stroke="#000000" stroke-width="{lw}"/>')
                        cgrow(ex, ey)
                        cgrow(bx, by)
                        if cfg["show"]["nc"] and \
                                (c["cid"] + (pp.get("id") or "")) \
                                in sh["no_connect"]:
                            s_ = cfg["sizes"].get("nc_arm", lw * 3.5)
                            nc = cfg["colors"]["nc"]
                            nw_ = cfg["sizes"].get("nc_width_factor", 1.2)
                            elems.append(
                                f'<line x1="{ex-s_:.1f}" y1="{-(ey-s_):.1f}'
                                f'" x2="{ex+s_:.1f}" y2="{-(ey+s_):.1f}" '
                                f'stroke="{nc}" stroke-width="{lw*nw_}"/>'
                                f'<line x1="{ex-s_:.1f}" y1="{-(ey+s_):.1f}'
                                f'" x2="{ex+s_:.1f}" y2="{-(ey-s_):.1f}" '
                                f'stroke="{nc}" stroke-width="{lw*nw_}"/>')
                        break
            except Exception:
                continue

        # 符号内 NAME/NUMBER 文本（官方规则：未显示过则 X/Y=null）
        want_lbl = ("NAME" if cfg["show"]["pin_names"] else "") + \
                   ("NUMBER" if cfg["show"]["pin_numbers"] else "")
        for a in pin_label_attrs:
            try:
                if a[3] not in want_lbl:
                    continue
                if a[7] is None or a[8] is None or not str(a[4]):
                    continue
                lx_, ly_ = T(float(a[7]), float(a[8]))
                prot = 0.0
                try:
                    prot = float(a[9] or 0)
                except (TypeError, ValueError):
                    prot = 0.0
                f = _font_of(sfs, a[10], cfg)
                elems.append(txt(lx_, ly_, str(a[4]), f,
                                 rot=prot if prot % 360 else None))
                cgrow(lx_, ly_)
            except Exception:
                continue

        if not drew_graph:
            n_nograph += 1
            pin_pts = []
            if sp:
                for pp in sp["pins"]:
                    if parts and pp.get("part") != part:
                        continue
                    pin_pts.append(T(pp["x"], pp["y"]))
            if pin_pts:
                xs = [p[0] for p in pin_pts]
                ys = [p[1] for p in pin_pts]
                comp_bbox = [min(xs), min(ys), max(xs), max(ys)]
            else:
                comp_bbox = [cx - 80, cy - 80, cx + 80, cy + 80]
            if cfg["show"]["fallback_box"]:
                fb = cfg["colors"]["fallback"]
                elems.append(
                    f'<rect x="{comp_bbox[0]:.0f}" '
                    f'y="{-comp_bbox[3]:.0f}" '
                    f'width="{comp_bbox[2]-comp_bbox[0]:.0f}" '
                    f'height="{comp_bbox[3]-comp_bbox[1]:.0f}" '
                    f'fill="{cfg["colors"]["fallback_fill"]}" '
                    f'stroke="{fb}" stroke-width="{lw}" '
                    f'stroke-dasharray='
                    f'"{cfg.get("fallback_box", {}).get("dasharray", "24,16")}"/>')

        # 实例属性绘制 = 符号模板显示位 ∪ 实例显示位，值按同名覆盖：
        # 位置优先级：实例 attr_disp > 模板 sym_attr_disp；
        # 文本 = showKey/showValue 决定画键/值（值取实例优先，模板兜底）
        des = c.get("designator")
        dev_desc = dmap.get(c.get("device_uuid") or "", ("", "", ""))[2]
        inst_val = c["attrs"].get("Value")
        val = inst_val or parse_value(dev_desc).get("value") or ""
        pend_des = bool(des)
        pend_val = bool(val)

        dev_attrs = {}
        if c.get("device_uuid"):
            try:
                dev_attrs = db.device_attrs(c["device_uuid"]) or {}
            except Exception:
                dev_attrs = {}

        def resolve(text_v):
            """属性公式（官方 Name='={Value}' 实证 32 例）：
            ={Key} 整体引用 / {Key} 内联引用；解析链 实例attrs->
            device attrs->符号模板值；解析失败保留字面。"""
            if not isinstance(text_v, str) or "{" not in text_v:
                return text_v

            def lookup(k):
                v = c["attrs"].get(k)
                if v is None or str(v) == "":
                    v = dev_attrs.get(k)
                if v is None or str(v) == "":
                    v = sym_attr_vals.get(k)
                return None if v is None else str(v)

            m = re.fullmatch(r"=\{([^{}]+)\}", text_v)
            if m:
                v = lookup(m.group(1))
                return v if v is not None else text_v
            return re.sub(r"\{([^{}]+)\}",
                          lambda mm: lookup(mm.group(1))
                          if lookup(mm.group(1)) is not None
                          else mm.group(0), text_v)

        def draw_one(key, text_v, pos, sid, sk, sv, rot, local=False):
            text_v = resolve(text_v)
            if text_v is None or str(text_v) == "":
                return False
            parts_txt = []
            if sk:
                parts_txt.append(str(key))
            if sv:
                parts_txt.append(str(text_v))
            if not parts_txt:
                return False
            # 样式 ID 每文档独立：模板属性(local)用符号 sfs 表，
            # 实例属性用页 page_fs 表——混用会取到错误字号/颜色
            fs_tab = sfs if local else page_fs
            f = _font_of(fs_tab, sid, cfg)
            f["color"] = fs_tab.get(sid, {}).get("color") or "#000000"
            label = (str(key) + "=" + parts_txt[1]) \
                if (sk and sv and len(parts_txt) > 1) else parts_txt[0]
            px_, py_ = (pos["x"], pos["y"])
            if local:
                # 模板显示位是符号局部坐标，必须过实例变换
                px_, py_ = T(pos["x"], pos["y"])
                rot = (rot or 0) + rot360
            elems.append(txt(px_, py_, label, f,
                             rot=rot if rot % 360 else None))
            grow(px_, py_)
            return True

        merged_keys = set(sym_attr_disp.keys()) | set(c["attrs"].keys())
        merged_keys.add("Designator")
        for key in sorted(merged_keys):
            inst_info = attr_disp.get((c["cid"], str(key)))
            tmpl = sym_attr_disp.get(str(key))
            text_v = c["attrs"].get(key)
            if key == "Designator":
                text_v = des
            elif key == "Value" and text_v is None:
                text_v = val
            if key == "Symbol" or key == "Device":
                # uuid 绑定属性不作为文本画（模板里通常也未显示）
                continue
            if inst_info is not None:
                ok = draw_one(key, text_v, inst_info,
                              inst_info["sid"], inst_info["show_key"],
                              inst_info["show_val"],
                              inst_info["rot"] or 0, local=False)
            elif tmpl is not None:
                v = text_v if text_v not in (None, "") else tmpl["tmpl"]
                ok = draw_one(key, v, tmpl, tmpl["sid"],
                              tmpl["show_key"], tmpl["show_val"],
                              tmpl["rot"], local=True)
            else:
                continue
            if ok:
                if key == "Designator":
                    pend_des = False
                if key == "Value":
                    pend_val = False
        if comp_bbox[0] is not None and (pend_des or pend_val):
            mx = (comp_bbox[0] + comp_bbox[2]) / 2
            df = {"size": cfg["sizes"]["default_font"],
                  "color": cfg["colors"]["designator_fallback"],
                  "bold": True, "italic": False, "halign": 1.0,
                  "valign": 2.0}
            if pend_des:
                elems.append(txt(mx, comp_bbox[1] - lw * 2, des, df))
                grow(comp_bbox[0], comp_bbox[1] - lw * 6)
                grow(comp_bbox[2], comp_bbox[1])
            if pend_val:
                vf = {"size": cfg["sizes"]["default_font"],
                      "color": cfg["colors"]["value_fallback"],
                      "bold": False, "italic": False,
                      "halign": 1.0, "valign": 0.0}
                elems.append(txt(mx, comp_bbox[3] + lw * 8, val, vf))
                grow(comp_bbox[0], comp_bbox[3] + lw * 10)
                grow(comp_bbox[2], comp_bbox[3])
        if cfg["show"]["dnp"] and c.get("dnp") \
                and comp_bbox[0] is not None:
            dc = cfg["colors"]["dnp"]
            elems.append(
                f'<rect x="{comp_bbox[0]:.0f}" y="{-comp_bbox[3]:.0f}" '
                f'width="{comp_bbox[2]-comp_bbox[0]:.0f}" '
                f'height="{comp_bbox[3]-comp_bbox[1]:.0f}" fill="none" '
                f'stroke="{dc}" '
                f'stroke-width="{lw*cfg["sizes"].get("dnp_width_factor", 2)}" '
                f'stroke-dasharray="'
                f'{cfg.get("dnp", {}).get("dasharray", "40,24")}"/>')
            elems.append(txt(comp_bbox[0], comp_bbox[3] + lw * 20,
                             cfg.get("dnp", {}).get("label", "[DNP]"),
                             {"size": cfg["sizes"]["default_font"],
                              "color": dc, "bold": True, "italic": False}))
        for x, y in ((comp_bbox[0], comp_bbox[1]),
                     (comp_bbox[2], comp_bbox[3])):
            if x is not None:
                grow(x, y)

    # ── 结点 / 网络名（按存储位置）/ 页文本 ──
    jr = cfg["sizes"].get("junction_r", lw * 2)
    jmin = cfg.get("junction_min_wires", 3)
    for (px, py), n in seg_count.items():
        if n >= jmin:
            elems.insert(0,
                         f'<circle cx="{px:.0f}" cy="{-py:.0f}" '
                         f'r="{jr:.0f}" '
                         f'fill="{cfg["colors"]["junction"]}"/>')
    if cfg["show"]["net_labels"]:
        for nx, ny, nrot, nm, sid in net_disp[:cfg["limits"]["max_labels"]]:
            f = _font_of(page_fs, sid, cfg)
            elems.append(txt(nx, ny, nm, f,
                             rot=nrot if nrot % 360 else None))
            grow(nx, ny)
    if cfg["show"]["texts"]:
        for tx, ty, trot, s, f in texts:
            elems.append(txt(tx, ty, s, f,
                             rot=trot if trot % 360 else None))
            grow(tx, ty)

    # ── 组装 SVG ──
    m = 300
    if bbox_all[0] is None:
        out("页面无几何内容")
        sys.exit(1)
    vx0, vy0 = bbox_all[0] - m, bbox_all[1] - m
    vw = (bbox_all[2] - bbox_all[0]) + 2 * m
    vh = (bbox_all[3] - bbox_all[1]) + 2 * m
    svg = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'viewBox="{vx0:.0f} {vy0:.0f} {vw:.0f} {vh:.0f}" '
        f'font-family="{cfg.get("fonts", {}).get("default_family", "Consolas, monospace")}">\n'
        f'<rect x="{vx0:.0f}" y="{vy0:.0f}" width="{vw:.0f}" '
        f'height="{vh:.0f}" fill="#ffffff"/>\n'
        + "\n".join(elems) + "\n</svg>\n")

    o = getattr(args, "output", None)
    disp = sh["title"]
    for u_, t_, s_, dt_ in db.sheets():
        if u_ == page:
            disp = t_ or disp
            break
    if not o:
        safe = re.sub(r'[\\/:*?"<>|]+', "_",
                      f"{db.project_name()}_{disp}")[:80]
        o = f"{safe}.svg"
    with open(o, "w", encoding="utf-8") as f:
        f.write(svg)
    out(f"[render] 页「{disp}」: 元件 {len(sh['components'])} "
        f"(无图形退化 {n_nograph}), 导线 {len(wires)}, "
        f"网络标签 {len(net_disp)}")
    out(f"[render] 输出: {o} ({len(svg)//1024} KB)")


def cmd_docs(db, args):
    """文档清单（含时间/编辑代理）：创建、最后编辑、ticket/段数。
    审查用途：识别历史残留副本页（updated 更旧 + ticket 显著更小）、
    最近改动页（版本对比入口）。"""
    rows = db.doc_metas()
    rows.sort(key=lambda r: (r.get("updated") or "", r.get("ticket") or 0),
              reverse=True)
    if getattr(args, "json", False):
        outj(rows)
        return
    out(f"{'类型':4s} {'图/板':12s} {'标题':20s} {'创建':15s} "
        f"{'最后编辑':15s} {'编辑人':10s} {'ticket':6s} 备注")
    for r in rows:
        dt = r.get("docType")
        t = {1: "页", 3: "PCB", "SCH_PAGE": "页", "SCH": "图",
             "PCB": "PCB", "BOARD": "板"}.get(dt, str(dt))
        usr = r.get("user") or "-"
        if r.get("user_uuid"):
            usr += f"[{r['user_uuid'][:8]}]"
        out(f"{t:4s} {str(r.get('schematic') or '')[:12]:12s} "
            f"{str(r.get('title') or '')[:20]:20s} "
            f"{str(r.get('created') or '-')[:15]:15s} "
            f"{str(r.get('updated') or '-')[:15]:15s} "
            f"{usr[:18]:18s} "
            f"{str(r.get('ticket') or '-'):6s} "
            f"{str(r.get('note') or '')}")


def cmd_datasheets(db, args):
    """提取 Datasheet URL 清单（经后端方法，LcedaDB/EproDB 均支持）。"""
    rows = db.datasheet_rows()
    if args.json:
        outj(rows)
        return
    if not rows:
        out("无 Datasheet 记录")
    for r in rows:
        out(f"{r['device']:28s} {r['url']}")


def cmd_attrs(db, args):
    page = resolve_page(db, args.sheet, getattr(args, "schematic", None), args.json)
    if page is None:
        out(f"未找到页: {args.sheet}")
        sys.exit(2)
    sheet = parse_sheet(db, page)
    if sheet is None:
        out(f"未找到页: {args.sheet}")
        sys.exit(2)
    seen = set()
    rows = []
    # 页标题块（e1）属性优先
    for name, val in sheet["attrs"].items():
        if val == "":
            continue
        rows.append({"name": name, "value": val, "component": "(页标题块)"})
        if not args.json:
            out(f"{name:24s} = {val}")
    for c in sheet["components"]:
        for name, val in c["attrs"].items():
            key = (name, val)
            if key in seen:
                continue
            seen.add(key)
            rows.append({"name": name, "value": val, "component": c.get("designator") or c["cid"]})
            if not args.json:
                out(f"{name:24s} = {val}")
    if args.json:
        outj(rows)


def cmd_devmap(db, args):
    dev = db.device_map()
    rows = []
    for u in sorted(dev):
        t, d, ds = dev[u]
        rows.append({"uuid": u, "title": t, "display": d, "description": ds})
        if not args.json:
            out(f"{u[:8]}  {t:24s} {d:24s} {ds[:60]}")
    if args.json:
        outj(rows)


def cmd_raw(db, args):
    page = resolve_page(db, args.sheet, getattr(args, "schematic", None), args.json)
    if page is None:
        out(f"未找到页: {args.sheet}")
        sys.exit(2)
    text = db.sheet_text(page)
    if text is None:
        out(f"未找到页: {args.sheet}")
        sys.exit(2)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(text)
        out(f"written: {args.output}")
    else:
        out(text)


def main():
    # Windows 下默认统一 stdout/stderr 编码为 UTF-8（避免 stderr GBK 警告与 stdout UTF-8
    # 混流导致 PowerShell 捕获按 GBK 解码乱码）；若调用方显式设置 PYTHONIOENCODING 则尊重。
    if sys.platform == "win32" and not os.environ.get("PYTHONIOENCODING"):
        for _stream in (sys.stdout, sys.stderr):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    ap = argparse.ArgumentParser(description="立创EDA专业版 .eprj2 / 在线工程 原理图读取工具")
    ap.add_argument("--eprj", action="append", default=None,
                    help="工程文件路径（.eprj2 SQLite 或 .epro ZIP），可多次(单工程或关联多工程)")
    ap.add_argument("--cdp", action="store_true",
                    help="在线阅读模式：直接通过 CDP 读取当前立创 EDA 打开的云端/在线工程（无需本地 .eprj2）")
    ap.add_argument("--cdp-port", type=int, default=9222,
                    help="在线阅读模式 CDP 端口（默认 9222）")
    ap.add_argument("--cdp-window", default=None,
                    help="在线阅读模式下按窗口标题子串选择目标窗口")
    ap.add_argument("--no-cache", action="store_true",
                    help="禁用新版加密 .eprj2 的本地解密缓存")
    ap.add_argument("--json", action="store_true",
                    help="结构化 JSON 输出（供脚本消费）")
    ap.add_argument("--json-report", action="store_true",
                    help="JSON 报告(data/diagnostics/complete)；完整性仅指本查询已观察的CBB引用问题")
    ap.add_argument("--strict", action="store_true",
                    help="本查询发现CBB引用/覆盖缺口时退出3；不代表已完成电气验证")
    ap.add_argument("--cbb-map", action="append", default=None,
                    help="CBB 实例位号=模板页名（如 CBB1=_CBB_LDO_TPS7A3001_2LAYER），"
                         "端口自动匹配歧义时显式指定，可多次")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="列出板与页").set_defaults(fn=cmd_list)
    sub.add_parser("boards", help="列出每页的 @Board Name/@Page Name").set_defaults(fn=cmd_boards)

    p = sub.add_parser("tree", help="工程层级树: 板→原理图(页)/PCB + 游离实体")
    p.set_defaults(fn=cmd_tree)

    p = sub.add_parser("components", help="列出页内元件(设计符/型号/值)")
    p.add_argument("sheet", nargs="?", default=None)
    p.add_argument("--board", default=None,
                   help="按板过滤(优先匹配 schematic 名，未命中时回退 @Board Name)")
    p.set_defaults(fn=cmd_components)

    p = sub.add_parser("texts", help="页内文本注释(设计意图/调试备注)")
    p.add_argument("sheet")
    p.add_argument("--schematic", default=None, help="指定板名解决同名页")
    p.set_defaults(fn=cmd_texts)

    p = sub.add_parser("nets", help="页内网络连接(stub端点归属元件)")
    p.add_argument("sheet")
    p.add_argument("--schematic", default=None, help="指定板名解决同名页")
    p.add_argument("--no-global", action="store_true",
                   help="别名只按本页合并(默认跨页全局合并，较慢)")
    p.set_defaults(fn=cmd_nets)

    p = sub.add_parser("pinmap", help="精确引脚网络表(实例坐标+PIN坐标精确匹配)")
    p.add_argument("page")
    p.add_argument("--designator", default=None, help="只输出指定元件")
    p.add_argument("--schematic", default=None, help="指定板名解决同名页")
    p.add_argument("--no-domain", action="store_true",
                   help="不做连通域网络名推断(仅原始网络名)")
    p.add_argument("--no-global", action="store_true",
                   help="别名只按本页合并(默认跨页全局合并，较慢)")
    p.add_argument("--real-only", action="store_true",
                   help="过滤内部合成节点(PORT*/SHORT*)，仅保留真实器件")
    p.set_defaults(fn=cmd_pinmap)

    p = sub.add_parser("pins", help="引脚级网络表(designator→网络,连通域精确方案)")
    p.add_argument("sheet")
    p.add_argument("--schematic", default=None, help="指定板名解决同名页")
    p.add_argument("--no-global", action="store_true",
                   help="别名只按本页合并(默认跨页全局合并，较慢)")
    p.set_defaults(fn=cmd_pins)

    sub.add_parser("netlist", help="跨页网络归并").set_defaults(fn=cmd_netlist)

    p = sub.add_parser("netfind", help="全局同网络查询(引脚级)：网络名->所有页连接点(支持批量)")
    p.add_argument("net", nargs="+", help="一个或多个网络名")
    p.add_argument("--board", default=None,
                   help="按板过滤(优先匹配 schematic 名，未命中时回退 @Board Name)")
    p.set_defaults(fn=cmd_netfind)

    p = sub.add_parser("trace", help="链路追踪：从设计符沿网络BFS展开相连元件")
    p.add_argument("designator")
    p.add_argument("--depth", type=int, default=5)
    p.add_argument("--board", default=None,
                   help="限定起始板(优先匹配 schematic 名，未命中时回退 @Board Name)")
    p.add_argument("--no-power", action="store_true",
                   help="跳过电源/地网络(GND/AGND/VCC/3.3V等)")
    p.add_argument("--real-only", action="store_true",
                   help="过滤内部合成节点(PORT*/SHORT*)，仅保留真实器件")
    p.add_argument("--link", action="append", default=None,
                   help="连接器桥，可多次。两种写法：\n"
                        "  跨工程:     0:H2<->1:H2  (工程索引:设计符)\n"
                        "  同工程跨板: <板名>:H2<-><板名>:H3\n"
                        "跨板默认不连通（LCEDA 规则），只有显式声明才打通同名网")
    p.set_defaults(fn=cmd_trace)

    p = sub.add_parser("link-check", help="多工程连接器对核对(网络逐pin一致候选)")
    p.set_defaults(fn=cmd_link_check)

    p = sub.add_parser("find", help="Designator 反查(元件所在页/板/网络)")
    p.add_argument("designator")
    p.add_argument("--raw", action="store_true",
                   help="raw 模式下不解析网络归属(更快)")
    p.set_defaults(fn=cmd_find)

    p = sub.add_parser("search", help="跨页正则搜索")
    p.add_argument("pattern")
    p.add_argument("--case", action="store_true")
    p.set_defaults(fn=cmd_search)

    p = sub.add_parser("bom", help="按器件归并全工程物料清单")
    p.add_argument("--board",
                   help="按板过滤(优先匹配 schematic 名，未命中时回退 @Board Name)")
    p.add_argument("--bom-only", action="store_true",
                   help="仅保留 Add into BOM=yes 的器件")
    p.add_argument("--exclude-nc", action="store_true",
                   help="按严格 NC/DNP 语义进一步剔除未贴装器件（并报告冲突位号）")
    p.set_defaults(fn=cmd_bom)

    sub.add_parser("datasheets", help="从 attributes 表导出 Datasheet URL 清单"
                   ).set_defaults(fn=cmd_datasheets)

    sub.add_parser("pcbsch", help="PCB↔SCH 器件核对(Unique ID 映射: 反标/漏布局)").set_defaults(fn=cmd_pcbsch)

    p = sub.add_parser("polar", help="极性器件清单(D/LED/TVS: 阳极/阴极网络归一, 未归一附 datasheet)")
    p.set_defaults(fn=cmd_polar)

    p = sub.add_parser("review", help="电气规则审查(R1~R4: 端子包络vs钳位件/串联件能力/电源轨/反相极性)")
    p.add_argument("--rules", default=None,
                   help="只跑指定规则(逗号分隔, 如 R1,R4; 默认全部启用项)")
    p.add_argument("--config", default=None, help="规则配置 json(默认 review_rules.json)")
    p.add_argument("--table", action="store_true",
                   help="附端子电气包络表(R5 规格书雏形)")
    p.add_argument("--blocks", action="store_true",
                   help="附电路块识别结果(第1层: kind/置信度/成员/依据)")
    p.add_argument("--blocks-cap", action="store_true", dest="blocks_cap",
                   help="列出块识别/公式注册表能力(含验证状态与来源)")
    p.add_argument("--netlist", default=None, metavar="位号",
                   help="导出该驱动块邻域的 SPICE 网表(第2层)到 stdout")
    p.add_argument("--pages", default=None, help="限定页(逗号分隔)")
    p.set_defaults(fn=cmd_review)

    sub.add_parser("docs", help="文档清单(创建/最后编辑时间、ticket/段数——残留副本页判别)").set_defaults(fn=cmd_docs)

    p = sub.add_parser("render", help="原理图页渲染为 SVG(字体/文字位置取自工程存储)")
    p.add_argument("sheet")
    p.add_argument("--schematic", default=None, help="指定板名解决同名页")
    p.add_argument("-o", "--output", default=None, help="输出 SVG 路径(默认自动命名)")
    p.add_argument("--config", default=None,
                   help="渲染配置 JSON(颜色/字号/显示项)；缺省自动加载工具目录"
                        " render_config.json")
    p.add_argument("--no-labels", action="store_true", help="不画网络名标签")
    p.add_argument("--no-texts", action="store_true",
                   help="不画页内文本注释(大段说明会遮挡审查)")
    p.add_argument("--pin-numbers", action="store_true",
                   help="画引脚名/号(默认关，减少视觉噪声)")
    p.set_defaults(fn=cmd_render)

    p = sub.add_parser("attrs", help="导出页的全部属性(含@标题块)")
    p.add_argument("sheet")
    p.add_argument("--schematic", default=None, help="指定板名解决同名页")
    p.set_defaults(fn=cmd_attrs)

    sub.add_parser("devmap", help="导出 devices/components 表").set_defaults(fn=cmd_devmap)

    p = sub.add_parser("raw", help="输出页的原始 NDJSON")
    p.add_argument("sheet")
    p.add_argument("-o", "--output")
    p.add_argument("--schematic", default=None, help="指定板名解决同名页")
    p.set_defaults(fn=cmd_raw)

    args = ap.parse_args()
    if args.json_report:
        if args.cmd in ("raw", "render") or (args.cmd == "review" and args.netlist):
            ap.error("--json-report 不适用于 raw/render 或 review --netlist 文本导出")
        args.json = True
    _set_cbb_map(args.cbb_map)
    if args.cdp:
        import atexit
        from online_cdp import export_online_epro2, OnlineCdpError
        try:
            tmp_epro2, _audit = export_online_epro2(
                port=args.cdp_port, window=args.cdp_window
            )
        except OnlineCdpError as e:
            out(f"在线模式连接/导出失败: {e}")
            sys.exit(1)
        atexit.register(lambda p=tmp_epro2: os.path.exists(p) and os.remove(p))
        paths = [tmp_epro2]
    elif args.eprj:
        paths = args.eprj
    else:
        p0 = find_eprj(None)
        paths = [p0] if p0 else []
    if not paths:
        out("未找到 .eprj2，请用 --eprj 指定路径，或使用 --cdp 直接读取在线工程")
        sys.exit(1)
    def open_db(p):
        result = detect_backend(p)
        if result == "DECRYPT_NEW":
            # 新版加密 .eprj2：解密 → 缓存/临时 .epro2 → Epro2DB
            if getattr(args, "no_cache", False):
                print(f"[lceda_reader] 检测到新版加密 .eprj2，正在解密(已禁用缓存)...", file=sys.stderr)
            else:
                print(f"[lceda_reader] 检测到新版加密 .eprj2，检查缓存/解密...", file=sys.stderr)
            decrypted_path = _decrypt_new_eprj2(
                p, use_cache=not getattr(args, "no_cache", False))
            print(f"[lceda_reader] 就绪 → {decrypted_path}",
                  file=sys.stderr)
            return Epro2DB(decrypted_path)
        print(f"[lceda_reader] 格式: {result.FORMAT_NAME} | 文件: {p}",
              file=sys.stderr)
        return result(p)

    try:
        dbs = [open_db(p) for p in paths]
    except UnsupportedFormatError as e:
        out(f"不支持的工程格式: {e}")
        sys.exit(1)
    except Exception as e:
        out(f"无法打开工程: {e}")
        sys.exit(1)
    args.eprj_paths = paths
    def dispatch():
        if len(dbs) == 1:
            args.fn(dbs[0], args)
        else:
            # 多工程：命令需支持多工程（netfind/link-check/trace/find/search 等）
            multi = getattr(args, 'fn', None)
            if multi in (cmd_netfind, cmd_link_check, cmd_trace, cmd_find, cmd_search):
                args.dbs = dbs
                if not args.json:
                    for i, p in enumerate(paths):
                        out(f"工程{i} = {p}")
                multi(dbs, args)
            else:
                out("多工程模式仅支持 netfind/link-check/trace/find/search，当前命令不支持")
                sys.exit(1)

    try:
        if not args.json_report:
            dispatch()
            if args.strict and any(db.diagnostics for db in dbs):
                sys.exit(3)
            return

        # 选择新报告协议时才包装；默认 --json 的数组/对象形状保持兼容。
        import contextlib
        import io
        captured = io.StringIO()
        query_exit = 0
        with contextlib.redirect_stdout(captured):
            try:
                dispatch()
            except SystemExit as exc:
                query_exit = exc.code if isinstance(exc.code, int) else 1
        issues = [dict(issue, project_index=i) for i, db in enumerate(dbs)
                  for issue in db.diagnostics]
        raw_output = captured.getvalue()
        try:
            data = json.loads(raw_output)
        except (ValueError, TypeError):
            data = None
            issues.append({"code": "QUERY_OUTPUT_NOT_JSON", "severity": "error",
                           "affects_completeness": True, "message": raw_output.strip()})
            query_exit = query_exit or 1
        complete = query_exit == 0 and not issues
        # 报告里显式写出"同一物理网络的多个名字"（别名组），供下游核对；
        # 别名闭包已纳入本次查询范围（见 completeness_scope）。
        alias_seen = {}

        def _walk_alias(o):
            if isinstance(o, dict):
                al = o.get("aliases") or o.get("resolved_nets")
                if isinstance(al, list) and len(al) > 1:
                    names = sorted({str(x) for x in al if x})
                    if len(names) > 1:
                        alias_seen[tuple(names)] = names
                for v in o.values():
                    _walk_alias(v)
            elif isinstance(o, list):
                for v in o:
                    _walk_alias(v)

        _walk_alias(data)
        outj({"schema_version": 1, "query": args.cmd, "data": data,
              "diagnostics": issues, "complete": complete,
              "completeness_scope":
                  "observed_query_errors_cbb_reference_coverage_and_alias_closure",
              "alias_groups": [list(k) for k in sorted(alias_seen)],
              "semantic_validation": "not_assessed", "query_exit_code": query_exit})
        if query_exit:
            sys.exit(query_exit)
        if args.strict and not complete:
            sys.exit(3)
    finally:
        # 释放文件句柄（Windows 下未关闭会锁住工程文件；见 SchemaBackend.close）
        for db in dbs:
            db.close()


if __name__ == "__main__":
    main()
