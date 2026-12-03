#!/usr/bin/env python3
"""Tests for `shard-restore: artifact` in .github/workflows/dotnet-pr-v4.yml (ThruuAi/omni237#7107).

A shard that runs on a keyless pool (the OCI ARM slots, the Mac story-test runner) must hold no package secret. The token
moves to ONE job, `feed`, that executes nothing from the pull request; `shard-feed` is the shard job without the secret.

What is pinned:

  * compatibility: `shard-restore` defaults to `token`, the feed inputs default to nothing, the secret is still required, and
    the token `shard` job is unchanged in everything but its `if`;
  * the secret: only the lane's Restore, the token shard's Restore and the feed job's one download step name it. `shard-feed`
    does not contain the word `secrets` or the token's name anywhere in its text (so the runner is never sent the secret);
  * drift: `shard-feed` equals `shard` step for step except the restore, its `needs` and its `if`;
  * `feed` is RUN over a scratch merge commit: its scripts come from the BASE parent, never from the pull request, the data
    files are copied out as plain files, the pull request's checkout is deleted before the token step, and a path with `..`,
    a symlink data file, a non-merge HEAD or a missing script is a red step;
  * `shard-feed` is RUN: the rebind script is the base's, a rebind that writes no NuGet.config is red, the restore reads
    RestoreConfigFile and holds no GH_PACKAGES_TOKEN;
  * the verdict is RUN over both modes: the selected job pair must be green and the other pair skipped; a feed that did not
    succeed is red; and `plan` refuses a mode that is neither `token` nor `artifact`.

    python3 governance/tests/pr-gate-v4-feed.test.py

PR_GATE_V4_WORKFLOW overrides the workflow path (the mutation runner uses it). Needs PyYAML, bash and git.
"""
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT = os.path.join(HERE, '..', '..', '.github', 'workflows', 'dotnet-pr-v4.yml')
WORKFLOW = os.environ.get('PR_GATE_V4_WORKFLOW', DEFAULT)

VERDICT = 'Verdict (the lane, and on a test, main or uat pull request the plan and every shard)'
MODE_CHECK = 'Check the shard restore mode'
FEED_INPUTS = 'Check the feed inputs'
FEED_TAKE = 'Take the scripts from the base commit and the data files from the pull request'
FEED_DOWNLOAD = 'Download and verify the private packages'
SF_TAKE = 'Take the feed scripts from the base commit'
SF_BIND = 'Bind the restore to the verified feed'
SF_RESTORE = 'Restore (verified feed only)'
TOKEN_NAME = 'GH_PACKAGES_TOKEN'


def text():
    with open(WORKFLOW, encoding='utf-8') as handle:
        return handle.read()


def load():
    return yaml.safe_load(text())


def job_text(name):
    """The job's own lines, comments dropped."""
    lines = text().splitlines()
    start = lines.index(f'  {name}:')
    out = []
    for line in lines[start + 1:]:
        if re.match(r'^  [A-Za-z0-9_-]+:\s*$', line):
            break
        if not line.lstrip().startswith('#'):
            out.append(line)
    return '\n'.join(out)


def bash(script, env, cwd, timeout=60):
    full = {'PATH': env.pop('PATH', os.environ.get('PATH', '/usr/bin:/bin')), 'HOME': cwd}
    full.update(env)
    return subprocess.run(['bash', '-c', script], env=full, cwd=cwd, capture_output=True, text=True, timeout=timeout)


def down_steps(jobs):
    return [s for job in jobs.values() for s in job['steps'] if str(s.get('uses', '')).startswith('actions/download-artifact@')
            and str(s.get('with', {}).get('name', '')).startswith('shard-feed')]


