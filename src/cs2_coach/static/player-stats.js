/* 个人趋势：逐场曲线、移动均值和比赛报告入口。 */
let trendMetric = 'rating';
let trendOrder = 0;

function trendMatchUrl(matchId, account) {
  return matchId && account ? `#/match/${encodeURIComponent(matchId)}/player/${encodeURIComponent(account)}` : '';
}

function trendReading(player,series,point) {
  if (!point) return '';
  const match=player.matches?.find(item=>item.id===point.match_id);
  const href=trendMatchUrl(point.match_id,match?.account_steamid);
  const tag=href?'a':'div';
  const when=match && matchDate(match);
  const label=match?.match?.map_name?mapName(match):'';
  return `<${tag} class="trend-match"${href?` id="trend-match-report" href="${h(href)}"`:''}>
    ${label?mapIcon(match):''}
    <span class="trend-game"><strong>${h(label)}<small>第 ${point.order} 场</small></strong>${when?`<time>${h(when)}</time>`:''}</span>
    ${matchTeams(match||{})?score(match):''}
    <span class="trend-stat"><b class="num ${statColor(trendMetric,point.value,player.totals)}">${trendMetric==='rating'?ratingNumber(point.value):number(point.value,2)}</b><small>${h(series.label)}</small></span>
    ${href?'<svg viewBox="0 0 20 20" aria-hidden="true"><path d="m7 4 6 6-6 6"/></svg>':''}
  </${tag}>`;
}

function trendAverage(series,order,windowSize) {
  const recent=series.points.slice(Math.max(0,order-windowSize),order).map(p=>p.value).filter(Number.isFinite);
  return recent.length?recent.reduce((sum,value)=>sum+value,0)/recent.length:null;
}

function selectTrendMatch(chart,order) {
  const player=currentPayloadPlayer();
  const series=player?.trends?.metrics?.[trendMetric];
  const point=series?.points.find(p=>p.order===order);
  if (!point) return;
  trendOrder=order;
  document.getElementById('trend-reading').innerHTML=trendReading(player,series,point);
  const average=document.getElementById('trend-average-value');
  if (average) average.textContent=number(trendAverage(series,order,player.trends.window||10),2);
  const guide=chart.querySelector('.trend-guide');
  const x=(order-1)/(series.points.length-1)*100;
  guide.setAttribute('x1',x);
  guide.setAttribute('x2',x);
  chart.setAttribute('aria-valuenow',order);
  chart.querySelector('.trend-point.selected')?.classList.remove('selected');
  const dot=chart.querySelector(`[data-trend-order="${order}"]`);
  if (dot) { dot.classList.add('selected'); chart.append(dot); }
}


