#!/bin/sh
# Adjust only the default profile produced in the initrd.
set -eu
profile=/run/NetworkManager/system-connections/default_connection.nmconnection
[ -f "$profile" ] && [ ! -L "$profile" ] || exit 0
temporary=$(mktemp "${profile}.oci-hpc.XXXXXX")
trap 'rm -f "$temporary"' EXIT
if ! awk '
    /^\[[^]]+\]$/ {
        section = $0
        if (section == "[ipv4]") ipv4_sections++
        if (section == "[ipv6]") {
            ipv6_sections++
            print
            print "method=disabled"
            next
        }
        print
        next
    }
    section == "[ipv4]" && /^method=/ {
        if ($0 == "method=auto") ipv4_auto++
        print
        print "required-timeout=5000"
        next
    }
    section == "[ipv4]" && /^required-timeout=/ { next }
    section == "[ipv6]" && /^method=/ {
        if ($0 == "method=auto" || $0 == "method=disabled") ipv6_supported++
        next
    }
    section == "[ipv6]" { next }
    { print }
    END {
        if (ipv4_sections != 1 || ipv6_sections != 1 || ipv4_auto != 1 || ipv6_supported != 1)
            exit 1
    }
' "$profile" > "$temporary"; then
    echo "oci-hpc: unexpected initrd default network profile; left unchanged" >&2
    exit 0
fi
chmod 0600 "$temporary"
mv -f "$temporary" "$profile"
echo "oci-hpc: initrd default profile uses IPv4 automatic configuration with a 5-second wait and IPv6 disabled"
