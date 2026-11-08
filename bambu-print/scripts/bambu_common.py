"""Shared helpers for the bambu-print skill (config, preset flattening)."""
from __future__ import annotations

import json
import os
from pathlib import Path

BAMBU_ROOT = Path(os.environ.get("BAMBU_ROOT", Path.home() / "opt/bambu"))
STUDIO_BIN = BAMBU_ROOT / "squashfs-root/AppRun"
PROFILE_DIR = BAMBU_ROOT / "squashfs-root/resources/profiles/BBL"
CONFIG_PATH = Path(os.environ.get("BAMBU_CONFIG", Path.home() / ".config/bambu-print/printer.json"))

# Bambu SSDP model codes -> printer model name used in profiles
MODEL_CODES = {
    "N7": "P2S", "C11": "P1P", "C12": "P1S", "BL-P001": "X1C", "BL-P002": "X1",
    "C13": "X1E", "N1": "A1M", "N2S": "A1", "O1D": "H2D", "O1S": "H2S",
}
# Build volume (mm) – used for fit checks
BED = {"P2S": (256, 256, 256), "P1S": (256, 256, 256), "P1P": (256, 256, 256),
       "X1C": (256, 256, 256), "A1": (256, 256, 256), "A1M": (180, 180, 180),
       "H2D": (325, 320, 325), "H2S": (340, 320, 340)}


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        raise SystemExit(f"Missing printer config {CONFIG_PATH}; run printer.py setup first")
    return json.loads(CONFIG_PATH.read_text())


def _index(kind: str) -> dict[str, Path]:
    idx = {}
    for p in (PROFILE_DIR / kind).glob("*.json"):
        try:
            name = json.loads(p.read_text()).get("name")
        except Exception:
            continue
        if name:
            idx[name] = p
    return idx


def flatten(kind: str, name: str) -> dict:
    """Resolve a system preset's `inherits` chain into one full JSON dict."""
    idx = _index(kind)
    if name not in idx:
        close = [n for n in idx if name.lower() in n.lower()][:15]
        raise SystemExit(f"{kind} preset not found: {name!r}. Close matches: {close}")
    chain = []
    cur = name
    while cur:
        d = json.loads(idx[cur].read_text())
        chain.append(d)
        cur = d.get("inherits")
        if cur and cur not in idx:
            raise SystemExit(f"broken inherits {cur!r} in {kind}")
    merged: dict = {}
    for d in reversed(chain):
        merged.update(d)
    merged.pop("inherits", None)
    merged["name"] = name
    merged["from"] = "system"
    return merged


def list_presets(kind: str, printer: str, nozzle: str = "0.4") -> list[str]:
    out = []
    for n in _index(kind):
        if f"@BBL {printer}" not in n and not (kind == "machine" and printer in n):
            continue
        if nozzle == "0.4":
            if "nozzle" in n and "0.4 nozzle" not in n:
                continue
        elif f"{nozzle} nozzle" not in n:
            continue
        out.append(n)
    return sorted(out)
