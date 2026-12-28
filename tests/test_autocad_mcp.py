"""AutoCAD gerektirmeyen testler:  python3 -m unittest discover -s tests

FakeAcad, acad-mcp.lsp'nin yanit bicimini ve geri alma isaretlerini taklit eder.
"""
import importlib.util
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import drawing_model  # noqa: E402


class FakeAcad:
    """Isaret yigini: en yenisi sonda. Her isaret {id, work}; work = o isaretten sonra yapilanlar."""

    def __init__(self, folder):
        self.dir = Path(folder)
        (self.dir / "status.txt").write_text("loaded test")
        self.marks, self.log, self.fail_next = [], [], False
        self.lock = threading.Lock()
        self.error = "deneme hatasi"

    def trigger(self, lines=("MCPRUN",)):
        with self.lock:
            lines = list(lines)
            if lines[0] == "MCPRUN":
                for f in sorted(self.dir.glob("req-*.lsp")):
                    self.process(f)
            else:
                for _ in range(lines.count("_B")):
                    self.marks.pop()
        return None

    def user_edit(self):
        self.marks[-1]["work"].append("elle")

    def process(self, f):
        form = f.read_text(encoding="utf-8")
        f.unlink()
        self.log.append(form)
        ok, result, marked = True, None, False
        m = re.match(r'\(progn \(mcp:mark(?: "([^"]*)")?\)', form)
        if m:
            marked = True
            gap = bool(self.marks and "elle" in self.marks[-1]["work"])
            self.marks.append({"id": m.group(1), "work": ["mcp"], "gap": gap})
        c = re.match(r"\(mcp:undo-check (\d+)\)", form)
        if c:
            out = []
            newer = None
            for e in reversed(self.marks):
                dirty = ("elle" in e["work"]) if newer is None else newer["gap"]
                out.append({"id": e["id"], "manual": dirty})
                newer = e
            result = out[:int(c.group(1))]
        if self.fail_next:
            ok, self.fail_next = False, False
        payload = {"ok": ok, "result": result, "dwg": "d.dwg", "sid": "1", "marked": marked}
        if not ok:
            payload["error"] = self.error
        out = self.dir / f.name.replace("req-", "res-").replace(".lsp", ".json")
        tmp = out.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload))
        os.replace(tmp, out)


