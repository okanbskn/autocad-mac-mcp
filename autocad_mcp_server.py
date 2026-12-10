#!/usr/bin/env python3
"""
AutoCAD 2027 for Mac - MCP sunucusu (stdio).

AutoCAD icinde calisan acad-mcp.lsp ile dosya tabanli kopru uzerinden konusur:
  req-<id>.lsp  -> AutoCAD'in degerlendirecegi tek bir AutoLISP ifadesi
  res-<id>.json <- {"ok": true, "result": ...} veya {"ok": false, "error": "..."}

Harici bagimlilik yoktur (Python 3.8+).

Ortam degiskenleri:
  ACAD_MCP_DIR          Kopru klasoru (varsayilan: ~/acad-mcp)
  ACAD_MCP_TIMEOUT      Yanit bekleme suresi, saniye (varsayilan: 30)
  ACAD_MCP_DISABLE_RAW  "1" ise execute_lisp ve run_command araclari kapatilir
  ACAD_MCP_APP_ID       AutoCAD paket kimligi (varsayilan: com.autodesk.AutoCAD2027)
  ACAD_MCP_RESTORE_FOCUS "1" ise islemden sonra onceki uygulamaya geri doner
"""

import itertools
import subprocess
import json
import os
import sys
import time
from pathlib import Path

SERVER_NAME = "autocad-mac"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL = "2025-06-18"

BRIDGE_DIR = Path(os.environ.get("ACAD_MCP_DIR") or (Path.home() / "acad-mcp"))
TIMEOUT = float(os.environ.get("ACAD_MCP_TIMEOUT", "30"))
DISABLE_RAW = os.environ.get("ACAD_MCP_DISABLE_RAW") == "1"
APP_ID = os.environ.get("ACAD_MCP_APP_ID", "com.autodesk.AutoCAD2027")
RESTORE_FOCUS = os.environ.get("ACAD_MCP_RESTORE_FOCUS") == "1"
NO_TRIGGER = os.environ.get("ACAD_MCP_NO_TRIGGER") == "1"  # test icin

_counter = itertools.count(1)


