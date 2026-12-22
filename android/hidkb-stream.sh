#!/system/bin/sh
# hidkb-stream — persistent real-time HID report relay for the legacy S5 gadget.
#
# Derived from s5-keyboard/android/hidkb-lib.sh. Runs as root over Wi-Fi ADB.
# Reads one escaped report per line from stdin and writes it straight to the
# matching kernel HID gadget node with mksh's `print` builtin (no forks):
#   K \0002\0000\0004...   keyboard: 8-byte boot-keyboard report -> /dev/hidg0
#   M \001\005\376\000     mouse: 4-byte [buttons, dx, dy, wheel] -> /dev/hidg1
# (a bare escaped line without a prefix is still treated as a keyboard report)
# The kernel's legacy HID function exposes two interfaces: hidg0 is the boot
# keyboard and hidg1 is a 5-button relative mouse with wheel.
# The line "QUIT" (or EOF on stdin) ends the session; the EXIT trap always
# releases every key and button before restoring the port.

. /data/local/tmp/hidkb-lib.sh
HIDKB_GADGET=/config/usb_gadget/hidkb
HIDKB_MODE=auto
HIDKB_UDC=
HIDKB_LOG=/data/local/tmp/hidkb-stream.log
HIDKB_PID=/data/local/tmp/hidkb-stream.pid
HIDKB_OUTPUT_OPEN=0
HIDKB_MOUSE_OPEN=0
ZERO='\0000\0000\0000\0000\0000\0000\0000\0000'
MZERO='\0000\0000\0000\0000'

# fd 9 is the on-device log; stdout stays clean so the PC can watch for READY.
exec 9>>"$HIDKB_LOG" 2>&9
echo "=== hidkb stream: $(date) ===" >&9
echo "$$" > "$HIDKB_PID"

# A Wi-Fi ADB hiccup must not abort the session mid-keystroke.
trap "" HUP

hidkb_stream_cleanup() {
	rc=$?
	trap - INT TERM EXIT
	if [ "$HIDKB_OUTPUT_OPEN" = 1 ]; then
		print -n "$ZERO" >&4
		exec 4>&-
		HIDKB_OUTPUT_OPEN=0
	fi
	if [ "$HIDKB_MOUSE_OPEN" = 1 ]; then
		print -n "$MZERO" >&5
		exec 5>&-
		HIDKB_MOUSE_OPEN=0
	fi
	echo "stream end rc=$rc" >&9
	hidkb_restore
	hidkb_nap_cleanup
	rm -f "$HIDKB_PID"
	exit "$rc"
}
trap 'hidkb_stream_cleanup' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

hidkb_nap_init
hidkb_bind || exit 1
exec 4>/dev/hidg0
HIDKB_OUTPUT_OPEN=1
# The S5 NetHunter kernel also exposes the companion mouse interface at hidg1.
if [ -c /dev/hidg1 ]; then
	exec 5>/dev/hidg1
	HIDKB_MOUSE_OPEN=1
fi
echo "stream ready (mouse=$HIDKB_MOUSE_OPEN)" >&9
echo "READY mouse=$HIDKB_MOUSE_OPEN"

while IFS= read -r line; do
	# adb may deliver CRLF if a pty ever gets in the way; strip the CR.
	line=${line%$'\r'}
	[ "$line" = "QUIT" ] && break
	[ -n "$line" ] || continue
	case "$line" in
		"K "*) print -n "${line#K }" >&4 ;;
		"M "*)
			[ "$HIDKB_MOUSE_OPEN" = 1 ] || continue
			print -n "${line#M }" >&5
			;;
		*) print -n "$line" >&4 ;;
	esac
done
echo "stream closed by host" >&9
exit 0
