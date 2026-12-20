#!/usr/bin/env python3
"""Installer and updater for the Google Antigravity Linux desktop UI."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_DOWNLOAD_URL = "https://antigravity.google/download"
DEFAULT_INSTALL_DIR = Path.home() / ".local" / "opt" / "antigravity"
DEFAULT_DESKTOP_FILE = Path.home() / ".local" / "share" / "applications" / "antigravity.desktop"
DEFAULT_BIN_DIR = Path.home() / ".local" / "bin"
METADATA_FILENAME = ".antigravity-install.json"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_RUNNING = 2
EXIT_UPDATE_AVAILABLE = 10

ELECTRON_MARKERS = (
    "resources",
    "chrome-sandbox",
    "LICENSE.electron.txt",
    "resources.pak",
)


@dataclass
class ReleaseInfo:
    """Release metadata extracted from the Antigravity download page."""

    url: str
    arch: str
    version: str | None
    release: str | None


@dataclass
class InstalledInfo:
    """Details about an existing local Antigravity installation."""

    install_dir: Path
    binary_path: Path
    version: str | None
    release: str | None
    source: str


class _DownloadPageParser(HTMLParser):
    """HTMLParser that extracts Antigravity App (hub) Linux download links."""

    def __init__(self, target_arch: str) -> None:
        super().__init__(convert_charrefs=True)
        self.target_arch = target_arch
        self.download_url: str | None = None
        self.version_text: str | None = None
        self._in_version_tag = False
        self._version_depth = 0
        self._version_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "a" and attr_map.get("data-hub-platform") == self.target_arch:
            href = attr_map.get("href")
            if href:
                self.download_url = href.strip()

        if "data-hub-latest-version" in attr_map and not self._in_version_tag:
            self._in_version_tag = True
            self._version_depth = 1
            self._version_chunks = []
        elif self._in_version_tag:
            self._version_depth += 1

    def handle_data(self, data: str) -> None:
        if self._in_version_tag:
            self._version_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._in_version_tag:
            self._version_depth -= 1
            if self._version_depth <= 0:
                text = "".join(self._version_chunks).strip()
                if text:
                    self.version_text = text
                self._in_version_tag = False
                self._version_depth = 0


def detect_arch() -> str:
    """Map host CPU architecture to Antigravity download platform identifier."""
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "linux-x64"
    if machine in ("aarch64", "arm64"):
        return "linux-arm"
    raise ValueError(f"Unsupported architecture: {machine!r}. Use --arch to specify linux-x64 or linux-arm.")


def _validate_download_url(url: str, page_url: str | None = None) -> None:
    """Ensure download URL uses https:// (or loopback http:// for local testing)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https":
        return
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost"):
        if page_url is None:
            return
        page_parsed = urllib.parse.urlparse(page_url)
        if page_parsed.scheme == "http" and page_parsed.hostname in ("127.0.0.1", "localhost"):
            return
    raise ValueError(f"Refusing insecure or unsupported download URL: {url!r}")


def _extract_release_and_version_from_url(url: str) -> tuple[str | None, str | None]:
    """Extract release string (e.g. '2.38.0-4725664708952064') and version ('2.38.0') from URL."""
    m = re.search(r"/antigravity-hub/([^/]+)/[^/]+/", url)
    if not m:
        return None, None
    release = m.group(1)
    vm = re.match(r"^v?(\d+(?:\.\d+)+)", release)
    version = vm.group(1) if vm else None
    return release, version


def parse_download_page(html: str, arch: str, page_url: str = DEFAULT_DOWNLOAD_URL) -> ReleaseInfo:
    """Parse Antigravity download HTML to extract the latest Linux hub archive URL and version."""
    parser = _DownloadPageParser(arch)
    parser.feed(html)
    parser.close()

    url = parser.download_url
    if not url:
        fallback_re = re.compile(
            rf"""https?://[^\s"'<>]+/antigravity-hub/[^/\s"'<>]+/{re.escape(arch)}/[^\s"'<>]*\.tar\.(?:gz|xz)""",
            re.IGNORECASE,
        )
        m = fallback_re.search(html)
        if m:
            url = m.group(0)

    if not url:
        raise ValueError(f"Could not find Antigravity App download URL for {arch} in download page.")

    url = urllib.parse.urljoin(page_url, url)
    _validate_download_url(url, page_url=page_url)

    release, url_version = _extract_release_and_version_from_url(url)
    badge_version: str | None = None
    if parser.version_text:
        vm = re.search(r"(\d+(?:\.\d+)+)", parser.version_text)
        if vm:
            badge_version = vm.group(1)

    version = url_version or badge_version
    return ReleaseInfo(url=url, arch=arch, version=version, release=release)


