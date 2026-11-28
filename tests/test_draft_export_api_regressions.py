import copy
import json
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace

import pytest
from flask import Flask

from backend.api import advanced_routes, jianying_draft_api
from backend.config import paths
from backend.engine.multi_format_exporter import MultiFormatExporter


@pytest.fixture
def package_client(tmp_path, monkeypatch):
    monkeypatch.setattr(jianying_draft_api, 'PROJECT_ROOT', tmp_path)
    project = {'id': 'p', 'name': 'Test', 'config': {}, 'materials': []}
    app = Flask(__name__)
    jianying_draft_api.register_jianying_draft_routes(app, SimpleNamespace(get_project=lambda _: project))
    return app.test_client(), project, tmp_path


def read_timeline(client, root, payload):
    response = client.post('/api/jianying-drafts/export', json=payload)
    assert response.status_code == 200, response.json
    return json.loads((root / response.json['data']['directory'] / 'timeline.json').read_text(encoding='utf-8'))


def test_sequential_assets_duration_is_total(package_client):
    client, _, root = package_client
    for name in ('a.mp4', 'b.mp4'):
        (root / name).write_bytes(b'media')
    timeline = read_timeline(client, root, {'assets': [{'path': 'a.mp4', 'duration': 3}, {'path': 'b.mp4', 'duration': 5}]})
    assert timeline['duration'] == 8


@pytest.mark.parametrize('field', ['source', 'path', 'source_path'])
@pytest.mark.parametrize('from_project', [False, True])
def test_tracks_collect_and_rebase_assets_without_mutating_config(package_client, field, from_project):
    client, project, root = package_client
    (root / 'only.mp4').write_bytes(b'media')
    tracks = [{'type': 'video', 'clips': [{field: 'only.mp4', 'start': 3, 'duration': 5}]}]
    project['config']['tracks'] = tracks if from_project else []
    original = copy.deepcopy(project)
    payload = {'project_id': 'p', 'subtitles': [{'text': '字幕', 'start': 0, 'end': 10}]}
    if not from_project:
        payload['timeline'] = {'tracks': tracks, 'duration': 2}
    timeline = read_timeline(client, root, payload)
    asset = timeline['assets'][0]
    clip = timeline['tracks'][0]['clips'][0]
    assert clip[field] == asset['path']
    assert clip['asset_id'] == asset['id']
    assert (root / 'output' / 'jianying_drafts').exists()
    assert timeline['duration'] == 10
    assert project == original


def test_tracks_end_defines_duration(package_client):
    client, _, root = package_client
    (root / 'a.mp4').write_bytes(b'media')
    timeline = read_timeline(client, root, {'assets': ['a.mp4'], 'timeline': {'tracks': [{'clips': [{'start': 4, 'end': 12}]}]}})
    assert timeline['duration'] == 12


def test_outside_timeline_asset_is_not_exported(package_client, tmp_path):
    client, _, root = package_client
    outside = root.parent / (root.name + '-outside.mp4')
    outside.write_bytes(b'private')
    try:
        response = client.post('/api/jianying-drafts/export', json={'timeline': {'tracks': [{'clips': [{'source': str(outside)}]}]}})
        assert response.status_code == 400
    finally:
        outside.unlink()


@pytest.mark.parametrize('results, status, partial', [
    ({'srt': 'ERROR: failed'}, 500, False),
    ({'srt': 'ok.srt', 'ass': 'ERROR: failed'}, 200, True),
    ({}, 500, False),
    ({'srt': 'ok.srt'}, 200, False),
])
def test_multi_format_result_status(tmp_path, monkeypatch, results, status, partial):
    monkeypatch.setattr(paths, 'PROJECT_ROOT', tmp_path)
    monkeypatch.setattr(MultiFormatExporter, 'from_universal_timeline', lambda *_: SimpleNamespace(project_name='Test', duration=1, tracks=[]))
    monkeypatch.setattr(MultiFormatExporter, 'export_all_formats', lambda *_: results)
    app = Flask(__name__)
    app.register_blueprint(advanced_routes.advanced_bp)
    response = app.test_client().post('/api/advanced/export/multi-format', json={'timeline': {'duration': 1}, 'formats': list(results) or ['srt']})
    assert response.status_code == status
    assert response.json['code'] == (0 if status == 200 else 1)
    data = response.json['data']
    assert data['partial_success'] is partial
    assert bool(data['failures']) == (status != 200 or partial)


def test_commentary_create_uses_language_aware_default_voice(monkeypatch):
    from backend.api.commentary_routes_enhanced import register_commentary_routes_enhanced
    from backend.services.commentary_service_enhanced import CommentaryServiceEnhanced
    from backend.services.voiceover_service import VoiceoverService

    monkeypatch.setattr(CommentaryServiceEnhanced, '_init_ai_engines', lambda self: None)
    monkeypatch.setattr(VoiceoverService, '_default_voice_id', staticmethod(lambda language=None: 'en-US-JennyNeural'))
    saved = {}
    db = SimpleNamespace(create_project=lambda **kwargs: {'id': 'p'},
                         update_project=lambda project_id, data: saved.update(data))
    app = Flask(__name__)
    register_commentary_routes_enhanced(app, db, None, None)
    response = app.test_client().post('/api/commentary/create', json={'name': 'Test', 'video_path': 'example.mp4'})
    assert response.json['code'] == 0, response.json
    assert saved['config']['voice'] == 'en-US-JennyNeural'


