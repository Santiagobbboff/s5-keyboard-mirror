#!/system/bin/sh
# Local adaptation for jcadduono's legacy S5 NetHunter USB gadget.
HIDKB_USB=/sys/class/android_usb/android0
HIDKB_OWNER_FILE=/data/local/tmp/hidkb-owner
HIDKB_LOG=/data/local/tmp/hidkb.log
HIDKB_NAP_FIFO=${HIDKB_NAP_FIFO:-/data/local/tmp/hidkb-nap.fifo}
_hidkb_nap_ready=

hidkb_msg() { echo "hidkb: $*"; }

# Fractional sleep with no subprocess in the hot path. mksh's `read -t` is
# accurate to ~1 ms, so the keystroke schedule stays tight without forking a
# `sleep`.
#
# The source of the fd matters. Reading from /dev/zero times out correctly, but
# /dev/zero is *always* readable, so `read` spins byte-by-byte for the whole
# interval and pins a CPU core at 100 % (measured: ~2.98 s of CPU for a 3 s nap).
# Across a 6.5-minute transcript that is one core maxed the entire run, and the
# watchdog adds a second — enough heat and current draw on a console-powered
# phone to brown it out (see the reboot note in the README).
#
# Instead, open a fifo read+write once (one fork at init, outside the hot path)
# and read from it. Nothing is ever written, so `read -t` blocks idle in poll()
# and times out at the deadline using ~0 CPU, with the same ~1 ms accuracy.
hidkb_nap_init() {
	[ -n "$_hidkb_nap_ready" ] && return 0
	rm -f "$HIDKB_NAP_FIFO" 2>/dev/null
	if (mkfifo "$HIDKB_NAP_FIFO" 2>/dev/null || mknod "$HIDKB_NAP_FIFO" p 2>/dev/null) && exec 7<>"$HIDKB_NAP_FIFO" 2>/dev/null; then
		_hidkb_nap_ready=fifo
	else
		# Fallback: the busy-wait still keeps correct time, just hot. Better a
		# warm run than no run if mkfifo is unavailable.
		_hidkb_nap_ready=zero
		hidkb_msg "nap fifo unavailable, falling back to busy-wait sleep"
	fi
	return 0
}

hidkb_nap() {
	[ -n "$_hidkb_nap_ready" ] || hidkb_nap_init
	if [ "$_hidkb_nap_ready" = fifo ]; then
		read -t "$1" _hidkb_sleep <&7 2>/dev/null
	else
		read -t "$1" _hidkb_sleep < /dev/zero 2>/dev/null
	fi
	return 0
}

# Release the fifo fd and remove the file. Safe to call when nap was never set up.
hidkb_nap_cleanup() {
	[ "$_hidkb_nap_ready" = fifo ] && exec 7>&- 2>/dev/null
	rm -f "$HIDKB_NAP_FIFO" 2>/dev/null
	_hidkb_nap_ready=
	return 0
}


hidkb_setup_gadget() {
    [ -d "$HIDKB_USB/f_hid" ] || {
        hidkb_msg "HID kernel is not running; no USB settings changed"
        return 1
    }
    hidkb_msg "legacy HID function available"
}

hidkb_restore() {
    hidkb_msg "existing USB configuration retained"
}

hidkb_bind() {
    hidkb_setup_gadget || return 1
    # This kernel appends HID automatically in functions_store. Reuse its
    # existing function instead of registering HID twice or rebinding USB.
    case ",$(cat "$HIDKB_USB/functions")," in
        *,hid,*) ;;
        *) hidkb_msg "HID is not in the existing USB configuration"; return 1 ;;
    esac
    n=0
    while [ "$n" -lt 100 ]; do
        [ "$(cat "$HIDKB_USB/state")" = CONFIGURED ] && break
        hidkb_nap 0.1
        n=$((n+1))
    done
    [ "$(cat "$HIDKB_USB/state")" = CONFIGURED ] || {
        hidkb_msg "target did not configure keyboard within 10 seconds"
        return 1
    }
    if [ ! -c /dev/hidg0 ]; then
        IFS=: read -r hid_major hid_minor < /sys/class/hidg/hidg0/dev || return 1
        mknod /dev/hidg0 c "$hid_major" "$hid_minor" || return 1
    fi
    hidkb_msg "legacy HID keyboard configured"
}

hidkb_teardown() { hidkb_restore; }
