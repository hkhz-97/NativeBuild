use super::{Counters, Host, Reading, Tree};
use nix::libc;
use std::collections::BTreeMap;
use std::ffi::CStr;
use std::mem::{size_of, MaybeUninit};
use std::ptr;
use std::time::{Duration, Instant};

unsafe extern "C" {
    static vm_kernel_page_size: libc::vm_size_t;
    fn mach_port_deallocate(
        task: libc::mach_port_t,
        name: libc::mach_port_t,
    ) -> libc::kern_return_t;
}

pub(super) fn read(root: u32) -> Counters {
    let (at, ticks, tree) = scan(|| {
        let pid = i32::try_from(root).ok().filter(|&pid| pid > 0)?;
        collect(pid, usage, children)
    });
    let (pressure, swap) = memory_signals();
    Counters {
        at,
        ticks,
        tree,
        host: host(),
        pressure,
        swap,
    }
}

pub(crate) fn reading() -> Option<Reading> {
    let (pressure, swap) = memory_signals();
    let Host { busy, idle } = host()?;
    Some(Reading {
        busy,
        idle,
        pressure: pressure?,
        swap_bytes: swap?,
        available_mib: available_mib()?,
    })
}

fn memory_signals() -> (Option<&'static str>, Option<u64>) {
    // These sysctls return a 32-bit dispatch pressure flag and sys/sysctl.h's xsw_usage.
    let pressure = match unsafe { sysctl::<u32>(c"kern.memorystatus_vm_pressure_level") } {
        Some(1) => Some("normal"),
        Some(2) => Some("warning"),
        Some(4) => Some("critical"),
        _ => None,
    };
    let swap = unsafe { sysctl::<libc::xsw_usage>(c"vm.swapusage") }.map(|s| s.xsu_used);
    (pressure, swap)
}

#[allow(deprecated)]
fn available_mib() -> Option<u64> {
    // mach/host_info.h counts integer_t words. Older kernels can return a
    // shorter vm_statistics64. Free and inactive are words one and three.
    let mut stats = MaybeUninit::<libc::vm_statistics64>::zeroed();
    let mut count = libc::HOST_VM_INFO64_COUNT;
    let result = unsafe {
        let port = libc::mach_host_self();
        let result = libc::host_statistics64(
            port,
            libc::HOST_VM_INFO64,
            stats.as_mut_ptr().cast(),
            &mut count,
        );
        mach_port_deallocate(libc::mach_task_self(), port);
        result
    };
    let bytes = unsafe { vm_kernel_page_size } as u64;
    if result != libc::KERN_SUCCESS || count < 3 || !bytes.is_power_of_two() {
        return None;
    }
    // mach/vm_statistics.h includes speculative pages in free_count. Scale
    // host counters with the kernel page size from mach/vm_page_size.h.
    let stats = unsafe { stats.assume_init() };
    let pages = u64::from(stats.free_count) + u64::from(stats.inactive_count);
    Some(pages.checked_mul(bytes)? / (1024 * 1024))
}

// A child can remain visible during exit until its parent reaps it. Give the
// parent a chance to run, then capture new timestamps with the entire tree.
fn scan(mut attempt: impl FnMut() -> Option<Tree>) -> (Instant, u64, Option<Tree>) {
    let mut delays = [250, 500, 1000, 2000].into_iter();
    loop {
        let at = Instant::now();
        #[allow(deprecated)]
        let ticks = unsafe { libc::mach_absolute_time() };
        let tree = attempt();
        match (tree, delays.next()) {
            (None, Some(micros)) => std::thread::sleep(Duration::from_micros(micros)),
            _ => return (at, ticks, tree),
        }
    }
}

// T must be the exact fixed-size integer or C struct returned by this sysctl.
unsafe fn sysctl<T>(name: &CStr) -> Option<T> {
    let mut value = MaybeUninit::<T>::uninit();
    let mut len = size_of::<T>();
    let result = unsafe {
        libc::sysctlbyname(
            name.as_ptr(),
            value.as_mut_ptr().cast(),
            &mut len,
            ptr::null_mut(),
            0,
        )
    };
    (result == 0 && len == size_of::<T>()).then(|| unsafe { value.assume_init() })
}

