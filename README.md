# IndiHours

IndiHours is a small local web app for logging work time, products and expenses by client, project and task, with invoices and reports by month, year, or custom date range. It runs only on your computer and isn't reachable from other machines. Your data stays on your computer, or in a folder you choose.

## Installing

Download the latest version from the [Releases page](https://github.com/IndiHours/indihours/releases).

**Windows:** run `IndiHours-<version>-windows-setup.exe`. It installs for your account only and doesn't need admin rights. The installer isn't signed yet, so Windows may show **Windows protected your PC**. Click **More info**, then **Run anyway**.

**Mac (Apple Silicon):** coming soon. The Mac version is still being tested, so it isn't on the Releases page yet. Once it is, open `IndiHours-<version>-mac.dmg` and drag **IndiHours** onto **Applications**. The app isn't signed by Apple yet, so the first time you open it macOS says it can't verify the app. Click **Done**, open **System Settings → Privacy & Security**, scroll down, click **Open Anyway** next to IndiHours, and confirm. After that it opens normally.

To update, install the new version over the old one. On Windows, the installer and uninstaller close IndiHours first if it's running. On a Mac, quit it yourself before replacing it. Your data isn't stored with the app, so updating or uninstalling never touches it.

## Running it

Start IndiHours from the Start Menu or Applications. It opens in your browser, and an IndiHours icon appears in the system tray (Windows, near the clock) or the menu bar (Mac). Click the icon for **Open IndiHours** and **Quit IndiHours**. The power button at the top right of every page also quits IndiHours. Closing the browser tab leaves it running. Starting IndiHours while it's already running just opens the page again.

IndiHours normally uses http://127.0.0.1:5055. If another program is using that port, it picks the next free one. Open it at `127.0.0.1` or `localhost`. Other addresses, such as your computer's network name, are refused. IndiHours also ignores changes sent by other websites open in your browser.

### Running from source

Install Python 3.11 or later, then in a terminal in this folder:

```
pip install -r requirements.txt
python launcher.py
```

That runs the desktop version with its tray icon. `python app.py` runs it in the terminal instead: press Ctrl+C or use the power button on any page to stop it. On Windows, double-clicking **Start IndiHours.bat** does the same as `python app.py` and opens the browser.

## Where your data is saved

All of your data is in one file, `indihours.db`. IndiHours also keeps `settings.json` and a log file, `indihours.log`, in its folder. If you report a problem, the log helps. The first run creates it in a folder for your user account, outside the app's own folder, so installing a new version never touches it:

- Windows: `%LOCALAPPDATA%\IndiHours`
- Mac: `~/Library/Application Support/IndiHours`
- Linux: `~/.local/share/indihours`

The **Settings** page shows exactly where the file is. You can choose a different folder there by pasting its full path. If that folder already has an IndiHours database, the app switches to it. If not, the app copies your data there. Either way, the old file is left where it was, so nothing is lost.

If the folder you chose goes missing, for example an unplugged drive or a sync service that isn't signed in, IndiHours won't start a new, empty database in its place. Every page sends you to Settings with a warning instead. Reconnect the folder and reload the page, or choose another folder.

## Using it on two computers (laptop and desktop)

Choose a folder that a sync service such as OneDrive, Dropbox, or iCloud Drive keeps on both computers:

1. On the computer that has your data, open **Settings**, paste the path of a folder inside the synced folder (for example `C:\Users\you\OneDrive\IndiHours`), and click **Use this folder**. Your data is copied there.
2. Wait for the sync to finish. On the other computer, install IndiHours, open **Settings**, and choose the same folder. The app finds the database already there and switches to it.

On Windows, right-click the folder in File Explorer and choose **Always keep on this device**, so the database is never a cloud-only placeholder.

**Rules that keep the data safe:**

- Install the same version of IndiHours on both computers. Once a newer version has updated the database, an older one won't open it and asks you to install the latest version.
- Use one computer at a time. Before switching, close the app and check that the sync service shows the folder as up to date. When you start on the other computer, check the same thing before entering time.
- A running timer travels with the database. You can start it on one computer and stop it on the other once the folder has synced.
- If changes are made on both computers before they sync, the sync service keeps both versions by creating a second file such as `indihours-LAPTOP.db`. The app then shows a red **Sync conflict** banner on every page. The entries in that copy aren't in your main data. Re-enter whatever is missing, then delete or move the copy to clear the banner. To look at what the copy contains, quit IndiHours and, from a terminal in a copy of the source code, run `set INDIHOURS_DB=C:\full\path\to\indihours-LAPTOP.db` and then `python app.py`. Use the copy's real path.

## Using it

- **Clients & projects:** Add a client, with a billing address and email for invoices if you like. Then add its projects, each with a default hourly rate and whether its time is billable. You can archive a client or project you've stopped using. That hides it from the pickers but keeps its history in reports. Anything with logged time, products or expenses can be archived but not deleted.
- **Tasks (optional):** To split a project into tasks or deliverables, click **Edit** on the project and add them under **Tasks**. A Task picker then appears wherever you log time to that project. A task uses the project's rate and billable setting unless you give it its own. For a fixed-price task, set **Billable** to No: its hours are tracked but never charged.
- **Today:** Start, pause and stop the timer, or add time manually. If you're new, a short checklist shows what to set up, until you log your first time. To add time manually, fill in the start date, start time, end date and end time, and the time worked is calculated for you, less any break you enter. Or leave both times blank and type the time worked as `90`, `1:30`, or `1.5h`. The end date copies the start date unless you change it, for work that runs past midnight. The Project list shows each project with its client, such as **Acme / Website redesign**, so projects with the same name are easy to tell apart. Choosing a project or task fills in its rate and billable setting, and you can change both for that entry.
- **Timer:** The timer is saved in the database, so it keeps running if you close the browser or restart the app. Choose **Pause** for a break and **Resume** when you're back, as often as you like. A pause also lasts through a restart. Breaks aren't counted in the time worked, and the entry shows their total. If you stop while paused, the entry ends when the break began. Stopping the timer records the start and end times, rounds the time worked to the nearest minute, and logs it on the date it started, with the rate and billable setting of the task or project. Edit the entry afterward to change them.
- **Entries:** Browse by month, client and status, then edit or delete individual entries. Clear the month to see all of them.
- **Products & services:** The second tab on Entries is for work you charge by the piece instead of by the hour. Enter the date, who it's for, the product or service, a description, the quantity and the rate, and the amount is calculated. Rates can have up to four decimal places, such as $0.125 a word. If you also track your hours on the same work, make that time non-billable.
- **Expenses:** Record a cost with its date, amount and description. Choose a client or project if it's for one, and whether to bill it. Choosing a project fills in its own billable setting, which you can change, for example to bill travel on a project whose time is free. Leave it as **General cost** for costs of your own, such as software, which can't be billed. To group expenses, open **Edit categories** on the form and add your own. The expense you're entering is kept. They appear in reports but not on invoices. For US travel, the form links to the GSA's per diem rates. IndiHours doesn't store receipts.
- **Invoices:** Click **New invoice**, choose a client, and untick anything you want to leave out. It starts as a draft you can add to until you send it. See [Invoicing](#invoicing) below.
- **Invoiced in another program:** On either Entries tab or Expenses, tick what you've billed, set the date and click **Mark as invoiced**. That locks them, so they can't be edited or deleted. To change one, mark it as not invoiced first. To find what you still need to bill, choose a client and the status **Not invoiced**.
- **Reports:** Pick a month, year, or date range, and optionally a single client or invoice status: not invoiced (including drafts), on a draft, invoiced but not paid, paid, invoiced elsewhere (marked by hand), or non-billable (never invoiced, including general costs). Dates are always when the work was done, not when it was paid. The CSVs follow the same choices. You get hours and dollar totals by client, project and task. "Avg rate" is the amount divided by billable hours, so it reflects any per-entry overrides. "Not invoiced" is the part of the amount you haven't marked as invoiced. Two CSV downloads are available: a summary (one row per project and task) and an entry-level file for year-end records, which includes start and end times when an entry has them, its invoice number, and minutes of breaks. Products and expenses have their own sections and CSVs, so they never change the hours or average rates.

## Invoicing

1. **Set up once.** In **Settings**, enter your name, address, email, and how many days clients have to pay. Under **Ways to pay you**, add each one, such as a bank transfer, Venmo or Stripe, with a link if it has one. If you charge tax, enter its name and percentage under **Default tax**, and new invoices will start with it. Give each client a billing address on Clients & projects, when you add them or later with **Edit**. **Charge tax** there is the default rate unless you choose **Another rate** and enter it, or **No**.
2. **Start a draft.** On **Invoices**, click **New invoice** and choose a client. All of their billable time, products and expenses that aren't invoiced yet are listed and ticked. Narrow the dates or untick items, check the number, dates and ways to pay, and click **Create draft**. It has one line for each project, task and rate, or you can list every entry. Products and expenses have their own sections. If it would have both billable time and a product for the same task, a warning asks you to check that you aren't charging twice. Tax is optional. It starts with the client's rate or your default, and you can change it for that invoice. It covers time and products, and expenses only if you set **Tax expenses too** to Yes.
3. **Describe the work.** Write a description for each line of time, with your notes on that time alongside. Your notes don't go on the invoice, unless you chose to list every entry: then each description starts as that entry's notes, and you can change it. You can leave descriptions blank, and reword them later with **Edit descriptions** on the draft.
4. **Change the draft as you go.** On **Invoices**, click **Add to a draft invoice**, or open the draft and choose **Add items**. To bill for something you haven't recorded yet, choose **New product or service**. The draft lists everything on it, to edit or remove. If you correct an entry, the draft changes too. **Edit details** changes the number, dates, tax, line layout, note and ways to pay.
5. **Send it.** Click **Mark as sent** and check the number and dates. Then click **Print or save as PDF**, choose **Save as PDF** as the printer (in Safari, it's in the **PDF** menu at the bottom of the print window), and email the file yourself. IndiHours doesn't send email.
6. **Record the payment.** Open the invoice, enter the date and click **Mark as paid**. The Invoices page shows what's outstanding and overdue, with drafts totaled separately. **Payments received**, on Reports, lists paid invoices by the date they were paid, with a CSV.

Nothing on a draft is locked, but to delete an item, make it non-billable or move it to another client, remove it from the draft first. A draft always shows your current name, address and ways to pay, and the client's current details.

Marking an invoice as sent locks its time, products and expenses, so they always match what you sent. The invoice also keeps its own copy of the names, addresses, ways to pay, projects and tasks, so later changes don't alter it. To change anything, click **Back to draft**, which unlocks it, and mark it as sent again when you're done. It keeps its dates unless you change them. A paid invoice must be marked as unpaid first. A project with time, products or expenses on an invoice or draft can't be moved to another client.

Each line on an invoice is rounded to the cent, and the total adds up the rounded lines. Reports round only the final totals, so the two can differ by a cent or two. Reports don't include tax, except **Payments received**.

Changing the default tax or a client's rate affects only invoices you start afterward. To change the tax on a draft, use **Edit details**.

## How rates work

Each entry stores the rate it was logged at. Changing a project's or task's rate affects new entries only, so earlier billing stays the same. The billable setting works the same way.

Non-billable time counts toward your hours, but its amount is $0. The entry keeps its rate, so making it billable again restores the amount.

## Backups

Click **Back up now** in Settings now and then, and at least at year end. It saves a dated copy of everything in a folder you choose, and never deletes old ones. The safest place is off this computer, such as a USB drive or a synced folder. Settings also explains how to use a backup. At year end, keep the entry-level CSV from Reports too.

Your data is yours to look after. We never see it, so we can't recover it for you. The file isn't encrypted, so protect your computer with a password.

If the file is in a sync service such as OneDrive, its version history (right-click the file, then **Version history**) also covers most mistakes.

When a new version changes how the database is organized, IndiHours first saves a copy next to it, with a name such as `indihours.db.before-v10.bak`, then updates the original. You can delete the copy once you've checked that everything is there.

## Options

Set these environment variables before starting the app if you need them:

- `INDIHOURS_DB`: full path to a specific database file. While it's set, the Settings page can't change the folder. Useful for opening a sync conflict copy.
- `INDIHOURS_HOME`: a folder to use instead of the per-user folder above, for settings and the default database location.
- `INDIHOURS_PORT`: a port other than 5055.

The older names `TIMETRACKER_DB` and `TIMETRACKER_PORT` still work.

## Feedback

Found a problem or have an idea? [Send feedback](https://tally.so/r/Z9lYyz). You don't need an account. For a security problem, see [SECURITY.md](SECURITY.md).

## License

Copyright © 2026 Havala Hanson

IndiHours is free software under the [GNU General Public License, version 3](LICENSE). You can use, study, share and change it. If you distribute it, changed or not, you must pass on the same rights and make the source code available. It comes with no warranty.

The installed app also comes with `THIRD-PARTY-LICENSES.txt`, which has the licenses of the software it's built with.
