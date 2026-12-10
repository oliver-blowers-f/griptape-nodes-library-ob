// Shot table editor for Kickoff Project: the shot CSV as an editable table.
//
// One row per shot: plate path (#### pattern), brief, first/last frame; "More columns" adds
// elements folder, shot name override, colourspace and a per-shot spend cap. The Shot column shows
// the name Kickoff will give the row and whether the plate was found (from the node's csv_preview).
// The node writes the rows to shot_csv (or <working_dir>/shots.csv) when the canvas runs.

const BASIC = [
  ["plate_path", "Plate (#### pattern)", "wide"],
  ["brief", "Brief", "wide"],
  ["first_frame", "First", "num"],
  ["last_frame", "Last", "num"],
];
const MORE = [
  ["elements", "Elements folder", "mid"],
  ["shot", "Shot name", "mid"],
  ["colourspace", "Colourspace", "mid"],
  ["spend_cap_shot", "Cap $", "num"],
];
const ALL = [...BASIC, ...MORE].map((c) => c[0]);

const STYLE = `
.scw { font: 12px/1.3 -apple-system, "Segoe UI", sans-serif; color: #d6d6d6; background: #232323;
  border-radius: 6px; padding: 8px; min-width: 640px; }
.scw * { box-sizing: border-box; }
.scw table { width: 100%; border-collapse: collapse; table-layout: fixed; }
.scw th { text-align: left; color: #9a9a9a; font-weight: 500; padding: 3px 4px; border-bottom: 1px solid #3c3c3c; }
.scw td { padding: 2px 3px; vertical-align: top; border-bottom: 1px solid #2f2f2f; }
.scw th.n, .scw td.n { width: 22px; color: #777; text-align: right; }
.scw th.shot, .scw td.shot { width: 150px; }
.scw th.num { width: 56px; } .scw th.mid { width: 120px; } .scw th.x { width: 24px; }
.scw input, .scw textarea { width: 100%; background: #1d1d1d; color: #e6e6e6; border: 1px solid #3f3f3f;
  border-radius: 3px; padding: 3px 5px; font: inherit; user-select: text; -webkit-user-select: text; }
.scw textarea { resize: vertical; min-height: 24px; height: 24px; }
.scw input:focus, .scw textarea:focus { border-color: #6a8fd1; outline: none; }
.scw-shot { display: flex; align-items: center; gap: 5px; padding-top: 4px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.scw-dot { width: 8px; height: 8px; border-radius: 50%; flex: none; background: #666; }
.scw-dot.ok { background: #3fb84a; } .scw-dot.bad { background: #d9453b; }
.scw-src { color: #777; font-size: 10px; }
.scw-prob { color: #f08a8a; font-size: 11px; white-space: normal; }
.scw-del { cursor: pointer; color: #888; padding-top: 4px; text-align: center; }
.scw-del:hover { color: #f08a8a; }
.scw-bar { display: flex; gap: 8px; align-items: center; margin-top: 6px; }
.scw-bar .grow { flex: 1; color: #888; font-size: 11px; }
.scw button { background: #3a3a3a; color: #e6e6e6; border: 1px solid #555; border-radius: 4px; padding: 4px 10px; font: inherit; cursor: pointer; }
.scw button:hover { background: #474747; }
.scw label { display: flex; align-items: center; gap: 4px; color: #aaa; cursor: pointer; }
.scw.disabled { opacity: .6; pointer-events: none; }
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

export default function ShotCsvWidget(container, props) {
  let { value, onChange, disabled } = props;
  value = value || {};
  let more = false;
  const root = el("div", { class: "scw nodrag nowheel" });
  container.appendChild(el("style", { text: STYLE }));
  container.appendChild(root);

  const rows = () => (Array.isArray(value.rows) ? value.rows : []);
  const preview = () => ((value.csv_preview && value.csv_preview.rows) || []);

  function commit(nextRows) {
    if (disabled || !onChange) return;
    value = { ...value, rows: nextRows };
    onChange(value);
    render();
  }
  const blank = () => Object.fromEntries(ALL.map((k) => [k, ""]));

  function cell(i, key, kind) {
    const v = (rows()[i] || {})[key] ?? "";
    const input = kind === "wide" && key === "brief" ? el("textarea") : el("input", { type: "text" });
    input.value = v;
    if (key === "plate_path") input.placeholder = "/path/plate.####.exr";
    input.addEventListener("change", () => commit(rows().map((r, j) => (j === i ? { ...r, [key]: input.value.trim() } : r))));
    input.addEventListener("keydown", (e) => { stop(e); if (e.key === "Enter" && input.tagName === "INPUT") input.blur(); });
    for (const ev of ["pointerdown", "mousedown", "wheel", "paste", "copy"]) input.addEventListener(ev, stop);
    return el("td", {}, [input]);
  }

  function shotCell(i) {
    const p = preview().find((x) => x.row === i + 1);
    if (!p) return el("td", { class: "shot" }, [el("div", { class: "scw-shot" }, [el("span", { class: "scw-dot" }), el("span", { text: "…" })])]);
    const probs = (p.problems || []).join("; ");
    return el("td", { class: "shot", title: probs || `${p.shot} (${p.source})` }, [
      el("div", { class: "scw-shot" }, [
        el("span", { class: "scw-dot " + (p.ok ? "ok" : "bad") }),
        el("span", { text: p.shot || "?" }),
        p.source ? el("span", { class: "scw-src", text: p.source === "counter" ? "count" : p.source }) : null,
      ]),
      probs ? el("div", { class: "scw-prob", text: probs }) : null,
    ]);
  }

  function render() {
    root.className = "scw nodrag nowheel" + (disabled ? " disabled" : "");
    root.innerHTML = "";
    const cols = more ? [...BASIC, ...MORE] : BASIC;
    const head = el("tr", {}, [
      el("th", { class: "n", text: "#" }), el("th", { class: "shot", text: "Shot" }),
      ...cols.map(([k, t, kind]) => el("th", { class: kind, text: t })), el("th", { class: "x" }),
    ]);
    const body = rows().map((_, i) => el("tr", {}, [
      el("td", { class: "n", text: String(i + 1) }), shotCell(i),
      ...cols.map(([k, , kind]) => cell(i, k, kind)),
      el("td", {}, [el("div", { class: "scw-del", text: "✕", title: "Remove this row",
        onpointerdown: (e) => { stop(e); commit(rows().filter((__, j) => j !== i)); } })]),
    ]));
    root.appendChild(el("table", {}, [el("thead", {}, [head]), el("tbody", {}, body)]));
    const tick = el("input", { type: "checkbox" });
    tick.checked = more;
    tick.addEventListener("change", () => { more = tick.checked; render(); });
    tick.addEventListener("pointerdown", stop);
    const ok = preview().filter((p) => p.ok).length;
    root.appendChild(el("div", { class: "scw-bar" }, [
      el("button", { text: "+ Add shot", onpointerdown: (e) => { stop(e); commit([...rows(), blank()]); } }),
      el("label", {}, [tick, el("span", { text: "More columns" })]),
      el("span", { class: "grow", text: rows().length ? `${ok} of ${rows().length} plates found. Saved to the shot CSV when the canvas runs.` : "Add a shot, or pick a shot_csv to load one." }),
    ]));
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
