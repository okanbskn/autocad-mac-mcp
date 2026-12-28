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
  ACAD_MCP_READ_ONLY    "1" ise yalnizca cizimi degistirmeyen araclar sunulur
"""

import contextlib
import fcntl
import itertools
import subprocess
import json
import os
import re
import sys
import uuid
import time
from pathlib import Path

import drawing_model

SERVER_NAME = "autocad-mac"
SERVER_VERSION = "1.2.1"
DEFAULT_PROTOCOL = "2025-06-18"

BRIDGE_DIR = Path(os.environ.get("ACAD_MCP_DIR") or (Path.home() / "acad-mcp"))
TIMEOUT = float(os.environ.get("ACAD_MCP_TIMEOUT", "30"))
DISABLE_RAW = os.environ.get("ACAD_MCP_DISABLE_RAW") == "1"
APP_ID = os.environ.get("ACAD_MCP_APP_ID", "com.autodesk.AutoCAD2027")
RESTORE_FOCUS = os.environ.get("ACAD_MCP_RESTORE_FOCUS") == "1"
NO_TRIGGER = os.environ.get("ACAD_MCP_NO_TRIGGER") == "1"  # test icin
READ_ONLY = os.environ.get("ACAD_MCP_READ_ONLY") == "1"

# Bu sunucunun koydugu geri alma isaretleri (en yenisi sonda).
# (Yineleme yok: AutoCAD for Mac'te REDO, UNDO Back sonrasinda calismiyor.)
UNDO_STACK = []
# Su an islenen tools/call istegine ait ilerleme jetonu (MCP progressToken)
_progress = {"token": None}

_counter = itertools.count(1)


def log(*args):
    print("[autocad-mcp]", *args, file=sys.stderr, flush=True)


def notify(method, params):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params},
                                ensure_ascii=False) + "\n")
    sys.stdout.flush()


def progress(value, message):
    if _progress["token"] is not None:
        notify("notifications/progress", {"progressToken": _progress["token"],
                                          "progress": value, "message": message})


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


def build_save(a):
    path = a.get("path") or None
    if path:
        path = os.path.expanduser(path)
        if not os.path.isabs(path):
            raise ValueError("path tam yol olmali: %s" % path)
        if not path.lower().endswith(".dwg"):
            path += ".dwg"
        if os.path.exists(path) and not a.get("overwrite"):
            raise ValueError("Bu dosya zaten var: %s. Acik cizimi kaydetmek icin path vermeyin; uzerine "
                             "yazmak icin kullanicidan onay alip overwrite=true verin." % path)
    return call("mcp:save", lisp(path), lisp(bool(a.get("overwrite"))))


def check_args(schema, args, what="parametre"):
    """Yanlis yazilmis veya eksik parametreleri sessizce yok saymak yerine bildirir."""
    if not isinstance(args, dict):
        raise ValueError("%s bir nesne olmali" % what)
    known = schema["properties"]
    unknown = [k for k in args if k not in known]
    if unknown:
        raise ValueError("Bilinmeyen %s: %s. Gecerli olanlar: %s"
                         % (what, ", ".join(unknown), ", ".join(known) or "(yok)"))
    missing = [k for k in schema.get("required", []) if k not in args]
    if missing:
        raise ValueError("Eksik %s: %s" % (what, ", ".join(missing)))


# --------------------------------------------------------------------------
# Kopru
# --------------------------------------------------------------------------

class BridgeError(Exception):
    pass


LOCK_WAIT = 120  # sn: baska bir oturumun AutoCAD istegi bitsin diye beklenecek en uzun sure


@contextlib.contextmanager
def bridge_lock():
    """AutoCAD'i ayni anda tek MCP oturumu kullansin (geri alma/geri sarma karismasin)."""
    BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
    with open(BRIDGE_DIR / "bridge.lock", "w") as f:
        deadline = time.time() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() > deadline:
                    raise BridgeError("AutoCAD'i baska bir MCP oturumu kullaniyor; %d sn beklendi." % LOCK_WAIT)
                time.sleep(0.1)
        yield  # dosya kapaninca kilit de acilir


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
        repeat with i from 2 to count of argv
            keystroke (item i of argv)
            key code 36
            delay 0.15
        end repeat
    end tell
    return prevId
