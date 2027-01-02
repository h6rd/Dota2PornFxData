import os
import re
import subprocess
import sys
import zipfile
import ipaddress
import json
import struct
from urllib.parse import urlsplit

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "autofix")
)

from vpk_fix import read_tree

CLI = os.environ["S2V_CLI"]
MAX_VPK_BYTES = 100 * 1024 * 1024
MAX_LIST_LINES = 200
MAX_COMMENT_CHARS = 55000
CLI_TIMEOUT_SECONDS = 300
CLI_OUTPUT_LINES = 30
VPK_SIGNATURE = b"\x34\x12\xaa\x55"
CLI_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": "/tmp",
    "DOTNET_SYSTEM_GLOBALIZATION_INVARIANT": "1",
    "DOTNET_NOLOGO": "1",
    "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
}

FAIL_ON_HIGH = True
MAX_FINDINGS_PER_ARCHIVE = 40
MAX_META_BYTES = 1024 * 1024
MAX_META_DEPTH = 20
MAX_SHOWN = 100
MAX_URL_LEN = 300
MAX_FIELD_LEN = 500
SEVERITY_RANK = {"HIGH": 0, "WARN": 1, "INFO": 2}
DANGEROUS_EXT = {
    ".exe",
    ".dll",
    ".bat",
    ".cmd",
    ".ps1",
    ".sh",
    ".vbs",
    ".vbe",
    ".jar",
    ".lnk",
    ".msi",
    ".scr",
    ".com",
    ".hta",
    ".py",
    ".so",
    ".dylib",
    ".apk",
    ".reg",
    ".wsf",
}
SUSPICIOUS_EXT = {
    ".html",
    ".htm",
    ".svg",
    ".js",
    ".mjs",
    ".php",
    ".url",
    ".webloc",
    ".desktop",
}
SHORTENERS = {
    "bit.ly",
    "tinyurl.com",
    "t.co",
    "goo.gl",
    "is.gd",
    "v.gd",
    "cutt.ly",
    "rb.gy",
    "ow.ly",
    "shorturl.at",
    "tiny.cc",
    "buff.ly",
    "rebrand.ly",
    "lnkd.in",
    "s.id",
    "t.ly",
}
PROTO_KEYS = {"__proto__", "constructor", "prototype"}
YOUTUBE_HOST_RE = re.compile(r"^(m\.|www\.|music\.)?youtube\.com$|^youtu\.be$", re.I)
HIGH_TEXT_RE = re.compile(
    r"<\s*/?\s*(?:script|iframe|object|embed|svg|img|style|link|meta|base|form)\b"
    r"|javascript\s*:|vbscript\s*:|data\s*:\s*text/html"
    r"|\bon(?:error|load|click|focus|blur|submit|toggle|key\w+|mouse\w+|pointer\w+|animation\w+)\s*=",
    re.I,
)
WARN_TEXT_RE = re.compile(
    r"&#x?[0-9a-f]+;?|&(?:lt|gt|quot|apos);|%3c|%3e|%22|%27|\$\{|\{\{|<!--|`|<|>", re.I
)
INVISIBLE_RE = re.compile(
    "[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]"
)
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
SCHEME_URL_RE = re.compile(
    r"^\s*(?:javascript|data|vbscript|file|ftp|blob|about|intent|ms-[a-z]+|steam)\s*:|^\s*//",
    re.I,
)
URL_KEYS = {"newAuthorUrl"}
VPK_PATTERNS = [
    (
        "HIGH",
        "Windows executable marker (DOS stub text)",
        rb"This program cannot be run in DOS mode",
    ),
    ("HIGH", "PowerShell reference", rb"powershell(?:\.exe)?\b"),
    ("HIGH", "cmd.exe reference", rb"cmd\.exe"),
    (
        "HIGH",
        "Windows script host / rundll32 / mshta reference",
        rb"WScript\.Shell|rundll32|mshta",
    ),
    (
        "HIGH",
        "PowerShell download or decode cmdlet",
        rb"Invoke-(?:Expression|WebRequest)|FromBase64String|DownloadString|DownloadFile",
    ),
    ("WARN", "script tag or javascript: URL", rb"<script\b|javascript\s*:"),
    (
        "WARN",
        "inline event handler attribute",
        rb"\bon(?:error|load|click|mouseover)\s*=",
    ),
]
VPK_URL_PATTERN = rb"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%\-]{3,200}"
VPK_SCAN_RE = re.compile(
    b"|".join(b"(?P<g%d>%s)" % (i, p) for i, (_, _, p) in enumerate(VPK_PATTERNS))
    + b"|(?P<url>"
    + VPK_URL_PATTERN
    + b")",
    re.I,
)
VPK_SCAN_CHUNK = 4 * 1024 * 1024
VPK_SCAN_OVERLAP = 512
MAX_VPK_HOSTS = 10
security = {}

