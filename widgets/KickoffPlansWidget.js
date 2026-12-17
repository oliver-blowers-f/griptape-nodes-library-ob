// Plan review cards for Kickoff Review Plans.
//
// One card per shot: approve tick, the brief, the planner's summary, the tasks it will run in
// pipeline order (Cleanup and Object Replacement can be switched off or on), the object lines
// (editable, one per line), missing workflows, and the planner's questions. What the brief refers to is
// listed when it was found; what wasn't found gets a text box (a path, another shot, or a note).
// Every question has a reply box.
// Edits live in this widget's value; the node saves them into plans/<shot>.plan.json on the next run.

const STYLE = `
.kpw { font: 12px/1.35 -apple-system, "Segoe UI", sans-serif; color: #d6d6d6; background: #232323;
  border-radius: 6px; padding: 10px; min-width: 560px; }
.kpw * { box-sizing: border-box; }
.kpw-top { display: flex; align-items: center; gap: 8px; margin-bottom: 10px; }
.kpw-top .grow { flex: 1; color: #aaa; }
.kpw button { background: #3a3a3a; color: #e6e6e6; border: 1px solid #555; border-radius: 4px; padding: 4px 10px;
  font: inherit; cursor: pointer; }
.kpw button:hover { background: #474747; }
.kpw button.primary { background: #2d6a4f; border-color: #3f8f6b; }
.kpw-card { border: 1px solid #3c3c3c; border-left: 4px solid #555; background: #2a2a2a; border-radius: 5px;
  padding: 8px 10px; margin-bottom: 8px; }
.kpw-card.ok { border-left-color: #3fb84a; }
.kpw-head { display: flex; align-items: center; gap: 8px; }
.kpw-shot { font-weight: 600; font-size: 13px; color: #f0f0f0; }
.kpw-frames { color: #888; }
.kpw-badge { border-radius: 9px; padding: 1px 8px; font-size: 11px; }
.kpw-badge.high { background: #23432f; color: #7fd69a; }
.kpw-badge.medium { background: #4a3d1c; color: #e6c35c; }
.kpw-badge.low { background: #4d2323; color: #f08a8a; }
.kpw-head .grow { flex: 1; }
.kpw-approve { display: flex; align-items: center; gap: 5px; cursor: pointer; color: #cfcfcf; }
.kpw-brief { color: #9a9a9a; font-style: italic; margin: 4px 0 2px; }
.kpw-summary { margin: 2px 0 6px; }
.kpw-chips { display: flex; flex-wrap: wrap; align-items: center; gap: 4px; margin: 4px 0 6px; }
.kpw-chip { border-radius: 4px; padding: 2px 8px; background: #3b3b3b; color: #ddd; border: 1px solid #4a4a4a; }
.kpw-chip.always { background: #2e3a4a; border-color: #3d5068; }
.kpw-chip.opt { cursor: pointer; }
.kpw-chip.opt.on { background: #2d4a3a; border-color: #3f7a5a; }
.kpw-chip.opt.off { opacity: .45; text-decoration: line-through; }
.kpw-chip.wait { border-style: dashed; }
.kpw-chip.missing { background: #3a2626; border: 1px dashed #a05555; color: #f0a0a0; }
.kpw-arrow { color: #666; }
.kpw-lines { display: grid; grid-template-columns: 110px 1fr; gap: 4px 8px; align-items: start; margin-bottom: 4px; }
.kpw-lines label { color: #aaa; padding-top: 4px; }
.kpw textarea { width: 100%; min-height: 38px; resize: vertical; background: #1d1d1d; color: #e6e6e6;
  border: 1px solid #4a4a4a; border-radius: 3px; padding: 4px 6px; font: 12px/1.35 ui-monospace, Menlo, monospace;
  user-select: text; -webkit-user-select: text; }
.kpw-w { color: #f08a8a; margin: 2px 0 0 0; padding-left: 16px; }
.kpw-ref { color: #8fc7a2; margin: 2px 0; }
.kpw-need { border: 1px solid #6b5a24; background: #2f2a1c; border-radius: 4px; padding: 6px 8px; margin: 6px 0; }
.kpw-need.done { border-color: #3f7a5a; background: #24302a; }
.kpw-need.bad { border-color: #a05555; background: #332323; }
.kpw-need .why { color: #b5a671; margin-bottom: 4px; }
.kpw-need.done .why { color: #8fc7a2; }
.kpw-need.bad .why { color: #f0a0a0; }
.kpw input[type=text] { width: 100%; background: #1d1d1d; color: #e6e6e6; border: 1px solid #4a4a4a; border-radius: 3px;
  padding: 5px 6px; font: 12px/1.35 ui-monospace, Menlo, monospace; user-select: text; -webkit-user-select: text; }
.kpw-qa { margin: 6px 0; }
.kpw-qa .q { color: #e6c35c; margin-bottom: 3px; }
.kpw-qa.done .q { color: #9a9a9a; }
.kpw-hint { color: #888; font-size: 11px; margin: 2px 0 6px; }
.kpw-empty { color: #888; font-style: italic; padding: 12px; text-align: center; }
.kpw-foot { color: #888; font-size: 11px; margin-top: 4px; }
.kpw.disabled { opacity: .6; pointer-events: none; }
`;

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  for (const c of children) if (c) node.appendChild(c);
  return node;
}
const stop = (e) => e.stopPropagation();

