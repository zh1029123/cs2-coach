// Native Node test runner; exercise the actual upload functions without build dependencies.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('src/cs2_coach/static/app.js', 'utf8');
const uploadSource = source.slice(source.indexOf('const UPLOAD_STAGE ='), source.indexOf('\nfunction matchPage('));

function setup({errors=[], loseAck=false, completeErrors=[], uploads=[]}={}) {
  let clock = 0;
  const received = new Set(), calls = {init:0, chunk:0, complete:0}, progress = [];
  const jsonResponse = (status, body) => ({status, ok:status>=200 && status<300, json:async()=>body});
  const context = vm.createContext({
    localStorage:{getItem:()=> 'test-code'}, document:{hidden:false,getElementById:()=>null},
    location:{hash:'#/upload'}, AbortController, Blob, performance:{now:()=>clock+=300},
    setTimeout:(fn,delay)=>{ if(delay<3000) queueMicrotask(fn); return 1; }, clearTimeout:()=>{},
    fetch:async(path) => {
      if(path.endsWith('/init')) { calls.init++; return jsonResponse(200,{id:'test',status:'uploading',received:[...received]}); }
      if(path.endsWith('/complete')) { calls.complete++; const status=completeErrors.shift()||200; return jsonResponse(status,status===200?{state:'stored'}:{detail:'temporary failure'}); }
      if(path==='/api/uploads') return jsonResponse(200,{uploads,puller_online:true});
      throw new Error('unexpected request '+path);
    },
    XMLHttpRequest:class {
      open(method,path) { this.path=path; this.upload={}; }
      setRequestHeader() {}
      send(blob) {
        calls.chunk++;
        if(this.upload.onprogress) { this.upload.onprogress({loaded:blob.size/2}); this.upload.onprogress({loaded:blob.size}); }
        const status=errors.shift();
        if(status==='network') { this.onerror(); return; }
        if(!status) received.add(Number(this.path.split('/').at(-1)));
        if(loseAck) { loseAck=false; this.onerror(); return; }
        this.status=status||200;
        this.responseText=JSON.stringify(status?{detail:'blocked'}:{received:[...received]});
        this.onload();
      }
    },
    snapshots:progress,
    h:value=>String(value), mb:value=>String(value),
  });
  vm.runInContext(uploadSource,context);
  vm.runInContext(`uploadConfig={local:true,chunk_bytes:4,file_concurrency:3};
    var renderQueue=renderUploadQueue;
    uploadQueue=[]; renderUploadQueue=()=>snapshots.push({sent:item?.sent,stage:item?.stage});
    var item={name:'test.dem',size:8,file:new Blob(['12345678']),mode:'analyze',done:new Set(),stage:'queued'};`,context);
  return {context,calls,progress,run:()=>vm.runInContext('uploadOne(item)',context)};
}

test('lost acknowledgement queries received chunks rather than resending', async()=>{
  const fixture=setup({loseAck:true}); await fixture.run();
  assert.equal(fixture.calls.init,2);
  assert.equal(fixture.calls.chunk,2); // Two unique chunks, no redundant first chunk.
  assert.equal(fixture.calls.complete,1);
  assert.equal(fixture.context.item.stage,'stored');
  assert.ok(fixture.progress.some(row=>row.sent===2)); // Actual progress within a chunk.
});

test('short network failures resume automatically and completion retries are idempotent',async()=>{
  const fixture=setup({errors:['network','network'],completeErrors:[500]}); await fixture.run();
  assert.equal(fixture.calls.chunk,4); // Two failures then two successful chunks.
  assert.equal(fixture.calls.complete,2);
  assert.equal(fixture.context.item.stage,'stored');
  assert.equal(fixture.context.item.sent,8);
});

for(const status of [400,401,429,507]) test(`deterministic ${status} errors stop without automatic retries`,async()=>{
  const fixture=setup({errors:[status]}); await fixture.run();
  assert.equal(fixture.calls.chunk,1);
  assert.equal(fixture.calls.complete,0);
  assert.equal(fixture.context.item.stage,'failed');
});

test('persistent network failures stop after three attempts',async()=>{
  const fixture=setup({errors:['network','network','network']}); await fixture.run();
  assert.equal(fixture.calls.chunk,3);
  assert.equal(fixture.context.item.stage,'failed');
});

