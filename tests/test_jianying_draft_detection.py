"""Regression tests for Jianying/CapCut draft root detection."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from backend.config.ai_config import AIConfigManager
from backend.utils import jianying_detector


class JianyingDraftDetectionTests(unittest.TestCase):
    def test_confirmed_draft_root_survives_config_manager_reload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_dir = Path(temp_dir) / 'config'
            draft_root = r'C:\Users\Editor\AppData\Local\JianyingPro\User Data\Projects\com.lveditor.draft'
            manager = AIConfigManager(str(config_dir))
            manager.global_config.jianying_draft_path = draft_root
            self.assertTrue(manager.save_config())

            reloaded = AIConfigManager(str(config_dir))
            self.assertEqual(reloaded.global_config.jianying_draft_path, draft_root)

    def test_windows_default_draft_root_is_reported_as_detected_and_writable(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            local_appdata = Path(temp_dir)
            draft_root = (
                local_appdata
                / 'JianyingPro'
                / 'User Data'
                / 'Projects'
                / 'com.lveditor.draft'
            )
            draft_root.mkdir(parents=True)
            environment = {
                'LOCALAPPDATA': str(local_appdata),
                'APPDATA': str(local_appdata / 'Roaming'),
            }
            with patch.dict(os.environ, environment, clear=False), patch.object(jianying_detector.sys, 'platform', 'win32'), patch.object(
                jianying_detector.Path, 'home', return_value=local_appdata.parent
            ), patch('backend.config.ai_config.get_config_manager', side_effect=RuntimeError('no configured path')):
                info = jianying_detector.detect_jianying_draft_info()

        self.assertTrue(info['detected'])
        self.assertTrue(info['writable'])
        self.assertEqual(Path(info['draft_dir']), draft_root)
        self.assertEqual(info['message'], '')

    def test_windows_uses_jianying_custom_draft_root_before_existing_default(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            local_appdata = Path(temp_dir)
            user_data = local_appdata / 'JianyingPro' / 'User Data'
            default_root = user_data / 'Projects' / 'com.lveditor.draft'
            custom_root = local_appdata / '剪映 Drafts'
            default_root.mkdir(parents=True)
            custom_root.mkdir()
            (user_data / 'Config').mkdir()
            qt_path = str(custom_root).replace('\\', '\\\\')
            (user_data / 'Config' / 'globalSetting').write_text(
                f'[General]\ncurrentCustomDraftPath={qt_path}\n', encoding='utf-8'
            )
            with patch.dict(os.environ, {'LOCALAPPDATA': str(local_appdata)}, clear=False), patch.object(
                jianying_detector.sys, 'platform', 'win32'
            ), patch('backend.config.ai_config.get_config_manager', side_effect=RuntimeError('no configured path')):
                self.assertEqual(Path(jianying_detector.detect_jianying_draft_dir()), custom_root)
                self.assertTrue(jianying_detector._is_native_jianying_root(custom_root))
                self.assertFalse(jianying_detector._is_native_jianying_root(local_appdata))

    def test_detected_read_only_root_keeps_path_and_explains_permission_issue(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            local_appdata = Path(temp_dir)
            draft_root = (
                local_appdata
                / 'JianyingPro'
                / 'User Data'
                / 'Projects'
                / 'com.lveditor.draft'
            )
            draft_root.mkdir(parents=True)
            environment = {
                'LOCALAPPDATA': str(local_appdata),
                'APPDATA': str(local_appdata / 'Roaming'),
            }
            with patch.dict(os.environ, environment, clear=False), patch.object(jianying_detector.sys, 'platform', 'win32'), patch.object(
                jianying_detector.Path, 'home', return_value=local_appdata.parent
            ), patch('backend.config.ai_config.get_config_manager', side_effect=RuntimeError('no configured path')), patch.object(
                jianying_detector, '_is_writable_directory', return_value=False
            ):
                info = jianying_detector.detect_jianying_draft_info()
                strict_path = jianying_detector.detect_jianying_draft_dir()

        self.assertTrue(info['detected'])
        self.assertFalse(info['writable'])
        self.assertEqual(Path(info['draft_dir']), draft_root)
        self.assertIn('没有写入权限', info['message'])
        self.assertEqual(strict_path, '')

    def test_version_major_parsing_tolerates_bad_input(self) -> None:
        self.assertEqual(jianying_detector._parse_version_major('6.1.0.1024'), 6)
        self.assertEqual(jianying_detector._parse_version_major(' 5.9.1 '), 5)
        self.assertEqual(jianying_detector._parse_version_major('unknown'), 0)
        self.assertEqual(jianying_detector._parse_version_major(''), 0)
        self.assertEqual(jianying_detector._parse_version_major(None), 0)

    def test_jianying_version_does_not_prove_draft_compatibility(self) -> None:
        exe = Path(r'C:\Apps\JianyingPro.exe')
        with patch.object(jianying_detector, '_find_jianying_client_executables', return_value=[('jianying', exe)]), \
                patch.object(jianying_detector, '_read_exe_file_version', return_value='6.1.0.1024'):
            info = jianying_detector.detect_jianying_client_version()

        self.assertTrue(info['checked'])
        self.assertEqual(info['client'], 'jianying')
        self.assertEqual(info['major'], 6)
        self.assertIsNone(info['draft_encrypted'])
        self.assertEqual(info['compatibility_status'], 'unverified')
        self.assertIn('未验证', info['message'])

    def test_capcut_and_jianying_5_9_remain_plaintext(self) -> None:
        for client, version, exe_name in (
            ('capcut', '13.9.0', r'C:\Apps\CapCut.exe'),
            ('jianying', '5.9.1', r'C:\Apps\JianyingPro.exe'),
        ):
            with self.subTest(client=client, version=version):
                with patch.object(jianying_detector, '_find_jianying_client_executables',
                                  return_value=[(client, Path(exe_name))]), \
                        patch.object(jianying_detector, '_read_exe_file_version', return_value=version):
                    info = jianying_detector.detect_jianying_client_version()

                self.assertTrue(info['checked'])
                self.assertIsNone(info['draft_encrypted'])
                self.assertIn('未验证', info['message'])

    def test_unreadable_version_falls_back_to_apps_folder_name(self) -> None:
        exe = Path(r'C:\Apps\6.2.5\JianyingPro.exe')
        with patch.object(jianying_detector, '_find_jianying_client_executables', return_value=[('jianying', exe)]), \
                patch.object(jianying_detector, '_read_exe_file_version', return_value=''):
            info = jianying_detector.detect_jianying_client_version()

        self.assertTrue(info['checked'])
        self.assertEqual(info['version'], '6.2.5')
        self.assertIsNone(info['draft_encrypted'])

    def test_client_detection_matches_selected_capcut_root(self):
        candidates = [('jianying', Path('JianyingPro.exe')), ('capcut', Path('CapCut.exe'))]
        with patch.object(jianying_detector, '_find_jianying_client_executables', return_value=candidates), patch.object(
            jianying_detector, '_read_exe_file_version', return_value='12.0.0'
        ):
            info = jianying_detector.detect_jianying_client_version('C:/Users/test/CapCut/User Data/Projects/com.lveditor.draft')
        self.assertEqual(info['client'], 'capcut')

    def test_export_reports_client_compatibility_and_encrypted_warning(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            draft_root = root / 'User Data' / 'Projects' / 'com.lveditor.draft'
            draft_root.mkdir(parents=True)
            video = root / 'video.mp4'
            video.touch()
            audio = root / 'voice.mp3'
            audio.touch()
            timeline = [{
                'source_video': str(video), 'source_start': 0, 'source_end': 2,
                'final_duration': 2, 'audio_duration': 2, 'subtitle_text': '你好',
            }]
            media = {'duration': 10.0, 'width': 1920, 'height': 1080, 'has_audio': True}
            encrypted = {
                'checked': True, 'client': 'jianying', 'version': '6.1.0', 'major': 6,
                'draft_encrypted': True, 'message': '检测到剪映客户端 6.1.0：非常规路径',
            }
            with patch.object(jianying_detector, '_probe_media_info', return_value=media), \
                    patch.object(jianying_detector, 'detect_jianying_client_version', return_value=encrypted):
                result = jianying_detector.export_draft_package(
                    str(draft_root), 'compat', timeline,
                    video_path=str(video), audio_paths=[str(audio)],
                )
                self.assertTrue(result['client_version_info']['draft_encrypted'])
                self.assertIsNone(result['draft_openable_in_detected_client'])
                self.assertTrue(any('非常规路径' in warning for warning in result['warnings']))
                self.assertTrue((Path(result['draft_path']) / 'draft_content.json').is_file())
                self.assertTrue((Path(result['draft_path']) / 'subtitles.srt').is_file())

    def test_export_without_client_detection_keeps_result_usable(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            draft_root = root / 'User Data' / 'Projects' / 'com.lveditor.draft'
            draft_root.mkdir(parents=True)
            video = root / 'video.mp4'
            video.touch()
            timeline = [{
                'source_video': str(video), 'source_start': 0, 'source_end': 2,
                'final_duration': 2, 'audio_duration': 2,
            }]
            media = {'duration': 10.0, 'width': 1920, 'height': 1080, 'has_audio': False}
            with patch.object(jianying_detector, '_probe_media_info', return_value=media), \
                    patch.object(jianying_detector, 'detect_jianying_client_version',
                                 side_effect=RuntimeError('detection crashed')):
                result = jianying_detector.export_draft_package(
                    str(draft_root), 'no-client', timeline, video_path=str(video),
                )
                self.assertEqual(result['client_version_info'], {})
                self.assertIsNone(result['draft_openable_in_detected_client'])
                self.assertEqual(result['warnings'], [])


class DraftTimelineRegressionTests(unittest.TestCase):
    def _export(self, root, timeline, audio_paths=None):
        video = root / 'video.mp4'
        video.touch()
        for item in timeline:
            item['source_video'] = str(video)
        media = {'duration': 20.0, 'width': 1920, 'height': 1080, 'has_audio': True}
        with patch.object(jianying_detector, '_probe_media_info', return_value=media), patch.object(
            jianying_detector, 'detect_jianying_client_version', return_value={}
        ):
            return jianying_detector.export_draft_package(
                str(root), 'regression', timeline, video_path=str(video), audio_paths=audio_paths,
            )

    def test_explicit_custom_directory_is_not_silently_replaced(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            result = self._export(root, [{'source_start': 0, 'source_end': 2}])
            self.assertEqual(Path(result['draft_path']).parent, root)

    def test_global_voice_continues_across_segments_and_video_is_muted(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            audio = root / 'voice.wav'
            audio.touch()
            result = self._export(root, [
                {'source_start': 0, 'source_end': 2},
                {'source_start': 2, 'source_end': 4},
            ], [str(audio)])
            video_track = next(t for t in result['tracks'] if t['type'] == 'video')
            voice_track = next(t for t in result['tracks'] if t['type'] == 'audio')
            self.assertEqual([s['volume'] for s in video_track['segments']], [0, 0])
            self.assertEqual([s['source_timerange']['start'] for s in voice_track['segments']], [0, 2000000])

    def test_original_audio_uses_video_track_once_and_zero_volume_is_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            result = self._export(Path(temp), [
                {'source_start': 0, 'source_end': 2, 'original_audio': True, 'original_audio_volume': 0},
            ])
            self.assertEqual([t['type'] for t in result['tracks']], ['video'])
            self.assertEqual(result['tracks'][0]['segments'][0]['volume'], 0)

    def test_remix_replaced_audio_mutes_video_even_without_voice(self):
        with tempfile.TemporaryDirectory() as temp:
            result = self._export(Path(temp), [
                {'source_start': 0, 'source_end': 2, 'source_audio_replaced': True},
            ])
            self.assertEqual(result['tracks'][0]['segments'][0]['volume'], 0)

    def test_remix_without_voice_preserves_source_audio(self):
        with tempfile.TemporaryDirectory() as temp:
            result = self._export(Path(temp), [{'source_start': 0, 'source_end': 2}])
            self.assertEqual(result['tracks'][0]['segments'][0]['volume'], 1)

    def test_shortened_target_trims_source_at_speed(self):
        with tempfile.TemporaryDirectory() as temp:
            result = self._export(Path(temp), [
                {'source_start': 1, 'source_end': 9, 'speed_factor': 2, 'final_duration': 2},
            ])
            segment = result['tracks'][0]['segments'][0]
            self.assertEqual(segment['source_timerange']['duration'], 4000000)
            self.assertEqual(segment['target_timerange']['duration'], 2000000)


class StrictRenderValidationTests(unittest.TestCase):
    def test_nonadjacent_overlap_rejected_but_rounded_touch_and_other_source_allowed(self):
        from backend.engine.puppet_sync_engine import PuppetSyncEngine

        engine = PuppetSyncEngine()
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'same.mp4'
            other = Path(temp) / 'other.mp4'
            first = {'source_start': 0, 'source_end': 1.001, 'sentence_id': 'first'}
            inserted = {'source_start': 0, 'source_end': 2, 'source_video_path': str(other),
                        'original_audio': True}
            adjacent = {'source_start': 1.0, 'source_end': 2, 'source_path': str(source)}
            engine._validate_strict_source_ranges([(source, first), (other, inserted), (source, adjacent)])
            with self.assertRaisesRegex(ValueError, '同源区间重叠.*第 1 段.*第 3 段'):
                engine._validate_strict_source_ranges([(source, first), (other, inserted),
                                                      (source, dict(adjacent, source_start=0.8))])
            with self.assertRaisesRegex(ValueError, '同源区间重叠'):
                engine._validate_strict_source_ranges([(source, first), (source, inserted)])

    def test_motion_sequence_confirms_copy_but_static_or_one_matching_frame_does_not(self):
        import numpy as np
        from backend.engine.puppet_sync_engine import PuppetSyncEngine

        def frame(position):
            image = np.full((32, 48, 3), 45, dtype=np.uint8)
            image[4:22, position:position + 12] = (220, 200, 100)
            return image

        moving = [frame(x) for x in (2, 8, 14, 20, 26)]
        same = [image + 1 for image in moving]
        another = [moving[0], *[frame(x) for x in (26, 20, 14, 8)]]
        static = [moving[0]] * 5
        compare = PuppetSyncEngine._strict_probable_copy
        self.assertTrue(compare(moving, same))
        self.assertFalse(compare(moving, another))
        self.assertFalse(compare(static, static))


class BoundTimelineTests(unittest.TestCase):
    def test_strict_planner_assignments_are_consumed_by_voice_position(self):
        from backend.engine.puppet_sync_engine import PuppetSyncEngine

        voices = [{'id': f'voice-{i}', 'scene_id': f'scene-{i}', 'revision': f'rev-{i}',
                   'duration': 0.2, 'text': f'line {i}'} for i in range(2)]
        shots = [{'id': f'shot-{i}', 'scene_id': f'scene-{i}', 'storyboard_voice_index': i,
                  'storyboard_voice': voices[i], 'start_time': i, 'end_time': i + 0.2, 'duration': 0.2}
                 for i in reversed(range(2))]
        engine = PuppetSyncEngine()
        with patch.object(engine, '_pick_next_shot', side_effect=AssertionError('不得重新选镜')):
            timeline = engine.match_shots_to_voices(shots, voices)
            with self.assertRaises(ValueError):
                engine.match_shots_to_voices(shots[:1], voices)
            with self.assertRaises(ValueError):
                engine.match_shots_to_voices(shots, [dict(voices[0], revision='stale'), voices[1]])
        self.assertEqual([(row['shot_id'], row['scene_id'], row['voice_id'], row['voice_revision'])
                          for row in timeline],
                         [(f'shot-{i}', f'scene-{i}', f'voice-{i}', f'rev-{i}') for i in range(2)])


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), '需要 FFmpeg')
class StrictDraftTimelineTests(unittest.TestCase):
    def test_strict_30fps_mkv_keeps_every_source_frame_in_order(self):
        from backend.engine.puppet_sync_engine import PuppetSyncEngine

        width, height, cell = 80, 32, 16
        expected = list(range(30))
        # Five luma blocks encode the source frame number and survive H.264 compression.
        source_pixels = b''.join(
            b''.join(bytes([192 if number & (1 << bit) else 64]) * cell
                     for bit in range(5)) * height
            for number in expected
        )

        def frame_numbers(path):
            pixels = subprocess.run([
                'ffmpeg', '-v', 'error', '-i', str(path), '-map', '0:v:0',
                '-fps_mode', 'passthrough', '-pix_fmt', 'gray', '-f', 'rawvideo', 'pipe:1',
            ], check=True, capture_output=True).stdout
            frame_size = width * height
            self.assertEqual(len(pixels) % frame_size, 0)
            return [sum((1 << bit) for bit in range(5)
                        if pixels[offset + (height // 2) * width + bit * cell + cell // 2] > 128)
                    for offset in range(0, len(pixels), frame_size)]

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'numbered.mkv'
            voice = root / 'voice.wav'
            output = root / 'output.mp4'
            subprocess.run([
                'ffmpeg', '-v', 'error', '-f', 'rawvideo', '-pixel_format', 'gray',
                '-video_size', f'{width}x{height}', '-framerate', '30', '-i', 'pipe:0',
                '-an', '-c:v', 'ffv1', str(source),
            ], input=source_pixels, check=True, capture_output=True)
            self.assertEqual(frame_numbers(source), expected)
            with wave.open(str(voice), 'wb') as wav:
                wav.setparams((1, 2, 48000, 0, 'NONE', 'not compressed'))
                wav.writeframes(b'\x00\x20' * 48000)
            engine = PuppetSyncEngine()
            timeline = engine._finalize_timeline([
                {'source_start': 0, 'source_end': 1, 'final_duration': 1,
                 'subtitle_text': 'Numbered frames', 'voice_paths': [str(voice)]},
            ])
            engine.render_timeline(str(source), timeline, str(output), strict_timeline=True)
            self.assertEqual(frame_numbers(output), expected)

    def test_seam_checks_exact_output_frames_against_rendered_segments(self):
        from backend.engine.puppet_sync_engine import PuppetSyncEngine

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def encode(name, frames):
                output = root / name
                subprocess.run(['ffmpeg', '-v', 'error', '-f', 'rawvideo', '-pixel_format', 'rgb24',
                                '-video_size', '48x32', '-framerate', '30', '-i', 'pipe:0',
                                '-an', '-c:v', 'libx264', str(output)], input=b''.join(frames),
                               check=True, capture_output=True)
                return output

            def color(*rgb):
                return bytes(rgb) * (48 * 32)

            red, blue, white, black = (color(*rgb) for rgb in ((190, 20, 20), (20, 85, 190),
                                                              (255, 255, 255), (0, 0, 0)))
            left = [red] * 5 + [black]
            right = [white] + [blue] * 5
            rows = [{'start_frame': 0, 'end_frame': 6, 'video_path': str(encode('left.mp4', left))},
                    {'start_frame': 6, 'end_frame': 12, 'video_path': str(encode('right.mp4', right))}]
            timeline = [{'sentence_id': 'left'}, {'sentence_id': 'right'}]
            engine = PuppetSyncEngine()
            engine._validate_strict_pictures(encode('natural.mp4', left + right), rows, timeline)
            for frame_kind, anomaly in (('黑帧', black), ('白帧', white), ('画面帧', red)):
                broken = encode(f'broken_{frame_kind}.mp4', left + [white, anomaly] + right[2:])
                with self.assertRaisesRegex(ValueError, f'{frame_kind}.*第 2 段.*right.*帧 7'):
                    engine._validate_strict_pictures(broken, rows, timeline)

            moving = [b''.join(red[:x * 3] + blue[:36] + red[(x + 12) * 3:144] for _ in range(32))
                      for x in range(0, 34, 2)]
            static = [red] * len(moving)
            sources = [encode('moving.mp4', moving), encode('static.mp4', static), encode('copy.mp4', moving)]
            copied = [{'start_frame': i * len(moving), 'end_frame': (i + 1) * len(moving),
                       'video_path': str(path)} for i, path in enumerate(sources)]
            with self.assertRaisesRegex(ValueError, '多帧复制画面.*第 1 段.*第 3 段'):
                engine._validate_strict_pictures(encode('repeated.mp4', moving + static + moving),
                                                copied, [{}, {}, {}])

    def test_strict_25fps_clip_preserves_voice_past_frame_84(self):
        from backend.engine.puppet_sync_engine import PuppetSyncEngine

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'source.mp4'
            voice = root / 'voice.wav'
            output = root / 'output.mp4'
            subprocess.run([
                'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=160x90:r=25:d=4',
                '-c:v', 'libx264', '-video_track_timescale', '25', str(source),
            ], check=True, capture_output=True)
            with wave.open(str(voice), 'wb') as wav:
                wav.setparams((1, 2, 48000, 0, 'NONE', 'not compressed'))
                wav.writeframes(b'\x00\x20' * 134784)
            engine = PuppetSyncEngine()
            timeline = engine._finalize_timeline([
                {'source_start': 0.4, 'source_end': 3.208, 'final_duration': 2.808,
                 'subtitle_text': 'Complete narration', 'voice_paths': [str(voice)]},
            ])
            engine.render_timeline(str(source), timeline, str(output), strict_timeline=True)
            row = timeline[0]['strict_render']
            self.assertEqual(row['end_frame'], 85)
            self.assertEqual(timeline[0]['source_end'], 3.208)
            with wave.open(row['audio_path'], 'rb') as wav:
                self.assertEqual(wav.getnframes(), 85 * 1600)
                wav.setpos(134783)
                self.assertNotEqual(wav.readframes(1), b'\0' * 4)
                self.assertEqual(wav.readframes(1), b'\0' * 4)

    def test_render_and_export_share_measured_frame_boundaries(self):
        from backend.engine.puppet_sync_engine import PuppetSyncEngine

        with tempfile.TemporaryDirectory(prefix="strict's draft ") as temp:
            root = Path(temp)
            source = root / 'source.mp4'
            voice = root / 'voice.wav'
            output = root / 'output.mp4'
            srt = root / 'output.srt'
            subprocess.run([
                'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=160x90:r=24:d=3',
                '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=44100:duration=3',
                '-c:v', 'libx264', '-c:a', 'aac', str(source),
            ], check=True, capture_output=True)
            with wave.open(str(voice), 'wb') as wav:
                wav.setparams((1, 2, 48000, 0, 'NONE', 'not compressed'))
                # 实际配音比计划时长长不到一帧；末尾非零采样必须保留。
                wav.writeframes(b'\x00\x20' * 18500)
            engine = PuppetSyncEngine()
            timeline = engine._finalize_timeline([
                {'source_start': 0, 'source_end': 0.371, 'final_duration': 0.371,
                 'subtitle_text': 'first', 'voice_paths': [str(voice)], 'transition_out': 'fade'},
                {'source_start': 0.8, 'source_end': 1.131, 'final_duration': 0.331,
                 'original_audio': True, 'original_audio_volume': 0.3},
                {'source_start': 1.6, 'source_end': 1.971, 'final_duration': 0.371,
                 'subtitle_text': 'last', 'voice_paths': [str(voice)]},
            ])
            self.assertEqual(engine.render_timeline(
                str(source), timeline, str(output), subtitle_path=str(srt), strict_timeline=True,
            ), str(output))
            rendered = [item['strict_render'] for item in timeline]
            frames = [row['end_frame'] - row['start_frame'] for row in rendered]
            self.assertEqual(
                [(item['timeline_start'], item['timeline_end']) for item in timeline],
                [(row['start_frame'] / 30, row['end_frame'] / 30) for row in rendered],
            )
            self.assertEqual([row['start_frame'] for row in rendered], [0, frames[0], sum(frames[:2])])
            self.assertNotAlmostEqual(sum(frames) / 30, 2 * 0.371 + 0.331, places=3)
            self.assertNotEqual(rendered[1]['end_frame'] % 3, 0)
            for row, count in zip(rendered, frames):
                self.assertTrue(Path(row['video_path']).is_file())
                with wave.open(row['audio_path'], 'rb') as wav:
                    self.assertEqual(wav.getnframes(), count * 1600)
                    if not row['is_original']:
                        wav.setpos(18499)
                        self.assertNotEqual(wav.readframes(1), b'\0' * 4)
            source_bytes = {key: [Path(row[key]).read_bytes() for row in rendered]
                            for key in ('video_path', 'audio_path')}
            render_id = rendered[0]['render_id']
            with patch.object(jianying_detector, 'detect_jianying_client_version', return_value={}):
                result = jianying_detector.export_draft_package(
                    str(root / 'drafts'), 'strict', timeline, video_path='missing-source.mp4',
                    audio_paths=['missing-global.wav'], subtitle_text='fallback',
                    strict_timeline=True, render_id=render_id,
                )
                for rejected, token in (
                    (timeline, 'stale'), (timeline[:-1], render_id),
                    ([dict(timeline[0], subtitle_text='edited'), *timeline[1:]], render_id),
                ):
                    with self.assertRaises(ValueError):
                        jianying_detector.export_draft_package(str(root / 'drafts'), 'bad', rejected,
                            strict_timeline=True, render_id=token)
                Path(rendered[-1]['audio_path']).unlink()
                with self.assertRaises(ValueError):
                    jianying_detector.export_draft_package(str(root / 'drafts'), 'missing', timeline,
                        strict_timeline=True, render_id=render_id)
                self.assertEqual(len(list((root / 'drafts').iterdir())), 1)

            draft = Path(result['draft_path'])
            self.assertEqual(srt.read_text(encoding='utf-8'), (draft / 'subtitles.srt').read_text(encoding='utf-8'))
            content = json.loads((draft / 'draft_content.json').read_text(encoding='utf-8'))
            self.assertEqual(content['fps'], 30)
            video, narration, original, text = content['tracks']
            self.assertEqual([s['volume'] for s in video['segments']], [0, 0, 0])
            ranges = [s['target_timerange'] for s in video['segments']]
            end = lambda index: round(rendered[index]['end_frame'] * 1_000_000 / 30)
            self.assertEqual(ranges, [{'start': start, 'duration': end(i) - start}
                for i, start in enumerate((0, end(0), end(1)))])
            self.assertEqual(content['duration'], end(2))
            self.assertEqual([s['target_timerange'] for s in narration['segments']], [ranges[0], ranges[2]])
            self.assertEqual([s['target_timerange'] for s in original['segments']], [ranges[1]])
            self.assertEqual([s['target_timerange'] for s in text['segments']], [ranges[0], ranges[2]])
            # 素材必须是独立副本，不能依赖渲染目录或草稿工作目录。
            shutil.rmtree(Path(rendered[0]['video_path']).parent)
            meta = json.loads((draft / 'draft_meta_info.json').read_text(encoding='utf-8'))
            meta_paths = {item['id']: item['file_Path'] for group in meta['draft_materials']
                          for item in group['value']}
            for kind, key in (('videos', 'video_path'), ('audios', 'audio_path')):
                media = content['materials'][kind]
                self.assertEqual(len(media), len(rendered))
                for material, expected in zip(media, source_bytes[key]):
                    path = Path(material['path'])
                    self.assertTrue(path.is_absolute())
                    self.assertTrue(path.is_relative_to(draft / 'Resources'))
                    self.assertEqual(path.read_bytes(), expected)
                    self.assertEqual(meta_paths[material['id']], material['path'])
                    if kind == 'videos':
                        self.assertEqual(material['media_path'], material['path'])
                    else:
                        self.assertEqual(material['type'], 'music')


if __name__ == '__main__':
    unittest.main()