// host_statistics can repeat cached totals at subsecond intervals.
// Read a fresh PROCESSOR_CPU_LOAD_INFO row for each logical core.
#[allow(deprecated)]
fn host() -> Option<Host> {
    let mut ticks = ptr::null_mut();
    let mut cores = 0;
    let mut count = 0;
    let task = unsafe { libc::mach_task_self() };
    let result = unsafe {
        let port = libc::mach_host_self();
        let result = libc::host_processor_info(
            port,
            libc::PROCESSOR_CPU_LOAD_INFO,
            &mut cores,
            &mut ticks,
            &mut count,
        );
        mach_port_deallocate(task, port);
        result
    };
    if result != libc::KERN_SUCCESS || ticks.is_null() {
        return None;
    }
    let bytes = count as usize * size_of::<libc::integer_t>();
    // processor_cpu_load_info contains four natural_t counters. The kernel
    // returns count in integers and owns the mapping until vm_deallocate.
    let sample = (cores > 0 && cores.checked_mul(4) == Some(count)).then(|| {
        let rows = unsafe { std::slice::from_raw_parts(ticks.cast::<[u32; 4]>(), cores as usize) };
        let mut host = Host { busy: 0, idle: 0 };
        for row in rows {
            let [user, system, idle, nice] = row.map(u64::from);
            host.busy += user + system + nice;
            host.idle += idle;
        }
        host
    });
    unsafe { libc::vm_deallocate(task, ticks as usize, bytes) };
    sample
}

#[derive(Default, Copy, Clone)]
struct Usage {
    started: u64,
    exited: bool,
    cpu: u64,
    waited: u64,
    rss: u64,
}

fn usage(pid: i32, parent: Option<i32>) -> Option<Usage> {
    // libproc takes an opaque buffer. RUSAGE_INFO_V1 writes exactly rusage_info_v1.
    let mut raw = MaybeUninit::<libc::rusage_info_v1>::uninit();
    if unsafe { libc::proc_pid_rusage(pid, libc::RUSAGE_INFO_V1, raw.as_mut_ptr().cast()) } != 0 {
        return None;
    }
    let raw = unsafe { raw.assume_init() };
    if let Some(ppid) = parent {
        let mut info = MaybeUninit::<libc::proc_bsdshortinfo>::uninit();
        let size = size_of::<libc::proc_bsdshortinfo>() as i32;
        // A child PID may have been reassigned since enumeration.
        let bytes = unsafe {
            libc::proc_pidinfo(
                pid,
                libc::PROC_PIDT_SHORTBSDINFO,
                0,
                info.as_mut_ptr().cast(),
                size,
            )
        };
        if bytes != size || unsafe { info.assume_init() }.pbsi_ppid != ppid as u32 {
            return None;
        }
    }
    Some(Usage {
        started: raw.ri_proc_start_abstime,
        exited: raw.ri_proc_exit_abstime != 0,
        cpu: raw.ri_user_time.checked_add(raw.ri_system_time)?,
        waited: raw
            .ri_child_user_time
            .checked_add(raw.ri_child_system_time)?,
        rss: raw.ri_resident_size,
    })
}

fn children(pid: i32) -> Option<Vec<i32>> {
    let mut ids = vec![0i32; 16];
    loop {
        let bytes = i32::try_from(size_of_val(ids.as_slice())).ok()?;
        // The size is in bytes, the return value is a count of PIDs.
        let count = unsafe { libc::proc_listchildpids(pid, ids.as_mut_ptr().cast(), bytes) };
        let count = usize::try_from(count).ok()?;
        if count < ids.len() {
            ids.truncate(count);
            return Some(ids);
        }
        ids.resize(ids.len().checked_mul(2)?, 0);
    }
}

