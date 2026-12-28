"""Sample PostgreSQL processes in a dedicated Linux container via docker exec -i."""
import subprocess
import tempfile


# /proc/uptime and the Linux USER_HZ=100 CPU counters both use hundredths here.
# Keep one exec open. EOF on stdin stops it, with a second bound if the client dies.
PROBE = r"""
use strict;
$| = 1;
for (1..6000) {
    opendir(my $dir, "/proc") or die;
    my @rows;
    while (defined(my $pid = readdir($dir))) {
        next unless $pid =~ /^\d+$/;
        open(my $stat, "<", "/proc/$pid/stat") or next;
        my $line = <$stat>;
        next unless defined($line) && $line =~ /^\d+ \(postgres\) (.+)/;
        my @f = split / /, $1;  # Starts with field 3 (state).
        my $kb = $f[0] eq "Z" ? 0 : undef;
        if (open(my $status, "<", "/proc/$pid/status")) {
            while (<$status>) {
                if (/^VmRSS:\s+(\d+)/) { $kb = $1; last }
            }
        }
        if (!defined($kb)) { @rows = ("!"); last }
        push @rows, join(",", $pid, $f[1], $f[19], $f[11]+$f[12]+$f[13]+$f[14], $kb);
    }
    closedir($dir);
    open(my $clock, "<", "/proc/uptime") or die;
    my ($time) = split / /, scalar <$clock>;
    print join(" ", int($time*100+0.5), @rows), "\n";
    my $input = "";
    vec($input, 0, 1) = 1;
    last if select($input, undef, undef, 0.020);
}
"""


class PostgresUsage:
    """CPU at 100% per core, RSS summed across the server and its backends."""

    def __init__(self, command, env):
        self.samples = []
        self.missed_samples = 0
        self.unavailable = None
        self._command = [*command, "perl", "-e", PROBE]
        self._env = env

    def __enter__(self):
        # A file avoids backpressure during a slow trial and needs no reader thread.
        self._output = tempfile.TemporaryFile()
        try:
            self._process = subprocess.Popen(self._command, env=self._env, stdin=subprocess.PIPE,
                                             stdout=self._output, stderr=subprocess.DEVNULL)
        except OSError:
            self._output.close()
            self.unavailable = "launch_failed"
        return self

    def _read(self):
        previous = None
        self._output.seek(0)
        for line in self._output:
            try:
                time, *rows = line.split()
                ticks = int(time)
                if not rows:
                    previous = None
                    continue
                states = {}
                for row in rows:
                    pid, parent, start, cpu, kb = map(int, row.split(b","))
                    states[pid] = parent, start, cpu, kb
                root, = [(pid, s[1]) for pid, s in states.items() if s[0] not in states]
            except ValueError:
                # Ambiguous root or a backend vanished between stat and status.
                self.missed_samples += 1
                continue
            cpu = sum(s[2] for s in states.values())
            if previous and root == previous[0]:
                elapsed = ticks - previous[1]
                delta = cpu - previous[2]
                if elapsed <= 0 or delta < 0:
                    self.missed_samples += 1
                    continue
                self.samples.append(dict(cpu_pct=100 * delta / elapsed,
                                         rss_bytes=1024 * sum(s[3] for s in states.values())))
            previous = root, ticks, cpu

    def __exit__(self, *_):
        if self.unavailable:
            return
        with self._output:
            try:
                self._process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.communicate()
                self.unavailable = "timeout"
            if self._process.returncode and not self.unavailable:
                self.unavailable = "perl_missing" if self._process.returncode == 127 else "probe_failed"
            self._read()
            if not self.samples and not self.unavailable:
                self.unavailable = "no_samples"
