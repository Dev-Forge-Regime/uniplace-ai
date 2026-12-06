import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import settings


class EnvironmentFileDiscoveryTest(unittest.TestCase):
    def test_inaccessible_optional_home_does_not_block_later_deployment_file(self):
        def exists(path):
            if path == Path("/home/ubuntu/app/.env"):
                raise PermissionError("Cannot traverse another account's home")
            return path == Path("/opt/app/.env")

        with patch.object(Path, "exists", autospec=True, side_effect=exists):
            self.assertEqual(settings._find_env_file(), "/opt/app/.env")

    def test_permission_error_for_the_project_env_is_reported(self):
        project = Path("/home/ubuntu/app")
        with (
            patch.object(settings, "BASE_DIR", project),
            patch.object(Path, "exists", autospec=True, side_effect=PermissionError) as exists,
        ):
            with self.assertRaises(PermissionError):
                settings._find_env_file()
            exists.assert_called_once_with(project / ".env")
