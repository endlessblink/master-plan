// Small, bounded shell inspection, not a shell interpreter. Unknown programs remain
// outside this guard's coverage; errors still use the caller's fail-open contract.
import fs from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';

export function realTarget(file) {
  let parent = path.resolve(file), tail = [];
  while (!fs.existsSync(parent)) {
    const next = path.dirname(parent);
    if (next === parent) break;
    tail.unshift(path.basename(parent)); parent = next;
  }
  return path.join(fs.realpathSync(parent), ...tail);
}
export const contains = (root, file) => file === root || file.startsWith(`${root}${path.sep}`);

/** The text of a here-document is data, unless a shell reads it. Its substitutions run when the end word is not quoted. */
export function withoutHereDocuments(text) {
  const lines = text.split('\n'), out = [];
  for (let i = 0; i < lines.length; i++) {
    const docs = [...lines[i].matchAll(/(?<!<)<<(?!<)(-?)[ \t]*(\\?)(['"]?)([A-Za-z_][A-Za-z_0-9.-]*)\3/g)];
    let line = lines[i], at = i; const after = [];
    for (const [whole, tabs, escaped, quoted, end] of docs) {
      const last = lines.findIndex((l, n) => n > at && (tabs ? l.replace(/^\t+/, '') : l) === end);
      if (last < 0) break; // not a here-document after all, or an unfinished one: read as it stands
      const body = lines.slice(at + 1, last).join('\n'), before = line.slice(0, line.indexOf(whole));
      if (/(^|[;&|(\s/])(ba|z|da)?sh(\s+-\S+)*\s*$/.test(before)) after.push(`(\n${body}\n)`);
      else if (!quoted && !escaped) after.push(...(body.match(/\$\((?!\()[^()]*\)|`[^`]*`/g) || []).map((x) => `: ${x}`));
      line = line.replace(whole, ' '); at = last;
    }
    out.push(line, ...after); i = at;
  }
  return out.join('\n');
}

/** Keep quote provenance until expansion, so literal dollars remain paths. */
function tokenizeShell(text) {
  const commands = []; let words = [], pieces = [], quote = null, active = false, inner = [];
  const add = (text, mode) => {
    const previous = pieces.at(-1);
    if (previous?.mode === mode) previous.text += text; else pieces.push({ text, mode });
    active = true;
  };
  const flushWord = () => { if (active) words.push(pieces); pieces = []; active = false; };
  const flush = () => { flushWord(); if (words.length || inner.length) { if (inner.length) words.inner = inner; commands.push(words); } words = []; inner = []; };
  const scope = (kind) => { flush(); commands.push(Object.assign([], { scope: kind })); };
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (ch === '\\' && quote !== "'" && i + 1 < text.length) {
      if (quote === '"' && !'$`"\\\n'.includes(text[i + 1])) add(ch, 'double');
      else { const escaped = text[++i]; if (escaped !== '\n') add(escaped, 'literal'); }
      continue;
    }
    if (quote === "'") { if (ch === quote) quote = null; else add(ch, 'literal'); continue; }
    // Command/arithmetic substitution is one unresolved word, never evaluated; the commands in it are inspected like any other.
    if (ch === '$' && text[i + 1] === '(') {
      const start = i; let level = 1; i += 2;
      for (; i < text.length && level; i++) { if (text[i] === '(') level++; else if (text[i] === ')') level--; }
      if (level) throw Error('unfinished shell substitution');
      if (text[start + 2] !== '(') inner.push(text.slice(start + 2, i - 1)); // its commands run too
      add(text.slice(start, i), quote ? 'double' : 'unquoted'); i--; continue;
    }
    if (ch === '`') {
      const end = text.indexOf('`', i + 1);
      if (end < 0) throw Error('unfinished shell substitution');
      inner.push(text.slice(i + 1, end)); add(text.slice(i, end + 1), quote ? 'double' : 'unquoted'); i = end; continue;
    }
    if (quote) { if (ch === quote) quote = null; else add(ch, 'double'); continue; }
    if (ch === '"' || ch === "'") { quote = ch; active = true; continue; }
    if (ch === '(' || ch === ')') { scope(ch === '(' ? 'open' : 'close'); continue; }
    if (ch === '&' && text[i + 1] === '>') continue; // &>file is a redirection like any other
    if (';|&\n'.includes(ch)) { flush(); continue; }
    if (/\s/.test(ch)) { flushWord(); continue; }
    if (ch === '>') {
      flushWord(); let op = '>'; if (text[i + 1] === '>') { op += '>'; i++; } else if (text[i + 1] === '|') i++;
      words.push([{ text: `\0${op}`, mode: 'literal' }]);
      if (text[i + 1] === '&') { i++; if (/[\d-]/.test(text[i + 1] || '')) add('&', 'literal'); } // 2>&1 writes no file, >&file does
      continue;
    }
    add(ch, 'unquoted');
  }
  if (quote) throw Error('unfinished shell quote');
  flush(); return commands;
}

function expandWord(pieces, variables) {
  let reason = null;
  const value = pieces.map(({ text, mode }) => {
    if (mode === 'literal') return text;
    return text.replace(/\$\{[^}]*\}|\$[A-Za-z_][A-Za-z_0-9]*|\$\([^]*?\)|`[^`]*`|\$[0-9?*!@#$-]/g, expression => {
      const name = /^\$(?:([A-Za-z_][A-Za-z_0-9]*)|\{([A-Za-z_][A-Za-z_0-9]*)\})$/.exec(expression);
      if (!name) { reason ||= `Unsupported shell expansion ${expression}`; return expression; }
      const key = name[1] || name[2], entry = variables.get(key);
      if (!entry || entry.reason) { reason ||= `Unresolved shell variable ${key}${entry?.reason ? `: ${entry.reason}` : ''}`; return expression; }
      if (mode === 'unquoted' && /[\s*?[]/.test(entry.value)) { reason ||= `Unresolved shell word splitting for ${key}`; return expression; }
      return entry.value;
    });
  }).join('');
  return { value, reason };
}
const assignment = word => /^([A-Za-z_][A-Za-z_0-9]*)=(.*)$/s.exec(word.value);
const assign = (variables, word) => { const match = assignment(word); if (match) variables.set(match[1], { value: match[2], reason: word.reason }); };
const redirectsOf = words => words.flatMap((word, i) => word.value.startsWith('\0') ? [i] : []);
function commandWords(words) {
  const result = words.map(word => word.value.startsWith('\0') ? word.value.slice(1) : word.value);
  result.redirects = redirectsOf(words);
  result.unresolved = new Map(words.flatMap((word, i) => word.reason ? [[i, word.reason]] : []));
  return result;
}
function withoutRedirects(words) {
  const redirected = new Set(redirectsOf(words).flatMap(i => [i, i + 1]));
  return words.filter((_, i) => !redirected.has(i));
}

// Words that stand before a command and do not change what it does. A number: how many words of its own come first; then the options that take a value.
const KEYWORDS = new Set(['if', 'then', 'elif', 'else', 'do', 'while', 'until', '!', '{']);
const BEFORE = { nohup: [0], setsid: [0], time: [0, '-f', '-o'], builtin: [0], stdbuf: [0, '-i', '-o', '-e'], nice: [0, '-n'], ionice: [0, '-c', '-n', '-p'],
  xargs: [0, '-I', '-n', '-P', '-L', '-d', '-a', '-s', '-E'], timeout: [1, '-s', '-k', '--signal', '--kill-after'], sudo: [0, '-u', '-g', '-U', '-C', '-h', '-p', '-D', '-R', '-T'], doas: [0, '-u', '-C'] };
function withoutWrappers(w) {
  for (;;) {
    if (KEYWORDS.has(w[0]?.value)) { w.shift(); continue; }
    const name = path.basename(w[0]?.value || ''), own = Object.hasOwn(BEFORE, name) ? BEFORE[name] : null;
    if (!own) return;
    w.shift();
    while (w[0]?.value.startsWith('-')) { const option = w.shift().value; if (own.slice(1).includes(option)) w.shift(); if (option === '--') break; }
    for (let n = own[0]; n > 0; n--) w.shift();
    while (['sudo', 'doas'].includes(name) && assignment(w[0] || { value: '' })) w.shift();
  }
}

/** Bounded expansion of simple scalar variables only. No shell code is run.
 * The optional environment is explicit so tests never depend on caller values. */
export function shellCommands(text, depth = 0, environment = process.env) {
  if (depth > 4) throw Error('shell wrappers exceed inspection depth');
  const variables = new Map(Object.entries(environment).filter(([, v]) => typeof v === 'string').map(([key, value]) => [key, { value, reason: null }]));
  const exported = new Map(variables), commands = [];
  const known = map => Object.fromEntries([...map].filter(([, entry]) => !entry.reason).map(([key, entry]) => [key, entry.value]));
  for (const original of tokenizeShell(withoutHereDocuments(text))) {
    if (original.scope) { commands.push(original); continue; }
    if (original.inner) commands.push(Object.assign([], { scope: 'open' }), ...original.inner.flatMap(part => shellCommands(part, depth + 1, known(variables))), Object.assign([], { scope: 'close' }));
    let w = original.map(pieces => expandWord(pieces, variables));
    withoutWrappers(w);
    const prefix = [];
    while (assignment(w[0] || { value: '' })) prefix.push(w.shift());
    if (!w.length) { for (const item of prefix) { assign(variables, item); if (exported.has(assignment(item)[1])) assign(exported, item); } continue; }
    if (w[0].value === 'export') {
      for (const item of withoutRedirects(w).slice(1)) {
        if (assignment(item)) { assign(variables, item); assign(exported, item); }
        else if (/^[A-Za-z_][A-Za-z_0-9]*$/.test(item.value) && variables.has(item.value)) exported.set(item.value, variables.get(item.value));
      }
      if (redirectsOf(w).length) commands.push(commandWords(w));
      continue;
    }
    if (w[0].value === 'unset') {
      for (const item of withoutRedirects(w).slice(1)) { variables.delete(item.value); exported.delete(item.value); }
      if (redirectsOf(w).length) commands.push(commandWords(w));
      continue;
    }
    let inside = null;
    const childEnv = new Map(exported); for (const item of prefix) assign(childEnv, item);
    while (['env', 'command', 'exec', 'rtk'].includes(path.basename(w[0]?.value || ''))) {
      const wrapper = path.basename(w.shift().value);
      if (wrapper === 'rtk' && w[0]?.value === 'proxy') w.shift();
      while (w.length && (w[0].value.startsWith('-') || assignment(w[0]))) {
        const arg = w.shift();
        if (assignment(arg)) assign(childEnv, arg);
        if (wrapper === 'env' && ['-i', '--ignore-environment'].includes(arg.value)) childEnv.clear();
        if (wrapper === 'env' && ['-u', '--unset'].includes(arg.value)) childEnv.delete(w.shift()?.value);
        if (wrapper === 'env' && arg.value.startsWith('--unset=')) childEnv.delete(arg.value.slice(8));
        if (wrapper === 'env' && ['-C', '--chdir'].includes(arg.value)) inside = w.shift();
        if (wrapper === 'env' && arg.value.startsWith('--chdir=')) inside = { ...arg, value: arg.value.slice(8) };
        if (wrapper === 'env' && ['-S', '--split-string'].includes(arg.value)) throw Error('env string wrapper needs a shell-specific check');
      }
    }
    withoutWrappers(w);
    const name = path.basename(w[0]?.value || '');
    if (name === 'git') for (const [key, option] of [['GIT_WORK_TREE', '--work-tree'], ['GIT_DIR', '--git-dir']]) { // the same as the option, said in the environment
      const set = childEnv.get(key);
      if (set && set.value !== environment[key]) w.splice(1, 0, { value: option, reason: null }, { value: set.value, reason: set.reason });
    }
    if (inside) {
      const rest = commandWords(w), wrap = (kind) => Object.assign([], { scope: kind });
      commands.push(wrap('open'), commandWords([{ value: 'cd', reason: null }, inside]), rest, wrap('close')); continue;
    }
    if (name === 'eval' && w.length > 1) {
      const unknown = w.find(word => word.reason);
      if (unknown) { const result = [name]; result.unresolved = new Map([[0, unknown.reason]]); result.coverageNotes = [unknown.reason]; commands.push(result); continue; }
      commands.push(...shellCommands(w.slice(1).map(word => word.value.replace('\0', '')).join(' '), depth + 1, known(variables))); continue;
    }
    const wrapped = name === 'lean-ctx' && w[1]?.value === '-c' || /^(ba|z|da)?sh$/.test(name) && /^-[a-z]*c$/.test(w[1]?.value || '');
    if (wrapped && w[2]) {
      if (redirectsOf(w).length) commands.push(commandWords(w));
      if (w[2].reason) { const result = [name]; result.unresolved = new Map([[0, w[2].reason]]); result.coverageNotes = [w[2].reason]; commands.push(result); continue; }
      commands.push(Object.assign([], { scope: 'open' }), ...shellCommands(w[2].value, depth + 1, known(childEnv)), Object.assign([], { scope: 'close' })); continue;
    }
    const result = commandWords(w);
    if (result.length) commands.push(result);
  }
  return commands;
}

/** Resolve by token index, not text: '$L' and "$L" can occur in one command. */
export function resolveShellPath(words, index, cwd, { offset = 0 } = {}) {
  if (words.unresolved?.has(index)) return { path: null, reason: words.unresolved.get(index) };
  const value = words[index]?.slice(offset);
  if (!value) return { path: null, reason: 'Unresolved empty shell path' };
  if (!cwd && !path.isAbsolute(value)) return { path: null, reason: 'Unresolved shell current directory for relative path' };
  if (path.isAbsolute(value)) return { path: path.resolve(value), reason: null };
  return { path: path.resolve(cwd, value), reason: null };
}

const options = (args) => args.slice(0, args.includes('--') ? args.indexOf('--') : args.length);
const flag = (args, short, long) => options(args).some((a) => a === long || (short && /^-[^-]/.test(a) && a.slice(1).includes(short)));
export const gitDryRun = (sub, args) => ['clean', 'push'].includes(sub) && flag(args, 'n', '--dry-run');
/** The branches a push takes away on the other side; '*' for all that are not here. */
export function deletedOnRemote(args) {
  const plain = args.filter((a) => !a.startsWith('-')), refs = plain.slice(1), name = (a) => a.replace(/^\+?:?(refs\/heads\/)?/, '');
  if (args.includes('--mirror') || args.includes('--prune')) return ['*'];
  return flag(args, 'd', '--delete') ? refs.map(name) : refs.filter((a) => /^\+?:./.test(a)).map(name);
}
export function destructiveGit(sub, args) {
  if (sub === 'reset' && options(args).some((a) => a === '--hard' || a.startsWith('--hard='))) return 'git reset --hard discards work';
  if (sub === 'clean' && flag(args, 'f', '--force') && !flag(args, 'n', '--dry-run')) return 'git clean --force discards uncommitted files';
  if (sub === 'push' && !flag(args, 'n', '--dry-run') && deletedOnRemote(args).some((b) => /^(main|master)$/.test(b))) return 'it deletes the main branch on the remote';
  if (sub === 'push' && !flag(args, 'n', '--dry-run') && (flag(args, 'f', '--force') || args.some((a) => /^--force-(with-lease|if-includes)(=|$)/.test(a) || a.startsWith('+')))) return 'force-push replaces remote history';
  return null;
}

/** Only paths the program changes, not source files it reads. Preserve indexes
 * through inline option prefixes so unresolved variables never become paths. */
function writeTargetSpecs(w) {
  const redirected = new Set((w.redirects || []).flatMap(i => [i, i + 1]));
  const name = path.basename(w[0]);
  const args = w.slice(1).map((value, i) => ({ value, index: i + 1, offset: 0 })).filter(arg => !redirected.has(arg.index));
  const plain = args.filter(arg => !arg.value.startsWith('-'));
  if (['cp', 'install', 'ln'].includes(name)) {
    const target = args.findIndex(arg => arg.value === '-t' || arg.value === '--target-directory');
    const inline = args.find(arg => arg.value.startsWith('--target-directory='));
    const attached = args.find(arg => /^-t.+/.test(arg.value));
    return inline ? [{ ...inline, offset: inline.value.indexOf('=') + 1 }] : attached ? [{ ...attached, offset: 2 }] : target >= 0 ? [args[target + 1]].filter(Boolean) : plain.slice(-1);
  }
  if (name === 'mv') return plain;
  if (name === 'sed') return flag(args.map(arg => arg.value), 'i', '--in-place') || args.some(arg => arg.value.startsWith('--in-place=')) ? plain.slice(1) : [];
  if (name === 'dd') return args.filter(arg => arg.value.startsWith('of=')).map(arg => ({ ...arg, offset: 3 }));
  if (name === 'rsync') return plain.slice(-1);
  if (name === 'perl') return args.some(arg => /^-(?![MIm])[a-zA-Z0-9]*i/.test(arg.value)) ? plain.slice(1) : [];
  if (name === 'find') {
    const end = args.findIndex(arg => /^[-(!]/.test(arg.value)), roots = end < 0 ? args : args.slice(0, end);
    const runs = args.flatMap((arg, i) => /^-(exec|execdir|ok|okdir)$/.test(arg.value) ? [path.basename(args[i + 1]?.value || '')] : []);
    const edits = args.some(arg => arg.value === '-delete') || runs.some(run => /^(rm|mv|cp|truncate|touch|tee|chmod|shred|unlink|git|(ba|z|da)?sh)$/.test(run)
      || ['sed', 'perl'].includes(run) && args.some(arg => /^-[a-zA-Z]*i/.test(arg.value) && !/^-i(name|regex|path|lname|wholename)/.test(arg.value)));
    return !edits ? [] : roots.length ? roots : [{ value: '.', index: -1, offset: 0 }];
  }
  if (['unlink', 'shred', 'rm', 'touch', 'truncate', 'tee', 'mkdir', 'rmdir', 'chmod'].includes(name)) return plain;
  return [];
}
export function writeTargets(w) { return writeTargetSpecs(w).map(arg => arg.value.slice(arg.offset)); }
export function writeTargetPaths(w, cwd) { return writeTargetSpecs(w).map(arg => arg.index < 0 ? resolveShellPath([arg.value], 0, cwd) : resolveShellPath(w, arg.index, cwd, { offset: arg.offset })); }

export function removesTracked(w, dir, actingWorktree, worktreeOf) {
  if (path.basename(w[0]) !== 'rm' || !flag(w.slice(1), 'r', '--recursive') && !flag(w.slice(1), 'R', '--recursive') || !flag(w.slice(1), 'f', '--force')) return false;
  for (const resolved of writeTargetPaths(w, dir)) {
    if (!resolved.path) continue; // caller reports unresolved coverage; never invent cwd/$VAR
    const target = realTarget(resolved.path);
    if (actingWorktree && contains(target, actingWorktree)) return true;
    const wt = worktreeOf(target);
    if (!wt) continue;
    const r = spawnSync('git', ['-C', wt, 'ls-files', '-z', '--', target], { encoding: 'utf8', timeout: 500, maxBuffer: 1024 * 1024 });
    if (r.error || r.status !== 0) throw Error('could not inspect tracked removal targets');
    if (r.stdout) return true;
  }
  return false;
}
