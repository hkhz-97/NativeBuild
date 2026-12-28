use super::{Occupancy, Request};
use std::cmp::Reverse;

#[derive(Clone, Copy, Debug)]
pub struct Order {
    pub fair: bool,
    pub priority: u8,
    pub ceiling: u8,
    pub interval_ms: u64,
}

impl Default for Order {
    fn default() -> Self {
        Self {
            fair: true,
            priority: 2,
            ceiling: 2,
            interval_ms: 60_000,
        }
    }
}

#[derive(Clone)]
pub(super) struct Candidate {
    pub id: i64,
    pub tick: u64,
    pub turn: i64,
    pub req: Request,
}

impl Candidate {
    fn arrival(&self) -> (u64, i64) {
        (self.tick, self.id)
    }

    fn age(&self, now: u64) -> (u8, bool) {
        let Order {
            priority,
            ceiling,
            interval_ms,
            ..
        } = self.req.order;
        let steps = now
            .saturating_sub(self.tick)
            .checked_div(interval_ms)
            .unwrap_or(0);
        let remaining = ceiling.saturating_sub(priority);
        if steps > u64::from(remaining) {
            (ceiling, true)
        } else {
            (priority.min(ceiling) + steps as u8, false)
        }
    }
}

// A worker that owns a required key must exit before the protected job can
// run. Its slots will be available too. Count those slots just once, even
// when that worker holds more than one of the requested keys.
struct Reservation<'a> {
    head: &'a Candidate,
    services: &'a super::service::Reservations,
    demand: super::Demand,
    capacity_mib: Option<u64>,
    global: super::Slots,
    project: super::Slots,
}

impl<'a> Reservation<'a> {
    fn after_blockers_exit(head: &'a Candidate, active: &'a Occupancy) -> Self {
        let mut global = super::Slots::default();
        let mut project = super::Slots::default();
        // A service stays alive when its startup releases a worker slot.
        let mut demand = active.services.demand();
        demand.add(active.services.additional(&head.req.keys));
        let holders = active
            .holders
            .iter()
            .filter(|h| !super::conflicts(&h.keys, &head.req.keys));
        for holder in holders.clone() {
            global.add(holder);
            demand.add(holder.demand);
            if holder.project == head.req.project {
                project.add(holder);
            }
        }
        // A project full check also releases a project heavy slot, a global
        // full and heavy slot and both total counts. Credit only forced exits.
        let req = &head.req;
        // Any member of a saturated class could exit first. Multiple classes
        // can release on that same exit, so the guaranteed amounts overlap.
        let mut credit = super::Demand::default();
        let mut release = |in_class: &dyn Fn(&super::Holder) -> bool| {
            let possible = holders.clone().filter(|h| in_class(h));
            if req.plan.is_none() {
                return possible
                    .map(|h| super::slot_count(&h.keys))
                    .min()
                    .unwrap_or(1);
            }
            let cpu = possible
                .clone()
                .map(|h| h.demand.millicores)
                .min()
                .unwrap_or_default();
            let memory = possible
                .map(|h| h.demand.memory_mib)
                .min()
                .unwrap_or_default();
            credit.millicores = credit.millicores.max(cpu);
            credit.memory_mib = credit.memory_mib.max(memory);
            1
        };
        if req.full && project.full >= req.project_full {
            let slots = release(&|h| h.project == req.project && h.full);
            project.release_full(slots);
            global.release_full(slots);
        }
        if req.heavy && project.heavy >= req.project_heavy {
            let slots = release(&|h| h.project == req.project && h.heavy);
            project.release_heavy(slots);
            global.release_heavy(slots);
        }
        let shortage =
            (project.total + super::slot_count(&req.keys)).saturating_sub(req.per_project);
        let after_project = global.total.saturating_sub(shortage);
        if shortage > 0 {
            release(&|h| h.project == req.project);
        }
        if req.full && global.full >= req.max_full {
            global.release_full(release(&|h| h.full));
        }
        if req.heavy && global.heavy >= req.max_heavy {
            global.release_heavy(release(&|h| h.heavy));
        }
        global.total = global.total.min(after_project);
        demand.millicores -= credit.millicores;
        demand.memory_mib -= credit.memory_mib;
        Self {
            head,
            services: &active.services,
            capacity_mib: active
                .host
                .as_ref()
                .and_then(|host| host.state.capacity(host.now)),
            demand,
            global,
            project,
        }
    }