DIR_LINE_RE = re.compile(
    r"^(?P<path>.+?)\s+crc=0x[0-9a-fA-F]+\s+metadatasz=\d+\s+fnumber=\d+\s+ofs=0x[0-9a-fA-F]+\s+sz=(?P<size>\d+)\s*$"
)

PLAIN_LINE_RE = re.compile(r"^[\w\-./ ()\[\]+@#,!']+\.[A-Za-z0-9_]+$")


def clean(value):
    # Names come from an untrusted archive: keep them printable and unable to break out of a Markdown fence.
    return "".join(ch for ch in str(value) if ch.isprintable() and ch not in "`~")


def human(n):
    if n >= 1024 * 1024:
        return f"{n / 1024 / 1024:.1f} MB"
    return f"{max(1, round(n / 1024))} KB" if n else "0 KB"


def build_tree(paths, include_files):
    tree = {}
    for path in paths:
        parts = path.replace("\\", "/").split("/")
        if not include_files:
            parts = parts[:-1]
        current = tree
        for part in parts:
            current = current.setdefault(part, {})
    return tree


def render_tree(node, prefix=""):
    lines = []
    items = sorted(node.items())
    for index, (name, children) in enumerate(items):
        last = index == len(items) - 1
        connector = "└── " if last else "├── "
        lines.append(prefix + connector + name)
        if children:
            next_prefix = prefix + ("    " if last else "│   ")
            lines.extend(render_tree(children, next_prefix))
    return lines


def parse_listing(text):
    """Returns [(path, size_or_None), ...] from Source2Viewer-CLI output."""
    lines = [l.rstrip("\r") for l in text.splitlines()]
    entries = []
    for line in lines:
        m = DIR_LINE_RE.match(line)
        if m:
            entries.append((clean(m.group("path")), int(m.group("size"))))
    if entries:
        return entries
    for line in lines:
        s = line.strip()
        if (
            s
            and not s.startswith(("-", "=", "[", "#"))
            and ": " not in s
            and PLAIN_LINE_RE.match(s)
        ):
            entries.append((clean(s), None))
    return entries


def excerpt(text, limit=CLI_OUTPUT_LINES):
    lines = [clean(l) for l in text.splitlines() if l.strip()]
    if len(lines) > limit:
        lines = lines[:limit] + [f"... ({len(lines) - limit} more lines)"]
    return "\n".join(lines) or "(no output)"


def first_error(text):
    for line in text.splitlines():
        s = line.strip()
        if s and re.search(
            r"exception|error|invalid|fail|corrupt|unexpected|unable|could not", s, re.I
        ):
            return clean(s)[:300]
    return None


def shown(value, limit=MAX_SHOWN):
    text = str(value)
    chars = []
    for ch in text[:limit]:
        if ch == "`":
            chars.append("'")
        elif ch == "<":
            chars.append("\u2039")
        elif ch == ">":
            chars.append("\u203a")
        elif ch.isprintable():
            chars.append(ch)
        else:
            chars.append(f"\\u{ord(ch):04x}")
    return "".join(chars) + ("..." if len(text) > limit else "")


def add(out, sev, where, message, value=None, cap=None):
    if cap and SEVERITY_RANK[sev] < SEVERITY_RANK[cap]:
        sev = cap
    out.append((sev, where, message, value))


