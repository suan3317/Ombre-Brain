"""文件区 Web 管理页 —— 浏览器这一侧的门。

- GET  /files                     文件管理页面(需 Dashboard 登录,未登录跳转登录页)
- GET  /api/files/list            JSON 文件列表
- PUT  /api/files/raw?name=xx     上传文件(请求体=文件原始内容,免 multipart 依赖)
- GET  /api/files/download?name=  下载/查看文件
- POST /api/files/delete?name=    删除文件
- GET  /api/files/board           读留言板
- POST /api/files/board?author=   给留言板追加一条(请求体=留言内容)

存储位置: <buckets_dir>/files/ ,与 MCP 端 file_save / file_read / file_list / file_delete
是同一个柜子:这边传的那边能读,那边存的这边能下载。
.md 文件随 GitHub 同步自动备份。
"""

import os
import datetime as _dt

from starlette.requests import Request
from starlette.responses import Response, JSONResponse, HTMLResponse, RedirectResponse

from . import _shared as sh
from . import _ui

try:
    import file_zone as _fz  # type: ignore
except ImportError:  # pragma: no cover
    from .. import file_zone as _fz  # type: ignore

try:
    from visit_clock import is_her_signature  # type: ignore
except ImportError:  # pragma: no cover
    from ..visit_clock import is_her_signature  # type: ignore

_MAX_UPLOAD = 10 * 1024 * 1024  # 网页上传上限 10MB
_BOARD = "留言板.md"              # 留言板文件,与 MCP 端 file_save/file_read 共用


def _root() -> str:
    root = os.path.join(sh.config.get("buckets_dir", "buckets"), "files")
    os.makedirs(root, exist_ok=True)
    return root


def _safe(name: str) -> str:
    """原名或实际名 → files/ 下的绝对路径。和 MCP 端 _fz_safe 走同一套 file_zone 规则(FZ-1)。"""
    root = _root()
    try:
        return _fz.abs_path(root, _fz.resolve_for_read(root, name))
    except _fz.FileNameError:
        raise ValueError(f"非法文件名: {name!r}")


def _listing() -> list[dict]:
    root = _root()
    rows: list[dict] = []
    for r, dirs, fnames in os.walk(root):
        dirs[:] = [d for d in sorted(dirs) if not d.startswith(".")]
        for fn in sorted(fnames):
            if fn.startswith("."):
                continue
            p = os.path.join(r, fn)
            st = os.stat(p)
            rows.append({
                "name": os.path.relpath(p, root).replace("\\", "/"),
                "size": st.st_size,
                "mtime": _dt.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
            })
    return rows


