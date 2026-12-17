"""Nuke scripts written by the CS Studio tasks: a small node graph, laid out, labelled and saved as .nk.

Every script is meant to open ready to work in: Reads in the right colourspace, nodes in labelled
backdrops, and a Write that already points at the next version folder of the task's output (same
file name), so the artist only does the comp work and renders.

The stack rule of .nk files (checked against scripts Nuke saved): a node with `inputs N` takes the
top N items of the stack, the TOP item being input 0. Merge2's input 0 is B and input 1 is A, so for
A over B the B input is pushed last. `Script.node` takes inputs in input order (input 0 first, i.e.
B then A for a Merge) and writes the pushes itself, so the generators never deal with the stack.

Files are named relative to the script's own folder (`portable`, `save`), with Nuke's project directory set to that
folder: the studio share is /mnt/studio on Linux and another folder on a Mac, and one script has to open on both.

Pure Python (no numpy, no OpenEXR), so the Flow bridge can use it too.
"""

from __future__ import annotations

import os
import posixpath
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path

NUKE_VERSION = "18.0 v1"
# The OCIO config Nuke 18 ships (ACES 2.0 CG config): scene_linear (the working space) is ACEScg.
OCIO_CONFIG = "fn-nuke_cg-config-v4.0.0_aces-v2.0_ocio-v2.5"
WORKING_SPACE = "ACEScg"
# The folder the script is in: what relative file names start from.
PROJECT_DIRECTORY = r'"\[python \{nuke.script_directory()\}]"'

# Backdrop colours (Nuke 0xRRGGBBAA)
GREY, TEAL, OLIVE, PURPLE, RED, BLUE, GREEN = (
    0x44444400, 0x388E8E00, 0x8E8E3800, 0x6B4C8E00, 0x8E383800, 0x3A5A8E00, 0x3E7A4000,
)  # fmt: skip

NODE_W, NODE_H, READ_H, DOT = 80, 26, 80, 12


def q(text: object) -> str:
    """A quoted .nk string: backslashes made forward slashes (paths), quotes and Tcl brackets escaped."""
    s = str(text).replace("\\", "/").replace('"', '\\"').replace("[", "\\[").replace("]", "\\]")
    return '"' + s.replace("\n", "\\n") + '"'


def tcl_name(name: str) -> str:
    return re.sub(r"\W", "_", name)


@dataclass
class Node:
    cls: str
    name: str
    inputs: list[str | None]
    knobs: list[tuple[str, str]]
    x: int
    y: int
    before: str = ""  # lines written before the node (add_layer)
    raw: str = ""  # a whole pasted node (a Group), written as it is after its inputs are pushed

    @property
    def height(self) -> int:
        return READ_H if self.cls == "Read" else DOT if self.cls == "Dot" else NODE_H

    @property
    def width(self) -> int:
        return DOT if self.cls == "Dot" else NODE_W


@dataclass
class Backdrop:
    label: str
    members: list[str]
    color: int
    font: int = 42


