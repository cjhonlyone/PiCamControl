'use strict';

/** 按 id 取元素。在 HTML 里把用不上的控件注释掉是很自然的裁剪方式（"延后开始"
 *  一直填 0 就没必要占一格），不该因此让整个页面挂掉——缺了就记下来，启动时
 *  统一提示一次，而不是等某个回调跑到 null.value 才炸。 */
const missingEls = [];
const $ = (id) => {
  const n = document.getElementById(id);
  if (!n) missingEls.push(id);
  return n;
};
const el = {
  model: $('model'), batt: $('batt'), fps: $('fps'), dot: $('dot'),
  banner: $('banner'), stage: $('stage'), preview: $('preview'),
  placeholder: $('placeholder'), tapmark: $('tapmark'), tapHint: $('tapHint'),
  lvBtn: $('lvBtn'), shotBtn: $('shotBtn'), zoomRow: $('zoomRow'),
  afBtn: $('afBtn'), focusHint: $('focusHint'), params: $('params'),
  stepRow: $('stepRow'), stepCur: $('stepCur'),
  tlInterval: $('tlInterval'), tlCount: $('tlCount'), tlDelay: $('tlDelay'),
  tlStart: $('tlStart'), tlPause: $('tlPause'), tlAbort: $('tlAbort'),
  tlStatus: $('tlStatus'), shotHint: $('shotHint'),
  gallery: $('gallery'), galCount: $('galCount'),
  viewer: $('viewer'), vImg: $('vImg'), vTitle: $('vTitle'), vMeta: $('vMeta'),
  vClose: $('vClose'), vPrev: $('vPrev'), vNext: $('vNext'),
  vDownload: $('vDownload'), vLoading: $('vLoading'),
};

let caps = null;
let lvOn = false;
let busy = false;

function banner(msg, isErr) {
  if (!msg) { el.banner.classList.add('hidden'); return; }
  el.banner.textContent = msg;
  el.banner.classList.toggle('err', !!isErr);
  el.banner.classList.remove('hidden');
}

async function api(path, opts) {
  const r = await fetch(path, opts);
  let body = null;
  try { body = await r.json(); } catch { /* 可能没有 body */ }
  if (!r.ok) throw new Error(detailText(body) || `${r.status} ${r.statusText}`);
  return body;
}

/** FastAPI 校验失败时 detail 是数组，直接拼进模板会变成 [object Object] */
function detailText(body) {
  const d = body && body.detail;
  if (!d) return '';
  if (typeof d === 'string') return d;
  if (Array.isArray(d)) {
    return d.map((e) => `${(e.loc || []).slice(1).join('.')}: ${e.msg}`).join('；');
  }
  return JSON.stringify(d);
}

const post = (path, data) => api(path, {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(data || {}),
});

/** 包一层：防连点、错误统一显示 */
async function guard(btn, fn) {
  if (busy) return;
  busy = true;
  const old = btn && btn.disabled;
  if (btn) btn.disabled = true;
  try {
    await fn();
    banner(null);
  } catch (e) {
    banner(e.message, true);
  } finally {
    busy = false;
    if (btn) btn.disabled = old;
  }
}

// ---------- 预览 ----------

/** MJPEG 断得不响：手机息屏、切后台、Wi-Fi 抖一下，TCP 会变成半开，服务端往
 *  socket 里写不报错，浏览器就永远停在最后一帧——onerror 根本不触发，顶栏那个
 *  fps 又是服务端自己数的，看着一切正常，画面却是死的。所以自己数帧：
 *  multipart 流每来一帧 <img> 触发一次 load，超过 STALL_MS 没新帧就重连。 */
const STALL_MS = 6000;
const STALL_RETRIES = 3;
let framesSeen = 0;       // 本页累计帧数，>=2 才说明这个浏览器会逐帧报 load
let lastFrameAt = 0;
let stallRetries = 0;

el.preview.onload = () => {
  framesSeen += 1;
  lastFrameAt = Date.now();
  stallRetries = 0;
};

function showStream() {
  // 加时间戳避免浏览器复用旧的 multipart 连接
  lastFrameAt = Date.now();
  el.preview.src = `/stream.mjpg?t=${Date.now()}`;
  el.preview.classList.add('live');
  el.placeholder.classList.add('hidden');
  el.lvBtn.textContent = '关闭预览';
  lvOn = true;
}

function hideStream() {
  el.preview.classList.remove('live');
  el.preview.src = '';
  el.placeholder.classList.remove('hidden');
  el.lvBtn.textContent = '开启预览';
  lvOn = false;
}

