"""Use synthetic process listings, ticks and counters. No running VM is needed."""
import unittest
from unittest.mock import call, patch

import docker_vm_usage as vm
from process_usage import _Usage, _TICK_MS


LISTING = (b" 2 /Other/com.docker.virtualization\n"
           b" 3 /Other/com.apple.Virtualization.VirtualMachine-helper\n"
           b" 4 /Other/helper com.apple.Virtualization.VirtualMachine\n"
           b" 5 /App Folder/com.apple.Virtualization.VirtualMachine\n")
DISK = b"n/Example Folder/com.docker.docker/Data/vms/0/data/Docker.raw\n"
SECOND = b" 7 com.apple.Virtualization.VirtualMachine\n"


class VMUsageTests(unittest.TestCase):
    def observe(self, states, ticks, listing=LISTING, disks=None):
        def discover(command, **options):
            if command[0] == "/bin/ps":
                return listing
            pid = command[4]
            self.assertEqual(command, ["/usr/sbin/lsof", "-nP", "-a", "-p", pid, "-Fn"])
            return ({"5": DISK} if disks is None else disks)[pid]

        with patch.object(vm.subprocess, "check_output", side_effect=discover), \
                patch.object(vm, "_ticks", side_effect=ticks), \
                patch.object(vm, "_read", side_effect=states) as read, patch.object(vm, "Event") as event:
            event.return_value.wait.side_effect = [False] * (len(states) - 1) + [True]
            with vm.VMUsage() as usage:
                pass
        self.assertEqual(read.call_args_list, [call(5)] * len(states))
        return usage

    def test_baseline_and_process_only_usage(self):
        usage = self.observe([_Usage(start=10, user=100, system=50),
                              _Usage(start=10, user=150, system=55, child_user=90, rss=123),
                              _Usage(start=10, user=350, system=55, child_system=60, rss=456)],
                             [100, 200, 300])
        self.assertIsNone(usage.unavailable)
        self.assertEqual(usage.missed_samples, 0)
        self.assertEqual([(s["cpu_pct"], s["rss_bytes"], s["processes"]) for s in usage.samples],
                         [(55, 123, 1), (200, 456, 1)])

    def test_skip_missing_or_ambiguous_vm(self):
        self.assertEqual(self.observe([], [], b"").unavailable, "not_found")
        disks = {"5": DISK, "7": DISK.replace(b"/0/", b"/12/")}
        self.assertEqual(self.observe([], [], LISTING + SECOND, disks).unavailable, "ambiguous")
        with patch.object(vm.subprocess, "check_output", side_effect=OSError()), vm.VMUsage() as usage:
            self.assertEqual(usage.unavailable, "listing_failed")
        with patch.object(vm.subprocess, "check_output", side_effect=[LISTING, OSError()]), vm.VMUsage() as usage:
            self.assertEqual(usage.unavailable, "listing_failed")

    def test_require_exact_disk_path_and_ignore_unrelated_vm(self):
        for disk in (b"", b"n/Other/Docker.raw\n", DISK.replace(b"/0/", b"/other/"),
                     DISK.replace(b"/com.", b"/other.com."), DISK.replace(b".raw", b".raw.bak")):
            with self.subTest(disk=disk):
                self.assertEqual(self.observe([], [], disks={"5": disk}).unavailable, "not_found")
        disks = {"5": b"p5\nf42\n" + DISK + DISK, "7": b"n/Other/Guest.raw\n"}
        usage = self.observe([_Usage(start=10), _Usage(start=10, user=90)], [100, 200],
                             LISTING + SECOND, disks)
        self.assertIsNone(usage.unavailable)
        self.assertEqual(len(usage.samples), 1)

    def test_do_not_follow_reused_pid_or_inaccessible_process(self):
        for last, reason in [(_Usage(start=99), "ended"), (_Usage(start=10, exit=295), "ended"),
                             (ProcessLookupError(), "ended"), (PermissionError(), "permission_denied"),
                             (OSError(), "read_failed")]:
            with self.subTest(reason=reason):
                usage = self.observe([_Usage(start=10), _Usage(start=10, user=90), last], [100, 200, 300])
                self.assertEqual(usage.unavailable, reason)
                self.assertEqual(usage.missed_samples, 1)
                self.assertEqual(len(usage.samples), 1)
        self.assertEqual(self.observe([PermissionError()], []).unavailable, "permission_denied")

    def test_clock_or_counter_regression_keeps_last_complete_baseline(self):
        usage = self.observe([_Usage(start=10, user=n) for n in (100, 200, 90, 150)], [100, 100, 200, 300])
        self.assertEqual(usage.missed_samples, 2)
        sample, = usage.samples
        self.assertEqual(sample["interval_ms"], 200 * _TICK_MS)
        self.assertEqual(sample["cpu_pct"], 25)
        self.assertEqual(self.observe([_Usage(start=10)], [100]).unavailable, "no_samples")
