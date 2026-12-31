#!/usr/bin/env node
// Minimal bridge for the account manager. It only exposes the deterministic
// sheet build/grade paths, so the app does not need the upstream CLI deps.
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';
import { buildSheet, gradeSheet, iqJson, randomSeed, scoreIq } from './src/iq.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

function arg(name, fallback = '') {
  const index = process.argv.indexOf(`--${name}`);
  return index >= 0 && process.argv[index + 1] ? process.argv[index + 1] : fallback;
}

function fail(message) {
  process.stderr.write(String(message || 'ccfingerprint bridge failed') + '\n');
  process.exit(1);
}

try {
  const command = process.argv[2] || '';
  const level = arg('level', 'quick');
  const lang = arg('lang', 'zh');

  if (command === 'seed') {
    process.stdout.write(JSON.stringify({ seed: randomSeed() }));
    process.exit(0);
  }

  if (command === 'build-sheet') {
    const seed = Number(arg('seed', '0'));
    if (!Number.isInteger(seed) || seed <= 0) fail('invalid --seed');
    const sheet = buildSheet(seed, level, lang);
    process.stdout.write(JSON.stringify({
      seed,
      level,
      tasks: sheet.tasks.length,
      text: sheet.text,
    }));
    process.exit(0);
  }

  if (command === 'grade') {
    const seed = Number(arg('seed', '0'));
    const model = arg('model', '');
    const replyPath = arg('file', '');
    if (!Number.isInteger(seed) || seed <= 0) fail('invalid --seed');
    if (!replyPath) fail('missing --file');
    const reply = fs.readFileSync(path.resolve(__dirname, replyPath), 'utf-8');
    const report = gradeSheet(reply, seed, level, model || null);
    const verdict = scoreIq(report);
    const json = iqJson(verdict);
    const results = report.rounds?.[0]?.results || [];
    process.stdout.write(JSON.stringify({
      ...json,
      answered: results.filter((item) => String(item.answer || '').trim()).length,
      tasks: results.length,
    }));
    process.exit(0);
  }

  fail(`unknown command: ${command}`);
} catch (error) {
  fail(error?.stack || error?.message || error);
}
