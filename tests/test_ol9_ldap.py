"""Run the actual LDAP role control flow with simulated OpenLDAP command results."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROLE = Path(__file__).resolve().parents[1] / 'playbooks/roles/openldap'
PLAY = os.environ.get('ANSIBLE_PLAYBOOK_BINARY') or shutil.which('ansible-playbook')
RECORDS = (ROLE / 'files/local_schema.ldif').read_text().strip().split('\n\n')
DNS = [record.splitlines()[0][4:] for record in RECORDS]
POLICY = DNS[-1]

PLUGIN = r"""
import json, os, shlex
from pathlib import Path
from ansible.plugins.action import ActionBase

class ActionModule(ActionBase):
    def run(self, tmp=None, task_vars=None):
        path = Path(os.environ['LDAP_FIXTURE'])
        state = json.loads(path.read_text())
        command = self._task.args['cmd']
        argv = shlex.split(command)
        ldif = self._task.args.get('stdin', '')
        rc, out = 0, ''
        if argv[0] == 'ldapmodify':
            if 'olcModuleLoad: ppolicy' in ldif:
                if state['module']:
                    rc = 20
                elif state.get('failure') == 'module':
                    rc = 80
                else:
                    state['module'] = True
            elif 'olcOverlay: ppolicy' in ldif:
                if state['overlay'] or not state['module'] or state['mdb'] not in ldif:
                    rc = 68
                else:
                    state['overlay'] = True
            else:
                rc = 53
        elif argv[0] == 'ldapadd':
            dn = ldif.splitlines()[0][4:]
            if dn in state['entries']:
                rc = 68
            elif 'objectClass: pwdPolicy' in ldif and 'pwdAttribute: 2.5.4.35' not in ldif.splitlines():
                # The OL8 server returned LDAP_INVALID_SYNTAX for the descriptor.
                rc = 21
            elif state.get('failure') == 'add' or ('pwdPolicy' in ldif and not state['module']):
                rc = 21
            else:
                state['entries'].append(dn)
        elif argv[0] == 'ldapsearch':
            dn = argv[argv.index('-b')+1]
            if dn == 'cn=Subschema':
                out = "objectClasses: ( 1.2 NAME 'pwdPolicy' )" if state['module'] else ''
            elif dn == state['mdb']:
                if state['overlay'] and not (state.get('failure') == 'conflict' and 'Default=' in command):
                    out = 'dn: olcOverlay={2}ppolicy,' + dn
            elif state.get('failure') == 'bind':
                rc = 49
            elif dn not in state['entries']:
                rc = 32
            elif state.get('failure') != 'malformed' or 'pwdPolicy' not in command:
                out = 'dn: ' + dn
        else:
            rc = 53
        state['commands'].append([command, ldif])
        path.write_text(json.dumps(state))
        return dict(rc=rc, stdout=out, stdout_lines=out.splitlines(), failed=rc != 0)
