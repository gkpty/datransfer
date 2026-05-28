"""datransform CLI entrypoint.

A starter with one command (`inspect`) that proves the asset_sdk
integration works end-to-end: reads from the master sheet and prints
a summary. Build new commands here for whatever onboarding /
transformation flows you need.

Style matches asset_pipeline's CLI — typer + rich, dotenv-loaded
environment, env-var-driven Drive/Sheets IDs.
"""
from __future__ import annotations

import os
from typing import Optional

import typer
from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table

load_dotenv()

console = Console()
app = typer.Typer(
    name="datra",
    help="datra — populate / transform the master product spreadsheet "
         "that asset_pipeline reads from. (Package name: datransform; "
         "CLI command: datra.)",
)


@app.command()
def inspect(
    sheet_id: str = typer.Option(
        ..., envvar="GOOGLE_SHEETS_MASTER_ID",
        help="Google Sheets file ID of the master spreadsheet.",
    ),
    tab: str = typer.Option(
        "products", "--tab",
        help="Tab name to inspect (default: products).",
    ),
    limit: int = typer.Option(
        5, "--limit", "-n",
        help="How many sample rows to print (default: 5).",
    ),
) -> None:
    """
    Smoke test: read the master sheet, print the spreadsheet title,
    the column headers, the row count, and a sample of rows. Useful
    as a first run to confirm auth and env are wired up correctly.
    """
    from datransform.sheets import get_spreadsheet_title, read_rows

    title = get_spreadsheet_title(sheet_id)
    rows = read_rows(sheet_id, tab)
    console.print(f"[bold]Spreadsheet:[/bold] {title}")
    console.print(f"[bold]Tab:[/bold] {tab}  —  {len(rows)} row(s)")

    if not rows:
        console.print("[yellow]Tab is empty.[/yellow]")
        return

    headers = list(rows[0].keys())
    console.print(f"[bold]Columns ({len(headers)}):[/bold] {', '.join(headers)}\n")

    sample = rows[: max(0, limit)]
    if not sample:
        return

    table = Table(title=f"First {len(sample)} row(s)")
    # Cap displayed columns so the table fits a terminal width.
    show_cols = headers[:6]
    for h in show_cols:
        table.add_column(h, overflow="fold")
    if len(headers) > len(show_cols):
        table.add_column(f"… (+{len(headers) - len(show_cols)} more)")
    for r in sample:
        cells = [str(r.get(h, "") or "")[:60] for h in show_cols]
        if len(headers) > len(show_cols):
            cells.append("…")
        table.add_row(*cells)
    console.print(table)


