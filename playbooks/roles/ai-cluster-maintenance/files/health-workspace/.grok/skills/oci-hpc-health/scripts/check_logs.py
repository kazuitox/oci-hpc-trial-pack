#!/usr/bin/env python3
"""Extract bounded, allowlisted evidence from one autoscaling cluster's logs."""
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re

CLUSTER_ID = re.compile(r'(?P<name>[a-zA-Z0-9][a-zA-Z0-9.-]{0,95})_(?P<stamp>\d{12})')
TIMESTAMP = re.compile(r'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d')
ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
MAX_BYTES = 2 * 1024 * 1024
MAX_EVENTS = 80
RULES = {
    'create': (
        ('terraform_create_started', r'\boci_core_(?:instance_pool|instance_configuration)(?:[.\[a-zA-Z0-9_\]-]*)?: Creating\.\.\.'),
        ('ansible_play_observed', r'\bPLAY \['),
        ('terraform_apply_complete', r'\bApply complete!'),
        ('terraform_invalid_index', r'\bError: Invalid index\b'),
        ('capacity_error', r'\bOut of host capacity\b'),
        ('ansible_failure', r'\b(?:UNREACHABLE!|FAILED!)|\bfailed=[1-9][0-9]*\b'),
    ),
    'delete': (
        ('controller_only', r'skipping Compute SSH, controller cleanup only'),
        ('ansible_play_observed', r'\bPLAY \['),
        ('slurm_topology_task_observed', r'\bTASK \[.*\bslurm_topology\b'),
        ('slurm_topology_argument_error', r"this task ['\"]slurm_topology['\"] has extra params"),
        ('slurm_topology_module_unresolved', r"couldn.t resolve module/action ['\"]slurm_topology['\"]"),
        ('slurm_cleanup_unverified', r'Slurm cleanup unverified|Slurm cleanup incomplete'),
        ('future_node_queue_error', r'squeue: error: Invalid node name'),
        ('terraform_destroy_started', r'\b(?:oci_core|oci_dns|local_file|null_resource|random_pet)[._a-zA-Z0-9\[\]"-]+: Destroying\.\.\.'),
        ('terraform_invalid_index', r'\bError: Invalid index\b'),
        ('terraform_destroy_complete', r'\bDestroy complete!'),
        ('ansible_failure', r'\b(?:UNREACHABLE!|FAILED!)|\bfailed=[1-9][0-9]*\b'),
    ),
    'cron': (
        ('replacement_suspected', r'INSTANCE_REPLACED .*confirmed=False'),
        ('replacement_confirmed', r'INSTANCE_REPLACED .*confirmed=True'),
        ('membership_unverified', r'POOL_MEMBERSHIP_UNVERIFIED'),
        ('controller_only', r'skipping Compute SSH, controller cleanup only'),
        ('retry_limit', r'Automatic deletion retry limit reached'),
        ('retry_requested', r'Requested RETRY recovery'),
        ('slurm_cleanup_unverified', r'Slurm cleanup unverified'),
        ('delete_requested', r'Deleting cluster .*after safety checks|\bcluster_to_destroy$'),
        ('create_requested', r'\bcluster_to_build$'),
        ('cluster_deleted_message', r'Successfully deleted cluster'),
    ),
}


def read_tail(path):
    with path.open('rb') as stream:
        size = stream.seek(0, 2)
        truncated = size > MAX_BYTES
        stream.seek(max(0, size - MAX_BYTES))
        tail = stream.read(MAX_BYTES)
    lines = tail.decode('utf-8', errors='replace').splitlines()
    return (lines[1:] if truncated else lines), truncated


