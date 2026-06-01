# pyr3 feature-index integration plan (for ESF)

**Filed:** 2026-05-31 — paired with pyr3 issue **#48** (feature index
foundation, v1.2 milestone).
**Status:** spec'd in pyr3; ESF-side work tracked here for whenever the
corpus refreshes and a fresh feature-index needs to ride alongside the
chunk tar.

This document covers ONLY the ESF side. The full design spec, the
binary file layout, the bake CLI, and the runtime client all live in
pyr3 at `docs/superpowers/specs/2026-05-31-feature-index-foundation-design.md`.

---

## What ESF needs to do

Pyr3's v1.2 gallery surface (`/v1/gallery/p/N`, shipped 2026-05-31)
adds discovery features (filter by variation, filter by xform count,
sort by interestingness) that read from a **precomputed per-genome
feature index**. The index is a single binary file
(`features.flam3idx`, ~400-500 KB brotli-compressed) that needs to
ship to pyr3 via ESF's chunks Release pipeline — same
transport the per-gen `avail.flam3idx` files use today. Specifically the
**genome-only chunks tar** (`corpus-chunks-genome-{date}.tar`), which is
the only chunks artifact `release-build` emits as of #22 (2026-06-01) —
the "all" variant is opt-in via `sheep-fold chunk` for the day pyr3
supports animation rendering.

**The bake itself runs on the user's local GPU** (Apple M-series),
NOT in ESF's CI. The output file gets brought into ESF for packaging
into the Release asset. ESF doesn't need to add any GPU
infrastructure.

## Concrete steps when a corpus refresh ships

### One-time setup

1. **No tooling install needed in ESF.** The bake is a pyr3 CLI; ESF
   only needs a place to put the resulting file.
2. **Implemented 2026-06-01 (#22).** `sheep-fold release-build
   --features-idx PATH` packages the binary at the tar root of
   `corpus-chunks-genome-{date}.tar` (sibling of `gens.json`, NOT under
   any `<gen>/` subdir). Pyr3's client fetches it from
   `${BASE_URL}chunks/features.flam3idx`. The bake reads from
   `build/features.flam3idx` automatically via `scripts/build_release.sh`
   — pyr3's local bake just needs to write there.

### Per-refresh flow

1. **Pyr3 user runs the bake locally** against the ESF corpus checkout:
   ```
   cd /Users/matt/dev/MattAltermatt/pyr3
   npm run bake-features -- \
     --esf-root /Users/matt/dev/MattAltermatt/electric-sheep-fold \
     --tag corpus-chunks-genome-2026-MM-DD \
     --out /Users/matt/dev/MattAltermatt/electric-sheep-fold/build/features.flam3idx
   ```
   Job is ~3-4 hours on Apple M-series; resumable via the `.part`
   sidecar the bake script writes.

2. **Output file** (~400-500 KB brotli-compressed) lands in ESF's
   `build/features.flam3idx` (the path `scripts/build_release.sh`
   auto-picks up).

3. **ESF's `release-build` packages it.** No further action — the
   script forwards `--features-idx` to `sheep-fold release-build`,
   which threads it into `build_chunks_tar` at the genome-only chunks
   tar root.

4. **Release the tar as usual.** The Release tag MUST match the
   `--tag` passed to the bake CLI in step 1 — the binary header
   carries the tag and pyr3's client checks it.

5. **Pyr3 deploy.yml gets a one-line PR** bumping
   `CHUNK_RELEASE_TAG` to the new tag, same as past chunk refreshes
   (see `project-deploy-mechanism` memory).

## File contract (consumed by pyr3)

For ESF's purposes the file is opaque — ESF just packages it. Full
binary spec is in pyr3 at the spec path above. Two ESF-relevant
properties:

- **Filename:** `features.flam3idx` (lowercase, exact).
- **Location in tar:** chunks root (e.g.
  `corpus-chunks-genome-2026-MM-DD/features.flam3idx`), not under
  any `<gen>/` subdir.

## When NOT to rebake

The feature index is content-derived: any change to a sheep's
`.flame` XML or the variation set pyr3 supports requires a rebake.
Common cases:

- **Corpus refresh** (new genomes added, old genomes corrected) → rebake.
- **Pyr3 adds a new variation kernel** (extends `src/variations.ts`)
  → rebake so the bitset reflects the new index. Pyr3's
  `VARIATION_NAMES` map is the source of truth for bit position.
- **Score formula tweak** → NO rebake. The formula lives client-side
  in pyr3 (`src/feature-score.ts`), reads from the same raw stats.

## What ESF does NOT need to do

- **No bake script in ESF.** The bake is a pyr3 tool; ESF just receives
  the output.
- **No GPU in ESF's CI.** Bake compute lives on the user's local
  machine.
- **No XML schema changes** to existing `.flame` files. The index
  is derived from existing data.
- **No new dependency on pyr3** in ESF's pyproject.toml. The
  coupling is via the binary file format, owned in pyr3's spec.

## Verification

When a refresh ships, sanity-check by:

1. **Local:** `xxd features.flam3idx | head -3` — confirm magic
   bytes `pyf3` (offset 0-3) + version byte (offset 4 = 0x01 for
   v1.2 layout).
2. **Live:** after pyr3's deploy.yml lands, load
   https://pyr3.app/v1/gallery in Chrome devtools — Network tab
   should show a successful `chunks/features.flam3idx` fetch with
   no console errors. Once #49 ships, the filter chips reflect
   the new corpus.

## Future-facing notes

- **Schema bumps:** if pyr3 needs to extend the record layout (a new
  field, a different quantization, a perceptual hash for find-similar),
  the schema version byte at offset 4 bumps. ESF doesn't care — same
  packaging path. Pyr3's client gates on the version and falls back
  cleanly if a stale index is fetched against a newer pyr3 deploy.
- **Incremental bake:** v1.2 ships full-corpus bake only. If corpus
  refresh cadence rises and 3-4h becomes painful, an incremental
  bake (re-render only changed sheep, splice into the existing file)
  is the obvious next step — that's pyr3-side work.

---

_Pair doc: pyr3 spec at
`docs/superpowers/specs/2026-05-31-feature-index-foundation-design.md`._
