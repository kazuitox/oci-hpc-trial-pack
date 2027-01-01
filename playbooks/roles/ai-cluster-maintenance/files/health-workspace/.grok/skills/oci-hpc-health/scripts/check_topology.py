#!/usr/bin/env python3
"""Compare a topology/tree configuration with Slurm's current switch membership."""
import argparse
from datetime import datetime, timezone
import json
import re
from pathlib import Path
import shlex
import subprocess


def slurm(*args):
    result = subprocess.run(
        ['scontrol', *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        universal_newlines=True, check=True, timeout=12,
    )
    if not result.stdout.strip():
        raise ValueError("scontrol did not return diagnostic output")
    return result.stdout


def switches(text, source, expand):
    result = {}
    for number, line in enumerate(text.splitlines(), 1):
        fields = shlex.split(line, comments=True)
        if not fields:
            continue
        if any(field.lower() == 'include' or field.lower().startswith('include=') for field in fields):
            raise ValueError('{}:{} に Include があります。展開済み定義が必要です'.format(source, number))
        attrs = dict(field.split('=', 1) for field in fields if '=' in field)
        name = attrs.get('SwitchName')
        if not name:
            continue
        if name in result:
            raise ValueError('{}:{} にスイッチ {} の重複があります'.format(source, number, name))
        if not attrs.get('Nodes') and not attrs.get('Switches'):
            raise ValueError('{}:{} のスイッチ {} に所属がありません'.format(source, number, name))
        result[name] = {
            'nodes': expand(attrs['Nodes']) if attrs.get('Nodes') else set(),
            'children': expand(attrs['Switches']) if attrs.get('Switches') else set(),
        }
    if not result:
        raise ValueError('{} からスイッチを取得できません'.format(source))
    return result


def compare(config, runtime):
    fields = ('nodes', 'children')
    differences = []
    for name in sorted(config.keys() | runtime.keys()):
        file_switch, live_switch = config.get(name), runtime.get(name)
        if file_switch != live_switch:
            differences.append({
                'switch': name,
                'file_present': file_switch is not None,
                'runtime_present': live_switch is not None,
                'file_only': {field: sorted((file_switch or {}).get(field, set()) -
                                            (live_switch or {}).get(field, set())) for field in fields},
                'runtime_only': {field: sorted((live_switch or {}).get(field, set()) -
                                               (file_switch or {}).get(field, set())) for field in fields},
            })
    return differences


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--topology-conf', type=Path, default=Path('/etc/slurm/topology.conf'))
    parser.add_argument('--runtime-file', type=Path, help='Saved scontrol show topology output')
    args = parser.parse_args()
    result = {'check': 'slurm-topology', 'timestamp_utc': datetime.now(timezone.utc).isoformat(),
              'config_source': str(args.topology_conf),
              'runtime_source': str(args.runtime_file) if args.runtime_file else 'scontrol --local show topology',
              'mode': 'saved-runtime' if args.runtime_file else 'live'}
    cache = {}

    def expand(expression):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:,\[\]-]{0,4095}', expression):
            raise ValueError('ホストリスト形式が許可範囲外です')
        if expression not in cache:
            nodes = slurm('show', 'hostnames', expression).splitlines()
            if not nodes or any(not n.strip() for n in nodes):
                raise ValueError('ホストリストを展開できません')
            if len(nodes) != len(set(nodes)):
                raise ValueError('ホストリスト内に重複があります')
            cache[expression] = set(nodes)
        return cache[expression]

    try:
        config = switches(args.topology_conf.read_text(), result['config_source'], expand)
        output = args.runtime_file.read_text() if args.runtime_file else slurm('--local', 'show', 'topology')
        runtime = switches(output, result['runtime_source'], expand)
        result['differences'] = compare(config, runtime)
        result['status'] = 'MISMATCH' if result['differences'] else 'MATCH'
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        result['status'] = 'UNKNOWN'
        result['error_type'] = type(error).__name__
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return {'MATCH': 0, 'MISMATCH': 1, 'UNKNOWN': 2}[result['status']]


if __name__ == '__main__':
    raise SystemExit(main())
