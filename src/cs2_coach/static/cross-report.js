// 已保存的跨场报告展示。
function crossmatchCard(p) {
  const cross=p.crossmatch, report=(cross||{}).report||{}, progress=p.block_progress||{};
  const icon=map=>knownMaps&&knownMaps.has('de_'+String(map||'').toLowerCase())
    ? `<img src="/static/maps/de_${h(String(map).toLowerCase())}.png" alt="" loading="lazy">`
    : '<span class="map-placeholder" aria-hidden="true">◇</span>';
  if (!cross && (globalThis.document?.body?.dataset.analysis==='no'||!(p.matches||[]).length)) return '';
  if (!cross) {
    return progress.in_progress?`<section class="card totals crossmatch" id="crossmatch-card" tabindex="-1">
      <div class="cross-head"><h2>跨场汇总</h2><span class="cross-chip">再打 ${10-progress.in_progress} 场生成</span></div></section>`:'';
  }
  const index=new Map((cross.match_index||[]).map(row=>[row.order,row]));
  const lookup=new Map((p.matches||[]).map(m=>[m.id,m]));
  const links=(item,view)=>{
    const orders=new Set(view?.orders||[]);
    for (const id of view?[]:item.evidence_ids||[]) {
      const found=(id.match(/^cross_(?:match|previous)_(\d+)$/)||[])[1];
      if (found) orders.add(Number(found));
      if (id==='cross_phase_early' || id==='cross_phase_late') {
        const sampled=cross.phase_orders?.[id]?.[item.metric] ?? cross.evidence?.[id]?.data?.metrics?.[item.metric]?.orders;
        if (Array.isArray(sampled)) {
          for (const order of sampled) if (index.has(order)) orders.add(order);
        }
      }
    }
    return [...orders].sort((a,b)=>a-b).map(order=>{
      const member=cross.match_ids?.[order-1]||index.get(order)?.match_id;
      const row=index.get(order)?.match_id===member?index.get(order):null;
      const match=lookup.get(member)||{};
      if (!match.account_steamid) return '';
      const map=String(row?.map||match.match?.map_name||'').replace(/^de_/,'').toUpperCase();
      const outcome={win:'胜',loss:'负',draw:'平'}[row?.outcome]||'';
      return `<a class="cross-match ${h(row?.outcome||'')}" href="#/match/${h(member)}/player/${h(match.account_steamid)}" title="第 ${order} 场${map?' · '+h(map):''}">
        <span class="cross-match-icon">${icon(map)}</span>
        <span class="cross-match-body"><b>${h(map||'未知地图')}</b><i>第 ${order} 场${outcome?' · '+outcome:''}</i></span></a>`;
    }).join('');
  };
  const groups=[['stable_strengths','稳定的优势',report.stable_strengths],
                ['repeated','反复出现的问题',report.repeated],
                ['improved','进步',report.improved],
                ['declined','退步',report.declined],
                ['changes','其他变化',report.changes],
                ['next_window','下阶段目标',report.next_window]];
  function finding(key,item,i) {
    if (typeof item==='string') return `<p>${h(item)}</p>`;
    const view=cross.finding_evidence?.[key]?.[i];
    const fields=[['建议',item.suggestion],['练习',item.exercise],['下场观察',item.next_match_check]];
    const paragraphs=fields.filter(([,value])=>value).map(([label,value])=>`<p><b>${label}</b><br>${h(value)}</p>`).join('');
    const detail=observationText(item);
    const facts=(view?.facts||[]).map(fact=>`<p>${h(fact)}</p>`).join('');
    return `<article class="card case cross-item"><h3>${h(item.title)}</h3>${detail}${paragraphs}${facts}<div class="cross-evidence">${links(item,view)}</div></article>`;
  }
  const groupsHtml=groups.filter(([, , list])=>list&&list.length).map(([key,title,list])=>`
    <div class="cross-group cross-${key}"><div class="group-head"><span class="group-name">${title}</span><em class="group-count">${list.length}</em></div>
      <div class="stack">${list.map((item,i)=>finding(key,item,i)).join('')}</div></div>`).join('');
  const range=cross.block_index?`第 ${(cross.block_index-1)*10+1}–${(cross.block_index-1)*10+cross.matches} 场`:`最近 ${cross.matches} 场`;
  return `<section class="card totals crossmatch" id="crossmatch-card" tabindex="-1">
    <details class="cross-details" data-key="cross-summary">
      <summary class="cross-head"><h2>跨场汇总</h2>
        <span class="cross-chip"><svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><path d="M5 3h10v14H5zM8 7h4M8 10h4M8 13h2"/></svg>${h(range)}</span>
        <span class="cross-toggle" aria-hidden="true"><svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="m5 8 5 5 5-5"/></svg></span></summary>
      <p class="summary">${h(report.summary||'')}</p>
      ${/^\/reports\/cross\/\d+\/[a-f0-9]+$/.test(cross.url||'')?`<a class="cross-full ghost" href="${h(cross.url)}">完整复盘</a>`:''}
      ${groupsHtml}
    </details></section>`;
}
