// 地图热点：击杀/死亡点位与高影响道具共用同一张雷达图、同一套筛选按钮，纯前端切换。
// heatSpot 记录在“高频点位明细”里选中的那一项，只有选中时图上才画编号点。
// 道具默认只看自己；切「全队」时才去取一次名单内所有人的道具索引（取到后前端缓存），
// 点某个道具（图标或明细）才按场次取这一条的飞行路径。
const DEFAULT_HEAT_PICK = {map: null, side: 'all', kind: 'kill', layer: 'all', view: 'spots'};
const DEFAULT_UTILITY_PICK = {kind: 'all', scope: 'self'};
let heatPick = {...DEFAULT_HEAT_PICK};
let heatSpot = null;
let utilityPick = {...DEFAULT_UTILITY_PICK};
let utilitySpot = null;
let utilitySpotKey = null;
const utilitySquads = new Map();
let utilityAffectedShown = false;      // 路径动画走完才把被影响的敌人标出来
let utilityRevealTimer = null;
const utilityPaths = new Map();
const HEAT_SIDES = [{id:'all',label:'全部'},{id:'t',label:'T'},{id:'ct',label:'CT'}];
const HEAT_KINDS = [{id:'kill',label:'击杀'},{id:'death',label:'死亡'},{id:'all',label:'全部'}];
const HEAT_KIND_CODE = {kill:'k', death:'d'};
const HEAT_LAYER_CODE = {all:'a', upper:'u', lower:'l'};
const HEAT_VIEWS = [{id:'spots',label:'击杀 / 死亡'},{id:'utility',label:'道具'}];
const UTIL_KINDS = [{id:'all',label:'全部'},{id:'smoke',label:'烟'},{id:'flash',label:'闪'},
                    {id:'he',label:'雷'},{id:'fire',label:'火'}];
const UTIL_SCOPES = [{id:'self',label:'自己'},{id:'all',label:'全队'}];
const UTIL_KIND_LABEL = {smoke:'烟', flash:'闪', he:'雷', fire:'火'};
const UTIL_ORDER = {smoke:0, flash:1, he:2, fire:3};
// 四种道具各一个形状与颜色，图上图标、明细小标与路径共用。
const UTIL_COLOR = {smoke:'#5c7a92', flash:'#d9a326', he:'#7d6bd0', fire:'#cc5a3d'};
const UTIL_GLYPH = {
  smoke: 'M6.5 17.5h8.8a3.6 3.6 0 0 0 .5-7.2 4.8 4.8 0 0 0-9.2-1.3 3.9 3.9 0 0 0-.1 8.5z',
  flash: 'M12 2.5v4M12 17.5v4M2.5 12h4M17.5 12h4M5.3 5.3l2.8 2.8M15.9 15.9l2.8 2.8M18.7 5.3l-2.8 2.8M8.1 15.9l-2.8 2.8',
  he: 'M12 3l1.9 4.2 4.4-1.2-1.2 4.4L21 12l-3.9 1.6 1.2 4.4-4.4-1.2L12 21l-1.9-4.2-4.4 1.2 1.2-4.4L3 12l3.9-1.6-1.2-4.4 4.4 1.2z',
  fire: 'M12 2.6c3.4 4.2 5.4 6.4 5.4 9.3a5.4 5.4 0 0 1-10.8 0c0-2.9 2-5.1 5.4-9.3zM12 17.6a2.2 2.2 0 0 0 2.2-2.2c0-1.2-.8-2.2-2.2-3.6-1.4 1.4-2.2 2.4-2.2 3.6a2.2 2.2 0 0 0 2.2 2.2z',
};
// 被影响的敌人：眼睛（被闪）、爆炸星（被炸）、火苗（被烧）、人影（被烟挡住/折返/停留）。
const UTIL_VICTIM_GLYPH = {
  blind: 'M2.6 12.4S6.4 6.6 12 6.6s9.4 5.8 9.4 5.8-3.8 5.8-9.4 5.8-9.4-5.8-9.4-5.8zM12 9.7a2.7 2.7 0 1 0 0 5.4 2.7 2.7 0 0 0 0-5.4zM12 3.4v1.6M6.9 4.6l.8 1.5M17.1 4.6l-.8 1.5',
  he: 'M12 2.8l2.1 4.6 4.7-1.6-1.6 4.7L21.8 12l-4.6 2.1 1.6 4.7-4.7-1.6L12 21.8l-2.1-4.6-4.7 1.6 1.6-4.7L2.2 12l4.6-2.1-1.6-4.7 4.7 1.6z',
  fire: 'M12 2.6c3.4 4.2 5.4 6.4 5.4 9.3a5.4 5.4 0 0 1-10.8 0c0-2.9 2-5.1 5.4-9.3zM12 17.6a2.2 2.2 0 0 0 2.2-2.2c0-1.2-.8-2.2-2.2-3.6-1.4 1.4-2.2 2.4-2.2 3.6a2.2 2.2 0 0 0 2.2 2.2z',
  smoke: 'M12 4.6a3.2 3.2 0 1 1 0 6.4 3.2 3.2 0 0 1 0-6.4zM5.4 20.4c0-3.6 2.9-6 6.6-6s6.6 2.4 6.6 6z',
  push: 'M12 4.6a3.2 3.2 0 1 1 0 6.4 3.2 3.2 0 0 1 0-6.4zM5.4 20.4c0-3.6 2.9-6 6.6-6s6.6 2.4 6.6 6zM3 7.4h5.2M6.6 5.6 4.4 7.4l2.2 1.8M21 7.4h-5.2M17.4 5.6l2.2 1.8-2.2 1.8',
  inside: 'M12 4.6a3.2 3.2 0 1 1 0 6.4 3.2 3.2 0 0 1 0-6.4zM5.4 20.4c0-3.6 2.9-6 6.6-6s6.6 2.4 6.6 6z',
};
const UTIL_VICTIM_COLOR = {blind:'#c8911c', he:'#6656c4', fire:'#c24a2e',
                           smoke:'#3f5d75', push:'#3f5d75', inside:'#3f5d75'};
const UTIL_VICTIM_SIZE = 2.4;         // 被影响标志的外框尺寸（0-100 图坐标），仍比道具图标小一圈
const UTIL_REVEAL_MS = 1700;          // 与路径动画（1.6 秒）对齐
const heatMapName = name => (name||'').replace(/^de_/,'').toUpperCase();

function heatColor(kind) { return kind === 'k' ? '#218668' : '#c05767'; }

