// Team configuration is read only after the local administrator signs in.
function settingsLink() {
  return site.local==='yes'?'<a class="team-link" href="#/settings">战队设置</a>':'';
}

function updateTeamHeader(state) {
  // Keep the current page and any in-flight uploads alive.
  site.setup='ready';
  site.analysis=state.auto_analysis?'yes':'no';
  site.slumpLabel=state.slump_label;
  document.documentElement.dataset.accent=state.accent;
  document.title=state.name+' · CS2 战绩';
  const brand=document.querySelector('.top .brand');
  brand.title=state.name;
  const mark=brand.querySelector('.team-brand');
  mark.dataset.fit=state.logo_fit;
  const label=document.createElement(state.logo_url?'img':'strong');
  if(state.logo_url) {
    label.className='team-logo';
    label.src=state.logo_url;
    label.alt=state.name;
  } else {
    label.className='team-name';
    label.textContent=state.name;
  }
  mark.replaceChildren(label);
  document.querySelector('.header-caption').textContent=state.caption;
  document.querySelector('link[rel=icon]').href=state.logo_url||brand.querySelector('.brand-logo')?.src||'data:,';
  uploadConfig=null;
}

function setupIntro() {
  const local=site.local==='yes';
  return `<section class="card team-intro">
    <h2>${local?'添加第一位队员':'等待管理员设置战队'}</h2>
    <p>${local?'用队员的 SteamID64 识别本队。上传 Demo 后，就能查看全队战绩。':'战队名单建好后，就可以上传第一场比赛。'}</p>
    ${local?'<a class="team-action" href="#/settings">设置战队</a>':''}
  </section>`;
}

function rosterLine(member={}) {
  const alias=member.identity && member.identity!==member.steamid;
  return `<div class="team-member" data-identity="${h(member.identity)}" data-account="${h(member.steamid)}">
    <label><span>SteamID64</span><input name="account" aria-label="SteamID64" type="text" inputmode="numeric"
      autocomplete="off" placeholder="17 位数字" value="${h(member.steamid)}" required></label>
    <label><span>固定昵称</span><input name="nickname" aria-label="固定昵称" type="text" maxlength="48"
      autocomplete="off" placeholder="用游戏昵称" value="${h(member.display_name)}"></label>
    <button type="button" data-remove aria-label="移除队员">${lineIcon('M6 6l12 12M6 18L18 6')}</button>
    ${alias?`<small>已合并至尾号 ${h(member.identity.slice(-5))} 的主账号，共用昵称</small>`:''}
  </div>`;
}

function rosterPaste(text) {
  return text.trim().split(/\r?\n/).map(line=>line.trim()).filter(Boolean)
    .filter(line=>!/^steamid(?:64)?(?:[,，\t].*)?$/i.test(line))
    .map((line,i)=>{
      const match=line.match(/^(?:https?:\/\/steamcommunity\.com\/profiles\/)?(\d{17})\/?(?:[,，\s]+(.*))?$/i);
      if(!match) throw new Error(`粘贴内容第 ${i+1} 行需要 17 位 SteamID64 或数字资料页链接`);
      return {steamid:match[1],display_name:match[2]?.trim()||''};
    });
}

