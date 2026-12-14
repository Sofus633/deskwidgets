# Setup: Android phone (Termux)

This guide runs the collector on Android using Termux.
Use Termux from **F-Droid** or **GitHub** (not the old Play Store version).

## 1. Install packages in Termux

1. Open Termux.
2. Update packages and install Python, Git, and cron:

```bash
pkg update && pkg upgrade -y
pkg install -y python git cronie termux-services
```

3. *(Optional)* If you prefer Android's built-in job scheduler over `cronie`, also install the **Termux:API** app from F-Droid and run:

```bash
pkg install -y termux-api
```

4. If you use `cronie`, install the **Termux:Boot** app from F-Droid and open it once so Android enables boot scripts.

## 2. Clone the fork and install

1. Clone your fork:

```bash
git clone --depth 1 -b collector https://github.com/Sofus633/deskwidgets.git
cd deskwidgets
```

2. Run the user-level installer:

```bash
./collector/install.sh --device android-termux
```

3. What the installer sets up on Termux:
   - Installs the command at `$PREFIX/bin/agent-usage-collect` (already on your Termux `PATH`).
   - Copies the small runtime to `~/.local/share/agent-usage`.
   - If `termux-job-scheduler` is installed, registers a 30-minute persisted job.
   - Otherwise, creates `~/.termux/boot/start-agent-usage.sh` (`chmod +x`) and adds a tagged `crontab` line (`# agent-usage-collect`) for `cronie`.

4. If you use `cronie`, start `crond` now (restart Termux once after installing `termux-services` if needed):

```bash
sv-enable crond 2>/dev/null || crond
crontab -l
```

## 3. Save your webhook secret

Never paste your secret into chat. Save it yourself:

1. Copy the webhook secret from your Grok Bot routine panel.
2. Create the private file with mode `600`:

```bash
install -m 600 /dev/null ~/.config/agent-usage/webhook_secret
```

3. Edit the file, paste the secret on one line, and save:

```bash
nano ~/.config/agent-usage/webhook_secret
```

   *(If `nano` is not installed, run `pkg install -y nano` first.)*

4. Check permissions (must show `-rw-------`):

```bash
ls -l ~/.config/agent-usage/webhook_secret
```

*(Alternative: set `AGENT_USAGE_WEBHOOK_SECRET` in your shell profile.)*

## 4. Sign in to your accounts on Android

On a phone, `--device-auth` and `--manual` work best because switching apps can pause a local callback server:

1. OpenAI / Codex (device code flow):

```bash
agent-usage-collect login codex --device-auth
```

2. Anthropic / Claude (manual copy-paste flow):

```bash
agent-usage-collect login claude --manual
```

3. Google / Antigravity (manual copy-paste flow):

```bash
agent-usage-collect login agy --manual
```

4. Tap or copy each printed URL into your phone browser, approve sign-in yourself, and paste the code or redirect URL back into Termux when asked.

## 5. Test and keep it running

1. Check status:

```bash
agent-usage-collect status
```

2. Test locally without sending:

```bash
agent-usage-collect --once --no-send
```

3. Send one real report:

```bash
agent-usage-collect --once
```

4. On Android, open **Settings -> Apps -> Termux -> Battery** and set it to **Unrestricted** so Android does not kill scheduled runs.

## Uninstall

Run:

```bash
~/deskwidgets/collector/install.sh --uninstall
```

Your tokens and webhook secret in `~/.config/agent-usage/` stay safe unless you delete them yourself.
