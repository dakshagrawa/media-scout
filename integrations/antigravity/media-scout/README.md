# Media Scout — Antigravity Plugin Adapter

This directory packages a minimal, **isolated, read-only** [Antigravity](https://github.com/dakshagrawa/media-scout) plugin adapter separate from the native Hermes plugin under `plugins/media-scout/`. Keeping it under `integrations/antigravity/media-scout/` leaves `hermes plugins install dakshagrawa/media-scout/plugins/media-scout` untouched.

## What it provides

- `plugin.json`: Antigravity plugin manifest — ships with `"disabled": true` so opt-in enablement is explicit.
- `agents/media-scout.md`: scoped subagent (`subagent: true`, `inheritMcp: false`, tools restricted to `read_file` and `run_command`).
- `skills/media-scout-antigravity/SKILL.md`: progressive-disclosure procedure for invoking the offline bridge.
- `rules/AGENTS.md`: always-on least-privilege guardrails active only while this plugin is enabled.
- `scripts/scout_bridge.py`: pure Python stdlib CLI invoking `plugins/media-scout/{sources,policy,context_inventory}.py` directly without network access, subprocesses, file writes, or Hermes runtime imports.

## Isolation & open gates

- **Automatic routing disabled:** offline local-classifier evaluations remain unqualified (`3/8`, `1/8`, and reviewer timeout); `status` and `validate-policy` always report `auto_routing_enabled: false` and `local_classifier_qualified: false`.
- **No messaging or credential access:** no Discord/Telegram sessions, browser cookies, `.env*` files, auth stores, or live Hermes `config.yaml` reads.
- **No network or external writes:** URL parsing never fetches; inventory lookup reads only an explicitly passed, non-symlink regular file (max 256 KiB); no GitHub writes or reviewer dispatch.
- **Open roadmap gates:** Epic `#18`; specifically `#21` (decision policy / relevance qualification), `#23` (cost-aware handoff & authorized execution), and `#24` (integrated qualification and acceptance).

## Local install (one step — opt-in, not executed automatically)

Copy the bundle into your global Antigravity plugins directory (replace `$REPO` with your local checkout path):

```bash
cp -r "$REPO/integrations/antigravity/media-scout" "$HOME/.gemini/config/plugins/media-scout"
```

Because `scout_bridge.py` sits outside the checkout once copied, export `MEDIA_SCOUT_REPO_ROOT="$REPO"` before running bridge commands (or invoke `$REPO/integrations/antigravity/media-scout/scripts/scout_bridge.py` directly).

Manage enable/disable in Antigravity Customizations at `[media-scout](customization://media-scout)` — the bundle ships with `"disabled": true` and loads nothing until you turn it on.

## Verify

```bash
python3 -I "$REPO/integrations/antigravity/media-scout/scripts/scout_bridge.py" status
```

## Optional future MCP wrapper

No active `mcp_config.json` is shipped so enabling this plugin never launches a background process with placeholder paths. If a stdio MCP server is desired after `#21`/`#24` qualification, wrap the four `scout_bridge.py` subcommands behind explicit `MEDIA_SCOUT_REPO_ROOT` configuration rather than granting filesystem-wide or credential access.

## Rollback

Disable in `[media-scout](customization://media-scout)` and remove the copied directory:

```bash
rm -rf "$HOME/.gemini/config/plugins/media-scout"
```
