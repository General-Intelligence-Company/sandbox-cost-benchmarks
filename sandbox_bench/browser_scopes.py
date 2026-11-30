"""Reuse the cost experiment's isolated app/project billing boundaries."""

import asyncio
from datetime import timedelta
import os

from .providers import Modal, Provider, Vercel
from .browser_experiment import BrowserCostRunner


class IsolatedModal(Modal):
    async def prepare(self):
        self.scopes = {}
        for scope in ('preparation', 'paused', 'running'):
            provider = Modal(self.config)
            provider.app = await self.modal.App.lookup.aio(
                self.config['modal_app'] + '-' + scope, create_if_missing=True)
            self.scopes[scope] = provider
        self.app = self.scopes['preparation'].app
        return {'timed': False, 'billing_scopes': {
            key: {'app_id': value.app.app_id, 'app_name': value.app.name}
            for key, value in self.scopes.items()}}

    async def create(self, name, ref=None):
        prefix = 'sb-' + self.config['run_id'] + '-'
        assert name.startswith(prefix)
        scope = {'tools': 'preparation', 'p': 'paused', 'w': 'paused', 'r': 'running'}[
            name[len(prefix):].split('-')[0]]
        provider = self.scopes[scope]
        sid = await provider.create(name, ref)
        self.handles[sid] = provider.handles[sid]
        return sid

    async def inventory(self):
        return [row for p in self.scopes.values() for row in await p.inventory()]


class ProjectVercel(Vercel):
    def __init__(self, config, project_id):
        Provider.__init__(self, config)
        from vercel.sandbox import SandboxClient, SandboxCredentials, SandboxServiceOptions
        async def credentials():
            return SandboxCredentials(token=os.environ['VERCEL_TOKEN'],
                team_id=os.environ['VERCEL_TEAM_ID'], project_id=project_id)
        self.client = SandboxClient.create(options=SandboxServiceOptions(
            credentials_factory=credentials, request_timeout=timedelta(seconds=180)))


class IsolatedVercel(Provider):
    release_snapshot_source = False
    resume_memory = False

    def __init__(self, config):
        super().__init__(config)
        self.scopes = {scope: ProjectVercel(config, info['id'])
            for scope, info in config['billing_scopes'].items()}
        self.routes = {}

    async def prepare(self):
        return {'timed': False, 'billing_scopes': self.config['billing_scopes']}

    async def create(self, name, ref=None):
        prefix = 'sb-' + self.config['run_id'] + '-'
        assert name.startswith(prefix)
        scope = {'p': 'paused', 'w': 'paused', 'r': 'running'}[name[len(prefix):].split('-')[0]]
        sid = await self.scopes[scope].create(name, ref or self.config['prepared_refs'][scope])
        self.routes[sid] = scope
        return sid

    async def exec(self, sid, command, timeout=180):
        return await self.scopes[self.routes[sid]].exec(sid, command, timeout)

    async def inventory(self):
        found = []
        for scope, provider in self.scopes.items():
            entries = await provider.inventory()
            for entry in entries:
                self.routes[entry['id']] = scope
            found.extend(entries)
        return found

    async def absent(self, sid):
        return await self.scopes[self.routes[sid]].absent(sid)

    async def delete(self, sid):
        return await self.scopes[self.routes[sid]].delete(sid)

    async def pause(self, sid):
        scope = self.routes[sid]
        result = await self.scopes[scope].pause(sid)
        result['snapshot']['billing_scope'] = scope
        return result

    async def resume(self, sid):
        return await self.scopes[self.routes[sid]].resume(sid)

    async def delete_snapshot(self, ref):
        return await self.scopes[ref['billing_scope']].delete_snapshot(ref)

    async def snapshot_absent(self, ref):
        return await self.scopes[ref['billing_scope']].snapshot_absent(ref)

    async def close(self):
        await asyncio.gather(*(p.close() for p in self.scopes.values()))


class SharedPreparedRunner(BrowserCostRunner):
    async def prepare_tools(self):
        # Preparation ledgers own these references until every consumer ends.
        # Each measured run owns only its cases and their saved state.
        self.e.state['prepared_tools'] = self.c['external_prepared_tools']
        refs = self.c.get('prepared_refs') or {'shared': self.c['external_prepared_tools']['reference']}
        for scope, ref in refs.items():
            p = self.p.scopes[scope] if self.c['provider'] == 'vercel' else self.p
            if await p.snapshot_absent(ref):
                raise RuntimeError('Prepared image absent: ' + ref['id'])
        self.e.save()