class Shape(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = load()
        cls.jobs = cls.doc['jobs']
        cls.inputs = cls.doc.get('on', cls.doc.get(True))['workflow_call']['inputs']

    def step(self, job, name):
        found = [s for s in self.jobs[job]['steps'] if s.get('name') == name]
        self.assertEqual(len(found), 1, f'{job}: step {name!r} found {len(found)} times')
        return found[0]

    def test_existing_callers_are_unaffected(self):
        self.assertEqual((self.inputs['shard-restore']['type'], self.inputs['shard-restore']['required'], self.inputs['shard-restore']['default']),
                         ('string', False, 'token'))
        for name in ('feed-tools-path', 'feed-download-script', 'feed-rebind-script', 'feed-data-files'):
            self.assertEqual((self.inputs[name]['type'], self.inputs[name]['required'], self.inputs[name]['default']), ('string', False, ''), name)
        secrets = self.doc.get('on', self.doc.get(True))['workflow_call']['secrets']
        self.assertEqual(list(secrets), [TOKEN_NAME])
        self.assertIs(secrets[TOKEN_NAME]['required'], True)

    def test_the_token_shard_runs_only_in_token_mode_and_keeps_its_restore(self):
        shard = self.jobs['shard']
        # build-once (omni237#7781) adds `!cancelled()`, a `build` dependency that only counts when the input is on, and nothing else.
        self.assertEqual(shard['if'], "${{ !cancelled() && needs.plan.result == 'success' && inputs.shard-restore == 'token' && (!inputs.build-once || needs.build.result == 'success') }}")
        self.assertEqual(shard['needs'], ['plan', 'build'])
        self.assertIn(TOKEN_NAME, str(self.step('shard', 'Restore')['env']))
        self.assertEqual(self.step('shard', 'Restore')['if'], '${{ !inputs.build-once }}')

    def test_the_secret_is_named_by_three_steps_and_no_other(self):
        holders = {}
        for job, body in self.jobs.items():
            for s in body['steps']:
                if TOKEN_NAME in json.dumps(s) or 'secrets.' in json.dumps(s):
                    holders.setdefault(job, []).append(s['name'])
        self.assertEqual(holders, {'lane': ['Restore'], 'build': ['Restore (solution)'], 'feed': [FEED_DOWNLOAD], 'shard': ['Restore']})

    def test_the_tokenless_shard_never_names_a_secret(self):
        body = job_text('shard-feed')
        self.assertNotIn('secrets', body)
        self.assertNotIn(TOKEN_NAME, body)
        self.assertNotIn('GH_PACKAGES', body)

    def test_the_feed_job_holds_the_token_in_one_step_and_runs_on_the_trusted_pool(self):
        feed = self.jobs['feed']
        self.assertEqual(feed['runs-on'], '${{ fromJSON(inputs.runner-heavy) }}')
        self.assertNotIn('needs', feed)
        self.assertEqual(feed['permissions'], {'contents': 'read'})
        for needle in ("github.event_name == 'pull_request'", "github.base_ref == 'test'", "github.base_ref == 'main'", "github.base_ref == 'uat'",
                       "inputs.shard-restore == 'artifact'"):
            self.assertIn(needle, feed['if'])
        self.assertNotIn("'dev'", feed['if'])
        env = self.step('feed', FEED_DOWNLOAD)['env']
        self.assertEqual(env[TOKEN_NAME], '${{ secrets.GH_PACKAGES_TOKEN }}')
        # the checkout of the pull request never persists a credential, and is not the workspace root
        checkout = [s for s in feed['steps'] if str(s.get('uses', '')).startswith('actions/checkout@')][0]
        self.assertIs(checkout['with']['persist-credentials'], False)
        self.assertEqual(checkout['with']['path'], 'candidate')
        self.assertEqual(checkout['with']['fetch-depth'], 2)

    def test_the_artifact_is_named_per_run_not_per_attempt_so_a_single_shard_rerun_finds_it(self):
        up = [s for s in self.jobs['feed']['steps'] if str(s.get('uses', '')).startswith('actions/upload-artifact@')]
        self.assertEqual(len(up), 1)
        name = 'shard-feed-${{ github.run_id }}'
        self.assertEqual(up[0]['with']['name'], name)
        # "Re-run failed jobs" re-runs one shard under a new attempt number while `feed` keeps its first attempt's artifact:
        # a name holding the attempt makes that shard look for an artifact that does not exist.
        self.assertNotIn('run_attempt', up[0]['with']['name'])
        for s in down_steps(self.jobs):
            self.assertNotIn('run_attempt', s['with']['name'])
        # "Re-run all jobs" runs `feed` again under the same run id: the upload must replace, not fail on the existing name.
        self.assertIs(up[0]['with'].get('overwrite'), True)
        self.assertEqual(up[0]['with']['if-no-files-found'], 'error')
        self.assertEqual(up[0]['with']['retention-days'], 1)
        down = [s for s in self.jobs['shard-feed']['steps'] if str(s.get('uses', '')).startswith('actions/download-artifact@')]
        self.assertEqual([s['with']['name'] for s in down], [name])

    def test_the_feed_deletes_the_pull_requests_checkout_before_the_token_step(self):
        names = [s['name'] for s in self.jobs['feed']['steps']]
        self.assertLess(names.index(FEED_TAKE), names.index(FEED_DOWNLOAD))
        self.assertIn('rm -rf candidate', self.step('feed', FEED_TAKE)['run'])

    def test_the_shard_feed_job_waits_for_a_green_feed_and_a_green_plan_only_in_artifact_mode(self):
        sf = self.jobs['shard-feed']
        self.assertEqual(sf['needs'], ['plan', 'feed'])
        for needle in ('!cancelled()', "needs.plan.result == 'success'", "needs.feed.result == 'success'", "inputs.shard-restore == 'artifact'"):
            self.assertIn(needle, sf['if'])
        self.assertIs(sf['strategy']['fail-fast'], False)

    @staticmethod
    def without_build_once(step):
        """The shard step as it is with build-once off: the `!inputs.build-once` guards removed, the Test step's `else` branch alone."""
        step = json.loads(json.dumps(step))
        cond = step.get('if')
        if cond == '${{ !inputs.build-once }}':
            del step['if']
        elif isinstance(cond, str) and cond.endswith(' && !inputs.build-once'):
            step['if'] = cond[:-len(' && !inputs.build-once')]
        if step.get('id') == 'test':
            step['env'].pop('BUILD_ONCE')
            m = re.search(r'^if \[ "\$BUILD_ONCE" = "true" \]; then\n.*?^else\n(.*?)^fi\n', step['run'], re.S | re.M)
            assert m, 'the Test step lost its build-once branch'
            body = ''.join(line[2:] + '\n' for line in m.group(1).splitlines())
            step['run'] = step['run'][:m.start()] + body + step['run'][m.end():]
        return step

    def test_the_tokenless_shard_is_the_shard_job_except_its_restore(self):
        shard, sf = self.jobs['shard'], self.jobs['shard-feed']
        for key in set(shard) | set(sf):
            if key in ('needs', 'if', 'steps'):
                continue
            self.assertEqual(shard.get(key), sf.get(key), f'job key {key} drifted')
        # build-once (omni237#7781) is token mode only: the two steps that receive the bundle are not in `shard-feed`, the dev-cache
        # and build steps carry `!inputs.build-once` in `shard`, and the Test step branches on BUILD_ONCE. Everything else is identical.
        bo_steps = {'Receive the compiled test project (build-once)', 'Unpack it under this workspace (build-once)'}
        restore_like = {'Restore', 'Receive the verified feed', SF_TAKE, SF_BIND, SF_RESTORE}
        a = [self.without_build_once(s) for s in shard['steps'] if s['name'] not in restore_like | bo_steps]
        b = [s for s in sf['steps'] if s['name'] not in restore_like]
        self.assertEqual(len([s for s in shard['steps'] if s['name'] in bo_steps]), 2)
        self.assertEqual(a, b, 'a step of the shard job differs from the tokenless shard job')
        order_a = [s['name'] for s in shard['steps'] if s['name'] not in bo_steps]
        order_b = [s['name'] for s in sf['steps']]
        i, j = order_a.index('Restore'), order_b.index('Receive the verified feed')
        self.assertEqual(order_a[:i], order_b[:j])
        self.assertEqual(order_a[i + 1:], order_b[j + 4:])
        self.assertEqual(order_b[j:j + 4], ['Receive the verified feed', SF_TAKE, SF_BIND, SF_RESTORE])

    def test_the_tokenless_restore_reads_the_verified_config_only(self):
        step = self.step('shard-feed', SF_RESTORE)
        self.assertEqual(step['env']['RestoreConfigFile'], '${{ runner.temp }}/verified-feed/NuGet.config')
        self.assertNotIn(TOKEN_NAME, json.dumps(step))

    def test_the_verdict_needs_every_job(self):
        self.assertEqual(sorted(self.jobs['ci']['needs']), ['build', 'feed', 'lane', 'plan', 'shard', 'shard-feed'])
        self.assertEqual(self.jobs['ci']['if'], '${{ always() }}')


class Scratch(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix='pr-gate-v4-feed-'))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.temp = os.path.join(self.root, 'runner-temp')
        self.work = os.path.join(self.root, 'work')
        os.makedirs(self.temp)
        os.makedirs(self.work)
        self.jobs = load()['jobs']

    def script(self, job, name):
        return [s for s in self.jobs[job]['steps'] if s.get('name') == name][0]['run']

    def run_step(self, job, name, cwd=None, **env):
        base = {'RUNNER_TEMP': self.temp, 'GITHUB_WORKSPACE': self.work}
        return bash(self.script(job, name), {**base, **env}, cwd or self.work)


