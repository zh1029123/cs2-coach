// Run against a populated, worker-disabled instance. Only same-origin GETs are allowed.
const assert = require('node:assert/strict');
const puppeteer = require('puppeteer');

async function verify() {
  const browser = await puppeteer.launch({headless:true, pipe:true});
  try {
    const origin = new URL(process.env.COACH_TEST_URL).origin;
    const page = await browser.newPage();
    await page.setRequestInterception(true);
    page.on('request', req=>req.method()==='GET' && new URL(req.url()).origin===origin ? req.continue() : req.abort());
    await page.goto(origin+'/#/matches');
    await page.waitForSelector('.match-card');
    const result = await page.evaluate(async()=>{
      const checked={}, different={}, counts={};
      const add=(bag,key,n=1)=>{bag[key]=(bag[key]||0)+n;};
      function expect(name, actual, expected) {
        add(checked,name);
        if (actual!==expected) add(different,name);
      }
      const fragment=document.createElement('template');
      function render(html) {
        fragment.innerHTML=html;
        expect('finite',/\b(?:NaN|Infinity|undefined|null)\b/.test(fragment.content.textContent),false);
        return fragment.content;
      }
      function fmt(value,digits) {
        return Number.isFinite(value)?value.toLocaleString('en-US',{
          minimumFractionDigits:digits,maximumFractionDigits:digits,useGrouping:false}):'—';
      }
      function checkRating(node,value) {
        const text=node?.textContent;
        if (!Number.isFinite(value)) return expect('empty Rating',text,'—');
        expect('Rating digits',text,fmt(value,text?.split('.')[1]?.length||2));
        expect('Rating threshold',Number(text)>=1,value>=1);
        expect('Rating color',node?.classList.contains(value>=1?'rating-good':'rating-bad'),true);
      }
      function checkScores(node,s) {
        checkRating(node.querySelector('strong.rating'),s.local_rating?.value);
        for (const [key,value,digits] of [['adr',s.adr,1],['rws',s.rws?.value,2],
          ['kills',s.k,0],['deaths',s.d,0],['assists',s.a,0]]) {
          expect(key,node.querySelector('strong.'+key)?.textContent,fmt(value,digits));
        }
      }
      function refs(item,found) {
        if (!item||typeof item!=='object') return;
        for (const [k,v] of Object.entries(item)) {
          if (k==='evidence_ids' && Array.isArray(v)) v.forEach(id=>found.add(id));
          else refs(v,found);
        }
      }
      function checkReport(data) {
        const {analysis:a,stats:s}=data;
        const dom=render(reportPage(data));
        checkScores(dom,s);
        if (a?.status!=='complete') return;
        add(counts,'reports');
        add(counts,'panels',dom.querySelectorAll('.report-block').length);
        const used=new Set();
        refs(a.report,used);
        for (const id of used) {
          const e=a.evidence?.[id];
          expect('citation exists',Boolean(e),true);
          if (e && !hiddenEvidence(e) && e.status!=='no_data') {
            expect('citation renders',Boolean(evidenceBox(e)),true);
          }
        }
        for (const e of Object.values(a.evidence||{})) {
          add(counts,'saved evidence');
          if (hiddenEvidence(e)) {
            expect('background stays hidden',evidenceBox(e),'');
            continue;
          }
          const text=evidenceText(evidenceSpec(e));
          expect('evidence finite',/\b(?:NaN|Infinity|undefined|null)\b/.test(text),false);
          if (e.status==='no_data') continue;
          if (e.unit==='round') {
            const d=e.data;
            expect('round KDA',text.includes([d.k,d.d,d.a].join('/')),true);
            if (d.live_damage!=null) expect('round damage',text.includes('交战伤害 '+d.live_damage),true);
          }
          if (e.unit==='ratio' && e.value!=null) {
            const raw=e.denominator>0 && Number.isFinite(e.numerator) ? e.numerator/e.denominator : e.value;
            expect('fraction unit',text,fmt(raw*100,1)+'%');
          }
        }
      }
      const jobs=(await get('/api/matches')).filter(m=>m.statistics_eligible);
      let index=0;
      async function read() {
        while (index<jobs.length) {
          const m=await get('/api/matches/'+jobs[index++].id);
          add(counts,'matches');
          const cards=render(matchPage(m)).querySelectorAll('.player-card');
          expect('team size',cards.length,m.players.length);
          for (const [i,p] of m.players.entries()) {
            if (!p.stats || p.status==='absent') continue;
            checkScores(cards[i],p.stats);
            const single=await get('/api/matches/'+m.id+'/players/'+p.steamid);
            expect('account',single.player.steamid,p.steamid);
            expect('same statistics',JSON.stringify(single.stats),JSON.stringify(p.stats));
            checkReport(single);
          }
        }
      }
      await Promise.all([read(),read()]);
      const mean=arr=>{const v=arr.filter(Number.isFinite);return v.length?v.reduce((a,b)=>a+b)/v.length:null;};
      const scaled=(q,n,d,key='value')=>q?.[key]==null?null:q[d]>0 && Number.isFinite(q[n])?q[n]/q[d]:q[key];
      function checkMetrics(view,t) {
        const nodes=view.querySelectorAll('.metric-grid .mcell b');
        const metrics=[['adr',1],['kd',2],['win_rate',1,'%'],['headshot_rate',1,'%'],['clutch_rate',1,'%'],['opening_kills',2]];
        for (const [i,[name,places,suffix]] of metrics.entries()) {
          const v=t[name]?.value;
          expect('metric '+name,nodes[i]?.textContent,v==null?'—':fmt(v*(suffix?100:1),places)+(suffix||''));
        }
      }
      for (const p of await get('/api/players')) {
        add(counts,'profiles');
        const profile=render(playerTotals(p));
        checkMetrics(profile,p.totals);
        checkRating(profile.querySelector('.hero-main b'),mean(p.trends.metrics.rating.points.map(t=>t.value)));
        const blocks=displayBlocks(p);
        for (const [bidx,block] of blocks.entries()) {
          add(counts,'blocks');
          const dom=render(blockView(block));
          checkRating(dom.querySelector('.hero-main b'),mean(block.detail.map(d=>d.rating)));
          checkMetrics(dom,block.totals);
          const cells=dom.querySelectorAll('.block-chip');
          expect('block count',cells.length,block.detail.length);
          block.detail.forEach((d,i)=>{
            checkRating(cells[i].querySelector('.rating-value'),d.rating);
            if (d.account_steamid) expect('original account',cells[i].getAttribute('href'),
              '#/match/'+d.match_id+'/player/'+d.account_steamid);
          });
          for (const later of blocks.slice(bidx+1)) {
            add(counts,'comparisons');
            for (const tr of render(blockCompare(block,later)).querySelectorAll('tbody tr')) {
              const [from,to,change]=[...tr.querySelectorAll('td')].map(td=>td.textContent);
              if ([from,to].includes('—')) {expect('empty delta',change,'—');continue;}
              const delta=parseFloat(to)-parseFloat(from);
              expect('displayed delta',Math.abs(parseFloat(change.replace('−','-'))-delta)<1e-7,true);
              if (delta) {
                const good=tr.querySelector('th').textContent==='蛆'?delta<0:delta>0;
                expect('change color',tr.lastElementChild.classList.contains(good?'t-green':'t-red'),true);
              }
            }
          }
        }
        for (const row of p.weapons.weapons) {
          add(counts,'weapons');
          const cells=[...render(weaponMetricsHtml(row)).querySelectorAll('.wmetric')];
          const actual=Object.fromEntries(cells.map(el=>[el.querySelector('i').textContent,el.querySelector('b').textContent]));
          expect('weapon kills',actual['击杀'],fmt(row.kills,0));
          const kd=scaled(row.kd,'kills','deaths');
          if (kd!=null) expect('held K/D',actual['K/D'],fmt(kd,2));
          else if (row.kd?.deaths===0 && row.coverage?.kd_matches) expect('zero deaths',actual['K/D'],'未阵亡');
          const adr=scaled(row.adr,'damage','rounds'),ms=scaled(row.ttk_ms,'sum_ms','samples','mean');
          if (adr!=null) expect('weapon ADR',actual.ADR,fmt(adr,1));
          if (ms!=null) expect('timing',actual['标记至击杀'],fmt(ms,0)+' ms');
          for (const [key,label] of [['headshot_rate','爆头率'],['accuracy','命中率']]) {
            const fraction=scaled(row[key],'numerator','denominator');
            expect(label,actual[label],fraction==null?undefined:fmt(fraction*100,1)+'%');
          }
        }
        for (const [key,series] of Object.entries(p.trends.metrics)) {
          trendMetric=key;
          const values=series.points.map(row=>row.value);
          for (const point of series.points) {
            add(counts,'points');
            const v=render(trendReading(p,series,point));
            if (key==='rating') checkRating(v.querySelector('.trend-stat b'),point.value);
            else expect('point value',v.querySelector('.trend-stat b')?.textContent,fmt(point.value,2));
            const recent=values.slice(Math.max(0,point.order-10),point.order);
            expect('trend mean',trendAverage(series,point.order,10),mean(recent));
            const m=p.matches.find(r=>r.id===point.match_id);
            expect('trend target',v.querySelector('a')?.getAttribute('href'),trendMatchUrl(point.match_id,m.account_steamid));
          }
        }
      }
      return {counts,checked,different};
    });
    console.log(JSON.stringify(result));
    assert.ok(result.counts.profiles && result.counts.reports);
    assert.deepEqual(result.different,{});
  } finally {
    await browser.close();
  }
}

verify().catch(error=>{console.error(error.message);process.exitCode=1;});
