/* web/static/price-math.js (docs/web-modules.md): the cost estimates'
   arithmetic and wording. Every function that reads the price table takes it
   as its last argument (app.js passes `modelPrices`); each is checked here on
   its own input and output, and costBreakdown / contextCostBreakdown are fed
   the real output of priceRateFor. modelprice_check.js checks the rail rows
   that call these from app.js. */
const assert = require("assert");
const path = require("path");
const m = require(path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
                            "price-math.js"));

const TABLE = {
  currency: "€", any: "*",
  profiles: { work: "anthropic", alt: "other" },
  prices: {
    anthropic: { "m-1": { input: 3, cache_read: 0.3, cache_write: 3.75, output: 15 } },
    other: { "m-2": { input: 1, output: 2 }, "empty": {} },
    "*": { "m-1": { input: 9, output: 9 }, "empty": { input: 5 }, "m-3": "oops" },
  },
};

/* ---- usageCost: decimals by magnitude ---- */
assert.equal(m.usageCost(0), "0.0000");
assert.equal(m.usageCost(0.00424), "0.0042");
assert.equal(m.usageCost(1), "1.00");
assert.equal(m.usageCost(12.345), "12.35");
assert.equal(m.usageCost(100), "100");
assert.equal(m.usageCost(1234.56), "1235");

/* ---- priceCurrency / priceAnyProvider ---- */
assert.equal(m.priceCurrency(TABLE), "€");
assert.equal(m.priceCurrency({}), "$");
assert.equal(m.priceCurrency(null), "$");
assert.equal(m.priceCurrency(undefined), "$");
assert.equal(m.priceAnyProvider(TABLE), "*");
assert.equal(m.priceAnyProvider({ any: "ANY" }), "ANY");
assert.equal(m.priceAnyProvider(null), "*");

/* ---- sessionPriceProvider ---- */
assert.equal(m.sessionPriceProvider({ profile: "work" }, TABLE), "anthropic");
assert.equal(m.sessionPriceProvider({ profile: "work:variant" }, TABLE), "anthropic", "suffix after ':' dropped");
assert.equal(m.sessionPriceProvider({ profile: "work", borrow: "alt" }, TABLE), "other", "the lender's profile wins");
assert.equal(m.sessionPriceProvider({ profile: "ghost" }, TABLE), "", "unknown profile");
assert.equal(m.sessionPriceProvider({}, TABLE), "");
assert.equal(m.sessionPriceProvider(null, TABLE), "");
assert.equal(m.sessionPriceProvider({ profile: "work" }, null), "", "no table");
assert.equal(m.sessionPriceProvider({ profile: "work" }, {}), "", "table without profiles");

/* ---- priceRateFor ---- */
assert.deepEqual(m.priceRateFor("m-1", "anthropic", TABLE), TABLE.prices.anthropic["m-1"]);
assert.deepEqual(m.priceRateFor("m-1", "other", TABLE), TABLE.prices["*"]["m-1"], "falls back to the any-provider row");
assert.deepEqual(m.priceRateFor("m-1", "", TABLE), TABLE.prices["*"]["m-1"], "no provider: the any row");
assert.deepEqual(m.priceRateFor("empty", "other", TABLE), TABLE.prices["*"].empty, "an empty rate row counts as absent");
assert.equal(m.priceRateFor("m-3", "anthropic", TABLE), null, "a non-object row is not rates");
assert.equal(m.priceRateFor("nope", "anthropic", TABLE), null);
assert.equal(m.priceRateFor("", "anthropic", TABLE), null);
assert.equal(m.priceRateFor("m-1", "anthropic", null), null, "no table: not priced");
assert.equal(m.priceRateFor("m-1", "anthropic", { currency: "$" }), null, "table without prices");
assert.deepEqual(m.priceRateFor("m-1", "anthropic", { any: "ANY", prices: { ANY: { "m-1": { input: 1 } } } }),
                 { input: 1 }, "the table names its own any-provider");

