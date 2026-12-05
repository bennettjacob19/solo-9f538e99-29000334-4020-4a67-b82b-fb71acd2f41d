/* 单 VLAN 环网演练台前端逻辑（原生 JS，无外部依赖） */
"use strict";

const ROLE_CN = {
  ROOT: "根端口",
  DESIGNATED: "指定端口",
  BLOCKING: "阻塞",
  ACCESS: "接入",
};

const state = {
  snap: null,
  selected: { src: "H1", dst: "H3" },
  pickMode: "src",
  expanded: new Set(),   // 展开路径体的帧 id
  openTraces: new Set(), // 展开事件明细的帧 id
  activeFrameId: null,
  busy: false,
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

function escapeHtml(v) {
  return String(v == null ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function hhmmss(ts) {
  try {
    return new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false });
  } catch (_) { return ""; }
}

let toastTimer = null;
function toast(msg, isError = false) {
  const el = $("#toast");
  el.textContent = msg;
  el.classList.toggle("error", !!isError);
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 3800);
}

async function api(path, body) {
  const opts = { method: "POST", headers: { "Content-Type": "application/json" } };
  if (body !== undefined) opts.body = JSON.stringify(body);
  const resp = await fetch(path, opts);
  let data = null;
  try { data = await resp.json(); } catch (_) { /* 非 JSON */ }
  if (!resp.ok || (data && data.error)) {
    throw new Error((data && data.error) || `HTTP ${resp.status}`);
  }
  return data;
}

async function loadState() {
  try {
    const resp = await fetch("/api/state");
    state.snap = await resp.json();
    renderAll();
  } catch (e) {
    toast("无法获取状态：" + e.message, true);
  }
}

/* ---------------- 渲染：主状态 ---------------- */

function renderAll() {
  const s = state.snap;
  if (!s) return;

  $("#rootBadge").textContent = `根桥：${s.root}（固定）`;
  $("#treeBadge").textContent = `当前转发树：{${s.tree_links.join(" + ")}}`;
  renderLagBadge(s);
  $("#lastEvent").textContent = s.last_event || "";

  $("#statSent").textContent = s.stats.frames_sent;
  $("#statDelivered").textContent = s.stats.frames_delivered;
  $("#statUndelivered").textContent = s.stats.frames_undelivered;
  $("#statFlood").textContent = s.stats.link_flood_total;
  $("#statMac").textContent = s.stats.mac_entries_total;
  $("#statStale").textContent = s.stats.stale_entries;
  $("#frameSummary").textContent =
    `共 ${s.frames.length} 条记录（最近 ${s.frames.length} 条）`;

  renderSelects(s);
  renderLinkTable(s);
  renderLinkControls(s);
  renderSvgLinks(s);
  renderLagCard(s);
  renderMacPanels(s);
  renderFrameList(s);
  renderHostSelection();
  applyFrameHighlight();
}

function renderLagBadge(s) {
  const badge = $("#lagBadge");
  if (!badge || !s.lag || !s.lag.aggregates.length) return;
  const agg = s.lag.aggregates[0];
  const online = agg.active_members.length;
  const total = agg.members.length;
  if (online === total) {
    badge.textContent = `L12 聚合：${total}/${total} 成员在线`;
    badge.className = "badge badge-lag lag-ok";
  } else if (online === 1) {
    badge.textContent = `L12 聚合：仅 ${agg.active_members[0]} 在线（单线承载）`;
    badge.className = "badge badge-lag lag-warn";
  } else {
    badge.textContent = "L12 聚合：两成员全断";
    badge.className = "badge badge-lag lag-down";
  }
}

function renderSelects(s) {
  const srcSel = $("#srcSel"), dstSel = $("#dstSel");
  const opts = s.hosts
    .map((h) => `<option value="${h.id}">${h.name}（${h.mac.slice(-5)}）@${h.switch}</option>`)
    .join("");
  if (srcSel.innerHTML === "") srcSel.innerHTML = opts;
  if (dstSel.innerHTML === "") dstSel.innerHTML = opts;
  srcSel.value = state.selected.src;
  dstSel.value = state.selected.dst;
}

function linkStateOf(l) {
  if (!l.up) return { key: "down", label: "已拔线" };
  if (l.in_tree) return { key: "tree", label: "转发树边" };
  return { key: "blocked", label: "阻塞备用" };
}

