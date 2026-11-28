# -*- coding: utf-8 -*-
import unittest
from unittest.mock import patch

from backend.engine.puppet_sync_engine import PuppetSyncEngine
from backend.engine.storyboard_planner import StoryboardPlanner, StoryboardPlanningError


class StoryboardPlannerTests(unittest.TestCase):
    def test_strict_binding_uses_only_the_bound_intersection_and_retains_voice_metadata(self):
        shots = [
            {'id': 'unrelated', 'start_time': 9, 'end_time': 30, 'description': 'matching dialogue', 'score': 1},
            {'id': 0, 'start_time': 10.0004, 'end_time': 12, 'score': 0.1},
            {'id': 'later_shot', 'scene_id': 'later', 'start_time': 12, 'end_time': 20},
        ]
        voices = [
            {'id': 0, 'scene_id': '0', 'source_video': 'a.mp4', 'text': 'matching dialogue',
             'start_time': 9, 'end_time': 11, 'duration': 0.45, 'text_revision': 'r1'},
            {'id': 'second', 'scene_id': 'later', 'source_video': 'a.mp4',
             'start_time': 13.0004, 'end_time': 15, 'duration': 1.25},
        ]
        planned = StoryboardPlanner().plan(shots, voices, require_bindings=True)
        self.assertEqual([0, 'later_shot'], [item['storyboard_source_shot_id'] for item in planned])
        self.assertEqual([10.0004, 13.0004], [item['start_time'] for item in planned])
        self.assertEqual(voices, [item['storyboard_voice'] for item in planned])
        self.assertEqual([0, 1], [item['storyboard_voice_index'] for item in planned])
        self.assertEqual(['0', 'later'], [item['scene_id'] for item in planned])
        for index, item in enumerate(planned):
            self.assertEqual('a.mp4', item['source_video'])
            self.assertAlmostEqual(voices[index]['duration'], item['end_time'] - item['start_time'])
            self.assertLessEqual(item['end_time'], voices[index]['end_time'])
            self.assertIsNot(voices[index], item['storyboard_voice'])

    def test_strict_binding_can_use_adjacent_windows_in_one_shot_without_reuse(self):
        shots = [{'id': 0, 'start_time': 0, 'end_time': 2}]
        voices = [{'id': i, 'scene_id': 0, 'source_video': 'a.mp4', 'start_time': 0,
                   'end_time': 2, 'duration': 1} for i in range(2)]
        planned = StoryboardPlanner().plan(shots, voices, require_bindings=True)
        self.assertEqual([(0, 1), (1, 2)], [(item['start_time'], item['end_time']) for item in planned])
        with self.assertRaises(StoryboardPlanningError) as raised:
            StoryboardPlanner().plan(shots, voices + [dict(voices[1], id=2)], require_bindings=True)
        self.assertEqual(2, raised.exception.unmatched_segments[0]['index'])

    def test_strict_binding_rejects_missing_binding_and_unusable_intersections(self):
        base = {'id': 0, 'scene_id': 'bound', 'source_video': 'a.mp4',
                'start_time': 0, 'end_time': 4, 'duration': 3}
        shots = [
            {'id': 'first', 'scene_id': 'bound', 'start_time': 0, 'end_time': 2},
            {'id': 'second', 'scene_id': 'bound', 'start_time': 2, 'end_time': 4},
            {'id': 'bound', 'scene_id': 'other', 'start_time': 0, 'end_time': 4},
            {'id': 'wrong_video', 'scene_id': 'bound', 'start_time': 0, 'end_time': 4,
             'source_video': 'b.mp4'},
        ]
        for updates in ({}, {'scene_id': None}, {'scene_id': 'absent'}, {'id': None},
                        {'source_video': ''}, {'start_time': None}, {'end_time': float('inf')},
                        {'duration': 'invalid'}):
            with self.subTest(updates=updates), self.assertRaises(StoryboardPlanningError) as raised:
                StoryboardPlanner().plan(shots, [dict(base, **updates)], require_bindings=True)
            self.assertEqual(0, raised.exception.unmatched_segments[0]['index'])

    def test_strict_binding_does_not_round_a_short_window_up(self):
        shots = [{'scene_id': 0, 'start_time': 0.1, 'end_time': 0.3}]
        voice = {'id': 0, 'scene_id': 0, 'source_video': 'a.mp4',
                 'start_time': 0.1, 'end_time': 0.3, 'duration': 0.2}
        planned = StoryboardPlanner().plan(shots, [voice], require_bindings=True)
        self.assertEqual(0.3, planned[0]['end_time'])
        with self.assertRaises(StoryboardPlanningError):
            StoryboardPlanner().plan(shots, [dict(voice, duration=0.2004)], require_bindings=True)

    def test_strict_binding_rejects_source_order_reversal(self):
        shots = [{'id': 'early', 'start_time': 0, 'end_time': 4},
                 {'id': 'late', 'start_time': 4, 'end_time': 8}]
        voices = [
            {'id': 1, 'scene_id': 'late', 'source_video': 'a.mp4', 'start_time': 4, 'end_time': 8, 'duration': 2},
            {'id': 2, 'scene_id': 'early', 'source_video': 'a.mp4', 'start_time': 0, 'end_time': 4, 'duration': 2},
        ]
        with self.assertRaises(StoryboardPlanningError) as raised:
            StoryboardPlanner().plan(shots, voices, require_bindings=True)
        self.assertEqual(1, raised.exception.unmatched_segments[0]['index'])

    def test_long_scene_is_windowed_across_the_full_source(self):
        shots = [
            {'id': 'opening', 'start_time': 0, 'end_time': 12, 'duration': 12, 'description': 'opening room'},
            {'id': 'middle', 'start_time': 12, 'end_time': 272, 'duration': 260, 'description': 'middle chase twist'},
            {'id': 'ending', 'start_time': 272, 'end_time': 300, 'duration': 28, 'description': 'ending farewell'},
        ]
        voices = [
            {'index': 0, 'text': 'opening room story begins', 'duration': 4},
            {'index': 1, 'text': 'middle chase conflict rises', 'duration': 5},
            {'index': 2, 'text': 'ending truth and farewell', 'duration': 4},
        ]
        planned = StoryboardPlanner().plan(shots, voices)
        self.assertEqual(3, len(planned))
        self.assertGreater(max(item['end_time'] for item in planned), 250)
        timeline = PuppetSyncEngine().match_shots_to_voices(planned, voices)
        self.assertEqual(3, len(timeline))
        self.assertEqual(3, len([item for item in timeline if item['subtitle_text']]))
        self.assertAlmostEqual(13.0, timeline[-1]['timeline_end'], places=2)

    def test_windows_do_not_overlap(self):
        shots = [{'id': 'long', 'start_time': 0, 'end_time': 80, 'duration': 80, 'description': 'scene action'}]
        voices = [{'index': i, 'text': 'scene action segment %d' % i, 'duration': 5} for i in range(6)]
        planned = StoryboardPlanner().plan(shots, voices)
        ranges = sorted((item['start_time'], item['end_time']) for item in planned)
        self.assertTrue(all(right <= next_left for (_, right), (next_left, _) in zip(ranges, ranges[1:])))

    def test_storyboard_moves_forward_even_when_semantics_are_messy(self):
        shots = [
            {'id': 'a', 'start_time': 0, 'end_time': 8, 'duration': 8, 'description': 'ending truth'},
            {'id': 'b', 'start_time': 40, 'end_time': 48, 'duration': 8, 'description': 'opening room'},
            {'id': 'c', 'start_time': 80, 'end_time': 88, 'duration': 8, 'description': 'ending truth'},
            {'id': 'd', 'start_time': 120, 'end_time': 128, 'duration': 8, 'description': 'middle chase'},
        ]
        voices = [
            {'index': 0, 'text': 'opening room', 'duration': 4},
            {'index': 1, 'text': 'middle chase', 'duration': 4},
            {'index': 2, 'text': 'ending truth', 'duration': 4},
        ]
        planned = StoryboardPlanner().plan(shots, voices)
        starts = [item['start_time'] for item in planned]
        self.assertEqual(starts, sorted(starts))
        self.assertGreaterEqual(starts[-1], 80)

    def test_puppet_sync_rebuilds_near_match_windows_to_audio_duration(self):
        shots = [{
            'id': 'near_match',
            'start_time': 10.0,
            'end_time': 14.2,
            'duration': 4.2,
            'description': 'dialogue closeup',
        }]
        voices = [{'index': 0, 'text': 'dialogue closeup', 'duration': 4.0, 'voice_path': 'voice.wav'}]
        timeline = PuppetSyncEngine().match_shots_to_voices(shots, voices)
        self.assertEqual(1, len(timeline))
        item = timeline[0]
        self.assertAlmostEqual(4.0, item['final_duration'], places=3)
        self.assertAlmostEqual(4.0, item['source_end'] - item['source_start'], places=3)
        self.assertEqual('cut_highlight', item['cut_strategy'])

    def test_long_scene_is_spread_by_narrative_anchors(self):
        shots = [{'id': 'long', 'start_time': 0, 'end_time': 120, 'duration': 120, 'description': 'generic scene'}]
        voices = [{'index': i, 'text': 'generic narration segment', 'duration': 4} for i in range(4)]
        planned = StoryboardPlanner().plan(shots, voices)
        starts = [item['start_time'] for item in planned]
        self.assertLess(starts[0], 5)
        self.assertGreater(starts[-1], 90)
        self.assertEqual(starts, sorted(starts))

    def test_commentary_ratio_uses_protected_coarse_shots_with_five_voices(self):
        from backend.services.commentary_service import CommentaryService

        shots = [
            {'id': f'shot_{i}', 'start_time': i * 6, 'end_time': (i + 1) * 6, 'duration': 6}
            for i in range(6)
        ]
        voices = [{'index': i, 'text': f'narration {i}', 'duration': 3.2166} for i in range(5)]
        service = CommentaryService.__new__(CommentaryService)
        with patch('backend.utils.intro_outro_detector.compute_effective_ranges',
                   return_value={__file__: {'start': 2.0, 'end': 34.0}}):
            result = service.puppet_sync_commentary(
                __file__, shots, voices, render=False, insert_original_audio=True,
                target_duration_seconds=20, original_audio_mode='ratio', original_audio_ratio=0.2,
            )
            legacy = service.puppet_sync_commentary(
                __file__, shots, voices, render=False, insert_original_audio=True, original_clip_interval=1,
            )

        self.assertEqual('interval', legacy['original_audio_summary']['mode'])
        self.assertEqual(0, legacy['original_audio_summary']['inserted'])
        summary = result['original_audio_summary']
        self.assertAlmostEqual(20, result['timeline_duration'], places=2)
        self.assertAlmostEqual(4, summary['actual_seconds'], places=2)
        self.assertTrue(summary['exact_ratio_achieved'])
        timeline = result['timeline']
        self.assertEqual(5, sum(bool(item['voice_indices']) for item in timeline))
        ranges = sorted((item['source_start'], item['source_end']) for item in timeline)
        self.assertGreaterEqual(ranges[0][0], 2.0)
        self.assertLessEqual(ranges[-1][1], 34.0)
        self.assertTrue(all(end <= next_start for (_, end), (next_start, _) in zip(ranges, ranges[1:])))

    def test_ratio_subtracts_final_narration_window_and_deduplicates_per_source(self):
        voice_shots = [{'id': 'same', 'start_time': 0, 'end_time': 18, 'duration': 18, 'source_video': 'a.mp4'}]
        candidates = voice_shots + [
            {'id': 'overlap', 'start_time': 0, 'end_time': 19, 'duration': 19, 'source_video_path': 'a.mp4'},
        ]
        engine = PuppetSyncEngine()
        for extra_source, expected_original in ((False, 3), (True, 4)):
            with self.subTest(extra_source=extra_source):
                pool = candidates + ([
                    {'id': 'same', 'start_time': 0, 'end_time': 1, 'duration': 1, 'source_video': 'b.mp4'},
                ] if extra_source else [])
                timeline = engine.match_shots_to_voices(
                    voice_shots, [{'index': 0, 'duration': 18, 'text': 'narration'}],
                    insert_original_audio=True, target_duration_seconds=20, original_audio_mode='ratio',
                    original_audio_ratio=0.2, original_audio_candidates=pool, original_clip_duration=0.75,
                )
                summary = engine.last_original_audio_summary
                self.assertEqual(expected_original, summary['actual_seconds'])
                self.assertEqual(16 + expected_original, summary['actual_total_seconds'])
                self.assertEqual(extra_source, summary['exact_ratio_achieved'])
                self.assertEqual(4 - expected_original, summary['shortfall_seconds'])
                if not extra_source:
                    self.assertTrue(any('缺少 1.000 秒' in warning for warning in summary['warnings']))
                ranges = sorted((item['source_start'], item['source_end']) for item in timeline
                                if item['source_video'] == 'a.mp4')
                self.assertTrue(all(end <= next_start for (_, end), (next_start, _) in zip(ranges, ranges[1:])))
                self.assertTrue(all(not item['voice_paths'] for item in timeline if item.get('original_audio')))

    def test_commentary_does_not_use_protected_shots_as_original_audio_if_all_filtered(self):
        from backend.services.commentary_service import CommentaryService

        shots = [{'id': 'intro', 'start_time': 0, 'end_time': 6, 'duration': 6}]
        with patch('backend.utils.intro_outro_detector.compute_effective_ranges',
                   return_value={__file__: {'start': 6.0, 'end': 30.0}}):
            result = CommentaryService.__new__(CommentaryService).puppet_sync_commentary(
                __file__, shots, [{'index': 0, 'text': 'narration', 'duration': 4}],
                render=False, insert_original_audio=True, target_duration_seconds=5,
                original_audio_mode='ratio', original_audio_ratio=0.2,
            )
        summary = result['original_audio_summary']
        self.assertEqual(0, summary['actual_seconds'])
        self.assertEqual(1, summary['shortfall_seconds'])
        self.assertFalse(summary['exact_ratio_achieved'])

    def test_ratio_exact_requires_original_target_even_when_total_matches(self):
        shots = [
            {'id': 'voice', 'start_time': 0, 'end_time': 10, 'duration': 10},
            {'id': 'unused', 'start_time': 10, 'end_time': 20, 'duration': 10},
        ]
        engine = PuppetSyncEngine()
        engine.match_shots_to_voices(
            shots, [{'index': 0, 'duration': 10, 'text': 'narration'}], insert_original_audio=True,
            target_duration_seconds=20, original_audio_mode='ratio', original_audio_ratio=0.2,
        )
        summary = engine.last_original_audio_summary
        self.assertEqual(20, summary['actual_total_seconds'])
        self.assertEqual(10, summary['actual_seconds'])
        self.assertFalse(summary['exact_ratio_achieved'])
        self.assertTrue(any('超出目标 6.000 秒' in warning for warning in summary['warnings']))


if __name__ == '__main__':
    unittest.main()