    fn blocks(&self, next: &Candidate) -> bool {
        if next.arrival() <= self.head.arrival() {
            return false;
        }
        let old = &self.head.req;
        let new = &next.req;
        if let (Some(older), Some(mut younger)) = (old.plan, new.plan) {
            let mut required = self.demand;
            required.add(older.demand);
            younger.demand.add(self.services.additional(&new.keys));
            if let Some(cap) = self.capacity_mib {
                younger.memory_limit = younger.memory_limit.min(cap);
            }
            if younger.exceeded(required).is_some() {
                return true;
            }
        }
        let global = &self.global;
        let slots = super::slot_count(&old.keys) + super::slot_count(&new.keys);
        if global.total + slots > old.concurrent
            || (old.heavy && new.heavy && global.heavy >= old.max_heavy - 1)
            || (old.full && new.full && global.full >= old.max_full - 1)
            || super::conflicts(&old.keys, &new.keys)
        {
            return true;
        }
        if old.project != new.project {
            return false;
        }
        let local = &self.project;
        local.total + slots > old.per_project
            || (old.heavy && new.heavy && local.heavy >= old.project_heavy - 1)
            || (old.full && new.full && local.full >= old.project_full - 1)
    }
}

pub(super) fn select(
    active: &Occupancy,
    queued: &[Candidate],
    now: u64,
    legacy_busy: bool,
) -> Option<i64> {
    let empty = Occupancy::default();
    let pending = queued
        .iter()
        .filter(|c| (!c.req.full || c.req.heavy) && empty.reason(&c.req).is_none());
    let eligible = |c: &Candidate| !(legacy_busy && c.req.heavy) && active.reason(&c.req).is_none();
    if !queued.first()?.req.order.fair {
        let head = pending.min_by_key(|c| c.arrival())?;
        return eligible(head).then_some(head.id);
    }
    let protected = pending
        .clone()
        .filter(|c| c.age(now).1)
        .min_by_key(|c| c.arrival());
    if let Some(first) = protected.filter(|c| eligible(c)) {
        return Some(first.id);
    }
    let reserved = protected.map(|oldest| Reservation::after_blockers_exit(oldest, active));
    pending
        .filter(|c| eligible(c) && !reserved.as_ref().is_some_and(|r| r.blocks(c)))
        .min_by_key(|c| (Reverse(c.age(now).0), c.turn, c.arrival()))
        .map(|c| c.id)
}

#[cfg(test)]
mod tests {
    use super::super::tests::request;
    use super::*;

    fn job(id: i64, project: &str, full: bool, keys: &[&str]) -> Candidate {
        Candidate {
            id,
            tick: id as u64,
            turn: 0,
            req: request(project, true, full, keys),
        }
    }

    fn occupy(active: &mut Occupancy, job: &Candidate) {
        let req = &job.req;
        active.add(super::super::Holder {
            demand: req.plan.map(|p| p.demand).unwrap_or_default(),
            project: req.project.clone(),
            heavy: req.heavy,
            full: req.full,
            keys: req.keys.clone(),
        });
    }

    #[test]
    fn fair_selection_preserves_the_budget_for_an_aged_request() {
        use super::super::{adaptive::Settings, Demand, Plan};
        let task = |id, project, memory_mib| {
            let mut item = job(id, project, false, &[]);
            item.req.max_heavy = 4;
            item.req.plan = Some(Plan {
                settings: Settings {
                    cores: 4,
                    cpu_limit: 4000,
                    reserve_mib: 0,
                    pause_on_pressure: true,
                },
                memory_limit: 1000,
                demand: Demand {
                    millicores: 1000,
                    memory_mib,
                },
            });
            item
        };
        let mut active = Occupancy::default();
        occupy(&mut active, &task(1, "running", 400));
        let mut queued = [task(2, "large", 800), task(3, "small", 300)];
        assert_eq!(select(&active, &queued, 100, false), Some(3));
        assert_eq!(select(&active, &queued, 60_002, false), None);
        assert_eq!(
            select(&Occupancy::default(), &queued, 60_002, false),
            Some(2)
        );
        for item in &mut queued {
            item.req.order.fair = false;
        }
        assert_eq!(select(&active, &queued, 100, false), None);
    }

