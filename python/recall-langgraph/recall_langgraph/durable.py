"""Tools that record each call as a Recall action, so a crash never leaves the
next process guessing whether a call happened."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from langchain_core.messages import ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.errors import GraphBubbleUp
from polign_recall import Action, ActionEnd, RecallError, RolledBack

if TYPE_CHECKING:
    from .resume import RecallResume

#: The classes a tool can have. See ``RecallResume.durable``.
CLASSES = ("pure", "idempotent", "external")

#: A durable tool with an argument of this name gets the action's key in it,
#: the same key on every retry. An idempotent tool passes it to the outside
#: system so a repeat does nothing; an external tool records it with what it
#: does (a mail header, ticket metadata), so a resolver can look the call up
#: by key after a crash. Annotate it ``InjectedToolArg`` so the model is not
#: asked for it.
KEY_ARG = "idempotency_key"

#: Turns recorded for a tool's result use this message id, so the recorder can
#: tell the ToolMessage the graph adds afterwards from a new message.
TOOL_TURN_PREFIX = "tool-call:"

#: How many times one tool call is begun again after failing or being
#: abandoned before the latest attempt is used as it is.
MAX_ATTEMPTS = 100

#: What the model is told when an external call is replayed and nothing can
#: say whether it happened.
UNCONFIRMED = (
    "{tool} was not run again: this call was begun before and may already have run. "
    "Check whether it took effect before calling {tool} again. Its key is {key}."
)

#: What the model reads when a durable tool is not run because this process
#: was restored from an earlier snapshot and has only now caught up.
NOT_RUN_ROLLED_BACK = (
    "{tool} was not run. This process was restored from an earlier point, and you asked for this call "
    "before reading what had already happened. Read it, then decide whether {tool} is still needed.\n\n{caught_up}"
)

#: What the model is told when its call's id is already another call's.
NOT_RUN_ID_CONFLICT = (
    "{tool} was not run: its tool call id was already used by a different call to a tool. "
    "Call {tool} again if it is still needed."
)

Resolver = Callable[[Action], "ActionEnd | None"]


class _HeldBack(Exception):
    """A call not begun: the model has to read why first."""

    def __init__(self, text: str, call_id: str | None):
        super().__init__(text)
        self.text = text
        self.call_id = call_id


def _is_json(value: Any) -> bool:
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return False
    return True


def tool_turn_id(call_id: str) -> str:
    return TOOL_TURN_PREFIX + call_id


def takes_key(tool: BaseTool) -> bool:
    """Whether the tool has an idempotency_key argument. ``tool.args`` leaves
    out injected arguments, so read the full input schema."""
    try:
        return KEY_ARG in tool.get_input_schema().model_fields
    except Exception:
        return KEY_ARG in tool.args


class DurableTool(BaseTool):
    """A tool whose every call is bracketed by a Recall action: recorded
    before it runs, and closed with its result once it returns. Build these
    with ``RecallResume.durable``, not directly."""

    inner: BaseTool
    action_class: str
    resume: Any  # RecallResume; Any keeps pydantic from validating it

    def _run(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover - invoke is overridden
        raise NotImplementedError("DurableTool runs through invoke")

    def invoke(self, input: Any, config: RunnableConfig | None = None, **kwargs: Any) -> Any:
        try:
            action, call_id, input, run = self._begin(input)
        except _HeldBack as held:
            return self._held_back(held)
        if not run:
            return self._recorded(action, call_id)
        try:
            out = self.inner.invoke(input, config, **kwargs)
        except Exception as exc:
            self._fail(action, exc)
            raise
        return self._end(action, call_id, out)

    async def ainvoke(self, input: Any, config: RunnableConfig | None = None, **kwargs: Any) -> Any:
        try:
            action, call_id, input, run = await asyncio.to_thread(self._begin, input)
        except _HeldBack as held:
            return self._held_back(held)
        if not run:
            return await asyncio.to_thread(self._recorded, action, call_id)
        try:
            out = await self.inner.ainvoke(input, config, **kwargs)
        except Exception as exc:
            await asyncio.to_thread(self._fail, action, exc)
            raise
        return await asyncio.to_thread(self._end, action, call_id, out)

    # Each call is one action: begin, run, record the result, end. The
    # result's turn is written before the action closes: a crash between the
    # two leaves the result visible and the action open for reconcile, rather
    # than a closed action whose result the next instance never sees, which
    # would invite it to make the call again.

    # A call from the model carries the tool call's id, and the action is
    # begun under it. When LangGraph runs the same call again (a checkpointed
    # graph replaying its tool node after a crash, or a process restored from
    # an earlier snapshot), begin_action answers with the action already
    # recorded instead of a new one:
    #
    # - done: answered from its recorded result, without running the tool.
    # - failed or abandoned: a new attempt, under the id with "#2", "#3" and
    #   so on after it.
    # - open, pure or idempotent: run and closed, with the same key.
    # - open, external: it may already have happened, so it is not run. The
    #   resolver settles it as it would on a resume; when nothing can tell,
    #   the model is told so and the action stays open. LangGraph can reach
    #   the tool node before any briefing, so settle() may not have run yet.
    #
    # A new external action is "started", and so is an open one found by a
    # process restored from an earlier snapshot under the same lease. Only the
    # records can tell them apart, so they are read before the begin.
    #
    # A call under a new id from a restored process is refused by Recall: the
    # records are ahead of it. The model asked for the call without knowing
    # what had already happened, so it is not begun and not run. The model is
    # given what the agent caught up on as the call's result and asks again if
    # it still wants it. The other calls of the same model turn are held back
    # the same way, until the model has been briefed.

    def _begin(self, input: Any) -> tuple[Action, str | None, Any, bool]:
        """The action, the tool call id, the tool's input, and whether to run
        the tool."""
        is_call = isinstance(input, Mapping) and input.get("type") == "tool_call"
        args = dict(input.get("args") or {}) if is_call else (dict(input) if isinstance(input, Mapping) else {"input": input})
        shown = {k: v for k, v in args.items() if k != KEY_ARG}
        call_id = (input.get("id") or None) if is_call else None
        if call_id:
            # A model's arguments are JSON. The rest is what LangGraph injects
            # (a store, a runtime), whose text can differ in each process. A
            # replay must record the same arguments, or Recall takes it for
            # another call with a used id.
            shown = {k: v for k, v in shown.items() if _is_json(v)}
        unread = self.resume.unread_catch_up()
        if unread is not None:
            raise _HeldBack(NOT_RUN_ROLLED_BACK.format(tool=self.name, caught_up=unread), call_id)
        try:
            return self._begin_action(input, is_call, args, shown, call_id)
        except RolledBack as exc:
            caught_up = self.resume.rolled_back(exc)
            raise _HeldBack(NOT_RUN_ROLLED_BACK.format(tool=self.name, caught_up=caught_up), call_id) from None
        except RecallError as exc:
            if exc.code != "id_conflict":
                raise
            # Not begun under another id: if this is a replay whose arguments
            # changed, the call may already have happened.
            raise _HeldBack(NOT_RUN_ID_CONFLICT.format(tool=self.name), call_id) from None

    def _begin_action(self, input: Any, is_call: bool, args: dict[str, Any], shown: dict[str, Any],
                      call_id: str | None) -> tuple[Action, str | None, Any, bool]:
        open_seqs: set[int] = set()
        if call_id and self.action_class == "external":
            open_seqs = {a.seq for a in self.resume.agent.pending_actions()}
        attempt, attempt_id = 1, call_id
        while True:
            action = self.resume.agent.begin_action(self.name, self.action_class, shown, call_id=attempt_id)
            replayed = action.status == "unknown" or (action.status == "started" and action.seq in open_seqs)
            if replayed and self.action_class == "external":
                action = self.resume.settle_replayed(action)
            if action.status not in ("failed", "abandoned") or not call_id or attempt >= MAX_ATTEMPTS:
                break
            attempt += 1
            attempt_id = f"{call_id}#{attempt}"
        run = action.status != "done" and not (action.status == "unknown" and self.action_class == "external")
        if takes_key(self.inner):
            args[KEY_ARG] = action.key
            input = {**input, "args": args} if is_call else args
        return action, call_id, input, run

    def _held_back(self, held: _HeldBack) -> Any:
        if held.call_id:
            return ToolMessage(content=held.text, name=self.name, tool_call_id=held.call_id, status="error")
        return held.text

    def _recorded(self, action: Action, call_id: str | None) -> Any:
        """The answer of a call that is not run again, from its record."""
        if action.status == "unknown":
            # Not recorded as the call's result: nothing says what that was.
            return ToolMessage(content=UNCONFIRMED.format(tool=self.name, key=action.key), name=self.name,
                               tool_call_id=call_id or "", status="error")
        # A call the resolver settled may have no result, only how it knew.
        text = action.result or (f"done; {action.resolution}" if action.resolution else "")
        if action.result_ref:
            text = self.resume.agent.fetch_output(action.result_ref).content
        if call_id:
            # The result's turn was written before the action closed; this
            # repeats it under the same message id, which Recall answers with
            # the turn already there.
            self.resume.record_tool_result(call_id, self.name, text)
            return ToolMessage(content=text, name=self.name, tool_call_id=call_id)
        return text

    # Only an ordinary exception is the tool saying it failed. Cancellation or
    # an interrupt says nothing about whether the call took effect, so the
    # action stays open for the next resume to settle.
    def _fail(self, action: Action, exc: Exception) -> None:
        try:
            if isinstance(exc, GraphBubbleUp):
                # interrupt() and friends: LangGraph runs the tool again from
                # the start when the graph resumes, as a new action.
                self.resume.agent.end_action(action.seq, "abandoned",
                                             resolution="stopped by the graph; LangGraph runs it again on resume")
            else:
                self.resume.agent.end_action(action.seq, "failed", error=f"{type(exc).__name__}: {exc}")
        except Exception:
            # The tool's own error is the one the caller needs; an action left
            # open is settled on the next resume.
            pass

    def _end(self, action: Action, call_id: str | None, out: Any) -> Any:
        content = out.content if isinstance(out, ToolMessage) else out
        text = content if isinstance(content, str) else json.dumps(content, default=str)
        if call_id:
            self.resume.record_tool_result(call_id, self.name, text)
        if isinstance(out, ToolMessage) and out.status == "error":
            # A ToolException the tool handled itself comes back as content.
            self.resume.write(lambda: self.resume.agent.end_action(action.seq, "failed", error=text))
        else:
            self.resume.write(lambda: self.resume.agent.end_action(action.seq, "done", result=text))
        return out


def wrap(resume: RecallResume, tools: Sequence[BaseTool], classes: Mapping[str, str] | None) -> list[DurableTool]:
    classes = dict(classes or {})
    unknown = sorted(set(classes) - {t.name for t in tools})
    if unknown:
        raise ValueError(f"classes names tools that were not given: {', '.join(unknown)}")
    out, missing = [], []
    for tool in tools:
        if isinstance(tool, DurableTool):
            raise ValueError(f"tool {tool.name!r} is already durable")
        cls = classes.get(tool.name) or (tool.metadata or {}).get("recall_class")
        if cls is None:
            missing.append(tool.name)
            continue
        if cls not in CLASSES:
            raise ValueError(f"tool {tool.name!r} has class {cls!r}; use one of {', '.join(CLASSES)}")
        out.append(DurableTool(name=tool.name, description=tool.description, args_schema=tool.args_schema,
                               return_direct=tool.return_direct, inner=tool, action_class=cls, resume=resume,
                               handle_tool_error=tool.handle_tool_error,
                               handle_validation_error=tool.handle_validation_error))
    if missing:
        # Guessing is what makes a resumed agent send the email twice, so an
        # unclassified tool is refused rather than given a default.
        raise ValueError(
            "every durable tool needs a class: pure (reads only), idempotent (safe to repeat with the same key) "
            f"or external (could happen twice). Unclassified: {', '.join(missing)}")
    return out
