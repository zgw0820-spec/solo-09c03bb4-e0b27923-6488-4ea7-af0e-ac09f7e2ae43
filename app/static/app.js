/* QinQ drill console — vanilla JS, no build step. */
"use strict";

const API = "";
const state = {
  snapshot: null,
  fetchedAt: 0,
  selectedPort: "P1",
  lastDecision: null,
  countdownTimer: null,
  ccm: null,          // last /api/ccm drill payload (or {running:false})
  ccmEvents: [],
  ccmBusy: false,
};

const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
};

/* ------------------------------------------------------------------ net */
async function api(path, options = {}) {
  const res = await fetch(API + path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let body = null;
  try {
    body = await res.json();
  } catch (_) {
    body = null;
  }
  if (!res.ok) {
    const detail = body && body.detail;
    const msg =
      (detail && detail.message) ||
      (typeof detail === "string" ? detail : null) ||
      `HTTP ${res.status}`;
    const err = new Error(msg);
    err.code = detail && detail.code;
    err.status = res.status;
    throw err;
  }
  return body;
}

function toast(message, kind = "") {
  const box = $("toast");
  box.textContent = message;
  box.className = `toast show ${kind}`;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => {
    box.className = "toast";
  }, 3200);
}

function setConn(ok, text) {
  const node = $("conn");
  node.className = `conn ${ok ? "ok" : "bad"}`;
  node.textContent = text;
}

/* -------------------------------------------------------------- rendering */
function fmtPair(pair) {
  return pair ? `(${pair.svid},${pair.cvid})` : "—";
}

function renderPorts(snapshot) {
  // Retention countdowns are approx: subtract local elapsed time since fetch.
  const drift = state.fetchedAt ? (Date.now() - state.fetchedAt) / 1000 : 0;
  const host = $("ports");
  host.innerHTML = "";
  for (const port of snapshot.ports) {
    const card = el("div", "port-card");
    card.dataset.port = port.name;
    if (port.name === state.selectedPort) card.classList.add("selected");
    if (!port.bound) card.classList.add("unbound");

    card.appendChild(el("div", "port-name", port.name));

    const pair = el("div", "pair");
    if (port.bound) {
      pair.appendChild(el("span", "tag-chip outer", `S-VID ${port.service_vid}`));
      pair.appendChild(el("span", "tag-chip inner", `C-VID ${port.customer_vid}`));
    } else {
      pair.appendChild(el("span", "tag-chip none", "未绑定"));
    }
    for (const ret of port.retained) {
      const left = Math.max(0, ret.expires_in - drift);
      const chip = el(
        "span",
        "tag-chip retain",
        `保留 (${ret.svid},${ret.cvid}) ${Math.ceil(left)}s`
      );
      chip.title = `点击提前取回 (${ret.svid},${ret.cvid})；取回后原保留期限作废，照常收发`;
      chip.addEventListener("click", async (e) => {
        e.stopPropagation();
        try {
          const res = await api("/api/reclaim", {
            method: "POST",
            body: JSON.stringify({ port: port.name, svid: ret.svid, cvid: ret.cvid }),
          });
          renderSnapshot(res.state);
          toast(`${port.name} 已提前取回 (${ret.svid},${ret.cvid})，原保留期限作废`, "ok");
          refresh();
        } catch (err) {
          toast(`取回失败：${err.message}`, "err");
        }
      });
      pair.appendChild(chip);
    }
    card.appendChild(pair);

    const meta = el("div", "port-meta");
    if (port.bound) {
      meta.appendChild(el("div", "", "active"));
    } else {
      meta.appendChild(el("div", "", "无绑定"));
    }
    if (port.retained.length) {
      const cd = el("div", "countdown");
      cd.textContent = `${port.retained.length} 个旧组合保留中`;
      meta.appendChild(cd);
    }
    card.appendChild(meta);

    card.addEventListener("click", () => selectPort(port.name, true));
    host.appendChild(card);
  }
}

function renderEvents(events) {
  const host = $("events");
  host.innerHTML = "";
  for (const ev of [...events].reverse()) {
    const li = el("li");
    li.appendChild(el("span", "event-time", new Date().toLocaleTimeString()));
    const kind = el("span", `event-kind kind-${ev.kind}`, ev.kind);
    li.appendChild(kind);
    li.appendChild(el("span", "event-detail", describeEvent(ev)));
    host.appendChild(li);
  }
}

