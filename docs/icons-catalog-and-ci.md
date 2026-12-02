# Icons, Catalog Output & CI Workflows

## 1. Icon rules and hub normalization

LeviLauncher renders mod icons with **Glide 5** on Android (`minSdkVersion 28`). Icon validation enforces compatibility and structural safety:

- **Allowed formats**: **static PNG, WebP, and JPEG** (via `icon_url`, `info.icon`, or local `mods/<id>/icon.<ext>`). PNG or WebP is recommended because JPEG lacks alpha transparency.
- **Rejected formats**: animated PNG (`acTL`), animated WebP (`ANIM`/`ANMF`), GIF, SVG, BMP, ICO, AVIF, and JPEG XL, as well as files containing embedded scripts/executables, CRC errors, or trailing polyglot bytes.
- **Size & resolution limits**:
  - Hard limits: `32×32` to `1024×1024`, max `1 MiB` (`1,048,576` bytes).
  - Recommended: square `≤ 512×512` and `≤ 256 KiB` (larger valid icons record advisory notes without turning status to `WARN`).
- **Hub normalization**: During `catalog.yml` builds (`--normalize-icons`), valid icons are decoded, stripped of EXIF/tEXt/XMP metadata, resized to `≤ 512×512`, and re-encoded to canonical WebP under `dist/icons/<id>.webp` with `icon_sha256`.
- **Duplicate detection**: Exact `SHA-256` and 64-bit `dHash` comparisons warn when distinct mod IDs share an identical/near-identical icon unless `"shared_icon_ok": true` is set.
- **Staging safety**: Normalized icons are written to `dist/.icons-staging` and atomically moved to `dist/icons` only after `catalog.json` writes, leaving no orphan icons on failure.
- **Opt-in AV scan**: ClamAV is **not** run in CI; `--clamav` / `--require-clamav` remain opt-in flags for local use.

## 2. `catalog.json` and generated artifacts (`dist/`)

`catalog.json` keeps `schema_version: 2` and all existing fields intact for older LeviLauncher builds while emitting minified JSON (`separators=(",", ":")`) and additive fields:

- **Top-level**: `schema_version: 2`, `generated_at`, `mods[]`.
- **Per mod**: legacy fields (`id`, `name`, `author`, `description` [capped at `1000` chars], `summary`, `homepage_url`, `tags`, `icon_url`, `legacy_names`, `releases[]`) plus additive fields (`latest_version`, `updated_at`, `readme_url`, `icon_sha256`, `license`, `screenshots`, `dependencies`, `min_launcher_version`, `deprecated`, `deprecation_reason`, `replaced_by`).
- **Per release / asset**: legacy fields plus `changelog_url`, `prerelease`, `min_launcher_version`, and `abi` (`arm64-v8a`, `armeabi-v7a`, `x86`, `x86_64`, `universal`). Inline `changelog` is capped to a `280`-char preview.

Additional files generated alongside `catalog.json` in `dist/`:

- **`meta.json`**: `schema_version`, `generated_at`, `mod_count`, `sha256` (semantic digest of `mods`), `changed`, `size_bytes`.
- **`verified.json`**: `{ "updated_at": "...", "urls": { "<url>": "<last-verified ISO-8601>" } }` backing the incremental dead-link sweep.
- **`icons/<id>.webp`**: normalized, metadata-stripped hub-hosted icons.

## 3. GitHub Actions workflows

- **PR Validation ([.github/workflows/pr-check.yml](../.github/workflows/pr-check.yml))**:
  1. Installs pinned dependencies from [scripts/requirements.txt](../scripts/requirements.txt).
  2. Runs offline schema checks (`python scripts/schema_validator.py --require-jsonschema`) across all mods.
  3. Runs unit tests (`python -m unittest discover -s tests -v`).
  4. Runs a live 3-provider smoke check (`--mods waila,levimap,moreinfo --strict --validate-icons --require-pillow`).
  5. If the PR touches `mods/`, strictly checks only the changed mods (`--changed-base ... --only-changed-mods --validate-icons`).
- **Catalog Publish ([.github/workflows/catalog.yml](../.github/workflows/catalog.yml))**:
  - Runs on `push` to `main` (path-filtered), `workflow_dispatch`, and every **24 hours** (`0 0 * * *`).
  - Runs `build_catalog.py --keep-going --normalize-icons --sweep-links --require-pillow --github-annotations`.
  - Skips GitHub Pages artifact upload and `deploy` when `meta.json` reports `changed: false` (unless triggered manually).
  - Writes summaries inline to `$GITHUB_STEP_SUMMARY` and escaped GitHub annotations (no log artifacts).

## 4. Useful local commands

```bash
python scripts/schema_validator.py --require-jsonschema
python -m unittest discover -s tests -v
python scripts/build_catalog.py --check-only --strict --no-fallback --mods your-mod-id --validate-icons --require-pillow
python scripts/build_catalog.py --no-fallback --keep-going --normalize-icons --sweep-links --output-dir dist
```