def analyze_url(where, value, out, youtube_only=False, cap=None):
    text = value.strip()
    if len(text) > MAX_URL_LEN:
        add(
            out,
            "WARN",
            where,
            f"URL is longer than {MAX_URL_LEN} characters",
            text,
            cap,
        )
    if re.search(r"\s", text) or "\\" in text:
        add(out, "HIGH", where, "URL contains whitespace or a backslash", text, cap)
    if re.search(r"%(?:0[0-9a-f]|1[0-9a-f]|7f)", text, re.I):
        add(out, "WARN", where, "URL contains encoded control characters", text, cap)
    try:
        parts = urlsplit(text)
        host = parts.hostname
        port = parts.port
    except ValueError:
        add(out, "HIGH", where, "URL cannot be parsed", text, cap)
        return
    scheme = parts.scheme.lower()
    if scheme != "https":
        add(
            out,
            "HIGH",
            where,
            f"URL scheme is not https ({shown(scheme) or 'none'})",
            text,
            cap,
        )
    if parts.username is not None or parts.password is not None:
        add(
            out,
            "HIGH",
            where,
            "URL has user info before the host (user@host trick)",
            text,
            cap,
        )
    if not host:
        add(out, "HIGH", where, "URL has no host", text, cap)
        return
    labels = host.split(".")
    if not host.isascii() or any(label.startswith("xn--") for label in labels):
        add(
            out,
            "WARN",
            where,
            "host uses punycode or non-ASCII characters (possible look-alike domain)",
            text,
            cap,
        )
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        sev = (
            "HIGH"
            if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved)
            else "WARN"
        )
        add(out, sev, where, "host is a raw IP address", text, cap)
    elif host == "localhost" or host.endswith(
        (".local", ".localhost", ".internal", ".lan")
    ):
        add(out, "HIGH", where, "host is a local or internal name", text, cap)
    if port not in (None, 443):
        add(out, "WARN", where, f"non-standard port {port}", text, cap)
    bare = host[4:] if host.startswith("www.") else host
    if bare in SHORTENERS:
        add(out, "WARN", where, "link shortener hides the real destination", text, cap)
    if youtube_only and not YOUTUBE_HOST_RE.match(host):
        add(out, "HIGH", where, "preview link is not a YouTube link", text)


def scan_text(where, value, out):
    if HIGH_TEXT_RE.search(value):
        add(out, "HIGH", where, "HTML or script-like content", value)
    elif WARN_TEXT_RE.search(value):
        add(out, "WARN", where, "escaped, encoded or template-like characters", value)
    if INVISIBLE_RE.search(value):
        add(out, "WARN", where, "invisible or bidirectional control characters", value)
    if CONTROL_RE.search(value):
        add(out, "WARN", where, "control characters (newline, tab, null, ...)", value)
    if len(value) > MAX_FIELD_LEN:
        add(
            out, "WARN", where, f"unusually long value ({len(value)} characters)", value
        )


def scan_value(path, value, parent, key, out):
    scan_text(path, value, out)
    if not value.strip():
        return
    ptype = parent.get("type") if isinstance(parent, dict) else None
    youtube_only = key == "url" and ptype == "preview"
    url_context = (
        key in URL_KEYS
        or youtube_only
        or (key == "url" and ptype == "source" and bool(parent.get("direct")))
    )
    if url_context or "://" in value or SCHEME_URL_RE.match(value):
        analyze_url(path, value, out, youtube_only=youtube_only)


def walk_meta(node, path, parent, key, out, depth=0):
    if depth > MAX_META_DEPTH:
        add(
            out,
            "WARN",
            path or "meta.json",
            "JSON is nested too deeply, rest not scanned",
        )
        return
    if isinstance(node, dict):
        for k, v in node.items():
            name = str(k)
            where = f"{path}.{name}" if path else name
            if name in PROTO_KEYS:
                add(
                    out,
                    "WARN",
                    where,
                    "key name collides with a JavaScript object property",
                    name,
                )
            scan_text(f"{where} (key)", name, out)
            walk_meta(v, where, node, name, out, depth + 1)
    elif isinstance(node, list):
        for i, item in enumerate(node):
            walk_meta(item, f"{path}[{i}]", parent, key, out, depth + 1)
    elif isinstance(node, str):
        if node in PROTO_KEYS:
            add(
                out,
                "WARN",
                path,
                "value collides with a JavaScript object property",
                node,
            )
        scan_value(path, node, parent, key, out)


def scan_meta(zip_file):
    out = []
    meta_path = os.path.join(os.path.dirname(zip_file), "meta.json")
    if not os.path.isfile(meta_path):
        add(out, "WARN", "meta.json", "meta.json not found next to the archive")
        return out
    if os.path.getsize(meta_path) > MAX_META_BYTES:
        add(out, "HIGH", "meta.json", "meta.json is larger than 1 MB")
        return out
    try:
        with open(meta_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, RecursionError) as exc:
        add(out, "HIGH", "meta.json", "meta.json cannot be parsed", type(exc).__name__)
        return out
    walk_meta(data, "", None, None, out)
    return out


