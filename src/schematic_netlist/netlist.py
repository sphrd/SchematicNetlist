"""Netlist extraction from schematic PDFs (vector drawing; scanned pages via `image_extract`).

Turns the drawing primitives of each page into a circuit model:

* **Wires** -- orthogonal line segments. Two segments are connected when their
  endpoints coincide, when they overlap colinearly, or at a T-junction that is
  marked with a junction dot (ECAD tools always draw a dot at a real T; a pin
  ending on a body edge has no dot and is therefore *not* a connection).
* **Symbols** -- curves, diagonal lines, solid rectangles and small "internal"
  line groups, clustered by touch. A wire endpoint that dangles onto a symbol
  is a **terminal** (a pin) of that symbol.
* **Components** -- symbol clusters that own a reference designator (R12,
  C3, U1-2, K5_2A, J7 ...). Terminals get their pin number (text just beside the
  pin line) and, for box symbols, their pin name (text inside the box).
* **Net labels** -- symbol clusters *without* a refdes are off-page / power /
  ground connectors; the text on their far side is the net name. Every net
  label is global: equal names join nets across pages.

Nothing here depends on colours, so it generalises to other schematics drawn
the same way (orthogonal wires, dotted T-junctions, text-labelled connectors).
"""
from __future__ import annotations

import math
import os
import pickle
import re
import shutil
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

# Every geometric tolerance is relative to the drawing: schematic CAD tools size text, pin spacing
# and symbols together, so the height of the document's legible text is the unit -- the lower median
# over its pages, as one page may set all its text smaller (a dense connector table) on the same grid.
# The constants below are written in PDF points for TEXT_UNIT-pt text; build_page() multiplies them
# by Primitives.scale = (text height) / TEXT_UNIT. E.g. TOL = 0.085 text heights.
TEXT_UNIT = 4.1
LEGIBLE_MIN = 0.4  # text under this fraction of the page's large text is hidden/annotation, not drawing text
TEXT_MIN = 0.6  # text under this fraction of the page's large text does not set the page's text height
TOL = 0.35  # geometric coincidence tolerance (pt)
DOT_MAX = 1.8  # max size of a junction dot (pt)
DOT_FILL_MAX = 3.5  # max size of a junction dot drawn as a filled round blob (pt)
THIN_MAX = 1.0  # a rectangle at most this thick (and 4x as long) is a thick stroke, not a box (pt)
INTERNAL_MAX = 16.0  # max extent of a line group that is part of a symbol body (pt)
TINY_NET = 3.0  # a line group this small with both ends on symbol graphics is symbol body (pt)
PIN_GAP = 3.0  # max gap between a pin line's loose end and its symbol body (pt)
PART_GAP = 2.5  # anonymous symbol pieces this close to each other form one part (pt)
JOIN_GAP = 4.0  # an anonymous piece this close to a refdes'd symbol belongs to it (pt)
FAR_LABEL_MAX = 60.0  # max gap between an off-page connector symbol and its net-name text (pt)
FAR_LABEL_NEAR = 30.0  # beyond this gap the text needs a clear line of sight to the symbol (pt)
FAR_LABEL_OWN = 10.0  # text this close to another flag's wire end belongs to that flag, never to a far one (pt)
LOCAL_SPAN = 25.0  # max extent of one connector symbol along its pin direction (pt)
PIN_RUN_MAX = 10.0  # a pin number sits within this distance of the pin's end, along the pin line (pt)
NESTED_BOX_MIN = 3.0  # a box holding another box this big is a grouping frame, not a symbol (pt)
REFDES_REACH = 35.0  # max gap between a large symbol and its designator when no nearer one claims it (pt)

REFDES_RE = re.compile(r"^[A-Z]{1,3}\d{1,4}[A-Z]?(?:[_-]\d{1,3}[A-Z]?)?$")
# refdes with a word-like unit suffix (J1PWR, U3CTRL); accepted only in the document's refdes colour
# because pin names (S06IN, D2OUT) look the same
REFDES_LONG_RE = re.compile(r"^[A-Z]{1,3}\d{1,4}[A-Z]{2,4}$")
# designator spelled in mixed case (Rload1, Vin1): a capital, a short word, a number
REFDES_MIXED_RE = re.compile(r"^[A-Z](?=[A-Za-z]*[a-z])[A-Za-z]{1,6}\d{1,3}$")
# free-form designators (R_SHUNT_1, SOCKET2, TP_A_1, SENSE_P_TP_1): letters, digits and underscores
# with at least one digit; accepted only in the document's refdes colour
REFDES_LOOSE_RE = re.compile(r"^(?=.*\d)[A-Z](?:[A-Z0-9]{0,7}(?:_[A-Z0-9]{1,6}){0,3}|[A-Z0-9]{8,11}(?:_[A-Z0-9]{1,6}){1,2})$")
# designator of a part not yet annotated (R?, C?, U?): a part all the same, named per page
PLACEHOLDER_RE = re.compile(r"^[A-Z]{1,3}\?$")
# a test point named after its signal (UDC_TP, SENSE_P_TP_1): a TP word in a free-form name
TESTPOINT_RE = re.compile(r"^(?=(?:.*_)?TP\d*(?:_|$))[A-Z][A-Z0-9]*(?:_[A-Z0-9]+){0,3}$")
# refdes with an instance suffix (K5_2A: part K5, instance 2, unit A) -- multi-channel/multi-copy designs
SUFFIXED_REFDES_RE = re.compile(r"^[A-Z]{1,3}\d{1,4}[A-Z]?_\d{1,3}[A-Z]?$")
PINNUM_RE = re.compile(r"^(?:[A-Z]{0,2}\d{1,3}[A-Z]?|[A-Z]{1,2})$")
PIN_WORD_RE = re.compile(r"^[A-Z]{1,4}_\d{1,3}[A-Z]?$")
# a number with a unit prefix (1M, 10K, 4k7, 100n): the value of a discrete part, never its pin number
VALUE_UNIT_RE = re.compile(r"^\d+(?:\.\d+)?[pnuµmkKMG][FHΩ]?$|^\d+[RKMpnu]\d+[A-Za-z]*$")
# component values / part attributes -- never net names
VALUE_RE = re.compile(
    r"^(?:NOB|DNP|DNF|\d{1,4}|\d+(?:\.\d+)?[pnuµmkKMG][FHΩ]?|\d+(?:\.\d+)?[FHΩVW]|\d+/\d+W|"
    r"\d+[RKMpnu]\d+[A-Za-z]*|\d+(?:\.\d+)?%)$"
)


def _refdes_like(w: "Word", refdes_color: tuple) -> bool:
    """A reference designator by pattern, or -- in the document's refdes colour -- by looser shape."""
    if REFDES_RE.match(w.text):
        return True
    if not refdes_color and REFDES_MIXED_RE.match(w.text):
        return True
    if TESTPOINT_RE.match(w.text) and (not refdes_color or w.color == refdes_color):
        return True
    if not refdes_color or w.color != refdes_color:
        return False
    if VALUE_RE.match(w.text) or PINNUM_RE.match(w.text):
        return False
    return bool(REFDES_LONG_RE.match(w.text) or REFDES_LOOSE_RE.match(w.text))


# --------------------------------------------------------------------------- helpers
class UnionFind:
    def __init__(self) -> None:
        self.parent: dict = {}

    def find(self, a):
        p = self.parent
        if a not in p:
            p[a] = a
            return a
        root = a
        while p[root] != root:
            root = p[root]
        while p[a] != root:
            p[a], a = root, p[a]
        return root

    def union(self, a, b) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


