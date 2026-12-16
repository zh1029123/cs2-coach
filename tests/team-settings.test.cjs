const test=require('node:test');
const assert=require('node:assert/strict');
const {readFileSync}=require('node:fs');
const vm=require('node:vm');

function client(dataset={}) {
  const events={addEventListener(){}};
  const document={...events,body:{dataset},getElementById:()=>events};
  const browser=vm.createContext({window:events,document,navigation:{backInfo:path=>({route:path,label:'比赛'})}});
  for (const file of ['app','settings','player-stats']) {
    vm.runInContext(readFileSync('src/cs2_coach/static/'+file+'.js','utf8'),browser);
  }
  return browser;
}

test('first installation guides a local admin through setup before uploading',()=>{
  const ctx=client({local:'yes',setup:'needed'});
  assert.match(ctx.home([]),/href="#\/settings"/);
  assert.match(ctx.uploadPage(),/设置战队/);
  assert.doesNotMatch(ctx.uploadPage(),/id="upload-input"/);
  const remote=client({local:'no',setup:'needed'});
  assert.doesNotMatch(remote.home([]),/#\/settings/);
});

test('first setup selects upload and keeps the return path to the empty home',()=>{
  const location={hash:'#/matches'};
  const history={replaceState(state,_,path){this.state=state;location.hash=path;}};
  history.pushState=history.replaceState;
  let click;
  const document={addEventListener(_,listener){click=listener;}};
  const ctx=vm.createContext({location,history,document,window:{addEventListener(){}},
                              crypto:require('node:crypto').webcrypto});
  vm.runInContext(readFileSync('src/cs2_coach/static/navigation.js','utf8'),ctx);
  function visit(path) {
    const link={getAttribute:()=>path,hasAttribute:()=>false,closest:()=>null};
    click({target:{closest:()=>link},button:0,preventDefault(){}});
    assert.equal(history.state.coach.tab,'upload');
  }
  visit('#/settings');
  assert.equal(history.state.coach.parent.route,'#/matches');
  visit('#/upload');
  assert.equal(history.state.coach.parent.route,'#/settings');
});

test('the local statistics workflow does not advertise paid jobs or perpetual progress',()=>{
  const ctx=client({local:'yes',setup:'ready',analysis:'no'});
  const html=ctx.uploadPage();
  assert.match(html,/maxlength="128"/);
  assert.match(html,/仅在本地统计/);
  assert.doesNotMatch(html,/inputmode="numeric"|自动解析并生成单场报告/);
  const match={id:'a'.repeat(64),status:'parsed_only',players:[{status:'awaiting_analysis'}]};
  ctx.fixture=match;
  assert.equal(vm.runInContext('busy(fixture)',ctx),false);
  assert.doesNotMatch(ctx.matchCard(match),/人完成|等待分析|仅解析/);
  assert.equal(ctx.weaponImage({icon:'test.webp',name:'sample'}),'');
});

test('bulk roster input retains full decimal strings, optional names, CSV and numeric links',()=>{
  const ctx=client();
  const result=ctx.rosterPaste('steamid,nickname\r\n76561198000000001,甲\r\nhttps://steamcommunity.com/profiles/76561198000000002/ Test Name\n76561198000000003');
  assert.deepEqual(JSON.parse(JSON.stringify(result)),[
    {steamid:'76561198000000001',display_name:'甲'},
    {steamid:'76561198000000002',display_name:'Test Name'},
    {steamid:'76561198000000003',display_name:''},
  ]);
  assert.throws(()=>ctx.rosterPaste('https://steamcommunity.com/id/example'),/17 位/);
  assert.throws(()=>ctx.rosterPaste('7.6561198e16'),/17 位/);
  assert.doesNotMatch(ctx.rosterLine({display_name:'"><svg>'}),/<svg>/);
});

test('configured award names stay escaped in labels and cards after changes',()=>{
  const site={slumpLabel:'<x>'},ctx=client(site);
  assert.match(ctx.playerHonors({slump_count:2}),/&lt;x&gt;/);
  site.slumpLabel='低迷';
  assert.match(ctx.playerHonors({slump_count:2}),/低迷/);
  assert.match(ctx.playersPage([],undefined),/低迷/);
});
