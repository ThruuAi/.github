#!/usr/bin/env python3
"""Tests for .github/workflows/dotnet-pr-v4.yml: the gate a pull request meets depends on the branch it targets.

  into dev          the lane alone;
  into test / main  the lane running everything, plus the caller's `shards-test` matrix of test shards;
  into uat          the same with `shards-uat` (the whole suite).

What is pinned:

  * the shape: jobs lane, plan, shard, ci; the verdict `ci` runs ALWAYS (a skipped required check counts as passed) and
    needs the other three; the plan runs only for a pull request into test, main or uat; shards need the plan, do not
    cancel each other and keep the package token to their Restore step;
  * the verdict is RUN, as bash, over every combination of job results: it is green only for a green lane (dev), or a
    green lane, a green plan with at least one shard and green shards (test, main, uat); anything else is red, by name;
  * the plan is RUN: an empty command, an empty array, bad JSON, duplicate labels, a bad entry or a failing command is a
    red plan, never an empty gate;
  * a shard's test step is RUN with a fake `dotnet`: a filter that selects no test fails the shard;
  * the lane runs everything (no selector, no docs-only skip, no code-style step) off the dev gate;
  * the GATE expression, which three places repeat, is the same text everywhere and maps the branches as documented;
  * the lane's `Normalise file times` step is RUN over a scratch repository: the SDK that `global-json-sdk` installed
    under $RUNNER_TEMP is stamped old (its targets must not look newer than the cached output, or every project
    recompiles); an SDK outside $RUNNER_TEMP, an unpinned run and a cold build (no manifest) touch nothing.

  * v4 ONLY (self-hosted, owner order 2026-11-24): no `runner` input and no default for the three runner inputs; every job's
    first step is the hosted refusal and is RUN; the lane, plan, shards and verdict route to the caller's runners; the plan
    is RUN for the round-robin assignment, the refusal of a hosted or non-self-hosted shard runner, a missing or malformed
    `shard-runners`, and the `max-shards` cap; the compiled-output cache key adds the architecture off X64 only.

    python3 governance/tests/pr-gate-v4.test.py

PR_GATE_V4_WORKFLOW overrides the workflow path (the mutation runner uses it). Needs PyYAML and bash.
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
PLAN = 'Shard matrix'
TEST = 'Test (${{ matrix.shard.label }})'
REFUSE = 'Refuse a GitHub-hosted runner'
WSL = ['self-hosted', 'Linux', 'X64', 'pr-heavy']
OCI = ['self-hosted', 'ARM64', 'Linux', 'ci-ephemeral']
TWO = json.dumps([WSL, OCI])
# The runner choice of the lane and of `build` (ThruuAi/.github#32): the hosted promotion runner only when the plan said so, else runner-heavy.
HOSTED_RUNS_ON = "${{ fromJSON(needs.plan.outputs.hosted == 'true' && format('[\"{0}\"]', inputs.hosted-promotion-runner) || inputs.runner-heavy) }}"
HOSTED = 'ubuntu-24.04'
MINUTES_STEP = 'Hosted runner minutes (summed over every job and attempt)'
RECORD = 'Record the runner minutes this job used (hosted only)'
START = 'Note the job start (hosted minutes)'
UPLOAD_MINUTES = 'Upload the runner minutes (hosted only)'
HOSTED_JOBS = ('lane', 'build', 'shard', 'shard-feed')


def load():
    with open(WORKFLOW, encoding='utf-8') as handle:
        return yaml.safe_load(handle)


def bash(script, env, cwd, timeout=60):
    full = {'PATH': env.pop('PATH', os.environ.get('PATH', '/usr/bin:/bin')), 'HOME': cwd}
    full.update(env)
    return subprocess.run(['bash', '-c', script], env=full, cwd=cwd, capture_output=True, text=True, timeout=timeout)


class Shape(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = load()
        cls.jobs = cls.doc['jobs']
        cls.on = cls.doc.get('on', cls.doc.get(True))

    def step(self, job, name):
        found = [s for s in self.jobs[job]['steps'] if s.get('name') == name]
        self.assertEqual(len(found), 1, f'{job}: step {name!r} found {len(found)} times')
        return found[0]

    def test_the_jobs_are_lane_plan_shard_and_the_verdict(self):
        self.assertEqual(list(self.jobs), ['lane', 'plan', 'feed', 'build', 'shard', 'shard-feed', 'ci'])

    def test_the_verdict_is_named_ci_runs_always_and_needs_every_other_job(self):
        ci = self.jobs['ci']
        self.assertEqual(ci['name'], 'ci')
        self.assertEqual(ci['if'], '${{ always() }}')   # a skipped required check counts as passed
        self.assertEqual(sorted(ci['needs']), ['build', 'feed', 'lane', 'plan', 'shard', 'shard-feed'])

    def test_no_other_job_is_named_ci(self):
        self.assertEqual([k for k, v in self.jobs.items() if v.get('name') == 'ci'], ['ci'])

    def test_the_plan_runs_only_for_a_pull_request_into_test_main_or_uat(self):
        condition = self.jobs['plan']['if']
        for needle in ("github.event_name == 'pull_request'", "github.base_ref == 'test'", "github.base_ref == 'main'", "github.base_ref == 'uat'"):
            self.assertIn(needle, condition)
        self.assertNotIn("'dev'", condition)

    def test_the_shards_need_a_green_plan_and_never_cancel_each_other(self):
        shard = self.jobs['shard']
        self.assertEqual(shard['needs'], ['plan', 'build'])
        # build-once off (the default): a skipped `build` must not stop the shards; on: they run only after a green `build`
        self.assertEqual(shard['if'], "${{ !cancelled() && needs.plan.result == 'success' && inputs.shard-restore == 'token' && (!inputs.build-once || needs.build.result == 'success') }}")
        self.assertIs(shard['strategy']['fail-fast'], False)
        self.assertEqual(list(shard['strategy']['matrix']), ['shard'])
        self.assertTrue(shard['strategy']['matrix']['shard'].startswith('${{ fromJSON(needs.plan.outputs.matrix'))

    def test_the_package_token_reaches_a_restore_step_only(self):
        for job, restore in (('lane', 'Restore'), ('shard', 'Restore'), ('build', 'Restore (solution)')):
            holders = [s.get('name') for s in self.jobs[job]['steps'] if 'GH_PACKAGES_TOKEN' in str(s.get('env', {}))]
            self.assertEqual(holders, [restore], job)
        for job in ('plan', 'ci'):
            self.assertNotIn('GH_PACKAGES_TOKEN', json.dumps(self.jobs[job]))

    def test_build_once_is_an_optional_boolean_input_that_defaults_to_off(self):
        inputs = self.on['workflow_call']['inputs']
        self.assertEqual((inputs['build-once']['type'], inputs['build-once']['required'], inputs['build-once']['default']), ('boolean', False, False))
        self.assertEqual((inputs['bundle-script']['type'], inputs['bundle-script']['required'], inputs['bundle-script']['default']), ('string', False, ''))

    def test_the_build_job_runs_once_after_a_green_plan_only_with_build_once_in_token_mode(self):
        build = self.jobs['build']
        self.assertEqual(build['needs'], 'plan')
        for needle in ("needs.plan.result == 'success'", 'inputs.build-once', "inputs.shard-restore == 'token'", '!cancelled()'):
            self.assertIn(needle, build['if'])
        self.assertEqual(build['runs-on'], HOSTED_RUNS_ON)

    def test_the_build_job_builds_the_whole_solution_and_packs_without_the_token(self):
        names = [s.get('name') for s in self.jobs['build']['steps']]
        self.assertIn('Build (Release, the whole solution, once)', names)
        pack = self.step('build', "Pack each shard project's compiled output")
        self.assertNotIn('GH_PACKAGES_TOKEN', json.dumps(pack))
        self.assertLess(names.index('Restore (solution)'), names.index("Pack each shard project's compiled output"))

    def test_a_shard_restores_and_builds_only_when_build_once_is_off_and_unpacks_only_when_it_is_on(self):
        for name in ('Restore', 'Build (Release)'):
            self.assertEqual(self.step('shard', name)['if'], '${{ !inputs.build-once }}')
        for name in ('Receive the compiled test project (build-once)', 'Unpack it under this workspace (build-once)'):
            self.assertEqual(self.step('shard', name)['if'], '${{ inputs.build-once }}')

    def test_every_job_has_read_only_contents(self):
        for name, job in self.jobs.items():
            self.assertEqual(job['permissions'], {'contents': 'read'}, name)

    def test_the_gate_expression_is_one_text_in_the_lane_and_the_verdict(self):
        lane = self.jobs['lane']['env']['GATE']
        verdict = self.step('ci', VERDICT)['env']['GATE']
        self.assertEqual(lane, verdict)

    def test_the_shard_inputs_are_optional_and_default_to_nothing_that_runs(self):
        inputs = self.on['workflow_call']['inputs']
        for name in ('shards-test', 'shards-uat'):
            self.assertEqual((inputs[name]['type'], inputs[name]['required'], inputs[name]['default']), ('string', False, ''))

    def test_off_the_dev_gate_the_lane_skips_neither_tests_nor_style_by_selection(self):
        lane = self.jobs['lane']['steps']
        by = {s['name']: s for s in lane}
        self.assertIn("env.GATE == 'dev'", by['Docs-only change']['env']['IGNORE_REGEX'])
        self.assertIn("env.GATE == 'dev'", by['Code style (changed files)']['if'])
        self.assertIn('"$GATE" != dev', by['Select tests']['run'])


def gate_of(expression, event, base):
    """Evaluate the GATE expression (only ==, &&, ||, string literals and two github.* names) the way Actions does."""
    py = expression.strip()
    py = re.sub(r"^\$\{\{\s*|\s*\}\}$", '', py)
    py = py.replace('&&', ' and ').replace('||', ' or ').replace('github.event_name', 'event').replace('github.base_ref', 'base')
    return eval(py, {'__builtins__': {}}, {'event': event, 'base': base})


class GateExpression(unittest.TestCase):
    def test_the_branches_map_as_documented(self):
        expression = load()['jobs']['lane']['env']['GATE']
        table = [('pull_request', 'dev', 'dev'), ('pull_request', 'test', 'test'), ('pull_request', 'main', 'test'),
                 ('pull_request', 'uat', 'uat'), ('pull_request', 'feature-x', 'dev'), ('pull_request', '', 'dev'),
                 ('workflow_dispatch', '', 'dev'), ('push', 'uat', 'dev')]
        for event, base, want in table:
            with self.subTest(event=event, base=base):
                self.assertEqual(gate_of(expression, event, base), want)


class Scratch(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix='pr-gate-v4-'))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.temp = os.path.join(self.root, 'runner-temp')
        self.work = os.path.join(self.root, 'work')
        os.makedirs(self.temp)
        os.makedirs(self.work)
        self.jobs = load()['jobs']

    def script(self, job, name):
        return [s for s in self.jobs[job]['steps'] if s.get('name') == name][0]['run']

    def run_step(self, job, name, timeout=60, **env):
        return bash(self.script(job, name), {'RUNNER_TEMP': self.temp, 'GITHUB_OUTPUT': os.path.join(self.temp, 'out'), **env}, self.work, timeout=timeout)

    def outputs(self):
        path = os.path.join(self.temp, 'out')
        return dict(line.split('=', 1) for line in open(path).read().splitlines()) if os.path.exists(path) else {}


class Verdict(Scratch):
    def verdict(self, gate, lane, plan, shard, count='', build_once='false', build='skipped'):
        return self.run_step('ci', VERDICT, GATE=gate, LANE=lane, PLAN=plan, SHARD=shard, COUNT=count, BUILD_ONCE=build_once, BUILD=build)

    def green(self, *args, **kw):
        done = self.verdict(*args, **kw)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def red(self, *args, said=None, **kw):
        done = self.verdict(*args, **kw)
        self.assertNotEqual(done.returncode, 0, 'the verdict passed: ' + done.stdout)
        if said:
            self.assertIn(said, done.stdout)

    def test_dev_is_the_lane_alone(self):
        self.green('dev', 'success', 'skipped', 'skipped')

    def test_dev_with_a_red_or_missing_lane_is_red(self):
        for lane in ('failure', 'cancelled', 'skipped', ''):
            with self.subTest(lane=lane):
                self.red('dev', lane, 'skipped', 'skipped', said='the lane did not succeed')

    def test_dev_that_ran_a_plan_or_shards_is_red(self):
        self.red('dev', 'success', 'success', 'skipped', said='the dev gate ran a plan or shards')
        self.red('dev', 'success', 'skipped', 'success', said='the dev gate ran a plan or shards')

    def test_test_main_and_uat_need_lane_plan_count_and_shards_all_green(self):
        for gate in ('test', 'uat'):
            with self.subTest(gate=gate):
                self.green(gate, 'success', 'success', 'success', count='24')

    def test_a_missing_or_red_piece_is_red_by_name(self):
        for gate in ('test', 'uat'):
            with self.subTest(gate=gate):
                self.red(gate, 'failure', 'success', 'success', count='3', said='the lane did not succeed')
                self.red(gate, 'success', 'failure', 'skipped', count='3', said='owes a shard plan')
                self.red(gate, 'success', 'skipped', 'skipped', count='', said='owes a shard plan')
                self.red(gate, 'success', 'success', 'failure', count='3', said='not every test shard succeeded')
                self.red(gate, 'success', 'success', 'cancelled', count='3', said='not every test shard succeeded')
                self.red(gate, 'success', 'success', 'skipped', count='3', said='not every test shard succeeded')

    def test_build_once_off_is_the_old_verdict_and_an_unset_build_counts_as_skipped(self):
        for gate in ('test', 'uat'):
            with self.subTest(gate=gate):
                self.green(gate, 'success', 'success', 'success', count='4', build_once='false', build='skipped')
                self.green(gate, 'success', 'success', 'success', count='4', build_once='false', build='')

    def test_build_once_off_with_a_build_job_that_ran_is_red(self):
        for build in ('success', 'failure', 'cancelled'):
            with self.subTest(build=build):
                self.red('test', 'success', 'success', 'success', count='4', build=build, said='build-once is off and the build job ran')

    def test_build_once_on_needs_a_green_build(self):
        for gate in ('test', 'uat'):
            with self.subTest(gate=gate):
                self.green(gate, 'success', 'success', 'success', count='4', build_once='true', build='success')

    def test_build_once_on_is_red_when_the_build_failed_was_cancelled_or_never_ran(self):
        for build in ('failure', 'cancelled', 'skipped', ''):
            with self.subTest(build=build):
                # the shards are green here on purpose: only the build can make this red, so a verdict that ignores it passes and fails the test
                self.red('test', 'success', 'success', 'success', count='4', build_once='true', build=build, said='build-once is on and the build job did not succeed')

    def test_the_dev_gate_that_ran_a_build_is_red(self):
        self.red('dev', 'success', 'skipped', 'skipped', build='success', said='the dev gate ran a plan or shards')

    def test_dev_with_build_once_on_and_skipped_build_is_green(self):
        self.green('dev', 'success', 'skipped', 'skipped', build_once='true', build='skipped')

    def test_a_plan_with_no_shards_is_red_even_when_everything_else_is_green(self):
        for count in ('', '0', 'x', '-1'):
            with self.subTest(count=count):
                self.red('test', 'success', 'success', 'success', count=count, said='has no shards')

    def test_a_red_lane_is_red_whatever_the_shards_say(self):
        self.red('test', 'failure', 'success', 'success', count='5')


class Plan(Scratch):
    def plan(self, command, base='test', other='', runners=TWO, cap='0', build_once='false', hosted='', budget='120', lane='15', shard_minutes='60'):
        env = {'BASE': base, 'COMMAND_TEST': command if base != 'uat' else other, 'COMMAND_UAT': command if base == 'uat' else other,
               'SHARD_RUNNERS': runners, 'MAX_SHARDS': cap, 'BUILD_ONCE': build_once,
               'HOSTED_RUNNER': hosted, 'HOSTED_BUDGET': budget, 'LANE_MINUTES': lane, 'SHARD_MINUTES': shard_minutes}
        return self.run_step('plan', PLAN, **env)

    def build_once_matrix(self, projects, build_once='true'):
        shards = [{'label': f'S{i}', 'project': p, 'filter': ''} for i, p in enumerate(projects)]
        return self.plan(f"printf '%s' '{json.dumps(shards)}'", build_once=build_once)

    def test_without_build_once_no_shard_names_a_bundle(self):
        done = self.build_once_matrix(['a/A.csproj', 'b/B.csproj'], build_once='false')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(all('bundle' not in m for m in json.loads(self.outputs()['matrix'])))

    def test_with_build_once_each_distinct_project_is_one_bundle_in_order_of_first_appearance(self):
        done = self.build_once_matrix(['a/A.csproj', 'b/B.csproj', 'a/A.csproj', 'c/C.csproj'])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual([m['bundle'] for m in json.loads(self.outputs()['matrix'])], ['p1', 'p2', 'p1', 'p3'])
        self.assertEqual(json.loads(self.outputs()['projects']), ['a/A.csproj', 'b/B.csproj', 'c/C.csproj'])

    def test_with_build_once_a_fifth_project_is_a_red_plan(self):
        done = self.build_once_matrix([f'd{i}/P{i}.csproj' for i in range(5)])
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('at most 4 projects', done.stdout + done.stderr)

    def test_with_build_once_a_project_that_is_not_a_plain_csproj_path_is_red(self):
        for project in ('a/A.vbproj', 'a/../A.csproj', '/abs/A.csproj', 'a b/A.csproj'):
            with self.subTest(project=project):
                done = self.build_once_matrix([project])
                self.assertNotEqual(done.returncode, 0)
                self.assertIn('plain .csproj path', done.stdout + done.stderr)

    def test_the_same_odd_project_is_fine_when_build_once_is_off(self):
        self.assertEqual(self.build_once_matrix(['a/A.vbproj'], build_once='false').returncode, 0)

    def mode(self, **env):
        base = {'MODE': 'token', 'TOOLS': '', 'DOWNLOAD': '', 'REBIND': '', 'DATA': '', 'BUILD_ONCE': 'false', 'BUNDLE': ''}
        return self.run_step('plan', 'Check the shard restore mode', **{**base, **env})

    def test_the_restore_mode_check_is_unchanged_with_build_once_off_whatever_the_bundle_script(self):
        self.assertEqual(self.mode().returncode, 0)
        self.assertEqual(self.mode(BUNDLE='../x').returncode, 0)
        self.assertNotEqual(self.mode(MODE='nope').returncode, 0)

    def test_build_once_needs_token_mode_and_a_plain_bundle_script(self):
        ok = 'infra/ci/test_output_bundle.py'
        self.assertEqual(self.mode(BUILD_ONCE='true', BUNDLE=ok).returncode, 0)
        done = self.mode(BUILD_ONCE='true', BUNDLE=ok, MODE='artifact', TOOLS='t', DOWNLOAD='d', REBIND='r')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("needs shard-restore 'token'", done.stdout + done.stderr)
        for bundle in ('', '../x.py', 'a/../x.py', 'a//x.py', './x.py', '/abs.py', 'a b.py', 'x' * 201):
            with self.subTest(bundle=bundle):
                self.assertNotEqual(self.mode(BUILD_ONCE='true', BUNDLE=bundle).returncode, 0)

    def test_a_valid_matrix_is_published_with_its_count(self):
        shards = [{'label': 'A', 'project': 'p.csproj', 'filter': 'FullyQualifiedName~X.'}, {'label': 'B', 'project': 'p.csproj', 'filter': ''}]
        done = self.plan(f"printf '%s' '{json.dumps(shards)}'")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        out = self.outputs()
        self.assertEqual([{k: v for k, v in m.items() if k != 'runner'} for m in json.loads(out['matrix'])], shards)
        self.assertEqual(out['count'], '2')

    def test_a_uat_pull_request_reads_the_uat_command_not_the_test_one(self):
        good = json.dumps([{'label': 'U', 'project': 'p.csproj', 'filter': ''}])
        done = self.plan(f"printf '%s' '{good}'", base='uat', other="printf '%s' '[]'")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.outputs()['count'], '1')

    def assert_red(self, command, said, base='test'):
        done = self.plan(command, base=base)
        self.assertNotEqual(done.returncode, 0, 'the plan passed: ' + done.stdout)
        self.assertIn(said, done.stdout + done.stderr)
        self.assertNotIn('matrix', self.outputs(), 'a red plan must publish no matrix')

    def test_no_command_is_red(self):
        self.assert_red('', 'owes test shards')
        self.assert_red('', 'owes test shards', base='uat')

    def test_an_empty_array_is_red(self):
        self.assert_red("echo '[]'", 'the plan is empty')

    def test_unreadable_json_is_red(self):
        self.assert_red("echo 'not json'", '')

    def test_a_bad_entry_is_red(self):
        self.assert_red('echo \'[{"label":"A","project":"p"}]\'', 'bad shard')
        self.assert_red('echo \'[{"label":"","project":"p","filter":""}]\'', 'bad shard')
        self.assert_red('echo \'[{"label":"A","project":"p","filter":1}]\'', 'bad shard')

    def test_duplicate_labels_are_red(self):
        entry = '{"label":"A","project":"p","filter":""}'
        self.assert_red(f"echo '[{entry},{entry}]'", 'duplicate shard labels')

    def test_a_failing_command_is_red_even_if_it_printed_a_matrix(self):
        self.assert_red('echo \'[{"label":"A","project":"p","filter":""}]\'; exit 3', '')


class ShardTest(Scratch):
    def fake_dotnet(self, total):
        bindir = os.path.join(self.root, 'bin')
        os.makedirs(bindir)
        path = os.path.join(bindir, 'dotnet')
        with open(path, 'w') as handle:
            handle.write(f'''#!/usr/bin/env bash
printf '%s\\n' "$*" > "{self.root}/dotnet-args"
out=""; while [ $# -gt 0 ]; do case "$1" in --results-directory) out="$2"; shift;; esac; shift; done
mkdir -p "$out"; printf '<TestRun><ResultSummary><Counters total="{total}" executed="{total}"/></ResultSummary></TestRun>' > "$out/Shard_1.trx"
''')
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        return bindir

    def run_test(self, total, label='Shard 1', filter_text='FullyQualifiedName~X.', build_once='false', project='p.csproj'):
        bindir = self.fake_dotnet(total)
        return self.run_step('shard', TEST, PATH=bindir + ':' + os.environ.get('PATH', '/usr/bin:/bin'), LABEL=label,
                             PROJECT=project, FILTER=filter_text, HANG='20m', BUILD_ONCE=build_once)

    def test_a_shard_that_ran_tests_passes(self):
        done = self.run_test(12)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('ran 12 test(s)', done.stdout)

    def test_a_filter_that_selects_nothing_fails_the_shard(self):
        done = self.run_test(0)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('selected no tests', done.stdout)

    def dotnet_args(self):
        return open(os.path.join(self.root, 'dotnet-args')).read()

    def test_without_build_once_the_shard_tests_the_project_without_building(self):
        self.assertEqual(self.run_test(5).returncode, 0)
        args = self.dotnet_args()
        self.assertTrue(args.startswith('test p.csproj --no-build --no-restore -c Release'), args)

    def test_with_build_once_the_shard_tests_the_unpacked_assembly_not_the_project(self):
        dll = os.path.join(self.work, 'src', 'T', 'bin', 'Release', 'net10.0', 'T.dll')
        os.makedirs(os.path.dirname(dll))
        open(dll, 'w').close()
        done = self.run_test(5, build_once='true', project='src/T/T.csproj')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        args = self.dotnet_args()
        self.assertTrue(args.startswith('test src/T/bin/Release/net10.0/T.dll'), args)
        self.assertNotIn('.csproj', args)

    def test_with_build_once_a_missing_assembly_fails_the_shard_before_dotnet_runs(self):
        done = self.run_test(5, build_once='true', project='src/T/T.csproj')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('is not there after the unpack', done.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.root, 'dotnet-args')))

    def test_with_build_once_a_filter_that_selects_nothing_still_fails_the_shard(self):
        dll = os.path.join(self.work, 'src', 'T', 'bin', 'Release', 'net10.0', 'T.dll')
        os.makedirs(os.path.dirname(dll))
        open(dll, 'w').close()
        done = self.run_test(0, build_once='true', project='src/T/T.csproj')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('selected no tests', done.stdout)

    def test_the_label_becomes_a_safe_file_name(self):
        done = self.run_test(3, label='E2E / 1 (a b)')
        self.assertEqual(done.returncode, 1, 'the fake writes Shard_1.trx, so a different safe name finds no TRX and fails')


class SelfHostedOnly(Shape):
    """v4: no GitHub-hosted runner, no default one."""

    def test_there_is_no_runner_input_and_the_three_runner_inputs_have_no_default(self):
        inputs = self.on['workflow_call']['inputs']
        self.assertNotIn('runner', inputs)
        for name in ('runner-heavy', 'runner-light', 'shard-runners'):
            self.assertEqual(inputs[name]['type'], 'string', name)
            self.assertIs(inputs[name]['required'], True, name)
            self.assertNotIn('default', inputs[name], name)

    def test_the_file_names_no_hosted_label_outside_comments(self):
        text = open(WORKFLOW, encoding='utf-8').read()
        code = '\n'.join(l for l in text.splitlines() if not l.lstrip().startswith('#'))
        # the refusal step's own message and the plan's pattern are the only places the words appear
        stripped = re.sub(r'\(\?<!\[A-Za-z0-9_\.-\]\)\(\?:ubuntu\|windows\|macos\).*', '', code)
        self.assertNotRegex(stripped, r'(?i)\b(ubuntu|macos|windows)-[0-9a-z.]+')
        self.assertNotIn('inputs.runner }}', code)

    def test_the_plan_checkout_holds_the_base_commit_and_keeps_no_credentials(self):
        # depth 2 = the merge commit plus its first parent (the base tip), so the caller's plan command can read a file from the base
        checkout = [s for s in self.jobs['plan']['steps'] if str(s.get('uses', '')).startswith('actions/checkout@')]
        self.assertEqual(len(checkout), 1)
        self.assertEqual(checkout[0]['with']['fetch-depth'], 2)
        self.assertIs(checkout[0]['with']['persist-credentials'], False)

    def test_every_job_routes_to_the_callers_runners(self):
        self.assertEqual(self.jobs['lane']['runs-on'], HOSTED_RUNS_ON)
        self.assertEqual(self.jobs['plan']['runs-on'], '${{ fromJSON(inputs.runner-light) }}')
        self.assertEqual(self.jobs['ci']['runs-on'], '${{ fromJSON(inputs.runner-light) }}')
        self.assertEqual(self.jobs['shard']['runs-on'], '${{ fromJSON(matrix.shard.runner) }}')

    def test_every_jobs_first_step_is_the_hosted_refusal(self):
        for name, job in self.jobs.items():
            self.assertEqual(job['steps'][0]['name'], REFUSE, name)

    def test_the_shard_timeout_defaults_to_sixty_minutes_and_the_hang_guard_is_on(self):
        self.assertEqual(self.on['workflow_call']['inputs']['shard-timeout-minutes']['default'], 60)
        self.assertEqual(self.jobs['shard']['timeout-minutes'], '${{ inputs.shard-timeout-minutes }}')
        self.assertIn('--blame-hang --blame-hang-timeout "$HANG"', [s for s in self.jobs['shard']['steps'] if s.get('name') == TEST][0]['run'])

    def test_the_object_cache_key_adds_the_architecture_off_x64_only(self):
        for job in ('lane', 'shard'):
            keys = [s['with']['key'] for s in self.jobs[job]['steps'] if s.get('id') == 'obj']
            self.assertEqual(len(keys), 1, job)
            self.assertIn("runner.arch != 'X64'", keys[0])
            self.assertIn("format('-{0}', runner.arch)", keys[0])

    def run_refusal(self, job, environment):
        scratch = tempfile.mkdtemp(prefix='pr-gate-v4-refuse-')
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        env = {'RUNNER_ENVIRONMENT': environment} if environment is not None else {}
        return bash(self.step(job, REFUSE)['run'], env, scratch)

    def test_the_refusal_passes_self_hosted_and_fails_hosted_or_unknown(self):
        for job in self.jobs:
            with self.subTest(job=job):
                self.assertEqual(self.run_refusal(job, 'self-hosted').returncode, 0)
                for bad in ('github-hosted', '', None, 'Self-Hosted'):
                    done = self.run_refusal(job, bad)
                    self.assertEqual(done.returncode, 1, f'{job} {bad!r}: ' + done.stdout)
                    self.assertIn('no GitHub-hosted runner', done.stdout)


def evaluate(expression, **names):
    """Evaluate a workflow expression made of ==, !=, &&, ||, string literals, fromJSON, format and the names in `names`."""
    py = re.sub(r"^\$\{\{\s*|\s*\}\}$", '', expression.strip())
    py = py.replace('&&', ' and ').replace('||', ' or ')
    for dotted, var in (('github.event_name', 'EVENT'), ('github.base_ref', 'BASE'), ('needs.plan.outputs.hosted', 'PLAN_HOSTED'),
                        ('inputs.hosted-promotion-runner', 'HOSTED_RUNNER'), ('inputs.runner-heavy', 'HEAVY')):
        py = py.replace(dotted, var)
    return eval(py, {'__builtins__': {}, 'fromJSON': json.loads, 'format': lambda f, *a: f.format(*a)}, names)


class HostedPromotion(Scratch):
    """ThruuAi/.github#32: hosted runners for a promotion pull request, opt-in, within a budget; the refusal stays everywhere else."""

    def setUp(self):
        super().setUp()
        doc = load()
        self.inputs = (doc.get('on') or doc.get(True))['workflow_call']['inputs']

    def refusal(self, job):
        return [s for s in self.jobs[job]['steps'] if s.get('name') == REFUSE][0]

    def run_refusal(self, job, environment, ok=None):
        env = {'RUNNER_ENVIRONMENT': environment}
        if ok is not None:
            env['HOSTED_OK'] = ok
        return bash(self.refusal(job)['run'], env, self.work)

    def test_the_two_inputs_are_optional_and_off_by_default(self):
        self.assertEqual((self.inputs['hosted-promotion-runner']['type'], self.inputs['hosted-promotion-runner']['required'], self.inputs['hosted-promotion-runner']['default']), ('string', False, ''))
        self.assertEqual((self.inputs['hosted-promotion-budget-minutes']['type'], self.inputs['hosted-promotion-budget-minutes']['required'], self.inputs['hosted-promotion-budget-minutes']['default']), ('number', False, 120))

    def test_the_allowance_is_one_expression_in_the_four_jobs_that_may_run_hosted(self):
        texts = {self.refusal(job)['env']['HOSTED_OK'] for job in HOSTED_JOBS}
        self.assertEqual(len(texts), 1)
        for job in ('plan', 'feed', 'ci'):
            self.assertNotIn('env', self.refusal(job), job)
            self.assertNotIn('github-hosted', self.refusal(job)['run'], job)

    def test_the_allowance_holds_only_for_a_promotion_pull_request_with_the_input_set(self):
        expression = self.refusal('lane')['env']['HOSTED_OK']
        table = [('pull_request', 'test', HOSTED, 'true'), ('pull_request', 'uat', HOSTED, 'true'), ('pull_request', 'main', HOSTED, 'true'),
                 ('pull_request', 'test', '', 'false'), ('pull_request', 'dev', HOSTED, 'false'), ('pull_request', '', HOSTED, 'false'),
                 ('pull_request', 'feature-x', HOSTED, 'false'), ('push', 'test', HOSTED, 'false'), ('schedule', '', HOSTED, 'false'),
                 ('workflow_dispatch', 'main', HOSTED, 'false'), ('push', 'uat', HOSTED, 'false')]
        for event, base, runner, want in table:
            with self.subTest(event=event, base=base, runner=runner):
                self.assertEqual(evaluate(expression, EVENT=event, BASE=base, HOSTED_RUNNER=runner), want)

    def test_a_dev_pull_request_with_the_input_set_still_refuses_a_hosted_runner(self):
        ok = evaluate(self.refusal('lane')['env']['HOSTED_OK'], EVENT='pull_request', BASE='dev', HOSTED_RUNNER=HOSTED)
        for job in HOSTED_JOBS:
            with self.subTest(job=job):
                done = self.run_refusal(job, 'github-hosted', ok)
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertIn('no GitHub-hosted runner', done.stdout)

    def test_a_test_uat_or_main_pull_request_with_the_input_set_allows_a_hosted_runner(self):
        for base in ('test', 'uat', 'main'):
            ok = evaluate(self.refusal('shard')['env']['HOSTED_OK'], EVENT='pull_request', BASE=base, HOSTED_RUNNER=HOSTED)
            for job in HOSTED_JOBS:
                with self.subTest(job=job, base=base):
                    done = self.run_refusal(job, 'github-hosted', ok)
                    self.assertEqual(done.returncode, 0, done.stdout)
                    self.assertIn('promotion runner', done.stdout)

    def test_the_allowance_needs_the_exact_true_and_the_exact_hosted_environment(self):
        for job in HOSTED_JOBS:
            for environment, ok in (('github-hosted', None), ('github-hosted', ''), ('github-hosted', 'false'), ('github-hosted', 'TRUE'), ('github-hosted', '1'),
                                    ('Github-Hosted', 'true'), ('', 'true'), ('unknown', 'true')):
                with self.subTest(job=job, environment=environment, ok=ok):
                    self.assertEqual(self.run_refusal(job, environment, ok).returncode, 1)
            self.assertEqual(self.run_refusal(job, 'self-hosted', 'false').returncode, 0)

    def test_the_plan_the_feed_job_and_the_verdict_never_run_hosted_even_when_allowed(self):
        for job in ('plan', 'feed', 'ci'):
            with self.subTest(job=job):
                done = self.run_refusal(job, 'github-hosted', 'true')
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertEqual(self.run_refusal(job, 'self-hosted', 'true').returncode, 0)

    def test_the_lane_and_the_build_run_hosted_only_when_the_plan_said_so(self):
        for job in ('lane', 'build'):
            expression = self.jobs[job]['runs-on']
            cases = [(dict(PLAN_HOSTED='true', HOSTED_RUNNER=HOSTED, HEAVY=json.dumps(WSL)), [HOSTED]),
                     (dict(PLAN_HOSTED='false', HOSTED_RUNNER=HOSTED, HEAVY=json.dumps(WSL)), WSL),
                     (dict(PLAN_HOSTED='', HOSTED_RUNNER=HOSTED, HEAVY=json.dumps(WSL)), WSL)]     # a dev pull request: the plan is skipped
            for names, want in cases:
                with self.subTest(job=job, names=names):
                    self.assertEqual(evaluate(expression, **names), want)

    def test_the_lane_waits_for_the_plan_and_build_but_still_runs_when_skipped_or_failed(self):
        self.assertEqual(self.jobs['lane']['needs'], ['plan', 'build'])
        self.assertEqual(self.jobs['lane']['if'], '${{ !cancelled() }}')

    def test_the_shards_follow_the_planned_runner_and_the_plan_stays_self_hosted(self):
        self.assertEqual(self.jobs['shard']['runs-on'], '${{ fromJSON(matrix.shard.runner) }}')
        self.assertEqual(self.jobs['shard-feed']['runs-on'], '${{ fromJSON(matrix.shard.runner) }}')
        for job in ('plan', 'ci'):
            self.assertEqual(self.jobs[job]['runs-on'], '${{ fromJSON(inputs.runner-light) }}')
        self.assertEqual(self.jobs['feed']['runs-on'], '${{ fromJSON(inputs.runner-heavy) }}')

    def test_the_plan_publishes_its_decision_and_the_verdict_reads_it(self):
        self.assertEqual(sorted(k for k in self.jobs['plan']['outputs'] if k in ('hosted', 'estimate', 'budget')), ['budget', 'estimate', 'hosted'])
        env = [s for s in self.jobs['ci']['steps'] if s.get('name') == MINUTES_STEP][0]['env']
        self.assertEqual((env['HOSTED'], env['ESTIMATE'], env['BUDGET']), ('${{ needs.plan.outputs.hosted }}', '${{ needs.plan.outputs.estimate }}', '${{ needs.plan.outputs.budget }}'))

    def test_every_hosted_job_notes_its_start_and_records_and_uploads_its_minutes_per_attempt(self):
        for job in HOSTED_JOBS:
            names = [s['name'] for s in self.jobs[job]['steps']]
            with self.subTest(job=job):
                self.assertEqual(names[:2], [REFUSE, START])
                self.assertEqual(names[-2:], [RECORD, UPLOAD_MINUTES])
                upload = self.jobs[job]['steps'][-1]
                self.assertIn('github.run_attempt', upload['with']['name'])
                for step in self.jobs[job]['steps'][-2:] + [self.jobs[job]['steps'][1]]:
                    self.assertIn("runner.environment == 'github-hosted'", step['if'])
                for step in self.jobs[job]['steps'][-2:]:
                    self.assertIn('always()', step['if'])
        for job in ('plan', 'feed', 'ci'):
            self.assertNotIn(RECORD, [s['name'] for s in self.jobs[job]['steps']])

    def test_the_minutes_steps_run_always_and_can_never_change_the_verdict(self):
        steps = [s for s in self.jobs['ci']['steps'] if s['name'] in (MINUTES_STEP, 'Receive the hosted minutes of every job')]
        self.assertEqual(len(steps), 2)
        for step in steps:
            self.assertEqual(step['if'], '${{ always() }}', step['name'])
            self.assertIs(step.get('continue-on-error'), True, step['name'])
        names = [s['name'] for s in self.jobs['ci']['steps']]
        self.assertEqual(names[:2], [REFUSE, VERDICT])
        self.assertEqual(names[-1], MINUTES_STEP)

    def test_the_verdict_job_asks_for_no_new_permission(self):
        self.assertEqual(self.jobs['ci']['permissions'], {'contents': 'read'})
        self.assertNotIn('pull-requests', json.dumps(self.jobs['ci']))

    # the start note and the record step, RUN
    def test_the_start_note_writes_a_timestamp(self):
        for job in HOSTED_JOBS:
            with self.subTest(job=job):
                self.assertEqual(self.run_step(job, START).returncode, 0)
                self.assertRegex(open(os.path.join(self.temp, 'hosted-job-start')).read().strip(), r'^\d{10}$')

    def record(self, job, start_offset=None, key='lane', raw=None):
        import time
        if raw is not None:
            open(os.path.join(self.temp, 'hosted-job-start'), 'w').write(raw)
        elif start_offset is not None:
            open(os.path.join(self.temp, 'hosted-job-start'), 'w').write(str(int(time.time()) - start_offset))
        return self.run_step(job, RECORD, JOB_KEY=key)

    def minutes_files(self):
        folder = os.path.join(self.temp, 'hosted-minutes')
        return {f: open(os.path.join(folder, f)).read() for f in sorted(os.listdir(folder))}

    def test_the_record_rounds_up_to_whole_minutes_and_never_reports_zero(self):
        for offset, want in ((0, 1), (1, 1), (60, 1), (61, 2), (119, 2), (125, 3), (600, 10)):
            with self.subTest(offset=offset):
                self.setUp()
                done = self.record('lane', offset)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertEqual(self.minutes_files()['lane.tsv'], f'lane\t{want}\n')

    def test_the_record_survives_a_missing_or_garbled_start_and_a_start_in_the_future(self):
        for kwargs in ({}, {'raw': 'x'}, {'raw': ''}, {'start_offset': -5000}):
            with self.subTest(kwargs=kwargs):
                self.setUp()
                self.assertEqual(self.record('build', key='build', **kwargs).returncode, 0)
                self.assertEqual(self.minutes_files()['build.tsv'], 'build\t1\n')

    def test_a_shard_label_becomes_a_safe_artifact_name_and_a_one_line_record(self):
        for job in ('shard', 'shard-feed'):
            self.setUp()
            done = self.record(job, 130, key='E2E / 1 (a\tb)')
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertEqual(self.outputs()['safe'], 'E2E___1__a_b_')
            self.assertEqual(self.minutes_files(), {'E2E___1__a_b_.tsv': 'E2E / 1 (ab)\t3\n'})

    # the verdict's minutes, RUN
    def write_minutes(self, **files):
        folder = os.path.join(self.temp, 'hosted-minutes')
        os.makedirs(folder, exist_ok=True)
        for name, text in files.items():
            open(os.path.join(folder, name), 'w').write(text)

    def minutes(self, hosted='true', estimate='20', budget='120'):
        summary = os.path.join(self.temp, 'summary.md')
        done = self.run_step('ci', MINUTES_STEP, HOSTED=hosted, ESTIMATE=estimate, BUDGET=budget, MINUTES_DIR=os.path.join(self.temp, 'hosted-minutes'), GITHUB_STEP_SUMMARY=summary)
        return done, (open(summary).read() if os.path.exists(summary) else '')

    def test_the_verdict_reports_the_sum_of_every_jobs_minutes_on_the_summary_and_as_a_notice(self):
        self.write_minutes(**{'lane.tsv': 'lane\t12\n', 'build.tsv': 'build\t7\n', 'S1.tsv': 'S1\t30\n', 'S2.tsv': 'S2\t5\n'})
        done, summary = self.minutes(estimate='60')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('hosted runner minutes: 54 across 4 job record(s) (estimate 60, budget 120)', done.stdout)
        self.assertIn('::notice::hosted runner minutes: 54', done.stdout)
        for row in ('| lane | 12 |', '| build | 7 |', '| S1 | 30 |', '| S2 | 5 |'):
            self.assertIn(row, summary)
        self.assertNotIn('::warning::', done.stdout)

    def test_the_verdict_sums_the_attempts_of_a_rerun_too(self):
        self.write_minutes(**{'a1.tsv': 'S1\t30\n', 'a2.tsv': 'S1\t8\n'})
        done, _ = self.minutes()
        self.assertIn('hosted runner minutes: 38 across 2 job record(s)', done.stdout)

    def test_the_verdict_warns_when_the_actual_minutes_pass_the_budget(self):
        self.write_minutes(**{'S1.tsv': 'S1\t100\n', 'S2.tsv': 'S2\t30\n'})
        done, _ = self.minutes(budget='120')
        self.assertEqual(done.returncode, 0)
        self.assertIn('::warning::the run used 130 hosted runner minutes, over the budget of 120', done.stdout)
        self.write_minutes(**{'S2.tsv': 'S2\t20\n'})
        done, _ = self.minutes(budget='120')
        self.assertNotIn('::warning::', done.stdout)
        done, _ = self.minutes(budget='')
        self.assertEqual(done.returncode, 0)

    def test_a_run_with_no_hosted_job_says_so_and_writes_no_summary(self):
        done, summary = self.minutes(hosted='false')
        self.assertEqual(done.returncode, 0)
        self.assertIn('every job of this run was self-hosted', done.stdout)
        self.assertEqual(summary, '')

    def test_a_hosted_plan_with_no_records_is_a_warning_not_a_silence(self):
        done, summary = self.minutes(hosted='true')
        self.assertEqual(done.returncode, 0)
        self.assertIn('no job recorded its minutes', done.stdout)
        self.assertIn('0 across 0', done.stdout)

    def test_garbled_records_are_ignored(self):
        self.write_minutes(**{'ok.tsv': 'ok\t4\n', 'bad.tsv': 'bad\tx\nworse\t-3\nnone\n\t\n'})
        done, _ = self.minutes()
        self.assertIn('hosted runner minutes: 4 across 1 job record(s)', done.stdout)


