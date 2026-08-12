#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Publish this repository to GitHub.
#
# The local repository already contains the full incremental commit history
# (15 commits) that the capstone brief requires. This script only adds the
# remote and pushes it — it does not squash or re-create history.
#
# Usage:
#   ./push_to_github.sh                       # interactive
#   ./push_to_github.sh my-username my-repo   # non-interactive
# ---------------------------------------------------------------------------
set -euo pipefail

REPO_NAME_DEFAULT="talentflow-hr-agent"

USERNAME="${1:-}"
REPO_NAME="${2:-$REPO_NAME_DEFAULT}"

if [[ -z "$USERNAME" ]]; then
  read -rp "GitHub username: " USERNAME
  read -rp "Repository name [$REPO_NAME_DEFAULT]: " INPUT
  REPO_NAME="${INPUT:-$REPO_NAME_DEFAULT}"
fi

DESCRIPTION="Multi-agent HR onboarding orchestration built with LangGraph — guardrails, checkpointing, human-in-the-loop approval and cloud deployment. Capstone for Advanced Agentic AI Systems Engineering (SDAIA Academy)."

echo
echo "About to publish:"
echo "  repository : https://github.com/$USERNAME/$REPO_NAME  (public)"
echo "  commits    : $(git rev-list --count HEAD)"
echo "  branch     : $(git rev-parse --abbrev-ref HEAD)"
echo

# --- Safety check: never publish secrets ----------------------------------
if git ls-files | grep -Eq '(^|/)\.env$|\.pem$|\.key$'; then
  echo "ABORT: a secret-looking file is tracked by git. Remove it before pushing." >&2
  git ls-files | grep -E '(^|/)\.env$|\.pem$|\.key$' >&2
  exit 1
fi
echo "Secret check passed — no .env, *.pem or *.key files are tracked."
echo

read -rp "Continue? [y/N] " CONFIRM
[[ "$CONFIRM" =~ ^[Yy]$ ]] || { echo "Cancelled."; exit 0; }

# --- Create the remote repository -----------------------------------------
if command -v gh >/dev/null 2>&1; then
  echo "Creating the repository with the GitHub CLI..."
  gh repo create "$USERNAME/$REPO_NAME" \
      --public \
      --description "$DESCRIPTION" \
      --source=. \
      --remote=origin \
      --push
  echo
  echo "Done: https://github.com/$USERNAME/$REPO_NAME"
  exit 0
fi

# --- Fallback: manual repository creation ---------------------------------
cat <<EOF

The GitHub CLI (gh) is not installed, so create the repository manually:

  1. Open https://github.com/new
  2. Repository name : $REPO_NAME
  3. Visibility      : Public
  4. Do NOT tick "Add a README", ".gitignore" or "license" —
     this repository already has all three, and an initial commit on the
     remote would force a merge and spoil the clean history.
  5. Click "Create repository", then press Enter here.

EOF
read -rp "Press Enter once the empty repository exists... " _

git remote remove origin 2>/dev/null || true
git remote add origin "https://github.com/$USERNAME/$REPO_NAME.git"
git branch -M main
git push -u origin main

echo
echo "Done: https://github.com/$USERNAME/$REPO_NAME"
echo
echo "Recommended next steps on the repository page:"
echo "  * Add topics: langgraph, multi-agent, agentic-ai, llm, guardrails, sdaia"
echo "  * Set the description to the one-line summary above"
echo "  * Star https://github.com/SDAIAAcademy (encouraged by the capstone brief)"
