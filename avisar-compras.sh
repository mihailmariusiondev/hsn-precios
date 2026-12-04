#!/bin/bash
# Refresh the HSN account session or rebuild the purchase table, logging failures to stderr.
set -o pipefail

repo="$(cd "$(dirname "$0")" && pwd)"
py="${HSN_PYTHON:-$repo/.venv/bin/python}"
. "$repo/fallo.sh"

salida=$("$py" "$repo/compras.py" "$@" 2>&1)
estado=$?
[ "$estado" -eq 0 ] && exit 0

motivo=$(printf '%s\n' "$salida" | tail -n 1 | cut -c1-180)
reportar_fallo "HSN precios: fallo de las compras" "$motivo" || true

exit "$estado"
