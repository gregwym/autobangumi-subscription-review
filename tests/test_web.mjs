import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { runInNewContext } from 'node:vm';

const source = readFileSync(new URL('../web/index.js', import.meta.url), 'utf8');

function reviewWithConflict(detail) {
  const components = new Map();
  let timer;
  runInNewContext(source, {
    HTMLElement: class {},
    customElements: { define: (name, component) => components.set(name, component) },
    EventTarget,
    setTimeout: (callback) => { timer = callback; },
    clearTimeout: () => { timer = undefined; },
  });

  const Component = components.get('ab-plugin-subscription-review-detail');
  const review = new Component();
  const requests = [];
  const elements = {
    approve: {},
    hold: {},
    episode: { value: '14' },
    mode: { querySelector: () => ({ value: 'backlog' }) },
    custom: { checked: false },
    exclude: { value: 'example qualifier' },
    message: {},
    matches: { replaceChildren() {} },
  };
  Object.assign(review, {
    $: (id) => elements[id],
    rid: 26,
    data: { health: { ready: true } },
    isConnected: true,
    selected: new Set(['pack', 'single']),
    host: {
      api: {
        async post(path, body) {
          requests.push([path, JSON.parse(JSON.stringify(body))]);
          if (path.endsWith('/approve')) throw { status: 409, detail };
          return { preview_token: 'fresh', will_download: 0, items: [] };
        },
      },
    },
  });
  return { review, requests, elements, scheduled: () => timer };
}

test('a stale save keeps the selection and obtains a new preview without approving it', async () => {
  const { review, requests, elements, scheduled } = reviewWithConflict(
    '候选、规则或下载历史已变化，请重新预览',
  );
  await review.mutate('approve', { preview_token: 'old' });
  assert.equal(elements.approve.disabled, true);
  assert.match(elements.message.textContent, /正在重新检查/);
  await scheduled()();
  assert.deepEqual(requests, [
    ['rules/26/approve', { preview_token: 'old' }],
    ['rules/26/preview', {
      version_ids: ['pack', 'single'],
      mode: 'backlog',
      from_episode: 14,
      exclude: ['example qualifier'],
    }],
  ]);
  assert.equal(review.token, 'fresh');
  assert.equal(elements.approve.disabled, false);
  assert.match(elements.message.textContent, /请核对后再保存/);
});

test('another approval conflict displays the host detail without looping', async () => {
  const message = '下载器尚未受保护；请先按安装说明切换类型';
  const { review, requests, elements, scheduled } = reviewWithConflict(message);
  await review.mutate('approve', { preview_token: 'old' });
  assert.equal(elements.message.textContent, message);
  assert.equal(elements.approve.disabled, true);
  assert.equal(scheduled(), undefined);
  assert.equal(requests.length, 1);
});
