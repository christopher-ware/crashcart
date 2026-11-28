#!/bin/bash -e
# Runs on the build host with ROOTFS_DIR set; files/ is populated by image/build.sh.
F=files
install -d "${ROOTFS_DIR}/usr/lib/crashcart" "${ROOTFS_DIR}/etc/crashcart" "${ROOTFS_DIR}/var/lib/crashcart"
install -m 0755 $F/os/gadget/crashcart-gadget.sh       "${ROOTFS_DIR}/usr/lib/crashcart/"
install -m 0755 $F/os/capture/crashcart-capture.sh     "${ROOTFS_DIR}/usr/lib/crashcart/"
install -m 0644 $F/os/capture/crashcart-edid.hex       "${ROOTFS_DIR}/usr/lib/crashcart/"
install -m 0755 $F/os/network/crashcart-network.sh     "${ROOTFS_DIR}/usr/lib/crashcart/"
install -m 0755 $F/os/firstboot/crashcart-firstboot.sh "${ROOTFS_DIR}/usr/lib/crashcart/"
install -m 0755 $F/os/lib/crashcart-config             "${ROOTFS_DIR}/usr/lib/crashcart/"
install -m 0644 $F/common/keymap/us.json               "${ROOTFS_DIR}/usr/lib/crashcart/keymap-us.json"
install -m 0644 $F/os/systemd/*.service                "${ROOTFS_DIR}/etc/systemd/system/"
install -m 0644 $F/os/config/crashcart.toml.example    "${ROOTFS_DIR}/boot/firmware/crashcart.toml"

# core service (bake-off winner), staged by build.sh into files/crashcartd/
if [ -x $F/crashcartd/crashcartd ]; then
    install -m 0755 $F/crashcartd/crashcartd "${ROOTFS_DIR}/usr/lib/crashcart/crashcartd"
else
    cp -a $F/crashcartd "${ROOTFS_DIR}/usr/lib/crashcart/crashcartd.d"
fi
cat > "${ROOTFS_DIR}/etc/crashcart/crashcartd.env" <<ENV
CRASHCART_LISTEN=0.0.0.0:443
CRASHCART_KEYMAP=/usr/lib/crashcart/keymap-us.json
CRASHCART_AUDIT_DIR=/var/lib/crashcart/audit
CRASHCART_TOKENS_FILE=/var/lib/crashcart/secrets/tokens.sha256
ENV

on_chroot <<'CHROOT'
groupadd -r crashcart || true
id crashcart >/dev/null 2>&1 || useradd -r -g crashcart -G video,dialout -d /var/lib/crashcart -s /usr/sbin/nologin crashcart
passwd -l ccadmin || true
systemctl enable crashcart-firstboot crashcart-gadget crashcart-capture crashcart-network crashcartd
systemctl disable ssh 2>/dev/null || true
systemctl disable bluetooth hciuart 2>/dev/null || true
systemctl mask userconfig 2>/dev/null || true
if [ -d /usr/lib/crashcart/crashcartd.d ] && [ -f /usr/lib/crashcart/crashcartd.d/requirements.txt ]; then
    python3 -m venv /usr/lib/crashcart/venv
    /usr/lib/crashcart/venv/bin/pip install --no-cache-dir -r /usr/lib/crashcart/crashcartd.d/requirements.txt
fi
CHROOT
