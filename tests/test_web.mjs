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

function historyWithPendingRequest() {
  const components = new Map();
  runInNewContext(source, {
    HTMLElement: class {},
    customElements: { define: (name, component) => components.set(name, component) },
    EventTarget,
  });
  const history = new (components.get('ab-plugin-subscription-review-history'))();
  const elements = {
    refresh: {}, all: {}, preview: {}, clear: {}, message: {},
    episodes: { replaceChildren() {}, querySelectorAll() { return []; } },
  };
  let finish;
  let requests = 0;
  Object.assign(history, {
    $: id => elements[id], rid: 51, isConnected: true,
    host: { api: { get() { requests++; return new Promise(resolve => { finish = resolve; }); } } },
  });
  return { history, elements, finish: value => finish(value), requests: () => requests };
}

test('history shows progress immediately and repeated refresh shares the pending request', async () => {
  const { history, elements, finish, requests } = historyWithPendingRequest();
  const pending = history.load();
  assert.match(elements.message.textContent, /正在加载/);
  assert.equal(elements.refresh.disabled, true);
  assert.equal(elements.all.disabled, true);
  assert.equal(elements.preview.disabled, true);
  await history.load();
  assert.equal(requests(), 1);
  finish({ episodes: [] });
  await pending;
  assert.equal(elements.message.textContent, '没有已下载历史。');
  assert.equal(elements.refresh.disabled, false);
  assert.equal(elements.all.disabled, false);
  assert.equal(elements.preview.disabled, true);
});

test('a failed history request reports the error and permits a retry', async () => {
  const { history, elements } = historyWithPendingRequest();
  history.host.api.get = async () => { throw new Error('历史读取失败'); };
  await history.load();
  assert.equal(elements.message.textContent, '历史读取失败');
  assert.equal(elements.refresh.disabled, false);
  assert.equal(elements.preview.disabled, true);
  history.host.api.get = async () => ({ episodes: [] });
  await history.load();
  assert.equal(elements.message.textContent, '没有已下载历史。');
});

test('a superseded preview error does not overwrite history loading feedback', async () => {
  const { history, elements, finish } = historyWithPendingRequest();
  elements.episodes.querySelectorAll = () => [{ value: '1' }];
  let fail;
  history.host.api.post = () => new Promise((resolve, reject) => { fail = reject; });
  const preview = history.preview();
  assert.match(elements.message.textContent, /正在预览/);
  const loading = history.load();
  fail(new Error('旧预览失败'));
  await preview;
  assert.match(elements.message.textContent, /正在加载/);
  assert.equal(elements.preview.disabled, true);
  assert.equal(elements.clear.hidden, true);
  finish({ episodes: [] });
  await loading;
});

test('changing episodes while preview is pending allows a fresh preview without accepting the old one', async () => {
  const { history, elements } = historyWithPendingRequest();
  let selected = [{ value: '1' }];
  elements.episodes.querySelectorAll = () => selected;
  const pending = [];
  history.host.api.post = () => new Promise(resolve => pending.push(resolve));
  const first = history.preview();
  selected = [{ value: '1' }, { value: '2' }];
  history.invalidate();
  assert.equal(elements.preview.disabled, false);
  const second = history.preview();
  pending[0]({ preview_token: 'stale', title: '示例', episodes: [{label:'第1集'}], related_rules: [51] });
  await first;
  assert.equal(history.token, null);
  assert.equal(elements.clear.hidden, true);
  assert.equal(elements.preview.disabled, true);
  pending[1]({ preview_token: 'fresh', title: '示例', episodes: [{label:'第1集'}, {label:'第2集'}], related_rules: [51] });
  await second;
  assert.equal(history.token, 'fresh');
  assert.equal(elements.clear.hidden, false);
  assert.equal(elements.preview.disabled, false);
});