// 分层地图（nuke）上下层在俯视图上会重叠，只给「上层 / 下层」两个选项，默认样本多的那层。
function heatLayer(block) {
  const layers=block.layers||[];
  if (layers.length<2) return layers[0] || 'all';
  if (layers.includes(heatPick.layer)) return heatPick.layer;
  const counts=block.layer_counts||{};
  const picked=layers.slice().sort((a,b)=>(counts[b]||0)-(counts[a]||0))[0];
  heatPick.layer=picked;
  return picked;
}

// 按阵营与层筛出点位（先不按击杀/死亡分），次数与圆点都基于同一份数据，避免标题和图上对不上。
function heatFiltered(block, side, layer) {
  const code=HEAT_LAYER_CODE[layer]||'a';
  return (block.points||[]).filter(p=>(side==='all'||p.s===side)&&(code==='a'||p.l===code));
}

function heatPointsHtml(points, kinds) {
  const visible=points.filter(p=>kinds.includes(p.k));
  const radius=visible.length>400?0.57:visible.length>150?0.76:0.95;
  return visible.map(p=>{
    return `<circle cx="${(p.x*100).toFixed(2)}" cy="${(p.y*100).toFixed(2)}" r="${radius}" fill="${heatColor(p.k)}"
      fill-opacity=".85" stroke="#fff" stroke-opacity=".35" stroke-width=".22"></circle>`;
  }).join('');
}

// 编号点画在同一个 SVG 里（CSP 不允许内联 style，所以不用 HTML 定位）。
// 只在明细里选中时画一个：默认不画，避免编号圆挡住密集的精细点位。
function heatMarkersHtml(spots, selected) {
  const spot=spots[selected];
  if (!spot) return '';
  const x=(spot.x*100).toFixed(2), y=(spot.y*100).toFixed(2), color=heatColor(spot.kind[0]);
  return `<g class="heat-marker" transform="translate(${x} ${y})"><title>${h(spot.place_label||'高频点位')} · ${spot.count} 次</title>
    <g class="heat-pin">
      <circle r="13" fill="${color}" fill-opacity=".24" stroke="${color}" stroke-width="1"></circle>
      <circle r="10" fill="${spot.kind==='kill'?'#1e7e62':'#b44e60'}" stroke="#fff" stroke-width="1.5"></circle>
      <text font-size="12" font-weight="700" text-anchor="middle" dominant-baseline="central" fill="#fff">${selected+1}</text>
    </g></g>`;
}

// 外层随地图坐标移动，内层抵消 viewBox 缩放，让选中编号在不同宽度下都能读清。
function fitHeatMarker(root=document) {
  const pin=root.querySelector('.heat-pin');
  const scale=pin?.ownerSVGElement.getScreenCTM()?.a;
  if (scale>0) pin.setAttribute('transform',`scale(${1/scale})`);
}

// 密集处给一圈柔光，单个点仍然是很小很精确的点。
function heatGlowHtml(spots) {
  return spots.map(spot=>{
    const r=Math.min(7, 2.2 + Math.sqrt(spot.count) * 1.4);
    return `<circle cx="${(spot.x*100).toFixed(2)}" cy="${(spot.y*100).toFixed(2)}" r="${r.toFixed(2)}"
      fill="${heatColor(spot.kind[0])}" fill-opacity=".3" filter="url(#heatGlow)"></circle>`;
  }).join('');
}

function heatSpots(block, side, kind, layer) {
  const list=[];
  for (const k of (kind==='all'?['kill','death']:[kind])) {
    const byLayer=((block.spots||{})[k]||{})[layer]||{};
    const rows=byLayer[side]||[];
    for (const spot of rows) list.push({...spot, kind:k});
  }
  return list.sort((a,b)=>b.count-a.count);
}

// 地图条：击杀死亡与道具都按地图组织，这里取并集，切视图时地图位置不跳。
function heatMapInfo(p) {
  const heat=((p.heat||{}).maps)||[], own=((p.utility||{}).maps)||[];
  const squad=utilitySquad(p)?.data?.maps||[];
  const by=name=>({map_name:name, heat:heat.find(b=>b.map_name===name)||null,
                   self:own.find(b=>b.map_name===name)||null, squad:squad.find(b=>b.map_name===name)||null});
  const maps=[...heat, ...own, ...squad].map(block=>block.map_name);
  return [...new Set([...maps,...(p.utility?.squad_maps||[])])].map(by);
}

const utilityIndexVersion = index => JSON.stringify(Object.entries(index?.match_revisions||{}).sort());
const squadVersion = player => player?.utility?.match_revisions?utilityIndexVersion(player.utility)
  :JSON.stringify((player?.matches||[]).map(match=>match.id).sort());

function utilitySquad(player) {
  const state=utilitySquads.get(player?.steamid);
  return state?.version===squadVersion(player)?state:null;
}

function heatStripHtml(infos, current) {
  return infos.map(info=>{
    const image=knownMaps.has(info.map_name)?`<img src="/static/maps/${h(info.map_name)}.png" alt="" loading="lazy" draggable="false">`:'';
    return `<button type="button" class="heat-thumb${info.map_name===current?' on':''}" data-heat-map="${h(info.map_name)}"
        aria-pressed="${info.map_name===current}" aria-controls="heat-body">${image}
        <i>${h(info.map_name.replace(/^de_/,'').toUpperCase())}</i>
      </button>`;
  }).join('');
}

// 筛选按钮：视图 / 范围（道具）/ 类型 / 阵营 / 层。组内间距小、组间间距大，靠留白分组。
function heatBarHtml(info) {
  const view=heatPick.view||'spots';
  const group=(label,pills)=>`<div class="heat-filter" role="group" aria-label="${label}"><span aria-hidden="true">${label}</span><div class="segmented pills">${pills}</div></div>`;
  const pill=(key,value,current,text,title)=>`<button type="button" class="seg ${value===current?'on':''}" ${key}="${value}"
    aria-pressed="${value===current}"${title?` title="${h(title)}"`:''}>${text}</button>`;
  const layers=heatLayerChoices(info);
  return `<div class="heat-bar">
      ${group('视图', HEAT_VIEWS.map(v=>pill('data-heat-view',v.id,view,v.label)).join(''))}
      ${view==='utility'?group('范围', UTIL_SCOPES.map(s=>pill('data-utility-scope',s.id,utilityPick.scope,s.label)).join('')):''}
      ${view==='utility'
        ? group('道具', UTIL_KINDS.map(k=>pill('data-utility-kind',k.id,utilityPick.kind,k.label)).join(''))
        : group('点位', HEAT_KINDS.map(k=>pill('data-heat-kind',k.id,heatPick.kind,k.label)).join(''))}
      ${group('阵营', HEAT_SIDES.map(s=>pill('data-heat-side',s.id,heatPick.side,s.label)).join(''))}
      ${layers.length>1?group('地图层', [['upper','上层'],['lower','下层']].map(([id,label])=>
        pill('data-heat-layer',id,heatPick.layer||'all',label)).join('')):''}
    </div>`;
}

