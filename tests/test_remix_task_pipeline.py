import json
import math
from fractions import Fraction
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from unittest.mock import Mock

import pytest

from backend.engine.video_processor import VideoProcessor
from backend.services import task_service
from backend.api import remix_api
from flask import Flask
from backend.services.task_service import TaskService


@pytest.fixture
def workdir():
    # Never put generated media in the workspace (including pytest's basetemp).
    with tempfile.TemporaryDirectory(prefix='remix-pipeline-') as directory:
        yield Path(directory)


@pytest.fixture
def service(monkeypatch, workdir):
    instance = TaskService.__new__(TaskService)
    instance.base_dir = workdir
    instance.db_manager = Mock()
    instance.socketio = Mock()
    from backend.services import checkpoint_service
    monkeypatch.setattr(checkpoint_service, 'get_checkpoint_service', lambda: Mock())
    real_probe = task_service._probe_remix_media

    def probe(path):
        if not isinstance(instance.video_processor, Mock):
            return real_probe(path)
        info = instance.video_processor.get_video_info(str(path))
        return {
            'format': {'duration': info.get('duration')},
            'streams': [{'codec_type': 'video', 'width': 96, 'height': 64,
                         'avg_frame_rate': '30/1', 'codec_name': 'h264'}],
        }

    monkeypatch.setattr(task_service, '_probe_remix_media', probe)
    return instance


def completed_output(service):
    call = service.db_manager.update_task_status.call_args
    assert call.args[1] == 'completed', call
    return call.kwargs['output_data']


def beat_engine(monkeypatch, matches):
    engine = Mock(librosa_available=True, cv2_available=True)
    engine.create_beat_remix.return_value = {'beat_matches': matches}
    monkeypatch.setattr(task_service, 'get_beat_remix_engine', lambda: engine)


def test_music_timeline_preserves_export_speed(service, workdir, monkeypatch):
    source = workdir / 'source.mp4'
    source.touch()
    bgm = workdir / 'music.wav'
    bgm.touch()
    processor = Mock()
    processor.get_video_info.return_value = {'duration': 1.0, 'has_audio': True}

    def render(*args, **kwargs):
        Path(args[1]).touch()
        return True

    processor.cut_video_with_speed.side_effect = render
    processor.convert_video.side_effect = render
    service.video_processor = processor
    beat_engine(monkeypatch, [{
        'clip_path': str(source), 'source_start': 0, 'source_end': 1.5,
        'output_duration': 1.0, 'playback_speed': 1.5,
        'start_time': 0, 'end_time': 1.0,
    }])

    def fake_ffmpeg(command, **kwargs):
        Path(command[-1]).touch()
        return Mock(returncode=0)

    monkeypatch.setattr(task_service.subprocess, 'run', fake_ffmpeg)
    service._run_remix_task('speed', {'plan': {
        'mode': 'music', 'video_paths': [str(source)],
        'bgm_file': str(bgm), 'target_duration_seconds': 1,
    }})
    clip = completed_output(service)['timeline'][0]
    assert clip['final_duration'] == 1.0
    assert clip['speed_factor'] == 1.5
    assert clip['end'] - clip['start'] == clip['final_duration']
    output = completed_output(service)
    assert output['bgm_path'] == str(bgm)
    assert output['source_audio_replaced'] is True


@pytest.mark.parametrize('bgm_duration,has_audio,accepted', [
    (0, True, False), (2.2, True, False), (1.8, True, False),
    (2, False, False), (2.079, True, True), (1.921, True, True),
])
def test_general_bgm_requires_probe_audio_and_matching_duration(
        service, workdir, caplog, bgm_duration, has_audio, accepted):
    source = workdir / 'source.mp4'
    source.touch()
    bgm = workdir / 'music.wav'
    bgm.touch()
    processor = Mock()

    def info(path):
        if str(path).endswith('_with_bgm.mp4'):
            return {'duration': bgm_duration, 'has_audio': has_audio}
        return {'duration': 2, 'has_audio': True}

    def render(*args, **kwargs):
        Path(kwargs.get('output_path') or args[1]).touch()
        return True

    processor.get_video_info.side_effect = info
    processor.cut_video.side_effect = render
    processor.convert_video.side_effect = render
    processor.add_audio_to_video.side_effect = render
    service.video_processor = processor
    service._run_remix_task('bgm', {'plan': {
        'video_paths': [str(source)], 'auto_highlight': False,
        'bgm_file': str(bgm), 'target_duration_seconds': 2,
    }})
    output = completed_output(service)
    assert output['output_path'].endswith('_with_bgm.mp4') is accepted
    assert output['bgm_path'] == (str(bgm) if accepted else '')
    assert output['source_audio_replaced'] is accepted
    assert output['duration_tolerance_seconds'] == 0.35
    assert output['timeline'][0]['final_duration'] == 2
    assert output['timeline'][0]['speed_factor'] == 1
    if not accepted:
        assert 'BGM' in caplog.text and '弃用' in caplog.text


