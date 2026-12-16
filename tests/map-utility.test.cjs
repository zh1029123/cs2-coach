const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../src/cs2_coach/static/map-view.js'), 'utf8');
const sid = '76561198000000001';
const mate = '76561198000000002';
const match = 'a'.repeat(64);
const point = {i: '1-smoke-1', h: mate, k: 'smoke', l: 'upper', r: 1, m: 0,
  x: 0.5, y: 0.5, d: '挡住视线 3 秒'};

function profile(revision) {
  return {steamid: sid, heat: {maps: []}, matches: [{id: match}],
    utility: {maps: [], squad_maps: ['de_nuke'], match_revisions: {[match]: revision}}};
}

function squad(revision) {
  return {match_revisions: {[match]: revision}, maps: [
    {map_name: 'de_nuke', match_ids: [match], layers: ['upper'], points: [point]},
  ]};
}

function page(p, get) {
  const context = vm.createContext({
    lastPayload: [p], get, knownMaps: new Set(['de_nuke']),
    location: {hash: `#/players/${sid}`},
    document: {addEventListener() {}, getElementById() { return null; }},
    h: value => String(value ?? ''), nameplateMarkup: () => '', matchDate: () => '',
    clearTimeout,
  });
  vm.runInContext(source, context);
  vm.runInContext('globalThis.readPath = utilityPathOf', context);
  return context;
}

test('a player with only teammate utility can reach the team toggle without a request on entry', async () => {
  const player = profile('first');
  const calls = [];
  const context = page(player, async url => { calls.push(url); return squad('first'); });
  const initial = context.heatmapCard(player);
  assert.match(initial, /id="heat-card"/);
  assert.match(initial, /data-utility-scope="all"/);
  assert.match(initial, /data-heat-map="de_nuke"/);
  assert.doesNotMatch(initial, /挡住视线 3 秒/);
  assert.deepEqual(calls, []);

  context.pickUtility('scope', 'all');
  await new Promise(setImmediate);
  assert.deepEqual(calls, [`/api/players/${sid}/utility`]);
  assert.match(context.heatmapCard(player), /挡住视线 3 秒/);
  context.pickUtility('scope', 'self');
  assert.doesNotMatch(context.heatmapCard(player), /挡住视线 3 秒/);
  assert.equal(calls.length, 1);
});

test('the same match ID can refresh the team index and path without showing the older response', async () => {
  const first = profile('first'), second = profile('second');
  const calls = [];
  let resolveFirstPath;
  const firstPath = new Promise(resolve => { resolveFirstPath = resolve; });
  const key = `${mate}:${point.i}`;
  const output = (revision, x) => ({revision, paths: {[key]: [[x, 0.3], [0.5, 0.5]]}, affected: {}});
  const context = page(first, async url => {
    calls.push(url);
    if (url === `/api/players/${sid}/utility`) return squad(calls.length === 1 ? 'first' : 'second');
    if (calls.length === 2) return firstPath;
    return output('second', 0.4);
  });
  context.heatmapCard(first);
  context.pickUtility('scope', 'all');
  await new Promise(setImmediate);
  const pending = context.ensureUtilityPath(point);

  context.lastPayload = [second];
  context.heatmapCard(second);
  await new Promise(setImmediate);
  assert.equal(context.readPath(point), null);
  await context.ensureUtilityPath(point);
  assert.equal(context.readPath(point)[0][0], 0.4);

  resolveFirstPath(output('first', 0.2));
  await pending;
  assert.equal(context.readPath(point)[0][0], 0.4);
  assert.deepEqual(calls, [`/api/players/${sid}/utility`, `/api/matches/${match}/utility`,
    `/api/players/${sid}/utility`, `/api/matches/${match}/utility`]);
});
