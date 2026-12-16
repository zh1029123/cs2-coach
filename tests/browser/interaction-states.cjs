// Render the shipped UI with synthetic records. Only the HTML shell and static assets may reach the server.
const assert=require('node:assert/strict');
const puppeteer=require('puppeteer');
const fs=require('node:fs');
const path=require('node:path');

async function checkStates(page,capture) {
  const origin=new URL(process.env.COACH_TEST_URL).origin;
  const id='a'.repeat(64), sid='76561198000000001', target='76561198000000002';
  const match={id,started_at:'2026-01-01T12:57:00Z',status:'partial_failure',
    match:{map_name:'de_cache',round_count:22,teams:[{tracked_steamids:[sid],score:13},{score:9}]},
    players:[{name:'合成队员',steamid:sid,status:'failed',error:'报告生成超时'},
      {name:'临时队友',steamid:target,status:'teammate'}]};
  const players=[sid,target].map((steamid,i)=>({name:['合成队员','合成主账号'][i],steamid,match_count:0,matches:[]}));
  let empty=true,offline=false,fail=true,local=true;
  const writes=[],errors=[];
  await page.setRequestInterception(true);
  page.on('pageerror',e=>errors.push(e.message));
  page.on('dialog',dialog=>{errors.push(dialog.type());dialog.dismiss();});
  page.on('request',req=>{
    const url=new URL(req.url()), route=url.pathname;
    if(url.origin!==origin) return req.abort();
    if(req.method()==='GET'&&(route==='/'||route.startsWith('/static/'))) return req.continue();
    const send=(body,status=200)=>req.respond({status,contentType:'application/json',body:JSON.stringify(body)});
    if(req.method()!=='GET') {
      writes.push(route);
      if(fail)return send({detail:'管理口令不正确'},401);
      if(route==='/api/roster/merge')return send({steamid:target});
      if(route==='/api/roster/players')return send({added:true});
      if(route.endsWith('/retry'))return send({message:'已重新排队'});
      if(route.endsWith('/init'))return send({id:'sample',status:'uploading',received:[]});
      if(route.includes('/chunk/'))return send({ok:true});
      if(route.endsWith('/complete'))return send({status:'stored',state:'stored'});
    }
    if(route==='/api/matches')return offline?send({},503):send(empty?[]:[match]);
    if(route==='/api/summary')return send(null);
    if(route==='/api/players/index')return send(empty?[]:players);
    if(route==='/api/players/'+sid||route==='/api/players/'+target)return send(players.find(p=>route.endsWith(p.steamid)));
    if(route==='/api/matches/'+id)return send(match);
    if(route===`/api/matches/${id}/players/${sid}`)return send({match,player:match.players[0]});
    if(route==='/api/upload/config')return fail?send({},401):send({enabled:true,local,endpoint:origin,demos:[{filename:'same.dem',size:4}],chunk_bytes:100,max_file_bytes:1048576});
    if(route==='/api/uploads')return send({uploads:[],puller_online:true});
    errors.push('unhandled '+route);
    return send({},404);
  });
  const go=async route=>{
    await page.goto(origin+'/'+route);
    await page.waitForFunction(hash=>location.hash===hash&&renderedEntry===navigation.id,{},route);
  };
  const click=selector=>page.$eval(selector,node=>node.click());
  const waitText=(selector,pattern)=>page.waitForFunction((s,p)=>[...document.querySelectorAll(s)].some(e=>e.textContent.includes(p)),{},selector,pattern);
  await go('#/matches');
  await capture('empty','#app');
  await click('.empty a');
  await page.waitForSelector('#upload-token');
  await page.evaluate(()=>enqueueUploads([]));
  await waitText('#upload-token-state','请先填写');
  await capture('token-needed','#app');
  await go('#/players');
  await capture('no-players','#app');
  empty=false;
  offline=true;
  await go('#/matches');
  await page.waitForSelector('[data-reload]');
  await capture('read-error','#app');
  offline=false;
  await click('[data-reload]');
  await page.waitForSelector('[data-open-filters]');
  await click('[data-open-filters]');await click('[data-facet="result"][value="loss"]');
  assert.equal(await page.$eval('[data-apply]',e=>e.disabled),true);
  await capture('no-result','dialog');
  await page.keyboard.press('Escape');
  await go('#/match/'+id);
  await click('.add-player');await capture('roster-confirm','#app');
  await click('.add-yes');await page.waitForSelector('.token-dialog');
  await capture('token-dialog','.token-dialog');
  await page.keyboard.press('Escape');
  await page.waitForSelector('.add-player');
  assert.equal(writes.length,0);
  await click('.add-player');await click('.add-yes');
  await page.type('.token-dialog input','000000');await page.keyboard.press('Enter');
  await waitText('.add-note','管理口令不正确');await capture('roster-error','#app');
  await click('.add-no');fail=false;
  await click('.add-player');await click('.add-yes');await page.type('.token-dialog input','000000');await page.keyboard.press('Enter');
  await waitText('.add-note','已加入');await capture('roster-ok','#app');
  await go(`#/match/${id}/player/${sid}`);
  await click('.retry-player');
  assert.equal(await page.$eval('#app',e=>(e.innerText.match(/产生 API 费用/g)||[]).length),1);
  await capture('retry','#app');
  await click('.retry-confirm .add-no');
  fail=true;
  await click('.retry-player');await click('.retry-confirm .add-yes');
  await waitText('.retry-confirm','管理口令不正确');await capture('retry-error','#app');
  await click('.retry-confirm .add-no');fail=false;
  await click('.retry-player');await click('.retry-confirm .add-yes');
  await page.type('.token-dialog input','000000');await page.keyboard.press('Enter');
  await waitText('.retry-confirm','已重新排队');
  assert.equal(await page.$('.review-hero .failed,.note.error'),null,'An accepted retry clears the stale failure');
  await capture('retry-ok','#app');
  await go('#/players/'+sid);await click('[data-merge-player]');
  await page.waitForSelector('select option:nth-child(2)');
  assert.equal(await page.$eval('.merge-dialog [type=submit]',b=>b.disabled),true);
  await page.select('.merge-dialog select',target);
  assert.equal(await page.$eval('.merge-target',e=>e.textContent),'合成主账号（0 场，尾号 00002）');
  fail=true;
  await click('.merge-dialog [type=submit]');await waitText('.merge-message','管理口令不正确');
  await capture('merge-error','.merge-dialog');
  fail=false;
  await click('.merge-dialog [type=submit]');
  await waitText('.player-head h1','合成主账号');await capture('merge-ok','#app');
  fail=true;
  await go('#/upload');await waitText('#upload-token-state','管理口令不正确');
  await capture('upload-error','#app');
  fail=false;
  await page.evaluate(()=>refreshUploadConfig());
  await waitText('#upload-channel','局域网直传');await capture('lan','#app');
  await page.evaluate(()=>enqueueUploads([new File(['1234'],'same.dem'),new File(['x'],'bad.txt'),
    new File([new Uint8Array(1048577)],'large.dem'),new File(['x'],'partial.zip')]));
  await waitText('#upload-queue','ZIP 压缩包不完整');
  assert.equal(await page.$$eval('[data-remove]',buttons=>buttons.length),4);
  assert.equal(writes.filter(r=>r.endsWith('/init')).length,0);
  await capture('upload-rejected','#upload-queue');
  await click('[data-start]');
  await page.waitForFunction(()=>!uploadQueue[0].running&&uploadQueue[0].stage==='stored');
  await page.$$eval('[data-remove]',buttons=>{for(let i=buttons.length;i>0;i--)document.querySelector('[data-remove]').click();});
  await capture('upload-saved','#app');
  local=false;
  await page.evaluate(()=>refreshUploadConfig());
  await waitText('#upload-channel','云中转');
  await page.evaluate(()=>enqueueUploads([new File(['1234'],'cloud.dem')]));
  await page.waitForFunction(()=>!uploadQueue[1].running&&uploadQueue[1].stage==='stored');
  for(const route of ['upload','inbox']){
    for(const step of ['init','sample/chunk/0','sample/complete'])assert.ok(writes.includes(`/api/${route}/${step}`));
  }
  await page.evaluate(()=>clearInterval(uploadTimer));
  await page.waitForFunction(()=>!uploadPolling);
  await page.evaluate(()=>{
    const n=1048576;
    const stages=['uploading','downloading','analyzing','failed','duplicate','complete'];
    uploadQueue=stages.map((stage,i)=>({key:i+1,name:'example-20261212-'+(i+1)+'.dem',size:50*n,stage,sent:20*n,speed:4*n,via:'cloud',
      remote:i===1?{bytes:30*n,speed_bps:5*n}:{},job:i===2||i===5?{id:'a'.repeat(64),done:i===2?3:5,total:5}:null,
      error:i===3?'连接中断，请重试。':''}));
    uploadRecent=[{id:'s1',state:'pending',filename:'example-20261211.zip',bytes:n,size:5*n,source:'cloud'}];
    uploadHealth={puller_online:true,pending_bytes:20*n};
    renderUploadQueue();
  });
  await capture('cloud','#app');
  await capture('recent','#upload-queue');
  assert.equal(await page.$$eval('.track-row',rows=>rows.length),3);
  assert.deepEqual(errors,[]);
  console.log('Intercepted approval, cancellation, failure, recovery, upload and empty states. Mock write requests:',writes.length);
}

