/* Farm + restaurant: renders server-owned state, sends only requested actions. */
(function () {
  "use strict";
  window.AdkillerWorlds = window.AdkillerWorlds || {};
  const elem = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = String(text);
    return node;
  };
  const section = (cls, title, note) => {
    const node = elem("section", "fw-section " + cls);
    node.append(elem("h3", "", title));
    if (note) node.append(elem("p", "fw-note", note));
    return node;
  };
  const metric = (label, value) => {
    const node = elem("div", "fw-metric");
    node.append(elem("strong", "", value), elem("span", "", label));
    return node;
  };
  const progress = (value, max, label) => {
    const node = elem("progress", "fw-progress");
    node.max = Math.max(1, max);
    node.value = Math.max(0, Math.min(value, max));
    node.setAttribute("aria-label", label);
    return node;
  };
  const seconds = n => n < 60 ? n + "秒" : Math.floor(n / 60) + "分" + (n % 60 ? " " + n % 60 + "秒" : "");
  const iconText = (icon, title, value) => {
    const node = elem("div", "fw-token");
    node.append(elem("span", "fw-icon", icon), elem("span", "", title), elem("b", "", value));
    return node;
  };

  window.AdkillerWorlds.farm = function (root, state, send) {
    const home = elem("article", "farm-world");
    const shared = state.shared, own = state.own, crops = state.crops, recipes = state.recipes;
    const exhausted = own && own.used >= state.daily_limit;
    let sending = false;
    const button = (label, payload, disabled, detail) => {
      const b = elem("button", "fw-btn", label);
      b.type = "button";
      b.disabled = Boolean(disabled);
      if (detail) {
        b.title = detail;
        b.setAttribute("aria-label", detail);
      }
      b.addEventListener("click", async () => {
        if (sending || b.disabled) return;
        sending = true;
        // The shared shell handles feedback, authentication, and refresh.
        const buttons = Array.from(home.querySelectorAll("button"));
        const before = buttons.map(node => node.disabled);
        buttons.forEach(node => node.disabled = true);
        try {
          await send({ ...payload, revision: state.revision });
        } catch (_) {
          // The shell owns error presentation; never fabricate successful goods.
        } finally {
          sending = false;
          buttons.forEach((node, i) => node.disabled = before[i]);
        }
      });
      return b;
    };

    const title = elem("header", "fw-hero");
    const scene = elem("div", "fw-sky");
    scene.append(elem("div", "fw-sun", "☀"), elem("div", "fw-hero-icons", "🌾 🏡 🚚 🧺 🍽️"));
    const heading = elem("div", "fw-hero-copy");
    heading.append(elem("span", "fw-kicker", "CO-OP HARVEST"),
                   elem("h2", "", "农场 × 餐厅供应链"),
                   elem("p", "", "耕种、运输、烹饪、出餐，再把种子送回农田。"));
    title.append(scene, heading);
    home.append(title);

    const supply = section("fw-supply", "合作供应链 · 全服共享");
    const map = elem("div", "fw-map");
    const nodes = [
      ["🌾", "农场队", shared.teams.farm + " 位农民", "已收获 " + shared.harvested + " 份"],
      ["🚚", "运输仓储", shared.delivered + " 份累计送达", "今日 " + shared.today_delivered + " 份"],
      ["🍽️", "餐厅队", shared.teams.restaurant + " 位厨师", "已出餐 " + shared.served + " 道"],
    ];
    nodes.forEach((entry, i) => {
      const card = elem("div", "fw-map-node");
      card.append(elem("span", "fw-map-icon", entry[0]), elem("strong", "", entry[1]),
                  elem("span", "fw-map-detail", entry[2]), elem("small", "", entry[3]));
      map.append(card);
      if (i < 2) map.append(elem("span", "fw-arrow", "➜"));
    });
    const feedback = elem("div", "fw-return");
    feedback.append(elem("span", "", "↶ 共用种子回流"),
                    elem("strong", "", "🌱 " + shared.seeds + " / " + state.seed_cap),
                    progress(shared.seeds, state.seed_cap, "共用种子储备"));
    supply.append(map, feedback);
    home.append(supply);

    const community = section("fw-community", "村庄发展");
    community.append(elem("strong", "fw-title-accent", "🏡 " + shared.level.name));
    if (shared.level.next) {
      community.append(progress(shared.served - shared.level.start, shared.level.next - shared.level.start,
                                "村庄升级进度"),
                       elem("p", "fw-note", "累计出餐 " + shared.served + " / " + shared.level.next + " 道，解锁下一个发展阶段"));
    } else {
      community.append(progress(1, 1, "村庄已发展到最高阶段"),
                       elem("p", "fw-note", "最高发展阶段已完成，继续累积全服出餐记录。"));
    }
    const daily = elem("div", "fw-metrics");
    daily.append(metric("今日合作出餐", shared.today_served), metric("累计种植", shared.planted),
                 metric("累计烹饪", shared.cooked));
    community.append(daily);
    home.append(community);

    const pantry = section("fw-pantry", "🧺 餐厅共用食材仓库",
                           "农场配送进入共用库存，餐厅开炉立即消耗真实食材。");
    const stockGrid = elem("div", "fw-stock-grid");
    Object.entries(crops).forEach(([key, crop]) => {
      const card = elem("div", "fw-stock");
      card.append(iconText(crop.icon, crop.label, shared.pantry[key] + " / " + state.pantry_cap),
                  progress(shared.pantry[key], state.pantry_cap, crop.label + "仓储占用"));
      stockGrid.append(card);
    });
    pantry.append(stockGrid);
    home.append(pantry);

    if (!state.role || !own) {
      const choose = section("fw-choose", "加入合作队伍", "选择后保持这一职业；两个队伍共享全服仓库及发展成果。");
      const roles = elem("div", "fw-role-grid");
      const farm = elem("div", "fw-role fw-role-farm");
      farm.append(elem("span", "fw-role-icon", "🧑‍🌾"), elem("h4", "", "农场队"),
                  elem("p", "", "专属六块农田，种植、收获、配送食材。每天自动补充基础种子。"),
                  button("加入农场队", {type: "join", role: "farm"}, false));
      const kitchen = elem("div", "fw-role fw-role-kitchen");
      kitchen.append(elem("span", "fw-role-icon", "🧑‍🍳"), elem("h4", "", "餐厅队"),
                     elem("p", "", "专属两个料理台，从共用仓库取料、出餐并回补种子。"),
                     button("加入餐厅队", {type: "join", role: "restaurant"}, false));
      roles.append(farm, kitchen);
      choose.append(roles);
      home.append(choose);
      root.replaceChildren(home);
      return;
    }

    const profile = section("fw-profile", state.role === "farm" ? "🧑‍🌾 我的农场" : "🧑‍🍳 我的餐厅");
    const quota = elem("div", "fw-profile-row");
    quota.append(elem("span", "", "每日操作 " + own.used + " / " + state.daily_limit),
                 elem("span", "", "生产节奏：" + state.pace));
    profile.append(quota, progress(own.used, state.daily_limit, "今日已使用操作额度"));
    const metrics = elem("div", "fw-metrics");
    if (state.role === "farm") {
      metrics.append(metric("每日余种", own.personal_seeds), metric("我的收获", own.harvested),
                     metric("我的配送", own.delivered));
    } else {
      metrics.append(metric("我的出餐", own.served), metric("剩余操作", Math.max(0, state.daily_limit - own.used)));
    }
    profile.append(metrics, elem("p", "fw-note", exhausted
      ? "今日操作额度已用完，UTC 零点恢复；成熟的任务不会消失。"
      : "每日额度 UTC 零点恢复；作物、食材与料理任务会跨日保留。"));
    home.append(profile);

    if (state.role === "farm") {
      const farm = section("fw-field-wrap", "🌱 我的六格农田",
                           "先用每日基础种子，耗尽后使用餐厅返回的共用种子。");
      const fields = elem("div", "fw-fields");
      own.plots.forEach((plot, i) => {
        const cell = elem("div", "fw-plot " + (!plot ? "fw-empty-plot" : plot.ready ? "fw-ripe" : "fw-growing"));
        cell.append(elem("small", "fw-slot", "田地 " + (i + 1)));
        if (!plot) {
          cell.append(elem("div", "fw-plant-icon", "🟫"), elem("strong", "", "空地"));
          const choices = elem("div", "fw-choices");
          Object.entries(crops).forEach(([key, crop]) => {
            const noSeeds = own.personal_seeds + shared.seeds < 1;
            choices.append(button(crop.icon + " " + crop.label + " · " + seconds(crop.seconds),
                                  {type: "plant", slot: i, crop: key}, exhausted || noSeeds,
                                  "田地 " + (i + 1) + " 种植" + crop.label));
          });
          cell.append(choices);
        } else {
          const crop = crops[plot.crop];
          cell.append(elem("div", "fw-plant-icon", plot.ready ? crop.icon : "🌱"),
                      elem("strong", "", crop.label));
          if (plot.ready) {
            cell.append(elem("small", "fw-ripe-note", "已成熟 · " + crop.yield + " 份"),
                        button("收获 " + crop.yield + " 份", {type: "harvest", slot: i},
                               exhausted || own.stock[plot.crop] + crop.yield > state.inventory_cap,
                               "田地 " + (i + 1) + " 收获" + crop.label));
          } else {
            cell.append(elem("small", "fw-timer", "预计 " + seconds(plot.remaining) + " 成熟"));
          }
        }
        fields.append(cell);
      });
      farm.append(fields);
      home.append(farm);

      const inventory = section("fw-inventory", "🚚 我的仓库和配送",
                                "配送不会凭空产货：从个人仓库扣除同样数量，再进入共用餐厅仓库。");
      const crates = elem("div", "fw-stock-grid");
      Object.entries(crops).forEach(([key, crop]) => {
        const c = elem("div", "fw-stock");
        const n = own.stock[key];
        const max = Math.max(0, Math.min(n, state.delivery_cap, state.pantry_cap - shared.pantry[key]));
        c.append(iconText(crop.icon, crop.label, n + " / " + state.inventory_cap));
        c.append(progress(n, state.inventory_cap, crop.label + "个人仓库"));
        const amounts = elem("div", "fw-deliver-options");
        [1, 3, max].filter((v, i, a) => v > 0 && a.indexOf(v) === i).forEach(value =>
          amounts.append(button("送 " + value + " 份", {type: "deliver", crop: key, amount: value},
                                exhausted || value > max, "配送" + crop.label + " " + value + "份")));
        c.append(amounts);
        crates.append(c);
      });
      inventory.append(crates);
      home.append(inventory);
    } else {
      const restaurant = section("fw-kitchen-wrap", "🔥 我的两座料理台",
                                 "选择菜品即消耗共用食材，料理完成后出餐才会给农场返回种子。");
      const stations = elem("div", "fw-stations");
      own.kitchen.forEach((job, i) => {
        const station = elem("div", "fw-stove " + (job ? (job.ready ? "fw-ripe" : "fw-cooking") : ""));
        station.append(elem("small", "fw-slot", "料理台 " + (i + 1)));
        if (!job) {
          station.append(elem("div", "fw-plant-icon", "🍳"), elem("strong", "", "等待开炉"));
          Object.entries(recipes).forEach(([key, recipe]) => {
            const row = elem("div", "fw-recipe");
            const enough = Object.entries(recipe.ingredients).every(([crop, n]) => shared.pantry[crop] >= n);
            const ingredients = Object.entries(recipe.ingredients).map(([crop, n]) => crops[crop].icon + " × " + n).join(" + ");
            const label = elem("div", "fw-recipe-note");
            label.append(elem("strong", "", recipe.icon + " " + recipe.label),
                         elem("small", "", ingredients),
                         elem("small", "", seconds(recipe.seconds) + " · 回补 🌱 " + recipe.seeds));
            row.append(label, button(enough ? "开炉" : "缺食材", {type: "cook", slot: i, recipe: key},
                                     exhausted || !enough, "料理台 " + (i + 1) + " 烹饪" + recipe.label));
            station.append(row);
          });
        } else {
          const recipe = recipes[job.recipe];
          station.append(elem("div", "fw-plant-icon", job.ready ? recipe.icon : "🍲"),
                         elem("strong", "", recipe.label));
          if (job.ready) {
            station.append(elem("small", "fw-ripe-note",
                                "已完成 · 回补种子 " + Math.min(recipe.seeds, state.seed_cap - shared.seeds) + " 粒"),
                           button("立即出餐", {type: "serve", slot: i}, exhausted,
                                  "料理台 " + (i + 1) + " 出餐" + recipe.label));
          } else {
            station.append(elem("small", "fw-timer", "烹饪中 · 剩余 " + seconds(job.remaining)));
          }
        }
        stations.append(station);
      });
      restaurant.append(stations);
      home.append(restaurant);
    }
    root.replaceChildren(home);
  };
})();
