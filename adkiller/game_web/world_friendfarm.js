(() => {
  "use strict";
  const el=(tag,cls,text)=>{const x=document.createElement(tag);x.className=cls||"";if(text!==undefined)x.textContent=String(text);return x};
  window.AdkillerWorlds.friendfarm=(root,state,send)=>{
    const wrap=el("article","ff-world friendfarm-world");root.append(wrap);
    const heading=el("header","ff-hero");heading.append(el("div","ff-land","☀️　🏡　🌳　🐕　🌾"),el("h2","","好友农场 · 田园偷菜"),el("p","","四季田园 · "+({sun:"晴天",rain:"雨天",drought:"干旱",pests:"虫灾"}[state.weather]||state.weather)+" · "+state.season+"季 · 所有物资仅游戏内使用"));wrap.append(heading);
    let busy=false;
    const btn=(label,payload,disabled=false)=>{const b=el("button","ff-btn",label);b.disabled=disabled;b.type="button";b.addEventListener("click",async()=>{if(busy||b.disabled)return;busy=true;try{await send({...payload,revision:state.revision})}finally{busy=false}});return b};
    const section=(title,sub)=>{const s=el("section","ff-panel");s.append(el("h3","",title));if(sub)s.append(el("p","ff-muted",sub));wrap.append(s);return s};
    const input=(s,label,action)=>{const box=el("input","ff-input");box.placeholder=label;box.maxLength=32;const b=el("button","ff-btn","确认");b.type="button";b.onclick=async()=>{if(busy)return;busy=true;try{await send({type:action,code:box.value.trim(),revision:state.revision})}finally{busy=false}};s.append(box,b)};
    const p=state.own;if(!p){wrap.append(btn("创建我的农场",{type:"join"}));return}
    heading.firstChild.textContent="☀️　🏡　🌳　"+(p.dog?"🐕　":"")+(p.scarecrow?"🌾　":"")+["","🌻","🌻🌷","🌻🌷⛲","🌻🌷⛲🪴","🌻🌷⛲🪴🦋"][p.decor];
    const labelOf=(f)=>f.nickname?f.nickname+"（"+f.alias.slice(-6)+"）":f.alias;
    const friendName=(alias)=>{const f=state.friends.find(x=>x.alias===alias);return f?labelOf(f):alias};
    const total=section(labelOf(p)+" · 等级 "+p.level+" · 💰 "+p.coins+" · 经验 "+p.xp,"新手保护剩余 "+Math.ceil(p.protected/3600)+" 小时，已开垦 "+p.plots.length+"/24 格");
    total.append(btn("扩地 +3（80金币）",{type:"expand"},p.plots.length>=24),btn("装饰农场（50金币）",{type:"decor"},p.decor>=5),btn("领取大厅胜局掉落",{type:"reward"}),btn(p.remind?"关闭成熟私聊提醒":"开启成熟私聊提醒",{type:"reminder",enabled:!p.remind}),btn(p.rank?"退出公开匿名榜":"加入公开匿名榜",{type:"rank",enabled:!p.rank}));
    const nick=el("input","ff-input");nick.placeholder="好友可见昵称（可留空）";nick.maxLength=16;nick.value=p.nickname||"";
    const rename=el("button","ff-btn","保存昵称");rename.type="button";rename.onclick=async()=>{if(busy)return;busy=true;try{await send({type:"nickname",nickname:nick.value,revision:state.revision})}finally{busy=false}};total.append(nick,rename);
    const quick=el("nav","ff-quick");quick.setAttribute("aria-label","农场快捷导航");wrap.append(quick);
    const market=section("种子和菜篮","每天价格由服务器变化；稀有种子来自获胜象棋城市的真实投票");
    Object.entries(state.crops).forEach(([k,c])=>{const row=el("div","ff-row");row.append(el("b","",c.icon+c.label+" · 种子 "+p.seeds[k]+" · 库存 "+p.goods[k]),btn("买种 "+c.seed,{type:"buy",crop:k},!c.seed||!c.available||p.coins<c.seed),btn("卖出 "+c.price,{type:"sell",crop:k},!p.goods[k]));market.append(row)});
    const plotGrid=(s,plots,fr)=>{
      const grid=el("div","ff-plots");s.append(grid);
      plots.forEach((plot,i)=>{const tile=el("div","ff-plot"+(plot?.mature?" mature":""));tile.append(el("b","",i+1+"号田"));
        if(!plot){tile.append(el("div","ff-crop","🌱"));if(!fr)Object.entries(state.crops).filter(([k,c])=>c.available&&p.seeds[k]>0).forEach(([k,c])=>tile.append(btn("种"+c.label,{type:"plant",slot:i,crop:k})))}
        else {const c=state.crops[plot.crop];tile.append(el("div","ff-crop",c.icon),el("b","",c.label),el("span","",plot.mature?"成熟 · 预计 "+plot.output+" 个":"剩余 "+Math.ceil(plot.remaining/60)+" 分"));
          const progress=el("progress","ff-grow");progress.max=c.seconds;progress.value=Math.max(0,Math.min(c.seconds,c.seconds-plot.remaining));progress.setAttribute("aria-label","作物成熟进度");tile.append(progress,el("small","","浇水 "+plot.water+"/"+plot.need+" · 虫害 "+plot.pest+" · 已偷 "+plot.stolen));
          const base={slot:i,id:plot.id};if(!fr){tile.append(btn("收获",{type:"harvest",...base},!plot.mature),btn("浇水",{type:"water",...base},plot.water>=plot.need),btn("除虫",{type:"deworm",...base},!plot.pest),btn("施肥",{type:"fertilize",...base},plot.fert>=1))}
          else{const t={...base,target_rev:fr.rev};tile.append(btn("偷菜",{type:"steal",...t},fr.protected||!plot.mature||plot.stolen>=Math.floor(plot.base/5)),btn("回访放虫",{type:"pest",...t},fr.protected),btn("帮浇水",{type:"help",help:"water",...t},plot.water>=plot.need),btn("帮除虫",{type:"help",help:"deworm",...t},!plot.pest),btn("帮施肥",{type:"help",help:"fertilize",...t},plot.fert>=1))}
        }grid.append(tile)
      })
    };
    const myFarm=section("我的田园 · 装饰 "+p.decor,"成熟 "+p.plots.filter(x=>x?.mature).length+" 格 · 生长 "+p.plots.filter(x=>x&&!x.mature).length+" 格");
    plotGrid(myFarm,p.plots);
    wrap.insertBefore(myFarm,market);
    const guard=section("看门狗 · 防护","狗群、稻草人、护罩从真实大厅胜局掉落；护罩每个保护24小时");guard.append(el("p","",(p.dog?"🐕 看门狗已上岗 ":"")+(p.scarecrow?"🌾 稻草人已安装 ":"")+(p.shield_remaining>0?"🛡️ 护罩生效":"")));Object.entries(p.items).forEach(([k,n])=>guard.append(btn(({dog:"看门狗",scarecrow:"稻草人",shield:"防护罩"}[k])+" ×"+n,{type:"equip",item:k},!n||(k!=="shield"&&p[k]))));
    const order=section("每日订单",state.crops[state.order.crop].label+" ×"+state.order.qty+" → "+state.order.reward+" 金币");order.append(btn(state.order.done?"今日已完成":"交付订单",{type:"order"},state.order.done));
    const fs=section("好友与脚印","先互相验证邀请码才能访问；公开榜不会显示邀请码或账号ID");fs.append(el("p","","我的好友邀请码："+p.invite),btn("刷新邀请码",{type:"rotate_invite"}));input(fs,"好友邀请码","friend");state.requests.forEach(f=>fs.append(btn("接受 "+f.alias,{type:"accept",alias:f.alias}),btn("拒绝 "+f.alias,{type:"reject",alias:f.alias})));state.outgoing.forEach(f=>fs.append(btn("撤回邀请 "+f.alias,{type:"reject",alias:f.alias})));state.friends.forEach(f=>{const row=el("div","ff-row");row.append(el("b","",labelOf(f)+" Lv."+f.level),btn("访问",{type:"visit",alias:f.alias}),btn(f.safe?"取消免偷":"免偷",{type:"safe",alias:f.alias}),btn("解除好友",{type:"remove",alias:f.alias}));if(f.guild&&f.guild.alias!==state.guild?.alias)row.append(el("small","","公会田 · 狗 "+f.guild.dog+" · "+(f.guild.plot?.mature?"已成熟":f.guild.plot?"生长中":"空闲")),btn("偷访公会田",{type:"guild_steal",alias:f.alias,target_rev:f.guild.rev},!f.guild.plot?.mature||f.guild.protected));fs.append(row)});Object.entries(p.revenge||{}).filter(([alias])=>state.friends.some(f=>f.alias===alias)).forEach(([alias,n])=>fs.append(el("p","","仇人 "+friendName(alias)+" · 累计偷走 "+n),btn("一键回访",{type:"visit",alias})));p.notes.slice().reverse().forEach(n=>{const r=el("div","ff-row");r.append(el("span","",friendName(n.from||n.from_||"")+" "+n.text));if(n.from&&state.friends.some(f=>f.alias===n.from))r.append(btn("回访好友",{type:"visit",alias:n.from}));fs.append(r)});
    let visiting=null;
    if(state.visit){visiting=section("访问 "+labelOf(state.visit),state.visit.protected?"好友受保护，只能帮助":"每日同一好友一次，最多偷20%");plotGrid(visiting,state.visit.plots,state.visit);}
    const guild=section("公会大田","3颗稀有种子共同种植，成熟后按种植时成员快照一次性分配；最多20人");
    if(!state.guild){guild.append(btn("创建公会",{type:"guild_create"}));input(guild,"公会邀请码","guild_join")}else{const g=state.guild,base={guild_rev:g.rev};guild.append(el("p","",g.alias+" · "+g.members+" 人 · 种子 "+g.seeds+" · 看门狗 "+g.dog+" · 邀请码 "+g.code),btn("贡献稀有种子",{type:"guild_seed",...base},!p.seeds.rare),btn("贡献看门狗",{type:"guild_dog",...base},!p.items.dog));if(g.owner)guild.append(btn("种植大田",{type:"guild_plant",...base},g.seeds<3||!!g.plot));guild.append(btn(g.owner?(g.members===1?"解散公会（清空公会资源）":"退出并移交会长"):"退出公会",{type:"guild_leave",...base},!!g.plot));g.notes.forEach(n=>guild.append(el("p","","公会脚印 "+n.from+" · "+n.text)));if(g.plot)guild.append(el("p","","🍇 "+(g.plot.mature?"成熟":"剩余 "+Math.ceil(g.plot.remaining/60)+" 分")),btn("公会收获分配",{type:"guild_harvest",...base},!g.plot.mature))}
    const rank=section("匿名荣耀榜","等级榜、偷菜榜和被偷榜；好友等级可在好友页查看。");for(const [key,label] of [["level","等级榜"],["stolen","偷菜榜"],["victim","被偷榜"]]){const div=el("div","ff-rank");div.append(el("h4","",label));(state.ranking[key]||[]).forEach((r,i)=>div.append(el("p","",(i+1)+". "+r.alias+" · "+r[key])));rank.append(div);const friendRank=el("div","ff-rank");friendRank.append(el("h4","","好友"+label));state.friends.slice().sort((a,b)=>b[key]-a[key]).slice(0,10).forEach((r,i)=>friendRank.append(el("p","",(i+1)+". "+labelOf(r)+" · "+r[key])));rank.append(friendRank)}
    // Move between real panels without hunting through a 24-plot long page.
    const links=[["🌱 田地",myFarm],["🛒 集市",market],["📋 订单",order],["🛡 防护",guard],["🤝 好友",fs],...(visiting?[["👣 回访",visiting]]:[]),["🏡 公会",guild],["🏆 排行",rank]];
    for(const [label,target] of links){const jump=el("button","ff-jump",label);jump.type="button";jump.addEventListener("click",()=>target.scrollIntoView({block:"start",behavior:"smooth"}));quick.append(jump)}
    if(visiting){const returnVisit=el("button","ff-jump","↩ 回到我的田地");returnVisit.type="button";returnVisit.addEventListener("click",()=>myFarm.scrollIntoView({block:"start",behavior:"smooth"}));visiting.insertBefore(returnVisit,visiting.lastChild);}
  };
})();
