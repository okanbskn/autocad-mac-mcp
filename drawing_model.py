"""
Cevrimdisi cizim modeli: AutoCAD'den alinan anlik kopyayi (snapshot.ndjson) veya
bir ASCII DXF dosyasini okuyup ayni yapiya cevirir ve AutoCAD'e dokunmadan
sorgulanmasini saglar. Harici bagimlilik yoktur.

Her nesne, DXF grup kodu listesinden uretilir: [[kod, deger], [kod, x, y, z], ...]
(AutoLISP entget ciktisinin JSON hali ile ayni bicim).
"""

import fnmatch
import json
import math
import re
import time

# INSUNITS -> metre carpani
UNIT_TO_M = {1: 0.0254, 2: 0.3048, 4: 0.001, 5: 0.01, 6: 1.0, 14: 0.1}
UNIT_NAMES = {0: "birimsiz", 1: "inch", 2: "feet", 4: "mm", 5: "cm", 6: "m", 14: "dm"}


# --------------------------------------------------------------------------
# Yardimcilar
# --------------------------------------------------------------------------

def _first(codes, code, default=None):
    for c in codes:
        if c[0] == code:
            return c[1] if len(c) == 2 else c[1:]
    return default


def _all(codes, code):
    return [(c[1] if len(c) == 2 else c[1:]) for c in codes if c[0] == code]


def _pt(v):
    if v is None:
        return None
    if isinstance(v, (list, tuple)):
        return [float(v[0]), float(v[1])] if len(v) >= 2 else None
    return None


_MTEXT_FMT = re.compile(r"\\[ACcFfHhQqTtWw][^;]*;|\\[LlOoKk]|[{}]")


def clean_mtext(s):
    if not s:
        return s
    s = s.replace("\\P", "\n").replace("\\~", " ")
    s = re.sub(r"\\S([^;]*)\^([^;]*);", r"\1/\2", s)
    s = _MTEXT_FMT.sub("", s)
    s = s.replace("\\\\", "\\")
    return s.strip()


def _bulge_arc(p1, p2, b):
    """Bulge'li segmentin (uzunluk, kiris ile yay arasindaki isaretli alan)."""
    chord = math.dist(p1, p2)
    if abs(b) < 1e-12 or chord == 0:
        return chord, 0.0
    theta = 4 * math.atan(abs(b))
    r = chord / (2 * math.sin(theta / 2))
    seg = 0.5 * r * r * (theta - math.sin(theta))
    return r * theta, math.copysign(seg, b)


def _bulge_extremes(p1, p2, b):
    """Bulge'li segmentin kiristen tasan en uc noktalari (0/90/180/270 derece)."""
    if abs(b) < 1e-12 or p1 == p2:
        return []
    k = (1 - b * b) / (4 * b)
    cx = (p1[0] + p2[0]) / 2 - k * (p2[1] - p1[1])
    cy = (p1[1] + p2[1]) / 2 + k * (p2[0] - p1[0])
    r = math.dist((cx, cy), p1)
    a, z = (p1, p2) if b > 0 else (p2, p1)      # a'dan z'ye saat yonu tersine
    start = math.atan2(a[1] - cy, a[0] - cx)
    sweep = (math.atan2(z[1] - cy, z[0] - cx) - start) % (2 * math.pi)
    return [[cx + r * x, cy + r * y] for x, y in ((1, 0), (0, 1), (-1, 0), (0, -1))
            if (math.atan2(y, x) - start) % (2 * math.pi) <= sweep]


# Koordinatlari kendi duzleminde (OCS) saklanan nesneler; digerleri zaten dunya koordinatinda.
OCS_TYPES = {"CIRCLE", "ARC", "LWPOLYLINE", "POLYLINE", "TEXT", "ATTRIB", "ATTDEF", "INSERT"}


def _ocs_to_wcs(normal, elev):
    """DXF 'arbitrary axis' kurali: [x, y] (OCS) -> [x, y] (dunya). Aynalanmis nesnelerde normal -Z'dir."""
    n = math.sqrt(sum(c * c for c in normal))
    nx, ny, nz = (c / n for c in normal)
    ax = (nz, 0.0, -nx) if abs(nx) < 1 / 64 and abs(ny) < 1 / 64 else (-ny, nx, 0.0)
    n = math.sqrt(sum(c * c for c in ax))
    ax = tuple(c / n for c in ax)
    ay = (ny * ax[2] - nz * ax[1], nz * ax[0] - nx * ax[2])
    return lambda p: [p[0] * ax[0] + p[1] * ay[0] + elev * nx, p[0] * ax[1] + p[1] * ay[1] + elev * ny]