// Stress the columns independently of the number of current games in the archive.
async function checkDenseRows(page) {
  await page.evaluate(()=>{
    const totals={rating:{value:1.01},adr:{value:80},kd:{value:1},win_rate:{value:0}};
    const early={index:100,matches:10,detail:[],totals};
    const late={...early,index:101,totals:{...totals,win_rate:{value:1}}};
    const member={steamid:'76561198000000001',name:'很长的合成队员昵称ABCDEF',match_count:260,mvp_count:122,slump_count:101};
    const pending={id:'a'.repeat(64),started_at:'2026-12-12T01:35:00Z',players:[],status:'platform_failed',match:{}};
    blockPick=[100,101];
    document.getElementById('app').innerHTML=home([pending])+playersPage([member])+blocksSection({blocks:[early,late]});
  });
  await page.evaluate(()=>document.fonts.ready);
  for(const width of [320,390,1440]){
    await page.setViewport({width,height:900});
    const positions=await page.evaluate(()=>{
      const rect=selector=>document.querySelector(selector).getBoundingClientRect();
      const pill=document.querySelector('[data-pick-slot="1"]');
      const row=document.querySelector('.block-comparison tbody tr');
      const absolute=getComputedStyle(row.cells[1]),change=getComputedStyle(row.cells[3]);
      const cells=document.querySelectorAll('.block-comparison :is(th,td),.match-info,.player-row,.player-honors,[data-pick-slot]');
      return {
        range:pill.getAttribute('aria-label'),
        balanced:row.getBoundingClientRect().height>=48 && parseFloat(absolute.fontSize)<=18
          && parseFloat(change.fontSize)<parseFloat(absolute.fontSize)
          && Number(change.fontWeight)<Number(absolute.fontWeight),
        checkInside:pill.querySelector('svg').getBoundingClientRect().right<=pill.getBoundingClientRect().right+1,
        dateFits:rect('.match-date').right<=rect('.score').left,
        honorsFit:rect('.player-honors').right<=rect('.player-row .played').left,
        cellsFit:[...cells].every(e=>e.scrollWidth<=e.clientWidth+1),
      };
    });
    assert.deepEqual(positions,{range:'选择右侧场次，第 1001–1010 场',balanced:true,checkInside:true,dateFits:true,honorsFit:true,cellsFit:true},'Dense rows at '+width);
  }
}

