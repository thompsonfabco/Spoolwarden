"""tools/testenv.ps1 read as text: the two defects fixed here need Windows to show at run time (no py launcher on PATH;
two cold-cache runs at once), so the source is held to what fixes them."""
import re
from pathlib import Path

PS1 = Path(__file__).resolve().parents[2] / "tools" / "testenv.ps1"     # the script under test, read as text


def test_the_python_command_stays_an_array_when_only_python_exists():
    """`$x = if (...) { @("py", "-3") } else { @("python") }` unrolls the one-element array to a string, so $python[0] is
    its first letter. The whole if-expression sits in @()."""
    text = PS1.read_text(encoding="utf-8")
    assert re.search(r'^\$python = @\(if \(Get-Command py\b.*\}\)', text, re.M), "the if-expression is not wrapped in @()"
    assert not re.search(r'^\$python = if ', text, re.M)


def test_the_venv_build_is_serialised_per_hash_and_checked_again_inside():
    text = PS1.read_text(encoding="utf-8")
    take = text.index("System.Threading.Mutex")
    wait = text.index(".WaitOne()")
    again = text.index('if (-not (Test-Path (Join-Path $venv ".done"))) {', wait)
    remove = text.index("Remove-Item -Recurse -Force $venv", wait)
    done = text.index('New-Item -ItemType File (Join-Path $venv ".done")', wait)
    assert take < wait < again < remove < done                       # lock, wait, look again, only then clear and build, .done last
    assert 'spoolwarden-testenv-$hash' in text and "ReleaseMutex()" in text and "AbandonedMutexException" in text
    assert text.index("ReleaseMutex()") > done
