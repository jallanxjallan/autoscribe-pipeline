"""Private standalone AutoScribe process and operator protocol."""
import json
import os
from pathlib import Path
import sys
from threading import Lock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / 'vendor'))

import components
from emitter_client import SCHEMA as EMITTER_SCHEMA, TOKEN
from execution import LIMITS, Execution, configured, emitter_token, load_batch
from providers import credential
from redis_local import RedisError
from scheduler import Scheduler
from state import Job
from transport import OUTPUT_SECONDS, Server
from wire import Failure, JOB, SCHEMA, fields, match, require

SOCKET = '/run/autoscribe-standalone/submit.sock'


def error_record(job, stage, error, last, completed, accepted):
    return dict(type='error', component='autoscribe-standalone', job_id=job, error=error.code,
                outcome=error.outcome, last_confirmed=last, completed_items=completed,
                accepted_handoffs=accepted, confirmed_exports=0, **(stage | error.details))


def log(row):
    print(json.dumps(row, ensure_ascii=True, separators=(',', ':')), file=sys.stderr, flush=True)


def operational_error(exc):
    if isinstance(exc, Failure):
        return exc
    if isinstance(exc, TimeoutError):
        return Failure('local_io_timeout', outcome='unknown')
    if isinstance(exc, (OSError, RedisError)):
        return Failure('local_io_unavailable', outcome='unknown')
    return Failure('processing_failed')


def job_id(row):
    value = row.get('job_id') if row else None
    return value if match(JOB, value) else None


class Application:
    def __init__(self, config):
        self.config = config
        self.versions = components.registry()
        self.scheduler = Scheduler(config['max_concurrent_records'], config['max_concurrent_llm_calls'])
        self.jobs_lock = Lock()
        self.jobs = {}

    def models(self):
        return self.config['openai_models'] if credential('openai.token') else []

    def register(self, job):
        with self.jobs_lock:
            require(job.identity not in self.jobs, 'job_already_exists')
            self.jobs[job.identity] = job

    def control(self, row, peer):
        action = row.get('operation')
        require(row.get('schema') == SCHEMA and peer.read(1) == b'', 'invalid_control_request')
        peer.set_deadline(OUTPUT_SECONDS)
        if action == 'capabilities':
            require(fields(row, 'type', 'schema', 'operation'), 'invalid_control_request')
            configured_url = self.config['webhook'] is not None
            configured_token = bool(TOKEN.fullmatch(emitter_token()))
            yield dict(type='capabilities', schema=SCHEMA, components=self.versions, openai_models=self.models(),
                       concurrency={key: self.config[key] for key in LIMITS},
                       emitter=dict(schema=EMITTER_SCHEMA, transport='https', endpoint_configured=configured_url,
                                    credential_configured=configured_token, ready=configured_url and configured_token,
                                    routes=self.config['sidecar_routes']))
            return
        identity = job_id(row)
        require(fields(row, 'type', 'schema', 'operation', 'job_id') and identity is not None
                and action in ('inspect', 'extend'), 'invalid_control_request')
        with self.jobs_lock:
            job = self.jobs.get(identity)
        if job is None:
            job = Job(identity)
        if action == 'inspect':
            yield from job.inspect()
        else:
            yield job.extend()

    def failure(self, peer, row, exc):
        action = row.get('operation') if row else None
        operation = action if action in ('inspect', 'extend', 'capabilities') else 'intake'
        record = error_record(job_id(row), {'operation': operation}, operational_error(exc), 'none', 0, 0)
        log(record)
        try:
            peer.set_deadline(0.2)
            peer.reply(record)
        except OSError:
            pass

    def outcomes(self, peer, execution, failures):
        def publish(fetch, value, context):
            try:
                result = fetch(value)
            except Exception as exc:
                failures.append((operational_error(exc), {'operation': 'result_read'} | context))
                return
            peer.reply(result)

        peer.set_deadline(300)
        for item in (*execution.items, None):
            if item in execution.primaries:
                publish(execution.result, item, {'item_id': item})
            ordered = sorted(execution.sidecars.get(item, ()),
                             key=lambda row: (execution.plan_order[row[0]], row[1], row[2]))
            for _, _, _, identity in ordered:
                publish(execution.sidecar, identity, {'item_id': item, 'object_id': identity})

    def finalize(self, job, execution, failures):
        last = job.status['last_confirmed']
        try:
            job.redis.command('DEL', job.key('active'))
        except (OSError, RedisError) as exc:
            failures.append((operational_error(exc), {'operation': 'deactivate'}))
        self.save_outcome(job, execution, failures, last)
        return last

    def save_outcome(self, job, execution, failures, last):
        completed = [item for item in execution.items if item in execution.primaries]
        finalized = dict(status='succeeded', last_confirmed='complete', completed_items=completed,
                         accepted_handoffs=execution.accepted, confirmed_exports=0)
        if failures:
            error, stage = failures[0]
            finalized.update(status=error.outcome, error=error.code, last_confirmed=last,
                             failure=stage | error.details)
            if len(failures) > 1:
                finalized['concurrent_errors'] = self.more_errors(failures)
        try:
            job.save(**finalized)
        except OSError as exc:
            failures.append((operational_error(exc), {'operation': 'terminal_state', 'local_state': 'write_unconfirmed'}))

    @staticmethod
    def more_errors(failures):
        return [dict(error=error.code, outcome=error.outcome, **(stage | error.details))
                for error, stage in failures[1:]]

    def submit(self, peer, row, raw):
        items, plans = load_batch(peer, row, raw, self.versions, self.config['sidecar_routes'], self.models())
        job = Job(row['job_id'])
        self.register(job)
        execution = Execution(job, self.config, operational_error)
        failures = []
        try:
            job.reserve()
            try:
                work = execution.materialize(items, plans)
                failures.extend(self.scheduler.run(work, execution.execute))
            except Exception as exc:
                failures.append((operational_error(exc), {'operation': 'load_or_schedule'}))
            last = self.finalize(job, execution, failures)
            recorded = len(failures)
            self.outcomes(peer, execution, failures)
            if len(failures) != recorded:
                self.save_outcome(job, execution, failures, last)
            if failures:
                error, stage = failures[0]
                record = error_record(job.identity, stage, error, last, len(execution.primaries), execution.accepted)
                if len(failures) > 1:
                    record['concurrent_errors'] = self.more_errors(failures)
                log(record)
            else:
                record = dict(type='terminal', job_id=job.identity, outcome='succeeded',
                              completed_items=len(execution.primaries), accepted_handoffs=execution.accepted,
                              confirmed_exports=0)
            peer.reply(record)
        finally:
            with self.jobs_lock:
                del self.jobs[job.identity]

    def operate(self, peer, row, raw, control):
        try:
            if control:
                for result in self.control(row, peer):
                    peer.reply(result)
                peer.reply(dict(type='terminal', job_id=job_id(row), outcome='succeeded'))
            else:
                self.submit(peer, row, raw)
        except (BrokenPipeError, ConnectionResetError):
            log(dict(type='error', component='autoscribe-standalone', operation='response_delivery',
                     job_id=job_id(row), error='acknowledgement_lost', outcome='unknown'))
        except Exception as exc:
            self.failure(peer, row, exc)


def main():
    app = Application(configured())
    with Server(SOCKET, os.geteuid(), app.config['max_concurrent_jobs'], app.operate, app.failure) as server:
        os.chmod(SOCKET, 0o600)
        server.serve_forever()


if __name__ == '__main__':
    main()