function settingsForm(value) {
  const colors={blue:'海蓝',jade:'青绿',violet:'紫罗兰',amber:'琥珀'};
  const mode=!value.auto_analysis?'本地统计':value.api_configured?'自动生成 AI 报告':'等待配置 AI 密钥';
  const members=value.members.length?value.members:[{}];
  return `<form class="team-form" id="team-form">
    <section class="card">
      <div class="section-label"><h2>战队外观</h2></div>
      <div class="team-preview" data-fit="${value.logo_fit}" data-accent="${value.accent}">
        <span class="game-wordmark">CS2</span>
        <span class="team-brand"><img alt="队标预览" hidden><strong class="team-name"></strong></span>
      </div>
      <div class="logo-edit">
        <button type="button" class="team-link" data-choose>选择队标</button>
        <button type="button" class="muted" data-clear>移除</button>
        <input hidden type="file" accept="image/png,image/jpeg,image/webp" name="image">
        <small>PNG、JPG 或 WebP，最大 1 MB</small>
      </div>
      <div class="team-fields">
        <label>战队名称<input name="teamName" value="${h(value.name)}" maxlength="32" required></label>
        <label>页头说明<input name="caption" value="${h(value.caption)}" maxlength="16" placeholder="可留空"></label>
        <label>队标显示<select name="logoFit"><option value="contain">完整显示</option><option value="cover">铺满裁切</option></select></label>
        <label>失常标记<input name="slumpLabel" value="${h(value.slump_label)}" maxlength="4" required></label>
      </div>
      <fieldset class="team-swatches"><legend>强调色</legend>${Object.entries(colors).map(([key,label])=>
        `<label data-accent="${key}"><input type="radio" name="accent" value="${key}" ${value.accent===key?'checked':''}><span>${label}</span></label>`).join('')}
      </fieldset>
    </section>
    <section class="card">
      <div class="section-label"><h2>常驻名单</h2><span class="team-mode">${mode}</span></div>
      <p class="team-hint">填写你的 17 位 SteamID64。可继续添加队友，昵称留空会沿用游戏昵称。移除账号后保留历史战绩。</p>
      <div class="team-members">${members.map(rosterLine).join('')}</div>
      <div class="team-roster-actions">
        <button class="team-link" type="button" data-add>＋ 添加队员</button>
        <button class="team-link" type="button" data-bulk>批量粘贴</button>
      </div>
      <div class="team-bulk" hidden>
        <label>每行一个 SteamID64 或 Steam 数字资料页链接，可用空格分隔昵称
          <textarea name="lines" rows="4" spellcheck="false" placeholder="76561198000000001 队员甲"></textarea></label>
        <button class="team-link" type="button" data-import>加入名单</button>
      </div>
      <p class="team-hint">${value.auto_analysis?'自动分析会使用模型额度。':'当前仅做本地统计。要为新比赛生成报告，请在实例 .env 中配置 API，并设置 COACH_AUTO_ANALYSIS=1。'}</p>
    </section>
    <footer class="team-save">
      <div role="status" aria-live="polite"></div>
      <button class="team-action" type="submit">保存设置</button>
    </footer>
  </form>`;
}

