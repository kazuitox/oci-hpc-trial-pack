"""Durable, local recovery evidence for one autoscaling workspace (Python 3.6)."""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import uuid

LOCK = '.autoscale-operation.lock'
BUILD = '.autoscale-build'
JOURNAL = '.autoscale-delete.json'
VERIFY = '.autoscale-verify.json'
MAX_RETRIES = 3
RETRY_SECONDS = 300


def text(path):
    if path.is_symlink():
        raise ValueError('Unexpected symlink: ' + path.name)
    return path.read_text(encoding='utf-8').strip()


@contextlib.contextmanager
def idle_workspace(folder):
    # Old markers without a lifetime lock cannot prove the writer is gone.
    with (folder / LOCK).open('r+') as owner, (folder / '.oci-hpc-resize.lock').open('a+') as resize:
        for stream in (owner, resize):
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def state_identity(folder):
    state = folder / 'terraform.tfstate'
    if state.is_symlink() or (folder / '.terraform.tfstate.lock.info').exists():
        raise ValueError('Terraform state unavailable or locked')
    with state.open('r+') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        data = json.load(stream)
    if not data.get('lineage') or not isinstance(data.get('resources'), list):
        raise ValueError('Incomplete Terraform state')
    ids = set()
    for resource in data['resources']:
        if resource.get('mode') != 'managed' or not resource['type'].startswith('oci_'):
            continue
        for item in resource['instances']:
            attrs = item['attributes']
            if resource['type'] in ('oci_core_cluster_network', 'oci_core_instance_pool'):
                if attrs.get('display_name') != folder.name:
                    raise ValueError('Terraform pool ownership mismatch')
            if not attrs.get('id'):
                raise ValueError('Missing resource identity')
            ids.add(resource['type'] + ':' + attrs['id'])
    return data['lineage'], sorted(ids)


def identity(folder):
    cluster = text(folder / 'cluster_id')
    if not re.fullmatch(re.escape(folder.name) + r'_[0-9]{12}', cluster):
        raise ValueError('Invalid cluster generation')
    variables = text(folder / 'variables.tf')
    names = re.findall(r'variable\s+"cluster_name"\s*\{\s*default\s*=\s*"([^"]+)"', variables)
    if names != [folder.name]:
        raise ValueError('Terraform cluster name mismatch')
    for name in ('.pool-generation', '.pool-started'):
        marker = folder / name
        if marker.exists():
            variables += '\n' + name + '=' + text(marker)
    return cluster, hashlib.sha256(variables.encode()).hexdigest()


def save(folder, record, filename=JOURNAL):
    fd, temp = tempfile.mkstemp(dir=str(folder), prefix='.delete-')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, str(folder / filename))
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def begin(folder, nodes, normal_delete=False, membership=None):
    # Save before cleanup.sh removes Slurm topology and Terraform removes
    # local_file.inventory. Never store credentials or the Terraform state.
    cluster, digest = identity(folder)
    lineage, ids = state_identity(folder)
    record = dict(token=uuid.uuid4().hex, cluster=cluster, variables=digest, normal_delete=normal_delete,
                  lineage=lineage, resources=ids, nodes=sorted(nodes), membership=membership,
                  attempts=0, after=time.time() + RETRY_SECONDS)
    save(folder, record)


def read_due(folder, token=None):
    record = json.loads(text(folder / JOURNAL))
    if not isinstance(record, dict) or not re.fullmatch('[0-9a-f]{32}', record['token']):
        raise ValueError('Invalid deletion record')
    if token is not None and record['token'] != token:
        raise ValueError('Stale deletion request')
    if record['attempts'] >= MAX_RETRIES:
        raise ValueError('Automatic deletion retry limit reached')
    if time.time() < record['after']:
        return None
    check_generation(folder, record)
    return record


def check_generation(folder, record):
    if identity(folder) != (record['cluster'], record['variables']):
        raise ValueError('Workspace generation changed')
    lineage, ids = state_identity(folder)
    if lineage != record['lineage'] or not set(ids).issubset(record['resources']):
        raise ValueError('Terraform ownership changed')


def reserve_retry(folder, record):
    record['attempts'] += 1
    record['after'] = time.time() + RETRY_SECONDS * (2 ** record['attempts'])
    save(folder, record)


def pool_job(folder):
    job = text(folder / '.pool-job')
    if not re.fullmatch(r'[0-9]+(?:_[0-9]+|\+[0-9]+)?', job):
        raise ValueError('Invalid pool job ID')
    return job