def read_asar_header(asar_path: Path) -> tuple[dict, int]:
    """Read the JSON directory header and payload data offset from an Electron ASAR file."""
    with asar_path.open("rb") as f:
        prefix = f.read(16)
        if len(prefix) < 16:
            raise ValueError(f"Invalid ASAR archive (too short): {asar_path}")
        _magic_size, header_size, _payload_size, json_len = struct.unpack("<IIII", prefix)
        if header_size < 8 or json_len > header_size - 8:
            raise ValueError(f"Corrupt ASAR header dimensions in {asar_path}")
        json_bytes = f.read(json_len)
        if len(json_bytes) != json_len:
            raise ValueError(f"Truncated ASAR JSON header in {asar_path}")
        header = json.loads(json_bytes.decode("utf-8"))
        data_offset = 8 + header_size
        return header, data_offset


def _lookup_asar_entry(header: dict, rel_path: str) -> dict | None:
    """Resolve a POSIX-style relative path inside a parsed ASAR header tree."""
    parts = [p for p in rel_path.strip("/").split("/") if p]
    if not parts:
        return None
    node: dict = header
    for part in parts[:-1]:
        files = node.get("files")
        if not isinstance(files, dict) or part not in files:
            return None
        node = files[part]
    files = node.get("files")
    if not isinstance(files, dict):
        return None
    entry = files.get(parts[-1])
    return entry if isinstance(entry, dict) else None


def read_asar_file(asar_path: Path, header: dict, data_offset: int, rel_path: str) -> bytes | None:
    """Read a single file from an ASAR archive (or its .unpacked sibling directory)."""
    entry = _lookup_asar_entry(header, rel_path)
    if entry is None or "files" in entry:
        return None

    if entry.get("unpacked"):
        unpacked_path = asar_path.parent / f"{asar_path.name}.unpacked" / Path(*rel_path.strip("/").split("/"))
        if unpacked_path.is_file():
            return unpacked_path.read_bytes()
        return None

    if "size" not in entry or "offset" not in entry:
        return None
    size = int(entry["size"])
    offset = int(entry["offset"])
    with asar_path.open("rb") as f:
        f.seek(data_offset + offset)
        data = f.read(size)
    if len(data) != size:
        raise ValueError(f"Truncated ASAR entry {rel_path!r} in {asar_path}")
    return data


def _iter_asar_files(header: dict, prefix: str = ""):
    """Yield (rel_path, entry_dict) for all file entries in an ASAR header."""
    files = header.get("files")
    if not isinstance(files, dict):
        return
    for name, entry in files.items():
        if not isinstance(entry, dict):
            continue
        rel = f"{prefix}/{name}" if prefix else name
        if "files" in entry:
            yield from _iter_asar_files(entry, rel)
        else:
            yield rel, entry


