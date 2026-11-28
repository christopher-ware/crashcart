#!/bin/bash
# crashcart-gadget.sh — build/tear down the CrashCart USB composite gadget via configfs.
#
#   crashcart-gadget.sh up   [profile]   # profile: full | bios | custom (default: from crashcart.toml)
#   crashcart-gadget.sh down
#   crashcart-gadget.sh status
#
# Functions (see SPEC.md §5):
#   hid.usb0  keyboard, boot protocol     -> /dev/hidg0  (8 B in, 1 B LED out)
#   hid.usb1  mouse relative, boot proto  -> /dev/hidg1  (4 B)
#   hid.usb2  mouse absolute (tablet)     -> /dev/hidg2  (6 B, X/Y 0..32767)
#   mass_storage.usb0 lun.0 (empty, removable; attach images at runtime)
#   acm.usb0  CDC-ACM serial              -> /dev/ttyGS0
set -euo pipefail

G=/sys/kernel/config/usb_gadget/crashcart
CONFIG_TOOL=${CONFIG_TOOL:-/usr/lib/crashcart/crashcart-config}

log() { echo "crashcart-gadget: $*" >&2; }

# HID report descriptors (hex). Keep these in sync with api/CONTRACT.md §2.
KBD_DESC="05010906a101050719e029e71500250175019508810295017508810395057501050819012905910295017503910395067508150025650507190029658100c0"
MOUSE_REL_DESC="05010902a1010901a1000509190129031500250195037501810295017505810305010930093109381581257f750895038106c0c0"
MOUSE_ABS_DESC="05010902a1010901a10005091901290315002501950375018102950175058103050109300931150026ff7f75109502810209381581257f750895018106c0c0"

hex2bin() { echo -n "${1// /}" | xxd -r -p; }

serial() {
    local s
    s=$(awk '/Serial/ {print $3}' /proc/cpuinfo 2>/dev/null | tail -c 9)
    echo "${s:-00000000}"
}

functions_for_profile() {
    case "$1" in
        full)   echo "keyboard mouse_rel mouse_abs mass_storage serial" ;;
        bios)   echo "keyboard mouse_rel" ;;
        custom) "$CONFIG_TOOL" get gadget.functions --list 2>/dev/null || echo "keyboard mouse_rel" ;;
        *)      log "unknown profile '$1'"; exit 2 ;;
    esac
}

mk_hid() { # name protocol subclass report_length desc_hex
    local d="$G/functions/hid.$1"
    mkdir -p "$d"
    echo "$2" > "$d/protocol"
    echo "$3" > "$d/subclass"
    echo "$4" > "$d/report_length"
    hex2bin "$5" > "$d/report_desc"
    ln -s "$d" "$G/configs/c.1/"
}

up() {
    local profile=${1:-$("$CONFIG_TOOL" get gadget.profile 2>/dev/null || echo full)}
    [ -d "$G" ] && { log "gadget already exists; tearing down first"; down; }
    modprobe libcomposite

    mkdir -p "$G"
    echo 0x1d6b > "$G/idVendor"     # Linux Foundation
    echo 0x0104 > "$G/idProduct"    # Multifunction Composite Gadget
    echo 0x0100 > "$G/bcdDevice"
    echo 0x0200 > "$G/bcdUSB"
    # Composite with IAD (needed for ACM alongside other interfaces on Windows)
    echo 0xEF > "$G/bDeviceClass"
    echo 0x02 > "$G/bDeviceSubClass"
    echo 0x01 > "$G/bDeviceProtocol"

    mkdir -p "$G/strings/0x409"
    echo "CrashCart"          > "$G/strings/0x409/manufacturer"
    echo "CrashCart KVM"      > "$G/strings/0x409/product"
    echo "CC$(serial)"        > "$G/strings/0x409/serialnumber"

    mkdir -p "$G/configs/c.1/strings/0x409"
    echo "CrashCart ($profile)" > "$G/configs/c.1/strings/0x409/configuration"
    echo 250 > "$G/configs/c.1/MaxPower"    # mA
    echo 0x80 > "$G/configs/c.1/bmAttributes" # bus powered

    for f in $(functions_for_profile "$profile"); do
        case "$f" in
            keyboard)  mk_hid usb0 1 1 8 "$KBD_DESC" ;;
            mouse_rel) mk_hid usb1 2 1 4 "$MOUSE_REL_DESC" ;;
            mouse_abs) mk_hid usb2 0 0 6 "$MOUSE_ABS_DESC" ;;
            mass_storage)
                local d="$G/functions/mass_storage.usb0"
                mkdir -p "$d"
                echo 1 > "$d/stall"
                echo 1 > "$d/lun.0/removable"
                echo 1 > "$d/lun.0/ro"
                echo 0 > "$d/lun.0/cdrom"
                echo "" > "$d/lun.0/file"     # empty: no medium until crashcartd attaches one
                ln -s "$d" "$G/configs/c.1/"
                ;;
            serial)
                mkdir -p "$G/functions/acm.usb0"
                ln -s "$G/functions/acm.usb0" "$G/configs/c.1/"
                ;;
            *) log "unknown function '$f'"; exit 2 ;;
        esac
    done

    local udc
    udc=$(ls /sys/class/udc | head -n1)
    [ -n "$udc" ] || { log "no UDC found — is dtoverlay=dwc2,dr_mode=peripheral set?"; exit 1; }
    echo "$udc" > "$G/UDC"

    # Device nodes are root:root 0600 by default; hand them to the service group.
    sleep 0.2
    for n in /dev/hidg0 /dev/hidg1 /dev/hidg2 /dev/ttyGS0; do
        [ -e "$n" ] && chgrp crashcart "$n" 2>/dev/null && chmod 0660 "$n" || true
    done
    log "up: profile=$profile udc=$udc"
}

down() {
    [ -d "$G" ] || return 0
    echo "" > "$G/UDC" 2>/dev/null || true
    find "$G/configs" -maxdepth 2 -type l -exec rm {} \;
    rmdir "$G"/configs/c.1/strings/0x409 2>/dev/null || true
    rmdir "$G"/configs/c.1 2>/dev/null || true
    for f in "$G"/functions/*; do [ -d "$f" ] && rmdir "$f"; done
    rmdir "$G"/strings/0x409 2>/dev/null || true
    rmdir "$G"
    log "down"
}

status() {
    if [ -d "$G" ]; then
        echo "udc=$(cat "$G/UDC") state=$(cat /sys/class/udc/*/state 2>/dev/null | head -n1)"
        ls "$G/configs/c.1" | grep -v -e MaxPower -e bmAttributes -e strings
    else
        echo "gadget not configured"
    fi
}

case "${1:-}" in
    up) up "${2:-}" ;;
    down) down ;;
    status) status ;;
    *) echo "usage: $0 up [full|bios|custom] | down | status" >&2; exit 2 ;;
esac
