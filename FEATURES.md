# Grid Lens — Feature Reference

**What this doc is:** the *current state* map of everything Grid Lens does — one entry per
user-facing feature, with the entities it creates, the config it needs, the files that
implement it, and the gotchas. Read this to understand **how the product works**.

**What it is not:** a history. `docs/GRIDLENS_CHECKLIST.md` is the append-only record of *what
happened when* and *why a decision was made* — read that for rationale, incidents, and
work-in-progress. This doc is the answer to "what does it do today, and where is it?".

> **Keep this in sync.** Any change that adds, removes, or materially alters a user-facing
> feature — a new entity, a new config option, a new card, a changed default — updates this
> doc **in the same change**. The public docs (`docs/docs.html`, `docs/index.html`) and the
> video plan (`gridlens-api/MARKETING_VIDEO_PLAN.md` — private repo, moved 2026-08-02) are
> both downstream of it.

---

## 0. The shape of the product

Grid Lens is three layers stacked on the same model. Most competitors stop at layer 1.

| Layer | Question it answers | Needs |
|---|---|---|
| **1. Compare** | "Which retail plan is cheapest *for my actual house*?" | Energy sensors + history |
| **2. Plan** | "Given tomorrow's prices and solar forecast, what *should* my battery and loads do?" | Layer 1 + forecast + battery config |
| **3. Control** | "Do it." | Layer 2 + an inverter driver / load switches + entitlement |

Everything below belongs to one of those layers. The optimiser is the same LP/MILP in all
three — comparison scores a plan by *optimally* operating the house under it, which is why
the comparison is fair between a flat tariff and a wholesale-linked one.

---

## 1. Plan comparison (layer 1)

**What it does.** Models every plan available for the user's network against their real
metered history, and reports what each would have cost over a chosen period. Each plan is
scored by running the full optimiser under that plan's rate structure, so a plan with a
great overnight window is credited for the load-shifting it would actually enable.

**Entities**
| Entity | What it holds |
|---|---|
| `sensor.*_current_plan_monthly_cost` | Cost under the user's current plan. Carries `deferrable_loads` (the canonical per-device list every card auto-discovers from). |
| `sensor.*_best_alternative_plan` | Name of the cheapest modelled alternative. |
| `sensor.*_potential_monthly_savings` | Difference between the two. |
| `sensor.*` per-plan metric sensors | `plan_sensors.py` — one set per modelled plan. |

**Date-range re-run:** `GET /api/grid_lens/plan_data?start_date=YYYY-MM-DD&end_date=YYYY-MM-DD`
recalculates the whole comparison on the fly and returns it as JSON (this is what the
dashboard's period picker calls). The old `grid_lens.calculate_period` service is
**deprecated and raises** — it is still registered, so it looks callable, but
`_calculate_and_populate_sensors` throws `HomeAssistantError` before returning anything.

**Retailer filter (`grid-lens-card.js`, 2026-08-28).** A type-to-filter search box in the
comparison toolbar, with a `<datalist>` of the retailers actually present so it suggests
"EnergyAustralia" rather than making the user guess the spelling, plus an "N of M" count
while a filter is active. Escape or the native ✕ clears it. Added because the NSW catalogue
reached 93 plans and the page became unreadable.

The plan the user is currently on is **always shown regardless of the filter** (matched by
the `.current-plan` class, not its retailer) so there is always a baseline in view for the
filtered alternatives to be compared against, even when the active plan's retailer doesn't
match the search box. It still counts toward the "N of M" total.

It **hides DOM nodes rather than re-rendering** — re-rendering on each keystroke would
replace the `<input>` being typed into and lose focus and caret position every character,
and the streaming `plan` events already re-render the card once per plan priced (`render()`
restores focus if the box had it). Filtering is purely presentational: nothing is removed
from `this._data`, so chart scaling stays global across all plans and the History panel
still sees every one. Skeleton placeholders hide while a filter is active — their retailer
is not known yet, so showing them would claim a match that cannot be supported.

⚠ **The retailer is the segment before the FIRST `" - "`.** Plan names contain the
separator too (`Alinta Energy - Standing Offer - Time of Use`), so splitting on the last
one, or on every one, gets it wrong. Verified against all 93 live keys: 18 retailers
parsed, matching the API's own 18 exactly, 0 malformed.

**Plan keys must be unique** — `plan_costs` and `plan_details` are dicts keyed on
`"{retailer} - {plan_name}"`, so two plans sharing one display name means the second
overwrites the first. `_duplicate_plan_keys()` / `_plan_key()` in `plan_calculator.py`
suffix the slug onto any contested key as a structural guard; the plan data itself carries
the tariff variant (`Residential Netflix Plan (Single Rate)`) so the guard stays dormant.

**Network-tariff-code matching (2026-09-01).** Some plans are only valid on a specific DNSP
network tariff — e.g. ENGIE's "VPP Advantage" exists as four separate stored plans
(`engie_vpp_advantage`, `_ea111`, `_ea011`, `_ea025`), each restricted to one specific Ausgrid
network tariff per its own fact sheet, with identical VPP/FiT terms but different supply
charge, TOU rates, and demand-charge status. A plan carries this as
`eligibility.required_network_tariff_codes` (comma-separated, e.g. `"EA116"`; `null`/absent
= no restriction). The household enters their own code(s) — read off their bill, the same
way this install's own network tariff was confirmed — via the "Network tariff code
(optional)" field on the Current Plan step (initial setup **and** Reconfigure). Blank/unset
means "don't know", which disables the filter entirely: every plan (gated or not) stays in
the ranking. Once set, `calculate_plan_costs` drops any candidate plan whose required
code(s) don't intersect the household's, **except** the plan the household is actually
detected as being on (`_detect_current_plan`), which always stays priceable regardless of a
tariff-code mismatch. **Local-only**: the household's own code never leaves their HA
instance — it's not part of the `/register` payload or any other API call. A plan's own
required code is public catalogue data, not customer data.

**Files:** `plan_calculator.py`, `retailer_plans.py`, `sensor.py`, `plan_sensors.py`,
`const.py` (`CONF_NETWORK_TARIFF_CODES`, `parse_network_tariff_codes`), `config_flow.py`,
`www/cards/grid-lens-card.js`.

**Postcode filtering (2026-09-22).** Same shape and same reasoning as network-tariff-code
matching just above, for a coarser problem: geographic scoping in Grid Lens otherwise stops
at state + DNSP network (see `config_flow.py`'s `_load_coverage`), so a household can still
see plans a retailer only offers in part of that network's footprint. A plan carries this as
`eligibility.included_postcodes` (comma-separated postcodes and/or inclusive ranges, e.g.
`"2000-2999,2610"`; `null`/absent = no restriction, the common case). The household enters
their own postcode via the "Postcode (optional)" field on the Current Plan step (initial
setup **and** Reconfigure) — this is the same `CONF_POSTCODE` key that used to sit on the
first setup screen and was read by nothing (see `config_flow.py`'s `async_step_user`
docstring); it's now wired to an actual filter. Blank/unset means "don't know", which
disables the filter entirely. Once set, `calculate_plan_costs` drops any candidate plan
whose included postcodes don't cover the household's, **except** the plan the household is
actually detected as being on, which always stays priceable. **Local-only**, same as the
tariff-code filter: the household's own postcode never leaves their HA instance. A plan's
own `included_postcodes` is public catalogue data, not customer data.

**Extraction from CDR PRD (2026-09-24).** `prd_sync.py`'s `author`/`restructure` commands now
extract `geography.includedPostcodes` automatically — but not verbatim. Investigated live
first: PRD restates the WHOLE distributor footprint on almost every plan (every GloBird
ZeroHero variant on Energex lists the same ~201 postcodes; every ENGIE plan on a given VIC
distributor lists the same count for that distributor), so a raw copy would be near-meaningless
noise on nearly every plan and actively risky — an incomplete PRD enumeration at a network's
edge would silently hide a genuinely available plan. `_prd_postcode_restriction` instead judges
a plan's list against its PEERS on the same distributor (`_network_postcode_footprint`, built
from the brand's already-fetched listing, no extra API calls): only a plan whose list is a
genuine proper subset of what its peers report gets `included_postcodes` set, with a reviewer
warning to verify against the fact sheet before publishing. Equal-to-peers (the routine case)
or no peers to compare against both leave it `NULL` rather than guess. `restructure` never
clears an existing hand-set restriction just because this run found no peer signal for it —
it's kept and flagged for manual reconfirmation instead (same "PRD wins, but silence isn't
evidence of absence" pattern as `monthly_subscription`). Existing plans are still all `NULL`
until re-authored/restructured, so this ships with zero behaviour change on its own.

**Files:** `plan_calculator.py` (`_plan_included_postcodes`), `retailer_plans.py`,
`const.py` (`CONF_POSTCODE`), `config_flow.py`, `strings.json`/`translations/en.json`;
API side: `gridlens-api/app/plan_models.py`, `plan_transform.py`, `plan_serialize.py`,
`plan_admin.py`, `main.py` (guarded `ALTER TABLE`); PRD extraction:
`gridlens-api/verification/prd_sync.py` (`_prd_postcode_restriction`,
`_network_postcode_footprint`, wired into `_derive_ir_from_prd` and `_merge_prd_structure`),
tested in `gridlens-api/tests/test_prd_postcode_extraction.py`; editor:
`gridlens-editor/main_window.py` (`PLAN_COLUMNS`), `main_window.ui`.

**Plan data** comes from the private `gridlens-api` (MySQL, temporally versioned —
`slug@date` rows). The HA side never sees another user's data and never sends usage data
out; the API only *delivers plan definitions*. See `PRIVACY_DATA_INVENTORY.md` in the API
repo.

**Rate structures modelled:** flat, TOU (multi-window, per-weekday), demand tariffs
(network-level *or* per-plan per-season — see below), controlled load, tiered/capped
rates (free-then-paid blocks), conditional daily credits (e.g. "stay under X kWh in
this window, get $1"), feed-in tariffs including wholesale-linked ones, supply charges.

**Per-season demand charges (`demand_periods`).** A plan may carry its own list of
demand-charge periods instead of relying on the shared network rate: each entry is one
`(season, window)` with its own `$/kW/day`, `days` and time window. A split high season
(e.g. Nov–Mar **and** Jun–Aug) is two entries with the same `season_label`; per-season
rate or window differences are separate entries. Sourced from the retailer's CDR PRD
`demandCharges` (`prd_sync.py` `prd_demand_periods()`), stored in the API's
`plan_demand_periods` table, served under the plan JSON's `demand_periods` key.
`retailer_plans.PlanFromData` parses it (`demand_period_covers`/`demand_rate_at`
helpers); a **non-empty** list overrides the network-level `demand_window` /
`demand_charge_per_kw_per_day` entirely, an **empty** one keeps the legacy single
network charge. A `demand_periods` plan's charge is **always priced** in the
comparison and fed to the optimiser — it's part of that plan's tariff structure,
so choosing the plan means being on it — *regardless* of the `has_demand_tariff`
config toggle (which is a fact about the customer's *current* DNSP meter and gates
only the legacy network-level charge). Without this, a demand-tariff plan variant
(e.g. Amber's "Smart Shift: Demand Tariff") would rank identically to its
non-demand sibling for anyone not currently on a demand meter. The bill breakdown (`grid-lens-card.js`) shows **one line per period**,
each with its own peak-kW, rate and in-season day count — matching how the retailer
itemises each season. `_compute_demand_charge_periods` in `plan_calculator.py` computes
the current-plan lines from actual metered usage per season; alternative plans get one
blended line off the LP dispatch (the LP schedule has no dates, so it can't be split by
season — an exact per-season LP form is deferred).

**Cap semantics — `cap_period` + `cap_application`** (`plan_rates`, added 2026-08-26).
`daily_cap_kwh` gives a cap's size; these two say what it means:
- `cap_period` — what the allowance is quoted per (`day` … `billing_period`). Defaults to
  `day`, which is what every plan was before.
- `cap_application` — `strict` is a hard limit inside each period. `pooled` means the
  allowance accrues across the billing period (allowance × days), so unused headroom banks.

Both exist in the market, on the *same* regulated product: AGL applies Solar Sharer's
24 kWh as "the first 24 kWh… **each day**", EnergyAustralia as "an **average** of 24 kWh
per day across your billing period". GloBird's step rates pool likewise. **Pricing a pooled
cap as strict understates the plan**, so this is money, not labelling.
The bill calculation pools exactly (`cap × days_in_period`). ⚠ The optimiser can only pool
across its 24–48h **horizon**, not a real billing month — strictly better than treating it
as strict, but it cannot bank allowance from last week. Bill line items follow suit,
reading "first 24 kWh/day avg" for a pooled cap.

**Gotcha — capped-rate labels.** Label the free tier and the after-cap tier explicitly;
rate-value-keyed dicts silently merge on collision. See the checklist entry.

**The plan the user is actually on is never run through the LP.** Alternatives are scored by
what the optimiser could *achieve* under each tariff — a legitimate "what if you switched"
question. The current plan isn't hypothetical, so `calculate_plan_costs` (`plan_calculator.py`)
gives it a dedicated path instead: actual metered import/export, priced against *its own*
published tariff (`_compute_bill_items`'s actual-usage branch — cap-aware tiers, real
conditional-credit evaluation from real per-day behaviour, real FiT windows), not the LP's
optimal-dispatch fantasy. The two can diverge wildly — e.g. the LP assumes the battery
fully free-cycles every single day inside a plan's zero-rate window, which real dispatch may
never do — and conflating them once produced a "your bill breakdown" card showing $0.99 for
a period GloBird actually billed $21.04 (`docs/GRIDLENS_CHECKLIST.md`, 2026-08-04).
`is_market_linked` plans (Amber SmartShift, real dynamic import) are the one exception: their
own published rate structure is a nominal reference, not the real price, so actual usage is
priced from the configured `import_price_sensor` / `export_price_sensor` instead — genuinely
actual data, just sourced from a live feed rather than a static tariff. That sensor-priced
path doesn't yet itemise per-tier (no per-interval FiT/energy_lines split for it) — a known
gap, not a silent wrong number: it reports one clearly-labelled total instead of guessing.

**A plan switch that falls inside the comparison window is split per-day, not
all-or-nothing** (`_plan_history_segments`/`_compute_multi_segment_bill_items` in
`plan_calculator.py`, 2026-09-15). "Current plan" for a custom date-range calculation
(Plan Comparison's date picker, via `PlanDataView`/`PlanStreamView`) used to be resolved
once from the plan-switch history log by comparing each entry's date against the window's
*start* — `entry.date <= window_start`. That's a single binary pick for the whole window:
if a switch date lands *after* the window start (even by one day — an off-by-one in the
logged switch date is enough), the newly-switched-to plan drops out of consideration
entirely and the *previous* plan silently prices the whole range, including days the
household was genuinely already on the new plan. Now each plan-history entry that falls
strictly inside `[start_date, end_date)` splits the window into segments, and each segment
is priced — actual usage, actual tariff — against whichever plan the log says was actually
held that day; the segment totals sum to the current-plan total. `current_plan_name` (the
label shown to the user) still reflects whichever plan is held as of the window's end (i.e.
today), not a segment's plan. The itemised `bill_items` for a multi-segment result carries
`is_multi_segment: true` and a `segments` array (each with its own full `bill_items`) rather
than merging two plans' rate lines into one table — a "Peak" line from two different
retailers would match neither plan's real bill. A PEA-eligible segment (Flow Power;
`aemo_price_sensor`) gets its own PEA credit sliced from the same whole-window AEMO price
series the main loop already fetches (`_segment_pea_result`) — confirmed live: a window
spanning a real Flow Power→GloBird switch now splits into two periods instead of falling
back, with the Flow Power segment showing its own correctly-computed PEA credit for just
that slice. **Known gap:** a segment whose plan is `is_market_linked` (sensor-priced
import/export, e.g. Amber SmartShift — a different mechanism PEA-slicing doesn't help with)
still isn't split-priced — the whole window falls back to the old single-plan pricing for
that case. See `docs/GRIDLENS_CHECKLIST.md`, 2026-09-15.

**A narrow TOU/FiT window's kWh split survives recorder purges via its own plan-agnostic
archive** (`subhourly_energy_archive.py`, 2026-10-27). `_compute_bill_items` attributes
import/export kWh to a plan's declared rate windows using 5-minute short-term statistics
when available (a window with a sub-hourly boundary, e.g. Flow Power's 17:30-19:30 FiT
window, needs sub-hourly resolution — an hourly bucket spanning the boundary has to guess
how much of its total falls on each side). That 5-minute data is purged after
`purge_keep_days` (90 on this install, HA default 10), after which the fallback is an even
pro-rated split across the boundary hour — wrong whenever real usage/export concentrates at
the window's edges rather than spreading evenly (e.g. a battery-discharge automation timed
to start exactly on the window boundary). `SubHourlyEnergyArchive` closes that gap the way
`daily_archive.py` closes it for daily PV/import/export totals: a nightly tick (and a
bounded one-shot backfill on setup) captures each day's **raw** kWh per 30-minute slot
into its own HA Store *while the 5-minute data is still fresh* — no real AU retail window
splits finer than that. Deliberately plan-agnostic: the first cut of this archive stored
kWh already bucketed by whichever plan's rate windows were held that day, which turned out
to be the wrong layer — a kWh collapsed into "Flow Power's 17:30-19:30 bucket" carries no
information a *different* plan's window could use, so it was useless for Plan Comparison's
actual job of ranking alternative plans against real historical usage (caught in review,
2026-10-27). Storing raw per-slot energy instead means `_compute_bill_items` re-runs
`get_import_rate_info`/`get_export_rate_info` for whichever plan is actually being priced at
read time — the plan held that day, a later version of it, or a different candidate — so an
archived day stays useful no matter which plan asks. Cap/tier resolution (`_split_capped_kwh`)
still happens downstream of the archive, not inside it, so pooled/weekly/monthly caps stay
correct. Confirmed live 2026-10-27: backfill captured 90 days (bounded by this install's
actual 5-minute retention) on first restart. Does not recover kWh for a day whose 5-minute
data had already been purged before the archive existed — see `docs/GRIDLENS_CHECKLIST.md`,
2026-10-27, for the Flow Power bill that surfaced this. **Not wired into the LP-based
alternative-plan path, and structurally can't be** — that path derives export/import tiers
from the optimiser's own SIMULATED hourly dispatch for a hypothetical plan, not something
that actually happened, so there's no real archived shape to substitute in; see the next
paragraph for the LP's own, separate fix for the same class of window-boundary problem.

**The LP's own hourly rate lookup is now window-boundary-aware** (`retailer_plans.blended_hour_rate`,
2026-10-27). `_calculate_plan_cost_with_battery_optimization` builds one `import_rate`/
`export_rate` per simulated LP hour by sampling a plan's rate at a single instant — the
hour's start. For a plan whose window boundary falls at :30 (e.g. Flow Power's 17:30-19:30
FiT window), that silently priced the LP's whole simulated 17:00 hour at whichever side of
the boundary the hour's start happened to land on (off-peak), even though half the hour is
really inside the window — the same bug class the sub-hourly archive above fixes for real
historical data, just at the LP's rate-ASSIGNMENT stage instead of the bill-reporting stage.
There's no real data to recover here (the LP's hour is a modelled decision, not a metered
one), so `blended_hour_rate` does the best an hourly-timestep solver can: average the rate
at the hour's start and at :30, same "split each bucket across its two half-hours" logic the
historical pro-rated fallback already uses. Applies to every plan the LP prices — current or
a ranked alternative — via the one rate-array construction site both share. Does not change
dispatch TIMING resolution (the LP still decides charge/discharge once per hour, not once per
half-hour) — that's a separate, larger limitation (see `OPEN_ITEMS.md`/battery_optimizer.py's
hourly timestep structure) this change doesn't touch; it only fixes which rate a simulated
hour is priced at. New `tests/test_blended_hour_rate.py` (5 checks, pure — no HA import
needed, mirrors `test_pooled_caps.py`'s pattern).

**The Plan Comparison card is organised around these bill-boundary periods, not around a
flat list of every plan** (`periods` field on `calculate_plan_costs`'s result, and
`_rank_plans_for_period`/`_price_plan_for_period` in `plan_calculator.py`, 2026-09-15). One
vertical section per period — however many that is; a window with no plan-history switch in
it is still exactly one period spanning the whole range, a window spanning three switches
renders four. Each section shows one cost-sorted grid: the plan actually held that period
(priced from that period's own real usage — the segment pricing above, always amber-banded
regardless of where it lands in the sort) sitting inline among that period's own ranked list
of every OTHER candidate plan, not pulled into its own row above them — 2026-09-15, per
owner feedback that a separate row made it harder to compare at a glance. Every OTHER
candidate plan is **re-priced against that same period's own usage slice**, not carried over
from a whole-window ranking: a short or unusual period can
genuinely favour a different plan than the window-wide comparison would suggest (a 1-day
period dominated by one unusually strong solar-export evening ranks very differently to a
5-day period dominated by weekday peak-import patterns). This is a real per-plan LP solve for
every candidate plan, once per period — accuracy over cheaper shortlisting, deliberately, at
the cost of `periods × plans` LP solves for a multi-period window (~240 extra solves for a
2-period, 124-plan comparison; full default-window request measured end-to-end at 55s —
fetch + whole-window loop + both periods — 2026-09-15) instead of `plans` for the common
single-period case, which is unaffected (reuses the whole-window loop's own results, zero
extra solves). Alternatives don't get an hourly chart — `_price_plan_for_period` deliberately
skips the hour-of-day-average machinery a period-sliced result has no meaningful version of;
they show the same itemised `_renderBillRows` breakdown as any other plan instead.

Two things make that cost bearable rather than a "stream failed" timeout (both 2026-09-15,
found live — see `docs/GRIDLENS_CHECKLIST.md`): the period-ranking loop reports progress
after every plan priced, via the same `'status'` SSE event the fetch phase already used, so
the stream keeps writing throughout instead of going silent for the whole periods phase; and
`GridLensCoordinator`'s unattended background refresh — which repeats on its own schedule
forever with nobody watching it, and was found competing with interactive requests for the
same executor thread pool — passes `skip_period_alternatives=True` so it only pays for the
cheap part (each period's actual-usage bill, no LP) and never the per-plan ranking. A third
form of the same contention (two interactive requests overlapping, e.g. a page reload
landing while the previous request is still running server-side) is closed by `_calc_lock()`
in `__init__.py` — one `asyncio.Lock` per config entry shared by every
`calculate_plan_costs()` call site, so a second caller waits (with its own "waiting" status
on the stream) rather than running concurrently and starving both.

⚠ **The periods phase must show its own progress, and must not blank the page**
(`grid-lens-card.js`, fixed 2026-10-26). It reports through the same `'status'` SSE/poll
event as the fetch phase but with `phase: 'optimising'` — which is also the phase the
whole-window loop is in, by which point `plans_done == plans_total`. The card was
showing the plans counter for both, so for the entire periods phase it read
**"Optimising plans… 207 / 207" with the bar pinned at 100%**: on a 93-day two-period
window that is ~130 of ~228 seconds looking exactly like a hung page, and it was reported
as one. The per-plan `on_period_progress` callback exists precisely to prevent that; the
message was being routed into `_fetchMessage` (the fetch phase's slot, only ever rendered
when `phase === 'fetching'`) and discarded. It now has its own `_periodMessage`, and its
`fetch_step`/`fetch_total` (plans ranked *within the current period*) drive the bar.
Second half of the same fix: the periods phase emits **nothing but** `'status'` events, so
`_pollCalc`'s `else if (gotStatus) _showStreamProgress()` was replacing an already-rendered
page of results with the bare spinner panel for the whole phase. Once any plan has
arrived the card keeps rendering, and the inline progress strip in the date controls
carries the ranking message instead. Covered by
`tests/test_bill_date_isolation.mjs` (drives the real `_pollCalc` over a stubbed fetch).

**"Show best N" declutter filter** (`_topN`, default 5, `grid-lens-card.js`, 2026-09-15). A
`<select id="epc-topn">` next to the date controls, persisted like the date range. Purely a
client-side display filter over data the backend already fully ranked — changing it re-renders
instantly, no refetch. The plan actually held is always shown regardless of its rank (there
must always be a baseline to compare against); this only limits how many *alternatives* render,
per period in the multi-period view, or across the whole flat list in the single-period view.

**Spot pricing for market-linked *alternatives*** (`spot_pricing` block, 2026-09-04 —
`gridlens-api/docs/SPOT_PRICING_DESIGN.md`). A market-linked plan being *ranked* (not held)
used to be scored from its static `"(estimate)"` rate bands and a flat default FiT — which
carry no negative prices, no evening spikes, and none of the plan's spot export credit, so
Amber's fixed *Solar Sharer* standing offer would out-rank Amber *Smart Shift* on a
solar+battery install. When a plan carries a `spot_pricing` block (`region`, `import`/`export`
`adder_c_per_kwh` + `multiplier` + optional `cap`/`floor` — served as seven `spot_*` columns
on `plans`), `plan_calculator` fetches the real AEMO regional reference price once
(`_resolve_aemo_rrp_sensor` → `sensor.aemo_nem_<region>1_current_5min_period_price`, auto-
discovered; needs the `aemo_nem` integration), turns it into a per-clock-hour retail
import/export series (`_spot_retail_rates`: `rrp × multiplier + adder`, clamped per 5-min
interval), and prices that plan's LP path and no-battery path from it. Falls back to the
estimate bands for any hour with no RRP (pre-recorder-retention, ~90 days; or `aemo_nem`
absent).

The **bill breakdown** for a spot plan collapses to a single *"Spot import (period average)"*
usage line and a single *"Spot feed-in (period average)"* credit line — each the period
total at the c/kWh that actually resulted — rather than the dozens of one-off rate-bucketed
lines a per-hour-varying rate would otherwise produce (nothing on a real Amber bill looks
like that). A quiet `spot_note` says the plan is variable-rate. The per-hour rate *shape*
is on the new **"Average hourly price"** chart in the plan card (`renderRateChart` in
`grid-lens-card.js`): buy-rate and sell-rate polylines in c/kWh across the day, with a zero
line when the spot export price goes negative. Shown for any plan whose rate moves more
than 2c across the day (spot and TOU), sitting just below the existing "Average hourly cost"
(spend/income $) chart. The chart's rate values are the true per-interval rate the plan
priced against that hour of day (averaged across the whole comparison period), not
`cost/kwh` — the latter is 0 in any hour the LP didn't happen to import/export, which for a
battery-covered plan is roughly half the day and left one side of the chart full of gaps
(2026-09-05, found because the buy line looked broken next to a "working" sell line — same
derivation, just gappier on the plan being viewed).

**Spikes callout** (2026-09-05). The hourly charts above are hour-of-day *averages* across
the whole comparison period, so a single spike day is diluted into ~30 days' worth of the
same hour and becomes visually invisible — even though the ranked total and the LP's
dispatch already fully capture it (confirmed by inspecting the raw, un-averaged schedule:
the optimiser discharges to its max rate and drains SOC to floor specifically in the
highest-rate hours). A **"⚡ Spikes (>2× normal price)"** list under the price chart surfaces
these explicitly: real historical intervals where a spot plan's import or export rate
cleared 2x that direction's own period *median* (median, not mean, so the threshold isn't
dragged up by the very spikes it's meant to catch), detected on the raw LP schedule so the
date/rate/kWh/$ shown are what actually happened — not an average. Shows direction (buy /
sell / both), rate, the $ actually captured that hour (can be $0 — the battery only has so
much energy, so the optimiser may have held it for an even better hour instead, and the list
says so honestly rather than implying every spike was monetised), and when. Export spikes
dominate the list under a strict 2x rule: export tracks the wholesale price almost 1:1 (a
small subtracted fee), so a wholesale spike shows up near-proportionally, while import
carries a large fixed adder (network + environmental + fees + margin) on top that dilutes
the same spike's *ratio* relative to the higher baseline — a property of retail tariff
construction, not a detection bug. Only computed for spot-priced plans; capped at 25, top 6
shown with a count. `plan_calculator._calculate_plan_cost_with_battery_optimization`
("Spikes" comment) / `renderSpikes` in `grid-lens-card.js`.

**"How the optimiser runs this plan" summary** (2026-10-16). Under each plan card's bill
breakdown in the flat view, a short bullet list generated from that plan's own LP
`hourly_profile`: when it grid-charges the battery (and at what kWh-weighted buy rate),
when it discharges (and the buy rate it coincides with — not "avoids", since discharge can
also be exported), how much it exports and when (at the sell rate actually met), and when
flexible loads are scheduled. Windows are contiguous runs of hours carrying ≥15% of that
flow's peak hour (absolute floor 0.05 kWh), a single quiet hour bridged, joined across
midnight, at most 3; a flow under 0.3 kWh/day is omitted. Footer says it's a typical day,
not a schedule. Shown only when `details.optimization` exists (an LP ran) — the current plan
outside a what-if, and the no-battery SIMPLE path, have actual-usage profiles with no
dispatch to describe, so no box. Not shown on multi-period (bill-boundary) cards: those carry
no hourly profile. `_renderDispatchSummary` in `grid-lens-card.js`.
- **Replaced** the old static per-plan `strategy` text (DB column `plans.strategy`, shown as
  "📋 Optimisation Strategy"): hand/AI-written on 43 of 771 current plans during early
  onboarding, it quoted rates that went stale on every price update (nothing in `prd_sync`
  maintains it; `engie_vpp_advantage_ea011`'s claimed identical peak and off-peak rates), gave
  battery advice regardless of install, and every real caveat in it (VPP auto-dispatch,
  pooled caps, PEA, sign-up credits) already lives in a structured field, `notes` or
  `vpp_note`. **The column is deprecated, not dropped** — still served/imported and in the
  editor; don't populate it for new plans. Still read by the legacy 4-plan
  `optimization_notes` metric sensor (`PLAN_ID_TO_KEY`, `__init__.py`).
- **DST (fixed 2026-10-16).** Hour-of-day bucketing used to be `(start hour + index) % 24`,
  filing every hour after a DST transition one slot off (ZeroHero's free 12–3pm import
  averaged ~10c). LP schedule steps now carry `local_hour`/`local_dow`, stamped from the masks
  the LP was priced against; `day_profile`, the demand-peak fallback scans and
  `get_display_breakdown` read those, never the step index.
- **Time zone (2026-10-16).** Every tariff-window lookup, plan-version effective date and
  hour-of-day profile is read in **HA's configured time zone** (Settings → General), via
  `retailer_plans.local_tz()` — never a hardcoded zone. It used to be `Australia/Sydney`
  everywhere, which read every TOU window an hour late for half the year on a QLD install
  and 2–3 hours off in WA. Falls back to Sydney only where HA isn't importable (standalone
  tests). `tests/test_local_tz.py` also fails if a `ZoneInfo("Australia/...")` reappears
  outside the helper. Open: `_build_plan_hourly_profile` still prices the current plan's
  profile against one mid-period sample date.

**Bill breakdown mirrors a real retailer bill, on purpose.** The "our bill breakdown" card
(`grid-lens-card.js`) orders and labels its rows to match how an Australian electricity bill
actually reads — fixed charges (supply/subscription/demand/controlled load) first, usage
charges next, feed-in/export credits next (one line **per tariff tier** — a capped
"top-up" rate separate from the base feed-in rate, and two tiers that merely happen to share
a c/kWh still rendered separately; via `_compute_bill_items`'s `fit.lines`, built the same
way as `energy_lines` and keyed by tier, not rate value — see "A bill line is a TARIFF TIER"
below), bonus/conditional credits last, then the total. The
point is letting a customer tick GloBird-ZEROHERO-style output off against their actual PDF
bill line by line to verify the product is pricing them correctly — don't reorder or
re-blend sections without checking against a real bill sample first (see CLAUDE.md).

Both the closing summary **and every itemised row** (added 2026-10-12) show their amount
ex-GST as well as inc-GST, because retailers split this two different ways — some itemise
ex-GST and add GST as a separate line/row, others (like us, natively) fold GST into every
line and print only the inc-GST figure. Showing both means the reconciliation works either
way, instead of only matching bills that happen to lay it out the way we do:
**GST only applies to what's actually purchased from the retailer** — energy, supply,
subscription, demand, controlled load (`gross_charges`). FiT, VPP participation credit, PEA
and conditional credits are reductions paid *to* the customer, not a taxable supply, so they
carry no GST component and are subtracted at face value (found/fixed 2026-10-13 — the first
cut of this feature wrongly derived `gst_included` from the post-credit `net_total`, which
silently taxed every credit too).
- **Summary**: **Subtotal (ex. GST)**, **GST (10%)**, **Total (inc. GST)**.
  `_compute_bill_items`/`_compute_multi_segment_bill_items` in `plan_calculator.py` expose
  `gst_included` (`gross_charges / 11` — GST on the purchased lines only, not on
  `total`/`net_total`) and `total_ex_gst` (`total` minus that `gst_included`).
- **Per-row (GST-bearing lines)**: supply, subscription, demand, controlled load, energy
  lines lead with the ex-GST figure, with a small "incl. GST $X.XX" line underneath
  (`.amount-secondary`) — ex-GST first since that's the figure most retailer bills itemise
  per line, with GST added as a separate row/total. This is pure display arithmetic in the
  frontend (`amount / 1.1`), not a backend field per line — GST is a flat 10%/(1/11) addition
  on every one of these amounts by construction (see that docstring), so no new per-line data
  is needed. `_dualAmountHtml` in `grid-lens-card.js` (mirrored as `fmtDual` in the legacy
  `www/index.html` preview page).
- **Per-row (credits — no GST)**: FiT lines, VPP credit, PEA credit/breakdown, and
  conditional credits are payments *to* the customer, not a taxable supply, so there's no
  ex-GST/incl-GST split to show for them. These show only the one figure, on the 2nd line
  (`.amount-secondary`, same styling as the "incl. GST" sub-line) so it still lines up
  vertically with every other row's figure, with no "GST" wording attached.
  `_amountHtmlNoGst` in `grid-lens-card.js` (mirrored as `fmtNoGst` in `www/index.html`).

⚠ **Gotcha — LP-path FiT tiers bucket by the free/over-cap split, not the blended rate**
(fixed 2026-09-04). For an alternative (LP-scored) plan with a daily-capped FiT (EA
BatteryEase: 8c first 10 kWh/day, 3c beyond), the solver reports a *blended* per-step
`export_rate` for whichever hour the day's cap boundary falls in, and that crossover lands
in a different hour with a different free/over ratio every day. Bucketing `fit.lines` by
`round(export_rate, 4)` therefore fragmented the FiT into a handful of one-off "Solar
Export" lines at rates printed on no real bill. `_compute_bill_items`'s LP branch now
buckets each step's `export_cap_free_kwh` / `export_cap_over_kwh` at their explicit
free/after-cap rates (exactly as the import `energy_lines` LP branch already did), and folds
`opt_result['cap_labels']` into the FiT label map so the post-cap line reads
"… (after N kWh/day)" instead of a bare "Solar Export". The two tranches still sum to the
solver's own per-step `export_credit`, so the total is unchanged. See the checklist entry.

⚠ **Gotcha — a structured cap plus a cap hint in the label text doubles up** (fixed
2026-09-04). Both label paths (`build_rate_caps` for the LP breakdown, `_split_capped_kwh`
for actual-usage) compose "`<label>` (first N kWh/day)" / "(after N kWh/day)" from the
row's `daily_cap_kwh`. When the stored `label` *also* carries a human-written hint —
"Solar Feed-in Tariff (first 10kWh/day)" — the result was "…(first 10kWh/day) (first 10
kWh/day)". `cap_label_base()` (in `retailer_plans.py`) now strips a trailing
"(… kWh …)" parenthetical from the base label before either path composes its tier labels;
it only runs where a cap is known present, so a TOU time-range like "Peak (3pm-9pm)" (no
"kWh") is left intact. This is a display-layer fix — the underlying plan data is untouched,
so a label like BatteryEase's is still worth tidying in the editor, but no longer has to be.

**Gotcha — capped-rate labels, now direction-scoped.** Label the free tier and the
after-cap tier explicitly; a rate-value-keyed label dict silently merges on collision if two
different tiers land on the same numeric rate — including *across* import and export (e.g.
GloBird's 0c import Free Window and 0c export No-Feed-in window). `_compute_bill_items` uses
separate `cap_labels` (import) and `export_cap_labels` (export) dicts for exactly this
reason — don't merge them back into one shared dict. See the checklist entry.

**A bill line is a TARIFF TIER, not a rate value** (fixed 2026-11-11). The same collision
class as the gotcha above, but in the *bucketing* rather than the labelling, and it dropped
whole windows off the bill rather than just mislabelling them. `_compute_bill_items` used to
bucket `energy_lines`/`fit.lines` by `round(rate, 4)`, so two tiers of one plan declaring the
same c/kWh collapsed into a single rendered line, labelled with whichever tier the dict saw
last. Found against the owner's real AGL bill: **AGL Battery Rewards declares three feed-in
tiers — 28c evening peak (5-9pm), 3c morning peak (7-8am), 3c off-peak (8am-5pm and
9pm-7am) — and AGL's own bill prints all three.** We rendered two, and the surviving 3c line
read "9pm–7am", so the daytime export window was simply absent from the breakdown. The same
defect existed on the import side for any plan whose shoulder rate equals its off-peak rate
(reproduced: a 22c Shoulder 7am-5pm and 22c Off-peak 9pm-7am rendered as one
`Shoulder … 9pm–7am` line with both windows' kWh).

**The money was never wrong** — equal-rate tiers price identically, so the summed total
always matched. The *line* was wrong, which is the thing that matters here: a line that
under-describes its own window can't be ticked off against the retailer's PDF, which is this
card's whole job.

Buckets are now keyed `(tier_label, round(rate, 4))` — `tier_key()` /
`tier_label_and_range()` / `sorted_tier_keys()` in `plan_calculator.py`, plus
`tier_time_ranges()` / `declared_tier_keys()` in `retailer_plans.py` (`rate_time_ranges()`
survives as the rate-only fallback). Consequences for anyone touching this area:

- `_split_capped_kwh` returns **triples** `(rate, kwh, tier_label)`, not pairs.
- Tier identity for an **LP schedule** step comes from `_lp_step_tier_resolver`, which asks
  the plan which rate definition was in force at the step's own `local_dt` — a new step
  field, stamped alongside `local_hour`/`local_dow`, because a seasonal window needs the
  date and a bare elapsed-hour index drifts across DST. A step whose rate matches no tier
  (`blended_hour_rate` averaging two half-hour rates across a window edge) stays
  **unlabelled** and falls back to the old rate-keyed lookup rather than borrowing a
  neighbouring tier's name.
- `energy_lines` still renders a zero line for an **import** tier the period never used
  (`declared_tier_keys`, preserving what the rate-keyed `get_display_breakdown()` probe
  already did). `fit.lines` deliberately has **no** equivalent: it comes only from buckets
  holding real export, because a bill doesn't print a feed-in window you never exported
  into, and seeding would manufacture a `0.00 c/kWh × 0.0 kWh` row on every plan carrying
  an explicit 0c "no feed-in" tier (all export bucketing guards on `rate > 0`, so such a
  tier never gets a bucket). AGL needs no seeding anyway — its morning window carried
  0.292 kWh; tier keying is what stops that merging into the off-peak line.
- ⚠ **Still outstanding, pre-existing and unrelated to the above:** the *hourly fallback*
  export path (no 5-minute data **and** no sub-hourly archive entry for that hour) is not
  cap-aware, so a capped FiT prices entirely at its pre-cap rate there. Verified identical
  before and after this change. Rare on a live install — it only fires for history
  predating the archive.

⚠ **Gotcha — a `VersionedPlan` bill spanning a retailer price change** (fixed 2026-09-04).
When the comparison window straddles a plan's `effective_from` boundary (two `/plans/history`
versions overlap the period), the date-aware LP correctly prices each hour at whichever
version was in force — so the schedule carries rate values from *both* versions. But
`_compute_bill_items` discovers rate→label mappings from `plan.get_display_breakdown()` /
`get_import_rate_defs()` / `get_export_rate_defs()`, and `VersionedPlan` used to return only
`self._latest` for all three. A rate value unique to the superseded version then matched no
label and rendered as a bare **"Energy"** / **"Solar Export"** usage line (real case:
`globird_solarplus`, Off-Peak 31.13c→28.05c on 2026-08-12 — the old 31.13c hours showed as
"Energy"). Those three methods now return every version's tiers, with a
`" (until <date>)"` / `" (from <date>)"` suffix on non-current ones (`_eff_suffix` /
`_all_rate_defs` in `retailer_plans.py`), and `get_display_breakdown` injects a zero-kWh
label anchor for any import tier only an old version had. Current-version labels still win on
a shared rate value. Consequence: a plan that changed rates mid-period now shows two lines
for the same tier at its two rates (e.g. "Off-Peak (until 12 Aug 2026)" 31.13c *and*
"Off-Peak" 28.05c) — which is how a real bill spanning the change reads. Other affected
plans: `energyaustralia_solar_max` (flat→3-rate TOU on 2026-08-17), `engie_solar_energy_plan`,
`arc_energy`, `flow_power_flow_home` (export label changed), `red_energy_living_energy_saver`.

**"Exclude Greedy Consumption" checkbox (added 2026-08-30).** In the Plan Comparison
toolbar (`grid-lens-card.js`, next to the retailer filter), **unchecked by default**. When
checked, each deferrable device's `daily_kwh` target — the number fed to the LP when
scoring *alternative* plans, `sensor_total / days` in `plan_calculator._get_deferrable_data`
— has its tracked Greedy Consumption energy (§7) subtracted first, via
`calculate_plan_costs(..., exclude_greedy=True)` → `?exclude_greedy=true` on
`/api/grid_lens/plan_stream` and `/plan_data`. Rationale: Greedy Consumption (§7)
opportunistically runs a device whenever the *current* plan makes energy momentarily free;
left in, that inflated average gets re-asked of every alternative plan as if it were
unconditional need, silently favouring whatever plan created the free windows the device
exploited. **Deliberately does not touch**: the current plan's own actual-bill total (always
real metered usage — see the previous entry), or the `combined`/base-load series used for
the non-deferrable "other load" hour-of-day average (that must keep reflecting real physical
energy flow regardless of *why* a device drew power). Has no effect on a period predating
the tracker (§7's "no retroactive data" caveat) — expected, not a bug.

**Partial final day is held to its prorated target (fixed 2026-10-16).** The LP normally
relaxes a horizon's last, shorter-than-24h day-chunk to a "≤ target" cap (right for the
rolling advisory plan — the next replan sees the rest of that day). Plan comparison solves
fixed history with no next replan, so that relaxation let the LP schedule *zero* deferrable
energy for the final partial day — and a today-only range is nothing but that chunk, so
every alternative plan showed no deferrable consumption while the current plan (actual
metered data) did. `plan_calculator` now passes `relax_truncated_day=False` to
`optimize_hourly_schedule`; the advisory planner keeps the default (`True`).

**"Excludes Greedy Consumption" hazard stripe (added 2026-08-30).** While the checkbox
above is checked, every *alternative* plan's card (never the current plan) shows a
diagonal-stripe banner under its hourly charts (`grid-lens-card.js::_greedyStripeHtml`),
flagging that its profile/total are the adjusted estimate described above rather than this
household's literal usage on that plan. Purely presentational — no new data or config.

**Chart colour palette (re-picked 2026-08-30).** Every chart-series colour in
`grid-lens-card.js` (household/solar/buying/selling/spend/income/SOC + the per-device
`DEVICE_COLORS` rotation) and in `grid-lens-chart-common.js`/`grid-lens-power-chart-card.js`
(the Power Flow view's `--defer1-4`/`--free-spill`/`--free-import`) was re-validated with
the dataviz skill's `validate_palette.js` (OKLab CVD deltaE, `--pairs all`) after a user
report of near-duplicate colours on both pages — see `GRIDLENS_CHECKLIST.md` 2026-08-30 for
the specific clashes found (a literal hex duplicate, a red-vs-green pair only 1.2 ΔE apart
under deuteranopia) and the handful of pre-existing, lower-severity gaps left as documented,
accepted limitations rather than cascading the redesign into cross-card-shared anchors.

**Plan-data fetch resilience (added 2026-09-03).** All three call sites that pull the
API's `/plans` payload — `GridLensCoordinator`, the `/plan_stream` SSE view and the
custom-range branch of `/plan_data` — go through `plan_cache.py::async_fetch_plans`. It
persists the last good payload per config entry (`.storage/grid_lens_plan_cache_<entry>`)
and, on a failed live fetch (a Cloudflare 502 while the API LXC redeploys is the usual
one), serves that cache for up to `CACHE_MAX_AGE` (14 days) instead of an empty list — a
slightly stale list still resolves the plan the user holds, which is what unblocks the
optimiser and advisory mode. A `402` (ended subscription) is never served from cache.
`GridLensCoordinator` also now sets a **dynamic `update_interval`** each run
(`_adjust_refresh_cadence`): a 12 h heartbeat when healthy so plan data self-heals even
though the `calculate_period` service is gone, and a 10 min retry while the configured
plan can't be resolved or only came from cache. If the configured plan slug is missing
from a *non-empty* list (a "mapped plan not served" problem, not an outage) it raises a
distinct persistent notification rather than retrying silently. `AdvisoryCoordinator`,
which depends on the main coordinator's `plan_data`, nudges it via
`async_request_refresh` (rate-limited to `MAIN_KICK_INTERVAL`, 5 min) whenever it can't
get a current plan, instead of spinning on `WAITING_INTERVAL` until an unrelated refresh
happens. Background: 2026-09-03, downstream of the gridlens-api boot-race incident, a
single startup 502 left `current_plan_name` `None` and advisory mode stuck "waiting" for
hours — see `GRIDLENS_CHECKLIST.md`.
**Files:** `plan_cache.py` (new), `__init__.py` (`GridLensCoordinator`), `advisory/coordinator.py`.

**"What if?" hypothetical battery/solar sizing (added 2026-09-23).** A collapsible panel
in the Plan Comparison toolbar (`grid-lens-card.js`, next to History) with two inputs —
battery size in kWh and solar production as a % of the household's real measured
production — plus "No solar or battery" (0/0) and "My current setup" presets. Answers
"what would my bill look like with a bigger/smaller/no system", including 0 kWh battery
and 0% solar to see the household's cost with neither.

**Solar is scaled, not re-simulated**: the real measured solar series is multiplied by
`solar_pct / 100` (0% = none, 100% = unchanged, 200% = double) — a production-scaling
approximation, not a panel-physics model, so it doesn't account for inverter clipping or a
differently-oriented array. **Battery is a fresh hypothetical `BatteryOptimizer`**: its
charge/discharge rate scales proportionally from the household's real configured rates
when a real battery exists, or defaults to a conservative 0.5C when it doesn't (e.g.
simulating a battery on a solar-only or no-battery-no-solar household).

⚠ **The one deliberate exception to "the current plan is never run through the LP"**
(the invariant documented earlier in this section). A hypothetical battery/solar size has
no real meter data to price against, so when either override is active, the plan the
household is actually on is priced through the exact same LP/simple path as every
alternative — the response's `whatif: {battery_kwh, solar_pct}` field (`null` when no
override is active) tells the frontend to render the hazard-striped "hypothetical, not
your real bill" banner instead of the normal actual-bill treatment. Multi-segment
plan-switch-history pricing (the `periods` construction) is bypassed for the same reason —
a what-if request always renders as a single flat comparison over the whole window.

**Files:** `plan_calculator.py` (`calculate_plan_costs`'s `whatif_battery_kwh`/
`whatif_solar_pct` params — see its docstring for the full mechanism, including how the
instance's own `battery_optimizer`/`has_battery` are temporarily swapped for the pricing
loop), `__init__.py` (`PlanDataView`/`PlanStreamView` — `?battery_kwh=`/`?solar_pct=`
query params on both `/plan_data` and `/plan_stream`; `battery_kwh`/`solar_pct` alone,
with no date range, still forces the on-the-fly recalculation branch rather than serving
stale cached real data mislabeled as a what-if result), `www/cards/grid-lens-card.js`.

---

### 1h. Comparing a household from its paper bill (2026-10-25)

**What it is.** The Plan Comparison page gains a **data source** selector. `My data` is
the recorder, unchanged and the default. Pick an uploaded **bill** instead and the whole
page — ranking, bill breakdown, hourly charts, the What-If panel — runs off a
reconstructed half-hourly model of a household that has never installed Grid Lens. The
motivating case is "my relative sent me their quarterly bill, could they do better, and
should they buy solar and a battery?".

**Why it is one selector and not a second feature.** Every energy series in a comparison
arrives through one method, `PlanCalculator._get_usage_data`. Setting
`calculator._usage_source` replaces the recorder for all of them; everything downstream
is untouched and does not know the difference. Nothing else in the comparison changed.

**The honesty machinery, which is most of the design.** A bill is a *sum*, not a
*shape*, and battery value is almost entirely a shape question.

- **The bill must reconcile before it is accepted.** Every line is kWh x rate, every
  period the sum of its lines, the bill the sum of its periods. A parse that does not
  reproduce the printed amounts is rejected (HTTP 422, with the failing figures). This is
  mechanical, not a confidence score — a parse that invents a feed-in rate looks exactly
  like a correct one.
- **PV size is not identifiable from a bill.** Every system from ~3.6 kW to ~12 kW fits
  the test bill's import *and* export registers to within 0.5%, each with a compensating
  daytime load share — and a 10 kWh battery's annual saving spans a factor of 2.5 across
  that range. Entering the inverter's kW rating collapses it. Leaving it blank is allowed
  and the banner then shows the **range**, not a midpoint dressed up as an answer.
- **Load archetypes, run and compared, not one hardcoded night curve.** `evening_peak`,
  `daytime_occupied`, `shift_worker`, plus a `flat` control whose job is to bound the
  spread. For a household with **no** solar the import total is identical whatever hour
  the energy was used, so the shape is unconstrained by the bill and the banner says so.
- **Plans a bill cannot price are refused with a stated reason, never priced on missing
  data.** A plan priced on data a bill cannot supply does not drop out of a ranking — it
  tops it. Refused: other distributors' plans, market-linked plans (no AEMO spot series),
  demand tariffs (peak kW, which kWh totals destroy — *unless* the uploaded bill is
  itself a demand bill, which prints the peak), and plans holding no controlled-load rate
  for a controlled-load household.
- **The baseline is the printed bill**, not a re-derivation of it
  (`PlanCalculator.baseline_total_override`). Better on principle, and it was once
  necessary: before the CL data landed, the bill's own plan was usually one of the plans
  we held no CL rate for, so it got refused along with the rest.
- **The bill cross-checks our plan data, and a disagreement excludes the plan**
  (`bill_source.plan_data_drift`, surfaced as `bill.plan_data_check`). An uploaded bill
  is the *only* external check this product ever gets on its own plan data: everywhere
  else our rates are verified against CDR PRD, which is to say against themselves. But
  for the one plan the household actually holds, the bill prints the rates the retailer
  really applied. So we compare them — our stored rate against the bill's **latest** rate
  period (our data holds one current rate set; a bill spanning a 1 July reset prints two,
  and averaging them compares a current rate against a blend of old and new). Beyond
  1.5% / $0.0015 the plan is **excluded with both figures named**, because that row is
  labelled as the plan you are on: a wrong number there reads as "Grid Lens thinks I pay
  $X" and mis-states every saving measured against it. Which side is wrong is not
  adjudicated — our data may be newer than the bill, or the household may hold a legacy
  discount the retailer no longer publishes under that plan name. **Live finding
  2026-10-26:** on the Endeavour test bill our rates for
  `origin_go_variable_ongoing_single_endeavour` priced the household's own 92 days at
  $807.81 against a printed $676.78, reported as "+$131.02 vs current" with nothing in
  the output saying so. An earlier revision of this bullet explained that gap away as
  "the supply charge rose after the billed period" — **that was wrong**, and believing it
  is what let the discrepancy ship: the PRD record for that plan carries product code
  `E_GOVAROG_8PC_VAR_ENDEAVOUR_CP_260701`, i.e. the *same* 1 July 2026 price set the bill
  was charged under, and the gap is not confined to supply (+16.5% supply, +15.7%
  general usage, +19.5% controlled load, both sides GST-inclusive). Unresolved — see
  `gridlens-api/docs/OPEN_ITEMS.md`.
- ⚠ **A bill's window is display-only — it must never become the household's own date
  range** (fixed 2026-10-26). `_setSource` deliberately sends no dates for a bill run,
  because the backend forces the bill's period; the response's `start_date`/`end_date`
  then landed in `_updateDatesFromData`'s "no dates requested, adopt what came back"
  branch, which writes `_startDate`/`_endDate` **and the `epc-date-start`/`epc-date-end`
  localStorage keys the live source reads back**. So looking at one uploaded bill
  silently replaced the household's saved range with the bill's quarter, and switching
  the selector back to `My data` kicked off a 93-day live comparison nobody asked for —
  ~620 LP solves, 228s measured end-to-end, which with the progress bug above (see §1's
  periods section) presented as "the dashboard is not loading". The bill's window now
  goes to its own `_billStart`/`_billEnd`, which only the (disabled) pickers read while a
  bill is selected. Note this persists per browser: an install that hit the old behaviour
  keeps the bill's dates in localStorage until the range is changed in the UI once.
- **Everything is tagged MODELLED** and the banner carries the assumptions in force, the
  model's residual against both registers, and the one-season caveat (a single bill is
  one season; a battery sized on a winter quarter is wrong for summer).

**Controlled load is the scenario axis** — the question the feature exists to answer. On
the test bill it is **56% of consumption**. Three positions, all priced as a *package*:

| scenario | tariff for that energy | CL supply charge |
|---|---|---|
| as billed | the plan's controlled-load rate, overnight | charged |
| moved to the main circuit, run midday | the plan's general rate at those hours, competing with PV | dropped |
| moved to the main circuit, still overnight | the plan's general rate overnight | dropped |

The third is a control: strictly worse than today, there to split any benefit into
re-wiring versus re-timing. The move is modelled as a **declared controlled-load device**
on the synthetic entry, so no new LP or pricing machinery was needed. Moving it loses the
cheap CL rate (+$668/yr on the test bill before any offset), drops the CL daily supply
charge, and gains the ability to soak up solar — all three are in the delta, and the
element's kW rating caps how fast the energy can be absorbed (a window too short is
widened, with a warning).

**The controlled-load data gap, and the opt-in that works around it.** A plan we hold no
controlled-load rate for cannot price a CL household, so it is refused rather than priced
wrongly. On Endeavour that used to mean **1 comparable plan out of 178** — the
household's own plan among the refused.

Mostly fixed in the plan data as of 2026-10-26: retailers submit controlled load as a
*separate* offer of the same name, and that rate is now carried onto the plan we serve,
which took Endeavour from 4 plans holding a CL rate to 93, and the same bill from **1
comparable plan to 90 with no assumption at all**. Ausgrid, Essential and Energex are
still to come (`gridlens-api` OPEN_ITEMS.md).

Where a rate still isn't available, the banner offers to carry **one assumed CL rate**
(pre-filled with the rate the household is already paying, which they can check on their
own bill) onto plans that have none. **Off by default.** Every bill line it touches is
labelled "(assumed rate)" and carries `rate_assumed: true`; the plans involved are listed
in `cl_assumed_plans`. It is a labelled workaround, not a substitute for the data.

**Privacy.** Bills live in a local HA `Store`, never the API. The uploaded document is
never persisted. `BillFacts` has **no field** for a name, supply address, NMI, account
number or payment reference and **rejects** any key it does not recognise, so an
over-eager extractor has nowhere to put them rather than us filtering afterwards.

**PDF → figures (built 2026-10-29).** The "Add a bill" panel has a file picker ahead of
the JSON textarea: upload a PDF and `BillPdfExtractView` forwards it (multipart, in
memory, never written to disk at either end) to `gridlens-api`'s `POST /bills/extract`
(`app/bill_extract.py`), which runs `pdftotext`/`tesseract` **in-container** (unlike the
retailer-fact-sheet pipeline this mirrors, which SSHes to a GPU box only because *that*
tool's own container has no PDF tooling — this API container is glibc-based and installs
`poppler-utils`/`tesseract-ocr` directly) and then a handful of grounded LLM calls against
the same idle-GPU-box Ollama the fact-sheet pipeline uses (local model only, never a
third-party AI API — see `PRIVACY_DATA_INVENTORY.md`). Every numeric field must carry a
quote that literally appears in the extracted text, and for a number, the number must
appear inside that quote (`_grounded`/`_grounded_numeric`, ported from
`verification/prd_sync.py` — the same hallucination guard that's already caught two real
fabricated-rate incidents on fact sheets). A field that fails this is left blank in the
pre-filled JSON, with the quote it couldn't verify shown separately so the user can check
the bill and fill it in by hand — never guessed. Capped at 2 rate periods per bill (the
common case); a bill with more mid-cycle price changes needs manual JSON entry. The "paste
JSON" box and "Insert example" button are unchanged and still work standalone — PDF upload
is additive, not a replacement. No new entitlement: same `require_api_key` as every other
`/plans*` endpoint.

**Entities:** none. **Config:** none — nothing to configure, the selector appears once a
bill is stored, so the dashboard seed is unaffected.

**Endpoints:** `GET/POST /api/grid_lens/bills`, `PUT/DELETE
/api/grid_lens/bills/{bill_id}`, `POST /api/grid_lens/bills/extract_pdf` (proxies to
`gridlens-api`'s `POST /bills/extract`), and `?source=bill:<id>&scenario=<id>` on
`/api/grid_lens/plan_calc/start`.

**Files:** `bill_model.py` (pure stdlib — schema, self-check, archetypes, solar geometry,
calibration, scenario synthesis), `bill_source.py` (`BillUsageSource`, `SyntheticEntry`,
`BillGates`), `plan_calculator.py` (`_usage_source`, `plan_filter`, `cl_rate_fallback`,
`baseline_total_override`), `__init__.py` (`BillsView`, `BillItemView`,
`BillPdfExtractView`, the `?source=` branch of `PlanCalcStartView`), `retailer_plans.py`
(`PlanFromData.network`), `www/cards/grid-lens-card.js` (`renderBillsPanel`,
`renderBillBanner`). API side (private repo): `gridlens-api/app/bill_extract.py` (text
extraction, LLM client, grounding guard), `app/bills.py` (the endpoint).
Design: `gridlens-api/docs/BILL_UPLOAD_COMPARISON_DESIGN.md`.
Tests: `tests/test_bill_model.py`, `tests/test_bill_source.py` (the latter reproduces a
real issued bill to $0.00 from the reconstruction), `gridlens-api/tests/test_bill_extract.py`
(grounding guard + extraction assembly, mocked LLM).

---

## 2. The optimiser (layer 2 core)

**What it does.** A linear/mixed-integer program over a 72-hour horizon at 30-minute
resolution that decides, for every slot: battery charge/discharge, grid import/export, and
how much of each deferrable device's daily energy budget to run. Objective: minimise net
cost (import cost − export credit − conditional credits), subject to battery capacity/rate/
SOC limits, per-device availability masks, and daily energy requirements.

**Files:** `battery_optimizer.py` (the LP itself), `advisory/planner.py` (wraps it, turns a
solved schedule into a dispatch plan + trajectory), `advisory/forecast.py`,
`advisory/rates.py`, `advisory/load_history.py`.

**Solver chain:** scipy `linprog`/`milp` → PuLP/CBC → greedy.

**scipy IS HiGHS.** `linprog(method="highs")` and `optimize.milp` both use it, with no
external binary. A second hand-rolled `highspy` path (`_lp_highspy`) existed until
2026-08-22 and was **removed, not repaired**: it was a parallel route to the same solver,
carrying its own copy of the model that had drifted from the real one, and it had been
raising `AttributeError` on every call for months. Don't reintroduce one —
`tests/test_import_bound.py` guards against it.

**Only the scipy path is complete.** `_lp_pulp` is battery-only: no deferrable loads,
demand charges, capped rates, conditional credits, min-export price or soft terminal SOC,
despite accepting a `deferrable_loads` argument and ignoring it. `_lp_optimize` gates on
every one of those and refuses PuLP outright for a deferrable horizon, so a fallback can
never quietly answer a different question than the one asked. **Do not relax that gate.**

**The greedy fallback also models no deferrable loads** (`_greedy_optimize` takes no such
argument). Any solver failure therefore doesn't just cost optimality, it changes the
question being answered — which is why a solve reaching greedy is worth investigating, not
tolerating. Check `solver=` in the log: `lp/scipy` or `lp/scipy-milp` is healthy.

**Grid-import bound (`_import_bound`).** The per-slot import ceiling, doubling as the
conditional-credit big-M. Must be sized from real demand — peak net load + all deferrable
draw + battery charging + 50% — because the energy-balance row is an equality and a bound
below genuine need makes the model **infeasible**, not merely suboptimal. Until 2026-08-21
it was derived from the battery's power rating alone, so a 5 kW/5 kW battery capped import
at 20 kWh/h and any bigger hour made every plan unsolvable. Kept finite: an unbounded import
lets a plan with FiT above its import rate farm unlimited arbitrage.

**Notable modelling decisions** (each has a checklist entry with the reasoning):
- **Peak-demand shaving** — on a demand tariff the LP adds a peak-kW variable `P`,
  constrained `P ≥ grid import` in every in-window slot and priced in the objective, so it
  discharges the battery / shifts deferrable load out of the window to lower the peak. Two
  refinements for the **rolling** advisory horizon (a demand charge is billed on the single
  highest in-window demand over the whole *billing month*, not per horizon):
  `demand_peak_kw_month_to_date` (from the import sensor's hourly stats since the 1st)
  becomes a floor on `P` — no point shaving below a peak already locked in this month — and
  `demand_days_remaining` (calendar-month assumption) prices `P` at `rate × days-left`, the
  true marginal cost of setting a *new* peak. For a **legacy** (network-level) demand
  charge both default to 0, which is exactly right for plan comparison: that path solves
  one LP over the whole period, so the objective's `rate × n_days` fallback is already the
  exact bill. For a **`demand_periods`** plan the comparison path instead passes
  `demand_days_remaining` = the number of in-season days the horizon actually covers (so a
  charge that only applies ~5 months/yr isn't priced over all 365), and `demand_rate` = a
  day-weighted blend of the covering periods' rates; the LP's single `P` var is unchanged.
  The **rolling advisory** path (`advisory/coordinator.py` `_demand_inputs`) is
  `demand_periods`-aware too: the per-slot mask uses `PlanFromData.demand_period_covers`
  (season, window, day), `demand_rate` is the covering periods' blend over in-window
  horizon slots, and the peak var is priced over `min(days left in the billing month, days
  left in the active season)` (`advisory/demand.py` `days_to_season_end`). The result
  carries a `demand` summary.
- **Soft terminal SOC** — energy left in the battery at horizon end is valued at the
  horizon's mean export rate, instead of a hard "return to starting SOC" constraint. Kills
  the phantom end-of-horizon charge burst without enabling fake arbitrage.
- **SOC reward** (`0.0003`) — pure LP tie-breaking so degenerate optima resolve to the
  sensible plan (bank surplus solar rather than $0-export it). Calibrated: `0.001` distorts.
- **Minimum export price** (`number.*_minimum_export_price`, user-tunable — see §7a) — below
  this price, export earns nothing *in the objective*, so the LP prefers routing surplus into
  a deferrable load or the battery. It still exports if nothing else can absorb the surplus.
  The same setting also widens Greedy Consumption's real-time export bar (§7 condition 2).
- **No-grid-charge** option — the battery only ever charges from solar surplus; blocks
  buy-low/sell-high arbitrage for users who don't want it.
- **Grid-charge hedge cap (`grid_charge_cap_kwh`, added 2026-10-15)** — a plain P50 point
  solar forecast makes the "grid-charge now as insurance against today's solar coming up
  short" decision a cliff: reproduced against the real solver with a real day's actual
  rates/deferrables, 0 kWh pre-dawn grid-charge at 100% forecast accuracy, ~9-18 kWh at
  50-70%, no proportionality to how uncertain the forecast actually was. `AdvisoryPlanner.
  _grid_charge_hedge_cap` restricts how much grid import may fund battery charge (load/
  deferrables untouched), for the pre-solar slots only, sized from Solcast's P10/P90 bands
  (`ForecastBundle.solar_kwh_p10/_p90`, same `detailedForecast`/`detailedHourly` rows as the
  main forecast): skips the hedge if P90 alone would already close the gap to the battery's
  ceiling before the next paid export window, otherwise sizes it to the P10 shortfall. A
  genuinely low-solar day (P10/P50/P90 all low together) still hedges at full strength.
  Returns `None` (no restriction, unchanged behaviour) when the forecast provider has no
  percentile bands. Caused the 2026-10-15 incident this fixes: AGL Battery Rewards grid-
  charged the home battery from ~27% to ~56%+ SOC pre-dawn, then had to dump the resulting
  midday solar glut at near-floor export rates all afternoon.
  **"Pre-solar" means genuinely pre-solar** (fixed 2026-10-23): the window loop originally
  tested only its running P50 total, which is 0 before the first slot is added, so the
  CURRENT slot always got in — every mid-day re-solve treated "now" as pre-dawn and, on a
  sunny day, pinned that slot's grid-charge allowance to 0 kWh. Harmless alone, since
  nobody wants to grid-charge at 08:00 in full sun, but it removed the only way slot 0
  could reach an active §9d export floor and took the whole LP INFEASIBLE by 269 Wh for a
  morning. The loop now also stops at the first slot with meaningful solar of its own, so a
  horizon that starts with solar already up has **no** pre-solar window and no restriction.
  Regression-tested in `tests/test_floor_feasibility.py`.
- **Deferrable devices stay in the energy balance** — `def_i` is priced via import/export
  like any other load. A past bug was double-counting them in *reporting*, not in the model;
  don't "fix" it by re-adding deferred energy to import.
- **Execution-realism filter (`dispatch_realism.py`, added 2026-09-18)** — the raw LP
  schedule assumes every scheduled kWh is actually drawn/sold; `control/executor.py`
  refuses to command a real grid force-charge or forced export below a materiality
  threshold (a real share of the slot AND above an absolute floor — see that module).
  `plan_calculator.py` now runs every alternative plan's LP schedule through the same
  filter before pricing it, so a plan's projected import/cost/savings can't include
  dispatch behaviour Grid Lens's live controller would never actually execute. Found
  comparing AGL Battery Rewards against Origin Battery Maximiser: a sub-threshold
  "top the battery up before the evening export window" sliver was being priced at
  face value. Current plan is unaffected (it's priced from actual usage, never the LP).

---

## 3. Advisory / dispatch plan (layer 2 output)

**What it does.** Publishes the solved plan so the dashboard (and the control layer) can
consume it.

**Entities**
| Entity | What it holds |
|---|---|
| `sensor.*_planned_dispatch` | **The canonical plan.** `trajectory` attribute = array of 30-min slots, each with `import_rate`/`export_rate` ($/kWh), `solar_kwh`, `load_kwh`, `buy_kwh`, `sell_kwh`, `battery_kwh`, `soc_percent`, `action`, `defer_N` per device. |
| `sensor.*_next_action` | charge / discharge / self_use. |
| `sensor.*_soc_now`, `sensor.*_planned_end_soc` | SOC tiles. |
| `sensor.*_plan_net_cost` | Net $ over the horizon under the plan. |

The `planned_dispatch` sensor also carries a `demand` attribute on a demand tariff:
`{planned_peak_kw, prior_peak_kw, rate_per_kw_per_day, days_remaining, window_slots}` —
`null` for plans without a demand charge.

It also carries **`plan_rates`** (2026-11-11): the whole published rate *structure* of the
plan in force today — every import/export tier with its time range, cap tranches and a
per-half-hour mask of when that tier is the one being charged, plus supply charge,
controlled load, demand charge and bonus credits. Built by
`retailer_plans.build_rate_card()`; rendered by the rate card popup (§6d). Rate structure
only — for the rate actually in force *now*, use `trajectory` (see the canonical price
source note below).

**`solver` and `solver_note` — how to tell a real optimisation from a fallback.** `solver`
is `lp/scipy`, `lp/scipy-milp` or `milp/cbc` for a genuine solve, and `greedy` or `none`
otherwise. `solver_note` (added 2026-10-23) is set **only on a degraded solve** — the greedy
fallback ran, or a constraint the user asked for had to be clamped or dropped to get an
answer — and holds a plain user-readable sentence; it is `null` on a clean solve.

⚠ **`status: "ok"` does NOT mean the plan was optimised.** It means the coordinator produced
a plan, nothing more. The Battery Plan card's header badge (§10) therefore keys off `solver`
and `solver_note`, not `status`: a non-`lp/` solver shows a red **NOT OPTIMISED**, a
`solver_note` alongside a real LP shows **DEGRADED**, and only a clean LP solve shows the
green **OK**. This exists because on 2026-10-23 an infeasible §9d export floor sent every
2-minute re-solve to greedy for a whole morning — which models no deferrable loads, no rate
arbitrage and no SOC floor, so the published plan skipped a 28c/kWh export window and bought
grid power overnight to hold 87% SOC — entirely behind a green OK badge. The solver name was
in the card's subtitle the whole time; nobody reads the subtitle when the badge says OK.

**Files:** `advisory/coordinator.py`, `advisory/dispatch_sensor.py`, `advisory/models.py`.

**⚠ Canonical price source.** For "what's the current buy/sell rate" in *any* Grid Lens UI,
read the dispatch sensor's `trajectory` — **not** a raw retailer price sensor. The
trajectory is what the optimiser actually priced against (conditional credits, plan-specific
rate logic, caps). Auto-discover it by scanning for a sensor whose `trajectory[0]` has
`import_rate` (`_resolvePriceEntityId()` in `grid-lens-powerflow-card.js`) — never hardcode
the install-specific slug.

**Startup behaviour.** The plan needs a battery SOC reading, which can take ~9.5 min to
arrive after a restart. The coordinator uses a dynamic `update_interval` plus a persisted
plan restore so the Battery Plan card isn't blank for 10 minutes.

---

## 3b. Immediate re-optimize on input change

**What it does.** Any user-facing write that changes what the LP plans against —
Minimum Export Price, Today Boost, an ad-hoc Charge Target, Daily Target (master or
per-device), a deferrable device's weekly schedule, or a Force On/Off/Auto override —
kicks `AdvisoryCoordinator.async_request_refresh()` immediately instead of leaving the
change to wait for the advisory's normal ~2 min tick. Both write paths (the dashboard
entity AND the equivalent `grid_lens.set_*`/`clear_*` service) trigger it, since the
hook lives in the shared store each one writes through, not in the entity/service layer
itself — see `reoptimize.py`'s docstring for the exact list of call sites
(`charge_target_store.py`, `daily_targets.py`, `deferrable_overrides.py`,
`deferrable_schedules.py`, `control/load_control_manager.py.set_override`, and
`number.py`'s `GridLensMinExportPriceNumber` directly, since it has no backing store).

`DataUpdateCoordinator.async_request_refresh()` already debounces/coalesces, so a value
changed while a run is already in flight just collapses into that run rather than
queuing a second one — callers never check "is it already running" themselves.
`AdvisoryCoordinator` passes a custom `request_refresh_debouncer` (`Debouncer(...,
cooldown=REOPTIMIZE_DEBOUNCE_COOLDOWN=1.5, immediate=True)`) rather than accepting HA's
own 10s default — at 10s, only the first of several changes made within 10s of each
other actually ran immediately; the rest silently collapsed into one trailing catch-up
run at the 10s mark (found live 2026-09-23: read as "the immediate re-optimize/optimizing
dot only works once", not a debounce cooldown). 1.5s keeps the "collapse a burst of rapid
changes into one solve" protection (a slider firing several onInput events per second)
while a normal, spaced-out change still feels immediate.

**Visual cue.** `AdvisoryCoordinator.is_optimizing` is true for the duration of an
in-flight run, pushed to listeners the moment the run *starts* (not just when it ends),
and exposed as the `is_optimizing` attribute on `sensor.*_planned_dispatch`. The Battery
Plan / status card (`grid-lens-advisory-card.js`, `compact` mode included) renders a
small pulsing dot (`.opt-dot` in `grid-lens-chart-common.js`'s shared `STYLE`) next to
the status badge while it's true, held visible for a minimum `OPT_DOT_MIN_MS` (900ms)
from whenever it last went true regardless of how fast the run actually finishes — on
this install the LP solve is sub-200ms, faster than a human can register a flash without
that forced minimum. Genuinely slower solves (larger horizons, a PuLP fallback) still
stay visible for their actual, longer duration on top of that floor.

**Status badge (`_statusBadge()`, reworked 2026-10-23).** The badge beside that dot is the
one at-a-glance "is Grid Lens actually working" signal on the dashboard, so it reports the
**solver**, not just `status` (see §3 for why `status: "ok"` is not enough):

| Badge | Colour | When |
|---|---|---|
| `OK` | green | `status: ok`, `solver` starts `lp/` or `milp/`, no `solver_note` |
| `DEGRADED` | amber | a real LP solved, but `solver_note` is set (a clamped/dropped constraint) |
| `NOT OPTIMISED` | red, filled | `solver` is anything else — `greedy`, `none`, unknown |
| `LAST PLAN` | amber | `restored` — showing the last good plan, no live one yet |
| *(status word)* | plain | `status != ok` (`waiting`, `disabled`, …) |

The solver check is an **allowlist** (`lp/`/`milp/` prefix), not a blocklist of known
fallback names, so a fallback label added later can't quietly read as OK. `solver_note` is
the badge's `title` tooltip in every degraded case.

**Files:** `reoptimize.py` (new), `advisory/coordinator.py`, `advisory/dispatch_sensor.py`,
`www/cards/grid-lens-advisory-card.js`, `www/cards/grid-lens-chart-common.js`.

**Deliberately excluded.** Toggles that don't change what the LP plans against — the
battery-control switch, a device's enable switch, the three Greedy Consumption switches,
and `GridLensModulatingMaxCurrentNumber`'s live current ceiling — don't trigger this. The
LP already plans independently of whether control is enabled (those switches only gate
*actuation* of an already-computed plan), and the modulating current ceiling narrows a
live 30s command, not an LP input.

---

## 3a. Shade correction (layer 2 input)

**What it does.** Learns a per-hour-of-day derate curve for a fixed, static solar
obstruction (trees, a neighbouring roofline) that a weather-based forecast provider has
no way to know about — it models panel geometry, weather and terrain, not a specific
household's shading. Compares the forecast provider's own live "power now" reading
against actual production (`sensor.*` configured as Solar Production in Sensors),
hour-by-hour over a trailing window, via HA recorder statistics — no external API calls.
Feeds the learned curve into the advisory layer's `ForecastProvider` (§3), so it corrects
what the battery optimiser plans against, not just a display number.

**Opt-in, off by default** — added 2026-09-23 as a general Grid Lens feature (works with
any forecast provider whose "power now" entity matches the shape below, not just
Solcast; needs both a forecast entity and an actual-production sensor configured and
trustworthy before it's safe to feed into dispatch decisions).

**Entities**
| Entity | What it holds |
|---|---|
| `sensor.*_solar_forecast_shade_corrected` | Raw forecast power × the current hour's learned factor. Attributes: `hourly_factors` (24-length, hour-of-day → multiplier), `hourly_samples` (matched-day count per hour), `raw_forecast_w`, `current_hour_factor`, `window_days`, `computed_at`, `forecast_entity_id`, `actual_entity_id`. |

**Config (Configure → Shade correction).** `shade_correction_enabled` (bool, default
off), `shade_forecast_power_sensor` (optional override), `shade_correction_window_days`
(7–90, default 30).

**Auto-discovery.** The forecast "power now" entity is found by shape, not name — any
`sensor` with `device_class: power`, `state_class: measurement`, and `estimate10`/
`estimate90` attributes (Solcast's convention; generic enough for another provider using
the same shape). Falls back to `sensor.solcast_pv_forecast_power_now` (documented
example default, only used if it actually exists) if shape-scanning finds no unique
match, then to the config override; skips setup entirely with a logged warning if
nothing resolves. The actual-production side reuses `CONF_SOLAR_SENSOR` — already
collected for every install from the HA Energy dashboard's "solar" source — rather than
inventing a second entity-resolution path.

**Learning.** Every 3h: pull `statistics_during_period` for both entities over
`window_days` (hourly buckets — `mean` for the forecast's power entity, `change` for the
actual production energy entity, since recorder's `sum` stat is a running cumulative
total, not a per-bucket delta). Bucket the ratio actual/forecast by **local hour-of-day
only** (not month×hour — this install's 90-day recorder retention isn't enough to fill a
12×24 grid with confidence); an hour needs ≥5 matched days before its factor moves off
1.0 (or its last learned value), and any single ratio is clamped to [0, 1.3] so one bad
statistics row can't dominate a median. Deliberately hour-of-day-only means precision
trades off against the recorder retention window — it re-learns as the trailing window
slides through the seasons rather than remembering last winter's curve.

**Files:** `shade_correction.py`, `entity_lookup.py` (`resolve_forecast_power_sensor`),
`advisory/forecast.py` (`ForecastProvider.shade_factors`), `advisory/coordinator.py`
(`_shade_factors`).

**5-day solar outlook (added 2026-12-18).** `sensor.*_solar_outlook` (`solar_outlook.py`) is
**always created**, whether or not shade correction is on. Its state is the adjusted kWh total
over 5 days. Attribute `days` is one entry per local day: `kwh` (adjusted), `raw_kwh`,
`p10_kwh`/`p90_kwh` (adjusted; null without Solcast percentiles), `peak_kw`, `periods`
(0 = no forecast rows for that day) and `curve_kw` (adjusted, one value per forecast period).
Other attributes: `shade_applied`, `forecast_entities`, and `solar_outlook: true`, which is
the card's discovery key.
- **Adjusted** is the same multiplication `ForecastProvider.build()` does: per-period
  `pv_estimate` × `hourly_factors[local hour]`.
- **Forecast rows** come from any entity with a `detailedForecast` list (found by shape,
  covering Solcast's today through day_7) and are merged by `period_start`. Note that the
  optimiser itself still reads only the two default Solcast ids.
- **Period length** is inferred from the rows; days are bucketed by local date.
- **Refresh**: every 15 min. `days` is excluded from the recorder.
- **Display**: the Power Flow card's solar popup (§10).

Tests: `tests/test_solar_outlook.py`. Cross-checked live: the raw totals equal Solcast's own
day-sensor states to 0.01 kWh.

**Verification.** Live-tested 2026-09-23 on this install (real tree shading, factors
learned as low as 0.18 at 7am and 0.35 at 5pm from 28-30 matched days) — entity renders
correctly, `sensor.*_planned_dispatch`'s `sources.shade_correction_applied` confirms the
optimiser is consuming the corrected values. Not yet observed over multiple real dispatch
cycles / a season boundary.

---

## 4. Battery control (layer 3)

**What it does.** Actuates the battery to follow the plan, through a brand-agnostic
inverter HAL.

**Entity:** `switch.*_battery_control` — master on/off (indefinite; see Gotchas below for
the failure mode this caused).

**Entities (timed override, added 2026-10-29):** `select.*_battery_control_override` —
"Auto" / "Pause 30 min" / "Pause 1 hour" / "Pause 2 hours" / "Pause 4 hours" / "Pause
custom duration", plus `number.*_battery_override_minutes` backing the custom option.
Unlike the switch above, a pause **auto-resumes** — it suspends actuation for the chosen
duration (immediately disengaging, same as the switch's OFF) without touching the
switch's own persisted on/off intent, then re-enables itself when the timer expires,
*if* that underlying intent is still "on". Explicitly flipping the switch either way
cancels any pending pause. The deadline (`override_until`) is persisted in the same
Store as the switch's intent, so a restart mid-pause either keeps it paused for the
correct remaining time or — if the pause already expired while HA was down — resumes
immediately, never stuck paused forever. This is the fix for the switch's own
indefinite-off failure mode for the common case (someone wants control hands-off for a
known window, not forever): reach for the override select first; the switch itself is
still there for "off until I say otherwise". Files: `control/manager.py`
(`override_pause`/`cancel_override`), `select.py`
(`GridLensBatteryControlOverrideSelect`), `number.py`
(`GridLensBatteryOverrideMinutesNumber`). Seeded on the dashboard next to the Battery
control tile in `__init__.py`'s `control_tiles`.

**UI (popover on the status pill, added 2026-10-29):** the dashboard tile above is no
longer the only way to reach this — clicking the battery status pill in
`grid-lens-advisory-card.js`'s second header row (§6c) opens a popover with the same
Auto/Pause 30m/1h/2h/4h/custom controls inline, right where the pill a user is already
reading lives. The pill itself also grows a dedicated "Paused" variant
(`sp.paused`, `mdi:timer-pause-outline`) when the override select's state isn't "Auto",
with the `override_until` time in its text — without this, the pill would keep showing
the last-applied charge/discharge action while actuation is actually suspended. Both
entities are auto-discovered by a shared `battery_control_override_role` attribute
("select"/"minutes") rather than a hardcoded entity_id — the same marker-attribute scan
pattern as `_resolveDeferLoads()` — so this works on any install with no card config
needed. Popover is a floating element positioned like the changelog tickers' `.cl-pop`
(a sibling of `.body`, not inside it), but — unlike that inert ticker list — has live
buttons wired to `select.select_option`/`number.set_value`, so it also closes on an
outside click (`_onBattOutsideClick`, bound in `connectedCallback`), which `.cl-pop` never
needed. Files: `grid-lens-advisory-card.js` (`_statusPills`, `_battPopHtml`,
`_syncBattPop`, `_onBattToggleClick`, `_onBattOptionClick`, `_onBattOutsideClick`),
`number.py` (new `extra_state_attributes` marker).

**Files:** `control/manager.py` (lifecycle, entitlement, persistence), `control/executor.py`
(the 5-minute tick + `DispatchInterval`), `control/battery_controller.py` (SOC guardrails),
`inverters/base.py` (the HAL contract), `inverters/sigenergy_mqtt.py` (the one shipped
driver: battery control + export curtailment).

**How a slot becomes a command** (`executor.py` — the subtlety that took several bugs to get
right):
- `power_w` is the *total* planned battery flow; `grid_charge_w` and `export_w` are the
  portions the plan intends to source from / sell to the **grid**. The executor branches on
  those, not on `power_w`:
  - **Solar-only charge** → Maximum Self-consumption. Force-charging at `power_w` here makes
    the inverter import whenever instantaneous PV < `power_w` (the 10 kW import-spike bug);
    force-charging at a *tiny* `grid_charge_w` instead throttles the solar charge and dumps
    surplus to a $0 export.
    No live "shortfall" escalation to grid: one existed briefly (2026-10-15/16) and was
      removed after it imported at 21.6c to chase a solar SOC path the LP never priced as
      a grid charge — the LP re-plans from live SOC every few minutes and decides that.
  - **Material grid charge** → `force_charge(grid_charge_w)`.
  - **Free-import window** (`import_rate ≈ 0`) → `force_charge(power_w)`, the full ceiling —
    there's no cost risk in over-committing when import is free.
  - **Load-covering discharge** → self-consumption (forcing "battery first" at $0 FiT would
    spill real-time load dips into a worthless export).
  - **Load-covering discharge in a free-import window** (`import_rate ≈ 0`) → **IDLE**, not
    self-consumption. Self-consumption is price-blind, so on a day where actual solar
    undershoots the forecast (cloud) it would drain the battery to cover load that
    equally-free grid import could have served for nothing. IDLE holds SOC and lets the
    shortfall fall through to import — the discharge-side mirror of the free-import charge
    branch above.
  - **Discharge with a material export component** → forced battery-first at the planned rate,
    even when import happens to be free (export earns money regardless of the import side).
- Entering max self-consumption **must reset the charge cap to the hardware max**, or tiny
  LP grid nibbles force-charge the battery low and export free solar.

**Deadman:** on disable / HA stop / stale plan, the battery is handed back to its native EMS.

**Gotchas**
- `switch.*_battery_control` can sit **off for a full day with no log or error trail**.
  Check its state and history *first* when exports aren't happening. The override select
  above (2026-10-29) doesn't retrofit this for existing offs — it only helps when the
  *next* off is done via "Pause" instead of the switch.
- **Never restore control intent from an entity a deadman forces off on every reload.** The
  manager persists intent in its own `Store` and restores itself *before* the switch entity
  is created; the switch just displays it. (RestoreEntity was tried and dropped — 2026-08-01.)
- Brief PV spikes above the inverter's own `available_max_charging_power` export to grid.
  That's a hardware limit, not the charge-cap software bug.
- **"Battery control not responding" means the inverter didn't take a write, not that
  nothing happened** (2026-11-27). The persistent notification fires after 2 consecutive
  ticks where the driver didn't confirm a command. A command `battery_controller.py`'s own
  SOC guardrails decline (force-charge at/above `charge_cutoff_pct`, force-discharge at/below
  the floor) is a *refusal*: it holds self-consumption, sets the switch's `note` to
  `refused_<action>` / `forced_refused_<action>` with the reason in `last_refused_reason`,
  logs at INFO, and leaves the failure counter alone (it doesn't add to it or reset it).
  Before this fix a "force charge" override still running after the battery reached 100%
  was counted as a failure every tick and raised the alert, and the owner power-cycled a
  healthy inverter. The flag that tells the two apart is `BatteryController.last_call_refused`,
  which every command resets. Test: `tests/test_battery_guardrail_refusal.py`.
- **`note: waiting_for_inverter` = the driver's transport isn't up yet, not a failure**
  (2026-12-18). Drivers expose `InverterController.is_ready()` (default True; Sigenergy is
  ready once the bridge publishes Remote EMS enable + SOC + discharge cut-off). After an HA
  restart the sigenergy2mqtt bridge publishes its entities ~45–60 s *after* Grid Lens loads,
  so the executor skips ticks while not ready, re-checking every 15 s. After a **10-min
  grace** it goes back to the normal apply → failure → "not responding" path, so a bridge
  that has genuinely died still alerts (~15 min instead of ~10). The hardware-floor push
  also skips quietly while not ready and WARNs once after 10 min. Sigenergy Remote EMS
  reads back in ~7–11 s **in both directions**, so the shutdown deadman's turn-off now gets
  the same 20 s window as enable (it used to log a false "did not take effect" on every
  restart). The **mode select and charge/discharge rate limits only exist while Remote EMS
  is on** (they go unavailable the moment it's disabled), and they reappear up to ~11 s after
  the enable reads back. `_enable_ems` waits up to 20 s for all three before the mode and
  rate-limit writes. Tests: `test_charge_source_split.py`, `test_hardware_floor.py`.

---

## 5. Deferrable loads — modelling

**What it is.** A load whose *timing* is flexible but whose daily energy is roughly fixed:
EV charger, hot water, pool pump. The optimiser is told each device's average daily kWh, its
max kW, and when it's *allowed* to run; it decides *when*.

**Config** (per device, parallel lists): `deferrable_load_sensors` (energy sensor — the join
key), `..._max_kw`, `..._switches` (control entity, `""` = forecast-only — see below),
`..._soc_sensors` (e.g. EV SOC). The parallel-list shape is what every consumer reads, but
nothing edits it directly any more: `deferrable_loads.py` presents it as one dict per load
and the config flow works through that (§12b). Availability windows are **not** set here — see §8; a device
is fully unrestricted (any hour) until the user paints a schedule on the dashboard card. (A
static per-device `deferrable_load_hours` config-flow field used to seed this before the
schedule card existed — removed 2026-08-02 as redundant with it.)

**Control entity can be `switch.*` OR `climate.*`** (added 2026-08-02, for aircon). Despite
the config key's name, `..._switches` accepts either domain — `control/load_controller.py`
picks the actuation mechanism from the entity_id's own domain, so every other consumer
(`switch.py`'s per-device Control/Greedy switches, `select.py`'s override, the schedule card)
stays domain-agnostic. See §6 for how a climate entity is actually driven.

**Or a `number.*` current setpoint** — a *modulating* device (added 2026-08-03, for EV
chargers). Config: `deferrable_load_setpoint` plus `..._setpoint_unit`, `..._phases`,
`..._voltage`, `..._min_current`, `..._plug_sensor`. A device with a setpoint entity is
driven by *how much* power it may draw rather than on/off. See §6a.

**Estimated (unmonitored, controllable) loads** — a third device category, for a control
entity with no energy feedback path at all and no way to add one (the canonical case: an
IR-blaster-driven aircon, `climate.daikin_ac` on this install — no ECHONET/Modbus/etc
telemetry, just IR commands out). Config: `deferrable_load_est_names` /
`..._est_control` / `..._est_kw` (manual seed) / `..._est_auto` (opt-in to refine the seed
from real usage), fixed 3 slots, plus one entry-wide `load_power_sensor` (whole-house load
power — the backend counterpart of the Power Flow card's own `load_power_entity` card
option). **A slot needs both a name and a control entity** — `_ensure_load_estimators`
skips it silently (no warning) if either is blank, so a slot with the control entity/kW/
auto-refine filled in but no name looks fully configured yet does nothing (hit for real,
`docs/GRIDLENS_CHECKLIST.md`, 2026-08-06); the config-flow step now rejects that combination
instead of accepting it. A brand-new slot also won't be scheduled by the optimiser until its
synthetic sensor has real usage history (`daily_kwh` starts at 0 — see §3's `daily_kwh`
note) — use Today Boost to seed a target immediately instead of waiting ~14 days. GridLens
builds a real synthetic energy sensor for each configured slot
(`GridLensEstimatedEnergySensor`, `sensor.py`) and splices its entity_id straight into
`deferrable_load_sensors` at setup (`__init__.py._ensure_load_estimators`, before anything
else reads `entry.data`) — so every other deferrable-load feature (LP dispatch, control, the
schedule card, Today Boost, Greedy Consumption) treats it exactly like a device with a real
meter, no separate code path. The number itself comes from `load_estimation.py`'s
`LoadEstimator`: it watches the control entity for an off→on transition, samples the house
load power sensor just before and ~3 minutes after (long enough for a compressor to spin up),
and folds a plausible delta into an EMA-smoothed power estimate — discarding the sample if
another configured deferrable device changed state during the window (can't attribute the
delta) or if the delta is outside a sane floor/ceiling. Learns from *any* on/off transition
(manual, climate_scheduler, Force On), not just ones GridLens itself commanded, so it
bootstraps from ordinary use. Distinct from "declared/dummy" loads below — those stay
forecast-only by design (the Controlled Load nomination mechanism) and were **not** extended
by this feature.

**Estimator observability** (added 2026-08-17) — every measured observation (accepted *or*
rejected, up to the last 40) is persisted as `sample_history` on the estimator
(`load_estimation.py::_record_sample`, restored across restarts) and exposed via `status()`,
not just the single most-recent sample kept before. The Load Control card (§10/§11) reads it:
any row backed by an estimator (either an unmonitored load above, or the power-only case
below) gets a small toggle that expands a per-device panel — current estimate/seed/sample
count/calibration source, a convergence chart of the estimate over time, and a list of the
most recent accept/reject decisions with why (`implausible`, `contaminated`, own-meter
`too_short`/`counter_reset`). This exists because a rejected or corrupted sample previously
had no surface at all beyond a DEBUG log line — the 2026-08-05 flap-corruption bug (a
spurious 2987W reading from an unavailable/unknown control-entity blip mistaken for a real
off→on transition) would have been visible immediately on this panel instead of only in
retrospect via the log.

**Power-only inference for the Power Flow card** (added 2026-08-02) — fully automatic, no
config beyond `load_power_sensor` (same field as above). The Power Flow card drops any
deferrable-load node with no live `power_entity`, and `entity_lookup.resolve_power_sensor()`
can only find one if a `device_class: power` sibling sensor exists on the device — which
ECHONET Lite aircons never have (only a cumulative `device_class: energy` counter). So at
setup, `_ensure_load_estimators`'s second pass scans every deferrable device with a control
entity and no resolvable `power_entity` (sensor-backed **or** an estimated load from the
first pass) and builds it a power-only `LoadEstimator` (`track_energy=False` — the real
accumulation, where one exists, already comes from the device's own sensor; this instance
exists purely to back `GridLensEstimatedPowerSensor`, a live-W reading = the estimate while
"on", 0 while "off"). `sensor.py._build_deferrable_loads()` falls back to it as `power_entity`
whenever the real lookup finds nothing. A device with a real power sensor already, or with no
control entity at all (forecast-only), is left untouched.

**Calibration source** (own-meter preferred, added 2026-08-04): the device's cumulative
energy sensor is passed in as `energy_sensor=sensor_id` — that sensor is *why* the device
reached step 2 in the first place, since it's the only telemetry it has. When set,
`LoadEstimator` calibrates by reading that sensor's value at the start and end of one full
on-period and dividing the rise by the elapsed time (`load_estimate_math.energy_sample_avg_w`,
discards a sample if the on-period was too short to trust or the counter went backwards —
a device reboot resetting its counter, not a real near-zero reading), **never** the
whole-house `load_power_sensor` — that fallback path is only still used for step 1's true
"no sensor at all" estimated loads. Own-meter calibration is immune to any *other* load's
power draw during the same window, unlike house-load sampling, which attributes the whole
house-power delta at an off→on transition to the one device turning on — wrong whenever a
second load is drawing variable power at the same time (e.g. two aircon units running
together, one ECHONET-metered and one not: the metered one's own counter is unaffected by
the other's compressor cycling, but the house-load delta isn't).

**Daily kWh** comes from a 14-day historical average of the device's own energy sensor,
overridable per-day (see Today Boost).

**Declared / "dummy" loads.** A device with *no* sensor can be declared by name + estimated
average daily kWh (`deferrable_load_dummy_*`). The LP needs almost no change — it already
runs off `daily_kwh`, not raw curves. This is the foundation for Controlled Load nomination,
where the circuit is genuinely unmonitored (separate circuit from the inverter CT) **and**
uncontrollable (DNSP-switched) — so that feature must be designed around declared/estimated
loads, never sensor wiring.

**Files:** `plan_calculator.py`, `advisory/coordinator.py::_deferrable_for_horizon`,
`entity_lookup.py` (name/power-sensor auto-discovery).

**Naming.** Display names resolve via `resolve_device_name()`, which is handed the load's
identifying entities ("anchors" — the control switch first, then the energy sensor) and tries
each naming source across **every** anchor before dropping to the next source: entity-registry
`name` override (on a control anchor; a *sensor* rename is demoted one rank, see below) →
Energy Dashboard per-device label → sensor `name` override → registry `original_name`, falling back to
the **device** name when `original_name` is only a role noun ("Outlet", "Switch", "Plug",
"Relay", "Energy", "Power" — `_GENERIC_ENTITY_NAMES`) → live `friendly_name` → humanized entity
id. Trailing metering words (" Energy", " Power", " Consumption", " Total Consumption") are
trimmed throughout.

An **indexed** role noun ("Outlet 2", "Switch 0", "Power1") is the one case that keeps HA's
full concatenation — "Power Strip Outlet 2" — because the index is the only thing telling two
loads on one device apart, and the bare device name would give a multi-channel power strip two
deferrable loads with identical names. A trailing number on a name that *isn't* a role noun
("Smart Load 01", "Charger 2") is part of the appliance name and is left alone.

Two things that order exists for. The Energy Dashboard label is where a rename like "Hot
Water" actually lives, so it wins over any registry name — and because the sweep is
source-major rather than anchor-major, a label set on the *energy sensor* still wins over a
generic registry name on the *control switch*. And on a `has_entity_name` integration (Meross,
Shelly, Tasmota, TP-Link — most modern smart plugs) the appliance identity is in the device
name while each entity gets a bare noun, so device "Pool" + switch "Outlet" must read "Pool",
not "Outlet". A device hosting *several* appliances (one Sigenergy plant with multiple smart
loads) keeps its per-entity `original_name` ("Smart Load 01") instead of collapsing every load
onto the plant's name. Guarded by `tests/test_device_name_resolution.py`.

Note the metering words appear in **both** lists deliberately. `_NAME_SUFFIXES` only strips
them from a longer name ("Dishwasher Energy" → "Dishwasher"); a `has_entity_name` sensor's
*whole* name is often the bare word ("Energy"), which no suffix match touches, so those words
are in `_GENERIC_ENTITY_NAMES` too. That is the case a load configured with an energy sensor
and **no control switch** hits — the ordinary "added the plug to the Energy Dashboard" shape.

**Two rules added 2026-11-13, both structural rather than word lists.**

*A `name` override that is only the tail of the entity's own `original_name` is not a rename.*
HA's rename dialog prefills the entity's half of the displayed name, so opening it on a
`has_entity_name` entity and saving stores an override byte-identical to `original_name` minus
the device prefix. Nobody named anything — the dialog was opened. Dropping a prefix can only
remove appliance identity, so `_override` ignores it and falls through. A rename that is *not*
that tail ("Filter Pump" over "Outlet", "Dishwasher" over "Smart Plug 4 Energy") is the user
genuinely naming the appliance and still wins outright.

*A meter whose `original_name` starts with its own device's name resolves to the device name.*
Scoped to an `energy`/`power` `device_class`: the remainder describes the reading, whatever
words the integration chose, so there is no need to know them. ECHONET writes "Julian's Aircon
Measured cumulative power consumption"; `_NAME_SUFFIXES` can only strip phrases it has been
told about, and this product is not going to accumulate a dictionary of every integration's
wording. A meter name that does *not* start with the device name ("Smart Load 01 Total
Consumption" on a "Sigenergy Plant") is distinguishing one appliance among several on that
device and is left alone, as are non-meter entities ("Pool Boost" stays "Pool Boost").

Why both, and why the second one matters most: the first attempt at this fix only demoted a
*sensor* rename below the Energy Dashboard label, which worked on the dev rig purely because
it happens to track that sensor on the dashboard under the right label. Most of Grid Lens's
own call sites pass no `dashboard_names` at all (`select.py`, `daily_targets.py`,
`deferrable_overrides.py`, `__init__.py`), and many installs track nothing on the Energy
Dashboard, so three of the four anchor shapes still resolved to the meter's name. A naming
rule has to hold with no dashboard present. Measured over this install's eight loads × three
anchor shapes: 5 of 24 cells wrong before, 0 after, nothing else moved.

The second rule also fixed a live inconsistency that predates all of this: a load whose meter
is named "<device> <measurement>" and which carries no rename at all was reading "Dan's Aircon"
on its control switch and "Dan's Aircon Measured cumulative power consumption" on its override
select, Today Boost and Daily Target — the same load, two names, depending on whether the call
site passed the control anchor.

**Every entity platform now resolves with the same anchors** (2026-11-13). `number.py` and
`datetime.py` had their own private resolver, `_device_display_name`, which read
`entry.name or entry.original_name` straight off the registry and never consulted
`resolve_device_name` at all — the shortcut `switch.py`'s own comment calls out as "exactly the
kind of name-mismatch-between-places drift" the shared resolver exists to prevent. It is now a
thin delegation, and `number.py`, `datetime.py` and `select.py` each await
`async_get_energy_dashboard_names` once per platform setup and pass the load's **control**
entity alongside its meter, as `switch.py` and `sensor.py` already did. That also fixed the
last holdout, whose meter name carries no device prefix for the rule above to match: this
install's Wattpilot read "Totally Charged" on its charge-timing select, charge-target percent
and charge-target time, and "Wattpilot / Xpeng" on its other nine entities. Verified live —
all eight loads now resolve to exactly one name across every entity they own.

Entity *ids* are keyed on unique_id, so they do **not** move when a name is fixed (see below).
A load whose entities were first created while its name resolved wrongly keeps those slugs
permanently unless the registry rows are deleted and allowed to regenerate — which costs the
recorder history keyed on the old id. This install carries three such ids
(`number.roof_grid_lens_nsw_measured_cumulative_power_consumption_{today_boost,daily_target}`,
`sensor.measured_cumulative_power_consumption_estimated_power`), all displaying correctly.

Names are resolved **at setup time**, so a rename (on the entity, the device, or the Energy
Dashboard) reaches the control-panel entities only after an integration reload or HA restart.
Entity *ids* are keyed on the energy sensor's id, not the name, so they never move on a rename
— a load first created under a wrong name keeps that slug (`switch.…_outlet_control`) until
hand-renamed in HA.

**SOC ceiling (added 2026-08-29)** — for a device with the `..._soc_sensors` field above
also set, two more per-device fields become meaningful: `deferrable_load_soc_max_percent`
(default 100 = no cap) and `deferrable_load_soc_capacity_kwh` (default 0 = not provided,
same as no cap). Together they let the **live advisory/control path only** (never the
plan-comparison backtest, which has no "now") stop scheduling further charge once the
device is close enough to the configured ceiling, freeing that energy for other deferrable
loads or export — e.g. an EV normally charged to 90% for battery longevity no longer gets
pushed to 100% just because its 14-day average says it usually needs that much.

Mechanically: `advisory/coordinator.py::_deferrable_for_horizon` reads the sensor's LIVE
state each tick and, if both fields are set and the reading is valid, adds
`soc_capacity_kwh` / `soc_initial_percent` / `soc_max_percent` to that device's dict passed
to the LP. `battery_optimizer.py` then gives that device a real SOC state variable — but
**only across today's slots (day 0 of the horizon)**, not the whole multi-day horizon: this
model has no forecast of the device's own energy consumption between charges (an EV's
driving, specifically), so a naive "reach the ceiling every day" constraint would go
infeasible the moment a later day started already full. Day 1+ stays on the plain flat
`daily_kwh` mechanism, unchanged — acceptable because this is a rolling-horizon optimiser
that re-solves every ~2 minutes, so a future day's schedule is always recomputed with fresh
SOC data before it's ever acted on. Day 0's target is still a floor (charge at least the
usual daily amount) clamped by real headroom under the ceiling, not just a hard cap — so a
device far from its ceiling keeps its normal behaviour.

**Bug fixed 2026-09-13: a device already over its ceiling made the WHOLE LP infeasible,
not just that device.** The day-0 floor row already clamped its own target to 0 via
`headroom = max(0, max_kwh - initial_kwh)` when the live reading sits above
`soc_max_percent` — but the SOC state variable's own upper bound (`ub[idx:idx+T]`) stayed
at `max_kwh`, unraised. The equality row that seeds day 0 (`ev_soc[i,0] = initial_kwh`,
unconditional) then pinned that variable ABOVE its own declared bound — not suboptimal,
a direct infeasible. And not a rare edge case: a device sitting a hair over its configured
ceiling (sensor lag, control-loop overshoot — precisely what the live SOC-cutoff interlock
above exists to catch) is the *normal* end state once it finishes charging, so this fired on
every single advisory tick once it started, taking `scipy` → `PuLP` → **every plan's entire
optimizer** down with it: the greedy fallback models no deferrable loads at all, so the Power
chart's "measured & forecast" forecast side (`defer_i`) went flat 0 for every device,
including ones with nothing wrong — misread live as the Power Flow hide-button work (added
the same day) over-hiding, since that was the most recent related change, when the two were
unconnected. Fix: `ub[idx:idx+T] = max(max_kwh, initial_kwh)` — the ceiling still stops the
LP charging any *further*, it just can't be lower than where the device already sits.
`battery_optimizer.py` also gained `_diagnose_infeasible()`: on any future infeasible solve,
it re-solves the horizon a handful of times with one feature group (deferrable loads as a
whole, then demand charge / caps / credits / hard terminal floor, then each individual
device) relaxed in turn and logs the first relaxation that restores feasibility — so
"LP optimisation failed... using greedy fallback" now names a likely cause instead of just
the bare scipy/HiGHS status code. See `GRIDLENS_CHECKLIST.md` 2026-09-13 for the full hunt,
including an inverted boolean in the diagnostic's first draft that initially blamed the six
innocent devices instead of the one real culprit.

**Observability (added 2026-09-07).** `ev_soc_status` on the LP result / `AdvisoryResult`
/ the `planned_dispatch` sensor — one dict per SOC-tracked device: `name`, `sensor_id`,
`capacity_kwh`, `initial_percent`, `max_percent`, `day0_final_percent`, `day0_charge_kwh`,
`target_kwh` (the un-clamped day-0 target — 14-day average or Today Boost), `target_percent`
(where SOC would have landed without the ceiling), `unmet_kwh` (`target_kwh − day0_charge_kwh`),
and `soc_limited` — `true` when the device reached its ceiling **and** more was wanted, i.e.
the ceiling is genuinely what shortened the cycle (not the availability window). The
`planned_dispatch` `trajectory` also carries a per-slot `defer_<i>_soc` (predicted SOC %,
day-0 slots only) for each SOC-tracked device, integrated from the post-consolidation
per-device energy so it lines up with the deferrable bars a card draws.

Two cards surface it:
- **`grid-lens-power-chart-card`** — a dashed per-device *planned* SOC curve on the existing
  0–100% right axis, in the device's colour, grouped with that device so isolating its
  legend entry keeps the curve. When `soc_limited`, a fainter flat line marks the ceiling
  the curve is flattening against, and the hover tooltip adds `… SOC plan 90% — capped at
  90%, N kWh held back by the ceiling`.
  **Measured per-device SOC (added 2026-09-09)** — a *solid* line on that same right axis,
  left of "now", for any deferrable load whose `soc_entity` (the `..._soc_sensors` config
  field) resolves, drawn exactly like the measured battery-SOC line. The dashed/solid pair
  reads the same way the standalone SOC card's does: dashed = planned, solid = measured.
  History is fetched by the base class (`_deferSocEntities()` hook → `_actualDeviceSoc`,
  parallel to `_deferSensorIds`); the sensor's live state is appended as a final point so
  the line reaches the divider. Fixed in the same change: the measured *battery* SOC line
  was silently missing its `actual: true` flag, so `clipForecastPastLine` clipped it to the
  forecast side (right of "now", where it has no points) and it never rendered.
- **`grid-lens-load-control-card`** — a "SOC-limited · `<got>` of ~`<target>` kWh" line on
  the device's row (next to the 14-day sparkline it appears to contradict), shown only
  while `soc_limited`; the tooltip explains the headroom maths and points at Max SOC % in
  Reconfigure.

A clamp caused by the ceiling (as opposed to the availability window) is also tagged
`reason: 'soc_ceiling'` in the existing `deferrable_clamped` notice and logged with its own
message so it doesn't read as "widen your weekly schedule" (the availability-window clamp's
advice, which wouldn't fix an SOC-ceiling clamp).

**Live-actuation enforcement (added 2026-09-13).** Everything above only ever shaped the
*plan's* `daily_kwh` allocation for day 0 — it had no way to stop Greedy Consumption's live
export-surplus / forecast-surplus terms (§6a) from adding real-time power on top of that
plan regardless of the device's remaining SOC headroom, because those terms are computed
from live grid/battery readings and know nothing about this config. Found live: a Wattpilot
install had `deferrable_load_soc_max_percent` configured at 85%, and the vehicle kept
charging straight through it to 86%+ because Greedy's export-surplus condition doesn't
consult this cap at all (GRIDLENS_CHECKLIST.md, 2026-09-13). Fixed by making the same two
fields (`..._soc_sensors` + `..._soc_max_percent`) a **hard interlock in the live tick**,
independent of the LP-side use above: `LoadControlManager._soc_cutoff_active(index)` reads
the live sensor every tick and, when it's at/above the configured ceiling, passes
`soc_cutoff=True` into `DeferrableLoadController.apply()` — which force-stops the device
immediately (no debounce, same urgency as a manual override) regardless of what the plan or
either greedy condition wants. `ModulatingLoadController` stashes the same decision from its
`apply()` override and enforces it a moment later in `modulate()` (the actual setpoint
writer, on the faster 30 s loop) — so a modulating device's cutoff holds even between
5-minute ticks. `soc_capacity_kwh` is NOT needed for this half (a plain percent compare is
enough to decide stop/no-stop); it stays purely an LP-planning input. A manual Force On
override still wins over the cutoff, same as it wins over the plan and both greedy
conditions — checked first in `apply()`, so the cutoff is never even evaluated once a human
has taken the device. Published on the Load Control card via `status()`'s new `soc_cutoff`
boolean and the existing `greedy_blocked: "soc_cutoff"` value. Covered end-to-end (including
a regression reproducing the exact incident — full export surplus, greedy + forecast-surplus
both on, SOC already past the ceiling) by `tests/test_modulating_load_control.py`'s
`soc_cutoff_*` / `manager_soc_cutoff_overrides_greedy_surplus` and
`tests/test_deferrable_load_control.py`'s `soc_cutoff_*`.

**Files:** `const.py` (`CONF_DEFERRABLE_LOAD_SOC_MAX_PERCENT` /
`CONF_DEFERRABLE_LOAD_SOC_CAPACITY_KWH`), `config_flow.py` (the wizard's `load_soc` step,
reached only when a load is marked as having its own battery — §12b), `plan_calculator.py` (`_get_deferrable_data` — static config passthrough only),
`advisory/coordinator.py` (`_deferrable_for_horizon` — the live reading for the LP),
`battery_optimizer.py` (`ev_soc_idx`/`ev_soc_specs` in `_lp_scipy`; `ev_day0_requested`,
per-slot `deferrable_soc_percent`, and the enriched `ev_soc_status` incl. `soc_limited`),
`advisory/planner.py` (`defer_<i>_soc` trajectory keys) + `advisory/models.py`
(`ev_soc_status` passthrough), `www/cards/grid-lens-chart-common.js` (`_evSocStatus`,
`multiLineChart` `pointsForecast` / `s.opacity`; `_deferSocEntities()` hook + `_actualDeviceSoc`
per-device measured-SOC fetch), `www/cards/grid-lens-power-chart-card.js`
(`_deviceSocSeries`/`_deferSocNote`; `_deferSocEntities()` reads `soc_entity` off the
`deferrable_loads` attribute), `www/cards/grid-lens-load-control-card.js`
(`_socCapFor`/`_socCapHtml`) — and, for the live-enforcement half,
`control/load_control_manager.py` (`_soc_cutoff_active`), `control/load_controller.py`
(`DeferrableLoadController.apply`'s `soc_cutoff` param + `status()`'s `soc_cutoff` field),
`control/modulating_controller.py` (`ModulatingLoadController.apply`/`modulate`).

**Ad-hoc dated extension (§9a).** The day-0-only scoping above is the *default* — a
one-off `grid_lens.set_charge_target` ("100% by 7am Saturday") extends a specific
device's own tracking/floor window out to its deadline slot, even past midnight,
without the multi-day infeasibility risk a *recurring* day-1+ ceiling would carry.
See §9a for the full feature.

---

## 6. Deferrable load control (layer 3)

**What it does.** Switches a simple on/off appliance ("type 1" load — draws roughly a fixed
power when on) to follow the plan. Includes aircon: a `climate.*` entity is a valid control
entity, not just `switch.*` (added 2026-08-02).

**Climate entities (aircon).** "On"/"off" is the hvac_mode, not a native switch state —
anything other than `off` counts as on. Actuation prefers `climate.turn_on`/`climate.turn_off`
(both device families this integration ships against — ECHONET Lite and SmartIR/Broadlink —
support these), falling back to `climate.set_hvac_mode` for a climate integration that doesn't
declare `TURN_ON`/`TURN_OFF` support, using either a per-device configured hvac mode
(`deferrable_load_climate_on_mode`) or the entity's own first non-"off" `hvac_modes` entry.
GridLens deliberately never touches hvac_mode or target temperature beyond deciding on/off —
comfort settings stay under the user's own control (or e.g. `climate_scheduler`'s). **Gotcha:**
if something else also drives on/off on the same climate entity (a schedule, the user),
GridLens's plan and that other driver can fight — no arbitration is attempted, same as two
people fighting over one switch.

**Entities per controllable device**
| Entity | Default | Purpose |
|---|---|---|
| `switch.*_<device>_control` | **OFF** | Master: GridLens drives this load. |
| `select.*_<device>_override` | Auto | **Force On / Force Off / Auto** — a direct human command. |
| `grid_lens.set_load_override` (service) | — | Same three options on that select, plus optional `duration_minutes` (≤ 1440): the override reverts to Auto when it runs out. Added 2026-12-18. |
| `switch.*_<device>_greedy_consumption` | **OFF** | See §7. |
| `switch.*_<device>_greedy_respects_schedule` | **OFF** | See §7. |
| `switch.*_<device>_greedy_forecast_surplus` | **OFF** | See §7. |
| `number.*_<device>_today_boost` | 0 | See §9. |

**Files:** `control/load_control_manager.py` (lifecycle, tick, entitlement),
`control/load_controller.py` (per-device decision + actuation).

**Timed overrides (2026-12-18).** The expiry lives on the override select (`select.py`), not
the controller: it publishes `override_until` (UTC ISO, null when untimed) and restores from
it. An expiry that passed while HA was down restores as **Auto**, never as the old Force — a
Force On that outlived its timer would charge an EV at full grid rate indefinitely. A plain
`select.select_option` is always indefinite and cancels a pending expiry; a newer timed
request replaces an older one. `override_until` being *present* is the feature flag the
Power Flow card's EV popup uses before offering timed chips (an older integration has no
expiry, and a timer held in the browser would die with the tab). Tests:
`tests/test_timed_override.py`.

**Design**
- **On/off threshold** — the LP's per-device power is continuous, so "on" = the plan
  allocated ≥ 50% of the device's rated power to this slot, with an absolute floor so LP
  noise never counts.
- **Debounce** — minimum on-time and off-time (default 15 min each) so a borderline signal
  doesn't chatter a physical relay. A *drift re-assert* (hardware moved away from what we
  commanded) is deliberately **not** debounced — it restores existing intent. The hold is
  compared with 30 s of slack (`_DEBOUNCE_TICK_SLACK_S`), because tick fire times jitter.
  Without it, a hold stamped 0.3 s late measured 899.7 s at the tick exactly 15 min later
  and waited a further 5-min interval (2026-12-18, pool stayed off at 09:35 with the plan
  wanting it on).
- **Greedy asymmetry (2026-12-02)** — on/off loads only. A *greedy* turn-on waits just
  `greedy_min_off` (5 min) after the last off, not the full 15 (a compressor still gets
  protection). A device greedy turned on stays on until the greedy condition has been
  continuously lost for `greedy_off_delay` (15 min = three 5-min ticks; any good tick resets
  it), and while running it only needs half its rated draw as spare export (start bar stays
  full). Plan-driven offs, overrides and the SOC cutoff are never delayed. Status note
  while riding a dip: `holding_on_greedy_dip`. Origin: a cloud dip turned the Daikin off,
  then min_off kept it off 15+ min after surplus returned. Constants are constructor
  defaults in `load_controller.py`, not yet user-configurable.
- **Deadman = leave as-is.** On disable, HA stop, or a stale plan, a load is **never** forced
  off — GridLens just stops driving it. Cutting a real appliance mid-cycle has more
  real-world consequence than reverting an inverter mode.
- **A manual override wins over everything**, including greedy and the drift re-assert.
  "Hands off; set it to X and leave it."
- **The advisory forecast respects the override too** (`advisory/coordinator.py`'s
  `_deferrable_for_horizon`) — Force Off zeroes the device's per-slot availability mask
  for the whole horizon (it genuinely cannot run until Auto is reselected), Force On
  opens every slot regardless of the painted weekly schedule. Without this the LP kept
  planning the device's normal schedule while it sat physically forced off, and the
  Power Chart card's forecast line (drawn straight from `sensor.*_planned_dispatch`'s
  `trajectory`) showed a charge that was never going to happen — reported live
  2026-08-12 (EV charger left on Force Off overnight after a manual "drive it now").
  Scoped to the live advisory/dispatch plan only, not plan-comparison's LP (a
  temporary override on the device you actually own shouldn't bias how an alternative
  retailer plan is ranked).
- Deliberately **decoupled** from the battery `ControlManager`: load control has zero
  brand-specific logic and must work on a house with no battery at all.

**Card layout — every row the same shape.** Every row always renders the segmented Off
now/On now/Auto control *and* all three Greedy buttons for every device, even one with no
control switch configured at all — disabled and dimmed, with a tooltip explaining why,
rather than omitted. Rows for a controllable and a forecast-only device line up identically
instead of the row width jumping around depending on what's wired up. This row shape isn't
owned by one card — see §6b below for where it actually renders.

**Tooltips.** Every hint on this UI (disabled-control reasons, Greedy button explanations,
the boost ceiling note, sparkline bar dates) is a custom JS-delegated popup (`attachTooltip`/
`data-tip`, `grid-lens-chart-common.js`), not the native `title=""` attribute — shows in
~150 ms on hover instead of the browser's own ~1 s delay, and instantly on keyboard/touch
focus (every `[data-tip]` element carries `tabindex="0"` so touch and keyboard can reach it,
since native title tooltips are unreliable to trigger by tap).

---

## 6a. Modulating load control — EV chargers (layer 3)

**What it does.** Drives a load that accepts a *continuous* power/current setpoint — an EV
charger — by deciding how many amps it may draw, re-evaluated every **30 seconds**. This is
"type 2" control, alongside §6's type-1 on/off.

**Why it's a better fit than on/off.** The LP already solves `def_i` as a continuous
`0..max_kw` variable. The on/off controller throws that resolution away at a 50% threshold
(`desired_on()`); a modulating controller consumes the optimiser's actual answer.

**The abstraction is a `number.*` setpoint, not an OCPP driver.** Every charger integration
worth supporting exposes the same shape — a number entity carrying a charging-current limit
in amps: OCPP (`lbbrhzn/ocpp`) `number.*_maximum_current` (A, min 0, step 1), Easee's dynamic
charger limit, Wallbox's max charging current, Zaptec, go-e, openEVSE, Tesla's charging amps,
Sigenergy's AC-charger output current. Config is "point GridLens at that number entity", so
any integration matching the shape works with **no GridLens change**. A `switch.*` may be
configured alongside it (turned on before ramping up, off after commanding 0); the common
case is a setpoint alone, since writing 0 A stops delivery. The wizard's `load_control`
step reflects this — the control entity is **optional** for a modulating load (and the
climate-only "on mode" question is dropped), so a setpoint-only charger such as a Fronius
Wattpilot completes setup without being forced to bind an unrelated switch. It was
required for every controllable load until 2026-09-10, contradicting this design.

**Entities:** all of §6's, plus `number.*_<device>_max_current` — a user ceiling on the
current GridLens may command. Defaults to the hardware max (unrestricted out of the box);
`RestoreEntity`, because it's durable user intent with no deadman that clears it.

**⚠ A max-current change under Force On re-applies Force On at once (fixed 2026-12-18).** The
ceiling normally only bounds the next 30 s fast tick, but `modulate()` returns early under any
override, so a change made while Force On was active never reached the charger at all —
found live: 20.5 A set, Wattpilot left at 32 A. `LoadControlManager.set_current_cap_a` now
calls `ModulatingLoadController.reapply_force_on()`: one setpoint write per user change,
start/stop pressed only if the new ceiling crosses the floor. Force Off and Auto are
unaffected (Auto already picked it up on the next tick). A Force On *restored* across a
restart is still not re-actuated (leave-as-is), so until the ceiling is touched again
`commanded_w` reads 0 there. `tests/test_modulating_load_control.py`
`cap_change_under_force_on`.

**Files:** `control/modulating_controller.py` (`ModulatingLoadController`, a subclass of
`DeferrableLoadController` so override/greedy/debounce behaviour is shared, not forked),
`control/load_control_manager.py` (the fast loop).

**Two loops, deliberately.** The existing 5-minute tick still runs `apply()` — it evaluates
the greedy conditions and sets intent. A second `async_track_time_interval` at
`MODULATION_INTERVAL_SECONDS` (30 s) calls `modulate()`. It starts **only when an enabled
device is actually modulating** — a household with no charger never gains a 30-second timer.
5 minutes is far too coarse to track a passing cloud, and solar-following is the whole reason
to modulate rather than switch.

**Target power** (`LoadControlManager._modulation_target_w`):
`target = max(plan_w, surplus_w)`, where
`surplus_w = device_w - grid_w - max(0, discharge_w) - _EXPORT_BIAS_W` is the continuous
generalisation of Greedy Consumption — this device's own draw minus the grid flow *a battery
discharge isn't masking*, minus a small deliberate undershoot, i.e. how much it could pull
without creating new import. A free-import window targets the full cap. The surplus term is
gated on the same greedy toggles and schedule check as §7, and **fails closed**: no
`grid_power_sensor`, unknown rate, or unavailable entity and the term contributes nothing,
leaving pure plan-following.

**⚠ Net out battery discharge before trusting "grid near zero" (fixed 2026-09-11).** Found
live against the household's own Sigenergy + Wattpilot: a battery discharging to hold grid
flow near zero — its own onboard self-consumption loop, or GridLens's own SELF_USE battery
action — makes "no import" look exactly like free solar surplus. The formula used to be
`max(0,-grid_w) + device_w`, which (a) never subtracted a real import at all when
`grid_w > 0` — it just handed back the device's full current draw regardless, silently
overstating surplus by the *entire* shortfall — and (b) had no battery term, so it couldn't
tell "grid is 0 because solar exactly matches load" from "grid is 0 because the battery is
propping it up." `discharge_w` comes from `LoadControlManager._read_battery_net_power_w()`
(see §7's battery-headroom entry below for the two-sensor shape it also fixes); no battery
configured skips the correction (`device_w - grid_w - _EXPORT_BIAS_W`) — the export-bias
undershoot below still applies, that part isn't battery-specific.

**⚠ Battery charging is deliberately NOT symmetric with discharge (household instruction,
2026-09-11).** Only `max(0, discharge_w)` is added back — a battery actively *charging* from
spare solar contributes nothing to this device's claim, even though the same net-power
reading would suggest real headroom exists. The household's stated priority: the battery gets
first claim on genuine surplus; a modulating load only ever sees what's left over once the
battery's own charging is satisfied, never a bonus for what the battery is currently
absorbing. (A front-loading exception to this used to apply while the old condition #3
forecast-surplus heuristic was firing — deleted with the 2026-11-01 cutover to the LP's own
bonus mechanism, §7, since the LP now decides this question directly against the real
battery trajectory rather than this live term needing to approximate it. The LP's own
`plan_w` is unaffected by any of this either way — the live surplus term only ever *adds* to
what the plan already allocated, so a plan that deliberately schedules this device from
battery/grid for an unrelated economic reason, e.g. a cheap TOU window, still works exactly
as planned.)

**⚠ `_EXPORT_BIAS_W` (150 W default) — small deliberate export bias (household instruction,
2026-09-11).** The household's own reasoning: their currently-configured Minimum Export Price
floor treats even a positive, real export rate (3c/kWh) as "not worth selling" and routes it
to self-consumption instead — but import rates run well above that, so a small *mistaken*
import costs far more than a small *missed* export earns. Rather than aim the live-surplus
term at exact breakeven (where ordinary sensor noise lands on either side with equal
probability), it deliberately undershoots by a small fixed margin so noise is far more likely
to land on the (cheap) export side than the (expensive) import side. Small relative to a
typical quantisation step (~230 W for a 1 A step) — a nudge, not a meaningful throttle.

**⚠ Battery priority can pull the target below `plan_w` — found live the same day the
other two fixes shipped (household instruction, 2026-09-11).** Everything above this point
only ever *adds* to `plan_w`; none of it can express "the plan turned out too optimistic,
back off." That gap showed up immediately: the LP's plan for the live slot assumed enough
solar for *both* the EV and the battery (its own trajectory: `action: charge, power_w: 985,
grid_charge_w: 0` alongside `deferrable_kwh` for the EV in the same slot) — real solar fell
short, and with nothing able to reduce below `plan_w`, the EV kept its full planned draw
regardless while the battery alone absorbed the entire shortfall (climbing from 0 W to
560+ W discharge over several minutes, `modulation_source: "plan"` unmoving the whole time).
Fix: a live battery discharge is ground truth that *something* isn't matching the plan's
assumptions right now — a too-optimistic forecast, self-use, or even a deliberate
plan-driven evening discharge — and in every one of those cases the battery keeps first
claim. Applied **after** `target_w = max(plan_w, surplus_w)`: `target_w = max(0, target_w -
discharge_w - _BATTERY_PRIORITY_BIAS_W)`, regardless of the greedy toggle (a priority/safety
correction, not an opportunistic add-on) and independent of `grid_power_sensor` (only needs
the battery sensors). `modulation_source` reports `"battery_priority"` when this is what
actually reduced the figure, surfaced on the Load Control card's "why" line as "Reduced —
home battery has priority." No discharge (idle or charging) leaves the plan/surplus result
completely untouched — this never acts as a general-purpose override, only a live-discharge
response.

**⚠ `_BATTERY_PRIORITY_BIAS_W` (150 W default) — deliberate over-correction, added
2026-09-12 (household instruction, same reasoning as `_EXPORT_BIAS_W` above).** Cancelling
the live discharge *exactly* only drives it to zero in the limit: every real tick lags the
reading it's correcting against (30 s modulation ticks, amp-step quantisation, the write
deadband/rate limit), so in practice the plain `target_w - discharge_w` version just stops
discharge from getting *worse* rather than bringing it back to zero — confirmed live: a full
hour of declining afternoon PV showed the Wattpilot tracking the plan down while the battery
still funded a residual ~0.25–0.5 kW the whole time (SOC 100% → 98.5%). The household's
stance mirrors the export-bias one exactly: a little mistaken export is cheap, unnecessary
battery cycling (wear) is the thing being avoided, so the correction should overshoot toward
the safe side — pull back by the discharge amount *plus* a fixed margin — rather than track
the live reading exactly. Same 150 W default as `_EXPORT_BIAS_W`, same module
(`load_control_manager.py`), not user-configurable (a code constant, like its counterpart).

**⚠ The 6 A floor is the subtle part.** An EV's feasible set is `{0} ∪ [min, max]`, **not**
`[0, max]` — IEC 61851 forbids offering below 6 A, and commanding 3 A doesn't charge slowly,
it makes the car refuse or fault. So a sub-minimum allocation must resolve to *either* off or
min, never to itself. The controller snaps, with **hysteresis**: below `min_w` while off stays
off; below `min_w` while already charging holds at `min_w` down to `0.6 × min_w` before
dropping to 0. A cut-off EV can take 30+ s to re-handshake, so an unnecessary stop at a cloud
edge is expensive.

**The LP is deliberately *not* told this** (2026-08-03 decision). It keeps its continuous
variable; `min_kw` is plumbed through `plan_calculator._deferrable_min_kw` → the per-device
dicts → `battery_optimizer`, where it is **reserved and currently ignored**. Modelling
`{0} ∪ [min, max]` properly needs a binary per slot per device (~144 per charger over a 72 h
horizon) on a solve that already always falls back to scipy because the HiGHS path is broken.
The plumbing is there so it can be switched on behind a flag once solve time is measured. The
practical cost of the gap is small: a linear objective already prefers running flat out in the
cheapest slots.

**Write economy is a safety property, not tidiness.** These setpoints go over the wire as
OCPP `SetChargingProfile` calls or cloud API writes to Easee/Wallbox/Zaptec. A 30-second loop
with no throttle is a write storm against someone's charger. Hence a `write_deadband_a`
(0.5 A, converted to the setpoint's own unit) and a `min_write_interval_s` (20 s) — both
bypassed when the target is 0 or crosses the on/off boundary, which writes immediately for a
hard interlock (SOC cutoff, unplugged) or a genuine reconnect.

**⚠ A plan/surplus-driven crossing is instead held to a minimum dwell — found live
2026-09-25.** With no time-based hold on an on/off *crossing* (only the deadband/rate-limit
above, both of which a crossing always bypassed), a live target oscillating across the
device's floor produced a real start/stop button press on the household's Wattpilot every
~30 s fast tick for 17 minutes straight — the battery was at 16-17% SOC against a 10%
configured minimum, exactly the marginal-headroom regime where the live surplus/battery-
priority figure (see `_BATTERY_PRIORITY_BIAS_W` below) sits right at the boundary. Fixed with
`MODULATION_CROSSING_DWELL_SECONDS` (5 minutes, household-set): a plan/surplus crossing must
hold the current state at least this long since the last real transition before it's allowed
to flip again (`ModulatingLoadController._write`'s `debounce` parameter). `soc_cutoff`,
`unplugged`, and a just-connected reassert never pass `debounce=True` and so remain instant —
this dwell only throttles the *ordinary* control decision, never a safety interlock. (The
marginal-SOC gate that used to sit on the old Greedy Forecast Surplus heuristic itself was
deleted with the condition — §7 — since the LP's own bonus mechanism reasons about SOC
headroom directly rather than needing a separate margin constant.)

**⚠ A stop also needs `MODULATION_OFF_CONFIRM_TICKS` (3) consecutive "off" ticks — found live
2026-10-04.** The dwell above throttles how *often* the load can flip, but the stop itself still
fired on a single 30 s tick: a passing cloud took PV from 6.8 kW to ~0.8 kW for ~40 s, the
battery covered 4.3 kW of the Wattpilot for that one tick, battery priority pulled the target to
407 W (under the 0.6 × floor hold bar), and the charger was stopped — then the dwell kept it off
for 5 minutes after the sun came back. Now a running load holds at its floor until the plan/
surplus target has resolved to 0 on 3 consecutive fast ticks (~60 s); any tick back in the hold
band or above resets the count. Status `note` reads `…_off_pending_<n>of3` while waiting.
`soc_cutoff`, `unplugged` and a manual override bypass it and stop immediately, and a cap below
the floor (no feasible current) is not delayed either.

**Unit handling.** `watts = amps × voltage × phases`. The unit is inferred from the setpoint
entity's own `unit_of_measurement` (resolved lazily — at construction the charger integration
may not have published state yet), overridable per device. Phases auto-derive from
`max_kw ÷ (native_max_a × voltage)`, clamped 1–3: a 7.4 kW single-phase charger and a 22 kW
three-phase one both advertise 32 A, and only `max_kw` distinguishes them.

**Plug detection fails OPEN.** `deferrable_load_plug_sensor` is optional; a state in
`MODULATING_UNPLUGGED_STATES` (OCPP `ChargePointStatus` vocabulary plus the usual
binary_sensor renderings) commands 0. Unconfigured, unavailable, or unrecognised means
"assume plugged" — GridLens must never withhold charging because it couldn't confirm a plug.

**Gotcha — the join key.** A switchless charger has `switch_entity_id == ""`. Every auxiliary
entity (greedy switches, override select) and the Load Control card pair themselves to a
device by matching a published `switch` attribute, so an empty string would make every
switchless charger on an install collide. `DeferrableLoadController.join_key` exists for
exactly this: the subclass falls back to the setpoint entity id. Use it, never
`switch_entity_id`, for anything user-facing.

**⚠ Untested on real hardware** until 2026-09-11, when the household's own Fronius Wattpilot
arrived — the first modulating charger to actually meet this code, via `ha-wattpilot`
(`ruaan-deysel/ha-wattpilot`, local WebSocket, HACS). It immediately found a real gap:

**A charger with no stateful switch AND a setpoint that refuses 0 needs a third
mechanism.** ha-wattpilot's `max_charging_current` number has `native_min_value=6` — HA's
`number` platform rejects a `set_value` below that rather than clamping — and its only
start/stop control is two momentary `button.*` actions (the underlying `frc` force-state
property isn't exposed as a readable entity at all). Neither of the mechanisms above (write
0, or a switch) can express "off" here: writing 0 raised, and — before this was fixed — the
exception was caught *inside* `_write` **before** `self._commanded` was updated, so
GridLens believed it had turned the charger off while the hardware kept drawing at its last
setpoint. Config: `deferrable_load_start_button` / `..._stop_button` (both-or-neither,
enforced by the config flow), a `button.*` pair pressed by `ModulatingLoadController`
instead of a switch — start once on the off→on crossing, stop once on-off, never on a plain
amps ramp (a button has no readable state to gate on, so `_write()`'s own `crossing` flag is
what stops a repeat press every 30 s tick). When configured, turning off skips the setpoint
write entirely rather than attempting a value the entity would refuse. Still not an
OCPP-or-any-vendor driver — a second, optional actuation shape alongside the switch, for
exactly this "no switch, and 0 isn't valid either" case. See `control/modulating_controller.py`
`_write_setpoint` and `GRIDLENS_CHECKLIST.md` 2026-09-11 for the full incident.

**Known gap this introduces:** `_actual_state()` (is the hardware currently delivering?)
still reads the setpoint's raw value, which a button-actuated charger never zeroes on stop —
so it can read "on" for a while after a real stop-button press. Not on any decision path
today (only its own tests call it), documented in its docstring rather than silently wrong.

**Reassert on connect (2026-09-11, same day).** The Wattpilot's second surprise: it starts
charging on its own the instant a car is plugged in (its native `Default` mode has no local
PV-surplus/tariff signal to hold off with — `Eco` mode needs hardware this household doesn't
have and a tariff provider that doesn't serve Australia, see `GRIDLENS_CHECKLIST.md`). Write
economy is keyed off GridLens's *own* last commanded state, which quietly assumes the
hardware only ever moves because GridLens moved it — so with the plan already saying "off"
before and after the plug-in, nothing about GridLens's own decision changed, and the stop
was never re-sent. The device charged at full, un-costed grid rate for 28 minutes until a
human noticed and forced it off by hand via the override select. Fix, generic and not
Wattpilot-specific: `modulate()` now tracks `plugged_in()` and treats a confirmed
not-connected → connected edge as forcing one immediate re-actuation of whatever GridLens
currently wants, bypassing the deadband/rate-limit trim exactly like any other on/off
crossing — regardless of whether that decision differs from what was last commanded. Needs
only `deferrable_load_plug_sensor`, already optional on every modulating device regardless of
vendor; a device with no plug sensor configured gets no edge to trigger on (same fail-open
posture as plug detection itself), and a charger that doesn't free-run on its own just gets a
harmless redundant re-write. See `control/modulating_controller.py` `modulate()`/`_write()`
and `tests/test_modulating_load_control.py`'s `reconnect_*` checks.

**Brand-assisted setup (2026-09-11).** The Wattpilot's own setup needed a session's worth of
source-diving to find the right entities by hand (see the "First real modulating charger on
the rig" `GRIDLENS_CHECKLIST.md` entry that day) — nothing about the wizard surfaced any of
it. A new, purely optional `load_ev_brand` wizard step (`config_flow.py`, patterns in
`ev_charger_vendors.py`) now runs first for a modulating load: pick a recognised brand from a
dropdown and, if a matching entity is actually present on this Home Assistant instance, its
setpoint / plug-sensor / start-stop-button / switch fields (plus `min_current`) are pre-filled
as the very next two screens' defaults — still fully editable, nothing saved until the wizard
is walked through as normal. Leaving it on "Other" (the default) changes nothing, identical to
before this step existed. Only fills a currently-blank field, so re-running it on an
already-configured load never clobbers a deliberate manual override.

Per-vendor confidence is tracked explicitly (`confirmed` in `EV_CHARGER_VENDORS`), not
uniform: **Wattpilot** is live-confirmed (the entities above). **Sigenergy** AC-charger is
taken from this repo's own `custom_components/sigen` source (`ac_charger_output_current` /
`ac_charger_start_stop`) but not live-confirmed — no AC charger is wired to this dev rig's
plant, so this was actually the first time this codebase's own claimed vendor shape was
checked against its own other integration's source rather than assumed. OCPP, Easee and
Wallbox reuse this doc's/`strings.json`'s pre-existing (also unverified) claims; Zaptec, go-e
and OpenEVSE are new patterns from a 2026-09-11 web search — cited per-vendor as `source` in
`ev_charger_vendors.py` (Zaptec: github.com/ha-zaptec-community/ha-zaptec; go-eCharger:
github.com/cathiele/homeassistant-goecharger; OpenEVSE: home-assistant.io/integrations/openevse)
— also unverified against real hardware — each is labelled "(unverified pattern)" in the
dropdown so a wrong guess is never mistaken for a confirmed one. Getting one wrong is harmless by design: a false or missing
match just leaves that screen's field at its old blank/manual default. Tesla was deliberately
left out of the pattern table — no stable, install-independent entity-naming convention was
found, only per-install custom names — rather than guess one with nothing behind it.

Phase auto-derivation and each vendor's exact step/rounding semantics are still unverified
beyond the Wattpilot's own 1–32 A single number entity — every other vendor named above is
still stub-only.

**Vendor note surfacing (2026-09-16).** A vendor's `note` field in `EV_CHARGER_VENDORS`
(previously dev-only documentation, never shown to a user) is now carried by the options
flow (`self._load_vendor_note`, set in `async_step_load_ev_brand`) into the following
`load_modulating` screen's description, under a "Charger brand note" heading — empty when
no note applies (an unrecognised brand, or "Other"). Wattpilot's note now covers two things:
its start/stop buttons already act as the vendor's own pause (a crossing-only press of
ha-wattpilot's force-state register — car stays plugged in, only current delivery stops;
see `modulating_controller.py`'s `_write_setpoint`), so nothing extra was needed there; and
ha-wattpilot separately exposes a disabled-by-default `switch.*_charge_pause` entity that,
if enabled and left on, lets the charger's own firmware insert autonomous pauses outside
Grid Lens's control — the note tells the user to find and leave it off.

---

## 6b. Where load control renders (merged into the Power Flow header, 2026-09-24)

**What changed.** §6/§6a's per-device row (sparkline, Today Boost, the 3 Greedy toggles,
Off now/On now/Auto, the live status lines, the LoadEstimator debug panel) used to live only
on `grid-lens-load-control-card.js`, seeded onto the Settings view as "Deferrable Loads". It
now ALSO renders inline in `grid-lens-advisory-card.js`'s compact header — the "Optimiser &
Plan" bar at the top of the Power Flow page — behind the same chevron expander Daily Target
(§9b) already uses there, one row per device, alongside that row's %-of-average slider. This
removes having the same per-device deferrable-load block live on two separate pages, and
puts same-day actions (Today Boost, Greedy, On/Off) on the page a user actually looks at
first, instead of requiring a trip to Settings.

**Where it lives now.** `grid-lens-load-control-card.js` is NOT seeded onto Settings by
default any more (mirroring Daily Target's own 2026-09-22 relocation, §9b) — but the card
itself, and its Lovelace resource registration, are unchanged: it's still fully functional
and available for anyone who wants it as its own card on a different dashboard. Every
resolver (`controlSwitchFor`, `overrideSelectFor`, `greedySwitchFor`, `maxCurrentFor`,
`estimatorFor`, `socCapFor`, `windowHours`, `boostCeiling`, `resolveLoadControlRows`) and
every HTML-producing function (`greedyLine`, `modulationLine`, `currentReadoutHtml`,
`maxCurrentHtml`, `socCapHtml`, `sparklineHtml`, `estimatorToggleHtml`, `estimatorPanelHtml`,
`controlHtml`, `greedyButtonsHtml`, `boostInputHtml`, `attachTooltip`) moved into
`grid-lens-chart-common.js`'s "Load control helpers" section, imported by both cards, rather
than living only in `grid-lens-load-control-card.js` — the same fix already applied once to
Today Boost/charge-target entity resolution (§9b), now applied here for the same reason: two
cards' copies of this logic had already started to drift (the standalone card's own boost
resolver was missing exclusions the shared one already had — fixed as part of this move).

Every HTML-producing function takes an `opts.prefix` string so its own CSS class names don't
collide — `grid-lens-advisory-card.js` already uses the bare class `.row` for something
unrelated (the mode-transition timeline), so its call sites pass `{ prefix: 'dt-' }` and
`grid-lens-load-control-card.js`'s call sites pass none, keeping its class names unchanged.

**Same fix that touched the history chart (see below) applies to `grid-lens-load-control-
card.js` itself too** — since `sparklineHtml()`/`estimatorToggleHtml()` are shared functions,
the misalignment fix reaches both cards from the one change.

**Files:** `grid-lens-chart-common.js` ("Load control helpers" section — everything above),
`grid-lens-load-control-card.js` (thin per-instance wrapper: constructor state, `hass`
signature diffing, `_paint()` calling into chart-common.js), `grid-lens-advisory-card.js`
(`_dt*` methods — `_dtPanelHtml()` calls the same chart-common.js functions with
`{ prefix: 'dt-' }`), `custom_components/grid_lens/__init__.py` (`_build_seed_views` — the
Settings seed entry removed, with the surrounding "Control" heading re-gated on SOC-tracking
so it isn't left orphaned with zero cards under it on an install with no SOC-tracked device
and no battery).

**Row-alignment bug fixed in the same change.** A screenshot showed the Today Boost box,
Greedy icons, and segmented control at inconsistent x-positions row to row. Root cause: the
original bar-based sparkline's width scaled with how many days of recorder history a device
actually had — down to zero width outright on a failed/empty query — so every element after
it in the row's flex layout shifted left on a less-established device's row. Fixed same-day
in two stages: first (still 2026-09-24) by having the bar sparkline always render a fixed
14-bar-wide block, padding missing days with invisible placeholder bars; then superseded
later the same day by the area-chart rewrite (see below), whose `<svg>` sizes from its
wrapping element's CSS rather than from how many bars it has to draw — removing the need for
the padding workaround entirely rather than refining it further. `estimatorToggleHtml()`
separately gets a same-size-invisible-placeholder treatment when a device has no
LoadEstimator, since that icon's presence/absence was a smaller second source of the same
shift (it sits between the Greedy icons and the segmented control in the row) and is
unrelated to the chart.

**Unverified.** This container has no browser. `node --check` and grep-based method/field
name collision checks (see §9b's own precedent for this class of check) both pass, and the
port from the standalone card's methods to shared functions preserves behaviour with no
signature changes to what any card renders — but the row alignment, the merged panel's
wrapping at real card widths, the ported tooltip positioning inside `grid-lens-advisory-
card.js`'s (previously tooltip-less) shadow root, and the new delegated event listeners have
not been exercised against live `hass` state. `getCardSize()`'s new formula for the expanded
compact header is a rough heuristic pending visual tuning. Needs `sync-to-ha.sh`, a dashboard
reload, and a click-through of both the Settings "Deferrable Loads" card and the new Power
Flow expander before this is "done" in the sense a curl-tested API change is done.

---

## 6c. Header status strip + "What's new" ticker (2026-10-04)

A second row under the "Optimiser & Plan" header (`grid-lens-advisory-card.js`, both compact
and full layouts; no config — it appears whenever it has something to show).

**Left — a rate readout plus one status pill**, a one-glance summary of state that already
exists elsewhere:
- **Buy/sell rate** (moved here 2026-10-28, user request — see the `grid-lens-advisory-
  card` table entry above for where this number has lived over time): plain text, not a
  pill, for the slot covering now ("Buy 22c/kWh · Sell 3c/kWh"), from the same `trajectory`
  attribute the dispatch sensor carries. Always shown whenever a plan is loaded — no config
  flag. **Since 2026-11-11 it is a button that opens the plan's rate card** — see §6d.
- **Battery pill**: the executor's current command from the battery control switch
  (`current_action`/`current_power_w`, e.g. "Charge 3.2 kW"), or a warning pill when that
  switch is off ("Battery control off") or `consecutive_apply_failures`/`degraded` is set.
  An install with no battery control just shows no pill.
- **Off-grid pill** (2026-12-16): solid red "Off-grid", shown only while the site is
  islanded (no "On grid" pill — it would be permanent clutter). It **replaces the buy/sell
  readout** rather than sitting beside it (no rate applies while islanded, and side by side
  they wrapped the battery pill onto its own line). No time in the text: `last_changed`
  resets on every HA restart, so "since HH:MM" named the restart, not the outage; the
  tooltip gives it with that caveat.
  Entity: card option `grid_status_entity` (`none` disables), else auto-discovered by
  `_resolveGridStatusEntity()`: an enum `sensor.*` whose `options` contain both an on-grid
  and an off-grid value (`/off[\s_-]?grid/i`; Sigenergy via sigenergy2mqtt "On Grid"/
  "Off Grid (auto)", or the `sigen` component's `off_grid_auto`), else a
  `binary_sensor.*grid_status*|*grid_connect*` (Powerwall: on = connected). Unavailable/
  unknown → no pill. **Display only**: the optimiser and executor are NOT off-grid aware
  yet — the plan keeps scheduling imports/exports during an outage (OPEN_ITEMS). Not to be
  confused with Sigen's `grid_sensor_status` ("Connected"), which is meter comms, not grid
  presence. This install's push alert on the same transition is a plain HA automation
  (`automation.grid_on_off_alert`), not a Grid Lens feature.
Both refresh in place (`_refreshStatus`) rather than through a full header repaint, so the
rate and battery-power changes every few seconds don't fight the Daily Target sliders.
**Per-device pills removed 2026-10-28** (user request: too cluttered for this row) —
running/greedy, SOC-limit, unplugged, and "N overrides" used to show here too, one per
`deferrable_loads` device; that same information is still visible per row in the per-device
expander / Load Control card's own live greedy/status line, just not duplicated in this
header strip any more.

**Right — two tickers** (2026-10-04, second pass), side by side, each rotating one entry
every 7 s, staggered by half a period (slide-up; a bar pauses on hover/focus or while its
list is open; respects `prefers-reduced-motion`). Click a bar for its full list (a popup
outside `.body`, anchored under that bar, so repaints don't reset its scroll). Below ~380 px
a bar drops its label text and counter (container query) to give room to the entry.
- **"What's new"** — code changes, tagged **Integration** (`gridlens`, links to the GitHub
  commit) or **Cloud** (`gridlens-api`, no link — private repo). Data path:
  `gridlens-api/tools/build_changelog.py` runs in `deploy.yml` before the docker build and
  bakes `app/changelog.json` (gitignored) from both repos' `git log` (60 days, 40 entries)
  → public `GET /changelog` (`app/changelog.py`).
- **"Plan updates"** — plan-data changes for the install's own state: `plan_updates` rows
  grouped by (date, type, retailer) → keyed `GET /plans/updates/digest`
  (`plans.get_updates_digest`). A group of one keeps its own summary; bigger groups read
  "ENGIE: 22 plans rates updated". Tags: New / Rates / Verified / Flagged / Removed, plus
  **Your plan** when the group contains the install's `current_plan` (matched in the
  integration, never sent). "New" is derived from the summary prd_sync's `author` writes
  ("New plan authored…") because the structure PUT always records `corrected` — change
  both together.
Both arrive in one call to the integration proxy `GET /api/grid_lens/changelog`
(`ChangelogView`, `__init__.py`; each half cached 1 h with independent last-good fallback);
the card re-asks hourly via `hass.callApi`. An empty feed hides its bar.

**Gotchas.**
- **Commit subjects ARE the public changelog.** Excluded automatically: merges, commits
  touching only `*.md`/`docs/`/`tests/`/`tools/`, and any message containing
  `[no-changelog]` — use that for anything not to be announced (unreleased gated work,
  security fixes).
- Only dates (never times) are published, deliberately — the feed is public.
- `gridlens` entries only refresh when `gridlens-api` deploys (it clones the public repo at
  that point) — usually same evening, since a `gridlens` push normally comes with a
  checklist commit in `gridlens-api`.

---

## 6d. Rate card popup (2026-11-11)

Clicking the header's buy/sell readout (§6c) opens the **rate card**: the published rate
structure of the plan the household is actually on, with the tier in force right now
highlighted. User request — the two live numbers said what the rate *is* but not what the
other rates are or when they apply, which otherwise meant a trip to the retailer's fact
sheet.

**Data path.** `retailer_plans.build_rate_card(plan, now)` →
`AdvisoryCoordinator._plan_rate_card()` → the dispatch sensor's **`plan_rates`** attribute
→ `_ratesPopHtml()` in `grid-lens-advisory-card.js`. Same plan data the bill breakdown
prices against, so the two cannot disagree about what a plan charges. ~1.5 KB on the
sensor; built from ~96 in-memory rate lookups per advisory tick.

**What it shows**, in this order:
1. **Now strip** — the live buy and sell rate (the trajectory slot covering now, i.e. the
   canonical price source of §3), each with the tier charging it and when that rate next
   changes ("Peak · until 21:00", from the trajectory, not the rate structure).
2. **Usage charges** — one line per declared import tier: label, time range, c/kWh at 2dp.
3. **Feed-in credits** — same, per export tier.
4. **Controlled load** — rate plus that register's own daily supply charge, when the plan
   publishes one. Never highlighted: it is a separately metered, distributor-switched
   circuit, so nothing can say whether it is drawing (see §5's CL note).
5. **Daily & fixed charges** — supply charge $/day, demand charge $/kW/day (highlighted
   when its window covers now), subscription $/mth, fixed daily credit.
6. **Bonus credits** — conditional day-credits with their window and threshold.
7. Notes: the plan's own strategy line, and the wholesale caveat below.

**Section order is rates-first, deliberately unlike the bill-breakdown card's
fixed-charges-first order** (§1): this popup is opened *by clicking a rate*, so leading
with a supply charge would answer a question nobody asked. The per-tier lines still follow
the bill's rule of **one line per rate tier, never a blended average** — a capped tier
renders both tranches ("first 10 kWh/day" / "after 10 kWh/day", "avg" appended for a
pooled allowance, matching `build_rate_caps`' own labels).

**How the highlight works, and why it is a mask.** Each tier carries a `mask`: one
character per half-hour of the published day, `1` where that tier is the one being
charged. It is sampled through the plan's **own rate matcher**
(`get_import_rate_info`/`get_export_rate_info`), not re-derived from the window dicts, so
overlapping windows resolve the way pricing resolves them — `_match_rate_def` returns the
*first* match, so only one tier is ever charged, and highlighting every tier whose window
contains "now" would show a rate the customer is not paying. The card indexes the mask at
the current slot rather than reading a server-side "active" flag, because the sensor only
refreshes every couple of minutes and a flag would name the wrong window for up to that
long after every boundary. `mask_date` guards the one stale case (just past midnight):
mismatch → no highlight and a "Rates for <date>" note, rather than yesterday's answer.

**Tiers are keyed by identity `(label, rate)`, never by rate value** — AGL Battery Rewards
declares a 3c "Morning Export" (7am–5pm) and a 3c "Off-Peak Export" (9pm–7am), and
rate-value keying collapses the two (the same collision that lost a whole FiT window from
the bill breakdown, 2026-11-11). Two tiers sharing both label and rate are genuinely
indistinguishable and merge into the first, as the matcher does.

**Versioned plans** (§1's temporal versioning) are described by the version in force
today, via the new `RetailerPlan.plan_version_at(dt)` — not through the `VersionedPlan`
wrapper, whose rate-def list spans every version (superseded tiers tagged "(until 12 Aug
2026)") and whose fixed charges are period-weighted averages rather than what any single
day is billed.

**Market-linked plans** (`is_market_linked`/`spot_export_pricing`) get a caveat band above
the tier list: the bands are the plan's published structure, the live number above them is
what Grid Lens is actually pricing against, and the `spot` block's adder/cap/floor are
printed so the transform is visible.

**⚠ Known limitation, inherited from pricing.** `PlanFromData._in_window` checks season
and time of day but **not** a window's `days` spec, so a weekday-only Peak is charged —
and therefore highlighted here — on weekends too. ~180 of this install's cached import
windows carry `weekdays`/`weekends` (e.g. `alinta_solarbalance_choice_demand_time_of_use`).
That is a pricing bug, found 2026-11-11 while building this and logged in
`OPEN_ITEMS.md`; the rate card stays faithful to it on purpose, because a highlight that
disagreed with the bill would hide the bug instead of showing it. The `days` spec *is*
printed in each tier's time range ("3pm–9pm (weekdays)").

**Tests.** `tests/test_rate_card.py` (the payload: masks follow the matcher, tier identity
survives a shared rate, versioned plans, caps, spot, demand, credits) and
`tests/test_rate_card_popup.mjs` (the markup: exactly one tier marked per direction, stale
masks drop the highlight, capped tiers render two lines, fixed charges/credits/CL
formatting, next-change hint).

---

## 7. Greedy Consumption

**What it does.** A real-time safety net *on top of* the plan: turn a load on whenever
energy is genuinely free, regardless of what the plan scheduled for this slot. Two live
conditions, either is enough, plus a forward-looking opportunistic allowance delegated to
the LP itself (below). All fold into the same `want_on` the plan produces, so a greedy "on"
gets the identical debounce and transition-economy treatment — no separate code path, no
separate chatter risk. All are suppressed entirely under a manual override.

| # | Condition | Fires when | Can it cost money? |
|---|---|---|---|
| 1 | **Free import** | This slot's import rate is $0 (a plan's free window). | No |
| 2 | **Export surplus** | Export price is **at or below the user's Minimum Export Price** (§7a — $0 when that setting is 0/disabled) **and** the house is currently exporting at least as much as this device draws — so running it can't create new import. | No new import; forgoes only below-floor export revenue the user has said they don't want. |

**Forecast surplus is now the LP's own bonus mechanism, not a third live-evaluated
condition (cut over 2026-11-01 — was SHADOW MODE from 2026-10-16, see
`docs/GRIDLENS_CHECKLIST.md`).** The question it used to answer ("the plan will spill later,
so lend from the battery now") is an intertemporal battery question the LP solves natively
and more accurately than any controller-side approximation ever could — the old mechanism's
history (reservation clip, proportional battery-headroom gating, plan-peak SOC widening, an
SOC margin, front-loading) is preserved there, not here, since none of that code exists any
more. Today:

- Each device armed for it (`greedy_forecast_surplus` on, alongside the master Greedy
  switch, no manual override — `coordinator.py::_device_bonus_eligible`) gets a non-zero
  `bonus_value` ($/kWh, `advisory/planner.py::_BONUS_VALUE_PER_KWH`, 1c) in the **live**
  solve. `battery_optimizer.py`'s `bon_i[t]` variable then lets that device draw energy on
  top of its daily target wherever the marginal cost is at/below that value — spill priced
  at or below the Minimum Export Price, or near-free import — deciding WHEN against the
  real solved battery trajectory, SOC ceiling, and every other constraint the plan already
  reasons about, not a reservation-clip/headroom-gate approximation of it. Scoped to day 0
  (or out to an ad-hoc charge target), and it shares the device's per-slot rating with its
  planned draw (`battery_optimizer.py`'s "Bonus shares the device's rating with its planned
  draw" constraint; `consolidate_deferrable_schedule`'s slot-fragmentation cleanup treats a
  slot's existing bonus as capacity already spoken for, so it can't push the total past the
  rating either). Plan comparison never sets `bonus_value`. A min-SOC device (§ long-term
  minimum SOC) is the exception to the day-0 scope: its bonus window is the whole horizon.
- **Bonus timing: today's sunny slots first (2026-12-20).** Owner's spec: greedy surplus
  consumption drains the house battery into the device, down to its floor, to the extent
  later $0 spill (export below the Minimum Export Price) will refill it. Bonus drawn on any
  later day — or in a dark slot today — costs `_BONUS_LATER_DAY_PENALTY` (0.6c/kWh), enough
  to beat the house battery's `soc_reward` (0.03c per *slot* held, so per-hour cost doubles
  at 30-min resolution) over a full morning-to-afternoon refill, still under the 1c bonus
  value. Dark slots rank as "later", so a window closing before sunrise never drains the
  battery pre-dawn (the 2026-11-12 shape). Within that, solar-covered slots first (0.0003
  spread). Ignores `charge_timing_preference` — its "just in time" default would push spill
  soaking late. History: a flat tie-break, then a 0.2c/day ladder, both lost to
  `soc_reward` live (Xpeng home until 11:30 started at 10:30, left with the battery at 34%).
  A device under a manual Force On/Off override gets no bonus at all, and Force On's draw
  is not modelled in the plan (known gap).
- **Live control follows a planned battery drain (2026-12-20).** The modulating loop's
  battery-priority correction (pull a device back by live battery discharge) now counts only
  discharge *beyond* the plan's own `power_w` in a DISCHARGE slot — otherwise it cut the car
  every time the plan deliberately funded it from the battery. Returning a device to Auto
  waits for the re-plan (the plan in hand was solved with the override active, giving the
  device no draw) and re-ticks it the moment the fresh plan lands; battery priority also
  ignores the first 180 s after an override clears, while the smoothed discharge reading
  still reflects the override's own forced draw.
- **The per-device SOC curve (`defer_N_soc`) includes bonus draw (2026-12-19).** It used to
  integrate `def_i` only, so a bonus-only charge block drew SOC sagging through it.
- **Consolidation never touches a battery-discharge slot (2026-12-08).** The bonus makes the
  LP happy to run a device in the morning off solar + battery (refilled later from $0
  spill). `_reprice_slot` holds charge/discharge fixed, so moving that device's `def_i` out
  of such a slot to an equally-priced later one turned the discharge into a grid export the
  LP never planned — a $0 "tie" to the cost check — which then dispatched as a forced
  discharge. Slots with `discharge_kwh > 0` are now excluded from `eligible` in
  `consolidate_deferrable_schedule`, both as source and destination.
- The bonus is folded straight into `DispatchInterval.deferrable_w` — the device's real
  commanded power already includes it, so `LoadControlManager` doesn't need to separately
  add anything in for either the on/off path (`desired_on(planned_w)`) or the modulating
  30 s loop (`_modulation_target_w`'s `plan_w`). `DispatchInterval.bonus_w` carries the
  bonus-only portion separately, purely for observability. **The `planned_dispatch`
  sensor's `trajectory[].defer_N` likewise includes the bonus (2026-12-08)** — it's what
  every card plots and what the advisory card's on/off timeline judges; `bonus_N` (written
  only where non-zero) is the bonus-only breakdown. Before, `defer_N` was base-plan only, so
  a bonus-only slot (e.g. topping the EV to its SOC ceiling from the battery at 23:30, the
  last day-0 slot) showed as an unexplained battery discharge with no device series.
- `LoadControlManager._bonus_attribution()` derives display-only
  `greedy_reason="forecast_surplus"` / `forecast_target_w` / `forecast_free_kwh` /
  `forecast_needed_kwh` from the live bonus and republishes them under the SAME attribute
  names the old condition used, so the Load Control / Advisory / Power Flow cards' existing
  "soaking forecast surplus" badge and progress bar needed no changes for this cutover —
  only where the numbers come from changed. It attributes a device's current draw to the
  bonus only when the device's *base* plan (without the bonus) wouldn't have cleared its own
  on-threshold — mirroring `apply()`'s existing "don't attribute to greedy what the plan
  alone already wanted" rule — and returns nothing for a known-unplugged device, same
  discipline the shadow-mode comparison needed (an unplugged car's published target used to
  corrupt that comparison; see the checklist's 2026-10-17 entry).
- The `greedy_forecast_surplus` toggle's user-facing meaning is unchanged: "let this device
  soak forecast surplus". `greedy_blocked` can no longer read `"no_battery_headroom"` or
  `"no_ac_output_headroom"` — those were this condition's own gates; a bonus-ineligible
  reason now simply shows up as no bonus (the LP found no profitable extra energy for this
  device), not a separately-recorded block.

**Condition 2's bar is lower for a modulating load** (§6a). An on/off load has to clear
`max_w` — all-or-nothing, so turning it on when only part of its draw is covered would create
real import. A modulating load can absorb *any* surplus, so its bar is `min_w` instead. That's
the single hook `_export_surplus_threshold_w()` exists for; the on/off behaviour is unchanged.

**Condition 2's *price* bar is the Minimum Export Price (§7a, added 2026-09-11).** It used to
be a hard `export_rate ≤ $0`. Now it's `export_rate ≤ min_export_price` — the same
user-tunable c/kWh setting the battery LP already uses (`number.*_minimum_export_price`).
Rationale: most of the day a typical FiT pays a few cents; a user who has set their floor to
5c is saying "I'd rather self-consume than sell below that". With the floor at its default 0
the test is byte-for-byte the old `≤ $0`. The *power* safety check is unchanged — the house
must already be exporting at least the device's draw — so this never creates new grid import,
it only redirects export the user has declared not worth selling. Applies to both the on/off
path (`load_controller.py::_greedy_wants_on`) and the modulating fast-tick surplus term
(`load_control_manager.py::_modulation_target_w`); `greedy_reason` stays `"export_surplus"`
for both the $0 and below-floor cases. The LP's own bonus mechanism uses the same bar for
what counts as spill worth taking, so the two agree on what's wasted.

**Condition 2's two evaluations could disagree for a modulating load (fixed 2026-09-24).**
`LoadControlManager._modulation_target_w` (the 30s loop that actually writes a modulating
device's setpoint) nets the device's own already-flowing draw back into the grid reading
before judging surplus — once the device draws off real surplus, its own draw shrinks the
visible export, so without netting the loop would wrongly conclude "no more surplus" the
instant it started drawing. But `_greedy_wants_on` (the 5-minute tick that's the ONLY place
writing `greedy_reason`/`greedy_blocked` — everything the dashboard reads) compared the raw
grid reading with no such netting, so a device that was genuinely running on surplus could
show a stale `greedy_blocked`/`greedy_reason: null` right next to `modulation_source:
"surplus"` on the same card. Fix: `_greedy_wants_on` now nets `device_w` and live battery
discharge the same way `_modulation_target_w` does, both sourced from the manager and
threaded through `apply()`. See `docs/GRIDLENS_CHECKLIST.md`, 2026-09-24.

**The inverter's own AC output ceiling (found 2026-09-12) is still a live, independent
clamp — unrelated to Greedy Consumption, never gated by it.** Many all-in-one battery/PV
inverters cap total combined AC output well below what PV + battery could otherwise supply
together (confirmed on the household's own Sigenergy plant, ~10kW regardless of available PV
or battery SOC). `max_ac_output_kw` (Battery Configuration, options flow, 0 = unset, the
default) backs `LoadControlManager._ac_output_headroom_w`: `plant_output_w = load_w −
grid_w` gives live combined AC output from sensors every install already configures
(`load_power_sensor`, `grid_power_sensor`). Headroom credits back whatever's currently being
exported (`max(0, max_ac_output_kw × 1000 − plant_output_w) + export_w`) — redirecting power
already flowing out as export costs the plant nothing extra, so hitting the nominal ceiling
is harmless on a sunny, mostly-exporting day; only genuinely new demand bites. Applied as a
final live clamp in `_modulation_target_w` (`source = "ac_output_cap"`), re-evaluated every
30s regardless of which term produced the pre-clamp target — this is what catches an
uncontrolled coincidental load within one fast-tick. None (not configured) is a pure no-op.
⚠ Until 2026-11-01 this clamp's live headroom figure was also republished as
`forecast_ac_output_headroom_w` for the Power Flow/Load Control cards' "AC output capped"
notice (`acCeilingHtml`); that field was removed with the forecast-surplus cutover above (it
existed only for the deleted condition's own gate), so the notice's `modulation_source ===
"ac_output_cap"` path — the one that actually matters day to day — now shows its generic
"no spare capacity" text instead of a live W figure. Re-publishing a headroom figure from
this clamp directly (rather than from the deleted condition) is a small open follow-up, not
yet done — see `docs/OPEN_ITEMS.md`.

**Config:** the export-surplus condition needs `grid_power_sensor` — a **signed live power**
sensor, positive = importing, negative = exporting. Without it, condition #2 simply never
fires; #1 still works. Note this is a *power* sensor: the Energy-dashboard sensors
(`energy_sensor`, `solar_sensor`, `grid_export_sensor`) are cumulative kWh and cannot serve.

⚠ **`grid_power_sensor` could be silently DESTROYED by a reconfigure, and the loss was
invisible.** Found 2026-08-28: ~5 kW exported for two hours at $0 with the 1.9 kW EV charger
sitting off. The field had been set correctly and was wiped by the reconfigure wizard.

*The data-loss mechanism* (`config_flow.py::GridLensOptionsFlow.async_step_sensors`): every
key in `_ENERGY_SCHEMA_KEYS` was re-asserted as `user_input.get(key) or None`, because a
cleared `EntitySelector` submits *absent* rather than `None`. But an `EntitySelector` seeded
via `suggested_value` with an entity id that doesn't currently resolve **renders empty** — and
an untouched empty picker also submits absent. The two are indistinguishable, so a transient
condition (the inverter integration hadn't finished loading when the wizard was opened, an
entity was renamed) became a permanent deletion of a setting the user never touched, on a step
they only walked through to reach something else. Now: absent + a seeded value the picker
*could* render == cleared (honoured); absent + a seeded value that doesn't resolve == not
answered, keep what is stored (and log a warning).

*Why nothing caught it.* `grid_power_sensor` had **zero** config-flow test coverage, and the
options flow had no test coverage at all. `tests/test_config_flow.py` now covers both halves
of the clear rule plus discovery, and the preserve test was confirmed to fail against the old
code before being kept.

**It is now auto-discovered** (`_discover_grid_power_sensor`) from the install's own Power Flow
card `grid_power_entity` — the same fact, the same sign convention, already answered by the
same person. It is *not* guessed from entity names: "a power sensor with 'grid' in the name"
would happily match an unsigned import-only register, and greedy would then read a positive
import as "not exporting" forever. Silently wrong beats visibly absent. Note the HA Energy
dashboard cannot supply this field — it stores cumulative energy statistics only, never a live
power entity — which is why it is the one energy field that starts blank.

Two further changes make an empty field visible rather than silent:
- `greedy_blocked = "no_grid_power"` is recorded whenever the export price is ≤ 0 and the
  grid reading is missing/unavailable, so the state is published, not inferred.
- The Load Control card renders that case as *"Greedy: export is being wasted, but no grid
  power sensor is set"* instead of the misleading *"armed, waiting for free energy"*.
- `LoadControlManager` logs a one-shot **warning** (not debug — a debug line is invisible on
  the default install this happens on) naming the device and the fix.

**Observability** — see §11.

**Greedy energy tracking (added 2026-08-30).** A per-device `sensor.*_<device>_greedy_consumption`
entity — cumulative kWh the device drew while condition #1 or #2 above was actually driving
it, as opposed to the plan (which now includes any LP bonus) or a manual command. Feeds §1's "exclude Greedy
Consumption" plan-comparison option: without this, the `daily_kwh` figure fed to the LP for
every *alternative* plan is inflated by whatever a device opportunistically ran only because
the *current* plan happened to offer a free window — biasing the comparison toward the plan
that created the free energy in the first place.

**Files:** `greedy_energy_math.py` (pure accumulate/counter-reset logic, mirrors
`load_estimate_math.py`'s split), `greedy_energy.py` (`GreedyEnergyStore` +
`GreedyEnergyTracker` — persists via its own Store, same "manager persists, entity just
displays it" split as `load_estimation.LoadEstimator`), `sensor.py`'s
`GridLensGreedyEnergySensor`, `__init__.py::_ensure_greedy_trackers` (wiring — runs *after*
`LoadControlManager` is built, unlike `_ensure_load_estimators`, since eligibility and the
live `greedy_reason` read both come from `LoadControlManager.controllers`).

One tracker per device index that has both a real/synthetic energy sensor
(`deferrable_load_sensors[i]`) **and** a controller in `LoadControlManager.controllers` —
forecast-only and declared/"dummy" loads never qualify, since nothing decides on/off for
them so Greedy Consumption could never have driven them. Applied uniformly to on/off and
modulating (§6a) controllers alike: on every change of the device's own energy sensor, the
tracker attributes the *entire* delta since the last reading to "greedy" whenever
`controller.greedy_reason` is truthy at that moment. This is a deliberate, coarse
approximation — a modulating device's current can be a live blend of plan-driven and
surplus-boosted power, and this tracker doesn't attempt to split that blend, only to decide
whether *any* greedy influence was present. Same counter-reset guard as `LoadEstimator`'s
own-meter sampling (a device reboot resetting its energy counter is discarded, not
subtracted).

⚠ **`greedy_reason` must mean greedy was the actual reason — on/off devices only so far
(fixed 2026-08-31).** Before this fix, `DeferrableLoadController.apply()` set
`greedy_reason` purely from whether a greedy condition matched this tick, with no check for
whether the plan *itself* already wanted the device on. A switch-controlled EV charger
(§6, `switch.*`/`climate.*` devices) sitting inside its scheduled plan window — one the LP
would have turned on at the same slot with or without any spare solar — still got 100% of
its consumption tagged greedy the moment forecast surplus (or either of the other two
conditions) also happened to be true, silently inflating what §1's "exclude Greedy
Consumption" checkbox subtracts and biasing the alternative-plan comparison toward whichever
plan created that coincidence. Now `apply()` clears `greedy_reason` whenever
`desired_on(planned_w)` — the plan alone — already wanted the device on this slot, so the
device's own invariant holds: None means the plan is why it's on, greedy or not.

Deliberately **not** applied the same way to `ModulatingLoadController` (§6a, OCPP-style
setpoint devices). Its `greedy_reason` is read raw by
`LoadControlManager._modulation_target_w` to decide the forecast-surplus boost — clearing it
whenever the plan wants *any* nonzero power would starve that decision (a device charging at
a modest plan-driven rate for most of its window would never see the boost even when the
forecast genuinely clears its bar), and a `_modulation_source`-gated property override was
tried and reverted: apply() and modulate() run on separate clocks (5 min vs 30 s), so
`_modulation_source` isn't populated at the moment `status()`/tests read `greedy_reason`
straight after an `apply()` tick, breaking the existing "export surplus bar is min for
modulating" test's expectation of an immediate read. The pre-existing over-attribution this
leaves in place for modulating devices — a device already drawing plan-driven power that
greedy also tops up within the same tick still gets the *whole* delta tagged greedy, not
just the topped-up portion — remains a known, documented simplification (see above), now
joined by this one: a modulating device already fully covered by the plan can still show a
`greedy_reason` it isn't the actual cause of. Splitting that correctly needs threading the
manager's `plan_w`/`surplus_w` split (already computed in `_modulation_target_w`) down into
the controller or tracker, which is a larger change than this fix.

⚠ **Tracked going forward only — no retroactive data.** The tracker starts at 0 kWh
whenever a device first qualifies; a plan comparison over a period that predates this
feature (or predates the device being configured) has nothing to exclude, and the §1
checkbox will silently produce the same result as unchecked for that period. This is
expected, not a bug — there is no way to know retroactively which past energy was greedy.

**Power chart hatch (added 2026-08-30).** The Power Flow view's power chart
(`grid-lens-power-chart-card.js`) shades the *measured* portion of a deferrable device's
line/area with diagonal stripes wherever this tracker's sensor shows it was actually
greedy-driven, using the tracker's own colour so it never gets confused with the plan's
free-energy bands above. Sourced from `sensor.py::_build_deferrable_loads`'s new
`greedy_energy_entity` field (joined the same way `power_entity` already is) — history is
fetched separately from the base class's power/SOC fetch (`_fetchGreedyBands()`, riding
its same throttled cadence) since a cumulative counter needs delta-between-samples logic,
not the "read as an instantaneous reading" treatment every other actual series gets. A
device with no controller (forecast-only/declared) has no tracker and so is never hatched
— consistent with the tracker itself never existing for it (see above). Hovering a hatched
stretch appends "(greedy)" to that device's tooltip row; the legend only advertises the
hatch when one is actually in view (same pattern as the free-energy bands' own legend
entries).

**Disable button — hide a load from the Power Flow diagram (added 2026-09-11).** Every
node in the load fan carries a small "hide" button (bottom-left corner, `mdi:eye-off-outline`)
that turns off that device's own **"\<Name\> Show In Power Flow"** switch
(`switch.py::GridLensDeferrableVisibleSwitch`) — one per configured deferrable device,
default ON, created for ALL of them (including a forecast-only/declared load with no
control switch — it still draws a node, so it still needs the button). Turning it off is
purely cosmetic for this one card: the Load Control card, schedule card, greedy logic and
LP optimizer all keep reading `_build_deferrable_loads()` exactly as before and are
unaffected. `sensor.py::_build_deferrable_loads` resolves each switch's entity_id through
the entity registry by unique_id (`{entry_id}_deferrable_visible_{index}`) into a new
`visible_entity` field — there's no config-flow field or user-configured anchor to join on
for this one, unlike `switch_entity`/`soc_entity`; the switch itself is the thing being
referenced. The card's `_isLoadVisible()` fails open on a missing entity (an old config
entry mid-setup) rather than hiding every load. **No "show hidden loads" affordance on the
diagram itself** — a hidden load stays hidden until the switch is turned back on from its
own entity page (Settings → Devices → Grid Lens, entity category Config), the same
re-enable path the "Show Classic/Scene Power Flow" layout toggles already use.

**Same switch also hides the device from the Power chart and Plan Comparison (added
2026-09-13).** Still purely a display filter — daily_kwh keeps feeding the LP for every
alternative plan, and Load Control/schedule/greedy logic are still untouched; only where
a hidden device's own line/bar would otherwise be drawn disappears.
- **Power — measured & forecast chart** (`grid-lens-power-chart-card.js`): client-side,
  since this card already reads `hass.states` directly. `_isDeferVisible(i)` joins
  `_deferSensorIds[i]` (the trajectory's `deferrable_sensor_ids`, which can drop a
  zero-`daily_kwh` device and so isn't positionally aligned with the raw
  `deferrable_loads` attribute — see `advisory/coordinator.py`'s `_device_override`
  comment) against the `deferrable_loads` attribute's `visible_entity` field, same
  fail-open semantics as the Power Flow card. Gates the legend entry, the forecast +
  measured series, the greedy hatch band, the per-device SOC curve/ceiling line, and
  both tooltip rows (hourly-hover and pure-history) — a hidden device produces literally
  no visual output on this chart, not just a dimmed one.
- **Plan Comparison** (`grid-lens-card.js`): this card deliberately never stores the
  `hass` object (GC pressure — see its `set hass()` comment), so it cannot read switch
  state client-side. Filtering happens server-side instead, in
  `plan_calculator.py::calculate_plan_costs`, via the new `_deferrable_visibility()`
  helper — the same entity-registry lookup as `sensor.py::_build_deferrable_loads`,
  independently resolved (this class has no reference to that method's `ent_reg` call).
  A hidden device's entry is dropped from the `deferrable_devices` list sent to the
  frontend (both the streaming `plan` event and the final payload) and its slice of
  every hourly slot's `deferrable_per_device` array is dropped at the same position, for
  both the LP-schedule-based profile (alternative plans, `day_profile`) and the
  hour-of-day-average profile (current plan / non-battery-optimized plans, keyed off
  `deferrable_per_sensor_hod`) — two different index spaces (`deferrable_loads`'
  filtered-by-having-stats order vs `self.deferrable_load_sensors`' raw config order),
  each filtered independently by sensor_id/position rather than assumed to match.
  `deferrable_hod_avg`/`deferrable_kwh` (the combined-across-devices total) are
  deliberately left untouched, same rationale as "Exclude Greedy Consumption": that's
  real physical energy the household total must keep reflecting, only the per-device
  breakdown line disappears.

⚠ **Band width is capped at `MAX_GREEDY_STEP_MS` (5 min) — fixed 2026-09-02, was painting
whole plan-driven sessions as greedy.** The tracker sensor is edge-triggered: it only writes
a new recorded sample when its counter actually ticks up, never a periodic "still greedy"
heartbeat. `_fetchGreedyBands()` originally drew a band from the *previous* recorded sample
straight through to the one where an increase was detected — correct for a genuinely
continuous greedy run (which does emit dense ~60s samples that chain together), but wrong
whenever the gap between two real samples is large: user-reported and confirmed live on
2026-09-02 — a single 0.02 kWh bump at 14:30 after a flat overnight baseline (the day's only
other "sample" was the synthetic value-at-midnight row HA's history API synthesizes for the
query window's start) rendered as one band from midnight to 14:30, hatching an entire
plan-driven EV charging session (14.7 kWh, ~all of it plan-attributed per the 2026-08-31
fix) as if it were greedy. Each step's band now ends at the later sample but starts no
earlier than `t1 - MAX_GREEDY_STEP_MS`, matching `LoadControlManager`'s 5-minute tick (no
single step can represent more greedy duration than one tick's worth, since `greedy_reason`
is only re-derived that often). Genuinely continuous stretches are unaffected — their
samples are well under 5 minutes apart, so the cap never engages and the existing
touching-interval merge still chains them into one long band.

### 7a. Minimum Export Price

**What it is.** `number.*_minimum_export_price` (c/kWh, `NumberMode.BOX`, default 0 =
disabled, range 0–50, step 0.5). RestoreEntity — its state *is* the live setting, picked up
without a reload: by the battery LP on its next run (§7's "Minimum export price" objective
term — below this the LP values export at $0 and prefers a deferrable load or holding
charge, including via its own bonus mechanism, §7) and by Greedy Consumption's live
export-surplus bar (condition 2) on its next 5-minute tick — both widen from `≤ $0` to
`≤ this`. Set it aggressively (e.g. 5c when the plan shows a day of 3c export) and a
Greedy-enabled load with Forecast Surplus on will start early off the battery rather than
wait for the spill; set it to 0 and every bar reverts to `≤ $0`.

**It also gates forced discharge (2026-12-08).** A discharge slot whose export rate is below
the floor never counts as battery export (`advisory/planner.py::_export_w` returns 0), so the
executor runs it as self-consumption instead of a forced battery-first discharge. The LP
values that export at $0, so it can never be the reason for the discharge — forcing it only
sells stored energy below what the user said it's worth, and on Sigenergy the battery-first
mode also throttles PV to make room (09:15 that day: PV 5.6 → 0.7 kW in one tick while the
battery sold at 3c under a 5c floor). Paid windows at/above the floor are unaffected.

**When it's offered.** Created when the install has a battery **or** at least one deferrable
load (`number.py::async_setup_entry`) — so a battery-less house with a Greedy-enabled pool
pump still gets the knob. Config-flow no longer writes the key; `entry.data` only carries
the pre-entity fallback (0.0 in practice).

**Files:** `number.py::GridLensMinExportPriceNumber`, `runtime_settings.get_live_number`
(shared live-read), `plan_calculator.py::_get_min_export_price` (LP side),
`load_control_manager.py::_min_export_price` (Greedy side), `battery_optimizer.py`
(`r_exp` floor), `const.py::CONF_MIN_EXPORT_PRICE`.

---

## 8. Weekly schedules (allowed run times)

**What it does.** A 7 × 48 (per-weekday, half-hourly) grid of when each deferrable device is
*allowed* to run, painted on a dashboard card. Feeds the LP as a per-slot availability mask,
and optionally gates Greedy Consumption.

**Services:** `grid_lens.set_deferrable_schedule`, `grid_lens.clear_deferrable_schedule`.
**Card:** `grid-lens-defer-schedule-card.js`. **Store:** `deferrable_schedules.py`.
**Helpers:** `schedule_grid.py` (`slot_allowed`, `week_from_hours`, `rolling_window_hours`).

**Fallback chain:** stored weekly grid → all-allowed. This is now the *only* place a
sensor-backed device's availability window is set — the config-flow's old static
`deferrable_load_hours` field (a comma-separated-hours text box per device, from before this
card existed) was removed 2026-08-02 as redundant with it. Both layers **fail OPEN** — a
malformed/missing store must never silently pin a device off, it just means unrestricted.

**Gotcha:** the optimiser's first day-chunk is anchored to *now*, not local midnight, so it
spans two weekdays. "Hours available in the next 24 h" (`rolling_window_hours`) is the right
bound for anything user-facing, not "allowed hours per day".

**Unpainted-aircon nudge** (added 2026-08-11). "Fully unrestricted until painted" is a
reasonable default for a pool pump or EV charger, but a worse trap for a `climate.*`-
controlled device (aircon, added §5/§6, 2026-08-02): comfort, not price, decides when it
needs to run, so an unpainted one lets the LP assume it can shift a whole day's runtime to
3am — in plan comparison *and* the real dispatch/control plan, since it's the same LP
(§0/§2). `_notify_unpainted_climate_schedules` (`__init__.py`, runs once per setup/reload
right after the schedule store loads) fires a persistent notification naming every
`climate.*`-backed deferrable device with no stored weekly grid, pointing at the Deferrable
Loads dashboard card; it self-clears once every such device has a schedule painted. This
only prompts — it doesn't change LP behaviour or force a default schedule, and a
`switch.*`-controlled device (pool pump, EV charger) is never flagged.

**Run mode + daily run hours** (added 2026-12-18, `run_mode.py`, `run_mode_store.py`).
Two per-device settings, both plain entities so automations can drive them, and both on
the schedule card above each grid:
- `select.*_run_mode` — **Optimise within schedule** (default; everything above) or
  **Always run in schedule**: the painted grid becomes *must-run*, a timer (pool-pump
  use-case). On for every painted half-hour, off for every unpainted one, no price, battery
  or greedy decision. The LP gets `fixed: True` (`advisory/coordinator.py`
  `_deferrable_for_horizon`, and `plan_calculator`'s plan-comparison mask builder), which
  pins `def_i[t]` to `max_kw × dt × mask[t]` (lb = ub) and skips the device's daily-total
  rows, SOC tracking, bonus block and consolidation. The battery and every other device are
  planned around it. Live control: `LoadControlManager._always_run_now` → `controller.apply(
  fixed_on=…)` follows the grid directly, with no debounce, and **keeps ticking through a
  stale or missing plan**. That matters because an LP fallback (greedy) plans every
  deferrable at 0, which would leave the pump off. Force On/Off and the SOC cutoff still
  win. Status: `note` = `always_run_on`/`always_run_off`, `greedy_blocked` = `always_run`.
  **Always with no painted schedule = optimise behaviour** (the card warns), not 24/7 and
  not never. Not offered for modulating devices (an EV charger's setpoint is about how much
  power, not a timer).
- `number.*_daily_run_hours` — 0 = off (kWh history as before). Otherwise
  `plan_calculator._get_deferrable_data` replaces the 14-day kWh average with
  `hours × max_kw`; the LP's per-slot cap is `max_kw × dt`, so it plans exactly that many
  full-power hours in the cheapest allowed slots. Today's progress is the **control
  entity's real on-time** (`coordinator._apply_run_hours` / `_runtime_today_hours`, recorder
  state history; a climate entity counts any non-off state), fed in as
  `consumed_today_kwh = runtime × max_kw`, so a pump drawing below its rated kW still gets
  the full hours. No control entity → energy-based progress. Daily Target % scales it;
  Today Boost (kWh) beats it and switches progress back to energy. Ignored in Always mode.
- **Attribute gotcha:** both entities publish `run_mode_sensor_id`, deliberately *not*
  `deferrable_sensor_id`. Several card finders (boost-tuning card, `resolveBoostEidFor`,
  the Power Flow popup) treat "a number.* with deferrable_sensor_id and no role marker" as
  Today Boost.

---

## 9. Today Boost

**What it does.** Overrides a device's daily kWh target for today only — "the EV needs 25 kWh
tonight, not its usual 13". `number.*_<device>_today_boost`, 0 = use the 14-day historical
average.

**Files:** `number.py`, `deferrable_overrides.py`, `override_expiry.py`.

**History chart.** Each device's row shows a 14-day daily-kWh chart next to its Today Boost
input (including today, partial) plus the average of the completed days — the same 14-day
window `load_history.py` averages for the optimizer's own default, so the number the chart
centers on is the number Today Boost is overriding. A smooth gradient area/line chart
(`sparklineHtml`, `grid-lens-chart-common.js` — rewritten 2026-09-24 from an original
discrete-bar version once the row had a full line's width to give it), with a per-day hover
dot (same custom tooltip as everything else on the row), weekday initials along the bottom,
and a dashed average reference line. Deliberately still monochrome, not colour-coded per
device — a single-series magnitude read, not an identity to keep consistent with other
cards' per-device colours. Fetched client-side via the recorder's
`recorder/statistics_during_period` WS call (`period: 'day', types: ['change']`), cached per
device for 15 minutes (`fetchDailyHistory`/each card's own `_pollHistory`/`_dtPollSparkline`)
— no new backend entity or config. A device with fewer than 2 days of recorder statistics yet
(freshly added sensor) shows a "Not enough history yet" placeholder at the same fixed size,
rather than an error or a layout shift.

**Row order — by average daily consumption, descending (2026-09-24, user request).** Both
places this row renders (the standalone Load Control card and
`grid-lens-advisory-card.js`'s merged per-device panel, §6b) sort devices by the same
average the history chart centers on, biggest consumer first — not the `deferrable_loads`
attribute's raw config order every OTHER card that reads it still uses (the Power Flow
diagram, the Power Chart's stacking, this card's own recommended-on/off timeline further
down). A device with no history loaded yet sorts last and can jump up once its own average
arrives; each card sorts independently off its own history cache, so a device may not sit at
exactly the same row position on both cards while data is still loading, though it settles
identically once both caches are warm.

**Behaviour**
- Carryover is deliberate and bounded: a boost persists across the post-midnight slots the
  plan is already relying on it for, then expires — it can't silently inflate `daily_kwh`
  every day forever.
- A target above what the availability window can physically deliver is silently clamped by
  the LP, which reads as "my boost did nothing" — so the **card shows the ceiling**
  (`max_kw × rolling window hours`) at the input.

---

## 9a. Ad-hoc charge target

**What it does.** A one-off "charge to X% by a datetime" target on an SOC-tracked
deferrable load — e.g. "100% by 7am Saturday" before a trip. Unlike Today Boost (a
kWh number with no deadline), this is a percent + a deadline: the optimizer still
picks the cheapest/solar-heavy slots between now and the deadline, only forcing
full-power charging in the run-up if it must, to guarantee the target is met in
time. Set via two paired entities per SOC-tracked device — `number.*_charge_target_percent`
and `datetime.*_charge_target_time`, shown together on `grid-lens-charge-target-card` (in
Settings → Charge Targets, seeded automatically for any install with at least one
SOC-tracked device) — or equivalently the `grid_lens.set_charge_target` /
`grid_lens.clear_charge_target` services (handy from an automation/script; the card stays
in sync with a service-set target live, via a dispatcher signal — no restart needed). Only
available on a device with an SOC sensor + capacity configured (the same
CONF_DEFERRABLE_LOAD_SOC_SENSORS/_CAPACITY_KWH fields the day-0 SOC ceiling uses —
see §5) — the target math needs a live SOC reading and a capacity to know how many
kWh are actually needed.

**Auto-clears itself** once the live SOC reaches the target percent, or once the
deadline itself passes — no manual clearing needed after use (unlike Today Boost,
which persists until zeroed; a dated target has a natural end condition Today Boost
doesn't). Setting the percent entity to 0 (or calling `clear_charge_target`) cancels
it early.

**A target above the standing SOC ceiling (`soc_max_percent`) temporarily raises it**
for the occasion — a everyday 80% longevity cap doesn't block an explicit "100% for
this trip" request.

**Files:** `number.py` (percent entity), `datetime.py` (deadline entity),
`www/cards/grid-lens-charge-target-card.js` (dashboard card, auto-discovers the entity
pairs via `charge_target_role`/`deferrable_sensor_id` state attributes),
`charge_target.py` (pure maths — slot rounding, reach/expiry, store read/write;
`tests/test_charge_target.py`), `charge_target_store.py` (shared Store; `update_signal` —
the dispatcher signal both entities and the card's underlying tiles refresh from when the
OTHER write path, e.g. the service, changes a target),
`services.py`/`services.yaml` (`set_charge_target`/`clear_charge_target`),
`advisory/coordinator.py` (`_charge_target`, wired into `_deferrable_for_horizon`),
`battery_optimizer.py` (`track_slots`/`floor_slot` — generalizes the day-0-only SOC
floor to bind at an arbitrary slot, even past midnight; see the `_lp_scipy` module
docstring for why a one-off dated floor is safe where a recurring one would not be).

**Horizon limit.** The deadline only binds once it falls within the current rolling
horizon (~24-48h) — set further out, it's simply not yet in view and the device
stays on its usual Today-Boost/historical-average floor until a later replan brings
the deadline into range. This is the existing rolling-horizon behaviour, not a bug
specific to this feature.

**Verified live (2026-09-14)** against the dev rig: a real target set on Wattpilot/XPENG
(95% by +3h, against its 85% standing ceiling) solved clean, raised the effective ceiling,
and matched hand-derived kWh figures exactly; a no-target tick reproduced the original
day-0-only behaviour unchanged. `battery_optimizer._lp_scipy` still can't be exercised in
this dev container itself (no scipy — confirmed again, see `tests/test_demand_charge.py`'s
header), so this was checked on the live instance, not here. See
`docs/GRIDLENS_CHECKLIST.md` 2026-09-14 for the full run (including a dispatcher/thread bug
in the `number`/`datetime` entities' live-sync found and fixed during this check).

**`grid-lens-charge-target-card` is unclicked** — added 2026-09-15, `node --check`'d clean
and the entities/attributes it auto-discovers off (`charge_target_role`,
`deferrable_sensor_id`) were confirmed live via the API, but this dev container has no
browser/display to actually render a Lovelace card in, so the card itself needs the owner
to look at it before this is "done" the way a curl-tested API change is done — same caveat
as `gridlens-editor` (docs/CLAUDE.md).

---

## 9b. Daily Target

**What it does.** Scales a deferrable device's daily-kWh target as a **percent of its
14-day average** — "the EV's battery is big enough it doesn't need a full charge every
day, dial it to 40%" or "skip hot water, it's going to rain, dial to 0%" — without
hand-computing an absolute kWh figure the way Today Boost (§9) requires. A **master**
target (`number.*_daily_target_master`) sets the default for every device with no pin of
its own; setting a **per-device** target (`number.*_<device>_daily_target`) **replaces**
the master's influence on that device (not multiplicative — pinning the EV to 100% while
the master sits at 60% for a cloudy day means the EV alone still gets its full usual
target). Values above 100% are allowed (e.g. 150% ahead of a run of cloudy days).

**Where it lives (relocated 2026-09-22).** The default, always-visible home is
`grid-lens-advisory-card`'s **compact header** — the "Optimiser & Plan" bar at the top of
the **Power Flow view** (the landing page): both solar forecast boxes and the master
slider sit right in that header, with a chevron expander next to the slider that drops
down the full per-device list on demand, so the collapsed bar stays a genuinely slim
status line. The original standalone `grid-lens-daily-target-card` (master slider + solar
header + every device, always expanded) still exists and is still registered as a
Lovelace resource, but is no longer seeded onto the default Settings view — it's there for
anyone who wants Daily Target as its own card on a different dashboard. Both cards are
built from the SAME exported functions in `grid-lens-chart-common.js` ("Daily Target
helpers" section) rather than keeping two copies that could drift — one slider per device
with its 14-day average and computed "≈X kWh at this rate" readout, a "Follow master"
reset button when a device is pinned (a passive "Following master" marker in the same spot
when it isn't — added 2026-10-16 after the button's absence read as a missing feature), and **both today's remaining forecast solar and
tomorrow's** (with a placeholder weather icon each) for context while dialing.

**That same per-device expander is no longer Daily-Target-only (2026-09-24, see §6b).**
Each expanded row now ALSO carries the full load-control row — Today Boost, Greedy toggles,
Off now/On now/Auto, live status, the estimator debug panel — alongside this section's
slider, so a reader landing here should know the expander is a merged panel, not a
Daily-Target-exclusive one.

**Named "Daily Target", not "Tomorrow Planning" (its original name — renamed 2026-09-22,
same day it shipped).** The feature grew out of investigating a "battery charged off grid
for no reason" report (see the checklist's 2026-09-21 entry): the charge was actually
rational (a real next-evening VPP export window), but exposed that there was no way to
tell the optimizer "the EV doesn't need its usual full charge" to reduce that kind of
grid top-up. "Tomorrow Planning" was the first name, matching the evening-before-checking-
the-forecast mental model — but it's mechanically wrong: the LP applies the SAME scaled
`daily_kwh` figure to **every day-chunk in its rolling horizon**, and it takes effect from
the very next advisory tick (~2 min) regardless of what time of day you set it. Set it at
8am on a rainy morning and it caps what's left of TODAY too, not just tomorrow — "next 24
hours" would be *even less* accurate, since it implies a bounded window when the real
behaviour is "this daily figure until you change it back," persisting across every day in
the horizon, not just the next 24h. Renamed to a term that doesn't imply a specific day at
all.

**Day-boundary fix (2026-09-23).** For the feature's first day live, "day-chunk" secretly
meant a rolling 24h window counted from whenever the advisory solve last started, not a
real calendar day — found live when an EV charger scaled to 25% (~2.5kWh) on a cloudy day
had that entire target scheduled for the **following, sunnier morning** instead of that
day, defeating the whole point of a same-day reduction (see the checklist's 2026-09-23
entry). Fixed in `battery_optimizer.py` (`slot_day_index`/`_day_groups`, built per-horizon
from `retailer_plans.slot_calendar_day_index`): every day-chunk, including today's, is now
bound to a real local calendar date. A same-day target is satisfied within today's actual
remaining hours and can no longer be quietly fulfilled a day later just because that day
happens to be cheaper — the "next 24 hours" mental model above is now also literally
correct for what's left of today, not just close enough.

**The rainy-morning case, specifically — what it can and can't do.** Using it in the
morning for the current day works exactly like using it the evening before for the next
one: same store, same mechanism, no special-casing needed. But it only affects **energy
not yet drawn**. If a device (the EV, say) already finished its charge overnight before
you noticed the rain and dialled things down at 8am, the lower target won't claw that back
— it just caps further draw for the rest of today (and every day after, until reset). For
a device that hasn't run yet today (hot water heating in the afternoon), the morning
adjustment fully applies. This is why the card shows **both** today's remaining forecast
and tomorrow's, not just tomorrow's — a tomorrow-only header would be the wrong number to
look at on a rainy morning, actively misleading someone using the feature for today.

**Already-drawn accounting fix (2026-09-24).** "Caps further draw for the rest of today"
above was the *intent* from day one but wasn't actually true until this fix: today's day-0
target (both the flat per-device equality and the EV/SOC floor's no-active-charge-target
branch in `battery_optimizer.py`) was computed as `daily_kwh × (remaining slots today /
slots_per_day)` — a pure time-fraction proration with **no knowledge of energy already
metered today**. Found live: a Wattpilot's target was dialled down to 20% (~2.1 kWh)
mid-afternoon, well after Greedy Consumption had already charged ~8.9 kWh off real solar
surplus that day — the plan still demanded a further ~0.7 kWh that evening, off grid power,
because the proration re-derives a fresh fractional slice of the total regardless of what
already happened. Fixed with a new optional `consumed_today_kwh` field (per-device dict,
populated by `advisory/coordinator.py._consumed_today_kwh` from live statistics since local
midnight): when present, today's target becomes `max(0, daily_kwh - consumed_today_kwh)` —
the real remaining balance — via the new `battery_optimizer._day0_target_kwh` helper.
Absent (the default — `plan_calculator.py`'s plan-comparison backtest never sets it, same
reasoning as `soc_initial_percent`) reproduces the old proration byte-for-byte. See
`tests/test_day0_target_kwh.py` and the checklist's 2026-09-24 entry.

**Slider commit-on-release fix (2026-10-16).** Both cards commit a dragged slider's value
from their window `pointerup` handler (`_dtCommit`/`_commit`), not only from the input's own
`change` event. Browsers fire `change` *after* `pointerup`, and the drag-deferred repaint
that `pointerup` runs was replacing the `<input>` first — so `set_value` was never sent, and
the slider snapped back to the old value once its 15s local pin expired. Nearly every drag
was affected on a live install, because the advisory card's repaint signature changes every
few seconds with power readings. A side effect: per-device sliders could never pin, so no
"Follow master" button ever appeared.

**Why 0% can't mean "clear" here (unlike Today Boost's 0 kWh).** Today Boost's 0 kWh is
meaningless as a boost, so it doubles as the "unset" sentinel. Daily Target's 0% is a
*meaningful, explicit* target (skip the device entirely), so it can't do double duty —
clearing a device's pin (falling back to the master) is its own action, either the card's
"Follow master" button or the `grid_lens.clear_daily_target` service. Writing any value,
including 0, via the number entity always pins.

**Persistence — deliberately NOT auto-reset at midnight**, even though that was the
initial instinct (mirroring what Today Boost *used* to do). `override_expiry.py`/
`daily_target_rules.py` document why: the advisory LP plans on a rolling horizon, so a
plan built before midnight can already be relying on a scaled target for a still-future
slot — auto-expiring it mid-plan would silently revert the plan out from under itself with
no notice, exactly the 2026-07-31 Today Boost incident this avoids repeating. A pinned
target instead persists until explicitly changed, with a once-per-day persistent
notification if it's still active past the day it was set (same UX as Today Boost's own
carry-over notice).

**Interaction with Today Boost (§9) and the ad-hoc charge target (§9a).** Ordering in
`advisory/coordinator.py._deferrable_device_params()`: Daily Target's percent-scale
(`_apply_daily_targets`) runs first, adjusting the historical `daily_kwh` baseline; Today
Boost's absolute override (`_apply_overrides`) then runs on top and **wins outright** for a
device where it's active — a same-day "I need X kWh today" is a more specific signal than a
percent-of-average. A device with an **active ad-hoc charge target** bypasses both: the LP
uses the target's SOC-gap floor instead of `daily_kwh` while the target is live
(`battery_optimizer.py`'s `ev_soc_idx` path, §9a) — the card annotates a device's row when
either of these is overriding its slider so the number displayed isn't mistaken for what
will actually happen.

**Weather icons are a placeholder.** There's no real weather-condition data behind them —
just a self-relative bucketing of forecast kWh against the best comparable day visible in
the same Solcast forecast array (never a hardcoded absolute kWh number, so it reads
sensibly on a 3kW system and a 15kW system alike). See the card's `weatherFor()`/
`_solarSummary()` — the intended swap point for nicer rendered/animated icons later. Any
AI-generated icon/animation art for that would live in `gridlens-api`, never in this public
repo, per the project's asset-location rule; plain mdi icons (as shipped) are fine here.

**Scope note.** Only devices with a real energy sensor (`CONF_DEFERRABLE_LOAD_SENSORS`) get
a Daily Target entity, same set as Today Boost. Declared/estimated ("dummy") devices
(`CONF_DEFERRABLE_LOAD_DUMMY_*`) are not included — they're not currently part of the live
advisory/dispatch plan at all (`_deferrable_device_params()` only calls
`calc._get_deferrable_data()`, which is sensor-history-only; declared loads are parsed by
a separate `_parse_declared_loads()` used only by the plan-comparison path), a pre-existing
gap this feature didn't create and doesn't fix.

**Files:** `daily_target_rules.py` (pure carry-over logic, no HA imports —
`tests/test_daily_targets.py`), `daily_targets.py` (shared `Store`-backed
`DailyTargetStore`), `number.py` (`GridLensMasterTargetPercentNumber`,
`GridLensDeferrableTargetPercentNumber` — join key `deferrable_sensor_id` +
`daily_target_scope` state attributes, disambiguating from Today Boost/charge-target's own
use of `deferrable_sensor_id`), `services.py`/`services.yaml`
(`set_daily_target`/`clear_daily_target`), `advisory/coordinator.py`
(`_apply_daily_targets`, called before `_apply_overrides` in `_deferrable_device_params`),
`www/cards/grid-lens-chart-common.js`'s "Daily Target helpers" section (resolvers,
`solarSummary`/`weatherFor`, `fetchDailyAverageKwh` — shared by both card files below),
`www/cards/grid-lens-advisory-card.js` (primary home, compact header — `_dt*` methods; the
expanded per-device panel these methods build now also carries the merged load-control row,
§6b, via that same file's "Load control helpers" section),
`www/cards/grid-lens-daily-target-card.js` (standalone card, unseeded but still available).

**Unverified** — added 2026-09-21, renamed + today/tomorrow forecast header added
2026-09-22, relocated into the advisory-card header (and the shared logic centralised into
`grid-lens-chart-common.js`) later the same day. `py_compile`/`node --check`'d clean at
every step, the pure carry-over logic unit-tested, and the backend round-trip (services →
entities → advisory log lines showing a scaled `daily_kwh`) was live-verified on the dev
rig repeatedly. The card's visual layout (including the weather-icon boxes and the new
expander) is **not yet clicked through by the owner** (no browser/display in this dev
container — same caveat as `grid-lens-charge-target-card` above and `gridlens-editor`,
docs/CLAUDE.md). Two real bugs were already caught and fixed via live verification before
the owner ever saw it working: (1) the number entities went stale when written through the
new services (a path other than the entity's own slider) until a
`charge_target_store.py`-style dispatcher signal was added — see
`feedback_store_backed_entity_dispatcher_sync` in the assistant's own memory notes for this
repo; (2) a method/property name collision (`_masterEid` used as both a class method and a
cached instance property) crashed the original standalone card on its second `hass`
update, surfaced only in the browser as "configuration error", not by `node --check` — see
`feedback_js_card_name_collision_check` for the grep-based check now run before shipping
any card change.

---

## 9c. Charge timing preference

**What it does.** Per SOC-tracked deferrable device, a `select.*_charge_timing_preference`
entity with three options — **Prefer early**, **No preference**, **Prefer just-in-time**
(default) — controlling WHICH pre-deadline slot(s) the optimizer uses to satisfy that
device's floor, not how much or by when (those are unchanged — §9a's ad-hoc charge target,
or the everyday day-0 ceiling when no ad-hoc target is active).

**Why it exists.** `battery_optimizer.py`'s floor row (`Σ def_i[t]` for `t < floor_slot[i]`
`>= target`) only bounds the *cumulative* energy charged by the deadline — it prices no
preference between the pre-deadline slots that satisfy it. When several are cost-tied (a
flat overnight tariff, most commonly), the LP has no cost reason to prefer one over another,
and in practice the solver's own degenerate-vertex choice front-loads the charge — an EV
set to "100% by 6am" reaches it hours early and then sits fully charged the rest of the
night, which is bad for battery longevity. "Prefer just-in-time" breaks that tie the other
way (nudges the charge toward the *last* feasible slots before the deadline); "Prefer early"
breaks it the original way, on purpose, for anyone who'd rather have headroom sooner.
"No preference" adds nothing — solver behaviour identical to before this feature existed.

**Solar coverage outranks the clock (2026-11-12).** Both "early" and "just-in-time" are a
tie-break *within the slots the forecast sun can actually run the device in*: a slot whose
own forecast surplus (`solar - load`, i.e. before the battery or the grid contributes
anything) covers the device's full rating is preferred over any slot that cannot, whatever
the timing preference. So "Prefer early" means **the earliest slot the sun can run the
device in**, not the earliest slot on the clock. Slots that nothing can cover (a thoroughly
overcast day) are ordered by *descending* surplus rather than by the clock, so flexible load
still follows whatever sun there is instead of silently reverting to earliest-first. Only
"No preference" is exempt — it means "add no tie-break at all", an explicit opt-out, so it
keeps the original earliest-first fill.

Why: the tie this feature breaks is wider than a flat overnight tariff. `def_i` has no direct
objective cost and a battery discharge offsets grid import *regardless of which load consumes
it*, so on any day the plan expects the battery to refill and spill anyway, "battery →
deferrable load now" and "battery → house load, deferrable load waits for solar" price
**exactly** the same. Clock-only "Prefer early" resolved that toward running a flexible load
off stored charge at dawn: on 2026-11-12 the EV was planned to take 2.949 kWh in an 08:00 slot
holding only 1.08 kWh of surplus, draining the house battery 18.2% → 10% on an overcast
morning (third occurrence; 2026-11-05/06 were the same tie in the pre-dawn, grid-import
shape). That is cost-neutral **only while the forecast holds and the battery really
delivers** — when either fails, the household pays for both loads and the next replan
re-offers the same headroom, so it never self-corrects. Preferring the slot that can pay for
itself out of its own sunlight is strictly the safer side of a tie and costs nothing when the
forecast is right. Verified against a real scipy solve on that morning's own forecast:
`prefer_early` slot-0 draw 2.585 kWh → 0.000 kWh, energy relocated to 12:00–14:00 (the
earliest slots whose surplus clears the charger's 3.84 kWh/slot rating), `net_cost` unchanged
at -11.7435 in both — i.e. a pure tie-break, no price consequence. The ordering lives in
`battery_optimizer._solar_first_slot_order` and is shared by both layers below, so the
objective and the post-solve consolidation cannot disagree.

**How the tie-break works — two layers, both required.** (1) A tiny per-slot cost is added to
`def_i[t]`'s objective coefficient for `t` in `[0, floor_slot[i])`, spread evenly across that
device's own window so a long window (a next-morning deadline) gets no bigger a total nudge
than a short one (a same-afternoon one). Total swing across the whole window is capped at the
SAME proven-safe magnitude as the existing `soc_reward` degeneracy regularizer (0.0003 $/kWh —
calibrated there: 0.001 measurably distorts real decisions, this doesn't; see §2), so it can
only ever resolve a genuine tie between equally-priced slots, never outweigh an actual price
difference. The nudge is spread across the slots in `_solar_first_slot_order`'s order, so the
solar-coverage grouping above is encoded *inside* that same fixed 0.0003 budget rather than
competing with it for magnitude — nothing about the calibration changed in 2026-11-12's fix.
(2) `consolidate_deferrable_schedule`'s post-LP pass (`_consolidate_device_day`, below) ALSO
needs to know the preference, and uses the same `_solar_first_slot_order` ordering — see the
2026-09-28 bug note below for why (1) alone isn't sufficient, and note that a clock-only
ordering left in layer (2) would silently undo layer (1)'s solar grouping in exactly the same
way. In that pass, unit cost remains the PRIMARY sort key, so its hard "can only ever keep
cost the same or improve" guarantee is untouched — solar coverage only re-breaks ties.

**Live bug found and fixed 2026-09-28, same day as the feature's initial ship: the objective
tie-break alone did nothing.** First live check showed the owner's real "100% by 6am" EV
target still front-loading (00:00–03:30 of an available 22:00–06:00 flat-rate window) with
"Prefer just-in-time" selected. Root cause: `optimize_hourly_schedule` calls
`consolidate_deferrable_schedule` AFTER the raw LP solve, specifically to collapse a
fragmented per-slot allocation into one contiguous block (§ "why this exists" in that
function's own docstring — unrelated to this feature, added 2026-07-24). That pass's tie-break
for cost-tied slots was hardcoded "earliest first," with zero awareness of
`charge_timing_preference` — so even though objective layer (1) was verified (via temporary
diagnostic logging) to correctly cost early slots higher and late slots at 0, layer (2) simply
re-flattened the result back to earliest-first a few lines later, silently discarding the fix.
Confirmed via full-precision rate logging that the window really was an exact tie (`0.21626`
$/kWh, bit-for-bit identical, not a rounding artifact) — ruling out "real price difference"
before looking for a code bug. Fixed by giving `_consolidate_device_day` (renamed from
`_front_load_device_day`, since it's no longer always front-loading) a `preference` parameter:
`prefer_early`/`no_preference`/unset all still fill earliest-first (byte-identical to
before this feature existed, and the correct default for the *entire rest* of the deferrable
system — pool pumps, hot water, etc. — which never populate this field at all and must never
be affected by it); `prefer_just_in_time` (or any other non-empty, unrecognised value) now
fills latest-first instead. Re-verified live after the fix: the same EV target now runs
02:30–05:30, ending exactly at the 06:00 deadline instead of finishing at 03:30 and sitting
full for 2.5 hours. See `docs/GRIDLENS_CHECKLIST.md` 2026-09-28 for the full investigation.

**Scope.** The `select` entity and the *objective-level* nudge apply to any device with SOC
tracking configured (same `CONF_DEFERRABLE_LOAD_SOC_SENSORS`/`_CAPACITY_KWH` gating as §9a) —
both while an ad-hoc charge target is active AND on the everyday day-0 ceiling floor when one
isn't, since both share the exact same `floor_slot`/`ev_soc_idx` mechanism in
`battery_optimizer.py`. Devices without SOC tracking (a pool pump, a dishwasher) get no
entity — there's no "sitting fully charged" concept for them to tie-break.

The *consolidation* pass runs for every deferrable device regardless, so since 2026-11-12 a
non-SOC device's cost-tied energy is also packed solar-covered-slots-first (its preference
field is `''`, which keeps the earliest-first direction it always had — only the grouping is
new). Plan comparison (`plan_calculator.py`) goes through the same pass and never populates
the field either, so it gets the same treatment; the pass's "never increases cost" guarantee
bounds the blast radius, and the nudge is ~$0.0002/day of objective weight in total.

**Files:** `charge_timing_preference.py` (pure enum + rank maths, no HA imports —
`tests/test_charge_timing_preference.py`), `charge_timing_preference_store.py` (shared
`Store`-backed `ChargeTimingPreferenceStore`; `update_signal`), `select.py`
(`GridLensChargeTimingPreferenceSelect`, one per SOC-tracked device — `deferrable_sensor_id`
+ `charge_timing_preference_role: 'select'` state attributes, the latter the actual
discriminator the card scans for since a plain deferrable-device select already exists for
a different purpose, the Force On/Auto/Off load override), `advisory/coordinator.py`
(`_charge_timing_preference`, folded into `soc_kwargs` inside `_deferrable_for_horizon`),
`battery_optimizer.py` (the tie-break term added to the objective right after the "`def_i`
has NO direct cost" comment — deliberately duplicates the three preference strings +
magnitude as local constants rather than importing `charge_timing_preference.py`, matching
this file's existing "no local-package imports, stay importable standalone" design — see
`tests/test_day_groups.py`'s header for why — `_consolidate_device_day`, the post-LP
consolidation pass, DOES need the preference and gets it via a plain string parameter from
its caller rather than an import, same reasoning; `_solar_first_slot_order` is the shared
ordering both layers call, and takes a `prefer_early` **bool** rather than a preference
string on purpose — the two callers map `''` to a direction by different, both-correct rules
(the objective never sees a real `''` and treats it as the just-in-time default; the
consolidation pass must keep `''` meaning earliest-first for devices with no preference
concept), so folding a string test into the shared helper would silently pick one of those
for both), `www/cards/grid-lens-charge-target-card.js`
(third, optional "Timing" tile per device row — unlike the percent/time pair, not gated on
an active target, since the preference also governs the everyday day-0 ceiling).

**Live-verified (2026-09-28), including the actual schedule shift, not just a clean solve**:
synced + restarted the dev rig multiple times over the course of the investigation above;
confirmed `select.roof_grid_lens_nsw_totally_charged_charge_timing_preference` registered with
the right options/default, the objective-level tie-break's coefficients via temporary
diagnostic logging (removed before the final commit), and — after the consolidation fix — the
owner's real Wattpilot/XPENG charge target rescheduling from 00:00–03:30 to 02:30–05:30 (same
total energy, same cost, ending exactly at the 06:00 deadline) by polling the live
`sensor.*_planned_dispatch` trajectory. `tests/test_deferrable_consolidation.py` gained 5 new
assertions covering `prefer_early`/`prefer_just_in_time`/`no_preference`/missing-field/
floor_slot-interaction; full suite re-run clean (one pre-existing, unrelated
`test_min_export_price.py` failure, confirmed via `git stash` to already exist on `main`).
**Still unverified**: the card's "Timing" tile has not been clicked through by the owner (no
browser/display in this dev container — same caveat as `grid-lens-charge-target-card`'s own
unclicked note above and `gridlens-editor`, docs/CLAUDE.md), and this was only checked
against ONE real device/plan/tariff shape — worth keeping an eye on over the next few charge
cycles.

---

## 9d. Export Floor (one-off discharge reserve)

**What it does.** A one-off "don't discharge/export the main battery below X% until a
datetime" reserve — e.g. "keep at least 50% until 7am Tuesday" ahead of a planned grid
outage. The mirror image of §9a's Ad-hoc Charge Target: that raises the LP's ceiling to
force charging UP to a target by a deadline; this raises the LP's lower bound so the
optimizer still discharges/exports freely for economics (normal arbitrage, self-consumption,
Greedy Consumption) above the floor, it simply never goes below it until the deadline — after
which it auto-clears and ordinary cost-optimal dispatch resumes with no extra action needed.

Set via two paired entities — `number.*_export_floor_percent` and
`datetime.*_export_floor_until` (plan-level, one pair per install, unlike the per-device
charge target pair — there is exactly one main battery) — or equivalently the
`grid_lens.set_export_floor` / `grid_lens.clear_export_floor` services. Needs a battery
configured on the entry (`CONF_HAS_BATTERY`); there's nothing to reserve otherwise.

**Why this exists, not just "raise the inverter's own discharge-cutoff-SOC register".** The
quick fix for a real outage is to raise the battery hardware's own min-discharge-SOC setting
(e.g. Sigenergy's `number.sigen_0_plant_ess_discharge_cut_off_soc`) directly — but that's
install-specific (a Tesla Powerwall or any other inverter brand has no such register, or a
differently-shaped one), bypasses Grid Lens's own cost model entirely rather than
coexisting with it, and needs a manual revert afterward with nothing to remind you. This
feature instead lives in `battery_optimizer.py` itself — generalizes to any inverter brand
Grid Lens supports, still lets the LP optimize everything else normally, and auto-expires on
its own. Built 2026-10-06 in response to exactly this scenario (a planned 7am outage) — see
`docs/GRIDLENS_CHECKLIST.md`'s 2026-10-06 entry.

**Mechanism.** `battery_optimizer.optimize_hourly_schedule`'s new `export_floor_kwh`/
`export_floor_slot` kwargs raise the scipy LP's `soc[t]` lower bound (and, if needed, its
upper bound too — same "a target above the standing ceiling raises it for the occasion"
reasoning as §9a) for every slot before the deadline slot; slots at/after it keep the
ordinary `min_soc_kwh` floor, so nothing needs to explicitly "turn it off" once the deadline
passes.

**⚠ The floor is CLAMPED to what the battery can physically reach, not applied as typed**
(2026-10-23). A floor the battery is already *below* cannot be satisfied retroactively, and
an unreachable `lb` on `soc[t]` is not a mildly awkward constraint — it is a deterministic
INFEASIBLE that discards the entire model: deferrable scheduling, rate arbitrage, caps,
min-export price *and the floor itself*, all replaced by the greedy fallback, which honours
none of them. The user asks for more reserve and silently gets no optimisation.
`_floor_reach_ramp` therefore ramps the reachable SOC forward from the live SOC at each
slot's genuinely available charge energy (own solar surplus + whatever grid import may fund
charging on top of load, capped by the charge rating) and the LP asks for
`min(floor, reachable)` per slot. The floor binds in full the moment it becomes attainable —
usually within a slot or two. A `_LOGGER.warning` names how many slots were short, and
`solver_note` carries it to the dashboard badge (see §10's status badge). Three defences in
depth, because this failure is silent by nature:
1. the per-slot clamp (above), which is deliberately *optimistic* about deferrable loads
   ceding slot energy to the battery, so it narrows the infeasible window rather than
   closing it for certain;
2. if the solve still fails with a floor active, `optimize_hourly_schedule` **re-solves once
   with the floor dropped entirely** before considering greedy — an LP that honours
   everything *except* the impossible constraint beats greedy, which would drop the floor
   too *and* misprice every slot;
3. only if that also fails does greedy answer, now always carrying a `solver_note`.

Only wired into the primary scipy LP path — if that fails and the solve falls back to
PuLP/CBC or the greedy heuristic (neither models any SOC floor beyond the instance-wide
`min_soc_kwh`), `_lp_optimize` now refuses to hand an active floor to PuLP (raises, same
guard as `deferrable_active`) and a loud `_LOGGER.error` names the gap if greedy is reached
instead — a plausible number silently missing a safety-relevant reserve is worse than an
visible failure, same reasoning as the current-plan-vs-LP split in `docs/CLAUDE.md`.

**Files:** `export_floor.py` (pure maths — read/write/clear semantics, expiry; deliberately
does NOT import `charge_target.slot_for_datetime` despite needing the identical "which slot
does this deadline fall in" maths, to keep both pure-math modules independently
standalone-testable — callers import `charge_target.slot_for_datetime` directly instead;
`tests/test_export_floor.py`), `export_floor_store.py` (Store-backed wrapper; `update_signal`
dispatcher signal), `number.py`/`datetime.py` (the entity pair, mirroring
`GridLensChargeTargetPercentNumber`/`GridLensChargeTargetTimeDateTime` but plan-level —
gated on `CONF_HAS_BATTERY`, same as `GridLensMinExportPriceNumber`), `services.py`/
`services.yaml` (`set_export_floor`/`clear_export_floor`), `advisory/coordinator.py`
(`_export_floor`, wired into `_run` right before `AdvisoryPlanner.plan`),
`battery_optimizer.py` (the per-slot `lb[S+t]`/`ub[S+t]` bound raise in `_lp_scipy`, the
`_floor_reach_ramp` reachability clamp, the floor-relaxation retry and `solver_note` in
`optimize_hourly_schedule`, the `_lp_optimize` PuLP guard, and a `_diagnose_infeasible`
relaxation branch so an infeasible floor names itself in the log rather than reading as
"unknown"; `tests/test_floor_feasibility.py`), `www/cards/grid-lens-
export-floor-card.js` (dashboard card, registered as a Lovelace resource and seeded onto new
installs' Settings view inside the existing `battery_control`-gated block — same pattern as
`grid-lens-charge-target-card.js` but a single row, not one per device, since there's exactly
one main battery per entry; paired via a new `config_entry_id` attribute on both entities
rather than a device key, added to both `GridLensExportFloorPercentNumber` and
`GridLensExportFloorUntilDateTime`).

**Existing installs (including this dev rig) are never re-seeded** (see "Default dashboard
for new users" above) — the card exists and is registered, but this install's own live
Settings dashboard needs it added manually via Lovelace's "Add card" picker (search "Grid
Lens Export Floor") if wanted there, same as any other card added after an install's
dashboard was first seeded.

**Live-verified (2026-10-06)** against the dev rig's real LP solve: synced + restarted,
called `grid_lens.set_export_floor` with `floor_percent: 50`, `until_datetime: "2026-10-07
07:00:00"`, waited for the next advisory tick, and confirmed via `ha_peek.py dispatch` that
the re-solved trajectory held SOC at 50% overnight (instead of the plain plan's 10%) and
released exactly at the 07:00 deadline slot before resuming normal charging — see
`docs/GRIDLENS_CHECKLIST.md`'s 2026-10-06 entry for the full before/after trajectory. `scipy`
itself isn't importable in this dev container (see `tests/test_demand_charge.py`'s header),
so this is the live-instance confirmation that split always requires; the pure-math half
(`export_floor.py`) is separately covered by `tests/test_export_floor.py`, run clean here.

**`grid-lens-export-floor-card.js` is unclicked** — `node --check`'d clean on both the repo
and deployed copies, the Lovelace resource registered at the new `_CARD_VERSION`, and the
entities/attributes it auto-discovers (`export_floor_role`, `config_entry_id`) confirmed live
via the API — but this dev container has no browser/display to actually render a Lovelace
card in, same caveat as `grid-lens-charge-target-card`'s own unclicked note (§9a) and
`gridlens-editor` (`docs/CLAUDE.md`). Needs the owner to look at it before this is "done" the
way a curl-tested API change is done.

---

## 9e. Long-term minimum SOC

**What it does.** "Try to stay above 50%" for a device with a battery big enough that it
doesn't need charging every day — an EV that can go days between charges. Instead of the
owner re-dialling Daily Target (§9b) to stop the optimiser planning an average day's charge
every day, a per-device **Minimum SOC** replaces the daily-kWh target altogether:

- **Driving draw learned from the car's own SOC history (preferred, 2026-12-18 third
  pass).** `soc_min.drain_profile_from_history`: every fall between consecutive valid
  readings of the SOC sensor over the last 14 days, credited to the local hour it was
  observed, averaged per day → a %-per-hour-of-day profile; rises (charging) ignored, a
  single step >40 % ignored as a glitch, no attribution across unavailable gaps, under 3
  days of history → not used. `AdvisoryCoordinator._soc_drain_profile` reads it via
  `recorder.history.state_changes_during_period`, cached hourly; `soc_min.drain_slots` maps
  it onto the horizon as `soc_min_drain_slots` (battery-side kWh). Dev rig: 9.4 %/day
  (8.3 kWh), peaking 13:00–17:00 — vs the charge-energy fallback's ~11 kWh spread evenly
  over the painted away hours (15:00–21:00), which the owner rightly called unrealistic:
  the schedule says when the car can't CHARGE, not when it's driven. The planned SOC line
  is still a slope — it is the AVERAGE day. Requires an SOC sensor that reports while
  driving (EVConduit does); one that only updates when plugged in would credit the drive
  to the plug-in hour. `ev_soc_status.drain_source` says which method was used
  (`soc_history` / `charge_energy`) and `drain_kwh_horizon` how much.
- **Fallback when there's no usable SOC history** (2026-12-18, second pass): SOC still
  tracked across the whole horizon, with the draw being the device's raw 14-day average charge energy per day (`history_daily_kwh`,
  captured before run-hours / Daily Target / Today Boost reshape `daily_kwh`) × η,
  spread over the slots its painted schedule marks unavailable (`1 − hour_mask`: the car
  is away), scaled so a full day sums to the average — today's partial chunk only gets
  its remaining away slots, so driving already reflected in the live SOC isn't counted
  twice. No schedule (or no away time): spread evenly. `battery_optimizer._soc_min_drain`.
- **Soft floor on every slot:** `ev_soc[t] + shortfall ≥ min` from slot 0 when at/above the
  minimum, or after a 24 h recovery grace (`soc_min_slot`, clamped to T−1) when already
  below. So it charges ahead of a forecast dip (in the cheapest slots before it), and
  otherwise waits — e.g. leaves a car at 70% alone today when tomorrow's spill covers the
  drive before it would cross the minimum.
- **One shortfall variable per device (the worst dip), priced at Minimum SOC Max Price**
  (default $0.50 per kWh bought at the plug — the battery-side slack costs value/η).
  Above that import price it's cheaper to dip than buy (e.g. an Amber spike); the plan
  reports `min_shortfall_kwh` (plug-side) instead of going infeasible. The owner chose a
  capped price over "hard" (2026-12-18). The SOC variable's lower bound is −∞ for these
  devices, so even an impossible draw is a priced shortfall, never an infeasible solve.
- **Otherwise surplus only:** no daily-kWh rows at all; bonus energy (needs the device's
  Greedy + Forecast Surplus switches on) can take spill up to the Max SOC ceiling, across
  the whole horizon for these devices. Live Greedy Consumption still acts on real spill.
- **Slot 0's draw counts** in these devices' SOC row (`ev_soc[0] = initial + η·def[0] −
  drain[0]`), unlike the pre-existing quirk for other SOC-tracked devices: the floor is
  driven by these rows, and slot 0 is the only slot live control acts on — leaving it
  out would push the charge a slot later on every replan, forever (`test_soc_min.py` #11).
- The planned per-slot SOC (`defer_<i>_soc`, the power chart's dashed line) subtracts the
  drain, so it shows the dip the floor protects against.

**Startup unit bug (found 2026-12-18 when this shipped).** The first advisory solve after
every restart read the Wattpilot's Wh meter as kWh (10,074 kWh/day) because
`_get_deferrable_data` only checked the live state's unit, and the charger integration
hadn't loaded yet. Pre-existing: it clamped the EV's daily target to "the whole window"
until the next refresh. In min-SOC mode it became a ~22,000 kWh driving forecast and a
plan to charge flat-out (caught live, min set to 0 within ~2 min). Fixed with
`plan_calculator.energy_unit_divisor` (state → entity registry → unknown = skip the device
this refresh, never guess), also used by `_consumed_today_kwh`; and the drain is capped at
one full battery per day. `tests/test_energy_unit_divisor.py`.

**Not modelled:** driving beyond the horizon, public charging (it depresses the 14-day
average), day-to-day variation. A 5-day view would need the LP horizon itself extended
(the 5-day solar outlook is display-only today).

**Precedence.** An in-view ad-hoc charge target (§9a) wins inside the LP; an active Today
Boost (§9) wins in the coordinator (the device stays on daily_kwh that tick). Daily Target's
slider for the device is ignored while a minimum is set — the advisory header's expander
says so on the device's row.

**Entities** (per SOC-tracked device, i.e. one with `..._soc_sensors` + `..._soc_capacity_kwh`
— same set as the charge target): `number.*_minimum_soc` (0–100 %, 0 = off, slider) and
`number.*_minimum_soc_max_price` ($/kWh, config category). Join attributes
`soc_min_sensor_id` + `soc_min_role` (`percent`/`value`) — deliberately not
`deferrable_sensor_id`, which the Today Boost resolvers would mistake for a boost. Both are
store-backed with an `update_signal` dispatcher and trigger an immediate re-optimise.
UI: a "min __ %" input in each device's row of the advisory header expander and on the
load-control card (`minSocInputHtml`, reusing the boost input's commit handlers).
The Power Flow EV popup (tap the charger node; card source in `gridlens-api`) has a
**Minimum charge** section: an Off–100 % slider (step 5, committed on pointerup as well as
`change` — the §9b slider-drag lesson), a live status line ("Car 81% — above the minimum:
solar surplus only" / "topping up to X% within 24 h"), and a "Pay at most $/kWh" box while
a minimum is set. Entities found by `soc_min_sensor_id`/`soc_min_role` in `_devEntities`.

**Observability.** `ev_soc_status` entries gain `min_percent` (0 when not in min mode) and
`min_shortfall_kwh` (what the plan chose not to buy at the max price).

**Files:** `soc_min.py` (pure: storage shape, `window_slots`;
`tests/test_soc_min_store.py`), `soc_min_store.py` (Store + `update_signal`), `number.py`
(`GridLensMinSocNumber`), `advisory/coordinator.py` (`_deferrable_for_horizon` passes
`soc_min_percent`/`soc_min_value`/`soc_min_slot`; `_apply_overrides` marks
`today_boost_active`), `battery_optimizer.py` (`soc_min_slack_idx` in `_lp_scipy` —
floor slot, gap floor, slack cost, past-window zero, zero flat-day rows;
`tests/test_soc_min.py`, needs scipy — run on the LXC, recipe in its docstring),
`www/cards/grid-lens-chart-common.js` (`resolveMinSocEidFor`, `minSocPercent`,
`minSocInputHtml`), `grid-lens-advisory-card.js`, `grid-lens-load-control-card.js`.

**Unverified** — added 2026-12-18. LP behaviour proven against real scipy
(`tests/test_soc_min.py`, 27 checks: above-min → nothing, below → the gap by the grace,
capped price both ways, charge target wins, surplus bonus, ceiling clamp, pre-charge for a
forecast drive in the cheap window, wait for tomorrow's sun, slot 0 counts, drain
placement, impossible drain → shortfall not infeasible). Not yet live on the dev rig at commit time, and the card input is unclicked (no
display in this container).

---

## 10. Cards & the default dashboard

All cards **auto-discover** their entities by attribute fingerprint — never a naming
convention, never a hardcoded entity id — so they work unmodified on any install.

| Card | Shows |
|---|---|
| `grid-lens-card` | Full plan comparison (the Plan Comparison view). |
| `grid-lens-powerflow-card` | **Gated** — live radial energy flow: solar / grid / battery / home + one node per deferrable load, static direction arrows along each connector, greedy badges. A **System line** (2026-09-15, moved under the Battery node 2026-09-16) shows the inverter's own self-consumption + conversion losses as a small grey subtext row beneath the Battery node's stats — computed brand-agnostically as the energy-balance residual `(solar + grid − battery) − load_power_entity` (using the signed grid/battery conventions: +import/−export, +charge/−discharge), clamped ≥0, and shown only above the 50 W idle threshold — so the diagram balances (battery discharge ≈ Home + System) instead of silently under-reporting household draw. It started as a separate cog node on the radial fan, but that node re-spread the fan every time the residual crossed the 50 W threshold, so it was folded into the battery's own label block. **The fan spaces itself off each node's full box — circle *and* label block — not just its circle (2026-10-23).** Until then the only guard was `(2·maxR + 18) / (2·sin(dφ/2))`, which kept the circles apart while a node's label (taller than the node, often wider) ran under its neighbour: on a five-node fan the Battery's four-line block sat on top of the Aircon node and the EV's name ran into the Pool's value, with every circle comfortably clear. The fan now grows by bisection until no node's box touches another's or the hub's, so **it needs no re-tuning as loads are added** — verified for 1–9 nodes. **A crowded fan splits onto two rings rather than just spreading wider**: alternate nodes drop to a second, deeper ring (`RING_STAGGER`), which separates neighbours radially as well as angularly and so buys the same clearance for far less diagram. Ring assignment is `min(i, M−1−i) % 2` — symmetric, so the fan doesn't lean, and the fan's *end* nodes always stay on the inner ring since they're what set the viewBox's width. **Which shape is used is decided by measuring both and keeping the smaller viewBox, not by node count**: staggering wins 17–31% from five actors up but *loses* 8–12% at three and four, where the flat arc already fits, so a count-based rule would be wrong for an install with short labels. A margin is required before switching, so a borderline fan can't flip between one and two rings as a label changes width ("Charging" → "Discharging" is enough) and jump every node on screen. Net effect on this dev rig's five nodes: the fan doesn't grow at all — the same base radius the old *overlapping* layout used — so the overlap fix costs nothing. Growth is still capped at 1.9× so a freak long label can't shrink the card into illegibility; past that, a little overlap is accepted deliberately. Because the viewBox hugs the layout, anything that enlarges it makes the whole diagram render *smaller* at a fixed card width, which `max_height`/`max_width` cannot offset — but the card **doesn't have to be at a fixed width**: it reports that viewBox ratio to its container as a bubbling, composed `grid-lens-aspect` event (`_reportAspect()`), and `grid-lens-flex-row-card` sizes the row from it, so a fan that reshapes itself is given a card shaped to match. See "Justified row sizing" below. Text width is estimated (0.55em average advance), not measured, since `getComputedTextLength()` only exists post-render. `_actorBox()` mirrors `_pnode()`'s label offsets by hand, so **a change to the label block's shape must update both in the same edit** or the layout silently goes back to being wrong about node size, with no error. No vendor-specific "self-consumption" sensor is read, so it works on any inverter brand (this install's Sigenergy publishes one via MQTT as `sensor.sigen_0_self_consumed_power`, but most don't). Classic layout only — scene mode's photoreal anchors have no natural home for an inverter-loss term. The Grid node no longer carries its own buy/sell readout (removed 2026-10-28, user
request — the diagram already shows import/export as a flow, and the line cost vertical
space repeating it; that readout had sat there since 2026-09-11, moved up from an
in-play-only "@ Xc/kWh" that vanished while idle). The current rate now lives in the
`grid-lens-advisory-card`'s second header row instead — see that card's entry below.
Requires the Battery Control + Power Flow add-on; see §12. `load_power_entity`/`grid_power_entity`/`battery_power_entity`/`battery_discharge_power_entity` are auto-populated in the seeded dashboard straight from the same `load_power_sensor`/`grid_power_sensor`/`battery_charge_power_sensor`/`battery_discharge_power_sensor` config_flow already collects (Sensors/Battery setup steps) — no separate onboarding needed; `solar_power_entity` auto-discovers from HA's own Energy Dashboard prefs; `ev_power_entity`/`ev_active_entity` remain manual-only (no config_flow counterpart — only needed when the EV isn't already represented as a regular deferrable load). Each load node has its own **disable button** (bottom-left corner) to drop it from the diagram — see §5's "Disable button" entry. **Nothing in the diagram animates (2026-10-19).** Until then each connector carried a stream of pulsating balls travelling it via SMIL `animateMotion`, which meant the SVG was re-rendered every vsync forever: a Firefox profile put the content process at **57% of one core on an idle dashboard**, ~80% of the main thread under the refresh tick, with two full display-list rebuilds per frame. Static arrows carry the same three signals (that a connector is live, which way energy is going, how much) and are redrawn only when the power data changes, every few seconds. Arrow size scales sqrt from a small chevron near 0kW to full size at `max_ball_kw` — **that option keeps its old name for YAML compatibility** and now means arrow size. Arrow count comes from how many arrow-lengths fit the rail (capped at 5), *not* an absolute unit count, because classic's viewBox is node-bounds-derived while scene's is the background image's pixel size; it's measured against the connector's *max* arrow size so the count doesn't shift as kW moves. Placement is measured off the live rail with `getPointAtLength()`, so classic's straight spoke and scene's smoothed curve need no separate geometry, and both layouts author `d` in the flow direction so the tangent always points the way the energy actually goes. **There are no CSS filters left in this card** — a filter on a moving/resizing element forces WebRender onto its CPU-rasterised blob-image path, which is what the balls' `drop-shadow` glow was doing. |
| `grid-lens-power-chart-card` | Measured & forecast power (kW) — solar, load, signed grid, signed battery, per-device deferrable, plus free-energy shading, **plus battery SOC on a right-hand 0–100% axis** (2026-08-28), **plus a per-device predicted SOC curve on that same axis for any deferrable load with an SOC model** (2026-09-07) — dashed, in the device's colour, grouped with the device; when the plan's SOC ceiling is shortening that device's charge (`soc_limited`) a faint flat line marks the ceiling and the tooltip names the kWh held back. **SOC on the historic (left-of-"now") side (2026-09-09):** the measured battery-SOC line — solid, right axis — now actually renders there (it was silently clipped to the forecast side by a missing `actual: true` flag), and a **measured per-device SOC** line (also solid, right axis, device colour) is drawn for any deferrable load whose `soc_entity` config field resolves; base class fetches it via the `_deferSocEntities()` hook into `_actualDeviceSoc`. Dashed = planned, solid = measured, matching the standalone SOC card. Click a legend name to isolate that series (forecast + measured pair, y-axis rescales to it); click it again to restore every series. SOC is exempt from isolation — it sits on its own axis, so keeping it costs the kW rescale nothing and it is context for whatever you isolated. **Left of "now" shows measured data only** (2026-09-08): each measured series carries the sensor's current live state as a final point so the line reaches the "now" divider (previously it stopped at the last recorded history row, up to a minute stale, leaving the forecast line as the only thing drawn there), and **every planned series is clipped at the divider** — the forecast flow lines, their area fills, the planned battery-SOC line and the per-device predicted-SOC curves/ceiling lines all stop at "now" (both axes), so nothing predicted renders in the past; set `show_forecast_history: true` to draw the forecast across the past again for plan-vs-actual comparison. (Still full-width: the free-energy time bands — the teal $0-import window is a known tariff fact, the orange spill band is plan-derived.) Downsampling (`ds()` in `grid-lens-chart-common.js`) also keeps each bucket's largest-magnitude sample for the measured kW series (`{peak:true}`), so a short real transient — a few-minute solar burst — survives instead of collapsing to whatever its bucket ended on. The crosshair (`continuousMeasuredPast` getter) reads the measured overlay at the exact hovered time for anything at or before "now" — including the elapsed part of the current 30-min slot — instead of snapping the read back to the last slot boundary; it only snaps to a slot in the genuine future. The other chart cards (price/cash/dispatch) are per-slot by nature and keep snapping. |
| `grid-lens-price-chart-card` | Buy/sell rate ($/kWh) for the current plan — the forward `trajectory` **plus** the elapsed-today half from the dispatch sensor's `past_rates` attribute (`_combinedTraj()`), so the line covers midnight→horizon-end with a hover crosshair either side of "now". Falls back to forward-only if `past_rates` is absent (restored/cached plan, older integration). On the Power Flow view it sits under the power chart. **X-axis pixel-aligned with the power chart above it** (2026-10-14): this card has no right-axis series of its own, but `grid-lens-power-chart-card` reserves extra right margin (`RIGHT_AXIS_MR`) for its SOC axis' tick labels, which narrows its plot width relative to a chart with no right axis — so even showing the identical time range, the two cards' "now"/start/end columns would land a few pixels apart. Fixed by passing `multiLineChart` the same `mr: RIGHT_AXIS_MR` explicitly (`opts.mr`, a new override that forces an exact right margin independent of whether a right axis is actually drawn — see the "Secondary axis" entry below) and setting `hasRightAxis` true here too so the crosshair's mouse→time math uses the same margin. The reserved strip is simply left blank — no ticks, since this card draws no right-axis series — but the plotted line itself now maps the same `[t0,t1]` onto the same pixel range as the power chart. Only correct as long as both cards are showing the *same* time window (same Today/Horizon + zoom state) — each card's view/zoom toggle is still fully independent (user request, see the chart-cards' own module docstring), so manually putting them in different states still produces different, legitimately non-aligned ranges. **Also carries the per-slot cost/credit bar overlay (2026-10-18) — see "Today's cost & credit bars" below.** |

**Zoom slider (2026-10-12, all five chart cards).** Every `GridLensChartCardBase` subclass
(`power`/`price`/`dispatch`/`soc`/`cash`-chart-card) now shows a slider under the
Today/Full-horizon toggle, labelled `±15m` … `±24h` … `All`. It narrows `_timeScale()`'s
`[t0,t1]` symmetrically around "now" — `[now-half, now+half]`, clamped to never widen past
whatever Today/Horizon already produced, so `All` and a slider dragged fully out are the same
window. Purely a display-window change: it doesn't refetch history (the Today/Horizon toggle
already fetched the wider range this just narrows into) and doesn't touch
`_fetchActual()`/`_viewMode`. Lives in `grid-lens-chart-common.js` — `ZOOM_STOPS`,
`fmtZoomSpan()`, `GridLensChartCardBase._wireZoomSlider()` — not duplicated per-card.
Deliberately rendered once in `_renderShell()`'s static shell markup, not inside
`_toggleHtml()`/`.toggle-wrap` (which `_paint()` regenerates on every hass-driven update,
often every few seconds): recreating a native `<input type=range>` mid-drag drops the
browser's mouse-capture state and makes dragging feel broken. `_paint()` is now split into
the toggle-wrap half and `_paintBody()` (legend + chart SVG only); the slider's own `input`
handler calls just `_paintBody()`.

**Zoom narrower than one slot (fixed same day).** The dispatch `trajectory` only has one
point per 30-min slot, so the `±15m`/`±30m` zoom stops (window ≤ one slot wide) could leave
0-1 trajectory points inside `[t0,t1]` — too few to draw a line through — and the forecast
side of the chart silently vanished while the (densely-sampled) measured side stayed visible.
Fixed via `clipToWindow()` in `grid-lens-chart-common.js`: instead of a strict containment
filter, it holds the nearest point just outside each edge flat exactly AT that edge (the
trajectory is itself a step function over 30-min slots, so holding rather than interpolating
invents no sub-slot precision that isn't there) — same semantics `stepPath()` already uses
for an actual step series, just applied at the view's own edges too. `multiLineChart()`'s
`mapPoints()` uses it for every series (trajectory-row-keyed and `points`-based alike).
`grid-lens-soc-chart-card` and `grid-lens-dispatch-chart-card` don't go through
`multiLineChart()` — each had its own hand-rolled filter with a `if (!visible.length) visible
= this._traj` "safety net" that was dead code until the zoom slider existed (every prior view
was guaranteed wide relative to one slot) and would otherwise have crushed the ENTIRE plan
horizon into a 30-minute-wide pixel mapping — massive overflow, not the blank chart it was
guarding against. The SOC card now uses the same exported `clipToWindow()`; the dispatch
card draws discrete bars rather than a line, so it instead filters to slots that *overlap*
`[t0,t1]` (`ms < t1 && ms+step > t0`) and clamps each bar's own rect to the plot's margins,
since a single slot can now be wider than the whole visible window.

**Secondary axis (`multiLineChart`, `opts.rightAxis` + `series[].axis: 'right'`).** Added so
SOC could share the Power Flow chart. A right-axis series is excluded from the left axis'
min/max — otherwise a 0–100 percentage stretches a kW axis to +100 and flattens every real
flow — and never draws an area fill, because the fill baseline is the *left* axis' zero and
means nothing on a percentage scale. Right-axis series draw last, above every wash.

⚠ **The hazard of a secondary axis is reading a value off the wrong scale**, and the power
chart is `symmetric: true` (0 kW at the vertical centre, since grid and battery are signed),
so 50% SOC sits exactly on the 0 kW line. Mitigated by making SOC unmistakably its own
thing: a dedicated `--soc` hue used for the curves *and* the right-hand ticks, axis line and
`SOC` caption; no area fill when everything else has one; the heaviest stroke on the chart;
and no right-hand gridlines, so the horizontal rules keep meaning the left axis only.
Planned is dashed and measured solid — the same shape language the standalone SOC card uses
— rather than two new hues on a chart already carrying ten.

Callers passing no `rightAxis` are byte-for-byte unchanged (verified against the previous
`multiLineChart` across five series shapes with the clock frozen).

**Cross-chart X-axis alignment (`opts.mr`, 2026-10-14).** A chart with no right axis of its
own defaults to the narrower `GMR` margin, so its plot runs closer to the card's right edge
than a chart that *does* have one (which reserves the wider `RIGHT_AXIS_MR` for SOC's tick
labels) — meaning two charts showing the identical `[t0,t1]` time range still map it onto
slightly different pixel ranges, visibly misaligning "now"/start/end between stacked charts.
`opts.mr` lets a caller force the exact right margin regardless of whether it draws anything
in it, so `grid-lens-price-chart-card` (which sits directly under the power chart on the
Power Flow view and shares its time range) reserves the same blank strip the power chart's
SOC axis occupies, rather than drawing its own line a few pixels further right. This was
tried the other way first — merging the price line directly onto the power chart as a
second right axis — but was reverted the same day (too crowded) in favour of this
margin-matching approach, which keeps the two cards visually separate.

| `grid-lens-soc-chart-card` | Battery SOC curve, planned vs measured, full height. Kept alongside the Power Flow chart's SOC overlay on purpose: the overlay is at-a-glance context next to dispatch, this is the divergence diagnostic for whether control is actually tracking the plan. |
| `grid-lens-cash-chart-card` | Cumulative cost/credit. |

**Today's cost & credit bars on the price chart (2026-10-18).** The price chart draws the
plan's buy/sell *rates*; this overlays the money those rates actually turned into, per
30-min slot. **Cost bars grow up from the plot's bottom edge, feed-in credit hangs down
from the top**, leaving the middle band clear for the rate lines that are still the chart's
subject. The right-hand edge carries **tick marks with no values** (3 per direction,
each in its direction's colour) — deliberate: the overlay exists for comparison between
slots and between the two directions, and printing dollars up the edge would both clutter
the card and invite reading the rate lines off the same numbers. Exact figures are in the
crosshair tooltip (cost, credit, the kWh behind each, the slot net, and whether the slot is
`actual` or `planned`), and a **"Today so far: $X cost · $Y credit · net $Z"** line sits in
the legend. `show_cash_bars: false` returns the card to rates-only.

- **The elapsed half is ACTUAL, the forward half is the plan** — and they are drawn
  differently (solid vs faint) so the distinction is never invisible. Elapsed slots come
  from `advisory/today_cash.py`: the household's own metered grid import/export (HA
  5-minute statistics for the configured `energy_sensor` / `grid_export_sensor`, summed
  into slots, meter resets discarded) priced against **the plan's own tariff structure**
  via `get_import_rate_info` / `get_export_rate_info`. This is the CLAUDE.md
  "Current-plan cost — always actual data, never the optimizer" rule: the LP's
  `cost`/`credit` are used **only** for future slots, where there is nothing else to show.
  Published as new keys (`buy_kwh`, `sell_kwh`, `cost`, `credit`, `actual`) on each
  `past_rates` row, so the card's existing `_combinedTraj()` picks them up unchanged.
- **Capped tiers are honoured, in every shape the plan data can express
  (pooled caps fixed 2026-10-19).** A plan with a boosted rate for the first N kWh (and a
  base rate after) is walked cumulatively, so the slot that straddles the cap is split
  across both rates and its published `import_rate`/`export_rate` becomes the blended rate
  actually charged — matching what the forward trajectory already does for a tranche-split
  slot (`exp_rate_out` in `battery_optimizer.py`), so the line doesn't change meaning at
  "now".
  - The bucketing, the pooled-allowance sizing and the period start all come from
    **`cap_periods.py`**, imported by both this module and `PlanCalculator._split_capped_kwh`.
    They used to be private methods on `PlanCalculator`, and the bars shipped with their own
    simplified second copy — see the "pooled caps" entry below for what that cost.
  - A **pooled** cap accrues its stated per-day figure across the whole billing period, so
    unused headroom banks (GloBird: "20kWh per day … 30 days in the billing period … your
    step one allowance would be 600kWh"). Grid Lens treats the **calendar month** as the
    billing period, the same assumption `advisory/demand.py` prices the demand charge on.
  - A cap whose period began before today (pooled, or resetting weekly/monthly/quarterly/
    yearly) needs to know how much allowance is already spent, so
    `async_seed_cap_usage` walks **hourly** statistics from the period start to midnight and
    spends the allowance through the same pricing function before today's first slot is
    priced. 5-minute statistics are only retained for days, hence hourly; each hour is
    priced as two half-hour halves so a rate window opening on the half hour doesn't take
    the whole hour's energy into one tier. `change` is preferred per row, falling back to
    differencing `sum` — a silently empty walk would look exactly like a fresh billing
    period and restore the over-statement.
  - The walk is **cached for the local day** (coordinator's `_cap_seed_cache`): its answer
    covers [period start, today 00:00), which is fixed until tomorrow. `caps_needing_history`
    gates it on the rate structure today's own slots resolve to, so a plan with no cap or a
    strict daily cap does no history read at all.
- **Both bar directions share ONE magnitude scale**, because the question the overlay is
  actually asked is "did the sell side cover the buy side" — two independently-normalised
  scales answer that silently wrong, making a 4c credit bar and a $4 cost bar the same
  height. `frac` (default 0.42) caps how much of the plot height either direction may claim.
  The scale is computed from the **visible** rows only, so zooming into a quiet evening
  doesn't leave every bar a 1px stub measured against the day's solar-export peak.
- **Headroom tuning (2026-10-18, same day).** As first shipped, the bars were capped at
  `frac` 0.34 and the left price axis ran exactly to the day's highest rate — so the buy
  line was drawn *along the top frame* for the whole evening peak (the most interesting
  part of the day rendered where it's least legible, and indistinguishable from a line
  clipped off the top), while a typical half-hour's bar, measured against that day's peak
  half-hour, was a stub. Two changes, from opposite ends:
  - `multiLineChart` gained **`opts.yPad`** — headroom as a fraction of the data range,
    added to the extent *after* it's computed from the data and *before* `opts.symmetric`
    (so a symmetric axis stays symmetric). The price chart passes `yPad: 0.2`. Only widens,
    and only on a side the caller hasn't pinned with an explicit `yMin`/`yMax`, which is a
    deliberate scale rather than a hint. The floor is padded **only when the data actually
    goes negative** (a negative feed-in rate) — otherwise zero is the natural bottom of the
    axis and lifting the baseline off it would draw "free" as visibly above zero. Opt-in:
    no other chart passes it, so no other chart's scale moved.
  - `frac` default 0.34 → **0.42**, letting ordinary slots read as something other than
    stubs. The cap only ever has to keep the *peak* bar off the rate lines, and `yPad` now
    keeps those lines clear of both edges anyway.
- **Degrades to nothing.** No energy sensors configured, no statistics yet, a restored/cached
  plan, or an older integration → no row carries a figure, `_barRows()` returns null and the
  chart is exactly what it was before this feature existed. Note that is *not* the same as an
  overlay of zeroes: a day with genuinely no trade still shows its (empty) scale, because
  missing data must not read as a free day.
- **Pooled export caps over-stated the credit (shipped broken 2026-10-18, fixed
  2026-10-19).** As first written this module handled only a `cap_period == "day"` /
  `cap_application == "strict"` tier and priced every other cap shape at the **posted**
  rate, on the reasoning that anything else needed history it didn't fetch. That was the
  wrong trade: `prd_sync status` lists **GloBird and Origin as `DAY` / `POOLED_BILLING_PERIOD`**,
  so the shape left unhandled was the one real plans actually use, and "posted rate" means
  the *boosted* rate — the bars claimed the top tier all month. Measured on the dev rig's own
  October data: 478.89 kWh exported month-to-date against a 5 kWh/day pooled cap (155 kWh for
  the month, gone by about the 8th), so 12 kWh exported today should credit **$0.36** and the
  old code drew **$2.40** — 6.7x high, and growing through the month. Fixed by the seed walk
  and the shared `cap_periods.py` above. The bill breakdown was never affected: it always
  pooled correctly via `_split_capped_kwh`, which is now the same code.
- **Conditional day-credits are out of scope** of the bars — they're a per-day award
  (e.g. a $1/day bonus), not attributable to a 30-min slot, and remain on the bill
  breakdown card.
- Bars render above the time bands but **below** the gridlines, so the horizontal rules stay
  readable across them and the rate lines are never occluded. `multiLineChart`'s new
  `opts.bars` is generic (`{ rows, up, down, frac, ticks, step }`) and deliberately uses
  neither the left axis (which is $/kWh — a rate, with no business being stretched by
  dollars) nor `opts.rightAxis` (whose job is scaling a second labelled *line*).

| `grid-lens-dispatch-chart-card` | Planned EMS mode timeline. |
| `grid-lens-advisory-card` | Plan status header (plan name/solver/last-run time, status badge), control-mode timeline, deferrable-load recommendations, **plus Daily Target (§9b, relocated 2026-09-22): today/tomorrow solar forecast + master slider in the header, per-device sliders behind a chevron expander** — same header content in both compact and full layouts. **The expanded per-device panel also carries the full load-control row (§6b, merged 2026-09-24): sparkline, Today Boost, Greedy toggles, Off now/On now/Auto, live status, the estimator debug panel — alongside that row's slider.** `compact: true` config renders just the header (incl. the Daily Target/load-control block) — used as a slim "optimiser & plan" status bar at the top of the Power Flow view; `title` config overrides the header text in that mode. **Second header row (§6c, 2026-10-04): a live battery-status pill + a one-line buy/sell readout ("Buy 22c/kWh · Sell 3c/kWh") on the left, two rotating tickers ("What's new" for code changes, "Plan updates" for plan-data changes) on the right.** **The rate readout is a button (2026-11-11): it opens the plan's full rate card — every import/export tier with its time range, the fixed charges, controlled load, demand charge and bonus credits, with the tier in force right now highlighted. See §6d.** The rate readout is always on now (moved into this row 2026-10-28, user request — it used to sit under the plan-status line in the main header behind an opt-in `show_current_rates` flag, which is gone; before that it briefly lived on the `grid-lens-powerflow-card`'s Grid node, 2026-09-11 to 2026-10-28). Just the numbers; the rate *graph* is `grid-lens-price-chart-card`. **Per-device status pills (running/greedy, SOC-limit, unplugged, overrides) were removed from this row the same day** (user request: too cluttered) — that same information is still shown per row in the per-device expander / Load Control card's own live status line, just not duplicated here. |
| `grid-lens-load-control-card` | One row per deferrable load: Today Boost, greedy toggles, Off now / On now / Auto, and live greedy status. **No longer seeded onto the default Settings view (2026-09-24)** — its default-visible home is now `grid-lens-advisory-card`'s per-device expander on the Power Flow view (§6b), same relocation Daily Target got in §9b. Still installed/registered for a dashboard that wants it as its own card. |
| `grid-lens-daily-target-card` | Standalone Daily Target card (§9b) — same content as `grid-lens-advisory-card`'s header block, always expanded, no chevron. No longer seeded onto the default Settings view (2026-09-22) since the advisory-card header is now the default home; still installed/registered for a dashboard that wants it as its own card. |
| `grid-lens-charge-target-card` | One row per SOC-tracked deferrable load: ad-hoc "charge to X% by a datetime" target (§9a) — a percent tile + a datetime tile, auto-paired via the `charge_target_role`/`deferrable_sensor_id` state attributes, plus a plain-text "Target: 95% by Sat, 2:22 am" / "No target set" status line, plus a third "Timing" tile (§9c's Prefer early/No preference/Prefer just-in-time select, matched via `charge_timing_preference_role: 'select'`) shown whenever the entity exists, independent of whether a target is currently active. Empty state when no device has SOC tracking configured. |
| `grid-lens-defer-schedule-card` | The 7 × 48 allowed-run-times editor. |
| `grid-lens-flex-row-card` | Layout helper — per-child `flex` control *or* aspect-driven justified sizing (`max_row_height`, see "Justified row sizing" below), stacks below a breakpoint, and collapses children that hide themselves (native `conditional` cards) out of the row. |

**Deferrable-load node icons** (Power Flow card; mdi tier added 2026-10-23, pool artwork
2026-10-24). A load has no
icon of its own in config, so the card resolves one, first match wins: an explicit
`deferrable_icons` card-YAML entry (keyed on the load's display name) → an **appliance `mdi:`
glyph already set on one of the load's own entities** → the `DEFER_ICON_RULES` keyword rules
over the load's name + power/switch entity ids (hot water, EV, pool) → a configured battery/SOC
sensor, which in practice only an EV has → the dashed ring with a generic `mdi:power-plug`.

Icon keys with real artwork: `solar`, `battery_*` (5 SOC levels × charge/discharge),
`home`, `grid`, `ev`, `water_heater`, `aircon*` (heat/cool/neutral) and **`pool_pump`** — a
toy-3D in-ground pool with a ring float, static when the pump is off and circulating
(jet swirl, ripples, bobbing float) while it draws power. It is the first icon rendered
from the catalogue in `DEFER_ICON_RESOLUTION_PLAN.md` §4; the other seven keys in that
catalogue (`dishwasher`, `washing_machine`, `dryer`, `heat_pump`, `irrigation`, `spa`,
`server`) are mapped but have no art, so they resolve to a glyph, not an image.

The mdi tier means a smart plug themed `mdi:pool` draws a pool rather than a plug, with no
configuration at all: an icon the user set in HA is them naming the appliance in HA's own
idiom, so it outranks guessing from the name. Three things make it safe. (1) Only *allowlisted
appliance* glyphs are recognised at all — `MDI_ICON_KEYS` (glyphs that map to an icon key) and
`MDI_APPLIANCE_GLYPHS` (appliances we will never draw art for, e.g. `mdi:fridge`, recognised
as a placeholder only). `attributes.icon` is populated for any entity that has an icon at all,
including one its integration chose, and it cannot distinguish the two, so a free-form
passthrough reads an integration default as a user's statement: the first cut of this tier did
exactly that and put `mdi:chart-bell-curve-cumulative` — *Grid Lens's own* estimated-load
sensor icon — and the ECHONET aircons' `mdi:flash` on four deferrable nodes, which is worse
than the plug they replaced. Socket/plug/switch/flash/chart glyphs are therefore absent from
both lists and fall through to the keyword rules. (2) A glyph that maps
to an icon key with **no artwork yet** never displaces a keyword rule that has artwork, so an
install whose hot-water plug happens to carry `mdi:water-pump` keeps its real water-heater
icon. (3) A glyph only ever replaces the *generic plug* placeholder, never a matched
appliance's own glyph — once a rule has identified the appliance, `mdi:water-boiler` describes
it better than whatever the entity was themed with. Anchors are checked switch → energy →
power sensor, in descending order of "a human deliberately themed this". Covered by
`gridlens-api/tests/test_defer_icon.mjs` (32 checks, `node tests/…`, no runner needed; 5 of
them fail against the pre-2026-10-23 resolver).

Known gap, by design for now: the override is still card YAML keyed on the *display name*,
which `resolve_device_name` can legitimately change on a reload — so a rename silently
orphans it, and the chart cards' per-load *colour* still comes from a separate name-matcher
(`deferColorFor`/`HOT_WATER_RE` in `chart-common.js`), so icon and colour can disagree about
the same load. The fix for both — a `sensor_id`-keyed store-backed select, and resolution
moved into the integration so every card reads one published `icon_key` — is specced as
phases B–D of `DEFER_ICON_RESOLUTION_PLAN.md` (private repo) and not built.

**Aggregated Aircon node** (Power Flow card, added 2026-08-02, wattage+estimate cue added
2026-08-05). Every `climate.*` entity that isn't a group/aggregator wrapper (identified by the
*absence* of a `member_entities` attribute — not by name or integration, so any HA climate
group is excluded the same way) is folded into one "dragon" node instead of drawing its own —
heat/cool/neutral/idle art picked from the busiest state across all units, with a corner badge
showing the active count and a tooltip breakdown ("1 heating · 2 off").

**Aircon control overlay** (added 2026-11-13, replacing the read-only per-unit detail panel that
had been there since 2026-08-05). Tapping/clicking the dragon icon itself (not just the corner
badge) opens a modal sheet over the card — centred on desktop, a bottom sheet under 520px — with
one row per `climate.*` unit: a **power button**, a **mode chip row**, a **target-temperature
stepper** (or a **stepper per bound** on a low/high range thermostat), an **expander for fan
speed, swing and preset** (added 2026-11-15 as P3), plus a **"⋯"** that hands off to HA's own
more-info dialog for history and anything else that integration exposes. The header carries the same summary line the old panel led with ("1 cooling · 4 off ·
~0.00 kW"), and an **All off** button, shown only while something is running. There is
deliberately no "all on" counterpart: turning five compressors off is safe and reversible,
turning five on by mistake is neither.

*Every capability is read from the entity's own attributes, never assumed* — the spread is wide
even on one install, let alone across installs:

| What | Read from | Why it can't be assumed |
|---|---|---|
| Which modes to offer | `hvac_modes` (minus `off`, which the power button owns) | This rig: an ECHONET split lists `heat_cool` but a SmartIR Fujitsu lists `fan_only` instead. An unrecognised mode still renders, title-cased, rather than being dropped |
| Stepper bounds + increment | `min_temp` / `max_temp` / `target_temp_step` | 18–30@1 on the IR units, 16–30@1 on the ECHONET ones (and they *move* with hvac_mode); half-degree thermostats exist |
| Whether a temperature can be set at all | `supported_features` — `TARGET_TEMPERATURE` (1) vs `TARGET_TEMPERATURE_RANGE` (2) vs neither | A range thermostat has no single `temperature` attribute: since P3 it gets **one labelled stepper per bound** on its own line (before that, read-only text and a trip to more-info). A fan-only unit gets no temperature UI at all |
| Which secondary axes to offer | `supported_features` bits `FAN_MODE` (8) / `PRESET_MODE` (16) / `SWING_MODE` (32) / `SWING_HORIZONTAL_MODE` (512), **and** a non-empty `fan_modes` / `preset_modes` / `swing_modes` / `swing_horizontal_modes` list | Both, because an integration can advertise the bit and publish no list (this install's fan-only shape) — drawing an empty picker for it would be a dead control. The bit values are grounded in live data here, not memory: 937 = {1,8,32,128,256,512} on an ECHONET split with exactly those attributes, 393 = {1,8,128,256} on a SmartIR blaster with no swing at all, and 401 = {1,16,128,256} on the `climate_scheduler` wrappers with `preset_modes: ['Default']`, which is what pins `PRESET_MODE` at 16 |
| What "on" means | `last_on_operation`, else the first non-`off` entry in `hvac_modes` | `climate.turn_on` leaves "on as what?" to the integration, so the overlay always names the mode via `set_hvac_mode` instead (`climate.turn_off` is a fallback only for an entity that doesn't list `off`) |

**Inline fan, swing and preset** (added 2026-11-15 as P3). Each unit's row carries a chevron
next to the `⋯` that expands a panel of its **secondary axes** — fan speed, vertical swing,
horizontal swing, preset — drawn inline instead of handing the user to more-info and out of the
Grid Lens context the interlock row below supplies. Only axes the entity actually offers appear
(see the capability table above), in that fixed order, and a unit with none gets no chevron at
all. The four are one table in the card (`AC_AXES`: feature bit, list attribute, value
attribute, service, field) rather than four near-identical code paths, because they differ only
in those five things and crossing any one of them — sending `swing_mode` to
`set_swing_horizontal_mode`, say — is a control that silently moves the wrong vane.

**Short option lists are chips; long ones are a native `<select>`** (`AC_CHIP_MAX = 5`). Not a
style preference: the ECHONET splits on this rig publish **26** horizontal swing positions and 9
fan speeds, which is several hundred pixels of wrapped buttons inside a 420px sheet, while the
SmartIR blasters publish exactly 5 fan speeds (`auto`/`high`/`med`/`low`/`quiet`) — so both
sides of the threshold are exercised by real hardware here, not only by fixtures. The `<select>`
is deliberately the *platform's* own and not one of HA's internal picker primitives, for the
same reason the whole overlay has its own chrome: those elements are only defined once a
frontend chunk that registers them has loaded, which on a dashboard where the user hasn't opened
a more-info dialog this session means empty boxes. A native select is also keyboard- and
screen-reader-correct for free. Because a `<select>` reports through `change` rather than
`click`, the overlay slot carries a **second delegated listener** for it, under the same
once-only bind guard; the click listener's blanket `stopPropagation()` doesn't interfere, since
it never calls `preventDefault()`.

Two details that are easy to get wrong and are tested:

- **A value the entity reports but doesn't list** (set outside HA, or a lagging list) is
  *prepended* to the options rather than dropped. A `<select>` whose value matches no `<option>`
  renders its **first** option as selected, which would silently misreport what the hardware is
  doing.
- **Option labels are faithful, not prettified** — underscores to spaces, first letter
  capitalised, and nothing else. These are the integration's own tokens (`lc-center-rc`,
  `medium-low`), and inventing friendlier names for 26 vane geometries we can't verify would
  mislabel them. An ugly correct label beats a pretty wrong one on a control that moves hardware.

**Dual setpoints for a range thermostat** (added 2026-11-15 as P3). A `TARGET_TEMPERATURE_RANGE`
entity has no single `temperature` attribute, and until P3 its low/high pair was read-only text
with more-info as the only way to change it — meaning a Nest/Ecobee-class install had no
editable target in the overlay at all. It now gets one labelled stepper per bound, on its own
line in the same gutter as the mode chips (two steppers plus labels don't fit beside a name and a
power button in a 420px sheet). Semantics are the single stepper's, deliberately: step from the
*effective* value, quantise to the entity's own grid, clamp to its own `min_temp`/`max_temp`,
coalesce a burst into one call, disabled while the unit is off. Two rules are specific to a pair:

- **Both bounds go in every call.** HA's `set_temperature` takes `target_temp_low` and
  `target_temp_high` as two independent fields, and an integration handed only one sees the other
  as unset — some reject the call, some apply a default. Sending the pair being displayed is the
  only version that means what the UI says.
- **The bounds can't cross**, and stop a full step apart rather than meeting. Most range
  thermostats have a dead band and refuse `low == high` outright; one step is the smallest
  separation the entity's own grid can express, and where its real dead band is wider the
  integration clamps further and the next state tick shows it.

⚠ **Neither of these two P3 halves has met the hardware they're for.** No unit on this install
is a range thermostat, and none of the five controllable ones advertises a preset — both shapes
are covered by fixtures and by mutating a copy of the live states dump, which is strictly weaker
than the fan/swing half (verified against five real units). A real range thermostat or a
willing tester is still the outstanding check.

**Secondary controls, like the setpoint steppers, are read-only while a unit is off** — the
panel still *opens*, so the current fan speed and vane positions are legible without turning the
compressor on to look, but the controls are disabled and carry a tooltip saying why. Same reason
as the stepper's: on an IR blaster a `set_fan_mode` is a physical transmission that can wake the
unit, not the harmless no-op it is on a polled thermostat. Consistency across all units was
chosen over a per-integration carve-out that can't be verified brand by brand. Expander state is
card state, not entity state (`_acExpanded`), so toggling re-renders directly rather than waiting
for a signature change — and **closing the sheet collapses every unit**, so a modal always
reopens in its compact shape instead of five units tall because of taps in a previous session.

**The Grid Lens control-interlock row** (added 2026-11-13 as P2, the overlay's second half).
Under each unit's hardware controls sits one line saying *who is in charge of that unit right
now*, and the buttons to change it. This is the only thing the overlay offers that HA's own
more-info dialog cannot, and it's what justifies a custom panel rather than embedding HA's
thermostat card:

| Pill | When | Line underneath |
|---|---|---|
| **Scheduled** | the plan has it running this half-hour (`commanded: on`, or `plan_w > 0`) | "The plan is running it in this half-hour" |
| **Greedy** | Greedy Consumption is what's holding it on | the specific reason — free import, surplus export, or forecast surplus (with its `forecast_target_w` when it has one) |
| **Forced on** / **Forced off** | a manual override is set | "Grid Lens will not turn it off / on while this is set" |
| **Auto** | Grid Lens is scheduling it, nothing running now | the greedy-armed-but-blocked reason when there is one (outside the availability window, battery priority, no grid power sensor), else the controller's own `note` |
| **Control off** | the per-device control switch is off | "pick Auto to hand it the plan" |
| **Stopped** / **Paused** | SOC cutoff reached / subscription inactive | the actionable reason |
| **No control** | a Grid Lens load with no control entity (measured only) | how to assign one; the buttons render disabled rather than missing |
| *(no pill)* | a `climate.*` unit that isn't a Grid Lens load at all | one muted "Not scheduled by Grid Lens" line, **no** control group — a full disabled group per unit would cost an install with five unmanaged units 5×34px of dead chrome for a fact one line states |

**The buttons are the Deferrable Loads card's own control, not a second control path.**
`Off now` / `On now` / `Auto` write the three real `GridLensLoadOverrideSelect` options
(`Force Off` / `Force On` / `Auto`) via `select.select_option`, and `Auto` *also* turns the
per-device control switch back on — identical semantics to
`grid-lens-load-control-card.js`'s `.ovr` handler, deliberately mirrored (`AC_OVERRIDE_OPTIONS`
in the card names the strings once). For the same reason **Auto only highlights when the
control switch is actually on**: an override cleared while control is off is *not* Grid Lens
driving the unit, and showing it as Auto would claim it is. Priority order when several things
are true at once is SOC cutoff → entitlement → override → control-off → greedy → plan, which
matches what `load_control_manager.py` actually enforces (the SOC cutoff is a hard interlock
that beats an override, so it is reported ahead of one).

**It also carries the revert warning, on exactly the units where it's true.** While Grid Lens
is free to command a unit (controllable, control on, Auto, entitled — the `drivable` flag), the
row is marked and its tooltip adds that a power change in the controls *above* can be reverted
within a few minutes, with the fix one button away in the same row. Before this, that caveat
existed only in `docs.html`. A forced or control-off unit gets no warning, because there is
nothing to revert it.

**Resolution is one shared index.** `_loadControlIndex()` builds `join key → {control switch,
override select}` in a single pass over `hass.states` (cached per `hass` object plus a
state-count guard), joined on the `switch` attribute every Grid Lens control entity publishes
(`control/load_controller.py`'s `join_key`) — never on entity naming. `_controlSwitchFor()` now
reads that same index, so the interlock row and the node's greedy badge cannot disagree about
which switch belongs to a load, and the per-load scans that ran once per load per `hass` tick
are gone. The row's fields live in that switch's **attributes**, on a switch whose own state
string means "control enabled" and so barely moves, so the watch signature needed a second
aircon term (`acCtlSig`) on top of the first — without it an `Off now` tap would leave a stale
reason and a stale selected chip on screen.

**Optimistic, because half these units have no feedback loop.** A command shows its new value
immediately with a slow pulse on the control that was tapped, held for 6s
(`AC_PENDING_TTL_MS`) or until the entity catches up — whichever comes first. A pending value
that now matches the entity stops being pending *by definition*, so confirmation clears the
pulse with nothing watching for it, and the TTL is the backstop for the SmartIR/Broadlink
blasters, which are open-loop IR. Without it the panel would snap back to the old value on its
next re-render and read as a broken control. For the same reason the stepper is **disabled while
a unit is off** (on an IR unit a `set_temperature` is a physical transmission that can wake the
unit up, not the harmless no-op it is on a polled thermostat) and a burst of taps is
**coalesced into one `set_temperature`** at the final value, quantised onto the entity's own
step grid and clamped to its own min/max.

**The card's `hass` watch signature needed its own aircon term for any of this to work.** That
signature compares *state strings* for a hand-picked entity list, and most `climate.*` entities
aren't in it at all (only those that happen to be a deferrable load's `switch_entity`), while
everything the overlay displays or writes — `temperature`, the `target_temp_low`/`_high` pair,
`hvac_action`, `fan_mode`, `swing_mode`, `swing_horizontal_mode`, `preset_mode`,
`current_temperature` — lives in **attributes**. P3 added the swing and preset terms for exactly
this reason: an entity's state string doesn't change when a vane moves, so without them tapping
a swing position would leave the old one selected on screen until some unrelated sensor ticked. Before the term was added, setting 22→23 left
the card showing 22 until some unrelated power sensor happened to tick, i.e. the control looked
broken for up to several seconds every single time.

**Mechanics worth knowing before changing it.** The overlay mounts in a persistent slot that is a
**sibling of `ha-card`, not a child** (`position: fixed`, so it stays clear of the card's own box
and the square-aspect sizing the diagram lives under), and it gets **one delegated click
listener** bound once to that slot — its HTML is rewritten whenever the content changes, so
per-element listeners would either be lost or stack up. Both the overlay's markup builder and its
CSS (`_airconPanelCss()`) are shared verbatim by the classic and scene layouts, like
`_paletteCss()`, because those two style blocks are duplicated and the scene copy is the one
nobody would notice had drifted. Open/closed state lives on the component instance
(`_airconOpen`), not in the DOM, and the overlay closes itself if the node disappears
(`show_aircon: false`, or the last `climate.*` entity removed). Covered by
`gridlens-api/tests/test_powerflow_aircon_panel.mjs` (**123** assertions: the capability
shapes, the command semantics, the interlock row's pill/priority/write semantics over a
real-shaped deferrable-load + control-switch + override-select fixture set, and P3's axis
resolution / chip-vs-select threshold / per-axis service+field / dual-setpoint crossing and
clamping). The fixtures' fan, swing and horizontal-swing option lists are this install's real
ones verbatim, including all 26 horizontal positions — tidying them up would delete the case
`AC_CHIP_MAX` exists for.

**Load popup: pool pump, hot water, any on/off load** (added 2026-12-18, both layouts).
`_devPanelKind()` returns `'load'` for every deferrable load that isn't modulating and isn't
`climate.*` (aircon units stay on the dragon's overlay). Tapping the node opens
`_loadOverlayHtml()`, which has:
- **Header**: running kW or Off.
- **Controls**: Off / Run now / Auto, and "Run now for" (the timed override, §6). These rows
  are shared with the EV popup through `_devCtlRowHtml` and `_devForRowHtml`, and the wording
  is per kind: "Running now" / "Held off", never "Charging".
- **Plan, next 24 h**: a 48-cell strip plus run ranges, from the trajectory's per-device
  `defer_<i>` kWh, where i is the load's index in `deferrable_sensor_ids`. A slot counts as a
  run at ≥10% of a full slot at rated kW, so LP dust doesn't paint. The EV popup shows the same
  strip as its charging plan.
- **How much**: Today Boost (kWh, shown as ≈ hours at `max_kw`) and Daily Target % steppers,
  each debounced 700 ms into one write.
- **Greedy Consumption**: chips for whichever of the three toggles exist.

**Entity discovery**:
- Daily Target: `daily_target_scope: 'device'`.
- Greedy: `role` plus `switch` == join key.
- Today Boost has no role attribute. It is the load's kWh number that carries none of the
  role keys. Fragile if a fourth kWh number per load is ever added: give Today Boost a role
  attribute then.

`max_kw` was added to `_resolveDeferLoads()`'s allowlist. Tested in
`test_powerflow_device_panel.mjs` (44 assertions in that file now). Not yet clicked through
in a browser.

**Solar outlook popup** (added 2026-12-18, both layouts). Tapping the Solar node shows the
next five days from `sensor.*_solar_outlook` (§3a). Each row has the day, the adjusted
30-min curve, a bar for adjusted kWh with a faint bar for the raw forecast behind it, the
adjusted kWh, the raw forecast figure and the p10–p90 range. Every row shares one scale, so a
bigger bar is genuinely a bigger day. With shade correction off there's no ghost bar, and the
header says "forecast as published". The node is only tappable when the outlook sensor exists.
It uses the device popup's slot and plumbing with the reserved key `SOLAR_PANEL_KEY`; the
logic is `_solarOverlayHtml()`/`_solarSig()`. Tested in `test_powerflow_device_panel.mjs`.
Not yet clicked through in a browser.

**EV charger device popup** (added 2026-12-18, both layouts). Tapping a deferrable-load node
whose `control_type` is `modulating` (in practice an EV charger) opens a popup in the same
slot, with the same chrome and the same delegated listeners as the aircon overlay. Only one
of the two is open at a time (`_devOpen` holds the load's join key). Sections, each one shown
only if its entity exists:
- **Header**: live kW and amps (from the controller's published `voltage` × `phases`),
  plugged in/out, car SOC.
- **Control row**: Stop / Charge now / Auto, written to the override select. The
  interlock wording is `_loadCtlInfo()` (the factored-out body of `_airconControlInfo()`)
  plus EV phrasing: `modulation_source`, unplugged, and the end of a timed override.
- **Charge now for 30 min / 1 h / 2 h / 4 h**: calls `grid_lens.set_load_override`. Only
  offered when the select publishes `override_until`.
- **Charge rate in kW**: a stepper and slider on `number.*_max_current`, the user ceiling,
  never the charger's own setpoint. Debounced 700 ms into one write and clamped to the
  entity's min/max. Under Force On it is the charging rate (see §6a's fix); in Auto it is
  a ceiling.
  Labelled **Max charge rate** (2026-12-18). Since 2026-12-18 the **plan** also respects
  it: `AdvisoryCoordinator._planning_max_kw` hands the LP `min(configured max_kw,
  controller.cap_w)` (cap_w = rated kW, this user ceiling, the setpoint entity's native
  max), and a change triggers an immediate replan. Before, the LP planned at the rated
  kW while the controller obeyed a lower cap, so the plan quietly under-delivered. The
  config screen's Max kW is the charger's rating and is deliberately NOT written by this
  slider (owner asked why it didn't update). Plan comparison still uses the rating.
  `tests/test_planning_max_kw.py`.
- **Charge target** (§9a), on SOC-tracked loads: % by a datetime-local, sent as an
  explicit UTC instant. The service reads a naive datetime as UTC, which would shift a
  local 7:00. Also the **timing preference** chips (§9c).
- **Links**: car-battery history and charger settings.

Satellites are found by `deferrable_sensor_id` = the load's `energy_entity`, which was
added to `_resolveDeferLoads()`'s allowlist (with `plug_entity`) for this. Nothing is found
by naming. Live state (including when the user is mid-edit) is handled by `_devSig()` in the
watch signature, while it is open. `_devBusy()` holds the slot rewrite off while an input
has focus or the slider is being dragged. Covered by
`gridlens-api/tests/test_powerflow_device_panel.mjs` (24 assertions). **Not yet clicked
through in a browser.** Other node types (hot water, pool pump, battery) are meant to follow
the same shape through `_devPanelKind()`.

The read-only panel this replaced is still worth understanding, because its central design
constraint still applies: it was deliberately **not** a native SVG `<title>` (tried first,
reverted same day), since the card fully rebuilds `shadowRoot.innerHTML` on every re-render —
which fires on any watched power change, i.e. every few seconds — so a native title's DOM node
kept getting torn down before the browser's hover-and-wait timer could fire, and it doesn't work
on touch at all. The generic `nodeTooltip` machinery that drove it is still in `_pnode()` and
still works, so any *other* node can opt into a read-only text panel just by setting that field;
the aircon node now sets `airconPanel: true` instead. A `climate.*` entity
that's ALSO a deferrable load's `switch_entity` (e.g. an ECHONET Lite aircon under load control)
is represented here instead of getting its own individual node — full aggregation, no per-unit
carve-out. **Wattage**: summed across whichever units resolve a `power_entity` via that same
deferrable-loads lookup — partial coverage is fine (an install with one metered unit and two
unmonitored ones still shows a number for the one it can see); no wattage line at all when zero
units resolve one, rather than fabricating a figure. Prefixed with **"~"** and called out in the
tooltip as "(estimated)" whenever any summed component is a `LoadEstimator`-backed synthetic
reading rather than a real meter — detected generically by the presence of an `auto_refine`
attribute (a shape unique to `GridLensEstimatedPowerSensor`), not by entity name. This is also
why a bad estimate here (a device on a flaky integration flapping `unavailable` mid-run — see
`load_estimation.py`'s `_confirmed_on` handling) can make the **Home** node read low or 0:
`Home = max(0, whole_home_load − Σ deferrable_loads)`, and every deferrable load's power
(including an over-estimated aircon) is subtracted out of it.

**Seeded dashboard.** New installs get a "Grid Lens" sidebar dashboard built by
`_build_seed_views()` in `__init__.py`, written **once** into `.storage/lovelace.grid_lens`.
Views, in order: **Power Flow, Battery Plan, Settings, Plan Comparison**. Power Flow is
first deliberately — HA opens a dashboard on its first view, so that's the landing page;
Plan Comparison sits last as the occasionally-revisited "should I switch retailer?"
screen (reordered 2026-08-20, user request).

**Power Flow view** (split out of Battery Plan 2026-08-20, user request) — the
`grid-lens-powerflow-card` diagram + `grid-lens-power-chart-card`, with a
`grid-lens-price-chart-card` (current plan's buy/sell rate, elapsed today + forecast) as a
full-width section under the power chart (added 2026-09-10, user request), and the compact
`grid-lens-advisory-card` status bar (see table above) pinned at the top so "when did the
optimiser last run" is visible without switching to the Battery Plan view. The current
buy/sell **rate number** shows in that status bar's own second header row, next to the
battery pill ("Buy 22.1c · Sell 3.0c") — see the `grid-lens-advisory-card` entry above for
the full history of where this number has lived (Grid node 2026-09-11 to 2026-10-28, back
to the header — permanently now — 2026-10-28). The rate *graph* stays under the power
chart (`grid-lens-price-chart-card`).

**Power Flow layout toggles** (added 2026-08-20, user request). Two entities —
`switch.*_show_scene_power_flow` and `switch.*_show_classic_power_flow`
(`EntityCategory.CONFIG`, `RestoreEntity`-persisted, defined by `_POWERFLOW_LAYOUTS` in
`switch.py`) — independently show/hide a `scene` and a `classic` instance of the Power
Flow diagram. **Both can be on at once**, rendering side by side with scene on the left.
Defaults: classic ON, scene OFF (classic is the low-CPU option — a fresh install
shouldn't decode scene video without opting in). Ordinary switches, so an automation can
drive them too (e.g. scene only on the wall tablet in the evening).
- The seed wraps each diagram in a native `conditional` card keyed to its switch, inside
  the `flex-row-card`. **`flex` goes on the conditional wrapper, not the diagram** — the
  flex-row card lays out its direct children, which are the wrappers.
- `grid-lens-flex-row-card` collapses a child that hides itself (`el.hidden`) out of the
  row entirely — needed because it sets an inline `display:block` on every child, which
  otherwise beats `[hidden]{display:none}` and leaves a blank gap holding its flex basis.
  Uses a `MutationObserver` on `hidden` as well as syncing on `set hass`, since a
  conditional card flips `hidden` when *it* receives hass, which can land after ours.
- **With both layouts on, the power chart moves to a full-width line underneath them**
  rather than squeezing three across. Driven by the flex-row card's
  `own_line_when_siblings: N` per-child option (seed sets `2` on the chart), evaluated
  against *live* visibility — so it reflows as the toggles change, not baked into the
  seed. Implemented by nesting the non-own-line children in a nowrap `.group` and
  switching only the own-line child's basis to 100%; the main row deliberately still
  doesn't use `flex-wrap`, which this card abandoned early on because wrapping keys off
  flex-*basis* rather than post-shrink size and broke rows far too eagerly.
- The toggle chips are rendered by `grid-lens-advisory-card`'s `layout_toggles` config
  (a generic list of `{entity, label}` — nothing Power-Flow-specific about it; works in
  the full card too, not just `compact`).

**Justified row sizing** (added 2026-10-23). Each diagram reports its own natural aspect
and the row sizes itself from that, so every combination of the two layout toggles fills
the space instead of only the one the numbers were tuned for.

**⚠ The aspect is only as good as the viewBox, and the viewBox is only as good as
`_actorBox()`'s label-width estimate (2026-10-24).** Four consecutive layout fixes were
shipped against a dead-space complaint that was not in the row, the cap or the handshake at
all — it was in the one number all three are derived from. `_actorBox()` estimates a label's
width from its **character count** (0.55em average advance; `getComputedTextLength()` only
exists post-render). Label text is interpolated into the SVG **raw** by `_valueLines()`/
`_pnode()`, so a value may legitimately carry markup — and the Grid node's buy/sell line
(removed 2026-10-28; see the `grid-lens-powerflow-card`/`grid-lens-advisory-card` entries
above — at the time of this fix it was still on the node) bolded whichever side was
currently in play with a `<tspan style="font-weight:700">` wrapper. Those 38 characters
paint nothing, but they were counted. Measured against this rig's live state at the time:

| grid state | viewBox before | aspect | dead units right of the last circle | after |
|---|---|---|---|---|
| idle (no bold, no tags) | 494×462 | 1.069 | 32 | unchanged |
| importing | 680×482 | 1.412 | **161** | 494×462, 1.069, 32 |
| exporting | 680×482 | 1.412 | **161** | 494×462, 1.069, 32 |
| exporting, negative FiT | 684×482 | 1.420 | 165 | 498×462, 1.078, 36 |
| **spread across a day** | | **32.9%** | | **0.82%** |

Both open symptoms, one cause. The 161 units are ~134 CSS px of nothing down the card's
right-hand side — the row was faithfully sizing a box that genuinely *was* that shape, just
mostly empty, which is why every measurement of the row itself came back correct. And
because the bold only exists while importing or exporting, the reported aspect jumped 33%
each time the grid crossed the idle threshold and the row resized every card on the line:
*"it's been ok for most of the day, but now looks like this"* was the grid going idle.
`_actorBox()` now strips tags before counting, for value, name and subtext alike — at the
measurement site rather than the one call site that currently emits markup, since anything
rendered through `_pnode()` may carry it. Guarded by §8 of
`gridlens-api/tests/test_powerflow_aspect_report.mjs` (both label anchors, and that
stripping doesn't swallow the newlines the label *drop* is counted from).

**`:host { display: block }` is load-bearing, not cosmetic (2026-10-24).** A custom element
is `display: inline` until told otherwise, and **ResizeObserver reports no content box for a
non-replaced inline element** — it fires once with 0×0 and never again. `_hostW` therefore
sat at 0 for the life of every card, so the entire width-aware half of the classic layout
(compact geometry below 480px, the label font boost) had been dead. It read as working
because every consumer treats 0 as "width not known yet" and falls back to exact desktop
geometry: correct on a desktop, wrong on a phone. Found by the `debug` readout printing
`host 0` next to `card 568`. The rule lives in `_paletteCss()`, the one style block both
layouts emit verbatim, so the two can't drift; §9 of the same test pins it there.

**`debug: true`** (Power Flow card, classic layout) prints one small grey line under the
diagram: `js <?v= from import.meta.url>`, `vb <W>x<H> a=<aspect>`, `--aspect <resolved>
--cap <resolved>`, `host <_hostW>`, `card <measured rect>`, `svg <measured rect>` — the
asked-for and the given halves side by side, rects read in a `requestAnimationFrame`. It
exists because a card whose size depends on a handshake between two components across three
shadow roots cannot otherwise be diagnosed from a screenshot: no amount of reasoning from
pixels distinguishes "the fix is wrong" from "the fix isn't loaded", and `js ?v=…`, read
from the module's own URL, is the only thing that settles which build a browser actually
ran. Both of the fixes above came straight off one line of it.

- `grid-lens-powerflow-card._reportAspect()` dispatches a **bubbling, composed**
  `grid-lens-aspect` event carrying `{ aspect, maxHeight }` whenever its shape changes.
  Classic reports its computed viewBox ratio (which moves with node count, the fan's
  growth guard and `icon_scale`); scene reports its background image's (fixed 1360×752 →
  1.81). `composed` is required — the card sits inside a `conditional` card's shadow root
  on the seeded dashboard, and a non-composed event never leaves it.
- `grid-lens-flex-row-card` ignores that child's configured `flex` and sets
  **`flex: 0 1 <aspect × cap>px`** instead. One line does the whole job: flex-shrink is
  distributed *in proportion to basis*, so when the line overflows every item shrinks by
  the same factor and the ratios survive — width ∝ aspect means **height equal**, with no
  measuring, no `ResizeObserver` and no height arithmetic on either side. Shrink-only
  (grow 0) stops a diagram inflating past the cap when there's slack, leaving it for a
  growable sibling (the power chart) or `justify-content: center`.
- `cap` = the row's `max_row_height`, **intersected** with the child's own `max_height` if
  the user explicitly set one. Neither → `DEFAULT_DIAGRAM_HEIGHT` (560). The cap is only an
  upper bound: a narrower row justifies itself down from it.
- **The cap goes back the other way too**, as the inherited custom property
  `--gl-diagram-max-h` on the row's wrapper. The card's `max_height` **default is 420px**,
  so without the explicit-only rule above every justified row came out 420px tall.
- **⚠ The cap is applied as a cap on the card's WIDTH, never as `max-height` on the diagram
  box** (`_diagramMaxW()`: `max-width: calc(var(--gl-aspect) * (cap − padY) + padX)`, with
  `--gl-aspect` published by each render). This is not a style preference. The classic
  layout's box is an `<svg>` — a **replaced element** — so CSS's replaced-element constraint
  algorithm transfers a binding `max-height` back through the aspect ratio and shrinks the
  **width** as well; the box ends up narrower than its card and, being a block, flush left.
  That is the "stuck in the top-left corner with dead space to the right" the user reported
  twice on 2026-10-23. The scene layout's box is a plain `div`, where the same `max-height`
  doesn't transfer — it just crops the photo via `object-fit: cover`. **One cap, two
  completely different failures, neither of them an error**, which is what made it hard to
  read on screen. Capping the width means the box always fills its card exactly and what
  shrinks is the card. It also makes the cap immune to aspect drift: `--gl-aspect` is the
  current render's, while the width a row gave the card can be up to one deadband stale.
- **What this replaced, and why it looked wrong.** A fixed px basis plus `max_width` per
  card, with **flex-grow 0** — so a visible card could never claim space a hidden sibling
  gave back, at any width. Measured on a 1571px viewport with both layouts on: 105px dead
  to the right of the row and a **101px height mismatch** between the two diagrams (scene
  900×527, classic 550×426, classic sitting exactly on its own 550 cap). After: scene
  977×540 + classic 578×540, row exactly filled.
- **Gotcha: the nested `.group` needs an explicit summed basis, never `auto`.** Two wrong
  answers were tried first. `flex: 1 1 auto` (the original) let the group claim the line's
  leftover with no child willing to expand into it, stranding 139px *inside* the group
  where the chart couldn't reach it. `flex: 0 1 auto` was worse: an `auto` basis makes a
  flex container size to its **max-content**, which for shrink-only children is derived
  from their own intrinsic sizes — the CSS default 300×150 replaced box — not from the
  flex bases just set, so the whole row collapsed to ~150px tall ("both views are very
  very very small"). `_syncVisibility()` sums the children's bases itself.
- **Gotcha: a child's FIRST announcement is its only obligatory one.** The card dedupes, so
  a layout whose aspect never changes (scene's constant 1.81) that is missed once is missed
  for the life of the page — and the row silently falls back to the configured `flex` with
  no error anywhere. The original code set `el.hass` on a **detached** element before
  appending it and before attaching the listener; the powerflow card renders synchronously
  on `set hass`, so whether it worked at all depended on whether the row already had `hass`
  by the time its async build ran. It worked in one screenshot and not the next. Three
  things now make it order-independent: one delegated listener on `.wrap` created before any
  child exists (the child is identified from `composedPath()`, since `event.target` has been
  retargeted to the `conditional` wrapper); `hass` set **last**, after every child is in the
  tree and connected; and the card clearing its own dedupe in `connectedCallback()`.
- **Gotcha: aspect reporting is a closed loop and is deliberately damped.** A new aspect
  changes the card's rendered width → `_hostW` → `_fontBoost` → label sizes → the classic
  viewBox → the aspect. Three brakes: the `ResizeObserver`'s existing 8px deadband, a 3%
  deadband in `_reportAspect`, and a rate fuse (6 reports in 2s freezes reporting for the
  life of the element). A slightly-wrong size beats a flickering one.
- Tests: `custom_components/grid_lens/tests/test_flex_row_sizing.mjs` (45 checks — drives
  the real card class against a DOM stub, then resolves the flex line with a miniature
  CSS-flexbox implementation, because the load-bearing step — basis-weighted shrink —
  lives in the browser, not in our code) and `gridlens-api/tests/test_powerflow_aspect_report.mjs`
  (28 checks, the reporting side). Both run with plain `node`, no npm install.
- **Sizing is no longer set per layout — the row justifies itself** (2026-10-23, user
  request: *"is there a way to make the sizing dynamic too… different combinations of
  these being enabled/disabled look quite wrong"*). See **Justified row sizing** below.
  There is now exactly one size number for the whole row, `max_row_height: 540` on the
  flex-row card; `max_height`/`max_width` are **deliberately absent** from both diagram
  cards in the seed, and re-adding a per-layout `max_height` is precisely how you get
  unequal heights back (the row intersects a card's own `max_height` with
  `max_row_height`). The scene instance also sets
  `show_labels: false` — its photoreal elements are themselves the indicators, so
  overlaid name/value text just clutters the artwork; classic keeps its labels since it
  has no other way to identify a node. Nodes stay tappable either way.
- `show_ev` is **derived, not hardcoded**: the dedicated EV satellite node is suppressed
  when any deferrable load has an SOC sensor configured (that field exists for an EV
  charger — §5), since the vehicle is then already drawn as a load node and would appear
  twice. An install whose EV isn't a deferrable load still gets the satellite.
- **Scene's crop videos are the only thing in the card that still moves**, and they carry
  two safety behaviours worth knowing about (both 2026-10-19):
  - **A clip the browser can't decode is given up on, not retried forever.** The `pause`
    listener in `_buildSceneCrops()` exists to recover from decoder-slot eviction (the
    browser silently pausing one `<video>` to free a decoder for another). It originally had
    no failure path, so a genuinely undecodable clip produced the same bare `pause` and
    `play() → decode error → pause → play()` ran unbounded, **pegging a core**. Reported as
    a laptop fan at full tilt, with the console flooding
    `Media resource … could not be decoded` / `NS_ERROR_DOM_MEDIA_FATAL_ERR`. Two brakes
    now: an `error` listener marks the crop dead, and the self-heal is budgeted (4 resumes
    per 5s) for the variant where a decoder can never be reacquired and no error ever
    fires. A dead crop stops animating and leaves the **static poster's artwork** showing —
    the same degradation a crop role with no video asset already gets — and logs one
    `[grid-lens-powerflow] scene crop "…" disabled` warning. Assigning a different `src`
    clears the flag, so one bad clip can't disable a crop's other states.
  - **Motion is gated.** An `IntersectionObserver` pauses the crop videos when the card is
    scrolled out of view, and `prefers-reduced-motion: reduce` keeps them paused outright
    (ambient clips then sit on their first frame rather than autoplaying). Videos pause via
    an internal `pausedByUs` flag so the decode self-heal above treats it as intentional
    rather than an eviction to fight. `render()` re-asserts the gate, since a freshly built
    crop video starts out playing regardless.
  - **Known waste, not yet fixed:** seven of the eleven bundled clips still carry an `mp4a`
    audio track that the card mutes and the browser decodes anyway (831 software audio
    decode requests in a 5.7s profile). Needs `ffmpeg -an`, which isn't available in the
    add-on container or on the LXC — see `gridlens-api/docs/OPEN_ITEMS.md`.

**Battery Plan view** — the status tiles (Now/SOC now/Planned end/Plan net cost), the
full (non-compact) `grid-lens-advisory-card`, and the SOC/dispatch/price/cash forecast
charts. No longer includes the Power Flow diagram (moved to its own view above).

**⚠ Seed the dashboard THROUGH its live `LovelaceStorage`, not a bare `Store`.**
`_register_dashboard` runs on `EVENT_HOMEASSISTANT_STARTED`, by which point the lovelace
component has already built a `LovelaceStorage` for each registered dashboard — and that
object caches its config in memory on first load. A dashboard whose store file didn't exist
at startup (the first-run case) has already cached "no config", so writing the seed file via
a separate `Store` leaves the stale cache serving an **empty dashboard for the rest of the
session**: HA renders the title plus an untitled "New section" placeholder, with **no log
line and no browser-console error**. Fixed 2026-08-20 by calling the live dashboard's own
`async_save()` (which updates the cache and notifies listeners) when one exists, falling back
to the raw store only when there's no live object yet. Every new install previously got a
blank Grid Lens dashboard until its next HA restart. Symptom is indistinguishable from a
corrupt/rejected config — if a seeded dashboard ever looks blank again, check whether the
on-disk file is correct *and* whether anything wrote it behind the live object's back, before
suspecting the seed content.

**⚠ Two rules that bite:**
1. **Card JS changes reach every dashboard automatically** (the seed just instantiates the
   card). **Dashboard structure/config changes do not** — adding/removing a card, changing a
   card's YAML options, view layout — those must be mirrored in `_build_seed_views()` **in
   the same change**.
2. **Card cache-busting is driven by `_CARD_VERSION` in `__init__.py`** — the single source
   of truth, force-rewritten into every Lovelace resource URL on every HA startup. Editing
   `.storage/lovelace_resources` directly or via websocket *appears* to work and silently
   reverts on the next restart. To ship a card change: bump `_CARD_VERSION`, run
   `sync-to-ha.sh`. If `grid-lens-chart-common.js` itself changed, **also bump its `?v=`
   sub-import string in every card that imports it** — ES modules cache by exact URL.
3. **`grid-lens-powerflow-card.js` doesn't live here.** Its source of truth is
   `gridlens-api/app/cards/grid-lens-powerflow-card.js` (private repo) — `sync-to-ha.sh`
   never touches it. To ship a change to it: edit it in `gridlens-api`, push to `main` (the
   self-hosted runner rebuilds/redeploys the API container automatically), then bump
   `_CARD_VERSION` in the public repo and `sync-to-ha.sh` as usual so browsers fetch the new
   version through the proxy. See §12 for why it's served this way.

---

## 11. Observability

Because layers 2 and 3 take actions the user didn't ask for slot-by-slot, "why did it do
that?" has to be answerable from the dashboard alone.

| Surface | Answers |
|---|---|
| `switch.*_battery_control` attributes | Applied action/power, last tick, plan age, degraded state, note. |
| `switch.*_<device>_control` attributes | Commanded state, threshold, override, all three greedy toggles, **`greedy_reason`**, **`greedy_blocked`**, **`forecast_free_kwh` / `forecast_needed_kwh` / `forecast_target_w`**, note. These three are now derived by `LoadControlManager._bonus_attribution` from the live LP bonus (cut over 2026-11-01, §7) rather than a condition this controller evaluates itself — same names, same meaning ("energy the plan expects to use opportunistically right now / over the rest of today"), new source. `forecast_target_w` is 0 whenever there's no live bonus for this device right now, and absent entirely (not just 0) whenever `plugged_in` is `False`, under override, or SOC-cut-off. Also `name` (the authoritative device label — an entity_id slug is **not**, see §11a), `plugged_in`, `plan_w` (already includes any bonus), `plan_slot_start`. Modulating devices add `control_type`, `setpoint_entity`, `min_w`/`cap_w`, `commanded_w`/`commanded_setpoint`, `last_write`, `modulation_source`. **Refreshed every tick** (`_tick_device` / `_fast_tick_device` call `_notify`, added 2026-09-11) — before, these froze at whatever the last `enable`/`disable`/override action produced, so the card could show `note: not_started` for hours while greedy was in fact evaluating every 5 min. |
| **Load Control card** | Per row: control state, and a live greedy line — the firing reason (the bonus-attribution case shows the live draw, e.g. "soaking forecast surplus at ~840 W", §7), or why it's blocked (including **"export is being wasted, but no grid power sensor is set"**, §7 — the only blocked state that will *never* clear on its own, so it names the fix rather than reading as "not yet"), or the **forecast-surplus progress bar** (`6.2 / 8.0 kWh`, hover/focus tooltip explains it — the bar reaches 100% exactly when the rate would clear an on/off device's full draw). Shown both while armed and tracking toward the trigger, and after it's fired — the same bar, capped at 100%, rather than only appearing pre-trigger. For a modulating device (§6a): live amps + kW, the max-current ceiling input, and a one-line "why" — `modulation_source` (plan / surplus / override / off) and `plugged_in`. "Why is my car charging at 8 A right now?" must be answerable from the row. A device whose SOC ceiling is why today's scheduled charge falls short of its 14-day average (`ev_soc_status.soc_limited`) gets a **"SOC-limited · `<got>` of ~`<target>` kWh"** line next to that average, tooltip explaining the headroom maths and pointing at Max SOC % in Reconfigure (2026-09-07). |
| **Load Control card → Estimator panel** | Per-device toggle (rows backed by a `LoadEstimator`, §5, only) expanding: current estimate/seed kW/sample count/calibration source, a convergence chart of the estimate over time, and the last 8 accept/reject decisions with why (`implausible`, `contaminated`, own-meter `too_short`/`counter_reset`). "Why does this estimate look wrong?" must be answerable without `ha core logs`. |
| **Power Flow card** | A badge on a load node while *greedy*, not the plan, is holding it on — leaf for the two instantaneous reasons, sun-alert for forecast surplus, with the kWh figures in the tooltip. |
| **Power Chart card** | Free-energy time bands: **orange = free energy being wasted** (plan exports into a ≤$0 export price), **teal = free import window**. Legend appears only when a band is in view; the crosshair tooltip names the band. |
| `ha core logs` | Every optimiser run logs horizon, device count, solver status, credits, caps, export floor. |

**⚠ Read live control state from the control SWITCH, not the `deferrable_loads` sensor
attribute.** That sensor is a `CoordinatorEntity` tied to the plan-comparison run, so its
attributes only refresh when a comparison lands — while control state flips on the 5-minute
tick. The switches are plain polled entities and are the only surface that tracks live.

---

## 12. Account, tiers, entitlement

⚠ **Withdrawing a file from `www/` does not remove it from existing installs, and
`/grid_lens` serves that whole tree.** An in-place update — HACS, or `sync-to-ha.sh`'s
`cp -r` — copies files in and never deletes. `grid-lens-powerflow-card.js` was moved to
`gridlens-api` behind `PowerflowIconView`'s entitlement check on 2026-08-02, but every
install that updated across that commit kept the pre-gating copy at
`/grid_lens/cards/grid-lens-powerflow-card.js`, **outside the gate and reachable by anyone
with the URL**. Found on the dev rig 2026-08-28, still dated Aug 2. The Lovelace resource
had correctly pointed at the gated `/api/` path the whole time — nothing referenced the old
file, it was simply still on disk being served.

`_WITHDRAWN_WWW_FILES` in `__init__.py` lists exact relative filenames the integration once
shipped and must never serve again; `_prune_withdrawn_www_files()` deletes them **before**
the static path is registered, so there is no window in which one is reachable, and logs at
`warning` — the only signal an install was ever exposed. Exact filenames only, never globs
or paths, with an `is_relative_to()` guard, because this unlinks from the user's filesystem.

**Gating a card is therefore a two-part change:** move it to `gridlens-api/app/cards/` *and*
add its old `www/` filename to `_WITHDRAWN_WWW_FILES`. Doing only the first leaves every
existing install serving it ungated. Covered by `tests/test_withdrawn_www_prune.py`.


- **Free** — model your own current plan. No API key needed; the integration registers the
  installation automatically.
- **Pro ($1/month)** — all plans for your state.
- **Control entitlement** — battery control and deferrable-load control share one
  entitlement column. It **fails closed**: no actuation until the API confirms. Revoking it
  stops actuation immediately but *keeps user intent*, so a re-grant auto-resumes without
  the user re-toggling every switch.
  **A revoke is surfaced, not silent** (fixed 2026-10-31 — found via a real Stripe
  `customer.subscription.deleted` test-mode event that revoked the dev rig's own
  entitlement with zero visible cause beyond a raw `entitled: false` attribute nobody was
  reading): `control/manager.py` and `control/load_control_manager.py` each raise a
  `persistent_notification` (`grid_lens_battery_control_not_entitled` /
  `grid_lens_load_control_not_entitled`) on a confirmed revoke transition — never from
  `enable()`'s refusal path, since the "never yet confirmed" fail-closed window right
  after a restart is normal and must not read as a revoked subscription — and dismiss it
  on re-grant. `status()`'s `note` is overridden to `"not_entitled"` whenever entitled is
  false, which `friendlyNote()` (`grid-lens-chart-common.js`) renders as "Subscription
  inactive — resubscribe to resume control"; `grid-lens-advisory-card.js`'s battery status
  pill shows a distinct "Subscription inactive" warning (icon `mdi:lock-alert-outline`,
  `battToggle: false` — toggling the switch cannot fix this) instead of the generic
  "Battery control off" it used to show for every off-reason alike. Deferrable-load
  devices get `entitled`/`note` published per-device in `LoadControlManager.status()`'s
  `devices[i]` dict for the same reason.
- **Battery Control + Power Flow add-on** (`ApiKey.battery_control` / `ApiKey.powerflow_card`,
  granted/revoked together by one Stripe Price — `gridlens-api/app/billing.py`) — an optional
  paid add-on on top of either the free or Pro plan-comparison tier; see `subscribe.html`.
  **The Power Flow card itself is the gate, not just its data**: unlike every other card
  (shipped free, source in the public repo), `grid-lens-powerflow-card.js`'s source of truth
  lives in `gridlens-api/app/cards/`, served only via `GET /cards/powerflow`
  (`gridlens-api/app/cards.py`), gated on `powerflow_card` — 402 if not entitled. The public
  integration never ships this card's code at all. `custom_components/grid_lens/__init__.py`'s
  `PowerflowCardView` proxies it: fetches server-to-server with the install's own API key
  (the browser never sees the key), caches per config entry (5 min if entitled, 60 s if not,
  so an upgrade is reflected reasonably promptly), and on a network failure **prefers
  re-serving a stale-but-real cached copy over the paywall** — an API outage must never nag a
  paying customer. Not entitled (or nothing ever fetched) serves
  `powerflow_locked.LOCKED_CARD_JS`, a self-contained upsell stub registered under the *same*
  custom-element tag (`grid-lens-powerflow-card`) so existing dashboard configs, including the
  seeded one, don't need to know which variant they're getting.

**⚠ Every asset exclusive to a gated feature must be gated the same way as its JS — not
just the code.** Found 2026-08-05: all 29 of the Power Flow card's node icons (battery,
solar, grid, EV, water-heater, aircon) had been sitting in the *public* `gridlens` repo's
`custom_components/grid_lens/www/icons/` the whole time, served as plain static files —
predating this card being gated at all (`git log --follow` traces the oldest one back to a
pre-gating "power-flow POC" commit) and never moved when gating was added. No other (free)
card referenced any of them, so the exposure bought nothing and just quietly undermined the
entitlement boundary this section otherwise describes carefully. Fixed by mirroring
`PowerflowCardView` exactly for binary assets: `PowerflowIconView`
(`/api/grid_lens/icons/{filename}`) proxies `GET /cards/powerflow/icons/{filename}`
(`gridlens-api/app/cards.py`, same `require_api_key` + `powerflow_card` check, filename
checked against a strict allowlist regex before any filesystem access), and the icon files
themselves now live in `gridlens-api/app/cards/icons/`, not the public repo. **The lesson for
any future gated feature**: adding a new node icon, image, or other binary asset that only
that feature uses means adding it to the *private* repo's icon directory and, if it's a new
top-level asset *type* (not just a new file under an existing served path), extending
`PowerflowIconView`/`cards.py` — never drop it straight into the public repo's `www/`
tree just because that's the path already being edited for something else nearby.

**HA → API calls must** use `async_get_clientsession(hass)` and send
`User-Agent: GridLens-HA-Integration/1.0`. A raw `aiohttp.ClientSession()` gets 403 from
Cloudflare's bot protection.

**What leaves the house:** email, HA installation UUID, state, plan ID, network slug. Never
energy usage. Any change here updates `PRIVACY_DATA_INVENTORY.md` **and** `docs/privacy.html`
in the same change.

---

## 12a. Setup (the config flow)

**What it does.** Gets a new install to its first plan comparison in as few answers as
possible, and pushes everything with a sane default into the options flow instead.

**Screens, in order** (`config_flow.py`, `GridLensConfigFlow`):

| Step | Asks | Shown when |
|---|---|---|
| `user` | State, email | Always |
| `distributor` | Network | Only if >1 network in that state has plan data |
| `sensors` | Grid import (required); solar, export, grid power, import/export price (optional) | Always — pre-filled from HA's Energy dashboard |
| `battery` | Has battery, capacity, max charge/discharge | Always; checkbox pre-ticked if the Energy dashboard has a battery source |
| `devices` | Which Energy-dashboard appliances are deferrable | Only if the Energy dashboard lists device_consumption entries |
| `device_power` | Max power + optional control entity, per device | Only if a device was selected |
| `current_plan` | Current plan, demand tariff, VPP program | Always — then registers with the API |

A minimal install (no battery, no dashboard devices) is **four screens**. The most complex
is seven.

**Coverage gate.** `_load_coverage()` runs on the first submit: one `/plans/list` call per
candidate network in the chosen state, concurrently. It decides three things at once —
whether to abort (`state_not_supported`, no plan data anywhere in that state), whether to
skip the distributor screen (exactly one covered network), and what the final step's plan
dropdown contains. Because the plan list is prefetched here, `current_plan` does no plan
I/O and its dropdown can never be empty. **Before 2026-08-21 there was no gate**: a user
outside NSW/Ausgrid filled in every screen and hit a required dropdown with zero options,
no error and no way forward.

**What setup deliberately does *not* ask** — all of it lives in the options flow
(`GridLensOptionsFlow`; deferrable-load detail in the per-load wizard, §12b, everything else
under **Reconfigure everything**) and all of it has a default that is right for most
installs:

- Controlled Load 1/2 (defaults false) — a DNSP/meter fact most people can't answer offhand,
  and it only gates a dropdown on the advanced load steps.
- Inverter brand/transport — auto-detected via `detect_inverter_brand()` when a battery is
  declared, otherwise left unset. Battery control is a separately-entitled add-on that ships
  default-off (§4), so the honest time to ask is when it's switched on.
- Battery round-trip efficiency, min SOC, max SOC (`_BATTERY_ADVANCED_DEFAULTS` = 95%/10%/90%,
  written explicitly into the entry because the optimiser and guardrails read those keys).
- Per-device: climate on-mode, SOC sensor, controlled-load register, in-aggregate flag, and
  the whole modulating-control set (setpoint, unit, phases, voltage, min current, plug
  sensor) — §6a. Stored as aligned blank lists so downstream `zip`s stay index-safe.
- Declared and estimated loads (§5) — both advanced. All three load kinds are now set up
  in the per-load wizard, §12b.
- API URL — now on the options flow's **API key & connection** step, where self-hosting
  belongs.

**One entry per install.** `single_config_entry` in `manifest.json` — a second entry means a
second coordinator against the same inverter, which is a real hazard once a battery is
declared. A second Add Integration now aborts on `single_instance_allowed`. This also rules
out a genuine multi-state install; nobody has asked for one, and the safety case wins until
somebody does.

**Upgrade pitch.** Setup no longer ends on a blocking `async_external_step` redirect to
gridlens.au/subscribe (which also silently did nothing on installs with no external/internal
URL). `async_step_finalize` creates a persistent notification (`{DOMAIN}_upgrade`) instead.
**Note:** the `/api/grid_lens/subscribe_callback` view and its `pending_subscriptions` dict
in `__init__.py` are now unreferenced by the config flow.

**Reinstall (409) — solved locally.** `/register` is keyed on HA installation UUID, so
removing and re-adding the integration 409s. The integration mirrors its credentials into a
**global** `Store` (`grid_lens_credentials` — deliberately *not* entry-id-suffixed, so the
config flow can read it before any entry exists), written by `async_save_credentials()` on
every successful setup and backfilled on every `async_setup_entry` so installs predating the
feature are covered from their next restart. On 409 the flow calls
`_async_recover_api_key()`, revalidates the mirrored key against `/plans/meta`, and
continues silently — no re-entry, no support ticket.

A purely local fix suffices because **a 409 can only occur when `.storage` survived**: HA
keeps the installation UUID in `.storage/core.uuid`, so wiping `.storage` regenerates it and
`/register` simply returns 200. Same UUID ⟹ same `.storage` ⟹ the mirror is still there. No
`async_remove_entry` is defined, so nothing deletes it on removal.

The pitch in `async_step_finalize` is **tier-aware**: it is shown only to free accounts.
A fresh `/register` always mints a free key so the pitch is right there, but a recovered key
is frequently already paid, and telling a subscriber their "free account is locked to that
one plan" reads as *"you have no API key"* while every paid feature keeps working. The tier
comes from the `/plans/meta` response already being made to validate the recovered key, so
it costs no extra request. `manual_key` never showed this notification, which is why the
problem only appeared once recovery started routing through `finalize`.

`manual_key` remains as the fallback for the residual cases (mirror deleted by hand, key
revoked server-side, partially-restored backup) and still explains that only a hash is
stored and points at `support@gridlens.au`. Recovery is fail-safe: any unexpected condition
returns `None` and falls back to asking, because writing a stale key would produce an
install that looks configured and then 401s on every refresh.

**A user who lost their key still cannot self-serve, and support cannot serve them with
tooling.** Two things are missing, both deliberately left for a product decision:

- **No email infrastructure exists in the API at all** (no smtp/sendgrid/mailgun anywhere in
  `gridlens-api/app/`), so there is no "email me my key" path to build against.
- **No admin key-reissue endpoint exists** — every `/admin/*` route is plans/VPP only.
  Honouring the promise the config flow and `docs/docs.html` now both make ("email us for a
  replacement") currently means **hand-editing the `api_keys` table in MySQL**. Fine at
  current scale, but it is manual, undocumented as a runbook, and will not survive volume.
- The obvious no-email alternative — let a matching `ha_installation_id` + email rotate the
  key — is **not** a safe default: anyone knowing both could hijack a *paid* key. That's a
  security trade-off for the owner to make, not an implementation detail.

Raised with the user 2026-08-21; see `docs/GRIDLENS_CHECKLIST.md` for that day's entry.

**Gotchas.**
- **`translations/en.json` is what HA actually loads for a custom component — never
  `strings.json`.** A label present only in `strings.json` renders as its raw key
  (`gridlens_email`) in the UI. They drifted and did exactly that on setup's first screen;
  `sync-to-ha.sh` now regenerates `en.json` from `strings.json` on every sync.
- `_validate_energy_sensors()` covers import, solar **and** export. Only import used to be
  checked, so a watts sensor in the solar or export slot was accepted and quietly mispriced
  every comparison.
- `control/manager.py`'s `_DEFAULT_BRAND` is still `"sigenergy"` — a hardcoded fallback that
  predates this work and is contrary to §0's generic-design rule. Not changed here (live
  installs may lean on it); see `docs/GRIDLENS_CHECKLIST.md` 2026-08-21.

**Tests.** `tests/test_config_flow.py` — 22 offline tests driving the flow end to end with
stubbed HA + voluptuous (neither importable in this container).

---

## 12b. Deferrable-load wizard (the options flow)

**What it does.** Configures deferrable loads one load at a time, asking only what that
load's kind and control style actually use. Reached from **Settings → Devices & Services →
Grid Lens → Configure → Deferrable loads**, or as part of **Reconfigure everything**.

**Why it was rebuilt (2026-08-30).** The previous options flow put every field for every
load on two enormous forms. `device_power` rendered **14 fields per selected device** —
max kW, control entity, climate on-mode, SOC sensor, SOC ceiling, SOC capacity, setpoint,
setpoint unit, phases, voltage, min current, plug sensor, CL register, in-aggregate — for a
dishwasher as readily as for a modulating EV charger. Four loads made a 56-field screen, and
`translations/en.json` carried **140 pre-baked labels** (ten slots × 14) each prefixed with
`{device_N_name} —` because there was no other way to say which device a field belonged to.
`declared_loads` and `estimated_loads` then drew a fixed 2 and 3 slots whether used or not.
A forecast-only pool pump now answers **three** questions.

**Screens** (`config_flow.py`, `GridLensOptionsFlow`):

| Step | Asks | Shown when |
|---|---|---|
| `loads` | Hub — pick a load to edit, add one, or save | Always |
| `load_kind` | Pick it from my devices / it isn't in HA at all | Adding a load |
| `load_add_appliance` | **Which appliance** — one pick, a list of *devices* | Adding a load |
| `load_review` | Confirm what was discovered; max kW (pre-seeded); any slot discovery refused to guess | Adding a load |
| `load_add_monitored` / `load_add_estimated` | Which Energy-dashboard appliance / blank estimated load | **No longer routed to** — superseded by `load_add_appliance`; the step handlers still exist but nothing reaches them |
| `load_detail_monitored` | Max kW, control style, has-own-battery, [on CL] | Editing a metered load |
| `load_detail_declared` | Name, daily kWh, max kW, hours, [on CL] | Editing a declared load |
| `load_detail_estimated` | Name, control entity, est. kW, auto-refine | Editing an estimated load |
| `load_ev_brand` | Charger brand (optional) — detects & pre-fills the next two screens' fields when a match is found on this HA instance | Control style is modulating |
| `load_control` | Control entity (+ climate on-mode for on/off) | Control style is on/off or modulating — **required** for on/off, **optional** for modulating (a setpoint-only charger needs no switch) |
| `load_modulating` | Setpoint, unit, phases, voltage, min current, plug sensor, start/stop button pair | Control style is modulating |
| `load_soc` | SOC sensor, charge ceiling, capacity | "Has its own battery" ticked |
| `load_cl` | CL register, already-in-aggregate | "On a Controlled Load circuit" ticked |
| `load_power` | Whole-house load power sensor | Offered when an estimated load exists |

**Adding a load is device-first (2026-11-13).** `load_discovery.py` takes **one** pick — an
HA *device* — and reads every entity the load needs off it: the energy counter
(`device_class: energy` + a cumulative `state_class`), the live power sensor
(`power` + `measurement`), the control entity (`climate.*` preferred over `switch.*`, both
filtered to `entity_category is None`), a `number.*` A/W/kW setpoint, and a
`device_class: battery` sensor. `max_kw` is seeded from the power sensor's own recorder
`max` statistic rather than typed. Nothing is name-matched.

*Why.* The old path asked for each entity in turn from pickers listing every entity in the
house, and those pickers show **friendly names** — so an entity renamed "Julian's Aircon
switch" is indistinguishable from the real thing. On 2026-11-12 that entity turned out to be
the kitchen dishwasher's TP-Link plug: a deferrable load was metering the dishwasher's power
and would have switched the dishwasher on and off to chase cheap solar, while its energy
counter pointed at an air conditioner on the other side of the house. Control had not been
enabled yet, so nothing was actuated. Picking a *device* makes that unrepresentable, and
`load_review` prints the device name and every resolved entity id so a mismatch is visible
before it is committed.

*What discovery refuses to do.* It never guesses on a **multi-circuit device** (≥4 energy
counters — an inverter, a plant, a whole-house meter): the Sigenergy plant's 14 circuits
would otherwise have handed a hot-water load `switch.…_plant_remote_ems`,
`number.…_plant_max_charging_limit` and `sensor.…_plant_battery_soc` — the battery's EMS
switch, its charge-power limit and its state of charge. There, control/setpoint/SOC are left
for the user, with "nothing — plan around it only" a first-class answer. **Wrapper entities**
(anything whose state carries a list of other entity ids — HA groups, `climate_scheduler`'s
schedule switches) are excluded outright, since actuating one means fighting whatever it is
itself actuating. Measured on this rig, the picker went from 35 rows (price feeds, PV
strings, a Garmin account) to 17 real appliances.

**Three load kinds, one namespace.** `monitored` (has an energy sensor), `estimated`
(controllable but unmetered — `LoadEstimator` infers its draw), `declared` (neither; an
estimated daily kWh the optimiser plans around but never actuates). **The kind is no longer
asked** — it is derived from what the appliance exposes (counter → monitored, controllable
without a counter → estimated, neither → declared), and re-derived if answering an
unresolved meter question turns one into another. Declared and estimated loads share a name
namespace and a duplicate is rejected **at the point of entry** rather than by a cross-step
check several screens later.

**Estimated loads no longer appear twice in the hub.** `_ensure_load_estimators` splices each
estimated load's synthetic consumption sensor into `CONF_DEFERRABLE_LOAD_SENSORS` and
persists it, so `read_loads()` saw every estimated load twice — once off the sensor spine,
once off `CONF_DEFERRABLE_LOAD_EST_NAMES`. The hub listed **ten loads for eight**, with Grid
Lens's own sensors presented as appliances ("Grid Lens - NSW Daikin AC Estimated
Consumption — metered, on/off, 1.8 kW") next to the real rows they shadow. Those rows are now
flagged `shadow` and hidden from the hub, **not dropped**: they sit in the middle of the
sensor spine and every per-load entity's unique_id is keyed by position, so removing them
would renumber later loads and re-point their entities. `write_loads()` ignores the flag, so
a saved entry is byte-identical to what was read.

**Storage is unchanged.** `deferrable_loads.py` is the seam: `read_loads()` turns the 22
parallel arrays into one dict per load, `write_loads()` turns them back index-aligned and
equal-length. Nothing downstream (`plan_calculator.py`, `__init__.py`,
`control/load_control_manager.py`, `sensor.py`, `number.py` — ~280 references) sees a
difference, and no config-entry migration is needed. `control_style()` derives
forecast-only / on-off / modulating from *which entities are set* rather than storing a new
field, so entries written before the wizard classify correctly with no migration.

**Things it fixes as a side effect:**

- **Changing a load's control style now clears the fields the old style owned**
  (`apply_control_style`). Previously, switching a modulating charger back to plain on/off
  left its setpoint entity in the config, and `LoadControlManager` kept treating it as
  modulating.
- **An estimated load can no longer be saved half-configured.** Both name and control entity
  are required; the old fixed-slot form let a name-without-control slot save silently inert,
  which cost a real misconfiguration (Daikin AC, 2026-08-06).
- **The 2-declared / 3-estimated slot caps are gone.** They were only ever a rendering
  artifact of the fixed-slot forms — every consumer iterates whatever length it is handed.
- **`Configure` no longer means walking the whole wizard.** The menu gained a direct
  **Deferrable loads** entry; editing one appliance no longer means re-answering energy
  sensors, battery specs and the plan picker. That path saves by merging over the entry's own
  data, so untouched settings survive.
- **Controlled-Load flags are seeded from the entry** in `GridLensOptionsFlow.__init__`
  rather than defaulting to `False`. The direct path never runs `async_step_controlled_load`,
  and `False` there would have silently hidden every CL question from a household that has a
  CL register.
- **A modulating load no longer has to be given a control entity** (2026-09-10). The
  `load_control` step made `switch` `vol.Required` for every controllable load, so a
  setpoint-only charger (the common OCPP / Fronius Wattpilot shape — writing 0 A stops
  delivery) could not finish the wizard without binding some unrelated switch, even though
  `ModulatingLoadController` has always defaulted `switch_entity_id=""` and joined on the
  setpoint id. It is now `vol.Optional` when `load_modulating` is queued, and the
  climate-only "on mode" field is dropped for that case.

**Known gaps.** The hub is a select-and-submit list, not one-click-per-load — HA menus
require a static `async_step_*` per option, and a dynamic load list can't provide that. CL
registers are still not filtered by the device types the network confirms for that register
(`NetworkIR.controlled_load_eligible_devices`); no live eligible-device lookup is wired into
the flow yet.

**Files:** `deferrable_loads.py` (new — the accessor seam), `config_flow.py`
(`GridLensOptionsFlow`, the `loads`/`load_*` steps), `strings.json` +
`translations/en.json`.

**Tests.** `tests/test_deferrable_wizard.py` — 21 offline tests: array round-tripping and
index alignment, per-kind field sets, step chaining, style downgrades clearing stale fields,
duplicate/half-configured rejection, the menu save path, and a pre-wizard entry with short
arrays reading back on defaults.

---

## 13. Coverage

**NSW — Ausgrid** (172 plans). **NSW — Endeavour Energy** started 2026-09-18, its onboardable
candidate pool now exhausted as of 2026-09-19 (51 plans onboarded, including 5 resolved via
retailer fact-sheet research — CovaU/Diamond cap-period and day-coverage-gap fixes; remainder
needs a curated market-linked model, same as Ausgrid's own equivalent gap — see
`gridlens-api/docs/OPEN_ITEMS.md` "Endeavour Energy" for the live breakdown). **QLD — Energex**
onboarded 2026-09-19 (124 plans — 111 standard + 13 market-linked, the latter wired
2026-09-20 to the real AEMO QLD1 spot price via the existing `spot_pricing` model, same
mechanism §"Spot pricing for market-linked alternatives" above; adder unverified for Energex,
see `gridlens-api/docs/OPEN_ITEMS.md`). **QLD — Ergon** and NSW's third DNSP (Essential Energy) not
yet started. Expansion order and rationale
(real 2025 CER/CEC installed-base data, not a guess): finish NSW (Endeavour → Essential) → QLD
(Energex → Ergon) → VIC (blocked on a separate Victorian Energy Compare data pipeline — CDR
PRD doesn't cover VIC) → SA/ACT → WA (lowest priority — non-NEM WEM market, Synergy
near-monopoly retailer). VPP bolt-on programs and Controlled Load are designed and schema-live
in production, with real-data population partway through — see `VPP_CONTROLLED_LOAD_HANDOFF.md`
before touching.

---

## 14. File map

```
custom_components/grid_lens/
├── __init__.py              entry setup, _CARD_VERSION, _build_seed_views (dashboard seed)
├── const.py                 CONF_* keys, parse_hours_spec
├── config_flow.py           setup flow — §12a; options flow + per-load wizard — §12b
├── deferrable_loads.py      one-dict-per-load view over the parallel arrays the rest of
│                            the code reads; the seam the wizard edits through — §12b
├── ev_charger_vendors.py    per-brand EV-charger entity patterns for the optional
│                            load_ev_brand wizard step — §6a
├── plan_calculator.py       plan cost engine
├── daily_archive.py         durable per-day PV/import/export kWh totals (HA Store),
│                            survives recorder purges/renames — feeds shade_correction.py's
│                            climatology
├── subhourly_energy_archive.py  durable per-day, per-30-minute-slot RAW import/export
│                            kWh (HA Store), captured while 5-minute recorder data is
│                            fresh, plan-agnostic — see "survives recorder purges" above
├── cap_periods.py           capped-tier bucketing / pooled-allowance sizing / period start —
│                            shared by plan_calculator.py (the bill) and advisory/today_cash.py
│                            (the price chart's bars), which must not disagree
├── retailer_plans.py        plan fetch/cache from the API; plan_version_at() (the version
│                            in force at an instant) and build_rate_card() (the rate-card
│                            popup's payload — §6d)
├── bill_model.py            paper-bill energy reconstruction — §1h. Pure stdlib, no HA
│                            imports: schema + arithmetic self-check, load archetypes,
│                            solar geometry, calibration, CL-placement scenarios
├── bill_source.py           feeds bill_model into PlanCalculator through the
│                            _get_usage_data seam — BillUsageSource, SyntheticEntry,
│                            BillGates (which plans a bill may not price, and why),
│                            plan_data_drift (our rates vs what the bill was actually
│                            charged — the only external check on plan data) — §1h
├── battery_optimizer.py     the LP/MILP
├── sensor.py                comparison sensors + deferrable_loads attribute
├── plan_sensors.py          per-plan metric sensors
├── switch.py                battery control + per-device control & greedy switches
├── select.py                Force On/Off/Auto override
├── number.py                Today Boost, Minimum Export Price, charge-target percent — §9a,
│                            Daily Target master/per-device percent — §9b
├── datetime.py              charge-target deadline entity — §9a
├── services.py/.yaml        set/clear schedule, calculate_period, set/clear charge_target,
│                            set/clear daily_target — §9b
├── schedule_grid.py         7x48 grid helpers (slot_allowed, week_from_hours)
├── deferrable_schedules.py  schedule Store
├── run_mode.py              run mode / daily run-hours pure logic (§8)
├── run_mode_store.py        its Store (select/number entities write, coordinator/control read)
├── deferrable_overrides.py  boost Store
├── charge_target.py         ad-hoc charge-target pure maths (slot rounding, reach/expiry) — §9a
├── charge_target_store.py   ad-hoc charge-target Store — §9a
├── soc_min.py               long-term minimum SOC pure storage shape — §9e
├── soc_min_store.py         its Store (number entities write, coordinator reads) — §9e
├── daily_target_rules.py    Daily Target pure carry-over logic — §9b
├── daily_targets.py         Daily Target Store (master + per-device) — §9b
├── load_estimation.py       LoadEstimator + EstimateStore — synthetic energy sensor for an
│                            unmonitored controllable load (aircon w/ no feedback), §5
├── load_estimate_math.py    pure sample-accept/EMA/integration logic behind LoadEstimator
├── entity_lookup.py         device name / power sensor auto-discovery
├── load_discovery.py        device-first discovery of a deferrable load's entities:
│                            one appliance pick -> meter, power, control, setpoint,
│                            SOC + a recorder-seeded max kW — §12b
├── advisory/                forecast → LP → dispatch plan + sensors
├── control/                 executor, battery + load control managers, controllers
│   └── modulating_controller.py  type-2 EV-charger current setpoint control, §6a
├── inverters/               HAL: base.py contract, sigenergy_mqtt.py driver
├── tests/                   offline suites (no HA/scipy needed — `python3 tests/<f>.py`)
└── www/cards/               all Lovelace cards + grid-lens-chart-common.js
```

**Tests.** Every suite runs offline with stubbed HA: `python3 tests/test_*.py`. Run them all
before shipping — they're the only automated safety net in this repo. Card tests live in the
same folder as `.mjs` files and run the same way, with `node` instead of `python3`
(`node tests/test_flex_row_sizing.mjs`) — stubbed DOM, no npm install, no test runner.