def load_server(acad):
    """Ayni kopru klasorunu kullanan bagimsiz bir sunucu oturumu."""
    os.environ["ACAD_MCP_DIR"] = str(acad.dir)
    os.environ["ACAD_MCP_TIMEOUT"] = "5"
    spec = importlib.util.spec_from_file_location("srv", ROOT / "autocad_mcp_server.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.trigger_acad = acad.trigger
    m.time = type("T", (), {"time": staticmethod(time.time), "sleep": staticmethod(lambda s: None),
                            "strftime": time.strftime})
    return m


LINE = {"start": [0, 0], "end": [1, 1]}


class ServerCase(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name)
        self.acad = FakeAcad(t.name)
        self.a = load_server(self.acad)

    def fails(self, regex, server, name, args):
        with self.assertRaisesRegex(Exception, regex):
            server.run_tool(name, args)


class Undo(ServerCase):
    def test_undoes_own_last_change(self):
        self.a.run_tool("draw_line", LINE)
        self.a.run_tool("undo", {})
        self.assertEqual(self.acad.marks, [])

    def test_refuses_when_another_session_changed_the_drawing_later(self):
        b = load_server(self.acad)
        self.a.run_tool("draw_line", LINE)
        b.run_tool("draw_circle", {"center": [5, 5], "radius": 1})
        self.fails("baska bir oturum", self.a, "undo", {})
        self.assertEqual(len(self.acad.marks), 2)

    def test_works_again_after_the_other_session_undid_its_change(self):
        b = load_server(self.acad)
        self.a.run_tool("draw_line", LINE)
        b.run_tool("draw_circle", {"center": [5, 5], "radius": 1})
        b.run_tool("undo", {})
        self.a.run_tool("undo", {})
        self.assertEqual(self.acad.marks, [])

    def test_refuses_when_user_edited_by_hand_afterwards(self):
        self.a.run_tool("draw_line", LINE)
        self.acad.user_edit()
        self.fails("elle", self.a, "undo", {})
        self.assertEqual(len(self.acad.marks), 1)

    def test_discard_manual_undoes_despite_hand_edits(self):
        self.a.run_tool("draw_line", LINE)
        self.acad.user_edit()
        self.a.run_tool("undo", {"discard_manual": True})
        self.assertEqual(self.acad.marks, [])

    def test_two_steps_refused_when_hand_edit_lies_between(self):
        self.a.run_tool("draw_line", LINE)
        self.acad.user_edit()
        self.a.run_tool("draw_line", LINE)
        self.fails("elle", self.a, "undo", {"steps": 2})
        self.assertEqual(len(self.acad.marks), 2)
        self.a.run_tool("undo", {"steps": 1})
        self.assertEqual(len(self.acad.marks), 1)

    def test_failed_change_is_rolled_back(self):
        self.acad.fail_next = True
        self.fails("geri alindi", self.a, "draw_line", LINE)
        self.assertEqual(self.acad.marks, [])

    def test_outdated_lisp_is_explained(self):
        self.acad.fail_next, self.acad.error = True, "too many arguments"
        self.fails("yeniden yukleyin", self.a, "draw_line", LINE)

    def test_request_waits_while_another_session_holds_the_bridge(self):
        b = load_server(self.acad)
        done = []
        with self.a.bridge_lock():
            t = threading.Thread(target=lambda: done.append(b.run_tool("draw_line", LINE)))
            t.start()
            t.join(0.3)
            self.assertEqual((done, self.acad.log), ([], []))
        t.join(5)
        self.assertEqual(len(done), 1)


class Save(ServerCase):
    def test_refuses_to_overwrite_existing_file(self):
        f = self.tmp / "var.dwg"
        f.write_text("onemli")
        self.fails("zaten var", self.a, "save_drawing", {"path": str(f)})
        self.assertEqual(self.acad.log, [])

    def test_refuses_when_extension_is_left_out(self):
        (self.tmp / "var.dwg").write_text("onemli")
        self.fails("zaten var", self.a, "save_drawing", {"path": str(self.tmp / "var")})

    def test_refuses_inside_batch(self):
        f = self.tmp / "var.dwg"
        f.write_text("onemli")
        self.fails("zaten var", self.a, "batch",
                   {"operations": [{"tool": "save_drawing", "arguments": {"path": str(f)}}]})

    def test_overwrite_true_allows_it(self):
        f = self.tmp / "var.dwg"
        f.write_text("onemli")
        self.a.run_tool("save_drawing", {"path": str(f), "overwrite": True})
        self.assertIn('(mcp:save "%s" T)' % f, self.acad.log[-1])

    def test_relative_path_is_refused(self):
        self.fails("tam yol", self.a, "save_drawing", {"path": "yeni.dwg"})

    def test_new_file_and_plain_save_still_work(self):
        self.a.run_tool("save_drawing", {"path": str(self.tmp / "yeni.dwg")})
        self.a.run_tool("save_drawing", {})
        self.assertIn("(mcp:save nil nil)", self.acad.log[-1])


class Arguments(ServerCase):
    def test_unknown_argument_is_an_error(self):
        self.fails("layr", self.a, "draw_line", dict(LINE, layr="DUVAR"))
        self.assertEqual(self.acad.log, [])

    def test_unknown_argument_inside_batch_is_an_error(self):
        self.fails("1. adim.*layr", self.a, "batch",
                   {"operations": [{"tool": "draw_line", "arguments": dict(LINE, layr="X")}]})

    def test_misspelled_batch_operation_key_is_an_error(self):
        self.fails("args", self.a, "batch", {"operations": [{"tool": "zoom_extents", "args": {}}]})

    def test_missing_argument_is_named(self):
        self.fails("end", self.a, "draw_line", {"start": [0, 0]})

    def test_batch_without_operations_is_an_error(self):
        self.fails("operations", self.a, "batch", {})


def ent(*codes):
    return drawing_model.Entity([list(c) for c in codes])


class Geometry(unittest.TestCase):
    """Beklenen degerler DXF'in 'arbitrary axis' kuralindan elle hesaplandi."""

    def near(self, got, want):
        self.assertEqual(len(got), len(want))
        for g, w in zip(got, want):
            self.assertAlmostEqual(g, w, places=6)

    def test_mirrored_circle(self):
        e = ent((0, "CIRCLE"), (10, -100.0, 50.0, 0.0), (40, 5.0), (210, 0.0, 0.0, -1.0))
        self.near(e.bbox, [95, 45, 105, 55])
        self.near(e.point, [100, 50])

    def test_mirrored_arc_quarter(self):
        # OCS'de 0-90 derece, aynada 90-180 derece
        e = ent((0, "ARC"), (10, -100.0, 0.0, 0.0), (40, 10.0), (50, 0.0), (51, 90.0),
                (210, 0.0, 0.0, -1.0))
        self.near(e.bbox, [90, 0, 100, 10])
        self.near([e.extra["start_angle"], e.extra["end_angle"]], [90, 180])

    def test_mirrored_lwpolyline_text_and_insert(self):
        p = ent((0, "LWPOLYLINE"), (70, 1), (10, -10.0, 0.0), (10, -20.0, 0.0), (10, -20.0, 5.0),
                (210, 0.0, 0.0, -1.0))
        self.near(p.bbox, [10, 0, 20, 5])
        self.near([p.area], [25])
        for t in ("TEXT", "INSERT"):
            self.near(ent((0, t), (2, "B"), (1, "x"), (10, -7.0, 3.0, 0.0),
                          (210, 0.0, 0.0, -1.0)).point, [7, 3])

    def test_mirrored_old_style_polyline(self):
        m = drawing_model.DrawingModel("dxf", {})
        out = m._attach([ent((0, "POLYLINE"), (70, 0), (210, 0.0, 0.0, -1.0)),
                         ent((0, "VERTEX"), (10, -1.0, 2.0, 0.0)),
                         ent((0, "VERTEX"), (10, -4.0, 2.0, 0.0)), ent((0, "SEQEND"))])
        self.near(out[0].bbox, [1, 2, 4, 2])

    def test_line_is_world_coordinates_even_with_normal(self):
        e = ent((0, "LINE"), (10, 1.0, 2.0, 0.0), (11, 3.0, 4.0, 0.0), (210, 0.0, 0.0, -1.0))
        self.near(e.bbox, [1, 2, 3, 4])

    def test_unmirrored_objects_unchanged(self):
        e = ent((0, "CIRCLE"), (10, 100.0, 50.0, 0.0), (40, 5.0), (210, 0.0, 0.0, 1.0))
        self.near(e.bbox, [95, 45, 105, 55])

    def test_polyline_arc_bulge_is_inside_bbox(self):
        # iki yarim daireden olusan, cap 10 tam daire
        e = ent((0, "LWPOLYLINE"), (70, 1), (10, 0.0, 0.0), (42, 1.0), (10, 10.0, 0.0), (42, 1.0))
        self.near(e.bbox, [0, -5, 10, 5])
        self.near([e.area], [math.pi * 25])


if __name__ == "__main__":
    unittest.main()
