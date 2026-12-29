/* Shared server terraforming: the DOM never determines resource or progress. */
(() => {
  "use strict";
  window.AdkillerWorlds = window.AdkillerWorlds || {};
  let selectedSector = 0;

  const make = (tag, text, cls) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text !== undefined) el.textContent = String(text);
    return el;
  };
  const number = (n) => Number.isFinite(Number(n)) ? Number(n) : 0;
  const fmt = n => number(n).toLocaleString("zh-CN");
  const labels = ["荒地 · 建设大气", "有大气 · 汇聚海洋", "有海洋 · 培育森林", "森林已建成 · 生态养护"];
  const stageIcons = ["🪨", "🌫", "🌊", "🌳"];
  const badge = (label, value) => {
    const box = make("div", undefined, "pw-metric");
    box.append(make("span", label), make("strong", value));
    return box;
  };
  const progress = (value, max, label) => {
    const bar = make("progress", undefined, "pw-progress");
    bar.max = Math.max(1, max);
    bar.value = Math.max(0, Math.min(bar.max, value));
    bar.setAttribute("aria-label", label);
    return bar;
  };
  const timeLeft = seconds => {
    if (seconds <= 0) return "已到期";
    const days = Math.floor(seconds / 86400);
    const hours = Math.floor(seconds % 86400 / 3600);
    const mins = Math.floor(seconds % 3600 / 60);
    return days + "天 " + hours + "时 " + mins + "分";
  };

  window.AdkillerWorlds.planet = function renderPlanet(root, state, send) {
    root.replaceChildren();
    const main = make("section", undefined, "planet-world");
    root.append(main);
    const season = state.season || {};
    const totals = state.totals || {};
    const own = state.self || {};
    const regions = Array.isArray(state.regions) ? state.regions : [];
    const active = state.can_play === true;

    const hero = make("div", undefined, "pw-hero");
    const head = make("div", undefined, "pw-hero-text");
    head.append(make("p", "全服接力 · TERRAFORM", "pw-kicker"),
      make("h2", "星球改造计划"), make("p", "让荒芜星球焕发生机。探索、建设、共享全服进度。"));
    const seasonLabel = season.id ? "第 " + fmt(season.id) + " 赛季" : "等候首季";
    head.append(make("span", seasonLabel + (active ? " · " + timeLeft(number(season.closes_at) - number(state.server_now)) :
      season.status === "closed" ? " · 已归档" : " · 未开启"), "pw-season"));
    const sphere = make("div", undefined, "pw-sphere");
    const complete = number(totals.completed_projects);
    sphere.dataset.phase = String(number(totals.forest) > 0 ? 3 : number(totals.ocean) > 0 ? 2 : number(totals.atmosphere) > 0 ? 1 : 0);
    sphere.append(make("span", fmt(complete) + " / " + regions.length * 3), make("small", "全服工程"));
    hero.append(head, sphere); main.append(hero);

    const milestones = make("div", undefined, "pw-milestones");
    [
      ["🌫 大气层", totals.atmosphere, "pw-atmosphere"],
      ["🌊 海洋", totals.ocean, "pw-ocean"],
      ["🌳 森林", totals.forest, "pw-forest"]
    ].forEach(([name, count, cls]) => {
      const item = make("div", undefined, "pw-milestone " + cls);
      const value = number(count);
      item.append(make("strong", name), progress(value, regions.length, name),
        make("small", fmt(value) + " / " + regions.length + " 区已建成"));
      milestones.append(item);
    });
    main.append(milestones);
    const section = make("div", undefined, "pw-panel");
    section.append(make("h3", "星球全息地图"), make("p", "选择地图区域进行探索或建设。全服所有区域的大气完成后开放海洋，海洋完成后开放森林。", "pw-sub"));
    const map = make("div", undefined, "pw-map");
    if (!regions.some(r => number(r.id) === selectedSector)) selectedSector = regions.length ? number(regions[0].id) : 0;
    regions.forEach(r => {
      const stage = Math.max(0, Math.min(3, number(r.stage)));
      const tile = make("button", undefined, "pw-tile pw-stage-" + stage);
      tile.type = "button";
      tile.setAttribute("aria-pressed", String(number(r.id) === selectedSector));
      tile.append(make("span", stageIcons[stage], "pw-tile-icon"),
        make("strong", r.name),
        make("small", stage === 3 ? "养护 " + fmt(r.maintenance) : fmt(r.progress) + "/" + (r.goal ? fmt(r.goal) : "—")));
      if (stage !== 3) tile.append(progress(number(r.progress), number(r.goal), String(r.name) + "工程进度"));
      tile.addEventListener("click", () => {
        selectedSector = number(r.id);
        renderPlanet(root, state, send);
      });
      map.append(tile);
    });
    section.append(make("p", "本服当前工程：" + labels[Math.max(0, Math.min(3, number(totals.global_stage)))], "pw-sub"), map);
    main.append(section);

    const area = regions.find(r => number(r.id) === selectedSector);
    if (area) {
      const stage = Math.max(0, Math.min(3, number(area.stage)));
      const detail = make("section", undefined, "pw-panel pw-detail pw-stage-" + stage);
      const title = make("div", undefined, "pw-section-title");
      title.append(make("h3", stageIcons[stage] + " " + area.name), make("span", labels[stage], "pw-stage-label"));
      detail.append(title);
      const desc = [
        "在本区域建设可维持生命的大气层，后续才能汇聚海洋。",
        "大气已建成，投入建设物资汇聚本区域的海洋。",
        "海洋已建成，投入建设物资扩展本区域的森林。",
        "本区域已完成三段建设！继续贡献物资，累积生态养护。"
      ];
      detail.append(make("p", desc[stage], "pw-sub"));
      if (area.available !== true) detail.append(make("p", "🔒 等待全服当前阶段全部建成，随后开放本区域工程。", "pw-sub"));
      if (stage < 3) {
        detail.append(progress(number(area.progress), number(area.goal), "当前工程"),
          make("small", "全服共享工程 " + fmt(area.progress) + " / " + (area.goal ? fmt(area.goal) : "待开季"), "pw-progress-label"));
      } else {
        detail.append(make("p", "累计生态养护：" + fmt(area.maintenance) + " 物资", "pw-progress-label"));
      }
      detail.append(make("p", "历史区域探索：" + fmt(area.explorations) + " 次", "pw-sub"));
      const actions = make("div", undefined, "pw-actions");
      function actionButton(text, isEnabled, payload, extra = "") {
        const b = make("button", text, "pw-action " + extra);
        b.type = "button";
        b.disabled = !isEnabled;
        b.addEventListener("click", () => {
          if (b.disabled) return;
          const peers = Array.from(actions.querySelectorAll("button"));
          const states = peers.map(el => el.disabled);
          peers.forEach(el => { el.disabled = true; });
          actions.setAttribute("aria-busy", "true");
          Promise.resolve().then(() => send({
            ...payload,
            season: number(season.id), day: number(own.day),
            revision: number(own.revision), sector: number(area.id)
          })).catch(() => { /* common world client displays errors */ }).finally(() => {
            peers.forEach((el, i) => { el.disabled = states[i]; });
            actions.removeAttribute("aria-busy");
          });
        });
        return b;
      }
      const exploreAllowed = active && number(own.explores_left) > 0 && number(own.balance) + number(state.explore_yield) <= number(state.balance_cap);
      actions.append(actionButton("🔭 探索（+" + fmt(state.explore_yield) + " 物资）", exploreAllowed, {op: "explore"}, "pw-explore"));
      const donationMax = Math.min(number(state.max_donation), number(own.balance),
        number(own.donations_left), stage < 3 ? number(area.goal) - number(area.progress) : number(state.max_donation));
      for (let amount = 1; amount <= number(state.max_donation); amount++) {
        actions.append(actionButton((stage === 3 ? "养护 " : "建设 +") + amount,
          active && area.available === true && amount <= donationMax, {op:"contribute", stage, amount}, "pw-contribute"));
      }
      detail.append(actions,
        make("small", active ? "每人每日探索与贡献均有限。建设阶段发生变化请刷新后继续。"
          : "赛季未开启或已结束，等待所有者开启下一季。既有地图与进度不会清空。", "pw-sub"));
      main.append(detail);
    }

    const bag = make("section", undefined, "pw-panel");
    bag.append(make("h3", "我的探索背包"));
    const metrics = make("div", undefined, "pw-metrics");
    metrics.append(badge("建设物资", fmt(own.balance) + "/" + fmt(state.balance_cap)),
      badge("今日探索剩余", fmt(own.explores_left)),
      badge("今日可贡献", fmt(own.donations_left)),
      badge("本季贡献", fmt(own.season_contribution)),
      badge("历代贡献", fmt(own.lifetime_contribution)));
    bag.append(metrics, make("p", "每日限额按 UTC 00:00 重置（北京时间 08:00）。物资和贡献仅为内部虚拟游戏数据，不可交易或兑换。", "pw-sub"));
    main.append(bag);

    const history = make("section", undefined, "pw-panel");
    history.append(make("h3", "世代接力档案"));
    const year = make("div", undefined, "pw-metrics");
    year.append(badge("本季参与者", fmt(season.participants)), badge("本季全服贡献", fmt(season.contributions)),
      badge("本季建成工程", fmt(season.advances)), badge("生态养护总量", fmt(totals.maintenance)));
    history.append(year);
    const log = Array.isArray(state.history) ? state.history : [];
    if (!log.length) history.append(make("p", "首个赛季完成后，将保留全服成果快照。下一代在现有星球上继续建设。", "pw-sub"));
    else log.forEach(s => {
      const row = make("article", undefined, "pw-history-row");
      row.append(make("strong", "第 " + fmt(s.id) + " 赛季"), make("span",
        fmt(s.participants) + "人参与 · " + fmt(s.contributions) + "物资 · 森林 " + fmt(s.complete_regions) + "/" + regions.length));
      history.append(row);
    });
    main.append(history);
  };
})();
