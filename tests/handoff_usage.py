"""Measure the ready PostgreSQL server within the existing command-tree samples."""
from process_usage import _sample


class ServerUsage:
    def __init__(self):
        self.pid = None
        self.samples = []
        self.missed_samples = 0
        self._identity = None
        self._finished = False

    def observe_tree(self, states, ticks):
        if self.pid is None or self._finished:
            return
        root = states.get(self.pid)
        if root is None or root.exit or (self._identity and self._identity != (self.pid, root.start)):
            self._finished = True
            return

        # A reaped backend's PID may now belong to a client. Follow only the
        # current parent links and include waited-for CPU on the surviving parent.
        children = {}
        for pid, state in states.items():
            children.setdefault(state.parent_pid, []).append(pid)
        server = {self.pid: root}
        pending = [self.pid]
        while pending:
            parent = pending.pop()
            for pid in children.get(parent, ()):
                if pid in server or states[pid].start < server[parent].start:
                    self.missed_samples += 1
                    return
                server[pid] = states[pid]
                pending.append(pid)
        cpu = sum(s.user + s.system + s.child_user + s.child_system for s in server.values())
        if self._identity is None:
            self._identity = (self.pid, root.start)
            self._start = ticks
        elif ticks <= self._previous or cpu < self._cpu:
            # Keep the last complete baseline when a snapshot lost child CPU.
            self.missed_samples += 1
            return
        else:
            self.samples.append(_sample(server, self._start, self._previous, ticks, cpu - self._cpu))
        self._previous, self._cpu = ticks, cpu