def read_package_json(app_dir: Path) -> dict | None:
    """Read Electron app package.json from resources/app/package.json or resources/app.asar."""
    loose_pkg = app_dir / "resources" / "app" / "package.json"
    if loose_pkg.is_file():
        try:
            return json.loads(loose_pkg.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass

    asar_path = app_dir / "resources" / "app.asar"
    if asar_path.is_file():
        try:
            header, data_offset = read_asar_header(asar_path)
            raw = read_asar_file(asar_path, header, data_offset, "package.json")
            if raw is not None:
                return json.loads(raw.decode("utf-8"))
        except (OSError, ValueError, struct.error):
            pass

    return None


def find_main_binary(app_dir: Path) -> Path | None:
    """Locate the main Antigravity binary inside an unpacked app directory."""
    for name in ("antigravity", "Antigravity", "antigravity-app"):
        candidate = app_dir / name
        if candidate.is_file():
            return candidate
    return None


def inspect_installed(install_dir: Path) -> InstalledInfo | None:
    """Inspect an existing installation directory for binary, version, and release metadata."""
    if not install_dir.is_dir():
        return None
    binary_path = find_main_binary(install_dir)
    if binary_path is None:
        return None

    meta_path = install_dir / METADATA_FILENAME
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            version = meta.get("version")
            release = meta.get("release")
            if version or release:
                return InstalledInfo(
                    install_dir=install_dir,
                    binary_path=binary_path,
                    version=str(version) if version else None,
                    release=str(release) if release else None,
                    source="metadata",
                )
        except (OSError, ValueError):
            pass

    pkg = read_package_json(install_dir)
    if pkg and isinstance(pkg.get("version"), str) and pkg["version"].strip():
        return InstalledInfo(
            install_dir=install_dir,
            binary_path=binary_path,
            version=pkg["version"].strip().lstrip("vV"),
            release=None,
            source="package.json",
        )

    return InstalledInfo(
        install_dir=install_dir,
        binary_path=binary_path,
        version=None,
        release=None,
        source="unknown",
    )


def parse_semver(version: str) -> tuple[int, ...]:
    """Parse a numeric dotted version string into an integer tuple for comparison."""
    cleaned = version.strip().lstrip("vV")
    core = re.split(r"[-+]", cleaned, maxsplit=1)[0]
    parts = [p for p in core.split(".") if p]
    if not parts or not all(p.isdigit() for p in parts):
        raise ValueError(f"Invalid semantic version: {version!r}")
    return tuple(int(p) for p in parts)


def _pad_semver(a: tuple[int, ...], b: tuple[int, ...]) -> tuple[tuple[int, ...], tuple[int, ...]]:
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)), b + (0,) * (width - len(b))


def compare_versions(
    installed: InstalledInfo | None,
    latest_version: str | None,
    latest_release: str | None,
) -> tuple[bool, str]:
    """Return (should_install, human_reason) comparing installed vs candidate release."""
    if installed is None:
        return True, "Antigravity is not currently installed."

    if installed.version and latest_version:
        try:
            inst_tuple, lat_tuple = _pad_semver(
                parse_semver(installed.version),
                parse_semver(latest_version),
            )
        except ValueError:
            inst_tuple = lat_tuple = ()

        if inst_tuple and lat_tuple:
            if lat_tuple > inst_tuple:
                return True, f"Newer version available ({installed.version} -> {latest_version})."
            if lat_tuple < inst_tuple:
                return False, (
                    f"Installed version ({installed.version}) is newer than candidate ({latest_version}); "
                    "not downgrading."
                )
            # Same semver: only upgrade if we recorded an exact release ID and it changed.
            if installed.release and latest_release and installed.release != latest_release:
                return True, (
                    f"Same version ({latest_version}) with newer build "
                    f"({installed.release} -> {latest_release})."
                )
            return False, f"Already up to date (version {installed.version})."

    if installed.release and latest_release:
        if installed.release != latest_release:
            return True, f"Newer build available ({installed.release} -> {latest_release})."
        return False, f"Already up to date (release {installed.release})."

    return True, "Installed version could not be determined; proceeding with installation."


def find_running_antigravity(install_dir: Path, proc_root: Path = Path("/proc")) -> list[tuple[int, str]]:
    """Detect running Antigravity UI processes via /proc/<pid>/exe without false-positive cmdline matching."""
    running: list[tuple[int, str]] = []
    self_pid = os.getpid()
    resolved_install = install_dir.resolve()

    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return running

    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == self_pid:
            continue

        exe_link = entry / "exe"
        try:
            raw_target = os.readlink(exe_link)
        except OSError:
            continue

        if raw_target.endswith(" (deleted)"):
            raw_target = raw_target[: -len(" (deleted)")]

        exe_path = Path(raw_target)
        try:
            resolved_exe = exe_path.resolve()
        except OSError:
            resolved_exe = exe_path

        in_install_dir = (
            resolved_exe == resolved_install / resolved_exe.name
            or resolved_install in resolved_exe.parents
        )
        if in_install_dir:
            running.append((pid, raw_target))
            continue

        if exe_path.name.lower() == "antigravity":
            parent = exe_path.parent
            if any((parent / marker).exists() for marker in ELECTRON_MARKERS):
                running.append((pid, raw_target))

    running.sort(key=lambda item: item[0])
    return running


