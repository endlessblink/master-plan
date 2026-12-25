import test from 'node:test';
import assert from 'node:assert/strict';
import * as shell from '../board/shell-policy.mjs';

test('simple shell assignments resolve the actual redirect path instead of a dollar-named folder', () => {
  const [command] = shell.shellCommands('L=/tmp/build-logs; node check.mjs > "$L/private-check.log"', 0, {});
  assert.equal(command.at(-1), '/tmp/build-logs/private-check.log');
});

test('provided environment and assignment chaining resolve without invoking shell commands', () => {
  const [command] = shell.shellCommands('ROOT=/tmp; L="${ROOT}/build"; touch "$L/out" "$EXTERNAL/log"', 0, { EXTERNAL: '/scratch' });
  assert.deepEqual(command.slice(1), ['/tmp/build/out', '/scratch/log']);
});

test('literal dollars remain literal while unknown expansions have no filesystem target', () => {
  const [command] = shell.shellCommands("touch '$L/literal' \\$L/escaped \"$UNKNOWN/log\" '${UNKNOWN}/literal'", 0, {});
  assert.equal(typeof shell.resolveShellPath, 'function');
  assert.deepEqual(shell.resolveShellPath(command, 1, '/own'), { path: '/own/$L/literal', reason: null });
  assert.deepEqual(shell.resolveShellPath(command, 2, '/own'), { path: '/own/$L/escaped', reason: null });
  assert.equal(shell.resolveShellPath(command, 3, '/own').path, null);
  assert.match(shell.resolveShellPath(command, 3, '/own').reason, /UNKNOWN/);
  assert.equal(shell.resolveShellPath(command, 4, '/own').path, '/own/${UNKNOWN}/literal');
});

test('unknown substitutions stay explicitly unresolved and never execute', () => {
  for (const input of ['L=$(printf /outside); touch "$L/x"', 'touch "${L:-/outside}/x"', 'touch "`printf /outside`/x"']) {
    const command = shell.shellCommands(input, 0, {}).find(w => w[0] === 'touch'); // the commands inside a substitution are listed too
    assert.equal(typeof shell.writeTargetPaths, 'function');
    const targets = shell.writeTargetPaths(command, '/own');
    assert.equal(targets[0].path, null, input); assert.match(targets[0].reason, /unresolved|unsupported/i);
  }
});

test('nested shell wrappers only inherit exported or command environment assignments', () => {
  const commands = text => shell.shellCommands(text, 0, {}).filter(w => !w.scope); // without the marks of where a subshell begins and ends
  const [envCommand] = commands("env L=/outside bash -c 'touch \"$L/file\"'");
  assert.equal(envCommand[1], '/outside/file');
  const [localCommand] = commands("L=/outside; bash -c 'touch \"$L/file\"'");
  assert.equal(shell.resolveShellPath(localCommand, 1, '/own').path, null);
  const [exportCommand] = commands("export L=/outside; lean-ctx -c 'touch \"$L/file\"'");
  assert.equal(exportCommand[1], '/outside/file');
});

test('prefix assignments do not change expansion of the same command arguments', () => {
  const [command] = shell.shellCommands('L=/outside touch "$L/file"', 0, { L: '/original' });
  assert.equal(command[1], '/original/file');
});

test('unknown current directory never turns a relative path into a guessed target', () => {
  const [command] = shell.shellCommands('touch relative /known/absolute', 0, {});
  assert.equal(shell.resolveShellPath(command, 1, null).path, null);
  assert.match(shell.resolveShellPath(command, 1, null).reason, /directory/i);
  assert.deepEqual(shell.resolveShellPath(command, 2, null), { path: '/known/absolute', reason: null });
});

test('inline write options retain expansion metadata and known destructive targets remain inspectable', () => {
  const [copy] = shell.shellCommands('cp --target-directory="$DEST" file', 0, { DEST: '/held' });
  assert.deepEqual(shell.writeTargetPaths(copy, '/own'), [{ path: '/held', reason: null }]);
  const [dd] = shell.shellCommands('dd if=input of="$UNKNOWN/out"', 0, {});
  assert.equal(shell.writeTargetPaths(dd, '/own')[0].path, null);
  const [rm] = shell.shellCommands('rm -rf "$DIR"', 0, { DIR: '/held' });
  assert.equal(shell.removesTracked(rm, '/own', '/held', () => null), true);
});

test('export and unset retain their redirects without treating output paths as variables', () => {
  for (const text of ['export L=value > /held/output', 'unset L >> /held/output']) {
    const commands = shell.shellCommands(text, 0, {});
    const redirects = commands.flatMap(w => (w.redirects || []).map(i => shell.resolveShellPath(w, i + 1, '/own')));
    assert.deepEqual(redirects, [{ path: '/held/output', reason: null }], text);
  }
  const commands = shell.shellCommands('export L=value > ACCIDENTAL=/held; touch "$ACCIDENTAL/file"', 0, {});
  assert.equal(shell.resolveShellPath(commands.at(-1), 1, '/own').path, null, 'redirect filename is not an exported assignment');
});

test('outer shell-wrapper redirects stay visible alongside the inspected inner command', () => {
  for (const text of ["bash -c 'touch /held/inner' > /held/outer", "lean-ctx -c 'echo result' >> /held/outer"]) {
    const commands = shell.shellCommands(text, 0, {});
    assert.ok(commands.some(w => w.includes('touch') || w.includes('echo')), 'inner command stays inspected');
    const redirects = commands.flatMap(w => (w.redirects || []).map(i => shell.resolveShellPath(w, i + 1, '/own')));
    assert.deepEqual(redirects, [{ path: '/held/outer', reason: null }]);
  }
});