// Model the space left by a phone browser, including the persistent site navigation.
async function checkShortScreen(page) {
  await page.setViewport({width:393,height:576});
  const measured=await page.evaluate(async()=>{
    const player={steamid:'76561198000000001',name:'合成队员',status:'complete'};
    const match={id:'a'.repeat(64),status:'complete',players:[player],started_at:'2026-01-01T12:57:00Z',
      match:{map_name:'de_nuke',round_count:21}};
    reportSection='summary';
    document.getElementById('app').innerHTML=reportPage({match,player,
      stats:{local_rating:{value:0.93},rws:{value:4.99},adr:60.8,k:11,d:14,a:5},
      analysis:{status:'complete',report:{summary:'合成复盘段落，检查短屏上的文字行距和底部导航。'.repeat(8)}}});
    scrollTo(0,0);
    await document.fonts.ready;
    const body=document.querySelector('.report-panel.on .summary');
    const heading=document.querySelector('.report-nav-item.on');
    const digits=[...document.querySelectorAll('.player-stats strong')];
    return {
      values:digits.map(e=>e.innerText),colors:digits.slice(0,3).map(e=>getComputedStyle(e).color),
      sizes:digits.map(e=>parseFloat(getComputedStyle(e).fontSize)),
      rowGap:parseFloat(getComputedStyle(digits[0].closest('.player-stats')).rowGap),
      bodySize:getComputedStyle(body).fontSize,
      sameFont:digits.every(e=>getComputedStyle(e).fontFamily.includes('Barlow Condensed')),
      lines:Math.floor((document.querySelector('.bottom').getBoundingClientRect().top-body.getBoundingClientRect().top)
        /parseFloat(getComputedStyle(body).lineHeight)),
      headingLarger:parseFloat(getComputedStyle(heading).fontSize)>parseFloat(getComputedStyle(body).fontSize),
      noInnerBox:getComputedStyle(body).borderLeftWidth==='0px'&&getComputedStyle(body).backgroundColor==='rgba(0, 0, 0, 0)',
    };
  });
  assert.deepEqual(measured.values,['0.93','4.99','60.8','11','14','5']);
  assert.deepEqual(measured.colors,['rgb(176, 64, 66)','rgb(176, 64, 66)','rgb(148, 96, 23)']);
  assert.deepEqual(measured.sizes,[27,27,27,20,20,20]);
  assert.equal(measured.bodySize,'15px');
  assert.ok(measured.rowGap>=10);
  assert.ok(measured.headingLarger&&measured.sameFont&&measured.noInnerBox);
  assert.ok(measured.lines>=4,`Only ${measured.lines} lines of summary clear the dock`);
}

if(require.main===module)(async()=>{
  const browser=await puppeteer.launch({headless:true,pipe:true});
  try {
    const page=await browser.newPage();
    await page.setViewport({width:390,height:900});
    page.setDefaultTimeout(8000);
    await checkStates(page,async(name,selector)=>{
      for(const width of [320,390,1440]){
        await page.setViewport({width,height:900});
        assert.ok(await page.$eval(selector,root=>document.documentElement.scrollWidth<=innerWidth&&
          root.scrollWidth<=root.clientWidth+1),name+' at '+width);
        if(process.env.COACH_TEST_SCREENSHOTS) {
          fs.mkdirSync(process.env.COACH_TEST_SCREENSHOTS,{recursive:true});
          const el=await page.$(selector);
          await el.screenshot({path:path.join(process.env.COACH_TEST_SCREENSHOTS,`${name}-${width}.png`)});
        }
      }
    });
    await checkDenseRows(page);
    await checkShortScreen(page);
  } finally {await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
module.exports=checkStates;