function mountSettings() {
  app.innerHTML=`<div class="team-settings"><div class="page-navigation">${backLink('#/matches')}
    <button type="button" class="team-link" data-signout hidden>退出管理</button></div>
    <h1>战队设置</h1><div class="team-editor"></div></div>`;
  const panel=app.querySelector('.team-editor');
  const signout=app.querySelector('[data-signout]');
  if(site.local!=='yes') {
    panel.innerHTML='<p class="card">请在本机或局域网内设置战队。</p>';
    return;
  }
  const endpoint='/api/team/settings';
  const login=(error='')=>{
    signout.hidden=true;
    panel.innerHTML=`<form class="card team-login"><label>管理口令
      <input name="token" type="password" maxlength="128" required autocomplete="current-password"></label>
      <p class="team-hint">首次部署请在实例的 .env 文件中查看 COACH_ADMIN_TOKEN。</p>
      <div role="status" class="team-error">${h(error)}</div>
      <button class="team-action" type="submit">进入设置</button></form>`;
    panel.querySelector('form').onsubmit=e=>{
      e.preventDefault();
      open(e.target.elements.token.value.trim());
    };
  };
  async function open(token) {
    panel.innerHTML='<p class="card">正在读取战队设置…</p>';
    try {
      const value=await api(endpoint,{token});
      if(!panel.isConnected) return;
      rememberToken(token);
      signout.hidden=false;
      edit(value);
    } catch(error) {
      if(error.status===401) rememberToken('');
      if(panel.isConnected) login(error.message);
    }
  }
  signout.onclick=()=>{
    rememberToken('');
    uploadConfig=null; uploadRecent=[]; uploadHealth=null;
    login();
  };

  function edit(value, saved=false) {
    panel.innerHTML=settingsForm(value);
    const form=panel.querySelector('form'), fields=form.elements;
    const preview=form.querySelector('.team-preview');
    const image=preview.querySelector('img'), name=preview.querySelector('strong');
    const rows=form.querySelector('.team-members');
    const bulk=form.querySelector('.team-bulk');
    const message=form.querySelector('[role=status]');
    const save=form.querySelector('[type=submit]');
    const removeLogo=form.querySelector('[data-clear]');
    let logo;
    fields.logoFit.value=value.logo_fit;
    function note(text) {
      message.className='team-error';
      message.textContent=text;
    }
    function refresh() {
      name.textContent=fields.teamName.value||'战队名称';
      preview.dataset.fit=fields.logoFit.value;
      preview.dataset.accent=fields.accent.value;
      const url=logo===undefined?value.logo_url:logo?`data:image/png;base64,${logo}`:'';
      name.hidden=!!url;
      removeLogo.hidden=image.hidden=!url;
      if(url && image.getAttribute('src')!==url) image.src=url;
    }
    refresh();
    form.oninput=e=>{
      message.textContent='';
      const row=e.target.closest('.team-member');
      if(row && row.dataset.identity && row.dataset.account===row.querySelector('[name=account]').value.trim()
          && e.target.name==='nickname') {
        for(const other of rows.children) {
          if(other.dataset.identity===row.dataset.identity && other.dataset.account===other.querySelector('[name=account]').value.trim())
            other.querySelector('[name=nickname]').value=e.target.value;
        }
      }
      refresh();
    };
    form.querySelector('[data-choose]').onclick=()=>fields.image.click();
    removeLogo.onclick=()=>{logo=null; fields.image.value=''; refresh(); message.textContent='';};
    fields.image.onchange=()=>{
      const file=fields.image.files[0];
      if(!file) return;
      if(file.size>1024*1024 || !['image/png','image/jpeg','image/webp'].includes(file.type)) {
        fields.image.value='';
        note('请选择 1 MB 以内的 PNG、JPEG 或 WebP 队标');
        return;
      }
      const reader=new FileReader();
      save.disabled=true;
      reader.onload=()=>{logo=reader.result.split(',')[1]; refresh();};
      reader.onerror=()=>note('队标读取失败，请重新选择');
      reader.onloadend=()=>{save.disabled=false;};
      reader.readAsDataURL(file);
    };
    const add=member=>rows.insertAdjacentHTML('beforeend',rosterLine(member));
    form.querySelector('[data-add]').onclick=()=>{
      add({}); rows.lastElementChild.querySelector('input').focus();
    };
    rows.onclick=e=>{
      const button=e.target.closest('[data-remove]');
      if(!button) return;
      button.closest('.team-member').remove();
      if(!rows.children.length) add({});
      message.textContent='';
    };
    form.querySelector('[data-bulk]').onclick=()=>{
      bulk.hidden=!bulk.hidden;
      if(!bulk.hidden) fields.lines.focus();
    };
    form.querySelector('[data-import]').onclick=()=>{
      try {
        const members=rosterPaste(fields.lines.value);
        if(!members.length) throw new Error('请先粘贴名单');
        const ids=new Set([...rows.querySelectorAll('[name=account]')].map(el=>el.value.trim()));
        for(const m of members) {
          if(ids.has(m.steamid)) throw new Error(`尾号 ${m.steamid.slice(-5)} 的账号重复，请检查名单`);
          ids.add(m.steamid);
        }
        for(const row of [...rows.children]) if([...row.querySelectorAll('input')].every(el=>!el.value.trim())) row.remove();
        members.forEach(add);
        fields.lines.value=''; bulk.hidden=true;
        message.textContent='';
      } catch(error) {note(error.message);}
    };
    if(saved) {
      message.innerHTML='设置已保存 · <a class="team-link" href="#/upload">去上传 Demo</a>';
      message.className='team-success';
    }
    form.onsubmit=async e=>{
      e.preventDefault();
      if(fields.lines.value.trim()) {bulk.hidden=false; note('请先将粘贴的内容加入名单，或清空输入框');return;}
      const members=[...rows.children].map(row=>({
        steamid:row.querySelector('[name=account]').value.trim(),
        display_name:row.querySelector('[name=nickname]').value.trim(),
      }));
      const body={revision:value.revision,name:fields.teamName.value,caption:fields.caption.value,
        accent:fields.accent.value,slump_label:fields.slumpLabel.value,logo_fit:fields.logoFit.value,logo,members};
      save.disabled=true;
      signout.disabled=true;
      try {
        const state=await api(endpoint,{method:'PUT',body});
        if(!form.isConnected) return;
        signout.disabled=false;
        updateTeamHeader(state);
        edit(state,true);
        panel.querySelector('.team-success a').focus();
      } catch(error) {
        save.disabled=signout.disabled=false;
        note(error.message);
        if(error.status===401) { rememberToken(''); login(error.message); }
        if(error.status===409) {
          const reload=document.createElement('button');
          reload.type='button'; reload.className='team-link'; reload.textContent='重新载入';
          reload.onclick=()=>open(apiToken());
          message.append(' ',reload);
        }
      }
    };
  }
  if(apiToken()) open(apiToken());
  else login();
}