/* 雷达图缩放：手机双指捏合、电脑滚轮与拖拽，配 + / − / 复位按钮。
   缩放改的是 SVG 的 viewBox（宽高同比变化，容器高度不跳），每个「地图 + 视图 + 图层」各记一份位置。 */
const HEAT_ZOOM_MAX = 6;
const heatZoomState = new Map();
const heatGesture = {svg:null, pointers:new Map(), pinch:null, moved:false};

const clampNum = (value, low, high) => Math.min(Math.max(value, low), high);
const heatViewBoxList = text => String(text||'').trim().split(/[\s,]+/).filter(Boolean).map(Number);
const heatViewBoxText = box => box.map(value=>Number(value).toFixed(2)).join(' ');
const heatZoomKey = (info, layer) => `${info.map_name}|${heatPick.view}|${layer||'all'}`;

// 屏幕坐标 ↔ 图坐标（0-100）：SVG 按 preserveAspectRatio 等比缩放，这里把换算集中在一处。
function heatScreenPoint(svg, clientX, clientY, view) {
  const box=view||heatViewBoxList(svg.getAttribute('viewBox'));
  const rect=svg.getBoundingClientRect();
  const scale=Math.min(rect.width/box[2], rect.height/box[3])||1;
  return {x: box[0]+(clientX-rect.left-(rect.width-box[2]*scale)/2)/scale,
          y: box[1]+(clientY-rect.top-(rect.height-box[3]*scale)/2)/scale};
}

// 新 viewBox 的原点：让图上的 anchor 正好落在 (clientX, clientY) 这个屏幕点上。
function heatViewOrigin(svg, anchor, clientX, clientY, wide, high) {
  const rect=svg.getBoundingClientRect();
  const scale=Math.min(rect.width/wide, rect.height/high)||1;
  return [anchor.x-(clientX-rect.left-(rect.width-wide*scale)/2)/scale,
          anchor.y-(clientY-rect.top-(rect.height-high*scale)/2)/scale];
}

function heatZoomApply(svg, state) {
  const base=heatViewBoxList(svg.dataset.heatBase);
  if (!base.length||base.some(value=>!Number.isFinite(value))) return;
  const k=clampNum(state.k, 1, HEAT_ZOOM_MAX);
  const wide=base[2]/k, high=base[3]/k;
  const x=clampNum(state.x, base[0], base[0]+base[2]-wide);
  const y=clampNum(state.y, base[1], base[1]+base[3]-high);
  const previousWidth=svg.viewBox.baseVal.width;
  svg.setAttribute('viewBox', heatViewBoxText([x, y, wide, high]));
  if (svg.viewBox.baseVal.width!==previousWidth) fitHeatMarker(svg);
  if (svg.dataset.heatKey) heatZoomState.set(svg.dataset.heatKey, {k: base[2]/wide, x, y});
  const figure=svg.closest('.heat-map');
  const zoomed=wide<base[2]-1e-6;
  if (figure) {
    figure.dataset.zoomed=zoomed?'1':'0';
    const reset=figure.querySelector('[data-heat-zoom="reset"]');
    if (reset) reset.classList.toggle('hidden', !zoomed);
  }
}

// factor>1 放大：以 (clientX, clientY) 为锚点；不传坐标就按图中心缩放。
function heatZoomBy(svg, factor, clientX, clientY) {
  if (!svg) return;
  const base=heatViewBoxList(svg.dataset.heatBase), view=heatViewBoxList(svg.getAttribute('viewBox'));
  if (!base.length||!view.length||view.some(value=>!Number.isFinite(value))) return;
  const rect=svg.getBoundingClientRect();
  const x0=clientX==null?rect.left+rect.width/2:clientX;
  const y0=clientY==null?rect.top+rect.height/2:clientY;
  const anchor=heatScreenPoint(svg, x0, y0, view);
  const k=clampNum((base[2]/view[2])*factor, 1, HEAT_ZOOM_MAX);
  const wide=base[2]/k, high=base[3]/k;
  const [x, y]=heatViewOrigin(svg, anchor, x0, y0, wide, high);
  heatZoomApply(svg, {k, x, y});
}

function heatZoomReset(svg) {
  if (!svg) return;
  if (svg.dataset.heatKey) heatZoomState.delete(svg.dataset.heatKey);
  const base=heatViewBoxList(svg.dataset.heatBase);
  if (base.length) heatZoomApply(svg, {k:1, x:base[0], y:base[1]});
}

function heatPinchStart() {
  const points=[...heatGesture.pointers.values()];
  const svg=heatGesture.svg;
  if (points.length<2||!svg) { heatGesture.pinch=null; return; }
  const view=heatViewBoxList(svg.getAttribute('viewBox')), base=heatViewBoxList(svg.dataset.heatBase);
  if (!view.length||!base.length) { heatGesture.pinch=null; return; }
  const mid=[(points[0].x+points[1].x)/2, (points[0].y+points[1].y)/2];
  heatGesture.pinch={k0:base[2]/view[2], d0:Math.max(1, Math.hypot(points[0].x-points[1].x, points[0].y-points[1].y)),
                     anchor:heatScreenPoint(svg, mid[0], mid[1], view)};
}

function heatGestureEnd(pointerId) {
  heatGesture.pointers.delete(pointerId);
  if (heatGesture.pointers.size<2) heatGesture.pinch=null;
  if (!heatGesture.pointers.size) heatGesture.svg=null;
}

document.addEventListener('pointerdown', event=>{
  const svg=event.target.closest ? event.target.closest('.heat-overlay') : null;
  if (!heatGesture.pointers.size) heatGesture.moved=false;
  if (!svg||(event.pointerType==='mouse'&&event.button!==0)) return;
  if (heatGesture.svg&&heatGesture.svg!==svg) { heatGesture.pointers.clear(); heatGesture.pinch=null; }
  heatGesture.svg=svg;
  heatGesture.pointers.set(event.pointerId, {x:event.clientX, y:event.clientY});
  if (heatGesture.pointers.size===1) heatGesture.moved=false;
  if (heatGesture.pointers.size===2) heatPinchStart();
});