"""


@unittest.skipUnless(PLAY, 'ansible-playbook required')
class LDAPBootstrap(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'action_plugins').mkdir()
        (self.root / 'action_plugins/probe.py').write_text(PLUGIN)
        shutil.copytree(ROLE / 'files', self.root / 'files')
        for name in ('initialize.yml', 'seed_entry.yml'):
            tasks = yaml.safe_load((ROLE / 'tasks' / name).read_text())
            for block in tasks:
                for task in block.get('block', []):
                    if 'command' in task:
                        value = task.pop('command')
                        task['probe'] = dict(cmd=value) if isinstance(value, str) else value
            (self.root / name).write_text(json.dumps(tasks))

    def exercise(self, entries=(), module=False, overlay=False, failure='', major='9', index=1):
        mdb = 'olcDatabase={%d}mdb,cn=config' % index
        state = self.root / 'state.json'
        state.write_text(json.dumps(dict(entries=list(entries), module=module, overlay=overlay,
                                         commands=[], mdb=mdb, failure=failure)))
        params = dict(ansible_distribution='Ubuntu' if major == '24' else 'OracleLinux',
                      ansible_distribution_major_version=major, ansible_distribution_version=major+'.04',
                      mdb_dns=['dn: ' + mdb], ldap_runtime=dict(path='/run/test'))
        play = [dict(hosts='localhost', gather_facts=False, vars=params,
                     tasks=[dict(include_tasks='initialize.yml')])]
        (self.root / 'play.yml').write_text(json.dumps(play))
        run = subprocess.run([PLAY, '-i', 'localhost,', 'play.yml'], cwd=self.root,
                             env=dict(os.environ, LDAP_FIXTURE=str(state)),
                             capture_output=True, text=True, timeout=90)
        self.assertEqual(run.returncode, 2 if failure else 0, (run.stdout + run.stderr)[-1800:])
        return json.loads(state.read_text())

    def test_fresh_ol9(self):
        state = self.exercise()
        self.assertEqual(state['entries'], DNS)
        self.assertTrue(state['module'] and state['overlay'])
        self.assertEqual([ldif.strip() for cmd, ldif in state['commands'] if cmd.startswith('ldapadd')], RECORDS)

    def test_partial_import_and_replay(self):
        state = self.exercise(DNS[:-1], index=2)
        self.assertEqual(state['entries'], DNS)
        self.assertEqual(sum(cmd.startswith('ldapadd') for cmd, _ in state['commands']), 1)
        done = self.exercise(DNS, module=True, overlay=True, index=2)
        self.assertTrue(all(cmd.startswith('ldapsearch') for cmd, _ in done['commands']))

    def test_ol8_retry_imports_only_the_missing_policy(self):
        state = self.exercise(DNS[:-1], major='8', module=True)
        added = [ldif for cmd, ldif in state['commands'] if cmd.startswith('ldapadd')]
        self.assertEqual(state['entries'], DNS)
        self.assertEqual(len(added), 1)
        self.assertIn('pwdAttribute: 2.5.4.35', added[0].splitlines())
        self.assertFalse(state['overlay'])

    def test_missing_entry_with_existing_policy(self):
        state = self.exercise(DNS[:2] + DNS[3:], module=True, overlay=True)
        self.assertEqual(state['entries'][-1], DNS[2])
        self.assertEqual(len(state['entries']), len(DNS))

    def test_errors_are_not_ignored(self):
        for failure in ('bind', 'add', 'module', 'malformed', 'conflict'):
            with self.subTest(failure=failure):
                state = self.exercise(DNS[:-1], failure=failure, overlay=failure == 'conflict')
                if failure in ('bind', 'add', 'module'):
                    self.assertFalse(state['overlay'])
                    self.assertNotIn(POLICY, state['entries'])

    def test_other_os_preserve_policy_configuration(self):
        for major in ('7', '8', '24'):
            with self.subTest(major=major):
                state = self.exercise(major=major, module=major != '24')
                self.assertEqual(state['entries'], DNS)
                self.assertFalse(state['overlay'])
                if major != '24':
                    self.assertFalse(any(cmd.startswith('ldapmodify') for cmd, _ in state['commands']))

    def test_credentials_are_file_based_and_cleaned(self):
        wrapper = yaml.safe_load((ROLE / 'tasks/main.yml').read_text())[-1]
        self.assertEqual(wrapper['always'][0]['file'], dict(path='{{ ldap_runtime.path }}', state='absent'))
        for name in ('el.yml', 'debian.yml'):
            source = (ROLE / 'tasks' / name).read_text()
            self.assertNotIn('ignore_errors:', source)
            self.assertNotIn('/tmp/', source)
            self.assertIn('include_tasks: initialize.yml', source)
            tasks = yaml.safe_load(source)
            secret = next(t for t in tasks if 'lookup(\'password\'' in str(t))
            self.assertTrue(secret['no_log'])
            self.assertFalse(secret['diff'])
            self.assertEqual(secret['copy']['mode'], '0600')
            hashing = next(t for t in tasks if 'slappasswd' in t.get('command', ''))
            self.assertTrue(hashing['no_log'])
            self.assertIn('-T {{ ldap_runtime.path }}/bind', hashing['command'])
            self.assertNotIn(' -s ', hashing['command'])
        seed = (ROLE / 'tasks/seed_entry.yml').read_text()
        self.assertNotIn(' -w ', seed)
        self.assertIn('-y {{ ldap_runtime.path }}/bind', seed)

    def test_password_is_censored_and_runtime_removed_on_failure(self):
        # Use the real copy, command and always tasks in an unprivileged sandbox.
        wrapper = yaml.safe_load((ROLE / 'tasks/main.yml').read_text())[-1]
        wrapper['become'] = False
        wrapper['block'][0]['tempfile']['path'] = str(self.root)
        tasks = yaml.safe_load((ROLE / 'tasks/el.yml').read_text())
        copy = next(t for t in tasks if 'lookup(\'password\'' in str(t))
        hash_task = next(t for t in tasks if 'slappasswd' in t.get('command', ''))
        password = self.root / 'root.txt'
        password.write_text('DUMMY_MANAGER_PASSWORD\n')
        copy['copy']['content'] = copy['copy']['content'].replace(
            '/etc/opt/oci-hpc/passwords/openldap/root.txt', str(password))
        stub = self.root / 'hash-stub'
        stub.write_text('#!/bin/sh\ngrep -qx DUMMY_MANAGER_PASSWORD "$4" || exit 3\n'
                        'touch "$0.executed"\ncat "$4" >&2\nexit 42\n')
        stub.chmod(0o700)
        hash_task['command'] = hash_task['command'].replace('slappasswd', str(stub))
        (self.root / 'el.yml').write_text(json.dumps([copy, hash_task]))
        params = dict(ansible_connection='local', ansible_python_interpreter=sys.executable,
                      ansible_os_family='RedHat', ansible_distribution='OracleLinux')
        play = [dict(hosts='localhost', gather_facts=False, vars=params, tasks=[wrapper])]
        (self.root / 'play.yml').write_text(json.dumps(play))
        run = subprocess.run([PLAY, '-i', 'localhost,', '-vv', '--diff', 'play.yml'],
                             cwd=self.root, capture_output=True, text=True, timeout=90)
        self.assertEqual(run.returncode, 2, (run.stdout + run.stderr)[-1100:])
        self.assertIn('Hash OpenLDAP root password', run.stdout)
        self.assertTrue((self.root / 'hash-stub.executed').exists())
        self.assertIn('censored', run.stdout)
        self.assertNotIn('DUMMY_MANAGER_PASSWORD', run.stdout + run.stderr)
        self.assertEqual(list(self.root.glob('oci-hpc-ldap-*')), [])
