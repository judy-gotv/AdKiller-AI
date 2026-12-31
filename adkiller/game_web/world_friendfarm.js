(() => {
  "use strict";
  const el=(tag,cls,text)=>{const x=document.createElement(tag);x.className=cls||"";if(text!==undefined)x.textContent=String(text);return x};
  const weatherNames={sun:"晴天",rain:"雨天",drought:"干旱",pests:"虫灾"};
  const weatherIcons={sun:"☀️",rain:"🌧️",drought:"🌵",pests:"🐛"};
  const itemNames={dog:"看门狗",scarecrow:"稻草人",shield:"防护罩"};
  const itemIcons={dog:"🐕",scarecrow:"🌾",shield:"🛡️"};
  let selectedSeed="cabbage",clock=null;
  const duration=s=>{s=Math.max(0,Math.ceil(s));return s>=3600?Math.floor(s/3600)+"小时"+Math.floor(s%3600/60)+"分":s>=60?Math.floor(s/60)+"分"+s%60+"秒":s+"秒"};
  window.AdkillerWorlds.friendfarm=(root,state,send,invites={})=>{
    clearInterval(clock);clock=null;
    const wrap=el("article","ff-world friendfarm-world");root.append(wrap);
    const p=state.own,visit=state.visit;
    const nickOf=f=>f.nickname||("农友·"+f.alias.slice(-6));
    const labelOf=f=>f.nickname?f.nickname+"（"+f.alias.slice(-6)+"）":f.alias;
    const friendName=alias=>{const f=state.friends?.find(x=>x.alias===alias);return f?labelOf(f):alias||""};
    const heading=el("header","ff-hero");
    const heroCopy=el("div","ff-hero-copy");
    heroCopy.title=p?labelOf(p):"好友农场";
    heroCopy.append(el("span","ff-eyebrow","🌿  好友农场 · 田园偷菜"),el("h2","",p?nickOf(p)+"的农场":"我的田园生活"),el("p","","种菜 · 收获 · 和好友一起经营"));
    heading.append(heroCopy,el("span","ff-weather",(weatherIcons[state.weather]||"🌤️")+" "+(weatherNames[state.weather]||state.weather)+" · "+state.season+"季"));
    wrap.append(heading);
    let busy=false;
    const dispatch=async payload=>{if(busy)return;busy=true;try{return await send({...payload,revision:state.revision})}finally{busy=false}};
    const btn=(label,payload,disabled=false,cls="ff-btn")=>{const b=el("button",cls,label);b.disabled=!!disabled;b.type="button";b.onclick=()=>dispatch(payload);return b};
    const jump=(label,target)=>{const b=el("button","ff-jump",label);b.type="button";b.onclick=()=>target.scrollIntoView({block:"start",behavior:"smooth"});return b};
    const section=(parent,title,sub,cls="")=>{const s=el("section","ff-panel "+cls);s.append(el("h3","",title));if(sub)s.append(el("p","ff-muted",sub));parent.append(s);return s};
    const input=(s,label,action)=>{const row=el("div","ff-form"),box=el("input","ff-input");box.placeholder=label;box.setAttribute("aria-label",label);box.maxLength=32;const b=el("button","ff-btn","确认");b.type="button";b.onclick=()=>dispatch({type:action,code:box.value.trim()});row.append(box,b);s.append(row)};
    if(!p){const welcome=section(wrap,"欢迎来到好友农场","开局赠送六块田、100枚游戏金币和六包白菜种子。");welcome.append(btn("创建我的农场",{type:"join"},false,"ff-btn ff-primary"));return}
    const count=(obj)=>Object.values(obj).reduce((a,b)=>a+b,0);
    const allStealable=state.friends.reduce((sum,f)=>sum+(f.stealable||0),0);
    const strip=el("div","ff-status");
    const pill=(icon,title,value)=>{const x=el("div","ff-pill");x.append(el("span","ff-stat-icon",icon),el("b","",value),el("small","",title));return x};
    strip.append(pill("🪙","金币",p.coins),pill("⭐","等级","Lv."+p.level));
    const xp=el("div","ff-pill ff-xp"),xpbar=el("progress","ff-progress");xpbar.max=100;xpbar.value=p.xp%100;xpbar.setAttribute("aria-label","升级进度");xp.append(el("b","",p.xp%100+"/100"),xpbar,el("small","","经验"));strip.append(xp,pill("🌱","种子",count(p.seeds)),pill("🧺","库存",count(p.goods)),pill("🟫","土地",p.plots.length+"/24"));
    wrap.append(strip);
    const tip=el("div","ff-tip",visit?"👣 串门中：成熟且符合限制的地块可偷；也可以帮忙照料。":"👩‍🌾 玩法：选择种子 → 点击空地种下 → 成熟后点击收获 → 卖菜赚金币；好友来访也能帮忙。");
    if(p.protected>0)tip.append(el("span","ff-protect","🛡 新手保护 "+duration(p.protected)));
    wrap.append(tip);
    const quick=el("nav","ff-quick");quick.setAttribute("aria-label","农场快捷导航");wrap.append(quick);
    const layout=el("div","ff-layout"),main=el("div","ff-main"),side=el("aside","ff-side");layout.append(main,side);wrap.append(layout);
    const target=visit||p;
    const plots=target.plots;
    const farm=section(main,(visit?"👣 ":"🌿 ")+nickOf(target)+"的农场",null,"ff-field-panel");
    farm.title=labelOf(target);
    const titleRow=el("div","ff-title-row");
    titleRow.append(el("span","ff-muted","Lv."+target.level+" · "+plots.length+" 块田 · "+plots.filter(x=>x?.mature).length+" 块成熟"));
    if(visit)titleRow.append(btn("← 回到我的农场",{type:"home"},false,"ff-btn ff-outline"));
    else titleRow.append(btn("扩地 +3 · 80金币",{type:"expand"},p.plots.length>=24||p.coins<80||p.level<2+(p.plots.length-6)/3,"ff-btn ff-outline"));
    farm.append(titleRow);
    if(visit){
      farm.append(el("div","ff-tip",visit.protected?"🛡 好友受到保护，仅可帮忙。":visit.stealable?"🧺 "+visit.stealable+" 块地可偷；每位好友每天一次。":"今日暂无可偷地块，可继续帮忙。"));
      if(visit.dog)farm.append(el("div","ff-warn","🐕 他家的看门狗会拦住偷菜者，最多扣5金币。"));
    }
    const seedbar=el("div","ff-seedbar");
    const seeds=Object.entries(state.crops).filter(([k,c])=>c.available&&p.seeds[k]>0);
    if(!seeds.some(([k])=>k===selectedSeed))selectedSeed=seeds[0]?.[0]||"";
    const seedButtons=new Map();
    const paintSeed=()=>{seedButtons.forEach((b,k)=>{b.classList.toggle("selected",selectedSeed===k);b.setAttribute("aria-pressed",String(selectedSeed===k))})};
    const grid=el("div","ff-plots");
    const emptyButtons=[];
    const paintEmpty=()=>emptyButtons.forEach(b=>{const c=state.crops[selectedSeed];b.disabled=!c;b.textContent=c?"点击种"+c.label:"没有种子 · 去集市";b.setAttribute("aria-label",c?"种"+c.label:"没有可用种子")});
    if(!visit){
      seedbar.append(el("span","ff-muted","选种子"));
      for(const [k,c] of Object.entries(state.crops)){
        if(!c.available&&!p.seeds[k])continue;
        const b=el("button","ff-seed",c.icon+" "+c.label+" ×"+p.seeds[k]);b.type="button";b.disabled=!c.available||!p.seeds[k];
        b.onclick=()=>{selectedSeed=k;paintSeed();paintEmpty()};seedButtons.set(k,b);seedbar.append(b);
      }
      paintSeed();farm.append(seedbar);
      if(!seeds.length)farm.append(el("p","ff-muted","暂时没有可种的种子，到下方集市购买。"));
    }
    farm.append(grid);
    const timers=[];
    plots.forEach((plot,i)=>{
      const tile=el("div","ff-plot"+(plot?.mature?" mature":"")+(!plot?" empty":"")+(visit&&plot?.may_steal?" stealable":""));tile.dataset.slot=String(i);
      const label=el("span","ff-slot","No. "+String(i+1).padStart(2,"0"));tile.append(label);
      if(!plot){
        tile.append(el("div","ff-crop","🌱"),el("b","ff-crop-name","空闲土地"));
        if(!visit){const b=el("button","ff-tile-action");b.type="button";b.onclick=()=>selectedSeed&&dispatch({type:"plant",slot:i,crop:selectedSeed});emptyButtons.push(b);tile.append(b)}
        else tile.append(el("span","ff-tile-note","尚未种植"));
      }else{
        const c=state.crops[plot.crop],base={slot:i,id:plot.id},t={...base,target_rev:visit?.rev};
        tile.append(el("span","ff-badge",plot.mature?(visit?(plot.may_steal?"可偷！":"成熟"):"可收获！"):"生长中"),el("div","ff-crop",c.icon),el("b","ff-crop-name",c.label+(plot.mature?"熟啦！":"")));
        const progress=el("progress","ff-grow");progress.max=c.seconds;progress.value=Math.max(0,c.seconds-plot.remaining);progress.setAttribute("aria-label","作物成熟进度");
        const time=el("span","ff-tile-note",plot.mature?"预计 "+plot.output+" 个":duration(plot.remaining));tile.append(progress,time);
        if(!plot.mature)timers.push({progress,time,remaining:plot.remaining,total:c.seconds});
        if(!visit&&plot.mature)tile.append(btn("点击收获",{type:"harvest",...base},false,"ff-tile-action"));
        else if(visit&&plot.may_steal)tile.append(btn("点击偷菜",{type:"steal",...t},false,"ff-tile-action"));
        else if(visit&&plot.water<plot.need)tile.append(btn("点击帮浇水",{type:"help",help:"water",...t},false,"ff-tile-action"));
        const details=el("div","ff-plot-actions");
        details.append(el("small","","浇水 "+plot.water+"/"+plot.need+" · 虫害 "+plot.pest+" · 已偷 "+plot.stolen));
        const actions=el("div","ff-tools");
        if(!visit){
          actions.append(btn("💧 浇水",{type:"water",...base},plot.water>=plot.need,"ff-tool"),btn("🐞 除虫",{type:"deworm",...base},!plot.pest,"ff-tool"),btn("🧪 施肥",{type:"fertilize",...base},plot.fert>=1,"ff-tool"));
        }else{
          if(!(plot.water<plot.need&&!plot.may_steal))actions.append(btn("帮浇水",{type:"help",help:"water",...t},plot.water>=plot.need,"ff-tool"));
          actions.append(btn("帮除虫",{type:"help",help:"deworm",...t},!plot.pest,"ff-tool"),btn("帮施肥",{type:"help",help:"fertilize",...t},plot.fert>=1,"ff-tool"));
          if(visit.may_pest)actions.append(btn("回访放虫",{type:"pest",...t},plot.pest>=Math.floor(plot.base/5),"ff-tool"));
        }details.append(actions);tile.append(details);
      }grid.append(tile)
    });
    paintEmpty();
    const started=performance.now();
    if(timers.length)clock=setInterval(()=>{if(!wrap.isConnected){clearInterval(clock);clock=null;return}const elapsed=(performance.now()-started)/1000;for(const t of timers){const r=Math.max(0,t.remaining-elapsed);t.progress.value=Math.min(t.total,t.total-r);t.time.textContent=r>0?duration(r):"等待服务器同步成熟"}},1000);
    const market=section(main,"🧺 仓库与农资商店","卖菜换金币、购买种子。报价来自服务器每日市场。","ff-market");
    const split=el("div","ff-market-grid"),warehouse=el("div","ff-market-col"),store=el("div","ff-market-col");
    warehouse.append(el("h4","","我的仓库"));
    if(!count(p.goods))warehouse.append(el("p","ff-muted","仓库空空的。收获或偷到的菜会出现在这里。"));
    store.append(el("h4","","种子商店"));
    for(const [k,c] of Object.entries(state.crops)){
      if(p.goods[k]){const row=el("div","ff-row");row.append(el("span","ff-market-icon",c.icon),el("b","",c.label+" ×"+p.goods[k]),btn("🪙 "+c.price+" /个",{type:"sell",crop:k},false,"ff-btn ff-gold"));warehouse.append(row)}
      if(c.available||p.seeds[k]){const row=el("div","ff-row"),desc=el("div","ff-grow-text");desc.append(el("b","",c.label),el("small","",duration(c.seconds)+" · 已有 "+p.seeds[k]));row.append(el("span","ff-market-icon",c.icon),desc,btn(c.seed?"🪙 "+c.seed:"胜局掉落",{type:"buy",crop:k},!c.seed||!c.available||p.coins<c.seed,"ff-btn ff-gold"));store.append(row)}
    }split.append(warehouse,store);market.append(split);
    const guard=section(main,"🐕 农场防护","看门狗、稻草人及护罩从真实大厅胜局掉落，无需充值。");
    const defense=el("div","ff-defense");Object.entries(p.items).forEach(([k,n])=>{const active=k==="shield"?p.shield_remaining>0:p[k];const row=el("div","ff-defense-item");row.append(el("div","ff-market-icon",itemIcons[k]),el("b","",itemNames[k]),el("small","",active?(k==="shield"?duration(p.shield_remaining):"已装备"):"未装备"),btn("装备 ×"+n,{type:"equip",item:k},!n||(k!=="shield"&&p[k])));defense.append(row)});guard.append(defense,btn("领取大厅胜局掉落",{type:"reward"}));
    const order=section(side,"📋 农场订单","每日订单 · 完成领取金币","ff-order");
    const o=state.order,c=state.crops[o.crop],qty=Math.min(o.qty,p.goods[o.crop]);
    order.append(el("div","ff-order-title",c.icon+" "+c.label+" ×"+o.qty),el("p","ff-gold-text","奖励 🪙 "+o.reward));
    const ob=el("progress","ff-progress ff-gold-progress");ob.max=o.qty;ob.value=o.done?o.qty:qty;ob.setAttribute("aria-label","订单进度");order.append(ob,el("p","ff-muted",o.done?"今日已完成":qty+" / "+o.qty),btn(o.done?"今日已完成":"交付订单",{type:"order"},o.done||qty<o.qty,"ff-btn ff-gold"));
    const fs=section(side,"🤝 好友与脚印","仅展示已确认好友的真实农场状态。","ff-friends");
    fs.append(el("div","ff-available","当前共有 "+allStealable+" 块可偷地"));
    if(!state.friends.length)fs.append(el("p","ff-muted","还没有好友。复制好友邀请链接分享到群，双方确认后即可互访。"));
    state.friends.forEach(f=>{const row=el("div","ff-friend"+(visit?.alias===f.alias?" visiting":""));const avatar=el("div","ff-avatar","👩‍🌾"),info=el("div","ff-friend-info");info.append(el("b","",nickOf(f)),el("small","","Lv."+f.level+" · "+(f.protected?"保护中":f.stealable?f.stealable+" 块可偷":f.mature+" 块成熟")+" "+(f.dog?" · 🐕":"")));
      info.title=labelOf(f);row.append(avatar,info,btn(visit?.alias===f.alias?"在逛":f.stealable?"去偷菜":"访问",{type:"visit",alias:f.alias},false,"ff-btn ff-primary"));
      const manage=el("div","ff-friend-manage");manage.append(btn(f.safe?"取消免偷":"免偷",{type:"safe",alias:f.alias},false,"ff-btn ff-outline"),btn("解除好友",{type:"remove",alias:f.alias},false,"ff-btn ff-outline"));if(f.guild&&f.guild.alias!==state.guild?.alias)manage.append(btn("偷公会菜",{type:"guild_steal",alias:f.alias,target_rev:f.guild.rev},!f.guild.plot?.mature||f.guild.protected||f.protected));row.append(manage);fs.append(row)});
    const invite=el("div","ff-invite");invite.append(el("p","ff-muted","我的好友邀请码"),el("code","ff-code",p.invite),btn("刷新邀请码",{type:"rotate_invite"},false,"ff-btn ff-outline"));window.AdkillerInvite.buttons(invite,invites.friend_invite_url,"邀请你成为我的农场好友","ff-btn",m=>{const n=document.getElementById("notice");n.textContent=m;n.hidden=false},"复制好友邀请链接","分享好友邀请");input(invite,"好友邀请码","friend");state.requests.forEach(f=>invite.append(btn("接受 "+f.alias,{type:"accept",alias:f.alias}),btn("拒绝 "+f.alias,{type:"reject",alias:f.alias},false,"ff-btn ff-outline")));state.outgoing.forEach(f=>invite.append(btn("撤回邀请 "+f.alias,{type:"reject",alias:f.alias},false,"ff-btn ff-outline")));fs.append(invite);
    const news=section(side,"👣 农场动态","最新的真实操作和来访脚印。","ff-news");
    const items=[...(p.activity||[]).slice().reverse(),...p.notes.slice().reverse()].sort((a,b)=>(b.at||0)-(a.at||0));
    if(!items.length)news.append(el("p","ff-muted","暂无动态，种下第一颗种子吧。"));
    const newsList=el("div","ff-news-list");for(const n of items){const r=el("div","ff-news-row");if(n.at)r.append(el("time","",new Date(n.at*1000).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit"})));r.append(el("span","",(n.from?friendName(n.from)+" · ":"")+n.text));if(n.from&&state.friends.some(f=>f.alias===n.from))r.append(btn("回访好友",{type:"visit",alias:n.from},false,"ff-btn ff-outline"));newsList.append(r)}news.append(newsList);
    Object.entries(p.revenge||{}).filter(([alias])=>state.friends.some(f=>f.alias===alias)).forEach(([alias,n])=>news.append(el("p","ff-muted","仇人 "+friendName(alias)+" · 累计偷走 "+n),btn("一键回访",{type:"visit",alias})));
    const guild=section(main,"🏡 公会大田","共同种植稀有作物；成熟后按种植时成员快照一次性分配。最多20人。");
    if(!state.guild){guild.append(btn("创建公会",{type:"guild_create"}));input(guild,"公会邀请码","guild_join")}else{const g=state.guild,base={guild_rev:g.rev};guild.append(el("p","",g.alias+" · "+g.members+" 人 · 种子 "+g.seeds+" · 看门狗 "+g.dog+" · 邀请码 "+g.code),btn("贡献稀有种子",{type:"guild_seed",...base},!p.seeds.rare),btn("贡献看门狗",{type:"guild_dog",...base},!p.items.dog));if(g.owner)guild.append(btn("种植大田",{type:"guild_plant",...base},g.seeds<3||!!g.plot));guild.append(btn(g.owner?(g.members===1?"解散公会（清空公会资源）":"退出并移交会长"):"退出公会",{type:"guild_leave",...base},!!g.plot));window.AdkillerInvite.buttons(guild,invites.guild_invite_url,"邀请你加入好友农场公会","ff-btn",m=>{const n=document.getElementById("notice");n.textContent=m;n.hidden=false},"复制公会邀请链接","分享公会邀请");g.notes.forEach(n=>guild.append(el("p","","公会脚印 "+n.from+" · "+n.text)));if(g.plot)guild.append(el("p","","🍇 "+(g.plot.mature?"成熟":"剩余 "+duration(g.plot.remaining))),btn("公会收获分配",{type:"guild_harvest",...base},!g.plot.mature))}
    const rank=section(main,"🏆 匿名荣耀榜","公开榜仅显示主动加入者的匿名代号，好友排名仅限已确认好友。");
    const ranks=el("div","ff-ranks");for(const [key,label] of [["level","等级榜"],["stolen","偷菜榜"],["victim","被偷榜"]]){for(const own of [false,true]){const div=el("div","ff-rank");div.append(el("h4","",(own?"好友":"")+label));const list=own?state.friends.slice().sort((a,b)=>b[key]-a[key]).slice(0,10):state.ranking[key]||[];if(!list.length)div.append(el("p","ff-muted","暂无排名"));list.forEach((r,i)=>div.append(el("p","",(i+1)+". "+(own?labelOf(r):r.alias)+" · "+r[key])));ranks.append(div)}}rank.append(ranks);
    const settings=section(main,"⚙️ 我的农场管理","设置昵称、装饰、成熟通知和匿名排行榜。");
    const form=el("div","ff-form"),nick=el("input","ff-input");nick.placeholder="好友可见昵称（可留空）";nick.maxLength=16;nick.value=p.nickname||"";nick.setAttribute("aria-label","好友可见昵称");const rename=el("button","ff-btn","保存昵称");rename.type="button";rename.onclick=()=>dispatch({type:"nickname",nickname:nick.value});form.append(nick,rename);settings.append(form,btn("装饰农场（50金币）",{type:"decor"},p.decor>=5||p.coins<50),el("span","ff-muted"," 装饰等级 "+p.decor+"/5"),btn(p.remind?"关闭成熟私聊提醒":"开启成熟私聊提醒",{type:"reminder",enabled:!p.remind}),btn(p.rank?"退出公开匿名榜":"加入公开匿名榜",{type:"rank",enabled:!p.rank}));
    if(p.decor)heading.append(el("span","ff-decor",["","🌻","🌻🌷","🌻🌷⛲","🌻🌷⛲🪴","🌻🌷⛲🪴🦋"][p.decor]));
    // Sidebar on desktop, compact single-column on phones. No fake demo data.
    side.insertBefore(fs,order);
    const links=[["🌱 田地",farm],["🛒 集市",market],["🤝 好友",fs],["📋 订单",order],["🛡 防护",guard],["🏡 公会",guild],["🏆 排行",rank],["⚙ 管理",settings]];
    links.forEach(([label,target])=>quick.append(jump(label,target)));
    wrap.append(el("p","ff-end","🌿 播种、收获、互助 · 所有金币和物资仅在游戏内使用"));
  };
})();
