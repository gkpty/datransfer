"""Two-level column + item mapping between an input and an output sheet tab.

Lifted shape from asset_pipeline's `upload-local-files`: dry-run writes
mapping sheets to Google Sheets, the user reviews + edits, then
`--execute` re-reads the mappings and applies them.

Two mapping sheets per run:

  1. `Map Columns - <Category>` (per OUTPUT column)
     | Output Column | Input Column | Transform | Confidence | Match Reason |
     - One row per output column.
     - `Input Column` is auto-suggested by name similarity; LOW / NONE
       cells are left blank so the user knows they need attention.
     - `Transform` is empty by default; user can set `python:<expr>`,
       `regex:<pattern> -> <replacement>`, or a shortcut (`upper`,
       `lower`, `strip`, `title`).

  2. `Map Items - <Category>` (per INPUT row)
     | Input Key | Output SKU | Confidence | Match Reason | Action |
     - One row per input row (keyed by `input_key_col`).
     - `Output SKU` is auto-matched against the output's `output_key_col`
       with multi-signal fuzzy matching. NEW rows get the input key
       as a placeholder and action=APPEND.
     - `Action` ∈ UPDATE / APPEND / SKIP — editable per row.

On `--execute`, both sheets are read and used to drive an upsert into
the output tab: matched rows are updated in place, NEW rows are
appended, SKIP rows are ignored.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

# ---------------------------------------------------------------------------
# Normalization + tokenization (mirrors asset_sdk.stages.upload_local_files)
# ---------------------------------------------------------------------------

_MIN_TOKEN_LEN = 3


def _norm(s: Any) -> str:
    """Lowercase + strip non-alphanumerics. Used as the basic comparison
    key for both column names and item identifiers."""
    return re.sub(r"[^a-z0-9]+", "", str(s or "").lower())


def _tokens(s: Any) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", str(s or "").lower()) if len(t) >= _MIN_TOKEN_LEN}


# ---------------------------------------------------------------------------
# SKU abbreviation decoder
# ---------------------------------------------------------------------------
#
# SKUs in this catalog encode product attributes as short tokens
# ("OT" → ottoman, "10A" → 1 seater 0 arms). When we're trying to match a
# coded SKU like "S5-OT-BG" against a fully spelled-out output name like
# "Beige Ottoman", the literal tokens don't overlap. The decoder converts
# such tokens to their expansions so the existing token / fuzzy passes
# can find the relation.
#
# This dict is intentionally small — extend it for your catalog. Keys
# are matched case-insensitively against tokens separated by [-_\s/].
DEFAULT_SKU_DECODER: dict[str, str] = {
    "OT":  "ottoman",
    "10A": "1 seater 0 arms",
    "1LA": "1 seater left arm",
    "1RA": "1 seater right arm",
}


def _decode_text(text: Any, decoder: dict[str, str]) -> str:
    """Pull decoder-recognized tokens out of `text` and return ONLY their
    expansions joined by spaces. Unrecognized tokens are dropped — the
    point is to surface semantic content the literal value doesn't expose,
    not to repeat the raw SKU. Returns "" if nothing decoded.

    Case-insensitive on the decoder keys; splits the source on common
    SKU separators (`-`, `_`, whitespace, `/`)."""
    if not text or not decoder:
        return ""
    parts = re.split(r"[-_\s/]+", str(text or ""))
    expansions: list[str] = []
    for p in parts:
        if not p:
            continue
        up = p.upper()
        if up in decoder:
            expansions.append(decoder[up])
    return " ".join(expansions)


def _resolve_columns(row_keys: list[str], canonicals: tuple[str, ...]) -> dict[str, str]:
    """For each canonical column name in `canonicals`, find the actual
    header in `row_keys` that matches case- and punctuation-insensitively.
    Returns {canonical: actual_header}; canonicals with no match are
    omitted. Multiple canonicals can resolve to the same actual header
    (e.g. 'supplier ref' and 'supplier_ref' both → 'SUPPLIER REF')."""
    norm_to_actual: dict[str, str] = {}
    for k in row_keys:
        n = _norm(k)
        if n and n not in norm_to_actual:
            norm_to_actual[n] = k
    out: dict[str, str] = {}
    for c in canonicals:
        actual = norm_to_actual.get(_norm(c))
        if actual:
            out[c] = actual
    return out


def _confidence_for(score: float, *, high: float = 0.85, medium: float = 0.6) -> str:
    if score >= high:
        return "HIGH"
    if score >= medium:
        return "MEDIUM"
    if score > 0:
        return "LOW"
    return "NONE"


# ---------------------------------------------------------------------------
# Column mapping
# ---------------------------------------------------------------------------

@dataclass
class ColumnMapping:
    output_col: str
    input_col: str        # "" when no acceptable match found
    transform: str        # transform spec (see apply_transform)
    confidence: str       # HIGH | MEDIUM | LOW | NONE
    score: float          # 0–1
    reason: str


def suggest_column_mappings(
    input_cols: list[str],
    output_cols: list[str],
    *,
    medium_cutoff: float = 0.6,
) -> list[ColumnMapping]:
    """For each OUTPUT column, find the best-matching INPUT column by
    name similarity. Returns one ColumnMapping per output column.

    Matching cascade (first hit wins):
      1. Exact normalized match (`name` ⇄ `name`) → HIGH.
      2. Substring containment in either direction (`name` is a substring
         of `product_name`, or vice versa) — common when one side prefixes
         columns with a category, e.g. `product_name` vs `name`. → HIGH.
      3. Token overlap when both names share a long common token
         (`supplier_ref` ⇄ `supplier reference` both contain `supplier`
         + a `ref`-ish token) → MEDIUM.
      4. SequenceMatcher fuzzy ratio fallback → MEDIUM if ≥ cutoff.

    Anything below `medium_cutoff` is recorded with the score + best
    candidate but the input cell is left BLANK so the user notices the
    gap when reviewing the mapping sheet."""
    input_norms = [(c, _norm(c)) for c in input_cols]
    results: list[ColumnMapping] = []
    for out_col in output_cols:
        out_norm = _norm(out_col)
        if not out_norm:
            results.append(ColumnMapping(
                output_col=out_col, input_col="", transform="",
                confidence="NONE", score=0.0, reason="empty output header",
            ))
            continue

        # 1. Exact normalized match.
        exact = next((c for c, n in input_norms if n and n == out_norm), None)
        if exact:
            results.append(ColumnMapping(
                output_col=out_col, input_col=exact, transform="",
                confidence="HIGH", score=1.0,
                reason="exact (normalized) name match",
            ))
            continue

        # 2. Substring containment — strong signal even when fuzzy ratio
        #    is moderate (e.g. "name" inside "productname").
        substring_hit: tuple[str, str] | None = None  # (input_col, direction)
        for in_col, in_norm in input_norms:
            if not in_norm or in_norm == out_norm:
                continue
            if len(out_norm) >= 3 and out_norm in in_norm:
                substring_hit = (in_col, f"{out_norm!r} ⊂ {in_norm!r}")
                break
            if len(in_norm) >= 3 and in_norm in out_norm:
                substring_hit = (in_col, f"{in_norm!r} ⊂ {out_norm!r}")
                break
        if substring_hit:
            in_col, dir_repr = substring_hit
            results.append(ColumnMapping(
                output_col=out_col, input_col=in_col, transform="",
                confidence="HIGH", score=0.9,
                reason=f"substring containment ({dir_repr})",
            ))
            continue

        # 3/4. Fuzzy fallback on the normalized string.
        best_col, best_score = "", 0.0
        for in_col, in_norm in input_norms:
            if not in_norm:
                continue
            score = SequenceMatcher(None, in_norm, out_norm).ratio()
            if score > best_score:
                best_col, best_score = in_col, score
        conf = _confidence_for(best_score)
        if best_score < medium_cutoff:
            # Don't auto-suggest weak matches — leave the cell blank so
            # the user knows to look at it.
            results.append(ColumnMapping(
                output_col=out_col, input_col="", transform="",
                confidence=conf, score=best_score,
                reason=(
                    f"weak best candidate {best_col!r} @ {best_score:.0%}"
                    if best_col else "no input column candidates"
                ),
            ))
        else:
            results.append(ColumnMapping(
                output_col=out_col, input_col=best_col, transform="",
                confidence=conf, score=best_score,
                reason=f"fuzzy name match {best_score:.0%}",
            ))
    return results


# ---------------------------------------------------------------------------
# Transform parsing + application
# ---------------------------------------------------------------------------

_SHORTCUT_TRANSFORMS = {
    "upper":  str.upper,
    "lower":  str.lower,
    "strip":  str.strip,
    "title":  str.title,
}


def apply_transform(value: Any, transform: str, row: dict | None = None) -> str:
    """Apply a transform string. `value` is whatever came from the
    `Input Column` cell (or "" if blank). `row` is the full input row
    dict — exposed to `python:` and `template:` transforms so multiple
    input columns can be combined into a single output cell.

    Transform formats:
      - "" (or None)                       → passthrough of `value`
      - "upper" / "lower" / "strip" /
        "title"                            → str.<method>() shortcut on value
      - "python:<expr>"                    → eval expr with `x` = value
                                             and `row` = full input row dict
      - "template:<text>"                  → substitute `{Column Name}`
                                             placeholders with row values
                                             (supports spaces in column
                                             names; preserves newlines)
      - "regex:<pattern> -> <replacement>" → re.sub on value

    Raises ValueError on malformed transforms — caller should catch and
    log per-row so a single bad cell doesn't kill the whole run."""
    if not transform:
        return "" if value is None else str(value)
    t = transform.strip() if not transform.startswith("template:") else transform
    # Note: `template:` content can legitimately start/end with whitespace
    # or newlines (those are part of the template). Don't strip those.

    if t.startswith("python:"):
        expr = t[len("python:"):].strip()
        ctx = {"x": value, "row": (row or {})}
        try:
            result = eval(expr, {"__builtins__": __builtins__}, ctx)
        except Exception as exc:
            raise ValueError(f"python transform {expr!r} failed: {exc}")
        return "" if result is None else str(result)

    if t.startswith("template:"):
        # Strip the "template:" prefix only. Whatever follows — including
        # leading newlines or spaces — is the template body.
        body = t[len("template:"):]
        # Optional: drop ONE leading newline so users can write the
        # template starting on the next line in Sheets without it
        # showing up in the output. (Cmd+Enter after "template:" is the
        # natural way to enter a multi-line template.)
        if body.startswith("\n"):
            body = body[1:]
        r = row or {}
        def _sub(m: re.Match) -> str:
            col = m.group(1)
            v = r.get(col, "")
            return "" if v is None else str(v)
        return re.sub(r"\{([^{}]+)\}", _sub, body)

    if t.startswith("regex:"):
        body = t[len("regex:"):]
        if "->" not in body:
            raise ValueError(f"regex transform must contain '->': {transform!r}")
        pattern, replacement = body.split("->", 1)
        try:
            return re.sub(pattern.strip(), replacement.strip(), "" if value is None else str(value))
        except re.error as exc:
            raise ValueError(f"regex transform {transform!r} bad pattern: {exc}")

    fn = _SHORTCUT_TRANSFORMS.get(t)
    if fn:
        return fn("" if value is None else str(value))
    raise ValueError(
        f"unknown transform {transform!r} — supported: '', upper, lower, "
        "strip, title, python:<expr>, template:<text>, regex:<pat> -> <repl>"
    )