fn collect(
    root: i32,
    mut read: impl FnMut(i32, Option<i32>) -> Option<Usage>,
    mut children: impl FnMut(i32) -> Option<Vec<i32>>,
) -> Option<Tree> {
    let mut seen = BTreeMap::new();
    let mut pending = vec![(root, None)];
    let mut tree = Tree::default();
    while let Some((pid, parent)) = pending.pop() {
        let u = read(pid, parent)?;
        if seen.insert(pid, u).is_some() || (pid == root && u.exited) {
            return None;
        }
        if pid == root {
            tree.started = u.started;
        }
        tree.cpu = tree.cpu.checked_add(u.cpu)?.checked_add(u.waited)?;
        if !u.exited {
            tree.rss = tree.rss.checked_add(u.rss)?;
            tree.processes += 1;
            tree.children += usize::from(parent == Some(root));
            pending.extend(children(pid)?.into_iter().map(|id| (id, Some(pid))));
        }
    }
    // wait() transfers a reaped child's time to its parent. Discard a scan
    // spanning that transfer rather than charging the same CPU twice.
    for (pid, u) in seen {
        let after = read(pid, None)?;
        if u.started != after.started || u.waited != after.waited || u.exited != after.exited {
            return None;
        }
    }
    Some(tree)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_host_counters_without_a_process_tree() {
        let physical_mib = unsafe { sysctl::<u64>(c"hw.memsize") }.unwrap() / (1024 * 1024);
        for _ in 0..128 {
            let sample = super::super::reading().unwrap();
            assert!(sample.busy + sample.idle > 0);
            assert!(sample.available_mib <= physical_mib);
            assert!(matches!(sample.pressure, "normal" | "warning" | "critical"));
            assert!(sample
                .swap_bytes
                .is_multiple_of(unsafe { vm_kernel_page_size } as u64));
        }
    }

    #[test]
    fn interrupted_scans_retry_with_a_bound_and_never_report_fake_zeroes() {
        let mut calls = 0;
        let (_, _, tree) = scan(|| {
            calls += 1;
            (calls == 3).then_some(Tree {
                processes: 1,
                ..Tree::default()
            })
        });
        assert_eq!(tree.unwrap().processes, 1);
        assert_eq!(calls, 3);
        assert!(scan(|| None).2.is_none());
    }

    #[test]
    fn child_exit_reap_or_pid_reuse_invalidates_the_scan() {
        for changed in [
            None,
            Some(Usage {
                exited: true,
                ..Usage::default()
            }),
            Some(Usage {
                started: 8,
                ..Usage::default()
            }),
            Some(Usage {
                waited: 3,
                ..Usage::default()
            }),
        ] {
            let result = collect(
                1,
                |pid, parent| {
                    if pid == 2 && parent.is_none() {
                        changed
                    } else {
                        Some(Usage::default())
                    }
                },
                |pid| Some(if pid == 1 { vec![2] } else { vec![] }),
            );
            assert!(result.is_none());
        }
    }

    #[test]
    fn tree_counts_waited_cpu_and_only_live_resident_memory() {
        let tree = collect(
            1,
            |pid, _| {
                Some(Usage {
                    cpu: 10,
                    waited: 1,
                    rss: 32,
                    exited: pid == 4,
                    ..Usage::default()
                })
            },
            |pid| {
                Some(match pid {
                    1 => vec![2, 4],
                    2 => vec![3],
                    _ => vec![],
                })
            },
        )
        .unwrap();
        assert_eq!(
            (tree.cpu, tree.rss, tree.processes, tree.children),
            (44, 96, 3, 1)
        );
    }

    #[test]
    fn observes_self_and_a_bounded_child() {
        use std::{
            process::{Command, Stdio},
            time::Duration,
        };
        // Other tests fork and reap children between the two process-tree samples.
        const ISOLATED: &str = "NATIVEBUILD_TEST_ISOLATED_TREE";
        if std::env::var_os(ISOLATED).is_none() {
            let result = Command::new(std::env::current_exe().unwrap())
                .arg("--exact")
                .arg(std::thread::current().name().unwrap())
                .env(ISOLATED, "1")
                .output()
                .unwrap();
            assert!(
                result.status.success()
                    && String::from_utf8_lossy(&result.stdout).contains("1 passed"),
                "{result:?}"
            );
            return;
        }
        let mut child = Command::new("/bin/cat")
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .spawn()
            .unwrap();
        let mut sampler = super::super::Sampler::new(std::process::id());
        std::thread::sleep(Duration::from_millis(50));
        let sample = sampler.sample(Duration::from_secs(2));
        child.wait().unwrap();
        assert!(sample["rss_bytes"].as_u64().unwrap() > 0);
        assert!(sample["children"].as_u64().unwrap() >= 1);
        assert!(sample["cpu_pct"].is_number());
        assert!(sample["processes"].as_u64().unwrap() >= 2);
    }
}
