/* Visual city Xiangqi: all decisions are ballots; server alone performs moves. */
(() => {
  "use strict";
  const registry = window.AdkillerWorlds = window.AdkillerWorlds || {};
  let activeBoard = null, selectionKey = "", from = null, to = null, previousCity = "";
  const PIECES = {
    K:"帥", A:"仕", E:"相", H:"馬", R:"車", C:"炮", P:"兵",
    k:"將", a:"士", e:"象", h:"馬", r:"車", c:"砲", p:"卒"
  };
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = String(text);
    return node;
  };
  const button = (label, fn, cls) => {
    const b = el("button", cls || "wc-button", label);
    b.type = "button";
    b.addEventListener("click", fn);
    return b;
  };
  const coords = square => String.fromCharCode(97 + square % 9) + (10 - Math.floor(square / 9));
  const moveLabel = (board, src, dst) => {
    const piece = board[src];
    return (PIECES[piece] || "棋子") + " " + coords(src) + " → " + coords(dst);
  };

  function boardLines() {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 900 1000");
    svg.classList.add("wc-board-lines");
    svg.setAttribute("aria-hidden", "true");
    function line(x1, y1, x2, y2) {
      const l = document.createElementNS(svg.namespaceURI, "line");
      for (const [k, v] of Object.entries({x1, y1, x2, y2})) l.setAttribute(k, String(v));
      svg.append(l);
    }
    for (let y = 50; y <= 950; y += 100) line(50, y, 850, y);
    for (let x = 50; x <= 850; x += 100) {
      if (x === 50 || x === 850) line(x, 50, x, 950);
      else { line(x, 50, x, 450); line(x, 550, x, 950); }
    }
    for (const y of [50, 750]) {
      line(350, y, 550, y + 200);
      line(550, y, 350, y + 200);
    }
    for (const [x, label] of [[250, "楚河"], [650, "漢界"]]) {
      const t = document.createElementNS(svg.namespaceURI, "text");
      t.setAttribute("x", String(x)); t.setAttribute("y", "515"); t.textContent = label;
      svg.append(t);
    }
    return svg;
  }

  registry.chess = function render(root, state, send) {
    const names = Object.fromEntries((state.cities || []).map(c => [c.id, c.label]));
    const name = id => names[id] || id || "和棋";
    root.replaceChildren();
    const host = el("section", "chess-world");
    root.append(host);
    const head = el("header", "wc-intro");
    head.append(el("span", "wc-eyebrow", "CITY XIANGQI · 全民共弈"),
      el("h2", "", "萬人投票象棋 · 家乡战"),
      el("p", "", "第 " + state.season + " 赛季 · 第 " + state.round + "/" + state.rounds + " 轮"));
    host.append(head);
    const summary = el("div", "wc-status");
    summary.append(el("strong", "", state.city ? "我的战队：" + name(state.city) : "尚未选择战队"),
      el("span", "", "每人每回合一票 · 免费荣誉 · 赛季锁定城市"));
    host.append(summary);

    // Invoked by button actions only; the parent API handles auth, errors and refresh.
    const commit = payload => {
      // Shared shell owns request locking and re-rendering, including failures.
      Promise.resolve(send(payload)).catch(() => {});
    };

    if (!state.city) {
      const pick = el("section", "wc-card");
      pick.append(el("h3", "", "选择代表城市"), el("p", "wc-muted",
        "不需要定位或真实户籍。任意自选一城，确认后本赛季不能更改。"));
      const grid = el("div", "wc-city-grid");
      let choice = localChoices.get(state.season) || "";
      const confirm = button(choice ? "确认代表 " + name(choice) : "先选择城市", () => {
        if (choice) { localChoices.delete(state.season); commit({op: "choose", city: choice, season: state.season}); }
      }, "wc-button wc-primary");
      confirm.disabled = !choice;
      for (const item of state.cities || []) {
        const c = button(item.label, () => {
          choice = item.id; localChoices.clear(); localChoices.set(state.season, choice);
          render(root, state, send);
        }, "wc-button wc-city" + (choice === item.id ? " selected" : ""));
        c.setAttribute("aria-pressed", String(choice === item.id));
        grid.append(c);
      }
      pick.append(grid, confirm); host.append(pick);
    }

    const boards = Array.isArray(state.boards) ? state.boards : [];
    if (!boards.length) {
      const empty = el("section", "wc-card");
      empty.append(el("h3", "", "等待下一轮开赛"), el("p", "wc-muted",
        "管理员开启城市比赛后，本轮每座城市都有唯一对手。"));
      host.append(empty);
    } else {
      const own = boards.find(b => b.red === state.city || b.black === state.city);
      if (!boards.some(b => b.id === activeBoard) || (state.city && previousCity !== state.city)) {
        activeBoard = (own || boards[0]).id; selectionKey = "";
      }
      previousCity = state.city;
      const current = boards.find(b => b.id === activeBoard);
      const tabs = el("div", "wc-tabs");
      tabs.setAttribute("aria-label", "本轮棋局");
      for (const b of boards) {
        const mine = b.red === state.city || b.black === state.city;
        const t = button((mine ? "★ " : "") + name(b.red) + " · " + name(b.black), () => {
          activeBoard = b.id; selectionKey = ""; from = null; to = null;
          render(root, state, send);
        }, "wc-tab" + (b.id === activeBoard ? " selected" : ""));
        t.setAttribute("aria-pressed", String(b.id === activeBoard));
        tabs.append(t);
      }
      host.append(tabs);
      const key = current.id + ":" + current.ply;
      if (selectionKey !== key || !current.can_vote) {
        selectionKey = key; from = null; to = null;
      }
      const legal = current.legal || [];
      if (from !== null && !legal.some(pair => pair[0] === from)) {
        from = null; to = null;
      }

      const table = el("section", "wc-card wc-table");
      const versus = el("div", "wc-versus");
      const red = el("div", "wc-team wc-red"), black = el("div", "wc-team wc-black");
      red.append(el("small", "", "紅方"), el("strong", "", name(current.red)));
      black.append(el("small", "", "黑方"), el("strong", "", name(current.black)));
      versus.append(red, el("b", "wc-vs", "VS"), black);
      table.append(versus);
      const status = el("div", "wc-turn");
      function showDeadline() {
        const remaining = Math.max(0, Math.ceil(current.deadline - Date.now()/1000));
        status.textContent = current.state === "active"
          ? (name(current.turn_city) + " 投票中 · " + remaining + " 秒 · " + current.total + " 票" +
             (current.check ? " · 被将军" : ""))
          : ((current.winner ? name(current.winner) + " 获胜" : "和棋") + " · " + current.reason);
      }
      showDeadline();
      if (current.state === "active") {
        const timer = setInterval(() => {
          if (!status.isConnected) { clearInterval(timer); return; }
          showDeadline();
        }, 1000);
      }
      table.append(status, el("p", "wc-muted wc-compact",
        "半回合 " + (current.state === "active" ? current.ply + 1 : current.ply) +
        (current.last_move ? " · 上手 " + coords(current.last_move[0]) + " → " +
          coords(current.last_move[1]) + " (" + current.last_votes + "/" + current.last_total + " 票)" : "")));

      // Real 9×10 intersections; legal highlights originate from the server.
      const board = el("div", "wc-board");
      board.setAttribute("role", "group");
      board.setAttribute("aria-label", "象棋棋盘（红方在下）");
      board.append(boardLines());
      const grid = el("div", "wc-intersections");
      for (let i = 0; i < 90; i++) {
        const piece = current.board[i] || ".";
        const ownColor = piece !== "." && piece === piece.toUpperCase() ? "red" : "black";
        const source = legal.some(m => m[0] === i);
        const target = from !== null && legal.some(m => m[0] === from && m[1] === i);
        const cell = button("", () => {
          if (!current.can_vote) return;
          if (from !== null && target) { to = i; }
          else if (source) { from = from === i ? null : i; to = null; }
          render(root, state, send);
        }, "wc-cell");
        cell.dataset.square = String(i);
        cell.disabled = !current.can_vote || (!source && !target);
        cell.setAttribute("aria-label", (piece !== "." ? (ownColor === "red" ? "红" : "黑") + PIECES[piece] : "空位") + " " + coords(i));
        if (source) cell.classList.add("wc-source");
        if (target) cell.classList.add("wc-target");
        if (from === i || to === i) cell.classList.add("wc-selected");
        if (current.last_move && current.last_move.includes(i)) cell.classList.add("wc-last");
        if (current.my_vote && current.my_vote.includes(i)) cell.classList.add("wc-voted");
        if (piece !== ".") cell.append(el("span", "wc-piece " + ownColor, PIECES[piece] || "?"));
        else if (target) cell.append(el("span", "wc-dot", ""));
        grid.append(cell);
      }
      board.append(grid); table.append(board);
      const vote = el("div", "wc-vote");
      if (current.can_vote) {
        vote.append(el("strong", "", current.my_vote ? "我的票：" + moveLabel(current.board, ...current.my_vote) : "还未投票"));
        const message = from !== null && to !== null
          ? "候选：" + moveLabel(current.board, from, to)
          : from !== null ? "选择高亮的合法落点" : "点击本方棋子，再选择落点";
        vote.append(el("p", "wc-muted", message));
        const voteButton = button("确认投票", () => {
          if (from !== null && to !== null && legal.some(p => p[0] === from && p[1] === to)) {
            const payload = {op: "vote", match_id: current.id, ply: current.ply, src: from, dst: to};
            from = null; to = null; commit(payload);
          }
        }, "wc-button wc-primary");
        voteButton.disabled = from === null || to === null;
        vote.append(voteButton);
      } else {
        vote.append(el("p", "wc-muted", current.state === "active"
          ? "观战中 · 仅当前走棋城市的成员可以投票"
          : "本局结束，等待其他城市完成后开启下一轮。"));
      }
      table.append(vote);
      const tally = el("section", "wc-tally");
      tally.append(el("h3", "", "实时票数 · 前 8 候选"));
      if (!current.top.length) tally.append(el("p", "wc-muted", "暂无投票。"));
      for (const [src, dst, count] of current.top) {
        const row = el("div", "wc-tally-row"), top = el("div", "wc-tally-caption");
        top.append(el("span", "", moveLabel(current.board, src, dst)), el("strong", "", count + " 票"));
        const track = el("div", "wc-progress");
        const fill = el("div", "wc-progress-fill");
        fill.style.width = Math.min(100, Math.max(0, 100 * count / Math.max(1, current.total))) + "%";
        track.append(fill); row.append(top, track); tally.append(row);
      }
      table.append(tally);
      host.append(table);
    }

    const rank = el("section", "wc-card");
    rank.append(el("h3", "", "城市赛季荣誉榜"),
      el("p", "wc-muted", "胜 3 · 和 1 · 负 0，仅本游戏荣誉"));
    for (const [i, r] of (state.rankings || []).entries()) {
      const row = el("div", "wc-rank" + (r.city === state.city ? " mine" : ""));
      row.append(el("span", "wc-num", i + 1), el("strong", "", r.label),
        el("small", "", r.wins + " 胜 " + r.draws + " 和 " + r.losses + " 负"),
        el("b", "", r.honor + " 分"));
      rank.append(row);
    }
    host.append(rank,
      el("p", "wc-rules", "同票按起点、落点编号选最小走法；无票走首个合法步，连续两方无票、三次重复局面或120半回合判和。"));
  };
  const localChoices = new Map();
})();