function renderLinkTable(s) {
  const tbody = $("#linkTable tbody");
  tbody.innerHTML = s.links.map((l) => {
    const st = linkStateOf(l);
    const roleText = `${l.a}·${ROLE_CN[l.roles[l.a]] || l.roles[l.a]} / ${l.b}·${ROLE_CN[l.roles[l.b]] || l.roles[l.b]}`;
    const btnLabel = l.up ? "拔下" : "接回";
    const btnCls = l.up ? "danger" : "primary";
    return `
      <tr>
        <td>
          <span class="link-id-cell">${l.id}</span>
          <span class="role-mini">${escapeHtml(l.name)} · cost ${l.cost}</span>
        </td>
        <td>
          <span class="pill ${st.key}">${st.label}</span>
          <span class="role-mini" title="两端端口角色">${roleText}</span>
        </td>
        <td class="num flood-num">${l.stats.flood}</td>
        <td class="num uni-num">${l.stats.unicast}</td>
        <td class="num">${l.stats.total}</td>
        <td><button class="btn small ${btnCls}" data-link-toggle="${l.id}" type="button">${btnLabel}</button></td>
      </tr>`;
  }).join("");
}

function renderLinkControls(s) {
  $("#linkControls").innerHTML = s.links.map((l) => {
    const st = linkStateOf(l);
    const roles = `${l.a}：${ROLE_CN[l.roles[l.a]] || l.roles[l.a]}　${l.b}：${ROLE_CN[l.roles[l.b]] || l.roles[l.b]}`;
    let memberBlock = "";
    let mainBtnLabel = l.up ? "拔下这条线" : "接回这条线";
    let mainBtnCls = l.up ? "danger" : "primary";
    if (l.is_aggregate && Array.isArray(l.members)) {
      memberBlock = `<div class="lc-members">${l.members.map((m) => `
        <div class="lc-member-row">
          <span class="lc-id">${m.id}</span>
          <span class="pill ${m.up ? "tree" : "down"}">${m.up ? "在线" : "已拔"}</span>
          <span class="lc-member-count">泛洪 ${m.stats.flood} · 单播 ${m.stats.unicast}</span>
          <button class="btn small ${m.up ? "danger" : "primary"}" data-link-toggle="${m.id}" type="button">
            ${m.up ? "拔下成员" : "接回成员"}
          </button>
        </div>`).join("")}</div>`;
      const online = l.members.filter((m) => m.up).length;
      mainBtnLabel = l.up ? `整体拔下聚合口（${online}/2 成员在线）` : "整体接回两条成员";
    }
    return `
      <div class="link-ctrl ${l.is_aggregate ? "link-ctrl-agg" : ""}">
        <div class="lc-top">
          <span><span class="lc-id">${l.id}</span> <span class="lc-name">${escapeHtml(l.name)}</span></span>
          <span class="pill ${st.key}">${st.label}</span>
        </div>
        <div class="lc-roles">${roles}｜成本 ${l.cost}｜汇总 泛洪 <b style="color:var(--warn)">${l.stats.flood}</b> / 单播 ${l.stats.unicast} / 合计 ${l.stats.total}</div>
        ${memberBlock}
        <button class="btn small ${mainBtnCls}" data-link-toggle="${l.id}" type="button">
          ${mainBtnLabel}
        </button>
      </div>`;
  }).join("");
}

/* ---------------- LAG 聚合口卡片 ---------------- */

const LAG_POLICY_HINT = {
  rebalance: "重分模式：成员接回后，内核按当前在线成员对所有已有流重新做哈希分配（旧流可能改走接回的成员）；新流同样按哈希分配。",
  sticky: "留原模式：每条流固定在首次分配的成员上；某成员拔下时流量临时走存活成员（不改主成员记录），原成员接回后旧流回到原成员；接回的成员只参与新流分配。",
};

