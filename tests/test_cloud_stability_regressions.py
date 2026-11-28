import asyncio
import builtins
import json
import sys
import types
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_explicit_unavailable_tts_does_not_silently_switch_provider(tmp_path):
    import threading
    from backend.engine.tts_engine import TTSEngine
    engine = TTSEngine.__new__(TTSEngine)
    engine.default_engine = 'edge-tts'
    engine.available_engines = ['edge-tts']
    engine._last_error = ''
    engine._last_error_lock = threading.Lock()
    engine._last_error_context = threading.local()
    engine._run_edge_synthesis = Mock(return_value=True)
    engine.synthesize_edge_tts = Mock(return_value=None)
    assert engine.synthesize('hello', str(tmp_path / 'audio.mp3'), engine='gtts') is False
    assert 'gtts' in engine.last_error and 'unavailable' in engine.last_error
    engine._run_edge_synthesis.assert_not_called()


def test_tts_unexpected_failure_preserves_reason_and_cleans_output(tmp_path):
    import threading
    from backend.engine.tts_engine import TTSEngine
    engine = TTSEngine.__new__(TTSEngine)
    engine.default_engine = 'gtts'
    engine.available_engines = ['gtts']
    engine._last_error = ''
    engine._last_error_lock = threading.Lock()
    engine._last_error_context = threading.local()
    output = tmp_path / 'audio.mp3'

    def fail(*args, **kwargs):
        output.write_bytes(b'partial')
        raise OSError('connection refused')

    engine.synthesize_gtts = fail
    assert engine.synthesize('hello', str(output), engine='gtts') is False
    assert 'connection refused' in engine.last_error
    assert not output.exists()


def load_isolated(relative, name, monkeypatch, fake_file=None):
    source = ROOT / relative
    module = types.ModuleType(name)
    module.__file__ = str(fake_file or source)
    module.__package__ = name.rpartition('.')[0]
    monkeypatch.setitem(sys.modules, name, module)
    exec(compile(source.read_text(encoding='utf-8'), str(source), 'exec'), module.__dict__)
    return module


def stub_package(monkeypatch, name):
    package = types.ModuleType(name)
    package.__path__ = []
    monkeypatch.setitem(sys.modules, name, package)


@pytest.mark.parametrize('blocked', ['assets', 'models', 'tools'])
def test_frozen_readonly_resources_keep_bundle_paths(tmp_path, monkeypatch, blocked):
    bundle = tmp_path / 'bundle'
    user = tmp_path / 'user'
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(sys, '_MEIPASS', str(bundle), raising=False)
    monkeypatch.setenv('LOCALAPPDATA', str(user))
    mkdir = Path.mkdir
    writes = []

    def readonly_mkdir(path, *args, **kwargs):
        writes.append(path)
        if path.is_relative_to(bundle / 'backend' / blocked):
            raise PermissionError('read-only bundled resource')
        if path.is_relative_to(bundle):
            return None
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'mkdir', readonly_mkdir)
    paths = load_isolated('backend/config/paths.py', '_isolated_paths', monkeypatch)
    assert not any(path.is_relative_to(bundle) for path in writes)
    assert paths.BASE_DIR == bundle / 'backend'
    assert paths.FONTS_DIR == bundle / 'backend/assets/fonts'
    assert paths.MODELS_DIR == bundle / 'backend/models'
    assert paths.TOOLS_DIR == bundle / 'backend/tools'
    assert paths.get_font_path() == str(bundle / 'backend/assets/fonts/wryh.ttf')
    output = paths.resolve_output_path('result.mp4', create_parent=True)
    assert output == user / 'JJYB_AI_SmartCut/output/result.mp4'
    output.write_bytes(b'isolated output')
    assert paths.TEMP_DIR.is_dir()
    assert paths.OUTPUTS_DIR.is_dir()


