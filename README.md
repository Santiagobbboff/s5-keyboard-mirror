# S5 Keyboard & Mouse Mirror

Real-time keyboard and mouse mirroring from a Windows PC to a rooted Android phone that acts as a **USB HID keyboard + mouse** for a Nintendo Switch 2 (or any other USB host the phone is plugged into).

The PC app captures physical input, sends compact HID reports to the phone over ADB (Wi-Fi or USB), and the phone writes them straight to its kernel HID gadget nodes (`/dev/hidg0` keyboard, `/dev/hidg1` mouse). Keyboard and mouse mirroring toggle independently.

> **Not tied to the Galaxy S5.** It was developed and tested on an S5, but the name is historical: the code works with **any** rooted Android device whose kernel exposes a compatible USB HID gadget (see [Compatibility](#compatibility)). Because stock Android kernels rarely include the HID gadget function, this **likely requires a custom kernel** with `f_hid` enabled and configured.

## Features

- **Keyboard mirroring** (`Ctrl+Alt+M`): sends physical key presses/releases as standard 8-byte USB boot-keyboard reports. Physical key positions (Windows scancode → USB HID usage, US layout) are sent, so letters match a US/PT Switch layout regardless of the PC's layout setting.
- **Mouse mirroring** (`Ctrl+Alt+N`): sends the mouse's own **raw, unaccelerated counts** (via Windows Raw Input) for movement, plus the five buttons and vertical wheel. Windows pointer acceleration is not applied; the target host applies its own pointer speed, just like for a real USB mouse. High-polling-rate mice are coalesced to what the ADB link and `hidg1` can carry.
- **Independent toggles** with global hotkeys, plus a per-device **Capture** option (while ON, input is swallowed on the PC and goes only to the target).
- **Mouse speed multiplier** (default `1.0` = raw passthrough) if the target cursor feels too slow or too fast.
- **Loopback-safe testing**: if the phone is plugged into the PC instead of the Switch, its HID output arrives in Windows; the app detects the phone's USB VID/PID and suppresses/echo-matches its own output so there is no feedback loop, and prefers USB ADB automatically when available (lower lag).
- Pure Python standard library on the PC (tkinter GUI + `ctypes` Win32 hooks/raw input); no external Python packages. Phone side is a tiny mksh script with no dependencies.

## Compatibility

The app is **generic across Android devices** — it has no Samsung/S5-specific logic. What it actually needs is a phone/kernel that exposes a **USB HID gadget** like this:

- `/dev/hidg0` — an 8-byte **boot keyboard** input report (standard 8-byte boot keyboard descriptor)
- `/dev/hidg1` — a 4-byte **relative mouse** input report: buttons (bits 0–4: left, right, middle, back, forward), signed 8-bit X, Y, wheel
- root (`su`) and a shell with mksh-style `read`/`print` on the phone

Most **stock Android kernels do not enable or configure `f_hid`**, so this **likely requires a custom kernel** that builds the HID function into the USB gadget and leaves it configured. Tested on a Galaxy S5 (SM-G900F, Android 6.0.1) running the NetHunter kernel `3.4.0-nethunter-klte-eur-1.4`, which uses the **legacy `android_usb` gadget** (`/sys/class/android_usb/android0`, HID function present in `functions`, auto-exposed as `hidg0` + `hidg1`). Other devices/kernels with the same legacy `f_hid` layout and report formats should work unchanged.

If the kernel reports the HID interfaces under different names, has different report descriptors (more buttons, 16-bit axes, no wheel, single HID interface), or uses the modern **configfs** gadget (`/config/usb_gadget/.../functions/hid.usbN`), the phone-side bind/restore helper `android/hidkb-lib.sh` (and possibly the mouse report layout) must be adapted. The PC app itself needs no changes for a different phone, apart from loopback detection, which reads `/sys/class/android_usb/android0/idVendor` / `idProduct` and simply stays off where that path does not exist.

## Requirements

- **Phone**: a rooted Android device whose kernel exposes the HID gadget described under [Compatibility](#compatibility). Tested on a Galaxy S5 (SM-G900F, Android 6.0.1) with the NetHunter kernel above; other phones with a suitable custom kernel are expected to work.
- **ADB** access to the phone as root (`su`): Wi-Fi ADB (e.g. `adb connect <phone-ip>:5555`) or USB ADB. `adb.exe` must be in `PATH`, next to the app in `platform-tools\`, or selectable via the **Browse…** button. A preconfigured Wi-Fi endpoint is usually remembered by `adb connect`, but the phone must be paired/authorized.
- **PC**: Windows 10/11 with Python 3.8+ (tkinter included).
- A USB cable from the phone to the target (Switch) during normal use; the same cable to the PC while setting up/testing.

## Usage

Double-click **`Start-S5-Keyboard-Mirror.cmd`** or run:

```
python s5_keyboard_mirror.py
```

1. **Connect** — enter the phone's Wi-Fi ADB address (`ip:port`) or USB serial and press **Connect**. If the phone is attached over USB ADB as well, the app automatically switches to the USB serial for lower latency. The app pushes `hidkb-lib.sh` and `hidkb-stream.sh` to `/data/local/tmp` and starts a persistent HID stream; it reports whether `/dev/hidg1` is available.
2. **Start Keyboard Mirroring** (or **Ctrl+Alt+M** anywhere) — keyboard goes to the target.
3. **Start Mouse Mirroring** (or **Ctrl+Alt+N** anywhere) — mouse goes to the target.
4. **Stop** (button or the same hotkey) — the phone releases all keys/buttons with zero reports and the device controls the PC normally again.

Options:

- **Capture keyboard / Capture mouse** (default ON): while mirroring is ON, the corresponding input is swallowed on the PC and only reaches the target. Untick to send it to both the PC and the target.
- **Mouse speed multiplier**: `1.0` forwards raw counts unchanged. Raise it (e.g. `1.5`–`3.0`) if the target cursor is too slow, lower it if too fast. Fractional scales carry the remainder so small movements are not lost.
- **Release all keys/buttons**: sends all-zero keyboard and mouse reports if something ever looks stuck.
- **Hotkeys**: `Ctrl+Alt+M` (keyboard) and `Ctrl+Alt+N` (mouse) are always consumed by the app and never forwarded, so capture can always be turned off again. With *Capture keyboard* ON, the PC keyboard is otherwise unavailable to the window manager.

## How it works

The S5's legacy HID gadget exposes two HID interfaces:

| Interface | Device node | Report | Contents |
|---|---|---|---|
| Boot keyboard | `/dev/hidg0` | 8 bytes | modifiers, reserved, up to 6 key usages |
| Relative mouse | `/dev/hidg1` | 4 bytes | buttons (bits 0–4: left, right, middle, back, forward), X, Y, wheel (signed 8-bit) |

The phone-side stream script (`android/hidkb-stream.sh`) reads one line per report from stdin and writes it to the matching node with mksh's `print` builtin (no forks):

```
K \0002\0000\0004\0000\0000\0000\0000\0000     keyboard → /dev/hidg0
M \001\005\376\000                            mouse    → /dev/hidg1
```

A bare escaped line without a prefix is treated as a keyboard report. `QUIT` or EOF ends the session; the exit trap zeroes both interfaces and restores the USB gadget state.

Windows side (`s5_keyboard_mirror.py`):

- **Keyboard** and **mouse buttons/wheel** are captured with low-level hooks (`WH_KEYBOARD_LL`, `WH_MOUSE_LL`) on dedicated message-loop threads. Injected/synthetic input is ignored.
- **Mouse movement** is read with Windows Raw Input (`WM_INPUT`, `RIDEV_INPUTSINK` on a message-only window) from physical mice, so the counts are unaccelerated device counts. The phone's own HID mouse is excluded by USB VID/PID. Raw counts are forwarded regardless of *Capture mouse*; the hook only decides whether Windows sees the physical movement.
- A sender thread coalesces accumulated movement and writes reports to the ADB stream as fast as the link and the phone's `hidg1` accept (chunks of at most ±127 per axis, diagonals clamped per axis; `hidg1` writes block until the USB host polls, which naturally paces the stream). Wheel units (120 per notch) are accumulated and sent as ±1 wheel steps.
- Key and button auto-repeat is left to the host; the app ignores Windows' repeat events. Keys without a HID usage (e.g. some Fn/media/vendor keys) are ignored (still swallowed while capturing).
- Horizontal tilt-wheel and absolute pointing devices (tablets, RDP sessions) are not supported.

## Loopback testing on the PC

If the phone's USB cable is attached to the PC (as during setup), its HID output arrives in Windows itself. The app detects the phone gadget (`VID/PID` on a keyboard device) and enables **loopback echo suppression**:

- Keys, clicks, wheel and movement produced by the phone's HID are passed to Windows (so you can test in any focused window) but never forwarded back to the phone.
- Each mouse report put on the wire is matched one-to-one to the event that comes back from the phone by round-trip timing; the phone's HID mouse is also excluded from Raw Input by its USB VID/PID.
- While testing on this PC, the cursor is driven through the phone round trip; USB ADB is selected automatically when available to keep that lag low. **For normal use, plug the phone's USB cable into the Switch.**

## Troubleshooting

- **Cursor too slow / too fast on the target**: adjust the mouse speed multiplier (1.0 is raw). High-DPI mice may need a lower value; a low sensitivity setting on the target may need a higher one.
- **Laggy mouse**: the phone's HID output over Wi-Fi ADB depends on Wi-Fi latency; when the phone is on the PC, the app prefers USB ADB automatically. For Switch use, Wi-Fi ADB is the only path (the USB port is feeding the Switch), so keep the phone and PC on a stable, low-latency network.
- **`adb connect` / `get-state` fails**: make sure ADB debugging is authorized on the phone (accept the RSA prompt, or use `adb connect <ip>:5555` once manually), and that the phone is reachable on the network.
- **Phone stream did not become ready**: check the log shown by the app; the phone-side log is `/data/local/tmp/hidkb-stream.log` (readable as root).
- **Mouse mirroring unavailable**: the phone's kernel did not expose `/dev/hidg1`; only keyboard mirroring is possible.

## Files

```
Start-S5-Keyboard-Mirror.cmd   Windows launcher
s5_keyboard_mirror.py          GUI, input hooks + Raw Input, HID report encoders, ADB stream
android/hidkb-lib.sh           phone-side gadget bind/restore/nap helpers
android/hidkb-stream.sh        phone-side streaming relay: stdin lines → /dev/hidg0 (K) / /dev/hidg1 (M)
README.md
.gitignore
```

Phone-side temporary files: `/data/local/tmp/hidkb-lib.sh`, `/data/local/tmp/hidkb-stream.sh`, `/data/local/tmp/hidkb-stream.log`, `/data/local/tmp/hidkb-nap.fifo`, `/data/local/tmp/hidkb-stream.pid`.

## Notes

- Mouse movement is intentionally raw and unaccelerated; acceleration/smoothing is left to the target host. If you want a different sensitivity, use the speed multiplier for a linear change.
- The original `s5-keyboard` / `s5_keyboard_app.py` tools this was derived from are not part of this repository.
- No license file is included yet; add one (e.g. MIT) before or after publishing if you want to specify terms.
