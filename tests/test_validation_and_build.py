"""Unit tests for icon validation, normalization, schema checks, retries, and catalog generation."""

from __future__ import annotations

import io
import random
import re
import json
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

from PIL import Image, PngImagePlugin

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_catalog  # noqa: E402
import icon_validator  # noqa: E402
import schema_validator  # noqa: E402


def _make_pillow_bytes(fmt: str, size: tuple[int, int] = (64, 64), **save_kwargs) -> bytes:
    buf = io.BytesIO()
    mode = "RGB" if fmt == "JPEG" else "RGBA"
    Image.new(mode, size, (30, 144, 255)).save(buf, format=fmt, **save_kwargs)
    return buf.getvalue()


def _png_chunk(ctype: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)


class FakeHttpClient:
    """In-memory mock HttpClient for deterministic builder tests."""

    def __init__(self, json_map=None, text_map=None, redirects=None, head_map=None, transient_urls=None, hash_map=None):
        self.json_map = json_map or {}
        self.text_map = text_map or {}
        self.redirects = redirects or {}
        self.head_map = head_map or {}
        self.transient_urls = set(transient_urls or [])
        self.hash_map = hash_map or {}
        self.requested_urls = []

    @staticmethod
    def _page_key(url: str) -> str:
        """Collapse a paged releases URL onto the fixture key used in tests."""
        return re.sub(r"&page=\d+", "", re.sub(r"per_page=\d+", "per_page=20", url))

    def get_json(self, url: str, *, use_token: bool = False, retry_log=None):
        self.requested_urls.append(url)
        if url in self.transient_urls or self._page_key(url) in self.transient_urls:
            raise build_catalog.TransientHttpError(f"HTTP 503 for {url}")
        key = url if url in self.json_map else self._page_key(url)
        if key not in self.json_map:
            raise build_catalog.ResourceNotFound(url)
        return self.json_map[key], self.redirects.get(key, [])

    def get_text(self, url: str, *, retry_log=None) -> str:
        self.requested_urls.append(url)
        if url in self.transient_urls:
            raise build_catalog.TransientHttpError(f"HTTP 503 for {url}")
        if url not in self.text_map:
            raise build_catalog.ResourceNotFound(url)
        return self.text_map[url]

    def compute_sha256(self, url: str, *, retry_log=None) -> str:
        self.requested_urls.append(url)
        if url not in self.hash_map:
            raise build_catalog.ResourceNotFound(url)
        return self.hash_map[url]

    def head_status(self, url: str):
        return self.head_map.get(url, (200, ""))


class IconValidatorTests(unittest.TestCase):
    def test_every_accepted_input_format_is_valid_and_becomes_webp(self):
        """Formats the client cannot draw are accepted as input, then re-encoded."""
        for fmt_name, pil_fmt, ext in [
            ("png", "PNG", ".png"),
            ("jpeg", "JPEG", ".jpg"),
            ("webp", "WEBP", ".webp"),
            ("avif", "AVIF", ".avif"),
            ("gif", "GIF", ".gif"),
            ("tiff", "TIFF", ".tiff"),
            ("bmp", "BMP", ".bmp"),
        ]:
            data = _make_pillow_bytes(pil_fmt, (64, 64))
            res = icon_validator.validate_icon_bytes(data, f"icon{ext}", expected_ext=ext)
            self.assertTrue(res.ok, f"{fmt_name} failed: {res.errors}")
            self.assertEqual(res.detected_format, fmt_name)
            self.assertEqual((res.width, res.height), (64, 64))

            norm = icon_validator.normalize_icon_bytes(data, mode="webp-lossless")
            self.assertEqual(norm.ext, "webp", f"{fmt_name} should be served as WebP")

    def test_preserve_falls_back_to_webp_for_a_format_the_client_cannot_draw(self):
        """Keeping the container is only possible for PNG, JPEG and WebP."""
        avif = _make_pillow_bytes("AVIF", (64, 64))
        norm = icon_validator.normalize_icon_bytes(avif, mode="preserve")
        self.assertEqual(norm.ext, "webp")
        self.assertIn("cannot be preserved", norm.note)

        png = _make_pillow_bytes("PNG", (64, 64))
        kept = icon_validator.normalize_icon_bytes(png, mode="preserve")
        self.assertEqual(kept.ext, "png")
        self.assertEqual(kept.note, "")

    def test_jpeg_xl_is_accepted_and_served_as_webp(self):
        if "JXL" not in Image.OPEN:
            self.skipTest("pillow-jxl-plugin not installed")
        img = Image.new("RGB", (128, 128), (10, 120, 60))
        buf = io.BytesIO()
        img.save(buf, format="JXL")
        data = buf.getvalue()

        res = icon_validator.validate_icon_bytes(data, "icon.jxl")
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.detected_format, "jxl")

        norm = icon_validator.normalize_icon_bytes(data, mode="webp-lossless")
        self.assertEqual(norm.ext, "webp")

    def test_animated_gif_is_still_rejected(self):
        frames = [Image.new("RGB", (64, 64), (i * 40, 0, 0)) for i in range(3)]
        buf = io.BytesIO()
        frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
        res = icon_validator.validate_icon_bytes(buf.getvalue(), "icon.gif")
        self.assertFalse(res.ok)
        self.assertTrue(any("Animated" in e for e in res.errors))

        # Animated PNG (acTL chunk) rejected
        png_bytes = _make_pillow_bytes("PNG", (64, 64))
        ihdr_end = 8 + 4 + 4 + 13 + 4
        apng_bytes = png_bytes[:ihdr_end] + _png_chunk(b"acTL", struct.pack(">II", 2, 0)) + png_bytes[ihdr_end:]
        apng_res = icon_validator.validate_icon_bytes(apng_bytes, "anim.png", expected_ext=".png")
        self.assertFalse(apng_res.ok)
        self.assertIn("animated", " ".join(apng_res.errors).lower())

        # Animated WebP (ANIM chunk) rejected
        buf = io.BytesIO()
        frames = [Image.new("RGBA", (64, 64), (255, 0, 0)), Image.new("RGBA", (64, 64), (0, 255, 0))]
        frames[0].save(buf, format="WEBP", save_all=True, append_images=[frames[1]], duration=100, loop=0)
        awebp_res = icon_validator.validate_icon_bytes(buf.getvalue(), "anim.webp", expected_ext=".webp")
        self.assertFalse(awebp_res.ok)

    def test_normalization_strips_metadata_and_resizes_lossless_webp(self):
        info = PngImagePlugin.PngInfo()
        info.add_text("Comment", "tracking-secret-metadata")
        raw = _make_pillow_bytes("PNG", (1400, 1400), pnginfo=info)

        # Oversized (>1024px) PNG passes cosmetic check and normalizes to <=512px lossless WebP
        val = icon_validator.validate_icon_bytes(raw, "big.png", expected_ext=".png")
        self.assertTrue(val.ok, val.errors)
        self.assertEqual(val.warnings, [])
        self.assertTrue(val.notes)

        norm = icon_validator.normalize_icon_bytes(raw, mode="webp-lossless", max_dim=512)
        self.assertEqual(norm.fmt, "webp")
        self.assertEqual((norm.width, norm.height), (512, 512))
        self.assertNotIn(b"tracking-secret-metadata", norm.data)
        self.assertEqual(len(norm.sha256), 64)
        self.assertEqual(len(norm.dhash), 16)

        # Preserve mode keeps the PNG container but re-encodes from pixels, so
        # the bytes differ while the image is identical.
        small_png = _make_pillow_bytes("PNG", (64, 64))
        pres = icon_validator.normalize_icon_bytes(small_png, mode="preserve")
        self.assertEqual(pres.ext, "png")
        self.assertEqual(pres.fmt, "png")
        self.assertEqual(pres.data[:8], b"\x89PNG\r\n\x1a\n")
        with Image.open(io.BytesIO(pres.data)) as got, Image.open(io.BytesIO(small_png)) as want:
            self.assertEqual(got.convert("RGB").tobytes(), want.convert("RGB").tobytes())
            self.assertEqual(got.mode, "RGB", "an opaque alpha channel is dropped")
        # An oversized source is resized rather than rejected: preserve keeps the
        # container, not the resolution.
        big = icon_validator.normalize_icon_bytes(raw, mode="preserve")
        self.assertEqual(big.ext, "png")
        self.assertLessEqual(max(big.width, big.height), icon_validator.DEFAULT_PRESERVE_MAX_DIM)

        # Output cap rejects overly large encoded result
        with self.assertRaises(ValueError):
            icon_validator.normalize_icon_bytes(small_png, mode="webp-lossless", output_max_bytes=10)

    def test_rejects_polyglot_trailing_bytes_and_scripts(self):
        png_trailing = _make_pillow_bytes("PNG") + b"EXTRA_TRAILING"
        res_png_trailing = icon_validator.validate_icon_bytes(png_trailing, "bad_tail.png", expected_ext=".png")
        self.assertFalse(res_png_trailing.ok)
        self.assertIn("trailing bytes", " ".join(res_png_trailing.errors).lower())

        png_polyglot = _make_pillow_bytes("PNG") + b"PK\x03\x04evil"
        res_png = icon_validator.validate_icon_bytes(png_polyglot, "bad.png", expected_ext=".png")
        self.assertFalse(res_png.ok)

        webp_polyglot = _make_pillow_bytes("WEBP") + b"TRAILING"
        self.assertFalse(icon_validator.validate_icon_bytes(webp_polyglot, "bad.webp", expected_ext=".webp").ok)

        jpeg_polyglot = _make_pillow_bytes("JPEG") + b"\x00" * 32
        self.assertFalse(icon_validator.validate_icon_bytes(jpeg_polyglot, "bad.jpg", expected_ext=".jpg").ok)

        svg_fake = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
        self.assertFalse(icon_validator.validate_icon_bytes(svg_fake, "fake.png", expected_ext=".png").ok)

    def test_url_timeout_handled_without_raising(self):
        with mock.patch("icon_validator._HTTPS_OPENER.open", side_effect=TimeoutError("timed out")):
            res = icon_validator.validate_icon_url("https://example.com/icon.png")
        self.assertFalse(res.ok)
        self.assertIn("timed out", " ".join(res.errors).lower())