document.addEventListener('pointermove', event=>{
  const svg=heatGesture.svg, previous=heatGesture.pointers.get(event.pointerId);
  if (!svg||!previous) return;
  heatGesture.pointers.set(event.pointerId, {x:event.clientX, y:event.clientY});
  const base=heatViewBoxList(svg.dataset.heatBase), view=heatViewBoxList(svg.getAttribute('viewBox'));
  if (!base.length||!view.length) return;
  if (heatGesture.pointers.size>=2) {                        // 双指：捏合缩放 + 跟着两指中点平移
    if (!heatGesture.pinch) heatPinchStart();
    const pinch=heatGesture.pinch;
    if (!pinch) return;
    const points=[...heatGesture.pointers.values()];
    const mid=[(points[0].x+points[1].x)/2, (points[0].y+points[1].y)/2];
    const distance=Math.max(1, Math.hypot(points[0].x-points[1].x, points[0].y-points[1].y));
    const k=clampNum(pinch.k0*distance/pinch.d0, 1, HEAT_ZOOM_MAX);
    const wide=base[2]/k, high=base[3]/k;
    const [x, y]=heatViewOrigin(svg, pinch.anchor, mid[0], mid[1], wide, high);
    heatZoomApply(svg, {k, x, y});
  } else {                                                   // 单指 / 左键拖动：只在放大后平移
    const k0=base[2]/view[2];
    if (k0<=1.001) return;
    const rect=svg.getBoundingClientRect();
    const scale=Math.min(rect.width/view[2], rect.height/view[3])||1;
    heatZoomApply(svg, {k:k0, x:view[0]-(event.clientX-previous.x)/scale, y:view[1]-(event.clientY-previous.y)/scale});
  }
  heatGesture.moved=true;
  if (event.cancelable) event.preventDefault();
});

document.addEventListener('pointerup', event=>{ if (heatGesture.pointers.has(event.pointerId)) heatGestureEnd(event.pointerId); });
document.addEventListener('pointercancel', event=>{ if (heatGesture.pointers.has(event.pointerId)) heatGestureEnd(event.pointerId); });
// 拖过地图之后不要顺手选中下面的图标。
document.addEventListener('click', event=>{
  if (!heatGesture.moved) return;
  heatGesture.moved=false;
  if (!event.detail||!event.target.closest?.('.heat-overlay')) return;
  event.stopPropagation();
  event.preventDefault();
}, true);

// 按住 Ctrl / ⌘ 缩放地图，普通滚轮继续翻页。
document.addEventListener('wheel', event=>{
  const svg=event.target.closest ? event.target.closest('.heat-overlay') : null;
  if (!svg||(!event.ctrlKey&&!event.metaKey)) return;
  const step=event.deltaMode===1?0.06:(event.deltaMode===2?0.6:0.0016);
  heatZoomBy(svg, Math.exp(-event.deltaY*step), event.clientX, event.clientY);
  if (event.cancelable) event.preventDefault();
}, {passive:false});

// 雷达图：两种视图共用同一张底图与裁剪框，只有叠加层不同。
function heatMapFigureHtml(info, block, layer, inner) {
  const crop=((block||{}).crops||{})[layer==='lower'?'lower':'main']||[0,0,1,1];
  const base=[crop[0]*100, crop[1]*100, (crop[2]-crop[0])*100, (crop[3]-crop[1])*100];
  const key=heatZoomKey(info, layer);
  const saved=heatZoomState.get(key);
  const k=saved?clampNum(saved.k, 1, HEAT_ZOOM_MAX):1;
  const wide=base[2]/k, high=base[3]/k;
  const view=[saved?clampNum(saved.x, base[0], base[0]+base[2]-wide):base[0],
              saved?clampNum(saved.y, base[1], base[1]+base[3]-high):base[1], wide, high];
  const image=((block||{}).images||{})[layer]||(block||{}).image||`/static/maps/heat/${info.map_name}.webp`;
  const zoomed=view[2]<base[2]-1e-6;
  return `<figure class="heat-map" data-zoomed="${zoomed?'1':'0'}">
      <div class="heat-tools">
        <div class="heat-zoom" role="group" aria-label="地图缩放">
          <button type="button" class="heat-zoom-btn" data-heat-zoom="out" title="缩小" aria-label="缩小">−</button>
          <button type="button" class="heat-zoom-btn" data-heat-zoom="in" title="放大" aria-label="放大">＋</button>
          <button type="button" class="heat-zoom-btn heat-zoom-reset${zoomed?'':' hidden'}" data-heat-zoom="reset"
            title="复位到整张图" aria-label="复位到整张图">复位</button>
        </div>
      </div>
      <div class="heat-canvas" data-layer="${h(layer)}">
        <svg class="heat-overlay" viewBox="${heatViewBoxText(view)}" data-heat-base="${heatViewBoxText(base)}"
          data-heat-key="${h(key)}" preserveAspectRatio="xMidYMid meet" role="img"
          aria-label="${h(heatMapName(info.map_name))} 点位图">
          <defs><filter id="heatGlow" x="-60%" y="-60%" width="220%" height="220%"><feGaussianBlur stdDeviation="1.6"></feGaussianBlur></filter></defs>
          ${(document.body?.dataset.heatImages||'').split(' ').includes(image)
            ? `<image href="${h(image)}" x="0" y="0" width="100" height="100" preserveAspectRatio="xMidYMid meet"></image>`
            : `<defs><pattern id="position-grid" patternUnits="userSpaceOnUse" width="10" height="10"><path d="M0 10V0H10" fill="none" stroke="#a1b7c6" stroke-width=".18"/></pattern></defs>
               <rect width="100" height="100" fill="url(#position-grid)"/><text x="2" y="5" fill="#516b7f" font-size="2.8">地图坐标 · 无底图</text>`}
          ${inner}
        </svg>
      </div>
    </figure>`;
}

