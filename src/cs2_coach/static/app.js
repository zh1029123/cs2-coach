const app = document.getElementById('app');
const h = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const site = document.body?.dataset || {};
const slumpLabel=()=>site.slumpLabel || '失常';
const assetNames = names => new Set((names || '').split(' ').filter(Boolean));
const labels = {awaiting_platform:'等待平台授权',platform_failed:'平台评分获取失败',needs_analysis:'报告待更新',stale:'报告待更新',awaiting_analysis:'尚未生成报告',queued:'等待分析',parsing:'解析中',analyzing:'分析中',complete:'已完成',failed:'失败',partial_failure:'部分失败',blocked:'数据待核对',awaiting_configuration:'等待分析配置',parsed_only:'已解析',teammate:'队友',absent:'未参赛'};
const badge = status => `<span class="badge ${Object.hasOwn(labels,status)?status:''}">${h(labels[status] || '处理中')}</span>`;
const date = value => value ? new Date(value).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}) : '—';
const decimalFormats = [0,1,2,3,4,5,6].map(digits=>new Intl.NumberFormat('en-US',{
  useGrouping:false,minimumFractionDigits:digits,maximumFractionDigits:digits,
}));
const number = (n, places=1) => n == null || !Number.isFinite(Number(n)) ? '—' : decimalFormats[places].format(n);
// 0.996 显示成红色的 1.00 会让分数和颜色互相矛盾。临界值保留能看出差异的精度。
function ratingNumber(value) {
  if (!Number.isFinite(value)) return '—';
  let digits=2;
  while (value<1 && digits<6 && Number(number(value,digits))===1) digits++;
  return number(value,digits);
}
function measuredValue(metric,top,bottom,field='value') {
  if (metric?.[field]==null) return null;
  return Number.isFinite(metric[top]) && metric[bottom]>0 ? metric[top]/metric[bottom] : metric[field];
}
const ratingClass = value => value == null ? '' : (value >= 1 ? 'rating-good' : 'rating-bad');
const TONE_CLASS = {low:'t-red', below:'t-amber', normal:'t-green', high:'t-violet'};
const toneClass = (tone, fallback='t-blue') => TONE_CLASS[tone] || fallback;
// 单场与逐场记录没有聚合页的 tones。未给阈值时使用 scores.TONE_RULES 的同一分界。
const SINGLE_BANDS={adr:[46.87,65.04,90.22],rws:[7,9,12]};
function statColor(key,value,totals) {
  if (!Number.isFinite(value)) return '';
  if (key==='rating') return ratingClass(value);
  const bands=totals?.tone_rules?.[key]||SINGLE_BANDS[key];
  if (bands && key in SINGLE_BANDS) {
    const [low,below,high]=bands;
    return value<low?'t-red':value<below?'t-amber':value<high?'t-green':'t-violet';
  }
  return toneClass(totals?.tones?.[key],'');
}

function scores(s) {
  const cell=(key,label,value,digits)=>`<span><small>${label}</small><strong class="num ${key} ${statColor(key,value)}">${key==='rating'?ratingNumber(value):number(value,digits)}</strong></span>`;
  return `<div class="player-stats">
    ${cell('rating','Rating',s.local_rating?.value,2)}${cell('rws','RWS',s.rws?.value,2)}${cell('adr','ADR',s.adr,1)}
    ${cell('kills','击杀',s.k,0)}${cell('deaths','死亡',s.d,0)}${cell('assists','助攻',s.a,0)}
  </div>`;
}

// 柱色区分场景，柱高表示次数。
const BAR_RAMP = {blue:['c1','c2','c3','c4','c5'], violet:['v1','v2','v3','v4']};
const pct = m => m?.value == null ? '—' : `${number(measuredValue(m,'numerator','denominator') * 100,1)}%`;
const mcell = (label,value,tone) => `<span class="mcell"><i>${label}</i><b class="num ${toneClass(tone)}">${value}</b></span>`;
// 还没有地图名：排队/解析中写「正在读取」，失败或其它终态写「未知地图」，别让失败场一直显示在读取。
const mapName = m => (m.match?.map_name || (BUSY_STATES.includes(m.status) ? '正在读取' : '未知地图')).replace(/^de_/,'').toUpperCase();
const done = m => m.players.filter(p=>p.status==='complete').length;
const participants = m => m.players.filter(p=>p.status!=='absent'&&p.status!=='teammate').length;
const get = async (path, allowMissing=false) => {
  const response = await fetch(path);
  if (allowMissing && response.status===404) return null;
  if (!response.ok) throw new Error('无法读取此页面');
  return response.json();
};
let lastSignature = '', lastRoute = '', renderedEntry = '';
let reportSection = '';   // 报告页当前模块（按历史条目保存）
function lineIcon(path) {
  return `<svg viewBox="0 0 24 24" class="line-icon" aria-hidden="true"><path d="${path}"/></svg>`;
}
const chevron=direction=>lineIcon({left:'m15 5-7 7 7 7',right:'m9 5 7 7-7 7',down:'m5 9 7 7 7-7'}[direction]);

function backLink(fallback, extraClass = "") {
  const target=navigation.backInfo(fallback);
  return `<a class="back ${h(extraClass)}" data-back href="${h(target.route)}">${chevron("left")}返回${h(target.label)}</a>`;
}
function updateNavigation() {
  for(const tab of ['matches','players','upload']) {
    const link=document.getElementById('nav-'+tab), active=navigation.section===tab;
    link.classList.toggle('active',active);
    if(active) link.setAttribute('aria-current','page'); else link.removeAttribute('aria-current');
  }
}
function restoreView(view) {
  for(const el of document.querySelectorAll('details[data-key]')) el.open=(view.opened||[]).includes(el.dataset.key);
  window.scrollTo(0,view.scroll||0);
}


// 还没解析完的比赛（排队中、解析失败）后端给的是空 match，不能直接读 teams：
// 那样整个比赛列表会渲染失败，整页只剩「页面暂时无法读取」。
const matchTeams = m => {
  const teams=m.match?.teams;
  if (!Array.isArray(teams) || teams.length!==2 || !teams.every(t=>Number.isInteger(t?.score) && t.score>=0)) return null;
  const size=t=>Array.isArray(t.tracked_steamids)?t.tracked_steamids.length:0;
  return size(teams[0])===size(teams[1])?null:[...teams].sort((a,b)=>size(b)-size(a));
};
function outcome(m) {
  const teams=matchTeams(m);
  if (!teams) return 'pending';
  return teams[0]?.score > teams[1]?.score ? 'win' : teams[0]?.score < teams[1]?.score ? 'loss' : 'draw';
}
function score(m) {
  const teams=matchTeams(m);
  if (!teams) return '<div class="score">···</div>';
  const state=outcome(m);
  return `<div class="score ${state}">${h(teams[0]?.score??0)}<span class="divider">:</span>${h(teams[1]?.score??0)}<small>${{win:'胜利',loss:'失败',draw:'平局'}[state]}</small></div>`;
}
const knownMaps=assetNames(site.mapIcons);
const mapIcon=m=>knownMaps.has(m.match?.map_name)?`<img class="map-icon" src="/static/maps/${h(m.match.map_name)}.png" alt="${h(mapName(m))} 地图标识" loading="lazy">`:'<span class="map-icon map-placeholder" aria-hidden="true">◇</span>';
// Only confirmed match times are shown; the import timestamp is deliberately not displayed.
const matchDate=m=>m.started_at?date(m.started_at):(m.match_date?m.match_date.replaceAll('-','/'):null);
const avatar=p=>`<span class="avatar"><span class="avatar-fallback" aria-hidden="true">${h([...(p.name||'')][0]||'?')}</span>${p.avatar_url?`<img src="${h(p.avatar_url)}" alt="" class="avatar-img" loading="lazy">`:''}</span>`;
document.addEventListener('error',event=>{
  const img=event.target;
  if(img?.classList?.contains('avatar-img')) img.hidden=true;
},true);
// 有 Steam 素材时优先用动态原版，并按系统"减少动态效果"回退到静态版本。
const motionAllowed = () => !(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
function profileAvatar(p) {
  const c=p.cosmetics||{};
  // 先出静态图（几十 KB 秒开），动态原版随后替换，动画照常保留。
  const still=c['avatar-static']||c.avatar;
  const source=still||p.avatar_url;
  const inner=`<span class="avatar-fallback" aria-hidden="true">${h([...p.name][0]||'?')}</span>`+
    (source?`<img class="avatar-img" src="${h(source)}"${c.avatar&&c.avatar!==source&&motionAllowed()?` data-animated="${h(c.avatar)}"`:''} alt="" loading="lazy">`:'');
  const frameStill=c['frame-static']||c.frame;
  const frameSource=c.frame||c['frame-static'];   // 动态框太大被跳过时只存了静态框，同样要画出来
  const frame=frameSource
    ? `<span class="avatar-frame"><img src="${h(frameStill)}"${frameSource!==frameStill&&motionAllowed()?` data-animated="${h(c.frame)}"`:''} alt=""></span>`
    : '';
  return `<span class="avatar-wrap"><span class="avatar">${inner}</span>${frame}</span>`;
}
function upgradeAnimatedImages() {
  for (const image of document.querySelectorAll('img[data-animated]')) {
    const source = image.dataset.animated;
    image.removeAttribute('data-animated');
    if (!source || !motionAllowed()) continue;
    const loader = new Image();
    loader.onload = () => { image.src = source; };
    loader.src = source;
  }
}
function nameplateMarkup(p) {
  const source=p.cosmetics?.nameplate;
  return source ? `<span class="nameplate-holder" data-nameplate="${h(source)}"${p.avatar_url?` data-poster="${h(p.avatar_url)}"`:''}></span>` : '';
}
function mountNameplates(root=document) {
  for (const holder of root.querySelectorAll('[data-nameplate]')) {
    const source = holder.dataset.nameplate;
    if (!source || !motionAllowed() || holder.querySelector('video')) continue;
    const poster = holder.dataset.poster ? ` poster="${h(holder.dataset.poster)}"` : '';
    const type = source.endsWith('.webm') ? 'video/webm' : 'video/mp4';
    holder.innerHTML = `<video class="nameplate" autoplay loop muted playsinline preload="metadata"${poster}><source src="${h(source)}" type="${type}"></video><span class="nameplate-scrim"></span>`;
  }
}
// 只调整缩略图条本身，避免将个人页竖向位置拉到别的模块。
function showActiveThumb(strip) {
  const active=strip?.querySelector('.on');
  if (!active) return;
  const box=active.getBoundingClientRect(), bounds=strip.getBoundingClientRect();
  if (box.left<bounds.left || box.right>bounds.right)
    strip.scrollLeft+=box.left-bounds.left-(bounds.width-box.width)/2;
}
function fitProfile() {
  fitTrendDots();
  fitHeatMarker();
  for (const strip of document.querySelectorAll('.heat-strip,.weapon-strip')) showActiveThumb(strip);
}
function afterRender() {
  fitAvatarFrames();
  fitProfile();
  paintUtility();       // 整块重渲染后把选中的道具路径按缓存恢复出来（不重播动画）
  setTimeout(upgradeAnimatedImages, 400);
  setTimeout(mountNameplates, 900);   // 先让文字和静态素材出现，再挂动态背景
}

// 报告章节切换（一次只显示一个模块）与趋势指标切换。
function setReportSection(key, scroll=false) {
  const blocks=[...document.querySelectorAll('.report-block')];
  const target=blocks.find(block=>block.dataset.module===key);
  for(const block of blocks) {
    const on=block===target;
    block.classList.toggle('on',on);
    const button=block.querySelector('.report-nav-item');
    if(button) { button.classList.toggle('on',on); button.setAttribute('aria-expanded',String(on)); }
    const panel=block.querySelector('.report-panel');
    if(panel) panel.classList.toggle('on',on);
  }
  reportSection=key;
  if (scroll && target) {
    const top=window.scrollY+target.getBoundingClientRect().top-16;
    if (window.scrollY>top+4) window.scrollTo({top:Math.max(0,top),behavior:motionAllowed()?'smooth':'auto'});
  }
}
document.addEventListener('click', event => {
  const menu=document.querySelector('.profile-menu[open]');
  const jump=event.target.closest?.('[data-profile-jump]');
  if (menu && (jump || !menu.contains(event.target))) menu.open=false;
  if (jump) {
    const target=document.getElementById(jump.dataset.profileJump);
    target?.focus({preventScroll:true});
    target?.scrollIntoView({block:'start'});
    return;
  }
  const thumb = event.target.closest ? event.target.closest('.weapon-thumb') : null;
  if (thumb && Array.isArray(lastPayload)) { pickWeapon(thumb.dataset.weapon); return; }
  const heat = event.target.closest ? event.target.closest('.heat-thumb,[data-heat-view],[data-heat-side],[data-heat-kind],'
    + '[data-heat-layer],[data-utility-kind],[data-utility-scope]') : null;
  if (heat && Array.isArray(lastPayload)) {
    const player=currentPayloadPlayer();
    const infos=player?heatMapInfo(player):[];
    if (heat.dataset.heatMap) pickHeat(infos,'map',heat.dataset.heatMap);
    else if (heat.dataset.heatView) pickHeat(infos,'view',heat.dataset.heatView);
    else if (heat.dataset.heatSide) pickHeat(infos,'side',heat.dataset.heatSide);
    else if (heat.dataset.heatKind) pickHeat(infos,'kind',heat.dataset.heatKind);
    else if (heat.dataset.heatLayer) pickHeat(infos,'layer',heat.dataset.heatLayer);
    else if (heat.dataset.utilityKind) pickUtility('kind',heat.dataset.utilityKind);
    else if (heat.dataset.utilityScope) pickUtility('scope',heat.dataset.utilityScope);
    return;
  }
  // 高频点位明细：点中某一项才在图上标出对应编号，再点一次取消。
  const spot = event.target.closest ? event.target.closest('[data-heat-spot]') : null;
  if (spot) {
    const index=Number(spot.dataset.heatSpot);
    heatSpot = heatSpot===index ? null : index;
    paintHeatMarkers();
    return;
  }
  // 道具：点图标或明细里的一条，都在图上画出这一条的飞行路径，再点一次取消。
  const util = event.target.closest ? event.target.closest('[data-util-index]') : null;
  if (util) { pickUtilitySpot(Number(util.dataset.utilIndex)); return; }
  // 地图缩放按钮：放大 / 缩小以图中心为锚点，复位回到整张图。
  const zoom = event.target.closest ? event.target.closest('[data-heat-zoom]') : null;
  if (zoom) {
    const svg=zoom.closest('.heat-map')?.querySelector('.heat-overlay');
    if (zoom.dataset.heatZoom==='reset') heatZoomReset(svg);
    else heatZoomBy(svg, zoom.dataset.heatZoom==='in'?1.7:1/1.7);
    return;
  }
  const button = event.target.closest ? event.target.closest('.report-nav-item') : null;
  if (button) setReportSection(button.dataset.reportTarget, true);
  const trend = event.target.closest ? event.target.closest('[data-trend]') : null;
  if (trend && Array.isArray(lastPayload)) { trendMetric=trend.dataset.trend; rerenderTrend(); return; }
  const chart=event.target.closest?.('.trend-plot svg');
  if (chart) pickTrendOrder(chart,event);
});
document.addEventListener('keydown',event=>{
  if (event.key==='Escape') {
    const menu=document.querySelector('.profile-menu[open]');
    if (menu) { menu.open=false; menu.querySelector('summary').focus(); }
  }
  const chart=event.target.closest?.('.trend-plot svg');
  if (!chart) return;
  const count=Number(chart.getAttribute('aria-valuemax'));
  const order={Home:1,End:count,ArrowLeft:trendOrder-1,ArrowRight:trendOrder+1,ArrowDown:trendOrder-1,ArrowUp:trendOrder+1}[event.key];
  if (!Number.isInteger(order)) return;
  event.preventDefault();
  selectTrendMatch(chart,Math.max(1,Math.min(count,order)));
});
window.addEventListener('resize',fitProfile);
// 明细行悬停时把对应的图标放到最上层并放大一点，密集处也能看清说的是哪一条。
function clearUtilityHover() {
  const card=document.getElementById('heat-card');
  if (!card) return;
  for (const marker of card.querySelectorAll('.util-marker.hover')) marker.classList.remove('hover');
}
document.addEventListener('pointerover', event => {
  const item=event.target.closest ? event.target.closest('.util-item') : null;
  const layer=document.querySelector('#heat-card .util-marker-layer');
  if (!item||!layer) return;
  const marker=layer.querySelector(`.util-marker[data-util-index="${Number(item.dataset.utilIndex)}"]`);
  if (!marker||marker.classList.contains('hover')) return;
  clearUtilityHover();
  marker.classList.add('hover');
  layer.appendChild(marker);
});
document.addEventListener('pointerout', event => {
  if (event.target.closest&&event.target.closest('.util-item')) clearUtilityHover();
});
// 常用武器：方向键切换；鼠标拖拽与触摸滑动都能左右切换（拖拽后不触发缩略图点击）
document.addEventListener('keydown', event => {
  const card = document.getElementById('weapon-card');
  if (!card || !Array.isArray(lastPayload)) return;
  if (document.activeElement !== card && !card.contains(document.activeElement)) return;
  if (event.key === 'ArrowRight' || event.key === 'ArrowLeft') {
    event.preventDefault();
    stepWeapon(event.key === 'ArrowRight' ? 1 : -1);
  }
});
// 常用武器：按钮条可以拖动/滚轮横向滑动；点击按钮切换武器
(function () {
  let down = false, startX = 0, startScroll = 0, moved = false;
  const strip = () => document.querySelector('.weapon-strip');
  document.addEventListener('pointerdown', event => {
    const zone = event.target.closest ? event.target.closest('.weapon-strip') : null;
    if (!zone) return;
    down = true; moved = false; startX = event.clientX; startScroll = zone.scrollLeft;
  });
  document.addEventListener('pointermove', event => {
    if (!down) return;
    const zone = strip();
    if (!zone) return;
    const dx = event.clientX - startX;
    if (Math.abs(dx) > 4) {
      moved = true;
      event.preventDefault();
      zone.scrollLeft = startScroll - dx;
    }
  });
  document.addEventListener('pointerup', () => { down = false; });
  document.addEventListener('pointerleave', () => { down = false; });
  document.addEventListener('wheel', event => {
    const zone = event.target.closest ? event.target.closest('.weapon-strip') : null;
    if (!zone || Math.abs(event.deltaY) <= Math.abs(event.deltaX)) return;
    zone.scrollLeft += event.deltaY;
    event.preventDefault();
  }, {passive: false});
  document.addEventListener('click', event => {
    if (moved && event.target.closest && event.target.closest('.weapon-strip')) {
      event.preventDefault(); event.stopPropagation();
    }
    moved = false;
  }, true);
})();
// 每张头像框的内窗位置和大小都不一样：用画布量出透明内窗，再把框缩放到正好套住头像。
async function analyzeFrame(img) {
  if (!img.complete) await img.decode().catch(() => {});
  const width = img.naturalWidth || img.width;
  const height = img.naturalHeight || img.height;
  if (!width || !height) return null;
  const canvas = document.createElement('canvas');
  canvas.width = width; canvas.height = height;
  const context = canvas.getContext('2d', {willReadFrequently: true});
  context.drawImage(img, 0, 0);
  const {data} = context.getImageData(0, 0, width, height);
  const alpha = (x, y) => data[(y * width + x) * 4 + 3];
  const outside = new Uint8Array(width * height);
  const queue = [];
  for (let x = 0; x < width; x++) { queue.push([x, 0], [x, height - 1]); }
  for (let y = 0; y < height; y++) { queue.push([0, y], [width - 1, y]); }
  while (queue.length) {
    const [x, y] = queue.pop();
    if (x < 0 || y < 0 || x >= width || y >= height || outside[y * width + x] || alpha(x, y) > 8) continue;
    outside[y * width + x] = 1;
    queue.push([x + 1, y], [x - 1, y], [x, y + 1], [x, y - 1]);
  }
  let minX = width, minY = height, maxX = -1, maxY = -1;
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      if (outside[y * width + x] || alpha(x, y) > 8) continue;
      if (x < minX) minX = x;
      if (x > maxX) maxX = x;
      if (y < minY) minY = y;
      if (y > maxY) maxY = y;
    }
  }
  if (maxX < 0) return null;
  return {width, height, windowX: minX, windowY: minY, windowW: maxX - minX + 1, windowH: maxY - minY + 1};
}
async function fitAvatarFrames() {
  for (const wrap of document.querySelectorAll('.avatar-wrap')) {
    const box = wrap.querySelector('.avatar-frame');
    const image = box && box.querySelector('img');
    const avatar = wrap.querySelector('.avatar');
    if (!box || !image || !avatar) continue;
    try {
      const frame = await analyzeFrame(image);
      if (!frame) continue;
      const size = avatar.getBoundingClientRect().width;
      if (!size) continue;
      const scale = size / frame.windowW;
      box.style.width = `${(frame.width * scale).toFixed(2)}px`;
      box.style.height = `${(frame.height * scale).toFixed(2)}px`;
      box.style.left = `${(-frame.windowX * scale).toFixed(2)}px`;
      box.style.top = `${((size - frame.windowH * scale) / 2 - frame.windowY * scale).toFixed(2)}px`;
    } catch (error) { /* 读不到画布时保留 CSS 里的近似比例 */ }
  }
}

