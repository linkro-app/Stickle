import os
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

# Qt tests run without a display, locally and in CI.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# On Windows the tests' files go to a folder of their own, which can be left
# out of virus scanning without leaving out the whole temporary folder.
# tmp_path, tempfile and the processes the tests start all follow it.
if sys.platform == "win32" and (local := os.environ.get("LOCALAPPDATA")):
    _scratch = Path(local) / "stickle-test-tmp"
    _scratch.mkdir(exist_ok=True)
    os.environ["TMP"] = os.environ["TEMP"] = tempfile.tempdir = str(_scratch)


@pytest.fixture(autouse=True)
def secret_taken_back() -> Iterator[None]:
    """A secret copied is taken back after each test, as Stickle does when it
    ends: left on the clipboard, it crashes the tests' process at its end."""
    yield
    from stickle.platform.clipboard import take_back_secret

    take_back_secret()


def _asked_unexpectedly(*_args: object) -> bool:
    pytest.fail("a recovery key shown was left without being kept: the question was not expected")


@pytest.fixture(autouse=True)
def no_question_unanswered(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leaving a recovery key shown asks first, in a window of its own that would
    wait for an answer for ever here: a test that goes there answers it itself."""
    monkeypatch.setattr("stickle.app.recovery_key_dialog.ask_without_it", _asked_unexpectedly)


@pytest.fixture(autouse=True)
def connection_not_metered(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whether the connection is metered, told by hand in each test (as not, unless
    a test tells otherwise): never by the system the tests run on."""
    from stickle.app import metered

    monkeypatch.setattr(metered, "SYSTEM", False)
    monkeypatch.setattr(metered, "_shared", None)
