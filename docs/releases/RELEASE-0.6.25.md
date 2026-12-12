# BURNRATE 0.6.25

Open **Diagnostics → What was counted?** to check this computer's recorded usage over the last week. The optional `burnrate coverage` command previews pricing and can compare a selected local source against recorded calls without modifying history.

The tracker reads compressed Codex rollouts, prices GPT-6.3 Astra from December 11, and reconciles partial Copilot and Qoder records. Qoder credit readings now distinguish list value from billed credits when the source provides both.

The upgrade adds a nullable credit field to both usage tables. A verified backup protects earlier versions. Update the hub before paired computers so it can retain the new credit fields. Keep that backup for rollback, since versions before 0.6.25 cannot open schema 15.
