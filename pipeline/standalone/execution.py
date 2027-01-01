"""Resolved-plan validation, indexing, and execution."""
from collections import defaultdict
import hashlib
import json
import re
import uuid

import components
from emitter_client import HandoffError, SCHEMA as EMITTER_SCHEMA, emit, endpoint
from providers import CONFIG, model_claim
from scheduler import Invocation, Stopped
from wire import Failure, KEY, REVISION, SLUG, TRANSFER, fields, match, require, transfer, read

MAX_STEPS = 128
ROUTE = re.compile(r'[a-z0-9][a-z0-9_-]*(?:/[a-z0-9][a-z0-9_-]*)*')
SIDECAR_KINDS = frozenset({'research'})
PROVENANCE = ('job_id', 'scope', 'item_id', 'source_slug', 'source_revision', 'plan_key',
              'plan_revision', 'step_id', 'output', 'subject')


EMITTER_TOKEN = CONFIG / 'emitter.token'
LIMITS = ('max_concurrent_jobs', 'max_concurrent_records', 'max_concurrent_llm_calls')


def configured():
    config = json.loads((CONFIG / 'config.json').read_bytes())
    require(fields(config, 'sidecar_routes', 'emitter_webhook_url', 'openai_models', *LIMITS),
            'invalid_service_configuration')
    routes = config['sidecar_routes']
    require(isinstance(routes, dict) and routes.keys() <= SIDECAR_KINDS and
            all(match(ROUTE, label) and len(label) <= 128 for label in routes.values()),
            'invalid_sidecar_routes')
    require(all(type(config[key]) is int and config[key] > 0 for key in LIMITS),
            'invalid_concurrency_limits')
    models = config['openai_models']
    require(isinstance(models, list) and all(isinstance(model, str) for model in models),
            'invalid_model_configuration')
    config['webhook'] = endpoint(config['emitter_webhook_url'])
    return config


def emitter_token():
    try:
        with EMITTER_TOKEN.open(encoding='ascii') as source:
            content = source.read(4097)
            return content.strip() if len(content) <= 4096 else ''
    except (OSError, UnicodeError):
        return ''


def input_ref(binding, scope, members, prior, dependencies):
    require(isinstance(binding, dict) and 'source' in binding, 'invalid_input_binding')
    source = binding['source']
    if source == 'item':
        require(fields(binding, 'source', 'item_id'), 'invalid_input_binding')
    elif source == 'asset':
        require(fields(binding, 'source', 'name', 'item_id') and match(KEY, binding['name']),
                'invalid_input_binding')
    else:
        require(source == 'output' and fields(binding, 'source', 'step', 'output', 'item_id')
                and match(KEY, binding['step']) and match(KEY, binding['output']), 'invalid_input_binding')
        upstream = prior.get(binding['step'])
        require(upstream is not None and binding['step'] in dependencies and binding['output'] in upstream['outputs'],
                'unresolved_output_binding')
        if upstream['scope'] == 'batch':
            require(binding['item_id'] is None, 'invalid_batch_reference')
            return
    item_id = binding['item_id']
    require((item_id is None and scope == 'item') or
            (scope == 'batch' and match(KEY, item_id) and item_id in members), 'invalid_item_reference')


