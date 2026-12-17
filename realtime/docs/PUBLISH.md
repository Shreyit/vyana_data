# First push to GitHub

[README](../README.md) · [Test 2 runbook](TEST-2.md)

Run these commands from the **repository root** `vyana_data/`. The root contains both `crypto_poc/` and `realtime/`. The walkthrough README is in `realtime/README.md`. If you want a direct link on GitHub’s landing page, add this line to the existing root README before staging:

```md
[Open the real-time pipeline README and test walkthrough](realtime/README.md)
```

## 1. Check GitHub authentication

```sh
cd ~/code/vyana_data
gh auth status
```

If GitHub CLI reports that you are signed out, run `gh auth login` and follow its prompts. `gh` uses the signed-in account as the owner when the repository name has no owner prefix.

## 2. Stage and review the project

```sh
git status --short
git add -- .gitignore README.md crypto_poc docs realtime
git diff --cached --stat
git diff --cached --name-only
```

`git add` stages the source and documentation for the first commit, including the three screenshots and two SVGs. `--` separates options from paths. The cached diff lists what the commit will contain.

Local certificates, organization dev keys, simulator profiles and SQLite outboxes, the Parquet lake, DuckDB files, and the deletion audit log should stay local. The screenshots show simulated readings and some browser UI. Review them before publishing, since anyone can view the public repository.

## 3. Commit and push

```sh
git commit -m "Add Vyana realtime pipeline and Test 2 documentation"
gh repo create vyana_data --public --source=. --remote=origin --push
```

`git commit` stores the staged files in local history. `gh repo create` creates the public repository, adds it as `origin`, and pushes the commit. Use `OWNER/vyana_data` if it belongs under a GitHub organization. If the public remote already exists and `origin` points to it, run `git push -u origin main` after committing.

Verify the remote with `gh repo view --web`. Open `realtime/README.md` and check the screenshots and SVGs. The diagrams have readable static labels even when the viewer suppresses animation. [GitHub CLI documentation](https://cli.github.com/manual/gh_repo_create)