def test_commentary_unconfigured_generator_does_not_return_template():
    from backend.config.ai_config import AIConfigurationError
    from backend.services.commentary_service_enhanced import CommentaryServiceEnhanced

    service = object.__new__(CommentaryServiceEnhanced)
    service.global_state = None
    service.script_generator = None
    vision = {'duration': 60, 'scenes': [{'start_time': 0, 'end_time': 60}]}
    with pytest.raises(AIConfigurationError):
        service._generate_script(vision, {}, 'test')


@pytest.mark.parametrize('failure', ['placeholder', 'wrong_scene', 'empty', 'brief', 'opening', 'overlap', 'malformed', None])
@pytest.mark.parametrize('repair', [False, True])
def test_commentary_generation_contract(monkeypatch, failure, repair):
    from backend.api.commentary_routes_enhanced import register_commentary_routes_enhanced
    from backend.engine.script_generator import ScriptGenerator
    from backend.services.commentary_service_enhanced import CommentaryServiceEnhanced

    def segment(scene_id, start, end, text):
        return {'scene_id': scene_id, 'start_time': start, 'end_time': end, 'text': text}

    valid = {'opening': '', 'closing': '', 'segments': [
        segment(7, 1, 10, '手把洗净的番茄切开，露出红色的果肉和里面的籽。' * 3),
        segment(9, 16, 22, '切好的番茄倒入玻璃碗，碗里渐渐堆满红色的小块。' * 3),
    ]}
    calls = []
    def generate(**kwargs):
        calls.append(kwargs['custom_prompt'])
        assert kwargs['strict_output']
        evidence = ScriptGenerator.collect_scene_evidence(kwargs['vision_analysis'])
        assert [item['scene_id'] for item in evidence] == [7, 9]
        assert evidence[1]['descriptions'] == ['手将切好的番茄倒入玻璃碗。']
        assert evidence[1]['end_time'] == 40
        result = copy.deepcopy(valid)
        if not failure or (repair and len(calls) == 2):
            return result
        if failure == 'placeholder':
            result['segments'][0]['text'] = '这里展示的是视频的精彩画面片段，创作者可以在此处补充。'
        elif failure == 'wrong_scene':
            result['segments'][0]['scene_id'] = 9
        elif failure == 'empty':
            result['segments'] = []
        elif failure == 'brief':
            result['segments'][0]['text'] = '切番茄。'
        elif failure == 'opening':
            result['opening'] = '欢迎观看本期视频。'
        elif failure == 'overlap':
            result['segments'].insert(1, segment(7, 9, 12, '番茄被切开。'))
        else:
            return 'not JSON'
        return result

    def init(service, *_):
        service.global_state = None
        service.script_generator = SimpleNamespace(generate_script=generate)

    monkeypatch.setattr(CommentaryServiceEnhanced, '__init__', init)
    app = Flask(__name__)
    register_commentary_routes_enhanced(app, None, None, None)
    config = {'structure': 'direct', 'length': 'short', 'target_duration_seconds': 40,
              'project_name': '厨房记录', 'custom_prompt': '开门见山：{PROJECT_NAME} {VIDEO_INFO} {TARGET_DURATION} {SCENE_ANALYSIS}'}
    vision = {'duration': 50, 'scenes': [{'id': 7, 'start_time': 0, 'end_time': 15},
                                         {'id': 8, 'start_time': 15, 'end_time': 15},
                                         {'id': 9, 'start_time': 15, 'end_time': 50}],
              'descriptions': [{'scene_id': 8, 'description': '与成稿无关的描述'},
                               {'scene_id': 9, 'timestamp': 18, 'description': '手将切好的番茄倒入玻璃碗。'},
                               {'scene_id': 7, 'timestamp': 6, 'description': '手用刀切开番茄。'},
                               {'scene_id': 9, 'timestamp': 45, 'description': '目标范围外的内容'}]}
    client = app.test_client()
    response = client.post('/api/commentary/generate-script', json={'vision_results': vision, 'config': config})
    assert len(calls) == (2 if failure else 1)
    assert '厨房记录' in calls[0] and '源视频时长 50 秒' in calls[0] and '40 秒' in calls[0]
    assert '{SCENE_ANALYSIS}' not in calls[0] and '目标范围外的内容' not in calls[0]
    if failure and not repair:
        assert response.status_code == 502 and response.json['data'] is None
        assert response.json['failure_scope'] == 'commentary_script'
        assert '请调整规则或提示词' in response.json['msg']
    else:
        assert response.status_code == 200, response.json
        assert response.json['data']['segments'] == valid['segments']
    # Insufficient evidence and conflicting settings do not call the text model.
    calls.clear()
    response = client.post('/api/commentary/generate-script', json={'vision_results': {**vision, 'descriptions': []}, 'config': config})
    assert response.status_code == 422 and '视觉模型' in response.json['msg']
    response = client.post('/api/commentary/generate-script', json={'vision_results': vision, 'config': {**config, 'length': 'long'}})
    assert response.status_code == 422 and '冲突' in response.json['msg']
    assert calls == []


