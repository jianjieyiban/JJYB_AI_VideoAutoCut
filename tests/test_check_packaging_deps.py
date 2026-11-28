import ast
import contextlib
import json
import importlib.util
import io
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('packaging_deps', ROOT / 'scripts/check_packaging_deps.py')
deps = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deps)


class PackagingDepsTests(unittest.TestCase):
    def setUp(self):
        output = contextlib.ExitStack()
        self.addCleanup(output.close)
        output.enter_context(contextlib.redirect_stdout(io.StringIO()))
        output.enter_context(contextlib.redirect_stderr(io.StringIO()))

    def check_fake_module(self, name, source):
        # 只验证模块导入检查；pip check 取决于运行测试的解释器环境，这里隔离掉
        real_run = subprocess.run

        def run(command, **kwargs):
            if command[1:] == ['-m', 'pip', 'check']:
                return subprocess.CompletedProcess(command, 0, '', '')
            return real_run(command, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            Path(directory, name + '.py').write_text(source, encoding='utf-8')
            with patch.dict(os.environ, {'PYTHONPATH': directory}), patch.object(deps, 'REQUIRED', [name]), \
                    patch.object(deps.subprocess, 'run', side_effect=run):
                return deps.check_interpreter(sys.executable)

    @unittest.skipUnless((ROOT / 'executas/jjyb-ai-smartcut/jjyb_plugin.py').is_file(), 'requires local Executa plugin')
    def test_tool_manifest_and_release_versions_match(self):
        tool = ROOT / 'executas/jjyb-ai-smartcut'
        tree = ast.parse((tool / 'jjyb_plugin.py').read_text(encoding='utf-8'))
        manifest = next(
            ast.literal_eval(node.value) for node in tree.body
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == 'MANIFEST'
                for target in node.targets
            )
        )
        self.assertEqual(manifest, json.loads((tool / 'manifest.json').read_text(encoding='utf-8')))
        executa = json.loads((tool / 'executa.json').read_text(encoding='utf-8'))
        host = json.loads((ROOT / 'manifest.json').read_text(encoding='utf-8'))
        required = next(item for item in host['required_executas'] if item['tool_id'] == executa['tool_id'])
        self.assertEqual(manifest['version'], executa['version'])
        self.assertEqual(manifest['version'], required['min_version'])
        self.assertIn(executa['tool_id'], host['ui']['host_api']['tools'])
        self.assertEqual(manifest['host_capabilities'], ['llm.sample', 'llm.complete'])
        self.assertEqual(host['host_capabilities'], manifest['host_capabilities'])

    def test_rejects_module_that_exists_but_cannot_import(self):
        self.assertEqual(self.check_fake_module('broken_runtime', "raise OSError('missing native library')"), 1)

    def test_rejects_moviepy_without_v2_api(self):
        self.assertEqual(self.check_fake_module('moviepy', "__version__ = '1.0.3'"), 1)

    def test_rejects_edge_tts_older_than_required(self):
        # 7.2.8 的 Sec-MS-GEC v1 握手已被服务端拒绝（403），配音必然失败
        self.assertEqual(self.check_fake_module('edge_tts', "__version__ = '7.2.8'"), 1)

    def test_accepts_edge_tts_at_required_version(self):
        self.assertEqual(self.check_fake_module('edge_tts', "__version__ = '7.3.1'"), 0)

    def test_runs_pip_check_in_target_interpreter(self):
        def run(command, **kwargs):
            if command[1:] == ['-m', 'pip', 'check']:
                return subprocess.CompletedProcess(command, 1, 'broken dependency', '')
            return subprocess.CompletedProcess(command, 0, 'DEPS_OK\n', '')
        with patch.object(deps.subprocess, 'run', side_effect=run) as runner:
            self.assertEqual(deps.check_interpreter('target-python'), 1)
        self.assertIn(['target-python', '-m', 'pip', 'check'], [call.args[0] for call in runner.call_args_list])

    def test_rejects_nonzero_child_even_with_success_marker(self):
        with patch.object(deps.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, 'DEPS_OK\n', '')):
            self.assertEqual(deps.check_interpreter('target-python'), 1)

    def test_rejects_missing_binaries(self):
        with patch('shutil.which', return_value=None):
            self.assertEqual(deps.check_binaries(), 1)

    def test_explicit_binary_directory_executes_both_versions(self):
        with tempfile.TemporaryDirectory() as directory:
            for binary in deps.REQUIRED_BINARIES:
                Path(directory, binary + ('.exe' if os.name == 'nt' else '')).touch()
            with patch.object(deps.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'version', '')) as runner:
                self.assertEqual(deps.check_binaries(directory), 0)
            self.assertEqual(runner.call_count, 2)
            for call in runner.call_args_list:
                self.assertEqual(call.args[0][1:], ['-version'])

    def test_rejects_binary_execution_failure(self):
        with patch('shutil.which', return_value='/tools/ffmpeg'), patch.object(deps.subprocess, 'run', side_effect=OSError('cannot execute')):
            self.assertEqual(deps.check_binaries(), 1)

    def check_elf_binaries(self, segment_type, bundled_libc=False):
        # 最小 ELF64 小端文件：文件头 + 一个 program header（3 = PT_INTERP，1 = PT_LOAD）
        elf = b'\x7fELF\x02\x01\x01' + bytes(9) + struct.pack(
            '<HHIQQQIHHHHHH', 2, 62, 1, 0, 64, 0, 0, 64, 56, 1, 0, 0, 0,
        ) + struct.pack('<II', segment_type, 0) + bytes(48)
        with tempfile.TemporaryDirectory() as directory:
            for binary in deps.REQUIRED_BINARIES:
                Path(directory, binary + ('.exe' if sys.platform == 'win32' else '')).write_bytes(elf)
            if bundled_libc:
                Path(directory, 'lib').mkdir()
                Path(directory, 'lib', 'libc.so.6').touch()
            with patch.object(deps.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'version', '')):
                return deps.check_binaries(directory)

    def test_rejects_dynamically_linked_bundled_binary(self):
        # 动态版 ffmpeg 依赖构建机 glibc，换宿主即崩；随包必须是静态版
        self.assertEqual(self.check_elf_binaries(3), 1)

    def test_accepts_statically_linked_bundled_binary(self):
        self.assertEqual(self.check_elf_binaries(1), 0)

    def test_rejects_bundled_libc_next_to_binaries(self):
        # 随包 libc 会经 LD_LIBRARY_PATH 污染插件启动的所有子进程
        self.assertEqual(self.check_elf_binaries(1, bundled_libc=True), 1)

    @unittest.skipUnless((ROOT / 'scripts/wsl_linux_build.sh').is_file(), 'requires local WSL build script')
    def test_linux_build_bundles_only_static_ffmpeg_binaries(self):
        script = (ROOT / 'scripts/wsl_linux_build.sh').read_text(encoding='utf-8')
        self.assertNotIn('cp -r "$HOME/jjyb/ffmpeg"', script)
        self.assertIn('ffmpeg-static', script)

    @unittest.skipUnless((ROOT / 'scripts/wsl_linux_build.sh').is_file(), 'requires local WSL build script')
    @unittest.skipIf(os.name == 'nt', 'requires executable POSIX fixture')
    def test_linux_describe_smoke_rejects_invalid_protocol(self):
        script = (ROOT / 'scripts/wsl_linux_build.sh').read_text(encoding='utf-8')
        self.assertIn("<<'PY_SMOKE'", script)
        code = script.split("<<'PY_SMOKE'\n", 1)[1].split('\nPY_SMOKE', 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory, 'plugin')
            for payload, expected in [
                ('', 1), ('not json', 1),
                ('{"jsonrpc":"2.0","id":1,"error":{}}', 1),
                ('{"jsonrpc":"2.0","id":2,"result":{"name":"plugin","tools":[]}}', 1),
                ('{"jsonrpc":"2.0","id":1,"result":{"name":"plugin","tools":[]}}', 0),
            ]:
                executable.write_text("#!/bin/sh\ncat >/dev/null\nprintf '%s\\n' '" + payload + "'\n", encoding='utf-8')
                executable.chmod(0o755)
                result = subprocess.run([sys.executable, '-c', code, str(executable)], capture_output=True)
                self.assertEqual(result.returncode == 0, expected == 0, result.stderr)

    @unittest.skipUnless((ROOT / 'scripts/wsl_linux_build.sh').is_file(), 'requires local WSL build script')
    def test_linux_build_does_not_claim_release_success(self):
        script = (ROOT / 'scripts/wsl_linux_build.sh').read_text(encoding='utf-8')
        self.assertNotIn('echo LINUX_BUILD_OK', script)
        self.assertIn('"method": "describe"', script)
        self.assertIn('LINUX_BUILD_ONLY_OK', script)
        self.assertIn('glibc', script)


if __name__ == '__main__':
    unittest.main()