function describeEvent(ev) {
  const p = ev.pair ? fmtPair({ svid: ev.pair[0], cvid: ev.pair[1] }) : "";
  switch (ev.kind) {
    case "bind":
      return `端口 ${ev.port} 绑定 ${p}`;
    case "rebind":
      return `${ev.port}: (${ev.old.join(",")}) → (${ev.new.join(",")})，旧组合保留 ${
        ev.retained_for ?? 0
      }s`;
    case "reclaim":
      return `${ev.port} 取回 ${p}（${ev.reason === "rebind" ? "按改绑" : "手动"}）`;
    case "drop":
      return `入口 ${ev.ingress} 丢弃：${ev.reason}`;
    case "forward":
      return `${ev.direction === "uplink" ? "上行" : "下行"} ${ev.port} ${p}`;
    case "conflict":
      return `${ev.port} 申请 (${ev.svid},${ev.cvid}) 冲突：${ev.holder} 持有（${ev.holder_state}）`;
    case "retention_expired":
      return `${ev.port} 保留期满释放 (${ev.svid},${ev.cvid})`;
    case "retention_released":
      return `${ev.port} 提前释放保留 (${ev.svid},${ev.cvid})`;
    case "unbind":
      return `端口 ${ev.port} 解绑${ev.release_retention ? "（并清空保留）" : ""}`;
    default:
      return JSON.stringify(ev);
  }
}

function selectPort(name, fillForm = false) {
  state.selectedPort = name;
  if (state.snapshot) renderPorts(state.snapshot);
  const select = $("bind-port");
  if (select.value !== name) select.value = name;
  if (fillForm && state.snapshot) {
    const port = state.snapshot.ports.find((p) => p.name === name);
    if (port && port.bound) {
      $("bind-svid").value = port.service_vid;
      $("bind-cvid").value = port.customer_vid;
    }
    $("bind-retention").value = "";
  }
}

function renderSnapshot(snapshot) {
  state.snapshot = snapshot;
  state.fetchedAt = Date.now();
  $("default-retention").value = snapshot.default_retention;
  renderPorts(snapshot);
  const select = $("bind-port");
  const ingress = $("frame-ingress");
  const ports = snapshot.ports.map((p) => p.name);
  if (select.options.length !== ports.length) {
    select.innerHTML = "";
    ingress.innerHTML = '<option value="uplink">uplink（上联）</option>';
    for (const name of ports) {
      select.appendChild(new Option(name, name));
      ingress.appendChild(new Option(name, name));
    }
  }
  select.value = state.selectedPort;
  if (!ingress.value) ingress.value = "uplink";
}

const SEG = {
  mac: (bytes) => `<span class="seg-mac">${bytes}</span>`,
  outer: (bytes) => `<span class="seg-outer">${bytes}</span>`,
  inner: (bytes) => `<span class="seg-inner">${bytes}</span>`,
};

function colorizeFrame(hex) {
  // Group bytes and highlight the two VLAN headers when present.
  const bytes = hex.match(/.{1,2}/g) || [];
  const hexByte = (i) => bytes[i] || "";
  const groups = [];
  const macs = bytes.slice(0, 12).map((_, i) => hexByte(i)).join(" ");
  groups.push(SEG.mac(macs));
  let i = 12;
  if (hexByte(12) === "88" && hexByte(13) === "a8") {
    groups.push(SEG.outer(bytes.slice(12, 16).join(" ")));
    i = 16;
  }
  if (hexByte(i) === "81" && hexByte(i + 1) === "00") {
    groups.push(SEG.inner(bytes.slice(i, i + 4).join(" ")));
    i += 4;
  }
  if (i < bytes.length) groups.push(SEG.mac(bytes.slice(i).join(" ")));
  return groups.join(" ");
}