@app.command("map")
def map_cmd(
    input_tab: str = typer.Option(
        ..., "--input", "--input-tab",
        help="Source tab name. Read from --input-sheet (defaults to the master "
             "spreadsheet — GOOGLE_SHEETS_MASTER_ID). `--input` is the short form.",
    ),
    output_tab: str = typer.Option(
        ..., "--output", "--output-tab",
        help="Destination tab name. Rows are upserted by Output SKU on --execute. "
             "`--output` is the short form.",
    ),
    category: Optional[str] = typer.Option(
        None, "--category",
        help="Used to name the two mapping sheets that get written: "
             "'Map Columns - <Category>' and 'Map Items - <Category>'. "
             "Defaults to a title-cased version of --output (so "
             "--output upholstery → 'Map Columns - Upholstery').",
    ),
    input_sheet: Optional[str] = typer.Option(
        None, "--input-sheet",
        help="Spreadsheet ID for the input tab. Defaults to the master "
             "(GOOGLE_SHEETS_MASTER_ID env var).",
    ),
    output_sheet: Optional[str] = typer.Option(
        None, "--output-sheet",
        help="Spreadsheet ID for the output tab (also where the mapping sheets "
             "live). Defaults to the master.",
    ),
    sheet_id: str = typer.Option(
        ..., envvar="GOOGLE_SHEETS_MASTER_ID",
        help="Master spreadsheet ID — used as the default for --input-sheet "
             "and --output-sheet when those aren't passed.",
    ),
    input_key: Optional[str] = typer.Option(
        None, "--input-key",
        help="Column header in the INPUT tab that identifies each item. "
             "If not passed, auto-detect from [sku, code, id, name] "
             "(case-insensitive). Item-matcher uses this as the primary "
             "signal when looking for the equivalent output row.",
    ),
    output_key: Optional[str] = typer.Option(
        None, "--output-key",
        help="Column header in the OUTPUT tab that identifies each item. "
             "If not passed, auto-detect from [sku, code, id, name].",
    ),
    allow_append: bool = typer.Option(
        False, "--allow-append",
        help="When set, input rows with no acceptable match in the output get "
             "action=APPEND (added as new rows on --execute). When omitted "
             "(default), unmatched rows get action=SKIP — safer for typo-prone "
             "inputs where you'd rather miss a match than silently create a "
             "duplicate. You can always flip individual rows' Action cell from "
             "SKIP to APPEND in the mapping sheet before --execute.",
    ),
    input_ref_col: Optional[str] = typer.Option(
        None, "--input-ref-col", "--ref-col",
        help="Column header in the INPUT tab that holds the supplier reference. "
             "Used in addition to the input key as a fuzzy-match signal against "
             "the output's supplier ref / name / description / sku columns. "
             "Pass this when the input column isn't called 'supplier ref' / "
             "'supplier_ref' / 'supplier_reference'.",
    ),
    supplier: Optional[str] = typer.Option(
        None, "--supplier",
        help="Filter OUTPUT rows to only those whose Supplier column equals "
             "this value (case-insensitive). Narrows the search space so we "
             "can afford a much more aggressive (super-fuzzy) match — useful "
             "when input refs and output identifiers don't share a clean "
             "encoding. Setting this implicitly enables --super-fuzzy.",
    ),
    super_fuzzy: bool = typer.Option(
        False, "--super-fuzzy",
        help="Drop cutoffs and margins on the fuzzy passes, and enable a "
             "shared-token last-ditch pass. Noisy by design — only use after "
             "narrowing the output set (e.g. with --supplier). Implicitly "
             "enabled by --supplier.",
    ),
    reverse: bool = typer.Option(
        False, "--reverse", "--by-output",
        help="Drive the item map by OUTPUT rows instead of INPUT rows: one "
             "row per output SKU in the Map Items sheet, with a suggested "
             "input key (or blank if no match). Useful with --supplier to "
             "produce a checklist of one supplier's products vs whatever in "
             "the input maps to them. Unmatched rows get action=SKIP — fill "
             "them in by hand before --execute.",
    ),
    decode_sku: bool = typer.Option(
        True, "--decode-sku/--no-decode-sku",
        help="Expand SKU abbreviations (e.g. 'OT' → 'ottoman', '1LA' → "
             "'1 seater left arm') as an extra fuzzy-match signal. Built-in "
             "decoder lives in datransform.map.DEFAULT_SKU_DECODER — extend "
             "there for your catalog. Disable with --no-decode-sku.",
    ),
    ai: bool = typer.Option(
        False, "--ai",
        help="Run a Claude refinement pass after fuzzy matching. Only LOW / "
             "NEW / empty-Input-Key rows are sent to the model — HIGH and "
             "MEDIUM fuzzy hits pass through unchanged. Picks are capped at "
             "MEDIUM confidence and prefixed 'ai:' in Match Reason so you can "
             "spot them. Requires ANTHROPIC_API_KEY.",
    ),
    ai_model: str = typer.Option(
        "claude-sonnet-4-6", "--ai-model",
        help="Anthropic model for --ai refinement. Sonnet 4.6 is the cost / "
             "quality sweet spot for this task; Opus 4.7 if you want max "
             "quality and don't mind the spend.",
    ),
    execute: bool = typer.Option(
        False, "--execute",
        help="Read the (possibly edited) mapping sheets and apply them to the "
             "output tab. Omit for a dry run that just writes mapping sheets.",
    ),
) -> None:
    """
    Map an input tab to an output tab through two editable mapping sheets:

      1. Map Columns - <Category>   — per OUTPUT column, the input column
         (auto-suggested by name similarity) + optional transform spec
         (python:<expr> | regex:<pat> -> <repl> | upper/lower/strip/title).
      2. Map Items - <Category>     — per INPUT row, the matched OUTPUT
         SKU (auto-suggested by multi-signal fuzzy matching across SKU,
         name, supplier ref) + UPDATE/APPEND/SKIP action.

    Dry run writes both mapping sheets. Edit them in Google Sheets, then
    re-run with --execute to upsert the output tab (UPDATE existing,
    APPEND new). HIGH confidence rows are usually safe to commit as-is;
    MEDIUM and below want a human eyeball before --execute.
    """
    from datransform.sheets import read_rows, write_report
    from datransform.map import (
        suggest_column_mappings, suggest_item_mappings,
        suggest_item_mappings_reverse,
        ai_refine_mappings,
        apply_transform,
        column_mappings_to_rows, rows_to_column_mappings,
        item_mappings_to_rows,  rows_to_item_mappings,
        COLUMNS_HEADERS, ITEMS_HEADERS,
        DEFAULT_SKU_DECODER,
    )

    _in_sheet  = input_sheet  or sheet_id
    _out_sheet = output_sheet or sheet_id
    # Mapping-sheet names are derived from --output unless --category is
    # explicitly passed. So `--output upholstery` → 'Map Columns - Upholstery'.
    _category = category or output_tab.replace("_", " ").replace("-", " ").title()
    columns_tab = f"Map Columns - {_category}"
    items_tab   = f"Map Items - {_category}"

    # Always read input + output tabs — both flows (dry-run and execute) need them.
    console.print(f"Reading [bold]{input_tab}[/bold] from input sheet…")
    input_rows = read_rows(_in_sheet, input_tab)
    console.print(f"  → {len(input_rows)} row(s)")
    console.print(f"Reading [bold]{output_tab}[/bold] from output sheet…")
    output_rows = read_rows(_out_sheet, output_tab)
    console.print(f"  → {len(output_rows)} row(s)")

    if not input_rows:
        raise typer.BadParameter(f"input tab {input_tab!r} is empty")
    input_cols  = list(input_rows[0].keys())
    output_cols = list(output_rows[0].keys()) if output_rows else []
    if not output_cols:
        raise typer.BadParameter(
            f"output tab {output_tab!r} has no header row — can't auto-map columns. "
            "Add at least a header row to the destination tab first."
        )

    # --supplier filter: narrow the output rows to only those whose
    # 'Supplier' column matches the requested value (case-insensitive).
    # When active we also flip on --super-fuzzy automatically since the
    # whole point of narrowing is to afford more aggressive matching.
    #
    # DRY-RUN ONLY. This filter purely narrows the *matcher's* search
    # space when building the Map Items sheet. It must NOT run during
    # --execute: the execute path infers each output row's sheet position
    # from its index in `output_rows` (sheet_row = idx + 2). Filtering
    # would renumber that index, so matched SKUs would be written to
    # rows 2, 3, 4… from the top instead of their real positions. Execute
    # is driven entirely by the Map Items sheet's Output SKU + Action
    # columns, so it has no need to narrow by supplier anyway.
    if supplier and not execute:
        supplier_header = next(
            (c for c in output_cols if c.strip().lower() == "supplier"), None,
        )
        if supplier_header is None:
            raise typer.BadParameter(
                f"--supplier passed but no 'Supplier' column in output tab "
                f"{output_tab!r}; columns are: {output_cols}"
            )
        want = supplier.strip().lower()
        filtered = [
            r for r in output_rows
            if str(r.get(supplier_header, "") or "").strip().lower() == want
        ]
        console.print(
            f"  [dim]--supplier {supplier!r}: {len(filtered)}/{len(output_rows)} "
            f"output rows match[/dim]"
        )
        if not filtered:
            raise typer.BadParameter(
                f"no output rows with Supplier == {supplier!r} — check spelling "
                "or drop the --supplier flag."
            )
        output_rows = filtered
        # When narrowing to one supplier the natural intent is "give me a
        # checklist of THIS supplier's products, one row each, with the
        # best input source for each" — i.e. reverse iteration + super
        # fuzzy. Honor both as implicit defaults; user can still override
        # by passing the flags explicitly elsewhere.
        super_fuzzy = True
        reverse = True

    # Auto-detect the input / output key columns when not passed. The
    # detector tries common header names in priority order and falls back
    # to the first column. Case-insensitive match.
    def _detect_key(cols: list[str], explicit: Optional[str], side: str) -> str:
        if explicit:
            # User picked something — trust them, but warn if it's missing.
            actual = next((c for c in cols if c.lower() == explicit.lower()), None)
            if actual is None:
                console.print(
                    f"  [yellow]warn[/yellow] --{side}-key {explicit!r} not in "
                    f"{side} columns {cols!r}; auto-detecting instead"
                )
            else:
                return actual
        for cand in (
            "sku", "code", "id",
            "supplier ref", "supplier_ref", "supplier_reference",
            "model no.", "model_no", "model",
            "name",
        ):
            actual = next((c for c in cols if c.lower() == cand.lower()), None)
            if actual:
                console.print(f"  [dim]auto-detected {side} key: {actual!r}[/dim]")
                return actual
        # Last resort: first column.
        first = cols[0]
        console.print(
            f"  [yellow]warn[/yellow] no obvious key column in {side}; "
            f"falling back to first column {first!r}"
        )
        return first

    _input_key  = _detect_key(input_cols,  input_key,  "input")
    _output_key = _detect_key(output_cols, output_key, "output")

    # Defensive: if the resolved input key produces zero non-empty values
    # across the whole input tab, the matcher would silently skip every
    # row. Catch this loudly with a hint about --input-key.
    non_empty_keys = sum(1 for r in input_rows if str(r.get(_input_key, "") or "").strip())
    if non_empty_keys == 0:
        raise typer.BadParameter(
            f"all {len(input_rows)} input rows have empty {_input_key!r} — the "
            f"item matcher would skip everything. Pass --input-key with the "
            f"actual identifier column. Input columns are: {input_cols}"
        )
    if non_empty_keys < len(input_rows) * 0.5:
        console.print(
            f"  [yellow]warn[/yellow] only {non_empty_keys}/{len(input_rows)} "
            f"input rows have a non-empty {_input_key!r} — many rows will be "
            "silently skipped. Consider --input-key with a more populated column."
        )

    if not execute:
        # ------- DRY RUN: write the two mapping sheets -------
        col_maps = suggest_column_mappings(input_cols, output_cols)
        _matcher = suggest_item_mappings_reverse if reverse else suggest_item_mappings
        _decoder = DEFAULT_SKU_DECODER if decode_sku else None
        _kwargs: dict = dict(
            input_key_col=_input_key, output_key_col=_output_key,
            input_supplier_ref_col=input_ref_col,
            super_fuzzy=super_fuzzy,
            sku_decoder=_decoder,
        )
        if not reverse:
            _kwargs["allow_append"] = allow_append
        item_maps = _matcher(input_rows, output_rows, **_kwargs)

        # Resolve the latest-shipment-id column on the output side (if any)
        # so we can surface it in the Map Items sheet as extra context for
        # the human reviewer. Multiple canonical spellings are tried.
        shipment_header: Optional[str] = None
        for canon in (
            "latest shipment id", "latest_shipment_id",
            "last shipment id", "last_shipment_id",
            "shipment id", "shipment_id",
        ):
            shipment_header = next(
                (c for c in output_cols if c.strip().lower() == canon),
                None,
            )
            if shipment_header:
                break
        sku_to_shipment: dict[str, str] = {}
        if shipment_header:
            for r in output_rows:
                sku_v = str(r.get(_output_key, "") or "").strip()
                if sku_v:
                    sku_to_shipment[sku_v] = str(r.get(shipment_header, "") or "").strip()

        if ai:
            console.print(
                f"[bold]AI refinement[/bold] ({ai_model}) — "
                "processing LOW / NEW / unmatched rows…"
            )
            def _ai_progress(done: int, total: int) -> None:
                console.print(f"  [dim]ai: {done}/{total}[/dim]")
            extra_cols = (shipment_header,) if shipment_header else ()
            item_maps = ai_refine_mappings(
                item_maps, input_rows, output_rows,
                input_key_col=_input_key, output_key_col=_output_key,
                model=ai_model,
                sku_decoder=_decoder,
                extra_output_cols=extra_cols,
                progress_cb=_ai_progress,
            )

        # Render Map Items with the optional shipment-ID column slotted
        # between Output SKU (col 1) and Input Key (col 2). When no
        # shipment column exists we fall back to the base schema.
        if shipment_header:
            items_headers_out = (
                [ITEMS_HEADERS[0], "Latest Shipment ID"] + list(ITEMS_HEADERS[1:])
            )
            base_rows = item_mappings_to_rows(item_maps)
            items_rows_out = [
                [r[0], sku_to_shipment.get(m.output_sku, "")] + r[1:]
                for r, m in zip(base_rows, item_maps)
            ]
        else:
            items_headers_out = list(ITEMS_HEADERS)
            items_rows_out = item_mappings_to_rows(item_maps)

        write_report(_out_sheet, columns_tab, COLUMNS_HEADERS, column_mappings_to_rows(col_maps))
        write_report(_out_sheet, items_tab,   items_headers_out, items_rows_out)

        # Summary
        from collections import Counter
        col_conf = Counter(m.confidence for m in col_maps)
        item_conf = Counter(m.confidence for m in item_maps)
        item_action = Counter(m.action for m in item_maps)

        console.print()
        console.print("[bold]Dry run complete[/bold]")
        console.print(f"  • Wrote [bold]{columns_tab}[/bold] ({len(col_maps)} output column(s))")
        console.print(f"    confidence: " + ", ".join(f"{c}={n}" for c, n in col_conf.items()))
        console.print(f"  • Wrote [bold]{items_tab}[/bold]   ({len(item_maps)} input row(s))")
        console.print(f"    confidence: " + ", ".join(f"{c}={n}" for c, n in item_conf.items()))
        console.print(f"    action:     " + ", ".join(f"{a}={n}" for a, n in item_action.items()))
        console.print(
            "\nReview the two mapping sheets in Sheets, edit any cells you want "
            "(especially MEDIUM / LOW / NEW), then re-run with --execute."
        )
        return

    # ------- EXECUTE: read the mapping sheets + upsert the output tab -------
    if supplier:
        console.print(
            f"  [dim]--supplier {supplier!r} ignored on --execute: writes target "
            "the rows named in the Map Items sheet, not a supplier subset.[/dim]"
        )
    console.print(f"Reading column mapping from [bold]{columns_tab}[/bold]…")
    col_rows  = read_rows(_out_sheet, columns_tab)
    console.print(f"Reading item mapping from   [bold]{items_tab}[/bold]…")
    item_rows = read_rows(_out_sheet, items_tab)

    col_maps  = rows_to_column_mappings(col_rows)
    item_maps = rows_to_item_mappings(item_rows)
    if not col_maps:
        raise typer.BadParameter(
            f"no rows found in column mapping tab {columns_tab!r} — run the "
            "dry-run first (drop --execute) to generate it."
        )
    if not item_maps:
        raise typer.BadParameter(
            f"no rows found in item mapping tab {items_tab!r} — run the dry-run "
            "first to generate it."
        )

    # Active column mappings = anything with an Input Column OR a Transform.
    # Transform-only rows let the user concatenate multiple input columns
    # into one output cell via `template:` / `python:` — the Input Column
    # cell can be left blank for those (the row dict is used instead).
    active_cols = [m for m in col_maps if m.input_col or m.transform]
    console.print(
        f"  → {len(col_maps)} column mapping(s) "
        f"({len(active_cols)} active, {len(col_maps) - len(active_cols)} blank = skip)"
    )

    # Index input rows by input key for fast row-level lookups.
    in_by_key: dict[str, dict] = {
        str(r.get(_input_key, "") or "").strip(): r
        for r in input_rows
        if str(r.get(_input_key, "") or "").strip()
    }
    out_by_sku: dict[str, int] = {
        str(r.get(_output_key, "") or "").strip(): i
        for i, r in enumerate(output_rows)
        if str(r.get(_output_key, "") or "").strip()
    }

    # Collect targeted writes — list of (sheet_row_1based, sheet_col_1based, value).
    # CRITICAL: we never touch a cell we didn't explicitly map, so existing
    # formulas, formatting, and untouched columns are preserved verbatim.
    # Sheet row N+2 corresponds to read_rows(...)[N] because row 1 is headers.
    from datransform.sheets import upsert_cells
    col_to_sheet_col: dict[str, int] = {c: i + 1 for i, c in enumerate(output_cols)}

    cell_updates: list[tuple[int, int, object]] = []
    appended: list[list] = []
    update_n = append_n = skip_n = err_n = 0

    for im in item_maps:
        action = im.action.upper()
        if action == "SKIP":
            skip_n += 1
            continue
        in_row = in_by_key.get(im.input_key)
        if in_row is None:
            console.print(f"  [yellow]warn[/yellow] {im.input_key}: input row not found, skipping")
            err_n += 1
            continue
        # Build the column-mapped subset for this row.
        mapped_cells: dict[str, str] = {}
        for cm in active_cols:
            raw_value = in_row.get(cm.input_col, "") if cm.input_col else ""
            try:
                mapped_cells[cm.output_col] = apply_transform(
                    raw_value, cm.transform, row=in_row,
                )
            except ValueError as exc:
                console.print(
                    f"  [red]err[/red] {im.input_key} → {cm.output_col}: {exc}"
                )
                mapped_cells[cm.output_col] = ""
                err_n += 1

        if action == "UPDATE":
            if im.output_sku not in out_by_sku:
                console.print(
                    f"  [yellow]warn[/yellow] {im.input_key}: UPDATE target {im.output_sku!r} "
                    "not in output — falling back to APPEND"
                )
                action = "APPEND"
            else:
                idx = out_by_sku[im.output_sku]
                sheet_row = idx + 2  # +1 for header, +1 for 1-based
                for col_name, value in mapped_cells.items():
                    sheet_col = col_to_sheet_col.get(col_name)
                    if sheet_col:
                        cell_updates.append((sheet_row, sheet_col, value))
                update_n += 1

        if action == "APPEND":
            # New row: pad to the full output_cols width so column positions
            # are right. Unmapped cells get empty string (Sheets leaves them
            # blank; any existing column-spanning array formulas keep working).
            new_row = ["" for _ in output_cols]
            for col_name, value in mapped_cells.items():
                pos = col_to_sheet_col.get(col_name)
                if pos:
                    new_row[pos - 1] = value
            # Ensure the output key is set (use the mapping's output_sku
            # if active_cols didn't already set it).
            key_pos = col_to_sheet_col.get(_output_key)
            if key_pos and not new_row[key_pos - 1]:
                new_row[key_pos - 1] = im.output_sku
            appended.append(new_row)
            append_n += 1

    n_cells, n_appended = upsert_cells(
        _out_sheet, output_tab,
        cell_updates=cell_updates,
        appended_rows=appended,
    )

    console.print()
    console.print(
        f"[bold]Execute complete[/bold] — "
        f"{update_n} updated ({n_cells} cells), {append_n} appended, "
        f"{skip_n} skipped, {err_n} cell-level error(s). "
        f"Existing formulas / untouched columns in '{output_tab}' preserved."
    )