def scan_listing(entries):
    out = []
    for path, _ in entries:
        norm = path.replace("\\", "/")
        filename = os.path.basename(norm)
        ext = "." + filename.rsplit(".", 1)[1].lower() if "." in filename else ""
        if (
            re.search(r"(^|/)\.\.(/|$)", norm)
            or norm.startswith("/")
            or re.match(r"^[A-Za-z]:", norm)
        ):
            add(out, "HIGH", "VPK file list", "path traversal or absolute path", path)
        elif ext in DANGEROUS_EXT:
            add(
                out,
                "HIGH",
                "VPK file list",
                "executable or script file inside the VPK",
                path,
            )
        elif ext in SUSPICIOUS_EXT:
            add(out, "WARN", "VPK file list", "web or script file inside the VPK", path)
        if HIGH_TEXT_RE.search(path):
            add(
                out,
                "HIGH",
                "VPK file list",
                "HTML or script-like content in a file path",
                path,
            )
    return out


def scan_vpk(vpk_file):
    counts = {}
    samples = {}
    tail = b""
    with open(vpk_file, "rb") as fh:
        while True:
            chunk = fh.read(VPK_SCAN_CHUNK)
            if not chunk:
                break
            buf = tail + chunk
            for m in VPK_SCAN_RE.finditer(buf):
                if m.end() <= len(tail):
                    continue
                group = m.lastgroup
                if group == "url":
                    url = m.group().decode("ascii", "replace")
                    try:
                        host = urlsplit(url).hostname
                    except ValueError:
                        host = None
                    if host and host not in samples:
                        samples[host] = url
                else:
                    counts[group] = counts.get(group, 0) + 1
            tail = buf[-VPK_SCAN_OVERLAP:]
    out = []
    for i, (sev, label, _) in enumerate(VPK_PATTERNS):
        n = counts.get(f"g{i}", 0)
        if n:
            add(out, sev, "VPK contents", f"{label} found {n} time(s) in the raw data")
    if samples:
        hosts = sorted(samples)
        add(
            out,
            "INFO",
            "VPK contents",
            f"embedded URLs point to {len(hosts)} host(s)",
            ", ".join(hosts[:MAX_VPK_HOSTS]),
        )
        for host in hosts[:MAX_VPK_HOSTS]:
            analyze_url("VPK contents", samples[host], out, cap="WARN")
    return out


def render_security():
    all_items = [f for v in security.values() for f in v]
    high = any(f[0] == "HIGH" for f in all_items)
    lines = ["### Security scan" + (" \u26a0\ufe0f" if high else ""), ""]
    if not all_items:
        return lines + [
            "No suspicious links, strings or file types found in `meta.json` or in the VPK.",
            "",
        ]
    multi = len(results) > 1
    for index, (name, ok, payload) in enumerate(results, 1):
        seen = set()
        items = []
        for f in security.get(index, []):
            marker = (f[0], f[1], f[2], f[3])
            if marker not in seen:
                seen.add(marker)
                items.append(f)
        if not items:
            continue
        items.sort(key=lambda f: SEVERITY_RANK[f[0]])
        if multi:
            lines += [f"**{index}. `{name}`**", ""]
        for sev, where, message, value in items[:MAX_FINDINGS_PER_ARCHIVE]:
            line = f"- **{sev}** `{shown(where)}`: {message}"
            if value:
                line += f" \u2014 `{shown(value)}`"
            lines.append(line)
        if len(items) > MAX_FINDINGS_PER_ARCHIVE:
            lines.append(
                f"- ... {len(items) - MAX_FINDINGS_PER_ARCHIVE} more findings not shown"
            )
        lines.append("")
    lines += [
        "> Automated pattern checks only, a clean result does not prove a mod is safe. Links are shown as text on purpose: check them before opening.",
        "",
    ]
    return lines


def find_empty_files(vpk_file):
    with open(vpk_file, "rb") as fh:
        data = fh.read()
    try:
        _, version, tree_size = struct.unpack_from("<3I", data, 0)
        header = {1: 12, 2: 28}[version]
        base = header + tree_size
        entries, _ = read_tree(data[header:base] + bytes(2))
    except (KeyError, ValueError, struct.error):
        return [], 0
    missing = []
    for ext, folder, name, _, archive, offset, length, preload in entries:
        if archive != 0x7FFF:
            lost = length > 0
        else:
            lost = base + offset + length > len(data)
        if lost or length + len(preload) == 0:
            path = name + b"." + ext
            if folder != b" ":
                path = folder + b"/" + path
            missing.append(clean(path.decode("utf-8", "replace")))
    return missing, len(entries)


