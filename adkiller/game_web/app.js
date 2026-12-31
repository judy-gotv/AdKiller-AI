(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const KINDS = {
    landlord: ["斗地主", "♠"], sichuan: ["四川麻将", "川"], guangdong: ["广东麻将", "粵"],
    guandan: ["掼蛋", "♥"], paodekuai: ["跑得快", "♣"], tractor: ["升级（拖拉机）", "♦"]
  };
  const PHASES = {waiting:"等待玩家",playing:"对局中",finished:"已结束"};
  const params = new URLSearchParams(location.search);
  // Telegram attaches raw signed launch data to the URL fragment. The official
  // SDK is helpful but may never arrive in a desktop WebView with separate
  // proxy settings. Only the backend verifies these bytes and group membership.
  let initData = "";
  function rawLaunchData() {
    const launch = new URLSearchParams(String(location.hash || "").replace(/^#/, ""));
    const values = launch.getAll("tgWebAppData");
    return values.length === 1 && values[0].length <= 8192 ? values[0] : "";
  }
  const parseGroup = x => {
    const v = String(x || "");
    if (/^-[1-9][0-9]{0,18}$/.test(v)) return v;
    const m = /^g[_-]?([1-9][0-9]{0,18})$/.exec(v);
    return m ? "-" + m[1] : "";
  };
  let chatId = parseGroup(params.get("chat"));
  let roomId = params.get("room") || "";
  if (roomId.length > 128) roomId = "";
  let inviteRoomId = roomId; roomId = "";
  let selectedKind = Object.prototype.hasOwnProperty.call(KINDS,params.get("kind")) ? params.get("kind") : "";
  let section = "gate";
  let room = null;
  let selected = new Set();
  let rankVisible = false;
  let busy = false;
  let lastLobby = {};
  let pollTimer;
  let noticeTimer;
  let lastRoomKey = "";
  let actionSpecs = [];
  const kindLabel = kind => KINDS[kind]?.[0] || String(kind || "棋牌");
  const str = value => value == null ? "" : String(value);
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = str(text);
    return node;
  };
  const btn = (label, cls, fn) => {
    const b = el("button", cls, label); b.type = "button"; b.addEventListener("click", fn); return b;
  };
  const empty = text => el("p", "empty", text);
  const show = name => {
    section = name;
    ["boot","gate","lobby","history","room"].forEach(id => $(id).hidden = name !== id);
  };
  function connection(state, text) {
    $("connection").dataset.state = state;
    $("connection-text").textContent = text;
  }
  function notice(message, persist = false) {
    clearTimeout(noticeTimer);
    $("notice").textContent = message;
    $("notice").hidden = !message;
    if (message && !persist) noticeTimer = setTimeout(() => $("notice").hidden = true, 8000);
  }
  function syncRoomPath() {
    try {
      const url = new URL(location.href);
      if (chatId) url.searchParams.set("chat", chatId);
      if (roomId || inviteRoomId) url.searchParams.set("room", roomId || inviteRoomId);
      else url.searchParams.delete("room");
      history.replaceState(null, "", url);
    } catch (_) { /* browser may restrict history */ }
  }
  async function request(op, fields = {}) {
    if (!initData) throw new Error("请在 Telegram 内打开大厅。");
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 15000);
    try {
      const resp = await fetch(new URL("api", location.href), {
        method:"POST", credentials:"omit", cache:"no-store",
        headers: {"Content-Type":"application/json","X-Telegram-Init-Data":initData},
        body:JSON.stringify({op, chat_id:chatId, ...fields}), signal:controller.signal
      });
      let data;
      try { data = await resp.json(); } catch (_) { throw new Error("服务返回异常，请刷新重连。"); }
      if (!resp.ok || !data || data.ok !== true) {
        const failure = new Error(typeof data?.error === "string" ? data.error : "操作未完成，请刷新重试。");
        failure.server = true;
        throw failure;
      }
      if (parseGroup(data.chat_id)) chatId = parseGroup(data.chat_id);
      connection("online","已连接");
      return data;
    } finally { clearTimeout(timer); }
  }
  async function perform(op, fields = {}, {silent=false}={}) {
    if (busy) return;
    busy = true; clearTimeout(pollTimer);
    let succeeded = false;
    try {
      const data = await request(op, fields);
      succeeded = true;
      if (op === "history" || op === "visibility") {
        rankVisible = data.rank_visible === true;
        if (op === "visibility" && !Array.isArray(data.history)) {
          const refreshed = await request("history");
          renderHistory(refreshed);
        } else renderHistory(data);
      } else if (op === "leave") {
        room = null; roomId = ""; selected.clear(); lastRoomKey = ""; syncRoomPath();
        if (Array.isArray(data.lobby)) renderLobby(data); else await loadLobby();
      } else if (op === "lobby") {
        room = null; roomId = ""; selected.clear(); lastRoomKey = "";
        syncRoomPath(); renderLobby(data);
      } else if (data.room && typeof data.room.id === "string") {
        inviteRoomId = "";
        renderRoom({...data.room,invite_url:data.invite_url||data.room.invite_url});
      } else if (Array.isArray(data.lobby)) renderLobby(data);
      if (!silent) notice("");
    } catch (err) {
      if (!err.server || op === "room" || $("connection").dataset.state !== "online")
        connection("offline", err.server ? (op === "room" ? "牌桌同步失败" : "身份或大厅校验失败") : "连接中断");
      if (!silent || !err.server || op === "room") notice(err.name === "AbortError" ? "通信超时。请等待重连，勿重复出牌。" : str(err.message || "连接异常"), true);
    } finally {
      busy = false;
      updateActionButtons();
      schedulePoll();
      if (op === "move" && !succeeded) {
        // Do not replay uncertain game actions. Re-fetch the authoritative revision.
        clearTimeout(pollTimer);
        pollTimer = setTimeout(poll, 180);
      }
    }
  }
  async function loadLobby() {
    renderLobby(await request("lobby"));
  }
  function schedulePoll() {
    clearTimeout(pollTimer);
    if (section !== "gate") pollTimer = setTimeout(poll, section === "room" || roomId ? 2200 : 6500);
  }
  function poll() {
    if (busy || document.hidden) { schedulePoll(); return; }
    if (section === "room" && roomId) perform("room",{room_id:roomId},{silent:true});
    else if (section === "lobby") perform("lobby",{}, {silent:true});
    else schedulePoll();
  }
  function renderLobby(data) {
    lastLobby = data;
    $("group-info").textContent = (chatId ? "本群专属牌桌 · 群号 "+chatId : "本群专属牌桌") + (data.room_invites ? " · 新建牌桌会向原群发送邀请（含房主昵称）" : "");
    const resume = $("reconnect"); resume.replaceChildren(); resume.hidden = true;
    if (data.room?.id && (data.room.phase === "waiting" || data.room.phase === "playing")) {
      resume.hidden=false;
      resume.append(el("p",null,"你有未结束的 "+kindLabel(data.room.kind)+" 牌桌"),
        btn("重返牌桌","primary",()=>perform("room",{room_id:data.room.id})));
    } else if (inviteRoomId) {
      resume.hidden=false;
      const id=inviteRoomId;
      resume.append(el("p",null,"邀请房间："+id),
        btn("确认加入","primary",()=>perform("join",{room_id:id})));
    }
    const gameList = $("games");
    gameList.replaceChildren();
    const kinds = Array.isArray(data.kinds) ? data.kinds : [];
    const chosen=kinds.find(k=>k.id===selectedKind);
    $("lobby-title").textContent=chosen?kindLabel(selectedKind)+"专区":"选择游戏";
    $("all-games").hidden=!selectedKind;
    if(selectedKind&&!chosen)gameList.append(empty("本群已暂停该游戏。点击「查看全部棋牌」选择其他游戏。"));
    for (const k of selectedKind?kinds.filter(k=>k.id===selectedKind):kinds) {
      const id = str(k.id);
      if (!KINDS[id]) continue;
      const tile = el("article","game");
      const sym = el("div","game-icon",KINDS[id][1]); sym.setAttribute("aria-hidden","true");
      const title = el("h3",null,k.label || kindLabel(id));
      const desc = el("p","game-meta",str(k.capacity)+" 人 · 免费娱乐");
      const row = el("div","game-buttons");
      row.append(btn("创建牌桌","primary",()=>perform("create",{kind:id})),
        btn("快速匹配","secondary",()=>perform("match",{kind:id})));
      if (data.room?.id) Array.from(row.childNodes).forEach(b=>b.disabled=true);
      tile.append(sym,title,desc,row); gameList.append(tile);
    }
    if (!gameList.childNodes.length) gameList.append(empty("本群暂无已开启的游戏。"));
    const list = $("room-list"); list.replaceChildren();
    for (const r of (Array.isArray(data.lobby) ? data.lobby : []).filter(r=>!selectedKind||r.kind===selectedKind)) {
      const row = el("div","room-row");
      const info = el("div");
      info.append(el("strong",null,kindLabel(r.kind)),el("p",null,"房间 "+str(r.id)+" · "+str(r.count)+"/"+str(r.capacity)+" 人"));
      const join = btn("入座","secondary small",()=>perform("join",{room_id:str(r.id)}));
      join.disabled = r.phase !== "waiting" || Number(r.count)>=Number(r.capacity);
      row.append(info,join); list.append(row);
    }
    if (!list.childNodes.length) list.append(empty("暂无等待中的房间，创建新桌或快速匹配。"));
    show("lobby");
  }
  function playerLabel(p, seat) {
    return p?.name || p?.label || ("玩家 "+(Number(seat)+1));
  }
  function renderRoom(data) {
    if (parseGroup(data.chat_id)) chatId = parseGroup(data.chat_id);
    const key = data.id+":"+data.revision;
    const previousRoom = room;
    room = data; roomId = data.id; syncRoomPath();
    $("room-name").textContent = kindLabel(data.kind);
    $("room-id").textContent = "房间 "+data.id;
    $("room-phase").textContent = PHASES[data.phase] || str(data.phase);
    $("copy-room").textContent = data.invite_url ? "复制邀请链接" : "复制房间号";
    $("share-room").hidden=!data.invite_url;
    $("leave-room").textContent = data.phase === "waiting" ? "离开房间" : "返回大厅";
    show("room");
    updateClock();
    if (key === lastRoomKey && previousRoom?.phase === data.phase) return;
    selected.clear(); lastRoomKey = key;
    $("waiting").hidden = data.phase !== "waiting";
    $("playing").hidden = data.phase === "waiting";
    const players = Array.isArray(data.players) ? data.players : [];
    if (data.phase === "waiting") {
      actionSpecs = [];
      const seats = $("waiting-players"); seats.replaceChildren();
      for (let i=0;i<Number(data.capacity);i++) {
        const p = players.find(p=>p.seat===i);
        const seat = el("div","wait-seat");
        seat.append(el("strong",null,p?"●":"○"),el("span",null,p?playerLabel(p,i)+(i===data.seat?"（我）":""):"空座"));
        seats.append(seat);
      }
      $("start-room").hidden = !data.host;
      $("start-room").disabled = players.length !== Number(data.capacity);
      return;
    }
    const game = data.game;
    if (!game) {
      $("game-status").textContent = "正在同步牌桌，请稍候。";
      ["opponents","table-cards","hand","actions","result-details"].forEach(id=>$(id).replaceChildren());
      $("result").hidden=true; actionSpecs=[]; return;
    }
    renderGame(game,players);
  }
  function cardNode(card, selectable=false) {
    const label = str(card?.label ?? card);
    const suit = str(card?.suit);
    const mahjong = room?.kind === "sichuan" || room?.kind === "guangdong";
    const glyph = /[♠♥♦♣]/u.exec(label+" "+suit)?.[0] ||
      ({S:"♠",H:"♥",D:"♦",C:"♣",spades:"♠",hearts:"♥",diamonds:"♦",clubs:"♣"})[suit] || "";
    const red = /[♥♦红中萬万]/u.test(label) || glyph==="♥" || glyph==="♦";
    const node = el(selectable?"button":"span","card"+(mahjong?" tile":"")+(red?" red":""));
    node.title = label;
    if (glyph && !mahjong) {
      const rank = label.replace(/[♠♥♦♣]/gu,"").trim() || label;
      node.append(el("span","card-label",rank),el("span","card-symbol",glyph));
    } else if (mahjong) {
      const match = /^([一二三四五六七八九])([万筒条])$/u.exec(label);
      if (match) {
        const count="一二三四五六七八九".indexOf(match[1])+1;
        if (match[2]==="万") {
          node.append(el("span","tile-rank",match[1]),el("span","tile-wan","萬"));
        } else {
          node.append(el("span","tile-corner",match[1]+match[2]));
          const pips=el("span","tile-pips "+(match[2]==="筒"?"circles":"bamboo")+" pips-"+count);
          pips.setAttribute("aria-hidden","true");
          for(let i=0;i<count;i++)pips.append(el("i"));
          node.append(pips);
        }
      } else node.append(el("span","tile-honor "+(label==="白"?"tile-white":""),label));
    } else node.append(el("span","card-label",label));
    if (selectable) {
      const id = str(card.id);
      node.type="button"; node.dataset.card=id; node.setAttribute("aria-label",label);
      node.setAttribute("aria-pressed",selected.has(id)?"true":"false");
      node.addEventListener("click",()=>{
        if (busy || !actionSpecs.some(a=>a.select)) return;
        if (selected.has(id)) selected.delete(id); else {
          const max = Math.max(...actionSpecs.filter(a=>a.select).map(a=>Number(a.select.max)||0));
          if (selected.size>=max) { notice("本操作最多选择 "+max+" 张牌。"); return; }
          selected.add(id);
        }
        node.setAttribute("aria-pressed",selected.has(id)?"true":"false");
        updateActionButtons();
      });
    }
    return node;
  }
  function renderGame(game,players) {
    const opponents = $("opponents"); opponents.replaceChildren();
    const gamePlayers = Array.isArray(game.players)?game.players:[];
    for (const p of gamePlayers) {
      if (p.seat===room.seat) continue;
      const rel = (p.seat-room.seat+room.capacity)%room.capacity;
      const pos=room.capacity===3 ? (rel===1?"right":"left") : ({1:"right",2:"top",3:"left"})[rel]||"top";
      const seat = el("div","seat seat-"+pos+(game.turn===p.seat?" active":""));
      const player = players.find(v=>v.seat===p.seat);
      seat.append(el("div","seat-label",playerLabel(player||p,p.seat)));
      if (p.label && player?.name && p.label!==player.name) seat.append(el("div","seat-details",p.label));
      const backs = el("div","card-backs"); backs.setAttribute("aria-hidden","true");
      for(let i=0;i<Math.min(3,Math.max(0,Number(p.count)||0));i++) backs.append(el("span","card-back"));
      seat.append(backs,el("div","seat-details",str(p.count)+" 张"+(p.score!==undefined?" · "+p.score+" 分":"")));
      if (Array.isArray(p.melds)) {
        const melds = el("div","melds");
        const flatten = item => Array.isArray(item) ? item.flatMap(flatten) : item?.cards ? flatten(item.cards) : item?.tiles ? flatten(item.tiles) : [item];
        for (const tile of p.melds.flatMap(flatten).slice(0,24)) melds.append(cardNode(tile));
        seat.append(melds);
      }
      if (p.missing != null) seat.append(el("div","seat-details","定缺："+str(p.missing)));
      if (Array.isArray(p.discards) && p.discards.length) {
        const discards=el("div","melds");
        for(const tile of p.discards.slice(-5)) discards.append(cardNode(tile));
        seat.append(el("div","seat-details","近期弃牌"),discards);
      }
      opponents.append(seat);
    }
    $("game-status").textContent = str(game.status||game.phase)+(game.turn===room.seat&&!game.finished?" · 轮到我":"");
    const table = $("table-cards"); table.replaceChildren();
    for (const card of (Array.isArray(game.table)?game.table:[])) table.append(cardNode(card));
    const board = $("public-tile-list"); board.replaceChildren();
    const tilesMode = room.kind === "sichuan" || room.kind === "guangdong";
    $("public-tiles").hidden = !tilesMode;
    if(tilesMode) for(const p of gamePlayers) {
      const publicSeat = el("div","public-seat");
      const player = players.find(v=>v.seat===p.seat);
      publicSeat.append(el("strong",null,playerLabel(player||p,p.seat)+(p.seat===room.seat?"（我）":"")));
      if(p.missing != null) publicSeat.append(el("span","subtext"," · 定缺："+str(p.missing)));
      for(const meld of Array.isArray(p.melds)?p.melds:[]) {
        const cards=Array.isArray(meld)?meld:meld?.tiles||meld?.cards||[];
        const row=el("div","melds");
        row.append(el("span","subtext",({pong:"碰",chi:"吃",kong:"杠",concealed_kong:"暗杠",added_kong:"加杠",exposed_kong:"明杠"})[meld.type]||"副露"));
        for(const card of cards) row.append(cardNode(card));
        publicSeat.append(row);
      }
      const discards=el("div","melds");
      discards.append(el("span","subtext","弃牌："));
      for(const tile of Array.isArray(p.discards)?p.discards:[]) discards.append(cardNode(tile));
      publicSeat.append(discards);board.append(publicSeat);
    }
    const self = gamePlayers.find(p=>p.seat===room.seat);
    $("self-score").textContent = self ? "我 · "+str(self.label||"")+(self.score!==undefined?" · "+self.score+" 分":"") : "";
    const hand = $("hand"); hand.replaceChildren();
    const cards = Array.isArray(game.hand)?game.hand:[];
    $("hand-count").textContent = cards.length+" 张";
    actionSpecs = !game.finished && room.phase==="playing" && Array.isArray(game.actions) ? game.actions.filter(a=>a && a.action && typeof a.action.type==="string") : [];
    for (const card of cards) hand.append(cardNode(card,true));
    if (!cards.length) hand.append(empty("暂无手牌"));
    const actions = $("actions"); actions.replaceChildren();
    actionSpecs.forEach((a,i)=>{
      const actionButton=btn(a.label||"操作",a.select?"primary":"secondary",()=>move(a)); actionButton.dataset.action=String(i); actions.append(actionButton);
    });
    if (!actionSpecs.length && !game.finished) actions.append(empty("等待其他玩家行动…"));
    $("result").hidden = !game.finished && room.phase!=="finished";
    if (!$("result").hidden) renderResult($("result-details"),game.result);
    updateActionButtons();
  }
  function updateActionButtons() {
    const sel = selected.size;
    $("selection-status").textContent = sel ? "已选 "+sel+" 张" : actionSpecs.some(a=>a.select)?"点击手牌选牌，再确认操作":"";
    $("clear-selection").disabled = !sel;
    for (const b of $("hand").querySelectorAll("button")) b.disabled = !actionSpecs.some(a=>a.select)||busy;
    for(const b of $("actions").querySelectorAll("[data-action]")) {
      const a=actionSpecs[Number(b.dataset.action)];
      b.disabled = busy || $("connection").dataset.state !== "online" || !a || !!a.select&&(sel<Number(a.select.min)||sel>Number(a.select.max));
    }
  }
  function move(spec) {
    if (busy || !room || room.phase!=="playing" || $("connection").dataset.state !== "online") return;
    const action={...spec.action};
    if (spec.select) {
      if(selected.size<Number(spec.select.min)||selected.size>Number(spec.select.max))return;
      action.cards=[...selected];
    }
    perform("move",{room_id:room.id, revision:room.revision, action});
    updateActionButtons();
  }
  function renderResult(container,result) {
    container.replaceChildren();
    if (result==null) {container.append(empty("暂无结算信息"));return;}
    const labels={winner:"胜者",winners:"胜者",team:"队伍",winning_team:"获胜队伍",scores:"得分",ranking:"名次",reason:"结束原因",level:"级别",next_level:"下一级别",points:"分数",message:"结果",score:"得分",seat:"座位",name:"昵称"};
    const renderValue=(v,limit=0)=>{
      if(v==null) return "—";
      if(limit>4) return "…";
      if(Array.isArray(v)) return v.map(x=>renderValue(x,limit+1)).join("、");
      if(typeof v==="object") return Object.entries(v).map(([k,val])=>(labels[k]||k)+"："+renderValue(val,limit+1)).join(" · ");
      return str(v);
    };
    if(typeof result==="object"&&!Array.isArray(result)) {
      for(const [k,v] of Object.entries(result)) {
        const label=k==="summary"?"结算":(labels[k]||k);
        const value=k==="winners"&&Array.isArray(v)?(v.length?v.map(x=>Number(x)+1+"号座位").join("、"):"无") : renderValue(v);
        container.append(el("div","result-row",label+"："+value));
      }
    } else container.append(el("div","result-row",renderValue(result)));
  }
  function renderHistory(data) {
    rankVisible = data.rank_visible === true;
    $("visibility").textContent=rankVisible?"隐藏我的战绩":"公开我的战绩";
    const list=$("history-list"); list.replaceChildren();
    for(const h of Array.isArray(data.history)?data.history:[]) {
      const row=el("article","room-row");const info=el("div");
      info.append(el("strong",null,kindLabel(h.kind)));
      const detail=el("div");renderResult(detail,h.result??h);
      info.append(detail);row.append(info);list.append(row);
    }
    if(!list.childNodes.length) list.append(empty("暂无已完成的对局。"));
    const board=$("leaderboard");board.replaceChildren();
    (Array.isArray(data.leaderboard)?data.leaderboard:[]).forEach((p,i)=>{
      const row=el("div","room-row");
      row.append(el("strong",null,(i+1)+". "+str(p.name)),el("span","subtext",str(p.wins)+" 胜 / "+str(p.played)+" 局"));
      board.append(row);
    });
    if(!board.childNodes.length) board.append(empty("暂无公开战绩。"));
    show("history");
  }
  function updateClock() {
    const deadline=Number(room?.deadline);
    $("clock").textContent=deadline>0&&room?.phase==="playing" ? "剩余 "+Math.max(0,Math.ceil(deadline-Date.now()/1000))+" 秒" : "";
  }
  $("all-games").addEventListener("click",()=>{selectedKind="";const u=new URL(location.href);u.searchParams.delete("kind");try{history.replaceState(null,"",u)}catch(_){};renderLobby(lastLobby);schedulePoll();});
  $("refresh-lobby").addEventListener("click",()=>perform("lobby"));
  $("join-form").addEventListener("submit",event=>{event.preventDefault();const id=$("room-code").value.trim();if(id)perform("join",{room_id:id});});
  $("show-history").addEventListener("click",()=>perform("history"));
  $("history-back").addEventListener("click",()=>{renderLobby(lastLobby);schedulePoll();});
  $("visibility").addEventListener("click",()=>perform("visibility",{visible:!rankVisible}));
  $("start-room").addEventListener("click",()=>{if(room)perform("start",{room_id:room.id,revision:room.revision});});
  $("leave-room").addEventListener("click",()=>{
    if(!room) return;
    if(room.phase==="waiting") perform("leave",{room_id:room.id});
    else {room=null;roomId="";lastRoomKey="";syncRoomPath();perform("lobby");}
  });
  $("copy-room").addEventListener("click",async()=>{
    if(!room)return; const text=room.invite_url||room.id;
    await window.AdkillerInvite.copy(text, m=>notice(m));
  });
  $("share-room").addEventListener("click",()=>room?.invite_url&&window.AdkillerInvite.share(room.invite_url,"邀请你加入 "+kindLabel(room.kind)+" 牌桌"));
  $("clear-selection").addEventListener("click",()=>{selected.clear();for(const b of $("hand").querySelectorAll("button"))b.setAttribute("aria-pressed","false");updateActionButtons();});
  document.addEventListener("visibilitychange",()=>{if(!document.hidden){clearTimeout(pollTimer);poll();}});
  setInterval(updateClock,500);
  // Do not let a delayed or unavailable SDK block our own deferred script.
  // If launch data was already accepted, a later SDK cannot switch identity.
  let viewportReady = false;
  function initialize() {
    const webApp = globalThis.Telegram?.WebApp;
    if (webApp && !viewportReady) {
      viewportReady = true;
      try { webApp.ready(); webApp.expand(); } catch (_) { /* optional viewport helpers */ }
    }
    if (initData) return;
    initData = typeof webApp?.initData === "string" && webApp.initData
      ? webApp.initData : rawLaunchData();
    if (!initData) { connection("offline", "未登录"); show("gate"); return; }
    // A Main Mini App has a single fixed HTTPS URL. Route the signed
    // start_param to the intended world/room, keeping initData in the fragment.
    // The server, not this routing hint, verifies membership and signature.
    const startParam=new URLSearchParams(initData).get("start_param")||"";
    const world=/^worlds_([1-9][0-9]{0,18})(?:_(farm|beast|chess|planet|island|friendfarm|parking|charging))?(?:_([fg])_([0-9a-f]{16}))?$/.exec(startParam);
    if(world){
      const target=new URL("worlds/",location.href);
      target.searchParams.set("chat","-"+world[1]);target.searchParams.set("ui","8");
      if(world[2])target.searchParams.set("kind",world[2]);
      if(world[3])target.searchParams.set("invite",world[3]+"_"+world[4]);
      const fragment=new URLSearchParams(String(location.hash||"").replace(/^#/,""));
      fragment.set("tgWebAppData",initData);target.hash=fragment.toString();
      location.replace(target.href);return;
    }
    const direct=/^games_([1-9][0-9]{0,18})(?:_([0-9a-f]{24})|_k_(landlord|sichuan|guangdong|guandan|paodekuai|tractor))?$/.exec(startParam);
    if(direct&&!chatId){chatId="-"+direct[1];inviteRoomId=direct[2]||"";selectedKind=direct[3]||"";}
    chatId = chatId || parseGroup(startParam);
    connection("connecting", "正在验证身份");
    show("lobby");
    perform("lobby").then(()=>{
      // A signed direct room launch is an explicit join invitation. Never
      // abandon another room, retry uncertain joins, or join a full/closed room.
      if(!direct||!direct[2]||chatId!=="-"+direct[1]||inviteRoomId!==direct[2])return;
      if(lastLobby.room?.id===direct[2]){
        perform("room",{room_id:direct[2]});return;
      }
      if(lastLobby.room?.id)return;
      if((lastLobby.lobby||[]).some(r=>r.id===direct[2]&&r.phase==="waiting"&&r.count<r.capacity))
        perform("join",{room_id:direct[2]});
      else if($( "connection").dataset.state==="online")notice("邀请房间已满、结束或暂停。可返回大厅选择其他牌桌。",true);
    });
  }
  // Covers a late SDK providing data not present in the current fragment.
  $("telegram-sdk").addEventListener("load", initialize);
  initialize();
})();
