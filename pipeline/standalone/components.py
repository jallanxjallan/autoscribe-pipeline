"""Pinned execution capabilities and raw-data adapters."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

import yaml

from providers import model_text
from wire import Failure, fields, match, require, SHA, SLUG

ROOT = Path(__file__).resolve().parent
SCRIPTS = frozenset(('prepend-seen', 'append-response', 'compose-text'))
NATIVE = frozenset(('copy-text', 'research-markdown', 'openai-text'))
LIMIT = 4 * 1024 * 1024
FILENAME = re.compile(r'[^./\\:\x00-\x1f][^/\\:\x00-\x1f]{0,135}\.md')


class Frontmatter(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            require(isinstance(key, str) and key not in result, 'invalid_research_frontmatter')
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def registry():
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()
    return {name: digest(ROOT / (name + '.py')) for name in sorted(SCRIPTS)} | {
        name: (hashlib.sha256((ROOT / 'components.py').read_bytes() + (ROOT / 'providers.py').read_bytes()).hexdigest()
               if name == 'openai-text' else digest(ROOT / 'components.py')) for name in sorted(NATIVE)
    }


def validate(step, versions, models):
    component = step['component']
    require(fields(component, 'id', 'sha256', 'model', 'parameters'), 'invalid_component')
    name, pin, model, params = (component[key] for key in ('id', 'sha256', 'model', 'parameters'))
    require(isinstance(name, str) and match(SHA, pin) and versions.get(name) == pin, 'component_unavailable')
    require(isinstance(step['instructions'], list) and all(isinstance(x, str) for x in step['instructions']),
            'invalid_instructions')
    inputs = step['inputs']
    outputs = step['outputs']
    if name == 'openai-text':
        require(isinstance(model, str) and model in models, 'model_unavailable')
        require(fields(params, 'max_output_tokens') and type(params['max_output_tokens']) is int
                and 16 <= params['max_output_tokens'] <= 32000, 'invalid_model_parameters')
    else:
        require(model is None and not step['instructions'], 'unexpected_model_configuration')
        if name != 'compose-text':
            require(params == {}, 'unexpected_component_parameters')
    if name == 'append-response':
        require(fields(inputs, 'document', 'response'), 'invalid_component_inputs')
    elif name == 'compose-text':
        require(fields(params, 'prefix', 'suffix', 'separator', 'parts') and
                all(isinstance(params[k], str) for k in ('prefix', 'suffix', 'separator')) and
                isinstance(params['parts'], list) and 1 <= len(params['parts']) <= 128, 'invalid_compose_parameters')
        names = set()
        for part in params['parts']:
            require(fields(part, 'input', 'wrap', 'heading', 'prefix', 'suffix') and
                    isinstance(part['input'], str) and part['wrap'] in ('raw', 'fence') and
                    (part['heading'] is None or isinstance(part['heading'], str)) and
                    all(isinstance(part[k], str) for k in ('prefix', 'suffix')), 'invalid_compose_part')
            names.add(part['input'])
        require(set(inputs) == names, 'invalid_component_inputs')
    else:
        require(fields(inputs, 'text'), 'invalid_component_inputs')
    if name == 'research-markdown':
        require(fields(outputs, 'file'), 'invalid_component_outputs')
        meta = outputs['file']
        require(fields(meta, 'kind', 'required', 'media_type', 'filename', 'title', 'slug', 'subject', 'origin')
                and meta['kind'] == 'research' and meta['media_type'] == 'text/markdown'
                and type(meta['required']) is bool and match(FILENAME, meta['filename'])
                and meta['filename'].strip() == meta['filename']
                and isinstance(meta['title'], str) and bool(meta['title'].strip()) and match(SLUG, meta['slug'])
                and (meta['subject'] is None or isinstance(meta['subject'], str))
                and meta['origin'] in ('provided', 'generated'), 'invalid_research_output')
    else:
        require(fields(outputs, 'text') and outputs['text'] == dict(kind='text', required=True)
                and outputs['text']['required'] is True, 'invalid_component_outputs')


def research(text, metadata):
    if text is None or not text.strip():
        require(not metadata['required'], 'required_sidecar_absent')
        return None
    if text.startswith(('---\n', '---\r\n')):
        start = text.index('\n') + 1
        ending = re.search(r'^---\r?$', text[start:], re.M)
        require(ending is not None, 'invalid_research_frontmatter')
        boundary = start + ending.start()
        try:
            front = yaml.load(text[start:boundary], Loader=Frontmatter)
        except (yaml.YAMLError, TypeError) as exc:
            raise Failure('invalid_research_frontmatter') from exc
        require(isinstance(front, dict), 'invalid_research_frontmatter')
        require(front.get('slug', metadata['slug']) == metadata['slug'], 'research_slug_mismatch')
        if metadata['origin'] == 'generated':
            require(front.get('state', 'unverified') == 'unverified'
                    and front.get('verification', 'unverified') == 'unverified', 'generated_research_not_unverified')
            if 'state' not in front:
                newline = '\r\n' if text.startswith('---\r\n') else '\n'
                return text[:boundary] + 'state: unverified' + newline + text[boundary:]
        return text
    if metadata['origin'] == 'generated':
        return f"---\ntype: research\nstate: unverified\nslug: {metadata['slug']}\n---\n{text}"
    return text


def execute(step, inputs):
    component = step['component']
    name = component['id']
    if name == 'research-markdown':
        return {'file': research(inputs['text'], step['outputs']['file'])}
    require(all(isinstance(text, str) for text in inputs.values()), 'component_input_missing')
    if name == 'copy-text':
        return {'text': inputs['text']}
    if name == 'openai-text':
        return {'text': model_text(component['model'], inputs, step['instructions'], component['parameters'])}
    if name == 'prepend-seen':
        payload = inputs['text'].encode()
    elif name == 'append-response':
        payload = json.dumps([inputs['document'], inputs['response']], ensure_ascii=False).encode()
    elif name == 'compose-text':
        params = component['parameters']
        parts = [{k: v for k, v in part.items() if k != 'input'} | {'text': inputs[part['input']]}
                 for part in params['parts']]
        payload = json.dumps(params | {'parts':parts}, ensure_ascii=False).encode()
    else:
        raise Failure('component_unavailable')
    try:
        run = subprocess.run([sys.executable, '-I', '-S', '-B', str(ROOT / (name + '.py'))],
                             input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             env={}, cwd='/tmp', timeout=30, check=True)
    except (subprocess.SubprocessError, OSError) as exc:
        raise Failure('script_failed') from exc
    require(len(run.stdout) <= LIMIT, 'component_output_too_large')
    return {'text':run.stdout.decode('utf-8')}


def check_source_slug(text, slug):
    if not text.startswith(('---\n', '---\r\n')):
        return
    start = text.index('\n') + 1
    ending = re.search(r'^---\r?$', text[start:], re.M)
    if ending is None:
        return
    try:
        metadata = yaml.load(text[start:start + ending.start()], Loader=Frontmatter)
    except (yaml.YAMLError, TypeError) as exc:
        raise Failure('invalid_source_frontmatter') from exc
    if isinstance(metadata, dict):
        require(metadata.get('slug', slug) == slug, 'source_slug_mismatch')
