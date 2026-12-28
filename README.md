# Media Scout

Turn a shared link or post into source-backed notes and a review task, without handing control to an unqualified model or stuffing secrets into a repo.

Everything lives in one repository and one plugin directory (`plugins/media-scout/`). Each agent harness reads only the files it understands:

| Harness | Files it reads | Status |
| --- | --- | --- |
| Hermes Agent | `plugin.yaml`, `__init__.py`, `discord_commands.py`, `bridge.py`, `skills/workflow/` | Experimental, opt-in |
| Antigravity | `plugin.json`, `agents/media-scout.md`, `rules/AGENTS.md`, `skills/media-scout-antigravity/`, `scripts/scout_bridge.py` | Isolated, read-only, ships disabled |
| Discord (via Hermes) | `plugins/media-scout/discord_commands.py` | Requires your own bot, owner ID, guild, channel, and thread |

The project is still experimental, not production-ready. Offline tests pass against synthetic fixtures, which does not prove live extraction works on every social site or that a local model can triage links on its own. Read [qualification notes](plugins/media-scout/QUALIFICATION.md) before turning anything live.

## Quick install

Pick the harness you use. Both commands read from the same `plugins/media-scout/` folder.

### Hermes Agent

```bash
hermes plugins install dakshagrawa/media-scout/plugins/media-scout
```

See [plugin setup and security](plugins/media-scout/README.md) for the configuration keys, optional local extraction flags, and rollback steps.

### Antigravity

Clone this repository, then copy the plugin directory into your Antigravity plugins folder:

```bash
git clone https://github.com/dakshagrawa/media-scout.git
cp -r media-scout/plugins/media-scout "$HOME/.gemini/config/plugins/media-scout"
```

The plugin ships with `"disabled": true` in `plugin.json`, so nothing runs until you flip it on in Antigravity Customizations. You can sanity-check the offline bridge right away with standard Python 3.10+ (no extra packages needed):

```bash
python3 -I "$HOME/.gemini/config/plugins/media-scout/scripts/scout_bridge.py" status
```

It should print `"status": "ok"` and `"auto_routing_enabled": false`. No active `mcp_config.json` is shipped, so enabling it does not spawn background processes or touch your network, browser cookies, Discord, or Hermes configs.

To uninstall, disable it in Customizations and delete `$HOME/.gemini/config/plugins/media-scout`.

## Connecting Discord

The Hermes integration in `plugins/media-scout/discord_commands.py` handles explicit owner commands inside one configured Discord thread. It checks the exact owner ID, server ID, parent channel ID, and thread ID on every call and stays off unless you enable `allow_discord_intake_commands`.

It is not a standalone Discord bot yet. Today, it expects Hermes's gateway session objects (`gateway.session.SessionSource` and `HERMES_SESSION_*` variables). To hook Antigravity or another harness into Discord later, run a separate gateway or bot process using your own Discord bot token, owner allowlist, and dedicated channel, and pass verified events into a harness-neutral adapter. Do not use personal Discord browser cookies or session tokens.

## Why automatic routing stays off

Offline evaluations scored local classifiers at `3/8` and `1/8`, and the native reviewer timed out during qualification. Because of that, automatic routing, review dispatch, and publication stay disabled until the open gates are closed:

- Epic `#18`: overall Media Scout roadmap
- `#21`: decision policy and relevance qualification
- `#23`: cost-aware handoff and authorized execution
- `#24`: integrated qualification and acceptance

Sharing a link never authorizes installing packages, publishing code, spending money, messaging people, or changing accounts. Those actions still require your direct approval.

## Repository map

```text
plugins/media-scout/            Single plugin directory for Hermes and Antigravity
  plugin.yaml                   Hermes manifest
  plugin.json                   Antigravity manifest (disabled by default)
  agents/                       Antigravity subagent definition
  rules/                        Least-privilege Antigravity rules
  scripts/scout_bridge.py       Offline stdlib CLI bridge for Antigravity
  skills/                       Hermes workflow skill and Antigravity skill
  discord_commands.py           Model-free Discord command handler (Hermes gateway)
  sources.py, policy.py, ...    Shared URL parsing, policy, and bookkeeping core
workflows/media-scout/          Setup templates, diagram, and acceptance docs
media-evidence-library/         Standalone companion instruction skill
patches/media-thread-naming/    Optional upstream patch (not required or auto-applied)
snapshot-v1/                    Sanitized v1.0.x instruction-driven setup archive
archive/agent-reach/            Inactive fallback archive (not installed)
tests/                          Offline plugin, skill, dashboard, and integration tests
scripts/run_tests.sh            Main test runner
```

## Security and runtime data

Nothing in this repository contains private credentials, live profiles, or personal media. The plugin runs with host-user permissions and is not a filesystem sandbox; runtime data lives outside the repo under profile-scoped `plugin-data/media-scout/`. Keep live data and `.env` files out of Git.

If you split history back to its origins: this repository was extracted from [dakshagrawa/production-checklist](https://github.com/dakshagrawa/production-checklist). See [MIGRATION.md](MIGRATION.md) for provenance notes and [SECURITY.md](SECURITY.md) to report issues.

## Running the offline tests

Requires Python 3.10+. Tests use synthetic fixtures only and never touch live Discord or media sites.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
bash scripts/run_tests.sh -q
node --test tests/dashboard/test-settings.cjs
git diff --check
```

CI runs on Ubuntu with Python 3.10 and 3.13. Cross-platform jobs are manually dispatchable.

## Further reading

- [Plugin setup and qualification](plugins/media-scout/README.md)
- [Workflow setup](workflows/media-scout/README.md) and [acceptance criteria](workflows/media-scout/acceptance.md)
- [Version 1 setup snapshot](snapshot-v1/README.md) and [1.0.1 changes](snapshot-v1/CHANGES-1.0.1.md)
- [Contributing](CONTRIBUTING.md) and [changelog](CHANGELOG.md)

MIT License. The optional upstream-derived patch keeps its original license and attribution.
