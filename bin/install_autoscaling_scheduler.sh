#!/bin/bash
# Install from the staged file, retaining the controller's local idle timeout.
set -eu
cd "$1"
scheduler=autoscaling/crontab/autoscale_slurm_disable-resize.sh
if [[ -f "$scheduler" ]]; then
    idle=$(sed -nE 's/^idle_time[[:space:]]*=[[:space:]]*([0-9]+)[[:space:]]*$/\1/p' "$scheduler")
    if [[ "$idle" =~ ^[0-9]+$ ]]; then
        sed -i.bak -E "s/^idle_time = [0-9]+$/idle_time = $idle/" "$scheduler.new"
        rm -f "$scheduler.new.bak"
    fi
fi
chmod 755 "$scheduler.new"
mv -f "$scheduler.new" "$scheduler"
shift
sha256sum "$@" > conf/autoscaling.sha256.new
mv -f conf/autoscaling.sha256.new conf/autoscaling.sha256
