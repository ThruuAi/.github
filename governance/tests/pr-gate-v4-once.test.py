#!/usr/bin/env python3
"""Tests for `shard-build: once` in .github/workflows/dotnet-pr-v4.yml (ThruuAi/omni237#7169).

By default every shard restores and builds its own test project (5 to 9 minutes each, 17 of them on a promotion). With
`shard-build: once` one `build` job compiles the plan's test projects, and each shard downloads that output and runs it.

What is pinned:

  * compatibility: `shard-build` defaults to `per-shard`; the token shard and the tokenless shard of #7107 keep their jobs and only
    stop when the caller asks for `once`; a caller that does not pass the input is judged by the verdict as before;
  * the secret: `build` names it in ONE step (its Restore, like the lane's) and `shard-once` never mentions it, so no shard holds
    the package token; `once` is refused unless `shard-restore` is `artifact`;
  * the artifact: named per RUN with `overwrite`, so a single-shard "Re-run failed jobs" still finds it and "Re-run all jobs"
    replaces it; `shard-once` downloads exactly that name;
  * drift: `build` is the shard job up to the restore, `shard-once` is `shard-feed` up to its restore, and the feed steps are the
    same text as `shard-feed`'s;
  * RUN, the pack then the unpack across two scratch workspaces at DIFFERENT paths (the point of the change): the host manifests
    the build wrote name the build's paths, the shard rewrites them to its own, and every content root they name exists. An archive
    that does not match the build job's digest, or holds a path outside `bin/Release` and `obj`, an absolute or `..` path, a
    symlink or a hard link out, extracts nothing; a content root that is missing is a red step by name;
  * RUN, the shard's test step runs the one built assembly with the same flags as the other shards, and a filter that selects
    nothing, no assembly or two of them are red;
  * RUN, the verdict over both build modes: the selected job set must be green and the other jobs skipped.

    python3 governance/tests/pr-gate-v4-once.test.py

PR_GATE_V4_WORKFLOW overrides the workflow path (the mutation runner uses it). Needs PyYAML, bash, tar and python3.
"""
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT = os.path.join(HERE, '..', '..', '.github', 'workflows', 'dotnet-pr-v4.yml')
WORKFLOW = os.environ.get('PR_GATE_V4_WORKFLOW', DEFAULT)

VERDICT = 'Verdict (the lane, and on a test, main or uat pull request the plan and every shard)'
MODE_CHECK = 'Check the shard restore mode'
PLAN = 'Shard matrix'
CHECK_PROJECTS = 'Check the projects to build'
RESTORE = 'Restore'
BUILD = 'Build (Release)'
PACK = 'Pack the test output'
UPLOAD = 'Hand the test output to the shards'
RECEIVE = 'Receive the test output'
UNPACK = 'Unpack the test output'
TEST = 'Test (${{ matrix.shard.label }})'
TOKEN_NAME = 'GH_PACKAGES_TOKEN'
TWO = '[["self-hosted","Linux","X64","pr-heavy"],["self-hosted","ARM64","Linux","ci-ephemeral"]]'


def text():
    with open(WORKFLOW, encoding='utf-8') as handle:
        return handle.read()


def load():
    return yaml.safe_load(text())


def job_text(name):
    lines = text().splitlines()
    start = lines.index(f'  {name}:')
    out = []
    for line in lines[start + 1:]:
        if re.match(r'^  [A-Za-z0-9_-]+:\s*$', line):
            break
        if not line.lstrip().startswith('#'):
            out.append(line)
    return '\n'.join(out)


def bash(script, env, cwd, timeout=120):
    full = {'PATH': env.pop('PATH', os.environ.get('PATH', '/usr/bin:/bin')), 'HOME': cwd}
    full.update(env)
    return subprocess.run(['bash', '-c', script], env=full, cwd=cwd, capture_output=True, text=True, timeout=timeout)


