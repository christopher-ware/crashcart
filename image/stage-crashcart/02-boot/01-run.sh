#!/bin/bash -e
BOOT="${ROOTFS_DIR}/boot/firmware"
cat >> "$BOOT/config.txt" <<'CFG'

# ---- CrashCart ----
[all]
# USB OTG/USB-C port acts as the gadget toward the host
dtoverlay=dwc2,dr_mode=peripheral
camera_auto_detect=0
display_auto_detect=0
disable_splash=1

[pi02]
# HDMI->CSI-2 bridge (TC358743) on the camera connector
dtoverlay=tc358743

[pi4]
# Capture via UVC on USB-A ports; nothing extra needed

[all]
CFG
# CMA for the CSI capture buffers. Drop the auto-resize hooks: legacy init=…/firstboot and trixie's initramfs
# "resize" token (it would grow p2 to the whole card; crashcart-firstboot sizes p2 to ROOT_SIZE and adds p3).
sed -i -e 's| init=/usr/lib/raspberrypi-sys-mods/firstboot||' -e 's| resize\b||' -e 's|$| cma=128M modules-load=dwc2,libcomposite|' "$BOOT/cmdline.txt"
