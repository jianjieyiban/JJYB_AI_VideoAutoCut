#!/usr/bin/env python3
"""冻结二进制文件 stdin 冒烟：仅校验协议响应与新生成的非空输出文件。

文件 stdin 无法回答 sampling/createMessage 等反向 RPC；不模拟宿主 sampling，
也不代表宿主端到端或媒体可解码性验证。不读取个人配置或密钥。
用法：python scripts/smoke_invoke.py EXE VIDEO [TIMEOUT_SECONDS]
"""
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def validate_responses(responses: dict, frames: list) -> None:
    expected = {frame['id']: frame['method'] for frame in frames}
    if set(responses) != set(expected):
        raise RuntimeError('missing or unexpected response ID')
    for req_id, method in expected.items():
        frame = responses[req_id]
        if (frame.get('jsonrpc') != '2.0' or 'method' in frame
                or type(frame.get('id')) is not type(req_id) or frame['id'] != req_id):
            raise RuntimeError(f'invalid {method} response')
        if 'error' in frame or not isinstance(frame.get('result'), dict):
            raise RuntimeError(f'{method} returned error or invalid result')
        if method == 'invoke' and frame['result'].get('success') is not True:
            raise RuntimeError('invoke did not report success')


def run_frames(exe: Path, frames: list, timeout: int, tag: str) -> dict:
    t0 = time.monotonic()
    # Requests and child logs are temporary and never echoed (they may contain secrets).
    with tempfile.TemporaryDirectory(prefix='jjyb-smoke-') as directory:
        root = Path(directory)
        fin, fout, ferr = root / 'in.jsonl', root / 'out.jsonl', root / 'err.log'
        fin.write_text(''.join(json.dumps(f, ensure_ascii=False) + '\n' for f in frames), encoding='utf-8')
        with fin.open('rb') as fi, fout.open('wb') as fo, ferr.open('wb') as fe:
            try:
                rc = subprocess.run([str(exe)], stdin=fi, stdout=fo, stderr=fe,
                                    timeout=timeout, cwd=str(exe.parent)).returncode
            except subprocess.TimeoutExpired:
                raise RuntimeError(f'[{tag}] timeout after {timeout}s; file stdin cannot answer reverse RPC') from None
        print(f'[{tag}] elapsed={time.monotonic()-t0:.1f}s rc={rc}')
        if rc != 0:
            raise RuntimeError(f'[{tag}] process exited with code {rc}')
        responses = {}
        for line in fout.read_text(encoding='utf-8', errors='replace').splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                frame = json.loads(line)
            except json.JSONDecodeError:
                raise RuntimeError('invalid JSON on protocol stdout') from None
            if not isinstance(frame, dict):
                raise RuntimeError('invalid protocol frame')
            if 'method' in frame:
                if 'id' in frame:
                    raise RuntimeError('file stdin cannot answer reverse RPC (including sampling/createMessage)')
                continue
            req_id = frame.get('id')
            if type(req_id) not in (int, str) or req_id in responses:
                raise RuntimeError('invalid or duplicate response ID')
            responses[req_id] = frame
        validate_responses(responses, frames)
        return responses


def main() -> int:
    if len(sys.argv) not in (3, 4):
        print('Usage: smoke_invoke.py EXE VIDEO [TIMEOUT_SECONDS]')
        return 1
    print('FILE_STDIN_SMOKE: no reverse RPC/sampling support; NOT host end-to-end validation')
    try:
        exe = Path(sys.argv[1]).resolve()
        video = Path(sys.argv[2]).resolve()
        timeout = int(sys.argv[3]) if len(sys.argv) == 4 else 900
        if not exe.is_file() or not video.is_file() or timeout <= 0:
            raise RuntimeError('require existing EXE and input VIDEO, and positive timeout')
        frames = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
             'params': {'protocolVersion': '2.0'}},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'invoke',
             'params': {'tool': 'auto_clip', 'arguments': {'video_path': str(video), 'config': {}}}},
        ]
        started_ns = time.time_ns()
        responses = run_frames(exe, frames, timeout, 'invoke')
        validate_responses(responses, frames)
        data = responses[2]['result'].get('data')
        outp = data.get('output_video') if isinstance(data, dict) else None
        if not isinstance(outp, str) or not outp.strip():
            raise RuntimeError('invoke did not return output_video')
        output = Path(outp)
        if not output.is_absolute():
            output = exe.parent / output
        output = output.resolve()
        if not output.is_file() or output.samefile(video):
            raise RuntimeError('output_video must exist and differ from input')
        stat = output.stat()
        if stat.st_size <= 0 or stat.st_mtime_ns < started_ns:
            raise RuntimeError('output_video must be nonempty and freshly written during this invocation')
        print('SMOKE_FILE_PASS (protocol + fresh nonempty output only; media not probed)')
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f'SMOKE_FAIL: {exc}')
        return 1


if __name__ == '__main__':
    sys.exit(main())