function renderResult(decision) {
  const host = $("result");
  host.innerHTML = "";
  state.lastDecision = decision;
  const badge = $("result-badge");
  if (!decision) {
    badge.className = "badge badge-idle";
    badge.textContent = "等待注入";
    host.appendChild(el("p", "muted", "从接入口或上联送入一帧，查看出口、输出帧或丢弃原因。"));
    return;
  }
  const ok = decision.action === "forward";
  badge.className = `badge ${ok ? "badge-ok" : "badge-drop"}`;
  badge.textContent = ok ? `转发 · ${decision.direction === "uplink" ? "上行" : "下行"}` : `丢弃 · ${decision.drop_reason}`;

  const headline = el("div", "result-headline");
  const route = el("div", "route-arrow");
  route.appendChild(el("span", "route-node", decision.ingress_port));
  route.appendChild(el("span", "", "→"));
  route.appendChild(
    el(
      "span",
      `route-node ${ok ? "egress-ok" : "egress-drop"}`,
      ok ? decision.egress_port : "drop"
    )
  );  headline.appendChild(route);
  host.appendChild(headline);

  const kv = el("dl", "kv");
  const row = (k, v, cls) => {
    kv.appendChild(el("dt", "", k));
    const dd = el("dd", cls || "", v);
    kv.appendChild(dd);
  };
  row("方向", decision.direction === "uplink" ? "接入口 → 上联（push 外层）" : "上联 → 接入口（pop 外层）");
  row("入口绑定", fmtPair(decision.ingress_binding));
  if (ok) row("出口", `${decision.egress_port}`);
  if (!ok) row("丢弃原因", decision.drop_reason, "drop-reason");
  row("说明", decision.detail);
  if (ok && decision.output_tags) {
    const ot = decision.output_tags;
    if (ot.outer) row("外层 802.1ad", `VID ${ot.outer.vid} · PCP ${ot.outer.pcp} · TPID ${ot.outer.tpid}`);
    if (ot.inner) row("内层 802.1Q", `VID ${ot.inner.vid} · PCP ${ot.inner.pcp} · TPID ${ot.inner.tpid}`);
  }
  host.appendChild(kv);

  if (ok && decision.output_frame) {
    const label = el("div", "hint", "输出帧（十六进制）");
    host.appendChild(label);
    const out = el("div", "frame-out");
    out.innerHTML = colorizeFrame(decision.output_frame);
    host.appendChild(out);
  }
}

async function refresh(silent = true) {
  try {
    const [snap, ev] = await Promise.all([api("/api/state"), api("/api/events?limit=40")]);
    state.fetchedAt = Date.now();
    renderSnapshot(snap);
    renderEvents(ev.events);
    setConn(true, "已连接");
  } catch (err) {
    setConn(false, "连接失败");
    if (!silent) toast(err.message, "err");
  }
  await refreshCcm(silent);
}

/* ------------------------------------------------------------------- CCM */
const END_LABEL = { access: "本端", uplink: "上联端" };
const CCM_ALARM_LABEL = { local_loss: "本端断流", remote_rdi: "远端通报" };

function fmtDrillMs(ms) {
  if (ms === null || ms === undefined) return "—";
  const s = ms / 1000;
  return `${s.toFixed(3)} s`;
}

function fmtClock(ms) {
  const total = Math.floor(ms / 1000);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const frac = String(ms % 1000).padStart(3, "0");
  const clock = `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}.${frac}`;
  return `演练时钟 ${clock}（${(ms / 1000).toFixed(3)} s）`;
}

async function refreshCcm(silent = true) {
  try {
    const drill = await api("/api/ccm");
    state.ccm = drill;
    renderCcm(drill);
    if (drill.running) {
      const ev = await api("/api/ccm/events?limit=60");
      state.ccmEvents = ev.events || [];
      renderCcmEvents(state.ccmEvents);
    } else {
      state.ccmEvents = [];
      renderCcmEvents([]);
    }
  } catch (err) {
    if (!silent) toast(err.message, "err");
  }
}

