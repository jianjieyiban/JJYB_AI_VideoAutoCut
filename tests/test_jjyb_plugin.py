import importlib.util
import json
import queue
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


import pytest


PLUGIN_PATH = Path(__file__).resolve().parents[1] / 'executas' / 'jjyb-ai-smartcut' / 'jjyb_plugin.py'
if not PLUGIN_PATH.is_file():
    pytest.skip('optional local Executa plugin is not in the public checkout', allow_module_level=True)
spec = importlib.util.spec_from_file_location('jjyb_plugin', PLUGIN_PATH)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


class PluginTests(unittest.TestCase):
    def test_narration_language_selects_matching_default_voice(self):
        import asyncio
        for language, expected in [('en', 'en-US-JennyNeural'), ('zh', 'zh-CN-XiaoxiaoNeural'),
                                   ('ja', 'ja-JP-NanamiNeural')]:
            engine = AsyncMock(return_value='out.mp4')
            with patch.object(plugin, '_resolve_source_video', return_value='input.mp4'), \
                    patch.object(plugin, '_load_engine', return_value=engine):
                asyncio.run(plugin._auto_clip('input.mp4', {'narration_language': language}))
            self.assertEqual(engine.call_args.kwargs['config']['tts_voice'], expected)


    def test_auto_clip_reports_vision_degradation_per_invocation(self):
        import asyncio
        from backend.engine import anna_host_llm as host

        async def engine(**kwargs):
            host.sample_vision('missing-frame.jpg', 'describe')
            return 'out.mp4'

        with patch.object(plugin, '_resolve_source_video', return_value='input.mp4'), \
                patch.object(plugin, '_load_engine', return_value=engine):
            result = asyncio.run(plugin._auto_clip('input.mp4'))
        self.assertEqual(result['vision_fallback_count'], 1)
        self.assertIn('vision analyses failed', result['warnings'][0])
        self.assertTrue(all(self._is_ascii_text(w) for w in result['warnings']))
        with patch.object(plugin, '_resolve_source_video', return_value='input.mp4'), \
                patch.object(plugin, '_load_engine', return_value=AsyncMock(return_value='ok.mp4')):
            clean = asyncio.run(plugin._auto_clip('input.mp4'))
        self.assertEqual(clean['vision_fallback_count'], 0)
        self.assertEqual(clean['warnings'], [])

    def test_main_routes_sampling_and_health_while_both_workers_wait(self):
        for reject_one in (False, True):
            with self.subTest(reject_one=reject_one):
                incoming = queue.Queue()
                outgoing = queue.Queue()
                pool = ThreadPoolExecutor(max_workers=2)
                decode = json.loads

                class ProtocolOutput:
                    def write(self, text):
                        outgoing.put(decode(text))

                    def flush(self):
                        pass

                def send(message):
                    incoming.put(json.dumps(message) + '\n')

                async def sample(label):
                    return plugin._request_sampling(
                        [{'role': 'user', 'content': {'type': 'text', 'text': label}}],
                        20,
                    )

                with patch.object(plugin.sys, 'stdin', iter(incoming.get, None)), \
                        patch.object(plugin, '_PROTOCOL_OUT', ProtocolOutput()), \
                        patch.dict(plugin.TOOL_FUNCS, {'sample': sample}), \
                        patch.object(plugin, 'SAMPLING_TIMEOUT_S', 10), \
                        patch.object(plugin, 'ThreadPoolExecutor', return_value=pool), \
                        patch.object(plugin.json, 'loads', wraps=json.loads) as loads:
                    reader = threading.Thread(target=plugin.main)
                    reader.start()
                    try:
                        for label in ('first', 'second'):
                            send({'jsonrpc': '2.0', 'id': label, 'method': 'invoke',
                                  'params': {'tool': 'sample', 'arguments': {'label': label}}})
                        requests = [outgoing.get(timeout=2) for _ in range(2)]
                        self.assertTrue(all(request['method'] == 'sampling/createMessage'
                                            for request in requests))
                        send({'jsonrpc': '2.0', 'id': 'busy-health', 'method': 'health'})
                        rejected_label = None
                        for index, request in enumerate(reversed(requests)):
                            label = request['params']['messages'][0]['content']['text']
                            response = {'jsonrpc': '2.0', 'id': request['id']}
                            if reject_one and index == 0:
                                rejected_label = label
                                response['error'] = {'code': -1, 'message': 'sampling denied'}
                            else:
                                response['result'] = {'content': {'type': 'text', 'text': label}}
                            send(response)
                        try:
                            health = outgoing.get(timeout=2)
                        except queue.Empty:
                            self.fail('双 invoke 等待 sampling，响应与 health 均在线程池中饥饿')
                        self.assertEqual(health['id'], 'busy-health')
                        self.assertEqual(health['result']['status'], 'healthy')
                        responses = {response['id']: response for response in
                                     (outgoing.get(timeout=2) for _ in range(2))}
                        for label in ('first', 'second'):
                            if label == rejected_label:
                                self.assertIn('sampling denied', responses[label]['error']['message'])
                            else:
                                self.assertEqual(responses[label]['result']['data'],
                                                 {'content': {'type': 'text', 'text': label}})
                        send({'jsonrpc': '2.0', 'id': 'after-health', 'method': 'health'})
                        self.assertEqual(outgoing.get(timeout=2)['id'], 'after-health')
                        # Only incoming frames should be parsed by the dispatcher.
                        self.assertEqual(loads.call_count, 6)
                        self.assertEqual(plugin._pending_sampling, {})
                    finally:
                        incoming.put(None)
                        reader.join(timeout=2)
                        with plugin._pending_lock:
                            pending = list(plugin._pending_sampling.values())
                        for waiting in pending:
                            waiting.put({'error': {'message': 'test cleanup'}})
                        pool.shutdown(wait=True, cancel_futures=True)
                    self.assertFalse(reader.is_alive())

    def test_handle_message_keeps_single_argument_dispatch_compatible(self):
        async def echo(value):
            return value

        with patch.object(plugin, '_write_frame') as write, \
                patch.dict(plugin.TOOL_FUNCS, {'echo': echo}):
            plugin._handle_message('\ufeff' + json.dumps({
                'id': 1, 'method': 'invoke',
                'params': {'tool': 'echo', 'arguments': {'value': 'ok'}},
            }))
            self.assertEqual(write.call_args.args[0]['result']['data'], 'ok')
            plugin._handle_message('{invalid')
            self.assertEqual(write.call_args.args[0]['error']['code'], -32700)
            for method in ('initialize', 'describe', 'health', 'shutdown'):
                plugin._handle_message(json.dumps({'id': method, 'method': method}))
                self.assertEqual(write.call_args.args[0]['id'], method)
                self.assertIn('result', write.call_args.args[0])

    def test_agent_complete_frame_is_routed_back_to_the_caller(self):
        messages = [{'role': 'user', 'content': [
            {'type': 'image', 'data': 'aW1n', 'mimeType': 'image/jpeg'},
            {'type': 'text', 'text': 'describe'},
        ]}]
        frames = []
        reply = {'result': {'role': 'assistant', 'content': {'type': 'text', 'text': 'seen'}}}

        def host(frame):
            frames.append(frame)
            plugin._handle_message({'jsonrpc': '2.0', 'id': frame['id'], **reply})

        with patch.object(plugin, '_write_frame', side_effect=host):
            result = plugin._request_agent_complete(messages, 256)
            self.assertEqual(result['content']['text'], 'seen')
            self.assertEqual(frames[0]['method'], 'agent/complete')
            self.assertEqual(frames[0]['params'], {'messages': messages, 'max_tokens': 256})
            reply = {'error': {'code': -32000, 'message': 'agent denied'}}
            with self.assertRaisesRegex(RuntimeError, 'agent denied'):
                plugin._request_agent_complete(messages, 256)
        self.assertEqual(plugin._pending_sampling, {})

    def test_initialize_declares_agent_and_tracks_host_capability(self):
        self.addCleanup(setattr, plugin, '_host_supports_agent', False)
        self.addCleanup(setattr, plugin, '_host_supports_upload', False)
        for capabilities, expected_agent, expected_upload in (
            ({'sampling': {}, 'agent': {}, 'upload': {}}, True, True),
            ({'sampling': {}, 'agent': {}}, True, False),
            ({'sampling': {}}, False, False),
            (None, False, False),
        ):
            params = {'protocolVersion': '2.0'}
            if capabilities is not None:
                params['capabilities'] = capabilities
            response = plugin._handle_initialize(1, params)
            self.assertEqual(response['result']['capabilities'], {'sampling': {}, 'agent': {}})
            self.assertIs(plugin._host_supports_agent, expected_agent)
            self.assertIs(plugin._host_supports_upload, expected_upload)

    def test_video_path_http_url_is_downloaded_to_executor_temp(self):
        import asyncio

        class FakeResponse:
            def raise_for_status(self):
                pass

            def iter_content(self, chunk_size):
                return iter([b'video-bytes-1', b'video-bytes-2'])

        engine = AsyncMock(return_value='output.mp4')
        fake_requests = self._fake_requests_module()

        class BytesResponse:
            def raise_for_status(self):
                pass

            def iter_content(self, chunk_size):
                return iter([b'video-bytes-1', b'video-bytes-2'])

        fake_requests.get = lambda *args, **kwargs: BytesResponse()
        with patch.object(plugin, '_load_engine', return_value=engine), \
                patch.dict(plugin.sys.modules, {'requests': fake_requests}):
            resolved = plugin._resolve_source_video('https://cdn.example.com/videos/clip.mp4', {})
        self.assertTrue(Path(resolved).is_file())
        self.assertEqual(Path(resolved).read_bytes(), b'video-bytes-1video-bytes-2')
        self.assertIn('clip.mp4', Path(resolved).name)
        Path(resolved).unlink(missing_ok=True)

    def test_video_path_data_uri_is_decoded_to_executor_temp(self):
        import base64

        payload = base64.b64encode(b'data-uri-video-bytes').decode('ascii')
        resolved = plugin._resolve_source_video(f'data:video/mp4;base64,{payload}', {})
        self.assertTrue(Path(resolved).is_file())
        self.assertEqual(Path(resolved).read_bytes(), b'data-uri-video-bytes')
        Path(resolved).unlink(missing_ok=True)

    def test_unresolvable_local_path_fails_with_english_upload_guidance(self):
        missing = r'Z:\synthetic-test-fixture\missing.mp4'
        with self.assertRaises(FileNotFoundError) as raised:
            plugin._resolve_source_video(missing, {})
        message = str(raised.exception)
        self.assertIn(missing, message)
        self.assertIn('upload', message.lower())
        self.assertIn('https://', message)
        self.assertTrue(all(ord(char) < 128 for char in message),
                        'reviewer-facing input errors must be ASCII English')

    def test_existing_local_path_is_used_as_is(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'local.mp4'
            source.write_bytes(b'local-bytes')
            self.assertEqual(plugin._resolve_source_video(str(source), {}), str(source))

    def test_output_video_uploaded_inline_when_host_supports_upload(self):
        self.addCleanup(setattr, plugin, '_host_supports_upload', False)
        plugin._host_supports_upload = True
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'done.mp4'
            output.write_bytes(b'output-video-bytes')
            frames = []
            upload_result = {'download_url': 'https://anna.example/dl/done.mp4',
                             'expires_at': '2026-12-01T00:00:00Z'}

            def host(method, params):
                frames.append((method, params))
                return upload_result

            with patch.object(plugin, '_request_host', side_effect=host):
                upload = plugin._upload_output_video(str(output))
            self.assertEqual(upload['download_url'], upload_result['download_url'])
            self.assertEqual(frames[0][0], 'host/uploadFile')
            self.assertEqual(frames[0][1]['mode'], 'inline')
            self.assertEqual(frames[0][1]['filename'], 'done.mp4')
            import base64
            self.assertEqual(base64.b64decode(frames[0][1]['content_b64']), b'output-video-bytes')

    def test_large_output_video_uploads_via_negotiate_put_confirm(self):
        import io

        self.addCleanup(setattr, plugin, '_host_supports_upload', False)
        plugin._host_supports_upload = True
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'big.mp4'
            output.write_bytes(b'x' * (plugin.INLINE_UPLOAD_LIMIT_BYTES + 1))
            frames = []
            puts = []

            class FakePutResponse:
                status_code = 200
                text = ''

            def host(method, params):
                frames.append(params)
                if params['mode'] == 'negotiate':
                    return {'put_url': 'https://upload.example/presigned',
                            'headers': {'content-type': 'video/mp4'},
                            'r2_key': 'mock/key/big.mp4'}
                return {'download_url': 'https://anna.example/dl/big.mp4'}

            fake_requests = self._fake_requests_module()
            fake_requests.put = lambda url, data=None, headers=None, timeout=None: (
                puts.append((url, data.read(), headers)) or FakePutResponse())

            with patch.object(plugin, '_request_host', side_effect=host), \
                    patch.dict(plugin.sys.modules, {'requests': fake_requests}):
                upload = plugin._upload_output_video(str(output))

            self.assertEqual(upload['download_url'], 'https://anna.example/dl/big.mp4')
            self.assertEqual([f['mode'] for f in frames], ['negotiate', 'confirm'])
            self.assertEqual(frames[1]['r2_key'], 'mock/key/big.mp4')
            self.assertEqual(puts[0][0], 'https://upload.example/presigned')
            self.assertEqual(puts[0][1], b'x' * (plugin.INLINE_UPLOAD_LIMIT_BYTES + 1))
            self.assertEqual(puts[0][2], {'content-type': 'video/mp4'})

    def test_output_upload_failure_degrades_to_warning_and_keeps_local_path(self):
        import asyncio

        self.addCleanup(setattr, plugin, '_host_supports_upload', False)
        plugin._host_supports_upload = True
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'done.mp4'
            output.write_bytes(b'output-video-bytes')
            with patch.object(plugin, '_request_host',
                              side_effect=RuntimeError('host upload not configured')), \
                    patch.object(plugin, '_load_engine', return_value=AsyncMock(return_value=str(output))):
                result = asyncio.run(plugin._auto_clip(str(output)))
        self.assertEqual(result['output_video'], str(output))
        self.assertFalse(any('output_video_url' == key for key in result))
        self.assertTrue(any('could not be uploaded' in w for w in result['warnings']))
        # 模板文本必须是英文；嵌入的本地路径属用户数据，可含非 ASCII（如中文用户名）
        for warning in result['warnings']:
            if 'could not be uploaded' in warning:
                self.assertTrue(all(ord(c) < 128 for c in warning.split(str(output))[0]))

    def test_output_upload_success_returns_download_url(self):
        import asyncio

        self.addCleanup(setattr, plugin, '_host_supports_upload', False)
        plugin._host_supports_upload = True
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'done.mp4'
            output.write_bytes(b'output-video-bytes')
            with patch.object(plugin, '_request_host',
                              return_value={'download_url': 'https://anna.example/dl/done.mp4',
                                            'expires_at': '2026-12-01T00:00:00Z'}), \
                    patch.object(plugin, '_load_engine', return_value=AsyncMock(return_value=str(output))):
                result = asyncio.run(plugin._auto_clip(str(output)))
        self.assertEqual(result['output_video_url'], 'https://anna.example/dl/done.mp4')
        self.assertEqual(result['download_expires_at'], '2026-12-01T00:00:00Z')
        self.assertEqual(result['warnings'], [])

    def test_no_upload_capability_keeps_local_path_without_warning(self):
        import asyncio

        plugin._host_supports_upload = False
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'done.mp4'
            output.write_bytes(b'output-video-bytes')
            with patch.object(plugin, '_request_host',
                              side_effect=AssertionError('upload must not be attempted')), \
                    patch.object(plugin, '_load_engine', return_value=AsyncMock(return_value=str(output))):
                result = asyncio.run(plugin._auto_clip(str(output)))
        self.assertEqual(result['output_video'], str(output))
        self.assertEqual(result['warnings'], [])

    @staticmethod
    def _fake_requests_module():
        import types

        module = types.ModuleType('requests')

        class RequestException(Exception):
            pass

        class FakeResponse:
            status_code = 200
            text = ''

            def raise_for_status(self):
                pass

            def iter_content(self, chunk_size):
                return iter([b''])

        module.RequestException = RequestException
        module.get = lambda *args, **kwargs: FakeResponse()
        module.put = lambda *args, **kwargs: FakeResponse()
        return module

    def test_vision_provider_is_registered_only_when_host_advertises_agent(self):
        from backend.engine import anna_host_llm as host

        self.addCleanup(setattr, plugin, '_host_supports_agent', False)
        self.addCleanup(host.unregister_sampling_provider)
        self.addCleanup(host.unregister_vision_provider)
        for capabilities, expected in (
            ({'sampling': {}, 'agent': {}}, plugin._request_agent_complete),
            ({'sampling': {}}, None),
        ):
            plugin._handle_initialize(1, {'capabilities': capabilities})
            plugin._register_host_llm()
            self.assertIs(host._sampling_fn, plugin._request_sampling)
            self.assertIs(host._vision_fn, expected)

    def test_invoke_without_video_path_uses_demo(self):
        engine = AsyncMock(return_value='output.mp4')
        with patch.object(plugin, '_ensure_demo_clip', return_value='demo.mp4'), \
                patch.object(plugin, '_load_engine', return_value=engine):
            response = plugin._handle_invoke(1, {'tool': 'auto_clip', 'arguments': {}})

        self.assertEqual(response['result']['data'], {
            'output_video': 'output.mp4', 'video_path': 'demo.mp4',
            'vision_fallback_count': 0, 'warnings': [],
        })
        engine.assert_awaited_once_with(
            video_path='demo.mp4',
            config={'narration_language': 'en', 'tts_voice': 'en-US-JennyNeural'},
        )

    def test_auto_clip_honors_user_language_override(self):
        engine = AsyncMock(return_value='output.mp4')
        with patch.object(plugin, '_resolve_source_video', return_value='demo.mp4'), \
                patch.object(plugin, '_load_engine', return_value=engine):
            plugin._handle_invoke(1, {'tool': 'auto_clip', 'arguments': {
                'video_path': 'demo.mp4',
                'config': {'narration_language': 'zh', 'tts_voice': 'zh-CN-XiaoxiaoNeural'},
            }})
        engine.assert_awaited_once_with(
            video_path='demo.mp4',
            config={'narration_language': 'zh', 'tts_voice': 'zh-CN-XiaoxiaoNeural'},
        )

    @staticmethod
    def _is_ascii_text(text):
        return all(ord(char) < 128 for char in text)

    def test_demo_ffmpeg_does_not_inherit_protocol_stdin(self):
        with tempfile.TemporaryDirectory() as directory:
            demo = Path(directory) / 'jjyb_demo_clip_v2.mp4'

            def succeed(*args, **kwargs):
                Path(args[0][-1]).write_bytes(b'x' * 100_001)
                return subprocess.CompletedProcess(args[0], 0, stderr='')

            with patch.object(plugin.subprocess, 'run', side_effect=succeed) as run:
                plugin._ensure_demo_clip({'temp_dir': directory})
            self.assertIn('-nostdin', run.call_args.args[0])
            self.assertEqual(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
            self.assertEqual(run.call_args.kwargs['timeout'], 180)
            self.assertIn('testsrc2=size=1280x720:rate=30:duration=16',
                          run.call_args.args[0])

    def test_ffmpeg_exception_partial_output_is_not_reused(self):
        for error in (subprocess.TimeoutExpired('ffmpeg', 180), OSError('launch failed')):
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as directory:
                demo = Path(directory) / 'jjyb_demo_clip_v2.mp4'

                def fail_with_partial_output(*args, **kwargs):
                    Path(args[0][-1]).write_bytes(b'x' * 100_001)
                    raise error

                with patch.object(plugin.subprocess, 'run', side_effect=fail_with_partial_output) as run:
                    for _ in range(2):
                        with self.assertRaises(type(error)) as raised:
                            plugin._ensure_demo_clip({'temp_dir': directory})
                        self.assertIs(raised.exception, error)
                        self.assertEqual(list(Path(directory).iterdir()), [])
                    self.assertEqual(run.call_count, 2)

    def test_failed_ffmpeg_large_partial_output_is_not_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            demo = Path(directory) / 'jjyb_demo_clip_v2.mp4'

            def fail_with_partial_output(*args, **kwargs):
                Path(args[0][-1]).write_bytes(b'x' * 100_001)
                return subprocess.CompletedProcess(args[0], 1, stderr='encoding failed')

            with patch.object(plugin.subprocess, 'run', side_effect=fail_with_partial_output) as run:
                for _ in range(2):
                    with self.assertRaisesRegex(RuntimeError, 'encoding failed'):
                        plugin._ensure_demo_clip({'temp_dir': directory})
                self.assertEqual(run.call_count, 2)

    def test_successful_ffmpeg_output_is_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            demo = Path(directory) / 'jjyb_demo_clip_v2.mp4'

            def succeed(*args, **kwargs):
                Path(args[0][-1]).write_bytes(b'x' * 100_001)
                return subprocess.CompletedProcess(args[0], 0, stderr='')

            with patch.object(plugin.subprocess, 'run', side_effect=succeed) as run:
                self.assertEqual(plugin._ensure_demo_clip({'temp_dir': directory}), str(demo))
                self.assertEqual(plugin._ensure_demo_clip({'temp_dir': directory}), str(demo))
                run.assert_called_once()

    def test_truncated_legacy_demo_clip_is_not_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            legacy = Path(directory) / 'jjyb_demo_clip.mp4'
            legacy.write_bytes(b'x' * 100_001)

            def succeed(*args, **kwargs):
                Path(args[0][-1]).write_bytes(b'x' * 100_001)
                return subprocess.CompletedProcess(args[0], 0, stderr='')

            with patch.object(plugin.subprocess, 'run', side_effect=succeed) as run:
                result = plugin._ensure_demo_clip({'temp_dir': directory})
            run.assert_called_once()
            self.assertNotEqual(result, str(legacy))
            self.assertEqual(Path(result).read_bytes(), b'x' * 100_001)


if __name__ == '__main__':
    unittest.main()