def test_nonfrozen_still_creates_resource_and_runtime_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'frozen', False, raising=False)
    paths = load_isolated('backend/config/paths.py', '_isolated_paths', monkeypatch,
                          tmp_path / 'backend/config/paths.py')
    for name in ('ASSETS_DIR', 'FONTS_DIR', 'IMAGES_DIR', 'AUDIO_DIR',
                 'MODELS_DIR', 'TOOLS_DIR', 'TEMP_DIR', 'OUTPUTS_DIR'):
        assert getattr(paths, name).is_dir()


def test_composer_imports_canonical_paths_without_legacy_alias(monkeypatch):
    for name in ('backend', 'backend.config'):
        stub_package(monkeypatch, name)
    paths = types.ModuleType('backend.config.paths')
    for name in ('DEFAULT_FONT', 'DEFAULT_FONT_SIZE', 'DEFAULT_FONT_COLOR',
                 'DEFAULT_STROKE_COLOR', 'DEFAULT_STROKE_WIDTH',
                 'DEFAULT_SUBTITLE_POSITION', 'get_font_path', 'get_subtitle_style'):
        setattr(paths, name, Mock(name=name))
    monkeypatch.setitem(sys.modules, paths.__name__, paths)
    monkeypatch.setitem(sys.modules, 'loguru', types.SimpleNamespace(logger=Mock()))
    original_import = builtins.__import__

    def isolated_import(name, *args, **kwargs):
        if name == 'config' or name.startswith('config.') or name in ('audio_normalizer', 'moviepy', 'PIL'):
            raise ImportError('isolated optional/legacy dependency')
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', isolated_import)
    monkeypatch.setattr(sys, 'path', list(sys.path))
    composer = load_isolated('backend/engine/video_composer.py', '_isolated_composer', monkeypatch)
    assert composer.PATHS_CONFIG_AVAILABLE is True
    assert composer.DEFAULT_FONT is paths.DEFAULT_FONT
    assert composer.get_font_path is paths.get_font_path


@pytest.mark.parametrize('explicit_name', [None, 'chosen.mp4'])
def test_same_second_exports_keep_unique_defaults_and_explicit_names(tmp_path, monkeypatch, explicit_name):
    for name in ('backend', 'backend.engine'):
        stub_package(monkeypatch, name)
    dependencies = {
        'video_analyzer': 'VideoAnalyzer', 'script_generator': 'ScriptGenerator',
        'video_clipper': 'VideoClipper', 'video_composer': 'VideoComposer',
        'tts_engine': 'TTSEngine', 'subtitle_generator': 'SubtitleGenerator',
        'audio_normalizer': 'AudioNormalizer', 'audio_processor': 'AudioProcessor',
    }
    for name, cls in dependencies.items():
        stub = types.ModuleType('backend.engine.' + name)
        setattr(stub, cls, Mock())
        monkeypatch.setitem(sys.modules, stub.__name__, stub)
    monkeypatch.setitem(sys.modules, 'loguru', types.SimpleNamespace(logger=Mock()))
    module = load_isolated('backend/engine/auto_clip_controller.py',
                           'backend.engine.auto_clip_controller', monkeypatch)
    module.datetime = Mock()
    module.datetime.now.return_value = datetime(2026, 11, 11, 12, 0, 0)
    module.subprocess = Mock()
    module.subprocess.run.return_value.stdout = json.dumps({'streams': [{
        'nb_read_frames': '30', 'avg_frame_rate': '30/1', 'start_time': '0',
    }]})

    def compose(**kwargs):
        Path(kwargs['output_path']).write_bytes(b'isolated export')
        return kwargs['output_path']

    controllers = []
    for index in range(2):
        controller = module.AutoClipController.__new__(module.AutoClipController)
        controller.config = {'subtitle_enabled': False}
        controller.temp_dir = tmp_path / str(index)
        controller.output_dir = tmp_path
        controller.audio_processor = Mock(ffmpeg_path='mock-ffmpeg')
        controller.composer = Mock()
        controller.composer.merge_materials.side_effect = compose
        controllers.append(controller)

    async def export_both():
        return await asyncio.gather(*[
            controller._step5_compose_final_video(['mock-input.mp4'], [], None, explicit_name)
            for controller in controllers
        ])

    outputs = asyncio.run(export_both())
    if explicit_name:
        assert outputs == [str(tmp_path / explicit_name)] * 2
    else:
        assert len(set(outputs)) == 2
        assert all(Path(path).name.startswith('auto_clip_20261111_120000_') for path in outputs)
    assert all(Path(path).is_file() for path in outputs)