    #[test]
    fn five_job_trace_skips_only_blocked_work() {
        for (fair, expected, finish) in [
            (true, [0, 10, 2, 10, 5], 15),
            (false, [0, 10, 10, 13, 15], 18),
        ] {
            let jobs = [
                job(0, "X", true, &["X"]),
                job(1, "Y", true, &["Y"]),
                job(2, "Z", false, &["Z"]),
                job(3, "X", false, &["X"]),
                job(4, "K", false, &["K"]),
            ];
            let durations = [10, 5, 3, 2, 3];
            let mut start = [None; 5];
            let mut pending = Vec::new();
            for now in 0..=18 {
                let mut active = Occupancy::default();
                for (i, c) in jobs.iter().enumerate() {
                    if c.tick == now {
                        let mut arrival = c.clone();
                        arrival.req.order.fair = fair;
                        pending.push(arrival);
                    }
                    if start[i].is_some_and(|t| t + durations[i] > now) {
                        occupy(&mut active, c);
                    }
                }
                while let Some(id) = select(&active, &pending, now, false) {
                    let i = id as usize;
                    assert!(start[i].replace(now).is_none());
                    pending.retain(|c| c.id != id);
                    occupy(&mut active, &jobs[i]);
                }
            }
            assert_eq!(start, expected.map(Some));
            assert_eq!(
                start
                    .into_iter()
                    .zip(durations)
                    .map(|(t, d)| t.unwrap() + d)
                    .max(),
                Some(finish)
            );
        }
    }

    #[test]
    fn project_turn_breaks_priority_ties_then_fifo_breaks_project_ties() {
        let active = Occupancy::default();
        let mut jobs = [
            job(3, "Y", false, &[]),
            job(2, "X", false, &[]),
            job(1, "X", false, &[]),
        ];
        assert_eq!(select(&active, &jobs, 4, false), Some(1));
        jobs[1].turn = 1;
        assert_eq!(select(&active, &jobs[..2], 4, false), Some(3));
        jobs[0].req.order.priority = 1;
        assert_eq!(select(&active, &jobs[..2], 4, false), Some(2));
        jobs[0].req.order.priority = 3;
        assert_eq!(jobs[0].age(4), (2, false));
        assert_eq!(select(&active, &jobs, 4, true), None);
        jobs[0].req.heavy = false;
        assert_eq!(select(&active, &jobs, 4, true), Some(3));
    }

    #[test]
    fn blocked_writer_reserves_keys_and_last_heavy_slot_only_after_aging() {
        let mut active = Occupancy::default();
        let mut owner = job(0, "running", false, &["a"]);
        owner.req.heavy = false;
        occupy(&mut active, &owner);
        occupy(&mut active, &job(0, "other", false, &[]));
        let mut old = job(1, "old", false, &["a", "b"]);
        old.req.order.priority = 0;
        old.req.order.interval_ms = 10;
        let mut key = job(2, "reader", false, &["b"]);
        key.req.heavy = false;
        let heavy = job(3, "build", false, &[]);
        let mut light = job(4, "independent", false, &[]);
        light.req.heavy = false;
        let mut queue = [old, key, heavy, light];
        assert_eq!(select(&active, &queue, 30, false), Some(2));
        assert_eq!(select(&active, &queue, 31, false), Some(4));
        queue[0].req.max_heavy = 3;
        assert_eq!(select(&active, &queue, 31, false), Some(3));
        assert_eq!(select(&Occupancy::default(), &queue, 31, false), Some(1));
    }

    #[test]
    fn blocking_worker_will_release_a_slot_along_with_its_keys() {
        let mut active = Occupancy::default();
        occupy(&mut active, &job(0, "owner", false, &["a", "b"]));
        let queue = [
            job(1, "waiting", false, &["a", "b", "c"]),
            job(2, "conflict", false, &["c"]),
            job(3, "other", false, &[]),
        ];
        assert_eq!(select(&active, &queue, 61_000, false), Some(3));
        assert_eq!(
            select(&Occupancy::default(), &queue, 61_000, false),
            Some(1)
        );
    }

    #[test]
    fn fair_backfill_keeps_running_siblings_in_the_reserved_capacity() {
        let start = |id, name| {
            let mut candidate = job(id, "app", false, &[]);
            candidate.req =
                super::super::tests::stack_request(&"a".repeat(64), name, &"b".repeat(32));
            candidate
        };
        let mut active = Occupancy::default();
        let mut blocker = job(0, "other", false, &["operator"]);
        blocker.req.heavy = false;
        occupy(&mut active, &blocker);
        let mut queue = [start(1, "api"), start(2, "web")];
        queue[0].req.keys.push("operator".into());
        assert_eq!(select(&active, &queue, 61_000, false), Some(2));
        // The third sibling can stay active when the operator lock is released.
        occupy(&mut active, &start(0, "db"));
        assert_eq!(select(&active, &queue, 61_000, false), None);
    }