def poly_metrics(verts, bulges, closed):
    """Polyline uzunlugu ve (kapaliysa) alani; bulge'li yaylar dahil."""
    n = len(verts)
    if n < 2:
        return 0.0, None
    length = 0.0
    shoelace = 0.0
    arcs = 0.0
    segs = n if closed else n - 1
    for i in range(segs):
        p1, p2 = verts[i], verts[(i + 1) % n]
        l, a = _bulge_arc(p1, p2, bulges[i] if i < len(bulges) else 0.0)
        length += l
        arcs += a
        shoelace += p1[0] * p2[1] - p2[0] * p1[1]
    # Pozitif bulge (saat yonu tersine yay) isaretli alana eklenir; poligonun
    # yonu ne olursa olsun mutlak deger dogru alani verir.
    area = abs(shoelace / 2 + arcs) if closed else None
    return length, area


def tr_fold(s):
    """Turkce dahil buyuk/kucuk harf duyarsiz karsilastirma icin: I/ı/İ/i -> i."""
    return (s or "").replace("İ", "i").replace("I", "i").replace("ı", "i").casefold().replace("i̇", "i")


def _bbox(points):
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return [min(xs), min(ys), max(xs), max(ys)]


# --------------------------------------------------------------------------
# Nesne
# --------------------------------------------------------------------------

