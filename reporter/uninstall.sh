#!/bin/zsh
# Stops the reporter and removes its launchd agent and its private copy. --forget-tokens also deletes its own Keychain items (never the
# growth runner's). dashboard.json is kept; delete it by hand if you want.
set -u
label=studio.mangosteen.ai-usage-reporter
launchctl bootout gui/$UID/$label 2>/dev/null && print 'Stopped the reporter.'
rm -f "$HOME/Library/LaunchAgents/$label.plist"
rm -rf "$HOME/Library/Application Support/Claude Usage/reporter-bin"
if [[ ${1:-} == --forget-tokens ]]; then
  for a in device-token cf-access-client-id cf-access-client-secret; do
    /usr/bin/security delete-generic-password -s studio.mangosteen.ai-usage-reporter -a $a >/dev/null 2>&1 && print "Deleted $a"
  done
fi