const woeTag = () => `<span class="woe-tag">${h(slumpLabel())}</span>`;

function matchCard(m, personal=null) {
  const p = personal && m.players.find(p=>p.steamid===personal);
  const rating = p?.stats?.local_rating?.value;
  const mvp = Boolean(personal) && (m.mvp_steamids || []).includes(personal);
  const woe = Boolean(personal) && m.slump && m.slump.steamid === personal;
  const target = p ? `#/match/${m.id}/player/${personal}` : `#/match/${m.id}`;
  const stamp = h(matchDate(m));
  const awards=`${mvp?'<span class="mvp-tag">MVP</span>':''}${woe?woeTag():''}`;
  const head=`<div class="match-map">${mapIcon(m)}<div class="match-info">
    <span class="map-title"><span class="mapname">${h(mapName(m))}</span>${awards}</span>
    ${stamp?`<time class="match-date">${stamp}</time>`:''}</div></div>${score(m)}`;
  if (p) return `<a class="card link match-card personal ${outcome(m)}" href="${target}">${head}
    <div class="match-person"><span class="person-rating"><small>Rating</small>
    <strong class="rating-value ${ratingClass(rating)}">${ratingNumber(rating)}</strong></span>${p.status==='complete'||m.status==='parsed_only'?'':badge(p.status)}</div></a>`;
  const count=participants(m), finished=m.status==='complete'||m.status==='parsed_only';
  return `<a class="card link match-card ${outcome(m)}${finished?'':' processing'}" href="${target}">${head}<div class="match-state">${finished?chevron('right'):badge(m.status)}${finished||!count?'':`<small>${done(m)}/${count} 人完成</small>`}</div></a>`;
}

function teamSummary(s) {
  if(!s || !s.matches) return '';
  const label=name=>h(String(name||'未知地图').replace(/^de_/,'').toUpperCase());
  const tone=(value,explicit)=>toneClass(explicit, value==null?'t-blue':value>0.5?'t-green':value<0.5?'t-red':'t-blue');
  // 页面 CSP 禁止内联 style，条形图用 SVG 属性表达宽度。
  let offset=0;
  const bar=[['win','#218668'],['draw','#d3b578'],['loss','#ba5260']].map(([key,color])=>{
    const width=Math.max(s.results[key]/s.matches*100,0);
    const rect=`<rect x="${offset.toFixed(2)}" y="0" width="${width.toFixed(2)}" height="8" fill="${color}"/>`;
    offset+=width;
    return rect;
  }).join('');
  return `<section class="card totals team">
    <div class="section-label"><h2>五排战绩</h2><small class="team-scope">全部五排比赛</small></div>
    <div class="hero-row"><div class="hero-main"><small>胜率</small><b class="num ${tone(s.win_rate.value, s.win_rate_tone)}">${pct(s.win_rate)}</b></div>
      <div class="hero-side"><span><i>场数</i><b class="num t-blue">${s.matches}</b></span><span><i>胜 / 平 / 负</i><b class="num"><i class="w">${s.results.win}</i>-<i class="d">${s.results.draw}</i>-<i class="l">${s.results.loss}</i></b></span></div></div>
    <svg class="team-bar" viewBox="0 0 100 8" preserveAspectRatio="none" aria-hidden="true">${bar}</svg>
    <div class="metric-grid team-maps">${s.maps.map(m=>`<span class="mcell"><i>${label(m.map_name)}</i><em>${m.matches} 场</em><b class="num ${tone(m.win_rate.value, m.tone)}">${pct(m.win_rate)}</b></span>`).join('')}</div>
  </section>`;
}

function filteredMatches(matches, filters = {}) {
  const visible = matches.filter(m => m.status !== 'failed' || m.players.length);
  const maps = [...new Set(visible.map(m=>m.match?.map_name).filter(Boolean))].sort();
  const map = maps.includes(filters.map) ? filters.map : '';
  const states = {win:'胜利',draw:'平局',loss:'失败'};
  const result = Object.hasOwn(states, filters.result) ? filters.result : '';
  const rows = visible.filter(m=>(!map || m.match?.map_name===map) && (!result || outcome(m)===result));
  return {visible, maps, map, result, rows, states};
}
function matchResults(rows, filtered) {
  if (rows.length) return `<div class="grid matches-grid">${rows.map(m=>matchCard(m)).join('')}</div>`;
  if(!filtered && globalThis.document?.body?.dataset.setup==='needed') return setupIntro();
  return filtered
    ? '<div class="empty"><h2>没有符合筛选条件的比赛</h2><button type="button" class="ghost" data-clear-match-filters>清除筛选</button></div>'
    : '<div class="empty"><h2>等待第一场比赛</h2><p><a class="ghost" href="#/upload">上传 Demo</a></p></div>';
}
function filterCaption({map,result,states,rows},summary) {
  if (!map&&!result) return summary?'筛选':`${rows.length} 场 · 筛选`;
  return [map.replace(/^de_/,'').toUpperCase(),states[result],`${rows.length} 场`].filter(Boolean).join(' · ');
}

function home(matches, summary=null, filters={}) {
  const view=filteredMatches(matches,filters), filtered=view.map||view.result;
  const button=view.visible.length?`<button class="match-filter-trigger" type="button" aria-haspopup="dialog" data-open-filters>
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 7h5m5 0h8M3 17h8m5 0h5"/><circle cx="10.5" cy="7" r="2.5"/><circle cx="13.5" cy="17" r="2.5"/></svg>
    <span>${h(filterCaption(view,summary))}</span></button>`:'';
  return `<div class="pagehead"><h1>比赛记录</h1>${button}</div>
    ${teamSummary(summary)}<section id="match-results" data-filtered="${Boolean(filtered)}" aria-label="比赛列表">${matchResults(view.rows,filtered)}</section>`;
}
let matchFilters={};
function applyMatchFilters(filters) {
  const view=filteredMatches(lastPayload[0],filters);
  matchFilters={map:view.map,result:view.result};
  const results=document.getElementById('match-results');
  results.dataset.filtered=String(Boolean(view.map||view.result));
  results.innerHTML=matchResults(view.rows,view.map||view.result);
  const trigger=document.querySelector('[data-open-filters]');
  trigger.querySelector('span').textContent=filterCaption(view,lastPayload[1]);
  trigger.focus({preventScroll:true});
}

function openMatchFilters() {
  const matches=lastPayload[0];
  const {map,result,maps,states}=filteredMatches(matches,matchFilters);
  const draft={map,result};
  const dialog=document.createElement('dialog');
  dialog.className='match-filter-dialog';
  dialog.setAttribute('aria-labelledby','filter-title');
  dialog.innerHTML=`<header><h2 id="filter-title">筛选比赛</h2>
    <button type="button" class="dismiss" aria-label="关闭" data-dismiss><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18"/></svg></button></header>
    ${maps.length?`<fieldset><legend>地图</legend><div class="filter-maps">${maps.map(key=>
      `<button type="button" class="filter-map" data-facet="map" value="${h(key)}">
        ${knownMaps.has(key)?`<img src="/static/maps/${h(key)}.png" alt="">`:''}
        <span>${h(key.replace(/^de_/,'').toUpperCase())}</span></button>`).join('')}</div></fieldset>`:''}
    <fieldset><legend>赛果</legend><div class="segmented">${Object.entries({'':'全部',...states}).map(([key,label])=>
      `<button type="button" class="seg" data-facet="result" value="${key}">${label}</button>`).join('')}</div></fieldset>
    <footer><button type="button" class="filter-reset" data-reset>重置</button><button type="button" class="filter-apply" data-apply aria-live="polite"></button></footer>`;
  function refresh() {
    const count=filteredMatches(matches,draft).rows.length;
    for (const choice of dialog.querySelectorAll('[data-facet]')) {
      const selected=draft[choice.dataset.facet]===choice.value;
      choice.setAttribute('aria-pressed',String(selected));
      choice.classList.toggle('on',selected);
    }
    const apply=dialog.querySelector('[data-apply]');
    apply.textContent=count?`显示 ${count} 场`:'没有符合条件的比赛';
    apply.disabled=!count;
    dialog.querySelector('[data-reset]').disabled=!draft.map&&!draft.result;
  }
  dialog.addEventListener('click',event=>{
    const button=event.target.closest('button');
    if (!button) return;
    const key=button.dataset.facet;
    if (key) {
      draft[key]=draft[key]===button.value?'':button.value;
      refresh();
    } else if (button.hasAttribute('data-reset')) {
      draft.map=draft.result='';
      refresh();
    } else {
      dialog.close();
      if (button.hasAttribute('data-apply')) applyMatchFilters(draft);
    }
  });
  refresh();
  showPicker(dialog);
}

function showPicker(dialog) {
  dialog.addEventListener('click',event=>{
    if (event.target!==dialog) return;
    const rect=dialog.getBoundingClientRect();
    if (event.clientX<rect.left||event.clientX>rect.right||event.clientY<rect.top||event.clientY>rect.bottom) dialog.close();
  });
  dialog.addEventListener('close',()=>dialog.remove(),{once:true});
  app.append(dialog);
  dialog.showModal();
}
if (typeof document!=='undefined') document.addEventListener('click',event=>{
  if (event.target.closest?.('[data-open-filters]')) openMatchFilters();
  if (event.target.closest?.('[data-clear-match-filters]')) applyMatchFilters({});
});


