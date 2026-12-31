# Infrastructure

| Folder | Holds |
|---|---|
| `bootstrap/` | The Google project, its Terraform state bucket, the bot's service account and the empty `drive-user-token` secret |
| `main/` | Everything else: Cloud Run, the task queue, the every-minute job, Firestore, secrets, permissions, alerts and the budget |

Always review `terraform plan` before `terraform apply`. Secret values never go into Terraform or git.

The [main README](../README.md) has the setup from start to finish, and `scripts/deploy.py` does the usual deployment. This file has the single steps, and what you rarely need. Write your own `PROJECT_ID` and `REGION` in the commands.

## Deploying step by step

`deploy.py` does the same as these steps, except for step 4. Run them from the repository root, after steps 1 to 5 of the setup in the main README.

1. Add your Telegram ID to `main/terraform.tfvars`:

        uv run python scripts/push_secrets.py --owner-id-only

2. Create everything except the running service. The bucket was made by `bootstrap/`:

        terraform -chdir=infra/main init -reconfigure -backend-config="bucket=PROJECT_ID-tfstate"
        terraform -chdir=infra/main plan -out=main.tfplan
        terraform -chdir=infra/main apply main.tfplan

   Newly enabled Google services can take a few minutes to work. If the apply says one is not enabled, wait, then plan and apply again.

3. Save the secret values. This is safe to repeat, and prints no values:

        uv run python scripts/push_secrets.py

4. Run every check, including the tests of the production store. This needs Docker, but no account. Continue only if all of them pass:

        uv run python scripts/check.py all

5. Commit, so that the image's tag names the code in it. Then build and push the image:

        gcloud auth configure-docker REGION-docker.pkg.dev
        IMAGE="$(terraform -chdir=infra/main output -raw image_name):$(git rev-parse --short HEAD)"
        docker buildx build --pull --platform linux/amd64 --provenance=false --push -t "$IMAGE" .
        docker buildx imagetools inspect "$IMAGE"

6. Set the image to the image name followed by `@` and the digest shown. This adds or replaces the `image` line in `main/terraform.tfvars`:

        uv run python scripts/set_image.py "NAME@sha256:DIGEST"

   Plan and apply as in step 2. Keep the line there: without it, Terraform removes the service.
7. Connect Telegram, then check it:

        uv run python scripts/set_webhook.py
        uv run python scripts/set_webhook.py --info

## Deploying a new version

Repeat steps 4 to 6. `set_image.py` keeps the previous image as a comment. Before the apply, check that no request is waiting or running, because the queue lists both:

    gcloud tasks list --queue=runs --location=REGION --project=PROJECT_ID

Afterwards, check that the new version runs, and look for problems in its logs:

    gcloud run services describe jarvis-bot --region=REGION --project=PROJECT_ID --format='value(status.latestCreatedRevisionName,status.latestReadyRevisionName)'
    gcloud logging read 'resource.labels.service_name="jarvis-bot" AND severity>=WARNING' --project=PROJECT_ID --freshness=15m --limit=20 --format='value(timestamp,severity,jsonPayload.message)'

Then ask it one question that only reads. The answer arrives in Telegram, and the script checks that no sheet and no event in the calendars of `calendar_ids` changed. If you edit one yourself in the meantime, it says so too:

    uv run python scripts/ask_live.py
    uv run python scripts/ask_live.py --question "What's my schedule for today?"

To see which commit is live, find the tag of its image:

    IMAGE="$(gcloud run services describe jarvis-bot --region=REGION --project=PROJECT_ID --format='value(spec.template.spec.containers[0].image)')"
    gcloud artifacts docker images list "${IMAGE%@*}" --include-tags --filter="version=${IMAGE#*@}" --format='value(tags)'

## Turning on the calendar in an existing deployment

[Features](../docs/features.md#google-calendar) has the steps: share the calendar with the bot's address, set `calendar_ids` in `main/terraform.tfvars`, and deploy. `bootstrap/` doesn't need to be applied again. The first plan with a version that has the calendar also switches on the service `calendar-json.googleapis.com` and gives Cloud Run the calendar IDs and the bot's address.

## If Terraform says that the state is locked

A deployment is running somewhere, or one was cut off, for example when the computer lost power. If you are sure that none is running, use the ID from the message:

    terraform -chdir=infra/main force-unlock LOCK_ID

## Going back to an earlier version

**First delete all event reminders if the earlier version doesn't have them.** It can't read them, and while there is one, no reminder and no sheet check is sent.

- Ask Jarvis "Cancel all reminders about calendar events", then "Which reminders do I have?" to check. Those that were already sent stay in the list until the event starts, and must go too. Don't tap **Snooze** on an old one afterwards, because that makes a new one.
- If Jarvis doesn't answer any more, open Firestore in the Google Cloud console, and delete the documents in the collection `schedules` whose `kind` is `event_reminder`.

If you forgot, reminders start again within minutes after you delete them there.

1. Find the earlier image. This lists the versions that were deployed, newest first. The `# previous:` lines in `main/terraform.tfvars` can also name images that never ran.

        gcloud run revisions list --service=jarvis-bot --region=REGION --project=PROJECT_ID --limit=5 --format='table(metadata.name,metadata.creationTimestamp,status.conditions[0].status,spec.containers[0].image)'

2. Set it with `scripts/set_image.py`. Don't remove the `image` line, because that removes the service.
3. Plan and apply as in step 2 of the deployment. The plan should change only the image.

This changes the code, not the stored data.

## Changing secrets

Cloud Run reads secrets when an instance starts, so a changed secret needs a new revision:

    gcloud run services update jarvis-bot --project=PROJECT_ID --region=REGION --update-labels=restarted="$(date +%s)"

After changing `webhook-secret`, also run `set_webhook.py` again.

## Letting the bot create sheets

The bot's own account can't own files, so it creates them with the owner's sign-in. With that sign-in it can only create files, and edit the files it created.

1. In the Google Cloud console, create an OAuth client of the type Desktop app with only the `drive.file` scope. Save its file as `credentials-oauth.json` in the repository root, where git ignores it.
2. Publish the consent screen. Sign-ins for an app that is still in testing expire after 7 days.
3. Sign in and store the result:

        uv run python scripts/authorize_drive.py

4. Check that the bot can read and edit a file made this way. It leaves one test sheet in the folder:

        uv run python scripts/drive_access_test.py --folder FOLDER_ID

   If Google refuses because the folder was made by hand, `--create-folder "Jarvis"` makes and shares one that works. Move your sheets there and change `folder_id`.

5. Set `file_creation_enabled = true` in `main/terraform.tfvars`, then deploy. Not before step 3, because the service can't start with an empty secret.

If the bot says the sign-in must be renewed, repeat step 3 and restart it as shown under "Changing secrets".

## Changing limits

Set `limits` in `main/terraform.tfvars`, then deploy. [Settings](../docs/settings.md#limits) lists every limit and its default.

## Keeping bootstrap's state in the bucket

The state of `bootstrap/` stays on your computer, because that module creates the bucket. To keep it in the bucket too, for example to work from two computers, make `bootstrap/backend_override.tf`, which git ignores:

    terraform {
      backend "gcs" {
        bucket = "PROJECT_ID-tfstate"
        prefix = "bootstrap"
      }
    }

Then move the state, and check that nothing would change:

    terraform -chdir=infra/bootstrap init -migrate-state
    terraform -chdir=infra/bootstrap plan