@dataclass
class Script:
    """A node graph written as a .nk script (see the module docstring for the stack rule)."""

    first: int
    last: int
    width: int
    height: int
    nodes: list[Node] = field(default_factory=list)
    backdrops: list[Backdrop] = field(default_factory=list)
    colour_managed: bool = True

    def node(
        self,
        cls: str,
        name: str,
        inputs: list[str | None] | tuple = (),
        *,
        x: int,
        y: int,
        label: str = "",
        before: str = "",
        **knobs: object,
    ) -> str:
        """Add a node; `inputs` in input order (Merge2: [B, A]; STMap: [src, stmap]). Returns its name."""
        name = tcl_name(name)
        if any(n.name == name for n in self.nodes):
            raise ValueError(f"Two nodes named {name}")
        for i in inputs:
            if i is not None and not any(n.name == i for n in self.nodes):
                raise ValueError(f"{name}: input {i} isn't in the script yet")
        kv = [(k, _knob(v)) for k, v in knobs.items() if v is not None]
        if label:
            kv.append(("label", q(label)))
        self.nodes.append(Node(cls, name, list(inputs), kv, x, y, before))
        return name

    def paste(self, name: str, text: str, inputs: list[str | None], *, x: int, y: int) -> str:
        """A pasted Group (e.g. a ToolSet), with its inputs pushed; `text` from 'Group {' to 'end_group'."""
        self.nodes.append(Node("Group", tcl_name(name), list(inputs), [], x, y, raw=text))
        return tcl_name(name)

    def backdrop(self, label: str, members: list[str], color: int = GREY, font: int = 42) -> None:
        self.backdrops.append(Backdrop(label, [m for m in members if m], color, font))

    def sticky(self, name: str, text: str, *, x: int, y: int) -> str:
        return self.node("StickyNote", name, x=x, y=y, label=text, note_font_size=20)

    # --- writing ------------------------------------------------------------------------------

    def text(self, title: str) -> str:
        root = [
            ("first_frame", str(self.first)),
            ("last_frame", str(self.last)),
            ("lock_range", "true"),
            ("project_directory", PROJECT_DIRECTORY),
            ("format", q(f"{self.width} {self.height} 0 0 {self.width} {self.height} 1 cs_studio_plate")),
        ]
        if self.colour_managed:
            root += [
                ("colorManagement", "OCIO"),
                ("OCIO_config", OCIO_CONFIG),
                ("workingSpaceLUT", "scene_linear"),
            ]
        out = [f"#! nuke script written by CS Studio: {title}\nversion {NUKE_VERSION}\n"]
        out.append(_block("Root", root, inputs=0))
        for b in self.backdrops:
            out.append(self._backdrop(b))
        for n in self.nodes:
            if n.cls == "StickyNote" or not n.inputs:
                pushes = ""
            else:
                pushes = "".join(f"push $N_{i}\n" if i else "push 0\n" for i in reversed(n.inputs))
            out.append(pushes + n.before)
            if n.raw:
                out.append(n.raw.rstrip("\n") + "\n")
            else:
                knobs = [*n.knobs, ("name", n.name), ("xpos", str(n.x)), ("ypos", str(n.y))]
                out.append(_block(n.cls, knobs, inputs=len(n.inputs)))
            out.append(f"set N_{n.name} [stack 0]\n")
        return "".join(out)

    def _backdrop(self, b: Backdrop) -> str:
        members = [n for n in self.nodes if n.name in b.members]
        if not members:
            return ""
        pad, title = 40, 30 + b.font
        x0 = min(n.x for n in members) - pad
        y0 = min(n.y for n in members) - pad - title
        x1 = max(n.x + n.width for n in members) + pad
        y1 = max(n.y + n.height for n in members) + pad
        knobs = [
            ("tile_color", f"0x{b.color:08x}"),
            ("label", q(b.label)),
            ("note_font_size", str(b.font)),
            ("appearance", "Border"),
            ("border_width", "6"),
            ("name", tcl_name("BD_" + b.label)[:60]),
            ("xpos", str(x0)),
            ("ypos", str(y0)),
            ("bdwidth", str(x1 - x0)),
            ("bdheight", str(y1 - y0)),
        ]
        return _block("BackdropNode", knobs, inputs=0)


def _knob(v: object) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _block(cls: str, knobs: list[tuple[str, str]], *, inputs: int | None = None) -> str:
    lines = [f"{cls} {{"]
    if inputs is not None:
        lines.append(f" inputs {inputs}")
    lines += [f" {k} {v}" for k, v in knobs]
    return "\n".join(lines) + "\n}\n"


# --- common nodes -------------------------------------------------------------------------------