function matchHonors(m, sid) {
  const mvp = (m.mvp_steamids || []).includes(sid);
  const woe = m.slump?.steamid === sid;
  return mvp || woe ? `<span class="match-honors">${mvp?'<span class="mvp-tag">MVP</span>':''}${woe?woeTag(m):''}</span>` : '';
}

function playerCard(m,p) {
  const stats=p.stats;
  const body = `<div class="player-top"><span class="player-name named-player"><span class="nickname">${h(p.name)}</span>${matchHonors(m,p.steamid)}</span>${p.status==='complete'||p.status==='teammate'||m.status==='parsed_only'?'':badge(p.status)}</div>
    ${stats?scores(stats):''}
    ${p.summary||p.error?`<p class="mini ${p.summary?'player-summary':'player-error'}">${h(p.summary||p.error)}</p>`:''}`;
  if(p.status==='teammate') return `<div class="card player-card">${body}<div class="card-foot"><span>队友 · 不做 AI 分析</span><button class="add-player" data-match="${h(m.id)}" data-steamid="${h(p.steamid)}" data-name="${h(p.name)}">加入名单</button></div></div>`;
  // 可重试的卡片将页面链接与按钮分开，避免在链接中嵌套按钮。
  if(p.status==='failed' && !p.retry_blocked) return `<div class="card player-card">${body}<div class="card-foot"><a class="foot-link" href="#/match/${m.id}/player/${p.steamid}">个人单场报告</a><button type="button" class="retry-player" data-match="${h(m.id)}" data-steamid="${h(p.steamid)}" data-name="${h(p.name)}">再次尝试</button></div></div>`;
  return `<a class="card link player-card" href="#/match/${m.id}/player/${p.steamid}">${body}<div class="card-foot"><span>${m.status==='parsed_only'?'单场数据':'个人单场报告'}</span><span class="arrow" aria-hidden="true">${chevron("right")}</span></div></a>`;
}

// 只在未保存管理口令时询问，取消或按 Esc 不提交请求。
function requestAdminToken() {
  const saved=apiToken();
  if (saved) return saved;
  const dialog=document.createElement('dialog');
  dialog.className='merge-dialog token-dialog';
  dialog.setAttribute('aria-labelledby','token-title');
  dialog.innerHTML=`<form method="dialog">
    <h2 id="token-title">管理口令</h2>
    <input type="password" name="token" aria-label="管理口令" autocomplete="current-password" placeholder="输入管理口令" autofocus required>
    <div class="merge-actions"><button type="button" class="ghost" data-cancel>取消</button>
    <button type="submit" class="ghost" value="confirm">确认</button></div></form>`;
  dialog.querySelector('[data-cancel]').onclick=()=>dialog.close();
  app.append(dialog);
  dialog.showModal();
  return new Promise(resolve=>dialog.addEventListener('close',()=>{
    const token=dialog.returnValue==='confirm'?dialog.querySelector('input').value.trim():'';
    dialog.remove();
    resolve(token);
  },{once:true}));
}

function rosterPrompt(button) {
  const foot = button.parentElement;
  const original = foot.innerHTML;
  const {match, steamid, name} = button.dataset;
  foot.innerHTML = `<span class="add-note">将 ${h(name)} 加入名单${site.analysis==='no'?'？从下一场开始生效。':'并生成本场报告？分析会消耗额度或产生 API 费用。'}</span>
    <span class="add-actions"><button class="add-yes">确认</button><button class="add-no">取消</button></span>`;
  const restore = () => { foot.innerHTML = original; foot.querySelector('.add-player').focus({preventScroll:true}); };
  foot.querySelector('.add-no').addEventListener('click', restore);
  foot.querySelector('.add-yes').addEventListener('click', async () => {
    foot.innerHTML = '<span class="add-note">正在提交…</span>';
    const token = await requestAdminToken();
    if (!token) { restore(); return; }
    try {
      const response = await fetch('/api/roster/players', {
        method: 'POST', headers: {'Content-Type': 'application/json', 'X-Coach-Token': token},
        body: JSON.stringify({match_id: match, steamid: steamid})});
      if (response.status === 401) { rememberToken(''); throw new Error('管理口令不正确'); }
      if (!response.ok) throw new Error('添加失败（' + response.status + '）');
      rememberToken(token);
      const data = await response.json();
      foot.innerHTML = `<span class="add-note">${h(data.added ? '已加入常驻名单，' : '已在名单中，')}${h(data.message || '正在生成报告')}</span>`;
      setTimeout(load, 1500);
    } catch (error) {
      foot.innerHTML = `<span class="add-note error" role="alert">${h(error.message)}</span><span class="add-actions"><button class="add-no">关闭</button></span>`;
      foot.querySelector('.add-no').addEventListener('click', restore);
    }
  });
}
document.addEventListener('click', event => {
  const button = event.target.closest ? event.target.closest('.add-player') : null;
  if (button) { event.preventDefault(); rosterPrompt(button); }
});

// 再次尝试：报告失败后重新排队（口令与上传、加名单共用，只保存在本机）。
function retryPrompt(button) {
  const {match, steamid, name} = button.dataset;
  const ask = steamid ? `重新生成 ${h(name)} 的报告？本次分析会消耗额度或产生 API 费用。`
    : '重新解析这个 Demo？本次不调用 AI，不产生费用。';
  const wrap = document.createElement('span');
  wrap.className = 'retry-confirm';
  wrap.innerHTML = `<span class="add-note">${ask}</span><span class="add-actions"><button class="add-yes" type="button">确认</button><button class="add-no" type="button">取消</button></span>`;
  button.replaceWith(wrap);
  const restore = () => { wrap.replaceWith(button); button.focus({preventScroll:true}); };
  wrap.querySelector('.add-no').addEventListener('click', restore);
  wrap.querySelector('.add-yes').addEventListener('click', async () => {
    const yes = wrap.querySelector('.add-yes');
    yes.disabled = true; yes.textContent = '提交中…';
    const token = await requestAdminToken();
    if (!token) { restore(); return; }
    wrap.querySelector('.add-no').disabled=true;
    try {
      const path = steamid ? `/api/matches/${match}/players/${steamid}/retry` : `/api/matches/${match}/retry`;
      const response = await fetch(path, {method: 'POST', headers: {'X-Coach-Token': token}});
      if (response.status === 401) { rememberToken(''); throw new Error('管理口令不正确'); }
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || ('请求失败（' + response.status + '）'));
      rememberToken(token);
      // 只在服务器接受后清掉该条失败提示。其他队员的失败和整场状态仍由各自的记录决定。
      const card=wrap.closest('.player-card');
      const retryNote=wrap.closest('.retry-note');
      if (card) {
        card.querySelector('.badge.failed')?.remove();
        card.querySelector('.player-error')?.remove();
      } else if (retryNote) {
        if (retryNote.previousElementSibling?.matches('.note.error')) retryNote.previousElementSibling.remove();
        const hero=steamid?'.review-hero':'.match-overview';
        retryNote.parentElement.querySelector(hero+' .badge.failed')?.remove();
      }
      if (wrap.isConnected) lastSignature='';
      wrap.innerHTML=`<span class="add-note queued" role="status">${h(data.message || '已重新排队')}</span>`;
      setTimeout(load, 1200);
    } catch (error) {
      wrap.innerHTML = `<span class="add-note error" role="alert">${h(error.message)}</span><span class="add-actions"><button class="add-no" type="button">关闭</button></span>`;
      wrap.querySelector('.add-no').addEventListener('click', restore);
    }
  });
}
document.addEventListener('click', event => {
  const button = event.target.closest ? event.target.closest('.retry-player,.retry-match') : null;
  if (button) { event.preventDefault(); retryPrompt(button); }
});

document.addEventListener('click', event => {
  const button = event.target.closest ? event.target.closest('.segmented .seg[data-sort]') : null;
  if (!button || !lastPayload) return;
  playerSort = button.dataset.sort;
  rerenderPlayerList(lastPayload);
});

/* ---------- Demo 上传：浏览器 → 云中转 → 本机同步 → 自动解析 + 自动分析 ---------- */
const UPLOAD_STAGE = {
  queued:{text:'排队中', tone:'busy'},
  uploading:{text:'上传中', tone:'busy'},
  merging:{text:'正在校验文件', tone:'busy'},
  held:{text:'疑似重复，等待确认', tone:'warn'},
  duplicate:{text:'重复文件，已跳过', tone:'warn'},
  canceled:{text:'已取消', tone:'warn'},
  staged:{text:'上传完成，等待同步', tone:'busy'},
  pending:{text:'上传完成，等待同步', tone:'busy'},
  downloading:{text:'同步中', tone:'busy'},
  verifying:{text:'校验中', tone:'busy'},
  stored:{text:'等待解析', tone:'busy'},
  parsing:{text:'解析中', tone:'busy'},
  analyzing:{text:'生成 AI 报告', tone:'busy'},
  awaiting_configuration:{text:'等待分析配置', tone:'warn'},
  awaiting_platform:{text:'等待平台授权', tone:'warn'},
  parsed_only:{text:'已解析', tone:'ok'},
  complete:{text:'已完成', tone:'ok'},
  partial_failure:{text:'部分报告失败', tone:'warn'},
  blocked:{text:'数据待核对', tone:'warn'},
  failed:{text:'失败', tone:'err'},
};
let uploadQueue = [], uploadRecent = [], uploadConfig = null;
let uploadTimer = null, uploadCounter = 0, uploadPolling = false, uploadHealth = null;
// New credentials only live for the current tab. Existing saved logins can be cleared here too.
const apiToken = () => globalThis.sessionStorage?.getItem('coachToken') || localStorage.getItem('coachToken') || '';
function rememberToken(token) {
  localStorage.removeItem('coachToken');
  if(token) sessionStorage.setItem('coachToken',token);
  else sessionStorage.removeItem('coachToken');
}
function fileSize(bytes) {
  if (bytes==null) return '—';
  if (bytes<1024) return `${bytes} B`;
  return bytes<1048576?`${(bytes/1024).toFixed(1)} KB`:`${(bytes/1048576).toFixed(1)} MB`;
}

function uploadFailed(row) {
  return row.import_status === 'failed' || row.state === 'failed' || row.job?.status === 'failed';
}

// 旧云中转收据可能没有 source，重复回执也可能记为 transfer。
function uploadIdentity(id, source) {
  return `${source === 'local' ? 'local' : 'cloud'}:${id}`;
}

// /api/uploads 按更新时间倒序返回。较新的同名尝试取代旧失败，已成功的比赛仍可单独查看。
function currentUploadRows(rows) {
  const seen = new Set();
  return rows.filter(row => {
    const superseded = row.filename && seen.has(row.filename) && uploadFailed(row);
    if (row.filename) seen.add(row.filename);
    return !superseded;
  });
}

function visibleUploadQueue(queue) {
  return queue.filter(item => item.stage !== 'failed' || !(item.superseded || queue.some(newer =>
    newer.name === item.name && newer.key > item.key && newer.stage !== 'held')));
}

async function api(path, {method='GET', body=null, blob=null, token=apiToken(), timeoutMs=30000, onProgress=null}={}) {
  const headers = {...(token ? {'X-Coach-Token': token} : {}), ...(body ? {'Content-Type':'application/json'} : {})};
  if (blob) return uploadBlob(path, {method, headers, blob, timeoutMs, onProgress});
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(path, {method, headers, body: blob || (body ? JSON.stringify(body) : null), signal:controller.signal});
    if (response.status === 401) throw uploadRequestError('管理口令不正确', 401);
    if (!response.ok) {
      let detail = '';
      try { detail = (await response.json()).detail || ''; } catch (error) { detail = ''; }
      throw uploadRequestError(detail || ('请求失败（' + response.status + '）'), response.status);
    }
    return await response.json();
  } catch (error) {
    if (error.name === 'AbortError') throw uploadRequestError('连接超时，已收到的分片会保留', 408);
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

function uploadRequestError(message, status) {
  const error = new Error(message);
  error.status = status;
  error.retryable = status === 408 || status >= 500 && status !== 507;
  return error;
}

function uploadBlob(path, {method, headers, blob, timeoutMs, onProgress}) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open(method, path);
    xhr.timeout = timeoutMs;
    for (const [key, value] of Object.entries(headers)) xhr.setRequestHeader(key, value);
    if (onProgress) xhr.upload.onprogress = event => onProgress(Math.min(event.loaded, blob.size));
    xhr.onerror = () => reject(new TypeError('网络连接中断'));
    xhr.ontimeout = () => reject(uploadRequestError('连接超时，已收到的分片会保留', 408));
    xhr.onabort = () => reject(uploadRequestError('传输中断，已收到的分片会保留', 408));
    xhr.onload = () => {
      if (xhr.status === 401) { reject(uploadRequestError('管理口令不正确', 401)); return; }
      let data;
      try { data = JSON.parse(xhr.responseText); } catch (error) {
        reject(uploadRequestError('服务返回无效，请稍后重试', xhr.status >= 500 ? xhr.status : 502)); return;
      }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data);
      else reject(uploadRequestError(xhr.status === 401 ? '管理口令不正确' : data.detail || `请求失败（${xhr.status}）`, xhr.status));
    };
    xhr.send(blob);
  });
}

async function retryUpload(operation, onRetry) {
  for (let attempt = 0; ; attempt++) {
    try { return await operation(attempt); }
    catch (error) {
      if (attempt >= 2 || !(error.retryable || error instanceof TypeError)) throw error;
      onRetry(attempt + 1);
      await new Promise(resolve => setTimeout(resolve, 1000 * 2 ** attempt));
    }
  }
}

function transferText(bytes, size, speed) {
  const progress = `${Math.min(100,Math.round(100 * bytes / (size || 1)))}% · ${fileSize(bytes)} / ${fileSize(size)}`;
  if (!(speed > 0) || bytes >= size) return progress;
  const seconds = Math.ceil((size - bytes) / speed);
  return `${progress} · ${fileSize(speed)}/秒 · 约 ${seconds < 60 ? seconds + ' 秒' : Math.ceil(seconds/60) + ' 分钟'}`;
}

function uploadPage() {
  if(site.setup==='needed') return backLink('#/matches')+setupIntro();
  return `<div class="page-navigation">${backLink('#/matches')}${settingsLink()}</div>
    <div class="pagehead upload-pagehead">
      <div>
        <h1>上传 Demo</h1>
      </div>
      <span class="upload-channel" id="upload-channel">正在检查上传通道</span>
    </div>
    <section class="card upload-setup">
      <div class="upload-settings">
        <div class="upload-token">
          <label for="upload-token">管理口令</label>
          <div class="upload-token-control">
            <input id="upload-token" type="password" autocomplete="current-password" maxlength="128" placeholder="输入管理口令">
            <span id="upload-token-state" class="upload-token-state" role="status"></span>
          </div>
        </div>
        <div class="upload-policy">
          ${lineIcon('M12 11v6m0-10v.1M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0')}
          <span>${site.analysis==='no'?'<strong>自动解析比赛</strong><small>仅在本地统计，不生成 AI 报告。</small>':'<strong>自动解析并生成单场报告</strong><small>分析会消耗额度或产生 API 费用。</small>'}</span>
        </div>
      </div>
      <button type="button" class="dropzone" id="upload-drop">
        <span class="upload-drop-icon" aria-hidden="true">
          <svg viewBox="0 0 24 24"><path d="M12 16V4m0 0L7.5 8.5M12 4l4.5 4.5M5 14.5v3A2.5 2.5 0 0 0 7.5 20h9a2.5 2.5 0 0 0 2.5-2.5v-3"/></svg>
        </span>
        <strong>拖入或选择文件</strong>
        <span>支持 .dem 和 .zip，可多选</span>
      </button>
      <input type="file" id="upload-input" accept=".zip,.dem" multiple hidden>
    </section>
    <section id="upload-queue" class="upload-queue"></section>`;
}

