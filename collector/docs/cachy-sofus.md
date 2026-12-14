# Setup: cachy-sofus (CachyOS / Arch Linux)

This guide sets up the collector on your main PC.
Your home folder is almost full, so keep the git repo under `/mnt/games`.
The installer only copies a tiny runtime to `~/.local/share/agent-usage`.

## 1. Clone the fork on `/mnt/games`

1. Open a terminal.
2. Create the dev folder and clone your fork:

```bash
mkdir -p /mnt/games/dev
cd /mnt/games/dev
git clone -b collector https://github.com/Sofus633/deskwidgets.git
cd deskwidgets
```

3. If you already cloned the repo there, just pull the latest branch:

```bash
cd /mnt/games/dev/deskwidgets
git fetch origin
git checkout collector
git pull origin collector
```

## 2. Run the user-level installer

1. Run the installer (no `sudo` needed):

```bash
./collector/install.sh --device cachy-sofus
```

2. This does four things:
   - Copies the tiny Python runtime to `~/.local/share/agent-usage`.
   - Installs the command `~/.local/bin/agent-usage-collect`.
   - Saves `"device": "cachy-sofus"` in `~/.config/agent-usage/config.json`.
   - Installs and enables a systemd user timer (every 30 minutes).

3. If `agent-usage-collect` is not found in your shell, add `~/.local/bin` to your `PATH` (for example in `~/.bashrc` or `~/.zshrc`):

```bash
export PATH="$HOME/.local/bin:$PATH"
```

## 3. Save your webhook secret

Never paste your secret into chat. Save it yourself:

1. Copy the webhook secret from your Grok Bot routine panel.
2. Create the private file with mode `600`:

```bash
install -m 600 /dev/null ~/.config/agent-usage/webhook_secret
```

3. Open it in your editor, paste the secret on one line, and save:

```bash
nano ~/.config/agent-usage/webhook_secret
```

4. Check permissions (must show `-rw-------`):

```bash
ls -l ~/.config/agent-usage/webhook_secret
```

*(Alternative: set the `AGENT_USAGE_WEBHOOK_SECRET` environment variable.)*

## 4. Sign in to your accounts

Approve each sign-in yourself in your browser:

1. OpenAI / Codex:

```bash
agent-usage-collect login codex
```

2. Anthropic / Claude:

```bash
agent-usage-collect login claude
```

3. Google / Antigravity:

```bash
agent-usage-collect login agy
```

*(On CachyOS, tokens are saved in your OS keyring if `secret-tool` is running, or in `~/.config/agent-usage/tokens.json` with mode `600`.)*

## 5. Test the collector

1. Check status:

```bash
agent-usage-collect status
```

2. Print JSON locally without sending:

```bash
agent-usage-collect --once --no-send
```

3. Send one real report:

```bash
agent-usage-collect --once
```

## 6. Check the systemd user timer

1. Check the timer status:

```bash
systemctl --user status agent-usage-collect.timer
```

2. See when the next run will happen:

```bash
systemctl --user list-timers agent-usage-collect.timer
```

3. Run the timer service once right now to test it:

```bash
systemctl --user start agent-usage-collect.service
journalctl --user -u agent-usage-collect.service -n 20 --no-pager
```

## Uninstall

Run:

```bash
/mnt/games/dev/deskwidgets/collector/install.sh --uninstall
```

Your tokens and webhook secret stay untouched unless you delete `~/.config/agent-usage/` yourself.
