#!/bin/bash
# crashcart-network.sh — apply [network] mode from crashcart.toml using NetworkManager.
#   off         : all radios off, ethernet down -> no IP listeners reachable (standalone mode)
#   wifi-ap     : Pi hosts WPA2 AP, 10.42.0.1/24, DHCP for operator laptops
#   wifi-client : join an existing Wi-Fi network
#   ethernet    : DHCP on eth0 (Pi 4 only); Wi-Fi off
# Secrets come from /var/lib/crashcart/secrets (moved there by firstboot), never from the FAT copy.
set -euo pipefail
CFG=${CONFIG_TOOL:-/usr/lib/crashcart/crashcart-config}
SECRETS=/var/lib/crashcart/secrets
log() { echo "crashcart-network: $*" >&2; }

mode=$("$CFG" get network.mode)
serial=$(awk '/Serial/ {print $3}' /proc/cpuinfo | tail -c 7)
nmcli connection delete crashcart-ap >/dev/null 2>&1 || true
nmcli connection delete crashcart-client >/dev/null 2>&1 || true

case "$mode" in
    off)
        nmcli radio all off
        nmcli device disconnect eth0 >/dev/null 2>&1 || true
        rfkill block bluetooth || true
        ;;
    wifi-ap)
        ssid=$("$CFG" get network.wifi_ap.ssid); ssid=${ssid//\{serial\}/$serial}
        channel=$("$CFG" get network.wifi_ap.channel)
        psk=$(cat "$SECRETS/wifi_ap_psk")
        nmcli radio wifi on
        nmcli connection add type wifi ifname wlan0 con-name crashcart-ap autoconnect yes ssid "$ssid" \
            802-11-wireless.mode ap 802-11-wireless.band bg 802-11-wireless.channel "$channel" \
            wifi-sec.key-mgmt wpa-psk wifi-sec.proto rsn wifi-sec.pairwise ccmp wifi-sec.psk "$psk" \
            ipv4.method shared ipv4.addresses 10.42.0.1/24 ipv6.method disabled
        nmcli connection up crashcart-ap
        ;;
    wifi-client)
        ssid=$("$CFG" get network.wifi_client.ssid)
        psk=$(cat "$SECRETS/wifi_client_psk" 2>/dev/null || true)
        nmcli radio wifi on
        nmcli connection add type wifi ifname wlan0 con-name crashcart-client autoconnect yes ssid "$ssid" \
            ${psk:+wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$psk"}
        nmcli connection up crashcart-client
        ;;
    ethernet)
        nmcli radio wifi off
        nmcli device connect eth0 || log "eth0 not available"
        ;;
    *) log "unknown network.mode '$mode'"; exit 2 ;;
esac
rfkill block bluetooth 2>/dev/null || true   # Bluetooth is never used
log "applied mode=$mode"