def log(*args):
    print("[autocad-mcp]", *args, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# Python degeri -> AutoLISP kaynak kodu
# --------------------------------------------------------------------------

def lisp_str(s):
    s = str(s)
    s = (s.replace("\\", "\\\\").replace('"', '\\"')
          .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t"))
    return '"' + s + '"'


def lisp_num(n):
    if isinstance(n, bool):
        raise ValueError("sayi bekleniyordu")
    if isinstance(n, int) and abs(n) < 2**31:
        return str(n)
    return format(float(n), ".10f")


def lisp(v):
    if v is None or v is False:
        return "nil"
    if v is True:
        return "T"
    if isinstance(v, (int, float)):
        return lisp_num(v)
    if isinstance(v, str):
        return lisp_str(v)
    if isinstance(v, (list, tuple)):
        return "(list " + " ".join(lisp(x) for x in v) + ")" if v else "nil"
    raise ValueError("Desteklenmeyen deger: %r" % (v,))


def point(p, name="nokta"):
    if (not isinstance(p, (list, tuple)) or len(p) not in (2, 3)
            or not all(isinstance(c, (int, float)) and not isinstance(c, bool) for c in p)):
        raise ValueError("%s [x, y] veya [x, y, z] olmali" % name)
    return "(list " + " ".join(lisp_num(float(c)) for c in p) + ")"


def handles(hs):
    if isinstance(hs, str):
        hs = [hs]
    if not hs or not all(isinstance(h, str) and h and all(c in "0123456789abcdefABCDEF" for c in h) for h in hs):
        raise ValueError("handles onaltilik (hex) handle listesi olmali, or. [\"2A3\"]")
    return lisp(list(hs))


def one_handle(h):
    handles([h])
    return lisp_str(h)


def window(w):
    if not w:
        return "nil"
    if not isinstance(w, (list, tuple)) or len(w) != 2:
        raise ValueError("window [[x1,y1],[x2,y2]] olmali")
    return "(list %s %s)" % (point(w[0], "window"), point(w[1], "window"))


def attrs(d):
    if not d:
        return "nil"
    if not isinstance(d, dict):
        raise ValueError("attributes {ETIKET: deger} nesnesi olmali")
    return "(list " + " ".join("(list %s %s)" % (lisp_str(str(k).upper()), lisp_str(v))
                               for k, v in d.items()) + ")"


def opt(a, key):
    return lisp(a.get(key))


def call(fn, *args):
    return "(" + fn + ("" if not args else " " + " ".join(args)) + ")"


# --------------------------------------------------------------------------
# Kopru
# --------------------------------------------------------------------------

class BridgeError(Exception):
    pass


# AutoCAD for Mac'in AppleScript sozlugu yok; bu yuzden AutoCAD'i one getirip
# komut satirina MCPRUN yazdiriyoruz. MCPRUN bekleyen istekleri isleyip biter,
# AutoCAD hic kilitlenmez. (Erisilebilirlik izni gerekir.)
TRIGGER_SCRIPT = r'''
on run argv
    set appId to item 1 of argv
    try
        if not (running of application id appId) then return "NOTRUNNING"
    on error
        return "NOTRUNNING"
    end try
    tell application "System Events"
        set prevId to bundle identifier of first application process whose frontmost is true
    end tell
    tell application id appId to activate
    tell application "System Events"
        set p to first application process whose bundle identifier is appId
        repeat 40 times
            if frontmost of p then exit repeat
            delay 0.05
        end repeat
        delay 0.1
        key code 53
        key code 53
        keystroke "MCPRUN"
        key code 36
    end tell
    return prevId
end run
'''


def trigger_acad():
    """AutoCAD'e MCPRUN yazdirir. Onceki on plandaki uygulamanin id'sini doner."""
    try:
        p = subprocess.run(["osascript", "-e", TRIGGER_SCRIPT, APP_ID],
                           capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired:
        raise BridgeError("AutoCAD tetiklenemedi (osascript zaman asimi).")
    if p.returncode != 0:
        err = (p.stderr or "").strip()
        if "1002" in err or "-1719" in err or "not allowed" in err or "izin" in err:
            raise BridgeError(
                "macOS tus gonderme iznini engelledi. Sistem Ayarlari > Gizlilik ve Guvenlik > "
                "Erisilebilirlik bolumunde bu MCP sunucusunu calistiran uygulamaya (Claude, "
                "Terminal vb.) izin verin. Ayrinti: " + err)
        raise BridgeError("AutoCAD tetiklenemedi: " + err)
    out = p.stdout.strip()
    if out == "NOTRUNNING":
        raise BridgeError("AutoCAD calismiyor (%s). Once AutoCAD'i acin." % APP_ID)
    return out


def restore_focus(prev_id):
    if RESTORE_FOCUS and prev_id and prev_id != APP_ID:
        subprocess.run(["osascript", "-e", 'tell application id "%s" to activate' % prev_id],
                       capture_output=True, timeout=10)


def send_to_acad(form, timeout=None):
    timeout = TIMEOUT if timeout is None else timeout
    BRIDGE_DIR.mkdir(parents=True, exist_ok=True)

    if not (BRIDGE_DIR / "status.txt").exists():
        raise BridgeError(
            "acad-mcp.lsp AutoCAD'e hic yuklenmemis. AutoCAD'de APPLOAD ile "
            "acad-mcp.lsp'yi yukleyin (Startup Suite'e eklemeniz onerilir). "
            "(Klasor: %s)" % BRIDGE_DIR)

    rid = "%013d-%05d" % (int(time.time() * 1000), next(_counter))
    tmp = BRIDGE_DIR / ("req-%s.tmp" % rid)
    req = BRIDGE_DIR / ("req-%s.lsp" % rid)
    res = BRIDGE_DIR / ("res-%s.json" % rid)
    tmp.write_text(form, encoding="utf-8")
    os.replace(tmp, req)

    try:
        prev = None if NO_TRIGGER else trigger_acad()
    except BridgeError:
        try:
            req.unlink()
        except OSError:
            pass
        raise
    try:
        return _wait_result(req, res, timeout)
    finally:
        restore_focus(prev)


RETRIGGER_AFTER = (6, 15, 30, 50, 80)  # sn: istek hala alinmadiysa yeniden tetikle


def _wait_result(req, res, timeout):
    start = time.time()
    deadline = start + timeout
    retries = [t for t in RETRIGGER_AFTER if t < timeout]
    while time.time() < deadline:
        # Tus vurusu kaybolduysa (AutoCAD one gelmeden yazildi, baska uygulama odagi aldi vb.)
        # istek dosyasi yerinde durur; MCPRUN'u yeniden yazdir. Bos MCPRUN zararsizdir.
        if retries and not NO_TRIGGER and time.time() - start >= retries[0]:
            retries.pop(0)
            if req.exists():
                try:
                    trigger_acad()
                except BridgeError:
                    pass
        if res.exists():
            time.sleep(0.02)
            try:
                data = res.read_text(encoding="utf-8", errors="replace")
                payload = json.loads(data)
            except (OSError, ValueError):
                time.sleep(0.1)
                continue
            try:
                res.unlink()
            except OSError:
                pass
            if not payload.get("ok"):
                raise BridgeError("AutoCAD hatasi: %s" % payload.get("error"))
            return payload.get("result")
        time.sleep(0.05)

    # Islenmemis istegi geri al ki sonradan beklenmedik sekilde calismasin
    try:
        req.unlink()
        raise BridgeError(
            "AutoCAD %ss icinde yanit vermedi; istek iptal edildi. acad-mcp.lsp bu "
            "cizimde yuklu mu (komut satirinda 'Unknown command MCPRUN' yaziyorsa "
            "APPLOAD ile yukleyin)? Acik bir iletisim kutusu da engelleyebilir." % int(timeout))
    except FileNotFoundError:
        raise BridgeError(
            "AutoCAD istegi aldi ama %ss icinde bitiremedi (islem surebilir)." % int(timeout))


# --------------------------------------------------------------------------
# Araclar
# --------------------------------------------------------------------------

PT = {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 3,
      "description": "[x, y] veya [x, y, z]"}
LAYER = {"type": "string", "description": "Katman adi (bos birakilirsa gecerli katman)"}
HANDLES = {"type": "array", "items": {"type": "string"}, "description": "Nesne handle listesi (hex)"}


def tool(name, description, props, required, build, timeout=None, raw=False):
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": props, "required": required,
                        "additionalProperties": False},
        "_build": build,
        "_timeout": timeout,
        "_raw": raw,
    }


TOOLS = [
    tool("ping", "AutoCAD koprusunun calistigini dogrular; surum ve acik cizim adini doner.",
         {}, [], lambda a: call("mcp:ping")),
    tool("get_drawing_info",
         "Acik cizimin bilgileri: dosya adi, birimler, sinirlar, nesne/katman sayilari, gecerli katman.",
         {}, [], lambda a: call("mcp:info")),
    tool("list_layers", "Tum katmanlari renk, cizgi tipi, acik/donuk/kilitli durumlariyla listeler.",
         {}, [], lambda a: call("mcp:layers")),
    tool("create_layer",
         "Katman olusturur; varsa rengini/cizgi tipini gunceller.",
         {"name": {"type": "string"},
          "color": {"type": "integer", "minimum": 1, "maximum": 255, "description": "ACI renk (1=kirmizi, 2=sari, 3=yesil, 4=camgobegi, 5=mavi, 6=eflatun, 7=beyaz)"},
          "linetype": {"type": "string", "description": "or. Continuous, DASHED, HIDDEN, CENTER"}},
         ["name"],
         lambda a: call("mcp:layer-make", lisp_str(a["name"]), opt(a, "color"), opt(a, "linetype"))),
    tool("set_current_layer", "Gecerli katmani ayarlar.",
         {"name": {"type": "string"}}, ["name"],
         lambda a: call("mcp:layer-set", lisp_str(a["name"]))),
    tool("draw_line", "Iki nokta arasinda cizgi (LINE) cizer. Handle doner.",
         {"start": PT, "end": PT, "layer": LAYER}, ["start", "end"],
         lambda a: call("mcp:line", point(a["start"]), point(a["end"]), opt(a, "layer"))),
    tool("draw_polyline", "Nokta listesinden 2B polyline (LWPOLYLINE) cizer. Handle doner.",
         {"points": {"type": "array", "items": PT, "minItems": 2},
          "closed": {"type": "boolean", "default": False}, "layer": LAYER},
         ["points"],
         lambda a: call("mcp:pline", "(list " + " ".join(point(p) for p in a["points"]) + ")",
                        lisp(bool(a.get("closed"))), opt(a, "layer"))),
    tool("draw_rectangle", "Iki karsi kose ile kapali dikdortgen cizer. Handle doner.",
         {"corner1": PT, "corner2": PT, "layer": LAYER}, ["corner1", "corner2"],
         lambda a: call("mcp:rect", point(a["corner1"]), point(a["corner2"]), opt(a, "layer"))),
    tool("draw_circle", "Daire cizer. Handle doner.",
         {"center": PT, "radius": {"type": "number", "exclusiveMinimum": 0}, "layer": LAYER},
         ["center", "radius"],
         lambda a: call("mcp:circle", point(a["center"]), lisp_num(a["radius"]), opt(a, "layer"))),
    tool("draw_arc", "Yay cizer (acilar derece, saat yonu tersine). Handle doner.",
         {"center": PT, "radius": {"type": "number", "exclusiveMinimum": 0},
          "start_angle": {"type": "number"}, "end_angle": {"type": "number"}, "layer": LAYER},
         ["center", "radius", "start_angle", "end_angle"],
         lambda a: call("mcp:arc", point(a["center"]), lisp_num(a["radius"]),
                        lisp_num(a["start_angle"]), lisp_num(a["end_angle"]), opt(a, "layer"))),
    tool("add_text", "Tek satir yazi (TEXT) ekler. Handle doner.",
         {"position": PT, "text": {"type": "string"},
          "height": {"type": "number", "description": "Bos ise TEXTSIZE"},
          "rotation": {"type": "number", "description": "Derece"}, "layer": LAYER},
         ["position", "text"],
         lambda a: call("mcp:text", point(a["position"]), lisp_str(a["text"]),
                        opt(a, "height"), opt(a, "rotation"), opt(a, "layer"))),
    tool("add_mtext", "Cok satirli yazi (MTEXT) ekler; satir sonlari korunur. Handle doner.",
         {"position": PT, "text": {"type": "string"},
          "height": {"type": "number"}, "width": {"type": "number", "description": "Kutu genisligi (0 = sinirsiz)"},
          "layer": LAYER},
         ["position", "text"],
         lambda a: call("mcp:mtext", point(a["position"]),
                        lisp_str(a["text"].replace("\r\n", "\n").replace("\n", "\\P")),
                        opt(a, "height"), opt(a, "width"), opt(a, "layer"))),
    tool("add_dimension", "Iki nokta arasina dogrusal veya hizali olcu ekler. Handle doner.",
         {"point1": PT, "point2": PT, "dimension_line_point": PT,
          "kind": {"type": "string", "enum": ["linear", "aligned"], "default": "linear"}},
         ["point1", "point2", "dimension_line_point"],
         lambda a: call("mcp:dim", lisp_str(a.get("kind", "linear")), point(a["point1"]),
                        point(a["point2"]), point(a["dimension_line_point"]))),
    tool("list_entities",
         "Cizimdeki nesneleri listeler (handle, tip, katman, ekleme noktasi; yazilarda metin, bloklarda blok adi). "
         "Tip, katman ve pencere filtresi alir.",
         {"type": {"type": "string", "description": "or. LINE, CIRCLE, LWPOLYLINE, TEXT, INSERT (joker: *)"},
          "layer": {"type": "string", "description": "Katman adi (joker: *)"},
          "window": {"type": "array", "items": PT, "minItems": 2, "maxItems": 2,
                     "description": "[[x1,y1],[x2,y2]]: ekleme/ilk noktasi bu dikdortgende olan nesneler"},
          "limit": {"type": "integer", "default": 200, "minimum": 1}},
         [],
         lambda a: call("mcp:list", opt(a, "type"), opt(a, "layer"), lisp(a.get("limit", 200)),
                        window(a.get("window")))),
    tool("get_entity", "Bir nesnenin tum DXF verisini doner (koordinatlar, ozellikler).",
         {"handle": {"type": "string"}}, ["handle"],
         lambda a: (handles([a["handle"]]), call("mcp:get", lisp_str(a["handle"])))[1]),
    tool("delete_entities", "Handle'lari verilen nesneleri siler.",
         {"handles": HANDLES}, ["handles"],
         lambda a: call("mcp:delete", handles(a["handles"]))),
    tool("move_entities", "Nesneleri 'from' noktasindan 'to' noktasina tasir.",
         {"handles": HANDLES, "from": PT, "to": PT}, ["handles", "from", "to"],
         lambda a: call("mcp:move", handles(a["handles"]), point(a["from"]), point(a["to"]))),
    tool("copy_entities", "Nesneleri kopyalar; yeni nesnelerin handle'larini doner.",
         {"handles": HANDLES, "from": PT, "to": PT}, ["handles", "from", "to"],
         lambda a: call("mcp:copy", handles(a["handles"]), point(a["from"]), point(a["to"]))),
    tool("rotate_entities", "Nesneleri bir taban nokta etrafinda dondurur (derece).",
         {"handles": HANDLES, "base": PT, "angle": {"type": "number"}}, ["handles", "base", "angle"],
         lambda a: call("mcp:rotate", handles(a["handles"]), point(a["base"]), lisp_num(float(a["angle"])))),
    tool("scale_entities", "Nesneleri bir taban noktaya gore olcekler.",
         {"handles": HANDLES, "base": PT, "factor": {"type": "number", "exclusiveMinimum": 0}},
         ["handles", "base", "factor"],
         lambda a: call("mcp:scale", handles(a["handles"]), point(a["base"]), lisp_num(float(a["factor"])))),
    tool("change_properties", "Nesnelerin katmanini ve/veya rengini degistirir (256 = ByLayer).",
         {"handles": HANDLES, "layer": {"type": "string"},
          "color": {"type": "integer", "minimum": 0, "maximum": 256}},
         ["handles"],
         lambda a: call("mcp:chprop", handles(a["handles"]), opt(a, "layer"), opt(a, "color"))),
    tool("zoom_extents", "Tum cizimi ekrana sigdirir (ZOOM Extents).",
         {}, [], lambda a: call("mcp:zoom-extents")),
    tool("save_drawing",
         "Cizimi kaydeder. Hic kaydedilmemis cizim icin 'path' (tam yol, .dwg) gerekir; verilirse Farkli Kaydet yapar.",
         {"path": {"type": "string"}}, [],
         lambda a: call("mcp:save", opt(a, "path")), timeout=120),
    # ---- Bloklar ----
    tool("list_blocks", "Cizimdeki isimli bloklari, oznitelik olup olmadigini ve kac kez kullanildigini listeler.",
         {"pattern": {"type": "string", "description": "Ad filtresi (joker: *, or. KAPI*)"}}, [],
         lambda a: call("mcp:blocks", opt(a, "pattern"))),
    tool("insert_block",
         "Var olan bir blogu ekler. Oznitelikler {ETIKET: deger} olarak verilebilir; verilmeyenler varsayilan degeri alir. Handle doner.",
         {"name": {"type": "string"}, "position": PT,
          "scale": {"type": "number", "exclusiveMinimum": 0, "default": 1},
          "rotation": {"type": "number", "description": "Derece"}, "layer": LAYER,
          "attributes": {"type": "object", "additionalProperties": {"type": "string"}}},
         ["name", "position"],
         lambda a: call("mcp:insert", lisp_str(a["name"]), point(a["position"]), opt(a, "scale"),
                        opt(a, "rotation"), opt(a, "layer"), attrs(a.get("attributes")))),
    tool("get_block_attributes", "Bir blok eklemesinin ozniteliklerini {ETIKET: deger} olarak doner.",
         {"handle": {"type": "string"}}, ["handle"],
         lambda a: call("mcp:attribs", one_handle(a["handle"]))),
    tool("set_block_attributes", "Bir blok eklemesinin oznitelik degerlerini degistirir. Degisen sayisini doner.",
         {"handle": {"type": "string"},
          "attributes": {"type": "object", "additionalProperties": {"type": "string"}}},
         ["handle", "attributes"],
         lambda a: call("mcp:set-attribs", one_handle(a["handle"]), attrs(a["attributes"]))),
    # ---- Tarama, ofset, ayna, dizi ----
    tool("add_hatch",
         "Tarama ekler. Ya kapali sinir nesnelerinin handle'larini ya da kapali alanin ic noktasini verin. "
         "Desen or. ANSI31, ANSI37, AR-CONC, SOLID. Yeni tarama handle'larini doner.",
         {"handles": HANDLES, "point": PT,
          "pattern": {"type": "string", "default": "ANSI31"},
          "scale": {"type": "number", "exclusiveMinimum": 0, "default": 1},
          "angle": {"type": "number", "default": 0}, "layer": LAYER},
         [],
         lambda a: call("mcp:hatch", handles(a["handles"]) if a.get("handles") else "nil",
                        point(a["point"]) if a.get("point") else "nil",
                        opt(a, "pattern"), opt(a, "scale"), opt(a, "angle"), opt(a, "layer"))),
    tool("offset_entity",
         "Bir nesneyi verilen mesafede, 'side_point' tarafina ofsetler (OFFSET). Yeni handle'lari doner.",
         {"handle": {"type": "string"}, "distance": {"type": "number", "exclusiveMinimum": 0},
          "side_point": PT},
         ["handle", "distance", "side_point"],
         lambda a: call("mcp:offset", one_handle(a["handle"]), lisp_num(float(a["distance"])),
                        point(a["side_point"]))),
    tool("mirror_entities",
         "Nesneleri iki noktadan gecen eksene gore aynalar. keep_original=false ise kaynak silinir. Yeni handle'lari doner.",
         {"handles": HANDLES, "axis_point1": PT, "axis_point2": PT,
          "keep_original": {"type": "boolean", "default": True}},
         ["handles", "axis_point1", "axis_point2"],
         lambda a: call("mcp:mirror", handles(a["handles"]), point(a["axis_point1"]),
                        point(a["axis_point2"]), lisp(a.get("keep_original", True)))),
    tool("array_rectangular",
         "Nesneleri satir/sutun halinde cogaltir. Araliklar cizim biriminde; negatif deger ters yone dizer. Yeni handle'lari doner.",
         {"handles": HANDLES, "rows": {"type": "integer", "minimum": 1},
          "columns": {"type": "integer", "minimum": 1},
          "row_spacing": {"type": "number", "default": 0},
          "column_spacing": {"type": "number", "default": 0}},
         ["handles", "rows", "columns"],
         lambda a: call("mcp:array-rect", handles(a["handles"]), lisp_num(int(a["rows"])),
                        lisp_num(int(a["columns"])), lisp_num(float(a.get("row_spacing", 0))),
                        lisp_num(float(a.get("column_spacing", 0))))),
    tool("array_polar",
         "Nesneleri bir merkez etrafinda toplam 'count' adet olacak sekilde dondurerek cogaltir. Yeni handle'lari doner.",
         {"handles": HANDLES, "center": PT, "count": {"type": "integer", "minimum": 2},
          "total_angle": {"type": "number", "default": 360, "description": "Derece"}},
         ["handles", "center", "count"],
         lambda a: call("mcp:array-polar", handles(a["handles"]), point(a["center"]),
                        lisp_num(int(a["count"])), lisp_num(float(a.get("total_angle", 360))))),
    # ---- Olcum ve yazi ----
    tool("measure_area",
         "Kapali nesnelerin (polyline, daire, region...) alanini ve cevresini AREA komutuyla olcer; "
         "cizim birimi biliniyorsa m2 ve m karsiligini da verir.",
         {"handles": HANDLES}, ["handles"],
         lambda a: call("mcp:area", handles(a["handles"]))),
    tool("set_text", "TEXT, MTEXT veya blok ozniteliginin (ATTRIB) metnini degistirir.",
         {"handle": {"type": "string"}, "text": {"type": "string"}}, ["handle", "text"],
         lambda a: call("mcp:set-text", one_handle(a["handle"]), lisp_str(a["text"]))),
    tool("zoom_window", "Ekrani iki kose arasindaki alana yaklastirir.",
         {"corner1": PT, "corner2": PT}, ["corner1", "corner2"],
         lambda a: call("mcp:zoom-window", point(a["corner1"]), point(a["corner2"]))),
    tool("run_command",
         "AutoCAD komutunu argumanlariyla calistirir; ornek: [\"_.ZOOM\", \"_W\", [0,0], [100,100]]. "
         "Noktalar [x,y] dizisi olarak verilir ve GECERLI UCS'e gore yorumlanir (diger araclar dunya/WCS "
         "koordinati kullanir; UCS kaydirilmissa noktalari donusturun). Olusan yeni nesnelerin handle'larini doner.",
         {"args": {"type": "array", "items": {}, "minItems": 1}}, ["args"],
         lambda a: call("mcp:command", lisp(a["args"])), timeout=120, raw=True),
    tool("execute_lisp",
         "AutoLISP kodu calistirir ve son ifadenin degerini JSON olarak doner. "
         "Birden fazla ifade verilebilir (progn icinde calisir).",
         {"code": {"type": "string"}}, ["code"],
         lambda a: "(progn\n" + a["code"] + "\n)", timeout=120, raw=True),
]

# Python tarafinda calisan araclar (tek bir LISP ifadesine donusmeyenler)
TOOLS += [
    tool("batch",
         "Birden fazla araci TEK seferde calistirir: AutoCAD bir kez one gelir ve tumu AutoCAD'de tek "
         "geri alma (U) adimi olur. operations: [{\"tool\": \"draw_line\", \"arguments\": {...}}, ...]. "
         "Bir adim hata verse de digerleri calisir; her adimin ok/result/error bilgisini doner. "
         "batch ve capture_view icinde kullanilamaz.",
         {"operations": {"type": "array", "minItems": 1, "items": {
             "type": "object",
             "properties": {"tool": {"type": "string"}, "arguments": {"type": "object"}},
             "required": ["tool"]}}},
         ["operations"], None, timeout=300),
    tool("capture_view",
         "AutoCAD penceresinin ekran goruntusunu PNG olarak doner (sonucu gormek icin). Istenirse once "
         "verilen pencereye zoom yapar. macOS 'Ekran Kaydi' izni gerektirir.",
         {"window": {"type": "array", "items": PT, "minItems": 2, "maxItems": 2,
                     "description": "Istege bagli [[x1,y1],[x2,y2]]: once bu alana zoom"},
          "max_size": {"type": "integer", "default": 1600, "minimum": 400, "maximum": 3000}},
         [], None),
]

TOOL_MAP = {t["name"]: t for t in TOOLS if not (DISABLE_RAW and t["_raw"])}
NO_BATCH = {"batch", "capture_view"}


def public_tools():
    return [{k: v for k, v in t.items() if not k.startswith("_")} for t in TOOL_MAP.values()]


def build_form(name, args):
    t = TOOL_MAP.get(name)
    if t is None or t["_build"] is None:
        raise BridgeError("Bilinmeyen veya toplu islemde kullanilamayan arac: %s" % name)
    return t["_build"](args or {})


def run_batch(args):
    ops = args.get("operations") or []
    forms = []
    for i, op in enumerate(ops, 1):
        name = op.get("tool")
        if name in NO_BATCH:
            raise ValueError("%d. adim: %s toplu islemde kullanilamaz" % (i, name))
        try:
            forms.append(build_form(name, op.get("arguments")))
        except (KeyError, ValueError, TypeError, BridgeError) as e:
            raise ValueError("%d. adim (%s) gecersiz: %s" % (i, name, e))
    form = "(mcp:arr (list\n" + "\n".join("(mcp:try (quote %s))" % f for f in forms) + "))"
    results = send_to_acad(form, TOOL_MAP["batch"]["_timeout"])
    out = [{"step": i, "tool": op.get("tool"), **r} for i, (op, r) in enumerate(zip(ops, results), 1)]
    return [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}]


