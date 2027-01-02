#!/bin/python3
import fcntl
import ipaddress
from pathlib import Path
import subprocess
import datetime
import time
import sys, os
import traceback
import json
import copy
import yaml
import re
import uuid
import shutil
import tempfile

lockfile = '/opt/oci-hpc/autoscaling/clusters/.scheduler.lock'
queues_conf_file = "/opt/oci-hpc/conf/queues.conf"
idle_time = 600
script_path = '/opt/oci-hpc/bin'
sys.path.insert(0, script_path)
from autoscaling_requests import creationRequests, dynamic_type, NODE_UNAVAILABLE_DESCRIPTION
slurm_command_timeout = 20
delete_acceptance_timeout = 10

class SafetyCheckError(RuntimeError):
    """A deletion precondition could not be proved."""

    def __init__(self, message, outcome_unknown=False):
        super().__init__(message)
        self.outcome_unknown = outcome_unknown


def runSlurm(args):
    # Do not let inherited output filters hide jobs or make timestamps relative.
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(('SQUEUE_', 'SINFO_'))}
    env['SLURM_TIME_FORMAT'] = '%Y-%m-%dT%H:%M:%S'
    env['LC_ALL'] = 'C'
    command = args
    if args[:2] == ['scontrol', 'update'] and os.geteuid() != 0:
        executable = shutil.which('scontrol')
        if executable is None:
            raise SafetyCheckError('scontrol executable was not found')
        command = ['sudo', '-n', executable] + args[1:]
    try:
        result = subprocess.run(command, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True,
                                timeout=slurm_command_timeout, env=env)
    except subprocess.TimeoutExpired as error:
        # The controller may have applied the update before the client timed out.
        raise SafetyCheckError(str(error), outcome_unknown=True)
    except OSError as error:
        raise SafetyCheckError(str(error))
    if result.returncode != 0:
        raise SafetyCheckError('{} failed ({}): {}'.format(
            args[0], result.returncode, result.stderr.strip()))
    return result.stdout


def stateTokens(snapshot):
    return {part.strip('*').upper() for part in snapshot['State'].split('+') if part}


def getNodeSnapshot(node, include_future=False):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', node):
        raise SafetyCheckError('Invalid node name: ' + node)
    args = ['scontrol', '--local', '--oneliner']
    if include_future:
        args.append('--future')
    output = runSlurm(args + ['show', 'node', node])
    fields = dict(re.findall(r'(?:^|\s)([A-Za-z][A-Za-z0-9_]*)=(\S+)', output))
    if (fields.get('NodeName') != node or not fields.get('State') or
            not fields.get('CPUAlloc', '').isdigit()):
        raise SafetyCheckError('Incomplete node information: ' + node)
    reason = re.search(r'(?:^|\s)Reason=(.*)', output)
    fields['Reason'] = re.split(r'\s+\[', reason.group(1), maxsplit=1)[0].strip() if reason else ''
    return fields


def nodeIsQuiescent(snapshot):
    # CPUAlloc is an extra guard, never the proof of idleness: squeue is checked
    # separately because SUSPENDED jobs can report zero allocated CPUs.
    states = stateTokens(snapshot)
    active = {'ALLOCATED', 'MIXED', 'COMPLETING', 'POWERING_UP',
              'POWERING_DOWN', 'REBOOT_ISSUED'}
    return int(snapshot['CPUAlloc']) == 0 and not states.intersection(active) and bool(
        states.intersection({'IDLE', 'DOWN', 'FAIL', 'FAILING', 'UNKNOWN'}))


def nodeHasFailureState(snapshot):
    return bool(stateTokens(snapshot).intersection(
        {'DOWN', 'FAIL', 'FAILING', 'INVALID_REG', 'NOT_RESPONDING', 'DRAIN'}))


def parseSlurmTime(value):
    if not value or value.upper() in ('UNKNOWN', 'NONE', 'N/A'):
        return None
    try:
        return datetime.datetime.strptime(value, '%Y-%m-%dT%H:%M:%S')
    except ValueError:
        return None


def getIdleTime(node, snapshot=None, now=None):
    snapshot = getNodeSnapshot(node) if snapshot is None else snapshot
    if not nodeIsQuiescent(snapshot):
        return None
    # LastBusyTime is updated only after Slurm has finished the job's cleanup.
    # A newly registered node must also age from SlurmdStartTime. Either field
    # can legitimately be Unknown on a failed node, so do not invent a date.
    timestamps = [parseSlurmTime(snapshot.get(field))
                  for field in ('LastBusyTime', 'SlurmdStartTime')]
    timestamps = [timestamp for timestamp in timestamps if timestamp is not None]
    if not timestamps:
        return None
    duration = ((now or datetime.datetime.now()) - max(timestamps)).total_seconds()
    return duration if duration >= 0 else None


def nodeMayBeDeleted(node, snapshot):
    duration = getIdleTime(node, snapshot)
    if duration is not None and duration >= idle_time:
        return True
    # A failed, unused node with missing timestamps is reclaimed only after the
    # same two squeue checks and DRAIN fence used for every deletion. This is a
    # failure-recovery path, not a fabricated "old idle" timestamp.
    return duration is None and nodeIsQuiescent(snapshot) and nodeHasFailureState(snapshot)


def ensureNoJobs(nodes):
    output = runSlurm(['squeue', '--local', '--all', '--noheader', '--array',
                      '--states=all', '--nodes=' + ','.join(nodes),
                      '--format=%i|%T|%N'])
    checkJobRows(output)


