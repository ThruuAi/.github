#!/usr/bin/env python3
"""Mutation proof for pr-gate-v4.test.py.

Each mutant weakens .github/workflows/dotnet-pr-v4.yml in one way a careless edit could (a verdict that passes without
its shards, a plan that accepts an empty matrix, a shard that accepts a filter that selects nothing, a gate that treats
main as dev, ...) in a COPY (PR_GATE_V4_WORKFLOW), and the suite must go red on it. The real file is never written: its
SHA-256 is compared before and after. A mutant whose anchor does not occur the stated number of times is reported as
broken, so a rewritten workflow cannot leave a mutant that silently mutates nothing.

    python3 governance/tests/pr-gate-v4.mutations.py
"""
import concurrent.futures
import hashlib
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
WORKFLOW = os.path.join(HERE, '..', '..', '.github', 'workflows', 'dotnet-pr-v4.yml')
TEST = os.path.join(HERE, 'pr-gate-v4.test.py')

with open(WORKFLOW, encoding='utf-8') as handle:
    SOURCE = handle.read()
DIGEST = hashlib.sha256(SOURCE.encode()).hexdigest()


def sub(anchor, replacement, expected=1):
    def mutate(text):
        count = text.count(anchor)
        if count != expected:
            return None, f'the anchor occurs {count} times, expected {expected}'
        return text.replace(anchor, replacement), None
    return mutate


def nth(anchor, replacement, n):
    """Mutate only the n-th occurrence (1-based) of the anchor, for the jobs that share one text (the hosted refusal)."""
    def mutate(text):
        idx = -1
        for _ in range(n):
            idx = text.find(anchor, idx + 1)
            if idx < 0:
                return None, f'the anchor has no occurrence number {n}'
        return text[:idx] + replacement + text[idx + len(anchor):], None
    return mutate


REFUSE_TEST = 'if [ "${RUNNER_ENVIRONMENT:-}" != "self-hosted" ]; then'
HOSTED_RUNS_ON = "${{ fromJSON(needs.plan.outputs.hosted == 'true' && format('[\"{0}\"]', inputs.hosted-promotion-runner) || inputs.runner-heavy) }}"
BASE_CLAUSE = "(github.base_ref == 'test' || github.base_ref == 'main' || github.base_ref == 'uat') && inputs.hosted-promotion-runner != ''"
MAIN_AS_TEST = "((github.base_ref == 'test' || github.base_ref == 'main') && 'test' || 'dev')"

