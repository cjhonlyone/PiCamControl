'use strict';

const $ = (id) => document.getElementById(id);
const el = {
  model: $('model'), batt: $('batt'), fps: $('fps'), dot: $('dot'),
  banner: $('banner'), stage: $('stage'), preview: $('preview'),
  placeholder: $('placeholder'), tapmark: $('tapmark'), tapHint: $('tapHint'),
  lvBtn: $('lvBtn'), shotBtn: $('shotBtn'), zoomRow: $('zoomRow'),
  afBtn: $('afBtn'), focusHint: $('focusHint'), params: $('params'),
  tlInterval: $('tlInterval'), tlCount: $('tlCount'), tlDelay: $('tlDelay'),
  tlStart: $('tlStart'), tlPause: $('tlPause'), tlAbort: $('tlAbort'),
  tlStatus: $('tlStatus'), lastShot: $('lastShot'),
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

function showStream() {
  // 加时间戳避免浏览器复用旧的 multipart 连接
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

el.lvBtn.onclick = () => guard(el.lvBtn, async () => {
  if (lvOn) {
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

document.querySelectorAll('button.fx').forEach((b) => {
  b.onclick = () => guard(b, async () => {
    const r = await post('/api/focus/manual', { steps: +b.dataset.step });
    el.focusHint.textContent = `对焦步进 ${r.steps > 0 ? '+' : ''}${r.steps}`;
  });
});

el.afBtn.onclick = () => guard(el.afBtn, async () => {
  await post('/api/focus/auto');
  el.focusHint.textContent = '自动对焦完成';
});

// ---------- 拍照 ----------

el.shotBtn.onclick = () => guard(el.shotBtn, async () => {
  el.shotBtn.textContent = '拍摄中…';
  try {
    const r = await post('/api/capture');
    el.lastShot.innerHTML = '';
    if (r.thumbnail_b64) {
      const img = new Image();
      img.src = `data:image/jpeg;base64,${r.thumbnail_b64}`;
      el.lastShot.appendChild(img);
    }
    const s = document.createElement('div');
    s.innerHTML = `<b>${r.name}</b><br>${r.at}<br>已存相机 SD 卡`;
    el.lastShot.appendChild(s);
  } finally {
    el.shotBtn.textContent = '拍照';
  }
});

// ---------- 参数 ----------

const PARAM_LABELS = {
  iso: 'ISO', shutterspeed: '快门', 'f-number': '光圈',
  exposurecompensation: '曝光补偿', whitebalance: '白平衡',
  imagequality: '画质', imagesize: '尺寸', focusmode: '对焦模式',
  expprogram: '曝光模式', capturetarget: '存储位置',
  liveviewsize: '预览尺寸', liveviewafmode: 'LV 对焦区域',
};

async function loadParams() {
  const p = await api('/api/params');
  el.params.innerHTML = '';
  for (const [name, d] of Object.entries(p)) {
    const wrap = document.createElement('div');
    wrap.className = 'p';
    const lab = document.createElement('label');
    lab.textContent = PARAM_LABELS[name] || name;
    wrap.appendChild(lab);

    if (d.readonly || !d.choices) {
      const span = document.createElement('span');
      span.className = 'ro';
      span.textContent = d.readonly ? `${d.value}（只读）` : String(d.value);
      wrap.appendChild(span);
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
    }
    el.params.appendChild(wrap);
  }
}

// ---------- 延时 ----------

el.tlStart.onclick = () => guard(el.tlStart, async () => {
  await post('/api/timelapse/start', {
    interval: +el.tlInterval.value,
    count: +el.tlCount.value,
    delay: +el.tlDelay.value,
  });
});

el.tlPause.onclick = () => guard(el.tlPause, async () => {
  const s = await api('/api/timelapse');
  await post(s.paused ? '/api/timelapse/resume' : '/api/timelapse/pause');
});

el.tlAbort.onclick = () => guard(el.tlAbort, async () => {
  await post('/api/timelapse/abort');
});

function renderTimelapse(t) {
  el.tlPause.disabled = !t.running;
  el.tlAbort.disabled = !t.running;
  el.tlStart.disabled = t.running;
  el.tlPause.textContent = t.paused ? '继续' : '暂停';

  if (!t.running && !t.taken) { el.tlStatus.textContent = '未运行'; return; }
  const pct = t.planned ? Math.round(t.taken / t.planned * 100) : 0;
  let html = `<div class="tl-bar"><span style="width:${pct}%"></span></div>`;
  html += `已拍 <b>${t.taken}</b>`;
  if (t.planned) html += ` / ${t.planned}`;
  if (t.running && t.next_in != null) {
    html += t.paused ? ' · <b>已暂停</b>' : ` · 下一张 <b>${t.next_in}s</b>`;
  }
  if (t.finish_eta) html += `<br>预计结束 ${t.finish_eta.replace('T', ' ')}`;
  if (t.last_error) html += `<br><span style="color:#ffb0a6">最近错误: ${t.last_error}</span>`;
  el.tlStatus.innerHTML = html;
}

// ---------- 轮询 ----------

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
    } else if (c.error) {
      banner(c.error, true);
    } else {
      banner(null);
    }
    // 服务端可能已停 LV（如延时任务接管），同步 UI
    if (lvOn && !c.lv_active && !s.timelapse.running) hideStream();

    renderTimelapse(s.timelapse);
  } catch (e) {
    banner(`服务不可达: ${e.message}`, true);
  }
}

async function init() {
  try {
    caps = await api('/api/capabilities');
    renderZoom();
    await loadParams();
  } catch (e) {
    banner(`初始化失败: ${e.message}`, true);
  }
  poll();
  setInterval(poll, 1500);
}

init();
