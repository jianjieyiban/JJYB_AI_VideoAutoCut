#!/usr/bin/env python3
"""PyInstaller 打包前置依赖自检（Windows / Linux 通用）。

1.0.4 Linux 包云端崩溃的根因是构建 venv 残缺（requests 缺 urllib3 等传递依赖），
PyInstaller 静态分析静默漏包。构建前必须运行本脚本，任何缺失直接失败退出：
    python scripts/check_packaging_deps.py [--python /path/to/python]
"""
import argparse
from pathlib import Path
import shutil
import struct
import subprocess
import sys

# auto_clip 全链路运行时必需的第三方模块（含懒加载与传递依赖）
REQUIRED = [
    # HTTP / requests 传递依赖（1.0.4 云端崩溃点）
    "requests", "urllib3", "charset_normalizer", "idna", "certifi",
    # TTS：edge-tts（依赖 aiohttp）与 gTTS（依赖 requests）
    "edge_tts", "aiohttp", "aiosignal", "frozenlist", "multidict", "yarl",
    "propcache", "aiohappyeyeballs", "attrs", "srt", "tabulate", "gtts",
    # AI SDK：openai（依赖 httpx/pydantic）与 anthropic
    "openai", "httpx", "httpcore", "h11", "anyio", "sniffio", "jiter",
    "pydantic", "pydantic_core", "annotated_types", "anthropic",
    "docstring_parser",
    # 视频处理链
    "moviepy", "imageio_ffmpeg", "cv2", "scenedetect", "pydub",
    "pysrt", "soundfile", "PIL", "numpy",
    # 日志与工具
    "loguru", "yaml", "psutil", "dotenv",
]

REQUIRED_BINARIES = ["ffmpeg", "ffprobe"]


def check_interpreter(python: str) -> int:
    code = f"""
import importlib
import sys
failed = []
for name in {REQUIRED!r}:
    try:
        module = importlib.import_module(name)
        if name == 'moviepy':
            for symbol in ('VideoFileClip', 'AudioFileClip', 'CompositeAudioClip',
                           'CompositeVideoClip', 'TextClip', 'afx'):
                getattr(module, symbol)
            for method in ('subclipped', 'resized', 'with_audio', 'with_duration',
                           'with_start', 'with_end', 'with_position', 'with_effects'):
                if not callable(getattr(module.VideoFileClip, method, None)):
                    raise ImportError('MoviePy 2.x API missing: ' + method)
            for effect in ('MultiplyVolume', 'AudioFadeOut', 'AudioLoop'):
                getattr(module.afx, effect)
        if name == 'edge_tts':
            # 7.3.1 之前的 Sec-MS-GEC 握手已被服务端拒绝（403），配音必然失败
            version = tuple(int(part) for part in module.__version__.split('.')[:3])
            if version < (7, 3, 1):
                raise ImportError('edge-tts >= 7.3.1 required, found ' + module.__version__)
    except Exception as exc:
        failed.append(name)
        print(f'{{name}}: {{type(exc).__name__}}: {{exc}}', file=sys.stderr)
print('FAILED:' + ','.join(failed) if failed else 'DEPS_OK')
sys.exit(1 if failed else 0)
"""
    failed = False
    for command in ([python, "-c", code], [python, "-m", "pip", "check"]):
        try:
            out = subprocess.run(command, capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"[deps] FAIL ({python}): {exc}", file=sys.stderr)
            failed = True
            continue
        if out.returncode != 0 or (command[1] == '-c' and not out.stdout.rstrip().endswith('DEPS_OK')):
            failed = True
            print(f"[deps] FAIL ({python}): {out.stdout}\n{out.stderr}", file=sys.stderr)
    if not failed:
        print(f"[deps] all {len(REQUIRED)} modules imported, MoviePy API and pip check passed ({python})")
    return int(failed)


def is_dynamic_elf(path) -> bool:
    """ELF 含 PT_INTERP 段即为动态链接：运行时依赖宿主 ld.so 与 glibc。"""
    with open(path, 'rb') as handle:
        header = handle.read(64)
        if header[:4] != b'\x7fELF':
            return False
        order = '<' if header[5] == 1 else '>'
        if header[4] == 2:
            phoff, = struct.unpack_from(order + 'Q', header, 32)
            phentsize, phnum = struct.unpack_from(order + 'HH', header, 54)
        else:
            phoff, = struct.unpack_from(order + 'I', header, 28)
            phentsize, phnum = struct.unpack_from(order + 'HH', header, 42)
        for index in range(phnum):
            handle.seek(phoff + index * phentsize)
            if struct.unpack(order + 'I', handle.read(4))[0] == 3:
                return True
    return False


def check_binaries(binary_dir=None) -> int:
    failed = False
    # 随包 libc 会经 LD_LIBRARY_PATH 作用于插件启动的所有子进程，与宿主 ld.so 不匹配即崩
    if binary_dir is not None and any(Path(binary_dir, 'lib').glob('libc.so*')):
        failed = True
        print(f'[deps] FAIL: bundled libc found in {Path(binary_dir, "lib")}', file=sys.stderr)
    for binary in REQUIRED_BINARIES:
        if binary_dir is not None:
            path = Path(binary_dir) / (binary + ('.exe' if sys.platform == 'win32' else ''))
            executable = str(path.resolve()) if path.is_file() else None
        else:
            executable = shutil.which(binary)
        try:
            if executable is None:
                raise FileNotFoundError(f'{binary} not found in {binary_dir or "PATH"}')
            out = subprocess.run([executable, '-version'], capture_output=True, text=True, timeout=15)
            if out.returncode != 0:
                raise RuntimeError(f'{binary} exited {out.returncode}: {out.stderr}')
            if binary_dir is not None and is_dynamic_elf(executable):
                raise RuntimeError(f'{binary} is dynamically linked; bundle a static build: {executable}')
            print(f'[deps] {binary} executable: {executable}')
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            failed = True
            print(f'[deps] FAIL: {exc}', file=sys.stderr)
    return int(failed)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--python", default=sys.executable,
        help="target interpreter to inspect (default: current)",
    )
    parser.add_argument(
        '--binary-dir', help='directory containing the ffmpeg/ffprobe binaries bundled by the spec',
    )
    args = parser.parse_args()
    rc = check_interpreter(args.python)
    rc += check_binaries(args.binary_dir)
    if rc:
        print(
            "[deps] install missing packages into the BUILD interpreter "
            "before running PyInstaller, e.g.:\n"
            "  <python> -m pip install urllib3 charset_normalizer idna "
            "certifi aiohttp srt tabulate httpx httpcore h11 anyio sniffio "
            "jiter pydantic pydantic-core annotated-types docstring-parser",
            file=sys.stderr,
        )
    return 1 if rc else 0


if __name__ == "__main__":
    sys.exit(main())
