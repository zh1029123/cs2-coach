// Use a worker-disabled, isolated candidate with at least two complete blocks and real map evidence.
// COACH_TEST_URL=http://127.0.0.1:8001 NODE_PATH=<puppeteer node_modules> node tests/browser/navigation.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const puppeteer = require('puppeteer');
assert.ok(process.env.COACH_TEST_URL,'Set COACH_TEST_URL to the isolated, read-only candidate site');
const base = new URL(process.env.COACH_TEST_URL).origin;
const screenshots = process.env.COACH_TEST_SCREENSHOTS;
const blocked = [];

async function readOnlyPage(browser, intercept=()=>false) {
 const page=await browser.newPage();
 await page.setRequestInterception(true);
 page.on('request',request=>{
  const url=new URL(request.url());
  if (!['GET','HEAD','OPTIONS'].includes(request.method())
      || (url.origin!==base&&!['data:','blob:'].includes(url.protocol))) {
   blocked.push(`${request.method()} ${url.pathname}`);
   return request.abort();
  }
  if (!intercept(request,url)) return request.continue();
 });
 return page;
}

async function capture(page,name,selector) {
 if (!screenshots) return;
 fs.mkdirSync(screenshots,{recursive:true});
 await page.evaluate(()=>document.fonts.ready);
 const element=await page.waitForSelector(selector,{visible:true});
 await element.screenshot({path:path.join(screenshots,`${name}.png`)});
}

function mean(values) {
 const valid=values.filter(Number.isFinite);
 return valid.length?valid.reduce((total,value)=>total+value,0)/valid.length:null;
}
async function clickTrendPoint(page,order) {
 const selector=`[data-trend-order="${order}"] .trend-dot`;
 const {x,y}=await page.$eval(selector,el=>{
  el.closest('svg').scrollIntoView({block:'center'});
  const r=el.getBoundingClientRect();
  return {x:r.left+r.width/2,y:r.top+r.height/2};
 });
 await page.mouse.click(x,y);
 assert.equal(await page.$eval('.trend-point.selected',g=>Number(g.dataset.trendOrder)),order);
}
function numericCells(a,b,digits) {
 const value=n=>n==null?'—':n.toFixed(digits);
 const delta=a==null||b==null?null:Number(value(b))-Number(value(a));
 return [value(a),value(b),delta==null?'—':delta===0?'0':`${delta>0?'+':'−'}${value(Math.abs(delta))}`];
}

function trendChoices(person) {
 const series=person.trends?.metrics?.adr;
 if (!series) return [];
 const accounts=new Map(person.matches.map(match=>[match.id,match.account_steamid]));
 return series.points.flatMap(point=>{
  const average=series.moving_average.find(row=>row.order===point.order);
  const account=accounts.get(point.match_id);
  return Number.isFinite(point.value)&&Number.isFinite(average?.value)&&account?[{point,average,account}]:[];
 });
}

