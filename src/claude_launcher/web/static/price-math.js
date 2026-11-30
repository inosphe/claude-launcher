/* Moved out of app.js by tools/split_app.cjs (docs/web-modules.md).
   index.html loads it as a classic script before app.js, so its top-level
   names are globals there as they were; node can require() it. It declares
   no mutable state and reads no name of app.js. */

/* The price table (app.js's `modelPrices`, from /api/model-prices) is an
   argument of every function that reads it, named `modelPrices` here; null
   or undefined means no table, which turns every estimate off. */

/* The symbol estimates are written in — picked beside the table; "$" where
   nothing was picked. */
function priceCurrency(modelPrices) {
  return (modelPrices && modelPrices.currency) || "$";
}

/* The provider row the table keys rates under when no provider has its own
   row for a model ("*" — the daemon names it in `any`). */
function priceAnyProvider(modelPrices) {
  return (modelPrices && modelPrices.any) || "*";
}

/* The provider a session's requests are priced under: the one its profile
   resolves to (Settings → Providers; own, inherited, or the global default),
   and for a borrowing session the lender's, the profile whose backend it
   runs on. "" when the profile is unknown to the table's read. */
function sessionPriceProvider(s, modelPrices) {
  const map = modelPrices && modelPrices.profiles;
  const prof = s && (s.borrow || s.profile);
  if (!map || !prof) return "";
  return map[String(prof).split(":")[0]] || "";
}

/* The rate row for a model id served by a provider, or null where the table
   prices neither that provider's model nor the same id under "*". Keyed by
   the id the transcript records (`context.model`), not the shortened display
   form — the table is written against what the harness actually answered
   on. A row with no rates counts as absent (the daemon's rate_for reads it
   the same way), so it neither hides the "*" row nor prices at 0. */
function priceRateFor(model, provider, modelPrices) {
  const table = modelPrices && modelPrices.prices;
  if (!table || !model) return null;
  for (const p of [provider, priceAnyProvider(modelPrices)]) {
    const rates = p && table[p] && table[p][model];
    if (rates && typeof rates === "object" && Object.keys(rates).length) {
      return rates;
    }
  }
  return null;
}

/* The cache-write rate is optional: most providers bill tokens written to
   cache as plain (non-cached) input, so a row that leaves it unset prices
   them at its read rate. A rate set to 0 stays 0. */
function cacheWriteRate(rates) {
  const v = rates.cache_write;
  if (v === undefined || v === null || v === "") return +rates.input || 0;
  return +v || 0;
}

/* What one billed request costs at the given per-1M-token rates. A rate the
   row does not set counts as 0: a person who prices only cache reads still
   gets an estimate, a partial one, and the tooltip says which parts went
   unpriced. */
function readingCost(c, rates) {
  if (!c || !rates) return null;
  const cost = ((+rates.input || 0) * (c.input || 0) +
                (+rates.cache_read || 0) * (c.cache_read || 0) +
                cacheWriteRate(rates) * (c.cache_write || 0) +
                (+rates.output || 0) * (c.output || 0)) / 1e6;
  return Number.isFinite(cost) ? cost : null;
}

/* The estimate as it reads on a rail row: "≈ $0.0042". usageCost fixes the
   decimals by magnitude; the ≈ marks the number as computed from entered
   rates, not read off a meter. */
function costText(cost, modelPrices) {
  return `≈ ${priceCurrency(modelPrices)}${usageCost(cost)}`;
}

/* The multiplication, for the tooltip: which rate applied to which bucket,
   so an estimate can be checked against the bill it stands in for. `note`
   qualifies what the figure covers, in parentheses after the table's name —
   the context row's estimate leaves the answer out and says so there. */
function costBreakdown(c, rates, note, modelPrices) {
  if (!c || !rates) return "";
  const row = (label, tokens, rate) =>
    `  ${label} ${(tokens || 0).toLocaleString()} × ` +
    `${priceCurrency(modelPrices)}${rate}/1M`;
  const lines = [
    row("read", c.input, +rates.input || 0),
    row("cached read", c.cache_read, +rates.cache_read || 0),
    row("cache write", c.cache_write, cacheWriteRate(rates)),
    row("output", c.output, +rates.output || 0),
  ];
  const cost = readingCost(c, rates);
  return "estimated from Settings → Model prices" +
    (note ? ` (${note})` : "") + ":\n" + lines.join("\n") +
    (cost === null ? "" : `\n= ${priceCurrency(modelPrices)}${usageCost(cost)}`);
}

/* What the context alone costs to send once: the reading's three input
   buckets at the rates entered for its model. `readingCost` prices the whole
   request, its answer included; the context is the input side, and the row
   below it (`last request`) is where the answer is priced. */
function contextCost(c, rates) {
  if (!c || !rates) return null;
  return readingCost({ input: c.input || 0, cache_read: c.cache_read || 0,
                       cache_write: c.cache_write || 0, output: 0 }, rates);
}

/* The multiplication behind that figure, for the tooltip — with the note that
   says why it is smaller than the row below's. */
function contextCostBreakdown(c, rates, modelPrices) {
  if (!c || !rates) return "";
  return costBreakdown(
    { input: c.input || 0, cache_read: c.cache_read || 0,
      cache_write: c.cache_write || 0, output: 0 }, rates,
    "this context only — the answer is priced in the row below", modelPrices);
}

function usageCost(v) {
  return v >= 100 ? v.toFixed(0) : v >= 1 ? v.toFixed(2) : v.toFixed(4);
}

if (typeof module !== "undefined" && module.exports) module.exports = {
  priceCurrency, priceAnyProvider, sessionPriceProvider, priceRateFor, cacheWriteRate,
  readingCost, costText, costBreakdown, contextCost, contextCostBreakdown, usageCost,
};