@pytest.mark.parametrize('url', ['http://localhost:8765/v1/chat/completions',
                                 'https://192.0.2.1/v1/chat/completions',
                                 'http://127.0.0.1:8765@192.0.2.1/v1/chat/completions'])
def test_local_commentary_writer_rejects_non_loopback_urls(monkeypatch, url):
    import requests
    from backend.config.ai_config import AIConfigurationError
    from backend.services.commentary_service_enhanced import CommentaryServiceEnhanced

    monkeypatch.setenv('JJYB_LOCAL_STORY_URL', url)
    monkeypatch.setenv('JJYB_LOCAL_STORY_MODEL', 'local-test')
    session = Mock(side_effect=AssertionError('network is forbidden'))
    monkeypatch.setattr(requests, 'Session', session)
    service = CommentaryServiceEnhanced.__new__(CommentaryServiceEnhanced)
    with pytest.raises(AIConfigurationError):
        service._local_story_writer({})
    session.assert_not_called()


@pytest.mark.parametrize('status', [200, 307])
def test_local_commentary_writer_disables_proxy_and_redirects(monkeypatch, status):
    import requests
    from backend.config.ai_config import AIRequestError
    from backend.services.commentary_service_enhanced import CommentaryServiceEnhanced

    url = 'http://[::1]:8765/v1/chat/completions'
    monkeypatch.setenv('JJYB_LOCAL_STORY_URL', url)
    monkeypatch.setenv('JJYB_LOCAL_STORY_MODEL', 'local-test')
    response = Mock(status_code=status)
    response.json.return_value = {'choices': [{'message': {'content': '合成测试输出'}}]}
    session = Mock()

    def post(target, *, json, timeout, allow_redirects):
        assert session.trust_env is False
        assert allow_redirects is False
        assert target == url
        assert json == {'model': 'local-test', 'stream': False, 'temperature': 0,
                        'response_format': {'type': 'json_object'},
                        'messages': [{'role': 'user', 'content': '合成测试提示'}]}
        return response

    session.post.side_effect = post
    context = Mock()
    context.__enter__ = Mock(return_value=session)
    context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(requests, 'Session', Mock(return_value=context))
    service = CommentaryServiceEnhanced.__new__(CommentaryServiceEnhanced)
    writer = service._local_story_writer({'local_story_url': 'https://example.test', 'llm': 'cloud'})
    if status == 307:
        with pytest.raises(AIRequestError):
            writer('合成测试提示')
        response.json.assert_not_called()
    else:
        assert writer('合成测试提示') == '合成测试输出'


def test_local_commentary_writer_does_not_fall_back_to_config(monkeypatch):
    from backend.config.ai_config import AIConfigurationError
    from backend.services.commentary_service_enhanced import CommentaryServiceEnhanced

    monkeypatch.delenv('JJYB_LOCAL_STORY_URL', raising=False)
    monkeypatch.delenv('JJYB_LOCAL_STORY_MODEL', raising=False)
    service = CommentaryServiceEnhanced.__new__(CommentaryServiceEnhanced)
    with pytest.raises(AIConfigurationError):
        service._local_story_writer({'local_story_url': 'http://127.0.0.1:8765', 'llm': 'local-test'})


