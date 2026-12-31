"""Exercise the rendered RDMA latency check using a simulated MPI process."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from jinja2 import Environment
import yaml


ROLE = Path(__file__).resolve().parents[1] / 'playbooks/roles/latency_check'
MINIMUM_NODES = 'cannot run this test, minimum number of nodes is 2'


class LatencyCheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.mpi = self.root / 'openmpi-test'
        (self.mpi / 'bin').mkdir(parents=True)
        (self.mpi / 'bin/mpivars.sh').write_text(':\n')
        (self.mpi / 'tests/imb').mkdir(parents=True)
        benchmark = self.mpi / 'tests/imb/IMB-MPI1'
        benchmark.write_text('#!/bin/bash\nexit 0\n')
        benchmark.chmod(0o755)
        mpi_stub = self.root / 'mpirun'
        mpi_stub.write_text(
            '#!/bin/bash\nprintf "%s\\n" "$@" > "$MPI_ARGS_FILE"\n'
            'printf "%s\\n" "$MPI_TEST_OUTPUT"\nexit "$MPI_TEST_STATUS"\n')
        mpi_stub.chmod(0o755)

    def exercise(self, mpi_output='', status=0, hosts=2, shape='BM.HPC2.36',
                 create_benchmark=True):
        (self.root / 'hosts').write_text(''.join(
            '192.0.2.{} node{}.local.vcn\n'.format(i, i) for i in range(1, hosts + 1)))
        if not create_benchmark:
            (self.mpi / 'tests/imb/IMB-MPI1').unlink()
        template = Environment(keep_trailing_newline=True).from_string(
            (ROLE / 'templates/latency_check.sh.j2').read_text())
        script = template.render(shape=shape)
        for original, relative in (('/usr/mpi/gcc', ''), ('/etc/hosts', 'hosts'),
                                   ('/tmp/latency_hostfile', 'latency_hostfile'),
                                   ('/tmp/latency.out', 'latency.out')):
            script = script.replace(original, str(self.root / relative))
        return subprocess.run(['bash', '-c', script], text=True, capture_output=True,
                              env=dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ['PATH'],
                                       MPI_ARGS_FILE=str(self.root / 'args'), MPI_TEST_OUTPUT=mpi_output,
                                       MPI_TEST_STATUS=str(status)), timeout=10)

    def test_normal_threshold_and_shape_options(self):
        for shape, rdma_device in [('BM.HPC2.36', 'mlx5_0:1'),
                                   ('BM.Optimized3.36', 'mlx5_2:1')]:
            with self.subTest(shape=shape):
                result = self.exercise('#processes = 2\n 64 1000 9.99', shape=shape)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, 'OK\n', ''))
                self.assertIn('UCX_NET_DEVICES=' + rdma_device,
                              (self.root / 'args').read_text().splitlines())

    def test_at_threshold_fails(self):
        result = self.exercise('#processes = 2\n 64 1000 10.00')
        self.assertEqual((result.returncode, result.stdout), (1, 'KO\n'))
        self.assertIn('exceeds the threshold', result.stderr)

    def test_mpi_failure_preserves_original_diagnostic(self):
        message = 'mpirun: unable to launch a process on node2'
        result = self.exercise(message, status=23)
        self.assertEqual((result.returncode, result.stdout), (1, 'KO\n'))
        self.assertIn('mpirun failed (exit 23)', result.stderr)
        self.assertIn(message, result.stderr)
        self.assertIn(message, (self.root / 'latency.out').read_text())

    def test_unusable_measurement_displays_raw_output_without_arithmetic_error(self):
        for output in ('unexpected table', '#processes = 2\n 64 1000 n/a',
                       '#processes = 0\n 64 1000 1.00', '#processes = 2'):
            with self.subTest(output=output):
                result = self.exercise(output)
                self.assertEqual((result.returncode, result.stdout), (1, 'KO\n'))
                self.assertIn('no valid 64-byte latency or positive process count', result.stderr)
                self.assertIn(output, result.stderr)
                self.assertNotIn('syntax error', result.stderr)
                self.assertNotIn('division by 0', result.stderr)

    def test_only_single_host_can_skip_minimum_node_error(self):
        result = self.exercise(MINIMUM_NODES, status=1, hosts=1)
        self.assertEqual((result.returncode, result.stdout), (0, 'OK\n'))
        result = self.exercise(MINIMUM_NODES, status=1, hosts=2)
        self.assertEqual((result.returncode, result.stdout), (1, 'KO\n'))
        self.assertIn(MINIMUM_NODES, result.stderr)

    def test_unrelated_shape_does_not_launch_mpi(self):
        result = self.exercise(shape='VM.Standard.E5.Flex')
        self.assertEqual((result.returncode, result.stdout), (0, 'OK\n'))
        self.assertFalse((self.root / 'args').exists())

    def test_missing_benchmark_is_reported_before_launch(self):
        result = self.exercise(create_benchmark=False)
        self.assertEqual((result.returncode, result.stdout), (1, 'KO\n'))
        self.assertIn('benchmark is missing or not executable', result.stderr)
        self.assertFalse((self.root / 'args').exists())

    def test_ansible_checks_return_code_and_keeps_retries(self):
        tasks = yaml.safe_load((ROLE / 'tasks/el.yml').read_text())
        task = next(task for task in tasks if task['name'] == 'Run Latency test')
        self.assertIn('latency_check.rc != 0', task['failed_when'])
        self.assertIn("'KO' in latency_check.stdout", task['failed_when'])
        self.assertEqual(task['retries'], 3)
        self.assertTrue(task['run_once'])
