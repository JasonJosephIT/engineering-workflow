"""What only Windows does: locks, killed process trees, Git's bash, the Task Scheduler heartbeat."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from xml.etree import ElementTree

from tests import test_factory
from tests.test_factory import FAKE_SCHTASKS, LOCK, ROOT, WINDOWS, AoRunnerTests, FactoryTests, fake_tool

sys.path.insert(0, str(ROOT))
import factory
import workflow
if WINDOWS: import windows


@unittest.skipUnless(WINDOWS, 'Windows only')
class WindowsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()

    def beats(self, seconds=1.0):
        """Whether something still writes to `beat`."""
        before = (self.base / 'beat').read_bytes(); time.sleep(seconds)
        return (self.base / 'beat').read_bytes() != before

    # a process whose parent is gone at once: the kind a kill by parent id can miss
    ORPHAN = '( ( while :; do date +%s%N > beat; sleep 0.1; done ) >/dev/null 2>&1 & ); while [ ! -s beat ]; do sleep 0.1; done; '

    def test_a_gate_over_its_time_limit_is_stopped_with_everything_it_started(self):
        begin = time.time()
        out, _, code = factory.run_bash(['-c', self.ORPHAN + 'echo started; sleep 600'], self.base, 0.25)
        self.assertEqual((out, code), ('started\n', None))
        self.assertLess(time.time() - begin, 60)
        self.assertFalse(self.beats())

    def test_what_a_finished_gate_leaves_running_does_not_lock_the_folder(self):
        folder = self.base / 'tree'; folder.mkdir()
        out, _, code = factory.run_bash(['-c', 'cd tree; ' + self.ORPHAN + 'echo done; exit 3'], self.base, 1)
        self.assertEqual((out, code), ('done\n', 3))
        windows.remove_tree(folder)
        self.assertFalse(folder.exists())

    def test_a_folder_in_use_is_removed_once_it_is_free_and_files_are_never_deleted(self):
        folder = self.base / 'tree'; (folder / 'deep').mkdir(parents=True)
        holder = subprocess.Popen([sys.executable, '-c', 'import time; print(1, flush=True); time.sleep(2)'],
                                  cwd=folder / 'deep', stdout=subprocess.PIPE)
        holder.stdout.readline()
        with self.assertRaises(OSError): os.rmdir(folder / 'deep')
        self.assertTrue(factory.drop_empty(folder)); holder.wait(); holder.stdout.close()
        folder.mkdir(); (folder / 'new.txt').write_text('x')
        self.assertFalse(factory.drop_empty(folder)); self.assertTrue((folder / 'new.txt').exists())

    def test_output_in_any_encoding_is_read(self):
        out, *_ = factory.run_bash(['-c', r"printf 'caf\xc3\xa9 \x81\n'"], self.base, 1)
        self.assertEqual(out, 'caf\u00e9 \ufffd\n')

    def test_gits_own_bash_runs_even_when_another_bash_comes_first(self):
        fake_tool(self.base, 'bash', f"#!{sys.executable}\nprint('the wrong bash')\n")
        path = os.environ['PATH']; self.addCleanup(os.environ.__setitem__, 'PATH', path)
        os.environ['PATH'] = f'{self.base}{os.pathsep}{path}'
        self.assertEqual(factory.run_bash(['-c', 'echo right'], self.base, 1)[0], 'right\n')

    def test_a_lock_excludes_other_processes_and_ends_with_its_holder(self):
        lock = self.base / 'lock'
        holder = subprocess.Popen([sys.executable, '-c', LOCK + 'f=open(sys.argv[1],"a"); fcntl.flock(f, fcntl.LOCK_EX); '
                                   'print(1, flush=True); time.sleep(60)', str(lock)], stdout=subprocess.PIPE)
        with open(lock, 'a') as mine:
            try:
                holder.stdout.readline()
                with self.assertRaises(BlockingIOError): windows.flock(mine, windows.LOCK_EX | windows.LOCK_NB)
                with self.assertRaises(TimeoutError): factory.lock_within(mine, windows.LOCK_EX, 0.2)
            finally: holder.kill(); holder.wait(); holder.stdout.close()
            factory.lock_within(mine, windows.LOCK_EX, 5)

    def test_a_file_that_someone_is_reading_can_still_be_saved(self):
        path, stop, errors = self.base / 'ledger.json', threading.Event(), []
        workflow.write_atomic(path, b'{}')
        def read():
            while not stop.is_set():
                try: workflow.read_json(path)
                except Exception as error: errors.append(error)
        reader = threading.Thread(target=read); reader.start()
        try:
            for n in range(300): workflow.write_atomic(path, json.dumps({'n': n}).encode())
        finally: stop.set(); reader.join()
        self.assertEqual((errors[:1], workflow.read_json(path)), ([], {'n': 299}))

    def test_a_batch_file_is_no_runner(self):
        (self.base / 'ao.cmd').write_text('@echo hi\n')
        os.environ['AO_CLI_COMMAND'] = str(self.base / 'ao.cmd'); self.addCleanup(os.environ.pop, 'AO_CLI_COMMAND')
        with self.assertRaisesRegex(ValueError, 'is a batch file'): factory.ao_executable()

    @unittest.skipUnless(os.environ.get('EW_REAL_TASK'), 'makes a real scheduled task; set EW_REAL_TASK=1')
    def test_the_real_task_scheduler_runs_and_forgets_the_task(self):
        label = f'{factory.HEARTBEAT_PREFIX}test.{uuid.uuid4().hex[:8]}'
        windows.register(label, str(self.base), str(self.base), {'PATH': str(self.base)})
        try:
            windows.tick_now(label, self.base)
            log, deadline = self.base / 'heartbeat.log', time.time() + 40
            while not (log.exists() and 'No factory installed' in log.read_text()) and time.time() < deadline: time.sleep(0.3)
            self.assertIn('No factory installed', log.read_text())
            self.assertFalse((self.base / windows.NOW).exists())
        finally: windows.remove(label)
        with self.assertRaises(ValueError): windows.schtasks('/Query', '/TN', label)


@unittest.skipUnless(WINDOWS, 'Windows only')
class WindowsHeartbeatTests(unittest.TestCase):
    """The ao runner with a fake `ao` and a fake `schtasks` that keeps the task it was given."""
    setUp, tearDown, git, cli = AoRunnerTests.setUp, AoRunnerTests.tearDown, FactoryTests.git, FactoryTests.cli
    ledger, state, install_ao = FactoryTests.ledger, FactoryTests.state, AoRunnerTests.install_ao
    ao_calls, ticket_tree, wait_for = AoRunnerTests.ao_calls, AoRunnerTests.ticket_tree, FactoryTests.wait_for
    label = 'com.engineering-workflow.factory.demo.demo'

    def calls(self): return [json.loads(line) for line in (self.ao_dir / 'schtasks.jsonl').read_text().splitlines()]

    def task(self):
        """(command, its argument line, the whole task) of the registered task."""
        space = {'t': 'http://schemas.microsoft.com/windows/2004/02/mit/task'}
        task = ElementTree.fromstring((self.ao_dir / 'task.xml').read_bytes())
        find = lambda name: task.find(f'.//t:{name}', space).text
        return find('Command'), find('Arguments'), find

    def test_install_makes_an_hourly_task_and_uninstall_removes_it(self):
        self.install_ao()
        self.assertEqual(self.state()['automation_id'], self.label)
        command, _, find = self.task()
        self.assertEqual((Path(command).name, find('Interval'), find('ExecutionTimeLimit')), ('pythonw.exe', 'PT1H', 'PT0S'))
        self.assertEqual(self.calls()[0][:3], ['/Create', '/TN', self.label])
        self.cli('uninstall')
        self.assertEqual(self.calls()[-1], ['/Delete', '/TN', self.label, '/F'])

    def test_the_task_ticks_when_there_is_work_and_only_then(self):
        self.install_ao('--paused')
        command, arguments, _ = self.task()
        run = lambda: subprocess.run(f'"{command}" {arguments}', env=self.env, timeout=120).returncode
        self.assertEqual((run(), self.state()['last_tick']), (1, None))  # paused: the precheck stops it
        state = self.state(); state['mode'] = 'running'; (self.state_dir / 'state.json').write_text(json.dumps(state))
        self.assertEqual(run(), 0)
        self.assertEqual(self.ledger()['01']['state'], 'working')

    def test_a_workers_report_ticks_in_the_task_not_under_the_worker(self):
        self.install_ao(); self.cli('tick')
        tree = self.ticket_tree()
        (tree / 'thing.txt').write_text('built\n')
        self.git('add', '-A', cwd=tree); self.git('commit', '-qm', 'Build thing', cwd=tree)
        self.cli('report', '01', 'approved', '--slowed-by', 'nothing', '--detach', project=tree)
        self.assertEqual(self.calls()[-1], ['/Run', '/TN', self.label])
        self.assertEqual(self.ledger()['01']['state'], 'approved')  # nothing ticked here
        command, arguments, _ = self.task()
        subprocess.run(f'"{command}" {arguments}', env=self.env, timeout=120)
        self.assertEqual(self.ledger()['01']['state'], 'merged')

    def test_without_its_task_a_report_still_ticks(self):
        self.install_ao(); self.cli('tick')
        fake_tool(self.fakebin, 'schtasks', f'#!{sys.executable}\nimport sys; sys.exit(1)\n')
        tree = self.ticket_tree()
        self.cli('report', '01', 'blocked', '--reason', 'x', '--detach', project=tree)
        last = self.state()['last_tick']
        self.wait_for(lambda: self.state()['last_tick'] != last)


del AoRunnerTests, FactoryTests  # imported fixtures, not tests of this file

if __name__ == '__main__':
    unittest.main()