class HttpClientTests(unittest.TestCase):
    def test_retries_on_503_and_succeeds(self):
        client = build_catalog.HttpClient(max_retries=3)
        resp_503 = mock.Mock(status_code=503, headers={}, text="unavailable")
        resp_200 = mock.Mock(
            status_code=200,
            headers={},
            history=[],
            url="https://example.com/ok",
        )
        resp_200.iter_content.return_value = [b'{"ok":true}']

        with mock.patch.object(client._session, "get", side_effect=[resp_503, resp_503, resp_200]), mock.patch(
            "build_catalog.time.sleep"
        ) as sleep_mock:
            data, _ = client.get_json("https://example.com/ok")

        self.assertEqual(data, {"ok": True})
        self.assertEqual(sleep_mock.call_count, 2)
        client.close()

    def test_does_not_retry_404(self):
        client = build_catalog.HttpClient(max_retries=3)
        resp_404 = mock.Mock(status_code=404, headers={})
        with mock.patch.object(client._session, "get", return_value=resp_404) as get_mock:
            with self.assertRaises(build_catalog.ResourceNotFound):
                client.get_bytes("https://example.com/missing")
        self.assertEqual(get_mock.call_count, 1)
        client.close()


class SchemaValidatorTests(unittest.TestCase):
    def test_repo_mods_have_zero_schema_errors_and_warnings(self):
        errors, warnings = schema_validator.validate_all_mod_files(ROOT / "mods")
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_version_patterns_and_mcmod_extension(self):
        self.assertIsNotNone(schema_validator.MC_VERSION_PATTERN.fullmatch("1.26.5*"))
        self.assertIsNotNone(schema_validator.MC_VERSION_PATTERN.fullmatch("1.26.5X.X"))
        self.assertIsNotNone(schema_validator.MC_VERSION_PATTERN.fullmatch(">=1.26.45.1"))
        self.assertIsNone(schema_validator.MC_VERSION_PATTERN.fullmatch(">=1.26.45.1-beta"))
        self.assertIn(".mcmod", schema_validator.ALLOWED_DIRECT_EXTENSIONS)


class CatalogBuilderTests(unittest.TestCase):
    def test_github_overrides_derivables_and_normalized_icon(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "testmod"
            mod_dir.mkdir()
            (mod_dir / "icon.png").write_bytes(_make_pillow_bytes("PNG", (64, 64)))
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
            out_dir = Path(tmp) / "dist"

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
                        "minecraft_versions": ["1.26.5*"],
                        "info": {
                            "name": "Test Mod",
                            "author": "Dev",
                            "description": "Full explanation of test mod.",
                            "summary": "Upstream summary",
                        },
                    })
                },
            )

            mod, rep, hashes = build_catalog.process_single_mod(
                mod_json,
                {},
                fake_http,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=True,
                reuse_immutable=True,
                validate_icons=True,
                normalize_icons=True,
                output_dir=out_dir,
                require_pillow=True,
            )
            self.assertEqual(rep.status, "ok", rep.errors)
            self.assertIsNotNone(hashes)
            # Named by content hash so identical icons share one file.
            self.assertRegex(
                mod["icon_url"],
                r"^https://me\.github\.io/LeviModHub/icons/[0-9a-f]{16}\.webp$",
            )
            self.assertEqual(len(mod["icon_sha256"]), 64)
            self.assertEqual(mod["readme_url"], "https://github.com/dev/testmod#readme")
            self.assertEqual(mod["releases"][0]["changelog_url"], "https://github.com/dev/testmod/releases/tag/v1.2.0")
            self.assertEqual(mod["releases"][0]["assets"][0]["abi"], "arm64-v8a")
            icon_file = mod["icon_url"].rsplit("/", 1)[-1]
            self.assertTrue((out_dir / "icons" / icon_file).is_file())

    def test_transient_freezes_while_404_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "m"
            mod_dir.mkdir()
            mod_json = mod_dir / "mod.json"
            mod_json.write_text(
                json.dumps({"id": "m", "provider": "github", "repository": "dev/m"}) + "\n",
                encoding="utf-8",
            )
            prev = {"m": {"id": "m", "name": "M", "releases": [{"version": "1.0.0"}]}}

            # Transient 503 freezes to previous entry
            fh_transient = FakeHttpClient(transient_urls={"https://api.github.com/repos/dev/m/releases?per_page=20"})
            mod, rep, _ = build_catalog.process_single_mod(
                mod_json,
                prev,
                fh_transient,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False,
                reuse_immutable=True,
                validate_icons=False,
                normalize_icons=False,
                output_dir=None,
                require_pillow=False,
            )
            self.assertEqual(rep.status, "frozen")
            self.assertIsNotNone(mod)

            # Permanent 404 fails loudly even when strict=False
            fh_404 = FakeHttpClient()
            mod2, rep2, _ = build_catalog.process_single_mod(
                mod_json,
                prev,
                fh_404,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False,
                reuse_immutable=True,
                validate_icons=False,
                normalize_icons=False,
                output_dir=None,
                require_pillow=False,
            )
            self.assertEqual(rep2.status, "error")
            self.assertIsNone(mod2)

    def test_dead_link_sweep_prunes_404_and_keeps_503(self):
        mods = [
            {
                "id": "deadmod",
                "releases": [
                    {
                        "version": "1.0.0",
                        "published_at": "2026-10-01T00:00:00Z",
                        "download_type": "direct",
                        "assets": [{"name": "a.mcmod", "download_url": "https://example.com/404.mcmod"}],
                    }
                ],
            },
            {
                "id": "flakymod",
                "releases": [
                    {
                        "version": "1.0.0",
                        "published_at": "2026-10-01T00:00:00Z",
                        "download_type": "direct",
                        "assets": [{"name": "b.so", "download_url": "https://example.com/503.so"}],
                    }
                ],
            },
        ]
        reports = {
            "deadmod": build_catalog.ModReport(mod_id="deadmod", source=Path("mods/deadmod/mod.json")),
            "flakymod": build_catalog.ModReport(mod_id="flakymod", source=Path("mods/flakymod/mod.json")),
        }
        fh = FakeHttpClient(
            head_map={
                "https://example.com/404.mcmod": (404, "Not Found"),
                "https://example.com/503.so": (503, "Busy"),
            }
        )
        kept, _ = build_catalog.sweep_dead_links(mods, reports, fh, {})
        self.assertEqual([m["id"] for m in kept], ["flakymod"])
        self.assertEqual(reports["deadmod"].status, "unavailable")

    def test_partial_write_refused_without_check_only(self):
        self.assertEqual(build_catalog.main(["--mods", "volt", "--no-fallback"]), 2)

    def test_keep_going_marks_permanent_value_error_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "broken"
            mod_dir.mkdir()
            mod_json = mod_dir / "mod.json"
            mod_json.write_text(
                json.dumps({"id": "broken", "provider": "github", "repository": "dev/broken"}) + "\n",
                encoding="utf-8",
            )
            fake_http = FakeHttpClient(
                json_map={"https://api.github.com/repos/dev/broken/releases?per_page=20": []}
            )

            _, rep_fail, _ = build_catalog.process_single_mod(
                mod_json,
                {},
                fake_http,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False,
                keep_going=False,
                reuse_immutable=True,
                validate_icons=False,
                normalize_icons=False,
                require_pillow=False,
            )
            self.assertEqual(rep_fail.status, "error")

            _, rep_kg, _ = build_catalog.process_single_mod(
                mod_json,
                {},
                fake_http,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False,
                keep_going=True,
                reuse_immutable=True,
                validate_icons=False,
                normalize_icons=False,
                require_pillow=False,
            )
            self.assertEqual(rep_kg.status, "unavailable")

    def test_direct_sha256_required_and_non_github_host_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "selfhost"
            mod_dir.mkdir()
            mod_json = mod_dir / "mod.json"

            # Static direct without sha256 fails schema validation
            mod_json.write_text(
                json.dumps({
                    "id": "selfhost",
                    "name": "Self",
                    "author": "Dev",
                    "description": "Self-hosted direct",
                    "releases": [{
                        "version": "1.0.0",
                        "minecraft_versions": ["1.26.45.1"],
                        "download_type": "direct",
                        "download_url": "https://cdn.example.com/self.levipack",
                        "published_at": "2026-10-01T00:00:00Z",
                    }],
                }) + "\n",
                encoding="utf-8",
            )
            errs, _ = schema_validator.validate_mod_registration_file(mod_json)
            self.assertTrue(any("sha256" in e for e in errs))

            # With sha256, non-github.com host emits warning and passes
            mod_json.write_text(
                json.dumps({
                    "id": "selfhost",
                    "name": "Self",
                    "author": "Dev",
                    "description": "Self-hosted direct",
                    "releases": [{
                        "version": "1.0.0",
                        "minecraft_versions": ["1.26.45.1"],
                        "download_type": "direct",
                        "download_url": "https://cdn.example.com/self.levipack",
                        "sha256": "b" * 64,
                        "published_at": "2026-10-01T00:00:00Z",
                    }],
                }) + "\n",
                encoding="utf-8",
            )
            mod, rep, _ = build_catalog.process_single_mod(
                mod_json,
                {},
                FakeHttpClient(),
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False,
                reuse_immutable=True,
                validate_icons=False,
                normalize_icons=False,
                require_pillow=False,
            )
            self.assertIsNotNone(mod)
            self.assertEqual(rep.status, "warn")
            self.assertTrue(any("cdn.example.com" in w for w in rep.warnings))

            # URL provider direct without sha256 computes digest when asset is reachable
            url_mod_json = mod_dir / "mod.json"
            url_mod_json.write_text(
                json.dumps({
                    "id": "selfhost",
                    "provider": "url",
                    "metadata_url": "https://cdn.example.com/levimod.json",
                }) + "\n",
                encoding="utf-8",
            )
            computed_hex = "c" * 64
            manifest_no_sha = json.dumps({
                "schema_version": 1,
                "id": "selfhost",
                "version": "1.0.0",
                "minecraft_versions": ["1.26.45.1"],
                "published_at": "2026-10-01T00:00:00Z",
                "info": {"name": "Self", "author": "Dev", "description": "D"},
                "download": {"type": "direct", "url": "https://cdn.example.com/self.levipack"},
            })
            fh_computable = FakeHttpClient(
                text_map={"https://cdn.example.com/levimod.json": manifest_no_sha},
                hash_map={"https://cdn.example.com/self.levipack": computed_hex},
            )
            mod_url, rep_url, _ = build_catalog.process_single_mod(
                url_mod_json,
                {},
                fh_computable,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False,
                reuse_immutable=True,
                validate_icons=False,
                normalize_icons=False,
                require_pillow=False,
            )
            self.assertIsNotNone(mod_url)
            self.assertEqual(rep_url.status, "warn")
            self.assertEqual(mod_url["releases"][0]["assets"][0]["sha256"], computed_hex)

            # When asset cannot be fetched to compute digest: strict fails, daily warns and publishes
            fh_unreachable = FakeHttpClient(text_map={"https://cdn.example.com/levimod.json": manifest_no_sha})
            _, rep_strict_fail, _ = build_catalog.process_single_mod(
                url_mod_json,
                {},
                fh_unreachable,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=True,
                reuse_immutable=True,
                validate_icons=False,
                normalize_icons=False,
                require_pillow=False,
            )
            self.assertEqual(rep_strict_fail.status, "error")

            mod_daily, rep_daily, _ = build_catalog.process_single_mod(
                url_mod_json,
                {},
                fh_unreachable,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False,
                reuse_immutable=True,
                validate_icons=False,
                normalize_icons=False,
                require_pillow=False,
            )
            self.assertIsNotNone(mod_daily)
            self.assertEqual(rep_daily.status, "warn")
            self.assertNotIn("sha256", mod_daily["releases"][0]["assets"][0])

    def test_github_asset_without_digest_gets_computed_sha256(self):
        """GitHub assets can arrive without asset.digest; the builder hashes them."""
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "nodigest"
            mod_dir.mkdir()
            mod_json = mod_dir / "mod.json"
            mod_json.write_text(
                json.dumps({
                    "id": "nodigest",
                    "provider": "github",
                    "repository": "dev/nodigest",
                    "manifest_mode": "mod_json_only",
                    "minecraft_versions": ["1.26.45.1"],
                    "info": {
                        "name": "NoDigest",
                        "author": "Dev",
                        "description": "Release assets carry no GitHub digest.",
                    },
                }) + "\n",
                encoding="utf-8",
            )
            releases_url = "https://api.github.com/repos/dev/nodigest/releases?per_page=20"
            asset_url = "https://github.com/dev/nodigest/releases/download/v1.0.0/NoDigest.levipack"
            computed = "b" * 64
            fake_http = FakeHttpClient(
                json_map={
                    releases_url: [
                        {
                            "tag_name": "v1.0.0",
                            "published_at": "2026-11-01T00:00:00Z",
                            "html_url": "https://github.com/dev/nodigest/releases/tag/v1.0.0",
                            "body": "notes",
                            "assets": [
                                {
                                    "name": "NoDigest.levipack",
                                    "browser_download_url": asset_url,
                                    "size": 1024,
                                }
                            ],
                        }
                    ]
                },
                hash_map={asset_url: computed},
            )

            mod, rep, _ = build_catalog.process_single_mod(
                mod_json,
                {},
                fake_http,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False,
                reuse_immutable=True,
                digest_budget=build_catalog.HashBudget(),
                validate_icons=False,
                normalize_icons=False,
                require_pillow=False,
            )

            self.assertEqual(rep.status, "ok")
            self.assertEqual(mod["releases"][0]["assets"][0]["sha256"], computed)
            self.assertTrue(any("computed missing sha256" in n for n in rep.notes))

    def test_github_digest_not_hashed_when_check_only(self):
        """--check-only must not download assets to hash them."""
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "nodigest2"
            mod_dir.mkdir()
            mod_json = mod_dir / "mod.json"
            mod_json.write_text(
                json.dumps({
                    "id": "nodigest2",
                    "provider": "github",
                    "repository": "dev/nodigest2",
                    "manifest_mode": "mod_json_only",
                    "minecraft_versions": ["1.26.45.1"],
                    "info": {
                        "name": "NoDigest2",
                        "author": "Dev",
                        "description": "No digest and hashing disabled.",
                    },
                }) + "\n",
                encoding="utf-8",
            )
            releases_url = "https://api.github.com/repos/dev/nodigest2/releases?per_page=20"
            asset_url = "https://github.com/dev/nodigest2/releases/download/v1.0.0/NoDigest2.levipack"
            fake_http = FakeHttpClient(
                json_map={
                    releases_url: [
                        {
                            "tag_name": "v1.0.0",
                            "published_at": "2026-11-01T00:00:00Z",
                            "html_url": "https://github.com/dev/nodigest2/releases/tag/v1.0.0",
                            "body": "notes",
                            "assets": [
                                {"name": "NoDigest2.levipack", "browser_download_url": asset_url, "size": 10}
                            ],
                        }
                    ]
                },
                hash_map={asset_url: "c" * 64},
            )

            mod, rep, _ = build_catalog.process_single_mod(
                mod_json,
                {},
                fake_http,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False,
                reuse_immutable=True,
                digest_budget=None,
                validate_icons=False,
                normalize_icons=False,
                require_pillow=False,
            )

            self.assertEqual(rep.status, "ok")
            self.assertNotIn("sha256", mod["releases"][0]["assets"][0])
            self.assertNotIn(asset_url, fake_http.requested_urls)

    def test_icon_lossless_falls_back_to_lossy_when_over_output_cap(self):
        """A photographic icon that will not fit lossless must still ship normalized."""
        random.seed(7)
        img = Image.new("RGB", (512, 512))
        px = img.load()
        for y in range(512):
            for x in range(512):
                px[x, y] = ((x * 3 + y) % 256, (y * 5) % 256, random.randrange(256))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        raw = buf.getvalue()

        norm, hit, note = build_catalog._normalize_icon_with_fallback(raw, "webp-lossless", None)
        self.assertFalse(hit)
        self.assertIsNotNone(note)
        self.assertIn("lossy", note)
        self.assertLessEqual(len(norm.data), 256 * 1024)
        self.assertEqual(norm.ext, "webp")

    def test_icon_lossy_mode_does_not_retry(self):
        """Only the lossless default degrades; an explicit lossy choice is final."""
        from unittest import mock

        calls = []

        def fake(raw, *, mode="webp-lossless", **kwargs):
            calls.append(mode)
            raise icon_validator.IconOutputTooLarge("too big")

        with mock.patch.object(build_catalog, "normalize_icon_bytes", side_effect=fake):
            with self.assertRaises(icon_validator.IconOutputTooLarge):
                build_catalog._normalize_icon_with_fallback(b"raw", "webp-lossy", None)
        self.assertEqual(calls, ["webp-lossy"])

    @unittest.skipIf(schema_validator.Draft202012Validator is None, "jsonschema not installed")
    def test_manifest_schema_error_downgraded_only_when_overridden(self):
        """--strict must not reject a field that mod.json replaces."""
        manifest = {
            "schema_version": 1,
            "id": "m",
            "version": "1.0",
            "info": {"name": "n", "author": "a", "description": "d"},
            "minecraft_versions": [">=1.26.xx.x"],
        }

        with self.assertRaises(ValueError):
            build_catalog._check_manifest_schema(manifest, {}, "fallback", "src", strict=True)

        warnings_out = []
        build_catalog._check_manifest_schema(
            manifest, {}, "fallback", "src", strict=False, warnings_out=warnings_out
        )
        self.assertTrue(any("minecraft_versions" in w for w in warnings_out))

        notes_out = []
        build_catalog._check_manifest_schema(
            manifest,
            {"override_mode": "override", "minecraft_versions": ["1.26.X.X"]},
            "override",
            "src",
            strict=True,
            notes_out=notes_out,
        )
        self.assertTrue(any("replaced by mod.json" in n for n in notes_out))

        # overriding an unrelated field must not silence the violation
        with self.assertRaises(ValueError):
            build_catalog._check_manifest_schema(
                manifest,
                {"override_mode": "override", "info": {"summary": "x"}},
                "override",
                "src",
                strict=True,
            )

    def _ttf_fixture(self, tmp, mc, *, tag_manifest=True, fallback_manifest=True, releases=2):
        """Build a tag_then_fallback mod where tag manifests may or may not exist."""
        mod_dir = Path(tmp) / "ttf"
        mod_dir.mkdir(exist_ok=True)
        mod_json = mod_dir / "mod.json"
        mod_json.write_text(
            json.dumps({
                "id": "ttf",
                "provider": "github",
                "repository": "dev/ttf",
                "manifest_mode": "tag_then_fallback",
                "fallback_refs": ["main"],
            }) + "\n",
            encoding="utf-8",
        )
        releases_url = "https://api.github.com/repos/dev/ttf/releases?per_page=20"
        rels = []
        for n in range(releases, 0, -1):
            rels.append({
                "tag_name": f"v1.{n}.0",
                "published_at": f"2026-{n:02d}-01T00:00:00Z",
                "html_url": f"https://github.com/dev/ttf/releases/tag/v1.{n}.0",
                "body": f"notes {n}",
                "assets": [{
                    "name": "ttf.levipack",
                    "browser_download_url": f"https://github.com/dev/ttf/releases/download/v1.{n}.0/ttf.levipack",
                    "digest": "sha256:" + "a" * 64,
                }],
            })
        text_map = {}
        if fallback_manifest:
            text_map["https://raw.githubusercontent.com/dev/ttf/main/levimod.json"] = json.dumps({
                "schema_version": 1, "id": "ttf", "version": f"1.{releases}.0",
                "minecraft_versions": mc,
                "info": {"name": "TTF", "author": "Dev", "description": "Fallback manifest mod."},
            })
        if tag_manifest:
            for n in range(releases, 0, -1):
                text_map[f"https://raw.githubusercontent.com/dev/ttf/v1.{n}.0/levimod.json"] = json.dumps({
                    "schema_version": 1, "id": "ttf", "version": f"1.{n}.0",
                    "minecraft_versions": mc,
                    "info": {"name": "TTF", "author": "Dev", "description": "Tag manifest mod."},
                })
        return mod_json, FakeHttpClient(json_map={releases_url: rels}, text_map=text_map)

    def test_fallback_derived_release_is_not_cached_after_it_ages_out(self):
        """A release built from a mutable branch fallback must not freeze that metadata."""
        with tempfile.TemporaryDirectory() as tmp:
            mod_json, fake1 = self._ttf_fixture(tmp, ["1.26.45.1"], tag_manifest=False, releases=1)
            mod1, rep1, _ = build_catalog.process_single_mod(
                mod_json, {}, fake1,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False, reuse_immutable=True, validate_icons=False,
                normalize_icons=False, require_pillow=False,
            )
            self.assertIsNotNone(mod1)
            self.assertEqual(mod1["releases"][0]["_manifest_ref"], "main")
            self.assertEqual(mod1["releases"][0]["minecraft_versions"], ["1.26.45.1"])

            # v1.2.0 appears, so v1.1.0 becomes idx 1 and the fallback manifest changes.
            mod_json2, fake2 = self._ttf_fixture(tmp, ["1.26.50.2"], tag_manifest=False, releases=2)
            mod2, rep2, _ = build_catalog.process_single_mod(
                mod_json2, {"ttf": mod1}, fake2,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False, reuse_immutable=True, validate_icons=False,
                normalize_icons=False, require_pillow=False,
            )
            by_version = {r["version"]: r for r in mod2["releases"]}
            # The aged-out release is either refreshed from the branch or dropped;
            # what it must never do is keep the compatibility list it was built with.
            if "1.1.0" in by_version:
                self.assertEqual(by_version["1.1.0"]["minecraft_versions"], ["1.26.50.2"])
            self.assertNotIn(
                ["1.26.45.1"],
                [r["minecraft_versions"] for r in mod2["releases"]],
                "an aged-out release kept the fallback metadata it was built with",
            )

    def test_tag_manifest_release_is_still_reused(self):
        """A known tag-manifest release survives a rebuild without being refetched."""
        with tempfile.TemporaryDirectory() as tmp:
            mod_json, fake1 = self._ttf_fixture(tmp, ["1.26.45.1"], tag_manifest=True, releases=2)
            mod1, rep1, _ = build_catalog.process_single_mod(
                mod_json, {}, fake1,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False, reuse_immutable=True, validate_icons=False,
                normalize_icons=False, require_pillow=False,
            )
            self.assertIsNotNone(mod1)
            self.assertEqual(mod1["releases"][0]["_manifest_ref"], "v1.2.0")
            self.assertEqual(mod1["releases"][1]["_manifest_ref"], "v1.1.0")

            mod_json2, fake2 = self._ttf_fixture(tmp, ["1.26.45.1"], tag_manifest=True, releases=2)
            mod2, rep2, _ = build_catalog.process_single_mod(
                mod_json2, {"ttf": mod1}, fake2,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False, reuse_immutable=True, validate_icons=False,
                normalize_icons=False, require_pillow=False,
            )
            # Pagination stops at the first tag the previous catalog knows, so the
            # older release is carried forward rather than fetched and re-cached.
            self.assertEqual(len(mod2["releases"]), 2)
            by_version = {r["version"]: r for r in mod2["releases"]}
            self.assertEqual(by_version["1.1.0"]["minecraft_versions"], ["1.26.45.1"])
            self.assertEqual(by_version["1.1.0"]["_manifest_ref"], "v1.1.0")
            self.assertTrue(
                any("carried" in n for n in rep2.notes),
                "expected a carry-forward note for the unchanged older release",
            )
            tag_fetch = "https://raw.githubusercontent.com/dev/ttf/v1.1.0/levimod.json"
            self.assertNotIn(tag_fetch, fake2.requested_urls)

    def test_meta_json_is_minified_like_the_catalog(self):
        """Every published file is minified; meta.json used to be the exception."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "dist"
            args = build_catalog.parse_args(["--output-dir", str(out)])
            build_catalog._write_outputs(args, [], {}, None, {})
            raw = (out / "meta.json").read_text(encoding="utf-8")
            self.assertNotIn("\n", raw.strip(), "meta.json is still pretty-printed")
            self.assertNotIn(": ", raw, "meta.json still has spaces after keys")
            self.assertTrue(raw.startswith('{"schema_version":2'), raw[:40])

    def test_verified_cache_drops_urls_no_release_references(self):
        """A link that left with a removed mod must not stay in verified.json forever."""
        mods = [{
            "id": "keep",
            "releases": [{
                "version": "1.0.0",
                "published_at": "2026-01-01T00:00:00Z",
                "download_type": "direct",
                "assets": [{"name": "a.so", "download_url": "https://example.com/live.so"}],
            }],
        }]
        verified = {
            "https://example.com/live.so": "2026-01-01T00:00:00Z",
            "https://example.com/gone.so": "2026-01-01T00:00:00Z",
        }
        fake = FakeHttpClient(head_map={
            "https://example.com/live.so": (200, ""),
        })
        survivors, updated = build_catalog.sweep_dead_links(mods, {}, fake, verified)
        self.assertIn("https://example.com/live.so", updated)
        self.assertNotIn(
            "https://example.com/gone.so",
            updated,
            "a URL no release references was kept in the verified cache",
        )

    def test_transient_icon_failure_keeps_the_previous_icon(self):
        """A 5xx or timeout must not drop an icon the hub already serves."""
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "flaky"
            mod_dir.mkdir()
            mod = {"id": "flaky", "icon_url": "https://example.com/icon.png"}
            previous = {
                "icon_url": "https://me.github.io/LeviModHub/icons/abc.webp",
                "icon_sha256": "a" * 64,
            }
            report = build_catalog.ModReport("flaky", mod_dir / "mod.json")
            from unittest import mock
            with mock.patch.object(
                build_catalog,
                "validate_icon_url",
                return_value=build_catalog.IconValidationResult(
                    source="x", ok=False, errors=["HTTP 503 fetching icon"], transient=True
                ),
            ):
                build_catalog._process_mod_icon(
                    mod, mod_dir / "mod.json", report,
                    strict=False, validate_icons=True, normalize_icons=False,
                    icon_normalize_mode="webp-lossless", icons_staging_dir=None,
                    hub_pages_base="https://me.github.io/LeviModHub",
                    previous_mod=previous, icon_cache=None, require_pillow=False,
                )
            self.assertEqual(mod.get("icon_url"), previous["icon_url"])
            self.assertEqual(mod.get("icon_sha256"), previous["icon_sha256"])

    def test_carried_forward_release_still_takes_its_override(self):
        """An override must apply to a release the build did not rebuild.

        The second pass carries v1.1.0 forward from the previous catalog instead of
        fetching it. Without re-applying the override, the old compatibility list
        stays published and the override silently does nothing.
        """
        with tempfile.TemporaryDirectory() as tmp:
            mod_json, fake1 = self._ttf_fixture(tmp, ["1.26.45.1"], tag_manifest=True, releases=2)
            mod1, _, _ = build_catalog.process_single_mod(
                mod_json, {}, fake1,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False, reuse_immutable=True, validate_icons=False,
                normalize_icons=False, require_pillow=False,
            )
            self.assertEqual(
                {r["version"]: r["minecraft_versions"] for r in mod1["releases"]}["1.1.0"],
                ["1.26.45.1"],
            )

            # The maintainer now states 1.1.0's range by hand.
            data = json.loads(mod_json.read_text(encoding="utf-8"))
            data["release_overrides"] = {"1.1.0": {"minecraft_versions": ["1.26.40"]}}
            mod_json.write_text(json.dumps(data) + "\n", encoding="utf-8")

            mod_json2, fake2 = self._ttf_fixture(tmp, ["1.26.45.1"], tag_manifest=True, releases=2)
            mod_json2.write_text(json.dumps(data) + "\n", encoding="utf-8")
            mod2, rep2, _ = build_catalog.process_single_mod(
                mod_json2, {"ttf": mod1}, fake2,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False, reuse_immutable=True, validate_icons=False,
                normalize_icons=False, require_pillow=False,
            )
            by_version = {r["version"]: r for r in mod2["releases"]}
            self.assertTrue(any("carried" in n for n in rep2.notes), "expected a carry-forward")
            self.assertEqual(
                by_version["1.1.0"]["minecraft_versions"],
                ["1.26.40"],
                "a carried-forward release kept the value it was cached with",
            )
            self.assertFalse(
                [w for w in rep2.warnings if "matched no release" in w],
                "an override that did apply must not be reported as unmatched",
            )

    def test_rejected_icon_falls_back_to_the_shipped_default(self):
        """A rejected icon is replaced by the placeholder, and shared by every mod."""
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "bad"
            mod_dir.mkdir()
            (mod_dir / "icon.png").write_bytes(
                b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
            )
            staging = Path(tmp) / "icons"
            mod = {"id": "bad", "icon_url": "https://example.com/icon.png"}
            report = build_catalog.ModReport("bad", mod_dir / "mod.json")
            build_catalog._process_mod_icon(
                mod, mod_dir / "mod.json", report,
                strict=False, validate_icons=True, normalize_icons=False,
                icon_normalize_mode="webp-lossless", icons_staging_dir=staging,
                hub_pages_base="https://me.github.io/LeviModHub",
                previous_mod=None, icon_cache=None, require_pillow=False,
            )
            self.assertIn("default icon", report.icon_summary)
            self.assertNotIn("example.com", mod.get("icon_url", ""))
            self.assertTrue(mod["icon_url"].startswith("https://me.github.io/LeviModHub/icons/"))

            data, digest = build_catalog._default_icon()
            self.assertEqual(mod["icon_sha256"], digest)
            self.assertEqual(mod["icon_url"].rsplit("/", 1)[-1], f"{digest[:16]}.webp")
            self.assertEqual((staging / f"{digest[:16]}.webp").read_bytes(), data)

            # A second rejected mod points at the same file, so the catalog gains
            # one image rather than one per mod.
            other = {"id": "worse", "icon_url": "https://example.com/other.png"}
            other_report = build_catalog.ModReport("worse", mod_dir / "mod.json")
            build_catalog._process_mod_icon(
                other, mod_dir / "mod.json", other_report,
                strict=False, validate_icons=True, normalize_icons=False,
                icon_normalize_mode="webp-lossless", icons_staging_dir=staging,
                hub_pages_base="https://me.github.io/LeviModHub",
                previous_mod=None, icon_cache=None, require_pillow=False,
            )
            self.assertEqual(other["icon_url"], mod["icon_url"])
            self.assertEqual(len(list(staging.iterdir())), 1)

    def test_rejected_icon_is_omitted_not_passed_through(self):
        """A rejected icon must not leave the author's URL in the catalog."""
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "bad"
            mod_dir.mkdir()
            (mod_dir / "icon.png").write_bytes(
                b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
            )
            mod = {
                "id": "bad",
                "icon_url": "https://raw.githubusercontent.com/dev/bad/main/icon.png",
            }
            report = build_catalog.ModReport("bad", mod_dir / "mod.json")
            build_catalog._process_mod_icon(
                mod,
                mod_dir / "mod.json",
                report,
                strict=False,
                validate_icons=True,
                normalize_icons=False,
                icon_normalize_mode="webp-lossless",
                icons_staging_dir=None,
                hub_pages_base="https://me.github.io/LeviModHub",
                previous_mod=None,
                icon_cache=None,
                require_pillow=False,
            )
            self.assertIn("rejected", report.icon_summary)
            self.assertNotIn(
                "example.com",
                mod.get("icon_url", ""),
                "a rejected icon was passed through to the catalog",
            )
            # check-only cannot write icons, so it reports what a publish would do
            self.assertIn("would use the default icon", report.icon_summary)
            self.assertNotIn("icon_url", mod)

    def test_release_transitions_from_fallback_to_tag_manifest(self):
        """Once a tag manifest appears, the release stops relying on the branch copy."""
        with tempfile.TemporaryDirectory() as tmp:
            mod_json, fake1 = self._ttf_fixture(tmp, ["1.26.45.1"], tag_manifest=False, releases=1)
            mod1, _, _ = build_catalog.process_single_mod(
                mod_json, {}, fake1,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False, reuse_immutable=True, validate_icons=False,
                normalize_icons=False, require_pillow=False,
            )
            self.assertEqual(mod1["releases"][0]["_manifest_ref"], "main")

            mod_json2, fake2 = self._ttf_fixture(tmp, ["1.26.60.1"], tag_manifest=True, releases=2)
            mod2, _, _ = build_catalog.process_single_mod(
                mod_json2, {"ttf": mod1}, fake2,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False, reuse_immutable=True, validate_icons=False,
                normalize_icons=False, require_pillow=False,
            )
            by_version = {r["version"]: r for r in mod2["releases"]}
            self.assertEqual(by_version["1.1.0"]["_manifest_ref"], "v1.1.0")
            self.assertEqual(by_version["1.1.0"]["minecraft_versions"], ["1.26.60.1"])

    def _nodigest_fixture(self, tmp, releases=3):
        mod_dir = Path(tmp) / "backfill"
        mod_dir.mkdir(exist_ok=True)
        mod_json = mod_dir / "mod.json"
        mod_json.write_text(
            json.dumps({
                "id": "backfill",
                "provider": "github",
                "repository": "dev/backfill",
                "manifest_mode": "mod_json_only",
                "minecraft_versions": ["1.26.45.1"],
                "info": {"name": "Backfill", "author": "Dev", "description": "Assets without digests."},
            }) + "\n",
            encoding="utf-8",
        )
        releases_url = "https://api.github.com/repos/dev/backfill/releases?per_page=20"
        rels, hash_map = [], {}
        for n in range(releases, 0, -1):
            url = f"https://github.com/dev/backfill/releases/download/v1.{n}.0/bf.levipack"
            hash_map[url] = f"{n}" * 64
            rels.append({
                "tag_name": f"v1.{n}.0",
                "published_at": f"2026-{n:02d}-01T00:00:00Z",
                "html_url": f"https://github.com/dev/backfill/releases/tag/v1.{n}.0",
                "body": f"notes {n}",
                "assets": [{"name": "bf.levipack", "browser_download_url": url, "size": 1000 * n}],
            })
        return mod_json, FakeHttpClient(json_map={releases_url: rels}, hash_map=hash_map)

    def test_digest_backfill_respects_the_budget_and_continues_next_build(self):
        """A cold catalog is hashed over several builds, newest first."""
        with tempfile.TemporaryDirectory() as tmp:
            def _build(previous, budget):
                mod_json, fake = self._nodigest_fixture(tmp, releases=3)
                return build_catalog.process_single_mod(
                    mod_json, previous, fake,
                    hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                    hub_pages_base="https://me.github.io/LeviModHub",
                    strict=False, reuse_immutable=True, digest_budget=budget,
                    validate_icons=False, normalize_icons=False,
                    require_pillow=False,
                )

            mod1, rep1, _ = _build({}, build_catalog.HashBudget(max_assets=1))
            self.assertIsNotNone(mod1)
            hashed = [r["version"] for r in mod1["releases"] if r["assets"][0].get("sha256")]
            self.assertEqual(hashed, ["1.3.0"], "the newest release should be hashed first")
            self.assertTrue(any("backfill continues" in n for n in rep1.notes))

            mod2, rep2, _ = _build({"backfill": mod1}, build_catalog.HashBudget(max_assets=1))
            hashed2 = sorted(
                r["version"] for r in mod2["releases"] if r["assets"][0].get("sha256")
            )
            self.assertEqual(hashed2, ["1.2.0", "1.3.0"], "the next build should continue the backfill")

    def test_digest_reuse_rejects_a_replaced_asset(self):
        """A recorded digest is only trusted while the byte size still matches."""
        prev = {"https://example.com/a.levipack": {"sha256": "a" * 64, "size": 1000}}
        self.assertEqual(
            build_catalog._reusable_digest(prev, "https://example.com/a.levipack", 1000), "a" * 64
        )
        self.assertIsNone(
            build_catalog._reusable_digest(prev, "https://example.com/a.levipack", 2048)
        )
        self.assertIsNone(build_catalog._reusable_digest(prev, "https://example.com/b.levipack", 1000))

    def test_digest_reuse_accepts_a_legacy_string_entry(self):
        prev = {"https://example.com/a.levipack": "b" * 64}
        self.assertEqual(
            build_catalog._reusable_digest(prev, "https://example.com/a.levipack", 999), "b" * 64
        )

    def test_releases_pagination_pages_past_the_api_limit(self):
        """max_releases above 100 must page instead of being silently clamped."""
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "paged"
            mod_dir.mkdir()
            mod_json = mod_dir / "mod.json"
            mod_json.write_text(
                json.dumps({
                    "id": "paged",
                    "provider": "github",
                    "repository": "dev/paged",
                    "manifest_mode": "mod_json_only",
                    "max_releases": 150,
                    "minecraft_versions": ["1.26.45.1"],
                    "info": {"name": "Paged", "author": "Dev", "description": "Many releases."},
                }) + "\n",
                encoding="utf-8",
            )

            def _release(n):
                return {
                    "tag_name": f"v1.{n}.0",
                    "published_at": f"2026-01-01T00:00:{n % 60:02d}Z",
                    "html_url": f"https://github.com/dev/paged/releases/tag/v1.{n}.0",
                    "body": "notes",
                    "assets": [{
                        "name": "p.levipack",
                        "browser_download_url":
                            f"https://github.com/dev/paged/releases/download/v1.{n}.0/p.levipack",
                        "digest": "sha256:" + "a" * 64,
                    }],
                }

            pages = {
                1: [_release(n) for n in range(150, 50, -1)],
                2: [_release(n) for n in range(50, 0, -1)],
            }

            class PagedHttp(FakeHttpClient):
                def get_json(self, url, *, use_token=False, retry_log=None):
                    self.requested_urls.append(url)
                    if "page=1" in url:
                        return pages[1], []
                    if "page=2" in url:
                        return pages[2], []
                    raise build_catalog.ResourceNotFound(url)

            mod, rep, _ = build_catalog.process_single_mod(
                mod_json, {}, PagedHttp(),
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False, reuse_immutable=True, validate_icons=False,
                normalize_icons=False, require_pillow=False,
            )
            self.assertIsNotNone(mod, rep.errors)
            self.assertEqual(len(mod["releases"]), 150)

    def test_transient_failure_freezes_one_release_not_the_mod(self):
        """A single failed release keeps its previous entry; the mod still publishes."""
        with tempfile.TemporaryDirectory() as tmp:
            mod_json, fake = self._ttf_fixture(tmp, ["1.26.45.1"], tag_manifest=True, releases=2)
            mod1, _, _ = build_catalog.process_single_mod(
                mod_json, {}, fake,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False, reuse_immutable=True, validate_icons=False,
                normalize_icons=False, require_pillow=False,
            )
            self.assertIsNotNone(mod1)

            # Make the previous entries look branch-derived so pagination does not
            # short-circuit, which is what puts the older release through the fetcher.
            previous = json.loads(json.dumps(mod1))
            for release in previous["releases"]:
                release["_manifest_ref"] = "main"

            mod_json2, fake2 = self._ttf_fixture(tmp, ["1.26.45.1"], tag_manifest=True, releases=2)
            fake2.transient_urls.add("https://raw.githubusercontent.com/dev/ttf/v1.1.0/levimod.json")
            mod2, rep2, _ = build_catalog.process_single_mod(
                mod_json2, {"ttf": previous}, fake2,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False, reuse_immutable=True, validate_icons=False,
                normalize_icons=False, require_pillow=False,
            )
            self.assertIsNotNone(mod2, rep2.errors)
            by_version = {r["version"]: r for r in mod2["releases"]}
            self.assertIn("1.1.0", by_version, "the mod should keep the frozen release")
            self.assertEqual(by_version["1.1.0"]["_manifest_ref"], "main", "the frozen entry is served as published")
            self.assertTrue(any("kept the previously published entry" for n in rep2.notes))

    def test_over_long_description_is_trimmed_with_a_warning(self):
        """A long description is clipped and reported, never silently dropped."""
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "longdesc"
            mod_dir.mkdir()
            mod_json = mod_dir / "mod.json"
            mod_json.write_text(
                json.dumps({
                    "id": "longdesc",
                    "name": "Long",
                    "author": "Dev",
                    "description": "word " * 400,
                    "releases": [{
                        "version": "1.0.0",
                        "minecraft_versions": ["1.26.45.1"],
                        "download_type": "browser",
                        "download_url": "https://example.com/dl",
                        "published_at": "2026-10-01T00:00:00Z",
                    }],
                }) + "\n",
                encoding="utf-8",
            )
            mod, rep, _ = build_catalog.process_single_mod(
                mod_json, {}, FakeHttpClient(),
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False, reuse_immutable=True, validate_icons=False,
                normalize_icons=False, require_pillow=False,
            )
            self.assertIsNotNone(mod, rep.errors)
            self.assertLessEqual(len(mod["description"]), build_catalog.DESCRIPTION_LIMIT)
            self.assertTrue(any(f"trimmed to {build_catalog.DESCRIPTION_LIMIT}" in w for w in rep.warnings))

    def test_report_outcome_and_stage_attribution(self):
        """Diagnostics carry a stage, and the outcome says what happened."""
        rep = build_catalog.ModReport(mod_id="x", source=Path("mods/x/mod.json"), status="frozen")
        self.assertEqual(rep.outcome, "retained")
        rep.stage = "manifest"
        rep.warnings.append("bad thing")
        rep.warnings.append("asset thing", "assets")
        self.assertEqual([d.stage for d in rep.diagnostics], ["manifest", "assets"])
        self.assertEqual([d.severity for d in rep.diagnostics], ["warn", "warn"])
        self.assertEqual(rep.summary_counts(), {"manifest": 1, "assets": 1})

    def test_previous_catalog_age_is_reported(self):
        from datetime import datetime, timedelta, timezone

        old = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        note = build_catalog._describe_previous_catalog({"generated_at": old})
        self.assertIn("30 days ago", note)
        self.assertIn("at least that old", note)
        self.assertIn("unavailable", build_catalog._describe_previous_catalog(None))

    def _override_fixture(self, tmp, *, tag_manifest=True):
        mod_dir = Path(tmp) / "ovr"
        mod_dir.mkdir(exist_ok=True)
        mod_json = mod_dir / "mod.json"
        mod_json.write_text(
            json.dumps({
                "id": "ovr",
                "provider": "github",
                "repository": "dev/ovr",
                "manifest_mode": "tag_then_fallback",
                "info": {
                    "name": "Ovr",
                    "author": "Dev",
                    "description": "Override test.",
                },
                "release_overrides": {
                    "1.0.0": {"minecraft_versions": ["1.26.40", "1.26.45"], "changelog": "Old build."},
                    "1.1.0": {"minecraft_versions": ["1.26.50.2"]},
                },
            }) + "\n",
            encoding="utf-8",
        )
        releases_url = "https://api.github.com/repos/dev/ovr/releases?per_page=20"
        rels = [
            {
                "tag_name": "v1.1.0",
                "published_at": "2026-11-01T00:00:00Z",
                "html_url": "https://github.com/dev/ovr/releases/tag/v1.1.0",
                "body": "new",
                "assets": [{"name": "ovr.levipack", "browser_download_url":
                            "https://github.com/dev/ovr/releases/download/v1.1.0/ovr.levipack",
                            "digest": "sha256:" + "a" * 64}],
            },
            {
                "tag_name": "v1.0.0",
                "published_at": "2026-10-01T00:00:00Z",
                "html_url": "https://github.com/dev/ovr/releases/tag/v1.0.0",
                "body": "old",
                "assets": [{"name": "ovr.levipack", "browser_download_url":
                            "https://github.com/dev/ovr/releases/download/v1.0.0/ovr.levipack",
                            "digest": "sha256:" + "b" * 64}],
            },
        ]
        text_map = {}
        if tag_manifest:
            for tag, version in (("v1.1.0", "1.1.0"), ("v1.0.0", "1.0.0")):
                text_map[f"https://raw.githubusercontent.com/dev/ovr/{tag}/levimod.json"] = json.dumps({
                    "schema_version": 1, "id": "ovr", "version": version,
                    "minecraft_versions": ["1.26.60.X"],
                    "info": {"name": "Ovr", "author": "Dev", "description": "Override test."},
                })
        return mod_json, FakeHttpClient(json_map={releases_url: rels}, text_map=text_map)

    def test_release_overrides_replace_compatibility_per_version(self):
        """A maintainer can state an old tag's compatibility without changing the default."""
        with tempfile.TemporaryDirectory() as tmp:
            mod_json, fake = self._override_fixture(tmp)
            mod, rep, _ = build_catalog.process_single_mod(
                mod_json, {}, fake,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False, reuse_immutable=True, validate_icons=False,
                normalize_icons=False, require_pillow=False,
            )
            self.assertIsNotNone(mod, rep.errors)
            by_version = {r["version"]: r for r in mod["releases"]}
            self.assertEqual(by_version["1.0.0"]["minecraft_versions"], ["1.26.40", "1.26.45"])
            self.assertEqual(by_version["1.0.0"]["changelog"], "Old build.")
            self.assertEqual(by_version["1.1.0"]["minecraft_versions"], ["1.26.50.2"])

    def test_release_overrides_rescue_a_tag_with_no_manifest(self):
        """An override makes a tag describable when its own levimod.json is gone."""
        with tempfile.TemporaryDirectory() as tmp:
            mod_json, fake = self._override_fixture(tmp, tag_manifest=False)
            mod, rep, _ = build_catalog.process_single_mod(
                mod_json, {}, fake,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False, reuse_immutable=True, validate_icons=False,
                normalize_icons=False, require_pillow=False,
            )
            self.assertIsNotNone(mod, rep.errors)
            self.assertEqual(len(mod["releases"]), 2)
            by_version = {r["version"]: r for r in mod["releases"]}
            self.assertEqual(by_version["1.0.0"]["minecraft_versions"], ["1.26.40", "1.26.45"])
            self.assertTrue(
                any("described by release_overrides" in n for n in rep.notes)
            )

    def test_unmatched_release_override_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_json, fake = self._override_fixture(tmp)
            data = json.loads(mod_json.read_text())
            data["release_overrides"]["9.9.9"] = {"minecraft_versions": ["1.26.45.1"]}
            mod_json.write_text(json.dumps(data) + "\n")
            mod, rep, _ = build_catalog.process_single_mod(
                mod_json, {}, fake,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False, reuse_immutable=True, validate_icons=False,
                normalize_icons=False, require_pillow=False,
            )
            self.assertTrue(any("matched no release" in w for w in rep.warnings))

    def test_release_overrides_reject_unknown_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "badovr"
            mod_dir.mkdir()
            mod_json = mod_dir / "mod.json"
            mod_json.write_text(json.dumps({
                "id": "badovr",
                "provider": "github",
                "repository": "dev/badovr",
                "release_overrides": {"1.0.0": {"minecraft_versions": ["1.26.45.1"], "colour": "red"}},
            }) + "\n")
            with self.assertRaises(ValueError):
                build_catalog.extract_release_overrides(
                    json.loads(mod_json.read_text()), mod_json
                )

    def test_override_assets_reach_a_file_the_manifest_excludes(self):
        """A named asset bypasses release_assets for that release only."""
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "soovr"
            mod_dir.mkdir()
            mod_json = mod_dir / "mod.json"
            mod_json.write_text(json.dumps({
                "id": "soovr",
                "provider": "github",
                "repository": "dev/soovr",
                "info": {"name": "So", "author": "Dev", "description": "Native override."},
                "release_overrides": {
                    "1.0.0": {"minecraft_versions": ["1.26.40"], "assets": ["libSo.so"]},
                },
            }) + "\n")
            releases = [{
                "tag_name": "v1.0.0",
                "published_at": "2026-10-01T00:00:00Z",
                "html_url": "https://github.com/dev/soovr/releases/tag/v1.0.0",
                "body": "old",
                "assets": [
                    {"name": "libSo.so", "browser_download_url":
                     "https://github.com/dev/soovr/releases/download/v1.0.0/libSo.so",
                     "digest": "sha256:" + "c" * 64},
                    {"name": "So-windows-x64.zip", "browser_download_url":
                     "https://github.com/dev/soovr/releases/download/v1.0.0/So-windows-x64.zip",
                     "digest": "sha256:" + "d" * 64},
                ],
            }]
            manifest = {
                "schema_version": 1, "id": "soovr", "version": "1.0.0",
                "minecraft_versions": ["1.26.60.X"],
                "info": {"name": "So", "author": "Dev", "description": "Native override."},
                "release_assets": {"include": ["*.levipack"]},
            }
            fake = FakeHttpClient(
                json_map={"https://api.github.com/repos/dev/soovr/releases?per_page=20": releases},
                text_map={"https://raw.githubusercontent.com/dev/soovr/v1.0.0/levimod.json":
                          json.dumps(manifest)},
            )
            mod, rep, _ = build_catalog.process_single_mod(
                mod_json, {}, fake,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False, reuse_immutable=True, validate_icons=False,
                normalize_icons=False, require_pillow=False,
            )
            self.assertIsNotNone(mod, rep.errors)
            self.assertEqual(len(mod["releases"]), 1)
            release = mod["releases"][0]
            self.assertEqual([a["name"] for a in release["assets"]], ["libSo.so"])
            self.assertEqual(release["minecraft_versions"], ["1.26.40"])

    def test_override_assets_rejects_unsupported_extension(self):
        with self.assertRaises(ValueError):
            build_catalog.extract_release_overrides(
                {"release_overrides": {"1.0.0": {"assets": ["readme.txt"]}}}, "mod.json"
            )

    def test_atomic_write_leaves_the_old_file_when_the_swap_fails(self):
        """A failure between write and rename must not truncate the live file."""
        import unittest.mock as mock

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "catalog.json"
            target.write_text('{"old": true}', encoding="utf-8")

            with mock.patch("os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    build_catalog._atomic_write_text(target, '{"new": true}')

            self.assertEqual(target.read_text(encoding="utf-8"), '{"old": true}')
            self.assertEqual(
                [p.name for p in Path(tmp).iterdir()], ["catalog.json"],
                "the temp file must not be left behind",
            )

    def test_atomic_write_replaces_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "catalog.json"
            target.write_text("old", encoding="utf-8")
            build_catalog._atomic_write_text(target, "new")
            self.assertEqual(target.read_text(encoding="utf-8"), "new")
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["catalog.json"])

    def test_identical_icons_are_stored_once(self):
        """Two mods with the same icon bytes share one file and one URL."""
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "dist"
            staging = Path(tmp) / "staging"
            png = self._ttf_fixture_png() if hasattr(self, "_ttf_fixture_png") else None
            import base64
            # a 1x1 PNG, identical for both mods
            png = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
            )
            urls = []
            for mid in ("iconone", "icontwo"):
                d = Path(tmp) / mid
                d.mkdir()
                (d / "icon.png").write_bytes(png)
                mod_json = d / "mod.json"
                mod_json.write_text(json.dumps({
                    "id": mid, "name": mid, "author": "Dev", "description": "Same icon.",
                    "shared_icon_ok": True,
                    "releases": [{"version": "1.0.0", "minecraft_versions": ["1.26.45.1"],
                                  "download_type": "browser", "download_url": "https://example.com/x",
                                  "published_at": "2026-10-01T00:00:00Z"}],
                }) + "\n")
                mod, rep, _ = build_catalog.process_single_mod(
                    mod_json, {}, FakeHttpClient(),
                    hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                    hub_pages_base="https://me.github.io/LeviModHub",
                    strict=False, reuse_immutable=True, validate_icons=True,
                    normalize_icons=True, icons_staging_dir=staging,
                    require_pillow=True,
                )
                self.assertIsNotNone(mod, rep.errors)
                urls.append(mod["icon_url"])

            self.assertEqual(urls[0], urls[1], "both mods should point at one URL")
            self.assertEqual(len(list(staging.iterdir())), 1, "only one file should be staged")

    def test_rejected_icon_sets_warn_when_validate_icons_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "badicon"
            mod_dir.mkdir()
            (mod_dir / "icon.png").write_bytes(b"<svg></svg>")
            mod_json = mod_dir / "mod.json"
            mod_json.write_text(
                json.dumps({
                    "id": "badicon",
                    "name": "BadIcon",
                    "author": "Dev",
                    "description": "Test",
                    "releases": [{
                        "version": "1.0.0",
                        "minecraft_versions": ["1.26.45.1"],
                        "download_type": "browser",
                        "download_url": "https://example.com/dl",
                        "published_at": "2026-10-01T00:00:00Z",
                    }],
                }) + "\n",
                encoding="utf-8",
            )
            mod, rep, _ = build_catalog.process_single_mod(
                mod_json,
                {},
                FakeHttpClient(),
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False,
                reuse_immutable=True,
                validate_icons=False,
                normalize_icons=True,
                icons_staging_dir=Path(tmp) / ".icons-staging",
                require_pillow=True,
            )
            self.assertIsNotNone(mod)
            self.assertEqual(rep.status, "warn")
            self.assertTrue(rep.warnings)

    def test_branch_only_manifest_change_refreshes_older_releases(self):
        """A shared manifest change must reach every release, not just the newest."""
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "sharedmanifest"
            mod_dir.mkdir()
            mod_json = mod_dir / "mod.json"
            mod_json.write_text(
                json.dumps({
                    "id": "sharedmanifest",
                    "provider": "github",
                    "repository": "dev/sharedmanifest",
                    "manifest_mode": "branch_only",
                    "fallback_refs": ["main"],
                }) + "\n",
                encoding="utf-8",
            )
            releases_url = "https://api.github.com/repos/dev/sharedmanifest/releases?per_page=20"
            manifest_url = "https://raw.githubusercontent.com/dev/sharedmanifest/main/levimod.json"

            def _releases():
                return [
                    {
                        "tag_name": "v2.0.0",
                        "published_at": "2026-11-01T00:00:00Z",
                        "html_url": "https://github.com/dev/sharedmanifest/releases/tag/v2.0.0",
                        "body": "two",
                        "assets": [{"name": "sm.levipack", "browser_download_url":
                                    "https://github.com/dev/sharedmanifest/releases/download/v2.0.0/sm.levipack"}],
                    },
                    {
                        "tag_name": "v1.0.0",
                        "published_at": "2026-10-01T00:00:00Z",
                        "html_url": "https://github.com/dev/sharedmanifest/releases/tag/v1.0.0",
                        "body": "one",
                        "assets": [{"name": "sm.levipack", "browser_download_url":
                                    "https://github.com/dev/sharedmanifest/releases/download/v1.0.0/sm.levipack"}],
                    },
                ]

            def _manifest(mc):
                return json.dumps({
                    "schema_version": 1,
                    "id": "sharedmanifest",
                    "version": "1.0.0",
                    "minecraft_versions": mc,
                    "info": {"name": "Shared", "author": "Dev", "description": "Shared manifest mod."},
                })

            def _build(mc, previous):
                fake = FakeHttpClient(
                    json_map={releases_url: _releases()},
                    text_map={manifest_url: _manifest(mc)},
                )
                return build_catalog.process_single_mod(
                    mod_json,
                    previous,
                    fake,
                    hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                    hub_pages_base="https://me.github.io/LeviModHub",
                    strict=False,
                    reuse_immutable=True,
                    validate_icons=False,
                    normalize_icons=False,
                    require_pillow=False,
                )

            mod, rep, _ = _build(["1.26.45.1"], {})
            self.assertIsNotNone(mod)
            first = {r["version"]: r["minecraft_versions"] for r in mod["releases"]}
            self.assertEqual(first["1.0.0"], ["1.26.45.1"])

            mod2, rep2, _ = _build(["1.26.50.2"], {"sharedmanifest": mod})
            self.assertIsNotNone(mod2)
            second = {r["version"]: r["minecraft_versions"] for r in mod2["releases"]}
            self.assertEqual(second["2.0.0"], ["1.26.50.2"])
            self.assertEqual(second["1.0.0"], ["1.26.50.2"],
                             "older release kept stale compatibility metadata")

    def test_sweep_updates_latest_version_and_updated_at_when_newest_dropped(self):
        mods = [
            {
                "id": "tworel",
                "latest_version": "2.0.0",
                "updated_at": "2026-11-15T00:00:00Z",
                "releases": [
                    {
                        "version": "2.0.0",
                        "published_at": "2026-11-15T00:00:00Z",
                        "download_type": "direct",
                        "assets": [{"name": "v2.levipack", "download_url": "https://example.com/v2.levipack"}],
                    },
                    {
                        "version": "1.0.0",
                        "published_at": "2026-10-01T00:00:00Z",
                        "download_type": "direct",
                        "assets": [{"name": "v1.levipack", "download_url": "https://example.com/v1.levipack"}],
                    },
                ],
            }
        ]
        reports = {"tworel": build_catalog.ModReport(mod_id="tworel", source=Path("mods/tworel/mod.json"))}
        fh = FakeHttpClient(
            head_map={
                "https://example.com/v2.levipack": (404, "Not Found"),
                "https://example.com/v1.levipack": (200, "OK"),
            }
        )
        kept, _ = build_catalog.sweep_dead_links(mods, reports, fh, {})
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["latest_version"], "1.0.0")
        self.assertEqual(kept[0]["updated_at"], "2026-10-01T00:00:00Z")

    def test_shared_icon_ok_suppresses_expected_duplicates(self):
        records = {"a": ("same", "0" * 16), "b": ("same", "0" * 16)}
        reps = {
            "a": build_catalog.ModReport(mod_id="a", source=Path("mods/a/mod.json")),
            "b": build_catalog.ModReport(mod_id="b", source=Path("mods/b/mod.json")),
        }
        build_catalog.flag_duplicate_icons(records, reps, shared_icon_ok_ids={"a", "b"})
        self.assertEqual(reps["a"].warnings, [])
        self.assertEqual(reps["b"].warnings, [])

    def test_failed_build_leaves_no_orphan_icons_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            mods_root = Path(tmp) / "mods"
            good = mods_root / "goodmod"
            bad = mods_root / "badmod"
            good.mkdir(parents=True)
            bad.mkdir(parents=True)
            (good / "icon.png").write_bytes(_make_pillow_bytes("PNG", (64, 64)))
            (good / "mod.json").write_text(
                json.dumps({
                    "id": "goodmod",
                    "name": "Good",
                    "author": "Dev",
                    "description": "Good",
                    "releases": [{
                        "version": "1.0.0",
                        "minecraft_versions": ["1.26.45.1"],
                        "download_type": "browser",
                        "download_url": "https://example.com/good",
                        "published_at": "2026-10-01T00:00:00Z",
                    }],
                }) + "\n",
                encoding="utf-8",
            )
            (bad / "mod.json").write_text("{invalid json\n", encoding="utf-8")
            out_dir = Path(tmp) / "dist"
            with mock.patch.object(build_catalog, "MODS_ROOT", mods_root):
                rc = build_catalog.main([
                    "--no-fallback",
                    "--normalize-icons",
                    "--require-pillow",
                    "--output-dir",
                    str(out_dir),
                ])
            self.assertEqual(rc, 1)
            self.assertFalse((out_dir / "icons").exists())
            self.assertFalse((out_dir / ".icons-staging").exists())
            self.assertFalse((out_dir / "catalog.json").exists())

    def test_branch_only_reuses_previous_on_manifest_error_and_icon_cache_dedupes(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "m"
            mod_dir.mkdir()
            mod_json = mod_dir / "mod.json"
            mod_json.write_text(
                json.dumps({
                    "id": "m",
                    "provider": "github",
                    "repository": "dev/m",
                    "manifest_mode": "branch_only",
                    "fallback_refs": ["main"],
                }) + "\n",
                encoding="utf-8",
            )
            prev = {
                "m": {
                    "id": "m",
                    "name": "M",
                    "author": "Dev",
                    "description": "D",
                    "summary": "D",
                    "tags": [],
                    "releases": [{"version": "1.0.0", "published_at": "2026-10-01T00:00:00Z"}],
                }
            }
            fh = FakeHttpClient(
                json_map={
                    "https://api.github.com/repos/dev/m/releases?per_page=20": [
                        {
                            "tag_name": "v1.1.0",
                            "published_at": "2026-11-01T00:00:00Z",
                            "assets": [{"name": "M.levipack", "browser_download_url": "https://github.com/dev/m/releases/download/v1.1.0/M.levipack"}],
                        }
                    ]
                }
            )
            mod, rep, _ = build_catalog.process_single_mod(
                mod_json,
                prev,
                fh,
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=False,
                keep_going=True,
                reuse_immutable=True,
                validate_icons=False,
                normalize_icons=False,
                require_pillow=False,
            )
            self.assertEqual(rep.status, "frozen")
            self.assertEqual(mod["releases"][0]["version"], "1.0.0")

        png = _make_pillow_bytes("PNG", (64, 64))
        cache = build_catalog.IconNormCache()
        with mock.patch("build_catalog.normalize_icon_bytes", wraps=icon_validator.normalize_icon_bytes) as norm_spy:
            n1, hit1 = cache.get_or_normalize(png, "webp-lossless")
            n2, hit2 = cache.get_or_normalize(png, "webp-lossless")
        self.assertFalse(hit1)
        self.assertTrue(hit2)
        self.assertEqual(n1.sha256, n2.sha256)
        self.assertEqual(norm_spy.call_count, 1)

    def test_severity_policy_matrix_and_preserve_icon_mode(self):
        self.assertEqual(build_catalog.severity("repo_gone", False), "unavailable")
        self.assertEqual(build_catalog.severity("repo_gone", True), "fail")
        self.assertEqual(build_catalog.severity("network_error", False), "frozen")
        self.assertEqual(build_catalog.severity("network_error", True), "fail")
        self.assertEqual(build_catalog.severity("icon_cosmetic", False), "note")
        self.assertEqual(build_catalog.severity("icon_cosmetic", True), "note")
        self.assertEqual(build_catalog.severity("icon_structural", False), "warn")
        self.assertEqual(build_catalog.severity("icon_structural", True), "fail")

        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "pixelmod"
            mod_dir.mkdir()
            orig_png = _make_pillow_bytes("PNG", (64, 64))
            (mod_dir / "icon.png").write_bytes(orig_png)
            mod_json = mod_dir / "mod.json"
            mod_json.write_text(
                json.dumps({
                    "id": "pixelmod",
                    "name": "PixelMod",
                    "author": "Dev",
                    "description": "Pixel art",
                    "icon_normalize": "preserve",
                    "releases": [{
                        "version": "1.0.0",
                        "minecraft_versions": ["1.26.45.1"],
                        "download_type": "browser",
                        "download_url": "https://example.com/pm",
                        "published_at": "2026-10-01T00:00:00Z",
                    }],
                }) + "\n",
                encoding="utf-8",
            )
            staging = Path(tmp) / ".icons-staging"
            mod, rep, _ = build_catalog.process_single_mod(
                mod_json,
                {},
                FakeHttpClient(),
                hub_raw_base="https://raw.githubusercontent.com/me/LeviModHub/main",
                hub_pages_base="https://me.github.io/LeviModHub",
                strict=True,
                reuse_immutable=True,
                validate_icons=True,
                normalize_icons=True,
                icons_staging_dir=staging,
                require_pillow=True,
            )
            self.assertEqual(rep.status, "ok", rep.errors)
            self.assertRegex(
                mod["icon_url"],
                r"^https://me\.github\.io/LeviModHub/icons/[0-9a-f]{16}\.png$",
            )
            icon_file = mod["icon_url"].rsplit("/", 1)[-1]
            stored = (staging / icon_file).read_bytes()
            self.assertEqual(stored[:8], b"\x89PNG\r\n\x1a\n", "preserve keeps the PNG container")
            with Image.open(io.BytesIO(stored)) as got, Image.open(io.BytesIO(orig_png)) as want:
                self.assertEqual(got.convert("RGB").tobytes(), want.convert("RGB").tobytes())


if __name__ == "__main__":
    unittest.main()
