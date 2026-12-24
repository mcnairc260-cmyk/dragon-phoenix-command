"""The AEGIS client for agents.

    from aegis_sdk import Aegis

    with Aegis() as aegis, aegis.session("tidy the notes") as session:
        outcome = session.act("file.read", {"path": "notes.txt"})
        if outcome.ok:
            print(outcome.result["content"])
        else:
            print(outcome.explanation)

The client holds no rights. It only asks. AEGIS decides, and AEGIS runs the action in its own
executor. If AEGIS does not answer, nothing runs.
"""

from .client import Aegis, AegisError, AegisUnavailable, Outcome, Session
from .loop import Finished, run_agent
from .tools import ToolAnswer, Toolbox

__all__ = [
    "Aegis",
    "AegisError",
    "AegisUnavailable",
    "Finished",
    "Outcome",
    "Session",
    "ToolAnswer",
    "Toolbox",
    "run_agent",
]
__version__ = "0.1.0"