/** 画面卡住就自动重连。只在浏览器确实逐帧报 load 时才敢判——否则会误判成
 *  一直卡着，每隔几秒白重连一次。服务端自己没在出帧的情况也不算客户端卡住。 */
function checkStall(c) {
  if (!lvOn || framesSeen < 2) return;
  if (!c.lv_active || !c.fps) return;
  if (Date.now() - lastFrameAt < STALL_MS) return;
  if (stallRetries >= STALL_RETRIES) {
    hideStream();
    banner('预览反复中断，请检查网络后重新开启', true);
    return;
  }
  stallRetries += 1;
  banner(`预览卡住，正在重连（第 ${stallRetries} 次）`);
  showStream();
}

/** 切后台时浏览器会把定时器压到几乎不跑，但 MJPEG 连接还占着，相机就一直
 *  白开着 LV 发热耗电。主动断开，回前台自动接上（服务端见到第一个观看者会
 *  自己把 LV 打开，不用再发一次 start）。给点宽限，免得随手切一下就掉。 */
const HIDE_GRACE_MS = 15000;
let hideTimer = null;
let resumeOnShow = false;

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    if (!lvOn) return;
    hideTimer = setTimeout(() => {
      if (!document.hidden || !lvOn) return;
      resumeOnShow = true;
      hideStream();
    }, HIDE_GRACE_MS);
  } else {
    clearTimeout(hideTimer);
    if (resumeOnShow) {
      resumeOnShow = false;
      showStream();
    }
  }
});

el.lvBtn.onclick = () => guard(el.lvBtn, async () => {
  if (lvOn) {
    resumeOnShow = false;
    hideStream();
    await post('/api/liveview/stop');
  } else {
    await post('/api/liveview/start');
    showStream();
  }
});

el.preview.onerror = () => {
  if (lvOn) { hideStream(); banner('预览流中断，请重新开启', true); }
};

// ---------- 点击对焦 ----------

el.stage.addEventListener('click', (ev) => {
  if (!lvOn) return;
  const img = el.preview;
  const box = img.getBoundingClientRect();
  // object-fit: contain —— 需要算出图片在容器内的实际显示区域
  const nw = img.naturalWidth, nh = img.naturalHeight;
  if (!nw || !nh) return;
  const scale = Math.min(box.width / nw, box.height / nh);
  const dw = nw * scale, dh = nh * scale;
  const ox = box.left + (box.width - dw) / 2;
  const oy = box.top + (box.height - dh) / 2;
  const x = ev.clientX - ox, y = ev.clientY - oy;
  if (x < 0 || y < 0 || x > dw || y > dh) return;   // 点在黑边上

  const stageBox = el.stage.getBoundingClientRect();
  el.tapmark.style.left = `${ev.clientX - stageBox.left}px`;
  el.tapmark.style.top = `${ev.clientY - stageBox.top}px`;
  el.tapmark.classList.remove('hidden');

  guard(null, async () => {
    const r = await post('/api/focus/area', {
      x, y, frame_w: dw, frame_h: dh,
    });
    el.focusHint.textContent = `AF 点 ${r.af_area[0]},${r.af_area[1]}`;
  });
});

// ---------- 放大档位 ----------

function renderZoom() {
  const f = caps && caps.features && caps.features.liveviewimagezoomratio;
  el.zoomRow.innerHTML = '';
  if (!f || !f.choices) {
    el.zoomRow.innerHTML = '<span class="hint">此机身不支持硬件放大</span>';
    return;
  }
  // libgphoto2 的枚举表有空洞，"Unknown value NNNN" 是无效档位
  const levels = f.choices.filter((c) => !/^Unknown/.test(c));
  for (const lvl of levels) {
    const b = document.createElement('button');
    b.textContent = lvl === 'Entire Display' ? '全画面' : lvl;
    b.dataset.level = lvl;
    if (lvl === f.value) b.classList.add('active');
    b.onclick = () => guard(b, async () => {
      await post('/api/zoom', { level: lvl });
      [...el.zoomRow.children].forEach((c) => c.classList.toggle(
        'active', c.dataset.level === lvl));
      el.tapHint.textContent = lvl === 'Entire Display'
        ? '点击画面设置对焦点（放大窗口会跟随该点）'
        : `${lvl} 放大中 · 先点画面选位置，再用下方按钮微调合焦`;
    });
    el.zoomRow.appendChild(b);
  }
}

// ---------- 对焦驱动 ----------