def test_automatically_selected_bgm_is_saved(service, workdir, monkeypatch):
    source = workdir / 'source.mp4'
    source.touch()
    audio_dir = workdir / 'audio'
    audio_dir.mkdir()
    bgm = audio_dir / 'default_bgm.mp3'
    bgm.touch()
    monkeypatch.setattr(task_service, 'AUDIO_DIR', audio_dir)
    monkeypatch.setattr(task_service.subprocess, 'run', lambda *args, **kwargs: Mock(
        returncode=0, stdout='{"format":{"duration":"20"}}'))
    processor = Mock()

    def render(*args, **kwargs):
        Path(kwargs.get('output_path') or args[1]).touch()
        return True

    processor.get_video_info.return_value = {'duration': 2, 'has_audio': True}
    processor.cut_video.side_effect = render
    processor.convert_video.side_effect = render
    processor.add_audio_to_video.side_effect = render
    service.video_processor = processor
    service._run_remix_task('auto-bgm', {'plan': {
        'video_paths': [str(source)], 'auto_highlight': False,
        'auto_bgm': True, 'target_duration_seconds': 2,
    }})
    output = completed_output(service)
    assert output['bgm_path'] == str(bgm)
    assert output['source_audio_replaced'] is True


def test_draft_voiceover_excludes_clips_removed_by_target_duration(service, workdir):
    source = workdir / 'source.mp4'
    source.touch()
    processor = Mock()
    processor.get_video_info.side_effect = lambda path: {
        'duration': 2.0 if Path(path) == source else 1.0,
    }

    def render(*args, **kwargs):
        Path(kwargs.get('output_path') or args[1]).touch()
        return True

    processor.cut_video.side_effect = render
    processor.convert_video.side_effect = render
    processor.merge_videos_with_transitions.side_effect = render
    service.video_processor = processor
    service.tts_engine = Mock()

    def synthesize(**kwargs):
        Path(kwargs['output_path']).write_bytes(b'audio')
        return True

    service.tts_engine.synthesize.side_effect = synthesize
    service._run_remix_task('draft-voice', {'plan': {
        'video_paths': [str(source)], 'target_duration_seconds': 1,
        'auto_voiceover': True, 'voice': 'test', 'auto_bgm': False,
        'clips': [
            {'video_path': str(source), 'start_time': 0, 'end_time': 1, 'description': '保留片段'},
            {'video_path': str(source), 'start_time': 1, 'end_time': 2, 'description': '裁掉片段'},
        ],
    }})
    output = completed_output(service)
    assert len(output['timeline']) == 1
    assert service.tts_engine.synthesize.call_args.kwargs['text'] == '保留片段'
    assert output['subtitle_text'] == '保留片段'
    assert output['audio_paths']
    processor.add_audio_to_video.assert_not_called()


