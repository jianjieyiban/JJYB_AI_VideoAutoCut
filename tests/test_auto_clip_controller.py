import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

import backend.engine.puppet_sync_engine as puppet_sync_module
from backend.engine.auto_clip_controller import AutoClipController
from backend.engine.puppet_sync_engine import PuppetSyncEngine
from backend.engine.script_generator import (
    LocalStoryEvidenceIncompleteError,
    LocalStoryFormatError,
    ScriptGenerator,
)


@pytest.mark.parametrize('raw', [' ```json\n{"a":1}\n```\n', '```JSON\r\n{"a":1}\r\n```', '```\n{"a":1}\n```'])
def test_local_story_json_accepts_one_complete_fence(raw):
    assert ScriptGenerator.parse_local_story_json(raw) == {'a': 1}


@pytest.mark.parametrize('raw', [
    '说明\n```json\n{}\n```', '```json\n{}\n```\n说明', '```json\n{}', '```python\n{}\n```',
    '```json\n{}\n```\n```json\n{}\n```', '{} {}', '```json\n[]\n```',
    '```json\n{"nested":{"a":1,"a":2}}\n```', '```json\n{"a":NaN}\n```',
    '```json\n{"a":1e999}\n```', None,
])
def test_local_story_json_rejects_invalid_wrapping_or_payload(raw):
    with pytest.raises(LocalStoryFormatError):
        ScriptGenerator.parse_local_story_json(raw)


def _story_scene(scene_id, start, entries):
    return {'scene_id': scene_id, 'start_time': start, 'end_time': start + 10,
            'visual_evidence': entries, 'dialogue_evidence': []}


def _story_entry(key, start):
    return {'id': key, 'start': start, 'end': start + 1, 'source': 'visual', 'text': key}


def _window_result(events=(), non_plot=()):
    return json.dumps({'events': [{'text': text, 'evidence_ids': ids} for text, ids in events],
                       'non_plot_ids': list(non_plot)})


