// Nuke Shuffle2-style editor for the EXR Shuffle node.
//
// Left: two input blocks, each picking a source (A or B) and a layer, listing that layer's
// channels as coloured dots. Right: the output layer with red/green/blue/alpha dots and 0 / 1
// buttons. Drag (or click, then click) from an input dot to an output dot to wire it; click a
// wired output dot to clear it back to "(unchanged)".
//
// The routing itself lives in the node's out_red/out_green/out_blue/out_alpha and output_layer
// parameters (synced_parameters), so this widget and the node's dropdowns always agree.
// The widget's own value holds the channel lists the node reads from the files and the two
// input block selections.

const OUT_KEYS = ["out_red", "out_green", "out_blue", "out_alpha"];
const OUT_NAMES = ["red", "green", "blue", "alpha"];
const OUT_SUFFIX = ["R", "G", "B", "A"];
const UNCHANGED = "(unchanged)";
const SUFFIX_NAME = { R: "red", G: "green", B: "blue", A: "alpha" };
const SUFFIX_COLOUR = { R: "#d9453b", G: "#3fb84a", B: "#3b6fd1", A: "#d8d8d8" };
const OTHER_COLOUR = "#b08ad6";

const STYLE = `
.pbs { position: relative; font: 12px/1.2 -apple-system, "Segoe UI", sans-serif; color: #d6d6d6;
  background: #2a2a2a; border-radius: 6px; padding: 10px; user-select: none; min-width: 460px; }
.pbs * { box-sizing: border-box; }
.pbs-cols { display: grid; grid-template-columns: 1fr 70px 1fr; gap: 0; position: relative; z-index: 1; }
.pbs-head { background: #3b3b3b; text-align: center; padding: 7px 0; border-top: 2px solid #9a9a9a;
  border-radius: 3px; margin-bottom: 10px; font-size: 13px; }
.pbs-head.out { border-top-color: #c9d64a; }
.pbs-block { border: 1px solid #444; background: #262626; border-radius: 4px; padding: 6px 8px; margin-bottom: 10px; }
.pbs-bar { display: flex; align-items: center; gap: 6px; margin-bottom: 6px; }
.pbs-bar label { color: #aaa; }
.pbs select, .pbs input { background: #3a3a3a; color: #e6e6e6; border: 1px solid #555; border-radius: 3px;
  padding: 3px 5px; font: inherit; }
.pbs input { user-select: text; -webkit-user-select: text; width: 100%; }
.pbs select.src { width: 46px; }
.pbs select.layer { flex: 1; min-width: 0; }
.pbs-row { display: flex; align-items: center; height: 22px; gap: 8px; }
.pbs-in .pbs-row { justify-content: flex-end; }
.pbs-name { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.pbs-dot { width: 12px; height: 12px; border-radius: 50%; flex: none; cursor: crosshair;
  box-shadow: 0 0 0 1px rgba(0,0,0,.6) inset; }
.pbs-dot.armed { outline: 2px solid #fff; outline-offset: 2px; }
.pbs-dot.dim { opacity: .35; }
.pbs-const { width: 18px; height: 18px; border-radius: 50%; border: 1px solid #777; flex: none; cursor: pointer;
  display: inline-flex; align-items: center; justify-content: center; font-size: 10px; color: #bbb; }
.pbs-const.zero { background: #111; }
.pbs-const.one { background: #e8e8e8; color: #333; }
.pbs-const.on { outline: 2px solid #c9d64a; outline-offset: 1px; }
.pbs-note { color: #9a9a9a; font-size: 11px; white-space: nowrap; }
.pbs svg { position: absolute; inset: 0; width: 100%; height: 100%; pointer-events: none; z-index: 2; overflow: visible; }
.pbs-empty { color: #888; font-style: italic; padding: 2px 0; text-align: right; }
.pbs-foot { color: #888; font-size: 11px; margin-top: 2px; }
.pbs.disabled { opacity: .6; pointer-events: none; }
`;

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k === "disabled") node.disabled = !!v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  for (const c of children) if (c) node.appendChild(c);
  return node;
}

