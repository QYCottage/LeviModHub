"""Unit tests for icon validation, schema validation, and catalog generation."""

from __future__ import annotations

import io
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_catalog  # noqa: E402
import icon_validator  # noqa: E402
import schema_validator  # noqa: E402


def _make_pillow_bytes(fmt: str, size: tuple[int, int] = (64, 64)) -> bytes:
    buf = io.BytesIO()
    mode = "RGB" if fmt == "JPEG" else "RGBA"
    Image.new(mode, size, (30, 144, 255)).save(buf, format=fmt)
    return buf.getvalue()


def _box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + box_type + payload


def _make_jxl_container_bytes() -> bytes:
    jxl_sig = b"\x00\x00\x00\x0cJXL \r\n\x87\n"
    ftyp = _box(b"ftyp", b"jxl \x00\x00\x00\x00jxl ")
    jxlc = _box(b"jxlc", b"\xff\x0a" + b"\x00" * 32)
    return jxl_sig + ftyp + jxlc


class FakeHttpClient:
    """In-memory mock HttpClient for deterministic builder tests."""

    def __init__(self, json_map=None, text_map=None, redirects=None):
        self.json_map = json_map or {}
        self.text_map = text_map or {}
        self.redirects = redirects or {}
        self.requested_urls = []

    def get_json(self, url: str, *, use_token: bool = False):
        self.requested_urls.append(url)
        if url not in self.json_map:
            raise build_catalog.ResourceNotFound(url)
        return self.json_map[url], self.redirects.get(url, [])

    def get_text(self, url: str) -> str:
        self.requested_urls.append(url)
        if url not in self.text_map:
            raise build_catalog.ResourceNotFound(url)
        return self.text_map[url]


class IconValidatorTests(unittest.TestCase):
    def test_valid_png_jpeg_webp_avif_and_jxl(self):
        for fmt_name, pil_fmt, ext in [
            ("png", "PNG", ".png"),
            ("jpeg", "JPEG", ".jpg"),
            ("webp", "WEBP", ".webp"),
            ("avif", "AVIF", ".avif"),
        ]:
            data = _make_pillow_bytes(pil_fmt, (64, 64))
            res = icon_validator.validate_icon_bytes(
                data, f"icon{ext}", expected_ext=ext, run_clamav=False
            )
            self.assertTrue(res.ok, f"{fmt_name} failed: {res.errors}")
            self.assertEqual(res.detected_format, fmt_name)
            self.assertEqual((res.width, res.height), (64, 64))

        jxl_container = _make_jxl_container_bytes()
        jxl_res = icon_validator.validate_icon_bytes(
            jxl_container, "icon.jxl", expected_ext=".jxl", run_clamav=False, require_all_decoders=False
        )
        self.assertTrue(jxl_res.ok, f"JXL container failed: {jxl_res.errors}")
        self.assertEqual(jxl_res.detected_format, "jpegxl")

        jxl_codestream = b"\xff\x0a" + b"\x00" * 32
        jxl_cs_res = icon_validator.validate_icon_bytes(
            jxl_codestream, "icon.jxl", expected_ext=".jxl", run_clamav=False, require_all_decoders=False
        )
        self.assertTrue(jxl_cs_res.ok, f"JXL codestream failed: {jxl_cs_res.errors}")
        self.assertEqual(jxl_cs_res.detected_format, "jpegxl")

    def test_rejects_polyglot_trailing_bytes_and_scripts(self):
        png_trailing = _make_pillow_bytes("PNG") + b"EXTRA_TRAILING"
        res_png_trailing = icon_validator.validate_icon_bytes(png_trailing, "bad_tail.png", expected_ext=".png", run_clamav=False)
        self.assertFalse(res_png_trailing.ok)
        self.assertIn("trailing bytes", " ".join(res_png_trailing.errors).lower())

        png_polyglot = _make_pillow_bytes("PNG") + b"PK\x03\x04evil"
        res_png = icon_validator.validate_icon_bytes(png_polyglot, "bad.png", expected_ext=".png", run_clamav=False)
        self.assertFalse(res_png.ok)
        self.assertIn("embedded executable or archive", " ".join(res_png.errors).lower())

        webp_polyglot = _make_pillow_bytes("WEBP") + b"TRAILING"
        res_webp = icon_validator.validate_icon_bytes(webp_polyglot, "bad.webp", expected_ext=".webp", run_clamav=False)
        self.assertFalse(res_webp.ok)

        jpeg_polyglot = _make_pillow_bytes("JPEG") + b"\x00" * 32
        res_jpeg = icon_validator.validate_icon_bytes(jpeg_polyglot, "bad.jpg", expected_ext=".jpg", run_clamav=False)
        self.assertFalse(res_jpeg.ok)

        avif_polyglot = _make_pillow_bytes("AVIF") + b"EXTRABYTES"
        res_avif = icon_validator.validate_icon_bytes(avif_polyglot, "bad.avif", expected_ext=".avif", run_clamav=False)
        self.assertFalse(res_avif.ok)

        svg_fake = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
        res_svg = icon_validator.validate_icon_bytes(svg_fake, "fake.png", expected_ext=".png", run_clamav=False)
        self.assertFalse(res_svg.ok)

    def test_rejects_undersized_and_oversized_dimensions(self):
        tiny = _make_pillow_bytes("PNG", (16, 16))
        self.assertFalse(icon_validator.validate_icon_bytes(tiny, "tiny.png", run_clamav=False).ok)

        huge = _make_pillow_bytes("PNG", (1200, 1200))
        self.assertFalse(icon_validator.validate_icon_bytes(huge, "huge.png", run_clamav=False).ok)

    def test_clamav_infected_fails(self):
        png = _make_pillow_bytes("PNG", (64, 64))
        fake_proc = mock.Mock(returncode=1, stdout="stream: Eicar-Signature FOUND\n", stderr="")
        with mock.patch("icon_validator.shutil.which", return_value="/usr/bin/clamscan"), mock.patch(
            "icon_validator.subprocess.run", return_value=fake_proc
        ):
            res = icon_validator.validate_icon_bytes(png, "icon.png", run_clamav=True, require_clamav=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.clamav_status, "infected")


