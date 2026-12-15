"""Checks refresh.py's calls into gdown against the installed gdown's real
signatures, offline. The CI smoke test only imports refresh.py, so it missed
gdown 6 dropping download_folder's remaining_ok argument (tm 0163ea64): every
weekly refresh would have failed with a TypeError at its first step.
create_autospec makes the mock reject any argument the real function doesn't
take. Run: python -m unittest discover -s tests
"""
import inspect
import os
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("MARIADB_ROOT_PASSWORD", "test")

import gdown  # noqa: E402
import refresh  # noqa: E402


class GdownApiTest(unittest.TestCase):
    def test_newest_backup_in_calls_download_folder_with_valid_arguments(self):
        entries = [
            SimpleNamespace(id="old", path="backup-MySQL-55-2020-07-04.zip"),
            SimpleNamespace(id="other", path="backup-MySQL-80-2026-12-12.zip"),
            SimpleNamespace(id="new", path="backup-MySQL-55-2026-12-12.zip"),
        ]
        fake = mock.create_autospec(gdown.download_folder, return_value=entries)
        with mock.patch.object(refresh.gdown, "download_folder", fake):
            self.assertEqual(refresh.newest_backup_in("folder"), ("new", "2026-12-12"))
        fake.assert_called_once()

    def test_download_accepts_the_arguments_main_passes(self):
        # main() calls gdown.download(url, output=..., quiet=False).
        inspect.signature(gdown.download).bind(
            "https://drive.google.com/uc?id=x", output="/tmp/x.zip", quiet=False,
        )


if __name__ == "__main__":
    unittest.main()
