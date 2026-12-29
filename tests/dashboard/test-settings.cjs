const assert = require('node:assert/strict');
const fs = require('node:fs');
const test = require('node:test');
const vm = require('node:vm');

const script = new URL('file://' + __filename);
const entry = new URL('../../plugins/media-scout/dashboard/index.js', script);

test('save sends only the policy and loaded revision, and conflict requires reload', async () => {
  const revision = 'a'.repeat(64);
  const settings = {
    revision,
    active: false,
    local_assessment_limit_max: 12,
    policy: { version: 1, focus_topics: [], context_scopes: ['tools'], review_mode: 'off', repo_issue_mode: 'off',
      local_assessment_daily_limit: 0, public_source_lanes: [] },
    instructions: '',
  };
  const requests = [];
  const hooks = [];
  let cursor = 0;
  let mount;
  let page;
  const window = {
    __HERMES_PLUGIN_SDK__: {
      components: { Button: "button", Card: "article", CardContent: "div", CardHeader: "header", CardTitle: "h1" },
      React: {
        createElement: (type, props, ...children) => ({ type, props, children }),
        useState(initial) {
          const index = cursor++;
          if (!(index in hooks)) hooks[index] = initial;
          return [hooks[index], (value) => { hooks[index] = value; }];
        },
        useRef(initial) {
          const index = cursor++;
          return hooks[index] ??= { current: initial };
        },
        useEffect(effect) { mount ??= effect; },
      },
      async fetchJSON(url, options) {
        requests.push({ url, method: options?.method ?? 'GET', body: options?.body });
        if (url.endsWith('/telegram-setup')) return { state: 'ready', revision: '1'.repeat(64) };
        if (url.endsWith('/discord-setup')) {
          const saved = options?.method === 'PUT';
          return { state: saved ? 'existing' : 'ready', revision: (saved ? 'f' : 'e').repeat(64) };
        }
        if (url.endsWith('/binding')) {
          const enabled = options?.method === 'PUT' && JSON.parse(options.body).enabled;
          return { profile: 'example-scout', state: options?.method === 'PUT'
            ? (enabled ? 'connected' : 'disconnected') : 'legacy', revision: 'b'.repeat(64) };
        }
        if (url.endsWith('/extraction-permissions')) {
          const enabled = options?.method === 'PUT' && JSON.parse(options.body).enabled;
          return { editable: true, revision: (enabled ? 'd' : 'c').repeat(64),
            permissions: { local: Boolean(enabled), ocr: false, article: false, image: false,
              pdf: false, social: false, video: false } };
        }
        if (options?.method === 'PUT') throw new Error('409: internal details');
        return settings;
      },
    },
    __HERMES_PLUGINS__: {
      register(name, component) {
        assert.equal(name, 'media-scout');
        page = component;
      },
    },
  };
  if (fs.existsSync(entry)) vm.runInNewContext(fs.readFileSync(entry, 'utf8'), { window });
  assert.equal(typeof page, 'function', 'the tab registers its settings page');

  function render() {
    cursor = 0;
    return page();
  }
  function find(node, matches) {
    if (!node || typeof node !== 'object') return;
    if (Array.isArray(node)) {
      for (const child of node) {
        const found = find(child, matches);
        if (found) return found;
      }
      return;
    }
    return matches(node) ? node : find(node.children, matches);
  }

  render();
  mount();
  await new Promise(setImmediate);
  find(render(), (node) => node.type === 'textarea').props.onChange({
    target: { value: ' robotics \n\nai' },
  });
  find(render(), (node) => node.props?.id === 'media-scout-repo-issue-mode').props.onChange({
    target: { value: 'ask' },
  });
  find(render(), (node) => node.props?.id === 'media-scout-assessment-limit').props.onChange({
    target: { value: '3' },
  });
  find(render(), (node) => node.props?.id === 'media-scout-source-article').props.onChange({
    target: { checked: true },
  });
  const intake = () => find(render(), (node) => node.props?.id === 'media-scout-intake-mode');
  assert.equal(intake().props.value, 'profile');
  intake().props.onChange({ target: { value: 'off' } });

  const submit = () => find(render(), (node) => node.type === 'form')
    .props.onSubmit({ preventDefault() {} });
  await submit();
  assert.equal(requests[1].url, '/api/plugins/media-scout/settings');
  assert.equal(requests[1].method, 'PUT');
  assert.deepEqual(JSON.parse(requests[1].body), {
    expected_revision: revision,
    policy: {
      version: 1,
      focus_topics: ['robotics', 'ai'],
      context_scopes: ['tools'],
      review_mode: 'off',
      repo_issue_mode: 'ask',
      local_assessment_daily_limit: 3,
      public_source_lanes: ['article'],
      intake_adapters: [],
    },
  });

  assert.equal(find(render(), (node) => node.type === 'textarea').props.value, ' robotics \n\nai');
  await submit();
  assert.deepEqual(requests.map(({ method }) => method), ['GET', 'PUT']);
  await find(render(), (node) => node.children.includes('Reload settings')).props.onClick();
  assert.deepEqual(requests.map(({ method }) => method), ['GET', 'PUT', 'GET']);
  assert.equal(find(render(), (node) => node.type === 'textarea').props.value, '');
  assert.equal(find(render(), (node) => node.props?.id === 'media-scout-repo-issue-mode').props.value, 'off');
  assert.equal(find(render(), (node) => node.props?.id === 'media-scout-assessment-limit').props.value, 0);
  assert.equal(find(render(), (node) => node.props?.id === 'media-scout-source-article').props.checked, false);
  await find(render(), (node) => node.props?.id === 'media-scout-binding-read').props.onClick();
  const attach = () => find(render(), (node) => node.props?.id === 'media-scout-connect');
  assert.equal(attach().props.disabled, true, 'must save the free-only policy before connecting');
  settings.active = true;
  mount();
  await new Promise(setImmediate);
  await attach().props.onClick();
  assert.deepEqual(JSON.parse(requests.at(-1).body), { expected_revision: 'b'.repeat(64), enabled: true });
  assert.equal(requests.at(-1).url, '/api/plugins/media-scout/binding');
  const byId = (id) => find(render(), (node) => node.props?.id === id);
  await byId('media-scout-extraction-check').props.onClick();
  assert.equal(requests.at(-1).method, 'GET');
  assert.equal(requests.at(-1).url, '/api/plugins/media-scout/extraction-permissions');
  await byId('media-scout-permission-local').props.onClick();
  assert.deepEqual(JSON.parse(requests.at(-1).body), { expected_revision: 'c'.repeat(64),
    capability: 'local', enabled: true });
  assert.equal(requests.at(-1).method, 'PUT');
  assert.equal(byId('media-scout-permission-local').children[0], 'Revoke');
  await byId('media-scout-discord-setup-check').props.onClick();
  const scope = { owner_id: '1234567890123456789', guild_id: '22', parent_channel_id: '33', intake_thread_id: '44' };
  assert.equal(byId('media-scout-discord-setup-save').props.disabled, true);
  for (const [key, value] of Object.entries(scope)) {
    byId(`media-scout-discord-${key}`).props.onChange({ target: { value } });
  }
  await byId('media-scout-telegram-setup-check').props.onClick();
  assert.equal(requests.at(-1).url, '/api/plugins/media-scout/telegram-setup');
  assert.equal(byId('media-scout-discord-owner_id'), undefined);
  assert.equal(byId('media-scout-telegram-telegram_owner_id').props.value, '');
  byId('media-scout-telegram-telegram_owner_id').props.onChange({ target: { value: '222' } });
  await byId('media-scout-discord-setup-check').props.onClick();
  assert.equal(byId('media-scout-telegram-telegram_owner_id'), undefined);
  assert.equal(byId('media-scout-discord-owner_id').props.value, '');
  for (const [key, value] of Object.entries(scope)) {
    byId(`media-scout-discord-${key}`).props.onChange({ target: { value } });
  }
  assert.equal(byId('media-scout-discord-setup-save').props.disabled, true);
  byId('media-scout-discord-setup-confirm').props.onChange({ target: { checked: true } });
  assert.equal(byId('media-scout-discord-setup-save').props.disabled, false);
  await byId('media-scout-discord-setup-save').props.onClick();
  assert.equal(requests.at(-1).url, '/api/plugins/media-scout/discord-setup');
  assert.deepEqual(JSON.parse(requests.at(-1).body), { expected_revision: 'e'.repeat(64), confirm: true, ...scope });
  assert.equal(byId('media-scout-discord-owner_id'), undefined, 'no IDs remain in the form after success');
  await find(render(), (node) => node.props?.id === 'media-scout-disconnect').props.onClick();
  assert.deepEqual(JSON.parse(requests.at(-1).body), { expected_revision: 'b'.repeat(64), enabled: false });
});