def fetch_text(url: str, timeout: int = 30) -> str:
    """Fetch a UTF-8 text document over HTTP(S)."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "antigravity-linux-updater/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def download_file(url: str, dest: Path, timeout: int = 60) -> None:
    """Stream a remote file to disk, verifying Content-Length when provided."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "antigravity-linux-updater/1.0"},
    )
    is_tty = sys.stdout.isatty()
    bytes_read = 0
    chunk_size = 65536

    with urllib.request.urlopen(req, timeout=timeout) as resp, dest.open("wb") as out:
        content_length_hdr = resp.headers.get("Content-Length")
        total = int(content_length_hdr) if content_length_hdr and content_length_hdr.isdigit() else None
        while True:
            chunk = resp.read(chunk_size)
            if not chunk:
                break
            out.write(chunk)
            bytes_read += len(chunk)
            if is_tty:
                if total:
                    pct = min(100.0, bytes_read * 100.0 / total)
                    mb_done = bytes_read / (1024 * 1024)
                    mb_total = total / (1024 * 1024)
                    sys.stdout.write(f"\rDownloading: {mb_done:.1f} / {mb_total:.1f} MiB ({pct:.0f}%)")
                else:
                    mb_done = bytes_read / (1024 * 1024)
                    sys.stdout.write(f"\rDownloading: {mb_done:.1f} MiB")
                sys.stdout.flush()

    if is_tty:
        sys.stdout.write("\n")
        sys.stdout.flush()

    if total is not None and bytes_read != total:
        raise IOError(f"Incomplete download: expected {total} bytes, received {bytes_read} bytes.")


def _validate_tar_member(member: tarfile.TarInfo, dest_dir: Path) -> None:
    """Fallback path-traversal guard for Python versions without tarfile.tar_filter."""
    member_path = Path(member.name)
    if member_path.is_absolute() or ".." in member_path.parts:
        raise ValueError(f"Unsafe archive member path: {member.name!r}")
    target = (dest_dir / member_path).resolve()
    resolved_dest = dest_dir.resolve()
    if target != resolved_dest and resolved_dest not in target.parents:
        raise ValueError(f"Archive member escapes destination: {member.name!r}")
    if member.issym() or member.islnk():
        link_path = Path(member.linkname)
        if link_path.is_absolute():
            raise ValueError(f"Unsafe absolute symlink/hardlink in archive: {member.name!r} -> {member.linkname!r}")
        link_target = (target.parent / link_path).resolve() if member.issym() else (resolved_dest / link_path).resolve()
        if link_target != resolved_dest and resolved_dest not in link_target.parents:
            raise ValueError(f"Archive link escapes destination: {member.name!r} -> {member.linkname!r}")


def _ensure_executable(path: Path) -> None:
    if path.is_file() and not path.is_symlink():
        mode = path.stat().st_mode
        if (mode & 0o111) == 0:
            path.chmod(mode | 0o755)


def extract_archive(archive_path: Path, dest_dir: Path) -> Path:
    """Extract a .tar.gz / .tar.xz / .tar archive safely and return the unpacked app root."""
    with tarfile.open(archive_path, "r:*") as tf:
        if hasattr(tarfile, "tar_filter"):
            tf.extractall(dest_dir, filter="tar")
        else:
            for member in tf.getmembers():
                _validate_tar_member(member, dest_dir)
            tf.extractall(dest_dir)

    root: Path | None = None
    if find_main_binary(dest_dir) is not None:
        root = dest_dir
    else:
        subdirs = [p for p in dest_dir.iterdir() if p.is_dir()]
        for sub in subdirs:
            if find_main_binary(sub) is not None:
                root = sub
                break

    if root is None:
        raise ValueError(f"Extracted archive {archive_path} does not contain an 'antigravity' executable.")

    binary = find_main_binary(root)
    assert binary is not None
    _ensure_executable(binary)
    for helper_name in ("chrome_crashpad_handler", "chrome-sandbox"):
        _ensure_executable(root / helper_name)

    return root


