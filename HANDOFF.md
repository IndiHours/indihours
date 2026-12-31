# IndiHours: Handoff

These notes are for whoever changes the app next. For setup and day-to-day use, see README.md.

## What it is

It's a single-user Flask app backed by SQLite, shipped as a desktop app. The web app is all in `app.py`: routes, SQL, and the HTML templates (stored in the `TEMPLATES` dict near the bottom and loaded with Jinja's `DictLoader`). `launcher.py` is the desktop entry point. It runs the server in a background thread, opens the browser, and shows a tray icon (pystray) on the main thread, which macOS requires. The server binds to 127.0.0.1 only, on port 5055 or the next free one (`find_port()`). `/__indihours/ping` lets a second launch recognize a running copy, and `/quit` stops it through the `app.config["QUIT"]` hook that the launcher sets.

`python app.py` still runs the app from source with a console and no tray. Flask is the only dependency for that. The desktop app adds pystray and Pillow.

## Where the data lives

The database is `indihours.db` in the folder that `locate_db()` returns. In order:

1. `INDIHOURS_DB` (or the older `TIMETRACKER_DB`), a fixed file. Settings can't change it while it's set.
2. `data_dir` in `settings.json`, the folder chosen on the Settings page.
3. `APP_DIR`, the per-user folder from `default_app_dir()` (`%LOCALAPPDATA%\IndiHours`, `~/Library/Application Support/IndiHours`, or `~/.local/share/indihours`). `INDIHOURS_HOME` overrides it. `settings.json` always lives here.

The app never quietly starts an empty database somewhere else. If the chosen folder is missing, its database file is missing, `settings.json` can't be read, or the database can't be opened or upgraded or is from a newer version, `open_data()` sets `DATA_PROBLEM` and `require_data()` sends every page to Settings. It checks again on each request, so reconnecting the folder and reloading recovers. Changing folders (`settings_data_folder()`) switches to a database already in the new folder, or copies the current one there with SQLite's backup API. It never deletes or overwrites a database file.

## Data model (`indihours.db`)

| Table | Key columns | Notes |
|---|---|---|
| `clients` | `name` (unique), `active`, `billing_name`, `billing_email`, `billing_address`, `tax_rate` | `tax_rate` is NULL to use the one in `business`, or 0 for no tax: see `starting_tax()`. `active = 0` means archived. Billing details are copied onto invoices when they're sent |
| `projects` | `client_id`, `name`, `default_rate`, `default_billable`, `active` | Name is unique within a client |
| `tasks` | `project_id`, `name`, `rate`, `billable`, `active` | Optional level below a project. Name is unique within a project. A NULL `rate` or `billable` means the project's: see `time_defaults()` |
| `entries` | `project_id`, `task_id`, `entry_date` (YYYY-MM-DD), `minutes` (int > 0), `rate`, `notes`, `started_at`, `ended_at`, `billable`, `invoiced_on`, `invoice_id`, `break_minutes` | Rate and billable are copied in when the entry is created. `invoiced_on` is the invoice date, or NULL if not invoiced. `invoice_id` is NULL for entries marked by hand. On a draft, `invoice_id` is set and `invoiced_on` is still NULL. `started_at`/`ended_at` are local ISO times (seconds from the timer, minutes when typed), or NULL for duration-only and older entries. `break_minutes` is already left out of `minutes` |
| `timer` | `project_id`, `task_id`, `started_at` (local ISO time), `notes`, `paused_at`, `break_seconds` | Holds at most one row (`id = 1`). `paused_at` is NULL while running. `break_seconds` totals the finished breaks |
| `invoices` | `client_id`, `number` (unique, ignoring case), `invoice_date`, `due_date`, `paid_on`, `note`, `tax_label`, `tax_rate` (percent), `show_entries`, `tax_expenses`, `from_*`, `to_*`, `draft` | `draft` is 1 until it's marked as sent. `from_*` and `to_*` are copies of the business and client details from then, and unused on a draft. `paid_on` is NULL if unpaid |
| `invoice_lines` | `invoice_id`, `project`, `task`, `entry_date`, `minutes`, `rate`, `notes`, `description` | One row per entry, copied when the invoice is sent. `time_items()` groups them by project, task and rate unless `show_entries` is 1. Rows printed as one line share a `description`: the first that isn't blank. `notes` are never printed, only shown while describing the work |
| `products` | `client_id`, `project_id`, `task_id`, `product_date`, `name`, `description`, `quantity`, `rate`, `amount_cents`, `invoiced_on`, `invoice_id` | Work sold at a price. Always billable. The project and task are optional, and always match the client |
| `invoice_products` | `invoice_id`, `project`, `task`, `product_date`, `name`, `description`, `quantity`, `rate`, `amount_cents` | One row per product, copied when the invoice is sent |
| `expenses` | `client_id`, `project_id`, `expense_date`, `description`, `amount_cents` (int > 0), `billable`, `invoiced_on`, `invoice_id`, `category_id` | No client means a general cost, which is never billable. With a project, `client_id` is always the project's client: `project_edit()` moves both together |
| `expense_categories` | `name` (unique, ignoring case), `active` | The user's own list, which starts empty. Archived like clients. Not copied onto invoices |
| `invoice_expenses` | `invoice_id`, `project`, `expense_date`, `description`, `amount_cents` | One row per expense, copied when the invoice is sent |
| `draft_descriptions` | `entry_id`, `show_entries`, `description` | Descriptions written for time on a draft, kept separately for each line layout. With no row, a listed entry shows its notes and a grouped line is blank |
| `business` | `name`, `address`, `email`, `due_days`, `tax_label`, `tax_rate`, `tax_expenses` | The user's own details, set on Settings. At most one row (`id = 1`) |
| `payment_options` | `name`, `details`, `link` | Ways to pay the user, set on Settings. `parse_link()` allows only http and https links |
| `invoice_payments` | `invoice_id`, `name`, `details`, `link` | One row per way to pay on an invoice, copied from `payment_options`. Can be changed while it's a draft. On drafts, `save_payment_option()` and `payment_delete()` keep it in step with Settings. `name` is blank on invoices from before version 8 |

