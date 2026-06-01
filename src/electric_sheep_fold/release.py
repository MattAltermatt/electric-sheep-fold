"""Release-artifact build for electric-sheep-fold v0.4.

Reads on-disk chunked corpus state and produces dated ``build/release/``
artifacts on demand:

* ``gen-{N}-{YYYY-MM-DD}.zip`` — per-generation; ZIP DEFLATE-9. Members:
  ``MANIFEST.csv``, ``missing.txt``, ``{bucket}/electricsheep.{N}.{id}.flam3``.
* ``corpus-all-{YYYY-MM-DD}.tar.xz`` — mega-bundle; full corpus tree
  including ``{gen}/MANIFEST.csv``, ``{gen}/missing.txt``,
  ``{gen}/{bucket}/electricsheep.{N}.{id}.flam3``, ``_index/*``,
  ``ATTRIBUTION.md``. LZMA preset 6.
* ``INDEX.md`` + ``index.json`` — regenerated via ``sheep-fold index``.
* ``ATTRIBUTION.md`` — copied from ``corpus/ATTRIBUTION.md``.

Overlay invariant: per-gen zip extracted under ``{gen}/`` produces the
same on-disk tree as the matching subset of the mega-bundle. Consumers
can grab piecemeal or all-in-one and they fit together.

All zip / tar.xz writes are atomic (``.tmp`` + ``os.replace``). Sheep
ids iterate in sorted order for reproducible byte-stable output (modulo
member timestamps).
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import lzma
import os
import re
import shutil
import tarfile
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable

from electric_sheep_fold.chunk import build_chunks_tar
from electric_sheep_fold.extract import MANIFEST_COLUMNS, extract_metadata
from electric_sheep_fold.index import build_index
from electric_sheep_fold.layout import (
    ARCHIVE_BASE_URL,
    BASE_URL_DEFAULT,
    LIVE_GENS,
    archive_url,
    bucket_for,
    flam3_filename,
    remote_url,
)
from electric_sheep_fold.layout import FLAM3_RE as _FLAM3_RE
from electric_sheep_fold.manifest import MissingSet

log = logging.getLogger(__name__)

_SEALED_ZIP_RE = re.compile(r"^\d{5}-\d{5}\.zip$")
_GEN_DIR_RE = re.compile(r"^\d+$")


def _default_source_url_for(gen: int) -> Callable[[int], str]:
    """Default source-URL builder per gen (live → v3d0, dead → archive)."""
    if gen in LIVE_GENS:
        return lambda sid: remote_url(gen, sid, BASE_URL_DEFAULT)
    return lambda sid: archive_url(gen, sid, ARCHIVE_BASE_URL)


def _gather_gen_data(
    gen: int, corpus_root: Path
) -> tuple[dict[int, bytes], MissingSet]:
    """Return ``{sheep_id: content_bytes}`` + loaded MissingSet for one gen.

    Auto-detects mode:

    * **loose** (v0.3 native) — ``corpus/{gen}/electricsheep.{gen}.*.flam3``
      files on disk
    * **sealed** (v0.2 transit) — single ``corpus/{gen}/?????-?????.zip``
      contains the flam3s
    * **hybrid** — both shapes present; loose entries win on id collision
      (transient migration state, not expected post-Phase D)

    Sheep ids returned in insertion order; callers that need determinism
    should sort the dict keys themselves.
    """
    gen_dir = corpus_root / str(gen)
    if not gen_dir.is_dir():
        raise FileNotFoundError(f"gen dir not found: {gen_dir}")

    sealed_zips = sorted(gen_dir.glob("?????-?????.zip"))
    loose_paths = sorted(gen_dir.rglob(f"electricsheep.{gen}.*.flam3"))
    # Hybrid is a transient unseal-in-progress state; safe to read both
    # (loose overrides sealed on id collision below) but worth flagging so
    # an operator notices a half-finished migration before shipping a
    # release built from mixed sources.
    if sealed_zips and loose_paths:
        log.warning(
            "gen %d: hybrid shape (%d sealed zip(s) + %d loose .flam3) — "
            "likely an interrupted unseal; run `sheep-fold unseal --gen %d` "
            "to finish before building releases",
            gen, len(sealed_zips), len(loose_paths), gen,
        )

    records: dict[int, bytes] = {}

    # Sealed zips first; loose overrides on collision (hybrid case).
    for zip_path in sealed_zips:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for name in zf.namelist():
                m = _FLAM3_RE.match(name)
                if not m:
                    continue
                records[int(m.group(2))] = zf.read(name)

    for flam3_path in loose_paths:
        m = _FLAM3_RE.match(flam3_path.name)
        if not m:
            continue
        records[int(m.group(2))] = flam3_path.read_bytes()

    missing = MissingSet(gen_dir / "missing.txt")
    missing.load()
    return records, missing


def _build_manifest_bytes(
    gen: int,
    records: dict[int, bytes],
    *,
    source_url_for: Callable[[int], str],
    fetched_at: datetime,
) -> bytes:
    """Build MANIFEST.csv bytes via extract.extract_metadata, sorted by id."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=MANIFEST_COLUMNS)
    writer.writeheader()
    for sheep_id in sorted(records):
        row = extract_metadata(
            content=records[sheep_id],
            sheep_id=sheep_id,
            source_url=source_url_for(sheep_id),
            fetched_at=fetched_at,
        )
        writer.writerow(row)
    return buf.getvalue().encode("utf-8")


