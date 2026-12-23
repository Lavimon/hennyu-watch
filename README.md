# Hennyu Watch（編入ウォッチ）

Checks the transfer-admission (3年次編入学) pages of fifteen universities, and MEXT's scholarship notices, every 6 hours. It publishes what it finds as a web page on GitHub Pages.

The page shows:

- which universities have posted something for April 2028 entry (令和10年度)
- the application, exam and result dates read from each guideline PDF, and its rules about TOEIC and 国費 students, with page numbers
- when last year's guideline came out, and a warning if this year's is more than two weeks later than that
- MEXT's notice about extending the scholarship (高等専門学校留学生)
- every change since monitoring started: new PDFs, replaced PDFs and edited text
- all PDFs currently on each admissions page
- a warning if a university page can't be read in two checks in a row, or if the checks themselves stop

The dropdown at the top selects which universities are shown. Tick one to see only that one, and tick others to add them. **All universities** shows everything again. Your choice filters the cards, the changes and the PDFs, and is remembered in that browser. The monitor still checks every page.

**English / 日本語** switches the language of the page. The first visit follows the browser's language, and your choice is remembered. Titles and text from the university sites stay in Japanese.

Changes since your last visit in the same browser are marked **New**. An open page updates itself.

| File | Purpose |
|---|---|
| `monitor.py` | The checker |
| `notify.py` | Writes the email about changes |
| `apps-script/Code.gs` | Keeps the mailing list and sends the emails, in your Google account |
| `guidelines.py` | Reads dates and rules from guideline PDFs |
| `page.html` | Design of the web page |
| `targets.json` | Pages, selectors, keywords, timeouts |
| `state.json` | What each page looked like last time, and the list of changes. Created on the first run, committed by GitHub Actions |
| `.github/workflows/check_updates.yml` | The schedule, and publishing |

## 1. Test on your computer

You need Python 3.10 or newer. Open a terminal in this folder.

**Windows (PowerShell)**

```powershell
py -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python monitor.py --dry-run
start _site\index.html
```

**Linux / macOS**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python monitor.py --dry-run
xdg-open _site/index.html   # macOS: open _site/index.html
```

Every target should say `baseline` with a PDF count. `failed` means that page could not be read; the reason is on the same line.

Use `--dry-run` for local checks, so that only GitHub Actions writes `state.json`.

## 2. Publish it with GitHub

1. Create an empty repository on GitHub. On the GitHub Free plan it must be **public**, because Pages for private repositories needs GitHub Pro. Either way, the published page can be opened by anyone who has the link. It contains only information from the university sites, and it asks search engines not to list it.
2. In the repository, open **Settings → Pages**. Under **Build and deployment**, set **Source** to **GitHub Actions**. Do this before the first run.
3. Push this folder, including the hidden `.github` folder:

   ```bash
   git init -b main
   git add .
   git commit -m "Add Hennyu Watch"
   git remote add origin https://github.com/YOUR_NAME/YOUR_REPO.git
   git push -u origin main
   ```

4. Open **Actions → Check admission pages → Run workflow**.
5. When it finishes, your page is at `https://YOUR_NAME.github.io/YOUR_REPO/`. The link is also shown on the finished run. Bookmark it, or add it to your phone's home screen.

No secrets are needed for the page. For emails, see below.

It then runs at 09:00, 15:00, 21:00 and 03:00 Japan time. GitHub often starts scheduled runs late, sometimes by more than an hour.

### See a change appear

Edit `state.json` on GitHub, delete one line inside a `"pdfs"` block (keep the JSON valid: no comma after the last entry), commit, and run the workflow again. That PDF is listed as new.

## 3. Let people subscribe by email (optional)

The page can show a sign-up form. GitHub Pages can't store addresses, so a small script in your Google account does it: [`apps-script/Code.gs`](apps-script/Code.gs). The addresses are in a private Google Sheet, never in this repository. Subscribers confirm by email first, and every email has an unsubscribe link.

1. Create an empty Google Sheet and name it, for example `Hennyu Watch subscribers`. Don't share it.
2. In the sheet, open **Extensions → Apps Script**. Replace everything in `Code.gs` with the file from this folder and save. If your page has another address, change `SITE` at the top.
3. Choose `setup` next to **Run**, and click **Run**. Allow the access it asks for. Google warns that it hasn't verified the app, because you just wrote it: **Advanced → Go to …**. The log then shows `NOTIFY_KEY: …`.
4. On GitHub, open **Settings → Secrets and variables → Actions → New repository secret**. Name it `NOTIFY_KEY` and paste the key.
5. In Apps Script, click **Deploy → New deployment**, choose the type **Web app**, set **Execute as** to **Me** and **Who has access** to **Anyone**, and deploy. Copy the address that ends with `/exec`.
6. In `targets.json`, put that address in `subscribe_url` and push.
7. Open **Actions → Check admission pages → Run workflow**, tick **Send a test email to the owner**, and run it.

Then subscribe on the page yourself.