end run
'''


def trigger_acad(lines=("MCPRUN",)):
    """AutoCAD komut satirina satirlari (varsayilan MCPRUN) yazdirir.
    Onceki on plandaki uygulamanin id'sini doner."""
    try:
        p = subprocess.run(["osascript", "-e", TRIGGER_SCRIPT, APP_ID] + list(lines),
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
    """Istegi calistirir; hata varsa BridgeError atar, yoksa sonucu doner."""
    payload = exchange(form, timeout)
    if not payload.get("ok"):
        raise BridgeError("AutoCAD hatasi: %s" % payload.get("error"))
    return payload.get("result")


def exchange(form, timeout=None, mark=None):
    """Istegi calistirir ve AutoCAD'in tam yanitini (ok/result/error/dwg/sid/marked) doner.
    mark verilirse once o kimlikle bir geri alma isareti konur (cizimi degistiren cagrilar icin)."""
    timeout = TIMEOUT if timeout is None else timeout
    if mark:
        form = "(progn (mcp:mark %s) %s)" % (lisp_str(mark), form)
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
    next_progress = start + 2
    while time.time() < deadline:
        if time.time() >= next_progress:
            next_progress += 2
            progress(round(time.time() - start, 1), "AutoCAD yaniti bekleniyor")
        # Tus vurusu kaybolduysa (AutoCAD one gelmeden yazildi, baska uygulama odagi aldi vb.)
        # istek dosyasi yerinde durur; MCPRUN'u yeniden yazdir. Bos MCPRUN zararsizdir.
        if retries and not NO_TRIGGER and time.time() - start >= retries[0]:
            retries.pop(0)
            if req.exists():
                try:
                    trigger_acad()
                    progress(round(time.time() - start, 1), "AutoCAD yeniden tetiklendi")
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
            if not payload.get("ok") and re.search(r"too (many|few) arguments|no function definition: MCP:",
                                                   str(payload.get("error")), re.I):
                payload["error"] += (" (AutoCAD'deki acad-mcp.lsp eski olabilir: cizimi kapatip acin "
                                     "ya da APPLOAD ile yeniden yukleyin)")
            return payload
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
    tool("delete_entities",
         "Handle'lari verilen nesneleri siler. dry_run=true ise silmez; hangi nesnelerin "
         "(tip, katman) silinecegini ve bulunamayan handle'lari doner.",
         {"handles": HANDLES, "dry_run": {"type": "boolean", "default": False}}, ["handles"],
         lambda a: call("mcp:describe" if a.get("dry_run") else "mcp:delete",
                        handles(a["handles"]))),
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
         "Cizimi kaydeder. Hic kaydedilmemis cizim icin 'path' (tam yol, .dwg) gerekir; verilirse Farkli Kaydet yapar. "
         "Ayni adda dosya varsa hata verir; overwrite=true yalnizca kullanici uzerine yazmayi onayladiysa.",
         {"path": {"type": "string"},
          "overwrite": {"type": "boolean", "default": False}}, [],
         build_save, timeout=120),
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
         "Birden fazla araci TEK seferde calistirir: AutoCAD bir kez one gelir ve tumu tek "
         "geri alma adimi olur (undo ile birlikte geri alinir). operations: [{\"tool\": \"draw_line\", "
         "\"arguments\": {...}}, ...]. Varsayilan olarak bir adim hata verse de digerleri calisir. "
         "atomic=true ise ilk hatada durur ve o ana kadar yapilan her sey geri alinir. dry_run=true "
         "ise hicbir sey calistirmaz; adimlari dogrulayip uretilecek LISP ifadelerini doner. "
         "batch, capture_view ve undo icinde kullanilamaz.",
         {"operations": {"type": "array", "minItems": 1, "items": {
             "type": "object",
             "properties": {"tool": {"type": "string"}, "arguments": {"type": "object"}},
             "required": ["tool"]}},
          "atomic": {"type": "boolean", "default": False},
          "dry_run": {"type": "boolean", "default": False}},
         ["operations"], None, timeout=300),
    tool("capture_view",
         "AutoCAD penceresinin ekran goruntusunu PNG olarak doner (sonucu gormek icin). Istenirse once "
         "verilen pencereye zoom yapar. macOS 'Ekran Kaydi' izni gerektirir.",
         {"window": {"type": "array", "items": PT, "minItems": 2, "maxItems": 2,
                     "description": "Istege bagli [[x1,y1],[x2,y2]]: once bu alana zoom"},
          "max_size": {"type": "integer", "default": 1600, "minimum": 400, "maximum": 3000}},
         [], None),
    # ---- Cevrimdisi model (anlik kopya / DXF) ----
    tool("snapshot_drawing",
         "Acik cizimin tum nesnelerini (ve blok tanimlarini) TEK seferde AutoCAD'den alip bellege "
         "yukler; cizim kaydedilmez. Sonra snapshot_query / snapshot_summary AutoCAD'e dokunmadan, "
         "cok hizli calisir. Cizim degistikce yeniden alin.",
         {"include_blocks": {"type": "boolean", "default": True}}, [], None, timeout=600),
    tool("load_dxf",
         "Diskteki bir ASCII DXF dosyasini AutoCAD'e gerek olmadan okuyup bellege yukler; sonra "
         "snapshot_query / snapshot_summary ile sorgulanir. DWG desteklenmez (AutoCAD'de SAVEAS > DXF).",
         {"path": {"type": "string", "description": "DXF dosyasinin tam yolu"}}, ["path"], None),
    tool("snapshot_query",
         "Bellekteki cizim modelinde (snapshot_drawing veya load_dxf) nesne arar. Her nesne icin "
         "handle, tip, katman, sinir kutusu, yazi, blok adi/oznitelikleri, uzunluk ve kapaliysa alan "
         "(cizim biriminde ve m/m2) doner. Filtreler birlestirilebilir; tip/katman/blokta joker (*) "
         "ve virgulle birden cok desen kullanilabilir.",
         {"type": {"type": "string", "description": "or. LWPOLYLINE,LINE veya *TEXT"},
          "layer": {"type": "string", "description": "or. DUVAR* veya A-*,KOLON"},
          "block": {"type": "string", "description": "INSERT'lerde blok adi deseni"},
          "text": {"type": "string", "description": "Yazi/oznitelik icinde gecen metin (buyuk/kucuk harf duyarsiz)"},
          "window": {"type": "array", "items": PT, "minItems": 2, "maxItems": 2,
                     "description": "[[x1,y1],[x2,y2]]"},
          "window_mode": {"type": "string", "enum": ["intersects", "inside"], "default": "intersects"},
          "space": {"type": "string", "enum": ["model", "paper"], "description": "Bos: hepsi"},
          "definition": {"type": "string", "description": "Bu blok TANIMININ icindeki nesneleri ara"},
          "closed": {"type": "boolean", "description": "Yalniz kapali (true) veya acik (false) nesneler"},
          "limit": {"type": "integer", "default": 200, "minimum": 1, "maximum": 5000},
          "offset": {"type": "integer", "default": 0, "minimum": 0},
          "raw": {"type": "boolean", "default": False, "description": "Ham DXF grup kodlarini da ekle"}},
         [], None),
    tool("snapshot_summary",
         "Bellekteki cizim modelini gruplayarak ozetler: grup basina adet, toplam uzunluk ve kapali "
         "nesnelerin toplam alani (m/m2 karsiligiyla). Metraj ve cizim kontrolu icin. snapshot_query "
         "ile ayni filtreleri alir.",
         {"group_by": {"type": "string", "default": "layer",
                       "description": "layer, type, block, space veya birlesimi (or. layer+type)"},
          "type": {"type": "string"}, "layer": {"type": "string"}, "block": {"type": "string"},
          "text": {"type": "string"},
          "window": {"type": "array", "items": PT, "minItems": 2, "maxItems": 2},
          "window_mode": {"type": "string", "enum": ["intersects", "inside"], "default": "intersects"},
          "space": {"type": "string", "enum": ["model", "paper"]},
          "definition": {"type": "string"}, "closed": {"type": "boolean"},
          "include_layers": {"type": "boolean", "default": False,
                             "description": "Katman tablosunu (renk, acik/donuk/kilitli) da ekle"}},
         [], None),
    tool("undo",
         "Bu MCP sunucusunun yaptigi son degisiklik(ler)i geri alir (her arac cagrisi veya batch bir "
         "adimdir). AutoCAD'de UNDO Back ile o cagridan once konan isarete doner. O isaretten sonra "
         "elle yapilan degisiklik ya da baska bir oturumun islemi varsa reddeder. discard_manual=true "
         "elle yapilanlari da siler; yalnizca kullanici onayladiysa kullanin. Yalnizca bu sunucunun bu "
         "cizimde yaptigi islemler geri alinabilir. Yineleme (redo) yoktur.",
         {"steps": {"type": "integer", "minimum": 1, "maximum": 50, "default": 1},
          "discard_manual": {"type": "boolean", "default": False}}, [], None),
]

# Cizimi degistirmeyen araclar (gorunum degistirenler dahil)
READ_ONLY_TOOLS = {"ping", "get_drawing_info", "list_layers", "list_entities", "get_entity",
                   "list_blocks", "get_block_attributes", "measure_area", "zoom_extents",
                   "zoom_window", "capture_view", "snapshot_drawing", "load_dxf",
                   "snapshot_query", "snapshot_summary"}
# AutoCAD'e hic dokunmayan (yalniz bellekteki modelle calisan) araclar
OFFLINE_TOOLS = {"load_dxf", "snapshot_query", "snapshot_summary"}
# Var olan veriyi degistiren/silen araclar
DESTRUCTIVE_TOOLS = {"delete_entities", "move_entities", "rotate_entities", "scale_entities",
                     "change_properties", "set_text", "set_block_attributes", "mirror_entities",
                     "save_drawing", "run_command", "execute_lisp", "undo", "batch"}
IDEMPOTENT_TOOLS = READ_ONLY_TOOLS | {"create_layer", "set_current_layer", "change_properties",
                                      "set_text", "set_block_attributes", "save_drawing"}
NO_BATCH = {"batch", "capture_view", "undo", "snapshot_drawing", "load_dxf",
            "snapshot_query", "snapshot_summary"}

for _t in TOOLS:
    _n = _t["name"]
    _t["annotations"] = {
        "readOnlyHint": _n in READ_ONLY_TOOLS,
        "destructiveHint": _n in DESTRUCTIVE_TOOLS,
        "idempotentHint": _n in IDEMPOTENT_TOOLS,
        "openWorldHint": False,
    }

TOOL_MAP = {t["name"]: t for t in TOOLS
            if not (DISABLE_RAW and t["_raw"])
            and not (READ_ONLY and t["name"] not in READ_ONLY_TOOLS | {"batch"})}


def is_mutating(name, args):
    if name == "batch":
        return any(is_mutating(op.get("tool"), op.get("arguments") or {})
                   for op in (args.get("operations") or []))
    return name not in READ_ONLY_TOOLS and not (args or {}).get("dry_run")


def build_form(name, args):
    t = TOOL_MAP.get(name)
    if t is None or t["_build"] is None:
        raise BridgeError("Bilinmeyen veya toplu islemde kullanilamayan arac: %s" % name)
    check_args(t["inputSchema"], args or {})
    return t["_build"](args or {})


def rollback():
    """Son geri alma isaretine doner (hatali bir cagrinin yarim kalan degisikliklerini siler)."""
    time.sleep(0.4)  # MCPRUN'un tamamen bitmesini bekle
    trigger_acad(["_.UNDO", "_B"])
    time.sleep(0.4)


def push_undo(mark, label):
    UNDO_STACK.append({"id": mark, "label": label})
    del UNDO_STACK[:-200]


def run_changing(label, form, timeout, partial_ok=False):
    """Cizimi degistiren bir istegi geri alma isaretiyle calistirir.
    Hata olursa yaptigi her seyi geri alir. Basarili olursa undo yigitina ekler."""
    mark = uuid.uuid4().hex
    payload = exchange(form, timeout, mark=mark)
    if not payload.get("ok"):
        if payload.get("marked") and not NO_TRIGGER:
            rollback()
            raise BridgeError("AutoCAD hatasi: %s (bu cagrinin yaptigi degisiklikler geri alindi)"
                              % payload.get("error"))
        raise BridgeError("AutoCAD hatasi: %s" % payload.get("error"))
    if payload.get("marked"):
        push_undo(mark, label)
    return payload.get("result")


def run_batch(args):
    ops = args.get("operations") or []
    atomic = bool(args.get("atomic"))
    forms = []
    for i, op in enumerate(ops, 1):
        try:
            check_args(TOOL_MAP["batch"]["inputSchema"]["properties"]["operations"]["items"], op, "alan")
        except ValueError as e:
            raise ValueError("%d. adim gecersiz: %s" % (i, e))
        name = op["tool"]
        if name in NO_BATCH:
            raise ValueError("%d. adim: %s toplu islemde kullanilamaz" % (i, name))
        if READ_ONLY and is_mutating(name, op.get("arguments") or {}):
            raise ValueError("%d. adim: %s salt okunur modda kullanilamaz" % (i, name))
        try:
            forms.append(build_form(name, op.get("arguments")))
        except (KeyError, ValueError, TypeError, BridgeError) as e:
            raise ValueError("%d. adim (%s) gecersiz: %s" % (i, name, e))
    if args.get("dry_run"):
        out = [{"step": i, "tool": op.get("tool"), "lisp": f}
               for i, (op, f) in enumerate(zip(ops, forms), 1)]
        return [{"type": "text", "text": json.dumps(
            {"dry_run": True, "valid": True, "steps": out}, ensure_ascii=False, indent=2)}]
    if atomic:
        form = "(mcp:batch-atomic (list\n" + "\n".join("(quote %s)" % f for f in forms) + "))"
    else:
        form = "(mcp:arr (list\n" + "\n".join("(mcp:try (quote %s))" % f for f in forms) + "))"
    timeout = TOOL_MAP["batch"]["_timeout"]
    label = "batch: " + ", ".join(op.get("tool") or "?" for op in ops)[:200]
    mark = uuid.uuid4().hex
    if is_mutating("batch", args):
        payload = exchange(form, timeout, mark=mark)
    else:
        payload = exchange(form, timeout)
    if not payload.get("ok"):
        if payload.get("marked") and not NO_TRIGGER:
            rollback()
        raise BridgeError("AutoCAD hatasi: %s" % payload.get("error"))
    results = payload.get("result") or []
    out = [{"step": i, "tool": op.get("tool"), **r} for i, (op, r) in enumerate(zip(ops, results), 1)]
    failed = any(not r.get("ok") for r in results)
    summary = {"steps": out}
    if atomic and failed:
        if payload.get("marked") and not NO_TRIGGER:
            rollback()
        summary["rolled_back"] = True
        summary["note"] = "Bir adim basarisiz oldu; atomic=true oldugu icin tum degisiklikler geri alindi."
    elif payload.get("marked"):
        push_undo(mark, label)
    return [{"type": "text", "text": json.dumps(summary if atomic else out,
                                                ensure_ascii=False, indent=2)}]


MODEL = {"m": None}


def _need_model():
    m = MODEL["m"]
    if m is None:
        raise BridgeError("Bellekte cizim modeli yok. Once snapshot_drawing (acik cizim) veya "
                          "load_dxf (DXF dosyasi) cagirin.")
    return m


def _text(obj):
    return [{"type": "text", "text": json.dumps(obj, ensure_ascii=False, indent=2)}]


def run_snapshot(args):
    path = BRIDGE_DIR / "snapshot.ndjson"
    res = send_to_acad(call("mcp:snapshot", lisp_str(str(path)),
                            lisp(args.get("include_blocks", True))),
                       TOOL_MAP["snapshot_drawing"]["_timeout"])
    m = drawing_model.load_snapshot(str(path))
    MODEL["m"] = m
    return _text({"loaded": m.info(), "file": res.get("path") if isinstance(res, dict) else str(path)})


def run_load_dxf(args):
    path = os.path.expanduser(str(args["path"]))
    if not os.path.isfile(path):
        raise BridgeError("Dosya bulunamadi: %s" % path)
    if path.lower().endswith(".dwg"):
        raise BridgeError("DWG dogrudan okunamaz. AutoCAD'de SAVEAS ile DXF kaydedin ya da cizim "
                          "aciksa snapshot_drawing kullanin.")
    m = drawing_model.load_dxf(path)
    MODEL["m"] = m
    return _text({"loaded": m.info()})


def _select(m, a):
    return list(m.select(type=a.get("type"), layer=a.get("layer"), block=a.get("block"),
                         text=a.get("text"), window=a.get("window"),
                         window_mode=a.get("window_mode", "intersects"), space=a.get("space"),
                         definition=a.get("definition"), closed=a.get("closed")))


def run_snapshot_query(args):
    m = _need_model()
    ents = _select(m, args)
    off, lim = int(args.get("offset", 0)), int(args.get("limit", 200))
    um = m.unit_m
    return _text({"model": m.info(), "total": len(ents), "offset": off,
                  "returned": len(ents[off:off + lim]),
                  "entities": [e.summary(um, raw=bool(args.get("raw"))) for e in ents[off:off + lim]]})


def run_snapshot_summary(args):
    m = _need_model()
    ents = _select(m, args)
    groups = m.summarize(ents, args.get("group_by") or "layer")
    out = {"model": m.info(), "total": len(ents), "groups": groups}
    if args.get("include_layers"):
        out["layers"] = m.layers
    return _text(out)


def run_undo(args):
    steps = int(args.get("steps", 1))
    if steps < 1:
        raise ValueError("steps en az 1 olmali")
    if not UNDO_STACK:
        raise BridgeError("Geri alinacak bir MCP islemi yok (bu sunucu oturumunda cizim degistirilmedi).")
    # Bu cizimdeki isaretler, en yenisi basta: [{id, manual}]. manual = o isaretten sonra elle
    # degisiklik yapilmis. (Salt okunur istek; isaret koymaz.)
    payload = exchange("(mcp:undo-check 200)")
    if not payload.get("ok"):
        raise BridgeError("AutoCAD hatasi: %s" % payload.get("error"))
    dwg, marks = payload.get("dwg"), payload.get("result") or []
    own = {e["id"]: e["label"] for e in UNDO_STACK}
    avail = next((i for i, m in enumerate(marks) if m["id"] not in own), len(marks))
    if avail < steps:
        if avail < len(marks):
            raise BridgeError("Bu cizimdeki daha yeni islemi baska bir oturum yapti; once orada geri alinmali. "
                              "Bu oturumdan geri alinabilecek islem: %d." % avail)
        raise BridgeError("Bu cizimde (%s) geri alinabilecek %d MCP islemi var, %d istendi. Cizim yeniden "
                          "acildiysa ya da islem elle geri alindiysa isaretler silinmistir." % (dwg, avail, steps))
    if any(m["manual"] for m in marks[:steps]) and not args.get("discard_manual"):
        raise BridgeError("Bu islemden sonra cizimde elle degisiklik yapilmis; geri alinirsa onlar da silinir. "
                          "Hicbir sey geri alinmadi. Kullanici onaylarsa discard_manual=true ile tekrarlayin.")
    if not NO_TRIGGER:
        time.sleep(0.4)
        trigger_acad(["_.UNDO", "_B"] * steps)
        time.sleep(0.3)
    ids = [m["id"] for m in marks[:steps]]
    UNDO_STACK[:] = [e for e in UNDO_STACK if e["id"] not in ids]
    return [{"type": "text", "text": json.dumps(
        {"undone": [own[i] for i in ids], "drawing": dwg,
         "remaining": avail - steps}, ensure_ascii=False, indent=2)}]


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
    if name in OFFLINE_TOOLS:
        return _run_tool(name, args)
    with bridge_lock():
        return _run_tool(name, args)


def _run_tool(name, args):
    args = args or {}
    if name not in TOOL_MAP:
        if READ_ONLY:
            raise BridgeError("%s araci salt okunur modda (ACAD_MCP_READ_ONLY=1) kapali." % name)
        raise BridgeError("Bilinmeyen arac: %s" % name)
    check_args(TOOL_MAP[name]["inputSchema"], args)
    if name == "batch":
        return run_batch(args)
    if name == "capture_view":
        return capture_view(args)
    if name == "undo":
        return run_undo(args)
    if name == "snapshot_drawing":
        return run_snapshot(args)
    if name == "load_dxf":
        return run_load_dxf(args)
    if name == "snapshot_query":
        return run_snapshot_query(args)
    if name == "snapshot_summary":
        return run_snapshot_summary(args)
    t = TOOL_MAP[name]
    form = build_form(name, args)
    if is_mutating(name, args):
        result = run_changing(name, form, t["_timeout"])
    else:
        result = send_to_acad(form, t["_timeout"])
    return [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}]


# --------------------------------------------------------------------------
# MCP kaynaklari ve hazir komutlar (prompts)
# --------------------------------------------------------------------------

RESOURCES = [
    {"uri": "acad://drawing/info", "name": "drawing-info", "title": "Acik cizim bilgileri",
     "description": "Dosya adi, birimler, sinirlar, nesne ve katman sayilari",
     "mimeType": "application/json", "_form": "(mcp:info)"},
    {"uri": "acad://drawing/layers", "name": "layers", "title": "Katmanlar",
     "description": "Tum katmanlar; renk, cizgi tipi, acik/donuk/kilitli",
     "mimeType": "application/json", "_form": "(mcp:layers)"},
    {"uri": "acad://drawing/blocks", "name": "blocks", "title": "Bloklar",
     "description": "Isimli bloklar, oznitelik durumu ve kullanim sayisi",
     "mimeType": "application/json", "_form": "(mcp:blocks nil)"},
]

PROMPTS = [
    {"name": "metraj", "title": "Metraj cikar",
     "description": "Cizimdeki nesnelerden uzunluk, alan ve adet metraji cikarir.",
     "arguments": [{"name": "kapsam", "description": "Katman adi/deseni veya alan tarifi (bos: tum cizim)",
                    "required": False}],
     "_text": ("AutoCAD'deki acik cizimden metraj cikar{kapsam}. Once get_drawing_info ile birimi ogren, "
               "list_layers ve list_entities ile ilgili nesneleri bul. Kapali nesnelerin alanini "
               "measure_area ile olc, bloklari ada gore say, cizgi/polyline uzunluklarini topla. "
               "Sonucu kalem, birim, miktar sutunlu bir tablo olarak ver; varsayimlarini belirt. "
               "Cizimi degistirme.")},
    {"name": "cizim_kontrolu", "title": "Cizim kalite kontrolu",
     "description": "Katman duzeni, 0 katmanindaki nesneler, bos katmanlar gibi sorunlari raporlar.",
     "arguments": [],
     "_text": ("AutoCAD'deki acik cizimi kalite acisindan kontrol et: 0 katmanindaki nesneler, hic "
               "kullanilmayan katmanlar, Defpoints'teki gorunur nesneler, kapanmamis olmasi gereken "
               "polylinelar, cakisik kopya nesneler ve tutarsiz yazi yukseklikleri. Yalnizca okuma "
               "araclari kullan; bulgulari handle ve konum vererek oncelik sirasiyla listele.")},
    {"name": "oda_alanlari", "title": "Oda alanlari",
     "description": "Plandaki odalarin adlarini ve alanlarini cikarir.",
     "arguments": [{"name": "plan", "description": "Hangi plan (or. zemin kat 1/50)", "required": False}],
     "_text": ("AutoCAD'deki acik cizimde{plan} odalarin adlarini ve alanlarini cikar. Oda adi ve alan "
               "yazilarini list_entities ile oku; alan yazisi yoksa kapali sinirlari measure_area ile "
               "olc. Odalari alan buyuklugune gore tablo halinde ver ve toplami yaz. Cizimi degistirme.")},
]


def read_resource(uri):
    r = next((r for r in RESOURCES if r["uri"] == uri), None)
    if r is None:
        raise BridgeError("Bilinmeyen kaynak: %s" % uri)
    with bridge_lock():
        data = send_to_acad(r["_form"])
    return {"contents": [{"uri": uri, "mimeType": r["mimeType"],
                          "text": json.dumps(data, ensure_ascii=False, indent=2)}]}


def get_prompt(name, args):
    p = next((p for p in PROMPTS if p["name"] == name), None)
    if p is None:
        raise BridgeError("Bilinmeyen hazir komut: %s" % name)
    args = args or {}
    fill = {a["name"]: (" (%s)" % args[a["name"]] if args.get(a["name"]) else "")
            for a in p["arguments"]}
    return {"description": p["description"],
            "messages": [{"role": "user", "content": {"type": "text", "text": p["_text"].format(**fill)}}]}


def public(items):
    return [{k: v for k, v in it.items() if not k.startswith("_")} for it in items]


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
            "capabilities": {"tools": {"listChanged": False},
                             "resources": {"listChanged": False, "subscribe": False},
                             "prompts": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": (
                "AutoCAD for Mac'e acad-mcp.lsp koprusu ile baglanir. Koordinatlar cizim "
                "birimindedir (get_drawing_info -> units). Olusturma araclari nesne handle'i "
                "doner; duzenleme araclari bu handle'lari kullanir. Her cagri AutoCAD'i one "
                "getirir; mumkunse islemleri batch ile az sayida cagriya toplayin. Cizimi degistiren "
                "her cagri geri alinabilir (undo)." + (" SALT OKUNUR MOD: cizim degistirilemez."
                                                     if READ_ONLY else "")),
        })
    elif method == "tools/list":
        reply(msg_id, {"tools": public(TOOL_MAP.values())})
    elif method == "tools/call":
        name = params.get("name")
        _progress["token"] = (params.get("_meta") or {}).get("progressToken")
        try:
            content = run_tool(name, params.get("arguments"))
            reply(msg_id, {"content": content, "isError": False})
        except (BridgeError, ValueError, KeyError, TypeError) as e:
            msg_txt = str(e) if not isinstance(e, KeyError) else "Eksik parametre: %s" % e
            reply(msg_id, {"content": [{"type": "text", "text": msg_txt}], "isError": True})
        finally:
            _progress["token"] = None
    elif method == "resources/list":
        reply(msg_id, {"resources": public(RESOURCES)})
    elif method == "resources/templates/list":
        reply(msg_id, {"resourceTemplates": []})
    elif method == "resources/read":
        try:
            reply(msg_id, read_resource(params.get("uri")))
        except BridgeError as e:
            reply(msg_id, error={"code": -32002, "message": str(e)})
    elif method == "prompts/list":
        reply(msg_id, {"prompts": public(PROMPTS)})
    elif method == "prompts/get":
        try:
            reply(msg_id, get_prompt(params.get("name"), params.get("arguments")))
        except BridgeError as e:
            reply(msg_id, error={"code": -32602, "message": str(e)})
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