def _build_missing_bytes(missing: MissingSet) -> bytes:
    """Render MissingSet in its on-disk format (id-per-line, sorted)."""
    ids = missing.sorted_ids()
    return ("".join(f"{sid}\n" for sid in ids)).encode("utf-8")


def _gen_zip_filename(gen: int, build_date: date) -> str:
    return f"gen-{gen}-{build_date.isoformat()}.zip"


def _mega_tarxz_filename(build_date: date) -> str:
    return f"corpus-all-{build_date.isoformat()}.tar.xz"


def _chunks_tar_filename(build_date: date) -> str:
    """Filename for the release-build chunks artifact.

    As of #22 (2026-06-01), release-build emits ONLY the genome-only variant
    — the kind pyr3 actually loads. The "all" variant remains available via
    ``sheep-fold chunk`` (no flag) for the day pyr3 adds animation rendering.
    """
    return f"corpus-chunks-genome-{build_date.isoformat()}.tar"


def build_gen_zip(
    gen: int,
    corpus_root: Path,
    out_dir: Path,
    *,
    build_date: date | None = None,
    source_url_for: Callable[[int], str] | None = None,
    fetched_at: datetime | None = None,
) -> Path:
    """Build ``out_dir/gen-{gen}-{date}.zip`` from ``corpus/{gen}/`` state.

    Contents (v0.4 chunked):

    * ``MANIFEST.csv`` (regenerated via ``extract.extract_metadata``)
    * ``missing.txt`` (id-per-line, sorted; mirrors on-disk format)
    * ``{bucket}/electricsheep.{gen}.{id}.flam3`` — chunked tree mirroring
      disk layout, so ``unzip -d {gen}/`` reproduces the corpus tree.

    Atomic write via ``.tmp`` + ``os.replace``. Returns the written path.
    """
    records, missing = _gather_gen_data(gen, corpus_root)
    if source_url_for is None:
        source_url_for = _default_source_url_for(gen)
    if fetched_at is None:
        fetched_at = datetime.now(tz=timezone.utc)
    if build_date is None:
        build_date = datetime.now(tz=timezone.utc).date()

    manifest_bytes = _build_manifest_bytes(
        gen, records, source_url_for=source_url_for, fetched_at=fetched_at
    )
    missing_bytes = _build_missing_bytes(missing)

    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / _gen_zip_filename(gen, build_date)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    with zipfile.ZipFile(
        tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as zf:
        zf.writestr("MANIFEST.csv", manifest_bytes)
        zf.writestr("missing.txt", missing_bytes)
        for sheep_id in sorted(records):
            arcname = f"{bucket_for(sheep_id)}/{flam3_filename(gen, sheep_id)}"
            zf.writestr(arcname, records[sheep_id])
    os.replace(tmp, dest)
    log.info(
        "built %s (%d sheep, %d missing)", dest.name, len(records), len(missing)
    )
    return dest


def _build_gen_zip_from_bytes(
    gen: int,
    out_dir: Path,
    build_date: date,
    *,
    manifest_bytes: bytes,
    missing_bytes: bytes,
    records: dict[int, bytes],
) -> Path:
    """Same shape as ``build_gen_zip`` but accepts already-computed manifest +
    missing bytes (and the records dict). Used by ``build_release`` to avoid
    re-walking the gen tree twice when fingerprinting before deciding to build.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / _gen_zip_filename(gen, build_date)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    with zipfile.ZipFile(
        tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as zf:
        zf.writestr("MANIFEST.csv", manifest_bytes)
        zf.writestr("missing.txt", missing_bytes)
        for sheep_id in sorted(records):
            arcname = f"{bucket_for(sheep_id)}/{flam3_filename(gen, sheep_id)}"
            zf.writestr(arcname, records[sheep_id])
    os.replace(tmp, dest)
    log.info(
        "built %s (%d sheep)", dest.name, len(records),
    )
    return dest


def _discover_gens(corpus_root: Path) -> list[int]:
    """Find numeric gen subdirs in corpus_root (skip ``_index`` etc.)."""
    return sorted(
        int(p.name)
        for p in corpus_root.iterdir()
        if p.is_dir() and _GEN_DIR_RE.match(p.name)
    )


def _build_mega_tarxz(
    corpus_root: Path,
    out_dir: Path,
    build_date: date,
    *,
    source_url_for_gen: Callable[[int], Callable[[int], str]] | None = None,
    fetched_at: datetime | None = None,
    preset: int = 6,
) -> Path:
    """Pack the full v0.4 corpus tree into ``out_dir/corpus-all-{date}.tar.xz``.

    Members (corpus-relative):

      * ``{gen}/MANIFEST.csv``
      * ``{gen}/missing.txt``
      * ``{gen}/{bucket}/electricsheep.{gen}.{id}.flam3``
      * ``_index/index.json``, ``_index/INDEX.md``
      * ``ATTRIBUTION.md``

    Overlay invariant: extracting this archive into an empty staging
    dir produces the same tree as ``unzip``-ing every per-gen zip into
    its respective ``{gen}/`` subdir (modulo the ``_index/`` and
    ``ATTRIBUTION.md`` top-level files which only the tar.xz carries).

    Atomic via tmp + os.replace. LZMA preset defaults to 6 (good ratio,
    reasonable build time).
    """
    if fetched_at is None:
        fetched_at = datetime.now(tz=timezone.utc)

    dest = out_dir / _mega_tarxz_filename(build_date)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    out_dir.mkdir(parents=True, exist_ok=True)

    with lzma.open(tmp, "wb", preset=preset) as xz, \
         tarfile.open(fileobj=xz, mode="w|") as tf:
        for gen in _discover_gens(corpus_root):
            records, missing = _gather_gen_data(gen, corpus_root)
            url_for = (
                source_url_for_gen(gen)
                if source_url_for_gen is not None
                else _default_source_url_for(gen)
            )
            manifest_bytes = _build_manifest_bytes(
                gen, records, source_url_for=url_for, fetched_at=fetched_at
            )
            missing_bytes = _build_missing_bytes(missing)
            _tar_addbytes(tf, f"{gen}/MANIFEST.csv", manifest_bytes)
            _tar_addbytes(tf, f"{gen}/missing.txt", missing_bytes)
            for sheep_id in sorted(records):
                arcname = (
                    f"{gen}/{bucket_for(sheep_id)}/"
                    f"{flam3_filename(gen, sheep_id)}"
                )
                _tar_addbytes(tf, arcname, records[sheep_id])

        for rel in ("_index/index.json", "_index/INDEX.md", "ATTRIBUTION.md"):
            src = corpus_root / rel
            if src.exists():
                tf.add(src, arcname=rel, recursive=False)

    os.replace(tmp, dest)
    log.info("built %s", dest.name)
    return dest


def _tar_addbytes(tf: tarfile.TarFile, arcname: str, data: bytes) -> None:
    info = tarfile.TarInfo(name=arcname)
    info.size = len(data)
    info.mtime = 0  # reproducible-ish; epoch-seconds-zero
    info.mode = 0o644
    tf.addfile(info, io.BytesIO(data))


# ----- Release fingerprints (#9 --skip-unchanged) ----------------------------

RELEASE_FINGERPRINTS_FILENAME = "_release-fingerprints.json"
RELEASE_FINGERPRINTS_SCHEMA = 1


def _compute_gen_fingerprint(
    records: dict[int, bytes], missing_bytes: bytes,
) -> dict[str, str]:
    """Per-gen content fingerprint: sha256 over (sheep_id, sha256(flam3))
    tuples + sha256 of missing.txt content. MUST be derived from the raw
    corpus content, not MANIFEST.csv — MANIFEST embeds a ``fetched_at``
    timestamp per row that changes every build, so its sha256 would never
    match across builds even for byte-identical corpus state.
    """
    content_h = hashlib.sha256()
    for sheep_id in sorted(records):
        content_h.update(f"{sheep_id} ".encode())
        content_h.update(hashlib.sha256(records[sheep_id]).hexdigest().encode())
        content_h.update(b"\n")
    return {
        "content_sha256": content_h.hexdigest(),
        "missing_sha256": hashlib.sha256(missing_bytes).hexdigest(),
    }


def _compute_index_code_hash() -> str:
    """sha256 of `index.py` source. If parser/schema code changes, every
    index-derived artifact invalidates regardless of corpus bytes — mega
    bundle contains the regenerated index, so it must rebuild on code drift.
    """
    src = Path(__file__).parent / "index.py"
    return hashlib.sha256(src.read_bytes()).hexdigest()


def _load_release_fingerprints(corpus_root: Path) -> dict | None:
    p = corpus_root / RELEASE_FINGERPRINTS_FILENAME
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _write_release_fingerprints(corpus_root: Path, payload: dict) -> None:
    dest = corpus_root / RELEASE_FINGERPRINTS_FILENAME
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, dest)


_DATED_ARTIFACT_RE = re.compile(
    r"^(gen-\d+|corpus-all|corpus-chunks(?:-genome)?)-(\d{4}-\d{2}-\d{2})"
    r"\.(zip|tar\.xz|tar)$"
)


def _prune_old_release_artifacts(
    corpus_root: Path, out_dir: Path, *, kept: list[Path],
) -> list[Path]:
    """Delete dated artifacts in ``out_dir`` not referenced by the freshly
    written ``_release-fingerprints.json`` or this build's `kept` list (#9).

    Targets ``gen-*-DATE.zip`` / ``corpus-all-DATE.tar.xz`` /
    ``corpus-chunks(-genome)?-DATE.tar`` filenames only — leaves
    INDEX.md / index.json / ATTRIBUTION.md / unrecognized files alone.

    Refuses to delete anything listed in ``kept`` or referenced by the
    current fingerprint state, so the just-built release survives.

    Returns the list of paths deleted.
    """
    kept_names = {p.name for p in kept}
    fp = _load_release_fingerprints(corpus_root)
    if fp is not None:
        kept_names.update(
            gv.get("gen_zip_filename")
            for gv in fp.get("gens", {}).values()
            if gv.get("gen_zip_filename")
        )
        for k in ("mega_tarxz_filename", "chunks_tar_filename"):
            v = fp.get(k)
            if v:
                kept_names.add(v)

    pruned: list[Path] = []
    for p in sorted(out_dir.iterdir()):
        if not p.is_file():
            continue
        if not _DATED_ARTIFACT_RE.match(p.name):
            continue
        if p.name in kept_names:
            continue
        p.unlink()
        pruned.append(p)
    return pruned


def build_release(
    corpus_root: Path,
    out_dir: Path,
    *,
    build_date: date | None = None,
    only_gen: int | None = None,
    regen_index: bool = True,
    skip_mega: bool = False,
    skip_chunks: bool = False,
    features_idx_path: Path | None = None,
    skip_unchanged: bool = False,
) -> list[Path]:
    """Build the full v0.4 release artifact set into ``out_dir``.

    Steps:
      1. Regenerate ``corpus/_index/{index.json,INDEX.md}`` (unless
         ``regen_index=False``).
      2. ``build_gen_zip`` for every numeric gen in ``corpus/`` (or just
         ``only_gen`` if specified). Filename ``gen-{N}-{date}.zip``.
      3. Copy ``INDEX.md`` / ``index.json`` / ``ATTRIBUTION.md`` from
         ``corpus/`` to ``out_dir/``.
      4. Build ``corpus-all-{date}.tar.xz`` mega-bundle (unless
         ``skip_mega=True``).
      5. Build ``corpus-chunks-genome-{date}.tar`` delivery-chunk artifact
         in **genome-only mode** (unless ``skip_chunks=True``). Pyr3 only
         loads genome flames; the "all" variant remains available via
         ``sheep-fold chunk`` (no flag) for the day pyr3 supports animation
         rendering (#22).

    ``features_idx_path``, when given, attaches pyr3's pre-baked
    ``features.flam3idx`` to the chunks tar root for pyr3's v1.2 gallery
    surface (#22, pair: pyr3#48). Skipped silently when None or absent.

    ``only_gen`` mode skips steps 1, 3, 4, and 5 — used by ``--gen N`` for
    fast per-gen rebuilds. ``skip_mega`` / ``skip_chunks`` are test-only
    escape hatches to avoid compression cost on small fixtures.

    ``skip_unchanged=True`` (#9): diff each gen's MANIFEST.csv + missing.txt
    against ``corpus/_release-fingerprints.json``. For unchanged gens, copy
    the prior-dated zip from ``out_dir`` into the new release as-is —
    preserving its original date stamp in the filename ("a 2026-06-15 release
    honestly containing gen-244-2026-05-23.zip"). Skip ``corpus-all`` and
    ``corpus-chunks`` when ZERO gens changed AND the index parser source
    (``index.py``) is unchanged. The fresh ``index.json`` / ``INDEX.md`` are
    always regenerated (cheap, ~90s). Falls back to a full rebuild for any
    gen whose prior-dated zip is absent from ``out_dir`` (e.g. operator
    pruned it).

    Returns the list of paths written (in order).
    """
    # Single `fetched_at` shared across per-gen zips AND mega-bundle so
    # their MANIFEST.csv outputs are byte-identical — load-bearing for the
    # overlay invariant.
    fetched_at = datetime.now(tz=timezone.utc)
    if build_date is None:
        build_date = fetched_at.date()

    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    if only_gen is not None:
        written.append(
            build_gen_zip(
                only_gen, corpus_root, out_dir,
                build_date=build_date, fetched_at=fetched_at,
            )
        )
        return written

    if regen_index:
        index_dir = corpus_root / "_index"
        log.info("regenerating corpus index → %s", index_dir)
        build_index(corpus_root, index_dir, build_date=build_date)

    # --- skip-unchanged plumbing (#9) ---------------------------------------
    prior_fp = _load_release_fingerprints(corpus_root) if skip_unchanged else None
    current_code_hash = _compute_index_code_hash()
    code_changed = (
        prior_fp is None
        or prior_fp.get("index_code_hash") != current_code_hash
    )
    prior_gen_fps: dict[str, dict] = (
        prior_fp.get("gens", {}) if prior_fp is not None else {}
    )
    prior_last_date: str = (
        prior_fp.get("last_release_date", "?") if prior_fp is not None else "?"
    )
    prior_mega_name: str | None = (
        prior_fp.get("mega_tarxz_filename") if prior_fp is not None else None
    )
    prior_chunks_name: str | None = (
        prior_fp.get("chunks_tar_filename") if prior_fp is not None else None
    )
    new_gen_fps: dict[str, dict] = {}
    any_gen_changed = False

    for gen in _discover_gens(corpus_root):
        records, missing = _gather_gen_data(gen, corpus_root)
        source_url_for = _default_source_url_for(gen)
        missing_bytes = _build_missing_bytes(missing)
        fp = _compute_gen_fingerprint(records, missing_bytes)
        prior = prior_gen_fps.get(str(gen))

        reuse = (
            skip_unchanged
            and prior is not None
            and prior.get("content_sha256") == fp["content_sha256"]
            and prior.get("missing_sha256") == fp["missing_sha256"]
        )
        prior_filename: str | None = (
            prior.get("gen_zip_filename") if reuse and prior is not None else None
        )
        prior_zip_path: Path | None = (
            out_dir / prior_filename if prior_filename else None
        )
        # Fall back to rebuild if the prior-dated zip is missing from out_dir
        # (e.g. operator pruned it). Reuse contract: file must exist to copy.
        if reuse and (prior_zip_path is None or not prior_zip_path.is_file()):
            reuse = False

        if reuse and prior_zip_path is not None:
            # `reuse=True` requires `prior is not None` (set above); restate
            # for mypy's narrowing.
            assert prior is not None
            # The "honestly containing" rule: keep the original date stamp.
            log.info(
                "gen %d: unchanged since %s — reusing %s",
                gen, prior.get("build_date_for_gen", "?"), prior_filename,
            )
            written.append(prior_zip_path)
            new_gen_fps[str(gen)] = {
                **fp,
                "gen_zip_filename": prior_filename,
                "build_date_for_gen": prior.get(
                    "build_date_for_gen", build_date.isoformat(),
                ),
            }
        else:
            manifest_bytes = _build_manifest_bytes(
                gen, records,
                source_url_for=source_url_for, fetched_at=fetched_at,
            )
            zip_path = _build_gen_zip_from_bytes(
                gen, out_dir, build_date,
                manifest_bytes=manifest_bytes, missing_bytes=missing_bytes,
                records=records,
            )
            written.append(zip_path)
            any_gen_changed = True
            new_gen_fps[str(gen)] = {
                **fp,
                "gen_zip_filename": zip_path.name,
                "build_date_for_gen": build_date.isoformat(),
            }

    # Copy index + attribution from corpus into release dir.
    for fname in ("INDEX.md", "index.json"):
        src = corpus_root / "_index" / fname
        if src.exists():
            dest = out_dir / fname
            shutil.copy2(src, dest)
            written.append(dest)

    attr_src = corpus_root / "ATTRIBUTION.md"
    if attr_src.exists():
        attr_dest = out_dir / "ATTRIBUTION.md"
        shutil.copy2(attr_src, attr_dest)
        written.append(attr_dest)

    # Mega + chunks: rebuild when ANY gen changed OR the index parser code
    # changed (mega contains the index; chunks tar's filenames are
    # date-stamped so consumers expect fresh artifacts on a new release).
    rebuild_aggregate = (
        not skip_unchanged or any_gen_changed or code_changed
    )

    if not skip_mega:
        if rebuild_aggregate:
            written.append(_build_mega_tarxz(
                corpus_root, out_dir, build_date, fetched_at=fetched_at,
            ))
        else:
            if prior_mega_name and (out_dir / prior_mega_name).is_file():
                log.info(
                    "mega bundle unchanged since %s — reusing %s",
                    prior_last_date, prior_mega_name,
                )
                written.append(out_dir / prior_mega_name)
            else:
                written.append(_build_mega_tarxz(
                    corpus_root, out_dir, build_date, fetched_at=fetched_at,
                ))

    if not skip_chunks:
        if rebuild_aggregate:
            chunks_dest = out_dir / _chunks_tar_filename(build_date)
            # release-build always emits the GENOME-ONLY chunks tar (#22).
            # Step 1 above (regen_index) guarantees the index is fresh + v0.7+
            # before we hit this point, so the genome bake reads canonical data.
            index_path = corpus_root / "_index" / "index.json"
            build_chunks_tar(
                corpus_root,
                chunks_dest,
                build_date.isoformat(),
                index_path=index_path,
                features_idx_path=features_idx_path,
            )
            log.info("built %s", chunks_dest.name)
            written.append(chunks_dest)
        else:
            if prior_chunks_name and (out_dir / prior_chunks_name).is_file():
                log.info(
                    "chunks tar unchanged since %s — reusing %s",
                    prior_last_date, prior_chunks_name,
                )
                written.append(out_dir / prior_chunks_name)
            else:
                chunks_dest = out_dir / _chunks_tar_filename(build_date)
                index_path = corpus_root / "_index" / "index.json"
                build_chunks_tar(
                    corpus_root,
                    chunks_dest,
                    build_date.isoformat(),
                    index_path=index_path,
                    features_idx_path=features_idx_path,
                )
                log.info("built %s", chunks_dest.name)
                written.append(chunks_dest)

    # Persist fingerprints for the next --skip-unchanged release.
    # Use the LATEST mega + chunks filenames seen in `written` (rebuild or
    # reused-prior, whichever applies).
    mega_name = next(
        (p.name for p in written if p.name.startswith("corpus-all-")),
        None,
    )
    chunks_name = next(
        (p.name for p in written if p.name.startswith("corpus-chunks-")),
        None,
    )
    _write_release_fingerprints(corpus_root, {
        "schema": RELEASE_FINGERPRINTS_SCHEMA,
        "last_release_date": build_date.isoformat(),
        "index_code_hash": current_code_hash,
        "mega_tarxz_filename": mega_name,
        "chunks_tar_filename": chunks_name,
        "gens": new_gen_fps,
    })

    return written
