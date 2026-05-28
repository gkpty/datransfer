"""Flatten multi-row product entries into one row per product.

Some supplier sheets use merged cells to group multiple sub-rows under a
single product header — e.g. a bed entry that spans 3 rows (headboard,
slats, mattress) where only the first row has the SKU and Name filled
in because the cells are merged downward. When read via gspread, the
follow-up rows come back with those cells blank.

For mapping we want one row per product. This module groups consecutive
rows by a "group-by" column (a non-empty value starts a new product;
empty rows continue the current one) and collapses each group:

  - join_cols          → values joined with "," (e.g. per-package CBM)
  - sum_cols           → values parsed as numbers and summed (e.g. net weight)
  - components_from/to → sub-row component names collected into a new
                         column (e.g. "Headboard, Slats, Mattress")

Pure-data; no Sheets I/O. The CLI command in `main.py` wires it up to
`read_rows` / `write_report`.
"""
from __future__ import annotations

import re


# Default regex for the "split dim + component" pass. Matches typical
# package-dimension shapes:
#   195*205CM, 195x205, 195 x 205 x 40 mm, 1200×800×600
# Component name is whatever surrounds the dim in the same cell —
# "195*205CM BED" → dim "195*205CM", component "BED".
# "MATTRESS-193*203CM" → dim "193*203CM", component "MATTRESS".
DEFAULT_DIM_REGEX = re.compile(
    r"\d+\s*[*xX×]\s*\d+(?:\s*[*xX×]\s*\d+)?\s*(?:CM|MM|M)?",
    re.IGNORECASE,
)


def _split_dim_and_component(
    value: object, *, dim_regex: re.Pattern[str] = DEFAULT_DIM_REGEX,
) -> tuple[str, str]:
    """Extract a dimension string from a combined cell value. Returns
    (dim, component) where `dim` is the matched dimension (or "" if
    nothing matched) and `component` is whatever surrounding text
    remained after removing the dim.

    Examples:
      "195*205CM BED"          → ("195*205CM", "BED")
      "MATTRESS-193*203CM"     → ("193*203CM", "MATTRESS")
      "120 x 80 x 40 cm slats" → ("120 x 80 x 40 cm", "slats")
      "Internal size"          → ("", "Internal size")   # no dim → all component
      ""                       → ("", "")

    Leading/trailing separators (`-`, `,`, whitespace) are stripped
    from the component so dashes between component and dim don't leak
    through.
    """
    s = str(value or "").strip()
    if not s:
        return "", ""
    m = dim_regex.search(s)
    if not m:
        return "", s
    dim = m.group(0).strip()
    component = (s[:m.start()] + s[m.end():]).strip()
    component = re.sub(r"^[-,\s]+|[-,\s]+$", "", component)
    return dim, component


def _parse_number(value: object) -> float | None:
    """Best-effort numeric parse — extracts the first signed-decimal in
    the string. Tolerant of unit suffixes like '50 kg' or '193cm'.
    Returns None when nothing parseable is found."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def _fmt_number(n: float) -> str:
    """Render a sum so integer totals don't print as '45.0'."""
    if n == int(n):
        return str(int(n))
    return f"{n:g}"


