/* 大o狗分发版 —— 原生 JS，无构建 */
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];

let STATE = { groups: [], accounts: [], assets: [], tasks: [], worker: false };
let selectedAccounts = new Set();
let selectedAssets = []; // T7：多选，保持点选顺序（一对一按这个顺序配账号）
let loginPoll = {};

async function api(path, opts = {}) {
  const r = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!r.ok) throw new Error(await r.text());
  return r.json();
}

// 报错只显示原因，不把 {"detail": …} 整段给用户看
function errText(e) {
  const m = String((e && e.message) || e);
  try { const d = JSON.parse(m).detail; return typeof d === "string" ? d : "填写的内容不对"; } catch {}
  return /Failed to fetch|NetworkError/i.test(m) ? "软件后台没有响应，请关掉重新打开" : m;
}
// 点一次只做一次：没做完之前按钮不能再点
const once = (sel, fn) => { const b = $(sel); b.onclick = async () => {
  if (b.dataset.busy) return;
  b.dataset.busy = "1"; b.disabled = true;
  try { await fn(); } catch (e) { toast(errText(e)); } finally { delete b.dataset.busy; b.disabled = false; }
}; };

let down = false;
let lastState = "", drawnAt = 0;
let wasOn = false, stopping = false; // 队列刚才开着没有；是不是用户自己点的停止
async function load(idle) { // idle = 定时来看一眼：内容没变就不重画，省电脑（每分钟仍重画一次，更新「几小时后过期」这类字）
  let text;
  try {
    const r = await fetch("/api/state");
    text = await r.text();
    if (!r.ok) throw new Error(text);
    if (idle === true && !down && text === lastState && Date.now() - drawnAt < 60000) return;
    STATE = JSON.parse(text);
  } catch (e) {
    if (!down) { down = true; $("#banners").innerHTML = `<div class="banner warn">软件后台没有响应，界面上的内容可能是旧的。请关掉窗口重新打开。</div>`; }
    return;
  }
  down = false; nextAt = STATE.next_at || 0; lastState = text; drawnAt = Date.now();
  renderAccounts();
  renderAccPick();
  renderAccDetail();
  renderAccTable();
  renderTabs();
  renderAssets();
  renderRun();
  renderTasks();
  renderHome();
  renderProxies();
  renderScope();
  renderWorksAccount();
  renderDsAccounts();
  renderMonitorBadge();
  paintQueue();
  $("#workerBadge").classList.toggle("on", !!STATE.worker);
  $("#btnWorker").textContent = STATE.worker ? "停止队列" : "启动队列";
  $("#btnWorker").hidden = !STATE.worker && !STATE.tasks.some((t) => t.state === "queued"); // 没有要发的就不用管队列
  if (wasOn && !STATE.worker && !stopping) toast("都处理完了，队列已自动停下");
  wasOn = !!STATE.worker;
  fillGroupSelect();
  renderBanners();
  renderMore();
}

/* ---------- 账号（T10：账号管理页左栏 = 列表，点一下看详情；发布页单独用「选择账号」挑） ---------- */
let focusAccount = null;           // 账号管理页当前查看的账号
const collapsedGroups = new Set(); // 折叠的分组（"null" = 未分组）
const SCAN_LABEL = { opening: "正在打开浏览器…", running: "正在打开浏览器…", waiting_scan: "等待扫码…", reading_profile: "正在读取资料…" };
function accStatus(a) {
  const job = a.login_job || "idle";
  const scanning = LOGIN_RUNNING.has(job);
  const open = a.open_job === "opening" || a.open_job === "open";
  const cls = a.status === "busy" || scanning || open ? "busy" : a.login_state === "ok" ? "ok" : a.login_state === "expired" ? "expired" : "";
  const label = scanning ? SCAN_LABEL[job] : open ? (a.open_job === "opening" ? "正在打开后台" : "后台开着")
    : a.login_state === "ok" ? "已登录" : a.login_state === "expired" ? "需重扫" : "未登录";
  const err = job.startsWith("error") ? job.replace(/^error:\s*/, "")
    : (a.open_job || "").startsWith("error") ? "打开后台：" + a.open_job.replace(/^error:\s*/, "") : "";
  return { job, scanning, open, cls, label, err };
}
// T11：登录时长。视频号助手登录有时效（界面提示约 24 小时，未实测确认），到点前提醒
function loginAge(a) {
  if (!a.login_at || a.login_state !== "ok" || !isSph(a)) return null; // 24 小时说的是视频号
  const t = new Date(a.login_at.replace(" ", "T"));
  if (isNaN(t)) return null;
  const h = (Date.now() - t) / 3600000;
  const ttl = (ENV && ENV.login_ttl_hours) || 24;
  return { h, left: ttl - h, ttl, warn: ttl - h < 4 };
}
function fmtAge(a) {
  const g = loginAge(a);
  if (!g) return "";
  const left = g.left > 0 ? `约 ${g.left < 1 ? "不到 1" : Math.floor(g.left)} 小时后可能需重扫` : `已超过 ${g.ttl} 小时，随时可能需重扫`;
  return `已登录 ${g.h < 1 ? "不到 1" : Math.floor(g.h)} 小时 · ${left}`;
}
const canUse = (a) => a.login_state === "ok";
const hasWorks = (a) => (platOf(a).supports || []).includes("works");
const platOf = (a) => (STATE.platforms || []).find((p) => p.code === (a.platform || "sph")) || { code: "sph", name: "视频号", supports: ["works"] };
const isSph = (a) => platOf(a).code === "sph";
const fmtNum = (n) => (n == null ? "—" : n >= 10000 ? (n / 10000).toFixed(n >= 100000 ? 0 : 1) + " 万" : String(n));
const accLabel = (a) => a.nickname + (a.sph_name && a.sph_name !== a.nickname ? `（${a.sph_name}）` : "");
// 平台图标：取自各平台官网和应用商店，存在本机 web/platforms，不联网加载
const PLAT_ICON = { sph: "sph.svg", douyin: "douyin.png", kuaishou: "kuaishou.png", xiaohongshu: "xiaohongshu.png", bilibili: "bilibili.svg", weibo: "weibo.svg" };
const platIcon = (code, cls = "pi") => PLAT_ICON[code] ? `<img class="${cls}" src="/static/platforms/${PLAT_ICON[code]}" alt="" />` : "";
const platTag = (a) => `<span class="ptag">${platIcon(platOf(a).code)}${esc(platOf(a).name)}</span>`;
const avatarHtml = (a, cls) => `<div class="avwrap">${avatarBody(a, cls)}${platIcon(platOf(a).code, "pbadge")}</div>`;
function avatarBody(a, cls = "avatar") {
  const ch = esc([...(a.sph_name || a.nickname || "?")][0]); // 按字取，表情不会被切成半个
  return a.avatar_url
    ? `<div class="${cls}"><img src="${esc(a.avatar_url)}" referrerpolicy="no-referrer" alt="" data-ch="${ch}" onerror="this.parentNode.textContent=this.dataset.ch" /></div>`
    : `<div class="${cls}">${ch}</div>`;
}
async function apiTry(path, opts, okMsg) {
  try {
    const r = await api(path, opts);
    if (okMsg || r.hint) toast(r.hint || okMsg);
    return r;
  } catch (e) {
    toast(errText(e));
    return null;
  }
}
function groupsWithAccounts(filter) {
  return [{ id: null, name: "未分组" }, ...STATE.groups]
    .map((g) => ({ g, list: STATE.accounts.filter((a) => (a.group_id ?? null) === (g.id ?? null) && (!filter || filter(a))) }))
    .filter((x) => x.list.length);
}
function renderAccounts() {
  const q = ($("#q").value || "").trim().toLowerCase();
  const box = $("#accountList");
  box.innerHTML = "";
  if (focusAccount && !STATE.accounts.some((a) => a.id === focusAccount)) focusAccount = null;
  if (!focusAccount && STATE.accounts.length) focusAccount = STATE.accounts[0].id;
  const hit = (a) => !q || [a.nickname, a.sph_name, a.sph_id, a.note].some((s) => (s || "").toLowerCase().includes(q));
  groupsWithAccounts(hit).forEach(({ g, list }) => {
    const key = String(g.id);
    const closed = collapsedGroups.has(key) && !q;
    const head = document.createElement("div");
    head.className = "group";
    head.innerHTML = `<span>${closed ? "▸" : "▾"} ${esc(g.name)} (${list.length})</span>`;
    head.onclick = () => { closed ? collapsedGroups.delete(key) : collapsedGroups.add(key); renderAccounts(); };
    head.dataset.ctxGroup = g.id ?? "";
    box.appendChild(head);
    if (closed) return;
    list.forEach((a) => {
      const st = accStatus(a);
      const el = document.createElement("div");
      el.dataset.ctxAcc = a.id;
      el.className = "acc" + (focusAccount === a.id ? " sel" : "");
      el.innerHTML = `
        <div class="dot ${st.cls}"></div>
        ${avatarHtml(a, "avatar sm")}
        <div class="meta">
          <div class="name" title="${esc(accLabel(a))}">${esc(accLabel(a))}</div>
          <div class="sub2"${st.err ? ` title="${esc(st.err)}"` : ""}>${platOf(a).name} · ${st.label}${a.status === "busy" ? " · 执行中" : ""}${st.err ? " · 上次扫码出错" : ""}</div>
        </div>
        <button class="mini" title="扫码登录">⟳</button>`;
      el.onclick = (ev) => {
        if (ev.target.classList.contains("mini")) return;
        openTab(a.id);
      };
      el.querySelector(".mini").onclick = async (ev) => {
        ev.stopPropagation();
        await startLogin(a.id);
      };
      box.appendChild(el);
    });
  });
  if (!STATE.accounts.length) box.innerHTML = `<div class="hint" style="padding:10px">还没有账号，点上面「添加账号」</div>`;
  else if (!box.children.length) box.innerHTML = `<div class="hint" style="padding:10px">没有匹配「${esc(q)}」的账号</div>`;
}
/* 账号管理右边的标签页：第一个是账号资料，其余每个是一个账号的平台后台（真实浏览器窗口，由 dock.py 放到 #backView 的位置） */
let backTab = null;            // 正在看哪个账号的后台；null = 账号资料
const failTabs = new Map();    // 没打开的账号 → 原因
async function openTab(id) {
  focusAccount = backTab = id;
  failTabs.delete(id);
  go("accounts");
  const a = STATE.accounts.find((x) => x.id === id);
  if (!a) return;
  if (a.backend?.task) { backTab = null; return go("publish", "run"); } // 正在发视频，页面在「正在发布」里
  if (accStatus(a).open) return renderTabs();
  a.open_job = "opening";
  renderTabs();
  try { await api(`/api/accounts/${id}/open`, { method: "POST" }); }
  catch (e) { a.open_job = ""; failTabs.set(id, errText(e)); }
  load();
}
function showInfo(id) { if (id) focusAccount = id; backTab = null; go("accounts"); renderAccounts(); renderAccDetail(); renderAccTable(); renderTabs(); }
async function closeTab(id) {
  failTabs.delete(id);
  if (backTab === id) backTab = null;
  renderTabs();
  const a = STATE.accounts.find((x) => x.id === id);
  if (a && accStatus(a).open) await apiTry(`/api/accounts/${id}/close`, { method: "POST" });
  load();
  setTimeout(load, 1500);
}
function renderTabs() {
  const list = STATE.accounts.filter((a) => accStatus(a).open || failTabs.has(a.id) || (a.open_job || "").startsWith("error") && a.id === backTab);
  if (backTab && !list.some((a) => a.id === backTab)) backTab = null; // 后台被关掉了
  $("#accTabs").innerHTML = `<button class="tab${backTab ? "" : " on"}" data-tab="">账号资料</button>` + list.map((a) =>
    `<span class="tab${a.id === backTab ? " on" : ""}" data-tab="${a.id}" title="${esc(platOf(a).name)} · ${esc(accLabel(a))}"><i class="dot ${a.login_state === "ok" ? "ok" : "expired"}"></i>${platIcon(platOf(a).code)}<b>${esc(a.nickname)}</b><button class="x" title="关闭">×</button></span>`).join("");
  $$("#accTabs .tab").forEach((t) => (t.onclick = (e) => {
    const id = Number(t.dataset.tab);
    if (e.target.classList.contains("x")) return closeTab(id);
    if (!id) return showInfo();
    focusAccount = backTab = id; renderAccounts(); renderTabs();
  }));
  $("#backWrap").hidden = !backTab; $("#accInfo").hidden = !!backTab;
  const a = list.find((x) => x.id === backTab);
  if (a) {
    const st = accStatus(a), bad = failTabs.get(a.id) || (st.open ? "" : st.err);
    const wait = STATE.tasks.filter((t) => t.account_id === a.id && t.state === "queued").length;
    $("#backUrl").textContent = a.backend?.url || "";
    $("#backMsg").innerHTML = bad ? `没有打开：${esc(bad)}<br><button class="btn sm" id="backRetry">再试一次</button>`
      : a.backend && !a.backend.docked ? "这个账号的后台开在单独的窗口里，用完关掉那个窗口就行" : a.backend ? "" : `正在打开${esc(platOf(a).name)}后台…`;
    if (bad) $("#backRetry").onclick = () => openTab(a.id);
    $("#backWarn")?.remove();
    if (wait && STATE.worker) $("#backUrl").insertAdjacentHTML("afterend", `<span class="hint warn" id="backWarn">有 ${wait} 条任务在等这个账号，关掉这个标签页才会开始发</span>`);
  }
  placeBack();
}
$$("[data-nav]").forEach((b) => (b.onclick = async () => { if (backTab) { await apiTry(`/api/accounts/${backTab}/nav`, { method: "POST", body: JSON.stringify({ act: b.dataset.nav }) }); load(); } }));
// 把浏览器窗口放到 #backView 的位置。它盖在页面上面，所以有弹窗、菜单压到它时先藏起来
let placed = "";
function placeBack() {
  const run = onRun(), a = run ? runAcc() : STATE.accounts.find((x) => x.id === backTab), r = $(run ? "#runView" : "#backView").getBoundingClientRect();
  const over = $$(".modal.show, #ctxMenu:not([hidden])").some((m) => { const q = m.getBoundingClientRect(); return q.right > r.left && q.left < r.right && q.bottom > r.top && q.top < r.bottom; });
  const show = a?.backend?.docked && r.width > 50 && !over, k = devicePixelRatio;
  const at = show ? [a.id, ...[r.left, r.top, r.width, r.height].map((v) => Math.round(v * k))] : [null];
  if (at.join() === placed || !window.pywebview?.api?.place) return;
  placed = at.join();
  document.body.classList.toggle("docked", !!show);
  window.pywebview.api.place(...at);
}
setInterval(placeBack, 120);
window.addEventListener("resize", placeBack);
let detailSig = "";
function renderAccDetail() {
  const box = $("#accDetail");
  const a = STATE.accounts.find((x) => x.id === focusAccount);
  // 每 4 秒刷新一次：数据没变就不重画；正在改备注 / 下拉时也不重画，免得打断输入
  const plat = a && platOf(a);
  const sig = JSON.stringify([a, STATE.groups, STATE.proxies, ENV && ENV.login_ttl_hours]);
  if (sig === detailSig || box.contains(document.activeElement) && document.activeElement !== document.body
      && ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) return;
  detailSig = sig;
  if (!a) { box.innerHTML = `<div class="hint">左边选一个账号查看详情</div>`; return; }
  const st = accStatus(a);
  const age = fmtAge(a);
  const warn = loginAge(a)?.warn;
  const opt = (list, cur, none) => `<option value="">${none}</option>` + list.map((x) =>
    `<option value="${x.id}"${x.id === cur ? " selected" : ""}>${esc(x.name || x.label)}</option>`).join("");
  box.innerHTML = `
    <div class="detail">
      ${avatarHtml(a)}
      <div style="flex:1;min-width:0">
        <div class="card-title" style="margin-bottom:6px">${esc(a.nickname)}
          <button class="btn ghost sm" id="btnRename" title="改本地显示名">改名</button>
          <span class="state ${st.cls}">${st.label}</span></div>
        <div class="kv">
          <span class="k">平台</span><span>${platTag(a)}</span>
          ${isSph(a) ? `<span class="k">视频号名称</span><span>${esc(a.sph_name || "") || '<span class="hint">未识别</span>'}</span>
          <span class="k">视频号 ID</span><span>${esc(a.sph_id || "") || '<span class="hint">未识别</span>'}</span>
          <span class="k">关注者 / 视频</span><span>${fmtNum(a.fans)} / ${fmtNum(a.works)}
            <span class="hint">${a.profile_at ? `（读取于 ${esc(a.profile_at)}）` : "（扫码登录或打开后台时自动读取）"}</span></span>` : ""}
          <span class="k">登录</span><span${warn ? ' class="warn"' : ""}>${a.login_at ? `${esc(a.login_at)} 扫码` : "没有扫码记录"}${age ? ` · ${age}` : ""}</span>
          <span class="k">上次检查</span><span>${esc(a.last_check_at || "从未")}</span>
          <span class="k">分组</span><span><select id="dGroup">${opt(STATE.groups, a.group_id, "未分组")}</select></span>
          <span class="k">代理</span><span><select id="dProxy">${opt(STATE.proxies || [], a.proxy_id, "不使用（直连）")}</select>
            <a href="#" class="hint" data-go="settings/proxy">管理代理</a></span>
          <span class="k">备注</span><span class="note-row"><input id="dNote" maxlength="200" placeholder="只自己看，可用于搜索" value="${esc(a.note || "")}" />
            <button class="btn sm" id="btnSaveNote">保存</button></span>
          ${st.err ? `<span class="k">出错</span><span class="err">${esc(st.err)}</span>` : ""}
        </div>
      </div>
      <div class="detail-btns">
        <button class="btn primary sm" id="btnDetailLogin">${a.login_state === "ok" ? "重新扫码" : "扫码登录"}</button>
        ${st.open ? `<button class="btn sm" id="btnCloseBackend">关闭后台</button>`
          : `<button class="btn sm" id="btnOpenBackend" title="像网页登录一样，看账号情况和发过的视频">打开后台</button>`}
      </div>
    </div>`;
  const patch = (body, msg) => apiTry(`/api/accounts/${a.id}`, { method: "PATCH", body: JSON.stringify(body) }, msg).then(load);
  $("#btnDetailLogin").onclick = () => startLogin(a.id);
  $("#dGroup").onchange = (e) => patch({ group_id: e.target.value ? Number(e.target.value) : null }, "分组已改");
  $("#dProxy").onchange = (e) => patch({ proxy_id: e.target.value ? Number(e.target.value) : null });
  $("#btnSaveNote").onclick = () => patch({ note: $("#dNote").value }, "备注已保存");
  $("#dNote").onkeydown = (e) => { if (e.key === "Enter") $("#btnSaveNote").click(); };
  $("#btnRename").onclick = () => renameAccount(a.id);
  if (st.open) $("#btnCloseBackend").onclick = () => closeTab(a.id);
  else $("#btnOpenBackend").onclick = () => openTab(a.id);
}
function renderAccTable() {
  const tb = $("#accTable");
  tb.innerHTML = STATE.accounts.map((a) => {
    const st = accStatus(a);
    const g = loginAge(a);
    return `<tr class="${a.id === focusAccount ? "cur" : ""}" data-ctx-acc="${a.id}">
      <td>${platTag(a)}</td><td><span class="dot ${st.cls}"></span> ${esc(accLabel(a))}</td><td>${esc(a.sph_id || "—")}</td>
      <td>${fmtNum(a.fans)}</td><td>${fmtNum(a.works)}</td><td>${esc(a.group_name || "未分组")}</td>
      <td><span class="state ${st.cls}">${st.label}</span></td>
      <td${g && g.warn ? ' class="warn"' : ""} title="${esc(fmtAge(a))}">${esc(a.login_at || "-")}</td>
      <td>${a.status === "busy" ? "执行中" : "空闲"}</td>
      <td><button class="btn sm" data-login="${a.id}">扫码</button></td></tr>`;
  }).join("") || `<tr><td colspan="10" class="hint">还没有账号</td></tr>`;
  const ok = STATE.accounts.filter(canUse).length;
  $("#accTableHint").textContent = `共 ${STATE.accounts.length} 个，可以发布 ${ok} 个`;
  $$("[data-login]", tb).forEach((b) => (b.onclick = () => startLogin(Number(b.dataset.login))));
}
// 发布页：按分组列出账号，点选 = 要发的账号
function renderAccPick() {
  const box = $("#accPick");
  const ids = new Set(STATE.accounts.map((a) => a.id));
  [...selectedAccounts].forEach((id) => { if (!ids.has(id)) selectedAccounts.delete(id); });
  box.innerHTML = "";
  groupsWithAccounts().forEach(({ g, list }) => {
    list.forEach((a) => {
      const st = accStatus(a);
      const el = document.createElement("span");
      el.className = "chip" + (selectedAccounts.has(a.id) ? " on" : "");
      el.title = st.label;
      el.innerHTML = `<span class="dot ${st.cls}"></span>${platTag(a)} · ${esc(a.nickname)}<span class="g">${esc(g.name)}</span>`;
      el.onclick = () => {
        selectedAccounts.has(a.id) ? selectedAccounts.delete(a.id) : selectedAccounts.add(a.id);
        hidePlan();
        renderAccPick();
      };
      box.appendChild(el);
    });
  });
  if (!STATE.accounts.length) box.innerHTML = `<span class="hint">还没有账号，先去 <a href="#" data-go="accounts">账号管理</a> 添加并扫码</span>`;
  const bad = [...selectedAccounts].filter((id) => { const a = STATE.accounts.find((x) => x.id === id); return !a || !canUse(a); }).length;
  $("#accPickCount").textContent = selectedAccounts.size
    ? `已选 ${selectedAccounts.size} 个${bad ? `（其中 ${bad} 个未登录，执行时会失败）` : ""}` : "点选要发布的账号";
  renderOverrides(); renderOptions();
  if (window.renderSched) { renderSched(); renderVersions(); } // more.js 后加载
}
// 发布选项：只列出所选账号的平台有的
// 抖音 / 快手 / 小红书各自的选项：{ douyin: { ai, fit }, … }
const platOpts = () => Object.fromEntries($$("[data-optp]").map((g) => [g.dataset.optp, Object.fromEntries($$("[data-po]", g).map((c) => [c.dataset.po, c.checked]))]));
const setPlatOpts = (p) => $$("[data-optp]").forEach((g) => $$("[data-po]", g).forEach((c) => { const k = c.dataset.po; c.checked = !!((p.plat_opts?.[g.dataset.optp] || p)[k] ?? true); })); // 旧草稿三个平台共用一份；AI 声明和适配竖屏默认勾上
const pickedPlats = () => [...new Map(STATE.accounts.filter((a) => selectedAccounts.has(a.id)).map((a) => { const p = platOf(a); return [p.code, p]; })).values()];
function renderOptions() {
  originalDefault();
  const ps = pickedPlats(), sph = ps.some((p) => p.code === "sph"), other = ps.filter((p) => p.code !== "sph");
  $("#optNone").hidden = ps.length > 0; $("#optSph").hidden = !sph;
  $$("[data-optp]").forEach((g) => { g.hidden = !ps.some((p) => p.code === g.dataset.optp); });
  const on = [];
  if (sph) {
    [["#shortTitle", "短标题"], ["#collection", "合集"], ["#activity", "活动"], ["#location", "位置"], ["#comment", "首条评论"]]
      .forEach(([s, n]) => { if ($(s).value.trim() && !$(s).disabled) on.push(n); });
    if ($("#asDraft").checked) on.push("只存草稿");
  }
  if ($("#original").checked && ps.some((p) => (p.supports || []).includes("original"))) on.push("声明原创");
  $("#original2").checked = $("#original").checked;
  const po = platOpts(), names = (k) => ps.filter((p) => po[p.code]?.[k]).map((p) => p.name).join("、");
  if (names("ai")) on.push(`AI 声明（${names("ai")}）`);
  if (names("fit")) on.push(`适配竖屏（${names("fit")}）`);
  $("#optSum").textContent = !ps.length ? "先选账号" : (ps.map((p) => p.name).join("、") + " 的选项 · " + (on.length ? "已设：" + on.join("、") : "都没设") + " · 点开修改");
}
// 声明原创：视频号和小红书共用一个，记住上次的选择
$("#original2").onchange = () => { $("#original").checked = $("#original2").checked; };
let origAsked = false; // 没记过的，照最近一条任务当时的选择
function originalDefault() {
  if (origAsked || !STATE.tasks.length) return;
  origAsked = true;
  const v = localStorage.getItem("dagou.original");
  if (!$("#original").checked) $("#original").checked = v === null ? !!STATE.tasks[0].original : v === "1";
}
["#original", "#original2"].forEach((s) => $(s).addEventListener("change", (e) => localStorage.setItem("dagou.original", e.target.checked ? "1" : "0")));
["input", "change"].forEach((t) => $("#optBox").addEventListener(t, () => setTimeout(renderOptions)));
function renderCover() {
  const v = $("#cover").value.trim();
  $("#coverInfo").innerHTML = v ? `封面：<b>${esc(v.split(/[\\/]/).pop())}</b>，所有视频共用 <a href="#" id="coverRm">去掉</a>` : "不放就用「素材库」里给这个视频做的封面，没做过就用视频第一帧。勾了「读取同名文件」时，视频旁边的同名图片优先";
  if (v) $("#coverRm").onclick = (e) => { e.preventDefault(); $("#cover").value = ""; $("#cover").dispatchEvent(new Event("input")); };
}
$("#cover").addEventListener("input", renderCover);
renderCover();
document.addEventListener("click", (e) => { if (!e.target.closest("#assetCombo") && e.target.isConnected) $("#assetCombo").open = false; });
$("#btnAccAll").onclick = () => {
  STATE.accounts.filter(canUse).forEach((a) => selectedAccounts.add(a.id));
  hidePlan(); renderAccPick();
};
$("#btnAccNone").onclick = () => { selectedAccounts.clear(); hidePlan(); renderAccPick(); };

