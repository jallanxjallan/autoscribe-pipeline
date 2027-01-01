"""Fair bounded execution of independent, dependency-ordered invocations."""
from collections import OrderedDict, defaultdict, deque
from dataclasses import dataclass
import threading


class Stopped(Exception):
    """Work was stopped by a failure in the same job."""


@dataclass(frozen=True)
class Invocation:
    key: tuple
    dependencies: tuple
    model: bool


class Run:
    def __init__(self, scheduler, work, execute):
        self.scheduler = scheduler
        self.execute = execute
        self.work = {task.key: task for task in work}
        self.waiting = {task.key: len(task.dependencies) for task in work}
        self.dependents = defaultdict(list)
        self.ready = (deque(), deque())
        self.active = 0
        self.remaining = len(work)
        self.failures = []
        for task in work:
            if not task.dependencies:
                self.ready[task.model].append(task)
            for dependency in task.dependencies:
                self.dependents[dependency].append(task.key)

    def check(self):
        # The check is the claim point for a task or external effect.
        with self.scheduler.condition:
            if self.failures:
                raise Stopped

    def fail(self, error, context):
        with self.scheduler.condition:
            self.failures.append((error, context.copy()))
            if len(self.failures) == 1:
                for queue in self.ready:
                    queue.clear()
                self.scheduler.condition.notify_all()


class Scheduler:
    def __init__(self, record_limit, model_limit):
        self.model_limit = model_limit
        self.models = 0
        self.condition = threading.Condition()
        self.jobs = OrderedDict()
        for index in range(record_limit):
            threading.Thread(target=self.worker, name=f'asc-record-{index}', daemon=True).start()

    def run(self, work, execute):
        run = Run(self, work, execute)
        with self.condition:
            self.jobs[run] = None
            self.condition.notify_all()
            self.condition.wait_for(lambda: run.active == 0 and (run.failures or run.remaining == 0))
            self.jobs.pop(run)
        return run.failures

    def claim(self):
        for run in self.jobs:
            if run.failures:
                continue
            ordinary, model = run.ready
            if model and self.models < self.model_limit:
                task = model.popleft()
            elif ordinary:
                task = ordinary.popleft()
            else:
                continue
            self.jobs.move_to_end(run)
            self.models += task.model
            run.active += 1
            return run, task
        return None

    def worker(self):
        while True:
            with self.condition:
                run, task = self.condition.wait_for(self.claim)
            self._execute(run, task)

    def _execute(self, run, task):
        succeeded = False
        try:
            run.check()
            run.execute(run, task.key)
            succeeded = True
        except Stopped:
            pass
        except Exception as exc:
            run.fail(exc, {'operation': 'execute'})
        finally:
            with self.condition:
                self.models -= task.model
                run.active -= 1
                run.remaining -= 1
                if succeeded and not run.failures:
                    for key in run.dependents[task.key]:
                        run.waiting[key] -= 1
                        if run.waiting[key] == 0:
                            dependent = run.work[key]
                            run.ready[dependent.model].append(dependent)
                self.condition.notify_all()
