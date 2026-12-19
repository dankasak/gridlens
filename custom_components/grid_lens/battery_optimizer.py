"""Battery optimization for electricity plan comparison.

Uses linear programming (PuLP/CBC) to find the globally-optimal charge/discharge
schedule for each tariff plan.  Falls back to a greedy heuristic when PuLP is
not yet installed (first boot after adding the requirement).

LP formulation (per hour t):
  Variables : P_imp[t], P_exp[t], P_cha[t], P_dis[t], E_bat[t], def_i[t]  (all ≥ 0)
  Objective : minimise Σ rate_imp[t]·P_imp[t] − Σ rate_exp[t]·P_exp[t]
              (def_i has no direct cost — priced implicitly via imp/exp)
  Constraints:
    Energy balance : P_imp[t] + P_dis[t] − P_exp[t] − P_cha[t] − Σ_i def_i[t] = load[t] − solar[t]
    SOC update     : E_bat[t] = E_bat[t-1] + η·P_cha[t] − P_dis[t]/η
    SOC bounds     : E_min ≤ E_bat[t] ≤ E_max
    Power limits   : P_cha[t] ≤ max_charge,  P_dis[t] ≤ max_discharge
    Terminal SOC   : E_bat[T-1] ≥ E0  (battery must end no emptier than it started,
                     otherwise the initial charge is free energy that suppresses
                     grid import and hides differences between plans)
    Availability   : def_i[t] = 0 outside the device's allowed hours (hour_mask)
    Daily totals   : Σ_{t in day d} def_i[t] = daily_kwh_i  (per device per day,
                     capped at what the availability window can physically deliver)
    EV/device SOC  : for a device with a live current SOC reading + a positive
                     capacity (soc_initial_percent / soc_capacity_kwh), day 0 gets its
                     own state variable ev_soc_i[t] instead of the flat daily-total
                     equality above: ev_soc_i[t] = ev_soc_i[t-1] + η_ev·def_i[t],
                     bounded above by a configured ceiling (soc_max_percent × capacity —
                     e.g. an EV charged to 90%). A floor row still requires charging at
                     least min(daily_kwh, deliverable, headroom-to-ceiling) that day, so
                     the device still gets its usual energy UNLESS it's already close
                     enough to the ceiling that the full amount would overshoot it — in
                     which case the shortfall is freed for other deferrable loads or
                     export. Scoped to day 0 only by default (see ev_soc_idx in
                     _lp_scipy for why: this model has no driving/discharge forecast,
                     so a RECURRING multi-day ceiling constraint would go infeasible
                     once a day starts already full); day 1+ stays on the flat
                     mechanism above, unchanged — UNLESS an ad-hoc, one-off dated
                     charge target is active for the device (grid_lens.set_charge_target,
                     e.g. "100% by 7am Saturday" before a trip), which extends both the
                     tracking window and the floor's own deadline out to the target's
                     slot, even into day 1+. A one-off dated floor carries none of the
                     recurring case's infeasibility risk — it is a single bounded
                     constraint that stops applying once its slot passes. WHICH slot(s)
                     before the floor actually get charged (as opposed to just how much
                     by when) is a tie-break, not this constraint's job — see
                     "charge_timing_preference" in the objective below.
    Capped rates   : for hours inside a capped-rate window w (e.g. GloBird ZEROHERO's
                     50 kWh/day free import window), P_imp[t] splits into a free
                     tranche and an over-cap tranche: P_imp[t] = free_w[t] + over_w[t],
                     priced at the window's normal rate and rate_after_cap respectively,
                     with Σ_{t in w, day d} free_w[t] ≤ daily_cap_kwh_w. Symmetric for
                     P_exp (e.g. a capped Super Export credit reverting to a lower FiT).
                     Because the free tranche is always the cheaper choice (0 < rate_after_cap
                     for import; the capped export credit > its reverting rate), a plain LP
                     fills it first with no extra ordering constraint needed — the standard
                     convex block-tariff trick. Off (zero extra variables) unless the plan
                     actually has a capped rate.

Including def_i in the energy balance lets the LP correctly price deferrable load
scheduling: during solar surplus, def_i reduces P_exp (opportunity cost = rate_exp);
outside solar hours, def_i increases P_imp (cost = rate_imp).  The LP therefore
prefers running deferrable loads from solar when rate_exp < rate_imp.

η is the one-way efficiency (sqrt of round-trip).  Charging 1 kWh stores η kWh;
delivering 1 kWh discharges 1/η kWh from the battery.
"""
from __future__ import annotations

import logging
import math
from typing import Dict, List

_LOGGER = logging.getLogger(__name__)

# Default $/kWh cost of ending a min-SOC device's rolling window short of its
# minimum (soc_min.py) when the device dict doesn't carry soc_min_value.
_SOC_MIN_DEFAULT_VALUE = 0.50

# Charge-timing tie-break for SOC-tracked devices (ev_soc_idx below) — mirrors
# charge_timing_preference.py's own constants/magnitude (that module is the
# single source of truth for the Store/select.py side; this file stays
# self-contained with no local-package imports, same reasoning ev_soc_idx's
# own charge_target_percent/charge_target_slot fields are consumed as plain
# dev-dict values rather than importing charge_target.py). Keep these two
# files' string values and TIE_BREAK_MAGNITUDE in sync if either changes.
_PREFER_EARLY = "prefer_early"
_NO_PREFERENCE = "no_preference"
# Anything else (including the default "prefer_just_in_time") ranks the same
# way: latest-before-the-floor slot cheapest.
_CHARGE_TIMING_TIE_BREAK_MAGNITUDE = 0.0003

# $/kWh charged on LP-bonus energy drawn on any day AFTER today, or in a dark slot today
# (see the bonus timing block in optimize_hourly_schedule). Sized to beat soc_reward
# (0.0003 per SLOT held — so it doubles per hour at 30-min resolution) over a full
# morning-to-afternoon refill: 0.006 covers ~20 slots (10 h at 30 min) of the house
# battery being held lower, so "drain it into the car now, refill from $0 spill later"
# wins. Still below the 1c bonus_value, so later-day bonus is still worth taking.
_BONUS_LATER_DAY_PENALTY = 0.006


def _solar_first_slot_order(
    prefer_early: bool, slots: List[int], surplus_kwh: Dict[int, float], demand_kwh: float,
) -> List[int]:
    """``slots`` reordered most-preferred first, for a charge-timing tie-break.

    Solar coverage is the PRIMARY key and the clock is only the tie-break
    within it: a slot whose own forecast solar surplus (``solar - load``, i.e.
    before the battery or the grid contributes anything) can run the device at
    its full rating is preferred over any slot that cannot, whatever the user's
    timing preference. Within each of those two groups, ``prefer_early`` decides
    which end fills first exactly as before — earliest-first when true,
    latest-first when false.

    ``prefer_early`` is a bool, not a preference string, deliberately: the two
    callers map the SAME ``charge_timing_preference`` values to a direction by
    different (both correct) rules, because '' means different things to them.
    In the LP objective '' cannot occur for a real device (coordinator.py always
    resolves one) and is treated as the ``prefer_just_in_time`` default, i.e.
    late; in the consolidation pass '' means "device has no timing-preference
    concept at all" (a pool pump, or plan_calculator.py's comparison path) and
    must stay earliest-first. Folding a string test in here would silently pick
    one of those for both. Each caller keeps its own existing rule.

    Why solar outranks the clock (2026-11-12, third occurrence — see
    GRIDLENS_CHECKLIST.md, and 2026-11-05/06 for the first two). ``def_i`` has no
    direct objective cost and a battery discharge offsets grid import regardless
    of which load consumes it, so "battery → deferrable load now" and "battery →
    house load, deferrable load waits for solar" are an EXACT cost-tie whenever
    the plan's forecast says the battery refills and spills later anyway. The
    clock-only tie-break then resolved that tie toward running a flexible load
    off stored charge before dawn: on 2026-11-12 the EV was planned to take
    2.949 kWh in the 08:00 slot with only 1.08 kWh of solar surplus in it,
    draining the house battery 18.2% → 10% on an overcast morning. Verified live
    the same morning that the two arrangements price identically (net_cost
    -11.6229 vs -11.6230, a $0.0001 spread that is the tie-break magnitude
    itself), so this is a tie-break robustness defect, not mispricing.

    The tie is cost-neutral ONLY while the forecast holds and the battery really
    delivers. When either fails — cloud, a hardware backup-SOC floor above the
    modelled one, cold derating, battery control switched off — the household
    pays for both loads and the next replan re-offers the same headroom, so it
    never self-corrects. Preferring the slot that can pay for itself out of
    that slot's own sunlight is strictly the safer side of a tie and costs
    nothing when the forecast is right.

    Slots that solar cannot cover are ordered by DESCENDING surplus (most
    sunlight first) rather than by the clock, so a thoroughly overcast day —
    where no slot clears the device's full rating and the groups would otherwise
    collapse to one — still shifts flexible load toward whatever sun there is
    instead of silently reverting to earliest-first.

    This preserves what "Prefer early" means to a user who set it deliberately:
    the earliest slot the sun can actually run the device in, not the earliest
    slot on the clock. Caller-supplied magnitude is unchanged
    (``_CHARGE_TIMING_TIE_BREAK_MAGNITUDE``, spread across the returned order),
    so this can still only ever resolve a genuine tie — never outweigh a real
    price difference between slots, which is what keeps a genuinely cheaper dark
    hour (a free/negative import window, or an expensive-import evening where
    the battery really is the right source) winning on its own merits.

    ``demand_kwh`` is the device's rated draw for one slot (``max_kw * dt``) —
    the "can this slot's sun run it flat out" bar. ``surplus_kwh`` need only
    carry the slots passed in.
    """
    ordered = sorted(slots, reverse=not prefer_early)
    covered, uncovered = [], []
    for t in ordered:
        if demand_kwh > 0.0 and surplus_kwh.get(t, 0.0) + 1e-9 >= demand_kwh:
            covered.append(t)
        else:
            uncovered.append(t)
    # Stable sort: equal-surplus slots keep the clock order applied above.
    uncovered.sort(key=lambda t: -surplus_kwh.get(t, 0.0))
    return covered + uncovered


def _import_bound(load, solar, deferrable_loads, dt, max_charge_kw, max_discharge_kw):
    """Safe per-slot upper bound on grid import, in kWh.

    The energy-balance row is an EQUALITY, so this bound must never bind on import
    the house genuinely needs — if it does, the model is not merely suboptimal, it is
    INFEASIBLE, and the whole solve is thrown away.

    Until 2026-08-21 this was ``(max_charge + max_discharge) * 2 * dt`` — derived
    purely from the battery's power rating, with no reference to how much power the
    house actually draws. A 5 kW/5 kW battery therefore capped grid import at 20 kWh
    per hour, so any hour needing more than that (plus what the battery could
    discharge) made every plan unsolvable: scipy returned "infeasible", HiGHS and
    PuLP were tried and failed too, and the greedy fallback — which models no
    deferrable loads at all — silently produced the answer. Three-phase supplies, an
    EV charger running alongside an oven, or simply a miscalibrated energy sensor all
    trip it.

    Sized instead from the demand actually being served: worst net load anywhere in
    the horizon, plus every deferrable device at full rated draw, plus charging the
    battery flat out, plus 50% headroom. The old battery-derived value is kept as a
    floor so a tiny-load horizon still gets a sane big-M.

    Deliberately finite rather than infinite: it doubles as the big-M for the
    conditional-credit indicator rows, and an unbounded import would let a plan whose
    export rate exceeds its import rate in some hour farm unbounded arbitrage.
    """
    peak_net = 0.0
    for t in range(len(load)):
        net = load[t] - (solar[t] if t < len(solar) else 0.0)
        if net > peak_net:
            peak_net = net
    deferrable_kwh = sum(
        float(d.get('max_kw', 0.0) or 0.0) * dt for d in (deferrable_loads or [])
    )
    battery_floor = (max_charge_kw + max_discharge_kw) * 2.0 * dt
    demand_based = (peak_net + deferrable_kwh + max_charge_kw * dt) * 1.5
    return max(battery_floor, demand_based)


def _floor_reach_ramp(E0, fslot, solar, load, dt, eta, max_charge_kw, ceiling,
                      no_grid_charge, grid_charge_cap_kwh) -> List[float]:
    """Highest SOC (kWh) the battery could possibly hold at the end of each of the
    first ``fslot`` slots, charging as hard as that slot's own energy allows.

    Used to CLAMP an ad-hoc export/discharge floor (``set_export_floor``) to something
    physically attainable. A floor the battery is already below cannot be satisfied
    retroactively, and an unreachable ``lb`` on the SOC variable is not a mildly
    awkward constraint — it is a deterministic INFEASIBLE that discards the entire
    model (see the caller in ``_lp_scipy`` for the incident this comes from).

    Each slot's charge energy is its own solar surplus plus whatever grid import is
    allowed to fund battery charge on top of house load, capped by the charge rating:
      * ``no_grid_charge`` → solar surplus only;
      * an active ``grid_charge_cap_kwh[t]`` (the pre-solar hedge, see
        planner._grid_charge_hedge_cap) → surplus + that slot's allowance;
      * otherwise unrestricted grid import, so the charge rating is the only limit.

    OPTIMISTIC by design in one respect: it assumes deferrable loads cede the slot's
    energy to the battery, which they need not. It therefore narrows the infeasible
    window rather than closing it for certain — ``optimize_hourly_schedule``'s
    floor-relaxation retry is the backstop for the remainder.
    """
    out: List[float] = []
    reach = E0
    for t in range(fslot):
        if no_grid_charge:
            grid_allow = 0.0
        elif grid_charge_cap_kwh is not None and t < len(grid_charge_cap_kwh):
            grid_allow = max(0.0, float(grid_charge_cap_kwh[t]))
        else:
            grid_allow = float("inf")
        room = min(max_charge_kw * dt,
                   max(0.0, solar[t] - load[t]) + grid_allow)
        reach = min(ceiling, reach + eta * room)
        out.append(reach)
    return out


def _reprice_slot(row: Dict, delta_kwh: float) -> tuple:
    """Recompute a slot's import/export kWh and $ cost after shifting
    ``delta_kwh`` of deferrable-load energy into (positive) or out of
    (negative) it, holding battery charge/discharge and solar/load fixed.
    Returns ``(new_import_kwh, new_export_kwh, new_cost)`` where
    ``cost = import_cost - export_credit``.
    """
    net = (row['import_kwh'] - row['export_kwh']) + delta_kwh
    new_i = max(0.0, net)
    new_e = max(0.0, -net)
    cost = new_i * row['import_rate'] - new_e * row['export_rate']
    return new_i, new_e, cost


def _slot_marginal_tiers(schedule: List[Dict], dev_idx: int, slots: List[int], cap_kwh: float) -> list:
    """Split each slot's [0, avail_kwh] deferrable capacity into a cheap tier —
    the amount absorbable without inducing any grid import at all, i.e. the
    solar/export headroom already sitting in that slot, priced at its
    opportunity cost (export_rate) — and an expensive tier for any remainder,
    priced at import_rate. This mirrors the LP's own capped-rate tranche
    trick (free tranche + over-cap tranche) at the level of a single slot.

    ``avail_kwh = cap_kwh - bonus_per_device[dev_idx][t]`` — the device's rated
    per-slot capacity, LESS whatever the LP's own bonus solve already committed
    to this slot. The raw solve enforces ``def_i[t] + bon_i[t] <= cap_kwh``
    directly (see ``_lp_scipy``'s "Bonus shares the device's rating with its
    planned draw" constraint); this reshuffle only ever touches ``def_i``, so
    it must respect the SAME joint ceiling or it can silently re-violate a
    constraint the solver itself already enforced (push a device's def+bonus
    total past its rating by packing more def_i into a slot bonus already
    occupies). A device with no bonus solve has ``bonus_per_device[dev_idx]``
    all zero, so this is a no-op there — identical to the pre-bonus behaviour.

    Returns a flat list of ``(unit_cost, slot, tier_capacity)`` so a caller can
    sort by cost and fill greedily — that greedy fill finds the true
    cost-minimising arrangement of a *fixed total* across these slots, so a
    consolidation built from it can only cost the same or less than whatever
    arrangement the LP originally happened to land on.
    """
    tiers = []
    for t in slots:
        row = schedule[t]
        old_def = row['deferrable_per_device'][dev_idx]
        bonus = row.get('bonus_per_device') or []
        avail = max(0.0, cap_kwh - (bonus[dev_idx] if dev_idx < len(bonus) else 0.0))
        # s = the deferrable level at which this slot's net import/export
        # would sit at exactly zero — i.e. how much of [0, avail_kwh] is
        # "free" (comes from otherwise-exported solar) rather than grid.
        s = old_def + row['export_kwh'] - row['import_kwh']
        s = max(0.0, min(avail, s))
        if s > 1e-9:
            tiers.append((row['export_rate'], t, s))
        if avail - s > 1e-9:
            tiers.append((row['import_rate'], t, avail - s))
    return tiers