# ---------------------------------------------------------------------------
# Item (row) matching
# ---------------------------------------------------------------------------

@dataclass
class ItemMapping:
    input_key: str
    output_sku: str       # "" if no acceptable match and not new
    confidence: str       # HIGH | MEDIUM | LOW | NONE | NEW
    reason: str
    action: str           # UPDATE | APPEND | SKIP


def suggest_item_mappings(
    input_rows: list[dict],
    output_rows: list[dict],
    *,
    input_key_col: str,
    output_key_col: str,
    name_cols: tuple[str, ...] = ("name", "supplier ref", "supplier_ref", "supplier_reference"),
    input_supplier_ref_col: str | None = None,
    output_compare_cols: tuple[str, ...] = (
        "supplier ref", "supplier_ref", "supplier_reference",
        "name", "description", "sku",
    ),
    fuzzy_cutoff: float = 0.7,
    fuzzy_name_cutoff: float = 0.8,
    fuzzy_ref_cutoff: float = 0.88,
    fuzzy_ref_margin: float = 0.05,
    allow_append: bool = False,
    super_fuzzy: bool = False,
    sku_decoder: dict[str, str] | None = None,
    one_to_one: bool = False,
) -> list[ItemMapping]:
    """For each input row, find the best-matching output row.

    Matching cascade (first hit wins). The cascade is deliberately
    *conservative* — false positives at the item level are much worse
    than false negatives (a missed match becomes a manual fix; a wrong
    match silently overwrites the wrong row). When in doubt we down-
    grade to NEW or SKIP.

      1. Exact normalized key (output_key_col == input_key_col)
         → HIGH, UPDATE.
      2. Cross-field exact normalized match: any input name_col value
         exactly equals any output name_col value (e.g. input `name`
         matches output `name`, or input `supplier ref` matches output
         `supplier ref`). → HIGH, UPDATE.
      3. Cross-field with input KEY matching an output name_col value
         (or vice versa) — sometimes the SKU is encoded inside a name
         column. → MEDIUM, UPDATE.
      4. Token coverage on the NAME column requiring AT LEAST 2 matched
         tokens (or 1 matched token of length ≥ 5) AND ≥70% coverage of
         BOTH directions (so we don't false-positive on a single 3-char
         suffix like "001" or "abc"). → MEDIUM, UPDATE.
      4b. Fuzzy SequenceMatcher ratio on the NAME column. → MEDIUM/HIGH,
          UPDATE.
      4c. Cross-field fuzzy SequenceMatcher across {input supplier_ref,
          input name} × {output supplier_ref, name, description, sku}.
          Catches typos and cross-field encoding. Default cutoff 0.88,
          requires margin (default 0.05) over the runner-up to commit.
          → MEDIUM/HIGH, UPDATE.
      5. Fuzzy fallback on normalized key — only triggers above the
         fuzzy_cutoff (default 0.7). → LOW, SKIP.
      6. (super_fuzzy only) Shared-token pass — if input and output share
         any normalized token of length ≥ 3 across any compared field,
         emit a LOW/MEDIUM match. Only enabled when the caller has
         already narrowed the output (e.g. by --supplier) since this
         pass is intentionally noisy.
      7. No candidate → NEW, APPEND. Output SKU defaults to the input
         key as a placeholder; user can rename in the mapping sheet.

    `input_supplier_ref_col`: explicit input column to treat as the
        supplier ref identifier in steps 3b and 4c. Overrides whatever
        `_resolve_columns` would have picked from name_cols — useful
        when the input header doesn't match the canonical names.
    `output_compare_cols`: ordered tuple of OUTPUT canonical column
        names that the cross-field passes (3b and 4c) compare against.
        Default includes supplier_ref, name, description, sku.
    `super_fuzzy`: when True, drop the supplier-ref cutoff and margin
        and enable the shared-token fallback. Intended for use after
        narrowing the output set (e.g. by supplier) so the false-positive
        cost is bounded.
    """
    # Super-fuzzy mode: relax cutoffs and margins. We keep the cascade
    # structure (so unambiguous exact matches still get HIGH) — we only
    # broaden what counts as an acceptable fuzzy hit.
    if super_fuzzy:
        fuzzy_ref_cutoff = min(fuzzy_ref_cutoff, 0.50)
        fuzzy_ref_margin = 0.0
        fuzzy_name_cutoff = min(fuzzy_name_cutoff, 0.55)
        fuzzy_cutoff = min(fuzzy_cutoff, 0.50)

    # SKU decoder: when active, attach a synthetic `_decoded_id` column
    # to each row whose value is the SKU/key expanded via the decoder
    # ("S5-OT-BG" → "ottoman"). The decoded column joins `name_cols` and
    # `output_compare_cols` so every cascade pass (cross-field exact,
    # substring, token coverage, fuzzy) gets to see it. Rows are copied
    # so the caller's data isn't mutated.
    _DECODED_COL = "_decoded_id"
    if sku_decoder:
        in_decoded_rows: list[dict] = []
        for r in input_rows:
            rr = dict(r)
            rr[_DECODED_COL] = _decode_text(rr.get(input_key_col, ""), sku_decoder)
            in_decoded_rows.append(rr)
        input_rows = in_decoded_rows

        out_decoded_rows: list[dict] = []
        for r in output_rows:
            rr = dict(r)
            rr[_DECODED_COL] = _decode_text(rr.get(output_key_col, ""), sku_decoder)
            out_decoded_rows.append(rr)
        output_rows = out_decoded_rows

        if _DECODED_COL not in name_cols:
            name_cols = name_cols + (_DECODED_COL,)
        if _DECODED_COL not in output_compare_cols:
            output_compare_cols = output_compare_cols + (_DECODED_COL,)
    # ---- Case-insensitive column resolution ----
    # Some inputs use 'SUPPLIER REF' while outputs use 'supplier ref' etc.
    # Resolve each canonical name_col entry to whatever header actually
    # exists on each side. Without this, every name_col lookup misses.
    in_headers  = list(input_rows[0].keys())  if input_rows  else []
    out_headers = list(output_rows[0].keys()) if output_rows else []
    in_cols  = _resolve_columns(in_headers,  name_cols)   # {canonical: actual_header}
    out_cols = _resolve_columns(out_headers, name_cols)

    # Explicit input supplier-ref override. When the caller passes
    # --input-ref-col, that exact column wins regardless of what
    # _resolve_columns picked up from name_cols. Case-insensitive match
    # against the actual input headers.
    in_explicit_ref_header: str | None = None
    if input_supplier_ref_col:
        in_explicit_ref_header = next(
            (h for h in in_headers if h.lower() == input_supplier_ref_col.lower()),
            None,
        )
        if in_explicit_ref_header is None:
            raise ValueError(
                f"--input-ref-col {input_supplier_ref_col!r} not in input headers "
                f"{in_headers!r}"
            )
        # Inject the explicit header under all supplier-ref-ish canonicals
        # so the existing _g() lookups (which use canonicals) just work.
        for canon in ("supplier ref", "supplier_ref", "supplier_reference"):
            in_cols[canon] = in_explicit_ref_header

    def _g(row: dict, side_cols: dict[str, str], canonical: str) -> str:
        """Get a value by canonical name_col entry, falling back to '' if
        that name doesn't exist on this side."""
        actual = side_cols.get(canonical)
        return str(row.get(actual, "") or "") if actual else ""

    # Also resolve the actual output header for the supplier-ref-ish field
    # (used in the substring-containment pass below).
    out_sup_ref_header: str | None = None
    for canon in ("supplier ref", "supplier_ref", "supplier_reference"):
        if canon in out_cols:
            out_sup_ref_header = out_cols[canon]
            break

    # Resolve the OUTPUT comparison columns — the actual headers we'll
    # search for substring containment (3b) and fuzzy ratio (4c). Default
    # extends beyond supplier_ref + name to include description and sku
    # so a model identifier encoded anywhere structured gets caught.
    # Returned as a list of (display_label, actual_header) so the reason
    # strings stay human-readable. Collapses all supplier-ref-ish
    # canonicals under a single "supplier ref" label, and de-dupes by
    # actual header so identical columns aren't compared twice.
    output_compare_resolved: list[tuple[str, str]] = []
    seen_compare_headers: set[str] = set()
    for canon in output_compare_cols:
        actual = _resolve_columns(out_headers, (canon,)).get(canon)
        if actual is None or actual in seen_compare_headers:
            continue
        label = "supplier ref" if "supplier" in canon.lower() else canon
        output_compare_resolved.append((label, actual))
        seen_compare_headers.add(actual)

    # ---- Pre-index output rows for fast lookups ----
    out_by_norm_key: dict[str, dict] = {}
    for r in output_rows:
        n = _norm(r.get(output_key_col, ""))
        if n and n not in out_by_norm_key:
            out_by_norm_key[n] = r

    # (canonical_field, normalized_value) → row, for cross-field exact match.
    # Keyed by canonical (not actual) so input/output side mismatches don't
    # split the index.
    out_by_field_value: dict[tuple[str, str], dict] = {}
    out_name_tokens: list[tuple[dict, set[str]]] = []
    for r in output_rows:
        for canon in name_cols:
            n = _norm(_g(r, out_cols, canon))
            if n:
                out_by_field_value.setdefault((canon, n), r)
        out_name_tokens.append((r, _tokens(_g(r, out_cols, "name"))))

    results: list[ItemMapping] = []
    for in_row in input_rows:
        key = str(in_row.get(input_key_col, "") or "").strip()
        if not key:
            continue
        norm_key = _norm(key)

        # 1. Exact normalized key
        match = out_by_norm_key.get(norm_key)
        if match:
            results.append(ItemMapping(
                input_key=key,
                output_sku=str(match.get(output_key_col, "")),
                confidence="HIGH",
                reason=f"exact (normalized) {output_key_col} match",
                action="UPDATE",
            ))
            continue

        # 2. Cross-field exact match — any input name_col value == any output name_col value
        cross_exact: tuple[str, str, dict] | None = None
        for in_canon in name_cols:
            n = _norm(_g(in_row, in_cols, in_canon))
            if not n or len(n) < 3:
                continue
            for out_canon in name_cols:
                r = out_by_field_value.get((out_canon, n))
                if r:
                    cross_exact = (in_canon, out_canon, r)
                    break
            if cross_exact:
                break
        if cross_exact:
            in_canon, out_canon, r = cross_exact
            results.append(ItemMapping(
                input_key=key,
                output_sku=str(r.get(output_key_col, "")),
                confidence="HIGH",
                reason=f"exact field match (input {in_canon!r} == output {out_canon!r})",
                action="UPDATE",
            ))
            continue

        # 3. Input KEY exact-matches a name_col value (e.g. SKU encoded in name)
        key_cross: tuple[str, dict] | None = None
        for canon in name_cols:
            r = out_by_field_value.get((canon, norm_key))
            if r:
                key_cross = (canon, r)
                break
        if key_cross:
            canon, r = key_cross
            results.append(ItemMapping(
                input_key=key,
                output_sku=str(r.get(output_key_col, "")),
                confidence="MEDIUM",
                reason=f"input key matches output {canon!r}",
                action="UPDATE",
            ))
            continue

        # 3b. Cross-field substring containment — one-to-many.
        # Used when the INPUT is a model-level row (e.g. "CABO-5" or
        # "1191-CH") and OUTPUT rows are SKU-level variants where the
        # model identifier appears EITHER inside the output supplier ref
        # ("CABO-5-CHR", "1191-CH-SLCREA") OR inside the output name
        # ("Cabo 5 Lounger"). Emits one ItemMapping PER matching output
        # row so the user can review / SKIP each pair.
        #
        # Candidate INPUT values: the input key + every input name_col
        # value (normalized, ≥ 4 chars).
        # OUTPUT search fields: name + supplier ref (whichever exist).
        # Match direction: either val ⊂ out_v (input is a prefix/infix
        # of a more-specific output) or out_v ⊂ val (input is the
        # more-specific side, output is the model). Both require the
        # shorter side to be ≥ 4 chars to avoid trivial collisions like
        # "001" or "abc".
        # Output search cols come from `output_compare_resolved` (the
        # expanded set: supplier_ref, name, description, sku — whichever
        # exist on the output side). Input-side substring min length is
        # 3 when super_fuzzy, 4 otherwise.
        substring_min_len = 3 if super_fuzzy else 4
        substring_emitted = False
        # In one_to_one mode (used by reverse), collect all candidate
        # matches with a specificity score and emit only the single
        # best one. Otherwise (forward mode) emit-all to support the
        # one-input-to-many-outputs case.
        one_to_one_buffer: list[tuple[float, ItemMapping]] = []

        if output_compare_resolved:
            candidates: list[tuple[str, str]] = [(input_key_col, norm_key)]
            for in_canon in name_cols:
                v = _norm(_g(in_row, in_cols, in_canon))
                if v and not any(v == x[1] for x in candidates):
                    candidates.append((in_canon, v))

            seen: set[str] = set()
            for label, val in candidates:
                if len(val) < substring_min_len:
                    continue
                for r in output_rows:
                    sku_v = str(r.get(output_key_col, "") or "").strip()
                    if not sku_v or sku_v in seen:
                        continue
                    for out_label, out_header in output_compare_resolved:
                        out_v = _norm(r.get(out_header, ""))
                        if not out_v or out_v == val:
                            continue  # exact equality handled above
                        if val in out_v:
                            direction = "⊂"
                            matched_len = len(val)
                        elif len(out_v) >= substring_min_len and out_v in val:
                            direction = "⊃"
                            matched_len = len(out_v)
                        else:
                            continue
                        # Specificity score: how much of the longer
                        # string was actually matched. Higher = a more
                        # specific (less generic) substring relation.
                        score = matched_len / max(len(val), len(out_v))
                        mapping = ItemMapping(
                            input_key=key,
                            output_sku=sku_v,
                            confidence="MEDIUM",
                            reason=(
                                f"substring match: input {label!r} (norm {val!r}) "
                                f"{direction} output {out_label!r} (norm {out_v!r})"
                            ),
                            action="UPDATE",
                        )
                        if one_to_one:
                            # Defer emit — pick the best across all
                            # candidates × outputs after the scan.
                            one_to_one_buffer.append((score, mapping))
                        else:
                            results.append(mapping)
                            seen.add(sku_v)
                            substring_emitted = True
                        break  # don't double-emit the same SKU across cols
                if substring_emitted and not one_to_one:
                    # First candidate that produced matches wins — avoid
                    # piling on duplicates from a less-specific candidate.
                    break

        if one_to_one and one_to_one_buffer:
            # Pick the single most-specific substring match for this
            # driver row. Tie-break: longer raw matched_len, then first.
            one_to_one_buffer.sort(key=lambda t: t[0], reverse=True)
            results.append(one_to_one_buffer[0][1])
            substring_emitted = True

        if substring_emitted:
            continue

        # 4. Token coverage on the NAME column ONLY (supplier refs are
        #    too short-tokened and produce false positives like "001"
        #    or "abc"). Requires ≥2 matched tokens (or 1 of length ≥5)
        #    AND ≥70% coverage in BOTH directions.
        in_name_tok = _tokens(_g(in_row, in_cols, "name"))
        best_r: dict | None = None
        best_score: float = 0.0
        best_reason: str = ""
        if in_name_tok:
            in_name_w = sum(len(t) for t in in_name_tok) or 1
            for r, out_tok in out_name_tokens:
                if not out_tok:
                    continue
                matched = out_tok & in_name_tok
                if not matched:
                    continue
                # Reject single-token matches unless the matched token
                # is substantive (≥ 5 chars) — kills false positives
                # like a shared "001" suffix.
                if len(matched) < 2 and max(len(t) for t in matched) < 5:
                    continue
                matched_w = sum(len(t) for t in matched)
                out_w = sum(len(t) for t in out_tok) or 1
                forward = matched_w / out_w
                reverse = matched_w / in_name_w
                # Both directions must clear the bar — guards against
                # "huge input absorbs everything" false positives.
                bidir = min(forward, reverse)
                if bidir > best_score:
                    best_r, best_score = r, bidir
                    best_reason = (
                        f"name tokens {sorted(matched)} cover {forward:.0%} "
                        f"of output / {reverse:.0%} of input"
                    )
        if best_r and best_score >= fuzzy_cutoff:
            conf = "HIGH" if best_score >= 0.95 else "MEDIUM"
            results.append(ItemMapping(
                input_key=key,
                output_sku=str(best_r.get(output_key_col, "")),
                confidence=conf,
                reason=best_reason,
                action="UPDATE",
            ))
            continue

        # 4a. Token-SUBSET containment on the NAME column — the
        #     "concise input name ⊆ verbose output name" case. When every
        #     substantive token of the input name appears in the output
        #     name, the input is a less-specific form of the output (input
        #     "Molino dining table" ⊆ output "Molino extendable dining
        #     table in Solid walnut, 160 - 210 cm").
        #
        #     Neither prior pass catches this:
        #       - 3b (substring) can't, because _norm concatenates tokens,
        #         so an inserted word breaks contiguity:
        #         "molinodiningtable" ⊄ "molinoextendablediningtable…".
        #       - 4 (token coverage) can't, because the output's extra
        #         descriptive tokens (walnut, 160, 210…) drop FORWARD
        #         coverage below the bidirectional cutoff — even though the
        #         input is 100% covered (reverse) by the output.
        #     Full containment of the input is itself a strong signal, so
        #     we match on token MEMBERSHIP here.
        #
        #     Among all outputs that fully contain the input we pick the
        #     MOST SPECIFIC one (fewest EXTRA output tokens) so a short name
        #     doesn't latch onto a wildly verbose unrelated row. Same
        #     substantive-token guard as pass 4 (≥2 matched tokens, or one
        #     ≥5 chars) so we don't commit on a single generic word like
        #     "table".
        if in_name_tok and not (
            len(in_name_tok) < 2 and max(len(t) for t in in_name_tok) < 5
        ):
            contain_best_r: dict | None = None
            contain_best_extra: int | None = None
            for r, out_tok in out_name_tokens:
                if not out_tok or not (in_name_tok <= out_tok):
                    continue
                extra = len(out_tok - in_name_tok)
                if contain_best_extra is None or extra < contain_best_extra:
                    contain_best_r, contain_best_extra = r, extra
            if contain_best_r is not None:
                results.append(ItemMapping(
                    input_key=key,
                    output_sku=str(contain_best_r.get(output_key_col, "")),
                    confidence="MEDIUM",
                    reason=(
                        f"input name tokens {sorted(in_name_tok)} ⊆ output name "
                        f"({contain_best_extra} extra output token(s))"
                    ),
                    action="UPDATE",
                ))
                continue

        # 4b. Fuzzy ratio on the normalized NAME column itself — catches
        #     typo / minor-variation matches that token coverage misses
        #     because tokens have to match exactly. E.g. input
        #     "Textured Velvet Terracotta" vs output "Textured Velvet
        #     Terractota" (typo in output) shares 2 tokens but the third
        #     differs by 2 chars; SequenceMatcher rates this at ~0.96
        #     overall, which is unambiguously the same product.
        in_name_norm = _norm(_g(in_row, in_cols, "name"))
        if in_name_norm and len(in_name_norm) >= 5:
            name_best_r: dict | None = None
            name_best_score: float = 0.0
            for r in output_rows:
                out_name_norm = _norm(_g(r, out_cols, "name"))
                if not out_name_norm or len(out_name_norm) < 5:
                    continue
                score = SequenceMatcher(None, in_name_norm, out_name_norm).ratio()
                if score > name_best_score:
                    name_best_r, name_best_score = r, score
            if name_best_r and name_best_score >= fuzzy_name_cutoff:
                conf = "HIGH" if name_best_score >= 0.95 else "MEDIUM"
                results.append(ItemMapping(
                    input_key=key,
                    output_sku=str(name_best_r.get(output_key_col, "")),
                    confidence=conf,
                    reason=f"fuzzy name match {name_best_score:.0%}",
                    action="UPDATE",
                ))
                continue

        # 4c. Cross-field fuzzy match — supplier_ref ↔ name in either
        #     direction. Catches typos, embedded model codes, and
        #     name-vs-ref encoding mismatches that the prior passes
        #     missed (e.g. input ref "CABO-5 Lounger Set" vs output name
        #     "Cabo 5 Lounger" — same product, neither side is a clean
        #     substring of the other and they're stored in different
        #     columns).
        #
        #     We compute fuzzy ratio across every (input_field, output_field)
        #     pairing where both fields are populated and ≥ 4 chars when
        #     normalized. The single best score across ALL pairings wins,
        #     and must:
        #       - clear `fuzzy_ref_cutoff` (default 0.88)
        #       - beat the runner-up by `fuzzy_ref_margin` (default 0.05)
        #     The runner-up is computed across ALL pairings too, so a
        #     near-tie in any column triggers the safety check.
        in_ref_norm = ""
        in_ref_label = ""
        for canon in ("supplier ref", "supplier_ref", "supplier_reference"):
            n = _norm(_g(in_row, in_cols, canon))
            if n:
                in_ref_norm, in_ref_label = n, canon
                break
        in_name_norm_4c = _norm(_g(in_row, in_cols, "name"))
        fuzzy_min_len = 3 if super_fuzzy else 4
        in_fields: list[tuple[str, str]] = []  # (label, normalized_value)
        if in_ref_norm and len(in_ref_norm) >= fuzzy_min_len:
            in_fields.append((in_ref_label, in_ref_norm))
        if in_name_norm_4c and len(in_name_norm_4c) >= fuzzy_min_len:
            in_fields.append(("name", in_name_norm_4c))

        # Output side: every column from output_compare_resolved
        # (supplier_ref, name, description, sku — whichever exist).
        out_field_headers = list(output_compare_resolved)

        if in_fields and out_field_headers:
            cross_best_r: dict | None = None
            cross_best_score: float = 0.0
            cross_best_pair: tuple[str, str] = ("", "")
            cross_second_score: float = 0.0
            for r in output_rows:
                # Track the best score *for this row* across all field
                # pairings, so the runner-up is row-vs-row (not
                # field-vs-field within the same row).
                row_best = 0.0
                row_best_pair: tuple[str, str] = ("", "")
                for in_label, in_val in in_fields:
                    for out_label, out_header in out_field_headers:
                        out_v = _norm(r.get(out_header, ""))
                        if not out_v or len(out_v) < fuzzy_min_len:
                            continue
                        score = SequenceMatcher(None, in_val, out_v).ratio()
                        if score > row_best:
                            row_best = score
                            row_best_pair = (in_label, out_label)
                if row_best > cross_best_score:
                    cross_second_score = cross_best_score
                    cross_best_r = r
                    cross_best_score = row_best
                    cross_best_pair = row_best_pair
                elif row_best > cross_second_score:
                    cross_second_score = row_best
            if (
                cross_best_r
                and cross_best_score >= fuzzy_ref_cutoff
                and (cross_best_score - cross_second_score) >= fuzzy_ref_margin
            ):
                conf = "HIGH" if cross_best_score >= 0.95 else "MEDIUM"
                in_label, out_label = cross_best_pair
                results.append(ItemMapping(
                    input_key=key,
                    output_sku=str(cross_best_r.get(output_key_col, "")),
                    confidence=conf,
                    reason=(
                        f"cross-field fuzzy {cross_best_score:.0%} "
                        f"(input {in_label!r} ~ output {out_label!r}, "
                        f"runner-up {cross_second_score:.0%})"
                    ),
                    action="UPDATE",
                ))
                continue

        # 5. Fuzzy fallback on normalized key vs every output key
        f_best_r: dict | None = None
        f_best_score: float = 0.0
        for r in output_rows:
            n = _norm(r.get(output_key_col, ""))
            if not n:
                continue
            score = SequenceMatcher(None, norm_key, n).ratio()
            if score > f_best_score:
                f_best_r, f_best_score = r, score
        if f_best_r and f_best_score >= fuzzy_cutoff:
            results.append(ItemMapping(
                input_key=key,
                output_sku=str(f_best_r.get(output_key_col, "")),
                confidence="LOW",
                reason=f"fuzzy key match {f_best_score:.0%}",
                action="SKIP",
            ))
            continue

        # 6. Shared-token pass — super_fuzzy ONLY. Last-ditch attempt to
        # find ANY relation between this input and any output row by
        # checking whether they share at least one meaningful token (≥ 3
        # chars) across any input identifier × any output compare col.
        # Intentionally noisy — only enabled when the caller has narrowed
        # the search space (e.g. by --supplier).
        #
        # Scoring: total length of shared tokens, divided by the length
        # of the input's identifier blob. Top score wins; we DON'T
        # require a margin because in super_fuzzy mode the user has
        # explicitly opted in to aggressive matching.
        if super_fuzzy and output_compare_resolved:
            in_blob_tokens: set[str] = set()
            in_blob_tokens.update(_tokens(key))
            for in_canon in name_cols:
                in_blob_tokens.update(_tokens(_g(in_row, in_cols, in_canon)))
            in_blob_tokens = {t for t in in_blob_tokens if len(t) >= 3}
            if in_blob_tokens:
                tok_best_r: dict | None = None
                tok_best_shared: set[str] = set()
                tok_best_w = 0
                for r in output_rows:
                    out_blob: set[str] = set()
                    for _, out_header in output_compare_resolved:
                        out_blob.update(_tokens(r.get(out_header, "")))
                    out_blob = {t for t in out_blob if len(t) >= 3}
                    shared = in_blob_tokens & out_blob
                    if not shared:
                        continue
                    w = sum(len(t) for t in shared)
                    if w > tok_best_w:
                        tok_best_w = w
                        tok_best_r = r
                        tok_best_shared = shared
                if tok_best_r:
                    in_w = sum(len(t) for t in in_blob_tokens) or 1
                    cov = tok_best_w / in_w
                    conf = "MEDIUM" if cov >= 0.5 else "LOW"
                    action = "UPDATE" if cov >= 0.5 else "SKIP"
                    results.append(ItemMapping(
                        input_key=key,
                        output_sku=str(tok_best_r.get(output_key_col, "")),
                        confidence=conf,
                        reason=(
                            f"shared tokens {sorted(tok_best_shared)} "
                            f"(super_fuzzy, {cov:.0%} of input)"
                        ),
                        action=action,
                    ))
                    continue

        # 7. No candidate — APPEND-as-new only when explicitly enabled.
        # By default we treat unmatched items as SKIP so a typo in the
        # input doesn't quietly add a duplicate to the output.
        if allow_append:
            results.append(ItemMapping(
                input_key=key,
                output_sku=key,
                confidence="NEW",
                reason="no acceptable match — will be appended as a new row",
                action="APPEND",
            ))
        else:
            results.append(ItemMapping(
                input_key=key,
                output_sku="",
                confidence="NEW",
                reason="no acceptable match — skipped (pass --allow-append to append)",
                action="SKIP",
            ))

    return results


