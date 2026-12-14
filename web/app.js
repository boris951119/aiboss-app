"use strict";

// goalOpen：投递目标卡是否展开。默认展开，但用户收起后要记住——
// 方向一多这张卡能占满整屏，把聊天区挤没，收起来是常用操作。
const S = { state: null, editing: false, busy: false, timer: null, goalOpen: true,
            aiMsg: null };

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("on");
  clearTimeout(t._h);
  t._h = setTimeout(() => t.classList.remove("on"), 1800);
}

async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  let data;
  try { data = await res.json(); } catch { data = { ok: false, error: "服务没返回 JSON" }; }
  // 服务端在「没做成但也没出错」时会带 note（"已经有 5 个方向，满了"
  // "模型给的都是你删过的"）。以前只看 error，于是这些全掉成 `HTTP 200`——
  // 用户看到的是「配方向失败：HTTP 200」，等于什么都没说。（2026-12-08 实撞）
  // 整包也挂在 error 上（e.data），调用方要用 hint / reason 时不必再请求一次。
  if (!data.ok) {
    const err = new Error(data.error || data.note || `HTTP ${res.status}`);
    err.data = data;
    err.status = res.status;
    throw err;
  }
  return data;
}

// ---------------------------------------------------------------- 渲染：左
function renderResume(r) {
  if (!r || !r.filename) { $("#resumeBox").innerHTML = ""; return; }
  const when = (r.uploaded_at || "").slice(0, 16).replace("T", " ");
  const builtin = r.source === "builtin";
  const name = builtin ? "仓库自带的简历" : r.filename;
  $("#resumeBox").innerHTML = `
    <div class="resume">
      <div class="fn">${esc(name)}</div>
      <div class="meta">${r.chars || 0} 字${when ? " · " + esc(when) : " · 传一份新的会覆盖它"}</div>
    </div>`;
}

function renderRoles(roles) {
  const box = $("#roles");
  if (!roles || !roles.length) {
    box.innerHTML = `<div style="color:#b6bcc5;font-size:12px;line-height:1.7">
      还没有识别结果。上传简历后会自动分析，也可以
      <button class="btn sm" id="derive" style="margin-left:2px">现在就识别</button>
    </div>`;
    const b = $("#derive");
    if (b) b.onclick = derive;
    return;
  }
  box.innerHTML = roles.slice(0, 6).map((r) => {
    const w = Math.max(0, Math.min(1, Number(r.weight) || 0));
    return `<div class="role">
      <div class="top"><div class="n">${esc(r.name)}</div>
        <div class="p">${Math.round(w * 100)}%</div></div>
      <div class="track"><i style="width:${Math.round(w * 100)}%"></i></div>
    </div>`;
  }).join("");
}

// 长期记忆的「日期 + 一句话」（SPEC §74）。标题的截断规则与 goal._dec_title 一致：
// 有 title 用它，没有就从 text 首句现算；都截到 20 字（左栏 264px 一行 ≈ 21 字）。
function memDate(ts) {
  const m = String(ts || "").match(/^(\d{4})-(\d{2})-(\d{2})/);
  return m ? `${m[2]}-${m[3]}` : "";
}
function memTitle(d) {
  const t = String((d && d.title) || "").trim();
  if (t) return t.slice(0, 20);
  const x = String((d && d.text) || "").trim();
  return (x.split(/[。！？]/)[0] || "").trim().slice(0, 20);
}

function renderMemory(mem) {
  const box = $("#memory");
  const prefs = (mem && mem.preferences) || [];
  const decs = (mem && mem.decisions) || [];
  if (!prefs.length && !decs.length) {
    box.innerHTML = `<div style="color:#b6bcc5;font-size:12px">还没有记住任何东西。
      聊出结论后会自动记在这里，你随时可以删。</div>`;
    return;
  }
  let h = "";
  prefs.forEach((p, i) => {
    h += `<div class="mem"><div class="t">${esc(p)}</div>
      <button data-kind="pref" data-i="${i}" title="删掉">×</button></div>`;
  });
  decs.slice().reverse().forEach((d, i) => {
    const idx = decs.length - 1 - i;
    const title = memTitle(d);
    const text = String((d && d.text) || "").trim();
    const date = memDate(d && d.ts);
    // 只有「原文比标题多出东西」才给展开入口。单句条目（text == title）点了
    // 也只会把同一句话再显示一遍，那是个假入口。
    const fold = text.length > 24 && text !== title;
    h += `<div class="mem" data-i="${idx}">
      <div class="t">
        <div class="hl${fold ? " fold" : ""}">${date ? `<span class="d">${date}</span>` : ""}<span class="mt">${esc(title)}</span>${fold ? `<span class="ar">▼</span>` : ""}</div>
        ${fold ? `<div class="dx">${esc(text)}</div>` : ""}
      </div>
      <button data-kind="dec" data-i="${idx}" title="删掉">×</button>
    </div>`;
  });
  box.innerHTML = h;
  box.querySelectorAll(".hl.fold").forEach((el) => {
    el.onclick = () => el.closest(".mem").classList.toggle("open");
  });
  box.querySelectorAll("button").forEach((b) => {
    b.onclick = () => dropMemory(b.dataset.kind, Number(b.dataset.i));
  });
}

async function dropMemory(kind, i) {
  const mem = (S.state.goal.memory) || {};
  if (kind === "pref") mem.preferences.splice(i, 1);
  else mem.decisions.splice(i, 1);
  try {
    const d = await api("/api/memory", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ preferences: mem.preferences, decisions: mem.decisions }),
    });
    S.state.goal = d.goal;
    renderMemory(d.goal.memory);
  } catch (e) { toast("删不掉：" + e.message); }
}

// ---------------------------------------------------------------- 渲染：中
// 一张卡的城市与薪资范围（SPEC §75）：{"城市2": {min:13, max:45}, "城市1": {}}
// 城市就是 range 的键，"未设"要显式写出来——留空等于不筛薪资，藏起来最危险。
function bandText(p) {
  const b = (p && p.city_bands) || {};
  const ks = Object.keys(b);
  if (!ks.length) return "城市未定";
  return ks.map((c) => {
    const v = b[c] || {};
    if (v.min && v.max) return `${c} ${v.min}-${v.max}K`;
    if (v.min) return `${c} ${v.min}K 起`;
    if (v.max) return `${c} ≤${v.max}K`;
    return `${c} 未设`;
  }).join("、");
}

function anyUnset(p) {
  const b = (p && p.city_bands) || {};
  return Object.keys(b).some((c) => {
    const v = b[c] || {};
    return !v.min && !v.max;
  });
}

// 值是真的、但不是用户说的 —— 补一句来源，别让出厂默认看着像用户意愿。
// 这是踩过的坑：卡片上写「薪资 20-45K」，用户反问"我没说过 45K 啊"。
function fromCfg(said, key) {
  return said && said.length && !said.includes(key)
    ? ` <span class="fromcfg">配置默认</span>` : "";
}

// 岗位卡（SPEC 15）：每个方向自己带城市和薪资下限，所以不再有一行「岗位」。
// 标记来源是要紧的：AI 建议的卡和用户亲手定的卡长一样，他会分不清哪些是自己说过的。
const SRC_LABEL = { profile: "预设", ai: "AI 建议", user: "你定的" };

function positionCards(g) {
  const pos = g.positions || [];
  if (!pos.length) {
    return `<div class="posbox"><div class="posempty">
      还没有方向：在右边说想投什么，或者点「AI 配满」。</div></div>`;
  }
  return `<div class="posbox">` + pos.map((p) => `
    <div class="poscard ${p.source === "ai" ? "ai" : ""}">
      <div class="postop"><b>${esc(p.name)}</b>
        <span class="possrc ${esc(p.source || "")}">${SRC_LABEL[p.source] || ""}</span>
        <div class="grow"></div>
        <span class="posmeta ${anyUnset(p) ? "nil" : ""}">${esc(bandText(p))}</span>
      </div>
      ${anyUnset(p) ? `<div class="poswarn">薪资未设：这座城市不筛薪资，全部放行</div>` : ""}
      ${p.why ? `<div class="poswhy">${esc(p.why)}</div>` : ""}
    </div>`).join("") + `</div>`;
}

function cityRowHtml(city, b) {
  const v = b || {};
  return `<div class="cityrow">
    <input class="ccity" value="${esc(city || "")}" placeholder="城市" maxlength="8">
    <input class="cmin" type="number" min="1" max="500" value="${v.min || ""}" placeholder="最低">
    <span class="dash">-</span>
    <input class="cmax" type="number" min="1" max="500" value="${v.max || ""}" placeholder="最高">
    <span class="unit">K</span>
    <button class="btn sm ghost cdel" title="删掉这座城市">×</button>
  </div>`;
}

