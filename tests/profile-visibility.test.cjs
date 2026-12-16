const test=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const {readFileSync}=require('node:fs');
const {resolve}=require('node:path');
const root=resolve('src/cs2_coach/static');
const app=readFileSync(root+'/app.js','utf8');
const stats=readFileSync(root+'/player-stats.js','utf8');
const noop={addEventListener(){}};
const ctx=vm.createContext({document:{...noop,body:{dataset:{slumpLabel:'蛆'}},getElementById:()=>noop},window:noop});
vm.runInContext(app,ctx);
vm.runInContext(stats,ctx);

test('career and segment show one Rating using all recorded matches, including zero',()=>{
 const rating={status:'mixed_versions',value:null,versions:{local_linear_v2:{value:1.2,matches:39},hltv_2_1_flavor_local_v1:{value:1.235,matches:73}}};
 const html=ctx.ratingHero({totals:{rating}});
 assert.equal((html.match(/<b /g)||[]).length,1);
 assert.match(html,/>1\.22<\/b>/);
 assert.doesNotMatch(html,/版本|V\d|旧版|近似|local_|hltv_|\d+ 场/);
 const values=[null,1.2,0,1.8];
 assert.equal(ctx.scoreMean({trends:{metrics:{rating:{points:values.map(value=>({value}))}}}},'rating'),1);
 assert.equal(ctx.scoreMean({detail:values.map(rating=>({rating}))},'rating'),1);
 assert.equal(ctx.scoreMean({detail:[{rating:null}]},'rating'),null);
});
test('only fill blank frozen cells from the eligible original account, including a real zero',()=>{
 const unavailable={match_id:'b',account_steamid:'original',rating:null};
 const block={frozen:true,detail:[{...unavailable,match_id:'a',rating:1.12},unavailable,
   {...unavailable,account_steamid:'other'},{...unavailable,match_id:'c'}]};
 const matches=['a','b','c'].map(id=>({id,account_steamid:'original',statistics_eligible:id!=='c',
   players:[{steamid:'original',stats:{local_rating:{value:0}}}]}));
 const [display]=ctx.displayBlocks({matches,blocks:[block]});
 assert.deepEqual(display.detail.map(d=>d.rating),[1.12,0,null,null]);
 assert.equal(unavailable.rating,null);
 assert.equal(ctx.scoreMean(display,'rating'),0.56);
});

test('a measured zero keeps the exact deaths and count available without another visible line',()=>{
 const html=ctx.weaponMetricsHtml({kills:6,kd:{value:0,kills:0,deaths:1},coverage:{kd_matches:1}});
 assert.match(html,/title="1 场 · 0 杀 \/ 1 死"/);
 assert.match(html,/>0\.00</);
 assert.doesNotMatch(html,/开局|未阵亡/);
});

test('segment comparison presents one change across all matches',()=>{
 const block=(index,rating)=>({index,detail:[],matches:10,totals:{rating,adr:{value:70},kd:{value:1}}});
 const old=block(1,{value:1.01,versions:{local_linear_v2:{value:1.01}}});
 const recent=block(2,{value:.9,versions:{local_linear_v3:{value:.9}}});
 const html=ctx.blockCompare(old,recent);
 assert.match(html,/Rating<\/th><td class="num rating-good">1\.01<\/td><td class="num rating-bad">0\.90<\/td><td class="num cmp-change t-red">−0\.11/);
 assert.equal((html.match(/>Rating/g)||[]).length,1);
 assert.doesNotMatch(html,/local_linear|版本|V\d/);
 const mixed=block(2,{status:'mixed_versions',versions:{local_linear_v2:{value:1.10,matches:1},local_linear_v3:{value:.90,matches:3}}});
 assert.match(ctx.blockCompare(old,mixed),/Rating<\/th><td class="num rating-good">1\.01<\/td><td class="num rating-bad">0\.95<\/td><td class="num cmp-change t-red">−0\.06/);
});
test('weapon card preserves values and uses short distinct metric names',()=>{
 const row={kills:636,headshot_rate:{value:.366},accuracy:{value:null},adr:{value:null},kd:{value:null},ttk_ms:{mean:null},shots:11322,hits:2313,historical_v7:{kd:{value:1.131},adr:{value:88.17},kd_matches:86,adr_matches:86}};
 const html=ctx.weaponMetricsHtml(row);
 for(const bit of ['636','36.6%','1.13','88.2','开局 K/D','开局 ADR']) assert.ok(html.includes(bit),bit);
 assert.doesNotMatch(html,/—|实际持枪|命中率|缺少|\d+ 场/);
 const combined=ctx.weaponMetricsHtml({...row,adr:{value:91},kd:{value:1.1},coverage:{kd_matches:5,adr_matches:5}});
 for(const bit of ['>K/D<','>ADR<','1.10','91.0']) assert.ok(combined.includes(bit),bit);
 assert.doesNotMatch(combined,/开局|历史|<details|1\.13|88\.2/);
 const partial=ctx.weaponMetricsHtml({...row,adr:{value:0}});
 assert.match(partial,/>开局 K\/D</);
 assert.match(partial,/>ADR<\/i><b[^>]*>0\.0</);
 assert.doesNotMatch(partial,/开局 ADR|88\.2/);
 assert.doesNotMatch(combined,/实际持枪|实际用枪|开局主武器|样本|86 场/);
});

