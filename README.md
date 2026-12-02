# LeviModHub

[LeviModHub](https://github.com/QYCottage/LeviModHub) publishes a mod catalog for Minecraft: Bedrock launchers. `catalog.json` is a plain HTTPS document with no client-specific format, so any launcher that reads it can offer these mods; [LeviLauncher](https://github.com/LiteLDev/LeviLauncher-Android) for Android is the reference consumer: it has read this catalog since **v1.5.22**, and `schema_version: 2` since **v1.5.23**.

A mod can be registered here as a static entry, or it can publish its own manifest so that new releases are discovered automatically — from GitHub Releases, or from a stable `levimod.json` URL.

Discord developers can publish releases and updates using `[LeviMod]` messages in the forum posts they created. See [Discord publishing](docs/discord-publishing.md) for ownership rules, the release format, optional update fields and attachment mirroring.

## Documentation

| Page | Covers |
| --- | --- |
| [`mod.json` reference](docs/mod-json.md) | The registration file every mod needs: fields per provider, `manifest_mode`, `override_mode`. |
| [`levimod.json` reference](docs/levimod-json.md) | The upstream manifest a mod publishes so new releases are picked up automatically. |
| [Discord publishing](docs/discord-publishing.md) | Publishing a release from a forum post with `[LeviMod]`, and who is allowed to. |
| [Icons, catalog output & CI](docs/icons-catalog-and-ci.md) | Icon formats and normalization, what lands in `dist/`, and what the workflows check. |
| [Hub behavior & error handling](docs/hub-behavior.md) | What a build reports, when it warns instead of failing, and what it caches. |
| [Good practice](docs/good-practice.md) | Versioning, tagging and release habits that keep a mod updating without surprises. |
| [Changelog](CHANGELOG.md) | Catalog format versions and how they map to `schema_version`. |

## Catalog format

`catalog.json` is published at `schema_version: 2`. Within that, this repository currently produces the **2.1.0** shape, which is a strict extension of 2.0.0: every 2.0.0 field keeps its name, type and meaning, and everything added since is optional.

A launcher or tool written against 2.0.0 keeps working unchanged. It ignores fields it does not recognise — but it will not display or act on them either, so `license`, `screenshots`, `links`, `deprecated`, `abi` and `min_launcher_version` are simply invisible until the reader is updated. Nothing breaks; some of the catalog goes unused. [CHANGELOG.md](CHANGELOG.md) lists exactly what 2.1.0 added.

Each mod carries `summary` for the mod card, `description` for the full explanation, and a `changelog` per release. Set `info.summary` and a top-level `changelog` in the manifest to control them; when `summary` is absent the hub derives one from `description`. URL registrations can keep immutable snapshots in `metadata_urls`, newest first, so closely spaced updates preserve release history.

## GitHub Releases

For mods that publish files through GitHub Releases, add a `levimod.json` file to the root of the mod repository.

A working example can be found here:

[BedrockTools `levimod.json`](https://github.com/QYCottage/BedrockTools/blob/main/levimod.json)

Example:

```json
{
  "schema_version": 1,
  "id": "your-mod-id",
  "version": "1.0.0",
  "minecraft_versions": [
    "1.26.6X.X"
  ],
  "info": {
    "name": "Your Mod",
    "author": "Your Name",
    "description": "A short description of your mod.",
    "homepage_url": "https://github.com/you/your-mod",
    "icon": "assets/icon.png",
    "tags": [
      "Utility",
      "HUD"
    ]
  },
  "changelog": "First release.",
  "release_assets": {
    "include": [
      "*.levipack",
      "*.so"
    ],
    "labels": {
      "YourMod.levipack": "LeviPack",
      "libYourMod.so": "Native library"
    },
    "abis": {
      "libYourMod.so": "arm64-v8a"
    }
  }
}
```

Optional, and worth setting when they apply:

- `changelog` — release notes. The catalog keeps a 500-character preview and links the full text through `changelog_url`.
- `prerelease: true` — keeps a release out of the catalog unless the mod sets `include_prereleases`.
- `release_assets.abis` — maps asset filenames to ABIs so a client picks the right one instead of guessing.
- `min_launcher_version` — refuses the release to clients older than this.
- `info.summary`, `info.license`, `info.screenshots`, `info.links` — used by readers on catalog 2.1.0, ignored by older ones.

Then add this to LeviModHub:

```text
mods/your-mod-id/mod.json
```

```json
{
  "id": "your-mod-id",
  "provider": "github",
  "repository": "you/your-mod",
  "metadata_path": "levimod.json",
  "include_prereleases": false,
  "max_releases": 20,
  "enabled": true
}
```

Once the registration is merged, new GitHub releases are picked up automatically.

## Custom download links

Mods that use MediaFire, a website, a CDN, or another download service can also update automatically.

The important part is that the `levimod.json` URL stays the same. The actual download link inside it can change every release.

A simple way to do this is to keep `levimod.json` in the mod's GitHub repository, even if the mod file itself is hosted somewhere else.

Example:

```json
{
  "schema_version": 1,
  "id": "your-mod-id",
  "version": "2.0.0",
  "minecraft_versions": [
    "1.26.45.1"
  ],
  "published_at": "2026-09-13T00:00:00Z",
  "info": {
    "name": "Your Mod",
    "author": "Your Name",
    "description": "A short description of your mod.",
    "homepage_url": "https://github.com/you/your-mod",
    "tags": [
      "Utility"
    ]
  },
  "download": {
    "type": "browser",
    "url": "https://example.com/your-new-download-link"
  }
}
```

Then add this to LeviModHub:

```json
{
  "id": "your-mod-id",
  "provider": "url",
  "metadata_url": "https://raw.githubusercontent.com/you/your-mod/main/levimod.json",
  "max_releases": 20,
  "enabled": true
}
```

For a page such as MediaFire, use:

```json
"type": "browser"
```

Use `"type": "ad"` for a link shortener that shows an interstitial before the file, which is what several published mods use today.

For a direct `.levipack`, `.so`, `.zip`, or `.mcmod` URL, include `sha256`:

```json
"download": {
  "type": "direct",
  "url": "https://example.com/YourMod.levipack",
  "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
}
```

If a direct URL does not end with the real file name, add `name`:

```json
"download": {
  "type": "direct",
  "url": "https://example.com/download?id=123",
  "name": "YourMod.levipack",
  "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
}
```

When releasing a new version, only update the mod's own `levimod.json`:

- `version`
- `minecraft_versions`
- `published_at`
- `download.url`

LeviModHub checks the metadata automatically. No new LeviModHub pull request is needed for normal updates.

The hub keeps previously published versions, up to `max_releases`.

## Minecraft versions

Use an exact Minecraft version:

```json
"minecraft_versions": [
  "1.26.45.1"
]
```

Multiple versions can be listed:

```json
"minecraft_versions": [
  "1.26.45.1",
  "1.26.50.2"
]
```

`X` can be used for a compatible range:

```json
"minecraft_versions": [
  "1.26.5X.X"
]
```

`>=` can be used when a mod supports one version and every newer version:

```json
"minecraft_versions": [
  ">=1.26.45.1"
]
```

## Choosing a provider

| Provider | Use when |
| --- | --- |
| `static` | The mod has no upstream release feed, or you want to pin exact downloads inside `mod.json`. |
| `github` | Releases are published on GitHub, optionally with a `levimod.json` in the repository. |
| `url` | Metadata lives at a stable HTTPS URL, wherever the files themselves are hosted. |

See the [`mod.json` reference](docs/mod-json.md) for per-provider fields and hub-level overrides.