_PAGE = _ui.page_head("文件区 · Ombre Brain") + """<body>
<h1>文件区</h1>
<p class="meta">这里和 MCP 端的 file_save / file_read 是同一个柜子。
你传的文件那边能读,那边存的日记这里能下载。.md 文件随 GitHub 同步自动备份。
<a href="/dashboard">← 返回 Dashboard</a></p>
<div class="card">
  <b>留言板</b> <span class="meta">(files/留言板.md — 两边共用,他 file_read 收信,file_save append 回信)</span>
  <pre id="board" class="board"></pre>
  署名: <input type="text" id="author" value="Silv" size="6">
  <br><textarea id="note" rows="3" style="width:100%;margin:8px 0;"
       placeholder="写给他的话"></textarea>
  <button onclick="post()">留言</button> <span id="bmsg"></span>
</div>
<div class="card">
  <b>上传</b><br><br>
  <input type="file" id="f" multiple>
  子文件夹(可选): <input type="text" id="folder" placeholder="如 diary" size="10">
  <button onclick="up()">上传</button>
  <div id="msg"></div>
</div>
<div class="card"><b>文件列表</b>
  <input type="text" id="q" placeholder="搜索文件名 / 子文件夹…"
         style="margin-left:12px;padding:4px 10px;width:220px;" oninput="render()">
  <table><thead><tr>
    <th onclick="setSort('name')" style="cursor:pointer;user-select:none">文件 <span id="s_name" class="meta"></span></th>
    <th onclick="setSort('size')" style="cursor:pointer;user-select:none">大小 <span id="s_size" class="meta"></span></th>
    <th onclick="setSort('mtime')" style="cursor:pointer;user-select:none">修改时间 <span id="s_mtime" class="meta"></span></th>
    <th></th></tr></thead>
  <tbody id="rows"></tbody></table>
</div>
<script>
let allFiles = [], sortKey = 'mtime', sortDir = -1;
function setSort(k) {
  if (sortKey === k) sortDir = -sortDir; else { sortKey = k; sortDir = (k === 'name') ? 1 : -1; }
  render();
}
async function refresh() {
  const r = await fetch('/api/files/list');
  if (r.status === 401) { location.href = '/dashboard'; return; }
  const data = await r.json();
  allFiles = data.files || [];
  render();
}
function render() {
  for (const k of ['name','size','mtime']) {
    const el = document.getElementById('s_' + k);
    if (el) el.textContent = (sortKey === k) ? (sortDir > 0 ? '▲' : '▼') : '';
  }
  const kw = (document.getElementById('q').value || '').trim().toLowerCase();
  const files = allFiles
    .filter(f => !kw || f.name.toLowerCase().includes(kw))
    .sort((a, b) => {
      const va = a[sortKey], vb = b[sortKey];
      return (va < vb ? -1 : va > vb ? 1 : 0) * sortDir;
    });
  const tb = document.getElementById('rows'); tb.innerHTML = '';
  for (const f of files) {
    const tr = document.createElement('tr');
    const a = document.createElement('a');
    a.href = '/api/files/download?name=' + encodeURIComponent(f.name);
    a.textContent = f.name; a.target = '_blank';
    const td0 = document.createElement('td'); td0.appendChild(a);
    const td1 = document.createElement('td'); td1.textContent = (f.size/1024).toFixed(1) + ' KB';
    const td2 = document.createElement('td'); td2.textContent = f.mtime;
    const td3 = document.createElement('td');
    const dl = document.createElement('a');
    dl.href = '/api/files/download?name=' + encodeURIComponent(f.name) + '&dl=1';
    dl.textContent = '下载'; td3.appendChild(dl);
    td3.appendChild(document.createTextNode(' '));
    const del = document.createElement('button'); del.textContent = '删除'; del.className = 'del';
    del.onclick = async () => {
      if (!confirm('删除 ' + f.name + ' ?')) return;
      await fetch('/api/files/delete?name=' + encodeURIComponent(f.name), {method:'POST'});
      refresh();
    };
    td3.appendChild(del);
    tr.append(td0, td1, td2, td3); tb.appendChild(tr);
  }
  if (!files.length) tb.innerHTML = '<tr><td colspan="4">' + (kw ? '没有匹配的文件。' : '柜子是空的。') + '</td></tr>';
}
async function up() {
  const files = document.getElementById('f').files;
  const folder = document.getElementById('folder').value.trim();
  const msg = document.getElementById('msg');
  if (!files.length) { msg.textContent = '先选文件。'; return; }
  const notes = [];
  for (const file of files) {
    const name = (folder ? folder + '/' : '') + file.name;
    msg.textContent = '上传中: ' + name;
    const r = await fetch('/api/files/raw?name=' + encodeURIComponent(name),
                          {method:'PUT', body:file});
    const j = await r.json();
    if (!r.ok) { msg.textContent = '失败: ' + (j.error || r.status); return; }
    if (j.collided_with) notes.push(j.collided_with + ' 已经有一个不同的文件,' + name + ' 另存为 ' + j.name);
    else if (j.renamed) notes.push(name + ' 存成了 ' + j.name);
  }
  msg.textContent = '全部上传完成。' + (notes.length ? ' ' + notes.join(';') : '');
  document.getElementById('f').value = '';
  refresh();
}
async function loadBoard() {
  const r = await fetch('/api/files/board');
  if (!r.ok) return;
  const j = await r.json();
  const el = document.getElementById('board');
  el.textContent = j.content || '(还没有留言)';
  el.scrollTop = el.scrollHeight;
}
async function post() {
  const note = document.getElementById('note').value.trim();
  const author = document.getElementById('author').value.trim() || 'Silv';
  const bmsg = document.getElementById('bmsg');
  if (!note) { bmsg.textContent = '先写点什么。'; return; }
  const r = await fetch('/api/files/board?author=' + encodeURIComponent(author),
                        {method:'POST', body: note});
  if (!r.ok) { bmsg.textContent = '失败了。'; return; }
  document.getElementById('note').value = ''; bmsg.textContent = '已留言。';
  loadBoard(); refresh();
}
loadBoard();
refresh();
</script></body></html>"""