/* ---- cacheWriteRate ---- */
assert.equal(m.cacheWriteRate({ input: 3, cache_write: 3.75 }), 3.75);
assert.equal(m.cacheWriteRate({ input: 3 }), 3, "unset: priced at the read rate");
assert.equal(m.cacheWriteRate({ input: 3, cache_write: null }), 3);
assert.equal(m.cacheWriteRate({ input: 3, cache_write: "" }), 3);
assert.equal(m.cacheWriteRate({ input: 3, cache_write: 0 }), 0, "an explicit 0 stays 0");
assert.equal(m.cacheWriteRate({ input: 3, cache_write: "2" }), 2, "numeric strings");
assert.equal(m.cacheWriteRate({}), 0);

/* ---- readingCost ---- */
const R = { input: 3, cache_read: 0.3, cache_write: 3.75, output: 15 };
const C = { input: 1000, cache_read: 2000, cache_write: 400, output: 100 };
const want = (3 * 1000 + 0.3 * 2000 + 3.75 * 400 + 15 * 100) / 1e6;
assert.ok(Math.abs(m.readingCost(C, R) - want) < 1e-12);
assert.equal(m.readingCost(null, R), null);
assert.equal(m.readingCost(C, null), null);
assert.equal(m.readingCost({}, R), 0, "no tokens: free, not unknown");
assert.equal(m.readingCost({ cache_read: 1e6 }, { cache_read: 0.5 }), 0.5, "a partial table prices what it has");
assert.equal(m.readingCost({ input: 1e6, cache_write: 1e6 }, { input: 2 }), 4, "cache write defaults to the read rate");
assert.equal(m.readingCost({ input: Infinity }, { input: 1 }), null, "non-finite: unknown");

/* ---- contextCost: input side only ---- */
assert.ok(Math.abs(m.contextCost(C, R) - (3 * 1000 + 0.3 * 2000 + 3.75 * 400) / 1e6) < 1e-12);
assert.ok(m.contextCost(C, R) < m.readingCost(C, R), "the answer is left out");
assert.equal(m.contextCost(null, R), null);
assert.equal(m.contextCost(C, null), null);

/* ---- costText ---- */
assert.equal(m.costText(0.00424, TABLE), "≈ €0.0042");
assert.equal(m.costText(12, null), "≈ $12.00", "no table: the default symbol");
assert.equal(m.costText(250, TABLE), "≈ €250");

/* ---- costBreakdown, fed the real rate row ---- */
const rates = m.priceRateFor("m-1", "anthropic", TABLE);
const tip = m.costBreakdown(C, rates, "", TABLE);
assert.ok(tip.startsWith("estimated from Settings → Model prices:\n"), tip);
assert.ok(tip.includes("  read 1,000 × €3/1M"), tip);
assert.ok(tip.includes("  cached read 2,000 × €0.3/1M"), tip);
assert.ok(tip.includes("  cache write 400 × €3.75/1M"), tip);
assert.ok(tip.includes("  output 100 × €15/1M"), tip);
assert.ok(tip.endsWith(`\n= €${m.usageCost(m.readingCost(C, rates))}`), tip);
assert.ok(m.costBreakdown(C, rates, "just a note", TABLE).includes("(just a note):\n"));
assert.ok(m.costBreakdown(C, rates, undefined, null).includes("× $3/1M"), "no table: default symbol");
assert.equal(m.costBreakdown(null, rates, "", TABLE), "");
assert.equal(m.costBreakdown(C, null, "", TABLE), "");
assert.ok(m.costBreakdown({ input: 1 }, { input: 1 }, "", TABLE).includes("cache write 0 × €1/1M"),
          "cache write at the read rate");
assert.ok(!m.costBreakdown({ input: Infinity }, { input: 1 }, "", TABLE).includes("\n= "),
          "no total when the cost is unknown");

/* ---- contextCostBreakdown ---- */
const ctxTip = m.contextCostBreakdown(C, rates, TABLE);
assert.ok(ctxTip.includes("(this context only — the answer is priced in the row below)"), ctxTip);
assert.ok(ctxTip.includes("  output 0 × €15/1M"), "the answer is priced at 0 tokens");
assert.ok(ctxTip.endsWith(`= €${m.usageCost(m.contextCost(C, rates))}`), ctxTip);
assert.equal(m.contextCostBreakdown(null, rates, TABLE), "");
assert.equal(m.contextCostBreakdown(C, null, TABLE), "");

console.log("pricemath_check: ok");
