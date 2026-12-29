/* Real shared island map; every action uses the authenticated world API. */
(() => {
  "use strict";
  window.AdkillerWorlds = window.AdkillerWorlds || {};
  window.AdkillerWorlds.island = function(root,state,send) {
    const el=(tag,cls,text)=>{
      const n=document.createElement(tag);
      if(cls)n.className=cls;
      if(text!==undefined)n.textContent=String(text);
      return n;
    };
    const svg=(tag,attrs)=>{
      const n=document.createElementNS("http://www.w3.org/2000/svg",tag);
      for(const [k,v] of Object.entries(attrs))n.setAttribute(k,String(v));
      return n;
    };
    const zones=Array.isArray(state.zones)?state.zones:[];
    const routes=Array.isArray(state.routes)?state.routes:[];
    const own=state.own;
    const resources=state.resources||{};
    const factions=state.factions||{};
    const labels=Object.fromEntries(zones.map(z=>[z.id,z]));
    const base=el("section","island-world");
    root.replaceChildren(base);
    const now=Number(state.now)||Date.now()/1000;
    const secondsUntil=t=>Math.max(0,Math.ceil(Number(t||0)-now));
    const timeText=s=>s<=0?"现在":s>=3600?Math.ceil(s/3600)+"小时":s>=60?Math.ceil(s/60)+"分钟":s+"秒";
    const current=own?labels[own.zone]:null;
    const destination=own?labels[own.dest]:null;
    const flying=!!destination;
    let busy=false;
    const act=(payload)=>{
      if(busy)return;
      busy=true;
      for(const b of base.querySelectorAll("button"))b.disabled=true;
      // The outer world layer renders the authoritative response or handles
      // errors; detach/re-enable buttons only if this view still exists.
      const disabled=Array.from(base.querySelectorAll("button[data-wi-action]")).filter(b=>b.dataset.wiDisabled==="0");
      Promise.resolve().then(()=>send({...payload,revision:state.revision})).catch(()=>{}).finally(()=>{
        busy=false;
        if(base.isConnected)disabled.forEach(b=>b.disabled=false);
      });
    };
    const button=(label,cls,payload,disabled=false)=>{
      const b=el("button",cls,label);
      b.type="button";b.disabled=!!disabled;b.dataset.wiAction="1";b.dataset.wiDisabled=disabled?"1":"0";
      b.addEventListener("click",()=>act(payload));return b;
    };
    const panel=(heading,sub)=>{
      const n=el("section","wi-panel");
      n.append(el("h3","wi-panel-title",heading));
      if(sub)n.append(el("p","wi-muted",sub));
      base.append(n);return n;
    };
    const head=el("header","wi-head");
    head.append(el("div","wi-overline","SKY ATLAS / CLOUDWARD"),el("h2","","☁ 浮岛天空世界"),
      el("p","","每日漂移航线、公共物资仓库、天空阵营争夺"));
    const daily=el("div","wi-day");
    daily.append(el("span","",state.day+" · UTC+8"),el("span","","下次漂移："+timeText(secondsUntil(state.next_day))));
    head.append(daily);base.append(head);

    const rank=el("div","wi-rank");
    for(const [k,v] of Object.entries(factions)){
      const score=el("div","wi-team wi-team-"+k);
      score.append(el("span","wi-team-icon",k==="sun"?"☀":"☾"),el("strong","",v),
        el("b","",String((state.claims||{})[k]||0)+" 岛"));
      rank.append(score);
    }
    base.append(rank);

    const mapPanel=panel("天空航线图","点击可达浮岛立即启航；保底航道在恶劣天气下仍可通行。");
    const map=el("div","wi-map");
    const lines=svg("svg",{viewBox:"0 0 100 100",preserveAspectRatio:"none","aria-hidden":"true",class:"wi-lines"});
    const openRoutes=routes.filter(r=>r.open);
    for(const route of openRoutes){
      const a=labels[route.a], b=labels[route.b]; if(!a||!b)continue;
      const active=own && (a.id===own.zone||b.id===own.zone);
      lines.append(svg("line",{x1:a.x,y1:a.y,x2:b.x,y2:b.y,class:"wi-route"+(active?" wi-route-active":"")+(route.corridor?" wi-corridor":"")}));
    }
    map.append(lines);
    function reachable(z){
      return own&&!flying&&openRoutes.find(r=>(r.a===own.zone&&r.b===z.id)||(r.b===own.zone&&r.a===z.id));
    }
    const weatherIcons={clear:"☀",wind:"≈",storm:"ϟ"};
    for(const z of zones){
      const route=reachable(z);
      const cls="wi-node wi-weather-"+z.weather+(current&&current.id===z.id?" wi-current":"")+(route?" wi-reachable":"");
      const n=route?button("",cls,{type:"travel",to:z.id}):el("div",cls);
      n.style.left=Number(z.x)+"%";
      n.style.top=Number(z.y)+"%";
      n.title=z.label+" · "+z.weather_label+(route?" · 航程 "+route.seconds+"秒":"");
      const icon=el("span","wi-isle-icon",z.id==="harbor"?"⚓":z.resource==="wood"?"♣":z.resource==="crystal"?"◆":"✿");
      const name=el("strong","",z.label);
      const flag=el("small","",weatherIcons[z.weather]||"☁");
      if(z.claim&&z.claim.owner)flag.textContent+=(z.claim.owner==="sun"?" ☀":" ☾");
      n.append(icon,name,flag);map.append(n);
    }
    if(own&&current){
      const ship=el("span","wi-ship",flying?"✦":"◆");
      let x=Number(current.x),y=Number(current.y);
      if(destination){
        const factor=Math.max(0,Math.min(1,(now-own.departed)/(own.arrival-own.departed||1)));
        x+=(destination.x-x)*factor;y+=(destination.y-y)*factor;
      }
      ship.style.left=x+"%";ship.style.top=y+"%";ship.setAttribute("aria-label","你的飞船");map.append(ship);
    }
    mapPanel.append(map);
    const legend=el("div","wi-map-legend");
    legend.append(el("span","","♣ 云木"),el("span","","◆ 星晶"),el("span","","✿ 风粮"),
      el("span","","☀ 晴空　≈ 疾风　ϟ 风暴"),el("span","","实线：开放 / 保底路线"));
    mapPanel.append(legend);

    if(!own){
      const join=panel("加入天空阵营","自由选择虚构阵营，非真实位置。初始物资相同，绑定后不可反复换阵营领取。");
      const actions=el("div","wi-actions");
      for(const [k,v] of Object.entries(factions))actions.append(button("加入 "+v,"wi-button wi-button-"+k,{type:"join",faction:k}));
      join.append(actions);
    }else{
      const location=panel("你的航行日志",flying?
        (current.label+" → "+destination.label+" · 预计 "+timeText(secondsUntil(own.arrival))+" 后抵达"):
        ((current?current.label:"浮岛")+" · "+factions[own.faction]+" · 荣誉 "+own.honor));
      if(flying){
        const track=el("div","wi-track");
        const fill=el("span","wi-track-fill");
        const pct=Math.max(0,Math.min(100,100*(now-own.departed)/(own.arrival-own.departed||1)));
        fill.style.width=pct+"%";track.append(fill);location.append(track);
        location.append(el("p","wi-muted","航行期间不能采集、交换或争夺。漂移、配置更改不会改写已发航的到达时间。"));
      }else{
        const list=el("div","wi-routes");
        for(const route of routes.filter(r=>r.a===own.zone||r.b===own.zone)){
          const z=labels[route.a===own.zone?route.b:route.a];
          if(!z)continue;
          const line=el("div","wi-route-item");
          line.append(el("span","",z.label+" · "+z.weather_label+" · "+(route.open?route.seconds+"秒":route.reason)),
            button(route.open?"启航":"未开放","wi-button",{type:"travel",to:z.id},!route.open));
          list.append(line);
        }
        location.append(list);
      }
      const goods=panel("货舱与采集","每种物资最多 "+state.player_cap+" 份。物资和荣誉只用于免费虚构游戏。");
      const inv=el("div","wi-inventory");
      for(const [r,label] of Object.entries(resources)){
        const card=el("div","wi-good");
        card.append(el("span","",label),el("strong","",own.inventory[r]||0));inv.append(card);
      }
      goods.append(inv);
      if(current){
        const cool=secondsUntil(own.gather_ready);
        goods.append(button("采集 "+current.resource_label+(cool>0?" · "+cool+"秒冷却":"")+"（今日剩 "+own.gathers_left+"）",
          "wi-button wi-wide",{type:"gather"},flying||cool>0||own.gathers_left<=0));
      }

      if(state.market&&!flying){
        const trade=panel("公共物资仓库","所有玩家共享库存，实际按服务器当日汇率交换。");
        const stock=el("div","wi-inventory");
        for(const [r,label] of Object.entries(resources)){
          const card=el("div","wi-good wi-stock");
          card.append(el("span","",label),el("strong","",state.market.stocks[r]||0));stock.append(card);
        }
        trade.append(stock);
        const cool=secondsUntil(own.trade_ready);
        trade.append(el("p","wi-muted","今日剩余 "+own.trades_left+" 次"+(cool?" · 冷却 "+cool+"秒":"")));
        const offers=el("div","wi-offers");
        for(const offer of state.market.offers){
          offers.append(button("−"+offer.cost+" "+resources[offer.give]+" → +"+offer.reward+" "+resources[offer.get],
            "wi-button wi-offer",{type:"trade",give:offer.give,get:offer.get},!offer.available||cool>0||own.trades_left<=0));
        }
        trade.append(offers);
      }
    }

    const contest=panel("浮岛争夺 · 天空荣誉","虚构阵营协作竞争，风港为和平区，风暴时暂停。消耗游戏内星晶与风粮；不扣除其他玩家的物资。");
    const threshold=Number(state.claim_threshold)||12;
    for(const zone of zones.filter(z=>z.claim)){
      const cl=zone.claim, card=el("div","wi-claim-card");
      const title=el("div","wi-claim-title");
      title.append(el("strong","",zone.label),el("span","",!zone.contest_open?"风暴暂停":cl.owner?"归属："+factions[cl.owner]:"等待争夺"));
      card.append(title);
      for(const [f,label] of Object.entries(factions)){
        const row=el("div","wi-score-row");const bar=el("div","wi-meter");
        const fill=el("span","wi-meter-"+f);
        fill.style.width=Math.min(100,(cl[f]||0)*100/Math.max(threshold,cl.sun||0,cl.moon||0))+"%";
        bar.append(fill);row.append(el("span","",label),bar,el("b","",cl[f]||0));card.append(row);
      }
      if(own && current && current.id===zone.id && !flying){
        const cool=secondsUntil(own.contest_ready);
        card.append(button("贡献占岛进度（2星晶 + 1风粮）"+(cool?" · 冷却 "+cool+"秒":""),
          "wi-button wi-wide",{type:"contest"},!zone.contest_open||cool>0||own.contests_left<=0||
          own.inventory.crystal<2||own.inventory.grain<1));
        card.append(el("p","wi-muted","今日剩余 "+own.contests_left+" 次争夺，累计达到 "+threshold+" 进度并领先后可夺取归属。"));
      }
      contest.append(card);
    }
    base.append(el("p","wi-disclaimer","☁ 免费天空世界 · 所有物资及荣誉均无现金价值 · 岛屿归属每日更新"));
  };
})();
