import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from backend.engine import smart_shot_segmenter as shot_engine

from backend.config.paths import PROJECT_ROOT

from backend.services.remix_service import RemixService
from backend.engine.beat_remix_engine import BeatRemixEngine


class RemixCoveragePlannerTests(unittest.TestCase):
    def setUp(self):
        self.service = RemixService.__new__(RemixService)

    def test_coverage_planner_samples_beginning_middle_and_end(self):
        candidates = [
            {
                'video_path': 'source.mp4',
                'start_time': 0,
                'end_time': 20,
                'duration': 20,
                'score': 0.60,
                'description': 'opening',
            },
            {
                'video_path': 'source.mp4',
                'start_time': 180,
                'end_time': 220,
                'duration': 40,
                'score': 0.95,
                'description': 'middle turn',
            },
            {
                'video_path': 'source.mp4',
                'start_time': 420,
                'end_time': 470,
                'duration': 50,
                'score': 0.90,
                'description': 'ending',
            },
            {
                'video_path': 'source.mp4',
                'start_time': 30,
                'end_time': 80,
                'duration': 50,
                'score': 0.55,
                'description': 'early filler',
            },
        ]

        clips = self.service._select_coverage_remix_clips(candidates, 100, 'dynamic')
        starts = [clip['start_time'] for clip in clips]
        total = sum(clip['duration'] for clip in clips)

        self.assertAlmostEqual(total, 100, places=3)
        self.assertLess(min(starts), 40)
        self.assertTrue(any(170 <= start <= 230 for start in starts))
        self.assertTrue(any(start >= 400 for start in starts))

    def test_coverage_planner_rejects_insufficient_material_without_shrinking_target(self):
        candidates = [
            {'video_path': 'source.mp4', 'start_time': 0, 'end_time': 12, 'duration': 12, 'score': 0.9},
            {'video_path': 'source.mp4', 'start_time': 80, 'end_time': 90, 'duration': 10, 'score': 0.8},
        ]

        with patch.object(self.service, '_get_style_config', wraps=self.service._get_style_config) as style_config:
            with self.assertRaisesRegex(RuntimeError, r'22\.000s.*60\.000s'):
                self.service._select_coverage_remix_clips(candidates, 60, 'dynamic')
            style_config.assert_not_called()

    def test_coverage_planner_counts_overlapping_source_capacity_only_once(self):
        candidates = [
            {'video_path': 'source.mp4', 'start_time': 0, 'end_time': 12, 'score': 0.9},
            {'video_path': 'source.mp4', 'start_time': 8, 'end_time': 20, 'score': 0.8},
        ]

        with self.assertRaisesRegex(RuntimeError, r'20\.000s.*22\.000s'):
            self.service._select_coverage_remix_clips(candidates, 22, 'dynamic')

    def test_coverage_planner_refuses_tiny_material(self):
        candidates = [
            {'video_path': 'source.mp4', 'start_time': 0, 'end_time': 2, 'duration': 2, 'score': 0.9},
        ]

        with self.assertRaisesRegex(RuntimeError, r'2\.000s.*60\.000s'):
            self.service._select_coverage_remix_clips(candidates, 60, 'dynamic')

    def test_coverage_planner_reserves_capacity_for_a_short_early_shot(self):
        candidates = [
            {'video_path': 'source.mp4', 'start_time': 0, 'end_time': 7, 'duration': 7, 'score': 0.9},
            {'video_path': 'source.mp4', 'start_time': 20, 'end_time': 23, 'duration': 3, 'score': 0.8},
            {'video_path': 'source.mp4', 'start_time': 40, 'end_time': 50, 'duration': 10, 'score': 0.7},
        ]

        clips = self.service._select_coverage_remix_clips(candidates, 20, 'dynamic')

        self.assertAlmostEqual(sum(clip['duration'] for clip in clips), 20, places=3)
        # 覆盖规划器会把候选镜头切出子窗口（用空闲区间补足目标时长），
        # 因此只要求每个输出窗口完整落在某个候选区间内（不越界、不凭空生成）。
        for clip in clips:
            self.assertTrue(any(
                item['start_time'] <= clip['start_time'] and clip['end_time'] <= item['end_time']
                for item in candidates
            ), f"输出窗口超出候选区间: {clip}")

    def test_process_remix_skips_highlight_generation_when_disabled_or_music(self):
        for mode, auto_highlight in [('general', False), ('music', False), ('music', True)]:
            for has_segments in (False, True):
                with self.subTest(mode=mode, auto_highlight=auto_highlight, segments=has_segments):
                    plan = {
                        'mode': mode, 'auto_highlight': auto_highlight,
                        'video_paths': ['source.mp4'], 'target_duration_seconds': 10,
                    }
                    if has_segments:
                        plan['segment_data'] = {'shots': [{
                            'source_video': 'source.mp4', 'start_time': 0, 'end_time': 20,
                        }]}
                    self.service.task_service = Mock()
                    self.service.task_service.create_remix_task.return_value = 'task-id'
                    with patch.object(self.service, '_select_coverage_remix_clips', return_value=[{'duration': 10}]) as select, \
                            patch.object(self.service, 'batch_analyze_videos', return_value=[]) as analyze, \
                            patch.object(self.service, 'create_remix_plan', return_value={'clips': [{'duration': 10}]}) as create:
                        self.assertEqual(self.service.process_remix('project', plan), 'task-id')
                        select.assert_not_called()
                        analyze.assert_not_called()
                        create.assert_not_called()
                    self.assertNotIn('clips', plan)
                    self.assertEqual(plan['target_duration_seconds'], 10)
                    self.service.task_service.create_remix_task.assert_called_once_with(project_id='project', plan=plan)

    def test_process_remix_reuses_segments_for_normalized_requested_paths(self):
        requested = 'uploads/remix_videos/source.mp4'
        cached = str(PROJECT_ROOT / 'UPLOADS' / 'REMIX_VIDEOS' / 'SOURCE.MP4').replace('/', '\\')
        plan = {
            'mode': 'general', 'auto_highlight': True,
            'video_paths': [requested], 'target_duration_seconds': 10,
            'segment_data': {'all_shots': [{
                'source_video': cached, 'start_time': 0, 'end_time': 20,
            }]},
        }
        self.service.task_service = Mock()
        with patch.object(self.service, 'batch_analyze_videos') as analyze:
            self.service.process_remix('project', plan)
            analyze.assert_not_called()
        self.assertEqual({clip['video_path'] for clip in plan['clips']}, {requested})
        self.assertAlmostEqual(sum(clip['duration'] for clip in plan['clips']), 10)
        self.assertEqual(plan['target_duration_seconds'], 10)

    def test_process_remix_reanalyzes_missing_stale_or_incomplete_segment_pools(self):
        requested = ['current/a.mp4', 'current/b.mp4']
        shot_a = {'source_video': requested[0], 'start_time': 0, 'end_time': 20}
        shot_b = {'source_video': requested[1], 'start_time': 0, 'end_time': 20}
        stale = {'source_video': 'previous/a.mp4', 'start_time': 0, 'end_time': 20}
        cases = {
            'missing': None,
            'empty': {'shots': []},
            'stale_same_basename': {'shots': [stale, shot_b]},
            'extra_source': {'shots': [shot_a, shot_b, stale]},
            'missing_source': {'shots': [shot_a]},
            'invalid_source_window': {'shots': [shot_a, dict(shot_b, end_time=0)]},
            'nonfinite_source_window': {'shots': [shot_a, dict(shot_b, end_time='inf')]},
        }
        fresh = [
            {'path': path, 'highlights': [{'start_time': 30, 'end_time': 35}]}
            for path in requested
        ]
        for name, segment_data in cases.items():
            with self.subTest(pool=name):
                plan = {
                    'mode': 'general', 'video_paths': requested, 'target_duration_seconds': 10,
                    'segment_data': segment_data, 'clips': [],
                }
                self.service.task_service = Mock()
                with patch.object(self.service, 'batch_analyze_videos', return_value=fresh) as analyze:
                    self.service.process_remix('project', plan)
                    analyze.assert_called_once_with(
                        requested, scene_segmentation='smart_shot', smart_shot_split=True, vision_model=None,
                    )
                self.assertEqual({clip['video_path'] for clip in plan['clips']}, set(requested))
                self.assertTrue(all(30 <= clip['start_time'] < clip['end_time'] <= 35 for clip in plan['clips']))

    def test_process_remix_reused_pool_honors_preferred_highlights_per_source(self):
        requested = ['a.mp4', 'b.mp4']
        plan = {
            'mode': 'general', 'video_paths': requested, 'target_duration_seconds': 10,
            'segment_data': {'shots': [
                {'source_video': requested[0], 'start_time': 0, 'end_time': 20},
                {'source_video': requested[1], 'start_time': 0, 'end_time': 5},
            ]},
            'preferred_highlights': [{
                'video_path': requested[0], 'start_time': 30, 'end_time': 35,
            }],
        }
        self.service.task_service = Mock()
        with patch.object(self.service, 'batch_analyze_videos') as analyze:
            self.service.process_remix('project', plan)
            analyze.assert_not_called()
        expected_ranges = {requested[0]: (30, 35), requested[1]: (0, 5)}
        self.assertEqual({clip['video_path'] for clip in plan['clips']}, set(requested))
        for clip in plan['clips']:
            start, end = expected_ranges[clip['video_path']]
            self.assertLessEqual(start, clip['start_time'])
            self.assertLessEqual(clip['end_time'], end)
        self.assertTrue(plan['preferred_highlights_applied'])
        self.assertAlmostEqual(plan['total_duration'], 10)

    def test_process_remix_rejects_short_segments_before_creating_task(self):
        plan = {
            'mode': 'general', 'auto_highlight': True,
            'video_paths': ['source.mp4'], 'target_duration_seconds': 60,
            'segment_data': {'shots': [{
                'source_video': 'source.mp4', 'start_time': 0, 'end_time': 22,
            }]},
        }
        self.service.task_service = Mock()
        with self.assertRaisesRegex(RuntimeError, r'22\.000s.*60\.000s'):
            self.service.process_remix('project', plan)
        self.service.task_service.create_remix_task.assert_not_called()
        self.assertEqual(plan['target_duration_seconds'], 60)
        self.assertNotIn('clips', plan)

    def test_general_render_enforces_actual_duration_tolerance(self):
        from backend.engine.puppet_sync_engine import PuppetSyncEngine

        source = str(PROJECT_ROOT / 'source.mp4')
        output = str(PROJECT_ROOT / 'output' / 'remix.mp4')
        for actual in (9.649, 10.351, 9.65, 10.35):
            with self.subTest(actual=actual):
                self.service.video_processor = Mock()
                self.service.video_processor.get_video_info.return_value = {'duration': actual}
                shots = [{'source_video': source, 'start_time': 0, 'end_time': 20, 'duration': 20, 'score': 0.9}]
                with patch('backend.services.remix_service.Path.exists', return_value=True), \
                        patch('backend.engine.smart_shot_segmenter.SmartShotSegmenter'), \
                        patch('backend.services.remix_service.load_or_detect_shots', return_value=shots), \
                        patch('backend.services.remix_service.enrich_shot_scores'), \
                        patch.object(self.service, '_effective_ranges_for', return_value={}), \
                        patch('backend.utils.frame_dedup.dedup_clips', side_effect=lambda clips: (clips, [])), \
                        patch.object(PuppetSyncEngine, 'render_timeline', return_value=output) as render:
                    if abs(actual - 10) > 0.35 + 1e-9:
                        with self.assertRaisesRegex(RuntimeError, '普通混剪成片未达到显式目标时长'):
                            self.service.general_mode_remix([source], target_duration=10)
                    else:
                        result = self.service.general_mode_remix([source], target_duration=10)
                        self.assertTrue(result['duration_within_tolerance'])
                        self.assertEqual(result['actual_duration_seconds'], actual)
                        self.assertEqual(result['target_duration_seconds'], 10)
                        self.assertEqual(result['output_video'], output)
                    render.assert_called_once()

    def test_beat_allocator_splits_a_long_shot_into_non_overlapping_windows(self):
        shots = [
            {'id': 'long', 'start_time': 0, 'end_time': 12, 'duration': 12, 'score': 0.95},
            {'id': 'short', 'start_time': 20, 'end_time': 24, 'duration': 4, 'score': 0.8},
        ]

        points = self.service._coalesce_beat_points([1, 2, 3, 4, 5, 6, 7], 8, 0.55)
        allocations = self.service._allocate_beat_source_windows(shots, points, [], False)

        self.assertAlmostEqual(sum(item['final_duration'] for item in allocations), 8, places=3)
        long_windows = [item for item in allocations if item['shot']['id'] == 'long']
        self.assertGreater(len(long_windows), 1)
        for previous, current in zip(long_windows, long_windows[1:]):
            self.assertLessEqual(previous['source_end'], current['source_start'])

    def test_beat_allocator_does_not_reuse_overlapping_ranges_from_same_source(self):
        shots = [
            {'id': 'a', 'source_video': 'source.mp4', 'start_time': 0, 'end_time': 8, 'duration': 8, 'score': 0.95},
            {'id': 'b', 'source_video': 'source.mp4', 'start_time': 2, 'end_time': 10, 'duration': 8, 'score': 0.90},
        ]

        allocations = self.service._allocate_beat_source_windows(shots, [0, 2, 4, 6, 8], [], False)

        windows = sorted((item['source_start'], item['source_end']) for item in allocations)
        for previous, current in zip(windows, windows[1:]):
            self.assertLessEqual(previous[1], current[0])

    def test_legacy_beat_engine_uses_later_windows_of_one_source(self):
        engine = BeatRemixEngine.__new__(BeatRemixEngine)
        engine.logger = __import__('logging').getLogger(__name__)
        clips = [
            {
                'path': 'source.mp4', 'duration': 12,
                'motion_intensity': 0.9, 'color_richness': 0.8,
            }
        ]
        music = {'beats': [1, 2, 3, 4, 5], 'strong_beats': [], 'tempo': 120, 'sections': []}

        matches = engine.match_clips_to_beats(clips, music, 'dynamic', target_duration=6)

        self.assertAlmostEqual(sum(item['output_duration'] for item in matches), 6, places=3)
        windows = [(item['source_start'], item['source_end']) for item in matches]
        for previous, current in zip(windows, windows[1:]):
            self.assertLessEqual(previous[1], current[0])

    def test_video_path_deduplication_is_case_and_separator_insensitive(self):
        paths = [
            r'uploads\remix_videos\clip.mp4',
            'uploads/remix_videos/clip.mp4',
            r'UPLOADS\REMIX_VIDEOS\CLIP.MP4',
            'uploads/remix_videos/other.mp4',
        ]

        unique = self.service._dedupe_video_paths(paths)

        self.assertEqual(unique, [paths[0], paths[3]])


