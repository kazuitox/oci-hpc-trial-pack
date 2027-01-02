"""Publish only aggregate Slurm and Autoscaling status for the Grok workspace."""
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import stat
import sys
import subprocess
import tempfile

JST = timezone(timedelta(hours=9), "JST")
INVENTORY = Path("/etc/ansible/hosts")
OWNER = "oci_hpc_autoscaling_deployment"
OCI_STATES = set("MOVING PROVISIONING RUNNING STARTING STOPPING STOPPED CREATING_IMAGE TERMINATING TERMINATED".split())
OUTPUT = Path("/var/lib/oci-hpc-live")
WORKSPACES = Path("/opt/oci-hpc/autoscaling/clusters")
JOB_STATES = set("PENDING RUNNING COMPLETING CONFIGURING SUSPENDED STOPPED RESIZING".split())
PENDING_REASONS = set("Priority Resources Dependency ReqNodeNotAvail BeginTime Licenses JobHeldUser JobHeldAdmin".split())
NODE_STATES = set("idle allocated mixed completing down drain drained draining fail failing future maint planned reserved unknown inval reboot_requested reboot_issued".split())


def query(*command):
    return subprocess.run(
        command, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, timeout=7, env={"PATH": "/usr/bin", "LC_ALL": "C"},
    ).stdout.splitlines()


def jobs():
    states, reasons = Counter(), Counter()
    for row in query("/usr/bin/squeue", "--local", "--all", "--noheader", "--array", "--format=%T|%r"):
        state, reason = (field.strip() for field in row.split("|", 1))
        states[state if state in JOB_STATES else "OTHER"] += 1
        if state == "PENDING":
            reasons[reason if reason in PENDING_REASONS else "OTHER"] += 1
    return {"by_state": dict(states), "pending_by_reason": dict(reasons)}


def nodes(now=None):
    states = Counter()
    observed = {}
    for row in query("/usr/bin/sinfo", "--local", "--all", "--noheader", "--Node", "--future", "--format=%N|%T"):
        node, state = (field.strip() for field in row.split("|", 1))
        if not node or node in ("n/a", "(null)"):
            continue
        # Preserve the unresponsive flag and deduplicate nodes in several partitions.
        base = state.rstrip("*~#!%$@^-")
        flags = state[len(base):]
        status = base if base in NODE_STATES else "other"
        if flags:
            flag = next((label for marker, label in (
                ("*", "not_responding"), ("#", "powering_up"),
                ("~", "powered_off"), ("%", "powering_down"), ("!", "pending_power_down"),
            ) if marker in flags), "flagged")
            status += "_" + flag
        observed.setdefault(node, set()).add(status)
    for statuses in observed.values():
        states[next(iter(statuses)) if len(statuses) == 1 else "inconsistent"] += 1
    result = {"by_state": dict(states), "autoscaling_slot_limit": len(observed),
              "idle_now": states["idle"]}
    if states["idle"]:
        idle_nodes = {name for name, values in observed.items() if values == {"idle"}}
        result["idle_cleanup"] = probe(lambda: idle_estimates(idle_nodes, now or datetime.now(timezone.utc)))
    return result


def oci_scope():
    # These fields come from the primary inventory, regardless of notification settings.
    fields = {}
    with INVENTORY.open() as stream:
        for line in stream:
            match = re.fullmatch(
                r'slurm_notification_(region|compartment_id|deployment_id|local_user)\s*=\s*(.+)',
                line.strip())
            if match:
                key, value = match.groups()
                value = value.strip('"')
                if fields.setdefault(key, value) != value:
                    raise ValueError("Conflicting scope")
    patterns = {"region": r"[a-z0-9]+(?:-[a-z0-9]+)+",
                "compartment_id": r"ocid1\.compartment\.[a-z0-9.-]+",
                "deployment_id": r"[a-f0-9]{32}", "local_user": r"opc|ubuntu"}
    if any(not re.fullmatch(pattern, fields.get(key, "")) for key, pattern in patterns.items()):
        raise ValueError("Invalid deployment scope")
    return fields


