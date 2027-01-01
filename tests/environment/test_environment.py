"""Tests for octoprint.environment.EnvironmentDetector (SW-5257)."""

import logging
from unittest import mock

import pytest

from octoprint.environment import EnvironmentDetector


class _EnvPlugin(object):
    """Minimal EnvironmentDetectionPlugin stand-in.

    Without ``initialized=True`` it lacks the metadata the plugin
    manager injects (``_identifier``, ``_plugin_version``), like a
    plugin whose environment is requested during an early log rollover.
    """

    def __init__(self, identifier=None, data=None, error=None):
        if identifier is not None:
            self._identifier = identifier
            self._plugin_version = "1.0.0"
        self._data = data
        self._error = error
        self.calls = 0
        self.notified = []

    def get_additional_environment(self):
        self.calls += 1
        if self._error is not None:
            raise self._error
        return dict(version=self._plugin_version, **(self._data or {}))

    def on_environment_detected(self, environment):
        if self._error is not None:
            raise self._error
        self.notified.append(environment)


def _detector(*plugins):
    plugin_manager = mock.MagicMock()
    plugin_manager.get_implementations.return_value = list(plugins)
    return EnvironmentDetector(plugin_manager)


def _errors(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_plugin_not_initialized_is_skipped(caplog):
    early = _EnvPlugin()  # no _identifier / _plugin_version injected yet
    detector = _detector(early)

    with caplog.at_level(logging.DEBUG, logger="octoprint.environment"):
        environment = detector.run_detection()

    assert early.calls == 0
    assert early.notified == []
    assert "plugins" not in environment
    assert {"os", "python", "hardware"} <= set(environment)
    assert _errors(caplog) == []


def test_early_rollover_logs_environment_without_errors(caplog):
    """Log rollover before plugin init: no ERROR, no KeyError 'python'."""
    detector = _detector(_EnvPlugin())

    with caplog.at_level(logging.INFO, logger="octoprint.environment"):
        detector.log_detected_environment()

    assert _errors(caplog) == []
    assert any("Detected environment is Python" in r.message for r in caplog.records)


def test_refresh_after_initialization_adds_plugin_data():
    plugin = _EnvPlugin()
    detector = _detector(plugin)

    assert "plugins" not in detector.environment

    # plugin manager injects metadata during initialize_implementations
    plugin._identifier = "findmymrbeam"
    plugin._plugin_version = "1.2.3"
    detector.run_detection()

    assert detector.environment["plugins"] == {"findmymrbeam": {"version": "1.2.3"}}
    assert len(plugin.notified) == 1


def test_failing_plugin_logs_single_error_and_keeps_other_data(caplog):
    good = _EnvPlugin("good", data={"foo": "bar"})
    bad = _EnvPlugin("bad", error=AttributeError("boom"))
    detector = _detector(bad, good)

    with caplog.at_level(logging.INFO, logger="octoprint.environment"):
        environment = detector.run_detection(notify_plugins=False)
        detector.log_detected_environment()

    errors = _errors(caplog)
    assert len(errors) == 1
    assert "plugin bad" in errors[0].getMessage()
    assert {"os", "python", "hardware"} <= set(environment)
    assert environment["plugins"] == {"good": {"version": "1.0.0", "foo": "bar"}}


def test_unexpected_error_does_not_wipe_cache(caplog):
    detector = _detector(_EnvPlugin("good"))

    with mock.patch.object(
        detector, "_detect_from_plugins", side_effect=RuntimeError("boom")
    ), caplog.at_level(logging.INFO, logger="octoprint.environment"):
        environment = detector.run_detection(notify_plugins=False)
        detector.log_detected_environment()

    assert {"os", "python", "hardware"} <= set(environment)
    assert {"os", "python", "hardware"} <= set(detector.environment)
    errors = _errors(caplog)
    assert len(errors) == 1
    assert errors[0].getMessage() == "Unexpected error while detecting environment"


def test_format_survives_missing_sections():
    detector = _detector()
    detector._cache = {}

    assert detector._format().startswith(
        "Detected environment is Python unknown under Unknown (unknown)."
    )


@pytest.mark.parametrize("initialized", [True, False])
def test_notify_plugins_uses_safe_identifier(caplog, initialized):
    plugin = _EnvPlugin("bad" if initialized else None, error=ValueError("boom"))
    detector = _detector(plugin)
    detector._cache = {"os": {}, "python": {}, "hardware": {}}

    with caplog.at_level(logging.DEBUG, logger="octoprint.environment"):
        detector.notify_plugins()

    errors = _errors(caplog)
    if initialized:
        assert len(errors) == 1
        assert "plugin bad" in errors[0].getMessage()
    else:
        assert errors == []
