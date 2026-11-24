/* Loads the web UI message catalog (static/i18n.js) into this node process
   with English chosen, for the harnesses that slice app.js and run a
   Settings renderer on stub nodes (claunch-2ybw3.13).

   Those renderers call the global tx(); without the catalog they throw
   ReferenceError, and with the catalog's default (ko) the English text the
   harnesses compare against would not appear. Requiring this file once at
   the top gives them both: tx exists, and it answers en. The Korean side
   and the language switch are checked by i18n_check.js and
   settingsi18n_browser.cjs. */
const fs = require("fs");
const path = require("path");

const file = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "i18n.js");
new Function(fs.readFileSync(file, "utf8"))();
globalThis.L10N.setLang("en");

module.exports = globalThis.L10N;
