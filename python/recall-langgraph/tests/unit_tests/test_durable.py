"""Durable tools over a fake Recall client, inside a real LangGraph agent.

A crash is a ``Killed`` raised from inside a tool: it is a BaseException, so
nothing in the graph or the wrapper handles it, the way nothing runs in a
process that is killed. The next "process" is a new RecallResume on the same
fake client once the lease is free.
"""

import warnings
from typing import Annotated

import pytest
from langchain_core.tools import InjectedToolArg, ToolException, tool
from langgraph.checkpoint.memory import InMemorySaver
from polign_recall import ActionEnd

from recall_langgraph import BRIEFING_ID, RecallResume, recall_tools
from tests.scripted import ScriptedChatModel, seen_text

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    from langgraph.prebuilt import create_react_agent


class Killed(BaseException):
    """The process dies here."""


class Shop:
    """The outside world: a mail server that delivers every send, and an
    invoice store that keeps one invoice per idempotency key."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.invoices: dict[str, str] = {}
        self.writes = 0
        self.lookups = 0
        self.kill_after: str | None = None  # a tool name: die right after its effect

    def tools(self):
        shop = self

        @tool
        def lookup_order(order: str) -> str:
            """Look up an order."""
            shop.lookups += 1
            if shop.kill_after == "lookup_order":
                raise Killed()
            return f"order {order}: brake pads, ready"

        @tool
        def save_invoice(invoice: str, total: int, idempotency_key: Annotated[str, InjectedToolArg] = "") -> str:
            """Save an invoice."""
            shop.writes += 1
            shop.invoices.setdefault(idempotency_key or f"nokey-{shop.writes}", f"{invoice}:{total}")
            if shop.kill_after == "save_invoice":
                raise Killed()
            return f"saved {invoice}"

        @tool
        def send_email(to: str, subject: str) -> str:
            """Send an email."""
            shop.sent.append(subject)
            if shop.kill_after == "send_email":
                raise Killed()
            return "sent"

        @tool
        def charge_card(amount: int) -> str:
            """Charge the card on file."""
            raise ToolException("card declined")

        charge_card.handle_tool_error = True
        return [lookup_order, save_invoice, send_email, charge_card]


CLASSES = {"lookup_order": "pure", "save_invoice": "idempotent", "send_email": "external", "charge_card": "external"}


def agent(model, resume, shop, **kwargs):
    tools = resume.durable(shop.tools(), CLASSES)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return create_react_agent(model, [*tools, *recall_tools(resume)], pre_model_hook=resume.pre_model_hook,
                                  post_model_hook=resume.post_model_hook, **kwargs)


def die(client, resume, graph_input, model, shop):
    """Run until a tool kills the process. The lease is left as a dead
    process leaves it, then lapses."""
    resume.open()
    graph = agent(model, resume, shop)
    with pytest.raises(Killed):
        graph.invoke(graph_input)
    client.held_by = None


@pytest.fixture
def shop():
    return Shop()


def test_every_tool_needs_a_class(client, shop):
    resume = RecallResume("shop-1", client=client)
    with pytest.raises(ValueError, match="Unclassified: send_email"):
        resume.durable(shop.tools(), {k: v for k, v in CLASSES.items() if k != "send_email"})
    with pytest.raises(ValueError, match="not given: refund"):
        resume.durable(shop.tools(), {**CLASSES, "refund": "external"})
    with pytest.raises(ValueError, match="has class 'safe'"):
        resume.durable(shop.tools(), {**CLASSES, "send_email": "safe"})
    # A tool can carry its class itself.
    lookup = shop.tools()[0]
    lookup.metadata = {"recall_class": "pure"}
    assert [t.name for t in resume.durable([lookup])] == ["lookup_order"]


def test_each_call_is_an_action_and_its_result_is_recorded_once(client, shop):
    model = ScriptedChatModel([
        ("lookup_order", {"order": "A-17"}),
        ("save_invoice", {"invoice": "inv-17", "total": 410}),
        ("send_email", {"to": "maria@example.com", "subject": "Your car is ready"}),
        ("charge_card", {"amount": 410}),
        "All done.",
    ])
    with RecallResume("shop-1", client=client) as resume:
        result = agent(model, resume, shop).invoke({"messages": [("user", "Close out order A-17.")]})
    assert result["messages"][-1].content == "All done."

    actions = list(client.actions.values())
    assert [(a.tool, a.class_, a.status) for a in actions] == [
        ("lookup_order", "pure", "done"), ("save_invoice", "idempotent", "done"),
        ("send_email", "external", "done"), ("charge_card", "external", "failed"),
    ]
    assert actions[0].result == "order A-17: brake pads, ready"
    assert "card declined" in actions[3].error
    # The idempotent tool got the action's key, and the model never saw it.
    assert list(shop.invoices) == [actions[1].key]
    assert "idempotency_key" not in actions[1].args
    # Each tool result is one turn: the wrapper records it, and the recorder
    # does not record the ToolMessage again when it arrives.
    tool_turns = [(t.name, t.content) for t in client.turns if t.role == "tool"]
    assert [n for n, _ in tool_turns] == ["lookup_order", "save_invoice", "send_email", "charge_card"]
    assert all(t.message_id.startswith("tool-call:") for t in client.turns if t.role == "tool")


def test_an_email_sent_just_before_a_crash_is_not_sent_again(client, shop):
    shop.kill_after = "send_email"
    model = ScriptedChatModel([("send_email", {"to": "maria@example.com", "subject": "Your car is ready"})])
    die(client, RecallResume("shop-1", client=client), {"messages": [("user", "Tell Maria.")]}, model, shop)
    assert shop.sent == ["Your car is ready"]

    # Without a resolver the call is flagged, not repeated: the model reads
    # it first in the briefing.
    model = ScriptedChatModel(["I'll check the sent folder before resending."])
    with RecallResume("shop-1", client=client) as resume:
        agent(model, resume, shop).invoke({"messages": [("user", "Carry on.")]})
        briefing = model.inputs[0][0]
        assert briefing.id == BRIEFING_ID
        assert briefing.content.startswith("Unfinished: send_email(")
        assert [a.status for a in resume.context.pending_actions] == ["unknown"]
    assert shop.sent == ["Your car is ready"]


def test_a_resolver_settles_an_external_call_before_the_model_sees_it(client, shop):
    shop.kill_after = "send_email"
    model = ScriptedChatModel([("send_email", {"to": "maria@example.com", "subject": "Your car is ready"})])
    die(client, RecallResume("shop-1", client=client), {"messages": [("user", "Tell Maria.")]}, model, shop)

    def sent_folder(action):
        subject = action.args  # JSON text of the call's arguments
        if any(s in subject for s in shop.sent):
            return ActionEnd("done", resolution="found in the sent folder")
        return ActionEnd("failed", resolution="not in the sent folder")

    model = ScriptedChatModel(["Maria was told already."])
    with RecallResume("shop-1", client=client, resolver=sent_folder) as resume:
        agent(model, resume, shop).invoke({"messages": [("user", "Carry on.")]})
        assert "Unfinished" not in seen_text(model.inputs[0])
        assert resume.settle().closed[0].resolution == "found in the sent folder"
    assert shop.sent == ["Your car is ready"]
    # The settled outcome is in the history, where the model looks for it.
    settled = [t for t in client.turns if t.role == "tool" and t.name == "send_email"]
    assert len(settled) == 1 and "settled after a crash: done; found in the sent folder" in settled[0].brief
    assert list(client.actions.values())[0].status == "done"


def test_an_interrupted_idempotent_call_is_run_again_with_its_key(client, shop):
    shop.kill_after = "save_invoice"
    model = ScriptedChatModel([("save_invoice", {"invoice": "inv-17", "total": 410})])
    die(client, RecallResume("shop-1", client=client), {"messages": [("user", "Invoice it.")]}, model, shop)
    shop.kill_after = None
    first_key = next(iter(shop.invoices))

    model = ScriptedChatModel(["Invoice saved."])
    with RecallResume("shop-1", client=client) as resume:
        agent(model, resume, shop).invoke({"messages": [("user", "Carry on.")]})
        # Re-run before the first briefing, so the model sees the result as
        # history and nothing left to settle.
        seen = seen_text(model.inputs[0])
        assert "Unfinished" not in seen and "saved inv-17" in seen
    assert shop.writes == 2 and list(shop.invoices) == [first_key]  # two calls, one invoice
    assert [t.content for t in client.turns if t.role == "tool"] == ["saved inv-17"]  # recorded once
    action = list(client.actions.values())[0]
    assert action.status == "done" and action.resolution == "re-run with the same key after a crash"


def test_an_interrupted_read_is_not_run_again(client, shop):
    shop.kill_after = "lookup_order"
    model = ScriptedChatModel([("lookup_order", {"order": "A-17"})])
    die(client, RecallResume("shop-1", client=client), {"messages": [("user", "Look it up.")]}, model, shop)
    with RecallResume("shop-1", client=client) as resume:
        resume.open()
        assert resume.settle().closed == ()  # the resume already abandoned it
        assert "Unfinished" not in resume.briefing
    assert shop.lookups == 1
    assert list(client.actions.values())[0].status == "abandoned"


def test_a_crash_after_the_result_is_recorded_but_before_the_action_closes(client, shop, monkeypatch):
    model = ScriptedChatModel([("send_email", {"to": "maria@example.com", "subject": "Your car is ready"})])
    resume = RecallResume("shop-1", client=client)
    resume.open()

    def killed(*args, **kwargs):
        raise Killed()

    monkeypatch.setattr(resume.agent, "end_action", killed)
    graph = agent(model, resume, shop)
    with pytest.raises(Killed):
        graph.invoke({"messages": [("user", "Tell Maria.")]})
    monkeypatch.undo()
    client.held_by = None

    # The result made it into the turns, and the action is still open, so
    # the next instance sees both: what came back, and that it was never
    # confirmed.
    model = ScriptedChatModel(["The email went out."])
    with RecallResume("shop-1", client=client) as resume:
        agent(model, resume, shop).invoke({"messages": [("user", "Carry on.")]})
        seen = seen_text(model.inputs[0])
        assert "Unfinished: send_email(" in seen
    assert [t.content for t in client.turns if t.role == "tool"] == ["sent"]
    assert shop.sent == ["Your car is ready"]


async def test_durable_tools_work_async(client, shop):
    model = ScriptedChatModel([("save_invoice", {"invoice": "inv-9", "total": 90}), "Done."])
    async with RecallResume("shop-1", client=client) as resume:
        graph = agent(model, resume, shop, checkpointer=InMemorySaver())
        await graph.ainvoke({"messages": [("user", "Invoice it.")]}, {"configurable": {"thread_id": "t"}})
    action = list(client.actions.values())[0]
    assert action.status == "done" and list(shop.invoices) == [action.key]


def test_an_external_tool_gets_the_key_to_record_and_open_actions_lists_what_is_open(client, shop):
    recorded = []

    @tool
    def send_sms(body: str, idempotency_key: Annotated[str, InjectedToolArg] = "") -> str:
        """Send a text message."""
        recorded.append(idempotency_key)
        raise Killed()

    model = ScriptedChatModel([("send_sms", {"body": "Your car is ready"})])
    resume = RecallResume("shop-1", client=client)
    resume.open()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = create_react_agent(model, resume.durable([send_sms], {"send_sms": "external"}),
                                   pre_model_hook=resume.pre_model_hook, post_model_hook=resume.post_model_hook)
    with pytest.raises(Killed):
        graph.invoke({"messages": [("user", "Text Maria.")]})
    action = list(client.actions.values())[0]
    # The key a resolver will look the message up by reached the tool.
    assert recorded == [action.key] and action.key
    assert [a.tool for a in resume.open_actions()] == ["send_sms"]


def tool_call(name, args, id):
    return {"type": "tool_call", "name": name, "args": args, "id": id}


def test_a_call_run_again_is_answered_from_its_record(client, shop):
    # A checkpointed graph replays its tool node, or a process restored from
    # an earlier snapshot runs the call again: the tool call id is the same.
    with RecallResume("shop-1", client=client) as resume:
        send = resume.durable(shop.tools(), CLASSES)[2]
        call = tool_call("send_email", {"to": "maria@example.com", "subject": "Your car is ready"}, "call_7")
        first = send.invoke(call)
        again = send.invoke(call)
    assert shop.sent == ["Your car is ready"]  # sent once
    assert again.content == first.content == "sent" and again.tool_call_id == "call_7"
    assert [(a.call_id, a.status) for a in client.actions.values()] == [("call_7", "done")]
    assert [t.content for t in client.turns if t.role == "tool"] == ["sent"]  # one turn


async def test_a_call_run_again_is_answered_from_its_record_async(client, shop):
    async with RecallResume("shop-1", client=client) as resume:
        save = resume.durable(shop.tools(), CLASSES)[1]
        call = tool_call("save_invoice", {"invoice": "inv-9", "total": 90}, "call_9")
        await save.ainvoke(call)
        again = await save.ainvoke(call)
    assert shop.writes == 1 and again.content == "saved inv-9"


def test_a_failed_call_run_again_is_a_new_attempt(client, shop):
    with RecallResume("shop-1", client=client) as resume:
        charge = resume.durable(shop.tools(), CLASSES)[3]
        call = tool_call("charge_card", {"amount": 410}, "call_3")
        charge.invoke(call)
        charge.invoke(call)
    assert [(a.call_id, a.status) for a in client.actions.values()] == [
        ("call_3", "failed"), ("call_3#2", "failed")]


EMAIL = {"to": "maria@example.com", "subject": "Your car is ready"}


def test_a_checkpointed_graph_does_not_repeat_an_interrupted_email(client, shop):
    # The process dies after the email goes out and before the action closes.
    # On the same thread LangGraph goes straight back to the tool node, so the
    # tool is called before any briefing settles what the crash left open.
    saver, config = InMemorySaver(), {"configurable": {"thread_id": "t"}}
    shop.kill_after = "send_email"
    resume = RecallResume("shop-1", client=client)
    graph = agent(ScriptedChatModel([("send_email", EMAIL)]), resume, shop, checkpointer=saver)
    with pytest.raises(Killed):
        graph.invoke({"messages": [("user", "Tell Maria.")]}, config, durability="sync")
    client.held_by = None
    shop.kill_after = None

    with RecallResume("shop-1", client=client) as resume:
        model = ScriptedChatModel(["I'll check the sent folder."])
        graph = agent(model, resume, shop, checkpointer=saver)
        assert graph.get_state(config).next == ("tools",)
        result = graph.invoke(None, config)
        assert [a.status for a in resume.open_actions()] == ["unknown"]
    assert shop.sent == ["Your car is ready"]
    answer = next(m for m in result["messages"] if m.type == "tool")
    assert answer.status == "error" and "may already have run" in answer.content


def begun_before_a_rollback(client, resume, call_id="call_7"):
    """The records hold a begun call that this process does not remember: it
    was restored from a snapshot taken before the call, under the same lease."""
    return resume.agent.begin_action("send_email", "external", EMAIL, call_id=call_id)


def test_a_restored_process_does_not_repeat_an_open_external_call(client, shop):
    with RecallResume("shop-1", client=client) as resume:
        begun_before_a_rollback(client, resume)
        send = resume.durable(shop.tools(), CLASSES)[2]
        for _ in range(2):  # however often it is replayed
            answer = send.invoke(tool_call("send_email", EMAIL, "call_7"))
            assert answer.status == "error" and answer.tool_call_id == "call_7"
        assert [(a.call_id, a.status) for a in resume.open_actions()] == [("call_7", "unknown")]
    assert shop.sent == []


async def test_a_restored_process_does_not_repeat_an_open_external_call_async(client, shop):
    async with RecallResume("shop-1", client=client) as resume:
        begun_before_a_rollback(client, resume)
        send = resume.durable(shop.tools(), CLASSES)[2]
        answer = await send.ainvoke(tool_call("send_email", EMAIL, "call_7"))
    assert shop.sent == [] and answer.status == "error"


def test_the_resolver_answers_a_replayed_call_that_happened(client, shop):
    seen = []

    def sent_folder(action):
        seen.append(action.call_id)
        return ActionEnd("done", resolution="found in the sent folder")

    with RecallResume("shop-1", client=client, resolver=sent_folder) as resume:
        begun_before_a_rollback(client, resume)
        send = resume.durable(shop.tools(), CLASSES)[2]
        call = tool_call("send_email", EMAIL, "call_7")
        answers = [send.invoke(call), send.invoke(call)]
    assert shop.sent == [] and seen == ["call_7"]
    assert [(a.status, a.content) for a in answers] == [("success", "done; found in the sent folder")] * 2
    assert [a.status for a in client.actions.values()] == ["done"]


def test_a_replayed_call_the_resolver_says_did_not_happen_runs_once(client, shop):
    def sent_folder(action):
        return ActionEnd("failed", resolution="not in the sent folder")

    with RecallResume("shop-1", client=client, resolver=sent_folder) as resume:
        begun_before_a_rollback(client, resume)
        send = resume.durable(shop.tools(), CLASSES)[2]
        call = tool_call("send_email", EMAIL, "call_7")
        assert [send.invoke(call).content for _ in range(2)] == ["sent", "sent"]
    assert shop.sent == ["Your car is ready"]
    assert [(a.call_id, a.status) for a in client.actions.values()] == [("call_7", "failed"), ("call_7#2", "done")]


def test_an_open_later_attempt_is_not_repeated_either(client, shop):
    with RecallResume("shop-1", client=client) as resume:
        first = begun_before_a_rollback(client, resume)
        resume.agent.end_action(first.seq, "failed", error="timed out")
        begun_before_a_rollback(client, resume, "call_7#2")
        send = resume.durable(shop.tools(), CLASSES)[2]
        assert send.invoke(tool_call("send_email", EMAIL, "call_7")).status == "error"
    assert shop.sent == []


def test_an_open_idempotent_call_run_again_keeps_its_key(client, shop):
    with RecallResume("shop-1", client=client) as resume:
        args = {"invoice": "inv-9", "total": 90}
        begun = resume.agent.begin_action("save_invoice", "idempotent", args, call_id="call_9")
        save = resume.durable(shop.tools(), CLASSES)[1]
        assert save.invoke(tool_call("save_invoice", args, "call_9")).content == "saved inv-9"
    assert list(shop.invoices) == [begun.key]


# A process restored from an earlier snapshot: the records are ahead of it.

def restore(resume, lost):
    """Take a snapshot of the agent, let ``lost`` write what the process does
    after it, then put the process back where the snapshot was."""
    snapshot = resume.agent.seen
    lost(resume.agent)
    resume.agent.seen = snapshot


def sent_meanwhile(agent):
    action = agent.begin_action("send_email", "external", EMAIL, call_id="lost-call")
    agent.record_turn("tool", "sent", "send_email", message_id="tool-call:lost-call")
    agent.end_action(action.seq, "done", result="sent")
    agent.record_turn("assistant", "Maria has her email.", message_id="lost-reply")


def test_a_restored_process_catches_up_and_briefs_the_model(client, shop):
    with RecallResume("s", client=client) as resume:
        agent(ScriptedChatModel(["On it."]), resume, shop).invoke({"messages": [("user", "Tell Maria.")]})
        restore(resume, sent_meanwhile)

        model = ScriptedChatModel(["She already has it."])
        agent(model, resume, shop).invoke({"messages": [("user", "Did Maria get her email?")]})

        assert client.catch_ups == 1 and len(resume.caught_up) == 1
        seen = seen_text(model.inputs[0])
        assert "restored from an earlier point" in seen and "Maria has her email." in seen
        assert "send_email" in seen and "is done: sent" in seen
        # The write that found the rollback was made again, after the lost turns.
        assert [t.content for t in client.turns][-2:] == ["Did Maria get her email?", "She already has it."]
        assert shop.sent == []


def test_a_call_chosen_before_catching_up_is_not_run(client, shop):
    with RecallResume("s", client=client) as resume:
        [send] = [t for t in resume.durable(shop.tools(), CLASSES) if t.name == "send_email"]
        resume.with_briefing([])  # this graph briefs its model
        restore(resume, sent_meanwhile)

        call = {"type": "tool_call", "name": "send_email", "args": EMAIL, "id": "new-call"}
        answer = send.invoke(call)
        assert answer.status == "error" and answer.tool_call_id == "new-call"
        assert "send_email was not run" in answer.content and "is done: sent" in answer.content
        # Nothing was begun for it, and the other calls of the same model turn
        # are held back too.
        assert shop.sent == [] and len(client.actions) == 1
        assert send.invoke({**call, "id": "sibling"}).status == "error"
        assert shop.sent == [] and client.catch_ups == 1

        # Once the model has been briefed, what it asks for runs.
        assert "is done: sent" in resume.with_briefing([])[0].content
        assert send.invoke({**call, "id": "after-briefing"}).content == "sent"
        assert shop.sent == [EMAIL["subject"]]


def test_without_a_briefing_only_the_refused_call_is_held_back(client, shop):
    with RecallResume("s", client=client) as resume:
        [send] = [t for t in resume.durable(shop.tools(), CLASSES) if t.name == "send_email"]
        restore(resume, sent_meanwhile)
        call = {"type": "tool_call", "name": "send_email", "args": EMAIL, "id": "new-call"}
        assert "was not run" in send.invoke(call).content and shop.sent == []
        # Nothing here ever briefs the model, so the next call is not held.
        assert send.invoke({**call, "id": "next"}).content == "sent"


def test_a_call_the_lost_run_finished_is_still_answered_from_its_record(client, shop):
    with RecallResume("s", client=client) as resume:
        [send] = [t for t in resume.durable(shop.tools(), CLASSES) if t.name == "send_email"]
        restore(resume, sent_meanwhile)
        answer = send.invoke({"type": "tool_call", "name": "send_email", "args": EMAIL, "id": "lost-call"})
        assert answer.content == "sent" and shop.sent == [] and client.catch_ups == 0


def test_a_note_written_before_catching_up_is_not_saved(client, shop):
    with RecallResume("s", client=client) as resume:
        tools = {t.name: t for t in recall_tools(resume)}
        tools["update_working_state"].invoke({"goal": "tell Maria"})
        restore(resume, sent_meanwhile)
        out = tools["milestone"].invoke({"name": "about to email Maria"})
        assert "Not saved" in out and "is done: sent" in out
        assert client.state.last_milestone == "" and client.catch_ups == 1
        # Read, then written again: saved.
        tools["milestone"].invoke({"name": "Maria emailed"})
        assert client.state.last_milestone == "Maria emailed"


def test_writes_refused_for_one_rollback_catch_up_once(client, shop):
    from polign_recall import RolledBack

    with RecallResume("s", client=client) as resume:
        resume.agent.record_turn("user", "Tell Maria.")
        restore(resume, sent_meanwhile)
        refused = []
        for _ in range(2):  # two threads, both refused from the same position
            try:
                resume.agent._new_record()
            except RolledBack as exc:
                refused.append(exc)
        first, second = resume.rolled_back(refused[0]), resume.rolled_back(refused[1])
        assert first == second and client.catch_ups == 1 and len(resume.caught_up) == 1


def test_a_used_call_id_does_not_run_or_answer_for_another_call(client):
    shop = Shop()
    resume = RecallResume("ids", client=client)
    resume.open()
    tools = {t.name: t for t in resume.durable(shop.tools(), classes=CLASSES)}

    def call(name, args):
        return tools[name].invoke({"type": "tool_call", "id": "call_0", "name": name, "args": args})

    assert call("lookup_order", {"order": "7"}).content == "order 7: brake pads, ready"
    for _ in range(2):
        answer = call("send_email", {"to": "maria", "subject": "Ready"})
        assert answer.status == "error"
        assert "send_email was not run" in answer.content
    assert shop.sent == []
    # The same call again is still answered from its record.
    assert call("lookup_order", {"order": "7"}).content == "order 7: brake pads, ready"
    assert shop.lookups == 1


def test_a_replay_is_known_though_an_injected_object_prints_differently(client):
    sent = []

    @tool
    def notify(to: str, store: Annotated[object, InjectedToolArg] = None) -> str:
        """Notify someone."""
        sent.append(to)
        return "sent"

    resume = RecallResume("injected", client=client)
    resume.open()
    [durable] = resume.durable([notify], classes={"notify": "external"})
    stores = [object(), object()]  # kept, so that their addresses differ
    for store in stores:
        out = durable.invoke({"type": "tool_call", "id": "call-1", "name": "notify", "args": {"to": "maria", "store": store}})
        assert out.content == "sent"
    assert sent == ["maria"]
    assert len(client.actions) == 1


def test_changed_content_under_a_used_message_id_is_recorded_once(client):
    resume = RecallResume("changed", client=client)
    resume.open()
    # An idempotent tool run again after a crash may answer differently.
    for text in ("saved", "already saved", "already saved", "saved"):
        resume.record_tool_result("call-1", "save_invoice", text)
    assert [t.content for t in client.turns] == ["saved", "already saved"]
