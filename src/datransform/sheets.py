"""Sheet I/O helpers, all re-exported from asset_sdk so datransform code
can import them from one consistent place:

    from datransform.sheets import read_rows, write_report

The underlying implementation lives in `asset_sdk.adapters.sheets` —
shared with asset_pipeline. Auth is OAuth via the `GOOGLE_OAUTH_CREDENTIALS`
env var; the token cache is shared between the two projects if
`GOOGLE_OAUTH_TOKEN_PATH` points at the same file.

When you add datransform-specific helpers (e.g. appending rows instead
of overwriting a tab, or batch-updating specific cells), put them here
on top of the asset_sdk primitives — keeps the import surface tidy and
keeps datransform-specific logic out of asset_sdk.
"""
from __future__ import annotations

# Re-export the core asset_sdk surface verbatim — these are the most
# commonly needed handles when working with the master sheet.
from asset_sdk.adapters.sheets import (  # noqa: F401  (re-exported)
    get_spreadsheet_title,
    read_rows,
    write_report,
)


def append_rows(sheet_id: str, tab: str, rows: list[list]) -> int:
    """Append `rows` to the end of `tab` without touching existing data.

    Unlike `write_report`, this preserves whatever's already in the tab
    — useful when datransform is incrementally adding products to the
    master sheet rather than reauthoring it. Returns the number of rows
    appended.

    Raises if the tab doesn't exist (we don't want to silently create a
    fresh tab and lose track of where the data went).
    """
    # Lazy import so the module can be loaded for re-exports only.
    import gspread
    from asset_sdk.adapters.drive import _get_creds

    gc = gspread.authorize(_get_creds())
    ws = gc.open_by_key(sheet_id).worksheet(tab)
    if not rows:
        return 0
    ws.append_rows(rows, value_input_option="RAW")
    return len(rows)


def _col_letter(n: int) -> str:
    """1-based column index → A1-notation letters (1→A, 27→AA, ...)."""
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def upsert_cells(
    sheet_id: str,
    tab: str,
    *,
    cell_updates: list[tuple[int, int, object]] | None = None,
    appended_rows: list[list] | None = None,
    value_input_option: str = "RAW",
) -> tuple[int, int]:
    """Targeted upsert that PRESERVES existing cells.

    Unlike `write_report`, this never clears the tab. It applies only the
    cell writes you request — every other cell (including formulas,
    formatted cells, untouched columns) is left exactly as it was.

    Args:
        cell_updates: list of (sheet_row_1based, sheet_col_1based, value).
            Row 1 is the header row. So to update the data row that
            corresponds to `read_rows(...)[i]`, pass `i + 2`.
        appended_rows: list of full rows to append at the end of the
            tab. Each row is a list of values, one per column, in the
            tab's existing column order. Use empty string for columns
            you don't want to fill — Sheets will leave the cell blank,
            NOT overwrite any column-spanning array formula.
        value_input_option: "RAW" writes values verbatim (a string
            starting with "=" stays as literal text, no formula
            evaluation). "USER_ENTERED" makes Sheets parse the values
            (a leading "=" would create a formula). RAW is the safe
            default for data migration; USER_ENTERED only when you
            explicitly want formula content.

    Returns (cells_updated, rows_appended).
    """
    import gspread
    from asset_sdk.adapters.drive import _get_creds

    gc = gspread.authorize(_get_creds())
    ws = gc.open_by_key(sheet_id).worksheet(tab)

    n_cells = 0
    if cell_updates:
        # batch_update takes a list of {range, values} dicts. Build one
        # entry per cell. For very large batches this is still one API
        # request, so the per-cell overhead is minimal.
        requests = []
        for row_1, col_1, value in cell_updates:
            if row_1 <= 0 or col_1 <= 0:
                continue
            cell_a1 = f"{_col_letter(col_1)}{row_1}"
            requests.append({
                "range": cell_a1,
                "values": [[("" if value is None else value)]],
            })
        if requests:
            ws.batch_update(requests, value_input_option=value_input_option)
            n_cells = len(requests)

    n_appended = 0
    if appended_rows:
        ws.append_rows(appended_rows, value_input_option=value_input_option)
        n_appended = len(appended_rows)

    return (n_cells, n_appended)
