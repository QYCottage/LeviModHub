# `levimod.json` Reference

A `levimod.json` in a mod's own repository lets the hub pick up new releases without anyone editing this repository. The builder reads it on every run, so a version published upstream appears in the catalog within a day. It is validated against [schemas/levimod.schema.json](../schemas/levimod.schema.json).

## 1. Top-level fields

| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `schema_version` | integer | Yes | Must be `1`. |
| `id` | string | Yes | Must match `mod.json`'s `id`. |
| `version` | string | Conditional | Release version matching the GitHub tag (without `tag_prefix`). Required unless inline `releases[]` is provided. |
| `minecraft_versions` | string[] | Conditional | Supported Minecraft versions (supports exact, `X`/`x`/`*` wildcards like `1.26.5X.X` or `1.26.5*`, and numeric `>=` like `>=1.26.45.1`). Required unless `releases[]` is provided. |
| `info` | object | Yes | Mod metadata (`name`, `author`, `description`, etc.). |
| `published_at` | string | URL mode | ISO-8601 timestamp with timezone (e.g. `2026-10-01T00:00:00Z`). Optional for `github` mode (GitHub release timestamp is used). |
| `changelog` | string | No | Release notes (up to `16000` chars; `catalog.json` stores a `500`-char preview + `changelog_url`). |
| `prerelease` | boolean | No | Marks release as prerelease. |
| `min_launcher_version` | string | No | Optional minimum client version gate. |
| `release_assets` | object | No | Asset filter and metadata rules for `github` mode. |
| `download` | object | URL mode | Single-release download config (`type`, `url`, `sha256`, `name`, `label`, `abi`, `size`). |
| `releases` | object[] | No | Inline release history list for `url` mode (alternative to multiple `metadata_urls` snapshots). |
| `discord_source` | object | No | Used by Discord publishing (`guild_id`, `thread_id`, `message_id`) to generate `source_url` and `changelog_url`. |

## 2. `info` fields

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `name` | string | Yes | Display name (capped at `80` chars in catalog). |
| `author` | string | Yes | Author credit (capped at `120` chars). |
| `description` | string | Yes | Full description (capped at `1000` chars in the catalog; longer text is trimmed with a warning). |
| `summary` | string | No | Short card preview (`1`–`240` chars; auto-derived from `description` if omitted). |
| `homepage_url` | string | No | HTTPS URL (defaults to `https://github.com/<repository>` in `github` mode). |
| `icon` | string | No | Relative path inside repo (resolved via `raw.githubusercontent.com` or `urljoin`). |
| `icon_url` | string | No | Explicit HTTPS icon URL (takes precedence over `icon`). |
| `tags` | string[] | No | Up to `10` tags (`24` chars each in catalog). |
| `license` | string | No | SPDX license identifier (e.g. `"MIT"`, `"GPL-3.0"`). |
| `screenshots` | string[] | No | Up to `20` HTTPS screenshot URLs. |
| `links` | object | No | Optional `source_url`, `issues_url`, `discord_url`, `donate_url`, `wiki_url` (`links.source_url` falls back into `homepage_url` if `homepage_url` is unset). |
| `dependencies` | array | No | Mod ID strings or `{ "id": "...", "version": "...", "optional": true }`. |
| `min_launcher_version` | string | No | Optional mod-level launcher version requirement. |

## 3. `release_assets` (GitHub provider)

```json
"release_assets": {
  "include": ["*.levipack", "*.so", "*.mcmod"],
  "exclude": ["*-debug.so"],
  "labels": {
    "YourMod.levipack": "LeviPack",
    "libYourMod-arm64-v8a.so": "ARM64 Native"
  },
  "abis": {
    "libYourMod-arm64-v8a.so": "arm64-v8a"
  }
}
```

- Supported direct asset extensions: `.levipack`, `.zip`, `.so`, `.mcmod`. `.apk` files are ignored; the catalog has no asset type for them.
- If `abis` is omitted for a file, the builder automatically infers `arm64-v8a`, `armeabi-v7a`, `x86_64`, or `x86` from the filename when possible.

### `branch_only` trade-offs

When `mod.json` uses `"manifest_mode": "branch_only"` (for repos whose older release tags lack or froze `levimod.json`):

- One `levimod.json` from the target branch is reused across **all** releases.
- `minecraft_versions` and `release_assets` rules come from today's branch rather than historical tags, so older releases share the current branch's compatibility list.
- Each release's own GitHub release body supplies its `changelog` preview.

## 4. `download` & inline `releases[]` (URL provider)

- For `"type": "direct"`, **`sha256` is recommended**. If omitted, the builder streams the asset once to compute and cache its digest with a warning (failing only in `--strict` if unreachable). Direct hosts other than `github.com` succeed with a warning.
- For `"type": "browser"` or `"type": "ad"`, `sha256` is not required.

### Example: URL manifest with inline `releases[]`

```json
{
  "schema_version": 1,
  "id": "your-mod-id",
  "info": {
    "name": "Your Mod",
    "author": "Your Name",
    "description": "Full explanation of your mod.",
    "summary": "Short card summary.",
    "license": "MIT",
    "tags": ["Utility"]
  },
  "releases": [
    {
      "version": "2.0.0",
      "minecraft_versions": ["1.26.5X.X"],
      "published_at": "2026-11-12T00:00:00Z",
      "changelog": "Added ARM64 build.",
      "download": {
        "type": "direct",
        "url": "https://github.com/you/your-mod/releases/download/v2.0.0/YourMod-arm64.levipack",
        "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        "abi": "arm64-v8a"
      }
    },
    {
      "version": "1.0.0",
      "minecraft_versions": ["1.26.45.1"],
      "published_at": "2026-10-01T00:00:00Z",
      "download": {
        "type": "browser",
        "url": "https://example.com/your-mod-v1"
      }
    }
  ]
}
```
