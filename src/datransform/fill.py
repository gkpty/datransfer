"""Auto-fill missing data in a sheet by deducing values from rules.

Two-sheet flow (mirrors `datra map`):

  1. `Fill Rules - <Category>` — per-output-column rule definitions.
     - Auto-seeded on first run by `suggest_rules`, then preserved
       across dry-runs so user edits survive re-runs.
     - Two rule types:
         formula:<template>   substitute {col_name} placeholders from
                              the row, write into the output column.
         propagate:<group_col> for each row where the output column is
                              empty, find the majority non-empty value
                              among rows sharing the same `group_col`
                              value, propose that.

  2. `Fill Plan - <Category>` — one row per proposed cell fill.
     - Rebuilt every dry-run from the current data + current rules.
     - Each row shows row index + key, the current cell value, the
       proposed value, the rule's source, confidence, and an Action
       (FILL | SKIP). Edit Action or Proposed Value before --execute.

On --execute the source tab is upserted: for each FILL row in the plan,
the (row_index, output_col) cell is overwritten with the Proposed value.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

# Column-name heuristics for the auto-detector. Used to bias which
# columns are likely "group" candidates (anything containing one of
# these keywords) vs "target" candidates (everything else).
_GROUP_KEYWORDS = ("collection", "category", "type", "parent", "kind", "group")
_CODE_KEYWORDS  = ("code", "ref")

# Auto-detection thresholds.
_FORMULA_MATCH_CUTOFF      = 0.8   # ≥X% of existing rows must follow the formula
_PROPAGATE_CONSIST_CUTOFF  = 0.7   # ≥X% of groups must have a consistent value
_MIN_GROUP_SIZE_FOR_DETECT = 2     # ignore singleton groups when scoring


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------

@dataclass
class FillRule:
    output_col: str
    rule_type: str        # "formula" | "propagate" | ""
    rule: str             # template OR group_col name (depends on rule_type)
    apply_when: str       # "empty" | "always" (v1 honors only "empty")
    confidence: str       # HIGH | MEDIUM | LOW | "" (for auto-detected only)
    notes: str            # explanation of why this rule was auto-suggested


@dataclass
class FillProposal:
    row_index: int        # 1-based row in the source tab (matches Sheets row 2+ since row 1 is headers)
    sku: str              # row identifier for display only
    output_col: str
    current: str
    proposed: str
    source: str           # human-readable explanation
    confidence: str
    action: str           # FILL | SKIP


RULES_HEADERS = ["Output Column", "Rule Type", "Rule", "Apply When", "Confidence", "Notes"]
PLAN_HEADERS  = ["Row Index", "SKU", "Output Column", "Current", "Proposed", "Source", "Confidence", "Action"]


# ---------------------------------------------------------------------------
# Auto-detection
# ---------------------------------------------------------------------------

def _is_code_like(col: str) -> bool:
    return any(k in col.lower() for k in _CODE_KEYWORDS)


def _is_group_like(col: str) -> bool:
    return any(k in col.lower() for k in _GROUP_KEYWORDS)


def detect_formula_for_key(
    rows: list[dict], key_col: str, *,
    cutoff: float = _FORMULA_MATCH_CUTOFF,
) -> tuple[str, float] | None:
    """Find a pair of code-like columns whose `{X}-{Y}` concatenation
    matches the key column's value for at least `cutoff` fraction of
    rows that have all three populated. Returns the template string
    (e.g. `"{collection code}-{color code}"`) + match score, or None
    if no pair clears the bar.

    Bias: tries pairs in column order (left-to-right), so when multiple
    pairs are valid we pick the one that appears first in the headers."""
    if not rows:
        return None
    cols = list(rows[0].keys())
    code_cols = [c for c in cols if _is_code_like(c) and c != key_col]
    if len(code_cols) < 2:
        return None

    best: tuple[str, float] | None = None
    for i, x in enumerate(code_cols):
        for y in code_cols[i + 1:]:
            matches = total = 0
            for r in rows:
                k = str(r.get(key_col, "") or "").strip().lower()
                xv = str(r.get(x, "") or "").strip().lower()
                yv = str(r.get(y, "") or "").strip().lower()
                if not (k and xv and yv):
                    continue
                total += 1
                if k == f"{xv}-{yv}":
                    matches += 1
            if total >= 2:
                score = matches / total
                if score >= cutoff and (best is None or score > best[1]):
                    best = (f"{{{x}}}-{{{y}}}", score)
    return best


def detect_propagate_rule(
    rows: list[dict], target_col: str, group_candidates: list[str], *,
    consistency_cutoff: float = _PROPAGATE_CONSIST_CUTOFF,
) -> tuple[str, float] | None:
    """For one target column, find the best group column where the
    target's values are most consistent within groups. Returns the
    group column name + consistency score, or None if no group meets
    the bar.

    Consistency is the fraction of groups (size ≥ 2) where ALL non-empty
    target values are identical. Singleton groups don't tell us anything
    about consistency and are excluded from the denominator."""
    best: tuple[str, float] | None = None
    for group_col in group_candidates:
        if group_col == target_col:
            continue
        # Bucket non-empty (group, target) pairs.
        groups: dict[str, list[str]] = {}
        for r in rows:
            g = str(r.get(group_col, "") or "").strip()
            v = str(r.get(target_col, "") or "").strip()
            if g and v:
                groups.setdefault(g, []).append(v)
        if not groups:
            continue
        consistent = total = 0
        for vals in groups.values():
            if len(vals) < _MIN_GROUP_SIZE_FOR_DETECT:
                continue
            total += 1
            if len(set(vals)) == 1:
                consistent += 1
        if total < 2:
            # Not enough multi-row groups to make a confident judgment.
            continue
        score = consistent / total
        if score >= consistency_cutoff and (best is None or score > best[1]):
            best = (group_col, score)
    return best


def suggest_rules(rows: list[dict], *, key_col: str = "sku") -> list[FillRule]:
    """Generate a starter set of fill rules from the data.

    For every column in the input, emit one row. Columns with a confidently
    detectable pattern get a populated rule; the rest get blank rules
    (Output Column filled in only — Rule Type / Rule empty) so the user
    can fill them in by hand if they want."""
    if not rows:
        return []
    cols = list(rows[0].keys())
    rules: list[FillRule] = []
    handled: set[str] = set()

    # 1. Formula on the key column.
    if key_col in cols:
        formula = detect_formula_for_key(rows, key_col)
        if formula:
            template, score = formula
            rules.append(FillRule(
                output_col=key_col, rule_type="formula", rule=template,
                apply_when="empty",
                confidence="HIGH" if score >= 0.95 else "MEDIUM",
                notes=f"auto: {score:.0%} of existing rows follow this formula",
            ))
            handled.add(key_col)

    # 2. Propagate rules for non-key, non-group columns.
    group_candidates = [c for c in cols if _is_group_like(c)]
    for target in cols:
        if target in handled or target in group_candidates:
            continue
        propagate = detect_propagate_rule(rows, target, group_candidates)
        if propagate:
            group_col, score = propagate
            rules.append(FillRule(
                output_col=target, rule_type="propagate", rule=group_col,
                apply_when="empty",
                confidence="HIGH" if score >= 0.9 else "MEDIUM",
                notes=f"auto: {score:.0%} of {group_col!r} groups have a consistent value",
            ))
            handled.add(target)

    # 3. Blank rows for every other column, so the user has them all in
    #    the sheet ready to fill in manually if desired.
    for c in cols:
        if c in handled:
            continue
        rules.append(FillRule(
            output_col=c, rule_type="", rule="", apply_when="empty",
            confidence="", notes="",
        ))

    return rules


# ---------------------------------------------------------------------------
# Plan generation
# ---------------------------------------------------------------------------

_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")


def _apply_formula(template: str, row: dict) -> str:
    def _sub(m: re.Match) -> str:
        return str(row.get(m.group(1), "") or "")
    return _PLACEHOLDER_RE.sub(_sub, template)


def _formula_has_content(value: str) -> bool:
    """The formula produced a real string (not just leftover separator
    characters because all placeholders resolved to empty)."""
    return bool(re.search(r"[A-Za-z0-9]", value))


def build_plan(
    rows: list[dict], rules: list[FillRule], *,
    key_col: str = "sku",
) -> list[FillProposal]:
    """For each rule × row that satisfies the rule's `apply_when` clause,
    emit a FillProposal describing the cell that would be filled."""
    if not rows:
        return []

    proposals: list[FillProposal] = []

    # Pre-compute majority values per (group_col, group_value) for every
    # propagate rule, so we don't recompute for each target row.
    propagate_index: dict[tuple[str, str], dict[str, tuple[str, float]]] = {}
    # Mapping of (target_col, group_col) → {group_val: (majority_val, consistency)}
    for rule in rules:
        if rule.rule_type != "propagate" or not rule.rule:
            continue
        group_col, target = rule.rule, rule.output_col
        if (target, group_col) in propagate_index:
            continue
        bucket: dict[str, Counter] = {}
        for r in rows:
            g = str(r.get(group_col, "") or "").strip()
            v = str(r.get(target, "") or "").strip()
            if g and v:
                bucket.setdefault(g, Counter())[v] += 1
        per_group: dict[str, tuple[str, float]] = {}
        for g, counter in bucket.items():
            top_val, top_count = counter.most_common(1)[0]
            total = sum(counter.values())
            per_group[g] = (top_val, top_count / total)
        propagate_index[(target, group_col)] = per_group

    for rule in rules:
        if not rule.rule_type or not rule.rule:
            continue
        for i, r in enumerate(rows, start=1):
            current = str(r.get(rule.output_col, "") or "").strip()
            apply_when = (rule.apply_when or "empty").lower()
            if apply_when == "empty" and current:
                continue
            sku = str(r.get(key_col, "") or "").strip()

            if rule.rule_type == "formula":
                proposed = _apply_formula(rule.rule, r)
                if not _formula_has_content(proposed):
                    continue
                # Confidence inherits from rule, with a fallback.
                conf = rule.confidence or "MEDIUM"
                action = "FILL" if conf in ("HIGH", "MEDIUM") else "SKIP"
                proposals.append(FillProposal(
                    row_index=i, sku=sku, output_col=rule.output_col,
                    current=current, proposed=proposed,
                    source=f"formula: {rule.rule}",
                    confidence=conf, action=action,
                ))

            elif rule.rule_type == "propagate":
                group_col = rule.rule
                gval = str(r.get(group_col, "") or "").strip()
                if not gval:
                    # No group key for this row — can't propagate.
                    continue
                per_group = propagate_index.get((rule.output_col, group_col), {})
                hit = per_group.get(gval)
                if not hit:
                    continue
                majority_val, consistency = hit
                conf = (
                    "HIGH"   if consistency >= 0.95
                    else "MEDIUM" if consistency >= 0.7
                    else "LOW"
                )
                action = "FILL" if conf in ("HIGH", "MEDIUM") else "SKIP"
                proposals.append(FillProposal(
                    row_index=i, sku=sku, output_col=rule.output_col,
                    current=current, proposed=majority_val,
                    source=f"propagate by {group_col}={gval!r} "
                           f"({consistency:.0%} consistent across siblings)",
                    confidence=conf, action=action,
                ))

    return proposals


# ---------------------------------------------------------------------------
# Sheet round-trip helpers
# ---------------------------------------------------------------------------

def rules_to_rows(rules: list[FillRule]) -> list[list]:
    return [
        [r.output_col, r.rule_type, r.rule, r.apply_when, r.confidence, r.notes]
        for r in rules
    ]


def rows_to_rules(rows: list[dict]) -> list[FillRule]:
    out: list[FillRule] = []
    for r in rows:
        oc = str(r.get("Output Column", "")).strip()
        if not oc:
            continue
        out.append(FillRule(
            output_col=oc,
            rule_type=str(r.get("Rule Type", "")).strip().lower(),
            rule=str(r.get("Rule", "")).strip(),
            apply_when=str(r.get("Apply When", "empty")).strip().lower() or "empty",
            confidence=str(r.get("Confidence", "")).strip().upper(),
            notes=str(r.get("Notes", "")).strip(),
        ))
    return out


def plan_to_rows(proposals: list[FillProposal]) -> list[list]:
    return [
        [p.row_index, p.sku, p.output_col, p.current, p.proposed,
         p.source, p.confidence, p.action]
        for p in proposals
    ]


def rows_to_plan(rows: list[dict]) -> list[FillProposal]:
    out: list[FillProposal] = []
    for r in rows:
        try:
            idx = int(str(r.get("Row Index", 0) or 0))
        except ValueError:
            continue
        if idx <= 0:
            continue
        out.append(FillProposal(
            row_index=idx,
            sku=str(r.get("SKU", "")),
            output_col=str(r.get("Output Column", "")).strip(),
            current=str(r.get("Current", "")),
            proposed=str(r.get("Proposed", "")),
            source=str(r.get("Source", "")),
            confidence=str(r.get("Confidence", "")).strip().upper(),
            action=str(r.get("Action", "")).strip().upper() or "SKIP",
        ))
    return out