def validate_plan(plan, members, versions, routes, models):
    require(fields(plan, 'slug', 'revision', 'steps', 'primary') and match(SLUG, plan['slug'])
            and match(REVISION, plan['revision']) and isinstance(plan['steps'], list)
            and 1 <= len(plan['steps']) <= MAX_STEPS, 'invalid_resolved_plan')
    prior = {}
    for step in plan['steps']:
        require(fields(step, 'id', 'scope', 'component', 'instructions', 'inputs', 'outputs', 'depends_on')
                and match(KEY, step['id']) and step['id'] not in prior and step['scope'] in ('item', 'batch')
                and isinstance(step['inputs'], dict) and isinstance(step['outputs'], dict)
                and isinstance(step['depends_on'], list), 'invalid_step')
        dependencies = step['depends_on']
        require(all(match(KEY, item) and item in prior for item in dependencies)
                and len(dependencies) == len(set(dependencies)), 'invalid_step_dependencies')
        if step['scope'] == 'batch':
            referenced = {binding.get('step') for binding in step['inputs'].values()
                          if isinstance(binding, dict) and isinstance(binding.get('step'), str)}
            require(all(prior[dep]['scope'] == 'batch' or dep in referenced for dep in dependencies),
                    'ambiguous_item_dependency')
        for binding in step['inputs'].values():
            input_ref(binding, step['scope'], members, prior, dependencies)
        components.validate(step, versions, models)
        for output in step['outputs'].values():
            require(output['kind'] == 'text' or
                    (output['kind'] in SIDECAR_KINDS and output['kind'] in routes),
                    'sidecar_destination_unavailable')
        prior[step['id']] = step
    primary = plan['primary']
    require(fields(primary, 'step', 'output') and match(KEY, primary['step']) and match(KEY, primary['output'])
            and primary['step'] in prior and prior[primary['step']]['scope'] == 'item'
            and prior[primary['step']]['outputs'].get(primary['output'], {}).get('kind') == 'text',
            'primary_binding_unavailable')


def load_batch(stream, manifest, header, versions, routes, models):
    items = {}
    slugs = set()
    owners = defaultdict(set)
    for item in transfer(stream, manifest, header, 'data', 'item'):
        require(fields(item, 'type', 'job_id', 'id', 'slug', 'revision', 'plan_key', 'body', 'assets')
                and match(KEY, item['id']) and item['id'] not in items
                and match(SLUG, item['slug']) and item['slug'] not in slugs
                and match(REVISION, item['revision']) and match(KEY, item['plan_key'])
                and isinstance(item['body'], str) and isinstance(item['assets'], dict)
                and all(match(KEY, key) and isinstance(value, str) for key, value in item['assets'].items()),
                'invalid_item')
        components.check_source_slug(item['body'], item['slug'])
        items[item['id']] = item
        slugs.add(item['slug'])
        owners[item['plan_key']].add(item['id'])
    plan_manifest, plan_header = read(stream)
    require(plan_manifest is not None and plan_manifest.get('job_id') == manifest['job_id'], 'plan_job_mismatch')
    plans = {}
    for record in transfer(stream, plan_manifest, plan_header, 'plans', 'plan'):
        require(fields(record, 'type', 'job_id', 'key', 'value') and match(KEY, record['key'])
                and record['key'] not in plans and record['key'] in owners, 'invalid_plan_key')
        validate_plan(record['value'], owners[record['key']], versions, routes, models)
        plans[record['key']] = record['value']
    require(bool(items) and plans.keys() == owners.keys(), 'incomplete_plan_binding')
    size = sum(len(owners[key]) if step['scope'] == 'item' else 1
               for key, plan in plans.items() for step in plan['steps'])
    require(size <= 16000, 'too_many_step_invocations')
    require(stream.read(1) == b'', 'extra_transfer_data')
    return items, plans


def output_key(plan, step, item, output):
    scope = 'item:' + item if item is not None else 'batch'
    return f'output:{plan}:{scope}:{step}:{output}'


def schedule(items, plans):
    owners = defaultdict(list)
    for item in items.values():
        owners[item['plan_key']].append(item['id'])
    for key, plan in plans.items():
        scopes = {}
        positions = {}
        previous_item = previous_batch = None
        for position, step in enumerate(plan['steps']):
            identity = step['id']
            model = step['component']['id'] == 'openai-text'
            if step['scope'] == 'item':
                batch = max((dep for dep in step['depends_on'] if scopes[dep] == 'batch'),
                            key=positions.get, default=None)
                for item in owners[key]:
                    dependencies = []
                    if previous_item is not None:
                        dependencies.append((key, previous_item, item))
                    if batch is not None:
                        dependencies.append((key, batch, None))
                    yield Invocation((key, identity, item), tuple(dependencies), model)
                previous_item = identity
            else:
                latest = {}
                for binding in step['inputs'].values():
                    if binding['source'] == 'output' and scopes[binding['step']] == 'item':
                        item, upstream = binding['item_id'], binding['step']
                        if item not in latest or positions[latest[item]] < positions[upstream]:
                            latest[item] = upstream
                dependencies = [(key, upstream, item) for item, upstream in latest.items()]
                if previous_batch is not None:
                    dependencies.append((key, previous_batch, None))
                yield Invocation((key, identity, None), tuple(dependencies), model)
                previous_batch = identity
            scopes[identity] = step['scope']
            positions[identity] = position


