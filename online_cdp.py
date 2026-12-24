"""纯在线 CDP 导出器：直接从运行中的立创 EDA 专业版提取在线/云端工程为标准 .epro2。

不依赖本地 .eprj2 SQLite 文件；对未公开的内部对象（SCH.gVars.projectMgr.* 等）
强制做客户端版本核对、存在性探测与显式告警，并在缺失时优雅降级到官方 _EXTAPI_ROOT_ API。
"""
import base64
import hashlib
import json
import os
import re
import socket
import struct
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile

# 经过实测验证兼容 SCH.gVars.projectMgr 内部结构的客户端版本前缀
TESTED_VERSION_PREFIXES = ("3.2.", "4.1.")


class OnlineCdpError(RuntimeError):
    pass


class _SimpleWS:
    """零第三方依赖的最小 RFC6455 客户端，专用于本机 CDP。"""

    def __init__(self, ws_url, timeout=30):
        u = urllib.parse.urlparse(ws_url)
        host = u.hostname or "127.0.0.1"
        port = u.port or 80
        path = u.path + ("?" + u.query if u.query else "")
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise OnlineCdpError("CDP WebSocket 握手意外断开")
            buf += chunk
        self._buf = buf.split(b"\r\n\r\n", 1)[1]

    def _read_exact(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise OnlineCdpError("CDP WebSocket 读取断开")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def send_json(self, obj):
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        ln = len(payload)
        if ln < 126:
            header.append(0x80 | ln)
        elif ln < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", ln))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", ln))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv_text(self):
        chunks = []
        while True:
            b1, b2 = self._read_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", self._read_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else None
            data = self._read_exact(ln)
            if mask:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if opcode == 0x8:
                raise OnlineCdpError("CDP WebSocket 已关闭")
            if opcode == 0x9:  # ping -> pong
                self.sock.sendall(b"\x8A\x80" + os.urandom(4))
                continue
            if opcode in (0x1, 0x0):
                chunks.append(data)
                if fin:
                    return b"".join(chunks).decode("utf-8", errors="replace")

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


class _CdpSession:
    def __init__(self, port=9222, window=None, timeout=60):
        url = f"http://127.0.0.1:{port}/json/list"
        try:
            raw = urllib.request.urlopen(url, timeout=5).read().decode("utf-8")
        except Exception as e:
            raise OnlineCdpError(
                f"无法连接立创 EDA CDP 端口 127.0.0.1:{port}（请确认带 "
                f"--remote-debugging-port={port} 启动）: {e}"
            )
        targets = [t for t in json.loads(raw) if t.get("type") == "page"]
        if not targets:
            raise OnlineCdpError(f"CDP 127.0.0.1:{port} 无可用 page 窗口")
        target = targets[0]
        if window:
            for t in targets:
                if window.lower() in (t.get("title") or "").lower():
                    target = t
                    break
            else:
                titles = " | ".join(t.get("title", "") for t in targets)
                raise OnlineCdpError(f"未找到标题含 {window!r} 的窗口: {titles}")
        self.target = target
        self.ws = _SimpleWS(target["webSocketDebuggerUrl"], timeout=timeout)
        self._tid = 100
        self.ws.send_json({"id": 1, "method": "Runtime.enable"})
        try:
            self.ws.recv_text()
        except Exception:
            pass

    def eval_await(self, expr, timeout=120):
        self._tid += 1
        tid = self._tid
        old_to = self.ws.sock.gettimeout()
        self.ws.sock.settimeout(timeout)
        try:
            self.ws.send_json({
                "id": tid,
                "method": "Runtime.evaluate",
                "params": {
                    "expression": expr,
                    "returnByValue": True,
                    "awaitPromise": True,
                },
            })
            t0 = time.time()
            while time.time() - t0 < timeout:
                msg = json.loads(self.ws.recv_text())
                if msg.get("id") == tid:
                    r = msg.get("result", {})
                    if "exceptionDetails" in r:
                        raise OnlineCdpError(
                            "JS 异常: "
                            + json.dumps(r["exceptionDetails"], ensure_ascii=False)[:300]
                        )
                    return r.get("result", {}).get("value")
            raise OnlineCdpError(f"CDP evaluate 超时 ({timeout}s)")
        finally:
            self.ws.sock.settimeout(old_to)

    def close(self):
        self.ws.close()