def scan(path, kind, cluster, job, since, until):
    try:
        lines, truncated = read_tail(path)
    except FileNotFoundError:
        return {'file': str(path), 'status': 'MISSING'}
    except OSError:
        return {'file': str(path), 'status': 'UNREADABLE'}
    cluster_pattern = re.compile(r'(?<![a-zA-Z0-9_.-])' + re.escape(cluster) + r'(?![a-zA-Z0-9_.-])')
    job_match = re.compile(r"""(?<![0-9])['"]""" + re.escape(job) + r"""['"](?![0-9])""") if job else None
    rules = [(event, re.compile(pattern)) for event, pattern in RULES[kind]]
    events = []
    previous_header = None
    for index, raw in enumerate(lines, 1):
        line = ANSI.sub('', raw).strip()
        if kind == 'cron':
            if TIMESTAMP.fullmatch(line):
                previous_header = line
                continue
            if not previous_header or previous_header < since or (until and previous_header > until):
                continue
            if not (cluster_pattern.search(line) or
                    (job_match and line.endswith(' cluster_to_build') and job_match.search(line))):
                continue
        for name, pattern in rules:
            if pattern.search(line):
                # Emit a fixed code only. Raw log lines may contain credentials or userdata.
                evidence = {'event': name, 'line_in_sample' if truncated else 'line': index}
                if kind == 'cron':
                    evidence['preceding_cron_header_local'] = previous_header
                events.append(evidence)
                break
    return {'file': str(path), 'status': 'OBSERVED' if events else 'NO_MATCHING_EVENTS',
            'truncated_to_tail': truncated, 'omitted_event_count': max(0, len(events) - MAX_EVENTS),
            'events': events[-MAX_EVENTS:]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cluster-id', required=True,
                        help='Exact workspace cluster_id, e.g. compute-1-hpc_202612282030')
    parser.add_argument('--job-id', help='Numeric Job ID used to link cron build-request lines')
    parser.add_argument('--log-dir', type=Path, default=Path('/opt/oci-hpc/logs'))
    parser.add_argument('--since', help='Start of cron window in log-local time, YYYY-MM-DD HH:MM:SS')
    parser.add_argument('--until', help='End of cron window in log-local time, YYYY-MM-DD HH:MM:SS')
    args = parser.parse_args()
    identity = CLUSTER_ID.fullmatch(args.cluster_id)
    if not identity or (args.job_id and not re.fullmatch(r'\d{1,20}', args.job_id)):
        parser.error('完全な cluster_id と、指定する場合は数字の Job ID が必要です')
    try:
        cluster_date = datetime.strptime(identity['stamp'], '%Y%m%d%H%M')
        start = datetime.strptime(args.since, '%Y-%m-%d %H:%M:%S') if args.since else cluster_date.replace(second=0)
        end = datetime.strptime(args.until, '%Y-%m-%d %H:%M:%S') if args.until else start + timedelta(hours=24)
    except ValueError:
        parser.error('cluster_id の日時と時刻範囲を確認してください')
    if not timedelta(0) <= end - start <= timedelta(days=7):
        parser.error('時刻範囲は昇順で7日以内にしてください')
    since, until = (d.strftime('%Y-%m-%d %H:%M:%S') for d in (start, end))
    cluster = identity['name']
    observe = lambda path, kind: scan(path, kind, cluster, args.job_id, since, until)
    dates = [start.date() + timedelta(days=i) for i in range((end.date() - start.date()).days + 1)]
    print(json.dumps({
        'collected_at_utc': datetime.now(timezone.utc).isoformat(),
        'cluster_id': args.cluster_id, 'job_id': args.job_id, 'cron_window_local': [since, until],
        'cron_attribution': 'candidate_by_display_name_or_job_id; verify pool generation separately',
        'create': observe(args.log_dir / ('create_' + args.cluster_id + '.log'), 'create'),
        'delete': observe(args.log_dir / ('delete_' + args.cluster_id + '.log'), 'delete'),
        'cron': [observe(args.log_dir / ('crontab_slurm_' + date.strftime('%Y%m%d') + '.log'), 'cron') for date in dates],
    }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