function mountUploadPage() {
  const input = document.getElementById('upload-token');
  input.value = apiToken();
  input.addEventListener('change', () => {
    rememberToken(input.value.trim());
    uploadConfig = null;
    uploadRecent = [];
    uploadHealth = null;
    renderUploadQueue();
    refreshUploadConfig();
  });
  const drop = document.getElementById('upload-drop');
  const picker = document.getElementById('upload-input');
  drop.addEventListener('click', () => picker.click());
  picker.addEventListener('change', () => { enqueueUploads([...picker.files]); picker.value=''; });
  drop.addEventListener('dragover', event => { event.preventDefault(); drop.classList.add('over'); });
  drop.addEventListener('dragleave', () => drop.classList.remove('over'));
  drop.addEventListener('drop', event => { event.preventDefault(); drop.classList.remove('over'); enqueueUploads([...event.dataTransfer.files]); });
  document.getElementById('upload-queue').addEventListener('click', event => {
    const retry = event.target.closest('[data-retry]');
    if (retry) {
      const item = uploadQueue.find(entry => String(entry.key) === retry.dataset.retry);
      if (item) { item.stage='queued'; item.error=null; renderUploadQueue(); pumpUploads(); }
      return;
    }
    const start = event.target.closest('[data-start]');
    if (start) {
      const item = uploadQueue.find(entry => String(entry.key) === start.dataset.start);
      if (item) { item.twin=null; item.stage='queued'; renderUploadQueue(); pumpUploads(); }
      return;
    }
    const remove = event.target.closest('[data-remove]');
    if (remove) {
      uploadQueue = uploadQueue.filter(entry => String(entry.key) !== remove.dataset.remove);
      renderUploadQueue();
    }
  });
  renderUploadQueue();
  refreshUploadConfig();
  if (!uploadTimer) uploadTimer = setInterval(pollUploads, 4000);
  pollUploads();
}

async function refreshUploadConfig() {
  const note = document.getElementById('upload-token-state');
  const channel = document.getElementById('upload-channel');
  const token=apiToken();
  const setUploadState = (text, state, tone='') => {
    if (note) { note.textContent = text; note.dataset.tone = tone; }
    if (channel) { channel.textContent = state; channel.dataset.tone = tone; }
  };
  if (!token) { setUploadState('', '等待管理口令', 'warn'); return; }
  setUploadState('', '正在校验口令');
  try {
    const config=await api('/api/upload/config',{token});
    if (token!==apiToken()) return;
    uploadConfig=config;
    if (config.local||config.enabled) setUploadState('',config.local?'局域网直传':'云中转','ok');
    else setUploadState('请联系管理员','上传暂不可用','warn');
  } catch (error) {
    if (token!==apiToken()) return;
    uploadConfig = null;
    setUploadState(error.message, '上传暂不可用', 'err');
  }
}

// 局域网直传本机、公网走云中转：两条链路的协议相同，只有路径和基地址不同。
function uploadEndpoints() {
  const cloud = (uploadConfig.endpoint || '').replace(/\/+$/, '');
  if (uploadConfig.local) return {
    kind: 'local',
    init: body => api('/api/upload/init', {method:'POST', body}),
    chunk: (id, index, blob, onProgress) => api(`/api/upload/${id}/chunk/${index}`, {method:'PUT', blob, onProgress, timeoutMs:90000}),
    complete: id => api(`/api/upload/${id}/complete`, {method:'POST', body:{}, timeoutMs:120000}),
  };
  return {
    kind: 'cloud',
    init: body => api(`${cloud}/api/inbox/init`, {method:'POST', body}),
    chunk: (id, index, blob, onProgress) => api(`${cloud}/api/inbox/${id}/chunk/${index}`, {method:'PUT', blob, onProgress, timeoutMs:90000}),
    complete: id => api(`${cloud}/api/inbox/${id}/complete`, {method:'POST', body:{}, timeoutMs:120000}),
  };
}

function enqueueUploads(files) {
  const note = document.getElementById('upload-token-state');
  if (!apiToken()) { if (note) { note.textContent = '请先填写管理口令再上传'; note.dataset.tone = 'warn'; } return; }
  const known = (uploadConfig && uploadConfig.demos) || [];
  for (const file of files) {
    const error = !/\.(zip|dem)$/i.test(file.name) ? '请选择 .dem 或 .zip 文件'
      : uploadConfig && file.size > uploadConfig.max_file_bytes ? `文件超过 ${fileSize(uploadConfig.max_file_bytes)} 上限` : '';
    if (error) {
      uploadQueue.push({key:++uploadCounter, name:file.name, size:file.size, stage:'failed', fileInvalid:true, error});
      continue;
    }
    // 先按文件名 + 字节数判断：命中的基本都是同一场 Demo 的重复下载，先让用户确认再占用带宽。
    const twin = known.find(row => row.filename === file.name && row.size === file.size) || null;
    uploadQueue.push({key:++uploadCounter, file, name:file.name, size:file.size, mode:'analyze',
                      stage: twin ? 'held' : 'queued', twin, sent:0, error:null, id:null,
                      done:new Set(), total:0, remote:null, job:null, running:false});
  }
  renderUploadQueue();
  pumpUploads();
}

function pumpUploads() {
  const limit = (uploadConfig && uploadConfig.file_concurrency) || 3;
  const running = uploadQueue.filter(item => item.running).length;
  for (const item of uploadQueue.filter(entry => entry.stage==='queued' && !entry.running).slice(0, Math.max(0, limit - running))) {
    uploadOne(item);
  }
}

async function hasZipEndRecord(file) {
  // ZIP 的结束记录至少 22 字节，注释最长 65535 字节。完整性仍由本机解压时校验。
  const endRecordSize = 22;
  const tail = new DataView(await file.slice(Math.max(0, file.size - endRecordSize - 65535)).arrayBuffer());
  for (let offset = tail.byteLength - endRecordSize; offset >= 0; offset--) {
    if (tail.getUint32(offset, true) === 0x06054b50 &&
        tail.getUint16(offset + 20, true) <= tail.byteLength - offset - endRecordSize) return true;
  }
  return false;
}

async function uploadOne(item) {
  item.running = true;
  item.stage = 'uploading';
  item.error = null;
  item.id = null;
  item.remote = null;
  item.job = null;
  item.superseded = false;
  renderUploadQueue();
  try {
    if (/\.zip$/i.test(item.name) && !(await hasZipEndRecord(item.file))) {
      item.stage = 'failed';
      item.fileInvalid = true;
      item.error = 'ZIP 压缩包不完整或已损坏，请重新下载或导出，也可以直接上传原始 .dem。';
      return;
    }
    if (!uploadConfig) await refreshUploadConfig();
    // 局域网直传不依赖云中转：两者有一个可用就能传。
    if (uploadConfig?.roster_ready===false) throw new Error('请先到战队设置填写 SteamID64');
    if (!uploadConfig || !(uploadConfig.enabled || uploadConfig.local)) throw new Error('管理口令不正确，或上传通道未配置');
    const endpoints = uploadEndpoints();
    item.via = endpoints.kind;
    const chunk = uploadConfig.chunk_bytes;
    const body = {filename:item.name, size:item.size, mode:item.mode,
                  client_key:`${item.name}:${item.size}:${item.file.lastModified}`};
    const recovering = count => { item.retryNote = `连接中断，正在自动续传（${count}/2）`; renderUploadQueue(); };
    const init = await retryUpload(() => endpoints.init(body), recovering);
    item.id = init.id;
    item.total = Math.max(1, Math.ceil(item.size / chunk));
    item.done = new Set((init.received || []).filter(index => Number.isInteger(index) && index >= 0 && index < item.total));
    const sentBytes = () => [...item.done].reduce((sum, index) => sum + Math.min(chunk, item.size - index * chunk), 0);
    item.sent = sentBytes();
    if (['ready', 'stored', 'duplicate'].includes(init.status)) {
      item.sent = item.size;
    } else {
      for (let index = 0; index < item.total; index++) {
        if (item.done.has(index)) continue;
        const blob = item.file.slice(index * chunk, Math.min((index + 1) * chunk, item.size));
        await retryUpload(async attempt => {
          if (attempt) {
            const resumed = await endpoints.init(body);
            if ((resumed.received || []).includes(index) || ['ready','stored','duplicate'].includes(resumed.status)) return;
          }
          const base = sentBytes(), started = performance.now();
          let rendered = 0;
          await endpoints.chunk(item.id, index, blob, loaded => {
            item.sent = base + loaded;
            item.speed = loaded / Math.max(0.001, (performance.now() - started) / 1000);
            if (performance.now() - rendered > 250) { rendered = performance.now(); renderUploadQueue(); }
          });
        }, recovering);
        item.retryNote = null;
        item.done.add(index);
        item.sent = sentBytes();
        renderUploadQueue();
      }
      item.stage = 'merging';
      item.retryNote = null;
      renderUploadQueue();
      const completed = await retryUpload(() => endpoints.complete(item.id), recovering);
      if (completed.status === 'duplicate' || completed.state === 'duplicate') item.stage = 'duplicate';
      else if (completed.state === 'stored') item.stage = 'stored';
      item.sent = item.size;
    }
    if (!['duplicate', 'stored'].includes(item.stage)) item.stage = init.status === 'stored' ? 'stored' : init.status === 'duplicate' ? 'duplicate' : 'staged';
  } catch (error) {
    item.stage = 'failed';
    item.error = error.message === 'Failed to fetch' ? '无法连接云中转，请稍后重试' : error.message;
  } finally {
    item.running = false;
    item.retryNote = null;
    renderUploadQueue();
    pumpUploads();
    pollUploads();
  }
}

async function pollUploads() {
  const token=apiToken();
  if (uploadPolling || !location.hash.startsWith('#/upload') || !token || document.hidden) return;
  uploadPolling = true;
  try {
    if (!uploadConfig) await refreshUploadConfig();
    let data;
    try {
      data = await api('/api/uploads',{token});
    } catch (error) {
      return;                                    // 轮询失败保持安静，下一轮再试
    }
    if (token!==apiToken()) return;
    uploadHealth = data;
    const rows = data.uploads || [];
    const known = new Map(rows.map(row => [uploadIdentity(row.id, row.source), row]));
    uploadRecent = currentUploadRows(rows);
    const currentIds = new Set(uploadRecent.map(row => uploadIdentity(row.id, row.source)));
    for (const item of uploadQueue) {
      const identity = item.id ? uploadIdentity(item.id, item.via) : null;
      const remote = identity ? known.get(identity) : null;
      item.remote = remote || item.remote;
      if (!remote) continue;
      item.superseded = !currentIds.has(identity);
      // 同一个文件重传时本机可能还留着上一轮的记录，上传中的进度以浏览器为准。
      if (item.running || item.stage === 'queued') continue;
      item.job = remote.job || null;
      item.error = remote.error || remote.job?.error || null;
      if (remote.error && !['pending', 'downloading'].includes(remote.state)) { item.stage = 'failed'; }
      else if (remote.state === 'duplicate') { item.stage = 'duplicate'; item.error = null; item.twin = remote.duplicate_of ? {filename: remote.duplicate_of} : item.twin; }
      else if (remote.job) item.stage = remote.job.status;
      else if (remote.state === 'stored') item.stage = 'stored';
      else item.stage = remote.state || item.stage;
    }
    renderUploadQueue();
  } finally { uploadPolling = false; }
}

function bar(percent, tone='') {
  // 页面 CSP 禁止内联 style（含 SVG style），所以进度条用 SVG 矩形宽度属性表达。
  const width = Math.max(0, Math.min(100, percent)).toFixed(1);
  const label = tone === 'alt' ? '同步' : '上传';
  return `<div class="track-row ${tone}"><span class="track-label">${label}</span><svg class="track ${tone}" viewBox="0 0 100 6" preserveAspectRatio="none" aria-hidden="true"><rect class="bg" x="0" y="0" width="100" height="6"></rect><rect class="fill" x="0" y="0" width="${width}" height="6"></rect></svg></div>`;
}

const uploadFileIcon=`<span class="upload-file-icon" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M6 3.5h7l5 5V20a.5.5 0 0 1-.5.5h-11A.5.5 0 0 1 6 20V3.5Z"/><path d="M13 3.5V9h5M8.5 13h7M8.5 16.5h5"/></svg></span>`;

function uploadDetail(text) {
  return String(text||'').split(' · ').map(part=>`<span>${h(part)}</span>`).join('');
}

function uploadCard(item) {
  const stage = UPLOAD_STAGE[item.stage] || {text:'处理中', tone:'busy'};
  const remote = item.remote || {};
  const sent = Math.round(100 * (item.sent || 0) / (item.size || 1));
  const synced = Math.round(100 * Math.min(remote.bytes || 0, item.size || 1) / (item.size || 1));
  const detail = item.stage === 'uploading' ? transferText(item.sent || 0, item.size, item.speed)
    : item.stage === 'duplicate' ? ''
    : item.stage === 'held' ? '已有同名且大小相同的文件'
    : item.stage === 'downloading' ? transferText(remote.bytes || 0, item.size, remote.speed_bps)
    : item.job && item.job.total && item.job.analysis_mode !== 'parse_only' ? `${item.job.done}/${item.job.total} 人完成` : '';
  const local = item.via === 'local' || remote.source === 'local';
  const showSync = remote.bytes != null && !local;      // 直传已经是本机文件，没有第二段
  return `<article class="upload-card ${stage.tone}">
    <div class="upload-card-top">
      ${uploadFileIcon}
      <span class="upload-file-meta"><span class="uname">${h(item.name)}</span><span class="usize">${fileSize(item.size)}</span></span>
      <span class="upload-status ${stage.tone}">${h(stage.text)}</span>
    </div>
    ${item.stage==='uploading'?bar(sent):''}${showSync && ['staged','pending','downloading','verifying'].includes(item.stage) ? bar(synced, 'alt') : ''}
    <div class="upload-foot"><span class="ustate">${uploadDetail([detail,item.retryNote].filter(Boolean).join(' · '))}${item.error?`<b class="upload-error">${h(item.error)}</b>`:''}</span>
      <span class="upload-actions">${item.job ? `<a class="ghost" href="#/match/${h(item.job.id)}">查看比赛</a>` : ''}${item.stage === 'failed' && !item.fileInvalid ? `<button type="button" class="ghost" data-retry="${item.key}">重试</button>` : ''}${item.stage === 'held' ? `<button type="button" class="ghost" data-start="${item.key}">仍然上传</button>` : ''}${item.stage === 'held' || item.fileInvalid ? `<button type="button" class="ghost" data-remove="${item.key}">移除</button>` : ''}</span></div>
  </article>`;
}

