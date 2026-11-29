#!/usr/bin/env python3
"""Farlands / LODs directement depuis les donnees Morrowind : Python pur, sans Blender.

Pour chaque chunk de N x N cells exterieures, ecrit export_lod/lod_<cx>_<cy>.gltf :
  - le terrain (un mesh, sommets echantillonnes tous les --terrain-step, une texture atlas) ;
  - les gros assets (Static/Activator dont la plus grande dimension x scale >= --min-size), a leur
    resolution d'origine : les modeles de Morrowind sont deja low-poly, et Godot genere ses propres
    niveaux de detail a l'import (pas de decimation ici, donc pas de modeles casses).
Pas d'eau. Tous les chunks partagent l'origine Morrowind (0,0). Les chunks sont calcules en parallele.

  --json output.json --meshes DIRS --textures DIRS      (DIRS separes par ':' comme openmw_cfg.py)
  --outdir export_lod  --grid x1,y1:x2,y2  --exclude-grid x1,y1:x2,y2
  --chunk 8  --terrain-step 4  --tex-px 128  --min-size 400  --tex-max-side 256  --workers N
"""
import argparse
import json
import math
import multiprocessing
import os
import re
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mwassets
import mwgltf
import mwnif
import mwterrain
from mwlog import Progress, eprint, vprint

LOD_TYPES = {"Static", "Activator"}
MESH_SKIP = re.compile(r"marker|editor", re.I)
# Marqueurs du jeu enregistres comme Door (PrisonMarker -> Marker_Prison.nif) : leur destination est la ou le jeu
# envoie un joueur arrete, ce n'est pas une porte. Les portes invisibles (editormarker.nif : echelles...) restent.
GAME_MARKER_MESH = re.compile(r"(^|[\\/])marker_[^\\/]*$", re.I)


def is_game_marker(mesh):
    return bool(GAME_MARKER_MESH.search(mesh or ""))

# ---- etat partage avec les workers (fork : copie sans serialisation) ----
G = {}


def parse_grid(value):
    if not value:
        return None
    n = [int(v) for v in re.findall(r"-?\d+", value)]
    if len(n) == 2:
        n *= 2
    if len(n) != 4:
        eprint(f"[ERROR] invalid grid '{value}' (expected 'x,y' or 'x1,y1:x2,y2')")
        sys.exit(1)
    return (min(n[0], n[2]), min(n[1], n[3]), max(n[0], n[2]), max(n[1], n[3]))


def inside(grid, gx, gy):
    return grid is None or (grid[0] <= gx <= grid[2] and grid[1] <= gy <= grid[3])


def cell_is_interior(cell):
    flags = (cell.get("data") or {}).get("flags")
    if isinstance(flags, int):
        return bool(flags & 1)
    return "INTERIOR" in str(flags).upper()


def cell_has_water(cell):
    """Cell exterieure sans record (terrain seul) : eau par defaut, comme dans le jeu."""
    if cell is None:
        return True
    return "HAS_WATER" in str((cell.get("data") or {}).get("flags")).upper()


def cell_water_level(cell, meters=True):
    wh = (cell or {}).get("water_height")
    wh = float(wh) if wh is not None else 0.0
    return round(wh * 0.01, 4) if meters else wh


def script_disabled_ids(data):
    pat = re.compile(r'(?:"([^"]+)"|([\w]+))\s*->\s*(?:Disable|SetDelete)\b', re.I)
    out = set()
    for r in data:
        if r.get("type") == "Script":
            for q, b in pat.findall(r.get("text", "")):
                out.add((q or b).strip().lower())
    return out


# ==========================================
# Un chunk (execute dans un worker)
# ==========================================

def get_model(mesh_rel):
    cache = G["models"]
    key = mesh_rel.replace("\\", "/").lower()
    if key not in cache:
        path = G["mesh_index"].find("meshes/" + key) or G["mesh_index"].find(key)
        cache[key] = mwnif.load_model(path, G.get("collision", False)) if path else None
    return cache[key]


def texture_uri(builder, nif_name, needed):
    """URI relative du PNG d'une texture NIF (et enregistrement de la conversion a faire)."""
    if not nif_name:
        return None
    src = G["tex_index"].find_texture(nif_name)
    if not src:
        G.setdefault("missing", set()).add(nif_name)
        return None
    out = mwassets.texture_out_name(src, G["tex_side"])
    needed[out] = src
    return G.get("tex_prefix", "textures/") + out