def checkJobRows(output, targets=None):
    # Before DRAIN squeue filters by node. After FUTURE, Slurm 23.02
    # rejects that filter, so intersect the entire local queue with the
    # journaled nodes. Never interpret a failed query as an empty queue.
    expanded = {}
    terminal = {'COMPLETED', 'CANCELLED', 'FAILED', 'TIMEOUT', 'NODE_FAIL',
                'PREEMPTED', 'BOOT_FAIL', 'DEADLINE', 'OUT_OF_MEMORY'}
    for line in output.splitlines():
        if not line.strip():
            continue
        fields = [value.strip() for value in line.split('|')]
        if len(fields) != 3 or not fields[0] or not fields[1]:
            raise SafetyCheckError('Unrecognized squeue result: ' + line)
        state, hosts = fields[1].upper(), fields[2]
        if state in terminal:
            continue
        if targets is not None:
            if hosts in ('', '(null)', 'N/A'):
                if state == 'PENDING':
                    continue
                raise SafetyCheckError('Missing job allocation: ' + line)
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.,\[\]-]*', hosts):
                raise SafetyCheckError('Invalid job allocation: ' + line)
            if hosts not in expanded:
                names = runSlurm(['scontrol', 'show', 'hostnames', hosts]).split()
                if not names or not all(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', n) for n in names):
                    raise SafetyCheckError('Cannot expand allocation: ' + hosts)
                expanded[hosts] = set(names)
            if targets.isdisjoint(expanded[hosts]):
                continue
        raise SafetyCheckError('Job {} is {} on {}'.format(*fields))


def waitForDeleteAcceptance(cluster_name, process):
    marker = os.path.join(clusters_path, cluster_name, 'currently_destroying')
    deadline = time.monotonic() + delete_acceptance_timeout
    while time.monotonic() < deadline:
        if os.path.isfile(marker):
            return True
        status = process.poll()
        if status is not None:
            raise SafetyCheckError('delete_cluster.sh exited {} before accepting deletion'.format(status))
        time.sleep(.1)
    # The process may own the resize lock or be between lock and marker. Keeping
    # DRAIN is safer than allowing a new allocation during an unknown handoff.
    raise SafetyCheckError('delete_cluster.sh acceptance is unknown', outcome_unknown=True)


def drainForDeletion(nodes, snapshots, reason, owned_drains):
    ensureNoJobs(nodes)
    for node in nodes:
        if 'DRAIN' not in stateTokens(snapshots[node]):
            runSlurm(['scontrol', 'update', 'NodeName=' + node,
                      'State=DRAIN', 'Reason=' + reason])
            owned_drains.append((node, snapshots[node]['Reason'], reason))


def restoreDrains(owned_drains):
    for node, previous_reason, reason in owned_drains:
        try:
            snapshot = getNodeSnapshot(node)
            if snapshot['Reason'] == reason and 'DRAIN' in stateTokens(snapshot):
                runSlurm(['scontrol', 'update', 'NodeName=' + node,
                          'State=UNDRAIN', 'Reason=' + previous_reason])
        except SafetyCheckError as error:
            print('Could not undo autoscaling DRAIN on {}: {}'.format(node, error), flush=True)


def inspectPools(config):
    """Return held names, confirmed idle replacements and reserved owner jobs."""
    import autoscaling_recovery as recovery
    held, ready, owners = set(), [], set()
    for folder in sorted(Path(clusters_path).iterdir()):
        name = folder.name
        if (folder.is_symlink() or not folder.is_dir() or not parseClusterName(config, name)
                or not recovery.tracked_pool(folder)):
            continue
        held.add(name)
        owner = poolOwner(folder)
        if owner:
            owners.add(owner)
        try:
            with recovery.idle_workspace(folder):
                if any((folder / flag).exists() for flag in (
                        'currently_building', 'currently_destroying', recovery.JOURNAL, recovery.VERIFY)):
                    continue
                dynamicIdentity(folder, config)
                try:
                    sample = recovery.pool_snapshot(folder)
                except Exception:
                    recovery.pool_warning(folder)
                    raise
                confirmed = recovery.observe_pool(folder, sample)
                if not recovery.replaced(sample):
                    held.remove(name)
                    if owner:
                        owners.discard(owner)
                    continue
                print('INSTANCE_REPLACED {} confirmed={}'.format(name, confirmed), flush=True)
                nodes = failedBuildNodes(name, len(sample['expected']), config, folder / 'inventory')
                if sorted(getTopology(name)) != nodes:
                    raise SafetyCheckError('Replacement topology mismatch')
                # DRAIN blocks new allocations without cancelling running jobs.
                # Never take ownership of an existing administrator DRAIN.
                reason = 'autoscale-replaced-' + sample['generation']
                for node in nodes:
                    snap = getNodeSnapshot(node)
                    if 'DRAIN' not in stateTokens(snap):
                        runSlurm(['scontrol', 'update', 'NodeName=' + node,
                                  'State=DRAIN', 'Reason=' + reason])
                if confirmed:
                    ready.append([name, nodes, True])
        except BlockingIOError:
            continue
        except Exception as error:
            print('POOL_MEMBERSHIP_UNVERIFIED {}: {}'.format(name, error), flush=True)
    return held, ready, owners


def deleteClusterSafely(cluster_name, expected_nodes=None, replacement=False):
    owned_drains = []
    handoff = 'not_started'
    reason = 'autoscale-delete-' + uuid.uuid4().hex
    try:
        cluster_dir = os.path.join(clusters_path, cluster_name)
        for marker in ('currently_building', 'currently_destroying', '.autoscale-delete.json'):
            if os.path.isfile(os.path.join(cluster_dir, marker)):
                raise SafetyCheckError('Cluster has ' + marker)
        nodes = getTopology(cluster_name)
        if expected_nodes is not None and set(nodes) != set(expected_nodes):
            raise SafetyCheckError('Cluster members differ from the validated node list')
        def eligible(node, snap):
            if replacement:
                return 'DRAIN' in stateTokens(snap) and nodeIsQuiescent(snap)
            return nodeMayBeDeleted(node, snap)
        snapshots = {node: getNodeSnapshot(node) for node in nodes}
        for node in nodes:
            if not eligible(node, snapshots[node]):
                raise SafetyCheckError('Node is busy or has not been idle long enough: ' + node)
        drainForDeletion(nodes, snapshots, reason, owned_drains)
        if set(getTopology(cluster_name)) != set(nodes):
            raise SafetyCheckError('Cluster membership changed during deletion check')
        for node in nodes:
            snapshot = getNodeSnapshot(node)
            if 'DRAIN' not in stateTokens(snapshot) or not eligible(node, snapshot):
                raise SafetyCheckError('Node became busy or recently active: ' + node)
        ensureNoJobs(nodes)
        process = subprocess.Popen([script_path + '/delete_cluster.sh', cluster_name, 'AUTO', ','.join(sorted(nodes))])
        handoff = 'unknown'
        waitForDeleteAcceptance(cluster_name, process)
        handoff = 'accepted'
        print('Deleting cluster ' + cluster_name + ' after safety checks', flush=True)
        return True
    except (SafetyCheckError, OSError) as error:
        if handoff == 'unknown' and not getattr(error, 'outcome_unknown', False):
            handoff = 'rejected'
        print('Skipping deletion of {}: {}'.format(cluster_name, error), flush=True)
        return False
    finally:
        if handoff in ('not_started', 'rejected'):
            restoreDrains(owned_drains)


def failedBuildNodes(name, count, config, inventory='inventory'):
    # Inventory aliases may change during setup. Use the same subnet rank as
    # the hostname role, including nodes not yet in the active topology.
    from initial_configure_state import inventory_identity
    identity = inventory_identity(str(inventory))
    values = {}
    with open(inventory) as inventory:
        for line in inventory:
            key, sep, value = line.partition('=')
            if sep and key.strip() in ('private_subnet', 'queue', 'instance_type'):
                if key.strip() in values:
                    raise SafetyCheckError('Duplicate inventory setting')
                values[key.strip()] = value.strip()
    queue = values['queue']
    instance = values['instance_type']
    if (identity['cluster_name'] != name or (count is not None and len(identity['members']) != count) or
            not managedDynamicCluster(config, name, queue, instance)):
        raise SafetyCheckError('Unverified failed cluster identity or membership')
    keyword = parseClusterName(config, name)[2]
    network = ipaddress.ip_network(values['private_subnet'])
    nodes = []
    for address in identity['members'].values():
        ip = ipaddress.ip_address(address)
        if ip not in network:
            raise SafetyCheckError('Compute address outside private subnet')
        nodes.append('{}-{}-node-{}'.format(queue, keyword, int(ip) - int(network.network_address) + 1))
    return sorted(nodes)


def fenceFailedBuild(name, count, config, retry=False, saved_nodes=None):
    # Failure cleanup does not require a 600s idle period. FUTURE placeholders
    # are already unschedulable. Every registered node must pass both checks.
    def members():
        if saved_nodes is not None and not os.path.lexists('inventory'):
            return saved_nodes
        return failedBuildNodes(name, count, config)

    nodes = members()
    if saved_nodes is not None and nodes != saved_nodes:
        raise SafetyCheckError('Deletion inventory changed')
    snapshots = {node: getNodeSnapshot(node, include_future=True) for node in nodes}
    active = [node for node in nodes if 'FUTURE' not in stateTokens(snapshots[node])]
    if active and set(getTopology(name)) != set(active):
        raise SafetyCheckError('Active nodes do not match Slurm topology')
    if retry and active:
        raise SafetyCheckError('Cannot retry another AD after Slurm registration')
    if any(not nodeIsQuiescent(snapshots[node]) for node in active):
        raise SafetyCheckError('Failed cluster has busy or indeterminate nodes')
    owned = []
    try:
        if active:
            drainForDeletion(active, snapshots, 'autoscale-delete-' + uuid.uuid4().hex, owned)
        if members() != nodes:
            raise SafetyCheckError('Failed cluster membership changed')
        for node in nodes:
            snapshot = getNodeSnapshot(node, include_future=True)
            if node in active:
                if 'DRAIN' not in stateTokens(snapshot) or not nodeIsQuiescent(snapshot):
                    raise SafetyCheckError('Failed cluster became busy: ' + node)
            elif 'FUTURE' not in stateTokens(snapshot) or int(snapshot['CPUAlloc']):
                raise SafetyCheckError('Node registered during cleanup: ' + node)
        if active:
            if set(getTopology(name)) != set(active):
                raise SafetyCheckError('Failed cluster topology changed')
            ensureNoJobs(active)
    except Exception:
        restoreDrains(owned)
        raise


def israckaware():
    rackware = False
    if os.path.isfile("/opt/oci-hpc/conf/variables.tf"):
        variablefile = open("/opt/oci-hpc/conf/variables.tf", 'r')
        for line in variablefile:
            if "\"rack_aware\"" in line and ("true" in line or "True" in line or "yes" in line or "Yes" in line):
                rackware = True
                break
    return rackware


def getTopology(clusterName):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', clusterName):
        raise SafetyCheckError('Invalid cluster name: ' + clusterName)
    output = runSlurm(['scontrol', '--local', 'show', 'topology', clusterName])
    matches = []
    for line in output.splitlines():
        fields = dict(item.split('=', 1) for item in line.split() if '=' in item)
        if fields.get('SwitchName') == clusterName and fields.get('Nodes'):
            matches.append(fields['Nodes'])
    if len(matches) != 1:
        raise SafetyCheckError('Cannot determine all cluster nodes: ' + clusterName)
    nodes = runSlurm(['scontrol', 'show', 'hostnames', matches[0]]).split()
    if not nodes or len(set(nodes)) != len(nodes):
        raise SafetyCheckError('Empty or duplicate cluster nodes: ' + clusterName)
    return nodes


def getJobs(job_id=None):
    # Use a delimiter that is not a Slurm feature OR operator. %r is the
    # reason code or description, %E the remaining dependency and %i preserves array IDs.
    args = ['squeue', '--local', '--noheader', '--array',
            '--states=PENDING', '--format=%T;%i;%f;%D;%P;%u;%E;%r']
    if job_id is not None:
        # Query the parent, then require an exact task/component ID below.
        args.append('--jobs=' + re.split(r'[_+]', str(job_id))[0])
    return runSlurm(args).splitlines()


def getClusters():
    return runSlurm(['sinfo', '-hN', '-o', '%N']).splitlines()


def getNodeDetails(node):
    rows = runSlurm(['sinfo', '-h', '-n', node, '-o', '%f %R']).splitlines()
    if len(rows) != 1 or len(rows[0].split()) != 2 or '(null)' in rows[0]:
        raise SafetyCheckError('Ambiguous node information: ' + node)
    return rows[0].strip()


def getQueueConf(queue_file):
    with open(queue_file) as file:
        try:
            data = yaml.load(file, Loader=yaml.FullLoader)
        except:
            data = yaml.load(file)
        return data["queues"]


def getQueue(config, queue_name):
    for queue in config:
        if queue["name"] == queue_name:
            return queue
    return None


def getDefaultsConfig(config, queue_name):
    for partition in config:
        if queue_name == partition["name"]:
            for instance_type in partition["instance_types"]:
                if "default" in instance_type.keys():
                    if instance_type["default"]:
                        return {"queue": partition["name"], "instance_type": instance_type["name"],
                                "shape": instance_type["shape"], "cluster_network": instance_type["cluster_network"],
                                "instance_keyword": instance_type["instance_keyword"]}
            if len(partition["instance_types"]) > 0:
                instance_type = partition["instance_types"][0]
                return {"queue": partition["name"], "instance_type": instance_type["name"],
                        "shape": instance_type["shape"], "cluster_network": instance_type["cluster_network"],
                        "instance_keyword": instance_type["instance_keyword"]}
    return None


def getJobConfig(config, queue_name, instance_type_name):
    for partition in config:
        if queue_name == partition["name"]:
            for instance_type in partition["instance_types"]:
                if instance_type_name == instance_type["name"]:
                    return {"queue": partition["name"], "instance_type": instance_type["name"],
                            "shape": instance_type["shape"], "cluster_network": instance_type["cluster_network"],
                            "instance_keyword": instance_type["instance_keyword"]}
    return None


def getQueueLimits(config, queue_name, instance_type_name):
    for partition in config:
        if queue_name == partition["name"]:
            for instance_type in partition["instance_types"]:
                if instance_type_name == instance_type["name"]:
                    return {"max_number_nodes": int(instance_type["max_number_nodes"]),
                            "max_cluster_size": int(instance_type["max_cluster_size"]),
                            "max_cluster_count": int(instance_type["max_cluster_count"])}
    return {"max_number_nodes": 0, "max_cluster_size": 0, "max_cluster_count": 0}


def getInstanceType(config, queue_name, instance_keyword):
    for partition in config:
        if queue_name == partition["name"]:
            for instance_type in partition["instance_types"]:
                if instance_keyword == instance_type["instance_keyword"]:
                    return instance_type["name"]
    return None


def parseClusterName(config, cluster_name):
    # Cluster directories use <queue>-<index>-<instance_keyword>. Resolve the
    # queue from queues.conf so queue names containing '-' remain unambiguous.
    for partition in sorted(config, key=lambda item: len(item["name"]), reverse=True):
        queue_name = partition["name"]
        prefix = queue_name + '-'
        if not cluster_name.startswith(prefix):
            continue
        remainder = cluster_name[len(prefix):]
        cluster_number, separator, instance_keyword = remainder.partition('-')
        if not separator or not cluster_number.isdigit():
            continue
        if any(instance_keyword == item["instance_keyword"] for item in partition["instance_types"]):
            return queue_name, int(cluster_number), instance_keyword
    return None


def managedDynamicCluster(config, name, queue, instance):
    identity = parseClusterName(config, name)
    if not identity or identity[0] != queue:
        return False
    matches = [item for part in config if part['name'] == queue
               for item in part['instance_types']
               if item['name'] == instance or item['instance_keyword'] == identity[2]]
    if (len(matches) != 1 or matches[0]['name'] != instance or
            matches[0]['instance_keyword'] != identity[2] or
            matches[0].get('permanent') is not False):
        return False
    try:
        with open(os.path.join(clusters_path, name, 'cluster_options')) as options:
            return options.read().split() == [instance, queue]
    except (OSError, UnicodeError):
        return False


def getClusterName(node):
    stdout = runSlurm(['scontrol', '--local', 'show', 'topology', node])
    clusterName = None
    try:
        if len(stdout.split('\n')) > 2:
            for output in stdout.split('\n')[:-1]:
                if "Switches=" in output:
                    clusterName = output.split()[0].split('SwitchName=')[1]
                    break
                elif "SwitchName=inactive-" in output:
                    continue
                else:
                    clusterName = output.split()[0].split('SwitchName=')[1]
        elif len(stdout.split('\n')) == 2:
            clusterName = stdout.split('\n')[0].split()[0].split('SwitchName=')[1]
        if clusterName.startswith("inactive-"):
            return "NOCLUSTERFOUND"
    except:
        return "NOCLUSTERFOUND"
    return clusterName


def readBuildMarker(marker):
    if marker.is_symlink() or not marker.is_file():
        raise ValueError('Invalid build marker file')
    return marker.read_text(encoding='utf-8')


def buildCount(marker, instance, queue, expected=None):
    content = readBuildMarker(marker)
    if expected is not None and content != expected:
        raise ValueError('Build marker contents changed during Slurm snapshot')
    # Parse exactly the observation we checked, without reopening the file.
    parts = content.split()
    if (len(parts) != 3 or parts[1:] != [instance, queue] or
            not re.fullmatch(r'[1-9][0-9]{0,9}', parts[0])):
        raise ValueError('Invalid build count, instance type or queue')
    return int(parts[0])


def buildMarkerVersion(marker):
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        # Never treat two failed observations as a stable reservation.
        return object()
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size


def buildMarkerSnapshot(marker):
    version = buildMarkerVersion(marker)
    if version is None:
        return None, None
    try:
        content = readBuildMarker(marker)
        if buildMarkerVersion(marker) == version:
            return version, content
    except (OSError, ValueError):
        pass
    # An unreadable or unstable first observation cannot establish capacity.
    raise ValueError('Cannot establish initial build marker snapshot')


# Two one-minute scheduler periods for Slurm registration and dispatch.
registration_grace = 120


def poolOwner(folder):
    # Non-pool and legacy workspaces have no trigger ID.
    import autoscaling_recovery as recovery
    try:
        return recovery.pool_job(folder)
    except (ValueError, OSError):
        return None


def uncoveredRequests(requests, builds):
    # Match identified pools first. A size-only legacy reservation must
    # not consume the request belonging to a different, identified pool.
    owners = {tuple(build) for build in builds if len(build) == 4}
    remaining = [req for req in requests if tuple(req[:4]) not in owners]
    for build in builds:
        if len(build) == 3:
            for req in remaining:
                if req[:3] == build:
                    remaining.remove(req)
                    break
    return remaining


def getstatus_slurm():
    cluster_to_build = []
    clusters_data = {}
    current_nodes = {}
    building_nodes = {}
    registered = {}
    available = {}
    cluster_building = []
    cluster_destroying = []
    used_index = {}

    try:
        cluster_to_build = creationRequests(getJobs(), config, include_constraint=True)
    except SafetyCheckError as error:
        print('Skipping creation: {}'.format(error))

    # A worker removes currently_building after registration. If that happens
    # during sinfo, neither the Slurm snapshot nor a later scan may count it.
    before = {}
    unstable = set()
    for name in os.listdir(clusters_path):
        if parseClusterName(config, name):
            try:
                before[name] = buildMarkerSnapshot(Path(clusters_path) / name / 'currently_building')
            except ValueError:
                unstable.add(name)
    for line in getClusters():
        if len(line.split()) == 0:
            break
        old_nodes = line.split()[-1].split(',')
        broken = False
        nodes = []
        for node in old_nodes:
            if broken:
                if ']' in node:
                    broken = False
                    nodes.append(currentNode + ',' + node)
                else:
                    currentNode = currentNode + ',' + node
            elif '[' in node and not ']' in node:
                broken = True
                currentNode = node
            else:
                nodes.append(node)
        for node in nodes:
            if node.endswith('"'):
                node = node[:-1]
            if node.startswith('"'):
                node = node[1:]
            try:
                details = getNodeDetails(node).split()
                clustername = getClusterName(node)
            except SafetyCheckError as error:
                # Never scale out using a partial count, or delete a cluster
                # based on an incomplete view of its members.
                print('Skipping cycle: {}'.format(error))
                return [], [], {}, [], [], {}, {}, {}
            features = details[0].split(',')
            queue = details[-1]
            if clustername is None:
                continue
            instanceType = features[-1]
            registered.setdefault((clustername, queue, instanceType), set()).add(node)
            if queue in current_nodes:
                current_nodes[queue][instanceType] = current_nodes[queue].get(
                    instanceType, 0) + 1
            else:
                current_nodes[queue] = {instanceType: 1}
            if clustername not in clusters_data:
                clusters_data[clustername] = {"nodes": [], "min_idle": None,
                                              "running": False, "queue": queue,
                                              "instance_type": instanceType}
            info = clusters_data[clustername]
            if (queue, instanceType) != (info["queue"], info["instance_type"]):
                info["running"] = True
            info["nodes"].append(node)
            try:
                snapshot = getNodeSnapshot(node)
                if (nodeIsQuiescent(snapshot) and 'IDLE' in stateTokens(snapshot)
                        and not nodeHasFailureState(snapshot)):
                    available.setdefault((clustername, queue, instanceType), set()).add(node)
                node_idle = getIdleTime(node, snapshot)
                # A failed, unused node whose Slurm timestamps are Unknown is
                # eligible for the fenced recovery path; it is not assigned an
                # invented idle age.
                if node_idle is None:
                    if nodeIsQuiescent(snapshot) and nodeHasFailureState(snapshot):
                        node_idle = idle_time
                    else:
                        clusters_data[clustername]["running"] = True
                        continue
                if clusters_data[clustername]["min_idle"] is None or node_idle < clusters_data[clustername]["min_idle"]:
                    clusters_data[clustername]["min_idle"] = node_idle
            except SafetyCheckError as error:
                print('Deletion check unavailable for {}: {}'.format(node, error), flush=True)
                clusters_data[clustername]["running"] = True

    # Include workspaces that were renamed or removed while reading Slurm.
    for clusterName in sorted(set(os.listdir(clusters_path)).union(before, unstable)):
        cluster_details = parseClusterName(config, clusterName)
        if cluster_details is None:
            continue
        queue, clusterNumber, instance_keyword = cluster_details
        instanceType = getInstanceType(config, queue, instance_keyword)
        if queue not in used_index:
            used_index[queue] = {}
        if instanceType not in used_index[queue]:
            used_index[queue][instanceType] = []
        used_index[queue][instanceType].append(clusterNumber)
        verification = Path(clusters_path) / clusterName / '.autoscale-verify.json'
        if verification.exists():
            # Keep the name and capacity reserved, not the matching demand
            # of every unrelated job with the same queue, type and size.
            try:
                record = json.loads(verification.read_text())
                if type(record['nodes']) is not int or record['nodes'] < 1 or not isinstance(record['job'], str):
                    raise ValueError('Invalid pending reservation')
                cluster_to_build = [req for req in cluster_to_build if req[3] != record['job']]
                counts = building_nodes.setdefault(queue, {})
                counts[instanceType] = counts.get(instanceType, 0) + record['nodes']
            except (OSError, TypeError, ValueError, KeyError):
                print('Invalid verification record; inspect ' + clusterName)
                cluster_to_build = [req for req in cluster_to_build if req[1:3] != [instanceType, queue]]
            continue
        marker = Path(clusters_path) / clusterName / 'currently_building'
        try:
            if clusterName in unstable:
                raise ValueError('Unstable initial build marker')
            version, content = before.get(clusterName, (None, None))
            nodes = buildCount(marker, instanceType, queue, content) if version is not None else None
            owner = poolOwner(marker.parent)
            ready = marker.parent / '.pool-ready'
            if nodes is None and owner and ready.exists():
                # The success marker is published before currently_building
                # disappears. Count only capacity not yet visible to Slurm.
                if time.time() - ready.stat().st_mtime < registration_grace:
                    nodes = buildCount(ready, instanceType, queue)
            if buildMarkerVersion(marker) != version:
                raise ValueError('Build marker changed during Slurm snapshot')
        except (OSError, ValueError) as error:
            print('Creation deferred for {} {} ({}): {}'.format(queue, instanceType, clusterName, error))
            unstable.add(clusterName)
            cluster_to_build = [req for req in cluster_to_build if req[1:3] != [instanceType, queue]]
        else:
            key = (clusterName, queue, instanceType)
            if nodes is not None:
                build = [nodes, instanceType, queue]
                cluster_building.append(build + [owner] if owner else build)
                # Match full demand, but count registered nodes only once.
                remaining = max(0, nodes - len(registered.get(key, ())))
                counts = building_nodes.setdefault(queue, {})
                counts[instanceType] = counts.get(instanceType, 0) + remaining
            elif owner and key in available:
                # Terraform can finish before Slurm schedules the triggering
                # job. Do not launch a second pool while this one covers it.
                free = len(available[key])
                pending = []
                for req in cluster_to_build:
                    if req[1:4] == [instanceType, queue, owner] and req[0] <= free:
                        print('Deferring pending job {}: {} has {} idle nodes'.format(
                            owner, clusterName, free))
                    else:
                        pending.append(req)
                cluster_to_build = pending
        if os.path.isfile(os.path.join(clusters_path, clusterName, 'currently_destroying')):
            cluster_destroying.append(clusterName)

    cluster_to_destroy = []
    for clustername, info in clusters_data.items():
        if clustername == "NOCLUSTERFOUND" or clustername in unstable:
            continue
        if info["running"] or info["min_idle"] is None:
            continue
        if not managedDynamicCluster(config, clustername, info["queue"], info["instance_type"]):
            continue
        if any((Path(clusters_path) / clustername / flag).exists()
               for flag in ('.autoscale-delete.json', '.autoscale-verify.json')):
            continue
        if info["min_idle"] >= idle_time:
            cluster_to_destroy.append([clustername, info["nodes"]])
        else:
            print(f"{clustername}[{','.join(info['nodes'])}] is too young to die : {int(info['min_idle'])} sec")

    nodes_to_destroy = {}
    return cluster_to_build, cluster_to_destroy, nodes_to_destroy, cluster_building, cluster_destroying, used_index, current_nodes, building_nodes


def stillPending(request, config):
    job = request[3]
    try:
        matches = [item for item in creationRequests(getJobs(job), config, len(request) > 5)
                   if item[3] == job]
    except SafetyCheckError as error:
        print('Cannot recheck job {}: {}'.format(job, error))
        return False
    return matches == [request]


def launchRequests(requests, config, used_index, current_nodes, building_nodes):
    launched = set()
    for request in requests:
        nodes, instance, queue, job, user = request[:5]
        if not dynamic_type(config, queue, instance):
            continue
        limits = getQueueLimits(config, queue, instance)
        indices = used_index.get(queue, {}).get(instance, [])
        current = current_nodes.get(queue, {}).get(instance, 0)
        building = building_nodes.get(queue, {}).get(instance, 0)
        if (job in launched or len(indices) >= limits['max_cluster_count'] or
                nodes > limits['max_cluster_size'] or
                current + building + nodes > limits['max_number_nodes']):
            print('Skipping duplicate or over-limit job {}'.format(job))
            continue
        occupied = set(indices)
        index = next(i for i in range(1, len(occupied) + 2) if i not in occupied)
        keyword = getJobConfig(config, queue, instance)['instance_keyword']
        name = '{}-{}-{}'.format(queue, index, keyword)
        if not stillPending(request, config):
            print('Skipping changed or no longer pending job {}'.format(job))
            continue
        try:
            subprocess.Popen([sys.executable, script_path + '/autoscaling_guard.py', 'run',
                              str(nodes), name, instance, queue, str(job), ""],
                             env=dict(os.environ, OCI_HPC_AUTOMATIC_CREATE='1'))
        except OSError as error:
            print('Cannot launch job {}: {}'.format(job, error))
            continue
        # Reserve only after successful dispatch, before the next request.
        used_index.setdefault(queue, {}).setdefault(instance, []).append(index)
        current_nodes.setdefault(queue, {})[instance] = current + nodes
        launched.add(job)
        time.sleep(5)


def dynamicIdentity(folder, config):
    options = folder / 'cluster_options'
    if options.is_symlink():
        raise SafetyCheckError('Invalid cluster options link')
    instance, queue = options.read_text().split()
    if not managedDynamicCluster(config, folder.name, queue, instance):
        raise SafetyCheckError('Not a verified dynamic cluster')
    return instance, queue


def activeDeleteNodes(name, inactive, nodes):
    active, returned = set(), set()
    for line in runSlurm(['scontrol', '--local', 'show', 'topology']).splitlines():
        fields = dict(item.split('=', 1) for item in line.split() if '=' in item)
        switch = fields.get('SwitchName', '')
        if switch != inactive and switch != name and not switch.startswith(name + ':'):
            continue
        if fields.get('Nodes'):
            members = runSlurm(['scontrol', 'show', 'hostnames', fields['Nodes']]).split()
            (returned if switch == inactive else active).update(members)
    if active - set(nodes) or active & returned or set(nodes) - active - returned:
        raise SafetyCheckError('Cannot prove Slurm switch ownership')
    return active

def verifyReturnedNodes(name, queue, config, nodes):
    if not nodes or len(set(nodes)) != len(nodes):
        raise SafetyCheckError('Invalid deletion targets')
    output = runSlurm(['squeue', '--local', '--all', '--noheader', '--array',
                       '--states=all', '--format=%i|%T|%N'])
    checkJobRows(output, set(nodes))
    inactive = 'inactive-' + queue + '-' + parseClusterName(config, name)[2]
    if activeDeleteNodes(name, inactive, nodes):
        raise SafetyCheckError('Nodes still on active switch')
    for node in nodes:
        snap = getNodeSnapshot(node, include_future=True)
        if 'FUTURE' not in stateTokens(snap) or int(snap['CPUAlloc']):
            raise SafetyCheckError('Node reused before destroy: ' + node)


def finishSlurmDelete(folder, config, record):
    # A stopped Compute cannot supply Ansible facts. Recover only the nodes
    # fenced by --begin-delete, while their IPs still belong to this workspace.
    import autoscaling_recovery as recovery
    name = folder.name
    _, queue = dynamicIdentity(folder, config)
    inactive = 'inactive-' + queue + '-' + parseClusterName(config, name)[2]
    nodes = record['nodes']
    recovery.check_generation(folder, record)
    if not nodes or nodes != failedBuildNodes(name, None, config):
        raise SafetyCheckError('Deletion inventory changed')

    def pending():
        remaining = []
        for node in nodes:
            snapshot = getNodeSnapshot(node, include_future=True)
            states = stateTokens(snapshot)
            if 'FUTURE' in states and not int(snapshot['CPUAlloc']):
                continue
            if 'DRAIN' not in states or not nodeIsQuiescent(snapshot):
                raise SafetyCheckError('Deletion fence lost: ' + node)
            remaining.append(node)
        return remaining

    active = activeDeleteNodes(name, inactive, nodes)
    remaining = pending()
    if not active and not remaining:
        return
    if not set(remaining).issubset(active):
        raise SafetyCheckError('Drained nodes outside the deleting cluster')
    if remaining:
        ensureNoJobs(remaining)
        runSlurm(['scontrol', 'update', 'NodeName=' + ','.join(remaining),
                  'State=FUTURE', 'Reason=terminating'])
    if pending():
        raise SafetyCheckError('Slurm nodes did not return to FUTURE')
    # Use the existing locked, exact-switch module. Never resize a pool or
    # search for arbitrary unreachable hosts during automatic deletion.
    args = dict(path='/etc/slurm/topology.conf', action='remove', cluster=name,
                inactive=inactive, nodes=sorted(active))
    # ansible-core 2.13 treats ad-hoc -a JSON as extra parameters.
    # Keep nodes a list and run only the local topology task.
    play = dict(hosts='localhost', gather_facts=False,
                tasks=[dict(slurm_topology=args)])
    with tempfile.TemporaryDirectory(prefix='slurm-cleanup-') as tmp:
        playbook = Path(tmp) / 'cleanup.yml'
        playbook.write_text(json.dumps([play]))
        subprocess.run(['ansible-playbook', '-i', 'localhost,', '-c', 'local',
                        '-b', '-M', os.path.join(script_path, '../playbooks/library'),
                        str(playbook)], stdout=sys.stderr, check=True, timeout=120)
    runSlurm(['sudo', '-n', 'scontrol', 'reconfigure'])
    if activeDeleteNodes(name, inactive, nodes) or pending():
        raise SafetyCheckError('Slurm cleanup incomplete')


def checkRecovery(action, name, arg, config):
    import autoscaling_recovery as recovery
    folder = Path.cwd()
    instance, queue = dynamicIdentity(folder, config)
    if action in ('--pool-cleanup', '--before-destroy'):
        record = json.loads(recovery.text(folder / recovery.JOURNAL))
        if not record.get('normal_delete'):
            return
        recovery.recheck_pool(folder, record)
        sample = record.get('membership')
        if sample:
            if action == '--pool-cleanup':
                if recovery.replaced(sample) or sample.get('destroy_started'):
                    return 'CONTROLLER_ONLY'
                recovery.verify_ssh_addresses(folder, sample)
                return
            verifyReturnedNodes(name, queue, config, record['nodes'])
            sample['destroy_started'] = True
            recovery.save(folder, record)
        return
    if action == '--finish-slurm':
        record = json.loads(recovery.text(folder / recovery.JOURNAL))
        if record.get('normal_delete') is True:
            recovery.recheck_pool(folder, record)
            finishSlurmDelete(folder, config, record)
        elif arg == 'AUTO':
            raise SafetyCheckError('Missing automatic deletion evidence')
        return
    if action == '--resume-delete':
        record = recovery.read_due(folder, arg)
        if record is None:
            raise SafetyCheckError('Retry not due')
        if record.get('normal_delete'):
            recovery.recheck_pool(folder, record)
        nodes = record['nodes']
        prefix = queue + '-' + parseClusterName(config, name)[2] + '-node-'
        if (not isinstance(nodes, list) or len(set(nodes)) != len(nodes) or
                any(not re.fullmatch(re.escape(prefix) + '[0-9]+', node) for node in nodes)):
            raise SafetyCheckError('Invalid saved nodes')
        if nodes:
            fenceFailedBuild(name, len(nodes), config, saved_nodes=nodes)
        elif interruptedNodes(folder, 0, config):
            raise SafetyCheckError('Unexpected inventory')
        recovery.reserve_retry(folder, record)
        return
    sample = None
    if action == '--begin-delete':
        if recovery.tracked_pool(folder):
            sample = recovery.pool_snapshot(folder)
            recovery.require_confirmed(folder, sample)
        nodes = failedBuildNodes(name, None, config)
        if nodes != arg.split(',') or set(getTopology(name)) != set(nodes):
            raise SafetyCheckError('Inventory differs from drained nodes')
        for node in nodes:
            snapshot = getNodeSnapshot(node)
            eligible = (nodeIsQuiescent(snapshot) if sample and recovery.replaced(sample)
                        else nodeMayBeDeleted(node, snapshot))
            if 'DRAIN' not in stateTokens(snapshot) or not eligible:
                raise SafetyCheckError('Deletion fence lost: ' + node)
        ensureNoJobs(nodes)
    elif action == '--recover-build':
        if recovery.text(folder / recovery.BUILD) != arg or arg != recovery.identity(folder)[0]:
            raise SafetyCheckError('Stale build generation')
        count = buildCount(folder / 'currently_building', instance, queue)
        nodes = interruptedNodes(folder, count, config)
        if nodes:
            # Active nodes are handed back to normal idle deletion by the scanner.
            fenceFailedBuild(name, count, config, retry=True)
    else:
        nodes = interruptedNodes(folder, int(arg), config)
    recovery.begin(folder, nodes, normal_delete=action == '--begin-delete', membership=sample)


def interruptedNodes(folder, count, config):
    if (folder / 'inventory').is_symlink():
        raise SafetyCheckError('Invalid inventory link')
    if (folder / 'inventory').exists():
        return failedBuildNodes(folder.name, count, config, folder / 'inventory')
    # The configure provisioner depends on local_file.inventory. Without
    # inventory only allow the explicitly tracked pre-configuration phase.
    if (folder / '.slurm-configure-started').exists() or not (folder / '.before-configure').is_file():
        raise SafetyCheckError('Cannot prove pre-configuration failure')
    topology = runSlurm(['scontrol', '--local', 'show', 'topology'])
    switches = re.findall(r'(?:^|\s)SwitchName=(\S+)', topology)
    if not switches or folder.name in switches:
        raise SafetyCheckError('Missing topology or unexpected active switch')
    return []


def recoverWorkspaces(config):
    # The scheduler lock serializes scans. The child reacquires the operation
    # and resize locks and revalidates the generation before any cleanup.
    import autoscaling_recovery as recovery
    checked_pool = False
    for folder in Path(clusters_path).iterdir():
        if folder.is_symlink() or not folder.is_dir() or not parseClusterName(config, folder.name):
            continue
        journal = folder / recovery.JOURNAL
        marker = folder / 'currently_building'
        verify = folder / recovery.VERIFY
        try:
            if not journal.exists() and not marker.exists() and not verify.exists():
                if (folder / 'currently_destroying').exists() and not (folder / recovery.LOCK).exists():
                    print('Untracked destroy marker; inspect ' + folder.name)
                continue
            if not (folder / recovery.LOCK).is_file():
                print('No operation lock; inspect ' + folder.name)
                continue
            with recovery.idle_workspace(folder):
                instance, queue = dynamicIdentity(folder, config)
                if verify.exists():
                    if journal.exists() or any(folder.glob('*tfstate*')) or (folder / 'currently_destroying').exists():
                        raise SafetyCheckError('Conflicting verification evidence')
                    # Bound synchronous OCI waits to one pool per cron tick.
                    if checked_pool:
                        continue
                    clear = recovery.verify_only(folder)
                    checked_pool = clear is not None
                    if clear:
                        if interruptedNodes(folder, 0, config):
                            raise SafetyCheckError('Unexpected inventory')
                        folder.rename(folder.parent / ('.verified-' + uuid.uuid4().hex))
                        print('Verified cleanup, archived ' + folder.name)
                    continue
                if journal.exists():
                    record = recovery.read_due(folder)
                    if record is None:
                        continue
                    mode, token = 'RETRY', record['token']
                else:
                    if (folder / 'currently_destroying').exists():
                        raise SafetyCheckError('Conflicting operation markers')
                    token = recovery.text(folder / recovery.BUILD)
                    if token != recovery.identity(folder)[0]:
                        raise SafetyCheckError('Build generation mismatch')
                    count = buildCount(marker, instance, queue)
                    if ((folder / '.before-first-apply').exists() and not (folder / '.cleanup-failure').exists()
                            and not any(folder.glob('*tfstate*'))
                            and not (folder / 'inventory').exists()):
                        # No apply ever started. Preserve the files outside the
                        # scheduler namespace instead of deleting evidence.
                        folder.rename(folder.parent / ('.interrupted-' + uuid.uuid4().hex))
                        continue
                    if ((folder / '.cleanup-failure').is_file() and (folder / '.pool-generation').is_file()
                            and not any(folder.glob('*tfstate*')) and not (folder / 'inventory').exists()
                            and (folder / '.before-configure').is_file()
                            and not (folder / '.slurm-configure-started').exists()):
                        recovery.defer_verification(folder, count)
                        print('Awaiting read-only OCI verification for ' + folder.name)
                        continue
                    recovery.state_identity(folder)
                    nodes = interruptedNodes(folder, count, config)
                    active = [node for node in nodes if 'FUTURE' not in stateTokens(
                        getNodeSnapshot(node, include_future=True))]
                    if active:
                        if set(active) != set(nodes) or set(getTopology(folder.name)) != set(nodes):
                            raise SafetyCheckError('Partial Slurm registration')
                        # A completed or already used cluster is not a failed
                        # create to force-delete. Restore normal idle handling.
                        marker.unlink()
                        print('Recovered registered build ' + folder.name)
                        continue
                    mode = 'ABANDONED'
            subprocess.Popen([script_path + '/delete_cluster.sh', folder.name, mode, token])
            print('Requested {} recovery for {}'.format(mode, folder.name))
        except BlockingIOError:
            continue
        except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError, SafetyCheckError) as error:
            print('Recovery deferred for {}: {}'.format(folder.name, error))


