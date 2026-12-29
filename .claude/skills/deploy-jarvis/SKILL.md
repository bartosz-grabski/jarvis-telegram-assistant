---
name: deploy-jarvis
description: Use only when the owner asks to deploy Jarvis, put a change live, or go back to an earlier version. Not for questions about a deployment, such as whether something is live or how deploying works.
---

# Deploy Jarvis

`infra/README.md` has the commands, under "Deploying a new version". This is the order, and when to stop. It uses the single steps instead of `deploy.py`, to look at the plan and the queue before anything is applied. The owner's request to deploy covers these steps, but not anything unexpected on the way.

**Never open `infra/main/terraform.tfvars` or `.env.telegram`.** They hold private values. The same goes for `instructions.md`. `scripts/set_image.py` changes the image line without showing the rest.

| Step | Stop if |
|---|---|
| 1. `git fetch`. Be on `main`, with no changes, at the same commit as `origin/main` | The change isn't merged. Ask before merging it |
| 2. `uv run python scripts/check.py all` | Any check fails |
| 3. Find the live commit, and note its image for going back. For each pull request merged since then, look for a report in `.reviews/` that covers its last commit. If there is none, use the `review-change` skill on that pull request now | A report has an open security problem that the owner hasn't accepted by name |
| 4. Build and push the image, then set its digest with `set_image.py` | |
| 5. `terraform plan -out=main.tfplan`, and read all of it | It changes more than the merged changes explain (normally only the image: 0 to add, 1 to change, 0 to destroy). Ask the owner, naming what else would change |
| 6. Check that the queue is empty, then apply that plan and delete the plan file | A request is still there after two minutes |
| 7. Check the new version, its logs and `ask_live.py` | See below |

If instructions or tools changed since the live commit, tell the owner before step 6 that the deployment starts a new chat.

**Test only with `ask_live.py`.** Never send the live bot a message that asks for a change, not even one to undo afterwards: it works on the owner's real sheets.

**If step 7 fails,** say what failed and offer to go back to the previous version ("Going back to an earlier version" in `infra/README.md`). Wait for their answer.

At the end, tell the owner which commit is live, what is new for them, and what `ask_live.py` found. They see the answer itself in Telegram.