def oci_instances():
    scope = oci_scope()
    user = scope["local_user"]
    candidates = ("/usr/local/bin/oci", "/usr/bin/oci", "/opt/oci-cli/bin/oci",
                  "/home/{}/.local/bin/oci".format(user), "/home/{}/bin/oci".format(user))
    executable = next((path for path in candidates if os.access(path, os.X_OK)), None)
    if not executable:
        return {"status": "UNKNOWN", "reason": "cli_unavailable"}
    # Run the installed CLI as the Controller operator, never as root.
    command = ["/usr/sbin/runuser", "-u", user, "--", executable, "compute", "instance", "list",
               "--auth", "instance_principal", "--region", scope["region"],
               "--compartment-id", scope["compartment_id"], "--all", "--output", "json",
               "--max-retries", "0", "--connection-timeout", "4", "--read-timeout", "8"]
    response = subprocess.run(command, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=16, env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LC_ALL": "C.UTF-8"})
    result = json.loads(response.stdout)
    if not isinstance(result, dict) or not isinstance(result.get("data"), list):
        raise ValueError("Incomplete instance list")
    states = Counter()
    for row in result["data"]:
        if not isinstance(row, dict) or not isinstance(row.get("freeform-tags"), dict):
            raise ValueError("Missing ownership information")
        if row["freeform-tags"].get(OWNER) != scope["deployment_id"]:
            continue
        state = row.get("lifecycle-state")
        if not isinstance(state, str) or state not in OCI_STATES:
            raise ValueError("Invalid lifecycle state")
        if state != "TERMINATED":
            states[state] += 1
    return {"dynamic_instances_by_state": dict(states), "running_now": states["RUNNING"]}


LOGS = Path("/opt/oci-hpc/logs")
MAX_LOG_BYTES = 2 * 1024 * 1024


def bounded_text(path, limit=512):
    """Read only a regular, unlinked file under the expected directories."""
    if path.resolve(strict=True) != path:
        raise ValueError("Unexpected link")
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise ValueError("Unexpected file")
        if metadata.st_size > limit:
            if limit != MAX_LOG_BYTES:
                raise ValueError("Oversized marker")
            stream.seek(-limit, os.SEEK_END)
            stream.readline(limit)
        return stream.read(limit).decode("utf-8", errors="replace")


SCHEDULER = Path("/opt/oci-hpc/autoscaling/crontab/autoscale_slurm_disable-resize.sh")


def idle_estimates(idle_nodes, now):
    """Use only dynamic groups admitted by the scheduler's own idle checks."""
    with INVENTORY.open() as stream:
        enabled = [line.strip() for line in stream if re.match(r"^autoscaling\s*=", line)]
    if len(enabled) != 1 or not re.fullmatch(r"autoscaling\s*=\s*true", enabled[0]):
        return {"status": "NOT_ENABLED"}
    settings = re.findall(r"^idle_time[ \t]*=[ \t]*(\d{1,9})[ \t]*(?:#.*)?$",
                          bounded_text(SCHEDULER, MAX_LOG_BYTES), re.M)
    if len(settings) != 1:
        raise ValueError("Ambiguous scheduler setting")
    threshold = int(settings[0])
    # The scheduler prints its local clock and the minimum idle age across the group.
    local_now = now.astimezone().replace(tzinfo=None)
    cycle = None
    groups = {}
    for day in (local_now.date() - timedelta(days=1), local_now.date()):
        try:
            log = bounded_text(LOGS / day.strftime("crontab_slurm_%Y%m%d.log"), MAX_LOG_BYTES)
        except FileNotFoundError:
            continue
        for line in log.splitlines():
            if re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", line):
                cycle = datetime.strptime(line, "%Y-%m-%d %H:%M:%S")
                groups.clear()
            elif cycle is not None:
                match = re.fullmatch(
                    r"([a-zA-Z0-9_.-]+)\[([a-zA-Z0-9_.,-]+)\] is too young to die : (\d{1,9}) sec", line)
                if match:
                    name, members, seconds = match.groups()
                    groups[name] = (set(members.split(",")), int(seconds))
    if cycle is None or not 0 <= (local_now - cycle).total_seconds() <= 120:
        return {"status": "NO_RECENT_CYCLE"}
    estimates = []
    for name, (members, seconds) in groups.items():
        if name in (".", "..") or not members.issubset(idle_nodes):
            continue
        folder = WORKSPACES / name
        if not folder.is_dir() or folder.is_symlink():
            continue
        if any((folder / flag).exists() for flag in (
                "currently_building", "currently_destroying", ".autoscale-delete.json", ".autoscale-verify.json")):
            continue
        if (folder / "cluster_id").stat().st_mtime > cycle.timestamp():
            continue
        elapsed = seconds + int((local_now - cycle).total_seconds())
        remaining = max(0, threshold - elapsed)
        estimates.append({"nodes": len(members), "remaining_seconds": remaining,
                          "eligible_at_jst": (now + timedelta(seconds=remaining)).astimezone(JST).strftime(
                              "%Y-%m-%d %H:%M:%S JST")})
    return {"status": "OK", "idle_limit_seconds": threshold,
            "groups": sorted(estimates, key=lambda item: item["remaining_seconds"])}


def cron_evidence(name, stamp, count, shape, queue):
    # Cron headers and cluster_id use Controller local time. Cover a midnight rollover.
    today = datetime.now().date()
    dates = sorted({stamp.date(), today - timedelta(days=1), today})
    found = False
    evidence = "NO_MATCH"
    request = re.compile(r"\[\s*['\"]?" + str(count) + r"['\"]?\s*,\s*['\"]" +
                         re.escape(shape) + r"['\"]\s*,\s*['\"]" + re.escape(queue) + r"['\"]")
    for day in dates:
        try:
            lines = bounded_text(LOGS / day.strftime("crontab_slurm_%Y%m%d.log"), MAX_LOG_BYTES)
        except (OSError, ValueError):
            continue
        found = True
        current = False
        for line in lines.splitlines():
            line = line.strip()
            if re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", line):
                current = line >= stamp.strftime("%Y-%m-%d %H:%M:%S")
            elif current and line == "Started to build " + name:
                return "BUILD_STARTED"
            elif current and line.endswith(" cluster_building") and request.search(line):
                evidence = "MATCHING_BUILD_CANDIDATE"
    return evidence if found else "UNAVAILABLE"


def creation_stage(cluster_id):
    try:
        text = bounded_text(LOGS / ("create_" + cluster_id + ".log"), MAX_LOG_BYTES)
    except (OSError, ValueError):
        return "UNAVAILABLE"
    stage = "NO_MATCH"
    for line in re.sub(r"\x1b\[[0-9;]*m", "", text).splitlines():
        if re.fullmatch(r"\d{12}", line.strip()):
            stage = "INITIALIZING"
        elif re.search(r"\bError:|FAILED!|UNREACHABLE!|\bfailed=[1-9]", line):
            stage = "ERROR_OBSERVED"
        elif "Apply complete!" in line:
            stage = "APPLY_COMPLETE"
        elif stage != "ERROR_OBSERVED":
            if "PLAY [" in line or "TASK [" in line:
                stage = "CONFIGURING"
            elif re.search(r"\boci_core_(?:instance_pool|instance|cluster_network)\.[^ ]+: (?:Still creating|Creating)", line):
                stage = "CREATING"
    return stage


def building_evidence(path):
    marker = path / "currently_building"
    if not marker.exists() or (path / "currently_destroying").exists() or (path / ".autoscale-delete.json").exists():
        return None
    cluster_id = bounded_text(path / "cluster_id").strip()
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}_\d{12}", cluster_id) or cluster_id[:-13] != path.name:
        raise ValueError("Inconsistent generation")
    stamp = datetime.strptime(cluster_id[-12:], "%Y%m%d%H%M")
    build = bounded_text(marker)
    number, shape, queue = build.split()
    if not re.fullmatch(r"[1-9]\d{0,7}", number):
        raise ValueError("Invalid node count")
    count = int(number)
    stage = creation_stage(cluster_id)
    cron = cron_evidence(path.name, stamp, count, shape, queue)
    if (bounded_text(marker) != build or bounded_text(path / "cluster_id").strip() != cluster_id
            or (path / "currently_destroying").exists() or (path / ".autoscale-delete.json").exists()):
        raise ValueError("Build changed during sampling")
    return {"requested_nodes": count, "cron": cron, "create_log": stage}


