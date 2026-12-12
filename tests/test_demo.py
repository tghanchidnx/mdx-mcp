"""The shipped demo must keep running and keep giving the right answer."""
import runpy
from pathlib import Path


def test_agent_flow_demo_answers_correctly(capsys):
    runpy.run_path(str(Path(__file__).resolve().parent.parent / "examples" / "agent_flow_demo.py"),
                   run_name="__main__")
    out = capsys.readouterr().out
    assert "unknown measure [Measures].[Overtime Hours]" in out
    assert "North Mill logged 12.5 overtime hours in Wk 05 (52.5 hours logged" in out
    assert "[r-parttime] UNRESOLVED" in out
    assert '"suggested_timeout_s": 240' in out
    assert "retried with timeout_s=240: cells returned" in out
