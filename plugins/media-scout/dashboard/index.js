(() => {
  const SDK = window.__HERMES_PLUGIN_SDK__;
  const { React } = SDK;
  const { Button, Card, CardContent, CardHeader, CardTitle } = SDK.components;
  const { createElement: h, useEffect, useRef, useState } = React;
  const endpoint = '/api/plugins/media-scout/settings';
  const bindingEndpoint = '/api/plugins/media-scout/binding';
  const managedEndpoint = '/api/plugins/media-scout/managed-profile';
  const extractionEndpoint = '/api/plugins/media-scout/extraction-permissions';
  const setupAdapters = {
    discord: { name: 'Discord', fields: { owner_id: 'Your Discord user ID', guild_id: 'Server ID',
      parent_channel_id: 'Parent channel ID', intake_thread_id: 'Thread ID' },
      origin: 'thread', check: '/media-scout check',
      description: 'Media Scout accepts explicit commands from one user in one thread; ordinary links are not captured.',
      instructions: 'Turn on Discord Developer Mode to copy the four IDs. Enter IDs only, not links or bot tokens.',
      confirm: 'Allow Scout commands only from this user in this thread' },
    telegram: { name: 'Telegram', fields: { telegram_owner_id: 'Your Telegram user ID', telegram_bot_id: 'Public Telegram bot ID' },
      origin: 'bot DM', check: '/media_scout check',
      description: 'Media Scout accepts explicit commands from one user in a private chat with one bot, not from groups or topics.',
      instructions: 'Enter your numeric Telegram user ID and the bot’s public numeric ID. Do not enter the bot token.',
      confirm: 'Allow Scout commands only from this user in a private chat with this bot' },
  };
  const setupLabelsFor = (adapter) => ({
    ready: `Use the ${adapter.origin} your ${adapter.name} connection already has access to.`,
    needs_connection: `Save a policy and connect this profile before setting up ${adapter.name} commands.`,
    existing: 'This profile already has intake settings or Scout data. The setup form will not replace them.',
    paused: `${adapter.name} is paused in the saved policy. Allow ${adapter.name} intake there before continuing.`,
    managed: `An administrator manages this profile. This form cannot change its ${adapter.name} setup.`,
    unavailable: 'This Hermes installation cannot apply the setup safely through this form.',
  });
  const bindingLabels = {
    legacy: 'No explicit connection. Existing Scout behavior is unchanged.',
    connected: 'Connected. Scout can act within this profile’s existing permissions.',
    disconnected: 'Disconnected. New Scout operations are blocked; saved data is preserved.',
    different_profile: 'This binding belongs to another profile. Connect here explicitly to use Scout in this profile.',
    invalid: 'The saved binding is invalid. Scout is blocked until you choose a connection state.',
  };
  const setupLabels = {
    configured: 'Configured; not tested', needs_configuration: 'Needs configuration',
    missing: 'Missing dependency', attention: 'Needs attention', off: 'Off',
  };
  const scopes = {
    skills: 'Skills',
    tools: 'Tools',
    repositories: 'Repositories',
    learning: 'Learning',
  };
  const repoModes = { off: 'Off', draft: 'Private draft', ask: 'Ask owner', review: 'Local review candidate' };
  const sources = { article: 'Articles', image: 'PNG and JPEG images', pdf: 'PDF text', social: 'Mastodon media', video: 'Direct MP4 video' };
  const capabilityLabels = { local: 'Local decoding and extraction', ocr: 'Local English OCR', ...sources };
  const intakeModes = { profile: 'Use profile permissions', off: 'Pause both', discord: 'Discord only',
    telegram: 'Telegram only', both: 'Discord and Telegram' };
  const adapterSelection = { off: [], discord: ['discord'], telegram: ['telegram'], both: ['discord', 'telegram'] };
  const defaults = { topics: '', scopes: [], review: 'off', repoMode: 'off', assessmentLimit: 0,
    inheritSources: false, sources: [], intakeMode: 'profile' };
  const inputClass = 'w-full rounded-md border border-border bg-background px-3 py-2 text-sm focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring';

  function SettingsPage() {
    const [settings, setSettings] = useState(null);
    const [draft, setDraft] = useState(defaults);
    const [busy, setBusy] = useState('');
    const [error, setError] = useState('');
    const [status, setStatus] = useState('');
    const [preview, setPreview] = useState(null);
    const [conflict, setConflict] = useState(false);
    const [setup, setSetup] = useState(null);
    const [binding, setBinding] = useState(null);
    const [grants, setGrants] = useState(null);
    const [intakeSetup, setIntakeSetup] = useState(null);
    const [intakeIds, setIntakeIds] = useState({});
    const [confirmIntake, setConfirmIntake] = useState(false);
    const [canCreate, setCanCreate] = useState(null);
    const [profileName, setProfileName] = useState('');
    const [confirmCreate, setConfirmCreate] = useState(false);
    const [created, setCreated] = useState(null);
    const request = useRef(null);

    const validProfileName = /^[a-z0-9][a-z0-9_-]{0,63}$/.test(profileName) && profileName !== 'default';
    const ids = Object.keys(setupAdapters[intakeSetup?.adapter]?.fields || {}).map((key) => intakeIds[key] || '');
    const validIntake = ids.length > 0 && ids.every((id) => /^[1-9][0-9]{0,19}$/.test(id)) && new Set(ids).size === ids.length;

    const topics = draft.topics.split(/\r?\n/).map((topic) => topic.trim()).filter(Boolean);
    const topicError = topics.length > 12 ? 'Enter at most 12 focus topics.'
      : topics.some((topic) => [...topic].length > 100)
        ? 'Keep each focus topic to 100 characters or fewer.' : '';
    const policy = {
      version: 1,
      focus_topics: topics,
      context_scopes: Object.keys(scopes).filter((scope) => draft.scopes.includes(scope)),
      review_mode: draft.review,
      repo_issue_mode: draft.repoMode,
      local_assessment_daily_limit: draft.assessmentLimit,
      ...(draft.inheritSources ? {} : { public_source_lanes: draft.sources }),
      ...(draft.intakeMode === 'profile' ? {} : { intake_adapters: adapterSelection[draft.intakeMode] }),
    };

    function loadDraft(dto) {
      const { focus_topics, context_scopes, review_mode, repo_issue_mode, local_assessment_daily_limit,
        public_source_lanes, intake_adapters } = dto.policy;
      const intakeMode = intake_adapters === undefined ? 'profile'
        : intake_adapters.length === 2 ? 'both' : intake_adapters[0] ?? 'off';
      setDraft({ topics: focus_topics.join('\n'), scopes: context_scopes, review: review_mode,
        repoMode: repo_issue_mode ?? (dto.active ? 'draft' : 'off'),
        assessmentLimit: local_assessment_daily_limit ?? (dto.active ? dto.local_assessment_limit_max : 0),
        inheritSources: dto.active && public_source_lanes === undefined, sources: public_source_lanes ?? [], intakeMode });
      setSettings(dto);
      setPreview(null);
    }

    async function run(action, capability) {
      if (request.current || (action === 'save' && conflict)) return;
      if ((action === 'save' || action === 'preview') && (!settings || topicError)) return;
      if ((action === 'connect' || action === 'disconnect')
          && (!binding || (action === 'connect' && !settings?.active))) return;
      if (action === 'profile-create' && (!canCreate || !validProfileName || !confirmCreate || created)) return;
      if (action === 'extraction-save' && (!grants?.editable || !Object.hasOwn(capabilityLabels, capability))) return;
      const checkingIntake = action === 'intake-check';
      const savingIntake = action === 'intake-save';
      if ((checkingIntake || savingIntake) && !Object.hasOwn(setupAdapters, capability)) return;
      if (savingIntake && (intakeSetup?.adapter !== capability || intakeSetup.state !== 'ready' || !validIntake || !confirmIntake)) return;

      const operation = {};
      request.current = operation;
      setBusy(action);
      setError('');
      setStatus('');
      if (action === 'preview') setPreview(null);
      if (action !== 'preview') setSetup(null);
      if (['load', 'save', 'connect', 'disconnect', 'binding-read'].includes(action)) {
        setGrants(null);
        setIntakeSetup(null);
        setIntakeIds({});
        setConfirmIntake(false);
      }
      try {
        if (action === 'load') {
          const dto = await SDK.fetchJSON(endpoint);
          if (request.current !== operation) return;
          loadDraft(dto);
          setConflict(false);
          setStatus('Settings loaded.');
        } else if (action === 'check') {
          const result = await SDK.fetchJSON('/api/plugins/media-scout/preflight');
          if (request.current !== operation) return;
          if (result.version !== 1 || result.scope !== 'saved_profile_settings' || !Array.isArray(result.checks)) {
            throw new Error('Unknown setup report');
          }
          setSetup(result.checks);
          setStatus('Setup check complete.');
        } else if (action === 'extraction-check' || action === 'extraction-save') {
          const enabled = action === 'extraction-save' && !grants.permissions[capability];
          const dto = await SDK.fetchJSON(extractionEndpoint, action === 'extraction-check' ? undefined
            : json('PUT', { expected_revision: grants.revision, capability, enabled }));
          if (request.current !== operation) return;
          if (typeof dto.editable !== 'boolean' || !/^[0-9a-f]{64}$/.test(dto.revision)
              || !Object.keys(capabilityLabels).every((key) => typeof dto.permissions?.[key] === 'boolean')
              || (action === 'extraction-save' && dto.permissions[capability] !== enabled)) {
            throw new Error('Unknown extraction permission state');
          }
          setGrants(dto);
          setStatus(action === 'extraction-check' ? 'Extraction permissions checked.'
            : `${capabilityLabels[capability]} permission ${enabled ? 'allowed' : 'revoked'}.`);
        } else if (checkingIntake || savingIntake) {
          const adapter = setupAdapters[capability];
          setConfirmIntake(false);
          if (checkingIntake && intakeSetup?.adapter !== capability) setIntakeIds({});
          const dto = await SDK.fetchJSON(`/api/plugins/media-scout/${capability}-setup`, checkingIntake ? undefined
            : json('PUT', { expected_revision: intakeSetup.revision, confirm: true, ...intakeIds }));
          if (request.current !== operation) return;
          if (!Object.hasOwn(setupLabelsFor(adapter), dto.state) || !/^[0-9a-f]{64}$/.test(dto.revision)
              || (savingIntake && dto.state !== 'existing')) throw new Error('Intake setup not confirmed');
          setIntakeSetup({ adapter: capability, state: dto.state, revision: dto.revision, saved: savingIntake });
          if (dto.state !== 'ready') setIntakeIds({});
          setStatus(savingIntake ? `${adapter.name} command scope saved.` : `${adapter.name} setup checked.`);
        } else if (['binding-read', 'connect', 'disconnect'].includes(action)) {
          const dto = await SDK.fetchJSON(bindingEndpoint, action === 'binding-read' ? undefined
            : json('PUT', { expected_revision: binding.revision, enabled: action === 'connect' }));
          if (request.current !== operation) return;
          if (typeof dto.profile !== 'string' || !Object.hasOwn(bindingLabels, dto.state)
              || !/^[0-9a-f]{64}$/.test(dto.revision)) throw new Error('Unknown profile connection state');
          setBinding(dto);
          setStatus(action === 'connect' ? 'Media Scout connected.' : action === 'disconnect'
            ? 'Media Scout disconnected.' : 'Profile connection checked.');
        } else if (action === 'profile-check') {
          const dto = await SDK.fetchJSON(managedEndpoint);
          if (request.current !== operation) return;
          if (typeof dto.can_create !== 'boolean') throw new Error('Unknown profile setup capability');
          setCanCreate(dto.can_create);
        } else if (action === 'profile-create') {
          setConfirmCreate(false);
          const dto = await SDK.fetchJSON(managedEndpoint, json('POST', { name: profileName, confirm: true }));
          if (request.current !== operation) return;
          if (dto.status !== 'created' || dto.profile !== profileName || dto.scout !== 'not_installed') {
            throw new Error('Profile not confirmed');
          }
          setCreated(dto.profile);
          setStatus('Hermes profile created. Scout is not installed or connected there yet.');
        } else if (action === 'preview') {
          const result = await SDK.fetchJSON(endpoint + '/preview', json('POST', { policy }));
          if (request.current !== operation) return;
          setPreview(result.instructions);
          setStatus('Preview ready.');
        } else {
          const dto = await SDK.fetchJSON(endpoint, json('PUT', { expected_revision: settings.revision, policy }));
          if (request.current !== operation) return;
          loadDraft(dto);
          setStatus('Settings saved.');
        }
      } catch (failure) {
        if (request.current !== operation) return;
        if (action === 'save' && (failure?.status === 409 || /^409:/.test(failure?.message))) {
          showConflict();
        } else {
          setError({
            load: 'Could not load Media Scout settings. Try again.',
            check: 'Could not check Media Scout setup. Check the saved settings and try again.',
            preview: 'Could not generate the preview. Try again.',
            save: 'Could not save settings. Your draft is still here. Try again.',
            'binding-read': 'Could not check the profile connection.',
            connect: 'Could not confirm the connection. Check it again before retrying.',
            disconnect: 'Could not confirm the disconnection. Check it again before retrying.',
            'profile-check': 'Could not check whether this dashboard can create profiles.',
            'profile-create': 'Could not confirm a new profile. Check Hermes Profiles before retrying; an existing name will never be replaced.',
            'extraction-check': 'Could not check extraction permissions.',
            'extraction-save': 'Could not confirm the permission change. Check extraction permissions before retrying.',
            'intake-check': 'Could not check messaging setup.',
            'intake-save': 'Could not confirm messaging setup. Check it again before retrying.',
          }[action]);
          if (['binding-read', 'connect', 'disconnect'].includes(action)) setBinding(null);
          if (action.startsWith('extraction-')) setGrants(null);
          if (checkingIntake || savingIntake) { setIntakeSetup(null); setIntakeIds({}); }
        }
      } finally {
        if (request.current === operation) {
          request.current = null;
          setBusy('');
        }
      }
    }

    function showConflict() {
      setConflict(true);
      setError('Settings changed since they were loaded. Reload settings to replace your draft with the latest saved values.');
    }

    useEffect(() => {
      run('load');
      return () => { request.current = null; };
    }, []);

    function edit(nextDraft) {
      if (request.current) return;
      setDraft(nextDraft);
      setPreview(null);
      setStatus('');
    }

    function renderIntake(kind, adapter) {
      const { name, fields, origin, check, description, instructions, confirm } = adapter;
      const scope = intakeSetup?.adapter === kind ? intakeSetup : null;
      const prefix = `media-scout-${kind}`;
      return h('section', { key: kind, className: 'space-y-2 rounded-md border border-border p-3', 'aria-labelledby': `${prefix}-title` },
        h('h2', { id: `${prefix}-title`, className: 'text-sm font-semibold' }, `Set up ${name} commands`),
        h('p', { className: 'text-sm text-muted-foreground' }, `For a fresh Scout profile. Connect ${name} through Hermes first. ${description}`),
        h(Button, { id: `${prefix}-setup-check`, type: 'button', variant: 'outline', disabled: Boolean(busy),
          onClick: () => run('intake-check', kind) }, `Check ${name} setup`),
        scope?.saved && h('p', { className: 'text-sm' }, `In the configured ${origin}, type `, h('code', null, check),
          ' to test the route without creating a receipt. No message has been sent.'),
        scope && !scope.saved && h('p', { className: 'text-sm text-muted-foreground' }, setupLabelsFor(adapter)[scope.state]),
        scope?.state === 'ready' && h('fieldset', { disabled: Boolean(busy), className: 'space-y-2' },
          h('legend', { className: 'text-sm font-medium' }, `Exact ${name} command scope`),
          h('p', { className: 'text-sm text-muted-foreground' }, instructions),
          Object.entries(fields).map(([key, label]) => h('div', { key, className: 'space-y-1' },
            h('label', { htmlFor: `${prefix}-${key}`, className: 'text-sm font-medium' }, label),
            h('input', { id: `${prefix}-${key}`, className: inputClass, inputMode: 'numeric', autoComplete: 'off',
              maxLength: 20, value: intakeIds[key] || '',
              onChange: (event) => { setIntakeIds({ ...intakeIds, [key]: event.target.value }); setConfirmIntake(false); } }))),
          h('label', { className: 'flex items-start gap-2 text-sm' }, h('input', { id: `${prefix}-setup-confirm`,
            type: 'checkbox', checked: confirmIntake, disabled: !validIntake,
            onChange: (event) => setConfirmIntake(event.target.checked) }), confirm),
          h(Button, { id: `${prefix}-setup-save`, type: 'button', disabled: Boolean(busy) || !validIntake || !confirmIntake,
            onClick: () => run('intake-save', kind) }, `Save ${name} command scope`)));
    }

    return h(Card, { className: 'mx-auto my-6 w-full max-w-2xl' },
      h(CardHeader, null, h(CardTitle, null, h('h1', null, 'Media Scout'))),
      h(CardContent, { className: 'space-y-4' },
        h('p', { className: 'text-sm text-muted-foreground' },
          'This policy uses free-only, local proposals. It does not change credentials, profile bindings, or publishing permissions.'),
        settings && h('p', { className: 'text-sm' }, settings.active
          ? 'The Media Scout behavior policy is saved.'
          : 'Saving activates this policy and disables the legacy automatic review route. Preview alone does not apply it.'),
        h('p', { role: 'status', className: 'empty:hidden text-sm text-muted-foreground' },
          { load: 'Loading settings…', check: 'Checking setup…', preview: 'Generating preview…', save: 'Saving settings…',
            'profile-check': 'Checking profile creation…', 'profile-create': 'Creating the Hermes profile…',
            'extraction-check': 'Checking extraction permissions…', 'extraction-save': 'Saving extraction permission…',
            'intake-check': 'Checking messaging setup…', 'intake-save': 'Saving messaging command scope…',
            'binding-read': 'Checking profile…', connect: 'Connecting Media Scout…', disconnect: 'Disconnecting Media Scout…' }[busy] || status),
        error && h('p', { role: 'alert', className: 'text-sm text-destructive' }, error),
        (!settings && error || conflict) && h(Button, {
          type: 'button', variant: 'outline', disabled: Boolean(busy), onClick: () => run('load'),
        }, conflict ? 'Reload settings' : 'Retry loading'),
        h('section', { className: 'space-y-2 rounded-md border border-border p-3', 'aria-labelledby': 'media-scout-managed-title' },
          h('h2', { id: 'media-scout-managed-title', className: 'text-sm font-semibold' }, 'Create a dedicated Hermes profile'),
          h('p', { className: 'text-sm text-muted-foreground' }, 'Start with a fresh profile. This does not copy your model settings, credentials, or history, install Scout, or connect a messaging account.'),
          h('p', { className: 'text-sm text-muted-foreground' }, 'Hermes may add the new profile to its running gateway under your existing gateway settings.'),
          canCreate === null && h(Button, { id: 'media-scout-profile-check', type: 'button', variant: 'outline', disabled: Boolean(busy),
            onClick: () => run('profile-check') }, 'Check profile creation'),
          canCreate === false && h('p', { className: 'text-sm text-muted-foreground' }, 'Profile creation is unavailable in this dashboard. Use the root Hermes dashboard if your installation allows it.'),
          canCreate && !created && h('div', { className: 'space-y-2' },
            h('label', { htmlFor: 'media-scout-profile-name', className: 'text-sm font-medium' }, 'New profile name'),
            h('input', { id: 'media-scout-profile-name', className: inputClass, value: profileName, maxLength: 64,
              disabled: Boolean(busy), autoComplete: 'off', 'aria-describedby': 'media-scout-profile-help',
              onChange: (event) => { setProfileName(event.target.value); setConfirmCreate(false); } }),
            h('p', { id: 'media-scout-profile-help', className: 'text-sm text-muted-foreground' }, 'Use lowercase letters, digits, hyphens, and underscores. Start with a letter or digit.'),
            h('label', { className: 'flex items-start gap-2 text-sm' }, h('input', { id: 'media-scout-profile-confirm',
              type: 'checkbox', checked: confirmCreate, disabled: Boolean(busy) || !validProfileName,
              onChange: (event) => setConfirmCreate(event.target.checked) }), 'Create this new native Hermes profile'),
            h(Button, { id: 'media-scout-profile-create', type: 'button', disabled: Boolean(busy) || !confirmCreate || !validProfileName,
              onClick: () => run('profile-create') }, 'Create profile')),
          created && h('p', { id: 'media-scout-profile-created', className: 'text-sm' },
            h('strong', null, created), ' was created. In Hermes Profiles, open it and install the trusted Media Scout plugin. Then save a Scout policy and connect that profile. No model or account was selected.')),
        h('section', { className: 'space-y-2 rounded-md border border-border p-3', 'aria-labelledby': 'media-scout-binding-title' },
          h('h2', { id: 'media-scout-binding-title', className: 'text-sm font-semibold' }, 'Use an existing Hermes profile'),
          h('p', { className: 'text-sm text-muted-foreground' },
            'Open this tab in the profile you want to use. Connecting changes only Scout’s binding. It does not change the profile’s model, instructions, credentials, or data.'),
          binding && h('p', { id: 'media-scout-binding-state', className: 'text-sm' },
            h('strong', null, binding.profile), ' — ', bindingLabels[binding.state]),
          binding && !settings?.active && h('p', { className: 'text-sm text-muted-foreground' }, 'Save the free-only Scout policy below before connecting.'),
          h('div', { className: 'flex flex-wrap gap-2' },
            h(Button, { id: 'media-scout-binding-read', type: 'button', variant: 'outline', disabled: Boolean(busy),
              onClick: () => run('binding-read') }, 'Check profile connection'),
            binding && binding.state !== 'connected' && h(Button, {
              id: 'media-scout-connect', type: 'button', disabled: Boolean(busy) || !settings?.active,
              onClick: () => run('connect'),
            }, 'Connect this profile'),
            binding && binding.state !== 'disconnected' && h(Button, {
              id: 'media-scout-disconnect', type: 'button', variant: 'outline', disabled: Boolean(busy),
              onClick: () => run('disconnect'),
            }, 'Disconnect Scout'))),
        h('section', { className: 'space-y-2 rounded-md border border-border p-3', 'aria-labelledby': 'media-scout-extraction-title' },
          h('h2', { id: 'media-scout-extraction-title', className: 'text-sm font-semibold' }, 'Extraction permissions'),
          h('p', { className: 'text-sm text-muted-foreground' },
            'Grant or revoke local processing and anonymous fetches for this profile. Saving here never fetches anything. Public sources also need local extraction and a matching saved source selection below.'),
          h(Button, { id: 'media-scout-extraction-check', type: 'button', variant: 'outline', disabled: Boolean(busy),
            onClick: () => run('extraction-check') }, 'Check extraction permissions'),
          grants && !grants.editable && h('p', { className: 'text-sm text-muted-foreground' },
            'Read only. Save a policy and connect this profile to edit permissions, if allowed by your installation.'),
          grants && h('ul', { className: 'divide-y divide-border' }, Object.entries(capabilityLabels).map(([key, label]) => {
            const allowed = grants.permissions[key];
            return h('li', { key, className: 'flex flex-wrap items-center justify-between gap-2 py-2 text-sm' },
              h('span', null, `${label}: ${allowed ? 'Allowed' : 'Not allowed'}`),
              h(Button, { id: `media-scout-permission-${key}`, type: 'button', variant: 'outline',
                disabled: !grants.editable || Boolean(busy), 'aria-label': `${allowed ? 'Revoke' : 'Allow'} ${label}`,
                onClick: () => run('extraction-save', key) }, allowed ? 'Revoke' : 'Allow'));
          }))),
        Object.entries(setupAdapters).map(([kind, adapter]) => renderIntake(kind, adapter)),
        settings && h('form', {
          onSubmit: (event) => {
            event.preventDefault();
            return run('save');
          },
        },
          h('fieldset', { disabled: Boolean(busy), className: 'space-y-4 disabled:opacity-70' },
            h('div', { className: 'space-y-1' },
              h('label', { htmlFor: 'media-scout-topics', className: 'text-sm font-medium' }, 'Focus topics'),
              h('p', { id: 'media-scout-topics-help', className: 'text-sm text-muted-foreground' },
                'One per line, up to 12 topics and 100 characters per topic.'),
              h('textarea', {
                id: 'media-scout-topics', className: inputClass, rows: 5, value: draft.topics,
                'aria-invalid': Boolean(topicError),
                'aria-describedby': 'media-scout-topics-help media-scout-topics-error',
                onChange: (event) => edit({ ...draft, topics: event.target.value }),
              }),
              h('p', { id: 'media-scout-topics-error', 'aria-live': 'polite', className: 'text-sm text-destructive' }, topicError)),
            h('fieldset', { className: 'space-y-2' },
              h('legend', { className: 'text-sm font-medium' }, 'Context scopes'),
              ...Object.entries(scopes).map(([scope, label]) => h('label', {
                key: scope, className: 'flex items-center gap-2 text-sm',
              }, h('input', {
                type: 'checkbox', className: 'accent-primary', checked: draft.scopes.includes(scope),
                onChange: (event) => edit({
                  ...draft,
                  scopes: event.target.checked ? [...draft.scopes, scope] : draft.scopes.filter((item) => item !== scope),
                }),
              }), label))),
            h('div', { className: 'space-y-1' },
              h('label', { htmlFor: 'media-scout-review', className: 'text-sm font-medium' }, 'Review mode'),
              h('select', {
                id: 'media-scout-review', className: inputClass, value: draft.review,
                'aria-describedby': 'media-scout-review-help',
                onChange: (event) => edit({ ...draft, review: event.target.value }),
              }, h('option', { value: 'off' }, 'Off'), h('option', { value: 'candidate' }, 'Local review proposal')),
              h('p', { id: 'media-scout-review-help', className: 'text-sm text-muted-foreground' },
                'Off disables review proposals. Local review proposal keeps proposals local and dispatches no workers.')),
            h('div', { className: 'space-y-1' },
              h('label', { htmlFor: 'media-scout-repo-issue-mode', className: 'text-sm font-medium' }, 'Repository issue routing'),
              h('select', {
                id: 'media-scout-repo-issue-mode', className: inputClass, value: draft.repoMode,
                'aria-describedby': 'media-scout-repo-issue-help',
                onChange: (event) => edit({ ...draft, repoMode: event.target.value }),
              }, ...Object.entries(repoModes).map(([value, label]) => h('option', { key: value, value }, label))),
              h('p', { id: 'media-scout-repo-issue-help', className: 'text-sm text-muted-foreground' },
                'Uses the Repositories scope and a saved repository allowlist. Review also requires review proposals and stays local. No mode writes to GitHub.')),
            h('div', { className: 'space-y-1' },
              h('label', { htmlFor: 'media-scout-assessment-limit', className: 'text-sm font-medium' }, 'Daily local assessment limit'),
              h('select', {
                id: 'media-scout-assessment-limit', className: inputClass, value: draft.assessmentLimit,
                'aria-describedby': 'media-scout-assessment-limit-help',
                onChange: (event) => edit({ ...draft, assessmentLimit: Number(event.target.value) }),
              }, ...Array.from({ length: settings.local_assessment_limit_max + 1 }, (_, value) =>
                h('option', { key: value, value }, value === 0 ? '0 — No new assessments' : String(value)))),
              h('p', { id: 'media-scout-assessment-limit-help', className: 'text-sm text-muted-foreground' },
                'New attempts per rolling 24 hours. Saved assessments can still be reused. Requires a separately enabled local model; no paid fallback.')),
            h('div', { className: 'space-y-1' },
              h('label', { htmlFor: 'media-scout-intake-mode', className: 'text-sm font-medium' }, 'Messaging intake'),
              h('select', { id: 'media-scout-intake-mode', className: inputClass, value: draft.intakeMode,
                'aria-describedby': 'media-scout-intake-help', onChange: (event) => edit({ ...draft, intakeMode: event.target.value }),
              }, ...Object.entries(intakeModes).map(([value, label]) => h('option', { key: value, value }, label))),
              h('p', { id: 'media-scout-intake-help', className: 'text-sm text-muted-foreground' },
                'A paused adapter stops Scout intake and receipt/extract commands on that platform. It does not disconnect Hermes, change permissions, or delete evidence.')),
            h('fieldset', { className: 'space-y-2', 'aria-describedby': 'media-scout-source-help' },
              h('legend', { className: 'text-sm font-medium' }, 'Public extraction sources'),
              h('p', { id: 'media-scout-source-help', className: 'text-sm text-muted-foreground' },
                'Unselected sources cannot be fetched or reused. Selecting a source never grants new permission; cached uploads and receipt lookup are unchanged.'),
              h('label', { className: 'flex items-center gap-2 text-sm' }, h('input', {
                type: 'checkbox', checked: draft.inheritSources, id: 'media-scout-source-inherit',
                onChange: (event) => edit({ ...draft, inheritSources: event.target.checked }),
              }), 'Use profile permissions without extra restrictions'),
              ...Object.entries(sources).map(([kind, label]) => h('label', {
                key: kind, className: 'flex items-center gap-2 text-sm',
              }, h('input', {
                type: 'checkbox', id: `media-scout-source-${kind}`, disabled: draft.inheritSources,
                checked: draft.sources.includes(kind), onChange: (event) => edit({ ...draft,
                  sources: event.target.checked ? [...draft.sources, kind] : draft.sources.filter((item) => item !== kind),
                }),
              }), label))),
            h('div', { className: 'flex flex-wrap gap-2' },
              h(Button, { type: 'submit', disabled: conflict || Boolean(topicError) }, 'Save'),
              h(Button, {
                type: 'button', variant: 'outline', disabled: Boolean(topicError), onClick: () => run('preview'),
              }, 'Preview'),
              h(Button, { type: 'button', variant: 'outline', onClick: () => edit(defaults) }, 'Reset Draft')),
            h('p', { className: 'text-sm text-muted-foreground' },
              'Preview has no side effects. Reset Draft restores the defaults in this form. Only Save writes settings.'))),
        settings && h('section', { className: 'space-y-2' },
          h('h2', { className: 'text-sm font-medium' }, preview === null ? 'Saved instructions' : 'Draft preview'),
          h('pre', { className: 'whitespace-pre-wrap break-words rounded-md border border-border p-3 text-sm' },
            (preview ?? settings.instructions) || 'No instructions.')),
        h('section', { className: 'space-y-2', 'aria-labelledby': 'media-scout-setup' },
          h('h2', { id: 'media-scout-setup', className: 'text-sm font-medium' }, 'Setup check'),
          h('p', { className: 'text-sm text-muted-foreground' },
            'Checks saved settings and local dependency presence. Does not connect accounts, run a model, or verify the live gateway.'),
          h(Button, { type: 'button', variant: 'outline', disabled: Boolean(busy), onClick: () => run('check') }, 'Check setup'),
          setup && h('ul', { className: 'space-y-2 text-sm' }, ...setup.map((row) =>
            h('li', { key: row.label, className: 'break-words' },
              h('p', { className: 'font-medium' }, `${row.label}: ${setupLabels[row.status] || 'Unknown'}`),
              h('p', { className: 'text-muted-foreground' }, row.next_step)))))));
  }

  function json(method, body) {
    return {
      method,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    };
  }

  window.__HERMES_PLUGINS__.register('media-scout', SettingsPage);
})();