class Plan(Scratch):
    def check(self, mode, tools='infra/ci', download='dl.sh', rebind='rb.sh', data='release/x.json'):
        return self.run_step('plan', MODE_CHECK, MODE=mode, TOOLS=tools, DOWNLOAD=download, REBIND=rebind, DATA=data)

    def test_token_and_a_complete_artifact_config_pass(self):
        self.assertEqual(self.check('token', tools='', download='', rebind='', data='').returncode, 0)
        self.assertEqual(self.check('artifact').returncode, 0)

    def test_any_other_mode_is_red_by_name(self):
        for mode in ('', 'Token', 'artefact', 'cache', 'token '):
            with self.subTest(mode=mode):
                done = self.check(mode)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("must be 'token' or 'artifact'", done.stdout)

    def test_artifact_without_its_scripts_is_red(self):
        for kw in ({'tools': ''}, {'download': ''}, {'rebind': ''}):
            with self.subTest(kw=kw):
                done = self.check('artifact', **kw)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn('is empty', done.stdout)


def git(cwd, *args):
    env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t',
           'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_SYSTEM': '/dev/null'}
    return subprocess.run(['git', *args], cwd=cwd, env=env, check=True, capture_output=True, text=True)


def read(path):
    with open(path) as handle:
        return handle.read()