**Database versions.** `SCHEMA_VERSION` in `app.py` is the layout's number, stored in the file as SQLite's `user_version`. Version 0 is anything from before the number was used. `init_db()` creates a new database, upgrades an older one, and refuses a newer one without changing it (`NewerDatabase`, shown on Settings). `require_data()` compares the number on every request, because a sync service can replace the file while IndiHours is open.

To change the layout:

1. Edit `SCHEMA` and raise `SCHEMA_VERSION` by one.
2. Add new columns to `ADDED_COLUMNS`, and any other upgrade step to `init_db()`, before `create_tables()`. Skip it if it's already done, because the number is set last and a failed upgrade runs again from the start.
3. Add a test in `tests/test_migration.py` that upgrades a database with the old layout.

Before any upgrade, `init_db()` saves a backup such as `indihours.db.before-v10.bak`. Backup names must not end in `.db`, or `conflict_copies()` reports them as sync conflicts. Version 1 renamed firms to clients (`rename_firms_to_clients()`). Version 2 added billable time and the invoiced lock. Version 3 added invoices. Version 4 added expenses. Version 5 added expense categories. Version 6 added breaks. Version 7 added tasks, products, and invoice descriptions. `add_invoice_descriptions()` copies the notes on older invoices that list every entry into their descriptions, so they still look as they were sent. Version 8 replaced the single block of text for how to pay with a list: `move_payment_details()` turns the old text into the first item, on Settings and on each invoice. It runs inside `create_tables()`, because it needs the new tables. Version 9 added drafts. Every older invoice counts as sent. Version 10 added the default tax and each client's own rate.

## Decisions to preserve