function renderLagCard(s) {
  const card = $("#lagCard");
  if (!card || !s.lag || !s.lag.aggregates.length) return;
  const agg = s.lag.aggregates[0];
  const policy = s.lag.policy || "rebalance";

  $$("#lagCard [data-lag-policy]").forEach((b) => {
    b.classList.toggle("active", b.dataset.lagPolicy === policy);
  });
  const hint = $("#lagPolicyHint");
  if (hint) hint.textContent = LAG_POLICY_HINT[policy] || "";

  const pill = $("#lagAggPill");
  const online = agg.active_members.length;
  if (pill) {
    if (online === 2) { pill.textContent = "两成员在线"; pill.className = "pill tree"; }
    else if (online === 1) { pill.textContent = `单线承载 ${agg.active_members[0]}`; pill.className = "pill blocked"; }
    else { pill.textContent = "双线全断"; pill.className = "pill down"; }
  }

  const members = s.member_links || [];
  $("#lagMembers").innerHTML = members.map((m) => `
    <div class="lag-member-row ${m.up ? "" : "is-down"}">
      <div class="lm-info">
        <span class="lm-id">${m.id}</span>
        <span class="lm-name">${escapeHtml(m.name.replace(/^L12 聚合成员 [AB]（/, "").replace(/）$/, ""))}</span>
        <span class="pill ${m.up ? "tree" : "down"}">${m.up ? "在线承载" : "已拔线"}</span>
      </div>
      <div class="lm-counts">
        <span class="num flood-num">泛洪 ${m.stats.flood}</span>
        <span class="num uni-num">单播 ${m.stats.unicast}</span>
        <span class="num">合计 ${m.stats.total}</span>
      </div>
      <button class="btn small ${m.up ? "danger" : "primary"}" data-link-toggle="${m.id}" type="button">
        ${m.up ? "拔下" : "接回"}
      </button>
    </div>`).join("");

  // 守恒恒等式：成员帧数之和 == L12 聚合汇总
  const sumFlood = agg.members.reduce((a, mid) => a + (agg.member_stats[mid]?.flood || 0), 0);
  const sumUni = agg.members.reduce((a, mid) => a + (agg.member_stats[mid]?.unicast || 0), 0);
  const sumTotal = agg.members.reduce((a, mid) => a + (agg.member_stats[mid]?.total || 0), 0);
  const ok = sumFlood === agg.stats.flood && sumUni === agg.stats.unicast && sumTotal === agg.stats.total;
  $("#lagInvariant").innerHTML = ok
    ? `<span class="inv-ok">✓ 计数守恒：L12 合计 ${agg.stats.total} = L12a ${agg.member_stats.L12a.total} + L12b ${agg.member_stats.L12b.total}
       （泛洪 ${agg.stats.flood}=${agg.member_stats.L12a.flood}+${agg.member_stats.L12b.flood}，单播 ${agg.stats.unicast}=${agg.member_stats.L12a.unicast}+${agg.member_stats.L12b.unicast}）</span>`
    : `<span class="inv-bad">✗ 计数不一致：L12 ${agg.stats.total} vs 成员和 ${sumTotal}</span>`;

  const body = $("#lagPinBody");
  if (!agg.pins.length) {
    body.innerHTML = `<tr><td colspan="3" class="muted">发帧后这里显示每条流固定到哪条成员线</td></tr>`;
    return;
  }
  body.innerHTML = agg.pins.map((p) => `
    <tr>
      <td>
        <span class="pin-flow">${escapeHtml(p.src_host_name)} ➜ ${escapeHtml(p.dst_host_name)}</span>
        <div class="mac-reason">${escapeHtml(p.src_mac)} → ${escapeHtml(p.dst_mac)}</div>
      </td>
      <td class="num">${p.frames}</td>
      <td><span class="member-chip ${p.member === "L12a" ? "mem-a" : "mem-b"}">${p.member}</span>
        ${p.member_up ? "" : '<span class="mac-reason">主成员当前离线，临时走存活成员</span>'}</td>
    </tr>`).join("");
}

