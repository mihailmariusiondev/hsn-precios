# HSN prices

A Linux price monitor and Telegram bot for HSNstore. It stores daily price and
stock snapshots in SQLite. The bot searches products, charts their history and
sends subscription digests. Version 0.1.0, [MIT licensed](LICENSE).

## Install

From the checkout, with Python 3.12 or later:

```sh
python3 -m pip install .
```

## Local use

Copy [config.example.toml](config.example.toml) to
`${XDG_CONFIG_HOME:-~/.config}/hsn-precios/config.toml` if you want to set
paths or turn on optional account features. Matching environment variables
take precedence. The defaults store the catalogue and bot SQLite files in
`${XDG_DATA_HOME:-~/.local/share}/hsn-precios` and the saved response and lock
in `${XDG_STATE_HOME:-~/.local/state}/hsn-precios`.

```sh
hsn-precios --resumen
hsn-precios --desde-fichero catalogue.json --fecha 2026-01-01
```

The summary works with an empty database. A local replay validates the
saved catalogue before saving it under its capture date. Running
`hsn-precios` on its own fetches the day's public catalogue once. Incomplete
or invalid replies preserve the latest complete snapshot.

## Telegram and purchases

Set `HSN_BOT_TOKEN` in the process environment and run `hsn-bot` to start
long polling. The menu exposes `/mis`, `/hoy`, `/ajustes` and `/ayuda`.
Product search, follow and chart actions are available from the conversation.

Purchase views are optional. Set `HSN_OWNER_CHAT` to the operator's
positive, private Telegram chat ID. `hsn-compras` reads order history from
the configured Chrome DevTools session with `agent-browser` and stores it in
the bot database. `hsn-compras --check` can attempt a sign-in using an
already configured browser autofill session. Keep account data and bot
database backups private.

## Timers and backups

`hsn-respaldo` needs a mounted volume configured as `HSN_BACKUP_MOUNT`
and `trash-put` for retiring old copies. It checks the snapshots and
makes separate verified copies of the price and bot databases.

Existing timer wrappers in the checkout use `HSN_PYTHON` or
`.venv/bin/python`. Set `HSN_PYTHON` to the full path of a compatible
environment if the installation lives elsewhere. `avisar.sh` runs the daily
capture and backup. `avisar-compras.sh` forwards arguments to the purchase
importer. Both report failures to stderr.

## Command help

<!-- cli-help:start -->

```text
usage: hsn-precios [-h] [--resumen | --desde-fichero [FILE]]
                   [--fecha YYYY-MM-DD]

Capture or summarize the public HSN price catalogue.

options:
  -h, --help            show this help message and exit
  --resumen             Summarize the two latest saved snapshots.
  --desde-fichero [FILE]
                        Replay a saved catalogue locally. Defaults to the
                        latest response file.
  --fecha YYYY-MM-DD    Snapshot date for a local replay.

usage: hsn-bot [-h]

Run the HSN price and subscription bot in Telegram.

options:
  -h, --help  show this help message and exit

usage: hsn-compras [-h] [--check]

Import HSN purchases from a signed-in Chrome session.

options:
  -h, --help  show this help message and exit
  --check     Check the session and renew it once if needed.

usage: hsn-respaldo [-h]

Create and verify local SQLite backups on the configured volume.

options:
  -h, --help  show this help message and exit
```

<!-- cli-help:end -->

## Verify locally

Run `uv run --locked pytest` for the offline suite. It runs the existing
synthetic catalogue and bot checks and tests CLI and configuration behavior.