test('weapon K/D distinguishes a recorded zero deaths from missing coverage in both scopes',()=>{
 const row={kills:1,kd:{deaths:0,value:null},coverage:{kd_matches:0},
   historical_v7:{kd:{deaths:0,value:null},kd_matches:2}};
 const old=ctx.weaponMetricsHtml(row);
 assert.match(old,/开局 K\/D<\/i><b[^>]*>未阵亡/);
 assert.doesNotMatch(old,/历史开局数据/);
 const both=ctx.weaponMetricsHtml({...row,coverage:{kd_matches:1}});
 assert.match(both,/>K\/D<\/i><b[^>]*>未阵亡/);
 assert.doesNotMatch(both,/<details|开局 K\/D/);
 assert.doesNotMatch(ctx.weaponMetricsHtml({...row,historical_v7:null}),/K\/D|未阵亡|历史开局/);
});

test('career and segment both display one RWS mean and draw zero clutch wins at zero height',()=>{
 const noop={addEventListener(){}};
 const c=vm.createContext({document:{...noop,getElementById:()=>noop},window:noop});
 vm.runInContext(app,c);
 const totals={matches:3,results:{win:1,draw:0,loss:2},rating:{value:1},rws:{status:'mixed_versions',value:null,
   versions:{classic_local_v3:{value:8.25,matches:2},other_internal_score:{value:0,matches:1}}},adr:{value:72},kd:{value:1},
   opening_kills:{value:1},clutches:{'1v1':{won:10},'1v2':{won:0}},multikills:{}};
 const career=c.playerTotals({totals}), segment=c.blockView({detail:[],totals});
 for(const html of [career,segment]){
   const rws=html.slice(html.indexOf('RWS 场均'),html.indexOf('<div class="metric-grid">'));
   assert.match(rws,/>5\.50<\/b>/);
   assert.doesNotMatch(rws,/—|other_internal_score|旧版|版本|V\d/);
   assert.match(html,/>K\/D<\/i><b[^>]*>1\.00<\/b><\/span>/);
   assert.doesNotMatch(html,/总击杀|总阵亡|击杀数|阵亡数|口径|样本|仅供参考/);
 }
 const heights=[...career.matchAll(/<rect[^>]* height="(\d+)"[^>]*><\/svg><i>(1v\d)<\/i><b class="num">([^<]+)/g)]
    .map(([,height,label,value])=>[label,Number(height),value]);
 assert.deepEqual(heights.slice(0,3),[['1v1',32,'10'],['1v2',0,'0'],['1v3',0,'—']]);
});

test('comparison uses displayed precision, signed points and the direction of each award',()=>{
 const block=(index,win,slump)=>({index,matches:10,detail:[],honors:{mvp:index,slump},
   totals:{adr:{value:60.8},kd:{value:1},win_rate:{value:win},rws:{value:4.99}}});
 const html=ctx.blockCompare(block(1,.5001,1),block(2,.5998,2));
 assert.match(html,/class="num t-red">4\.99/);
 assert.match(html,/class="num t-amber">60\.8/);
 assert.match(html,/aria-label="\+10\.0 个百分点">\+10\.0<span class="delta-unit"/);
 assert.match(html,/MVP<\/th>[^]*?cmp-change t-green">\+1/);
 assert.match(html,/蛆<\/th>[^]*?cmp-change t-red">\+1/);
 assert.match(ctx.blockCompare(block(1,.5,2),block(2,.5,1)),/蛆<\/th>[^]*?cmp-change t-green">−1/);
 assert.doesNotMatch(html,/−0\.0<|NaN/);
});
test('single match colors and aggregate colors follow the same boundaries',()=>{
 for(const [key,values] of [['adr',[0,46.87,65.04,90.22]],['rws',[0,7,9,12]]]) {
   assert.deepEqual(values.map(n=>ctx.statColor(key,n)),['t-red','t-amber','t-green','t-violet']);
   assert.equal(ctx.statColor(key,null),'');
 }
 assert.equal(ctx.statColor('rating',1),'rating-good');
 assert.equal(ctx.statColor('rating',0),'rating-bad');
 assert.equal(ctx.statColor('rws',10,{tone_rules:{rws:[5,10,10]}}),'t-violet');
});

test('one rounding step preserves the original counts and keeps a sub-one Rating visibly below one',()=>{
 const html=ctx.weaponMetricsHtml({kills:20,kd:{kills:18,deaths:13,value:1.385},adr:{damage:240,rounds:11,value:21.82},
   headshot_rate:{numerator:6,denominator:19,value:.3158},accuracy:{numerator:31,denominator:181,value:.1715},
   ttk_ms:{mean:523.5,sum_ms:2617.3,samples:5}});
 for(const shown of ['1.38','21.8','31.6%','17.1%','523 ms']) assert.ok(html.includes(shown),shown);
 assert.match(ctx.scores({local_rating:{value:.996}}),/rating-bad">0\.996</);
 assert.match(ctx.scores({local_rating:{value:1}}),/rating-good">1\.00</);
 assert.equal(ctx.ratingNumber(.9999),'0.9999');
 assert.equal(ctx.ratingNumber(null),'—');
 assert.equal(ctx.measuredValue({value:null,n:3,d:7},'n','d'),null);
 const b=(index,value)=>({index,detail:[],matches:10,totals:{rating:{value}}});
 assert.match(ctx.blockCompare(b(1,.999),b(2,1)),/0\.999<.*1\.00<.*\+0\.001/);
});
