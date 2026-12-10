#!/usr/bin/env node
'use strict';

// .github/actions/source-policy/action.yml: the source policy as a step of the
// caller's own job, so the required context is a native job check (ThruuAi/.github#6).
//
//   node governance/tests/source-policy-action.test.js
//
// Runs the action's two inline scripts against a fake API client, a fake core
// and the real governance/source-policy.js, as actions/github-script would.
// Needs python3 with PyYAML. SOURCE_POLICY_ACTION points it at another copy,
// which is how a broken copy is shown to turn this suite red.

const { spawnSync } = require('child_process');
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const ACTION = process.env.SOURCE_POLICY_ACTION
  ? path.resolve(process.env.SOURCE_POLICY_ACTION)
  : path.join(ROOT, '.github', 'actions', 'source-policy', 'action.yml');
const text = fs.readFileSync(ACTION, 'utf8');
const parsed = spawnSync('python3', ['-c', 'import json,sys,yaml;print(json.dumps(yaml.safe_load(open(sys.argv[1]))))', ACTION], { encoding: 'utf8' });
if (parsed.status !== 0) { console.log(`not ok - the action parses: ${parsed.stderr.trim()}`); process.exit(1); }
const action = JSON.parse(parsed.stdout);

let failed = 0;
let total = 0;
function ok(name, condition, detail = '') {
  total += 1;
  if (condition) console.log(`ok - ${name}`);
  else { failed += 1; console.log(`not ok - ${name}${detail ? `: ${detail}` : ''}`); }
}

const SHA = 'eded4bf1f05be3a33a354795bac37d77105bac16';
const OTHER = 'b2f0637eea5c71aa1bb09d0dd0d1b87c8eebc3d3';
const TEST_TIP = '69b68cd158547974bb71b1fdc01ba7a89629c46c';
const steps = (action.runs && action.runs.steps) || [];
// Executable content only: the header comment explains the old mechanism by name.
const code = JSON.stringify(action.runs || {});
const script = (s) => (s && s.with && typeof s.with.script === 'string' ? s.with.script : '');

// ------------------------------------------------------------ structure ----
ok('the action is a composite (it runs inside the caller\'s job, whose name is the check)', action.runs && action.runs.using === 'composite');
ok('two steps: verify the pin, then judge', steps.length === 2 && /BEGIN verify-pin/.test(script(steps[0])) && /source-policy\.js/.test(script(steps[1])));
// The cause of #6: a check run posted through the API lands on the oldest
// github-actions suite of the SHA. Nothing here may post one.
ok('no check run is posted through the API (checks.create binds to the oldest suite on the SHA)', !/checks\.create|check-runs|checks:\s*write/.test(code));
ok('the commit comes from the unpacked action path, not github.action_ref or the caller\'s workflow sha',
  steps.every((s) => !s.env || s.env.ACTION_DIR === '${{ github.action_path }}')
    && !/github\.action_ref|github\.workflow_sha|GITHUB_WORKFLOW_SHA/.test(code));
ok('the caller template names the job after the base and holds a fork or a draft under another name',
  text.includes("&& 'held' || github.event.pull_request.base.ref }}-source-policy")
    && text.includes("if: github.event.pull_request.head.repo.full_name == github.repository && github.event.pull_request.draft != true"));

// The verify-pin block is the one pr-governance.yml runs (pin-anchor.test.js compares the text).
const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;
const pinStep = new AsyncFunction('github', 'context', 'core', 'require', 'process', script(steps[0]));
const judgeStep = new AsyncFunction('github', 'context', 'core', 'require', 'process', script(steps[1]));

function fakeGitHub(status = 'behind', branch = TEST_TIP) {
  const calls = [];
  return {
    calls,
    rest: { repos: {
      getBranch: async (a) => { calls.push(['getBranch', a]); return { data: { name: a.branch, commit: { sha: branch } } }; },
      compareCommitsWithBasehead: async (a) => { calls.push(['compare', a]); return { data: { status } }; },
    } },
  };
}
function fakeCore() {
  const core = { failed: null, infos: [] };
  core.setFailed = (m) => { core.failed = String(m); };
  core.info = (m) => core.infos.push(m);
  core.summary = { addHeading() { return this; }, addRaw() { return this; }, async write() {} };
  return core;
}
const proc = (env) => ({ env: { ...env } });
const unpacked = (owner, repo, ref) => `/home/runner/_work/_actions/${owner}/${repo}/${ref}/.github/actions/source-policy`;

