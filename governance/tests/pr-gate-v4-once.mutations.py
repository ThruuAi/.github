#!/usr/bin/env python3
"""Mutation proof for pr-gate-v4-once.test.py (`shard-build: once`, ThruuAi/omni237#7169).

Each mutant weakens .github/workflows/dotnet-pr-v4.yml in one way a careless edit could (a shard that gets the secret, a pack
that leaves the manifests' build paths in place, an unpack that skips the digest, a path or a link check, a verdict that passes
without the build, ...) in a COPY (PR_GATE_V4_WORKFLOW), and the suite must go red on it. The real file is never written: its SHA-256 is compared
before and after. A mutant whose anchor does not occur the stated number of times is reported as broken, so a rewritten workflow
cannot leave a mutant that silently mutates nothing.

    python3 governance/tests/pr-gate-v4-once.mutations.py
"""
import concurrent.futures
import hashlib
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
WORKFLOW = os.path.join(HERE, '..', '..', '.github', 'workflows', 'dotnet-pr-v4.yml')
TEST = os.path.join(HERE, 'pr-gate-v4-once.test.py')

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
    # the secret never reaches a shard
    'the once shard gets the secret': in_job('shard-once', "      - name: Unpack the test output\n        env:\n", "      - name: Unpack the test output\n        env:\n          GH_PACKAGES_TOKEN: ${{ secrets.GH_PACKAGES_TOKEN }}\n"),
    'the build step sees the secret': in_job('build', "      - name: Build (Release)\n        env:\n", "      - name: Build (Release)\n        env:\n          GH_PACKAGES_TOKEN: ${{ secrets.GH_PACKAGES_TOKEN }}\n"),
    'the pack step sees the secret': in_job('build', "      - name: Pack the test output\n        id: pack\n", "      - name: Pack the test output\n        id: pack\n        env:\n          GH_PACKAGES_TOKEN: ${{ secrets.GH_PACKAGES_TOKEN }}\n"),
    'once is accepted with the token restore mode': sub("""              [ "$MODE" = artifact ] || { echo "::error::shard-build is 'once' and shard-restore is '$MODE': once needs shard-restore 'artifact', so no shard holds the package token"; exit 1; }\n""", '              true\n'),
    'the plan accepts an unknown build mode': sub("""            *) echo "::error::shard-build is '$BUILD': it must be 'per-shard' or 'once'"; exit 1 ;;\n""", '            *) ;;\n'),
    'the default build mode is once': sub("        required: false\n        default: per-shard\n", "        required: false\n        default: once\n"),
    # which jobs run in which mode
    'the tokenless shard also runs in once mode': sub(" && inputs.shard-restore == 'artifact' && inputs.shard-build == 'per-shard' }}", " && inputs.shard-restore == 'artifact' }}"),
    'the build runs in per-shard mode too': in_job('build', " && inputs.shard-build == 'once' }}", " }}"),
    'the once shard runs without a green build': in_job('shard-once', " && needs.build.result == 'success'", ""),
    'the once shard runs without a green feed': in_job('shard-once', " && needs.feed.result == 'success'", ""),
    'the once shard does not wait for the build': sub("    needs: [plan, feed, build]\n", "    needs: [plan, feed]\n"),
    'the once shard runs in per-shard mode': in_job('shard-once', " && inputs.shard-build == 'once' }}", " }}"),
    'the once shards cancel their siblings': in_job('shard-once', '      fail-fast: false\n', '      fail-fast: true\n'),
    'the once shard loses its hosted refusal': in_job('shard-once', 'if [ "${RUNNER_ENVIRONMENT:-}" != "self-hosted" ]; then', 'if false; then'),
    'the once shard persists the checkout credentials': in_job('shard-once', 'persist-credentials: false', 'persist-credentials: true'),
    'the build runs on a hosted label': in_job('build', 'runs-on: ${{ fromJSON(inputs.runner-heavy) }}', 'runs-on: ubuntu-24.04'),
    'the build loses its hosted refusal': in_job('build', 'if [ "${RUNNER_ENVIRONMENT:-}" != "self-hosted" ]; then', 'if false; then'),
    'the build is not the shard job before its restore': in_job('build', '-m:2 -p:IncludeSourceRevisionInInformationalVersion=false', '-m:8 -p:IncludeSourceRevisionInInformationalVersion=false'),
    # the artifact
    'the upload name holds the attempt, so a single shard re-run finds no artifact': sub("          name: test-output-${{ github.run_id }}\n          overwrite: true\n", "          name: test-output-${{ github.run_id }}-${{ github.run_attempt }}\n          overwrite: true\n"),
    'the download name holds the attempt': in_job('shard-once', "          name: test-output-${{ github.run_id }}\n", "          name: test-output-${{ github.run_id }}-${{ github.run_attempt }}\n"),
    'the artifact name is shared between runs': sub("          name: test-output-${{ github.run_id }}\n          overwrite: true\n", "          name: test-output\n          overwrite: true\n"),
    'a second run of the build fails on the existing artifact': sub("          name: test-output-${{ github.run_id }}\n          overwrite: true\n", "          name: test-output-${{ github.run_id }}\n"),
    'the upload passes with no files': sub("          compression-level: 0\n          retention-days: 2\n          if-no-files-found: error\n", "          compression-level: 0\n          retention-days: 2\n          if-no-files-found: ignore\n"),
    'the upload compresses the archive again': sub("          compression-level: 0\n", ""),
    # the pack
    'the pack carries no obj content root': sub('if "obj" in rel.split("/") and not rel.startswith("..") and os.path.isdir(rel):', 'if False and os.path.isdir(rel):'),
    'the pack carries the sources': sub('paths = sorted(set(bins) | extra)\n', 'paths = sorted(set(bins) | extra | {"src"})\n'),
    'the pack passes with no Release output': sub('assert bins, "FAIL pack: the build left no bin/Release directory"\n', ''),
    'the pack publishes the wrong digest': sub('handle.write(f"sha256={info[\'sha256\']}\\n', 'handle.write(f"sha256={\'0\' * 64}\\n'),
    'the pack publishes no build workspace': sub('workspace={ws}\\nworkspace-real={ws_real}\\n', 'workspace=\\nworkspace-real=\\n'),
    'the pack ignores a failing tar': sub('assert tar.wait() == 0, "FAIL pack: tar failed"\n', 'tar.wait()\n'),
    'the pack stops after the first Release output': sub('                  bins.append(rel)\n                  names[:] = []\n', '                  bins.append(rel)\n                  names[:] = []\n                  break\n'),
    # the unpack
    'the unpack leaves the build paths in the manifests': sub('                      return new + value[len(old):]\n', '                      return value\n'),
    'the unpack rewrites the workspace but not the NuGet folder': sub('[(os.environ["BUILD_NUGET"], nuget), (os.environ["BUILD_WS"], ws), (os.environ["BUILD_WS_REAL"], ws)]', '[(os.environ["BUILD_WS"], ws), (os.environ["BUILD_WS_REAL"], ws)]'),
    'the unpack accepts a content root that is missing': sub('          if missing:\n', '          if False:\n'),
    'the unpack skips the digest check': sub('          if digest.hexdigest() != want:\n', '          if False:\n'),
    'the unpack accepts a missing digest': sub('          if not re.fullmatch(r"[0-9a-f]{64}", want):\n', '          if False:\n'),
    'the unpack accepts a path outside bin/Release and obj': sub('                  if not plain(m.name) or not allowed.match(m.name) or m.name.split("/")[0] == ".git":\n', '                  if False:\n'),
    'the unpack accepts an absolute or .. path': sub('return bool(name) and not name.startswith("/") and "\\\\" not in name and not {"", ".", ".."} & set(parts)', 'return True'),
    'the unpack accepts a .git path': sub(' or m.name.split("/")[0] == ".git":', ':'),
    'the unpack accepts a symlink or a device': sub('                  if not (m.isfile() or m.isdir() or m.islnk()):\n', '                  if False:\n'),
    'the unpack accepts a hard link out': sub('                  if m.islnk() and not (plain(m.linkname) and allowed.match(m.linkname)):\n', '                  if False:\n'),
    'the unpack extracts before it looks at the members': sub('              members = tar.getmembers()\n', '              members = tar.getmembers()\n              tar.extractall(ws, members=members, filter="fully_trusted")\n'),
    'the unpack does not refuse an empty archive': sub('              if not members:\n                  fail("the archive is empty")\n', ''),
    'the unpack does not need the archive to be a regular file': sub('          if not os.path.isfile(archive) or os.path.islink(archive):\n', '          if False:\n'),
    'the unpack drops the hard links': sub('tar.extractall(ws, members=members, filter="data")', 'tar.extractall(ws, members=[m for m in members if not m.islnk()], filter="data")'),
    # the shard's test
    'the once shard runs a project, not the built assembly': in_job('shard-once', 'dotnet test "${built[0]}" --nologo "${args[@]}"', 'dotnet test "$PROJECT" --no-build --nologo "${args[@]}"'),
    'the once shard loses the hang guard': in_job('shard-once', '--blame-hang --blame-hang-timeout "$HANG" --blame-hang-dump-type mini', '--blame-hang-timeout "$HANG"'),
    'the once shard ignores the filter': in_job('shard-once', '[ -n "$FILTER" ] && args+=(--filter "$FILTER")', 'true'),
    'the once shard accepts a filter that selects nothing': in_job('shard-once', 'if [ "${total:-0}" -eq 0 ]; then', 'if [ "${total:-0}" -eq -1 ]; then'),
    'the once shard accepts no assembly or two': in_job('shard-once', '[ "${#built[@]}" -eq 1 ] && [ -f "${built[0]}" ] ||', 'true ||'),
    'the once shard unpacks after it tests': sub("      - name: Unpack the test output\n", "      - name: Unpack the test output (late)\n"),
    'the once shard rebuilds': in_job('shard-once', '          dotnet test "${built[0]}" --nologo "${args[@]}" \\\n', '          dotnet build "$PROJECT" -c Release\n          dotnet test "${built[0]}" --nologo "${args[@]}" \\\n'),
    # the projects the build takes from the plan
    'the build takes any project path': in_job('build', '[[ $p =~ ^[A-Za-z0-9._][A-Za-z0-9._/-]*\\.(cs|fs|vb)proj$ ]] && [ "${#p}" -le 200 ] ||', 'true ||'),
    'the build accepts a path with ..': in_job('build', """            case "/$p/" in */../*|*//*|*/./*) echo "::error::FAIL build: '$p' has an empty, '.' or '..' segment"; exit 1 ;; esac\n""", ''),
    'the build accepts a symlinked project': in_job('build', '[ -f "$p" ] && [ ! -L "$p" ] ||', '[ -f "$p" ] ||'),
    'the build accepts an empty plan': in_job('build', """          [ -n "$PROJECTS" ] || { echo "::error::FAIL build: the plan named no project to build"; exit 1; }\n""", ''),
    'the build restores only the first project': in_job('build', '          for t in "${targets[@]}"; do dotnet restore "$t" --nologo -v q "${extra[@]}"; done\n', '          for t in "${targets[0]}"; do dotnet restore "$t" --nologo -v q "${extra[@]}"; done\n'),
    'the plan publishes no projects': sub('          echo "projects=$projects" >> "$GITHUB_OUTPUT"\n', ''),
    'the plan publishes duplicate projects': sub('if m["project"] not in seen]', 'if True]'),
    # the verdict
    'the verdict ignores the build': sub('                [ "$BUILD" = success ] || problem "the one build did not succeed ($BUILD)"\n', ''),
    'the verdict ignores the once shards': sub('                [ "$SHARD_ONCE" = success ] || problem "not every test shard succeeded ($SHARD_ONCE)"\n', ''),
    'the verdict lets the per-shard jobs run in once mode': sub('                [ "$SHARD" = skipped ] && [ "$SHARD_FEED" = skipped ] || problem "shard-build is once and the per-shard jobs ran (shards=$SHARD shards-feed=$SHARD_FEED)"\n', ''),
    'the verdict lets the build run in per-shard mode': sub('                [ "$BUILD" = skipped ] && [ "$SHARD_ONCE" = skipped ] || problem "shard-build is per-shard and the build job or the once shards ran (build=$BUILD shards-once=$SHARD_ONCE)"\n', ''),
    'the verdict accepts once with the token restore mode': sub("""                [ "$MODE" = artifact ] || problem "shard-build is once and shard-restore is '$MODE', not artifact"\n""", ''),
    'the verdict accepts an unknown build mode': sub("""              *) problem "shard-build is '$BUILD_MODE'" ;;\n""", '              *) ;;\n'),
    'the verdict lets the dev gate run the build': sub(' && [ "$BUILD" = skipped ] && [ "$SHARD_ONCE" = skipped ] || problem "the dev gate ran', ' || problem "the dev gate ran'),
    'the verdict does not wait for the build': sub("    needs: [lane, plan, feed, build, shard, shard-feed, shard-once]\n    if: ${{ always() }}\n", "    needs: [lane, plan, feed, shard, shard-feed, shard-once]\n    if: ${{ always() }}\n"),
    'the verdict does not wait for the once shards': sub("    needs: [lane, plan, feed, build, shard, shard-feed, shard-once]\n    if: ${{ always() }}\n", "    needs: [lane, plan, feed, build, shard, shard-feed]\n    if: ${{ always() }}\n"),
    'the verdict is skipped when the build fails': sub("    needs: [lane, plan, feed, build, shard, shard-feed, shard-once]\n    if: ${{ always() }}\n", "    needs: [lane, plan, feed, build, shard, shard-feed, shard-once]\n    if: ${{ success() }}\n"),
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