const LOGIN_RUNNING = new Set(["running", "opening", "waiting_scan", "reading_profile"]);
async function startLogin(aid) {
  let r0;
  try {
    r0 = await api(`/api/accounts/${aid}/login`, { method: "POST" });
  } catch (e) {
    return toast(errText(e));
  }
  toast(r0.hint || "已弹出浏览器，请用手机扫码；扫完会自动识别");
  load();
  if (loginPoll[aid]) clearInterval(loginPoll[aid]);
  loginPoll[aid] = setInterval(async () => {
    let r;
    try { r = await api(`/api/accounts/${aid}/login`); } catch { return; }
    if (!LOGIN_RUNNING.has(r.state)) {
      clearInterval(loginPoll[aid]);
      delete loginPoll[aid];
      const msg = r.state === "ok" ? "登录成功，登录态已保存"
        : r.state === "expired" ? "扫码超时，账号标记为需重扫，可点 ⟳ 再试"
        : "扫码没有完成：" + r.state.replace(/^error:\s*/, "");
      toast(msg);
    }
    load();
  }, 2500);
}

/* ---------- T11 代理 ---------- */
function renderProxies() {
  const list = STATE.proxies || [];
  $("#proxyTable").innerHTML = list.map((p) => `<tr><td>${esc(p.label)}</td><td>${esc(p.server)}</td>
      <td>${p.username ? esc(p.username) + (p.has_password ? " / ******" : "") : '<span class="hint">无</span>'}</td>
      <td>${p.used ? esc(STATE.accounts.filter((a) => a.proxy_id === p.id).map((a) => `${platOf(a).name} · ${a.nickname}`).join("、")) : '<span class="hint">还没有账号用它</span>'}</td>
      <td><button class="btn sm" data-ren-proxy="${p.id}">改备注</button> <button class="btn sm" data-test-proxy="${p.id}">测试</button> <button class="btn sm danger" data-del-proxy="${p.id}">删除</button></td></tr>`).join("")
    || `<tr><td colspan="5" class="hint">没有代理，账号都用这台电脑自己的网络</td></tr>`;
  $$("[data-ren-proxy]").forEach((b) => (b.onclick = async () => {
    const p = list.find((x) => x.id === Number(b.dataset.renProxy));
    const label = await ask({ title: "改备注名", value: p.label, ok: "保存" });
    if (label && await apiTry(`/api/proxies/${p.id}`, { method: "PATCH", body: JSON.stringify({ label }) }, "已改好")) load();
  }));
  $$("[data-test-proxy]").forEach((b) => (b.onclick = async () => {
    toast("正在连这个代理…");
    const r = await apiTry(`/api/proxies/${b.dataset.testProxy}/test`, { method: "POST" });
    if (r) toast(r.note);
  }));
  $$("[data-del-proxy]").forEach((b) => (b.onclick = async () => {
    const p = list.find((x) => x.id === Number(b.dataset.delProxy));
    if (!(await askYes("删除代理", `删除代理「${p.label}」？${p.used ? `用它的 ${p.used} 个账号会改回直连。` : ""}`, "删除"))) return;
    await apiTry(`/api/proxies/${p.id}`, { method: "DELETE" });
    load();
  }));
}
once("#btnAddProxy", async () => {
  const body = { label: $("#pxLabel").value.trim(), server: $("#pxServer").value.trim(),
    username: $("#pxUser").value.trim(), password: $("#pxPass").value };
  const r = await apiTry("/api/proxies", { method: "POST", body: JSON.stringify(body) }, "已添加。到「账号管理」右键账号 → 账号资料，在「代理」里选它才会生效");
  if (!r) return;
  ["#pxLabel", "#pxServer", "#pxUser", "#pxPass"].forEach((s) => ($(s).value = ""));
  load();
});

/* ---------- 添加账号弹窗 ---------- */
let newPlatform = "sph";
$$("[data-platform]").forEach((el) => (el.onclick = () => {
  newPlatform = el.dataset.platform;
  $$("[data-platform]").forEach((x) => x.classList.toggle("on", x === el));
}));
$("#btnAddAccount").onclick = () => $("#modalAccount").classList.add("show");
$("#closeModal").onclick = $("#cancelAccount").onclick = () => $("#modalAccount").classList.remove("show");
once("#okAccount", async () => {
  const p = platOf({ platform: newPlatform });
  const name = ($("#accName").value || "").trim() || p.name + "账号";
  const gid = $("#accGroup").value ? Number($("#accGroup").value) : null;
  const r = await apiTry("/api/accounts", { method: "POST", body: JSON.stringify({ nickname: name, group_id: gid, platform: newPlatform }) });
  if (!r) return;
  $("#modalAccount").classList.remove("show");
  $("#accName").value = "";
  focusAccount = r.id;
  await load();
  await startLogin(r.id);
});
$("#btnAddGroup").onclick = () => newGroup();

/* ---------- 自己的输入 / 确认弹窗（系统自带的 prompt 在桌面窗口里不好用） ---------- */
let askDone = null;
function ask({ title, text = "", value = null, options = null, ok = "确定", no = "取消", save = null }) {
  if (askDone) askDone(null);
  const [inp, sel] = [$("#askInput"), $("#askSelect")];
  $("#askTitle").textContent = title;
  $("#askText").textContent = text;
  $("#askErr").textContent = "";
  $("#askOk").textContent = ok; $("#askNo").textContent = no; $("#askNo").hidden = !no;
  inp.hidden = value === null; inp.value = value || "";
  sel.hidden = !options; sel.innerHTML = (options || []).map((o) => `<option value="${o.id}"${o.on ? " selected" : ""}>${esc(o.name)}</option>`).join("");
  $("#modalAsk").classList.add("show");
  if (value !== null) { inp.focus(); inp.select(); } else (options ? sel : $("#askOk")).focus();
  return new Promise((res) => {
    let busy = false;
    askDone = (v) => { askDone = null; $("#modalAsk").classList.remove("show"); res(v); };
    $("#askOk").onclick = async () => {
      if (busy) return;
      const v = value !== null ? inp.value.trim() : options ? sel.value : true;
      if (value !== null && !v) { $("#askErr").textContent = "不能为空"; return; }
      if (save) { // 保存失败就留在弹窗里，不用重打一遍
        busy = true;
        try { await save(v); } catch (e) { $("#askErr").textContent = errText(e); busy = false; return; }
      }
      askDone(v);
    };
  });
}
const askYes = (title, text, ok, no) => ask({ title, text, ok, no });
const tellUser = (title, text) => ask({ title, text, ok: "知道了", no: "" });
$$("[data-ask]").forEach((b) => (b.onclick = () => askDone && askDone(null)));
$("#askInput").onkeydown = (e) => { if (e.key === "Enter" && !e.isComposing) $("#askOk").click(); };
document.addEventListener("keydown", (e) => { if (e.key === "Escape") { closeMenu(); if (askDone) askDone(null); } });

const send = (path, method, body) => api(path, { method, body: body ? JSON.stringify(body) : undefined });
async function renameAccount(id) {
  const a = STATE.accounts.find((x) => x.id === id);
  if (!a) return;
  if (await ask({ title: "编辑名称", text: `${platOf(a).name}账号，名称只在这个软件里用，不改平台上的名字`, value: a.nickname, ok: "保存",
    save: (v) => send(`/api/accounts/${id}`, "PATCH", { nickname: v }) })) { toast("名称已改"); afterNames(); }
}
async function moveAccount(id) {
  const a = STATE.accounts.find((x) => x.id === id);
  if (!a) return;
  const v = await ask({ title: "换分组", text: `把「${a.nickname}」放到：`, ok: "保存",
    options: [{ id: "", name: "未分组", on: !a.group_id }, ...STATE.groups.map((g) => ({ id: g.id, name: g.name, on: g.id === a.group_id }))],
    save: (x) => send(`/api/accounts/${id}`, "PATCH", { group_id: x ? Number(x) : null }) });
  if (v !== null) { toast("分组已改"); afterNames(); }
}
async function deleteAccount(id) {
  const a = STATE.accounts.find((x) => x.id === id);
  if (!a) return;
  if (await ask({ title: "删除账号", ok: "删除", text: `删除「${a.nickname}」（${platOf(a).name}）？\n\n它的任务记录、已同步的作品和统计会一起删掉，找不回来。平台上的作品不受影响。\n以后再用这个号要重新添加并扫码。`,
    save: () => send(`/api/accounts/${id}`, "DELETE") })) { toast("账号已删除"); afterNames(); }
}
async function newGroup() {
  if (await ask({ title: "新建分组", value: "", ok: "新建", save: (v) => send("/api/groups", "POST", { name: v }) })) { toast("分组已建好。右键账号可以换分组"); load(); }
}
async function renameGroup(id) {
  const g = STATE.groups.find((x) => x.id === id);
  if (g && await ask({ title: "分组改名", value: g.name, ok: "保存", save: (v) => send(`/api/groups/${id}`, "PATCH", { name: v }) })) { toast("分组已改名"); afterNames(); }
}
async function deleteGroup(id) {
  const g = STATE.groups.find((x) => x.id === id);
  if (g && await ask({ title: "删除分组", ok: "删除", text: `删除分组「${g.name}」？里面的账号不会删，会变成未分组。`, save: () => send(`/api/groups/${id}`, "DELETE") })) { toast("分组已删除"); afterNames(); }
}
// 改了名字 / 分组：正在看的那一页也马上跟着变，不等下次刷新
async function afterNames() { detailSig = ""; await load(); refreshPage(); }

const MENU_PP = { 编辑: "brush", 改名: "brush", 换分: "bowls", 重新: "collar", 扫码: "collar", 打开: "home", 账号: "tag", 删除: "trash" };
function closeMenu() { $("#ctxMenu").hidden = true; }
function openMenu(x, y, items) {
  const m = $("#ctxMenu");
  m.innerHTML = "";
  items.forEach((it) => {
    if (!it) return m.appendChild(document.createElement("hr"));
    const b = document.createElement("button");
    b.textContent = it[0]; if (it[2]) b.className = it[2];
    b.dataset.pp = MENU_PP[it[0].slice(0, 2)] || "bone";   // 菜单文字前的小图标
    b.onclick = () => { closeMenu(); it[1](); };
    m.appendChild(b);
  });
  m.hidden = false;
  m.style.left = Math.min(x, innerWidth - m.offsetWidth - 6) + "px";
  m.style.top = Math.min(y, innerHeight - m.offsetHeight - 6) + "px";
}
document.addEventListener("contextmenu", (ev) => {
  const el = ev.target.closest("[data-ctx-acc],[data-ctx-group]");
  if (!el) return closeMenu();
  ev.preventDefault();
  if (el.dataset.ctxAcc) {
    const id = Number(el.dataset.ctxAcc), a = STATE.accounts.find((x) => x.id === id);
    if (!a) return;
    openMenu(ev.clientX, ev.clientY, [["编辑名称", () => renameAccount(id)], ["换分组", () => moveAccount(id)], null,
      [a.login_state === "ok" ? "重新扫码" : "扫码登录", () => startLogin(id)],
      ["打开后台", () => openTab(id)], ["账号资料", () => showInfo(id)], null,
      ["删除账号", () => deleteAccount(id), "danger"]]);
  } else {
    const id = Number(el.dataset.ctxGroup);
    openMenu(ev.clientX, ev.clientY, [...(id ? [["分组改名", () => renameGroup(id)], ["删除分组", () => deleteGroup(id), "danger"], null] : []), ["新建分组", newGroup]]);
  }
});
document.addEventListener("click", (ev) => { if (!ev.target.closest("#ctxMenu")) closeMenu(); });
window.addEventListener("blur", closeMenu);

function fillGroupSelect() {
  const sel = $("#accGroup");
  sel.innerHTML = `<option value="">未分组</option>` + STATE.groups.map((g) => `<option value="${g.id}">${esc(g.name)}</option>`).join("");
}

