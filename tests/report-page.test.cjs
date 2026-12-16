// Exercise the shipped page renderer with the same JSON shapes returned by the read API.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const test = require('node:test');
const vm = require('node:vm');

function page(data) {
  const events = {addEventListener() {}};
  const context = vm.createContext({
    document: {...events, getElementById: () => events},
    window: events,
    navigation: {backInfo: route => ({route, label: '比赛详情'})},
  });
  vm.runInContext(fs.readFileSync('src/cs2_coach/static/app.js', 'utf8'), context);
  return context.reportPage(data);
}

const base = {
  match: {id: 'a'.repeat(64), match: {map_name: 'de_nuke', round_count: 24}},
  player: {name: '合成选手', steamid: '76561198000000001', status: 'complete'},
  stats: {k: 0, a: 0, adr: 0},
};

test('a saved summary remains readable when older optional sections are absent', () => {
  const html = page({...base, analysis: {status: 'complete', report: {summary: '已保存的总结'}}});
  assert.match(html, /已保存的总结/);
  assert.match(html, /<small>击杀<\/small><strong[^>]*>0<\/strong>/);
  assert.doesNotMatch(html, /undefined|null|暂无关键回合|暂无行动建议/);
});

test('a case title loses only the round prefix duplicated by its own evidence', () => {
  const cases = ['第 3 回合：保住优势', '第3回合: 进点', '第 4 回合：另一处观察', '第三次尝试']
    .map(title => ({title, evidence_id: 'event', observation: '合成样本'}));
  cases.push({title: '第 3 回合：缺少引用', observation: '旧记录'});
  const html = page({...base, analysis: {status: 'complete', evidence: {event: {round: 3}}, report: {cases}}});
  assert.equal((html.match(/class="case-kicker"/g) || []).length, 4);
  for (const title of ['保住优势', '进点', '第 4 回合：另一处观察', '第三次尝试', '第 3 回合：缺少引用']) {
    assert.ok(html.includes('<h3>' + title + '</h3>'));
  }
});

test('older detail rows have readable labels, escaped unknown keys and real zeroes', () => {
  const features = {accuracy_by_weapon: {m4a1_silencer: {value: 0}, custom_item: {value: .5}, '<x>': {value: null}}};
  const html = page({...base, features});
  assert.match(html, /M4A1-S<\/span><span>0\.0%/);
  assert.match(html, /CUSTOM ITEM<\/span><span>50\.0%/);
  assert.match(html, /&lt;X&gt;<\/span><span>—/);
  assert.doesNotMatch(html, /m4a1_silencer|custom_item|<x>/i);
});

test('local round data is readable independently of report generation', () => {
  const features = {accuracy: {value: 0.25}, utility: {enemy_damage: 0},
    economy_by_round: [{round: 3, side: 2, equipment_value: 2500, balance: 150}]};
  for (const status of ['parsed_only', 'failed', 'complete']) {
    const analysis = status === 'complete' ? {status, report: {summary: '概要'}} : null;
    const html = page({...base, player: {...base.player, status}, features, analysis});
    assert.match(html, /枪械开火命中率<\/small><strong>25.0%/);
    assert.match(html, /对敌道具伤害<\/span><b>0<\/b>/);
    assert.match(html, /第 3 回合 · T/);
    assert.match(html, /2500/);
    assert.doesNotMatch(html, /undefined|NaN|<h3>移动与补枪/);
    assert.equal(html.includes('retry-player'), status === 'failed');
  }
});
