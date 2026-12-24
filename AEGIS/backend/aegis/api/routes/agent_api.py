"""The door for agents.

An agent signs in with its own token. It can ask for actions and read its own results. It cannot
see other agents, policies, approvals of people, or the audit log, and it cannot change anything
about its own rights.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Depends, Request, Response

from aegis.api import schemas as s
from aegis.api.deps import AgentCaller, Svc, identify_agent
from aegis.api.services import Services
from aegis.core.actions import ACTION_SPECS
from aegis.db.models import Agent, AgentCredential, AgentSession, SystemState
from aegis.errors import ConflictError
from aegis.services import agent_sessions
from aegis.services.gateway import Caller, Submission

router = APIRouter(tags=["Agent API"])


async def in_agent_thread[T](request: Request, work: Callable[[], T]) -> T:
    """Run the work of agents in their own small group of threads.

    Agents can fill this group. People use another one, so a busy agent can never keep a person
    away from the emergency stop.
    """
    return await anyio.to_thread.run_sync(work, limiter=request.app.state.agent_threads)


async def _caller(request: Request, svc: Svc) -> AgentCaller:
    return await in_agent_thread(request, lambda: identify_agent(request, svc))


Asking = Annotated[AgentCaller, Depends(_caller)]


def _load(svc: Services, session: Any, caller: AgentCaller) -> tuple[Agent, AgentCredential]:
    return (
        session.get_one(Agent, caller.agent_id),
        session.get_one(AgentCredential, caller.credential_id),
    )


@router.get("/me")
async def who_am_i(request: Request, caller: Asking, svc: Svc) -> s.AgentMeOut:
    def work() -> s.AgentMeOut:
        with svc.db.begin() as session:
            agent, credential = _load(svc, session, caller)
            return s.AgentMeOut(
                agent_id=agent.id,
                name=agent.name,
                mode=agent.mode,
                status=agent.status,
                authorized_actions=agent.authorized_actions,
                permitted_resources=agent.permitted_resources,
                token_scopes=credential.scopes,
                stopped=session.get_one(SystemState, 1).stopped,
            )

    return await in_agent_thread(request, work)


@router.get("/action-types")
async def action_types(caller: Asking) -> list[s.ActionTypeOut]:
    """All action types with the exact shape of their parameters."""
    return [
        s.ActionTypeOut(
            type=spec.type.value,
            label=spec.label,
            can_run=spec.adapter,
            side_effect=spec.side_effect,
            outbound=spec.outbound,
            params_schema=spec.params_model.model_json_schema(),
        )
        for spec in ACTION_SPECS.values()
    ]


def _session_view(row: AgentSession) -> s.AgentSessionOut:
    return s.AgentSessionOut(
        session_id=row.id, status=row.status, flags=row.flags, started_at=row.started_at
    )


@router.post("/sessions", status_code=201)
async def start_session(
    body: s.SessionStartIn, request: Request, caller: Asking, svc: Svc
) -> s.AgentSessionOut:
    def work() -> s.AgentSessionOut:
        with svc.db.begin() as session:
            agent, credential = _load(svc, session, caller)
            if agent.mode != "ENFORCED":
                raise ConflictError(
                    "This agent is registered as OBSERVED. It can only send observations.",
                    code="AGENT_OBSERVED",
                )
            return _session_view(
                agent_sessions.start(session, svc.audit, agent, credential, body.label)
            )

    return await in_agent_thread(request, work)


@router.get("/sessions/{session_id}")
async def read_session(
    session_id: str, request: Request, caller: Asking, svc: Svc
) -> s.AgentSessionOut:
    def work() -> s.AgentSessionOut:
        with svc.db.begin() as session:
            _, credential = _load(svc, session, caller)
            return _session_view(agent_sessions.mine(session, credential, session_id))

    return await in_agent_thread(request, work)


@router.post("/sessions/{session_id}/end")
async def end_session(
    session_id: str, request: Request, caller: Asking, svc: Svc
) -> s.AgentSessionOut:
    def work() -> s.AgentSessionOut:
        with svc.db.begin() as session:
            agent, credential = _load(svc, session, caller)
            return _session_view(
                agent_sessions.finish(session, svc.audit, agent, credential, session_id)
            )

    return await in_agent_thread(request, work)


_STATUS = {"PENDING_APPROVAL": 202, "EXECUTING": 202, "DENIED": 403}


@router.post(
    "/actions",
    responses={
        202: {"model": s.ActionView, "description": "A person must decide, or it still runs."},
        403: {"model": s.ActionView, "description": "AEGIS blocked the action."},
    },
)
async def request_action(
    body: s.ActionIn, request: Request, response: Response, caller: Asking, svc: Svc
) -> s.ActionView:
    """Ask for one action.

    AEGIS decides first. If the answer is yes, it runs the action and returns the result. If a
    person must approve it, the answer is 202: ask again with ``GET /actions/{id}``.
    """
    view = await in_agent_thread(
        request,
        lambda: svc.gateway.submit(
            Caller(caller.agent_id, caller.credential_id), Submission(**body.model_dump())
        ),
    )
    response.status_code = _STATUS.get(view["status"], 200)
    return s.ActionView.model_validate(view)


@router.get("/actions/{action_id}")
async def read_action(action_id: str, request: Request, caller: Asking, svc: Svc) -> s.ActionView:
    view = await in_agent_thread(
        request,
        lambda: svc.gateway.get(Caller(caller.agent_id, caller.credential_id), action_id),
    )
    return s.ActionView.model_validate(view)


@router.post("/observations", status_code=201)
async def report(body: s.ObservationIn, request: Request, caller: Asking, svc: Svc) -> s.Done:
    """Tell AEGIS about something that already happened somewhere else.

    AEGIS did not check it and could not stop it. The record says so.
    """

    def work() -> s.Done:
        with svc.db.begin() as session:
            agent, _ = _load(svc, session, caller)
            agent_sessions.observe(session, svc.audit, agent, **body.model_dump())
        return s.Done()

    return await in_agent_thread(request, work)