function trendCard(p) {
  const trends=p.trends, metrics=(trends||{}).metrics||{};
  if (!metrics[trendMetric]) trendMetric=Object.keys(metrics)[0]||'rating';
  const series=metrics[trendMetric];
  if (!series) return '';
  const tier=value=>statColor(trendMetric,value,p.totals);
  const values=series.points.map(point=>point.value==null?null:Number(point.value));
  const valid=values.filter(value=>value!=null);
  const count=series.points.length;
  if (!series.points.some(p=>p.order===trendOrder)) trendOrder=series.points.findLast(point=>point.value!=null)?.order||series.points.at(-1)?.order||0;
  const switcher=`<div class="segmented pills" role="group" aria-label="选择趋势指标">${['rating','adr','rws'].filter(key=>metrics[key])
    .map(key=>`<button type="button" class="seg ${key===trendMetric?'on':''}" data-trend="${key}" aria-pressed="${key===trendMetric}">${h(metrics[key].label)}</button>`).join('')}</div>`;
  const averages=series.points.map(point=>trendAverage(series,point.order,trends.window||10));
  const head=`<div class="section-label growth-heading"><h2>个人趋势</h2>${valid.length>1?
    `<div class="trend-legend"><span><i class="legend-line"></i>逐场</span><span><i class="legend-dash"></i>近十场均值 <output id="trend-average-value">${number(averages[trendOrder-1],2)}</output></span></div>`:''}</div>`;
  const selected=series.points.find(point=>point.order===trendOrder);
  const reading=`<div id="trend-reading" aria-live="polite" aria-atomic="true">${trendReading(p,series,selected)}</div>`;
  if (!valid.length || count<2) return `<section class="card totals trend" id="trend-card" tabindex="-1">${head}
    <div class="trend-toolbar">${switcher}</div>${selected?'':'<p class="trend-empty">暂无趋势</p>'}${reading}</section>`;
  const top=Math.max(...valid), bottom=Math.min(...valid);
  const padding=top===bottom?Math.max(.1,Math.abs(top)*.1):0;
  const max=top+padding, min=bottom-padding, span=max-min;
  const x=order=>count>1?(order-1)/(count-1)*100:50;
  const y=value=>100-((value-min)/span*72+14);
  const segments=list=>{
    const output=[]; let current=[];
    list.forEach((value,index)=>{
      if (value==null) { if(current.length>1) output.push(current); current=[]; return; }
      current.push([x(index+1), y(value)]);
    });
    if (current.length>1) output.push(current);
    return output;
  };
  const points=seg=>seg.map(([px,py])=>`${px.toFixed(2)},${py.toFixed(2)}`).join(' ');
  const single=segments(values), average=segments(averages);
  const dots=series.points.map(point=>{
    if (point.value==null) return '';
    const cx=x(point.order).toFixed(2), cy=y(point.value).toFixed(2);
    return `<g class="trend-point ${tier(point.value)}${point.order===trendOrder?' selected':''}" data-trend-order="${point.order}">
      <ellipse class="trend-dot" cx="${cx}" cy="${cy}" vector-effect="non-scaling-stroke"/></g>`;
  }).join('');
  const guide=x(trendOrder).toFixed(2);
  return `<section class="card totals trend" id="trend-card" tabindex="-1">${head}
    <div class="trend-toolbar">${switcher}</div>
    <div class="trend-plot">
      <span class="trend-scale"><i>${number(max,2)}</i><i>${number((max+min)/2,2)}</i><i>${number(min,2)}</i></span>
      <svg viewBox="0 0 100 100" preserveAspectRatio="none" role="slider" tabindex="0" aria-label="${h(series.label)} 逐场趋势"
        aria-valuemin="1" aria-valuemax="${count}" aria-valuenow="${trendOrder}" aria-describedby="trend-reading">
        <line class="trend-grid" x1="0" y1="14" x2="100" y2="14" vector-effect="non-scaling-stroke"/>
        <line class="trend-grid" x1="0" y1="50" x2="100" y2="50" vector-effect="non-scaling-stroke"/>
        <line class="trend-grid" x1="0" y1="86" x2="100" y2="86" vector-effect="non-scaling-stroke"/>
        <line class="trend-guide" x1="${guide}" x2="${guide}" y1="8" y2="92" vector-effect="non-scaling-stroke"/>
        ${single.map(seg=>`<polyline class="trend-line" points="${points(seg)}" vector-effect="non-scaling-stroke"/>`).join('')}
        ${average.map(seg=>`<polyline class="trend-average" points="${points(seg)}" stroke-dasharray="3 3" vector-effect="non-scaling-stroke"/>`).join('')}
        ${dots}
      </svg>
    </div><div class="trend-orders" aria-hidden="true"><span>第 1 场</span><span>第 ${count} 场</span></div>${reading}</section>`;
}

function pickTrendOrder(chart,event) {
  const {left,top,width,height}=chart.getBoundingClientRect();
  if (!width || !height) return;
  // 密集折线先按屏幕距离吸附到最近的点。远离曲线时按横轴取场次，保留缺值场。
  const x=event.clientX-left,y=event.clientY-top;
  const count=Number(chart.getAttribute('aria-valuemax'));
  let order=1+Math.round(Math.max(0,Math.min(1,x/width))*(count-1));
  let nearest=14;
  for (const dot of chart.querySelectorAll('.trend-dot')) {
    const distance=Math.hypot(x-dot.cx.baseVal.value*width/100,y-dot.cy.baseVal.value*height/100);
    if (distance<nearest) {
      nearest=distance;
      order=Number(dot.parentNode.dataset.trendOrder);
    }
  }
  selectTrendMatch(chart,order);
}


// SVG 用 viewBox 0-100 且不保持比例，点的半径要按实际像素反算，否则会被拉成椭圆。
function fitTrendDots() {
  for (const svg of document.querySelectorAll('.trend-plot svg')) {
    const rect=svg.getBoundingClientRect();
    if (!rect.width || !rect.height) continue;
    const selected=svg.querySelector('.trend-point.selected');
    if (selected) svg.append(selected);
    const scaleX=rect.width/100, scaleY=rect.height/100;
    const dots=svg.querySelectorAll('.trend-dot');
    const radius=Math.max(1.55,Math.min(2.6,rect.width/Math.max(1,dots.length)/2));
    for (const dot of dots) {
      dot.setAttribute('rx',(radius/scaleX).toFixed(2));
      dot.setAttribute('ry',(radius/scaleY).toFixed(2));
    }
  }
}

function rerenderTrend() {
  const root=document.getElementById('trend-card');
  if (!root) return;
  const p=currentPayloadPlayer();
  if (p) {
    root.outerHTML=trendCard(p);
    fitTrendDots();
    document.querySelector(`[data-trend="${trendMetric}"]`)?.focus({preventScroll:true});
  }
}
/* 常用武器：缩略图横滑 + 大图面板 + 六项指标（数值本身按四档上色）。 */
let weaponPick = '';
const WEAPON_CLASS_LABEL = {rifle:'步枪', sniper:'狙击枪', smg:'冲锋枪', pistol:'手枪', heavy:'霰弹/机枪'};

function weaponVisualHtml(row) {
  return `${weaponImage(row)}
    <b>${h(row.name)}</b>
    <small>${h(WEAPON_CLASS_LABEL[row.class]||'')}</small>`;
}

