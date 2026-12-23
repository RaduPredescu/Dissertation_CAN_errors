"""A2A (Agent2Agent) support for the agents that opt in (vehicle, signals).

Server: `mount_a2a` adds an Agent Card (/.well-known/agent-card.json) and a JSON-RPC endpoint (/a2a) next to the agent's /v1 routes.
A skill is a plain function dict -> dict, the same one the /v1 route runs, so both protocols return the same data. The input travels
as one JSON data part (the skill id in the message metadata), the result as one JSON data artifact. A request the agent refuses
(bad input, no signal map) ends in REJECTED, an agent bug in FAILED; both carry {status, detail} like the HTTP error would.

Client: `call_skill` resolves the agent's card, checks the skill is offered, and sends the message. It never follows a URL named in
a card: the card says what the agent can do, the address always comes from our own configuration.

Tasks are short and synchronous (message/send returns the finished task). Nothing is streamed and no push notifications are used.
These agents sit behind network policies and are not reachable from outside the cluster, so the card declares no authentication.
"""
from __future__ import annotations
import asyncio
import logging
import os
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable

import httpx
from a2a.client import A2ACardResolver, A2AClientError, ClientConfig, ClientFactory
from a2a.helpers import new_data_part, new_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import add_a2a_routes_to_fastapi, create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import TaskStore, TaskUpdater
from a2a.types import (AgentCapabilities, AgentCard, AgentInterface, AgentSkill, Message, Role, SendMessageConfiguration,
                       SendMessageRequest, Task, TaskState, TaskStatus)
from a2a.utils.constants import PROTOCOL_VERSION_1_0, TransportProtocol
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from google.protobuf.json_format import MessageToDict
from pydantic import ValidationError

log = logging.getLogger('a2a')
RPC_PATH = '/a2a'
JSON = 'application/json'
MAX_STORED_TASKS = 32
CARD_TTL_S = 300.0


def plain(value: Any) -> Any:
    """Protobuf Struct stores every number as a double; hand whole numbers back as ints so models and DBC lookups see what was sent."""
    if isinstance(value, float) and value.is_integer() and abs(value) < 2 ** 53:
        return int(value)
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    return value


# ---- server -------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Skill:
    id: str
    name: str
    description: str
    handler: Callable[[dict], dict]
    tags: tuple[str, ...] = ()
    examples: tuple[str, ...] = ()


class BoundedTaskStore(TaskStore):
    """Keeps only the most recent tasks. Results can be large (they are candump analyses), and nobody polls these tasks later."""

    def __init__(self, limit: int = MAX_STORED_TASKS):
        self.limit, self._tasks = limit, OrderedDict()

    async def save(self, task, context) -> None:
        self._tasks[task.id] = task
        self._tasks.move_to_end(task.id)
        while len(self._tasks) > self.limit:
            self._tasks.popitem(last=False)

    async def get(self, task_id, context):
        return self._tasks.get(task_id)

    async def list(self, params, context):
        from a2a.types import ListTasksResponse
        return ListTasksResponse()

    async def delete(self, task_id, context) -> None:
        self._tasks.pop(task_id, None)


def _error_message(status: int, detail: str) -> Message:
    return new_message(parts=[new_text_part(detail), new_data_part({'status': status, 'detail': detail}, JSON)])


class _SkillExecutor(AgentExecutor):
    def __init__(self, skills: dict[str, Skill]):
        self.skills = skills

    def _parse(self, message: Message) -> tuple[Skill, dict]:
        meta = MessageToDict(message.metadata) if message.HasField('metadata') else {}
        wanted = meta.get('skill')
        if wanted is None and len(self.skills) == 1:
            wanted = next(iter(self.skills))
        if wanted not in self.skills:
            raise HTTPException(status_code=422, detail=f'name one of the skills in the message metadata ("skill"): {", ".join(self.skills)}')
        data = [MessageToDict(p.data) for p in message.parts if p.HasField('data')]
        if len(data) != 1 or not isinstance(data[0], dict):
            raise HTTPException(status_code=422, detail='send the input as exactly one JSON object in a data part')
        return self.skills[wanted], plain(data[0])

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        # No history is kept on the task: the input can be a 2 MB candump and nobody reads it back.
        await event_queue.enqueue_event(Task(id=context.task_id, context_id=context.context_id, status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED)))
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.start_work()
        try:
            skill, data = self._parse(context.message)
            result = await asyncio.to_thread(skill.handler, data)  # handlers are blocking; keep the event loop free
            await updater.add_artifact([new_data_part(jsonable_encoder(result), JSON)], name='result')
            await updater.complete()
        except HTTPException as exc:  # the agent's own refusals and upstream failures, worded for the caller
            state = TaskState.TASK_STATE_REJECTED if 400 <= exc.status_code < 500 else TaskState.TASK_STATE_FAILED
            await updater.update_status(state, _error_message(exc.status_code, str(exc.detail)))
        except ValidationError as exc:
            first = exc.errors()[0] if exc.errors() else {}
            await updater.update_status(TaskState.TASK_STATE_REJECTED,
                                        _error_message(422, f'invalid input: {".".join(str(x) for x in first.get("loc", ()))}: {first.get("msg", "")}'))
        except Exception:
            log.exception('a2a skill crashed')
            await updater.failed(_error_message(500, 'internal error'))  # details stay in the pod log

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()


