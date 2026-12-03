#!/bin/bash
# Runs the capture app on this console and relaunches it if it crashes (exit codes: see capture_rig/main.py).

# The desktop reads ~/.profile too (with tty1 as its terminal), so never start inside it.
if [ -n "$CAPTURE_KIOSK" ] || [ -n "$DISPLAY" ]; then
    exit 0
fi

dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
out=${CAPTURE_DIR:-$HOME/Videos/Captures}
crashes=()
export CAPTURE_KIOSK=1  # tells the app it can offer Exit > Desktop

start_desktop() {
    echo "Starting the desktop; log out of it to return to the capture app." >&2
    local log=$HOME/.cache/kiosk-startx.log started=$(date +%s)
    mkdir -p "$HOME/.cache"
    # The same session lightdm starts (see /var/log/lightdm/lightdm.log).
    startx /etc/X11/Xsession /usr/bin/startx-rpd > "$log" 2>&1
    local code=$?
    if (( $(date +%s) - started < 10 )); then
        # It died straight away; going back to the app would just hide the error.
        echo "The desktop didn't start (startx exit code $code). Last messages:" >&2
        tail -n 15 "$log" >&2
        echo "X server log: ~/.local/share/xorg/Xorg.*.log. Run $0 to go back to the capture app." >&2
        return 1
    fi
}

while true; do
    python3 "$dir/capture.py" --console "$out" "$@"
    code=$?
    [ "$code" -eq 0 ] && break
    if [ "$code" -eq 3 ]; then
        start_desktop || exit 1
        continue
    fi

    now=$(date +%s)
    recent=()
    for t in "${crashes[@]}"; do
        (( now - t < 60 )) && recent+=("$t")
    done
    crashes=("${recent[@]}" "$now")
    if (( ${#crashes[@]} >= 5 )); then
        echo "The capture app crashed ${#crashes[@]} times within a minute; not restarting it." >&2
        echo "Run $0 to try again." >&2
        exit 1
    fi
    echo "The capture app exited with code $code; restarting in 2s (Ctrl+C to cancel)." >&2
    sleep 2
done