const weaponImages=assetNames(site.weaponIcons);
function weaponImage(row) {
  return weaponImages.has(row.icon) ? `<img src="/static/weapons/${h(row.icon)}" alt="${h(row.name)}" draggable="false" loading="lazy">` : '';
}

function weaponMetricsHtml(row) {
  const count=v=>number(v,0);
  const cell=(label,value,tone='',detail='') =>
    `<span class="wmetric"${detail?` title="${h(detail)}"`:''}><i>${h(label)}</i><b class="num ${toneClass(tone)}">${h(value)}</b></span>`;
  const cells=[cell('击杀',count(row.kills))];
  const tone=row.tones||{};
  if (row.headshot_rate?.value!=null) cells.push(cell('爆头率',pct(row.headshot_rate),tone.headshot_rate));
  if (row.accuracy?.value!=null) cells.push(cell('命中率',pct(row.accuracy),tone.accuracy));
  if (row.ttk_ms?.mean!=null) cells.push(cell('标记至击杀',`${number(measuredValue(row.ttk_ms,'sum_ms','samples','mean'),0)} ms`,tone.ttk_ms));
  if (row.adr?.value!=null) cells.push(cell('ADR',number(measuredValue(row.adr,'damage','rounds'),1)));
  const kdReading=(kd,matches)=>kd?.value!=null?number(measuredValue(kd,'kills','deaths'),2):
    kd?.deaths===0 && matches>0?'未阵亡':null;
  const kdDetail=(kd,matches)=>[kd?.kills,kd?.deaths,matches].every(Number.isInteger) && matches>0
    ? `${matches} 场 · ${kd.kills} 杀 / ${kd.deaths} 死` : '';
  const kd=kdReading(row.kd,row.coverage?.kd_matches);
  if (kd!=null) cells.push(cell('K/D',kd,'',kdDetail(row.kd,row.coverage?.kd_matches)));
  const legacy=row.historical_v7||{};
  // 每项只显示一个口径。有该项当前记录（包括零次阵亡）就不再列历史开局数据。
  if (kd==null) {
    const oldKd=kdReading(legacy.kd,legacy.kd_matches);
    if (oldKd!=null) cells.push(cell('开局 K/D',oldKd,'',kdDetail(legacy.kd,legacy.kd_matches)));
  }
  if (row.adr?.value==null && legacy.adr?.value!=null) cells.push(cell('开局 ADR',number(measuredValue(legacy.adr,'damage','rounds'),1)));
  return cells.join('');
}

function weaponCard(p) {
  const data=p.weapons, rows=(data||{}).weapons||[];
  if (!rows.length) return '';
  const current=rows.find(row=>row.key===weaponPick)||rows[0];
  weaponPick=current.key;
  const nameplate=nameplateMarkup(p);
  return `<section class="card totals weapons${nameplate?' has-nameplate':''}" id="weapon-card" tabindex="-1" aria-label="常用武器，可用左右方向键切换">${nameplate}
    <div class="section-label growth-heading"><h2>常用武器</h2></div>
    <div class="weapon-strip" role="tablist" aria-label="选择武器">${rows.map(row=>
      `<button type="button" role="tab" class="weapon-thumb${row.key===current.key?' on':''}" data-weapon="${h(row.key)}"
        aria-selected="${row.key===current.key}" tabindex="${row.key===current.key?0:-1}" aria-controls="weapon-panel" title="${h(row.name)} · ${row.kills} 杀">
        ${weaponImage(row)||h(row.name)}
      </button>`).join('')}</div>
    <div class="weapon-panel" id="weapon-panel" role="tabpanel" aria-label="${h(current.name)}">
      <div class="weapon-visual">${weaponVisualHtml(current)}</div>
      <div class="weapon-metrics">${weaponMetricsHtml(current)}</div>
    </div>
  </section>`;
}

function pickWeapon(key) {
  const player=currentPayloadPlayer();
  const rows=player?.weapons?.weapons||[];
  const row=rows.find(item=>item.key===key);
  const card=document.getElementById('weapon-card');
  if (!row || !card || !player) return;
  weaponPick=key;
  for (const button of card.querySelectorAll('.weapon-thumb')) {
    const on=button.dataset.weapon===key;
    button.classList.toggle('on',on);
    button.setAttribute('aria-selected',String(on));
    button.tabIndex=on?0:-1;
    if (on) {
      button.focus({preventScroll:true});
      button.scrollIntoView({block:'nearest',inline:'nearest'});
    }
  }
  // 只换大图与指标，动态背景不重建，切换时不会闪
  card.querySelector('.weapon-panel').setAttribute('aria-label',row.name);
  card.querySelector('.weapon-visual').innerHTML=weaponVisualHtml(row);
  card.querySelector('.weapon-metrics').innerHTML=weaponMetricsHtml(row);
}

function stepWeapon(delta) {
  const rows=currentPayloadPlayer()?.weapons?.weapons||[];
  if (rows.length<2) return;
  const index=rows.findIndex(row=>row.key===weaponPick);
  pickWeapon(rows[(index+delta+rows.length)%rows.length].key);
}