def test_progress_exposes_completed_audio_metadata(monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(remix_api.remix_bp, url_prefix='/api/remix')
    db = Mock()
    db.get_task.return_value = {'id': 'done', 'status': 'completed', 'output_data': {
        'bgm_path': 'rendered.mp3', 'source_audio_replaced': True,
        'width': 1280, 'height': 720, 'fps': 24000 / 1001, 'codec': 'hevc',
        'bitrate': 3_000_000, 'video_bitrate': 2_900_000,
        'bgm_duration': 0.75, 'audio_duration': 1.2,
        'transition_applied': 'cut', 'transition_overlap_seconds': 0,
    }}
    monkeypatch.setattr(remix_api, '_db_manager', db)
    result = app.test_client().get('/api/remix/progress/done').json['data']
    assert result['bgm_path'] == 'rendered.mp3'
    assert result['source_audio_replaced'] is True
    assert (result['width'], result['height'], result['fps']) == (1280, 720, 24000 / 1001)
    assert (result['codec'], result['bitrate'], result['video_bitrate']) == ('hevc', 3_000_000, 2_900_000)
    assert (result['bgm_duration'], result['audio_duration']) == (0.75, 1.2)
    assert (result['transition_applied'], result['transition_overlap_seconds']) == ('cut', 0)


def test_export_passes_replaced_audio_to_draft_timeline(monkeypatch, tmp_path):
    source = tmp_path / 'source.mp4'
    source.touch()
    app = Flask(__name__)
    app.register_blueprint(remix_api.remix_bp, url_prefix='/api/remix')
    service = Mock()
    service.export_jianying_draft.return_value = {}
    monkeypatch.setattr(remix_api, 'remix_service', service)
    response = app.test_client().post('/api/remix/export-jianying-draft', json={
        'project_id': 'A', 'timeline': [{'source_video': str(source), 'source_start': 0, 'source_end': 2}],
        'bgm_path': 'rendered.mp3', 'source_audio_replaced': True,
    })
    assert response.json['code'] == 0
    assert service.export_jianying_draft.call_args.kwargs['timeline'][0]['source_audio_replaced'] is True


def make_media(path, duration, audio=False, size='96x64', fps=30, color='blue'):
    command = ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
               f'color=c={color}:s={size}:r={fps}']
    if audio:
        command += ['-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000']
    command += ['-t', str(duration), '-c:v', 'libx264', '-preset', 'ultrafast',
                '-pix_fmt', 'yuv420p']
    if audio:
        command += ['-c:a', 'aac']
    result = subprocess.run(command + [str(path)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('with_audio', [False, True])
def test_concat_mixed_fps_hd_unicode_and_quote_path(workdir, monkeypatch, with_audio):
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        pytest.skip('ffmpeg and ffprobe are required')
    processor = VideoProcessor()
    monkeypatch.setattr(processor, '_merge_via_filter_complex',
                        Mock(side_effect=AssertionError('normalization must succeed without fallback')))
    folder = workdir / "中文 空格's"
    folder.mkdir()
    paths = [folder / '片段一.mp4', folder / '片段二.mp4']
    make_media(paths[0], 0.6, audio=with_audio, size='1920x1080', fps=24)
    make_media(paths[1], 0.6, audio=False, size='1280x720', fps=60)
    output = folder / '成片.mp4'
    assert processor.merge_videos_with_transitions(
        [str(path) for path in paths], str(output), transition='cut', durations=[0.517, 0.517])
    info = processor.get_video_info(str(output))
    assert abs(info['duration'] - 1.034) <= 0.08
    assert info['has_audio'] is True
    decoded = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(output), '-f', 'null', '-'],
                             capture_output=True, text=True, timeout=60)
    assert decoded.returncode == 0, decoded.stderr