function renderSvgLinks(s) {
  s.links.forEach((l) => {
    const g = document.querySelector(`.link-group[data-link="${l.id}"]`);
    if (!g) return;
    const st = linkStateOf(l);
    g.classList.remove("state-tree", "state-blocked", "state-down");
    g.classList.add(`state-${st.key}`);
    const sub = $(`#badge-${l.id}`);
    if (sub) {
      if (l.is_aggregate && Array.isArray(l.members)) {
        const online = l.members.filter((m) => m.up).length;
        const stateText = online === 2 ? "双线在线" : online === 1 ? `单线承载（${l.members.find((m) => m.up).id}）` : "双线全断";
        sub.textContent = `${stateText} · 泛洪 ${l.stats.flood} / 单播 ${l.stats.unicast}`;
      } else {
        const roleHint = st.key === "tree" ? "树边" : st.key === "blocked" ? "阻塞备用" : "已断开";
        sub.textContent = `${roleHint} · 泛洪 ${l.stats.flood}`;
      }
    }
  });

  // L12 聚合成员线（L12a / L12b）：各自独立状态与计数
  (s.member_links || []).forEach((m) => {
    const g = document.querySelector(`.link-group[data-link="${m.id}"]`);
    if (!g) return;
    g.classList.remove("state-tree", "state-blocked", "state-down", "state-member-up");
    g.classList.add(m.up ? "state-tree" : "state-down");
    if (m.up) g.classList.add("state-member-up");
    const sub = $(`#badge-${m.id}`);
    if (sub) {
      sub.textContent = `${m.up ? "在线承载" : "已拔线"} · 泛洪 ${m.stats.flood}`;
    }
  });

  // 交换机角色小字
  const sw2 = $("#swrole-SW2"), sw3 = $("#swrole-SW3");
  if (sw2) sw2.textContent = roleSummary(s, "SW2");
  if (sw3) sw3.textContent = roleSummary(s, "SW3");
}

function roleSummary(s, swId) {
  const roles = s.links
    .filter((l) => l.up)
    .map((l) => {
      const r = l.roles[swId];
      if (!r || r === "ACCESS") return null;
      return `${l.id}:${ROLE_CN[r] || r}`;
    })
    .filter(Boolean);
  return roles.length ? roles.join("  ") : "无在线互联";
}

function renderMacPanels(s) {
  $("#macPanels").innerHTML = s.switches.map((sw) => {
    const rows = sw.mac_entries.length === 0
      ? `<div class="mac-empty">MAC 表为空 —— 发送帧后按入端口自动学习</div>`
      : `<table class="mac-table">
          <thead><tr><th>源 MAC</th><th>学习端口</th><th>状态</th><th>次数</th></tr></thead>
          <tbody>
            ${sw.mac_entries.map((e) => `
              <tr class="${e.status === "stale" ? "stale-row" : ""}">
                <td title="${escapeHtml(e.mac)}">${escapeHtml(e.mac)}</td>
                <td>
                  ${escapeHtml(e.port)}
                  <div class="mac-reason">${escapeHtml(e.port_label)}</div>
                  ${e.stale_reason ? `<div class="mac-reason">⚠ ${escapeHtml(e.stale_reason)}</div>` : ""}
                </td>
                <td><span class="mac-status ${e.status}">${e.status === "stale" ? "失效" : "有效"}</span></td>
                <td>${e.learn_count}</td>
              </tr>`).join("")}
          </tbody>
        </table>`;
    return `
      <div class="mac-panel">
        <div class="mac-panel-head">
          <span>${sw.name} <span style="color:var(--muted);font-weight:400;font-size:11.5px">${escapeHtml(sw.bridge_id)}</span>${sw.is_root ? '<span class="root-tag">ROOT</span>' : ""}</span>
          <span class="muted">${sw.mac_count} 条${sw.stale_count ? ` · <span style="color:var(--warn)">${sw.stale_count} 失效</span>` : ""}</span>
        </div>
        ${rows}
      </div>`;
  }).join("");
}

/* ---------------- 帧记录 ---------------- */

function eventTag(ev) {
  switch (ev.type) {
    case "switch_ingress": return ["入端口", "switch_ingress"];
    case "learn": return ["MAC 学习", "learn"];
    case "lookup":
      if (ev.lookup_status === "miss") return ["查表·未命中", "lookup-miss"];
      if (ev.lookup_status === "stale-hit") return ["查表·失效旧项", "lookup-stale"];
      return ["查表·命中", "lookup-hit"];
    case "flood": return ["泛洪", "flood"];
    case "lag_select": return ["聚合选成员", "lag-select"];
    case "egress_link": return [ev.kind === "flood" ? "出口·泛洪" : "出口·单播", `egress_link-${ev.kind}`];
    case "host_recv": return [ev.accepted ? "目的收帧" : (ev.duplicate_blocked ? "重复拦截" : "副本丢弃"),
      ev.accepted ? "host_recv-ok" : "host_recv-drop"];
    case "loop_guard": return ["环路守卫", "loop_guard"];
    case "link_skip": return ["链路跳过", "link_skip"];
    case "error": return ["错误", "error"];
    default: return [ev.type, ""];
  }
}