def get_input(job, plan_key, steps, binding, item):
    source = binding['source']
    if source == 'output':
        upstream = steps[binding['step']]
        owner = (binding['item_id'] or item) if upstream['scope'] == 'item' else None
        result = job.get(output_key(plan_key, binding['step'], owner, binding['output']))
        return job.get('sidecar:' + result['object_id']) if isinstance(result, dict) else result
    content = job.get('data:' + (binding['item_id'] or item))
    if source == 'item':
        return content['body']
    return content['assets'].get(binding['name'])


def object_record(job, plan_key, plan, step, item, name, metadata, payload, destination):
    source = job.get('data:' + item) if item is not None else None
    identity = uuid.uuid5(uuid.NAMESPACE_URL,
                          ':'.join((job.identity, plan_key, 'batch' if item is None else 'item:' + item, step, name)))
    object_id = 'obj_' + identity.hex
    return dict(object_id=object_id, kind=metadata['kind'], media_type=metadata['media_type'],
                title=metadata['title'], slug=metadata['slug'], sha256=hashlib.sha256(payload.encode()).hexdigest(),
                job_id=job.identity, item_id=item, scope='batch' if item is None else 'item',
                plan_key=plan_key, plan_revision=plan['revision'], step_id=step, output=name,
                source_slug=source['slug'] if source else None, source_revision=source['revision'] if source else None,
                subject=metadata['subject'], destination=destination, filename_hint=metadata['filename'],
                handoff_status='pending', emitter_receipt_id=None)