def _consolidate_device_day(
    schedule: List[Dict], dev_idx: int, slots: List[int], cap_kwh: float,
    preference: str = '',
) -> None:
    """Rearrange device ``dev_idx``'s deferrable energy across ``slots`` (one
    calendar day's eligible slots) into the cheapest possible arrangement of
    the SAME total, only committing if doing so does not increase total cost
    across the touched slots. Ties are expected and are the point: def_i has
    zero direct objective cost, so the LP is often indifferent to how it's
    split across equally-free hours — this picks the least-fragmented of the
    equally-good options, using chronological order as the tie-break so
    equally-cheap capacity fills into one contiguous block rather than a
    scattered one.

    ``preference`` (a charge_timing_preference.py value, or '' — this
    function runs for EVERY deferrable device, not just SOC-tracked ones,
    so '' covers both "no preference set" and "this device has no timing-
    preference concept at all", e.g. a pool pump, or any device on
    plan_calculator.py's plan-comparison path, which never populates the
    field) decides WHICH end of a cost-tied stretch that block lands at,
    but only AFTER solar coverage has had first say — see
    ``_solar_first_slot_order``, which this pass shares with the LP
    objective's own tie-break so the two cannot disagree. '' (unset) and
    "prefer_early" fill the earliest eligible slot *the slot's own forecast
    solar surplus can actually run the device in*; an explicit
    "prefer_just_in_time" (or any other non-empty, unrecognised value —
    matching charge_timing_preference.DEFAULT) fills the latest such slot
    instead. Only "no_preference" keeps the original, byte-identical
    earliest-first fill, because that value means "add no tie-break at all"
    rather than "pick a different end". Unlike the empty-string case, a real
    SOC-tracked device's preference field is never actually empty in
    practice — advisory/coordinator.py always resolves it to a real value,
    defaulting to "prefer_just_in_time" — so '' here only ever means "not
    applicable", never "applicable but unset".

    This function is the reason the LP-objective tie-break above is not
    sufficient on its own: `optimize_hourly_schedule` calls
    `consolidate_deferrable_schedule` (which calls this) AFTER the LP solve,
    to collapse a fragmented raw allocation into one block — and until this
    parameter existed, that post-process always re-sorted cost-tied slots
    earliest-first regardless of the LP's own (correctly tie-broken)
    objective, silently undoing it. Found live 2026-09-28: a "prefer
    just-in-time" EV target still front-loaded, because the LP's raw solve
    (already correctly late-leaning) got re-flattened back to earliest-first
    by this pass a few lines later.
    """
    if not slots:
        return
    total = sum(schedule[t]['deferrable_per_device'][dev_idx] for t in slots)
    if total <= 1e-9:
        return

    tiers = _slot_marginal_tiers(schedule, dev_idx, slots, cap_kwh)
    if preference == _NO_PREFERENCE:
        # "No preference" means add no tie-break at all — keep the original
        # earliest-first fill rather than substituting a different opinion.
        rank_of = {t: idx for idx, t in enumerate(sorted(slots))}
    else:
        # Same solar-coverage-over-clock ordering the LP objective now uses, for
        # the reason this function's docstring already gives for carrying the
        # preference through at all: this pass runs AFTER the solve and would
        # otherwise re-flatten a correctly tie-broken raw solve back to its own
        # hardcoded earliest-first (found live 2026-09-28). A clock-only
        # ordering here would silently undo the solar-first objective nudge the
        # same way. Unit cost stays the PRIMARY key, so the pass's "never
        # increases cost" guarantee is untouched — this only re-breaks ties.
        surplus = {
            t: max(0.0, schedule[t].get('solar_kwh', 0.0) - schedule[t].get('load_kwh', 0.0))
            for t in slots
        }
        # Unchanged direction rule: '' (no preference concept) and
        # "prefer_early" fill earliest-first; an explicit "prefer_just_in_time"
        # (or any other non-empty, unrecognised value) fills latest-first.
        prefer_late = bool(preference) and preference not in (_PREFER_EARLY, _NO_PREFERENCE)
        rank_of = {
            t: idx for idx, t in enumerate(
                _solar_first_slot_order(not prefer_late, sorted(slots), surplus, cap_kwh)
            )
        }
    tiers.sort(key=lambda tup: (tup[0], rank_of[tup[1]]))

    target = {t: 0.0 for t in slots}
    remaining = total
    for unit_cost, t, capacity in tiers:
        if remaining <= 1e-9:
            break
        take = min(capacity, remaining)
        target[t] += take
        remaining -= take

    old_cost = 0.0
    new_cost = 0.0
    changes = {}
    for t in slots:
        row = schedule[t]
        old_def = row['deferrable_per_device'][dev_idx]
        new_def = target[t]
        delta = new_def - old_def
        if abs(delta) < 1e-9:
            continue
        new_i, new_e, cost_t = _reprice_slot(row, delta)
        old_cost += row['import_cost'] - row['export_credit']
        new_cost += cost_t
        changes[t] = (new_def, new_i, new_e)

    if not changes or new_cost > old_cost + 1e-6:
        return  # no-op, or would make the plan more expensive — leave as solved

    for t, (new_def, new_i, new_e) in changes.items():
        row = schedule[t]
        row['deferrable_per_device'][dev_idx] = new_def
        row['deferrable_kwh'] = sum(row['deferrable_per_device'])
        row['import_kwh'] = new_i
        row['export_kwh'] = new_e
        row['import_cost'] = new_i * row['import_rate']
        row['export_credit'] = new_e * row['export_rate']


def _day_groups(
    T: int, slots_per_day: int, slot_day_index: List[int] | None,
) -> list[tuple[int, list[int]]]:
    """Chronologically-ordered (day_key, [absolute slot indices]) groups
    spanning T slots — the single source of truth for "what counts as one
    day" shared by _lp_scipy's daily-total constraint and
    consolidate_deferrable_schedule's post-process, so the two can never
    disagree about where a day boundary falls (that class of two-mechanisms-
    disagreeing bug is exactly what floor_slot's own plumbing between these
    two functions exists to prevent — see this module's 2026-09-18 incident
    note below).

    slot_day_index[t], when supplied (see retailer_plans.slot_calendar_day_index),
    is a real local calendar-date key for slot t — grouping by it means day 0
    is "today, from horizon-start to local midnight", not a rolling
    slots_per_day-sized window from t=0. day_key values are opaque; only their
    count/order/membership matters to callers.

    slot_day_index=None (the default) reproduces the old positional
    t // slots_per_day chunking exactly — every caller that hasn't been
    updated to pass a real day index gets byte-identical behaviour.
    """
    groups: list[tuple[int, list[int]]] = []
    if slot_day_index:
        index: dict[int, int] = {}
        for t in range(T):
            key = slot_day_index[t] if t < len(slot_day_index) else t // slots_per_day
            pos = index.get(key)
            if pos is None:
                index[key] = len(groups)
                groups.append((key, [t]))
            else:
                groups[pos][1].append(t)
    else:
        n_days = math.ceil(T / slots_per_day) if slots_per_day else (1 if T else 0)
        for d in range(n_days):
            t0 = d * slots_per_day
            t1 = min(t0 + slots_per_day, T)
            groups.append((d, list(range(t0, t1))))
    return groups


def _soc_min_drain(daily_kwh_batt, hour_mask, T, slots_per_day, day_groups):
    """Per-slot forecast driving draw (battery-side kWh) for a min-SOC device.

    The device's 14-day average charge energy is, over time, what driving uses, so a
    day's draw is that average. It's spread over the slots the device's painted schedule
    marks unavailable (1 - mask: the car is away), scaled so a FULL day sums to the
    average — today's partial chunk then only gets the away-slots it has left, so
    driving already done (and already in the live SOC reading) isn't counted twice. No
    schedule, or one with no away time: spread evenly over the day."""
    if daily_kwh_batt <= 0 or T <= 0:
        return [0.0] * T
    w = [1.0 - float(hour_mask[t]) for t in range(T)] if hour_mask else [1.0] * T
    full = [slots for _k, slots in day_groups if len(slots) == slots_per_day]
    if full:
        away_per_day = sum(sum(w[t] for t in sl) for sl in full) / len(full)
    else:
        away_per_day = sum(w) * slots_per_day / T
    if away_per_day <= 1e-9:
        w, away_per_day = [1.0] * T, float(slots_per_day)
    return [daily_kwh_batt * w[t] / away_per_day for t in range(T)]


def _day0_target_kwh(
    daily_kwh: float, time_fraction: float, consumed_today_kwh: float | None,
) -> float:
    """Today's per-device energy target for the flat daily-total equality and the
    EV/SOC day-0 floor's no-active-charge-target branch.

    consumed_today_kwh known (advisory/coordinator.py's rolling control path,
    from live statistics since local midnight): the ground-truth remaining
    balance, daily_kwh minus what's already been drawn today, floored at 0 — a
    device that already blew past a same-day-reduced Daily Target gets a
    target of 0 for the rest of today, not a fresh fractional slice of the
    total it already exceeded.

    consumed_today_kwh is None (the default — plan_calculator.py's
    plan-comparison backtest never sets it, same reasoning as
    soc_initial_percent elsewhere in this module; there is no "already drawn
    today" for a hypothetical past period): the legacy time-fraction proration,
    daily_kwh scaled by how much of today's slots remain — byte-identical to
    this function's behaviour before consumed_today_kwh existed.

    See optimize_hourly_schedule's docstring and GRIDLENS_CHECKLIST.md
    2026-09-24.
    """
    if consumed_today_kwh is not None:
        return max(0.0, daily_kwh - consumed_today_kwh)
    return daily_kwh * time_fraction


def consolidate_deferrable_schedule(
    schedule: List[Dict],
    deferrable_loads: List[Dict],
    *,
    dt: float,
    slots_per_day: int,
    protected_hours=None,
    floor_slot: dict[int, int] | None = None,
    slot_day_index: List[int] | None = None,
) -> None:
    """Post-process pass: collapse each deferrable device's fragmented per-slot
    LP allocation into the fewest contiguous blocks per calendar day, without
    ever increasing the plan's total cost.

    Why this exists: def_i has zero direct objective cost in the LP (see the
    module docstring) — only Σ def_i[t] per device per day is constrained — so
    whenever several slots in a day carry equal marginal cost for that
    device's energy (e.g. a whole solar-surplus stretch, or a flat off-peak
    window), the solver is mathematically indifferent to how it splits the
    day's total between them. In practice this produces schedules that flick a
    real EV charger or pool pump on and off across the day — provably no
    cheaper than one continuous block, but with none of the real-world
    wear/inconvenience of that modelled. Found live 2026-07-24: the advisory
    card's per-device on/off timeline showed an EV charger toggling full-power
    on/off/on/off across an afternoon with identical $0 marginal cost either
    way (GRIDLENS_CHECKLIST.md).

    Each SOC-tracked device's own `charge_timing_preference` (see that module,
    and the objective-level tie-break in `_lp_scipy` right after "def_i has
    NO direct cost") decides which END of a cost-tied stretch this pass fills
    first — see `_consolidate_device_day`'s own docstring for the full
    reasoning. This is NOT optional/cosmetic: the LP objective's own tie-break
    only sets which raw slots the solver *initially* picks among ties, and this
    post-process runs AFTER that solve specifically to collapse fragmentation —
    without passing the preference through here too, this pass would silently
    re-flatten an already-correctly-tie-broken raw solve back to its own
    hardcoded default, discarding the objective-level fix entirely (found live
    2026-09-28, see GRIDLENS_CHECKLIST.md).

    This is a mutate-in-place, pure-Python pass over the already-solved
    ``schedule`` (no re-solve, no scipy/numpy dependency — testable without
    the LXC). It re-derives each touched slot's import/export kWh from the
    same energy-balance equation the LP itself uses (holding battery
    charge/discharge and solar/load fixed) and only commits a consolidation
    when the recomputed cost across the touched slots is <= the original —
    ties (the common case) are accepted, anything that would raise the bill
    is rejected outright. Hard guarantee: net_cost from the returned schedule
    can only stay the same or improve, never regress.

    Bonus energy (``bonus_per_device``, see the LP-bonus mechanism in
    ``_lp_scipy``) is never itself moved by this pass — it's priced because it
    happens exactly when the plan's forecast spill occurs, so reshuffling it
    across slots the way def_i's cost-tied slack is reshuffled would defeat
    the whole point. It is only ever treated as capacity already spoken for
    in whichever slot the solver placed it (see ``_slot_marginal_tiers``), so
    this pass can never relocate def_i energy into a slot in a way that would
    push that slot's def+bonus total past the device's rating.

    Demand-window hours, capped-rate hours, and conditional-credit masked
    hours are passed in as ``protected_hours`` and left untouched entirely —
    correctly re-deriving their side constraints (peak-kW, daily free-tranche
    totals, per-hour import ceilings for a credit) is real LP surgery, out of
    scope for this cheap post-process. Those slots keep whatever the solver
    originally produced.

    A real day almost always mixes a cheap/free stretch (solar surplus) with
    an expensive one (overnight import), so slots are never just grouped by
    time — each eligible slot's own marginal cost (via
    ``_slot_marginal_tiers``) decides where energy actually lands; a plain
    "fill the earliest slots" pass would happily shove energy into an
    expensive overnight hour and get correctly rejected for the whole day.

    ``floor_slot`` (device index -> absolute horizon slot, from
    optimize_hourly_schedule's own floor_slot/track_slots — see charge_target.py)
    marks a device's ad-hoc "charge to X% by Y" deadline. This pass must never
    move that device's pre-deadline energy to a slot at or after floor_slot[i]:
    the LP's floor row only constrains Σ def_i[t] for t < floor_slot[i], so it's
    exactly the guarantee this cost-tie-break reshuffle would otherwise silently
    defeat by relocating floor-satisfying energy into a cheaper slot that
    happens to fall after the deadline (found live 2026-09-18: a 75%-by-11:30
    target whose raw solve met the floor got displayed/dispatched as finishing
    at 14:00, all-solar, because consolidation only ever respected calendar-day
    boundaries, not the device's own deadline).
    """
    protected = protected_hours or set()
    T = len(schedule)
    day_groups = _day_groups(T, slots_per_day, slot_day_index)
    for i, dev in enumerate(deferrable_loads):
        if dev.get('fixed'):
            continue  # a must-run schedule is not the LP's to rearrange
        mask = dev.get('hour_mask')
        cap_kwh = dev['max_kw'] * dt
        dev_floor = floor_slot.get(i) if floor_slot else None
        for _key, day_slots in day_groups:
            # Only clip when the deadline actually falls inside this calendar
            # day — a day entirely before it (deadline already passed as of
            # t0) or entirely after it (not yet binding within this day) is
            # left at its normal full-day range. Must check day_slots[0] <
            # dev_floor here (not just filter unconditionally): a day entirely
            # AFTER the deadline has every t >= dev_floor, so an unconditional
            # `t < dev_floor` filter would silently empty it instead of
            # leaving it untouched.
            if dev_floor is not None and day_slots and day_slots[0] < dev_floor <= day_slots[-1]:
                day_slots = [t for t in day_slots if t < dev_floor]
            eligible = [
                t for t in day_slots
                # Only fully-available slots are eligible for consolidation — a
                # fractionally-masked slot (half-hour schedule at hourly LP
                # resolution) has a tighter per-slot cap than cap_kwh, so moving a
                # full slot's energy into it would overfill; leave those as solved.
                if (float(mask[t]) >= 1.0 if mask else True) and t not in protected
                # Battery-discharge slots stay exactly as solved. _reprice_slot holds
                # charge/discharge fixed, so moving def_i OUT of a slot whose discharge
                # was funding it turns that discharge into grid export — a battery
                # sale the LP never chose (it valued below-floor export at $0 and was
                # discharging into the device). The cost check can't see it: moving
                # the energy between two equally-priced export slots is a $0 "tie".
                # Found live 2026-12-08: the LP planned slot 0 as EV charging from
                # solar + 1.3 kWh of battery with zero export; this pass moved the EV
                # draw to 11:30 and the plan dispatched as a forced battery-first
                # discharge into a 3c FiT (below the user's 5c floor), which on
                # Sigenergy also curtailed ~4.5 kW of PV.
                and float(schedule[t].get('discharge_kwh', 0.0) or 0.0) <= 1e-6
            ]
            _consolidate_device_day(
                schedule, i, eligible, cap_kwh,
                preference=dev.get('charge_timing_preference') or '',
            )


