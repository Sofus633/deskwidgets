# Setup: 42 school machine (Linux, no root, small home quota)

This guide keeps disk usage very small.
No `sudo` or root access is needed.
The installer only copies the tiny Python runtime into `~/.local/share/agent-usage` (no tests, no cache files).

## 1. Clone into a temp folder to save home quota

1. Open a terminal on the 42 machine.
2. Clone the fork into `/tmp` (or `/goinfre/$USER` if available):

```bash
cd /tmp
git clone --depth 1 -b collector https://github.com/Sofus633/deskwidgets.git deskwidgets-collector
cd deskwidgets-collector
```

## 2. Run the user-level installer

1. Run the installer:

```bash
./collector/install.sh --device 42-machine
```

2. The installer automatically picks the best scheduler:
   - If `systemd --user` is not available, it falls back to your user `crontab`.
   - You can also force crontab with `--scheduler cron`.

3. Remove the temporary clone to free space (the collector now runs from `~/.local/share/agent-usage`):

```bash
cd ~
rm -rf /tmp/deskwidgets-collector
```

4. Check how little space it uses:

```bash
du -sh ~/.local/share/agent-usage ~/.config/agent-usage
```

## 3. Add `~/.local/bin` to your PATH

1. Check if `agent-usage-collect` is found:

```bash
command -v agent-usage-collect
```

2. If nothing prints, add `~/.local/bin` to your shell startup file (`~/.zshrc` or `~/.bashrc`):

```bash
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc
export PATH="$HOME/.local/bin:$PATH"
```

*(Use `~/.bashrc` instead of `~/.zshrc` if your shell is bash.)*

## 4. Save your webhook secret

Never paste your secret into chat. Save it yourself:

1. Copy the webhook secret from your Grok Bot routine panel.
2. Create the private file with mode `600`:

```bash
install -m 600 /dev/null ~/.config/agent-usage/webhook_secret
```

3. Open the file in `nano` or `vim`, paste the secret on one line, and save:

```bash
nano ~/.config/agent-usage/webhook_secret
```

4. Check permissions (must show `-rw-------`):

```bash
ls -l ~/.config/agent-usage/webhook_secret
```

*(Alternative: export `AGENT_USAGE_WEBHOOK_SECRET` in your environment.)*

## 5. Sign in to your accounts

If you have a browser on the machine, run the normal login commands.
If there is no local browser (for example over SSH), use `--device-auth` or `--manual`:

1. OpenAI / Codex (device code works well without a local browser):

```bash
agent-usage-collect login codex --device-auth
```

2. Anthropic / Claude (manual copy-paste works well without a local browser):

```bash
agent-usage-collect login claude --manual
```

3. Google / Antigravity (manual copy-paste if localhost callback cannot open a browser):

```bash
agent-usage-collect login agy --manual
```

4. Open the printed URL on your phone or laptop, approve sign-in yourself, and paste the code or redirect URL back into the terminal when asked.

## 6. Test and check your crontab

1. Test locally without sending:

```bash
agent-usage-collect --once --no-send
```

2. Check status:

```bash
agent-usage-collect status
```

3. Check that your crontab job is installed:

```bash
crontab -l
```

   Look for the line ending with `# agent-usage-collect`.
   It runs `agent-usage-collect --once` every 30 minutes without touching your other cron jobs.

## Uninstall

If you still have the repo, run `./collector/install.sh --uninstall`.
If you already deleted the temp clone, you can clean up in three commands:

```bash
crontab -l | grep -v '# agent-usage-collect' | crontab -
rm -rf ~/.local/bin/agent-usage-collect ~/.local/share/agent-usage
```

Your tokens and webhook secret in `~/.config/agent-usage/` stay untouched unless you delete that folder yourself.