function posRowHtml(p) {
  const q = p || {};
  const bands = q.city_bands || {};
  const ks = Object.keys(bands);
  const rows = (ks.length ? ks : [""]).map((c) => cityRowHtml(c, bands[c])).join("");
  return `<div class="posrow">
    <div class="posline">
      <input class="pname" value="${esc(q.name || "")}" placeholder="岗位名，如 AI产品经理">
      <input class="pkws" value="${esc((q.keywords || []).join("、"))}" placeholder="搜索词（可留空）">
      <button class="btn sm ghost pdel" title="删掉这个方向">✕</button>
    </div>
    <div class="cityrows">${rows}</div>
    <button class="btn sm ghost cadd">+ 加城市</button>
  </div>`;
}

function goalRows(g, said) {
  // 薪资与底线的两行 2026-12-11 撤掉（SPEC §75）：薪资范围已经在每张卡的
  // 「城市」行里，页面上再留一行只会让人以为那里也能设、而且能赢。
  const rows = [
    ["城市", (g.cities || []).join("、"), "不限", "cities"],
    ["排除", (g.exclude_directions || []).join("、"), "无", "exclude_directions"],
  ];
  return rows.map(([k, v, empty, key]) => `
    <div class="goalrow"><div class="k">${k}</div>
      <div class="v ${v ? "" : "nil"}">${esc(v || empty)}${v ? fromCfg(said, key) : ""}</div></div>`).join("");
}

// 本轮搜索计划：它到底去 BOSS 搜什么词、按什么顺序切城市、点了哪些筛选。
// 放在目标卡里是因为这两件事必须对得上——目标说「城市1城市2、AI产品经理」，
// 搜索就得真按这个去搜；不然目标卡只是张纸。其余不设的项也能悬停看原因，
// 免得用户以为漏配了。
// 智能选词：词由真实搜索结果算出来，不是岗位名直搜。有建议就显示依据，
// 没有就什么都不说——不画一个「待生成」的空壳让人以为坏了。
function keywordRow(state) {
  const kw = state.keywords || {};
  const picked = kw.picked || {};
  const items = Object.values(picked);
  if (!items.length) return "";
  const rows = items.map((p) => `<div><em>${esc(p.word)}</em> · ${esc(p.position)}
    <span class="dim">过门 ${Math.round((p.ok_ratio || 0) * 100)}% · 中位 ${
      p.p50_high ? p.p50_high + "K" : "—"} · ${p.n} 张</span></div>`).join("");
  return `<div class="searchrow"><div class="k">智能选词</div>
    <div class="v">${rows}
    <span class="dim">真实搜索结果算出，依据见 data/keywords.json；改词要在「编辑」里改，改完需重新确认</span></div></div>`;
}

// 数据飞轮：每真投成 20 条自动修正一次搜索词（2026-12-09 用户定）。
// 这里必须说清三件事：还差几条到点、点了会搜什么（几次搜索、几分钟）、
// 上次改了什么。不说就是黑箱——用户不知道它凭什么换他的词。
function flywheelRow(state) {
  const fw = state.flywheel || {};
  const job = fw.job || {};
  const total = Number(fw.total || 0);
  const since = Number(fw.since || 0);
  const every = Number(fw.every || 20);
  const remaining = Number(fw.remaining || 0);
  const groups = fw.groups || [];
  const searches = Number(fw.will_search || 0);
  const hist = fw.history || [];
  const last = hist.length ? hist[hist.length - 1] : null;
  // 页面没有通用的 .warn 类（只存在于 .badge.warn / .gaimsg.warn 这些复合选择器里），
  // 裸 <span class="warn"> 不会上色。直接写色值，和别处的琥珀色保持一致。
  const WARN = 'style="color:#92400e"';

  let status;
  if (job.running) {
    status = `<span ${WARN}>正在跑（${esc(job.started_at || "")} 开始）——真搜 + 选词 + 写回，约需几分钟</span>`;
  } else if (job.error) {
    status = `<span ${WARN}>上次手动触发失败：${esc(job.error)}</span>`;
  } else if (remaining > 0) {
    status = `真投成 <b>${total}</b> 条，距上次修正又新增 <b>${since}</b> 条，
      还差 <b>${remaining}</b> 条自动修正（每 ${every} 条一次）`;
  } else {
    status = `真投成 <b>${total}</b> 条，新增 <b>${since}</b> 条 —— <b>已到点</b>，收工后自动修正`;
  }

  const plan = groups.length
    ? `<div class="dim" style="margin-top:4px">到点会拿这些词去真搜验证（共 ${searches} 次搜索，约 ${Math.max(1, Math.round(searches * 0.5))} 分钟）：
        ${groups.map((g) => `<div>${esc(g.position)} → ${esc((g.words || []).join("、"))}${
          g.low_confidence ? ` <span ${WARN}>（样本少，低置信）</span>` : ""}</div>`).join("")}</div>`
    : `<div class="dim" style="margin-top:4px">飞轮还没挖出候选词：投成记录不够，或都被职能闸拦掉了</div>`;

  const lastLine = last
    ? `<div class="dim" style="margin-top:4px">上次修正（${esc(last.at || "")}）：${
        last.ok ? esc(last.brief || "（无变化）") : `<span ${WARN}>${esc(last.error || "失败")}</span>`}</div>`
    : "";

  const btn = job.running
    ? `<button class="btn sm" disabled>修正中…</button>`
    : `<button class="btn ghost sm" id="fw_run" title="不等 20 条，现在就真搜一遍并修正搜索词">立即修正搜索词</button>`;

  return `<div class="searchrow"><div class="k">数据飞轮</div>
    <div class="v">${status}${plan}${lastLine}
    <div style="margin-top:6px">${btn}</div></div></div>`;
}

function searchRow(state) {
  const sp = state.search || {};
  const groups = state.search_groups || [];
  if (groups.length > 1) {
    // 2026-12-05：执行层现在按这 5 组逐组跑（SPEC 17），所以把顺序和每组的
    // 额度都说清楚——用户要知道「先搜哪个、每个方向分到几条」，
    // 否则跑完看到只投了 4 条会以为漏了。
    const per = Math.max(1, Number((state.run && state.run.limit) || 150));
    // 一张卡可以配多个词（一词一组），组里带 label（「高级管理岗·AI产品总监」）。
    // 只显示 keyword 的话，同一张卡的两行看着像两个不相干的方向。
    const list = groups.map((g, i) => `<div>${i === 0 ? "先搜" : "再搜"}
      <em>${esc(g.label || g.keyword)}</em> · ${esc((g.cities || []).join("→"))} · ${
      esc(bandText({ city_bands: g.city_bands }))}</div>`).join("");
    return `<div class="searchrow"><div class="k">本轮搜索</div>
      <div class="v">${list}
      <span class="dim">共 ${groups.length} 组，循环跑；每个方向每轮 20 个，累计投成功 ${per} 个才停</span></div></div>`;
  }
  // 草稿配了 5 个、生效的只有 1 个时，最要紧的是说清"现在只按 1 个搜"。
  // 不写这句，用户看着 5 张卡会以为 5 个方向都在投。
  const preview = state.search_preview || [];
  if (groups.length <= 1 && preview.length > 1) {
    const kw = (sp.keyword || "").trim();
    const extra = (sp.filters || []).map((f) => f.item).filter(Boolean).join(" · ");
    return `<div class="searchrow"><div class="k">本轮搜索</div>
      <div class="v"><em>${esc(kw || "（未定）")}</em> · ${
      esc((sp.cities || []).join("→") || "当前页")}${extra ? " · " + esc(extra) : ""}
      <div class="dim">草稿里另外 ${preview.length - 1} 个方向还没生效，确认后按 ${
      preview.length} 组搜：${esc(preview.slice(1).map((g) => g.keyword).join("、"))}</div></div></div>`;
  }
  if (sp.enabled === false) {
    return `<div class="searchrow"><div class="k">本轮搜索</div>
      <div class="v dim">已关闭搜索，按页面当前列表投递（会混入外地岗位）</div></div>`;
  }
  const kw = (sp.keyword || "").trim();
  if (!kw) {
    return `<div class="searchrow"><div class="k">本轮搜索</div>
      <div class="v dim">还没有关键词：先在上面谈定岗位</div></div>`;
  }
  const cities = (sp.cities || []).join(" → ") || "当前页";
  const extra = (sp.filters || []).map((f) => f.item).filter(Boolean).join(" · ");
  const skipped = (sp.skipped || []).map((s) => `${s.group}：${s.why}`).join("\n");
  return `<div class="searchrow" ${skipped ? `title="${esc(skipped)}"` : ""}>
    <div class="k">本轮搜索</div>
    <div class="v"><em>${esc(kw)}</em> · ${esc(cities)}${extra ? " · " + esc(extra) : ""}${
      skipped ? ` <span class="dim">其余筛选项不设（悬停看原因）</span>` : ""}</div></div>`;
}