MUTANTS = {
    'verdict skipped when the lane fails (success() instead of always())': sub("    needs: [lane, plan, build, feed, shard, shard-feed]\n    if: ${{ always() }}\n", "    needs: [lane, plan, build, feed, shard, shard-feed]\n    if: ${{ success() }}\n"),
    'verdict does not look at the lane': sub('[ "$LANE" = success ] || problem "the lane did not succeed ($LANE)"', 'true'),
    'verdict passes skipped shards': sub('[ "$SHARD" = success ] || problem "not every test shard succeeded ($SHARD)"',
                                         '[ "$SHARD" != failure ] || problem "not every test shard succeeded ($SHARD)"'),
    'verdict passes cancelled shards': sub('[ "$SHARD" = success ] || problem "not every test shard succeeded ($SHARD)"',
                                           '[ "$SHARD" != failure ] && [ "$SHARD" != skipped ] || problem "not every test shard succeeded ($SHARD)"'),
    'verdict passes a failed plan': sub('[ "$PLAN" = success ] || problem "the $GATE gate owes a shard plan and it did not succeed ($PLAN)"', 'true'),
    'verdict accepts a plan with no shards': sub('''case "${COUNT:-}" in ''|*[!0-9]*|0) problem "the $GATE gate has no shards (count='${COUNT:-}')" ;; esac''', 'true'),
    'verdict accepts shards on the dev gate': sub('[ "$PLAN" = skipped ] && [ "$SHARD" = skipped ] && [ "$FEED" = skipped ] && [ "$SHARD_FEED" = skipped ] && [ "$BUILD" = skipped ] ||', 'true ||'),
    'the verdict ignores a failed build': sub('[ "$BUILD" = success ] || problem "build-once is on and the build job did not succeed ($BUILD)"', 'true'),
    'plan accepts an empty matrix': sub('assert isinstance(matrix, list) and matrix, "the plan is empty"', 'assert isinstance(matrix, list)'),
    'the plan checkout is depth 1 again (the base commit is missing)': sub("          persist-credentials: false\n          fetch-depth: 2\n\n      # A typo in the mode", "          persist-credentials: false\n          fetch-depth: 1\n\n      # A typo in the mode"),
    'the plan checkout persists its credentials': sub("          persist-credentials: false\n          fetch-depth: 2\n\n      # A typo in the mode", "          persist-credentials: true\n          fetch-depth: 2\n\n      # A typo in the mode"),
    'plan accepts duplicate labels': sub('assert len(set(labels)) == len(labels), "duplicate shard labels"', 'pass'),
    'plan ignores a failing command': sub('bash -euo pipefail -c "$command" > "$RUNNER_TEMP/matrix.json"', 'bash -euo pipefail -c "$command" > "$RUNNER_TEMP/matrix.json" || true'),
    'plan runs without a command': sub('if [ -z "$command" ]; then', 'if false; then'),
    'plan also runs on dev': sub("github.base_ref == 'uat') }}", "github.base_ref == 'uat' || github.base_ref == 'dev') }}"),
    'plan sees the package token': sub("          COMMAND_UAT: ${{ inputs.shards-uat }}\n", "          COMMAND_UAT: ${{ inputs.shards-uat }}\n          GH_PACKAGES_TOKEN: ${{ secrets.GH_PACKAGES_TOKEN }}\n"),
    'a shard that selects no tests passes': sub('if [ "${total:-0}" -eq 0 ]; then', 'if [ "${total:-0}" -eq -1 ]; then', expected=2),
    'a failed shard cancels its siblings': sub('      fail-fast: false\n', '      fail-fast: true\n', expected=2),
    'shards run without a green plan': sub("    if: ${{ !cancelled() && needs.plan.result == 'success' && inputs.shard-restore == 'token' && (!inputs.build-once || needs.build.result == 'success') }}\n", ''),
    'main is treated as dev (gate expression)': sub(MAIN_AS_TEST, "(github.base_ref == 'test' && 'test' || 'dev')", expected=2),
    'uat is treated as test (gate expression)': sub("(github.base_ref == 'uat' && 'uat' || ", "(false && 'uat' || ", expected=2),
    'the off-dev lane keeps the selector': sub('          if [ "$GATE" != dev ]; then all "the $GATE gate runs everything"; exit 0; fi\n', ''),
    'the off-dev lane keeps the docs-only skip': sub("IGNORE_REGEX: ${{ env.GATE == 'dev' && inputs.docs-only-regex || '' }}", 'IGNORE_REGEX: ${{ inputs.docs-only-regex }}'),
    'the pinned SDK is never stamped old': sub('            find "$DOTNET_ROOT" -type f -print0 | xargs -0 touch -h -t 200001010000\n', '            true\n'),
    'the SDK is stamped even when it is not the pinned one': sub('if [ "$PINNED" = "true" ] && [ -n "${DOTNET_ROOT:-}" ]', 'if [ -n "${DOTNET_ROOT:-}" ]'),
    'the SDK is stamped wherever DOTNET_ROOT points': sub('[ "${DOTNET_ROOT#"$RUNNER_TEMP"/}" != "$DOTNET_ROOT" ] && ', ''),
    'the SDK is stamped on a cold build too': sub('          if [ ! -s .ci-cache/tree-manifest.txt ]; then\n            echo "::warning::no compiled-output cache from the base branch; this is a cold build"\n            exit 0\n          fi', '          if [ ! -s .ci-cache/tree-manifest.txt ]; then\n            echo "::warning::no compiled-output cache from the base branch; this is a cold build"\n          fi', expected=4),
    # v4 (self-hosted only)
    'a default hosted runner comes back (runner-heavy has a default)': sub("          is not self-hosted fails the job at its first step.\n        type: string\n        required: true\n", "          is not self-hosted fails the job at its first step.\n        type: string\n        required: false\n        default: '[\"ubuntu-24.04\"]'\n"),
    'the lane and the build run on a hosted label whatever the plan said': sub(HOSTED_RUNS_ON, "ubuntu-24.04", expected=2),
    'the feed job (it holds the package token) runs on a hosted label': sub("runs-on: ${{ fromJSON(inputs.runner-heavy) }}", "runs-on: ubuntu-24.04", expected=1),
    'the verdict runs on the heavy pool': sub("    if: ${{ always() }}\n    runs-on: ${{ fromJSON(inputs.runner-light) }}", "    if: ${{ always() }}\n    runs-on: ${{ fromJSON(inputs.runner-heavy) }}"),
    'the shards ignore the planned runner': sub("runs-on: ${{ fromJSON(matrix.shard.runner) }}", "runs-on: ${{ fromJSON(inputs.runner-heavy) }}", expected=2),
    'the hosted refusal passes a hosted runner': sub('if [ "${RUNNER_ENVIRONMENT:-}" != "self-hosted" ]; then', 'if false; then', expected=7),
    'the plan accepts a hosted shard runner': sub('              assert not hosted.search(json.dumps(entry)), f"shard-runners entry {entry!r} names a GitHub-hosted label"\n', ''),
    'the plan accepts the tst host as a shard runner': sub('              assert not {"tst-deploy", "oci-linux"} & set(entry), f"shard-runners entry {entry!r} names the tst deployment host, which never runs a pull request\'s tests"\n', ''),
    'the plan accepts an entry without self-hosted': sub('              assert "self-hosted" in entry, f"shard-runners entry {entry!r} does not name self-hosted"\n', ''),
    'the plan accepts no shard runners (a default appears)': sub('assert isinstance(runners, list) and runners, "shard-runners is empty: no default runner exists"', 'runners = runners or [["self-hosted"]]'),
    'the plan puts every shard on the first runner set': sub('runners[i % len(runners)]', 'runners[0]'),
    'the cap on the fan-out is not enforced': sub('          assert not cap or len(matrix) <= cap, f"the plan has {len(matrix)} shards, over the cap of {cap} (max-shards)"\n', ''),
    'the shard timeout default is 45 again': sub("        default: 60", "        default: 45"),
    'an ARM64 shard restores the X64 compiled output': sub("${{ runner.os }}${{ runner.arch != 'X64' && format('-{0}', runner.arch) || '' }}-", "${{ runner.os }}-", expected=8),
    # hosted promotion runner (ThruuAi/.github#32)
    'the hosted allowance ignores the base (a dev pull request may run hosted)': sub(BASE_CLAUSE, "inputs.hosted-promotion-runner != ''", expected=4),
    'the hosted allowance ignores the input (every promotion runs hosted)': sub(" && inputs.hosted-promotion-runner != '' && 'true' || 'false'", " && 'true' || 'false'", expected=4),
    'the hosted allowance ignores the event (a push or the nightly may run hosted)': sub("HOSTED_OK: ${{ github.event_name == 'pull_request' && (", "HOSTED_OK: ${{ (", expected=4),
    'the hosted allowance accepts any value of HOSTED_OK': sub(' && [ "${HOSTED_OK:-}" = "true" ]', '', expected=4),
    'the hosted allowance accepts any runner environment': sub('[ "${RUNNER_ENVIRONMENT:-}" = "github-hosted" ] && ', '', expected=4),
    'the plan may run hosted': nth(REFUSE_TEST, 'if false; then', 2),
    'the feed job may run hosted': nth(REFUSE_TEST, 'if false; then', 3),
    'the verdict may run hosted': nth(REFUSE_TEST, 'if false; then', 7),
    'the lane ignores the plan and always takes the heavy pool': sub(HOSTED_RUNS_ON, "${{ fromJSON(inputs.runner-heavy) }}", expected=2),
    'the lane and the build go hosted whenever the input is set, whatever the plan said': sub("needs.plan.outputs.hosted == 'true' && format(", "inputs.hosted-promotion-runner != '' && format(", expected=2),
    'the lane does not wait for the plan': sub("    needs: [plan, build]\n    if: ${{ !cancelled() }}\n", "    needs: build\n    if: ${{ !cancelled() }}\n", expected=1),
    'the lane does not wait for the build': sub("    needs: [plan, build]\n    if: ${{ !cancelled() }}\n", "    needs: plan\n    if: ${{ !cancelled() }}\n", expected=1),
    'the lane is skipped when the plan is skipped (dev)': sub("    if: ${{ !cancelled() }}\n    runs-on:", "    runs-on:", expected=1),
    # lane reuses build-once bundle (ThruuAi/sm360#4530)
    'the lane skips when build fails (skipped-and-green)': sub("    needs: [plan, build]\n    if: ${{ !cancelled() }}\n", "    needs: [plan, build]\n    if: ${{ !cancelled() && (!inputs.build-once || needs.build.result == 'success') }}\n", expected=1),
    'the lane unpacks every bundle into one workspace': sub('if [ "$i" -gt 1 ]; then ws="$copies/', 'if false; then ws="$copies/', expected=1),
    'the lane build-gate lets a failed build pass': sub('if [ "${BUILD_RESULT:-}" != "success" ]; then', 'if false; then', expected=1),
    'the lane build-gate also runs on dev': sub("        if: ${{ env.GATE != 'dev' && inputs.build-once }}\n", "        if: ${{ inputs.build-once }}\n", expected=1),
    'the lane still restores under build-once': sub("      - name: Restore\n        if: steps.scope.outputs.skip != 'true' && (env.GATE == 'dev' || !inputs.build-once)\n", "      - name: Restore\n        if: steps.scope.outputs.skip != 'true'\n", expected=1),
    'the lane still builds under build-once': sub("      - name: Build (Release)\n        if: steps.scope.outputs.skip != 'true' && (env.GATE == 'dev' || !inputs.build-once)\n", "      - name: Build (Release)\n        if: steps.scope.outputs.skip != 'true'\n", expected=1),
    'the lane unpack runs when build-once is off': sub("      - name: Unpack the lane test projects under this workspace (build-once)\n        if: steps.scope.outputs.skip != 'true' && env.GATE != 'dev' && inputs.build-once\n", "      - name: Unpack the lane test projects under this workspace (build-once)\n        if: steps.scope.outputs.skip != 'true' && env.GATE != 'dev'\n", expected=1),
    'the lane unpack receives the package token': sub("          BUNDLE_DIR: ${{ runner.temp }}/lane-bundle\n", "          BUNDLE_DIR: ${{ runner.temp }}/lane-bundle\n          GH_PACKAGES_TOKEN: ${{ secrets.GH_PACKAGES_TOKEN }}\n", expected=1),
    'the build lane-pack receives the package token': sub("      - name: Pack the lane test projects' compiled output\n        id: pack-lane\n        env:\n", "      - name: Pack the lane test projects' compiled output\n        id: pack-lane\n        env:\n          GH_PACKAGES_TOKEN: ${{ secrets.GH_PACKAGES_TOKEN }}\n", expected=1),
    'the build lane-pack does not invoke bundle-script': sub('python3 "$BUNDLE_SCRIPT" pack --workspace "$GITHUB_WORKSPACE" --project "$dir" --out "$out/l$i.tar.gz" --sha "$sha"', 'true', expected=1),
    'the lane tests still run csproj under build-once': sub('if [ "$BUILD_ONCE" = "true" ] && [ "$GATE" != "dev" ]; then reuse_build=true; fi', 'reuse_build=false', expected=2),
    'the lane tests run dll on dev too': sub('if [ "$BUILD_ONCE" = "true" ] && [ "$GATE" != "dev" ]; then reuse_build=true; fi', 'if [ "$BUILD_ONCE" = "true" ]; then reuse_build=true; fi', expected=2),
    'the lane unpack ignores a missing bundle count mismatch': sub('if [ "$actual" -ne "$count" ]; then', 'if false; then', expected=1),
    'the lane receive runs when build-once is off': sub("      - name: Receive the compiled lane test projects (build-once)\n        if: steps.scope.outputs.skip != 'true' && env.GATE != 'dev' && inputs.build-once\n", "      - name: Receive the compiled lane test projects (build-once)\n        if: steps.scope.outputs.skip != 'true' && env.GATE != 'dev'\n", expected=1),
    'the lane caches still run under build-once': sub("      - name: NuGet packages (restore from the dev cache)\n        if: steps.scope.outputs.skip != 'true' && inputs.incremental && (env.GATE == 'dev' || !inputs.build-once)\n", "      - name: NuGet packages (restore from the dev cache)\n        if: steps.scope.outputs.skip != 'true' && inputs.incremental\n", expected=1),
    'the lane static-checks join still runs when build-gate failed': sub("steps.build-gate.outcome != 'failure' && ", '', expected=1),
    'the lane upload can silently skip': sub("      - name: Upload lane test bundle\n        uses: actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02 # v4.6.2\n", "      - name: Upload lane test bundle\n        if: steps.pack-lane.outputs.dir != ''\n        uses: actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02 # v4.6.2\n", expected=1),
    'the lane pack includes integration projects without a filter': sub('for raw in (unit_list, int_projects.split() if int_filter else []):', 'for raw in (unit_list, int_projects.split()):', expected=2),
    'the lane unpack skips sha verification': sub('--expect-sha "$sha"', '--expect-sha "any"', expected=1),
    'the lane bundle artifact holds run_attempt': sub("      - name: Upload lane test bundle\n        uses: actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02 # v4.6.2\n        with:\n          name: testbin-${{ github.run_id }}-lane\n", "      - name: Upload lane test bundle\n        uses: actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02 # v4.6.2\n        with:\n          name: testbin-${{ github.run_id }}-${{ github.run_attempt }}-lane\n", expected=1),
    'the plan ignores the base when it allows hosted': sub('and os.environ.get("BASE") in ("test", "uat", "main")', 'and True'),
    'the plan ignores the input when it allows hosted': sub('allowed = bool(hosted_runner) and ', 'allowed = '),
    'the plan stays hosted over the budget': sub('use_hosted = allowed and estimate <= budget', 'use_hosted = allowed'),
    'the budget is a strict less-than': sub('use_hosted = allowed and estimate <= budget', 'use_hosted = allowed and estimate < budget'),
    'the plan never uses the hosted runner': sub('use_hosted = allowed and estimate <= budget', 'use_hosted = False'),
    'the plan keeps the callers runners when it chose hosted': sub('                  m["runner"] = json.dumps([hosted_runner], separators=(",", ":"))\n', '                  pass\n'),
    'the estimate leaves the lane out': sub('math.ceil(lane_minutes) * (2 if os.environ["BUILD_ONCE"] == "true" else 1) + ', '(2 if os.environ["BUILD_ONCE"] == "true" else 1) * 0 + '),
    'the estimate leaves the build job out': sub('(2 if os.environ["BUILD_ONCE"] == "true" else 1)', '1'),
    'the estimate counts a shard without minutes as free': sub('m.pop("minutes", shard_minutes)', 'm.pop("minutes", 0)'),
    'the estimate does not round up': sub('sum(math.ceil(m.pop("minutes", shard_minutes)) for m in matrix)', 'sum(m.pop("minutes", shard_minutes) for m in matrix)'),
    'the shard minutes leak into the matrix': sub('math.ceil(m.pop("minutes", shard_minutes))', 'math.ceil(m.get("minutes", shard_minutes))'),
    'the plan accepts any hosted runner label': sub('              assert hosted.fullmatch(hosted_runner), f"hosted-promotion-runner {hosted_runner!r} is not a single GitHub-hosted runner label"\n', '              pass\n'),
    'the plan accepts a bad minutes value': sub('                  assert ok, f"bad shard {m!r}: minutes must be a number of runner-minutes, 0 or more"\n', '                  pass\n'),
    'the plan accepts any extra shard key': sub('<= set(m) <= {"label", "project", "filter", "minutes"}', '<= set(m)'),
    'the plan publishes hosted as false': sub('print("true" if json.load(open(sys.argv[1]))["hosted"] else "false")', 'print("false")'),
    'the budget default is not 120': sub("        type: number\n        required: false\n        default: 120\n", "        type: number\n        required: false\n        default: 100\n"),
    'the verdict job asks for the actions permission': sub("    needs: [lane, plan, build, feed, shard, shard-feed]\n    if: ${{ always() }}\n    runs-on: ${{ fromJSON(inputs.runner-light) }}\n    timeout-minutes: 5\n    permissions:\n      contents: read\n", "    needs: [lane, plan, build, feed, shard, shard-feed]\n    if: ${{ always() }}\n    runs-on: ${{ fromJSON(inputs.runner-light) }}\n    timeout-minutes: 5\n    permissions:\n      contents: read\n      actions: read\n"),
    'the minutes sum counts one per job': sub('total=$((total + minutes))', 'total=$((total + 1))'),
    'the minutes sum keeps garbled records': sub("case \"$minutes\" in ''|*[!0-9]*) continue ;; esac\n              total", "true\n              total"),
    'the minutes report says nothing in the summary': sub("printf '%s' \"$rows\"", 'true'),
    'the minutes report is not an annotation': sub('echo "::notice::$line"', 'true'),
    'the minutes report never warns over the budget': sub('if [ "$total" -gt "${BUDGET%.*}" ]; then', 'if false; then'),
    'a self-hosted run writes a minutes summary too': sub('if [ "${HOSTED:-}" != "true" ] && [ "$count" -eq 0 ]; then', 'if false; then'),
    'a hosted plan with no records is silent': sub('          if [ "$count" -eq 0 ]; then\n            echo "::warning::the plan chose the hosted runner but no job recorded its minutes"', '          if false; then\n            echo "::warning::the plan chose the hosted runner but no job recorded its minutes"'),
    'the minutes step can fail the verdict': sub('      - name: Hosted runner minutes (summed over every job and attempt)\n        if: ${{ always() }}\n        continue-on-error: true\n', '      - name: Hosted runner minutes (summed over every job and attempt)\n        if: ${{ always() }}\n'),
    'the minutes download can fail the verdict': sub('      - name: Receive the hosted minutes of every job\n        if: ${{ always() }}\n        continue-on-error: true\n', '      - name: Receive the hosted minutes of every job\n        if: ${{ always() }}\n'),
    'the minutes step is skipped on a red verdict': sub('      - name: Hosted runner minutes (summed over every job and attempt)\n        if: ${{ always() }}\n', '      - name: Hosted runner minutes (summed over every job and attempt)\n        if: ${{ success() }}\n'),
    'a job record is not rounded up': sub('minutes=$(( (secs + 59) / 60 ))', 'minutes=$(( secs / 60 ))', expected=4),
    'a job record can be zero minutes': sub('[ "$minutes" -ge 1 ] || minutes=1', 'true', expected=4),
    'a job record keeps an unsafe artifact name': sub("tr -c 'A-Za-z0-9._-' '_'", 'cat', expected=4),
    'a job record keeps tabs and newlines of the label': sub("tr -d '\\t\\r\\n'", 'cat', expected=4),
    'the minutes artifact is not per attempt': sub('name: hosted-minutes-${{ github.run_attempt }}-', 'name: hosted-minutes-', expected=4),
    'a job record is skipped when the job failed': sub("if: ${{ always() && runner.environment == 'github-hosted' }}", "if: ${{ success() && runner.environment == 'github-hosted' }}", expected=8),
    'a self-hosted job records minutes too': sub("if: ${{ always() && runner.environment == 'github-hosted' }}", "if: ${{ always() }}", expected=8),
    'the job start is never noted': sub('        run: date +%s > "$RUNNER_TEMP/hosted-job-start"\n', '        run: "true"\n', expected=4),
    'the code-style step runs off dev too': sub(" && github.event_name == 'pull_request' && env.GATE == 'dev'", " && github.event_name == 'pull_request'"),
}