class BatteryOptimizer:
    """LP-based battery scheduler with greedy fallback."""

    def __init__(
        self,
        capacity_kwh: float,
        max_charge_rate_kw: float,
        max_discharge_rate_kw: float,
        efficiency_percent: float,
        min_soc_percent: float = 10.0,
        max_soc_percent: float = 90.0,
    ):
        self.capacity_kwh = capacity_kwh
        self.max_charge_rate_kw = max_charge_rate_kw
        self.max_discharge_rate_kw = max_discharge_rate_kw
        # One-way efficiency derived from round-trip efficiency
        self.eta = math.sqrt(efficiency_percent / 100.0)
        self.min_soc_kwh = capacity_kwh * min_soc_percent / 100.0
        self.max_soc_kwh = capacity_kwh * max_soc_percent / 100.0

        _LOGGER.info(
            "BatteryOptimizer: %.1f kWh, charge %.1f kW, discharge %.1f kW, "
            "η %.3f (%.0f%% round-trip), SOC %.0f%%–%.0f%%",
            capacity_kwh, max_charge_rate_kw, max_discharge_rate_kw,
            self.eta, efficiency_percent, min_soc_percent, max_soc_percent,
        )

    # ------------------------------------------------------------------
    # Public API (same signature as the old greedy version)
    # ------------------------------------------------------------------

    def optimize_hourly_schedule(
        self,
        solar_profile: List[float],
        load_profile: List[float],
        import_rates: List[float],
        export_rates: List[float],
        initial_soc_percent: float = 50.0,
        deferrable_loads: List[Dict] = None,
        demand_rate: float = 0.0,
        demand_window_mask: List[int] = None,
        demand_peak_kw_month_to_date: float = 0.0,
        demand_days_remaining: float = 0.0,
        timestep_hours: float = 1.0,
        soc_reward: float = 0.0,
        export_penalty: float = 0.0,
        no_grid_charge: bool = False,
        terminal_soc_value: float = None,
        import_caps: List[Dict] = None,
        export_caps: List[Dict] = None,
        conditional_credits: List[Dict] = None,
        min_export_price: float = 0.0,
        slot_day_index: List[int] = None,
        export_floor_kwh: float = None,
        export_floor_slot: int = None,
        grid_charge_cap_kwh: List[float] = None,
        relax_truncated_day: bool = True,
    ) -> Dict:
        """Return an optimal hourly schedule minimising net energy cost.

        slot_day_index: optional list[int], length T, one real local calendar-
          date key per slot (build with retailer_plans.slot_calendar_day_index,
          from the horizon's actual start datetime) — used to chunk the
          per-device daily-total constraint and the EV/device SOC day-0 window
          (see the module docstring's "Daily totals"/"EV/device SOC" entries)
          by REAL calendar day instead of a rolling slots_per_day-sized window
          counted from t=0. Left None (the default), day chunking falls back
          to the old t // slots_per_day behaviour — a horizon starting mid-day
          then treats "day 0" as "the next 24h from now", which can let a
          same-day-scoped target (e.g. a Daily Target set because today is
          cloudy) get satisfied by TOMORROW's cheaper solar instead, defeating
          the point of scoping it to today. See _day_groups/GRIDLENS_CHECKLIST.md.

        conditional_credits: optional list of day-scoped all-or-nothing bonus
          descriptors, each {'label': str, 'condition': 'max_import_kwh',
          'threshold_kwh': float (a $/kWh-style RATE, kWh per clock-hour —
          scaled by dt internally, not a per-slot cap), 'amount_per_day':
          float, 'hour_mask': list[int] len T} (built by
          retailer_plans.build_conditional_credits).
          Models plans like GloBird ZEROHERO's "$1/day when imports are 0.03
          kWh/hour or less, 6pm-9pm" — a reward earned only if EVERY masked
          hour's import stays at/under threshold_kwh for that calendar day, not
          a continuous price signal like import_caps/export_caps above. Needs
          a MILP binary indicator per (credit, day), so the scipy solve path
          switches from linprog to scipy.optimize.milp whenever this is
          non-empty (see _lp_scipy) — left at the default (None) the model
          behaves exactly as before, still solved as a pure continuous LP.

        deferrable_loads is a list of per-device dicts, each with:
          'daily_kwh': float  — energy the device must consume per day
          'max_kw':    float  — maximum power draw per hour for that device
          'min_kw':    float, optional — lowest power the device can physically be
          given (a modulating EV charger's ~6 A floor); 0/absent = no floor.
          **Reserved for a later semi-continuous constraint and currently IGNORED
          here**: the variable stays continuous on 0..max_kw. Making the feasible
          set {0} ∪ [min_kw, max_kw] needs a MILP binary per device per slot, which
          this model only pays for conditional credits today; the floor is instead
          enforced downstream by control/modulating_controller.py, which has to own
          the decision anyway (it is the only layer that sees live surplus).
          'hour_mask': optional list of length T, values 0..1 (1 = device fully
          available that slot; fractional values scale the slot's energy cap, e.g.
          0.5 from a half-hour weekly schedule consumed at hourly resolution;
                       that LP hour, 0 = unavailable).  Missing/None = always
                       available.  Built by the caller from local hour-of-day.
          'fixed': bool, optional — "Always run in schedule" (run_mode.py): hour_mask
          is a must-run grid, so def_i[t] is pinned to max_kw × dt × mask[t] (lb = ub)
          and daily_kwh, the daily-total rows, SOC tracking, the bonus block and the
          consolidation post-pass are all skipped for it. Needs a hour_mask — the
          caller only sets this when a schedule is painted.
          'soc_capacity_kwh': float, optional — the device's own battery capacity
          (kWh). Presence (>0) together with 'soc_initial_percent' switches this
          device to day-0 SOC tracking instead of the flat daily-total constraint
          (see the module docstring's "EV/device SOC" entry). Absent/0 = today's
          plain behaviour, unchanged.
          'soc_initial_percent': float, optional — a LIVE current SOC reading (%) at
          solve time. Only advisory/coordinator.py's rolling control path ever sets
          this; plan_calculator.py's plan-comparison backtest does not (there is no
          "current battery state" for a hypothetical past period), so that path is
          unaffected regardless of the other soc_* fields being configured.
          'soc_max_percent': float, default 100.0 — the configured charge ceiling.
          100 (the default) makes the SOC upper bound a no-op.
          'soc_charge_efficiency_percent': float, default 90.0 — one-way charger
          efficiency, converting def_i[t] (grid/solar-side kWh) into kWh actually
          stored in the device's own battery.
          'consumed_today_kwh': float, optional — real energy this device has
          already drawn since local midnight (advisory/coordinator.py's
          _consumed_today_kwh, from live statistics). When present, TODAY's
          day-0 target (both the flat per-day equality and the EV/SOC floor's
          no-active-target branch) becomes max(0, daily_kwh - consumed_today_kwh)
          instead of daily_kwh prorated by the fraction of today's slots
          remaining — the old proration has no way to know a device already blew
          past a same-day-reduced Daily Target, and kept demanding a fresh
          fractional slice of the (already-exceeded) total for whatever hours
          were left. Absent/None (the default — plan_calculator.py's
          plan-comparison backtest never sets it, same reasoning as
          soc_initial_percent above) reproduces the exact old proration,
          byte-for-byte. See GRIDLENS_CHECKLIST.md 2026-09-24.

        Each device gets its own LP variable with its own power cap, so a
        1.8 kW EV charger and a 4.7 kW hot water system are scheduled
        independently and cannot exceed their rated power in any single hour.

        terminal_soc_value ($/kWh, optional) softens the terminal-SOC constraint for
        rolling-horizon (advisory/control) use. Left None (the default), the LP enforces
        the hard floor soc[T-1] >= E0 — correct and required for PLAN COMPARISON, where a
        battery must not drain to empty for free energy. Set to a non-negative $/kWh, the
        hard floor is dropped and end-of-horizon stored energy is instead VALUED in the
        objective at that rate, so the LP neither buys grid at the horizon tail to force a
        refill (Bug 2 artifact) nor treats an empty battery as free. Use a conservative
        value (e.g. the export/FiT rate, well below import/eta) so it can never make
        grid-charging worthwhile.

        demand_rate ($/kW/day) and demand_window_mask (list[int] length T,
        1 = hour is inside the network's demand window) enable peak-demand
        shaving: when set, the LP adds a peak-kW variable to the objective so it
        actively lowers the highest in-window grid import (e.g. by discharging
        the battery or shifting deferrable loads out of the window). Left at the
        default (rate 0 / mask None) the model behaves exactly as before.

        demand_peak_kw_month_to_date / demand_days_remaining refine that for a
        SHORT rolling horizon (advisory / live control), where the horizon is a
        day or two but the demand charge is billed on the single highest
        in-window demand over the whole billing period:
          - demand_peak_kw_month_to_date — the highest in-window grid-import kW
            already recorded this billing period. Becomes a lower bound on the
            peak variable, so the LP won't spend battery cycles shaving below a
            peak that is already locked in for this month's bill.
          - demand_days_remaining — days from the horizon start to the end of
            the billing period. The peak variable is priced at
            demand_rate × demand_days_remaining (the true marginal cost of
            raising this month's peak) instead of demand_rate × horizon-days.
        Both default to 0, which is the correct value for PLAN COMPARISON: that
        path solves one LP over the entire period, so month-to-date is 0 at the
        start and the horizon already spans the whole billing period (the
        objective then falls back to demand_rate × n_days, unchanged).

        import_caps / export_caps: optional list of capped-rate-window descriptors, each
          {'daily_cap_kwh': float, 'rate_after_cap': float, 'hour_mask': list[int] len T}
          (1 = this LP hour falls inside the window). Within a window, cumulative import
          (or export) at the window's normal rate is capped at daily_cap_kwh per calendar
          day (hours grouped in chunks of 24/timestep_hours, matching the deferrable-load
          daily-total grouping below); hours/energy beyond the cap that day are priced at
          rate_after_cap instead. Mirrors daily_cap_kwh/rate_after_cap on PlanFromData's
          rate windows — build these with retailer_plans.build_rate_caps(). Left at the
          default (None) the model behaves exactly as before.

        export_floor_kwh / export_floor_slot (optional, main battery only — NOT the
          per-device EV/deferrable floor_slot above): an ad-hoc one-off reserve
          (grid_lens.set_export_floor — "keep at least 50% until 7am Tuesday"
          ahead of a planned outage). Raises the LP's lower bound on soc[t] to
          export_floor_kwh for every slot t < export_floor_slot — the optimizer
          may still discharge/export freely for economics, it simply never goes
          below this floor until the deadline slot, after which the ordinary
          min_soc_kwh floor applies again. Mirrors charge_target's floor_slot
          mechanism but in the opposite direction (a lower-bound reserve, not an
          upper-bound-forcing target-to-reach) and scoped to the main battery
          state variable rather than a per-device one. Both left None (the
          default) reproduces the plain min_soc_kwh floor across the whole
          horizon, unchanged. Only ever set by advisory/coordinator.py's rolling
          control path (ExportFloorStore) — plan_calculator.py's plan-comparison
          backtest never sets this, same reasoning as soc_initial_percent above.

        min_export_price ($/kWh, optional): below this price, export is treated as
          valueless in the objective — still legal (it remains the sink of last resort
          when nothing else can absorb surplus solar), but no longer rewarded, so the
          LP prefers routing surplus into a deferrable load or holding battery charge
          instead of selling cheap. Does not affect capped export-rate windows
          (export_caps above), which price their own tranches independently. Left at
          the default (0.0) the model behaves exactly as before.

        grid_charge_cap_kwh (optional, length T): per-slot ceiling on how much grid
          import, ON TOP of that slot's load + deferrable needs, may fund battery
          charge — a graduated, per-slot generalisation of ``no_grid_charge`` (which
          is the T-rows that fall out of this at a uniform cap of 0.0 everywhere).
          A slot's entry is either a finite kWh allowance (restrict) or left out of
          restriction entirely by passing ``float('inf')`` (or simply omitting the
          whole parameter, which restricts nothing — unchanged behaviour). Built by
          the caller (AdvisoryPlanner) from Solcast's P10/P90 bands to size a
          pre-dawn grid-charge hedge to the genuine P10-pessimistic shortfall against
          the next paid export window, rather than reacting to a single P50 point
          estimate — see GRIDLENS_CHECKLIST.md 2026-10-15 ("pre-dawn grid-charge on a
          big-solar day"): a plain point forecast makes the hedge decision a cliff
          (0 kWh at 100% forecast accuracy, tens of kWh at 70%), with no proportionality
          to how uncertain the forecast actually is at decision time.

        relax_truncated_day (default True): relax the horizon's final, shorter-than-a-day
          chunk's per-device daily total from an equality to a ≤ cap (see _lp_scipy's
          day_groups comment) — right for a rolling horizon, whose next replan sees the
          rest of that day. Plan comparison passes False: its window is fixed history,
          and relaxing the last partial day there just drops that day's deferrable energy.

        Tries LP first; falls back to greedy if scipy is unavailable or infeasible.
        """
        if deferrable_loads is None:
            deferrable_loads = []

        T = min(len(solar_profile), len(load_profile),
                len(import_rates), len(export_rates))
        if T == 0:
            return self._empty_result()

        solar = [max(0.0, solar_profile[t]) for t in range(T)]
        load  = [max(0.0, load_profile[t])  for t in range(T)]
        r_imp = import_rates[:T]
        r_exp = export_rates[:T]
        E0    = initial_soc_percent / 100.0 * self.capacity_kwh
        dmask = demand_window_mask[:T] if demand_window_mask else None

        solve_kwargs = dict(
            demand_rate=demand_rate, demand_window_mask=dmask,
            demand_peak_kw_month_to_date=demand_peak_kw_month_to_date,
            demand_days_remaining=demand_days_remaining,
            timestep_hours=timestep_hours,
            soc_reward=soc_reward, export_penalty=export_penalty,
            no_grid_charge=no_grid_charge,
            terminal_soc_value=terminal_soc_value,
            import_caps=import_caps, export_caps=export_caps,
            conditional_credits=conditional_credits,
            min_export_price=min_export_price,
            slot_day_index=slot_day_index,
            export_floor_kwh=export_floor_kwh,
            export_floor_slot=export_floor_slot,
            grid_charge_cap_kwh=grid_charge_cap_kwh,
            relax_truncated_day=relax_truncated_day,
        )

        def greedy(note: str) -> Dict:
            out = self._greedy_optimize(solar, load, r_imp, r_exp, E0, T,
                                        timestep_hours=timestep_hours)
            out["solver_note"] = note
            return out

        try:
            out = self._lp_optimize(solar, load, r_imp, r_exp, E0, T, deferrable_loads,
                                    **solve_kwargs)
        except ImportError:
            if export_floor_kwh is not None:
                _LOGGER.error(
                    "PuLP not yet installed — falling back to greedy, which does NOT "
                    "honour the active export/discharge floor (%.1f kWh until slot %s). "
                    "Restart HA again after the first boot to enable LP optimisation.",
                    export_floor_kwh, export_floor_slot,
                )
            else:
                _LOGGER.warning(
                    "PuLP not yet installed — using greedy fallback. "
                    "Restart HA again after the first boot to enable LP optimisation."
                )
            return greedy("No LP solver installed yet — this plan came from the greedy "
                          "fallback, which prices nothing properly. Restart HA.")
        except Exception as exc:
            culprit = self._diagnose_infeasible(
                solar, load, r_imp, r_exp, E0, T, deferrable_loads, **solve_kwargs
            )
            if export_floor_kwh is not None:
                # Last resort before greedy: re-solve with the floor dropped entirely.
                # _lp_scipy already clamps the floor to what's physically reachable, so
                # reaching here means something it is deliberately optimistic about
                # (deferrable loads competing for the same slot energy) still collides
                # with the reserve. Dropping ONE user constraint and keeping a real LP
                # beats keeping that constraint nominally and losing the entire model to
                # greedy — which would not honour the floor either (it models no SOC
                # floor at all), while additionally mispricing every slot. Strictly more
                # of the user's intent survives this way, and the log + solver_note say
                # plainly which part did not.
                relaxed_kwargs = dict(solve_kwargs,
                                      export_floor_kwh=None, export_floor_slot=None)
                try:
                    out = self._lp_optimize(solar, load, r_imp, r_exp, E0, T,
                                            deferrable_loads, **relaxed_kwargs)
                except Exception:  # noqa: BLE001 — genuinely out of options, use greedy
                    pass
                else:
                    _LOGGER.error(
                        "LP optimisation failed (%s) with the active export/discharge "
                        "floor (%.1f kWh until slot %s) — re-solved WITHOUT the floor, "
                        "so the plan is still cost-optimal but holds no reserve. "
                        "Likely cause: %s.",
                        exc, export_floor_kwh, export_floor_slot, culprit,
                    )
                    out["solver_note"] = (
                        f"Export floor of {export_floor_kwh:.1f} kWh could not be held "
                        "— re-solved without it. The plan is optimal but keeps no reserve."
                    )
                    return out
                _LOGGER.error(
                    "LP optimisation failed (%s) — using greedy fallback, which does NOT "
                    "honour the active export/discharge floor (%.1f kWh until slot %s). "
                    "Likely cause: %s.",
                    exc, export_floor_kwh, export_floor_slot, culprit,
                )
            else:
                _LOGGER.warning(
                    "LP optimisation failed (%s) — using greedy fallback. Likely cause: %s.",
                    exc, culprit,
                )
            return greedy(
                f"LP optimisation failed — this plan came from the greedy fallback, "
                f"which ignores deferrable loads, rate arbitrage and any SOC floor. "
                f"Likely cause: {culprit}."
            )

        # Reached only on a successful solve (both handlers above return). A floor that
        # had to be CLAMPED still solves cleanly, but the user is not getting the reserve
        # they asked for in the early slots — say so rather than reporting a bare "OK".
        # Same ramp the clamp itself used, so the two can never disagree.
        if export_floor_kwh is not None and export_floor_slot:
            ramp = _floor_reach_ramp(
                E0, min(T, int(export_floor_slot)), solar, load, timestep_hours,
                self.eta, self.max_charge_rate_kw,
                max(self.max_soc_kwh, export_floor_kwh),
                no_grid_charge, grid_charge_cap_kwh,
            )
            short = sum(1 for r in ramp if r < export_floor_kwh - 1e-6)
            if short:
                out["solver_note"] = (
                    f"Export floor of {export_floor_kwh:.1f} kWh cannot be held for the "
                    f"first {short} of {len(ramp)} slots — the battery is at "
                    f"{E0:.1f} kWh and can only reach {ramp[0]:.1f} kWh by then. "
                    "The floor applies in full after that."
                )
        return out

    def _diagnose_infeasible(self, solar, load, r_imp, r_exp, E0, T, deferrable_loads,
                              **kwargs) -> str:
        """Best-effort bisection to NAME the feature/device making this horizon
        infeasible, for the log line only — never affects what gets solved or
        returned to the caller (that's still the greedy fallback either way).

        Re-solves the same horizon a handful of times with one feature group
        relaxed at a time via ``_lp_optimize`` (the same scipy→PuLP chain the
        real solve used), stopping at the first relaxation that turns
        INfeasible back into feasible. Each trial is a full LP solve, but this
        only ever runs on the rare already-failed path — never in the normal
        per-tick solve — so a handful of extra milliseconds here is cheap
        compared to shipping another silent "infeasible, no idea why" log line
        (see GRIDLENS_CHECKLIST.md 2026-08-21 for how long the M-bound version
        of this exact failure mode went undiagnosed).

        Tries, in order: dropping every deferrable load (isolates "some device"
        from everything else); if that's not it, demand-charge shaving, import
        caps, export caps, conditional credits, and the hard terminal-SOC floor
        each in turn. If deferrable loads WERE the problem, follows up by
        dropping each device one at a time to name the specific one(s).
        """
        def solves(devs, **overrides) -> bool:
            trial = dict(kwargs)
            trial.update(overrides)
            try:
                self._lp_optimize(solar, load, r_imp, r_exp, E0, T, devs, **trial)
                return True
            except Exception:  # noqa: BLE001 — this IS the failure-probing loop
                return False

        if not solves([]):
            if kwargs.get("demand_rate") and solves(deferrable_loads, demand_rate=0.0):
                return "demand-charge peak-shaving (demand_rate/demand_window_mask)"
            if kwargs.get("import_caps") and solves(deferrable_loads, import_caps=None):
                return "an import rate-cap window"
            if kwargs.get("export_caps") and solves(deferrable_loads, export_caps=None):
                return "an export rate-cap window"
            if kwargs.get("conditional_credits") and solves(deferrable_loads, conditional_credits=None):
                return "a conditional day-credit"
            if kwargs.get("export_floor_kwh") is not None and solves(
                deferrable_loads, export_floor_kwh=None, export_floor_slot=None
            ):
                return (
                    "an active export/discharge floor (grid_lens.set_export_floor) — "
                    "the reserve requested can't be held given the forecast load/import "
                    "bound over that window"
                )
            if kwargs.get("terminal_soc_value") is None and solves(deferrable_loads, terminal_soc_value=0.0):
                return "the hard terminal-SOC floor (soc[T-1] >= E0) — battery can't refill to its starting charge by horizon end"
            if kwargs.get("grid_charge_cap_kwh") and solves(deferrable_loads, grid_charge_cap_kwh=None):
                return "a restricted grid-charge hedge window (grid_charge_cap_kwh) — load/deferrable demand in that window exceeds what the capped import allows"
            return ("unknown — still infeasible with every optional feature relaxed; "
                    "likely the base battery/import-bound model itself")

        # Deferrable loads (collectively) ARE the problem — name which one(s) individually:
        # a device whose OWN removal alone turns the horizon feasible again is implicated.
        # (Not `not solves(trimmed)` — that names devices whose absence *doesn't* help,
        # i.e. everyone except the actual culprit. Caught live 2026-09-13: this exact
        # off-by-negation reported the six innocent devices instead of the one real cause.)
        culprits = []
        for i, dev in enumerate(deferrable_loads):
            trimmed = deferrable_loads[:i] + deferrable_loads[i + 1:]
            if solves(trimmed):
                culprits.append(dev.get("name") or dev.get("sensor_id") or f"device[{i}]")
        if culprits:
            return f"removing any of these alone restores feasibility: {', '.join(culprits)}"
        return "a combination of deferrable devices together (no single device's removal restores feasibility)"

    # ------------------------------------------------------------------
    # MILP implementation — scipy (HiGHS-backed) first, PuLP/CBC as a last resort
    # ------------------------------------------------------------------

    def _lp_optimize(self, solar, load, r_imp, r_exp, E0, T, deferrable_loads,
                     demand_rate=0.0, demand_window_mask=None,
                     demand_peak_kw_month_to_date=0.0, demand_days_remaining=0.0,
                     timestep_hours=1.0,
                     soc_reward=0.0, export_penalty=0.0, no_grid_charge=False,
                     terminal_soc_value=None, import_caps=None, export_caps=None,
                     conditional_credits=None, min_export_price=0.0,
                     slot_day_index=None, export_floor_kwh=None, export_floor_slot=None,
                     grid_charge_cap_kwh=None,
                     relax_truncated_day=True):
        """Build and solve the LP. Raises on failure so caller can fall back.

        Chain is scipy → PuLP/CBC → (caller's greedy fallback).

        A second, hand-rolled HiGHS path via `highspy` lived here until 2026-08-22.
        It was removed rather than kept working: scipy's own `linprog(method="highs")`
        and `optimize.milp` **are** HiGHS, so it was a parallel route to the same
        solver, carrying its own copy of the model that drifted from the real one. It
        modelled no deferrable loads, demand charges, caps, credits, min-export price
        or soft terminal SOC, so the gate that kept it safe had narrowed it to bare
        battery-only horizons with no features at all — and it had been raising
        AttributeError on every call for months before that (see GRIDLENS_CHECKLIST.md
        2026-08-21/22), so scipy was doing this work in practice regardless.

        The one thing it expressed that `_lp_scipy` does not is an explicit binary
        import/export exclusivity constraint. `_lp_scipy` handles that case as it
        always has for every non-trivial horizon: cap import at `_import_bound` and
        net any simultaneous import/export to a single direction in post-processing.
        """
        # PuLP models none of the extras the scipy path does — no deferrable loads,
        # no demand charges, caps, credits, min-export price or soft terminal SOC —
        # despite accepting a deferrable_loads argument and silently ignoring it.
        # It is the last resort before greedy, and must not be handed a horizon it
        # would answer the wrong question about. Same reasoning as the
        # current-plan-vs-LP split in CLAUDE.md: a plausible number from the wrong
        # model is worse than no number.
        deferrable_active = bool(deferrable_loads)
        # Whether grid_charge_cap_kwh actually restricts at least one slot — a param
        # present but all-inf (or empty) is a no-op, same as it being absent.
        grid_charge_cap_active = bool(grid_charge_cap_kwh) and any(
            c < float("inf") for c in grid_charge_cap_kwh
        )

        try:
            return self._lp_scipy(solar, load, r_imp, r_exp, E0, T, deferrable_loads,
                                  demand_rate=demand_rate,
                                  demand_window_mask=demand_window_mask,
                                  demand_peak_kw_month_to_date=demand_peak_kw_month_to_date,
                                  demand_days_remaining=demand_days_remaining,
                                  timestep_hours=timestep_hours,
                                  soc_reward=soc_reward, export_penalty=export_penalty,
                                  no_grid_charge=no_grid_charge,
                                  terminal_soc_value=terminal_soc_value,
                                  import_caps=import_caps, export_caps=export_caps,
                                  conditional_credits=conditional_credits,
                                  min_export_price=min_export_price,
                                  slot_day_index=slot_day_index,
                                  export_floor_kwh=export_floor_kwh,
                                  export_floor_slot=export_floor_slot,
                                  grid_charge_cap_kwh=grid_charge_cap_kwh,
                                  relax_truncated_day=relax_truncated_day)
        except ImportError:
            pass  # scipy not available — try PuLP
        except Exception as exc:
            _LOGGER.warning("scipy LP failed (%s) — trying PuLP/CBC", exc)

        if deferrable_active:
            # _lp_pulp ignores deferrable_loads too (see above). Refusing here sends
            # the caller to the greedy fallback, which at least reports solver=greedy
            # rather than passing off a deferrable-blind MILP as a full solve.
            raise RuntimeError(
                "no solver available that models deferrable loads "
                "(scipy failed; PuLP does not model them)"
            )
        if export_floor_kwh is not None:
            # _lp_pulp models no SOC floor beyond the instance-wide min_soc_kwh either
            # (same reasoning as deferrable_active above) — handing it an active
            # export/discharge floor would silently drop a safety-relevant reserve
            # (e.g. "keep 50% for a planned outage") rather than refusing outright.
            raise RuntimeError(
                "no solver available that models the active export/discharge floor "
                "(scipy failed; PuLP does not model it)"
            )
        if grid_charge_cap_active:
            # _lp_pulp models no grid-charge restriction at all — handing it an active
            # hedge cap would silently let it grid-charge past what the cap allows,
            # reproducing the exact over-hedge this parameter exists to prevent.
            raise RuntimeError(
                "no solver available that models the active grid-charge hedge cap "
                "(scipy failed; PuLP does not model it)"
            )
        if min_export_price:
            # _lp_pulp prices export at the raw rate in every slot, so it would sell
            # below the user's Minimum Export Price and call it optimal. This guard was
            # missing while test_min_export_price.py's
            # test_floor_never_reaches_a_solver_that_ignores_it asserted it existed —
            # the test had been failing (found 2026-10-23) and the other three guards
            # beside it made it look covered.
            raise RuntimeError(
                "no solver available that models the active minimum export price "
                "(scipy failed; PuLP does not model it)"
            )
        try:
            return self._lp_pulp(solar, load, r_imp, r_exp, E0, T, deferrable_loads)
        except Exception:
            raise  # let caller catch and fall back to greedy

    # ---- scipy LP (uses HiGHS internally, no external binary needed) ----
    # Pure LP (no integer variables) so it solves in milliseconds even for
    # 700+ hour windows.  The LP has no mutual-exclusivity constraint between
    # import and export, so for plans where FiT > import rate in some hours
    # (OVO free period, GloBird overnight) the solver may simultaneously
    # import and export.  We prevent the problem becoming unbounded by capping
    # import at a physical grid limit (M), then post-process to net any
    # simultaneous import/export to a single direction.

    def _lp_scipy(self, solar, load, r_imp, r_exp, E0, T, deferrable_loads,
                  demand_rate=0.0, demand_window_mask=None,
                  demand_peak_kw_month_to_date=0.0, demand_days_remaining=0.0,
                  timestep_hours=1.0,
                  soc_reward=0.0, export_penalty=0.0, no_grid_charge=False,
                  terminal_soc_value=None, import_caps=None, export_caps=None,
                  conditional_credits=None, min_export_price=0.0,
                  slot_day_index=None, export_floor_kwh=None, export_floor_slot=None,
                  grid_charge_cap_kwh=None,
                  relax_truncated_day=True):
        import numpy as np
        from scipy.optimize import linprog
        from scipy.sparse import lil_matrix

        eta = self.eta
        dt = timestep_hours  # slot length in hours; variables are ENERGY (kWh) per slot
        # Per-slot grid-import ceiling, and the big-M for the conditional-credit
        # indicator rows further down. See _import_bound for why this must be sized
        # from real demand and not from the battery's rating (it caused every solve
        # on this horizon to come back INFEASIBLE).
        M = _import_bound(load, solar, deferrable_loads, dt,
                          self.max_charge_rate_kw, self.max_discharge_rate_kw)
        N = len(deferrable_loads)       # number of individual deferrable devices
        slots_per_day = int(round(24 / dt))
        # day_groups chunks the horizon by REAL local calendar day when slot_day_index
        # is supplied (the caller's job — see retailer_plans.slot_calendar_day_index),
        # not by a rolling slots_per_day-sized window counted from t=0. Only the
        # horizon's chronologically LAST group is ever "truncated" (relaxed to a ≤ cap
        # below rather than a hard equality) — that's specifically because the far edge
        # of a rolling horizon can land mid-window with no real opportunity in view
        # (the next rolling replan a few minutes later picks up the real one). TODAY
        # (the first group) is equally short whenever the horizon doesn't start at local
        # midnight, but for a completely different reason — it's genuinely in view, not
        # a horizon-length artifact — so it stays a hard, correctly-prorated equality
        # just like any full day. Relaxing today too would let the LP satisfy today's
        # quota by scheduling it all tomorrow instead whenever tomorrow is cheaper,
        # which is the exact bug this parameter exists to fix (GRIDLENS_CHECKLIST.md).
        #
        # relax_truncated_day=False turns the relaxation off: plan comparison solves a
        # fixed historical window with no "next replan" to pick up the slack, so a
        # relaxed final chunk just silently drops that day's deferrable energy — and a
        # today-only window is nothing BUT that chunk, so every alternative plan showed
        # zero deferrable consumption (2026-10-16).
        day_groups = _day_groups(T, slots_per_day, slot_day_index)
        n_days = len(day_groups)
        truncated_days = set()
        if relax_truncated_day and day_groups and len(day_groups[-1][1]) < slots_per_day:
            truncated_days.add(day_groups[-1][0])

        # Peak-demand shaving: add one auxiliary variable P (peak kW), constrained
        # to be ≥ grid import in every demand-window hour and priced at the demand
        # charge over the horizon (rate $/kW/day × days). Minimising P drives the
        # LP to flatten the highest in-window import — by discharging the battery
        # or shifting deferrable loads out of the window. Off by default.
        demand_active = demand_rate > 0 and demand_window_mask and any(demand_window_mask)

        # Variable layout:
        #   [imp(T) | exp(T) | cha(T) | dis(T) | soc(T) | def_0(T) | ... | def_{N-1}(T) | P? | cap tranches...]
        # Each device i has its own block of T variables starting at (5+i)*T.
        # P (peak kW) is a single trailing scalar, present only when demand_active.
        I, X, C, D, S = 0, T, 2*T, 3*T, 4*T
        P_idx = (5 + N) * T
        n = (5 + N) * T + (1 if demand_active else 0)

        # EV/device SOC tracking — a deferrable device with a live current SOC reading AND
        # a positive capacity gets its OWN SOC state variable across TODAY's slots (day 0 of
        # the horizon), bounded by a configured ceiling (e.g. an EV charged to 90% for
        # battery longevity). This is deliberately scoped to day 0 only, not the whole
        # horizon: this LP never models the device's own energy consumption between charges
        # (an EV's driving, in particular), so a genuine multi-day SOC trajectory would need
        # a driving/departure forecast that does not exist anywhere in this codebase — and
        # without one, a naive "reach the ceiling every day" constraint goes INFEASIBLE the
        # moment day 2 starts already full (there is nothing to make room by discharging).
        # Day 0, seeded from a real live reading, is exactly the boundary where correctness
        # matters: this is a rolling-horizon optimizer that re-solves every couple of minutes
        # (advisory/coordinator.py), so day 1+ is never acted on before it gets recomputed
        # with fresh SOC data anyway — it stays on the plain flat daily_kwh mechanism below,
        # unchanged. See CONF_DEFERRABLE_LOAD_SOC_MAX_PERCENT in const.py for the config side.
        day0_slots = len(day_groups[0][1]) if day_groups else min(slots_per_day, T)
        ev_soc_idx: dict[int, int] = {}      # device index -> its SOC variable block start
        ev_soc_specs: dict[int, dict] = {}    # device index -> {capacity_kwh, max_kwh, initial_kwh, eta}
        # Per-device SOC-tracking/floor windows for an ad-hoc dated charge target
        # (grid_lens.set_charge_target — "100% by 7am Saturday"). Two separate slot
        # counts per device:
        #   track_slots — how far the state-variable/ceiling machinery below extends.
        #                 Always at least day0_slots (today's existing ceiling
        #                 enforcement, unchanged when no target is active) and further
        #                 out to the target slot when one is set, even into day 1+.
        #   floor_slot  — where the "must have charged X by now" floor actually binds.
        #                 day0_slots (midnight) with no target; the target's own slot
        #                 otherwise — which may be EARLIER than day0_slots (a same-day
        #                 afternoon deadline) or later (overnight/next-day).
        # Extending past day 0 is safe here in a way a recurring constraint would not be:
        # the day-0-only restriction below exists because a RECURRING "hit the ceiling
        # every day" floor goes infeasible the moment a later day starts already full (no
        # driving/departure model). A one-off dated floor has no recurrence — it is a
        # single bounded constraint that simply stops applying once its slot passes, so
        # it carries none of that risk.
        track_slots: dict[int, int] = {}
        floor_slot: dict[int, int] = {}
        soc_min_slack_idx: dict[int, int] = {}  # device index -> shortfall slack var (min-SOC mode)
        for i, dev in enumerate(deferrable_loads):
            capacity = float(dev.get('soc_capacity_kwh') or 0.0)
            initial_percent = dev.get('soc_initial_percent')
            if capacity <= 0.0 or initial_percent is None or dev.get('fixed'):
                continue
            max_percent = float(dev.get('soc_max_percent', 100.0) or 100.0)
            eta_ev = float(dev.get('soc_charge_efficiency_percent', 90.0) or 90.0) / 100.0
            target_percent = dev.get('charge_target_percent')
            target_slot = dev.get('charge_target_slot')
            has_target = bool(target_percent) and target_slot is not None and int(target_slot) > 0
            # A one-off target asking for MORE than the standing longevity ceiling (e.g.
            # 100% for a trip against an everyday 80% cap) must be able to raise it for
            # this occasion — otherwise the very ceiling this mechanism enforces would
            # silently block the request the user explicitly asked for.
            if has_target:
                max_percent = max(max_percent, float(target_percent))
            # Long-term minimum SOC ("try to stay above 50%" — soc_min.py). A device
            # with a big battery that doesn't need a daily charge: its required energy
            # is ONLY the gap below the minimum, recovered within a rolling deadline
            # (soc_min_slot, ~24h), and soft — falling short costs soc_min_value $/kWh
            # in the objective instead of making the solve infeasible. Above the
            # minimum it has no required energy at all; only bonus energy (surplus)
            # draws it up towards the ceiling. An active ad-hoc charge target is the
            # more specific request and wins outright for as long as it's live.
            min_percent = min(float(dev.get('soc_min_percent') or 0.0), max_percent)
            soc_min_mode = min_percent > 0.0 and not has_target
            ev_soc_idx[i] = n
            n += T
            ev_soc_specs[i] = {
                'capacity_kwh': capacity,
                'max_kwh': capacity * max_percent / 100.0,
                'initial_kwh': capacity * float(initial_percent) / 100.0,
                'initial_percent': float(initial_percent),
                'max_percent': max_percent,
                'eta': eta_ev,
                'min_percent': min_percent if soc_min_mode else 0.0,
            }
            if has_target:
                floor_slot[i] = min(T, int(target_slot))
            elif soc_min_mode:
                # Tracked across the WHOLE horizon with a forecast driving draw, so the
                # plan can see "tomorrow's drive takes it under 50%" ahead of time and
                # "Saturday's sun refills it" — see _soc_min_drain and the SOC-floor rows
                # in A_ub. Already below the minimum: the floor only starts after the
                # recovery grace (soc_min_slot, ~24 h); at or above it: from slot 0.
                floor_slot[i] = T
                below = float(initial_percent) < min_percent
                grace = min(T - 1, max(1, int(dev.get('soc_min_slot') or slots_per_day))) if below else 0
                ev_soc_specs[i]['min_grace'] = grace
                # Capped at one full battery a day: a forecast above that is a bad
                # history read (2026-12-18: a Wh meter read as kWh on the first solve
                # after a restart gave ~10,000 kWh/day), never real driving.
                learned = dev.get('soc_min_drain_slots')
                if learned and len(learned) >= T:
                    # Learned from the car's own SOC history (soc_min.drain_profile_
                    # from_history) — battery-side already, real timing. Same one-
                    # battery-a-day sanity cap, applied by scaling the whole profile.
                    drain = [max(0.0, float(v)) for v in learned[:T]]
                    per_day = sum(drain) * slots_per_day / T
                    if per_day > capacity > 0:
                        drain = [v * capacity / per_day for v in drain]
                    ev_soc_specs[i]['drain'] = drain
                    ev_soc_specs[i]['drain_source'] = 'soc_history'
                else:
                    ev_soc_specs[i]['drain'] = _soc_min_drain(
                        min(float(dev.get('soc_min_drain_kwh') or 0.0) * eta_ev, capacity),
                        dev.get('hour_mask'), T, slots_per_day, day_groups,
                    )
                    ev_soc_specs[i]['drain_source'] = 'charge_energy'
                soc_min_slack_idx[i] = n
                n += 1
            else:
                floor_slot[i] = day0_slots
            track_slots[i] = max(day0_slots, floor_slot[i])

        # Opportunistic "bonus" energy — the LP-native form of Greedy Consumption's
        # forecast-surplus condition (FEATURES.md §7 #3). A device whose dict carries
        # bonus_value > 0 ($/kWh) gets a second variable block bon_i[t]: energy drawn ON
        # TOP of its daily target, which earns bonus_value in the objective. Its cost is
        # implicit exactly like def_i (it sits in the energy balance), so the LP only takes
        # it where that marginal cost is below bonus_value — spill priced at/below the
        # Minimum Export Price (valued $0 via r_exp_priced) or ~free import — and decides
        # WHEN against the full battery trajectory, rather than the controller's
        # reservation-clip/headroom-gate approximations of it.
        #
        # Scoped to the device's tracked window (day 0, or out to an ad-hoc charge target)
        # for the same reason SOC tracking is: there is no model of whether extra energy
        # is useful days ahead, and the rolling replan re-decides long before then. An
        # SOC-tracked device's bonus also enters its SOC dynamics, so the configured
        # ceiling caps it. Never set by plan_calculator.py — plan comparison must not be
        # credited with consumption that only exists because of spill.
        bonus_idx: dict[int, int] = {}       # device index -> bonus block start
        bonus_slots: dict[int, int] = {}     # device index -> slots the bonus may use
        for i, dev in enumerate(deferrable_loads):
            if (float(dev.get('bonus_value') or 0.0) <= 0.0
                    or float(dev.get('max_kw') or 0.0) <= 0.0 or dev.get('fixed')):
                continue
            bonus_idx[i] = n
            n += T
            bonus_slots[i] = min(T, track_slots.get(i, day0_slots))

        # Capped-rate windows (e.g. GloBird ZEROHERO's 50 kWh/day free import window):
        # for each hour inside a window, imp[t] (or exp[t]) is decomposed into a free
        # tranche and an over-cap tranche via a linking equality, each block sized to
        # exactly the window's hours (not all T) so uncapped plans pay zero extra cost.
        cap_blocks = []
        for direction, caps in (("import", import_caps or []), ("export", export_caps or [])):
            for cw in caps:
                mask = cw.get("hour_mask") or []
                hours = [t for t in range(T) if t < len(mask) and mask[t]]
                if not hours:
                    continue
                free_idx0 = n
                n += len(hours)
                over_idx0 = n
                n += len(hours)
                cap_blocks.append({
                    "direction": direction, "hours": hours,
                    "free_idx0": free_idx0, "over_idx0": over_idx0,
                    "rate_after_cap": cw["rate_after_cap"],
                    "daily_cap_kwh": cw["daily_cap_kwh"],
                    # Carry the cap's SEMANTICS, not just its size. This dict is
                    # rebuilt from the incoming descriptor rather than passed
                    # through, so any field not copied here is silently lost:
                    # cap_application was, and every pooled cap was solved as
                    # strict while the data, the API and build_rate_caps were all
                    # correct (found 2026-08-26 by the constraint-row log below,
                    # which reported "strict" for a rate the DB had as pooled).
                    "cap_period": cw.get("cap_period", "day"),
                    "cap_application": cw.get("cap_application", "strict"),
                })

        # Conditional day-credits (e.g. GloBird ZEROHERO's "$1/day when imports
        # are <=0.03 kWh/hour, 6pm-9pm"): unlike the cap tranches above (a
        # continuous price signal), this is all-or-nothing per calendar day, so
        # it needs a binary indicator y[credit,day] rather than another LP
        # variable — hence the milp() solve below whenever credit_blocks is
        # non-empty. One binary per (credit, day) that has at least one masked
        # hour in this horizon; a day only partially visible at the horizon's
        # far edge still gets one (it'll be corrected on the next rolling
        # replan once fully in view) — the caller is responsible for zeroing a
        # day's mask entirely (not passing partial-day hours) when that day's
        # credit is already unattainable (e.g. real grid import already
        # exceeded the threshold earlier today).
        credit_blocks = []
        for cc in conditional_credits or []:
            mask = cc.get("hour_mask") or []
            day_index = cc.get("day_index") or []
            hours = [t for t in range(T) if t < len(mask) and mask[t]]
            if not hours:
                continue
            # Group by real calendar date (day_index), not t // slots_per_day —
            # see build_conditional_credits for why (the LP horizon starts at
            # "now", not local midnight, so a fixed 24h chunk can split one
            # calendar day's window across two chunks). Falls back to the old
            # chunking only if a caller doesn't supply day_index.
            by_day: dict = {}
            for t in hours:
                key = day_index[t] if t < len(day_index) else t // slots_per_day
                by_day.setdefault(key, []).append(t)
            for d, day_hours in by_day.items():
                credit_blocks.append({
                    "hours": day_hours,
                    "y_idx": n,
                    "threshold_kwh": cc.get("threshold_kwh", 0.0),
                    "amount_per_day": cc.get("amount_per_day", 0.0),
                    "label": cc.get("label", "Conditional Credit"),
                    "day": d,
                })
                n += 1

        # Minimum export price floor: below this, export earns nothing in the
        # objective (still legal — it remains the sink of last resort when nothing
        # else can absorb surplus solar — just no longer rewarded), so the LP
        # prefers routing surplus into a deferrable load or holding battery charge
        # instead of selling cheap. Only affects the base per-slot price built here;
        # r_exp itself is untouched, so every reporting path below (ic/ec, tranche
        # rates, cap_blocks' free-tier pricing further down) still uses the real
        # rate — a below-floor export that does happen is still credited at what it
        # actually earns. Capped export-rate windows overwrite this slot's cost with
        # their own tranche pricing regardless, so the floor has no effect there.
        r_exp_priced = (
            [0.0 if r < min_export_price else r for r in r_exp]
            if min_export_price > 0 else r_exp
        )

        c_obj = np.zeros(n)
        c_obj[I:I+T] = r_imp
        c_obj[X:X+T] = [-r for r in r_exp_priced]
        if demand_active:
            # Price the peak at its true marginal cost: the number of days the
            # billing period still has to run (rolling-horizon advisory passes
            # this), falling back to the horizon length for the plan-comparison
            # path, which solves the whole period in one go.
            demand_days = (demand_days_remaining
                           if demand_days_remaining and demand_days_remaining > 0
                           else n_days)
            c_obj[P_idx] = demand_rate * demand_days
        # Degeneracy regularizers (tiny, << the price signal). export_penalty makes a
        # $0-value export cost a hair, so the LP prefers to CHARGE surplus solar rather
        # than dump it. soc_reward gives stored energy a tiny intrinsic value, so the LP
        # holds charge (imports to cover pre-peak load instead of self-consuming) and
        # keeps the battery full for the paid export window. Both must stay far below the
        # real spread so the peak export still dominates.
        if export_penalty:
            c_obj[X:X+T] += export_penalty
        if soc_reward:
            c_obj[S:S+T] -= soc_reward
        # Capped hours: the base imp[t]/exp[t] cost above (including any export_penalty
        # just added) is replaced by the tranche costs below — zeroed here, last, so it
        # can't be double-counted. Free tranche is priced at the window's normal rate
        # (same value r_imp[t]/r_exp[t] already carries) plus the same tiny export_penalty
        # tie-breaker (so capped export hours keep the same degeneracy nudge as uncapped
        # ones); over-cap tranche at rate_after_cap.
        for cb in cap_blocks:
            base = I if cb["direction"] == "import" else X
            rates = r_imp if cb["direction"] == "import" else r_exp
            sign = 1.0 if cb["direction"] == "import" else -1.0
            penalty = export_penalty if cb["direction"] == "export" else 0.0
            for j, t in enumerate(cb["hours"]):
                c_obj[base + t] = 0.0
                c_obj[cb["free_idx0"] + j] = sign * rates[t] + penalty
                c_obj[cb["over_idx0"] + j] = sign * cb["rate_after_cap"] + penalty
        # y=1 (credit earned) subtracts amount_per_day from cost — the solver
        # only sets it when the big-M constraint below (imp[t] <= threshold)
        # can be satisfied for every hour of that credit's day.
        for cb2 in credit_blocks:
            c_obj[cb2["y_idx"]] -= cb2["amount_per_day"]
        # Soft terminal-SOC valuation (Bug 2 fix, rolling-horizon use only). When set, the
        # hard terminal floor (soc[T-1] >= E0) is dropped below and end-of-horizon stored
        # energy is instead valued here at terminal_soc_value $/kWh — so the LP is not forced
        # to buy grid at the tail to refill, but empty-at-end still costs its intrinsic value.
        # This is ADDITIVE with soc_reward on the final slot (soc_reward stays the tiny
        # per-slot tie-breaker; terminal_soc_value is the boundary valuation) and is deliberately
        # kept far below import_rate/eta so it can never make grid-charging profitable.
        soft_terminal = terminal_soc_value is not None
        if soft_terminal:
            c_obj[S+T-1] -= max(0.0, terminal_soc_value)
        # def_i has NO direct cost in the objective.  Its cost is implicit:
        # when solar is sufficient, def_i reduces exp → opportunity cost = r_exp[t];
        # when solar is insufficient, def_i increases imp → cost = r_imp[t].
        # This lets the LP correctly prefer solar over grid for deferrable loads.
        #
        # Charge-timing tie-break (grid_lens's select.*_charge_timing_preference
        # entity, default "prefer just-in-time"): the SAME floor_slot[i] window
        # above (whether it's the everyday day-0 ceiling or an active ad-hoc
        # charge target) only bounds the CUMULATIVE energy charged by the
        # deadline — nothing above prices WHICH pre-deadline slot is used, so
        # when several are cost-tied (a flat overnight tariff, most commonly;
        # also any slot the battery can cover on a day the plan expects it to
        # refill and spill anyway — see _solar_first_slot_order) the solver's
        # own degenerate-vertex choice decides, and in practice that
        # front-loads the charge — an EV reaches its target hours before the
        # deadline and then sits there, which is bad for battery longevity and,
        # at dawn, drains the house battery into it.
        # This adds a tiny per-slot nudge, spread evenly across each device's
        # own pre-floor window so a long window gets no bigger a total nudge
        # than a short one, scaled to the SAME proven-safe magnitude as the
        # soc_reward degeneracy regularizer above (0.0003 $/kWh total swing —
        # calibrated there: 0.001 measurably distorts real decisions, this
        # doesn't) so it can only ever resolve a genuine tie, never outweigh a
        # real price difference between slots. "No preference" (or a
        # single-slot window, nothing to break a tie over) adds nothing, so
        # behaviour is byte-for-byte unchanged from before this feature existed.
        #
        # The window the nudge spreads across is the device's own REACHABLE
        # slots within [0, floor_slot[i]) — i.e. where hour_mask actually
        # allows it to draw energy — not every slot up to floor_slot[i]
        # blindly. floor_slot[i] is day0_slots (midnight) for the everyday
        # case, which can span hours the device's own schedule blocks (e.g. a
        # car only allowed 10:30-14:30 and 21:00-24:00 today, blocked
        # 14:30-21:00 in between) — dividing the fixed total swing by the RAW
        # slot count (~26) instead of the ~15 the device can actually use
        # dilutes the per-slot nudge well below its intended magnitude for any
        # device whose real window is much narrower than "the rest of today",
        # silently neutering the preference for exactly the devices (an EV
        # with a daytime-only plug window) it matters most for. Found live
        # 2026-10-14: flipping an EV's preference to "Prefer early" produced a
        # verified reoptimize with zero change to its charging slots.
        for i in ev_soc_idx:
            fslot = floor_slot[i]
            if fslot <= 1:
                continue
            preference = deferrable_loads[i].get('charge_timing_preference') or ''
            if preference == _NO_PREFERENCE:
                continue
            mask = deferrable_loads[i].get('hour_mask')
            reachable = [t for t in range(fslot) if mask is None or (t < len(mask) and mask[t] > 0)]
            if len(reachable) <= 1:
                continue
            def_col0 = (5 + i) * T
            # Solar coverage outranks the clock within this same fixed budget —
            # see _solar_first_slot_order. `load` here is the house's own load,
            # deferrable draw excluded (see this module's docstring), so
            # solar - load is the surplus genuinely available to this device
            # before the battery or the grid contributes anything.
            surplus = {t: max(0.0, solar[t] - load[t]) for t in reachable}
            order = _solar_first_slot_order(
                preference == _PREFER_EARLY, reachable, surplus,
                float(deferrable_loads[i].get('max_kw') or 0.0) * dt,
            )
            step = _CHARGE_TIMING_TIE_BREAK_MAGNITUDE / (len(order) - 1)
            for r, t in enumerate(order):
                c_obj[def_col0 + t] += step * r
        _bonus_day_of = {t: d for d, (_k, _slots) in enumerate(day_groups) for t in _slots}
        for i, idx in bonus_idx.items():
            c_obj[idx:idx + bonus_slots[i]] = -float(deferrable_loads[i]['bonus_value'])
            # Timing preference for the bonus: EARLIEST DAY first (a real per-day
            # penalty, _BONUS_LATER_DAY_PENALTY), then solar-covered slots first within
            # a day (_solar_first_slot_order, tie-break magnitude). Bonus earns the same
            # bonus_value in every slot, and every spill slot is valued $0, so without
            # this a min-SOC EV (bonus window = whole horizon) was an exact tie between
            # today's surplus and tomorrow's and the solver flipped between them on
            # successive replans — the Xpeng's Sunday block "vanished" to Monday
            # overnight (2026-12-20). Deferring free energy to a later day is also the
            # wrong side of the tie: tomorrow's forecast may not hold, and a rolling
            # horizon can keep re-deferring it. Deliberately NOT the device's
            # charge_timing_preference: its default "just in time" would push spill
            # soaking as late as possible, exactly the re-deferral shape.
            # Why the day step is a real penalty, not a tie-break (2026-12-20): with only
            # the 0.0003 spread, soc_reward (0.0003 per slot the HOUSE battery is held
            # lower) still won — taking morning solar into the car today delays the house
            # battery's fill by a few slots, so the plan pushed the whole block to Monday
            # even with 42 kWh of $0 spill later today. 0.002/day beats a short delay
            # (~4-6 slots ≈ 0.0012-0.0018) but NOT discharging the house battery into the
            # car and refilling it hours later (~10 slots ≈ 0.003) — the 2026-11-12
            # pre-dawn-drain protection still holds. Well below bonus_value (0.01), so it
            # never turns a priced decision. Dark slots get no earlier-day credit at
            # all (see rank_day below).
            mask = deferrable_loads[i].get('hour_mask')
            reachable = [
                t for t in range(bonus_slots[i])
                if mask is None or (t < len(mask) and float(mask[t]) > 0)
            ]
            if len(reachable) > 1:
                surplus = {t: max(0.0, solar[t] - load[t]) for t in reachable}
                demand = float(deferrable_loads[i].get('max_kw') or 0.0) * dt
                by_day: dict[int, list[int]] = {}
                for t in reachable:
                    by_day.setdefault(_bonus_day_of.get(t, t // max(1, slots_per_day)), []).append(t)
                order = [
                    t for d in sorted(by_day)
                    for t in _solar_first_slot_order(True, by_day[d], surplus, demand)
                ]
                # Binary: TODAY's sunny slots vs everything else (later days, and dark
                # slots today). Owner's spec (2026-12-20): greedy surplus consumption
                # should drain the house battery into the device, down to its floor, to
                # the extent later $0 spill will refill it — so today's surplus must win
                # over tomorrow's even when that means holding the battery lower for
                # hours. A per-day ladder (0.002 × day index, cf571f2/d51eb79) lost to
                # soc_reward at 30-min resolution and would push day 2+ past bonus_value
                # at any size big enough to win. Dark slots rank with "later" so a window
                # closing before sunrise still never drains the battery pre-dawn (the
                # 2026-11-12 shape). Later days are ordered among themselves by the
                # 0.0003 spread only — they're re-planned before they're acted on.
                first_day = _bonus_day_of.get(0, 0)  # the day of slot 0 = "today"
                rank_day = {
                    t: (0 if d == first_day and surplus.get(t, 0.0) > 1e-6 else 1)
                    for d, ts in by_day.items() for t in ts
                }
                step = _CHARGE_TIMING_TIE_BREAK_MAGNITUDE / (len(order) - 1)
                for r, t in enumerate(order):
                    c_obj[idx + t] += step * r + _BONUS_LATER_DAY_PENALTY * rank_day[t]
        # Min-SOC shortfall: each kWh the device ends its rolling window short of its
        # minimum costs soc_min_value $/kWh. Capped on purpose (the owner's call,
        # 2026-12-18): above that price it is cheaper to let the EV dip below its
        # minimum than to buy, e.g. through an Amber price spike.
        for i, idx in soc_min_slack_idx.items():
            # The slack is in battery-side kWh (it sits in SOC rows); the max price is per
            # kWh bought at the plug, and 1 battery kWh takes 1/eta of those.
            c_obj[idx] = (float(deferrable_loads[i].get('soc_min_value') or _SOC_MIN_DEFAULT_VALUE)
                          / ev_soc_specs[i]['eta'])

        lb = np.zeros(n)
        ub = np.full(n, np.inf)
        ub[I:I+T] = M
        if demand_active and demand_peak_kw_month_to_date and demand_peak_kw_month_to_date > 0:
            # A peak already set earlier in the billing period is sunk cost — the
            # bill is billed on max(peak so far, peak in this horizon), so clamp
            # the peak variable's floor and let the LP only fight NEW peaks.
            lb[P_idx] = float(demand_peak_kw_month_to_date)
        # Per-slot energy caps = rated power × slot length (kWh).
        ub[C:C+T] = self.max_charge_rate_kw * dt
        ub[D:D+T] = self.max_discharge_rate_kw * dt
        lb[S:S+T] = self.min_soc_kwh
        ub[S:S+T] = self.max_soc_kwh
        if export_floor_kwh is not None and export_floor_slot:
            # Ad-hoc one-off export/discharge reserve (grid_lens.set_export_floor —
            # "keep at least 50% until 7am Tuesday" ahead of a planned outage). Raises
            # the lower bound for every slot BEFORE the deadline — never lowers it, so
            # this can only tighten the ordinary min_soc_kwh floor, never relax it (a
            # floor below the everyday minimum would make no sense). Slots at/after
            # export_floor_slot keep the plain min_soc_kwh floor, so normal cost-optimal
            # dispatch resumes automatically once the deadline passes — nothing clears
            # this explicitly here, the LP simply stops being constrained by it.
            fslot = min(T, int(export_floor_slot))
            # ⚠ The floor is CLAMPED to what the battery can physically reach, slot by
            # slot, rather than imposed as the user typed it. A floor the battery is
            # already BELOW cannot be satisfied retroactively — nothing can put charge
            # into slot 0 that slot 0's own energy cannot supply — and an unreachable
            # lower bound is not "suboptimal", it is a deterministic INFEASIBLE that
            # throws away the entire solve: deferrable scheduling, rate arbitrage,
            # min-export price, caps, AND the floor itself, all replaced by the greedy
            # fallback which honours none of them. The user asked for MORE reserve and
            # silently got NO optimisation.
            #
            # Found 2026-10-23: a 25%-until-09:00 floor with the battery at 20.4% and
            # the current slot's grid-charge allowance pinned to 0 by the hedge cap
            # (see planner._grid_charge_hedge_cap, fixed in the same change) left slot 0
            # reachable only to 5.731 kWh against a 6.000 kWh floor — infeasible by
            # 269 Wh, for every 2-minute re-solve across a whole morning.
            #
            # So: ramp the reachable ceiling forward from E0 at each slot's genuinely
            # available charge energy (own solar surplus, plus whatever grid import is
            # allowed to fund charging on top of load, capped by the charge rating), and
            # ask for min(floor, reachable). The floor is still honoured the moment it
            # becomes physically attainable — typically within a slot or two — and the
            # LP keeps solving the whole rest of the problem in the meantime.
            #
            # See _floor_reach_ramp for exactly what "reachable" accounts for, and for
            # the one way it is deliberately optimistic.
            ramp = _floor_reach_ramp(
                E0, fslot, solar, load, dt, self.eta, self.max_charge_rate_kw,
                max(self.max_soc_kwh, export_floor_kwh),
                no_grid_charge, grid_charge_cap_kwh,
            )
            for t in range(fslot):
                want = min(export_floor_kwh, ramp[t])
                lb[S+t] = max(lb[S+t], want)
                # A floor above the standing charge ceiling (max_soc_kwh, e.g. an everyday
                # 90% longevity cap) must raise it for this occasion too, same reasoning as
                # charge_target's own ceiling override (FEATURES.md §9a) — otherwise lb > ub
                # for these slots is a direct, deterministic INFEASIBLE rather than merely
                # suboptimal.
                ub[S+t] = max(ub[S+t], want)
            # The ramp is non-decreasing, so ramp[0] is the worst slot: if the floor is
            # short anywhere it is short at the START of the window, which is precisely
            # the reserve the user loses. Counting the short slots says how long for.
            short = sum(1 for r in ramp if r < export_floor_kwh - 1e-6)
            if short:
                _LOGGER.warning(
                    "Export/discharge floor of %.2f kWh is not reachable from the "
                    "battery's current %.2f kWh for the first %d of %d slots in its "
                    "window — holding the most it can actually reach (%.2f kWh at the "
                    "start) instead of making the whole solve infeasible. The floor "
                    "applies in full from slot %d onward.",
                    export_floor_kwh, E0, short, fslot, ramp[0], short,
                )
        for i, dev in enumerate(deferrable_loads):
            # Each device's per-slot draw is capped at its own rated max energy
            # (max_kw × dt), and forced to 0 in slots the device is unavailable.
            mask = dev.get('hour_mask')
            if mask:
                # Mask entries may be fractional (a half-hour-resolution weekly
                # schedule at this LP's hourly resolution: 0.5 = available for half
                # the hour → half the hourly energy cap), so scale rather than gate.
                for t in range(T):
                    ub[(5+i)*T+t] = dev['max_kw'] * dt * float(mask[t])
            else:
                ub[(5+i)*T:(5+i)*T+T] = dev['max_kw'] * dt
            if i in soc_min_slack_idx:
                # Min-SOC mode has no required energy outside its rolling window, and
                # nothing past it tracks the SOC ceiling, so a free def_i there would
                # be an uncapped sink (e.g. for negative-price export). The rolling
                # replan brings those slots into the window long before they're acted on.
                ub[(5+i)*T + track_slots[i]:(5+i)*T + T] = 0.0
            if dev.get('fixed'):
                # "Always run in schedule" (run_mode.py): the mask is a must-run grid,
                # not an allowance — draw is pinned to exactly the cap in every slot
                # (full power where painted, 0 where not). No daily-total row (skipped
                # below): the painted grid IS the day's energy, so the LP only plans
                # the battery and every other device around it.
                lb[(5+i)*T:(5+i)*T+T] = ub[(5+i)*T:(5+i)*T+T]
        for i, idx in bonus_idx.items():
            # Same per-slot availability as def_i, zero outside the bonus window. The
            # shared def_i + bon_i ≤ max_kw·dt·mask row (A_ub, below) keeps the two from
            # jointly exceeding the device's rating.
            mask = deferrable_loads[i].get('hour_mask')
            cap = deferrable_loads[i]['max_kw'] * dt
            ub[idx:idx + T] = 0.0
            for t in range(bonus_slots[i]):
                ub[idx + t] = cap * (float(mask[t]) if mask else 1.0)
        for i, idx in ev_soc_idx.items():
            # lb stays 0 (np.zeros default) — this model never discharges the device, so a
            # floor below 0 is not meaningful. Bounded uniformly across the whole T-length
            # block for simplicity; only the device's own track_slots[i] entries (day 0,
            # or further out under an active ad-hoc charge target) are ever tied to
            # anything by an equality row below, so the rest just float within these
            # bounds, unused.
            #
            # max(..., initial_kwh): the ceiling constrains how much MORE the LP may charge —
            # it must never be allowed to fall below the device's live reading, or the t=0
            # equality row below (ev_soc[i,0] = initial_kwh, unconditional) pins the variable
            # ABOVE its own declared upper bound, which is not "suboptimal", it is a direct,
            # deterministic INFEASIBLE — and not a rare edge case: a device that has crept a
            # touch over its configured ceiling (sensor lag, control-loop overshoot — exactly
            # what CONF_DEFERRABLE_LOAD_SOC_MAX_PERCENT's live cutoff exists to catch, see
            # __init__ notes) is the normal end state once it finishes charging, not a
            # malformed config. The day-0 floor row already clamps its own target to 0 via
            # `headroom = max(0, max_kwh - initial_kwh)` for exactly this case — this just
            # makes the variable's own bound consistent with that, instead of leaving an
            # equality/bound contradiction that fails the ENTIRE horizon (every device,
            # every day) over on solver every tick. Found live 2026-09-13: Wattpilot/XPENG at
            # 86% against an 85% ceiling took the whole LP infeasible, silently dropping every
            # deferrable device's forecast to the greedy fallback's flat zero.
            ub[idx:idx+T] = max(ev_soc_specs[i]['max_kwh'], ev_soc_specs[i]['initial_kwh'])
            if i in soc_min_slack_idx:
                # A forecast drive can project the SOC below 0 on a long horizon with no
                # charging available; that must read as a (priced) shortfall, not as an
                # infeasible solve.
                lb[idx:idx+T] = -np.inf
        for cb2 in credit_blocks:
            ub[cb2["y_idx"]] = 1.0
        # (min-SOC slack: lb 0, ub inf — the defaults — nothing to set.)

        # Equality constraints: T (energy balance) + T (SOC update) + N per
        # non-truncated day (per-device daily totals — truncated days are a ≤ cap
        # in A_ub instead, built further down) + one linking row per capped hour
        # (imp[t] or exp[t] = free tranche + over-cap tranche for that hour).
        n_full_days = n_days - len(truncated_days)
        cap_link_rows = sum(len(cb["hours"]) for cb in cap_blocks)
        # Devices with SOC tracking (ev_soc_idx) get their tracked window pulled OUT of
        # the ordinary per-day equality below (replaced by their own SOC state-update
        # rows further down) — one flat-equality row is displaced for every
        # non-truncated day-chunk the window touches (normally just day 0; further out
        # when an ad-hoc charge target extends track_slots past midnight, see
        # track_slots above). A truncated chunk never contributed an equality row to
        # begin with (it's already a ≤-cap row in A_ub), so it displaces nothing.
        n_ev_soc = len(ev_soc_idx)
        # Calendar days can be irregular length (today is usually short), so this
        # counts actual day_groups each device's tracking window overlaps and are NOT
        # truncated, rather than assuming every day is a uniform slots_per_day long
        # (ceil(track_slots/slots_per_day) only worked under the old positional
        # chunking, where a device's window could only ever touch full-length days).
        displaced_full_day_rows = sum(
            1 for i in ev_soc_idx for key, day_slots in day_groups
            if day_slots and day_slots[0] < track_slots[i] and key not in truncated_days
        )
        # Fixed ("always run in schedule") devices have no daily-total rows at all.
        n_fixed = sum(1 for dev in deferrable_loads if dev.get('fixed'))
        n_eq = (
            2*T + (N - n_fixed) * n_full_days
            - displaced_full_day_rows
            + sum(track_slots.values())
            + cap_link_rows
        )
        A_eq = lil_matrix((n_eq, n))
        b_eq = np.zeros(n_eq)

        for t in range(T):
            # Energy balance: imp + dis - exp - cha = (load + Σ def_i) - solar
            # Including def_i in the balance means the LP naturally chooses the
            # cheapest power source for deferrable loads:
            #   • solar-surplus hours: def_i reduces exp → effective cost = r_exp[t]
            #   • non-solar hours:     def_i increases imp → effective cost = r_imp[t]
            # def_i has zero direct objective cost; it is priced entirely via imp/exp.
            A_eq[t, I+t] =  1.0
            A_eq[t, X+t] = -1.0
            A_eq[t, C+t] = -1.0
            A_eq[t, D+t] =  1.0
            for i in range(N):
                A_eq[t, (5+i)*T+t] = -1.0
            for idx in bonus_idx.values():
                A_eq[t, idx + t] = -1.0
            b_eq[t] = load[t] - solar[t]

            # SOC update
            row = T + t
            A_eq[row, S+t] =  1.0
            A_eq[row, C+t] = -eta
            A_eq[row, D+t] =  1.0 / eta
            if t > 0:
                A_eq[row, S+t-1] = -1.0
                b_eq[row] = 0.0
            else:
                b_eq[row] = E0

        # Per-device, per-day energy total constraints.
        # Device i on day d must consume exactly dev['daily_kwh'] (prorated for
        # partial days), capped at what its availability window can physically
        # deliver in that chunk so a narrow window cannot make the LP infeasible.
        #
        # EXCEPT the horizon's truncated day-chunk (if any): chunks are anchored to
        # horizon start, not midnight, so the final chunk can land entirely outside a
        # device's solar window (e.g. a rolling-horizon solve starting mid-afternoon
        # ends its last day-chunk overnight, with no solar in it at all). Forcing that
        # chunk's prorated total as a hard equality manufactures a "must run overnight"
        # recommendation that has nothing to do with the real optimum — the real
        # opportunity (tomorrow's solar, past this horizon) shows up on the next
        # rolling replan a couple of minutes later. So a truncated chunk gets a ≤ cap
        # (built into A_ub below) instead: the LP may leave it unmet rather than
        # inventing a time to run it. Found live 2026-07-24 (GRIDLENS_CHECKLIST.md) —
        # the advisory card's deferrable timeline showed both devices dumped to full
        # power right at the horizon's last slot, well after their real cheap window.
        daily_ub_specs: list[tuple[list[int], float]] = []
        # The clamp below is silent to the caller by construction — the LP simply
        # solves a smaller target — which makes a too-large daily_kwh (typically a
        # dashboard "today boost") look like the optimizer ignored it. Record every
        # clamp so it can be logged and returned instead. Keyed by device index: one
        # notice per device, from the first full day-chunk that binds.
        clamped: dict[int, dict] = {}
        first_target: dict[int, float] = {}
        ev_day0_target: dict[int, float] = {}  # device idx -> floor kWh (SOC path; see floor_slot)
        ev_day0_requested: dict[int, float] = {}  # device idx -> UN-clamped floor target (SOC path)
        eq_row = 2 * T
        today_day_key = day_groups[0][0] if day_groups else None
        for i, dev in enumerate(deferrable_loads):
            if dev.get('fixed'):
                continue  # pinned by its bounds — see the lb/ub loop above
            mask = dev.get('hour_mask')
            for day_key, slots in day_groups:
                # SOC-tracked devices (ev_soc_idx) have every day-chunk their tracked
                # window touches handled entirely below by their own state variable +
                # floor row — never by this flat equality/cap, or the two would fight
                # (this one has no notion of the device's live headroom under its
                # configured ceiling, and could force it past that ceiling).
                if i in ev_soc_idx and slots and slots[0] < track_slots[i]:
                    continue
                # Fraction-aware: a 0.5-masked slot contributes half a slot of
                # deliverable capacity (see the ub scaling above).
                avail_slots = (
                    sum(float(mask[t]) for t in slots) if mask else float(len(slots))
                )
                if i in soc_min_slack_idx:
                    requested = 0.0
                elif day_key == today_day_key:
                    requested = _day0_target_kwh(
                        dev['daily_kwh'], len(slots) / slots_per_day,
                        dev.get('consumed_today_kwh'),
                    )
                else:
                    requested = dev['daily_kwh'] * len(slots) / slots_per_day
                deliverable = avail_slots * dev['max_kw'] * dt
                target = min(requested, deliverable)
                # Truncated chunks are a ≤ cap, not an equality (see above), so falling
                # short there is by design and not worth reporting as a lost target.
                if day_key not in truncated_days:
                    first_target.setdefault(i, target)
                    if requested - deliverable > 1e-6 and i not in clamped:
                        clamped[i] = {
                            'name': dev.get('name') or f"device {i}",
                            'sensor_id': dev.get('sensor_id'),
                            'requested_kwh': requested,
                            'deliverable_kwh': deliverable,
                            'available_hours': avail_slots * dt,
                            'max_kw': dev['max_kw'],
                        }
                cols = [(5 + i) * T + t for t in slots]
                if day_key in truncated_days:
                    daily_ub_specs.append((cols, target))
                else:
                    for col in cols:
                        A_eq[eq_row, col] = 1.0
                    b_eq[eq_row] = target
                    eq_row += 1

        # SOC-tracked devices' floor: how much each must have charged by its own
        # floor_slot (day0_slots/midnight with no active target; the target's own slot
        # otherwise — see track_slots/floor_slot above). One pass per device rather than
        # per day-chunk, since the window can now span more than one day-chunk.
        for i in ev_soc_idx:
            dev = deferrable_loads[i]
            spec = ev_soc_specs[i]
            fslot = floor_slot[i]
            mask = dev.get('hour_mask')
            avail = sum(float(mask[t]) for t in range(fslot)) if mask else float(fslot)
            deliverable = avail * dev['max_kw'] * dt
            target_percent = dev.get('charge_target_percent')
            target_slot = dev.get('charge_target_slot')
            has_target = bool(target_percent) and target_slot is not None and int(target_slot) > 0
            if has_target:
                gap_kwh = max(
                    0.0,
                    (float(target_percent) - spec['initial_percent']) / 100.0 * spec['capacity_kwh'],
                )
                requested = gap_kwh / spec['eta']
            elif i in soc_min_slack_idx:
                # Min-SOC mode's requirement lives in its per-slot SOC-floor rows (A_ub,
                # below), which see the forecast driving draw — not in this cumulative
                # floor, which can't.
                requested = 0.0
            else:
                # fslot here IS today's remaining slots (floor_slot's own
                # docstring), so this is always the day-0 case.
                requested = _day0_target_kwh(
                    dev['daily_kwh'], fslot / slots_per_day, dev.get('consumed_today_kwh'),
                )
            headroom = max(0.0, spec['max_kwh'] - spec['initial_kwh']) / spec['eta']
            ev_target = min(requested, deliverable, headroom)
            ev_day0_target[i] = ev_target
            ev_day0_requested[i] = requested
            first_target.setdefault(i, ev_target)
            if requested - ev_target > 1e-6:
                if headroom < min(requested, deliverable):
                    reason = 'soc_ceiling'
                elif has_target or i in soc_min_slack_idx:
                    reason = 'deadline_infeasible'
                else:
                    reason = 'availability_window'
                clamped[i] = {
                    'name': dev.get('name') or f"device {i}",
                    'sensor_id': dev.get('sensor_id'),
                    'requested_kwh': requested,
                    'deliverable_kwh': min(deliverable, headroom),
                    'available_hours': avail * dt,
                    'max_kw': dev['max_kw'],
                    'reason': reason,
                }

        # SOC state-update equality rows for each SOC-tracked device, across its own
        # track_slots window (day 0 only with no active target; further out — even into
        # day 1+ — when an ad-hoc charge target's deadline extends past midnight):
        #   ev_soc[i,0] = initial_kwh_i                          (t = 0)
        #   ev_soc[i,t] = ev_soc[i,t-1] + eta_i · def_i[t]        (t = 1 .. track_slots[i]-1)
        # Structurally caps charge at the configured ceiling via the ub bound set above —
        # the floor row below (A_ub) is the only thing that can still force charging.
        for i, idx in ev_soc_idx.items():
            spec = ev_soc_specs[i]
            def_col0 = (5 + i) * T
            drain = spec.get('drain')
            for t in range(track_slots[i]):
                A_eq[eq_row, idx + t] = 1.0
                if t == 0:
                    b_eq[eq_row] = spec['initial_kwh']
                    if i in soc_min_slack_idx:
                        # Min-SOC mode counts slot 0's draw (unlike the quirk below):
                        # its floor is driven by these rows, and slot 0 is the only
                        # slot live control acts on — leaving it out would make every
                        # replan push the charge one slot later, forever.
                        A_eq[eq_row, def_col0] = -spec['eta']
                        b_eq[eq_row] -= drain[0]
                    # Slot 0's draw must count toward the ceiling too — slot 0 is the
                    # slot control acts on right now. (def_i[0] is still left out of
                    # this row, a pre-existing quirk tracked in OPEN_ITEMS.md; the
                    # bonus doesn't inherit it.)
                    if i in bonus_idx:
                        A_eq[eq_row, bonus_idx[i]] = -spec['eta']
                else:
                    A_eq[eq_row, idx + t - 1] = -1.0
                    A_eq[eq_row, def_col0 + t] = -spec['eta']
                    if i in bonus_idx:
                        A_eq[eq_row, bonus_idx[i] + t] = -spec['eta']
                    b_eq[eq_row] = -drain[t] if drain else 0.0
                eq_row += 1

        # Cap-tranche linking: imp[t] (or exp[t]) = free[t] + over[t] for every hour
        # inside a capped-rate window, so the tranche split always matches the total
        # grid flow already constrained everywhere else (energy balance, big-M, demand
        # window, no-grid-charge).
        row = eq_row
        for cb in cap_blocks:
            base = I if cb["direction"] == "import" else X
            for j, t in enumerate(cb["hours"]):
                A_eq[row, base + t] = 1.0
                A_eq[row, cb["free_idx0"] + j] = -1.0
                A_eq[row, cb["over_idx0"] + j] = -1.0
                b_eq[row] = 0.0
                row += 1

        # Terminal SOC: the battery must end the window at least as full as it
        # started, so its initial charge is a loan, not free energy.  Clamped to
        # the SOC bounds in case the reported initial SOC lies outside them.
        # linprog uses A_ub x ≤ b_ub, so encode soc[T-1] ≥ E_end as -soc[T-1] ≤ -E_end.
        # This HARD floor is used for plan comparison; in soft-terminal mode it is dropped
        # entirely (the SOC lower bound lb[S:S+T]=min_soc_kwh still keeps soc[T-1] ≥ min_soc)
        # and terminal energy is valued in the objective instead (see soft_terminal above).
        E_end = min(max(E0, self.min_soc_kwh), self.max_soc_kwh)
        term_rows = 0 if soft_terminal else 1
        # Row 0 (when present) is the terminal-SOC bound. When a demand charge is active, add
        # one row per demand-window hour: import[t] - P ≤ 0  (P ≥ every in-window import).
        demand_hours = [t for t in range(T) if demand_window_mask[t]] if demand_active else []
        # no_grid_charge adds T rows forbidding grid import from charging the battery:
        # imp[t] - Σ def_i[t] ≤ load[t]  ⇒  grid may cover house load + deferrable devices,
        # but any battery charge must come from solar surplus only.
        ngc_rows = T if no_grid_charge else 0
        # grid_charge_cap_kwh generalises the above to a per-slot allowance instead
        # of a uniform zero: imp[t] - Σdef_i[t] <= load[t] + cap[t], one row per
        # FINITELY-capped slot (an inf entry is unrestricted — no row needed, same
        # as the slot being absent). Skipped entirely when no_grid_charge is already
        # forbidding grid-charging outright (that's strictly tighter everywhere).
        gcc_slots = (
            [] if no_grid_charge or not grid_charge_cap_kwh else
            [t for t in range(T) if grid_charge_cap_kwh[t] < float("inf")]
        )
        # Cumulative cap rows. A STRICT cap is one row per (cap window, calendar
        # day) — Σ free[j] over that day's hours ≤ daily_cap_kwh — using the same
        # slots_per_day chunking as the deferrable-load daily totals above.
        #
        # A POOLED cap (cap_application='pooled') is settled over the retailer's
        # whole billing period, so within this horizon it is ONE row across every
        # slot of the window, with the allowance scaled by the days the horizon
        # actually covers. That is strictly more permissive than the per-day form
        # and uses fewer rows, which is the point: a quiet morning can fund a
        # heavy afternoon, exactly as GloBird and EnergyAustralia describe.
        #
        # ⚠ APPROXIMATION. The horizon is 24-48h, not a billing period, so this
        # pools over the horizon rather than the real month. It cannot bank
        # allowance from last week. It is strictly closer to the truth than
        # treating a pooled cap as strict — which understates the plan every
        # day — but it is not exact, and a plan whose value depends on pooling
        # across weeks will still be undervalued here.
        cap_day_groups = []
        for cb in cap_blocks:
            if cb.get("cap_application") == "pooled":
                horizon_days = max(1.0, len(cb["hours"]) and T / slots_per_day)
                cap_day_groups.append(
                    (cb, list(range(len(cb["hours"]))), horizon_days))
                continue
            days: dict[int, list[int]] = {}
            for j, t in enumerate(cb["hours"]):
                days.setdefault(t // slots_per_day, []).append(j)
            for js in days.values():
                cap_day_groups.append((cb, js, 1.0))
        # One big-M row per masked slot of each credit-day: imp[t] <= threshold
        # when y=1 (imp[t] + M*y <= threshold + M; y=0 relaxes it to imp[t] <= M,
        # already the physical ceiling everywhere else). threshold_kwh is a
        # $/kWh-style RATE ("0.03 kWh/hour" per GloBird's fact sheet), so it's
        # scaled by dt to a per-slot energy cap — same convention as
        # deferrable devices' max_kw * dt above (matters because slot length
        # varies: 30-min slots here, vs the 1-hour slots the plan's fact sheet
        # language assumes).
        credit_rows = sum(len(cb2["hours"]) for cb2 in credit_blocks)
        bonus_rows = sum(bonus_slots.values())
        n_ub = (
            term_rows + len(demand_hours) + ngc_rows + len(gcc_slots) + len(cap_day_groups)
            + credit_rows + len(daily_ub_specs) + n_ev_soc + bonus_rows
            + sum(T - ev_soc_specs[i]['min_grace'] for i in soc_min_slack_idx)
        )
        A_ub = lil_matrix((n_ub, n)) if n_ub else None
        b_ub = np.zeros(n_ub) if n_ub else None
        r = 0
        if not soft_terminal:
            A_ub[0, S+T-1] = -1.0
            b_ub[0] = -E_end
            r = 1
        for cols, b_val in daily_ub_specs:
            for col in cols:
                A_ub[r, col] = 1.0
            b_ub[r] = b_val
            r += 1
        # SOC-tracked devices' floor: Σ def_i[t] (t in [0, floor_slot[i])) >= ev_day0_target[i]
        # — "charge at least what's needed by the device's own floor slot, clamped to what
        # real headroom under its (possibly target-raised) ceiling allows" (see the
        # per-device floor computation above). Encoded as -Σ def_i[t] <= -target for
        # linprog's A_ub·x <= b_ub form.
        for i in ev_soc_idx:
            def_col0 = (5 + i) * T
            for t in range(floor_slot[i]):
                A_ub[r, def_col0 + t] = -1.0
            b_ub[r] = -ev_day0_target.get(i, 0.0)
            r += 1
        # Min-SOC floor: ev_soc[t] + shortfall >= min_kwh for every slot from the recovery
        # grace on. ONE shortfall variable per device (the worst dip), priced at
        # soc_min_value $/kWh — so the plan pays at most that much per kWh to hold the
        # minimum, and is free to wait for cheaper/sunnier slots as long as the projected
        # SOC (after the forecast driving draw) never dips below it.
        for i, sidx in soc_min_slack_idx.items():
            spec = ev_soc_specs[i]
            min_kwh = spec['capacity_kwh'] * spec['min_percent'] / 100.0
            idx = ev_soc_idx[i]
            for t in range(spec['min_grace'], T):
                A_ub[r, idx + t] = -1.0
                A_ub[r, sidx] = -1.0
                b_ub[r] = -min_kwh
                r += 1
        for t in demand_hours:
            # P is peak kW; import[t] is energy per slot → power = energy / dt.
            A_ub[r, I+t]   =  1.0 / dt
            A_ub[r, P_idx] = -1.0
            r += 1
        if no_grid_charge:
            for t in range(T):
                A_ub[r, I+t] = 1.0
                for i in range(N):
                    A_ub[r, (5 + i) * T + t] = -1.0
                for idx in bonus_idx.values():
                    A_ub[r, idx + t] = -1.0
                b_ub[r] = load[t]
                r += 1
        for t in gcc_slots:
            A_ub[r, I+t] = 1.0
            for i in range(N):
                A_ub[r, (5 + i) * T + t] = -1.0
            for idx in bonus_idx.values():
                A_ub[r, idx + t] = -1.0
            b_ub[r] = load[t] + grid_charge_cap_kwh[t]
            r += 1
        # Bonus shares the device's rating with its planned draw: def_i + bon_i ≤ cap.
        for i, idx in bonus_idx.items():
            mask = deferrable_loads[i].get('hour_mask')
            cap = deferrable_loads[i]['max_kw'] * dt
            for t in range(bonus_slots[i]):
                A_ub[r, (5 + i) * T + t] = 1.0
                A_ub[r, idx + t] = 1.0
                b_ub[r] = cap * (float(mask[t]) if mask else 1.0)
                r += 1
        for cb, js, n_days in cap_day_groups:
            for j in js:
                A_ub[r, cb["free_idx0"] + j] = 1.0
            b_ub[r] = cb["daily_cap_kwh"] * n_days
            r += 1
        for cb2 in credit_blocks:
            for t in cb2["hours"]:
                A_ub[r, I+t] = 1.0
                A_ub[r, cb2["y_idx"]] = M
                b_ub[r] = cb2["threshold_kwh"] * dt + M
                r += 1

        # A conditional credit needs an integer y[credit,day] ∈ {0,1} — the plain
        # LP path (linprog, used for every other plan) can't express that, so
        # this switches to scipy.optimize.milp (same HiGHS backend, mixed
        # integer/continuous) only when credit_blocks is non-empty. Every other
        # plan takes the linprog path exactly as before.
        if credit_blocks:
            from scipy.optimize import milp, LinearConstraint, Bounds
            integrality = np.zeros(n)
            for cb2 in credit_blocks:
                integrality[cb2["y_idx"]] = 1
            constraints = [LinearConstraint(A_eq.tocsr(), b_eq, b_eq)]
            if A_ub is not None:
                constraints.append(LinearConstraint(A_ub.tocsr(), -np.inf, b_ub))
            result = milp(c_obj, constraints=constraints, integrality=integrality,
                         bounds=Bounds(lb, ub), options={'time_limit': 30.0})
            solver_label = 'lp/scipy-milp'
        else:
            result = linprog(c_obj,
                             A_ub=(A_ub.tocsr() if A_ub is not None else None),
                             b_ub=b_ub,
                             A_eq=A_eq.tocsr(), b_eq=b_eq,
                             bounds=list(zip(lb.tolist(), ub.tolist())),
                             method='highs', options={'time_limit': 30.0})
            solver_label = 'lp/scipy'

        if result.status not in (0, 1):
            raise RuntimeError(f"scipy solve status {result.status}: {result.message}")

        x = result.x
        soc_vals = x[S:S+T]
        schedule = []
        total_import_kwh = total_export_kwh = 0.0
        total_import_cost = total_export_credit = 0.0

        # Per-hour tranche split for capped hours, keyed by hour: (free_kwh, over_kwh,
        # free_rate, over_rate). Used below to report the true blended cost/rate instead
        # of the flat r_imp[t]/r_exp[t] (which only reflects the free-tier rate).
        import_tranche = {}
        export_tranche = {}
        for cb in cap_blocks:
            rates = r_imp if cb["direction"] == "import" else r_exp
            target = import_tranche if cb["direction"] == "import" else export_tranche
            for j, t in enumerate(cb["hours"]):
                free_val = max(0.0, x[cb["free_idx0"] + j])
                over_val = max(0.0, x[cb["over_idx0"] + j])
                target[t] = (free_val, over_val, rates[t], cb["rate_after_cap"])

        for t in range(T):
            i_raw = max(0.0, x[I+t])
            e = max(0.0, x[X+t])
            # Sum across all devices for this hour (for schedule display only)
            deferred = sum(max(0.0, x[(5+i)*T+t]) for i in range(N))
            # Bonus draw is real device consumption, so it counts toward the slot's
            # deferrable total — keeps import - export = load + deferrable + charge -
            # discharge - solar balanced for every downstream reader (_grid_charge_w).
            bonus_per_device = [
                max(0.0, x[bonus_idx[ii] + t]) if ii in bonus_idx else 0.0 for ii in range(N)
            ]
            deferred += sum(bonus_per_device)
            # i_raw already reflects all grid import (including deferrable shortfall
            # when solar is insufficient) because def_i is in the energy balance.
            i = i_raw
            # Net out simultaneous import/export
            if i > 1e-6 and e > 1e-6:
                net = i - e
                i, e = (net, 0.0) if net >= 0 else (0.0, -net)
            ch = max(0.0, x[C+t])
            di = max(0.0, x[D+t])
            # soc_vals[t] is the SOC AFTER this slot's charge/discharge (see the SOC-update
            # equality row above: S[t] = S[t-1] + eta*C[t] - D[t]/eta, i.e. S[t] is an
            # end-of-slot state). Every consumer of this schedule (DispatchInterval,
            # AdvisoryPlanner's trajectory row, the SOC/Power chart cards) treats
            # 'soc_percent' as the SOC AT THE START of slot t — using soc_vals[t] directly
            # made slot 0 report the battery's state ~30min in the future instead of "now",
            # producing a large, spurious jump against the live SOC reading at t=0 (found
            # 2026-09-24: initial_soc_percent 65.4% vs trajectory[0].soc_percent 80.3% in the
            # SAME plan). The prior slot's end-state is this slot's start-state; for t=0
            # that's E0, the live SOC the LP was actually seeded with.
            so_start = E0 if t == 0 else soc_vals[t-1]
            so = max(self.min_soc_kwh, min(self.max_soc_kwh, so_start))

            # Capped hours: cost/rate come from the tranche split (pre-netting values —
            # more accurate than post-net flat-rate multiplication, and the only way to
            # correctly price an hour where the day's cap boundary falls mid-hour).
            imp_free = imp_over = exp_free = exp_over = 0.0
            imp_free_rate = imp_over_rate = exp_free_rate = exp_over_rate = 0.0
            if t in import_tranche:
                imp_free, imp_over, imp_free_rate, imp_over_rate = import_tranche[t]
                ic = imp_free * imp_free_rate + imp_over * imp_over_rate
                imp_rate_out = ic / (imp_free + imp_over) if (imp_free + imp_over) > 1e-9 else imp_free_rate
            else:
                ic = i * r_imp[t]
                imp_rate_out = r_imp[t]
            if t in export_tranche:
                exp_free, exp_over, exp_free_rate, exp_over_rate = export_tranche[t]
                ec = exp_free * exp_free_rate + exp_over * exp_over_rate
                exp_rate_out = ec / (exp_free + exp_over) if (exp_free + exp_over) > 1e-9 else exp_free_rate
            else:
                ec = e * r_exp[t]
                exp_rate_out = r_exp[t]

            total_import_kwh   += i;  total_export_kwh    += e
            total_import_cost  += ic; total_export_credit += ec
            schedule.append({
                'hour': t, 'solar_kwh': solar[t], 'load_kwh': load[t],
                'charge_kwh': ch, 'discharge_kwh': di,
                'import_kwh': i, 'export_kwh': e,
                'deferrable_kwh': deferred,
                'deferrable_per_device': [max(0.0, x[(5+ii)*T+t]) for ii in range(N)],
                'bonus_per_device': bonus_per_device,
                'soc_percent': so / self.capacity_kwh * 100.0,
                'import_rate': imp_rate_out, 'export_rate': exp_rate_out,
                'import_cost': ic, 'export_credit': ec,
                'import_cap_free_kwh': imp_free, 'import_cap_over_kwh': imp_over,
                'import_cap_free_rate': imp_free_rate, 'import_cap_over_rate': imp_over_rate,
                'export_cap_free_kwh': exp_free, 'export_cap_over_kwh': exp_over,
                'export_cap_free_rate': exp_free_rate, 'export_cap_over_rate': exp_over_rate,
            })

        # Consolidation moves def_i between slots. It used to be skipped outright whenever
        # any device had a bonus solve active (def_i could be reshuffled into a slot bon_i
        # already occupied, pushing the pair past the device's rating) — fixed 2026-11-01
        # by making _slot_marginal_tiers treat each slot's bonus as capacity already
        # spoken for (see its docstring), so this can now run unconditionally.
        if N:
            protected_hours = (
                set(demand_hours)
                | {t for cb in cap_blocks for t in cb["hours"]}
                | {t for cb2 in credit_blocks for t in cb2["hours"]}
            )
            consolidate_deferrable_schedule(
                schedule, deferrable_loads, dt=dt, slots_per_day=slots_per_day,
                protected_hours=protected_hours, floor_slot=floor_slot,
                slot_day_index=slot_day_index,
            )
            total_import_kwh = sum(r['import_kwh'] for r in schedule)
            total_export_kwh = sum(r['export_kwh'] for r in schedule)
            total_import_cost = sum(r['import_cost'] for r in schedule)
            total_export_credit = sum(r['export_credit'] for r in schedule)

        # Per-slot predicted SOC for each SOC-tracked device, integrated from the FINAL
        # (post-consolidation) per-device energy so the curve a card plots lines up with the
        # deferrable bars drawn beside it — reading x[ev_soc_idx+t] straight would give the
        # pre-consolidation trajectory instead. Bounded by the device's own track_slots
        # window (day 0 only with no active target, further out for an ad-hoc charge
        # target): past that point the device is back on the flat daily_kwh mechanism,
        # which has no notion of the ceiling and would walk SOC past 100%. Keyed by device
        # index (sparse — only SOC-tracked devices).
        for i, spec in ev_soc_specs.items():
            soc_kwh = spec['initial_kwh']
            tslots = track_slots.get(i, day0_slots)
            for t in range(min(tslots, len(schedule))):
                row = schedule[t]
                # Report START-of-slot SOC (soc_kwh before this slot's charge is applied),
                # same fix as so_start above — the previous version stored the post-charge
                # value under slot t, one slot ahead of what it actually represents.
                row.setdefault('deferrable_soc_percent', {})[i] = round(
                    soc_kwh / spec['capacity_kwh'] * 100.0, 2
                )
                per_dev = row.get('deferrable_per_device') or []
                e = per_dev[i] if i < len(per_dev) else 0.0
                # Plus the LP-bonus draw: the LP's own SOC equality already credits it
                # (A_eq bonus_idx terms above), so leaving it out here drew the curve
                # sagging straight through a bonus-only charge block (2026-12-19).
                bon = row.get('bonus_per_device') or []
                e += bon[i] if i < len(bon) else 0.0
                soc_kwh = min(spec['max_kwh'], soc_kwh + spec['eta'] * e)
                if spec.get('drain'):
                    # Min-SOC mode: the planned curve includes the forecast drive, so the
                    # dashed line shows the dip the floor is protecting against.
                    soc_kwh = max(0.0, soc_kwh - spec['drain'][t])

        # Show the EFFECTIVE (post-clamp) target, not just the requested one — the
        # unqualified requested figure made a window-clamped boost look like it had
        # been applied in full.
        _LOGGER.warning(
            "%s solved %d hours, %d deferrable devices %s, status=%s",
            solver_label, T, N,
            [
                f"{d['daily_kwh']:.1f}kWh/d@{d['max_kw']}kW"
                if first_target.get(i, d['daily_kwh']) >= d['daily_kwh'] - 1e-6
                else f"{d['daily_kwh']:.1f}→{first_target[i]:.1f}kWh/d@{d['max_kw']}kW"
                for i, d in enumerate(deferrable_loads)
            ],
            result.status,
        )
        for c in clamped.values():
            if c.get('reason') == 'soc_ceiling':
                _LOGGER.warning(
                    "Deferrable '%s': daily target %.1f kWh reduced to %.1f kWh — already "
                    "close enough to its configured SOC ceiling that the full target would "
                    "overcharge it. The freed %.1f kWh is available for other deferrable "
                    "loads or export instead.",
                    c['name'], c['requested_kwh'], c['deliverable_kwh'],
                    c['requested_kwh'] - c['deliverable_kwh'],
                )
            elif c.get('reason') == 'deadline_infeasible':
                _LOGGER.warning(
                    "Deferrable '%s': ad-hoc charge target needs %.1f kWh but only %.1f kWh "
                    "is reachable before its deadline (%.1f allowed hours @ %.1f kW) — it "
                    "will fall %.1f kWh short. Set an earlier target percent or a later "
                    "deadline, or widen the device's weekly schedule, for the full target "
                    "to be met in time.",
                    c['name'], c['requested_kwh'], c['deliverable_kwh'],
                    c['available_hours'], c['max_kw'],
                    c['requested_kwh'] - c['deliverable_kwh'],
                )
            else:
                _LOGGER.warning(
                    "Deferrable '%s': daily target %.1f kWh exceeds what its availability "
                    "window can deliver in this 24h chunk — only %.1f kWh is schedulable "
                    "(%.1f allowed hours @ %.1f kW), so %.1f kWh is being dropped. Widen "
                    "the device's weekly schedule for a larger target to take effect.",
                    c['name'], c['requested_kwh'], c['deliverable_kwh'],
                    c['available_hours'], c['max_kw'],
                    c['requested_kwh'] - c['deliverable_kwh'],
                )
        if min_export_price > 0:
            floored_hours = sum(1 for r in r_exp if r < min_export_price)
            _LOGGER.warning(
                "min export price floor: $%.3f/kWh, %d/%d hours below floor "
                "(unrewarded in objective, still export if nothing else absorbs surplus)",
                min_export_price, floored_hours, T,
            )
        conditional_credit_totals: dict = {}
        for cb2 in credit_blocks:
            earned = x[cb2["y_idx"]] > 0.5
            entry = conditional_credit_totals.setdefault(cb2["label"], {
                "days_earned": 0, "days_total": 0, "amount": 0.0,
                "amount_per_day": cb2["amount_per_day"],
            })
            entry["days_total"] += 1
            if earned:
                entry["days_earned"] += 1
                entry["amount"] += cb2["amount_per_day"]
        if credit_blocks:
            _LOGGER.warning("conditional credits: %s", conditional_credit_totals)
        if cap_blocks:
            for cb in cap_blocks:
                target = import_tranche if cb["direction"] == "import" else export_tranche
                free_total = sum(v[0] for t, v in target.items() if t in cb["hours"])
                over_total = sum(v[1] for t, v in target.items() if t in cb["hours"])
                # Report the constraint rows this block actually produced, not
                # just its inputs. A pooled cap collapses to ONE row spanning the
                # horizon while a strict cap gets one per calendar day, and until
                # now that difference was invisible at runtime — provable by unit
                # test, but not observable on a live solve, which is exactly the
                # kind of gap that lets a wiring mistake sit unnoticed.
                rows = [(js, nd) for cb2, js, nd in cap_day_groups if cb2 is cb]
                budget = sum(cb["daily_cap_kwh"] * nd for _, nd in rows)
                _LOGGER.warning(
                    "cap block %s: %d hours, daily_cap=%.1f, rate_after_cap=%.3f, "
                    "free=%.2fkWh, over_cap=%.2fkWh | %s: %d constraint row(s), "
                    "%.1fkWh budget over the horizon",
                    cb["direction"], len(cb["hours"]), cb["daily_cap_kwh"],
                    cb["rate_after_cap"], free_total, over_total,
                    cb.get("cap_application", "strict"), len(rows), budget,
                )
        # Per SOC-tracked device: how its tracked window actually played out, for the
        # dashboard/advisory card to show alongside the plain deferrable-device figures
        # (see ev_soc_idx above). Window is day 0 only unless an ad-hoc charge target
        # extended it (track_slots/floor_slot above).
        ev_soc_status = []
        for i, idx in ev_soc_idx.items():
            spec = ev_soc_specs[i]
            dev = deferrable_loads[i]
            tslots = track_slots.get(i, day0_slots)
            final_kwh = max(0.0, x[idx + tslots - 1])
            day0_charge = sum(max(0.0, x[(5 + i) * T + t]) for t in range(tslots))
            # The un-clamped floor target (a typical day's charge, from the 14-day average
            # or a Today Boost — or the ad-hoc target's SOC gap, if one is active) vs what
            # actually fit under the ceiling. soc_limited is the flag both cards key off:
            # the device reached its configured ceiling AND we wanted to put more in.
            # unmet_kwh is that shortfall (plug-side kWh); target_percent is where SOC
            # would have landed without the ceiling, which the power chart shades the gap
            # up to.
            requested_kwh = ev_day0_requested.get(i, day0_charge)
            unmet_kwh = max(0.0, requested_kwh - day0_charge)
            ceiling_hit = final_kwh >= spec['max_kwh'] - 1e-6
            soc_limited = bool(ceiling_hit and unmet_kwh > 1e-3)
            target_percent = min(
                100.0,
                spec['initial_percent']
                + requested_kwh * spec['eta'] / spec['capacity_kwh'] * 100.0,
            )
            has_target = bool(dev.get('charge_target_percent')) and dev.get('charge_target_slot')
            ev_soc_status.append({
                'name': dev.get('name') or f"device {i}",
                'sensor_id': dev.get('sensor_id'),
                'capacity_kwh': spec['capacity_kwh'],
                'initial_percent': spec['initial_percent'],
                'max_percent': spec['max_percent'],
                'day0_final_percent': final_kwh / spec['capacity_kwh'] * 100.0,
                'day0_charge_kwh': day0_charge,
                'target_kwh': requested_kwh,
                'target_percent': target_percent,
                'unmet_kwh': unmet_kwh,
                'soc_limited': soc_limited,
                # True when this status reflects an ad-hoc grid_lens.set_charge_target
                # deadline rather than the plain day-0 ceiling/Today-Boost mechanism.
                'charge_target_active': bool(has_target),
                # Long-term minimum SOC mode (soc_min.py): the floor above is only the
                # gap below min_percent, recovered within the rolling window, and
                # soft — min_shortfall_kwh is what the plan chose NOT to buy at
                # soc_min_value $/kWh (0 when the minimum is met).
                'min_percent': spec.get('min_percent', 0.0),
                # Where the forecast driving draw came from ('soc_history' = learned
                # from the car's SOC sensor; 'charge_energy' = 14-day charge average
                # spread over the schedule's away slots) and its size, for checking.
                'drain_source': spec.get('drain_source'),
                'drain_kwh_horizon': round(sum(spec.get('drain') or []), 3),
                'min_shortfall_kwh': (
                    max(0.0, float(x[soc_min_slack_idx[i]])) / spec['eta']  # plug-side kWh
                    if i in soc_min_slack_idx else 0.0
                ),
            })

        return {
            'schedule':            schedule,
            'total_import_kwh':    total_import_kwh,
            'total_export_kwh':    total_export_kwh,
            'total_import_cost':   total_import_cost,
            'total_export_credit': total_export_credit,
            'net_cost':            total_import_cost - total_export_credit,
            'final_soc_percent':   max(0.0, soc_vals[T-1]) / self.capacity_kwh * 100.0,
            'demand_peak_kw':      (max(0.0, x[P_idx]) if demand_active else None),
            # The peak already locked in for this billing period before the
            # horizon (0 on the plan-comparison path). Lets a caller tell a
            # genuinely-new peak from one the LP could not have avoided.
            'demand_peak_kw_prior': (float(demand_peak_kw_month_to_date)
                                     if demand_active else None),
            'conditional_credits': conditional_credit_totals,
            # Per-device notices where a daily target had to be reduced to what the
            # device's availability window can physically deliver — surfaced on the
            # dashboard so a boost that can't fit doesn't just silently do nothing.
            'deferrable_clamped':  list(clamped.values()),
            # Day-0 SOC ceiling status per tracked device (see ev_soc_idx above) — empty
            # unless at least one deferrable load has soc_capacity_kwh + a live reading.
            'ev_soc_status':       ev_soc_status,
            'solver':              solver_label,
        }

    # ---- PuLP/CBC (last resort before greedy; needs an external CBC binary) ----

    def _lp_pulp(self, solar, load, r_imp, r_exp, E0, T, deferrable_loads=None):
        """Battery-only MILP. **Models no deferrable loads** despite the argument, nor
        demand charges, caps, credits, min-export price or soft terminal SOC —
        _lp_optimize refuses to reach here when any of those are present. The argument
        is kept only to size the import big-M."""
        import pulp

        prob = pulp.LpProblem("battery", pulp.LpMinimize)
        eta = self.eta
        M = _import_bound(load, solar, deferrable_loads, 1.0,
                          self.max_charge_rate_kw, self.max_discharge_rate_kw)

        P_imp = [pulp.LpVariable(f"imp_{t}", lowBound=0) for t in range(T)]
        P_exp = [pulp.LpVariable(f"exp_{t}", lowBound=0) for t in range(T)]
        P_cha = [pulp.LpVariable(f"cha_{t}", 0, self.max_charge_rate_kw) for t in range(T)]
        P_dis = [pulp.LpVariable(f"dis_{t}", 0, self.max_discharge_rate_kw) for t in range(T)]
        E_bat = [pulp.LpVariable(f"soc_{t}", self.min_soc_kwh, self.max_soc_kwh) for t in range(T)]
        z     = [pulp.LpVariable(f"z_{t}", cat='Binary') for t in range(T)]

        prob += pulp.lpSum(r_imp[t]*P_imp[t] - r_exp[t]*P_exp[t] for t in range(T))

        for t in range(T):
            prob += P_imp[t] + solar[t] + P_dis[t] == load[t] + P_cha[t] + P_exp[t]
            E_prev = E0 if t == 0 else E_bat[t-1]
            prob += E_bat[t] == E_prev + eta*P_cha[t] - P_dis[t]/eta
            # Mutual exclusivity: import and export cannot both be non-zero
            prob += P_imp[t] <= M * z[t]
            prob += P_exp[t] <= M * (1 - z[t])

        # Terminal SOC: battery must end no emptier than it started.
        prob += E_bat[T-1] >= min(max(E0, self.min_soc_kwh), self.max_soc_kwh)

        status = prob.solve(pulp.PULP_CBC_CMD(msg=0, timeLimit=120))
        if pulp.LpStatus[status] not in ("Optimal", "Feasible"):
            raise RuntimeError(f"PuLP/CBC status: {pulp.LpStatus[status]}")

        def v(var):
            val = pulp.value(var)
            return max(0.0, val) if val is not None else 0.0

        _LOGGER.info("PuLP/CBC MILP solved %d hours", T)
        return self._build_result_from_arrays(
            T, solar, load, r_imp, r_exp,
            imp=[v(P_imp[t]) for t in range(T)],
            exp=[v(P_exp[t]) for t in range(T)],
            cha=[v(P_cha[t]) for t in range(T)],
            dis=[v(P_dis[t]) for t in range(T)],
            soc=[v(E_bat[t]) for t in range(T)],
            E0=E0,
            solver="milp/cbc",
        )

    def _build_result_from_arrays(self, T, solar, load, r_imp, r_exp,
                                   imp, exp, cha, dis, soc, E0, solver):
        schedule = []
        total_import_kwh = total_export_kwh = 0.0
        total_import_cost = total_export_credit = 0.0

        for t in range(T):
            i, e, c, d = (max(0.0, x) for x in (imp[t], exp[t], cha[t], dis[t]))
            # soc[t] is the SOC AFTER slot t (see E_bat's constraint in _lp_pulp above) —
            # the schedule row for slot t needs its START-of-slot SOC instead, same fix as
            # _lp_scipy's so_start (see that docstring for why). soc[t-1] is slot t's start;
            # for t=0 that's E0, the live SOC the LP was seeded with.
            s = max(0.0, E0 if t == 0 else soc[t-1])
            ic = i * r_imp[t]
            ec = e * r_exp[t]
            total_import_kwh   += i;  total_export_kwh    += e
            total_import_cost  += ic; total_export_credit += ec
            schedule.append({
                'hour': t, 'solar_kwh': solar[t], 'load_kwh': load[t],
                'charge_kwh': c, 'discharge_kwh': d,
                'import_kwh': i, 'export_kwh': e,
                'soc_percent': s / self.capacity_kwh * 100.0,
                'import_rate': r_imp[t], 'export_rate': r_exp[t],
                'import_cost': ic, 'export_credit': ec,
            })

        return {
            'schedule':            schedule,
            'total_import_kwh':    total_import_kwh,
            'total_export_kwh':    total_export_kwh,
            'total_import_cost':   total_import_cost,
            'total_export_credit': total_export_credit,
            'net_cost':            total_import_cost - total_export_credit,
            'final_soc_percent':   max(0.0, soc[T-1]) / self.capacity_kwh * 100.0,
            'solver':              solver,
        }

    # ------------------------------------------------------------------
    # Greedy fallback
    # ------------------------------------------------------------------

    def _greedy_optimize(self, solar, load, r_imp, r_exp, E0, T, timestep_hours=1.0):
        avg_imp = sum(r_imp) / T if T else 0.15
        avg_exp = sum(r_exp) / T if T else 0.05
        eta = self.eta
        dt = timestep_hours  # per-slot energy caps = rated power × dt
        max_cha = self.max_charge_rate_kw * dt
        max_dis = self.max_discharge_rate_kw * dt

        soc_kwh = E0
        schedule = []
        total_import_kwh = total_export_kwh = 0.0
        total_import_cost = total_export_credit = 0.0

        for t in range(T):
            # Captured before this slot's charge/discharge updates soc_kwh below — the
            # schedule row for slot t reports SOC at the START of the slot (same fix as
            # _lp_scipy's so_start / _build_result_from_arrays' s — see so_start's
            # docstring), not the state after this slot's action already happened.
            soc_start = soc_kwh
            net = solar[t] - load[t]
            cha = dis = imp = exp = 0.0

            fit_profitable = r_exp[t] > 0 and r_exp[t] > avg_imp * 0.9

            if fit_profitable:
                # Profitable FiT window: discharge battery to maximise export.
                can_dis = min(max_dis,
                              (soc_kwh - self.min_soc_kwh) * eta)
                dis = max(0.0, can_dis)
                available = net + dis          # solar surplus + battery
                if available >= 0:
                    exp = available
                else:
                    imp = -available           # can't fully cover load from battery
                    exp = 0.0
            elif net >= 0:
                if r_exp[t] < avg_exp * 0.9:
                    can_charge = min(net, max_cha,
                                     (self.max_soc_kwh - soc_kwh) / eta)
                    cha = max(0.0, can_charge)
                    exp = net - cha
                else:
                    exp = net
            else:
                deficit = -net
                if r_imp[t] > avg_imp * 1.1:
                    can_dis = min(deficit, max_dis,
                                  (soc_kwh - self.min_soc_kwh) * eta)
                    dis = max(0.0, can_dis)
                    imp = deficit - dis
                else:
                    imp = deficit

            soc_kwh = max(self.min_soc_kwh,
                          min(self.max_soc_kwh, soc_kwh + eta * cha - dis / eta))

            imp_cost   = imp * r_imp[t]
            exp_credit = exp * r_exp[t]
            total_import_kwh   += imp
            total_export_kwh   += exp
            total_import_cost  += imp_cost
            total_export_credit += exp_credit

            schedule.append({
                'hour': t, 'solar_kwh': solar[t], 'load_kwh': load[t],
                'charge_kwh': cha, 'discharge_kwh': dis,
                'import_kwh': imp, 'export_kwh': exp,
                'soc_percent': soc_start / self.capacity_kwh * 100.0,
                'import_rate': r_imp[t], 'export_rate': r_exp[t],
                'import_cost': imp_cost, 'export_credit': exp_credit,
            })

        return {
            'schedule':            schedule,
            'total_import_kwh':    total_import_kwh,
            'total_export_kwh':    total_export_kwh,
            'total_import_cost':   total_import_cost,
            'total_export_credit': total_export_credit,
            'net_cost':            total_import_cost - total_export_credit,
            'final_soc_percent':   soc_kwh / self.capacity_kwh * 100.0,
            'solver':              'greedy',
        }

    def _empty_result(self):
        return {
            'schedule': [], 'total_import_kwh': 0.0, 'total_export_kwh': 0.0,
            'total_import_cost': 0.0, 'total_export_credit': 0.0,
            'net_cost': 0.0, 'final_soc_percent': 50.0, 'solver': 'none',
        }