@pytest.mark.parametrize('intervals, gap, probe_action', [
    ([(0, 2)], False, None),
    ([(1, 2), (0, 1)], False, None),
    ([(0, 1.001), (1, 2)], False, None),
    ([(0.2, 2)], True, None),
    ([(0, 0.6), (0.8, 2)], True, None),
    ([(0, 1)], True, None),
    ([(0, 2)], False, '人物从左向右移动'),
])
def test_forced_local_commentary_analysis_bypasses_cloud_and_uses_offline_asr(
        monkeypatch, tmp_path, intervals, gap, probe_action):
    from backend.engine.vision_analyzer import VisionAnalyzer
    from backend.services import commentary_service_enhanced as module

    monkeypatch.setenv('JJYB_COMMENTARY_LOCAL_ONLY', '1')
    monkeypatch.setenv('JJYB_LOCAL_ASR_MODEL', str(tmp_path))
    (tmp_path / 'tokenizer.json').write_text('{}', encoding='utf-8')
    monkeypatch.setattr(module, 'TEMP_DIR', tmp_path / 'unused-cache')
    monkeypatch.setattr(VisionAnalyzer, '_load_models', Mock(side_effect=AssertionError('model auto-load')))
    source = tmp_path / 'synthetic.mp4'
    source.touch()
    asr = Mock()
    asr.transcribe.return_value = (iter([
        types.SimpleNamespace(start=0., end=2., text=' 合成对白 ', words=[
            types.SimpleNamespace(start=0.25, end=0.75, word='合成'),
            types.SimpleNamespace(start=1.1, end=1.5, word='对白'),
        ]),
        types.SimpleNamespace(start=2., end=2.5, text='无词时间', words=None),
        types.SimpleNamespace(start=2.5, end=3.5, text='两人接话', words=[
            types.SimpleNamespace(start=2.6, end=2.8, word='两人'),
            types.SimpleNamespace(start=3.0, end=3.4, word='接话'),
        ]),
        types.SimpleNamespace(start=1.5, end=2.0, text=' '),
    ]), None)
    whisper_model = Mock(return_value=asr)
    monkeypatch.setitem(sys.modules, 'faster_whisper', types.SimpleNamespace(WhisperModel=whisper_model))
    audio = Mock()
    audio.__enter__ = Mock(return_value=types.SimpleNamespace(streams=types.SimpleNamespace(audio=[object()])))
    audio.__exit__ = Mock(return_value=False)
    monkeypatch.setitem(sys.modules, 'av', types.SimpleNamespace(open=lambda *_, **__: audio, FFmpegError=ValueError))
    waveform = object()
    service = module.CommentaryServiceEnhanced.__new__(module.CommentaryServiceEnhanced)
    monkeypatch.setattr(module.CommentaryServiceEnhanced, '_decode_local_audio', staticmethod(lambda _: (waveform, 0.25)))
    service.vision_analyzer = Mock(side_effect=AssertionError('legacy vision'))
    service.multi_model = Mock(side_effect=AssertionError('cloud vision'))
    service._emit_progress = Mock()
    describe = Mock(return_value=probe_action)
    writer = Mock(return_value='OK')
    monkeypatch.setattr(VisionAnalyzer, 'local_action_model', lambda: describe)
    monkeypatch.setattr(service, '_local_story_writer', lambda _: writer)
    speaker = Mock()
    turns = [types.SimpleNamespace(start=0.2, end=0.8, speaker=8),
             types.SimpleNamespace(start=1.0, end=1.8, speaker=8),
             types.SimpleNamespace(start=1.8, end=2.9, speaker=8),
             types.SimpleNamespace(start=2.9, end=3.6, speaker=9)]
    speaker.process.return_value = types.SimpleNamespace(sort_by_start_time=lambda: turns)
    monkeypatch.setattr(service, '_load_local_speaker_pipeline', lambda: speaker)
    monkeypatch.delenv('JJYB_LOCAL_SPEAKER_ANNOTATIONS', raising=False)
    scenes = [{'id': i, 'start_time': start, 'end_time': end}
              for i, (start, end) in enumerate(intervals)]

    def geometry(*args, **kwargs):
        assert kwargs['geometry_only']
        writer.assert_called_once()
        describe.assert_called_once()
        return {'scenes': scenes, 'duration': 2, 'fps': 25}

    actions = [{'scene_id': 0, 'start_time': 0, 'end_time': 2, 'description': '开门', 'frame_timestamps': [0., 1.]}]
    analyze = Mock(side_effect=geometry)
    monkeypatch.setattr(VisionAnalyzer, 'analyze_video', analyze)
    collect = Mock(return_value=actions)
    monkeypatch.setattr(VisionAnalyzer, 'collect_local_actions', collect)
    if probe_action:
        with pytest.raises(module.AIResponseError, match='纯色画面'):
            service._analyze_video(str(source), 'local-test', {'local_only': False})
        analyze.assert_not_called()
        collect.assert_not_called()
        asr.transcribe.assert_not_called()
        return
    if gap:
        with pytest.raises(module.CommentaryInputError, match='未覆盖原片'):
            service._analyze_video(str(source), 'local-test', {'local_only': False})
        collect.assert_not_called()
        asr.transcribe.assert_not_called()
        return
    result = service._analyze_video(str(source), 'local-test', {'local_only': False})

    assert result['local_only'] is True
    assert result['descriptions'] == actions
    assert result['dialogue_segments'] == [
        {'start': 0.5, 'end': 1.75, 'text': '合成对白', 'speaker_id': 'speaker-1'},
        {'start': 2.25, 'end': 2.75, 'text': '无词时间', 'speaker_id': None},
        {'start': 2.85, 'end': 3.65, 'text': '两人接话', 'speaker_id': None},
    ]
    assert 'cloud_vision' not in result
    service.vision_analyzer.analyze_video.assert_not_called()
    service.multi_model.analyze_image.assert_not_called()
    assert not module.TEMP_DIR.exists()
    assert whisper_model.call_args.args == (str(tmp_path.resolve()),)
    assert whisper_model.call_args.kwargs['local_files_only'] is True
    asr.transcribe.assert_called_once_with(waveform, vad_filter=True, word_timestamps=True)
    speaker.process.assert_called_once_with(waveform)


