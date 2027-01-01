#!/usr/bin/env python3
"""Operator-only export of selected diagnostic facts inside a filesystem sandbox."""
import argparse
from datetime import datetime, timedelta
import json
import os
import pwd
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
BWRAP = '/usr/bin/bwrap'
PYTHON = '/usr/bin/python3'
SLURM = Path('/etc/slurm')
PRODUCT = Path('/opt/oci-hpc')
LOGS = PRODUCT / 'logs'
CLUSTER_ID = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9.-]{0,95}_(\d{12})')
LOCAL_TIME = '%Y-%m-%d %H:%M:%S'


def mount_file(command, path, optional=False, system_binary=False):
    """Allow regular files at their canonical locations, excluding linked files."""
    try:
        state = path.lstat()
    except FileNotFoundError:
        if optional:
            return
        raise
    if (path != path.resolve(strict=True) or not stat.S_ISREG(state.st_mode)
            or (state.st_nlink != 1 and not system_binary)):
        raise ValueError('Refused linked or non-regular input: {}'.format(path))
    command.extend(['--ro-bind', str(path), str(path)])


def command_base():
    command = [BWRAP, '--unshare-user', '--unshare-pid', '--unshare-ipc',
               '--new-session', '--die-with-parent',
               '--setenv', 'PATH', '/usr/bin', '--setenv', 'HOME', '/tmp',
               '--setenv', 'LC_ALL', 'C.UTF-8', '--setenv', 'SLURM_CONF', '/etc/slurm/slurm.conf',
               '--tmpfs', '/tmp', '--dev', '/dev', '--chdir', '/tmp']
    for directory in ('/usr/lib', '/usr/lib64'):
        if Path(directory).is_dir():
            command.extend(['--ro-bind', directory, directory])
    for link, target in (('/lib', 'usr/lib'), ('/lib64', 'usr/lib64')):
        if Path('/' + target).is_dir():
            command.extend(['--symlink', target, link])
    for program in (PYTHON, '/usr/bin/scontrol'):
        real = Path(program).resolve(strict=True)
        mount_file(command, real, system_binary=True)
        if str(real) != program:
            command.extend(['--symlink', str(real), program])
    for relative in ('ld.so.cache', 'nsswitch.conf', 'hosts', 'resolv.conf', 'localtime'):
        original = Path('/etc') / relative
        if original.exists():
            # The system resolver and timezone may be distro-managed symlinks.
            canonical = original.resolve(strict=True)
            if not stat.S_ISREG(canonical.stat().st_mode):
                raise ValueError('Invalid system file: {}'.format(original))
            command.extend(['--ro-bind', str(canonical), str(original)])
    for filename in ('slurm.conf', 'topology.conf'):
        mount_file(command, SLURM / filename)
    socket = Path('/run/munge/munge.socket.2')
    if socket.exists():
        if socket.resolve(strict=True) != socket or not stat.S_ISSOCK(socket.lstat().st_mode):
            raise ValueError('Invalid MUNGE socket')
        command.extend(['--ro-bind', str(socket), str(socket), '--symlink', '/run', '/var/run'])
    return command


def resolver_data(account_file, group_file):
    """Expose only the local identities required by scontrol and the interpreter."""
    path = SLURM / 'slurm.conf'
    if path.resolve(strict=True) != path:
        raise ValueError('Slurm configuration path is linked')
    with path.open() as stream:
        config = stream.read(256 * 1024 + 1)
    if len(config) > 256 * 1024:
        raise ValueError('Slurm configuration exceeds the collection bound')
    user = re.search(r'^\s*SlurmUser\s*=\s*([a-zA-Z_][a-zA-Z0-9_-]*)\s*(?:#.*)?$', config, re.M)
    accounts = [pwd.getpwuid(0), pwd.getpwuid(os.getuid())]
    if user:
        accounts.append(pwd.getpwnam(user.group(1)))
    by_name = {account.pw_name: account for account in accounts}
    for name, account in by_name.items():
        account_file.write('{}:x:{}:{}::/tmp:/usr/bin/false\n'.format(name, account.pw_uid, account.pw_gid).encode())
    for group in sorted({account.pw_gid for account in by_name.values()}):
        group_file.write('sandbox-{}:x:{}:\n'.format(group, group).encode())
    descriptors = []
    command = []
    for fixture, destination in ((account_file, '/etc/passwd'), (group_file, '/etc/group')):
        fixture.seek(0)
        descriptors.append(fixture.fileno())
        command.extend(['--ro-bind-data', str(fixture.fileno()), destination])
    return command, tuple(descriptors)