// ------------------------------------------------------------ the pin ------
// [name, ACTION_DIR, GOVERNANCE_REF, compare status, pass?, text the failure must contain]
const pinCases = [
  ['ThruuAi/.github at a commit of test, governance-ref equal: passes', unpacked('ThruuAi', '.github', SHA), SHA, 'behind', true, ''],
  ['the same with a trailing slash on the path: passes', `${unpacked('ThruuAi', '.github', SHA)}/`, SHA, 'identical', true, ''],
  ['a Windows runner path: passes', unpacked('ThruuAi', '.github', SHA).replace(/\//g, '\\'), SHA, 'identical', true, ''],
  ['the pinned commit is ahead of test (an unmerged branch): fails', unpacked('ThruuAi', '.github', SHA), SHA, 'ahead', false, 'not on ThruuAi/.github test'],
  ['governance-ref differs from the commit in uses: fails', unpacked('ThruuAi', '.github', SHA), OTHER, 'identical', false, 'governance-ref'],
  ['uses: names a branch, not a SHA: fails', unpacked('ThruuAi', '.github', 'test'), 'test', 'identical', false, 'job.workflow_sha'],
  ['uses: names the former root marvinamiranda/.github: fails', unpacked('marvinamiranda', '.github', SHA), SHA, 'identical', false, 'not ThruuAi/.github'],
  ['uses: names a fork: fails', unpacked('someone', '.github', SHA), SHA, 'identical', false, 'not ThruuAi/.github'],
  ['the action runs from a local path (uses: ./...): fails', '/home/runner/_work/sale/sale/.github/actions/source-policy', SHA, 'identical', false, 'not running from an unpacked'],
  ['another action of the same commit: fails', '/home/runner/_work/_actions/ThruuAi/.github/' + SHA + '/.github/actions/other', SHA, 'identical', false, 'not running from an unpacked'],
  ['no action path at all: fails closed', '', SHA, 'identical', false, 'not running from an unpacked'],
];
(async () => {
  for (const [name, dir, ref, status, pass, needle] of pinCases) {
    const core = fakeCore();
    await pinStep(fakeGitHub(status), {}, core, require, proc({ ACTION_DIR: dir, GOVERNANCE_REF: ref }));
    ok(`pin: ${name}`, pass ? core.failed === null : (core.failed || '').includes(needle), core.failed || '(passed)');
  }

  // ---------------------------------------------------------- the verdict --
  const DIR = path.join(ROOT, '.github', 'actions', 'source-policy');
  const REPO = { owner: 'ThruuAi', repo: 'thruu-sale' };
  const pr = (base, head, headRepo = 'ThruuAi/thruu-sale', baseRepo = 'ThruuAi/thruu-sale') => ({
    number: 1, base: { ref: base, repo: baseRepo && { full_name: baseRepo } }, head: { ref: head, repo: headRepo && { full_name: headRepo } } });
  // [name, event, pull_request, pass?, text the failure must contain]
  const judgeCases = [
    ['dev into test (the promotion): passes', 'pull_request', pr('test', 'dev'), true, ''],
    ['main into test (the hotfix back-merge): passes', 'pull_request', pr('test', 'main'), true, ''],
    ['hotfix/x into main: passes', 'pull_request', pr('main', 'hotfix/x'), true, ''],
    ['test into main (the release): passes', 'pull_request', pr('main', 'test'), true, ''],
    ['a feature branch into test: fails', 'pull_request', pr('test', 'feature/x'), false, 'not allowed'],
    ['dev into main (skipping test): fails', 'pull_request', pr('main', 'dev'), false, 'not allowed'],
    ['a fork\'s branch named dev into test: fails', 'pull_request', pr('test', 'dev', 'someone/thruu-sale'), false, 'fork'],
    ['a deleted fork (head repository null) into test: fails', 'pull_request', pr('test', 'dev', null), false, 'missing'],
    ['an unknown base (uat): fails, no policy carries its name', 'pull_request', pr('uat', 'test'), false, 'No source policy for base "uat"'],
    ['not a pull request (workflow_dispatch): fails closed', 'workflow_dispatch', undefined, false, 'No source policy'],
  ];
  for (const [name, eventName, pull, pass, needle] of judgeCases) {
    const core = fakeCore();
    const context = { eventName, repo: REPO, payload: pull ? { pull_request: pull } : {} };
    await judgeStep(fakeGitHub(), context, core, require, proc({ ACTION_DIR: DIR }));
    ok(`verdict: ${name}`, pass ? core.failed === null : (core.failed || '').includes(needle), core.failed || '(passed)');
  }

  console.log(`\n${total - failed}/${total} passed`);
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.log(`not ok - the suite crashed: ${e.stack}`); process.exit(1); });