def add_model_mesh(builder, key, model, needed):
    prims = []
    for p in model.prims:
        m = p.material
        uri = texture_uri(builder, m.texture, needed)
        mat_id = builder.material(m.key(), os.path.splitext(os.path.basename(m.texture))[0] or "mat",
                                  uri, m.alpha, m.cutoff, m.double_sided, m.color)
        prims.append(builder.primitive(p.pos, p.nrm, p.uv if uri else None, p.col, p.idx, mat_id))
    return builder.add_mesh(key, prims)


def min_size_at(gx, gy):
    """Taille mini d'un asset a cette cell : croit avec la distance a la zone detaillee (le loin, sous la brume,
    n'a pas besoin des petits objets : bien moins de draw calls)."""
    ex = G.get("excluded")
    if not ex or not G.get("size_growth"):
        return G["min_size"]
    dx = max(ex[0] - gx, 0, gx - ex[2])
    dy = max(ex[1] - gy, 0, gy - ex[3])
    return G["min_size"] * (1.0 + G["size_growth"] * max(dx, dy))


# Supports : une piece haute conservee (Ebon Tower d'Old Ebonheart, sommet de tour, toit...) repose souvent sur un
# empilement de pieces plus petites que la taille mini. Sans elles, elle flotte dans le ciel. Pour chaque objet
# conserve dont la base est nettement au-dessus du terrain, on garde les objets filtres dont le centre est sous son
# emprise et qui, soit le portent (sommet a sa base), soit l'habillent (meme axe, moitie basse), en descendant la
# pile (un support garde qui flotte encore devient a son tour un objet a soutenir).
FLOAT_GAP = 256.0             # unites MW : base au-dessus du terrain de plus que ca = l'objet flotte
SUPPORT_MIN_SIZE = 128.0      # unites MW : pas les babioles
SUPPORT_REACH = 64.0          # le sommet du support arrive a moins de ca sous la base (ou la depasse)
SUPPORT_BELOW = 32.0          # la base du support est sous celle de l'objet soutenu (pas un objet pose a cote)
SUPPORT_PASSES = 32


def _world_aabb(model, tr, rot, scale):
    lo, hi = model.lo, model.hi
    corners = np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])],
                       dtype=np.float64)
    w = corners @ (mwgltf.euler_to_matrix(*rot) * scale).T + np.asarray(tr, dtype=np.float64)
    return w.min(axis=0), w.max(axis=0)


def ground_height(x, y):
    """Hauteur du terrain (unites MW) au sommet de grille le plus proche ; None sans terrain."""
    cs = mwterrain.CELL_SIZE
    gx, gy = int(math.floor(x / cs)), int(math.floor(y / cs))
    cache = G.setdefault("heights", {})
    if (gx, gy) not in cache:
        land = G["landscape"].get((gx, gy))
        cache[(gx, gy)] = mwterrain.decode_heights(land) if land is not None else None
    h = cache[(gx, gy)]
    if h is None:
        return None
    i = min(max(int(round((x - gx * cs) / cs * 64)), 0), 64)
    j = min(max(int(round((y - gy * cs) / cs * 64)), 0), 64)
    return float(h[j, i])


def select_assets(cells):
    """[(mesh, model, translation, rotation, scale)] des references d'un chunk gardees au loin : taille mini
    selon la distance, plus les supports des objets gardes."""
    items, keep = [], []
    for gx, gy, refs in cells:
        min_size = min_size_at(gx, gy)
        for rid, tr, rot, scale in refs:
            rec = G["records"].get(rid)
            if rec is None:
                continue
            model = get_model(rec)
            if model is None or not model.prims:
                continue
            items.append((rec, model, tr, rot, scale))
            keep.append(model.size * scale >= min_size)
    if not items:
        return []
    keep = np.array(keep, dtype=bool)
    sizes = np.array([m.size * s for _, m, _, _, s in items])
    cand = ~keep & (sizes >= SUPPORT_MIN_SIZE)
    if cand.any():
        box = np.array([np.concatenate(_world_aabb(m, t, r, s)) for _, m, t, r, s in items])   # (n, 6)
        ctr = (box[:, :2] + box[:, 3:5]) * 0.5

        def floating(idx):
            out = []
            for k in idx:
                g = ground_height(ctr[k, 0], ctr[k, 1])
                if g is not None and box[k, 2] > g + FLOAT_GAP:
                    out.append(k)
            return np.array(out, dtype=np.int64)

        todo = floating(np.flatnonzero(keep))
        for _ in range(SUPPORT_PASSES):
            if not len(todo) or not cand.any():
                break
            ci = np.flatnonzero(cand)
            found = np.zeros(len(ci), dtype=bool)
            for k in todo:
                b = box[k]
                inside = (ctr[ci, 0] >= b[0]) & (ctr[ci, 0] <= b[3]) & (ctr[ci, 1] >= b[1]) & (ctr[ci, 1] <= b[4])
                # dessous : le sommet atteint la base de l'objet
                below = (box[ci, 5] >= b[2] - SUPPORT_REACH) & (box[ci, 2] < b[2] - SUPPORT_BELOW)
                # autour : piece du meme axe (chaque centre dans l'emprise de l'autre) qui habille la moitie basse de
                # l'objet. Le pilier long de « Distant Ebon Tower » n'est en bas qu'une boite violette (vfx_purple),
                # cachee en jeu par les etages de tour en pierre (5 m, filtres) qui l'entourent.
                cx, cy = ctr[k]
                around = ((cx >= box[ci, 0]) & (cx <= box[ci, 3]) & (cy >= box[ci, 1]) & (cy <= box[ci, 4])
                          & (box[ci, 5] >= b[2] - SUPPORT_REACH) & (box[ci, 2] < (b[2] + b[5]) * 0.5))
                found |= inside & (below | around)
            new = ci[found]
            keep[new] = True
            cand[new] = False
            todo = floating(new)
    return [it for it, k in zip(items, keep) if k]


