import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bot


class LoadEnvTests(unittest.TestCase):
    def test_load_env_ignores_comments_and_preserves_existing_values(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            env_file = Path(temp_dir) / ".env"
            env_file.write_text(
                "\n# comment\ninvalid line\n"
                "BOT_TEST_NEW='configured value'\n"
                "BOT_TEST_EXISTING=from file\n",
                encoding="utf-8",
            )

            with (
                patch.object(bot, "BASE_DIR", Path(temp_dir)),
                patch.dict(os.environ, {"BOT_TEST_EXISTING": "already set"}),
            ):
                bot.load_env()

                self.assertEqual(os.environ["BOT_TEST_NEW"], "configured value")
                self.assertEqual(os.environ["BOT_TEST_EXISTING"], "already set")


if __name__ == "__main__":
    unittest.main()