def suggest_item_mappings_reverse(
    input_rows: list[dict],
    output_rows: list[dict],
    *,
    input_key_col: str,
    output_key_col: str,
    **kwargs: Any,
) -> list[ItemMapping]:
    """Inverse of `suggest_item_mappings` — iterates over OUTPUT rows
    and finds the best-matching INPUT row for each.

    Use case: you've narrowed the output side (e.g. `--supplier S5`
    leaves only S5's products in `output_rows`) and want a checklist
    of every output SKU vs whatever input row should populate it. Each
    output SKU appears exactly once in the result; rows with no match
    get a blank `input_key` and `action="SKIP"` so the user can fill
    them in manually in the mapping sheet.

    Implementation: swap the sides into the forward matcher (so the
    output side becomes the "driver"), then flip the result labels
    back to the caller's frame. All cutoffs, super_fuzzy, decoder
    behavior, etc. pass through unchanged via kwargs.

    `allow_append` is forced off in reverse mode — appending a phantom
    row to the OUTPUT (which is the side we're iterating!) is never
    what you want here.
    """
    kwargs.pop("allow_append", None)  # never makes sense in reverse
    # one_to_one is the whole point of reverse mode — each output SKU
    # gets exactly one mapping. Force it on so the substring pass picks
    # a single best match instead of fanning out across every matching
    # input candidate.
    kwargs["one_to_one"] = True
    swapped = suggest_item_mappings(
        input_rows=output_rows,
        output_rows=input_rows,
        input_key_col=output_key_col,
        output_key_col=input_key_col,
        allow_append=False,
        **kwargs,
    )
    return [
        ItemMapping(
            # In the swapped call, `input_key` held the driver (output)
            # value and `output_sku` held the target (input) value.
            # Flip them back so the caller sees mappings in the original
            # frame: input_key = matched input value, output_sku = output SKU.
            input_key=m.output_sku,
            output_sku=m.input_key,
            confidence=m.confidence,
            reason=m.reason,
            # SKIP in reverse means "no input matched this output". NEW
            # / APPEND don't make sense in reverse — degrade to SKIP.
            action="SKIP" if m.action in ("APPEND", "SKIP") or not m.input_key
                   else m.action,
        )
        for m in swapped
    ]


