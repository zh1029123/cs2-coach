/* Hash routes retain native browser history; each entry owns its return path and view. */
const navigation = (() => {
  const route = () => location.hash || '#/matches';
  const valid = value => typeof value === 'string' && /^#\/(matches|players(?:\/\d+)?|upload|settings|match\/[a-f0-9]{64}(?:\/player\/\d+)?)$/.test(value);
  const section = path => path.startsWith('#/players') ? 'players' : ['#/settings','#/upload'].includes(path) ? 'upload' : 'matches';
  const label = path => path === '#/players' ? '玩家列表' : path.startsWith('#/players/') ? '个人战绩'
    : path === '#/settings' ? '战队设置' : path === '#/upload' ? '上传记录' : path.includes('/player/') ? '单场报告'
    : path.startsWith('#/match/') ? '比赛详情' : '比赛列表';
  const key = id => `coach-view:${id}`;
  const memory = new Map();
  let current;
  let capture = () => ({});
  let onChange = () => {};
  function make(path, parent=null, tab=section(path)) {
    // getRandomValues also works on LAN/public HTTP; randomUUID requires a secure context.
    const id=Array.from(crypto.getRandomValues(new Uint32Array(4)),n=>n.toString(16).padStart(8,'0')).join('');
    return {id, route:path, parent, tab};
  }
  function state() {
    const value=history.state?.coach;
    return value && value.route===route() && typeof value.id==='string' ? value : null;
  }
  function remember() {
    if (!current) return;
    const view=capture();
    memory.set(current.id,view);
    try { sessionStorage.setItem(key(current.id),JSON.stringify(view)); } catch {}
  }
  function view() {
    if(memory.has(current.id)) return memory.get(current.id);
    try { return JSON.parse(sessionStorage.getItem(key(current.id))) || {}; } catch { return {}; }
  }
  function sync() {
    if(current?.id===state()?.id && current?.route===route()) return;
    remember();
    current=state() || make(route());
    history.replaceState({...history.state,coach:current},'',route());
    onChange();
  }
  function go(path, root=false, replace=false) {
    if(!valid(path) || path===route()) return;
    remember();
    const parent=root ? null : {route:current.route,label:label(current.route)};
    const target=section(path);
    current=make(path,parent,root||target==='upload'?target:current.tab);
    history[replace?'replaceState':'pushState']({coach:current},'',path);
    onChange();
  }
  function backInfo(fallback) {
    const parent=current.parent;
    return parent && valid(parent.route) ? parent : {route:fallback,label:label(fallback)};
  }
  current=state() || make(route());
  history.replaceState({...history.state,coach:current},'',route());
  history.scrollRestoration='manual';
  window.addEventListener('popstate',sync);
  window.addEventListener('hashchange',sync);
  window.addEventListener('pagehide',remember);
  document.addEventListener('click',event=>{
    const link=event.target.closest?.('a[href^="#/"]');
    if(!link || event.defaultPrevented || event.button!==0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || link.target==='_blank') return;
    const path=link.getAttribute('href');
    if(!valid(path)) return;
    event.preventDefault();
    if(link.hasAttribute('data-back')) {
      remember();
      if(current.parent && valid(current.parent.route)) history.back();
      else go(path,true,true);
    } else go(path,!!link.closest('.bottom,.brand'));
  });
  return {view,remember,backInfo,get section(){return current.tab;},get id(){return current.id;},
    bind(save,changed){capture=save;onChange=changed;}};
})();
