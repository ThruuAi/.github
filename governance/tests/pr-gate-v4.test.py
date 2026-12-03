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
        self.assertEqual(build['runs-on'], '${{ fromJSON(inputs.runner-heavy) }}')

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

    def test_a_plan_with_no_shards_is_red_even_when_everything_else_is_green(self):
        for count in ('', '0', 'x', '-1'):
            with self.subTest(count=count):
                self.red('test', 'success', 'success', 'success', count=count, said='has no shards')

    def test_a_red_lane_is_red_whatever_the_shards_say(self):
        self.red('test', 'failure', 'success', 'success', count='5')


class Plan(Scratch):
    def plan(self, command, base='test', other='', runners=TWO, cap='0', build_once='false'):
        env = {'BASE': base, 'COMMAND_TEST': command if base != 'uat' else other, 'COMMAND_UAT': command if base == 'uat' else other,
               'SHARD_RUNNERS': runners, 'MAX_SHARDS': cap, 'BUILD_ONCE': build_once}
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
        self.assertEqual(self.jobs['lane']['runs-on'], '${{ fromJSON(inputs.runner-heavy) }}')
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


if __name__ == '__main__':
    unittest.main()