# ---------------------------------------------------------------------------
# AI-assisted refinement (second pass)
# ---------------------------------------------------------------------------

# Output columns we send to the model as semantic context. Resolved
# case-insensitively against the actual headers, so e.g. "Supplier Ref"
# and "supplier_ref" both populate the "supplier_ref" key in the JSON we
# send to Claude.
_AI_CONTEXT_COLS = (
    "name", "supplier ref", "supplier_ref", "supplier_reference",
    "description", "latest shipment id", "latest_shipment_id",
    "last shipment id", "shipment id",
)


def _ai_row_context(
    row: dict, *, key_col: str, extra_cols: tuple[str, ...] = (),
) -> dict:
    """Compact representation of a row for the LLM prompt: just the key
    + a handful of identifier/context columns, with empty values
    dropped. Values are truncated to 200 chars to bound prompt size."""
    out: dict[str, str] = {}
    key = str(row.get(key_col, "") or "").strip()
    if key:
        out["key"] = key
    seen: set[str] = set()
    for canon in (*_AI_CONTEXT_COLS, *extra_cols):
        actual = next((k for k in row if k.lower() == canon.lower()), None)
        if actual is None or actual in seen:
            continue
        seen.add(actual)
        v = str(row.get(actual, "") or "").strip()
        if v:
            # Normalize the key in the dict so similar canonicals
            # ("supplier ref" vs "supplier_ref") collapse.
            slug = canon.lower().replace(" ", "_")
            out.setdefault(slug, v[:200])
    return out


