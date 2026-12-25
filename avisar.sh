#!/bin/bash
# Toma la foto del dia, hace la copia local y solo habla si algo falla: el motivo va al journal (fallo.sh) y la unidad
# queda fallida. Los cambios de precio los cuenta el bot (bot.py) a quien
# sigue cada producto, no este script.
#
# Garantia: el servicio queda en fallo si la captura fallo (el exito del issue no tapa el del motor).
# Silencio cuando todo va bien, ya habia foto o ya se intento hoy.
set -o pipefail

repo="$(cd "$(dirname "$0")" && pwd)"
py="${HSN_PYTHON:-$repo/.venv/bin/python}"
if [ ! -x "$py" ]; then
    echo "Set HSN_PYTHON or create the project .venv with the supported Python runtime" >&2
    exit 1
fi
. "$repo/fallo.sh"

salida=$("$py" -u "$repo/motor.py" 2>&1)
estado=$?

case "$salida" in
    *"ya hay foto"*)
        if "$py" "$repo/respaldo.py" >/dev/null 2>&1; then exit 0; fi
        estado=1
        salida="La foto ya existía, pero falló su copia local. Ejecuta respaldo.py y revisa el journal."
        ;;
    *"ya se intento hoy"*) exit 0 ;;
esac

if [ "$estado" -eq 0 ]; then
    if ! "$py" "$repo/respaldo.py" >/dev/null 2>&1; then
        estado=1
        salida="La foto quedó guardada, pero falló su copia local. Ejecuta respaldo.py y revisa el journal."
    fi
fi

[ "$estado" -eq 0 ] && exit 0

motivo=$(printf '%s\n' "$salida" | tail -n 1 | cut -c1-180)
reportar_fallo "HSN precios: fallo del monitor" "$motivo" || true

exit "$estado"