class Execution:
    def __init__(self, job, config, operational_error):
        self.job = job
        self.config = config
        self.operational_error = operational_error
        self.items = ()
        self.plan_order = {}
        self.primaries = {}
        self.sidecars = defaultdict(list)
        self.evidence_overrides = {}
        self.accepted = 0

    def materialize(self, items, plans):
        self.items = tuple(items)
        self.plan_order = {key: index for index, key in enumerate(plans)}
        work = list(schedule(items, plans))
        for identity, item in items.items():
            self.job.store('data:' + identity, item)
        for key, plan in plans.items():
            self.job.store('plan:' + key, plan)
        items.clear()
        plans.clear()
        self.job.store('active', True)
        self.job.save(status='running', last_confirmed='inputs_loaded')
        return work

    def note(self, last):
        with self.job.evidence_lock:
            self.job.status['last_confirmed'] = last

    def claim(self, run):
        run.check()
        self.job.require_active()
        run.check()

    def fail(self, run, error, stage):
        run.fail(error, stage | {'last_confirmed_at_failure': self.job.status['last_confirmed']})

    def persist_sidecar(self, record):
        identity = record['object_id']
        try:
            self.job.evidence(identity, record)
        except OSError:
            with self.job.evidence_lock:
                self.evidence_overrides[identity] = record.copy()
            raise

    def handoff(self, run, record, payload, stage):
        identity = record['object_id']
        request = {key: record[key] for key in ('object_id', 'kind', 'media_type', 'destination', 'title',
                                               'slug', 'filename_hint', 'sha256')}
        request.update(type='emit', schema=EMITTER_SCHEMA, producer='autoscribe-standalone', content=payload,
                       provenance={key: record[key] for key in PROVENANCE})
        self.claim(run)
        record['handoff_status'] = 'attempting'
        self.persist_sidecar(record)
        try:
            receipt = emit(request, webhook=self.config['webhook'], token=emitter_token(),
                           claim=lambda: self.claim(run))
        except Stopped:
            record.update(handoff_status='pending', handoff_error='job_stopped_before_handoff')
            self.persist_sidecar(record)
            raise
        except HandoffError as exc:
            record.update(handoff_status=exc.status, handoff_error=exc.code)
            details = {'object_id': identity, 'handoff_status': exc.status}
            if exc.receiver_code is not None:
                record['emitter_code'] = details['emitter_code'] = exc.receiver_code
            error = Failure(exc.code, outcome='unknown' if exc.status == 'unknown' else 'failed', **details)
            self.fail(run, error, stage)
            try:
                self.persist_sidecar(record)
            except OSError:
                error.details['sidecar_evidence'] = 'write_unconfirmed'
            return False
        except (Failure, OSError) as exc:
            record.update(handoff_status='unavailable', handoff_error='emitter_preflight_failed')
            error = self.operational_error(exc)
            error.details.update(object_id=identity, handoff_status='unavailable')
            self.fail(run, error, stage)
            try:
                self.persist_sidecar(record)
            except OSError:
                error.details['sidecar_evidence'] = 'write_unconfirmed'
            return False
        record.update(handoff_status='accepted', emitter_receipt_id=receipt)
        with self.job.evidence_lock:
            self.accepted += 1
            self.note('emitter_accepted:' + identity)
            try:
                self.persist_sidecar(record)
            except OSError:
                self.fail(run, Failure('emitter_receipt_recording_failed', object_id=identity,
                                 handoff_status='accepted', sidecar_evidence='write_unconfirmed'), stage)
                return False
        return True

    def execute(self, run, reference):
        plan_key, step_id, item = reference
        stage = dict(operation='execute', step_id=step_id, item_id=item, plan_key=plan_key)
        job = self.job
        try:
            self.claim(run)
            plan = job.get('plan:' + plan_key)
            steps = {step['id']: step for step in plan['steps']}
            step = steps[step_id]
            inputs = {}
            size = 0
            for name, binding in step['inputs'].items():
                value = get_input(job, plan_key, steps, binding, item)
                size += len(value.encode()) if value is not None else 0
                require(size <= TRANSFER, 'component_input_too_large')
                inputs[name] = value
            if step['component']['id'] == 'compose-text':
                parts = step['component']['parameters']['parts']
                size = sum(len((inputs[part['input']] or '').encode()) for part in parts)
                require(size <= TRANSFER, 'component_input_too_large')
            self.claim(run)
            with model_claim(lambda: self.claim(run)):
                outputs = components.execute(step, inputs)
            for name, value in outputs.items():
                key = output_key(plan_key, step_id, item, name)
                metadata = step['outputs'][name]
                require(value is None or len(value.encode()) <= components.LIMIT, 'component_output_too_large')
                if value is None or metadata['kind'] == 'text':
                    job.store(key, value)
                    continue
                record = object_record(job, plan_key, plan, step_id, item, name, metadata, value,
                                       self.config['sidecar_routes'][metadata['kind']])
                identity = record['object_id']
                stage.update(operation='sidecar_store', object_id=identity)
                job.store('sidecar:' + identity, value)
                job.store(key, {'object_id': identity})
                job.evidence(identity, record)
                with job.evidence_lock:
                    self.sidecars[item].append((plan_key, tuple(steps).index(step_id), name, identity))
                    self.note('sidecar_stored:' + identity)
                stage.update(operation='emitter_handoff')
                if not self.handoff(run, record, value, stage):
                    return
            self.note('step:' + step_id)
            if item is not None and plan['primary']['step'] == step_id:
                key = output_key(plan_key, step_id, item, plan['primary']['output'])
                job.store('primary:' + item, {'output_key': key})
                with job.evidence_lock:
                    self.primaries[item] = (key, plan_key, plan['revision'])
                    job.status['completed_items'].append(item)
        except Stopped:
            raise
        except Exception as exc:
            self.fail(run, self.operational_error(exc), stage)

    def result(self, item):
        key, plan_key, revision = self.primaries[item]
        source = self.job.get('data:' + item)
        return dict(type='result', job_id=self.job.identity, item_id=item, slug=source['slug'],
                    revision=source['revision'], plan_key=plan_key, plan_revision=revision, body=self.job.get(key))

    def sidecar(self, identity):
        return {'type': 'sidecar'} | (self.evidence_overrides.get(identity) or self.job.sidecar(identity))