def _ai_call_json(
    client: Any, *, model: str, system_prompt: str, user_prompt: str,
    max_tokens: int = 4096,
) -> list:
    """Call Claude with `system_prompt`/`user_prompt` and parse a JSON
    array out of the reply, salvaging markdown fences or surrounding prose.
    Raises RuntimeError if no JSON array can be recovered."""
    import json

    resp = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        system=system_prompt,
        messages=[{"role": "user", "content": user_prompt}],
    )
    text = resp.content[0].text.strip()
    # Salvage JSON if the model wrapped it in fences anyway.
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\n?", "", text)
        text = re.sub(r"\n?```\s*$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\[.*\]", text, re.DOTALL)
        if not m:
            raise RuntimeError(f"AI batch returned non-JSON: {text[:500]!r}")
        return json.loads(m.group(0))


def ai_refine_mappings(
    item_maps: list[ItemMapping],
    input_rows: list[dict],
    output_rows: list[dict],
    *,
    input_key_col: str,
    output_key_col: str,
    api_key: str | None = None,
    model: str = "claude-sonnet-4-6",
    batch_size: int = 40,
    sku_decoder: dict[str, str] | None = None,
    extra_output_cols: tuple[str, ...] = (),
    progress_cb: Any = None,
) -> list[ItemMapping]:
    """Second-pass refinement of item mappings using Claude.

    Targets only the *uncertain* rows — those with confidence in
    {LOW, NEW} or with an empty `input_key`. HIGH/MEDIUM rows are
    preserved verbatim (the fuzzy matcher is auditable; we trust it
    where it was confident).

    Refinement runs in BOTH directions, picking whichever anchor each
    uncertain row actually has:

      - Output-driven (row already points at a real output SKU — the
        reverse-mode case, or a LOW forward hit): the model is shown the
        output row + all INPUT candidates and picks the best input_key
        (or null). This confirms / overrides the fuzzy guess.

      - Input-driven (row has an input but NO usable output SKU — the
        forward NEW case, e.g. an input name the fuzzy matcher couldn't
        place): the model is shown the input row + all OUTPUT candidates
        and picks the best output_sku (or null). This *discovers* a
        match the fuzzy passes missed — without it, forward NEW rows
        could never be rescued because there's no SKU to anchor on.

    For each batch the model also receives the decoder hints (so
    abbreviations like 'sfa4'='4-seater sofa' are interpretable) and the
    current fuzzy guess + reason for each row.

    Picks are merged back into ItemMappings with confidence capped at
    MEDIUM and the reason prefixed `ai:` so a reviewer can spot
    LLM-decided rows in the Map Items sheet. Rows the model declines
    (null) keep their original mapping in the input-driven direction
    (so an `--allow-append` APPEND or a prior SKIP survives).

    Note: each batch ships the *full* candidate list for the relevant
    side (all inputs, or all outputs). Compact + field-truncated, but
    large catalogs make for large prompts.

    `progress_cb(done, total)` is invoked after each batch if provided
    — used by the CLI to print a one-line progress update.
    """
    import os
    import json

    # Identify what needs refining. Empty input_key always qualifies;
    # otherwise we go by confidence.
    def _is_uncertain(m: ItemMapping) -> bool:
        return (not m.input_key) or m.confidence in ("LOW", "NEW")

    uncertain_idx = [i for i, m in enumerate(item_maps) if _is_uncertain(m)]
    if not uncertain_idx:
        return list(item_maps)

    # Check API key first — easier for the user to act on than a missing
    # dependency error if both happen to be missing.
    key = api_key or os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError(
            "ANTHROPIC_API_KEY not set — required for --ai. Export it in "
            "your .env or the shell environment."
        )

    # Lazy import — anthropic is a transitive dep via asset-sdk but we
    # don't want to require it at module import time.
    try:
        from anthropic import Anthropic
    except ImportError as exc:
        raise RuntimeError(
            "ai_refine_mappings requires the `anthropic` package "
            "(comes via asset-sdk). Install with: uv sync"
        ) from exc

    client = Anthropic(api_key=key)

    # Lookup tables so we don't re-scan rows per batch.
    out_by_sku: dict[str, dict] = {}
    for r in output_rows:
        sku = str(r.get(output_key_col, "") or "").strip()
        if sku:
            out_by_sku.setdefault(sku, r)
    in_by_key: dict[str, dict] = {}
    for r in input_rows:
        k = str(r.get(input_key_col, "") or "").strip()
        if k:
            in_by_key.setdefault(k, r)

    # Compact candidate lists for each side — the relevant one is sent in
    # EVERY batch. Truncated to 200 chars per field to keep prompts bounded.
    input_candidates = [
        _ai_row_context(r, key_col=input_key_col) for r in input_rows
    ]
    input_candidates = [c for c in input_candidates if c.get("key")]
    valid_input_keys = {c["key"] for c in input_candidates}

    output_candidates = [
        _ai_row_context(r, key_col=output_key_col, extra_cols=extra_output_cols)
        for r in output_rows
    ]
    output_candidates = [c for c in output_candidates if c.get("key")]
    valid_output_skus = {c["key"] for c in output_candidates}

    # Split uncertain rows by the anchor they actually have. A row that
    # already points at a real output SKU is refined output-driven; a row
    # with an input but no usable output SKU (the forward NEW case) is
    # refined input-driven. Rows with neither anchor can't be refined.
    output_anchored: list[int] = []
    input_anchored: list[int] = []
    for idx in uncertain_idx:
        m = item_maps[idx]
        if m.output_sku and m.output_sku in out_by_sku:
            output_anchored.append(idx)
        elif m.input_key and m.input_key in in_by_key:
            input_anchored.append(idx)

    def _decoder_block() -> list[str]:
        if not sku_decoder:
            return []
        return [
            f"Decoder hints (SKU token → expansion):\n"
            f"{json.dumps(sku_decoder, indent=2)}"
        ]

    refined = list(item_maps)
    done = 0
    total = len(output_anchored) + len(input_anchored)

    # ---- Direction 1: output-driven — pick the best INPUT per output ----
    if output_anchored:
        system_prompt = (
            "You map output product SKUs to input product candidates.\n"
            "For each output, pick the SINGLE best input_key from the candidates "
            "or return null if no candidate genuinely fits.\n\n"
            "How to reason:\n"
            "- SKU prefixes/suffixes encode product attributes "
            "(e.g. 'sfa4' = 4-seater sofa, '1LA' = 1 seater left arm, "
            "'OT' = ottoman). Apply the decoder hints when present.\n"
            "- Match on semantic meaning: a 'Breeze 4(2A)' is a closer fit "
            "for 'sfa4-breeze' than 'Breeze 653 1(0A)' because both encode "
            "the same seat count.\n"
            "- Strongest signals: names, supplier refs, descriptions, decoded "
            "tokens. Weakest: superficial substring overlap.\n"
            "- It is better to return null than to force a wrong match.\n\n"
            "Return ONLY a JSON array — no prose, no markdown fences."
        )
        for batch_start in range(0, len(output_anchored), batch_size):
            batch_idx = output_anchored[batch_start:batch_start + batch_size]

            # Build the batch's output payload. Include the current fuzzy
            # guess so the model can confirm/override.
            outputs_payload = []
            for idx in batch_idx:
                m = item_maps[idx]
                r = out_by_sku.get(m.output_sku)
                if r is None:
                    continue
                ctx = _ai_row_context(
                    r, key_col=output_key_col, extra_cols=extra_output_cols,
                )
                ctx["fuzzy_guess"] = m.input_key or None
                ctx["fuzzy_reason"] = (m.reason or "")[:200]
                outputs_payload.append(ctx)

            if outputs_payload:
                user_prompt = "\n\n".join([
                    *_decoder_block(),
                    f"Input candidates ({len(input_candidates)} rows):\n"
                    f"{json.dumps(input_candidates, indent=2)}",
                    f"Output rows to map ({len(outputs_payload)} rows):\n"
                    f"{json.dumps(outputs_payload, indent=2)}",
                    f"Return a JSON array with exactly {len(outputs_payload)} "
                    f"entries, one per output_sku in the same order:\n"
                    f'[{{"output_sku": "...", "input_key": "..." | null, '
                    f'"reason": "1-sentence rationale"}}]',
                ])
                picks = _ai_call_json(
                    client, model=model,
                    system_prompt=system_prompt, user_prompt=user_prompt,
                )
                pick_by_sku = {
                    str(p.get("output_sku", "")).strip(): p
                    for p in picks if isinstance(p, dict)
                }
                for idx in batch_idx:
                    m = item_maps[idx]
                    pick = pick_by_sku.get(m.output_sku)
                    if not pick:
                        # Model dropped this output — keep the fuzzy result.
                        continue
                    in_key = pick.get("input_key")
                    reason = str(pick.get("reason", "") or "")[:300]
                    if in_key and str(in_key).strip() in valid_input_keys:
                        refined[idx] = ItemMapping(
                            input_key=str(in_key).strip(),
                            output_sku=m.output_sku,
                            confidence="MEDIUM",  # cap — LLM hasn't seen ground truth
                            reason=f"ai: {reason}" if reason else "ai: (no reason)",
                            action="UPDATE",
                        )
                    else:
                        # Model said null OR a key not in the candidate list.
                        bad_key_note = f" (hallucinated {in_key!r})" if in_key else ""
                        refined[idx] = ItemMapping(
                            input_key="",
                            output_sku=m.output_sku,
                            confidence="NEW",
                            reason=f"ai: {reason or 'no match'}{bad_key_note}",
                            action="SKIP",
                        )

            done += len(batch_idx)
            if progress_cb is not None:
                progress_cb(done, total)

    # ---- Direction 2: input-driven — pick the best OUTPUT per input ----
    # This is what rescues forward NEW rows: an input the fuzzy matcher
    # couldn't place has no output SKU to anchor on, so the output-driven
    # pass above never sees it. Here the input drives and the model picks
    # an output_sku from the full output candidate list.
    if input_anchored:
        system_prompt_fwd = (
            "You map input products to output product SKUs.\n"
            "For each input, pick the SINGLE best output_sku from the candidates "
            "or return null if no candidate genuinely fits.\n\n"
            "How to reason:\n"
            "- SKU prefixes/suffixes encode product attributes "
            "(e.g. 'sfa4' = 4-seater sofa, '1LA' = 1 seater left arm, "
            "'OT' = ottoman). Apply the decoder hints when present.\n"
            "- Match on semantic meaning: an input 'Molino dining table' fits "
            "an output 'Molino extendable dining table in solid walnut' — the "
            "output is just a more specific description of the same product.\n"
            "- Strongest signals: names, supplier refs, descriptions, decoded "
            "tokens. Weakest: superficial substring overlap.\n"
            "- It is better to return null than to force a wrong match.\n\n"
            "Return ONLY a JSON array — no prose, no markdown fences."
        )
        for batch_start in range(0, len(input_anchored), batch_size):
            batch_idx = input_anchored[batch_start:batch_start + batch_size]

            inputs_payload = []
            for idx in batch_idx:
                m = item_maps[idx]
                r = in_by_key.get(m.input_key)
                if r is None:
                    continue
                ctx = _ai_row_context(r, key_col=input_key_col)
                ctx["fuzzy_guess"] = m.output_sku or None
                ctx["fuzzy_reason"] = (m.reason or "")[:200]
                inputs_payload.append(ctx)

            if inputs_payload:
                user_prompt = "\n\n".join([
                    *_decoder_block(),
                    f"Output candidates ({len(output_candidates)} rows):\n"
                    f"{json.dumps(output_candidates, indent=2)}",
                    f"Input rows to map ({len(inputs_payload)} rows):\n"
                    f"{json.dumps(inputs_payload, indent=2)}",
                    f"Return a JSON array with exactly {len(inputs_payload)} "
                    f"entries, one per key in the same order:\n"
                    f'[{{"input_key": "...", "output_sku": "..." | null, '
                    f'"reason": "1-sentence rationale"}}]',
                ])
                picks = _ai_call_json(
                    client, model=model,
                    system_prompt=system_prompt_fwd, user_prompt=user_prompt,
                )
                pick_by_key = {
                    str(p.get("input_key", "")).strip(): p
                    for p in picks if isinstance(p, dict)
                }
                for idx in batch_idx:
                    m = item_maps[idx]
                    pick = pick_by_key.get(m.input_key)
                    if not pick:
                        continue  # model dropped it — keep original mapping
                    out_sku = pick.get("output_sku")
                    reason = str(pick.get("reason", "") or "")[:300]
                    if out_sku and str(out_sku).strip() in valid_output_skus:
                        refined[idx] = ItemMapping(
                            input_key=m.input_key,
                            output_sku=str(out_sku).strip(),
                            confidence="MEDIUM",  # cap — LLM hasn't seen ground truth
                            reason=f"ai: {reason}" if reason else "ai: (no reason)",
                            action="UPDATE",
                        )
                    # else: model said null (or hallucinated a SKU). Leave the
                    # original mapping intact so an --allow-append APPEND or a
                    # prior SKIP survives rather than being clobbered.

            done += len(batch_idx)
            if progress_cb is not None:
                progress_cb(done, total)

    return refined


