/* The wait budget every browser harness uses, in milliseconds.

   Default 15000: what each harness spelled as a literal before claunch-ry8in,
   so a run that sets nothing (T0, T1, the T2 sweep) waits exactly as before.
   `tools/browser_job.py` sets CLAUNCH_HARNESS_TIMEOUT_MS=120000: on this
   machine the 15s `waitForFunction` budget flips between runs (cause unknown),
   and the job judges a harness by its green rate over repeats, which a budget
   that times out at random would turn into noise.

   A value that is not a positive number falls back to the default, so a typo
   cannot turn every wait into an immediate timeout. */
const raw = Number(process.env.CLAUNCH_HARNESS_TIMEOUT_MS);
const HARNESS_TIMEOUT = Number.isFinite(raw) && raw > 0 ? raw : 15000;

module.exports = { HARNESS_TIMEOUT };
