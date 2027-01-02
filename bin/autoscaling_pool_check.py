"""Read-only verification of pool cleanup. Never delete a resource by name."""
import datetime
import hashlib
import json
import re
import sys
from pathlib import Path

from autoscaling_failure_notify import DEFAULT_CONFIG, instance_principal, oci_json, parse_time, save_message

OWNER = 'oci_hpc_autoscaling_deployment'
GENERATION = 'oci_hpc_pool_generation'
KINDS = ('instance-pool', 'instance-configuration')


def settings(folder):
    variables = (folder / 'variables.tf').read_text()
    def value(key):
        matches = re.findall(r'variable\s+"' + key + r'"\s*\{\s*default\s*=\s*"([^"]+)"', variables)
        if len(matches) != 1:
            raise ValueError('Cannot determine ' + key)
        return matches[0]

    if value('cluster_name') != folder.name:
        raise ValueError('Unexpected cluster name')
    marker = folder / '.pool-generation'
    generation = marker.read_text().strip() if marker.exists() else None
    if generation is not None and not re.fullmatch('[a-f0-9]{32}', generation):
        raise ValueError('Invalid generation')
    started = folder / '.pool-started'
    if started.exists():
        start = int(started.read_text())
    else:
        # Legacy cluster_id is local time to the minute. Allow all UTC offsets.
        stamp = (folder / 'cluster_id').read_text().strip().rsplit('_', 1)[-1]
        local = datetime.datetime.strptime(stamp, '%Y%m%d%H%M')
        start = local.replace(tzinfo=datetime.timezone.utc).timestamp() - 14 * 3600
    return dict(started=start, region=value('region'), compartment_id=value('targetCompartment'),
                deployment_id=value('slurm_notification_deployment_id'),
                generation=generation, instance_principal=instance_principal(DEFAULT_CONFIG))


def remaining(folder, config):
    journal = folder / '.autoscale-delete.json'
    tracked = set()
    if journal.exists():
        tracked = {entry.split(':', 1)[1] for entry in json.loads(journal.read_text())['resources']
                   if entry.startswith(('oci_core_instance_pool:', 'oci_core_instance_configuration:'))}
    found = []
    for kind in KINDS:
        rows = oci_json(config, 'compute-management', kind, 'list',
                        '--compartment-id', config['compartment_id'], '--all',
                        allow_empty_list=True)
        if not isinstance(rows, list):
            raise ValueError('Cannot verify ' + kind)
        for row in rows:
            if not isinstance(row, dict) or not row.get('id'):
                raise ValueError('Invalid ' + kind + ' response')
            if row.get('lifecycle-state') == 'TERMINATED':
                continue
            if row['id'] in tracked:
                found.append(row['id'])
                continue
            tags = row.get('freeform-tags') or {}
            owner, generation = tags.get(OWNER), tags.get(GENERATION)
            if owner and owner != config['deployment_id']:
                continue
            if generation and config['generation'] and generation != config['generation']:
                continue
            if generation and generation == config['generation']:
                found.append(row['id'])
            elif row.get('display-name') == folder.name:
                # Untagged, same-name configurations can predate this deployment.
                created = parse_time(row.get('time-created'))
                if created is None or created >= config['started'] - 60:
                    found.append(row['id'])
    return found


def report(folder, reason):
    print('Automatic cleanup incomplete for {}: {}'.format(folder.name, reason), file=sys.stderr)
    (folder / '.cleanup-failure').write_text(reason + '\n')
    if not DEFAULT_CONFIG.is_file():
        return
    config = json.loads(DEFAULT_CONFIG.read_text())
    if config.get('enabled') and config.get('topic_id'):
        marker = folder / '.pool-generation'
        generation = marker.read_text().strip() if marker.exists() else ''
        if not re.fullmatch('[a-f0-9]{32}', generation):
            generation = 'legacy-' + hashlib.sha256((folder / 'cluster_id').read_bytes()).hexdigest()
        save_message(Path(config['spool']), {
            'id': 'cleanup-' + generation, 'topic_id': config['topic_id'],
            'title': 'Autoscaling 削除未完了: ' + folder.name,
            'body': 'Cluster: {}\nGeneration: {}\n{}\nOCI と削除ログを確認してください。'.format(
                folder.name, generation, reason)})


def main(folder, action):
    if action == 'failed':
        report(folder, 'Cleanup failed before verification')
        return 1
    try:
        ids = remaining(folder, settings(folder))
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as error:
        report(folder, 'OCI verification failed: ' + str(error))
        return 1
    if ids:
        report(folder, 'Remaining or ambiguous resources: ' + ', '.join(ids))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(Path.cwd(), sys.argv[1]))