/* ---------- 素材 ---------- */
function renderAssets() {
  const box = $("#assetPick"), menu = $("#assetMenu"), at = menu.scrollTop;
  box.innerHTML = menu.innerHTML = "";
  selectedAssets = selectedAssets.filter((id) => STATE.assets.some((a) => a.id === id));
  STATE.assets.forEach((a) => {
    const el = document.createElement("div");
    const idx = selectedAssets.indexOf(a.id);
    el.className = "mi" + (idx >= 0 ? " on" : "") + (a.missing ? " lost" : "");
    el.title = a.path;
    el.innerHTML = `<span class="ck">${idx >= 0 ? idx + 1 : ""}</span><div class="t">${esc(a.title || a.path)}</div>
      <div class="s">${a.missing ? '<span class="bad">原文件找不到了</span>' : `${a.kind === "video" ? "视频" : "图片，不能发布"} · ${((a.size || 0) / 1048576).toFixed(1)} MB`}</div>`;
    el.onclick = () => {
      selectedAssets = idx >= 0 ? selectedAssets.filter((x) => x !== a.id) : [...selectedAssets, a.id];
      hidePlan();
      renderAssets();
    };
    menu.appendChild(el);
  });
  menu.scrollTop = at;
  if (!STATE.assets.length) menu.innerHTML = `<div class="hint">素材库还是空的，把视频拖到左边</div>`;
  selectedAssets.forEach((id, i) => {
    const a = STATE.assets.find((x) => x.id === id), el = document.createElement("div");
    el.className = "asset on" + (a.missing ? " lost" : "");
    el.title = a.path;
    el.innerHTML = `<span class="ord">${i + 1}</span><div class="t">${esc(a.title || a.path)}</div>
      <div class="s">${a.missing ? '<span class="bad">原文件找不到了</span>' : "点一下去掉"}</div>`;
    el.onclick = () => { selectedAssets = selectedAssets.filter((x) => x !== id); hidePlan(); renderAssets(); };
    box.appendChild(el);
  });
  $("#assetCount").textContent = selectedAssets.length ? `已选 ${selectedAssets.length} 个（数字是顺序）` : "左边拖文件进来，或者右边从素材库里选";
  const lib = $("#assetGrid");
  lib.innerHTML = "";
  const dirOf = (p) => p.replace(/[\\/][^\\/]*$/, "");
  const grids = {};
  STATE.assets.forEach((a) => {
    const dir = dirOf(a.path);
    if (!grids[dir]) {
      const h = document.createElement("div");
      h.className = "dirhead";
      h.innerHTML = `📁 <b>${esc(dir.split(/[\\/]/).pop() || dir)}</b><span class="hint">${esc(dir)} · ${STATE.assets.filter((x) => dirOf(x.path) === dir).length} 个</span>`;
      grids[dir] = document.createElement("div");
      grids[dir].className = "grid";
      lib.append(h, grids[dir]);
    }
    const grid = grids[dir];
    const el = document.createElement("div");
    el.className = "gi" + (a.missing ? " lost" : "");
    el.innerHTML = `<button class="rm" title="从素材库去掉（不删原文件）">×</button>${a.cover ? `<img class="gi-c" src="/api/assets/${a.id}/cover?v=${encodeURIComponent(a.cover)}" alt="封面" onerror="this.remove()" />` : ""}<div><b>${esc(a.title || "-")}</b></div>
      ${a.missing ? '<div class="bad">原文件找不到了（被移动、改名或删除）</div>' : ""}<div class="p">${esc(a.path.split(/[\\/]/).pop())}</div>
      ${a.kind === "video" && !a.missing ? `<div class="gi-b"><button class="btn sm" data-cv>${a.cover ? "重做封面" : "做封面"}</button>${a.cover ? '<button class="btn ghost sm" data-cvno>不用封面</button>' : ""}</div>` : ""}`;
    if (el.querySelector("[data-cv]")) el.querySelector("[data-cv]").onclick = () => openCover(a);
    if (el.querySelector("[data-cvno]")) el.querySelector("[data-cvno]").onclick = async () => { await apiTry(`/api/assets/${a.id}/cover`, { method: "DELETE" }, "发的时候用平台默认画面"); load(); };
    el.querySelector(".rm").onclick = async () => { if (await apiTry(`/api/assets/${a.id}`, { method: "DELETE" }, "已从素材库去掉，原文件还在")) load(); };
    grid.appendChild(el);
  });
  if (!STATE.assets.length) lib.innerHTML = `<div class="hint">素材库是空的，把视频拖到上面</div>`;
  $("#assetLibCount").textContent = `共 ${STATE.assets.length} 个`;
}
// 导入视频，返回成功的素材 id；失败的说明是哪个文件、为什么
async function importVideos(paths) {
  $$("[data-drop]").forEach((z) => z.classList.add("busy"));
  toast(paths.length > 1 ? `正在检查 ${paths.length} 个文件…` : "正在检查视频…");
  const r = await apiTry("/api/assets/import", { method: "POST", body: JSON.stringify({ paths }) });
  $$("[data-drop]").forEach((z) => z.classList.remove("busy"));
  if (!r) return [];
  const ok = r.imported.filter((x) => x.ok), bad = r.imported.filter((x) => !x.ok);
  const names = bad.slice(0, 3).map((x) => `${x.path.split(/[\\/]/).pop()}：${x.error}`).join("；");
  toast((ok.length ? `已加入 ${ok.length} 个视频` : "没有加入视频") + (bad.length ? `，${bad.length} 个不行。${names}` : "") + (r.over ? `。一次最多加 ${r.over} 个，剩下的请分开拖` : ""));
  await load();
  return ok.map((x) => x.id);
}
const IMG = /\.(jpe?g|png)$/i;
async function takeFiles(zone, paths) {
  if (!paths.length) return;
  if (zone === "cover") {
    const pic = paths.find((p) => IMG.test(p));
    if (!pic) return toast("封面只能用 jpg / png 图片");
    const el = $("#" + zone);
    el.value = pic;
    el.dispatchEvent(new Event("input"));
    return;
  }
  const ids = await importVideos(paths);
  if (!ids.length) return;
  if (zone !== "library") {
    selectedAssets = [...new Set([...selectedAssets, ...ids])];
    hidePlan(); renderAssets();
  }
}
// 没拖到虚线框里也收：按当前在哪一页决定放到哪
let dropZone = "";
const pageZone = () => localStorage.getItem("lastView") === "publish/assets" ? "library" : "batch";
["dragenter", "dragover"].forEach((t) => document.addEventListener(t, (e) => {
  if (![...(e.dataTransfer?.types || [])].includes("Files")) return;
  e.preventDefault();
  const z = e.target.closest?.("[data-drop]");
  $$("[data-drop]").forEach((x) => x.classList.toggle("over", x === z));
}));
document.addEventListener("dragleave", (e) => { if (!e.relatedTarget) $$("[data-drop].over").forEach((x) => x.classList.remove("over")); });
document.addEventListener("drop", (e) => {
  if (![...(e.dataTransfer?.types || [])].includes("Files")) return;
  e.preventDefault(); // 不拦的话窗口会直接跳去播放这个视频
  dropZone = e.target.closest?.("[data-drop]")?.dataset.drop || pageZone();
  $$("[data-drop].over").forEach((x) => x.classList.remove("over"));
  if (!window.pywebview) toast("在浏览器里打开时拿不到文件位置，请用桌面图标打开软件窗口");
});
window.onFilesDropped = (paths, n) => { // run.py 拿到真实路径后调用
  if (paths.length < n) toast(`${n - paths.length} 个文件拿不到位置，请点「选择视频」`);
  if (paths.length) { if (!localStorage.getItem("lastView")?.startsWith("publish")) go("publish", "batch"); takeFiles(dropZone || pageZone(), paths); }
};
$$("[data-pick]").forEach((b) => (b.onclick = async (e) => {
  e.preventDefault();
  if (!window.pywebview?.api?.pick) return toast("在浏览器里打开时不能选文件，请用桌面图标打开软件窗口");
  takeFiles(b.dataset.pick, await window.pywebview.api.pick(/cover/i.test(b.dataset.pick) ? "image" : "video"));
}));

/* ---------- 发布 ---------- */
const MODE_NAMES = { all: "每个账号都发全部", one_to_one: "一对一", even: "均分" };
const numOrNull = (sel) => { const v = $(sel).value.trim(); return v === "" ? null : Number(v); };
function publishBody(preview) {
  const same = numOrNull("#sameGap");
  const sph = pickedPlats().some((p) => p.code === "sph"); // 没选视频号时，藏起来的视频号选项不带过去
  const draft = sph && $("#asDraft").checked, only = (s) => (sph ? $(s).value : "");
  return {
    account_ids: [...selectedAccounts],
    asset_ids: selectedAssets,
    mode: $("#mode").value,
    gap_min: numOrNull("#gapMin"),
    gap_max: numOrNull("#gapMax"),
    same_gap: same === null ? null : Math.round(same * 60),
    preview,
    title: $("#title").value,
    plat_opts: Object.fromEntries(Object.entries(platOpts()).map(([k, o]) => [k, { ...o, ...(verOpts()[k] || {}) }])),
    again: [...again],
    auto: !preview, // 只有在预览页点了确认才会带上
    descr: $("#descr").value,
    topics: $("#topics").value,
    location: only("#location"),
    publish_at: draft ? "" : $("#publishAt").value.trim(),
    original: $("#original").checked ? 1 : 0,
    short_title: only("#shortTitle"),
    collection: only("#collection"),
    activity: only("#activity"),
    as_draft: draft,
    use_sidecar: $("#useSidecar").checked,
    topics_from_descr: $("#topicsFromDescr").checked,
    descr_pick: $("#descrPick").value,
    descr_seed: descrSeed,
    cover: $("#cover").value.trim(),
    comment: draft ? "" : only("#comment"),
    overrides: activeOverrides(),
  };
}

/* ---------- T12 按账号单独设置 ---------- */
const ovState = {}; // 账号 id → {descr, topics}；取消勾选账号时保留，重新勾上还在
function activeOverrides() {
  const out = {};
  [...selectedAccounts].forEach((id) => {
    const o = ovState[id];
    if (o && (o.descr.trim() || o.topics.trim() || (o.comment || "").trim())) out[id] = { descr: o.descr, topics: o.topics, comment: o.comment || "" };
  });
  return out;
}
let ovSig = "";
function renderOverrides() {
  const box = $("#ovList");
  const ids = [...selectedAccounts];
  const n = Object.keys(activeOverrides()).length;
  $("#ovCount").textContent = n ? `已单独设置 ${n} 个账号` : "";
  const sig = JSON.stringify(ids.map((id) => [id, STATE.accounts.find((a) => a.id === id)?.nickname]));
  if (sig === ovSig || box.contains(document.activeElement)) return; // 每 4 秒刷新，别打断输入
  ovSig = sig;
  box.innerHTML = ids.length ? "" : `<div class="hint">先在上面点选账号</div>`;
  ids.forEach((id) => {
    const a = STATE.accounts.find((x) => x.id === id);
    if (!a) return;
    const o = (ovState[id] = ovState[id] || { descr: "", topics: "", comment: "" });
    const row = document.createElement("div");
    row.className = "ov-row";
    row.innerHTML = `<div class="ov-name">${esc(a.nickname)}</div>
      <textarea rows="2" placeholder="这个账号单独的描述（留空 = 用通用描述）">${esc(o.descr)}</textarea>
      <div class="ov-side"><input placeholder="单独话题（留空 = 通用话题）" value="${esc(o.topics)}" />
      <input data-ov-comment maxlength="500" placeholder="单独首条评论（留空 = 通用）" value="${esc(o.comment || "")}" /></div>`;
    const [ta, inp, cm] = [row.querySelector("textarea"), row.querySelector("input"), row.querySelector("[data-ov-comment]")];
    const cnt = () => { hidePlan(); $("#ovCount").textContent = `已单独设置 ${Object.keys(activeOverrides()).length} 个账号`; };
    ta.oninput = () => { o.descr = ta.value; cnt(); };
    inp.oninput = () => { o.topics = inp.value; cnt(); };
    cm.oninput = () => { o.comment = cm.value; cnt(); };
    box.appendChild(row);
  });
}

/* ---------- T12 本地草稿箱 ---------- */
const FORM_FIELDS = { title: "#title", mode: "#mode", gap_min: "#gapMin", gap_max: "#gapMax", descr: "#descr", topics: "#topics",
  location: "#location", publish_at: "#publishAt", short_title: "#shortTitle", collection: "#collection",
  activity: "#activity", descr_pick: "#descrPick", cover: "#cover", comment: "#comment" };
const FORM_CHECKS = { original: "#original", as_draft: "#asDraft", use_sidecar: "#useSidecar", topics_from_descr: "#topicsFromDescr" };
let currentDraft = null; // {id, name}：载入的草稿，再存时可以覆盖
function draftPayload() {
  const b = publishBody(true);
  delete b.preview; delete b.descr_seed; delete b.auto; delete b.again;
  // publishBody 会去掉用不上的选项（没选视频号、勾了存草稿），草稿里存原样
  Object.entries(FORM_FIELDS).forEach(([k, s]) => { if (!["gap_min", "gap_max", "mode"].includes(k)) b[k] = $(s).value; });
  b.original = $("#original").checked ? 1 : 0;
  b.as_draft = $("#asDraft").checked;
  b.same_gap_min = $("#sameGap").value;
  b.overrides_all = Object.fromEntries(Object.entries(ovState).filter(([, o]) => o.descr.trim() || o.topics.trim() || (o.comment || "").trim()));
  return b;
}
function applyDraft(d) {
  const p = d.payload || {};
  Object.entries(FORM_FIELDS).forEach(([k, s]) => { $(s).value = p[k] ?? ""; });
  if (!$("#mode").value) $("#mode").value = "all";
  if (!$("#descrPick").value) $("#descrPick").value = "order";
  Object.entries(FORM_CHECKS).forEach(([k, s]) => { $(s).checked = !!p[k]; });
  setPlatOpts(p);
  $("#publishPick").value = toPick($("#publishAt").value);
  $("#sameGap").value = p.same_gap_min ?? "";
  $("#publishAt").disabled = $("#publishPick").disabled = $("#comment").disabled = $("#asDraft").checked;
  const accIds = new Set(STATE.accounts.map((a) => a.id));
  const assetIds = new Set(STATE.assets.map((a) => a.id));
  const accs = (p.account_ids || []).filter((i) => accIds.has(i));
  const assets = (p.asset_ids || []).filter((i) => assetIds.has(i));
  selectedAccounts = new Set(accs);
  selectedAssets = assets;
  Object.keys(ovState).forEach((k) => delete ovState[k]);
  Object.entries(p.overrides_all || p.overrides || {}).forEach(([k, o]) => { ovState[Number(k)] = { descr: o.descr || "", topics: o.topics || "", comment: o.comment || "" }; });
  ovSig = "";
  currentDraft = { id: d.id, name: d.name };
  $("#draftHint").textContent = `当前：草稿「${d.name}」`;
  renderCover();
  $("#descr").dispatchEvent(new Event("input"));
  hidePlan();
  renderAccPick(); renderAssets(); renderOverrides(); restoreVersions(p.plat_opts); renderSched();
  const lost = (p.account_ids || []).length - accs.length + (p.asset_ids || []).length - assets.length;
  toast(lost ? `已载入「${d.name}」，有 ${lost} 个账号 / 素材已经删掉了，没选上` : `已载入「${d.name}」`);
  go("publish", "batch");
}
once("#btnSaveDraft", async () => {
  let id = null;
  let name = currentDraft?.name || "";
  let how = "new";
  if (currentDraft) {
    how = await ask({ title: "存为本地草稿", ok: "继续", options: [{ id: "over", name: `覆盖「${currentDraft.name}」`, on: true }, { id: "new", name: "另存为新草稿" }] });
    if (!how) return;
  }
  if (how === "over") id = currentDraft.id;
  else {
    const d = new Date();
    name = await ask({ title: "草稿名", ok: "保存", value: name || `草稿 ${d.getMonth() + 1}-${d.getDate()} ${d.toTimeString().slice(0, 5)}` });
    if (!name) return;
  }
  const r = await apiTry("/api/drafts", { method: "POST", body: JSON.stringify({ id, name, payload: draftPayload() }) }, "已存到本地草稿箱");
  if (!r) return;
  currentDraft = { id: r.id, name: name.trim().slice(0, 40) };
  $("#draftHint").textContent = `当前：草稿「${currentDraft.name}」`;
});
async function renderDrafts() {
  const r = await apiTry("/api/drafts");
  if (!r) return;
  const nm = (ids, list, key) => (ids || []).map((i) => list.find((x) => x.id === i)?.[key]).filter(Boolean);
  $("#draftTable").innerHTML = r.drafts.map((d) => {
    const p = d.payload || {};
    const accs = nm(p.account_ids, STATE.accounts, "nickname");
    const assets = nm(p.asset_ids, STATE.assets, "title");
    return `<tr><td><b>${esc(d.name)}</b>${d.broken ? '<div class="err">内容损坏，无法载入</div>' : ""}</td>
      <td>${accs.length ? esc(accs.join("、")) : '<span class="hint">无</span>'}</td>
      <td>${assets.length ? esc(assets.join("、")) : '<span class="hint">无</span>'}</td>
      <td><div class="clip" title="${esc(p.descr || "")}">${esc(p.descr || "") || '<span class="hint">（空）</span>'}</div></td>
      <td>${esc(d.updated_at)}</td>
      <td>${d.broken ? "" : `<button class="btn sm" data-load-draft="${d.id}">载入</button>`}
        <button class="btn sm danger" data-del-draft="${d.id}">删除</button></td></tr>`;
  }).join("") || `<tr><td colspan="6" class="hint">还没有草稿。在「发视频」填好后点「存为本地草稿」</td></tr>`;
  $$("[data-load-draft]").forEach((b) => (b.onclick = () => applyDraft(r.drafts.find((d) => d.id === Number(b.dataset.loadDraft)))));
  $$("[data-del-draft]").forEach((b) => (b.onclick = async () => {
    const d = r.drafts.find((x) => x.id === Number(b.dataset.delDraft));
    if (!(await askYes("删除草稿", `删除草稿「${d.name}」？删了找不回来。`, "删除"))) return;
    await apiTry(`/api/drafts/${d.id}`, { method: "DELETE" }, "草稿已删除");
    if (currentDraft?.id === d.id) { currentDraft = null; $("#draftHint").textContent = ""; }
    renderDrafts();
  }));
}