def autoscaling():
    # Use the kernel's lock table without taking a lock or reading workspace contents.
    locks = set()
    for line in Path("/proc/locks").read_text().splitlines():
        parts = line.split()
        if len(parts) >= 6 and parts[1:4] == ["FLOCK", "ADVISORY", "WRITE"]:
            major, minor, inode = parts[5].split(":")
            locks.add((int(major, 16), int(minor, 16), int(inode)))
    stages = Counter()
    builds = []
    with os.scandir(WORKSPACES) as workspaces:
        for workspace in workspaces:
            if not workspace.is_dir(follow_symlinks=False):
                continue
            path = Path(workspace.path)
            try:
                lock = (path / ".autoscale-operation.lock").lstat()
            except FileNotFoundError:
                continue
            identity = (os.major(lock.st_dev), os.minor(lock.st_dev), lock.st_ino)
            if not stat.S_ISREG(lock.st_mode) or identity not in locks:
                continue
            try:
                build = building_evidence(path)
            except (OSError, ValueError):
                build = {"status": "UNKNOWN"}
            if build:
                builds.append(build)
            if (path / ".before-first-apply").exists():
                stages["before_first_apply_started"] += 1
            elif (path / ".before-configure").exists():
                stages["before_slurm_configuration_started"] += 1
            elif (path / ".slurm-configure-started").exists():
                stages["slurm_configuration_marker_present"] += 1
            else:
                stages["stage_unknown"] += 1
    result = {"locked_workspaces_by_marker": dict(stages)}
    if builds:
        result["builds"] = builds
    return result


def probe(collect):
    try:
        return {"status": "OK", **collect()}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"status": "UNKNOWN", "reason": "collection_failed"}


def snapshot():
    now = datetime.now(timezone.utc)
    return {
        "collected_at_jst": now.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S JST"),
        "collected_at_utc": now.isoformat(timespec="seconds"),
        "jobs": probe(jobs),
        "nodes": probe(lambda: nodes(now)),
        "autoscaling": probe(autoscaling),
        "oci": probe(oci_instances),
    }


def main():
    result = snapshot()
    if sys.argv[1:] == ["--stdout"]:
        print(json.dumps(result))
        return
    with tempfile.NamedTemporaryFile(mode="w", dir=OUTPUT, delete=False) as stream:
        try:
            json.dump(result, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fchmod(stream.fileno(), 0o640)
            os.replace(stream.name, OUTPUT / "status.json")
        finally:
            if os.path.exists(stream.name):
                os.unlink(stream.name)


if __name__ == "__main__":
    main()
