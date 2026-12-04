# HSN price monitor

This project captures public HSNstore prices in SQLite and serves them through a Telegram bot.

- `motor.py` validates and writes catalogue snapshots. `comun.py` owns paths and database helpers.
- `bot.py` handles catalogue queries and subscriptions. `graficas.py` builds charts.
- `compras.py` imports the configured operator's purchases. `respaldo.py` verifies local backups.
- Run `uv sync --locked` and `uv run --locked pytest`. Tests use synthetic data with sockets disabled.
- Regenerate help with `uv run --locked python scripts/command-inventory.py --write`.
- Never commit personal data. Keep configuration in `${XDG_CONFIG_HOME:-~/.config}/hsn-precios`. Tests must use temporary databases and mocked external calls.
