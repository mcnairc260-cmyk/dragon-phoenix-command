"""An agent with a real model. Every model call and every tool call goes through AEGIS.

    python governed_agent.py "Read notes.txt and write a short summary to summary.txt"

It needs AEGIS_URL and AEGIS_TOKEN. It uses the provider and the model that a person registered for
this agent. The key of the model provider is not here: only the executor of AEGIS has it.
"""

from __future__ import annotations

import argparse
import sys

from aegis_sdk import Aegis, AegisError, AegisUnavailable, run_agent
from aegis_sdk.tools import DEFAULT_TOOLS


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("task", help="what the agent must do")
    parser.add_argument("--provider", help="use another provider than the registered one")
    parser.add_argument("--model", help="use another model than the registered one")
    parser.add_argument("--tools", nargs="+", default=list(DEFAULT_TOOLS), metavar="ACTION")
    parser.add_argument("--max-turns", type=int, default=20)
    parser.add_argument("--wait", type=float, default=300, help="seconds to wait for a person")
    options = parser.parse_args(arguments)
    try:
        with Aegis() as aegis, aegis.session(options.task[:100]) as session:
            done = run_agent(
                session,
                options.task,
                provider=options.provider,
                model=options.model,
                actions=tuple(options.tools),
                max_turns=options.max_turns,
                wait=options.wait,
                say=lambda text: print(text, flush=True),
            )
    except (AegisError, AegisUnavailable, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"\nEnd: {done.reason}. Turns: {done.turns}. Actions: {len(done.outcomes)}.")
    if done.reason != "DONE":
        print(done.text, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