WINDOW_BOUNDS_SCRIPT = r'''
on run argv
    set appId to item 1 of argv
    tell application id appId to activate
    delay 0.4
    tell application "System Events"
        set p to first application process whose bundle identifier is appId
        set w to front window of p
        set {x, y} to position of w
        set {ww, hh} to size of w
    end tell
    return (x as text) & "," & (y as text) & "," & (ww as text) & "," & (hh as text)
end run
'''


def capture_view(args):
    import base64
    import tempfile
    if args.get("window"):
        send_to_acad(call("mcp:zoom-window", point(args["window"][0]), point(args["window"][1])))
    p = subprocess.run(["osascript", "-e", WINDOW_BOUNDS_SCRIPT, APP_ID],
                       capture_output=True, text=True, timeout=15)
    if p.returncode != 0:
        raise BridgeError("AutoCAD penceresi bulunamadi: " + p.stderr.strip())
    bounds = p.stdout.strip()
    fd, path = tempfile.mkstemp(suffix=".png", prefix="acad-view-")
    os.close(fd)
    try:
        time.sleep(0.3)
        c = subprocess.run(["screencapture", "-x", "-R" + bounds, path],
                           capture_output=True, text=True, timeout=20)
        if c.returncode != 0 or os.path.getsize(path) == 0:
            raise BridgeError(
                "Ekran goruntusu alinamadi. Sistem Ayarlari > Gizlilik ve Guvenlik > Ekran Kaydi "
                "bolumunde bu MCP sunucusunu calistiran uygulamaya izin verin. " + c.stderr.strip())
        size = int(args.get("max_size", 1600))
        subprocess.run(["sips", "-Z", str(size), path], capture_output=True, timeout=20)
        with open(path, "rb") as f:
            data = base64.b64encode(f.read()).decode("ascii")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    return [{"type": "image", "data": data, "mimeType": "image/png"},
            {"type": "text", "text": "AutoCAD penceresi (%s)" % bounds}]


