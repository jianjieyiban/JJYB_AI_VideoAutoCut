import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.config import ai_config, paths
from backend.config.ai_config import AIConfigManager


class ImageConfigPersistenceTests(unittest.TestCase):
    def test_custom_image_connection_survives_manager_reload(self):
        """Image-only credentials must survive the same reload used at app startup."""
        with tempfile.TemporaryDirectory() as temp_dir:
            config_dir = Path(temp_dir) / 'config'
            manager = AIConfigManager(str(config_dir))
            image = manager.image_config
            image.default_model = 'custom_openai'
            image.custom_openai_name = 'Local image gateway'
            image.custom_openai_api_key = 'test-image-key'
            image.custom_openai_base_url = 'http://127.0.0.1:8188/v1'
            image.custom_openai_model = 'image-model-test'

            self.assertTrue(manager.save_config())

            reloaded = AIConfigManager(str(config_dir)).image_config
            self.assertEqual('custom_openai', reloaded.default_model)
            self.assertEqual('Local image gateway', reloaded.custom_openai_name)
            self.assertEqual('test-image-key', reloaded.custom_openai_api_key)
            self.assertEqual('http://127.0.0.1:8188/v1', reloaded.custom_openai_base_url)
            self.assertEqual('image-model-test', reloaded.custom_openai_model)

            saved = json.loads((config_dir / 'ai_config.json').read_text(encoding='utf-8'))
            self.assertEqual('image-model-test', saved['image']['custom_openai_model'])


class FrozenConfigDirTests(unittest.TestCase):
    def test_frozen_build_keeps_config_out_of_install_dir(self):
        """A frozen Executa must not write ai_config.json into its own _internal dir."""
        with tempfile.TemporaryDirectory() as temp_dir:
            with mock.patch.object(sys, 'frozen', True, create=True), \
                    mock.patch.object(paths, 'PROJECT_ROOT', Path(temp_dir)):
                self.assertEqual(os.path.join(temp_dir, 'config'), ai_config._default_config_dir())

    def test_source_run_keeps_project_config_dir(self):
        expected = Path(ai_config.__file__).resolve().parents[2] / 'config'
        self.assertEqual(expected, Path(ai_config._default_config_dir()).resolve())


if __name__ == '__main__':
    unittest.main()