def _parse_png_dimensions(data: bytes) -> tuple[int, int] | None:
    """Return (width, height) from a PNG IHDR chunk, or None if not a valid PNG."""
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    if data[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0:
        return None
    return width, height


def _score_icon_candidate(rel_path: str, ext: str, dims: tuple[int, int] | None) -> tuple[int, int, int]:
    """Score icon candidates; higher is better."""
    lower = rel_path.lower()
    name_score = 0
    if "antigravity" in lower:
        name_score += 3
    if "icon" in lower:
        name_score += 2
    if "logo" in lower:
        name_score += 1

    if ext == ".png" and dims is not None:
        w, h = dims
        is_square = 1 if w == h else 0
        size_score = min(w, h)
        # Prefer high-res PNGs (>= 64px) over SVG, and square over non-square
        tier = 2 if size_score >= 64 else 0
        return (tier, is_square * 10000 + size_score, name_score)
    if ext == ".svg":
        return (1, 0, name_score)
    return (-1, 0, 0)


def extract_best_icon(app_dir: Path) -> tuple[bytes, str, tuple[int, int] | None] | None:
    """Find the best PNG or SVG icon in loose resources/ or resources/app.asar."""
    candidates: list[tuple[tuple[int, int, int], bytes, str, tuple[int, int] | None]] = []
    keywords = ("icon", "logo", "antigravity")

    resources_dir = app_dir / "resources"
    if resources_dir.is_dir():
        for path in resources_dir.rglob("*"):
            if not path.is_file():
                continue
            ext = path.suffix.lower()
            if ext not in (".png", ".svg"):
                continue
            rel = path.relative_to(resources_dir).as_posix()
            if not any(k in rel.lower() for k in keywords):
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            dims = _parse_png_dimensions(data) if ext == ".png" else None
            if ext == ".png" and dims is None:
                continue
            score = _score_icon_candidate(rel, ext, dims)
            candidates.append((score, data, ext, dims))

    asar_path = resources_dir / "app.asar"
    if asar_path.is_file():
        try:
            header, data_offset = read_asar_header(asar_path)
            for rel, _entry in _iter_asar_files(header):
                lower = rel.lower()
                ext = ".png" if lower.endswith(".png") else (".svg" if lower.endswith(".svg") else "")
                if not ext or not any(k in lower for k in keywords):
                    continue
                data = read_asar_file(asar_path, header, data_offset, rel)
                if data is None:
                    continue
                dims = _parse_png_dimensions(data) if ext == ".png" else None
                if ext == ".png" and dims is None:
                    continue
                score = _score_icon_candidate(rel, ext, dims)
                candidates.append((score, data, ext, dims))
        except (OSError, ValueError, struct.error):
            pass

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    _score, best_data, best_ext, best_dims = candidates[0]
    return best_data, best_ext, best_dims


def _xdg_data_home() -> Path:
    env_val = os.environ.get("XDG_DATA_HOME", "").strip()
    if env_val:
        return Path(env_val).expanduser()
    return Path.home() / ".local" / "share"


def _quote_desktop_exec_arg(path: Path) -> str:
    """Quote an executable path for a .desktop Exec= entry per FreeDesktop spec."""
    s = str(path)
    if any(ch in s for ch in (' ', '\t', '\n', '"', "'", '\\', '$', '`', '&', '|', ';', '<', '>', '(', ')')):
        escaped = s.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
        return f'"{escaped}"'
    return s


def _determine_wm_class(app_dir: Path) -> str:
    """Determine StartupWMClass from package.json metadata."""
    pkg = read_package_json(app_dir)
    if pkg:
        desktop_name = pkg.get("desktopName")
        if isinstance(desktop_name, str) and desktop_name.strip():
            wm = desktop_name.strip()
            if wm.endswith(".desktop"):
                wm = wm[: -len(".desktop")]
            if wm:
                return wm
        for key in ("productName", "name"):
            val = pkg.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return "Antigravity"


def _write_text_atomic(dest: Path, content: str) -> None:
    """Write text atomically using a temporary file in the destination directory."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", dir=dest.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        tmp_path.chmod(0o644)
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def install_desktop_integration(
    app_dir: Path,
    desktop_file: Path,
    bin_dir: Path,
    create_symlink: bool,
    extra_args: str | None = None,
) -> dict[str, str | None]:
    """Install icon, .desktop launcher, and optional CLI symlink."""
    binary_path = find_main_binary(app_dir)
    if binary_path is None:
        raise ValueError(f"Main binary not found in {app_dir}")

    # 1. Extract and install icon to XDG hicolor theme
    icon_value: str | None = None
    icon_dest: Path | None = None
    icon_result = extract_best_icon(app_dir)
    hicolor_root = _xdg_data_home() / "icons" / "hicolor"
    if icon_result is not None:
        icon_bytes, icon_ext, dims = icon_result
        if icon_ext == ".png" and dims is not None:
            size_dir = f"{dims[0]}x{dims[1]}"
            icon_dest = hicolor_root / size_dir / "apps" / "antigravity.png"
        else:
            icon_dest = hicolor_root / "scalable" / "apps" / "antigravity.svg"
        icon_dest.parent.mkdir(parents=True, exist_ok=True)
        icon_dest.write_bytes(icon_bytes)
        icon_dest.chmod(0o644)
        icon_value = "antigravity"

        if shutil.which("gtk-update-icon-cache"):
            subprocess.run(
                ["gtk-update-icon-cache", "-f", "-t", str(hicolor_root)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )

    # 2. Write .desktop file
    wm_class = _determine_wm_class(app_dir)
    exec_parts = [_quote_desktop_exec_arg(binary_path)]
    if extra_args and extra_args.strip():
        exec_parts.append(extra_args.strip())
    exec_parts.append("%U")
    exec_line = " ".join(exec_parts)

    lines = [
        "[Desktop Entry]",
        "Name=Antigravity",
        "Comment=Google Antigravity",
        f"Exec={exec_line}",
    ]
    if icon_value:
        lines.append(f"Icon={icon_value}")
    lines.extend([
        "Terminal=false",
        "Type=Application",
        "Categories=Development;IDE;",
        "MimeType=x-scheme-handler/antigravity;",
        "StartupNotify=true",
        f"StartupWMClass={wm_class}",
    ])
    _write_text_atomic(desktop_file, "\n".join(lines) + "\n")

    if shutil.which("update-desktop-database"):
        subprocess.run(
            ["update-desktop-database", str(desktop_file.parent)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )

    # 3. Create or update CLI symlink
    symlink_path: str | None = None
    if create_symlink:
        bin_dir.mkdir(parents=True, exist_ok=True)
        link_dest = bin_dir / "antigravity"
        if link_dest.exists() and not link_dest.is_symlink():
            print(
                f"Warning: {link_dest} exists and is a regular file; skipping symlink creation.",
                file=sys.stderr,
            )
        else:
            if link_dest.is_symlink() or link_dest.exists():
                link_dest.unlink()
            link_dest.symlink_to(binary_path)
            symlink_path = str(link_dest)

    return {
        "desktop_file": str(desktop_file),
        "icon_file": str(icon_dest) if icon_dest else None,
        "wm_class": wm_class,
        "symlink": symlink_path,
    }


def _write_install_metadata(
    install_dir: Path,
    version: str | None,
    release: str | None,
    arch: str,
    url: str | None,
) -> None:
    payload = {
        "version": version,
        "release": release,
        "arch": arch,
        "url": url,
    }
    _write_text_atomic(install_dir / METADATA_FILENAME, json.dumps(payload, indent=2) + "\n")


def _atomic_swap_install(payload_root: Path, install_dir: Path) -> None:
    """Replace install_dir with payload_root atomically on the same filesystem, rolling back on error."""
    install_dir.parent.mkdir(parents=True, exist_ok=True)
    backup_dir: Path | None = None

    if install_dir.exists():
        backup_dir = Path(
            tempfile.mkdtemp(prefix=f".{install_dir.name}.backup.", dir=install_dir.parent)
        )
        # Remove empty mkdtemp dir so os.replace/shutil.move puts old install_dir at backup_dir
        backup_dir.rmdir()
        shutil.move(str(install_dir), str(backup_dir))

    try:
        shutil.move(str(payload_root), str(install_dir))
    except Exception:
        if backup_dir is not None and backup_dir.exists() and not install_dir.exists():
            shutil.move(str(backup_dir), str(install_dir))
        raise
    else:
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)


def _ensure_desktop_if_missing(
    installed: InstalledInfo,
    desktop_file: Path,
    bin_dir: Path,
    create_symlink: bool,
    extra_args: str | None,
) -> None:
    need_desktop = not desktop_file.is_file()
    link_dest = bin_dir / "antigravity"
    need_symlink = create_symlink and not link_dest.exists() and not link_dest.is_symlink()
    if need_desktop or need_symlink:
        info = install_desktop_integration(
            installed.install_dir,
            desktop_file=desktop_file,
            bin_dir=bin_dir,
            create_symlink=create_symlink,
            extra_args=extra_args,
        )
        print(f"Updated desktop integration: {info['desktop_file']}")


def _report_running_and_abort(running: list[tuple[int, str]]) -> int:
    print("Refusing to install/upgrade while Antigravity is running:", file=sys.stderr)
    for pid, exe in running:
        print(f"  PID {pid}: {exe}", file=sys.stderr)
    print("Please close Antigravity and re-run this script.", file=sys.stderr)
    return EXIT_RUNNING


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Install, upgrade, and integrate the Antigravity Linux desktop UI with GNOME.",
    )
    parser.add_argument(
        "--install-dir",
        type=Path,
        default=DEFAULT_INSTALL_DIR,
        help=f"Installation directory (default: {DEFAULT_INSTALL_DIR})",
    )
    parser.add_argument(
        "--desktop-file",
        type=Path,
        default=DEFAULT_DESKTOP_FILE,
        help=f"Path to .desktop launcher (default: {DEFAULT_DESKTOP_FILE})",
    )
    parser.add_argument(
        "--bin-dir",
        type=Path,
        default=DEFAULT_BIN_DIR,
        help=f"Directory for CLI symlink (default: {DEFAULT_BIN_DIR})",
    )
    parser.add_argument(
        "--no-symlink",
        action="store_true",
        help="Do not create an 'antigravity' symlink in --bin-dir",
    )
    parser.add_argument(
        "--arch",
        choices=("linux-x64", "linux-arm"),
        default=None,
        help="Target Linux architecture (default: auto-detected)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check installed vs latest version without downloading or modifying anything",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Reinstall even if already at the latest version (still aborts if running)",
    )
    parser.add_argument(
        "--archive",
        type=Path,
        default=None,
        help="Install/upgrade from a local .tar.gz or .tar.xz archive instead of downloading",
    )
    parser.add_argument(
        "--extra-args",
        default=None,
        help="Extra CLI flags appended to Exec= in the .desktop file (e.g. '--ozone-platform-hint=auto')",
    )
    parser.add_argument(
        "--download-url",
        default=DEFAULT_DOWNLOAD_URL,
        help=argparse.SUPPRESS,
    )
    return parser


def _normalize_extra_args(argv: list[str]) -> list[str]:
    """Allow `--extra-args "--flag"` without argparse mistaking the value for an option."""
    normalized: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--extra-args" and i + 1 < len(argv):
            normalized.append(f"--extra-args={argv[i + 1]}")
            i += 2
        else:
            normalized.append(tok)
            i += 1
    return normalized


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    args = parser.parse_args(_normalize_extra_args(raw_argv))

    install_dir = args.install_dir.expanduser().resolve()
    desktop_file = args.desktop_file.expanduser()
    bin_dir = args.bin_dir.expanduser()
    create_symlink = not args.no_symlink

    try:
        arch = args.arch or detect_arch()
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_ERROR

    installed = inspect_installed(install_dir)
    release_info: ReleaseInfo | None = None

    if args.archive is None:
        try:
            html = fetch_text(args.download_url)
            release_info = parse_download_page(html, arch=arch, page_url=args.download_url)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print(f"Error fetching release metadata: {exc}", file=sys.stderr)
            return EXIT_ERROR

        should_install, reason = compare_versions(
            installed,
            latest_version=release_info.version,
            latest_release=release_info.release,
        )

        if args.check:
            inst_label = installed.version if (installed and installed.version) else ("unknown" if installed else "not installed")
            latest_label = release_info.version or release_info.release or "unknown"
            print(f"Installed: {inst_label}")
            print(f"Latest:    {latest_label} ({arch})")
            print(reason)
            return EXIT_UPDATE_AVAILABLE if should_install else EXIT_OK

        if not should_install and not args.force:
            print(reason)
            _ensure_desktop_if_missing(
                installed,
                desktop_file=desktop_file,
                bin_dir=bin_dir,
                create_symlink=create_symlink,
                extra_args=args.extra_args,
            )
            return EXIT_OK
    else:
        archive_path = args.archive.expanduser().resolve()
        if not archive_path.is_file():
            print(f"Error: archive not found: {archive_path}", file=sys.stderr)
            return EXIT_ERROR
        if args.check:
            print("Error: --check cannot be combined with --archive.", file=sys.stderr)
            return EXIT_ERROR

    # Pre-download check when replacing an existing install
    if installed is not None:
        running = find_running_antigravity(install_dir)
        if running:
            return _report_running_and_abort(running)

    install_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".antigravity-staging-", dir=install_dir.parent) as tmp_str:
        staging_dir = Path(tmp_str)
        extract_dir = staging_dir / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)

        if args.archive is not None:
            local_archive = args.archive.expanduser().resolve()
            print(f"Extracting {local_archive}...")
            payload_root = extract_archive(local_archive, extract_dir)
        else:
            assert release_info is not None
            suffix = ".tar.xz" if release_info.url.lower().endswith(".tar.xz") else ".tar.gz"
            archive_dest = staging_dir / f"Antigravity{suffix}"
            print(f"Downloading Antigravity {release_info.version or ''} ({arch})...")
            try:
                download_file(release_info.url, archive_dest)
            except (urllib.error.URLError, OSError) as exc:
                print(f"Error downloading archive: {exc}", file=sys.stderr)
                return EXIT_ERROR
            print("Extracting archive...")
            payload_root = extract_archive(archive_dest, extract_dir)

        pkg = read_package_json(payload_root)
        pkg_version = pkg.get("version").strip().lstrip("vV") if (pkg and isinstance(pkg.get("version"), str)) else None
        target_version = (release_info.version if release_info else None) or pkg_version
        target_release = release_info.release if release_info else None

        if args.archive is not None and installed is not None and not args.force:
            should_install, reason = compare_versions(
                installed,
                latest_version=target_version,
                latest_release=target_release,
            )
            if not should_install:
                print(reason)
                _ensure_desktop_if_missing(
                    installed,
                    desktop_file=desktop_file,
                    bin_dir=bin_dir,
                    create_symlink=create_symlink,
                    extra_args=args.extra_args,
                )
                return EXIT_OK

        # Re-check running processes immediately before atomic swap
        running = find_running_antigravity(install_dir)
        if running:
            return _report_running_and_abort(running)

        _atomic_swap_install(payload_root, install_dir)
        _write_install_metadata(
            install_dir,
            version=target_version,
            release=target_release,
            arch=arch,
            url=release_info.url if release_info else None,
        )

    integration = install_desktop_integration(
        install_dir,
        desktop_file=desktop_file,
        bin_dir=bin_dir,
        create_symlink=create_symlink,
        extra_args=args.extra_args,
    )

    action = "Upgraded" if installed is not None else "Installed"
    ver_display = target_version or "unknown version"
    print(f"{action} Antigravity ({ver_display}) in {install_dir}")
    print(f"Desktop entry: {integration['desktop_file']} (StartupWMClass={integration['wm_class']})")
    if integration["icon_file"]:
        print(f"Icon installed: {integration['icon_file']}")
    if integration["symlink"]:
        print(f"CLI symlink:    {integration['symlink']}")

    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
