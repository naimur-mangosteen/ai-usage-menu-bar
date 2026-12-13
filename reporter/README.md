# Dashboard reporter (optional)

Sends the usage this repo's menu-bar apps show to a team dashboard every 30 minutes, so a team can see everyone's
Claude limits and its shared Codex and Antigravity accounts in one place. The menu-bar apps work without it. It was
written for the Mangosteen growth dashboard, whose `POST /api/runner/ai-usage` route receives the reports; any
dashboard that accepts the same JSON works.

## What it sends

Per account: provider, `personal` or `shared`, a label, and per limit window the percent used and the reset time.
A failed check sends a fixed reason code (`login_expired`, `cli_missing`, …) instead. Nothing else: no logins, tokens,
emails, model names you typed, or CLI output. Check it yourself with:

```bash
python3 -I reporter/report_usage.py --dry-run
```

## How it reads

- **Claude:** the same Keychain item and usage endpoint as Claude Usage, for the default login. Set
  `"all_claude_logins": true` in `dashboard.json` to report every login in `accounts.json`; they are labelled
  "Claude Code", "Claude Code 2", …, never with the labels you typed. An expired login is reported as `login_expired`; the reporter renews nothing (Claude Usage or
  Claude Code does).
- **Codex and Antigravity:** this repo's own `read_usage.py` readers. If `agy` ever answers `/usage` as a model turn,
  the reporter stops checking Antigravity until you run `report_usage.py --check-antigravity-again`.

## Install

```bash
reporter/install.sh --url https://your-dashboard.example.com
```

It asks for the dashboard's device token and, if the dashboard is behind Cloudflare Access, its service token, and
stores them in the Keychain under `studio.mangosteen.ai-usage-reporter` (typed in, never passed as arguments). It
writes `~/Library/Application Support/Claude Usage/dashboard.json` (the address and which providers to report, no
secrets), copies the reporter and the two readers to `~/Library/Application Support/Claude Usage/reporter-bin` (mode
0700, pinned to the commit it prints), installs the launchd agent `studio.mangosteen.ai-usage-reporter` and sends a
first report. launchd runs that copy, so a `git pull` changes nothing until you run `install.sh` again.

Options:

- `--use-growth-runner`: reuse the device and Access tokens of the Mangosteen growth runner on this Mac. That device
  can also claim runner jobs, so prefer a separate device with only the `ai_usage` capability where you can.
- `--codex personal|shared`, `--antigravity personal|shared`: also report those. Use `shared` on the one Mac that
  holds a team login. Both are off by default.

Log: `~/Library/Logs/AI Usage Reporter.log`. Remove with `reporter/uninstall.sh` (`--forget-tokens` also deletes the
reporter's own Keychain items).

## Rules

- Runs with `/usr/bin/python3 -I` and the standard library only; nothing to install.
- The dashboard address must be `https://` and a host only; redirects are never followed.
- Secrets are read through `/usr/bin/security` into the process only, and never printed, logged or written to a file.
- The dashboard address and tokens are entered at install time. Never commit them here: this repo is public.