/* ---------- T12 任务统计 ---------- */
async function loadStats() {
  const s = await apiTry(`/api/tasks/stats?days=${$("#tsDaysSel").value}`);
  if (!s) return;
  const st = s.by_state, n = (k) => st[k] || 0;
  const pending = n("queued") + n("ready") + n("paused") + n("uploading") + n("transcoding") + n("posting");
  const fin = n("done") + n("failed");
  const tile = (k, v, sub, cls = "") => `<div class="stat"><div class="k">${k}</div><div class="v ${cls}">${v}</div><div class="s">${sub}</div></div>`;
  $("#tsTiles").innerHTML = tile("已完成", n("done"), "全部时间", "ok") + tile("失败", n("failed"), "全部时间", n("failed") ? "bad" : "")
    + tile("待执行", pending, `排队 ${n("queued")} · 暂停 ${n("paused")}`) + tile("成功率", fin ? Math.round(n("done") / fin * 100) + "%" : "—", "完成 ÷（完成 + 失败）")
    + tile("已取消", n("cancelled"), "不计入成功率");
  const max = Math.max(1, ...s.by_day.map((d) => d.done + d.failed));
  $("#tsDays").innerHTML = s.by_day.map((d) => `<div class="bar-row"><span class="bar-k">${d.day.slice(5)}</span>
      <span class="bar"><i class="b-ok" style="width:${d.done / max * 100}%"></i><i class="b-bad" style="width:${d.failed / max * 100}%"></i></span>
      <span class="bar-v">完成 ${d.done}${d.failed ? ` · 失败 ${d.failed}` : ""}</span></div>`).join("")
    || `<div class="hint">最近 ${s.days} 天没有完成或失败的任务</div>`;
  $("#tsAcc").innerHTML = s.by_account.map((a) => {
    const f = a.done + a.failed;
    return `<tr><td>${esc(a.nickname)}</td><td>${a.done || 0}</td><td>${a.failed ? `<span class="err">${a.failed}</span>` : 0}</td>
      <td>${a.pending || 0}</td><td>${a.cancelled || 0}</td><td>${a.total}</td>
      <td>${f ? Math.round(a.done / f * 100) + "%" : "—"}</td><td>${esc(a.last_done || "-")}</td></tr>`;
  }).join("") || `<tr><td colspan="8" class="hint">还没有账号</td></tr>`;
  $("#tsErr").innerHTML = s.top_errors.map((e) => `<div class="item"><span class="err">${e.n} 次</span> ${esc(e.error)}</div>`).join("")
    || `<div class="hint">没有失败的任务 👍</div>`;
}
$("#tsDaysSel").onchange = loadStats;
$("#btnTsRefresh").onclick = loadStats;

// T9：随机分配描述用固定种子，预览和「确认排队」结果一样；每次重新预览换一个种子
let descrSeed = null;
function descrVariants() {
  return ($("#descr").value || "").split(/^\s*-{3,}\s*$/m).map((s) => s.trim()).filter(Boolean).length;
}
$("#descr").addEventListener("input", () => {
  const n = descrVariants();
  $("#descrCount").textContent = n > 1 ? `已写 ${n} 条` : "";
});
// T8：存草稿和定时互斥（视频号规定），勾上草稿就禁用定时框
$("#asDraft").addEventListener("change", () => {
  const d = $("#asDraft").checked;
  $("#publishAt").disabled = $("#publishPick").disabled = d;
  $("#publishAt").title = d ? "存草稿不能设定时" : "到点由平台自己发出，电脑可以关";
  $("#comment").disabled = d; // T16：草稿没发表，不能评论
  hidePlan();
});
// 短标题字数提示（英文数字算半个，和页面实测一致；最终以视频号页面为准）
$("#shortTitle").addEventListener("input", () => {
  const s = $("#shortTitle").value;
  const w = [...s].reduce((n, c) => n + (c.charCodeAt(0) < 128 ? 0.5 : 1), 0);
  $("#shortTitleHint").textContent = s ? `约 ${w} 字` : "";
});
async function postPublish(preview) {
  try {
    const r = await api("/api/publish", { method: "POST", body: JSON.stringify(publishBody(preview)) });
    $("#publishHint").textContent = "";
    return r;
  } catch (e) {  // 定时/间隔/数量不合法等，后端返回 {detail: 原因}
    const msg = errText(e);
    $("#publishHint").textContent = msg;
    toast(msg);
    return null;
  }
}
function hidePlan() { $("#planCard").hidden = true; }
// 计划生成后再改任何发布参数，计划就作废，必须重新预览
["#title", "#mode", "#gapMin", "#gapMax", "#sameGap", "#descr", "#topics", "#location", "#publishAt", "#original",
  "#shortTitle", "#collection", "#activity", "#descrPick", "#useSidecar", "#topicsFromDescr", "#cover", "#comment"]
  .forEach((s) => { $(s).addEventListener("input", hidePlan); $(s).addEventListener("change", hidePlan); });
$$("[data-po]").forEach((c) => c.addEventListener("change", hidePlan));
$("#btnAssetAll").onclick = () => { selectedAssets = STATE.assets.map((a) => a.id); hidePlan(); renderAssets(); };
$("#btnAssetNone").onclick = () => { selectedAssets = []; hidePlan(); renderAssets(); };

const again = new Set(); // 发过的视频，用户在预览里勾了「仍要再发一遍」
once("#btnPublish", async () => { again.clear(); await showPlan(true); });
async function showPlan(fresh) {
  if (!selectedAccounts.size) return toast("先在上面「选择账号」里点选账号");
  if (!selectedAssets.length) return toast("先选素材");
  if (fresh) descrSeed = Math.floor(Math.random() * 2 ** 31);
  const r = await postPublish(true);
  if (!r) return hidePlan();
  const dup = r.plan.filter((p) => p.duplicate).length;
  $("#planBody").innerHTML = r.plan.map((p, i) => `<tr${p.duplicate ? ' class="dup"' : ""}>
      <td>${i + 1}</td><td>${platTag(p)} · ${esc(p.nickname)}</td>
      <td>${esc(p.title)}${p.before ? `<div class="hint warn">${p.again ? "会再发一遍，" : "不发，"}${esc(p.before)}</div>${p.before_id ? `<label class="check"><input type="checkbox" data-again="${p.account_id}:${p.asset_id}"${p.again ? " checked" : ""} /> 仍要再发一遍</label>` : ""}` : ""}</td>
      <td>${howSent(p, r)}</td>
      <td class="ck-cell">${checkCell(p)}</td>
      <td><div class="full">${esc(p.descr) || '<span class="hint">（空）</span>'}</div>
        <div class="hint">来源：${esc(p.descr_src)}</div>
        ${p.post_title ? `<div class="hint">标题「${esc(p.post_title)}」</div>` : ""}${p.ai ? '<div class="hint">勾 AI 声明</div>' : ""}${p.fit ? '<div class="hint">适配竖屏</div>' : ""}
        ${(p.notes || []).map((n) => `<div class="hint warn">${esc(n)}</div>`).join("")}</td>
      <td>${esc(p.topics) || '<span class="hint">无话题</span>'}${p.short_title ? `<div class="hint">短标题「${esc(p.short_title)}」</div>` : ""}
        <div class="hint">封面：${esc(p.cover_src || "平台默认首帧")}</div>
        ${p.comment ? `<div class="hint">首条评论「${esc(p.comment)}」</div>` : ""}</td></tr>`).join("");
  const extras = [r.as_draft ? "只存草稿" : "", r.short_title ? `短标题「${r.short_title}」` : "",
    r.descr_variants > 1 ? `${r.descr_variants} 条描述${r.descr_pick === "random" ? "随机" : "按顺序"}分配` : "",
    r.use_sidecar ? "读同名文本" : "", r.topics_from_descr ? "从描述提取话题" : "",
    r.collection ? `合集「${r.collection}」` : "", r.activity ? `活动「${r.activity}」` : "",
    r.overrides ? `${r.overrides} 个账号单独设置` : "", r.comments ? `${r.comments} 条带首条评论` : ""].filter(Boolean);
  $("#planSummary").textContent = `${MODE_NAMES[r.mode]} · 共 ${r.plan.length} 条` + (dup ? `（${dup} 条发过或在排队，不会再发）` : "")
    + ` · 账号间隔 ${r.gap_min}~${r.gap_max} 秒 · 同号间隔 ${Math.round(r.same_gap / 60)} 分钟`
    + (extras.length ? ` · ${extras.join(" · ")}` : "");
  const real = r.plan.filter((p) => !p.duplicate), older = STATE.tasks.filter((t) => t.state === "queued").length;
  const who = (f) => [...new Set(real.filter(f).map((p) => `${p.platform_name} · ${p.nickname}`))].join("、");
  const mine = who((p) => p.platform !== "sph" && !p.one_click), auto = who((p) => p.platform === "sph" || p.one_click);
  $("#planAsk").innerHTML = !real.length ? "" : (auto ? `点确认后，<b>${esc(auto)}</b> 会按上面的内容${r.as_draft ? "存进视频号草稿箱" : "依次自动发出去"}。` : "")
    + (mine ? `<b>${esc(mine)}</b> 填好后停下，你在页面里点最后一下。` : "") + "要扫码或安全验证时会停下叫你。"
    + (older && !STATE.worker ? `<br>队列里还有 ${older} 条以前排的，会一起开始。` : "");
  const warn = real.reduce((n, p) => n + (p.checks || []).filter((c) => !c.ok && !c.tip).length, 0);
  if (warn) $("#planAsk").innerHTML += `<br><b class="warn">总检查有 ${warn} 处要注意，看上面的「发布前检查」。</b>`;
  $("#btnPlanOk").textContent = `确认，开始${r.as_draft ? "存" : "发"} ${real.length} 条`;
  $("#btnPlanOk").disabled = $("#btnPlanQueue").disabled = !real.length;
  $("#btnPlanQueue").hidden = !!STATE.worker; // 队列开着时排进去就会发，没有「先排着」
  $$("[data-again]").forEach((c) => (c.onchange = () => { c.checked ? again.add(c.dataset.again) : again.delete(c.dataset.again); showPlan(); }));
  $("#planCard").hidden = false;
  if (fresh) $("#planCard").scrollIntoView({ behavior: "smooth", block: "nearest" });
}
$("#btnPlanCancel").onclick = hidePlan;
async function confirmPlan(start) {
  const r = await postPublish(false);
  if (!r) return hidePlan();
  hidePlan();
  const n = r.created.length;
  if (n && start) await api("/api/worker/start", { method: "POST" });
  toast(!n ? (r.note || "未创建任务") : start ? `${n} 条，开始一条一条发` : `已排好 ${n} 条，点右上角「启动队列」就会发`);
  await load();
  go("publish", n ? "run" : "tasks");
}
once("#btnPlanOk", () => confirmPlan(true));
once("#btnPlanQueue", () => confirmPlan(false));
const catLine = (p) => !["bilibili", "weibo"].includes(p.platform) ? "" // 预览里写清楚会替用户选什么
  : `<div class="hint">${p.platform === "weibo" ? "类型「原创」，" : ""}分类${SETTINGS?.category_first === "know" ? "科普、知识" : "生活"}优先</div>`
    + (p.ai ? "" : '<div class="hint">没勾 AI，会停下等你选声明</div>');
const origLine = (p) => p.original ? '<div class="hint">声明原创，软件替你点同意</div>' : "";
function howSent(p, r) {
  const at = p.publish_at ? `<div class="hint">定时 ${esc(p.publish_at)}（北京时间）</div>` : "";
  if (p.platform !== "sph") return (p.one_click ? '<b>自动发布</b><div class="hint">填全了才发</div>' + origLine(p) + catLine(p) : '<b>你点最后一下</b><div class="hint">填好后停下</div>') + at;
  return `<b>${r.as_draft ? "只存草稿" : "自动发布"}</b>${at}${origLine(p)}${p.location ? `<div class="hint">位置「${esc(p.location)}」</div>` : ""}`;
}

/* ---------- 正在发布：进度和平台页面都在这一页 ---------- */
const needsYou = (t) => t.live && (t.live.phase === "verify" || t.live.actions.length > 0);
const taskState = (t) => needsYou(t) ? (t.live.phase === "verify" ? "等你验证" : t.live.phase === "ready" ? "等你发布" : "等你核对") : t.running && t.state !== "done" ? "正在发" : STATE_NAMES[t.state] || t.state;
const canStop = (t) => ["queued", "paused", "uploading", "transcoding", "ready"].includes(t.state) && !["publishing", "check", "unsure"].includes(t.live?.phase);
const onRun = () => $("#mod-publish").classList.contains("active") && $("#sub-publish-run").classList.contains("active");
const called = new Set(); // 已经切过去叫过用户的：任务 + 阶段
// 右上角和「正在发布」里说清楚：在发哪条、做到百分之几、还要等几秒。每秒走一次，不用等下一次刷新
let nextAt = 0;
const PNAME = (code) => (STATE.platforms || []).find((p) => p.code === code)?.name || "";
const leftSec = () => Math.max(0, Math.ceil((nextAt - Date.now()) / 1000));
const runningTask = () => { const on = STATE.tasks.filter((t) => t.running || t.live); return on.find((t) => !needsYou(t)) || on.at(-1); };
// 几个平台同时开着页面时，下面显示哪一个：用户点过的优先；正在处理的不换走；没人要处理就看正在填的
let runPick = null, runShown = null;
function runAcc() {
  const open = STATE.tasks.filter((t) => (t.running || t.live) && STATE.accounts.find((a) => a.id === t.account_id)?.backend?.task).reverse();
  const at = (id) => open.find((t) => t.id === id);
  if (!at(runPick)) runPick = null;
  const keep = at(runShown), t = at(runPick) || (keep && needsYou(keep) ? keep : open.find(needsYou) || open[0]);
  runShown = t?.id || null;
  return t ? STATE.accounts.find((a) => a.id === t.account_id) : STATE.accounts.find((a) => a.backend?.task);
}
function paintQueue() {
  const t = runningTask(), need = STATE.tasks.filter(needsYou), left = leftSec(), more = STATE.tasks.some((x) => x.state === "queued");
  $("#workerBadge").textContent = !STATE.worker ? (more ? `${STATE.tasks.filter((x) => x.state === "queued").length} 条在排队，还没开始` : "没有要发的") : t ? (needsYou(t) ? `等你处理：${need.length > 1 ? need.length + " 条" : PNAME(t.platform)}` : `正在发${PNAME(t.platform)} ${t.progress ? t.progress.pct + "%" : ""}${need.length ? `，${need.length} 条等你` : ""}`)
    : !more ? "快做完了" : left ? `${left} 秒后发下一条` : "队列开着，排队中";
  const box = $("#nextLeft");
  if (box) box.textContent = left ? `${left} 秒后` : "马上";
}
setInterval(paintQueue, 1000);
setInterval(() => { if (runningTask()) load(true); }, 1500);   // 正在发的时候看得勤一点，百分比才跟得上
const upInfo = (p) => p.speed == null ? "" : p.speed < 1024 ? "，这会儿没有在传" : `，${p.speed >= 1048576 ? (p.speed / 1048576).toFixed(1) + " MB" : Math.round(p.speed / 1024) + " KB"}/秒${p.left ? `，大约还要 ${p.left >= 60 ? Math.ceil(p.left / 60) + " 分钟" : p.left + " 秒"}` : ""}`;
const progBar = (t) => {
  const p = t.progress;
  if (!p) return "";
  const c = t.state === "done" ? "done" : t.state === "failed" ? "bad" : "";
  const txt = c === "done" ? "全部做完" : c === "bad" ? `停在第 ${p.step}/${p.total} 步：${p.name}` : `第 ${p.step}/${p.total} 步：${p.name}${p.up === null ? "" : `，已传 ${p.up}%`}${upInfo(p)}`;
  return `<div class="prog ${c}"><b>${p.pct}%</b><span class="bar"><i style="width:${p.pct}%"></i></span><span>${esc(txt)}</span></div>`;
};
const failBox = (t) => t.fail ? `<div class="failbox"><p><span class="k">原因</span>${esc(t.fail.why)}</p><p><span class="k">发出去没有</span><b>${esc(t.fail.sent)}</b></p>${t.fail.todo ? `<p><span class="k">怎么办</span>${esc(t.fail.todo)}</p>` : ""}</div>` : esc(t.error || "");
let typedAt = 0;
document.addEventListener("input", () => { typedAt = Date.now(); });
function renderRun() {
  const live = STATE.tasks.filter((t) => t.live || ["queued", "uploading", "transcoding", "ready", "posting"].includes(t.state));
  const batches = new Set((live.length ? live : STATE.tasks.slice(0, 1)).map((t) => t.batch_id));
  const list = STATE.tasks.filter((t) => live.includes(t) || (t.batch_id && batches.has(t.batch_id))).slice(0, 40).reverse();
  const a = runAcc(), pages = list.filter((t) => t.live || t.running).length;
  const html = list.map((t) => `<div class="runrow${(pages > 1 ? t.id === runShown : t.live || t.running) ? " now" : ""}">${platIcon(t.platform)}<b>${esc(t.nickname)}</b><span class="f">${esc((t.asset_path || "").split(/[\\/]/).pop())}</span>
    <span class="state ${t.state}">${taskState(t)}</span><div class="m">${t.live?.message || t.waiting ? esc(t.live?.message || t.waiting) : failBox(t)}${progBar(t)}</div>
    ${pages > 1 && (t.live || t.running) ? `<button class="btn sm" data-look="${t.id}"${t.id === runShown ? " disabled" : ""}>${t.id === runShown ? "正在看" : "看页面"}</button>` : ""}${(t.live?.actions || []).map((k) => `<button class="btn sm${k === "publish" ? " primary" : ""}" data-act-task="${t.id}" data-act-kind="${k}">${ACT_NAMES[k]}</button>`).join("")}${markBtns(t)}${t.state === "failed" ? `<button class="btn sm" data-retry="${t.id}">重试</button><button class="btn ghost sm" data-seelog="${t.id}">日志</button>` : ""}${canStop(t) ? `<button class="btn ghost sm" data-stop="${t.id}">${t.live ? "停下" : "取消"}</button>` : ""}</div>`).join("");
  $("#runList").innerHTML = html;
  bindMark($("#runList"));
  $$("#runList [data-look]").forEach((b) => (b.onclick = () => { runPick = Number(b.dataset.look); renderRun(); }));
  $$("#runList [data-seelog]").forEach((b) => (b.onclick = () => { go("publish", "tasks"); showLogs(Number(b.dataset.seelog)); }));
  $$("#runList [data-stop]").forEach((b) => (b.onclick = async () => {
    b.disabled = true;
    const r = await apiTry("/api/tasks/bulk", { method: "POST", body: JSON.stringify({ action: "cancel", ids: [Number(b.dataset.stop)] }) });
    if (r?.skipped.length) tellUser("没有停下", r.skipped[0].reason); else if (r) toast(r.stopping.length ? "正在停，几秒后关掉页面" : "已取消");
    load();
  }));
  const busy = STATE.tasks.some((t) => ["uploading", "transcoding", "ready", "posting"].includes(t.state) || t.live || t.running);
  const next = live.filter((t) => t.state === "queued").at(-1);
  $("#runMsg").innerHTML = a ? (a.backend.docked ? "" : "这个平台的页面开在单独的窗口里，发完会自己关") : busy ? (runningTask()?.state === "done" ? "这条发完了，正在到作品列表里核对" : "正在打开平台页面，大约半分钟。打开后会显示在这里，不用再点")
    : live.length ? (STATE.worker ? (leftSec() ? `<span>下一条：${esc(PNAME(next?.platform))} · ${esc(next?.nickname || "")}，<b id="nextLeft">${leftSec()} 秒后</b>自动开始。两条之间会随机隔一会</span>` : esc(next?.waiting || "马上开始")) : "队列没启动，点右上角「启动队列」开始发") : `现在没有在发的视频 <a href="#" data-go="publish/batch">去发视频</a>`;
  for (const t of STATE.tasks.filter(needsYou)) {
    const key = `${t.id}:${t.live.phase}`;
    if (called.has(key)) continue;
    called.add(key);
    if (!onRun() && !$(".modal.show") && Date.now() - typedAt > 8000) go("publish", "run"); // 正在打字就不切走，顶上有提示
  }
  placeBack();
}