@pytest.mark.parametrize('non_plot', [[], ['visual-1']])
def test_local_story_window_retries_atomically_with_exact_missing_and_conflicting_ids(non_plot):
    scenes = [_story_scene(1, 0, [_story_entry('visual-1', 0), _story_entry('visual-2', 5)])]
    prompts = []

    def write(prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            return _window_result([('作废事件', ['visual-1'])], non_plot)
        return _window_result([('已验证开端', ['visual-1']), ('已验证结局', ['visual-2'])])

    events = ScriptGenerator.local_story_events(write, scenes, 12000)
    assert events == [{'id': 1, 'text': '已验证开端', 'evidence_ids': ['visual-1']},
                      {'id': 2, 'text': '已验证结局', 'evidence_ids': ['visual-2']}]
    assert len(prompts) == 2
    assert '"missing_ids":["visual-2"]' in prompts[1]
    conflicts = json.dumps(non_plot, separators=(',', ':'))
    assert f'"conflicting_ids":{conflicts}' in prompts[1]
    assert '若没有应排除的证据，non_plot_ids 必须为 []' in prompts[0]
    assert '已用于事件的 ID 不得再放入 non_plot_ids' in prompts[1]
    assert prompts[0].split('\n## 窗口证据\n')[1] == prompts[1].split('\n## 窗口证据\n')[1]


def test_local_story_window_shrinks_in_time_order_without_losing_evidence():
    entries = [_story_entry(f'visual-{i}', i) for i in range(1, 5)]
    scenes = [_story_scene(20, 3, entries[:1:-1]), _story_scene(10, 0, entries[1::-1])]
    scenes[1]['end_time'] = 3
    received = []

    def write(prompt):
        window = json.loads(prompt.split('\n## 窗口证据\n')[1])
        rows = [entry for scene in window for entry in scene['evidence']]
        assert all(scene['start_time'] == (0 if scene['scene_id'] == 10 else 3) for scene in window)
        assert rows == [entries[int(row['id'].split('-')[1]) - 1] for row in rows]
        received.append([row['id'] for row in rows])
        assert len(received) <= 2 * (2 * len(entries) - 1)
        if len(rows) > 1:
            return _window_result([('作废的部分事件', [rows[0]['id']])])
        return _window_result([(rows[0]['text'], [rows[0]['id']])])

    events = ScriptGenerator.local_story_events(write, scenes, 12000)
    assert [row['text'] for row in events] == [row['id'] for row in entries]
    assert [ids[0] for ids in received if len(ids) == 1] == [row['id'] for row in entries]


@pytest.mark.parametrize('count', [1, 2])
def test_local_story_correction_read_timeout_splits_or_fails_closed(monkeypatch, count):
    import requests
    from backend.config.ai_config import AIRequestError
    from backend.services.commentary_service_enhanced import CommentaryServiceEnhanced

    entries = [_story_entry(f'visual-{i}', i) for i in range(1, count + 1)]
    scenes = [_story_scene(1, 0, entries)]
    received = []
    monkeypatch.setenv('JJYB_LOCAL_STORY_URL', 'http://127.0.0.1:18888/v1/chat/completions')
    monkeypatch.setenv('JJYB_LOCAL_STORY_MODEL', 'local-test')

    def post(session, url, **kwargs):
        assert session.trust_env is False and kwargs['allow_redirects'] is False
        prompt = kwargs['json']['messages'][0]['content']
        rows = json.loads(prompt.split('\n## 窗口证据\n')[1])[0]['evidence']
        received.append(rows)
        if len(received) == 1:
            content = _window_result([('作废事件', ['visual-1'])] if count > 1 else [])
        elif len(received) == 2:
            assert '重做整个窗口' in prompt
            raise requests.ReadTimeout('内部请求细节')
        else:
            content = _window_result([(rows[0]['id'], [rows[0]['id']])])
        return Mock(status_code=200, json=Mock(return_value={'choices': [{'message': {'content': content}}]}))

    monkeypatch.setattr(requests.Session, 'post', post)
    writer = CommentaryServiceEnhanced._local_story_writer({})
    if count == 1:
        with pytest.raises(AIRequestError, match='本机文案模型响应超时'):
            ScriptGenerator.local_story_events(writer, scenes, 12000)
        assert received == [entries, entries]
    else:
        events = ScriptGenerator.local_story_events(writer, scenes, 12000)
        assert received == [entries, entries, entries[:1], entries[1:]]
        assert [row['text'] for row in events] == ['visual-1', 'visual-2']


def test_local_story_window_budget_skips_oversized_retry_but_keeps_all_evidence():
    scenes = [_story_scene(1, 0, [_story_entry('visual-1', 0), _story_entry('visual-2', 5)])]
    full_result = _window_result([('开端', ['visual-1']), ('结局', ['visual-2'])])
    probe = Mock(return_value=full_result)
    ScriptGenerator.local_story_events(probe, scenes, 12000)
    budget = len(probe.call_args.args[0].encode('utf-8'))
    visited = []

    def write(prompt):
        assert len(prompt.encode('utf-8')) <= budget
        ids = [row['id'] for scene in json.loads(prompt.split('\n## 窗口证据\n')[1])
               for row in scene['evidence']]
        visited.append(ids)
        return _window_result() if len(ids) > 1 else _window_result([(ids[0], ids)])

    events = ScriptGenerator.local_story_events(write, scenes, budget)
    assert visited == [['visual-1', 'visual-2'], ['visual-1'], ['visual-2']]
    assert [row['evidence_ids'] for row in events] == [['visual-1'], ['visual-2']]


@pytest.mark.parametrize('response, error_type, calls', [
    (_window_result(), LocalStoryEvidenceIncompleteError, 2),
    (_window_result([('无效引用', ['wrong-id'])]), LocalStoryFormatError, 1),
    (_window_result([('重复引用', ['visual-1', 'visual-1'])]), LocalStoryFormatError, 1),
])
def test_local_story_failed_window_never_reaches_outline(response, error_type, calls):
    scenes = [_story_scene(1, 0, [_story_entry('visual-1', 0)])]
    outline_writer = Mock()
    writer = Mock(return_value=response)
    with pytest.raises(error_type) as error:
        events = ScriptGenerator.local_story_events(writer, scenes, 12000)
        ScriptGenerator.local_story_outline(outline_writer, events)
    if isinstance(error.value, LocalStoryEvidenceIncompleteError):
        assert error.value.missing_ids == ('visual-1',)
        assert error.value.conflicting_ids == ()
    assert writer.call_count == calls
    outline_writer.assert_not_called()


@pytest.mark.parametrize('valid_audio', [True, False])
def test_reusable_narration_uses_actual_audio_duration(tmp_path, valid_audio):
    import wave
    from backend.services.commentary_service_enhanced import CommentaryServiceEnhanced

    if not shutil.which('ffprobe'):
        pytest.skip('需要 ffprobe 在 PATH 中')
    audio = tmp_path / '解说.wav'
    if valid_audio:
        with wave.open(str(audio), 'wb') as wav:
            wav.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
            wav.writeframes(b'\0' * 64000)
    else:
        audio.write_bytes(b'not audio')
    service = CommentaryServiceEnhanced.__new__(CommentaryServiceEnhanced)
    records = service._validated_voice_segment_records([
        {'voice_path': str(audio), 'duration': 2.0, 'text': '完整解说'},
    ])
    assert [record['duration'] for record in records] == ([4.0] if valid_audio else [])


def test_structured_voice_preserves_short_sentence_and_scene(tmp_path, monkeypatch):
    from backend.services import commentary_service as module

    service = module.CommentaryService.__new__(module.CommentaryService)
    monkeypatch.setattr(module, 'PROJECT_ROOT', tmp_path)
    service._probe_audio_duration = lambda path: 1.0

    def synthesize(**kwargs):
        Path(kwargs['output_path']).write_bytes(b'x' * 2048)
        return True

    service.tts_engine = Mock(default_engine='edge-tts', synthesize=synthesize)
    binding = {'scene_id': 0, 'start_time': 0.0, 'end_time': 3.0,
               'source_video': 'input.mp4', 'revision': 'r1'}
    result = service.generate_voices_from_script('', {'voice_id': 'test', 'engine': 'edge-tts'},
        segments=[{'id': 'one', 'text': '看。', **binding},
                  {'id': 'two', 'text': '杯子被移到桌子另一侧。', **binding}], with_details=True)
    assert [item['text'] for item in result['segments']] == ['看。', '杯子被移到桌子另一侧。']
    assert {key: result['segments'][0][key] for key in binding} == binding


def test_strict_service_exports_only_server_render(tmp_path, monkeypatch):
    from backend.services import commentary_service as module
    from backend.utils import jianying_detector

    monkeypatch.setattr(module, 'PROJECT_ROOT', tmp_path)
    source = tmp_path / 'source.mp4'
    source.write_bytes(b'media')
    stat = source.stat()
    saved = {'sync_id': 'fresh', 'strict_timeline': True, 'source_video': str(source),
             'source_size': stat.st_size, 'source_mtime_ns': stat.st_mtime_ns,
             'timeline': [{'subtitle_text': '服务端逐句字幕'}], 'voice_snapshot': [], 'script': ''}
    project = {'config': {'video_path': source.name, 'workbench': {'puppet_sync': {'sync_id': 'fresh'}}},
               'result': {'strict_commentary_render': saved}}
    service = module.CommentaryService.__new__(module.CommentaryService)
    saved['sync_options'] = {'shots': [], 'target_duration_seconds': None,
                             'original_audio_plan': {'enabled': False, 'mode': 'ratio', 'target_ratio': 0.2,
                                                     'legacy_interval': 3, 'legacy_clip_duration': 3, 'volume': 0.2}}
    service.db_manager = Mock()
    service.db_manager.get_project.return_value = project
    export = Mock(return_value={'native_jianying_project': False})
    monkeypatch.setattr(jianying_detector, 'export_draft_package', export)
    service.export_jianying_draft('p', [{'subtitle_text': '过时字幕'}], video_path='different.mp4',
                                  draft_dir=str(tmp_path), strict_timeline=True, sync_id='fresh')
    assert export.call_args.kwargs['render_id'] == 'fresh'
    assert export.call_args.kwargs['timeline'] == saved['timeline']
    assert export.call_args.kwargs['video_path'] == str(source)
    for stale in ('', 'previous'):
        with pytest.raises(ValueError, match='当前逐句同步结果'):
            service.export_jianying_draft('p', [], strict_timeline=True, sync_id=stale)
    project['config']['script'] = '新改的字幕'
    with pytest.raises(ValueError, match='已有修改'):
        service.export_jianying_draft('p', [], strict_timeline=True, sync_id='fresh')
    project['config']['script'] = ''
    for change in ({'target_duration_seconds': 24}, *(
        {'original_audio_plan': {key: value}} for key, value in (
            ('enabled', True), ('mode', 'interval'), ('target_ratio', 0.4), ('legacy_interval', 5),
            ('legacy_clip_duration', 4), ('volume', 0),
        )
    )):
        project['config'].update(change)
        with pytest.raises(ValueError, match='设置已有修改'):
            service.export_jianying_draft('p', [], strict_timeline=True, sync_id='fresh')
        project['config'].pop(next(iter(change)))
    project['config']['workbench']['shot_segmentation'] = {'shots': [{'id': 1}]}
    project['config']['workbench']['puppet_sync_input_key'] = 'forged-client-key'
    with pytest.raises(ValueError, match='设置已有修改'):
        service.export_jianying_draft('p', [], strict_timeline=True, sync_id='fresh')
    project['config']['workbench'].pop('shot_segmentation')
    snapshot = saved.pop('sync_options')
    with pytest.raises(ValueError, match='缺少原始设置快照'):
        service.export_jianying_draft('p', [], strict_timeline=True, sync_id='fresh')
    saved['sync_options'] = snapshot
    source.write_bytes(b'replaced media')
    with pytest.raises(ValueError, match='原视频已更换'):
        service.export_jianying_draft('p', [], strict_timeline=True, sync_id='fresh')
    export.assert_called_once()


@pytest.mark.parametrize('changed_while_rendering', [False, True])
def test_strict_puppet_sync_persists_actual_options(tmp_path, monkeypatch, changed_while_rendering):
    from backend.engine import puppet_sync_engine, storyboard_planner, video_processor
    from backend.services import commentary_service as module
    from backend.utils import intro_outro_detector

    monkeypatch.setattr(module, 'PROJECT_ROOT', tmp_path)
    monkeypatch.setattr(intro_outro_detector, 'compute_effective_ranges', lambda _: {})
    monkeypatch.setattr(storyboard_planner.StoryboardPlanner, 'plan', lambda *args, **kwargs: [{}])
    monkeypatch.setattr(video_processor, 'VideoProcessor', lambda: Mock(ffprobe_path='ffprobe'))
    monkeypatch.setattr('subprocess.run', Mock(return_value=Mock(stdout='{"format":{"duration":2}}', returncode=0)))
    for filename in ('source.mp4', 'voice.wav'):
        (tmp_path / filename).write_bytes(b'fixture')
    shot = {'id': 1, 'start': 0, 'end': 4}
    voice = {'id': 'one', 'text': '第一句', 'audio_path': 'voice.wav', 'source_video': 'source.mp4'}
    project = {'config': {'video_path': 'source.mp4', 'script': voice['text']}, 'result': {}}
    engine = Mock(last_original_audio_summary={})
    engine.match_shots_to_voices.return_value = [{'final_duration': 2}]
    monkeypatch.setattr(puppet_sync_engine, 'PuppetSyncEngine', lambda: engine)

    def render(**kwargs):
        if changed_while_rendering:
            project['config']['target_duration_seconds'] = 18
        kwargs['timeline'][0]['strict_render'] = {'render_id': 'strict', 'subtitle_path': 'out.srt',
                                                 'subtitle_text': voice['text'], 'end_frame': 60, 'fps': 30}
        return str(tmp_path / 'out.mp4')

    engine.render_timeline.side_effect = render
    service = module.CommentaryService.__new__(module.CommentaryService)
    service.db_manager = Mock()
    service.db_manager.get_project.side_effect = lambda _: json.loads(json.dumps(project))
    request = dict(video_path='source.mp4', shots={'shots': [shot]}, voices=[voice], project_id='p',
                   strict_timeline=True, insert_original_audio=True, original_audio_mode='RATIO',
                   original_audio_ratio=0.5, original_audio_volume=0, target_duration_seconds='2')
    if changed_while_rendering:
        with pytest.raises(ValueError, match='同步设置已有修改'):
            service.puppet_sync_commentary(**request)
        service.db_manager.update_project.assert_not_called()
        assert project['config']['target_duration_seconds'] == 18
        return

    assert service.puppet_sync_commentary(**request)['sync_id'] == 'strict'
    persisted = service.db_manager.update_project.call_args.args[1]
    saved = persisted['result']['strict_commentary_render']['sync_options']
    assert saved == {'shots': [shot], 'target_duration_seconds': 2,
                     'original_audio_plan': {'enabled': True, 'mode': 'ratio', 'target_ratio': 0.5,
                                             'legacy_interval': 3, 'legacy_clip_duration': 3, 'volume': 0}}
    assert saved == service._commentary_config_sync_options(persisted['config'])
    engine_args = engine.match_shots_to_voices.call_args.kwargs
    assert (engine_args['original_audio_mode'], engine_args['original_audio_volume'],
            engine_args['target_duration_seconds']) == ('ratio', 0, 2)


@pytest.mark.parametrize('change', [None, 'script', 'voices', 'source', 'write'])
def test_strict_full_process_persists_only_current_render(tmp_path, monkeypatch, change):
    from backend.services import checkpoint_service, commentary_service, commentary_service_enhanced
    from backend.utils import jianying_detector

    for module in (commentary_service, commentary_service_enhanced):
        monkeypatch.setattr(module, 'PROJECT_ROOT', tmp_path)
    checkpoints = Mock()
    monkeypatch.setattr(checkpoint_service, 'get_checkpoint_service', lambda: checkpoints)
    source = tmp_path / 'source.mp4'
    source.write_bytes(b'source')
    output = tmp_path / 'final.mp4'
    output.write_bytes(b'x' * 1024)
    voice = {'id': 'one', 'text': '第一句。', 'revision': 'r1', 'audio_path': 'original.wav'}
    shots = [{'id': 0, 'start_time': 0, 'end_time': 3}]
    project = {
        'config': {'video_path': source.name, 'script': voice['text'], 'workbench': {}},
        'result': {'previous_analysis': {'score': 1}},
    }
    request = {'strict_timeline': True, 'use_provided_script': True, 'script': voice['text'],
               'voice_segments': [voice], 'precomputed_shots': shots, 'target_duration_seconds': 2}
    service = commentary_service_enhanced.CommentaryServiceEnhanced.__new__(
        commentary_service_enhanced.CommentaryServiceEnhanced)
    service.db_manager = Mock()
    service.db_manager.get_project.side_effect = lambda _: json.loads(json.dumps(project))

    def update_project(_, data):
        if change == 'write':
            return None
        project.update(data)
        return project

    service.db_manager.update_project.side_effect = update_project
    service._emit_progress = Mock()
    service._analyze_video = Mock(return_value={'summary': '分析结果'})
    service._validated_voice_segment_records = Mock(return_value=[{**voice, 'voice_path': str(tmp_path / 'original.wav')}])
    service._concat_existing_voice_segments = Mock(return_value='joined.wav')
    service._build_workbench_storyboard = Mock(return_value=[{
        'timeline_start': 0, 'timeline_end': 1, 'subtitle_text': voice['text'],
    }])
    service._register_project_artifacts = Mock()

    def compose(*args):
        project['config']['workbench']['latest_choice'] = '渲染期间更新且不应被覆盖'
        project['result']['latest_result'] = True
        if change == 'script':
            project['config']['script'] = '新文案'
        elif change == 'voices':
            project['config']['workbench']['voice_segments'] = [{**voice, 'revision': 'r2'}]
        elif change == 'source':
            source.write_bytes(b'changed source')
        args[3]['storyboard_timeline'][0]['strict_render'] = {
            'render_id': 'strict-process', 'subtitle_path': str(tmp_path / 'strict.srt'),
            'fps': 30, 'start_frame': 0, 'end_frame': 60, 'subtitle_text': voice['text'],
        }
        return str(output)

    service._compose_final_video = compose
    response = service.process_video('p', str(source), request, task_id='task')
    if change:
        assert response['code'] == 1
        assert service.db_manager.update_task_status.call_args.args == ('task', 'failed')
        assert not any(call.args[1] == 'completed' for call in service.db_manager.update_task_status.call_args_list)
        assert 'strict_commentary_render' not in project['result']
        return

    assert response['code'] == 0, response
    sync = project['config']['workbench']['puppet_sync']
    assert sync['sync_id'] == 'strict-process'
    assert sync['timeline'][0]['strict_render']['end_frame'] == 60
    assert project['config']['workbench']['latest_choice'] == '渲染期间更新且不应被覆盖'
    assert project['config']['workbench']['shot_segmentation']['shots'] == shots
    persisted = project['result']
    saved = persisted['strict_commentary_render']
    assert persisted['previous_analysis'] == {'score': 1} and persisted['latest_result'] is True
    assert persisted['sync_results']['audio_text_sync']['subtitle_segments'][0]['end'] == 2
    assert (saved['source_video'], saved['source_size'], saved['source_mtime_ns']) == (
        str(source.resolve()), source.stat().st_size, source.stat().st_mtime_ns)
    assert response['data']['puppet_sync'] == sync
    task_output = service.db_manager.update_task_status.call_args.kwargs['output_data']
    assert task_output['puppet_sync'] == sync

    service_for_export = commentary_service.CommentaryService.__new__(commentary_service.CommentaryService)
    service_for_export.db_manager = service.db_manager
    export = Mock(return_value={'native_jianying_project': False})
    monkeypatch.setattr(jianying_detector, 'export_draft_package', export)
    service_for_export.export_jianying_draft('p', [], draft_dir=str(tmp_path), strict_timeline=True, sync_id=sync['sync_id'])
    assert export.call_args.kwargs['timeline'] == sync['timeline']
    assert export.call_args.kwargs['render_id'] == sync['sync_id']


def _ffmpeg() -> str:
    exe = shutil.which('ffmpeg')
    if not exe:
        pytest.skip('需要 ffmpeg 在 PATH 中')
    return exe


@pytest.fixture(scope='module')
def real_video(tmp_path_factory):
    """1 秒 320x240@30fps 真实测试视频（规范化环节需要真实媒体文件）。"""
    path = tmp_path_factory.mktemp('media') / 'clip.mp4'
    subprocess.run(
        [_ffmpeg(), '-hide_banner', '-loglevel', 'error',
         '-f', 'lavfi', '-i', 'testsrc=duration=1:size=320x240:rate=30',
         '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-y', str(path)],
        check=True)
    return str(path)


@pytest.fixture(scope='module')
def real_audio(tmp_path_factory):
    """1 秒 48kHz 立体声静音 MP3（ffprobe 时长探测需要真实音频）。"""
    path = tmp_path_factory.mktemp('media') / 'silence.mp3'
    subprocess.run(
        [_ffmpeg(), '-hide_banner', '-loglevel', 'error',
         '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo', '-t', '1',
         '-y', str(path)],
        check=True)
    return str(path)


@pytest.fixture
def controller(tmp_path):
    instance = AutoClipController.__new__(AutoClipController)
    instance.temp_dir = tmp_path
    instance.output_dir = tmp_path
    instance.config = {'tts_voice': 'test', 'subtitle_enabled': False}
    instance.tts_engine = Mock()
    instance.audio_normalizer = Mock()
    instance.audio_processor = Mock()
    instance.audio_processor.ffmpeg_path = _ffmpeg()
    instance.clipper = Mock()
    instance.composer = Mock()
    return instance


@pytest.mark.parametrize('config, explicit, expected', [
    ({}, None, 'bundled'),
    ({}, None, 'missing-bundled'),
    ({'bgm_enabled': False}, None, None),
    ({'bgm_volume': 0}, None, None),
    ({'bgm_path': 'custom'}, None, 'custom'),
    ({'bgm_path': 'custom'}, 'explicit', 'explicit'),
])
def test_workflow_resolves_bgm(controller, tmp_path, monkeypatch, config, explicit, expected):
    from backend.config import paths
    audio_dir = tmp_path / 'bundled'
    audio_dir.mkdir()
    monkeypatch.setattr(paths, 'AUDIO_DIR', audio_dir)
    bundled = audio_dir / '心理学治愈配乐.MP3'
    if expected != 'missing-bundled':
        bundled.write_bytes(b'audio')
    custom = tmp_path / 'custom.mp3'
    explicit_path = tmp_path / 'explicit.mp3'
    custom.write_bytes(b'audio')
    explicit_path.write_bytes(b'audio')
    controller.config.update(config)
    if config.get('bgm_path'):
        controller.config['bgm_path'] = str(custom)
    for step in ('_step1_analyze_video', '_step2_generate_script',
                 '_step3_generate_voiceover', '_step4_clip_videos'):
        setattr(controller, step, AsyncMock())
    controller._step5_compose_final_video = AsyncMock(return_value='out.mp4')
    asyncio.run(controller.auto_clip_workflow(
        'source.mp4', bgm_path=str(explicit_path) if explicit else None))
    actual = controller._step5_compose_final_video.call_args.args[2]
    if expected == 'bundled':
        assert actual == str(bundled)
    else:
        assert actual == ({'custom': str(custom), 'explicit': str(explicit_path)}.get(expected))


def test_invalid_bgm_stops_before_analysis(controller, tmp_path):
    controller.config['bgm_path'] = str(tmp_path / 'missing.mp3')
    controller._step1_analyze_video = AsyncMock(side_effect=AssertionError('不应开始分析'))
    with pytest.raises(FileNotFoundError, match='BGM'):
        asyncio.run(controller.auto_clip_workflow('source.mp4'))
    controller._step1_analyze_video.assert_not_called()


@pytest.mark.parametrize('broken', [False, True])
def test_composer_rejects_requested_unusable_bgm(real_video, tmp_path, monkeypatch, broken):
    import backend.engine.video_composer as module
    import backend.config.paths as paths
    monkeypatch.setattr(paths, 'resolve_output_path', lambda path, **kwargs: Path(path))
    bgm = tmp_path / 'bad.mp3'
    if broken:
        bgm.write_bytes(b'not audio')
    clip = Mock()
    clip.duration = 1.0
    clip.size = (320, 240)
    clip.without_audio.return_value = clip
    clip.write_videofile.side_effect = lambda filename, **kwargs: Path(filename).write_bytes(b'video')
    monkeypatch.setattr(module, 'VideoFileClip', Mock(return_value=clip))
    monkeypatch.setattr(module, 'AudioFileClip', Mock(side_effect=ValueError('invalid audio')))
    monkeypatch.setattr(module.VideoComposer, '_validate_output', Mock())
    with pytest.raises(RuntimeError, match='BGM'):
        module.VideoComposer(use_smart_volume=False).merge_materials(
            real_video, None, str(tmp_path / 'out.mp4'), bgm_path=str(bgm),
            options={'subtitle_enabled': False, 'keep_original_audio': False})
    clip.write_videofile.assert_not_called()
    clip.close.assert_called_once()


def test_tts_failure_reports_causes_and_removes_partial_audio(controller, tmp_path):
    controller.tts_engine.available_engines = ['edge-tts', 'gtts']
    controller.tts_engine.default_engine = 'edge-tts'

    def fail(text, output_path, engine=None, voice=None):
        Path(output_path).write_bytes(b'partial audio')
        Path(output_path).with_suffix('.timestamps.json').write_text('{}')
        controller.tts_engine.last_error = 'Google unavailable' if engine == 'gtts' else 'Edge refused'
        return False

    controller.tts_engine.synthesize.side_effect = fail
    with pytest.raises(RuntimeError, match='Narration segment 1') as error:
        asyncio.run(controller._step3_generate_voiceover({'narrations': [{'text': 'hello'}]}))
    assert 'Edge refused' in str(error.value)
    assert 'Google unavailable' in str(error.value)
    assert not list((tmp_path / 'audio').glob('*'))
    controller.audio_normalizer.normalize_audio_lufs.assert_not_called()


def test_tts_secondary_provider_success_records_fallback_notice(controller, tmp_path):
    """主引擎失败、gTTS 成功 → 记录英文回退提示，段正常产出。"""

    def synth(text, output_path, engine=None, voice=None):
        if engine == 'gtts':
            Path(output_path).write_bytes(b'gtts audio')
            return True
        return False

    controller.tts_engine.synthesize.side_effect = synth
    controller.tts_engine.available_engines = ['edge-tts', 'gtts']
    controller.tts_engine.last_error = 'Edge unavailable'
    controller.audio_normalizer.normalize_audio_lufs.return_value = False
    from backend.engine.auto_clip_controller import capture_tts_notices
    with capture_tts_notices() as notices:
        audio_files = asyncio.run(
            controller._step3_generate_voiceover({'narrations': [{'text': 'hello'}]})
        )
    assert Path(audio_files[0]['audio_path']).is_file()
    assert notices and 'Google TTS' in notices[-1]
    with capture_tts_notices() as next_notices:
        assert next_notices == []


def test_empty_video_clips_report_failure(controller):
    with pytest.raises(ValueError, match='Video clip list'):
        asyncio.run(controller._step5_compose_final_video([], [], None, 'out.mp4'))


def test_partial_clip_failure_stops_workflow(controller):
    controller.clipper.batch_clip_videos.return_value = ['one.mp4']
    script = {'narrations': [{'time_range': '0s-1s'}, {'time_range': '1s-2s'}]}
    with pytest.raises(RuntimeError, match='clips created'):
        asyncio.run(controller._step4_clip_videos('source.mp4', script))


def test_mismatched_audio_count_reports_failure(controller, real_video, real_audio):
    """提供了配音但数量与片段不齐 → 明确报错，不静默丢弃缺段。"""
    with pytest.raises(ValueError, match='narration audio counts do not match'):
        asyncio.run(controller._step5_compose_final_video(
            [real_video, real_video], [{'audio_path': real_audio}], None, 'out.mp4'))


def test_missing_export_is_not_reported_as_success(controller, real_video, tmp_path):
    """合成器返回了路径但文件未落盘 → 必须报"最终视频导出失败"，不误报成功。"""
    controller.composer.merge_materials.return_value = str(tmp_path / 'out.mp4')
    with pytest.raises(RuntimeError, match='Final video export failed'):
        asyncio.run(controller._step5_compose_final_video([real_video], [], None, 'out.mp4'))


def test_successful_export_without_narration_does_not_use_stale_audio(
        controller, real_video, tmp_path):
    """无配音导出：不残留旧音轨（audio_path 必须为 None），正常返回输出路径。"""
    (tmp_path / 'merged_audio.mp3').write_bytes(b'old audio')

    def compose(**kwargs):
        assert kwargs['audio_path'] is None
        (tmp_path / 'out.mp4').write_bytes(b'video')
        return kwargs['output_path']

    controller.composer.merge_materials.side_effect = compose
    result = asyncio.run(controller._step5_compose_final_video([real_video], [], None, 'out.mp4'))
    assert result == str(tmp_path / 'out.mp4')


def test_later_missing_audio_is_not_silently_dropped(
        controller, real_video, real_audio, tmp_path):
    """第1段配音存在、第2段缺失 → 在第2段处明确报错，不静默跳过继续导出。"""
    first = tmp_path / 'first.mp3'
    shutil.copy(real_audio, first)
    second = tmp_path / 'missing.mp3'
    with pytest.raises(RuntimeError, match='Narration audio for segment 2'):
        asyncio.run(controller._step5_compose_final_video(
            [real_video, real_video],
            [{'audio_path': str(first)}, {'audio_path': str(second)}],
            None, 'out.mp4'))


def test_puppet_slow_down_renders_full_target_duration(real_video, tmp_path):
    engine = PuppetSyncEngine()
    item = {
        'shot_id': 'slow', 'cut_strategy': 'slow_down',
        'source_start': 0, 'source_end': 1,
        'speed_factor': 0.5, 'final_duration': 2,
    }
    output = tmp_path / 'slow.mp4'
    assert engine._render_single_clip(real_video, item, output) == str(output)
    assert abs(engine._probe_duration(output) - 2) <= engine.ENCODING_DURATION_EPSILON


@pytest.mark.parametrize('voice_paths, missing', [
    (['missing.mp3'], True),
    (['present.mp3', 'missing.mp3'], True),
    ([], False),
])
def test_puppet_missing_voice_fails_but_no_voice_stays_silent(
        real_video, tmp_path, monkeypatch, voice_paths, missing):
    monkeypatch.setattr(puppet_sync_module, 'PROJECT_ROOT', tmp_path)
    (tmp_path / 'present.mp3').write_bytes(b'audio')
    engine = PuppetSyncEngine()
    commands = []

    def fake_ffmpeg(cmd, label, **kwargs):
        commands.append(label)
        (tmp_path / 'output' / 'videos').mkdir(parents=True, exist_ok=True)
        Path(cmd[-1]).write_bytes(b'media')

    monkeypatch.setattr(engine, '_run_ffmpeg', fake_ffmpeg)
    monkeypatch.setattr(engine, '_render_single_clip', lambda source, item, output: str(source))
    monkeypatch.setattr(engine, '_apply_transition', lambda path, *args: str(path))
    monkeypatch.setattr(engine, '_probe_duration', lambda path: 1.0)
    monkeypatch.setattr(engine, '_validate_rendered_media', lambda *args, **kwargs: None)
    timeline = [{
        'shot_id': 'narration', 'cut_strategy': 'direct',
        'source_start': 0, 'source_end': 1,
        'timeline_start': 0, 'timeline_end': 1,
        'final_duration': 1, 'voice_paths': voice_paths,
    }]
    if missing:
        with pytest.raises(FileNotFoundError, match='missing.mp3'):
            engine.render_timeline(real_video, timeline, str(tmp_path / 'out.mp4'))
        assert not any('生成配音空白段' in label for label in commands)
    else:
        assert engine.render_timeline(real_video, timeline, str(tmp_path / 'out.mp4'))
        assert any('生成配音空白段' in label for label in commands)


def test_narration_language_instruction_forces_output_language():
    from backend.engine.script_generator import (
        ScriptGenerator,
        narration_language_instruction,
    )
    assert 'English' in narration_language_instruction('en')
    assert 'English' in narration_language_instruction('en-US')
    assert narration_language_instruction('zh') == ''
    assert narration_language_instruction(None) == ''

    captured = {}

    def fake_provider(prompt):
        captured['prompt'] = prompt
        return '{"segments": []}'

    generator = ScriptGenerator(text_generator=fake_provider)
    vision = {
        'scenes': [{'id': 0, 'start_time': 0.0, 'end_time': 2.0, 'duration': 2.0}],
        'descriptions': [{'description': 'a cat'}],
    }
    generator.generate_script(vision_analysis=vision, narration_language='en')
    assert 'MUST be written in English' in captured['prompt']

    captured.clear()
    generator.generate_script(vision_analysis=vision)
    assert 'Output language' not in captured['prompt']


def test_step2_passes_narration_language_to_script_generator(controller, tmp_path):
    analysis = {'overall_activity_summaries': [
        {'time_range': '00:00:00-00:00:02', 'motion_score': 0.5, 'summary': 's'}
    ]}
    (tmp_path / 'analysis.json').write_text(json.dumps(analysis), encoding='utf-8')
    controller.script_generator = Mock()
    controller.script_generator.generate_script.return_value = {'segments': []}
    controller.config['narration_language'] = 'ja'
    asyncio.run(controller._step2_generate_script(str(tmp_path / 'analysis.json')))
    assert controller.script_generator.generate_script.call_args.kwargs['narration_language'] == 'ja'


@pytest.mark.parametrize('language', ['en', 'en-US', 'fr'])
def test_script_word_budget_preserves_reasonable_narration(language):
    from backend.engine.script_generator import ScriptGenerator

    text = 'Extraordinary adventures reveal beautiful landscapes beyond familiar mountain villages.'
    generator = ScriptGenerator(text_generator=lambda prompt: json.dumps({
        'segments': [{'scene_id': 0, 'text': text}],
    }))
    result = generator.generate_script(
        {'scenes': [{'id': 0, 'start_time': 0, 'end_time': 4}]},
        duration=4, narration_language=language)

    assert result['segments'][0]['text'] == text
    assert 'warning' not in result['segments'][0]


@pytest.mark.parametrize('segment_duration, target_duration', [(2, 20), (20, 2)])
def test_script_word_budget_truncates_only_at_complete_words(segment_duration, target_duration):
    from backend.engine.script_generator import ScriptGenerator

    text = 'Extraordinary adventures reveal beautiful landscapes beyond familiar mountain villages today.'
    generator = ScriptGenerator(text_generator=lambda prompt: json.dumps({
        'segments': [{'scene_id': 0, 'text': text}],
    }))
    result = generator.generate_script(
        {'scenes': [{'id': 0, 'start_time': 0, 'end_time': segment_duration}]},
        duration=target_duration, narration_language='en')

    segment = result['segments'][0]
    assert segment['text'] == ' '.join(text.split()[:5])
    assert segment['warning'].isascii()
    assert 'shortened' in segment['warning'].lower()


@pytest.mark.parametrize('language', [None, 'zh', 'zh-CN', 'ja', 'ko'])
def test_script_word_budget_keeps_cjk_character_behavior(language):
    from backend.engine.script_generator import ScriptGenerator

    text = '这是一个需要保持原有中文裁剪行为的测试文案'
    generator = ScriptGenerator(text_generator=lambda prompt: json.dumps({
        'segments': [{'scene_id': 0, 'text': text}],
    }))
    result = generator.generate_script(
        {'scenes': [{'id': 0, 'start_time': 0, 'end_time': 2}]},
        duration=2, narration_language=language)

    assert result['segments'][0]['text'] == text[:7]
    assert result['char_limit'] == 7


def test_script_prompt_keeps_scene_evidence_after_filtering_and_reordering():
    from backend.engine.script_generator import ScriptGenerator

    analysis = {
        'scenes': [{'id': 42, 'start_time': 8, 'end_time': 12},
                   {'id': 10, 'start_time': 0, 'end_time': 4}],
        'descriptions': [{'timestamp': 2, 'description': '旧版海滩描述'},
                         {'scene_id': 20, 'timestamp': 9, 'description': '已裁掉的画面'},
                         {'scene_id': '42', 'description': '基础描述',
                          'enhanced_description': '油灯下的地图'},
                         {'description': '没有关联的描述'}],
        'objects': [{'timestamp': 5, 'objects': [{'class': 'car'}]},
                    {'start_time': 8, 'end_time': 12, 'objects': [{'class': 'map'}]}],
        'emotions': [{'timestamp': 2, 'mood': 'happy'},
                     {'scene_id': 42, 'emotion': 'warm'}],
    }
    generator = ScriptGenerator()

    markdown = generator._convert_analysis_to_markdown(analysis)
    first, second = markdown.split('## 片段 2')
    assert all(text in first for text in ('油灯下的地图', 'map', 'warm'))
    assert all(text in second for text in ('旧版海滩描述', 'happy'))
    assert '旧版海滩描述' not in first and '油灯下的地图' not in second
    for prompt in (markdown, generator._build_prompt(analysis, 'professional', None, None)):
        assert all(text in prompt for text in ('油灯下的地图', '旧版海滩描述', 'map', 'warm'))
        assert all(text not in prompt for text in ('已裁掉的画面', '没有关联的描述', '基础描述', 'car'))
    assert generator._format_vision_analysis(analysis) == markdown
    assert generator.collect_scene_evidence(analysis)[0] == {
        'scene_id': 42, 'start_time': 8, 'end_time': 12,
        'descriptions': ['油灯下的地图'], 'objects': ['map'], 'emotions': ['warm'],
    }


def test_vision_analyzer_links_evidence_to_sampled_scene(monkeypatch):
    from types import SimpleNamespace
    from backend.engine import vision_analyzer

    analyzer = vision_analyzer.VisionAnalyzer.__new__(vision_analyzer.VisionAnalyzer)
    analyzer.logger = vision_analyzer.logger
    analyzer.yolo_available = True
    monkeypatch.setattr(vision_analyzer.cv2, 'VideoCapture', lambda _: SimpleNamespace(
        isOpened=lambda: False, release=lambda: None,
    ))
    monkeypatch.setattr(analyzer, 'extract_keyframes', lambda *args, **kwargs: [
        {'image': object(), 'timestamp': 5.5, 'scene_id': 95},
    ])
    monkeypatch.setattr(analyzer, 'generate_description', lambda *args: '地图')
    monkeypatch.setattr(analyzer, 'detect_objects', lambda _: [{'class': 'map'}])
    monkeypatch.setattr(analyzer, 'analyze_emotion', lambda _: 'warm')

    analysis = analyzer.analyze_video('unused.mp4', precomputed_scenes=[
        {'id': 7, 'start_time': 0, 'end_time': 4},
        {'scene_id': 95, 'start_time': 4, 'end_time': 8},
    ])

    assert analysis['scenes'][1]['id'] == 95
    for field, key, value in [('descriptions', 'description', '地图'),
                              ('objects', 'objects', [{'class': 'map'}]),
                              ('emotions', 'emotion', 'warm')]:
        row, = analysis[field]
        assert (row['scene_id'], row['timestamp'], row[key]) == (95, 5.5, value)


@pytest.mark.parametrize('fenced', [False, True])
def test_strict_script_preserves_raw_fields_and_uses_only_selected_rules(fenced):
    from backend.engine.script_generator import ScriptGenerator

    raw = {'segments': [{'scene_id': 3, 'start_time': 40, 'end_time': 50,
                         'text': '这段解说不应被缩短或与输入时间轴强制对齐'}]}
    response = json.dumps(raw)
    if fenced:
        response = f'```json\n{response}\n```'
    prompts = []
    generator = ScriptGenerator(text_generator=lambda prompt: prompts.append(prompt) or response)
    result = generator.generate_script(
        {'scenes': [{'id': 3, 'start_time': 0, 'end_time': 1}],
         'descriptions': [{'scene_id': 3, 'description': '油灯'}],
         'summary': '不可使用的全片摘要'},
        duration=1, hook_type='suspense', custom_prompt='直入主题，不设钩子。', strict_output=True,
    )

    metadata = result.pop('metadata')
    assert metadata['request_status'] == 'success'
    assert result == raw
    prompt, = prompts
    assert all(text in prompt for text in ('直入主题，不设钩子。', '油灯', 'start_time', 'segments'))
    assert all(text not in prompt for text in ('不可使用的全片摘要', '黄金三秒', '悬念钩子'))


@pytest.mark.parametrize('review', ['repair', 'reject', 'invalid', 'offline', 'legacy'])
def test_enhanced_script_reviews_each_sentence_against_its_shot(review):
    from backend.engine.script_generator import ScriptGenerator
    from backend.services.commentary_service_enhanced import CommentaryScriptError, CommentaryServiceEnhanced

    evidence = '她捡起桌上的蓝杯，放进水槽。'
    draft = {'opening': '', 'closing': '', 'segments': [
        {'scene_id': 2, 'start_time': 0, 'end_time': 4, 'text': '她拿起蓝杯。她砸碎了杯子。'},
    ]}
    revised = {**draft, 'segments': [{**draft['segments'][0], 'text': evidence}]}
    support = lambda index: {'id': index, 'evidence': evidence}
    replies = [draft]
    if review in {'repair', 'reject'}:
        replies += [{'supported': [support(1)], 'unsupported': [2]}, revised,
                    {'supported': [support(1)] if review == 'repair' else [],
                     'unsupported': [] if review == 'repair' else [1]}]
    elif review == 'invalid':
        replies.append({'supported': [support(1), {'id': 2, 'evidence': '画面里有碎玻璃。'}], 'unsupported': []})
    elif review == 'offline':
        replies.append(RuntimeError('provider unavailable'))
    prompts = []

    def provider(prompt):
        index = len(prompts)
        prompts.append(prompt)
        reply = replies[index]
        if isinstance(reply, Exception):
            raise reply
        return json.dumps(reply)

    service = CommentaryServiceEnhanced.__new__(CommentaryServiceEnhanced)
    service.global_state = Mock()
    service.global_state.create_script_generator.return_value = ScriptGenerator(text_generator=provider)
    config = {'strict_timeline': review != 'legacy', 'structure': 'direct', 'length': 'auto', 'target_duration_seconds': 4}
    vision = {'scenes': [{'id': 2, 'start_time': 0, 'end_time': 4}],
              'descriptions': [{'scene_id': 2, 'description': evidence}]}
    if review in {'reject', 'invalid', 'offline'}:
        with pytest.raises(CommentaryScriptError, match='证据复核'):
            service._generate_script(vision, config, 'task')
    else:
        result = service._generate_script(vision, config, 'task')
        assert result['segments'] == (draft if review == 'legacy' else revised)['segments']
    assert len(prompts) == len(replies)
    if review != 'legacy':
        assert '她砸碎了杯子。' in prompts[1] and evidence in prompts[1]
        assert 'supported' in prompts[1] and 'unsupported' in prompts[1]
    if review in {'repair', 'reject'}:
        assert '纠正上一稿' in prompts[2] and '证据复核' in prompts[2]


@pytest.mark.parametrize('response', [
    '前缀 {"segments": []}', '```json\n{"segments": []}\n```\n后缀',
    '```json\n{"segments": []}', '{"segments": [], "value": NaN}',
])
def test_strict_script_rejects_non_json_and_incomplete_fences(response):
    from backend.config.ai_config import AIResponseError
    from backend.engine.script_generator import ScriptGenerator

    generator = ScriptGenerator(text_generator=lambda _: response)
    with pytest.raises(AIResponseError):
        generator.generate_script({}, strict_output=True)


@pytest.mark.parametrize('case', ['accepted', 'weak', 'forged', 'wrong_time', 'unverified_title',
                                  'unverified_closing', 'unverified_opening', 'forged_quote',
                                  'fact_rejected', 'repair', 'too_long', 'too_short', 'still_long', 'offline'])
def test_local_story_evidence_requires_valid_citations_and_fact_review(case):
    from backend.config.ai_config import AIRequestError
    from backend.services.commentary_service_enhanced import (
        CommentaryInputError, CommentaryScriptError, CommentaryServiceEnhanced,
    )

    quote = '车票还在抽屉里'
    text = '有人提到那张车票还在抽屉里面。'
    draft = {'opening': '', 'closing': '', 'segments': [
        {'scene_id': 2, 'start_time': 0, 'end_time': 3, 'text': text,
         'sentence_evidence_ids': [['dialogue-1']]},
    ]}
    vision = {'local_only': True, 'analysis_source': 'local_vision', 'duration': 8, 'scenes': [
        {'id': 3, 'start_time': 3, 'end_time': 8}, {'id': 2, 'start_time': 0, 'end_time': 3},
    ], 'descriptions': [{'scene_id': 2, 'description': '人物在说话'}], 'dialogue_segments': [
        {'start': 2, 'end': 4, 'text': quote},
        {'start': 2, 'end': 4, 'text': quote},
        {'start': True, 'end': 2, 'text': '布尔时间'},
        {'start': 1, 'end': float('inf'), 'text': '无限时间'},
        {'start': 2, 'end': 1, 'text': '倒序时间'},
        {'start': 1, 'end': 2, 'text': '  '},
    ]}
    config = {'local_only': True, 'strict_timeline': False, 'structure': 'direct', 'length': 'auto',
              'target_duration_seconds': 5, 'llm': 'cloud-model'}
    if case == 'weak':
        vision['dialogue_segments'] = vision['dialogue_segments'][2:]
    elif case == 'forged':
        draft['segments'][0]['sentence_evidence_ids'] = [['invented']]
    elif case == 'wrong_time':
        draft['segments'][0]['end_time'] = 2
    elif case == 'unverified_title':
        draft.update(title='车票确实在抽屉里', title_evidence_ids=[['dialogue-1']])
    elif case == 'unverified_closing':
        draft.update(closing='车票呢？', closing_evidence_ids=[['dialogue-1']])
    elif case == 'unverified_opening':
        config['structure'] = 'question'
        draft.update(opening='车票呢？', opening_evidence_ids=[['dialogue-1']])
    elif case in {'fact_rejected', 'repair'}:
        draft['segments'][0]['text'] = '那张车票现在确实还在那个抽屉里。'
    elif case in {'too_long', 'still_long'}:
        draft['segments'][0]['text'] = text * 3
    elif case == 'too_short':
        draft['segments'][0]['text'] = quote
    calls, drafts = [], []

    def writer(prompt):
        calls.append(prompt)
        if case == 'offline':
            raise AIRequestError('本机模型不可用')
        if '## 窗口证据\n' in prompt:
            return json.dumps({'events': [{'text': quote, 'evidence_ids': ['dialogue-1']}], 'non_plot_ids': []})
        if '## 全片事件\n' in prompt:
            return json.dumps({'opening': 1, 'turns': [], 'ending': 1, 'key_dialogue': [1]})
        if '## 待审覆盖批次\n' in prompt:
            return json.dumps({'covered': {'1': [1]}, 'missing': []})
        if '## 待审整稿\n' in prompt:
            return json.dumps(dict.fromkeys(('attribution', 'transition', 'viewpoint', 'structure', 'rules'), ''))
        if '待复核句子' in prompt:
            rows = json.loads(prompt.split('## 待复核句子\n', 1)[1])
            assert quote in prompt and '不证明' in prompt
            if case in {'fact_rejected', 'repair'} and rows[0]['text'] != text:
                return json.dumps({'supported': [], 'unsupported': [1]})
            # 对标题、开头或结尾故意漏判一句，必须整体拒绝。
            review_quote = '不存在的引句' if case == 'forged_quote' else quote
            return json.dumps({'supported': [{'id': 1, 'evidence_id': 'dialogue-1', 'quote': review_quote}],
                               'unsupported': []})
        drafts.append(prompt)
        if len(drafts) == 2 and case in {'too_long', 'too_short', 'still_long'}:
            action = '扩写' if case == 'too_short' else '压缩'
            assert f'字数专项修订：{action}' in prompt
            assert 'opening + segments[].text + closing' in prompt
            previous = json.loads(prompt.split('## 字数不合格的上一稿（仅数据）\n', 1)[1])
            assert previous == draft
        if case in {'repair', 'too_long', 'too_short'} and len(drafts) == 2:
            draft['segments'][0]['text'] = text
        return json.dumps(draft)

    service = CommentaryServiceEnhanced.__new__(CommentaryServiceEnhanced)
    service.global_state = Mock()
    service._local_story_writer = Mock(return_value=writer)
    if case == 'weak':
        with pytest.raises(CommentaryInputError, match='证据'):
            service._generate_script(vision, config, 'task')
        assert not calls
    elif case == 'offline':
        with pytest.raises(AIRequestError, match='本机模型不可用'):
            service._generate_script(vision, config, 'task')
    elif case in {'accepted', 'repair', 'too_long', 'too_short'}:
        result = service._generate_script(vision, config, 'task')
        assert result['segments'][0]['text'] == text
        assert result['metadata']['source'] == 'local_llm'
        assert len(calls) == {'accepted': 6, 'repair': 8, 'too_long': 7, 'too_short': 7}[case]
        assert calls[0].count(quote) == 1
        assert all(bad not in calls[0] for bad in ('人物在说话', '布尔时间', '无限时间', '倒序时间'))
    elif case == 'still_long':
        with pytest.raises(CommentaryScriptError, match='成稿为 42 字'):
            service._generate_script(vision, config, 'task')
        assert len(calls) == 4
    else:
        with pytest.raises(CommentaryScriptError, match='证据'):
            service._generate_script(vision, config, 'task')
        if case in {'forged', 'wrong_time'}:
            assert len(drafts) == 2 and all('待复核句子' not in prompt for prompt in calls)
        if case == 'fact_rejected':
            assert len(calls) == 6
    service.global_state.create_script_generator.assert_not_called()


@pytest.mark.parametrize('case', ['accepted', 'missing_turn', 'missing_ending', 'speaker',
                                  'transition', 'rules', 'repair', 'invalid_audit', 'forged_coverage',
                                  'dropped_source', 'budget', 'cloud_accepted', 'cloud_scene_repair',
                                  'cloud_missing_ending', 'cloud_missing_existing', 'cloud_failed_repair'])
def test_whole_episode_needs_source_coverage_and_rule_review(monkeypatch, case):
    from backend.services.commentary_service_enhanced import CommentaryScriptError, CommentaryServiceEnhanced

    monkeypatch.setenv('JJYB_LOCAL_STORY_CONTEXT_BYTES', '5600')
    quotes = ['她在柜台留下车票', '票上出现陌生地址', '有人说车票属于守门人', '她把车票还给守门人']
    vision = {'local_only': True, 'analysis_source': 'local_vision', 'duration': 100,
              'scenes': [{'id': n, 'start_time': (n - 1) * 25, 'end_time': n * 25} for n in range(1, 5)],
              'descriptions': [{'scene_id': n, 'description': quotes[n - 1] + ('。' + '背景' * 80 if n == 3 else '')}
                               for n in (1, 2, 4)],
              'dialogue_segments': [{'start': 52, 'end': 53, 'text': quotes[2],
                                     'speaker_cluster': 'speaker_2', 'speaker': '未经验证的名字'},
                                    {'start': 57, 'end': 58, 'text': '请给我留门',
                                     'speaker_cluster': 'speaker_1', 'verified_speaker': '守门人'}]}
    cloud = case.startswith('cloud_')
    case = case.removeprefix('cloud_')
    if cloud:
        vision.pop('local_only')
        vision['cloud_vision'] = {'available': True}
        vision['original_scenes'] = vision['scenes']
        vision['scenes'] = vision['scenes'][:1]
    # Force more than one evidence window without expanding the must-tell evidence.
    vision['descriptions'] += [{'scene_id': 3, 'description': '背景' * (340 if cloud else 270) + str(n)}
                               for n in range(4)]
    source = ['visual-1', 'visual-2', 'dialogue-1', 'visual-7']
    draft_rows = [{'scene_id': n, 'start_time': (n - 1) * 25, 'end_time': n * 25,
                   'text': quote + '。', 'sentence_evidence_ids': [[key]]}
                  for n, (quote, key) in enumerate(zip(quotes, source), 1)]
    if case == 'missing_turn':
        del draft_rows[1]
    elif case in {'missing_ending', 'forged_coverage'}:
        draft_rows.pop()
    if cloud and case == 'accepted':
        # The model supplies narration and citations; source shots own the times.
        draft_rows.reverse()
        for row in draft_rows:
            row.pop('start_time')
            row.pop('end_time')
    if case == 'scene_repair':
        draft_rows[1]['sentence_evidence_ids'] = [[source[0]]]
    elif case == 'missing_existing':
        draft_rows[1]['text'] = '票上有字。'
    elif case == 'failed_repair':
        draft_rows.pop()
    windows, drafts, sentence_checks, whole_checks, repairs, coverage_checks = [], [], [], [], [], []

    def writer(prompt):
        if '## 单镜头返修\n' in prompt:
            data = json.loads(prompt.split('## 单镜头返修\n', 1)[1])
            repairs.append(data)
            target = 2 if case in {'scene_repair', 'missing_existing'} else 4
            assert int(data['scene_id']) == target
            assert [entry['id'] for entry in data['evidence']] == [source[target - 1]]
            assert data['text'] == {'scene_repair': quotes[1] + '。', 'missing_existing': '票上有字。'}.get(case, '')
            assert [point['id'] for point in data['required_points']] == ([] if case == 'scene_repair' else [target])
            citation = source[0] if case == 'failed_repair' else source[target - 1]
            return json.dumps({'text': quotes[target - 1] + '。', 'sentence_evidence_ids': [[citation]]})
        if '## 窗口证据\n' in prompt:
            rows = json.loads(prompt.split('## 窗口证据\n', 1)[1])
            entries = [entry for row in rows for entry in row['evidence']]
            windows.append(entries)
            if case == 'dropped_source':
                entries = [entry for entry in entries if entry['id'] != source[0]]
            return json.dumps({'events': [{'text': quotes[source.index(entry['id'])],
                                            'evidence_ids': [entry['id']]} for entry in entries if entry['id'] in source],
                               'non_plot_ids': [entry['id'] for entry in entries if entry['id'] not in source]})
        if '## 全片事件\n' in prompt:
            rows = json.loads(prompt.split('## 全片事件\n', 1)[1])
            assert {row['evidence_ids'][0] for row in rows} == set(source)
            return json.dumps({'opening': 1, 'turns': [2], 'ending': 4, 'key_dialogue': [3]})
        if '## 待复核句子\n' in prompt:
            sentence_checks.append(prompt)
            rows = json.loads(prompt.split('## 待复核句子\n', 1)[1])
            return json.dumps({'supported': [{'id': row['id'], 'evidence_id': row['evidence'][0]['id'],
                                              'quote': row['evidence'][0]['text']} for row in rows], 'unsupported': []})
        if '## 待审覆盖批次\n' in prompt:
            coverage_checks.append(prompt)
            data = json.loads(prompt.split('## 待审覆盖批次\n', 1)[1])
            covered, missing = {}, []
            for row in data['must_tell']:
                ids = [sentence['id'] for sentence in data['sentences']
                       if set(sentence['evidence_ids']).intersection(row['evidence_ids'])
                       and sentence['text'] != '票上有字。']
                if ids:
                    covered[str(row['id'])] = ids
                else:
                    missing.append(row['id'])
            if case == 'forged_coverage':
                missing.remove(4)
                covered['4'] = [1]
            return json.dumps({'covered': covered, 'missing': missing})
        if '## 待审整稿\n' in prompt:
            whole_checks.append(prompt)
            assert '禁用“然而”' in prompt and '第三人称' in prompt and '不得根据原片跨度' in prompt
            if case == 'invalid_audit':
                return '{}'
            checks = dict.fromkeys(('attribution', 'transition', 'viewpoint', 'structure', 'rules'), '')
            if case in {'speaker', 'transition', 'rules'} or (case == 'repair' and len(whole_checks) == 1):
                key = 'attribution' if case == 'speaker' else 'transition' if case == 'transition' else 'rules'
                checks[key] = '此项不符合要求'
            return json.dumps(checks)
        drafts.append(prompt)
        return json.dumps({'opening': '', 'closing': '', 'segments': draft_rows})

    service = CommentaryServiceEnhanced.__new__(CommentaryServiceEnhanced)
    service.global_state = Mock()
    service._local_story_writer = Mock(return_value=writer)
    config = {'local_only': not cloud, 'structure': 'direct', 'length': 'auto', 'narrative_view': 'third',
              'target_duration_seconds': 9 if case != 'budget' else 0.2, 'custom_prompt': '禁用“然而”'}
    if cloud:
        config['llm'] = 'selected-api'
        service._local_story_writer = Mock(side_effect=AssertionError('本机文案模型不可调用'))
        service.global_state.create_script_generator.return_value._call_provider.side_effect = (
            lambda prompt, *, strict_output: writer(prompt))
    if case in {'accepted', 'repair', 'scene_repair'} or (cloud and case in {'missing_ending', 'missing_existing'}):
        result = service._generate_script(vision, config, 'task')
        assert [row['text'] for row in result['segments']] == [quote + '。' for quote in quotes]
        assert [row['sentence_evidence_ids'] for row in result['segments']] == [[[key]] for key in source]
        assert result['segments'][-1]['end_time'] == 100
        assert result['estimated_duration_seconds'] == round(sum(map(len, quotes)) / 3.5, 2)
        assert result['metadata']['source'] == ('cloud_llm' if cloud else 'local_llm')
    else:
        message = {'budget': '预算', 'dropped_source': '窗口证据'}.get(case, '整稿')
        with pytest.raises(CommentaryScriptError, match=message):
            service._generate_script(vision, config, 'task')
    if cloud:
        service.global_state.create_script_generator.assert_called_once_with('selected-api')
        service._local_story_writer.assert_not_called()
    else:
        service.global_state.create_script_generator.assert_not_called()
    if case == 'dropped_source':
        assert len(windows) > 1 and not drafts
        assert [entry['id'] for entry in windows[-1]] == [source[0]]
        return
    assert len(windows) > 1
    assert sorted(entry['id'] for window in windows for entry in window) == sorted(
        ['dialogue-1', 'dialogue-2'] + [f'visual-{n}' for n in range(1, 8)])
    by_id = {entry['id']: entry for window in windows for entry in window}
    assert by_id['dialogue-1']['speaker_cluster'] == 'speaker_2'
    assert 'verified_speaker' not in by_id['dialogue-1']
    assert by_id['dialogue-2']['verified_speaker'] == '守门人'
    assert all('未经验证的名字' not in str(window) for window in windows)
    if case == 'budget':
        assert not drafts
    elif cloud and case in {'missing_ending', 'missing_existing', 'failed_repair'}:
        assert len(drafts) == len(repairs) == 1
        expected = 1 if case == 'failed_repair' else 2
        assert len(sentence_checks) == len(whole_checks) == len(coverage_checks) == expected
    elif case in {'invalid_audit', 'forged_coverage'}:
        assert len(drafts) == len(sentence_checks) == 1 and not repairs
        assert len(coverage_checks) == (2 if case == 'forged_coverage' else 1)
    else:
        expected = 1 if case in {'accepted', 'scene_repair'} else 2
        assert len(drafts) == len(sentence_checks) == len(whole_checks) == expected


def test_coverage_review_retries_only_incomplete_batch():
    from backend.engine.script_generator import ScriptGenerator

    points = [{'id': n, 'text': f'事件{n}', 'evidence_ids': [f'visual-{n}']} for n in range(1, 27)]
    sentences = [{'id': n, 'section': 'segment', 'text': f'事件{n}。',
                  'evidence': [{'id': f'visual-{n}'}]} for n in range(1, 27)]
    batches = []

    def writer(prompt):
        assert len(prompt.encode('utf-8')) <= 6000
        if '## 待审整稿\n' in prompt:
            assert len(json.loads(prompt.split('## 待审整稿\n')[1])) == 26
            return json.dumps(dict.fromkeys(('attribution', 'transition', 'viewpoint', 'structure', 'rules'), ''))
        data = json.loads(prompt.split('## 待审覆盖批次\n')[1])
        ids = [point['id'] for point in data['must_tell']]
        batches.append(ids)
        if len(batches) == 2:
            ids = ids[:-1]
        return json.dumps({'covered': {str(key): [key] for key in ids}, 'missing': []})

    assert ScriptGenerator.review_local_whole_story(writer, sentences, points, '', request_bytes=6000) == ([], [])
    assert batches[1] == batches[2]
    assert batches[0] + batches[1] + batches[3] == list(range(1, 27))


@pytest.mark.parametrize('problem, message', [('gap', '时间轴不连续'), ('outside', '对白无法对应'),
                                              ('missing', '缺少原片对白')])
def test_cloud_episode_rejects_incomplete_timeline_before_request(problem, message):
    from backend.services.commentary_service_enhanced import CommentaryInputError, CommentaryServiceEnhanced

    service = CommentaryServiceEnhanced.__new__(CommentaryServiceEnhanced)
    service.global_state = Mock()
    vision = {'cloud_vision': {'available': True}, 'duration': 20,
              'scenes': [{'id': 1, 'start_time': 0, 'end_time': 10},
                         {'id': 2, 'start_time': 11 if problem == 'gap' else 10, 'end_time': 20}],
              'dialogue_segments': [{'start': 19, 'end': 21, 'text': '越界对白'}]}
    if problem == 'missing':
        vision.pop('dialogue_segments')
    with pytest.raises(CommentaryInputError, match=message):
        service._generate_script(vision, {'target_duration_seconds': 8}, 'task')
    service.global_state.create_script_generator.return_value._call_provider.assert_not_called()


@pytest.mark.parametrize('mode', ['marker_only', 'missing_marker', 'wrong_source', 'forced_by_env'])
def test_local_story_does_not_route_unmarked_or_local_analysis_to_cloud(mode, monkeypatch):
    from backend.services.commentary_service_enhanced import CommentaryInputError, CommentaryServiceEnhanced

    service = CommentaryServiceEnhanced.__new__(CommentaryServiceEnhanced)
    service.global_state = Mock()
    service._local_story_writer = Mock()
    vision = {'local_only': True, 'analysis_source': 'local_vision', 'duration': 4}
    config = {}
    if mode == 'missing_marker':
        config['local_only'] = True
        vision.pop('local_only')
    elif mode == 'wrong_source':
        vision['analysis_source'] = 'cloud'
    elif mode == 'forced_by_env':
        monkeypatch.setenv('JJYB_COMMENTARY_LOCAL_ONLY', '1')
        vision.pop('local_only')
    match = '证据' if mode == 'marker_only' else '来源'
    with pytest.raises(CommentaryInputError, match=match):
        service._generate_script(vision, config, 'task')
    service.global_state.create_script_generator.assert_not_called()
    service._local_story_writer.assert_not_called()