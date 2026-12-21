"""
Tests for the Mr Beam config.yaml recovery in octoprint.settings.Settings.
"""

import glob
import io
import os
import shutil
import stat
import tempfile
import unittest
import unittest.mock

import ddt
import yaml

import octoprint.settings
from octoprint.settings import Settings

GOOD_CONFIG = {
    "accessControl": {"salt": "abc"},
    "api": {"key": "lastgoodkey"},
    "plugins": {"mrbeam": {"dev": {}}},
    "server": {"firstRun": False},
}
MASTER_CONFIG = {
    "api": {"key": "masterkey"},
    "server": {"firstRun": False, "seenWizards": {"mrbeam": 1}},
}
FACTORY_CONFIG = {
    "api": {"key": "factorykey"},
    "server": {"firstRun": True},
}

BROKEN_CONTENTS = {
    "invalid_yaml": (b"server:\n  firstRun: [true\n  port: 5000\n", "invalid_yaml"),
    "bad_indent": (b"server:\n  host: x\n port: 1\n", "invalid_yaml"),
    "empty": (b"", "invalid_content"),
    "whitespace": (b"   \n\n", "invalid_content"),
    "nul_bytes": (b"\x00" * 512, "invalid_content"),
    "nul_inside": (b"server:\n  firstRun: false\x00\x00\x00\n", "invalid_content"),
    "binary": (bytes(range(1, 256)) * 4, None),
    "list": (b"- a\n- b\n", "invalid_content"),
    "scalar": (b"just a string\n", "invalid_content"),
    "number": (b"42\n", "invalid_content"),
    "empty_mapping": (b"{}\n", "invalid_content"),
    "comment_only": (b"# nothing here\n", "invalid_content"),
}


def _dump(path, config):
    with io.open(path, "wt", encoding="utf-8") as f:
        yaml.safe_dump(config, f)


def _write(path, raw):
    with io.open(path, "wb") as f:
        f.write(raw)


def _load(path):
    with io.open(path, "rt", encoding="utf-8") as f:
        return yaml.safe_load(f)


