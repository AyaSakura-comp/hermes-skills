#!/home/chihmin/opt/bambu/venv/bin/python
"""Inspect / repair / scale a mesh before slicing.

  mesh_check.py model.stl                       # report only
  mesh_check.py model.glb --repair --size-mm 80 --out fixed.stl
Reports watertightness, bbox (mm), volume, est. PLA grams, bed fit.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import trimesh

sys.path.insert(0, str(Path(__file__).parent))
from bambu_common import BED, CONFIG_PATH  # noqa: E402


def load(path: str) -> trimesh.Trimesh:
    m = trimesh.load(path, force="mesh")
    if not isinstance(m, trimesh.Trimesh) or m.is_empty:
        raise SystemExit(f"cannot load mesh: {path}")
    return m


def voxel_remesh(m: trimesh.Trimesh, pitch: float) -> trimesh.Trimesh:
    """Robust watertight rebuild: surface voxels -> close gaps -> fill interior -> marching cubes."""
    from scipy import ndimage
    from skimage import measure
    vg = m.voxelized(pitch)
    mat = np.pad(vg.matrix, 3)
    mat = ndimage.binary_closing(mat, iterations=2)
    mat = ndimage.binary_fill_holes(mat)
    # orthographic fill: voxel is inside if surface exists on both sides along all 3 axes
    inside = np.ones_like(mat)
    for ax in range(3):
        fwd = np.maximum.accumulate(mat, axis=ax)
        bwd = np.flip(np.maximum.accumulate(np.flip(mat, ax), axis=ax), ax)
        inside &= fwd & bwd
    mat = mat | inside
    lab, n = ndimage.label(mat)
    if n > 1:
        sizes = ndimage.sum(mat, lab, range(1, n + 1))
        mat = np.isin(lab, 1 + np.flatnonzero(sizes >= 0.01 * sizes.max()))
    verts, faces, _, _ = measure.marching_cubes(mat.astype(np.float32), 0.5)
    verts = (verts - 3) * pitch + vg.translation
    out = trimesh.Trimesh(verts, faces[:, ::-1])
    trimesh.repair.fix_normals(out)
    if out.volume < 0:
        out.invert()
    return out


def report(m: trimesh.Trimesh, bed) -> dict:
    ext = m.extents.tolist()
    vol = float(m.volume) / 1000 if m.is_watertight else None
    return {
        "triangles": int(len(m.faces)),
        "bbox_mm": [round(x, 2) for x in ext],
        "watertight": bool(m.is_watertight),
        "winding_consistent": bool(m.is_winding_consistent),
        "bodies": int(len(m.split(only_watertight=False))) if len(m.faces) < 2_000_000 else None,
        "volume_cm3": round(vol, 2) if vol else None,
        "solid_pla_g_upper_bound": round(vol * 1.24, 1) if vol else None,
        "fits_bed": bool(all(e <= b for e, b in zip(sorted(ext), sorted(bed)))),
        "bed_mm": list(bed),
    }


def main() -> None:
    cfg = {}
    if CONFIG_PATH.exists():
        import json as _j
        cfg = _j.loads(CONFIG_PATH.read_text())
    ap = argparse.ArgumentParser()
    ap.add_argument("mesh")
    ap.add_argument("--repair", action="store_true")
    ap.add_argument("--size-mm", type=float, help="scale so longest side = N mm")
    ap.add_argument("--max-faces", type=int, default=400000, help="decimate above this face count (0=never)")
    ap.add_argument("--min-part", type=float, default=0.01, help="drop loose parts smaller than this fraction of faces")
    ap.add_argument("--voxel-mm", type=float, default=0.25, help="voxel remesh pitch when still not watertight (0=off)")
    ap.add_argument("--out")
    a = ap.parse_args()
    bed = BED.get(cfg.get("model", "P2S"), (256, 256, 256))
    m = load(a.mesh)
    res = {"input": a.mesh, "before": report(m, bed)}
    if a.max_faces and len(m.faces) > a.max_faces and (a.repair or a.out):
        m.merge_vertices()
        m = m.simplify_quadric_decimation(face_count=a.max_faces)
        res["decimated_to"] = int(len(m.faces))
    if a.size_mm:
        m.apply_scale(a.size_mm / max(m.extents))
    if a.repair:
        m.merge_vertices()
        parts = m.split(only_watertight=False)
        if len(parts) > 1:
            big = max(len(p.faces) for p in parts)
            keep = [p for p in parts if len(p.faces) >= a.min_part * big]
            res["dropped_fragments"] = len(parts) - len(keep)
            m = trimesh.util.concatenate(keep)
            m.merge_vertices()
        m.update_faces(m.nondegenerate_faces())
        m.update_faces(m.unique_faces())
        m.remove_unreferenced_vertices()
        trimesh.repair.fix_normals(m)
        trimesh.repair.fill_holes(m)
        if not m.is_watertight:
            try:  # manifold3d gives a clean solid when holes are small
                import manifold3d as mf
                man = mf.Manifold(mf.Mesh(vert_properties=np.asarray(m.vertices, np.float32),
                                          tri_verts=np.asarray(m.faces, np.uint32)))
                if man.status() == mf.Error.NoError and man.num_tri() > 0:
                    mm = man.to_mesh()
                    m = trimesh.Trimesh(mm.vert_properties[:, :3], mm.tri_verts)
            except Exception as e:  # noqa: BLE001
                res["manifold_error"] = str(e)
        if not m.is_watertight and a.voxel_mm > 0:
            m = voxel_remesh(m, a.voxel_mm)
            res["voxel_remeshed_mm"] = a.voxel_mm
    if a.out:
        m.apply_translation(-np.array([m.bounds[:, 0].mean(), m.bounds[:, 1].mean(), m.bounds[0, 2]]))
        m.export(a.out)
        res["output"] = str(Path(a.out).resolve())
        res["after"] = report(m, bed)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
