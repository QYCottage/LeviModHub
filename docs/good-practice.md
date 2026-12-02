# Good practice

Habits that keep a mod updating without surprises. None of this is enforced — the
hub will accept a mod that ignores all of it — but each item exists because
something broke without it.

## Prefer `levimod.json` over a static entry

A static `mod.json` lists every release by hand. It works, and it is the right
choice when a mod has no upstream feed at all, but every new version needs a pull
request here.

If the files are published anywhere with a stable URL — GitHub Releases, a CDN, a
file host — publish a `levimod.json` instead and let the hub read it. You ship a
release once and the catalog catches up on its own.

```
static  → you edit this repository for every release
github  → the hub reads your releases; nothing to edit here
url     → the hub reads one manifest URL you control; nothing to edit here
```

## Put `levimod.json` in the repository, even when the files are elsewhere

The manifest URL must stay the same forever; the download link inside it may
change every release. Keeping the manifest in a repository you control is the
cheapest way to guarantee that. A file host can change its URL scheme; a
`raw.githubusercontent.com` path will not.

## Bump `version` before you tag, not after

The most common cause of a mod that stops updating:

```json
{ "version": "1.0.5" }   // levimod.json at tag v1.0.6
```

The hub compares the manifest's `version` with the release tag. If they disagree,
that release is skipped — by design, because a mismatch usually means the
manifest belongs to a different build.

Tag first, then edit the version, and every tag carries the previous release's
manifest. Two ways out:

- **Edit `levimod.json` and tag the commit that contains it.** Preferred: the
  manifest at a tag then always describes that tag.
- **Use `"manifest_mode": "branch_only"`.** The hub reads one manifest from your
  default branch and takes versions from tags, so the per-tag copy stops
  mattering. This is the right choice for a repository that has already shipped
  tags with stale manifests, and it is what several mods here use.
- **For tags already out with no manifest at all**, `branch_only` applies the
  current compatibility list to every one of them. If that is wrong — an old
  `.so` built for an older Minecraft — say so per release with
  [`release_overrides`](mod-json.md#4-overriding-a-single-release) rather than
  letting the default over-claim.

## Keep the tag prefix consistent

`tag_prefix` defaults to `"v"`. A repository that tags `1.0.0` rather than
`v1.0.0` must set `"tag_prefix": ""`, or every tag is rejected and the error
blames missing assets rather than the prefix.

## Use real version numbers in `minecraft_versions`

| Written | Means |
| --- | --- |
| `1.26.45.1` | exactly that build |
| `1.26.4X.X` | any `1.26.4x.y` |
| `1.26.5*` | anything starting `1.26.5` |
| `>=1.26.45.1` | that build and newer, numeric comparison |

A native library usually targets one Minecraft build. Claiming more than you have
tested means a crash at load on someone else's device, so prefer the narrowest
list that is true.

`>=1.26.xx.x` is not a version — the comparator cannot read `xx` inside a range
and the release ends up matching nothing. Use `1.26.X.X`.

## Keep asset names boring

- One file per platform, with the ABI in the name: `YourMod-arm64-v8a.levipack`.
- `.levipack`, `.so`, `.zip` and `.mcmod` are picked up. `.apk` is ignored — the
  catalog has no asset type for it.
- Declare `release_assets.abis` rather than relying on the name being guessed
  correctly.
- Don't rename an asset between releases without a reason; the digest is tied to
  the file, and a renamed file looks like a new asset.

## Provide `sha256` when GitHub does not

GitHub release assets carry a digest the hub reads automatically. Files served
from anywhere else need one in the manifest, and the hub will download and hash
the file once if you omit it. Omitting it is allowed; leaving it absent forever
means clients install unverified.

## Icons

Square, PNG or WebP, 512×512 or smaller. The hub re-encodes and resizes anything
that is valid, so a large source file costs you nothing except the upload — but a
JPEG with no alpha, or an SVG, either loses its transparency or cannot be
rendered at all.

## Never change an `id`

The catalog ID is the installed identity. Renaming the display name is fine and
recorded in `legacy_names`; changing `id` makes an installed copy look like a
different mod.

## Prereleases

Mark them `"prerelease": true` in the manifest. They are kept out of the catalog
unless the registration sets `"include_prereleases": true`, so a beta does not
reach everyone by accident. If most of your releases are betas, that switch is
what you want — but remember the catalog will then show a beta as the latest
version.
