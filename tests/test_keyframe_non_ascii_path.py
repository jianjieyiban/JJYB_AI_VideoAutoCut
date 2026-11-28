import numpy as np

from backend.engine import video_analyzer


def test_forced_local_smart_segmentation_does_not_reuse_deep_model_task(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from threading import Event

    from flask import Flask
    from backend.api import commentary_api as api

    done = Event()
    calls = []

    def segment(**kwargs):
        calls.append(kwargs)
        done.set()
        return {'shots': []}

    monkeypatch.setenv('JJYB_COMMENTARY_LOCAL_ONLY', '1')
    monkeypatch.setattr(api, '_resolve_and_validate_video_path', lambda _: (tmp_path / 'source.mp4', 'source.mp4'))
    monkeypatch.setattr(api, 'commentary_service', SimpleNamespace(smart_segment_shots=segment))
    monkeypatch.setattr(api, '_smart_segment_tasks', {
        'old': {'video_path': 'source.mp4', 'status': 'completed', 'result': {'shots': [1]}}
    })
    app = Flask(__name__)
    app.register_blueprint(api.commentary_bp)
    with app.test_client() as client:
        response = client.post('/smart-segment', json={'video_path': 'source.mp4', 'use_transnetv2': True, 'max_shots': 1})
    assert response.get_json()['data']['task_id'] != 'old'
    assert done.wait(2)
    assert calls[0]['use_transnetv2'] is False
    assert calls[0]['max_shots'] is None


class FakeCapture:
    def __init__(self, path):
        self.remaining = 90

    def isOpened(self):
        return True

    def get(self, prop):
        return 30.0 if prop == video_analyzer.cv2.CAP_PROP_FPS else 90.0

    def read(self):
        if self.remaining <= 0:
            return False, None
        self.remaining -= 1
        return True, np.full((72, 128, 3), 127, dtype=np.uint8)

    def release(self):
        pass


def test_key_frames_are_written_under_non_ascii_directory(tmp_path, monkeypatch):
    source = tmp_path / 'source.mp4'
    source.write_bytes(b'placeholder')
    monkeypatch.setattr(video_analyzer.cv2, 'VideoCapture', FakeCapture)
    analyzer = video_analyzer.VideoAnalyzer(output_dir=str(tmp_path / 'JJYB_AI智剪' / '分析'))

    frames = analyzer.extract_key_frames(str(source), interval_seconds=1.0, max_frames=10)

    assert len(frames) == 3
    for item in frames:
        data = open(item['frame_path'], 'rb').read()
        assert data[:2] == b'\xff\xd8'
        decoded = video_analyzer.cv2.imdecode(np.frombuffer(data, dtype=np.uint8), video_analyzer.cv2.IMREAD_COLOR)
        assert decoded.shape == (72, 128, 3)


def test_remix_representative_frame_uses_unicode_safe_output(tmp_path, monkeypatch):
    from backend.services import remix_service

    class SeekableCapture(FakeCapture):
        def set(self, prop, value):
            return True

    root = tmp_path / '工程'
    monkeypatch.setattr(remix_service, 'PROJECT_ROOT', root)
    monkeypatch.setattr(remix_service.cv2, 'VideoCapture', SeekableCapture)
    monkeypatch.setattr(remix_service.cv2, 'imwrite', lambda *args: False)
    service = remix_service.RemixService.__new__(remix_service.RemixService)

    result = service._extract_highlight_representative_frame('素材.mp4', {'end_time': 2})

    assert result.parent == root / 'output' / 'tmp'
    assert result.read_bytes().startswith(b'\xff\xd8')


def test_highlight_face_detection_reads_unicode_keyframe(tmp_path, monkeypatch):
    from backend.utils import highlight_scorer

    root = tmp_path / '镜头'
    root.mkdir()
    path = root / '关键帧.jpg'
    ok, encoded = video_analyzer.cv2.imencode('.jpg', np.full((72, 128, 3), 127, dtype=np.uint8))
    assert ok
    path.write_bytes(encoded.tobytes())
    monkeypatch.setattr(video_analyzer.cv2, 'imread', lambda *args: None)

    class FaceCascade:
        def detectMultiScale(self, gray, **kwargs):
            return [(0, 0, 40, 40)] if gray.shape == (72, 128) else []

    monkeypatch.setattr(highlight_scorer, '_get_face_cascade', FaceCascade)
    assert highlight_scorer._detect_face_in_image(str(path))


def test_commentary_cloud_vision_receives_encoded_unicode_path(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    from backend.services import commentary_service_enhanced as commentary

    cloud_paths = []

    def analyze_image(path, *args, **kwargs):
        image = Path(path)
        assert image.read_bytes().startswith(b'\xff\xd8')
        cloud_paths.append(image)
        return '实测关键帧描述'

    root = tmp_path / '原创解说'
    root.mkdir()
    source = root / '素材.mp4'
    source.touch()
    monkeypatch.setattr(commentary, 'TEMP_DIR', root)
    monkeypatch.setattr(video_analyzer.cv2, 'imwrite', lambda *args: False)
    service = commentary.CommentaryServiceEnhanced.__new__(commentary.CommentaryServiceEnhanced)
    service.config_manager = SimpleNamespace(global_config=SimpleNamespace(strict_ai_results=False))
    service._emit_progress = lambda *args: None
    service.multi_model = SimpleNamespace(analyze_image=analyze_image)
    service.vision_analyzer = SimpleNamespace(analyze_video=lambda *args, **kwargs: {
        'scenes': [], 'descriptions': [], 'keyframes': [
            {'scene_id': 1, 'timestamp': 1, 'image': np.zeros((72, 128, 3), dtype=np.uint8)},
        ],
    })
    monkeypatch.setattr(commentary.CommentaryServiceEnhanced, '_transcribe_local_dialogue',
                        staticmethod(lambda *_: []))

    result = service._analyze_video(str(source), 'test', {'strict_ai_results': True})

    assert result['cloud_vision']['available'] is True
    assert result['descriptions'][0]['enhanced_description'] == '实测关键帧描述'
    assert len(cloud_paths) == 1 and not cloud_paths[0].exists()