/* ---------- 任务 ---------- */
const STATE_NAMES = {
  queued: "排队中", uploading: "上传中", transcoding: "转码中", ready: "填表中", posting: "发表中",
  done: "已完成", failed: "失败", paused: "已暂停", cancelled: "已取消",
};
// 抖音 / 快手 / 小红书填好后停下，用户点这几个按钮
const ACT_NAMES = { publish: "发布", sent: "已发布", not_sent: "没发布" };
const ACT_ASK = {
  publish: "页面里的视频、封面和文案都看过了？\n\n确定后会点一次平台的发布按钮，视频会公开发出去。",
  sent: "确认这条已经在平台上发布了？会登记为已完成，并关掉平台页面。",
  not_sent: "确认这条没有发布出去？会关掉平台页面，登记为没发布，以后可以重试。",
};
// 点过发布、软件还没查清楚的：用户自己知道结果就直接登记
const markBtns = (t) => t.fail?.unsure ? `<button class="btn sm" data-mark="${t.id}" data-sent="1">已发布</button> <button class="btn sm" data-mark="${t.id}" data-sent="">没发布</button> ` : "";
const bindMark = (root) => $$("[data-mark]", root).forEach((b) => (b.onclick = async () => {
  const sent = !!b.dataset.sent;
  if (!(await askYes(sent ? "已发布" : "没发布", sent ? "确认这条已经在平台上了？会登记为已完成。" : "确认这条没有发出去？登记以后可以点「重试」再发。", "确定"))) return;
  await apiTry(`/api/tasks/${b.dataset.mark}/mark`, { method: "POST", body: JSON.stringify({ sent }) }, "记好了");
  load();
}));
const selectedTasks = new Set(); // T9：每 4 秒重绘表格，勾选状态存在这里
// T16：首条评论状态
const COMMENT_STATE = { waiting: "定时作品，到点后补发", running: "评论中…", done: "已评论", failed: "评论失败" };
// 发完以后：平台上核对到没有、审核怎么样、链接
function doneBox(t) {
  if (t.state !== "done" || t.as_draft) return "";
  if (t.verify === "ok") return `<div class="okbox">${t.work_state === "scheduled" ? "平台上已定好时间" : "平台上已经有这一条"} ${linkBtns(t.work_url)}</div>${reviewText(t)}`;
  return `<div class="hint${t.verify === "missing" ? " err" : ""}">${t.verify === "missing" ? "平台说发好了，但一小时后作品列表里还没有它，可能还在审核，先不要重发" : "作品列表里还没看到，软件过一会自动再查"}</div>`;
}
function commentCell(t) {
  if (!(t.comment || "").trim()) return "";
  const st = t.comment_state ? COMMENT_STATE[t.comment_state] || t.comment_state : t.state === "done" ? "没评论" : "发表后评论";
  const cls = t.comment_state === "failed" ? "warn" : "";
  return `<div class="hint ${cls}" title="${esc(t.comment)}">首条评论：${st}${t.comment_error ? "（" + esc(t.comment_error) + "）" : ""}</div>`;
}
function canRecomment(t) {
  if (t.state !== "done" || t.as_draft || !(t.comment || "").trim() || ["done", "running"].includes(t.comment_state)) return false;
  if (t.comment_state === "waiting" && t.publish_at && ENV && ENV.beijing_now && t.publish_at > ENV.beijing_now.slice(0, 16)) return false;
  return true;
}
const PENDING = ["queued", "paused", "ready"];
const doneToday = (t) => t.state === "done" && (t.updated_at || "").startsWith(localDate());
const TASK_FILTER = { pending: (t) => PENDING.includes(t.state), today: doneToday, failed: (t) => t.state === "failed" };
$("#taskFilter").onchange = () => renderTasks();
function renderTasks() {
  const tb = $("#taskBody");
  tb.innerHTML = "";
  const stuck = new Set(heldBack().map((t) => t.id));
  const list = STATE.tasks.filter(TASK_FILTER[$("#taskFilter").value] || (() => true));
  const ids = new Set(list.map((t) => t.id)); // 被筛掉的不算选中，免得批量操作碰到看不见的
  [...selectedTasks].forEach((id) => { if (!ids.has(id)) selectedTasks.delete(id); });
  list.forEach((t) => {
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td><input type="checkbox" data-sel="${t.id}" ${selectedTasks.has(t.id) ? "checked" : ""} /></td>
      <td>${t.id}</td>
      <td>${platTag(t)} · ${esc(t.nickname || "")}</td>
      <td>${esc((t.asset_path || "").split(/[\\/]/).pop() || t.title || "")}${t.publish_at ? `<div class="hint">定时 ${esc(t.publish_at)}（北京时间）</div>` : ""}${t.batch_id ? `<div class="hint">批次 #${t.batch_id} · ${MODE_NAMES[t.batch_mode] || t.batch_mode || ""}</div>` : ""}${t.as_draft ? `<div class="hint">只存草稿</div>` : ""}${t.short_title ? `<div class="hint">短标题「${esc(t.short_title)}」</div>` : ""}${commentCell(t)}</td>
      <td><span class="state ${t.state}" title="${t.state}">${taskState(t)}</span></td>
      <td>${t.attempt}</td>
      <td class="err" style="max-width:220px">${t.live ? `<span class="live">${esc(t.live.message)}</span>` : stuck.has(t.id) ? `<b class="stuck">停着没发：这个账号的后台还开着</b>` : t.waiting ? `<span class="waiting">${esc(t.waiting)}</span>` : failBox(t)}${t.running ? progBar(t) : ""}${doneBox(t)}</td>
      <td>
        ${(t.live ? t.live.actions : []).map((k) => `<button class="btn sm${k === "publish" ? " primary" : ""}" data-act-task="${t.id}" data-act-kind="${k}">${ACT_NAMES[k]}</button>`).join(" ")}
        ${stuck.has(t.id) ? `<button class="btn sm primary" data-free="${t.account_id}">关掉后台，接着发</button>` : ""}
        <button class="btn sm" data-log="${t.id}">日志</button>
        ${markBtns(t)}${t.state === "failed" ? `<button class="btn sm" data-retry="${t.id}">重试</button>` : ""}
        ${canRecomment(t) ? `<button class="btn sm" data-recomment="${t.id}">补发评论</button>` : ""}
      </td>`;
    tb.appendChild(tr);
  });
  $$("[data-sel]").forEach((c) => (c.onchange = () => {
    const id = Number(c.dataset.sel);
    if (c.checked) selectedTasks.add(id); else selectedTasks.delete(id);
    updateTaskSel();
  }));
  updateTaskSel();
  $$("[data-log]").forEach((b) => (b.onclick = () => showLogs(Number(b.dataset.log))));
  $$("[data-recomment]").forEach((b) => (b.onclick = async () => {
    const t = STATE.tasks.find((x) => x.id === Number(b.dataset.recomment));
    if (t && (t.comment_error || "").includes("结果未确认")
      && !(await askYes("补发评论", "上次评论结果未确认，可能已经发出去了。先去视频号助手「互动管理 → 评论」看一眼，确认没有再补发。", "补发"))) return;
    await apiTry(`/api/tasks/${b.dataset.recomment}/comment`, { method: "POST" });
    load();
  }));
  bindMark(tb);
  $$("[data-free]").forEach((b) => (b.onclick = () => freeBacks([Number(b.dataset.free)])));
  $$("[data-act-task]").forEach((b) => (b.onclick = async () => {
    const kind = b.dataset.actKind;
    if (!(await askYes(ACT_NAMES[kind], ACT_ASK[kind], kind === "publish" ? "发布" : "确定"))) return;
    await apiTry(`/api/tasks/${b.dataset.actTask}/act`, { method: "POST", body: JSON.stringify({ action: kind }) }, "收到");
    load();
  }));
  $$("[data-retry]").forEach((b) => (b.onclick = async () => {
    const old = STATE.tasks.find((x) => x.id === Number(b.dataset.retry));
    if (old && (old.error || "").includes("结果未确认")
      && !(await askYes("重试", "软件还没查清楚上次发出去没有。现在重试，可能会重复发一条。等它查出结果再试更稳妥。", "确认没发出，重试"))) return;
    const r = await apiTry(`/api/tasks/${b.dataset.retry}/retry`, { method: "POST" });
    if (r) toast(r.worker ? "已重新排队，会接着发" : "已重新排队，点右上角「启动队列」就会发");
    load();
  }));
}
function updateTaskSel() {
  const n = selectedTasks.size;
  $("#taskSelHint").textContent = n ? `已选 ${n} 条` : "勾选任务后批量操作";
  $("#taskAll").checked = n > 0 && n === STATE.tasks.length;
  $$("[data-bulk]").forEach((b) => (b.disabled = !n));
}
$("#taskAll").onchange = () => {
  if ($("#taskAll").checked) STATE.tasks.forEach((t) => selectedTasks.add(t.id));
  else selectedTasks.clear();
  renderTasks();
};
const BULK_NAMES = { pause: "暂停", resume: "继续", cancel: "取消", resend: "重发" };
$$("[data-bulk]").forEach((b) => (b.onclick = async () => {
  const action = b.dataset.bulk;
  let ids = [...selectedTasks];
  if (!ids.length) return;
  if (action === "cancel") {
    const over = { done: "已经发完了", cancelled: "早就取消了", posting: "已经点了发布，停不下来" };
    const no = STATE.tasks.filter((t) => ids.includes(t.id) && over[t.state]), n = ids.length - no.length;
    const why = no.map((t) => `#${t.id} ${over[t.state]}`).join("\n");
    if (!n) return tellUser("没有可以取消的", why);
    if (!(await askYes("取消任务", `停掉 ${n} 条，不再发。正在上传、填写的也会停。以后可以「重发」。${why ? `\n\n这些不用取消：\n${why}` : ""}`, `停掉这 ${n} 条`, "返回"))) return;
    ids = ids.filter((i) => !no.some((t) => t.id === i));
  }
  let r;
  try {
    r = await api("/api/tasks/bulk", { method: "POST", body: JSON.stringify({ action, ids }) });
  } catch (e) {
    const msg = errText(e);
    return toast(msg);
  }
  const name = BULK_NAMES[action];
  if (r.skipped.length) tellUser(`${name}了 ${r.done.length} 条，${r.skipped.length} 条没${name}成`, r.skipped.map((s) => `#${s.id} ${s.reason}`).join("\n"));
  else toast(r.stopping?.length ? "正在停，几秒后关掉页面" : `${name}了 ${r.done.length} 条${["resume", "resend"].includes(action) && r.done.length && !r.worker ? "，点右上角「启动队列」就会发" : ""}`);
  r.done.forEach((id) => selectedTasks.delete(id));
  load();
}));
async function showLogs(tid) {
  const r = await api(`/api/tasks/${tid}/logs`);
  $("#logTask").textContent = `#${tid}`;
  $("#logs").textContent = r.logs.map((l) => `[${l.created_at}] ${l.level.padEnd(5)} ${l.message}`).join("\n") || "(无日志)";
}

/* ---------- 队列 ---------- */
once("#btnWorker", async () => {
  const running = STATE.worker;
  const busy = STATE.tasks.filter((t) => t.live || ["uploading", "transcoding", "posting"].includes(t.state)).length;
  if (running && busy && !(await askYes("停止队列", `有 ${busy} 条任务正在上传或等你发布，现在停会中断它，可能要重新来一遍。`, "停止"))) return;
  stopping = running;
  const r = await api(running ? "/api/worker/stop" : "/api/worker/start", { method: "POST" });
  await load(); stopping = false;
  toast(running ? "队列已停止" : r.hint || "队列已启动，一条一条执行，都做完会自动停");
});

/* ---------- T13 作品管理（数据来自视频号助手自己加载的作品列表，只读） ---------- */
const WORK_STATE = { published: "已发表", scheduled: "定时中", disabled: "受限" };
const worksJobDone = (j) => !j || j.startsWith("ok") || j.startsWith("error");
let worksJobSeen = {}; // 账号 id → 上次看到的同步状态；从进行中变成结束时自动刷新列表
/* ---------- 分组 + 平台：作品管理和数据监控共用。左边点分组，右边是这个分组的账号 ---------- */
// 桌面窗口关掉就清空 localStorage，所以同时存到软件的设置里，下次打开由首页带回来
function remember(o) {
  for (const [k, v] of Object.entries(o)) localStorage.setItem(k, v);
  api("/api/ui", { method: "PUT", body: JSON.stringify(o) }).catch(() => {});
}
let scopeGroup = localStorage.getItem("scopeGroup") || "all";  // all / none（未分组）/ 分组 id
let scopePlat = localStorage.getItem("scopePlat") || "";       // 空 = 全部平台
let scopeAcc = 0;                                              // 0 = 这个范围里的全部账号
const inGroup = (a, g) => g === "all" || (g === "none" ? !a.group_id : String(a.group_id) === String(g));
const groupAccounts = () => STATE.accounts.filter((a) => inGroup(a, scopeGroup));
const scopeAccounts = () => groupAccounts().filter((a) => !scopePlat || platOf(a).code === scopePlat);
const scopeIds = () => scopeAccounts().filter((a) => !scopeAcc || a.id === scopeAcc).map((a) => a.id);
let scopeSig = "";
function renderScope() {
  const none = STATE.accounts.filter((a) => !a.group_id).length;
  const groups = [{ id: "all", name: "全部账号", n: STATE.accounts.length }, ...STATE.groups.map((g) => ({ ...g, n: STATE.accounts.filter((a) => a.group_id === g.id).length })),
    ...(none && STATE.groups.length ? [{ id: "none", name: "未分组", n: none }] : [])];
  if (!groups.some((g) => String(g.id) === String(scopeGroup))) scopeGroup = "all"; // 分组删掉了
  const plats = (STATE.platforms || []).filter((p) => groupAccounts().some((a) => platOf(a).code === p.code));
  if (scopePlat && !plats.some((p) => p.code === scopePlat)) scopePlat = "";
  if (scopeAcc && !scopeAccounts().some((a) => a.id === scopeAcc)) scopeAcc = 0;
  const sig = JSON.stringify([groups, plats.map((p) => p.code), scopeGroup, scopePlat, scopeAcc,
    STATE.accounts.map((a) => [a.id, a.nickname, a.sph_name, a.group_id, a.login_state, a.works_job, a.avatar_url, a.synced_at, a.status, a.login_job, a.open_job])]);
  if (sig === scopeSig) return;
  scopeSig = sig;
  $$("[data-glist]").forEach((box) => {
    box.innerHTML = `<div class="gt">分组</div>` + groups.map((g) => `<button class="sub${String(g.id) === String(scopeGroup) ? " active" : ""}" data-g="${g.id}"${typeof g.id === "number" ? ` data-ctx-group="${g.id}"` : ""}>
      <span title="${esc(g.name)}">${esc(g.name)}</span><span class="n">${g.n}</span></button>`).join("")
      + (STATE.groups.length ? "" : `<div class="gt">还没有分组。在「账号管理」点「分组」</div>`);
    $$("[data-g]", box).forEach((b) => (b.onclick = () => setScope({ g: b.dataset.g })));
  });
  $$("[data-platbar]").forEach((box) => {
    box.innerHTML = plats.length < 2 ? "" : [{ code: "", name: "全部平台" }, ...plats].map((p) => `<button class="chip${p.code === scopePlat ? " on" : ""}" data-p="${p.code}">${platIcon(p.code)}${p.name}
      <span class="g">${groupAccounts().filter((a) => !p.code || platOf(a).code === p.code).length}</span></button>`).join("");
    $$("[data-p]", box).forEach((b) => (b.onclick = () => setScope({ p: b.dataset.p })));
  });
  const cards = scopeAccounts().map((a) => {
    const st = accStatus(a), job = a.works_job || "";
    const d = !hasWorks(a) ? "暂不支持读取作品" : job && !worksJobDone(job) ? "同步中…" : job.startsWith("error") ? "上次同步失败" : a.synced_at ? `${a.synced_n - a.hidden_n} 个作品${a.hidden_n ? `，另有 ${a.hidden_n} 个私密` : ""} · ${a.synced_at.slice(5, 16)} 同步` : "还没同步过";
    return `<button class="acard${a.id === scopeAcc ? " on" : ""}" data-a="${a.id}" data-ctx-acc="${a.id}">${avatarHtml(a, "avatar sm")}
      <span class="m"><div class="n" title="${esc(accLabel(a))}">${esc(accLabel(a))}</div><div class="d"><span class="dot ${st.cls}"></span> ${platOf(a).name} · ${st.label}</div><div class="d">${d}</div></span></button>`;
  }).join("") || `<div class="hint">${STATE.accounts.length ? "这个分组里还没有账号。在「账号管理」右键账号可以换分组" : "还没有账号，先去「账号管理」添加"}</div>`;
  ["#wkAccounts", "#mnAccounts"].forEach((s) => {
    $(s).innerHTML = cards;
    $$("[data-a]", $(s)).forEach((b) => (b.onclick = () => setScope({ a: Number(b.dataset.a) === scopeAcc ? 0 : Number(b.dataset.a) }))); // 再点一次 = 看全部
  });
}
function setScope({ g, p, a }) {
  if (g !== undefined) { scopeGroup = g; scopeAcc = 0; }
  if (p !== undefined) { scopePlat = p; scopeAcc = 0; }
  if (a !== undefined) scopeAcc = a;
  remember({ scopeGroup: String(scopeGroup), scopePlat });
  renderScope(); renderWorksHint(); refreshPage();
}
// 重新拉当前页的数据
function refreshPage() {
  const [m, s] = (localStorage.getItem("lastView") || "home").split("/");
  if (m === "works" && s === "list") loadWorks();
  loadMore(`${m}/${s}`);
  if (m === "monitor") ({ flow: loadFlows, accmon: loadAccMon, events: loadEvents })[s]?.();
  if (m === "stats") { loadDs(); loadBestCard(); }
  if (m === "publish" && s === "taskstats") loadStats();
  if (m === "publish" && s === "drafts") renderDrafts();
}

