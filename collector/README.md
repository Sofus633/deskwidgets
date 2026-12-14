# agent-usage-collect

A small, headless usage collector for your AI accounts.
It uses Python 3 standard library only.
No root access or `pip install` is needed.
The existing Noctalia widget in `agent-usage/` stays untouched.

## What it collects

1. **Account quotas**: percent used (`used_percent`) and reset times (`resets_at` in UTC) from your accounts.
2. **All Google / Antigravity buckets**: every raw model bucket from `retrieveUserQuota`, including **Gemini 4 Neon** when present.
3. **Estimated local tokens**: local usage estimates are marked with `tokens_estimated` and `estimate_method`. They stay separate from official account limits.
4. **Providers**:
   - `codex` (OpenAI / ChatGPT): own login or read-only fallback to `~/.codex/auth.json` and session files.
   - `claude` (Anthropic): own login or read-only fallback to `~/.claude/.credentials.json`.
   - `agy` (Google / Antigravity): own login or read-only fallback to local Gemini/Antigravity CLI files.
   - `opencode`: read-only local storage totals (SQLite or JSON). No account login needed.
   - `grok`: reports `status: "unsupported"` with a short note. Grok Bot tracks its own usage.

## Device setup guides

Pick your device guide for step-by-step instructions:

1. [cachy-sofus (CachyOS / Arch Linux)](docs/cachy-sofus.md)
2. [42 school machine (Linux, no root, small quota)](docs/42-machine.md)
3. [stickyt (Linux, macOS, or Windows)](docs/stickyt.md)
4. [Android phone (Termux)](docs/android-termux.md)

## Quick install

1. Open a terminal in this repository.
2. Run the user-level installer:

```bash
./collector/install.sh --device YOUR-DEVICE-NAME
```

3. Use `--dry-run` first if you want to preview every step without changing files:

```bash
./collector/install.sh --device YOUR-DEVICE-NAME --dry-run
```

4. Useful installer flags:
   - `--device NAME`: sets the device name in `config.json`.
   - `--interval MINUTES`: sets how often the job runs (default: `30`).
   - `--scheduler auto|systemd|cron|termux|none`: picks the scheduler (default: `auto`).
   - `--dry-run`: prints planned steps without changing anything.
   - `--uninstall`: removes the installed command, runtime files, and scheduled job. Keeps your tokens and secrets safe.

## Webhook secret setup

Never paste your webhook secret, tokens, or passwords into chat.
Never commit them to git.

Save the secret yourself in one of these two ways:

### Option A: Secret file (recommended)

1. Copy the webhook secret from your Grok Bot routine panel.
2. Create an empty private file with mode `600`:

```bash
mkdir -p ~/.config/agent-usage
chmod 700 ~/.config/agent-usage
install -m 600 /dev/null ~/.config/agent-usage/webhook_secret
```

3. Open the file in a text editor and paste the secret on one line:

```bash
nano ~/.config/agent-usage/webhook_secret
```

4. Save and close the editor. Check the file mode is `-rw-------`:

```bash
ls -l ~/.config/agent-usage/webhook_secret
```

### Option B: Environment variable

Set `AGENT_USAGE_WEBHOOK_SECRET` in your shell or service environment.
If the secret is missing, the collector still prints the JSON, shows a short warning, and skips sending.

## CLI commands

1. **Collect once, print JSON, and send to webhook**:

```bash
agent-usage-collect --once
```

2. **Collect once and print JSON only (do not send)**:

```bash
agent-usage-collect --once --no-send
```

3. **Sign in to a provider account**:

```bash
agent-usage-collect login codex
agent-usage-collect login claude
agent-usage-collect login agy
```

   - Add `--device-auth` for device-code sign-in (good on phones or headless machines).
   - Add `--manual` to paste the redirect URL or code by hand (good if there is no local browser).

4. **Log out of a provider (removes only collector tokens)**:

```bash
agent-usage-collect logout codex
```

5. **Check config, webhook status, and login status**:

```bash
agent-usage-collect status
```

6. **List supported providers or run specific ones**:

```bash
agent-usage-collect providers
agent-usage-collect providers codex agy --no-send
```

7. **Override device name for one run**:

```bash
agent-usage-collect --device cachy-sofus --once --no-send
```

## Config and files

All files stay inside your user folders:

- Runtime code: `~/.local/share/agent-usage/` (tiny footprint, no tests or cache files).
- Launcher command: `~/.local/bin/agent-usage-collect` (or `$PREFIX/bin/agent-usage-collect` on Termux).
- Config file: `~/.config/agent-usage/config.json`.
- Collector tokens: OS keyring when available, else `~/.config/agent-usage/tokens.json` (`chmod 600`).
- Webhook secret: `~/.config/agent-usage/webhook_secret` (`chmod 600`).
- Retry queue on send failure: `~/.local/state/agent-usage/last.json` (retried on the next run).

Example `~/.config/agent-usage/config.json`:

```json
{
  "device": "cachy-sofus",
  "interval_minutes": 30,
  "providers": ["codex", "claude", "agy", "opencode", "grok"]
}
```

Device name order:
1. `--device NAME` flag
2. `device` in `config.json`
3. Your machine hostname

## Tests and secret scan

Run all offline tests (uses recorded fixtures and a local mock server, never calls live APIs):

```bash
./collector/run-tests.sh
```

Run the secret scan before committing:

```bash
./collector/scripts/secret-scan.sh
```

## Uninstall

1. Run:

```bash
./collector/install.sh --uninstall
```

2. This removes the command, runtime folder, and timer/cron job.
3. Your `tokens.json` and `webhook_secret` are kept unless you delete `~/.config/agent-usage/` yourself.