def run_tool(name, args):
    args = args or {}
    if name == "batch" and "batch" in TOOL_MAP:
        return run_batch(args)
    if name == "capture_view":
        return capture_view(args)
    t = TOOL_MAP.get(name)
    if t is None:
        raise BridgeError("Bilinmeyen arac: %s" % name)
    result = send_to_acad(build_form(name, args), t["_timeout"])
    return [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}]


# --------------------------------------------------------------------------
# JSON-RPC / MCP (stdio)
# --------------------------------------------------------------------------

def reply(msg_id, result=None, error=None):
    out = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        out["error"] = error
    else:
        out["result"] = result
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(msg):
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}
    is_request = "id" in msg

    if method == "initialize":
        reply(msg_id, {
            "protocolVersion": params.get("protocolVersion") or DEFAULT_PROTOCOL,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": (
                "AutoCAD for Mac'e acad-mcp.lsp koprusu ile baglanir. Koordinatlar cizim "
                "birimindedir (get_drawing_info -> units). Olusturma araclari nesne handle'i "
                "doner; duzenleme araclari bu handle'lari kullanir. Her cagri AutoCAD'i one "
                "getirir; mumkunse islemleri az sayida cagriya toplayin."),
        })
    elif method == "tools/list":
        reply(msg_id, {"tools": public_tools()})
    elif method == "tools/call":
        name = params.get("name")
        try:
            content = run_tool(name, params.get("arguments"))
            reply(msg_id, {"content": content, "isError": False})
        except (BridgeError, ValueError, KeyError, TypeError) as e:
            msg_txt = str(e) if not isinstance(e, KeyError) else "Eksik parametre: %s" % e
            reply(msg_id, {"content": [{"type": "text", "text": msg_txt}], "isError": True})
    elif method == "ping":
        reply(msg_id, {})
    elif is_request:
        reply(msg_id, error={"code": -32601, "message": "Method not found: %s" % method})
    # bildirimler (notifications/*) icin yanit gonderilmez


def main():
    log("basladi; kopru klasoru:", BRIDGE_DIR)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply(None, error={"code": -32700, "message": "Parse error"})
            continue
        try:
            handle(msg)
        except Exception as e:  # sunucu asla cokmesin
            log("hata:", repr(e))
            if "id" in msg:
                reply(msg.get("id"), error={"code": -32603, "message": str(e)})


if __name__ == "__main__":
    main()