function spotsPanelHtml(info) {
  const block=info.heat;
  if (!block) return `<div class="heat-panel empty"><p class="heat-empty">暂无点位</p></div>`;
  const side=heatPick.side, kind=heatPick.kind;
  const layer=heatLayer(block);
  const points=heatFiltered(block, side, layer);
  const kinds=kind==='all'?['k','d']:[HEAT_KIND_CODE[kind]];
  const killCount=points.filter(p=>p.k==='k').length;
  const deathCount=points.filter(p=>p.k==='d').length;
  const spots=heatSpots(block, side, kind, layer);
  const counts=[];
  if (kind==='kill'||kind==='all') counts.push(`击杀 ${killCount}`);
  if (kind==='death'||kind==='all') counts.push(`死亡 ${deathCount}`);
  const inner=`<g class="heat-glow-layer">${heatGlowHtml(spots)}</g>
        <g class="heat-dot-layer">${heatPointsHtml(points, kinds)}</g>
        <g class="heat-marker-layer">${heatMarkersHtml(spots, heatSpot)}</g>`;
  return `<div class="heat-panel">
    ${heatMapFigureHtml(info, block, layer, inner)}
    <div class="heat-side">
      <div class="heat-summary"><b>${counts.join(' · ')||'暂无点位'}</b></div>
      ${spots.length?`<details class="heat-details" data-key="heat-spots"><summary>高频点位明细
        <small>${spots.length} 处</small></summary>
        <ol class="heat-list">${spots.map((spot,index)=>
        `<li><button type="button" class="heat-spot${heatSpot===index?' on':''}" data-heat-spot="${index}" title="在图上标出第 ${index+1} 处"
          aria-pressed="${heatSpot===index}"><span class="heat-index ${spot.kind}">${index+1}</span>
        <span class="heat-where">${h(spot.place_label||'未知区域')}<i>${spot.kind==='kill'?'击杀':'死亡'}</i></span>
        <b class="num">${spot.count} 次</b></button></li>`).join('')}</ol></details>`
        :'<p class="heat-empty">暂无点位</p>'}
    </div>
  </div>`;
}

// 道具视图：按类型 / 阵营 / 层筛出达标的道具；图标可点，点中后画起点→落点的动态路径。
function utilityLayer(block) {
  const info=currentHeatInfo();
  const choices=info?heatLayerChoices(info):(block.layers||[]).filter(id=>id&&id!=='all');
  const current=heatPick.layer&&heatPick.layer!=='all'?heatPick.layer:null;
  if (current&&choices.includes(current)) return current; // 用户选的层优先：这层没数据也照显示（面板会写「没有达标道具」）
  const layers=(block.layers||[]).filter(id=>id&&id!=='all');
  if (!layers.length) return 'all';                       // 不分层的地图：整张图一起看
  if (layers.length<2) { heatPick.layer=layers[0]; return layers[0]; }
  const counts=block.layer_counts||{};
  const picked=layers.slice().sort((a,b)=>(counts[b]||0)-(counts[a]||0))[0];
  heatPick.layer=picked;
  return picked;
}

// 这张图能切哪些层：当前范围的层并上地图本身的层——nuke 上层有数据、下层没有时也要能点过去看个明白。
function heatLayerChoices(info) {
  const scope=heatPick.view==='utility'?utilityBlockNow():info.heat;
  if (!scope) return (((info.heat||{}).layers)||[]);
  return [...new Set([...(scope.layers||[]), ...(((info.heat||{}).layers)||[])])].filter(id=>id&&id!=='all');
}

function utilityEntries(block, layer) {
  const side=heatPick.side, kind=utilityPick.kind;
  const points=(block.points||[]).filter(p=>(kind==='all'||p.k===kind)&&(side==='all'||p.s===side)
    &&(layer==='all'||p.l===layer));
  return points.sort((a,b)=>(a.m-b.m)||(a.r-b.r)||((UTIL_ORDER[a.k]??9)-(UTIL_ORDER[b.k]??9)));
}

function utilityBlockNow() {
  const info=currentHeatInfo();
  if (!info) return null;
  return utilityPick.scope==='all'?info.squad:info.self;
}

function utilityEntriesNow() {
  const block=utilityBlockNow();
  return block?utilityEntries(block, utilityLayer(block)):[];
}

const utilityPathKey = point => `${point.h||''}:${point.i}`;
const utilityMatchId = point => ((utilityBlockNow()||{}).match_ids||[])[point.m]||null;
function utilityPathVersion(point) {
  const player=currentPayloadPlayer();
  const index=utilityPick.scope==='all'?utilitySquad(player)?.data:player?.utility;
  return index?.match_revisions?.[utilityMatchId(point)]??null;
}
function utilityTrackOf(point) {
  const track=utilityPaths.get(utilityMatchId(point));
  return track?.version===utilityPathVersion(point)?track:null;
}
const utilityPointKey = point => JSON.stringify([utilityMatchId(point),utilityPathKey(point),utilityPathVersion(point)]);
const utilityPathOf = point => (utilityTrackOf(point)||{}).paths?.[utilityPathKey(point)]||null;
const utilityAffectedOf = point => (utilityTrackOf(point)||{}).affected?.[utilityPathKey(point)]||null;

function utilityTitle(point) {
  const who=point.n?`${point.n} · `:'';
  return `${who}第 ${point.r} 回合 · ${UTIL_KIND_LABEL[point.k]||'道具'} · ${point.d}`;
}

const utilityGlyphPath = point => UTIL_GLYPH[point.k]||UTIL_GLYPH.smoke;