function recentCard(row) {
  const key = row.import_status === 'failed' ? 'failed' : row.state === 'duplicate' ? 'duplicate' : (row.job ? row.job.status : row.state);
  const stage = UPLOAD_STAGE[key] || {text:'处理中', tone:'busy'};
  const syncing = ['pending', 'downloading', 'verifying'].includes(row.state);
  const synced = Math.round(100 * Math.min(row.bytes || 0, row.size || 1) / (row.size || 1));
  const detail = row.state === 'duplicate' ? '' : (row.error || row.job?.error || (syncing ? transferText(row.bytes || 0, row.size, row.speed_bps) : ''));
  return `<article class="upload-card ${stage.tone} slim">
    <div class="upload-card-top">
      ${uploadFileIcon}
      <span class="upload-file-meta"><span class="uname">${h(row.filename)}</span><span class="usize">${fileSize(row.size)}</span></span>
      <span class="upload-status ${stage.tone}">${h(stage.text)}</span>
    </div>
    ${syncing && row.source !== 'local' ? bar(synced, 'alt') : ''}
    <div class="upload-foot"><span class="ustate">${uploadDetail(detail)}</span>
      <span class="upload-actions">${row.job ? `<a class="ghost" href="#/match/${h(row.job.id)}">查看比赛</a>` : ''}</span></div>
  </article>`;
}

function renderUploadQueue() {
  const host = document.getElementById('upload-queue');
  if (!host) return;
  const visibleQueue = visibleUploadQueue(uploadQueue);
  const recentRows = uploadRecent.filter(row => !visibleQueue.some(item =>
    (item.id && uploadIdentity(item.id, item.via) === uploadIdentity(row.id, row.source)) ||
    (uploadFailed(row) && item.name === row.filename && item.stage !== 'held'))).slice(0, 8);
  const queue = visibleQueue.length
    ? `<div class="section-label upload-section-label"><h2>上传队列</h2><small>${visibleQueue.length} 个文件</small></div><div class="upload-list">${visibleQueue.map(uploadCard).join('')}</div>` : '';
  const recent = recentRows.length
    ? `<div class="section-label upload-section-label"><h2>最近上传</h2></div><div class="upload-list">${recentRows.map(recentCard).join('')}</div>` : '';
  const waiting = visibleQueue.some(item => ['staged','pending','downloading'].includes(item.stage)) ||
    recentRows.some(row => ['pending','downloading'].includes(row.state));
  const lastSeen = uploadHealth?.puller?.at ? new Date(uploadHealth.puller.at).toLocaleTimeString('zh-CN') : '';
  const health = waiting && uploadHealth ? `<div class="note">${h(uploadHealth.puller_online && !uploadHealth.puller?.error
    ? `同步服务在线${lastSeen ? ' · 最近更新 ' + lastSeen : ''} · 等待同步 ${fileSize(uploadHealth.pending_bytes || 0)}${uploadHealth.estimated_wait_seconds > 0 ? ' · 约' + Math.ceil(uploadHealth.estimated_wait_seconds / 60) + '分钟' : ''}`
    : '等待同步服务恢复')}</div>` : '';
  host.innerHTML = health + queue + recent;
}

function matchPage(m) {
  // 解析阶段就失败的整场比赛没有选手卡片，给它一个重新解析的入口。
  const parseFailed = m.status==='failed' && !(m.players||[]).length;
  return `${backLink('#/matches')}<div class="hero match-overview"><div class="hero-meta"><div class="map-heading">${mapIcon(m)}<h1>${h(mapName(m))}</h1></div>${badge(m.status)}</div>${score(m)}
    <div class="sub">${[m.match?.round_count?`${m.match.round_count} 回合`:null, matchDate(m), m.status==='complete'||m.status==='parsed_only'||!participants(m)?null:`${done(m)}/${participants(m)} 人完成`].filter(Boolean).map(h).join(' · ')}</div></div>
    ${m.error?`<div class="note error">${h(m.error)}</div>`:''}
    ${parseFailed?'<div class="note retry-note"><button type="button" class="ghost retry-match" data-match="'+h(m.id)+'">再次尝试</button></div>':''}
    ${m.players.length?`<div class="section-label"><h2>本场队友</h2><small>${m.players.length} 人</small></div><div class="grid">${m.players.map(p=>playerCard(m,p)).join('')}</div>`:''}`;
}

// 证据读法：unit 决定显示格式（比例乘 100、次数保持整数、秒数带单位），
// 事件按 kind 写一句人话，避免把内部字段名摊给玩家看。
const throwsTotal = throws => throws && typeof throws === 'object'
  ? Object.values(throws).reduce((sum,v)=>sum+(v||0),0) : 0;
const EVIDENCE_GROUP = {
  clutches_by_size: d => ['1v1','1v2','1v3','1v4','1v5'].filter(key=>d?.[key]?.denominator>0
    && Number.isInteger(d[key].numerator)).map(key=>`${key} ${d[key].denominator} 次，赢下 ${d[key].numerator} 次`).join(' · ') || '本场无可统计的残局',
  round_patterns: d => Object.values(d||{}).filter(v=>v.value!=null && v.numerator!=null).map(v =>
    `${v.label} ${v.numerator} 回合${v.numerator&&Array.isArray(v.won_rounds)?`，赢下 ${v.won_rounds.length} 回合`:''}${v.rounds?.length?`（第 ${v.rounds.join('、')} 回合）`:''}`).join(' · '),
  utility: d => `投掷 ${d.throws==null || (d.throws_status && d.throws_status!=='available')?'—':throwsTotal(d.throws)} 颗 · 致盲敌人 ${number(d.enemy_blind_events,1)} 人次（${number(d.enemy_blind_seconds_sum,1)} 秒） · 对敌道具伤害 ${number(d.enemy_damage,1)} 点 · 闪到自己或队友 ${number(d.friendly_or_self_blind_events,1)} 次`,
  personal_process: d => `截至阵亡未造成敌伤 ${number(d.death_facts?.numerator,0)} 次 · 首杀事件 ${number(d.event_counts?.opening_kill,0)} 次`,
  utility_flash: d => `投掷闪光 ${number(d.throws==null || (d.throws_status && d.throws_status!=='available')?null:(d.throws.flashbang??0),0)} 颗 · 致盲敌人 ${number(d.enemy_blind_events,1)} 人次（${number(d.enemy_blind_seconds_sum,1)} 秒累加）${d.enemy_blind_person_seconds?` · 去重致盲 ${number(d.enemy_blind_person_seconds.value,1)} 人秒`:""} · 闪光助攻 ${number(d.flash_assists,0)} 次 · 闪到自己或队友 ${number(d.friendly_or_self_blind_events,1)} 次`,
  utility_damage: d => `对敌道具伤害 ${number(d.enemy_damage,1)} 点（${d.total_damage_scope==='live'?'同期总敌伤':'整场总伤害'} ${number(d.total_damage,0)} 点）`,
  sniper: d => d.status==='no_sniper_use' ? '本场无狙击记录'
    : d.status==='missing_weapon_fire_events' ? `狙击击杀 ${number(d.kills,0)} 个${d.known_enemy_damage==null?'':` · 敌伤 ${number(d.known_enemy_damage,0)} 点`}`
    : d.kills==null ? '—'
    : `击杀 ${d.kills} 个 · 击杀占比 ${pct(d.kill_share)} · 开火命中率 ${pct(d.accuracy)} · 首杀 ${number(d.opening_kills?.value??d.opening_kills,0)} 个`,
  economy: d => {
    const rows=(d||[]).filter(r=>r.equipment_value!=null);
    if (!rows.length) return '本场没有可用的装备记录';
    const values=rows.map(r=>r.equipment_value).sort((a,b)=>a-b);
    const median=values.length%2?values[(values.length-1)/2]:Math.round((values[values.length/2-1]+values[values.length/2])/2);
    return `共 ${d.length} 回合 · 装备 $${number(values[0],0)}–$${number(values[values.length-1],0)} · 中位 $${number(median,0)}`;
  },
};
const EVIDENCE_EVENT = {
  personal_process: d => d.kind==='death'
    ? `${({unknown:'阵亡前过程未知',dealt_damage:'截至阵亡已造成敌伤',fired_no_damage:'本回合开火但截至阵亡未造成敌伤',no_fire_no_damage:'本回合未开火且截至阵亡未造成敌伤'})[d.firing_damage_state]||'阵亡前过程未知'} · 开火 ${number(d.firearm_shots_before_death,0)} 次 · 敌伤 ${number(d.enemy_damage_before_death,0)} 点${d.same_tick_firearm_shots>0?` · 同一时刻另有开火 ${number(d.same_tick_firearm_shots,0)} 次`:''}${d.same_tick_enemy_damage>0?` · 同一时刻另有敌伤 ${number(d.same_tick_enemy_damage,0)} 点`:''}${d.living_before_tick?` · 阵亡前双方人数 ${number(d.living_before_tick.teammates_including_self,0)} 对 ${number(d.living_before_tick.opponents,0)}`:''} · 此前下包${d.bomb_planted_before_tick==null?'未知':d.bomb_planted_before_tick?'是':'否'}`
    : `取得首杀 · 五秒内被敌人击杀${d.died_within_5_seconds==null?'未知':d.died_within_5_seconds?'是':'否'} · 本回合${d.round_won==null?'胜负未知':d.round_won?'获胜':'失利'}`,

  trade_kill: d => `补枪击杀，间隔 ${number(d.delay_seconds,2)} 秒`,
  traded_death: d => `死亡后 ${number(d.delay_seconds,2)} 秒被队友补上`,
  clutch: d => `1v${d.opponents_on_entry??'—'}，${d.won?'赢下':'没赢下'}`,
  moving_first_shot: d => `${d.airborne?'空中':''}移动中首发 ${number(d.horizontal_speed,0)} 单位/秒 · 命中 ${(d.enemy_victims||[]).length} 人 · 伤害 ${number(d.enemy_damage,0)}`,
  unmatched_hurt: () => '枪械伤害',
  front_attempt: d => `${d.matched?'发生符合正面条件的接战':'未记录到符合正面条件的接战'}${d.contact_count?` · 交战 ${d.contact_count} 次`:''}`,
  opening_attempt: d => d.matched?'符合正面首杀对枪的尝试条件':'未记录到符合条件的首杀对枪',
  opening_success: d => d.matched==null?'首杀对枪结果未知':d.matched?'正面接战取得首杀':'正面接战成为首死',
  trade_attempt: d => d.matched
    ? '队友阵亡后与击杀者发生枪械伤害交换'+(d.delay_seconds!=null?`，间隔 ${number(d.delay_seconds,2)} 秒`:'')
    : '队友阵亡时我在附近，未记录到与击杀者的枪械伤害交换',
  lurk_time: d => `开局后 ${number(d.elapsed,0)} 秒时远离队友 · 离最近队友 ${number(d.nearest_teammate,0)} 单位 · 8 秒移动距离 ${number(d.window_displacement,0)} 单位`,
  lurk_kill: d => `远离队友时击杀 · 离最近队友 ${number(d.nearest_teammate,0)} 单位 · 8 秒移动距离 ${number(d.window_displacement,0)} 单位`,
};

function evidenceText(e) {
  if (e.status === 'no_data') return '';
  switch (e.unit) {
    case 'ratio': return pct(e);
    case 'per_round': return `${number(e.value,2)} 次/回合`;
    case 'count': return `${e.value??'—'} 次`;
    case 'damage': return `${number(e.value,1)} 点`;
    case 'seconds': return `${number(e.value,1)} 秒`;
    case 'value': return e.value==null?'—':typeof e.value!=='number'?String(e.value)
      :/^Rating(?:（|$)/.test(e.label||'')?ratingNumber(e.value):number(e.value,2);
    case 'round': {
      const d=e.data;
      if (!d) return '本场回合数据';
      const score=e.score_before;
      const result=Array.isArray(score)&&score.length===2&&score.every(Number.isInteger)&&typeof e.won==='boolean'
        ?`开局 ${score[0]} 比 ${score[1]} · ${e.won?'本回合胜':'本回合负'}`:'';
      return [result,['CT','T'].includes(d.side)?d.side:'',
        [d.k,d.d,d.a].map(n=>number(n,0)).join('/'),
        d.live_damage!=null?`交战伤害 ${number(d.live_damage,0)}`:d.damage!=null?`总伤害 ${number(d.damage,0)}`:'',
        d.post_round_damage!=null?`回合结束后伤害 ${number(d.post_round_damage,0)}`:''].filter(Boolean).join(' · ');
    }
    case 'event': return EVIDENCE_EVENT[e.kind]?.(e.data||{}) || '';
    case 'group': return EVIDENCE_GROUP[e.kind]?.(e.data!==undefined?e.data:e) || '';
    case 'coord': return coordEvidenceLine(e.data||{});
  }
  return '';
}

// 旧报告没有 unit 字段：按标签和数据结构做兼容映射；仍然认不出的只给一句说明，不泄露内部名称。
function evidenceSpec(e) {
  if (e.unit==='group' && !e.kind) {
    if (e.label==='补枪事件平均延迟' && Number.isFinite(e.data)) return {...e,unit:'seconds',value:e.data};
    if (e.label==='按难度记录的残局') return {...e,kind:'clutches_by_size'};
  }
  if (e.unit) return e;
  const label=e.label||'', d=e.data;
  if (label.includes('每回合')) return {...e, unit:'per_round'};
  if ('numerator' in e) return {...e, unit:'ratio'};
  if ('value' in e) return {...e, unit:'value'};
  if (Array.isArray(d)) return {...e, unit:'group', kind:'economy'};
  if (d && typeof d === 'object') {
    if (d.trade) return {...e, unit:'coord'};
    if (d.side && d.k != null) return {...e, unit:'round'};
    if (d.opponents_on_entry != null) return {...e, unit:'event', kind:'clutch'};
    if (d.horizontal_speed != null) return {...e, unit:'event', kind:'moving_first_shot'};
    if (d.contact_ticks || d.death_tick != null) return {...e, unit:'event', kind:'trade_attempt'};
    if (d.delay_seconds != null) return {...e, unit:'event', kind: label.includes('死亡')?'traded_death':'trade_kill'};
    if (d.elapsed != null) return {...e, unit:'event', kind: d.event_tick?'lurk_kill':'lurk_time'};
    if (d.matched != null) {
      if (label.includes('成功')) return {...e, unit:'event', kind:'opening_success'};
      return {...e, unit:'event', kind: label.includes('首杀尝试')?'opening_attempt':'front_attempt'};
    }
  }
  if (label.includes('道具·闪光')) return {...e, unit:'group', kind:'utility_flash'};
  if (label.includes('道具·伤害')) return {...e, unit:'group', kind:'utility_damage'};
  if (label.includes('道具使用')) return {...e, unit:'group', kind:'utility'};
  if (label.includes('狙击枪')) return {...e, unit:'group', kind:'sniper'};
  return {...e, unit:'note'};
}