// 「AI 配满」的结果行。它必须留在卡片里，不能只靠 toast：一次模型调用 10-20 秒，
// toast 只亮 1.8 秒——用户的原话就是"这个按钮点击没反应"（2026-12-08）。
// 状态存在 S.aiMsg 里而不是直接写 DOM，因为 renderGoal 会重刷整块 innerHTML。
function aiMsgRow() {
  const m = S.aiMsg;
  return `<div class="gaimsg ${m ? m.cls : ""}" id="g_ai_msg"${m ? "" : " hidden"}>${
    esc(m ? m.txt : "")}</div>`;
}

function setAiMsg(txt, cls = "") {
  S.aiMsg = txt ? { txt, cls } : null;
  const el = $("#g_ai_msg");
  if (!el) return;
  el.textContent = txt || "";
  el.className = "gaimsg " + cls;
  el.hidden = !txt;
}

// 「已删」是可恢复的黑名单。以前它只写不读：用户删过 6 个方向，界面上哪都看不到，
// 而 AI 精配拿它当黑名单——推出来的全被挡，"按钮没反应"的根在这里。
// 点名字恢复：草稿和生效两份都清（只清一份等于没清，下次照样被挡）。
function dismissedRow(state) {
  const g = state.goal || {};
  const all = [...new Set([
    ...((g.draft || {}).dismissed || []),
    ...(((g.confirmed || {}).dismissed) || []),
  ].filter(Boolean))];
  if (!all.length) return "";
  return `<div class="goalrow"><div class="k">已删</div>
    <div class="v">${all.map((n) => `<button class="btn ghost sm undel"
      data-undel="${esc(n)}" title="点一下恢复：AI 可以重新推它，预设也会补回来">${esc(n)}</button>`
    ).join("")}<span class="dim">AI 不会再推这 ${all.length} 个 · 点名字可恢复</span></div></div>`;
}


function renderGoal(state) {
  const box = $("#goalbox");
  const g = state.goal;
  const draft = g.draft || {};
  const confirmed = g.confirmed;
  const dirty = g.dirty;

  if (S.editing) {
    box.className = "goalbox";
    box.innerHTML = `
      <div class="goalhead"><div class="t">编辑投递目标</div><div class="grow"></div></div>
      <div class="posbox" id="posrows">
        ${(draft.positions || []).map(posRowHtml).join("")}
      </div>
      <button class="btn sm ghost" id="g_addpos" style="margin-top:7px">+ 加一个方向（最多 5 个）</button>
      <div class="gedit">
        <label><span>排除</span><input id="g_ex" value="${esc((draft.exclude_directions || []).join("、"))}" placeholder="增长、广告营销"></label>
        <label><span>搜索词</span><input id="g_kw" value="${esc((draft.search_keywords || []).join("、"))}" placeholder="留空则用方向名"></label>
      </div>
      <div class="ghelp">每张卡下面按城市填薪资范围：最低是地板（岗位上限够不到就跳过），最高是天花板（岗位起步价超过就跳过）。不填就是这座城不筛薪资。</div>
      <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:9px">
        <button class="btn sm" id="g_cancel">取消</button>
        <button class="btn primary sm" id="g_save">保存</button>
      </div>`;
    const bindDel = () => {
      box.querySelectorAll(".pdel").forEach((b) => {
        b.onclick = () => { b.closest(".posrow").remove(); };
      });
      box.querySelectorAll(".cdel").forEach((b) => {
        b.onclick = () => {
          const rows = b.closest(".cityrows");
          b.closest(".cityrow").remove();
          if (!rows.querySelector(".cityrow")) {
            rows.insertAdjacentHTML("beforeend", cityRowHtml("", {}));
            bindDel();
          }
        };
      });
      box.querySelectorAll(".cadd").forEach((b) => {
        b.onclick = () => {
          b.closest(".posrow").querySelector(".cityrows")
            .insertAdjacentHTML("beforeend", cityRowHtml("", {}));
          bindDel();
        };
      });
    };
    bindDel();
    $("#g_addpos").onclick = () => {
      if (box.querySelectorAll(".posrow").length >= 5) return toast("最多 5 个方向");
      $("#posrows").insertAdjacentHTML("beforeend", posRowHtml({}));
      bindDel();
    };
    $("#g_cancel").onclick = () => { S.editing = false; renderGoal(S.state); };
    $("#g_save").onclick = saveGoal;
    return;
  }

  box.className = "goalbox" + (dirty ? " dirty" : "") + (S.goalOpen ? "" : " collapsed");
  const badge = confirmed
    ? (dirty ? `<span class="badge warn">草稿改过了</span>` : `<span class="badge">已确认</span>`)
    : `<span class="badge gray">未确认</span>`;

  const show = dirty ? draft : (confirmed || draft);
  // 收起时把关键信息压成一行，不然只剩一个标题看不出投的是什么。
  // 薪资写成「城市2 13-45K」而不是一个「20K 起」：后者会让人以为全城一个数。
  const names = (show.positions || []).map((p) => p.name).filter(Boolean);
  const sum = names.length
    ? (show.positions || []).slice(0, 2).map((p) => `${p.name} ${bandText(p)}`).join(" · ") +
      (names.length > 2 ? ` 等 ${names.length} 个` : "")
    : "还没定方向";

  box.innerHTML = `
    <div class="goalhead">
      <div class="t">投递目标</div>${badge}
      ${S.goalOpen ? `<div class="grow"></div>` : `<span class="sum">${esc(sum)}</span>`}
      <button class="btn sm" id="g_ai" title="按简历推几个相邻方向">AI 配满</button>
      ${dirty ? `<button class="btn primary sm" id="g_ok">确认</button>` : ""}
      <button class="btn sm" id="g_edit">${dirty ? "改草稿" : "编辑"}</button>
      <button class="btn ghost sm" id="g_toggle" title="${S.goalOpen ? "收起，把位置让给聊天" : "展开看完整目标"}">${S.goalOpen ? "收起" : "展开"}</button>
    </div>
    ${S.goalOpen ? `${aiMsgRow()}${positionCards(show)}
    ${goalRows(show, (state.goal || {}).said)}
    ${dismissedRow(state)}
    ${searchRow(state)}
    ${keywordRow(state)}
    ${flywheelRow(state)}
    ${confirmed && dirty ? `<div style="margin-top:8px;font-size:11.5px;color:#92400e">
      对话改了目标，确认后才按新目标投。当前生效的仍是：
      ${esc(((confirmed.positions || []).map((p) => p.name)).join("、") || "（空）")}</div>` : ""}` : ""}`;

  const ok = $("#g_ok");
  if (ok) ok.onclick = confirmGoal;
  const ai = $("#g_ai");
  if (ai) ai.onclick = suggestPositions;
  const fw = $("#fw_run");
  if (fw) fw.onclick = runFlywheel;
  box.querySelectorAll("[data-undel]").forEach((b) => {
    b.onclick = () => restoreDismissed(b.getAttribute("data-undel"));
  });
  $("#g_edit").onclick = () => { S.editing = true; renderGoal(S.state); };
  $("#g_toggle").onclick = () => { S.goalOpen = !S.goalOpen; renderGoal(S.state); };

  // 卡内还有没显示完的内容时给条提示，滚到底自动撤掉。
  if (S.goalOpen) {
    const detect = () => {
      const over = box.scrollHeight - box.clientHeight - box.scrollTop;
      box.classList.toggle("more", over > 8);
    };
    box.onscroll = detect;
    requestAnimationFrame(detect);
  } else {
    box.onscroll = null;
  }
}