class Entity:
    __slots__ = ("codes", "type", "handle", "layer", "space", "owner_block", "verts",
                 "bulges", "closed", "attrs", "text", "length", "area", "bbox", "point",
                 "block", "extra")

    def __init__(self, codes, owner_block=None):
        self.codes = codes
        self.type = _first(codes, 0, "?")
        self.handle = _first(codes, 5) or _first(codes, -1)
        self.layer = _first(codes, 8, "0")
        self.owner_block = owner_block
        paper = _first(codes, 67, 0) == 1
        layout = _first(codes, 410)
        self.space = "block" if owner_block else ("paper" if paper else "model")
        if layout and not owner_block and layout.lower() != "model":
            self.space = "paper:" + layout
        self.verts, self.bulges, self.closed = [], [], False
        self.attrs = None
        self.text = None
        self.length = None
        self.area = None
        self.bbox = None
        self.point = _pt(_first(codes, 10))
        self.block = None
        self.extra = {}
        self._compute()

    def _compute(self):
        t, c = self.type, self.codes
        if t == "LINE":
            p1, p2 = _pt(_first(c, 10)), _pt(_first(c, 11))
            if p1 and p2:
                self.length = math.dist(p1, p2)
                self.bbox = _bbox([p1, p2])
        elif t == "LWPOLYLINE":
            for code in c:
                if code[0] == 10:
                    self.verts.append(_pt(code[1:]))
                    self.bulges.append(0.0)
                elif code[0] == 42 and self.bulges:
                    self.bulges[-1] = float(code[1])
            self.closed = bool(int(_first(c, 70, 0)) & 1)
            self._poly()
        elif t == "CIRCLE":
            r = float(_first(c, 40, 0))
            self.length, self.area = 2 * math.pi * r, math.pi * r * r
            self.closed = True
            if self.point:
                x, y = self.point
                self.bbox = [x - r, y - r, x + r, y + r]
            self.extra["radius"] = r
        elif t == "ARC":
            r = float(_first(c, 40, 0))
            a1, a2 = float(_first(c, 50, 0)), float(_first(c, 51, 0))
            sweep = (a2 - a1) % 360 or 360
            self.length = r * math.radians(sweep)
            if self.point:
                x, y = self.point
                pts = [[x + r * math.cos(math.radians(a1 + sweep * k / 16)),
                        y + r * math.sin(math.radians(a1 + sweep * k / 16))] for k in range(17)]
                self.bbox = _bbox(pts)
            self.extra.update(radius=r, start_angle=a1, end_angle=a2)
        elif t == "ELLIPSE":
            ctr, maj = _pt(_first(c, 10)), _pt(_first(c, 11))
            ratio = float(_first(c, 40, 1))
            t0, t1 = float(_first(c, 41, 0)), float(_first(c, 42, 2 * math.pi))
            if ctr and maj:
                a = math.hypot(*maj)
                rot = math.atan2(maj[1], maj[0])
                span = (t1 - t0) % (2 * math.pi) or 2 * math.pi
                pts = []
                for k in range(65):
                    u = t0 + span * k / 64
                    ex, ey = a * math.cos(u), a * ratio * math.sin(u)
                    pts.append([ctr[0] + ex * math.cos(rot) - ey * math.sin(rot),
                                ctr[1] + ex * math.sin(rot) + ey * math.cos(rot)])
                self.length = sum(math.dist(pts[i], pts[i + 1]) for i in range(64))
                if abs(span - 2 * math.pi) < 1e-9:
                    self.closed = True
                    self.area = math.pi * a * a * ratio
                self.bbox = _bbox(pts)
        elif t == "SPLINE":
            pts = [_pt(v) for v in _all(c, 11)] or [_pt(v) for v in _all(c, 10)]
            pts = [p for p in pts if p]
            if len(pts) >= 2:
                self.length = sum(math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))
                self.bbox = _bbox(pts)
                self.extra["length_approx"] = True
        elif t in ("TEXT", "ATTRIB", "ATTDEF"):
            self.text = _first(c, 1, "")
            self.extra["height"] = _first(c, 40)
            if t != "TEXT":
                self.extra["tag"] = _first(c, 2)
        elif t == "MTEXT":
            self.text = clean_mtext("".join(str(v) for v in _all(c, 3)) + str(_first(c, 1, "")))
            self.extra["height"] = _first(c, 40)
        elif t == "INSERT":
            self.block = _first(c, 2)
            self.extra.update(scale=[_first(c, 41, 1.0), _first(c, 42, 1.0)],
                              rotation=_first(c, 50, 0.0))
        elif t == "DIMENSION":
            self.block = _first(c, 2)
            self.text = _first(c, 1) or None
            m = _first(c, 42)
            if m is not None:
                self.extra["measurement"] = m
        elif t == "HATCH":
            self.extra["pattern"] = _first(c, 2)
        if self.bbox is None and self.point:
            self.bbox = [self.point[0], self.point[1], self.point[0], self.point[1]]
        if t != "POLYLINE":                     # POLYLINE koseleri sonra gelir: finish_polyline
            self._to_world()

    def _to_world(self):
        normal = _first(self.codes, 210)
        if self.type not in OCS_TYPES or not normal or (
                abs(normal[0]) < 1e-12 and abs(normal[1]) < 1e-12 and normal[2] > 0):
            return
        if self.type == "POLYLINE" and int(_first(self.codes, 70, 0)) & (8 | 16 | 64):
            return                              # 3B polyline ve aglar dunya koordinatindadir
        p10 = _first(self.codes, 10) or []
        elev = _first(self.codes, 38, 0.0) if self.type == "LWPOLYLINE" else (p10[2] if len(p10) > 2 else 0.0)
        w = _ocs_to_wcs([float(c) for c in normal], float(elev))
        if self.point:
            self.point = w(self.point)
        if self.bbox:
            x1, y1, x2, y2 = self.bbox
            self.bbox = _bbox([w(p) for p in ((x1, y1), (x2, y1), (x2, y2), (x1, y2))])
        self.verts = [w(p) if p else p for p in self.verts]
        if normal[2] < 0:
            self.bulges = [-b for b in self.bulges]
            if self.type == "ARC":
                a1, a2 = self.extra["start_angle"], self.extra["end_angle"]
                self.extra.update(start_angle=(180 - a2) % 360, end_angle=(180 - a1) % 360)

    def _poly(self):
        v = [p for p in self.verts if p]
        if not v:
            return
        self.length, self.area = poly_metrics(v, self.bulges, self.closed)
        ends = v[1:] + (v[:1] if self.closed else [])
        self.bbox = _bbox(v + [q for p1, p2, b in zip(v, ends, self.bulges) for q in _bulge_extremes(p1, p2, b)])
        self.point = v[0]

    def add_vertex(self, codes):
        """Eski tip POLYLINE icin VERTEX alt nesnesi."""
        p = _pt(_first(codes, 10))
        if p:
            self.verts.append(p)
            self.bulges.append(float(_first(codes, 42, 0.0)))

    def finish_polyline(self):
        self.closed = bool(int(_first(self.codes, 70, 0)) & 1)
        self._poly()
        self._to_world()

    def summary(self, unit_m=None, raw=False):
        d = {"handle": self.handle, "type": self.type, "layer": self.layer, "space": self.space}
        if self.owner_block:
            d["in_block"] = self.owner_block
        if self.point:
            d["point"] = [round(self.point[0], 4), round(self.point[1], 4)]
        if self.bbox:
            d["bbox"] = [round(x, 4) for x in self.bbox]
        if self.block:
            d["block"] = self.block
        if self.text is not None:
            d["text"] = self.text
        if self.attrs:
            d["attributes"] = self.attrs
        if self.length is not None:
            d["length"] = round(self.length, 4)
            if unit_m:
                d["length_m"] = round(self.length * unit_m, 4)
        if self.area is not None:
            d["area"] = round(self.area, 4)
            if unit_m:
                d["area_m2"] = round(self.area * unit_m * unit_m, 4)
        if self.type in ("LWPOLYLINE", "POLYLINE"):
            d["closed"] = self.closed
            d["vertices"] = len(self.verts)
        for k, v in self.extra.items():
            d[k] = v
        if raw:
            d["dxf"] = self.codes
        return d


