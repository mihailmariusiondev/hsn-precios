# Changelog

## Unreleased

- Follow taps explain the 50-product limit, the bot answers while the price database is missing, and a failed capture reports its last error line.

- Package the catalogue, bot, purchase import and backup commands.
- Read local configuration from XDG and the environment. Purchase history
  requires a configured private chat ID.
- Add an offline test workflow and a generated command reference.
- Remove operational QA records from the public tree.
- Data and state directories default to `${XDG_DATA_HOME:-~/.local/share}/hsn-precios` and `${XDG_STATE_HOME:-~/.local/state}/hsn-precios`.

## 0.1.0

- Store daily HSNstore price and stock snapshots in SQLite.
- Serve product search, price charts, follows and digest preferences through Telegram.
- Support local replay, operator purchase import and verified backups.
