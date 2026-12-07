#!/usr/bin/env python3
"""Unit and integration tests for update-antigravity.py."""

from __future__ import annotations

import functools
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import socketserver
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import zlib

SCRIPT_PATH = Path(__file__).resolve().parent / "update-antigravity.py"


def load_updater_module():
    spec = importlib.util.spec_from_file_location("update_antigravity", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


updater = load_updater_module()


def make_png_bytes(width: int, height: int, rgba: tuple[int, int, int, int] = (40, 120, 240, 255)) -> bytes:
    """Construct a minimal valid PNG image with exact IHDR dimensions."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    row = b"\x00" + bytes(rgba) * width
    raw = row * height
    idat = zlib.compress(raw)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def build_asar_bytes(files: dict[str, bytes], unpacked_files: dict[str, bytes] | None = None) -> bytes:
    """Build a valid Electron ASAR binary using Chromium Pickle header layout."""
    tree: dict = {"files": {}}
    data_chunks: list[bytes] = []
    offset = 0

    for rel_path, content in sorted(files.items()):
        parts = rel_path.strip("/").split("/")
        node = tree
        for part in parts[:-1]:
            node = node["files"].setdefault(part, {"files": {}})
        node["files"][parts[-1]] = {"size": len(content), "offset": str(offset)}
        data_chunks.append(content)
        offset += len(content)

    if unpacked_files:
        for rel_path, content in sorted(unpacked_files.items()):
            parts = rel_path.strip("/").split("/")
            node = tree
            for part in parts[:-1]:
                node = node["files"].setdefault(part, {"files": {}})
            node["files"][parts[-1]] = {"size": len(content), "unpacked": True}

    json_bytes = json.dumps(tree, separators=(",", ":")).encode("utf-8")
    pad_len = (4 - (len(json_bytes) % 4)) % 4
    padded_json = json_bytes + (b"\x00" * pad_len)

    # Chromium Pickle:
    # inner pickle: payload_size (uint32) + string_len (uint32) + padded_json
    inner_payload_size = 4 + len(padded_json)
    header_size = 4 + inner_payload_size  # outer value includes inner pickle payload_size field
    header = struct.pack("<IIII", 4, header_size, inner_payload_size, len(json_bytes)) + padded_json
    return header + b"".join(data_chunks)


def build_synthetic_archive(
    dest_archive: Path,
    version: str,
    *,
    compression: str = "gz",
    nested_dir: str | None = None,
    product_name: str = "Antigravity",
    desktop_name: str | None = "Antigravity.desktop",
    extra_files: dict[str, bytes] | None = None,
    use_sleep_binary: bool = False,
) -> None:
    """Create a synthetic Antigravity .tar.gz or .tar.xz archive with real ASAR + PNG."""
    pkg: dict[str, str] = {"name": "antigravity", "version": version, "productName": product_name}
    if desktop_name is not None:
        pkg["desktopName"] = desktop_name

    icon_256 = make_png_bytes(256, 256)
    icon_32 = make_png_bytes(32, 32)
    asar_bytes = build_asar_bytes(
        {
            "package.json": json.dumps(pkg).encode("utf-8"),
            "assets/antigravity-icon.png": icon_256,
            "assets/small-icon.png": icon_32,
        }
    )

    if use_sleep_binary:
        sleep_bin = shutil.which("sleep")
        assert sleep_bin is not None
        antigravity_bin = Path(sleep_bin).read_bytes()
    else:
        antigravity_bin = f"#!/bin/sh\necho Antigravity {version}\n".encode("utf-8")

    entries: dict[str, tuple[bytes, int]] = {
        "antigravity": (antigravity_bin, 0o755),
        "version": (b"34.0.0\n", 0o644),  # Electron runtime version, intentionally distinct from app version
        "chrome-sandbox": (b"#!/bin/sh\nexit 0\n", 0o755),
        "LICENSE.electron.txt": (b"MIT\n", 0o644),
        "resources.pak": (b"pak", 0o644),
        "resources/app.asar": (asar_bytes, 0o644),
    }
    if extra_files:
        for rel, content in extra_files.items():
            entries[rel] = (content, 0o644)

    mode = "w:xz" if compression == "xz" else "w:gz"
    with tarfile.open(dest_archive, mode) as tf:
        for rel, (data, perm) in entries.items():
            arcname = f"{nested_dir}/{rel}" if nested_dir else rel
            info = tarfile.TarInfo(name=arcname)
            info.size = len(data)
            info.mode = perm
            tf.addfile(info, io.BytesIO(data))


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return


class _LocalRepoServer:
    """Context manager serving a temporary directory over http://127.0.0.1:<port>."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._httpd: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def __enter__(self) -> "_LocalRepoServer":
        handler = functools.partial(_QuietHandler, directory=str(self.root))
        self._httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


SAMPLE_HTML = """<!DOCTYPE html>
<html><body>
  <a data-hub-latest-version>v2.38.0</a>
  <a href="https://storage.googleapis.com/antigravity-public/antigravity-hub/2.38.0-4725664708952064/linux-x64/Antigravity.tar.gz"
     data-hub-platform="linux-x64">Download for x64</a>
  <a href="https://storage.googleapis.com/antigravity-public/antigravity-hub/2.38.0-4725664708952064/linux-arm/Antigravity.tar.gz"
     data-hub-platform="linux-arm">Download for ARM64</a>
</body></html>
"""


class TestAntigravityUpdater(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.orig_xdg = os.environ.get("XDG_DATA_HOME")
        self.xdg_data_home = self.tmp_path / "xdg_data"
        os.environ["XDG_DATA_HOME"] = str(self.xdg_data_home)

    def tearDown(self) -> None:
        if self.orig_xdg is None:
            os.environ.pop("XDG_DATA_HOME", None)
        else:
            os.environ["XDG_DATA_HOME"] = self.orig_xdg
        self.tmp.cleanup()

    def test_parse_download_page_sample_and_real_html(self) -> None:
        x64 = updater.parse_download_page(SAMPLE_HTML, "linux-x64")
        self.assertEqual(x64.version, "2.38.0")
        self.assertEqual(x64.release, "2.38.0-4725664708952064")
        self.assertEqual(
            x64.url,
            "https://storage.googleapis.com/antigravity-public/antigravity-hub/2.38.0-4725664708952064/linux-x64/Antigravity.tar.gz",
        )

        arm = updater.parse_download_page(SAMPLE_HTML, "linux-arm")
        self.assertEqual(arm.version, "2.38.0")
        self.assertEqual(arm.release, "2.38.0-4725664708952064")
        self.assertIn("/linux-arm/", arm.url)

        real_html_path = Path("/tmp/antigravity_download.html")
        if real_html_path.is_file():
            real_html = real_html_path.read_text(encoding="utf-8", errors="ignore")
            real_x64 = updater.parse_download_page(real_html, "linux-x64")
            self.assertEqual(real_x64.version, "2.38.0")
            self.assertEqual(real_x64.release, "2.38.0-4725664708952064")
            self.assertTrue(real_x64.url.startswith("https://"))

    def test_compare_versions_edges(self) -> None:
        self.assertGreater(updater.parse_semver("2.10.0"), updater.parse_semver("2.9.0"))
        self.assertGreater(updater.parse_semver("2.38.0"), updater.parse_semver("2.10.0"))

        inst_old = updater.InstalledInfo(
            install_dir=self.tmp_path,
            binary_path=self.tmp_path / "antigravity",
            version="2.9.0",
            release="2.9.0-9999999999999999",
            source="metadata",
        )
        should, _ = updater.compare_versions(inst_old, "2.10.0", "2.10.0-1111111111111111")
        self.assertTrue(should)

        inst_same = updater.InstalledInfo(
            install_dir=self.tmp_path,
            binary_path=self.tmp_path / "antigravity",
            version="2.38.0",
            release="2.38.0-1000",
            source="metadata",
        )
        should_rebuild, _ = updater.compare_versions(inst_same, "2.38.0", "2.38.0-2000")
        self.assertTrue(should_rebuild)
        should_same, _ = updater.compare_versions(inst_same, "2.38.0", "2.38.0-1000")
        self.assertFalse(should_same)

        inst_newer = updater.InstalledInfo(
            install_dir=self.tmp_path,
            binary_path=self.tmp_path / "antigravity",
            version="2.39.0",
            release="2.39.0-1000",
            source="metadata",
        )
        should_downgrade, _ = updater.compare_versions(inst_newer, "2.38.0", "2.38.0-2000")
        self.assertFalse(should_downgrade)

        inst_unknown = updater.InstalledInfo(
            install_dir=self.tmp_path,
            binary_path=self.tmp_path / "antigravity",
            version=None,
            release=None,
            source="unknown",
        )
        should_unknown, _ = updater.compare_versions(inst_unknown, "2.38.0", "2.38.0-2000")
        self.assertTrue(should_unknown)

    def test_asar_reader_packed_and_unpacked_and_icon_selection(self) -> None:
        app_dir = self.tmp_path / "app"
        res_dir = app_dir / "resources"
        unpacked_dir = res_dir / "app.asar.unpacked" / "assets"
        unpacked_dir.mkdir(parents=True)

        pkg_bytes = json.dumps({"name": "antigravity", "version": "2.38.0"}).encode("utf-8")
        big_png = make_png_bytes(512, 512)
        small_png = make_png_bytes(32, 32)
        asar_bytes = build_asar_bytes(
            {
                "package.json": pkg_bytes,
                "assets/small-icon.png": small_png,
            },
            unpacked_files={"assets/antigravity-logo.png": big_png},
        )
        (res_dir / "app.asar").write_bytes(asar_bytes)
        (unpacked_dir / "antigravity-logo.png").write_bytes(big_png)

        pkg = updater.read_package_json(app_dir)
        self.assertIsNotNone(pkg)
        self.assertEqual(pkg["version"], "2.38.0")

        icon_res = updater.extract_best_icon(app_dir)
        self.assertIsNotNone(icon_res)
        data, ext, dims = icon_res
        self.assertEqual(ext, ".png")
        self.assertEqual(dims, (512, 512))
        self.assertEqual(data, big_png)

    def test_fresh_install_xz_flat_and_gz_nested_via_http(self) -> None:
        repo_dir = self.tmp_path / "repo"
        repo_dir.mkdir()

        # 1. Flat .tar.xz install
        xz_path = repo_dir / "antigravity-hub" / "2.38.0-4725664708952064" / "linux-x64" / "Antigravity.tar.xz"
        xz_path.parent.mkdir(parents=True)
        build_synthetic_archive(xz_path, "2.38.0", compression="xz", nested_dir=None)

        with _LocalRepoServer(repo_dir) as srv:
            html_xz = (
                f'<a data-hub-latest-version>v2.38.0</a>'
                f'<a href="{srv.base_url}/antigravity-hub/2.38.0-4725664708952064/linux-x64/Antigravity.tar.xz" '
                f'data-hub-platform="linux-x64">x64</a>'
            )
            (repo_dir / "download_xz.html").write_text(html_xz, encoding="utf-8")

            install_dir_1 = self.tmp_path / "opt" / "ag_xz"
            desktop_1 = self.tmp_path / "apps" / "ag1.desktop"
            bin_1 = self.tmp_path / "bin1"

            rc = updater.main([
                "--install-dir", str(install_dir_1),
                "--desktop-file", str(desktop_1),
                "--bin-dir", str(bin_1),
                "--arch", "linux-x64",
                "--extra-args", "--ozone-platform-hint=auto",
                "--download-url", f"{srv.base_url}/download_xz.html",
            ])
            self.assertEqual(rc, updater.EXIT_OK)

        self.assertTrue((install_dir_1 / "antigravity").is_file())
        self.assertTrue(os.access(install_dir_1 / "antigravity", os.X_OK))
        meta_1 = json.loads((install_dir_1 / updater.METADATA_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(meta_1["version"], "2.38.0")
        self.assertEqual(meta_1["release"], "2.38.0-4725664708952064")

        icon_installed = self.xdg_data_home / "icons" / "hicolor" / "256x256" / "apps" / "antigravity.png"
        self.assertTrue(icon_installed.is_file())

        desktop_txt = desktop_1.read_text(encoding="utf-8")
        self.assertIn(f"Exec={install_dir_1 / 'antigravity'} --ozone-platform-hint=auto %U", desktop_txt)
        self.assertIn("Icon=antigravity", desktop_txt)
        self.assertIn("StartupWMClass=Antigravity", desktop_txt)
        self.assertTrue((bin_1 / "antigravity").is_symlink())
        self.assertEqual((bin_1 / "antigravity").resolve(), (install_dir_1 / "antigravity").resolve())

        # 2. Nested-dir .tar.gz install
        gz_path = repo_dir / "antigravity-hub" / "2.38.0-4725664708952064" / "linux-x64" / "Antigravity.tar.gz"
        build_synthetic_archive(gz_path, "2.38.0", compression="gz", nested_dir="Antigravity-linux-x64")

        with _LocalRepoServer(repo_dir) as srv:
            html_gz = (
                f'<a data-hub-latest-version>v2.38.0</a>'
                f'<a href="{srv.base_url}/antigravity-hub/2.38.0-4725664708952064/linux-x64/Antigravity.tar.gz" '
                f'data-hub-platform="linux-x64">x64</a>'
            )
            (repo_dir / "download_gz.html").write_text(html_gz, encoding="utf-8")

            install_dir_2 = self.tmp_path / "opt" / "ag_gz"
            desktop_2 = self.tmp_path / "apps" / "ag2.desktop"
            bin_2 = self.tmp_path / "bin2"

            rc = updater.main([
                "--install-dir", str(install_dir_2),
                "--desktop-file", str(desktop_2),
                "--bin-dir", str(bin_2),
                "--arch", "linux-x64",
                "--download-url", f"{srv.base_url}/download_gz.html",
            ])
            self.assertEqual(rc, updater.EXIT_OK)

        self.assertTrue((install_dir_2 / "antigravity").is_file())
        self.assertTrue(desktop_2.is_file())

    def test_idempotent_up_to_date_and_missing_desktop_repair(self) -> None:
        repo_dir = self.tmp_path / "repo"
        repo_dir.mkdir()
        gz_path = repo_dir / "antigravity-hub" / "2.38.0-4725664708952064" / "linux-x64" / "Antigravity.tar.gz"
        gz_path.parent.mkdir(parents=True)
        build_synthetic_archive(gz_path, "2.38.0", compression="gz")

        install_dir = self.tmp_path / "opt" / "antigravity"
        desktop = self.tmp_path / "apps" / "antigravity.desktop"
        bin_dir = self.tmp_path / "bin"

        with _LocalRepoServer(repo_dir) as srv:
            (repo_dir / "download.html").write_text(
                f'<a data-hub-latest-version>v2.38.0</a>'
                f'<a href="{srv.base_url}/antigravity-hub/2.38.0-4725664708952064/linux-x64/Antigravity.tar.gz" '
                f'data-hub-platform="linux-x64">x64</a>',
                encoding="utf-8",
            )
            self.assertEqual(
                updater.main([
                    "--install-dir", str(install_dir),
                    "--desktop-file", str(desktop),
                    "--bin-dir", str(bin_dir),
                    "--arch", "linux-x64",
                    "--download-url", f"{srv.base_url}/download.html",
                ]),
                updater.EXIT_OK,
            )

            marker = install_dir / "sentinel.txt"
            marker.write_text("keep-me", encoding="utf-8")
            desktop.unlink()

            # Remove archive so a download attempt would fail
            gz_path.unlink()
            rc = updater.main([
                "--install-dir", str(install_dir),
                "--desktop-file", str(desktop),
                "--bin-dir", str(bin_dir),
                "--arch", "linux-x64",
                "--download-url", f"{srv.base_url}/download.html",
            ])
            self.assertEqual(rc, updater.EXIT_OK)
            self.assertTrue(marker.is_file())
            self.assertTrue(desktop.is_file())

    def test_upgrade_with_metadata_and_from_manual_install_removes_stale_files(self) -> None:
        old_tar = self.tmp_path / "old.tar.gz"
        new_tar = self.tmp_path / "new.tar.gz"
        build_synthetic_archive(old_tar, "2.37.0", compression="gz", extra_files={"stale-old-file.txt": b"old"})
        build_synthetic_archive(new_tar, "2.38.0", compression="gz")

        install_dir = self.tmp_path / "opt" / "antigravity"
        desktop = self.tmp_path / "apps" / "antigravity.desktop"
        bin_dir = self.tmp_path / "bin"

        # Case A: Upgrade from installer-managed 2.37.0
        self.assertEqual(
            updater.main([
                "--install-dir", str(install_dir),
                "--desktop-file", str(desktop),
                "--bin-dir", str(bin_dir),
                "--arch", "linux-x64",
                "--archive", str(old_tar),
            ]),
            updater.EXIT_OK,
        )
        self.assertTrue((install_dir / "stale-old-file.txt").is_file())

        self.assertEqual(
            updater.main([
                "--install-dir", str(install_dir),
                "--desktop-file", str(desktop),
                "--bin-dir", str(bin_dir),
                "--arch", "linux-x64",
                "--archive", str(new_tar),
            ]),
            updater.EXIT_OK,
        )
        self.assertFalse((install_dir / "stale-old-file.txt").exists())
        meta = json.loads((install_dir / updater.METADATA_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(meta["version"], "2.38.0")

        # Case B: Manual install without .antigravity-install.json (detected via app.asar)
        manual_dir = self.tmp_path / "opt" / "manual_ag"
        manual_dir.mkdir(parents=True)
        updater.extract_archive(old_tar, manual_dir)
        self.assertFalse((manual_dir / updater.METADATA_FILENAME).exists())
        detected = updater.inspect_installed(manual_dir)
        self.assertIsNotNone(detected)
        self.assertEqual(detected.version, "2.37.0")
        self.assertEqual(detected.source, "package.json")

        self.assertEqual(
            updater.main([
                "--install-dir", str(manual_dir),
                "--desktop-file", str(desktop),
                "--bin-dir", str(bin_dir),
                "--arch", "linux-x64",
                "--archive", str(new_tar),
            ]),
            updater.EXIT_OK,
        )
        self.assertFalse((manual_dir / "stale-old-file.txt").exists())
        self.assertEqual(updater.inspect_installed(manual_dir).version, "2.38.0")

    def test_running_process_guard_blocks_then_allows_after_exit(self) -> None:
        old_tar = self.tmp_path / "old.tar.gz"
        new_tar = self.tmp_path / "new.tar.gz"
        build_synthetic_archive(old_tar, "2.37.0", compression="gz", use_sleep_binary=True)
        build_synthetic_archive(new_tar, "2.38.0", compression="gz", use_sleep_binary=False)

        install_dir = self.tmp_path / "opt" / "antigravity"
        desktop = self.tmp_path / "apps" / "antigravity.desktop"
        bin_dir = self.tmp_path / "bin"

        self.assertEqual(
            updater.main([
                "--install-dir", str(install_dir),
                "--desktop-file", str(desktop),
                "--bin-dir", str(bin_dir),
                "--arch", "linux-x64",
                "--archive", str(old_tar),
            ]),
            updater.EXIT_OK,
        )

        proc = subprocess.Popen([str(install_dir / "antigravity"), "30"])
        try:
            rc = updater.main([
                "--install-dir", str(install_dir),
                "--desktop-file", str(desktop),
                "--bin-dir", str(bin_dir),
                "--arch", "linux-x64",
                "--archive", str(new_tar),
            ])
            self.assertEqual(rc, updater.EXIT_RUNNING)
            self.assertEqual(updater.inspect_installed(install_dir).version, "2.37.0")
        finally:
            proc.terminate()
            proc.wait(timeout=5)

        rc_after = updater.main([
            "--install-dir", str(install_dir),
            "--desktop-file", str(desktop),
            "--bin-dir", str(bin_dir),
            "--arch", "linux-x64",
            "--archive", str(new_tar),
        ])
        self.assertEqual(rc_after, updater.EXIT_OK)
        self.assertEqual(updater.inspect_installed(install_dir).version, "2.38.0")

    def test_check_flag_exit_codes_without_disk_writes(self) -> None:
        repo_dir = self.tmp_path / "repo"
        repo_dir.mkdir()
        gz_path = repo_dir / "antigravity-hub" / "2.38.0-4725664708952064" / "linux-x64" / "Antigravity.tar.gz"
        gz_path.parent.mkdir(parents=True)
        build_synthetic_archive(gz_path, "2.38.0", compression="gz")

        install_dir = self.tmp_path / "opt" / "antigravity"
        desktop = self.tmp_path / "apps" / "antigravity.desktop"
        bin_dir = self.tmp_path / "bin"

        with _LocalRepoServer(repo_dir) as srv:
            dl_url = f"{srv.base_url}/download.html"
            (repo_dir / "download.html").write_text(
                f'<a data-hub-latest-version>v2.38.0</a>'
                f'<a href="{srv.base_url}/antigravity-hub/2.38.0-4725664708952064/linux-x64/Antigravity.tar.gz" '
                f'data-hub-platform="linux-x64">x64</a>',
                encoding="utf-8",
            )

            # Not installed -> exit 10, nothing created
            rc_missing = updater.main([
                "--install-dir", str(install_dir),
                "--desktop-file", str(desktop),
                "--bin-dir", str(bin_dir),
                "--arch", "linux-x64",
                "--check",
                "--download-url", dl_url,
            ])
            self.assertEqual(rc_missing, updater.EXIT_UPDATE_AVAILABLE)
            self.assertFalse(install_dir.exists())
            self.assertFalse(desktop.exists())

            # Install 2.38.0
            self.assertEqual(
                updater.main([
                    "--install-dir", str(install_dir),
                    "--desktop-file", str(desktop),
                    "--bin-dir", str(bin_dir),
                    "--arch", "linux-x64",
                    "--download-url", dl_url,
                ]),
                updater.EXIT_OK,
            )

            # Now up to date -> exit 0
            rc_ok = updater.main([
                "--install-dir", str(install_dir),
                "--desktop-file", str(desktop),
                "--bin-dir", str(bin_dir),
                "--arch", "linux-x64",
                "--check",
                "--download-url", dl_url,
            ])
            self.assertEqual(rc_ok, updater.EXIT_OK)

    def test_regular_file_at_bin_dir_not_overwritten(self) -> None:
        tar_path = self.tmp_path / "ag.tar.gz"
        build_synthetic_archive(tar_path, "2.38.0", compression="gz")

        install_dir = self.tmp_path / "opt" / "antigravity"
        desktop = self.tmp_path / "apps" / "antigravity.desktop"
        bin_dir = self.tmp_path / "bin"
        bin_dir.mkdir(parents=True)
        existing = bin_dir / "antigravity"
        existing.write_text("#!/bin/sh\necho custom-user-script\n", encoding="utf-8")

        rc = updater.main([
            "--install-dir", str(install_dir),
            "--desktop-file", str(desktop),
            "--bin-dir", str(bin_dir),
            "--arch", "linux-x64",
            "--archive", str(tar_path),
        ])
        self.assertEqual(rc, updater.EXIT_OK)
        self.assertFalse(existing.is_symlink())
        self.assertIn("custom-user-script", existing.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
