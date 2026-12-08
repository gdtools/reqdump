#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
请求回显服务 (Request Dump)

  /get_test   GET/POST/...  记录并存回显该请求的全部内容
  /post_test  GET/POST/...  同上
  /history                  最近 100 条请求的可视化页面（JSON 高亮、逐条折叠）
  /history.json             最近 100 条请求的原始 JSON
  /favicon.ico              204

单条记录上限 500,000 字节：超限的请求直接忽略（不记录、不回显、不显示），返回 413。

监听 0.0.0.0:666  ·  仅依赖标准库
"""

import base64
import json
import os
import socket
import sys
import threading
import time
import urllib.parse
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "0.0.0.0"
PORT = 666
MAX_HISTORY = 100
MAX_BODY = 500 * 1000               # 单条记录上限 500,000 字节，超限直接忽略
MAX_DISPLAY_STR = 4000              # 页面上单个超长字符串截断显示（全文用复制按钮）
HIST_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "history.json")

TZ = timezone(timedelta(hours=8))   # 中国标准时间
ECHO_PATHS = {"/get_test", "/post_test"}

_lock = threading.Lock()
_history = deque(maxlen=MAX_HISTORY)
_seq = 0


class OversizeError(Exception):
    """请求体或整条记录超过 MAX_BODY，无需记录。"""

    def __init__(self, size):
        super().__init__("record too large: %d bytes" % size)
        self.size = size


# --------------------------------------------------------------------------
# 存储
# --------------------------------------------------------------------------
def _load_history():
    global _seq
    try:
        with open(HIST_FILE, "r", encoding="utf-8") as f:
            items = json.load(f)
        if isinstance(items, list):
            for it in items[-MAX_HISTORY:]:
                _history.append(it)
            if _history:
                _seq = max(int(it.get("id", 0)) for it in _history)
    except FileNotFoundError:
        pass
    except Exception as e:
        print("[warn] 历史文件读取失败: %r" % (e,))


def _save_history():
    try:
        with open(HIST_FILE, "w", encoding="utf-8") as f:
            json.dump(list(_history), f, ensure_ascii=False, indent=1)
    except Exception as e:
        print("[warn] 历史文件写入失败: %r" % (e,))


def add_record(rec):
    global _seq
    with _lock:
        _seq += 1
        rec["id"] = _seq
        _history.append(rec)
        _save_history()
    return rec


def snapshot():
    with _lock:
        return list(_history)


def clear_history():
    with _lock:
        _history.clear()
        _save_history()


# --------------------------------------------------------------------------
# 解析辅助
# --------------------------------------------------------------------------
def parse_cookies(header_value):
    out = {}
    for part in (header_value or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out.setdefault(k.strip(), []).append(urllib.parse.unquote_plus(v.strip()))
    return {k: (v[0] if len(v) == 1 else v) for k, v in out.items()}


def parse_query(qs):
    if not qs:
        return {}
    flat = urllib.parse.parse_qs(qs, keep_blank_values=True)
    nested = urllib.parse.parse_qs(qs, keep_blank_values=True, separator="&")
    # 支持 a[b]=1 这类括号写法
    out = {}
    for k, v in flat.items():
        val = v[0] if len(v) == 1 else v
        if k.endswith("]") and "[" in k:
            base, sub = k.split("[", 1)
            sub = sub[:-1]
            if sub:
                out.setdefault(base, {})[sub] = val
                continue
        out[k] = val
    return out


def parse_body(raw, content_type):
    """返回 (json_obj 或 None, form 字典 或 None, 文本 或 None)"""
    if not raw:
        return None, None, None
    ct = (content_type or "").lower()
    try:
        if "json" in ct:
            return json.loads(raw.decode("utf-8", "replace")), None, None
        if "x-www-form-urlencoded" in ct:
            raw_form = urllib.parse.parse_qs(raw.decode("utf-8", "replace"),
                                             keep_blank_values=True)
            return None, {k: (v[0] if len(v) == 1 else v) for k, v in raw_form.items()}, None
        if ct.startswith("multipart/form-data"):
            bnd = None
            for seg in content_type.split(";"):
                seg = seg.strip()
                if seg.lower().startswith("boundary="):
                    bnd = seg.split("=", 1)[1].strip('"')
            if bnd:
                form = {}
                for chunk in raw.split(b"--" + bnd.encode()):
                    if b"--\r\n" not in chunk and b"--" not in chunk:
                        continue
                    head, _, body = chunk.partition(b"\r\n\r\n")
                    name = None
                    for line in head.split(b"\r\n"):
                        if line.lower().startswith(b"content-disposition"):
                            for seg in line.decode("utf-8", "replace").split(";"):
                                seg = seg.strip()
                                if seg.startswith("name="):
                                    name = seg[5:].strip('"')
                    if name:
                        body = body.rstrip(b"\r\n")
                        fileish = b"filename=" in head
                        form[name] = ("<文件 %d 字节>" % len(body)) if fileish \
                            else body.decode("utf-8", "replace")
                exposed = {k: v for k, v in form.items() if k != "csrf"}
                return None, exposed, None
        text = raw.decode("utf-8", "replace")
        return None, None, text
    except Exception:
        return None, None, None


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d%s" % (n, unit)) if unit == "B" else ("%.1f%s" % (n, unit))
        n /= 1024.0
    return "%dB" % n


def limit_label(n):
    """上限展示：十进制千分位字节数 + 括号内便于阅读的单位，避免 1024 进制歧义。"""
    grouped = "{:,}".format(n)
    if n % 1000000 == 0:
        nice = "%dMB" % (n // 1000000)
    elif n % 1000 == 0:
        nice = "%dK" % (n // 1000)
    else:
        nice = human_size(n)
    if nice.replace(" ", "") == grouped.replace(" ", "").replace(",", ""):
        return "%s 字节" % grouped
    return "%s 字节（%s）" % (grouped, nice)


# --------------------------------------------------------------------------
# JSON -> HTML（带语法高亮，特殊字符正确转义）
# --------------------------------------------------------------------------
def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def jhtml(obj, level=0):
    pad = "  " * level
    nxt = "  " * (level + 1)
    if isinstance(obj, dict):
        if not obj:
            return "{}"
        rows = []
        for k, v in obj.items():
            rows.append('%s<span class="j-k">"%s"</span><span class="j-p">: </span>%s'
                        % (nxt, esc(k), jhtml(v, level + 1)))
        return '<span class="j-b">{</span>\n' + '<span class="j-p">,</span>\n'.join(rows) \
               + '\n' + pad + '<span class="j-b">}</span>'
    if isinstance(obj, (list, tuple)):
        if not obj:
            return "[]"
        rows = ["%s%s" % (nxt, jhtml(v, level + 1)) for v in obj]
        return '<span class="j-b">[</span>\n' + '<span class="j-p">,</span>\n'.join(rows) \
               + '\n' + pad + '<span class="j-b">]</span>'
    if isinstance(obj, str):
        if len(obj) > MAX_DISPLAY_STR:
            head = obj[:MAX_DISPLAY_STR]
            return ('<span class="j-s">"%s"</span>'
                    '<span class="j-cut">… 已截断，共 %d 字符（点“复制该请求原始 JSON”取全文）</span>'
                    ' <span class="j-s">"…"</span>') % (esc(head), len(obj))
        return '<span class="j-s">"%s"</span>' % esc(obj)
    if isinstance(obj, bool):
        return '<span class="j-null">%s</span>' % ("true" if obj else "false")
    if obj is None:
        return '<span class="j-null">null</span>'
    return '<span class="j-n">%s</span>' % esc(obj)


# --------------------------------------------------------------------------
# 页面
# --------------------------------------------------------------------------
CSS = """
:root{
  --bg:#0f1216; --card:#161b22; --card2:#1b2129; --line:#263039;
  --fg:#e6edf3; --dim:#8b949e; --accent:#58a6ff;
  --get:#3fb950; --post:#d29922; --other:#a371f7;
  --j-k:#7ee787; --j-s:#a5d6ff; --j-n:#ffa657; --j-null:#ff7b72;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
  font:14px/1.5 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;}