(async()=>{
 const args=new URL(base).hostname==='coach-review.test'
  ?['--host-resolver-rules=MAP coach-review.test 127.0.0.1','--no-proxy-server']:[];
 const browser=await puppeteer.launch({headless:true,pipe:true,args});
 try {
  let fail=false, delayPlayers=false, failSummary=false;
  const page=await readOnlyPage(browser,(request,url)=>{
   if (fail&&/^\/api\/matches\/[^/]+\/players\//.test(url.pathname)) {
    fail=false;
    request.respond({status:503,contentType:'application/json',body:'{}'});
   } else if (failSummary&&url.pathname==='/api/summary')
    request.respond({status:503,contentType:'application/json',body:'{}'});
   else if (delayPlayers&&url.pathname==='/api/players/index') setTimeout(()=>request.continue(),600);
   else return false;
   return true;
  }), errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  await page.goto(base+'/#/players');
  if(new URL(base).hostname==='coach-review.test') {
   assert.equal(await page.evaluate(()=>isSecureContext),false);
   assert.equal(await page.evaluate(()=>typeof crypto.randomUUID),'undefined');
  }
  const [players,list]=await page.evaluate(async()=>await Promise.all(['/api/players','/api/matches'].map(async url=>{
   const response=await fetch(url);
   if (!response.ok) throw new Error(`Could not load browser test fixture: ${url}`);
   return response.json();
  })));
  const person=players.find(p=>p.blocks?.length>=2&&new Set(trendChoices(p).map(({average})=>average.value.toFixed(2))).size>=2);
  assert.ok(person,'Need a player with two complete segments and different observed ADR moving averages');
  const choices=trendChoices(person);
  const firstTrend=choices[0], selectedTrend=choices.find(({average})=>average.value.toFixed(2)!==firstTrend.average.value.toFixed(2));
  const trendWindow=person.trends.window;
  for (const {point,average} of [firstTrend,selectedTrend]) {
   const recent=person.trends.metrics.adr.points.filter(p=>p.order>point.order-trendWindow&&p.order<=point.order
    &&Number.isFinite(p.value));
   assert.equal(average.samples,recent.length);
   assert.ok(Math.abs(average.value-recent.reduce((sum,p)=>sum+p.value,0)/recent.length)<=0.00005+1e-10);
  }
  const reportFixture=await page.evaluate(async matches=>{
   for (const match of matches.filter(row=>row.status==='complete')) {
    for (const p of match.players.filter(player=>player.status==='complete')) {
     const response=await fetch(`/api/matches/${match.id}/players/${p.steamid}`);
     if (!response.ok) continue;
     const {analysis}=await response.json();
     if (analysis?.status==='complete'&&analysis.report?.summary&&analysis.report.strengths?.[0]?.title)
      return {id:match.id, account:p.steamid, title:analysis.report.strengths[0].title};
    }
   }
   return null;
  },list);
  assert.ok(reportFixture,'Need a completed personal report with a summary and a strength');
  const ready=async route=>page.waitForFunction(route=>location.hash===route && document.querySelector('#app') && renderedEntry===navigation.id,{},route);
  // 手机宽度下底部标签栏固定在视口底部：点之前先把目标滚到视口中间，避免点击落到标签栏上。
  const tap=async el=>{await el.evaluate(e=>e.scrollIntoView({block:'center'}));await el.click();};
  for(const width of [1440,390,320]) {
   await page.setViewport({width,height:900});
   await page.click('#nav-players'); await ready('#/players');
   assert.ok(await page.$$eval('.player-row',rows=>rows.every(row=>{
    const name=row.querySelector('.player-name');
    const honors=row.querySelector('.player-honors');
    return name.scrollWidth<=name.clientWidth && honors.scrollWidth<=honors.clientWidth && row.scrollWidth<=row.clientWidth
     && (innerWidth>720 || !honors.childElementCount || name.getBoundingClientRect().bottom<=honors.getBoundingClientRect().top);
   })),'Player names must fit without overlapping the honors');
   await page.click('[data-sort="mvp"]');
   await page.click(`.player-row[href="#/players/${person.steamid}"]`);await ready('#/players/'+person.steamid);
   assert.equal(await page.$('#trend-card select,#block-section select'),null);
   assert.equal(await page.$$eval('#profile-totals .hero-main b',bs=>bs.map(b=>b.textContent)).then(values=>values.join(',')),
    mean(person.trends.metrics.rating.points.map(p=>p.value)).toFixed(2));
   assert.doesNotMatch(await page.$eval('#profile-totals',e=>e.innerText),/版本|V\d|样本|总击杀|总阵亡/);
   await page.click('.profile-menu summary');
   assert.ok(await page.evaluate(()=>{
    const box=selector=>document.querySelector(selector).getBoundingClientRect();
    const emphasis=Number(getComputedStyle(document.querySelector('.bottom .active')).fontWeight);
    return box('.profile-jumps').bottom<=box('.profile-head').top
      && [...document.querySelectorAll('.profile-actions > *,[data-profile-jump]')].every(el=>{
       const css=getComputedStyle(el);
       const minHeight=el.hasAttribute('data-profile-jump')?46:44;
       return el.getBoundingClientRect().height>=minHeight && css.fontSize==='14px'
         && Number(css.fontWeight)===500 && Number(css.fontWeight)<emphasis;
      });
   }),'Menu and account actions should read lighter than the current tab, without losing touch area');
   assert.ok(await page.evaluate(()=>{
    const size=selector=>parseFloat(getComputedStyle(document.querySelector('#profile-totals '+selector)).fontSize);
    const metrics=document.querySelector('#profile-totals .metric-grid');
    return size('.hero-main b')>=32 && size('.mcell b')<= (innerWidth<=760?19:21)
      && size('.mcell b')>size('.mcell i') && parseFloat(getComputedStyle(metrics).rowGap)>=16;
   }),'Profile figures must retain the main rating and separate the rows of secondary readings');
   await page.click('[data-profile-jump="block-section"]');
   assert.equal(await page.evaluate(()=>document.activeElement.id),'block-section');
   assert.equal(await page.$('.profile-menu[open]'),null);
   await capture(page,`segment-${width}`,'#block-section');
   const openRange=async slot=>{
    await tap(await page.$(`[data-pick-slot="${slot}"]`));
    await page.waitForSelector('.period-dialog[open] .block-pill.on');
   };
   await openRange(0);
   const main=await page.$eval('.block-pill.on',e=>e.dataset.index);
   const other=await page.$$eval('.block-pill:not(.on)',es=>es[0].dataset.index);
   await page.keyboard.press('Escape');
   assert.equal(await page.evaluate(()=>document.activeElement.hasAttribute('data-pick-slot')),true);
   await tap(await page.$('[data-period-step="-1"]'));
   await tap(await page.$('[data-period-step="1"]'));
   const otherSelector='[data-compare]';
   await tap(await page.$(otherSelector));
   await openRange(0);
   assert.equal(await page.$eval(`.block-pill[data-index="${main}"]`,e=>e.disabled),true);
   await tap(await page.$(`.block-pill[data-index="${other}"]`));
   assert.equal(await page.$('dialog[open]'),null);
   assert.equal(await page.evaluate(()=>document.activeElement.dataset.pickSlot),'0');
   const [early,late]=[main,other].map(index=>person.blocks.find(block=>block.index===Number(index)))
    .sort((a,b)=>a.index-b.index);
   const rows=await page.$$eval('.block-comparison tbody tr',all=>all.map(row=>{
    const [heading,...values]=[...row.cells].map(cell=>cell.textContent.trim());
    return [heading,values];
   }));
   const ratings=[early,late].map(b=>mean(b.detail.map(row=>row.rating)));
   assert.ok(ratings.every(Number.isFinite),'Selected segments must have real Rating samples');
   assert.deepEqual(rows.filter(([name])=>name.startsWith('Rating')),[['Rating',numericCells(...ratings,2)]]);
   assert.deepEqual(rows.find(([name])=>name==='ADR')?.[1],numericCells(early.totals.adr.value,late.totals.adr.value,1));
   await capture(page,`segments-${width}`,'.block-comparison');
   const chip=await page.$('.match-card.personal');
   await chip.evaluate(e=>e.scrollIntoView({block:'center'}));
   await page.evaluate(()=>document.fonts.ready);
   const y=await page.evaluate(()=>scrollY), target=await chip.evaluate(e=>e.getAttribute('href'));
   await chip.click();await ready(target);
   assert.match(await page.$eval('.back',e=>e.textContent),/个人战绩/);
   assert.equal(await page.$eval('#nav-players',e=>e.getAttribute('aria-current')),'page');
   await page.reload();await ready(target);
   await page.click('.back');await ready('#/players/'+person.steamid);
   assert.equal(await page.$eval(otherSelector,e=>e.getAttribute('aria-pressed')),'true');
   await page.waitForFunction(y=>Math.abs(scrollY-y)<8,{},y);
   await page.goForward();await ready(target);
   await page.goBack();await ready('#/players/'+person.steamid);
   const disclosure=await page.$('.block-match-reports summary');
   await tap(disclosure);
   const segment=await page.$('.block-match-reports[open] .block-chip[href]'), segmentRoute=await segment.evaluate(e=>e.getAttribute('href'));
   await segment.evaluate(e=>e.scrollIntoView({block:'center'}));
   await segment.click();await ready(segmentRoute);
   assert.match(await page.$eval('.back',e=>e.textContent),/个人战绩/);
   await page.click('.back');await ready('#/players/'+person.steamid);
   assert.equal(await page.$eval(otherSelector,e=>e.getAttribute('aria-pressed')),'true');
   assert.equal(await page.$$eval('.block-match-reports[open]',es=>es.length),1);
   await tap(await page.$(otherSelector));
   assert.equal(await page.$$eval('.block-comparison',es=>es.length),0);
   await tap(await page.$('[data-trend="adr"]'));
   await clickTrendPoint(page,firstTrend.point.order);
   assert.equal(await page.$eval('#trend-average-value',e=>e.textContent),firstTrend.average.value.toFixed(2));
   const order=String(selectedTrend.point.order);
   await clickTrendPoint(page,selectedTrend.point.order);
   const trendText=await page.$eval('#trend-reading',e=>e.innerText);
   assert.ok(trendText.includes(`第 ${order} 场`));
   assert.doesNotMatch(trendText,/查看场次|版本|V\d/);
   assert.ok(await page.$('#trend-reading .score'));
   assert.ok(await page.$('#trend-reading time'));
   assert.ok(trendText.includes(selectedTrend.point.value.toFixed(2)));
   assert.equal(await page.$eval('#trend-average-value',e=>e.textContent),selectedTrend.average.value.toFixed(2));
   const trendLink=await page.$('#trend-match-report');
   const hash=await trendLink.evaluate(e=>e.getAttribute('href'));
   assert.equal(hash,`#/match/${selectedTrend.point.match_id}/player/${selectedTrend.account}`);
   await capture(page,`trend-${width}`,'#trend-card');
   await tap(trendLink);await ready(hash);
   await page.click('.back');await ready('#/players/'+person.steamid);
   assert.equal(await page.$eval('.trend-point.selected',g=>g.dataset.trendOrder),order);
   assert.equal(await page.$eval('#trend-average-value',e=>e.textContent),selectedTrend.average.value.toFixed(2));
   assert.equal(await page.$eval('[data-trend="adr"]',e=>e.getAttribute('aria-pressed')),'true');
   const chart='.trend-plot [role="slider"]';
   await page.$eval(chart,svg=>svg.focus());
   for(const [key,value] of [['Home',1],['ArrowRight',2],['ArrowLeft',1],['End',person.trends.matches]]) {
    await page.keyboard.press(key);
    assert.equal(await page.$eval(chart,e=>Number(e.getAttribute('aria-valuenow'))),value);
   }
   await tap(await page.$('[data-trend="rws"]'));
   assert.equal(await page.$eval('.trend-stat small',e=>e.textContent),'RWS');
   await tap(await page.$('[data-trend="rating"]'));
   assert.equal(await page.$eval('.trend-stat small',e=>e.textContent),'Rating');
   await page.click('.back');await ready('#/players');
   assert.equal(await page.$eval('[data-sort="mvp"]',e=>e.getAttribute('aria-pressed')),'true');
   await page.click('#nav-matches');await ready('#/matches');
   const fixtureCard=`.match-card[href="#/match/${reportFixture.id}"]`;
   const map=list.find(m=>m.id===reportFixture.id).match.map_name;
   const result=await page.$eval(fixtureCard,card=>['win','draw','loss'].find(key=>card.classList.contains(key)));
   const mapChoice=`[data-facet="map"][value="${map}"]`, resultChoice=`[data-facet="result"][value="${result}"]`;
   await page.click('[data-open-filters]');
   await page.click(mapChoice);await page.click(resultChoice);
   await capture(page,`filters-${width}`,'.match-filter-dialog');
   const count=await page.$eval('[data-apply]',e=>Number(e.innerText.match(/\d+/)?.[0]));
   await page.click('[data-apply]');
   assert.ok(count>0);
   assert.equal(await page.$$eval('#match-results .match-card',cards=>cards.length),count);
   assert.ok(await page.evaluate((map,result)=>[...document.querySelectorAll('.match-card')].every(card=>
    card.classList.contains(result)&&card.querySelector('.mapname').innerText===map.replace(/^de_/,'').toUpperCase()),map,result));
   await tap(await page.$(fixtureCard));
   await page.waitForSelector('.player-card');
   const match=await page.evaluate(()=>location.hash);
   await tap(await page.$(`.player-card[href="#/match/${reportFixture.id}/player/${reportFixture.account}"]`));
   await page.waitForSelector('.page-shortcuts');
   const report=await page.evaluate(()=>location.hash);await ready(report);
   assert.match(await page.$eval('.back',e=>e.textContent),/比赛详情/);
   const reportButton=await page.waitForSelector('[data-report-target="keep"]');
   await tap(reportButton);
   assert.equal(await page.$eval('[data-report-target="keep"]',e=>e.getAttribute('aria-expanded')),'true');
   assert.equal(await page.$eval('#report-panel-keep',e=>getComputedStyle(e).display==='none'),false);
   assert.equal(await page.$eval('[data-report-target="summary"]',e=>e.getAttribute('aria-expanded')),'false');
   assert.ok((await page.$eval('#report-panel-keep',e=>e.innerText)).includes(reportFixture.title));
   await capture(page,`personal-report-${width}`,'.hero');
   await capture(page,`personal-strength-${width}`,'#report-panel-keep');
   await page.click('.back');await ready(match);
   await page.click('.back');await ready('#/matches');
   await page.click('[data-open-filters]');
   for(const button of [mapChoice,resultChoice]) assert.equal(await page.$eval(button,e=>e.getAttribute('aria-pressed')),'true');
   await page.click('[data-reset]');
   await page.keyboard.press('Escape');
   await page.waitForSelector('.match-filter-dialog',{hidden:true});
   assert.equal(await page.$$eval('#match-results .match-card',cards=>cards.length),count);
   await page.click('[data-open-filters]');
   await page.click('[data-reset]');await page.click('[data-apply]');
   assert.equal(await page.$eval('[data-open-filters]',e=>e.innerText.trim()),'筛选');
   await page.click('#nav-upload');await ready('#/upload');
   await page.click('#nav-players');await ready('#/players');
   await page.goBack();await ready('#/upload');
   assert.equal(await page.$eval('#nav-upload',e=>e.getAttribute('aria-current')),'page');
   assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
   // Fresh deep link has a safe parent, rather than leaving the site.
   const direct=await readOnlyPage(browser);await direct.goto(base+'/'+report);await direct.waitForSelector('.page-shortcuts');
   assert.equal(await direct.$eval('.back',e=>e.getAttribute('href')),match);
   await direct.click('.back');await direct.waitForSelector('.player-card');await direct.close();
   console.log(`${width}px: player/segment/report return, reload, native back/forward, sorting, scroll, tabs and deep links passed`);
  }
  // Failed reads retain the source; late responses cannot overwrite a newer route.
  // 刷新后停在地图卡片的「道具」视图：地图必须还在（拼卡片时读不到当前选手，整块图会消失）。
  await page.setViewport({width:1440,height:900});
  await page.click('#nav-players');await ready('#/players');
  const utilityFixture=await page.evaluate(async profiles=>{
   const paths=new Map();
   for (const p of profiles) {
    const map=p.utility?.maps?.find(block=>block.points.some(point=>point.k==='flash'));
    if (!map) continue;
    const response=await fetch(`/api/players/${p.steamid}/utility`);
    if (!response.ok) continue;
    const index=await response.json();
    const accounts=new Map(p.matches.map(match=>[match.id,match.account_steamid]));
    for (const block of index.maps) {
     for (const point of block.points) {
      const match=block.match_ids[point.m];
      if (!accounts.get(match)||accounts.get(match)===point.h) continue;
      if (!paths.has(match)) {
       const response=await fetch(`/api/matches/${match}/utility`);
       paths.set(match,response.ok?await response.json():null);
      }
      const track=paths.get(match);
      const key=`${point.h}:${point.i}`;
      if (track?.paths[key]?.length>1&&track.affected[key]?.some(item=>!item.l||item.l===point.l))
       return {sid:p.steamid, selfMap:map.map_name, flashLayer:map.points.find(point=>point.k==='flash').l,
        teamMap:block.map_name, point, match, path:track.paths[key], revision:track.revision};
     }
    }
   }
   return null;
  },players);
  assert.ok(utilityFixture,'Need a personal flash plus a teammate utility path with an affected position');
  const withUtility=players.find(p=>p.steamid===utilityFixture.sid);
  const utilityRequests=[];
  page.on('request',request=>{
   const pathname=new URL(request.url()).pathname;
   if (pathname.endsWith('/utility')) utilityRequests.push(pathname);
  });
  await page.click(`.player-row[href="#/players/${withUtility.steamid}"]`);await ready('#/players/'+withUtility.steamid);
  await page.waitForSelector('#heat-card .heat-thumb');
  await tap(await page.$('.heat-details summary'));
  await tap(await page.$('[data-heat-spot="0"]'));
  const checkPin=async()=>{
    await page.waitForFunction(()=>{
      const pin=document.querySelector('.heat-pin');
      return pin && Math.abs(pin.querySelector('circle').getBoundingClientRect().width-26)<.1;
    });
    assert.ok(await page.$eval('.heat-pin',pin=>{
      const origin=pin.parentNode.transform.baseVal.getItem(0).matrix;
      const expected=new DOMPoint(origin.e,origin.f).matrixTransform(pin.ownerSVGElement.getScreenCTM());
      const dot=pin.querySelector('circle').getBoundingClientRect();
      const label=pin.querySelector('text');
      return label.textContent==='1'&&label.getBoundingClientRect().height>=11
        && Math.hypot(expected.x-dot.left-dot.width/2,expected.y-dot.top-dot.height/2)<.1;
    }));
  };
  for(const width of [320,390,1440]){
    await page.setViewport({width,height:900});
    await checkPin();
    await tap(await page.$('[data-heat-zoom="in"]'));await checkPin();
    await tap(await page.$('[data-heat-zoom="reset"]'));await checkPin();
  }
  await tap(await page.$('[data-heat-spot="0"]'));
  assert.equal(await page.$('.heat-pin'),null);
  await tap(await page.$('[data-heat-view="utility"]'));
  await tap(await page.$(`[data-heat-map="${utilityFixture.selfMap}"]`));
  const flashLayer=await page.$(`[data-heat-layer="${utilityFixture.flashLayer}"]`);
  if (flashLayer) await tap(flashLayer);
  await page.waitForSelector('#heat-card .heat-overlay');
  assert.deepEqual(utilityRequests,[],'Entering personal maps must not fetch team entries or paths');
  const details=await page.$('.util-details summary');
  await tap(details);
  await tap(await page.$('.util-item'));
  await page.waitForSelector('.util-focus');
  await page.waitForFunction(()=>!document.querySelector('.util-focus')?.textContent.includes('正在读取'));
  const flash=await page.$('[data-utility-kind="flash"]');
  await flash.focus();await page.keyboard.press('Enter');
  assert.equal(await page.evaluate(()=>document.activeElement.dataset.utilityKind),'flash');
  assert.equal(await page.$eval('.util-details',e=>e.open),true);
  const viewbox=await page.$eval('.heat-overlay',e=>e.getAttribute('viewBox'));
  await tap(await page.$('[data-heat-zoom="in"]'));
  assert.notEqual(await page.$eval('.heat-overlay',e=>e.getAttribute('viewBox')),viewbox);
  await tap(await page.$('[data-heat-zoom="reset"]'));
  assert.equal(await page.$eval('.heat-overlay',e=>e.getAttribute('viewBox')),viewbox);
  await page.reload();await ready('#/players/'+withUtility.steamid);
  await page.waitForSelector('#heat-card .heat-overlay',{timeout:5000});
  assert.equal(await page.evaluate(()=>heatPick.view),'utility');
  console.log('Utility focus, disclosure, zoom and reload passed');
  await tap(await page.$('[data-utility-kind="all"]'));
  const pathReads=utilityRequests.filter(url=>url.startsWith('/api/matches')).length;
  const teamRequest=page.waitForResponse(res=>new URL(res.url()).pathname===`/api/players/${withUtility.steamid}/utility`
   &&(res.ok()||res.status()===304));
  await tap(await page.$('[data-utility-scope="all"]'));
  await teamRequest;
  await page.waitForFunction(()=>utilitySquad(currentPayloadPlayer())?.data);
  assert.equal(utilityRequests.filter(url=>url.startsWith('/api/matches')).length,pathReads,'Team index must not load paths');
  await tap(await page.$(`[data-heat-map="${utilityFixture.teamMap}"]`));
  const teamLayer=await page.$(`[data-heat-layer="${utilityFixture.point.l}"]`);
  if (teamLayer) await tap(teamLayer);
  const teamDisclosure=await page.$('.util-details');
  if (!await teamDisclosure.evaluate(el=>el.open)) await tap(await page.$('.util-details summary'));
  const item=await page.evaluate(fixture=>utilityEntriesNow().findIndex(point=>
   point.i===fixture.point.i&&point.h===fixture.point.h&&utilityMatchId(point)===fixture.match),utilityFixture);
  assert.ok(item>=0,'The expected teammate throw must appear in the active team map');
  await tap(await page.$(`.util-item[data-util-index="${item}"]`));
  await page.waitForFunction(()=>document.querySelector('.util-path-layer .util-path')&&document.querySelector('.util-affected-layer .util-victim'));
  const shown=await page.evaluate(()=>{
   const point=utilityEntriesNow()[utilitySpot];
   return {path:utilityPathOf(point), version:utilityTrackOf(point).version, label:document.querySelector('.util-focus b').textContent};
  });
  assert.deepEqual(shown,{path:utilityFixture.path,version:utilityFixture.revision,label:utilityFixture.point.d});
  assert.ok(utilityRequests.includes(`/api/matches/${utilityFixture.match}/utility`));
  for (const width of [1440,390,320]) {
   await page.setViewport({width,height:900});
   assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
   await capture(page,`team-utility-${width}`,'#heat-card');
  }
  const teamOnly=await readOnlyPage(browser,(request,url)=>{
   if (url.pathname!==`/api/players/${withUtility.steamid}`) return false;
   request.respond({status:200,contentType:'application/json',body:JSON.stringify({
    ...withUtility,heat:{...withUtility.heat,maps:[]},utility:{...withUtility.utility,maps:[]},
   })});
   return true;
  });
  await teamOnly.setViewport({width:320,height:900});
  await teamOnly.goto(base+'/#/players/'+withUtility.steamid);
  await teamOnly.waitForSelector('#heat-card [data-utility-scope="all"]');
  assert.equal(await teamOnly.$eval('#heat-card [data-utility-scope="self"]',e=>e.getAttribute('aria-pressed')),'true');
  await tap(await teamOnly.$('#heat-card [data-utility-scope="all"]'));
  await teamOnly.waitForFunction(()=>utilitySquad(currentPayloadPlayer())?.data);
  await teamOnly.waitForSelector('#heat-card .util-marker');
  await capture(teamOnly,'team-only-320','#heat-card');
  await teamOnly.close();
  console.log('Verified an archived teammate path and single-frame marker, plus a simulated teammate-only profile');
  await page.click('#nav-players');await ready('#/players');
  await page.click(`.player-row[href="#/players/${person.steamid}"]`);await ready('#/players/'+person.steamid);
  fail=true;
  await page.click('.match-card.personal');await page.waitForSelector('[data-reload]');
  assert.match(await page.$eval('.back',e=>e.textContent),/个人战绩/);
  await page.click('[data-reload]');await page.waitForSelector('.page-shortcuts');
  await page.click('.back');await ready('#/players/'+person.steamid);
  await page.click('#nav-matches');await ready('#/matches');
  delayPlayers=true;
  await page.click('#nav-players');await page.click('#nav-matches');await ready('#/matches');
  await new Promise(r=>setTimeout(r,850));
  assert.equal(await page.$eval('#app h1',e=>e.textContent),'比赛记录');
  assert.equal(await page.$eval('#nav-matches',e=>e.getAttribute('aria-current')),'page');
  failSummary=true;await page.reload();await ready('#/matches');
  assert.ok(await page.$('.match-card'));
  assert.equal(await page.$('.totals.team'),null);
  console.log('Failed reads, retry and delayed-response navigation passed');
  // 未解析完的比赛（排队中 / 解析失败）在列表接口里是空 match，不能让整页渲染失败。
  const stub=list.slice(0,3).map((m,i)=>i?m:{...m,status:'queued',match:{},players:[]});
  const pending=await readOnlyPage(browser,(request,url)=>{
   const body=url.pathname==='/api/matches'?stub:url.pathname===`/api/matches/${stub[0].id}`?stub[0]:null;
   if (!body) return false;
   request.respond({status:200,contentType:'application/json',body:JSON.stringify(body)});
   return true;
  });
  const pendingErrors=[];
  pending.on('pageerror',e=>pendingErrors.push(e.message));
  await pending.goto(base+'/#/matches');
  // 等新数据真正渲染出来（hash 跳转是同步的，接口返回是异步的）。
  await pending.waitForFunction(expected=>document.querySelectorAll('.match-card').length===expected,{},stub.length);
  const pendingRoute=`#/match/${stub[0].id}`;
  const pendingCard=`.match-card[href="${pendingRoute}"]`;
  assert.equal(await pending.$eval(`${pendingCard} .score`,e=>e.textContent.trim()),'···');
  assert.equal(await pending.$eval(`${pendingCard} .match-state`,e=>e.textContent.includes('0/0 人完成')),false);
  await tap(await pending.$(pendingCard));
  await pending.waitForFunction(route=>location.hash===route&&renderedEntry===navigation.id,{},pendingRoute);
  assert.doesNotMatch(await pending.$eval('#app',e=>e.innerText),/0\/0 人完成|本场队友/);
  assert.deepEqual(pendingErrors,[]);
  await pending.close();
  console.log('Pending matches keep the match list rendering');
  const teammateMatch=list.find(m=>m.players.some(p=>p.status==='teammate'));
  assert.ok(teammateMatch,'Need a match with a teammate outside the roster');
  const roster=await readOnlyPage(browser);
  await roster.goto(base+'/#/match/'+teammateMatch.id);
  await roster.waitForSelector('.add-player');
  await roster.click('.add-player');
  await roster.click('.add-no');
  assert.equal(await roster.$('.add-player')!==null,true,'Cancel restores the add-player action');
  await roster.click('.add-player');
  assert.equal(await roster.$('.add-yes')!==null,true,'Restored action opens confirmation again');
  assert.equal(await roster.evaluate(()=>evidenceBox({unit:'group',kind:'splits',label:'CT / T 与手枪局数据',data:{}})),'');
  assert.equal(await roster.evaluate(()=>evidenceDetails(['split','other'],{
    split:{unit:'group',kind:'splits',label:'CT / T 与手枪局数据',data:{}},
    other:{unit:'count',label:'击杀',value:2}},'test').includes('<b>击杀</b><div>2 次</div>')),true);
  await roster.close();
  console.log('Roster cancellation and AI-only split evidence passed');
  const mixed=players.flatMap(player=>(player.weapons?.weapons||[]).map(row=>({player,row})))
    .find(({row})=>Number.isFinite(row.kd?.value)&&Number.isFinite(row.adr?.value)
      &&Number.isFinite(row.historical_v7?.kd?.value)&&Number.isFinite(row.historical_v7?.adr?.value));
  assert.ok(mixed,'Need a saved firearm with both current and historical K/D and ADR');
  const {player:weaponPlayer,row:gun}=mixed;
  for (const width of [1440,390,320]) {
   // Reusing the same hash during navigation can return a tab from the previous render.
   const weaponPage=await readOnlyPage(browser);
   await weaponPage.setViewport({width,height:900});
   await weaponPage.goto(base+'/#/players/'+weaponPlayer.steamid);
   const tab=await weaponPage.waitForSelector(`.weapon-thumb[data-weapon="${gun.key}"]`);
   await tap(tab);
   assert.equal(await weaponPage.$('.weapon-history'),null);
   const readings=async selector=>weaponPage.$$eval(selector,cells=>Object.fromEntries(
     cells.map(cell=>[cell.querySelector('i').innerText,cell.querySelector('b').innerText])));
   const main=await readings('.weapon-metrics > .wmetric');
   assert.equal(main['K/D'],gun.kd.value.toFixed(2));
   assert.equal(main.ADR,gun.adr.value.toFixed(1));
   assert.equal(main['开局 K/D'],undefined);
   assert.equal(main['开局 ADR'],undefined);
   assert.ok(await weaponPage.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
   await capture(weaponPage,`weapon-${width}`,'#weapon-card');
   await weaponPage.close();
  }
  const upload=await readOnlyPage(browser,(request,url)=>{
   if(!/^\/api\/(upload\/config|uploads)$/.test(url.pathname)) return false;
   request.respond({status:401,contentType:'application/json',body:JSON.stringify({detail:'管理口令不正确'})});
   return true;
  });
  await upload.setViewport({width:320,height:900});
  await upload.goto(base+'/#/upload');await upload.waitForSelector('#upload-token');
  await upload.type('#upload-token','000000');await upload.keyboard.press('Tab');
  await upload.waitForFunction(()=>document.querySelector('#upload-token-state')?.dataset.tone==='err');
  assert.match(await upload.$eval('#upload-channel',e=>e.textContent),/上传暂不可用/);
  assert.match(await upload.$eval('#upload-token-state',e=>e.textContent),/管理口令不正确/);
  await upload.close();
  console.log('Upload invalid-credential status passed with intercepted reads');
  assert.deepEqual(errors,[]);
  assert.deepEqual(blocked,[],'Browser attempted a write or a different origin');
 } finally {await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