def inspect(zip_file, index):
    with zipfile.ZipFile(zip_file) as zf:
        file_infos = [i for i in zf.infolist() if not i.is_dir()]
        unexpected = [
            i.filename for i in file_infos if not i.filename.lower().endswith(".vpk")
        ]
        if unexpected or len(file_infos) != 1:
            listing = (
                "\n".join(clean(i.filename) for i in file_infos[:MAX_LIST_LINES])
                or "(no files)"
            )
            return False, [
                "⚠️ **Rejected: the mod archive must contain exactly one `.vpk` file and nothing else.**",
                "",
                "~~~~~text",
                listing,
                "~~~~~",
            ]

        info = file_infos[0]
        base = (
            re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(info.filename))
            or "mod_dir.vpk"
        )
        out_dir = os.path.join("inspector-work", "extracted", str(index))
        os.makedirs(out_dir, exist_ok=True)
        vpk_file = os.path.join(out_dir, base)
        written = 0
        with zf.open(info) as src, open(vpk_file, "wb") as dst:
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_VPK_BYTES:
                    return False, [
                        f"⚠️ **Rejected: the `.vpk` inside the archive is larger than the inspector limit.**"
                    ]
                dst.write(chunk)

    print(f"Found VPK: {vpk_file} ({written} bytes)")
    vpk_name = clean(os.path.basename(info.filename))

    def corrupt(reason, details=None, parser_error=None):
        print(f"::error::Invalid VPK in {zip_file}: {reason}")
        lines = [
            "⚠️ **Rejected: the `.vpk` file is corrupted or is not a valid VPK archive.**",
            "",
            f"- **File:** `{vpk_name}`",
            f"- **Size:** {written} bytes",
            f"- **Problem:** {reason}",
        ]
        if parser_error:
            lines.append(f"- **Source2Viewer-CLI:** `{parser_error}`")
        if details:
            lines += [
                "",
                "<details><summary>Source2Viewer-CLI output</summary>",
                "",
                "~~~~~text",
                details,
                "~~~~~",
                "",
                "</details>",
            ]
        lines += [
            "",
            "The VPK could not be read by Source2Viewer-CLI. Please re-pack the mod (e.g. with PreMod), "
            "check that the file was not damaged or edited, and resubmit.",
        ]
        return False, lines

    with open(vpk_file, "rb") as fh:
        if fh.read(4) != VPK_SIGNATURE:
            return corrupt(
                "the file does not start with a VPK signature (wrong file type)"
            )

    missing, total = find_empty_files(vpk_file)
    if missing:
        print(f"::error::Empty files in {zip_file}: {len(missing)} of {total}")
        listing = missing[:MAX_SHOWN]
        if len(missing) > MAX_SHOWN:
            listing.append(f"... ({len(missing) - MAX_SHOWN} more)")
        return False, [
            "⚠️ **Rejected: the files in this `.vpk` are empty.**",
            "",
            f"- **File:** `{vpk_name}`",
            f"- **Size:** {written} bytes",
            f"- **Empty files:** {len(missing)} of {total}",
            "",
            "~~~~~text",
            *listing,
            "~~~~~",
            "",
            "The archive lists these files but does not contain their data "
            "(for example, only `_dir.vpk` was packed without its `_000.vpk` parts). "
            "Re-pack the mod into a single `.vpk` and resubmit.",
        ]

    try:
        proc = subprocess.run(
            [CLI, "-i", vpk_file, "--vpk_dir"],
            capture_output=True,
            timeout=CLI_TIMEOUT_SECONDS,
            env=CLI_ENV,
        )
    except subprocess.TimeoutExpired:
        return corrupt(
            f"reading the VPK took longer than {CLI_TIMEOUT_SECONDS} seconds"
        )

    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    combined = (stdout + "\n" + stderr).strip()
    entries = parse_listing(stdout)
    print(f"Source2Viewer-CLI exit code {proc.returncode}, {len(entries)} files parsed")

    if proc.returncode != 0 and not entries:
        return corrupt(
            f"Source2Viewer-CLI exited with code {proc.returncode}",
            excerpt(combined),
            first_error(combined),
        )
    if not entries:
        err = first_error(combined)
        if err:
            return corrupt(
                "the VPK directory index could not be read", excerpt(combined), err
            )
        print(
            "::error::Could not parse the Source2Viewer-CLI output (inspector problem or empty VPK)"
        )
        return False, [
            "⚠️ **The inspector could not list the files of this `.vpk`** (empty archive, or the Source2Viewer-CLI output format changed).",
            "",
            f"- **File:** `{vpk_name}`",
            f"- **Size:** {written} bytes",
            "",
            "<details><summary>Source2Viewer-CLI output</summary>",
            "",
            "~~~~~text",
            excerpt(combined),
            "~~~~~",
            "",
            "</details>",
        ]

    security.setdefault(index, []).extend(scan_listing(entries))
    security[index].extend(scan_vpk(vpk_file))
    return True, sorted(set(entries))