function eventText(ev) {
  const parts = [];
  if (ev.switch_name) parts.push(`<b>${escapeHtml(ev.switch_name)}</b>`);
  if (ev.ingress_label) parts.push(`从 ${escapeHtml(ev.ingress_label)} 进入`);
  if (ev.action) parts.push(escapeHtml(ev.action));
  if (ev.decision) parts.push(`→ ${escapeHtml(ev.decision)}`);
  // egress_link 的 detail 在下方专门渲染，避免重复；其余事件的 detail 通用渲染
  if (ev.detail && ev.type !== "lookup" && ev.type !== "egress_link") {
    parts.push(`<span class="ev-detail">${escapeHtml(ev.detail)}</span>`);
  }
  if (ev.type === "lookup") {
    if (ev.lookup_status === "miss") {
      parts.push(`目的 ${escapeHtml(ev.dst_mac)} 无表项，${escapeHtml(ev.decision || "")}`);
    } else if (ev.lookup_status === "stale-hit") {
      parts.push(`查到旧表项 ${escapeHtml(ev.dst_mac)} → ${escapeHtml(ev.entry_port_label || ev.entry_port)}，但已失效：${escapeHtml(ev.stale_reason || "")}`);
      parts.push(`<br><span class="ev-detail">处置：${escapeHtml(ev.decision || "")}</span>`);
    } else {
      parts.push(`目的 ${escapeHtml(ev.dst_mac)} 命中 → ${escapeHtml(ev.egress_label || ev.egress_port)}，${escapeHtml(ev.decision || "")}`);
    }
  }
  if (ev.type === "flood" && Array.isArray(ev.egress_ports)) {
    parts.push("出口：" + ev.egress_ports.map((p) => escapeHtml(p.label)).join("、"));
  }
  if (ev.type === "host_recv") {
    parts.push(`${escapeHtml(ev.host_name)}（${escapeHtml(ev.mac)}）：${escapeHtml(ev.result || "")}`);
    if (ev.duplicate_blocked) parts.push("⚠ 同一主机重复副本已被守卫拦截");
  }
  if (ev.type === "egress_link") {
    const memberTag = ev.member ? ` <span class="member-chip ${ev.member === "L12a" ? "mem-a" : "mem-b"}">${escapeHtml(ev.member)}</span>` : "";
    parts.push(`<span class="ev-detail">${escapeHtml(ev.detail || "")}</span>${memberTag}`);
  }
  if (ev.type === "lag_select" && ev.member) {
    parts.push(`成员 <span class="member-chip ${ev.member === "L12a" ? "mem-a" : "mem-b"}">${escapeHtml(ev.member)}</span>`);
    if (ev.reason_cn) parts.push(`<span class="ev-detail">（${escapeHtml(ev.reason_cn)}）</span>`);
  }
  if (ev.type === "loop_guard" || ev.type === "error" || ev.type === "link_skip") {
    parts.push(escapeHtml(ev.message || ev.reason || ""));
  }
  return parts.join(" ");
}

function routeChips(f) {
  const route = f.routes && f.routes.length ? f.routes[0] : null;
  if (!route) return `<span class="muted">无送达路径（目的主机可能不可达）</span>`;
  const chips = route.chain.map((node, i) => {
    let cls = "route-chip";
    if (/^H\d+$/.test(node) || node.includes("主机")) cls += " host";
    else if (/^L\d+[a-z]?$/.test(node)) {
      // 该链路/成员在本帧中是泛洪还是单播（chain 中聚合口处追加的是成员 id）
      const t = f.traversed_links.find((t) => t.link === node);
      cls += t && t.kind === "unicast" ? " link-uni" : " link-flood";
      if (t && t.is_aggregate_member) cls += " link-member";
    }
    return `<span class="${cls}">${escapeHtml(node)}</span>`;
  }).join('<span class="route-sep">→</span>');
  return `<div class="route-chain">${chips}</div>`;
}

