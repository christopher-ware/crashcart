#!/bin/bash
# crashcart-firstboot.sh — one-time provisioning (SPEC.md §3.2, §4, §9).
#   1. Grow root (p2) to ROOT_SIZE and create the data partition (p3) in the remaining space.
#   2. Move secrets out of /boot/firmware/crashcart.toml into /var/lib/crashcart/secrets; scrub the FAT copy.
#   3. Generate missing secrets: Wi-Fi AP passphrase, API token, admin password, TLS cert, audit Ed25519 key.
#   4. Write generated credentials to /boot/firmware/crashcart-credentials.txt for the operator.
#   5. Enable read-only root (overlayfs) and reboot.
#
# STATUS: scaffold — partitioning steps must be verified on real hardware (M2).
set -euo pipefail
ROOT_SIZE=${ROOT_SIZE:-4GiB}
BOOT=/boot/firmware
DATA=/var/lib/crashcart
DONE=$DATA/.firstboot-done
log() { echo "crashcart-firstboot: $*" >&2; }

[ -f "$DONE" ] && { log "already done"; exit 0; }

rootpart=$(findmnt -no SOURCE /)               # e.g. /dev/mmcblk0p2
disk=/dev/$(lsblk -no PKNAME "$rootpart")      # e.g. /dev/mmcblk0
p() { [[ $disk =~ [0-9]$ ]] && echo "${disk}p$1" || echo "${disk}$1"; }

# --- 1. partitions --------------------------------------------------------------------------
if ! blkid -L crashcart-data >/dev/null 2>&1; then
    log "resizing root to $ROOT_SIZE and creating data partition on $disk"
    echo ",$ROOT_SIZE" | sfdisk --no-reread --force -N 2 "$disk"
    partx -u "$disk"
    resize2fs "$rootpart"
    echo ",+,L" | sfdisk --no-reread --force --append "$disk"
    partx -a "$disk" 2>/dev/null || partx -u "$disk"
    udevadm settle
    mkfs.ext4 -F -L crashcart-data "$(p 3)"
fi
grep -q crashcart-data /etc/fstab || \
    echo "LABEL=crashcart-data $DATA ext4 defaults,noatime,nodev,nosuid,commit=30 0 2" >> /etc/fstab
mkdir -p "$DATA"
mountpoint -q "$DATA" || mount "$DATA"
install -d -m 0750 -o root -g crashcart "$DATA"/{images,recordings,audit,scripts}
install -d -m 0700 -o root -g root "$DATA"/secrets "$DATA"/tls
chown crashcart:crashcart "$DATA"/{images,recordings,audit,scripts}

# --- 2/3. secrets --------------------------------------------------------------------------
CFG=/usr/lib/crashcart/crashcart-config
S=$DATA/secrets
creds=()
gen() { python3 -c "import secrets;print(secrets.token_urlsafe($1))"; }

psk=$("$CFG" get network.wifi_ap.passphrase)
if [ -z "$psk" ]; then psk=$(gen 12); creds+=("Wi-Fi AP passphrase: $psk"); fi
printf '%s' "$psk" > "$S/wifi_ap_psk"
"$CFG" get network.wifi_client.passphrase | tr -d '\n' > "$S/wifi_client_psk"

admin=$("$CFG" get auth.admin_password)
if [ -z "$admin" ]; then admin=$(gen 12); creds+=("Admin password: $admin"); fi
python3 - "$admin" > "$S/admin_password.scrypt" <<'PY'
import base64, hashlib, os, sys
salt = os.urandom(16)
h = hashlib.scrypt(sys.argv[1].encode(), salt=salt, n=2**14, r=8, p=1)
print("scrypt$16384$8$1$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode())
PY

token=$(gen 32)
creds+=("API token (admin): $token")
{
    printf '%s admin\n' "$(printf '%s' "$token" | sha256sum | cut -d' ' -f1)"
    for t in $("$CFG" get auth.api_tokens --list); do
        printf '%s control\n' "$(printf '%s' "$t" | sha256sum | cut -d' ' -f1)"
    done
} > "$S/tokens.sha256"

# TLS
host=$("$CFG" get device.hostname)
if [ "$("$CFG" get tls.mode)" = provided ] && [ -f "$BOOT/crashcart-tls.crt" ]; then
    mv "$BOOT/crashcart-tls.crt" "$DATA/tls/cert.pem"; mv "$BOOT/crashcart-tls.key" "$DATA/tls/key.pem"
else
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3650 \
        -keyout "$DATA/tls/key.pem" -out "$DATA/tls/cert.pem" -subj "/CN=$host" \
        -addext "subjectAltName=DNS:$host,DNS:$host.local,IP:10.42.0.1" 2>/dev/null
fi
creds+=("TLS cert SHA-256: $(openssl x509 -in "$DATA/tls/cert.pem" -noout -fingerprint -sha256 | cut -d= -f2)")

# Audit signing key
openssl genpkey -algorithm ed25519 -out "$S/audit_ed25519.pem"
openssl pkey -in "$S/audit_ed25519.pem" -pubout -out "$DATA/audit/device_ed25519.pub"
creds+=("Audit public key: see $DATA/audit/device_ed25519.pub (also exported via /api/v1/audit/export)")
chmod 0600 "$S"/*; chgrp crashcart "$S" "$S"/tokens.sha256 "$S"/admin_password.scrypt; chmod 0750 "$S"
chmod 0640 "$S"/tokens.sha256 "$S"/admin_password.scrypt "$DATA"/tls/key.pem; chgrp crashcart "$DATA"/tls "$DATA"/tls/key.pem
chmod 0750 "$DATA"/tls

# Scrub secrets from the FAT copy (keep structure/comments)
python3 - "$BOOT/crashcart.toml" <<'PY'
import re, sys, pathlib
p = pathlib.Path(sys.argv[1])
if p.exists():
    s = p.read_text()
    s = re.sub(r'(?m)^(\s*(passphrase|admin_password)\s*=\s*)"[^"]*"', r'\1""  # moved to device on first boot', s)
    s = re.sub(r'(?m)^(\s*api_tokens\s*=\s*)\[[^\]]*\]', r'\1[]  # moved to device on first boot', s)
    p.write_text(s)
PY

# --- 4. credentials for the operator -------------------------------------------------------
{
    echo "CrashCart credentials — generated $(date -u +%FT%TZ)"
    echo "Device serial: $(awk '/Serial/ {print $3}' /proc/cpuinfo)"
    printf '%s\n' "${creds[@]}"
    echo
    echo "DELETE THIS FILE after recording these values."
} > "$BOOT/crashcart-credentials.txt"
sync

# --- 5. read-only root ---------------------------------------------------------------------
touch "$DONE"
raspi-config nonint enable_overlayfs || log "WARNING: overlayfs enable failed; root stays read-write"
log "provisioning complete; rebooting"
systemctl reboot
