---
name: github-workflow
description: Working with GitHub from a terminal with git and the gh CLI (clone, branch, commit, push, pull requests, issues, CI). Use when the task involves a GitHub repo, pushing changes, or opening or reviewing a pull request.
metadata:
  dashboard-auto: "false"
---
You have git and the GitHub CLI (`gh`) in the shell, already signed in as the owner of this machine
(`gh auth status` shows who). git uses the same login for https pushes. Never print, echo or write the
token anywhere, and never put it in a remote URL or a file.

Finding things
- `gh repo list --limit 50`, `gh repo view OWNER/REPO`, `gh issue list -R OWNER/REPO`, `gh pr list -R OWNER/REPO`
- `gh pr view N --comments`, `gh pr diff N`, `gh issue view N --comments`
- Only `gh api` REST calls are reliable for anything else: `gh api repos/OWNER/REPO/commits?per_page=10`

Making a change
1. Work in a clone: `gh repo clone OWNER/REPO` (or `git pull --ff-only` if it is already cloned). Check `git status` first.
2. Make a branch named for the change: `git switch -c fix-short-name`. Never commit straight to main/master
   unless the user says so.
3. Make the change, run the project's tests or at least run the code once, then `git add -p` or `git add <files>`
   (only the files you meant to change) and `git commit -m "Short summary"` with a body explaining why.
4. `git push -u origin HEAD`.
5. Open a pull request: `gh pr create --fill --base main` (or `--title ... --body ...`). Put the PR link in your reply.
6. CI: `gh pr checks N --watch` or `gh run list -R OWNER/REPO --limit 5`; `gh run view RUN_ID --log-failed` for failures.

Rules
- Never `git push --force` to a shared branch, never rewrite main, never delete branches or repos, never merge a
  PR, change repo settings or make a repo public unless the user asked for exactly that.
- Don't commit secrets, .env files, keys, model files or large binaries. Check `git diff --cached --stat` before committing.
- If a push is refused (403), the token probably lacks Contents write for that repo: say so instead of retrying.