function receiptsHtml(f) {
  if (!f.receipts.length) return "";
  return `<div class="receipt-grid">${f.receipts.map((r) => {
    const cls = r.duplicate_blocked ? "dup" : r.accepted ? "accepted" : "ignored";
    const icon = r.duplicate_blocked ? "⛔" : r.accepted ? "✓" : "·";
    const state = r.duplicate_blocked ? "重复副本" : r.accepted ? "目的收帧（1 次）" : "收到副本·丢弃";
    return `<div class="receipt ${cls}" title="${escapeHtml(r.route_text || "")}">
      <span class="r-icon">${icon}</span>
      <span>${escapeHtml(r.host_name)}<br><span style="font-size:10.5px;color:var(--muted)">${state}</span></span>
      <span class="r-mac">${escapeHtml(r.mac)}</span>
    </div>`;
  }).join("")}</div>`;
}

function traceHtml(f) {
  const items = f.events.map((ev) => {
    const [label, cls] = eventTag(ev);
    return `<li><span class="ev-tag ${cls}">${escapeHtml(label)}</span>${eventText(ev)}</li>`;
  }).join("");
  return `<details class="trace" ${state.openTraces.has(f.id) ? "open" : ""} data-trace="${f.id}">
    <summary>逐跳决策轨迹（${f.events.length} 个事件）</summary>
    <ol>${items}</ol>
  </details>`;
}

function renderFrameList(s) {
  const list = $("#frameList");
  if (!s.frames.length) {
    list.innerHTML = `<div class="empty">还没有帧记录。选择源/目的主机后点击“发送帧”。</div>`;
    return;
  }
  list.innerHTML = s.frames.map((f) => {
    const expanded = state.expanded.has(f.id) ? "expanded" : "";
    const active = state.activeFrameId === f.id ? "active" : "";
    const floodChips = Object.entries(f.flood_link_copies)
      .map(([lid, n]) => `<span class="route-chip link-flood">${lid} 泛洪 +${n}</span>`).join("");
    const uniChips = Object.entries(f.unicast_link_copies)
      .map(([lid, n]) => `<span class="route-chip link-uni">${lid} 单播 ×${n}</span>`).join("");
    const memberChips = (f.traversed_links || [])
      .filter((t) => t.is_aggregate_member)
      .map((t) => `<span class="route-chip link-member ${t.link === "L12a" ? "mem-a" : "mem-b"}"
        title="聚合口 ${t.logical_link} 的实际承载成员；选路原因：${escapeHtml(t.member_select_reason || "")}">
        聚合成员 ${t.link} · ${t.kind === "flood" ? "泛洪" : "单播"} 1 份</span>`)
      .join("");
    return `
      <article class="frame-card ${expanded} ${active}" data-frame="${f.id}">
        <button class="frame-head" type="button" data-frame-head="${f.id}">
          <span class="frame-seq">#${f.seq}</span>
          <span class="frame-flow">${escapeHtml(f.src_host_name)}<span class="f-arrow">➜</span>${escapeHtml(f.dst_host_name)}</span>
          <span class="frame-time">${hhmmss(f.started_at)}</span>
          ${f.delivered
            ? `<span class="frame-badge ok">已送达 · 目标收 ${f.accept_count} 次</span>`
            : `<span class="frame-badge bad">未送达</span>`}
          <span class="frame-toggle">路径/明细 ▾</span>
        </button>
        <div class="frame-body">
          ${routeChips(f)}
          <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:6px">${floodChips}${uniChips}</div>
          ${memberChips ? `<div class="member-chip-row">${memberChips}</div>` : ""}
          ${receiptsHtml(f)}
          ${traceHtml(f)}
        </div>
      </article>`;
  }).join("");
}

function renderHostSelection() {
  $$(".host-node").forEach((g) => {
    const id = g.dataset.host;
    g.classList.toggle("pick-src", state.selected.src === id);
    g.classList.toggle("pick-dst", state.selected.dst === id);
  });
  // 只处理主机点选模式按钮；LAG 策略按钮（data-lag-policy）由 renderLagCard
  // 与 body 事件委托单独管理，避免互相清掉 active 状态/污染 pickMode。
  $$(".mode-btn[data-pick]").forEach((b) => b.classList.toggle("active", b.dataset.pick === state.pickMode));
}

