# Questions for a review

When goals conflict: security, then robustness, cost, size. The places show where each rule lives now. If one has moved, look for it.

## Security

1. Can anyone but the owner cause any effect? Can `/run` or `/tick` be called without Google's signed token? (`create_app` and its `from_google` in `app.py`)
2. Can any path reach a Drive file without the check that it is in the shared folder? (`Folder.require` in `drive.py`. Sheets go through `Sheets._open`.)
3. Does any edit skip reading the cells again, the edit record, undo, or approval where a formula is involved? (`Sheets._edit` and `_write` in `sheets.py`)
4. Can text from a file, a file name or a tool result act as an instruction, or end the block that marks it as data? (`_quoted` and `user_turn` in `prompt.py`, `READER_PROMPT` in `reader.py`)
5. Could a key, a message, cell values or file contents end up in a log, an error, a reply, an address or git? An exception's own text counts, because it can quote them. (`logs.py`, `Registry.call` in `tools.py`)
6. Does the bot's account or a sign-in get a new permission? Is there a narrower one? (`infra/main/permissions.tf`)

## Robustness

7. What does the owner see when Google, Telegram, Claude or Firestore fails or is slow, at each new call?
8. If the service dies halfway, or a task or `/tick` runs twice, is anything done twice, lost or reported wrongly? (`claim_*` and `lease_*` in `store.py`, `Sheets.reconcile`)
9. Does each new wait, loop and retry have a limit that fits within the run's time? (`Limits` in `config.py`: 15 s for a Google call, 180 s for a run) Is each object used in the event loop that it was made in? (`serve` in `main.py`)
10. Would the new tests fail if the change were broken?

11. Is every sentence in `src/assistant/help.md` that this change touches still true, and is anything new missing there? Jarvis answers questions about itself from it.

## Cost

12. Does it add Claude calls or rounds, or make the instructions, tools or stored messages longer? (`run_agent` in `agent.py`)
13. Does it change what comes early in a request, which stops caching, or start a new chat? (`prompt_version` in `prompt.py`)
14. Does it add a Google service, storage that only grows, or something billed while nobody uses Jarvis? (`infra/main/`, above all `service.tf`: CPU only during requests, no minimum instances)

## Size

15. Is there anything that the change doesn't need, or that already exists in the code?
16. Does it put anything in the code that fits only one owner, such as a name, a place, a project or a rule about one sheet?
17. Could it be clearly smaller without losing an answer to the questions above?
