/* Shared Mini App shell. World files register a renderer in script order. */
window.AdkillerWorlds = Object.create(null);
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const kinds = {
    farm: ["农场 + 餐厅供应链", "🌾", "合作经营", "种植、收获、配送食材，为餐厅供应鲜货，齐心完成订单。"],
    beast: ["全服打年兽", "🧧", "限时活动", "各群伙伴轮流上场，贴春联、放虚拟鞭炮，共享年兽血条。"],
    chess: ["万人投票象棋 · 家乡战", "象", "城市对弈", "自选城市、点击棋盘投票，同城伙伴决定每一步棋。"],
    planet: ["星球改造计划", "🪐", "赛季共建", "从荒星出发，合作建造大气、海洋与森林，接力留下世界进度。"],
    friendfarm: ["好友农场", "🥬", "好友田园", "种菜、互助、偷菜与公会。"],
    parking: ["同年回忆-抢车位", "🚙", "好友停车", "好友空位、离线停车收益、贴条与车辆升级。"],
    charging: ["抢充电桩", "⚡", "新能源好友", "抢占好友充电桩，领取充电奖励，拔枪罚款与升级电动车。"],
    island: ["浮岛天空世界", "☁", "航线经营", "岛屿漂移、航线每天变化，在天空探索、贸易与争夺虚拟区域。"],
  };
  const hasKind = id => typeof id === "string" && Object.prototype.hasOwnProperty.call(kinds,id);
  const safeText = (value,max=180) => typeof value === "string" ? value.slice(0,max) : "";
  const el = (tag,cls,content) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (content !== undefined) node.textContent = content;
    return node;
  };
  const button = (label,fn,cls="world-button") => {
    const b = el("button",cls,label); b.type="button";
    if(fn) b.addEventListener("click",fn);
    return b;
  };
  const parseGroup = value => {
    const v=String(value||"");
    if (/^-[1-9][0-9]{0,18}$/.test(v)) return v;
    const m=/^g[_-]?([1-9][0-9]{0,18})$/.exec(v);
    return m ? "-"+m[1] : "";
  };
  const query=new URLSearchParams(location.search);
  // Keep the original launch data only in this closure and the signed fragment.
  // Never log it, send it to a different origin, or trust initDataUnsafe.
  let initData="";
  function rawLaunchData() {
    const launch=new URLSearchParams(String(location.hash||"").replace(/^#/,""));
    const values=launch.getAll("tgWebAppData");
    return values.length===1 && values[0].length<=8192 ? values[0] : "";
  }
  let chatId=parseGroup(query.get("chat"));
  const inviteMatch=/^([fg])_([0-9a-f]{16})$/.exec(query.get("invite")||"");
  const inviteKind=query.get("kind");
  let pendingInvite=inviteMatch&&((inviteMatch[1]==="f"&&["friendfarm","parking","charging"].includes(inviteKind))||(inviteMatch[1]==="g"&&inviteKind==="friendfarm"))
    ? {kind:inviteKind,type:inviteMatch[1],code:inviteMatch[2]} : null;
  let section="boot";
  let activeKind="";
  let available=new Map();
  let busy=false;
  let started=false;
  let viewportReady=false;
  let uncertain=false;
  let blocked=false;
  let authRejected=false;
  let lastStateKey="";
  let beastTicket=false;
  let pollTimer=null;
  let noticeTimer=null;
  let failures=0;
  let retryAfterUntil=0;
  const endpoint=new URL("../api",location.href);
  // Defensive boundary: relative API URL must stay on this same origin.
  if(endpoint.origin!==location.origin) return;
  endpoint.search="";endpoint.hash="";
  function connection(state,text) {
    $("connection").dataset.state=state; $("connection-text").textContent=text;
  }
  function show(name) {
    section=name;
    ["boot","gate","lobby","game"].forEach(id=>$(id).hidden=id!==name);
  }
  function gate(title,message,retry=false) {
    $("gate-title").textContent=title;
    $("gate-message").textContent=message;
    $("gate-retry").hidden=!retry;
    show("gate");
  }
  function notice(message,level="info",persistent=false) {
    clearTimeout(noticeTimer);noticeTimer=null;
    const b=$("notice");
    b.textContent=safeText(message,320);
    b.dataset.level=level;
    b.hidden=!message;
    if(message&&!persistent) noticeTimer=setTimeout(()=>{b.hidden=true;noticeTimer=null;},11000);
  }
  function setBusy(on,showProgress=false) {
    busy=on;
    const content=$("world-content");
    content.setAttribute("aria-busy",on?"true":"false");
    content.classList.toggle("world-busy",busy||uncertain||blocked);
    $("world-progress").hidden=!on||!showProgress;
    for(const id of ["world-back","world-refresh","lobby-refresh","gate-retry"]) $(id).disabled=on;
    for(const b of $("world-list").querySelectorAll("button[data-world-kind]"))
      b.disabled=on||!available.has(b.dataset.worldKind);
  }
  function stopPolling() {
    clearTimeout(pollTimer);
    pollTimer=null;
  }
  function schedulePoll(delay=null) {
    stopPolling();
    if(document.hidden||authRejected||!started||busy||section==="gate"||section==="boot")return;
    // Visible active games: roughly 12–20 seconds; idle lobby is less intensive.
    // Independent jitter and error/429 backoff avoid synchronized request bursts.
    const normal=section==="game"&&activeKind==="beast"&&beastTicket
      ? 3000+Math.floor(Math.random()*2000)
      : (section==="game"?12000:30000)+Math.floor(Math.random()*8000);
    const backoff=failures ? Math.min(120000,normal*Math.pow(2,Math.min(failures,3))) : normal;
    const retryDelay=Math.max(0,retryAfterUntil-Date.now());
    pollTimer=setTimeout(poll,Math.max(delay===null?backoff:delay,retryDelay));
  }
  function poll() {
    pollTimer=null;
    if(document.hidden||busy||authRejected)return;
    const focus=document.activeElement;
    // Don't destroy partially entered form values on passive refresh.
    if(focus&&$("world-content").contains(focus)&&
        (["INPUT","TEXTAREA","SELECT"].includes(focus.tagName)||focus.isContentEditable)) {
      schedulePoll();return;
    }
    run(section==="game"&&activeKind?"world_view":"world_lobby",
        section==="game"&&activeKind?{kind:activeKind}:{},{silent:true});
  }
  async function request(op,fields={}) {
    if(!initData||!chatId) throw new Error("请从 Telegram 群内重新打开。");
    const controller=new AbortController();
    const timer=setTimeout(()=>controller.abort(),15000);
    try {
      const resp=await fetch(endpoint,{
        method:"POST",credentials:"omit",cache:"no-store",
        headers:{"Content-Type":"application/json","X-Telegram-Init-Data":initData},
        body:JSON.stringify({op,chat_id:chatId,...fields}),signal:controller.signal
      });
      let data;
      try{data=await resp.json();}
      catch(_){data=null;}
      if(!resp.ok||!data||data.ok!==true) {
        const failure=new Error(safeText(data&&data.error,280)||"服务暂不可用，请刷新后再试。");
        failure.httpStatus=resp.status;
        failure.server=!!data&&data.ok===false;
        if(resp.status===429) {
          const seconds=Number(resp.headers.get("Retry-After"));
          retryAfterUntil=Date.now()+((Number.isFinite(seconds)&&seconds>0)?Math.min(120,seconds):20)*1000;
        }
        throw failure;
      }
      // Backend always authorizes the originating group; never switch groups
      // on the basis of data returned by a game renderer.
      if(data.chat_id!==undefined&&parseGroup(data.chat_id)!==chatId)
        throw new Error("群验证结果不一致，请从机器人重新打开。");
      return data;
    } finally {clearTimeout(timer);}
  }
  function renderLobby(data) {
    const newAvailable=new Map();
    if(Array.isArray(data.kinds)){
      for(const item of data.kinds.slice(0,10)){
        if(item&&hasKind(item.id)&&!newAvailable.has(item.id))newAvailable.set(item.id,item);
      }
    }
    available=newAvailable;
    activeKind="";beastTicket=false;
    uncertain=false;blocked=false;lastStateKey="";
    $("world-content").replaceChildren();
    $("lobby-info").textContent=available.size
      ? "已开放 "+available.size+" / "+Object.keys(kinds).length+" 个世界 · 进度由本机器人内的玩家共享"
      : "本群还没有开启游戏，请联系管理员。";
    const list=$("world-list");list.replaceChildren();
    for(const [id,local] of Object.entries(kinds)){
      const [label,icon,tag,description]=local;
      const enabled=available.has(id);
      const card=el("article","world-card"+(enabled?"":" is-disabled"));
      const art=el("div","world-card-art "+id);
      art.setAttribute("aria-hidden","true");
      art.append(el("span","world-card-icon",icon));
      const body=el("div","world-card-body");
      const title=el("div","world-card-label");
      const entry=available.get(id);
      title.append(el("h3",null,safeText(entry&&entry.label,70)||label),
                   el("span","world-card-mark",enabled?tag:"本群未开启"));
      const b=button(enabled?"进入世界":"暂未开放",()=>openWorld(id));
      b.dataset.worldKind=id;b.disabled=!enabled;
      b.setAttribute("aria-label",enabled?"进入 "+label:label+" 暂未开放");
      body.append(title,el("p",null,safeText(entry&&entry.description,150)||description),b);
      card.append(art,body);list.append(card);
    }
    show("lobby");
  }
  function renderInvite(data,kind) {
    const bar=$("world-invite");bar.replaceChildren();
    const share=el("div","world-invite-actions");
    const helper=window.AdkillerInvite;
    helper.buttons(share,data.invite_url,"邀请你一起玩 "+kinds[kind][0],"world-button world-quiet",m=>notice(m),"复制游戏链接","分享游戏");
    if(share.childNodes.length)bar.append(share);
    if(pendingInvite?.kind===kind){
      const invite=pendingInvite;
      const guild=invite.type==="g";
      const label=guild?"公会邀请":"好友邀请";
      const row=el("div","world-invite-prompt");
      row.append(el("b",null,"✉️ 收到"+label));
      if(!data.state.own)row.append(el("p",null,"请先创建自己的游戏角色，再确认"+label+"。"));
      else {
        row.append(el("p",null,guild?"确认后加入此公会（须有空位）。":"确认发送好友申请，对方仍需同意。"));
        const confirm=button(guild?"确认加入公会":"确认发送好友申请",async()=>{
          const result=await send(kind,{type:guild?"guild_join":"friend",code:invite.code,revision:data.state.revision});
          if(result){pendingInvite=null;renderInvite(result,kind);}
        });
        row.append(confirm);
      }
      row.append(button("忽略邀请",()=>{pendingInvite=null;renderInvite(data,kind)},"world-button world-quiet"));
      bar.append(row);
    }
    bar.hidden=!bar.childNodes.length;
  }
  function renderWorld(data,kind,force=false) {
    if(data.kind!==kind||!hasKind(kind)||!data.state||typeof data.state!=="object"||Array.isArray(data.state))
      throw new Error("游戏状态不完整，请返回大厅。");
    const sameKind=activeKind===kind;
    activeKind=kind;
    beastTicket=kind==="beast"&&Number(data.state.self?.ticket)>0;
    $("world-name").textContent=safeText(available.get(kind)?.label,70)||kinds[kind][0];
    show("game");
    const root=$("world-content");
    root.classList.remove("world-unavailable");
    const renderer=window.AdkillerWorlds[kind];
    if(typeof renderer!=="function") {
      root.replaceChildren(el("p","world-empty","游戏界面未能加载，请从机器人重开。"));
      blocked=true;
      lastStateKey="";
      return;
    }
    const stateKey=JSON.stringify([data.state,data.invite_url,data.friend_invite_url,data.guild_invite_url]);
    if(!force&&sameKind&&lastStateKey===stateKey)return;
    root.replaceChildren();
    try{
      renderInvite(data,kind);
      renderer(root,data.state,payload=>send(kind,payload),data);
      lastStateKey=stateKey;
    }catch(_){
      // Do not disclose malformed state or signed launch data in error reports.
      root.replaceChildren(el("p","world-empty","游戏界面暂无法显示，请刷新或返回大厅。"));
      lastStateKey="";
      blocked=true;
    }
  }
  function openWorld(kind) {
    if(!hasKind(kind)||!available.has(kind))return Promise.resolve(null);
    return run("world_view",{kind});
  }
  function send(kind,payload) {
    if(section!=="game"||activeKind!==kind||busy||uncertain||blocked||authRejected)
      return Promise.resolve(null);
    if(!payload||typeof payload!=="object"||Array.isArray(payload)){
      notice("操作参数无效。","error");return Promise.resolve(null);
    }
    // One request at a time. An unknown response is never automatically
    // replayed; a passive state read is required before another mutation.
    return run("world_action",{kind,action:payload});
  }
  async function run(op,fields={},options={}) {
    const silent=options.silent===true;
    if(busy||authRejected||!initData||!chatId)return null;
    if(Date.now()<retryAfterUntil){
      if(!silent)notice("服务器正忙，请稍候再试。","error");
      schedulePoll();return null;
    }
    const previousSection=section;
    const mutation=op==="world_action";
    if(mutation&&(uncertain||blocked))return null;
    stopPolling();setBusy(true,!silent);
    try{
      const data=await request(op,fields);
      failures=0;retryAfterUntil=0;uncertain=false;blocked=false;
      connection("online","已连接");
      if(op==="world_lobby")renderLobby(data);
      else renderWorld(data,fields.kind,mutation||!silent);
      if(!silent)notice(safeText(data.notice,320)||"");
      return data;
    }catch(err){
      failures=Math.min(failures+1,4);
      const code=Number(err?.httpStatus)||0;
      if(code===401||code===403){
        authRejected=true;blocked=true;uncertain=false;
        activeKind="";lastStateKey="";available.clear();$("world-content").replaceChildren();
        connection("offline","身份未验证");
        gate("需要重新进入联机世界",safeText(err.message,280)||"请在群内重新发送 /worlds，从机器人的私聊按钮打开。");
        notice("");
        return null;
      }
      if(mutation) {
        // Even a definite business rejection may refer to a stale revision.
        // Refresh state before accepting another action; never retry payload.
        uncertain=true;
      } else if(op==="world_view"&&previousSection==="game") {
        // A group switch/permission failure can invalidate the previous state.
        blocked=true;
        $("world-content").replaceChildren(el("p","world-empty","当前状态不可用，请刷新或返回大厅。"));
        lastStateKey="";
      }
      connection("offline",code===429?"服务器忙":"同步失败");
      const msg=err?.name==="AbortError"
        ? "通信超时。请等待状态同步后再操作，不要重复提交。"
        : safeText(err?.message,280)||"连接失败，请稍候刷新。";
      if(previousSection==="boot"||previousSection==="gate")gate("暂时无法连接",msg,true);
      else if(!silent||!noticeTimer) notice(msg,"error",true);
      return null;
    }finally{
      setBusy(false);
      schedulePoll(mutation&&uncertain?Math.max(2500+Math.floor(Math.random()*1500),retryAfterUntil-Date.now()):null);
    }
  }
  function initialize() {
    const webApp=window.Telegram?.WebApp;
    if(webApp&&!viewportReady){
      viewportReady=true;
      try{webApp.ready();webApp.expand();}catch(_){/* Optional viewport methods. */}
    }
    if(started)return; // Never replace the accepted launch identity.
    const candidate=typeof webApp?.initData==="string"&&webApp.initData
      ? webApp.initData:rawLaunchData();
    if(!candidate){
      connection("offline","未登录");
      gate("从 Telegram 进入联机世界","在已开放联机世界的群内发送 /worlds，从机器人私聊的新入口打开。");
      return;
    }
    if(candidate.length>8192){
      connection("offline","启动数据无效");
      gate("需要重新进入联机世界","启动数据无效，请从机器人重新打开。");
      return;
    }
    initData=candidate;
    chatId=chatId||parseGroup(new URLSearchParams(initData).get("start_param"));
    if(!chatId){
      connection("offline","未指定群");
      gate("需要从群内打开","请先在原 Telegram 群内发送 /worlds，再点击机器人私聊的新入口。");
      return;
    }
    started=true;connection("connecting","正在验证身份");
    run("world_lobby").then(data=>{
      const requested=query.get("kind");
      if(data&&hasKind(requested)&&available.has(requested))openWorld(requested);
    });
  }
  function start() {
    $("lobby-refresh").addEventListener("click",()=>run("world_lobby"));
    $("world-back").addEventListener("click",()=>run("world_lobby"));
    $("world-refresh").addEventListener("click",()=>activeKind&&run("world_view",{kind:activeKind}));
    $("gate-retry").addEventListener("click",()=>started?run("world_lobby"):initialize());
    document.addEventListener("visibilitychange",()=>{
      if(document.hidden)stopPolling();
      else schedulePoll(250+Math.floor(Math.random()*1500));
    });
    window.addEventListener("online",()=>schedulePoll(500+Math.floor(Math.random()*1500)));
    $("telegram-sdk").addEventListener("load",initialize);
    initialize();
  }
  // Deferred script order is important: all game files execute after this
  // registry is initialized, before DOMContentLoaded starts network requests.
  document.addEventListener("DOMContentLoaded",start,{once:true});
})();