test('upload history hides superseded failures and keeps successful or unrelated attempts',()=>{
  const fixture=setup();
  const rows=[
    {id:'new-ok',filename:'same.zip',state:'stored',updated_at:'2026-12-11T10:02:00Z'},
    {id:'old-bad',filename:'same.zip',state:'stored',import_status:'failed',updated_at:'2026-12-11T10:01:00Z'},
    {id:'other-bad',filename:'other.zip',state:'stored',import_status:'failed',updated_at:'2026-12-11T10:00:00Z'},
    {id:'old-ok',filename:'same.zip',state:'stored',import_status:'registered',updated_at:'2026-12-11T09:00:00Z'},
  ];
  const latest=vm.runInContext('currentUploadRows(rows)',Object.assign(fixture.context,{rows}));
  assert.deepEqual(Array.from(latest,row=>row.id),['new-ok','other-bad','old-ok']);
  const queue=[
    {key:1,name:'same.zip',stage:'failed'},
    {key:2,name:'other.zip',stage:'failed'},
    {key:3,name:'same.zip',stage:'uploading'},
    {key:4,name:'replaced-in-another-tab.zip',stage:'failed',superseded:true},
  ];
  fixture.context.queue=queue;
  const visible=vm.runInContext('visibleUploadQueue(queue)',fixture.context);
  assert.deepEqual(Array.from(visible,row=>row.key),[2,3]);
});

test('upload progress and recent records distinguish identical IDs in LAN and relay receipts', async()=>{
  const uploads=[
    {id:'shared',source:'local',filename:'same.dem',state:'stored',job:{id:'lan-match',status:'complete'}},
    {id:'shared',source:'transfer',filename:'same.dem',state:'duplicate',job:{id:'relay-match',status:'parsed_only'}},
    {id:'old-failure',source:'transfer',filename:'same.dem',state:'failed'},
    {id:'legacy',filename:'legacy.dem',state:'stored',job:{id:'legacy-match',status:'complete'}},
  ];
  const {context}=setup({uploads});
  context.host={innerHTML:''};
  context.document.getElementById=id=>id==='upload-queue'?context.host:null;
  for (const [via,stage,match,recentMatch] of [
    ['local','complete','lan-match','relay-match'],
    ['cloud','duplicate','relay-match','lan-match'],
  ]) {
    context.entry={id:'shared',via,name:'same.dem',stage:'staged',key:1};
    context.legacy={id:'legacy',via:'cloud',name:'legacy.dem',stage:'staged',key:2};
    await vm.runInContext('uploadQueue=[entry,legacy]; pollUploads()',context);
    assert.equal(context.entry.stage,stage);
    assert.equal(context.entry.job.id,match);
    assert.equal(context.legacy.job.id,'legacy-match');
    vm.runInContext('renderQueue()',context);
    assert.match(context.host.innerHTML,new RegExp(`最近上传[\\s\\S]+#/match/${recentMatch}`));
    assert.doesNotMatch(context.host.innerHTML,/失败/);
  }
});

test('a ZIP missing its end record never sends an upload request', async()=>{
  const fixture=setup();
  fixture.context.item.name='incomplete.ZIP';
  await fixture.run();
  assert.deepEqual(fixture.calls,{init:0,chunk:0,complete:0});
  assert.equal(fixture.context.item.stage,'failed');
  assert.match(fixture.context.item.error,/ZIP 压缩包不完整/);
  const card = vm.runInContext('uploadCard(item)',fixture.context);
  assert.doesNotMatch(card,/data-retry/);
  assert.match(card,/data-remove/);
});

test('the ZIP preflight reads only the tail and accepts a maximum-length comment', async()=>{
  const fixture=setup();
  const prefix = Buffer.alloc(131072), record = Buffer.alloc(22), comment = Buffer.alloc(65535);
  record.writeUInt32LE(0x06054b50);
  record.writeUInt16LE(comment.length,20);
  const file = new Blob([prefix,record,comment]);
  const slices = [];
  fixture.context.file = {size:file.size,slice:start=>{ slices.push(start); return file.slice(start); }};
  assert.equal(await vm.runInContext('hasZipEndRecord(file)',fixture.context),true);
  assert.deepEqual(slices,[prefix.length]);
});

test('upload history marks an archive rejected by the importer as failed',()=>{
  const fixture=setup();
  fixture.context.row={filename:'incomplete.zip',state:'stored',import_status:'failed',error:'ZIP 压缩包不完整'};
  const card = vm.runInContext('recentCard(row)',fixture.context);
  assert.match(card,/失败/);
  assert.match(card,/ZIP 压缩包不完整/);
});