function evidenceBox(e) {
  if (!e) return '';
  if (hiddenEvidence(e)) return '';
  const spec=evidenceSpec(e), label=String(spec.label??'');
  // 早期报告把内部字段名或旧叫法当标签存下来了：展示时统一换成现在的说法，不改历史文件。
  const alias={trades:'补枪击杀事件', traded_deaths:'死亡被队友补枪的事件', clutches:'残局事件',
    unmatched_firearm_hurts:'无法唯一匹配开火的枪械伤害', moving_first_shot_examples:'移动中开火的首次射击',
    '步枪移动后低速首发率（启发式代理）':'步枪移动后低速首发率',
    '判胜后伤害':'回合结束后伤害', 'ADR（含判胜后伤害）':'ADR（含回合结束后伤害）',
    '判胜时存活率':'回合结束时存活率',
    'T方分离活动占比':'T 方远离队友的时间占比', 'T方分离移动击杀占比':'T 方远离队友时的击杀占比',
    'RWS（本地经典口径）':'RWS',
    '窗口合计（这 10 场）':'这 10 场合计'};
  const shown=alias[label]||label;
  const value=evidenceText(spec);
  if (!value) return '';
  const suffix=spec.round && !shown.includes('第') ? ` · 第 ${spec.round} 回合` : '';
  return `<div class="evidence-box"><b>${h(shown)}${suffix}</b><div>${h(value)}</div></div>`;
}

// 阵营和手枪局分项只供 AI 分析，旧报告引用它们时也不展开到页面。
const hiddenEvidence = e => e?.kind==='splits' || (String(e?.label||'').includes('手枪局')
  && /CT\s*\/\s*T|阵营/.test(String(e.label)));
function evidenceDetails(ids,evidence,key) {
  const visible=(ids||[]).map(id=>evidenceBox(evidence?.[id])).filter(Boolean);
  return visible.length?`<details class="evidence" data-key="${h(key)}"><summary>查看相关数据</summary>${visible.join('')}</details>`:'';
}

function observationText(item) {
  const prose=item.detail?.trim()?[item.detail]:[item.observation,item.interpretation,item.priority_reason];
  return [...new Set(prose.filter(Boolean))].map(text=>`<p>${h(text)}</p>`).join('');
}

function findings(items,evidence,type) {
  if (!items.length) return '';
  return items.map((item,i)=>`<article class="finding ${type}"><h3>${h(item.title)}</h3>${observationText(item)}${evidenceDetails(item.evidence_ids,evidence,`${type}${i}`)}</article>`).join('');
}

function metricCard(title,metric) {
  return `<div class="data-item"><small>${h(title)}</small><strong>${pct(metric)}</strong></div>`;
}

// 配合证据用一句人话概括，不把整段 JSON 摊在页面上。
function coordEvidenceLine(d) {
  const trade=d.trade||{}, flash=d.flash||{}, two=d.two_v_n||{}, space=d.space||{}, eco=d.economy||{};
  return [`我阵亡被队友补枪 ${trade.i_died_mate_traded?.successes??'—'}/${trade.i_died_mate_traded?.opportunities??'—'}`,
    `队友阵亡我补枪 ${trade.mate_died_i_traded?.successes??'—'}/${trade.mate_died_i_traded?.opportunities??'—'}`,
    `闪光助攻 我给的 ${flash.i_flashed_for_mate_kill??'—'}／队友给的 ${flash.mate_flashed_for_my_kill??'—'}`,
    `闪后跟进击杀 ${flash.follow_up_kills_after_mate_flash??'—'}`,
    two.entries==null || two.wins==null?'':`双人残局 ${two.entries} 进 ${two.wins} 胜`,
    `同目标集火 ${space.focus_fire_events??'—'}`,
    `获队友回应的受击事件 ${space.mate_retaliations??'—'} 次`,
    `装备价值接近的回合 ${eco.same_tier_share==null?'—':`${(eco.same_tier_share*100).toFixed(0)}%`}`].filter(Boolean).join(' · ');
}

function dataDetailsBody(f) {
  if (!f) return '';
  const section=(key,title,content)=>content?
    `<details class="card case" data-key="data-${key}"><summary><h3>${title}</h3></summary>${content}</details>`:'';
  const grid=items=>{
    const cards=items.filter(([,metric])=>metric!=null).map(([title,metric])=>metricCard(title,metric)).join('');
    return cards?`<div class="data-grid">${cards}</div>`:'';
  };
  const ratios=(metrics,label=name=>name)=>Object.entries(metrics||{}).map(([name,metric])=>
    `<div class="row"><span>${h(label(name))}</span><span>${pct(metric)}</span></div>`).join('');
  // 旧报告只保存游戏内键名，沿用生涯页的显示名。
  const names={
    ak47:'AK-47',m4a1:'M4A4',m4a1_silencer:'M4A1-S',galilar:'Galil AR',famas:'FAMAS',
    aug:'AUG',sg556:'SG 553',awp:'AWP',ssg08:'SSG 08',scar20:'SCAR-20',
    g3sg1:'G3SG1',mac10:'MAC-10',mp9:'MP9',mp7:'MP7',mp5sd:'MP5-SD',
    ump45:'UMP-45',p90:'P90',bizon:'PP-Bizon',glock:'Glock-18',usp_silencer:'USP-S',
    hkp2000:'P2000',p250:'P250',fiveseven:'Five-SeveN',tec9:'Tec-9',elite:'Dual Berettas',
    deagle:'Desert Eagle',revolver:'R8 Revolver',cz75a:'CZ75-Auto',xm1014:'XM1014',mag7:'MAG-7',
    sawedoff:'Sawed-Off',nova:'Nova',m249:'M249',negev:'Negev',
  };
  const aim=grid([['爆头击杀率',f.headshot_rate],['枪械开火命中率',f.accuracy],['首杀对枪胜率',f.opening_duel_win_rate]])
    +ratios(f.accuracy_by_weapon,key=>Object.hasOwn(names,key)?names[key]:key.replaceAll('_',' ').toUpperCase());
  const movement=grid([['移动后低速首发率',f.rifle_first_shot_movement?.moving_start_low_speed_rate],
    ['补枪击杀占比',f.trade_kill_rate],['死亡被补枪率',f.traded_death_rate]]);
  const multi=Object.entries(f.multikill_rounds||{}).map(([n,v])=>
    `<span><small>${h(n)} 杀</small><b class="num">${number(v,0)}</b></span>`).join('');
  const rounds=grid([['KAST',f.kast],['回合结束时存活率',f.survival_rate],['残局成功率',f.clutch_success_rate]])
    +ratios(f.clutches_by_size)+(multi?`<h3 class="data-heading">多杀回合</h3><div class="multi-counts">${multi}</div>`:'');
  const utility=[['对敌道具伤害','enemy_damage'],['致盲敌人（人次）','enemy_blind_events'],['致盲自己或队友（人次）','friendly_or_self_blind_events']]
    .filter(([,key])=>f.utility && Object.hasOwn(f.utility,key))
    .map(([label,key])=>`<div class="row"><span>${label}</span><b>${number(f.utility[key],0)}</b></div>`).join('');
  const equipment=(f.economy_by_round||[]).map(r=>{
    const side=({2:'T',3:'CT',T:'T',CT:'CT'})[r.side];
    return `<div class="row"><span>第 ${h(r.round)} 回合${side?' · '+side:''}</span><span>装备 $${number(r.equipment_value,0)} · 余额 $${number(r.balance,0)}</span></div>`;
  }).join('');
  const content=section('aim','交战与射击',aim)+section('move','移动与补枪',movement)
    +section('round','回合贡献与残局',rounds)
    +section('utility','道具与经济',utility+(equipment?'<h3 class="data-heading">回合装备</h3>'+equipment:''));
  return content?`<div class="stack">${content}</div>`:'';
}

function reportPage(data) {
  const {match:m,player:p,stats:s,features:f,analysis:a}=data, report=a?.status==='complete'?a.report:null;
  const slump = data.slump || m.slump || null;
  const matchRoute='#/match/'+m.id;
  const back=navigation.backInfo(matchRoute).route;
  const personal='#/players/'+(p.canonical_steamid||p.steamid);
  const meta=[mapName(m),m.match?.round_count?`${m.match.round_count} 回合`:'',matchDate(m)].filter(Boolean)
    .map(text=>`<span>${h(text)}</span>`).join('');
  let body = `<div class="page-navigation">${backLink('#/match/'+m.id)}<div class="page-shortcuts">${back===matchRoute?'':`<a href="#/match/${h(m.id)}">比赛详情</a>`}${!back.startsWith('#/players/')&&p.status!=='teammate'&&p.status!=='absent'?`<a href="${h(personal)}">个人战绩</a>`:''}</div></div><div class="hero review-hero"><div class="hero-meta"><h1 class="named-player"><span class="nickname">${h(p.name)}</span>${matchHonors({...m,slump},p.steamid)}</h1>${p.status==='complete'||m.status==='parsed_only'?'':badge(p.status)}</div><div class="sub review-meta">${meta}</div>
    ${s?scores(s):''}</div>`;
  if (m.status === 'awaiting_platform' || m.status === 'platform_failed') body += `<div class="note">${h(m.error)}</div>`;
  const panels=[];
  if (report) {
    const ev=a.evidence||{};
    // 章节用标签切换：一次只显示一个模块，点开才有内容，不再把整份报告摊成长页。
    const sections=[['summary','单局评价',report.summary],['keep','值得保持',report.strengths?.length],
      ['improve','优先改进',report.improvements?.length],['coordination','配合分析',report.coordination?.summary||report.coordination?.items?.length],
      ['cases','关键回合',report.cases?.length],['training','行动建议',report.training?.length]];
    const render={
      summary:()=>`<p class="summary">${h(report.summary)}</p>`,
      keep:()=>findings(report.strengths,ev,'good'),
      improve:()=>findings(report.improvements,ev,'improve'),
      coordination:()=>{
        const group=report.coordination;
        const items=(group.items||[]).map((item,i)=>`<article class="finding coord"><h3>${h(item.title)}</h3>${observationText(item)}
          ${item.suggestion?`<p>${h(item.suggestion)}</p>`:''}${evidenceDetails(item.evidence_ids,ev,`coord${i}`)}</article>`);
        return `${group.summary?`<p class="summary">${h(group.summary)}</p>`:''}<div class="stack">${items.join('')}</div>`;
      },
      cases:()=>`<div class="stack">${report.cases.map((c,i)=>{
        const source=ev[c.evidence_id], round=source?.round;
        const title=round?String(c.title||'').replace(/^第\s*(\d+)\s*回合\s*[：:]\s*/,(prefix,n)=>Number(n)===Number(round)?'':prefix):c.title;
        return `<details class="card case" data-key="case${i}"><summary><div>${round?`<span class="case-kicker">第 ${h(round)} 回合</span>`:''}
          <h3>${h(title)}</h3></div></summary><div class="case-body"><p>${h(c.observation)}</p>
          ${c.suggestion?`<p>${h(c.suggestion)}</p>`:''}${evidenceBox(source)}</div></details>`;
      }).join('')}</div>`,
      training:()=>`<div class="stack">${report.training.map((t,i)=>{
        const tag=({next_match:'下场行动',practice:'专项练习',replay_check:'录像核查'})[t.kind];
        return `<article class="card action"><div class="action-no num">${String(i+1).padStart(2,'0')}</div>
          <h3>${h(t.title)}</h3>${tag?`<span class="tag">${tag}</span>`:''}
          ${t.trigger?`<p class="sub">${h(t.trigger)}</p>`:''}<p>${h(t.exercise)}</p>
          ${t.next_match_check?`<div class="action-check"><b>下场观察</b><br>${h(t.next_match_check)}</div>`:''}
          ${evidenceDetails(t.evidence_ids,ev,`train${i}`)}</article>`;
      }).join('')}</div>`,
    };
    for (const [key,label,present] of sections) {
      if (present) panels.push({key,label,html:render[key]()});
    }
  } else {
    // 只有真的在排队/解析/分析时才说“生成中”；队友、未参赛和“这场没有这份报告”分开说，别让人以为卡住了。
    const busy=['queued','parsing','analyzing'].includes(p.status);
    const note=p.error || a?.error
      || (p.status==='absent'?'本场未参赛。'
        :p.status==='teammate'?'队友 · 不做 AI 分析'
        :p.status==='awaiting_analysis'?(m.status==='parsed_only'?'本场已完成数据统计。':'等待生成报告。')
        :busy?'个人报告生成中…':'本场暂无个人报告。');
    body += `<div class="note ${p.status==='failed'?'error':''}">${busy?'<span class="loading-dot"></span>':''}${h(note)}</div>`;
    if (p.status==='failed' && !p.retry_blocked) body += `<div class="note retry-note"><button type="button" class="ghost retry-player" data-match="${h(m.id)}" data-steamid="${h(p.steamid)}" data-name="${h(p.name)}">再次尝试</button></div>`;
  }
  const details=dataDetailsBody(f);
  if (details) panels.push({key:'details',label:'详细数据',html:details});
  return panels.length?body+reportModules(panels):body;
}

// 报告模块：点哪一行，内容就在那一行下面展开（其它行收起）。
const REPORT_ICONS = {
  summary:'M4 3h8l4 4v10H4zM12 3v4h4M7 11h6M7 14h4',
  keep:'M4 15l4-4 3 3 5-6M4 17h12',
  improve:'M10 3v3m0 8v3M3 10h3m8 0h3M10 6.5a3.5 3.5 0 1 0 0 7 3.5 3.5 0 0 0 0-7',
  coordination:'M7 8a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5m7 0a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5M2 17c0-2.8 2.2-5 5-5s5 2.2 5 5m1-5c2.8 0 5 2.2 5 5',
  cases:'M3 5h14v10H3zM7 3v4m6-4v4M3 9h14',
  training:'M3 10h2l1.5-4 2 8 2-6 2 4h3.5',
  details:'M4 4h12v12H4zM4 8h12M8 8v8',
};

function reportModules(panels) {
  const current=panels.some(item=>item.key===reportSection)?reportSection:panels[0].key;
  reportSection=current;
  return `<div class="report-modules" role="group" aria-label="报告模块">${panels.map(({key,label,html})=>`
    <div class="report-block${key===current?' on':''}" data-module="${key}">
      <button type="button" id="report-button-${key}" class="report-nav-item${key===current?' on':''}" data-report-target="${key}"
        aria-controls="report-panel-${key}" aria-expanded="${key===current}">
        <svg class="nav-icon" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${REPORT_ICONS[key]||REPORT_ICONS.summary}"/></svg>
        <span class="nav-label">${h(label)}</span>
        <span class="nav-chevron" aria-hidden="true"><svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="m5 8 5 5 5-5"/></svg></span>
      </button>
      <section id="report-panel-${key}" class="report-panel${key===current?' on':''}" data-report-section="${key}" role="region" aria-labelledby="report-button-${key}">${html}</section>
    </div>`).join('')}</div>`;
}

