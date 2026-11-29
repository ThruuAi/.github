#!/usr/bin/env python3
"""Mutation proof for pr-gate-v4-feed.test.py (`shard-restore: artifact`, ThruuAi/omni237#7107).

Each mutant weakens .github/workflows/dotnet-pr-v4.yml in one way a careless edit could (the token shard job gets the secret
back, the feed job runs the pull request's own script, a mode that runs both job pairs, a verdict that passes without the feed,
...) in a COPY (PR_GATE_V4_WORKFLOW), and the suite must go red on it. The real file is never written: its SHA-256 is compared
before and after. A mutant whose anchor does not occur the stated number of times is reported as broken, so a rewritten workflow
cannot leave a mutant that silently mutates nothing.

    python3 governance/tests/pr-gate-v4-feed.mutations.py
"""
import concurrent.futures
import hashlib
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
WORKFLOW = os.path.join(HERE, '..', '..', '.github', 'workflows', 'dotnet-pr-v4.yml')
TEST = os.path.join(HERE, 'pr-gate-v4-feed.test.py')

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


def in_job(job, anchor, replacement):
    """Replace the anchor once, inside one job (from its header to the next two-space-indented key)."""
    def mutate(text):
        start = text.index(f'\n  {job}:\n')
        end = text.find('\n  # ', start + 1)
        nxt = [i for i in (text.find('\n  ' + k + ':\n', start + 1) for k in ('feed', 'build', 'shard', 'shard-feed', 'shard-once', 'ci', 'plan', 'lane')) if i > 0]
        stop = min(nxt + ([end] if end > 0 else []) or [len(text)])
        body = text[start:stop]
        if body.count(anchor) != 1:
            return None, f'the anchor occurs {body.count(anchor)} times in {job}, expected 1'
        return text[:start] + body.replace(anchor, replacement) + text[stop:], None
    return mutate