// Group EXR channel names into layers: bare names (R, G, B, A) form "rgba".
function layersOf(channels) {
  const layers = new Map();
  for (const name of channels || []) {
    const dot = name.lastIndexOf(".");
    const layer = dot === -1 ? "rgba" : name.slice(0, dot);
    const suffix = dot === -1 ? name : name.slice(dot + 1);
    if (!layers.has(layer)) layers.set(layer, []);
    layers.get(layer).push({ suffix, full: name });
  }
  const order = { R: 0, G: 1, B: 2, A: 3 };
  for (const list of layers.values()) list.sort((a, b) => (order[a.suffix] ?? 9) - (order[b.suffix] ?? 9) || a.suffix.localeCompare(b.suffix));
  return layers;
}

function label(layer, suffix) {
  return `${layer}.${SUFFIX_NAME[suffix] || suffix}`;
}

function stop(e) {
  e.stopPropagation();
}

export default function ShuffleWidget(container, props) {
  let { value, onChange, disabled } = props;
  let locked = props.locked || [];
  value = value || {};
  let armed = null; // choice string picked on the input side, waiting for an output
  let drag = null; // { choice, from: {x, y}, x, y }

  const style = el("style", { text: STYLE });
  const root = el("div", { class: "pbs nodrag nowheel" });
  container.appendChild(style);
  container.appendChild(root);

  const get = (key, fallback) => (value && value[key] !== undefined && value[key] !== null ? value[key] : fallback);

  function commit(patch) {
    if (disabled || !onChange) return;
    const next = { ...value, ...patch };
    for (const key of Object.keys(patch)) if (locked.includes(key)) next[key] = value[key];
    value = next;
    onChange({ ...next, in1: { ...(next.in1 || {}) }, in2: { ...(next.in2 || {}) } });
    render();
  }

  function inputBlock(slot, fallbackSource, fallbackLayer) {
    const state = get(slot, {});
    const source = state.source || fallbackSource;
    const channels = source === "B" ? get("b_channels", []) : get("a_channels", []);
    const layers = layersOf(channels);
    let layer = state.layer || fallbackLayer;
    if (layer !== "none" && !layers.has(layer)) layer = layers.size ? [...layers.keys()][0] : "none";

    const srcSelect = el("select", { class: "src", onchange: (e) => commit({ [slot]: { source: e.target.value, layer } }) }, [
      el("option", { value: "A", text: "A" }),
      el("option", { value: "B", text: "B" }),
    ]);
    srcSelect.value = source;
    const layerSelect = el("select", { class: "layer", onchange: (e) => commit({ [slot]: { source, layer: e.target.value } }) }, [
      el("option", { value: "none", text: "none" }),
      ...[...layers.keys()].map((name) => el("option", { value: name, text: name })),
    ]);
    layerSelect.value = layer;
    for (const s of [srcSelect, layerSelect]) s.addEventListener("pointerdown", stop);

    const rows = [];
    if (layer !== "none") {
      for (const ch of layers.get(layer) || []) {
        const choice = `${source}:${ch.full}`;
        const dot = el("span", {
          class: "pbs-dot" + (armed === choice ? " armed" : ""),
          style: `background:${SUFFIX_COLOUR[ch.suffix] || OTHER_COLOUR}`,
          "data-choice": choice,
          title: choice,
        });
        dot.addEventListener("pointerdown", (e) => startDrag(e, choice, dot));
        rows.push(el("div", { class: "pbs-row" }, [el("span", { class: "pbs-name", text: label(layer, ch.suffix) }), dot]));
      }
    } else if (!channels.length) {
      rows.push(el("div", { class: "pbs-empty", text: source === "B" ? "Set B to list its channels" : "Set A to list its channels" }));
    }
    return el("div", { class: "pbs-block" }, [
      el("div", { class: "pbs-bar" }, [el("label", { text: "In" }), srcSelect, layerSelect]),
      ...rows,
    ]);
  }

  function outputBlock() {
    const layer = get("output_layer", "rgba") || "rgba";
    const known = new Set(["rgba"]);
    for (const list of [get("a_channels", []), get("b_channels", [])]) for (const l of layersOf(list).keys()) known.add(l);
    const listId = `pbs-layers-${Math.random().toString(36).slice(2)}`;
    const input = el("input", { value: layer, list: listId, title: "Output layer: pick one or type a new name" });
    input.disabled = locked.includes("output_layer");
    const commitLayer = () => {
      const v = input.value.trim() || "rgba";
      if (v !== layer) commit({ output_layer: v });
    };
    input.addEventListener("change", commitLayer);
    input.addEventListener("keydown", (e) => {
      e.stopPropagation();
      if (e.key === "Enter") input.blur();
    });
    for (const ev of ["pointerdown", "mousedown"]) input.addEventListener(ev, stop);
    const datalist = el("datalist", { id: listId }, [...known].map((name) => el("option", { value: name })));

    const rows = OUT_KEYS.map((key, i) => {
      const route = get(key, UNCHANGED) || UNCHANGED;
      const isLocked = locked.includes(key);
      const dot = el("span", {
        class: "pbs-dot" + (route === UNCHANGED ? " dim" : ""),
        style: `background:${SUFFIX_COLOUR[OUT_SUFFIX[i]]}`,
        "data-target": key,
        title: isLocked ? `${key} is connected` : route === UNCHANGED ? "Unchanged: drop a wire here" : `${route} (click to clear)`,
      });
      dot.addEventListener("pointerdown", (e) => {
        e.stopPropagation();
        if (isLocked) return;
        if (armed) {
          const choice = armed;
          armed = null;
          commit({ [key]: choice });
        } else if (route !== UNCHANGED) {
          commit({ [key]: UNCHANGED });
        }
      });
      const constButton = (v, cls, text, tip) => {
        const b = el("span", { class: `pbs-const ${cls}` + (route === v ? " on" : ""), text, title: tip });
        b.addEventListener("pointerdown", (e) => {
          e.stopPropagation();
          if (!isLocked) commit({ [key]: route === v ? UNCHANGED : v });
        });
        return b;
      };
      const shown = visibleChoices();
      const note =
        route !== UNCHANGED && route !== "0" && route !== "1" && !shown.has(route)
          ? el("span", { class: "pbs-note", text: `← ${route}` })
          : null;
      return el("div", { class: "pbs-row" }, [
        dot,
        constButton("0", "zero", "0", "Black (0)"),
        constButton("1", "one", "1", "White (1)"),
        el("span", { class: "pbs-name", text: label(layer, OUT_SUFFIX[i]) }),
        note,
      ]);
    });
    return el("div", { class: "pbs-block" }, [el("div", { class: "pbs-bar" }, [input, datalist]), ...rows]);
  }

  function visibleChoices() {
    const set = new Set();
    root.querySelectorAll("[data-choice]").forEach((d) => set.add(d.getAttribute("data-choice")));
    return set;
  }

  // The editor canvas zooms with a CSS transform, so screen pixels from
  // getBoundingClientRect are scaled. Convert them back to the widget's own
  // (unscaled) pixels, which is what the SVG wires are drawn in.
  function toLocal(clientX, clientY) {
    const base = root.getBoundingClientRect();
    const sx = root.offsetWidth ? base.width / root.offsetWidth : 1;
    const sy = root.offsetHeight ? base.height / root.offsetHeight : 1;
    return { x: (clientX - base.left) / (sx || 1), y: (clientY - base.top) / (sy || 1) };
  }

  function centre(node) {
    const r = node.getBoundingClientRect();
    return toLocal(r.left + r.width / 2, r.top + r.height / 2);
  }

  function colourOf(choice) {
    const name = choice.split(":").slice(1).join(":");
    const suffix = name.slice(name.lastIndexOf(".") + 1);
    return SUFFIX_COLOUR[suffix] || OTHER_COLOUR;
  }

  function drawWires() {
    const svg = root.querySelector("svg");
    if (!svg) return;
    svg.innerHTML = "";
    const ns = "http://www.w3.org/2000/svg";
    const line = (a, b, colour, dashed) => {
      const path = document.createElementNS(ns, "path");
      const mx = (a.x + b.x) / 2;
      path.setAttribute("d", `M${a.x},${a.y} C${mx},${a.y} ${mx},${b.y} ${b.x},${b.y}`);
      path.setAttribute("stroke", colour);
      path.setAttribute("stroke-width", "1.6");
      path.setAttribute("fill", "none");
      if (dashed) path.setAttribute("stroke-dasharray", "5 4");
      svg.appendChild(path);
    };
    for (const key of OUT_KEYS) {
      const route = get(key, UNCHANGED);
      if (!route || route === UNCHANGED) continue;
      const target = root.querySelector(`[data-target="${key}"]`);
      root.querySelectorAll(`[data-choice="${CSS.escape(route)}"]`).forEach((src) => {
        line(centre(src), centre(target), colourOf(route), true);
      });
    }
    if (drag) line(drag.from, { x: drag.x, y: drag.y }, colourOf(drag.choice), false);
  }

  function startDrag(e, choice, dot) {
    e.stopPropagation();
    e.preventDefault();
    const from = centre(dot);
    drag = { choice, from, x: from.x, y: from.y, moved: false };
    const move = (ev) => {
      const p = toLocal(ev.clientX, ev.clientY);
      drag.x = p.x;
      drag.y = p.y;
      drag.moved = true;
      drawWires();
    };
    const up = (ev) => {
      document.removeEventListener("pointermove", move, true);
      document.removeEventListener("pointerup", up, true);
      const wasDrag = drag && drag.moved;
      drag = null;
      const hit = document.elementFromPoint(ev.clientX, ev.clientY);
      const target = hit && hit.closest && hit.closest("[data-target]");
      if (wasDrag && target && !locked.includes(target.getAttribute("data-target"))) {
        armed = null;
        commit({ [target.getAttribute("data-target")]: choice });
      } else if (!wasDrag) {
        armed = armed === choice ? null : choice; // click-click wiring
        render();
      } else {
        drawWires();
      }
    };
    document.addEventListener("pointermove", move, true);
    document.addEventListener("pointerup", up, true);
  }

  function render() {
    root.className = "pbs nodrag nowheel" + (disabled ? " disabled" : "");
    root.innerHTML = "";
    const inputs = el("div", { class: "pbs-in" }, [
      el("div", { class: "pbs-head", text: "Input Layer" }),
      inputBlock("in1", "A", "rgba"),
      inputBlock("in2", "B", "none"),
    ]);
    const outputs = el("div", { class: "pbs-out" }, [el("div", { class: "pbs-head out", text: "Output Layer" })]);
    root.appendChild(el("div", { class: "pbs-cols" }, [inputs, el("div"), outputs]));
    outputs.appendChild(outputBlock()); // after inputs exist, so off-screen routes can be noted
    root.appendChild(el("div", { class: "pbs-foot", text: "Drag from an input dot to an output dot. Click a wired output dot to clear it." }));
    root.appendChild(document.createElementNS("http://www.w3.org/2000/svg", "svg"));
    requestAnimationFrame(drawWires);
  }

  const resize = typeof ResizeObserver !== "undefined" ? new ResizeObserver(() => drawWires()) : null;
  if (resize) resize.observe(root);
  // Zooming the canvas doesn't resize the widget, and layout inside it can
  // settle after the first frame, so redraw when the hover starts too.
  root.addEventListener("pointerenter", () => { if (!drag) drawWires(); });

  render();

  return {
    cleanup() {
      if (resize) resize.disconnect();
      container.innerHTML = "";
    },
    update(next) {
      value = next.value || {};
      onChange = next.onChange;
      disabled = next.disabled;
      locked = next.locked || [];
      if (!drag) render();
    },
  };
}