function applyFrameHighlight() {
  $$(".link-group").forEach((g) => g.classList.remove("frame-flood", "frame-unicast"));
  $$(".host-node").forEach((g) => g.classList.remove("frame-accept"));
  const s = state.snap;
  if (!s || !state.activeFrameId) return;
  const f = s.frames.find((x) => x.id === state.activeFrameId);
  if (!f) return;
  f.traversed_links.forEach((t) => {
    const g = document.querySelector(`.link-group[data-link="${t.link}"]`);
    if (g) g.classList.add(t.kind === "unicast" ? "frame-unicast" : "frame-flood");
  });
  f.receipts.filter((r) => r.accepted).forEach((r) => {
    const g = document.querySelector(`.host-node[data-host="${r.host_id}"]`);
    if (g) g.classList.add("frame-accept");
  });
}

/* ---------------- 交互 ---------------- */

function setBusy(busy) {
  state.busy = busy;
  $("#btnSend").disabled = busy;
  $("#btnSend").textContent = busy ? "发送中…" : "发送帧";
}

async function sendFrame() {
  const src = $("#srcSel").value;
  const dst = $("#dstSel").value;
  if (!src || !dst) { toast("请选择源和目的主机", true); return; }
  if (src === dst) { toast("源主机与目的主机不能相同", true); return; }
  setBusy(true);
  try {
    const data = await api("/api/frames", { src, dst });
    state.snap = data.state;
    state.activeFrameId = data.frame.id;
    state.expanded.add(data.frame.id);
    state.openTraces.add(data.frame.id);
    renderAll();
    const f = data.frame;
    const floodTotal = Object.values(f.flood_link_copies).reduce((a, b) => a + b, 0);
    const memberUsed = (f.traversed_links || [])
      .filter((t) => t.is_aggregate_member)
      .map((t) => `${t.link}(${t.kind === "flood" ? "泛洪" : "单播"})`);
    const memberTxt = memberUsed.length ? `；L12 实际承载成员：${memberUsed.join("、")}` : "";
    toast(f.delivered
      ? `帧 #${f.seq} ${f.src_host}→${f.dst_host} 已送达，目标收 ${f.accept_count} 次；各线泛洪副本 ${floodTotal} 个${memberTxt}`
      : `帧 #${f.seq} 未送达：目标主机当前不可达（可能分区）`, !f.delivered);
    // 滚动到最新帧
    const card = document.querySelector(`.frame-card[data-frame="${f.id}"]`);
    if (card) card.scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (e) {
    toast("发帧失败：" + e.message, true);
    await loadState();
  } finally {
    setBusy(false);
  }
}

async function toggleLink(lid, up) {
  try {
    const body = up === undefined ? undefined : { up };
    const data = await api(`/api/links/${encodeURIComponent(lid)}/toggle`, body);
    state.snap = data.state;
    renderAll();
    toast(data.action.event);
  } catch (e) {
    toast("拔插失败：" + e.message, true);
    await loadState();
  }
}

async function setLagPolicy(policy) {
  try {
    const data = await api("/api/lag/policy", { policy });
    state.snap = data.state;
    renderAll();
    const n = data.action.rebalanced_count || 0;
    toast(policy === "rebalance"
      ? `已切换为「重分已有流」${n ? `，立即重分 ${n} 条流` : "（当前无已记录流，后续帧按哈希分配）"}`
      : "已切换为「旧流留原成员」：接回的成员只参与新流分配");
  } catch (e) {
    toast("策略切换失败：" + e.message, true);
  }
}

async function rebalanceLag() {
  try {
    const data = await api("/api/lag/rebalance", {});
    state.snap = data.state;
    renderAll();
    const n = data.action.rebalanced_count || 0;
    toast(n ? `已按当前在线成员重分：${n} 条已有流改走其他成员` : "当前所有流的成员分配已均衡，无需迁移");
  } catch (e) {
    toast("重分失败：" + e.message, true);
  }
}

async function macClear() {
  if (!window.confirm("确定清空三台交换机的全部 MAC 表项？（可用于重新观察学习过程）")) return;
  try {
    const data = await api("/api/mac/clear", {});
    state.snap = data.state;
    renderAll();
    toast(data.action.event);
  } catch (e) { toast("清空失败：" + e.message, true); }
}

async function macPrune() {
  try {
    const data = await api("/api/mac/prune", {});
    state.snap = data.state;
    renderAll();
    const n = data.action.removed_count;
    toast(n ? `已删除 ${n} 条失效 MAC 表项` : "没有失效表项（所有表项均与当前转发树一致）");
  } catch (e) { toast("剪枝失败：" + e.message, true); }
}

async function resetDrill() {
  if (!window.confirm("重置演练？所有链路恢复在线、MAC 表与帧计数清空。")) return;
  try {
    const data = await api("/api/reset", {});
    state.snap = data.state;
    state.expanded.clear();
    state.openTraces.clear();
    state.activeFrameId = null;
    renderAll();
    toast("演练已重置为初始状态");
  } catch (e) { toast("重置失败：" + e.message, true); }
}

function bindEvents() {
  $("#btnSend").addEventListener("click", sendFrame);
  $("#srcSel").addEventListener("change", (e) => { state.selected.src = e.target.value; renderHostSelection(); });
  $("#dstSel").addEventListener("change", (e) => { state.selected.dst = e.target.value; renderHostSelection(); });
  $("#btnRefresh").addEventListener("click", () => loadState().then(() => toast("状态已刷新")));
  $("#btnReset").addEventListener("click", resetDrill);
  $("#btnClearMac").addEventListener("click", macClear);
  $("#btnPrune").addEventListener("click", macPrune);

  $$(".mode-btn[data-pick]").forEach((b) => b.addEventListener("click", () => {
    state.pickMode = b.dataset.pick;
    renderHostSelection();
  }));

  // 拓扑主机点选
  $$(".host-node").forEach((g) => {
    const pick = () => {
      const id = g.dataset.host;
      if (state.pickMode === "src") {
        state.selected.src = id;
        state.pickMode = "dst";
      } else {
        state.selected.dst = id;
        state.pickMode = "src";
      }
      $("#srcSel").value = state.selected.src;
      $("#dstSel").value = state.selected.dst;
      renderHostSelection();
      toast(`已选 ${state.selected.src} → ${state.selected.dst}，点击“发送帧”`);
    };
    g.addEventListener("click", pick);
  });

  // 拓扑互联线点击/键盘
  $$(".link-group").forEach((g) => {
    const act = () => toggleLink(g.dataset.link);
    g.addEventListener("click", act);
    g.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); act(); }
    });
  });

  // 动态按钮（链路表格/控制行/LAG 卡片）事件委托
  document.body.addEventListener("click", (e) => {
    const policyBtn = e.target.closest("[data-lag-policy]");
    if (policyBtn) {
      setLagPolicy(policyBtn.dataset.lagPolicy);
      return;
    }
    const rebalanceBtn = e.target.closest("#btnLagRebalance");
    if (rebalanceBtn) {
      rebalanceLag();
      return;
    }
    const btn = e.target.closest("[data-link-toggle]");
    if (btn) {
      const lid = btn.dataset.linkToggle;
      const s = state.snap;
      const l = s && (s.links.find((x) => x.id === lid)
        || (s.member_links || []).find((x) => x.id === lid));
      toggleLink(lid, l ? !l.up : undefined);
      return;
    }
    const head = e.target.closest("[data-frame-head]");
    if (head) {
      const id = head.dataset.frameHead;
      if (state.expanded.has(id)) state.expanded.delete(id); else state.expanded.add(id);
      state.activeFrameId = id;
      renderFrameList(state.snap);
      applyFrameHighlight();
      return;
    }
    const traceSummary = e.target.closest("summary");
    if (traceSummary) {
      const details = traceSummary.closest("details.trace");
      const fid = details && details.dataset.trace;
      if (fid) {
        // open 属性在点击后切换，稍后同步集合
        setTimeout(() => {
          if (details.open) state.openTraces.add(fid); else state.openTraces.delete(fid);
        }, 0);
      }
    }
  });

  // 轮询同步（多标签/脚本驱动后页面自动更新）
  setInterval(loadState, 5000);
}

document.addEventListener("DOMContentLoaded", () => {
  bindEvents();
  loadState();
});
