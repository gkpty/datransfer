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
