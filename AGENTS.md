# hsn-precios
Stores daily HSNstore catalogue snapshots in SQLite and serves price history and subscriptions through a Telegram bot.
Skill: `skill/SKILL.md`

## Commands
| Task | Command |
|------|---------|
| Install | `uv sync --locked --python 3.12` |
| Test | `uv run --locked pytest` |
| Test one | `uv run --locked pytest tests/test_offline.py -k NAME` |
| Command inventory | `uv run --locked python scripts/command-inventory.py --write` (CI runs it with `--check`) |

## Runtime
- Python 3.12+, uv. `compras.py` also needs the `agent-browser` CLI and a logged-in browser session.

## Gotchas
- Flat modules, no package: `motor.py` (capture, console `hsn-precios`), `bot.py`, `compras.py`, `respaldo.py`, shared `comun.py`.
- Settings: environment first, then `${XDG_CONFIG_HOME:-~/.config}/hsn-precios/config.toml` (template: `config.example.toml`). Keys: `HSN_DATOS`, `HSN_ESTADO`, `HSN_OWNER_CHAT`, `HSN_BACKUP_MOUNT`, `HSN_BROWSER_SESSION`, `HSN_CDP_PORT`. `HSN_BOT_TOKEN` comes only from the environment.
- `tests/test_offline.py` runs the real suite, `pruebas.py`, in a subprocess with a temporary HOME and `HSN_DATOS`/`HSN_ESTADO`; sockets are disabled. Never point a test at the default data or state directories.
- The bot and `compras.py` reach live services (Telegram, the shop account): run by hand only.