@app.command("fill")
def fill_cmd(
    tab: str = typer.Option(
        ..., "--tab", "--input",
        help="Tab to auto-fill. The plan and rules sheets are derived from this name "
             "(or from --category when passed).",
    ),
    category: Optional[str] = typer.Option(
        None, "--category",
        help="Used to name the two helper sheets: 'Fill Rules - <Category>' and "
             "'Fill Plan - <Category>'. Defaults to a title-cased version of --tab.",
    ),
    sheet_id: str = typer.Option(
        ..., envvar="GOOGLE_SHEETS_MASTER_ID",
        help="Master spreadsheet ID — used as the default location for all three sheets.",
    ),
    key_col: Optional[str] = typer.Option(
        None, "--key-col",
        help="Column header that identifies each row (used to label proposals and as the "
             "target of formula rules). Auto-detects from [sku, code, id, name] when omitted.",
    ),
    execute: bool = typer.Option(
        False, "--execute",
        help="Read the Fill Plan and apply every Action=FILL row to the source tab. "
             "Omit for a dry run that writes / refreshes the rules + plan sheets.",
    ),
) -> None:
    """
    Auto-fill missing data in a sheet by deducing values from rules.

    Two rule types live in `Fill Rules - <Category>`:

      formula:<template>     {col_name} placeholders are substituted from
                             each row. E.g. `{collection code}-{color code}`
                             rebuilds a missing SKU from its parts.

      propagate:<group_col>  For each row where the output column is empty,
                             find sibling rows sharing the same `group_col`
                             value, take the majority non-empty value, fill
                             the empty cell with it. E.g. propagate `supplier`
                             by `collection code` — every row in a collection
                             gets the same supplier.

    Dry-run flow:
      1. If Fill Rules tab doesn't exist, auto-detect rules from the data and
         write a starter sheet. Detected rules: formula on the key column
         when {X}-{Y} matches ≥80% of existing rows; propagate on columns
         that are ≥70% consistent within group-like columns (collection /
         category / type / parent / kind).
      2. If Fill Rules already exists, use it verbatim — your edits survive.
      3. (Re)build Fill Plan from current data + rules.

    Edit either sheet in Google Sheets, then re-run with --execute to apply
    the plan.
    """
    from datransform.sheets import read_rows, write_report
    from datransform.fill import (
        suggest_rules, build_plan,
        rules_to_rows, rows_to_rules,
        plan_to_rows, rows_to_plan,
        RULES_HEADERS, PLAN_HEADERS,
    )
    import gspread

    _category = category or tab.replace("_", " ").replace("-", " ").title()
    rules_tab = f"Fill Rules - {_category}"
    plan_tab  = f"Fill Plan - {_category}"

    console.print(f"Reading [bold]{tab}[/bold]…")
    rows = read_rows(sheet_id, tab)
    if not rows:
        raise typer.BadParameter(f"tab {tab!r} is empty")
    cols = list(rows[0].keys())
    console.print(f"  → {len(rows)} row(s), {len(cols)} column(s)")

    # Auto-detect key column when not passed (matches the map command's logic).
    def _detect_key(headers: list[str], explicit: Optional[str]) -> str:
        if explicit:
            actual = next((c for c in headers if c.lower() == explicit.lower()), None)
            if actual:
                return actual
            console.print(
                f"  [yellow]warn[/yellow] --key-col {explicit!r} not in headers; "
                "auto-detecting instead"
            )
        for cand in ("sku", "code", "id", "name"):
            actual = next((c for c in headers if c.lower() == cand.lower()), None)
            if actual:
                console.print(f"  [dim]auto-detected key column: {actual!r}[/dim]")
                return actual
        return headers[0]

    _key = _detect_key(cols, key_col)

    if not execute:
        # ----- DRY RUN -----
        # Preserve existing rules if present; otherwise auto-suggest + write.
        try:
            existing = read_rows(sheet_id, rules_tab)
            if existing:
                rules = rows_to_rules(existing)
                console.print(f"  loaded {len(rules)} rule(s) from existing [bold]{rules_tab}[/bold]")
            else:
                rules = suggest_rules(rows, key_col=_key)
                write_report(sheet_id, rules_tab, RULES_HEADERS, rules_to_rows(rules))
                console.print(f"  auto-detected starter rules → [bold]{rules_tab}[/bold]")
        except gspread.exceptions.WorksheetNotFound:
            rules = suggest_rules(rows, key_col=_key)
            write_report(sheet_id, rules_tab, RULES_HEADERS, rules_to_rows(rules))
            console.print(f"  no existing rules tab → auto-detected + wrote [bold]{rules_tab}[/bold]")

        # Always rebuild the plan from current data + current rules.
        proposals = build_plan(rows, rules, key_col=_key)
        write_report(sheet_id, plan_tab, PLAN_HEADERS, plan_to_rows(proposals))

        from collections import Counter
        active_rules = sum(1 for r in rules if r.rule_type and r.rule)
        rule_kinds = Counter(r.rule_type for r in rules if r.rule_type and r.rule)
        action_kinds = Counter(p.action for p in proposals)
        conf_kinds = Counter(p.confidence for p in proposals)

        console.print()
        console.print("[bold]Dry run complete[/bold]")
        console.print(
            f"  • Rules:    {active_rules} active / {len(rules)} total  "
            f"({dict(rule_kinds)})"
        )
        console.print(
            f"  • Plan:     {len(proposals)} cell(s) "
            f"({dict(action_kinds)}, conf {dict(conf_kinds)}) "
            f"→ [bold]{plan_tab}[/bold]"
        )
        console.print(
            f"\nReview {rules_tab!r} (rules) and {plan_tab!r} (cell-level "
            "proposals), edit as needed, then re-run with --execute."
        )
        return

    # ----- EXECUTE -----
    console.print(f"Reading plan from [bold]{plan_tab}[/bold]…")
    plan_rows = read_rows(sheet_id, plan_tab)
    proposals = rows_to_plan(plan_rows)
    if not proposals:
        raise typer.BadParameter(
            f"no rows in {plan_tab!r} — run the dry-run (drop --execute) "
            "first to generate it."
        )

    # Group fills by row_index, dropping SKIPs. If the user edited Proposed
    # values in the plan sheet, those edits flow through.
    fills_by_row: dict[int, dict[str, str]] = {}
    fill_n = skip_n = 0
    for p in proposals:
        if p.action != "FILL":
            skip_n += 1
            continue
        if p.row_index <= 0 or p.row_index > len(rows):
            console.print(
                f"  [yellow]warn[/yellow] row {p.row_index} out of range, skipping"
            )
            continue
        fills_by_row.setdefault(p.row_index, {})[p.output_col] = p.proposed
        fill_n += 1

    if not fills_by_row:
        console.print(f"[yellow]Nothing to fill[/yellow] ({skip_n} SKIP rows in plan).")
        return

    # Apply via targeted cell writes — PRESERVES formulas and any other
    # cells we're not explicitly filling. Never clears the tab.
    from datransform.sheets import upsert_cells

    col_to_sheet_col: dict[str, int] = {c: i + 1 for i, c in enumerate(cols)}
    cell_updates: list[tuple[int, int, object]] = []
    unknown_cols: set[str] = set()
    for row_idx, fills in fills_by_row.items():
        sheet_row = row_idx + 1  # +1 for header (row 1)
        for col_name, value in fills.items():
            sheet_col = col_to_sheet_col.get(col_name)
            if not sheet_col:
                unknown_cols.add(col_name)
                continue
            cell_updates.append((sheet_row, sheet_col, value))

    if unknown_cols:
        console.print(
            f"  [yellow]warn[/yellow] unknown output column(s) in plan, "
            f"skipping: {sorted(unknown_cols)}"
        )

    n_cells, _ = upsert_cells(
        sheet_id, tab,
        cell_updates=cell_updates,
        appended_rows=None,
    )

    console.print()
    console.print(
        f"[bold]Execute complete[/bold] — {n_cells} cell(s) updated across "
        f"{len(fills_by_row)} row(s); {skip_n} skipped. "
        f"Source tab '{tab}' (formulas preserved)."
    )


@app.command("unmerge")
def unmerge_cmd(
    input_tab: str = typer.Option(
        ..., "--input", "--input-tab",
        help="Tab to read. Rows where the group-by column is blank are "
             "treated as continuations of the previous product (i.e. they "
             "were merged cells in the source).",
    ),
    output_tab: Optional[str] = typer.Option(
        None, "--output", "--output-tab",
        help="Tab to write the flattened result to. Defaults to "
             "'<input>_flat'. Will be cleared + rewritten — use a fresh "
             "name if you don't want to clobber an existing tab.",
    ),
    sheet_id: str = typer.Option(
        ..., envvar="GOOGLE_SHEETS_MASTER_ID",
        help="Spreadsheet ID. Defaults from GOOGLE_SHEETS_MASTER_ID.",
    ),
    input_sheet: Optional[str] = typer.Option(
        None, "--input-sheet",
        help="Spreadsheet ID for the input tab (defaults to the master).",
    ),
    output_sheet: Optional[str] = typer.Option(
        None, "--output-sheet",
        help="Spreadsheet ID for the output tab (defaults to the master).",
    ),
    group_by: str = typer.Option(
        ..., "--group-by",
        help="Column whose value tells us where one product ends and the "
             "next begins. A row with a non-empty value here starts a "
             "NEW product; rows with a BLANK value in this column belong "
             "to the product above (because the cell was merged in the "
             "source sheet, and gspread reads merged-cell continuations "
             "as blank). Typically the SKU column.",
    ),
    sum_cols: list[str] = typer.Option(
        [], "--sum",
        help="Column(s) to numerically sum across a product's sub-rows "
             "(e.g. 'Net Weight'). Repeat the flag for multiple columns. "
             "Tolerates unit suffixes like '50 kg'.",
    ),
    join_cols: list[str] = typer.Option(
        [], "--join",
        help="Column(s) to comma-join across a product's sub-rows "
             "(e.g. 'Package Dimensions', 'CBM', 'Gross Weight'). Repeat "
             "the flag for multiple columns.",
    ),
    components_from: Optional[str] = typer.Option(
        None, "--components-from",
        help="Source column holding each sub-row's component name "
             "(e.g. 'Component'). Collected and joined into "
             "--components-to. Use this when component names live in "
             "their own column; use --extract-component-from instead "
             "when they're tangled into a dimension cell.",
    ),
    components_to: Optional[str] = typer.Option(
        None, "--components-to",
        help="Target column to write the joined component list into. "
             "Required by both --components-from and --extract-component-from. "
             "If equal to the source column, replaces in place; otherwise "
             "the new column is appended to the output.",
    ),
    extract_component_from: Optional[str] = typer.Option(
        None, "--extract-component-from",
        help="Column where each sub-row's cell contains BOTH a dimension "
             "and a component name jammed together (e.g. '195*205CM BED', "
             "'MATTRESS-193*203CM'). The dim is extracted via regex and "
             "kept as the cell's value (joined across sub-rows); the "
             "remaining text becomes the component name (collected into "
             "--components-to). Sub-rows with no dim (e.g. label rows "
             "like 'Internal size') are skipped to avoid noise.",
    ),
    extract_regex: Optional[str] = typer.Option(
        None, "--extract-regex",
        help="Custom regex for --extract-component-from. Defaults to a "
             "dimension matcher: r'\\d+\\s*[*xX×]\\s*\\d+(?:\\s*[*xX×]\\s*\\d+)?\\s*(?:CM|MM|M)?'. "
             "Whatever the regex matches becomes the dim; everything else "
             "in the cell becomes the component.",
    ),
) -> None:
    """
    Flatten merged-cell product groups into one row per product.

    Supplier sheets like CABO-5 use merged cells to span multiple sub-rows
    under a single product header (e.g. a bed with separate headboard / slats
    / mattress rows). gspread reads the merged cells as blank on follow-up
    rows. This command collapses those groups into a single row per product:

      - Numeric sub-row values can be summed (e.g. total net weight).
      - Repeated-per-package values can be comma-joined (e.g. dimensions,
        CBM, gross weight).
      - Component names can be aggregated into a new column.

    Run this before `datra map` so the matcher sees one row per product.
    """
    from datransform.sheets import read_rows, write_report
    from datransform.unmerge import flatten_grouped_rows

    if (components_from or extract_component_from) and not components_to:
        raise typer.BadParameter(
            "--components-from / --extract-component-from requires "
            "--components-to (pass the target column name where the joined "
            "components should be written)."
        )

    _in_sheet  = input_sheet  or sheet_id
    _out_sheet = output_sheet or sheet_id
    _output_tab = output_tab or f"{input_tab}_flat"

    console.print(f"Reading [bold]{input_tab}[/bold]…")
    rows = read_rows(_in_sheet, input_tab)
    console.print(f"  → {len(rows)} row(s)")

    if not rows:
        raise typer.BadParameter(f"input tab {input_tab!r} is empty")

    headers = list(rows[0].keys())

    def _resolve(name: str, label: str) -> str:
        """Case-insensitive header lookup; bails loudly if missing."""
        actual = next((h for h in headers if h.strip().lower() == name.strip().lower()), None)
        if actual is None:
            raise typer.BadParameter(
                f"{label} {name!r} not in input columns: {headers}"
            )
        return actual

    group_by_actual = _resolve(group_by, "--group-by")
    sum_actual  = tuple(_resolve(c, "--sum")  for c in sum_cols)
    join_actual = tuple(_resolve(c, "--join") for c in join_cols)
    components_from_actual = _resolve(components_from, "--components-from") if components_from else None
    extract_from_actual = _resolve(extract_component_from, "--extract-component-from") if extract_component_from else None
    # components_to may be a NEW column — don't require it to exist already.
    components_to_actual = components_to

    extract_regex_compiled = None
    if extract_regex:
        import re as _re
        try:
            extract_regex_compiled = _re.compile(extract_regex, _re.IGNORECASE)
        except _re.error as exc:
            raise typer.BadParameter(
                f"--extract-regex {extract_regex!r} is not a valid regex: {exc}"
            )

    flat = flatten_grouped_rows(
        rows,
        group_by_col=group_by_actual,
        sum_cols=sum_actual,
        join_cols=join_actual,
        components_from=components_from_actual,
        components_to=components_to_actual,
        extract_component_from=extract_from_actual,
        extract_component_regex=extract_regex_compiled,
    )

    # Preserve original column order; append components_to if it's a new column.
    out_cols = list(headers)
    if components_to_actual and components_to_actual not in out_cols:
        out_cols.append(components_to_actual)

    rows_2d = [[r.get(c, "") for c in out_cols] for r in flat]
    write_report(_out_sheet, _output_tab, out_cols, rows_2d)

    console.print()
    console.print(
        f"[bold]Unmerge complete[/bold] — "
        f"{len(rows)} input row(s) → {len(flat)} product(s). "
        f"Written to [bold]{_output_tab}[/bold]."
    )
    if sum_actual:
        console.print(f"  • summed: {list(sum_actual)}")
    if join_actual:
        console.print(f"  • joined: {list(join_actual)}")
    if components_to_actual:
        console.print(f"  • components → [bold]{components_to_actual}[/bold]")


@app.command("config-check")
def config_check() -> None:
    """
    Print the resolved env / config values so you can confirm datransform
    sees the same Sheets / Drive setup that asset_pipeline does.
    """
    creds   = os.environ.get("GOOGLE_OAUTH_CREDENTIALS", "")
    token   = os.environ.get("GOOGLE_OAUTH_TOKEN_PATH", "(default: .secrets/oauth_token.json)")
    sheet   = os.environ.get("GOOGLE_SHEETS_MASTER_ID", "")
    folder  = os.environ.get("GOOGLE_DRIVE_ROOT_FOLDER_ID", "")

    def _check(label: str, value: str, *, is_path: bool = False) -> None:
        if not value:
            console.print(f"  [red]✗[/red] {label}: [yellow]unset[/yellow]")
            return
        marker = "✓" if (not is_path or os.path.exists(value)) else "?"
        colour = "green" if marker == "✓" else "yellow"
        console.print(f"  [{colour}]{marker}[/{colour}] {label}: {value}")

    console.print("[bold]datransform env check[/bold]")
    _check("GOOGLE_OAUTH_CREDENTIALS", creds, is_path=True)
    _check("GOOGLE_OAUTH_TOKEN_PATH",  token if token.startswith("/") else "", is_path=True)
    _check("GOOGLE_SHEETS_MASTER_ID",  sheet)
    _check("GOOGLE_DRIVE_ROOT_FOLDER_ID", folder)

    # Verify the asset-sdk import works.
    try:
        from asset_sdk.adapters.sheets import read_rows  # noqa: F401
        console.print("  [green]✓[/green] asset_sdk import OK (datransform.sheets is wired)")
    except ImportError as exc:
        console.print(f"  [red]✗[/red] asset_sdk import failed: {exc}")


if __name__ == "__main__":
    app()