# --------------------------------------------------------------------------
# Model
# --------------------------------------------------------------------------

class DrawingModel:
    def __init__(self, source, meta):
        self.source = source            # "autocad" veya "dxf"
        self.meta = meta
        self.loaded_at = time.time()
        self.layers = {}
        self.entities = []              # model + kagit alani
        self.blocks = {}                # ad -> {"base": [x,y], "entities": [...]}

    @property
    def unit_m(self):
        return UNIT_TO_M.get(self.meta.get("insunits"))

    def _attach(self, ents):
        """ATTRIB ve VERTEX alt nesnelerini sahiplerine baglar."""
        out, owner = [], None
        for e in ents:
            if e.type == "ATTRIB" and owner is not None and owner.type == "INSERT":
                owner.attrs = owner.attrs or {}
                owner.attrs[e.extra.get("tag") or "?"] = e.text
                continue
            if e.type == "VERTEX" and owner is not None and owner.type == "POLYLINE":
                owner.add_vertex(e.codes)
                continue
            if e.type == "SEQEND":
                if owner is not None and owner.type == "POLYLINE":
                    owner.finish_polyline()
                owner = None
                continue
            owner = e if e.type in ("INSERT", "POLYLINE") else None
            out.append(e)
        return out

    def info(self):
        return {"source": self.source,
                "drawing": self.meta.get("dwg") or self.meta.get("path"),
                "units": UNIT_NAMES.get(self.meta.get("insunits"), self.meta.get("insunits")),
                "taken": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.loaded_at)),
                "age_seconds": int(time.time() - self.loaded_at),
                "entities": len(self.entities),
                "layers": len(self.layers),
                "blocks": len(self.blocks)}

    # ---- sorgu ----
    def select(self, type=None, layer=None, block=None, text=None, window=None,
               window_mode="intersects", space=None, definition=None, closed=None):
        if definition:
            b = self.blocks.get(definition)
            if b is None:
                raise ValueError("Blok tanimi bulunamadi: %s" % definition)
            pool = b["entities"]
        else:
            pool = self.entities
        tpat = [t.strip().upper() for t in type.split(",")] if type else None
        lpat = [l.strip().upper() for l in layer.split(",")] if layer else None
        bpat = [b.strip().upper() for b in block.split(",")] if block else None
        tneedle = tr_fold(text) if text else None
        if window:
            (x1, y1), (x2, y2) = window[0][:2], window[1][:2]
            wx1, wx2, wy1, wy2 = min(x1, x2), max(x1, x2), min(y1, y2), max(y1, y2)
        for e in pool:
            if tpat and not any(fnmatch.fnmatchcase(e.type, p) for p in tpat):
                continue
            if lpat and not any(fnmatch.fnmatchcase(e.layer.upper(), p) for p in lpat):
                continue
            if bpat and not (e.block and any(fnmatch.fnmatchcase(e.block.upper(), p) for p in bpat)):
                continue
            if space and not e.space.startswith(space):
                continue
            if closed is not None and e.closed != closed:
                continue
            if tneedle is not None:
                hay = tr_fold(" ".join([e.text or ""] + [str(v) for v in (e.attrs or {}).values()]))
                if tneedle not in hay:
                    continue
            if window:
                b = e.bbox
                if not b:
                    continue
                if window_mode == "inside":
                    if not (b[0] >= wx1 and b[2] <= wx2 and b[1] >= wy1 and b[3] <= wy2):
                        continue
                elif b[2] < wx1 or b[0] > wx2 or b[3] < wy1 or b[1] > wy2:
                    continue
            yield e

    def summarize(self, ents, group_by="layer"):
        keys = group_by.split("+")
        groups = {}
        for e in ents:
            k = " | ".join(str({"layer": e.layer, "type": e.type, "block": e.block or "-",
                                "space": e.space}.get(g, "?")) for g in keys)
            g = groups.setdefault(k, {"group": k, "count": 0, "length": 0.0, "area": 0.0,
                                      "closed_count": 0})
            g["count"] += 1
            if e.length is not None:
                g["length"] += e.length
            if e.area is not None:
                g["area"] += e.area
                g["closed_count"] += 1
        um = self.unit_m
        out = []
        for g in sorted(groups.values(), key=lambda g: (-g["count"], g["group"])):
            g["length"] = round(g["length"], 4)
            g["area"] = round(g["area"], 4)
            if um:
                g["length_m"] = round(g["length"] * um, 4)
                g["area_m2"] = round(g["area"] * um * um, 4)
            out.append(g)
        return out