def test_commentary_local_script_uses_only_completed_server_evidence(monkeypatch):
    from flask import Flask
    from backend.api.commentary_routes_enhanced import register_commentary_routes_enhanced
    from backend.services.commentary_service_enhanced import CommentaryServiceEnhanced

    stored = {'local_only': True, 'analysis_source': 'local_vision',
              'dialogue_segments': [{'start': 1, 'end': 2, 'text': '明天出发'}]}
    tasks = {
        'local': {'type': 'video_analysis', 'status': 'completed', 'output_data': json.dumps(stored)},
        'cloud': {'type': 'video_analysis', 'status': 'completed', 'output_data': '{}'},
        'pending': {'type': 'video_analysis', 'status': 'running', 'output_data': json.dumps(stored)},
    }
    monkeypatch.setattr(CommentaryServiceEnhanced, '__init__', lambda *_: None)

    def write(_, evidence, config, task_id):
        assert evidence == stored
        assert config['local_only'] is True
        assert 'llm' not in config
        return {'segments': [{'text': '对白提到明天出发。'}]}

    monkeypatch.setattr(CommentaryServiceEnhanced, '_generate_script', write)
    app = Flask(__name__)
    register_commentary_routes_enhanced(app, SimpleNamespace(get_task=tasks.get), None, None)
    client = app.test_client()
    for task_id in ('missing', 'cloud', 'pending'):
        response = client.post('/api/commentary/generate-script', json={
            'vision_results': {'task_id': task_id, **stored}, 'config': {'local_only': True},
        })
        assert response.status_code == 422
        assert response.json['failure_scope'] == 'commentary_input'
    response = client.post('/api/commentary/generate-script', json={
        'vision_results': {'task_id': 'local', 'local_only': False, 'dialogue_segments': ['伪造']},
        'config': {'local_only': False, 'llm': 'openai'}, 'llm_model': 'openai',
    })
    assert response.status_code == 200, response.json

    from backend.engine.script_generator import LocalStoryReadTimeout

    def timeout(*_):
        raise LocalStoryReadTimeout('不公开的诊断信息')

    monkeypatch.setattr(CommentaryServiceEnhanced, '_generate_script', timeout)
    response = client.post('/api/commentary/generate-script', json={'vision_results': {'task_id': 'local'}})
    assert response.status_code == 503
    assert '本机文案模型响应超时' in response.json['msg']
    assert '不公开的诊断信息' not in response.json['msg']

    monkeypatch.setenv('JJYB_COMMENTARY_LOCAL_ONLY', '1')
    response = client.post('/api/commentary/generate-script', json={
        'vision_results': {'task_id': 'cloud'}, 'config': {'local_only': False},
    })
    assert response.status_code == 422


def test_commentary_forced_local_analysis_supplies_split_writer(tmp_path, monkeypatch):
    from backend.api.commentary_routes_enhanced import register_commentary_routes_enhanced
    from backend.services.commentary_service_enhanced import CommentaryServiceEnhanced

    source = tmp_path / 'source.mp4'
    source.touch()
    tasks = {}

    def create_task(task_id, task_type, **_):
        tasks[task_id] = {'type': task_type, 'status': 'pending'}

    def update_status(task_id, status, output_data=None):
        tasks[task_id].update(status=status, output_data=json.dumps(output_data))

    def analyze(_, video_path, task_id, config):
        assert Path(video_path) == source
        assert config['local_only'] is True
        return {'local_only': True, 'analysis_source': 'local_vision', 'duration': 8, 'dialogue_segments': [
            {'start': 2, 'end': 4, 'text': '先把文件送回办公室。'},
        ]}

    def write(_, evidence, config, task_id):
        assert config['local_only'] is True
        assert evidence['dialogue_segments'][0]['text'] == '先把文件送回办公室。'
        return {'segments': [{'text': '对白提到，要先把文件送回办公室。'}]}

    monkeypatch.setenv('JJYB_COMMENTARY_LOCAL_ONLY', '1')
    monkeypatch.setattr(CommentaryServiceEnhanced, '__init__', lambda *_: None)
    monkeypatch.setattr(CommentaryServiceEnhanced, '_analyze_video', analyze)
    monkeypatch.setattr(CommentaryServiceEnhanced, '_generate_script', write)
    app = Flask(__name__)
    register_commentary_routes_enhanced(app, SimpleNamespace(
        create_task=create_task, get_task=tasks.get, update_task_status=update_status,
        update_task_progress=lambda *_: None,
    ), None, None)
    client = app.test_client()
    response = client.post('/api/commentary/analyze', json={
        'video_path': str(source), 'shots': [{'start': 0, 'end': 8}],
        'config': {'local_only': False},
    })
    assert response.status_code == 200, response.json
    analysis_id = response.json['data']['task_id']
    response = client.post('/api/commentary/generate-script', json={
        'vision_results': {'task_id': analysis_id}, 'config': {},
    })
    assert response.status_code == 200, response.json

    from backend.config.ai_config import AIConfigurationError

    def missing_model(*_):
        raise AIConfigurationError('private model path')

    monkeypatch.setattr(CommentaryServiceEnhanced, '_analyze_video', missing_model)
    response = client.post('/api/commentary/analyze', json={
        'video_path': str(source), 'shots': [{'start': 0, 'end': 8}], 'config': {},
    })
    assert response.status_code == 422
    assert '本机' in response.json['msg'] and 'ASR' in response.json['msg']
    assert 'private model path' not in response.json['msg']

    from backend.config.ai_config import LocalVisionReadTimeout

    def timed_out(*_):
        raise LocalVisionReadTimeout('private transport detail')

    monkeypatch.setattr(CommentaryServiceEnhanced, '_analyze_video', timed_out)
    response = client.post('/api/commentary/analyze', json={
        'video_path': str(source), 'shots': [{'start': 0, 'end': 8}], 'config': {},
    })
    assert response.status_code == 503
    assert response.json['error_code'] == 'LOCAL_VISION_READ_TIMEOUT'
    assert response.json['failure_scope'] == 'local_vision'
    assert '本机视觉模型响应超时' in response.json['msg']
    assert 'private transport detail' not in response.json['msg']


