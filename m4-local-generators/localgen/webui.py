"""Single-page UI for the one-shot API: served at GET / on the public port and at /generate on the local gallery.
It only calls POST /generate-image on its own origin; results live in the browser tab (nothing is stored)."""

PUBLIC_USAGE = """localgen one-shot image API

Open / in a browser for the generator page, or call the API from code:

  POST /generate-image
  Content-Type: application/json
  {"brief": "what you want", "model": "base", "width": 832, "height": 1216}
  -> the image bytes (PNG), headers X-Seed and X-Model

  POST /write-prompt  (same body with a brief; only the director runs)
  -> {"prompt": "..."}, reusable later as "prompt"

GET /health -> ok
"""

PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>localgen · generate</title>
<style>
*{box-sizing:border-box} body{margin:0;font:14px/1.45 -apple-system,system-ui,sans-serif;background:#10141c;color:#e8e4da}
main{display:grid;grid-template-columns:minmax(300px,380px) 1fr;gap:18px;padding:18px;min-height:100vh}
@media (max-width:820px){main{grid-template-columns:1fr}}
h1{font-size:18px;margin:0 0 10px} .muted{color:#8a94a6;font-size:12px}
form{background:#151b26;border:1px solid #232c3b;border-radius:10px;padding:14px;align-self:start;position:sticky;top:18px}
label{display:block;margin:10px 0 4px;color:#cfd6df;font-size:13px} .row{display:flex;gap:10px} .row>*{flex:1}
textarea,input[type=number],input[type=text],select{width:100%;background:#0b0f16;color:#e8e4da;border:1px solid #2a3344;
border-radius:6px;padding:7px 9px;font:inherit} textarea{resize:vertical}
input[type=range]{width:100%} .val{float:right;color:#8fc1ff;font-variant-numeric:tabular-nums}
.seg{display:flex;border:1px solid #2a3344;border-radius:6px;overflow:hidden} .seg label{flex:1;margin:0;text-align:center;
padding:6px;cursor:pointer;background:#0b0f16} .seg input{display:none} .seg input:checked+span{color:#10141c}
.seg label:has(input:checked){background:#8fc1ff;color:#10141c}
.checks{display:flex;gap:16px;margin-top:10px} .checks label{display:flex;gap:6px;align-items:center;margin:0}
button{margin-top:14px;width:100%;padding:10px;border:0;border-radius:8px;background:#5ee27a;color:#0b1a10;font-weight:600;
font-size:15px;cursor:pointer} button.stop{background:#ff8f7a} button:disabled{opacity:.5;cursor:default}
#status{margin-top:10px;font-size:12px;color:#8a94a6;min-height:1.2em}
#out{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px;align-content:start}
.card{background:#151b26;border:1px solid #232c3b;border-radius:10px;padding:8px}
.card img{width:100%;display:block;border-radius:6px;cursor:zoom-in;
background:repeating-conic-gradient(#3a3f48 0 25%,#2a2e36 0 50%) 50%/16px 16px}
.card .meta{display:flex;justify-content:space-between;gap:8px;font-size:12px;margin-top:6px;color:#8a94a6}
.card.pending{display:flex;align-items:center;justify-content:center;min-height:200px;color:#8a94a6}
.card.err{color:#ff8f7a;font-size:12px;white-space:pre-wrap}
.card.pending{flex-direction:column;gap:10px} .x{width:auto;margin:0;padding:4px 12px;font-size:12px;font-weight:500;
background:#2a3344;color:#e8e4da} details{margin-top:6px;font-size:12px;color:#cfd6df} summary{cursor:pointer;color:#8a94a6}
details p{white-space:pre-wrap;margin:6px 0;max-height:12em;overflow:auto} .reuse{width:auto;margin:0;padding:3px 10px;
font-size:12px;font-weight:500;background:#263049;color:#e8e4da} #varBox{margin-top:6px;padding-left:22px}
.ppanel{grid-column:1/-1;background:#151b26;border:1px solid #232c3b;border-radius:10px;padding:10px 12px}
.ppanel .head{display:flex;gap:8px;align-items:center;flex-wrap:wrap} .ppanel .head b{flex:1}
.ppanel .head .x{background:#263049} .ppanel .head .x.go{background:#5ee27a;color:#0b1a10}
.pitem{display:flex;gap:8px;align-items:flex-start;border-top:1px solid #232c3b;padding:7px 0;font-size:12.5px}
.pitem .pn{color:#8a94a6;min-width:2.5em;font-variant-numeric:tabular-nums} .pitem p{flex:1;margin:0;white-space:pre-wrap;
outline:none;border-radius:4px;padding:2px 4px} .pitem p:focus{background:#0b0f16} .pitem.pending{color:#8a94a6}
.pitem.err{color:#ff8f7a} .warn{color:#ffc46b}
a{color:#8fc1ff;text-decoration:none} #zoom{position:fixed;inset:0;background:rgba(0,0,0,.9);display:none;
align-items:center;justify-content:center;z-index:9} #zoom img{max-width:96vw;max-height:94vh}
</style></head><body><main>
<form id="f" autocomplete="off">
  <h1>localgen · generate</h1>
  <div class="muted">Qwen-Image 2.1 on this Mac. Nothing is stored: images exist only in this tab until you save them.</div>

  <label>Operating mode</label>
  <div class="seg">
    <label><input type="radio" name="op" value="images" checked><span>Generate images</span></label>
    <label><input type="radio" name="op" value="prompts"><span>Write prompts only</span></label>
  </div>

  <div id="modeBox"><label>Prompt source</label>
  <div class="seg">
    <label><input type="radio" name="mode" value="brief" checked><span>Brief → director</span></label>
    <label><input type="radio" name="mode" value="prompt"><span>Exact prompt</span></label>
    <label><input type="radio" name="mode" value="file"><span>Prompt file</span></label>
  </div></div>

  <div id="fileBox"><label for="pfile">Prompt file <span class="muted">(.json exported here, or .txt with prompts separated by blank lines)</span></label>
  <input type="file" id="pfile" accept=".json,.txt,application/json,text/plain">
  <div class="muted" id="pinfo">No prompts loaded.</div>
  <div class="checks"><label><input type="checkbox" id="shuffle"> Shuffle order</label></div></div>

  <div id="textBox"><label for="text" id="textLabel">Prompt</label>
  <textarea id="text" rows="5" placeholder="Describe the image…"></textarea></div>

  <div id="instrBox"><label for="instructions">Director instructions <span class="muted">(optional)</span></label>
  <textarea id="instructions" rows="2" placeholder="style, mood, camera, things to emphasise…"></textarea>
  <div class="checks" id="freshRow"><label><input type="checkbox" id="fresh"> Fresh director prompt for each image</label></div>
  <div id="varBox"><label>Variety <span class="val" id="vv"></span></label>
  <input type="range" id="variety" min="1" max="3" value="2"></div>
  <div class="muted" id="freshNote"></div></div>

  <div id="modelBox"><label for="model">Model</label>
  <select id="model">
    <!--MODEL_OPTIONS-->
  </select></div>

  <label>Size</label>
  <select id="preset">
    <option value="832x1216" selected>Portrait 832×1216</option>
    <option value="1216x832">Landscape 1216×832</option>
    <option value="1024x1024">Square 1024×1024</option>
    <option value="768x1344">Tall 768×1344</option>
    <option value="1344x768">Wide 1344×768</option>
    <option value="512x512">Icon 512×512</option>
    <option value="custom">Custom…</option>
  </select>
  <div class="row">
    <div><label>Width <span class="val" id="wv"></span></label><input type="range" id="w" min="256" max="2048" step="32" value="832"></div>
    <div><label>Height <span class="val" id="hv"></span></label><input type="range" id="h" min="256" max="2048" step="32" value="1216"></div>
  </div>

  <label for="qty">Quantity</label>
  <div class="row" style="align-items:center">
    <input type="range" id="qtyR" min="1" max="32" value="1" style="flex:3">
    <input type="number" id="qty" min="1" max="9999" value="1" style="flex:1">
  </div>
  <div class="checks"><label><input type="checkbox" id="forever"> Keep going until I press Stop</label></div>

  <div id="renderBox">
  <div id="stepsBox"><label>Steps <span class="val" id="sv"></span></label>
  <input type="range" id="steps" min="10" max="60" value="40"></div>

  <label>Detail (render megapixels) <span class="val" id="mv"></span></label>
  <input type="range" id="mp" min="0.5" max="2" step="0.25" value="1">

  <div class="row">
    <div><label for="seed">Seed <span class="muted">(blank = random)</span></label><input type="number" id="seed" min="0"></div>
    <div><label for="format">Format</label><select id="format"><option>png</option><option>webp</option><option>jpg</option></select></div>
  </div></div>

  <label for="refs">Reference images <span class="muted">(optional, up to 10: "image 1", "image 2"…)</span></label>
  <input type="file" id="refs" accept="image/*" multiple>

  <div class="checks">
    <label><input type="checkbox" id="alpha"> Transparent</label>
    <label><input type="checkbox" id="tileable"> Tileable</label>
  </div>

  <button id="go" type="submit">Generate</button>
  <div id="status"></div>
  <div class="row" style="margin-top:8px"><button type="button" id="clear" class="x" style="flex:1">Clear results</button></div>
</form>
<section id="out"></section>
</main>
<div id="zoom" onclick="this.style.display='none'"><img alt=""></div>
<script>
const $ = id => document.getElementById(id);
const VARIETY = {1: 'slight', 2: 'fresh take', 3: 'wild'};
const radio = name => document.querySelector(`input[name=${name}]:checked`).value;
const promptsOnly = () => radio('op') === 'prompts';
const mode = () => promptsOnly() ? 'brief' : radio('mode');
const isBrief = () => mode() === 'brief';
const show = (id, on) => { $(id).style.display = on ? '' : 'none'; };
let running = false, stopAll = false, current = null;
let loaded = null;  // prompt set used by the "Prompt file" source: {name, meta, prompts: [string]}
const sync = () => {
  const po = promptsOnly(), m = mode();
  $('wv').textContent = $('w').value; $('hv').textContent = $('h').value;
  $('qty').disabled = $('qtyR').disabled = $('forever').checked;
  $('sv').textContent = $('steps').value; $('mv').textContent = (+$('mp').value).toFixed(2) + ' MP';
  $('vv').textContent = VARIETY[$('variety').value];
  show('modeBox', !po); show('fileBox', m === 'file'); show('textBox', m !== 'file');
  show('instrBox', m === 'brief'); show('freshRow', !po); show('modelBox', !po); show('renderBox', !po);
  show('varBox', po || $('fresh').checked);
  $('freshNote').textContent = po
    ? 'Writes a fresh director take on your brief per prompt. Nothing renders, so the director stays loaded for the '
      + 'whole run. Size, transparency, tiling and reference images still shape the prompts.'
    : $('fresh').checked
    ? 'The director re-reads your brief for every image: different interpretations each time.'
    : 'The director writes one prompt; the rest of the batch reuses it with new seeds.';
  show('stepsBox', $('model').value !== 'turbo');
  $('textLabel').textContent = m === 'brief' ? 'Brief' : 'Prompt';
  $('text').placeholder = m === 'brief' ? 'Describe what you want; the local director writes the detailed prompt…'
                                        : 'Full image prompt, used exactly as written…';
  if (!running) $('go').textContent = po ? 'Write prompts' : 'Generate';
  const refs = loaded?.meta?.references || 0;
  $('pinfo').innerHTML = '';
  if (loaded) {
    const b = document.createElement('span');
    b.textContent = `${loaded.prompts.length} prompts from ${loaded.name}` +
                    (loaded.meta?.brief ? ` · brief: “${loaded.meta.brief.slice(0, 80)}”` : '');
    $('pinfo').append(b);
    if (refs && $('refs').files.length !== refs) {
      const w = document.createElement('div'); w.className = 'warn';
      w.textContent = `These prompts were written for ${refs} reference image(s) ("image 1"…): attach the same ` +
                      'images below, in the same order.';
      $('pinfo').append(w);
    }
  } else $('pinfo').textContent = 'No prompts loaded.';
};
$('preset').onchange = () => { const v = $('preset').value; if (v !== 'custom') { const [w, h] = v.split('x');
  $('w').value = w; $('h').value = h; } sync(); };
['w', 'h'].forEach(id => $(id).addEventListener('input', () => { $('preset').value = 'custom'; }));
document.querySelectorAll('input,select').forEach(el => el.addEventListener('input', sync));
$('qtyR').addEventListener('input', () => { $('qty').value = $('qtyR').value; });
$('qty').addEventListener('input', () => { $('qtyR').value = Math.min(32, Math.max(1, +$('qty').value || 1)); });
$('clear').onclick = () => {  // free the in-memory images (except a card still rendering)
  document.querySelectorAll('#out .card:not(.pending)').forEach(c => {
    c.querySelectorAll('img').forEach(i => URL.revokeObjectURL(i.src)); c.remove(); });
  $('status').textContent = '';
};
sync();

const fileB64 = f => new Promise((ok, bad) => { const r = new FileReader();
  r.onload = () => ok(String(r.result).split(',')[1]); r.onerror = bad; r.readAsDataURL(f); });
const setBusy = busy => { $('go').textContent = busy ? 'Stop' : promptsOnly() ? 'Write prompts' : 'Generate';
                          $('go').classList.toggle('stop', busy); };
const download = (name, text, type) => { const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([text], {type})); a.download = name; a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000); };
const slug = s => (s || 'prompts').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 40);

// ---- prompt files: {"format": "localgen-prompts", "version": 1, brief, instructions, variety, width, height, alpha,
// tileable, references (count), "prompts": [...]}; also a bare JSON array, or text with blank-line-separated prompts.
const parsePrompts = (name, text) => {
  let meta = {}, list;
  try {
    const j = JSON.parse(text);
    if (Array.isArray(j)) list = j; else { meta = j; list = j.prompts; }
    if (!Array.isArray(list)) throw new Error('no "prompts" list in the file');
    list = list.map(p => typeof p === 'string' ? p : (p && p.prompt) || '');
  } catch (err) {
    if (/^\s*[\[{]/.test(text)) throw err;
    list = text.split(/\n\s*\n/);
  }
  list = list.map(p => p.trim()).filter(Boolean);
  if (!list.length) throw new Error('the file has no prompts');
  return {name, meta, prompts: list};
};
const useSet = set => {
  loaded = set; const m = set.meta || {};
  if (m.width && m.height) {  // the director wrote these for a size / alpha / tiling: start from the same settings
    $('w').value = m.width; $('h').value = m.height;
    const p = `${m.width}x${m.height}`;
    $('preset').value = [...$('preset').options].some(o => o.value === p) ? p : 'custom';
  }
  if ('alpha' in m) $('alpha').checked = !!m.alpha;
  if ('tileable' in m) $('tileable').checked = !!m.tileable;
  $('qty').value = set.prompts.length; $('qtyR').value = Math.min(32, set.prompts.length);
  document.querySelector('input[name=op][value=images]').checked = true;
  document.querySelector('input[name=mode][value=file]').checked = true;
  sync();
};
$('pfile').onchange = async () => {
  const f = $('pfile').files[0]; if (!f) return;
  try { useSet(parsePrompts(f.name, await f.text())); }
  catch (err) { loaded = null; sync(); $('pinfo').textContent = `Couldn't read ${f.name}: ${err.message || err}`; }
};
$('refs').addEventListener('change', sync);

// ---- prompts written in this tab: one panel at the top of the results, editable, exportable
let pset = null;  // {meta, items: [{text}]}
const panel = () => {
  let el = $('ppanel'); if (el) return el;
  el = document.createElement('div'); el.className = 'ppanel'; el.id = 'ppanel';
  const head = document.createElement('div'); head.className = 'head';
  const title = document.createElement('b'); title.id = 'pcount';
  const mk = (txt, fn, cls) => { const b = document.createElement('button'); b.type = 'button';
    b.className = 'x' + (cls ? ' ' + cls : ''); b.textContent = txt; b.onclick = fn; return b; };
  head.append(title,
    mk('⬇ Export .json', () => {
      const prompts = pset.items.map(o => o.text.trim()).filter(Boolean);
      download(`prompts_${slug(pset.meta.brief)}_${prompts.length}.json`, JSON.stringify(
        {format: 'localgen-prompts', version: 1, created: new Date().toISOString(), ...pset.meta, prompts},
        null, 2), 'application/json'); }),
    mk('⬇ .txt', () => download(`prompts_${slug(pset.meta.brief)}.txt`,
      pset.items.map(o => o.text.trim()).filter(Boolean).join('\n\n') + '\n', 'text/plain')),
    mk('Render these →', () => {
      const prompts = pset.items.map(o => o.text.trim()).filter(Boolean);
      if (prompts.length) useSet({name: 'this tab', meta: pset.meta, prompts}); }, 'go'),
    mk('Discard', () => { if (!running || !promptsOnly()) { pset = null; el.remove(); } }));
  el.append(head); $('out').prepend(el); return el;
};
const recount = () => { const n = pset.items.length;
  $('pcount').textContent = `${n} prompt${n === 1 ? '' : 's'} · click a prompt to edit it`;
  [...$('ppanel').querySelectorAll('.pitem:not(.pending) .pn')].forEach((s, i) => { s.textContent = `#${i + 1}`; }); };
const addPrompt = (row, text) => {
  const item = {text}; pset.items.push(item);
  row.className = 'pitem'; row.innerHTML = '';
  const n = document.createElement('span'); n.className = 'pn';
  const p = document.createElement('p'); p.contentEditable = 'plaintext-only'; p.textContent = text;
  p.oninput = () => { item.text = p.innerText; };
  const del = document.createElement('button'); del.type = 'button'; del.className = 'x'; del.textContent = '✕';
  del.title = 'remove this prompt';
  del.onclick = () => { pset.items.splice(pset.items.indexOf(item), 1); row.remove(); recount(); };
  row.append(n, p, del); recount();
};

async function writePrompts(text) {
  const meta = {brief: text, instructions: $('instructions').value.trim() || undefined, variety: +$('variety').value,
                width: +$('w').value, height: +$('h').value, alpha: $('alpha').checked, tileable: $('tileable').checked,
                references: $('refs').files.length || undefined};
  const same = pset && JSON.stringify(pset.meta) === JSON.stringify(meta);
  if (!same) { $('ppanel')?.remove(); pset = {meta, items: []}; }  // a new brief / settings starts a new set
  const el = panel(); recount();
  const forever = $('forever').checked, qty = forever ? Infinity : Math.max(1, Math.floor(+$('qty').value || 1));
  const body = {brief: text, vary: meta.variety, width: meta.width, height: meta.height, alpha: meta.alpha,
                tileable: meta.tileable};
  if (meta.instructions) body.instructions = meta.instructions;
  const files = [...$('refs').files].slice(0, 10);
  if (files.length) body.images = await Promise.all(files.map(fileB64));
  running = true; stopAll = false; setBusy(true);
  let ok = 0;
  for (let k = 0; k < qty && !stopAll; k++) {
    const ctl = new AbortController(); current = ctl;
    const row = document.createElement('div'); row.className = 'pitem pending';
    const lab = document.createElement('span'); lab.style.flex = '1';
    const skip = document.createElement('button'); skip.type = 'button'; skip.className = 'x'; skip.textContent = '✕ skip';
    skip.onclick = () => ctl.abort(); row.append(lab, skip); el.append(row);
    const t0 = Date.now(), tick = setInterval(() => {
      lab.textContent = `writing ${k + 1}/${forever ? '∞' : qty} · ${Math.round((Date.now() - t0) / 1000)}s`;
      $('status').textContent = lab.textContent; }, 500);
    try {
      const r = await fetch('/write-prompt', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                              body: JSON.stringify(body), signal: ctl.signal});
      if (!r.ok) throw new Error(`${r.status}: ${await r.text()}`);
      addPrompt(row, (await r.json()).prompt); ok++;
    } catch (err) {
      if (err.name === 'AbortError') row.remove();
      else { row.className = 'pitem err'; row.textContent = String(err.message || err); }
    } finally { clearInterval(tick); current = null; }
  }
  running = false; setBusy(false);
  $('status').textContent = `${stopAll ? 'stopped' : 'done'} · ${ok} new prompt${ok === 1 ? '' : 's'}`;
}

// Closing the connection is the cancel signal: the server stops the render within one denoising step.
$('f').onsubmit = async e => {
  e.preventDefault();
  if (running) { stopAll = true; if (current) current.abort(); return; }
  const fromFile = !promptsOnly() && mode() === 'file';
  const text = $('text').value.trim();
  if (fromFile && !loaded) { $('status').textContent = 'load a prompt file first'; return; }
  if (!fromFile && !text) return;
  if (promptsOnly()) return writePrompts(text);
  const brief = isBrief(), fresh = brief && $('fresh').checked;
  const model = $('model').value, forever = $('forever').checked;
  const qty = forever ? Infinity : Math.max(1, Math.floor(+$('qty').value || 1));
  const base = {model, width: +$('w').value, height: +$('h').value, format: $('format').value,
                max_megapixels: +$('mp').value, alpha: $('alpha').checked, tileable: $('tileable').checked};
  if (!fromFile) base[brief ? 'brief' : 'prompt'] = text;
  if (brief && $('instructions').value.trim()) base.instructions = $('instructions').value.trim();
  if (fresh) base.vary = +$('variety').value;
  if (model !== 'turbo') base.steps = +$('steps').value;
  const files = [...$('refs').files].slice(0, 10);
  if (files.length) base.images = await Promise.all(files.map(fileB64));
  const seed0 = $('seed').value === '' ? null : +$('seed').value;
  const list = fromFile ? loaded.prompts.slice() : null;
  let order = [];  // prompt-file order: one pass at a time, reshuffled per pass when Shuffle is on
  const nextIndex = () => {
    if (!order.length) { order = list.map((_, i) => i);
      if ($('shuffle').checked) for (let i = order.length - 1; i > 0; i--) {
        const j = Math.floor(Math.random() * (i + 1)); [order[i], order[j]] = [order[j], order[i]]; } }
    return order.shift(); };

  running = true; stopAll = false; setBusy(true);
  let fixedPrompt = null;  // brief without "fresh": director runs once, later images reuse its prompt
  for (let k = 0; k < qty && !stopAll; k++) {
    const body = {...base};
    const pi = fromFile ? nextIndex() : null;
    if (fromFile) body.prompt = list[pi];
    if (brief && !fresh && fixedPrompt) { delete body.brief; delete body.instructions; body.prompt = fixedPrompt; }
    if (seed0 !== null) body.seed = seed0 + k;
    const ctl = new AbortController(); current = ctl;
    const card = document.createElement('div'); card.className = 'card pending';
    const label = document.createElement('div'); const skip = document.createElement('button');
    skip.type = 'button'; skip.className = 'x'; skip.textContent = qty > 1 ? '✕ skip this one' : '✕ cancel';
    const of = forever ? '∞' : qty;
    skip.onclick = () => ctl.abort();
    card.append(label, skip); $('out').prepend(card);
    const stage = fromFile ? `prompt ${pi + 1}/${list.length} · render`
                           : brief && (fresh || !fixedPrompt) ? 'director + render' : 'render';
    const t0 = Date.now(), secs = () => Math.round((Date.now() - t0) / 1000);
    const show = () => { label.textContent = `${k + 1}/${of} · ${stage} · ${secs()}s`;
                         $('status').textContent = label.textContent; };
    show(); const tick = setInterval(show, 500);
    try {
      const r = await fetch('/generate-image', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                body: JSON.stringify(body), signal: ctl.signal});
      if (!r.ok) throw new Error(`${r.status}: ${await r.text()}`);
      const blob = await r.blob(), url = URL.createObjectURL(blob), seed = r.headers.get('X-Seed');
      const prompt = decodeURIComponent(r.headers.get('X-Prompt') || '');
      if (brief && !fresh && !fixedPrompt && prompt) fixedPrompt = prompt;
      card.className = 'card'; card.innerHTML = '';
      const img = new Image(); img.src = url; img.alt = (body.prompt || text).slice(0, 80);
      img.onclick = () => { $('zoom').querySelector('img').src = url; $('zoom').style.display = 'flex'; };
      const meta = document.createElement('div'); meta.className = 'meta';
      const info = document.createElement('span'); info.textContent = `${model} · seed ${seed} · ${secs()}s`;
      const a = document.createElement('a'); a.href = url; a.textContent = '⬇ save';
      a.download = `localgen_${seed}.${body.format}`;
      meta.append(info, a); card.append(img, meta);
      if (prompt) {
        const d = document.createElement('details'); const sm = document.createElement('summary');
        sm.textContent = fromFile ? `prompt ${pi + 1} from ${loaded.name}`
                                  : body.prompt ? 'prompt' : 'prompt (written by the director)';
        const pp = document.createElement('p'); pp.textContent = prompt;
        const re = document.createElement('button'); re.type = 'button'; re.className = 'reuse';
        re.textContent = 'reuse as exact prompt';
        re.onclick = () => { document.querySelector('input[name=mode][value=prompt]').checked = true;
                             $('text').value = prompt; $('seed').value = seed; sync(); window.scrollTo(0, 0); };
        d.append(sm, pp, re); card.append(d);
      }
    } catch (err) {
      card.className = 'card err';
      card.textContent = err.name === 'AbortError' ? (stopAll ? 'stopped (render cancelled)' : 'skipped (render cancelled)')
                                                   : String(err.message || err);
    } finally { clearInterval(tick); current = null; }
  }
  running = false; setBusy(false); $('status').textContent = stopAll ? 'stopped' : 'done';
};
</script></body></html>
"""


def page() -> str:
    """PAGE with the model list (base, turbo, extra_image_models) filled in."""
    from html import escape
    from . import config
    default = config.get("webui_default_model")
    opts = "\n".join(f'    <option value="{escape(n)}"{" selected" if n == default else ""}>{escape(m["label"])}</option>'
                     for n, m in config.IMAGE_MODELS.items())
    return PAGE.replace("    <!--MODEL_OPTIONS-->", opts)
