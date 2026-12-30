import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { bindVisualMemory } from '../web/visual-memory.js';

const html = readFileSync(new URL('../web/index.html', import.meta.url), 'utf8');
const app = readFileSync(new URL('../web/app.js', import.meta.url), 'utf8');
assert.ok(app.indexOf('visualMemory.followUp(e, val)') < app.indexOf('submitQuickText(val)'));
assert.doesNotMatch(html, /visual-memory-toggle|12 区明暗/);
assert.doesNotMatch(app, /visual_memory/);
const answer = { hidden: true };
globalThis.document = { getElementById: () => answer };
const memory = bindVisualMemory(() => {});
assert.equal(memory.followUp({ isTrusted: false }, '/刚才'), true);
assert.equal(answer.hidden, true);
for (const text of ['/刚才', '/刚才 点击按钮', '刚才画面有什么变化？']) {
  assert.equal(memory.followUp({ isTrusted: true }, text), true);
  assert.match(answer.textContent, /未保留/);
  memory.reset();
  assert.equal(answer.textContent, '');
}
assert.equal(memory.followUp({ isTrusted: true }, '普通聊天'), false);
console.log('D6 retired UI: local refusal, no WS, no replay');