def verify_only(folder):
    # Caller holds both workspace locks. Missing State never authorizes destroy.
    from autoscaling_pool_check import main as check_pool
    record = json.loads(text(folder / VERIFY))
    cluster, digest = identity(folder)
    if (cluster, digest) != (record['cluster'], record['variables']) or text(folder / BUILD) != cluster:
        raise ValueError('Verification generation changed')
    if pool_job(folder) != record['job']:
        raise ValueError('Verification job ID changed')
    if record['attempts'] >= MAX_RETRIES:
        raise ValueError('OCI verification retries exhausted; administrator inspection required')
    if time.time() < record['after']:
        return None
    record['attempts'] += 1
    record['after'] = time.time() + RETRY_SECONDS * (2 ** record['attempts'])
    save(folder, record, VERIFY)
    return check_pool(folder, 'verify') == 0


def defer_verification(folder, count):
    cluster, digest = identity(folder)
    save(folder, dict(cluster=cluster, variables=digest, nodes=count,
                      job=pool_job(folder), attempts=0,
                      after=time.time() + RETRY_SECONDS), VERIFY)
    (folder / 'currently_building').unlink()


# Only completed automatic Instance Pools participate. Failed builds, CC and
# cluster networks retain their own recovery protocols.
REPLACEMENT = '.pool-replacement.json'


def tracked_pool(folder):
    return any(os.path.lexists(str(folder / f)) for f in
               ('.pool-ready', REPLACEMENT, '.pool-job', '.pool-generation'))


def pool_snapshot(folder, previous=None, final=False):
    """Bind the actual member set to the original local generation, never an IP."""
    from autoscaling_pool_check import settings, OWNER, GENERATION, oci_json
    from initial_configure_state import inventory_identity
    config = settings(folder)
    lineage, resources = state_identity(folder)
    pools = [r.split(':', 1)[1] for r in resources if r.startswith('oci_core_instance_pool:')]
    if not config['generation'] or not config['deployment_id']:
        raise ValueError('Missing pool ownership')
    if not pools and final and previous and previous.get('destroy_started'):
        # Partial destroy removed the pool from State. Require positive proof
        # of termination, never treat an ambiguous API failure as absence.
        from autoscaling_pool_check import remaining
        if previous['pool'] in remaining(folder, config):
            raise ValueError('Pool disappeared from State but is still live')
        return previous
    if len(pools) != 1 or not pools[0].startswith('ocid1.instancepool.'):
        raise ValueError('Expected exactly one managed pool')
    pool = pools[0]
    if previous and pool != previous['pool']:
        raise ValueError('Pool identity changed')
    if previous and previous.get('destroy_started') and not (folder / 'inventory').exists():
        expected = previous['expected']
    else:
        if (folder / 'inventory').is_symlink():
            raise ValueError('Invalid inventory link')
        inventory = inventory_identity(str(folder / 'inventory'))
        if inventory['cluster_name'] != folder.name:
            raise ValueError('Inventory cluster mismatch')
        expected = inventory['members']
    if not previous:
        # A syntactically valid but stale/edited inventory is not proof of
        # replacement. Verify its original OCID-to-IP mapping from Terraform.
        state = json.loads(text(folder / 'terraform.tfstate'))
        original = [i['attributes'] for r in state['resources']
                    if r['mode'] == 'data' and r['type'] == 'oci_core_instance'
                    and r['name'] == 'instance_pool_instances' for i in r['instances']]
        if len(original) != len(expected) or {i['id']: i['private_ip'] for i in original} != expected:
            raise ValueError('Inventory differs from Terraform baseline')
    args = ('compute-management', 'instance-pool')
    info = oci_json(config, *args, 'get', '--instance-pool-id', pool)
    if not isinstance(info, dict):
        raise ValueError('Pool lookup failed')
    tags = info.get('freeform-tags') or {}
    if (info.get('id') != pool or info.get('display-name') != folder.name or
            info.get('compartment-id') != config['compartment_id'] or
            tags.get(OWNER) != config['deployment_id'] or
            tags.get(GENERATION) != config['generation'] or tags.get('parent_cluster') != folder.name or
            info.get('size') != len(expected) or
            info.get('lifecycle-state') not in ('RUNNING', 'STOPPED')):
        raise ValueError('Pool ownership, size or lifecycle unverified')
    rows = oci_json(config, *args, 'list-instances', '--instance-pool-id', pool,
                    '--compartment-id', config['compartment_id'], '--all')
    if not isinstance(rows, list) or len(rows) != len(expected):
        raise ValueError('Incomplete pool membership')
    ids = sorted({row['id'] for row in rows})
    if len(ids) != len(expected) or not all(i.startswith('ocid1.instance.') for i in ids):
        raise ValueError('Invalid member identities')
    return dict(pool=pool, generation=config['generation'], lineage=lineage,
                workspace=list(identity(folder)), expected=expected, actual=ids)