def getAutoscaling():
    out = subprocess.Popen(
        ["cat /etc/ansible/hosts | grep 'autoscaling =' | awk -F  '= ' '{print $2}'"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, shell=True, universal_newlines=True)
    stdout, stderr = out.communicate()
    output = stdout.split("\n")
    autoscaling_value = False
    for i in range(0, len(output) - 1):
        autoscaling_value = output[i]
    return autoscaling_value



# Automatic cleanup runs under the resize lock. AD retries only inspect state.
if len(sys.argv) > 1 and sys.argv[1] in (
        '--fence-failed-build', '--check-ad-retry', '--begin-delete',
        '--resume-delete', '--recover-build', '--record-failed-build', '--finish-slurm', '--pool-cleanup', '--before-destroy'):
    sys.path.insert(0, script_path)
    clusters_path = os.path.dirname(os.getcwd())
    try:
        if os.path.basename(os.getcwd()) != sys.argv[2]:
            raise SafetyCheckError('Unexpected cluster workspace')
        config = getQueueConf(queues_conf_file)
        if sys.argv[1] in ('--fence-failed-build', '--check-ad-retry'):
            fenceFailedBuild(sys.argv[2], int(sys.argv[3]), config,
                             retry=sys.argv[1] == '--check-ad-retry')
        else:
            if checkRecovery(sys.argv[1], sys.argv[2], sys.argv[3], config) == 'CONTROLLER_ONLY':
                print('CONTROLLER_ONLY')
                sys.exit(0)
    except Exception as error:
        sys.exit('Failed build cleanup deferred: {}'.format(error))
    print('SLURM_CHECK_PASSED')
    sys.exit(0)

autoscaling = getAutoscaling()

if autoscaling == "true":
    # Keep the inode stable across releases. Closing the descriptor releases
    # the lock even on process death. The optional resize cron shares it.
    scheduler_lock = open(lockfile, 'a+')
    try:
        fcntl.flock(scheduler_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        scheduler_lock.close()
        print("Autoscaling is already running")
        sys.exit(0)
    try:
        print('', time.strftime('%Y-%m-%d %H:%M:%S'), sep='\n', flush=True)
        path = os.path.dirname(os.path.dirname(os.path.realpath(sys.argv[0])))
        clusters_path = os.path.join(path, 'clusters')
        config = getQueueConf(queues_conf_file)
        sys.path.insert(0, script_path)
        recoverWorkspaces(config)
        held, replacements, reserved = inspectPools(config)
        cluster_to_build, cluster_to_destroy, nodes_to_destroy, cluster_building, cluster_destroying, used_index, current_nodes, building_nodes = getstatus_slurm()
        cluster_to_destroy = [item for item in cluster_to_destroy if item[0] not in held] + replacements
        cluster_to_build = [req for req in cluster_to_build if req[3] not in reserved]
        from autoscaling_guard import scheduler_creation_requests
        cluster_to_build = scheduler_creation_requests(cluster_to_build)
        if cluster_to_build:
            print(cluster_to_build, 'cluster_to_build')
        print(cluster_to_destroy, 'cluster_to_destroy')
        print(nodes_to_destroy, 'nodes_to_destroy')
        print(cluster_building, 'cluster_building')
        print(cluster_destroying, 'cluster_destroying')
        print(current_nodes, 'current_nodes')
        print(building_nodes, 'building_nodes')
        cluster_to_build = uncoveredRequests(cluster_to_build, cluster_building)
        for cluster in cluster_to_destroy:
            if deleteClusterSafely(*cluster):
                time.sleep(5)
        launchRequests(cluster_to_build, config, used_index, current_nodes, building_nodes)
    except Exception:
        traceback.print_exc()
    finally:
        scheduler_lock.close()
else:
    print("Autoscaling is false")
    exit()