# --------------------------------------------------------------------------
# Yukleyiciler
# --------------------------------------------------------------------------

def load_snapshot(path):
    """acad-mcp.lsp'nin mcp:snapshot ciktisini (ndjson) okur."""
    meta, layers, main, blocks = {}, {}, [], {}
    cur_block = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            kind = rec[0]
            if kind == "H":
                meta = rec[1]
            elif kind == "L":
                codes = rec[1]
                layers[_first(codes, 2)] = _layer_info(codes)
            elif kind == "B":
                cur_block = rec[1]
                blocks[cur_block] = {"base": _pt(_first(rec[2], 10)), "raw": []}
            elif kind == "E":
                owner = rec[1]
                ent = Entity(rec[2], owner_block=owner)
                if owner:
                    blocks.setdefault(owner, {"base": None, "raw": []})["raw"].append(ent)
                else:
                    main.append(ent)
    m = DrawingModel("autocad", meta)
    m.layers = layers
    m.entities = m._attach(main)
    for name, b in blocks.items():
        m.blocks[name] = {"base": b["base"], "entities": m._attach(b["raw"])}
    return m


def _layer_info(codes):
    flags = int(_first(codes, 70, 0) or 0)
    color = int(_first(codes, 62, 7) or 7)
    return {"color": abs(color), "on": color >= 0, "frozen": bool(flags & 1),
            "locked": bool(flags & 4), "linetype": _first(codes, 6)}


_X_CODES = set(range(10, 19)) | {110, 111, 112, 210} | set(range(1010, 1014))
_Y_CODES = {x + 10 for x in _X_CODES}
_Z_CODES = {x + 20 for x in _X_CODES}


def _dxf_value(code, v):
    if (10 <= code <= 59 or 110 <= code <= 149 or 210 <= code <= 239 or 460 <= code <= 469
            or 1010 <= code <= 1059):
        try:
            return float(v)
        except ValueError:
            return v
    if (60 <= code <= 99 or 160 <= code <= 179 or 270 <= code <= 289 or 370 <= code <= 389
            or 400 <= code <= 409 or 420 <= code <= 429 or 440 <= code <= 459
            or 1060 <= code <= 1071):
        try:
            return int(v)
        except ValueError:
            return v
    return v


def _dxf_pairs(text):
    lines = text.splitlines()
    for i in range(0, len(lines) - 1, 2):
        try:
            code = int(lines[i].strip())
        except ValueError:
            raise ValueError("Gecersiz DXF (satir %d). Yalnizca ASCII DXF desteklenir." % (i + 1))
        yield code, lines[i + 1].rstrip("\r")


