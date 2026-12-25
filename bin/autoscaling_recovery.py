"""Durable, local recovery evidence for one autoscaling workspace (Python 3.6)."""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
import uuid

LOCK = '.autoscale-operation.lock'
BUILD = '.autoscale-build'
JOURNAL = '.autoscale-delete.json'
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


def save(folder, record):
    fd, temp = tempfile.mkstemp(dir=str(folder), prefix='.delete-')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, str(folder / JOURNAL))
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def begin(folder, nodes):
    # Save before cleanup.sh removes Slurm topology and Terraform removes
    # local_file.inventory. Never store credentials or the Terraform state.
    cluster, digest = identity(folder)
    lineage, ids = state_identity(folder)
    record = dict(token=uuid.uuid4().hex, cluster=cluster, variables=digest,
                  lineage=lineage, resources=ids, nodes=sorted(nodes),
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
    if identity(folder) != (record['cluster'], record['variables']):
        raise ValueError('Workspace generation changed')
    lineage, ids = state_identity(folder)
    if lineage != record['lineage'] or not set(ids).issubset(record['resources']):
        raise ValueError('Terraform ownership changed')
    return record


def reserve_retry(folder, record):
    record['attempts'] += 1
    record['after'] = time.time() + RETRY_SECONDS * (2 ** record['attempts'])
    save(folder, record)