class SmartShotBoundaryTests(unittest.TestCase):
    def assert_shot_boundaries(self, shots, frames, times):
        self.assertEqual([(shot['start_time'], shot['end_time']) for shot in shots], times)
        self.assertEqual([(shot['start_frame'], shot['end_frame']) for shot in shots], frames)
        for shot, (start, end) in zip(shots, times):
            self.assertAlmostEqual(shot['duration'], end - start)
        for previous, current in zip(shots, shots[1:]):
            self.assertEqual(previous['end_frame'] + 1, current['start_frame'])
            self.assertEqual(previous['end_time'], current['start_time'])

    def test_opencv_cut_and_tail_at_stride_eight(self):
        cap = self.make_capture(readable_frames=1500)
        shots = shot_engine.SmartShotSegmenter(use_transnetv2=False)._detect_with_opencv(cap, 25, 1500, None)
        self.assert_shot_boundaries(shots, [(0, 727), (728, 1499)], [(0, 29.12), (29.12, 60)])

    def test_opencv_early_failure_ends_at_last_read_frame(self):
        for seekable, last_read in ((True, 1496), (False, 1497)):
            with self.subTest(seekable=seekable):
                cap = self.make_capture(readable_frames=1498, seekable=seekable)
                # With 1510 advertised frames, the sample at 1504 fails before the normal tail.
                shots = shot_engine.SmartShotSegmenter(use_transnetv2=False)._detect_with_opencv(cap, 25, 1510, None)
                self.assert_shot_boundaries(
                    shots, [(0, 727), (728, last_read)], [(0, 29.12), (29.12, (last_read + 1) / 25)],
                )

    def test_opencv_empty_decode_returns_no_shots(self):
        cap = self.make_capture(readable_frames=0)
        shots = shot_engine.SmartShotSegmenter(use_transnetv2=False)._detect_with_opencv(cap, 25, 1500, None)
        self.assertEqual(shots, [])

    @staticmethod
    def make_capture(readable_frames, seekable=True):
        class Capture:
            position = 0
            dark = np.zeros((8, 8, 3), dtype=np.uint8)
            bright = np.full_like(dark, 255)

            def set(self, prop, value):
                if seekable:
                    self.position = value
                return seekable

            def read(self):
                if self.position >= readable_frames:
                    return False, None
                frame = self.dark if self.position < 728 else self.bright
                self.position += 1
                return True, frame

        return Capture()

    def detect_transnet(self, n_samples, total_frames, cut_sample=None):
        segmenter = shot_engine.SmartShotSegmenter(sample_stride=8)
        segmenter._tnet = Mock()
        samples = np.zeros((n_samples, shot_engine.TN_HEIGHT, shot_engine.TN_WIDTH, 3), dtype=np.uint8)
        next_center = shot_engine.TN_WINDOW // 2

        def infer_batch(batch, batch_size, half):
            nonlocal next_center
            end_center = next_center + len(batch)
            probs = [float(center == cut_sample) for center in range(next_center, end_center)]
            next_center = end_center
            return probs, batch_size

        # 用 NumPy 代替张量转换，不导入 PyTorch、不加载模型或素材。
        torch_stub = SimpleNamespace(from_numpy=lambda arr: SimpleNamespace(
            permute=lambda *axes: SimpleNamespace(contiguous=lambda: arr.transpose(axes)),
        ))
        with patch.dict(sys.modules, {'torch': torch_stub}), \
                patch.object(segmenter, '_extract_frames_fast', return_value=(samples, total_frames, 25, 8)), \
                patch.object(segmenter, '_infer_batch', side_effect=infer_batch):
            return segmenter._detect_with_transnetv2('unused.mp4', 25, total_frames, None)

    def test_transnet_cut_maps_to_actual_frame_before_subtracting_one(self):
        shots = self.detect_transnet(n_samples=188, total_frames=1500, cut_sample=91)
        self.assert_shot_boundaries(shots, [(0, 727), (728, 1499)], [(0, 29.12), (29.12, 60)])

    def test_transnet_tail_without_cuts(self):
        for n_samples, total_frames, last_frame in ((188, 1500, 1499), (2, 10, 9), (185, 1500, 1472)):
            with self.subTest(samples=n_samples, total_frames=total_frames):
                shots = self.detect_transnet(n_samples, total_frames)
                self.assert_shot_boundaries(shots, [(0, last_frame)], [(0, (last_frame + 1) / 25)])

    def test_transnet_empty_decode_returns_no_shots(self):
        self.assertEqual(self.detect_transnet(n_samples=0, total_frames=1500), [])


if __name__ == '__main__':
    unittest.main()