function renderWorksAccount() {
  let refresh = false, anyDone = false;
  const ids = scopeIds();
  for (const a of STATE.accounts) {
    const prev = worksJobSeen[a.id], now = a.works_job || "";
    if (prev !== undefined && prev !== now && !worksJobDone(prev) && worksJobDone(now)) {
      if (!a.works_auto) toast(`${a.nickname}：${now.startsWith("ok") ? "作品同步完成，" + now.replace(/^ok:\s*/, "") : "作品同步失败：" + now.replace(/^error:\s*/, "")}`);
      if (ids.includes(a.id)) refresh = true;
      anyDone = true;
    }
    worksJobSeen[a.id] = now;
  }
  renderWorksHint();
  if (refresh && ["mod-works", "mod-monitor"].some((m) => $("#" + m).classList.contains("active"))) refreshPage();
  if (anyDone && $("#mod-stats").classList.contains("active")) loadDs(); // T14：有账号同步完，统计页开着就刷新
}
// 现在要同步的账号：选了一个就是它，没选就是这个范围里能同步的
const syncable = () => STATE.accounts.filter((a) => scopeIds().includes(a.id) && hasWorks(a));
function renderWorksHint() {
  const list = syncable(), ready = list.filter((a) => a.login_state === "ok");
  const all = STATE.accounts.filter((a) => scopeIds().includes(a.id));
  const busy = !!(STATE.sync_all && STATE.sync_all.running);
  const btn = $("#btnWorksSync"), one = scopeAcc ? all[0] : null;
  const job = (one && one.works_job) || "", running = busy || list.some((a) => a.works_job && !worksJobDone(a.works_job));
  if (!btn.dataset.busy) btn.disabled = !ready.length || running;
  btn.textContent = running ? "同步中…" : ready.length > 1 ? `马上同步这 ${ready.length} 个账号` : "马上同步";
  const no = [...new Set(all.filter((a) => !hasWorks(a)).map((a) => platOf(a).name))];
  const fails = list.filter((a) => (a.works_job || "").startsWith("error"));
  const parts = list.filter((a) => a.sync_partial);
  let h = !STATE.accounts.length ? "先在账号管理里添加账号"
    : busy ? `正在逐个同步：${esc(STATE.sync_all.current || "…")}（${STATE.sync_all.done}/${STATE.sync_all.total}）`
    : one && job && !worksJobDone(job) ? `同步中：${job === "opening" ? "正在打开浏览器（最小化）…" : job === "reading" ? "正在读作品列表…" : esc(job)}`
    : [fails.map((a) => `<span class="err">${esc(a.nickname)} 上次同步失败：${esc(a.works_job.replace(/^error:\s*/, ""))}</span>`).join("<br>"),
      parts.map((a) => `<span class="warn">${esc(a.nickname)} 只同步到一部分：${esc(a.sync_partial)}</span>`).join("<br>"),
      list.length && !ready.length ? "这些账号还没登录，先去账号管理扫码再同步" : "",
      no.length ? `${no.join("、")}的作品到「账号管理」点账号，在它的后台里看。下面只有${list.length ? "其他账号的" : "空列表"}` : "",
      ready.length ? (STATE.monitor?.on ? '软件开着就会自动同步，不用手动点。视频号约半小时到一小时一次，其他平台约一到两小时一次，刚发完视频会更快。<a href="#" data-go="monitor/accmon">看下次什么时候</a>' : '自动同步关着，只在你点「马上同步」时更新。<a href="#" data-go="settings/notify">去打开</a>') : ""].filter(Boolean).join("<br>");
  if ($("#wkSyncHint").dataset.h !== h) { $("#wkSyncHint").innerHTML = h; $("#wkSyncHint").dataset.h = h; }
}
let wkSeq = 0; // 连着点时只认最后一次的结果，免得慢的那次把新的盖掉
async function loadWorks() {
  const seq = ++wkSeq, ids = scopeIds(), can = syncable(), filtered = $("#wkState").value || $("#wkSearch").value.trim();
  const qs = new URLSearchParams({ account_ids: ids.join(","), q: $("#wkSearch").value.trim(), state: $("#wkState").value, sort: $("#wkSort").value });
  const r = await apiTry(`/api/works?${qs}`);
  if (!r || seq !== wkSeq) return;
  const got = can.some((a) => a.synced_at); // 一次都没同步过 = 不知道，不能显示 0
  const s = r.summary, tile = (k, v, sub = "") => `<div class="stat"><div class="k">${k}</div><div class="v">${got ? v : "—"}</div><div class="s">${got ? sub : ""}</div></div>`;
  const noFwd = can.length && can.every((a) => (platOf(a).no_counts || []).includes("forwards"));
  $("#wkTiles").innerHTML = tile("作品", s.count, s.hidden ? `另有 ${s.hidden} 个私密，不算在内` : filtered ? "当前筛选" : "不含平台上已没有的")
    + tile("总播放", fmtNum(s.views), s.count ? `平均 ${fmtNum(Math.round(s.views / s.count))}` : "") + tile("总点赞", fmtNum(s.likes))
    + tile("总评论", fmtNum(s.comments)) + tile("总转发", noFwd ? "—" : fmtNum(s.forwards));
  $("#wkBody").innerHTML = r.works.map((w) => {
    const st = w.gone ? `<span class="state cancelled">平台上已没有</span>`
      : `<span class="state ${w.state === "scheduled" ? "queued" : w.state === "disabled" ? "failed" : "done"}">${WORK_STATE[w.state] || esc(w.state)}</span>`;
    const hid = w.visible_type === 101; // 抖音私密：平台自己也不显示数字
    const vis = hid ? `<div class="hint">私密，抖音不给数字</div>` : w.visible_type != null && w.visible_type !== 1 ? `<div class="hint">可能不是公开的</div>` : "";
    const no = platOf(STATE.accounts.find((a) => a.id === w.account_id) || {}).no_counts || [], num = (k) => (hid || no.includes(k) ? "—" : fmtNum(w[k]));
    return `<tr${w.gone ? ' class="dup"' : ""}>
      <td>${w.cover_url ? `<img class="wk-cover" src="${esc(w.cover_url)}" referrerpolicy="no-referrer" loading="lazy" alt="" onerror="this.remove()" />` : ""}</td>
      <td>${esc(w.nickname)}</td>
      <td class="wk-desc">${w.short_title ? `<b>${esc(w.short_title)}</b>` : ""}<div class="clamp">${esc(w.descr) || '<span class="hint">（无描述）</span>'}</div>
        <div class="hint">${linkBtns(w.url)}${w.url ? " · " : ""}${w.duration ? w.duration + " 秒 · " : ""}首次同步 ${esc(w.first_seen)}</div></td>
      <td>${st}${vis}${reviewText(w)}</td><td>${esc(w.publish_at || "-")}</td>
      <td>${num("views")}</td><td>${num("likes")}</td><td>${num("comments")}</td><td>${num("forwards")}</td><td>${num("favs")}</td><td>${num("follows")}</td></tr>`;
  }).join("") || `<tr><td colspan="11" class="hint">${!can.length ? "这里的账号所在平台暂不支持读取作品" : got ? (filtered ? "没有符合条件的作品" : "平台上没有作品") : "还没同步过，软件会自动同步，也可以点上面的「马上同步」"}</td></tr>`;
}
$("#wkState").onchange = () => loadWorks();
$("#wkSort").onchange = () => loadWorks();
let wkSearchTimer = null;
$("#wkSearch").oninput = () => { clearTimeout(wkSearchTimer); wkSearchTimer = setTimeout(loadWorks, 300); };
once("#btnWorksSync", async () => {
  const list = syncable().filter((a) => a.login_state === "ok");
  if (!list.length) return;
  if (list.length > 1 && !(await askYes("同步作品", `逐个读取 ${list.length} 个账号的作品，同一个平台的账号之间隔 20~60 秒，换平台隔 5~15 秒，期间不要扫码或发布。`, "开始"))) return;
  if (list.length === 1) await apiTry(`/api/accounts/${list[0].id}/works/sync`, { method: "POST" });
  else await apiTry("/api/works/sync-all", { method: "POST", body: JSON.stringify({ ids: list.map((a) => a.id) }) });
  await load();
});