def register(mcp) -> None:

    @mcp.custom_route("/files", methods=["GET"])
    async def files_page(request: Request) -> Response:
        if sh._require_auth(request) is not None:
            return RedirectResponse("/dashboard")
        return HTMLResponse(_PAGE)

    @mcp.custom_route("/api/files/list", methods=["GET"])
    async def files_list(request: Request) -> Response:
        err = sh._require_auth(request)
        if err:
            return err
        return JSONResponse({"files": _listing()})

    @mcp.custom_route("/api/files/raw", methods=["PUT"])
    async def files_upload(request: Request) -> Response:
        err = sh._require_auth(request)
        if err:
            return err
        name = request.query_params.get("name", "")
        body = await request.body()
        if len(body) > _MAX_UPLOAD:
            return JSONResponse({"error": "文件超过 10MB 上限"}, status_code=413)
        root = _root()
        try:
            target = _fz.resolve_for_write(root, name)
        except ValueError as e:
            return JSONResponse({"error": f"非法文件名: {name!r} ({e})"}, status_code=400)
        os.makedirs(os.path.dirname(target.path), exist_ok=True)
        with open(target.path, "wb") as f:
            f.write(body)
        target.commit()
        return JSONResponse({
            "ok": True,
            "name": target.rel,
            "original": target.original,
            "renamed": target.renamed,
            "collided_with": target.collided_with,
            "size": len(body),
        })

    # v3 Commit D（F 裁定 2026-08-09）：这个端点是 Dashboard 的独立文件查看器
    # ——纯字节流下发，没有任何 HTML 包装层可以注入 derived_freshness 陈旧
    # 警示（浏览器直接把 Content-Disposition: inline 的响应体渲染成纯文本，
    # 不经过 Dashboard 自己的任何模板）。本期跳过，不在这里接 sidecar
    # 查询——MCP 的 file_read（src/server.py _fz_read）已经覆盖了"读文件"
    # 这个使用场景的三入口之一，Dashboard 这个查看器是它的浏览器端镜像，
    # 留空不影响"三入口"这条要求本身的达成。
    @mcp.custom_route("/api/files/download", methods=["GET"])
    async def files_download(request: Request) -> Response:
        err = sh._require_auth(request)
        if err:
            return err
        name = request.query_params.get("name", "")
        try:
            path = _safe(name)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        if not os.path.isfile(path):
            return JSONResponse({"error": "文件不存在"}, status_code=404)
        with open(path, "rb") as f:
            data = f.read()
        fn = os.path.basename(path)
        inline = fn.lower().endswith((".md", ".txt", ".json", ".log"))
        if request.query_params.get("dl") == "1":
            inline = False
        disp = "inline" if inline else "attachment"
        media = "text/plain; charset=utf-8" if inline else "application/octet-stream"
        headers = {"Content-Disposition": f"{disp}; filename*=UTF-8''{__import__('urllib.parse', fromlist=['quote']).quote(fn)}"}
        return Response(content=data, media_type=media, headers=headers)

    @mcp.custom_route("/api/files/board", methods=["GET"])
    async def board_read(request: Request) -> Response:
        err = sh._require_auth(request)
        if err:
            return err
        path = _safe(_BOARD)
        content = ""
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        return JSONResponse({"content": content})

    @mcp.custom_route("/api/files/board", methods=["POST"])
    async def board_post(request: Request) -> Response:
        err = sh._require_auth(request)
        if err:
            return err
        author = (request.query_params.get("author") or "Silv").strip()[:24]
        body = (await request.body()).decode("utf-8", errors="replace").strip()
        if not body:
            return JSONResponse({"error": "留言不能为空"}, status_code=400)
        if len(body) > 20000:
            return JSONResponse({"error": "单条留言太长了"}, status_code=413)
        stamp = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        block = f"---\n**{stamp} · {author}**\n\n{body}\n"
        path = _safe(_BOARD)
        prefix = ""
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            prefix = "\n"
        with open(path, "a", encoding="utf-8") as f:
            f.write(prefix + block)
        # 衰减修订 v1:她在留言板留字 = 来过。署名认不准的不记;记不上也不影响留言。
        if is_her_signature(author):
            clock = getattr(sh.bucket_mgr, "visit_clock", None)
            if clock is not None:
                clock.record_now("board")
        return JSONResponse({"ok": True})

    @mcp.custom_route("/api/files/delete", methods=["POST"])
    async def files_delete(request: Request) -> Response:
        err = sh._require_auth(request)
        if err:
            return err
        name = request.query_params.get("name", "")
        root = _root()
        try:
            rel = _fz.resolve_for_read(root, name)
            path = _fz.abs_path(root, rel)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        if not os.path.isfile(path):
            return JSONResponse({"error": "文件不存在"}, status_code=404)
        os.remove(path)
        _fz.forget(root, rel)
        return JSONResponse({"ok": True, "deleted": rel})
