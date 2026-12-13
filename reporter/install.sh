#!/bin/zsh
# Sends this Mac's AI plan usage to a team dashboard every 30 minutes (reporter/README.md).
#
#   reporter/install.sh --url https://dashboard.example.com [--use-growth-runner] [--codex personal|shared] [--antigravity personal|shared]
#
# Writes ~/Library/Application Support/Claude Usage/dashboard.json (no secrets), stores the device token and the
# optional Cloudflare Access service token in the Keychain (asked for here, never passed as arguments), copies the
# reporter to a private folder pinned to this commit, installs the launchd agent and sends a first report. Run it again
# to update or change anything.
# --use-growth-runner reuses the device and Access tokens the growth runner already keeps on this Mac. That device can
# also claim runner jobs, so a compromised reporter could use it for more than reporting; a separate device with only
# the ai_usage capability is safer and is the default.
set -eu
cd -- "${0:A:h}"

label=studio.mangosteen.ai-usage-reporter
support="$HOME/Library/Application Support/Claude Usage"
config="$support/dashboard.json"
agent="$HOME/Library/LaunchAgents/$label.plist"
log="$HOME/Library/Logs/AI Usage Reporter.log"
service=studio.mangosteen.ai-usage-reporter
url='' codex=false antigravity=false

while (( $# )); do
  case $1 in
    --url) url=$2; shift 2 ;;
    --use-growth-runner) service=studio.mangosteen.growth-runner; shift ;;
    --codex) codex=$2; shift 2 ;;
    --antigravity) antigravity=$2; shift 2 ;;
    *) print -u2 "Unknown option $1"; exit 2 ;;
  esac
done
for v in $codex $antigravity; do
  [[ $v == false || $v == personal || $v == shared ]] || { print -u2 'Use personal or shared for --codex and --antigravity.'; exit 2; }
done
[[ -n $url ]] || { print -n 'Dashboard address (https://…): '; read -r url; }
[[ $url =~ '^https://[a-z0-9-]+(\.[a-z0-9-]+)+/?$' ]] || { print -u2 'The address must be https:// and a host name only.'; exit 2; }

/usr/bin/python3 -I report_usage.py --self-test >/dev/null || { print -u2 'Self-test failed; nothing installed.'; exit 1; }

has_item() { /usr/bin/security find-generic-password -s $service -a $1 >/dev/null 2>&1 }
# The value goes to `security -i` on stdin, so it never appears in the process list.
store_item() {
  local value
  print -n "$2: "; read -rs value; print
  [[ $value =~ '^[A-Za-z0-9._~+/=-]{1,512}$' ]] || { print -u2 'That does not look like a token; nothing stored.'; exit 1; }
  print -r -- "add-generic-password -U -s $service -a $1 -w $value" | /usr/bin/security -i >/dev/null
  has_item $1 || { print -u2 "Could not store $1 in the Keychain."; exit 1; }
}

if [[ $service == studio.mangosteen.growth-runner ]]; then
  has_item device-token || { print -u2 'The growth runner has no device token on this Mac; run without --use-growth-runner.'; exit 1; }
  print 'Using the growth runner device on this Mac.'
else
  has_item device-token || store_item device-token 'Device token (from the dashboard, Settings › Runners and devices)'
  if ! has_item cf-access-client-id; then
    print -n 'Is the dashboard behind Cloudflare Access with a service token for devices? [y/N] '; read -r yn
    if [[ $yn == [yY]* ]]; then
      store_item cf-access-client-id 'Access service token client id'
      store_item cf-access-client-secret 'Access service token client secret'
    fi
  fi
fi

mkdir -p "$support" "${agent:h}" "${log:h}"
q() { [[ $1 == false ]] && print false || print "\"$1\"" }
cat > "$config" <<JSON
{
  "url": "${url%/}",
  "keychain_service": "$service",
  "claude": "personal",
  "codex": $(q $codex),
  "antigravity": $(q $antigravity)
}
JSON
chmod 600 "$config"

# launchd runs a private copy, not this clone, so a later `git pull` never changes the code that holds the tokens
# until install.sh is run again on purpose. The copy is pinned to the commit printed here.
bin="$support/reporter-bin"
commit=$(git -C .. rev-parse --short HEAD 2>/dev/null || print unknown)
[[ -z $(git -C .. status --porcelain 2>/dev/null) ]] || print -u2 'Note: this clone has uncommitted changes; they are installed too.'
rm -rf "$bin"; mkdir -p "$bin/reporter" "$bin/codex-usage" "$bin/antigravity-usage"
cp report_usage.py "$bin/reporter/"
cp ../codex-usage/read_usage.py "$bin/codex-usage/"
cp ../antigravity-usage/read_usage.py "$bin/antigravity-usage/"
print $commit > "$bin/COMMIT"
chmod -R go-rwx "$bin"; chmod 700 "$bin"
script="$bin/reporter/report_usage.py"

# plutil sets the values as plist strings, so no path character can alter the file.
cp $label.plist "$agent"
/usr/bin/plutil -replace ProgramArguments.2 -string "$script" "$agent"
/usr/bin/plutil -replace StandardOutPath -string "$log" "$agent"
/usr/bin/plutil -replace StandardErrorPath -string "$log" "$agent"
/usr/bin/plutil -lint "$agent" >/dev/null
launchctl bootout gui/$UID/$label 2>/dev/null || true
launchctl bootstrap gui/$UID "$agent"
print "Installed commit $commit. It reports every 30 minutes; log: $log"
print 'First report:'
/usr/bin/python3 -I "$script"