def test_local_speaker_annotations_are_bound_to_source_bytes(monkeypatch, tmp_path):
    import hashlib
    import json
    from backend.services.commentary_service_enhanced import CommentaryServiceEnhanced

    source = tmp_path / 'synthetic.mp4'
    annotation = tmp_path / 'verified.json'
    entries = [{'start': 0., 'end': 1., 'name': '小夏', 'reference': '授权人工核校'}]
    source.write_bytes(b'synthetic source bytes')
    annotation.write_text(json.dumps({'sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
                                     'entries': entries}), encoding='utf-8')
    monkeypatch.setenv('JJYB_LOCAL_SPEAKER_ANNOTATIONS', str(annotation))
    assert CommentaryServiceEnhanced._verified_local_speaker_annotations(str(source)) == entries
    source.write_bytes(b'not the same source')
    assert CommentaryServiceEnhanced._verified_local_speaker_annotations(str(source)) == []


def test_local_speaker_requires_explicit_model_files(monkeypatch):
    from backend.config.ai_config import AIConfigurationError
    from backend.services.commentary_service_enhanced import CommentaryServiceEnhanced

    monkeypatch.setenv('JJYB_LOCAL_SPEAKER_SEGMENTATION_MODEL', 'remote/model-id')
    with pytest.raises(AIConfigurationError, match='JJYB_LOCAL_SPEAKER_SEGMENTATION_MODEL'):
        CommentaryServiceEnhanced._load_local_speaker_pipeline()


