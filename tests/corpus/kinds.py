"""Part-kind accuracy against the KiCad ground truth (library part / description of each refdes).

    python kinds.py [--engine=path\\to\\src] [-v]

Two scores per kind: "named" = netlist.classify as the engine runs it; "blind" = classify with the
designator hidden, i.e. from the drawn shape alone. Blind shows how well the engine SEES symbols.
"""
from __future__ import annotations

import dataclasses
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
ENG = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--engine=")), str(HERE.parents[1] / "src"))
SHAPED = ("resistor", "capacitor", "inductor", "diode", "switch")


def gt_kind(part: str, desc: str) -> str:
    p, d = part.upper(), desc.lower()
    if "capacitor" in d or re.match(r"^C(P|_|$)", p):
        return "capacitor"
    if "resistor" in d and "network" not in d or re.match(r"^R(_|$)", p):
        return "resistor"
    if "inductor" in d or re.match(r"^L(_|$)", p):
        return "inductor"
    if "diode" in d or re.match(r"^(D|LED)(_|$)", p):
        return "diode"
    if "switch" in d or "button" in d or p.startswith("SW"):
        return "switch"
    return "other"


def gt_kinds(xml: Path) -> dict[str, str]:
    out = {}
    for c in ET.parse(xml).getroot().iter("comp"):
        ls = c.find("libsource")
        out[c.get("ref")] = gt_kind(ls.get("part", "") if ls is not None else "", ls.get("description", "") if ls is not None else "")
    return out


def run(name: str) -> dict:
    sys.path.insert(0, ENG)
    from schematic_netlist.netlist import classify, extract_design

    case = HERE / "cases" / name
    gt = gt_kinds(next(case.glob("*.xml")))
    d = extract_design(str(next(case.glob("*.pdf"))), workers=1)
    out = {"named": Counter(), "blind": Counter(), "n": Counter(), "wrong": []}
    seen: set[str] = set()
    for _pi, _ci, c in d.comps():
        if not c.refdes:
            continue
        ref = re.sub(r"(\d)[A-Z]$", r"\1", c.refdes[0])
        want = gt.get(ref)
        if want not in SHAPED or ref in seen:
            continue
        seen.add(ref)
        named = classify(c)[0]
        blind = classify(dataclasses.replace(c, refdes=[]))[0]
        norm = {"relay contact": "switch"}
        out["n"][want] += 1
        out["named"][want] += norm.get(named, named) == want
        out["blind"][want] += norm.get(blind, blind) == want
        if norm.get(named, named) != want:
            out["wrong"].append(f"{name} {c.name}: {named} (GT {want}, shape {dict(c.shape)})")
    return out


def main() -> None:
    import par

    names = par.DEV + par.HOLD
    tot = {"named": Counter(), "blind": Counter(), "n": Counter()}
    wrong = []
    with ProcessPoolExecutor() as pool:
        for res in pool.map(run, names):
            for k in tot:
                tot[k].update(res[k])
            wrong += res["wrong"]
    for k in SHAPED:
        n = tot["n"][k]
        print(f"{k:10} n={n:4}  named {100 * tot['named'][k] / max(1, n):5.1f}%  blind {100 * tot['blind'][k] / max(1, n):5.1f}%")
    n = sum(tot["n"].values())
    print(f"{'all':10} n={n:4}  named {100 * sum(tot['named'].values()) / max(1, n):5.1f}%  "
          f"blind {100 * sum(tot['blind'].values()) / max(1, n):5.1f}%")
    if "-v" in sys.argv:
        print("\n".join(wrong[:60]))


if __name__ == "__main__":
    main()
