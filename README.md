# GitHub Project → Smartsheet

`github_project_to_smartsheet.py` reads a GitHub Projects (v2) board and creates or updates three Smartsheet sheets:

| Sheet | Contents |
|---|---|
| GitHub Issues | Issues and draft issues on the board, plus every custom project field (Status, Priority, Iteration…) |
| GitHub Pull Requests | Pull requests on the board (state is OPEN / MERGED / CLOSED), plus custom fields |
| GitHub Releases | Releases of every repository that appears on the board |

Re-running updates rows in place, matched on the **Sync Key** column. Changed rows are updated, new items are added, and items that left the board are removed. Don't add rows by hand: the next run deletes any row without a Sync Key.

## 1. Tokens

**GitHub.** Use a classic token with the `read:project` and `repo` scopes, or a fine-grained token with org *Projects: read* and repo *Issues, Pull requests, Contents: read*. If the org uses SSO, authorize the token for **Machnet-Medical-Robotics**.

**Smartsheet.** Go to Account → Personal Settings → API Access → Generate new access token.

Set them for the current PowerShell window only:

```powershell
$env:GITHUB_TOKEN = Read-Host "GitHub token"
```

```powershell
$env:SMARTSHEET_TOKEN = Read-Host "Smartsheet token"
```

## 2. Install and try a dry run

```powershell
python -m pip install requests
```

```powershell
python github_project_to_smartsheet.py --org Machnet-Medical-Robotics --project 9 --dry-run
```

This only reads GitHub and writes CSV files into `out\`. Check them before you touch Smartsheet.

## 3. Write to Smartsheet

Get the destination folder's ID: right-click the folder → Properties. If your Smartsheet is at `app.smartsheet.eu`, add `--region eu`.

**Option A: new sheets only.** Afterwards you build the report and dashboard by hand.

```powershell
python github_project_to_smartsheet.py --org Machnet-Medical-Robotics --project 9 --folder-id <FOLDER_ID>
```

**Option B: reuse your existing set, including the report and dashboard.** Put the existing GitHub Issues/PRs/Releases sheets, the *Open GitHub Issues* report and the *GitHub Engineering Overview* dashboard in one folder; that's the template. The first run copies the template folder, then fills the copied sheets. In the copy, the report and dashboard point at the copied sheets.

```powershell
python github_project_to_smartsheet.py --org Machnet-Medical-Robotics --project 9 --folder-id <DESTINATION_FOLDER_ID> --template-folder-id <TEMPLATE_FOLDER_ID>
```

The script prints the new folder's ID. On later runs, pass `--folder-id <that ID>` **without** `--template-folder-id`. Otherwise it makes another copy.

The Smartsheet API can't create reports or dashboards from scratch. That's why Option B copies existing ones.

## Other options

- `--include-archived` also syncs archived board items.
- `--extra-repo owner/name` pulls releases from a repo that isn't on the board. You can repeat it.
- `--issues-sheet / --prs-sheet / --releases-sheet` change the sheet names, if your template uses different ones.
- `--workspace-id` targets a workspace instead of a folder.

To keep the sheets current, schedule the command with Windows Task Scheduler (daily, for example).