def scoped_run(base, helper, args, files=(), descriptors=()):
    command = list(base)
    for file in files:
        mount_file(command, file, optional=True)
    mount_file(command, HERE / helper)
    command.extend(['--', PYTHON, '-I', '-B', str(HERE / helper), *args])
    for descriptor in descriptors:
        os.lseek(descriptor, 0, os.SEEK_SET)
    response = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=55, close_fds=True, env={}, pass_fds=descriptors)
    try:
        return json.loads(response.stdout)
    except (UnicodeError, ValueError):
        return {'status': 'UNKNOWN', 'reason': 'sandbox_or_probe_failed', 'exit_code': response.returncode}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cluster-id')
    parser.add_argument('--job-id')
    parser.add_argument('--since', help='Cron start in log-local time, YYYY-MM-DD HH:MM:SS')
    parser.add_argument('--until', help='Cron end in log-local time, YYYY-MM-DD HH:MM:SS')
    args = parser.parse_args()
    if not args.cluster_id and any((args.job_id, args.since, args.until)):
        parser.error('Cron scope options require --cluster-id')
    if args.job_id and not re.fullmatch(r'\d{1,20}', args.job_id):
        parser.error('Job ID must be numeric')
    log_args, log_files = [], []
    if args.cluster_id:
        identity = CLUSTER_ID.fullmatch(args.cluster_id)
        if not identity:
            parser.error('Exact cluster_id is required')
        try:
            cluster_time = datetime.strptime(identity.group(1), '%Y%m%d%H%M')
            start = datetime.strptime(args.since, LOCAL_TIME) if args.since else cluster_time
            end = datetime.strptime(args.until, LOCAL_TIME) if args.until else start + timedelta(hours=24)
        except ValueError:
            parser.error('Invalid cluster timestamp or cron window')
        if not timedelta(0) <= end - start <= timedelta(days=7):
            parser.error('Cron window must be chronological and within seven days')
        log_args = ['--cluster-id', args.cluster_id, '--since', start.strftime(LOCAL_TIME), '--until', end.strftime(LOCAL_TIME)]
        if args.job_id:
            log_args.extend(['--job-id', args.job_id])
        log_files = [LOGS / '{}_{}.log'.format(kind, args.cluster_id) for kind in ('create', 'delete')]
        for offset in range((end.date() - start.date()).days + 1):
            day = start.date() + timedelta(days=offset)
            log_files.append(LOGS / ('crontab_slurm_' + day.strftime('%Y%m%d') + '.log'))
    try:
        with tempfile.TemporaryFile() as accounts, tempfile.TemporaryFile() as groups:
            command = command_base()
            generated, descriptors = resolver_data(accounts, groups)
            command.extend(generated)
            topology = scoped_run(command, 'check_topology.py', [], descriptors=descriptors)
            logs = scoped_run(command, 'check_logs.py', log_args, log_files, descriptors=descriptors) if log_args else None
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(json.dumps({'status': 'UNKNOWN', 'reason': type(error).__name__}))
        return 2
    print(json.dumps({'topology': topology, 'autoscaling_logs': logs}, ensure_ascii=False, indent=2))
    return 2 if topology.get('status') == 'UNKNOWN' or (logs and logs.get('status') == 'UNKNOWN') else 0


if __name__ == '__main__':
    sys.exit(main())
