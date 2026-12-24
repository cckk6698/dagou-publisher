/* 0.23.0：各平台文案、封面制作、评论、发布日历、跨平台对比、最佳时间、日报。app.js 之后加载，用它的公共函数。 */
const openLink = (url) => (window.pywebview?.api?.open_link ? window.pywebview.api.open_link(url) : window.open(url, "_blank", "noopener"));
document.addEventListener("click", (e) => {
  const a = e.target.closest("[data-link]"), c = e.target.closest("[data-copy]");
  if (a) { e.preventDefault(); openLink(a.dataset.link); }
  if (c) { e.preventDefault(); navigator.clipboard.writeText(c.dataset.copy).then(() => toast("链接已复制"), () => toast("没复制上，点「打开」后在浏览器里复制")); }
});

/* ---------- 定时 ---------- */
const toPick = (s) => (/^\d{4}-\d\d-\d\d \d\d:\d\d$/.test(s) ? s.replace(" ", "T") : "");
$("#publishPick").onchange = () => { $("#publishAt").value = $("#publishPick").value.replace("T", " "); $("#publishAt").dispatchEvent(new Event("input")); };
$("#publishAt").addEventListener("input", () => { $("#publishPick").value = toPick($("#publishAt").value.trim()); renderSched(); });
let BEST = null; // /api/best-times
async function loadBest(quiet) {
  try { BEST = await api("/api/best-times"); } catch (e) { if (!quiet) toast(errText(e)); return; }
  renderSched();
}
const leadText = (m) => (m >= 60 ? `${Math.round(m / 6) / 10} 小时` : `${m} 分钟`);
function renderSched() {
  const ps = pickedPlats(), can = ps.filter((p) => p.sched), no = ps.filter((p) => !p.sched), at = $("#publishAt").value.trim();
  $("#schedRange").innerHTML = !ps.length ? "" : [can.length ? "平台能收的时间：" + can.map((p) => `${p.name} ${leadText(p.code === "sph" ? 10 : p.sched[0] + 20)}后到 ${p.sched[1]} 天内`).join("；") : "",
    no.length && at ? `<b class="warn">${no.map((p) => p.name).join("、")}现在不能定时，要分开发</b>` : ""].filter(Boolean).join("。");
  const tips = (BEST?.accounts || []).filter((a) => selectedAccounts.has(a.id) && a.next);
  $("#schedTips").innerHTML = tips.map((a) => `<button type="button" class="chip" data-at="${esc(a.next)}" title="${esc(a.tip)}">${platIcon(a.platform)}${esc(a.nickname)} 发得最好的时间：${esc(a.next.slice(5))}</button>`).join("")
    + (at ? '<button type="button" class="chip" data-at="">不定时，马上发</button>' : "");
  $$("[data-at]", $("#schedTips")).forEach((b) => (b.onclick = () => { $("#publishAt").value = b.dataset.at; $("#publishAt").dispatchEvent(new Event("input")); }));
}

