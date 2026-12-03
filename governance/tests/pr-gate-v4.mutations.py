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


MAIN_AS_TEST = "((github.base_ref == 'test' || github.base_ref == 'main') && 'test' || 'dev')"

MUTANTS = {
    'verdict skipped when the lane fails (success() instead of always())': sub("    if: ${{ always() }}\n", "    if: ${{ success() }}\n"),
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
    'the lane runs on a hosted label': sub("runs-on: ${{ fromJSON(inputs.runner-heavy) }}", "runs-on: ubuntu-24.04", expected=3),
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
        done = subprocess.run([sys.executable, TEST], env={**os.environ, 'PR_GATE_V4_WORKFLOW': path}, capture_output=True, text=True, timeout=900)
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