function renderCcm(drill) {
  const running = !!(drill && drill.running);
  const snapshotHint = $("ccm-snapshot");
  $("ccm-stop").disabled = !running;
  document.querySelectorAll(".ccm-link-toggle, .ccm-step, #ccm-jump").forEach((b) => {
    b.disabled = !running;
  });
  $("ccm-clock").textContent = running ? fmtClock(drill.now_ms) : "未开测";

  const portSelect = $("ccm-port");
  if (state.snapshot) {
    const bound = state.snapshot.ports.filter((p) => p.bound);
    const want = bound.map((p) => p.name).join(",");
    if (portSelect.dataset.bound !== want) {
      const previous = portSelect.value || state.selectedPort;
      portSelect.innerHTML = "";
      for (const p of bound) portSelect.appendChild(new Option(p.name, p.name));
      portSelect.dataset.bound = want;
      if (bound.some((p) => p.name === previous)) portSelect.value = previous;
      else if (bound.length) portSelect.value = bound[0].name;
    }
    const sel = state.snapshot.ports.find((p) => p.name === portSelect.value);
    $("ccm-current").textContent = sel && sel.bound ? fmtPair(sel.active) : "该口未绑定";
    if (!running && sel && sel.bound) {
      // Keep the uplink-end tag proposal in step with the chosen port.
      if (portSelect.dataset.filled !== `${sel.name}:${sel.service_vid}:${sel.customer_vid}`) {
        $("ccm-svid").value = sel.service_vid;
        $("ccm-cvid").value = sel.customer_vid;
        portSelect.dataset.filled = `${sel.name}:${sel.service_vid}:${sel.customer_vid}`;
      }
    }
  }

  if (!running) {
    snapshotHint.textContent = "";
    $("ccm-retained").innerHTML = '<li class="empty">开测时记录当前绑定与其他组合的剩余保留时间。</li>';
    for (const end of ["access", "uplink"]) renderCcmEnd(end, null);
    $("ccm-alarms").innerHTML =
      '<li class="muted">开测后列出本端断流 / 远端通报的置位与清除时刻。</li>';
    $("ccm-end-port").textContent = "—";
    $("ccm-end-pair").textContent = "—";
    for (const dir of ["uplink", "downlink"]) {
      const st = $(`ccm-link-${dir}`);
      st.textContent = "—";
      st.className = "ccm-link-state";
      const btn = document.querySelector(`.ccm-link-toggle[data-direction="${dir}"]`);
      btn.textContent = "断开";
    }
    return;
  }

  snapshotHint.textContent = `已开测于 ${fmtDrillMs(0)} · 快照 ${fmtPair(drill.access_pair)} → ${fmtPair(drill.uplink_pair)}`;
  $("ccm-end-port").textContent = drill.port;
  $("ccm-end-pair").textContent = fmtPair(drill.uplink_pair);
  renderCcmEnd("access", drill.ends.access);
  renderCcmEnd("uplink", drill.ends.uplink);

  for (const dir of ["uplink", "downlink"]) {
    const up = drill.links[dir];
    const st = $(`ccm-link-${dir}`);
    st.textContent = up ? "通" : "断";
    st.className = `ccm-link-state ${up ? "up" : "down"}`;
    const btn = document.querySelector(`.ccm-link-toggle[data-direction="${dir}"]`);
    btn.textContent = up ? "断开" : "恢复";
  }

  const host = $("ccm-retained");
  host.innerHTML = "";
  if (!drill.retained.length) {
    host.appendChild(el("li", "empty", "没有仍保留的旧组合。"));
  }
  for (const ret of drill.retained) {
    host.appendChild(
      el("li", "", `保留 (${ret.svid},${ret.cvid}) · 剩余 ${fmtDrillMs(ret.remaining_ms)}（${fmtDrillMs(ret.expires_at_ms)} 到期）`)
    );
  }
  for (const exp of drill.expired) {
    host.appendChild(
      el("li", "expired", `已到期 (${exp.svid},${exp.cvid}) · ${fmtDrillMs(exp.at_ms)}`)
    );
  }

  const list = $("ccm-alarms");
  list.innerHTML = "";
  if (!drill.alarms.length) {
    list.appendChild(el("li", "muted", "尚无告警变化。"));
  }
  for (const a of drill.alarms) {
    const li = el("li");
    li.appendChild(el("span", "ccm-alarm-time", fmtDrillMs(a.at_ms)));
    li.appendChild(el("span", "ccm-alarm-end", END_LABEL[a.end] || a.end));
    li.appendChild(el("span", "ccm-alarm-name", CCM_ALARM_LABEL[a.alarm] || a.alarm));
    li.appendChild(
      el(
        "span",
        `ccm-alarm-change ${a.value ? "raise" : "clear"}`,
        a.value ? "置位" : "清除"
      )
    );
    list.appendChild(li);
  }
}