    #[test]
    fn fair_backfill_counts_both_lanes_on_either_side_of_a_reservation() {
        let mut active = Occupancy::default();
        let mut blocker = job(1, "other", false, &["busy"]);
        blocker.req.heavy = false;
        occupy(&mut active, &blocker);
        for wide in [0, 1] {
            let mut queue = [job(2, "app", false, &["busy"]), job(3, "app", false, &[])];
            queue[wide].req.keys.push(super::super::extra_slot("tree"));
            queue[wide].req.full = true;
            queue[1 - wide].req.heavy = false;
            assert_eq!(select(&active, &queue, 100, false), Some(3));
            assert_eq!(select(&active, &queue, 61_000, false), None);
            queue[0].req.per_project = 3;
            assert_eq!(select(&active, &queue, 61_000, false), Some(3));
            queue[0].req.concurrent = 3;
            occupy(&mut active, &job(4, "running", false, &[]));
            assert_eq!(select(&active, &queue, 61_000, false), None);
            active = Occupancy::default();
            occupy(&mut active, &blocker);
        }
    }

    #[test]
    fn mandatory_two_lane_exit_releases_both_slots_for_backfill() {
        let mut active = Occupancy::default();
        occupy(
            &mut active,
            &job(1, "owner", true, &[&super::super::extra_slot("one")]),
        );
        let mut old = job(2, "blocked", true, &[&super::super::extra_slot("two")]);
        old.req.concurrent = 3;
        let mut next = job(3, "other", false, &[]);
        next.req.heavy = false;
        assert_eq!(select(&active, &[old, next], 61_000, false), Some(3));
    }

    #[test]
    fn full_check_releases_its_heavy_slot_even_without_a_shared_key() {
        let mut active = Occupancy::default();
        occupy(&mut active, &job(0, "X", true, &[]));
        let queue = [job(1, "Y", true, &[]), job(2, "Z", false, &[])];
        assert_eq!(select(&active, &queue, 61_000, false), Some(2));
    }

    #[test]
    fn mandatory_full_exit_returns_only_guaranteed_cpu_and_memory() {
        use super::super::{adaptive::Settings, Demand, Plan};
        let task = |id, name, full, millicores, memory_mib| {
            let mut item = job(id, name, full, &[]);
            item.req.plan = Some(Plan {
                settings: Settings {
                    cores: 4,
                    cpu_limit: 4000,
                    reserve_mib: 0,
                    pause_on_pressure: true,
                },
                memory_limit: 2000,
                demand: Demand {
                    millicores,
                    memory_mib,
                },
            });
            item
        };
        let mut active = Occupancy::default();
        occupy(&mut active, &task(0, "X", true, 2000, 1000));
        let queue = [
            task(1, "Y", true, 2000, 1000),
            task(2, "Z", false, 2000, 1000),
        ];
        assert_eq!(select(&active, &queue, 61_000, false), Some(2));
        let mut active = Occupancy::default();
        occupy(&mut active, &task(3, "A", true, 500, 700));
        occupy(&mut active, &task(4, "B", true, 1000, 300));
        let mut queue = [
            task(5, "C", true, 2000, 1000),
            task(6, "D", false, 1000, 300),
        ];
        for item in &mut queue {
            item.req.max_heavy = 3;
            item.req.max_full = 2;
        }
        assert_eq!(select(&active, &queue, 61_000, false), Some(6));
        queue[1].req.plan.as_mut().unwrap().demand.memory_mib += 1;
        assert_eq!(select(&active, &queue, 61_000, false), None);
        queue[1].req.plan.as_mut().unwrap().demand = Demand {
            millicores: 1001,
            memory_mib: 300,
        };
        assert_eq!(select(&active, &queue, 61_000, false), None);
    }

    #[test]
    fn bounded_aging_stops_a_stream_of_new_projects_from_starving_an_old_one() {
        let active = Occupancy::default();
        let mut old = job(0, "old", false, &[]);
        old.req.order.priority = 0;
        old.req.order.interval_ms = 10;
        old.turn = 99;
        for t in 1..=30 {
            let next = job(t, &format!("new-{t}"), false, &[]);
            assert_eq!(
                select(&active, &[next, old.clone()], t as u64, false),
                Some(if t == 30 { 0 } else { t })
            );
        }
        assert_eq!(old.age(u64::MAX), (2, true));
        old.tick = u64::MAX;
        assert_eq!(old.age(0), (0, false));
    }

    #[test]
    fn impossible_head_never_reserves_a_slot_or_stops_fifo() {
        let mut impossible = job(1, "bad", true, &["a"]);
        impossible.req.max_full = 0;
        let mut queue = [impossible, job(2, "ok", false, &["a"])];
        for fair in [true, false] {
            for c in &mut queue {
                c.req.order.fair = fair;
            }
            assert_eq!(
                select(&Occupancy::default(), &queue, u64::MAX, false),
                Some(2)
            );
        }
    }
}
