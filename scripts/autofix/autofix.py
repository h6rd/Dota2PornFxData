#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import vpk_fix

MB = 1024 * 1024
CATEGORY = os.environ.get("BG_CATEGORY", "backgrounds")
MULTI_WEBM = os.environ.get("BG_MULTI_WEBM", "fail").strip().lower()
TARGET_DIR = "dota2pornfx"
TARGET_NAME = "d2pfx_bg.webm"
TARGET_PATH = TARGET_DIR + "/" + TARGET_NAME
FAIL_MARKER = "AUTOFIX_FAILED.txt"
PROCESSED_FILE = "processed.txt"
CHUNK_RE = re.compile(r"_\d{3}\.vpk$", re.I)
ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
MAX_ZIP_BYTES = 110 * MB
MAX_VPK_BYTES = 100 * MB
MAX_REPAIR_BYTES = int(os.environ.get("VPK_REPAIR_MAX_MB", "90")) * MB
MAX_WEBM_BYTES = 100 * MB
MAX_UNPACKED_BYTES = 400 * MB
MAX_ZIP_ENTRIES = 1000
MAX_VPK_ENTRIES = 20000
MAX_META_BYTES = 1 * MB
MAX_REPORT_LIST = 8
MAX_REPORT_LINES = 40
DEFAULT_TEMPLATE = Path(__file__).resolve().parent / "bg-template" / "vpk"


class AutofixError(Exception):
    pass


@dataclass
class TemplateFile:
    path: Path
    crc: int
    size: int


@dataclass
class VpkPlan:
    entry: str
    chunks: list
    path: Path
    tree: dict
    webm_path: str
    webm_size: int
    canonical: bool
    removed: list = field(default_factory=list)
    refreshed: list = field(default_factory=list)
    added: list = field(default_factory=list)
    repaired: bool = False
    health_notes: list = field(default_factory=list)
    warnings: list = field(default_factory=list)


@dataclass
class Health:
    status: str
    data: object = None
    notes: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    reason: str = ""


def clean_text(value, limit=120):
    text = "".join(ch if ch.isprintable() else "?" for ch in str(value))
    text = text.replace("`", "'").replace("|", "/")
    return text if len(text) <= limit else text[: limit - 3] + "..."


def safe_entry_name(name):
    if (
        not name
        or "\\" in name
        or name.startswith("/")
        or re.match(r"^[A-Za-z]:", name)
        or any(ord(ch) < 32 for ch in name)
        or any(part in ("..", ".") for part in name.split("/"))
    ):
        raise AutofixError("unsafe file path inside the archive: " + clean_text(name))


def crc_file(path):
    crc = 0
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(MB), b""):
            crc = zlib.crc32(block, crc)
    return crc & 0xFFFFFFFF


def load_template(root):
    root = Path(root)
    if not root.is_dir():
        raise AutofixError("the panorama template folder is missing")
    files = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if any(part.startswith(".") for part in rel.split("/")):
            continue
        files[rel] = TemplateFile(path, crc_file(path), path.stat().st_size)
    if not files:
        raise AutofixError("the panorama template is empty (scripts/autofix/bg-template/vpk)")
    if any(rel.lower() == TARGET_PATH for rel in files):
        raise AutofixError("the panorama template must not contain " + TARGET_PATH)
    return files