@pytest.mark.parametrize('mode', ['general', 'music'])
def test_run_remix_task_real_multisegment_pipeline(service, workdir, monkeypatch, mode):
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        pytest.skip('ffmpeg and ffprobe are required')
    processor = VideoProcessor()
    monkeypatch.setattr(processor, '_merge_via_filter_complex',
                        Mock(side_effect=AssertionError('cut must not fall back to multi-input filters')))
    service.video_processor = processor
    source = workdir / 'source.mp4'
    bgm = workdir / 'music.mp4'
    long_run = os.environ.get('REMIX_PIPELINE_LONG') == '1'
    count = 120 if long_run else 24
    segment_duration = 5.017 if long_run else 0.217
    target = count * segment_duration
    # Independently rounded clips would drift beyond the unchanged final gate.
    independent_frame_drift = count * (math.ceil(segment_duration * 30) / 30 - segment_duration)
    assert independent_frame_drift > 0.35
    make_media(source, 10 if long_run else 2, audio=True)
    make_media(bgm, 1, audio=True)
    plan = {
        'mode': mode, 'video_paths': [str(source)], 'target_duration_seconds': target,
        'auto_highlight': False, 'auto_bgm': False,
    }
    if mode == 'music':
        matches = []
        for index in range(count):
            speed = 1.5 if index % 2 == 0 else 0.75
            matches.append({
                'clip_path': str(source), 'source_start': 0,
                'source_end': segment_duration * speed,
                'output_duration': segment_duration, 'playback_speed': speed,
                'start_time': index * segment_duration,
                'end_time': (index + 1) * segment_duration, 'beat_index': index,
            })
        beat_engine(monkeypatch, matches)
        plan['bgm_file'] = str(bgm)
    else:
        plan['clips'] = [
            {'video_path': str(source), 'start_time': 0, 'end_time': segment_duration}
            for _ in range(count)
        ]
    service._run_remix_task('real-' + mode, {'plan': plan})
    output = completed_output(service)
    path = Path(output['output_path'])
    assert path.is_file() and path.stat().st_size > 0
    actual = processor.get_video_info(str(path))
    assert output['transition_applied'] == 'cut'
    assert output['transition_overlap_seconds'] == 0
    assert all(clip['transition_overlap_seconds'] == 0 for clip in output['timeline'])
    if mode == 'music':
        assert output['bgm_duration'] == pytest.approx(1, abs=0.03)
    assert abs(actual['duration'] - target) <= 0.35
    assert output['actual_duration_seconds'] == actual['duration']
    assert output['duration_tolerance_seconds'] == 0.35
    assert output['duration_within_tolerance'] is True
    timeline = output['timeline']
    assert len(timeline) == count
    assert timeline[-1]['end'] == pytest.approx(target)
    for index, clip in enumerate(timeline):
        assert clip['start'] == pytest.approx(index * segment_duration)
        assert clip['final_duration'] == pytest.approx(segment_duration)
        assert clip['duration'] == pytest.approx(segment_duration)
        expected_speed = (1.5 if index % 2 == 0 else 0.75) if mode == 'music' else 1
        assert clip['speed_factor'] == pytest.approx(expected_speed)
        assert clip['source_end'] - clip['source_start'] == pytest.approx(
            clip['final_duration'] * clip['speed_factor'])
    if mode == 'music':
        assert actual['has_audio'] is True
        assert output['beat_remix_used'] is True
    print(f'{mode}: clips={count}, target={target:.3f}s, actual={actual["duration"]:.3f}s, '
          f'independent_frame_drift={independent_frame_drift:.3f}s, timeline={timeline[-1]["end"]:.3f}s')


@pytest.mark.parametrize('codec,bitrate_control,expected_codec', [
    ('h264', 'low', 'h264'), ('h264', 'medium', 'h264'), ('h264', 'high', 'h264'),
    ('h265', 'auto', 'hevc'),
    ('vp9', 'auto', 'vp9'), ('av1', 'auto', 'av1'),
])
def test_real_export_uses_render_options_and_probes_final_output(
        service, workdir, codec, bitrate_control, expected_codec):
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        pytest.skip('ffmpeg and ffprobe are required')
    service.video_processor = VideoProcessor()
    source = workdir / 'source.mp4'
    make_media(source, 3, audio=True, fps='24000/1001')
    service._run_remix_task('options', {'plan': {
        'video_paths': [str(source)], 'target_duration_seconds': 3,
        'auto_highlight': False, 'auto_bgm': False,
        'video_resolution': '720p', 'video_codec': codec, 'bitrate_control': bitrate_control,
    }})
    output = completed_output(service)
    probe = json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', output['output_path'],
    ], text=True, timeout=30))
    video = next(stream for stream in probe['streams'] if stream['codec_type'] == 'video')
    assert (video['width'], video['height'], video['codec_name']) == (1280, 720, expected_codec), video
    assert (output['width'], output['height'], output['codec']) == (1280, 720, expected_codec)
    assert output['fps'] == pytest.approx(float(Fraction(video['avg_frame_rate'])))
    assert output['fps'] == pytest.approx(24000 / 1001)
    assert output['bitrate'] == int(probe['format']['bit_rate'])
    assert output['video_bitrate'] == int(video['bit_rate'])
    if bitrate_control != 'auto':
        expected_bitrate = {'low': 3_000_000, 'medium': 6_000_000, 'high': 12_000_000}[bitrate_control]
        assert output['video_bitrate'] == pytest.approx(expected_bitrate, rel=0.15)
    payload = next(args[1] for args, _ in service.socketio.emit.call_args_list
                   if args[0] == 'task_progress' and args[1]['progress'] == 100)
    assert (payload['width'], payload['height'], payload['fps']) == (1280, 720, output['fps'])
    print(f'{expected_codec}/{bitrate_control}: {video["width"]}x{video["height"]}, '
          f'{output["fps"]:.6f} fps, video={output["video_bitrate"]} bps')