def render_archive(title, entries, include_files):
    paths = [p for p, _ in entries]
    extensions = {}
    for path, size in entries:
        filename = os.path.basename(path)
        ext = (
            "." + filename.rsplit(".", 1)[1].lower()
            if "." in filename
            else "[no extension]"
        )
        count, total = extensions.get(ext, (0, 0))
        extensions[ext] = (count + 1, total + (size or 0))
    have_sizes = all(size is not None for _, size in entries)

    heading = "####" if title else "###"
    tree_text = "\n".join(render_tree(build_tree(paths, include_files)))
    ext_lines = [
        f"- `{ext}`: {count}" + (f" ({human(total)})" if have_sizes else "")
        for ext, (count, total) in sorted(
            extensions.items(), key=lambda x: (-x[1][0], x[0])
        )
    ]
    lines = []
    if title:
        lines += [f"### {title}", ""]
    lines += [f"{heading} Directory structure", "", "```text", tree_text, "```", ""]
    lines += (
        [f"{heading} Extensions", ""]
        + ext_lines
        + [
            "",
            f"**Total files:** {len(entries)}"
            + (
                f" · **Content size:** {human(sum(s for _, s in entries))}"
                if have_sizes
                else ""
            ),
            "",
        ]
    )
    return lines


zip_files = [z.strip() for z in os.environ["ZIP_FILES"].splitlines() if z.strip()]
results = []
for index, zip_file in enumerate(zip_files, 1):
    name = clean(os.path.basename(zip_file))
    security[index] = scan_meta(zip_file)
    try:
        ok, payload = inspect(zip_file, index)
    except zipfile.BadZipFile as exc:
        ok, payload = (
            False,
            [f"⚠️ **Rejected: this is not a valid ZIP archive** (`{clean(exc)}`)."],
        )
    results.append((name, ok, payload))


def render_report(include_files):
    multi = len(results) > 1
    lines = ["<!-- vpk-inspector-report -->", "## VPK Inspector", ""]
    if multi:
        lines += [f"Inspected **{len(results)}** mod archives (a mod with styles).", ""]
    for index, (name, ok, payload) in enumerate(results, 1):
        title = f"{index}. `{name}`" if multi else ""
        if ok:
            lines += render_archive(title, payload, include_files)
        else:
            lines += ([f"### {title}", ""] if multi else []) + payload + [""]
    lines += render_security()
    if not include_files:
        lines += [
            "> Individual files are hidden because the full tree exceeds the GitHub comment size limit — showing directories only.",
            "",
        ]
    lines += [
        "<sub>Read with [Source2Viewer-CLI](https://github.com/ValveResourceFormat/ValveResourceFormat)</sub>",
        "",
    ]
    return "\n".join(lines)


report = render_report(include_files=True)
if len(report) > MAX_COMMENT_CHARS:
    print(
        f"Full tree too large ({len(report)} characters), falling back to directories-only"
    )
    report = render_report(include_files=False)

with open("vpk_report.md", "w", encoding="utf-8") as f:
    f.write(report)

print(f"Final report size: {len(report)} characters")
print(
    f"Archives inspected: {len(results)}, rejected: {sum(1 for r in results if not r[1])}"
)
high_total = sum(1 for v in security.values() for f in v if f[0] == "HIGH")
print(
    f"Security findings: {sum(len(v) for v in security.values())}, high: {high_total}"
)
if high_total:
    print(
        "::error::VPK Inspector security scan reported HIGH findings, see the PR comment"
    )
if any(not ok for _, ok, _ in results) or (FAIL_ON_HIGH and high_total):
    sys.exit(1)
