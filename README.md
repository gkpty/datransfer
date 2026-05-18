# datransform

Populate / transform the master product spreadsheet that
[asset_pipeline](../asset_pipeline) reads from. Shares Google Sheets
+ Drive auth with asset_pipeline via the `asset-sdk` package.

## Setup

1. Make sure `asset_pipeline` is sitting next to this directory at
   `../asset_pipeline/` — `pyproject.toml` references that path.
2. `cp .env.example .env` and fill in `GOOGLE_SHEETS_MASTER_ID` (the
   same one asset_pipeline uses).
3. To share the OAuth login with asset_pipeline (recommended — avoids
   a second browser auth flow), point `GOOGLE_OAUTH_TOKEN_PATH` at
   asset_pipeline's cached token:
   ```
   GOOGLE_OAUTH_TOKEN_PATH=/Users/gabrielk/Desktop/asset_pipeline/.secrets/oauth_token.json
   ```
4. `uv sync` to install dependencies (pulls in asset-sdk via the
   editable path declared in `pyproject.toml`).

## Smoke test

```
uv run datransform config-check          # confirms env + asset_sdk import
uv run datransform inspect --tab products --limit 5
```

If both run cleanly you have a working pipe into the master sheet.

## Adding commands

`src/datransform/main.py` is the typer CLI. Add commands there for
new transformations. Reach for `datransform.sheets.read_rows`,
`write_report`, and `append_rows` for sheet I/O; reach for
`asset_sdk.adapters.drive` for Drive ops; reach for
`asset_sdk.config.PipelineConfig` if you need the same column-name
config asset_pipeline uses.

Schema conventions (column names, structure rules, etc.) live in
asset_pipeline's `pipeline.config.toml`. If you want datransform to
read from that config too:

```python
from pathlib import Path
from asset_sdk.config import PipelineConfig

cfg = PipelineConfig.load(Path("/Users/gabrielk/Desktop/asset_pipeline/pipeline.config.toml"))
sku_col = cfg.csv.sku_column
```
