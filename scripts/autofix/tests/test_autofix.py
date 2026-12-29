import hashlib
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path

import vpk

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import vpk_fix

SCRIPT = HERE / "autofix.py"
WEBM_HEAD = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\xf7\x81\x01\x42\xf2\x81\x04\x42\xf3\x81\x08\x42\x82\x84webm"


def make_webm(seed, size=6000):
    body = hashlib.sha256(seed.encode()).digest() * (size // 32)
    return WEBM_HEAD + body


def make_vpk(workdir, files, name="pak01_dir.vpk"):
    src = Path(workdir) / ("src-" + name)
    shutil.rmtree(src, ignore_errors=True)
    for rel, data in files.items():
        target = src / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    out = Path(workdir) / name
    vpk.new(str(src)).save(str(out))
    return out


def make_zip(path, entries):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def to_broken_v2(vpk_bytes, self_hashes=0):
    sig, version, tree_len, data_len = struct.unpack_from("<4I", vpk_bytes, 0)
    assert version == 2
    tree = vpk_bytes[28 : 28 + tree_len]
    data = vpk_bytes[28 + tree_len : 28 + tree_len + data_len]
    return struct.pack("<7I", 0x55AA1234, 2, tree_len, data_len, 0, self_hashes, 0) + tree + data


def handmade_v2(entries):
    tree = bytearray()
    blob = bytearray()
    by_ext = {}
    for path, body, crc in entries:
        folder, _, filename = path.rpartition("/")
        name, _, ext = filename.rpartition(".")
        by_ext.setdefault(ext, {}).setdefault(folder, []).append((name, body, crc))
    for ext, folders in by_ext.items():
        tree += ext.encode() + b"\0"
        for folder, items in folders.items():
            tree += folder.encode() + b"\0"
            for name, body, crc in items:
                tree += name.encode() + b"\0" + struct.pack("<IHHIIH", crc, 0, 0x7FFF, len(blob), len(body), 0xFFFF)
                blob += body
            tree += b"\0"
        tree += b"\0"
    tree += b"\0"
    return struct.pack("<7I", 0x55AA1234, 2, len(tree), len(blob), 0, 0, 0) + bytes(tree) + bytes(blob)


def vpk_rejects(path):
    try:
        vpk.open(str(path))
    except AssertionError:
        return True
    return False


class Env:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="autofix-test-"))
        self.data = self.tmp / "data"
        self.out = self.tmp / "out"
        self.template = self.tmp / "template"
        (self.template / "panorama/layout").mkdir(parents=True)
        (self.template / "panorama/styles").mkdir(parents=True)
        (self.template / "panorama/layout/page.vxml_c").write_bytes(b"layout-v1")
        (self.template / "panorama/styles/page.vcss_c").write_bytes(b"styles-v1")
        (self.template / ".gitkeep").write_bytes(b"")
        self.data.mkdir()

    def submission(self, sub_id, zips, category="backgrounds", styles=False):
        folder = self.data / "pending" / sub_id
        folder.mkdir(parents=True)
        for name, entries in zips.items():
            make_zip(folder / name, entries)
        names = list(zips)
        meta = {"category": category, "zip": {"path": "pending/%s/%s" % (sub_id, names[0])}}
        if styles:
            meta["styles"] = [{"zip": {"path": "pending/%s/%s" % (sub_id, n)}} for n in names]
        (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

    def run(self, *extra, check=False, template=None):
        cmd = [sys.executable, str(SCRIPT), "--data-dir", str(self.data), "--template", str(template or self.template)]
        if check:
            cmd += ["--check"]
        else:
            cmd += ["--out-dir", str(self.out)]
        cmd += list(extra)
        return subprocess.run(cmd, capture_output=True, text=True)

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


def raw_zip(env, webm_name="videos/some_clip.webm", extra=None, seed="a"):
    files = {webm_name: make_webm(seed), "panorama/layout/page.vxml_c": b"author-script", "junk.txt": b"x"}
    files.update(extra or {})
    built = make_vpk(env.tmp, files)
    return {"pak01_dir.vpk": built.read_bytes(), "readme.txt": b"hello"}


class BackgroundTests(unittest.TestCase):
    def setUp(self):
        self.env = Env()

    def tearDown(self):
        self.env.cleanup()

    def read_out_vpk(self, rel):
        zpath = self.env.out / rel
        with zipfile.ZipFile(zpath) as zf:
            names = zf.namelist()
            tmp = self.env.tmp / "readback"
            tmp.mkdir(exist_ok=True)
            zf.extract("pak01_dir.vpk", tmp)
            pak = vpk.open(str(tmp / "pak01_dir.vpk"))
            return names, sorted(pak), pak

    def read_vpk_file(self, pak, path):
        handle = pak.get_file(path)
        try:
            return handle.read()
        finally:
            handle.close()

    def test_converts_wrong_name_and_drops_author_files(self):
        self.env.submission("s1", {"Cool Bg.zip": raw_zip(self.env)})
        res = self.env.run()
        self.assertEqual(res.returncode, 0, res.stderr)
        names, tree, pak = self.read_out_vpk("pending/s1/Cool Bg.zip")
        self.assertEqual(tree, ["dota2pornfx/d2pfx_bg.webm", "panorama/layout/page.vxml_c", "panorama/styles/page.vcss_c"])
        self.assertIn("readme.txt", names)
        self.assertEqual(self.read_vpk_file(pak, "panorama/layout/page.vxml_c"), b"layout-v1")
        self.assertEqual(self.read_vpk_file(pak, "dota2pornfx/d2pfx_bg.webm"), make_webm("a"))
        self.assertFalse((self.env.out / "pending/s1/AUTOFIX_FAILED.txt").exists())
        self.assertEqual((self.env.out / "processed.txt").read_text().split(), ["s1"])

    def test_canonical_is_left_alone_and_conversion_is_idempotent(self):
        self.env.submission("s1", {"Bg.zip": raw_zip(self.env)})
        self.assertEqual(self.env.run().returncode, 0)
        converted = (self.env.out / "pending/s1/Bg.zip").read_bytes()
        shutil.rmtree(self.env.data / "pending")
        shutil.rmtree(self.env.out)
        (self.env.data / "pending/s2").mkdir(parents=True)
        (self.env.data / "pending/s2/Bg.zip").write_bytes(converted)
        (self.env.data / "pending/s2/meta.json").write_text(json.dumps({"category": "backgrounds", "zip": {"path": "pending/s2/Bg.zip"}}))
        res = self.env.run()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("already in the project format", res.stdout)
        self.assertFalse((self.env.out / "pending").exists())
        self.assertEqual((self.env.out / "processed.txt").read_text().split(), ["s2"])

    def test_outdated_template_files_are_refreshed(self):
        self.env.submission("s1", {"Bg.zip": raw_zip(self.env)})
        self.assertEqual(self.env.run().returncode, 0)
        converted = (self.env.out / "pending/s1/Bg.zip").read_bytes()
        shutil.rmtree(self.env.data / "pending")
        shutil.rmtree(self.env.out)
        (self.env.data / "pending/s2").mkdir(parents=True)
        (self.env.data / "pending/s2/Bg.zip").write_bytes(converted)
        (self.env.data / "pending/s2/meta.json").write_text(json.dumps({"category": "backgrounds", "zip": {"path": "pending/s2/Bg.zip"}}))
        (self.env.template / "panorama/layout/page.vxml_c").write_bytes(b"layout-v2")
        res = self.env.run()
        self.assertEqual(res.returncode, 0, res.stderr)
        _, _, pak = self.read_out_vpk("pending/s2/Bg.zip")
        self.assertEqual(self.read_vpk_file(pak, "panorama/layout/page.vxml_c"), b"layout-v2")

    def test_other_categories_are_ignored(self):
        self.env.submission("s1", {"X.zip": raw_zip(self.env)}, category="terrains")
        res = self.env.run()
        self.assertEqual(res.returncode, 0)
        self.assertFalse((self.env.out / "pending").exists())

    def test_failures_write_a_marker_and_no_zip(self):
        cases = {
            "nowebm": {"a.txt": b"x"},
            "twowebm": {"a.webm": make_webm("1"), "b.webm": make_webm("2")},
            "fakewebm": {"a.webm": b"not a video at all" * 20},
        }
        for sub_id, files in cases.items():
            built = make_vpk(self.env.tmp, files, name=sub_id + ".vpk")
            self.env.submission(sub_id, {"Bg.zip": {"pak01_dir.vpk": built.read_bytes()}})
        res = self.env.run()
        self.assertEqual(res.returncode, 0, res.stderr)
        for sub_id in cases:
            marker = self.env.out / "pending" / sub_id / "AUTOFIX_FAILED.txt"
            self.assertTrue(marker.exists(), sub_id)
            self.assertEqual(len(marker.read_text().strip().splitlines()), 1)
            self.assertFalse((self.env.out / "pending" / sub_id / "Bg.zip").exists())

    def test_no_vpk_and_bad_zip(self):
        self.env.submission("novpk", {"Bg.zip": {"readme.txt": b"x"}})
        folder = self.env.data / "pending/badzip"
        folder.mkdir(parents=True)
        (folder / "Bg.zip").write_bytes(b"this is not a zip")
        (folder / "meta.json").write_text(json.dumps({"category": "backgrounds", "zip": {"path": "pending/badzip/Bg.zip"}}))
        self.env.run()
        self.assertTrue((self.env.out / "pending/novpk/AUTOFIX_FAILED.txt").exists())
        self.assertTrue((self.env.out / "pending/badzip/AUTOFIX_FAILED.txt").exists())

    def test_path_traversal_in_zip_is_rejected(self):
        entries = raw_zip(self.env)
        entries["../evil.txt"] = b"x"
        self.env.submission("evil", {"Bg.zip": entries})
        self.env.run()
        self.assertTrue((self.env.out / "pending/evil/AUTOFIX_FAILED.txt").exists())
        self.assertFalse((self.env.tmp / "evil.txt").exists())

    def test_styles_all_or_nothing(self):
        good = raw_zip(self.env, seed="g")
        bad = {"pak01_dir.vpk": make_vpk(self.env.tmp, {"a.txt": b"x"}, name="bad.vpk").read_bytes()}
        self.env.submission("st", {"One.zip": good, "Two.zip": bad}, styles=True)
        self.env.run()
        self.assertTrue((self.env.out / "pending/st/AUTOFIX_FAILED.txt").exists())
        self.assertFalse((self.env.out / "pending/st/One.zip").exists())

    def test_styles_both_converted(self):
        self.env.submission("st", {"One.zip": raw_zip(self.env, seed="1"), "Two.zip": raw_zip(self.env, seed="2")}, styles=True)
        res = self.env.run()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((self.env.out / "pending/st/One.zip").exists())
        self.assertTrue((self.env.out / "pending/st/Two.zip").exists())

    def test_empty_template_fails_every_submission(self):
        self.env.submission("s1", {"Bg.zip": raw_zip(self.env)})
        empty = self.env.tmp / "empty"
        empty.mkdir()
        (empty / ".gitkeep").write_bytes(b"")
        self.env.run(template=empty)
        text = (self.env.out / "pending/s1/AUTOFIX_FAILED.txt").read_text()
        self.assertIn("template is empty", text)

    def test_check_mode_reports_and_writes_nothing(self):
        self.env.submission("s1", {"Bg.zip": raw_zip(self.env)})
        report = self.env.tmp / "note.md"
        res = self.env.run("--report", str(report), check=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        text = report.read_text()
        self.assertIn("will be converted", text)
        self.assertIn("videos/some_clip.webm", text)
        self.assertFalse(self.env.out.exists() and any(self.env.out.iterdir()))

    def test_ids_file_limits_the_scope(self):
        self.env.submission("s1", {"Bg.zip": raw_zip(self.env)})
        self.env.submission("s2", {"Bg.zip": raw_zip(self.env, seed="b")})
        ids = self.env.tmp / "ids.txt"
        ids.write_text("s2\n")
        self.env.run("--ids-file", str(ids))
        self.assertTrue((self.env.out / "pending/s2/Bg.zip").exists())
        self.assertFalse((self.env.out / "pending/s1").exists())

    def test_unsafe_meta_path_is_rejected(self):
        self.env.submission("s1", {"Bg.zip": raw_zip(self.env)})
        meta = self.env.data / "pending/s1/meta.json"
        meta.write_text(json.dumps({"category": "backgrounds", "zip": {"path": "pending/other/../s1/Bg.zip"}}))
        self.env.run()
        self.assertTrue((self.env.out / "pending/s1/AUTOFIX_FAILED.txt").exists())


class VpkRepairTests(unittest.TestCase):
    def setUp(self):
        self.env = Env()

    def tearDown(self):
        self.env.cleanup()

    def broken_zip(self, files, name="pak01_dir.vpk", self_hashes=0):
        built = make_vpk(self.env.tmp, files, name=name)
        return {name: to_broken_v2(built.read_bytes(), self_hashes), "readme.txt": b"hello"}

    def unzip_vpk(self, rel, name="pak01_dir.vpk"):
        folder = self.env.tmp / "readback"
        folder.mkdir(exist_ok=True)
        with zipfile.ZipFile(self.env.out / rel) as zf:
            zf.extract(name, folder)
        return folder / name

    def test_reader_really_rejects_the_broken_file(self):
        broken = self.broken_zip({"sounds/a.vsnd_c": b"x" * 100})
        path = self.env.tmp / "broken.vpk"
        path.write_bytes(broken["pak01_dir.vpk"])
        self.assertTrue(vpk_rejects(path))

    def test_other_category_with_broken_hash_is_repacked(self):
        entries = self.broken_zip({"sounds/a.vsnd_c": b"x" * 100, "sounds/b.vsnd_c": b"y" * 50})
        self.env.submission("s1", {"Mod.zip": entries}, category="sounds")
        res = self.env.run()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse((self.env.out / "pending/s1/AUTOFIX_FAILED.txt").exists())
        fixed = self.unzip_vpk("pending/s1/Mod.zip")
        pak = vpk.open(str(fixed))
        self.assertEqual(sorted(pak), ["sounds/a.vsnd_c", "sounds/b.vsnd_c"])
        with zipfile.ZipFile(self.env.out / "pending/s1/Mod.zip") as zf:
            self.assertEqual(zf.read("readme.txt"), b"hello")
        self.assertEqual((self.env.out / "processed.txt").read_text().split(), ["s1"])

    def test_healthy_vpk_is_not_touched(self):
        built = make_vpk(self.env.tmp, {"sounds/a.vsnd_c": b"x" * 100})
        self.env.submission("s1", {"Mod.zip": {"pak01_dir.vpk": built.read_bytes()}}, category="sounds")
        res = self.env.run()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse((self.env.out / "pending/s1").exists())

    def test_valid_v2_is_not_touched(self):
        built = make_vpk(self.env.tmp, {"sounds/a.vsnd_c": b"x" * 100})
        v2 = to_broken_v2(built.read_bytes())
        status, fixed = vpk_fix.fix_bytes(bytearray(v2), "a.vpk", lambda m: None)
        self.assertEqual(status, "fixed")
        status, again = vpk_fix.fix_bytes(bytearray(fixed), "a.vpk", lambda m: None)
        self.assertEqual(status, "ok")
        self.assertIsNone(again)

    def test_too_large_to_repair_is_reported_and_blocked(self):
        entries = self.broken_zip({"sounds/a.vsnd_c": b"x" * 100})
        self.env.submission("s1", {"Mod.zip": entries}, category="sounds")
        res = subprocess.run(
            [sys.executable, str(SCRIPT), "--data-dir", str(self.env.data), "--out-dir", str(self.env.out), "--template", str(self.env.template)],
            capture_output=True,
            text=True,
            env=dict(os.environ, VPK_REPAIR_MAX_MB="0"),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        marker = (self.env.out / "pending/s1/AUTOFIX_FAILED.txt").read_text()
        self.assertIn("larger than 0 MB", marker)
        self.assertIn("vpk_fix.py", marker)
        self.assertFalse((self.env.out / "pending/s1/Mod.zip").exists())

    def test_nonstandard_sections_are_blocked(self):
        entries = self.broken_zip({"sounds/a.vsnd_c": b"x" * 100}, self_hashes=100)
        self.env.submission("s1", {"Mod.zip": entries}, category="sounds")
        self.env.run()
        text = (self.env.out / "pending/s1/AUTOFIX_FAILED.txt").read_text()
        self.assertIn("non-standard", text)

    def test_check_mode_reports_repack_and_writes_nothing(self):
        entries = self.broken_zip({"sounds/a.vsnd_c": b"x" * 100})
        self.env.submission("s1", {"Mod.zip": entries}, category="sounds")
        report = self.env.tmp / "note.md"
        res = self.env.run("--report", str(report), check=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        text = report.read_text()
        self.assertIn("will be repacked automatically", text)
        self.assertIn("vpk_fix.py", text)
        self.assertFalse(self.env.out.exists() and any(self.env.out.iterdir()))

    def test_zip_without_vpk_is_ignored_for_other_categories(self):
        self.env.submission("s1", {"Cursors.zip": {"cursor/a.cur": b"x"}}, category="cursors")
        res = self.env.run()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse((self.env.out / "pending/s1").exists())

    def test_background_with_broken_hash_is_repaired_then_converted(self):
        files = {"videos/clip.webm": make_webm("z"), "panorama/layout/page.vxml_c": b"author", "junk.txt": b"x"}
        entries = self.broken_zip(files)
        self.env.submission("bg1", {"Bg.zip": entries})
        res = self.env.run()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse((self.env.out / "pending/bg1/AUTOFIX_FAILED.txt").exists())
        pak = vpk.open(str(self.unzip_vpk("pending/bg1/Bg.zip")))
        self.assertEqual(sorted(pak), ["dota2pornfx/d2pfx_bg.webm", "panorama/layout/page.vxml_c", "panorama/styles/page.vcss_c"])

    def test_canonical_background_with_broken_hash_is_still_repaired(self):
        files = {"dota2pornfx/d2pfx_bg.webm": make_webm("c"), "panorama/layout/page.vxml_c": b"layout-v1", "panorama/styles/page.vcss_c": b"styles-v1"}
        entries = self.broken_zip(files)
        self.env.submission("bg1", {"Bg.zip": entries})
        res = self.env.run()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("hash/header problem repaired", res.stdout)
        pak = vpk.open(str(self.unzip_vpk("pending/bg1/Bg.zip")))
        self.assertEqual(sorted(pak), ["dota2pornfx/d2pfx_bg.webm", "panorama/layout/page.vxml_c", "panorama/styles/page.vcss_c"])

    def test_zeroed_resource_header_is_restored(self):
        original = struct.pack("<I", 120) + bytes(range(116))
        crc = zlib.crc32(original)
        damaged = bytes(4) + original[4:]
        raw = handmade_v2([("panorama/layout/page.vxml_c", damaged, crc), ("sounds/a.vsnd_c", b"z" * 40, zlib.crc32(b"z" * 40))])
        notes = []
        status, fixed = vpk_fix.fix_bytes(bytearray(raw), "x.vpk", notes.append)
        self.assertEqual(status, "fixed")
        self.assertTrue(any("restored header" in n for n in notes))
        probe = self.env.tmp / "restored.vpk"
        probe.write_bytes(fixed)
        pak = vpk.open(str(probe))
        handle = pak.get_file("panorama/layout/page.vxml_c")
        try:
            self.assertEqual(handle.read(), original)
        finally:
            handle.close()

    def test_zeroed_header_inside_a_submitted_zip_is_repaired(self):
        original = struct.pack("<I", 120) + bytes(range(116))
        raw = handmade_v2([("panorama/layout/page.vxml_c", bytes(4) + original[4:], zlib.crc32(original))])
        self.env.submission("s1", {"Mod.zip": {"pak01_dir.vpk": raw}}, category="huds")
        res = self.env.run()
        self.assertEqual(res.returncode, 0, res.stderr)
        pak = vpk.open(str(self.unzip_vpk("pending/s1/Mod.zip")))
        handle = pak.get_file("panorama/layout/page.vxml_c")
        try:
            self.assertEqual(handle.read(), original)
        finally:
            handle.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