class HostedPlan(Plan):
    def matrix(self, minutes):
        return json.dumps([{'label': f'S{i}', 'project': 'p.csproj', 'filter': '', **({} if m is None else {'minutes': m})} for i, m in enumerate(minutes)])

    def go(self, minutes, **kw):
        done = self.plan(f"printf '%s' '{self.matrix(minutes)}'", **kw)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        out = self.outputs()
        return [json.loads(m['runner']) for m in json.loads(out['matrix'])], out, done.stdout

    def test_off_by_default_the_shards_stay_on_the_callers_runners(self):
        runners, out, _ = self.go([10, 10, 10, 10])
        self.assertEqual(runners, [WSL, OCI, WSL, OCI])
        self.assertEqual(out['hosted'], 'false')

    def test_a_test_base_pull_request_with_the_input_and_a_fitting_estimate_uses_the_hosted_runner(self):
        for base in ('test', 'uat', 'main'):
            with self.subTest(base=base):
                self.setUp()
                runners, out, said = self.go([20, 20, 20], base=base, hosted=HOSTED)
                self.assertEqual(runners, [[HOSTED]] * 3)
                self.assertEqual((out['hosted'], out['estimate'], out['budget']), ('true', '75', '120'))   # the lane's 15 plus 3 x 20
                self.assertIn('hosted promotion runner', said)

    def test_an_estimate_over_the_budget_falls_back_to_the_self_hosted_runners_with_a_notice(self):
        runners, out, said = self.go([40, 40, 40], hosted=HOSTED, budget='120')   # 15 + 120 = 135
        self.assertEqual(runners, [WSL, OCI, WSL])
        self.assertEqual((out['hosted'], out['estimate']), ('false', '135'))
        self.assertIn('::notice::hosted promotion runner not used: the estimate of 135 runner-minute(s) is over the budget of 120', said)

    def test_the_budget_is_at_most_not_less_than(self):
        self.assertEqual(self.go([35, 35, 35], hosted=HOSTED, budget='120')[1]['hosted'], 'true')    # 15 + 105 = 120
        self.setUp()
        self.assertEqual(self.go([35, 35, 36], hosted=HOSTED, budget='120')[1]['hosted'], 'false')   # 121

    def test_the_budget_is_the_callers_and_defaults_to_120(self):
        self.assertEqual(self.go([50, 50], hosted=HOSTED, budget='100')[1]['hosted'], 'false')
        self.setUp()
        self.assertEqual(self.go([50, 50], hosted=HOSTED, budget='115')[1]['hosted'], 'true')
        self.setUp()
        self.assertEqual(self.go([50, 50], hosted=HOSTED, budget='')[1]['budget'], '120')

    def test_a_dev_or_other_base_with_the_input_set_never_uses_hosted(self):
        for base in ('dev', 'feature-x', ''):
            with self.subTest(base=base):
                self.setUp()
                runners, out, said = self.go([1, 1], base=base, hosted=HOSTED)
                self.assertEqual(runners, [WSL, OCI])
                self.assertEqual(out['hosted'], 'false')
                self.assertNotIn('promotion runner', said)

    def test_a_shard_that_gives_no_minutes_counts_at_the_shard_timeout_so_an_unmeasured_plan_never_goes_hosted(self):
        runners, out, _ = self.go([None, None], hosted=HOSTED, shard_minutes='60')   # 15 + 120 = 135
        self.assertEqual((out['hosted'], out['estimate']), ('false', '135'))
        self.setUp()
        self.assertEqual(self.go([None, None], hosted=HOSTED, shard_minutes='50')[1]['hosted'], 'true')   # 15 + 100

    def test_minutes_are_rounded_up_per_shard_the_way_hosted_minutes_are_billed(self):
        _, out, _ = self.go([0.2, 0.2, 0.2], hosted=HOSTED)
        self.assertEqual(out['estimate'], '18')   # 15 + 3 x 1

    def test_build_once_counts_the_build_job_at_the_lane_timeout_too(self):
        _, out, _ = self.go([10], hosted=HOSTED, build_once='true')
        self.assertEqual(out['estimate'], '40')   # 15 + 15 + 10
        self.setUp()
        _, out, _ = self.go([10], hosted=HOSTED, build_once='true', lane='20')
        self.assertEqual(out['estimate'], '50')

    def test_the_minutes_never_reach_the_matrix(self):
        self.go([5, 5], hosted=HOSTED)
        self.assertTrue(all('minutes' not in m for m in json.loads(self.outputs()['matrix'])))

    def test_a_hosted_choice_still_validates_the_self_hosted_fallback(self):
        done = self.plan(f"printf '%s' '{self.matrix([1])}'", hosted=HOSTED, runners=json.dumps([['ubuntu-24.04']]))
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('shard-runners entry', done.stdout + done.stderr)

    def test_the_hosted_runner_must_be_one_hosted_label(self):
        for label in ('self-hosted', 'Linux', 'ubuntu-24.04,self-hosted', 'ubuntu-24.04 self-hosted', '["ubuntu-24.04"]', 'pr-heavy'):
            with self.subTest(label=label):
                self.setUp()
                done = self.plan(f"printf '%s' '{self.matrix([1])}'", hosted=label)
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertIn('not a single GitHub-hosted runner label', done.stdout + done.stderr)
                self.assertNotIn('matrix', self.outputs())

    def test_a_bad_minutes_value_or_budget_is_a_red_plan(self):
        for minutes in ('"x"', '-1', 'true', 'NaN', 'Infinity', '[1]', 'null'):
            with self.subTest(minutes=minutes):
                self.setUp()
                done = self.plan('echo \'[{"label":"A","project":"p","filter":"","minutes":%s}]\'' % minutes, hosted=HOSTED)
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertIn('bad shard', done.stdout + done.stderr)
        for budget in ('x', '-5', 'NaN'):
            with self.subTest(budget=budget):
                self.setUp()
                done = self.plan(f"printf '%s' '{self.matrix([1])}'", hosted=HOSTED, budget=budget)
                self.assertNotEqual(done.returncode, 0, done.stdout)

    def test_an_unknown_shard_key_is_still_a_bad_shard(self):
        done = self.plan('echo \'[{"label":"A","project":"p","filter":"","extra":1}]\'')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('bad shard', done.stdout + done.stderr)

    def test_an_old_caller_without_the_new_inputs_gets_the_old_plan(self):
        env = {'BASE': 'test', 'COMMAND_TEST': f"printf '%s' '{self.matrix([None, None])}'", 'COMMAND_UAT': '', 'SHARD_RUNNERS': TWO, 'MAX_SHARDS': '0', 'BUILD_ONCE': 'false'}
        done = self.run_step('plan', PLAN, **env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual([json.loads(m['runner']) for m in json.loads(self.outputs()['matrix'])], [WSL, OCI])
        self.assertEqual(self.outputs()['hosted'], 'false')


class SelfHostedPlan(Plan):
    ONE = "printf '%s' '[{\"label\":\"%s\",\"project\":\"p\",\"filter\":\"\"}]'"

    def matrix(self, count):
        return json.dumps([{'label': f'S{i}', 'project': 'p.csproj', 'filter': ''} for i in range(count)])

    def runners_of(self, count, runners=TWO, cap='0'):
        done = self.plan(f"printf '%s' '{self.matrix(count)}'", runners=runners, cap=cap)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return [json.loads(m['runner']) for m in json.loads(self.outputs()['matrix'])]

    def test_two_runner_sets_split_the_shards_in_half_round_robin(self):
        got = self.runners_of(8)
        self.assertEqual(got, [WSL, OCI] * 4)

    def test_an_odd_count_gives_the_first_set_the_extra_shard(self):
        got = self.runners_of(5)
        self.assertEqual((got.count(WSL), got.count(OCI)), (3, 2))

    def test_repeating_a_set_weights_it(self):
        got = self.runners_of(6, runners=json.dumps([WSL, OCI, OCI]))
        self.assertEqual((got.count(WSL), got.count(OCI)), (2, 4))

    def test_one_runner_set_takes_every_shard(self):
        self.assertEqual(self.runners_of(3, runners=json.dumps([OCI])), [OCI] * 3)

    def assert_runners_red(self, runners, said):
        done = self.plan(f"printf '%s' '{self.matrix(2)}'", runners=runners)
        self.assertNotEqual(done.returncode, 0, 'the plan passed: ' + done.stdout)
        self.assertIn(said, done.stdout + done.stderr)
        self.assertNotIn('matrix', self.outputs(), 'a red plan must publish no matrix')

    def test_a_hosted_shard_runner_is_red(self):
        for entry in (['ubuntu-24.04'], ['self-hosted', 'ubuntu-latest'], ['self-hosted', 'macos-14'], ['windows-2025', 'self-hosted']):
            with self.subTest(entry=entry):
                self.assert_runners_red(json.dumps([WSL, entry]), 'shard-runners entry')

    def test_the_tst_deployment_host_is_never_a_shard_runner(self):
        for entry in (['self-hosted', 'Linux', 'ARM64', 'tst-deploy', 'oci-linux'], ['self-hosted', 'oci-linux'], ['self-hosted', 'tst-deploy']):
            with self.subTest(entry=entry):
                self.assert_runners_red(json.dumps([WSL, entry]), 'tst deployment host')

    def test_an_entry_that_does_not_name_self_hosted_is_red(self):
        self.assert_runners_red(json.dumps([['Linux', 'X64']]), 'does not name self-hosted')

    def test_no_default_shard_runner_exists(self):
        for runners, said in (('', ''), ('[]', 'no default runner'), ('not json', ''), ('"ubuntu-24.04"', ''), ('[[]]', 'non-empty array'), ('[["self-hosted",1]]', 'non-empty array'), ('["self-hosted"]', 'non-empty array')):
            with self.subTest(runners=runners):
                self.assert_runners_red(runners, said)

    def test_the_cap_on_the_fan_out_is_enforced(self):
        self.assertEqual(len(self.runners_of(8, cap='8')), 8)
        done = self.plan(f"printf '%s' '{self.matrix(9)}'", cap='8')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('over the cap of 8', done.stdout + done.stderr)

    def test_a_cap_of_zero_means_no_cap(self):
        self.assertEqual(len(self.runners_of(40, cap='0')), 40)


NORMALISE = 'Normalise file times against the cached tree'
OLD = 950000000   # 2000-01-01 is 946684800; a file stamped "now" is far above this


class SdkTimes(Scratch):
    """The lane's normalise step, run over a scratch repository with a fake SDK install."""

    def setUp(self):
        super().setUp()
        env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}

        def git(*args):
            subprocess.run(['git', *args], cwd=self.work, env=env, check=True, capture_output=True)
        git('init', '-q')
        os.makedirs(os.path.join(self.work, '.github', 'ci'))
        with open(os.path.join(self.work, '.github', 'ci', 'normalise-mtimes.sh'), 'w') as handle:
            handle.write('exit 0\n')   # the repository's own script is not under test here
        git('add', '-A')
        git('commit', '-q', '-m', 'base')
        with open(os.path.join(self.work, 'x.txt'), 'w') as handle:
            handle.write('x\n')
        git('add', '-A')
        git('commit', '-q', '-m', 'head')
        self.sdk = os.path.join(self.temp, 'dotnet')
        self.targets = os.path.join(self.sdk, 'sdk', '10.0.101', 'Microsoft.Common.targets')
        os.makedirs(os.path.dirname(self.targets))
        with open(self.targets, 'w') as handle:
            handle.write('<Project/>')

    def manifest(self):
        os.makedirs(os.path.join(self.work, '.ci-cache'))
        with open(os.path.join(self.work, '.ci-cache', 'tree-manifest.txt'), 'w') as handle:
            handle.write('100644 0000000000000000000000000000000000000000 0\tx.txt\n')

    def normalise(self, pinned='true', root=None):
        return self.run_step('lane', NORMALISE, PINNED=pinned, DOTNET_ROOT=self.sdk if root is None else root)

    def test_the_pinned_sdk_install_is_stamped_old(self):
        self.manifest()
        done = self.normalise()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertLess(os.path.getmtime(self.targets), OLD)

    def test_a_cold_build_touches_nothing(self):
        done = self.normalise()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertGreater(os.path.getmtime(self.targets), OLD)

    def test_an_unpinned_run_leaves_the_images_sdk_alone(self):
        self.manifest()
        done = self.normalise(pinned='false')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertGreater(os.path.getmtime(self.targets), OLD)

    def test_an_sdk_outside_the_runner_temp_is_never_touched(self):
        self.manifest()
        outside = os.path.join(self.root, 'usr-share-dotnet')
        os.makedirs(outside)
        keep = os.path.join(outside, 'dotnet')
        with open(keep, 'w') as handle:
            handle.write('x')
        done = self.normalise(root=outside)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertGreater(os.path.getmtime(keep), OLD)

    def test_a_root_that_only_shares_the_temp_prefix_is_not_the_temp(self):
        self.manifest()
        sibling = self.temp + '-other'
        os.makedirs(sibling)
        keep = os.path.join(sibling, 'dotnet')
        with open(keep, 'w') as handle:
            handle.write('x')
        done = self.normalise(root=sibling)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertGreater(os.path.getmtime(keep), OLD)