def write(path, content, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as handle:
        handle.write(content)
    if mode:
        os.chmod(path, mode)


class FeedJob(Scratch):
    """A scratch pull request: a base commit with the feed scripts, a head that tries to replace them, and their merge."""

    BASE_DOWNLOAD = '#!/usr/bin/env bash\nset -eu\nmkdir -p "$1"\necho base-download > "$1/who"\nfind "$FEED_CANDIDATE_DIR" -type f > "$1/seen"\nprintf %s "${GH_PACKAGES_TOKEN:-none}" > "$1/token"\nls -d "$GITHUB_WORKSPACE/candidate" > "$1/candidate" 2>&1 || true\n'
    BASE_REBIND = '#!/usr/bin/env bash\nset -eu\necho base-rebind > "$1/rebound"\nprintf "<configuration/>" > "$1/NuGet.config"\n'

    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.work, 'candidate')
        os.makedirs(self.repo)
        git(self.repo, 'init', '-q', '-b', 'main')
        write(os.path.join(self.repo, 'infra/ci/dl.sh'), self.BASE_DOWNLOAD)
        write(os.path.join(self.repo, 'infra/ci/rb.sh'), self.BASE_REBIND)
        write(os.path.join(self.repo, 'release/x.json'), '{"base": true}\n')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'base')
        git(self.repo, 'checkout', '-q', '-b', 'pr')
        write(os.path.join(self.repo, 'infra/ci/dl.sh'), '#!/usr/bin/env bash\necho EVIL > "$1/who"\n')
        write(os.path.join(self.repo, 'infra/ci/rb.sh'), '#!/usr/bin/env bash\necho EVIL > "$1/NuGet.config"\n')
        write(os.path.join(self.repo, 'release/x.json'), '{"head": true}\n')
        write(os.path.join(self.repo, 'other/secret-looking.txt'), 'not for the script\n')
        write(os.path.join(self.repo, 'infra/ci/pr-only.sh'), '#!/usr/bin/env bash\necho EVIL\n')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'head')
        git(self.repo, 'checkout', '-q', 'main')
        git(self.repo, 'merge', '-q', '--no-ff', '-m', 'merge', 'pr')

    def take(self, **over):
        env = {'TOOLS': 'infra/ci', 'DOWNLOAD': 'dl.sh', 'DATA': 'release/x.json'}
        env.update(over)
        return self.run_step('feed', FEED_TAKE, **env)

    def download(self, token='tok-123'):
        return self.run_step('feed', FEED_DOWNLOAD, GH_PACKAGES_TOKEN=token, TOOLS='infra/ci', DOWNLOAD='dl.sh')

    def test_the_script_is_the_bases_and_the_data_is_the_pull_requests(self):
        done = self.take()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('base-download', read(os.path.join(self.temp, 'feed-tools/infra/ci/dl.sh')))
        self.assertNotIn('EVIL', read(os.path.join(self.temp, 'feed-tools/infra/ci/dl.sh')))
        self.assertEqual(read(os.path.join(self.temp, 'feed-data/release/x.json')), '{"head": true}\n')

    def test_nothing_else_of_the_pull_request_survives_the_step(self):
        self.assertEqual(self.take().returncode, 0)
        self.assertFalse(os.path.exists(self.repo), 'the pull request checkout must be deleted before the token step')
        self.assertEqual(os.listdir(os.path.join(self.temp, 'feed-data')), ['release'])
        self.assertEqual(os.listdir(os.path.join(self.temp, 'feed-data/release')), ['x.json'])

    def test_the_token_step_runs_the_base_script_with_the_data_and_the_token(self):
        self.assertEqual(self.take().returncode, 0)
        done = self.download()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        out = os.path.join(self.temp, 'verified-feed')
        self.assertEqual(read(os.path.join(out, 'who')).strip(), 'base-download')
        self.assertEqual(read(os.path.join(out, 'token')), 'tok-123')
        self.assertIn('x.json', read(os.path.join(out, 'seen')))
        self.assertNotIn('secret-looking', read(os.path.join(out, 'seen')))
        self.assertIn('No such file', read(os.path.join(out, 'candidate')))

    def test_a_head_that_is_not_a_merge_is_red(self):
        git(self.repo, 'checkout', '-q', 'pr')
        done = self.take()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('not a merge', done.stdout + done.stderr)

    def test_a_script_missing_at_the_base_is_red_even_if_the_pull_request_adds_it(self):
        done = self.take(DOWNLOAD='pr-only.sh')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('not a file at the base commit', done.stdout + done.stderr)

    def test_a_data_file_that_is_a_symlink_or_missing_is_red(self):
        git(self.repo, 'checkout', '-q', 'pr')
        os.remove(os.path.join(self.repo, 'release/x.json'))
        os.symlink('/etc/passwd', os.path.join(self.repo, 'release/x.json'))
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'link')
        git(self.repo, 'checkout', '-q', 'main')
        git(self.repo, 'merge', '-q', '--no-ff', '-m', 'merge3', 'pr', '-X', 'theirs')
        done = self.take()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('not a regular file', done.stdout + done.stderr)
        self.assertNotEqual(self.take(DATA='release/missing.json').returncode, 0)

    def test_a_path_that_escapes_is_red(self):
        for kw in ({'TOOLS': '../x'}, {'TOOLS': '/etc'}, {'TOOLS': '-rf'}, {'TOOLS': 'infra//ci'}, {'DOWNLOAD': '../dl.sh'}, {'DATA': 'release/../../x'},
                   {'DATA': ''}, {'DATA': 'a b'}, {'TOOLS': 'infra/ci\nsecond'}):
            with self.subTest(kw=kw):
                env = {'TOOLS': 'infra/ci', 'DOWNLOAD': 'dl.sh', 'DATA': 'release/x.json', **kw}
                done = self.run_step('feed', FEED_INPUTS, **env)
                self.assertNotEqual(done.returncode, 0, done.stdout)

    def test_plain_paths_pass_the_input_check(self):
        env = {'TOOLS': 'infra/ci', 'DOWNLOAD': 'dl.sh', 'DATA': 'release/x.json\nrelease/y.json'}
        done = self.run_step('feed', FEED_INPUTS, **env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


class ShardFeed(Scratch):
    def setUp(self):
        super().setUp()
        self.repo = self.work
        git(self.repo, 'init', '-q', '-b', 'main')
        write(os.path.join(self.repo, 'infra/ci/rb.sh'), FeedJob.BASE_REBIND)
        write(os.path.join(self.repo, 'f.txt'), 'base\n')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'base')
        git(self.repo, 'checkout', '-q', '-b', 'pr')
        write(os.path.join(self.repo, 'infra/ci/rb.sh'), '#!/usr/bin/env bash\necho EVIL\n')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'head')
        git(self.repo, 'checkout', '-q', 'main')
        git(self.repo, 'merge', '-q', '--no-ff', '-m', 'merge', 'pr')
        os.makedirs(os.path.join(self.temp, 'verified-feed'))

    def env(self, **over):
        return {'TOOLS': 'infra/ci', 'REBIND': 'rb.sh', **over}

    def test_the_rebind_is_the_bases_and_writes_the_config(self):
        self.assertEqual(self.run_step('shard-feed', SF_TAKE, **self.env()).returncode, 0)
        done = self.run_step('shard-feed', SF_BIND, **self.env())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(read(os.path.join(self.temp, 'verified-feed/rebound')).strip(), 'base-rebind')

    def test_a_rebind_that_writes_no_config_is_red(self):
        write(os.path.join(self.temp, 'feed-tools/infra/ci/rb.sh'), '#!/usr/bin/env bash\nexit 0\n')
        done = self.run_step('shard-feed', SF_BIND, **self.env())
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('wrote no NuGet.config', done.stdout + done.stderr)

    def test_a_failing_rebind_is_red(self):
        write(os.path.join(self.temp, 'feed-tools/infra/ci/rb.sh'), '#!/usr/bin/env bash\nexit 7\n')
        self.assertNotEqual(self.run_step('shard-feed', SF_BIND, **self.env()).returncode, 0)

    def test_a_script_absent_at_the_base_is_red(self):
        self.assertNotEqual(self.run_step('shard-feed', SF_TAKE, **self.env(REBIND='nope.sh')).returncode, 0)
        self.assertNotEqual(self.run_step('shard-feed', SF_TAKE, **self.env(TOOLS='../x')).returncode, 0)

    def test_a_non_merge_head_is_red(self):
        git(self.repo, 'checkout', '-q', 'pr')
        done = self.run_step('shard-feed', SF_TAKE, **self.env())
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('not a merge', done.stdout + done.stderr)

    def test_the_restore_runs_with_the_verified_config_and_no_token(self):
        bindir = os.path.join(self.root, 'bin')
        os.makedirs(bindir)
        fake = os.path.join(bindir, 'dotnet')
        write(fake, '#!/usr/bin/env bash\n{ echo "args=$*"; echo "cfg=${RestoreConfigFile:-unset}"; echo "token=${GH_PACKAGES_TOKEN:-unset}"; } > "$RECORD"\n', 0o755)
        record = os.path.join(self.root, 'record')
        done = self.run_step('shard-feed', SF_RESTORE, PATH=bindir + ':' + os.environ.get('PATH', '/usr/bin:/bin'), RECORD=record,
                             RestoreConfigFile=os.path.join(self.temp, 'verified-feed/NuGet.config'), SOLUTION='s.sln', MSBUILD_ARGS='-p:A=1',
                             INCREMENTAL='true', PROJECT='t/p.csproj')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        got = dict(line.split('=', 1) for line in read(record).splitlines())
        self.assertEqual(got['args'], 'restore t/p.csproj --nologo -v q -p:A=1')
        self.assertTrue(got['cfg'].endswith('verified-feed/NuGet.config'))
        self.assertEqual(got['token'], 'unset')