export default function KickoffPlansWidget(container, props) {
  let { value, onChange, disabled } = props;
  value = value || {};
  const root = el("div", { class: "kpw nodrag nowheel" });
  container.appendChild(el("style", { text: STYLE }));
  container.appendChild(root);

  const plans = () => (Array.isArray(value.plans) ? value.plans : []);
  const label = (t) => (value.labels && value.labels[t]) || t;

  function commit(nextPlans) {
    if (disabled || !onChange) return;
    value = { ...value, plans: nextPlans };
    onChange(value);
    render();
  }
  function patch(i, change) {
    commit(plans().map((p, j) => (j === i ? { ...p, ...change } : p)));
  }

  // Typing in a box must not redraw the card: that would take the focus from the box clicked next.
  // Entries are found by their text in the current value, so two boxes filled in a row both stick.
  function patchEntry(i, list, key, id, change) {
    if (disabled || !onChange) return;
    value = { ...value, plans: plans().map((p, j) => (j === i
      ? { ...p, [list]: (p[list] || (list === "qa" ? (p.questions || []).map((question) => ({ question, answer: "" })) : [])).map((m) => (m[key] === id ? { ...m, ...change } : m)) } : p)) };
    onChange(value);
  }

  function toggleTask(i, plan, task) {
    const tasks = new Set(plan.tasks || []);
    const group = task === "replace" ? ["replace_look", "replace"] : [task];
    const on = group.every((t) => tasks.has(t));
    for (const t of group) (on ? tasks.delete(t) : tasks.add(t));
    const order = value.order || [];
    patch(i, { tasks: order.filter((t) => tasks.has(t)).concat([...tasks].filter((t) => !order.includes(t))) });
  }

  function chips(i, plan) {
    const tasks = new Set(plan.tasks || []);
    const optional = new Set(value.optional || ["cleanup", "replace"]);
    const order = value.order || [];
    const out = [];
    const add = (node) => {
      if (out.length) out.push(el("span", { class: "kpw-arrow", text: "→" }));
      out.push(node);
    };
    for (const t of order) {
      if (t === "replace_look") continue; // shown with Object Replacement
      const isOpt = optional.has(t);
      const hasLines = t === "cleanup" ? (plan.cleanup || []).length : t === "replace" ? (plan.replace || []).length : 0;
      if (t === "comp" || (!tasks.has(t) && !(isOpt && hasLines))) continue; // Compositing is always last, below
      const text = t === "replace" ? `${label("replace_look")} ⏸ → ${label("replace")}` : label(t);
      if (isOpt) {
        const on = tasks.has(t);
        add(el("span", {
          class: `kpw-chip opt ${on ? "on" : "off"}${t === "replace" ? " wait" : ""}`,
          text,
          title: on ? "Click to leave this task out" : "Click to run this task",
          onpointerdown: (e) => { stop(e); toggleTask(i, plan, t); },
        }));
      } else {
        add(el("span", { class: "kpw-chip always", text }));
      }
    }
    for (const m of plan.missing || []) {
      add(el("span", { class: "kpw-chip missing", text: `${m} (no workflow yet)`, title: "The artist agent builds a workflow for it. Compositing starts once you approve its result in Flow." }));
    }
    if (tasks.has("comp") || (plan.missing || []).length) add(el("span", { class: "kpw-chip always", text: label("comp") }));
    return el("div", { class: "kpw-chips" }, out);
  }

  function linesBox(i, plan, key, title) {
    const ta = el("textarea", { placeholder: "name: what to find" + (key === "replace" ? " | what to change it to" : "") });
    ta.value = (plan[key] || []).join("\n");
    ta.addEventListener("change", () => patch(i, { [key]: ta.value.split("\n").map((s) => s.trim()).filter(Boolean) }));
    for (const ev of ["pointerdown", "mousedown", "keydown", "wheel"]) ta.addEventListener(ev, stop);
    return [el("label", { text: title }), ta];
  }

  function replyBox(i, item) {
    const input = el("input", { type: "text", placeholder: "Your answer" });
    input.value = item.answer || "";
    const box = el("div", { class: "kpw-qa" + (item.answer ? " done" : "") }, [el("div", { class: "q", text: item.question }), input]);
    input.addEventListener("change", () => {
      const answer = input.value.trim();
      box.className = "kpw-qa" + (answer ? " done" : "");
      patchEntry(i, "qa", "question", item.question, { answer });
    });
    for (const ev of ["pointerdown", "mousedown", "keydown", "wheel", "paste"]) input.addEventListener(ev, stop);
    return box;
  }

  function needBox(i, item) {
    const input = el("input", { type: "text", placeholder: "Path to the file or frames, another shot (shot 30), or a note" });
    input.value = item.answer || "";
    input.addEventListener("change", () => {
      const answer = input.value.trim();
      box.className = "kpw-need";
      why.textContent = answer ? `“${item.mention}”: checked when you run the canvas` : `“${item.mention}”: ${item.why}. Where is it?`;
      patchEntry(i, "inputs", "mention", item.mention, { answer, status: "", detail: "" });
    });
    for (const ev of ["pointerdown", "mousedown", "keydown", "wheel", "paste"]) input.addEventListener(ev, stop);
    const state = { found: " done", note: " done", not_found: " bad" }[item.status] || "";
    const text = item.status === "found" ? `✓ “${item.mention}” found: ${item.detail}`
      : item.status === "note" ? `✓ “${item.mention}”: ${item.detail}`
      : item.status === "not_found" ? `✗ “${item.mention}” not found: ${item.detail}`
      : item.answer ? `“${item.mention}”: checked when you run the canvas`
      : `The brief mentions “${item.mention}”: ${item.why}. Where is it?`;
    const why = el("div", { class: "why", text });
    const box = el("div", { class: "kpw-need" + state }, [why, input]);
    return box;
  }

  function card(plan, i) {
    const tick = el("input", { type: "checkbox" });
    tick.checked = !!plan.approved;
    tick.addEventListener("change", () => patch(i, { approved: tick.checked }));
    tick.addEventListener("pointerdown", stop);
    const frames = plan.first_frame != null ? `${plan.first_frame}-${plan.last_frame} (${plan.frames} fr)` : "";
    const tasks = new Set(plan.tasks || []);
    const lines = [];
    if (tasks.has("cleanup") || (plan.cleanup || []).length) lines.push(...linesBox(i, plan, "cleanup", "Remove"));
    if (tasks.has("replace") || (plan.replace || []).length) lines.push(...linesBox(i, plan, "replace", "Replace"));
    const needs = plan.inputs || [];
    const qa = plan.qa || (plan.questions || []).map((question) => ({ question, answer: "" }));
    const open = needs.filter((m) => m.required !== false && !m.answer);
    return el("div", { class: "kpw-card" + (plan.approved ? " ok" : "") }, [
      el("div", { class: "kpw-head" }, [
        el("span", { class: "kpw-shot", text: plan.shot }),
        el("span", { class: "kpw-frames", text: frames }),
        plan.delivery ? el("span", { class: "kpw-frames", text: `delivers ${plan.delivery}` }) : null,
        el("span", { class: `kpw-badge ${plan.confidence || "medium"}`, text: plan.confidence || "medium" }),
        el("span", { class: "grow" }),
        el("label", { class: "kpw-approve" }, [tick, el("span", { text: "Approve" })]),
      ]),
      plan.brief ? el("div", { class: "kpw-brief", text: `“${plan.brief}”` }) : null,
      plan.summary ? el("div", { class: "kpw-summary", text: plan.summary }) : null,
      chips(i, plan),
      ...(plan.references || []).map((r) => el("div", { class: "kpw-ref", title: r.path, text: `✓ “${r.mention}” is ${r.name}` })),
      ...needs.map((m) => needBox(i, m)),
      plan.approved && open.length ? el("div", { class: "kpw-w", text: `Approved without ${open.map((m) => `“${m.mention}”`).join(", ")}. It will run, but the artist won't have it.` }) : null,
      lines.length ? el("div", { class: "kpw-lines" }, lines) : null,
      ...qa.map((q) => replyBox(i, q)),
      qa.length && lines.length ? el("div", { class: "kpw-hint", text: "The farm works from the Remove / Replace lines above. If your answer changes what to remove or replace, edit those lines too." }) : null,
      (plan.warnings || []).length ? el("ul", { class: "kpw-w" }, plan.warnings.map((q) => el("li", { text: q }))) : null,
    ]);
  }

  function render() {
    root.className = "kpw nodrag nowheel" + (disabled ? " disabled" : "");
    root.innerHTML = "";
    const list = plans();
    if (!list.length) {
      root.appendChild(el("div", { class: "kpw-empty", text: "No plans yet. Run the canvas: each shot gets a plan here." }));
      return;
    }
    const approved = list.filter((p) => p.approved).length;
    const all = el("button", { class: "primary", text: "Approve all", onpointerdown: (e) => { stop(e); commit(list.map((p) => ({ ...p, approved: true }))); } });
    const none = el("button", { text: "Clear", onpointerdown: (e) => { stop(e); commit(list.map((p) => ({ ...p, approved: false }))); } });
    root.appendChild(el("div", { class: "kpw-top" }, [
      el("span", { class: "grow", text: `${value.project ? value.project + ": " : ""}${approved} of ${list.length} shots approved` }),
      all, none,
    ]));
    list.forEach((p, i) => root.appendChild(card(p, i)));
    root.appendChild(el("div", { class: "kpw-foot", text: "⏸ waits for its approval in Flow. Run the canvas again to save edits and send approved shots to Flow." }));
  }

  render();
  return {
    cleanup() { container.innerHTML = ""; },
    update(next) {
      value = next.value || {};
      onChange = next.onChange;
      disabled = next.disabled;
      if (!root.contains(document.activeElement)) render();
    },
  };
}