/* ---------- T14 数据统计（每日快照 + 单序列趋势线，原生 SVG） ---------- */
const DS_NAMES = { fans: "粉丝", works: "作品", views: "播放", likes: "点赞", comments: "评论", forwards: "转发" };
let DS = null;           // /api/stats/overview 的结果
let dsMetric = "fans";
const fmtDelta = (d) => (d == null ? "" : d > 0 ? `+${fmtNum(d)}` : d < 0 ? `−${fmtNum(-d)}` : "持平");
function renderDsAccounts() {
  const sel = $("#dsAccount");
  const html = `<option value="">全部账号</option>` + STATE.accounts.map((a) => `<option value="${a.id}">${platOf(a).name} · ${esc(accLabel(a))}</option>`).join("");
  if (sel.dataset.h !== html) { const v = sel.value; sel.innerHTML = html; sel.dataset.h = html; sel.value = STATE.accounts.some((a) => String(a.id) === v) ? v : ""; }
  const s = STATE.sync_all;
  const running = !!(s && s.running);
  $("#btnSyncAllStop").hidden = !running;
  const done = s && !running && s.finished_at;
  const h = running ? `正在同步：${esc(s.current || "…")}（${s.done}/${s.total}）。已完成的：`
      + (s.results.map((r) => `${esc(r.nickname)} ${r.ok ? "✓" : "✗"}`).join("、") || "无")
    : done ? `上次同步 ${esc(s.finished_at)}（北京时间）${s.stopped ? "，中途停止" : ""}：`
      + s.results.map((r) => `${esc(r.nickname)}：${r.ok ? "成功" : `<span class="err">${esc(r.result.replace(/^error:\s*/, ""))}</span>`}`).join("；")
    : "数字来自「作品同步」和扫码 / 保鲜时读到的资料，每个账号每天记一行（北京时间）。软件开着会自动同步，每天都有数字。";
  if ($("#dsHint").dataset.h !== h) { $("#dsHint").innerHTML = h; $("#dsHint").dataset.h = h; }
  // 全部同步从进行中变成结束：刷新统计
  if (renderDsAccounts.wasRunning && !running && $("#mod-stats").classList.contains("active")) loadDs();
  renderDsAccounts.wasRunning = running;
}
async function loadDs() {
  const qs = new URLSearchParams({ days: $("#dsDays").value });
  if ($("#dsAccount").value) qs.set("account_id", $("#dsAccount").value);
  const [r, ws] = await Promise.all([apiTry(`/api/stats/overview?${qs}`), apiTry("/api/works/stats")]);
  if (!r || !ws) return;
  const more = Object.fromEntries(ws.accounts.map((a) => [a.id, a]));
  DS = r;
  const t = r.totals, d = r.totals_delta;
  const tile = (k) => `<div class="stat"><div class="k">${DS_NAMES[k]}</div><div class="v">${fmtNum(t[k])}</div>
      <div class="s delta${d[k] === 0 ? " zero" : ""}">${d[k] == null ? (t[k] == null ? "还没有数据" : "还没有可比的上一天") : "较上次 " + fmtDelta(d[k])}</div></div>`;
  $("#dsTiles").innerHTML = ["fans", "works", "views", "likes", "comments", "forwards"].map(tile).join("");
  const cell = (a, k) => `${fmtNum(a[k])}${a.delta[k] ? ` <span class="delta">(${fmtDelta(a.delta[k])})</span>` : ""}`;
  const accOf = (a) => STATE.accounts.find((x) => x.id === a.id) || {};
  $("#dsAccBody").innerHTML = r.accounts.map((a) => `<tr><td>${esc(a.nickname)}<div class="hint">${platTag(accOf(a))}</div></td><td>${cell(a, "fans")}</td><td>${cell(a, "works")}</td>
      <td>${!hasWorks(accOf(a)) ? '<span class="hint">暂不支持</span>' : a.synced == null ? '<span class="hint">没同步过</span>' : a.synced}</td><td>${cell(a, "views")}</td><td>${cell(a, "likes")}</td>
      <td>${cell(a, "comments")}</td><td>${(platOf(accOf(a)).no_counts || []).includes("forwards") ? "—" : cell(a, "forwards")}</td>
      <td>${more[a.id]?.n ? fmtNum(Math.round(more[a.id].views / more[a.id].n)) : "—"}</td><td>${more[a.id]?.synced_at ? more[a.id].scheduled || 0 : "—"}</td><td>${esc(more[a.id]?.latest || "—")}</td>
      <td>${a.day ? esc(a.day) + (a.prev_day ? `<div class="hint">较 ${esc(a.prev_day.slice(5))}</div>` : "") : '<span class="hint">还没有快照</span>'}</td></tr>`).join("")
    || `<tr><td colspan="12" class="hint">还没有账号</td></tr>`;
  drawDsChart();
}
function niceMax(v) {
  if (!v || v <= 0) return 4;
  const p = Math.pow(10, Math.floor(Math.log10(v))), m = v / p;
  return ([1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].find((s) => m <= s) || 10) * p;
}
function drawDsChart() {
  const box = $("#dsChart");
  if (!DS) return;
  const vals = DS.series[dsMetric], days = DS.days, name = DS_NAMES[dsMetric];
  const cnt = DS.counted[dsMetric], multi = !DS.account_id;
  // 合计里的账号数中途变了（某账号从某天才开始有数据）→ 曲线会跳，写明，别当成增长
  const changes = multi ? days.filter((d, i) => i && cnt[i] !== cnt[i - 1] && vals[i - 1] != null) : [];
  $("#dsChartNote").textContent = changes.length
    ? `注意：${changes.map((d) => d.slice(5)).join("、")} 起合计里多了 / 少了账号（账号开始有数据或被删除），那几天的跳变不是真实增长。选单个账号看更准。` : "";
  $("#dsDayTable").innerHTML = `<table class="table"><thead><tr><th>日期</th><th>${name}</th></tr></thead><tbody>`
    + days.map((d, i) => vals[i] == null ? "" : `<tr><td>${d}</td><td>${fmtNum(vals[i])}</td></tr>`).reverse().join("") + "</tbody></table>";
  if (vals.every((v) => v == null)) {
    box.innerHTML = `<div class="empty">还没有${name}数据：软件自动同步过一次就有</div>`;
    return;
  }
  const W = box.clientWidth || 700, H = box.clientHeight || 240, L = 48, R = 56, T = 12, B = 26;
  const max = niceMax(Math.max(...vals.filter((v) => v != null)) * 1.1);
  const x = (i) => L + (days.length === 1 ? (W - L - R) / 2 : (i * (W - L - R)) / (days.length - 1));
  const y = (v) => T + (H - T - B) * (1 - v / max);
  let svg = "";
  for (let k = 0; k <= 4; k++) {  // 4 条横向网格 + 数值
    const v = (max / 4) * k;
    svg += `<line class="grid" x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}"/><text class="axis" x="${L - 6}" y="${y(v) + 4}" text-anchor="end">${fmtNum(Math.round(v))}</text>`;
  }
  const step = Math.max(1, Math.ceil(days.length / 7));
  days.forEach((d, i) => { if (i % step === 0 || i === days.length - 1) svg += `<text class="axis" x="${x(i)}" y="${H - 6}" text-anchor="middle">${d.slice(5)}</text>`; });
  let path = "", pen = false;  // 没数据的天断开，不连线
  vals.forEach((v, i) => { if (v == null) { pen = false; return; } path += `${pen ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`; pen = true; });
  svg += `<path class="line" d="${path}"/>`;
  const last = vals.reduce((a, v, i) => (v != null ? i : a), -1);
  if (days.length <= 31) vals.forEach((v, i) => { if (v != null) svg += `<circle class="dot" cx="${x(i)}" cy="${y(v)}" r="4"/>`; });
  else svg += `<circle class="dot" cx="${x(last)}" cy="${y(vals[last])}" r="4"/>`;
  svg += `<text class="axis" x="${x(last) + 8}" y="${y(vals[last]) + 4}" style="fill:var(--text);font-weight:600">${fmtNum(vals[last])}</text>`;
  svg += `<line class="cross" id="dsCross" y1="${T}" y2="${H - B}" visibility="hidden"/><circle class="dot" id="dsHot" r="5" visibility="hidden"/>`;
  box.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${name}趋势，最近 ${days.length} 天">${svg}
      <rect x="${L}" y="0" width="${W - L - R}" height="${H}" fill="transparent" id="dsHit"/></svg><div class="chart-tip" id="dsTip" hidden></div>`;
  const hit = $("#dsHit"), tip = $("#dsTip"), cross = $("#dsCross"), hot = $("#dsHot");
  hit.onmousemove = (ev) => {  // 十字线 + 提示：跟着最近的一天走
    const rect = box.getBoundingClientRect(), px = ((ev.clientX - rect.left) / rect.width) * W;
    const i = Math.max(0, Math.min(days.length - 1, Math.round(((px - L) / (W - L - R)) * (days.length - 1))));
    cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i)); cross.setAttribute("visibility", "visible");
    if (vals[i] != null) { hot.setAttribute("cx", x(i)); hot.setAttribute("cy", y(vals[i])); hot.setAttribute("visibility", "visible"); } else hot.setAttribute("visibility", "hidden");
    tip.hidden = false;
    tip.innerHTML = `${days[i]}<br>${name} <b>${vals[i] == null ? "无数据" : fmtNum(vals[i])}</b>${multi && vals[i] != null ? `<br><span class="hint">${cnt[i]} 个账号合计</span>` : ""}`;
    const left = (x(i) / W) * rect.width;
    tip.style.left = `${Math.min(left + 12, rect.width - tip.offsetWidth - 4)}px`;
    tip.style.top = `${vals[i] == null ? 10 : Math.max(0, (y(vals[i]) / H) * rect.height - 40)}px`;
  };
  hit.onmouseleave = () => { tip.hidden = true; cross.setAttribute("visibility", "hidden"); hot.setAttribute("visibility", "hidden"); };
}
$("#dsAccount").onchange = loadDs;
$("#dsDays").onchange = loadDs;
$$("#dsMetric button").forEach((b) => (b.onclick = () => {
  dsMetric = b.dataset.m;
  $$("#dsMetric button").forEach((x) => x.classList.toggle("on", x === b));
  drawDsChart();
}));
window.addEventListener("resize", () => { if ($("#mod-stats").classList.contains("active")) drawDsChart(); });
$("#btnSyncAllStop").onclick = async () => { await apiTry("/api/works/sync-all/stop", { method: "POST" }); load(); };

/* ---------- T15 数据监控 / 提醒 / 设置 ---------- */
const EV_KIND = { need_you: "等你处理", offline: "账号掉线", task_failed: "发布失败", comment_failed: "评论失败", hot: "数据上涨", cold: "播放偏低", review: "审核和限流", comment: "新评论", daily: "日报" };
const EV_CLS = { need_you: "busy", offline: "failed", task_failed: "failed", comment_failed: "failed", hot: "done", cold: "queued", review: "failed", comment: "busy", daily: "done" };
let SETTINGS = null;
let lastUnread = null;
function beep() { // WebAudio 短提示音，不带音频文件
  try {
    const C = window.AudioContext || window.webkitAudioContext, c = new C(), o = c.createOscillator(), g = c.createGain();
    o.type = "sine"; o.frequency.value = 880; g.gain.setValueAtTime(0.0001, c.currentTime);
    g.gain.exponentialRampToValueAtTime(0.25, c.currentTime + 0.02); g.gain.exponentialRampToValueAtTime(0.0001, c.currentTime + 0.35);
    o.connect(g).connect(c.destination); o.start(); o.stop(c.currentTime + 0.4); o.onended = () => c.close();
  } catch {}
}
function renderMonitorBadge() {
  const n = STATE.unread || 0;
  const nav = $('.nav-item[data-mod="monitor"]');
  let b = $(".nav-badge", nav);
  if (!b) { b = document.createElement("span"); b.className = "nav-badge"; nav.appendChild(b); }
  b.textContent = n > 99 ? "99+" : n; b.hidden = !n;
  if (lastUnread != null && n > lastUnread) {
    if (!SETTINGS || SETTINGS.sound_on) beep();
    if ($("#mod-monitor").classList.contains("active")) loadEvents();
  }
  lastUnread = n;
  const m = STATE.monitor || {};
  const h = !m.on ? `自动同步关着：数字只在你手动同步时更新。<a href="#" data-go="settings/notify">去打开</a>`
    : m.current ? `自动同步开着 · 正在同步「${esc(m.current)}」（窗口最小化）`
    : `自动同步开着 · 软件开着时，每个账号到点在后台读一次（<a href="#" data-go="settings/notify">改频率</a>）。你扫码、看后台、发视频时它会让开`;
  const bn = $("#mnBanner");
  if (bn.dataset.h !== h) { bn.innerHTML = `<div class="hint">${h}</div>`; bn.dataset.h = h; }
}
let mnSeq = 0;
const FLOW = [["views", "播放"], ["likes", "点赞"], ["comments", "评论"], ["forwards", "转发"]];
async function loadFlows() {
  const seq = ++mnSeq, can = syncable();
  const r = await apiTry(`/api/monitor/flows?${new URLSearchParams({ sort: $("#mnSort").value, account_ids: scopeIds().join(",") })}`);
  if (!r || seq !== mnSeq) return;
  const got = can.some((a) => a.synced_at), up = (g) => g == null ? "" : g > 0 ? `<span class="up">+${fmtNum(g)}</span>` : g < 0 ? `−${fmtNum(-g)}` : "没变";
  $("#mnTiles").innerHTML = FLOW.map(([k, n]) => { const t = r.total[k];
    return `<div class="stat"><div class="k">${n}</div><div class="v">${got && t.now != null ? fmtNum(t.now) : "—"}</div><div class="s">${t.gain == null ? "" : `最近 ${up(t.gain)}`}</div></div>`; }).join("");
  const cell = (w, k) => (platOf(STATE.accounts.find((a) => a.id === w.account_id) || {}).no_counts || []).includes(k) ? "<td>—</td>"
    : `<td><b>${fmtNum(w[k])}</b>${w.gains[k] == null ? "" : `<div class="hint">${up(w.gains[k])}${w.gains[k] > 0 ? `，${fmtNum(Math.round(w.rates[k] * 10) / 10)}/小时` : ""}</div>`}</td>`;
  $("#mnFlowBody").innerHTML = r.works.map((w) => `<tr><td>${esc(w.nickname)}</td>
      <td class="wk-desc"><div class="clamp">${esc(w.short_title || w.descr) || '<span class="hint">（无描述）</span>'}</div></td>
      <td>${esc(w.publish_at || "-")}</td>${FLOW.map(([k]) => cell(w, k)).join("")}
      <td>${esc(w.sampled_at || "-")}<div class="hint">${w.gain_minutes == null ? "再同步一次才能比" : `和 ${w.gain_minutes >= 120 ? Math.round(w.gain_minutes / 60) + " 小时" : w.gain_minutes + " 分钟"}前比`}</div></td></tr>`).join("")
    || `<tr><td colspan="8" class="hint">${!scopeIds().length ? "这里还没有账号" : !can.length ? "这里的账号所在平台暂不支持读取作品数据" : can.some((a) => a.synced_at) ? "没有已发表的作品" : "还没有作品数据，软件自动同步过一次就有"}</td></tr>`;
}
async function loadAccMon() {
  const r = await apiTry("/api/monitor/status");
  if (!r) return;
  const ids = new Set(scopeAccounts().map((a) => a.id));
  $("#amBody").innerHTML = r.accounts.filter((a) => ids.has(a.id)).map((a) => {
    const acc = STATE.accounts.find((x) => x.id === a.id);
    const st = a.login_state === "ok" ? `<span class="state done">已登录</span>` : a.login_state === "expired" ? `<span class="state failed">需重扫</span>` : `<span class="state paused">未登录</span>`;
    const head = `<tr data-ctx-acc="${a.id}"><td>${platTag(acc)}</td><td>${esc(a.nickname)}</td><td>${st}</td><td>${esc(a.last_check_at || "—")}</td>`;
    if (!a.supported) return head + `<td>—</td><td>—</td><td class="hint">暂不支持读取作品数据</td></tr>`;
    const nxt = a.login_state !== "ok" ? '<span class="hint">不刷新</span>' : !r.on ? '<span class="hint">自动同步关着</span>'
      : r.current === a.nickname ? "正在同步…" : a.occupied ? "窗口开着，跳过" : a.next_in_min ? `约 ${a.next_in_min} 分钟后` : (r.skip ? `等待（${esc(r.skip)}）` : "马上");
    const res = a.last_result || "";
    return head + `<td>${esc(a.last_sync || "没同步过")}</td>
      <td>${nxt}${a.fresh && a.login_state === "ok" ? '<div class="hint">有新作品，按新作品频率</div>' : ""}</td>
      <td>${res.startsWith("error") ? `<span class="err">${esc(res.replace(/^error:\s*/, ""))}</span>` : esc(res.replace(/^ok:\s*/, "")) || "-"}</td></tr>`;
  }).join("") || `<tr><td colspan="7" class="hint">这里还没有账号</td></tr>`;
}
async function loadEvents() {
  const r = await apiTry(`/api/events?unread=${$("#evUnread").checked}`);
  if (!r) return;
  $("#evBody").innerHTML = r.events.map((e) => `<tr class="${e.read ? "" : "unread"}"><td>${esc(e.created_at)}</td>
      <td><span class="state ${EV_CLS[e.kind] || ""}">${EV_KIND[e.kind] || esc(e.kind)}</span></td>
      <td><b>${esc(e.title)}</b><div class="hint pre">${esc(e.body)}</div>${e.nickname && !e.title.includes(e.nickname) ? `<div class="hint">账号现在叫：${esc(e.nickname)}</div>` : ""}</td>
      <td class="hint">${e.sent ? esc(e.sent_note) : "发送中…"}</td>
      <td>${e.read ? "" : `<button class="btn ghost sm" data-ev-read="${e.id}">已读</button>`}</td></tr>`).join("")
    || `<tr><td colspan="5" class="hint">没有提醒</td></tr>`;
  $$("[data-ev-read]").forEach((b) => (b.onclick = async () => {
    await apiTry("/api/events/read", { method: "POST", body: JSON.stringify({ ids: [Number(b.dataset.evRead)] }) }); loadEvents(); load();
  }));
}
$("#mnSort").onchange = loadFlows;
$("#btnMnRefresh").onclick = loadFlows;
$("#btnAmRefresh").onclick = loadAccMon;
$("#evUnread").onchange = loadEvents;
$("#btnEvReadAll").onclick = async () => { await apiTry("/api/events/read", { method: "POST", body: JSON.stringify({ all: true }) }); loadEvents(); load(); };

// 设置：字段 id → 设置键
const SET_NUM = { setMinGap: "min_gap", setMaxGap: "max_gap", setKeepalive: "keepalive_hours", setLoginTtl: "login_ttl_hours",
  setMonMin: "monitor_min", setMonMax: "monitor_max", setFreshHours: "fresh_hours", setFreshMin: "fresh_min", setFreshMax: "fresh_max",
  setHotRate: "hot_rate", setHotLikes: "hot_likes", setHotComments: "hot_comments", setColdHours: "cold_hours", setColdViews: "cold_views" };
const SET_BOOL = { setNotifyNeed: "notify_need_you", setMonitorOn: "monitor_on", setNotifyOffline: "notify_offline", setNotifyFailed: "notify_task_failed",
  setNotifyRules: "notify_rules", setToast: "toast_on", setSound: "sound_on", setDirect: "direct_net",
  setNotifyReview: "notify_review", setNotifyComment: "notify_comment", setCommentsOn: "comments_on", setDailyOn: "daily_on" };
const RUN_KEYS = ["min_gap", "max_gap", "keepalive_hours", "login_ttl_hours"];
let WH_KINDS = {};
async function loadSettings() {
  const r = await apiTry("/api/settings");
  if (!r) return;
  SETTINGS = r.settings; WH_KINDS = r.webhook_kinds;
  for (const [id, k] of Object.entries(SET_NUM)) { const el = $("#" + id); el.value = SETTINGS[k]; const rg = r.ranges[k]; if (rg) { el.min = rg[0]; el.max = rg[1]; } }
  for (const [id, k] of Object.entries(SET_BOOL)) $("#" + id).checked = !!SETTINGS[k];
  showCat();
  $("#setDailyAt").value = SETTINGS.daily_at;
  renderBots(r.max_webhooks);
}
let botTimer = 0;
const botResult = {}; // 机器人 id → 最近一次测试结果
function renderBots(max) {
  const list = SETTINGS.webhooks;
  $("#botCount").textContent = `${list.length} 个${max && list.length >= max ? "，已到上限" : ""}`;
  $("#btnBotAdd").disabled = !!max && list.length >= max;
  $("#botList").innerHTML = list.map((b) => `<div class="bot" data-bot="${b.id}">
      <label class="chk" title="关掉后不给它发提醒"><input type="checkbox" data-bot-on ${b.on ? "checked" : ""} /></label>
      <div class="m"><div class="n">${esc(b.name || WH_KINDS[b.kind])} <span class="hint">${esc(WH_KINDS[b.kind])}</span></div>
        <div class="d">${b.broken ? '<span class="warn">密钥是在另一台电脑上存的，这里解不开，点「编辑」重新填</span>' : b.kind === "wecom_ai" ? `<span class="${b.link && b.link.state !== "ok" ? "warn" : ""}">${b.link ? esc(b.link.text) : "已关掉，没有连接"}</span> · ${b.openid ? `发到${b.target === "group" ? "群" : "和它的单聊"}` : '<span class="warn">还没选好发到哪，点「获取会话」</span>'}` : b.kind === "qq" ? `AppID ${esc(b.app_id)} · 发到${b.target === "group" ? "群" : "我的 QQ"} · ${b.openid ? "已选好会话" : '<span class="warn">还没选好发到哪，点「获取会话」</span>'}` : esc(b.url_hint) + (b.has_secret ? " · 有加签密钥" : "")}</div></div>
      ${b.link && ["bad", "kicked", "retry"].includes(b.link.state) ? `<button class="btn sm" data-bot-do="reconnect">重新连接</button>` : ""}
      ${b.kind === "qq" || b.kind === "wecom_ai" ? `<button class="btn sm" data-bot-do="listen">${b.openid ? "换会话" : "获取会话"}</button>` : ""}
      <button class="btn sm" data-bot-do="test">发测试消息</button><button class="btn sm" data-bot-do="edit">编辑</button><button class="btn sm danger" data-bot-do="del">删除</button>
      ${botResult[b.id] ? `<div class="res ${botResult[b.id].ok ? "" : "err"}">${esc(botResult[b.id].text)}</div>` : ""}</div>`).join("")
    || `<div class="hint" style="padding:12px 0">还没有机器人。点「新增机器人」，选平台、填密钥就能用。</div>`;
  $$("[data-bot]").forEach((row) => {
    const b = list.find((x) => x.id === row.dataset.bot);
    $("[data-bot-on]", row).onchange = async (e) => { await apiTry("/api/bots", { method: "POST", body: JSON.stringify({ ...b, on: e.target.checked }) }, e.target.checked ? "已打开" : "已关掉，不会再给它发"); loadSettings(); };
    $$("[data-bot-do]", row).forEach((x) => (x.onclick = () => botDo(x, b)));
  });
  clearTimeout(botTimer); // 正在连的过两秒再看一眼，连上了就换成「已连接」
  if (list.some((b) => b.link && b.link.state === "connecting")) botTimer = setTimeout(() => { if ($("#sub-settings-bots").offsetParent && !$("[data-bot-do]:disabled")) loadSettings(); }, 2000);
}
async function botDo(btn, b) {
  const act = btn.dataset.botDo, name = b.name || WH_KINDS[b.kind];
  if (act === "edit") return openBot(b);
  if (act === "del") {
    if (!(await askYes("删除机器人", `删除「${name}」？以后不会再给它发消息。`, "删除"))) return;
    delete botResult[b.id];
    await apiTry(`/api/bots/${b.id}`, { method: "DELETE" }, "已删除");
    return loadSettings();
  }
  btn.disabled = true;
  if (act === "listen") {
    toast(b.kind === "wecom_ai" ? "2 分钟内，在企业微信里给这个机器人发一句话。想发到群里，就在群里 @ 它发" : b.target === "group" ? "2 分钟内，在 QQ 群里 @ 这个机器人随便发一句" : "2 分钟内，用你的 QQ 给这个机器人发一句话");
    btn.textContent = "等你发一句…";
  } else btn.textContent = act === "test" ? "发送中…" : "正在连…";
  try {
    const r = await api(`/api/bots/${b.id}/${act}`, { method: "POST" });
    if (act === "reconnect") { delete botResult[b.id]; return loadSettings(); }
    if (r.confirm) {
      const c = r.confirm, where = c.target === "group" ? "一个群" : "单聊";
      if (!(await askYes("是你发的吗？", `收到一句话，来自${where}，发送人 ${c.who}${c.said ? `：\n「${c.said}」` : ""}\n\n确定后，提醒就发到这个${c.target === "group" ? "群" : "单聊"}。`, "是我发的"))) {
        botResult[b.id] = { ok: false, text: "没有绑定。要重新选，再点一次「获取会话」" };
        return loadSettings();
      }
      await api(`/api/bots/${b.id}/bind`, { method: "POST" });
    }
    botResult[b.id] = act === "listen" ? { ok: true, text: "会话已选好，可以发测试消息了" } : { ok: r.ok, text: r.ok ? "测试消息已发出，请到那边看一眼" : "没发出去：" + r.error };
  } catch (e) { botResult[b.id] = { ok: false, text: errText(e) }; }
  loadSettings();
}
const BOT_FORM = {
  wecom_ai: { appid: 1, appidLabel: "Bot ID", appidPh: "点后台的复制图标，再粘贴到这里", secret: "Secret", help: "企业微信里建好的智能机器人，打开「API 模式」，选「使用长连接」，点「保存」，再把 Bot ID 和 Secret 复制过来。请用复制图标，不要照着打：大写 I 和小写 l 看起来一样。同一个机器人只能连一个程序。" },
  feishu: { url: "机器人地址（webhook）", ph: "https://open.feishu.cn/open-apis/bot/v2/hook/…", secret: "签名密钥（开了「签名校验」才填）", help: "飞书群 → 设置 → 群机器人 → 添加「自定义机器人」，复制 webhook 地址。安全设置选「自定义关键词」的话，关键词填「大o狗分发版」。" },
  wecom: { url: "机器人地址（webhook）", ph: "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…", help: "企业微信群 → 添加群机器人（新版叫「消息推送」），复制 webhook 地址。地址里的 key 就是密钥，不用另外填。" },
  qq: { appid: 1, secret: "AppSecret", target: 1, help: "在 QQ 开放平台（q.qq.com）建一个机器人，「开发设置」里复制 AppID 和 AppSecret。保存后点「获取会话」，再在群里 @ 它一句，软件就知道发到哪了。QQ 群主动发消息，要群主或管理员在群里打开「机器人主动在群聊内发言」。" },
  dingtalk: { url: "机器人地址（webhook）", ph: "https://oapi.dingtalk.com/robot/send?access_token=…", secret: "加签密钥（选了「加签」才填）", help: "钉钉群 → 群设置 → 机器人 → 自定义。安全设置选「自定义关键词」的话，关键词填「大o狗分发版」。" },
  lark: { url: "机器人地址（webhook）", ph: "https://open.larksuite.com/open-apis/bot/v2/hook/…", secret: "签名密钥（开了「签名校验」才填）", help: "海外版飞书（Lark）的群机器人，用法和飞书一样。" },
};
let botEdit = null;
function openBot(b = null) {
  botEdit = { id: b?.id || "", kind: b?.kind || "feishu", old: b };
  $("#botTitle").textContent = b ? "编辑机器人" : "新增机器人";
  $("#botName").value = b?.name || ""; $("#botUrl").value = ""; $("#botSecret").value = ""; $("#botClear").checked = false;
  $("#botAppId").value = b?.app_id || ""; $("#botTarget").value = b?.target || "group"; $("#botErr").textContent = "";
  drawBot();
  $("#modalBot").classList.add("show");
}
function drawBot() {
  const f = BOT_FORM[botEdit.kind], b = botEdit.old;
  $("#botKinds").innerHTML = (b ? [b.kind] : Object.keys(BOT_FORM).filter((k) => k in WH_KINDS)).map((k) => `<div class="platform${k === botEdit.kind ? " on" : ""}" data-k="${k}">${esc(WH_KINDS[k])}</div>`).join("");
  $$("[data-k]", $("#botKinds")).forEach((x) => (x.onclick = () => { botEdit.kind = x.dataset.k; $("#botErr").textContent = ""; drawBot(); }));
  for (const [k, on] of [["url", f.url], ["appid", f.appid], ["secret", f.secret], ["target", f.target]]) $(`#modalBot [data-for=${k}]`).hidden = !on;
  $("#botAppIdLabel").textContent = f.appidLabel || "AppID"; $("#botAppId").placeholder = f.appidPh || "一串数字";
  $("#botUrlLabel").textContent = f.url || ""; $("#botUrl").placeholder = b?.url_hint ? "已保存，不改就留空" : f.ph || "";
  $("#botSecretLabel").textContent = f.secret || ""; $("#botSecret").placeholder = b?.has_secret ? "已保存，不改就留空" : "";
  $("#botClearRow").hidden = !(b?.has_secret && f.url);
  $("#botHelp").textContent = f.help;
}
$("#btnBotAdd").onclick = () => openBot();
$$("#modalBot [data-close]").forEach((x) => (x.onclick = () => $("#modalBot").classList.remove("show")));
once("#botSave", async () => {
  const qq = !!BOT_FORM[botEdit.kind].appid, old = botEdit.old;
  const target = $("#botTarget").value;
  const body = { id: botEdit.id, kind: botEdit.kind, name: $("#botName").value, url: qq ? "" : $("#botUrl").value, secret: BOT_FORM[botEdit.kind].secret ? $("#botSecret").value : "",
    clear_secret: $("#botClear").checked, app_id: $("#botAppId").value, target, openid: old && old.target === target ? old.openid || "" : "", on: old ? old.on : true };
  try { await api("/api/bots", { method: "POST", body: JSON.stringify(body) }); } catch (e) { $("#botErr").textContent = errText(e); return; }
  $("#modalBot").classList.remove("show");
  toast(qq && !body.openid ? "已保存。接着点「获取会话」选发到哪" : "已保存，可以点「发测试消息」试一下");
  await loadSettings();
});
function collectSettings(keys) {
  const out = {};
  for (const [id, k] of Object.entries(SET_NUM)) if (keys.includes(k) && $("#" + id).value.trim() !== "") out[k] = Number($("#" + id).value);
  for (const [id, k] of Object.entries(SET_BOOL)) if (keys.includes(k)) out[k] = $("#" + id).checked;
  if (keys.includes("daily_on") && $("#setDailyAt").value) out.daily_at = $("#setDailyAt").value;
  return out;
}
async function saveSettings(keys, hintSel) {
  let r = null;
  try {
    r = await api("/api/settings", { method: "PUT", body: JSON.stringify(collectSettings(keys)) });
    $(hintSel).textContent = r.hint;
    $(hintSel).classList.remove("err");
  } catch (e) {
    const msg = errText(e);
    $(hintSel).textContent = "没保存：" + msg;
    $(hintSel).classList.add("err");
    return null;
  }
  await loadSettings(); loadEnv(); load();
  return r;
}
once("#btnSaveRun", () => saveSettings(RUN_KEYS, "#runHint"));
const NOTIFY_KEYS = Object.values(SET_NUM).filter((k) => !RUN_KEYS.includes(k)).concat(Object.values(SET_BOOL)).filter((k) => k !== "direct_net");
const showCat = () => $$("[data-cat]").forEach((s) => { s.value = SETTINGS?.category_first || "life"; });
$$("[data-cat]").forEach((s) => { s.onchange = async () => { // B 站、微博共用一个，改了就存
  const r = await apiTry("/api/settings", { method: "PUT", body: JSON.stringify({ category_first: s.value }) });
  if (r) { SETTINGS = r.settings; toast("记住了，B 站和微博都按这个选"); }
  showCat();
}; });
$("#setDirect").onchange = async (e) => { // 这一项改了就存，不用点保存
  if (!(await apiTry("/api/settings", { method: "PUT", body: JSON.stringify({ direct_net: e.target.checked }) }))) e.target.checked = !e.target.checked;
};
once("#btnSaveNotify", () => saveSettings(NOTIFY_KEYS, "#notifyHint"));
once("#btnNotifyTest", async () => {
  if (!(await saveSettings(NOTIFY_KEYS, "#notifyHint"))) return; // 先存，测试的就是界面上看到的设置
  $("#notifyHint").textContent = "正在发送测试…";
  if (SETTINGS.sound_on) beep();
  const r = await apiTry("/api/notify/test", { method: "POST" });
  $("#notifyHint").textContent = r ? `测试结果：${r.note}` : "测试没发出去";
});

