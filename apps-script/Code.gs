/**
 * Mailing list for Hennyu Watch. Runs in your Google account, inside a Google Sheet.
 *
 * The sheet holds the addresses. Nothing here is secret: the key that allows sending is
 * created by setup() and stored in the script's properties.
 *
 * @OnlyCurrentDoc
 */

const SITE = "https://lavimon.github.io/hennyu-watch/";
// Gmail accounts can email 100 recipients a day. This leaves room for two alerts a day
// to everyone and 20 confirmation emails.
const MAX_SUBSCRIBERS = 40;
const MAX_CONFIRMATIONS_PER_DAY = 20;
const CONFIRM_SECONDS = 6 * 60 * 60;
const COLUMNS = ["email", "language", "token", "subscribed", "last email"];

const TEXT = {
  en: {
    name: "Hennyu Watch",
    confirmSubject: "Hennyu Watch | Confirm your subscription",
    confirm: "Open this link and press the button to get an email when a transfer admission page changes:",
    ignore: "The link works for 6 hours. If you didn't ask for this, ignore this email and nothing more will be sent.",
    alreadySubject: "Hennyu Watch | You are already subscribed",
    already: "This address already gets the emails. To stop them, open:",
    footer: "You get this email because you subscribed to Hennyu Watch.",
    unsubscribe: "Unsubscribe",
  },
  ja: {
    name: "編入ウォッチ",
    confirmSubject: "編入ウォッチ | メール登録の確認",
    confirm: "編入学試験のページに変更があったときにメールを受け取るには、次のリンクを開いてボタンを押してください。",
    ignore: "リンクの有効期間は6時間です。お心当たりのない場合は、このメールを無視してください。今後メールは届きません。",
    alreadySubject: "編入ウォッチ | すでに登録されています",
    already: "このアドレスはすでに登録されています。配信を停止するには、次のリンクを開いてください。",
    footer: "このメールは、編入ウォッチに登録した方にお送りしています。",
    unsubscribe: "配信を停止する",
  },
};

/** Run this once from the editor. It prepares the sheet and shows the key in the log. */
function setup() {
  const sheet = getSheet();
  sheet.getRange("A:E").setNumberFormat("@"); // plain text, so no address can act as a formula
  sheet.getRange(1, 1, 1, COLUMNS.length).setValues([COLUMNS]);
  sheet.setFrozenRows(1);
  const properties = PropertiesService.getScriptProperties();
  if (!properties.getProperty("KEY")) properties.setProperty("KEY", newToken());
  console.log("NOTIFY_KEY: " + properties.getProperty("KEY"));
}

function doGet() {
  return reply({ ok: true });
}

function doPost(event) {
  let request;
  try {
    request = JSON.parse(event.postData.contents);
  } catch (error) {
    return reply({ ok: false, code: "bad-request" });
  }
  const actions = { subscribe, confirm, unsubscribe, send, test };
  if (!request || !Object.prototype.hasOwnProperty.call(actions, request.action)) {
    return reply({ ok: false, code: "bad-request" });
  }
  // One request at a time, so that two of them can't change the same row.
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(25000)) return reply({ ok: false, code: "busy" });
  try {
    return reply(actions[request.action](request));
  } catch (error) {
    console.error(error);
    return reply({ ok: false, code: "error" });
  } finally {
    lock.releaseLock();
  }
}

// ---- Requests from the page ----

function subscribe(request) {
  if (request.website) return { ok: true }; // a hidden field that only bots fill in
  const email = String(request.email || "").trim().toLowerCase();
  if (email.length > 254 || !/^[a-z0-9][a-z0-9._%+-]*@[a-z0-9-]+(\.[a-z0-9-]+)+$/.test(email)) {
    return { ok: false, code: "invalid" };
  }
  const language = request.language === "ja" ? "ja" : "en";

  // The answer is the same whether or not the address is on the list, so that nobody can
  // use the form to find out who is subscribed.
  const cache = CacheService.getScriptCache();
  const recent = "recent:" + digest(email);
  if (cache.get(recent)) return { ok: true };

  const rows = getRows();
  const known = rows.find((row) => row.email === email);
  if (!known && rows.length >= MAX_SUBSCRIBERS) return { ok: false, code: "full" };
  if (!countConfirmation()) return { ok: false, code: "limit" };

  const text = TEXT[language];
  if (known) {
    mail(email, language, text.alreadySubject, text.already + "\n\n" + SITE + "#unsubscribe=" + known.token);
  } else {
    const token = newToken();
    cache.put("confirm:" + token, JSON.stringify({ email, language }), CONFIRM_SECONDS);
    mail(email, language, text.confirmSubject, text.confirm + "\n\n" + SITE + "#confirm=" + token + "\n\n" + text.ignore);
  }
  cache.put(recent, "1", 10 * 60);
  return { ok: true };
}

