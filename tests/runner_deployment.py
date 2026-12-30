"""Deploy a fresh copy of the same Python modules Zotero loads for a job."""

from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory


CONTENT = Path(__file__).resolve().parents[1] / "addon" / "content"
PYTHON = CONTENT / "python"
RUNNER = PYTHON / "ztf_babeldoc_runner.py"


def deploy_runner(case, directory: Path, runner: Path = RUNNER) -> Path:
    """Use the real deployment list and avoid stale files from previous tests."""
    source = (CONTENT / "modules" / "runner.js").read_text(encoding="utf-8")
    block = re.search(r"var pythonHelpers = \[(.*?)\];", source, re.S)
    if not block:
        raise AssertionError("Cannot find the Python deployment list in runner.js")
    names = re.findall(r'^\s*\["(ztf_\w+\.py)"', block[1], re.M)
    expected = {p.name for p in PYTHON.glob("*.py")} - {RUNNER.name}
    if not names or set(names) != expected or len(names) != len(expected):
        raise AssertionError("Python deployment list differs from the XPI module directory")
    tmp = TemporaryDirectory(prefix="deployed-", dir=directory)
    case.addClassCleanup(tmp.cleanup)
    target = Path(tmp.name)
    shutil.copyfile(runner, target / runner.name)
    for name in names:
        shutil.copyfile(PYTHON / name, target / name)
    return target / runner.name