def dot(s: Script, name: str, src: str, *, x: int, y: int, label: str = "") -> str:
    """A Dot centred in the node column at x."""
    return s.node("Dot", name, [src], x=x + (NODE_W - DOT) // 2, y=y, label=label)


def read(s: Script, name: str, path: str, *, x: int, y: int, label: str = "", colorspace: str | None = "", raw=False,  # noqa: ANN001
         first: int | None = None, last: int | None = None) -> str:  # fmt: skip
    """A Read of an EXR (sequence or still). colorspace '' = guessed from the file's header."""
    knobs: dict[str, object] = {"file_type": "exr", "file": q(nuke_path(path))}
    if has_frame_token(path):
        f0 = s.first if first is None else first
        f1 = s.last if last is None else last
        knobs |= {"first": f0, "last": f1, "origfirst": f0, "origlast": f1, "origset": True}
    if raw:
        knobs["raw"] = True
    else:
        cs = colorspace if colorspace else exr_colorspace(path)
        if cs:
            knobs["colorspace"] = q(cs)
    return s.node("Read", name, x=x, y=y, label=label, **knobs)


def write(s: Script, name: str, src: str, path: str, *, x: int, y: int, channels: str = "rgba",
          colorspace: str | None = "", label: str = "") -> str:  # fmt: skip
    """A Write rendering the script's frame range to `path` (EXR, half, zip), folders made on render."""
    knobs: dict[str, object] = {
        "channels": channels,
        "file": q(nuke_path(path)),
        "file_type": "exr",
        "datatype": q("16 bit half"),
        "compression": q("Zip (1 scanline)"),
        "metadata": q("all metadata except input/*"),
        "create_directories": True,
        "first": s.first,
        "last": s.last,
        "use_limit": True,
    }
    if colorspace:
        knobs["colorspace"] = q(colorspace)
    return s.node("Write", name, [src], x=x, y=y, label=label, **knobs)


def shuffle_out(s: Script, name: str, src: str, layer: str, *, x: int, y: int, alpha: bool = True,
                label: str = "") -> str:  # fmt: skip
    """Shuffle2 copying `layer` into rgba (alpha white with alpha=False); other channels pass through."""
    rgb = " ".join(f"{layer}.{c} 0 {i} rgba.{c} 0 {i}" for i, c in enumerate(("red", "green", "blue")))
    a = f"{layer}.alpha 0 3 rgba.alpha 0 3" if alpha else "white -1 -1 rgba.alpha 0 3"
    chans = f"{layer}.red {layer}.green {layer}.blue" + (f" {layer}.alpha" if alpha else "")
    return s.node(
        "Shuffle2",
        name,
        [src],
        x=x,
        y=y,
        label=label or layer,
        before=f"add_layer {{{layer} {chans}}}\n",
        fromInput1="{\n  {0}\n  B\n }",
        in1=layer,
        fromInput2="{\n  {0}\n  B\n }",
        mappings=q(f"4 {rgb} {a}"),
    )


def copy_in(s: Script, name: str, b: str, a: str, layer: str, *, x: int, y: int, label: str = "") -> str:
    """Copy A's rgba into `layer` of B (the stream going on)."""
    knobs = {}
    for i, c in enumerate(("red", "green", "blue", "alpha")):
        knobs[f"from{i}"] = f"rgba.{c}"
        knobs[f"to{i}"] = f"{layer}.{c}"
    return s.node("Copy", name, [b, a], x=x, y=y, label=label, **knobs)


def merge_over(s: Script, name: str, b: str, a: str, *, x: int, y: int, label: str = "") -> str:
    """Merge2 'over': A (the element) over B (what it goes onto)."""
    return s.node("Merge2", name, [b, a], x=x, y=y, label=label)


# --- paths and files ----------------------------------------------------------------------------

_FRAME_TOKEN = re.compile(r"#+|%0\d+d|@+")
_VERSION = re.compile(r"^v(\d+)$", re.I)


def nuke_path(path: str) -> str:
    return str(path).replace("\\", "/")


def short_path(path: str) -> str:
    """'comp/v003/x.####.exr', for a note."""
    return "/".join(nuke_path(path).split("/")[-3:])


def has_frame_token(path: str) -> bool:
    return bool(_FRAME_TOKEN.search(Path(path).name))


def next_version(pattern: str) -> str:
    """The same file one version folder up: .../cleanup/v003/x.####.exr -> .../cleanup/v004/x.####.exr,
    past every version folder already there (and a 'v003' in the file name follows). Without a
    version folder: .../x_nuke.####.exr beside it."""
    p = Path(pattern)
    folder = p.parent
    m = _VERSION.match(folder.name)
    if not m:
        stem, dot, rest = p.name.partition(".")
        return str(folder / f"{stem}_nuke{dot}{rest}")
    digits = len(m.group(1))
    taken = []
    if folder.parent.is_dir():
        taken = [int(v.group(1)) for d in folder.parent.iterdir() if (v := _VERSION.match(d.name)) and d.is_dir()]
    n = max([int(m.group(1)), *taken]) + 1
    new = f"v{n:0{digits}d}"
    name = re.sub(rf"(?<![A-Za-z0-9]){re.escape(folder.name)}(?![0-9])", new, p.name)
    return str(folder.parent / new / name)


_FILE_KNOB = re.compile(r'^([ \t]*)(\w*file|proxy) ("(?:[^"\\]|\\.)*"|[^\s{"]\S*)[ \t]*$', re.M)
_WARNING = re.compile(r"StickyNote \{\n inputs 0\n name ABSOLUTE_PATHS\n.*?^\}\n", re.M | re.S)
# Two paths that only share one of these have nothing in common.
_SHALLOW = {"/", "/Users", "/home", "/mnt", "/Volumes", "/private", "/opt", "/var", "/tmp"}


def studio_roots() -> list[str]:
    """Every folder the studio share is known by: here, and on the other machines."""
    env = os.environ
    pair = env.get("FARM_PATH_MAP", "").split(";")[0].split("=")  # only the first one is the share
    found = [env.get("CSSTUDIO_ROOT", ""), env.get("STUDIO_ROOT", ""), *pair, "/mnt/studio", "~/CSStudio/share"]
    roots = {posixpath.normpath(nuke_path(os.path.expanduser(r.strip()))) for r in found if r.strip()}
    return sorted(roots - {"/", "."}, key=len, reverse=True)


def _in_studio(path: str) -> str | None:
    for root in studio_roots():
        if path == root or path.startswith(root + "/"):
            return path[len(root) :].lstrip("/") or "."
    return None


def relative(path: str, folder: str) -> str | None:
    """`path` as seen from `folder`, None when they have no folder in common that other machines have too."""
    path, folder = (posixpath.normpath(nuke_path(os.path.expanduser(p))) for p in (path, folder))
    a, b = _in_studio(path), _in_studio(folder)
    if a is not None and b is not None:
        return posixpath.relpath("/" + a, "/" + b)
    if a is not None or b is not None:
        return None
    if posixpath.commonpath([path, folder]) in _SHALLOW | {nuke_path(os.path.expanduser("~"))}:
        return None
    return posixpath.relpath(path, folder)


def portable(text: str, script: str | Path, was: str | Path | None = None) -> tuple[str, list[str]]:
    """The script's text with every file named relative to the folder `script` is in, and the paths that had to stay
    absolute (those are also named in a note in the script). `was`: where the script was before it moved here."""
    folder, old = str(Path(script).parent), str(Path(was or script).parent)
    left: list[str] = []

    def one(m: re.Match) -> str:
        value = m[3].strip('"')
        if not value or re.search(r"\\?\[", value):  # empty, or an expression Nuke works out
            return m[0]
        path = os.path.expanduser(re.sub(r"\\(.)", r"\1", value))
        if not os.path.isabs(path):
            path = os.path.normpath(os.path.join(old, path))
        rel = relative(path, folder)
        if rel is None:
            left.append(nuke_path(path))
        return f"{m[1]}{m[2]} {q(path if rel is None else rel)}"

    text = _FILE_KNOB.sub(one, _WARNING.sub("", text))
    left = list(dict.fromkeys(left))
    if left:
        note = "These files aren't on the studio share, so other machines won't find them:\n" + "\n".join(left)
        knobs = [("name", "ABSOLUTE_PATHS"), ("label", q(note)), ("note_font_size", "20"), ("tile_color", f"0x{RED:08x}"), ("xpos", "-700"), ("ypos", "-200")]
        text += _block("StickyNote", knobs, inputs=0)
    return text, left


def save(path: str | Path, text: str, was: str | Path | None = None) -> list[str]:
    """Write a script with relative paths; returns the paths that had to stay absolute."""
    text, left = portable(text, path, was)
    Path(path).write_text(text)
    return left


# Chromaticities (Rx Ry Gx Gy Bx By Wx Wy) -> Nuke / OCIO colourspace name.
_SPACES = {
    "ACES2065-1": (0.7347, 0.2653, 0.0, 1.0, 0.0001, -0.077, 0.32168, 0.33767),
    "ACEScg": (0.713, 0.293, 0.165, 0.83, 0.128, 0.044, 0.32168, 0.33767),
    "Linear Rec.709 (sRGB)": (0.64, 0.33, 0.3, 0.6, 0.15, 0.06, 0.3127, 0.329),
    "Linear Rec.2020": (0.708, 0.292, 0.17, 0.797, 0.131, 0.046, 0.3127, 0.329),
    "Linear P3-D65": (0.68, 0.32, 0.265, 0.69, 0.15, 0.06, 0.3127, 0.329),
}


def first_frame_file(path: str) -> str:
    """The first existing file of a '####' / '%04d' sequence (or the path itself)."""
    p = Path(path)
    m = list(_FRAME_TOKEN.finditer(p.name))
    if not m:
        return str(p) if p.is_file() else ""
    t = m[-1]
    rx = re.compile(re.escape(p.name[: t.start()]) + r"-?\d+" + re.escape(p.name[t.end() :]) + "$")
    try:
        files = sorted(f for f in p.parent.iterdir() if rx.match(f.name))
    except OSError:
        return ""
    return str(files[0]) if files else ""


def exr_attributes(path: str, wanted: tuple[str, ...] = ("chromaticities", "colorspace")) -> dict[str, object]:
    """A few attributes from an EXR header, read directly (no OpenEXR needed)."""
    out: dict[str, object] = {}
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"\x76\x2f\x31\x01":
                return out
            f.read(4)
            while True:
                name = _cstr(f)
                if not name:
                    return out
                kind = _cstr(f)
                (size,) = struct.unpack("<i", f.read(4))
                data = f.read(size)
                if name in wanted:
                    if kind == "chromaticities" and size == 32:  # noqa: PLR2004
                        out[name] = struct.unpack("<8f", data)
                    elif kind == "box2i" and size == 16:  # noqa: PLR2004
                        out[name] = struct.unpack("<4i", data)
                    elif kind == "string":
                        out[name] = data.decode("utf-8", "replace")
    except (OSError, struct.error):
        pass
    return out


def _cstr(f) -> str:  # noqa: ANN001
    b = bytearray()
    while (c := f.read(1)) not in (b"", b"\x00"):
        b += c
        if len(b) > 256:  # noqa: PLR2004
            raise struct.error("not an EXR header")
    return b.decode("latin-1")


def exr_colorspace(path: str) -> str:
    """The colourspace to read an EXR in: its 'colorspace' attribute, else the one its chromaticities
    name (ACES2065-1, ACEScg, ...), else '' (Nuke's default for EXR)."""
    f = first_frame_file(path)
    if not f:
        return ""
    attrs = exr_attributes(f)
    if isinstance(attrs.get("colorspace"), str) and attrs["colorspace"]:
        return str(attrs["colorspace"])
    chroma = attrs.get("chromaticities")
    if isinstance(chroma, tuple):
        for space, ref in _SPACES.items():
            if all(abs(a - b) < 2e-3 for a, b in zip(chroma, ref, strict=True)):  # noqa: PLR2004
                return space
    return ""


# --- reading a script back: who is connected to what ----------------------------------------------

_NO_INPUTS = {"Root", "BackdropNode", "StickyNote", "Read", "Constant", "CheckerBoard2", "Input"}
_NODE_START = re.compile(r"^([A-Za-z_][\w.]*) \{$")


def wiring(text: str) -> dict[str, list[str | None]]:
    """Node name -> its inputs (input 0 first), by replaying the .nk stack. Group bodies are skipped."""
    stack: list[str | None] = []
    var: dict[str, str | None] = {}
    out: dict[str, list[str | None]] = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _NODE_START.match(line)
        if line.startswith("set ") and "[stack 0]" in line:
            var[line.split()[1]] = stack[-1]
        elif line.startswith("push "):
            arg = line[5:].strip()
            stack.append(None if arg == "0" else var[arg.lstrip("$")] if arg.startswith("$") else arg)
        elif m:
            cls, body = m.group(1), []
            i += 1
            while lines[i] != "}":
                body.append(lines[i])
                i += 1
            knobs = {}
            for ln in body:
                parts = ln.split(" ", 2)
                if ln.startswith(" ") and not ln.startswith("  ") and len(parts) == 3:  # noqa: PLR2004
                    knobs.setdefault(parts[1], parts[2])
            n_in = knobs.get("inputs")
            count = sum(int(x) for x in n_in.split("+")) if n_in else (0 if cls in _NO_INPUTS else 1)
            ins = [stack.pop() if stack else None for _ in range(count)]
            if cls == "Root":
                i += 1
                continue
            name = knobs.get("name", f"{cls}?")
            out[name] = ins
            stack.append(name)
            if cls == "Group":  # skip its body, up to the matching end_group
                depth = 1
                while depth:
                    i += 1
                    inner = lines[i].strip()
                    depth += (inner == "Group {") - (inner == "end_group")
        i += 1
    return out


# --- DasGrain -----------------------------------------------------------------------------------

DASGRAIN_TOOLSETS = ("~/.nuke/ToolSets/DasGrain.nk", "~/.nuke/ToolSets/*/DasGrain.nk", "~/.nuke/DasGrain.nk")


def find_dasgrain(explicit: str = "") -> str:
    """The DasGrain ToolSet (.nk with the DasGrain Group) on this machine: $CSSTUDIO_DASGRAIN, else
    ~/.nuke/ToolSets/DasGrain.nk. '' if there is none (or $CSSTUDIO_DASGRAIN is 'none')."""
    import glob  # noqa: PLC0415
    import os  # noqa: PLC0415

    env = os.environ.get("CSSTUDIO_DASGRAIN", "")
    if env.lower() in ("none", "off"):
        return ""
    for c in (explicit, env, *DASGRAIN_TOOLSETS):
        for f in sorted(glob.glob(os.path.expanduser(c))) if c else []:
            if os.path.isfile(f):
                return f
    return ""


def _curve(points: list[tuple[float, float]]) -> str:
    return "{curve " + " ".join(f"x{x:.10g} {y:.10g}" for x, y in points) + "}"


def dasgrain_group(
    toolset: str,
    *,
    name: str,
    x: int,
    y: int,
    box: tuple[int, int, int, int] | None = None,
    sample_frame: int | None = None,
    cell_size: int | None = None,
    curves: list[list[tuple[float, float]]] | None = None,
) -> tuple[str, list[str]]:
    """The DasGrain Group from a ToolSet's text, set up: 4 inputs (comp, plate, degrained, mask), the
    scatter on with the sample `box` (DasGrain's x y r t, y up) at `sample_frame`, and the grain
    response `curves` (red, green, blue: (degrained value, mean |grain|) points, as its Analyze
    button makes them) put in, so it needs no Analyze. Returns (text, notes on what couldn't be set)."""
    lines = toolset.splitlines()
    start = next((k for k, ln in enumerate(lines) if ln.startswith("Group {")), None)
    end = max((k for k, ln in enumerate(lines) if ln == "end_group"), default=None)
    if start is None or end is None:
        raise ValueError("No DasGrain Group in the ToolSet.")
    body = [ln for ln in lines[start + 1 : end + 1] if not re.match(r"^ (name|xpos|ypos|selected|inputs) ", ln)]
    head = ["Group {", " inputs 4", f" name {tcl_name(name)}", f" xpos {x}", f" ypos {y}"]
    text = "\n".join(head + body)
    notes: list[str] = []

    def top(knob: str, value: str, after: str) -> None:
        nonlocal text
        rx = re.compile(rf"^ {knob} .*$", re.M)
        if rx.search(text):
            text = rx.sub(lambda _m: f" {knob} {value}", text, count=1)
            return
        k = text.find(f"\n addUserKnob {{{after}")
        if k < 0:
            notes.append(f"DasGrain has no '{knob}' knob here; set it by hand")
            return
        e = text.index("\n", k + 1)
        text = text[:e] + f"\n {knob} {value}" + text[e:]

    if box is not None:
        top("scatter", "true", "6 scatter ")
        top("box", "{" + " ".join(str(int(v)) for v in box) + "}", "15 box ")
        text = text.replace("{26 divider04 l <strong>Scatter}", "{26 divider04 l <strong>Scatter +HIDDEN}")
        text = text.replace("{26 divider05 l <strong>Scatter +HIDDEN T", "{26 divider05 l <strong>Scatter T")
    if sample_frame is not None:
        top("sample_frame", str(int(sample_frame)), "3 sample_frame ")
    if cell_size is not None:
        top("cell_size", str(cell_size), "7 cell_size ")
    if curves is not None:
        counts = [text.count(f"{c} {{curve}}") for c in ("red", "green", "blue")]
        if counts != [3, 3, 3] or len(curves) != 3 or not all(curves):  # Sampler1, ColorLookup1, ColorLookup2
            notes.append("couldn't put the grain analysis into this DasGrain: press Analyze")
        else:
            for c, pts in zip(("red", "green", "blue"), curves, strict=True):
                text = text.replace(f"{c} {{curve}}", f"{c} {_curve(pts)}")
    return text + "\n", notes