def build_card(name: str, description: str, url: str, skills: list[Skill]) -> AgentCard:
    return AgentCard(
        name=name, description=description, version='1.0.0',
        supported_interfaces=[AgentInterface(url=url, protocol_binding=TransportProtocol.JSONRPC, protocol_version=PROTOCOL_VERSION_1_0)],
        capabilities=AgentCapabilities(streaming=False, push_notifications=False),
        default_input_modes=[JSON], default_output_modes=[JSON],
        skills=[AgentSkill(id=s.id, name=s.name, description=s.description, tags=list(s.tags), examples=list(s.examples),
                           input_modes=[JSON], output_modes=[JSON]) for s in skills])


def mount_a2a(app, *, role: str, description: str, skills: list[Skill], url: str | None = None) -> AgentCard:
    """Serve the agent's skills over A2A. `url` is the address written into the card (A2A_URL, default the in-cluster Service name)."""
    port = os.environ.get('PORT', '8080')
    url = url or os.environ.get('A2A_URL') or f'http://{role}.agent-{role}.svc.cluster.local:{port}{RPC_PATH}'
    card = build_card(f'candiag-{role}', description, url, skills)
    handler = DefaultRequestHandler(agent_executor=_SkillExecutor({s.id: s for s in skills}), task_store=BoundedTaskStore(), agent_card=card)
    add_a2a_routes_to_fastapi(app, agent_card_routes=create_agent_card_routes(card), jsonrpc_routes=create_jsonrpc_routes(handler, rpc_url=RPC_PATH))
    return card


# ---- client -------------------------------------------------------------------------------------------------------
class A2AError(RuntimeError):
    def __init__(self, status: int | None, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


class SyncToAsyncTransport(httpx.AsyncBaseTransport):
    """Lets the async A2A client use the synchronous transport that tests inject, so in-process routing serves both protocols."""

    def __init__(self, sync: httpx.BaseTransport):
        self.sync = sync

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        response = self.sync.handle_request(httpx.Request(request.method, request.url, headers=request.headers, content=body))
        response.read()
        return httpx.Response(response.status_code, headers=response.headers, content=response.content, request=request)


class CardCache:
    def __init__(self, ttl_s: float = CARD_TTL_S):
        self.ttl_s, self._cards = ttl_s, {}

    def get(self, base: str) -> AgentCard | None:
        hit = self._cards.get(base)
        return hit[1] if hit and time.monotonic() - hit[0] < self.ttl_s else None

    def put(self, base: str, card: AgentCard) -> None:
        self._cards[base] = (time.monotonic(), card)

    def drop(self, base: str) -> None:
        self._cards.pop(base, None)


def _error_from(task: Task) -> A2AError:
    msg = task.status.message if task.status.HasField('message') else None
    for part in (msg.parts if msg else ()):
        if part.HasField('data'):
            d = MessageToDict(part.data)
            if isinstance(d, dict) and 'detail' in d:
                return A2AError(int(d.get('status') or 500), str(d['detail']))
    text = ' '.join(p.text for p in (msg.parts if msg else ()) if p.text)
    return A2AError(422 if task.status.state == TaskState.TASK_STATE_REJECTED else 500, text or TaskState.Name(task.status.state))


async def call_skill(base_url: str, skill: str, payload: dict, *, timeout_s: float = 60.0, transport: httpx.AsyncBaseTransport | None = None,
                     cards: CardCache | None = None, request_id: str | None = None) -> dict:
    base = base_url.rstrip('/')
    try:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport, headers={'x-request-id': request_id} if request_id else None) as http:
            card = cards.get(base) if cards else None
            if card is None:
                card = await A2ACardResolver(http, base).get_agent_card()
                if cards:
                    cards.put(base, card)
            if skill not in {s.id for s in card.skills}:
                raise A2AError(404, f'the agent does not offer the skill {skill!r}')
            pinned = AgentCard()
            pinned.CopyFrom(card)
            for iface in pinned.supported_interfaces:  # never follow an address that a card names
                iface.url = f'{base}{RPC_PATH}'
            client = ClientFactory(ClientConfig(streaming=False, httpx_client=http, supported_protocol_bindings=[TransportProtocol.JSONRPC])).create(pinned)
            request = SendMessageRequest(
                message=Message(message_id=uuid.uuid4().hex, role=Role.ROLE_USER, parts=[new_data_part(jsonable_encoder(payload), JSON)],
                                metadata={'skill': skill}),
                configuration=SendMessageConfiguration(accepted_output_modes=[JSON]))
            task = None
            async for event in client.send_message(request):
                if event.HasField('task'):
                    task = event.task
                elif event.HasField('message'):
                    raise A2AError(502, 'the agent answered with a message instead of a task')
    except A2AError:
        raise
    except (A2AClientError, httpx.HTTPError, ValueError) as exc:
        if cards:
            cards.drop(base)
        raise A2AError(None, f'unreachable: {str(exc)[:200]}') from exc
    if task is None:
        raise A2AError(502, 'the agent returned no task')
    if task.status.state != TaskState.TASK_STATE_COMPLETED:
        raise _error_from(task) if task.status.state in (TaskState.TASK_STATE_REJECTED, TaskState.TASK_STATE_FAILED) \
            else A2AError(502, f'unexpected task state {TaskState.Name(task.status.state)}')
    for art in task.artifacts:
        for part in art.parts:
            if part.HasField('data'):
                out = plain(MessageToDict(part.data))
                if isinstance(out, dict):
                    return out
    raise A2AError(502, 'the task completed without a result')


def call_skill_sync(*args, **kwargs) -> dict:
    """For the orchestrator's worker threads, which have no running event loop."""
    return asyncio.run(call_skill(*args, **kwargs))
