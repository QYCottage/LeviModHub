# Icons, Catalog Output & CI Workflows

What an icon may be, what the published catalog and its companion files look like, and what the workflows verify before anything is deployed.

## 1. Icon pipeline & normalization

Two format lists matter, and they are not the same one.

**What the catalog serves** is limited by the reference client's decode stack, not
by Android. The launcher reads icons through [Glide 5](https://github.com/bumptech/glide)
on `minSdkVersion 28`; Glide hands the bytes to `BitmapFactory` and registers no
extra decoder. That draws PNG, WebP and JPEG on every supported API level and
nothing else — AVIF needs API 31 even with a decoder, JPEG XL has none at all.

**What we accept as input** is wider, because every icon is re-encoded before it
is served. A format the client cannot draw still works as a source:

| Input | Served as | Notes |
| --- | --- | --- |
| PNG, JPEG, WebP | WebP, or the original format under `preserve` | Decoded by the client as-is |
| AVIF, JPEG XL | WebP only | Decoded here, never shipped — `preserve` does not apply |
| GIF (static), TIFF, BMP | WebP only | Decoded here, never shipped — `preserve` does not apply |

`preserve` keeps the container only for PNG, JPEG and WebP. Ask for it on an AVIF
and the icon is converted to WebP anyway, with a note saying so: keeping the
container would serve something no client can draw.

- **Structural rejections**: undecodable files, SVG/HTML, embedded executables/archives, CRC/container polyglots, decompression bombs, and animation (`acTL`, `ANIM`/`ANMF`, multi-frame GIF, animated AVIF).
- **Cosmetic handling (never rejected)**: oversized input bytes (up to `8 MiB` DoS guard), dimensions above the target, non-square aspect ratio, JPEG without alpha, and extension/format mismatches are logged as advisory `NOTE`s and normalized cleanly.

### Every icon is re-encoded

The bytes served are never the bytes uploaded. Each icon is decoded to pixels and
re-encoded from scratch, which drops **all** metadata — EXIF, ICC profile, XMP,
PNG text chunks, comments — along with any trailing data the original container
carried. Only the pixels survive. A valid image is never rejected for its
metadata; the metadata simply does not reach the catalog.

- `"webp-lossless"` *(default)*: resizes to `≤ 512×512`, saves lossless WebP (`lossless=True, method=6`), and checks the `≤ 256 KiB` output cap. If lossless will not fit — a photographic icon can exceed it at 512 px — the same pixels are saved as lossy WebP instead of falling back to the untouched original.
- `"webp-lossy"`: saves lossy WebP (`quality=90, method=6`) under `≤ 256 KiB`.
- `"preserve"`: keeps the **original format** rather than converting to WebP — PNG stays PNG, JPEG stays JPEG, WebP stays WebP. It is still re-encoded from pixels, so metadata is dropped and the result is bounded at `≤ 1024×1024` and `≤ 1 MiB`. Use it for pixel art that a WebP round-trip would soften. It has no effect on AVIF, JPEG XL, GIF, TIFF or BMP.

- **Security & hygiene**: duplicate exact `SHA-256` / 64-bit `dHash` icons warn unless `"shared_icon_ok": true`, and a shared icon is stored once. Icons stage in `.icons-staging` and swap atomically after `catalog.json` writes.

## 2. `catalog.json` & generated artifacts (`dist/`)

`catalog.json` is minified JSON with `schema_version: 2` — no indentation and no trailing newline, roughly a third of the pretty-printed size. Every field below is optional; a reader that ignores unknown keys works unchanged. [CHANGELOG.md](../CHANGELOG.md) tracks what each catalog version added.

- **Top-level**: `generated_at`.
- **Per mod**: `latest_version`, `updated_at`, `readme_url`, `icon_sha256`, `license`, `screenshots`, `dependencies`, `min_launcher_version`, `deprecated`, `deprecation_reason`, `replaced_by` (`description` capped at `1000` chars).
- **Per release / asset**: `changelog` (`500`-char preview), `changelog_url`, `prerelease`, `min_launcher_version`, and `abi` (explicit or inferred). Only `.levipack`, `.zip`, `.so`, and `.mcmod` assets are included — `.apk` files are ignored.

Sidecar artifacts in `dist/`, all minified unless `--pretty` is passed:
- `meta.json` — `mod_count`, `sha256` (semantic `mods` digest), `changed`, `size_bytes`. It is the file a client polls, so it stays small.
- `verified.json` — URL verification timestamps for the link sweep, pruned to URLs the catalog still references.
- `icons/<sha256-prefix>.<ext>` — hub-hosted normalized (or preserved) icons, named by content. Two mods with the same icon share one file and one `icon_url` instead of the bytes being stored and served twice.
- `assets/default-mod-icon.webp` (in the repository, not in `dist/`) — a 512x512 lossless WebP served for any mod whose own icon was rejected, so a bad icon costs the mod its branding but not its place in the list. It is copied to `dist/icons/` under its content hash and never re-encoded.

## 3. Workflows & local checks

- **[pr-check.yml](../.github/workflows/pr-check.yml)** — offline schema validation, unit tests, a three-provider live smoke check (`waila,levimap,moreinfo`), then strict validation of the mods the PR changed. Capped at 20 minutes because someone is waiting on it.
- **[catalog.yml](../.github/workflows/catalog.yml)** — on `main` pushes, manual dispatch, and every 24 hours (`0 0 * * *`), running `--keep-going --normalize-icons --sweep-links`. Deploy is skipped when `meta.json` reports `changed: false`. No job timeout: the per-mod deadline bounds the work, and a daily run over a few dozen mods gains nothing from a second cap.

Both cache `scripts/requirements.txt` through `setup-python`.

```bash
python scripts/schema_validator.py --require-jsonschema
python -m unittest discover -s tests -v
python scripts/build_catalog.py --check-only --strict --no-fallback --mods your-mod --validate-icons --require-pillow
```
