"""The three pages of the browser view: login, viewer, and the viewer's script / stylesheet (served as separate files so the
Content-Security-Policy can forbid inline scripts)."""

CSS = """
:root{--bg:#091022;--panel:#0e1a31;--border:#1d3358;--text:#e8eefa;--dim:#8da2c4;--accent:#2f7bff;--err:#ff5d73}
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:var(--bg);color:var(--text);font-family:"Segoe UI",system-ui,sans-serif;font-size:14px}
.login{display:flex;align-items:center;justify-content:center;height:100%}
.card{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:28px 28px 22px;width:min(360px,92vw)}
.card h1{font-size:20px;margin:0 0 4px}.card p{color:var(--dim);margin:0 0 18px;font-size:13px}
input[type=password]{width:100%;padding:10px 12px;border-radius:8px;border:1px solid var(--border);background:#0a1429;color:var(--text);font-size:15px}
input[type=password]:focus{outline:none;border-color:var(--accent)}
button{background:var(--accent);color:#fff;border:0;border-radius:8px;padding:10px 14px;font-size:14px;cursor:pointer}
button.flat{background:transparent;border:1px solid var(--border);color:var(--text);padding:5px 10px;font-size:12px;border-radius:6px}
button.flat:hover{border-color:var(--accent)}
.card button[type=submit]{width:100%;margin-top:14px}
.err{color:var(--err);min-height:18px;margin-top:10px;font-size:13px}
#bar{display:flex;gap:10px;align-items:center;height:36px;padding:0 12px;background:#0b1427;border-bottom:1px solid var(--border)}
#bar .title{font-weight:600}#bar .sp{flex:1}#bar .dim{color:var(--dim);font-size:12px}
#bar .mode{font-size:12px;padding:2px 8px;border-radius:10px;border:1px solid var(--border)}
#bar .mode.live{color:#35d07f;border-color:#1f6b4a}#bar .mode.view{color:#ff9f43;border-color:#7a4a17}
#wrap{height:calc(100% - 36px);overflow:auto;background:#050a16;text-align:center}
#screen{display:block;margin:0 auto;max-width:100%;max-height:100%;object-fit:contain;outline:none;user-select:none;-webkit-user-drag:none;touch-action:none}
#wrap.actual #screen{max-width:none;max-height:none}
"""

LOGIN = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ampersift</title><link rel="stylesheet" href="/viewer.css"></head><body><div class="login"><form class="card" method="post" action="/login" autocomplete="off">
<h1>Ampersift</h1><p>Enter the password to see this instrument.</p>
<input type="password" name="password" placeholder="Password" autofocus required>
<button type="submit">Sign in</button><div class="err">__MESSAGE__</div></form></div></body></html>"""

VIEWER = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ampersift</title><link rel="stylesheet" href="/viewer.css"></head><body>
<div id="bar"><span class="title">Ampersift</span><span class="mode __MODECLASS__" id="mode">__MODE__</span><span class="dim" id="info"></span>
<span class="sp"></span><button class="flat" id="fit">100%</button><button class="flat" id="full">Fullscreen</button>
<form method="post" action="/logout" style="margin:0"><button class="flat" type="submit">Sign out</button></form></div>
<div id="wrap"><img id="screen" alt="Ampersift" tabindex="0" draggable="false"></div><script src="/viewer.js"></script></body></html>"""

JS = r"""
(() => {
  const img = document.getElementById('screen'), wrap = document.getElementById('wrap'), info = document.getElementById('info');
  let interactive = false, queue = [], busy = false, alive = true;
  const mods = e => ({ctrl: e.ctrlKey, shift: e.shiftKey, alt: e.altKey, meta: e.metaKey});
  function pos(e) {
    const r = img.getBoundingClientRect();
    if (!img.naturalWidth || !r.width) return null;
    return {x: Math.round((e.clientX - r.left) * img.naturalWidth / r.width), y: Math.round((e.clientY - r.top) * img.naturalHeight / r.height)};
  }
  function send(ev) {
    if (!interactive) return;
    const last = queue[queue.length - 1];
    if (ev.t === 'move' && last && last.t === 'move') queue[queue.length - 1] = ev; else queue.push(ev);
    flush();
  }
  async function flush() {
    if (busy || !queue.length) return;
    busy = true;
    const body = JSON.stringify(queue.splice(0, 100));
    try {
      const r = await fetch('/input', {method: 'POST', credentials: 'same-origin', body,
        headers: {'Content-Type': 'application/json', 'X-Requested-With': 'ampersift'}});
      if (r.status === 401) location.reload();
    } catch (e) {}
    busy = false;
    if (queue.length) setTimeout(flush, 0);
  }
  img.addEventListener('pointermove', e => { const p = pos(e); if (p) send({t: 'move', ...p, ...mods(e)}); });
  img.addEventListener('pointerdown', e => { img.focus(); img.setPointerCapture(e.pointerId); const p = pos(e); if (p) send({t: 'down', b: e.button, ...p, ...mods(e)}); e.preventDefault(); });
  img.addEventListener('pointerup', e => { const p = pos(e); if (p) send({t: 'up', b: e.button, ...p, ...mods(e)}); e.preventDefault(); });
  img.addEventListener('dblclick', e => { const p = pos(e); if (p) send({t: 'dbl', b: e.button, ...p, ...mods(e)}); });
  img.addEventListener('contextmenu', e => e.preventDefault());
  img.addEventListener('wheel', e => { const p = pos(e); if (p) send({t: 'wheel', ...p, dx: Math.round(e.deltaX), dy: Math.round(e.deltaY), ...mods(e)}); e.preventDefault(); }, {passive: false});
  const passthrough = e => e.key === 'F5' || e.key === 'F11' || e.key === 'F12' || (e.ctrlKey && e.shiftKey && 'IJC'.includes(e.key.toUpperCase()));
  img.addEventListener('keydown', e => {
    if (!interactive || passthrough(e) || ['Shift', 'Control', 'Alt', 'Meta', 'CapsLock'].includes(e.key)) return;
    send({t: 'key', key: e.key, ...mods(e)}); e.preventDefault();
  });
  document.getElementById('fit').onclick = () => { wrap.classList.toggle('actual'); document.getElementById('fit').textContent = wrap.classList.contains('actual') ? 'Fit' : '100%'; };
  document.getElementById('full').onclick = () => { if (document.fullscreenElement) document.exitFullscreen(); else document.documentElement.requestFullscreen(); };
  function connect() { if (alive) img.src = '/stream?' + Date.now(); }
  img.addEventListener('error', () => { setTimeout(async () => { const r = await fetch('/status', {credentials: 'same-origin'}).catch(() => null); if (r && r.status === 401) location.reload(); else connect(); }, 1000); });
  async function status() {
    try {
      const r = await fetch('/status', {credentials: 'same-origin'});
      if (r.status === 401) { location.reload(); return; }
      const s = await r.json(); interactive = !!s.interactive;
      info.textContent = s.width + '×' + s.height + ' · ' + s.viewers + ' viewer' + (s.viewers === 1 ? '' : 's') + ' · ' + s.fps + ' fps max';
    } catch (e) {}
  }
  status(); setInterval(status, 4000); connect(); img.focus();
})();
"""
