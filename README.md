# Media Scout

Turn a shared link or post into source-backed notes and a review task, without handing control to an unqualified model or stuffing secrets into a repo.

Everything lives in one repository and one plugin directory (`plugins/media-scout/`). Each agent harness reads only the files it understands:

| Harness | Files it reads | Status |
| --- | --- | --- |
| Hermes Agent | `plugin.yaml`, `__init__.py`, `discord_commands.py`, `bridge.py`, `skills/workflow/` | Experimental, opt-in |
| Antigravity | `plugin.json`, `agents/media-scout.md`, `rules/AGENTS.md`, `skills/media-scout-antigravity/`, `scripts/scout_bridge.py` | Isolated, read-only, ships disabled |
| Discord (via Hermes) | `plugins/media-scout/discord_commands.py` | Requires your own bot, owner ID, guild, channel, and thread |
| Discord (via Antigravity) | `plugins/media-scout/scripts/discord_antigravity_bridge.py` | Owner-gated wrapper using `media-scout` + `gemini-helium-low` |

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

You have two ways to wire Discord into the same `plugins/media-scout/` folder:

1. **Hermes gateway (`plugins/media-scout/discord_commands.py`):** handles explicit owner commands inside one configured thread using Hermes's live gateway session objects (`gateway.session.SessionSource` and `HERMES_SESSION_*`). It stays off unless you enable `allow_discord_intake_commands`.
2. **Antigravity bridge (`plugins/media-scout/scripts/discord_antigravity_bridge.py`):** connects your existing Discord bot token directly to Antigravity using the `media-scout` agent, the bundled `media-evidence-library` and `workflow` skills, and the lightweight `gemini-helium-low` model (Gemini Helium (Low) from `agy models`, with `gemini-4-hydrogen-low` as an alternative) by default. It only admits links or safe Discord CDN media attachments from your exact owner ID, server ID, and channel ID (with optional thread scoping), strips the bot token from the child process environment, and keeps automatic routing off.

Do not run Hermes's Discord gateway and `discord_antigravity_bridge.py run` on the same bot token at the same time. Stop the Hermes Discord gateway first, or create a separate free bot token in the Discord Developer Portal. Never use personal Discord browser cookies or session tokens.

### Quick start for the Antigravity Discord bridge

Install `discord.py` in a local virtual environment (offline checks do not need it):

```bash
python3 -m venv .venv
.venv/bin/python -m pip install 'discord.py>=2.3'
```

Set your IDs and bot token in your shell (never commit them to Git):

```bash
export MEDIA_SCOUT_OWNER_ID="<your-discord-user-id>"
export MEDIA_SCOUT_GUILD_ID="<your-server-id>"
export MEDIA_SCOUT_CHANNEL_ID="<your-channel-id>"
# Optional: restrict to one thread
# export MEDIA_SCOUT_THREAD_ID="<your-thread-id>"
export MEDIA_SCOUT_DISCORD_BOT_TOKEN="<your-bot-token>"
```

Check the config and run a local dry run first:

```bash
python3 -I plugins/media-scout/scripts/discord_antigravity_bridge.py check-config
MEDIA_SCOUT_AGY_BACKEND=dry_run python3 -I plugins/media-scout/scripts/discord_antigravity_bridge.py simulate \
  --message "https://www.instagram.com/reel/AbCdEf12345/" \
  --author "$MEDIA_SCOUT_OWNER_ID" \
  --guild "$MEDIA_SCOUT_GUILD_ID" \
  --channel "$MEDIA_SCOUT_CHANNEL_ID" \
  --dispatch
```

Start the live listener when you are ready:

```bash
.venv/bin/python -I plugins/media-scout/scripts/discord_antigravity_bridge.py run
```

By default it invokes `agy --print ... --output-format json --disable-slash-commands --model gemini-helium-low --agent media-scout`. Switch which agent answers Discord with one environment variable:

- `MEDIA_SCOUT_AGY_BACKEND=agy_cli` (default): Antigravity on `gemini-helium-low`
- `MEDIA_SCOUT_AGY_BACKEND=conversation_service`: creates a new local Antigravity conversation (requires loopback `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN`)
- `MEDIA_SCOUT_AGY_BACKEND=hermes_cli`: Hermes Agent via `hermes chat --query-file - --oneshot -Q --format text` (optional `MEDIA_SCOUT_HERMES_MODEL` and `MEDIA_SCOUT_WORKDIR`)

Local runtime state and backlog snapshots belong under gitignored `runtime/` and are never committed.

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
  scripts/
    scout_bridge.py             Offline stdlib CLI bridge for Antigravity
    discord_antigravity_bridge.py  Owner-gated Discord to Antigravity wrapper
  skills/                       workflow, media-evidence-library, and media-scout-antigravity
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
