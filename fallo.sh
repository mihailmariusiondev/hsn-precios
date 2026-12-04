# Shared stderr reporting for the capture and purchase wrappers.
reportar_fallo() {  # $1 title, $2 reason
    echo "$1: $2" >&2
}
