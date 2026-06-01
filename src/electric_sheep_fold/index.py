"""Aggregate corpus index for agentic / pyr3 consumption.

Walks every loose `.flam3` file in `corpus/{gen}/{bucket}/` (the v0.4
chunked layout) or surviving v0.2 sealed zips during one-shot migration
windows, parses each, and emits:
  - `index.json` — v0.7 envelope ``{_schema_version: 7, _build_date,
    genomes: [...]}``. Per-genome record carries structural features
    plus 5 pyr3 AutoRoute GPU-safety fields (has_hyper_trig, has_edisc,
    max_abs_affine_coef, xform_count_post_symmetry, has_density_estimator)
    plus v0.5 malformation flags (has_nan_camera, has_nan_in_xforms),
    always-present symmetry_kind (int | null), and has_xaos (renamed
    from has_chaos to match community naming). v0.6 added provenance
    (version) and the tone-map family (gamma, vibrancy,
    estimator_minimum, estimator_curve). v0.7 adds `thumb_hash`
    (canonical sha1 of the file's first <flame> — equal across files
    that render the same thumbnail) and `is_thumb_representative`
    (true on exactly one record per distinct thumb_hash AMONG
    kind=="genome" records — pyr3's genome-only chunked bake doesn't
    load animations, so picking an animation as the rep would silently
    hide a standalone genome's thumbnail; tie-break by lowest sheep_id,
    then lowest gen).
  - `INDEX.md` — aggregations + recipe table for agentic scanning.

Per-flame `kind`: `genome` (single-flame, fully indexed) · `animation`
(multi-flame morph; `frame_count` only) · `corrupt` (zero-byte or
unparseable). **Agentic lookups should default-filter `kind == "genome"`** to
get canonical, renderable flames; animations are interpolation snapshots
that pyr3 doesn't render directly, and corrupt files are unusable.

Re-runnable; overwrites outputs. Stdlib only.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import zipfile
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

import defusedxml.ElementTree as ET
from defusedxml.common import DefusedXmlException

from electric_sheep_fold.layout import FLAM3_RE as _FLAM3_RE

INDEX_SCHEMA_VERSION = 7

# v0.7 thumb_hash canonicalization: attrs on <flame> that don't define the
# visual genome and are stripped before hashing. Two animation segments
# whose only `time=0` differences are these attrs collapse to one
# thumb_hash and pyr3 shows them under a single thumbnail.
#
# - name/nick/url/parents: provenance, not visual.
# - time: keyframe position in animation — same genome at t=0 vs t=128
#   is the same genome.
# - oversample/filter/quality/batches/size/temporal_samples: render quality,
#   not visual identity.
_FLAME_COSMETIC_ATTRS: frozenset[str] = frozenset({
    "name", "nick", "url", "parents", "time",
    "oversample", "filter", "quality", "batches", "size", "temporal_samples",
})
# Animation hint only; doesn't change the rendered visual.
_XFORM_COSMETIC_ATTRS: frozenset[str] = frozenset({"animate"})

# Pyr3 AutoRoute GPU-safety: variations whose f32 denominator cancels at
# ±π/2 (or n*π/2) — tan/sec/csc/cot family + hyperbolic siblings.
HYPER_TRIG_VARIATIONS: frozenset[str] = frozenset({
    "tan", "sec", "csc", "cot", "tanh", "sech", "csch", "coth",
})

log = logging.getLogger(__name__)

# Canonical flam3 variation enum (var_t indices 0..99 from flam3 upstream).
# Anything else seen as an `<xform>` attribute is either a scalar field
# (weight, color, opacity, ...) or a variation PARAMETER (julian_power,
# blob_low, ...). Exact membership is how we count variation usage.
VARIATIONS: frozenset[str] = frozenset({
    "linear", "sinusoidal", "spherical", "swirl", "horseshoe", "polar",
    "handkerchief", "heart", "disc", "spiral", "hyperbolic", "diamond",
    "ex", "julia", "bent", "waves", "fisheye", "popcorn", "exponential",
    "power", "cosine", "rings", "fan", "blob", "pdj", "fan2", "rings2",
    "eyefish", "bubble", "cylinder", "perspective", "noise", "julian",
    "juliascope", "blur", "gaussian_blur", "radial_blur", "pie", "ngon",
    "curl", "rectangles", "arch", "tangent", "square", "rays", "blade",
    "secant2", "twintrian", "cross", "disc2", "super_shape", "flower",
    "conic", "parabola", "bent2", "bipolar", "boarders", "butterfly",
    "cell", "cpow", "curve", "edisc", "elliptic", "escher", "foci",
    "lazysusan", "loonie", "pre_blur", "modulus", "oscilloscope",
    "polar2", "popcorn2", "scry", "separation", "split", "splits",
    "stripes", "wedge", "wedge_julia", "wedge_sph", "whorl", "waves2",
    "exp", "log", "sin", "cos", "tan", "sec", "csc", "cot", "sinh",
    "cosh", "tanh", "sech", "csch", "coth", "auger", "flux", "mobius",
    "hemisphere", "post_curl",
})

IDENTITY_POST = "1 0 0 1 0 0"

_XML_DECL_RE = re.compile(rb"^\s*<\?xml[^?]*\?>\s*", re.DOTALL)
# v0.5 malformation detection: whole-word, case-insensitive `nan` token.
# Bounded by non-alphanumerics so "banana" / "unanchored" / "nano" don't match.
_NAN_TOKEN_RE = re.compile(r"(?i)(?<![a-z0-9])nan(?![a-z0-9])")


def parse_flame(content: bytes, gen: int, sheep_id: int) -> dict:
    """Classify content and extract structural metadata for one .flam3.

    Returns a record dict. Genomes get the full structural breakdown;
    animations get `frame_count` only; corrupt files get an `error` field.
    Every record (including corrupt) carries `thumb_hash` (str | None) —
    the canonical sha1 of the file's first <flame> element, used by pyr3
    to dedupe identical-looking thumbnails. None for corrupt files.
    """
    rec: dict = {
        "id": f"{gen}/{sheep_id:05d}",
        "gen": gen,
        "sheep_id": sheep_id,
        "byte_size": len(content),
        "thumb_hash": None,
    }
    if not content:
        rec.update(kind="corrupt", valid=False, error="zero-byte")
        return rec

    stripped = _XML_DECL_RE.sub(b"", content).lstrip()
    if not stripped:
        rec.update(kind="corrupt", valid=False, error="empty-after-decl")
        return rec

    # v0.7: compute thumb_hash from the first <flame> element regardless of
    # downstream genome/animation routing. Single wrapper-parse handles the
    # bare `<flame>`, multi-flame, and `<get>` envelope shapes uniformly.
    first_flame = _extract_first_flame(stripped)
    if first_flame is not None:
        rec["thumb_hash"] = _canonical_flame_hash(first_flame)

    try:
        root = ET.fromstring(stripped)
    except (ET.ParseError, DefusedXmlException) as exc:
        msg = str(exc)
        if "junk after document element" in msg:
            # The parser read a valid first root element, then hit more bytes.
            # That's a multi-flame animation ONLY if ≥2 <flame markers are
            # present; a single "<flame>…</flame>GARBAGE" is corrupt, not a
            # 1-frame animation (ESF-022).
            if stripped.count(b"<flame ") + stripped.count(b"<flame>") >= 2:
                return _index_animation(rec, stripped)
            rec.update(kind="corrupt", valid=False, error="junk-after-document")
            return rec
        # Archive sometimes wraps in <get>...</get>; try synthetic root.
        try:
            wrapper = ET.fromstring(b"<sheep>" + stripped + b"</sheep>")
        except (ET.ParseError, DefusedXmlException):
            rec.update(kind="corrupt", valid=False, error=f"parse: {msg[:80]}")
            return rec
        flames = wrapper.findall(".//flame")
        if len(flames) == 1:
            return _index_genome(rec, flames[0])
        if len(flames) > 1:
            return _index_animation(rec, stripped)
        rec.update(kind="corrupt", valid=False, error="no-flame-elements")
        return rec

    if root.tag == "flame":
        return _index_genome(rec, root)

    # Non-`<flame>` root (e.g. `<get>...</get>`) — search for inner flames.
    flames = root.findall(".//flame")
    if len(flames) == 1:
        return _index_genome(rec, flames[0])
    if len(flames) > 1:
        return _index_animation(rec, stripped)
    rec.update(kind="corrupt", valid=False, error=f"no-flame-in-{root.tag}")
    return rec


def _extract_first_flame(stripped: bytes):
    """Return the first <flame> ET element from `stripped` flam3 bytes, or None.

    Wraps the content in a synthetic root so both bare `<flame>` and multi-flame
    forms (and `<get>...</get>` envelopes) parse uniformly. Returns None on any
    parse failure or absence of `<flame>` — matching what corrupt records get.
    """
    try:
        wrapper = ET.fromstring(b"<sheep>" + stripped + b"</sheep>")
    except (ET.ParseError, DefusedXmlException):
        return None
    return wrapper.find(".//flame")


def _canonical_flame_hash(flame) -> str:
    """SHA-1 hex of the canonicalized `<flame>` element.

    Strips cosmetic attrs (see _FLAME_COSMETIC_ATTRS) and xform animation
    hints (_XFORM_COSMETIC_ATTRS); sorts attrs alphabetically; preserves
    xform document order (chaos array is positional). Two files whose
    first flame differs ONLY in cosmetic/render-quality attrs hash equal.
    """
    return hashlib.sha1(
        _canonical_serialize(flame, _FLAME_COSMETIC_ATTRS).encode("utf-8")
    ).hexdigest()


def _canonical_serialize(elem, cosmetic_attrs: frozenset[str]) -> str:
    """Stable string form of an ET element: attrs sorted, cosmetic attrs dropped,
    children in document order, recursive. Used by _canonical_flame_hash."""
    parts: list[str] = [f"<{elem.tag}"]
    for k in sorted(elem.attrib):
        if k in cosmetic_attrs:
            continue
        parts.append(f' {k}="{elem.attrib[k]}"')
    children = list(elem)
    text = (elem.text or "").strip()
    if not children and not text:
        parts.append("/>")
        return "".join(parts)
    parts.append(">")
    if text:
        parts.append(text)
    child_cosmetic = _XFORM_COSMETIC_ATTRS
    for child in children:
        parts.append(_canonical_serialize(child, child_cosmetic))
    parts.append(f"</{elem.tag}>")
    return "".join(parts)


def _index_genome(rec: dict, root) -> dict:
    rec["kind"] = "genome"
    rec["valid"] = True
    rec["frame_count"] = 1
    rec["name"] = root.get("name", "")
    rec["nick"] = root.get("nick", "")
    rec["url"] = root.get("url", "")
    # v0.6 provenance (ESF-003): the renderer/version that produced the genome.
    rec["version"] = root.get("version", "")
    rec["dims"] = root.get("size", "")
    rec["rotate"] = _f(root.get("rotate", "0"))
    rec["brightness"] = _f(root.get("brightness", "4"))
    rec["palette_mode"] = root.get("palette_mode", "step")
    rec["filter_shape"] = root.get("filter_shape", "gaussian")
    rec["background"] = [_f(x) for x in root.get("background", "0 0 0").split()]
    rec["supersample"] = _i(root.get("supersample", "1"))
    rec["highlight_power"] = _f(root.get("highlight_power", "-1"))
    # v0.5 malformation flag: NaN in camera (root center/scale attrs).
    rec["has_nan_camera"] = _any_attr_has_nan(root, ("center", "scale"))

    # Pyr3 AutoRoute: density-estimator tone-map gate. Flam3
    # `estimator_radius` defaults to 9 historically but is only ACTIVE
    # when the runtime path uses it; absence of the attribute means the
    # baseline (off / disabled).
    rec["has_density_estimator"] = _f(root.get("estimator_radius", "0")) > 0

    # v0.6 tone-map diversity (ESF-002): the rest of the tone-map /
    # density-estimator family alongside has_density_estimator. Effective
    # values — flam3 documented defaults when the attribute is absent
    # (gamma 4.0, vibrancy 1.0, estimator_minimum 0.0, estimator_curve 0.4),
    # matching the existing brightness/highlight_power convention.
    rec["gamma"] = _f(root.get("gamma", "4"))
    rec["vibrancy"] = _f(root.get("vibrancy", "1"))
    rec["estimator_minimum"] = _f(root.get("estimator_minimum", "0"))
    rec["estimator_curve"] = _f(root.get("estimator_curve", "0.4"))

    sym = root.find("symmetry")
    rec["has_symmetry"] = sym is not None
    symmetry_kind = 0  # internal var for _post_symmetry_xform_count
    if sym is not None:
        symmetry_kind = _i(sym.get("kind", "0"))
        rec["symmetry_kind"] = symmetry_kind
    else:
        rec["symmetry_kind"] = None

    xforms = root.findall("xform")
    final = root.find("finalxform")
    rec["xform_count"] = len(xforms)
    rec["has_final_xform"] = final is not None

    variations: set[str] = set()
    has_post_affine = False
    has_xaos = False
    negative_weight_xforms = 0
    xform_var_counts: list[int] = []
    has_post_affine_per_xform: list[bool] = []
    max_xform_weight = 0.0
    max_abs_affine_coef = 0.0
    for xf in xforms:
        post = xf.get("post")
        xf_has_post = bool(post and post.strip() != IDENTITY_POST)
        has_post_affine_per_xform.append(xf_has_post)
        if xf_has_post:
            has_post_affine = True
            max_abs_affine_coef = max(
                max_abs_affine_coef, _max_abs_affine(post)
            )
        coefs = xf.get("coefs")
        if coefs:
            max_abs_affine_coef = max(
                max_abs_affine_coef, _max_abs_affine(coefs)
            )
        if xf.get("chaos") is not None:
            has_xaos = True
        weight = _f(xf.get("weight", "1"))
        if weight > max_xform_weight:
            max_xform_weight = weight
        if weight < 0:
            negative_weight_xforms += 1
        n_vars = 0
        for attr in xf.attrib:
            if attr in VARIATIONS:
                variations.add(attr)
                n_vars += 1
        xform_var_counts.append(n_vars)

    final_xform_var_count: int | None = None
    if final is not None:
        post = final.get("post")
        if post and post.strip() != IDENTITY_POST:
            has_post_affine = True
        if final.get("chaos") is not None:
            has_xaos = True
        weight = _f(final.get("weight", "1"))
        if weight < 0:
            negative_weight_xforms += 1
        n_final = 0
        for attr in final.attrib:
            if attr in VARIATIONS:
                variations.add(attr)
                n_final += 1
        final_xform_var_count = n_final

    # Finalxform's coefs also count toward max_abs_affine_coef.
    if final is not None:
        coefs = final.get("coefs")
        if coefs:
            max_abs_affine_coef = max(
                max_abs_affine_coef, _max_abs_affine(coefs)
            )
        post = final.get("post")
        if post and post.strip() != IDENTITY_POST:
            max_abs_affine_coef = max(
                max_abs_affine_coef, _max_abs_affine(post)
            )

    rec["has_post_affine"] = has_post_affine
    rec["has_xaos"] = has_xaos
    # v0.5 malformation flag: NaN anywhere in xform / finalxform attrs.
    rec["has_nan_in_xforms"] = any(_any_attr_has_nan(xf) for xf in xforms) or (
        final is not None and _any_attr_has_nan(final)
    )
    rec["negative_weight_xforms"] = negative_weight_xforms
    rec["variations"] = sorted(variations)
    rec["xform_var_counts"] = xform_var_counts
    rec["max_var_per_xform"] = max(xform_var_counts, default=0)
    rec["mean_var_per_xform"] = (
        round(sum(xform_var_counts) / len(xform_var_counts), 2)
        if xform_var_counts else 0.0
    )
    rec["xforms_with_5plus_vars"] = sum(1 for n in xform_var_counts if n >= 5)
    rec["final_xform_var_count"] = final_xform_var_count
    rec["has_post_affine_per_xform"] = has_post_affine_per_xform
    rec["max_xform_weight"] = max_xform_weight

    # Pyr3 AutoRoute GPU-safety fields (v0.4).
    rec["has_hyper_trig"] = any(v in HYPER_TRIG_VARIATIONS for v in variations)
    rec["has_edisc"] = "edisc" in variations
    rec["max_abs_affine_coef"] = round(max_abs_affine_coef, 6)
    rec["xform_count_post_symmetry"] = _post_symmetry_xform_count(
        rec["xform_count"], symmetry_kind
    )
    return rec


def _any_attr_has_nan(elem, attr_names=None) -> bool:
    """True if any of elem's attribute values contains a NaN token.

    If attr_names is given, scan only those attributes; else scan all
    of elem.attrib. The token match is case-insensitive whole-word
    (no false-positives on "banana", "nano", "unanchored").
    """
    if attr_names is None:
        values = elem.attrib.values()
    else:
        values = (elem.get(n, "") for n in attr_names)
    return any(_NAN_TOKEN_RE.search(v) for v in values if v)


def _max_abs_affine(coefs_str: str) -> float:
    """Largest |coef| in a six-number affine string ``"a b c d e f"``.

    Returns 0.0 on malformed input. Defensive against mid-string junk
    (some genomes carry extra whitespace / comments).
    """
    best = 0.0
    for tok in coefs_str.split():
        try:
            v = abs(float(tok))
        except ValueError:
            continue
        if v > best:
            best = v
    return best


def _post_symmetry_xform_count(xform_count: int, symmetry_kind: int) -> int:
    """Estimate post-symmetry xform count for the pyr3 chaos pickTable cap.

    Flam3 symmetry semantics: positive kind = N-fold rotational (adds
    kind-1 synthetic xforms); negative kind = dihedral (adds 2*|kind|-1).
    kind=0 or 1 = identity (no extra xforms).
    """
    if symmetry_kind > 1:
        return xform_count + (symmetry_kind - 1)
    if symmetry_kind < 0:
        return xform_count + (2 * abs(symmetry_kind) - 1)
    return xform_count


def _index_animation(rec: dict, raw: bytes) -> dict:
    rec["kind"] = "animation"
    rec["valid"] = True
    # `<flame ` (with attributes) and bare `<flame>` both count as a frame.
    rec["frame_count"] = raw.count(b"<flame ") + raw.count(b"<flame>")
    return rec


def _stamp_thumb_representatives(records: list[dict]) -> None:
    """Mutate records to set `is_thumb_representative` (bool) on every record.

    Exactly one record per distinct thumb_hash gets True — among
    ``kind == "genome"`` records only. Animations and corrupt records
    always get False because pyr3's genome-only chunked bake (see
    chunk.py:build_chunks_tar) doesn't load them; deduping across them
    would silently hide standalone-genome thumbnails behind animation
    records pyr3 never reads.

    Pick rules within the genome candidates of a hash group:
      1. Lowest sheep_id.
      2. Tie-break across gens: lowest gen.

    Animation files still carry thumb_hash (useful for "what does this
    animation share a thumbnail with?" queries via the SKILL.md trace
    recipe) — they just can't be representatives.
    """
    rep_index_by_hash: dict[str, int] = {}
    for idx, rec in enumerate(records):
        rec["is_thumb_representative"] = False
        if rec.get("kind") != "genome":
            continue
        h = rec.get("thumb_hash")
        if h is None:
            continue
        prior_idx = rep_index_by_hash.get(h)
        if prior_idx is None:
            rep_index_by_hash[h] = idx
            continue
        prior = records[prior_idx]
        # Lower tuple wins.
        if (rec["gen"], rec["sheep_id"]) < (prior["gen"], prior["sheep_id"]):
            rep_index_by_hash[h] = idx
    for idx in rep_index_by_hash.values():
        records[idx]["is_thumb_representative"] = True


def _f(s: str) -> float:
    try:
        return float(s)
    except (ValueError, TypeError):
        return 0.0


def _i(s: str) -> int:
    try:
        return int(s)
    except (ValueError, TypeError):
        return 0


def iter_corpus_flames(corpus_root: Path):
    """Yield (gen, sheep_id, content_bytes, sealed) for every .flam3 in the corpus.

    Walks loose ``corpus/{gen}/electricsheep.*.flam3`` files (v0.3 shape)
    plus any surviving sealed ``NNNNN-NNNNN.zip`` (v0.2 transit, pre-unseal).
    The ``sealed`` flag is kept for back-compat with downstream consumers
    that filter on it; v0.3 records always carry ``sealed=False``.
    """
    if not corpus_root.exists():
        return
    for gen_dir in sorted(corpus_root.iterdir()):
        if not gen_dir.is_dir() or not gen_dir.name.isdigit():
            continue
        gen = int(gen_dir.name)
        # ESF-024: in a hybrid transit state the same id can appear in BOTH a
        # leftover sealed zip and the migrated loose tree (and a v0.3-flat file
        # can shadow its v0.4-chunked copy). Yield each id once. The loose
        # v0.4-native copy is canonical, so walk loose FIRST and let it win;
        # the sealed zip only fills ids not already present loose.
        seen: set[int] = set()
        # v0.4 native shape: loose flam3s under per-10k bucket subdirs. rglob
        # handles both v0.3 flat (transient pre-migrate-chunked) and v0.4
        # chunked layouts transparently.
        for path in sorted(gen_dir.rglob(f"electricsheep.{gen}.*.flam3")):
            m = _FLAM3_RE.match(path.name)
            if not m:
                continue
            sid = int(m.group(2))
            if sid in seen:
                continue
            seen.add(sid)
            yield gen, sid, path.read_bytes(), False
        # v0.2 transit shape: sealed zip alongside / instead of loose files.
        for zip_path in sorted(gen_dir.glob("?????-?????.zip")):
            with zipfile.ZipFile(zip_path, "r") as zf:
                for name in zf.namelist():
                    m = _FLAM3_RE.match(name)
                    if not m:
                        continue
                    sid = int(m.group(2))
                    if sid in seen:
                        continue
                    seen.add(sid)
                    yield gen, sid, zf.read(name), True


def build_index(
    corpus_root: Path,
    out_dir: Path,
    *,
    build_date: date | None = None,
) -> dict:
    """Walk the corpus, parse each flam3, emit ``index.json`` + ``INDEX.md``.

    v0.7 ``index.json`` envelope::

        {
          "_schema_version": 7,
          "_build_date": "YYYY-MM-DD",
          "genomes": [<record>, ...]
        }

    Per-record fields include the 5 pyr3 AutoRoute GPU-safety fields
    (``has_hyper_trig``, ``has_edisc``, ``max_abs_affine_coef``,
    ``xform_count_post_symmetry``, ``has_density_estimator``) plus the
    v0.5 additions (``has_nan_camera`` / ``has_nan_in_xforms``,
    always-present ``symmetry_kind`` (``int | null``), ``has_xaos``),
    the v0.6 additions (``version`` provenance + the tone-map family
    ``gamma`` / ``vibrancy`` / ``estimator_minimum`` / ``estimator_curve``,
    effective values with flam3 defaults when absent), and the v0.7
    additions: ``thumb_hash`` (sha1 of the canonicalized first ``<flame>``
    — equal across files that render the same thumbnail) and
    ``is_thumb_representative`` (true on exactly one record per distinct
    ``thumb_hash`` AMONG ``kind=="genome"`` records; pyr3 filters on this
    for the distinct-flame view of its genome-only bake).

    Returns a summary dict (total / genomes / animations / corrupt /
    variations distinct count / distinct thumbs) — useful for callers /
    tests / CLI.
    """
    if build_date is None:
        build_date = datetime.now(tz=timezone.utc).date()

    records: list[dict] = []
    for gen, sheep_id, content, sealed in iter_corpus_flames(corpus_root):
        rec = parse_flame(content, gen, sheep_id)
        rec["sealed"] = sealed
        records.append(rec)

    _stamp_thumb_representatives(records)

    out_dir.mkdir(parents=True, exist_ok=True)
    index_json = out_dir / "index.json"
    envelope = {
        "_schema_version": INDEX_SCHEMA_VERSION,
        "_build_date": build_date.isoformat(),
        "genomes": records,
    }
    with index_json.open("w") as f:
        json.dump(envelope, f, separators=(",", ":"))
        f.write("\n")

    md = _render_markdown(records)
    (out_dir / "INDEX.md").write_text(md)

    genomes = [r for r in records if r["kind"] == "genome"]
    var_hist: Counter[str] = Counter()
    for r in genomes:
        for v in r["variations"]:
            var_hist[v] += 1

    return {
        "total": len(records),
        "genomes": len(genomes),
        "animations": sum(1 for r in records if r["kind"] == "animation"),
        "corrupt": sum(1 for r in records if r["kind"] == "corrupt"),
        "distinct_variations": len(var_hist),
        "distinct_thumbs": sum(
            1 for r in records if r.get("is_thumb_representative")
        ),
    }


def _render_markdown(records: list[dict]) -> str:
    L: list[str] = []
    L.append("# 🐑 electric-sheep-fold corpus index")
    L.append("")
    L.append(
        "Auto-generated by `sheep-fold index`. Companion file: "
        "[`index.json`](index.json) — one JSON record per flame, "
        "queryable with `jq`."
    )
    L.append("")
    L.append(
        "**File kinds:** each `.flam3` is classified as `genome` "
        "(single-flame, fully indexed), `animation` (multi-flame morph — "
        "`frame_count` only, derivative interpolation snapshots), or "
        "`corrupt` (zero-byte or unparseable). **Default agent queries "
        "filter `kind == \"genome\"`** to get canonical, renderable flames."
    )
    L.append("")

    # Per-gen breakdown
    gens = sorted({r["gen"] for r in records})
    L.append("## 📊 Corpus shape")
    L.append("")
    L.append("| Gen | Total | Genomes | Animations | Corrupt | Min KB | Max KB |")
    L.append("|-----|------:|--------:|-----------:|--------:|-------:|-------:|")
    for gen in gens:
        rows = [r for r in records if r["gen"] == gen]
        L.append(
            f"| {gen} | {len(rows):,} | "
            f"{sum(1 for r in rows if r['kind'] == 'genome'):,} | "
            f"{sum(1 for r in rows if r['kind'] == 'animation'):,} | "
            f"{sum(1 for r in rows if r['kind'] == 'corrupt'):,} | "
            f"{min((r['byte_size'] for r in rows), default=0) / 1024:.1f} | "
            f"{max((r['byte_size'] for r in rows), default=0) / 1024:.1f} |"
        )
    tot = len(records)
    tot_g = sum(1 for r in records if r["kind"] == "genome")
    tot_a = sum(1 for r in records if r["kind"] == "animation")
    tot_c = sum(1 for r in records if r["kind"] == "corrupt")
    L.append(
        f"| **total** | **{tot:,}** | **{tot_g:,}** | **{tot_a:,}** | "
        f"**{tot_c:,}** | | |"
    )
    L.append("")

    # Variation usage
    genomes = [r for r in records if r["kind"] == "genome"]
    var_hist: Counter[str] = Counter()
    for r in genomes:
        for v in r["variations"]:
            var_hist[v] += 1
    L.append("## 🎨 Variation usage (genomes only)")
    L.append("")
    L.append(
        f"{len(var_hist)} distinct variations across {tot_g:,} genomes. "
        "Counts = number of genomes using that variation in ≥1 xform."
    )
    L.append("")
    L.append("| Variation | Flames | Variation | Flames |")
    L.append("|-----------|-------:|-----------|-------:|")
    sv = var_hist.most_common()
    half = (len(sv) + 1) // 2
    left, right = sv[:half], sv[half:]
    for i in range(half):
        ln, lc = left[i]
        if i < len(right):
            rn, rc = right[i]
            L.append(f"| `{ln}` | {lc:,} | `{rn}` | {rc:,} |")
        else:
            L.append(f"| `{ln}` | {lc:,} | | |")
    L.append("")

    # Structural features
    feats: dict[str, int] = {
        "has_post_affine": sum(1 for r in genomes if r["has_post_affine"]),
        "has_final_xform": sum(1 for r in genomes if r["has_final_xform"]),
        "has_symmetry": sum(1 for r in genomes if r["has_symmetry"]),
        "has_xaos": sum(1 for r in genomes if r["has_xaos"]),
        "has_nick (human-designed)": sum(1 for r in genomes if r["nick"]),
        "palette_mode_linear": sum(1 for r in genomes if r["palette_mode"] == "linear"),
        "palette_mode_step": sum(1 for r in genomes if r["palette_mode"] == "step"),
        "non_black_bg": sum(1 for r in genomes if any(c > 0.001 for c in r["background"])),
        "rotated": sum(1 for r in genomes if r["rotate"] != 0),
        "supersample_gt_1": sum(1 for r in genomes if r["supersample"] > 1),
        "highlight_power_set": sum(1 for r in genomes if r["highlight_power"] >= 0),
        "negative_weight_present": sum(1 for r in genomes if r["negative_weight_xforms"] > 0),
        "filter_shape_non_gaussian": sum(1 for r in genomes if r["filter_shape"] != "gaussian"),
    }
    # Pyr3 AutoRoute GPU-safety (v0.4 — drives CPU-vs-GPU verdict).
    pyr3_feats: dict[str, tuple[int, str]] = {
        "has_hyper_trig": (
            sum(1 for r in genomes if r.get("has_hyper_trig")),
            "tan/sec/csc/cot/tanh/sech/csch/coth — GPU f32 cancels at ±π/2",
        ),
        "has_edisc": (
            sum(1 for r in genomes if r.get("has_edisc")),
            "edisc craters near unit circle → NaN (all-black render)",
        ),
        "max_abs_affine_coef > 5": (
            sum(1 for r in genomes if r.get("max_abs_affine_coef", 0) > 5),
            "GPU f32 exponent loss → orbit NaN",
        ),
        "xform_count_post_symmetry > 64": (
            sum(1 for r in genomes if r.get("xform_count_post_symmetry", 0) > 64),
            "GPU pickTable architectural cap",
        ),
        "has_density_estimator": (
            sum(1 for r in genomes if r.get("has_density_estimator")),
            "soft tone-map gate; GPU lacks HSV-desaturation",
        ),
    }
    L.append("## 🧬 Structural features (genomes only)")
    L.append("")
    L.append("| Feature | Count | Notes |")
    L.append("|---------|------:|-------|")
    notes = {
        "has_xaos": "pyr3 doesn't model xaos; uniform-picks instead",
        "supersample_gt_1": "pyr3 needs supersample=1 override for parity",
        "highlight_power_set": "pyr3 NotImplementedError on HSV-desat branch",
    }
    for k, v in feats.items():
        L.append(f"| `{k}` | {v:,} | {notes.get(k, '')} |")
    L.append("")

    # Tone-map + provenance (v0.6)
    L.append("## 🎛️ Tone-map & provenance (v0.6)")
    L.append("")
    L.append(
        "Effective tone-map values (flam3 defaults when the attribute is "
        "absent: gamma 4.0, vibrancy 1.0, estimator_minimum 0.0, "
        "estimator_curve 0.4). `version` is the renderer that produced the "
        "genome."
    )
    L.append("")
    nondefault = {
        "gamma != 4.0": sum(1 for r in genomes if r.get("gamma") != 4.0),
        "vibrancy != 1.0": sum(1 for r in genomes if r.get("vibrancy") != 1.0),
        "estimator_minimum > 0": sum(
            1 for r in genomes if r.get("estimator_minimum", 0) > 0
        ),
        "estimator_curve != 0.4": sum(
            1 for r in genomes if r.get("estimator_curve") != 0.4
        ),
    }
    L.append("| Field | Genomes with non-default value |")
    L.append("|-------|-------------------------------:|")
    for k, v in nondefault.items():
        L.append(f"| `{k}` | {v:,} |")
    L.append("")
    ver_hist: Counter[str] = Counter(r.get("version", "") for r in genomes)
    L.append("Top `version` (renderer provenance):")
    L.append("")
    L.append("| version | Genomes |")
    L.append("|---------|--------:|")
    for ver, n in ver_hist.most_common(10):
        label = ver if ver else "(unset)"
        L.append(f"| `{label}` | {n:,} |")
    L.append("")

    # Corpus malformations (v0.5)
    L.append("## 🧨 Corpus malformations (v0.5)")
    L.append("")
    L.append(
        "Parser-detectable structural malformations. Genomes with "
        "`has_nan_camera` or `has_nan_in_xforms` carry textually-invalid "
        "`nan` values inside their `<flame>` / `<xform>` attributes and "
        "render as fully-black in every flam3-lineage renderer. Filter "
        "out at pick time: "
        "`select((.has_nan_camera | not) and (.has_nan_in_xforms | not))`."
    )
    L.append("")
    L.append("| Gen | has_nan_camera | has_nan_in_xforms |")
    L.append("|-----|---------------:|------------------:|")
    nan_cam_total = 0
    nan_xf_total = 0
    for gen in gens:
        gen_genomes = [r for r in genomes if r["gen"] == gen]
        cam = sum(1 for r in gen_genomes if r.get("has_nan_camera"))
        xf = sum(1 for r in gen_genomes if r.get("has_nan_in_xforms"))
        nan_cam_total += cam
        nan_xf_total += xf
        L.append(f"| {gen} | {cam:,} | {xf:,} |")
    L.append(
        f"| **total** | **{nan_cam_total:,}** | **{nan_xf_total:,}** |"
    )
    L.append("")

    # Distinct thumbnails (v0.7) — scoped to the kind=="genome" subset
    # because that's what pyr3's genome-only chunked bake actually loads.
    n_genome = sum(1 for r in records if r["kind"] == "genome")
    distinct_thumbs = sum(1 for r in records if r.get("is_thumb_representative"))
    L.append("## 🖼️ Distinct thumbnails (v0.7)")
    L.append("")
    if n_genome:
        dupes = n_genome - distinct_thumbs
        reduction = (dupes / n_genome) * 100 if n_genome else 0
        L.append(
            f"{distinct_thumbs:,} distinct visuals among {n_genome:,} "
            f"`kind == \"genome\"` files ({dupes:,} byte-equal duplicates "
            f"collapsed; {reduction:.2f}% reduction). "
            "Animations and corrupt records still carry `thumb_hash` "
            "(useful for trace queries) but are never representatives — "
            "pyr3's genome-only bake doesn't load them."
        )
    else:
        L.append("(no genome flames in this corpus)")
    L.append("")

    L.append("## 🛡️ Pyr3 AutoRoute GPU-safety fields (v0.4+)")
    L.append("")
    L.append(
        "Static analysis driving pyr3's `AutoRoute.verdict()` CPU-vs-GPU "
        "decision. A genome triggering ANY of these typically routes to CPU."
    )
    L.append("")
    L.append("| Field | Count | Failure mode it gates |")
    L.append("|-------|------:|-----------------------|")
    for k, (v, note) in pyr3_feats.items():
        L.append(f"| `{k}` | {v:,} | {note} |")
    L.append("")

    # Xform-count distribution
    xc = Counter(r["xform_count"] for r in genomes)
    L.append("## 🔢 Xform count distribution (genomes only)")
    L.append("")
    L.append("| Xforms | Flames |")
    L.append("|-------:|-------:|")
    for n in sorted(xc):
        L.append(f"| {n} | {xc[n]:,} |")
    L.append("")

    # Per-xform variation density (for pyr3:gpu MAX_VARIATIONS_PER_XFORM cap)
    per_xform_hist: Counter[int] = Counter()
    for r in genomes:
        for n in r.get("xform_var_counts", []):
            per_xform_hist[n] += 1
        # Finalxform counted alongside (matches pyr3:gpu UBO sizing — final
        # also gets allocated up to the cap).
        fn = r.get("final_xform_var_count")
        if fn is not None:
            per_xform_hist[fn] += 1
    total_xforms = sum(per_xform_hist.values())
    genomes_with_5plus = sum(
        1 for r in genomes
        if r.get("xforms_with_5plus_vars", 0) > 0
        or (r.get("final_xform_var_count") or 0) >= 5
    )
    L.append("## ⚙️ Per-xform variation density (pyr3:gpu UBO sizing signal)")
    L.append("")
    L.append(
        "Histogram of variations-per-xform across all genomes (regular xforms "
        "AND finalxform). Drives `MAX_VARIATIONS_PER_XFORM` cap decisions "
        f"for pyr3:gpu. Genomes with ≥1 xform exceeding the current cap of "
        f"4 variations: **{genomes_with_5plus:,}** / {tot_g:,}."
    )
    L.append("")
    L.append("| Variations on xform | Xform count | % of all xforms |")
    L.append("|--------------------:|------------:|----------------:|")
    for n in sorted(per_xform_hist):
        cnt = per_xform_hist[n]
        pct = (100.0 * cnt / total_xforms) if total_xforms else 0.0
        L.append(f"| {n} | {cnt:,} | {pct:.2f}% |")
    L.append("")

    # Animation frame-count bins
    animations = [r for r in records if r["kind"] == "animation"]
    if animations:
        frame_hist = Counter(r["frame_count"] for r in animations)
        L.append("## 🎬 Animation frame counts (kind == \"animation\")")
        L.append("")
        L.append(
            f"{len(animations):,} multi-flame morph files. Frame-count "
            "distribution (binned):"
        )
        L.append("")
        L.append("| Frames | Files |")
        L.append("|-------:|------:|")
        bins = [(1, 1), (2, 10), (11, 50), (51, 100), (101, 500), (501, 100_000)]
        for lo, hi in bins:
            n = sum(c for k, c in frame_hist.items() if lo <= k <= hi)
            label = f"{lo}" if lo == hi else f"{lo}–{hi}"
            L.append(f"| {label} | {n:,} |")
        L.append("")

    # Corrupt summary
    corrupt = [r for r in records if r["kind"] == "corrupt"]
    if corrupt:
        L.append("## 💀 Corrupt / unparseable")
        L.append("")
        err = Counter(r.get("error", "?") for r in corrupt)
        L.append(f"{len(corrupt):,} files; top errors:")
        L.append("")
        for e, n in err.most_common(10):
            L.append(f"- {n:>4}× `{e[:80]}`")
        L.append("")

    # Recipes
    L.append("## 🛠️ Query recipes")
    L.append("")
    L.append(
        "**v0.7 schema note:** `index.json` is an envelope "
        "`{_schema_version, _build_date, genomes: [...]}`. Recipes use "
        "`.genomes[]` as the iterator. **Default filter:** "
        "`kind == \"genome\"` — exclude animations + corrupt. "
        "v0.5 added `has_nan_camera` / `has_nan_in_xforms`, made "
        "`symmetry_kind` always-present (`int | null`), renamed "
        "`has_chaos` → `has_xaos`. v6 added `version` (renderer "
        "provenance) and the tone-map family `gamma` / `vibrancy` / "
        "`estimator_minimum` / `estimator_curve`. **v7** adds "
        "`thumb_hash` (sha1 of the canonicalized first `<flame>` — "
        "equal across files that render the same thumbnail) and "
        "`is_thumb_representative` (true on exactly one record per "
        "distinct `thumb_hash`; filter on this for pyr3's "
        "distinct-flame view)."
    )
    L.append("")
    L.append("Check schema version + build date:")
    L.append("```")
    L.append("jq '{_schema_version, _build_date}' index.json")
    L.append("```")
    L.append("")
    L.append("Find genomes using a specific variation (e.g. `bipolar`):")
    L.append("```")
    L.append('jq -r \'.genomes[] | select(.kind == "genome" and (.variations | index("bipolar"))) | .id\' index.json | head')  # noqa: E501
    L.append("```")
    L.append("")
    L.append("Find pyr3-GPU-safe genomes (no NaN-prone vars, modest affine coefs, low xform count, no density estimator, no NaN malformations):")  # noqa: E501
    L.append("```")
    L.append('jq -r \'.genomes[] | select(.kind == "genome" and (.has_hyper_trig | not) and (.has_edisc | not) and .max_abs_affine_coef <= 5 and .xform_count_post_symmetry <= 64 and (.has_density_estimator | not) and (.has_nan_camera | not) and (.has_nan_in_xforms | not)) | .id\' index.json | head')  # noqa: E501
    L.append("```")
    L.append("")
    L.append("Find pyr3-parity-friendly genomes (no xaos, supersample=1, default highlight_power, has finalxform):")  # noqa: E501
    L.append("```")
    L.append('jq -r \'.genomes[] | select(.kind == "genome" and (.has_xaos | not) and .supersample == 1 and .highlight_power < 0 and .has_final_xform) | .id\' index.json | head')  # noqa: E501
    L.append("```")
    L.append("")
    L.append("Stratify genomes by symmetry kind (`null` = no `<symmetry>` element):")
    L.append("```")
    L.append("jq '[.genomes[] | select(.kind == \"genome\") | .symmetry_kind] | group_by(.) | map({kind: .[0], count: length})' index.json")  # noqa: E501
    L.append("```")
    L.append("")
    L.append("Find low-complexity baseline genomes:")
    L.append("```")
    L.append('jq -r \'.genomes[] | select(.kind == "genome" and .xform_count <= 2 and (.has_xaos | not)) | .id\' index.json | head')  # noqa: E501
    L.append("```")
    L.append("")
    L.append("Find tonally-distinctive genomes (non-default gamma or vibrancy) by a given renderer:")  # noqa: E501
    L.append("```")
    L.append('jq -r \'.genomes[] | select(.kind == "genome" and (.gamma != 4 or .vibrancy != 1)) | "\\(.id)\\t\\(.version)\\tgamma=\\(.gamma)\\tvib=\\(.vibrancy)"\' index.json | head')  # noqa: E501
    L.append("```")
    L.append("")
    L.append("Inspect one flame in full:")
    L.append("```")
    L.append('jq \'.genomes[] | select(.id == "244/00016")\' index.json')
    L.append("```")
    L.append("")
    L.append("**v0.7 distinct-flame view** — one record per visually-unique thumbnail (the canonical filter for pyr3's deduped gallery):")  # noqa: E501
    L.append("```")
    L.append("jq '.genomes[] | select(.is_thumb_representative)' index.json")
    L.append("```")
    L.append("")
    L.append("Find every file that shares a given thumb_hash (e.g. what 169/05140 dedupes against):")  # noqa: E501
    L.append("```")
    L.append('jq -r \'.genomes | (map(select(.id == "169/05140")) | .[0].thumb_hash) as $h | .[] | select(.thumb_hash == $h) | .id\' index.json')  # noqa: E501
    L.append("```")
    L.append("")
    L.append("Regenerate: `sheep-fold index` (overwrites `index.json` + `INDEX.md`).")
    return "\n".join(L) + "\n"
