(() => {
  "use strict";
  const el=(tag,cls,text)=>{const x=document.createElement(tag);if(cls)x.className=cls;if(text!==undefined)x.textContent=String(text);return x};
  const time=s=>{const n=Math.max(0,Math.floor(s));return Math.floor(n/3600)+"时 "+Math.floor(n%3600/60)+"分 "+n%60+"秒"};
  const coin=n=>Number(n).toLocaleString("zh-CN")+" 金币";
  const name=f=>f.nickname?f.nickname+" · "+f.alias.slice(-4):f.alias;
  const logName={park:"出发停车",visitor:"好友停车",recall:"自主收车",ticket:"被贴条，实收",fine:"贴条奖励",departed:"好友收车",expired:"到时自动结算",unfriended:"解除好友结算",upgrade:"换购车辆",expand:"扩建车位"};
  window.AdkillerWorlds.parking=(root,state,send,links={})=>{
    const charging=state.mode==="charging";
    const t=(parking,modern)=>charging?modern:parking;
    const unit=t("车位","充电桩");
    const duration=state.max_seconds/3600;
    const wrap=el("article",t("parking-world","charging-world")+" pk-world");root.append(wrap);
    const p=state.own;
    let busy=false;
    const launch=async payload=>{if(busy)return;busy=true;try{return await send({...payload,revision:state.revision})}finally{busy=false}};
    const button=(label,action,disabled=false,cls="pk-btn")=>{
      const b=el("button",cls,label);b.type="button";b.disabled=!!disabled;b.addEventListener("click",()=>launch(typeof action==="function"?action():action));return b;
    };
    const hero=el("header","pk-hero");
    const copy=el("div","pk-hero-copy");copy.append(el("small","pk-kicker",t("回到老街 · PARK & PLAY","未来街区 · CHARGE & PLAY")),el("h2",null,t("同年回忆-抢车位","抢充电桩")),el("p",null,t("停进好朋友的空位，赚金币、收车、贴条，重温老游戏的快乐。","连接好友的空闲充电桩，充电赚金币，升级更酷的新能源车。")));
    const badge=el("div","pk-tag","免费娱乐 · 游戏金币");copy.append(badge);
    const town=el("div","pk-street");town.setAttribute("aria-hidden","true");
    for(let n=0;n<4;n++)town.append(el("i","pk-building b"+n));
    const road=el("div","pk-road");if(charging)for(let n=0;n<3;n++)town.append(el("i","pk-ev-pillar ev"+n));const streetcar=el("i","pk-car gold");road.append(streetcar);town.append(road);
    hero.append(copy,town);wrap.append(hero);
    const note=el("p","pk-rules","每整分钟收益 · 单次最多 "+duration+" 小时，届时"+t("自动收车","自动断电结算")+" · "+t("贴条","拔枪罚款")+"分走已赚金币的 "+state.fine_percent+"%，不会扣既有余额");
    wrap.append(note);
    if(!p){
      const start=el("section","pk-panel pk-start");start.append(el("h3",null,t("开张你的第一个小车库","建立你的第一个充电站")),el("p",null,"免费领取"+state.cars[0].name+"、100 游戏金币和 3 个私人"+unit+"。互相确认好友后才能"+t("停车","充电")+"。"),button(t("创建我的车库","创建我的充电站"),{type:"join"}));wrap.append(start);return;
    }
    const cars=state.cars;const ownCar=cars[p.car];
    const stats=el("div","pk-stats");for(const [label,value] of [["🪙 我的金币",coin(p.coins)],[t("🚙 我的车辆","🚙 我的电动车"),ownCar.name],[t("🅿️ 我的车位","⚡ 我的充电桩"),p.spaces+" / "+state.max_spaces],["📈 每分钟收益",ownCar.rate+" 金币"]]){
      const cell=el("div","pk-stat");cell.append(el("small",null,label),el("strong",null,value));stats.append(cell);
    }
    wrap.append(stats);
    const nav=el("nav","pk-nav");nav.setAttribute("aria-label","车库快捷导航");wrap.append(nav);
    const layout=el("div","pk-layout"), main=el("div","pk-main"), side=el("aside","pk-side");layout.append(main,side);wrap.append(layout);
    const panel=(container,title,description)=>{const s=el("section","pk-panel");s.append(el("h3",null,title));if(description)s.append(el("p","pk-muted",description));container.append(s);return s};
    const lot=panel(main,state.visit?name(state.visit)+t(" 的停车场"," 的充电站"):t("我的停车场","我的充电站"),state.visit?t("选一个空位停放自己的汽车。","选一个空闲桩连接自己的电动车。"):t("好友在这里停车，你可以贴条并让车辆离开。","好友在这里充电，你可以拔枪罚款并释放充电桩。"));
    if(state.visit)lot.append(button(t("↩ 回我的车库","↩ 回我的充电站"),{type:"home"},false,"pk-btn pk-light"));
    const grid=el("div","pk-slots");
    const slots=state.visit?state.visit.slots:p.slots;
    for(const slot of slots){
      const cell=el("article","pk-slot "+(slot.occupied?"occupied":"empty"));
      const top=el("div","pk-slot-head");top.append(el("b",null,t("P","⚡")+String(slot.slot+1).padStart(2,"0")),el("span","pk-slot-pill",slot.occupied?t("占用","充电中"):"空闲"));cell.append(top);
      if(slot.occupied){
        const car=cars[slot.car];
        const vehicle=el("div","pk-car "+car.color);vehicle.setAttribute("aria-hidden","true");if(charging)cell.append(el("i","pk-cable"));cell.append(vehicle,el("b","pk-model",car.name),el("p","pk-slot-owner",slot.mine?"我的车":slot.driver));
        const amount=el("strong","pk-slot-money","+"+coin(slot.gross));cell.append(amount,el("small",null,t("已停 ","已充 ")+time(slot.elapsed)),el("small",null,"剩余 "+time(slot.remaining)));
        const bar=el("progress","pk-progress");bar.max=state.max_seconds;bar.value=slot.elapsed;bar.setAttribute("aria-label",t("停车时长进度","充电时长进度"));cell.append(bar);
        if(!state.visit)cell.append(button(t("贴条罚款 · ","拔枪罚款 · ")+coin(slot.fine),{type:"ticket",token:slot.token},false,"pk-btn pk-ticket"));
        else if(slot.mine)cell.append(button(t("收车结算","拔枪结算"),{type:"recall",token:slot.token}));
      }else{
        cell.append(el("div","pk-empty-mark",t("P","⚡")),el("p","pk-slot-owner","空"+unit+" · 欢迎好友"));
        if(state.visit)cell.append(button(t("停车到 ","充电到 ")+(slot.slot+1)+t(" 号位"," 号桩"),{type:"park",alias:state.visit.alias,slot:slot.slot},!!p.parking||!state.enabled));
      }
      grid.append(cell);
    }
    lot.append(grid);
    if(!state.visit)lot.append(button(p.spaces>=state.max_spaces?unit+"已扩建至上限":"扩建 +1 "+unit+" · "+coin(p.expand_cost),{type:"expand"},p.spaces>=state.max_spaces||p.coins<p.expand_cost));
    if(!state.enabled)lot.append(el("p","pk-muted",t("主人已暂停新停车；已有汽车仍能收回或贴条结算。","主人已暂停新充电；已有车辆仍能断开或罚款结算。")));
    const drive=panel(main,t("🚘 我的车 · 停车收益","⚡ 我的电动车 · 充电收益"),t("车辆升级需先收车。","车辆升级需先拔枪。")+"所有计时与结算均由服务器完成。");
    const current=el("div","pk-drive");current.append(el("div","pk-car "+ownCar.color));const currentCopy=el("div","pk-drive-copy");currentCopy.append(el("strong",null,ownCar.name),el("p",null,ownCar.rate+" 金币 / 分钟"));
    if(p.parking){
      currentCopy.append(el("p",null,t("停在 ","连接 ")+(p.parking.host_name||p.parking.host)+" · "+(p.parking.slot+1)+t(" 号位"," 号桩")),el("strong","pk-growth","待结算 +"+coin(p.parking.gross)),el("p",null,"剩余 "+time(p.parking.remaining)),button(t("收车结算","拔枪结算"),{type:"recall",token:p.parking.token}));
    }else currentCopy.append(el("p",null,t("车辆在库，访问好友就能开车出发。","车辆待充电，访问好友空闲桩即可连接。")));
    current.append(currentCopy);drive.append(current);
    const dealer=panel(main,t("车辆展厅","新能源展厅"),t("换更好的车，逐级提升停车收益。只消耗停车游戏的虚拟金币。","换更好的电动车，逐级提升充电收益。只消耗充电游戏的虚拟金币。"));
    const catalogue=el("div","pk-catalogue");
    for(const [idx,car] of cars.entries()){
      const c=el("article","pk-model-card "+(idx===p.car?"selected":""));c.append(el("div","pk-car "+car.color),el("strong",null,car.name),el("small",null,car.rate+" 金币 / 分钟"));
      if(idx===p.car)c.append(el("span","pk-owned","当前车辆"));
      else if(idx<p.car)c.append(el("span","pk-owned","已升级"));
      else if(idx===p.car+1)c.append(button("升级 "+coin(car.cost),{type:"upgrade"},!!p.parking||p.coins<car.cost));
      else c.append(el("small","pk-muted","升级价 "+coin(car.cost)+" · 逐级解锁"));
      catalogue.append(c);
    }
    dealer.append(catalogue);
    const friends=panel(side,t("🤝 好友停车场","🤝 好友充电站"),"双方互相确认才允许访问。好友的空"+unit+"实时更新。");
    if(!state.friends.length)friends.append(el("p","pk-muted","暂无好友；复制下面的邀请链接分享到群。"));
    for(const f of state.friends){
      const row=el("div","pk-row");const who=el("div","pk-row-copy");who.append(el("strong",null,name(f)),el("small",null,f.free+" / "+f.slots+t(" 空位"," 空桩")));row.append(who,button(state.visit?.alias===f.alias?"正在访问":"访问 "+(f.nickname||f.alias),{type:"visit",alias:f.alias},state.visit?.alias===f.alias));
      const remove=button("解除好友",{type:"remove",alias:f.alias},false,"pk-btn pk-light");
      // An intentional second click before dissolving consent.
      const confirm=el("button","pk-btn pk-light","解除好友");confirm.type="button";confirm.addEventListener("click",()=>{confirm.replaceWith(remove);remove.textContent="确认解除"});row.append(confirm);friends.append(row);
    }
    const contacts=panel(side,"我的车友邀请","邀请码只分享给你愿意互相"+t("停车","充电")+"的好友。");
    const code=el("code","pk-code",p.code);contacts.append(code,button("刷新邀请码",{type:"rotate_code"},false,"pk-btn pk-light"));
    window.AdkillerInvite.buttons(contacts,links.friend_invite_url,t("邀请你成为我的抢车位好友","邀请你成为我的抢充电桩好友"),"pk-btn",m=>{const n=document.getElementById("notice");n.textContent=m;n.hidden=false},"复制好友邀请链接","分享好友邀请");
    const inviteBox=el("input","pk-input");inviteBox.placeholder=t("对方停车邀请码","对方充电邀请码");inviteBox.maxLength=16;inviteBox.autocomplete="off";inviteBox.setAttribute("aria-label",t("对方停车邀请码","对方充电邀请码"));
    contacts.append(inviteBox,button("发送好友申请",()=>({type:"friend",code:inviteBox.value.trim()})));
    for(const f of state.requests){const row=el("div","pk-row");row.append(el("span",null,f.alias),button("接受 "+f.alias,{type:"accept",alias:f.alias}),button("拒绝",{type:"reject",alias:f.alias},false,"pk-btn pk-light"));contacts.append(row)}
    for(const f of state.outgoing){const row=el("div","pk-row");row.append(el("span",null,"等待 "+f.alias),button("撤回",{type:"reject",alias:f.alias},false,"pk-btn pk-light"));contacts.append(row)}
    const nickname=el("input","pk-input");nickname.placeholder="好友可见昵称（可留空）";nickname.maxLength=16;nickname.value=p.nickname||"";nickname.setAttribute("aria-label",t("停车好友昵称","充电好友昵称"));
    contacts.append(nickname,button(t("保存停车昵称","保存充电昵称"),()=>({type:"nickname",nickname:nickname.value})));
    const history=panel(side,t("🧾 停车记账","🧾 充电记账"),t("累计停车实收 ","累计充电实收 ")+coin(p.earned)+t(" · 贴条收入 "," · 拔枪罚款收入 ")+coin(p.fines));
    if(!state.logs.length)history.append(el("p","pk-muted",t("还没有停车记录。","还没有充电记录。")));
    for(const l of state.logs){
      const row=el("div","pk-history");const what=el("strong",null,(charging?({park:"连接充电桩",visitor:"好友充电",recall:"自主拔枪",ticket:"被拔枪罚款，实收",fine:"拔枪奖励",departed:"好友断开",expired:"充满自动结算",unfriended:"解除好友结算",upgrade:"升级电动车",expand:"扩建充电桩"})[l.kind]:logName[l.kind])||t("停车动态","充电动态"));const meta=el("small",null,(l.peer?l.peer+" · ":"")+new Date(l.stamp*1000).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false}));row.append(what,meta);
      if(!["park","visitor","departed"].includes(l.kind))row.append(el("b","pk-history-money",(["upgrade","expand"].includes(l.kind)?"−":"+")+coin(l.amount)));history.append(row)
    }
    for(const [label,s] of [[state.visit?t("🅿️ 好友车场","⚡ 好友充电站"):t("🅿️ 我的车位","⚡ 我的充电桩"),lot],[t("🚘 收车","🔌 拔枪结算"),drive],["🏎 换车",dealer],["🤝 好友",friends],["🔑 邀请",contacts],["🧾 记账",history]]){
      const link=el("button","pk-btn pk-light",label);link.type="button";link.addEventListener("click",()=>s.scrollIntoView({block:"start",behavior:"smooth"}));nav.append(link)
    }
  };
})();