def test_local_speaker_clusters_never_substitute_for_verified_identity():
    from backend.services.commentary_service_enhanced import CommentaryServiceEnhanced

    # The first utterance crosses a shot cut at 1s; the original boundaries are retained.
    dialogue = [{'start': 0.5, 'end': 1.5, 'text': '有人叫小夏'},
                {'start': 2., 'end': 3., 'text': '合成对白二'},
                {'start': 4., 'end': 5., 'text': '合成对白三'},
                {'start': 6., 'end': 7., 'text': '声音重叠'},
                {'start': 8., 'end': 9., 'text': '只覆盖一半'}]
    turns = [(0.4, 1.6, 9), (2., 3., 4), (4., 5., 9),
             (6., 7., 4), (6.4, 7., 9), (8., 8.5, 9)]
    verified = [{'start': 0.4, 'end': 1.6, 'name': '阿春', 'reference': '授权人工核校 01'},
                {'start': 1.9, 'end': 3.1, 'name': '小夏', 'reference': '授权人工核校 02'},
                {'start': 2.2, 'end': 2.4, 'name': '阿冬', 'reference': '冲突记录'},
                {'start': 6., 'end': 7., 'name': '小夏', 'reference': '无法定位到单一说话人'}]
    rows = CommentaryServiceEnhanced._attribute_local_dialogue(dialogue, turns, verified)
    assert [(row['start'], row['end'], row['text']) for row in rows] == [
        (row['start'], row['end'], row['text']) for row in dialogue]
    assert [row['speaker_id'] for row in rows] == ['speaker-1', 'speaker-2', 'speaker-1', None, None]
    assert rows[0]['speaker_name'] == '阿春'
    assert rows[0]['speaker_evidence'] == {'source': 'verified_local_annotation', 'start': 0.4,
                                           'end': 1.6, 'reference': '授权人工核校 01'}
    assert all('speaker_name' not in row for row in rows[1:])


@pytest.mark.parametrize('status', [200, 307])
def test_local_vision_sends_ordered_frames_without_proxy_or_redirect(monkeypatch, status):
    import numpy as np
    import requests
    from backend.config.ai_config import AIRequestError
    from backend.engine.vision_analyzer import VisionAnalyzer

    url = 'http://127.0.0.1:8766/v1/chat/completions'
    monkeypatch.setenv('JJYB_LOCAL_VISION_URL', url)
    monkeypatch.setenv('JJYB_LOCAL_VISION_MODEL', 'vision-test')
    session = Mock()
    session.__enter__ = Mock(return_value=session)
    session.__exit__ = Mock(return_value=False)
    response = Mock(status_code=status)
    response.json.return_value = {'choices': [{'message': {'content': '{"action":"女孩推门走入。"}'}}]}

    def post(target, *, json, allow_redirects, timeout):
        assert target == url and not allow_redirects and not session.trust_env
        assert json['model'] == 'vision-test'
        assert json['max_tokens'] == 128
        assert json['response_format']['type'] == 'json_schema'
        schema = json['response_format']['json_schema']['schema']
        assert schema['required'] == ['action'] and schema['additionalProperties'] is False
        parts = json['messages'][0]['content']
        assert [part['type'] for part in parts] == ['text', 'text', 'image_url', 'text', 'image_url']
        assert '1.000' in parts[1]['text'] and '2.000' in parts[3]['text']
        assert parts[2]['image_url']['url'].startswith('data:image/jpeg;base64,')
        assert parts[2]['image_url']['url'] != parts[4]['image_url']['url']
        return response

    session.post.side_effect = post
    monkeypatch.setattr(requests, 'Session', lambda: session)
    describe = VisionAnalyzer.local_action_model()
    frames = [(1., np.zeros((8, 8, 3), dtype=np.uint8)), (2., np.full((8, 8, 3), 255, dtype=np.uint8))]
    if status == 307:
        with pytest.raises(AIRequestError):
            describe(frames)
        response.json.assert_not_called()
    else:
        assert describe(frames) == '女孩推门走入。'
        from backend.config.ai_config import AIResponseError
        choice = response.json.return_value['choices'][0]
        choice['finish_reason'] = 'length'
        with pytest.raises(AIResponseError):
            describe(frames)
        del choice['finish_reason']
        message = choice['message']
        message['content'] = '```json\n{"action": null}\n```'
        assert describe(frames) is None
        for invalid in ('{"objects":["门"]}', '说明\n```json\n{"action":null}\n```',
                        '{"action":"开门","action":null}', '```json\n[]\n```'):
            message['content'] = invalid
            with pytest.raises(AIResponseError):
                describe(frames)


