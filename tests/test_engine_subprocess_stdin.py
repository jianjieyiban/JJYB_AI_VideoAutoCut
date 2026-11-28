import ast
import importlib.util
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize('version,codec_major,too_old', [
    ('3.4.13', 57, True),
    ('n4.0.0', 58, False),
    ('2026-07-13-git-9c2aabaa34-full_build-www.gyan.dev', 63, False),
    ('N-90000-test', 57, True),
])
def test_ffmpeg_minimum_version_accepts_compatible_git_build(monkeypatch, version, codec_major, too_old):
    from backend.utils import ffmpeg_utils

    banner = f'ffmpeg version {version} Copyright\nlibavcodec     {codec_major}.  6.100 / {codec_major}.  6.100\n'
    monkeypatch.setattr(ffmpeg_utils.shutil, 'which', lambda name: name)
    monkeypatch.setattr(ffmpeg_utils.subprocess, 'run', lambda *args, **kwargs:
                        subprocess.CompletedProcess([], 0, banner, ''))

    info = ffmpeg_utils.find_ffmpeg()
    assert info.found and info.version == version
    assert bool(info.error) == too_old


ROOT = Path(__file__).resolve().parents[1]
ENGINE_FILES = (
    'auto_clip_controller', 'smart_shot_segmenter', 'audio_processor',
    'audio_normalizer', 'video_clipper', 'tts_engine', 'video_composer',
)


def media_calls():
    for name in ENGINE_FILES:
        path = ROOT / 'backend' / 'engine' / f'{name}.py'
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == 'subprocess'
                    and node.func.attr in ('run', 'Popen')):
                yield pytest.param(name, node, id=f'{name}:{node.lineno}')


@pytest.mark.parametrize('name,call', list(media_calls()))
def test_media_subprocess_does_not_inherit_protocol_stdin(name, call):
    """All direct subprocess calls in these engines run file-backed FFmpeg/ffprobe."""
    keywords = {keyword.arg: keyword.value for keyword in call.keywords}
    if 'input' in keywords:
        assert 'stdin' not in keywords, 'Real piped input must remain usable'
        return
    stdin = keywords.get('stdin')
    assert stdin is not None, f'{name}:{call.lineno} inherits JSON-RPC stdin'
    assert ast.unparse(stdin) == 'subprocess.DEVNULL'


@pytest.mark.parametrize('method,args', [
    ('cut_audio', ('input.wav', 'output.wav', 0, 1)),
    ('merge_audios', (['first.wav', 'second.wav'], 'output.wav')),
    ('mix_audios', ('first.wav', 'second.wav', 'output.wav')),
    ('adjust_volume', ('input.wav', 'output.wav')),
    ('convert_format', ('input.wav', 'output.mp3')),
])
def test_audio_processing_passes_devnull_to_ffmpeg(tmp_path, monkeypatch, method, args):
    path = ROOT / 'backend' / 'engine' / 'audio_processor.py'
    spec = importlib.util.spec_from_file_location('_stdin_audio_processor', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    run = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
    monkeypatch.setattr(module.subprocess, 'run', run)
    monkeypatch.chdir(tmp_path)
    processor = module.AudioProcessor(ffmpeg_path='bundled-ffmpeg')

    assert getattr(processor, method)(*args) is True
    assert run.call_count == 1
    assert run.call_args.args[0][0] == 'bundled-ffmpeg'
    assert run.call_args.kwargs.get('stdin') == subprocess.DEVNULL