/* ---------- 一份文案改成各平台的版本 ---------- */
let verState = {}, verFrom = ""; // 平台 → {title, descr, topics, notes, errors}；verFrom = 改的时候通用文案长什么样
const verBase = () => {
  const one = selectedAssets.length === 1 && STATE.assets.find((a) => a.id === selectedAssets[0]);
  return { title: $("#title").value.trim() || (one ? one.title : "{标题}"), descr: $("#descr").value, topics: $("#topics").value };
};
const verSig = () => JSON.stringify([$("#title").value, $("#descr").value, $("#topics").value]);
function clearVersions() { verState = {}; verFrom = ""; hidePlan(); renderVersions(); }
once("#btnAdapt", async () => {
  const ps = pickedPlats();
  if (!ps.length) return toast("先在上面选账号，才知道要改给哪些平台");
  if (descrVariants() > 1) return toast("描述里写了多条轮换，就不能再按平台改了。发的时候会自动按平台改字数");
  const b = verBase();
  if (!b.descr.trim() && !$("#title").value.trim() && !selectedAssets.length) return toast("先写标题或描述");
  const r = await api("/api/adapt", { method: "POST", body: JSON.stringify({ codes: ps.map((p) => p.code), ...b }) });
  verState = r.versions; verFrom = verSig();
  if ($("#shortTitle").value.trim() && verState.sph) verState.sph.title = $("#shortTitle").value.trim();
  hidePlan(); renderVersions(true);
});
let verDrawn = "";
function renderVersions(force) {
  const codes = pickedPlats().map((p) => p.code).filter((c) => verState[c]), missing = Object.keys(verState).length ? pickedPlats().filter((p) => !verState[p.code]) : [];
  $("#btnAdapt").textContent = codes.length ? "重新改一遍" : "按平台改好，给我看看";
  $("#btnVerClear").hidden = !Object.keys(verState).length;
  $("#verHint").innerHTML = !codes.length ? "同一份文案，自动改成各平台要的字数、标题位置和话题写法，改完你还能再调。不点也会自动改字数。"
    : [verFrom !== verSig() ? '<b class="warn">上面的文案又改过了，下面还是旧的，点「重新改一遍」</b>' : "下面每个平台发各自的版本，可以直接改。",
      missing.length ? `<b class="warn">${missing.map((p) => p.name).join("、")}是后来选的，还没有单独的版本，会用通用文案</b>` : ""].filter(Boolean).join(" ");
  const sig = codes.join();
  if (!force && sig === verDrawn) return;
  verDrawn = sig;
  $("#verList").innerHTML = codes.map((c) => {
    const p = platOf({ platform: c }), v = verState[c];
    return `<div class="ver-card" data-ver="${c}"><div class="gt">${platIcon(c)}${p.name}</div>
      ${c === "sph" || p.title_max ? `<label class="field"><span>${c === "sph" ? "短标题" : "标题"} <i class="hint" data-n="title"></i></span><input data-v="title" value="${esc(v.title)}" /></label>` : ""}
      <label class="field"><span>描述 <i class="hint" data-n="descr"></i></span><textarea data-v="descr" rows="4">${esc(v.descr)}</textarea></label>
      <label class="field"><span>话题 <i class="hint" data-n="topics"></i></span><input data-v="topics" value="${esc(v.topics)}" /></label>
      ${(v.errors || []).map((x) => `<div class="hint err">${esc(x)}</div>`).join("")}${(v.notes || []).map((x) => `<div class="hint">${esc(x)}</div>`).join("")}</div>`;
  }).join("");
  $$("[data-ver]").forEach((card) => {
    const c = card.dataset.ver, p = platOf({ platform: c });
    const count = () => {
      const n = (k) => [...(verState[c][k] || "")].length, tags = (verState[c].topics.match(/[^\s#＃,，、]+/g) || []).length, put = (k, t, bad) => { const e = $(`[data-n=${k}]`, card); if (e) { e.textContent = t; e.classList.toggle("warn", !!bad); } };
      put("title", c === "sph" ? "6~16 字，可以空着" : `${n("title")} / ${p.title_max} 字`, c !== "sph" && n("title") > p.title_max);
      put("descr", `${n("descr")} / ${p.descr_max} 字`, n("descr") > p.descr_max);
      put("topics", p.tags_max ? `${tags} / ${p.tags_max} 个` : `${tags} 个`, p.tags_max && tags > p.tags_max);
    };
    $$("[data-v]", card).forEach((el) => (el.oninput = () => { verState[c][el.dataset.v] = el.value; hidePlan(); count(); }));
    count();
  });
}
$("#btnVerClear").onclick = clearVersions;
["#title", "#descr", "#topics"].forEach((s) => $(s).addEventListener("input", () => renderVersions()));
const verOpts = () => Object.fromEntries(pickedPlats().filter((p) => verState[p.code]).map((p) => [p.code, { title: verState[p.code].title, descr: verState[p.code].descr, topics: verState[p.code].topics }]));
function restoreVersions(opts) {
  verState = {};
  for (const [c, o] of Object.entries(opts || {})) if (o.descr != null) verState[c] = { title: o.title || "", descr: o.descr, topics: o.topics || "", notes: [], errors: [] };
  verFrom = Object.keys(verState).length ? verSig() : ""; renderVersions(true);
}

/* ---------- 总检查 ---------- */
function checkCell(p) {
  const bad = (p.checks || []).filter((c) => !c.ok).sort((a, b) => a.tip - b.tip), good = (p.checks || []).filter((c) => c.ok);
  return bad.map((c) => `<div class="ck-row${c.tip ? "" : " bad"}"><b>${esc(c.name)}</b>${esc(c.text)}</div>`).join("")
    + (good.length ? `<details class="ck-ok"${bad.length ? "" : " open"}><summary>${bad.length ? "其他" : "全部"} ${good.length} 项没问题</summary>${good.map((c) => `<div class="ck-row"><b>${esc(c.name)}</b>${esc(c.text)}</div>`).join("")}</details>` : "");
}

/* ---------- 封面制作 ---------- */
const COVER = { asset: null, img: null, busy: false };
const COVER_STYLE = {
  bold: { name: "白字黑边", fill: "#fff", stroke: "#000", w: 0.16 }, yellow: { name: "黄字黑边", fill: "#ffe14a", stroke: "#000", w: 0.16 },
  bar: { name: "白字色块", fill: "#fff", box: "#e6452f" }, dark: { name: "黑字白底", fill: "#111", box: "#fff" },
};
const COVER_RATIO = { "3x4": [1080, 1440, "3:4　视频号、抖音、快手、小红书、微博"], "4x3": [1440, 1080, "4:3　B 站"], "16x9": [1440, 810, "16:9　横版，备用"] };
$("#cvStyle").innerHTML = Object.entries(COVER_STYLE).map(([k, s]) => `<option value="${k}">${s.name}</option>`).join("");
$("#cvPreview").innerHTML = Object.entries(COVER_RATIO).map(([k, r]) => `<figure><canvas data-r="${k}" width="${r[0]}" height="${r[1]}"></canvas><figcaption>${r[2]}</figcaption></figure>`).join("");
function openCover(a) {
  const v = $("#cvVideo");
  Object.assign(COVER, { asset: a, img: null });
  $("#cvName").textContent = a.title || a.path; $("#cvTitle").value = (a.title || "").replace(/[_#].*$/, "").slice(0, 20); $("#cvErr").textContent = "";
  $("#cvBar").hidden = false; $("#cvBar").value = 0; $("#cvTime").textContent = "0.0 秒";
  $("#modalCover").classList.add("show");
  v.src = `/api/assets/${a.id}/file`; v.load(); drawCovers();
}
function closeCover() { $("#modalCover").classList.remove("show"); const v = $("#cvVideo"); v.removeAttribute("src"); v.load(); if (COVER.img?.src?.startsWith("blob:")) URL.revokeObjectURL(COVER.img.src); COVER.img = null; }
$$("[data-cover-close]").forEach((b) => (b.onclick = closeCover));
$("#cvVideo").onloadedmetadata = (e) => { const d = e.target.duration; $("#cvBar").max = Math.max(0, d - 0.1); $("#cvBar").value = Math.min(1, d / 3); seekCover(); };
$("#cvVideo").onseeked = $("#cvVideo").onloadeddata = () => { // 报「跳好了」时那一帧可能还没画出来，过一会再画一遍
  drawCovers();
  [150, 600].forEach((ms) => setTimeout(() => $("#modalCover").classList.contains("show") && drawCovers(), ms));
};
$("#cvVideo").onerror = () => { if (!$("#cvVideo").getAttribute("src")) return; $("#cvBar").hidden = true; $("#cvErr").textContent = "这个视频的格式在这里放不出来，截不了图。可以点「用一张图片」，加上标题一样能做。"; };
function seekCover() { $("#cvVideo").currentTime = Number($("#cvBar").value); $("#cvTime").textContent = `${Number($("#cvBar").value).toFixed(1)} 秒`; }
$("#cvBar").oninput = () => { COVER.img = null; seekCover(); };
$("#cvImage").onchange = (e) => {
  const f = e.target.files[0]; e.target.value = "";
  if (!f) return;
  const im = new Image(); im.onload = () => { COVER.img = im; $("#cvErr").textContent = ""; drawCovers(); }; im.onerror = () => ($("#cvErr").textContent = "这张图片打不开"); im.src = URL.createObjectURL(f);
};
["#cvTitle", "#cvStyle", "#cvPos", "#cvSize"].forEach((s) => $(s).addEventListener("input", drawCovers));
function coverSource() {
  if (COVER.img) return [COVER.img, COVER.img.naturalWidth, COVER.img.naturalHeight];
  const v = $("#cvVideo");
  return v.readyState >= 2 && v.videoWidth ? [v, v.videoWidth, v.videoHeight] : null;
}
function wrapText(c, text, max) { // 按宽度换行；用户自己换的行保留
  const out = [];
  for (const para of text.split("\n")) {
    let line = "";
    for (const ch of para) { if (line && c.measureText(line + ch).width > max) { out.push(line); line = ch.trim(); } else line += ch; }
    if (line) out.push(line);
  }
  return out;
}
function drawCovers() {
  const src = coverSource(), text = $("#cvTitle").value.trim(), st = COVER_STYLE[$("#cvStyle").value], pos = $("#cvPos").value, scale = Number($("#cvSize").value);
  $$("#cvPreview canvas").forEach((cv) => {
    const c = cv.getContext("2d"), W = cv.width, H = cv.height;
    c.filter = "none"; c.fillStyle = "#222"; c.fillRect(0, 0, W, H);
    if (src) {
      const [im, w, h] = src, fill = Math.max(W / w, H / h), fit = Math.min(W / w, H / h), at = (k) => c.drawImage(im, (W - w * k) / 2, (H - h * k) / 2, w * k, h * k);
      if (fit / fill > 0.72) at(fill); // 比例差不多就铺满；差得多就补虚化边，不把人裁掉
      else { c.filter = "blur(28px) brightness(.75)"; at(fill * 1.08); c.filter = "none"; at(fit); }
    }
    if (!text) return;
    let size = Math.round(Math.min(W, H) * 0.12 * scale), lines;
    do { c.font = `900 ${size}px "Microsoft YaHei","PingFang SC",sans-serif`; lines = wrapText(c, text, W * 0.86); size -= 4; } while ((lines.length * size * 1.28 > H * 0.6 || lines.length > 4) && size > 24);
    size += 4;
    const lh = size * 1.28, top = pos === "top" ? H * 0.1 : pos === "mid" ? (H - lh * lines.length) / 2 : H * 0.9 - lh * lines.length;
    c.textAlign = "center"; c.textBaseline = "middle"; c.lineJoin = "round";
    lines.forEach((l, i) => {
      const y = top + lh * (i + 0.5);
      if (st.box) { const w = c.measureText(l).width + size * 0.6; c.fillStyle = st.box; c.fillRect((W - w) / 2, y - lh / 2, w, lh); }
      if (st.stroke) { c.strokeStyle = st.stroke; c.lineWidth = size * st.w; c.strokeText(l, W / 2, y); }
      c.fillStyle = st.fill; c.fillText(l, W / 2, y);
    });
  });
}
once("#cvSave", async () => {
  if (!coverSource()) return void ($("#cvErr").textContent = "画面还没出来，等一下，或点「用一张图片」");
  drawCovers();
  const images = Object.fromEntries($$("#cvPreview canvas").map((c) => [c.dataset.r, c.toDataURL("image/jpeg", 0.92)]));
  try { await api(`/api/assets/${COVER.asset.id}/cover`, { method: "POST", body: JSON.stringify({ images }) }); } catch (e) { $("#cvErr").textContent = errText(e); return; }
  closeCover(); hidePlan(); toast("封面做好了，发这个视频时会自动用上"); lastState = ""; load();
});

/* ---------- 评论 ---------- */
let cmtDraft = {}, cmtOpen = 0, cmtSeq = 0; // 正在写的回复，刷新时不丢
const REPLY_STATE = { sending: "正在回复…", done: "已回复", failed: "没发出去", unsure: "不确定发出没有" };
async function loadComments() {
  const seq = ++cmtSeq, r = await apiTry(`/api/comments?${new URLSearchParams({ account_ids: scopeIds().join(","), unread: $("#cmUnread").checked })}`);
  if (!r || seq !== cmtSeq) return;
  const inScope = scopeAccounts(), no = [...new Set(inScope.filter((a) => !r.accounts.find((x) => x.id === a.id)?.ok).map((a) => platOf(a).name))];
  $("#cmHint").innerHTML = "软件同步作品时，会顺便读评论数有变化的作品（最近十几条里的）。" + (no.length ? `${no.join("、")}的评论这里看不到。<a href="#" data-help="comments">为什么</a>` : "");
  if ($("#cmList").contains(document.activeElement) && document.activeElement.tagName === "TEXTAREA") return; // 正在打字，先不重画
  $("#cmList").innerHTML = r.comments.map((c) => `<div class="cm${c.mine || c.seen ? "" : " new"}" data-cm="${c.id}">
      ${c.avatar ? `<img class="avatar sm" src="${esc(c.avatar)}" referrerpolicy="no-referrer" loading="lazy" alt="" onerror="this.remove()" />` : ""}
      <div class="cm-b"><div><b>${esc(c.user_name || "（没有名字）")}</b>${c.mine ? ' <span class="state">自己</span>' : ""} <span class="hint">${esc(c.at || "")}${c.likes ? ` · 赞 ${c.likes}` : ""}</span></div>
        <div class="cm-t">${esc(c.text)}</div>
        ${c.subs.map((s) => `<div class="cm-s"><b>${esc(s.user_name)}</b>：${esc(s.text)}</div>`).join("")}
        ${c.replies > c.subs.length ? `<div class="hint">平台上共有 ${c.replies} 条回复</div>` : ""}
        <div class="hint">${platIcon(c.platform)}${esc(c.nickname)} ·「${esc((c.work || "没有文案").slice(0, 30))}」${c.url ? ` <a href="#" data-link="${esc(c.url)}">打开作品</a>` : ""}</div>
        ${c.reply_state ? `<div class="hint ${c.reply_state === "done" || c.reply_state === "sending" ? "" : "err"}">${REPLY_STATE[c.reply_state]}：「${esc(c.reply)}」${c.reply_error ? `。${esc(c.reply_error)}` : ""}</div>` : ""}
        ${cmtOpen === c.id ? `<div class="cm-r"><textarea rows="2" maxlength="100" placeholder="回复 ${esc(c.user_name)}">${esc(cmtDraft[c.id] || "")}</textarea>
          <div class="row end"><button class="btn ghost sm" data-cm-no>取消</button><button class="btn primary sm" data-cm-send>发出回复</button></div></div>` : ""}</div>
      <div class="cm-x">${c.reply_state === "sending" || cmtOpen === c.id ? "" : `<button class="btn sm" data-cm-reply>回复</button>`}${c.mine || c.seen ? "" : `<button class="btn ghost sm" data-cm-seen>看过了</button>`}</div></div>`).join("")
    || `<div class="hint">${$("#cmUnread").checked ? "没有还没看的评论" : "还没有评论。软件同步过作品后，有评论的会显示在这里"}</div>`;
  $$("[data-cm]").forEach((el) => {
    const id = Number(el.dataset.cm), ta = $("textarea", el), on = (s, f) => { const b = $(s, el); if (b) b.onclick = f; };
    if (ta) ta.oninput = () => (cmtDraft[id] = ta.value);
    on("[data-cm-reply]", async () => { document.activeElement.blur(); cmtOpen = id; await loadComments(); $(`[data-cm="${id}"] textarea`)?.focus(); });
    on("[data-cm-no]", () => { cmtOpen = 0; loadComments(); });
    on("[data-cm-seen]", async () => { await apiTry("/api/comments/seen", { method: "POST", body: JSON.stringify({ ids: [id] }) }); loadComments(); load(); });
    on("[data-cm-send]", async (e) => {
      e.target.disabled = true;
      if (!(await apiTry(`/api/comments/${id}/reply`, { method: "POST", body: JSON.stringify({ text: ta.value }) }, "正在后台打开评论页，回好了这里会显示"))) return void (e.target.disabled = false);
      cmtOpen = 0; delete cmtDraft[id]; loadComments(); pollReply();
    });
  });
  if (r.comments.some((c) => c.reply_state === "sending")) pollReply();
}
let replyTimer = 0;
function pollReply() { clearTimeout(replyTimer); replyTimer = setTimeout(() => { if ($("#sub-works-comments").classList.contains("active")) loadComments(); }, 4000); }
$("#cmUnread").onchange = loadComments;
$("#btnCmSeen").onclick = async () => { await apiTry("/api/comments/seen", { method: "POST", body: "{}" }); loadComments(); load(); };
$("#btnCmSync").onclick = () => $("#btnWorksSync").click();

/* ---------- 发布日历 ---------- */
let calStart = "";
const shiftDay = (d, n) => { const x = new Date(d + "T12:00:00"); x.setDate(x.getDate() + n); return `${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, "0")}-${String(x.getDate()).padStart(2, "0")}`; };
const CAL_KIND = { done: "已发", scheduled: "平台定时", queued: "软件里排着" };
async function loadCalendar() {
  const r = await apiTry(`/api/calendar?days=14&start=${calStart}`);
  if (!r) return;
  calStart = r.days[0];
  $("#calRange").textContent = `${r.days[0].slice(5)} 到 ${r.days[13].slice(5)}`;
  $("#calHead").innerHTML = "<tr><th>账号</th>" + r.days.map((d) => `<th class="${d === r.today ? "now" : ""}">${"日一二三四五六"[new Date(d + "T12:00:00").getDay()]}<div>${d.slice(5)}</div></th>`).join("") + "</tr>";
  $("#calBody").innerHTML = r.accounts.map((a) => `<tr><td class="cal-a">${platIcon(a.platform)}<span title="${esc(a.nickname)}">${esc(a.nickname)}</span>${a.synced ? "" : '<div class="hint">没同步过作品</div>'}</td>` + r.days.map((d) => {
    const list = a.days[d] || [], free = !list.length && d >= r.today;
    return `<td class="${d === r.today ? "now" : ""}">${list.slice(0, 4).map((x) => `<div class="cal-i ${x.kind}${x.bad ? " bad" : ""}"${x.url ? ` data-link="${esc(x.url)}"` : ""} title="${esc(`${x.at.slice(11)} ${CAL_KIND[x.kind]}：${x.title}`)}">${esc(x.at.slice(11))} ${esc(x.title.slice(0, 8))}</div>`).join("")}${list.length > 4 ? `<div class="hint">还有 ${list.length - 4} 条</div>` : ""}${free ? `<button class="cal-add" data-cal="${a.id}|${d}" title="给这一天排一条">＋</button>` : ""}</td>`;
  }).join("") + "</tr>").join("") || `<tr><td class="hint">还没有账号</td></tr>`;
  const near = r.accounts.map((a) => ({ a, n: r.days.filter((d) => d > r.today && d <= shiftDay(r.today, 3) && !a.days[d]).map((d) => d.slice(5)) })).filter((x) => x.n.length);
  $("#calFree").innerHTML = !near.length ? "" : "接下来三天空着的：" + near.map((x) => `${platIcon(x.a.platform)}${esc(x.a.nickname)} ${x.n.join("、")}`).join("；");
  $$("[data-cal]").forEach((b) => (b.onclick = async () => {
    const [id, day] = b.dataset.cal.split("|"), p = platOf(STATE.accounts.find((x) => x.id === Number(id)) || {});
    if (!BEST) await loadBest(true);
    const best = BEST?.accounts.find((x) => x.id === Number(id))?.best;
    selectedAccounts = new Set([Number(id)]); hidePlan();
    $("#publishAt").value = p.sched ? `${day} ${String(best ?? 20).padStart(2, "0")}:30` : ""; $("#publishAt").dispatchEvent(new Event("input"));
    renderAccPick(); go("publish", "batch"); toast(p.sched ? `已选好账号，时间先填了 ${$("#publishAt").value.slice(5)}，可以改` : `已选好账号。${p.name}现在不能定时`);
  }));
}
$("#calPrev").onclick = () => { calStart = shiftDay(calStart, -7); loadCalendar(); };
$("#calNext").onclick = () => { calStart = shiftDay(calStart, 7); loadCalendar(); };
$("#calNow").onclick = () => { calStart = ""; loadCalendar(); };

/* ---------- 跨平台对比 ---------- */
async function loadCompare() {
  const r = await apiTry("/api/compare");
  if (!r) return;
  $("#cpList").innerHTML = r.groups.map((g) => {
    const top = Math.max(1, ...g.works.map((w) => w.views));
    return `<div class="card"><div class="card-title">${esc(g.title || "没有文案")} <span class="hint">合计播放 ${fmtNum(g.views)}${g.best ? `，${PNAME(g.best)}最多` : ""}</span></div>
      <table class="table cp"><thead><tr><th>平台</th><th>播放</th><th>点赞</th><th>评论</th><th>转发</th><th>推荐 / 收藏</th><th>发表时间（北京）</th><th></th></tr></thead><tbody>${[...g.works].sort((a, b) => b.views - a.views).map((w) => {
        const no = platOf(w).no_counts || [], num = (k) => (no.includes(k) ? "—" : fmtNum(w[k]));
        return `<tr><td>${platTag(w)}<div class="hint">${esc(w.nickname)}</div></td><td class="cp-v"><i style="width:${(w.views / top) * 100}%"></i><span>${fmtNum(w.views)}</span></td><td>${num("likes")}</td><td>${num("comments")}</td><td>${num("forwards")}</td><td>${num("favs")}</td>
          <td>${esc(w.publish_at || "-")}${reviewText(w)}</td><td>${linkBtns(w.url)}</td></tr>`; }).join("")}</tbody></table></div>`;
  }).join("") || `<div class="card"><div class="hint">还没有能对比的。同一条视频发到两个以上平台，并且同步过作品，就会出现在这里。</div></div>`;
}
const REVIEW = { reviewing: "审核中", rejected: "审核没通过", limited: "平台限流" };
const reviewText = (w) => (w.review_state ? `<div class="hint ${w.review_state === "reviewing" ? "" : "err"}">${REVIEW[w.review_state]}${w.review && w.review !== REVIEW[w.review_state] ? `：${esc(w.review)}` : ""}</div>` : "");
const linkBtns = (url) => (url ? `<a href="#" data-link="${esc(url)}">打开</a> <a href="#" data-copy="${esc(url)}">复制链接</a>` : "");

/* ---------- 最佳时间 ---------- */
async function loadBestCard() {
  await loadBest();
  if (!BEST) return;
  $("#btBody").innerHTML = BEST.accounts.map((a) => {
    const top = Math.max(1, ...a.slots.map((s) => s.views)), by = Object.fromEntries(a.slots.map((s) => [s.h, s]));
    return `<div class="bt"><div class="bt-a">${platIcon(a.platform)}<b>${esc(a.nickname)}</b><div class="hint">${a.n} 条作品</div></div>
      <div class="bt-c">${Array.from({ length: 12 }, (_, i) => i * 2).map((h) => { const s = by[h]; return `<div class="bt-b${a.best === h ? " on" : ""}" title="${String(h).padStart(2, "0")}:00～${String(h + 2).padStart(2, "0")}:00${s ? `：${s.n} 条，播放中位数 ${s.views}` : "：没发过"}"><i style="height:${s ? Math.max(4, (s.views / top) * 46) : 0}px"></i><span>${h}</span></div>`; }).join("")}</div>
      <div class="bt-t">${a.need ? `要有 ${BEST.need} 条发满一天的公开作品才看得准，还差 ${a.need} 条。先换着时间段发，攒一攒数据` : esc(a.tip)}</div></div>`;
  }).join("") || '<div class="hint">还没有账号</div>';
}

/* ---------- 日报 ---------- */
once("#btnDailyPreview", async () => { const r = await api("/api/daily"); await tellUser(r.title, r.body); });

/* ---------- 接到原来的页面上 ---------- */
const MORE_PAGES = { "works/comments": loadComments, "works/compare": loadCompare, "publish/calendar": loadCalendar };
const loadMore = (view) => MORE_PAGES[view]?.();
function renderMore() { // 每次 load 完
  const n = STATE.comments_unread || 0, b = $("#cmBadge");
  b.textContent = n > 99 ? "99+" : n; b.hidden = !n;
  if (!BEST && STATE.accounts.length) { BEST = { accounts: [] }; loadBest(true); }
}