// 「AI 配满」。这个按钮的三种结局都必须在卡片里留下痕迹：
//   补到了 → 「补了 2 个：A、B」+ 卡片多两张；
//   没补到 → 服务端 note 原话（满了 / 推的都被挡了 / 模型没接上），不是 HTTP 200；
//   报错了 → 错误原文，并把按钮恢复可点。
// 以前只 toast 1.8 秒，而模型调用要 12 秒——用户以为按钮是死的（2026-12-08 实撞）。
async function runFlywheel() {
  const btn = $("#fw_run");
  if (btn) { btn.disabled = true; btn.textContent = "启动中…"; }
  try {
    const d = await api("/api/flywheel/run", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    toast(d.note || "飞轮已在后台开始");
    // 后台跑几分钟，页面要自己跟上去刷新，否则用户看着按钮一直转圈
    // 会以为没反应。跑到 `_FLYWHEEL.running` 变 false 为止。
    pollFlywheel();
  } catch (e) {
    toast(e.message || "启动失败");
    if (btn) { btn.disabled = false; btn.textContent = "立即修正搜索词"; }
  }
}

function pollFlywheel() {
  clearTimeout(S._fwTimer);
  S._fwTimer = setTimeout(async () => {
    try {
      const d = await api("/api/flywheel");
      if (S.state) S.state.flywheel = d.flywheel;
      const job = (d.flywheel || {}).job || {};
      if (job.running) { pollFlywheel(); return; }
      const r = job.result || {};
      if (job.error) toast(`飞轮失败：${job.error}`);
      else if (r.skipped) toast(r.brief || "还没到点");
      else if ((r.changed || []).length) {
        toast(`已修正 ${r.changed.length} 个方向的搜索词`);
      } else {
        toast(r.apply_reason || "选出来的还是原来那个词，不用改");
      }
      renderGoal(S.state);
    } catch { /* 页面自己会按原来的节奏刷新，不因为轮询失败报错 */ }
  }, 5000);
}

async function suggestPositions() {
  const btn = $("#g_ai");
  if (btn) { btn.disabled = true; btn.textContent = "在想…"; }
  setAiMsg("正在按简历推方向：一次模型调用，通常 10-20 秒…", "");
  try {
    const d = await api("/api/goal/suggest", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ n: 3 }),
    });
    if (d.goal) S.state.goal = d.goal;
    const got = (d.positions || []);
    if (got.length) {
      S.aiMsg = { txt: `补了 ${got.length} 个：${got.map((p) => p.name).join("、")}`
                       + "。要用它们投，得先点「确认」。", cls: "ok" };
      toast(`补了 ${got.length} 个方向`);
    } else {
      // 服务端说得出原因就说原因；hint 是"下一步怎么办"。
      S.aiMsg = { txt: [d.note, d.hint].filter(Boolean).join(" ") || "没推出新方向",
                  cls: "warn" };
      toast("没补到新方向，原因见卡片");
    }
  } catch (e) {
    // 「推的都被挡了」「还没定城市」是软失败：不是系统坏了，是用户改一下就能通。
    // 这两种用黄色说清"为什么 + 下一步"，别拿红色吓人；真挂了才是红的。
    const info = e.data || {};
    const soft = !!info.reason;
    const extra = info.hint ? " " + info.hint : "";
    S.aiMsg = { txt: (soft ? "没补到方向：" : "推方向失败：") + e.message + extra,
                cls: soft ? "warn" : "bad" };
    toast(soft ? "没补到新方向，原因见卡片" : "推方向失败：" + e.message);
  } finally {
    const b = $("#g_ai");
    if (b) { b.disabled = false; b.textContent = "AI 配满"; }
    renderGoal(S.state);   // 把新状态和新消息一起刷进去
    renderRun(S.state);
  }
}

// 从「已删」里恢复一个方向。服务端会同时清 draft 与 confirmed 两份，
// 只清一份的话下一次精配还是把它当黑名单（见 goal.restore_dismissed）。
async function restoreDismissed(name) {
  try {
    const d = await api("/api/goal/restore", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    if (d.goal) S.state.goal = d.goal;
    S.aiMsg = { txt: `已恢复「${name}」：AI 可以重新推它，预设也会补回来。`, cls: "ok" };
    toast(`已恢复「${name}」`);
  } catch (e) {
    // 404 只有一个原因：页面是新的、服务端进程还是旧的（没重启）。这条得说清楚，
    // 否则用户点名字没反应，又回到"这个按钮是死的"。
    S.aiMsg = e.status === 404
      ? { txt: "服务端还是旧版本：关掉运行 start.command 的终端窗口，重新双击一次，再点这个名字。",
          cls: "bad" }
      : { txt: `恢复「${name}」失败：` + e.message, cls: "bad" };
    toast(e.status === 404 ? "要重启服务才生效" : "恢复失败：" + e.message);
  }
  renderGoal(S.state);
  renderRun(S.state);
}

function splitList(v) {
  return String(v || "").split(/[、,，\s/]+/).map((x) => x.trim()).filter(Boolean);
}

async function saveGoal() {
  const box = $("#goalbox");
  const draft = S.state.goal.draft || {};
  const old = {};
  (draft.positions || []).forEach((p) => { old[p.name] = p; });

  // 从每行的输入框收。source/why/locked 按名字从原卡继承：
  // 用户改个城市不该把「这是 AI 建议」改写成「这是你说的」，也不该解锁。
  const positions = [...box.querySelectorAll(".posrow")].map((r) => {
    const name = r.querySelector(".pname").value.trim();
    if (!name) return null;
    const prev = old[name] || {};
    // 城市 = city_bands 的键；每座城两个数，留空就是不设（SPEC §75）。
    // 空对象要原样送过去：它是"这座城不筛薪资"的显式意图，不是"没填"。
    const city_bands = {};
    r.querySelectorAll(".cityrow").forEach((cr) => {
      const c = cr.querySelector(".ccity").value.trim();
      if (!c) return;
      const lo = cr.querySelector(".cmin").value;
      const hi = cr.querySelector(".cmax").value;
      const b = {};
      if (lo) b.min = Number(lo);
      if (hi) b.max = Number(hi);
      city_bands[c] = b;
    });
    const kws = splitList(r.querySelector(".pkws").value);
    return {
      name,
      city_bands,
      keywords: kws.length ? kws : (prev.keywords || [name]),
      source: prev.source || "user",
      why: prev.why || "",
      locked: prev.locked || false,
    };
  }).filter(Boolean);

  // 删掉的名字要记进 dismissed，否则后端补预设时会把它加回来——
  // 用户眼里的「删了」，在服务端看起来和「还没生成」一模一样。
  const kept = new Set(positions.map((p) => p.name));
  const removed = (draft.positions || []).map((p) => p.name).filter((n) => !kept.has(n));
  const dismissed = [...(draft.dismissed || []), ...removed]
    .filter((n, i, a) => a.indexOf(n) === i).slice(0, 12);

  // 2026-12-11（SPEC §75）：cities / salary_min / salary_max / city_floors
  // 四个键不再送。城市由 city_bands 的键派生，薪资范围只在卡里。
  const payload = {
    positions,
    dismissed,
    exclude_directions: splitList($("#g_ex").value),
    search_keywords: splitList($("#g_kw").value),
  };
  try {
    const d = await api("/api/goal", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ goal: payload }),
    });
    S.state.goal = d.goal;
    S.editing = false;
    renderGoal(S.state);
    renderRun(S.state);
    toast("已存为草稿，确认后生效");
  } catch (e) { toast("保存失败：" + e.message); }
}

async function confirmGoal() {
  try {
    const d = await api("/api/goal/confirm", { method: "POST" });
    S.state.goal = d.goal;
    renderGoal(S.state);
    renderRun(S.state);
    toast("目标已生效");
  } catch (e) { toast("确认失败：" + e.message); }
}

function renderChat(chat) {
  const box = $("#chat");
  const rounds = (chat && chat.rounds) || [];
  if (!rounds.length) {
    box.innerHTML = `<div class="empty" style="padding:26px 8px">
      说说你想投什么。说不清也没关系，我会从简历里推几个方向给你挑。</div>`;
    return;
  }
  box.innerHTML = rounds.map((r) => `
    <div class="msg ${r.role === "user" ? "u" : "a"}">
      <div class="bubble">${esc(r.text)}</div>
    </div>${r.note ? `<div class="gnote">${esc(r.note)}</div>` : ""}`).join("");
  box.scrollTop = box.scrollHeight;
}

