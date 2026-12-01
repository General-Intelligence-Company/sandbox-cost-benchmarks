"""Local browser-only matched cost experiment; no S3 dependency."""

import argparse
import asyncio
import hashlib
import io
import json
import os
from pathlib import Path
import time
import uuid
import zipfile

from PIL import Image

from . import browser_tools
from .cost_experiment import CostRunner, STRATEGIES
from .providers import PROVIDERS
from .runner import Evidence, Runner, assets, now, python


class BrowserCostRunner(CostRunner):
    def tools_installation(self):
        return browser_tools.installation()

    def tools_archive(self):
        return browser_tools.archive()

    async def bootstrap(self, sid, row):
        started = time.monotonic()
        await self.exec(sid, self.tools_installation(), 1200)
        row['bootstrap_s'] = time.monotonic() - started
        row['browser_preparation'] = json.loads(await self.exec(
            sid, 'cat /opt/bench/browser-prepared.json', 30))

    async def start_guest(self, sid):
        if self.c['provider'] == 'boat':
            # Wait for the snapshot filesystem handoff before creating browser
            # profiles or session sockets. Keep this time in startup and cost.
            filesystem_check = """import json, subprocess, time
paths = ['/workspace', '/opt/bench', '/opt/browser-node', '/opt/browser-tools', '/root/.agent-browser']
started = time.monotonic()
deadline = started + 180
while True:
    mounts = {path: subprocess.check_output(['findmnt', '-T', path, '-n', '-o', 'FSTYPE,SOURCE'], text=True).strip() for path in paths}
    if all('ascii-lazyfs' not in value for value in mounts.values()):
        print(json.dumps({'wait_s': time.monotonic() - started, 'mounts': mounts}))
        break
    if time.monotonic() >= deadline:
        raise TimeoutError('Boat filesystem handoff incomplete: ' + json.dumps(mounts))
    time.sleep(.1)
"""
            receipt = json.loads(await self.exec(sid, '$(command -v sudo || true) ' + python(filesystem_check), 190))
            self.e.log('filesystem_handoff_ready', id=sid, **receipt)
        code = '''import json
from pathlib import Path
names = ['/opt/bench/record_resource_usage.py', '/opt/bench/browser_workload.py']
found = {name: [] for name in names}
for path in Path('/proc').glob('[0-9]*/cmdline'):
    try:
        args = path.read_bytes().decode().split('\\0')
    except (OSError, UnicodeError):
        continue
    for name in names:
        if name in args:
            found[name].append(int(path.parent.name))
print(json.dumps(found))'''
        processes = json.loads(await self.exec(sid, '$(command -v sudo || true) ' + python(code), 30))
        for script, pids in processes.items():
            if len(pids) > 1:
                raise RuntimeError('Duplicate workload processes: ' + script)
            if pids:
                self.e.log('service_reused', id=sid, service=script, pid=pids[0])
            else:
                command = 'python3 -u ' + script
                if self.c['provider'] == 'boat' and script.endswith('/browser_workload.py'):
                    # Restored Boat images can replace the watched filesystem during hydration.
                    command = 'CHOKIDAR_USEPOLLING=true CHOKIDAR_INTERVAL=100 ' + command
                pid = await self.p.start_service(sid, command,
                    '/var/log/bench/' + Path(script).stem + '.log')
                self.e.log('service_started', id=sid, service=script, pid=pid)
        # Wait for the existing process to bind. This is a readiness observation,
        # never another start or a replay of a browser task.
        deadline = time.monotonic() + 30
        while True:
            try:
                await self.guest(sid, {'op': 'progress'}, 10)
                break
            except Exception:
                if time.monotonic() >= deadline:
                    raise
                await asyncio.sleep(.1)

    async def task(self, sid, row, case, number):
        task_id = f'{self.run_id}-{case["arm"]}-{case["index"]}-task{number}'
        previous = 'Ready to edit' if number == 1 else task_id[:-1] + '1'
        color = '#0aa67d' if number == 1 else '#f16c0a'
        async with self.phase(case, 'task_' + str(number)) as event:
            result = await self.guest(sid, {'op': 'task', 'task_id': task_id,
                'previous_marker': previous, 'color': color}, 300, timing=event)
            case['tasks'].append({'task': number, 'task_id': task_id,
                'previous_marker': previous, 'color': color, 'result': result,
                'status': 'pending', 'sandbox_id': sid})
            case['guest_completed_tasks'] += 1
            event['result'] = result
            if number == 1:
                row['saved_state'] = {'marker': task_id, 'repo_path': '/workspace/browser-app'}
                row['full_workflow_s'] = time.monotonic() - row['t0']
                row['status'] = 'passed'
                self.e.save_trial(row)
            return result

    async def pause(self, sid, row, case):
        if self.c['provider'] in ('vercel', 'beam'):
            # Disk restore starts fresh processes, so flush Chromium's owned
            # profile before saving it rather than persisting its live lock.
            async with self.phase(case, 'browser_close_before_disk_pause'):
                await self.exec(sid, 'PATH=/opt/browser-node/bin:$PATH /opt/browser-tools/node_modules/.bin/agent-browser '
                    '--config /opt/bench/agent-browser.json --session bench --json close', 60)
        return await super().pause(sid, row, case)

    async def case(self, arm, index):
        case = {'arm': arm, 'index': index, 'status': 'running', 'phases': [],
            'checkpoints': [], 'archives': [], 'completed_tasks': 0,
            'guest_completed_tasks': 0, 'tasks': []}
        self.e.state['cost_cases'].append(case)
        row = {'case': arm, 'index': index, 'status': 'dispatched',
            'dispatched_at': now(), 't0': time.monotonic()}
        self.e.state['trials'].append(row)
        sid = None
        try:
            self.require_confirmed_operations()
            name = f'sb-{self.run_id}-{arm[0]}-{index}'
            async with self.phase(case, 'create') as event:
                started = time.monotonic()
                sid = await self.e.mutation('create', lambda: self.p.create(name, self.c.get('prepared_ref')), name=name)
                row['provider_lifecycle_s'] = time.monotonic() - started
                row['sandbox_id'] = sid
                self.e.state['owned'][sid] = {'name': name, 'deleted': False}
                case['initial_trial'] = {'case': arm, 'index': index}
                event['sandbox_id'] = sid
            async with self.phase(case, 'startup'):
                await self.terminal(sid, row)
                await self.exec(sid, 'cd /opt/bench && sha256sum -c prepared.sha256', 30)
                await self.start_guest(sid)
            await self.checkpoint(sid, case, 'task_1')
            result = await self.task(sid, row, case, 1)
            anchor = row['anchor']
            midpoint = (anchor['controller'] + anchor['controller_before']) / 2
            arrival = result['completed_monotonic'] - anchor['guest'] + midpoint + self.c['cost']['idle_seconds']
            case['task_2_target_monotonic'] = arrival
            case['task_2_clock_uncertainty_s'] = (anchor['controller'] - anchor['controller_before']) / 2
            await self.checkpoint(sid, case, 'between_tasks')
            await self.collect(row, case, 'task1')
            ref = await self.pause(sid, row, case) if arm == 'paused' else None
            async with self.phase(case, 'idle_paused' if arm == 'paused' else 'idle_running'):
                await asyncio.sleep(max(0, arrival - time.monotonic()))
            case['task_2_arrival_delay_s'] = max(0, time.monotonic() - arrival)
            if arm == 'paused':
                sid = await self.wake(sid, ref, row, case)
            case['final_sandbox_id'] = sid
            await self.checkpoint(sid, case, 'task_2')
            await self.task(sid, row, case, 2)
            await self.checkpoint(sid, case, 'shutdown')
            final = {'case': arm + '-end', 'index': index, 'sandbox_id': sid, 'status': 'passed'}
            self.e.state['trials'].append(final)
            await self.collect(final, case, 'task2')
            async with self.phase(case, 'final_shutdown'):
                await self.cleanup_ids([sid])
                if not self.e.state['owned'][sid].get('deleted'):
                    raise RuntimeError('Final shutdown not confirmed')
            case['status'] = 'awaiting_verification'
        except BaseException as exc:
            case.update(status='failed', error=type(exc).__name__ + ': ' + str(exc))
            if row['status'] != 'passed':
                row.update(status='failed', error=case['error'])
            if sid and not self.e.state['owned'].get(sid, {}).get('deleted'):
                try:
                    await self.collect({**row, 'sandbox_id': sid}, case, 'failure')
                except Exception as collection:
                    case['collection_error'] = str(collection)
                await self.cleanup_ids([sid])
            if isinstance(exc, asyncio.CancelledError):
                raise
        finally:
            case['finished_at'] = now()
            self.e.save_trial(row)
            self.e.save()
            print(json.dumps({'provider': self.c['provider'], 'arm': arm,
                'index': index, 'status': case['status'], 'error': case.get('error')}), flush=True)

    async def verify_cases(self):
        for case in self.e.state['cost_cases']:
            for task in case['tasks']:
                if task['status'] == 'passed':
                    continue
                try:
                    folder = 'bench-evidence/' + task['task_id'] + '/'
                    found = []
                    for archive in case['archives']:
                        with zipfile.ZipFile(self.e.path / archive) as z:
                            if folder + 'result.json' not in z.namelist():
                                continue
                            assert z.testzip() is None
                            result = json.loads(z.read(folder + 'result.json'))
                            assert result == task['result']
                            assert result['task_id'] == task['task_id'] and result['status'] == 'passed'
                            assert result['before']['heading'] == task['previous_marker']
                            assert result['after']['heading'] == task['task_id']
                            assert result['after_source']['color'] == task['color']
                            diff = z.read(folder + 'source.diff').decode()
                            assert diff == result['diff'] and task['task_id'] in diff
                            for side in ('before', 'after'):
                                state = result[side]
                                assert state['greeting'] == 'Hello, ' + task['task_id'] + '-' + side + '!'
                                assert state['counter'] == 'Clicks: ' + str(state['counter_before'] + 1)
                                expected_color = result[side + '_source']['color'].lstrip('#')
                                rgb = tuple(int(expected_color[i:i + 2], 16) for i in (0, 2, 4))
                                assert state['color'] == 'rgb(%s, %s, %s)' % rgb
                                assert state['width'] == 1280 and state['height'] == 900
                                blob = z.read(folder + side + '.png')
                                recorded = result['screenshots'][side + '.png']
                                assert len(blob) == recorded['bytes']
                                assert hashlib.sha256(blob).hexdigest() == recorded['sha256']
                                with Image.open(io.BytesIO(blob)) as im:
                                    im.load()
                                    assert im.size == (1280, 900) and im.format == 'PNG'
                            found.append(archive)
                    assert found, 'No collected task evidence'
                    task.update(status='passed', verified_at=now(), verified_archives=found)
                except Exception as exc:
                    task.update(status='unverified', verification_error=type(exc).__name__ + ': ' + str(exc))
            case['completed_tasks'] = sum(t['status'] == 'passed' for t in case['tasks'])
            if case['status'] == 'awaiting_verification':
                case['status'] = 'passed' if case['completed_tasks'] == 2 else 'unverified'
            self.e.save()

    async def cleanup(self, confirm_delete=()):
        await Runner.cleanup(self, confirm_delete, cleanup_s3=False)

    def completion_status(self):
        s = self.e.state
        if (any(not v.get('deleted') for v in s['owned'].values())
            or any(not r.get('deleted') and r.get('cleanup_policy') != 'provider_expiry' for r in s['snapshots'])
            or s.get('reconciliation_error')
            or any(o['status'] == 'unconfirmed' and not o.get('reconciled_absent_at') for o in s['operations'])):
            return 'cleanup_pending'
        expected = 2 * (self.c['count'] - self.c['cost']['first_index'] + 1)
        return 'finished' if len(s['cost_cases']) == expected and all(c['status'] == 'passed' for c in s['cost_cases']) else 'interrupted'

    async def run_cost(self):
        self.e.state.update(status='running', cost_contract={'version': 4,
            'workload': 'browser-only', 'count': f"{self.c['count']} runs per strategy, two tasks per run",
            'idle': f"{self.c['cost']['idle_seconds']} seconds from task 1 final screenshot, including collection and pause",
            'verification': 'Collected browser state, source diff and decoded screenshots; no S3',
            'cost': 'All attributable attempts included; only verified tasks in denominator'})
        monitor = asyncio.create_task(self.observe_controller())
        try:
            await self.prepare_tools()
            self.e.state['measurement_started_at'] = now()
            self.e.save()
            for index in range(self.c['cost']['first_index'], self.c['count'] + 1):
                await self.admit(2)
                self.require_confirmed_operations()
                arms = ['paused', 'running'] if index % 2 else ['running', 'paused']
                await asyncio.gather(*(self.case(arm, index) for arm in arms))
                await self.verify_cases()
                if any(c['status'] != 'passed' for c in self.e.state['cost_cases'] if c['index'] == index):
                    raise RuntimeError('Run failed; remaining runs held for diagnosis')
        except BaseException as exc:
            self.e.state.update(status='interrupted', error=type(exc).__name__ + ': ' + str(exc))
            raise
        finally:
            self.e.state['measurement_finished_at'] = now()
            try:
                await self.verify_cases()
                await asyncio.shield(self.cleanup())
            finally:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
                self.e.state.update(status=self.completion_status(), finished_at=now(),
                    controller_observations=self.loop_observations)
                self.e.save()