def test_local_visual_timeout_is_distinct_and_does_not_expose_transport_details(monkeypatch, caplog):
    import numpy as np
    import requests
    from backend.config.ai_config import AIRequestError
    from backend.engine.vision_analyzer import VisionAnalyzer

    monkeypatch.setenv('JJYB_LOCAL_VISION_URL', 'http://127.0.0.1:8766/v1/chat/completions')
    monkeypatch.setenv('JJYB_LOCAL_VISION_MODEL', 'vision-test')
    session = Mock()
    session.__enter__ = Mock(return_value=session)
    session.__exit__ = Mock(return_value=False)
    session.post.side_effect = requests.ReadTimeout('private transport detail')
    monkeypatch.setattr(requests, 'Session', lambda: session)
    frames = [(0., np.zeros((8, 8, 3), dtype=np.uint8))]
    with pytest.raises(AIRequestError, match='本机视觉模型响应超时') as error:
        VisionAnalyzer.local_action_model()(frames)
    assert error.value.__cause__ is None
    assert 'read_timeout' in caplog.text
    assert 'private transport detail' not in caplog.text


def test_local_visual_capability_rejects_cloud_and_hostname_before_transport(monkeypatch):
    import requests
    from backend.config.ai_config import AIConfigurationError
    from backend.engine.vision_analyzer import VisionAnalyzer

    monkeypatch.setenv('JJYB_LOCAL_VISION_MODEL', 'vision-test')
    session = Mock(side_effect=AssertionError('must not touch the network'))
    monkeypatch.setattr(requests, 'Session', session)
    for url in ('https://192.0.2.1/v1/chat/completions', 'http://localhost:8766/v1/chat/completions', ''):
        monkeypatch.setenv('JJYB_LOCAL_VISION_URL', url)
        with pytest.raises(AIConfigurationError, match='JJYB_LOCAL_VISION_URL'):
            VisionAnalyzer.local_action_model()
    session.assert_not_called()


def test_local_visual_evidence_samples_through_the_final_shot(monkeypatch):
    import numpy as np
    from backend.engine.vision_analyzer import VisionAnalyzer

    frame = np.zeros((8, 8, 3), dtype=np.uint8)
    capture = Mock()
    capture.isOpened.return_value = True
    capture.set.return_value = True
    capture.read.return_value = (True, frame)
    monkeypatch.setattr('backend.engine.vision_analyzer.cv2.VideoCapture', lambda _: capture)
    infer = Mock(side_effect=[None, '女孩推门走入。', '男孩挥手道别。'])
    scenes = [{'id': 'begin', 'start_time': 0, 'end_time': 10},
              {'id': 'end', 'start_time': 10, 'end_time': 12}]
    analyzer = VisionAnalyzer(load_models=False)
    evidence = analyzer.collect_local_actions('synthetic.mp4', scenes, 10, infer)
    assert infer.call_count == 3
    assert [row['scene_id'] for row in evidence] == ['begin', 'end']
    assert evidence[-1]['description'] == '男孩挥手道别。'
    assert evidence[-1]['start_time'] == 10 and evidence[-1]['end_time'] == 12
    assert len(evidence[-1]['frame_timestamps']) == 4
    assert all(10 <= stamp < 12 for stamp in evidence[-1]['frame_timestamps'])
    capture.release.assert_called_once()


def test_local_commentary_asr_refuses_model_without_local_tokenizer(monkeypatch, tmp_path):
    from backend.config.ai_config import AIConfigurationError
    from backend.services.commentary_service_enhanced import CommentaryServiceEnhanced

    monkeypatch.setenv('JJYB_LOCAL_ASR_MODEL', str(tmp_path))
    whisper_model = Mock(side_effect=AssertionError('must not initialize or download a model'))
    monkeypatch.setitem(sys.modules, 'faster_whisper', types.SimpleNamespace(WhisperModel=whisper_model))
    with pytest.raises(AIConfigurationError, match='tokenizer.json'):
        CommentaryServiceEnhanced._transcribe_local_dialogue('synthetic.mp4')
    whisper_model.assert_not_called()