def _group_points(pairs):
    """10/20/30 gibi ayri koordinat kodlarini [10, x, y, z] olarak birlestirir."""
    out = []
    for code, v in pairs:
        v = _dxf_value(code, v)
        last = out[-1] if out else None
        if code in _Y_CODES and last and last[0] == code - 10 and len(last) == 2:
            last.append(v)
        elif code in _Z_CODES and last and last[0] == code - 20 and len(last) == 3:
            last.append(v)
        else:
            out.append([code, v])
    return out


_UESC = re.compile(r"\\U\+([0-9A-Fa-f]{4})")


def load_dxf(path):
    raw = open(path, "rb").read()
    if raw.startswith(b"AutoCAD Binary DXF"):
        raise ValueError("Ikili (binary) DXF desteklenmiyor; DXF'i ASCII olarak kaydedin.")
    m = re.search(rb"\$DWGCODEPAGE\s*\r?\n\s*3\s*\r?\n\s*(\S+)", raw[:200000])
    acad_ver = re.search(rb"\$ACADVER\s*\r?\n\s*1\s*\r?\n\s*AC(\d+)", raw[:200000])
    enc = "utf-8"
    if acad_ver and int(acad_ver.group(1)) < 1021 and m:   # R2007 oncesi: kod sayfasi
        cp = m.group(1).decode("ascii", "ignore").upper()
        enc = "cp" + cp.split("_")[-1] if cp.startswith("ANSI_") else "cp1252"
    try:
        text = raw.decode(enc)
    except (UnicodeDecodeError, LookupError):
        text = raw.decode("cp1254", errors="replace")
    text = _UESC.sub(lambda mo: chr(int(mo.group(1), 16)), text)

    meta = {"path": path, "dwg": path.rsplit("/", 1)[-1]}
    layers, main, blocks = {}, [], {}
    section = None
    cur = None           # aktif nesnenin ham kod listesi
    cur_block = None
    in_layer_table = False

    def flush():
        nonlocal cur
        if cur is None:
            return
        codes = _group_points(cur)
        kind = codes[0][1]
        if section == "HEADER":
            pass
        elif section == "TABLES":
            if kind == "LAYER" and in_layer_table:
                layers[_first(codes, 2)] = _layer_info(codes)
        elif section == "BLOCKS":
            if kind == "BLOCK":
                name = _first(codes, 2)
                blocks[name] = {"base": _pt(_first(codes, 10)), "raw": []}
                globals_cur[0] = name
            elif kind == "ENDBLK":
                globals_cur[0] = None
            elif globals_cur[0]:
                blocks[globals_cur[0]]["raw"].append(Entity(codes, owner_block=globals_cur[0]))
        elif section == "ENTITIES":
            main.append(Entity(codes))
        cur = None

    globals_cur = [None]
    header_var = None
    for code, v in _dxf_pairs(text):
        if code == 0:
            flush()
            if v == "SECTION":
                section = "?"
                continue
            if v == "ENDSEC":
                section = None
                continue
            if v == "EOF":
                break
            if section in ("TABLES", "BLOCKS", "ENTITIES", "OBJECTS"):
                if v == "TABLE":
                    continue
                if v == "ENDTAB":
                    in_layer_table = False
                    continue
                cur = [(0, v)]
            continue
        if section == "?" and code == 2:
            section = v.strip()
            continue
        if section == "HEADER":
            if code == 9:
                header_var = v.strip()
            elif header_var == "$INSUNITS" and code == 70:
                meta["insunits"] = int(v)
            continue
        if section == "TABLES" and cur is None and code == 2 and v.strip() == "LAYER":
            in_layer_table = True
            continue
        if cur is not None:
            cur.append((code, v))
    flush()

    mdl = DrawingModel("dxf", meta)
    mdl.layers = layers
    mdl.entities = mdl._attach(main)
    for name, b in blocks.items():
        if name.upper() in ("*MODEL_SPACE", "*PAPER_SPACE") or name.upper().startswith("*PAPER_SPACE"):
            continue
        mdl.blocks[name] = {"base": b["base"], "entities": mdl._attach(b["raw"])}
    return mdl