MUTANTS = {
    # the secret
    'the tokenless shard gets the secret back': in_job('shard-feed', "          RestoreConfigFile: ${{ runner.temp }}/verified-feed/NuGet.config\n",
                                                      "          RestoreConfigFile: ${{ runner.temp }}/verified-feed/NuGet.config\n          GH_PACKAGES_TOKEN: ${{ secrets.GH_PACKAGES_TOKEN }}\n"),
    'the tokenless shard names the secret in a skipped step': in_job('shard-feed', "      - name: Receive the verified feed\n",
                                                                     "      - name: Receive the verified feed\n        if: ${{ false && secrets.GH_PACKAGES_TOKEN != '' }}\n        run: echo\n      - name: Receive the verified feed\n"),
    'the plan gets the secret': sub("          COMMAND_UAT: ${{ inputs.shards-uat }}\n", "          COMMAND_UAT: ${{ inputs.shards-uat }}\n          GH_PACKAGES_TOKEN: ${{ secrets.GH_PACKAGES_TOKEN }}\n"),
    'a second feed step sees the secret': sub("      - name: Check the feed inputs\n        env:\n", "      - name: Check the feed inputs\n        env:\n          GH_PACKAGES_TOKEN: ${{ secrets.GH_PACKAGES_TOKEN }}\n"),
    # the feed job runs nothing of the pull request
    'the feed takes its scripts from the merge, not the base': sub("git archive 'HEAD^1' -- \"$TOOLS\" | tar -x -C \"$tools\"", "git archive HEAD -- \"$TOOLS\" | tar -x -C \"$tools\""),
    'the feed keeps the pull request checkout': sub("          cd \"$GITHUB_WORKSPACE\"\n          rm -rf candidate\n", "          cd \"$GITHUB_WORKSPACE\"\n"),
    'the feed accepts a head that is not a merge': in_job('feed', '[ "$(wc -w <<< "$parents")" -eq 3 ] ||', 'true ||'),
    'the feed copies a symlink as data': sub('case "$mode" in 100644|100755) ;; *) echo "::error::FAIL feed: $f is not a regular file in the pull request" >&2; exit 1 ;; esac\n', ''),
    'the feed accepts a path with ..': sub('case "/$1/" in */../*|*//*|*/./*) bad "\'$1\' has an empty, \'.\' or \'..\' segment" ;; esac\n', ''),
    'the feed accepts no data files': sub('[ -n "$DATA" ] || bad "feed-data-files names no file"\n', ''),
    'the feed runs the script from the pull request checkout': sub('bash "$RUNNER_TEMP/feed-tools/$TOOLS/$DOWNLOAD" "$RUNNER_TEMP/verified-feed"', 'bash "$GITHUB_WORKSPACE/candidate/$TOOLS/$DOWNLOAD" "$RUNNER_TEMP/verified-feed"'),
    'the feed uploads nothing when the directory is empty': sub("          retention-days: 1\n          if-no-files-found: error\n", "          retention-days: 1\n          if-no-files-found: ignore\n"),
    'the feed runs on a hosted label': in_job('feed', 'runs-on: ${{ fromJSON(inputs.runner-heavy) }}', 'runs-on: ubuntu-24.04'),
    'the feed runs for a dev pull request': sub("github.base_ref == 'uat') && inputs.shard-restore == 'artifact' }}", "github.base_ref == 'uat' || github.base_ref == 'dev') && inputs.shard-restore == 'artifact' }}"),
    'the feed runs in token mode too': sub("github.base_ref == 'uat') && inputs.shard-restore == 'artifact' }}", "github.base_ref == 'uat') }}"),
    # modes
    'the token shard also runs in artifact mode': sub(" && inputs.shard-restore == 'token' }}", " }}"),
    'the tokenless shard also runs in token mode': sub(" && needs.feed.result == 'success' && inputs.shard-restore == 'artifact' && inputs.shard-build == 'per-shard' }}", " && inputs.shard-build == 'per-shard' }}"),
    'the tokenless shard runs without a green feed': sub(" && needs.feed.result == 'success' && inputs.shard-restore == 'artifact' && inputs.shard-build == 'per-shard' }}", " && inputs.shard-restore == 'artifact' && inputs.shard-build == 'per-shard' }}"),
    'the tokenless shard does not wait for the feed': sub("    needs: [plan, feed]\n", "    needs: plan\n"),
    'the plan accepts an unknown mode': sub('''            *) echo "::error::shard-restore is '$MODE': it must be 'token' or 'artifact'"; exit 1 ;;\n''', '            *) ;;\n'),
    'the plan accepts artifact without scripts': sub('[ -n "$TOOLS" ] && [ -n "$DOWNLOAD" ] && [ -n "$REBIND" ] ||', 'true ||'),
    'the default mode is artifact': sub("        required: false\n        default: token\n", "        required: false\n        default: artifact\n"),
    # the tokenless restore
    'the rebind script is taken from the merge': in_job('shard-feed', "git archive 'HEAD^1' -- \"$TOOLS\" | tar -x -C \"$RUNNER_TEMP/feed-tools\"", "git archive HEAD -- \"$TOOLS\" | tar -x -C \"$RUNNER_TEMP/feed-tools\""),
    'the rebind is skipped': in_job('shard-feed', '          bash "$RUNNER_TEMP/feed-tools/$TOOLS/$REBIND" "$RUNNER_TEMP/verified-feed"\n', ''),
    'a rebind that writes no config passes': sub('''          [ -f "$RUNNER_TEMP/verified-feed/NuGet.config" ] && [ ! -L "$RUNNER_TEMP/verified-feed/NuGet.config" ] || { echo "::error::FAIL shard-feed: the rebind script wrote no NuGet.config" >&2; exit 1; }\n''', ''),
    'the restore ignores the verified config': in_job('shard-feed', "          RestoreConfigFile: ${{ runner.temp }}/verified-feed/NuGet.config\n", ""),
    'the restore reads the trees nuget.config': in_job('shard-feed', "          RestoreConfigFile: ${{ runner.temp }}/verified-feed/NuGet.config\n", "          RestoreConfigFile: nuget.config\n"),
    'the shard-feed accepts a head that is not a merge': in_job('shard-feed', '[ "$(git rev-list --parents -n 1 HEAD | wc -w)" -eq 3 ] ||', 'true ||'),
    'the artifact name is shared between runs': sub("          name: shard-feed-${{ github.run_id }}\n          overwrite: true\n          path: ${{ runner.temp }}/verified-feed\n          retention-days: 1\n", "          name: shard-feed\n          overwrite: true\n          path: ${{ runner.temp }}/verified-feed\n          retention-days: 1\n"),
    'the upload name holds the attempt, so a single shard re-run finds no artifact': sub("          name: shard-feed-${{ github.run_id }}\n          overwrite: true\n", "          name: shard-feed-${{ github.run_id }}-${{ github.run_attempt }}\n          overwrite: true\n"),
    'the receive name holds the attempt, so a single shard re-run finds no artifact': in_job('shard-feed', "          name: shard-feed-${{ github.run_id }}\n", "          name: shard-feed-${{ github.run_id }}-${{ github.run_attempt }}\n"),
    'a second run of the feed fails on the existing artifact': in_job('feed', "          overwrite: true\n", ""),
    # drift between the two shard jobs
    'the tokenless shard builds differently': in_job('shard-feed', '-m:2 -p:IncludeSourceRevisionInInformationalVersion=false', '-m:8 -p:IncludeSourceRevisionInInformationalVersion=false'),
    'the tokenless shard loses its hosted refusal': in_job('shard-feed', 'if [ "${RUNNER_ENVIRONMENT:-}" != "self-hosted" ]; then', 'if false; then'),
    'the tokenless shard accepts a filter that selects nothing': in_job('shard-feed', 'if [ "${total:-0}" -eq 0 ]; then', 'if [ "${total:-0}" -eq -1 ]; then'),
    'the tokenless shard cancels its siblings': in_job('shard-feed', '      fail-fast: false\n', '      fail-fast: true\n'),
    # the verdict
    'the verdict ignores the feed': sub('\n' + ' ' * 20 + '[ "$FEED" = success ] || problem "the verified feed was not produced ($FEED)"', ''),
    'the verdict ignores the tokenless shards': sub('[ "$SHARD_FEED" = success ] || problem "not every test shard succeeded ($SHARD_FEED)"\n', ''),
    'the verdict lets the token shards run in artifact mode': sub('[ "$SHARD" = skipped ] || problem "shard-restore is artifact and the token shards ran (shards=$SHARD)"\n', ''),
    'the verdict lets the feed run in token mode': sub('[ "$FEED" = skipped ] && [ "$SHARD_FEED" = skipped ] || problem "shard-restore is token and the feed job ran (feed=$FEED shards-feed=$SHARD_FEED)"\n', ''),
    'the verdict accepts an unknown mode': sub('''*) problem "shard-restore is '$MODE'" ;;''', '*) ;;'),
    'the verdict does not wait for the tokenless shards': sub("    needs: [lane, plan, feed, build, shard, shard-feed, shard-once]\n", "    needs: [lane, plan, feed, build, shard, shard-once]\n"),
    'the verdict is skipped when the feed fails': sub("    needs: [lane, plan, feed, build, shard, shard-feed, shard-once]\n    if: ${{ always() }}\n", "    needs: [lane, plan, feed, build, shard, shard-feed, shard-once]\n    if: ${{ success() }}\n"),
}


def run(mutate):
    mutated, problem = mutate(SOURCE)
    if mutated is None:
        return None, problem
    if mutated == SOURCE:
        return None, 'the mutant changed nothing'
    with tempfile.TemporaryDirectory(prefix='pr-gate-v4-feed-mutant-') as tmp:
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