class Grid:
    """Tiny uniform-grid spatial index over bounding boxes."""

    def __init__(self, cell: float = 6.0) -> None:
        self.cell = cell
        self.cells: dict[tuple[int, int], list[int]] = defaultdict(list)

    def add(self, idx: int, x0: float, y0: float, x1: float, y1: float) -> None:
        c = self.cell
        for gx in range(int(x0 // c), int(x1 // c) + 1):
            for gy in range(int(y0 // c), int(y1 // c) + 1):
                self.cells[(gx, gy)].append(idx)

    def query(self, x0: float, y0: float, x1: float, y1: float) -> set[int]:
        c = self.cell
        out: set[int] = set()
        for gx in range(int(x0 // c), int(x1 // c) + 1):
            for gy in range(int(y0 // c), int(y1 // c) + 1):
                out.update(self.cells.get((gx, gy), ()))
        return out


def _pt_seg_dist(px: float, py: float, x0: float, y0: float, x1: float, y1: float) -> float:
    dx, dy = x1 - x0, y1 - y0
    L2 = dx * dx + dy * dy
    if L2 <= 1e-12:
        return math.hypot(px - x0, py - y0)
    t = max(0.0, min(1.0, ((px - x0) * dx + (py - y0) * dy) / L2))
    return math.hypot(px - (x0 + t * dx), py - (y0 + t * dy))


def _pt_bbox_dist(px: float, py: float, b: tuple[float, float, float, float]) -> float:
    dx = max(b[0] - px, 0.0, px - b[2])
    dy = max(b[1] - py, 0.0, py - b[3])
    return math.hypot(dx, dy)


def _bbox_gap(a: tuple, b: tuple) -> float:
    dx = max(a[0] - b[2], b[0] - a[2], 0.0)
    dy = max(a[1] - b[3], b[1] - a[3], 0.0)
    return math.hypot(dx, dy)


# --------------------------------------------------------------------------- model
@dataclass
class Word:
    text: str
    x0: float
    top: float
    x1: float
    bottom: float
    color: tuple = ()
    role: str = ""  # "refdes" | "pin" | "pinname" | "label" | ""

    @property
    def vertical(self) -> bool:
        """Rotated text (reads bottom-to-top or top-to-bottom): taller than wide."""
        return len(self.text) > 1 and (self.bottom - self.top) > 1.5 * (self.x1 - self.x0)

    @property
    def text_height(self) -> float:
        return (self.x1 - self.x0) if self.vertical else (self.bottom - self.top)

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2

    @property
    def cy(self) -> float:
        return (self.top + self.bottom) / 2

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return (self.x0, self.top, self.x1, self.bottom)


@dataclass
class Terminal:
    page: int
    x: float
    y: float
    seg: int
    net: int  # page-local net id
    dx: float  # unit direction from the wire into the symbol
    dy: float
    comp: Optional[int] = None  # index into PageNetlist.components
    cluster: Optional[int] = None
    pin: Optional[str] = None
    pin_name: Optional[str] = None
    label: Optional[str] = None
    mark: Optional[tuple] = None  # drawn shape of the connector flag it ends on (comp is None)


def _shape_marks(elems: list[tuple[str, tuple]], terms: list, is_box: bool) -> dict[str, int]:
    """What a two-pin symbol's drawing shows, from the geometry of its elements between its pins:
    "=" two parallel plates across the pin axis (capacitor; a filled slim box counts as a plate),
    "~" a chain of many short strokes along the axis (an inductor whose arcs arrived as polyline
    pieces), "r" a lone box stretched along the axis with the pins on its ends (IEC resistor),
    "o" small round contacts (switch / push button). Sizes are relative to the symbol's own span,
    so the drawing scale does not matter."""
    if len(terms) != 2:
        return {}
    (ax, ay), (bx, by) = (terms[0].x, terms[0].y), (terms[1].x, terms[1].y)
    horiz = abs(ax - bx) >= abs(ay - by)
    lo, hi = (min(ax, bx), max(ax, bx)) if horiz else (min(ay, by), max(ay, by))
    mid = (ay + by) / 2 if horiz else (ax + bx) / 2
    span = hi - lo
    if span <= 0:
        return {}
    marks: dict[str, int] = {}

    def along(b):  # (start, end) along the pin axis, (start, end) across it
        return ((b[0], b[2]), (b[1], b[3])) if horiz else ((b[1], b[3]), (b[0], b[2]))

    plates = []
    for kind, b in elems:
        if kind not in ("O", "L", "P", "B"):
            continue
        (a0, a1), (c0, c1) = along(b)
        length, thick = c1 - c0, a1 - a0
        if length > 0 and thick <= 0.34 * length and lo - 0.05 * span <= (a0 + a1) / 2 <= hi + 0.05 * span \
                and abs((c0 + c1) / 2 - mid) <= 0.35 * length:
            plates.append(((a0 + a1) / 2, length))
    if any(abs(p - q) > 0.02 * span and abs(p - q) <= 1.2 * max(lp, lq) and min(lp, lq) >= 0.55 * max(lp, lq)
           for i, (p, lp) in enumerate(plates) for q, lq in plates[i + 1:]):
        marks["="] = 1
    strokes = [b for kind, b in elems if kind in ("D", "O", "L")]
    if len(strokes) >= 16:
        small = [b for b in strokes if max(b[2] - b[0], b[3] - b[1]) <= 0.2 * span]
        acr = [along(b)[1] for b in strokes]
        if len(small) >= 0.9 * len(strokes) and max(c1 for _, c1 in acr) - min(c0 for c0, _ in acr) <= 0.6 * span:
            marks["~"] = 1
    boxes = [b for kind, b in elems if kind == "B"]
    if is_box and len(boxes) == 1 and len(elems) == 1:
        (a0, a1), (c0, c1) = along(boxes[0])
        if a1 - a0 >= 1.6 * (c1 - c0) and abs((c0 + c1) / 2 - mid) <= 0.25 * (c1 - c0):
            marks["r"] = 1
    rings = [b for kind, b in elems if kind == "C" and 0.7 <= (b[2] - b[0]) / max(1e-6, b[3] - b[1]) <= 1.4
             and max(b[2] - b[0], b[3] - b[1]) <= 0.3 * span]
    if len(rings) >= 2:
        marks["o"] = len(rings)
    # a contact blade: a long slanted stroke covering a good part of the way between the pins
    blades = [b for kind, b in elems if kind == "D"
              and (along(b)[0][1] - along(b)[0][0]) >= 0.3 * span and (along(b)[1][1] - along(b)[1][0]) >= 0.08 * span]
    if 1 <= len(blades) <= 2 and sum(1 for kind, _ in elems if kind == "D") <= 3:
        marks["/"] = len(blades)
    # a diode's triangle: centred ON the line between the pins and big compared with the gap between
    # them (a transistor's arrow head is small and sits off that line, on its emitter / body leg)
    for kind, b in elems:
        if kind != "T":
            continue
        (a0, a1), (c0, c1) = along(b)
        if (c1 - c0) >= 0.25 * span and lo - 0.05 * span <= (a0 + a1) / 2 <= hi + 0.05 * span \
                and abs((c0 + c1) / 2 - mid) <= 0.2 * (c1 - c0):
            marks["d"] = 1
            break
    return marks


@dataclass
class Component:
    page: int
    refdes: list[str]
    bbox: tuple[float, float, float, float]
    is_box: bool
    terminals: list[int] = field(default_factory=list)  # indices into PageNetlist.terminals
    # drawn body elements: "D" diagonal lines, "C" curves/circles, "T" closed triangles (diode,
    # LED, arrow heads), "B" boxes, "O" straight lines
    shape: dict[str, int] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return "/".join(self.refdes)

    @property
    def is_switch(self) -> bool:
        """Drawn like a switch/relay contact: a slanted blade between pin ends, or small round
        contacts with a lever (push button / toggle), not a box."""
        if self.is_box or len(self.terminals) < 2 or any(self.shape.get(k) for k in ("~", "=", "r", "T")):
            return False
        if self.is_zigzag:  # a run of slanted strokes is a resistor; a switch has one blade
            return False
        return self.shape.get("D", 0) >= 1 or (self.shape.get("o", 0) >= 2 and self.shape.get("O", 0) >= 1)

    @property
    def is_capacitor(self) -> bool:
        """Drawn like a capacitor: two parallel plates across the line between its two pins."""
        return not self.is_box and len(self.terminals) == 2 and bool(self.shape.get("=")) and not self.shape.get("T") \
            and not self.shape.get("D")

    @property
    def is_coil(self) -> bool:
        """Drawn like an inductor/coil: arcs only (or a chain of short polyline pieces), two pins."""
        if self.is_box or len(self.terminals) != 2 or self.shape.get("T") or self.shape.get("="):
            return False
        return bool(self.shape.get("~")) or (self.shape.get("C", 0) >= 1 and self.shape.get("D", 0) == 0 and not self.shape.get("o"))

    @property
    def is_diode(self) -> bool:
        """Drawn like a diode / LED: a closed triangle on the line between two pins, big against the
        gap between them, no box. A small arrow head off that line is a transistor's, not a diode."""
        return not self.is_box and len(self.terminals) == 2 and bool(self.shape.get("d"))

    @property
    def is_zigzag(self) -> bool:
        """Drawn like a resistor: a run of slanted strokes between two pins (ANSI), or a lone box
        stretched between its two pins (IEC)."""
        if len(self.terminals) != 2 or self.shape.get("~"):
            return False
        return bool(self.shape.get("r")) or (not self.is_box and self.shape.get("D", 0) >= 4 and not self.shape.get("C"))


@dataclass
class PageNetlist:
    page: int  # 1-based
    width: float
    height: float
    segs: list[tuple[float, float, float, float]]
    seg_net: list[int]
    terminals: list[Terminal]
    components: list[Component]
    labels: list[tuple[str, int, Word]]  # (text, page-local net, word)
    words: list[Word]
    source: str = "vector"  # "vector" | "vector+ocr" | "raster"
    refdes_color: tuple = ()  # colour the refdes words were recognised by (empty: none available)
    scale: float = 1.0  # drawing text height / TEXT_UNIT (multiplies every geometric tolerance)
    text_size: Optional[float] = None  # measured legible text height (pt); None: no text layer
    # embedded images read by OCR: (x0, top, x1, bottom, words added, kind)
    ocr_regions: list[tuple[float, float, float, float, int, str]] = field(default_factory=list)
    # connections the PDF states outside the drawing (page links): nets sharing a key are one net,
    # without the key becoming a net name
    joins: list[tuple[str, int]] = field(default_factory=list)
    # drawn symbols with 2+ pins that became no part (no designator, no recognised shape, not a
    # connector flag): (pin count, boxed, element kinds) -- what the drawing shows that was not understood
    unnamed: list[tuple[int, bool, str]] = field(default_factory=list)


@dataclass
class Primitives:
    """Drawing primitives of one page, in PDF points, from vector data or a raster scan."""

    orth: list[tuple[float, float, float, float]]
    diag: list[tuple[float, float, float, float]]
    curves: list[tuple[float, float, float, float]]
    boxes: list[tuple[float, float, float, float]]
    dots: list[tuple[float, float, float]]  # (x, y, r)
    words: list[Word]
    tol: float = TOL
    tris: list[tuple[float, float, float, float]] = field(default_factory=list)  # closed triangles (bbox)
    colinear_tol: float = 0.05
    source: str = "vector"
    # scans lose junction dots: then a wire ending mid-way on a wire this long is a T-junction
    dotless_t_min: Optional[float] = None
    scale: float = 1.0  # drawing text height / TEXT_UNIT: scales every geometric tolerance
    text_size: Optional[float] = None
    strokes: list[tuple[float, float, float, float]] = field(default_factory=list)  # orthogonal lines of symbol graphics
    bars: list[tuple[float, float, float, float]] = field(default_factory=list)  # thick strokes drawn as slim rectangles
    rings: list[tuple[float, float, float, float]] = field(default_factory=list)  # closed round outlines (bbox)
    wire_style: dict = field(default_factory=dict)  # orth segment -> (line width, colour), vector pages
    # embedded images read by OCR: (x0, top, x1, bottom, words added, kind)
    ocr_regions: list[tuple[float, float, float, float, int, str]] = field(default_factory=list)
    drawn_dots: int = 0  # raster: the first drawn_dots of ``dots`` are filled dots seen in the ink (the rest: snapped wire joints)


# --------------------------------------------------------------------------- live activity
# What the engine is doing right now, for a live view: activity(page, state, text) with page None for
# document-wide steps, state "work" (in progress) or "done" (finished, text = what it found). Page
# workers in other processes send it through a queue the main process drains (extract_design).
_ACTIVITY = None  # callable(page, state, text) in this process, or a multiprocessing queue in a worker
_PAGE: Optional[int] = None  # page being read by this process


def _init_worker(q) -> None:
    global _ACTIVITY
    _ACTIVITY = q


def _say(text: str, state: str = "work", page: Optional[int] = -1) -> None:
    sink = _ACTIVITY
    if sink is None:
        return
    pg = _PAGE if page == -1 else page
    try:
        if callable(sink):
            sink(pg, state, text)
        else:
            sink.put_nowait((pg, state, text))
    except Exception:  # a live view must never stop the reading
        pass


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


# --------------------------------------------------------------------------- part kinds
REF_PARTS = re.compile(r"^([A-Z]+)(\d+)(?:[_-](\d+))?([A-Z]{1,4})?$")
# refdes prefix -> kind. Longer prefixes first so "RN" wins over "R".
_PREFIX_KINDS: list[tuple[str, set[str]]] = [
    ("resistor network", {"RN", "RA", "RP"}),
    ("thermistor/varistor", {"RT", "RV", "TH", "NTC", "PTC", "VR", "VDR"}),
    ("ferrite bead", {"FB", "FL", "BLM", "EMI"}),
    ("diode", {"D", "LED", "Z", "ZD", "CR", "VD", "DZ"}),
    ("transistor (BJT)", {"Q"}),
    ("MOSFET", {"M"}),
    ("IC", {"U", "IC", "A", "N", "AR", "OP"}),
    ("relay", {"K", "RLY", "RL", "RY"}),
    ("connector", {"J", "P", "CN", "CON", "X", "XS", "XP", "PL", "SK", "H", "HDR"}),
    ("jumper", {"JP", "JMP", "W", "LK"}),
    ("switch", {"SW", "S"}),
    ("fuse", {"F", "FU"}),
    ("test point", {"TP"}),
    ("fiducial", {"FID", "FD"}),
    ("mechanical", {"MH", "MTG", "MP"}),
    ("crystal", {"Y", "XTAL", "XT"}),
    ("transformer", {"T", "TR"}),
    ("battery", {"BT", "B"}),
    ("source", {"V", "I"}),
    ("resistor", {"R"}),
    ("capacitor", {"C"}),
    ("inductor", {"L"}),
]
_KIND_OF_PREFIX = {p: k for k, ps in _PREFIX_KINDS for p in ps}
# an unknown multi-letter prefix (CP, CTC, RTC ...) falls back to its first letter
_KIND_OF_LETTER = {"R": "resistor", "C": "capacitor", "L": "inductor", "D": "diode", "Q": "transistor (BJT)",
                   "U": "IC", "K": "relay", "J": "connector", "F": "fuse", "Y": "crystal"}
_KIND_PLURALS = {
    "switch": "switches", "battery": "batteries", "transistor (BJT)": "transistors (BJT)",
    "thermistor/varistor": "thermistors/varistors", "unknown": "unidentified symbols",
}


def refdes_parts(refdes: str) -> tuple[str, int, Optional[str], Optional[str]]:
    m = REF_PARTS.match(refdes)
    if not m:
        return re.sub(r"[^A-Z].*$", "", refdes) or refdes, -1, None, None
    return m.group(1), int(m.group(2)), m.group(3), m.group(4)


def shape_kind(c: Component) -> Optional[str]:
    """The kind the drawing itself shows, whatever the designator says; None when the symbol's
    shape alone does not tell."""
    if c.is_capacitor:
        return "capacitor"
    if c.is_zigzag:
        return "resistor"
    if c.is_coil:
        return "inductor"
    if c.is_diode:
        return "diode"
    if c.is_switch and (c.shape.get("/") or c.shape.get("o", 0) >= 2):
        return "switch"  # a long blade or round contacts: short slanted pieces alone are no switch
    return None


# designator kinds that a drawn shape is consistent with (the designator then names it more exactly:
# a ferrite bead is drawn like an inductor, a battery like a capacitor, a relay coil like a coil)
_SHAPE_FITS = {
    "capacitor": {"capacitor", "battery", "crystal"},
    "resistor": {"resistor", "resistor network", "thermistor/varistor", "fuse", "ferrite bead", "jumper", "inductor"},
    "inductor": {"inductor", "ferrite bead", "transformer", "fuse"},
    "diode": {"diode", "transistor (BJT)", "MOSFET"},  # a transistor's symbol holds an arrow head too
    "switch": {"switch", "jumper", "fuse", "test point"},
}
# kinds that are always two-pin parts (a potentiometer adds a wiper: three)
_TWO_PIN_KINDS = {"resistor", "capacitor", "inductor", "fuse", "ferrite bead", "thermistor/varistor"}


def _name_kind(refdes: str) -> tuple[str, str]:
    prefix = refdes_parts(refdes)[0] if refdes else ""
    kind = _KIND_OF_PREFIX.get(prefix)
    if not REF_PARTS.match(refdes) and re.search(r"(?:^|_)TP(?:\d|_|$)", refdes):
        kind = "test point"  # free-form names such as TP_REF_1 (the prefix letter means nothing)
    if kind is None and len(prefix) > 2:
        # an unknown long prefix starting with a known multi-letter one (THERM -> TH)
        known = [p for p in _KIND_OF_PREFIX if len(p) > 1 and prefix.startswith(p)]
        if known:
            kind = _KIND_OF_PREFIX[max(known, key=len)]
    if kind is None:
        kind = _KIND_OF_LETTER.get(prefix[:1], "unknown") if refdes else "unknown"
    return kind, prefix


def classify(c: Component) -> tuple[str, str]:
    """(kind, prefix) of a symbol. The DRAWN SHAPE decides first (plates = capacitor, zigzag or
    IEC box = resistor, arcs = inductor, triangle = diode, blade / round contacts = switch); the
    designator prefix confirms it or names it more exactly (ferrite bead, battery, relay coil).
    When the two disagree the shape wins: a capacitor drawn with an R designator is a capacitor
    and the designator is most likely a typo (`kind_conflict` says so). Without a telling shape
    the designator decides."""
    kind, prefix = _name_kind(c.refdes[0] if c.refdes else "")
    sk = shape_kind(c)
    n = len(c.terminals)
    if kind == "relay":
        if sk == "resistor" and c.shape.get("r") and prefix == "K":
            return "relay coil", prefix  # a K relay's coil is often drawn as a plain rectangle
        if sk in ("resistor", "capacitor"):
            return sk, prefix  # RL / RY also name load resistors; the drawing decides
        if sk in ("diode", "inductor"):
            return "relay coil", prefix  # a coil, or the LED of a solid-state relay (its control side)
        if sk == "switch" or (c.is_switch and 1 <= c.shape.get("D", 0) <= 2):
            return "relay contact", prefix
        if not c.is_box and n == 2:
            return "relay coil", prefix
        return "relay", prefix
    if sk is not None and kind not in _SHAPE_FITS[sk]:
        return sk, prefix
    if sk is None and kind in ("unknown", "connector") and c.is_switch and 1 <= c.shape.get("D", 0) <= 2:
        return "switch", prefix  # a short blade: a switch when the designator says nothing else
    if kind in _TWO_PIN_KINDS and (n >= 4 or (c.is_box and n >= 3)):
        # the drawing has more pins than such a part ever has (a card or sheet block whose name
        # starts with the letter): the designator letter is no kind here
        kind = "unknown"
    if kind == "unknown" and c.is_box and n >= 3:
        return "block", prefix  # hierarchical block / sheet symbol
    if kind in ("connector", "IC") and not c.is_box and n == 2 and prefix in ("P", "X"):
        return "unknown", prefix  # a 2-pin P/X drawn as a plain symbol is rarely a connector
    return kind, prefix


def kind_conflict(c: Component) -> Optional[str]:
    """A note when the drawn shape overrode what the designator says (likely a designator typo), or
    when a part has fewer pins than its kind always has (a pin not wired or not read)."""
    if not c.refdes:
        return None
    named = _name_kind(c.refdes[0])[0]
    if named in ("transistor (BJT)", "MOSFET") and len(c.terminals) < 3:
        return (f"{c.refdes[0]} is a {named} but only {len(c.terminals)} of its pins were found on the drawing "
                f"(a transistor has 3 or more): its connections are incomplete")
    sk = shape_kind(c)
    if sk is None or named in ("unknown", "relay") or named in _SHAPE_FITS[sk]:
        return None
    return f"drawn as a {sk} but its designator {c.refdes[0]} names a {named}: taken as a {sk} (designator typo?)"


def _kinds_text(n: int, kind: str) -> str:
    if n == 1:
        return f"1 {'unidentified symbol' if kind == 'unknown' else kind}"
    return f"{n} {_KIND_PLURALS.get(kind, kind + 's')}"


# --------------------------------------------------------------------------- page extraction
def _color(obj: dict, key: str) -> tuple:
    c = obj.get(key)
    if isinstance(c, (list, tuple)):
        return tuple(round(float(v), 3) for v in c if isinstance(v, (int, float)))
    return ()


_PDFIUM_DOCS: dict = {}  # path -> pypdfium2 document, opened once per process


def _pdfium_font(R, tp, i: int) -> str:
    """Base font name of character i of a pdfium text page, without the subset prefix (ABCDEF+)."""
    import ctypes

    buf = ctypes.create_string_buffer(256)
    n = R.FPDFText_GetFontInfo(tp.raw, i, buf, 256, None)
    return buf.value.decode("utf-8", "replace").split("+")[-1] if n else ""


def visible_text(page):
    """The page without its INVISIBLE text (render mode 3) when it also has visible text. CAD tools
    hide navigation tags in their PDF exports this way (Altium: PI<part><pin>, CO<part> stacked on
    every pin and part, and an invisible copy laid over each visible label); nobody sees them, so
    they are no drawing text. A page whose text is ALL invisible (a searchable scan's OCR layer)
    keeps it."""
    path = getattr(getattr(getattr(page, "pdf", None), "stream", None), "name", None)
    if not path or not page.chars:
        return page
    try:
        import ctypes

        import pypdfium2 as pdfium
        import pypdfium2.raw as R

        doc = _PDFIUM_DOCS.get(path)
        if doc is None:
            doc = _PDFIUM_DOCS[path] = pdfium.PdfDocument(path)
        pg = doc[page.page_number - 1]
        tp = pg.get_textpage()
        hidden: dict[tuple, list[tuple[str, float, float, str]]] = defaultdict(list)
        objs: dict[int, tuple[bool, str]] = {}  # text object -> (invisible, font)
        shown = 0
        fonts_shown: set[str] = set()
        fonts_hidden: set[str] = set()
        for i in range(tp.count_chars()):
            obj = R.FPDFText_GetTextObject(tp.raw, i)
            if not obj:
                continue
            key = ctypes.cast(obj, ctypes.c_void_p).value
            info = objs.get(key)
            if info is None:
                info = objs[key] = (R.FPDFTextObj_GetTextRenderMode(obj) == 3, _pdfium_font(R, tp, i))
            if not info[0]:
                shown += 1
                fonts_shown.add(info[1])
                continue
            fonts_hidden.add(info[1])
            x0, y0, x1, y1 = tp.get_charbox(i)
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            hidden[(int(cx // 4), int(cy // 4))].append((chr(R.FPDFText_GetUnicode(tp.raw, i)), cx, cy, info[1]))
        tp.close()
        pg.close()
    except Exception:
        return page
    if not hidden or shown < 10:
        return page
    hidden_only = fonts_hidden - fonts_shown  # a font used for nothing but invisible text
    # a visible glyph and an invisible copy of it at the same spot are told apart by their font; each
    # invisible glyph removes one character
    left = {k: list(v) for k, v in hidden.items()}
    drop: set[int] = set()
    for c in page.chars:
        font = str(c.get("fontname", "")).split("+")[-1]
        if font in hidden_only:
            drop.add(id(c))
            continue
        x0, x1, y0, y1 = c["x0"], c["x1"], c["y0"], c["y1"]
        cell = left.get((int((x0 + x1) / 2 // 4), int((y0 + y1) / 2 // 4)))
        if not cell:
            continue
        for j, (t, cx, cy, f) in enumerate(cell):
            if t == c.get("text") and f == font and x0 <= cx <= x1 and y0 <= cy <= y1:
                drop.add(id(c))
                del cell[j]
                break
    return page.filter(lambda o: id(o) not in drop) if drop else page


def _legible_floor(sizes: list[float]) -> float:
    """Font sizes under this are hidden fields / annotation (e.g. invisible 0.7 pt footprint text)."""
    s = sorted(sizes)
    return LEGIBLE_MIN * s[int(0.9 * (len(s) - 1))] if s else 0.0


def page_text_size(page, frac: float = TEXT_MIN) -> Optional[float]:
    """Height (pt) of the page's legible drawing text: median font size of the text of at least
    ``frac`` of the page's large text -- long runs of small annotation (footprint names) must not
    pull it down. None when the page has (almost) no text layer."""
    sizes = [c["size"] for c in page.chars if c.get("text", "").strip() and c.get("size", 0) > 0]
    if len(sizes) < 10:
        return None
    floor = _legible_floor(sizes) * frac / LEGIBLE_MIN
    legible = sorted(v for v in sizes if v >= floor)
    return legible[len(legible) // 2]


def _scale_sample(idxs: list[int], sample: int = 8) -> list[int]:
    """The pages document_scale measures: an even sample of at most ``sample`` pages (8 keeps the
    document median stable at half the duplicate-parse cost of the earlier 16)."""
    return idxs[:: max(1, -(-len(idxs) // sample))]


def _page_text_sizes(pdf_path: str, pnos: list[int]) -> list[Optional[float]]:
    """Worker: page_text_size of some pages of one PDF."""
    import pdfplumber

    out = []
    with pdfplumber.open(pdf_path) as pdf:
        for pno in pnos:
            page = pdf.pages[pno - 1]
            out.append(page_text_size(visible_text(page)))
            page.flush_cache()
    return out


def _scale_of(sizes: Iterable[Optional[float]]) -> Optional[float]:
    s = sorted(v for v in sizes if v is not None)
    return s[(len(s) - 1) // 2] / TEXT_UNIT if s else None


def document_scale(pdf_path: str, pages: Optional[list[int]] = None, sample: int = 8) -> Optional[float]:
    """The document's drawing scale: the lower median of the legible text height of (a sample of)
    its pages, / TEXT_UNIT. None when the document has (almost) no text layer. Measured with
    pdfplumber text sizes: pdfium char-box heights were tried as a faster source and rejected --
    their ratio to the text size drifts 0.56-0.84 with the font, page by page on one document."""
    import pdfplumber

    if not pages:
        with pdfplumber.open(pdf_path) as pdf:
            pages = list(range(1, len(pdf.pages) + 1))
    return _scale_of(_page_text_sizes(pdf_path, _scale_sample(list(pages), sample)))


def _gather(page, dot_max: float = DOT_MAX, dot_fill_max: float = DOT_FILL_MAX, thin_max: float = THIN_MAX) -> tuple[list, ...]:
    orth: list[tuple[float, float, float, float]] = []
    diag: list[tuple[float, float, float, float]] = []
    curves: list[tuple[float, float, float, float]] = []
    boxes: list[tuple[float, float, float, float]] = []
    dots: list[tuple[float, float, float]] = []  # (x, y, r)
    tris: list[tuple[float, float, float, float]] = []
    eps = 0.05 * dot_max / DOT_MAX  # numerical noise of the drawing's coordinates, at this page's scale

    strokes: list[tuple[float, float, float, float]] = []
    bars: list[tuple[float, float, float, float]] = []
    rings: list[tuple[float, float, float, float]] = []
    style: dict[tuple, tuple] = {}  # wire segment -> (line width, colour): which wires belong together
    scale = thin_max / THIN_MAX

    def is_orth(a, b) -> bool:
        # a wire placed off-grid at one end comes out a hair slanted (well under 2 degrees); a
        # drawn stroke (zigzag, contact blade, chevron) is far steeper
        dx, dy = abs(a[0] - b[0]), abs(a[1] - b[1])
        return min(dx, dy) <= max(eps, 0.03 * max(dx, dy))

    def add_seg(a, b, body_only: bool = False, how: Optional[tuple] = None) -> None:
        (x0, y0), (x1, y1) = a, b
        dx, dy = abs(x0 - x1), abs(y0 - y1)
        if dx < eps and dy < eps:
            return
        if is_orth(a, b):
            if dx <= dy:
                x = (x0 + x1) / 2
                s = (x, min(y0, y1), x, max(y0, y1))
            else:
                y = (y0 + y1) / 2
                s = (min(x0, x1), y, max(x0, x1), y)
            (strokes if body_only else orth).append(s)
            if how is not None and not body_only:
                style[s] = how
        else:
            diag.append((x0, y0, x1, y1))

    def pen(o: dict, key: str = "stroking_color") -> tuple:
        return (round(float(o.get("linewidth") or 0.0), 2), _color(o, key))

    for o in page.lines:
        pts = o.get("pts") or []
        for a, b in zip(pts, pts[1:]):
            add_seg(a, b, how=pen(o))

    rings_small: list[tuple[float, float, float, float]] = []
    for o in page.curves:
        x0, y0, x1, y1 = o["x0"], o["top"], o["x1"], o["bottom"]
        w, h = x1 - x0, y1 - y0
        path = o.get("path") or []
        has_curve = any(op[0] == "c" for op in path)
        pts = o.get("pts") or []
        distinct = len({(round(q[0], 2), round(q[1], 2)) for q in pts})
        if w <= dot_max and h <= dot_max and distinct == 3:
            tris.append((x0, y0, x1, y1))  # pin-direction arrowhead on a box edge: a mark, not a junction
            continue
        # a small circle drawn as a thin outline (a contact or test point ring) is no junction dot --
        # unless a filled dot lies on it (the dot's own outline, drawn separately)
        hollow = not o.get("fill") and (o.get("linewidth") or 0) < 0.6 * max(w, h)
        if w <= dot_max and h <= dot_max and has_curve and hollow:
            rings_small.append((x0, y0, x1, y1))
            continue
        if w <= dot_max and h <= dot_max and (has_curve or o.get("fill")):
            dots.append(((x0 + x1) / 2, (y0 + y1) / 2, max(w, h) / 2))
            continue
        # a junction dot may be drawn larger, but it is always a filled round blob
        if has_curve and o.get("fill") and max(w, h) <= dot_fill_max and abs(w - h) <= 0.15 * max(w, h):
            dots.append(((x0 + x1) / 2, (y0 + y1) / 2, max(w, h) / 2))
            continue
        closed = bool(pts) and len(pts) > 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < eps
        if closed and not has_curve and distinct == 3:
            tris.append((x0, y0, x1, y1))  # diode / LED body, arrow head
            continue
        if has_curve or closed or not path:
            curves.append((x0, y0, x1, y1))
            if has_curve and closed and all(op[0] in "mch" for op in path) and min(w, h) > dot_fill_max:
                rings.append((x0, y0, x1, y1))  # a circle / ellipse outline (transistor, source, tube)
            continue
        # open polyline: split into segments. Wires are orthogonal, so a polyline with a slanted
        # stroke is symbol graphics as a whole (ground / power symbol, zigzag with its leads)
        ps, cur = [], None
        for op in path:
            if op[0] == "m":
                cur = op[1]
            elif op[0] == "l" and cur is not None:
                ps.append((cur, op[1]))
                cur = op[1]
        body = any(not is_orth(a, b) for a, b in ps if math.hypot(a[0] - b[0], a[1] - b[1]) >= eps)
        for a, b in ps:
            add_seg(a, b, body, pen(o))

    for b in rings_small:
        cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
        if not any(math.hypot(cx - x, cy - y) <= max(eps, 0.25 * r) for x, y, r in dots):
            curves.append(b)
    pw, ph = float(page.width), float(page.height)
    borders = []
    for o in page.rects:
        x0, y0, x1, y1 = o["x0"], o["top"], o["x1"], o["bottom"]
        w, h = x1 - x0, y1 - y0
        dash = o.get("dash")
        if dash and dash[0]:
            continue  # dashed grouping frame, not a body
        if w > 0.6 * pw and h > 0.6 * ph:
            borders.append((x0, y0, x1, y1))
            continue  # page border
        if w <= dot_max and h <= dot_max:
            if min(w, h) >= eps and max(w, h) >= 2.5 * min(w, h):
                # a slim filled dash (of a dashed line drawn piece by piece), not a round junction dot
                add_seg((x0, (y0 + y1) / 2), (x1, (y0 + y1) / 2)) if w > h else add_seg(((x0 + x1) / 2, y0), ((x0 + x1) / 2, y1))
                continue
            dots.append(((x0 + x1) / 2, (y0 + y1) / 2, max(w, h) / 2))
            continue
        if w < eps or h < eps:
            # degenerate rect = a line
            add_seg((x0, y0), (x1, y1), how=pen(o))
            continue
        if (o.get("fill") and min(w, h) <= 3 * thin_max and max(w, h) >= 4 * min(w, h)
                and max(w, h) > INTERNAL_MAX * scale):
            # a long slim filled rectangle is a thick wire drawn as an area (bus, power trace): its
            # centre line is the wire, its thickness the line width
            how = (round(min(w, h), 2), _color(o, "non_stroking_color"))
            if w >= h:
                add_seg((x0, (y0 + y1) / 2), (x1, (y0 + y1) / 2), how=how)
            else:
                add_seg(((x0 + x1) / 2, y0), ((x0 + x1) / 2, y1), how=how)
            continue
        if min(w, h) <= thin_max and max(w, h) >= 4 * min(w, h):
            bars.append((x0, y0, x1, y1))  # a thick stroke drawn as a slim rectangle (capacitor plate)
            continue
        boxes.append((x0, y0, x1, y1))
    if borders:
        # the drawing frame: its zone ticks and the title block built into its corner are no circuit
        e = 0.2 * dot_max

        def on_border(x: float, y: float) -> bool:
            return any(
                (min(abs(x - b[0]), abs(x - b[2])) <= e and b[1] - e <= y <= b[3] + e)
                or (min(abs(y - b[1]), abs(y - b[3])) <= e and b[0] - e <= x <= b[2] + e)
                for b in borders
            )

        orth[:] = [s for s in orth if not (on_border(s[0], s[1]) or on_border(s[2], s[3]))]
        boxes[:] = [b for b in boxes if not any(on_border(x, y) for x in (b[0], b[2]) for y in (b[1], b[3]))]
    return orth, diag, curves, boxes, dots, tris, strokes, bars, rings, style


def _box_edge_dist(px: float, py: float, b: tuple) -> float:
    """Distance from a point to the outline of a box."""
    inside = b[0] <= px <= b[2] and b[1] <= py <= b[3]
    if inside:
        return min(px - b[0], b[2] - px, py - b[1], b[3] - py)
    return _pt_bbox_dist(px, py, b)


def _char_rotation(c: dict) -> str:
    """"up" (also upside-down), "ccw" (reads bottom-to-top) or "cw" (top-to-bottom)."""
    if c.get("upright", True):
        return "up"
    m = c.get("matrix") or (1, 0, 0, 1, 0, 0)
    if abs(m[1]) > abs(m[0]):
        return "ccw" if m[1] > 0 else "cw"
    return "up"


def page_words(page, min_size: float = 0.0, scale: float = 1.0) -> list[Word]:
    """Text of a page as words. Rotated text (pin numbers along vertical pins, side notes) is
    grouped separately with its own reading direction; otherwise its characters come out one by
    one. The text-flow grouping keeps one CAD label one word. Characters under ``min_size`` pt
    (hidden fields) are left out; ``scale`` sizes the letter-gap tolerance to the page's text."""
    if min_size > 0:
        page = page.filter(lambda o: o.get("object_type") != "char" or o.get("size", 0) >= min_size)
    # overprinted text (every glyph drawn twice) would otherwise read "RR1177" for R17
    seen: set = set()
    dup: set[int] = set()
    for c in page.chars:
        k = (c.get("text"), round(c["x0"], 2), round(c["top"], 2), round(c.get("size", 0), 2))
        if k in seen:
            dup.add(id(c))
        seen.add(k)
    if dup:
        page = page.filter(lambda o: id(o) not in dup)
    kinds = Counter(_char_rotation(c) for c in page.chars)
    opts = dict(x_tolerance=1.5 * scale, y_tolerance=1.5 * scale, extra_attrs=["non_stroking_color"])
    raw: list[dict] = []
    if kinds["ccw"] or kinds["cw"]:
        for rot, extra in (("up", {"use_text_flow": True}), ("ccw", {"char_dir_rotated": "btt"}), ("cw", {"char_dir_rotated": "ttb"})):
            if not kinds[rot]:
                continue
            sub = page.filter(lambda o, r=rot: o.get("object_type") != "char" or _char_rotation(o) == r)
            raw.extend(sub.extract_words(**opts, **extra))
    else:
        raw = page.extract_words(use_text_flow=True, **opts)
    return [
        Word(w["text"], w["x0"], w["top"], w["x1"], w["bottom"], _color(w, "non_stroking_color"))
        for w in raw
        if w["text"].strip()
    ]


def vector_primitives(page, scale: Optional[float] = None) -> Primitives:
    """``scale``: the document's (see document_scale); None reads it from this page's text."""
    page = visible_text(page)
    ts = page_text_size(page)
    if scale is None:
        scale = ts / TEXT_UNIT if ts is not None else 1.0
    # hidden fields: under LEGIBLE_MIN of the median of all text that is not tiny
    ts_all = page_text_size(page, LEGIBLE_MIN)
    floor = LEGIBLE_MIN * ts_all if ts_all is not None else 0.0
    # text flow: a CAD label is one text object; y-clustering chains rows ~1.5 pt apart (tiny labels
    # between normal ones) and then breaks the labels on that "line" into single characters
    words = page_words(page, floor * 0.99, scale)
    orth, diag, curves, boxes, dots, tris, strokes, bars, rings, style = _gather(page, DOT_MAX * scale, DOT_FILL_MAX * scale, THIN_MAX * scale)
    return Primitives(orth, diag, curves, boxes, dots, words, tol=TOL * scale, colinear_tol=0.05 * scale, scale=scale, tris=tris, text_size=ts, strokes=strokes, bars=bars, rings=rings, wire_style=style)


def page_primitives(page, scale: Optional[float] = None, logo_sizes: frozenset = frozenset()) -> Primitives:
    """Drawing primitives of one page; pages without vector drawing go through the raster/OCR
    front-end, large embedded images on vector pages are read by OCR per region (``logo_sizes``:
    image pixel sizes repeated across pages -- logos/stamps, skipped)."""
    from . import image_extract

    if image_extract.page_is_raster(page):
        _say("scanned page: reading wires, symbols and text from the image (OCR)")
        return image_extract.raster_primitives(page)
    _say("reading the vector drawing and its text")
    prims = vector_primitives(page, scale)
    if image_extract.text_is_outlined(page, prims.words):
        _say("text drawn as outlines: reading it by OCR")
        prims.words = image_extract.ocr_page_words(page)
        prims.source = "vector+ocr"
    regions = image_extract.image_regions(page, logo_sizes)
    for k, bbox in enumerate(regions, 1):
        _say(f"reading embedded picture {k} of {len(regions)} by OCR")
        try:
            words, kind, rp = image_extract.scan_image_region(page, bbox)
        except Exception as e:  # OCR missing/failed: record the region, never skip it silently
            prims.ocr_regions.append((*bbox, 0, f"not read ({e})"[:120]))
            continue
        new = [
            w
            for w in words
            if not any(w.x0 < v.x1 and v.x0 < w.x1 and w.top < v.bottom and v.top < w.bottom for v in prims.words)
        ]
        prims.words.extend(new)
        if rp is not None:  # a pasted drawing: keep its graphics, not only its words
            for name in ("orth", "diag", "curves", "boxes", "tris", "strokes", "bars", "rings", "dots"):
                getattr(prims, name).extend(getattr(rp, name))
        prims.ocr_regions.append((*bbox, len(new), kind))
    return prims


def extract_page(page, pno: int, refdes_color_hint: tuple = (), scale: Optional[float] = None, logo_sizes: frozenset = frozenset()) -> PageNetlist:
    """Netlist of one page; pages without vector drawing go through the raster/OCR front-end."""
    return build_page(page_primitives(page, scale, logo_sizes), pno, float(page.width), float(page.height), refdes_color_hint)


def _dedupe(items: list, key=lambda v: tuple(round(x, 2) for x in v)) -> list:
    """Overprinted graphics / text (drawn twice at the same place) count once."""
    seen: set = set()
    out = []
    for v in items:
        k = key(v)
        if k not in seen:
            seen.add(k)
            out.append(v)
    return out


def _dashes(orth: list, tol: float, dash_max: float) -> set[int]:
    """Segments of a dashed line drawn stroke by stroke: three or more short colinear pieces of about
    one length, one gap apart. Wires are never dashed (a mechanical link, a grouping frame).
    A dash stands free: a short edge whose ends meet crossing lines (the back of a column of
    stacked flag outlines) is not one."""
    corners: dict[tuple, set[bool]] = defaultdict(set)
    for x0, y0, x1, y1 in orth:
        h = y1 - y0 <= x1 - x0
        for px, py in ((x0, y0), (x1, y1)):
            corners[(round(px / tol), round(py / tol))].add(h)

    def joined(px: float, py: float, h: bool) -> bool:
        cx, cy = round(px / tol), round(py / tol)
        return any((not h) in corners.get((cx + a, cy + b), ()) for a in (-1, 0, 1) for b in (-1, 0, 1))

    rows: dict[tuple, list[int]] = defaultdict(list)
    for i, (x0, y0, x1, y1) in enumerate(orth):
        h = y1 - y0 <= x1 - x0
        if max(x1 - x0, y1 - y0) <= dash_max and not (joined(x0, y0, h) and joined(x1, y1, h)):
            rows[(h, round((y0 if h else x0) / tol))].append(i)
    out: set[int] = set()
    for (h, _), idx in rows.items():
        lo, hi = (0, 2) if h else (1, 3)
        idx.sort(key=lambda i: orth[i][lo])
        run = idx[:1]

        def flush() -> None:
            if len(run) >= 3:
                out.update(run)

        for i in idx[1:]:
            p = orth[run[-1]]
            s = orth[i]
            gap = s[lo] - p[hi]
            ln = (p[hi] - p[lo], s[hi] - s[lo])
            prev_gap = orth[run[-1]][lo] - orth[run[-2]][hi] if len(run) > 1 else gap
            if tol < gap <= 2 * max(ln) and max(ln) <= 1.5 * min(ln) + tol and abs(gap - prev_gap) <= 0.3 * gap + tol:
                run.append(i)
            else:
                flush()
                run = [i]
        flush()
    return out


def _combs(orth: list, dots: list, tol: float, bar_max: float) -> set[int]:
    """Ground / chassis symbols drawn as plain lines: a short bar with two or more short parallel
    prongs hanging off it to one side, their far ends free, and no junction dot -- a wire never
    branches into free stubs like a comb."""
    g = Grid(10.0)
    for i, s in enumerate(orth):
        g.add(i, s[0] - tol, s[1] - tol, s[2] + tol, s[3] + tol)

    def ends_free(px: float, py: float, own: set) -> bool:
        return not any(
            j not in own and _pt_seg_dist(px, py, *orth[j]) <= tol for j in g.query(px - tol, py - tol, px + tol, py + tol)
        )

    dg = Grid(10.0)
    for k, (x, y, _r) in enumerate(dots):
        dg.add(k, x, y, x, y)
    out: set[int] = set()
    for b, (x0, y0, x1, y1) in enumerate(orth):
        h = y1 - y0 <= x1 - x0
        L = max(x1 - x0, y1 - y0)
        if not tol < L <= bar_max or dg.query(x0 - tol, y0 - tol, x1 + tol, y1 + tol):
            continue
        sides: dict[int, list[int]] = defaultdict(list)
        for j in g.query(x0 - tol, y0 - tol, x1 + tol, y1 + tol):
            a0, b0, a1, b1 = orth[j]
            if j == b or (b1 - b0 <= a1 - a0) == h:
                continue
            for (px, py), (qx, qy) in (((a0, b0), (a1, b1)), ((a1, b1), (a0, b0))):
                if _pt_seg_dist(px, py, x0, y0, x1, y1) <= tol:
                    sides[1 if (qy > py if h else qx > px) else -1].append(j)
                    break
        for side, prongs in sides.items():
            lens = [max(orth[j][2] - orth[j][0], orth[j][3] - orth[j][1]) for j in prongs]
            if len(prongs) < 2 or max(lens) > L or len(sides.get(-side, [])) > 1:
                continue
            own = set(prongs) | {b}
            tips = [(orth[j][2], orth[j][3]) if (orth[j][3] > orth[j][1] if h else orth[j][2] > orth[j][0]) == (side > 0) else (orth[j][0], orth[j][1]) for j in prongs]
            if all(ends_free(px, py, own) for px, py in tips):
                out |= own
    return out


def _line_boxes(orth: list, tol: float, wmax: float, hmax: float, boxes: list, dots: list = ()) -> tuple[list, list]:
    """Rectangles drawn as four separate lines meeting only at their corners are boxes (up to
    wmax x hmax: a page-sized one is the drawing frame). One drawn inside a box is that symbol's
    own internal graphics and stays lines."""
    q = lambda v: round(v / tol)  # noqa: E731
    hs: dict[tuple, list[int]] = defaultdict(list)
    vs: dict[tuple, int] = {}
    ends: Counter = Counter()
    for i, (x0, y0, x1, y1) in enumerate(orth):
        ends[(q(x0), q(y0))] += 1
        ends[(q(x1), q(y1))] += 1
        if abs(y0 - y1) <= abs(x0 - x1):
            hs[(q(x0), q(x1))].append(i)
        else:
            vs[(q(x0), q(y0), q(y1))] = i
    used: set[int] = set()
    found = []
    for (a, b), idx in hs.items():
        idx = sorted(idx, key=lambda i: orth[i][1])
        for m, i in enumerate(idx):
            if i in used:
                continue
            for j in idx[m + 1:]:
                if j in used:
                    continue
                x0, y0, x1, _ = orth[i]
                y1 = orth[j][1]
                if x1 - x0 > wmax and y1 - y0 > hmax:
                    continue
                l, r = vs.get((a, q(y0), q(y1))), vs.get((b, q(y0), q(y1)))
                if l is None or r is None or l in used or r in used:
                    continue
                corners = [(a, q(y0)), (b, q(y0)), (a, q(y1)), (b, q(y1))]
                # (a junction dot on the outline makes it a loop of wire)
                if all(ends[c] == 2 for c in corners) and not any(
                    _box_edge_dist(x, y, (x0, y0, x1, y1)) <= tol + r for x, y, r in dots
                ) and not any(
                    (o[0] - tol <= x0 and x1 <= o[2] + tol and o[1] - tol <= y0 and y1 <= o[3] + tol)
                    or any(_box_edge_dist(x, y, o) <= tol for x in (x0, x1) for y in (y0, y1))
                    for o in boxes
                ):
                    used.update((i, j, l, r))
                    found.append((x0, y0, x1, y1))
                    break
    return [s for k, s in enumerate(orth) if k not in used], found


def build_page(prims: Primitives, pno: int, pw: float, ph: float, refdes_color_hint: tuple = ()) -> PageNetlist:
    orth, diag, curves, boxes, dots = (_dedupe(v) for v in (prims.orth, prims.diag, prims.curves, prims.boxes, prims.dots))
    dashed = _dashes(orth, prims.tol, 4.0 * prims.scale)
    if dashed:
        orth = [s for i, s in enumerate(orth) if i not in dashed]
    comb = _combs(orth, dots, prims.tol, 3.0 * TEXT_UNIT * prims.scale)
    if comb:
        prims.strokes = list(prims.strokes) + [orth[i] for i in comb]
        orth = [s for i, s in enumerate(orth) if i not in comb]
    orth, line_boxes = _line_boxes(orth, prims.tol, 0.5 * pw, 0.5 * ph, boxes, dots)
    boxes += line_boxes
    # a narrow empty rectangle with a junction dot on a corner is a loop of wire drawn in one stroke
    # (a symbol body is joined at its pins, never at a corner)
    loops = [
        b for b in boxes
        if min(b[2] - b[0], b[3] - b[1]) <= 1.5 * TEXT_UNIT * prims.scale
        and any(math.hypot(x - cx, y - cy) <= prims.tol + r for x, y, r in dots for cx in (b[0], b[2]) for cy in (b[1], b[3]))
        and not any(b[0] < w.cx < b[2] and b[1] < w.cy < b[3] for w in prims.words)
    ]
    if loops:
        boxes = [b for b in boxes if b not in loops]
        for x0, y0, x1, y1 in loops:
            orth += [(x0, y0, x1, y0), (x0, y1, x1, y1), (x0, y0, x0, y1), (x1, y0, x1, y1)]
    # an outline far bigger than a symbol with a junction dot inside is a region drawn around a
    # sub-circuit (a symbol never holds a wire junction)
    big = 40.0 * prims.scale
    curves = [
        b for b in curves
        if not (b[2] - b[0] > big and b[3] - b[1] > big and any(b[0] < x < b[2] and b[1] < y < b[3] for x, y, _r in dots))
    ]
    words = _dedupe(prims.words, lambda w: (w.text, round(w.x0, 1), round(w.top, 1), round(w.x1, 1), round(w.bottom, 1)))
    prims.strokes, prims.tris = _dedupe(prims.strokes), _dedupe(prims.tris)
    tol, col_tol, t_min = prims.tol, prims.colinear_tol, prims.dotless_t_min
    S = prims.scale
    internal_max, tiny_net, pin_gap = INTERNAL_MAX * S, TINY_NET * S, PIN_GAP * S
    part_gap, join_gap, local_span = PART_GAP * S, JOIN_GAP * S, LOCAL_SPAN * S
    # small rects that merely frame a piece of text (boxed pin numbers, title cells) are not symbols
    if boxes:
        tg = Grid(10.0)
        for k, w in enumerate(words):
            tg.add(k, w.x0, w.top, w.x1, w.bottom)

        def is_frame(b: tuple) -> bool:
            if b[2] - b[0] > 40 * S or b[3] - b[1] > 14 * S:
                return False
            # a line ending on the outline from outside is a pin: a symbol body (resistor with its
            # designator printed inside), not a frame around a piece of text
            for x0, y0, x1, y1 in orth:
                for px, py, qx, qy in ((x0, y0, x1, y1), (x1, y1, x0, y0)):
                    if _box_edge_dist(px, py, b) <= tol and not (b[0] - tol <= qx <= b[2] + tol and b[1] - tol <= qy <= b[3] + tol):
                        return False
            area = (b[2] - b[0]) * (b[3] - b[1])
            for k in tg.query(*b):
                w = words[k]
                if b[0] - 0.5 * S <= w.x0 and w.x1 <= b[2] + 0.5 * S and b[1] - 0.5 * S <= w.top and w.bottom <= b[3] + 0.5 * S:
                    if (w.x1 - w.x0) * (w.bottom - w.top) >= 0.2 * area:
                        return True
            return False

        boxes = [b for b in boxes if not is_frame(b)]

    # graphics drawn inside a box symbol (a coil, diode or transistor within its outline, polarity
    # marks, internal switch diagrams) are body, not wires: drop them, and cut a pin line that runs
    # on into the box at the outline so the pin sits on the box edge. A grouping frame around a
    # sub-circuit keeps its content: it holds another box of symbol size, a junction dot or a
    # reference designator, and its wires never reach its outline -- symbol internals always do.
    refdes_color = refdes_color_hint or _dominant_color([w for w in words if SUFFIXED_REFDES_RE.match(w.text)])
    if boxes and orth:
        nested_min = NESTED_BOX_MIN * S
        og = Grid(10.0)
        for i, (x0, y0, x1, y1) in enumerate(orth):
            og.add(i, x0, y0, x1, y1)
        rgrid = Grid(10.0)
        for k, w in enumerate(words):
            if _refdes_like(w, refdes_color):
                rgrid.add(k, w.cx, w.cy, w.cx, w.cy)
        dgrid0 = Grid(10.0)
        for k, (x, y, _r) in enumerate(dots):
            dgrid0.add(k, x, y, x, y)
        drop: set[int] = set()
        frames: set[tuple] = set()
        clip: dict[int, tuple[float, float, float, float]] = {}
        for b in boxes:
            if b[2] - b[0] > 0.5 * pw and b[3] - b[1] > 0.5 * ph:
                continue

            def deep(px: float, py: float) -> bool:
                return b[0] + tol < px < b[2] - tol and b[1] + tol < py < b[3] - tol

            def inside(px: float, py: float) -> bool:
                return b[0] - tol <= px <= b[2] + tol and b[1] - tol <= py <= b[3] + tol

            if any(
                o is not b and deep(o[0], o[1]) and deep(o[2], o[3]) and (o[2] - o[0] > nested_min or o[3] - o[1] > nested_min)
                for o in boxes
            ):
                continue
            if any(deep(dots[k][0], dots[k][1]) for k in dgrid0.query(*b)):
                continue
            if any(deep(words[k].cx, words[k].cy) and _box_edge_dist(words[k].cx, words[k].cy, b) > words[k].text_height for k in rgrid.query(*b)):
                continue  # (a designator-like word hugging the outline is a pin name: G1, S2)
            inner: list[int] = []
            cuts: dict[int, tuple[float, float, float, float]] = {}
            reaches = pinned = False
            for i in og.query(b[0] - tol, b[1] - tol, b[2] + tol, b[3] + tol):
                x0, y0, x1, y1 = orth[i]
                in0, in1 = inside(x0, y0), inside(x1, y1)
                if in0 and in1:
                    inner.append(i)
                    if not (deep(x0, y0) and deep(x1, y1)):
                        reaches = True
                elif deep(x0, y0) and not in1:  # runs out of the box to the right / bottom
                    cuts[i] = (b[2], y0, x1, y1) if abs(y0 - y1) <= abs(x0 - x1) else (x0, b[3], x1, y1)
                    reaches = True
                elif deep(x1, y1) and not in0:  # comes in from the left / top
                    cuts[i] = (x0, y0, b[0], y1) if abs(y0 - y1) <= abs(x0 - x1) else (x0, y0, x1, b[1])
                    reaches = True
                elif in0 or in1:
                    pinned = True  # a line ending on the outline from outside: a pin
            # an outline drawn over the wiring -- wires cross it, none ends on it -- around connector
            # flags and their names is a highlight frame, not a symbol
            if cuts and not pinned and any(
                deep(words[k].cx, words[k].cy) and re.search(r"[A-Za-z]{2}", words[k].text) for k in tg.query(*b)
            ):
                frames.add(b)
                continue
            if reaches:
                drop.update(inner)
                clip.update(cuts)
            elif inner:
                # lines wholly inside that end on graphics drawn inside (an amplifier's triangle) are body
                inside_g = [g for g in list(prims.tris) + curves if inside(g[0], g[1]) and inside(g[2], g[3])]
                drop.update(
                    i for i in inner
                    if any(_pt_bbox_dist(px, py, g) <= tol for g in inside_g for px, py in ((orth[i][0], orth[i][1]), (orth[i][2], orth[i][3])))
                )
        if drop or clip:
            orth = [clip.get(i, s) for i, s in enumerate(orth) if i not in drop]
        if frames:
            boxes = [b for b in boxes if b not in frames]

    # a line drawn within closed triangles (the anode-cathode line through a diode) is their body
    strokes = list(prims.strokes)
    # likewise everything drawn inside a round outline (transistor, source): lines wholly inside are
    # body, and a pin line that runs on into the outline ends at it
    rings = [b for b in _dedupe(prims.rings) if max(b[2] - b[0], b[3] - b[1]) <= 30 * S]
    if rings and orth:
        rgr = Grid(10.0)
        for k, b in enumerate(rings):
            rgr.add(k, *b)

        def ell(b: tuple, x: float, y: float, pad: float) -> float:
            rx, ry = (b[2] - b[0]) / 2 + pad, (b[3] - b[1]) / 2 + pad
            return ((x - (b[0] + b[2]) / 2) / rx) ** 2 + ((y - (b[1] + b[3]) / 2) / ry) ** 2

        keep = []
        for s in orth:
            for b in (rings[k] for k in rgr.query(*s)):
                in0, in1 = ell(b, s[0], s[1], tol) <= 1, ell(b, s[2], s[3], tol) <= 1
                if in0 and in1:
                    strokes.append(s)
                    break
                if in0 != in1 and ell(b, *((s[0], s[1]) if in0 else (s[2], s[3])), -tol) < 1:
                    cx, cy, rx, ry = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2, (b[2] - b[0]) / 2, (b[3] - b[1]) / 2
                    if abs(s[1] - s[3]) <= abs(s[0] - s[2]):  # horizontal: cut where it crosses the outline
                        dx = rx * math.sqrt(max(0.0, 1 - ((s[1] - cy) / ry) ** 2))
                        s = (cx + dx, s[1], s[2], s[3]) if in0 else (s[0], s[1], cx - dx, s[3])
                    else:
                        dy = ry * math.sqrt(max(0.0, 1 - ((s[0] - cx) / rx) ** 2))
                        s = (s[0], cy + dy, s[2], s[3]) if in0 else (s[0], s[1], s[2], cy - dy)
                    if s[0] <= s[2] and s[1] <= s[3]:
                        keep.append(s)
                    break
            else:
                keep.append(s)
        orth = keep
    if prims.tris and orth:
        trg = Grid(10.0)
        for k, b in enumerate(prims.tris):
            trg.add(k, *b)

        def in_tri(x: float, y: float) -> bool:
            return any(b[0] - tol <= x <= b[2] + tol and b[1] - tol <= y <= b[3] + tol for b in (prims.tris[k] for k in trg.query(x, y, x, y)))

        keep = []
        for s in orth:
            within = in_tri(s[0], s[1]) and in_tri(s[2], s[3]) and in_tri((s[0] + s[2]) / 2, (s[1] + s[3]) / 2)
            (strokes if within else keep).append(s)
        orth = keep

    n = len(orth)
    _say(f"joining {_plural(n, 'wire segment')} into nets")
    uf = UnionFind()
    for i in range(n):
        uf.find(i)
    sgrid = Grid()
    for i, (x0, y0, x1, y1) in enumerate(orth):
        sgrid.add(i, x0 - tol, y0 - tol, x1 + tol, y1 + tol)

    def horiz(i: int) -> bool:
        return abs(orth[i][1] - orth[i][3]) <= abs(orth[i][0] - orth[i][2])

    # Where wires meet, the legs decide (circuit drawing convention): 2 legs are a bend or a
    # continuation, 3 legs (a T) join all three, 4 legs are two wires crossing -- only the straight
    # pairs go on. A junction dot always joins (below). An end where every line met runs back the
    # same way (a wire drawn over a pin line from its tip) is still a loose end of the drawing.
    style = prims.wire_style

    def half_w(i: int) -> float:
        st = style.get(orth[i])
        return 0.5 * st[0] if st and st[0] > 2 * tol else 0.0

    def leg_dirs(j: int, px: float, py: float, reach: float) -> list[tuple[int, int]]:
        """Directions (unit axis steps) in which line j leaves point P: one from an end, two through."""
        a0, b0, a1, b1 = orth[j]
        h = horiz(j)
        d = (1, 0) if h else (0, 1)
        if math.hypot(px - a0, py - b0) <= reach:
            return [d]
        if math.hypot(px - a1, py - b1) <= reach:
            return [(-d[0], -d[1])]
        return [d, (-d[0], -d[1])]

    endpoint_links = [[0, 0] for _ in range(n)]  # per seg, per end: number of connections
    t_cands: list[tuple[int, int, int]] = []  # (seg, end, line it ends on mid-way)
    for i, (x0, y0, x1, y1) in enumerate(orth):
        for e, (px, py) in enumerate(((x0, y0), (x1, y1))):
            ox, oy = (x1, y1) if e == 0 else (x0, y0)
            L = math.hypot(px - ox, py - oy) or 1.0
            ux, uy = (px - ox) / L, (py - oy) / L
            own = (round(-ux), round(-uy))
            ends: list[int] = []
            through: list[int] = []
            hw_i = half_w(i)
            q = tol + max(hw_i, 3 * tol)
            for j in sgrid.query(px - q, py - q, px + q, py + q):
                if j == i:
                    continue
                a0, b0, a1, b1 = orth[j]
                reach = tol + max(hw_i, half_w(j))
                if math.hypot(px - a0, py - b0) <= reach or math.hypot(px - a1, py - b1) <= reach:
                    ends.append(j)
                elif horiz(i) == horiz(j) and _pt_seg_dist(px, py, a0, b0, a1, b1) <= col_tol:
                    uf.union(i, j)  # colinear overlap -> continuation
                    endpoint_links[i][e] += 1
                elif horiz(i) != horiz(j) and _pt_seg_dist(px, py, a0, b0, a1, b1) <= reach:
                    through.append(j)
            dirs = {own}
            for j in ends + through:
                dirs.update(leg_dirs(j, px, py, tol + max(hw_i, half_w(j))))
            crossing = len(dirs) >= 4
            for j in ends:
                if crossing and horiz(j) != horiz(i):
                    continue  # two wires crossing at a point where both are split: only straight pairs
                a0, b0, a1, b1 = orth[j]
                uf.union(i, j)
                if horiz(i) != horiz(j) or max((a0 - px) * ux + (b0 - py) * uy, (a1 - px) * ux + (b1 - py) * uy) > tol:
                    endpoint_links[i][e] += 1
            if not crossing:
                for j in through:
                    a0, b0, a1, b1 = orth[j]
                    if t_min is not None:  # scans: a wire this long is wiring
                        if max(a1 - a0, b1 - b0) >= t_min:
                            uf.union(i, j)
                            endpoint_links[i][e] += 1
                    else:
                        t_cands.append((i, e, j))

    # A T on a vector page: the end joins the line it meets when that line is wiring, not a symbol's
    # drawing -- part of a wire run (a lone stroke with both ends free is a symbol's bar: a push
    # button's contact bar under its plunger, a capacitor plate, ground bars), not a closed outline
    # (a body drawn as lines, every end tied), not inside a symbol's body outline (a part's internal
    # drawing), and drawn with the same pen (line width and colour) when both are known: a symbol's
    # pin leads end on its thicker body bar
    if t_cands:
        g_open: dict[int, bool] = defaultdict(bool)
        g_segs: Counter = Counter()
        g_box: dict[int, list[float]] = {}
        for k in range(n):
            r = uf.find(k)
            g_open[r] |= 0 in endpoint_links[k]
            g_segs[r] += 1
            s = orth[k]
            b = g_box.setdefault(r, [s[0], s[1], s[2], s[3]])
            b[0], b[1], b[2], b[3] = min(b[0], s[0]), min(b[1], s[1]), max(b[2], s[2]), max(b[3], s[3])
        bgr = Grid(10.0)
        for k, b in enumerate(boxes):
            bgr.add(k, *b)

        def in_body(px: float, py: float) -> bool:
            return any(b[0] + tol < px < b[2] - tol and b[1] + tol < py < b[3] - tol
                       for b in (boxes[k] for k in bgr.query(px, py, px, py)))

        def same_pen(i: int, j: int) -> bool:
            # colour only: a thin stub ending on a thick bus is a T like any other (3 legs join);
            # width decides only which straight pairs go on at a 4-leg crossing
            si, sj = style.get(orth[i]), style.get(orth[j])
            return not si or not sj or si[1] == sj[1]

        def wiring(j: int) -> bool:
            r = uf.find(j)
            b = g_box[r]
            return g_open[r] and g_segs[r] >= 2 and max(b[2] - b[0], b[3] - b[1]) > internal_max

        # every T is judged on the wiring as drawn, before any T joins it to more
        accept = [(i, e, j) for i, e, j in t_cands
                  if wiring(j) and same_pen(i, j) and not in_body(*((orth[i][0], orth[i][1]) if e == 0 else (orth[i][2], orth[i][3])))]
        for i, e, j in accept:
            uf.union(i, j)
            endpoint_links[i][e] += 1

    # T-junctions at dots. A dot that only one line reaches joins nothing: it is symbol graphics
    # (the corner dots of a bridge rectifier), and the line ending in it stays a loose pin end
    dot_at: list[tuple[float, float, float]] = dots
    dgrid = Grid()
    for k, (x, y, r) in enumerate(dots):
        rr = max(r, tol) + 0.1
        hit = [j for j in sgrid.query(x - rr, y - rr, x + rr, y + rr) if _pt_seg_dist(x, y, *orth[j]) <= rr]
        if len(hit) < 2:
            continue
        dgrid.add(k, x - r, y - r, x + r, y + r)
        for j in hit[1:]:
            uf.union(hit[0], j)

    def at_dot(px: float, py: float) -> bool:
        for k in dgrid.query(px - tol, py - tol, px + tol, py + tol):
            x, y, r = dot_at[k]
            if math.hypot(px - x, py - y) <= r + tol:
                return True
        return False

    # body elements: ("D", seg) diag, ("C", bbox) curve, ("T", bbox) triangle, ("B", bbox) box, ("O", orth idx)
    elems: list[tuple[str, tuple]] = []
    for s in diag:
        elems.append(("D", s))
    for b in curves:
        elems.append(("C", b))
    for b in prims.tris:
        elems.append(("T", b))
    for b in boxes:
        elems.append(("B", b))
    for s in strokes:
        elems.append(("L", s))
    for b in _dedupe(prims.bars):
        elems.append(("P", b))

    def elem_bbox(e: tuple[str, tuple]) -> tuple:
        k, g = e
        if k in ("D", "L"):
            return (min(g[0], g[2]), min(g[1], g[3]), max(g[0], g[2]), max(g[1], g[3]))
        if k == "O":
            return orth[g]
        return g

    def touches(e: tuple[str, tuple], px: float, py: float) -> bool:
        k, g = e
        if k in ("D", "L"):
            return _pt_seg_dist(px, py, *g) <= tol
        if k in ("C", "T", "P"):
            return _pt_bbox_dist(px, py, g) <= tol
        if k == "B":
            return _box_edge_dist(px, py, g) <= tol
        return _pt_seg_dist(px, py, *orth[g]) <= tol

    egrid = Grid()
    for k, e in enumerate(elems):
        b = elem_bbox(e)
        egrid.add(k, b[0] - tol, b[1] - tol, b[2] + tol, b[3] + tol)

    # dangling endpoints
    dangling: list[tuple[int, int, float, float]] = []  # (seg, end, x, y)
    for i, (x0, y0, x1, y1) in enumerate(orth):
        for e, (px, py) in enumerate(((x0, y0), (x1, y1))):
            if endpoint_links[i][e] == 0 and not at_dot(px, py):
                dangling.append((i, e, px, py))

    # a wire ending straight in front of a pin line's loose end, a short gap apart with the pin's
    # number standing in the gap, meets that pin: the pin is drawn shorter than its electrical length
    ngrid = Grid(10.0)
    for k, w in enumerate(words):
        if re.fullmatch(r"\d{1,3}", w.text):
            ngrid.add(k, w.x0, w.top, w.x1, w.bottom)
    gap_max = 1.5 * TEXT_UNIT * S
    bare = [d for d in dangling if not any(touches(elems[k], d[2], d[3]) for k in egrid.query(d[2] - tol, d[3] - tol, d[2] + tol, d[3] + tol))]
    bgrid = Grid(10.0)
    for k, (i, e, px, py) in enumerate(bare):
        bgrid.add(k, px, py, px, py)
    joined: set[tuple[int, int]] = set()
    bridge: dict[tuple[int, int], int] = {}  # loose end -> the line across the gap
    for k, (i, e, px, py) in enumerate(bare):
        x0, y0, x1, y1 = orth[i]
        ux, uy = (px - (x1 if e == 0 else x0), py - (y1 if e == 0 else y0))
        L = math.hypot(ux, uy) or 1.0
        ux, uy = ux / L, uy / L
        for m in bgrid.query(px - gap_max, py - gap_max, px + gap_max, py + gap_max):
            j, f, qx, qy = bare[m]
            if m <= k or horiz(i) != horiz(j) or uf.find(i) == uf.find(j):
                continue
            along, off = (qx - px) * ux + (qy - py) * uy, abs((qy - py) * ux - (qx - px) * uy)
            if off > tol or not tol < along <= gap_max:
                continue
            lo, hi = (min(px, qx), max(px, qx)) if abs(ux) > 0.5 else (min(py, qy), max(py, qy))
            a0, b0, a1, b1 = orth[j]
            if ((a0 + a1 - 2 * qx) * ux + (b0 + b1 - 2 * qy) * uy) <= 0:
                continue  # the other line runs back into the gap: not facing
            gap_box = (lo + tol, py - tol, hi - tol, py + tol) if abs(ux) > 0.5 else (px - tol, lo + tol, px + tol, hi - tol)
            if any(
                s[0] <= gap_box[2] and s[2] >= gap_box[0] and s[1] <= gap_box[3] and s[3] >= gap_box[1]
                for s in (orth[q] for q in sgrid.query(*gap_box))
            ) or any(_bbox_gap(gap_box, elem_bbox(elems[q])) <= 0 for q in egrid.query(*gap_box)):
                continue  # something else lies in the gap
            # exactly one of the two is a pin line: short, its other end on a symbol
            pinlike = [
                math.hypot(s[2] - s[0], s[3] - s[1]) <= PIN_RUN_MAX * S
                and any(touches(elems[q], ex, ey) for q in egrid.query(ex - tol, ey - tol, ex + tol, ey + tol))
                for s, (ex, ey) in ((orth[i], (x1, y1) if e == 0 else (x0, y0)), (orth[j], (a1, b1) if f == 0 else (a0, b0)))
            ]
            if sum(pinlike) != 1:
                continue
            m3 = 3.5 * S
            box = (lo - S, py - m3, hi + S, py + m3) if abs(ux) > 0.5 else (px - m3, lo - S, px + m3, hi + S)
            if any(box[0] <= words[w].cx <= box[2] and box[1] <= words[w].cy <= box[3] for w in ngrid.query(*box)):
                uf.union(i, j)
                joined.update({(i, e), (j, f)})
                bridge[(round(px / tol), round(py / tol))] = j
                bridge[(round(qx / tol), round(qy / tol))] = i
    if joined:
        dangling = [d for d in dangling if (d[0], d[1]) not in joined]

    # orth segments whose interior is touched (no dot) by a dangling end of ANOTHER net: body edges
    body_orth: set[int] = set()
    for i, _e, px, py in dangling:
        for j in sgrid.query(px - tol, py - tol, px + tol, py + tol):
            if j == i or uf.find(j) == uf.find(i) or horiz(i) == horiz(j):
                continue
            a0, b0, a1, b1 = orth[j]
            if _pt_seg_dist(px, py, a0, b0, a1, b1) <= tol and math.hypot(px - a0, py - b0) > tol and math.hypot(px - a1, py - b1) > tol:
                body_orth.add(j)

    # a short free-standing stroke that a wire end points at, across its path and within PIN_GAP, is
    # a symbol body (capacitor plate, battery cell): a thick stroke leaves half its width as a gap
    seg_count = Counter(uf.find(i) for i in range(n))
    plates: set[int] = set()
    for i, e, px, py in dangling:
        x0, y0, x1, y1 = orth[i]
        ox, oy = (x1, y1) if e == 0 else (x0, y0)
        L = math.hypot(px - ox, py - oy) or 1.0
        ux, uy = (px - ox) / L, (py - oy) / L
        for j in sgrid.query(px - pin_gap, py - pin_gap, px + pin_gap, py + pin_gap):
            if j == i or horiz(j) == horiz(i) or seg_count[uf.find(j)] != 1 or endpoint_links[j] != [0, 0]:
                continue
            a0, b0, a1, b1 = orth[j]
            if max(a1 - a0, b1 - b0) > internal_max:
                continue
            if horiz(j):
                t = (b0 - py) / uy if abs(uy) > 0.5 else -1.0
                hit = a0 - tol <= px <= a1 + tol
            else:
                t = (a0 - px) / ux if abs(ux) > 0.5 else -1.0
                hit = b0 - tol <= py <= b1 + tol
            if hit and 0 < t <= pin_gap:
                body_orth.add(j)
                plates.add(j)

    # preliminary clusters over non-orth elements
    cuf = UnionFind()

    def cluster_elems(elist: list[tuple[str, tuple]], grid: Grid) -> None:
        for k, e in enumerate(elist):
            cuf.find(k)
            b = elem_bbox(e)
            for m in grid.query(b[0] - tol, b[1] - tol, b[2] + tol, b[3] + tol):
                if m <= k:
                    continue
                e2 = elist[m]
                b2 = elem_bbox(e2)
                if _bbox_gap(b, b2) > tol:
                    continue
                # box vs something fully inside it (not touching its outline) is not a touch
                if e[0] == "B" or e2[0] == "B":
                    box, other = (b, b2) if e[0] == "B" else (b2, b)
                    if e[0] == "B" and e2[0] == "B":
                        continue  # two boxes are two symbols (e.g. stacked connector units)
                    if (other[0] > box[0] + tol and other[2] < box[2] - tol and other[1] > box[1] + tol and other[3] < box[3] - tol):
                        continue
                cuf.union(k, m)

    cluster_elems(elems, egrid)

    # "internal" orth nets (small line groups whose loose ends all sit on one symbol) -> body
    net_segs: dict[int, list[int]] = defaultdict(list)
    for i in range(n):
        net_segs[uf.find(i)].append(i)
    dangling_by_net: dict[int, list[tuple[int, int, float, float]]] = defaultdict(list)
    for d in dangling:
        dangling_by_net[uf.find(d[0])].append(d)

    def touched_elems(px: float, py: float) -> list[int]:
        return [k for k in egrid.query(px - tol, py - tol, px + tol, py + tol) if touches(elems[k], px, py)]

    def numbered_end(i: int, e: int) -> Optional[int]:
        """The pin number standing nearest beside the last PIN_RUN_MAX of line i before its end e."""
        x0, y0, x1, y1 = orth[i]
        px, py, ox, oy = (x0, y0, x1, y1) if e == 0 else (x1, y1, x0, y0)
        run, m = PIN_RUN_MAX * S, 3.5 * S
        h = horiz(i)
        q = (px - run if ox < px else px + run) if h else (py - run if oy < py else py + run)
        lo, hi = min(q, px if h else py), max(q, px if h else py)
        best, bd = None, m
        for k in (ngrid.query(lo, py - m, hi, py + m) if h else ngrid.query(px - m, lo, px + m, hi)):
            w = words[k]
            along, a0, a1 = (w.cx, w.top, w.bottom) if h else (w.cy, w.x0, w.x1)
            c = py if h else px
            gap = c - a1 if a1 <= c + tol else a0 - c
            if lo - S <= along <= hi + S and -tol <= gap <= bd:
                best, bd = k, max(gap, 0.0)
        return best

    for root, segs in net_segs.items():
        if len(segs) > 10:
            continue
        xs0 = min(orth[s][0] for s in segs)
        ys0 = min(orth[s][1] for s in segs)
        xs1 = max(orth[s][2] for s in segs)
        ys1 = max(orth[s][3] for s in segs)
        if xs1 - xs0 > internal_max or ys1 - ys0 > internal_max:
            continue
        if any(s in body_orth for s in segs):
            body_orth.update(segs)  # a small stroke group that a pin ends on mid-way: a symbol's bar with its hooks
            continue
        ends = dangling_by_net.get(root, [])
        if not ends:
            continue
        roots = set()
        loose = 0
        for _, _, px, py in ends:
            t = touched_elems(px, py)
            loose += not t
            roots.update(cuf.find(k) for k in t)
        tiny = xs1 - xs0 <= tiny_net and ys1 - ys0 <= tiny_net
        # (a tiny stroke off one symbol with a free end is its flourish: the hook of a Schottky bar)
        if (not loose and (len(roots) == 1 or tiny)) or (tiny and len(roots) == 1):
            # ... but a wire that ties numbered pins of one symbol together is a wire
            if not tiny and len({numbered_end(i, e) for i, e, _, _ in ends} - {None}) >= 2:
                continue
            body_orth.update(segs)

    # add body orth segments as elements and recluster
    for j in sorted(body_orth):
        elems.append(("O", j))
    egrid = Grid()
    for k, e in enumerate(elems):
        b = elem_bbox(e)
        egrid.add(k, b[0] - tol, b[1] - tol, b[2] + tol, b[3] + tol)
    cuf = UnionFind()
    cluster_elems(elems, egrid)
    body_orth_set = body_orth

    def blade_over(px: float, py: float, ux: float, uy: float) -> list[int]:
        """An open switch contact: a slanted blade hinged further in on this pin's axis lifts its
        free end over the pin end, however long the blade (the gap is the blade's rise). The free
        end may stop short of the pin end or overshoot it by up to a quarter of the blade's reach."""
        for k in egrid.query(px - internal_max, py - internal_max, px + internal_max, py + internal_max):
            if elems[k][0] != "D":
                continue
            g = elems[k][1]
            for (ax, ay), (bx, by) in (((g[0], g[1]), (g[2], g[3])), ((g[2], g[3]), (g[0], g[1]))):
                along_a, off_a = (ax - px) * ux + (ay - py) * uy, abs((ay - py) * ux - (ax - px) * uy)
                along_b, off_b = (bx - px) * ux + (by - py) * uy, abs((by - py) * ux - (bx - px) * uy)
                if off_a <= tol and along_a > tol and abs(along_b) <= max(tol, 0.25 * along_a) \
                        and max(tol, 0.08 * along_a) < off_b <= along_a + tol:
                    return [k]
        return []

    # terminals = dangling ends (of non-body nets) that touch a body element -- or that point at
    # one within PIN_GAP (symbols such as relay contacts leave a small gap after the pin line)
    _say("finding symbols and their pins")
    terminals: list[Terminal] = []
    term_at: set[tuple] = set()
    for i, e, px, py in dangling:
        if i in body_orth_set:
            continue
        x0, y0, x1, y1 = orth[i]
        ox, oy = (x1, y1) if e == 0 else (x0, y0)
        L = math.hypot(px - ox, py - oy) or 1.0
        ux, uy = (px - ox) / L, (py - oy) / L
        t = [k for k in touched_elems(px, py) if not (elems[k][0] == "O" and uf.find(elems[k][1]) == uf.find(i))]
        # a pin leaves its box outward; a line inside a box ending on its outline (a table rule of
        # the title block, a divider) is the box's own drawing
        def outward(k: int, ex: float, ey: float) -> bool:
            b = elems[k][1]
            if elems[k][0] != "B":
                return True
            if b[0] + tol < (px + ox) / 2 < b[2] - tol and b[1] + tol < (py + oy) / 2 < b[3] - tol:
                return False
            # a pin meets its box head-on; a line running along the outline does not enter it
            return min(abs(ex - b[0]), abs(ex - b[2])) <= tol if abs(uy) < 0.5 else min(abs(ey - b[1]), abs(ey - b[3])) <= tol

        t = [k for k in t if outward(k, px, py)]
        if not t:
            step = 0.25 * S
            while step <= pin_gap and not t:
                qx, qy = px + ux * step, py + uy * step
                t = [k for k in touched_elems(qx, qy) if (elems[k][0] != "O" or elems[k][1] in plates) and outward(k, qx, qy)]
                step += 0.25 * S
        if not t:
            t = blade_over(px, py, ux, uy)
        if not t:
            continue
        key = (uf.find(i), round(px / tol), round(py / tol))
        if key in term_at:
            continue  # the same loose end drawn twice (a wire laid over the pin line)
        term_at.add(key)
        terminals.append(Terminal(pno, px, py, i, uf.find(i), ux, uy, cluster=t[0]))

    # a symbol drawn as one stroke path (a power / ground symbol with its stem) may start right on
    # a wire end that also joins other wires (a junction): that contact point is its pin too
    tgrid0 = Grid(10.0)
    for ti, t in enumerate(terminals):
        tgrid0.add(ti, t.x, t.y, t.x, t.y)
    for k, (kind, s) in enumerate(elems):
        if kind != "L":
            continue
        for (px, py), (qx, qy) in (((s[0], s[1]), (s[2], s[3])), ((s[2], s[3]), (s[0], s[1]))):
            if any(math.hypot(terminals[ti].x - px, terminals[ti].y - py) <= tol for ti in tgrid0.query(px - tol, py - tol, px + tol, py + tol)):
                continue
            for j in sgrid.query(px - tol, py - tol, px + tol, py + tol):
                a0, b0, a1, b1 = orth[j]
                if j in body_orth or not (math.hypot(px - a0, py - b0) <= tol or math.hypot(px - a1, py - b1) <= tol):
                    continue
                L = math.hypot(qx - px, qy - py) or 1.0
                terminals.append(Terminal(pno, px, py, j, uf.find(j), (qx - px) / L, (qy - py) / L, cluster=k))
                tgrid0.add(len(terminals) - 1, px, py, px, py)
                break

    # small symbol pieces a hair apart (relay contact circles, capacitor plates) form one part
    root0 = [cuf.find(k) for k in range(len(elems))]
    pre_bbox: dict[int, list[float]] = {}
    pre_box: set[int] = set()
    for k, e in enumerate(elems):
        r, b = root0[k], elem_bbox(e)
        if r in pre_bbox:
            bb = pre_bbox[r]
            bb[0], bb[1], bb[2], bb[3] = min(bb[0], b[0]), min(bb[1], b[1]), max(bb[2], b[2]), max(bb[3], b[3])
        else:
            pre_bbox[r] = list(b)
        if e[0] == "B":
            pre_box.add(r)
    term_roots = {root0[t.cluster] for t in terminals}
    small = {r for r in term_roots if r not in pre_box and pre_bbox[r][2] - pre_bbox[r][0] <= 30 * S and pre_bbox[r][3] - pre_bbox[r][1] <= 30 * S}
    puf = UnionFind()
    for k, e in enumerate(elems):
        if root0[k] not in small:
            continue
        b = elem_bbox(e)
        for m in egrid.query(b[0] - part_gap, b[1] - part_gap, b[2] + part_gap, b[3] + part_gap):
            if root0[m] != root0[k] and root0[m] in small and _bbox_gap(b, elem_bbox(elems[m])) <= part_gap:
                puf.union(root0[k], root0[m])
    for k in range(len(elems)):
        cuf.union(puf.find(root0[k]), root0[k])
    # two parallel plates facing each other across a gap of about a text height, each fed by its
    # own wire from the outside, are one capacitor (or battery cell)
    plate_seg: dict[int, tuple] = {}  # elem -> centre line (x0, y0, x1, y1)
    feeds: dict[int, list[tuple[float, float]]] = defaultdict(list)
    for t in terminals:
        feeds[t.cluster].append((t.dx, t.dy))
    for k, e in enumerate(elems):
        if k not in feeds:
            continue
        if e[0] == "O" and (e[1] in plates or (seg_count[uf.find(e[1])] == 1 and max(orth[e[1]][2] - orth[e[1]][0], orth[e[1]][3] - orth[e[1]][1]) <= internal_max)):
            plate_seg[k] = orth[e[1]]
        elif e[0] == "P":
            b = e[1]
            plate_seg[k] = (b[0], (b[1] + b[3]) / 2, b[2], (b[1] + b[3]) / 2) if b[2] - b[0] > b[3] - b[1] else ((b[0] + b[2]) / 2, b[1], (b[0] + b[2]) / 2, b[3])

    def faces(ka: int, kb: int) -> bool:
        """A wire feeds plate ka heading toward plate kb."""
        a, b = plate_seg[ka], plate_seg[kb]
        vx, vy = (b[0] + b[2] - a[0] - a[2]) / 2, (b[1] + b[3] - a[1] - a[3]) / 2
        return any(dx * vx + dy * vy > 0 for dx, dy in feeds[ka])

    pgrid = Grid(10.0)
    for k, s in plate_seg.items():
        pgrid.add(k, *s)
    reach = 8.0 * S
    for ka, s1 in plate_seg.items():
        hz = abs(s1[1] - s1[3]) <= abs(s1[0] - s1[2])
        for kb in pgrid.query(s1[0] - reach, s1[1] - reach, s1[2] + reach, s1[3] + reach):
            s2 = plate_seg[kb]
            if kb <= ka or hz != (abs(s2[1] - s2[3]) <= abs(s2[0] - s2[2])):
                continue
            lo, hi = (0, 2) if hz else (1, 3)
            ov = min(s1[hi], s2[hi]) - max(s1[lo], s2[lo])
            d = abs(s1[1] - s2[1]) if hz else abs(s1[0] - s2[0])
            if ov >= 0.5 * min(s1[hi] - s1[lo], s2[hi] - s2[lo]) and d <= reach and faces(ka, kb) and faces(kb, ka):
                cuf.union(ka, kb)
    for t in terminals:
        t.cluster = cuf.find(t.cluster)

    # cluster bboxes
    cl_bbox: dict[int, list[float]] = {}
    cl_isbox: dict[int, bool] = defaultdict(bool)
    for k, e in enumerate(elems):
        r = cuf.find(k)
        b = elem_bbox(e)
        if r in cl_bbox:
            bb = cl_bbox[r]
            bb[0], bb[1], bb[2], bb[3] = min(bb[0], b[0]), min(bb[1], b[1]), max(bb[2], b[2]), max(bb[3], b[3])
        else:
            cl_bbox[r] = list(b)
        if e[0] == "B":
            cl_isbox[r] = True
    frame = {r for r, bb in cl_bbox.items() if bb[2] - bb[0] > 0.5 * pw and bb[3] - bb[1] > 0.5 * ph}
    terminals = [t for t in terminals if t.cluster not in frame]
    term_clusters = {t.cluster for t in terminals}
    cl_elems: dict[int, list[tuple]] = defaultdict(list)
    for k, e in enumerate(elems):
        r = cuf.find(k)
        if r in term_clusters:
            cl_elems[r].append((e[0], elem_bbox(e)))

    # a small "x" of two crossing strokes at the end of a lone wire is a no-connect mark, not a
    # symbol (neighbouring marks may have merged into one cluster): the wire end stays a pin of
    # the part it comes from, the mark gets no terminal
    tcl: dict[int, list[Terminal]] = defaultdict(list)
    for t in terminals:
        tcl[t.cluster].append(t)

    def is_nc_mark(r: int) -> bool:
        el = cl_elems[r]
        tis = tcl.get(r, [])
        if not tis or len(el) != 2 * len(tis) or any(k != "D" for k, _ in el):
            return False
        for t in tis:
            near = [
                b for _, b in el
                if b[0] - tol <= t.x <= b[2] + tol and b[1] - tol <= t.y <= b[3] + tol
                and b[2] - b[0] <= 4 * S and b[3] - b[1] <= 4 * S
            ]
            if len(near) != 2:
                return False
        return True

    nc_marks = {r for r in cl_elems if is_nc_mark(r)}
    if nc_marks:
        terminals = [t for t in terminals if t.cluster not in nc_marks]
        term_clusters -= nc_marks
        for r in nc_marks:
            del cl_elems[r]

    def word_cluster_dist(wb: tuple, r: int) -> float:
        best = 1e9
        for kind, b in cl_elems[r]:
            if kind == "B" and b[0] <= wb[0] and wb[2] <= b[2] and b[1] <= wb[1] and wb[3] <= b[3]:
                d = min(wb[0] - b[0], b[2] - wb[2], wb[1] - b[1], b[3] - wb[3])
            else:
                d = _bbox_gap(wb, b)
            if d < best:
                best = d
        return best

    # ---------------------------------------------------------------- words
    _say(f"reading pin numbers, designators and net names ({_plural(len(terminals), 'pin')})")
    # pin numbers: text right beside a terminal's pin line -- the straight run of wire that ends at
    # the pin, followed back through colinear pieces (exports split a stub at every text anchor)
    # up to PIN_RUN_MAX; the number nearest the symbol end wins
    pin_run_max = PIN_RUN_MAX * S

    def pin_run(t: Terminal) -> tuple[float, float, float, float]:
        x0, y0, x1, y1 = orth[t.seg]
        h = abs(t.dy) < 0.5
        # far end of the pin segment
        fx, fy = (x1, y1) if math.hypot(x0 - t.x, y0 - t.y) <= math.hypot(x1 - t.x, y1 - t.y) else (x0, y0)
        seen = {t.seg}
        while math.hypot(fx - t.x, fy - t.y) < pin_run_max and not at_dot(fx, fy):
            nxt = None
            for j in sgrid.query(fx - tol, fy - tol, fx + tol, fy + tol):
                if j in seen or horiz(j) != h:
                    continue
                a0, b0, a1, b1 = orth[j]
                if math.hypot(fx - a0, fy - b0) <= tol:
                    nxt, far = j, (a1, b1)
                elif math.hypot(fx - a1, fy - b1) <= tol:
                    nxt, far = j, (a0, b0)
                else:
                    continue
                break
            if nxt is None:
                j = bridge.get((round(fx / tol), round(fy / tol)))
                if j is None or j in seen:
                    break
                a0, b0, a1, b1 = orth[j]
                nxt, far = j, ((a1, b1) if math.hypot(fx - a0, fy - b0) <= math.hypot(fx - a1, fy - b1) else (a0, b0))
            seen.add(nxt)
            fx, fy = far
        d = math.hypot(fx - t.x, fy - t.y)
        # a long pin drawn as one line of its own carries its number about midway
        own = math.hypot(x1 - x0, y1 - y0)
        reach = max(pin_run_max, min(own, 2.5 * pin_run_max)) if len(seen) == 1 else pin_run_max
        if d > reach:
            fx, fy = t.x - t.dx * reach, t.y - t.dy * reach
        return (min(t.x, fx), min(t.y, fy), max(t.x, fx), max(t.y, fy))

    wgrid = Grid(10.0)
    for k, w in enumerate(words):
        wgrid.add(k, w.x0, w.top, w.x1, w.bottom)

    heights = sorted(w.text_height for w in words)
    # titles / sheet headings are much taller than the drawing's text and are never net labels
    max_label_h = 2.2 * heights[len(heights) // 2] if heights else 1e9
    term_seg = {t.seg for t in terminals}
    term_net = {t.net for t in terminals}

    def on_wire(w: Word) -> Optional[int]:
        """The wire a text is written along: its baseline a hair off the line, the wire running
        under most of it (rotated text stands beside a vertical wire the same way), or level text
        starting right at a vertical wire. The wire connects something but is not itself a pin
        line (text over a pin line is the part's)."""
        h = w.text_height
        q = (w.x0 - 0.5 * h, w.top, w.x1 + 0.5 * h, w.bottom) if w.vertical else (w.x0 - 0.5 * h, w.bottom - 0.1 * h, w.x1 + 0.5 * h, w.bottom + 0.5 * h)
        for j in sgrid.query(*q):
            if j in body_orth_set or j in term_seg or uf.find(j) not in term_net:
                continue
            x0, y0, x1, y1 = orth[j]
            if horiz(j) == w.vertical:
                # level text that starts (or ends) right at a vertical wire, the wire passing its baseline
                ok = not w.vertical and (-0.2 * h <= w.x0 - x0 <= 0.4 * h or -0.2 * h <= x0 - w.x1 <= 0.4 * h) and y0 <= w.bottom <= y1 + 0.4 * h
            elif w.vertical:
                gap = min(abs(w.x0 - x0), abs(x0 - w.x1))
                ok = (w.x1 <= x0 or x0 <= w.x0) and gap <= 0.4 * h and min(y1, w.bottom) - max(y0, w.top) >= 0.6 * (w.bottom - w.top)
            else:
                ok = -0.15 * h <= y0 - w.bottom <= 0.4 * h and min(x1, w.x1) - max(x0, w.x0) >= 0.6 * (w.x1 - w.x0)  # (an underscore may dip onto it)
            if ok:
                return j
        return None

    def near_symbol(w: Word) -> bool:
        """Within 1.5 text heights of symbol graphics, but not inside a box (a pin name)."""
        m = 1.5 * w.text_height
        for k in egrid.query(w.x0 - m, w.top - m, w.x1 + m, w.bottom + m):
            b = elem_bbox(elems[k])
            if elems[k][0] == "B" and b[0] < w.cx < b[2] and b[1] < w.cy < b[3]:
                continue
            if _bbox_gap(w.bbox, b) < m:
                return True
        return False

    annotation: list[set[str]] = []

    def wire_under(w: Word) -> Optional[int]:
        """The wire a net name is written along (see on_wire). A designator or value stands by
        its symbol, and a text that annotates a symbol elsewhere on the page (a part number
        repeated by every relay) is no net name either."""
        if not re.search(r"[A-Za-z]", w.text) or VALUE_RE.match(w.text) or w.text_height > max_label_h:
            return None
        if near_symbol(w) or _in_phrase(words, wgrid, w, ("pin",)):
            return None
        if not annotation:
            annotation.append({v.text for v in words if near_symbol(v) and on_wire(v) is None})
        return None if w.text in annotation[0] else on_wire(w)
    # when the drawing colours reference designators differently from plain pin numbers, a word
    # in the refdes colour is never a pin number (C7 beside a capacitor's pin is its refdes)
    pin_color = _dominant_color([w for w in words if re.fullmatch(r"\d{1,3}", w.text)])
    colour_split = bool(refdes_color and pin_color and pin_color != refdes_color)
    cand: list[tuple[float, int, int]] = []
    for ti, t in enumerate(terminals):
        x0, y0, x1, y1 = pin_run(t)
        for k in wgrid.query(x0 - 5 * S, y0 - 5 * S, x1 + 5 * S, y1 + 5 * S):
            w = words[k]
            # a box pin may carry a word-like designator (TAB_15F, EP_1) printed like the pin numbers
            loose_pin = cl_isbox[t.cluster] and bool(pin_color) and w.color == pin_color and bool(PIN_WORD_RE.match(w.text))
            if not (PINNUM_RE.match(w.text) or loose_pin) or (refdes_color and w.color == refdes_color and (len(w.text) > 2 or colour_split)):
                continue
            if re.match(r"[A-Z]+\d{3}", w.text):
                continue  # lettered pin numbers (grid arrays) run to two digits: U201A is a designator
            if VALUE_UNIT_RE.match(w.text) and not cl_isbox[t.cluster]:
                continue
            if not cl_isbox[t.cluster] and VALUE_RE.match(w.text) and not w.text.isdigit():
                continue  # a rating (10V, 2W) printed by a discrete part
            if abs(t.dy) < 0.5:  # horizontal pin line: number just above/below it
                if not (x0 - S <= w.cx <= x1 + S):
                    continue
                gap = y0 - w.bottom if w.cy < y0 else w.top - y0
                if gap < -max(1.2 * S, 0.2 * w.text_height) or gap > 3.5 * S:
                    continue
                score = abs(gap) + 0.1 * abs(w.cx - t.x)
            else:  # vertical pin line: number left/right of it
                if not (y0 - S <= w.cy <= y1 + S):
                    continue
                gap = x0 - w.x1 if w.cx < x0 else w.x0 - x0
                if gap < -max(1.2 * S, 0.2 * w.text_height) or gap > 3.5 * S:
                    continue
                score = abs(gap) + 0.1 * abs(w.cy - t.y)
            if not any(ch.isdigit() for ch in w.text):
                score += 3.0 * S  # a pin's name (G, K) may stand by it too: the number wins
            cand.append((score, ti, k))

    pin_word: dict[int, int] = {}  # terminal -> word taken as its pin number

    def assign_pins(prefer: set[int]) -> None:
        """Greedy nearest-first; terminals of the clusters in `prefer` are served first."""
        for ti in range(len(terminals)):
            terminals[ti].pin = None
        pin_word.clear()
        for w in words:
            if w.role == "pin":
                w.role = ""
        order = sorted(cand, key=lambda c: (0 if terminals[c[1]].cluster in prefer else 1, c))
        for _score, ti, k in order:
            if terminals[ti].pin is None and not words[k].role:
                terminals[ti].pin = words[k].text
                pin_word[ti] = k
                words[k].role = "pin"

    # first pass so that pin numbers that look like a refdes (C1, R2) are not taken for one
    assign_pins(set())
    # a symbol prints its pin numbers on one side of its pin lines (above / left): where most of a
    # symbol's numbers sit, a number on the other side of a line is its neighbour's
    def side(ti: int, k: int) -> tuple[bool, bool]:
        t, w = terminals[ti], words[k]
        horiz_t = abs(t.dy) < 0.5
        return horiz_t, (w.cy < t.y) if horiz_t else (w.cx < t.x)

    sides: dict[tuple, Counter] = defaultdict(Counter)
    for ti, k in pin_word.items():
        h, s_ = side(ti, k)
        sides[(terminals[ti].cluster, h)][s_] += 1
    usual = {key: c.most_common(1)[0][0] for key, c in sides.items() if sum(c.values()) >= 3 and c.most_common(1)[0][1] >= 0.75 * sum(c.values())}
    if usual:
        cand = [
            (sc + (2.0 * S if (key := (terminals[ti].cluster, side(ti, k)[0])) in usual and side(ti, k)[1] != usual[key] else 0.0), ti, k)
            for sc, ti, k in cand
        ]
        assign_pins(set())

    def clear(x0: float, y0: float, x1: float, y1: float, own: int) -> bool:
        """True if no wire or other symbol graphic crosses the corridor box."""
        if x1 <= x0 or y1 <= y0:
            return True
        for j in sgrid.query(x0, y0, x1, y1):
            s = orth[j]
            if s[0] <= x1 and s[2] >= x0 and s[1] <= y1 and s[3] >= y0:
                return False
        for k in egrid.query(x0, y0, x1, y1):
            if cuf.find(k) == own:
                continue
            b = elem_bbox(elems[k])
            if b[0] <= x1 and b[2] >= x0 and b[1] <= y1 and b[3] >= y0:
                return False
        return True

    def local_bb(r: int, t: Terminal) -> Optional[list[float]]:
        """Extent of the connector graphics next to this terminal (a wide cluster such as a
        column of stacked connectors must not lend its far edge to every terminal). Box
        outlines are never connector graphics."""
        horiz_t = abs(t.dy) < 0.5
        out: Optional[list[float]] = None
        for kind, b in cl_elems.get(r, []):
            if kind == "B":
                continue
            if horiz_t:
                if b[3] < t.y - 3 * S or b[1] > t.y + 3 * S:
                    continue
                if (t.dx < 0 and not (t.x - local_span <= b[2] and b[0] <= t.x + 0.5 * S)) or (
                    t.dx > 0 and not (t.x - 0.5 * S <= b[2] and b[0] <= t.x + local_span)
                ):
                    continue
            else:
                if b[2] < t.x - 3 * S or b[0] > t.x + 3 * S:
                    continue
                if (t.dy < 0 and not (t.y - local_span <= b[3] and b[1] <= t.y + 0.5 * S)) or (
                    t.dy > 0 and not (t.y - 0.5 * S <= b[3] and b[1] <= t.y + local_span)
                ):
                    continue
            out = list(b) if out is None else [min(out[0], b[0]), min(out[1], b[1]), max(out[2], b[2]), max(out[3], b[3])]
        return out

    # refdes -> symbol cluster: each refdes goes to its nearest symbol, preferring symbols it
    # sits above (the usual placement), so stacked units (J891A over J891B) stay apart
    cl_refdes: dict[int, list[str]] = defaultdict(list)
    pairs: list[tuple[float, int, int]] = []
    # text repeated on the page is a part value (AGN2004H), not a refdes (a mention inside a line of
    # notes -- "K1 L1 L2 0.98" -- is no repeat of the part's label); in the refdes colour only the
    # loosely shaped ones (a part number by every relay) -- a strict designator may label each unit
    repeats = Counter(w.text for w in words if not _in_phrase(words, wgrid, w) and not (refdes_color and REFDES_RE.match(w.text)))
    # text inside a box symbol level with one of its pins, starting right at that pin, is the
    # pin's name (LED2, A0) even when it reads like a designator
    in_box_name: set[int] = set()
    nterm0 = Counter(t.cluster for t in terminals)
    for t in terminals:
        if not cl_isbox[t.cluster] or nterm0[t.cluster] < 3:
            continue
        for k in wgrid.query(t.x - 12 * S, t.y - 12 * S, t.x + 12 * S, t.y + 12 * S):
            w = words[k]
            h = w.text_height
            if not any(kind == "B" and b[0] < w.cx < b[2] and b[1] < w.cy < b[3] for kind, b in cl_elems[t.cluster]):
                continue
            if abs(t.dy) < 0.5:
                if abs(w.cy - t.y) <= 0.6 * h and min(abs(w.x0 - t.x), abs(w.x1 - t.x)) <= 3 * h:
                    in_box_name.add(k)
            elif abs(w.cx - t.x) <= 0.6 * h and min(abs(w.top - t.y), abs(w.bottom - t.y)) <= 3 * h:
                in_box_name.add(k)

    # a one-pin symbol with a name written on its far side is a connector flag: a designator-looking
    # word further away than that name (a neighbour's value) is not its refdes. A row of such flags
    # merged into one cluster (stacked, all facing one way, each with its own name) takes none
    flag_name_d: dict[int, float] = {}
    cl_terms0: dict[int, list[Terminal]] = defaultdict(list)
    for t in terminals:
        cl_terms0[t.cluster].append(t)
    for r, ts in cl_terms0.items():
        if cl_isbox[r] or len({(round(t.dx), round(t.dy)) for t in ts}) != 1:
            continue
        ds = []
        for t in ts:
            lbb = local_bb(r, t)
            hit = None if lbb is None else _far_word(words, wgrid, t, lbb, lambda a, b_, c, d_, r=r: clear(a, b_, c, d_, r), S, max_label_h)
            if hit is None or _refdes_like(words[hit[0]], refdes_color):
                break
            ds.append(hit[1])
        else:
            flag_name_d[r] = ds[0] if len(ds) == 1 else -1.0

    prefix_n = Counter(re.match(r"[A-Z]*", w.text).group() for w in words if REFDES_RE.match(w.text))

    def stacked_under_ref(w: Word) -> bool:
        h = w.text_height
        if w.vertical:  # rotated lines stack sideways, aligned at their start
            return any(
                v is not w and v.vertical and _refdes_like(v, refdes_color) and min(abs(v.bottom - w.bottom), abs(v.top - w.top)) <= 0.5 * h
                and -0.2 * h <= w.x0 - v.x1 <= 0.6 * h  # (lines of text read upward follow left to right)
                for v in (words[k] for k in wgrid.query(w.x0 - 2 * h, w.top, w.x1 + 2 * h, w.bottom))
            )
        return any(
            v is not w and not v.vertical and REFDES_RE.match(v.text) and abs(v.x0 - w.x0) <= 0.5 * h and -0.2 * h <= w.top - v.bottom <= 0.6 * h
            for v in (words[k] for k in wgrid.query(w.x0 - h, w.top - 2 * h, w.x1 + h, w.top))
        )

    for k, w in enumerate(words):
        placeholder = bool(PLACEHOLDER_RE.match(w.text))
        if w.role or k in in_box_name or not (placeholder or (repeats[w.text] <= 2 and _refdes_like(w, refdes_color))):
            continue
        if refdes_color and w.color and w.color != refdes_color and not placeholder:
            continue
        if not REFDES_RE.match(w.text) and not placeholder and stacked_under_ref(w):
            continue  # the second line under a designator is the part's value / part number
        # a part number (LM317, VCA810) reads like a designator too, but its prefix is rare on the
        # page and its number long: it only names a symbol no real designator claims
        m = re.match(r"([A-Z]*)(\d*)", w.text)
        odd = 10.0 * S if prefix_n[m.group(1)] <= 1 and len(m.group(2)) >= 3 else 0.0
        for r in term_clusters:
            bb = cl_bbox[r]
            # how far a symbol's designator may stand: a flag none, a two-pin part some text
            # heights, a large part (op-amp, IC) further still
            lim = (15.0 if nterm0[r] < 2 else 25.0 if nterm0[r] == 2 else REFDES_REACH) * S
            if _bbox_gap(w.bbox, tuple(bb)) >= lim:
                continue
            d = word_cluster_dist(w.bbox, r)
            if r in flag_name_d and d > flag_name_d[r]:
                continue
            if cl_isbox[r] and nterm0[r] >= 3 and bb[0] < w.cx < bb[2] and bb[1] < w.cy < bb[3]:
                d = min(d, 2.0 * S)  # a designator printed inside a large part's body (not a pin name)
            if d < lim:
                if w.top > bb[1] + S:
                    d += 1.5 * S  # not above the symbol
                if not (bb[0] - S <= w.cx <= bb[2] + S) and w.bottom > bb[1] and w.top < bb[3]:
                    d += 2.0 * S  # beside the symbol, not centred over / under it: a neighbour's label passing by
                pairs.append((d + odd, k, r))
    # a word right by one symbol is that symbol's, never a far unnumbered block's
    near_d: dict[int, float] = {}
    for d, k, r in pairs:
        near_d[k] = min(near_d.get(k, 1e9), d)
    n_numbered = Counter(terminals[ti].cluster for ti in pin_word)
    pairs = [p for p in pairs if not cl_isbox[p[2]] or nterm0[p[2]] < 3 or 2 * n_numbered[p[2]] >= nterm0[p[2]] or p[0] <= 2.5 * near_d[p[1]] + 3.0 * S]
    pairs.sort()
    # every symbol carries its own designator: words and symbols are matched one to one at the
    # least total distance (C4 printed against C3's plate still goes to the capacitor below it);
    # a designator left over (a second unit's name) joins its nearest symbol. Units of one part
    # (K1A, K1B) nearest to the same symbol drawing stay together on it
    nearest: dict[int, tuple[float, int]] = {}
    for d, k, r in pairs:
        nearest.setdefault(k, (d, r))
    units: dict[tuple, list[int]] = defaultdict(list)
    for k, (_d, r) in nearest.items():
        if not PLACEHOLDER_RE.match(words[k].text):
            units[(re.sub(r"[A-Z]$", "", words[k].text), r)].append(k)
    fixed = {k: nearest[k] for ks in units.values() if len(ks) > 1 for k in ks}
    taken = {r for _d, r in fixed.values()}
    best_of = _match([p for p in pairs if p[1] not in fixed and p[2] not in taken], REFDES_REACH * S)
    best_of.update(fixed)
    for d, k, r in pairs:
        if k not in best_of and d < 15.0 * S and wire_under(words[k]) is None:  # (one written along a wire is a net name)
            best_of[k] = (d, r)
    ref_name: dict[int, str] = {}
    n_placeholder: Counter = Counter()
    for k, (_d, r) in sorted(best_of.items(), key=lambda kv: kv[1][0]):
        text = words[k].text
        if PLACEHOLDER_RE.match(text):
            n_placeholder[text] += 1
            text = f"{text}{pno}.{n_placeholder[text]}"  # R? -> R?4.2: unique, still reads as unannotated
        ref_name[k] = text
        cl_refdes[r].append(text)
        words[k].role = "refdes"
    # a part number printed by the symbol (AD8051, BC337) reads like a designator too; of two such
    # words on one symbol the designator is the one whose prefix the page uses more often, with
    # the shorter number
    prefix_n = Counter(re.match(r"[A-Z]*", w.text).group() for w in words if REFDES_RE.match(w.text))
    text_n = Counter(w.text for w in words)

    def ref_rank(t: str) -> tuple:
        # (prefix rarity, repeated on the page -- a value repeats, a designator does not -- digits);
        # an unannotated designator (D?) is a designator by its very form
        if re.match(r"[A-Z]{1,3}\?", t):
            return (-10**6, False, 0)
        m = re.match(r"([A-Z]*)(\d*)", t)
        return (-prefix_n[m.group(1)], text_n[t] > 1, len(m.group(2)))

    for r, refs in cl_refdes.items():
        if len(refs) > 1:
            best = min(ref_rank(t) for t in refs)
            drop = {t for t in refs if ref_rank(t)[:2] > best[:2] or (ref_rank(t)[:2] == best[:2] and ref_rank(t)[2] > best[2] and ref_rank(t)[2] >= 3)}
            if drop:
                cl_refdes[r] = [t for t in refs if t not in drop]
                for k in best_of:
                    if ref_name[k] in drop and best_of[k][1] == r:
                        words[k].role = ""
    # a small symbol is never anonymous while a designator-like word sits by one of its pins: when
    # that is the only number on its pins ("C1" beside one capacitor lead, the other lead bare) it
    # is the symbol's refdes, not a pin number
    pin_words: dict[int, list[int]] = defaultdict(list)
    for ti, k in pin_word.items():
        pin_words[terminals[ti].cluster].append(k)
    # letter prefixes that number several pins of one symbol (grid arrays: A1, B17) are pin numbering
    pin_prefixes = {
        p for ks in pin_words.values()
        for p, n in Counter(re.match(r"[A-Z]*", words[k].text).group() for k in ks).items() if p and n > 1
    }
    nterm = Counter(t.cluster for t in terminals)
    for r in term_clusters:
        ks = pin_words.get(r, [])
        if r in cl_refdes or not 2 <= nterm[r] <= 3 or len(ks) != 1:
            continue
        m = re.fullmatch(r"([A-Z]{1,3})\d{1,4}", words[ks[0]].text)
        if m and m.group(1) not in pin_prefixes:
            cl_refdes[r].append(words[ks[0]].text)
            words[ks[0]].role = "refdes"

    # box symbols with several pins and no reference designator (hierarchical blocks, devices drawn
    # as a plain box) are parts too when they carry a title at the top-left corner (their name) or
    # numbered pins (then named BOX<page>.<n>)
    by_cluster: dict[int, list[int]] = defaultdict(list)
    for ti, t in enumerate(terminals):
        by_cluster[t.cluster].append(ti)

    def titled_inside(b: list) -> bool:
        """A device name written inside the box, well clear of its outline (pin names hug the
        outline next to their pins)."""
        for k in wgrid.query(*b):
            w = words[k]
            h = w.text_height
            if w.role or not (b[0] < w.cx < b[2] and b[1] < w.cy < b[3]) or not re.search(r"[A-Za-z]{2}", w.text):
                continue
            if min(w.x0 - b[0], b[2] - w.x1, w.top - b[1], b[3] - w.bottom) >= 1.5 * h:
                return True
        return False

    nblock = 0
    for r, tis in by_cluster.items():
        if r in cl_refdes or not cl_isbox[r] or len(tis) < 3:
            continue
        numbered = sum(1 for ti in tis if terminals[ti].pin) >= max(2, len(tis) // 2)
        b = cl_bbox[r]
        best, bd = None, 1e9
        for k in wgrid.query(b[0] - 2 * S, b[1] - 10 * S, b[0] + 0.25 * (b[2] - b[0]), b[1] + 1):
            w = words[k]
            if w.role or w.vertical or w.bottom > b[1] + 1 or w.x0 < b[0] - 2 * S:
                continue
            if not (REFDES_RE.match(w.text) or REFDES_LONG_RE.match(w.text) or REFDES_LOOSE_RE.match(w.text)):
                continue  # a heading above the box ("CHANNEL") is not its name
            d = (b[1] - w.bottom) + abs(w.x0 - b[0])
            if d < bd:
                best, bd = k, d
        if best is None and numbered and refdes_color:
            # or a name in the refdes colour beside the box (rotated along a tall box, for instance)
            for k in wgrid.query(b[0] - 15 * S, b[1] - 15 * S, b[2] + 15 * S, b[3] + 15 * S):
                w = words[k]
                if w.role or w.color != refdes_color or not _labelish(w.text) or len(w.text) < 2:
                    continue
                if b[0] <= w.cx <= b[2] and b[1] <= w.cy <= b[3]:
                    continue  # inside: a pin name
                d = _bbox_gap(w.bbox, tuple(b))
                if d < 15 * S and d < bd and not any(r2 != r and word_cluster_dist(w.bbox, r2) < d for r2 in term_clusters):
                    best, bd = k, d  # (a name nearer another symbol is that one's)
        if best is None and not numbered and not titled_inside(b):
            continue
        nblock += 1
        if best is not None:
            cl_refdes[r].append(words[best].text)
            words[best].role = "refdes"
        else:
            cl_refdes[r].append(f"BOX{pno}.{nblock}")

    # a symbol DRAWN as a switch is a part even with no designator beside it (switches of an off-board
    # instrument or a multiplexer drawn as bare contacts). Symbols drawn close together (a force and a
    # sense switch side by side, a tight column of mux switches) merge into one cluster, so every
    # unnamed cluster is searched for switches: two of its pins entering from opposite sides on one
    # axis with a contact blade or round contacts between them. Each becomes its own part, named
    # SW?<page>.<n> like unannotated parts; the cluster's other pins stay as they were.
    nsw = 0
    sw_made: set[int] = set()
    next_cl = max(list(cl_bbox) + [t.cluster for t in terminals] + [0]) + 1

    def pair_shape(ti: int, tj: int, el: list, others: Iterable[Terminal] = ()) -> Optional[tuple[dict, list, tuple, float]]:
        """(shape, elements, bbox, pin distance) of what is drawn between two pins facing each other on
        one line; None when the pins do not face each other or nothing is drawn between them.
        ``others``: the symbol's other pins -- strokes nearer another pin row belong to that row."""
        a, b = terminals[ti], terminals[tj]
        if a.dx * b.dx + a.dy * b.dy > -0.9:
            return None
        vx, vy = b.x - a.x, b.y - a.y
        dist = math.hypot(vx, vy)
        if dist <= 0 or (vx * a.dx + vy * a.dy) < 0.9 * dist or abs(vx * a.dy - vy * a.dx) > 0.25 * dist:
            return None
        horiz_ab = abs(vx) >= abs(vy)
        mid = (a.y + b.y) / 2 if horiz_ab else (a.x + b.x) / 2
        lo, hi = (min(a.x, b.x), max(a.x, b.x)) if horiz_ab else (min(a.y, b.y), max(a.y, b.y))
        lim = 0.45 * dist
        rows_ = [abs((o.y if horiz_ab else o.x) - mid) for o in others]
        rows_ = [g_ for g_ in rows_ if g_ > tol]
        if rows_:
            lim = min(lim, 0.5 * min(rows_))
        sel = []
        for kind, eb in el:
            along_c = (eb[0] + eb[2]) / 2 if horiz_ab else (eb[1] + eb[3]) / 2
            across_c = (eb[1] + eb[3]) / 2 if horiz_ab else (eb[0] + eb[2]) / 2
            if lo - 0.05 * dist <= along_c <= hi + 0.05 * dist and abs(across_c - mid) <= lim:
                sel.append((kind, eb))
        if not sel:
            return None
        shape = dict(Counter("O" if kind in ("L", "P") else kind for kind, _ in sel))
        shape.update(_shape_marks(sel, [a, b], False))
        bb = (min([e[1][0] for e in sel] + [a.x, b.x]), min([e[1][1] for e in sel] + [a.y, b.y]),
              max([e[1][2] for e in sel] + [a.x, b.x]), max([e[1][3] for e in sel] + [a.y, b.y]))
        return shape, sel, bb, dist

    # an OPEN switch is often drawn as two pieces that do not touch (the blade lifted off the far
    # contact): two one-pin pieces whose pins face each other on one line, every stroke of both lying
    # between the pins and together drawn as a switch, are one symbol
    tgrid1 = Grid(10.0)
    halves = {}
    for r, tis in by_cluster.items():
        if r not in cl_refdes and not cl_isbox[r] and len(tis) == 1 and cl_elems.get(r):
            t = terminals[tis[0]]
            halves[r] = tis[0]
            tgrid1.add(r, t.x, t.y, t.x, t.y)
    reach_ = local_span
    pairs_h = []
    for r, ti in halves.items():
        t = terminals[ti]
        for r2 in tgrid1.query(t.x - reach_, t.y - reach_, t.x + reach_, t.y + reach_):
            if r2 <= r or r2 not in halves:
                continue
            el = cl_elems[r] + cl_elems[r2]
            got_ = pair_shape(ti, halves[r2], el)
            if got_ is None or len(got_[1]) != len(el) or got_[3] > reach_:
                continue  # a piece with strokes outside the span between the pins is something else
            shape, _sel, bb, dist = got_
            if shape_kind(Component(pno, [], bb, False, terminals=[ti, halves[r2]], shape=shape)) == "switch":
                pairs_h.append((dist, r, r2))
    joined: set[int] = set()
    for _dist, r, r2 in sorted(pairs_h):
        if r in joined or r2 in joined:
            continue
        joined |= {r, r2}
        cl_elems[r] = cl_elems[r] + cl_elems.pop(r2)
        b, b2 = cl_bbox[r], cl_bbox[r2]
        cl_bbox[r] = [min(b[0], b2[0]), min(b[1], b2[1]), max(b[2], b2[2]), max(b[3], b2[3])]
        terminals[halves[r2]].cluster = r
        by_cluster[r] = by_cluster[r] + by_cluster.pop(r2)
    # strokes of no symbol (no pin ends on them): switches drawn INSIDE a box whose pins sit on the
    # outline have their blades here, apart from the box
    loose_el = [(e[0], elem_bbox(e)) for k, e in enumerate(elems) if cuf.find(k) not in cl_elems]
    loose_ids = {id(e) for e in loose_el}
    for r, tis in list(by_cluster.items()):
        # two switches drawn tight together (force/sense pairs) can merge into one named cluster: a
        # cluster with two blades and four pins is split like an unnamed one
        named_split = (r in cl_refdes and r not in sw_made and not cl_isbox[r] and len(tis) >= 4
                       and sum(1 for e in cl_elems.get(r, []) if e[0] == "D") >= 2)
        if (r in cl_refdes and not named_split) or len(tis) < 2:
            continue
        made: list[int] = []
        outline: list = []
        el = cl_elems.get(r, [])
        if cl_isbox[r]:
            # an unnamed box (a multiplexer / switch block drawn as a rectangle): search what is drawn
            # inside it, without its outline
            b = cl_bbox[r]
            area = max(1e-6, (b[2] - b[0]) * (b[3] - b[1]))
            outline = [e for e in el if e[0] == "B" and (e[1][2] - e[1][0]) * (e[1][3] - e[1][1]) >= 0.5 * area]
            el = [e for e in el if e not in outline] + [
                e for e in loose_el if b[0] <= e[1][0] and e[1][2] <= b[2] and b[1] <= e[1][1] and e[1][3] <= b[3]]
        cands = []
        for i, ti in enumerate(tis):
            for tj in tis[i + 1:]:
                got_ = pair_shape(ti, tj, el, [terminals[x] for x in tis if x not in (ti, tj)])
                if got_ is None:
                    continue
                shape, sel, bb, dist = got_
                if shape_kind(Component(pno, [], bb, False, terminals=[ti, tj], shape=shape)) == "switch":
                    cands.append((dist, ti, tj, sel, bb))
        used: set[int] = set()
        chosen = []
        for dist, ti, tj, sel, bb in sorted(cands, key=lambda c: c[0]):
            if ti in used or tj in used:
                continue
            used |= {ti, tj}
            chosen.append((ti, tj))
        if not chosen:
            continue
        if named_split and 2 * len(chosen) != len(tis):
            continue  # a named symbol is split only into whole switches (a relay keeps its coil)
        if len(tis) == 2 and not cl_isbox[r]:
            nsw += 1
            cl_refdes[r].append(f"SW?{pno}.{nsw}")
            sw_made.add(r)
            continue

        def axis_gap(e, ti: int, tj: int) -> Optional[float]:
            """Distance of element e from the line between the pins, None if beside their span."""
            a, b = terminals[ti], terminals[tj]
            h = abs(b.x - a.x) >= abs(b.y - a.y)
            lo, hi = sorted((a.x, b.x) if h else (a.y, b.y))
            al = (e[1][0] + e[1][2]) / 2 if h else (e[1][1] + e[1][3]) / 2
            ac = (e[1][1] + e[1][3]) / 2 if h else (e[1][0] + e[1][2]) / 2
            dist = hi - lo
            gap = abs(ac - ((a.y + b.y) / 2 if h else (a.x + b.x) / 2))
            return gap if lo - 0.05 * dist <= al <= hi + 0.05 * dist and gap <= 0.45 * dist else None

        # each drawn element goes to the nearest switch (neighbours drawn close share no strokes)
        owned: dict[int, list] = defaultdict(list)
        rest = []
        for e in el:
            gaps_ = [(g_, k) for k, (ti, tj) in enumerate(chosen) if (g_ := axis_gap(e, ti, tj)) is not None]
            if gaps_:
                owned[min(gaps_)[1]].append(e)
            else:
                rest.append(e)
        # a switch is a drawing of its own: if a stroke left over in the cluster touches it, or another
        # pin of the cluster ends on its strokes, it is a piece of a bigger symbol (an op-amp's triangle
        # between two facing pins, its supply pins ending on the triangle's sides), not a switch
        while True:
            paired = {ti for k in owned for ti in chosen[k]}
            others = [terminals[ti] for ti in tis if ti not in paired]
            bad = [k for k, es in owned.items()
                   if any(_bbox_gap(e[1], x[1]) <= part_gap for e in es for x in rest)
                   or any(_pt_bbox_dist(t.x, t.y, e[1]) <= tol for e in es for t in others)]
            if not bad:
                break
            for k in bad:
                rest.extend(owned.pop(k))
        for k, (ti, tj) in enumerate(chosen):
            if k not in owned:
                continue
            sel = owned[k]
            a, b = terminals[ti], terminals[tj]
            shape = dict(Counter("O" if kind in ("L", "P") else kind for kind, _ in sel))
            shape.update(_shape_marks(sel, [a, b], False))
            bb = (min([e[1][0] for e in sel] + [a.x, b.x]), min([e[1][1] for e in sel] + [a.y, b.y]),
                  max([e[1][2] for e in sel] + [a.x, b.x]), max([e[1][3] for e in sel] + [a.y, b.y]))
            if shape_kind(Component(pno, [], bb, False, terminals=[ti, tj], shape=shape)) != "switch":
                rest.extend(sel)
                continue
            nsw += 1
            nr, next_cl = next_cl, next_cl + 1
            cl_refdes[nr].append(f"SW?{pno}.{nsw}")
            sw_made.add(nr)
            cl_elems[nr] = list(sel)
            cl_bbox[nr] = list(bb)
            cl_isbox[nr] = False
            terminals[ti].cluster = terminals[tj].cluster = nr
            made.append(nr)
        cl_elems[r] = outline + [e for e in rest if id(e) not in loose_ids]
        if named_split and made:
            # each designator of the merged cluster goes to the switch it sits nearest to
            ws = [k for k, (_d, r_) in best_of.items() if r_ == r and ref_name.get(k) in cl_refdes[r]]
            got_k: set[int] = set()
            got_r: set[int] = set()
            for dd, k, nr in sorted((_bbox_gap(words[k].bbox, tuple(cl_bbox[nr])), k, nr) for k in ws for nr in made):
                if k in got_k or nr in got_r:
                    continue
                got_k.add(k)
                got_r.add(nr)
                cl_refdes[nr] = [ref_name[k]]
                best_of[k] = (dd, nr)
            keep = [ref_name[k] for k in ws if k not in got_k]
            if any(terminals[ti].cluster == r for ti in tis):
                cl_refdes[r] = keep or list(cl_refdes[r])
            else:
                cl_refdes.pop(r, None)
                for k in ws:
                    if k not in got_k:
                        words[k].role = ""

    # what every unnamed symbol with 2+ pins looks like, and why no switch was seen in it (for the page
    # report: the drawing is not shared, so the log must show what the engine saw)
    unnamed: list[tuple[int, bool, str]] = []
    left: dict[int, list[int]] = defaultdict(list)
    for ti, t in enumerate(terminals):
        left[t.cluster].append(ti)
    for r, tis in left.items():
        if r in cl_refdes or len(tis) < 2:
            continue
        el = cl_elems.get(r, [])
        kinds_ = Counter("O" if kind in ("L", "P") else kind for kind, _ in el)
        desc = " ".join(f"{n}{k}" for k, n in sorted(kinds_.items())) or "no strokes"
        pairs_ = [p for i, ti in enumerate(tis) for tj in tis[i + 1:] if (p := pair_shape(ti, tj, el)) is not None]
        if cl_isbox[r]:
            desc += "; boxed, no switch drawn inside between facing pins"
        elif not pairs_:
            desc += "; no two pins face each other with strokes between them"
        else:
            shape = min(pairs_, key=lambda p: p[3])[0]
            marks = " ".join(f"{k}={v}" for k, v in sorted(shape.items()))
            desc += f"; {len(pairs_)} facing pin pair(s), between the nearest: {marks} (not a switch shape)"
        unnamed.append((len(tis), bool(cl_isbox[r]), desc))

    # anonymous clusters: off-page/power connectors if a label sits on their far side,
    # otherwise part of the nearest refdes'd cluster (e.g. a relay's separate contact circle)
    terms_by_cl: dict[int, list[int]] = defaultdict(list)
    for ti, t in enumerate(terminals):
        terms_by_cl[t.cluster].append(ti)

    labels: list[tuple[str, int, Word]] = []
    # pieces right next to a refdes'd symbol (a lone relay contact circle) belong to it
    for r, tis in terms_by_cl.items():
        if r in cl_refdes:
            continue
        bb = tuple(cl_bbox[r])
        best, bd = None, join_gap
        for r2 in cl_refdes:
            if r2 in sw_made:
                continue  # a switch found by its drawing alone takes no loose pieces
            b2 = tuple(cl_bbox[r2])
            if cl_isbox[r2] and _bbox_gap(bb, b2) > 0:
                continue
            d = _bbox_gap(bb, b2)
            if d <= bd:
                best, bd = r2, d
        if best is not None:
            cl_elems[best].extend(cl_elems.get(r, []))
            for ti in tis:
                terminals[ti].cluster = best
    # second pass: a pin number belongs to the part's pin, never to the connector flag that
    # shares the same stub of wire (flags carry net names, not pin numbers)
    assign_pins(set(cl_refdes))
    terms_by_cl = defaultdict(list)
    for ti, t in enumerate(terminals):
        terms_by_cl[t.cluster].append(ti)
    # a one-pin connector symbol carries a net name on its far side, never a designator -- even when
    # the name reads like one (a bus line named CLK1_2): such a word goes back to the label pass
    ref_k: dict[str, list[int]] = defaultdict(list)
    for k, w in enumerate(words):
        if w.role == "refdes":
            ref_k[ref_name.get(k, w.text)].append(k)
    for r in list(cl_refdes):
        tis = terms_by_cl.get(r, [])
        ks = {k for name in cl_refdes[r] for k in ref_k.get(name, [])}
        if cl_isbox[r] or len(tis) != 1 or not ks:
            continue
        t = terminals[tis[0]]
        lbb = local_bb(r, t)
        if lbb is None:
            continue
        for k in ks:
            words[k].role = ""
        hit = _far_word(words, wgrid, t, lbb, lambda a, b_, c, d_, r=r: clear(a, b_, c, d_, r), S, max_label_h)
        for k in ks:
            if hit is None or k != hit[0]:
                words[k].role = "refdes"
        if hit is not None and hit[0] in ks:
            name = ref_name.get(hit[0], words[hit[0]].text)
            cl_refdes[r] = [x for x in cl_refdes[r] if x != name]
            if not cl_refdes[r]:
                del cl_refdes[r]
    # a label goes to the flag it sits closest to: a flag whose own text is missing may otherwise
    # reach across (up to FAR_LABEL_MAX) and take the label of a neighbouring connector
    own = FAR_LABEL_OWN * S
    flag_terms = [ti for r, tis in terms_by_cl.items() if r not in cl_refdes for ti in tis]
    tgrid = Grid(10.0)
    for ti in flag_terms:
        tgrid.add(ti, terminals[ti].x, terminals[ti].y, terminals[ti].x, terminals[ti].y)

    def owned_elsewhere(k: int, ti: int, gap: float) -> bool:
        """Word k is within FAR_LABEL_OWN of another flag's wire end while terminal ti is far away."""
        if gap <= own:
            return False
        w = words[k]
        for tj in tgrid.query(w.x0 - own, w.top - own, w.x1 + own, w.bottom + own):
            if tj == ti:
                continue
            u = terminals[tj]
            if abs(u.y - w.cy) <= 2.6 * S and min(abs(u.x - w.x0), abs(u.x - w.x1)) <= own:
                return True
        return False

    claims: dict[int, tuple[float, int, int]] = {}  # word -> (score, cluster, terminal)
    pending = deque((r, ti) for r, tis in terms_by_cl.items() if r not in cl_refdes for ti in tis)
    while pending:
        r, ti = pending.popleft()
        t = terminals[ti]
        lbb = local_bb(r, t)
        if lbb is None:
            continue
        hit = _far_word(
            words, wgrid, t, lbb, lambda a, b_, c, d_, r=r: clear(a, b_, c, d_, r), S, max_label_h,
            blocked=lambda k, d, ti=ti: (k in claims and claims[k][0] <= d) or owned_elsewhere(k, ti, d),
        )
        if hit is None:
            continue
        k, d = hit
        if k in claims:
            pending.append(claims[k][1:])  # the flag that loses the word searches again
        claims[k] = (d, r, ti)
    got: set[int] = set()
    for k, (_d, r, ti) in claims.items():
        w, t = words[k], terminals[ti]
        w.role = "label"
        t.label = w.text
        labels.append((w.text, t.net, w))
        got.add(r)
    for r, tis in terms_by_cl.items():
        if r in cl_refdes or r in got:
            continue
        bb = cl_bbox[r]
        best, bd = None, 4.0 * S
        for r2 in cl_refdes:
            if r2 in sw_made:
                continue
            d = _bbox_gap(tuple(bb), tuple(cl_bbox[r2]))
            if d < bd:
                best, bd = r2, d
        if best is not None:
            cl_elems[best].extend(cl_elems.get(r, []))
            for ti in tis:
                terminals[ti].cluster = best

    # units of one part (K3_1A, K3_1B) drawn touching each other are one symbol
    unit_base = lambda t: re.sub(r"[A-Z]$", "", t)  # noqa: E731
    by_base: dict[str, list[int]] = defaultdict(list)
    for r, refs in cl_refdes.items():
        if not cl_isbox[r]:
            for b_ in {unit_base(t) for t in refs}:
                by_base[b_].append(r)
    nt_cl = Counter(t.cluster for t in terminals)

    def whole_switch(r: int) -> bool:
        """A complete switch drawing of its own: two pins and a blade (F/S pairs stay two parts)."""
        return nt_cl[r] == 2 and any(k == "D" for k, _ in cl_elems.get(r, []))

    for r in list(cl_refdes):
        if r not in cl_refdes or cl_isbox[r]:
            continue
        for r2 in {q for t in cl_refdes[r] for q in by_base.get(unit_base(t), ())}:
            if r2 == r or r2 not in cl_refdes:
                continue
            if whole_switch(r) and whole_switch(r2):
                continue
            if not set(cl_refdes[r]) & set(cl_refdes[r2]) and _bbox_gap(tuple(cl_bbox[r]), tuple(cl_bbox[r2])) <= join_gap:
                nt_cl[r] += nt_cl.pop(r2, 0)
                cl_refdes[r] += cl_refdes.pop(r2)
                cl_elems[r].extend(cl_elems.pop(r2, []))
                b, b2 = cl_bbox[r], cl_bbox[r2]
                cl_bbox[r] = [min(b[0], b2[0]), min(b[1], b2[1]), max(b[2], b2[2]), max(b[3], b2[3])]
                for t in terminals:
                    if t.cluster == r2:
                        t.cluster = r

    # a wire end on nothing but long plain rules that no designator or label claims is a line of a
    # table or title block (its dividers end on the rules without junction dots), not a pin
    def ruled(r: int) -> bool:
        el = cl_elems.get(r, [])
        return bool(el) and all(kind == "O" and max(b[2] - b[0], b[3] - b[1]) > internal_max for kind, b in el)

    terminals = [t for t in terminals if t.label is not None or t.cluster in cl_refdes or not ruled(t.cluster)]

    # components
    # a cluster holding the designators of separate parts (test points drawn touching), one per pin
    # and all pins entering from one side, is that many one-pin parts: each pin goes to its nearest designator
    word_of = {name: k for k, name in ref_name.items()}
    split_terms: dict[int, list[tuple[str, list[int]]]] = {}
    for r, refs in cl_refdes.items():
        tis = [ti for ti, t in enumerate(terminals) if t.cluster == r]
        bases = {unit_base(t) for t in refs}
        if cl_isbox[r] or len(refs) < 2 or len(bases) != len(refs) or len(tis) != len(refs) or not all(t in word_of for t in refs):
            continue
        if len({(round(terminals[ti].dx), round(terminals[ti].dy)) for ti in tis}) != 1:
            continue  # (pins facing each other are one two-pin part)
        pairs_ = sorted(
            (_pt_bbox_dist(terminals[ti].x, terminals[ti].y, words[word_of[t]].bbox), ti, t) for ti in tis for t in refs
        )
        got: dict[str, list[int]] = {}
        used_t: set[int] = set()
        for _d, ti, t in pairs_:
            if ti not in used_t and t not in got:
                got[t] = [ti]
                used_t.add(ti)
        split_terms[r] = sorted(got.items())
    _say("recognising the parts from their drawn shapes")
    comps: list[Component] = []
    cl_comp: dict[int, int] = {}
    for r, refs in cl_refdes.items():
        shape = dict(Counter("O" if kind in ("L", "P") else kind for kind, _ in cl_elems.get(r, [])))
        shape.update(_shape_marks(cl_elems.get(r, []), [t for t in terminals if t.cluster == r], bool(cl_isbox[r])))
        if r in split_terms:
            for name, tis in split_terms[r]:
                t0 = terminals[tis[0]]
                for ti in tis:
                    terminals[ti].comp = len(comps)
                w = words[word_of[name]]
                bb = (min(t0.x, w.x0), min(t0.y, w.top), max(t0.x, w.x1), max(t0.y, w.bottom))
                comps.append(Component(pno, [name], bb, False, terminals=list(tis), shape=shape))
            continue
        cl_comp[r] = len(comps)
        comps.append(Component(pno, sorted(set(refs)), tuple(cl_bbox[r]), cl_isbox[r], shape=shape))
    for ti, t in enumerate(terminals):
        ci = cl_comp.get(t.cluster)
        if ci is not None:
            t.comp = ci
            comps[ci].terminals.append(ti)

    # the drawn shape of each connector flag, in the frame of its wire (power and ground symbols
    # are identical copies, so the same shape stands for the same net -- see build_design)
    g = 0.5 * S
    for t in terminals:
        if t.comp is not None:
            continue
        el = cl_elems.get(t.cluster, [])
        bb = cl_bbox.get(t.cluster)
        if not el or (len(el) < 2 and el[0][0] in "OLPD") or bb is None or max(bb[2] - bb[0], bb[3] - bb[1]) > 30 * S or any(kind == "B" for kind, _ in el):
            continue  # (a lone stroke is a piece of some symbol, not a connector flag)
        sig = []
        for kind, b in el:
            xs, ys = [], []
            for x, y in ((b[0], b[1]), (b[2], b[3]), (b[0], b[3]), (b[2], b[1])):
                vx, vy = x - t.x, y - t.y
                xs.append(round((-vx * t.dy + vy * t.dx) / g))
                ys.append(round((vx * t.dx + vy * t.dy) / g))
            sig.append(("O" if kind in ("L", "P") else kind, min(xs), min(ys), max(xs), max(ys)))
        t.mark = tuple(sorted(sig))

    # pin names: text inside a box symbol, level with the pin
    for c in comps:
        if not c.is_box:
            continue
        b = c.bbox
        for ti in c.terminals:
            t = terminals[ti]
            best, bd = None, 60.0 * S
            for k in wgrid.query(b[0], b[1], b[2], b[3]):
                w = words[k]
                if w.role or not (b[0] - 0.5 * S <= w.cx <= b[2] + 0.5 * S and b[1] - 0.5 * S <= w.cy <= b[3] + 0.5 * S):
                    continue
                if abs(t.dy) < 0.5:
                    if abs(w.cy - t.y) > 2.6 * S:
                        continue
                    d = min(abs(w.x0 - t.x), abs(w.x1 - t.x))
                else:
                    if abs(w.cx - t.x) > 2.6 * S:
                        continue
                    d = min(abs(w.top - t.y), abs(w.bottom - t.y))
                if d < bd:
                    best, bd = w, d
            if best is not None:
                t.pin_name = best.text
        names = {terminals[ti].pin_name for ti in c.terminals if terminals[ti].pin_name}
        if names:
            for k in wgrid.query(b[0], b[1], b[2], b[3]):
                w = words[k]
                if w.text in names and not w.role and b[0] <= w.cx <= b[2] and b[1] <= w.cy <= b[3]:
                    w.role = "pinname"

    # net aliases: leftover text (in the connector-label colour) sitting right on top of a wire
    label_color = _dominant_color([w for _, _, w in labels])
    for w in words:
        if w.role or not label_color or w.color != label_color or len(w.text) < 3:
            continue
        if REFDES_RE.match(w.text) or PINNUM_RE.match(w.text):
            continue
        for j in sgrid.query(w.x0, w.bottom - 1, w.x1, w.bottom + 2.5 * S):
            if j in body_orth_set or not horiz(j):
                continue
            x0, y0, x1, _ = orth[j]
            if 0 <= y0 - w.bottom <= 2.0 * S and x0 - 0.5 * S <= w.x0 and w.x1 <= x1 + 0.5 * S:
                w.role = "label"
                labels.append((w.text, uf.find(j), w))
                break

    # local net labels: a name written along a wire (see wire_under)
    for w in words:
        if w.role:
            continue
        j = wire_under(w)
        if j is not None:
            w.role = "label"
            labels.append((w.text, uf.find(j), w))

    seg_net = [uf.find(i) for i in range(n)]
    return PageNetlist(
        pno, pw, ph, orth, seg_net, terminals, comps, labels, words, prims.source, refdes_color, S, prims.text_size,
        ocr_regions=list(getattr(prims, "ocr_regions", ())), unnamed=unnamed,
    )


def _match(pairs: list[tuple[float, int, int]], miss: float) -> dict[int, tuple[float, int]]:
    """Least-cost one-to-one assignment of words k to clusters r over candidate (cost, k, r)
    pairs; a word may stay unassigned at cost ``miss``. Exact (over its 4 nearest) per connected group of up to 8
    words, greedy nearest-first beyond."""
    by_k: dict[int, list[tuple[float, int]]] = defaultdict(list)
    by_r: dict[int, list[int]] = defaultdict(list)
    for d, k, r in pairs:
        by_k[k].append((d, r))
        by_r[r].append(k)
    out: dict[int, tuple[float, int]] = {}
    seen: set[int] = set()
    for k0 in by_k:
        if k0 in seen:
            continue
        group, todo = [], [k0]
        seen.add(k0)
        while todo:
            k = todo.pop()
            group.append(k)
            for _d, r in by_k[k]:
                for k2 in by_r[r]:
                    if k2 not in seen:
                        seen.add(k2)
                        todo.append(k2)
        if len(group) > 8:
            used: set[int] = set()
            for d, k, r in sorted((d, k, r) for k in group for d, r in by_k[k]):
                if k not in out and r not in used:
                    out[k] = (d, r)
                    used.add(r)
            continue
        group.sort(key=lambda k: min(d for d, _ in by_k[k]))
        best: list = [math.inf, {}]

        def dfs(i: int, cost: float, used: set, cur: dict) -> None:
            if cost >= best[0]:
                return
            if i == len(group):
                best[0], best[1] = cost, dict(cur)
                return
            k = group[i]
            for d, r in sorted(by_k[k])[:4]:
                if r not in used:
                    used.add(r)
                    cur[k] = (d, r)
                    dfs(i + 1, cost + d, used, cur)
                    del cur[k]
                    used.discard(r)
            dfs(i + 1, cost + miss, used, cur)

        dfs(0, 0.0, set(), {})
        out.update(best[1])
    return out


def _dominant_color(words: list[Word]) -> tuple:
    counts: dict[tuple, int] = defaultdict(int)
    for w in words:
        counts[w.color] += 1
    if not counts:
        return ()
    c, k = max(counts.items(), key=lambda kv: kv[1])
    return c if k >= 3 else ()


def _in_phrase(words: list[Word], wgrid: Grid, w: Word, skip: tuple = ()) -> bool:
    """Another word on the same line a space away: part of a note or value, never one net name.
    Words with a role in ``skip`` (a pin number before the name) do not count."""
    h = w.text_height
    if w.vertical:
        return any(v is not w and v.role not in skip and v.vertical and abs(v.cx - w.cx) < 0.3 * h and v.bottom > w.top - h and v.top < w.bottom + h
                   for v in (words[k] for k in wgrid.query(w.x0, w.top - h, w.x1, w.bottom + h)))
    return any(v is not w and v.role not in skip and not v.vertical and abs(v.cy - w.cy) < 0.3 * h and v.x1 > w.x0 - h and v.x0 < w.x1 + h
               for v in (words[k] for k in wgrid.query(w.x0 - h, w.top, w.x1 + h, w.bottom)))


def _labelish(text: str) -> bool:
    # a two-letter word (HT, OE) can be a name; single letters are zone marks and pin names; letters
    # on both sides of the number (P5V, UP5V) make a name, not a grid pin number
    return bool(re.search(r"[A-Za-z0-9]", text)) and not VALUE_RE.match(text) and (
        not PINNUM_RE.match(text) or bool(re.fullmatch(r"[A-Z]{2}|[A-Z]{1,2}\d{1,3}[A-Z]", text)))


def _far_word(
    words: list[Word],
    wgrid: Grid,
    t: Terminal,
    bb: list[float],
    clear=None,
    S: float = 1.0,
    max_h: float = 1e9,
    blocked=None,
) -> Optional[tuple[int, float]]:
    """(word index, score) of the text on the far side of a connector symbol, level with the
    terminal. Text further than FAR_LABEL_NEAR away only counts with a clear line of sight to the
    symbol. The score is the gap plus the row offset, so with pin rows closer than one text
    height the word level with this terminal wins; ``blocked(k, score)`` tells whether word k is
    already held by a terminal that scores better."""
    far_max, far_near = FAR_LABEL_MAX * S, FAR_LABEL_NEAR * S
    best, bd = None, far_max
    if abs(t.dy) < 0.5:
        if t.dx < 0:  # symbol extends left of the wire -> label further left
            q = (bb[0] - far_max, t.y - 4 * S, bb[0] + 1, t.y + 4 * S)
        else:
            q = (bb[2] - 1, t.y - 4 * S, bb[2] + far_max, t.y + 4 * S)
        for k in wgrid.query(*q):
            w = words[k]
            # level with the pin: within a fixed band, or within its own text height for big text;
            # rotated text stands across the pin's level
            if w.vertical:
                level = w.top <= t.y <= w.bottom
            else:
                level = abs(w.cy - t.y) <= max(2.6 * S, 0.6 * w.text_height)
            if w.role or not level or not _labelish(w.text) or w.text_height > max_h:
                continue
            if PINNUM_RE.match(w.text) and _in_phrase(words, wgrid, w):
                continue  # a two-letter word inside a note (R5 TO GND) is no name
            d = bb[0] - w.x1 if t.dx < 0 else w.x0 - bb[2]
            score = d + (0.0 if w.vertical else abs(w.cy - t.y))
            # a label may run into its flag's graphics by a fraction of its own text height
            if not (-max(S, 0.75 * w.text_height) <= d and score < bd) or (blocked is not None and blocked(k, score)):
                continue
            if d > far_near and clear is not None:
                corridor = (w.x1 + 0.3 * S, t.y - 0.8 * S, bb[0] - 0.3 * S, t.y + 0.8 * S) if t.dx < 0 else (bb[2] + 0.3 * S, t.y - 0.8 * S, w.x0 - 0.3 * S, t.y + 0.8 * S)
                if not clear(*corridor):
                    continue
            best, bd = k, score
    else:
        if t.dy < 0:  # symbol extends upward -> label above
            q = (t.x - 30 * S, bb[1] - 15 * S, t.x + 30 * S, bb[1] + 1)
        else:
            q = (t.x - 30 * S, bb[3] - 1, t.x + 30 * S, bb[3] + 15 * S)
        for k in wgrid.query(*q):
            w = words[k]
            # a rotated label stands on the pin line; a horizontal one is centred on it. Sheet
            # titles are never rotated, so the height cut-off applies to horizontal text only
            if w.role or not (w.x0 - max(2 * S, w.text_height) <= t.x <= w.x1 + max(2 * S, w.text_height)) or not _labelish(w.text) or (not w.vertical and w.text_height > max_h):
                continue
            if PINNUM_RE.match(w.text) and _in_phrase(words, wgrid, w):
                continue  # a two-letter word inside a note (R5 TO GND) is no name
            d = bb[1] - w.bottom if t.dy < 0 else w.top - bb[3]
            # a rotated label may run into the flag by up to its own text height (a trailing "_")
            if not (-(w.text_height if w.vertical else 0.8 * w.text_height) <= d < 12.0 * S):
                continue
            # several words may sit under a ground stem (its name and a neighbour's part value):
            # the one centred on the pin is the label
            score = d + 0.5 * abs(w.cx - t.x)
            if score < bd and not (blocked is not None and blocked(k, score)):
                best, bd = k, score
    return None if best is None else (best, bd)


# --------------------------------------------------------------------------- design
@dataclass
class Design:
    pages: list[PageNetlist]
    net_uf: UnionFind
    # global net id -> data
    net_labels: dict[tuple, set[str]]
    label_nets: dict[str, tuple]
    net_terms: dict[tuple, list[tuple[int, int]]]  # gnet -> [(page_idx, terminal_idx)]
    scale: float = 1.0  # document text height / TEXT_UNIT (document_scale)
    raw_scale: Optional[float] = None  # measured document scale (None: too little text to measure)
    notes: list[str] = field(default_factory=list)  # extraction notes (workers, scale sample, survey)

    def gnet(self, page_idx: int, local_net: int) -> tuple:
        return self.net_uf.find((page_idx, local_net))

    def term(self, ref: tuple[int, int]) -> Terminal:
        return self.pages[ref[0]].terminals[ref[1]]

    def comps(self) -> Iterable[tuple[int, int, Component]]:
        for pi, pn in enumerate(self.pages):
            for ci, c in enumerate(pn.components):
                yield pi, ci, c

    def comp_terms(self, pi: int, ci: int) -> list[tuple[int, int]]:
        return [(pi, ti) for ti in self.pages[pi].components[ci].terminals]


def build_design(pages: list[PageNetlist]) -> Design:
    # a text found on two nets of one page that carry two other, different names -- names that
    # nothing else joins -- is no net name (a flag that marks a net, not one naming it): it must
    # not join them, here or across pages
    on_net: dict[tuple, set[str]] = defaultdict(set)
    for pi, pn in enumerate(pages):
        for text, net, _ in pn.labels:
            on_net[(pi, net)].add(text.upper())
    nodes_of: dict[tuple, list[tuple]] = defaultdict(list)
    for node, texts in on_net.items():
        for t in texts:
            nodes_of[(node[0], t)].append(node)
    suspect: set[str] = set()
    for (_pi, t), nodes in nodes_of.items():
        others = [on_net[nd] - {t} for nd in nodes if len(on_net[nd]) > 1]
        if any(not (a & b) for i, a in enumerate(others) for b in others[i + 1:]):
            suspect.add(t)
    # ... but a text that alone names most of the nets it is on is a net name, even when it also
    # meets other names (aliases of one net drawn on several connectors)
    alone: Counter = Counter()
    uses: Counter = Counter()
    for node, texts in on_net.items():
        for t in texts & suspect:
            uses[t] += 1
            alone[t] += len(texts) == 1
    suspect = {t for t in suspect if 2 * alone[t] < uses[t]}
    bad: set[str] = set()
    if suspect:
        uf0 = UnionFind()
        first0: dict[str, tuple] = {}
        for node, texts in on_net.items():
            for t in texts - suspect:
                uf0.union(first0.setdefault(t, node), node)
        named = defaultdict(set)
        for node, texts in on_net.items():
            named[uf0.find(node)] |= texts - suspect
        by_text: dict[str, list[tuple]] = defaultdict(list)
        for (_pi, tt), nds in nodes_of.items():
            by_text[tt].extend(nds)
        for t in suspect:
            roots = {uf0.find(nd) for nd in by_text[t]}
            if sum(1 for r in roots if named[r]) > 1:
                bad.add(t)
    if bad:
        for pn in pages:
            pn.labels = [lab for lab in pn.labels if lab[0].upper() not in bad]
    uf = UnionFind()
    first_by_label: dict[str, tuple] = {}
    for pi, pn in enumerate(pages):
        for net in set(pn.seg_net):
            uf.find((pi, net))
        for text, net, _ in pn.labels:
            key = text.upper()
            node = (pi, net)
            if key in first_by_label:
                uf.union(first_by_label[key], node)
            else:
                first_by_label[key] = node
    first_by_join: dict[str, tuple] = {}
    for pi, pn in enumerate(pages):
        for key, net in pn.joins:
            if key in first_by_join:
                uf.union(first_by_join[key], (pi, net))
            else:
                first_by_join[key] = (pi, net)
    # unnamed connector flags: a flag drawn exactly like flags that all carry one name is on that
    # net (a ground symbol with its name hidden); identical unnamed flags of one page share a net.
    # Never at the price of joining two differently named nets (a marker such as a power flag
    # sits on many nets)
    root_names: dict[tuple, set[str]] = defaultdict(set)
    for pi, pn in enumerate(pages):
        for text, net, _ in pn.labels:
            root_names[uf.find((pi, net))].add(text.upper())

    def join(a: tuple, b: tuple) -> None:
        ra, rb = uf.find(a), uf.find(b)
        na, nb = root_names.get(ra, set()), root_names.get(rb, set())
        if ra != rb and (not na or not nb or na == nb):
            uf.union(ra, rb)
            root_names[uf.find(ra)] = na | nb

    names_of: dict[tuple, set[str]] = defaultdict(set)
    anon: dict[tuple, list[tuple]] = defaultdict(list)
    for pi, pn in enumerate(pages):
        for t in pn.terminals:
            if t.comp is None and t.mark is not None:
                if not t.label:
                    anon[t.mark].append((pi, t.net))
                elif t.label.upper() not in bad:
                    names_of[t.mark].add(t.label.upper())
    for mark, nodes in anon.items():
        # a flag name that no longer labels a net (dropped as ambiguous by an earlier build of the
        # same pages) names nothing to join
        names = {n for n in names_of.get(mark, set()) if n in first_by_label}
        if len(names) == 1:
            for nd in nodes:
                join(first_by_label[next(iter(names))], nd)
        elif not names:
            by_page: dict[int, list[tuple]] = defaultdict(list)
            for nd in nodes:
                by_page[nd[0]].append(nd)
            for nds in by_page.values():
                for nd in nds[1:]:
                    join(nds[0], nd)
    net_labels: dict[tuple, set[str]] = defaultdict(set)
    for pi, pn in enumerate(pages):
        for text, net, _ in pn.labels:
            net_labels[uf.find((pi, net))].add(text)
    label_nets = {k: uf.find(v) for k, v in first_by_label.items()}
    net_terms: dict[tuple, list[tuple[int, int]]] = defaultdict(list)
    for pi, pn in enumerate(pages):
        for ti, t in enumerate(pn.terminals):
            net_terms[uf.find((pi, t.net))].append((pi, ti))
    return Design(pages, uf, dict(net_labels), label_nets, dict(net_terms))


class ExtractionCancelled(Exception):
    """Raised by extract_design when its cancel_check returns True."""


# --------------------------------------------------------------------------- netlist and links inside the PDF
# Matching a pin the PDF names to a drawn pin end uses the drawing's own tolerances (times the page
# scale): TOL across the pin line, PIN_RUN_MAX (a pin's length) along it.


def _pdfium_dest_point(R, dest, page_height: float) -> Optional[tuple[float, float]]:
    """The x/y a link or bookmark destination points at (pt, top-left origin); None when it names
    only the page."""
    import ctypes

    hx, hy, hz = ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
    x, y, z = ctypes.c_float(), ctypes.c_float(), ctypes.c_float()
    ok = R.FPDFDest_GetLocationInPage(dest, ctypes.byref(hx), ctypes.byref(hy), ctypes.byref(hz),
                                      ctypes.byref(x), ctypes.byref(y), ctypes.byref(z))
    if not ok or not (hx.value and hy.value):
        return None
    return float(x.value), page_height - float(y.value)


@dataclass
class SwitchArray:
    """Switch-shaped symbols wired to one node from one side and drawn as one stack (a column, or a
    row), each going on to its own net (an unused output is a floating pin): a multiplexer. Found from the drawing and the wiring alone; ``confirms``
    lists text that says MUX right next to the column or in the page title (it confirms, it is not
    needed)."""
    page_idx: int
    common: tuple  # global net all the switches share (the mux input)
    switches: list[tuple[int, int]]  # (page_idx, comp_idx), in drawing order (top->bottom)
    outputs: list[list[tuple]]  # per switch: its other global nets (the mux outputs)
    orientation: str = "column"  # or "row"
    confirms: list[str] = field(default_factory=list)
    paired: bool = False  # stacked in pairs (force/sense): small gap inside each pair, larger between

    @property
    def size(self) -> int:
        return len(self.switches)


MUX_TEXT = re.compile(r"MUX", re.I)
MUX_MIN_SWITCHES = 4  # a mux switches one line to 4, 8, 16 ... others; two switches are a force/sense pair
TITLE_TEXT = 1.8  # a word this many times the page's usual text height is a heading / page title


def _page_titles(pn: PageNetlist) -> list[str]:
    hs = sorted(w.text_height for w in pn.words if w.text_height > 0)
    if not hs:
        return []
    usual = hs[len(hs) // 2]
    return [w.text for w in pn.words if w.text_height >= TITLE_TEXT * usual]


def find_switch_arrays(d: Design, skip_nets: frozenset = frozenset()) -> list[SwitchArray]:
    """Every multiplexer-like switch column of the design (see SwitchArray). ``skip_nets``: nets
    never taken as a mux input (power / ground rails)."""
    on_net: dict[tuple, dict[tuple[int, int], list[int]]] = defaultdict(lambda: defaultdict(list))
    for pi, ci, c in d.comps():
        if not c.is_switch:
            continue
        pn = d.pages[pi]
        for ti in c.terminals:
            on_net[d.gnet(pi, pn.terminals[ti].net)][(pi, ci)].append(ti)
    out: list[SwitchArray] = []
    for g, members in on_net.items():
        if g in skip_nets or len(members) < MUX_MIN_SWITCHES:
            continue
        by_page: dict[int, list[tuple[int, int]]] = defaultdict(list)
        for key in members:
            by_page[key[0]].append(key)
        for pi, keys in by_page.items():
            if len(keys) < MUX_MIN_SWITCHES:
                continue
            pn = d.pages[pi]
            outs = []
            for key in keys:
                c = pn.components[key[1]]
                outs.append(sorted({d.gnet(pi, pn.terminals[ti].net) for ti in c.terminals} - {g}))
            if any(not o for o in outs) or len({tuple(o) for o in outs}) < len(keys):
                continue  # a switch with no other net, or two switches in parallel: no mux
            boxes = [pn.components[k[1]].bbox for k in keys]
            # where each switch sits and how long it is, from its pins (a bbox can include strokes of
            # a neighbour drawn tight against it)
            pins = [[pn.terminals[ti] for ti in pn.components[k[1]].terminals] for k in keys]
            cx = [sum(t.x for t in ps) / len(ps) for ps in pins]
            cy = [sum(t.y for t in ps) / len(ps) for ps in pins]
            sizes = [max(max(t.x for t in ps) - min(t.x for t in ps), max(t.y for t in ps) - min(t.y for t in ps))
                     for ps in pins]
            size = max(sizes)
            if size <= 0 or min(sizes) < 0.6 * size:
                continue  # one mux's switches are drawn alike
            # a mux is drawn as a stack of switches: a column (stacked vertically) or a row
            if max(cx) - min(cx) <= 0.6 * size:
                orientation, along = "column", cy
            elif max(cy) - min(cy) <= 0.6 * size:
                orientation, along = "row", cx
            else:
                continue
            order = sorted(range(len(keys)), key=lambda i: along[i])
            gaps = [along[order[i + 1]] - along[order[i]] for i in range(len(order) - 1)]
            # force/sense muxes stack their switches in F/S pairs: a small gap inside each pair, a
            # larger one between the pairs
            within, between = gaps[0::2], gaps[1::2]
            paired = (len(keys) % 2 == 0 and between and max(within) <= 2 * min(within)
                      and min(between) > max(within) and max(between) <= 6 * min(between))
            if min(gaps) <= 0.05 * size or (max(gaps) > 6 * min(gaps) and not paired):
                continue  # drawn on top of each other, or not one stack
            texts: set[str] = set()
            for key in keys:
                c = pn.components[key[1]]
                texts |= set(c.refdes)
                texts |= {pn.terminals[ti].pin_name or "" for ti in c.terminals}
            # text right next to the column (a MUX name above it, beside it), and the page title
            x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
            x1, y1 = max(b[2] for b in boxes), max(b[3] for b in boxes)
            texts |= {w.text for w in pn.words
                      if x0 - size <= w.cx <= x1 + size and y0 - 1.5 * size <= w.cy <= y1 + 0.5 * size}
            texts |= set(_page_titles(pn))
            confirms = sorted(t for t in texts if t and MUX_TEXT.search(t))
            out.append(SwitchArray(pi, g, [keys[i] for i in order], [outs[i] for i in order], orientation, confirms,
                                   bool(paired) and 2 * max(within) < min(between)))
    out.sort(key=lambda a: (d.pages[a.page_idx].page, a.switches))
    return out


def _bookmark_pin(path: list[Optional[str]], lv: int) -> Optional[tuple[str, str, str]]:
    """(net, part, pin) of a bookmark that lists a pin of a net: <...>/Nets/<net>/[Pins/]<part>-<pin>
    (also <part>.<pin>), as CAD tools write the netlist into a PDF's outline."""
    for j in range(lv - 2, -1, -1):
        if (path[j] or "").strip().lower() != "nets":
            continue
        if lv == j + 2 or (lv == j + 3 and (path[j + 2] or "").strip().lower() == "pins"):
            title = (path[lv] or "").strip()
            sep = "-" if "-" in title else "."
            part, _, pin = title.rpartition(sep)
            if part and pin and path[j + 1]:
                return path[j + 1].strip(), part, pin
        return None
    return None


def pdf_cad_pins(pdf_path: str, pages: Optional[Iterable[int]] = None) -> dict[int, list[tuple[str, str, str, tuple]]]:
    """Page -> [(net name, part, pin, pin box)] of every pin the PDF itself lists in a netlist in its
    outline (bookmarks <...>/Nets/<net>/[Pins/]<part>-<pin>). Each pin is placed on its page by an
    invisible text tag naming it (Altium smart PDF: PI<part>0<pin>, every non-alphanumeric written
    as 0) or else by the spot its bookmark points at (a zero-size box). Pins with neither are left
    out. Box in pt, top-left origin. Empty when the PDF carries no such netlist."""
    import ctypes

    import pypdfium2 as pdfium
    import pypdfium2.raw as R

    want = set(pages) if pages else None
    enc = lambda s: re.sub(r"[^A-Za-z0-9]", "0", s)  # noqa: E731
    wanted: dict[int, dict[str, tuple[str, str, str]]] = defaultdict(dict)  # page -> tag -> (net, part, pin)
    points: dict[int, dict[str, tuple]] = defaultdict(dict)  # page -> tag -> point the bookmark shows
    doc = pdfium.PdfDocument(pdf_path)
    try:
        # page height by index without loading the page: a CAD netlist lists thousands of pins, and
        # loading a schematic page once per pin bookmark took minutes on large boards
        heights: dict[int, float] = {}
        path: list[Optional[str]] = [None] * 16
        for b in doc.get_toc(max_depth=15):
            lv = b.level
            if lv >= 16:
                continue
            path[lv] = b.get_title()
            for k in range(lv + 1, 16):
                path[k] = None
            hit = _bookmark_pin(path, lv)
            dest = b.get_dest() if hit else None
            if dest is None:
                continue
            pno = dest.get_index() + 1
            if want is not None and pno not in want:
                continue
            tag = f"PI{enc(hit[1])}0{enc(hit[2])}"
            wanted[pno][tag] = hit
            if pno not in heights:
                heights[pno] = doc.get_page_size(pno - 1)[1]
            pt = _pdfium_dest_point(R, dest.raw, heights[pno])
            if pt is not None:
                points[pno][tag] = pt
        out: dict[int, list[tuple[str, str, str, tuple]]] = {}
        for pno, tags in wanted.items():
            pg = doc[pno - 1]
            tp = pg.get_textpage()
            H = pg.get_height()
            seen: set[str] = set()
            found = []
            for o in pg.get_objects(filter=[R.FPDF_PAGEOBJ_TEXT], max_depth=5):
                if R.FPDFTextObj_GetTextRenderMode(o.raw) != 3:
                    continue
                n = R.FPDFTextObj_GetText(o.raw, tp.raw, None, 0)
                buf = (ctypes.c_ushort * n)()
                R.FPDFTextObj_GetText(o.raw, tp.raw, buf, n)
                s = bytes(buf).decode("utf-16-le", "replace").rstrip("\x00").strip()
                if s in tags and s not in seen:
                    seen.add(s)
                    x0, y0, x1, y1 = o.get_bounds()
                    found.append((*tags[s], (x0, H - y1, x1, H - y0)))
            for tag, (x, y) in points[pno].items():
                if tag not in seen:
                    found.append((*tags[tag], (x, y, x, y)))
            tp.close()
            pg.close()
            if found:
                out[pno] = found
        return out
    finally:
        doc.close()


def pdf_links(pdf_path: str, pages: Optional[Iterable[int]] = None) -> list[tuple[int, tuple, int, Optional[tuple]]]:
    """Every link of the PDF that jumps to a place inside it: (page, link box, target page, target
    point or None). Box/point in pt, top-left origin. Links that run a script or open a web page
    are left out."""
    import ctypes

    import pypdfium2 as pdfium
    import pypdfium2.raw as R

    want = set(pages) if pages else None
    out: list[tuple[int, tuple, int, Optional[tuple]]] = []
    doc = pdfium.PdfDocument(pdf_path)
    try:
        heights = {}
        for i in range(len(doc)):
            pno = i + 1
            if want is not None and pno not in want:
                continue
            pg = doc[i]
            H = pg.get_height()
            pos, link = ctypes.c_int(0), R.FPDF_LINK()
            while R.FPDFLink_Enumerate(pg.raw, ctypes.byref(pos), ctypes.byref(link)):
                dest = R.FPDFLink_GetDest(doc.raw, link)
                if not dest:
                    act = R.FPDFLink_GetAction(link)
                    if not act or R.FPDFAction_GetType(act) != R.PDFACTION_GOTO:
                        continue
                    dest = R.FPDFAction_GetDest(doc.raw, act)
                    if not dest:
                        continue
                di = R.FPDFDest_GetDestPageIndex(doc.raw, dest)
                if di < 0 or (want is not None and di + 1 not in want):
                    continue
                if di not in heights:
                    heights[di] = doc[di].get_height()
                r = R.FS_RECTF()
                if not R.FPDFLink_GetAnnotRect(link, ctypes.byref(r)):
                    continue
                box = (min(r.left, r.right), H - max(r.top, r.bottom), max(r.left, r.right), H - min(r.top, r.bottom))
                out.append((pno, box, di + 1, _pdfium_dest_point(R, dest, heights[di])))
            pg.close()
        return out
    finally:
        doc.close()


def _apply_links(pages: list[PageNetlist], links: list[tuple[int, tuple, int, Optional[tuple]]]) -> dict[str, int]:
    """Join the nets at both ends of every page link. The link's own end is the one net whose label
    lies under the link box; its target is the label of the same text nearest the target point
    text as the link's label -- the nearest label within a connector symbol's span (LOCAL_SPAN); a\n    label of another name only when the point is on it (PIN_GAP).
    Links that point only at a page, or whose ends are on no net, are navigation and only counted."""
    by_page = {pn.page: pn for pn in pages}
    st = Counter()
    for k, (src, box, dst, pt) in enumerate(links):
        a, b = by_page.get(src), by_page.get(dst)
        if a is None or b is None:
            continue
        if pt is None:
            st["page links"] += 1
            continue
        tol_a = TOL * a.scale
        under = {(text, net) for text, net, w in a.labels
                 if w.x0 <= box[2] + tol_a and w.x1 >= box[0] - tol_a and w.top <= box[3] + tol_a and w.bottom >= box[1] - tol_a}
        if len({net for _, net in under}) != 1:
            st["not on a net"] += 1
            continue
        texts = {t.upper() for t, _ in under}
        net_a = next(iter(under))[1]
        x, y = pt
        best = None
        for text, net, w in b.labels:
            d = _pt_bbox_dist(x, y, w.bbox)
            same = text.upper() in texts
            if d <= PIN_GAP * b.scale or (same and d <= LOCAL_SPAN * b.scale):
                cand = (not same, d, net)
                if best is None or cand < best:
                    best = cand
        if best is None:
            st["not on a net"] += 1
            continue
        key = f"link{k}"
        a.joins.append((key, net_a))
        b.joins.append((key, best[2]))
        st["joined, same name" if not best[0] else "joined, different names"] += 1
    return dict(st)


def _apply_cad_pins(pages: list[PageNetlist], cad: dict[int, list[tuple[str, str, str, tuple]]]) -> dict[str, int]:
    """Bring the netlist listed in the PDF into the drawn netlist. Every drawn pin end inside a pin's
    box (+TOL), or with the box back along its own pin line within a pin's length (PIN_RUN_MAX; the
    box covers the pin's outer part or marks its outer end), is that listed pin:
    * its net gets the CAD net name as a label, so equal names join nets across pages (build_design);
      a drawn net holding pins of DIFFERENT CAD nets (a wire read through a junction it does not
      make) is split, each such pin moving to a net of its own CAD name;
    * it takes the CAD pin number when the drawing gave none or another one;
    * its part takes the CAD designator when the drawing gave it none (BOX4.1, R?4.2) or one the
      CAD netlist does not know (a value or part number read as the designator).
    Returns counts for the log."""
    st = Counter()
    for pn in pages:
        boxes = cad.get(pn.page)
        if not boxes:
            continue
        g = Grid(10.0)
        tol = TOL * pn.scale
        for k, (*_x, b) in enumerate(boxes):
            g.add(k, b[0] - tol, b[1] - tol, b[2] + tol, b[3] + tol)
        by_net: dict[int, dict[str, list[Terminal]]] = defaultdict(lambda: defaultdict(list))
        parts_of: dict[int, Counter] = defaultdict(Counter)  # component -> CAD parts of its pins
        reach = PIN_RUN_MAX * pn.scale
        for t in pn.terminals:
            hits = {
                boxes[k][:3] for k in g.query(t.x, t.y, t.x, t.y)
                if boxes[k][3][0] - tol <= t.x <= boxes[k][3][2] + tol and boxes[k][3][1] - tol <= t.y <= boxes[k][3][3] + tol
            }
            if not hits:
                # walk back along the pin line (away from the symbol) to the nearest tag box on it
                ex, ey = t.x - t.dx * reach, t.y - t.dy * reach
                best = None
                for k in g.query(min(t.x, ex), min(t.y, ey), max(t.x, ex), max(t.y, ey)):
                    b = boxes[k][3]
                    if abs(t.dy) < 0.5:
                        if not b[1] - tol <= t.y <= b[3] + tol:
                            continue
                        along = (t.x - b[2]) if t.dx > 0 else (b[0] - t.x)
                    else:
                        if not b[0] - tol <= t.x <= b[2] + tol:
                            continue
                        along = (t.y - b[3]) if t.dy > 0 else (b[1] - t.y)
                    if -tol <= along <= reach and (best is None or along < best[0]):
                        best = (along, boxes[k][:3])
                if best is not None:
                    hits = {best[1]}
            if len(hits) != 1:
                continue
            net, part, pin = hits.pop()
            by_net[t.net][net].append(t)
            st["matched"] += 1
            if t.comp is not None:
                if t.pin != pin:
                    st["pin numbers set" if not t.pin else "pin numbers corrected"] += 1
                    t.pin = pin
                parts_of[t.comp][part] += 1
        for ci, votes in parts_of.items():
            c = pn.components[ci]
            part, n = votes.most_common(1)[0]
            known = {p for p, _ in votes.items()}
            if any(r == part or re.fullmatch(re.escape(part) + r"[A-Z]{1,3}", r) for r in c.refdes):
                continue  # the drawing's designator (or a unit of it: J2_1AS for J2_1) agrees
            if any(r in known for r in c.refdes):
                continue  # several CAD parts drawn as one symbol: keep the drawing's names
            c.refdes = [part]
            st["parts named"] += 1
        next_id = max(list(pn.seg_net) + [t.net for t in pn.terminals] + [0]) + 1
        for net, groups in by_net.items():
            if len(groups) > 1:
                st["nets split"] += 1
                for name, ts in groups.items():
                    for t in ts:
                        t.net = next_id
                    pn.labels.append((name, next_id, Word(name, ts[0].x, ts[0].y, ts[0].x, ts[0].y, role="label")))
                    next_id += 1
            else:
                name, ts = next(iter(groups.items()))
                pn.labels.append((name, net, Word(name, ts[0].x, ts[0].y, ts[0].x, ts[0].y, role="label")))
            st["nets named"] += 1
    return dict(st)

def _extract_pages(
    pdf_path: str, pnos: list[int], hint: tuple, scale: Optional[float], logo_sizes: frozenset = frozenset()
) -> list[tuple[PageNetlist, Optional[bytes]]]:
    """Worker: netlists of some pages of one PDF (each process opens the file itself), each with
    its drawing primitives pickled so the page can be rebuilt with the document's refdes colour
    without parsing (or OCR-ing) it again; None for scanned pages, which are never rebuilt."""
    import pdfplumber

    global _PAGE
    out = []
    with pdfplumber.open(pdf_path) as pdf:
        for pno in pnos:
            _PAGE = pno
            _say("opening the page (parsing its PDF content)")
            page = pdf.pages[pno - 1]
            prims = page_primitives(page, scale, logo_sizes)
            # (build_page changes the primitives it is given: pickle them first)
            blob = None if prims.source == "raster" else pickle.dumps(prims, protocol=pickle.HIGHEST_PROTOCOL)
            _say(f"tracing nets and parts: {_plural(len(prims.orth), 'wire segment')}, {_plural(len(prims.words), 'word')}")
            pn = build_page(prims, pno, float(page.width), float(page.height), hint)
            out.append((pn, blob))
            _say(_page_summary(pn), "done")
            page.flush_cache()
    return out


_KEY_KINDS_SHOWN = 40  # designators listed per kind in a page report line (the live view cuts it to its width)
_UNNAMED_SHOWN = 12  # unrecognised symbols described per page
# kinds whose designators are not listed: sheet blocks / connectors and the like (their names say little)
_UNLISTED_KINDS = {"test point", "fiducial", "mechanical", "unknown", "block", "connector"}


def _listing(head: str, items: list[str]) -> str:
    more = len(items) > _KEY_KINDS_SHOWN
    return f"{head}: " + ", ".join(items[:_KEY_KINDS_SHOWN]) + (", ..." if more else "")


def page_report(pn: PageNetlist, detail: bool = False) -> list[str]:
    """What was understood on one page, one listing per line: how it was read, the parts by kind,
    the designators of the active parts / relays / switches of each kind, the nets and the names
    written on them, and the connector flags that carry nets to other sheets. ``detail``: also
    describe the unrecognised symbols (identical ones counted once) -- for the log file only."""
    how = {"raster": "scanned page, read by OCR", "vector+ocr": "vector drawing, its text read by OCR"}.get(
        pn.source, "vector drawing")
    pics = sum(1 for r in pn.ocr_regions if r[4])
    out = [how + (f", {_plural(pics, 'embedded picture')} read by OCR" if pics else "")]
    kinds: Counter = Counter()
    names: dict[str, list[str]] = defaultdict(list)
    for c in pn.components:
        kind = classify(c)[0]
        kinds[kind] += 1
        if c.refdes and kind not in _UNLISTED_KINDS:
            names[kind].append(c.name)
    if kinds:
        out.append(f"{_plural(sum(kinds.values()), 'part')}: "
                   + ", ".join(_kinds_text(n, k) for k, n in kinds.most_common()))
        for k, _n in kinds.most_common():
            refs = sorted(names.get(k, []), key=lambda r: (refdes_parts(r)[0], refdes_parts(r)[1], r))
            if refs:
                seen = Counter(refs)
                refs = [r if seen[r] == 1 else f"{r} ({seen[r]}x)" for r in dict.fromkeys(refs)]
                out.append(_listing(_KIND_PLURALS.get(k, k + "s") if sum(seen.values()) > 1 else k, refs))
    else:
        out.append("no parts recognised")
    pinned = {t.net for t in pn.terminals if t.comp is not None}
    if pinned:
        sizes = Counter(t.net for t in pn.terminals if t.comp is not None)
        joined = sum(1 for n in pinned if sizes[n] >= 2)
        named = sorted({text for text, net, _w in pn.labels if net in pinned}, key=lambda s: (len(s), s))
        out.append(_listing(f"{_plural(len(pinned), 'net')}: {joined} join two or more pins, {len(named)} named", named)
                   if named else f"{_plural(len(pinned), 'net')}: {joined} join two or more pins, none named")
    flags = sum(1 for t in pn.terminals if t.comp is None and t.mark is not None)
    if pn.unnamed and detail:
        # one line per DIFFERENT description, with how many symbols look like that
        same = Counter((n, k) for n, _b, k in pn.unnamed)
        out.append(f"{_plural(len(pn.unnamed), 'drawn symbol')} with 2+ pins not taken as parts: "
                   + "; ".join(f"{c}x {n} pins: {k}" if c > 1 else f"{n} pins: {k}"
                               for (n, k), c in sorted(same.items(), key=lambda e: (-e[1], -e[0][0]))[:_UNNAMED_SHOWN])
                   + (" ..." if len(same) > _UNNAMED_SHOWN else ""))
    elif pn.unnamed:
        out.append(f"{_plural(len(pn.unnamed), 'unrecognised symbol')} (described in the log file)")
    if flags:
        out.append(f"{_plural(flags, 'connector flag')} "
                   + ("carries its net" if flags == 1 else "carry their nets") + " on to other pages or sheets")
    return out


def _page_summary(pn: PageNetlist) -> str:
    """Live-view text of a finished page: first line on the page's row, the rest under it."""
    return "\n".join(page_report(pn))


def _rebuild_pages(jobs: list[tuple[int, float, float, bytes]], hint: tuple) -> list[PageNetlist]:
    """Worker: rebuild pages from their pickled primitives with another refdes colour hint."""
    global _PAGE
    out = []
    for pno, pw, ph, blob in jobs:
        _PAGE = pno
        _say("reading the designators again in the document's designator colour", page=pno)
        pn = build_page(pickle.loads(blob), pno, pw, ph, hint)
        _say(_page_summary(pn), "done", page=pno)
        out.append(pn)
    return out


def _refdes_color_votes(pages: Iterable[PageNetlist]) -> dict[tuple, int]:
    votes: dict[tuple, int] = defaultdict(int)
    for pn in pages:
        for w in pn.words:
            if w.role == "refdes" and SUFFIXED_REFDES_RE.match(w.text):
                votes[w.color] += 1
    return votes


def _recolour(done: dict[int, PageNetlist]) -> tuple[tuple, list[int]]:
    """The document-wide refdes colour and the pages to read again with it: those without a refdes
    colour of their own and those whose own disagrees (a page where only net names carry suffixed
    numbers such as BUS_3)."""
    votes = _refdes_color_votes(done.values())
    if not votes:
        return (), []
    hint = max(votes.items(), key=lambda kv: kv[1])[0]
    return hint, [p for p, pn in done.items() if pn.source != "raster" and pn.refdes_color != hint]


def _remove_old_cache() -> None:
    """Earlier versions kept every extracted netlist in %LOCALAPPDATA%\\SchematicNetlist\\cache
    (hundreds of MB over time) and unpacked their bundled Tesseract OCR into tesseract-<size>
    folders there. Neither is used any more: delete what they left behind."""
    base = os.environ.get("LOCALAPPDATA")
    if base:
        app = Path(base) / "SchematicNetlist"
        shutil.rmtree(app / "cache", ignore_errors=True)
        for old in app.glob("tesseract-*"):
            shutil.rmtree(old, ignore_errors=True)


def _available_memory_mb() -> Optional[int]:
    if os.name != "nt":
        return None
    import ctypes

    class _MemStatus(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong)] + [
            (n, ctypes.c_ulonglong)
            for n in ("ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile", "ullTotalVirtual", "ullAvailVirtual", "ullAvailExtendedVirtual")
        ]

    st = _MemStatus()
    st.dwLength = ctypes.sizeof(st)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
        return None
    return int(st.ullAvailPhys // (1024 * 1024))


WORKER_MB = 350  # free memory per worker process beyond the first two: workers peak at 180-330 MB on
# heavy vector pages. Measured on a 7.5 GB laptop, 126-page schematic: 1 worker 137-142 s; 2 workers
# 69-99 s even with only 0.5-0.9 GB free; 3 workers at 0.9 GB free 121 s and 4 at 0.7 GB 92 s (paging).


def _physical_cores() -> int:
    return max(1, (os.cpu_count() or 2) // 2)


def default_workers(total_pages: int, pages_per_worker: int = 4) -> int:
    """Physical cores (pdf parsing gains nothing from hyper-threads), at most 8, at least
    `pages_per_worker` pages per worker. Workers beyond two need WORKER_MB of free memory each;
    two are always used when cores and pages allow, since one worker was slower in every
    measurement, even when memory was short."""
    cores = _physical_cores()
    n = max(1, min(cores, 8, total_pages // pages_per_worker))
    free = _available_memory_mb()
    if free is not None:
        n = max(min(n, 2), min(n, free // WORKER_MB))
    return n


def _stop_pool(pool) -> None:
    """Stop a process pool now: a cancelled run must not wait for the pages still being read."""
    kill = getattr(pool, "terminate_workers", None)  # Python 3.14+
    if kill is not None:
        kill()
        return
    procs = list((getattr(pool, "_processes", None) or {}).values())
    pool.shutdown(wait=False, cancel_futures=True)
    for p in procs:
        p.terminate()


def _pdfium_survey(pdf_path: str, idxs: list[int]) -> frozenset:
    """One fast pdfium pass over the document: the pixel sizes of embedded images that repeat across
    pages (logos/stamps, never OCR'd)."""
    import pypdfium2 as pdfium
    import pypdfium2.raw as pdfium_c

    from . import image_extract

    size_pages: dict[tuple[int, int], set[int]] = defaultdict(set)
    doc = pdfium.PdfDocument(pdf_path)
    try:
        for pno in idxs:
            page = doc[pno - 1]
            for obj in page.get_objects(max_depth=4):
                if obj.type == pdfium_c.FPDF_PAGEOBJ_IMAGE:
                    md = pdfium_c.FPDF_IMAGEOBJ_METADATA()
                    if pdfium_c.FPDFImageObj_GetImageMetadata(obj, page, md):
                        size_pages[(md.width, md.height)].add(pno)
    finally:
        doc.close()
    return frozenset(s for s, ps in size_pages.items() if len(ps) >= image_extract.LOGO_MIN_PAGES)


def extract_design(
    pdf_path: str,
    pages: Optional[Iterable[int]] = None,
    progress=None,
    cancel_check=None,
    workers: Optional[int] = None,
    activity=None,
) -> Design:
    """Netlist of a whole PDF, read afresh every time; pages are read in parallel processes.
    ``activity(page, state, text)`` (optional) is told live what is being read and found, page by
    page (page None: document-wide steps); it is called from this thread."""
    global _ACTIVITY
    _ACTIVITY = activity
    try:
        return _extract_design(pdf_path, pages, progress, cancel_check, workers, activity)
    finally:
        _ACTIVITY = None


def _extract_design(pdf_path, pages, progress, cancel_check, workers, activity) -> Design:
    import pdfplumber

    _remove_old_cache()
    pages = list(pages) if pages else None
    _say("opening the schematic PDF", page=None)
    with pdfplumber.open(pdf_path) as pdf:
        idxs = pages or list(range(1, len(pdf.pages) + 1))
    total = len(idxs)
    notes: list[str] = []
    if workers is None:
        workers = default_workers(total)
        free = _available_memory_mb()
        notes.append(
            f"extraction: {workers} parallel page reader(s) for {total} page(s) "
            f"(physical cores {_physical_cores()}, logical processors {os.cpu_count() or 1}"
            + (f", free memory {free} MB at {WORKER_MB} MB per reader beyond two" if free is not None else "")
            + ")"
        )
    else:
        notes.append(f"extraction: {workers} page reader(s) (requested) for {total} page(s)")
    readers = (
        f"{workers} pages at a time ({workers} reader processes on {_physical_cores()} CPU cores)"
        if workers > 1 else f"one page at a time (1 reader process, {_physical_cores()} CPU cores)"
    )
    _say("finding logos repeated across pages (never OCR'd)", page=None)
    order = list(idxs)  # first page to last
    try:
        logos = _pdfium_survey(pdf_path, idxs)
    except Exception as e:  # pdfium missing/failed: screen no logos
        logos = frozenset()
        notes.append(f"pdfium image survey failed ({e}): embedded images not pre-screened for logos")

    def cancelled() -> None:
        if cancel_check is not None and cancel_check():
            raise ExtractionCancelled()

    done: dict[int, PageNetlist] = {}
    blobs: dict[int, bytes] = {}  # page -> pickled primitives, to rebuild it without parsing it again
    if workers <= 1:
        _say("measuring the drawing scale from the text size", page=None)
        scale = document_scale(pdf_path, idxs)
        _say(f"reading schematic pages, {readers}", page=None)
        for n, pno in enumerate(order, start=1):
            cancelled()
            pn, blob = _extract_pages(pdf_path, [pno], (), scale, logos)[0]
            done[pno] = pn
            if blob is not None:
                blobs[pno] = blob
            if progress:
                progress(n, total)
        hint, redo = _recolour(done)
        if redo:
            _say("rechecking designators on schematic pages", page=None)
        for pno in redo:
            cancelled()
            done[pno] = _rebuild_pages([(pno, done[pno].width, done[pno].height, blobs[pno])], hint)[0]
    else:
        from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait

        events = None
        if activity is not None:
            import multiprocessing

            events = multiprocessing.Queue()

        def relay() -> None:
            """Pass the workers' live activity on to the caller (in this thread)."""
            while events is not None:
                try:
                    pg, state, text = events.get_nowait()
                except Exception:
                    return
                try:
                    activity(pg, state, text)
                except Exception:
                    pass

        def results(futs: list):
            """Results as they complete; checks for cancellation ten times a second."""
            pending = set(futs)
            while pending:
                finished, pending = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                relay()
                cancelled()
                for fut in finished:
                    yield fut.result()
            relay()

        pool = (
            ProcessPoolExecutor(max_workers=workers, initializer=_init_worker, initargs=(events,))
            if events is not None
            else ProcessPoolExecutor(max_workers=workers)
        )
        try:
            # one page per task, first page to last (each worker takes the next page when it is free),
            # progress moves page by page and a cancel is seen at once (opening the PDF again per task
            # costs next to nothing)
            _say("measuring the drawing scale from the text size", page=None)
            scale = _scale_of(s for r in results([pool.submit(_page_text_sizes, pdf_path, [p]) for p in _scale_sample(idxs)]) for s in r)
            _say(f"reading schematic pages, {readers}", page=None)
            for res in results([pool.submit(_extract_pages, pdf_path, [p], (), scale, logos) for p in order]):
                for pn, blob in res:
                    done[pn.page] = pn
                    if blob is not None:
                        blobs[pn.page] = blob
                if progress:
                    progress(len(done), total)
            hint, redo = _recolour(done)
            if redo:
                _say("rechecking designators on schematic pages", page=None)
            jobs = [pool.submit(_rebuild_pages, [(p, done[p].width, done[p].height, blobs[p])], hint) for p in redo]
            for res in results(jobs):
                for pn in res:
                    done[pn.page] = pn
        except BaseException:
            _stop_pool(pool)
            raise
        pool.shutdown()

    _say("reading the netlist in the PDF bookmarks", page=None)
    try:
        cad = pdf_cad_pins(pdf_path, idxs)
    except Exception as e:  # a damaged outline must never stop the drawing being read
        cad = {}
        notes.append(f"netlist in the PDF bookmarks could not be read ({e}): nets come from the drawing only")
    if cad:
        n_pins = sum(len(v) for v in cad.values())
        n_nets = len({e[0] for v in cad.values() for e in v})
        st = _apply_cad_pins([done[p] for p in idxs], cad)
        notes.append(
            f"netlist found in the PDF bookmarks: {n_nets} nets, {n_pins} pins placed on their pages; "
            f"{st.get('matched', 0)} drawn pin ends matched to their listed pin, {st.get('nets named', 0)} drawn nets named "
            f"after their listed net, {st.get('pin numbers set', 0)} pin numbers filled in and {st.get('pin numbers corrected', 0)} "
            f"corrected, {st.get('parts named', 0)} parts named after their listed designator"
            + (f", {st['nets split']} drawn net(s) split because they joined different listed nets" if st.get("nets split") else "")
        )
    _say("following the links inside the PDF", page=None)
    try:
        links = pdf_links(pdf_path, idxs)
    except Exception as e:
        links = []
        notes.append(f"links inside the PDF could not be read ({e}): nets come from the drawing only")
    if links:
        st = _apply_links([done[p] for p in idxs], links)
        notes.append(
            f"links inside the PDF: {len(links)}; {st.get('joined, same name', 0)} join nets of the same name, "
            f"{st.get('joined, different names', 0)} join nets of different names, "
            f"{st.get('page links', 0)} only open a page, {st.get('not on a net', 0)} start or end on no net"
        )
    _say("joining nets across pages by name", page=None)
    design = build_design([done[p] for p in idxs])
    n_nets = len({design.gnet(pi, n) for pi, pn in enumerate(design.pages) for n in set(pn.seg_net) | {t.net for t in pn.terminals}})
    _say(f"{_plural(n_nets, 'net')} over {_plural(len(idxs), 'page')}", "done", page=None)
    design.scale = scale or 1.0
    design.raw_scale = scale
    sample = _scale_sample(idxs)
    notes.append(
        f"drawing scale measured on {len(sample)} sample page(s) (document-wide median text height)"
        if scale is not None
        else "drawing scale: the sample pages had too little text to measure"
    )
    notes.extend(f"page {p}: " + "; ".join(page_report(done[p], detail=True)) for p in idxs)
    design.notes = notes
    return design