@ddt.ddt
class TestConfigRecovery(unittest.TestCase):
    def setUp(self):
        self.basedir = tempfile.mkdtemp("octoprint-config-recovery-test")
        self.configfile = os.path.join(self.basedir, "config.yaml")
        self.lastgood = self.configfile + Settings.LAST_GOOD_SUFFIX
        self.master = os.path.join(self.basedir, "config.backup")
        self.factory = os.path.join(self.basedir, "factory", "config.yaml.factory")
        os.makedirs(os.path.dirname(self.factory))

        self._orig_env = os.environ.get(Settings.FACTORY_CONFIG_ENV)
        os.environ[Settings.FACTORY_CONFIG_ENV] = self.factory

        self._orig_defaults = octoprint.settings.default_settings
        octoprint.settings.default_settings = dict(self._orig_defaults)

    def tearDown(self):
        octoprint.settings.default_settings = self._orig_defaults
        if self._orig_env is None:
            os.environ.pop(Settings.FACTORY_CONFIG_ENV, None)
        else:
            os.environ[Settings.FACTORY_CONFIG_ENV] = self._orig_env
        for path in glob.glob(os.path.join(self.basedir, "*")):
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass
        shutil.rmtree(self.basedir, ignore_errors=True)

    def _settings(self):
        return Settings(basedir=self.basedir)

    def _corrupt_files(self):
        return glob.glob(self.configfile + Settings.CORRUPT_SUFFIX + "*")

    ##~~ normal operation

    def test_valid_config_writes_last_good(self):
        _dump(self.configfile, GOOD_CONFIG)
        settings = self._settings()

        self.assertEqual("lastgoodkey", settings.get(["api", "key"]))
        self.assertEqual(GOOD_CONFIG, _load(self.lastgood))
        self.assertEqual([], self._corrupt_files())
        self.assertIsNone(settings.get_config_recovery())
        self.assertEqual(0o600, stat.S_IMODE(os.stat(self.lastgood).st_mode))

    def test_save_updates_last_good(self):
        _dump(self.configfile, GOOD_CONFIG)
        settings = self._settings()
        settings.set(["api", "key"], "changedkey")
        settings.save()

        self.assertEqual("changedkey", _load(self.lastgood)["api"]["key"])

    def test_unchanged_last_good_is_not_rewritten(self):
        _dump(self.configfile, GOOD_CONFIG)
        settings = self._settings()
        mtime = os.stat(self.lastgood).st_mtime_ns
        os.utime(self.lastgood, ns=(mtime - 10**9, mtime - 10**9))
        mtime = os.stat(self.lastgood).st_mtime_ns

        settings.load()
        self.assertEqual(mtime, os.stat(self.lastgood).st_mtime_ns)

    def test_fresh_basedir_starts_without_recovery(self):
        settings = self._settings()

        self.assertIsNone(settings.get_config_recovery())
        self.assertTrue(os.path.isfile(self.configfile))

    ##~~ failure cases

    @ddt.data(*sorted(BROKEN_CONTENTS.keys()))
    def test_broken_config_restored_from_last_good(self, case):
        raw, expected_cause = BROKEN_CONTENTS[case]
        _dump(self.lastgood, GOOD_CONFIG)
        _dump(self.master, MASTER_CONFIG)
        _dump(self.factory, FACTORY_CONFIG)
        _write(self.configfile, raw)

        settings = self._settings()

        self.assertEqual("lastgoodkey", settings.get(["api", "key"]))
        self.assertEqual(GOOD_CONFIG, _load(self.configfile))
        self.assertEqual(GOOD_CONFIG, _load(self.lastgood))

        corrupt = self._corrupt_files()
        self.assertEqual(1, len(corrupt))
        with io.open(corrupt[0], "rb") as f:
            self.assertEqual(raw, f.read())

        info = settings.get_config_recovery()
        self.assertEqual(Settings.RECOVERY_SOURCE_LAST_GOOD, info["source"])
        self.assertEqual(corrupt[0], info["corrupt_file"])
        if expected_cause:
            self.assertEqual(expected_cause, info["cause"])

    @unittest.skipIf(
        hasattr(os, "geteuid") and os.geteuid() == 0, "root can read anything"
    )
    def test_unreadable_config_restored(self):
        _dump(self.lastgood, GOOD_CONFIG)
        _dump(self.configfile, {"api": {"key": "secret"}})
        os.chmod(self.configfile, 0)

        settings = self._settings()

        self.assertEqual("lastgoodkey", settings.get(["api", "key"]))
        self.assertEqual(GOOD_CONFIG, _load(self.configfile))
        self.assertEqual(1, len(self._corrupt_files()))
        self.assertEqual("unreadable", settings.get_config_recovery()["cause"])

    def test_io_error_restored(self):
        _dump(self.lastgood, GOOD_CONFIG)
        _dump(self.configfile, GOOD_CONFIG)

        real_open = io.open

        def failing_open(file, mode="r", *args, **kwargs):
            if file == self.configfile and "r" in mode:
                raise OSError(5, "Input/output error")
            return real_open(file, mode, *args, **kwargs)

        with unittest.mock.patch("octoprint.settings.io.open", failing_open):
            settings = self._settings()

        self.assertEqual("lastgoodkey", settings.get(["api", "key"]))
        self.assertEqual("unreadable", settings.get_config_recovery()["cause"])

    def test_directory_instead_of_file_restored(self):
        _dump(self.lastgood, GOOD_CONFIG)
        os.mkdir(self.configfile)

        settings = self._settings()

        self.assertEqual("lastgoodkey", settings.get(["api", "key"]))
        self.assertTrue(os.path.isfile(self.configfile))
        self.assertTrue(os.path.isdir(self._corrupt_files()[0]))

    def test_missing_config_restored_from_backup(self):
        _dump(self.lastgood, GOOD_CONFIG)

        settings = self._settings()

        self.assertEqual("lastgoodkey", settings.get(["api", "key"]))
        info = settings.get_config_recovery()
        self.assertEqual("missing", info["cause"])
        self.assertIsNone(info["corrupt_file"])

    ##~~ order of sources

    def test_master_backup_used_if_last_good_missing(self):
        _dump(self.master, MASTER_CONFIG)
        _dump(self.factory, FACTORY_CONFIG)
        _write(self.configfile, b"[broken")

        settings = self._settings()

        self.assertEqual("masterkey", settings.get(["api", "key"]))
        self.assertEqual(
            Settings.RECOVERY_SOURCE_MASTER, settings.get_config_recovery()["source"]
        )
        # the restored config is the new last good
        self.assertEqual(MASTER_CONFIG, _load(self.lastgood))

    def test_master_backup_used_if_last_good_broken(self):
        _write(self.lastgood, b"\x00\x00")
        _dump(self.master, MASTER_CONFIG)
        _write(self.configfile, b"")

        settings = self._settings()

        self.assertEqual("masterkey", settings.get(["api", "key"]))

    def test_factory_used_if_no_backup(self):
        _write(self.lastgood, b"- not a dict\n")
        _write(self.master, b"{broken")
        _dump(self.factory, FACTORY_CONFIG)
        _write(self.configfile, b"\x00" * 64)

        settings = self._settings()

        self.assertEqual("factorykey", settings.get(["api", "key"]))
        self.assertEqual(
            Settings.RECOVERY_SOURCE_FACTORY, settings.get_config_recovery()["source"]
        )
        self.assertEqual(FACTORY_CONFIG, _load(self.configfile))
        # the factory file is only read
        self.assertEqual(FACTORY_CONFIG, _load(self.factory))

    def test_builtin_defaults_if_nothing_usable(self):
        _write(self.configfile, b"{broken")
        _write(self.master, b"{also broken")

        settings = self._settings()

        self.assertIsNotNone(settings.get(["api", "key"]))  # generated
        info = settings.get_config_recovery()
        self.assertEqual(Settings.RECOVERY_SOURCE_DEFAULTS, info["source"])
        self.assertEqual(1, len(self._corrupt_files()))

        # the backups are not replaced by the near-empty config we run with
        self.assertFalse(os.path.exists(self.lastgood))
        self.assertIsNone(settings.backup_master())
        with io.open(self.master, "rb") as f:
            self.assertEqual(b"{also broken", f.read())

    def test_recovery_never_raises_if_writes_fail(self):
        _dump(self.lastgood, GOOD_CONFIG)
        _write(self.configfile, b"[broken")

        with unittest.mock.patch.object(
            Settings, "_write_file_durably", side_effect=OSError("disk full")
        ):
            with unittest.mock.patch.object(
                Settings, "save", return_value=True
            ):  # api key generation
                settings = self._settings()

        self.assertEqual("lastgoodkey", settings.get(["api", "key"]))
        self.assertEqual(
            Settings.RECOVERY_SOURCE_LAST_GOOD, settings.get_config_recovery()["source"]
        )

    ##~~ backups are never overwritten by a broken config

    def test_last_good_not_overwritten_by_broken_config(self):
        _dump(self.configfile, GOOD_CONFIG)
        settings = self._settings()

        _write(self.configfile, b"server: [\n")
        settings.load()

        self.assertEqual(GOOD_CONFIG, _load(self.lastgood))
        self.assertEqual(GOOD_CONFIG, _load(self.configfile))

    def test_master_backup_written_from_valid_config(self):
        _dump(self.configfile, GOOD_CONFIG)
        settings = self._settings()

        self.assertEqual(self.master, settings.backup_master())
        self.assertEqual(GOOD_CONFIG, _load(self.master))

    def test_master_backup_not_overwritten_by_broken_config(self):
        _dump(self.configfile, GOOD_CONFIG)
        settings = self._settings()
        _dump(self.master, MASTER_CONFIG)

        _write(self.configfile, b"\x00" * 100)
        self.assertIsNone(settings.backup_master())
        self.assertEqual(MASTER_CONFIG, _load(self.master))

    ##~~ reporting: only logged, nothing persisted for a UI

    def test_recovery_is_logged_and_not_persisted(self):
        _dump(self.lastgood, GOOD_CONFIG)
        _write(self.configfile, b"")

        with self.assertLogs("octoprint.settings", level="ERROR") as logs:
            self._settings()

        output = "\n".join(logs.output)
        self.assertIn("cannot be used, restoring it", output)
        self.assertIn("the file is empty", output)
        self.assertIn("kept as", output)
        self.assertIn("Restored {} from the last_good_backup".format(self.configfile), output)
        self.assertEqual(
            [],
            [p for p in os.listdir(self.basedir) if p.endswith(".json")],
        )

        # next start: config is fine, nothing is reported again
        self.assertIsNone(self._settings().get_config_recovery())

    def test_broken_file_moved_aside_by_another_process(self):
        _dump(self.lastgood, GOOD_CONFIG)
        _write(self.configfile, b"[broken")
        real_rename = os.rename

        def rename_raced(src, dst):
            if src != self.configfile or Settings.CORRUPT_SUFFIX not in dst:
                return real_rename(src, dst)
            # the other process wins: it moves the broken file away first
            real_rename(src, dst + "-other")
            raise FileNotFoundError(2, "No such file or directory")

        with unittest.mock.patch("octoprint.settings.os.rename", rename_raced):
            settings = self._settings()

        self.assertEqual("lastgoodkey", settings.get(["api", "key"]))
        self.assertIsNone(settings.get_config_recovery()["corrupt_file"])
        self.assertEqual(GOOD_CONFIG, _load(self.configfile))
        self.assertEqual(1, len(self._corrupt_files()))

    def test_repeated_corruption_keeps_every_broken_file(self):
        _dump(self.lastgood, GOOD_CONFIG)
        _write(self.configfile, b"[one")
        settings = self._settings()
        _write(self.configfile, b"[two")
        settings.load()

        corrupt = sorted(self._corrupt_files())
        self.assertEqual(2, len(corrupt))
        contents = set()
        for path in corrupt:
            with io.open(path, "rb") as f:
                contents.add(f.read())
        self.assertEqual({b"[one", b"[two"}, contents)