def run(mutate):
    mutated, problem = mutate(SOURCE)
    if mutated is None:
        return None, problem
    with tempfile.TemporaryDirectory(prefix='pr-gate-v4-mutant-') as tmp:
        path = os.path.join(tmp, 'dotnet-pr-v4.yml')
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(mutated)
        done = subprocess.run([sys.executable, TEST, '-f'], env={**os.environ, 'PR_GATE_V4_WORKFLOW': path}, capture_output=True, text=True, timeout=900)
        return done.returncode, ''


def main():
    survived, broken = [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = {label: pool.submit(run, mutate) for label, mutate in MUTANTS.items()}
        for label, future in futures.items():
            rc, problem = future.result()
            if rc is None:
                broken.append(label)
                print(f'BROKEN   {label}: {problem}')
            elif rc == 0:
                survived.append(label)
                print(f'SURVIVED {label}')
            else:
                print(f'KILLED   {label}')
    if hashlib.sha256(open(WORKFLOW, 'rb').read()).hexdigest() != DIGEST:
        print('FAIL the real workflow changed during the run')
        return 1
    print(f'{len(MUTANTS) - len(survived) - len(broken)} of {len(MUTANTS)} killed, {len(survived)} survived, {len(broken)} broken')
    return 1 if survived or broken else 0


if __name__ == '__main__':
    sys.exit(main())