function renderRun(state) {
  const run = state.run || {};
  const st = run.state || "idle";
  const confirmed = !!(state.goal && state.goal.confirmed);
  const roles = confirmed ? (state.goal.confirmed.roles || []) : [];

  const start = $("#start");
  const pause = $("#pause");
  const hint = $("#runhint");
  const pill = $("#pill");

  const labels = {
    idle: ["未开始", ""], running: ["投递中", "on"], pausing: ["正在停", "warn"],
    paused: ["已暂停", "warn"], finished: ["已跑完", ""], error: ["异常退出", "err"],
    stopped: ["已停止", ""],
  };
  const [txt0, cls] = labels[st] || ["未开始", ""];
  // 「正在停」要带秒数：暂停落在一次模型调用中途时，得等它把流断掉（最长十几秒），
  // 不给数字的话，用户会以为按钮没生效、反复点。
  const txt = (st === "pausing" && (run.pausing_sec || 0) >= 2)
    ? `正在停 ${run.pausing_sec}s` : txt0;
  pill.className = "runpill " + cls;
  pill.querySelector("span").textContent = txt;

  const running = st === "running" || st === "pausing";

  // 浏览器状态：这是「开始投递没反应」的头号原因，必须显式摆出来
  const chip = $("#browserChip");
  const alive = !!(state.browser && state.browser.alive);
  chip.className = "chip " + (alive ? "ok" : "off");
  chip.textContent = alive ? "BOSS 已连接" : "BOSS 未连接 · 点此启动";

  start.disabled = running || !confirmed || !roles.length;
  start.textContent = st === "paused" ? "继续投递" : "开始投递";
  pause.disabled = st !== "running";
  $("#limit").disabled = running;

  // 两道长跑保险的状态。这里必须显示而不是只写日志：
  // 屏幕一睡、遮罩一挡，表现都是"点了没反应"，人不会想到去翻日志。
  //
  // 收工后那段也算"活着"：run 已经结束，但断言还挂着一个自带时限的
  // caffeinate。只按 running 判断的话，收工瞬间 chip 就消失，
  // 用户看到屏幕 10 分钟后黑掉，会以为保活根本没生效。
  const awake = run.awake || {};
  const awakeChip = $("#awakeChip");
  const grace = awake.on && awake.mode === "grace";
  if ((running || grace) && awake.on !== undefined) {
    awakeChip.hidden = false;
    awakeChip.className = "chip " + (awake.on ? "ok" : "off");
    if (grace) {
      awakeChip.textContent = `保活至 ${String(awake.grace_until || "").slice(11, 16) || "?"}`;
      awakeChip.title =
        `本轮已收工，仍挡住睡眠到 ${awake.grace_until || "?"}，到点自动释放。` +
        `不这么做的话，屏幕会在收工十分钟后按系统设置黑掉并锁屏。`;
    } else {
      awakeChip.textContent = awake.on ? "防睡眠 已开" : "防睡眠 没开";
      awakeChip.title = awake.on
        ? `caffeinate 钉住系统，心跳 ${awake.pokes || 0} 次` +
          `（最近 ${String(awake.last_poke || "").slice(11, 19) || "—"}）；` +
          `进程退出后还会保活一段时间`
        : `没钉住：${awake.why || "原因未知"} · 长跑可能被系统睡眠打断`;
    }
  } else {
    awakeChip.hidden = true;
  }

  const popup = run.popup || {};
  const popupChip = $("#popupChip");
  if ((popup.count || 0) > 0) {
    popupChip.hidden = false;
    popupChip.className = "chip ok";
    popupChip.textContent = `自动关弹窗 ${popup.count} 次`;
    popupChip.title = "「对搜索结果是否满意?」弹窗带全屏遮罩，出现后点击会静默失效" +
      `（搜索 ${(popup.by || {}).search || 0} 次、投递 ${(popup.by || {}).greet || 0} 次）`;
  } else {
    popupChip.hidden = true;
  }

  // 后台「盯消息」：它每十分钟读一次「消息」角标，一变就自己开标签页、点开会话
  // （点开即已读）。一个会动浏览器的后台动作必须在界面上可见、可关——否则用户
  // 打开页面什么都没点，浏览器自己跳走，看起来就是"没点开始却跑起来了"。
  const w = state.watch || {};
  const watchChip = $("#watchChip");
  if (w.every) {
    watchChip.hidden = false;
    watchChip.className = "chip " + (w.on ? "ok" : "off");
    watchChip.textContent = w.on
      ? `盯消息 每${Math.max(1, Math.round(w.every / 60))}分` : "盯消息 已关";
    watchChip.title = w.on
      ? `后台每 ${w.every} 秒读一次「消息」角标，有变化会自己开标签页、点开会话` +
        `（点开即已读）。它和投递无关，点此可关。`
      : "后台盯消息已关：不读角标、不动浏览器。点此重新打开。";
  } else {
    watchChip.hidden = true;
  }

  // 停因先说：限额/风控和"跑满"看起来都是「已跑完」，但一个明天照常、
  // 一个要先收手，用户必须一眼分清，否则会去改根本没错的配置。
  const stop = run.stop || {};
  if (!running && stop.reason) {
    hint.textContent = stop.reason === "platform_limit"
      ? `今天的沟通额度用完了（平台提示「${stop.text || "已达上限"}」）· 本轮提前收工，明天照常`
      : stop.reason === "target_reached"
        ? `已完成：${stop.text || "达到目标"} · 各方向的明细在日志里`
        : stop.reason === "paused_by_user"
          ? `已暂停：${stop.text || "你点了暂停"}`
          : stop.reason === "no_progress"
            ? `本轮没投成：${stop.text || "所有方向都翻过了"} · 换个词或改目标再来`
            : stop.reason === "blocked"
              ? `被弹窗挡住：${stop.text || "遮罩关不掉"} · 点页面上的 × 关掉再跑`
              : stop.reason === "input_timeout"
              ? `输入中断：${stop.text || "窗口被遮挡或系统睡眠"} · 已投的记录有效，重跑会跳过已投岗位`
              : `触发风控（${stop.text || "页面被拦"}）· 本轮已停手，先别急着再跑`;
    // 暂停是人自己按的，不是异常，别用告警色——那会让人以为出事了。
    hint.className = stop.reason === "paused_by_user" ? "runhint" : "runhint warn";
  } else if (!confirmed || !roles.length) {
    hint.className = "runhint";
    hint.textContent = "目标还没确认，先在中栏把目标定下来";
  } else if (running) {
    hint.className = "runhint";
    hint.textContent = `累计投成 ${run.applied_now || 0} / ${run.limit || "?"}（循环推进）` +
      (run.paused_requested
        ? ` · 正在停（已等 ${run.pausing_sec || 0}s，等这次模型调用断开）` : "");
  } else if (st === "paused") {
    hint.className = "runhint";
    hint.textContent = `已停 · 累计投出 ${run.applied_total || 0} 个`;
  } else {
    hint.className = "runhint";
    hint.textContent = `本轮最多 ${$("#limit").value} 个 · 累计投出 ${run.applied_total || 0} 个`;
  }

  const log = $("#log");
  const lines = state.log || [];
  if (running || st === "error") {
    log.hidden = false;
    log.textContent = lines.slice(-14).join("\n") || "（还没有输出）";
    log.scrollTop = log.scrollHeight;
  } else {
    log.hidden = true;
  }
}

// ---------------------------------------------------------------- 渲染：右
// 打分档位（SPEC 63.5）：列表只放三档，值域仍是 1-5
const RATE_LABEL = { fit: "准", border: "一般", unfit: "不准" };

async function rateJob(btn) {
  const key = btn.dataset.key;
  const score = Number(btn.dataset.s);
  let note = "";
  if (score <= 2) {
    // 1-2 分必须说清为什么不好（SPEC 3.7b / 63.2）
    note = (window.prompt("这条为什么不合适？写一句（必填）") || "").trim();
    if (!note) { toast("1-2 分必须写原因"); return; }
  }
  btn.disabled = true;
  try {
    const r = await api("/api/rate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key, score, note }),
    });
    const box = btn.closest(".rate");
    if (box) box.innerHTML = `<span class="rated">已评：${esc(RATE_LABEL[r.verdict] || r.verdict)}</span>`;
    toast("已记下");
  } catch (e) {
    btn.disabled = false;
    toast("打分没成：" + e.message);
  }
}