function confirm(request) {
  const saved = isToken(request.token) && CacheService.getScriptCache().get("confirm:" + request.token);
  if (!saved) return { ok: false, code: "expired" };
  const { email, language } = JSON.parse(saved);
  const rows = getRows();
  if (rows.some((row) => row.email === email)) return { ok: true };
  if (rows.length >= MAX_SUBSCRIBERS) return { ok: false, code: "full" };
  const sheet = getSheet();
  const cells = sheet.getRange(sheet.getLastRow() + 1, 1, 1, COLUMNS.length);
  cells.setNumberFormat("@");
  cells.setValues([[email, language, newToken(), new Date().toISOString(), ""]]);
  return { ok: true };
}

function unsubscribe(request) {
  const row = isToken(request.token) && getRows().find((item) => item.token === request.token);
  if (row) getSheet().deleteRow(row.number);
  return { ok: true }; // also when it was removed before
}

// ---- Requests from monitor.py. They need the key. ----

function send(request) {
  if (!hasKey(request)) return { ok: false, code: "key" };
  // An address that already got this alert is skipped, so a repeated request is harmless.
  const rows = getRows().filter((row) => row.last !== request.id);
  if (MailApp.getRemainingDailyQuota() < rows.length) return { ok: false, code: "quota" };
  const sheet = getSheet();
  let failed = 0;
  for (const row of rows) {
    const message = request.messages[row.language] || request.messages.en;
    const link = SITE + "#unsubscribe=" + row.token;
    const text = TEXT[row.language] || TEXT.en;
    try {
      MailApp.sendEmail({
        to: row.email,
        name: text.name,
        subject: message.subject,
        body: message.text + "\n\n" + text.footer + "\n" + text.unsubscribe + ": " + link,
        htmlBody:
          message.html +
          '<p style="max-width:640px;font-family:sans-serif;font-size:13px;color:#55635d">' +
          text.footer + ' <a href="' + link + '" style="color:#55635d">' + text.unsubscribe + "</a></p>",
      });
    } catch (error) {
      failed += 1; // one bad address must not stop the others
    }
    sheet.getRange(row.number, 5).setValue(request.id);
  }
  return { ok: true, failed };
}

/** Sends a test to the owner of the script only. */
function test(request) {
  if (!hasKey(request)) return { ok: false, code: "key" };
  const message = request.messages.en;
  MailApp.sendEmail({
    to: Session.getEffectiveUser().getEmail(),
    name: TEXT.en.name,
    subject: message.subject,
    body: message.text,
    htmlBody: message.html,
  });
  return { ok: true };
}

// ---- Helpers ----

function getSheet() {
  return SpreadsheetApp.getActiveSpreadsheet().getSheets()[0];
}

function getRows() {
  const sheet = getSheet();
  const last = sheet.getLastRow();
  if (last < 2) return [];
  return sheet
    .getRange(2, 1, last - 1, COLUMNS.length)
    .getValues()
    .map((cells, index) => ({
      number: index + 2,
      email: String(cells[0]).trim().toLowerCase(),
      language: String(cells[1]),
      token: String(cells[2]),
      last: String(cells[4]),
    }))
    .filter((row) => row.email && row.token);
}

function mail(to, language, subject, body) {
  MailApp.sendEmail({ to, name: TEXT[language].name, subject, body });
}

/** Counts today's confirmation emails. Returns false when the limit is reached. */
function countConfirmation() {
  const properties = PropertiesService.getScriptProperties();
  const today = new Date().toISOString().slice(0, 10);
  const [day, count] = (properties.getProperty("CONFIRMATIONS") || "").split(" ");
  const used = day === today ? Number(count) : 0;
  if (used >= MAX_CONFIRMATIONS_PER_DAY || MailApp.getRemainingDailyQuota() < 1) return false;
  properties.setProperty("CONFIRMATIONS", today + " " + (used + 1));
  return true;
}

function hasKey(request) {
  const key = PropertiesService.getScriptProperties().getProperty("KEY");
  return Boolean(key) && request.key === key;
}

function newToken() {
  return (Utilities.getUuid() + Utilities.getUuid()).replace(/-/g, "");
}

function isToken(value) {
  return typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
}

function digest(text) {
  return Utilities.base64Encode(Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, text));
}

function reply(data) {
  return ContentService.createTextOutput(JSON.stringify(data)).setMimeType(ContentService.MimeType.JSON);
}