/** 实测 D7200：|steps| <= 6 一定被拒(-113)，7~9 只有一个方向能用，
 *  >= 10 双向稳定。所以最小档位放 10，不要更小。见 docs/hardware-findings.md 3.12。 */
const FOCUS_STEPS = [10, 25, 50, 200, 1000];
let focusStep = 50;

function renderStepRow() {
  el.stepRow.innerHTML = '';
  for (const s of FOCUS_STEPS) {
    const b = document.createElement('button');
    if (s === focusStep) b.classList.add('active');
    b.textContent = s;
    b.onclick = () => { focusStep = s; renderStepRow(); };
    el.stepRow.appendChild(b);
  }
  el.stepCur.textContent = `每次 ${focusStep}`;
}

/** 按住不放就连续步进。每一步都等上一步回来，绝不并发压相机。
 *  轻点 = 只走一步；按住超过 HOLD_DELAY 才开始重复，否则手一抖就冲过头
 *  （实测不加节流是 28 步/秒，按住 3 秒就走完整个对焦行程）。 */
const HOLD_DELAY = 350;
const HOLD_RATE = 90;
let holding = false;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function driveFocus(dir, btn) {
  if (holding || busy) return;
  holding = true;
  busy = true;
  btn.classList.add('holding');
  let n = 0;
  let total = 0;
  try {
    while (true) {
      const r = await post('/api/focus/manual', { steps: dir * focusStep });
      n += 1;
      total += r.steps;
      el.focusHint.textContent = `${dir < 0 ? '近' : '远'} ${focusStep} × ${n} = ${total}`;
      banner(null);
      if (!holding) break;
      await sleep(n === 1 ? HOLD_DELAY : HOLD_RATE);
      if (!holding) break;
    }
  } catch (e) {
    // 撞到行程末端是正常的（-113），不该弹红条吓人，写进提示就行
    if (n > 0 && /行程末端|拒绝该操作/.test(e.message)) {
      el.focusHint.textContent = `已到对焦行程末端（走了 ${total}），请反向步进`;
    } else {
      banner(e.message, true);
    }
  } finally {
    holding = false;
    busy = false;
    btn.classList.remove('holding');
  }
}

for (const b of document.querySelectorAll('button.fx')) {
  const dir = +b.dataset.dir;
  b.addEventListener('pointerdown', (ev) => { ev.preventDefault(); driveFocus(dir, b); });
  for (const evt of ['pointerup', 'pointercancel', 'pointerleave']) {
    b.addEventListener(evt, () => { holding = false; });
  }
}

el.afBtn.onclick = () => guard(el.afBtn, async () => {
  await post('/api/focus/auto');
  el.focusHint.textContent = '自动对焦完成';
});

// ---------- 拍照 ----------

el.shotBtn.onclick = () => guard(el.shotBtn, async () => {
  el.shotBtn.textContent = '拍摄中…';
  try {
    const r = await post('/api/capture');
    // 缩略图不再单独占一块，拍完直接进相册（相册第一格就是最新一张）
    el.shotHint.textContent = `已拍摄 ${r.name} · ${r.at} · 存于相机 SD 卡`;
    loadGallery();
  } finally {
    el.shotBtn.textContent = '拍照';
  }
});

// ---------- 参数 ----------

const PARAM_LABELS = {
  iso: 'ISO', shutterspeed: '快门', 'f-number': '光圈',
  exposurecompensation: '曝光补偿',
  lightmeter: '测光表', lowlight: '低光提示', exposuremetermode: '测光模式',
  whitebalance: '白平衡',
  imagequality: '画质', imagesize: '尺寸', focusmode: '对焦模式',
  expprogram: '曝光模式', capturetarget: '存储位置',
  liveviewsize: '预览尺寸', liveviewafmode: 'LV 对焦区域',
};

/** 服务端对认识的读数会给 display（如测光表的 "+1.0 EV"）。这类项天生就是
 *  读数，不用再缀"（只读）" —— 那是给"本来可调、当前被机身锁住"的项看的。 */
function paramValueText(d) {
  if (d.display != null) return d.display;
  return d.readonly ? `${d.value}（只读）` : String(d.value);
}

async function loadParams() {
  renderParams(await api('/api/params'));
}

/** name -> 显示值的那个节点（select 或 span），供原地刷新用 */
let paramNodes = {};
let paramSig = '';

/** 只读/有没有选项列表 这些"形态"变了才需要重画整块。开关 LV 时机身会翻转
 *  好几个参数的 readonly（见 docs/hardware-findings.md 3.10），必须跟着变。 */
