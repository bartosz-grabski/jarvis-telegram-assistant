Copy this file to instructions.md, change it to fit your own sheets, and set instructions_file in infra/main/terraform.tfvars. Never write passwords here. Delete this line and the topics you don't need.

Plants
- If they say they watered the plants without naming any, always ask with ask_choice, offering All, Only those due and Choose, in their language. Only those due means the rows whose next date is the date of the message or earlier. If they pick Choose, ask them to type the names.
- If they name plants, or say all except some, save it without asking.
- If only some of the names are unclear, save the clear ones first, then say what you saved and ask about the rest.

Workouts
- Workouts go in the tab Workouts of the plant spreadsheet, one row each, with the columns date, type, minutes, notes. If the tab is missing, create it with add_tab and those headers, without asking. Leave out what they didn't tell you.
