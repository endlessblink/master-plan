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

/** Keep quote provenance until expansion, so literal dollars remain paths. */
function tokenizeShell(text) {
  const commands = []; let words = [], pieces = [], quote = null, active = false;
  const add = (text, mode) => {
    const previous = pieces.at(-1);
    if (previous?.mode === mode) previous.text += text; else pieces.push({ text, mode });
    active = true;
  };
  const flushWord = () => { if (active) words.push(pieces); pieces = []; active = false; };
  const flush = () => { flushWord(); if (words.length) commands.push(words); words = []; };
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (ch === '\\' && quote !== "'" && i + 1 < text.length) {
      if (quote === '"' && !'$`"\\\n'.includes(text[i + 1])) add(ch, 'double');
      else { const escaped = text[++i]; if (escaped !== '\n') add(escaped, 'literal'); }
      continue;
    }
    if (quote === "'") { if (ch === quote) quote = null; else add(ch, 'literal'); continue; }
    // Command/arithmetic substitution is one unresolved word, never evaluated.
    if (ch === '$' && text[i + 1] === '(') {
      const start = i; let level = 1; i += 2;
      for (; i < text.length && level; i++) { if (text[i] === '(') level++; else if (text[i] === ')') level--; }
      if (level) throw Error('unfinished shell substitution');
      add(text.slice(start, i), quote ? 'double' : 'unquoted'); i--; continue;
    }
    if (ch === '`') {
      const end = text.indexOf('`', i + 1);
      if (end < 0) throw Error('unfinished shell substitution');
      add(text.slice(i, end + 1), quote ? 'double' : 'unquoted'); i = end; continue;
    }
    if (quote) { if (ch === quote) quote = null; else add(ch, 'double'); continue; }
    if (ch === '"' || ch === "'") { quote = ch; active = true; continue; }
    if (';|&\n'.includes(ch)) { flush(); continue; }
    if (/\s/.test(ch)) { flushWord(); continue; }
    if (ch === '>') {
      flushWord(); let op = '>'; if (text[i + 1] === '>') { op += '>'; i++; }
      words.push([{ text: `\0${op}`, mode: 'literal' }]); continue;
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

/** Bounded expansion of simple scalar variables only. No shell code is run.
 * The optional environment is explicit so tests never depend on caller values. */
export function shellCommands(text, depth = 0, environment = process.env) {
  if (depth > 4) throw Error('shell wrappers exceed inspection depth');
  const variables = new Map(Object.entries(environment).filter(([, v]) => typeof v === 'string').map(([key, value]) => [key, { value, reason: null }]));
  const exported = new Map(variables), commands = [];
  for (const original of tokenizeShell(text)) {
    let w = original.map(pieces => expandWord(pieces, variables));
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
        if (wrapper === 'env' && ['-C', '--chdir', '-S', '--split-string'].includes(arg.value)) throw Error('env directory/string wrapper needs a shell-specific check');
      }
    }
    const name = path.basename(w[0]?.value || '');
    const wrapped = name === 'lean-ctx' && w[1]?.value === '-c' || /^(ba|z|da)?sh$/.test(name) && /^-[a-z]*c$/.test(w[1]?.value || '');
    if (wrapped && w[2]) {
      if (redirectsOf(w).length) commands.push(commandWords(w));
      if (w[2].reason) { const result = [name]; result.unresolved = new Map([[0, w[2].reason]]); result.coverageNotes = [w[2].reason]; commands.push(result); continue; }
      const env = Object.fromEntries([...childEnv].filter(([, entry]) => !entry.reason).map(([key, entry]) => [key, entry.value]));
      commands.push(...shellCommands(w[2].value, depth + 1, env)); continue;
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
export function destructiveGit(sub, args) {
  if (sub === 'reset' && options(args).some((a) => a === '--hard' || a.startsWith('--hard='))) return 'git reset --hard discards work';
  if (sub === 'clean' && flag(args, 'f', '--force') && !flag(args, 'n', '--dry-run')) return 'git clean --force discards uncommitted files';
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
  if (['rm', 'touch', 'truncate', 'tee', 'mkdir', 'rmdir', 'chmod'].includes(name)) return plain;
  return [];
}
export function writeTargets(w) { return writeTargetSpecs(w).map(arg => arg.value.slice(arg.offset)); }
export function writeTargetPaths(w, cwd) { return writeTargetSpecs(w).map(arg => resolveShellPath(w, arg.index, cwd, { offset: arg.offset })); }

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