def _parse_client_version(title):
    s = title or ""
    m = re.search(r"-\s*V(\d+\.\d+(?:\.\d+)*)\s*$", s, re.IGNORECASE)
    if m:
        return m.group(1)
    matches = re.findall(r"\bV(\d+\.\d+(?:\.\d+)*)\b", s, re.IGNORECASE)
    return matches[-1] if matches else None


def _classify_editor_mode(mode_str):
    u = str(mode_str or "").upper()
    if "HALF_OFFLINE" in u:
        return "half_offline"
    if "OFFLINE" in u:
        return "offline"
    if "ONLINE" in u:
        return "online"
    return "unknown"


def probe_runtime_and_warn(sess, stream=sys.stderr):
    """核对客户端版本并探测未公开内部对象，输出显式警告并返回审计字典。"""
    info = sess.eval_await("""(async function(){
      const has = fn => { try { return !!fn(); } catch(e) { return false; } };
      const pm = (typeof SCH !== 'undefined' && SCH.gVars) ? SCH.gVars.projectMgr : null;
      return {
        title: document.title || '',
        editorMode: String(window.PRO_EDITOR_MODE || ''),
        url: String(location.href || ''),
        hasExtApi: typeof _EXTAPI_ROOT_ !== 'undefined',
        probes: {
          docMemoryManager: has(() => SCH.docMemoryManager.getOrInitDoc),
          sheetCache: has(() => pm.sheetCache.sheet),
          symbolCache: has(() => pm.componentCache.symbol),
          deviceCache: has(() => pm.componentCache.device),
          instanceAttrMgr: has(() => pm.instanceAttrMgr)
        }
      };
    })()""")
    title = info.get("title") or sess.target.get("title") or ""
    editor_mode = info.get("editorMode") or ""
    mode_kind = _classify_editor_mode(editor_mode)
    ver = _parse_client_version(title)
    probes = info.get("probes") or {}
    warnings = []

    if mode_kind in ("half_offline", "offline"):
        warnings.append(
            f"当前客户端运行在 {mode_kind} 模式（PRO_EDITOR_MODE={editor_mode!r}），"
            f"导出的是本地/半离线工程而非纯云端工作区。"
        )

    if not info.get("hasExtApi"):
        raise OnlineCdpError("当前窗口未加载官方 _EXTAPI_ROOT_（请先在立创 EDA 中打开工程）")

    tested = bool(ver and any(ver.startswith(p) for p in TESTED_VERSION_PREFIXES))
    if not ver:
        warnings.append(
            f"未能从窗口标题解析立创 EDA 客户端版本号（title={title!r}）；"
            f"已验证版本前缀={list(TESTED_VERSION_PREFIXES)}，内部缓存读取可能存在兼容性风险。"
        )
    elif not tested:
        warnings.append(
            f"当前立创 EDA 版本 V{ver} 不在已验证兼容清单 {list(TESTED_VERSION_PREFIXES)} 中；"
            f"将先探针校验未公开内部对象（SCH.gVars.projectMgr.*），异常时自动降级。"
        )

    missing = [k for k, ok in probes.items() if not ok]
    if missing:
        warnings.append(
            f"检测到未公开内部对象缺失/变更: {missing}（客户端 V{ver or 'unknown'}）。"
            f"已降级跳过缺失项：若缺 symbolCache/deviceCache 将影响引脚/器件属性解析，"
            f"若缺 instanceAttrMgr 将影响复用模块(CBB)母图位号映射。"
        )
    else:
        warnings.append(
            f"已使用未公开内部对象（SCH.gVars.projectMgr.*）补全符号/器件/实例元数据"
            f"（客户端 V{ver or 'unknown'}，探针 5/5 通过）。"
        )

    for w in warnings:
        print(f"[lceda_online_cdp] 注意: {w}", file=stream)

    return {
        "clientVersion": ver,
        "editorMode": editor_mode,
        "modeKind": mode_kind,
        "url": info.get("url") or "",
        "tested": tested,
        "testedPrefixes": list(TESTED_VERSION_PREFIXES),
        "probes": probes,
        "warnings": warnings,
    }


