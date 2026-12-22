// read_page 用的读取脚本。在独立的 JS 世界（isolated world）里跑：
// 网页自己的脚本改不了这里用到的 getComputedStyle 之类的函数，也看不到这段代码。
// 只读：不点、不填、不改页面内容；唯一的副作用是把字幕轨道设成 hidden 让它加载。
//
// 隐藏文字不读（沿用 K37 的教训）：display:none、visibility、透明度、
// 移到屏幕外、sr-only 式裁剪、零高并隐藏溢出、scale(0)、clip-path、字号太小、
// 透明字、字和背景同色、大负值 text-indent、hidden/inert/aria-hidden。
//
// 返回 { title, url, lines, links, videos, truncated, skipped }。
// lines 里的 \u0001N\u0002 是第 N 个链接开始的位置，由 Python 换成编号。
(async (opts) => {
  const MAX_NODES = opts.maxNodes || 40000;
  const MAX_CHARS = opts.maxChars || 60000;
  const MAX_LINKS = opts.maxLinks || 600;
  const TRACK_WAIT = opts.trackWaitMs || 0;

  const out = { title: '', url: location.href, lines: [], links: [], videos: [], truncated: false, skipped: 0 };
  // 去掉控制字符和看不见的格式字符（\u0001/\u0002 也在里面，所以网页伪造不了链接占位）。
  const clean = (s, keepNewlines) => {
    const t = String(s || '').replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]/g, '');
    return keepNewlines ? t.replace(/\r\n?/g, '\n').replace(/\t/g, ' ') : t.replace(/[\t\n\r]/g, ' ');
  };
  out.title = clean(document.title).replace(/\s+/g, ' ').trim().slice(0, 300);
  if (!document.body) return out;

  const SKIP_TAGS = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'SVG', 'CANVAS', 'IFRAME', 'FRAME',
    'FRAMESET', 'OBJECT', 'EMBED', 'INPUT', 'TEXTAREA', 'SELECT', 'OPTION', 'OPTGROUP', 'BUTTON', 'DATALIST',
    'OUTPUT', 'LABEL', 'METER', 'PROGRESS', 'HEAD', 'TITLE', 'META', 'LINK', 'BASE', 'AUDIO', 'VIDEO',
    'PICTURE', 'SOURCE', 'TRACK', 'MAP', 'AREA', 'MATH', 'IMG']);
  const BLOCK = /^(block|flex|grid|list-item|table|table-row|table-caption|flow-root)$/;

  const parseColor = (c) => {
    if (!c || c === 'transparent') return { a: 0, rgb: null };
    const m = /^rgba?\(([^)]+)\)$/.exec(c);
    if (!m) return { a: 1, rgb: null };
    const p = m[1].split(/[\s,\/]+/).filter(Boolean);
    let a = 1;
    if (p.length >= 4) a = p[3].endsWith('%') ? parseFloat(p[3]) / 100 : parseFloat(p[3]);
    return { a: isNaN(a) ? 1 : a, rgb: p.slice(0, 3).map(Number) };
  };

  // 字和背景同色：往上找第一个不透明的背景色。中间有背景图、或者字被绝对定位挪走了、
  // 或者字不在那块背景里面，就不判断（宁可多读，不误删）。
  const bgCache = new WeakMap();
  const sameColorAsBackground = (el, style) => {
    const fg = parseColor(style.color);
    if (!fg.rgb || fg.a < 0.9) return false;
    let cur = el;
    let moved = false;
    const box = el.getBoundingClientRect();
    while (cur && cur.nodeType === 1) {
      const st = cur === el ? style : getComputedStyle(cur);
      if (st.backgroundImage && st.backgroundImage !== 'none') return false;
      const bg = parseColor(st.backgroundColor);
      if (bg.rgb && bg.a >= 0.95) {
        if (moved) return false;
        const b = cur.getBoundingClientRect();
        if (box.left < b.left - 1 || box.top < b.top - 1 || box.right > b.right + 1 || box.bottom > b.bottom + 1) return false;
        const d = Math.abs(fg.rgb[0] - bg.rgb[0]) + Math.abs(fg.rgb[1] - bg.rgb[1]) + Math.abs(fg.rgb[2] - bg.rgb[2]);
        return d < 24;
      }
      if (st.position === 'absolute' || st.position === 'fixed') moved = true;
      cur = cur.parentElement;
    }
    if (moved) return false;
    const d = Math.abs(fg.rgb[0] - 255) + Math.abs(fg.rgb[1] - 255) + Math.abs(fg.rgb[2] - 255);
    return d < 24;  // 一路都透明，底下是白色画布
  };
  const textHidden = (el, style) => {
    if (bgCache.has(el)) return bgCache.get(el);
    let hidden = parseFloat(style.fontSize) < 4 ||
      parseColor(style.color).a < 0.1 ||
      parseColor(style.webkitTextFillColor).a < 0.1 ||
      parseFloat(style.textIndent) <= -999;
    if (!hidden) hidden = sameColorAsBackground(el, style);
    bgCache.set(el, hidden);
    return hidden;
  };

  const DOC_W = Math.max(document.documentElement.scrollWidth, innerWidth);
  const elementHidden = (el, style, opacity) => {
    if (style.display === 'none' || style.visibility !== 'visible' || style.contentVisibility === 'hidden') return true;
    if (opacity < 0.1) return true;
    if (el.hidden || el.inert || el.getAttribute('aria-hidden') === 'true') return true;
    if (style.display === 'contents' || el.tagName === 'BR') return false;
    const box = el.getBoundingClientRect();
    const clipped = style.overflow !== 'visible' || style.overflowX !== 'visible' || style.overflowY !== 'visible' ||
      (style.clip && style.clip !== 'auto');
    if (style.clipPath && style.clipPath !== 'none') return true;
    if (clipped && (box.width < 2 || box.height < 2)) return true;
    if (style.transform && style.transform !== 'none' && (box.width === 0 || box.height === 0)) return true;
    if (box.right + scrollX <= 0 || box.bottom + scrollY <= 0) return true;
    if (box.left + scrollX >= DOC_W + 50) return true;
    return false;
  };

  let line = '';
  let chars = 0;
  let visited = 0;
  let activeLink = -1;
  const flush = () => {
    const t = line.replace(/[ \u00a0]+/g, ' ').replace(/ ?\n ?/g, '\n').trim();
    if (t) { out.lines.push(t); chars += t.length; }
    line = '';
  };
  const stop = () => visited > MAX_NODES || chars > MAX_CHARS;

  const kidsOf = (el) => {
    if (el.shadowRoot) return el.shadowRoot.childNodes;
    if (el.tagName === 'SLOT') {
      const assigned = el.assignedNodes({ flatten: true });
      if (assigned.length) return assigned;
    }
    return el.childNodes;
  };

  const walk = (node, parentStyle, parentEl, opacity, pre) => {
    if (stop()) { out.truncated = true; return; }
    visited++;
    if (node.nodeType === 3) {
      if (!parentEl || textHidden(parentEl, parentStyle)) return;
      let text = clean(node.data, pre);
      if (!pre) text = text.replace(/\s+/g, ' ');
      if (!text) return;
      line += text;
      if (activeLink >= 0) {
        const link = out.links[activeLink];
        if (link.text.length < 200) link.text += text.replace(/\s+/g, ' ');
      }
      return;
    }
    if (node.nodeType !== 1) return;
    const el = node;
    if (SKIP_TAGS.has(el.tagName)) {
      if (el.tagName === 'IMG' && activeLink >= 0 && !out.links[activeLink].alt) {
        const st = getComputedStyle(el);
        if (!elementHidden(el, st, opacity)) out.links[activeLink].alt = clean(el.alt || el.title || '').slice(0, 80);
      }
      return;
    }
    if (el.tagName === 'DIALOG' && !el.open) return;
    const style = getComputedStyle(el);
    const own = parseFloat(style.opacity);
    const op = opacity * (isNaN(own) ? 1 : own);
    if (elementHidden(el, style, op)) { out.skipped++; return; }

    const tag = el.tagName;
    const block = BLOCK.test(style.display) || tag === 'BR' || tag === 'HR';
    if (block) flush();
    if (tag === 'BR') return;
    const heading = /^H[1-6]$/.test(tag) ? Number(tag[1]) : 0;
    if (heading) line += '#'.repeat(heading) + ' ';
    if (style.display === 'list-item') line += '- ';

    let myLink = -1;
    if (tag === 'A' && typeof el.href === 'string' && el.href && out.links.length < MAX_LINKS) {
      myLink = out.links.length;
      out.links.push({ href: el.href, text: '', alt: '', aria: clean(el.getAttribute('aria-label') || el.title || '').slice(0, 80) });
      line += '\u0001' + myLink + '\u0002';
    }
    const savedLink = activeLink;
    if (myLink >= 0) activeLink = myLink;

    let kids = kidsOf(el);
    if (tag === 'DETAILS' && !el.open) kids = Array.from(el.children).filter((c) => c.tagName === 'SUMMARY');
    const isPre = pre || /^pre/.test(style.whiteSpace);
    for (const child of kids) {
      if (stop()) { out.truncated = true; break; }
      walk(child, style, el, op, isPre);
    }
    activeLink = savedLink;
    if (style.display === 'table-cell') line += ' ';
    if (block) flush();
  };

  walk(document.body, getComputedStyle(document.body), document.body, 1, false);
  flush();
  for (const link of out.links) {
    link.text = link.text.replace(/\s+/g, ' ').trim().slice(0, 200);
  }

  // 视频：只报封面、说明和字幕，不播放。
  const videos = Array.from(document.querySelectorAll('video')).slice(0, 10);
  const tracks = [];
  for (const v of videos) {
    const st = getComputedStyle(v);
    if (st.display === 'none' || st.visibility !== 'visible') continue;
    const info = {
      poster: v.poster || '',
      label: clean(v.getAttribute('aria-label') || v.getAttribute('title') || '').slice(0, 120),
      tracks: [],
    };
    for (const t of v.querySelectorAll('track')) {
      if (!/^(subtitles|captions)$/.test(t.kind || 'subtitles')) continue;
      const item = { kind: t.kind, label: clean(t.label).slice(0, 40), lang: clean(t.srclang).slice(0, 20), cues: '' };
      info.tracks.push(item);
      if (t.track) {
        if (t.track.mode === 'disabled') t.track.mode = 'hidden';
        tracks.push([t, item]);
      }
    }
    out.videos.push(info);
  }
  if (TRACK_WAIT > 0 && tracks.length) {
    const deadline = Date.now() + TRACK_WAIT;
    while (Date.now() < deadline && tracks.some(([t]) => t.readyState < 2)) {
      await new Promise((r) => setTimeout(r, 100));
    }
    for (const [t, item] of tracks) {
      const cues = t.track && t.track.cues ? Array.from(t.track.cues).slice(0, 400) : [];
      let text = '';
      let last = '';
      for (const cue of cues) {
        const c = clean(cue.text || '').replace(/<[^>]*>/g, '').replace(/\s+/g, ' ').trim();
        if (!c || c === last) continue;
        if (text.length + c.length > 4000) break;
        text += (text ? '\n' : '') + c;
        last = c;
      }
      item.cues = text;
    }
  }
  return out;
})
