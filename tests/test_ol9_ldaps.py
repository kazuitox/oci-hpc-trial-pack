"""Controller, Compute and cluster CLI must agree on the LDAP identity."""
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest import mock
from types import SimpleNamespace

import jinja2
import yaml

from tests.test_cluster_cli_notifications import load_cluster_cli, CLUSTER_CLI_PATH

try:
    import ldap3
except ImportError:
    ldap3 = None

ROLES = Path(CLUSTER_CLI_PATH).parents[2]
FQDN = "ol9-test-controller.public.cluster.oraclevcn.com"


def render(name, **context):
    template = (ROLES / name).read_text()
    return jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True).from_string(template).render(**context)


class LDAPIdentity(unittest.TestCase):
    def test_cli_checks_the_cluster_ca(self):
        module = load_cluster_cli()
        module.ldap_server()
        module.ldap3.Tls.assert_called_once_with(validate=ssl.CERT_REQUIRED,
                                                ca_certs_file='/etc/ssl/certs/cluster-ca.crt')
        module.ldap3.Server.assert_called_once_with('controller', use_ssl=True, tls=module.ldap3.Tls.return_value)
        source = Path(CLUSTER_CLI_PATH).read_text()
        self.assertEqual(source.count('ldap3.Server('), 1)
        self.assertNotIn('#bind_pass', source)

    def test_controller_aliases_match_san_without_ood(self):
        hosts = render('etc-hosts/templates/etc-hosts-controller.j2',
                       groups={'controller': ['ctrl'], 'slurm_backup': [], 'login': []},
                       hostvars={'ctrl': {'ansible_host': '192.0.2.1', 'ansible_fqdn': FQDN}})
        san = render('ssl/templates/san.conf.j2', ssl_cert_fqdn=FQDN, ssl_cert_altname='controller.cluster')
        for name in ('controller', 'controller.cluster', FQDN, FQDN.split('.')[0]):
            self.assertIn(name, hosts.split())
            self.assertIn('= ' + name + '\n', san)

    def test_ol9_compute_and_controller_use_the_same_verified_profile(self):
        tasks = yaml.safe_load((ROLES / 'sssd/tasks/main.yml').read_text())
        item = next(t for t in tasks if t.get('include_tasks') == 'el-9.yml')
        condition = jinja2.Environment().compile_expression(item['when'])
        for group in ('compute', 'controller', 'slurm_backup'):
            self.assertTrue(condition(ansible_distribution='OracleLinux', ansible_distribution_major_version='9',
                                      group_names=[group]))
        self.assertFalse(condition(ansible_distribution='OracleLinux', ansible_distribution_major_version='8'))
        profile = yaml.safe_load((ROLES / 'sssd/tasks/el-9.yml').read_text())
        config = next(t for t in profile if 'template' in t)
        result = render('sssd/templates/sssd.conf.j2', ansible_distribution='OracleLinux',
                        ansible_distribution_major_version='9', **config['vars'])
        self.assertIn('ldap_tls_reqcert = demand', result)
        self.assertIn('ldap_tls_cacert = /etc/openldap/certs/cluster-ca.crt', result)
        self.assertIn('ldap_uri = ldaps://controller\n', result)
        legacy = render('sssd/templates/sssd.conf.j2', groups={'controller': ['c']},
                        hostvars={'c': {'ansible_fqdn': FQDN}}, sssd_ldap_tls_reqcert='allow')
        self.assertIn('ldap_uri = ldaps://' + FQDN, legacy)

    @unittest.skipUnless(ldap3 and shutil.which('openssl'), 'requires ldap3 and OpenSSL')
    def test_actual_ldap3_handshake(self):
        with tempfile.TemporaryDirectory() as d:
            def openssl(*args):
                subprocess.run(['openssl', *args], cwd=d, check=True, capture_output=True, timeout=20)
            for ca in ['trusted', 'other']:
                openssl('req','-x509','-newkey','rsa:2048','-nodes','-keyout',ca+'.key','-out',ca+'.crt',
                        '-days','1','-subj','/CN='+ca)
            openssl('req','-newkey','rsa:2048','-nodes','-keyout','server.key','-out','server.csr',
                    '-subj','/CN='+FQDN)
            module = load_cluster_cli()
            module.ldap3 = ldap3
            module.cluster_ca = str(Path(d, 'trusted.crt'))
            for ca, valid_name in [('trusted', True), ('trusted', False), ('other', True)]:
                with self.subTest(ca=ca, valid_name=valid_name):
                    ext = render('ssl/templates/san.conf.j2', ssl_cert_fqdn=FQDN, ssl_cert_altname='controller.cluster')
                    if not valid_name:
                        ext = '[req_ext]\nsubjectAltName=DNS:controller.cluster\n'
                    Path(d, 'san.conf').write_text(ext)
                    openssl('x509','-req','-in','server.csr','-CA',ca+'.crt','-CAkey',ca+'.key',
                            '-out','server.crt','-extfile','san.conf','-extensions','req_ext','-set_serial','2')
                    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    context.load_cert_chain(Path(d,'server.crt'), Path(d,'server.key'))
                    client, peer = socket.socketpair()
                    client.settimeout(5)
                    peer.settimeout(5)
                    def serve():
                        try:
                            with context.wrap_socket(peer, server_side=True):
                                pass
                        except ssl.SSLError:
                            pass  # Client rejects the untrusted CA.
                    thread = threading.Thread(target=serve)
                    thread.start()
                    try:
                        conn = SimpleNamespace(server=module.ldap_server(), socket=client)
                        if ca == 'other':
                            with self.assertRaises(ssl.SSLCertVerificationError):
                                conn.server.tls.wrap_socket(conn, do_handshake=True)
                        elif not valid_name:
                            # ldap3 2.9.1 checks the hostname before assigning the TLS
                            # socket to the connection. Close that socket on rejection.
                            original = ldap3.core.tls.check_hostname

                            def checked(sock, *args):
                                try:
                                    return original(sock, *args)
                                finally:
                                    sock.close()

                            with mock.patch.object(ldap3.core.tls, 'check_hostname', checked):
                                with self.assertRaises(ldap3.core.exceptions.LDAPCertificateError):
                                    conn.server.tls.wrap_socket(conn, do_handshake=True)
                        else:
                            conn.server.tls.wrap_socket(conn, do_handshake=True)
                            self.assertTrue(conn.socket.getpeercert())
                    finally:
                        conn.socket.close()
                        peer.close()
                        thread.join(6)
