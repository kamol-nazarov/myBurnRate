# BURNRATE 0.6.21

- **Claude Code workflow usage is counted again.** 0.6.20 skipped every folder named `workflows`, which is where Claude Code keeps the transcripts of workflow sub-agents, so their usage was missing. The first collection after updating reads the backlog once.
- **Claude limit cards say how old their reading is.** Claude Code's cached plan usage can be days old; the card now always shows when the reading was taken and warns when it is over a day old while Claude Code is in use. Once every computer runs 0.6.21, a hub shows the reading taken last instead of the one re-read last.
- **Right figures on the page.** Usage that has no published price reads `Unpriced` instead of `$0.00`; the burn rate on the `15m` and `30m` ranges uses their real length; with a tool selected, Today means since midnight and Waste no longer changes with the filter.
- **Usage is no longer stored twice** for Anthropic and OpenAI organization (admin key) users after one failed identity lookup. Rows already doubled are cleaned up once, after a backup.
- **Collection carries on past a folder it cannot read** (Claude Code, Codex and Muse), and the Codex weekly meter keeps working past 5,000 session files.
- **Hubs and computers:** a computer catches its hub up by itself after the hub is restored from a backup; a hub address typed into the app survives signing in again, and signing out reaches the hub; a hub no longer turns away most HUD usage requests.
- **Signing out on Windows** no longer fails once a few undelivered sign-outs are waiting.
- **Plans:** fixing the price or name of an ended plan leaves it ended. **Deleting a computer's data** also removes it from the automatic backups.
- **Cloud mode:** a paired computer can no longer revoke or wipe other computers, and sign-up, password reset and sign-in are hardened.