function renderApplied(a) {
  $("#appliedCount").textContent = (a && a.count) || 0;
  $("#todayCount").textContent = a && a.today ? `今日 ${a.today}` : "";
  const items = (a && a.items) || [];
  if (!items.length) {
    $("#jobs").innerHTML = `<div class="empty">还没有真投出去的岗位</div>`;
    return;
  }
  $("#jobs").innerHTML = items.map((r) => {
    const d = (r.time || "").slice(5, 10).replace("-", "/");
    const mt = [r.salary, r.loc].filter(Boolean).join(" · ");
    const rt = r.rating || null;
    const key = esc(r.key || "");
    return `<div class="job" data-url="${esc(r.url)}" data-key="${key}">
      <div class="l1"><div class="co">${esc(r.company || "（未知公司）")}</div>
        <div class="d">${esc(d)}</div></div>
      <div class="ti">${esc(r.title || "")}</div>
      ${mt ? `<div class="mt">${esc(mt)}</div>` : ""}
      <div class="rate" data-key="${key}">${
        !r.greeted ? `<span class="rated">未投出（判定 ${esc(r.decision || "?")}）</span>`
        : rt ? `<span class="rated">已评：${esc(RATE_LABEL[rt.verdict] || rt.verdict)}</span>`
             : `<button class="rb" data-key="${key}" data-s="5">准</button>
                <button class="rb" data-key="${key}" data-s="3">一般</button>
                <button class="rb" data-key="${key}" data-s="1">不准</button>`
      }</div>
    </div>`;
  }).join("");
  $("#jobs").querySelectorAll(".job").forEach((el) => {
    el.onclick = () => { if (el.dataset.url) window.open(el.dataset.url, "_blank", "noopener"); };
  });
  $("#jobs").querySelectorAll(".rb").forEach((b) => {
    b.onclick = (ev) => { ev.stopPropagation(); rateJob(b); };
  });
}

function renderDedupe(d) {
  if (!d) return;
  $("#dedupeNote").innerHTML = `<b>去重口径</b><br>${esc(d.rule)}
    <br><br>${(d.gates || []).map((g) => "· " + esc(g)).join("<br>")}
    <br><br><b>归一化</b><br>${(d.normalize || []).map((g) => "· " + esc(g)).join("<br>")}`;
}

// ---------------------------------------------------------------- 模型配置
function renderLlm(llm) {
  const chip = $("#llmChip");
  if (!llm) return;
  const probs = llm.problems || [];
  let cls = "chip";
  let txt = `模型 ${llm.model || ""} · 未测试`;
  if (probs.length) {
    cls = "chip off";
    txt = "模型未配好 · 点此设置";
  } else if (llm.checked === true) {
    cls = "chip ok";
    txt = `模型 ${llm.model || ""} 就绪`;
  } else if (llm.checked === false) {
    cls = "chip off";
    txt = "模型连不上 · 点此设置";
  }
  chip.className = cls;
  chip.textContent = txt;
  chip.title = probs.length ? probs.join("；") : (llm.model || "");
}

function syncProvider() {
  const p = $("#cfg_provider").value;
  $("#grp_local").hidden = p !== "local";
  $("#grp_cloud").hidden = p !== "cloud";
}

function fillCfg(c) {
  S.cfg = c;
  $("#cfg_provider").value = c.provider || "local";
  $("#cfg_local_url").value = (c.local || {}).base_url || "";
  $("#cfg_local_model").value = (c.local || {}).model || "";
  $("#cfg_cloud_url").value = (c.cloud || {}).base_url || "";
  $("#cfg_cloud_model").value = (c.cloud || {}).model || "";
  const key = $("#cfg_cloud_key");
  key.value = "";
  key.placeholder = (c.cloud || {}).api_key_set
    ? `已保存 ${(c.cloud || {}).api_key_hint}，留空表示不修改`
    : "sk-…";
  $("#cfg_emb_url").value = (c.embedding || {}).base_url || "";
  $("#cfg_emb_model").value = (c.embedding || {}).model || "";
  syncProvider();
}

function readCfg() {
  const provider = $("#cfg_provider").value;
  return {
    provider,
    local: {
      base_url: $("#cfg_local_url").value.trim(),
      model: $("#cfg_local_model").value.trim(),
    },
    cloud: {
      base_url: $("#cfg_cloud_url").value.trim(),
      model: $("#cfg_cloud_model").value.trim(),
      // 空字符串 = 不修改服务端已存的 key
      api_key: $("#cfg_cloud_key").value.trim(),
    },
    embedding: {
      base_url: $("#cfg_emb_url").value.trim(),
      model: $("#cfg_emb_model").value.trim(),
    },
  };
}

function renderCfgTest(t) {
  const box = $("#cfg_test");
  if (!t) { box.innerHTML = ""; return; }
  const probs = t.problems || [];
  const line = (name, r) => {
    if (!r) return `<div class="testline"><span class="why">${name}：未测试</span></div>`;
    return r.ok
      ? `<div class="testline"><span class="ok">✓</span><span>${name}通了</span>
           <span class="why">${r.ms || 0}ms${r.dim ? " · " + r.dim + " 维" : ""}</span></div>`
      : `<div class="testline"><span class="no">✗</span><span>${name}不通</span></div>
         <div class="testline"><span class="why">${esc(r.error || "")}</span></div>`;
  };
  box.innerHTML = line("对话模型", t.chat) + line("向量模型", t.embed) +
    (probs.length ? `<div class="minote">${probs.map(esc).join("<br>")}</div>` : "");
}

// ---------------------------------------------------------------- 渲染：市场行情
// 只搜不投。这张表回答的是「哪个方向机会多、钱多」——判定层一次只看一条 JD，
// 回答不了这个问题。数字来自 data/market.json，页面上不重算。
function marketRank(title, rows, fmt) {
  if (!rows || !rows.length) return "";
  return `<div class="mrank"><b>${esc(title)}</b><br>${
    rows.slice(0, 3).map((x, i) => `${i + 1}. ${esc(x.position)} · ${fmt(x)}`).join("<br>")
  }</div>`;
}

function renderMarket(m) {
  m = m || {};
  const st = m.status || {};
  const body = $("#marketBody");
  const btn = $("#marketRefresh");
  const d = m.data || {};
  const running = st.state === "running";
  btn.disabled = running;
  btn.textContent = running ? "正在取数…" : "重新取数（约 2-3 分钟）";

  if (running) {
    body.innerHTML = `<div class="lead">正在按草稿里的方向逐个搜「岗位 × 城市」，
      约 2-3 分钟。<strong>只搜、不点卡、不投递</strong>。投递和取数会抢同一个浏览器，
      所以这期间请先别点「开始投递」。</div>`;
    $("#marketFoot").textContent = st.started_at ? `开始于 ${st.started_at.replace("T", " ")}` : "";
    return;
  }
  if (st.state === "error") {
    body.innerHTML = `<div class="minote">上次取数失败：${esc(st.error || "未知原因")}。
      可以直接重试；重试会重搜一遍，不覆盖失败原因之外的东西。</div>`;
  }
  if (!d.rows || !d.rows.length) {
    body.innerHTML += `<div class="lead">还没有行情数据。点下面的「重新取数」搜一遍，
      按当前草稿里的方向 × 城市逐个统计。</div>`;
    $("#marketFoot").textContent = "";
    return;
  }

  const rank = m.ranking || {};
  const pct = (x) => Math.round((x.ok_ratio || 0) * 100) + "%";
  const r3 = marketRank("达标密度最高（首页样本里过薪资门的比例）",
                       rank.employable, (x) => `${x.ok}/${x.n} · ${pct(x)}`);
  const i3 = marketRank("收入最高（薪资区间高位的中位数）",
                        rank.income, (x) => `${x.p50_high}K · ${x.n} 张`);
  const c3 = marketRank("两者兼顾（先卡密度 ≥ 40%，再按收入排）",
                        rank.recommended,
                        (x) => `${x.p50_high}K · ${pct(x)} · 优先 ${esc(x.best_city)}`);

  const rows = (d.rows || []).map((r) => {
    const hi = (r.ok_ratio || 0) >= 0.8 ? "hi" : ((r.ok_ratio || 0) < 0.5 ? "lo" : "");
    const med = r.p50_high === null || r.p50_high === undefined
      ? "—" : `${r.p50_high}K`;
    return `<tr><td>${esc(r.position)}</td><td>${esc(r.city)}</td>
      <td>${r.n}</td><td>${r.parsed}</td><td>${r.ok}</td>
      <td class="${hi}">${pct(r)}</td><td${hi ? ' class="' + hi + '"' : ""}>${esc(med)}</td>
      <td>${r.under_floor}</td><td>${r.over_cap}</td></tr>`;
  }).join("");

  body.innerHTML = `
    <div class="lead">${esc(m.brief || "")}</div>
    <div class="mgrp">${r3}${i3}${c3}</div>
    <div class="lead">按方向 × 城市拆开看。
      <strong>过门</strong>用的是判定层同一条薪资规则：城市底线看区间上限；
      定位上限（${d.cap === null || d.cap === undefined ? "未设" : esc(d.cap) + "K"}）
      两个方向都管——区间下限已超上限，或天花板超
      ${d.cap_ceiling ? esc(Math.round(d.cap_ceiling * 10) / 10) + "K" : "上限的 1.5 倍"} 的，都算超上限。</div>
    <table class="mtable"><thead><tr>
      <th>方向</th><th>城市</th><th>首页张</th><th>可解析</th><th>过门</th>
      <th>过门率</th><th>高位中位</th><th>低于地板</th><th>超上限</th>
    </tr></thead><tbody>${rows}</tbody></table>
    <div class="minote">${esc(m.note || "")}
      元/天、年薪、面议的岗位不参与月薪比较，既不算达标也不算不达标。</div>`;
  $("#marketFoot").textContent = d.ts ? `取于 ${String(d.ts).replace("T", " ")}` : "";
}