/* ---------- 杂项 ---------- */
/* ---------- T10 导航：顶部模块 + 左侧子页 ---------- */
const subOf = {}; // 每个模块记住上次停在哪个子页
function go(mod, sub) {
  if (!$(`#mod-${mod}`)) mod = "home";
  $$(".nav-item").forEach((n) => n.classList.toggle("active", n.dataset.mod === mod));
  $$(".module").forEach((m) => m.classList.toggle("active", m.id === `mod-${mod}`));
  const nav = $(`aside.subnav[data-mod="${mod}"]`);
  if (nav) {
    sub = sub || subOf[mod] || nav.querySelector(".sub").dataset.sub;
    if (!$(`#sub-${mod}-${sub}`)) sub = nav.querySelector(".sub").dataset.sub;
    subOf[mod] = sub;
    $$(".sub[data-sub]", nav).forEach((s) => s.classList.toggle("active", s.dataset.sub === sub));
    $$(`#mod-${mod} .subpage`).forEach((p) => p.classList.toggle("active", p.id === `sub-${mod}-${sub}`));
  }
  if (STATE.platforms) { renderBanners(); placeBack(); } // 刚打开、数据还没到时不画
  localStorage.setItem("lastView", sub ? `${mod}/${sub}` : mod);
  // T12：这两页的数据不在 /api/state 里，进页面时再拉（STATE 还没到时 load 完会再走一遍）
  if (mod === "publish" && sub === "drafts" && STATE.accounts) renderDrafts();
  if (mod === "publish" && sub === "taskstats") loadStats();
  // T13：作品数据也不在 /api/state 里
  if (mod === "works" && sub === "list" && STATE.accounts.length) loadWorks();
  if (mod === "stats") { loadDs(); loadBestCard(); }
  if (STATE.accounts.length) loadMore(`${mod}/${sub}`);
  // T15
  if (mod === "monitor") { ({ flow: loadFlows, accmon: loadAccMon, events: loadEvents })[sub]?.(); }
  if (mod === "settings" && (sub === "run" || sub === "notify" || sub === "bots" || sub === "proxy")) loadSettings();
}
$$(".nav-item").forEach((n) => (n.onclick = () => go(n.dataset.mod)));
$$("aside.subnav .sub[data-sub]").forEach((s) => (s.onclick = () => go(s.closest("aside").dataset.mod, s.dataset.sub)));
// 首页「下一步」等处的链接：data-go="publish/batch"（动态生成的也生效，所以挂在 document 上）
document.addEventListener("click", (ev) => {
  const a = ev.target.closest("[data-go]");
  if (!a) return;
  ev.preventDefault();
  const [to, view] = a.dataset.go.split(":"); // publish/tasks:today = 打开后按「今天完成」筛
  const [mod, sub] = to.split("/");
  if (mod === "publish" && sub === "tasks") { $("#taskFilter").value = view || ""; renderTasks(); }
  if (mod === "works") { scopeGroup = "all"; scopePlat = ""; scopeAcc = 0; renderScope(); renderWorksHint(); } // 首页数的是全部账号
  go(mod, sub);
  if (mod === "stats" && view) $(`#dsMetric [data-m=${view}]`)?.click();
});

/* ---------- T10 首页概览 ---------- */
function localDate() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}
function renderHome() {
  const acc = STATE.accounts, tasks = STATE.tasks;
  const ok = acc.filter(canUse).length;
  const expired = acc.filter((a) => !canUse(a));
  $("#stAccounts").textContent = acc.length;
  $("#stAccountsSub").textContent = acc.length ? `可以发布 ${ok} · 需扫码 ${acc.length - ok}` : "还没有账号";
  const sum = (k) => acc.reduce((s, a) => s + (a[k] || 0), 0);
  const known = acc.filter((a) => a.profile_at).length;
  $("#stWorks").textContent = known ? fmtNum(sum("works")) : "—";
  $("#stFans").textContent = known ? fmtNum(sum("fans")) : "—";
  const src = known ? `${known}/${acc.length} 个账号已读到资料` : "扫码登录后自动读取";
  $("#stWorks").nextElementSibling.textContent = src;
  $("#stFans").nextElementSibling.textContent = src;
  $("#stAssets").textContent = STATE.assets.length;
  const lost = STATE.assets.filter((a) => a.missing).length;
  $("#stAssetsSub").textContent = lost ? `${lost} 个原文件找不到了` : "";
  const cnt = (s) => tasks.filter((t) => t.state === s).length;
  const pending = cnt("queued") + cnt("paused") + cnt("ready");
  $("#stPending").textContent = pending;
  $("#stPendingSub").textContent = `排队 ${cnt("queued")} · 暂停 ${cnt("paused")}`;
  const today = localDate();
  const isToday = (t) => (t.updated_at || "").startsWith(today);
  $("#stDoneToday").textContent = tasks.filter(doneToday).length;
  $("#stFailToday").textContent = `今天失败 ${tasks.filter((t) => t.state === "failed" && isToday(t)).length}`;
  $("#homeUpdated").textContent = `更新于 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;

  const todo = [];
  expired.forEach((a) => todo.push(`<div class="item"><span class="dot ${accStatus(a).cls}"></span>
    <span>${platTag(a)}账号「${esc(a.nickname)}」${a.login_state === "expired" ? "登录已失效" : "还没登录"}</span>
    <button class="btn sm" data-home-login="${a.id}">扫码</button></div>`));
  acc.filter((a) => loginAge(a)?.warn).forEach((a) => todo.push(`<div class="item"><span class="dot busy"></span>
    <span>${platTag(a)}账号「${esc(a.nickname)}」${esc(fmtAge(a))}</span>
    <button class="btn sm" data-home-login="${a.id}">重新扫码</button></div>`));
  if (STATE.comments_unread) todo.push(`<div class="item"><span class="dot busy"></span><span>有 ${STATE.comments_unread} 条评论还没看</span>
    <a href="#" class="btn sm" data-go="works/comments">去看看</a></div>`);
  tasks.filter((t) => t.state === "done" && ["rejected", "limited"].includes(t.review_state)).slice(0, 3).forEach((t) => todo.push(`<div class="item"><span class="dot expired"></span>
    <span>${platTag(t)} · ${esc(t.nickname)}：${REVIEW[t.review_state]}${t.review ? `，${esc(t.review)}` : ""}</span><a href="#" class="btn sm" data-go="publish/tasks">去看看</a></div>`));
  const failed = cnt("failed");
  if (failed) todo.push(`<div class="item"><span class="dot expired"></span><span>${failed} 条任务失败</span>
    <a href="#" class="btn sm" data-go="publish/tasks:failed">去看看</a></div>`);
  tasks.filter((t) => t.live && ["ready", "check", "unsure", "verify"].includes(t.live.phase)).forEach((t) => todo.push(
    `<div class="item"><span class="dot busy"></span><span>${platTag(t)} · ${esc(t.nickname)}：${esc(t.live.message)}</span>
    <a href="#" class="btn sm" data-go="publish/tasks">去处理</a></div>`));
  if (pending && !STATE.worker) todo.push(`<div class="item"><span class="dot"></span><span>有 ${pending} 条任务在等，但队列没启动</span>
    <button class="btn sm" data-home-worker="1">启动队列</button></div>`);
  $("#homeTodo").innerHTML = todo.join("") || `<div class="hint">没有需要处理的事 👍</div>`;
  $$("[data-home-login]").forEach((b) => (b.onclick = () => startLogin(Number(b.dataset.homeLogin))));
  $$("[data-home-worker]").forEach((b) => (b.onclick = () => $("#btnWorker").click()));
}

/* ---------- T10 主题：浅色 / 深色 / 跟随系统 ---------- */
const darkMQ = window.matchMedia("(prefers-color-scheme: dark)");
function applyTheme(t) {
  if (!["light", "dark", "system"].includes(t)) t = "system";
  localStorage.setItem("theme", t);
  document.documentElement.dataset.theme = t === "system" ? (darkMQ.matches ? "dark" : "light") : t;
  $$("[data-theme-set]").forEach((b) => b.classList.toggle("on", b.dataset.themeSet === t));
}
darkMQ.addEventListener("change", () => { if (localStorage.getItem("theme") === "system") applyTheme("system"); });
$$("[data-theme-set]").forEach((b) => (b.onclick = () => { applyTheme(b.dataset.themeSet); remember({ theme: b.dataset.themeSet }); }));
applyTheme(localStorage.getItem("theme") || "system");
{
  const [m, s] = (localStorage.getItem("lastView") || "home").split("/");
  go(m, s);
}

$("#btnRefresh").onclick = async () => { await load(); if (!down) toast("已刷新"); };
$("#q").oninput = () => renderAccounts();
function esc(s) { return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
function toast(msg) {
  $$(".toast").forEach((x) => (x.style.display = "none")); // 只显示最新一条，不叠在一起
  const d = document.createElement("div");
  d.className = "toast";
  d.textContent = msg;
  Object.assign(d.style, {
    position: "fixed", left: "50%", ...(document.body.classList.contains("docked") ? { top: "58px" } : { bottom: "36px" }), transform: "translateX(-50%)",
    background: "#1f2328", color: "#fff", padding: "8px 14px", borderRadius: "8px",
    fontSize: "12px", zIndex: 99, maxWidth: "80vw", opacity: 0, transition: "opacity .2s",
  });
  document.body.appendChild(d);
  requestAnimationFrame(() => (d.style.opacity = 1));
  setTimeout(() => { d.style.opacity = 0; setTimeout(() => d.remove(), 250); }, Math.min(8000, 2200 + String(msg).length * 60)); // 字多的多留一会
}

/* ---------- T5 首启引导 / 版本 / 数据目录 ---------- */
let ENV = null;
async function loadEnv() {
  try { ENV = await api("/api/env"); } catch (e) { return; }
  $("#appVersion").textContent = "v" + ENV.version;
  $("#bjNow").textContent = ENV.beijing_now ? ` 现在 ${ENV.beijing_now.slice(5)}` : "";
  $("#envData").textContent = ENV.data_dir;
  $("#envSelectors").textContent = ENV.selectors;
  $("#envChrome").textContent = ENV.chrome_ok ? `本机 Chrome：${ENV.chrome}` : "未检测到 Google Chrome";
  renderDataMove();
  $("#homeVersion").textContent = "v" + ENV.version;
  $("#homeChrome").textContent = ENV.chrome_ok ? "本机 Chrome 已检测到" : "未检测到本机 Chrome";
  $("#homeBjNow").textContent = ENV.beijing_now || "-";
  renderBanners();
}
// 队列开着，但因为账号后台没关而发不出去的任务
const heldBack = () => !STATE.worker ? [] : STATE.tasks.filter((t) => t.state === "queued" && !t.live && accStatus(STATE.accounts.find((a) => a.id === t.account_id) || {}).open);
async function freeBacks(ids) { // 关掉这些账号的后台，任务自己接着发
  const r = await Promise.all(ids.map((id) => { failTabs.delete(id); if (backTab === id) backTab = null; return apiTry(`/api/accounts/${id}/close`, { method: "POST" }); }));
  if (r.every(Boolean)) toast("正在关后台，关好就会按顺序接着发");
  load();
  setTimeout(load, 1500);
}
function renderBanners() {
  const box = $("#banners");
  const items = [];
  if (ENV && !ENV.chrome_ok) {
    items.push(`<div class="banner warn">没检测到 Google Chrome。软件用本机 Chrome 登录和发布，不自带浏览器。
      请先到 <b>google.cn/chrome</b> 下载安装，装好后点 <button class="btn ghost sm" data-act="recheck">重新检测</button></div>`);
  }
  if (!STATE.accounts.length) {
    items.push(`<div class="banner">第一步：先添加账号并扫码。添加后会打开登录窗口，用手机扫码登录。
      <button class="btn primary sm" data-act="add">添加账号</button></div>`);
  }
  const ids = [...new Set(heldBack().map((t) => t.account_id))];
  if (ids.length) {
    items.push(`<div class="banner stop"><b>有 ${heldBack().length} 条任务停着没发</b><span>${ids.map((id) => platTag(STATE.accounts.find((a) => a.id === id))).join("、")} 的后台还开着，关掉才会发</span>
      <button class="btn primary sm" data-act="free">关掉后台，接着发</button></div>`);
  }
  const needs = STATE.tasks.filter(needsYou).reverse(), need = needs[0];
  if (need && !onRun()) items.push(`<div class="banner stop"><b>${needs.map((t) => esc(platOf(t).name)).join("、")} 等你处理</b><span>${esc(need.live.message)}</span><a href="#" class="btn primary sm" data-go="publish/run">去处理</a></div>`);
  const html = items.join("");
  if (box.dataset.html === html) return; // 没变就不重画，免得正要点的按钮被换掉
  box.innerHTML = box.dataset.html = html;
  box.querySelectorAll("[data-act=free]").forEach((b) => (b.onclick = () => freeBacks(ids)));
  box.querySelectorAll("[data-act=add]").forEach((b) => (b.onclick = () => $("#btnAddAccount").click()));
  box.querySelectorAll("[data-act=recheck]").forEach((b) => (b.onclick = async () => {
    await loadEnv();
    toast(ENV && ENV.chrome_ok ? "已检测到 Chrome" : "还是没找到 Chrome");
  }));
}
function renderDataMove() {
  const m = ENV.data_move || {};
  $("#dataMove").textContent = m.move_to ? `下次打开软件时搬到：${m.move_to}` : m.error ? `上次没有搬成，还在用原来的文件夹：${m.error}` : "";
  $("#btnMoveCancel").hidden = !m.move_to;
  $("#btnMoveData").textContent = m.move_to ? "现在重启并搬" : "换个文件夹";
}
once("#btnMoveData", async () => {
  if (!window.pywebview?.api?.pick) return toast("请用桌面图标打开的软件窗口来改");
  let to = ENV.data_move?.move_to;
  if (!to) {
    const [dir] = await window.pywebview.api.pick("folder");
    if (!dir) return;
    const r = await apiTry("/api/data-dir", { method: "POST", body: JSON.stringify({ path: dir }) });
    if (!r) return;
    to = r.to;
    await loadEnv();
  }
  if (await askYes("搬到新文件夹", `要重启软件才能搬。会搬到：${to}。先复制、核对，都对了才换过去，原来的文件夹会留着。账号不用重新扫码。`, "现在重启并搬")) window.pywebview.api.restart();
});
once("#btnMoveCancel", async () => { if (await apiTry("/api/data-dir", { method: "DELETE" }, "不搬了，还用现在的文件夹")) await loadEnv(); });
once("#btnExport", async () => {
  if (!window.pywebview?.api?.pick) return toast("请用桌面图标打开的软件窗口来导出");
  const [dir] = await window.pywebview.api.pick("folder");
  if (!dir) return;
  const r = await apiTry("/api/transfer/export", { method: "POST", body: JSON.stringify({ path: dir }) });
  if (r) await tellUser("导出好了", `存在：${r.path}。里面有 ${r.accounts} 个账号、${r.assets} 条素材记录、${r.tasks} 条发布记录，没有登录和密钥。`);
});
once("#btnImport", async () => {
  if (!window.pywebview?.api?.pick) return toast("请用桌面图标打开的软件窗口来导入");
  const [f] = await window.pywebview.api.pick("move");
  if (!f) return;
  const r = await apiTry("/api/transfer/import", { method: "POST", body: JSON.stringify({ path: f }) });
  if (!r) return;
  await load();
  await tellUser("导入好了", `有 ${r.accounts} 个账号、${r.assets} 条素材记录、${r.tasks} 条发布记录。账号要在这台电脑上重新扫码，视频要重新拖进来。队列没有启动。`);
});
$("#btnOpenData").onclick = async () => {
  try { await api("/api/open-data-dir", { method: "POST" }); }
  catch (e) { toast("打不开数据目录：" + e.message); }
};

load().then(() => { loadEnv(); refreshPage(); }); // 开着作品 / 监控页重启时，账号数据到了再拉一次
api("/api/settings").then((r) => { SETTINGS = SETTINGS || r.settings; showCat(); }).catch(() => {}); // T15：声音开关
setInterval(loadEnv, 60000); // 「现在北京时间」每分钟刷新
setInterval(() => load(true), 4000); // T2：Cookie 失效要在 5 秒内显示「需重扫」
// 后台标签页的定时器会被浏览器限流到约 1 分钟一次，切回来时立刻刷新，避免显示过期状态
document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
