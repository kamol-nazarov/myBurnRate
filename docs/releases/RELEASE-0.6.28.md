# BURNRATE 0.6.28

Growing Codex logs take less work to process. The tracker checks the saved part for changes before parsing the newly appended records. It reads the whole file again when the saved position cannot be trusted. Compressed archives continue to use the existing reader.

On Windows, quiet primary Codex and Claude folders with active change notifications can skip redundant scans. A change brings the folder back on the next pass. Manual refresh and the regular safety check still work.

After an upgrade or price change, the collector rechecks older unpriced usage in small batches. It keeps the original timestamp for each pricing decision.

When you switch to the floating pill, the dashboard releases cached reports and pauses background refresh. The pill continues receiving current usage. Returning to the dashboard refreshes the visible view.

The Windows desktop uses software rendering by default to lower WebView2 memory usage. To keep graphics acceleration, set `BURNRATE_WEBVIEW_GPU=1` and restart the app. See [configuration](../configuration.md).

The Cloud card now clears an earlier network warning when a newer sync succeeds. Authentication errors still require attention.

This release keeps database schema 16. No re-pairing or history reset is required.