function paramsSignature(p) {
  return Object.entries(p)
    .map(([k, d]) => `${k}:${d.readonly ? 1 : 0}:${d.choices ? d.choices.length : 0}`)
    .join('|');
}

/** 测光表画成刻度条，比一串数字好读：中间是 0，右边过曝、左边欠曝。
 *  条子只画 ±3 EV（相机取景器里也是这个量程），超出就顶在边上并变色。 */
const METER_EV_SPAN = 3;
const LIGHTMETER_PER_EV = 6;    // 与 picam/ops.py 的实测标定一致

function makeMeter() {
  const wrap = document.createElement('div');
  wrap.className = 'meter';
  wrap.innerHTML = '<span class="meter-bar"><i></i><b></b></span>'
                 + '<span class="meter-val"></span>';
  return wrap;
}

function setMeter(wrap, d) {
  const ev = Number(d.value) / LIGHTMETER_PER_EV;
  const p = Math.max(-1, Math.min(1, ev / METER_EV_SPAN));
  wrap.querySelector('b').style.left = `${50 + p * 50}%`;
  const val = wrap.querySelector('.meter-val');
  val.textContent = paramValueText(d);
  // 差一档以内算合适，之外才提醒；正=过曝暖色，负=欠曝冷色
  val.className = 'meter-val'
    + (Math.abs(ev) < 1 ? '' : (ev > 0 ? ' over' : ' under'));
}

function renderParams(p) {
  el.params.innerHTML = '';
  paramNodes = {};
  paramSig = paramsSignature(p);
  for (const [name, d] of Object.entries(p)) {
    const wrap = document.createElement('div');
    wrap.className = 'p';
    const lab = document.createElement('label');
    lab.textContent = PARAM_LABELS[name] || name;
    wrap.appendChild(lab);

    if (name === 'lightmeter') {
      const m = makeMeter();
      setMeter(m, d);
      wrap.appendChild(m);
      paramNodes[name] = m;
    } else if (d.readonly || !d.choices) {
      const span = document.createElement('span');
      span.className = 'ro';
      span.textContent = paramValueText(d);
      wrap.appendChild(span);
      paramNodes[name] = span;
    } else {
      const sel = document.createElement('select');
      for (const c of d.choices) {
        const o = document.createElement('option');
        o.value = c; o.textContent = c;
        if (c === d.value) o.selected = true;
        sel.appendChild(o);
      }
      sel.onchange = () => guard(sel, async () => {
        const r = await post(`/api/params/${name}`, { value: sel.value });
        // 相机可能吸附到别的合法值，按回读结果纠正 UI
        if (r.value !== sel.value) sel.value = r.value;
        if (name === 'shutterspeed' || name === 'imagequality') loadParams();
      });
      wrap.appendChild(sel);
      paramNodes[name] = sel;
    }
    el.params.appendChild(wrap);
  }
}

/** 测光表、低光提示是纯读数，随场景一直在变；LV 开着时快门/光圈也变成只读的
 *  **实时测光值**而不是设定值（docs/hardware-findings.md 3.10）。所以这些都得
 *  定期回读才看得出它在动——之前参数只在页面加载时读了一次，看着像永远不变。
 *  这里只原地刷新数值，不重建 DOM，否则正在操作的下拉框会被收起来；
 *  正在操作的那一项也跳过。 */
function updateParamValues(p) {
  if (paramsSignature(p) !== paramSig) { renderParams(p); return; }
  for (const [name, d] of Object.entries(p)) {
    const node = paramNodes[name];
    if (!node || node === document.activeElement) continue;
    if (node.classList.contains('meter')) {
      setMeter(node, d);
    } else if (node.tagName === 'SELECT') {
      if (node.value !== String(d.value)) node.value = d.value;
    } else {
      node.textContent = paramValueText(d);
    }
  }
}

// ---------- 延时 ----------

/** 数字输入框的当前值；控件在 HTML 里被注释掉了就用默认值。
 *  控件存在但填了空/乱填时**不**兜底，原样送给服务端去校验——那是用户填错，
 *  悄悄替换成默认值只会让人以为自己填的生效了。 */
const numInput = (node, dflt) => (node ? Number(node.value) : dflt);

/** 元素可能被注释掉，所以事件绑定也得挡一下：直接写 el.x.onclick = ...
 *  在元素缺失时会在加载阶段抛错，整个 app.js 后面的代码全都不会执行
 *  （表现是预览、对焦、相册一起失灵），比少一个按钮严重得多。 */
