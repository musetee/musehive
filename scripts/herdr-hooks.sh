#!/usr/bin/env bash
# herdr's status hooks, so that herdr shows whether each agent is working, waiting or blocked: one for each agent
# installed here that herdr knows (Claude Code, Codex, GitHub Copilot CLI, OpenCode). Run again: a hook herdr
# calls current is left as it is. Codex then asks once whether to trust its new hooks: choose Trust all.
# An agent that was installed but never run has no folder of its own yet (GitHub Copilot CLI: ~/.copilot), so herdr
# cannot put its hook there: that one is said and skipped before herdr is asked, not counted as a failure. Every
# install herdr is asked for and does not finish is a failure.
#
#   bash herdr-hooks.sh
#
# HERDR_BIN names another herdr (tests).
set -u
herdr=${HERDR_BIN:-$(command -v herdr || echo "$HOME/.local/bin/herdr")}
[ -x "$herdr" ] || { echo "herdr is not installed: install it first"; exit 1; }
status=$("$herdr" integration status 2>&1) || { echo "herdr integration status stopped"; exit 1; }
folder() {          # the folder herdr puts the agent's hook in; the agent makes it the first time it runs
    case "$1" in opencode) echo "$HOME/.config/opencode" ;; *) echo "$HOME/.$1" ;; esac
}
bad=0
for agent in claude codex copilot opencode; do
    if ! command -v "$agent" >/dev/null && [ ! -x "$HOME/.local/bin/$agent" ] && [ ! -x "$HOME/.opencode/bin/$agent" ]; then
        continue
    fi
    if printf '%s\n' "$status" | grep -q "^$agent: current"; then
        echo "$agent: current, left as it is"
    elif [ ! -d "$(folder "$agent")" ]; then
        echo "$agent: run $agent once first, then install this again; if you do not use $agent, leave it"
        echo "$agent：先运行一次 $agent，再点一次安装；不用它可以不管"
    elif "$herdr" integration install "$agent"; then
        echo "$agent: installed"
    else
        echo "$agent: herdr integration install stopped"
        bad=1
    fi
done
exit "$bad"