def flatten_grouped_rows(
    rows: list[dict],
    *,
    group_by_col: str,
    sum_cols: tuple[str, ...] = (),
    join_cols: tuple[str, ...] = (),
    components_from: str | None = None,
    components_to: str | None = None,
    extract_component_from: str | None = None,
    extract_component_regex: re.Pattern[str] | None = None,
    join_sep: str = ",",
) -> list[dict]:
    """Collapse merged-cell groups into one row per product.

    Grouping rule: a row whose `group_by_col` value is non-empty STARTS
    a new group. Subsequent rows whose `group_by_col` is empty continue
    the current group. Fully-empty rows are skipped.

    Aggregation:
      - For `sum_cols`: numbers parsed out of each sub-row and summed.
        Result replaces the head row's value, formatted as int when
        whole, float otherwise.
      - For `join_cols`: each sub-row's non-empty value is stripped of
        surrounding whitespace and collected, then joined with `join_sep`
        (default "," — no space). Duplicates within a group are preserved
        (a value may legitimately repeat across packages).
      - For `components_from` → `components_to`: each sub-row's value
        in `components_from` collected and joined into `components_to`.
        If `components_to == components_from`, the source column is
        overwritten in place; otherwise both columns end up populated
        (source has just the head value, target has the joined list).

    Orphan sub-rows (empty group key with no preceding head) are
    silently dropped — they can't belong to anything.
    """
    flat: list[dict] = []
    current: dict | None = None
    component_buffer: list[str] = []
    sum_buffers: dict[str, list[float]] = {}
    join_buffers: dict[str, list[str]] = {}

    dim_rx = extract_component_regex or DEFAULT_DIM_REGEX

    # When extracting components from a column we implicitly need to
    # join the dim-side of that column across sub-rows — otherwise the
    # head row's original combined value ("195*205CM BED") survives in
    # the output. Auto-add it to the join set so the caller doesn't
    # have to remember to.
    effective_join_cols: tuple[str, ...] = tuple(join_cols)
    if extract_component_from and extract_component_from not in effective_join_cols:
        effective_join_cols = effective_join_cols + (extract_component_from,)

    def _ingest_subrow(row: dict) -> None:
        """Pull sum / join / component values out of a row into the
        active group's buffers. Called for the head row AND for each
        follow-up sub-row, so the head's own values are included in the
        aggregates.

        When `extract_component_from` is set, the row's value in that
        column is split via regex into (dim, component): the dim
        replaces the cell's value (so the join_cols aggregation sees
        only the dim portion) and the component is appended to the
        components buffer. Sub-rows with no extractable dim — typical
        for label rows like "Internal size" or "US KING SIZE" — are
        skipped (no values reach the buffers) so they don't pollute
        the joined dimension list.
        """
        if extract_component_from:
            raw = str(row.get(extract_component_from, "") or "")
            dim, component = _split_dim_and_component(raw, dim_regex=dim_rx)
            if not dim and not component:
                return  # totally empty → nothing to ingest
            if not dim:
                # Label-only sub-row (e.g. "Internal size"). Don't
                # propagate to the join_cols / components — would just
                # add noise — and don't touch sum/join for this row.
                return
            # Rewrite the row's value for downstream join_cols logic so
            # we only join clean dim strings.
            row = dict(row)
            row[extract_component_from] = dim
            if component:
                component_buffer.append(component)

        if components_from:
            v = str(row.get(components_from, "") or "").strip()
            if v:
                component_buffer.append(v)
        for c in sum_cols:
            n = _parse_number(row.get(c, ""))
            if n is not None:
                sum_buffers[c].append(n)
        for c in effective_join_cols:
            v = str(row.get(c, "") or "").strip()
            if v:
                join_buffers[c].append(v)

    def _flush() -> None:
        nonlocal current
        if current is None:
            return
        if components_to:
            # Always set components_to — even to empty — so the column
            # appears in output consistently. Joined value overwrites
            # whatever the head row had there.
            current[components_to] = join_sep.join(component_buffer)
        for col, vals in sum_buffers.items():
            if vals:
                current[col] = _fmt_number(sum(vals))
            # else: keep head row's value as-is
        for col, vals in join_buffers.items():
            if vals:
                current[col] = join_sep.join(vals)
        flat.append(current)
        current = None

    for row in rows:
        # Skip fully-empty rows so a stray blank between products doesn't
        # accidentally flush + leave an empty group.
        if not any(str(v or "").strip() for v in row.values()):
            continue

        key = str(row.get(group_by_col, "") or "").strip()
        is_group_head = bool(key)

        if is_group_head:
            _flush()
            current = dict(row)
            component_buffer = []
            sum_buffers = {c: [] for c in sum_cols}
            join_buffers = {c: [] for c in effective_join_cols}
            _ingest_subrow(row)
        else:
            if current is None:
                # Sub-row with no parent — happens if the sheet starts
                # with blank-key rows. Drop silently.
                continue
            _ingest_subrow(row)

    _flush()
    return flat