// 页面上的每场权重相等。老档案缺逐场数据时，按各组场数还原合计。
function scoreMean(record,key) {
  const points=record.trends?.metrics?.[key]?.points;
  const values=(points?points.map(p=>p.value):record.detail?.map(d=>d[key])||[]).filter(Number.isFinite);
  if (values.length) return values.reduce((total,value)=>total+value,0)/values.length;
  const metric=record.totals?.[key];
  if (Number.isFinite(metric?.value)) return metric.value;
  let total=0,matches=0;
  for (const group of Object.values(metric?.versions||{})) {
    if (!Number.isFinite(group?.value) || !(group.matches>0)) continue;
    total+=group.value*group.matches;
    matches+=group.matches;
  }
  return matches?total/matches:null;
}

function rwsHero(record) {
  const value=scoreMean(record,'rws');
  return `<span><i>RWS 场均</i><b class="num ${statColor('rws',value,record.totals)}">${number(value,2)}</b></span>`;
}

function ratingHero(record) {
  const value=scoreMean(record,'rating');
  return `<div class="hero-main"><small>Rating 场均</small><b class="num ${ratingClass(value)}">${ratingNumber(value)}</b></div>`;
}

function commonMetrics(t) {
  const tones=t.tones||{};
  return `<div class="metric-grid">
      ${mcell('ADR',number(t.adr.value,1),tones.adr)}${mcell('K/D',number(t.kd.value,2),tones.kd)}
      ${mcell('胜率',pct(t.win_rate),tones.win_rate)}${mcell('爆头率',pct(t.headshot_rate),tones.headshot_rate)}
      ${mcell('残局胜率',pct(t.clutch_rate),tones.clutch_rate)}${mcell('场均首杀',number(t.opening_kills.value,2),tones.opening_kills)}
    </div>`;
}

function playerTotals(p) {
  const t=p.totals;
  if(!t) return '';
  const nameplate=nameplateMarkup(p);
  const tones=t.tones||{};
  const bars=(values,labels,ramp)=>{
    const max=Math.max(1,...values.filter(v=>v!=null));
    const steps=BAR_RAMP[ramp] || BAR_RAMP.blue;
    return values.map((v,i)=>{
      const height=v>0?Math.max(1,Math.round(v/max*32)):0;
      return `<span class="bar-item ${steps[i]}"><svg class="spark" viewBox="0 0 26 34" aria-hidden="true"><rect x="0" y="${34-height}" width="26" height="${height}" rx="4" fill="currentColor"/></svg><i>${labels[i]}</i><b class="num">${v??'—'}</b></span>`;
    }).join('');
  };
  const sizes=['1v1','1v2','1v3','1v4','1v5'], clutches=t.clutches||{}, multikills=t.multikills||{};
  const clutchValues=sizes.map(k=>clutches[k]?.won), multiValues=['2','3','4','5'].map(k=>multikills[k]);
  const sniper=t.sniper||{}, utility=t.utility||{};
  // 有值的指标统一分档，缺少公开基准的使用服务端经验阈值。
  // 0 场用狙就不显示这块；分区标题沿用主区块的深色标题样式（类名避免和 .sub 撞）。
  const sniperBlock = sniper.used_matches ? `<div class="section-label subhead"><h2>狙击</h2></div>
    <div class="metric-grid four">
      ${mcell('场均击杀',number(sniper.kills?.value,2),tones.sniper_kills)}${mcell('击杀占比',pct(sniper.kill_share),tones.sniper_kill_share)}
      ${mcell('命中率',pct(sniper.accuracy),tones.sniper_accuracy)}${mcell('场均首杀',number(sniper.opening_kills?.value,2),tones.sniper_opening)}
    </div>` : '';
  const utilityBlock = utility.played || utility.flash_assists?.matches ? `<div class="section-label subhead"><h2>道具 · 场均</h2></div>
    <div class="metric-grid five">
      ${mcell('投掷次数',number(utility.throws?.value,1),tones.utility_throws)}
      ${mcell('致盲人次',number(utility.blind_events?.value,1),tones.utility_blind)}
      ${mcell('致盲时长',utility.blind_seconds?.value==null?'—':`${number(utility.blind_seconds.value,1)} 秒`,tones.utility_blind_seconds)}
      ${mcell('闪光助攻',number(utility.flash_assists?.value,1),tones.utility_flash_assists)}
      ${mcell('对敌伤害',number(utility.damage?.value,1),tones.utility_damage)}
    </div>` : '';
  return `<section class="card totals${nameplate?' has-nameplate':''}" id="profile-totals" tabindex="-1">${nameplate}
    <div class="section-label"><h2>个人数据</h2></div>
    <div class="hero-row career-hero">
      ${ratingHero(p)}
      <div class="hero-aside">${careerRoles(p)}<div class="hero-side">${rwsHero(p)}</div></div>
    </div>
    ${commonMetrics(t)}
    <div class="bar-groups">
      <div class="bar-group"><i class="group-name">赢下残局</i><div class="bar-items">${bars(clutchValues,sizes,'blue')}</div></div>
      <div class="bar-group"><i class="group-name">多杀回合</i><div class="bar-items">${bars(multiValues,['2 杀','3 杀','4 杀','5 杀'],'violet')}</div></div>
    </div>
    ${sniperBlock}${utilityBlock}
  </section>`;
}

function careerRoles(p) {
  const r=p.roles;
  if(!r) return '';
  const icons={lurker:'M3 16h4l6-12h4M3 4h4m6 12h4M14 2l3 2-3 2',ambusher:'M2 10s3-5 8-5 8 5 8 5-3 5-8 5-8-5-8-5zM10 7a3 3 0 1 0 0 6 3 3 0 0 0 0-6',sniper:'M10 2v4m0 8v4M2 10h4m8 0h4M10 5a5 5 0 1 0 0 10 5 5 0 0 0 0-10',secondary_sniper:'M10 3v3m0 8v3M3 10h3m8 0h3M6 6l8 8m0-8-8 8',carry:'m10 2 2.5 5 5.5.8-4 4 .9 5.5-4.9-2.6-4.9 2.6.9-5.5-4-4 5.5-.8z',entry:'m11 2-7 9h5l-1 7 8-10h-5z',clutcher:'M6 3h8v5a4 4 0 0 1-8 0zM6 5H3v2a3 3 0 0 0 3 3m8-5h3v2a3 3 0 0 1-3 3m-4 2v5m-3 0h6',support:'m10 2 7 3v5c0 4-7 8-7 8s-7-4-7-8V5zM7 10h6m-3-3v6'};
  const tags=(r.labels||[]).map(tag=>{
    return `<span class="role-emblem role-${h(tag.id)}"><svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${icons[tag.id]||icons.support}"/></svg><span>${h(tag.label)}</span></span>`;
  }).join('');
  return tags?`<div class="role-badges" aria-label="名单内位置倾向">${tags}</div>`:'';
}

async function openPlayerMerge(button) {
  const {steamid, name} = button.dataset;
  const dialog = document.createElement('dialog');
  dialog.className = 'merge-dialog';
  dialog.setAttribute('aria-labelledby', 'merge-title');
  dialog.innerHTML = `<form>
    <h2 id="merge-title">合并账号</h2>
    <p>将 <strong>${h(name)}</strong> 的战绩并入<strong class="merge-target" aria-live="polite">主账号</strong>，保留主账号的 Steam 资料和头像。</p>
    <label>主账号<select name="target" required autofocus><option value="">正在读取玩家…</option></select></label>
    <label>管理口令<input name="token" type="password" autocomplete="current-password" required></label>
    <p class="merge-message" role="status"></p>
    <div class="merge-actions"><button type="button" class="ghost" data-cancel>取消</button>
    <button type="submit" class="ghost" disabled>确认合并</button></div>
  </form>`;
  const form = dialog.querySelector('form');
  const target = form.elements.target;
  const token = form.elements.token;
  const message = dialog.querySelector('.merge-message');
  const cancel = dialog.querySelector('[data-cancel]');
  const submit = dialog.querySelector('[type="submit"]');
  token.value = apiToken();
  cancel.onclick = () => dialog.close();
  dialog.addEventListener('cancel', event => { if (cancel.disabled) event.preventDefault(); });
  dialog.addEventListener('close', () => { dialog.remove(); button.focus(); }, {once:true});
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (submit.disabled) return;
    const body = {source:steamid, target:target.value};
    const password = token.value;
    target.disabled = token.disabled = submit.disabled = cancel.disabled = true;
    message.textContent = '正在合并…';
    try {
      const merged = await api('/api/roster/merge', {method:'POST', body, token:password});
      dialog.close();
      location.hash = '#/players/' + merged.steamid;
    } catch (error) {
      message.textContent = error.status === 408 ? '请求超时，请刷新查看合并结果。' : error.message;
      target.disabled = token.disabled = submit.disabled = cancel.disabled = false;
    }
  });
  app.append(dialog);
  dialog.showModal();
  try {
    const players = sortedPlayers(await get('/api/players/index')).filter(player => player.steamid !== steamid);
    target.replaceChildren(new Option('选择主账号', ''), ...players.map(player =>
      new Option(`${player.name} · 尾号 ${player.steamid.slice(-5)}`, player.steamid)));
    target.disabled = !players.length;
    target.onchange = () => {
      const player=players.find(p=>p.steamid===target.value);
      submit.disabled=!player;
      dialog.querySelector('.merge-target').textContent=player?`${player.name}（${player.match_count} 场，尾号 ${player.steamid.slice(-5)}）`:'主账号';
    };
    if (!players.length) message.textContent = '暂无其他可合并的玩家。';
  } catch {
    message.textContent = '玩家列表加载失败，请关闭后重试。';
  }
}

app.addEventListener('click', event => {
  const button = event.target.closest('[data-merge-player]');
  if (button) openPlayerMerge(button);
});

function playersPage(players, sid) {
  if (sid) {
    const p=players.find(p=>p.steamid===sid || (p.aliases||[]).includes(sid));
    if (!p) return '<div class="empty">名单中没有这位玩家。</div>';
    const sections=[
      ['profile-totals','个人数据',playerTotals(p)],
      ['weapon-card','常用武器',weaponCard(p)],
      ['heat-card','地图热点',heatmapCard(p)],
      ['block-section','分段战绩',blocksSection(p)],
      ['trend-card','个人趋势',trendCard(p)],
      ['crossmatch-card','跨场汇总',crossmatchCard(p)],
      ['profile-matches','比赛记录',p.matches.length?`<section id="profile-matches" tabindex="-1"><div class="section-label"><h2>比赛记录</h2></div><div class="grid matches-grid">${p.matches.map(m=>matchCard(m,m.account_steamid||p.steamid)).join('')}</div></section>`:''],
    ].filter(([, ,html])=>html);
    return `<div class="page-navigation profile-nav">${backLink('#/players','profile-back')}
      ${sections.length>1?`<details class="profile-menu"><summary>${lineIcon('M8 6h13M8 12h13M8 18h13M3 6h.5M3 12h.5M3 18h.5')}目录${chevron('down')}</summary><nav class="profile-jumps" aria-label="个人战绩目录">${sections.map(([id,label])=>
      `<button type="button" class="profile-jump" data-profile-jump="${id}">${label}${chevron("right")}</button>`).join('')}</nav></details>`:''}
    </div><div class="pagehead profile-head"><div class="player-head">${profileAvatar(p)}<div><h1>${h(p.name)}</h1><div class="player-history-meta"><span class="sub">${p.matches.length} 场比赛</span><span class="player-honors career-honors" aria-label="生涯 MVP 和${h(slumpLabel())}次数">${playerHonors(p,true)}</span></div></div></div>
    <div class="profile-actions"><a class="steam-profile" href="https://steamcommunity.com/profiles/${h(p.steamid)}" target="_blank" rel="noopener noreferrer">Steam 资料${lineIcon('M14 4h6v6m0-6L10 14M10 5H5a1 1 0 0 0-1 1v13a1 1 0 0 0 1 1h13a1 1 0 0 0 1-1v-5')}</a>
      <button type="button" class="merge-open" data-merge-player data-steamid="${h(p.steamid)}" data-name="${h(p.name)}">${lineIcon('M5 20v-3c0-6 7-3 7-10V4m7 16v-3c0-6-7-3-7-10M8 7l4-4 4 4')}合并账号</button>
    </div>
    </div>${sections.map(([, ,html])=>html).join('')}`;
  }
  return `<div class="pagehead"><h1>玩家</h1><div class="segmented" role="group" aria-label="排序方式">${PLAYER_SORTS.map(s=>`<button type="button" class="seg ${s.id===playerSort?'on':''}" aria-pressed="${s.id===playerSort}" data-sort="${s.id}">${h(s.label)}</button>`).join('')}</div></div><div class="player-list" id="player-list">${players.length?playerRows(players):'<div class="empty">暂无玩家记录</div>'}</div>`;
}

/* 十局战绩：每 10 场一块，纯本地统计；只展示打满 10 场的块，可选任意两块对比。 */
let blockPick = [];
const blockRange = b => `${(b.index-1)*10+1}–${(b.index-1)*10+b.matches}`;
const blockName = b => `第 ${blockRange(b)} 场`;
const blockMapName = (d) => (d.map_name || '—').replace(/^de_/, '').toUpperCase();

function blockBadges(b) {
  const mvp=b.honors?.mvp||0, slump=b.honors?.slump||0;
  return (mvp?`<span class="honor-count"><span class="mvp-tag">MVP</span><span class="honor-times">×${mvp}</span></span>`:'')
    + (slump?`<span class="honor-count">${woeTag()}<span class="honor-times">×${slump}</span></span>`:'');
}

// 块内每场一格：地图 + Rating（≥1 绿、<1 红），MVP 与失常只做小角标。
function blockStrip(b) {
  // 每一格都能直接跳到该场该玩家的报告（账号合并时用当场实际 SteamID）。
  const chips=b.detail.map((d,i)=>{
    const result={win:'胜',loss:'负',draw:'平'}[d.outcome]||'';
    const inner=`${d.mvp||d.slump?`<span class="chip-awards">${d.mvp?'<span class="mvp-tag">MVP</span>':''}${d.slump?woeTag():''}</span>`:''}<i>${h(blockMapName(d))}</i><span class="chip-result">${result}<b class="rating-value ${ratingClass(d.rating)}">${ratingNumber(d.rating)}</b></span>`;
    const title=`第 ${(b.index-1)*10+i+1} 场 · ${h(blockMapName(d))}${d.mvp?' · MVP':''}${d.slump?' · '+h(slumpLabel()):''}${d.account_steamid?' · 查看这场报告':''}`;
    return d.account_steamid
      ? `<a class="block-chip ${d.outcome||''}" href="#/match/${h(d.match_id)}/player/${h(d.account_steamid)}" title="${title}">${inner}</a>`
      : `<span class="block-chip ${d.outcome||''}" title="${title}">${inner}</span>`;
  }).join('');
  return `<div class="block-strip" aria-label="所选场次的战绩">${chips}</div>`;
}

function blockView(b) {
  const t=b.totals;
  return `<div class="block-body">
    <div class="hero-row block-hero">
      ${ratingHero(b)}
      <div class="block-aside"><div class="block-badges">${blockBadges(b)}</div>
        <div class="hero-side"><span><i>胜 / 平 / 负</i><b class="num"><i class="w">${t.results.win}</i>-<i class="d">${t.results.draw}</i>-<i class="l">${t.results.loss}</i></b></span>
        ${rwsHero(b)}</div></div>
    </div>
    ${commonMetrics(t)}
    ${blockStrip(b)}</div>`;
}

