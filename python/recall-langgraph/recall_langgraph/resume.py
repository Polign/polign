"""One resumed agent, and the hooks that put it into a LangGraph graph."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
from collections.abc import Mapping, Sequence
from typing import Any

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    ChatMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.runnables import RunnableLambda
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langchain_core.tools import BaseTool
from polign_recall import (Action, ActionEnd, Client, Output, Pointer, ReconcileReport, ResumeContext, ResumedAgent,
                           RecallError, RolledBack, WorkingState)

from .durable import KEY_ARG, DurableTool, Resolver, takes_key, tool_turn_id, wrap

#: What the briefing says after a rollback the records show nothing for.
CAUGHT_UP_NOTHING = ("This process was restored from an earlier point. Its records are ahead of it, "
                     "but nothing new was found in them.")

#: The id of the briefing message ``briefing_node`` adds to the state. The
#: recorder skips it, so the briefing never becomes a turn of its own.
BRIEFING_ID = "recall-briefing"


class RecallResume:
    """Resumes one agent from its Recall records and keeps them current.

    Resuming takes the agent's lease and reads back the context to start
    from: its working state, pointers to its work, relevant memories, and its
    most recent turns, within ``token_budget``. ``briefing`` is that context
    as one text for the model. The first use opens it; call ``open`` (or
    ``aopen``) yourself to resume at a point you choose.

    Old messages are not replayed into the state: the briefing already
    carries the recent turns as text, and a replayed tool result without its
    matching call would be refused by the model API. Your checkpointer keeps
    working as usual. On a new thread id the resumed run starts from the
    briefing alone; on the old thread id the checkpointer restores the old
    messages too, and nothing is recorded twice: each turn keeps its message
    id, so the first recording after a resume skips every restored message up
    to the last one the records already have.

    For ``create_react_agent``, pass ``pre_model_hook`` and
    ``post_model_hook``. For your own StateGraph, call ``with_briefing`` on the
    messages you send the model (or add ``briefing_node``), and add
    ``record_node`` where new messages land.

    Wrap the tools that touch the world with ``durable``: each call is then
    recorded as an action before it runs and closed when it returns, and the
    first briefing after a crash comes only once the calls it interrupted are
    settled. ``resolver`` checks the external ones (see ``durable``).

    A process restored from an earlier snapshot finds its records ahead of
    it. The first write that says so (``polign_recall.RolledBack``) is caught
    here: the agent catches up, the briefing gains what happened meanwhile,
    and the write is made again. Tool calls the model chose before it could
    read that are not run; see ``durable`` and ``caught_up``.

    ``client`` is a ``polign_recall.Client`` opened with ``agent=True``. When
    it is left out, one is opened with ``backend``, ``backend_url`` and
    ``backend_key`` (the same three names as ``recall -backend``, ``-url`` and
    ``-key``; ``local_dir`` is the short spelling of a local directory) and
    ``env``, and closed on release. With none of them the ``recall`` binary
    resolves the database: the environment, the saved setup, or a local
    database it runs itself. Release on a clean shutdown (``release``, ``arelease``, or a
    ``with`` block) so the next process can resume at once instead of waiting
    for the lease to expire.
    """

    def __init__(
        self,
        agent_id: str,
        *,
        client: Client | None = None,
        token_budget: int | None = None,
        lease_ttl: float | None = None,
        holder: str | None = None,
        output_threshold: int | None = None,
        local_dir: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
        resolver: Resolver | None = None,
        backend: str | None = None,
        backend_url: str | os.PathLike[str] | None = None,
        backend_key: str | None = None,
    ) -> None:
        database = {"backend": backend, "backend_url": backend_url, "backend_key": backend_key}
        if client is not None and (local_dir is not None or env is not None or any(v is not None for v in database.values())):
            raise ValueError("local_dir, env, backend, backend_url and backend_key open a client; do not pass them with client")
        if local_dir is not None and (backend not in (None, "local") or backend_url is not None or backend_key is not None):
            raise ValueError("local_dir keeps the records in the local backend; do not pass backend, backend_url or backend_key with it")
        self.agent_id = agent_id
        self._client = client
        self._owns_client = client is None
        self._client_options: dict[str, Any] = {"local_dir": local_dir, "env": env}
        self._client_options.update({k: v for k, v in database.items() if v is not None})
        self._resume_options: dict[str, Any] = {
            "token_budget": token_budget,
            "lease_ttl": lease_ttl,
            "holder": holder,
            "output_threshold": output_threshold,
        }
        self._agent: ResumedAgent | None = None
        self._released = False
        self._open_lock = threading.Lock()
        # Serializes recording, so the pre and post hooks of parallel branches
        # cannot record the same message twice.
        self._record_lock = threading.Lock()
        self._recorded: set[str] = set()
        self._seeded = False
        # Tool calls whose result a durable tool already recorded as a turn.
        self._tool_turns: set[str] = set()
        self._durable: dict[str, DurableTool] = {}
        self._resolver = resolver
        self._settle_lock = threading.Lock()
        self._settled: ReconcileReport | None = None
        # What catching up after a rollback returned, oldest first, and
        # whether the model has been given the newest of it yet.
        self._catch_up_lock = threading.Lock()
        self._caught_up: list[str] = []
        self._catch_up_unread = False
        self._briefing_given = False

    # Lifecycle.

    def open(self) -> RecallResume:
        """Resume the agent, once. Raises ``polign_recall.RecallError`` with
        code "lease_held" while another process holds it."""
        with self._open_lock:
            if self._released:
                raise RuntimeError("this resume was released; create a new one to resume again")
            if self._agent is not None:
                return self
            if self._client is None:
                self._client = Client(agent=True, **self._client_options)
            try:
                self._agent = self._client.resume(self.agent_id, **self._resume_options)
            except BaseException:
                if self._owns_client:
                    self._client.close()
                    self._client = None
                raise
            return self

    async def aopen(self) -> RecallResume:
        return await asyncio.to_thread(self.open)

    def release(self) -> None:
        """Hand the lease over and, if this object opened its own client,
        close it. Safe to call more than once."""
        with self._open_lock:
            if self._released:
                return
            self._released = True
            agent, client = self._agent, self._client
            self._agent = None
        try:
            if agent is not None:
                agent.release()
        finally:
            if self._owns_client and client is not None:
                client.close()

    async def arelease(self) -> None:
        await asyncio.to_thread(self.release)

    def __enter__(self) -> RecallResume:
        return self.open()

    def __exit__(self, *exc: object) -> None:
        self.release()

    async def __aenter__(self) -> RecallResume:
        return await self.aopen()

    async def __aexit__(self, *exc: object) -> None:
        await self.arelease()

    @property
    def agent(self) -> ResumedAgent:
        """The resumed agent, for the calls this class does not wrap. Opens it
        on first use."""
        if self._agent is None:
            self.open()
        assert self._agent is not None
        return self._agent

    @property
    def context(self) -> ResumeContext:
        """What the resume returned."""
        return self.agent.context

    @property
    def briefing(self) -> str:
        """The resume context as one text for the model. Reading it settles
        the actions a crash left open first, so the model is never briefed
        on a call that could have been settled without it."""
        self.settle()
        with self._catch_up_lock:
            return "\n\n".join([self.context.briefing, *self._caught_up])

    # Rollbacks.

    @property
    def caught_up(self) -> list[str]:
        """What the agent read each time it caught up after finding its
        records ahead of it, oldest first. Empty for a process that was never
        rolled back. The briefing carries the same text."""
        with self._catch_up_lock:
            return list(self._caught_up)

    def rolled_back(self, exc: RolledBack) -> str:
        """Catch up after a write was refused because the records are ahead
        of this process, and return what happened meanwhile as text for the
        model. Writes made through this class call it themselves. Several
        writes refused for the same rollback catch up once."""
        with self._catch_up_lock:
            agent = self.agent
            # Another thread's refused write may have caught up already: the
            # agent is then no longer where this write was made from.
            if exc.at is None or agent.position == exc.at or not self._caught_up:
                report = agent.catch_up(self._resume_options.get("token_budget"))
                self._caught_up.append(report.briefing or CAUGHT_UP_NOTHING)
                # Only a graph that briefs its model has a point at which the
                # model reads this; without one, holding tool calls back until
                # then would hold them forever.
                self._catch_up_unread = self._briefing_given
            return self._caught_up[-1]

    def unread_catch_up(self) -> str | None:
        """What the agent caught up on that the model has not been briefed
        on yet, or None. Durable tools do not run while there is some: the
        model chose those calls without knowing what had already happened."""
        with self._catch_up_lock:
            return self._caught_up[-1] if self._catch_up_unread else None

    def write(self, fn: Any) -> Any:
        """Run a write to the agent's records. If the records turn out to be
        ahead of this process, catch up and make the write again."""
        try:
            return fn()
        except RolledBack as exc:
            self.rolled_back(exc)
            return fn()

    # Actions.

    def durable(self, tools: Sequence[BaseTool], classes: Mapping[str, str] | None = None) -> list[BaseTool]:
        """Wrap tools so each call is recorded as a Recall action. Give the
        wrapped tools to the graph in place of the originals.

        Every tool needs a class, from ``classes`` (tool name to class) or the
        tool's ``metadata["recall_class"]``; an unclassified tool raises
        ValueError rather than getting a guess:

        - "pure": reads only. Interrupted, it is simply not counted.
        - "idempotent": running it again with the same key does nothing more.
          Interrupted, it is run again with the original key before the next
          briefing.
        - "external": could happen twice (send, post, charge, delete).
          Interrupted, it goes to ``resolver``, which should check the outside
          system and return ``ActionEnd("done")`` or ``ActionEnd("failed")``,
          or None when it cannot tell. Without a resolver, or when it cannot
          tell, the call stays at the top of the briefing as one to check
          before repeating. If the graph makes the same call again (a
          checkpointed graph replaying its tool node), it goes to ``resolver``
          too, and is not run unless that says it did not happen.

        A tool with an ``idempotency_key`` argument, of any class, gets the
        action's key in it; annotate that argument ``InjectedToolArg``. Pass
        it to the outside system: an idempotent tool uses it to drop
        repeats, an external one records it so ``resolver`` can find the
        call by key.
        """
        wrapped = wrap(self, tools, classes)
        for tool in wrapped:
            self._durable[tool.name] = tool
        return list(wrapped)

    def open_actions(self) -> list[Action]:
        """Tool calls still open: begun and never ended, or settled as unknown.
        Check this when a run ends instead of trusting the model's reply; a
        model can call a task done while a call it could not confirm is
        still open."""
        return self.agent.pending_actions()

    def settle(self) -> ReconcileReport:
        """Settle the actions a crash left open, once per resume. The briefing
        calls it; call it yourself to settle at a point you choose."""
        with self._settle_lock:
            if self._settled is None:
                self._settled = self.agent.reconcile(self._resolve)
            return self._settled

    def settle_replayed(self, action: Action) -> Action:
        """Settle one open external call that the graph is making again.
        Returns it as "done" or "failed" when ``resolver`` can tell, and as
        "unknown", still open, when it cannot. Durable tools call it instead
        of running such a call a second time."""
        with self._settle_lock:
            end = self._resolver(action) if self._resolver is not None else None
            if end is None or end.status == "unknown":
                if action.status != "unknown":
                    action = self.agent.end_action(
                        action.seq, "unknown",
                        resolution=(end.resolution if end else "") or "could not tell whether it happened")
                return action
            return self.agent.end_action(action.seq, end.status, result=end.result or None,
                                         error=end.error or None, resolution=end.resolution or None)

    def _resolve(self, action: Action) -> ActionEnd | None:
        tool = self._durable.get(action.tool)
        if action.class_ == "idempotent" and tool is not None:
            return self._rerun(tool, action)
        if self._resolver is not None:
            return self._resolver(action)
        return None

    def _rerun(self, tool: DurableTool, action: Action) -> ActionEnd | None:
        raw = self.agent.fetch_output(action.args_ref).content if action.args_ref else action.args
        try:
            args = json.loads(raw) if raw else {}
        except ValueError:
            return None
        if takes_key(tool.inner):
            args[KEY_ARG] = action.key
        try:
            out = tool.inner.invoke(args)
        except Exception as exc:
            return ActionEnd("failed", error=f"{type(exc).__name__}: {exc}",
                             resolution="re-run with the same key after a crash")
        content = out.content if isinstance(out, ToolMessage) else out
        text = content if isinstance(content, str) else json.dumps(content, default=str)
        # reconcile records the result as a tool turn when it closes the action.
        return ActionEnd("done", result=text, resolution="re-run with the same key after a crash")

    def record_tool_result(self, call_id: str, name: str, content: str) -> None:
        """Record a tool call's result as a turn at once, keyed by the call
        id, so the ToolMessage the graph adds afterwards is not recorded
        again. Durable tools call it before closing their action."""
        with self._record_lock:
            self._record_turn("tool", content, name, tool_turn_id(call_id))
            self._tool_turns.add(call_id)

    def _record_turn(self, role: str, content: str, name: str | None, message_id: str | None,
                     brief: str | None = None) -> None:
        """Record a turn. An id can come back with other content: a message
        the graph replaced, or a tool run again after a crash that answered
        differently. That is recorded too, under an id that covers the
        content, so making the same write again still adds nothing."""
        try:
            self.write(lambda: self.agent.record_turn(role, content, name, message_id=message_id, brief=brief))
        except RecallError as exc:
            if exc.code != "id_conflict":
                raise
            changed = "changed:" + hashlib.sha256(json.dumps([message_id, role, name, content]).encode()).hexdigest()
            self.write(lambda: self.agent.record_turn(role, content, name, message_id=changed, brief=brief))

    # The briefing.

    def briefing_message(self) -> SystemMessage:
        """The briefing as the message the model starts from. Building it
        counts as briefing the model on anything the agent caught up on."""
        message = SystemMessage(content=self.briefing, id=BRIEFING_ID)
        with self._catch_up_lock:
            self._briefing_given = True
            self._catch_up_unread = False
        return message

    def with_briefing(self, messages: Sequence[BaseMessage]) -> list[BaseMessage]:
        """``messages`` with the briefing in front, for the model's input. It
        does not change the graph state. A briefing already there is not
        added twice; it is brought up to date if the agent caught up since."""
        briefing = self.briefing_message()
        rest = [m for m in messages if m.id != BRIEFING_ID]
        return [briefing, *rest]

    def _pre(self, state: Any) -> dict[str, Any]:
        messages = _messages(state)
        self.record(messages)
        return {"llm_input_messages": self.with_briefing(messages)}

    async def _apre(self, state: Any) -> dict[str, Any]:
        return await asyncio.to_thread(self._pre, state)

    def _post(self, state: Any) -> dict[str, Any]:
        self.record(_messages(state))
        return {}

    async def _apost(self, state: Any) -> dict[str, Any]:
        return await asyncio.to_thread(self._post, state)

    def _briefing_update(self, state: Any) -> dict[str, Any]:
        messages = _messages(state)
        current = next((m for m in messages if m.id == BRIEFING_ID), None)
        if current is not None:
            # The same id replaces the message in place, which is how a
            # briefing already in the state learns what the agent caught up on.
            briefing = self.briefing_message()
            return {} if current.content == briefing.content else {"messages": [briefing]}
        # add_messages appends, so putting the briefing first means rewriting
        # the list, the way LangGraph documents for a pre-model hook.
        return {"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), self.briefing_message(), *messages]}

    async def _abriefing_update(self, state: Any) -> dict[str, Any]:
        return await asyncio.to_thread(self._briefing_update, state)

    @property
    def pre_model_hook(self) -> RunnableLambda:
        """For ``create_react_agent(pre_model_hook=...)``. Records the messages
        that arrived since the last model call and hands the model the
        briefing followed by the state's messages, as ``llm_input_messages``,
        so the state itself is unchanged. To combine it with a hook of your
        own (trimming, say), call ``record`` and ``with_briefing`` from it."""
        return RunnableLambda(self._pre, afunc=self._apre, name="recall_pre_model_hook")

    @property
    def post_model_hook(self) -> RunnableLambda:
        """For ``create_react_agent(post_model_hook=...)``. Records the model's
        reply as soon as it arrives, so a crash during the tool calls that
        follow does not lose it."""
        return RunnableLambda(self._post, afunc=self._apost, name="recall_post_model_hook")

    @property
    def record_node(self) -> RunnableLambda:
        """A node for your own StateGraph that records every message not
        recorded yet and changes nothing in the state."""
        return RunnableLambda(self._post, afunc=self._apost, name="recall_record")

    @property
    def briefing_node(self) -> RunnableLambda:
        """A node for your own StateGraph that adds the briefing to the
        ``messages`` state as a SystemMessage, once per thread. Put it first.
        Prefer ``with_briefing`` in your model node when you can: it keeps the
        briefing out of the state."""
        return RunnableLambda(self._briefing_update, afunc=self._abriefing_update, name="recall_briefing")

    # Recording.

    def record(self, messages: Sequence[BaseMessage]) -> int:
        """Record each message not recorded yet, in order, as a turn. Returns
        how many were recorded. Messages are told apart by id; the briefing
        and messages without text are skipped."""
        count = 0
        with self._record_lock:
            if not self._seeded:
                self._seed(messages)
                self._seeded = True
            for message in messages:
                key = _key(message)
                if key in self._recorded or message.id == BRIEFING_ID:
                    continue
                if isinstance(message, ToolMessage) and message.tool_call_id in self._tool_turns:
                    self._recorded.add(key)
                    continue
                turn = _turn(message)
                if turn is not None:
                    role, content, name = turn
                    brief = _brief(message)
                    self._record_turn(role, content, name, message.id or None,
                                      brief=brief if brief and brief != content else None)
                    count += 1
                self._recorded.add(key)
        return count

    def _seed(self, messages: Sequence[BaseMessage]) -> None:
        """Mark messages a checkpointer restored as already recorded.

        The previous process recorded in order, so every message up to the
        last one whose id the records hold was recorded, whether or not its
        own id made it into the recent turns. Anything after that is new: the
        caller's fresh input, or a message the previous process got but died
        before recording, and both should be recorded now."""
        if self.agent.context.turn_seq == 0:
            return
        known = {t.message_id for t in self.agent.recent_turns(200) if t.message_id}
        last = -1
        for i, message in enumerate(messages):
            if message.id and message.id in known:
                last = i
            elif isinstance(message, ToolMessage) and tool_turn_id(message.tool_call_id) in known:
                last = i
        for message in messages[: last + 1]:
            self._recorded.add(_key(message))

    async def arecord(self, messages: Sequence[BaseMessage]) -> int:
        return await asyncio.to_thread(self.record, messages)

    # What the model tools call.

    # These two raise RolledBack as it is: the note was written without
    # knowing what the records hold, so the model should read that and write
    # it again. recall_tools hands the model the text.

    def update_working_state(self, **fields: Any) -> WorkingState:
        return self.agent.update_working_state(**fields)

    def milestone(self, name: str, progress: str | None = None) -> WorkingState:
        return self.agent.milestone(name, progress)

    def fetch_output(self, ref: str) -> Output:
        return self.agent.fetch_output(ref)

    def set_pointer(self, name: str, type: str, fields: Mapping[str, str], note: str | None = None) -> Pointer:
        return self.agent.set_pointer(name, type, fields, note)


def _messages(state: Any) -> list[BaseMessage]:
    messages = state.get("messages") if isinstance(state, Mapping) else getattr(state, "messages", None)
    if messages is None:
        raise ValueError("the graph state has no messages")
    return list(messages)


#: Arguments longer than this are shortened in the briefing. The record keeps
#: them whole; a long argument (a file written, a message sent) usually lives
#: on in what the call produced, so the next instance rarely needs it again.
BRIEF_ARG_CHARS = 200


def _call_text(call: Mapping[str, Any], limit: int | None) -> str:
    """A tool call as the model would write it: name(arg=value, ...), with no
    call id. With a limit, longer argument values are replaced by their
    length."""
    parts = []
    for key, value in (call.get("args") or {}).items():
        shown = json.dumps(value, ensure_ascii=False, default=str)
        if limit is not None and len(shown) > limit:
            size = len(value) if isinstance(value, str) else len(shown)
            shown = f"<{size} chars>"
        parts.append(f"{key}={shown}")
    return f"{call['name']}({', '.join(parts)})"


def _brief(message: BaseMessage) -> str | None:
    """The shorter form of a model reply with tool calls, for the briefing."""
    if not isinstance(message, AIMessage) or not message.tool_calls:
        return None
    text = _text(message.content)
    calls = "\n".join(_call_text(c, BRIEF_ARG_CHARS) for c in message.tool_calls)
    return f"{text}\n{calls}" if text else calls


def _key(message: BaseMessage) -> str:
    if message.id:
        return message.id
    # LangGraph's add_messages, and from 1.9 langchain-core itself, give every
    # message an id, so this is only for messages whose id was cleared.
    body = json.dumps([message.type, message.content, getattr(message, "tool_call_id", None)],
                      default=str, sort_keys=True)
    return "sha256:" + hashlib.sha256(body.encode()).hexdigest()


def _text(content: Any) -> str:
    """The readable text of a message: a string, or a list of content blocks."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            if isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif block.get("type") not in (None, "tool_use", "tool_call"):
                parts.append(f"[{block['type']}]")
    return "\n".join(p for p in parts if p)


def _turn(message: BaseMessage) -> tuple[str, str, str | None] | None:
    """The (role, content, name) turn one message is recorded as."""
    text = _text(message.content)
    if isinstance(message, HumanMessage):
        return ("user", text, None) if text else None
    if isinstance(message, AIMessage):
        calls = "\n".join(_call_text(c, None) for c in message.tool_calls)
        if calls:
            text = f"{text}\n{calls}" if text else calls
        return ("assistant", text, None) if text else None
    if isinstance(message, ToolMessage):
        return "tool", text or json.dumps(message.content, default=str), message.name
    if isinstance(message, SystemMessage):
        return ("system", text, None) if text else None
    if isinstance(message, ChatMessage) and message.role in ("system", "user", "assistant", "tool"):
        return (message.role, text, None) if text else None
    return ("assistant", text, None) if text else None