PACK_LANE = "Pack the lane test projects' compiled output"
UPLOAD_LANE = 'Upload lane test bundle'
BUILD_GATE = 'Require a green build (build-once)'
RECEIVE_LANE = 'Receive the compiled lane test projects (build-once)'
UNPACK_LANE = 'Unpack the lane test projects under this workspace (build-once)'
LANE_TESTS = 'Tests (unit, then RLS slice)'
LANE_INT_TESTS = 'Integration tests (filtered)'
STATIC_RESULT = 'Static checks (result)'


def eval_step_if(expression, **names):
    """Evaluate a step `if:` made of ==, !=, &&, ||, !, parentheses, string literals and the context keys in `names`."""
    py = re.sub(r"^\$\{\{\s*|\s*\}\}$", '', expression.strip())
    py = py.replace('&&', ' and ').replace('||', ' or ')
    py = re.sub(r'!(?!=)', ' not ', py)
    for dotted, var in (
        ('steps.scope.outputs.skip', 'SKIP'),
        ('steps.build-gate.outcome', 'BUILD_GATE_OUTCOME'),
        ('inputs.incremental', 'INCREMENTAL'),
        ('inputs.build-once', 'BUILD_ONCE'),
        ('inputs.static-checks-background', 'STATIC_BG'),
        ('inputs.static-checks', 'STATIC_CHECKS'),
        ('env.GATE', 'GATE'),
    ):
        py = py.replace(dotted, var)
    return bool(eval(py, {'__builtins__': {}, 'cancelled': lambda: names.get('CANCELLED', False)}, names))