function renderCcmEnd(which, end) {
  const card = $(`ccm-end-${which}`);
  for (const alarm of ["local_loss", "remote_rdi"]) {
    const node = card.querySelector(`.ccm-alarm[data-alarm="${alarm}"]`);
    const value = node.querySelector(".alarm-value");
    const since = node.querySelector(".alarm-since");
    if (!end) {
      node.classList.remove("active");
      value.textContent = "—";
      since.textContent = "";
      continue;
    }
    const on = alarm === "local_loss" ? end.local_loss : end.remote_rdi;
    node.classList.toggle("active", !!on);
    value.textContent = on ? "有告警" : "正常";
    if (alarm === "local_loss") {
      since.textContent = on && end.local_loss_since_ms !== null
        ? `自 ${fmtDrillMs(end.local_loss_since_ms)}`
        : "";
    } else {
      since.textContent = on && end.remote_since_ms !== null
        ? `自 ${fmtDrillMs(end.remote_since_ms)}`
        : "";
    }
  }
  card.querySelector(".ccm-tx").textContent = end ? end.tx_count : "0";
  card.querySelector(".ccm-rx").textContent = end ? end.rx_count : "0";
  card.querySelector(".ccm-last-rx").textContent = end
    ? (end.ever_received ? fmtDrillMs(end.last_rx_ms) : "从未")
    : "—";
  card.querySelector(".ccm-next-rdi").textContent = end ? String(end.next_rdi) : "—";
}

function describeCcmEvent(ev) {
  switch (ev.kind) {
    case "drill_started":
      return `开测 ${ev.port}: 绑定 (${ev.access_pair.join(",")})，上联端 (${ev.uplink_pair.join(",")})`;
    case "advance":
      return `推进 ${ev.ms} ms → ${fmtDrillMs(ev.target_ms)}`;
    case "link_change":
      return `${ev.direction} ${ev.up ? "恢复" : "断开"}`;
    case "ccm_tx":
      return `${END_LABEL[ev.end]} 发 CCM（${ev.direction}），RDI=${ev.rdi}`;
    case "ccm_rx":
      return `${END_LABEL[ev.end]} 收到 ${END_LABEL[ev.from_end]} 的 CCM，RDI=${ev.rdi}`;
    case "ccm_drop":
      return `${END_LABEL[ev.end]} 的 CCM 下行被丢弃：${ev.reason}`;
    case "ccm_link_down":
      return `${ev.direction} 已断，${END_LABEL[ev.end]} 的 CCM 未发出`;
    case "ccm_not_received":
      return `${END_LABEL[ev.end]} 未收到对端 CCM：${ev.reason}`;
    case "loc_assert":
      return `${END_LABEL[ev.end]} 本端断流置位`;
    case "loc_clear":
      return `${END_LABEL[ev.end]} 本端断流清除`;
    case "rdi_change":
      return `${END_LABEL[ev.end]} 远端通报${ev.value ? "置位" : "清除"}`;
    case "retention_expired":
      return `旧组合 (${ev.svid},${ev.cvid}) 到期`;
    default:
      return JSON.stringify(ev);
  }
}

function renderCcmEvents(events) {
  const host = $("ccm-events");
  host.innerHTML = "";
  if (!events.length) {
    host.appendChild(el("li", "muted", "开测后这里记录演练的收发、通断与告警。"));
    return;
  }
  const visible = state.ccm && state.ccm.running
    ? events
    : events.filter((e) => ["drill_started", "loc_assert", "loc_clear", "rdi_change", "link_change", "ccm_drop", "retention_expired"].includes(e.kind));
  for (const ev of [...visible].reverse()) {
    const li = el("li");
    li.appendChild(el("span", "event-time", fmtDrillMs(ev.at_ms)));
    li.appendChild(el("span", `event-kind kind-${ev.kind}`, ev.kind));
    li.appendChild(el("span", "event-detail", describeCcmEvent(ev)));
    host.appendChild(li);
  }
}

async function ccmCall(path, body) {
  if (state.ccmBusy) return null;
  state.ccmBusy = true;
  try {
    const res = await api(path, { method: "POST", body: JSON.stringify(body || {}) });
    if (res.drill) {
      state.ccm = res.drill;
      renderCcm(res.drill);
    } else if (res.running === false) {
      state.ccm = { running: false };
      renderCcm(state.ccm);
    }
    return res;
  } finally {
    state.ccmBusy = false;
  }
}

/* ------------------------------------------------------------- frame util */
function macBytes(mac) {
  return mac.replace(/[:.-]/g, "");
}