async function openMarket() {
  $("#marketModal").hidden = false;
  renderMarket((S.state && S.state.market) || {});
  try {
    renderMarket((await api("/api/market")).market);
  } catch (e) { toast("读不到行情：" + e.message); }
}

function closeMarket() { $("#marketModal").hidden = true; }

async function refreshMarket() {
  const btn = $("#marketRefresh");
  btn.disabled = true;
  btn.textContent = "正在启动…";
  try {
    const d = await api("/api/market/refresh", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}"
    });
    renderMarket(d.market);
    // 取数 2-3 分钟，页面轮询状态；不阻塞别的操作。
    let ticks = 0;
    const poll = setInterval(async () => {
      try {
        const r = (await api("/api/market")).market;
        renderMarket(r);
        if (r.status && r.status.state !== "running") {
          clearInterval(poll);
          toast(r.status.state === "done" ? "行情取好了" : ("取数失败：" + (r.status.error || "")));
          if (S.state) S.state.market = r;
        }
      } catch { clearInterval(poll); }
      if (++ticks > 150) clearInterval(poll);   // 最多等 7.5 分钟，别无限转
    }, 3000);
  } catch (e) {
    btn.disabled = false;
    btn.textContent = "重新取数（约 2-3 分钟）";
    toast(e.message);
  }
}

async function openCfg() {
  $("#cfgModal").hidden = false;
  // 先显示上次的结论，别让人对着空面板猜"到底通没通"
  const llm = (S.state || {}).llm || {};
  renderCfgTest(llm.checked === null ? null
    : { chat: llm.chat, embed: llm.embed, problems: llm.problems || [], ok: llm.ok });
  try {
    const d = await api("/api/config");
    fillCfg(d.config);
  } catch (e) { toast("读不到配置：" + e.message); }
}

function closeCfg() { $("#cfgModal").hidden = true; }

async function saveCfg(test) {
  const btn = test ? $("#cfgTest") : $("#cfgSave");
  const old = btn.textContent;
  btn.disabled = true;
  if (test) btn.textContent = "测试中，模型加载可能要 1-2 分钟…";
  try {
    const payload = readCfg();
    payload.test = !!test;
    const d = await api("/api/config", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    fillCfg(d.config);
    renderCfgTest(d.test);
    if (test) {
      toast(d.test.ok ? "配好了，两项都通" : "保存了，但还有没通的项目");
    } else {
      toast("已保存");
    }
    const st = await api("/api/state");
    S.state = st.state;
    renderLlm(st.state.llm);
  } catch (e) {
    toast("保存失败：" + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = old;
  }
}

// ---------------------------------------------------------------- 主流程
function renderAll(state) {
  S.state = state;
  renderResume(state.resume);
  renderRoles(state.resume.roles);
  renderMemory(state.goal.memory);
  renderGoal(state);
  renderMarket(state.market);
  renderChat(state.chat);
  renderRun(state);
  renderLlm(state.llm);
  renderApplied(state.applied);
  renderDedupe(state.dedupe);
}

async function load() {
  try {
    const d = await api("/api/state");
    renderAll(d.state);
    // 第一次进来没测过模型，直接把设置摆出来。这一步不配好后面全是「没反应」，
    // 与其让人去猜，不如先让他填完再开始。
    const llm = d.state.llm || {};
    if (llm.checked === null && !localStorage.getItem("cfgPrompted")) {
      localStorage.setItem("cfgPrompted", "1");
      openCfg();
    }
    schedule();
  } catch (e) {
    toast("读不到状态：" + e.message);
  }
}

function schedule() {
  clearTimeout(S.timer);
  const run = (S.state && S.state.run) || {};
  const busy = run.state === "running" || run.state === "pausing";
  S.timer = setTimeout(async () => {
    try {
      const d = await api("/api/run");
      const before = (S.state.run || {}).state;
      S.state.run = d.run;
      S.state.log = d.log;
      renderRun(S.state);
      // 跑完/停下时补一次全量：右栏要出现新投的岗位
      if (before !== d.run.state) {
        const full = await api("/api/state");
        renderAll(full.state);
      }
    } catch (e) { /* 轮询失败不打扰用户 */ }
    schedule();
  }, busy ? 2500 : 12000);
}

async function send() {
  const box = $("#msg");
  const text = box.value.trim();
  if (!text || S.busy) return;
  S.busy = true;
  box.value = "";
  box.style.height = "auto";
  $("#send").disabled = true;

  const chat = $("#chat");
  if (chat.querySelector(".empty")) chat.innerHTML = "";
  chat.insertAdjacentHTML("beforeend",
    `<div class="msg u"><div class="bubble">${esc(text)}</div></div>
     <div class="typing" id="typing">正在想…</div>`);
  chat.scrollTop = chat.scrollHeight;

  try {
    const d = await api("/api/chat", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
    });
    renderAll(d.state);
    if (d.changed) toast("目标草稿更新了，确认后才生效");
    else if (d.note) toast("和现有目标一致，没有改动");
    if (d.error) toast("模型没接上，消息已记下");
  } catch (e) {
    const t = $("#typing");
    if (t) t.remove();
    chat.insertAdjacentHTML("beforeend",
      `<div class="msg a"><div class="bubble">发不出去：${esc(e.message)}</div></div>`);
    toast("发送失败");
  } finally {
    S.busy = false;
    $("#send").disabled = false;
    box.focus();
  }
}

async function runAction(action) {
  const limit = Number($("#limit").value) || 10;
  const launched = action === "start" && !((S.state || {}).browser || {}).alive;
  try {
    if (launched) toast("正在拉起 BOSS 浏览器，首次约 10 秒…");
    const d = await api("/api/run", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, limit }),
    });
    S.state.run = d.run;
    S.state.log = d.log;
    if (d.browser) S.state.browser = d.browser;
    renderRun(S.state);
    schedule();
    if (action === "start" || action === "resume") toast("已开始，浏览器会自动操作");
    if (action === "pause") toast("已发暂停，这一条投完就停");
  } catch (e) {
    toast("操作失败：" + e.message);
    load();   // 失败后重新读一次状态，把浏览器是否连上刷对
  }
}

async function launchBrowser() {
  const chip = $("#browserChip");
  chip.textContent = "启动中…";
  chip.disabled = true;
  try {
    const d = await api("/api/browser/launch", { method: "POST" });
    await load();
    toast("BOSS 浏览器已启动，登录后回来点开始投递");
  } catch (e) {
    toast("启动失败：" + e.message);
    await load();
  } finally {
    chip.disabled = false;
  }
}

async function derive() {
  try {
    toast("正在读简历…");
    const d = await api("/api/resume/derive", { method: "POST" });
    renderResume(d.resume);
    renderRoles(d.resume.roles);
    toast("识别完了");
  } catch (e) { toast("识别失败：" + e.message); }
}

async function upload(file) {
  if (!file) return;
  const ok = /\.(pdf|docx|md|txt)$/i.test(file.name);
  if (!ok) { toast("只支持 PDF / DOCX / MD"); return; }
  $("#drop").innerHTML = `<b>正在解析…</b><span>${esc(file.name)}</span>`;
  try {
    const d = await api("/api/resume", {
      method: "POST",
      headers: { "X-Filename": encodeURIComponent(file.name),
                 "Content-Type": "application/octet-stream" },
      body: file,
    });
    renderAll(d.state);
    toast(`解析完成 · 识别出 ${(d.resume.roles || []).length} 个方向`);
  } catch (e) {
    toast("上传失败：" + e.message);
  } finally {
    $("#drop").innerHTML = `<b>拖入简历</b><span>或点这里选择 · PDF / DOCX / MD</span>`;
  }
}

// ---------------------------------------------------------------- 绑定
$("#drop").onclick = () => $("#file").click();
$("#file").onchange = (e) => upload(e.target.files[0]);
["dragenter", "dragover"].forEach((ev) =>
  $("#drop").addEventListener(ev, (e) => { e.preventDefault(); $("#drop").classList.add("hot"); }));
