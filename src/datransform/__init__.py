"""datransform — populate / transform the master product spreadsheet.

Sister project to asset_pipeline. asset_pipeline READS from the master
sheet to drive its asset workflows; datransform WRITES / transforms rows
in that same sheet (new product onboarding, bulk edits, data hygiene,
upstream-to-sheet imports, etc.).

The two projects share Google Sheets + Drive I/O via the asset-sdk
package — same auth, same column conventions, same retry behavior. Add
new commands to `datransform.main` for whatever onboarding flows you
need; reach for `asset_sdk.adapters.sheets` and `asset_sdk.config` when
you need to talk to the sheet.
"""
