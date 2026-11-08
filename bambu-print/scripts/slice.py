#!/home/chihmin/opt/bambu/venv/bin/python
"""Headless slice STL/OBJ/3MF -> Bambu .gcode.3mf with official Bambu Studio CLI + system presets.

Example:
  slice.py model.stl --out /tmp/job --filament "Bambu PLA Basic" --process "0.20mm Standard" \
      --support auto --infill 15 --orient
Prints a JSON summary (output path, time estimate, filament grams, preview png).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from bambu_common import CONFIG_PATH, STUDIO_BIN, flatten, list_presets  # noqa: E402


def _patch_model_id(path: Path, printer: str) -> None:
    """CLI leaves printer_model_id empty; fill it like the GUI does (e.g. N7 for P2S)."""
    from bambu_common import MODEL_CODES
    code = {v: k for k, v in MODEL_CODES.items()}.get(printer)
    if not code:
        return
    tmp = path.with_suffix(".tmp")
    with zipfile.ZipFile(path) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "Metadata/slice_info.config":
                data = data.replace(b'key="printer_model_id" value=""',
                                    f'key="printer_model_id" value="{code}"'.encode())
            zout.writestr(item, data)
    tmp.replace(path)


def main() -> None:
    cfg = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else {}
    ap = argparse.ArgumentParser()
    ap.add_argument("models", nargs="+")
    ap.add_argument("--out", required=True, help="output directory")
    ap.add_argument("--name", help="output base name (default: first model stem)")
    ap.add_argument("--printer", default=cfg.get("model", "P2S"))
    ap.add_argument("--nozzle", default=cfg.get("nozzle", "0.4"))
    ap.add_argument("--process", default="0.20mm Standard", help="process preset prefix, e.g. '0.20mm Standard', '0.16mm High Quality'")
    ap.add_argument("--filament", default="Bambu PLA Basic", help="filament preset prefix")
    ap.add_argument("--support", choices=["off", "auto", "tree", "normal"], default="off")
    ap.add_argument("--infill", type=int, help="sparse infill %%")
    ap.add_argument("--walls", type=int, help="wall loops")
    ap.add_argument("--brim", choices=["auto", "off", "outer"], default=None)
    ap.add_argument("--scale", type=float)
    ap.add_argument("--orient", action="store_true", help="auto-orient")
    ap.add_argument("--no-arrange", action="store_true")
    ap.add_argument("--list", action="store_true", help="list presets for the printer and exit")
    a = ap.parse_args()

    noz_sfx = "" if a.nozzle == "0.4" else f" {a.nozzle} nozzle"
    if a.list:
        for k in ("machine", "process", "filament"):
            print(f"## {k}")
            print("\n".join(list_presets(k, a.printer, a.nozzle)))
        return

    machine_name = f"Bambu Lab {a.printer} {a.nozzle} nozzle"
    process_name = f"{a.process} @BBL {a.printer}{noz_sfx}"
    filament_name = f"{a.filament} @BBL {a.printer}{noz_sfx}"

    machine = flatten("machine", machine_name)
    process = flatten("process", process_name)
    filament = flatten("filament", filament_name)

    if a.support != "off":
        process["enable_support"] = "1"
        process["support_type"] = {"auto": "tree(auto)", "tree": "tree(auto)", "normal": "normal(auto)"}[a.support]
    else:
        process["enable_support"] = "0"
    if a.infill is not None:
        process["sparse_infill_density"] = f"{a.infill}%"
    if a.walls is not None:
        process["wall_loops"] = str(a.walls)
    if a.brim:
        process["brim_type"] = {"auto": "auto_brim", "off": "no_brim", "outer": "outer_only"}[a.brim]

    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    base = a.name or Path(a.models[0]).stem
    dst = out / f"{base}.gcode.3mf"

    work = Path(tempfile.mkdtemp(prefix="bslice-"))
    try:
        for n, d in (("machine", machine), ("process", process), ("filament", filament)):
            (work / f"{n}.json").write_text(json.dumps(d))
        cmd = [str(STUDIO_BIN), "--slice", "0", "--allow-newer-file",
               "--load-settings", f"{work/'machine.json'};{work/'process.json'}",
               "--load-filaments", str(work / "filament.json"),
               "--arrange", "0" if a.no_arrange else "1",
               "--orient", "1" if a.orient else "0",
               "--ensure-on-bed", "--skip-useless-pick",
               "--outputdir", str(work / "o"),
               "--export-3mf", str(dst.name), "--debug", "2"]
        if a.scale:
            cmd += ["--scale", str(a.scale)]
        cmd += [str(Path(m).resolve()) for m in a.models]
        (work / "o").mkdir()
        env = dict(os.environ, APPIMAGE=str(STUDIO_BIN))
        r = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, timeout=1800)
        produced = work / "o" / dst.name
        if r.returncode != 0 or not produced.exists():
            sys.stderr.write(r.stdout[-4000:] + "\n" + r.stderr[-4000:])
            raise SystemExit(f"slice failed (rc={r.returncode})")
        shutil.move(str(produced), dst)
        pngs = sorted((work / "o").glob("*.png"))
        preview = None
        if pngs:
            preview = out / f"{base}.plate.png"
            shutil.move(str(pngs[0]), preview)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    _patch_model_id(dst, a.printer)
    summary = {"gcode_3mf": str(dst), "preview_png": str(preview) if preview else None,
               "machine": machine_name, "process": process_name, "filament": filament_name,
               "support": a.support}
    with zipfile.ZipFile(dst) as z:
        names = z.namelist()
        if "Metadata/slice_info.config" in names:
            info = z.read("Metadata/slice_info.config").decode()
            for key in ("prediction", "weight"):
                m = re.search(rf'key="{key}" value="([^"]+)"', info)
                if m:
                    summary[key] = m.group(1)
            if "prediction" in summary:
                s = int(float(summary["prediction"]))
                summary["time_hms"] = f"{s//3600}h{s%3600//60:02d}m"
        if not preview:
            for n in names:
                if re.match(r"Metadata/plate_1\.png", n):
                    preview = out / f"{base}.plate.png"
                    preview.write_bytes(z.read(n))
                    summary["preview_png"] = str(preview)
        summary["plates"] = sorted(n for n in names if re.match(r"Metadata/plate_\d+\.gcode$", n))
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
