# Setup: stickyt (Linux, macOS, or Windows)

This collector uses Python 3 standard library only, so it runs on Linux, macOS, and Windows.
Follow the section for the OS installed on `stickyt`.

## Option 1: Linux (recommended)

1. Clone the fork:

```bash
git clone -b collector https://github.com/Sofus633/deskwidgets.git
cd deskwidgets
```

2. Run the user-level installer (no `sudo` needed):

```bash
./collector/install.sh --device stickyt
```

   The installer automatically sets up a systemd user timer, or falls back to `crontab`.

3. If needed, add `~/.local/bin` to your `PATH` in `~/.bashrc` or `~/.zshrc`:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

4. Save your webhook secret yourself (never paste it into chat):

```bash
install -m 600 /dev/null ~/.config/agent-usage/webhook_secret
nano ~/.config/agent-usage/webhook_secret
```

   *(Or set the `AGENT_USAGE_WEBHOOK_SECRET` environment variable.)*

5. Sign in to your accounts:

```bash
agent-usage-collect login codex
agent-usage-collect login claude
agent-usage-collect login agy
```

6. Test locally without sending, then check your scheduler:

```bash
agent-usage-collect --once --no-send
systemctl --user status agent-usage-collect.timer || crontab -l
```

---

## Option 2: macOS

1. Make sure Python 3 is installed (`python3 --version`).
2. Clone the fork and run the installer with `cron`:

```bash
git clone -b collector https://github.com/Sofus633/deskwidgets.git
cd deskwidgets
./collector/install.sh --device stickyt --scheduler cron
```

3. Add `~/.local/bin` to your `PATH` in `~/.zshrc`:

```bash
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc
export PATH="$HOME/.local/bin:$PATH"
```

4. Save your webhook secret yourself (never paste it into chat):

```bash
install -m 600 /dev/null ~/.config/agent-usage/webhook_secret
nano ~/.config/agent-usage/webhook_secret
```

5. Sign in to your accounts (on macOS, tokens are stored in macOS Keychain):

```bash
agent-usage-collect login codex
agent-usage-collect login claude
agent-usage-collect login agy
```

6. Test locally:

```bash
agent-usage-collect --once --no-send
```

7. *(Optional `launchd` alternative to `crontab`)*:
   - Run `./collector/install.sh --device stickyt --scheduler none` instead of `--scheduler cron`.
   - Create `~/Library/LaunchAgents/com.sofus.agent-usage-collect.plist` with `StartInterval` set to `1800` (30 minutes) and `ProgramArguments` pointing to `/Users/YOUR_USER/.local/bin/agent-usage-collect` and `--once`.
   - Load it with:

```bash
launchctl load -w ~/Library/LaunchAgents/com.sofus.agent-usage-collect.plist
```

---

## Option 3: Windows

1. Install **Python 3** (from python.org or Microsoft Store) and check `python --version` in PowerShell.
2. Clone the fork:

```powershell
git clone -b collector https://github.com/Sofus633/deskwidgets.git
cd deskwidgets
```

3. Save your webhook secret yourself (never paste it into chat):
   - **Option A**: Open Windows **Environment Variables** (User variables) and add `AGENT_USAGE_WEBHOOK_SECRET` with your secret value.
   - **Option B**: Create `%USERPROFILE%\.config\agent-usage\webhook_secret` and paste the secret on one line. Restrict file access to your user only (Right-click -> Properties -> Security).

4. Sign in to your accounts from the repo folder:

```powershell
python collector\bin\agent-usage-collect --device stickyt login codex
python collector\bin\agent-usage-collect --device stickyt login claude
python collector\bin\agent-usage-collect --device stickyt login agy
```

5. Test locally without sending:

```powershell
python collector\bin\agent-usage-collect --once --no-send --device stickyt
```

6. Schedule it every 30 minutes with **Task Scheduler**:
   1. Open **Task Scheduler** -> **Create Basic Task**.
   2. Name it `agent-usage-collect`.
   3. Trigger: **Daily**, then open **Properties** -> **Triggers** -> **Edit** and check **Repeat task every: 30 minutes** for a duration of **Indefinitely**.
   4. Action: **Start a program**.
   5. Program/script: `python` (or the full path to `python.exe` / `pythonw.exe` to hide the console window).
   6. Add arguments: `collector\bin\agent-usage-collect --once --device stickyt`
   7. Start in: the full path to your `deskwidgets` folder (for example `C:\dev\deskwidgets`).
   8. Click **Finish** and right-click the task -> **Run** to test it.