def export_online_epro2(out_path=None, port=9222, window=None, local_eprj=None, quiet=False):
    """从运行中的立创 EDA 导出标准 .epro2。

    - local_eprj=None：纯在线模式，通过官方 dmt_Project.getCurrentProjectInfo() 构建工程树，
      零本地 .eprj2 依赖。
    - local_eprj=<path>：混合模式，从本地 .eprj2 明文表读结构树（兼容旧加密本地工程）。
    返回 (out_path, audit_dict)。
    """
    log_stream = open(os.devnull, "w") if quiet else sys.stderr
    sess = _CdpSession(port=port, window=window)
    try:
        # 优先走官方公开 API：sys_FileManager.getProjectFile（纯在线模式，零未公开内部对象，
        # 保留原始大小写页名、真实编辑时间戳/作者与完整 PCB 文档）
        if not local_eprj:
            try:
                off = sess.eval_await("""(async function(){
                  if (typeof _EXTAPI_ROOT_ === 'undefined' || !_EXTAPI_ROOT_.sys_FileManager ||
                      typeof _EXTAPI_ROOT_.sys_FileManager.getProjectFile !== 'function') {
                    return null;
                  }
                  const info = await _EXTAPI_ROOT_.dmt_Project.getCurrentProjectInfo();
                  if (!info) return null;
                  const stem = (info.friendlyName || info.name || 'online_project');
                  const f = await _EXTAPI_ROOT_.sys_FileManager.getProjectFile(stem, '', 'epro2');
                  if (!f || !f.arrayBuffer) return null;
                  const ab = await f.arrayBuffer();
                  const u8 = new Uint8Array(ab);
                  let bin = '';
                  const chunk = 0x8000;
                  for (let i = 0; i < u8.length; i += chunk) {
                    bin += String.fromCharCode.apply(null, u8.subarray(i, i + chunk));
                  }
                  return {
                    title: stem,
                    docTitle: document.title || '',
                    editorMode: String(window.PRO_EDITOR_MODE || ''),
                    url: String(location.href || ''),
                    size: u8.length,
                    b64: btoa(bin)
                  };
                })()""", timeout=180)
                if off and off.get("b64"):
                    stem = re.sub(r'[\\/:*?"<>|]+', "_", off.get("title") or "online_project").strip() or "online_project"
                    if not out_path:
                        fd, out_path = tempfile.mkstemp(prefix=f"lceda_online_{stem}_", suffix=".epro2")
                        os.close(fd)
                    raw_bytes = base64.b64decode(off["b64"])
                    with open(out_path, "wb") as fp:
                        fp.write(raw_bytes)
                    ver = _parse_client_version(off.get("docTitle") or sess.target.get("title") or "")
                    editor_mode = off.get("editorMode") or ""
                    mode_kind = _classify_editor_mode(editor_mode)
                    warnings = []
                    if mode_kind in ("half_offline", "offline"):
                        warnings.append(
                            f"当前客户端运行在 {mode_kind} 模式（PRO_EDITOR_MODE={editor_mode!r}），"
                            f"导出的是本地/半离线工程而非纯云端工作区。"
                        )
                        print(f"[lceda_online_cdp] 注意: {warnings[-1]}", file=log_stream)
                    audit = {
                        "method": "official_getProjectFile",
                        "clientVersion": ver,
                        "editorMode": editor_mode,
                        "modeKind": mode_kind,
                        "url": off.get("url") or "",
                        "tested": bool(ver and any(ver.startswith(p) for p in TESTED_VERSION_PREFIXES)),
                        "testedPrefixes": list(TESTED_VERSION_PREFIXES),
                        "bytes": len(raw_bytes),
                        "counts": {"bytes": len(raw_bytes)},
                        "warnings": warnings,
                    }
                    print(
                        f"[lceda_online_cdp] 官方 API 导出完成: {stem} "
                        f"(mode={mode_kind}, {len(raw_bytes)} B) -> {out_path}",
                        file=log_stream,
                    )
                    return out_path, audit
                print(
                    "[lceda_online_cdp] 注意: 官方 sys_FileManager.getProjectFile 返回空，回退内部缓存抓取",
                    file=log_stream,
                )
            except Exception as e:
                print(
                    f"[lceda_online_cdp] 注意: 官方 sys_FileManager.getProjectFile 失败（{e}），回退内部缓存抓取",
                    file=log_stream,
                )

        audit = probe_runtime_and_warn(sess, stream=log_stream)
        probes = audit["probes"]

        # 1. 构建工程结构树（在线走官方 API，本地走 SQLite）
        if local_eprj:
            import sqlite3
            conn = sqlite3.connect(f"file:{local_eprj}?mode=ro", uri=True)
            st = json.loads(
                conn.execute("SELECT structure FROM project_structures").fetchone()[0]
            )
            conn.close()
            stem = os.path.splitext(os.path.basename(local_eprj))[0]
        else:
            proj = sess.eval_await("""(async function(){
              const p = await _EXTAPI_ROOT_.dmt_Project.getCurrentProjectInfo();
              if (!p) return null;
              return {
                uuid: p.uuid || '',
                title: p.friendlyName || p.name || 'online_project',
                data: (p.data || []).map((b, idx) => ({
                  uuid: b.uuid || ('board_' + idx),
                  title: b.name || ('Board' + idx),
                  zIndex: idx,
                  schematic: b.schematic ? {
                    uuid: b.schematic.uuid,
                    name: b.schematic.name || b.name || 'SCH',
                    pages: (b.schematic.page || []).map(s => ({
                      uuid: s.uuid,
                      title: s.title || s.name || s.uuid
                    }))
                  } : null,
                  pcb: b.pcb ? {
                    uuid: b.pcb.uuid,
                    title: b.pcb.name || b.name || 'PCB'
                  } : null
                }))
              };
            })()""")
            if not proj:
                raise OnlineCdpError("未能获取当前在线工程信息（请先在立创 EDA 中打开工程）")
            stem = re.sub(r'[\\/:*?"<>|]+', "_", proj["title"]).strip() or "online_project"
            st = {"boards": {}, "schematics": {}, "sheets": {}, "pcbs": {}}
            for b in proj.get("data", []):
                bu = b["uuid"]
                st["boards"][bu] = {
                    "uuid": bu, "title": b["title"], "zIndex": b["zIndex"]
                }
                if b.get("schematic"):
                    su = b["schematic"]["uuid"]
                    st["schematics"][su] = {
                        "uuid": su, "name": b["schematic"]["name"], "board": bu
                    }
                    for pg in b["schematic"].get("pages", []):
                        st["sheets"][pg["uuid"]] = {
                            "uuid": pg["uuid"],
                            "title": pg["title"],
                            "parent": su,
                        }
                if b.get("pcb"):
                    pu = b["pcb"]["uuid"]
                    st["pcbs"][pu] = {
                        "uuid": pu, "title": b["pcb"]["title"], "board": bu
                    }

        segments = []
        ticket = [50000]

        def add_doc(doc_uuid, doc_type, meta_body=None, content=None):
            segments.append(
                json.dumps({"type": "DOCHEAD", "ticket": ticket[0]}, ensure_ascii=False)
                + "||"
                + json.dumps({"docType": doc_type, "uuid": doc_uuid}, ensure_ascii=False)
                + "|"
            )
            ticket[0] += 1
            if meta_body:
                segments.append(
                    json.dumps({"type": "META", "ticket": ticket[0], "id": "META"}, ensure_ascii=False)
                    + "||"
                    + json.dumps(meta_body, ensure_ascii=False)
                    + "|"
                )
                ticket[0] += 1
            if content:
                for ln in content.rstrip("\n").split("\n"):
                    segments.append(ln)

        for b in st.get("boards", {}).values():
            add_doc(b["uuid"], "BOARD", {
                "title": b.get("title") or b["uuid"], "zIndex": b.get("zIndex")
            })
        for su, s in st.get("schematics", {}).items():
            add_doc(su, "SCH", {
                "title": s.get("name") or su, "board": s.get("board") or ""
            })
        for p in st.get("pcbs", {}).values():
            add_doc(p["uuid"], "PCB", {
                "title": p.get("title") or p["uuid"], "board": p.get("board") or ""
            })

        def batch_get_doc_source(keys):
            results = {}
            for bi in range(0, len(keys), 5):
                batch = keys[bi:bi + 5]
                js_items = []
                for k in batch:
                    js_items.append(
                        f"try {{ var dm = await SCH.docMemoryManager.getOrInitDoc({json.dumps(k)});"
                        f" var sc = dm.consistencyImpl.getSourceCode();"
                        f" if (sc && sc.then) sc = await sc;"
                        f" out[{json.dumps(k)}] = String(sc||''); }}"
                        f" catch(e) {{ out[{json.dumps(k)}] = ''; }}"
                    )
                expr = "(async function(){ var out={};\n" + "\n".join(js_items) + "\nreturn out; })()"
                r = sess.eval_await(expr, timeout=180)
                if r:
                    results.update(r)
            return results

        # 2. SCH_PAGE 拉取（优先 docMemoryManager，缺失则回退官方 openDocument + getDocumentSource）
        auth_sheets = list(st.get("sheets", {}).keys())
        cached_sheet_keys = set()
        if probes.get("sheetCache"):
            cached_sheet_keys = set(
                sess.eval_await("Object.keys(SCH.gVars.projectMgr.sheetCache.sheet)") or []
            )
        page_results = {}
        if probes.get("docMemoryManager") and auth_sheets:
            page_results = batch_get_doc_source(auth_sheets)

        # 对未能通过 docMemoryManager 拿到的页面，走官方 API 切页读取并还原活动页
        missing_pages = [su for su in auth_sheets if not page_results.get(su)]
        if missing_pages:
            print(
                f"[lceda_online_cdp] 注意: {len(missing_pages)} 页不在内存缓存，改走官方 API 切页读取",
                file=log_stream,
            )
            orig_doc = sess.eval_await("""(async()=>{
              const info = await _EXTAPI_ROOT_.dmt_SelectControl.getCurrentDocumentInfo();
              return info ? info.uuid : null;
            })()""")
            for su in missing_pages:
                txt = sess.eval_await("""(async()=>{
                  await _EXTAPI_ROOT_.dmt_EditorControl.openDocument(%s);
                  await new Promise(r => setTimeout(r, 350));
                  if (_EXTAPI_ROOT_.sys_FileManager && _EXTAPI_ROOT_.sys_FileManager.getDocumentSource) {
                    return String(await _EXTAPI_ROOT_.sys_FileManager.getDocumentSource() || '');
                  }
                  return '';
                })()""" % json.dumps(su), timeout=60)
                if txt:
                    page_results[su] = txt
            if orig_doc:
                try:
                    sess.eval_await(
                        f"(async()=>{{ await _EXTAPI_ROOT_.dmt_EditorControl.openDocument({json.dumps(orig_doc)}); }})()"
                    )
                except Exception:
                    pass

        for su in auth_sheets:
            txt = page_results.get(su)
            if not txt:
                continue
            meta = {}
            if probes.get("sheetCache") and su in cached_sheet_keys:
                meta_raw = sess.eval_await(
                    f"JSON.stringify(SCH.gVars.projectMgr.sheetCache.sheet[{json.dumps(su)}])"
                )
                meta = json.loads(meta_raw) if meta_raw else {}
            if not meta:
                s_info = st["sheets"].get(su, {})
                meta = {"title": s_info.get("title") or su, "parent": s_info.get("parent") or ""}
            else:
                # sheetCache 中 title 有时为小写，优先用 dmt_Project 原始大小写标题
                s_title = st["sheets"].get(su, {}).get("title")
                if s_title and str(meta.get("title", "")).lower() == str(s_title).lower():
                    meta["title"] = s_title
            add_doc(su, "SCH_PAGE", meta, content=txt)

        # 3. SYMBOL 实抓（受探针保护）
        sym_count = 0
        if probes.get("symbolCache") and probes.get("docMemoryManager"):
            sym_keys = sess.eval_await(
                "Object.keys(SCH.gVars.projectMgr.componentCache.symbol)"
            ) or []
            sym_results = batch_get_doc_source(sym_keys)
            for su, txt in sym_results.items():
                if txt:
                    meta_raw = sess.eval_await(
                        f"JSON.stringify(SCH.gVars.projectMgr.componentCache.symbol[{json.dumps(su)}])"
                    )
                    meta = json.loads(meta_raw) if meta_raw else {}
                    add_doc(su, "SYMBOL", meta, content=txt)
                    sym_count += 1

        # 4. DEVICE 合成（受探针保护）
        dev_count = 0
        if probes.get("deviceCache"):
            dev_dump = sess.eval_await("""(function(){
              var d = SCH.gVars.projectMgr.componentCache.device;
              var out = {};
              Object.keys(d).forEach(function(k){
                var v = d[k];
                if (v && v.deviceResult) out[k] = v.deviceResult;
              });
              return out;
            })()""") or {}
            for du, meta in dev_dump.items():
                add_doc(du, "DEVICE", meta)
                dev_count += 1

        # 5. INSTANCE 合成（受探针保护）
        inst_count = 0
        if probes.get("instanceAttrMgr"):
            inst_dump = sess.eval_await("""(function(){
              var ia = SCH.gVars.projectMgr.instanceAttrMgr;
              var out = {};
              ['savedData','unsavedData'].forEach(function(bucket){
                var b = ia[bucket] || {};
                Object.keys(b).forEach(function(k){ try{ out[k] = b[k]; }catch(e){} });
              });
              return out;
            })()""") or {}
            for iu, members in inst_dump.items():
                if len(iu.split("_$")) < 3:
                    continue
                segments.append(
                    json.dumps({"type": "DOCHEAD", "ticket": ticket[0]}, ensure_ascii=False)
                    + "||"
                    + json.dumps({"docType": "INSTANCE", "uuid": iu}, ensure_ascii=False)
                    + "|"
                )
                ticket[0] += 1
                for mid, mval in (members or {}).items():
                    segments.append(
                        json.dumps({"type": "INSTANCE_ATTR", "ticket": ticket[0], "id": mid}, ensure_ascii=False)
                        + "||"
                        + json.dumps(mval, ensure_ascii=False)
                        + "|"
                    )
                    ticket[0] += 1
                inst_count += 1

        # 6. 打包 .epro2
        if not out_path:
            fd, out_path = tempfile.mkstemp(prefix=f"lceda_online_{stem}_", suffix=".epro2")
            os.close(fd)
        epru_text = "\n".join(segments) + "\n"
        audit["counts"] = {
            "boards": len(st.get("boards", {})),
            "schematics": len(st.get("schematics", {})),
            "sheets": len(page_results),
            "symbols": sym_count,
            "devices": dev_count,
            "instances": inst_count,
        }
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "project2.json",
                json.dumps({
                    "title": stem,
                    "cbb_project": False,
                    "editorVersion": f"online_cdp_V{audit['clientVersion'] or 'unknown'}",
                    "internal_api_audit": audit,
                }, ensure_ascii=False, indent=2),
            )
            zf.writestr(stem + ".epru", epru_text)

        print(
            f"[lceda_online_cdp] 导出完成: {stem} (sheets={len(page_results)}, "
            f"symbols={sym_count}, devices={dev_count}, instances={inst_count}) -> {out_path}",
            file=log_stream,
        )
        return out_path, audit
    finally:
        sess.close()
        if quiet:
            log_stream.close()