// 两个区间按时间排列，差值取屏幕上已经舍入的后段值减前段值。
const comparisonRows=[
  ['rating','Rating',2],['rws','RWS',2],['adr','ADR',1],['kd','K/D',2],
  ['win_rate','胜率','%'],['headshot_rate','爆头率','%'],['clutch_rate','残局胜率','%'],
  ['opening_kills','场均首杀',2],['mvp','MVP',0],['slump',null,0],
];

function blockCompare(a,b) {
  function row([key,label,format]) {
    if(key==='slump') label=slumpLabel();
    const rate=format==='%';
    const digits=rate?1:format;
    const award=key==='slump'||key==='mvp';
    const read=block=>{
      if (award) return block.honors?.[key]??0;
      return key==='rating'||key==='rws'?scoreMean(block,key):block.totals[key]?.value;
    };
    const display=value=>!Number.isFinite(value)?null:key==='rating'?ratingNumber(value):number(value*(rate?100:1),digits);
    const cell=(block,value,shown)=>{
      const color=award&&value?(key==='mvp'?'t-gold':'t-red'):statColor(key,value,block.totals);
      return `<td class="num ${color}">${shown==null?'—':shown+(rate?'%':'')}</td>`;
    };
    const x=read(a),y=read(b);
    const from=display(x),to=display(y);
    const diff=from==null||to==null?null:Number(to)-Number(from);
    const good=key==='slump'?diff<0:diff>0;
    const tone=!diff?'muted':good?'t-green':'t-red';
    const precision=key==='rating' && from && to ? Math.max(from.split('.')[1].length,to.split('.')[1].length) : digits;
    const mark=diff==null?'—':diff===0?'0':`${diff>0?'+':'−'}${number(Math.abs(diff),precision)}`;
    const unit=rate&&diff?'<span class="delta-unit" title="个百分点">点</span>':'';
    return `<tr><th scope="row">${h(label)}</th>${cell(a,x,from)}${cell(b,y,to)}<td class="num cmp-change ${tone}"${unit?` aria-label="${mark} 个百分点"`:''}>${mark}${unit}</td></tr>`;
  }
  return `<div class="block-body compare"><table class="block-comparison">
    <thead><tr><th scope="col">指标</th>${[a,b].map((block,i)=>`<th scope="col">
      <button type="button" class="compare-range" data-pick-slot="${i}" aria-haspopup="dialog" aria-label="选择${i?'右':'左'}侧场次，${blockName(block)}">
        <span class="block-range">${blockRange(block)}</span>${chevron('down')}
      </button></th>`).join('')}<th scope="col">变化</th></tr></thead>
    <tbody>${comparisonRows.map(row).join('')}</tbody></table>
    ${[a,b].map(block=>`<details class="block-match-reports" data-key="block-matches-${block.index}"><summary>${h(blockName(block))} · 单场报告</summary>${blockStrip(block)}</details>`).join('')}
    </div>`;
}

function blockControls(blocks) {
  const rows=blocks.filter(b=>blockPick.includes(b.index)).sort((a,b)=>a.index-b.index);
  const comparing=rows.length===2;
  const current=rows[0];
  const step=(dir,label,icon)=>`<button type="button" class="period-step" data-period-step="${dir}" aria-label="${label}" ${blocks[blocks.indexOf(rows[0])+dir]?'':'disabled'}>${chevron(icon)}</button>`;
  return `<div class="block-content">
    ${comparing?'':blocks.length===1?`<p class="only-block">${blockName(current)}</p>`:`<div class="block-picker" role="group" aria-label="选择场次范围">
      ${step(-1,'上一段','left')}
      <button type="button" class="period-name" data-pick-slot="0" aria-haspopup="dialog" aria-label="选择场次，${blockName(current)}">${blockName(current)}${chevron('down')}</button>
      ${step(1,'下一段','right')}
    </div>`}
    ${comparing?blockCompare(...rows):blockView(rows[0])}</div>`;
}

// 冻结块保留原分数。旧档案中没有分数的格子，仅从该场原账号的已核实结果补显。
function displayBlocks(p) {
  const blocks=p?.blocks||[];
  if (!blocks.some(b=>b.frozen && b.detail?.some(d=>d.rating==null))) return blocks;
  const byMatch=new Map((p.matches||[]).map(m=>[m.id,m]));
  return blocks.map(b=>!b.frozen||!b.detail?b:{...b,detail:b.detail.map(d=>{
    if (d.rating!=null || !d.account_steamid) return d;
    const match=byMatch.get(d.match_id);
    if (!match?.statistics_eligible || match.account_steamid!==d.account_steamid) return d;
    const player=match.players?.find(row=>row.steamid===d.account_steamid);
    const rating=player?.stats?.local_rating?.value;
    return Number.isFinite(rating)?{...d,rating}:d;
  })});
}

function blocksSection(p) {
  const blocks=displayBlocks(p);
  if (!blocks.length) return '';
  blockPick=blocks.filter(b=>blockPick.includes(b.index)).map(b=>b.index).sort((a,b)=>a-b).slice(-2);
  if (!blockPick.length) blockPick=[blocks.at(-1).index];
  const progress=p.block_progress?.in_progress;
  const comparing=blockPick.length===2;
  const nameplate=nameplateMarkup(p);
  return `<section class="card totals blocks${nameplate?' has-nameplate':''}" id="block-section" tabindex="-1">${nameplate}
    <div class="section-label growth-heading"><h2>分段战绩</h2>${progress?`<small>下一段 ${progress} / 10</small>`:''}
      ${blocks.length>1?`<button type="button" class="compare-toggle" data-compare aria-pressed="${comparing}">${comparing?'退出对比':'对比'}</button>`:''}</div>
    ${blockControls(blocks)}
  </section>`;
}

function choosePeriod(blocks,slot,refresh) {
  const dialog=document.createElement('dialog');
  dialog.className='period-dialog';
  dialog.setAttribute('aria-labelledby','period-title');
  dialog.innerHTML=`<header><h2 id="period-title">选择场次</h2><button type="button" class="dismiss" aria-label="关闭" data-dismiss>${lineIcon('M6 6l12 12M18 6 6 18')}</button></header>
    <div class="period-list">${blocks.map(b=>{
      const selected=blockPick[slot]===b.index;
      const taken=blockPick.includes(b.index)&&!selected;
      const rating=scoreMean(b,'rating');
      return `<button type="button" data-index="${b.index}" class="block-pill${selected?' on':''}" aria-pressed="${selected}" ${taken?'disabled':''}>
        <span>${blockName(b)}</span>${taken?'<small>对比中</small>':`<small>Rating <b class="num ${ratingClass(rating)}">${ratingNumber(rating)}</b></small>`}
        ${selected?lineIcon('m5 12 4 4L19 6'):''}</button>`;
    }).join('')}</div>`;
  dialog.addEventListener('click',event=>{
    const button=event.target.closest('button');
    if (!button||button.disabled) return;
    dialog.close();
    if (!button.dataset.index) return;
    const index=Number(button.dataset.index);
    blockPick[slot]=index;
    blockPick.sort((a,b)=>a-b);
    refresh(`[data-pick-slot="${blockPick.indexOf(index)}"]`);
  });
  showPicker(dialog);
  const current=dialog.querySelector('.on');
  current.focus({preventScroll:true});
  current.scrollIntoView({block:'center'});
}

document.addEventListener('click',event=>{
  const button=event.target.closest?.('#block-section :is([data-pick-slot],[data-compare],[data-period-step])');
  if (!button||button.disabled) return;
  const blocks=displayBlocks(currentPayloadPlayer());
  if (!blocks?.length) return;
  const root=button.closest('#block-section');
  const refresh=selector=>{
    root.querySelector('.block-content').outerHTML=blockControls(blocks);
    const compare=root.querySelector('[data-compare]');
    compare.textContent=blockPick.length===2?'退出对比':'对比';
    compare.setAttribute('aria-pressed',String(blockPick.length===2));
    const target=root.querySelector(selector);
    (target?.disabled?root.querySelector('[data-pick-slot]'):target)?.focus({preventScroll:true});
  };
  const {pickSlot,periodStep}=button.dataset;
  if (pickSlot!=null) return choosePeriod(blocks,Number(pickSlot),refresh);
  const pos=blocks.findIndex(b=>b.index===blockPick[0]);
  if (periodStep) {
    blockPick=[blocks[pos+Number(periodStep)].index];
    refresh(`[data-period-step="${periodStep}"]`);
  } else {
    blockPick=blockPick.length===2?[blockPick[1]]:[blockPick[0],(blocks[pos-1]||blocks[pos+1]).index].sort((a,b)=>a-b);
    refresh('[data-compare]');
  }
});


// 玩家列表排序：场数 / MVP 数 / 失常次数，右上角三个小格子切换。
const PLAYER_SORTS = [
  {id:'matches', label:'场数'},
  {id:'mvp', label:'MVP'},
  {id:'slump', get label(){return slumpLabel();}},
];
let playerSort = 'matches';

function playerHonors(p, showZero=false) {
  return [
    p.mvp_count || showZero ? `<span class="honor-count honor-mvp"><span class="mvp-tag">MVP</span><span class="honor-times">×${p.mvp_count??0}</span></span>` : '',
    p.slump_count || showZero ? `<span class="honor-count honor-slump">${woeTag()}<span class="honor-times">×${p.slump_count??0}</span></span>` : '',
  ].join('');
}

function sortedPlayers(players) {
  const count = p => ({matches: p.match_count ?? p.matches?.length ?? 0, mvp: p.mvp_count || 0, slump: p.slump_count || 0})[playerSort];
  return [...players].sort((a, b) => (count(b) - count(a))
    || ((b.mvp_count || 0) - (a.mvp_count || 0))
    || ((b.slump_count || 0) - (a.slump_count || 0))
    || ((b.match_count ?? b.matches?.length ?? 0) - (a.match_count ?? a.matches?.length ?? 0))
    || a.name.localeCompare(b.name, 'zh-CN')
    || a.steamid.localeCompare(b.steamid));
}

function playerRows(players) {
  return sortedPlayers(players).map((p, i) => `<a class="card link player-row" href="#/players/${p.steamid}"><span class="rank">${i+1}</span>${avatar(p)}<span class="player-name" title="${h(p.name)}">${h(p.name)}</span><span class="player-honors">${playerHonors(p)}</span><span class="played">${p.match_count ?? p.matches?.length ?? 0} 场 <span class="arrow" aria-hidden="true">${chevron("right")}</span></span></a>`).join('');
}

function rerenderPlayerList(players) {
  const list = document.getElementById('player-list');
  if (!list) return;
  list.innerHTML = playerRows(players);
  for (const button of document.querySelectorAll('.segmented .seg[data-sort]')) {
    button.classList.toggle('on', button.dataset.sort === playerSort);
    button.setAttribute('aria-pressed', String(button.dataset.sort === playerSort));
  }
}

let loadSequence=0;
async function load() {
  if(document.hidden) { schedule(); return; }
  const sequence=++loadSequence, entry=navigation.id;
  const route=location.hash || '#/matches', parts=route.slice(2).split('/');
  const changing=entry!==renderedEntry;
  if(!changing) navigation.remember();
  const view=navigation.view();
  updateNavigation();
  try {
    if(parts[0]==='settings' || parts[0]==='upload') {
      if(changing) {
        if(parts[0]==='settings') mountSettings();
        else {
          app.innerHTML=uploadPage();
          if(site.setup!=='needed') mountUploadPage();
        }
        restoreView(view);
      }
      lastRoute=route;lastSignature=entry;renderedEntry=entry;
      return;
    }
    let data;
    if(parts[0]==='match' && parts[1]) {
      data=await get(`/api/matches/${encodeURIComponent(parts[1])}${parts[2]==='player'?`/players/${encodeURIComponent(parts[3])}`:''}`);
    } else if(parts[0]==='players') {
      if(parts[1]) {
        const player=await get(`/api/players/${encodeURIComponent(parts[1])}`,true);
        data=player?[player]:[];
      } else data=await get('/api/players/index');
    }
    else data=await Promise.all([get('/api/matches'),get('/api/summary').catch(()=>null)]);
    if(sequence!==loadSequence || entry!==navigation.id || route!==(location.hash||'#/matches')) return;
    if(!changing && app.querySelector('dialog[open]')) return;
    const signature=entry+JSON.stringify(data);
    if(signature===lastSignature) return;
    if(changing) {
      blockPick=(view.blockPick||[]).slice();
      playerSort=view.playerSort||'matches';
      matchFilters={...view.matchFilters};
      reportSection=view.reportSection||'';
      trendMetric=view.trendMetric||'rating';
      trendOrder=view.trendOrder||0;
      weaponPick=view.weaponPick||'';
      heatPick={...DEFAULT_HEAT_PICK,...view.heatPick};
      utilityPick={...DEFAULT_UTILITY_PICK,...view.utilityPick};
      heatSpot=null;
      hideUtilitySpot();
    }
    const latest=changing?view:{scroll:window.scrollY,opened:[...document.querySelectorAll('details[open][data-key]')].map(d=>d.dataset.key)};
    // 先落数据再拼页面：拼地图卡片时会用 currentPayloadPlayer() 读 lastPayload，
    // 反过来会让刷新后停在「道具」视图的首屏拼不出地图（只有文字、且不会自己恢复）。
    lastPayload=data;
    const html=parts[0]==='match' ? (parts[2]==='player'?reportPage(data):matchPage(data))
      :parts[0]==='players'?playersPage(data,parts[1]):home(data[0],data[1],matchFilters);
    app.innerHTML=html;
    afterRender();
    restoreView(latest);
    lastRoute=route;lastSignature=signature;renderedEntry=entry;
  } catch(error) {
    if(sequence!==loadSequence || entry!==navigation.id) return;
    if(changing || !lastSignature) {
      app.innerHTML=`${backLink('#/matches')}<div class="empty"><h2>页面暂时无法读取</h2><button class="ghost" type="button" data-reload>重新加载</button></div>`;
      renderedEntry=entry;lastRoute=route;lastSignature='';window.scrollTo(0,0);
    }
  } finally {if(sequence===loadSequence) schedule();}
}
// 轮询：有任务在跑时 8 秒，全部完成时 45 秒；页面隐藏时暂停，切回来立即刷新。
// 数据未变化时后端返回 304（几十字节），不再整包重传。
const POLL_BUSY_MS=8000, POLL_IDLE_MS=45000;
const BUSY_STATES=['queued','parsing','analyzing','awaiting_analysis','awaiting_configuration','awaiting_platform'];
let pollTimer=null, lastPayload=null;
const busy = value => {
  if (Array.isArray(value)) return value.some(busy);
  if (!value || typeof value!=='object') return false;
  if (value.pending===true) return true;
  if (value.status==='parsed_only') return false;
  if (typeof value.status==='string' && BUSY_STATES.includes(value.status)) return true;
  if (Array.isArray(value.players) && value.players.some(p=>BUSY_STATES.includes(p.status))) return true;
  if (Array.isArray(value.matches) && value.matches.some(busy)) return true;
  return false;
};
function schedule(data=lastPayload){
  clearTimeout(pollTimer);
  pollTimer=setTimeout(load, busy(data)?POLL_BUSY_MS:POLL_IDLE_MS);
}