function tagHex(tpid, vid, pcp = 0) {
  const word = ((pcp & 7) << 13) | (vid & 0xfff);
  return tpid + word.toString(16).padStart(4, "0");
}

const DEFAULT_SA = "001122334455";
const DEFAULT_DA = "ffffffffffff";

function buildAccessFrame(cvid) {
  return (
    macBytes(DEFAULT_DA) +
    macBytes(DEFAULT_SA) +
    tagHex("8100", cvid) +
    "0800" +
    "4500001c0001000040110000c0a80101c0a80102" +
    "04d2005000080000"
  );
}

function buildDownlinkFrame(svid, cvid) {
  return (
    macBytes(DEFAULT_DA) +
    macBytes(DEFAULT_SA) +
    tagHex("88a8", svid) +
    tagHex("8100", cvid) +
    "0800" +
    "4500001c0001000040110000c0a80101c0a80102" +
    "04d2005000080000"
  );
}

function updateFrameLen() {
  const raw = $("frame-hex").value.replace(/[^0-9a-fA-F]/g, "");
  $("frame-len").textContent = raw ? `${raw.length / 2} 字节` : "";
}

/* ------------------------------------------------------------------ wire */
function wireEvents() {
  $("bind-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const body = {
      port: $("bind-port").value,
      svid: Number($("bind-svid").value),
      cvid: Number($("bind-cvid").value),
      keep_old: $("bind-keep-old").checked,
    };
    const retentionRaw = $("bind-retention").value.trim();
    if (retentionRaw !== "") body.retention_seconds = Number(retentionRaw);
    try {
      const res = await api("/api/bind", { method: "POST", body: JSON.stringify(body) });
      renderSnapshot(res.state);
      toast(`已绑定 ${body.port} → (${body.svid},${body.cvid})`, "ok");
      refresh();
    } catch (err) {
      toast(`改绑被拒绝：${err.message}`, "err");
      refresh();
    }
  });

  $("unbind-btn").addEventListener("click", async () => {
    const port = $("bind-port").value;
    try {
      const res = await api("/api/unbind", {
        method: "POST",
        body: JSON.stringify({ port, release_retention: false }),
      });
      renderSnapshot(res.state);
      toast(`已解绑 ${port}`, "ok");
      refresh();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("reclaim-btn").addEventListener("click", async () => {
    const port = $("bind-port").value;
    const snap = state.snapshot;
    const info = snap && snap.ports.find((p) => p.name === port);
    const ret = info && info.retained[0];
    if (!ret) {
      toast(`端口 ${port} 当前没有可提前取回的旧组合`, "err");
      return;
    }
    try {
      const res = await api("/api/reclaim", {
        method: "POST",
        body: JSON.stringify({ port, svid: ret.svid, cvid: ret.cvid }),
      });
      renderSnapshot(res.state);
      toast(`${port} 已提前取回 (${ret.svid},${ret.cvid})，原保留期限作废`, "ok");
      refresh();
    } catch (err) {
      toast(`取回失败：${err.message}`, "err");
    }
  });

  $("frame-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const body = { ingress: $("frame-ingress").value, frame: $("frame-hex").value };
    try {
      const res = await api("/api/forward", { method: "POST", body: JSON.stringify(body) });
      renderResult(res.decision);
      refresh();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  document.querySelectorAll("[data-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const kind = btn.dataset.preset;
      const ingress = $("frame-ingress").value;
      const snap = state.snapshot;
      const port = snap && snap.ports.find((p) => p.name === ingress);
      if (kind === "uplink-from-port") {
        // Build the access-side frame a bound port would emit uplink.
        if (!port || !port.bound) {
          toast(`端口 ${ingress} 尚未绑定，无法生成上行帧`, "err");
          return;
        }
        $("frame-hex").value = buildAccessFrame(port.customer_vid);
      } else if (kind === "downlink-double") {
        $("frame-hex").value = buildDownlinkFrame(Number($("dl-svid").value), Number($("dl-cvid").value));
      } else if (kind === "downlink-untagged") {
        $("frame-hex").value =
          macBytes(DEFAULT_DA) + macBytes(DEFAULT_SA) + "0800" + "4500001c0001000040110000c0a80101c0a80102";
      }
      updateFrameLen();
    });
  });

  $("frame-hex").addEventListener("input", updateFrameLen);

  $("apply-retention").addEventListener("click", async () => {
    try {
      const seconds = Number($("default-retention").value);
      const res = await api("/api/retention", {
        method: "POST",
        body: JSON.stringify({ seconds }),
      });
      renderSnapshot(res.state);
      toast(`默认保留期已设为 ${seconds}s`, "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("reset").addEventListener("click", async () => {
    try {
      const res = await api("/api/reset", { method: "POST", body: "{}" });
      renderSnapshot(res.state);
      renderResult(null);
      toast("演练已重置", "ok");
      refresh();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("frame-ingress").addEventListener("change", () => {
    updateFrameLen();
  });

  // ------------------------------------------------------------- CCM drill
  $("ccm-port").addEventListener("change", () => {
    const port = $("ccm-port").value;
    const snap = state.snapshot;
    const info = snap && snap.ports.find((p) => p.name === port);
    if (info && info.bound && !(state.ccm && state.ccm.running)) {
      $("ccm-svid").value = info.service_vid;
      $("ccm-cvid").value = info.customer_vid;
      $("ccm-port").dataset.filled = `${info.name}:${info.service_vid}:${info.customer_vid}`;
    }
  });

  $("ccm-start").addEventListener("click", async () => {
    const port = $("ccm-port").value;
    if (!port) {
      toast("没有已绑定的接入口，请先绑定", "err");
      return;
    }
    try {
      const res = await ccmCall("/api/ccm/start", {
        port,
        svid: Number($("ccm-svid").value),
        cvid: Number($("ccm-cvid").value),
      });
      toast(`已开测 ${port}，快照当前绑定与旧组合剩余保留时间`, "ok");
      await refreshCcm();
      if (res) renderCcm(state.ccm);
    } catch (err) {
      toast(`开测失败：${err.message}`, "err");
    }
  });

  $("ccm-stop").addEventListener("click", async () => {
    try {
      await api("/api/ccm/stop", { method: "POST", body: "{}" });
      state.ccm = { running: false };
      renderCcm(state.ccm);
      toast("CCM 演练已停止", "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  document.querySelectorAll(".ccm-link-toggle").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const dir = btn.dataset.direction;
      const drill = state.ccm;
      if (!drill || !drill.running) return;
      const up = !drill.links[dir];
      try {
        await ccmCall("/api/ccm/link", { direction: dir, up });
        await refreshCcm();
        const label = dir === "uplink" ? "上联端收" : "本端收";
        toast(`${label}方向已${up ? "恢复" : "断开"}（演练 ${fmtDrillMs(state.ccm.now_ms)}）`, up ? "ok" : "err");
      } catch (err) {
        toast(err.message, "err");
      }
    });
  });

  document.querySelectorAll(".ccm-step").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await ccmCall("/api/ccm/advance", { ms: Number(btn.dataset.ms) });
        await refreshCcm();
      } catch (err) {
        toast(err.message, "err");
      }
    });
  });

  $("ccm-jump").addEventListener("click", async () => {
    const ms = Number($("ccm-jump-ms").value);
    if (!Number.isFinite(ms) || ms < 0) {
      toast("快进毫秒数无效", "err");
      return;
    }
    try {
      await ccmCall("/api/ccm/advance", { ms });
      await refreshCcm();
    } catch (err) {
      toast(err.message, "err");
    }
  });
}

/* ------------------------------------------------------------------- boot */
async function seedDemo() {
  const snap = state.snapshot;
  if (!snap || snap.ports.length < 2) return;
  if (snap.ports.some((p) => p.bound || p.retained.length)) return;
  try {
    await api("/api/bind", {
      method: "POST",
      body: JSON.stringify({ port: "P1", svid: 100, cvid: 10, keep_old: true }),
    });
    await api("/api/bind", {
      method: "POST",
      body: JSON.stringify({ port: "P2", svid: 200, cvid: 10, keep_old: true }),
    });
    state.fetchedAt = 0;
    await refresh();
    toast("已载入示例：P1=(100,10) P2=(200,10)，内层 VLAN 10 重号", "ok");
  } catch (_) {
    /* seeding is best-effort */
  }
}

async function boot() {
  wireEvents();
  $("frame-ingress").value = "uplink";
  await refresh(false);
  await seedDemo();
  setInterval(() => refresh(), 3000);
  setInterval(() => {
    if (state.snapshot) renderPorts(state.snapshot);
  }, 1000);
}

boot();