class LaneBuildOnceShape(Shape):
    """ThruuAi/sm360#4530: under build-once, `build` also packs the lane's test projects and `lane` reuses them."""

    def test_build_packs_and_uploads_the_lane_test_bundle_without_the_token(self):
        names = [s.get('name') for s in self.jobs['build']['steps']]
        pack = self.step('build', PACK_LANE)
        upload = self.step('build', UPLOAD_LANE)
        self.assertEqual(pack.get('id'), 'pack-lane')
        self.assertLess(names.index('Build (Release, the whole solution, once)'), names.index(PACK_LANE))
        self.assertLess(names.index(PACK_LANE), names.index(UPLOAD_LANE))
        for step in (pack, upload):
            text = json.dumps(step)
            self.assertNotIn('GH_PACKAGES_TOKEN', text)
            self.assertNotIn('secrets.', text)
        self.assertEqual(upload['uses'], 'actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02')
        self.assertNotIn('if', upload)
        self.assertEqual(upload['with']['name'], 'testbin-${{ github.run_id }}-lane')
        self.assertEqual(upload['with']['path'], '${{ runner.temp }}/bundles-lane')
        self.assertNotIn('run_attempt', upload['with']['name'])
        self.assertIs(upload['with'].get('overwrite'), True)
        self.assertEqual(upload['with']['if-no-files-found'], 'error')
        self.assertEqual(upload['with']['retention-days'], 1)
        self.assertEqual(upload['with']['compression-level'], 0)

    def test_lane_needs_plan_and_build_and_fails_explicitly_never_skipped_when_build_fails(self):
        lane = self.jobs['lane']
        self.assertEqual(lane['needs'], ['plan', 'build'])
        # Never gate the job on `needs.build.result == 'success'`: a failed build would skip `lane` (skipped-and-green).
        self.assertEqual(lane['if'], '${{ !cancelled() }}')
        names = [s.get('name') for s in lane['steps']]
        self.assertEqual(names[2], BUILD_GATE)
        gate = self.step('lane', BUILD_GATE)
        self.assertEqual(gate.get('id'), 'build-gate')
        self.assertEqual(gate['env']['BUILD_RESULT'], '${{ needs.build.result }}')
        self.assertEqual(gate['env']['PLAN_RESULT'], '${{ needs.plan.result }}')
        for g, bo, want in (
            ('dev', False, False),
            ('dev', True, False),
            ('test', False, False),
            ('uat', False, False),
            ('test', True, True),
            ('uat', True, True),
        ):
            with self.subTest(gate=g, build_once=bo):
                self.assertEqual(eval_step_if(gate['if'], GATE=g, BUILD_ONCE=bo), want)

    def test_lane_skips_compile_and_cache_steps_only_under_build_once_off_dev_and_unpacks_instead(self):
        compile_steps = (
            'NuGet packages (restore from the dev cache)',
            'Compiled output (restore obj/ from dev)',
            'Normalise file times against the cached tree',
            'Restore',
            'Build (Release)',
        )
        for name in compile_steps:
            cond = self.step('lane', name)['if']
            for g, bo, want in (
                ('dev', False, True),
                ('dev', True, True),
                ('test', False, True),
                ('uat', False, True),
                ('test', True, False),
                ('uat', True, False),
            ):
                with self.subTest(step=name, gate=g, build_once=bo):
                    self.assertEqual(eval_step_if(cond, SKIP='false', INCREMENTAL=True, GATE=g, BUILD_ONCE=bo), want)
                    self.assertFalse(eval_step_if(cond, SKIP='true', INCREMENTAL=True, GATE=g, BUILD_ONCE=bo))
            if name not in ('Restore', 'Build (Release)'):
                self.assertFalse(eval_step_if(cond, SKIP='false', INCREMENTAL=False, GATE='dev', BUILD_ONCE=False))

        receive = self.step('lane', RECEIVE_LANE)
        unpack = self.step('lane', UNPACK_LANE)
        self.assertEqual(receive['uses'], 'actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093')
        self.assertEqual(receive['with']['name'], 'testbin-${{ github.run_id }}-lane')
        self.assertEqual(receive['with']['path'], '${{ runner.temp }}/lane-bundle')
        for step in (receive, unpack):
            for g, bo, want in (
                ('dev', False, False),
                ('dev', True, False),
                ('test', False, False),
                ('uat', False, False),
                ('test', True, True),
                ('uat', True, True),
            ):
                with self.subTest(step=step['name'], gate=g, build_once=bo):
                    self.assertEqual(eval_step_if(step['if'], SKIP='false', GATE=g, BUILD_ONCE=bo), want)
                    self.assertFalse(eval_step_if(step['if'], SKIP='true', GATE=g, BUILD_ONCE=bo))

        names = [s.get('name') for s in self.jobs['lane']['steps']]
        self.assertLess(names.index('Build (Release)'), names.index(RECEIVE_LANE))
        self.assertLess(names.index(RECEIVE_LANE), names.index(UNPACK_LANE))
        self.assertLess(names.index(UNPACK_LANE), names.index(LANE_TESTS))

    def test_lane_preserves_non_compile_checks_and_gains_no_new_secret_or_permission(self):
        for name in ('Docs-only change', 'Static checks', 'Select tests',
                     'Code style (changed files)',
                     'Upload test results (failure only)',
                     'Pinned .NET SDK (the version global.json names, same install path on every runner)',
                     '.NET SDK from the image (must satisfy global.json)',
                     'Setup .NET (SDK from global.json, NuGet cache)'):
            cond = str(self.step('lane', name).get('if', ''))
            self.assertNotIn('build-once', cond, name)

        static_res = self.step('lane', STATIC_RESULT)['if']
        self.assertTrue(eval_step_if(static_res, CANCELLED=False, BUILD_GATE_OUTCOME='skipped', STATIC_CHECKS='echo ok', STATIC_BG=True))
        self.assertTrue(eval_step_if(static_res, CANCELLED=False, BUILD_GATE_OUTCOME='success', STATIC_CHECKS='echo ok', STATIC_BG=True))
        self.assertFalse(eval_step_if(static_res, CANCELLED=False, BUILD_GATE_OUTCOME='failure', STATIC_CHECKS='echo ok', STATIC_BG=True))

        # Secrets and permissions audit: workflow and lane get NO new secret, token or permission.
        self.assertEqual(list(self.on['workflow_call']['secrets']), ['GH_PACKAGES_TOKEN'])
        self.assertEqual(self.jobs['lane']['permissions'], {'contents': 'read'})
        self.assertEqual(self.jobs['build']['permissions'], {'contents': 'read'})
        lane_header = {k: v for k, v in self.jobs['lane'].items() if k != 'steps'}
        for needle in ('secrets.', 'GH_PACKAGES_TOKEN', 'github.token', 'GITHUB_TOKEN'):
            self.assertNotIn(needle, json.dumps(lane_header), needle)
        lane_secret_steps = [
            s['name'] for s in self.jobs['lane']['steps']
            if any(k in json.dumps(s) for k in ('secrets.', 'GH_PACKAGES_TOKEN', 'github.token', 'GITHUB_TOKEN'))
        ]
        self.assertEqual(lane_secret_steps, ['Restore'])
        build_secret_steps = [
            s['name'] for s in self.jobs['build']['steps']
            if any(k in json.dumps(s) for k in ('secrets.', 'GH_PACKAGES_TOKEN', 'github.token', 'GITHUB_TOKEN'))
        ]
        self.assertEqual(build_secret_steps, ['Restore (solution)'])


