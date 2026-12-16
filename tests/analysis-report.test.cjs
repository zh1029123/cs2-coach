// Pure rendering checks; no browser, network, private fixtures or AI calls.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');

const source = fs.readFileSync('src/cs2_coach/static/app.js', 'utf8');
const crossSource = source.slice(source.indexOf('function observationText('),source.indexOf('function findings('))
  + fs.readFileSync('src/cs2_coach/static/cross-report.js','utf8');
const h = value => String(value ?? '').replace(/[&<>"']/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

test('home keeps valid matches with failed AI reports and hides import and parse failures', () => {
  const code = source.slice(source.indexOf('function filteredMatches('), source.indexOf('function matchHonors('));
  const context = vm.createContext({h,teamSummary:() => '', matchCard:match => match.id,outcome:m=>m.outcome});
  vm.runInContext(code, context);
  const html = context.home([
    {id:'parse-failed',status:'failed',players:[]},
    {id:'valid-match',status:'failed',players:[{status:'failed'}]},
  ],null);
  assert.match(html,/valid-match/);
  assert.match(html,/1 场/);
  assert.doesNotMatch(html,/parse-failed|private-upload\.zip|import failed/);
  assert.doesNotMatch(html,/分析方式尚未配置|worker-heartbeat|技术错误/);
});

test('round overview shows meaningful counts and round labels without sample notes', () => {
  const code = source.slice(source.indexOf('const EVIDENCE_GROUP ='), source.indexOf('const EVIDENCE_EVENT ='));
  const context = vm.createContext({number: String, pct: String});
  vm.runInContext(code + '\nthis.render = EVIDENCE_GROUP.round_patterns;', context);
  const text = context.render({damage_free_deaths: {label:'零有效伤害阵亡',numerator:2,denominator:12,value:2/12,rounds:[2,9]},
                              opening_kills: {label:'拿到首杀的回合',value:null,rounds:[]}});
  assert.match(text, /零有效伤害阵亡 2 回合（第 2、9 回合）/);
  assert.doesNotMatch(text, /拿到首杀的回合|暂无样本/);
  assert.doesNotMatch(text, /damage_free|opening_kills|null/);
});

test('the home filter combines actual map and result, without changing recorded rows', () => {
  const ctx=vm.createContext({h,teamSummary:()=>'',matchCard:m=>m.id,outcome:m=>m.outcome});
  vm.runInContext(source.slice(source.indexOf('function filteredMatches('),source.indexOf('function matchHonors(')),ctx);
  const m=(id,map,outcome)=>({id,match:{map_name:map},outcome,status:'complete',players:[]});
  const data=[m('win-mirage','de_mirage','win'),m('lose-mirage','de_mirage','loss'),m('win-nuke','de_nuke','win')];
  let html=ctx.home(data,null,{map:'de_mirage',result:'win'});
  assert.match(html,/win-mirage/);assert.doesNotMatch(html,/lose-mirage|win-nuke/);
  html=ctx.home(data,null,{map:'de_nuke',result:'draw'});
  assert.match(html,/清除筛选/);assert.match(html,/0 场/);
  assert.equal(data.length,3);
});

test('empty findings do not add defensive copy', () => {
  const code = source.slice(source.indexOf('function findings('), source.indexOf('function metricCard('));
  const context = vm.createContext({h});
  vm.runInContext(code, context);
  assert.equal(context.findings([], {}, 'good'), '');
  assert.equal(context.findings([], {}, 'improve'), '');
});

test('flash evidence counts flashes rather than every grenade', () => {
  const code = source.slice(source.indexOf('const EVIDENCE_GROUP ='), source.indexOf('const EVIDENCE_EVENT ='));
  const context = vm.createContext({number:v=>v==null?'—':String(v),pct:String});
  vm.runInContext(code + '\nthis.render = EVIDENCE_GROUP.utility_flash;', context);
  const text = context.render({throws:{flashbang:4,smokegrenade:6,hegrenade:2},enemy_blind_events:3,
                              enemy_blind_seconds_sum:7,flash_assists:null,friendly_or_self_blind_events:1});
  assert.match(text,/投掷闪光 4 颗/); assert.doesNotMatch(text,/12 颗/);
  assert.match(text,/闪光助攻 — 次/);
});

test('phase comparisons link every participating match and escape report text', () => {
  const context = vm.createContext({h, knownMaps:new Set()});
  vm.runInContext(crossSource, context);
  const rows = Array.from({length:10}, (_,i) => ({order:i+1,match_id:String(i+1).padStart(64,'0'),map:'de_mirage',outcome:'win'}));
  const html = context.crossmatchCard({matches:rows.map(r=>({id:r.match_id,account_steamid:'76561198000000001'})),
    crossmatch:{matches:10,block_index:1,match_index:rows,phase_orders:{cross_phase_early:{opening:[1,2,3,4,5]},cross_phase_late:{opening:[6,7,8,9,10]}},report:{summary:'<img src=x>',repeated:[],next_window:[],
      improved:[{title:'首杀对枪前后比较',metric:'opening',observation:'仅供检索',detail:'<script>bad()</script>',evidence_ids:['cross_phase_early','cross_phase_late']}]}}});
  assert.equal((html.match(/href="#\/match\//g)||[]).length,10);
  assert.match(html,/第 1 场/); assert.match(html,/第 10 场/);
  assert.match(html,/&lt;script&gt;/); assert.doesNotMatch(html,/<script>|仅供检索|观察事实/);
});

test('personal findings show the complete paragraph once, with escaped legacy fallback', () => {
  const code = source.slice(source.indexOf('function observationText('), source.indexOf('function metricCard('));
  const context=vm.createContext({h,evidenceDetails:()=>''}); vm.runInContext(code,context);
  const html=context.findings([{title:'核对过程',observation:'<事实>',interpretation:'解释',applicability:'仅本场',
    priority_reason:'多次出现',detail:'你追平了<比分>。',evidence_ids:[],confidence:'tentative'}],{},'improve');
  assert.equal((html.match(/你追平了&lt;比分&gt;。/g)||[]).length,1);
  assert.doesNotMatch(html,/观察事实|如何理解|优先理由|仅本场|多次出现|事实|解释|<比分>/);
  assert.equal(context.observationText({observation:'<事实>',interpretation:'解释',priority_reason:'解释'}),
    '<p>&lt;事实&gt;</p><p>解释</p>');
  assert.match(context.findings([{title:'旧报告',detail:'旧版正文',evidence_ids:[]}],{},'good'),/旧版正文/);
});

test('new cross sections and process evidence stay readable and escape text', () => {
  const context=vm.createContext({h,knownMaps:new Set()});
  vm.runInContext(crossSource,context);
  const item={title:'可见变化',observation:'<事实>',interpretation:'解释',applicability:'仅这十场',evidence_ids:[]};
  const html=context.crossmatchCard({matches:[],crossmatch:{matches:10,report:{summary:'概括',
    stable_strengths:[item],declined:[item],changes:[item]}}});
  assert.match(html,/稳定的优势/); assert.match(html,/退步/); assert.match(html,/其他变化/);
  assert.match(html,/&lt;事实&gt;/); assert.doesNotMatch(html,/<事实>/);
  const code=source.slice(source.indexOf('const EVIDENCE_GROUP ='),source.indexOf('// 旧报告没有 unit'));
  const c=vm.createContext({number:v=>v==null?'—':String(v),pct:String});
  vm.runInContext(code+'\nthis.group=EVIDENCE_GROUP;this.event=EVIDENCE_EVENT;',c);
  const round={unit:'round',data:{side:'CT',k:2,d:0,a:0,live_damage:170}};
  assert.doesNotMatch(c.evidenceText(round),/开局|本回合/);
  assert.match(c.evidenceText({...round,score_before:[0,0],won:false}),/开局 0 比 0 · 本回合负/);
  assert.match(c.evidenceText({...round,score_before:[14,15],won:true}),/开局 14 比 15 · 本回合胜/);
  assert.match(c.group.round_patterns({assist:{label:'助攻',numerator:2,value:0.5,won_rounds:[1]}}),/赢下 1 回合/);
  assert.match(c.group.personal_process({death_facts:{numerator:2,denominator:10},event_counts:{opening_kill:3}}),/未造成敌伤 2 次/);
  assert.doesNotMatch(c.group.personal_process({death_facts:{numerator:2,denominator:10},event_counts:{opening_kill:3}}),/10 次/);
  const text=c.event.personal_process({kind:'death',firing_damage_state:'no_fire_no_damage',firearm_shots_before_death:0,enemy_damage_before_death:0,bomb_planted_before_tick:null});
  assert.match(text,/本回合未开火/); assert.match(text,/此前下包未知/); assert.doesNotMatch(text,/no_fire|firing_damage/);
});

function trendContext(extra={}) {
 const noop={addEventListener(){}};
 const context=vm.createContext({document:{...noop,getElementById:()=>noop},window:noop,...extra});
 vm.runInContext(source,context);
 vm.runInContext(fs.readFileSync('src/cs2_coach/static/player-stats.js','utf8'),context);
 return context;
}

test('Rating and RWS keep one continuous series and use all readings in the window',()=>{
 for (const key of ['rating','rws']) {
  const context=trendContext();
  const points=[1,1.2,2,2.2].map((value,i)=>({order:i+1,value,version:i<2?'old_v2':'new_v3',match_id:String(i)}));
  const series={label:key,points};
  const html=context.trendCard({trends:{metrics:{[key]:series}}});
  for (const kind of ['trend-line','trend-average']) {
   const lines=[...html.matchAll(new RegExp(`class="${kind}" points="([^"]+)"`,'g'))];
   assert.deepEqual(lines.map(line=>line[1].split(' ').map(pair=>pair.split(',')[0])),[['0.00','33.33','66.67','100.00']]);
  }
  assert.equal(context.trendAverage(series,4,2),2.1);
  assert.match(html,/id="trend-average-value"[^>]*>1\.60</);
  assert.doesNotMatch(html,/old_v|new_v|V\d|版本|查看场次|<select|<option/);
 }
});

test('the active trend point opens the recorded match account and shows the date, score and metric',()=>{
 const context=trendContext();
 const points=[{order:1,match_id:'first',value:1.22},{order:2,match_id:'second',value:null},
  {order:3,match_id:'third',value:1.22}];
 const html=context.trendCard({
  matches:[{id:'third',account_steamid:'1234',match_date:'2026-01-02',match:{map_name:'de_nuke',
   teams:[{score:6,tracked_steamids:[]},{score:13,tracked_steamids:['1234']}]}}],
  trends:{metrics:{rating:{label:'Rating',points}}},
 });
 for (const text of ['第 3 场','NUKE','2026/01/02','13<span class="divider">:</span>6','1.22','href="#/match/third/player/1234"']) assert.ok(html.includes(text),text);
 assert.match(html,/class="trend-dot" cx="100.00" cy="50.00"/);
 assert.doesNotMatch(html,/class="trend-line"|查看报告|查看场次/);
 assert.doesNotMatch(context.trendReading({}, {label:'Rating'},points[1]),/href=|<a |undefined/);
});
test('profile cross review includes saved coaching and the same verified figures and links as the full review', () => {
  const context = vm.createContext({h, knownMaps:new Set()});
  vm.runInContext(crossSource, context);
  const matches = [1,2,3].map(n=>({id:String(n).padStart(64,'0'),account_steamid:'76561198000000001',match:{map_name:'de_nuke'}}));
  const item = {title:'交战',observation:'从中路先接敌。',interpretation:'两人距离过远。',suggestion:'下场缩短接枪距离。',
    applicability:'隐藏的编辑说明',evidence_ids:['cross_match_2']};
  const html=context.crossmatchCard({matches,crossmatch:{matches:3,match_ids:matches.map(m=>m.id),
    finding_evidence:{improved:[{orders:[1,3],facts:['前五场 · 首杀对枪胜率 60.0%']}]},report:{improved:[item]}}});
  for (const text of ['从中路先接敌。','两人距离过远。','下场缩短接枪距离。','60.0%']) assert.ok(html.includes(text),text);
  assert.ok(!html.includes(item.applicability));
  assert.deepEqual(matches.map(m=>html.includes('#/match/'+m.id+'/player/'+m.account_steamid)),[true,false,true]);
});

test('selection updates the match and rolling mean when a game has no reading',()=>{
 const points=[1.75,null,2.75].map((value,i)=>({order:i+1,match_id:String(i+1),value}));
 const series={label:'ADR',points};
 const player={trends:{metrics:{adr:series}}};
 const reading={},average={};
 const context=trendContext({document:{addEventListener(){},getElementById:id=>({'trend-reading':reading,'trend-average-value':average})[id]||{addEventListener(){}}},currentPayloadPlayer:()=>player});
 const chart={setAttribute(){},querySelector:q=>q==='.trend-guide'?{setAttribute(){}}:null};
 assert.match(context.trendCard(player),/id="trend-average-value"[^>]*>2.25</);
 context.selectTrendMatch(chart,2);
 assert.equal(average.textContent,'1.75');
 assert.match(reading.innerHTML,/第 2 场[\s\S]*>—<\/b>/);
 assert.equal(context.trendAverage(series,2,1),null);
 assert.equal(context.trendAverage({points:Array.from({length:11},(_,i)=>({value:i}))},11,10),5.5);
});

test('archived clutch counts and trade seconds render with the same units as new evidence', () => {
  const code=source.slice(source.indexOf('const EVIDENCE_GROUP ='),source.indexOf('function evidenceBox'));
  const c=vm.createContext({number:(v,d)=>v==null?'—':v.toFixed(d)});
  vm.runInContext(code,c);
  const render=row=>c.evidenceText(c.evidenceSpec(row));
  const old={label:'按难度记录的残局',unit:'group',data:{
    '1v1':{numerator:0,denominator:1},'1v2':{numerator:2,denominator:3},'1v3':{numerator:0,denominator:0}}};
  assert.equal(render(old),'1v1 1 次，赢下 0 次 · 1v2 3 次，赢下 2 次');
  assert.equal(render({...old,kind:'clutches_by_size'}),render(old));
  assert.equal(render({label:'补枪事件平均延迟',unit:'group',data:.265625}),'0.3 秒');
  assert.equal(render({unit:'round',data:{k:0,d:1,a:0,damage:23}}),'0/1/0 · 总伤害 23');
  assert.equal(render({unit:'round',data:{side:'CT',k:1,d:1,a:0,live_damage:0,post_round_damage:23}}),
    'CT · 1/1/0 · 交战伤害 0 · 回合结束后伤害 23');
});