- A Gmail account can email 100 recipients a day through a script. The list is therefore limited to 40 people, and 20 confirmation emails a day. Both numbers are at the top of `Code.gs`.
- If an email can't be sent, the run fails, GitHub tells you, and the same changes are emailed on the next run.
- To remove someone, delete the row in the sheet. To take the form off the page, empty `subscribe_url`.
- After you edit `Code.gs`, choose **Deploy → Manage deployments → Edit → New version**. That keeps the address. A new deployment would change it.
- The key belongs only in the GitHub secret. To replace it, delete `KEY` under **Project Settings → Script properties**, run `setup` again and update the secret.

## Good to know

- An email is sent only when a check finds a change. Nothing arrives when nothing changes.
- Dates are read automatically and can be wrong or incomplete, above all in tables. Each one links to its page in the PDF. Check it there before you rely on it.
- A scanned PDF without text can't be read. The card says so.
- A guideline is downloaded once, and again only if the file changes.
- Last year's dates for Osaka and Yokohama are the dates of the PDF files, so the guideline may have come out a little earlier or later. For Tohoku only the latest possible date is known, and for Toyohashi only a range.
- "Posted for April 2028" means a PDF title or a line of text contains one of the `intake_keywords`, or that the year printed in a guideline PDF is the `intake_year`. The second check is for Tohoku and Science Tokyo, whose titles have no year.
- Replaced files with an unchanged link are detected for targets with `watch_pdf_files` only.
- In a public repository, GitHub turns schedules off after 60 days without activity. `state.json` gets a new date every 30 days to prevent that.

## Edit targets.json

```json
{
  "id": "unique-short-name",
  "name": "日本語の名前 (English name)",
  "url": "https://...",
  "selectors": ["#main", "main"],
  "exclude_selectors": [".sidebar"],
  "ignore_line_patterns": ["^最終更新"],
  "watch_pdf_files": true
}
```

- `selectors`: CSS selectors, tried in order. The first one that matches is watched. If none matches, the script finds the main content itself and leaves out menus, headers and footers.
- `exclude_selectors`: parts to leave out (optional).
- `ignore_line_patterns`: regular expressions for lines that change all the time, such as counters (optional).
- `watch_pdf_files`: also detect files replaced under the same URL (optional). The size of the file is compared, or its date if the server gives no size.
- `intake_keywords`: extra words that mark a PDF as being for your year (optional). They are looked up in the PDF's URL, for sites whose link text has no year.
- `guideline`: a regular expression that finds the guideline among the PDFs, in the title or the URL (optional). Matching PDFs are downloaded and read.
- `guideline_title`: a name for the guideline when the site's own link says only "PDF" (optional).
- `last_posted`: when last year's guideline came out (optional). `date` is used for the warning. `text` replaces the standard sentence. `warn_after` is the day to start the warning, for a university that has announced when its guideline will come out.
- `read_page`: set to `true` to take the dates from the web page and not from a PDF (optional).
- `part_of`: the `id` of another target, to show both pages on one card (optional).
- `link_text`: text of the link on the card (optional).
- `site_name` (under `settings`): the name at the top of the page. Leave it empty to use `page_title` as the heading.
- `author` (under `settings`): the name in the footer, shown as "© 2026 Name". Leave it empty to show none.
- `site_name`, `page_title`, `intake_label`, `author` (under `settings`), `link_text` and the `text` in `last_posted` can be one string, or one per language: `{ "en": "...", "ja": "..." }`.
- `intake_ignore_patterns` (under `settings`): regular expressions removed before looking for `intake_keywords`. 令和10年度実施 is the year of the exam, so it means 2029 entry.
- `requested_url` and `notes` are only for you. The script ignores them.

Only PDFs inside the watched part of a page are tracked. Changing a target's `url` starts a fresh baseline. Every change is listed, whether or not it contains a keyword.

For the 2029 intake, change `intake_label`, `intake_keywords`, `intake_ignore_patterns` and `intake_year` under `settings`, and the `last_posted` dates.

## Troubleshooting

| Problem | Fix |
|---|---|
| "Publish the page" fails with 404 or "Pages not enabled" | Set **Settings → Pages → Source** to **GitHub Actions**, then run the workflow again |
| The page shows an old check time | Open the Actions tab. If the workflow is disabled, click **Enable workflow** |
| `git push` fails with 403 | **Settings → Actions → General → Workflow permissions → Read and write permissions** |
| A page works locally but fails on GitHub with 403 or a timeout | The university may block GitHub's overseas servers. Run `monitor.py` from a computer in Japan instead (Task Scheduler or cron) and open `_site/index.html` there |
| `cannot read state.json` | Restore the file from git history. Deleting it also works, but the list of changes is lost |
| `PDFs can't be read` in the log | Run `pip install -r requirements.txt` again. Everything else works without it |
| Changes about something irrelevant | Add `exclude_selectors` or `ignore_line_patterns` for that target |

This tool can miss things: a page can move, or a date can change only inside a PDF. Check the official pages yourself before each application period.