def build_chunk(task):
    cx, cy = task
    t0 = time.time()
    G["missing"] = set()
    chunk = G["chunk"]
    step, T = G["terrain_step"], G["tile_px"]
    cell_px = T * 16
    needed = {}
    builder = mwgltf.GltfBuilder()
    cells = G["chunks"][(cx, cy)]

    # ---- terrain : un seul mesh + un atlas ----
    land_cells = [(gx, gy, G["landscape"][(gx, gy)]) for gx, gy, _ in cells if (gx, gy) in G["landscape"]]
    if land_cells:
        atlas = np.empty((chunk * cell_px, chunk * cell_px, 4), dtype=np.float32)
        atlas[:] = (0.1, 0.12, 0.08, 1.0)
        pos_l, nrm_l, col_l, uv_l, idx_l = [], [], [], [], []
        base = 0
        for gx, gy, land in land_cells:
            lx, ly = gx - cx * chunk, gy - cy * chunk
            ti = mwterrain.decode_texture_grid(land)
            px = G["land_tex"].bake(ti, land.get("_plugin")) if ti is not None else None
            if px is None:
                px = np.empty((cell_px, cell_px, 4), dtype=np.float32)
                px[:] = mwterrain.DEFAULT_COLOR
            atlas[ly * cell_px:(ly + 1) * cell_px, lx * cell_px:(lx + 1) * cell_px] = px

            pos, nrm, col, uv, tris, M = mwterrain.cell_geometry(land, step)
            pos_l.append(pos)
            nrm_l.append(nrm)
            col_l.append(col if col is not None else np.ones((len(pos), 4), np.float32))
            # uv de la cell -> uv de l'atlas (centres de pixels : pas de saignement entre cells)
            u = (lx * cell_px + 0.5 + uv[:, 0] * (cell_px - 1)) / (chunk * cell_px)
            v = (ly * cell_px + 0.5 + uv[:, 1] * (cell_px - 1)) / (chunk * cell_px)
            uv_l.append(np.stack([u, 1.0 - v], axis=-1))     # glTF : v vers le bas
            idx_l.append(tris + base)
            base += len(pos)

        from PIL import Image
        atlas_name = f"landatlas_{cx}_{cy}.png"
        os.makedirs(os.path.join(G["outdir"], "textures"), exist_ok=True)
        img = (np.clip(np.flipud(atlas[..., :3]), 0, 1) * 255 + 0.5).astype(np.uint8)
        Image.fromarray(img, "RGB").save(os.path.join(G["outdir"], "textures", atlas_name))
        mat = builder.material(("terrain", cx, cy), f"Terrain_{cx}_{cy}", "textures/" + atlas_name,
                               "OPAQUE", 0.5, False, (1, 1, 1, 1))
        prim = builder.primitive(np.concatenate(pos_l), np.concatenate(nrm_l), np.concatenate(uv_l),
                                 np.concatenate(col_l), np.concatenate(idx_l), mat)
        builder.add_node(builder.add_mesh(f"Terrain_{cx}_{cy}", [prim]), f"Terrain_{cx}_{cy}")

    # ---- assets ----
    mesh_ids = {}
    inst = {}                 # cle de maillage -> [(t, q, s)] : instancies en un seul noeud (1 draw call / materiau)
    placed = 0
    for rec, model, tr, rot, scale in select_assets(cells):
        key = rec.replace("\\", "/").lower()
        if key not in mesh_ids:
            mesh_ids[key] = add_model_mesh(builder, key, model, needed)
        inst.setdefault(key, []).append(mwgltf.ref_node(tr, rot, scale))
        placed += 1
    # Un noeud "Inst_<n>" par modele. Instance unique : placee dans le glTF. Plusieurs instances : leurs
    # transformations vont dans lod_<cx>_<cy>.inst.json et farlands.gd en fait un MultiMesh (1 draw call
    # par materiau, quel que soit le nombre de copies) : Godot 4.7 n'importe pas EXT_mesh_gpu_instancing.
    multi = {}
    for key, lst in inst.items():
        if len(lst) == 1:
            builder.add_node(mesh_ids[key], None, *lst[0])
        else:
            nm = f"Inst_{len(multi)}"
            builder.add_node(mesh_ids[key], nm)
            multi[nm] = [round(float(v), 5) for t, q, sc in lst for v in (*t, *q, sc)]

    stem = f"lod_{cx}_{cy}"
    builder.write(os.path.join(G["outdir"], stem))
    inst_path = os.path.join(G["outdir"], stem + ".inst.json")
    if multi:
        with open(inst_path, "w", encoding="utf-8") as f:
            json.dump(multi, f, separators=(",", ":"))
    elif os.path.exists(inst_path):
        os.remove(inst_path)
    gxs = [gx for gx, _, _ in cells]
    gys = [gy for _, gy, _ in cells]
    return {"name": stem, "file": stem + ".gltf", "chunk": [cx, cy],
            "cells": [min(gxs), min(gys), max(gxs), max(gys)], "assets": placed,
            "water": [[gx, gy, cell_water_level(G["cells"].get((gx, gy)))] for gx, gy, _ in cells
                      if cell_has_water(G["cells"].get((gx, gy)))],
            "terrain_cells": len(land_cells), "seconds": round(time.time() - t0, 1),
            "missing_textures": sorted(G["missing"])}, needed