def open_zip(path):
    if path.stat().st_size > MAX_ZIP_BYTES:
        raise AutofixError("the archive is larger than %d MB" % (MAX_ZIP_BYTES // MB))
    try:
        return zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError):
        raise AutofixError("the archive is not a valid zip file")


def check_entries(zf):
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        raise AutofixError("the archive has more than %d entries" % MAX_ZIP_ENTRIES)
    seen = set()
    total = 0
    for info in infos:
        safe_entry_name(info.filename)
        key = info.filename.lower()
        if key in seen:
            raise AutofixError("duplicate entry in the archive: " + clean_text(info.filename))
        seen.add(key)
        if info.flag_bits & 0x1:
            raise AutofixError("the archive is password protected")
        total += info.file_size
    if total > MAX_UNPACKED_BYTES:
        raise AutofixError("the archive unpacks to more than %d MB" % (MAX_UNPACKED_BYTES // MB))
    return infos


def posix_dir(name):
    return name.rsplit("/", 1)[0] if "/" in name else ""


def posix_base(name):
    return name.rsplit("/", 1)[-1]


def extract_entry(zf, info, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zf.open(info) as src, open(dest, "wb") as out:
        shutil.copyfileobj(src, out, MB)


def strip_tag(text):
    return re.sub(r"^\s*\[\w+\]\s*", "", text).strip()


def check_vpk_health(data, label, work):
    messages = []
    size = len(data)
    status, fixed = vpk_fix.fix_bytes(data, label, messages.append)
    notes = [strip_tag(m) for m in messages if "[repair]" in m]
    warnings = [strip_tag(m) for m in messages if "[warn]" in m]
    if status == "nonstandard":
        return Health("unfixable", notes=notes, warnings=warnings, reason="its VPK header has non-standard hash sections")
    if status != "fixed":
        return Health("ok", warnings=warnings)
    detail = "; ".join(clean_text(n, 100) for n in notes[:3]) or "the hash sections are broken"
    if size > MAX_REPAIR_BYTES:
        return Health(
            "unfixable",
            notes=notes,
            warnings=warnings,
            reason="the hash/header problem (%s) cannot be repaired automatically because the file is larger than %d MB"
            % (detail, MAX_REPAIR_BYTES // MB),
        )
    probe = work / "health-probe.vpk"
    probe.parent.mkdir(parents=True, exist_ok=True)
    probe.write_bytes(fixed)
    try:
        import vpk

        pak = vpk.open(str(probe))
        sum(1 for _ in pak)
    except Exception as exc:
        return Health("unfixable", reason="the automatic repair did not produce a readable file: " + clean_text(exc))
    finally:
        probe.unlink(missing_ok=True)
    return Health("fixed", data=fixed, notes=notes, warnings=warnings)


def unfixable_text(label, health):
    return "`%s`: %s. Repair it locally with scripts/autofix/vpk_fix.py and submit again" % (clean_text(label, 60), health.reason)


def analyze_vpk(path, template):
    import vpk

    tree = {}
    sizes = {}
    try:
        pak = vpk.open(str(path))
        for name in pak:
            if len(tree) >= MAX_VPK_ENTRIES:
                raise AutofixError("the vpk contains too many files")
            meta = pak.get_file_meta(name)
            tree[name] = meta["crc32"] & 0xFFFFFFFF
            sizes[name] = meta["file_length"] + meta.get("preload_length", 0)
        webms = [n for n in tree if n.lower().endswith(".webm")]
        if not webms:
            raise AutofixError("the vpk contains no .webm file")
        if len(webms) > 1 and MULTI_WEBM != "largest":
            raise AutofixError("the vpk contains %d .webm files, expected exactly one" % len(webms))
        webm_path = max(webms, key=lambda n: sizes[n])
        if sizes[webm_path] > MAX_WEBM_BYTES:
            raise AutofixError("the .webm file is larger than %d MB" % (MAX_WEBM_BYTES // MB))
        if sizes[webm_path] < 64:
            raise AutofixError("the .webm file is empty or truncated")
        handle = pak.get_file(webm_path)
        try:
            head = handle.read(256)
        finally:
            handle.close()
    except AutofixError:
        raise
    except Exception as exc:
        raise AutofixError("the vpk could not be read: " + clean_text(exc))
    if head[:4] != b"\x1a\x45\xdf\xa3" or b"webm" not in head:
        raise AutofixError("the .webm file is not a valid WebM video")
    expected = set(template) | {TARGET_PATH}
    canonical = (
        webm_path == TARGET_PATH
        and set(tree) == expected
        and all(tree[rel] == item.crc for rel, item in template.items())
    )
    plan = VpkPlan("", [], path, tree, webm_path, sizes[webm_path], canonical)
    plan.removed = sorted(n for n in tree if n != webm_path and n not in template)
    plan.refreshed = sorted(r for r, item in template.items() if r in tree and tree[r] != item.crc)
    plan.added = sorted(r for r in template if r not in tree)
    return plan


def inspect_zip(zip_path, template, work):
    plans = []
    with open_zip(zip_path) as zf:
        infos = check_entries(zf)
        files = {i.filename: i for i in infos if not i.is_dir()}
        vpk_names = [n for n in files if n.lower().endswith(".vpk")]
        mains = sorted(n for n in vpk_names if not CHUNK_RE.search(n))
        if not mains:
            raise AutofixError("no .vpk file found inside the archive")
        for idx, main in enumerate(mains):
            chunks = []
            if main.lower().endswith("_dir.vpk"):
                prefix = main[:-8].lower() + "_"
                chunks = sorted(n for n in vpk_names if CHUNK_RE.search(n) and n.lower().startswith(prefix))
            group = [main] + chunks
            if sum(files[n].file_size for n in group) > MAX_VPK_BYTES:
                raise AutofixError("the vpk is larger than %d MB" % (MAX_VPK_BYTES // MB))
            folder = work / ("vpk%d" % idx)
            for name in group:
                extract_entry(zf, files[name], folder / posix_base(name))
            main_path = folder / posix_base(main)
            raw = bytearray(main_path.read_bytes())
            health = check_vpk_health(raw, posix_base(main), folder)
            del raw
            if health.status == "unfixable":
                raise AutofixError(unfixable_text(posix_base(main), health))
            if health.status == "fixed":
                main_path.write_bytes(health.data)
            plan = analyze_vpk(main_path, template)
            plan.repaired = health.status == "fixed"
            plan.health_notes = health.notes
            plan.warnings = health.warnings
            plan.entry = main
            plan.chunks = chunks
            plans.append(plan)
    return plans


def extract_vpk_file(vpk_path, vpath, dest):
    import vpk

    pak = vpk.open(str(vpk_path))
    handle = pak.get_file(vpath)
    digest = hashlib.sha256()
    size = 0
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(dest, "wb") as out:
            while True:
                block = handle.read(MB)
                if not block:
                    break
                out.write(block)
                digest.update(block)
                size += len(block)
    finally:
        handle.close()
    return digest.hexdigest(), size


def build_vpk(plan, template, work, tag):
    import vpk

    content = work / ("content-" + tag)
    shutil.rmtree(content, ignore_errors=True)
    for rel, item in template.items():
        target = content / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(item.path, target)
    webm_target = content / TARGET_DIR / TARGET_NAME
    source_sha, source_size = extract_vpk_file(plan.path, plan.webm_path, webm_target)
    out_path = work / ("built-" + tag + ".vpk")
    try:
        pak = vpk.new(str(content))
        pak.save(str(out_path))
    except Exception as exc:
        raise AutofixError("the new vpk could not be built: " + clean_text(exc))
    verify_built(out_path, template, source_sha, source_size, work / ("verify-" + tag + ".webm"))
    shutil.rmtree(content, ignore_errors=True)
    return out_path


def verify_built(path, template, source_sha, source_size, scratch):
    import vpk

    try:
        pak = vpk.open(str(path))
        tree = {name: pak.get_file_meta(name)["crc32"] & 0xFFFFFFFF for name in pak}
    except Exception as exc:
        raise AutofixError("the new vpk failed verification: " + clean_text(exc))
    if set(tree) != set(template) | {TARGET_PATH}:
        raise AutofixError("the new vpk failed verification: unexpected file list")
    for rel, item in template.items():
        if tree[rel] != item.crc:
            raise AutofixError("the new vpk failed verification: " + clean_text(rel))
    sha, size = extract_vpk_file(path, TARGET_PATH, scratch)
    scratch.unlink(missing_ok=True)
    if sha != source_sha or size != source_size:
        raise AutofixError("the new vpk failed verification: the video does not match")


def rewrite_zip(zip_path, replaced, dropped, out_path):
    tmp = out_path.with_suffix(".partial")
    with zipfile.ZipFile(zip_path) as zin, zipfile.ZipFile(tmp, "w") as zout:
        for info in zin.infolist():
            if info.filename in dropped:
                continue
            new = zipfile.ZipInfo(info.filename, info.date_time)
            new.external_attr = info.external_attr
            if info.is_dir():
                new.compress_type = zipfile.ZIP_STORED
                zout.writestr(new, b"")
                continue
            if info.filename in replaced:
                new.compress_type = zipfile.ZIP_STORED
                with open(replaced[info.filename], "rb") as src, zout.open(new, "w", force_zip64=True) as dst:
                    shutil.copyfileobj(src, dst, MB)
                continue
            new.compress_type = (
                info.compress_type
                if info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                else zipfile.ZIP_DEFLATED
            )
            with zin.open(info) as src, zout.open(new, "w", force_zip64=True) as dst:
                shutil.copyfileobj(src, dst, MB)
    tmp.replace(out_path)


def rebuild_zip(zip_path, plans, template, work, out_path):
    replaced = {}
    dropped = set()
    for n, plan in enumerate(plans):
        if plan.canonical and not plan.repaired:
            continue
        if plan.canonical:
            replaced[plan.entry] = plan.path
        else:
            replaced[plan.entry] = build_vpk(plan, template, work, str(n))
            dropped.update(plan.chunks)
    rewrite_zip(zip_path, replaced, dropped, out_path)


def describe(plan):
    parts = []
    if plan.repaired:
        parts.append("hash/header problem repaired (%s)" % ("; ".join(clean_text(n, 80) for n in plan.health_notes[:2]) or "hash sections"))
    if not plan.canonical:
        if plan.webm_path != TARGET_PATH:
            parts.append("video `%s` -> `%s`" % (clean_text(plan.webm_path), TARGET_PATH))
        else:
            parts.append("video already at `%s`" % TARGET_PATH)
        if plan.removed:
            shown = ", ".join("`%s`" % clean_text(n, 60) for n in plan.removed[:MAX_REPORT_LIST])
            more = len(plan.removed) - MAX_REPORT_LIST
            parts.append("%d author file(s) removed (%s%s)" % (len(plan.removed), shown, ", +%d more" % more if more > 0 else ""))
        if plan.refreshed:
            parts.append("%d panorama file(s) replaced with the project version" % len(plan.refreshed))
        if plan.added:
            parts.append("%d panorama file(s) added" % len(plan.added))
    if plan.warnings:
        parts.append("warning: " + "; ".join(clean_text(w, 100) for w in plan.warnings[:2]))
    return "; ".join(parts)


def health_zip(zip_path, work, check):
    lines = []
    replaced = {}
    try:
        zf = open_zip(zip_path)
    except AutofixError:
        return lines, replaced
    with zf:
        for info in zf.infolist():
            name = info.filename
            if info.is_dir() or not name.lower().endswith(".vpk") or CHUNK_RE.search(name):
                continue
            if info.file_size < 28 or info.file_size > MAX_VPK_BYTES or info.flag_bits & 0x1:
                continue
            try:
                with zf.open(info) as fh:
                    raw = bytearray(fh.read())
            except (zipfile.BadZipFile, RuntimeError, OSError, NotImplementedError):
                continue
            base = posix_base(name)
            health = check_vpk_health(raw, base, work)
            del raw
            if health.status == "unfixable":
                raise AutofixError(unfixable_text(base, health))
            detail = "; ".join(clean_text(n, 80) for n in health.notes[:2]) or "hash sections"
            if health.status == "fixed":
                target = work / ("fixed-%d.vpk" % len(replaced))
                target.write_bytes(health.data)
                replaced[name] = target
                verb = "will be repacked automatically" if check else "repacked"
                lines.append("`%s`: hash/header problem (%s), %s" % (clean_text(base, 60), detail, verb))
            if health.warnings:
                lines.append("`%s`: warning: %s" % (clean_text(base, 60), "; ".join(clean_text(w, 100) for w in health.warnings[:2])))
    return lines, replaced


def valid_rel(sub_id, rel, data_dir):
    if not isinstance(rel, str):
        return False
    prefix = "pending/%s/" % sub_id
    tail = rel[len(prefix):]
    if not rel.startswith(prefix) or not tail or "/" in tail or "\\" in tail or not tail.lower().endswith(".zip"):
        return False
    path = data_dir / rel
    return path.is_file() and not path.is_symlink()


def zip_rels(sub_id, meta, data_dir, strict=True):
    candidates = []
    zip_meta = meta.get("zip")
    if isinstance(zip_meta, dict):
        candidates.append(zip_meta.get("path"))
    styles = meta.get("styles")
    if isinstance(styles, list):
        for style in styles:
            if isinstance(style, dict) and isinstance(style.get("zip"), dict):
                candidates.append(style["zip"].get("path"))
    rels = []
    for rel in candidates:
        if not valid_rel(sub_id, rel, data_dir):
            if strict:
                return [], "the submission archive path is invalid or missing"
            continue
        if rel not in rels:
            rels.append(rel)
    if not rels and strict:
        return [], "the submission has no archive"
    return rels, None


def find_submissions(data_dir, only_ids):
    pending = data_dir / "pending"
    found = []
    if not pending.is_dir():
        return found
    for folder in sorted(pending.iterdir()):
        if not folder.is_dir() or folder.is_symlink() or not ID_RE.match(folder.name):
            continue
        if only_ids is not None and folder.name not in only_ids:
            continue
        meta_path = folder / "meta.json"
        try:
            if meta_path.stat().st_size > MAX_META_BYTES:
                continue
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        is_bg = meta.get("category") == CATEGORY
        rels, error = zip_rels(folder.name, meta, data_dir, strict=is_bg)
        found.append((folder.name, rels, error, is_bg))
    return found


def write_marker(out_dir, sub_id, message):
    marker = out_dir / "pending" / sub_id / FAIL_MARKER
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(clean_text(message, 300) + "\n", encoding="utf-8")


def commit_staged(staged, out_dir):
    for rel, out_zip in staged:
        target = out_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(out_zip), str(target))


def process_health(sub_id, rels, data_dir, out_dir, work, check):
    lines = []
    staged = []
    for n, rel in enumerate(rels):
        zwork = work / ("%s-%d" % (sub_id, n))
        zwork.mkdir(parents=True, exist_ok=True)
        zlines, replaced = health_zip(data_dir / rel, zwork, check)
        name = posix_base(rel)
        for text in zlines:
            lines.append((name, text, "vpk"))
        if replaced and not check:
            out_zip = zwork / "converted.zip"
            rewrite_zip(data_dir / rel, replaced, set(), out_zip)
            staged.append((rel, out_zip))
    if not check:
        commit_staged(staged, out_dir)
    return lines


def process_submission(sub_id, rels, data_dir, out_dir, template, work, check):
    lines = []
    staged = []
    for n, rel in enumerate(rels):
        zwork = work / ("%s-%d" % (sub_id, n))
        zwork.mkdir(parents=True, exist_ok=True)
        plans = inspect_zip(data_dir / rel, template, zwork)
        name = posix_base(rel)
        todo = [p for p in plans if not p.canonical or p.repaired]
        if not todo:
            lines.append((name, "already in the project format", "bg"))
            continue
        summary = "; ".join("`%s`: %s" % (clean_text(p.entry, 60), describe(p)) for p in todo)
        if check:
            lines.append((name, "will be converted: " + summary, "bg"))
            continue
        out_zip = zwork / "converted.zip"
        rebuild_zip(data_dir / rel, plans, template, zwork, out_zip)
        staged.append((rel, out_zip))
        lines.append((name, "converted: " + summary, "bg"))
    if not check:
        commit_staged(staged, out_dir)
    return lines


def run(args):
    data_dir = Path(args.data_dir).resolve()
    out_dir = Path(args.out_dir).resolve() if args.out_dir else None
    only_ids = None
    if args.ids_file:
        only_ids = {
            line.strip()
            for line in Path(args.ids_file).read_text(encoding="utf-8").splitlines()
            if line.strip()
        }
    subs = find_submissions(data_dir, only_ids)
    report = []
    failures = 0
    if not subs:
        print("No pending submissions.")
        return report, failures
    template = None
    template_error = None
    try:
        template = load_template(args.template)
    except AutofixError as exc:
        template_error = str(exc)
    prefix = "will be rejected at publish: " if args.check else "failed: "
    with tempfile.TemporaryDirectory(prefix="autofix-") as tmp:
        for sub_id, rels, error, is_bg in subs:
            try:
                work = Path(tmp) / sub_id
                if is_bg:
                    if error:
                        raise AutofixError(error)
                    if template_error:
                        raise AutofixError(template_error)
                    lines = process_submission(sub_id, rels, data_dir, out_dir, template, work, args.check)
                else:
                    lines = process_health(sub_id, rels, data_dir, out_dir, work, args.check)
                for name, text, kind in lines:
                    report.append((sub_id, name, text, kind))
                    print("%s/%s: %s" % (sub_id, name, text.replace("`", "")))
            except AutofixError as exc:
                failures += 1
                report.append((sub_id, "", prefix + str(exc), "fail"))
                print("%s: FAILED: %s" % (sub_id, exc))
                if not args.check:
                    write_marker(out_dir, sub_id, str(exc))
            except Exception as exc:
                message = "unexpected error: %s: %s" % (type(exc).__name__, clean_text(exc))
                if is_bg:
                    failures += 1
                    report.append((sub_id, "", prefix + message, "fail"))
                    print("%s: FAILED: %s" % (sub_id, message))
                    if not args.check:
                        write_marker(out_dir, sub_id, message)
                else:
                    print("%s: skipped the vpk check: %s" % (sub_id, message))
            finally:
                shutil.rmtree(Path(tmp) / sub_id, ignore_errors=True)
    if not args.check and out_dir is not None:
        (out_dir / PROCESSED_FILE).write_text("".join(sub[0] + "\n" for sub in subs), encoding="utf-8")
    return report, failures


def write_report(path, report, check):
    if not report:
        return
    lines = []
    if check:
        lines.append("### Automatic checks and fixes")
        lines.append("")
        if any(r[3] == "bg" for r in report):
            lines.append(
                "Backgrounds are rebuilt on publish: the video is moved to `%s`, the author's other files are dropped "
                "and the project's panorama files are added." % TARGET_PATH
            )
        if any(r[3] in ("vpk", "fail") or "hash/header" in r[2] for r in report):
            lines.append(
                "A VPK with a broken hash section is repacked automatically on publish (up to %d MB). "
                "Larger files must be repaired locally with `scripts/autofix/vpk_fix.py`." % (MAX_REPAIR_BYTES // MB)
            )
        lines.append("")
        for sub_id, name, text, kind in report[:MAX_REPORT_LINES]:
            label = "`%s` " % clean_text(name, 80) if name else ""
            lines.append("- %s%s" % (label, text))
        if len(report) > MAX_REPORT_LINES:
            lines.append("- ... %d more" % (len(report) - MAX_REPORT_LINES))
    else:
        lines.append("### Submission conversion")
        lines.append("")
        lines.append("| Submission | Archive | Result |")
        lines.append("|---|---|---|")
        for sub_id, name, text, kind in report[:200]:
            lines.append("| `%s` | %s | %s |" % (clean_text(sub_id, 60), "`%s`" % clean_text(name, 80) if name else "", text))
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=".")
    ap.add_argument("--out-dir")
    ap.add_argument("--template", default=str(DEFAULT_TEMPLATE))
    ap.add_argument("--ids-file")
    ap.add_argument("--report")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    if not args.check and not args.out_dir:
        ap.error("--out-dir is required unless --check is used")
    if args.out_dir:
        Path(args.out_dir).mkdir(parents=True, exist_ok=True)
    report, failures = run(args)
    if args.report:
        write_report(args.report, report, args.check)
    print("Done: %d submission(s) with findings, %d failed." % (len({r[0] for r in report}), failures))
    return 0


if __name__ == "__main__":
    sys.exit(main())