class Verdict(Scratch):
    def verdict(self, gate='test', mode='token', lane='success', plan='success', feed='skipped', shard='success', shard_feed='skipped', count='4'):
        return self.run_step('ci', VERDICT, GATE=gate, MODE=mode, LANE=lane, PLAN=plan, FEED=feed, SHARD=shard, SHARD_FEED=shard_feed, COUNT=count)

    def green(self, **kw):
        done = self.verdict(**kw)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def red(self, said=None, **kw):
        done = self.verdict(**kw)
        self.assertNotEqual(done.returncode, 0, 'the verdict passed: ' + done.stdout)
        if said:
            self.assertIn(said, done.stdout)

    def test_token_mode_is_green_with_the_token_shards_and_a_skipped_feed(self):
        for gate in ('test', 'uat'):
            self.green(gate=gate)

    def test_an_old_caller_without_the_new_variables_is_judged_as_token_mode(self):
        done = self.run_step('ci', VERDICT, GATE='test', LANE='success', PLAN='success', SHARD='success', COUNT='3')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_artifact_mode_is_green_with_a_green_feed_and_tokenless_shards(self):
        for gate in ('test', 'uat'):
            self.green(gate=gate, mode='artifact', feed='success', shard='skipped', shard_feed='success')

    def test_artifact_mode_without_a_green_feed_is_red(self):
        for feed in ('failure', 'skipped', 'cancelled', ''):
            with self.subTest(feed=feed):
                self.red('the verified feed was not produced', mode='artifact', feed=feed, shard='skipped', shard_feed='success')

    def test_artifact_mode_without_green_tokenless_shards_is_red(self):
        for shard_feed in ('failure', 'skipped', 'cancelled'):
            with self.subTest(shard_feed=shard_feed):
                self.red('not every test shard succeeded', mode='artifact', feed='success', shard='skipped', shard_feed=shard_feed)

    def test_the_other_pair_running_is_red(self):
        self.red('the token shards ran', mode='artifact', feed='success', shard='success', shard_feed='success')
        self.red('the feed job ran', mode='token', feed='success', shard='success', shard_feed='skipped')
        self.red('the feed job ran', mode='token', feed='skipped', shard='success', shard_feed='success')

    def test_token_mode_with_red_token_shards_is_still_red(self):
        for shard in ('failure', 'skipped', 'cancelled'):
            self.red('not every test shard succeeded', shard=shard)

    def test_an_unknown_mode_is_red(self):
        self.red('shard-restore is', mode='cache')

    def test_the_dev_gate_runs_no_feed_and_no_tokenless_shard(self):
        self.green(gate='dev', plan='skipped', shard='skipped', count='')
        self.red('the dev gate ran a plan or shards', gate='dev', plan='skipped', shard='skipped', feed='success', count='')
        self.red('the dev gate ran a plan or shards', gate='dev', plan='skipped', shard='skipped', shard_feed='success', count='')

    def test_a_red_lane_is_red_in_artifact_mode_too(self):
        self.red('the lane did not succeed', mode='artifact', lane='failure', feed='success', shard='skipped', shard_feed='success')


if __name__ == '__main__':
    unittest.main()