def test_local_commentary_asr_distinguishes_missing_audio(monkeypatch, tmp_path):
    from backend.services.commentary_service_enhanced import CommentaryInputError, CommentaryServiceEnhanced

    monkeypatch.setenv('JJYB_LOCAL_ASR_MODEL', str(tmp_path))
    (tmp_path / 'tokenizer.json').write_text('{}', encoding='utf-8')
    whisper = Mock(side_effect=AssertionError('no audio to transcribe'))
    monkeypatch.setitem(sys.modules, 'faster_whisper', types.SimpleNamespace(WhisperModel=whisper))
    audio = Mock()
    audio.__enter__ = Mock(return_value=types.SimpleNamespace(streams=types.SimpleNamespace(audio=[])))
    audio.__exit__ = Mock(return_value=False)
    monkeypatch.setitem(sys.modules, 'av', types.SimpleNamespace(open=lambda *_, **__: audio, FFmpegError=ValueError))
    source = tmp_path / 'synthetic.mp4'
    source.touch()
    with pytest.raises(CommentaryInputError, match='没有音轨'):
        CommentaryServiceEnhanced._transcribe_local_dialogue(str(source))
    whisper.assert_not_called()


@pytest.mark.parametrize('provided', [False, True])
def test_local_commentary_process_checkpoints_separate_automatic_and_provided_scripts(monkeypatch, tmp_path, provided):
    from backend.services import checkpoint_service as checkpoint_module
    from backend.services.commentary_service_enhanced import CommentaryServiceEnhanced

    monkeypatch.setenv('JJYB_COMMENTARY_LOCAL_ONLY', '1')
    checkpoint_dir = str(tmp_path / 'checkpoints')
    store = checkpoint_module.CheckpointService(checkpoint_dir)
    monkeypatch.setattr(checkpoint_module, 'get_checkpoint_service', lambda: store)
    store.create_checkpoint('task', 'project', 'commentary')
    store.mark_stage_completed('task', 'analyze', {'vision_results': {'cloud_vision': {'available': True}}})
    store.mark_stage_completed('task', 'script_generate', {'script': {'title': 'stale cached script'}})

    service = CommentaryServiceEnhanced.__new__(CommentaryServiceEnhanced)
    service.db_manager = Mock()
    service._emit_progress = Mock()
    analysis = {'local_only': True, 'analysis_source': 'local_vision', 'dialogue_segments': [
        {'start': 0.0, 'end': 1.0, 'text': '合成对白'},
    ]}
    automatic = {'title': '自动成稿'}
    manual = {'title': '已确认稿'}
    service._analyze_video = Mock(return_value=analysis)
    service._generate_script = Mock(return_value=automatic)
    service._generate_voiceover = Mock(return_value=None)
    config = {'local_only': False, 'tts_engine': 'authorized_clone'}
    if provided:
        config.update(use_provided_script=True, script=manual)

    response = service.process_video('project', 'synthetic.mp4', config, task_id='task')

    # Stop immediately after the script checkpoint; no real TTS or renderer runs.
    assert response['code'] == 1
    assert '配音生成失败' in response['msg']
    expected_script = manual if provided else automatic
    persisted = checkpoint_module.CheckpointService(checkpoint_dir).get_checkpoint('task')
    assert persisted.metadata['local_only'] is True
    assert persisted.stage_data['analyze']['vision_results'] == analysis
    assert persisted.stage_data['script_generate'] == {
        'script': expected_script, 'script_source': 'provided' if provided else 'local_generated',
    }
    expected_config = {**config, 'local_only': True}
    service._analyze_video.assert_called_once_with('synthetic.mp4', 'task', expected_config)
    if provided:
        service._generate_script.assert_not_called()
    else:
        service._generate_script.assert_called_once_with(analysis, expected_config, 'task')
    service._generate_voiceover.assert_called_once_with(expected_script, expected_config, 'task')
