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
        apply_transform,
        column_mappings_to_rows, rows_to_column_mappings,
        item_mappings_to_rows,  rows_to_item_mappings,
        COLUMNS_HEADERS, ITEMS_HEADERS,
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
        item_maps = suggest_item_mappings(
            input_rows, output_rows,
            input_key_col=_input_key, output_key_col=_output_key,
            allow_append=allow_append,
        )

        write_report(_out_sheet, columns_tab, COLUMNS_HEADERS, column_mappings_to_rows(col_maps))
        write_report(_out_sheet, items_tab,   ITEMS_HEADERS,   item_mappings_to_rows(item_maps))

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

    # Build the upserted output table in-memory; we'll write it back at
    # the end. Pre-load the existing output rows so non-mapped columns
    # are preserved verbatim.
    upserted = [dict(r) for r in output_rows]
    new_rows: list[dict] = []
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
                upserted[idx].update(mapped_cells)
                # Ensure the output key cell stays right (mapping may not
                # have set it explicitly — preserve existing).
                update_n += 1

        if action == "APPEND":
            new_row = {col: "" for col in output_cols}
            new_row.update(mapped_cells)
            # Ensure the output key is set (use the mapping's output_sku
            # if active_cols didn't already set it).
            if not new_row.get(_output_key):
                new_row[_output_key] = im.output_sku
            new_rows.append(new_row)
            append_n += 1

    upserted.extend(new_rows)

    # Write back. write_report overwrites the tab with headers + rows.
    rows_2d = [[r.get(c, "") for c in output_cols] for r in upserted]
    write_report(_out_sheet, output_tab, output_cols, rows_2d)

    console.print()
    console.print(
        f"[bold]Execute complete[/bold] — "
        f"{update_n} updated, {append_n} appended, {skip_n} skipped, "
        f"{err_n} cell-level error(s) (output tab '{output_tab}' is now "
        f"{len(upserted)} rows)."
    )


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
