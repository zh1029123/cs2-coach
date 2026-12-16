// 页面依赖加载完成后再绑定导航并启动轮询。
navigation.bind(()=>renderedEntry!==navigation.id?navigation.view():({scroll:window.scrollY,playerSort,matchFilters:{...matchFilters},blockPick:blockPick.slice(),
  reportSection,trendMetric,trendOrder,weaponPick,heatPick:{...heatPick},utilityPick:{...utilityPick},
  opened:[...document.querySelectorAll('details[open][data-key]')].map(d=>d.dataset.key)}),load);
document.addEventListener('click',event=>{if(event.target.closest?.('[data-reload]')) load();});
document.addEventListener('visibilitychange',()=>{ if(!document.hidden) load(); });
window.addEventListener('focus',()=>{ if(pollTimer&&!document.hidden) load(); });
load();schedule();