a{color:var(--accent);text-decoration:none}
.wrap{max-width:1080px;margin:0 auto;padding:28px 20px 90px}
h1{font-size:20px;margin:0 0 6px;font-weight:600;letter-spacing:.3px}
.sub{color:var(--dim);font-size:13px;margin-bottom:22px}
.sub code{background:var(--card2);padding:2px 6px;border-radius:5px;color:var(--accent);
  font-family:ui-monospace,Consolas,monospace}
.bar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:18px}
.btn{background:var(--card2);border:1px solid var(--line);color:var(--fg);
  padding:6px 12px;border-radius:7px;font-size:13px;cursor:pointer;transition:.15s}
.btn:hover{border-color:var(--accent);color:var(--accent)}
.pill{background:var(--card2);border:1px solid var(--line);border-radius:999px;
  padding:4px 11px;font-size:12px;color:var(--dim)}
.pill b{color:var(--fg);font-weight:600}
details.req{background:var(--card);border:1px solid var(--line);border-radius:10px;
  margin-bottom:10px;overflow:hidden}
details.req[open]{border-color:#31465c}
summary{list-style:none;cursor:pointer;padding:11px 14px;display:flex;
  gap:10px;align-items:center;flex-wrap:wrap;user-select:none}
summary::-webkit-details-marker{display:none}
summary:hover{background:var(--card2)}
.caret{color:var(--dim);font-size:10px;transition:transform .18s;display:inline-block;width:10px}
details.req[open] .caret{transform:rotate(90deg)}
.m{font:600 11px/1 ui-monospace,Consolas,monospace;padding:4px 7px;border-radius:5px;
  letter-spacing:.5px}
.m.get{background:rgba(63,185,80,.16);color:var(--get)}
.m.post{background:rgba(210,153,34,.18);color:var(--post)}
.m.other{background:rgba(163,113,247,.18);color:var(--other)}
.pth{font-family:ui-monospace,Consolas,monospace;color:var(--fg)}
.gap{flex:1}
.meta{color:var(--dim);font-size:12px;font-family:ui-monospace,Consolas,monospace}
.idx{color:#4d5866;font-family:ui-monospace,Consolas,monospace;font-size:12px;min-width:34px}
.inner{padding:0 14px 14px;border-top:1px solid var(--line)}
.h3{font-size:12px;color:var(--dim);letter-spacing:.6px;text-transform:uppercase;
  margin:14px 0 7px;font-weight:600}
table.kv{width:100%;border-collapse:collapse;font-size:12.5px}
table.kv td{padding:5px 8px;border-bottom:1px solid #1f262e;vertical-align:top}
table.kv td.k{color:var(--dim);white-space:nowrap;width:1%;font-family:ui-monospace,Consolas,monospace}
table.kv td.v{font-family:ui-monospace,Consolas,monospace;word-break:break-all;color:#cdd9e5}
.code{background:#0b0e12;border:1px solid var(--line);border-radius:8px;
  padding:12px 14px;font:12.5px/1.62 ui-monospace,Consolas,monospace;
  white-space:pre;overflow:auto;max-height:520px;tab-size:2}
.j-k{color:var(--j-k)} .j-s{color:var(--j-s)} .j-n{color:var(--j-n)}
.j-b{color:#b0b8c4} .j-p{color:#5c6875} .j-null{color:var(--j-null)}
.j-cut{color:#6b7480;font-style:italic}
.empty{text-align:center;padding:70px 20px;color:var(--dim);border:1px dashed var(--line);
  border-radius:12px}
.empty .big{font-size:34px;margin-bottom:10px;opacity:.5}
.tip{color:var(--dim);font-size:12px;margin-bottom:16px}
.foot{position:fixed;left:0;right:0;bottom:0;background:rgba(15,18,22,.9);
  border-top:1px solid var(--line);padding:9px 20px;text-align:center;color:#4d5866;font-size:12px;
  backdrop-filter:blur(6px)}
"""

JS = """
function toggleAll(open){
  document.querySelectorAll('details.req').forEach(function(d){
    if(open) d.setAttribute('open',''); else d.removeAttribute('open');
  });
}
function copyRaw(id){
  var b = document.getElementById('btn-'+id);
  fetch('/history.json').then(function(r){ return r.json(); }).then(function(list){
    var hit = list.find(function(x){ return x.id === id; });
    if(!hit){ alert('该记录已不在历史中（可能已被后续请求挤出）'); return; }
    var txt = JSON.stringify(hit, null, 2);
    return navigator.clipboard.writeText(txt).then(function(){
      if(b){var o=b.textContent; b.textContent='已复制 ✓'; setTimeout(function(){b.textContent=o;},1300);}
    });
  }).catch(function(){ alert('复制失败，请手动选择文本'); });
}
async function clearAll(){
  if(!confirm('确定清空全部历史记录？')) return;
  await fetch('/history/clear',{method:'POST'});
  location.reload();
}
(function(){
  var sp = new URLSearchParams(location.search);
  var ex = (sp.get('expand')||'').toLowerCase();
  var all = document.querySelectorAll('details.req');
  if(!all.length) return;
  if(ex === 'all'){
    toggleAll(true);
  } else if(ex === 'last'){
    all[0].setAttribute('open','');
    all[0].scrollIntoView({block:'start'});
  }
  var h = (location.hash||'').replace('#','');
  if(h){
    var t = document.getElementById('req-'+h);
    if(t){ t.setAttribute('open',''); t.scrollIntoView({block:'start'}); }
  }
})();
"""


def method_class(m):
    m = m.upper()
    if m == "GET":
        return "get"
    if m == "POST":
        return "post"
    return "other"


def render_history(items):
    total = len(items)
    out = []
    out.append("""<!doctype html><html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>请求历史 · reqdump</title><style>%s</style></head><body>
<div class="wrap">
<h1>请求历史</h1>
<div class="sub">最近 <b>%d</b> 条（上限 %d 条 · 单条上限 %s）· 回显端点
 <code>%s</code> <code>%s</code> · <a href="/history.json">查看原始 JSON</a></div>
<div class="bar">
  <button class="btn" onclick="toggleAll(true)">全部展开</button>
  <button class="btn" onclick="toggleAll(false)">全部折叠</button>
  <button class="btn" onclick="location.reload()">刷新</button>
  <button class="btn" onclick="clearAll()">清空</button>
  <span class="pill">共 <b id="cnt">%d</b> 条</span>
</div>
<div class="tip">点击任意一行展开该请求的完整内容（请求行 / 请求头 / 查询参数 / 请求体）。</div>
""" % (CSS, total, MAX_HISTORY, limit_label(MAX_BODY), "/get_test", "/post_test", total))

    if not items:
        out.append('<div class="empty"><div class="big">⇢</div>'
                   '还没有收到任何请求<br><br>'
                   '试着发一个：<br><code style="color:#58a6ff">'
                   'curl "http://127.0.0.1:%d/get_test?a=1&amp;b=hello"</code><br>'
                   '<code style="color:#58a6ff">'
                   'curl -X POST "http://127.0.0.1:%d/post_test" -H "Content-Type: application/json" '
                   '-d \'{"k":"v"}\'</code></div>' % (PORT, PORT))

    for it in reversed(items):
        mid = it["id"]
        mc = method_class(it["method"])
        hdrs = it.get("headers", {})
        body_len = it.get("body_length", 0)
        out.append(
            '<details class="req" id="req-%s"><summary>'
            '<span class="caret">▶</span>'
            '<span class="idx">#%s</span>'
            '<span class="m %s">%s</span>'
            '<span class="pth">%s</span>'
            '<span class="gap"></span>'
            '<span class="meta">%s · %s · %s</span>'
            '</summary><div class="inner">'
            % (mid, mid, mc, esc(it["method"]), esc(it["path"]),
               esc(it.get("short_time", "")), esc(it.get("remote_ip", "")),
               human_size(body_len)))

        out.append('<div class="h3">请求行</div><table class="kv">')
        out.append('<tr><td class="k">method</td><td class="v">%s</td></tr>' % esc(it["method"]))
        out.append('<tr><td class="k">path</td><td class="v">%s</td></tr>' % esc(it["path"]))
        out.append('<tr><td class="k">time</td><td class="v">%s</td></tr>' % esc(it.get("time", "")))
        out.append('<tr><td class="k">client</td><td class="v">%s</td></tr>' % esc(it.get("client", "")))
        out.append('<tr><td class="k">http</td><td class="v">%s</td></tr>' % esc(it.get("http_version", "")))
        if it.get("forwarded_for"):
            out.append('<tr><td class="k">x-forwarded-for</td><td class="v">%s</td></tr>'
                       % esc(it["forwarded_for"]))
        out.append('</table>')

        if it.get("query"):
            out.append('<div class="h3">查询参数</div><table class="kv">')
            for k, v in it["query"].items():
                if isinstance(v, dict):
                    v = "{%s}" % ", ".join("%s: %s" % (a, b) for a, b in v.items())
                elif isinstance(v, list):
                    v = "[" + ", ".join(str(x) for x in v) + "]"
                out.append('<tr><td class="k">%s</td><td class="v">%s</td></tr>'
                           % (esc(k), esc(v)))
            out.append('</table>')

        out.append('<div class="h3">请求头 (%d)</div><table class="kv">' % len(hdrs))
        for k, v in hdrs.items():
            out.append('<tr><td class="k">%s</td><td class="v">%s</td></tr>'
                       % (esc(k), esc(v)))
        out.append('</table>')

        if it.get("cookies"):
            out.append('<div class="h3">Cookie</div><table class="kv">')
            for k, v in it["cookies"].items():
                out.append('<tr><td class="k">%s</td><td class="v">%s</td></tr>'
                           % (esc(k), esc(v)))
            out.append('</table>')

        body_obj = it.get("body")
        out.append('<div class="h3">请求体 <span style="text-transform:none;'
                   'color:#4d5866">(%s)</span></div>' % esc(human_size(body_len)))
        if body_obj is None:
            out.append('<div class="code" style="color:#4d5866">（无请求体）</div>')
        else:
            out.append('<div class="code">%s</div>' % jhtml(body_obj))

        out.append(
            '<div style="margin-top:12px"><button class="btn" id="btn-%s" '
            'onclick="copyRaw(%s)">复制该请求原始 JSON</button></div>'
            '</div></details>' % (mid, mid)
        )

    out.append('<div class="foot">reqdump · %s:%d · 内存 + history.json 持久化</div>'
               '</div><script>%s</script></body></html>' % (HOST, PORT, JS))
    return "".join(out)


LANDING = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>reqdump</title>
<style>%s</style></head><body><div class="wrap">
<h1>reqdump</h1>
<div class="sub">收到什么就回显什么，记录最近 %d 条 · 单条上限 %s，超限直接忽略（不记录 / 不回显 / 不显示）</div>
<table class="kv" style="margin-bottom:20px">
<tr><td class="k">GET/POST</td><td class="v">/get_test &nbsp;·&nbsp; /post_test&nbsp;&nbsp;→ 回显该请求全部内容（JSON）</td></tr>
<tr><td class="k">GET</td><td class="v">/history &nbsp;→ 可视化页面（折叠 + 高亮）</td></tr>
<tr><td class="k">GET</td><td class="v">/history.json &nbsp;→ 原始 JSON 数组</td></tr>
</table>
<div class="bar"><a class="btn" href="/history">打开请求历史 →</a></div>
<div class="code">curl "http://127.0.0.1:%d/get_test?foo=bar"
curl -X POST "http://127.0.0.1:%d/post_test" -H "Content-Type: application/json" -d '{"name":"demo_value"}'</div>
<div class="foot">reqdump · %s:%d</div></div></body></html>""" % (CSS, MAX_HISTORY, limit_label(MAX_BODY), PORT, PORT, HOST, PORT)


# --------------------------------------------------------------------------
# 处理器
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "reqdump/1.0"
    protocol_version = "HTTP/1.1"

    # ---- 基础工具 ----
    def log_message(self, fmt, *args):
        sys.stdout.write("%s  %s\n" % (datetime.now(TZ).strftime("%H:%M:%S"),
                                       fmt % args))
        sys.stdout.flush()

    def _send(self, code, ctype, payload, extra=None):
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _not_found(self):
        body = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>404 · reqdump</title><style>%s</style></head><body><div class="wrap">
<h1>404 · %s %s</h1>
<div class="sub">该路径未定义。可用端点：</div>
<table class="kv"><tr><td class="k">/get_test</td><td class="v">回显请求（任意方法）</td></tr>
<tr><td class="k">/post_test</td><td class="v">回显请求（任意方法）</td></tr>
<tr><td class="k">/history</td><td class="v">请求历史页面</td></tr>
<tr><td class="k">/history.json</td><td class="v">原始 JSON</td></tr></table>
<div class="bar" style="margin-top:18px"><a class="btn" href="/history">打开请求历史 →</a></div>
</div></body></html>""" % (CSS, esc(self.command), esc(self.path))
        self._send(404, "text/html; charset=utf-8", body)

    # ---- 读请求体（含 chunked）----
    def _read_body(self):
        """读取请求体。超过 MAX_BODY 时把剩余数据丢弃（保持 keep-alive 不断流）
        再抛出 OversizeError，由调用方返回 413 且不入库。"""
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks = []
            total = 0
            oversize = False
            while True:
                line = self.rfile.readline(65537).strip()
                if not line:
                    break
                try:
                    size = int(line.split(b";")[0], 16)
                except ValueError:
                    break
                if size == 0:
                    while True:
                        t = self.rfile.readline(65537)
                        if t in (b"\r\n", b"\n", b""):
                            break
                    break
                total += size
                if total > MAX_BODY:
                    oversize = True        # 继续读完，但不留存
                if not oversize:
                    chunks.append(self.rfile.read(size))
                else:
                    remaining = size
                    while remaining > 0:
                        remaining -= len(self.rfile.read(min(remaining, 65536)))
                self.rfile.read(2)
            if oversize:
                raise OversizeError(total)
            return b"".join(chunks)

        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            return b""
        if n > MAX_BODY:
            # 声明长度已超限：把 body 抽干，避免连接错位，然后拒绝
            remaining = n
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
            raise OversizeError(n)
        return self.rfile.read(n)

    # ---- 组装一条记录 ----
    def _build_record(self):
        raw = self._read_body()
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = parsed.query

        hdr = {}
        for k, v in self.headers.items():
            hdr[k] = v

        body_json, body_form, body_text = parse_body(
            raw, self.headers.get("Content-Type", ""))

        body_obj = None
        if body_json is not None:
            body_obj = body_json
        elif body_form is not None:
            body_obj = body_form
        elif raw:
            try:
                txt = raw.decode("utf-8")
                body_obj = {"_raw_text": txt}
            except UnicodeDecodeError:
                body_obj = {"_binary_base64": base64.b64encode(raw).decode("ascii"),
                            "_note": "非 UTF-8 文本，已转 base64"}

        now = datetime.now(TZ)
        rec = {
            "time": now.strftime("%Y-%m-%d %H:%M:%S.%f")[:23] + " +08:00",
            "short_time": now.strftime("%H:%M:%S"),
            "method": self.command,
            "path": path,
            "raw_path": self.path,
            "http_version": self.request_version,
            "remote_ip": self.client_address[0],
            "client": "%s:%d" % (self.client_address[0], self.client_address[1]),
            "forwarded_for": self.headers.get("X-Forwarded-For") or "",
            "query_string": qs,
            "query": parse_query(qs),
            "headers": hdr,
            "cookies": parse_cookies(self.headers.get("Cookie")),
            "content_type": self.headers.get("Content-Type", ""),
            "content_length": self.headers.get("Content-Length", ""),
            "body_length": len(raw),
            "body": body_obj,
        }
        # 整条记录（含请求头、Cookie、路径）也不得超过上限
        approx = len(json.dumps(rec, ensure_ascii=False).encode("utf-8"))
        if approx > MAX_BODY:
            raise OversizeError(approx)
        rec["record_size"] = approx
        return rec

    # ---- 各方法 ----
    def _echo(self):
        try:
            rec = self._build_record()
        except OversizeError as e:
            return self._too_large(e.size)
        add_record(rec)
        payload = json.dumps(
            {"ok": True, "received": rec},
            ensure_ascii=False, indent=2).encode("utf-8")
        self._send(200, "application/json; charset=utf-8", payload,
                   {"X-Reqdump-Id": str(rec["id"])})

    def _too_large(self, size):
        """超限请求：不记录、不回显、不显示，只告知被丢弃。"""
        body = json.dumps({
            "ok": False,
            "ignored": True,
            "reason": "record too large",
            "limit_bytes": MAX_BODY,
            "received_bytes": size,
            "hint": "请求未记录，也不会出现在 /history 中",
        }, ensure_ascii=False, indent=2).encode("utf-8")
        self._send(413, "application/json; charset=utf-8", body,
                   {"X-Reqdump-Ignored": "oversize"})

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path in ECHO_PATHS:
            return self._echo()
        if path == "/history":
            return self._send(200, "text/html; charset=utf-8",
                              render_history(snapshot()))
        if path == "/history.json":
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps(snapshot(), ensure_ascii=False, indent=2))
        if path == "/favicon.ico":
            return self._send(204, "image/x-icon", b"")
        if path in ("/", "/index.html"):
            return self._send(200, "text/html; charset=utf-8", LANDING)
        return self._not_found()

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path in ECHO_PATHS:
            return self._echo()
        if path == "/history/clear":
            clear_history()
            return self._send(200, "application/json; charset=utf-8",
                              b'{"ok":true}')
        if path in ("/history", "/history.json", "/"):
            # 这些路径上的 POST 也只做响应，不入库，避免页面自身污染
            self._read_body()
            return self.do_GET()
        return self._echo()   # 其它路径：依然回显，方便随手测试

    def _any(self):
        if urllib.parse.urlsplit(self.path).path in ECHO_PATHS:
            return self._echo()
        try:
            self._read_body()
        except OversizeError as e:
            return self._too_large(e.size)
        return self._not_found()

    do_PUT = do_PATCH = do_DELETE = _any

    def do_HEAD(self):
        path = urllib.parse.urlsplit(self.path).path
        if path in ECHO_PATHS:
            try:
                rec = self._build_record()
            except OversizeError as e:
                self.send_response(413)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", "0")
                self.send_header("X-Reqdump-Ignored", "oversize")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                return
            add_record(rec)
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", "0")
            self.send_header("X-Reqdump-Id", str(rec["id"]))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            return
        if path == "/favicon.ico":
            return self._send(204, "image/x-icon", b"")
        if path in ("/", "/index.html"):
            return self._send(200, "text/html; charset=utf-8", LANDING)
        if path == "/history":
            return self._send(200, "text/html; charset=utf-8", render_history(snapshot()))
        if path == "/history.json":
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps(snapshot(), ensure_ascii=False, indent=2))
        return self._not_found()

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods",
                         "GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()


class DumpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    port = PORT
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            pass
    _load_history()
    srv = DumpServer((HOST, port), Handler)
    try:
        lan = socket.gethostbyname(socket.gethostname())
    except Exception:
        lan = "<本机IP>"
    print("=" * 62)
    print("  reqdump 已启动   PID %d" % os.getpid())
    print("  监听   http://%s:%d" % (HOST, port))
    print("  本机   http://127.0.0.1:%d" % port)
    print("  局域网 http://%s:%d" % (lan, port))
    print("  -" * 0 + "-" * 60)
    print("  回显   /get_test   /post_test")
    print("  历史   /history    /history.json")
    print("  上限   保留 %d 条 · 单条 %s · 超限忽略并返回 413"
          % (MAX_HISTORY, limit_label(MAX_BODY)))
    print("  已载入历史 %d 条" % len(_history))
    print("=" * 62)
    sys.stdout.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[stop] 已退出")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