# ==========================================
# Pipeline
# ==========================================

def report_textures(results, errors, outdir):
    """Textures introuvables / non convertibles : resume + liste dans <outdir>/missing_textures.txt."""
    missing = sorted({m for r in results for m in r.get("missing_textures", [])}, key=str.lower)
    lines = [f"not found: {m}" for m in missing] + [f"not converted: {e}" for e in errors]
    path = os.path.join(outdir, "missing_textures.txt")
    if lines:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        eprint(f"[!] {len(missing)} texture(s) not found, {len(errors)} not converted "
               f"(meshes kept untextured): see {path}")
    elif os.path.exists(path):
        os.remove(path)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", required=True)
    ap.add_argument("--meshes", required=True)
    ap.add_argument("--textures", required=True)
    ap.add_argument("--outdir", default="export_lod")
    ap.add_argument("--grid")
    ap.add_argument("--exclude-grid")
    ap.add_argument("--chunk", type=int, default=8)
    ap.add_argument("--terrain-step", type=int, default=4)
    ap.add_argument("--tex-px", type=int, default=128)
    ap.add_argument("--min-size", type=float, default=400.0)
    ap.add_argument("--size-growth", type=float, default=0.35,
                    help="la taille mini augmente de min-size*N par cell de distance a la zone detaillee (0 = constante)")
    ap.add_argument("--tex-max-side", type=int, default=256)
    ap.add_argument("--workers", type=int, default=os.cpu_count() or 1)
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    if 64 % a.terrain_step:
        eprint(f"[ERROR] --terrain-step must divide 64 (got {a.terrain_step})")
        return 1
    target, excluded = parse_grid(a.grid), parse_grid(a.exclude_grid)
    outdir = os.path.abspath(a.outdir)
    os.makedirs(outdir, exist_ok=True)
    for old in os.listdir(outdir):                       # sorties precedentes de ce dossier
        if re.fullmatch(r"lod_-?\d+_-?\d+\.(gltf|bin|inst\.json)", old):
            os.remove(os.path.join(outdir, old))

    t0 = time.time()
    print("[..] Reading plugin data...", file=sys.stderr, flush=True)
    with open(a.json, "r", encoding="utf-8") as f:
        data = json.load(f)
    disabled = script_disabled_ids(data)

    records, ltex, landscape, cells = {}, {}, {}, {}
    for r in data:
        t = r.get("type")
        if t in LOD_TYPES and r.get("id") and r.get("mesh") and not MESH_SKIP.search(r["mesh"]):
            records[r["id"].lower()] = r["mesh"]
        elif t == "Landscape" and r.get("grid"):
            landscape[(int(r["grid"][0]), int(r["grid"][1]))] = r
        elif t == "LandscapeTexture":
            mwterrain.register_ltex(ltex, r)
        elif t == "Cell" and not cell_is_interior(r):
            g = (r.get("data") or {}).get("grid") or [0, 0]
            cells[(int(g[0]), int(g[1]))] = r             # le dernier plugin gagne
    del data
    cells_by_grid = cells

    chunks = {}
    keys = set(cells) | set(landscape)
    for (gx, gy) in sorted(keys):
        if not (inside(target, gx, gy) and not (excluded and inside(excluded, gx, gy))):
            continue
        refs = []
        for ref in (cells.get((gx, gy)) or {}).get("references") or []:
            rid = (ref.get("id") or "").lower()
            if ref.get("deleted") or ref.get("disabled") is True or rid in disabled or rid not in records:
                continue
            refs.append((rid, ref.get("translation") or [0, 0, 0], ref.get("rotation") or [0, 0, 0],
                         float(ref.get("scale", 1.0) or 1.0)))
        chunks.setdefault((gx // a.chunk, gy // a.chunk), []).append((gx, gy, refs))
    if not chunks:
        eprint("[ERROR] No exterior cell found (check --grid and the plugins).")
        return 1
    ncells = sum(len(v) for v in chunks.values())
    print(f"[+] {ncells} exterior cell(s) -> {len(chunks)} chunk(s) of {a.chunk}x{a.chunk}",
          file=sys.stderr, flush=True)

    print("[..] Indexing meshes and textures...", file=sys.stderr, flush=True)
    mesh_index = mwassets.AssetIndex([d for d in a.meshes.split(os.pathsep) if d])
    tex_index = mwassets.AssetIndex([d for d in a.textures.split(os.pathsep) if d])

    G.update(chunk=a.chunk, terrain_step=a.terrain_step, tile_px=max(a.tex_px // 16, 1),
             min_size=a.min_size, size_growth=a.size_growth, excluded=excluded, tex_side=a.tex_max_side, outdir=outdir, chunks=chunks,
             landscape=landscape, records=records, cells=cells_by_grid, mesh_index=mesh_index, tex_index=tex_index,
             land_tex=mwterrain.LandTextures(ltex, tex_index, max(a.tex_px // 16, 1)), models={})

    order = sorted(chunks, key=lambda k: (k[1], k[0]))
    results, needed = [], {}
    workers = max(1, min(a.workers, len(order)))
    with Progress(len(order), "Chunks") as bar:
        if workers == 1:
            outs = map(build_chunk, order)
            for info, need in outs:
                results.append(info)
                needed.update(need)
                bar.update()
        else:
            ctx = multiprocessing.get_context("fork")
            with ctx.Pool(workers) as pool:
                for info, need in pool.imap_unordered(build_chunk, order):
                    results.append(info)
                    needed.update(need)
                    bar.update()
    results.sort(key=lambda r: (r["chunk"][1], r["chunk"][0]))

    print(f"[..] Converting {len(needed)} texture(s)...", file=sys.stderr, flush=True)
    texdir = os.path.join(outdir, "textures")
    os.makedirs(texdir, exist_ok=True)
    errors = mwassets.convert_textures(
        [(src, os.path.join(texdir, dst), a.tex_max_side) for dst, src in needed.items()], a.workers)
    report_textures(results, errors, outdir)
    # tous les chunks sont reecrits a chaque passe (les anciens lod_*.gltf sont supprimes au debut)
    n_old, b_old = mwassets.prune_textures(texdir, [os.path.join(outdir, f) for f in os.listdir(outdir)
                                                    if re.fullmatch(r"lod_-?\d+_-?\d+\.gltf", f)])
    if n_old:
        print(f"[+] {n_old} unused texture(s) removed ({b_old / 1e6:.0f} MB)", file=sys.stderr, flush=True)

    manifest = {
        "scale": mwgltf.SCALE,
        "cell_size_m": mwterrain.CELL_SIZE * mwgltf.SCALE,
        "chunk_cells": a.chunk,
        "exclude_grid": list(excluded) if excluded else None,
        "origin": "Morrowind (0,0,0) = glTF (0,0,0); glTF/Godot: x = x, y = z (up), z = -y",
        "chunks": results,
    }
    with open(os.path.join(outdir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    print(f"[OK] {len(results)} chunk(s), {sum(r['assets'] for r in results)} asset(s) in "
          f"{time.time() - t0:.0f}s -> {outdir}", file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