def test_commentary_vision_enhancement_keeps_scene_identity_and_invalidates_cache(tmp_path, monkeypatch):
    from backend.services import commentary_service_enhanced as module

    monkeypatch.setattr(module, 'TEMP_DIR', tmp_path)
    source = tmp_path / 'source.mp4'
    source.write_bytes(b'media')
    image = tmp_path / 'frame.jpg'
    image.write_bytes(b'frame')
    service = object.__new__(module.CommentaryServiceEnhanced)
    progress = []
    service._emit_progress = lambda _, percent, message: progress.append(percent)
    transcribed = []

    def transcribe(video_path):
        transcribed.append(str(video_path))
        return [{'start': 1., 'end': 2., 'text': '先把文件送回办公室。', 'speaker_id': None}]

    monkeypatch.setattr(module.CommentaryServiceEnhanced, '_transcribe_local_dialogue',
                        staticmethod(transcribe))
    calls = []
    def analyze(*_, progress_callback, **__):
        progress_callback(100, '关键帧提取完成')
        return {'duration': 16, 'scenes': [
            {'id': i + 10, 'start_time': i * 4, 'end_time': (i + 1) * 4} for i in range(4)],
            'keyframes': [{'scene_id': 13, 'timestamp': 14, 'image_path': str(image)}],
            'descriptions': [{'scene_id': 10, 'timestamp': 2, 'description': '手将两个土豆放在桌上。'}]}
    def cloud(*_, **kwargs):
        calls.append(kwargs['model_type'])
        return '手将土豆切成块。'
    def filter_scenes(scenes, **kwargs):
        scenes[-1]['id'] = 0  # 模拟评分器重编号
        return [scenes[-1]]
    monkeypatch.setattr('backend.engine.scene_scorer.score_and_filter_scenes', filter_scenes)
    service.vision_analyzer = SimpleNamespace(analyze_video=analyze)
    service.multi_model = SimpleNamespace(analyze_image=cloud)
    model = ['vision-A']
    service.config_manager = SimpleNamespace(global_config=SimpleNamespace(strict_ai_results=False),
        normalize_vision_provider=lambda name: name, get_vision_model=lambda _: model[0],
        get_vision_base_url=lambda _: 'https://example.com/v1')
    cfg = {'vision_model': 'custom_vision'}
    first = service._analyze_video(str(source), 'test', cfg)
    assert first['scenes'][0]['id'] == 13 and first['original_scenes'][-1]['id'] == 13
    assert 'enhanced_description' not in first['descriptions'][0]
    assert first['descriptions'][1]['enhanced_description'] == '手将土豆切成块。'
    assert first['descriptions'][1]['scene_id'] == 13
    # 云端画面分析同样必须提供本机 ASR 转写的对白证据，写稿才可引用台词。
    assert first['dialogue_segments'][0]['text'] == '先把文件送回办公室。'
    assert transcribed == [str(source)]
    assert progress == sorted(progress) and max(progress) < 30
    service._analyze_video(str(source), 'test', cfg)
    assert calls == ['custom_vision']
    model[0] = 'vision-B'
    service._analyze_video(str(source), 'test', cfg)
    assert calls == ['custom_vision', 'custom_vision']


def extract_function(template, name):
    source = (Path(__file__).resolve().parents[1] / 'frontend' / 'templates' / template).read_text(encoding='utf-8')
    return re.search(r'        (?:async )?function ' + name + r'\([^\n]*\) \{.*?\n        \}', source, re.S).group()


