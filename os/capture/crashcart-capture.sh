#!/bin/bash
# crashcart-capture.sh — detect capture source and exec ustreamer on 127.0.0.1:8081.
#   CSI (TC358743 via unicam): load EDID, apply detected DV timings, UYVY -> HW JPEG (M2M-IMAGE)
#   UVC (HDMI dongle / webcam / HDMI-to-webcam box): MJPEG passthrough (HW) or CPU encode fallback
set -euo pipefail
CFG=${CONFIG_TOOL:-/usr/lib/crashcart/crashcart-config}
EDID=${CRASHCART_EDID:-/usr/lib/crashcart/crashcart-edid.hex}
log() { echo "crashcart-capture: $*" >&2; }

source=$("$CFG" get capture.source)
device=$("$CFG" get capture.device)
res=$("$CFG" get capture.resolution)
fps=$("$CFG" get capture.fps)
quality=$("$CFG" get capture.quality)

driver_of() { v4l2-ctl -d "$1" --info 2>/dev/null | awk -F: '/Driver name/ {gsub(/ /,"",$2); print $2}'; }
is_capture() { v4l2-ctl -d "$1" --info 2>/dev/null | grep -q "Video Capture"; }

find_dev() { # $1 = csi|uvc
    for d in /dev/video*; do
        [ -c "$d" ] || continue
        is_capture "$d" || continue
        drv=$(driver_of "$d")
        case "$1:$drv" in
            csi:unicam|csi:bcm2835-unicam|csi:rp1-cfe) echo "$d"; return 0 ;;
            uvc:uvcvideo) echo "$d"; return 0 ;;
        esac
    done
    return 1
}

if [ -z "$device" ]; then
    case "$source" in
        csi) device=$(find_dev csi) ;;
        uvc) device=$(find_dev uvc) ;;
        auto) device=$(find_dev csi || find_dev uvc || true) ;;
    esac
fi
[ -n "$device" ] || { log "no capture device found (source=$source)"; exit 1; }
drv=$(driver_of "$device")
log "using $device (driver=$drv)"

common=(--device="$device" --host=127.0.0.1 --port=8081 --persistent --drop-same-frames=30
        --desired-fps="$fps" --quality="$quality" --slowdown)

case "$drv" in
    unicam|bcm2835-unicam|rp1-cfe)
        # TODO(M2): newer kernels' unicam is media-controller based; if direct node config fails,
        # configure the pipeline with media-ctl (tc358743 subdev -> unicam) before streaming.
        v4l2-ctl -d "$device" --set-edid=file="$EDID",format=hex --fix-edid-checksums || log "EDID load failed"
        sleep 1
        v4l2-ctl -d "$device" --query-dv-timings >/dev/null 2>&1 && v4l2-ctl -d "$device" --set-dv-bt-timings query || \
            log "no HDMI signal yet; ustreamer will wait (--persistent)"
        exec ustreamer "${common[@]}" --format=UYVY --encoder=M2M-IMAGE --dv-timings --buffers=3
        ;;
    uvcvideo)
        if v4l2-ctl -d "$device" --list-formats 2>/dev/null | grep -q MJPG; then
            exec ustreamer "${common[@]}" --format=MJPEG --encoder=HW --resolution="$res"
        else
            exec ustreamer "${common[@]}" --format=YUYV --encoder=CPU --resolution="$res"
        fi
        ;;
    *) log "unsupported driver '$drv'"; exit 1 ;;
esac