def replaced(snapshot):
    return sorted(snapshot['expected']) != snapshot['actual']


def notify_pool(folder, reason, detail):
    from autoscaling_failure_notify import DEFAULT_CONFIG, save_message
    print('{} {} {}'.format(reason, folder.name, detail), file=sys.stderr, flush=True)
    try:
        if not DEFAULT_CONFIG.exists():
            return
        config = json.loads(text(DEFAULT_CONFIG))
        if config.get('enabled') and config.get('topic_id'):
            key = hashlib.sha256((folder.name + text(folder / 'cluster_id') + reason).encode()).hexdigest()
            save_message(Path(config['spool']), dict(id='membership-' + key, topic_id=config['topic_id'],
                         title='Autoscaling {} {}'.format(reason, folder.name),
                         body='Cluster: {}\n{}\n{}'.format(folder.name, reason, detail)))
    except (OSError, ValueError, KeyError, TypeError) as error:
        print('Cannot spool pool alert: {}'.format(error), file=sys.stderr)


def observe_pool(folder, snapshot):
    """Caller owns workspace locks. One sample cannot authorize deletion."""
    marker = folder / REPLACEMENT
    old = json.loads(text(marker)) if marker.exists() else {}
    if not replaced(snapshot):
        if old:
            raise ValueError('Membership reverted after quarantine; inspect DRAIN before release')
        return False
    now = time.time()
    if old.get('snapshot') != snapshot or now < old['first'] or (
            not old.get('confirmed') and now - old['first'] > 180):
        save(folder, dict(snapshot=snapshot, first=now, confirmed=False), REPLACEMENT)
        return False
    if not old['confirmed'] and now - old['first'] >= 30:
        notify_pool(folder, 'INSTANCE_REPLACED', 'pool={} missing={} added={}'.format(
            snapshot['pool'], sorted(set(snapshot['expected']) - set(snapshot['actual'])),
            sorted(set(snapshot['actual']) - set(snapshot['expected']))))
        old['confirmed'] = True
        save(folder, old, REPLACEMENT)
    return old['confirmed']


def require_confirmed(folder, snapshot):
    if replaced(snapshot) or (folder / REPLACEMENT).exists():
        evidence = json.loads(text(folder / REPLACEMENT))
        if not evidence['confirmed'] or evidence['snapshot'] != snapshot or not replaced(snapshot):
            raise ValueError('Unconfirmed or changed replacement')


def recheck_pool(folder, record):
    check_generation(folder, record)
    saved = record.get('membership')
    if not saved:
        if record.get('normal_delete') and tracked_pool(folder):
            raise ValueError('Missing pool evidence in deletion journal')
        return
    actual = pool_snapshot(folder, saved, final=True)
    if saved.get('destroy_started'):
        actual['destroy_started'] = True
    if actual != saved:
        raise ValueError('Membership changed during deletion')


def verify_ssh_addresses(folder, sample):
    """Only called immediately before normal, inventory-based Compute cleanup."""
    from autoscaling_pool_check import settings, oci_json
    config = settings(folder)
    for oid, address in sample['expected'].items():
        vnics = oci_json(config, 'compute', 'instance', 'list-vnics', '--instance-id', oid,
                        '--compartment-id', config['compartment_id'], '--all')
        if not isinstance(vnics, list) or [
                v.get('private-ip') for v in vnics if v.get('is-primary') is True] != [address]:
            raise ValueError('Cannot verify SSH address for ' + oid)


def pool_warning(folder):
    """Throttle repeated ownership/API failures independently of placement alerts."""
    marker = folder / '.pool-warning'
    if not marker.exists() or time.time() - marker.stat().st_mtime >= 21600:
        notify_pool(folder, 'POOL_MEMBERSHIP_UNVERIFIED',
                    'Deletion held. Check the controller scheduler log and OCI membership.')
        save(folder, {}, marker.name)
