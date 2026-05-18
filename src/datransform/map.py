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
    fuzzy_cutoff: float = 0.7,
    fuzzy_name_cutoff: float = 0.8,
    allow_append: bool = False,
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
      5. Fuzzy fallback on normalized key — only triggers above the
         fuzzy_cutoff (default 0.7). → LOW, SKIP.
      6. No candidate → NEW, APPEND. Output SKU defaults to the input
         key as a placeholder; user can rename in the mapping sheet.
    """
    # ---- Case-insensitive column resolution ----
    # Some inputs use 'SUPPLIER REF' while outputs use 'supplier ref' etc.
    # Resolve each canonical name_col entry to whatever header actually
    # exists on each side. Without this, every name_col lookup misses.
    in_headers  = list(input_rows[0].keys())  if input_rows  else []
    out_headers = list(output_rows[0].keys()) if output_rows else []
    in_cols  = _resolve_columns(in_headers,  name_cols)   # {canonical: actual_header}
    out_cols = _resolve_columns(out_headers, name_cols)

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

        # 3b. Substring-prefix match on supplier ref — one-to-many.
        # Used when the INPUT is a model-level row (e.g. PIMS "1191-CH")
        # and the OUTPUT rows are SKU-level with the model encoded as a
        # prefix (products "1191-CH-SLCREA", "1191-CH-BERIV", ...). Emits
        # one ItemMapping PER matching output row so the user gets to see
        # / edit / SKIP each pair independently.
        substring_emitted = False
        if out_sup_ref_header is not None:
            # Candidate input values to try as the prefix substring:
            # the input key itself, and every input name_col value.
            candidates: list[tuple[str, str]] = [(input_key_col, norm_key)]
            for in_canon in name_cols:
                v = _norm(_g(in_row, in_cols, in_canon))
                if v and (in_canon, v) not in candidates:
                    candidates.append((in_canon, v))

            seen: set[str] = set()
            for label, val in candidates:
                if len(val) < 4:           # too short — false-positive prone
                    continue
                for r in output_rows:
                    sku_v = str(r.get(output_key_col, "") or "").strip()
                    if not sku_v or sku_v in seen:
                        continue
                    out_ref_v = _norm(r.get(out_sup_ref_header, ""))
                    if not out_ref_v or len(val) >= len(out_ref_v):
                        # Need the output ref to be STRICTLY longer than
                        # the input ref — otherwise this isn't a prefix
                        # match, it's an exact equality (handled above).
                        continue
                    if out_ref_v.startswith(val):
                        results.append(ItemMapping(
                            input_key=key,
                            output_sku=sku_v,
                            confidence="MEDIUM",
                            reason=(
                                f"prefix match: input {label!r} (norm {val!r}) "
                                f"⊂ output {out_sup_ref_header!r} (norm {out_ref_v!r})"
                            ),
                            action="UPDATE",
                        ))
                        seen.add(sku_v)
                        substring_emitted = True
                if substring_emitted:
                    # First candidate that produced matches wins — avoid
                    # piling on duplicates from a less-specific candidate.
                    break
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

        # 6. No candidate — APPEND-as-new only when explicitly enabled.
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
    "Input Key", "Output SKU", "Confidence", "Match Reason", "Action",
]


def item_mappings_to_rows(mappings: list[ItemMapping]) -> list[list]:
    return [[m.input_key, m.output_sku, m.confidence, m.reason, m.action] for m in mappings]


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