function utilityBadgeHtml(point) {
  return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"
    stroke-linejoin="round" aria-hidden="true"><path d="${utilityGlyphPath(point)}"></path></svg>`;
}

// 同一批落点越密，底图上的符号越小。放大时随 SVG 一起放大，明细和选中落点始终保留。
function utilityMarkersHtml(entries) {
  const radius=entries.length>400 ? 0.56 : entries.length>150 ? 0.86 : entries.length>60 ? 1.2 : 1.75;
  return entries.map((point,index)=>{
    const x=(point.x*100).toFixed(2), y=(point.y*100).toFixed(2);
    const on=utilitySpot===index, r=on?1.75:radius, scale=(r*1.3/24).toFixed(4);
  return `<g class="util-marker${on?' on':''}" data-util-index="${index}">
      <title>${h(utilityTitle(point))}</title>
      <circle class="util-hit" cx="${x}" cy="${y}" r="${(r+0.85).toFixed(2)}" fill="transparent"></circle>
      <circle class="util-dot" cx="${x}" cy="${y}" r="${r.toFixed(2)}" fill="${UTIL_COLOR[point.k]||'#5c7a92'}" fill-opacity=".92"
        stroke="#fff" stroke-opacity=".85" stroke-width=".26"></circle>
      <g transform="translate(${x} ${y}) scale(${scale}) translate(-12 -12)" fill="none" stroke="#fff" stroke-width="2.3"
        stroke-linecap="round" stroke-linejoin="round"><path d="${utilityGlyphPath(point)}"></path></g></g>`;
  }).join('');
}

// 路径末端补到落点：轨迹的最后一个采样点有时停在半路（0.5 秒的采样间隔、贴地滚动），
// 补一小段到落点中心，线才算真的连到点上。落点图标画在路径之上，所以不会反过来压住图标。
function pathToLanding(points, cx, cy) {
  const pts=points.map(([x,y])=>[x,y]);
  if (!Number.isFinite(cx)||!Number.isFinite(cy)) return pts;
  const last=pts[pts.length-1];
  if (Math.hypot(last[0]-cx, last[1]-cy)>0.004) pts.push([cx, cy]);
  return pts;
}

// 路径：一条彩色线从起点描到落点（pathLength 把节奏归一化，线自己长出来表达方向）。
// 起点是一个实心小点，只比路径粗一点；落点上没有白点，图标由上层单独画。
function utilityPathHtml(point, path, animate) {
  if (!point||!path||path.length<2) return '';
  const color=UTIL_COLOR[point.k]||'#5c7a92';
  const d=pathToLanding(path, Number(point.x), Number(point.y))
    .map(([x,y],index)=>`${index?'L':'M'}${(x*100).toFixed(2)} ${(y*100).toFixed(2)}`).join(' ');
  const start=path[0];
  const sx=(start[0]*100).toFixed(2), sy=(start[1]*100).toFixed(2);
  return `<g class="util-track">
    <path class="util-path${animate?' animate':''}" d="${d}" pathLength="100" fill="none" stroke="${color}" stroke-width=".7"
      stroke-linecap="round" stroke-linejoin="round"></path>
    <circle class="util-start" cx="${sx}" cy="${sy}" r=".55" fill="${color}"><title>投掷点</title></circle>
  </g>`;
}

// 被影响的敌人：白圈小徽章 + 效果图标；烟相关的三种情况共用人影图标，靠小字说明区分。
function utilityVictimText(item) {
  const value=number(item.v,1);
  if (item.k==='blind') return `被闪 ${value} 秒`;
  if (item.k==='he') return `被炸 ${number(item.v,0)} 点`;
  if (item.k==='fire') return `被烧 ${number(item.v,0)} 点`;
  if (item.k==='push') return '在烟前折返';
  if (item.k==='inside') return `在烟内累计 ${value} 秒`;
  return `被烟挡住视线 ${value} 秒`;
}

// 选中说明里的被影响清单：同类合并，把每人的数值带上（图上不再做悬停说明）。
function utilityVictimSummary(items) {
  const order=['blind','he','fire','push','smoke','inside'];
  const groups=new Map();
  for (const item of items) groups.set(item.k,[...(groups.get(item.k)||[]), item.v]);
  const text=(name,values,unit)=>`${name} ${values.map(value=>number(value,1)).join('／')}${unit}`;
  return order.filter(kind=>groups.has(kind)).map(kind=>{
    const values=groups.get(kind);
    if (kind==='push') return '在烟前折返';
    if (kind==='blind') return text('被闪',values,' 秒');
    if (kind==='he') return text('被炸',values.map(value=>Math.round(value)),' 点');
    if (kind==='fire') return text('被烧',values.map(value=>Math.round(value)),' 点');
    if (kind==='inside') return text('在烟内累计',values,' 秒');
    return text('被挡住视线',values,' 秒');
  }).join(' · ');
}

// 被影响的敌人：只画符号本身（没有圆形底、没有边框），白描边打底保证任何底图上都看得清。
function utilityAffectedHtml(items, layer) {
  if (!utilityAffectedShown||!items||!items.length) return '';
  return items.filter(item=>layer==='all'||!item.l||item.l===layer).map(item=>{
    const x=(item.x*100).toFixed(2), y=(item.y*100).toFixed(2);
    const glyph=UTIL_VICTIM_GLYPH[item.k]||UTIL_VICTIM_GLYPH.smoke;
    const scale=(UTIL_VICTIM_SIZE/24).toFixed(4);
    return `<g class="util-victim k-${h(item.k)}">
      <title>${h(utilityVictimText(item))}</title>
      <g transform="translate(${x} ${y}) scale(${scale}) translate(-12 -12)" fill="none" stroke-linecap="round"
        stroke-linejoin="round">
        <path class="util-victim-key" d="${glyph}"></path>
        <path class="util-victim-mark" d="${glyph}" stroke="${UTIL_VICTIM_COLOR[item.k]||UTIL_VICTIM_COLOR.smoke}"></path></g></g>`;
  }).join('');
}

// 选中说明里补一句被影响的敌人：有就报人数，没有就说清楚是哪种情况。
function utilityVictimNote(point, layer='all') {
  if (!utilityAffectedShown||!point) return '';
  const items=utilityAffectedOf(point);
  if (items===null) return '';
  if (!items.length) return '';
  const visible=items.filter(item=>layer==='all'||!item.l||item.l===layer);
  return visible.length?`<em class="util-victims">${h(utilityVictimSummary(visible))}</em>`:'';
}

function utilityFocusHtml(point, layer) {
  if (!point) return '';
  const track=utilityTrackOf(point);
  const notice=track?.pending?'正在读取路径…':track?.error?'路径读取失败。'
    :track&&!utilityPathOf(point)?'暂无路径':'';
  return `<span class="util-focus-kind k-${h(point.k)}">${h(UTIL_KIND_LABEL[point.k]||'道具')}</span>
    <b>${h(point.d)}</b><i>${point.n?h(point.n)+' · ':''}第 ${point.r} 回合</i>
    ${notice?`<em>${notice}</em>`:''}${utilityVictimNote(point, layer)}`;
}

function utilityListHtml(entries, matches) {
  return entries.map((point,index)=>{
    const match=matches.get(utilityMatchId(point));
    const date=match?matchDate(match)?.split(' ')[0]:'';
    return `<li><button type="button" class="util-item${utilitySpot===index?' on':''}" data-util-index="${index}"
      aria-pressed="${utilitySpot===index}" title="${h(utilityTitle(point))}">
      <span class="util-badge k-${h(point.k)}">${utilityBadgeHtml(point)}</span>
      <span class="util-text"><b>${h(point.d)}</b><i>${point.n?`<span>${h(point.n)}</span>`:''}<span>第 ${point.r} 回合${utilityPick.kind==='all'?' · '+h(UTIL_KIND_LABEL[point.k]||''):''}</span>${date?`<time>${h(date)}</time>`:''}</i></span>
      <span class="util-play" aria-hidden="true"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5.5 19 12 8 18.5z"></path></svg></span>
    </button></li>`;
  }).join('');
}

function utilityPanelHtml(info) {
  const block=utilityBlockNow();
  if (!block) {
    const squad=utilityPick.scope==='all'?utilitySquad(currentPayloadPlayer()):null;
    const waiting=utilityPick.scope==='all'&&(!squad||squad.pending);
    const text=waiting?'正在读取全队道具…':squad?.error?'全队道具读取失败':'暂无道具';
    return `<div class="heat-panel empty"><p class="heat-empty" role="status">${text}</p>
      ${squad?.error?'<button type="button" class="ghost" data-utility-scope="all">重新加载</button>':''}</div>`;
  }
  const layer=utilityLayer(block);
  const entries=utilityEntries(block, layer);
  const player=currentPayloadPlayer()||{};
  const matches=new Map((player.matches||[]).map(m=>[m.id,m]));
  const counts=UTIL_KINDS.filter(item=>item.id!=='all').map(item=>[item.label, entries.filter(p=>p.k===item.id).length])
    .filter(([,count])=>count>0).map(([label,count])=>`<span class="util-count">${label} ${count}</span>`);
  const selected=entries[utilitySpot];
  // 三层顺序：图标（选中后其他变淡）→ 路径（画在图标之上，密集处也看得清从哪飞到哪）→ 被影响的敌人。
  // 被影响的人画在最上面且不接收鼠标：图标清晰，也不会挡住下面图标的点击（说明写在选中那一条里）。
  const inner=`<g class="util-marker-layer${selected?' dim':''}">${utilityMarkersHtml(entries)}</g>
        <g class="util-path-layer">${selected?utilityPathHtml(selected, utilityPathOf(selected), false):''}</g>
        <g class="util-affected-layer">${selected?utilityAffectedHtml(utilityAffectedOf(selected), layer):''}</g>`;
  return `<div class="heat-panel utility">
    ${heatMapFigureHtml(info, block, layer, inner)}
    <div class="heat-side">
      <div class="heat-summary"><b>${counts.join(' · ')||'暂无道具'}</b></div>
      ${selected?`<div class="util-focus" role="status">${utilityFocusHtml(selected, layer)}</div>`:''}
      ${entries.length?`<details class="heat-details util-details" data-key="utility-items"><summary>道具明细
          <small>${entries.length} 个</small></summary>
        <ol class="util-list">${utilityListHtml(entries, matches)}</ol></details>`
        :'<p class="heat-empty">暂无道具</p>'}
    </div>
  </div>`;
}

function heatPanelHtml(info) {
  const view=heatPick.view||'spots';
  // 先把当前层定下来再画筛选条：不然首屏的「上层 / 下层」按钮不会高亮（层是渲染面板时才挑的）。
  if (view==='utility') { const block=utilityBlockNow(); if (block) utilityLayer(block); }
  else if (info.heat) heatLayer(info.heat);
  return `${heatBarHtml(info)}${view==='utility'?utilityPanelHtml(info):spotsPanelHtml(info)}`;
}

function currentPayloadPlayer() {
  if (!Array.isArray(lastPayload)) return null;
  const sid=((location.hash||'').slice(2).split('/')[1])||'';
  return lastPayload.find(item=>item.steamid===sid || (item.aliases||[]).includes(sid))||null;
}

function currentHeatInfo() {
  const player=currentPayloadPlayer();
  if (!player) return null;
  const infos=heatMapInfo(player);
  return infos.find(info=>info.map_name===heatPick.map)||infos[0]||null;
}

function heatmapCard(p) {
  const infos=heatMapInfo(p);
  if (!infos.length) return '';
  if (!heatPick.map && !infos.some(info=>info.heat)) heatPick.view='utility';
  if (heatPick.view==='utility' && utilityPick.scope==='all' && !utilitySquad(p)) {
    loadUtilityAll(p);                       // 名单内全部：进页面就按需取一次，取回后前端缓存
  }
  const current=infos.find(info=>info.map_name===heatPick.map)||infos[0];
  heatPick.map=current.map_name;
  if (utilitySpot!==null) {
    const selected=utilityEntriesNow()[utilitySpot];
    if (!selected||utilityPointKey(selected)!==utilitySpotKey) hideUtilitySpot();
  }
  const nameplate=nameplateMarkup(p);
  return `<section class="card totals heat${nameplate?' has-nameplate':''}" id="heat-card" tabindex="-1">${nameplate}
    <div class="section-label growth-heading"><h2>地图热点</h2></div>
    <div class="heat-strip" id="heat-strip" role="group" aria-label="选择地图">${heatStripHtml(infos, current.map_name)}</div>
    <div id="heat-body">${heatPanelHtml(current)}</div>
  </section>`;
}

function pickHeat(infos, key, value) {
  heatSpot=null;                                           // 换筛选条件后原来选中的编号不再对应
  hideUtilitySpot();
  if (key==='map') heatPick.map=value;
  if (key==='view') heatPick.view=value;
  if (key==='side') heatPick.side=value;
  if (key==='kind') heatPick.kind=value;
  if (key==='layer') heatPick.layer=value;
  const card=document.getElementById('heat-card');
  if (!card) return;
  const info=infos.find(row=>row.map_name===heatPick.map)||infos[0];
  if (!info) return;
  heatPick.map=info.map_name;
  if (key==='map'||key==='view') {
    heatPick.layer='all';                                  // 换地图 / 换视图后层由 heatLayer / utilityLayer 重新挑
    for (const button of card.querySelectorAll('.heat-thumb')) {
      const on=button.dataset.heatMap===heatPick.map;
      button.classList.toggle('on',on);
      button.setAttribute('aria-pressed',String(on));
    }
  }
  if (key==='view'&&value==='utility'&&utilityPick.scope==='all') loadUtilityAll();
  showActiveThumb(card.querySelector('.heat-strip'));
  renderHeatBody(card,info);
}

// 换道具类型 / 范围：只重画卡片内容；「全队」第一次点开时才取数据。
function pickUtility(key, value) {
  hideUtilitySpot();
  if (key==='kind') utilityPick.kind=value;
  if (key==='scope') {
    utilityPick.scope=value;
    const player=currentPayloadPlayer();
    if (value==='all'&&player) loadUtilityAll(player);
  }
  refreshHeatCard();
}

// 只重画地图条与卡片内容，不动整页：切筛选时滚动位置和明细展开状态都保住。
function refreshHeatCard() {
  const card=document.getElementById('heat-card'), player=currentPayloadPlayer();
  if (!card||!player) return;
  const infos=heatMapInfo(player);
  const info=infos.find(row=>row.map_name===heatPick.map)||infos[0];
  if (!info) return;
  heatPick.map=info.map_name;
  const strip=card.querySelector('#heat-strip');
  if (strip) {
    const buttons=[...strip.querySelectorAll('[data-heat-map]')];
    if (buttons.length!==infos.length||buttons.some((button,i)=>button.dataset.heatMap!==infos[i].map_name)) {
      const focused=strip.contains(document.activeElement);
      strip.innerHTML=heatStripHtml(infos,heatPick.map);
      if (focused) strip.querySelector('.on')?.focus({preventScroll:true});
    }
  }
  showActiveThumb(card.querySelector('.heat-strip'));
  renderHeatBody(card,info);
  if (heatPick.view==='utility') paintUtility();
}

function renderHeatBody(card,info) {
  const body=card.querySelector('#heat-body');
  const opened=new Set([...body.querySelectorAll('details[open]')].map(details=>details.dataset.key));
  const active=body.contains(document.activeElement)?document.activeElement:null;
  const control=active?.getAttributeNames().find(name=>/^data-(heat|utility)-/.test(name));
  const value=control&&active.getAttribute(control);
  body.innerHTML=heatPanelHtml(info);
  fitHeatMarker(body);
  for (const details of body.querySelectorAll('details[data-key]')) details.open=opened.has(details.dataset.key);
  if (control) (body.querySelector(`[${control}="${CSS.escape(value)}"]`)||card).focus({preventScroll:true});
}

async function loadUtilityAll(player=currentPayloadPlayer()) {
  if (!player) return;
  const existing=utilitySquad(player);
  if (existing&&(existing.pending||existing.data)) return;
  const state={version:squadVersion(player),pending:true};
  utilitySquads.set(player.steamid,state);
  try {
    const data=await get(`/api/players/${encodeURIComponent(player.steamid)}/utility`);
    if (player.utility?.match_revisions&&utilityIndexVersion(data)!==state.version) state.error=true;
    else state.data=data;
  } catch(error) {
    state.error=true;
  }
  state.pending=false;
  if (heatPick.view==='utility'&&utilityPick.scope==='all'&&utilitySquad(currentPayloadPlayer())===state) refreshHeatCard();
}

// 只重画编号点与明细选中态，不整块重渲染：明细展开状态和滚动位置都保住。
function paintHeatMarkers() {
  const card=document.getElementById('heat-card');
  const block=heatBlockFromPayload();
  if (!card || !block) return;
  const spots=heatSpots(block, heatPick.side, heatPick.kind, heatLayer(block));
  const layer=card.querySelector('.heat-marker-layer');
  if (layer) {
    layer.innerHTML=heatMarkersHtml(spots, heatSpot);
    fitHeatMarker(layer);
  }
  for (const button of card.querySelectorAll('.heat-spot')) {
    const on=Number(button.dataset.heatSpot)===heatSpot;
    button.classList.toggle('on',on);
    button.setAttribute('aria-pressed',String(on));
  }
}

function heatBlockFromPayload() {
  const info=currentHeatInfo();
  return info?info.heat:null;
}

// 选中一条道具：图标、明细与路径一起变；路径按场次取一次，取回后缓存下来。
function pickUtilitySpot(index) {
  utilitySpot=(index==null||utilitySpot===index)?null:index;
  const point=utilityEntriesNow()[utilitySpot];
  utilitySpotKey=point?utilityPointKey(point):null;
  if (point) ensureUtilityPath(point);
  paintUtility(!!point&&!!utilityPathOf(point));
}

// 取消选中：路径、被影响敌人的标记与定时器一起收掉。
function hideUtilitySpot() {
  utilitySpot=null;
  utilitySpotKey=null;
  utilityAffectedShown=false;
  clearTimeout(utilityRevealTimer);
  utilityRevealTimer=null;
}

async function ensureUtilityPath(point) {
  const matchId=utilityMatchId(point);
  const cached=utilityTrackOf(point);
  if (!matchId||(cached&&!cached.error)) return;
  const state={version:utilityPathVersion(point),pending:true};
  utilityPaths.set(matchId,state);
  try {
    const data=await get(`/api/matches/${encodeURIComponent(matchId)}/utility`);
    if (state.version!==null&&data.revision!==state.version) state.error=true;
    else {
      state.paths=data.paths||{};
      state.affected=data.affected||{};
    }
  } catch(error) {
    state.error=true;
  }
  state.pending=false;
  const selected=utilityEntriesNow()[utilitySpot];
  if (selected&&utilityTrackOf(selected)===state) paintUtility(!!utilityPathOf(selected));
}

// 重画图标层、路径层、被影响敌人层、明细选中态与选中说明，不动其余 DOM（明细展开与滚动都保住）。
function paintUtility(animate=false) {
  const card=document.getElementById('heat-card');
  if (!card||heatPick.view!=='utility') return;
  const entries=utilityEntriesNow(), point=entries[utilitySpot];
  if (!point) { clearTimeout(utilityRevealTimer); utilityRevealTimer=null; utilityAffectedShown=false; }
  else if (animate) {
    // 路径动画（1.6 秒）走完再把被影响的敌人标出来，别抢在飞行之前露位置。
    clearTimeout(utilityRevealTimer);
    utilityRevealTimer=null;
    utilityAffectedShown=!motionAllowed();
    if (!utilityAffectedShown) utilityRevealTimer=setTimeout(()=>{
      utilityRevealTimer=null;
      utilityAffectedShown=true;
      paintUtility();
    },UTIL_REVEAL_MS);
  } else if (!utilityRevealTimer) utilityAffectedShown=true;
  const markers=card.querySelector('.util-marker-layer');
  if (markers) { markers.innerHTML=utilityMarkersHtml(entries); markers.classList.toggle('dim',!!point); }
  const paths=card.querySelector('.util-path-layer');
  if (paths) paths.innerHTML=point?utilityPathHtml(point, utilityPathOf(point), animate&&motionAllowed()):'';
  // 落点图标提到路径之上：轨迹再特殊也不会把落点压住。
  const chosen=point&&markers&&paths?markers.querySelector(`.util-marker[data-util-index="${utilitySpot}"]`):null;
  if (chosen) paths.appendChild(chosen);
  const victims=card.querySelector('.util-affected-layer');
  if (victims) victims.innerHTML=point&&utilityAffectedShown?utilityAffectedHtml(utilityAffectedOf(point),utilityLayer(utilityBlockNow())):'';
  for (const button of card.querySelectorAll('.util-item')) {
    const on=Number(button.dataset.utilIndex)===utilitySpot;
    button.classList.toggle('on',on);
    button.setAttribute('aria-pressed',String(on));
  }
  const side=card.querySelector('.heat-side'), focus=card.querySelector('.util-focus');
  if (point&&side&&!focus) side.querySelector('.heat-summary').insertAdjacentHTML('afterend',
    `<div class="util-focus" role="status">${utilityFocusHtml(point, utilityLayer(utilityBlockNow()))}</div>`);
  else if (focus&&point) focus.innerHTML=utilityFocusHtml(point, utilityLayer(utilityBlockNow()));
  else if (focus) focus.remove();
}

/* 跨场问题汇总：每打满 10 局由后台自动生成一次；默认收起，点开才看细节。 */
