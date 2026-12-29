/* All-server annual beast raid. Rendering only; scores, turn and timing are server-authoritative. */
(() => {
  "use strict";
  const worlds = window.AdkillerWorlds = window.AdkillerWorlds || {};
  const make = (tag, cls, content) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (content !== undefined) node.textContent = String(content);
    return node;
  };
  const num = x => Number.isFinite(Number(x)) ? Number(x) : 0;
  const fmt = x => num(x).toLocaleString("zh-CN");
  const time = x => x ? new Date(num(x)*1000+8*3600000).toISOString().slice(0,16).replace("T"," ")+" (UTC+8)" : "—";
  function remain(seconds) {
    const s = Math.max(0,Math.ceil(seconds));
    if (s < 60) return s+"秒";
    if (s < 3600) return Math.floor(s/60)+"分"+(s%60)+"秒";
    if (s < 86400) return Math.floor(s/3600)+"小时"+Math.floor((s%3600)/60)+"分";
    return Math.floor(s/86400)+"天"+Math.floor((s%86400)/3600)+"小时";
  }
  function meter(label, current, maximum, cls) {
    const box=make("div","bw-meter "+cls), top=make("div","bw-meter-label");
    top.append(make("span","",label),make("strong","",fmt(current)+" / "+fmt(maximum)));
    const track=make("div","bw-track");
    track.setAttribute("role","progressbar");track.setAttribute("aria-label",label);
    track.setAttribute("aria-valuemin","0");track.setAttribute("aria-valuemax",String(Math.max(1,num(maximum))));
    track.setAttribute("aria-valuenow",String(Math.max(0,num(current))));
    const fill=make("div","bw-fill");fill.style.width=Math.min(100,Math.max(0,num(current)*100/Math.max(1,num(maximum))))+"%";
    track.append(fill);box.append(top,track);return box;
  }
  function tile(icon,label,value) {
    const box=make("div","bw-stat");
    box.append(make("span","bw-stat-icon",icon),make("strong","bw-number",value),make("small","",label));
    return box;
  }
  function actionButton(parent,label,disabled,send,payload,cls,detail) {
    const b=make("button","bw-action "+cls);b.type="button";b.disabled=disabled;
    const heading=make("span","bw-action-title",label);
    b.append(heading);if(detail)b.append(make("small","",detail));
    b.addEventListener("click",()=>{
      if (b.disabled)return;
      b.disabled=true;
      try {
        Promise.resolve(send(payload)).catch(()=>{}).finally(()=>{
          if(b.isConnected)b.disabled=disabled;
        });
      } catch (_) { if(b.isConnected)b.disabled=disabled; }
    });
    parent.append(b);
  }
  worlds.beast=function(root,s,send) {
    const own=s.self||{};
    const wrap=make("section","beast-world");
    const phase=s.phase||"idle";
    const head=make("div","bw-header");
    head.append(make("p","bw-kicker","🏮  全服共享 · 春节联机活动"),make("h2","","年兽攻城"));
    head.append(make("span","bw-badge bw-"+phase,s.phase_label||"尚未开战"));
    wrap.append(head);
    const hero=make("div","bw-hero bw-hero-"+phase);
    const skyline=make("div","bw-skyline");skyline.setAttribute("aria-hidden","true");
    for(let i=0;i<11;i++)skyline.append(make("span",""));
    const lanternL=make("div","bw-lantern bw-lantern-left","福"),lanternR=make("div","bw-lantern bw-lantern-right","春");
    lanternL.setAttribute("aria-hidden","true");lanternR.setAttribute("aria-hidden","true");
    const moon=make("div","bw-moon");moon.setAttribute("aria-hidden","true");
    const monster=make("div","bw-monster");monster.setAttribute("role","img");
    monster.setAttribute("aria-label",phase==="won"?"被击退的年兽":"卡通年兽");
    const face=make("div","bw-face");
    face.append(make("div","bw-horn bw-horn-l"),make("div","bw-horn bw-horn-r"),make("div","bw-ear bw-ear-l"),
      make("div","bw-ear bw-ear-r"),make("span","bw-brow bw-brow-l"),make("span","bw-brow bw-brow-r"),
      make("div","bw-eye bw-eye-l"),make("div","bw-eye bw-eye-r"),make("div","bw-nose"),
      make("div","bw-mouth"),make("div","bw-fang bw-fang-l"),make("div","bw-fang bw-fang-r"),
      make("div","bw-forehead","兽"));
    monster.append(face);
    const city=make("div","bw-city");city.setAttribute("aria-hidden","true");
    const gate=make("div","bw-city-gate","团结守城");
    city.append(gate);
    hero.append(moon,skyline,lanternL,lanternR,monster,city);
    if(phase==="won")hero.append(make("div","bw-celebrate","🎉 全服齐心击退年兽"));
    if(phase==="lost")hero.append(make("div","bw-celebrate","本期结束，下次再守城"));
    wrap.append(hero);
    const meters=make("div","bw-meters");
    meters.append(meter("年兽全服共享生命",s.hp,s.max_hp,"bw-health"));
    meters.append(meter("春联削弱值",s.ward,s.max_ward,"bw-ward"));
    if(phase==="prep")meters.append(make("small","bw-hint","备战阶段最多将生命降至 "+fmt(s.prep_floor)+"，决战后才可击退。"));
    wrap.append(meters);
    const timing=make("div","bw-timing");
    const dateRows=[["开场",s.starts],["决战",s.finale],["结束",s.ends]];
    if(s.event_id) {
      timing.append(make("div","bw-timing-title", "第 "+s.event_id+" 期 · "+(s.preset==="training"?"演练活动":"除夕正式活动")));
      for(const [label,ts] of dateRows)timing.append(make("small","",label+"："+time(ts)));
    }
    const deadline=phase==="scheduled"?s.starts:phase==="prep"?s.finale:phase==="final"?s.ends:0;
    if(deadline)timing.append(make("strong","bw-countdown",(phase==="scheduled"?"距开场":phase==="prep"?(s.preset==="training"?"距演练决战":"距除夕决战"):"距决战结束")+" · "+remain(num(deadline)-num(s.now))));
    if(phase==="idle")timing.append(make("strong","bw-countdown","等待机器人所有者安排本期活动"));
    wrap.append(timing);
    const stats=make("div","bw-grid bw-global");
    stats.append(tile("👥","全服参与人数",fmt(s.participants)),tile("🎆","全服伤害",fmt(s.damage)),
      tile("🧧","共贴春联",fmt(s.couplets)),tile("⚔","总迎战回合",fmt(s.actions)));
    wrap.append(stats);
    const queue=make("div","bw-card");
    queue.append(make("h3","","城门排队 · 轮流迎战"));
    const live=phase==="prep"||phase==="final";
    if(live){
      queue.append(make("p","bw-queue-count","排队人数 "+fmt(s.queue_count)+" / "+fmt(s.queue_limit)));
      const stage=make("div","bw-queue-strip");
      const n=Math.min(12,Math.max(0,num(s.queue_count)));
      for(let i=0;i<12;i++){
        const slot=make("span","bw-slot"+(i<n?" bw-occupied":"")+(i===0&&s.active?" bw-active":"")+(own.position===i+1?" bw-own":""),i+1);
        slot.setAttribute("aria-label",(i+1)+"号排位"+(own.position===i+1?"（我的位置）":""));
        stage.append(slot);
      }
      queue.append(stage);
      if(num(s.queue_count)>12)queue.append(make("small","","另有 "+(num(s.queue_count)-12)+" 位排队"));
      let cue="当前空闲，排队后由服务器分配回合。";
      if(s.prepared)cue="🎊 备战已完成，等待决战时段！";
      else if(own.your_turn)cue="轮到你迎战！剩余 "+remain(num(s.active_until)-num(s.now));
      else if(own.ticket)cue="你的排位第 "+own.position+" 位；当前回合剩 "+remain(num(s.active_until)-num(s.now));
      else if(s.active)cue="勇士正在迎战 · 当前回合剩 "+remain(num(s.active_until)-num(s.now));
      queue.append(make("div","bw-cue"+(own.your_turn?" bw-cue-your":""),cue));
      const controls=make("div","bw-controls");
      if(own.ticket) {
        actionButton(controls,"退出队列",false,send,{op:"leave",event_id:s.event_id,ticket:own.ticket},"bw-secondary","释放本次排位");
      } else {
        let hint="领取一次排队票 · 免费";
        if(num(own.used)>=num(own.quota))hint="本阶段今日次数用完";
        else if(num(own.join_after)>num(s.now))hint="稍后重试 · "+remain(num(own.join_after)-num(s.now));
        else if(s.prepared)hint="备战已完成";
        actionButton(controls,"登上迎战队列",!s.can_join,send,{op:"join",event_id:s.event_id},"bw-primary",hint);
      }
      queue.append(controls);
      const moves=make("div","bw-actions");
      actionButton(moves,"🎆 虚拟鞭炮",!s.can_firecracker,send,{op:"firecracker",event_id:s.event_id,ticket:own.ticket||0},"bw-fire","预计生命 -"+fmt(s.firecracker_damage));
      actionButton(moves,"🧧 贴春联",!s.can_couplet,send,{op:"couplet",event_id:s.event_id,ticket:own.ticket||0},"bw-couplet","削弱 +"+fmt(s.couplet_weakening)+" · 生命 -"+fmt(s.couplet_damage));
      queue.append(moves);
      queue.append(make("small","bw-hint","仅轮到自己时可执行一种虚拟行动；票据一次有效。超时释放回合。"));
    }else queue.append(make("p","",phase==="scheduled"?"开场后才可排队。":"本期不可迎战，等待下期安排。"));
    wrap.append(queue);
    const mine=make("div","bw-card");
    mine.append(make("h3","","我的守城荣誉"));
    const personal=make("div","bw-grid");
    personal.append(tile("🎖","本期参与",fmt(own.actions)),tile("🏮","累计伤害",fmt(own.damage)),
      tile("🧧","贡献春联",fmt(own.couplets)),tile("📅","今日阶段次数",fmt(own.used)+" / "+fmt(own.quota)));
    mine.append(personal);
    mine.append(make("small","bw-hint","次数按 UTC+8 午夜重置；身份只用于限额与本人荣誉，公开仅显示汇总。无任何资金或兑奖。"));
    wrap.append(mine);
    if(Array.isArray(s.history)&&s.history.length){
      const past=make("div","bw-card bw-history");
      past.append(make("h3","","往届守城记录"));
      const result={won:"凯旋",lost:"未达成",cancelled:"已取消"};
      for(const record of s.history.slice(0,5)){
        const row=make("div","bw-history-row");
        row.append(make("strong","","第 "+record.event_id+" 期 · "+(result[record.result]||"已结束")),
          make("span","",fmt(record.participants)+" 人 · "+fmt(record.damage)+" 伤害"));
        past.append(row);
      }
      wrap.append(past);
    }
    root.replaceChildren(wrap);
  };
})();