class SchemaValidatorTests(unittest.TestCase):
    def test_repo_mods_have_zero_schema_errors(self):
        errors, _ = schema_validator.validate_all_mod_files(ROOT / "mods")
        self.assertEqual(errors, [])

    def test_rejects_bool_max_releases_and_invalid_dates(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "sample"
            mod_dir.mkdir()
            mod_file = mod_dir / "mod.json"
            mod_file.write_text(
                json.dumps({
                    "id": "sample",
                    "provider": "github",
                    "repository": "owner/repo",
                    "max_releases": True,
                }) + "\n",
                encoding="utf-8",
            )
            errors, _ = schema_validator.validate_mod_registration_file(mod_file)
            self.assertTrue(any("max_releases" in e for e in errors))

            mod_file.write_text(
                json.dumps({
                    "id": "sample",
                    "name": "Sample",
                    "author": "Dev",
                    "description": "Desc",
                    "releases": [{
                        "version": "1.0.0",
                        "minecraft_versions": ["not-a-ver"],
                        "download_type": "direct",
                        "download_url": "https://example.com/a.levipack",
                        "published_at": "2026-10-01",
                    }],
                }) + "\n",
                encoding="utf-8",
            )
            errors, _ = schema_validator.validate_mod_registration_file(mod_file)
            self.assertTrue(any("published_at" in e for e in errors))
            self.assertTrue(any("minecraft_versions" in e for e in errors))


class CatalogBuilderTests(unittest.TestCase):
    def test_github_overrides_and_fallbacks_preserve_compat_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "testmod"
            mod_dir.mkdir()
            (mod_dir / "icon.webp").write_bytes(_make_pillow_bytes("WEBP", (64, 64)))
            mod_json = mod_dir / "mod.json"
            mod_json.write_text(
                json.dumps({
                    "id": "testmod",
                    "provider": "github",
                    "repository": "dev/testmod",
                    "manifest_mode": "tag_then_fallback",
                    "fallback_refs": ["main", "master"],
                    "override_mode": "override",
                    "info": {
                        "summary": "Custom hub summary",
                        "tags": ["Utility"],
                        "license": "MIT",
                    },
                    "release_assets": {
                        "abis": {"test-arm64.so": "arm64-v8a"},
                    },
                }) + "\n",
                encoding="utf-8",
            )

            releases_url = "https://api.github.com/repos/dev/testmod/releases?per_page=20"
            manifest_url = "https://raw.githubusercontent.com/dev/testmod/main/levimod.json"
            fake_http = FakeHttpClient(
                json_map={
                    releases_url: [
                        {
                            "tag_name": "v1.2.0",
                            "published_at": "2026-11-01T10:00:00Z",
                            "html_url": "https://github.com/dev/testmod/releases/tag/v1.2.0",
                            "body": "Release body changelog",
                            "prerelease": False,
                            "assets": [
                                {
                                    "name": "test-arm64.so",
                                    "browser_download_url": "https://github.com/dev/testmod/releases/download/v1.2.0/test-arm64.so",
                                    "size": 4096,
                                    "digest": "sha256:" + "a" * 64,
                                }
                            ],
                        }
                    ]
                },
                text_map={
                    manifest_url: json.dumps({
                        "schema_version": 1,
                        "id": "testmod",
                        "version": "1.2.0",
                        "minecraft_versions": ["1.26.5X.X"],
                        "info": {
                            "name": "Test Mod",
                            "author": "Dev",
                            "description": "Full explanation of test mod.",
                            "summary": "Upstream summary",
                        },
                    })
                },
            )

            mod, rep = build_catalog.process_single_mod(
                mod_json,
                {},
                fake_http,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                strict=True,
                reuse_immutable=True,
                validate_icons=False,
                require_clamav=False,
                require_all_decoders=False,
            )
            self.assertEqual(rep.status, "ok")
            self.assertIsNotNone(mod)
            # Legacy fields intact
            self.assertEqual(mod["id"], "testmod")
            self.assertEqual(mod["name"], "Test Mod")
            self.assertEqual(mod["summary"], "Custom hub summary")
            self.assertEqual(mod["icon_url"], "https://raw.githubusercontent.com/me/LeviModHub/main/mods/testmod/icon.webp")
            self.assertEqual(mod["legacy_names"], [])
            # Additive fields present
            self.assertEqual(mod["license"], "MIT")
            self.assertEqual(mod["latest_version"], "1.2.0")
            self.assertEqual(mod["releases"][0]["assets"][0]["abi"], "arm64-v8a")

    def test_mod_json_only_and_immutable_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "puregh"
            mod_dir.mkdir()
            mod_json = mod_dir / "mod.json"
            mod_json.write_text(
                json.dumps({
                    "id": "puregh",
                    "provider": "github",
                    "repository": "dev/puregh",
                    "manifest_mode": "mod_json_only",
                    "minecraft_versions": [">=1.26.45.1"],
                    "info": {
                        "name": "Pure GitHub",
                        "author": "Dev",
                        "description": "Works without levimod.json in upstream repo.",
                    },
                }) + "\n",
                encoding="utf-8",
            )
            releases_url = "https://api.github.com/repos/dev/puregh/releases?per_page=20"
            fake_http = FakeHttpClient(
                json_map={
                    releases_url: [
                        {
                            "tag_name": "v2.0.0",
                            "published_at": "2026-11-10T00:00:00Z",
                            "html_url": "https://github.com/dev/puregh/releases/tag/v2.0.0",
                            "body": "v2 release notes",
                            "assets": [
                                {
                                    "name": "Pure.levipack",
                                    "browser_download_url": "https://github.com/dev/puregh/releases/download/v2.0.0/Pure.levipack",
                                }
                            ],
                        }
                    ]
                }
            )
            mod, rep = build_catalog.process_single_mod(
                mod_json,
                {},
                fake_http,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                strict=True,
                reuse_immutable=True,
                validate_icons=False,
                require_clamav=False,
                require_all_decoders=False,
            )
            self.assertEqual(rep.status, "ok")
            self.assertEqual(mod["releases"][0]["version"], "2.0.0")
            self.assertEqual(mod["releases"][0]["changelog"], "v2 release notes")
            self.assertEqual(len(fake_http.requested_urls), 1)

    def test_url_provider_inline_releases(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "urlmod"
            mod_dir.mkdir()
            mod_json = mod_dir / "mod.json"
            mod_json.write_text(
                json.dumps({
                    "id": "urlmod",
                    "provider": "url",
                    "metadata_url": "https://example.com/levimod.json",
                }) + "\n",
                encoding="utf-8",
            )
            fake_http = FakeHttpClient(
                text_map={
                    "https://example.com/levimod.json": json.dumps({
                        "schema_version": 1,
                        "id": "urlmod",
                        "info": {
                            "name": "URL Mod",
                            "author": "Dev",
                            "description": "Inline releases list.",
                        },
                        "releases": [
                            {
                                "version": "1.1.0",
                                "minecraft_versions": ["1.26.52.3"],
                                "published_at": "2026-11-12T00:00:00Z",
                                "download": {"type": "direct", "url": "https://example.com/u11.levipack"},
                            },
                            {
                                "version": "1.0.0",
                                "minecraft_versions": ["1.26.45.1"],
                                "published_at": "2026-10-01T00:00:00Z",
                                "download": {"type": "browser", "url": "https://example.com/u10"},
                            },
                        ],
                    })
                }
            )
            mod, rep = build_catalog.process_single_mod(
                mod_json,
                {},
                fake_http,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                strict=True,
                reuse_immutable=True,
                validate_icons=False,
                require_clamav=False,
                require_all_decoders=False,
            )
            self.assertEqual(rep.status, "ok")
            self.assertEqual([r["version"] for r in mod["releases"]], ["1.1.0", "1.0.0"])

    def test_repo_redirect_detected_in_strict_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "moved"
            mod_dir.mkdir()
            mod_json = mod_dir / "mod.json"
            mod_json.write_text(
                json.dumps({
                    "id": "moved",
                    "provider": "github",
                    "repository": "old/repo",
                }) + "\n",
                encoding="utf-8",
            )
            releases_url = "https://api.github.com/repos/old/repo/releases?per_page=20"
            repo_url = "https://api.github.com/repos/old/repo"
            fake_http = FakeHttpClient(
                json_map={
                    releases_url: [],
                    repo_url: {"full_name": "new/repo"},
                },
                redirects={releases_url: ["https://api.github.com/repositories/1/releases"]},
            )
            _, rep = build_catalog.process_single_mod(
                mod_json,
                {},
                fake_http,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                strict=True,
                reuse_immutable=True,
                validate_icons=False,
                require_clamav=False,
                require_all_decoders=False,
            )
            self.assertEqual(rep.status, "error")
            self.assertTrue(any("moved to new/repo" in e for e in rep.errors))


if __name__ == "__main__":
    unittest.main()
