// Evaluate the shipped Polkit rule, including negative authorization boundaries.
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const YES = 'yes', NOT_HANDLED = 'not-handled';
let rule;
vm.runInNewContext(fs.readFileSync(path.join(__dirname,
  '../agents/linux/policy/49-capivara-agent-instance-units.rules'), 'utf8'), {
  polkit: {Result: {YES, NOT_HANDLED}, addRule: fn => { rule = fn; }},
});
assert.equal(typeof rule, 'function');
const decide = (unit, verb, user = 'capivara-agent', id = 'org.freedesktop.systemd1.manage-units') =>
  rule({id, lookup: key => ({unit, verb})[key]}, {user});
const instance = 'capivara-instance-ci-one.service';
let cases = 0;
function check(expected, ...args) {
  assert.equal(decide(...args), expected, JSON.stringify(args));
  cases++;
}
for (const verb of ['start', 'stop', 'restart', 'reset-failed']) check(YES, instance, verb);
for (const verb of ['reload', 'kill', 'enable', 'disable', '', undefined]) check(NOT_HANDLED, instance, verb);
for (const unit of ['ssh.service', 'capivara-agent.service', 'capivara-instance-.service',
  'capivara-instance-../one.service', 'capivara-instance-one.timer',
  'capivara-instance-one.service.extra', '', undefined]) {
  check(NOT_HANDLED, unit, 'reset-failed');
}
for (const user of ['root', 'capivara-instance', 'outsider', '']) check(NOT_HANDLED, instance, 'reset-failed', user);
check(NOT_HANDLED, instance, 'reset-failed', 'capivara-agent', 'org.freedesktop.systemd1.manage-unit-files');
for (const helper of ['materialize', 'firewall', 'backup-create', 'backup-restore']) {
  const unit = `capivara-agent-${helper}@ci-command.service`;
  check(YES, unit, 'start');
  for (const verb of ['stop', 'restart', 'reset-failed']) check(NOT_HANDLED, unit, verb);
}
console.log(`PASS: ${cases} scoped Polkit decisions`);