- **Rates and billable settings are snapshots.** Each entry stores its own. Changing a project's or task's settings must never rewrite past entries.
- **Amounts for time are calculated, never stored.** (Expenses are typed in, and stored in whole cents. So are products, whose amount is worked out once, in `product_from_form()`.) Amount = `minutes * rate / 60`, or zero if the entry isn't billable. Use the `AMOUNT` SQL expression everywhere. A non-billable entry keeps its rate, so switching it back restores the amount. Sums are taken before rounding, and rounding to cents happens only for display and CSV output. Invoices are the exception: see below.
- **Records are archived, not deleted.** Clients, projects and tasks that have been used can't be deleted. Archived items drop out of the pickers but still show up in reports.
- **Invoiced entries, expenses and products are locked.** All three follow the same rules, and `STATUSES`, `BILLABLE` and `mark_invoiced()` serve them all. An entry with `invoiced_on` set can't be edited or deleted, and its project can't move to another client, until it's marked as not invoiced, or its invoice is turned back into a draft or deleted. The hand-marking buttons never touch anything with an `invoice_id`. The routes enforce this, not just the page. Any new route that changes entries must too. Only billable entries can be marked.
- **A task belongs to its project.** `chosen_task()` refuses a task from another project, and `parse_target()` works out the client and project from the task, so the three can't disagree. The script in `base.html` that narrows the Task picker is only a convenience.
- **Work on a draft isn't invoiced yet.** It can be edited, and counts as not invoiced in reports, but `check_draft()` keeps it billable to the same client, and it can't be deleted or put on another invoice (`AVAILABLE`). A draft stores no copies: `get_invoice()` and `invoice_copies()` read the current details, so nothing has to be kept in step.
- **Default tax only fills in the form.** `starting_tax()` sets what a new invoice's tax boxes start with. Changing the default or a client's rate must never change an invoice that's already started, even a draft, because its total would move without anyone noticing.
- **A sent invoice doesn't change.** `invoice_send()` makes the copies in one transaction, and `invoice_unsend()` removes them again. Print a sent invoice only from `invoices`, `invoice_payments` and the tables in `INVOICE_COPIES`, never from the working tables. Nothing on it can be edited: every route that changes an invoice starts with `get_draft()`. Only `paid_on` changes after it's sent. A draft with a stored `to_name` was sent before, so it keeps its dates. `add_items()` cancels the whole change if anything ticked can't be invoiced.
- **Invoices add up on paper.** `invoice_sums()` rounds each printed line to the cent (half up, with `Decimal`) and adds the rounded lines. That's why the line layout is fixed once it's sent: switching it could change the total. Reports can differ by a cent or two.
- **Notes stay off invoices.** They're for the user, who sums them up in the description. If every entry is listed, each description starts as that entry's notes.
- **Expenses and products stay out of the time reports.** They have their own sections and CSVs, so hours, rates and time totals never include them.
- **Report dates are work dates.** Payments received is the one exception, and has its own tab: `payments_received()` goes by `paid_on`. The invoice status filter (`REPORT_STATUSES`) narrows what's shown but never switches to payment dates. Items marked as invoiced by hand have no paid status, so they're listed separately.
- **What was typed isn't lost.** A form marked `data-keep` is refilled by a script in `base.html` if the server refuses it. The category routes answer with JSON (`category_reply()`) so that editing categories never reloads a half-finished expense.
- **Start/end times drive the duration.** In `entry_from_form()`, when both times are given, `minutes` is calculated from them less `break_minutes`, and `entry_date` is the start date. If an edit resubmits the stored start, end and break unchanged (compared to the minute), the stored values and `minutes` are kept, so editing a timer entry's notes doesn't shift its duration by a rounding minute. The JavaScript in `base.html` mirrors this calculation for display only.
- **Timer rules.** One timer at a time. On stop, the time is rounded to the nearest minute (minimum 1) and logged on the date the timer started, at the current rate and billable setting of its task or project. `timer_seconds()` leaves out breaks. Stopping while paused ends the entry at `paused_at`.
- **Colors and accessibility.** All colors are variables at the top of the `<style>` block in `base.html`, with a light set and a dark set that follows the computer's setting. The dark set applies to screens only and `.sheet` keeps the light set, so invoices and printouts stay white. Aim for WCAG 2.2 AA: check contrast in both sets, give every field a label (`tests/test_today.py` checks this), and put wide tables in a `.scroll` box. After every change, the page must start at its message, so keyboard and screen reader users aren't sent back to the top: a script in `base.html` moves the focus there. The page's title also begins with the message, because Narrator reads the title first and skips the focus. The script puts the title back after 15 seconds and before printing, since browsers name PDFs after it. If a route has no message to show, use `flash("element-id", "start")` to start at that element instead, and put the words for the title in the `news` block, as the timer does.
- **Local time only.** No time zones are handled. Dates and timestamps are naive local values.
- **Safe to sync between two computers.** The data folder may be in a sync service such as OneDrive and used from one computer at a time. Keep SQLite's default rollback journal (don't switch to WAL, whose extra files sync badly), and keep opening a new connection per request and closing every connection explicitly (`with conn` only commits), so the file isn't held open. `conflict_copies()` finds sync conflict copies and the base template shows a banner when any exist.
- **Other websites can't use IndiHours.** Any page open in the browser can send requests to 127.0.0.1, so `block_other_websites()` runs before every request. Keep all three of its checks:
  - **Host name:** only `127.0.0.1` and `localhost` are answered, which defeats DNS rebinding (an attacker's domain pointed at this computer, which could otherwise read data).
  - **Changes from other sites:** a POST is refused when `Sec-Fetch-Site`, `Origin` or `Referer` shows it came from another site. Requests with none of these headers, from curl, the launcher or the smoke test, are allowed.
  - **Framing:** `security_headers()` stops the app being framed, which defeats clickjacking.

  Every request that changes data must be a POST. GETs aren't checked, because browsers don't let other sites read the response. The secret key is random for each launch, so it's never the same for everyone who downloads the code.
- **IndiHours only contacts itself.** `tests/test_only_itself.py` runs the real app and fails if it contacts anything else, looks up a network name (which can make a Mac ask for permission) or starts another program. Use `ask_running_copy()` to reach a running copy, because it skips proxies. The packaged app leaves out `ssl` and other unused parts, listed in `UNUSED` in `indihours.spec`. Take a part off that list if something new needs it.
- **People are told about their data, not asked to agree.** The GPL already disclaims warranty and liability, says nobody has to accept it to run the program, and doesn't allow extra restrictions. So there's no terms page. Today shows `about_data()` until "Got it" is clicked (`welcomed` in `settings.json`, so once per computer), and Settings keeps it under About. If you change what it says, change the homepage's "Is my data secure?" too.
- **Windows-safe date formatting.** Avoid `%-d` in `strftime`; use `fmt_date()` instead.

## Where to change things

| To change | Look at |
|---|---|
| Report grouping or columns | `report_rows()`, `group_by_client()`, `expense_report()`, `product_report()`, and the `reports.html` template |
| CSV layout | `reports_csv()` |
| Report filters | `REPORT_STATUSES`, `report_filter()` |
| How an invoice looks | The `invoice.html` template, and `.sheet` and `@media print` in `base.html` |
| Invoice totals or numbering | `invoice_sums()`, `next_invoice_number()` |
| Accepted time formats (90, 1:30, 1.5h) | `parse_minutes()` |
| Timer rounding | `timer_stop()` |
| Styling | The `<style>` block in the `base.html` template |
| Default data folder | `default_app_dir()` |
| Tray menu, log file, startup | `launcher.py` |
| Installer options and shortcuts | `packaging/windows/IndiHours.iss`, and `info_plist` in `packaging/indihours.spec` for the Mac |
| Port or database location | `INDIHOURS_PORT` (the first port tried), `INDIHOURS_DB` and `INDIHOURS_HOME` environment variables |

## Building and releasing

`packaging/` holds the build: `indihours.spec` (PyInstaller), `windows/IndiHours.iss` (Inno Setup), `mac/make_dmg.sh`, `make_icon.py` (draws the icon from `launcher.icon_image()`, with a simpler version at 32 pixels and below) and `smoke_test.py` (starts a built app, checks every page, and quits it). The version is the `__version__` line in `app.py`.

To build on Windows from the repo root:

```
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-build.txt -r requirements-dev.txt
.venv\Scripts\python packaging\make_icon.py
.venv\Scripts\python -m PyInstaller --noconfirm --clean packaging\indihours.spec
.venv\Scripts\python packaging\smoke_test.py dist\IndiHours\IndiHours.exe
```

The installer step needs Inno Setup (`iscc /DAppVersion=<version> packaging\windows\IndiHours.iss`). Then check it with `python packaging\windows\installer_test.py dist\IndiHours-<version>-windows-setup.exe`. That installs, updates and uninstalls IndiHours while it's running, with throwaway data. It refuses to run if IndiHours is already installed. The Mac app has to be built on a Mac. GitHub Actions does both (`.github/workflows/build.yml`).

**To release a version:**

1. Change `__version__` in `app.py`, merge to `main`.
2. Tag the merge and push the tag: `git tag v0.2.0` and `git push origin v0.2.0`. The workflow fails if the tag and `__version__` differ.
3. The workflow builds and smoke-tests the Windows installer and creates a **draft** release with it attached. Install it to check it, edit the notes, then click **Publish**.

**Releasing the Mac version.** Version 0.1.0 is for Windows only, because the Mac app is still being tested. To add it: in `build.yml`, build Mac for tags too and require the `.dmg` in the `release` job. Put the Mac button and steps back in `site/index.html` and the test in `tests/test_site.py` (all four are in the git history from before v0.1.0), and take "coming soon" out of `README.md`.

**GitHub Actions minutes.** On a private repo, Windows minutes count about 2× and Mac minutes about 10× against the free allowance. The workflows are set up to spend as little as possible:

- `tests.yml` runs the unit tests on Linux for each pull request and push to `main`, and skips changes that only touch Markdown files.
- `build.yml` builds Windows only for pull requests. Mac is built only from **Run workflow** with "Also build the Mac app" ticked.
- Newer pushes to a pull request cancel older runs.
- Every job has a time limit.
- pip downloads are cached.
- Pull-request build files are kept for 7 days.

Push when a piece of work is ready rather than after every commit, and add `[skip ci]` to the commit message for a push that doesn't need a run. Once the repo is public, standard runners are free.

**Closing a running copy.** Windows can't replace or delete the files of a running program. While it runs, the packaged app holds a mutex named `IndiHoursRunning`. If the installer or uninstaller finds it, `StopIndiHours()` in `IndiHours.iss` runs `IndiHours.exe --quit`, which posts to `/quit`, then waits for the mutex to be released. Keep the mutex name the same in `launcher.py` and `IndiHours.iss`.

**License.** IndiHours is GPL-3.0 (`LICENSE`), and `indihours.spec` puts a copy in the built app. `third_party.py` adds `THIRD-PARTY-LICENSES.txt`, with the license of every package the build packs, and stops the build if one is missing. Python's own is in `packaging/licenses/`: replace it when you move to a new Python version. Check that the license of anything new in `requirements.txt` is compatible with the GPL.

Keep the installer's `AppId` the same forever, or updates will install beside the old version instead of replacing it. Neither installer is code-signed yet, so users see the warnings described in README.md. Only Apple Silicon Macs are built for now.

## Homepage

`site/` is the homepage: one HTML file and its pictures, with no scripts and nothing loaded from other websites. Its links to pictures are relative, so the folder works at any address. To publish it, go to the Actions tab, choose **Publish homepage**, and click **Run workflow** (`.github/workflows/homepage.yml`). It publishes what's on `main` to GitHub Pages, and stops if a download button doesn't work, so publish the release first. The download buttons name a version, so change them in `site/index.html` whenever you change `__version__` (`tests/test_site.py` checks this). The screenshots use made-up clients. Never use real data in them.

**Feedback** goes to a Tally form. Its address is on the homepage, in Settings > About, and in README.md and SECURITY.md, so change it in all four (`tests/test_site.py` checks they match).

## Testing

Install the dev requirements once with `pip install -r requirements-dev.txt`, then run `python -m pytest` from the repo root.

After cloning, turn on the pre-push hook once with `git config core.hooksPath .githooks`. It runs the tests before every push and stops the push if any fail. `git push --no-verify` skips it in an emergency.

The tests in `tests/` cover the rules listed under "Decisions to preserve." `tests/conftest.py` points `INDIHOURS_DB` and `INDIHOURS_HOME` at throwaway locations before importing `app.py`, because they're read during the import. The import itself doesn't open the database; `launcher.py` and `python app.py` call `open_data()` once they know no other copy is running. Each test then gets its own empty database, and the `home` fixture stands in for an installed copy's per-user folder. Use the test client without a `with` block: that form keeps the last request's connection open, which locks the file on Windows. The tests drive the routes through Flask's test client, so real data is never touched. When you change one of the rules above, update its test in the same commit.
