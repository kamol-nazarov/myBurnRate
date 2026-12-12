# BURNRATE 0.6.26

Overview waits to load detailed Spend charts until you need them. Spend keeps your place during a refresh. Long reports reuse unchanged hours and days, and opening a model from Spend reuses the account totals for that window.

Daily totals, quota meters and the weekly share card reuse unchanged readings. Unclassified tokens count toward measured usage even while their price is unknown.

The tracker can pick up changes from a quiet source on the next scheduled pass. Automatic checks still run when file notifications are unavailable. Sync runs before optional dashboard preparation.

Open **Diagnostics → What was counted?** to check this computer's recorded usage over the last week. The most recent Copilot and Qoder reads show corrected calls and removed duplicates. The optional `burnrate coverage` command previews pricing and can compare a selected local source against recorded calls without modifying history.

The tracker reads compressed Codex rollouts, prices GPT-6.3 Astra from December 11, and reconciles partial Copilot and Qoder records. Qoder credit readings now distinguish list value from billed credits when the source provides both.

Update the hub before paired computers so it can retain the credit measurements introduced in 0.6.25. The first launch backs up older databases before moving to schema 16. Allow time for that backup on large histories. If recovery is interrupted, keep the data folder intact and restart the tracker to resume verification.

The identity table stores repeated source names more compactly. The upgrade also removes an unused index without removing any project names. Existing keys convert in the background and keep their complete digests. Disk space returns when normal maintenance can safely reclaim it. For rollback, stop the newer version and restore the [pre-upgrade backup](../troubleshooting.md#backup-and-restore) before starting an older build.