async def execute(c, output, provider_class=None, runner_class=BrowserCostRunner):
    assert 's3' not in c
    c['run_id'] = uuid.uuid4().hex[:12]
    path = Path(output) / (c['provider'] + '-' + c['run_id'])
    e = Evidence(path, {'run_id': c['run_id'], 'created_at': now(), 'status': 'prepared',
        'config': c, 'controller_pid': os.getpid(), 'operations': [], 'owned': {},
        'snapshots': [], 'trials': [], 'cost_cases': [], 'cost_contract': {'version': 4},
        'controller_hashes': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in Path(__file__).parent.glob('*.py')},
        'source_hashes': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in assets().glob('*') if p.is_file()}})
    e.save()
    print('Evidence: ' + str(path), flush=True)
    p = (provider_class or PROVIDERS[c['provider']])(c)
    try:
        e.state['image_preparation'] = await p.prepare()
        await runner_class(c, p, e).run_cost()
    except BaseException as exc:
        e.state.setdefault('error', type(exc).__name__ + ': ' + str(exc))
        raise
    finally:
        await p.close()
        e.save()
        from .cost_pricing import report
        e.write(path / 'cost-summary.json', report(path))
    return str(path)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('config')
    parser.add_argument('output')
    args = parser.parse_args()
    asyncio.run(execute(json.loads(Path(args.config).read_text()), args.output))
