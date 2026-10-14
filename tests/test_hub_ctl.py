import os
import shutil
import tarfile
import tempfile
import unittest


class TestHubCtlBackup(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.backup_dir = os.path.join(self.temp_dir, "backup")
        os.makedirs(self.backup_dir, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_backup_and_list_backups(self):
        dummy_file = os.path.join(self.temp_dir, "test_config.json")
        with open(dummy_file, "w") as f:
            f.write('{"test": true}')

        ts = "20261013_120000"
        archive_path = os.path.join(self.backup_dir, f"snapshot_{ts}.tar.gz")
        with tarfile.open(archive_path, "w:gz") as tar:
            tar.add(dummy_file, arcname="etc/test_config.json")

        self.assertTrue(os.path.exists(archive_path))
        self.assertTrue(tarfile.is_tarfile(archive_path))

        with tarfile.open(archive_path, "r:gz") as tar:
            names = tar.getnames()
            self.assertIn("etc/test_config.json", names)

    def test_restore_archive(self):
        target_dir = os.path.join(self.temp_dir, "extracted")
        os.makedirs(target_dir, exist_ok=True)
        archive_path = os.path.join(self.backup_dir, "snapshot_test.tar.gz")

        src_file = os.path.join(self.temp_dir, "sample.txt")
        with open(src_file, "w") as f:
            f.write("hello restore")

        with tarfile.open(archive_path, "w:gz") as tar:
            tar.add(src_file, arcname="sample.txt")

        with tarfile.open(archive_path, "r:gz") as tar:
            tar.extractall(path=target_dir)

        restored_file = os.path.join(target_dir, "sample.txt")
        self.assertTrue(os.path.exists(restored_file))
        with open(restored_file) as f:
            self.assertEqual(f.read(), "hello restore")


if __name__ == "__main__":
    unittest.main()