["dragleave", "drop"].forEach((ev) =>
  $("#drop").addEventListener(ev, (e) => { e.preventDefault(); $("#drop").classList.remove("hot"); }));
$("#drop").addEventListener("drop", (e) => {
  const f = e.dataTransfer.files && e.dataTransfer.files[0];
  upload(f);
});

$("#send").onclick = send;
$("#msg").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
});
$("#msg").addEventListener("input", (e) => {
  const t = e.target;
  t.style.height = "auto";
  t.style.height = Math.min(t.scrollHeight, 120) + "px";
});

$("#start").onclick = () => {
  const st = (S.state.run || {}).state;
  const g = (S.state.goal || {}).confirmed || {};
  // 模型没配好就开跑，结果是每条都"保守跳过"，白等十几分钟。
  const llm = (S.state || {}).llm || {};
  if ((llm.problems || []).length) {
    toast("模型 API 没配好，先设置");
    openCfg();
    return;
  }
  if (llm.checked === false) {
    if (!confirm("上次测试模型没通，现在开始大概率一条也投不出去。\n\n点「确定」仍然开始，点「取消」先去检查设置。")) {
      openCfg();
      return;
    }
  }
  if (st !== "paused") {
    const who = (g.roles || []).join("、") || "（未设岗位）";
    const sp = (S.state || {}).search || {};
    // 把「去 BOSS 搜什么」也写进确认框：这是它真实要做的动作，
    // 只写目标不写怎么搜，用户点完还是不知道它要干嘛。
    const searchLine = sp.keyword
      ? `\n在 BOSS 搜索「${sp.keyword}」，依次切到 ${(sp.cities || []).join(" → ") || "当前城市"}`
      : `\n（没有搜索词，会在当前列表里挑）`;
    const ok = confirm(
      `按这个目标真实投递：${who}\n` +
      ((g.positions || []).map((p) => `${p.name}：${bandText(p)}`).join("\n") || "城市 不限") +
      `\n` +
      searchLine + `\n\n会在浏览器里真的点「立即沟通」。继续？` +
      // 第一句话是 BOSS 平台默认语，我们不改它。这件事必须在这里说一次：
      // 投出去的第一句决定回不回，而用户以为"工具会写"，从来没人去设置。
      `\n\n提醒：第一句话用的是 BOSS 平台的默认问候语。想改成自己的，` +
      `先在 BOSS「我的 → 设置 → 打招呼语」里设好，再回来开跑。`);
    if (!ok) return;
  }
  runAction(st === "paused" ? "resume" : "start");
};
$("#pause").onclick = () => runAction("pause");
$("#browserChip").onclick = () => {
  if ((S.state.browser || {}).alive) { toast("BOSS 页面已连上，就是那个 Chrome 窗口"); return; }
  launchBrowser();
};
$("#watchChip").onclick = async () => {
  const cur = ((S.state || {}).watch || {}).on !== false;
  try {
    const d = await api("/api/watch", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ on: !cur }),
    });
    toast(d.watch.on ? "后台盯消息已开：每 10 分钟看一次角标"
                     : "后台盯消息已关：不会再读角标、也不会动浏览器");
    await load();
  } catch (e) { toast("切换失败：" + e.message); }
};

$("#settings").onclick = openCfg;
$("#llmChip").onclick = openCfg;

// ---------------------------------------------------------------- 回复干跑
// 这一整块只读不写：不发消息、不发简历、不给联系方式。
// 唯一的副作用是点开会话（未读变已读），所以在面板顶部明写。
const VMARK = { answer: "可以回", refuse: "只收尾", defer: "你来回", skip: "不用回" };
const VWHY = {
  answer: "有依据、不越界，草稿可以直接用",
  refuse: "能回一句体面话，但不答实质（薪资/到岗/拒绝）",
  defer: "这句话该你自己说（发简历、约时间、合同、联系方式）",
  skip: "对方只是客套，硬回一句反而像机器人",
};

function replyRow(it) {
  const s = it.session || {};
  const v = it.verdict || "defer";
  const checks = (it.checks || []).join(" · ");
  const ev = (it.evidence || []).length ? `依据 ${(it.evidence || []).join("、")}` : "";
  return `<div class="rrow" data-v="${esc(v)}">
    <div class="rtop">
      <span class="vtag">${esc(VMARK[v] || v)}</span>
      <span class="who">${esc(s.hr || "?")}</span>
      <span style="color:#94a3b8">${esc(s.company || "")}</span>
      <span class="when">${esc(s.time || "")}</span>
    </div>
    ${it.msg ? `<div class="q">${esc(it.msg)}</div>` : ""}
    ${it.draft ? `<div class="a"><b>想回：</b>${esc(it.draft)}</div>` : ""}
    <div class="w">${esc(VWHY[v] || "")}${it.why ? " · " + esc(it.why) : ""}</div>
    ${ev || checks ? `<div class="tags">${esc([ev, checks].filter(Boolean).join("  |  "))}</div>` : ""}
  </div>`;
}

function renderReplies(d) {
  const body = $("#replyBody");
  const items = d.items || [];
  if (!d.ok && !items.length) {
    body.innerHTML = `<div class="minote">没读成：${esc(d.error || "未知原因")}<br>
      多半是浏览器里的「消息」页没打开。点右上角「消息」进去一次，再回来点「重新读一遍」。</div>`;
    $("#replyFoot").textContent = "";
    return;
  }
  const cnt = { answer: 0, refuse: 0, defer: 0, skip: 0 };
  items.forEach((i) => { cnt[i.verdict] = (cnt[i.verdict] || 0) + 1; });
  body.innerHTML = `
    <div class="lead">下面每一条都是<strong>草稿</strong>，一句都没发出去，也不会自动发。
      读的过程会点开会话，所以未读会变成已读；读前会把整个会话列表滚一遍，约 1 分钟。</div>
    <div class="lead">共 <strong>${d.total_sessions || 0}</strong> 个会话，
      <strong>${d.answered || 0}</strong> 个是 HR 最后发言
      （回复率 ${d.rate ?? "?"}%）。这次判断了 ${items.length} 条：
      能回 ${cnt.answer}、只收尾 ${cnt.refuse}、要你来回 ${cnt.defer}、不用回 ${cnt.skip}。</div>
    ${items.map(replyRow).join("") || `<div class="lead">还没有 HR 回你，没有可处理的。</div>`}`;
  $("#replyFoot").textContent = d.at ? `读于 ${d.at.replace("T", " ")}` : "";
}

async function openReplies(refresh) {
  $("#replyModal").hidden = false;
  $("#replyBody").innerHTML = `<div class="lead">${refresh
    ? "正在读会话、跑判断……本地模型每条要几秒到十几秒，别关这个窗口。"
    : "读上次的结果……"}</div>`;
  $("#replyScan").disabled = true;
  try {
    const d = refresh
      ? await api(`/api/reply/scan?limit=${$("#replyLimit").value}`)
      : await api("/api/reply/scan?cached=1");
    renderReplies(d);
    if (!refresh && !(d.items || []).length) {          // 第一次进来直接扫
      $("#replyScan").disabled = false;
      return openReplies(true);
    }
  } catch (e) {
    renderReplies({ ok: false, error: e.message });
  } finally {
    $("#replyScan").disabled = false;
  }
}

function closeReplies() { $("#replyModal").hidden = true; }

$("#replies").onclick = () => openReplies(false);
$("#marketBtn").onclick = openMarket;
$("#marketClose").onclick = closeMarket;
$("#marketRefresh").onclick = refreshMarket;
$("#marketModal").addEventListener("click", (e) => {
  if (e.target.id === "marketModal") closeMarket();
});
$("#replyScan").onclick = () => openReplies(true);
$("#replyClose").onclick = closeReplies;
$("#replyModal").addEventListener("click", (e) => {
  if (e.target.id === "replyModal") closeReplies();
});

$("#cfgClose").onclick = closeCfg;
$("#cfg_provider").onchange = syncProvider;
$("#cfgSave").onclick = () => saveCfg(false);
$("#cfgTest").onclick = () => saveCfg(true);
$("#cfgModal").addEventListener("click", (e) => {
  if (e.target.id === "cfgModal") closeCfg();
});
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (!$("#cfgModal").hidden) closeCfg();
  if (!$("#replyModal").hidden) closeReplies();
  if (!$("#marketModal").hidden) closeMarket();
});

$("#resetChat").onclick = async () => {  if (!confirm("重开对话会清掉会话记忆（长期记忆里的结论保留），确定？")) return;
  try {
    await api("/api/session/reset", { method: "POST" });
    await load();
    toast("对话已清空");
  } catch (e) { toast(e.message); }
};

load();