class LaneBuildOnce(Scratch):
    """Run the new and changed steps of `build` and `lane` under build-once on/off and dev/test/uat."""

    def init_git(self):
        env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}
        for args in (('init', '-q'), ('commit', '-q', '--allow-empty', '-m', 'init')):
            subprocess.run(['git', *args], cwd=self.work, env=env, check=True, capture_output=True)
        return subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=self.work, check=True, capture_output=True, text=True).stdout.strip()

    def fake_bundle_script(self):
        script = os.path.join(self.work, 'infra', 'ci', 'fake_bundle.py')
        os.makedirs(os.path.dirname(script), exist_ok=True)
        log = os.path.join(self.root, 'bundle-calls.jsonl')
        with open(script, 'w', encoding='utf-8') as handle:
            handle.write(f'''import json, os, sys
with open({log!r}, "a", encoding="utf-8") as h:
    h.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1] == "pack":
    out = sys.argv[sys.argv.index("--out") + 1]
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "wb") as h:
        h.write(b"fake-tar")
''')
        return 'infra/ci/fake_bundle.py', log

    def fake_dotnet(self, exit_code=0):
        bindir = os.path.join(self.root, 'bin')
        os.makedirs(bindir, exist_ok=True)
        log = os.path.join(self.root, 'dotnet-calls.txt')
        path = os.path.join(bindir, 'dotnet')
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(f'''#!/usr/bin/env bash
printf '%s\\n' "$*" >> {log!r}
exit {exit_code}
''')
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        return bindir, log

    def test_build_gate_passes_on_success_and_fails_on_failure_cancelled_skipped_or_empty(self):
        done = self.run_step('lane', BUILD_GATE, BUILD_RESULT='success', PLAN_RESULT='success')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        for result in ('failure', 'cancelled', 'skipped', ''):
            with self.subTest(result=result):
                done = self.run_step('lane', BUILD_GATE, BUILD_RESULT=result, PLAN_RESULT='success')
                self.assertNotEqual(done.returncode, 0, f'expected failure for {result!r}')
                self.assertIn('build job did not succeed', done.stdout)

    def test_build_packs_unit_projects_and_excludes_integration_projects_without_filter(self):
        sha = self.init_git()
        script, log = self.fake_bundle_script()
        done = self.run_step(
            'build', PACK_LANE,
            GITHUB_WORKSPACE=self.work,
            BUNDLE_SCRIPT=script,
            UNIT_PROJECTS='tests/Unit/A/A.csproj\ntests/Unit/B/B.csproj tests/Unit/A/A.csproj',
            INTEGRATION_PROJECTS='tests/Int/I.csproj',
            INTEGRATION_FILTER='',
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        out = self.outputs()
        self.assertEqual(out['count'], '2')
        self.assertEqual(sorted(os.listdir(out['dir'])), ['l1.tar.gz', 'l2.tar.gz'])
        with open(log, encoding='utf-8') as handle:
            calls = [json.loads(line) for line in handle]
        self.assertEqual(len(calls), 2)
        self.assertEqual([c[c.index('--project') + 1] for c in calls], ['tests/Unit/A', 'tests/Unit/B'])
        self.assertEqual([c[c.index('--sha') + 1] for c in calls], [sha, sha])

    def test_build_packs_integration_projects_too_when_integration_filter_is_set(self):
        self.init_git()
        script, log = self.fake_bundle_script()
        done = self.run_step(
            'build', PACK_LANE,
            GITHUB_WORKSPACE=self.work,
            BUNDLE_SCRIPT=script,
            UNIT_PROJECTS='tests/Unit/A/A.csproj',
            INTEGRATION_PROJECTS='tests/Int/I.csproj',
            INTEGRATION_FILTER='Category=RLS',
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.outputs()['count'], '2')
        with open(log, encoding='utf-8') as handle:
            calls = [json.loads(line) for line in handle]
        self.assertEqual([c[c.index('--project') + 1] for c in calls], ['tests/Unit/A', 'tests/Int'])

    def test_build_pack_lane_refuses_empty_or_unsafe_project_paths(self):
        self.init_git()
        script, _ = self.fake_bundle_script()
        for bad in ('', '   ', '../A/A.csproj', '/abs/A.csproj', 'a/A.vbproj', 'a//A.csproj', './A.csproj'):
            with self.subTest(bad=bad):
                done = self.run_step(
                    'build', PACK_LANE,
                    GITHUB_WORKSPACE=self.work,
                    BUNDLE_SCRIPT=script,
                    UNIT_PROJECTS=bad,
                    INTEGRATION_PROJECTS='',
                    INTEGRATION_FILTER='',
                )
                self.assertNotEqual(done.returncode, 0)
        # Empty unit-projects still fails even when integration-projects + integration-filter are set.
        done = self.run_step(
            'build', PACK_LANE,
            GITHUB_WORKSPACE=self.work,
            BUNDLE_SCRIPT=script,
            UNIT_PROJECTS='   ',
            INTEGRATION_PROJECTS='tests/Int/I.csproj',
            INTEGRATION_FILTER='Category=RLS',
        )
        self.assertNotEqual(done.returncode, 0)

    def test_pack_and_unpack_deduplicate_same_directory_and_support_root_csproj(self):
        sha = self.init_git()
        script, log = self.fake_bundle_script()
        done = self.run_step(
            'build', PACK_LANE,
            GITHUB_WORKSPACE=self.work,
            BUNDLE_SCRIPT=script,
            UNIT_PROJECTS='tests/Unit/A.csproj tests/Unit/B.csproj RootTests.csproj',
            INTEGRATION_PROJECTS='',
            INTEGRATION_FILTER='',
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        out = self.outputs()
        self.assertEqual(out['count'], '2')
        self.assertEqual(sorted(os.listdir(out['dir'])), ['l1.tar.gz', 'l2.tar.gz'])
        with open(log, encoding='utf-8') as handle:
            calls = [json.loads(line) for line in handle]
        self.assertEqual([c[c.index('--project') + 1] for c in calls], ['tests/Unit', '.'])

        os.remove(log)
        done = self.run_step(
            'lane', UNPACK_LANE,
            GITHUB_WORKSPACE=self.work,
            BUNDLE_SCRIPT=script,
            BUNDLE_DIR=out['dir'],
            UNIT_PROJECTS='tests/Unit/A.csproj tests/Unit/B.csproj RootTests.csproj',
            INTEGRATION_PROJECTS='',
            INTEGRATION_FILTER='',
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        with open(log, encoding='utf-8') as handle:
            unpack_calls = [json.loads(line) for line in handle]
        self.assertEqual(len(unpack_calls), 2)
        self.assertEqual([c[c.index('--expect-sha') + 1] for c in unpack_calls], [sha, sha])

    def test_lane_unpacks_all_bundles_with_expected_sha_and_refuses_mismatch(self):
        sha = self.init_git()
        script, log = self.fake_bundle_script()
        bdir = os.path.join(self.temp, 'lane-bundle')
        os.makedirs(bdir)
        for name in ('l1.tar.gz', 'l2.tar.gz'):
            with open(os.path.join(bdir, name), 'wb') as handle:
                handle.write(b'fake')
        done = self.run_step(
            'lane', UNPACK_LANE,
            GITHUB_WORKSPACE=self.work,
            BUNDLE_SCRIPT=script,
            BUNDLE_DIR=bdir,
            UNIT_PROJECTS='tests/Unit/A/A.csproj\ntests/Unit/B/B.csproj',
            INTEGRATION_PROJECTS='',
            INTEGRATION_FILTER='',
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        with open(log, encoding='utf-8') as handle:
            calls = [json.loads(line) for line in handle]
        self.assertEqual(len(calls), 2)
        self.assertEqual([c[0] for c in calls], ['unpack', 'unpack'])
        self.assertEqual([c[c.index('--expect-sha') + 1] for c in calls], [sha, sha])
        self.assertEqual(
            [os.path.basename(c[c.index('--bundle') + 1]) for c in calls],
            ['l1.tar.gz', 'l2.tar.gz'],
        )

        # Missing bundle fails closed before invoking unpack again.
        os.remove(os.path.join(bdir, 'l2.tar.gz'))
        done = self.run_step(
            'lane', UNPACK_LANE,
            GITHUB_WORKSPACE=self.work,
            BUNDLE_SCRIPT=script,
            BUNDLE_DIR=bdir,
            UNIT_PROJECTS='tests/Unit/A/A.csproj\ntests/Unit/B/B.csproj',
            INTEGRATION_PROJECTS='',
            INTEGRATION_FILTER='',
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('expected 2 lane bundle(s)', done.stdout)

        # Wrong bundle filename (count matches, l2 missing) fails closed too.
        with open(os.path.join(bdir, 'l9.tar.gz'), 'wb') as handle:
            handle.write(b'fake')
        done = self.run_step(
            'lane', UNPACK_LANE,
            GITHUB_WORKSPACE=self.work,
            BUNDLE_SCRIPT=script,
            BUNDLE_DIR=bdir,
            UNIT_PROJECTS='tests/Unit/A/A.csproj\ntests/Unit/B/B.csproj',
            INTEGRATION_PROJECTS='',
            INTEGRATION_FILTER='',
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('missing lane bundle', done.stdout)

    def test_two_bundles_that_carry_the_same_file_unpack_apart_and_run_from_there(self):
        # The real bundle script refuses to write over a file, and two test projects of one web project carry the same assets.
        self.init_git()
        script = os.path.join(self.work, 'infra', 'ci', 'strict_bundle.py')
        os.makedirs(os.path.dirname(script), exist_ok=True)
        with open(script, 'w', encoding='utf-8') as handle:
            handle.write("""import os, sys
ws = sys.argv[sys.argv.index("--workspace") + 1]
name = {"l1.tar.gz": "A", "l2.tar.gz": "B"}[os.path.basename(sys.argv[sys.argv.index("--bundle") + 1])]
open(os.path.join(ws, "shared-asset"), "x").close()
out = os.path.join(ws, "src", name, "bin", "Release", "net10.0")
os.makedirs(out)
open(os.path.join(out, name + ".dll"), "w").close()
""")
        bdir = os.path.join(self.temp, 'lane-bundle')
        os.makedirs(bdir)
        for bundle in ('l1.tar.gz', 'l2.tar.gz'):
            open(os.path.join(bdir, bundle), 'wb').close()
        done = self.run_step(
            'lane', UNPACK_LANE, GITHUB_WORKSPACE=self.work, BUNDLE_SCRIPT=script, BUNDLE_DIR=bdir,
            UNIT_PROJECTS='src/A/A.csproj', INTEGRATION_PROJECTS='src/B/B.csproj', INTEGRATION_FILTER='Category=RLS',
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        bindir, log = self.fake_dotnet()
        done = self.run_step(
            'lane', LANE_TESTS, PATH=bindir + ':' + os.environ.get('PATH', '/usr/bin:/bin'), GATE='test', BUILD_ONCE='true',
            PROJECTS='src/A/A.csproj', UNIT_MODE='all', UNIT_FILTER='', INCREMENTAL='true', RLS='true',
            INT_PROJECTS='src/B/B.csproj', INT_FILTER='Category=RLS',
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        with open(log, encoding='utf-8') as handle:
            ran = sorted(line.split()[1] for line in handle.read().splitlines())
        copy = os.path.join(self.temp, 'lane-ws', 'p_src__B', 'src', 'B', 'bin', 'Release', 'net10.0', 'B.dll')
        self.assertEqual(ran, sorted(['src/A/bin/Release/net10.0/A.dll', copy]))

    def test_lane_tests_run_dll_under_build_once_off_dev_and_csproj_when_off_or_on_dev(self):
        bindir, log = self.fake_dotnet()
        path = bindir + ':' + os.environ.get('PATH', '/usr/bin:/bin')
        u1 = os.path.join(self.work, 'src', 'U1', 'bin', 'Release', 'net10.0', 'U1.dll')
        u2 = os.path.join(self.work, 'src', 'U2', 'bin', 'Release', 'net9.0', 'U2.dll')
        int_dll = os.path.join(self.work, 'src', 'I', 'bin', 'Release', 'net10.0', 'I.dll')
        for p in (u1, u2, int_dll):
            os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p, 'w').close()

        # build-once: true on test/uat -> runs dotnet test <assembly>.dll (unit + RLS slice)
        for gate in ('test', 'uat'):
            if os.path.exists(log):
                os.remove(log)
            done = self.run_step(
                'lane', LANE_TESTS,
                PATH=path, GATE=gate, BUILD_ONCE='true',
                PROJECTS='src/U1/U1.csproj\nsrc/U2/U2.csproj',
                UNIT_MODE='all', UNIT_FILTER='', INCREMENTAL='true', RLS='true',
                INT_PROJECTS='src/I/I.csproj', INT_FILTER='Category=RLS',
            )
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            with open(log, encoding='utf-8') as handle:
                lines = handle.read().splitlines()
            self.assertEqual(len(lines), 3, lines)
            self.assertTrue(any(l.startswith('test src/U1/bin/Release/net10.0/U1.dll --nologo') for l in lines), lines)
            self.assertTrue(any(l.startswith('test src/U2/bin/Release/net9.0/U2.dll --nologo') for l in lines), lines)
            self.assertTrue(any(l.startswith('test src/I/bin/Release/net10.0/I.dll --nologo --filter Category=RLS') for l in lines), lines)
            for l in lines:
                self.assertNotIn('.csproj', l)
                self.assertNotIn('--no-build', l)

        # build-once: false (or GATE=dev even when build-once: true) -> runs csproj as before
        for gate, bo in (('test', 'false'), ('uat', 'false'), ('dev', 'false'), ('dev', 'true')):
            if os.path.exists(log):
                os.remove(log)
            done = self.run_step(
                'lane', LANE_TESTS,
                PATH=path, GATE=gate, BUILD_ONCE=bo,
                PROJECTS='src/U1/U1.csproj',
                UNIT_MODE='all', UNIT_FILTER='', INCREMENTAL='true', RLS='true',
                INT_PROJECTS='src/I/I.csproj', INT_FILTER='Category=RLS',
            )
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            with open(log, encoding='utf-8') as handle:
                lines = handle.read().splitlines()
            self.assertTrue(any(l.startswith('test src/U1/U1.csproj --no-build --no-restore -c Release') for l in lines), (gate, bo, lines))
            self.assertTrue(any(l.startswith('test src/I/I.csproj --no-build --no-restore -c Release --nologo --filter Category=RLS') for l in lines), (gate, bo, lines))

    def test_lane_tests_fail_before_dotnet_when_unpacked_dll_is_missing_or_ambiguous(self):
        bindir, log = self.fake_dotnet()
        path = bindir + ':' + os.environ.get('PATH', '/usr/bin:/bin')
        done = self.run_step(
            'lane', LANE_TESTS,
            PATH=path, GATE='test', BUILD_ONCE='true',
            PROJECTS='src/Missing/Missing.csproj',
            UNIT_MODE='all', UNIT_FILTER='', INCREMENTAL='false', RLS='false',
            INT_PROJECTS='', INT_FILTER='',
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('is not there after the unpack', done.stdout)
        self.assertFalse(os.path.exists(log))

        # Ambiguous non-net10.0 TFMs fail closed rather than guessing.
        for tfm in ('net8.0', 'net9.0'):
            p = os.path.join(self.work, 'src', 'Multi', 'bin', 'Release', tfm, 'Multi.dll')
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, 'w', encoding='utf-8'):
                pass
        done = self.run_step(
            'lane', LANE_TESTS,
            PATH=path, GATE='test', BUILD_ONCE='true',
            PROJECTS='src/Multi/Multi.csproj',
            UNIT_MODE='all', UNIT_FILTER='', INCREMENTAL='false', RLS='false',
            INT_PROJECTS='', INT_FILTER='',
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('is not there after the unpack', done.stdout)
        self.assertFalse(os.path.exists(log))

        # Missing RLS DLL fails the step too even when unit tests succeed.
        u1 = os.path.join(self.work, 'src', 'U1', 'bin', 'Release', 'net10.0', 'U1.dll')
        os.makedirs(os.path.dirname(u1), exist_ok=True)
        with open(u1, 'w', encoding='utf-8'):
            pass
        done = self.run_step(
            'lane', LANE_TESTS,
            PATH=path, GATE='test', BUILD_ONCE='true',
            PROJECTS='src/U1/U1.csproj',
            UNIT_MODE='all', UNIT_FILTER='', INCREMENTAL='true', RLS='true',
            INT_PROJECTS='src/MissingRls/MissingRls.csproj', INT_FILTER='Category=RLS',
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('is not there after the unpack', done.stdout)

    def test_lane_tests_propagate_dotnet_failure_and_filter_under_build_once(self):
        bindir, log = self.fake_dotnet(exit_code=1)
        path = bindir + ':' + os.environ.get('PATH', '/usr/bin:/bin')
        root_dll = os.path.join(self.work, 'bin', 'Release', 'net10.0', 'RootTests.dll')
        os.makedirs(os.path.dirname(root_dll), exist_ok=True)
        with open(root_dll, 'w', encoding='utf-8'):
            pass
        done = self.run_step(
            'lane', LANE_TESTS,
            PATH=path, GATE='test', BUILD_ONCE='true',
            PROJECTS='RootTests.csproj',
            UNIT_MODE='filter', UNIT_FILTER='Category=Fast', INCREMENTAL='false', RLS='false',
            INT_PROJECTS='', INT_FILTER='',
        )
        self.assertNotEqual(done.returncode, 0)
        with open(log, encoding='utf-8') as handle:
            line = handle.read().strip()
        self.assertTrue(line.startswith('test ./bin/Release/net10.0/RootTests.dll --nologo --filter Category=Fast'), line)

    def test_lane_filtered_integration_step_runs_dll_under_build_once_and_csproj_when_off(self):
        bindir, log = self.fake_dotnet()
        path = bindir + ':' + os.environ.get('PATH', '/usr/bin:/bin')
        int_dll = os.path.join(self.work, 'src', 'I', 'bin', 'Release', 'net10.0', 'I.dll')
        os.makedirs(os.path.dirname(int_dll), exist_ok=True)
        open(int_dll, 'w').close()

        done = self.run_step('lane', LANE_INT_TESTS, PATH=path, GATE='test', BUILD_ONCE='true', PROJECTS='src/I/I.csproj', FILTER='Category=RLS')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        with open(log, encoding='utf-8') as handle:
            line = handle.read().strip()
        self.assertTrue(line.startswith('test src/I/bin/Release/net10.0/I.dll --nologo --filter Category=RLS'), line)
        self.assertNotIn('.csproj', line)

        os.remove(log)
        done = self.run_step('lane', LANE_INT_TESTS, PATH=path, GATE='test', BUILD_ONCE='false', PROJECTS='src/I/I.csproj', FILTER='Category=RLS')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        with open(log, encoding='utf-8') as handle:
            line = handle.read().strip()
        self.assertTrue(line.startswith('test src/I/I.csproj --no-build --no-restore -c Release --nologo --filter Category=RLS'), line)

        os.remove(log)
        done = self.run_step('lane', LANE_INT_TESTS, PATH=path, GATE='test', BUILD_ONCE='true', PROJECTS='src/NoDll/NoDll.csproj', FILTER='Category=RLS')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('is not there after the unpack', done.stdout)
        self.assertFalse(os.path.exists(log))


if __name__ == '__main__':
    unittest.main()