const onClick = (node, fn) => { if (node) node.onclick = fn; };

onClick(el.tlStart, () => guard(el.tlStart, async () => {
  await post('/api/timelapse/start', {
    interval: numInput(el.tlInterval, 10),
    count: numInput(el.tlCount, 60),
    // 延后开始缺省就是不延后，与服务端的 default=0 一致
    delay: numInput(el.tlDelay, 0),
  });
}));

onClick(el.tlPause, () => guard(el.tlPause, async () => {
  const s = await api('/api/timelapse');
  await post(s.paused ? '/api/timelapse/resume' : '/api/timelapse/pause');
}));

onClick(el.tlAbort, () => guard(el.tlAbort, async () => {
  await post('/api/timelapse/abort');
}));

let lastTakenSeen = 0;

function renderTimelapse(t) {
  // 这块每 1.5s 被 poll() 调一次，缺个元素就会把整轮状态刷新（含预览健康检查）
  // 一起带崩，所以逐个挡
  if (el.tlPause) { el.tlPause.disabled = !t.running; el.tlPause.textContent = t.paused ? '继续' : '暂停'; }
  if (el.tlAbort) el.tlAbort.disabled = !t.running;
  if (el.tlStart) el.tlStart.disabled = t.running;

  // 延时又拍了新的，刷一下相册（查看大图时不打断）
  if (t.taken !== lastTakenSeen) {
    lastTakenSeen = t.taken;
    if (t.taken > 0 && viewerIdx < 0) loadGallery();
  }

  if (!el.tlStatus) return;
  if (!t.running && !t.taken) { el.tlStatus.textContent = '未运行'; return; }
  const pct = t.planned ? Math.round(t.taken / t.planned * 100) : 0;
  let html = `<div class="tl-bar"><span style="width:${pct}%"></span></div>`;
  html += `已拍 <b>${t.taken}</b>`;
  if (t.planned) html += ` / ${t.planned}`;
  // 丢帧数只在真丢了的时候出现，正常任务不该看到这一项
  if (t.dropped) html += ` · 丢 <b>${t.dropped}</b>`;
  if (t.running && t.next_in != null) {
    html += t.paused ? ' · <b>已暂停</b>' : ` · 下一张 <b>${t.next_in}s</b>`;
  }
  // 跑完之后 finish_eta 还在，但那时它已经是过去时刻了，继续显示"预计结束"
  // 会让人以为任务还没完
  if (t.running && t.finish_eta) html += `<br>预计结束 ${t.finish_eta.replace('T', ' ')}`;
  if (t.last_error) html += `<br><span style="color:#ffb0a6">最近错误: ${t.last_error}</span>`;
  el.tlStatus.innerHTML = html;
}

// ---------- 相册 ----------

let photos = [];
let viewerIdx = -1;

function shortTime(iso) {
  return String(iso).replace('T', ' ').slice(5, 19);
}

async function loadGallery() {
  const r = await api('/api/photos?limit=120');
  photos = r.photos;
  el.galCount.textContent = r.total ? `共 ${r.total} 张` : '';
  el.gallery.innerHTML = '';
  if (!photos.length) {
    el.gallery.innerHTML = '<div class="empty">还没有照片。拍一张或跑个延时任务。</div>';
    return;
  }
  photos.forEach((p, i) => {
    const b = document.createElement('button');
    b.className = 'cell' + (p.has_raw ? ' raw' : '');
    b.title = `${p.names.join(' + ')}\n${p.at}`;
    const img = new Image();
    img.loading = 'lazy';
    img.src = `/api/photos/${p.seq}/thumb`;
    img.alt = p.names[0];
    b.appendChild(img);
    const tag = document.createElement('span');
    tag.className = 'tag';
    tag.textContent = p.source === 'timelapse' ? `延时 #${p.seq}` : `#${p.seq}`;
    b.appendChild(tag);
    b.onclick = () => openViewer(i);
    el.gallery.appendChild(b);
  });
}

function openViewer(i) {
  if (i < 0 || i >= photos.length) return;
  viewerIdx = i;
  const p = photos[i];
  el.viewer.classList.remove('hidden');
  el.vImg.classList.remove('actual');
  el.vImg.style.visibility = 'hidden';
  el.vLoading.classList.remove('hidden');
  el.vLoading.textContent = p.has_raw ? '抽取 RAW 内嵌预览…' : '载入全尺寸…';
  el.vTitle.textContent = p.names.join(' + ');
  el.vMeta.textContent = `${shortTime(p.at)} · ${i + 1}/${photos.length}`;
  el.vDownload.href = `/api/photos/${p.seq}/original`;
  el.vImg.src = `/api/photos/${p.seq}/preview`;
  el.vPrev.disabled = i <= 0;
  el.vNext.disabled = i >= photos.length - 1;
  document.body.style.overflow = 'hidden';
}