@pytest.mark.parametrize('variant', ['explicit', 'automatic', 'whole', 'insufficient'])
def test_general_requested_transition_reports_actual_draft_and_audio_durations(
        service, workdir, variant):
    from backend.utils.jianying_detector import export_draft_package

    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        pytest.skip('ffmpeg and ffprobe are required')
    service.video_processor = VideoProcessor()
    source = workdir / 'red.mp4'
    incoming = workdir / 'blue.mp4'
    make_media(source, 0.8, audio=True, color='red')
    make_media(incoming, 1.2, audio=True, fps=60)
    service.tts_engine = Mock()

    def synthesize(**kwargs):
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                        'sine=duration=0.6', kwargs['output_path']], check=True, timeout=30)
        return True

    service.tts_engine.synthesize.side_effect = synthesize
    highlight = variant != 'whole'
    plan = {
        'video_paths': [str(source), str(incoming)], 'auto_bgm': False,
        'target_duration_seconds': 1.5, 'auto_transition': True, 'transition_style': 'fade',
        'auto_highlight': highlight, 'auto_voiceover': highlight, 'voice': 'test',
    }
    if highlight:
        plan['clips'] = [
            {'video_path': str(path), 'start_time': 0,
             'end_time': (1.0 if variant == 'explicit' else 0.7) if i else 0.8,
             'description': '测试配音'} for i, path in enumerate((source, incoming))
        ]
    if variant == 'automatic':
        plan['total_clips'] = 2
    service._run_remix_task('fade', {'plan': plan})
    if variant == 'insufficient':
        call = service.db_manager.update_task_status.call_args
        assert call.args[1] == 'failed'
        assert '扣除转场重叠后不足目标时长' in call.kwargs['error_message']
        return
    output = completed_output(service)

    def pixel(path, timestamp):
        result = subprocess.run(['ffmpeg', '-v', 'error', '-ss', str(timestamp), '-i', str(path),
                                 '-frames:v', '1', '-vf', 'scale=1:1', '-pix_fmt', 'rgb24',
                                 '-f', 'rawvideo', '-'], capture_output=True, check=True, timeout=30)
        return tuple(result.stdout)

    red, _, blue = pixel(output['output_path'], 0.7)
    assert red > 50 and blue > 50, 'the rendered boundary must contain both source colors'
    assert output['transition_applied'] == 'fade'
    assert output['transition_overlap_seconds'] == pytest.approx(0.2)
    assert output['transition_warning'] is None
    timeline = output['timeline']
    assert all(left['end'] == pytest.approx(right['start']) for left, right in zip(timeline, timeline[1:]))
    assert output['duration'] == pytest.approx(1.5, abs=1 / output['fps'])
    if highlight:
        assert output['audio_duration'] == pytest.approx(0.6, abs=0.04)
    draft = export_draft_package(str(workdir / 'draft'), 'test', timeline)
    content = json.loads((Path(draft['draft_path']) / 'draft_content.json').read_text(encoding='utf-8'))
    materials = {item['id']: item['path'] for item in content['materials']['videos']}
    track = next(track for track in content['tracks'] if track['type'] == 'video')
    boundary = 700_000
    segment = next(segment for segment in track['segments']
                   if segment['target_timerange']['start'] <= boundary <
                   segment['target_timerange']['start'] + segment['target_timerange']['duration'])
    draft_pixel = pixel(materials[segment['material_id']],
                        (boundary - segment['target_timerange']['start'] + segment['source_timerange']['start']) / 1e6)
    assert draft_pixel == pytest.approx((red, 0, blue), abs=9)
    assert draft['total_duration'] == pytest.approx(timeline[-1]['end'])
    assert draft['total_duration'] == pytest.approx(output['duration'], abs=1 / output['fps'])