# ---------------------------------------------------------------------------
# Sheet rendering for the two mapping tabs
# ---------------------------------------------------------------------------

COLUMNS_HEADERS = [
    "Output Column", "Input Column", "Transform",
    "Confidence", "Match Reason",
]


def column_mappings_to_rows(mappings: list[ColumnMapping]) -> list[list]:
    return [[m.output_col, m.input_col, m.transform, m.confidence, m.reason] for m in mappings]


def rows_to_column_mappings(rows: list[dict]) -> list[ColumnMapping]:
    out: list[ColumnMapping] = []
    for r in rows:
        oc = str(r.get("Output Column", "")).strip()
        if not oc:
            continue
        out.append(ColumnMapping(
            output_col=oc,
            input_col=str(r.get("Input Column", "")).strip(),
            transform=str(r.get("Transform", "")).strip(),
            confidence=str(r.get("Confidence", "")).strip().upper(),
            score=0.0,
            reason=str(r.get("Match Reason", "")).strip(),
        ))
    return out


ITEMS_HEADERS = [
    # Output SKU first: each row maps an output SKU to an input source.
    # In reverse mode (or with --supplier), every output appears exactly
    # once. In forward mode the Output SKU column may repeat if a single
    # input matches multiple outputs (one-to-many). `rows_to_item_mappings`
    # reads by header name so this ordering is purely cosmetic — existing
    # sheets with the old order still read correctly.
    "Output SKU", "Input Key", "Confidence", "Match Reason", "Action",
]


def item_mappings_to_rows(mappings: list[ItemMapping]) -> list[list]:
    return [[m.output_sku, m.input_key, m.confidence, m.reason, m.action] for m in mappings]


def rows_to_item_mappings(rows: list[dict]) -> list[ItemMapping]:
    out: list[ItemMapping] = []
    for r in rows:
        ik = str(r.get("Input Key", "")).strip()
        if not ik:
            continue
        out.append(ItemMapping(
            input_key=ik,
            output_sku=str(r.get("Output SKU", "")).strip(),
            confidence=str(r.get("Confidence", "")).strip().upper(),
            reason=str(r.get("Match Reason", "")).strip(),
            action=str(r.get("Action", "")).strip().upper() or "SKIP",
        ))
    return out