function closeViewer() {
  el.viewer.classList.add('hidden');
  el.vImg.src = '';
  viewerIdx = -1;
  document.body.style.overflow = '';
}

el.vImg.onload = () => {
  el.vLoading.classList.add('hidden');
  el.vImg.style.visibility = 'visible';
};
el.vImg.onerror = () => {
  if (viewerIdx >= 0) el.vLoading.textContent = '载入失败';
};
// 点图切 100%，看合焦细节
el.vImg.onclick = () => el.vImg.classList.toggle('actual');

el.vClose.onclick = closeViewer;
el.vPrev.onclick = () => openViewer(viewerIdx - 1);
el.vNext.onclick = () => openViewer(viewerIdx + 1);

document.addEventListener('keydown', (e) => {
  if (viewerIdx < 0) return;
  if (e.key === 'Escape') closeViewer();
  else if (e.key === 'ArrowLeft') openViewer(viewerIdx - 1);
  else if (e.key === 'ArrowRight') openViewer(viewerIdx + 1);
});

// ---------- 轮询 ----------

/** 能力/参数/相册这三样要相机在线才读得到。所以不放在启动路径上——
 *  相机关着时它们会失败，页面会一直停在"连接中…"连错误都显示不出来。
 *  改成轮询看到相机连上了再拉；断开后清标记，插回来自动重拉，不用刷新页面。 */
let dataLoaded = false;
let dataLoading = false;
let nextDataTry = 0;

// 读一次参数约 12ms，2 秒一次对相机线程的挤占可以忽略
const PARAM_REFRESH_MS = 2000;
let nextParamRefresh = 0;

async function loadCameraData() {
  if (dataLoaded || dataLoading || Date.now() < nextDataTry) return;
  dataLoading = true;
  try {
    caps = await api('/api/capabilities');
    renderZoom();
    await loadParams();
    await loadGallery();
    dataLoaded = true;
  } catch (e) {
    banner(`读取相机信息失败: ${e.message}`, true);
    nextDataTry = Date.now() + 5000;    // 别每 1.5s 撞一次
  } finally {
    dataLoading = false;
  }
}

async function poll() {
  try {
    const s = await api('/api/status');
    const c = s.camera;
    el.model.textContent = c.model || '未连接';
    el.dot.classList.toggle('on', !!c.connected);
    el.batt.textContent = c.battery ? `电量 ${c.battery}` : '';
    el.fps.textContent = c.lv_active ? `${c.fps} fps` : '';

    if (!c.connected) {
      banner(c.error ? `相机未连接: ${c.error}` : '相机未连接', true);
      if (lvOn) hideStream();
      dataLoaded = false;       // 相机回来时重新读一遍（可能换了机身/改了设置）
      nextDataTry = 0;
    } else if (c.error) {
      banner(c.error, true);
    } else {
      banner(null);
    }
    // 服务端可能已停 LV（如延时任务接管、别处关掉了），同步 UI 并说明原因，
    // 否则画面无声无息变回"预览未开启"，看着像自己坏了
    if (lvOn && !c.lv_active && !s.timelapse.running) {
      hideStream();
      banner('预览已被停止（可能是其他设备关闭的），可重新开启');
    } else {
      checkStall(c);
    }

    renderTimelapse(s.timelapse);
    if (c.connected) loadCameraData();
    // 测光读数一直在变，LV 关着时也要回读（开预览之前就得靠它判断该怎么设）
    if (dataLoaded && c.connected && Date.now() >= nextParamRefresh) {
      nextParamRefresh = Date.now() + PARAM_REFRESH_MS;
      api('/api/params').then(updateParamValues).catch(() => { /* 下轮再说 */ });
    }
  } catch (e) {
    banner(`服务不可达: ${e.message}`, true);
  }
}

function init() {
  if (missingEls.length) {
    // 只在控制台提示：注释掉控件通常是有意为之，不该在界面上弹红条吓人
    console.warn('页面里没有这些元素（HTML 中被注释掉了？相应功能已跳过）:',
                 missingEls.join(', '));
  }
  renderStepRow();
  poll();
  setInterval(poll, 1500);
}

init();
