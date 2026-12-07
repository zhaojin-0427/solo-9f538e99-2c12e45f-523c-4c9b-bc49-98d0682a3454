/* 分式方程演算页：全卷概览 + 按段加载，长作答不递归、不整卷塞进页面 */
(function () {
  const app = document.getElementById("app");
  const AID = Number(app.dataset.aid);
  const READONLY = app.dataset.readonly === "1";
  const STATE = {
    overview: null,
    segment: null,   // 当前段的完整数据
    sid: null,       // 当前段起点节点 id
    highlight: null, // 跳转后要高亮的节点 id
    flash: null,     // {text, good}
    busy: false,
  };
  let RO = READONLY;

  const STORAGE_KEY = `frac-attempt-${AID}-segment`;

  async function post(path, body) {
    const res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    return res.json();
  }

  function esc(s) {
    const d = document.createElement("div");
    d.textContent = String(s == null ? "" : s);
    return d.innerHTML;
  }

  const STATUS_ICON = { valid: "✔", invalid: "✘", stale: "⟳" };
  const ANS_TYPE_LABEL = {
    finite: "具体解",
    empty: "无解（空集）",
    identity: "恒等式（解集 = 定义域）",
    cofinite: "定义域内除去若干点",
  };

  function answerText(ans) {
    if (!ans) return "";
    if (ans.type === "empty") return "无解（空集）";
    if (ans.type === "identity") return "恒等式（解集 = 定义域）";
    if (ans.type === "cofinite") return "定义域内除去 x = " + ans.values.join("、");
    return "x = " + ans.values.join("、");
  }

  function storedSegment() {
    try {
      const v = Number(localStorage.getItem(STORAGE_KEY));
      return Number.isFinite(v) && v > 0 ? v : null;
    } catch (e) {
      return null;
    }
  }

  function rememberSegment(sid) {
    try { localStorage.setItem(STORAGE_KEY, String(sid)); } catch (e) { /* 忽略 */ }
    const url = new URL(window.location.href);
    url.searchParams.set("segment", String(sid));
    history.replaceState(null, "", url.toString());
  }

  function segMeta(sid) {
    const o = STATE.overview;
    if (!o) return null;
    return o.segments.find((m) => m.id === sid) || null;
  }

  async function fetchOverview() {
    const res = await fetch(`/api/attempts/${AID}/overview`);
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  async function fetchSegment(sid) {
    const res = await fetch(`/api/attempts/${AID}/segments/${sid}`);
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  async function goSegment(sid, highlight) {
    STATE.sid = sid;
    STATE.highlight = highlight || null;
    STATE.segment = (await fetchSegment(sid)).segment;
    rememberSegment(sid);
  }

  async function refresh() {
    STATE.overview = await fetchOverview();
    RO = READONLY || !!STATE.overview.attempt.submitted;
    const known = STATE.overview.segments.some((m) => m.id === STATE.sid);
    if (!known) {
      const fromUrl = Number(new URL(window.location.href).searchParams.get("segment"));
      STATE.sid = (fromUrl && STATE.overview.segments.some((m) => m.id === fromUrl))
        ? fromUrl
        : (storedSegment() && STATE.overview.segments.some((m) => m.id === storedSegment()))
          ? storedSegment()
          : STATE.overview.first_segment_id;
    }
    STATE.segment = (await fetchSegment(STATE.sid)).segment;
    rememberSegment(STATE.sid);
    render();
  }

  // ------------------------------------------------------------ 渲染

  function progressHtml(o) {
    const p = o.progress;
    return `<div class="progress">变形步骤 ${p.steps_valid}/${p.steps_total} 正确
      ${p.steps_bad ? `（${p.steps_bad} 个未通过/已失效）` : ""}
      · 末支答案 ${p.leaves_correct}/${p.leaves_total} 正确
      ${p.leaves_bad ? `（${p.leaves_bad} 个未通过/未填/已失效）` : ""}
      · 全卷共 ${o.segments.length} 段，每段至多 ${o.segment_size} 步</div>`;
  }

  function jumpButtons(o) {
    if (RO) return "";
    const j = o.jump || {};
    const items = [
      ["first_bad_step", "跳到未通过的步骤"],
      ["first_unanswered_leaf", "跳到未答末支"],
      ["first_bad_leaf", "跳到未通过的答案"],
    ];
    const btns = items
      .filter(([k]) => j[k])
      .map(([k, label]) =>
        `<button class="small ghost" data-action="jump" data-seg="${j[k].segment_id}" data-node="${j[k].node_id}">${label}</button>`)
      .join(" ");
    return btns
      ? `<div class="jumpbar">按全卷进度直接跳转：${btns}</div>`
      : "";
  }

  function segmentIndexHtml(o) {
    const chips = o.segments.map((m) => {
      const active = m.id === STATE.sid ? " active" : "";
      const bad = m.step_bad || m.leaf_bad;
      const tag = bad ? `<span class="tag warn">${m.step_bad ? m.step_bad + " 步未通过 " : ""}${m.leaf_bad ? m.leaf_bad + " 支未过" : ""}</span>` : "";
      const cond = m.cond_text ? `<span class="chip-cond">${esc(m.cond_text)}</span>` : "";
      return `<a href="#" class="seg-chip${active}" data-action="seg" data-seg="${m.id}"
              title="第 ${m.index + 1} 段 · ${m.node_count} 步">#${m.index + 1}${cond}${tag}</a>`;
    }).join("");
    return `<div class="segindex">${chips}</div>`;
  }

  function lineHtml(n) {
    const cls = n.step_status === "invalid" ? "invalid"
      : n.step_status === "stale" ? "stale" : "valid";
    let h = `<div class="line ${cls}${n.id === STATE.highlight ? " highlight" : ""}"
                  data-node="${n.id}">`;
    if (n.cond_text) h += `<div><span class="badge">分支：${esc(n.cond_text)}</span></div>`;
    if (n.prev_eq_html)
      h += `<div class="prev-eq">上一步等式：${n.prev_eq_html}</div>`;
    h += `<div class="eqline">${n.eq_html}</div>`;
    h += `<div class="meta">当前定义域：${esc(n.domain_text)}`;
    if (n.conds_text.length) h += `；沿途分支条件：${esc(n.conds_text.join("，"))}`;
    h += `</div>`;
    if (n.step_message)
      h += `<div class="status ${n.step_status}">${STATUS_ICON[n.step_status] || ""} ${esc(n.step_message)}</div>`;

    if (n.is_leaf) {
      h += `<div class="answer-box">`;
      if (n.leaf_answer) {
        const st = n.leaf_status || "";
        h += `<div>本支解集答案：<b>${esc(answerText(n.leaf_answer))}</b></div>`;
        if (n.leaf_message)
          h += `<div class="status ${st === "correct" ? "valid" : st}">${st === "correct" ? "✔" : st === "stale" ? "⟳" : "✘"} ${esc(n.leaf_message)}</div>`;
      } else {
        h += `<div class="muted">尚未填写本支解集</div>`;
      }
      if (!RO) {
        const cur = n.leaf_answer || { type: "finite", values: [] };
        h += `<form class="ans-form" data-nid="${n.id}" style="margin-top:6px">
          <select name="type">
            ${["finite", "empty", "identity", "cofinite"]
              .map((t) => `<option value="${t}" ${cur.type === t ? "selected" : ""}>${ANS_TYPE_LABEL[t]}</option>`)
              .join("")}
          </select>
          <input type="text" name="values" placeholder="如 1, -3/2（多个解用逗号分隔）"
                 value="${esc((cur.values || []).join(", "))}" style="min-width:240px">
          <button type="submit" class="small">提交本支答案</button>
        </form>`;
      }
      h += `</div>`;
    }

    if (!RO) {
      h += `<div class="actions">`;
      if (n.is_leaf) {
        h += `<button class="small ghost" data-action="toggle" data-target="rw-${n.id}">改写这一步</button>`;
        h += `<button class="small ghost" data-action="toggle" data-target="sp-${n.id}">按 x = a 分类讨论</button>`;
      }
      if (n.kind === "rewrite") {
        h += `<button class="small ghost" data-action="toggle" data-target="ed-${n.id}">编辑本步</button>`;
        h += `<button class="small danger" data-action="del" data-nid="${n.id}">删除本步及后续</button>`;
      }
      if (n.child_count === 2) {
        h += `<button class="small ghost" data-action="toggle" data-target="es-${n.id}">修改分界值</button>`;
        h += `<button class="small danger" data-action="delkids" data-nid="${n.id}">撤销分类讨论</button>`;
      }
      if (n.child_count === 1) {
        h += `<button class="small danger" data-action="delkids" data-nid="${n.id}">删除后续步骤</button>`;
      }
      if (n.step_status === "stale") {
        h += `<button class="small" data-action="revalidate" data-nid="${n.id}">重判本步</button>`;
      }
      if (n.is_leaf && n.leaf_status === "stale") {
        h += `<button class="small" data-action="revalidate" data-nid="${n.id}">重判答案</button>`;
      }
      h += `</div>`;

      h += `<div class="inline-form" id="rw-${n.id}">
        <form class="rw-form" data-nid="${n.id}">
          新方程：
          <input type="text" name="p" placeholder="分子 P，如 (x-1)(x-2)" required> /
          <input type="text" name="q" placeholder="分母 Q，如 (x-2)(x+3)" required> = 0
          <button type="submit" class="small">判定这一步</button>
        </form></div>`;
      h += `<div class="inline-form" id="sp-${n.id}">
        <form class="sp-form" data-nid="${n.id}">
          按有理数 a 分类（一支 x = a，另一支 x ≠ a）：a =
          <input type="text" name="value" placeholder="如 2 或 -3/2" required>
          <button type="submit" class="small">分成两支</button>
        </form></div>`;
      h += `<div class="inline-form" id="ed-${n.id}">
        <form class="ed-form" data-nid="${n.id}">
          修改本步等式（下游旧判定将失效）：
          <input type="text" name="p" value="${esc(n.p_text)}" required> /
          <input type="text" name="q" value="${esc(n.q_text)}" required> = 0
          <button type="submit" class="small">保存并重判</button>
        </form></div>`;
      h += `<div class="inline-form" id="es-${n.id}">
        <form class="es-form" data-nid="${n.id}">
          新的分界值 a（两分支子树内的旧判定将失效）：
          <input type="text" name="value" value="${esc(n.split_value || "")}" required>
          <button type="submit" class="small">保存</button>
        </form></div>`;
    }
    return h + `</div>`;
  }

  function navHtml(seg) {
    const parts = [];
    const meta = segMeta(seg.id);
    if (meta && meta.prev_id) {
      parts.push(`<button class="small ghost" data-action="seg" data-seg="${meta.prev_id}">← 上一段</button>`);
    }
    parts.push(`<span class="muted">第 ${seg.index + 1} / ${seg.total} 段</span>`);
    seg.next_segments.forEach((n) => {
      const label = n.cond_text ? `下一段（${n.cond_text}）→` : "下一段 →";
      parts.push(`<button class="small" data-action="seg" data-seg="${n.id}">${esc(label)}</button>`);
    });
    if (!seg.next_segments.length) {
      parts.push(`<span class="muted">本支到此结束（末支）</span>`);
    }
    return `<div class="segnav">${parts.join(" ")}</div>`;
  }

  function render() {
    const o = STATE.overview;
    const seg = STATE.segment;
    const submitted = !!o.attempt.submitted;
    let h = "";
    h += `<div class="banner">
      <div><b>${esc(o.problem.title)}</b>（${esc(o.attempt.student)}）
        ${RO ? `<span class="tag ${submitted ? "ok" : "draft"}">${submitted ? "已交卷 · 只读" : "只读查看"}</span>` : ""}</div>
      <div class="eqline">${o.problem.eq_html}</div>
      <div class="meta">原题定义域：${esc(o.problem.domain_text)}</div>
      ${progressHtml(o)}
      ${submitted ? `<div class="muted">交卷时间：${esc(o.attempt.submitted_at || "")} · 原题解集：<b>${esc(o.attempt.final_text || "—")}</b></div>` : ""}
      ${RO ? "" : `
      <div style="margin-top:8px">
        <button id="submit-btn" ${o.progress.can_submit ? "" : "disabled"}>交卷并汇总解集</button>
        <button id="reval-all-btn" class="ghost">重判所有失效步骤</button>
      </div>${jumpButtons(o)}`}
    </div>`;

    if (STATE.flash) {
      h += `<div class="banner ${STATE.flash.good ? "done" : ""}" style="${STATE.flash.good ? "" : "background:#fdeaea;border-color:#f0b4b4"}">${esc(STATE.flash.text)}</div>`;
    }

    h += `<div class="card segcard">`;
    h += `<div class="meta">分段目录（点段号可在长作答中任意跳转）：</div>`;
    h += segmentIndexHtml(o);
    h += navHtml(seg);
    if (seg.cond_text)
      h += `<div><span class="badge">本段落在分支：${esc(seg.cond_text)}</span></div>`;
    if (seg.path && seg.path.length) {
      h += `<div class="meta">整条分支路径（从原题起）：${seg.path
        .map((p) => `<span class="badge">${esc(p.cond_text)}</span>`).join(" → ")}</div>`;
    }
    h += `<div id="segment">${seg.nodes.map(lineHtml).join("")}</div>`;
    h += navHtml(seg);
    h += `</div>`;

    app.innerHTML = h;

    if (!submitted && !RO) {
      const sbtn = document.getElementById("submit-btn");
      if (sbtn) sbtn.addEventListener("click", onSubmit);
      const rbtn = document.getElementById("reval-all-btn");
      if (rbtn) rbtn.addEventListener("click", onRevalidateAll);
    }
    if (STATE.highlight) {
      const el = document.querySelector(`[data-node="${STATE.highlight}"]`);
      if (el && el.scrollIntoView) el.scrollIntoView({ block: "center" });
    }
  }

  async function run(promise, okGood, navHint) {
    if (STATE.busy) return;
    STATE.busy = true;
    try {
      const data = await promise;
      if (data.error) {
        STATE.flash = { text: data.error, good: false };
      } else {
        STATE.flash = data.message ? { text: data.message, good: !!okGood } : null;
        if (data.valid === false || data.correct === false)
          STATE.flash = { text: data.message, good: false };
      }
      await refresh();
      // 在节点 navHint 上新增改写/分类后，若新内容另起了一段，直接跳到该段，
      // 从长卷末尾继续作答时不必手动翻页。
      if (navHint && data.ok !== false) {
        const born = STATE.overview.segments.find(
          (m) => m.first_parent_id === navHint);
        if (born) await goSegment(born.id);
      }
      render();
      if (!STATE.highlight) {
        const el = document.querySelector(".container .banner:nth-child(2)");
        if (el && el.scrollIntoView) el.scrollIntoView({ block: "nearest" });
      }
    } catch (e) {
      STATE.flash = { text: "刷新失败：" + (e.message || e), good: false };
      render();
    } finally {
      STATE.busy = false;
    }
  }

  async function onSubmit() {
    const data = await post(`/api/attempts/${AID}/submit`, {});
    if (data.error) {
      STATE.flash = { text: data.error, good: false };
      render();
      return;
    }
    STATE.flash = {
      text: `交卷成功！原题解集：${data.final_text}` +
        (data.consistent ? "" : "（警告：与原题直接求解不一致，请联系老师）"),
      good: true,
    };
    await refresh();
  }

  async function onRevalidateAll() {
    const data = await post(`/api/attempts/${AID}/revalidate_all`, {});
    STATE.flash = data.error
      ? { text: data.error, good: false }
      : { text: `已就地重判 ${data.revalidated} 处${data.skipped ? `，${data.skipped} 处因上游未通过被跳过` : ""}`, good: true };
    await refresh();
  }

  // 按钮事件
  app.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-action]");
    if (!btn) return;
    e.preventDefault();
    const act = btn.dataset.action;
    const nid = Number(btn.dataset.nid);
    if (act === "toggle") {
      const el = document.getElementById(btn.dataset.target);
      if (el) el.classList.toggle("open");
      return;
    }
    if (act === "seg") {
      try {
        await goSegment(Number(btn.dataset.seg));
        render();
      } catch (err) {
        STATE.flash = { text: "加载该段失败：" + (err.message || err), good: false };
        render();
      }
      return;
    }
    if (act === "jump") {
      try {
        await goSegment(Number(btn.dataset.seg), Number(btn.dataset.node));
        render();
      } catch (err) {
        STATE.flash = { text: "跳转失败：" + (err.message || err), good: false };
        render();
      }
      return;
    }
    if (act === "del") {
      if (!confirm("确定删除本步及其全部后续演算？")) return;
      await run(post(`/api/nodes/${nid}/delete`, { attempt_id: AID }));
    } else if (act === "delkids") {
      if (!confirm("确定删除该步骤的全部后续（含分支）？")) return;
      await run(post(`/api/nodes/${nid}/delete_children`, { attempt_id: AID }));
    } else if (act === "revalidate") {
      await run(post(`/api/nodes/${nid}/revalidate`, { attempt_id: AID }), true);
    }
  });

  // 表单事件
  app.addEventListener("submit", async (e) => {
    const f = e.target;
    const nid = Number(f.dataset.nid);
    e.preventDefault();
    const fd = new FormData(f);
    if (f.classList.contains("rw-form")) {
      await run(post(`/api/nodes/${nid}/rewrite`, {
        attempt_id: AID, p: fd.get("p"), q: fd.get("q"),
      }), true, nid);
    } else if (f.classList.contains("sp-form")) {
      // 分类后两个分支各起新段，不自动跳进某一支，交由分段导航选择
      await run(post(`/api/nodes/${nid}/split`, {
        attempt_id: AID, value: fd.get("value"),
      }), true);
    } else if (f.classList.contains("ed-form")) {
      if (!confirm("修改本步等式后，下游受影响的旧判定将失效。继续？")) return;
      await run(post(`/api/nodes/${nid}/edit`, {
        attempt_id: AID, p: fd.get("p"), q: fd.get("q"),
      }), true);
    } else if (f.classList.contains("es-form")) {
      if (!confirm("修改分界值后，两个分支子树内的旧判定将失效。继续？")) return;
      await run(post(`/api/nodes/${nid}/edit_split`, {
        attempt_id: AID, value: fd.get("value"),
      }), true);
    } else if (f.classList.contains("ans-form")) {
      await run(post(`/api/nodes/${nid}/answer`, {
        attempt_id: AID, type: fd.get("type"), values: fd.get("values"),
      }), true);
    }
  });

  refresh().catch((e) => {
    app.innerHTML = `<p class="msg bad">加载失败：${esc(e.message || e)}</p>`;
  });
})();