def test_commentary_page_rejects_invalid_drafts_and_preserves_rewrite_settings():
    functions = ['buildCommentaryScriptRequest', 'getCommentaryScriptTargetDuration',
                 'requestCommentaryScript', 'getCommentaryVisionSignature']
    script = '\n'.join(extract_function('commentary.html', name) for name in functions) + '''
const assert = require('node:assert/strict');
const values = {durationModeCommentary:'full', scriptLength:'short', scriptStructure:'direct', cxNarrativeView:'first'};
const document = {getElementById(id) { return {value:values[id]}; }};
const window = {commentaryTargetSeconds:40};
const getActivePromptTemplate = () => ({template_key:'custom', prompt_template:'keep {SCENE_ANALYSIS}', source:'manual'});
const getSelectedLlmRequestValue = () => 'system-default';
const normalizeBrandKeysInPayload = p => p;
let response;
const API = {post: async (url, payload) => {
    assert.equal(url, '/api/commentary/generate-script');
    assert.equal(payload.config.strict_timeline, true);
    assert.equal(payload.config.custom_prompt, 'keep {SCENE_ANALYSIS}');
    return response;
}};
(async () => {
    const first = buildCommentaryScriptRequest();
    assert.equal(first.config.target_duration_seconds, null);
    values.durationModeCommentary = 'custom';
    assert.equal(buildCommentaryScriptRequest().config.target_duration_seconds, 40);
    const next = buildCommentaryScriptRequest({previousRequest:first, tone:'calm'});
    assert.deepEqual(next.config, {...first.config, emotion_tone:'calm'});
    assert.equal(next.config.custom_prompt, 'keep {SCENE_ANALYSIS}');
    assert.equal(next.config.narrativeView, 'first');
    const visionSignature = (vision_model, shots) => getCommentaryVisionSignature('video', null, {shots}, {vision_model});
    assert.notEqual(visionSignature('a', [1]), visionSignature('b', [1]));
    assert.notEqual(visionSignature('a', [1]), visionSignature('a', [2]));
    for (response of [{code:1,msg:'视觉证据不足'}, {code:0,data:{segments:[]}},
        {code:0,data:{opening:'', closing:'', segments:[{text:'有效'},{text:''}]}}]) {
        await assert.rejects(requestCommentaryScript(next));
    }
    response = {code:0,data:{opening:'', closing:'', segments:[{text:'切开番茄。'}]}};
    assert.equal((await requestCommentaryScript(next)).text, '切开番茄。');
})().catch(e => {process.stderr.write(e.stack);process.exitCode=1;});'''
    result = subprocess.run(['node'], input=script, text=True, capture_output=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr


def test_commentary_rejects_failed_or_invalid_export_responses():
    function = '\n'.join(extract_function('commentary.html', name) for name in (
        'isReadyVoiceSegment', 'commentaryBindingShots', 'commentarySyncOptions', 'serializeCommentarySyncInput',
        'commentarySyncInputKey', 'getCurrentCommentarySync', 'psExportDraft'
    ))
    script = '''const assert = require('node:assert/strict');
const sync = {strict_timeline:true, sync_id:'render-1', timeline:[{subtitle_text:'test', strict_render:{end_frame:30}}]};
const window = {currentProjectId:'p', uploadedVideoPath:'source.mp4', psSyncData:sync,
    commentaryShotsData:[{id:1, start:0}, {id:2, start:2}]};
const scriptField = {value:'正文'};
const elements = {script:scriptField, commentaryInsertOriginalAudio:{checked:true},
    commentaryOriginalAudioMode:{value:'ratio'}, commentaryOriginalAudioRatio:{value:'20'},
    commentaryOriginalClipInterval:{value:'3'}, commentaryOriginalClipDuration:{value:'3'}, originalVolume:{value:'20'}};
const document = {getElementById: id => elements[id] || null};
const messages = [];
const Notification = Object.fromEntries(['warning','error','success'].map(k => [k, msg => messages.push([k,msg])]));
let response;
let calls = 0;
const API = {post: async (url, body) => {
 calls++;
 assert.equal(url, '/api/commentary/export-jianying-draft');
 assert.equal(body.strict_timeline, true);
 assert.equal(body.project_id, 'p');
 assert.equal(body.sync_id, 'render-1');
 assert.ok(!('timeline' in body));
 return response;
}};
''' + function + '''
(async () => {
window.psSyncInputKey = commentarySyncInputKey();
scriptField.value = '改稿';
await psExportDraft({});
assert.equal(calls, 0);
assert.equal(messages[0][0], 'warning');
scriptField.value = '正文';
window.uploadedVideoPath = 'replacement.mp4';
await psExportDraft({});
assert.equal(calls, 0);
window.uploadedVideoPath = 'source.mp4';
window.commentaryTargetSeconds = 24;
await psExportDraft({});
assert.equal(calls, 0, 'target change must block the old render');
window.commentaryTargetSeconds = null;
for (const [id, field, changed] of [
    ['commentaryInsertOriginalAudio', 'checked', false], ['originalVolume', 'value', '0'],
    ['commentaryOriginalAudioMode', 'value', 'interval'], ['commentaryOriginalAudioRatio', 'value', '40'],
    ['commentaryOriginalClipInterval', 'value', '4'], ['commentaryOriginalClipDuration', 'value', '5']
]) {
    const initial = elements[id][field];
    elements[id][field] = changed;
    await psExportDraft({});
    assert.equal(calls, 0, `${id} must block the old render`);
    elements[id][field] = initial;
}
window.commentaryShotsData.reverse();
await psExportDraft({});
assert.equal(calls, 0, 'shot order must block the old render');
window.commentaryShotsData = [{start:0,id:1}, {start:2,id:2}];
assert.equal(getCurrentCommentarySync(), sync, 'object key order must not invalidate identical shots');
window.psSyncData = null;
window.__currentCommentaryProject = {config:{workbench:{puppet_sync:sync}}};
await psExportDraft({});
assert.equal(calls, 0);
window.psSyncData = sync;
for (response of [{code:1,msg:'failed'}, {success:true}, {code:0,data:[]}, {code:0,data:{}}, {code:0,data:null}]) {
 messages.length = 0; const btn = {}; await psExportDraft(btn);
 assert.equal(messages.filter(x => x[0] === 'success').length, 0, JSON.stringify(response));
 assert.equal(messages[0][0], 'error'); assert.equal(btn.disabled, false);
}
for (const encrypted of [true, false]) {
 response = {code:0, data:{draft_path:'draft', native_jianying_project:true,client_version_info:{version:'6.0',draft_encrypted:encrypted}}};
 messages.length = 0; await psExportDraft({});
 assert.ok(messages.some(x => x[1].includes('兼容性未验证')));
 assert.ok(!messages.some(x => /无法打开|禁止打开|自动扫描|不加密，可直接打开/.test(x[1])));
}
})().catch(e => {process.stderr.write(e.stack);process.exitCode=1;});'''
    result = subprocess.run(['node'], input=script, text=True, capture_output=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr


def test_settings_load_applies_inner_settings_payload():
    script = extract_function('settings.html', 'loadSettings') + '''
const assert = require('node:assert/strict');
const settings = {file:{autoSaveInterval:5}};
const loading = {};
let applied;
const showLoading = () => loading;
const hideLoading = value => assert.equal(value, loading);
const applySettings = value => { applied = value; };
const layer = {msg() { assert.fail('settings request should succeed'); }};
const apiRequest = (url, method, body, success) => {
    assert.equal(url, '/api/settings');
    assert.equal(method, 'GET');
    success({code:0, data:settings});
};
loadSettings();
assert.equal(applied, settings);
assert.equal(applied.file.autoSaveInterval, 5);
'''
    result = subprocess.run(['node'], input=script, text=True, capture_output=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('scenario', ['new_project', 'existing_project', 'failed_create_retry', 'concurrent_create',
                                      'stale_during_create', 'stale_during_save', 'stale_during_render'])
def test_commentary_puppet_sync_ensures_project_and_awaits_saves(scenario):
    functions = ['isReadyVoiceSegment', 'ensureCommentaryProject', 'isCommentarySegmentBound',
                 'commentaryBindingShots', 'commentarySyncOptions', 'serializeCommentarySyncInput',
                 'commentarySyncInputKey', 'getCurrentCommentarySync', 'invalidateCommentarySync', 'psPuppetSync']
    script = '\n'.join(extract_function('commentary.html', name) for name in functions) + '''
const assert = require('node:assert/strict');
const scenario = SCENARIO;
let currentProjectId = null;
const window = {
    uploadedVideoPath:'source.mp4',
    psVoicesData:[{id:'s1', status:'ready', audio_path:'voice.wav', text:'切开番茄。', scene_id:1, start_time:0, end_time:3, source_video:'source.mp4'}],
    psSegmentData:{shots:[{id:1, start:0, end:3}]}
};
const elements = {projectName:{value:'测试项目'}, script:{value:'切开番茄。'}, psSyncResult:{innerHTML:''}};
const document = {getElementById: id => elements[id] || null};
const stored = new Map();
const sessionStorage = {setItem:(key, value) => stored.set(key, String(value)), getItem:key => stored.get(key) || null};
const events = [];
const messages = [];
const Notification = Object.fromEntries(['warning','error','success'].map(kind => [kind, message => {
    messages.push([kind, message]);
    if (kind === 'success') events.push('success');
}]));
const getApiErrorMessage = e => e.message;
let createCount = 0;
let syncCount = 0;
let saveCount = 0;
let failCreate = scenario === 'failed_create_retry';
let releaseCreate;
const createGate = new Promise(resolve => { releaseCreate = resolve; });
const API = {post:async (url, body) => {
    if (url === '/api/commentary/create') {
        createCount++;
        events.push('create');
        assert.equal(body.video_path, 'source.mp4');
        if (scenario === 'concurrent_create') await createGate;
        if (scenario === 'stale_during_create') window.psSegmentData.shots[0].end = 4;
        if (failCreate) return {code:1, msg:'创建失败'};
        return {code:0, data:{project_id:'project-1'}};
    }
    assert.equal(url, '/api/commentary/puppet-sync');
    assert.equal(body.project_id, 'project-1');
    assert.equal(body.strict_timeline, true);
    assert.equal(body.voices[0].scene_id, 1);
    assert.equal(currentProjectId, 'project-1');
    assert.equal(window.currentProjectId, 'project-1');
    assert.equal(sessionStorage.getItem('current_project_id'), 'project-1');
    assert.equal(events[events.length - 1], 'save:end', 'sync must await the initial save');
    syncCount++;
    events.push('sync');
    assert.deepEqual(body.shots, savedOptions.shots);
    assert.equal(body.target_duration_seconds, savedOptions.target_duration_seconds);
    assert.deepEqual([body.insert_original_audio, body.original_audio_mode, body.original_audio_ratio,
        body.original_clip_interval, body.original_clip_duration, body.original_audio_volume],
        Object.values(savedOptions.original_audio_plan));
    if (scenario === 'stale_during_render') window.commentaryTargetSeconds = 42;
    return {code:0, data:{strict_timeline:true, sync_id:'render-1', timeline:[{start:0, end:3, subtitle_text:'切开番茄。', strict_render:{end_frame:90}}]}};
}};
let savedOptions;
const saveCommentaryWorkbenchState = async options => {
    if (savedOptions) assert.equal(options, savedOptions);
    savedOptions = options;
    if (scenario === 'stale_during_save') window.commentaryTargetSeconds = 24;
    assert.equal(currentProjectId, 'project-1');
    assert.equal(window.currentProjectId, 'project-1');
    assert.equal(sessionStorage.getItem('current_project_id'), 'project-1');
    saveCount++;
    events.push('save:start');
    await new Promise(resolve => setImmediate(resolve));
    events.push('save:end');
    return true;
};
(async () => {
    if (scenario === 'existing_project') {
        currentProjectId = window.currentProjectId = 'project-1';
        sessionStorage.setItem('current_project_id', 'project-1');
    }
    const btn = {};
    if (scenario === 'concurrent_create') {
        const first = psPuppetSync(btn);
        const second = psPuppetSync({});
        await new Promise(resolve => setImmediate(resolve));
        assert.equal(createCount, 1, 'overlapping calls must share project creation');
        assert.equal(syncCount, 0, 'sync must wait for creation');
        releaseCreate();
        await Promise.all([first, second]);
        assert.equal(createCount, 1);
        assert.ok(syncCount >= 1);
    } else {
        await psPuppetSync(btn);
        if (scenario.startsWith('stale_during_')) {
            assert.equal(syncCount, scenario === 'stale_during_render' ? 1 : 0);
            assert.equal(saveCount, scenario === 'stale_during_create' ? 0 : 1);
            assert.equal(getCurrentCommentarySync(), null);
            assert.equal(btn.disabled, false);
            assert.ok(!messages.some(([kind]) => kind === 'success'));
            return;
        }
        if (scenario === 'failed_create_retry') {
            assert.equal(createCount, 1);
            assert.equal(syncCount, 0, 'failed creation must not sync');
            assert.equal(saveCount, 0);
            assert.ok(!messages.some(([kind]) => kind === 'success'));
            assert.equal(window.currentProjectId || null, null);
            assert.equal(currentProjectId, null);
            assert.equal(sessionStorage.getItem('current_project_id'), null);
            assert.equal(btn.disabled, false, 'failed creation must allow retry');
            failCreate = false;
            events.length = 0;
            await psPuppetSync(btn);
        }
        assert.equal(createCount, scenario === 'existing_project' ? 0 : scenario === 'failed_create_retry' ? 2 : 1);
        assert.equal(syncCount, 1);
        assert.equal(saveCount, 2);
        assert.deepEqual(events, [
            ...(scenario === 'existing_project' ? [] : ['create']),
            'save:start', 'save:end', 'sync', 'save:start', 'save:end', 'success'
        ]);
    }
    assert.equal(btn.disabled, false);
    assert.equal(currentProjectId, 'project-1');
    assert.equal(window.currentProjectId, 'project-1');
    assert.equal(sessionStorage.getItem('current_project_id'), 'project-1');
    assert.equal(getCurrentCommentarySync().sync_id, 'render-1');
    assert.deepEqual(window.psSyncData.timeline[0].strict_render, {end_frame:90});
    assert.ok(messages.some(([kind]) => kind === 'success'));
})().catch(e => {process.stderr.write(e.stack);process.exitCode=1;});
'''.replace('SCENARIO', json.dumps(scenario))
    result = subprocess.run(['node'], input=script, text=True, capture_output=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('scenario', ['direct', 'task', 'reopen', 'stale_render', 'stale_options', 'switched_project'])
def test_commentary_process_restores_final_server_workbench(scenario):
    functions = ['isReadyVoiceSegment', 'isCommentarySegmentBound', 'clearCommentaryBinding',
                 'commentaryBindingShots', 'commentarySyncOptions', 'serializeCommentarySyncInput',
                 'commentarySyncInputKey', 'getCurrentCommentarySync', 'invalidateCommentarySync',
                 'restoreCommentaryProject', 'finishCommentaryProcess', 'watchCommentaryProcessTask']
    script = '\n'.join(extract_function('commentary.html', name) for name in functions) + '''
const assert = require('node:assert/strict');
const scenario = SCENARIO;
const voice = {id:'s1', text:'新文稿', revision:2, scene_id:1, start_time:0, end_time:3,
    source_video:'source.mp4', audio_path:'voice.wav', status:'ready'};
const sync = {strict_timeline:true, sync_id:'new-render', timeline:[{strict_render:{end_frame:90}}]};
const project = {id:'p1', status:'completed', config:{video_path:'source.mp4', script:'新文稿',
    workbench:{voice_segments:[voice], shot_segmentation:{shots:[{id:1}]}, puppet_sync:sync,
       puppet_sync_input_key:'stale-browser-key'}}, result:{output_path:'video.mp4', strict_commentary_render:{...sync,
       sync_options:{shots:[{id:1}], target_duration_seconds:scenario === 'stale_options' ? 12 : null,
           original_audio_plan:{enabled:false, mode:'ratio', target_ratio:0.2, legacy_interval:3, legacy_clip_duration:3, volume:0.2}},
       script:'新文稿', voice_snapshot:[['s1','新文稿',scenario === 'stale_render' ? 1 : 2,1,0,3,'source.mp4','voice.wav']]}}};
let currentProjectId = 'p1', currentOutputPath = null;
let selectedTTSEngine, selectedCommentaryVoice;
const window = {currentProjectId, uploadedVideoPath:'source.mp4', psVoicesData:[]};
const elements = {script:{value:'旧文稿'}, psSyncResult:{}};
const document = {getElementById:id => elements[id] || null};
const updateCommentaryDurationUI = () => {};
const updateCommentaryOriginalAudioUI = () => {};
const _renderSegmentCompleted = (shots, el, btn, persist) => { assert.equal(persist, false); };
const renderCommentaryVoiceState = () => {};
const getProgressMessage = () => '';
const updateProgress = () => {};
const Notification = {error:assert.fail, info() {}, success() {}, warning() {}};
let output;
const showResult = path => { output = path; };
const requests = [];
const fetch = async (url, options) => {
    assert.ok(!options || !options.method || options.method === 'GET', 'restoring must never write back');
    requests.push(url);
    if (url === '/api/tasks/t1') return {ok:true,json:async () => ({data:{status:'completed',
        output_data: JSON.stringify({result:{output_path:'video.mp4', puppet_sync:sync}})}})};
    assert.equal(url, '/api/projects/p1');
    return {ok:true,json:async () => {
        if (scenario === 'switched_project') window.currentProjectId = currentProjectId = 'p2';
        return {data:project};
    }};
};
const isCurrent = () => window.currentProjectId === 'p1';
(async () => {
    if (scenario === 'task') await watchCommentaryProcessTask('t1', 'p1', isCurrent);
    else if (scenario === 'reopen' || scenario === 'stale_render') await restoreCommentaryProject('p1');
    else await finishCommentaryProcess('p1', {output_path:'video.mp4', puppet_sync:sync}, isCurrent);
    assert.deepEqual(requests, scenario === 'task' ? ['/api/tasks/t1','/api/projects/p1'] : ['/api/projects/p1']);
    if (scenario === 'switched_project') {
        assert.equal(window.currentProjectId, 'p2');
        assert.equal(elements.script.value, '旧文稿');
        assert.equal(output, undefined);
        return;
    }
    assert.equal(output, 'video.mp4');
    assert.equal(elements.script.value, '新文稿');
    assert.equal(window.psVoicesData[0].audio_path, 'voice.wav');
    assert.equal(window.commentaryShotsData[0].id, 1);
    if (scenario.startsWith('stale_')) assert.equal(getCurrentCommentarySync(), null);
    else assert.equal(getCurrentCommentarySync(), sync);
})().catch(e => {process.stderr.write(e.stack);process.exitCode=1;});
'''.replace('SCENARIO', json.dumps(scenario))
    result = subprocess.run(['node'], input=script, text=True, capture_output=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('http_ok, code', [(False, 0), (True, 1), (True, 0)])
def test_commentary_workbench_save_reports_failure_and_only_updates_on_success(http_ok, code):
    script = extract_function('commentary.html', 'saveCommentaryWorkbenchState') + '''
const assert = require('node:assert/strict');
const httpOk = HTTP_OK;
const code = RESPONSE_CODE;
const original = {id:'project-1', config:{script:'旧文案'}};
const updated = {id:'project-1', config:{script:'新文案'}};
const window = {currentProjectId:'project-1', __currentCommentaryProject:original};
const document = {getElementById:() => null};
const commentarySyncOptions = () => ({shots:[{id:1}], target_duration_seconds:null, original_audio_plan:{enabled:false}});
const getCurrentCommentarySync = () => null;
const errors = [];
const Notification = {error:message => errors.push(message)};
let requests = 0;
const fetch = async (url, options) => {
    requests++;
    assert.equal(url, '/api/projects/project-1');
    assert.equal(options.method, 'PUT');
    assert.ok(JSON.parse(options.body).config.workbench);
    return {ok:httpOk, status:httpOk ? 200 : 500,
        json:async () => ({code, msg:'保存失败', data:updated})};
};
(async () => {
    const result = await saveCommentaryWorkbenchState();
    assert.equal(requests, 1);
    if (httpOk && code === 0) {
        assert.equal(result, true);
        assert.equal(window.__currentCommentaryProject, updated);
        assert.equal(errors.length, 0);
    } else {
        assert.equal(window.__currentCommentaryProject, original, 'failed saves must preserve current project');
        assert.equal(result, false);
        assert.equal(errors.length, 1);
        assert.ok(errors[0]);
    }
})().catch(e => {process.stderr.write(e.stack);process.exitCode=1;});
'''.replace('HTTP_OK', json.dumps(http_ok)).replace('RESPONSE_CODE', json.dumps(code))
    result = subprocess.run(['node'], input=script, text=True, capture_output=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr


def test_remix_compatibility_does_not_infer_openability():
    function = extract_function('remix.html', 'rxClientCompatibilityTip')
    script = function + '''
const assert = require('node:assert/strict');
for (const info of [null, {}, {version:'6.0',draft_encrypted:true}, {version:'5.9',draft_encrypted:false}]) {
 const tip = rxClientCompatibilityTip(info);
 assert.ok(tip.includes('兼容性未验证'));
 assert.ok(!/禁止打开|无法打开|不加密，可直接打开/.test(tip));
}
'''
    result = subprocess.run(['node'], input=script, text=True, capture_output=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr
