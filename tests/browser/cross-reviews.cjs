// Use an isolated candidate with the worker disabled and saved ten-match reports.
// COACH_TEST_URL=http://127.0.0.1:8001 NODE_PATH=<puppeteer node_modules> node tests/browser/cross-reviews.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const puppeteer = require('puppeteer');

const sections = {stable_strengths:'稳定的优势',repeated:'反复问题',improved:'改善迹象',declined:'退步迹象',
  changes:'观察到的变化',next_window:'下一阶段训练'};
const metricLabels = {traded_death_rate:'死亡后被队友补枪比例',opening_duel_win_rate:'首杀对枪胜率',
  survival_rate:'回合结束时存活率',kast:'有贡献或存活的回合比例'};
const phaseLabels = {cross_phase_early:'前五场',cross_phase_late:'后五场'};
const readable = text=>String(text??'').replace(/\s+/g,' ').trim();
const sortUnique = values=>[...new Set(values)].sort();
const evidenceRoute = (match,sid)=>`#/match/${match}/player/${sid}`;

function sourceHashes(orders, members, accounts) {
  return sortUnique(orders.filter(order=>members[order-1]&&accounts.has(members[order-1]))
    .map(order=>evidenceRoute(members[order-1],accounts.get(members[order-1]))));
}

function expectedEvidence(item, evidence) {
  const orders=[], facts=new Map();
  const refs=(item.evidence_ids||[]).filter(key=>Object.hasOwn(evidence,key));
  for (const ref of refs) {
    const match=/^cross_(?:match|previous)_(\d+)$/.exec(ref);
    if (match) orders.push(Number(match[1]));
    if (phaseLabels[ref]&&metricLabels[item.metric]) {
      const samples=evidence[ref]?.data?.metrics?.[item.metric]?.orders;
      if (Array.isArray(samples)) orders.push(...samples.filter(Number.isInteger));
    }
  }
  for (const claim of item.claims||[]) {
    if (!claim||!refs.includes(claim.evidence_id)||!phaseLabels[claim.evidence_id]) continue;
    const field=/^data\.metrics\.([^\.]+)\.(value|numerator|denominator|sample_matches)$/.exec(claim.path);
    if (!field||!metricLabels[field[1]]) continue;
    const metric=evidence[claim.evidence_id]?.data?.metrics?.[field[1]];
    if (Number.isFinite(claim.value)&&metric?.[field[2]]===claim.value&&Number.isFinite(metric.value)
        &&metric.value>=0&&metric.value<=1) {
      facts.set(`${phaseLabels[claim.evidence_id]} · ${metricLabels[field[1]]} `,metric.value*100);
      if (Array.isArray(metric.orders)) orders.push(...metric.orders.filter(Number.isInteger));
    }
  }
  return {orders:[...new Set(orders)].filter(n=>n>=1&&n<=10).sort((a,b)=>a-b),
    facts:[...facts].map(([label,percent])=>({label,percent}))};
}

function checkFinding(item, actual, facts) {
  const visible=readable(actual.text);
  const prose=item.detail?.trim()?['detail']:['observation','interpretation','priority_reason'];
  for (const key of ['title',...prose,'suggestion','exercise','next_match_check']) {
    if (item[key]) assert.ok(visible.includes(readable(item[key])),`A saved finding field is missing: ${key}`);
  }
  assert.ok(actual.paragraphs.every(p=>!/^(观察事实|如何理解|优先理由)/.test(readable(p))));
  assert.ok(actual.paragraphs.every(p=>!/^适用条件(?:\s|$)| · (?:分子|分母|有样本场数) /.test(readable(p))));
  for (const fact of facts) {
    const matches=actual.paragraphs.map(readable).filter(p=>{
      if (typeof fact==='string') return p===readable(fact);
      if (!p.startsWith(fact.label)) return false;
      const percent=/^([\d]+\.\d)%$/.exec(p.slice(fact.label.length));
      return percent&&Math.abs(Number(percent[1])-fact.percent)<=0.050000001;
    });
    assert.equal(matches.length,1,
      'The stored figure must appear exactly once in its finding');
  }
}

async function checkFullPage(page, row, width, player, accounts) {
  await page.setViewport({width,height:900});
  await page.waitForSelector('.cross-report-page .cross-finding');
  const shown=await page.$eval('.cross-report-page',root=>({
    overflow:document.documentElement.scrollWidth>innerWidth,
    back:root.querySelector('.cross-title a')?.getAttribute('href'),
    heading:root.querySelector('.cross-title h1')?.innerText,
    sections:[...root.querySelectorAll(':scope > section')].map(section=>({
      title:section.querySelector('h2').innerText, text:section.innerText,
      findings:[...section.querySelectorAll('.cross-finding')].map(article=>({text:article.innerText,
        paragraphs:[...article.querySelectorAll(':scope > p')].map(p=>p.innerText),
        links:[...article.querySelectorAll('.cross-sources a')].map(a=>new URL(a.href).hash)})),
    })),
  }));
  assert.equal(shown.back,`/#/players/${player.steamid}`);
  assert.equal(shown.heading,`第 ${row.block_index} 组十局复盘`);
  assert.equal(shown.overflow,false);
  assert.ok(readable(shown.sections.find(s=>s.title==='总结')?.text).includes(readable(row.report.summary)));
  const sources=[];
  for (const [key,title] of Object.entries(sections)) {
    const items=row.report[key]||[];
    if (!items.length) continue;
    const section=shown.sections.find(part=>part.title===title);
    assert.ok(section,`Missing stored section ${key}`);
    for (const item of items.filter(item=>typeof item==='string'))
      assert.ok(readable(section.text).includes(readable(item)));
    const objects=items.filter(item=>item&&typeof item==='object');
    assert.equal(section.findings.length,objects.length);
    for (const [index,item] of objects.entries()) {
      const evidence=expectedEvidence(item,row.evidence||{}), actual=section.findings[index];
      checkFinding(item,actual,evidence.facts);
      assert.deepEqual(sortUnique(actual.links),sourceHashes(evidence.orders,row.match_ids,accounts));
      sources.push(...actual.links);
    }
  }
  return sortUnique(sources);
}

async function capture(page,name,selector) {
  const dir=process.env.COACH_TEST_SCREENSHOTS;
  if (!dir) return;
  fs.mkdirSync(dir,{recursive:true});
  await page.evaluate(()=>document.fonts.ready);
  const element=await page.waitForSelector(selector,{visible:true});
  await element.screenshot({path:path.join(dir,`${name}.png`)});
}

(async()=>{
  assert.ok(process.env.COACH_TEST_URL,'Set COACH_TEST_URL to the isolated, read-only candidate site');
  const base=new URL(process.env.COACH_TEST_URL).origin;
  const browser=await puppeteer.launch({headless:true,pipe:true});
  try {
    const page=await browser.newPage(), errors=[], blocked=[];
    await page.setRequestInterception(true);
    page.on('request',request=>{
      const url=new URL(request.url());
      if (!['GET','HEAD','OPTIONS'].includes(request.method())
          || (url.origin!==base&&!['data:','blob:'].includes(url.protocol))) {
        blocked.push(`${request.method()} ${url.pathname}`);
        return request.abort();
      }
      return request.continue();
    });
    page.on('pageerror',e=>errors.push(e.message));
    await page.setViewport({width:320,height:900});
    await page.goto(base+'/#/players');
    await page.waitForSelector('.player-row');
    const player=await page.evaluate(async sid=>{
      const response=await fetch('/api/players');
      if (!response.ok) throw new Error('Could not load player archive');
      const players=await response.json();
      return players.filter(p=>p.crossmatch?.url&&(!sid||p.steamid===sid)).sort((a,b)=>b.matches.length-a.matches.length)[0];
    },process.env.COACH_TEST_PLAYER||'');
    assert.ok(player,'The archive needs a player with a readable ten-match report');
    const accounts=new Map(player.matches.map(match=>[match.id,match.account_steamid]));
    await page.click(`.player-row[href="#/players/${player.steamid}"]`);
    await page.waitForSelector('.cross-details summary');
    await page.click('.cross-details summary');
    const preview=await page.$eval('.cross-details[open]',el=>el.innerText);
    assert.ok(readable(preview).includes(readable(player.crossmatch.report.summary)));
    const previewLinks=[];
    for (const key of Object.keys(sections)) {
      const items=player.crossmatch.report[key]||[];
      const stored=player.crossmatch.finding_evidence?.[key]||[];
      const articles=await page.$$eval(`.cross-details .cross-${key} article`,all=>all.map(article=>({
        text:article.innerText, paragraphs:[...article.querySelectorAll(':scope > p')].map(p=>p.innerText),
        links:[...article.querySelectorAll('.cross-match')].map(a=>new URL(a.href).hash),
      })));
      let n=0;
      for (const [index,item] of items.entries()) {
        if (typeof item==='string') { assert.ok(readable(preview).includes(readable(item))); continue; }
        if (!item) continue;
        const actual=articles[n++], view=stored[index]||{};
        assert.ok(actual,`Missing preview finding for ${key}`);
        checkFinding(item,actual,view.facts||[]);
        assert.deepEqual(sortUnique(actual.links),sourceHashes(view.orders||[],player.crossmatch.match_ids,accounts));
        previewLinks.push(...actual.links);
      }
      assert.equal(articles.length,n);
    }
    await capture(page,'cross-preview-320','.cross-details');
    const navigation=page.waitForNavigation();
    await page.click('.cross-full');
    const response=await navigation;
    assert.ok(response?.ok());
    assert.equal(new URL(page.url()).pathname,player.crossmatch.url);
    assert.deepEqual(sortUnique(await page.$$eval('.cross-sources a',all=>all.map(a=>new URL(a.href).hash))),
      sortUnique(previewLinks));
    await page.goBack();
    await page.waitForSelector('.cross-details[open]');
    const catalog=await page.evaluate(async sid=>{
      const rows=[];
      let cursor=0;
      do {
        const response=await fetch(`/api/players/${sid}/cross-reports?cursor=${cursor}`);
        if (!response.ok) throw new Error('Could not load the report catalogue');
        const body=await response.json();
        if (!Array.isArray(body.items)||!(body.next_cursor===null||Number.isInteger(body.next_cursor)&&body.next_cursor>cursor))
          throw new Error('Invalid catalogue page');
        rows.push(...body.items);
        cursor=body.next_cursor;
      } while (cursor!==null);
      return rows;
    },player.steamid);
    assert.ok(catalog.length);
    assert.equal(new Set(catalog.map(row=>row.window_id)).size,catalog.length);
    assert.deepEqual(catalog.find(row=>player.crossmatch.url.endsWith('/'+row.window_id))?.match_ids,player.crossmatch.match_ids);
    const sources=new Set();
    let linkedPage=null;
    for (const row of catalog) {
      const url=`/reports/cross/${player.steamid}/${row.window_id}`;
      assert.equal(row.match_ids.length,10);
      assert.equal(new Set(row.match_ids).size,10);
      assert.ok((await page.goto(base+url)).ok());
      for (const width of [320,390,1440]) {
        const hashes=await checkFullPage(page,row,width,player,accounts);
        if (!linkedPage&&hashes.length) linkedPage={url,hash:hashes[0]};
        for (const hash of hashes) sources.add(hash);
        if (url===player.crossmatch.url) await capture(page,`cross-full-${width}`,'.cross-report-page');
      }
    }
    assert.ok(sources.size&&linkedPage,'The archive needs findings that cite real matches');
    for (const hash of sources) {
      const match=/^#\/match\/([a-f0-9]{64})\/player\/(\d{17})$/.exec(hash);
      assert.ok(match,'Invalid personal-source link');
      assert.equal(match[2],accounts.get(match[1]),'Source must use the account that played that match');
    }
    assert.deepEqual(await page.evaluate(async hashes=>{
      const wrong=[];
      for (const hash of hashes) {
        const [, , key, , account]=hash.split('/');
        const response=await fetch(`/api/matches/${key}/players/${account}`);
        if (!response.ok || (await response.json()).player?.steamid!==account) wrong.push(hash);
      }
      return wrong;
    },[...sources]),[]);
    assert.ok((await page.goto(base+linkedPage.url)).ok());
    await Promise.all([page.waitForNavigation(),page.click(`.cross-sources a[href="/${linkedPage.hash}"]`)]);
    await page.waitForSelector('.named-player .nickname');
    assert.equal(new URL(page.url()).hash,linkedPage.hash);
    assert.deepEqual(errors,[]);
    assert.deepEqual(blocked,[],'Browser attempted a write or a different origin');
    console.log('Checked %d full reports and %d distinct personal sources at three widths.',catalog.length,sources.size);
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1});