def write(path, content, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as handle:
        handle.write(content)
    if mode:
        os.chmod(path, mode)


def read(path):
    with open(path) as handle:
        return handle.read()


class Shape(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = load()
        cls.jobs = cls.doc['jobs']
        cls.on = cls.doc.get('on', cls.doc.get(True))['workflow_call']

    def step(self, job, name):
        found = [s for s in self.jobs[job]['steps'] if s.get('name') == name]
        self.assertEqual(len(found), 1, f'{job}: step {name!r} found {len(found)} times')
        return found[0]

    def names(self, job):
        return [s['name'] for s in self.jobs[job]['steps']]

    def test_existing_callers_are_unaffected(self):
        spec = self.on['inputs']['shard-build']
        self.assertEqual((spec['type'], spec['required'], spec['default']), ('string', False, 'per-shard'))
        self.assertEqual(self.on['inputs']['shard-restore']['default'], 'token')
        self.assertEqual(list(self.on['secrets']), [TOKEN_NAME])

    def test_the_per_shard_jobs_stop_when_the_caller_asks_for_once(self):
        # the token shard needs `token` and `once` needs `artifact`, so it cannot run beside the build
        self.assertEqual(self.jobs['shard']['if'], "${{ needs.plan.result == 'success' && inputs.shard-restore == 'token' }}")
        self.assertIn("inputs.shard-build == 'per-shard'", self.jobs['shard-feed']['if'])
        self.assertIn("inputs.shard-restore == 'artifact'", self.jobs['shard-feed']['if'])

    def test_the_build_job_runs_on_the_trusted_pool_after_the_plan_and_only_for_once(self):
        build = self.jobs['build']
        self.assertEqual(build['runs-on'], '${{ fromJSON(inputs.runner-heavy) }}')
        self.assertEqual(build['needs'], 'plan')
        for needle in ('!cancelled()', "needs.plan.result == 'success'", "inputs.shard-build == 'once'"):
            self.assertIn(needle, build['if'])
        self.assertEqual(build['permissions'], {'contents': 'read'})
        self.assertEqual(sorted(build['outputs']), ['nuget', 'sha256', 'workspace', 'workspace-real'])
        for name, value in build['outputs'].items():
            self.assertTrue(value.startswith('${{ steps.pack.outputs.'), name)
        self.assertEqual(build['steps'][0]['name'], 'Refuse a GitHub-hosted runner')

    def test_the_build_job_holds_the_token_in_one_step(self):
        holders = [s['name'] for s in self.jobs['build']['steps'] if TOKEN_NAME in json.dumps(s) or 'secrets.' in json.dumps(s)]
        self.assertEqual(holders, [RESTORE])
        self.assertEqual(self.step('build', RESTORE)['env'][TOKEN_NAME], '${{ secrets.GH_PACKAGES_TOKEN }}')

    def test_no_shard_job_names_a_secret(self):
        body = job_text('shard-once')
        for needle in ('secrets', TOKEN_NAME, 'GH_PACKAGES'):
            self.assertNotIn(needle, body)

    def test_the_once_shard_needs_the_plan_the_feed_and_the_build(self):
        sh = self.jobs['shard-once']
        self.assertEqual(sh['needs'], ['plan', 'feed', 'build'])
        for needle in ('!cancelled()', "needs.plan.result == 'success'", "needs.feed.result == 'success'", "needs.build.result == 'success'",
                       "inputs.shard-build == 'once'"):
            self.assertIn(needle, sh['if'])
        self.assertIs(sh['strategy']['fail-fast'], False)
        self.assertEqual(sh['runs-on'], '${{ fromJSON(matrix.shard.runner) }}')
        self.assertEqual(sh['timeout-minutes'], '${{ inputs.shard-timeout-minutes }}')
        self.assertEqual(sh['permissions'], {'contents': 'read'})
        self.assertEqual(sh['steps'][0]['name'], 'Refuse a GitHub-hosted runner')

    def test_the_artifact_is_named_per_run_and_replaced_not_refused(self):
        up = self.step('build', UPLOAD)
        name = 'test-output-${{ github.run_id }}'
        self.assertEqual(up['with']['name'], name)
        self.assertNotIn('run_attempt', up['with']['name'])
        self.assertIs(up['with']['overwrite'], True)
        self.assertEqual(up['with']['if-no-files-found'], 'error')
        self.assertEqual(up['with']['compression-level'], 0)
        self.assertEqual(up['with']['path'], '${{ runner.temp }}/test-output')
        down = self.step('shard-once', RECEIVE)
        self.assertEqual(down['with']['name'], name)
        self.assertTrue(down['uses'].startswith('actions/download-artifact@'))
        self.assertTrue(up['uses'].startswith('actions/upload-artifact@'))

    def test_the_build_is_the_shard_job_up_to_the_restore(self):
        shard, build = self.jobs['shard'], self.jobs['build']
        upto = ['Refuse a GitHub-hosted runner', 'Use job-owned NuGet locations', 'Fail unless the NuGet locations are job-owned',
                'Checkout (the pull request merged into its base)', 'Pinned .NET SDK (the version global.json names, same install path on every runner)',
                '.NET SDK from the image (must satisfy global.json)', 'Setup .NET (SDK from global.json, NuGet cache)',
                'NuGet packages (restore from the dev cache)', 'Compiled output (restore obj/ from dev)', 'Normalise file times against the cached tree']
        a = [s for s in shard['steps'] if s['name'] in upto]
        b = [s for s in build['steps'] if s['name'] in upto]
        self.assertEqual([s['name'] for s in a], upto)
        self.assertEqual(a, b, 'a prologue step of the build job differs from the shard job')
        self.assertEqual(self.names('build')[:len(upto)], upto)
        self.assertEqual(build['env'], shard['env'])

    def test_the_once_shard_is_the_tokenless_shard_up_to_and_including_its_restore(self):
        sf, once = self.jobs['shard-feed'], self.jobs['shard-once']
        feed_names = self.names('shard-feed')
        stop = feed_names.index('Restore (verified feed only)')
        upto = feed_names[:stop + 1]
        skipped = {'Compiled output (restore obj/ from dev)', 'Normalise file times against the cached tree'}
        want = [s for s in sf['steps'][:stop + 1] if s['name'] not in skipped]

        def renamed(step):
            return json.loads(json.dumps(step).replace('FAIL shard-feed', 'FAIL shard-once'))
        got = once['steps'][:len(want)]
        self.assertEqual([s['name'] for s in got], [s['name'] for s in want])
        self.assertEqual([renamed(s) for s in want], got, 'a step of the once shard differs from the tokenless shard')
        for key in ('env', 'permissions', 'timeout-minutes', 'runs-on', 'strategy'):
            self.assertEqual(sf[key], once[key], key)
        self.assertEqual(upto[0], 'Refuse a GitHub-hosted runner')

    def test_the_once_shard_compiles_nothing(self):
        body = job_text('shard-once')
        self.assertNotIn('dotnet build', body)
        self.assertNotIn('--no-build', body)
        restores = [s['name'] for s in self.jobs['shard-once']['steps'] if 'dotnet restore' in s.get('run', '')]
        self.assertEqual(restores, ['Restore (verified feed only)'])

    def test_the_unpack_comes_after_the_restore_and_before_the_tests(self):
        names = self.names('shard-once')
        self.assertLess(names.index('Restore (verified feed only)'), names.index(RECEIVE))
        self.assertLess(names.index(RECEIVE), names.index(UNPACK))
        self.assertLess(names.index(UNPACK), names.index(TEST))

    def test_the_unpack_gets_the_digest_and_the_build_paths_from_the_build_job_outputs(self):
        env = self.step('shard-once', UNPACK)['env']
        self.assertEqual(env, {'SHA256': '${{ needs.build.outputs.sha256 }}', 'BUILD_WS': '${{ needs.build.outputs.workspace }}',
                               'BUILD_WS_REAL': '${{ needs.build.outputs.workspace-real }}', 'BUILD_NUGET': '${{ needs.build.outputs.nuget }}'})

    def test_the_verdict_needs_every_job(self):
        self.assertEqual(sorted(self.jobs['ci']['needs']), ['build', 'feed', 'lane', 'plan', 'shard', 'shard-feed', 'shard-once'])
        self.assertEqual(self.jobs['ci']['if'], '${{ always() }}')

    def test_the_hang_guard_and_the_empty_filter_check_are_the_other_shards(self):
        run = self.step('shard-once', TEST)['run']
        self.assertIn('--blame-hang --blame-hang-timeout "$HANG" --blame-hang-dump-type mini', run)
        self.assertIn('selected no tests', run)


class Scratch(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix='pr-gate-v4-once-'))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.jobs = load()['jobs']

    def script(self, job, name):
        return [s for s in self.jobs[job]['steps'] if s.get('name') == name][0]['run']

    def run_in(self, job, name, work, temp, **env):
        os.makedirs(work, exist_ok=True)
        os.makedirs(temp, exist_ok=True)
        base = {'RUNNER_TEMP': temp, 'GITHUB_WORKSPACE': work, 'GITHUB_OUTPUT': os.path.join(temp, 'out')}
        return bash(self.script(job, name), {**base, **env}, work)

    @staticmethod
    def outputs(temp):
        path = os.path.join(temp, 'out')
        return dict(line.split('=', 1) for line in read(path).splitlines()) if os.path.exists(path) else {}


class Plan(Scratch):
    def check(self, mode, build):
        return self.run_in('plan', MODE_CHECK, self.root, os.path.join(self.root, 't'), MODE=mode, BUILD=build, TOOLS='infra/ci', DOWNLOAD='dl.sh', REBIND='rb.sh', DATA='x.json')

    def test_per_shard_runs_with_either_restore_mode(self):
        for mode in ('token', 'artifact'):
            self.assertEqual(self.check(mode, 'per-shard').returncode, 0)

    def test_once_runs_only_with_the_artifact_restore_mode(self):
        done = self.check('artifact', 'once')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        done = self.check('token', 'once')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("once needs shard-restore 'artifact'", done.stdout)

    def test_any_other_build_mode_is_red_by_name(self):
        for build in ('', 'Once', 'once ', 'one', 'cache', 'true'):
            with self.subTest(build=build):
                done = self.check('artifact', build)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("must be 'per-shard' or 'once'", done.stdout)

    def test_the_plan_publishes_the_distinct_projects_in_plan_order(self):
        shards = [{'label': 'A', 'project': 'src/T/Integration.csproj', 'filter': 'x'}, {'label': 'B', 'project': 'src/T/E2E.csproj', 'filter': 'y'},
                  {'label': 'C', 'project': 'src/T/Integration.csproj', 'filter': 'z'}, {'label': 'D', 'project': 'src/T/E2E.csproj', 'filter': ''}]
        temp = os.path.join(self.root, 't')
        done = self.run_in('plan', PLAN, self.root, temp, BASE='test', COMMAND_TEST=f"printf '%s' '{json.dumps(shards)}'", COMMAND_UAT='', SHARD_RUNNERS=TWO, MAX_SHARDS='0')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        out = self.outputs(temp)
        self.assertEqual(out['projects'], 'src/T/Integration.csproj src/T/E2E.csproj')
        self.assertEqual(out['count'], '4')


class Build(Scratch):
    def check(self, projects, incremental='true', files=()):
        work = os.path.join(self.root, 'ws')
        for f in files:
            write(os.path.join(work, f), '<Project/>')
        return self.run_in('build', CHECK_PROJECTS, work, os.path.join(self.root, 't'), PROJECTS=projects, INCREMENTAL=incremental)

    def test_plain_project_paths_that_exist_pass(self):
        done = self.check('src/Tests/A/A.csproj src/Tests/B/B.csproj', files=['src/Tests/A/A.csproj', 'src/Tests/B/B.csproj'])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_anything_else_is_red_before_the_token_step(self):
        for projects in ('', '../x/A.csproj', '/etc/A.csproj', 'src/A.csproj;id', 'src/$(id).csproj', 'src/a b.csproj', 'src//A.csproj', 'src/./A.csproj',
                         'src/A.sln', 'src/A.csproj.bak', '-p:X=1.csproj', 'src/missing.csproj'):
            with self.subTest(projects=projects):
                done = self.check(projects, files=['src/A.sln', 'src/A.csproj.bak'])
                self.assertNotEqual(done.returncode, 0, done.stdout)

    def test_a_path_that_names_an_existing_project_through_dot_segments_is_red(self):
        # the file exists, so only the segment check can refuse it
        for projects in ('src/../src/A/A.csproj', 'src//A/A.csproj', 'src/./A/A.csproj'):
            with self.subTest(projects=projects):
                done = self.check(projects, files=['src/A/A.csproj'])
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("empty, '.' or '..' segment", done.stdout)

    def test_a_symlinked_project_is_red(self):
        work = os.path.join(self.root, 'ws')
        os.makedirs(os.path.join(work, 'src'))
        os.symlink('/etc/hosts', os.path.join(work, 'src/L.csproj'))
        done = self.run_in('build', CHECK_PROJECTS, work, os.path.join(self.root, 't'), PROJECTS='src/L.csproj', INCREMENTAL='true')
        self.assertNotEqual(done.returncode, 0)

    def test_a_non_incremental_caller_builds_the_solution_and_names_no_project(self):
        self.assertEqual(self.check('', incremental='false').returncode, 0)

    def fake_dotnet(self):
        bindir = os.path.join(self.root, 'bin')
        record = os.path.join(self.root, 'record')
        write(os.path.join(bindir, 'dotnet'), '#!/usr/bin/env bash\necho "args=$* token=${GH_PACKAGES_TOKEN:-unset}" >> "$RECORD"\n', 0o755)
        return bindir, record

    def test_restore_and_build_take_every_project_once_and_the_token_reaches_the_restore_only(self):
        bindir, record = self.fake_dotnet()
        env = dict(PATH=bindir + ':' + os.environ.get('PATH', '/usr/bin:/bin'), RECORD=record, SOLUTION='s.sln', MSBUILD_ARGS='-p:A=1', INCREMENTAL='true',
                   PROJECTS='src/T/I.csproj src/T/E.csproj')
        work, temp = os.path.join(self.root, 'ws'), os.path.join(self.root, 't')
        done = self.run_in('build', RESTORE, work, temp, GH_PACKAGES_TOKEN='tok-1', **env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        done = self.run_in('build', BUILD, work, temp, **env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        lines = read(record).splitlines()
        self.assertEqual(lines[0], 'args=restore src/T/I.csproj --nologo -v q -p:A=1 token=tok-1')
        self.assertEqual(lines[1], 'args=restore src/T/E.csproj --nologo -v q -p:A=1 token=tok-1')
        self.assertTrue(lines[2].startswith('args=build src/T/I.csproj -c Release --no-restore --nologo -v q -p:EnforceCodeStyleInBuild=false -m:2 '), lines[2])
        self.assertTrue(lines[3].startswith('args=build src/T/E.csproj -c Release --no-restore'), lines[3])
        self.assertTrue(all(line.endswith('token=unset') for line in lines[2:]), 'the build steps must not see the token')
        self.assertTrue(lines[2].endswith('-p:A=1 token=unset'))

    def test_a_non_incremental_caller_restores_and_builds_the_solution(self):
        bindir, record = self.fake_dotnet()
        env = dict(PATH=bindir + ':' + os.environ.get('PATH', '/usr/bin:/bin'), RECORD=record, SOLUTION='s.sln', MSBUILD_ARGS='', INCREMENTAL='false', PROJECTS='')
        work, temp = os.path.join(self.root, 'ws'), os.path.join(self.root, 't')
        self.assertEqual(self.run_in('build', RESTORE, work, temp, GH_PACKAGES_TOKEN='t', **env).returncode, 0)
        self.assertEqual(self.run_in('build', BUILD, work, temp, **env).returncode, 0)
        lines = read(record).splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith('args=restore s.sln'))
        self.assertTrue(lines[1].startswith('args=build s.sln -c Release'))
        self.assertNotIn('-m:2', lines[1])


class Relocation(Scratch):
    """The build workspace and the shard workspace are different directories, as on two runners."""
    PROJECT = 'src/Tests/E2E/E2E.csproj'

    def make_build(self, link=True):
        """A build workspace: two test bin dirs, a host manifest that names the build's paths, an obj content root."""
        self.bws = os.path.join(self.root, 'runner-1', '_work', 'repo', 'repo')
        self.btemp = os.path.join(self.root, 'runner-1', '_work', '_temp')
        self.bnuget = os.path.join(self.btemp, 'nuget-packages')
        ws, nuget = self.bws, self.bnuget
        sdk = os.path.join(nuget, 'sm360.sdk', '1.0.0', 'staticwebassets')
        os.makedirs(sdk)
        write(os.path.join(sdk, 'app.css'), 'body{}')
        for proj in ('src/Tests/E2E', 'src/Tests/Unit'):
            for part in ('wwwroot', ''):
                os.makedirs(os.path.join(ws, 'src/Host/Api', part), exist_ok=True)
            os.makedirs(os.path.join(ws, 'src/Host/Api/obj/Release/net10.0/scopedcss/bundle'), exist_ok=True)
            write(os.path.join(ws, 'src/Host/Api/obj/Release/net10.0/scopedcss/bundle/Api.styles.css'), '.a{}')
            write(os.path.join(ws, 'src/Host/Api/obj/Release/net10.0/other.cache'), 'not carried')
            write(os.path.join(ws, 'src/Host/Api/Api.csproj'), '<Project/>')
            out = os.path.join(ws, proj, 'bin/Release/net10.0')
            name = os.path.basename(proj)
            write(os.path.join(out, f'{name}.dll'), f'dll {name}')
            write(os.path.join(out, 'shared.dll'), 'a shared copy-local file')
            write(os.path.join(out, 'MvcTestingAppManifest.json'), json.dumps({'Api, Version=1.0.0.0': os.path.join(ws, 'src/Host/Api')}, indent=2).replace('/', '\\/'))
            write(os.path.join(out, 'Api.staticwebassets.runtime.json'), json.dumps({
                'ContentRoots': [os.path.join(ws, 'src/Host/Api/obj/Release/net10.0/scopedcss/bundle/'), sdk + '/', os.path.join(ws, 'src/Host/Api/wwwroot/')],
                'Root': {'Children': {'_content': {'Children': None, 'Asset': {'ContentRootIndex': 1, 'SubPath': 'app.css'}}}}}))
        if link:
            os.remove(os.path.join(ws, 'src/Tests/Unit/bin/Release/net10.0/shared.dll'))
            os.link(os.path.join(ws, 'src/Tests/E2E/bin/Release/net10.0/shared.dll'), os.path.join(ws, 'src/Tests/Unit/bin/Release/net10.0/shared.dll'))
        write(os.path.join(ws, 'src/Tests/E2E/Source.cs'), 'class X {}')
        write(os.path.join(ws, 'src/Tests/E2E/obj/project.assets.json'), '{}')
        write(os.path.join(ws, '.git/config'), '[core]')
        os.makedirs(os.path.join(ws, 'src/Tests/E2E/bin/Debug'), exist_ok=True)
        write(os.path.join(ws, 'src/Tests/E2E/bin/Debug/debug.dll'), 'a debug build')
        return ws

    def pack(self):
        done = self.run_in('build', PACK, self.bws, self.btemp, NUGET_PACKAGES=self.bnuget)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return self.outputs(self.btemp)

    def make_shard(self, with_packages=True, with_sources=True):
        self.sws = os.path.join(self.root, 'runner-2', 'actions', '_work', 'repo', 'repo')
        self.stemp = os.path.join(self.root, 'runner-2', 'actions', '_work', '_temp')
        self.snuget = os.path.join(self.stemp, 'nuget-packages')
        os.makedirs(self.sws)
        if with_sources:
            os.makedirs(os.path.join(self.sws, 'src/Host/Api/wwwroot'))
            write(os.path.join(self.sws, 'src/Host/Api/Api.csproj'), '<Project/>')
        if with_packages:
            write(os.path.join(self.snuget, 'sm360.sdk/1.0.0/staticwebassets/app.css'), 'body{}')
        os.makedirs(self.snuget, exist_ok=True)
        # the artifact the shard downloaded
        shutil.copytree(os.path.join(self.btemp, 'test-output'), os.path.join(self.stemp, 'test-output'))

    def unpack(self, out, **over):
        env = dict(SHA256=out['sha256'], BUILD_WS=out['workspace'], BUILD_WS_REAL=out['workspace-real'], BUILD_NUGET=out['nuget'], NUGET_PACKAGES=self.snuget)
        env.update(over)
        return self.run_in('shard-once', UNPACK, self.sws, self.stemp, **env)

    def members(self):
        with tarfile.open(os.path.join(self.btemp, 'test-output', 'testbin.tar.gz'), 'r:gz') as tar:
            return sorted(m.name for m in tar.getmembers() if m.isfile())

    # --- the pack ---------------------------------------------------------------------------------------------------------------
    def test_the_pack_carries_the_release_outputs_and_the_obj_content_roots_and_nothing_else(self):
        self.make_build()
        out = self.pack()
        names = self.members()
        self.assertIn('src/Tests/E2E/bin/Release/net10.0/E2E.dll', names)
        self.assertIn('src/Tests/Unit/bin/Release/net10.0/Unit.dll', names)
        self.assertIn('src/Host/Api/obj/Release/net10.0/scopedcss/bundle/Api.styles.css', names)
        for name in names:
            self.assertRegex(name, r'(^|/)(bin/Release|obj)/', name)
        self.assertNotIn('src/Host/Api/obj/Release/net10.0/other.cache', names, 'only the content roots the manifests name')
        self.assertFalse([n for n in names if n.endswith('.cs') or n.endswith('debug.dll') or n.startswith('.git') or n.endswith('project.assets.json')])
        info = json.loads(read(os.path.join(self.btemp, 'test-output', 'build-info.json')))
        self.assertEqual(info['sha256'], out['sha256'])
        with open(os.path.join(self.btemp, 'test-output', 'testbin.tar.gz'), 'rb') as handle:
            self.assertEqual(hashlib.sha256(handle.read()).hexdigest(), out['sha256'])
        self.assertEqual((out['workspace'], out['nuget']), (self.bws, self.bnuget))
        self.assertEqual(sorted(os.listdir(os.path.join(self.btemp, 'test-output'))), ['build-info.json', 'testbin.tar.gz'])

    @unittest.skipIf(os.geteuid() == 0, 'root reads a mode 000 file')
    def test_a_tar_that_fails_is_a_red_pack_not_a_short_archive(self):
        self.make_build()
        unreadable = os.path.join(self.bws, 'src/Tests/E2E/bin/Release/net10.0/unreadable.dll')
        write(unreadable, 'x')
        os.chmod(unreadable, 0o000)
        self.addCleanup(os.chmod, unreadable, 0o600)
        done = self.run_in('build', PACK, self.bws, self.btemp, NUGET_PACKAGES=self.bnuget)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn('tar failed', done.stdout + done.stderr)

    def test_a_build_that_left_no_release_output_is_red(self):
        ws = os.path.join(self.root, 'ws')
        write(os.path.join(ws, 'src/A/A.cs'), 'x')
        temp = os.path.join(self.root, 't')
        done = self.run_in('build', PACK, ws, temp, NUGET_PACKAGES=os.path.join(temp, 'n'))
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('no bin/Release directory', done.stdout + done.stderr)

    # --- the unpack, across two workspaces at different paths ----------------------------------------------------------------------
    def test_a_shard_at_another_path_gets_a_manifest_that_names_its_own_paths(self):
        self.make_build()
        out = self.pack()
        self.make_shard()
        done = self.unpack(out)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        for proj in ('E2E', 'Unit'):
            base = os.path.join(self.sws, 'src/Tests', proj, 'bin/Release/net10.0')
            self.assertEqual(read(os.path.join(base, f'{proj}.dll')), f'dll {proj}')
            manifest = json.loads(read(os.path.join(base, 'MvcTestingAppManifest.json')))
            self.assertEqual(list(manifest.values()), [os.path.join(self.sws, 'src/Host/Api')])
            roots = json.loads(read(os.path.join(base, 'Api.staticwebassets.runtime.json')))['ContentRoots']
            self.assertEqual(roots, [os.path.join(self.sws, 'src/Host/Api/obj/Release/net10.0/scopedcss/bundle/'), os.path.join(self.snuget, 'sm360.sdk/1.0.0/staticwebassets/') ,
                                     os.path.join(self.sws, 'src/Host/Api/wwwroot/')])
            for root in roots:
                self.assertTrue(os.path.isdir(root), root)
            self.assertNotIn('runner-1', read(os.path.join(base, 'MvcTestingAppManifest.json')))
            self.assertNotIn('runner-1', read(os.path.join(base, 'Api.staticwebassets.runtime.json')))
            self.assertEqual(json.loads(read(os.path.join(base, 'Api.staticwebassets.runtime.json')))['Root']['Children']['_content']['Asset'], {'ContentRootIndex': 1, 'SubPath': 'app.css'})

    def test_a_hard_link_the_build_made_is_still_one_file_after_the_unpack(self):
        self.make_build(link=True)
        out = self.pack()
        self.make_shard()
        self.assertEqual(self.unpack(out).returncode, 0)
        a = os.path.join(self.sws, 'src/Tests/E2E/bin/Release/net10.0/shared.dll')
        b = os.path.join(self.sws, 'src/Tests/Unit/bin/Release/net10.0/shared.dll')
        self.assertEqual(read(a), 'a shared copy-local file')
        self.assertEqual(read(b), 'a shared copy-local file')

    def test_the_same_path_needs_no_rewrite_and_still_passes(self):
        self.make_build()
        out = self.pack()
        # a shard whose workspace IS the build's (a re-run on the same runner)
        self.sws, self.stemp, self.snuget = self.bws, self.btemp, self.bnuget
        shutil.rmtree(os.path.join(self.btemp, 'test-output', 'x'), ignore_errors=True)
        done = self.run_in('shard-once', UNPACK, self.sws, self.stemp, SHA256=out['sha256'], BUILD_WS=out['workspace'], BUILD_WS_REAL=out['workspace-real'], BUILD_NUGET=out['nuget'], NUGET_PACKAGES=self.snuget)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_missing_nuget_content_root_is_red_by_name(self):
        self.make_build()
        out = self.pack()
        self.make_shard(with_packages=False)
        done = self.unpack(out)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('content roots that do not exist here', done.stdout)
        self.assertIn(os.path.join(self.snuget, 'sm360.sdk/1.0.0/staticwebassets/'), done.stdout)

    def test_a_missing_source_content_root_is_red_by_name(self):
        self.make_build()
        out = self.pack()
        self.make_shard(with_sources=False)
        done = self.unpack(out)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn(os.path.join(self.sws, 'src/Host/Api'), done.stdout)

    def test_without_the_rewrite_the_build_paths_would_survive(self):
        # the proof that the rewrite is what moves them: extract with the digest check only
        self.make_build()
        out = self.pack()
        self.make_shard()
        with tarfile.open(os.path.join(self.stemp, 'test-output', 'testbin.tar.gz'), 'r:gz') as tar:
            tar.extractall(self.sws, filter='data')
        manifest = read(os.path.join(self.sws, 'src/Tests/E2E/bin/Release/net10.0/MvcTestingAppManifest.json'))
        self.assertIn('runner-1', manifest)
        self.assertEqual(out['workspace'], self.bws)

    def test_an_archive_that_is_not_the_one_the_build_job_published_extracts_nothing(self):
        self.make_build()
        out = self.pack()
        self.make_shard()
        for sha, said in (('0' * 64, 'the build job published'), ('', 'published no SHA-256'), ('not-a-digest', 'published no SHA-256'),
                          (out['sha256'].upper(), 'published no SHA-256'), (out['sha256'][:-1], 'published no SHA-256')):
            with self.subTest(sha=sha):
                done = self.unpack(out, SHA256=sha)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(said, done.stdout)
                self.assertFalse(os.path.exists(os.path.join(self.sws, 'src/Tests')), 'nothing may be extracted')

    def test_a_tampered_archive_with_the_right_digest_for_itself_is_still_checked_member_by_member(self):
        self.make_build()
        out = self.pack()
        self.make_shard()
        archive = os.path.join(self.stemp, 'test-output', 'testbin.tar.gz')

        def evil(add):
            buffer = io.BytesIO()
            with tarfile.open(archive, 'r:gz') as src, tarfile.open(fileobj=buffer, mode='w:gz') as dst:
                for m in src.getmembers():
                    dst.addfile(m, src.extractfile(m) if m.isfile() else None)
                add(dst)
            data = buffer.getvalue()
            with open(archive, 'wb') as handle:
                handle.write(data)
            return hashlib.sha256(data).hexdigest()

        def file(name, link=None, kind=tarfile.REGTYPE):
            def add(tar):
                info = tarfile.TarInfo(name)
                info.type = kind
                if link:
                    info.linkname = link
                payload = b'x' if kind == tarfile.REGTYPE else None
                info.size = 1 if payload else 0
                tar.addfile(info, io.BytesIO(payload) if payload else None)
            return add

        with open(archive, 'rb') as handle:
            original = handle.read()
        cases = {
            'a source file': file('src/Tests/E2E/Evil.cs'),
            'a path with ..': file('src/Tests/E2E/bin/Release/../../Evil.cs'),
            'an absolute path': file(os.path.join(self.root, 'outside', 'bin/Release/x')),
            'a symlink': file('src/Tests/E2E/bin/Release/link', link='/etc/passwd', kind=tarfile.SYMTYPE),
            'a hard link out': file('src/Tests/E2E/bin/Release/hard', link='../../../../../etc/passwd', kind=tarfile.LNKTYPE),
            'a hard link to a source file': file('src/Tests/E2E/bin/Release/hard2', link='src/Tests/E2E/Source.cs', kind=tarfile.LNKTYPE),
            'a fifo': file('src/Tests/E2E/bin/Release/fifo', kind=tarfile.FIFOTYPE),
            'a .git path': file('.git/hooks/bin/Release/x'),
            'a ./ path': file('./src/Tests/E2E/bin/Release/x'),
            'a double slash': file('src//Tests/E2E/bin/Release/x'),
            'a backslash': file('src\\Tests\\bin/Release/x'),
        }
        for label, add in cases.items():
            with self.subTest(label):
                with open(archive, 'wb') as handle:
                    handle.write(original)
                sha = evil(add)
                done = self.unpack(out, SHA256=sha)
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertIn('FAIL unpack', done.stdout)
                self.assertFalse(os.path.exists(os.path.join(self.sws, 'src/Tests')), f'{label}: nothing may be extracted')
                self.assertFalse(os.path.exists(os.path.join(self.root, 'outside')), f'{label}: nothing may be written outside the workspace')

    def test_an_archive_with_no_member_is_red_even_with_the_right_digest(self):
        self.make_build()
        out = self.pack()
        self.make_shard()
        archive = os.path.join(self.stemp, 'test-output', 'testbin.tar.gz')
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w:gz'):
            pass
        with open(archive, 'wb') as handle:
            handle.write(buffer.getvalue())
        done = self.unpack(out, SHA256=hashlib.sha256(buffer.getvalue()).hexdigest())
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('the archive is empty', done.stdout)

    def test_an_empty_or_missing_archive_is_red(self):
        self.make_build()
        out = self.pack()
        self.make_shard()
        os.remove(os.path.join(self.stemp, 'test-output', 'testbin.tar.gz'))
        done = self.unpack(out)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('not a regular file', done.stdout)


class OnceTest(Scratch):
    def run_test(self, project='src/T/E/E.csproj', filter_='FullyQualifiedName~X.', dlls=('src/T/E/bin/Release/net10.0/E.dll',), total=3, label='E2E 1'):
        work, temp = os.path.join(self.root, 'ws'), os.path.join(self.root, 't')
        for d in dlls:
            write(os.path.join(work, d), 'dll')
        bindir, record = os.path.join(self.root, 'bin'), os.path.join(self.root, 'record')
        write(os.path.join(bindir, 'dotnet'), '#!/usr/bin/env bash\n'
                                              'echo "$*" > "$RECORD"\n'
                                              'out=""; prev=""; for a in "$@"; do [ "$prev" = "--results-directory" ] && out="$a"; prev="$a"; done\n'
                                              'mkdir -p "$out"\n'
                                              'logger=""; for a in "$@"; do case "$a" in trx\\;LogFileName=*) logger="${a#trx;LogFileName=}";; esac; done\n'
                                              'printf \'<TestRun><ResultSummary><Counters total="%s"/></ResultSummary></TestRun>\' "$TOTAL" > "$out/$logger"\n', 0o755)
        done = self.run_in('shard-once', TEST, work, temp, PATH=bindir + ':' + os.environ.get('PATH', '/usr/bin:/bin'), RECORD=record, TOTAL=str(total),
                           LABEL=label, PROJECT=project, FILTER=filter_, HANG='20m')
        return done, (read(record) if os.path.exists(record) else '')

    def test_the_built_assembly_is_run_with_the_filter_and_the_other_shards_flags(self):
        done, args = self.run_test()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(args.startswith('test src/T/E/bin/Release/net10.0/E.dll --nologo --filter FullyQualifiedName~X. '), args)
        self.assertIn('--blame-hang --blame-hang-timeout 20m --blame-hang-dump-type mini', args)
        self.assertIn('trx;LogFileName=E2E_1.trx', args)
        self.assertIn('--logger console;verbosity=normal', args)
        self.assertNotIn('--no-build', args)
        self.assertNotIn('.csproj', args)

    def test_an_empty_filter_runs_the_whole_assembly(self):
        done, args = self.run_test(filter_='')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn('--filter', args)

    def test_a_filter_that_selects_nothing_fails_the_shard(self):
        done, _ = self.run_test(total=0)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('selected no tests', done.stdout)

    def test_no_built_assembly_or_two_of_them_is_red_and_runs_nothing(self):
        for dlls in ((), ('src/T/E/bin/Release/net10.0/E.dll', 'src/T/E/bin/Release/net9.0/E.dll'), ('src/T/E/bin/Release/net10.0/Other.dll',)):
            with self.subTest(dlls=dlls):
                done, args = self.run_test(dlls=dlls)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn('is not exactly one file', done.stdout)
                self.assertEqual(args, '')

    def test_the_label_becomes_a_safe_file_name(self):
        done, args = self.run_test(label='T1 / E2E: 1')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('trx;LogFileName=T1___E2E__1.trx', args)


class Verdict(Scratch):
    def verdict(self, build_mode='once', gate='test', mode='artifact', lane='success', plan='success', feed='success', build='success', shard='skipped',
                shard_feed='skipped', shard_once='success', count='4'):
        env = dict(GATE=gate, MODE=mode, LANE=lane, PLAN=plan, FEED=feed, SHARD=shard, SHARD_FEED=shard_feed, COUNT=count)
        if build_mode is not None:
            env.update(BUILD_MODE=build_mode, BUILD=build, SHARD_ONCE=shard_once)
        return self.run_in('ci', VERDICT, self.root, os.path.join(self.root, 't'), **env)

    def green(self, **kw):
        done = self.verdict(**kw)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def red(self, said=None, **kw):
        done = self.verdict(**kw)
        self.assertNotEqual(done.returncode, 0, 'the verdict passed: ' + done.stdout)
        if said:
            self.assertIn(said, done.stdout)

    def test_once_is_green_with_a_green_feed_build_and_shards_and_the_other_jobs_skipped(self):
        for gate in ('test', 'uat'):
            self.green(gate=gate)

    def test_once_without_the_build_is_red(self):
        for build in ('failure', 'skipped', 'cancelled', ''):
            with self.subTest(build=build):
                self.red('the one build did not succeed', build=build)

    def test_once_without_green_shards_is_red(self):
        for shard_once in ('failure', 'skipped', 'cancelled'):
            with self.subTest(shard_once=shard_once):
                self.red('not every test shard succeeded', shard_once=shard_once)

    def test_once_without_the_feed_is_red(self):
        for feed in ('failure', 'skipped'):
            with self.subTest(feed=feed):
                self.red('the verified feed was not produced', feed=feed)

    def test_once_with_a_per_shard_job_beside_it_is_red(self):
        self.red('the per-shard jobs ran', shard='success')
        self.red('the per-shard jobs ran', shard_feed='success')

    def test_once_with_the_token_restore_mode_is_red(self):
        self.red('not artifact', mode='token')

    def test_per_shard_with_the_build_or_the_once_shards_running_is_red(self):
        self.red('the build job or the once shards ran', build_mode='per-shard', mode='token', shard='success', feed='skipped', build='success', shard_once='skipped')
        self.red('the build job or the once shards ran', build_mode='per-shard', mode='token', shard='success', feed='skipped', build='skipped', shard_once='success')

    def test_per_shard_is_still_judged_as_before(self):
        self.green(build_mode='per-shard', mode='token', feed='skipped', build='skipped', shard='success', shard_once='skipped')
        self.green(build_mode='per-shard', mode='artifact', feed='success', build='skipped', shard='skipped', shard_feed='success', shard_once='skipped')
        self.red('not every test shard succeeded', build_mode='per-shard', mode='token', feed='skipped', build='skipped', shard='failure', shard_once='skipped')

    def test_a_caller_old_enough_to_pass_no_build_variables_is_judged_as_per_shard(self):
        self.green(build_mode=None, mode='token', feed='skipped', shard='success')

    def test_an_unknown_build_mode_is_red(self):
        self.red("shard-build is 'cache'", build_mode='cache')

    def test_the_dev_gate_runs_no_build_and_no_once_shard(self):
        self.green(gate='dev', plan='skipped', feed='skipped', build='skipped', shard_once='skipped', count='')
        self.red('the dev gate ran a plan or shards', gate='dev', plan='skipped', feed='skipped', build='success', shard_once='skipped', count='')
        self.red('the dev gate ran a plan or shards', gate='dev', plan='skipped', feed='skipped', build='skipped', shard_once='success', count='')

    def test_a_red_lane_is_red_in_once_mode_too(self):
        self.red('the lane did not succeed', lane='failure')


if __name__ == '__main__':
    unittest.main()
