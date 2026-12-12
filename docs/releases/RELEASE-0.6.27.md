# BURNRATE 0.6.27

Overview brings the total, timeline and quotas together. Choose **Value** or **Tokens**, inspect intervals with the arrow keys, and select **At risk** or **In use** to narrow the provider list. Wider windows show the top tools alongside the quotas.

Use Ctrl+F in **Spend** to find a model or tool. Sort the list, open a model for details or select **Unpriced** to see which usage lacks a price. A published-rate estimate and an unpriced record now have different labels. Selecting **Subtotal** explains the gap before you decide whether to refresh prices.

Compare periods from **Plans**. Subscriptions drawing on the same usage source share a total. OpenCode Go stays separate from OpenCode and ZCode. A long **Settings → Sources** list now supports search by provider or profile name.

In **Diagnostics → What was counted?**, select **Needs review** to inspect local pricing and collection issues over the last seven days. List credits, billed credits and unavailable billed amounts are shown separately where supported.

See the [desktop guide](https://github.com/kamol-nazarov/myBurnRate/blob/v0.6.27/docs/native-app.md#everyday-use) for keyboard controls, time ranges and plan calculations.

## Updating from 0.6.24 or earlier

This build includes the [collection, performance and storage changes in 0.6.25 and 0.6.26](https://github.com/kamol-nazarov/myBurnRate/blob/v0.6.27/CHANGELOG.md). Long reports reuse settled totals, quiet local sources can be checked sooner when their files change, and the tracker reconciles partial and duplicate observations. The desktop defers detailed analytics until a view or filter needs them.

Update the hub before paired computers to retain the new credit readings. The first launch backs up older databases before moving to schema 16. Allow time and disk space for the backup. If interrupted, keep the data folder intact and restart the tracker. To roll back across the schema change, stop the newer build and restore the [pre-upgrade backup](https://github.com/kamol-nazarov/myBurnRate/blob/v0.6.27/docs/troubleshooting.md#backup-and-restore) before starting the older build. This desktop update adds no further schema change.
