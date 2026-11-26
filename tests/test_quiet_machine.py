"""Verify the quiet machine profile: a host without Kubernetes that shares the host policy and adds measurement tuning."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import unittest
import yaml
from jinja2 import Environment

ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / 'vm/roles/vm/tasks'
CLUSTER = ROOT / 'cluster/clusters/performance-testing'
PROFILE = yaml.safe_load((CLUSTER / 'profile.yml').read_text())['vm_cluster_profile']
MACHINE = yaml.safe_load((ROOT / 'vm/profiles' / (PROFILE['machine_profile'] + '.yml')).read_text())['vm_machine_profile']


def tasks(name):
    return yaml.safe_load((TASKS / name).read_text())


class QuietMachineTests(unittest.TestCase):
    def test_profile_is_named_after_the_hardware_and_clock_it_was_measured_on(self):
        clock_mhz = MACHINE['tuning']['cpu_clock_khz'] // 1000
        self.assertTrue(PROFILE['machine_profile'].endswith('-%dmhz' % clock_mhz))
        self.assertEqual(MACHINE['tuning']['tuned_profile'], PROFILE['machine_profile'])
        self.assertFalse(MACHINE['kubernetes'])

    def test_host_without_kubernetes_never_reaches_kubernetes_tasks(self):
        install = tasks('install.yml')
        host = next(t for t in install if t.get('when') == 'not (hm_kubernetes | default(true) | bool)')
        included = [t.get('ansible.builtin.include_tasks') for t in host['block']]
        self.assertEqual(included, ['updates.yml', 'ssh-hardening.yml', 'low-memory.yml', 'tuning.yml'])
        for task in install:
            name = task.get('ansible.builtin.include_tasks')
            if name == 'private-network.yml' or 'k3s.yml' in [c.get('ansible.builtin.include_tasks') for c in task.get('block', [])]:
                self.assertIn('hm_kubernetes', str(task.get('when')))

    def test_tuned_profile_pins_the_clock_without_duplicating_the_host_policy(self):
        env = Environment()
        env.filters['bool'] = lambda value: str(value).strip().lower() in ('1', 'true', 'yes', 'on')
        tuned = env.from_string((ROOT / 'vm/roles/vm/templates/tuned.conf.j2').read_text()).render(hm_machine_profile=MACHINE)
        clock = str(MACHINE['tuning']['cpu_clock_khz'])
        lines = [l for l in tuned.splitlines() if l and not l.startswith('#')]
        self.assertIn('/sys/devices/system/cpu/cpu*/cpufreq/scaling_max_freq=' + clock, lines)
        self.assertIn('/sys/devices/system/cpu/cpu*/cpufreq/scaling_min_freq=' + clock, lines)
        self.assertLess(lines.index('/sys/devices/system/cpu/cpu*/cpufreq/scaling_max_freq=' + clock),
                        lines.index('/sys/devices/system/cpu/cpu*/cpufreq/scaling_min_freq=' + clock))
        self.assertIn('no_turbo=1', lines)
        for section in ['[sysctl]', '[vm]', '[service]', '[bootloader]']:
            self.assertNotIn(section, lines)
        self.assertNotIn('power/control', tuned)
        rules = env.from_string((ROOT / 'vm/roles/vm/templates/power-management.rules.j2').read_text()).render(hm_machine_profile=MACHINE)
        self.assertIn('ACTION=="add|bind", SUBSYSTEM=="pci", ATTR{power/control}="on"', rules)
        self.assertIn('set power_save off', rules)
        grub = env.from_string((ROOT / 'vm/roles/vm/templates/grub-tuning.cfg.j2').read_text()).render(hm_machine_profile=MACHINE)
        self.assertIn('${GRUB_CMDLINE_LINUX_DEFAULT} ' + ' '.join(MACHINE['tuning']['kernel_cmdline']), grub)

    def run_controller(self, host):
        env = {**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'vm/ansible.cfg')}
        env.pop('HM_PERFORMANCE_TESTING_HOST', None)
        if host is not None:
            env['HM_PERFORMANCE_TESTING_HOST'] = host
        playbook = shutil.which('ansible-playbook') or str(Path(sys.executable).parent / 'ansible-playbook')
        return subprocess.run([playbook, '-i', str(ROOT / 'vm/inventory/localhost.yml'),
            str(ROOT / 'vm/playbooks/bootstrap.yml'), '-e', 'vm_hosts_file=' + str(CLUSTER / 'hosts.yml'),
            '--limit', 'localhost'], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)

    @unittest.skipUnless(shutil.which('ansible-playbook') or (Path(sys.executable).parent / 'ansible-playbook').exists(),
                         'ansible-playbook not installed')
    def test_inventory_validates_without_kubernetes_settings(self):
        result = self.run_controller('192.0.2.10')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r'localhost\s+: ok=\d+\s+changed=\d+\s+unreachable=0\s+failed=0')

    @unittest.skipUnless(shutil.which('ansible-playbook') or (Path(sys.executable).parent / 'ansible-playbook').exists(),
                         'ansible-playbook not installed')
    def test_missing_address_fails_before_host_access(self):
        result = self.run_controller(None)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('environment variable', result.stdout + result.stderr)
        self.assertNotIn('PLAY [VM]', result.stdout)

    def test_host_key_is_pinned_by_name_not_by_address(self):
        hosts = yaml.safe_load((CLUSTER / 'hosts.yml').read_text())
        names = [l.split()[0] for l in (ROOT / 'vm/ssh_known_hosts').read_text().splitlines() if l and not l.startswith('#')]
        self.assertIn(hosts['vm_host_key_alias'], names)

if __name__ == '__main__':
    unittest.main()
