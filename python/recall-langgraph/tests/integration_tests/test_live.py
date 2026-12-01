"""RecallResume against the real ``recall mcp -agent`` subprocess and a real polign-server."""

import time
import uuid
import warnings

import pytest
from polign_recall import RecallError

from recall_langgraph import BRIEFING_ID, RecallResume, recall_tools
from tests.integration_tests.conftest import collection as new_collection, connect
from tests.scripted import ScriptedChatModel

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    from langgraph.prebuilt import create_react_agent


def react_agent(model, resume):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return create_react_agent(model, recall_tools(resume), pre_model_hook=resume.pre_model_hook,
                                  post_model_hook=resume.post_model_hook)


def test_a_second_process_resumes_where_the_first_stopped(data):
    collection = new_collection("lg")
    agent_id = "migrator-" + uuid.uuid4().hex[:6]
    model = ScriptedChatModel([
        ("update_working_state", {"goal": "move billing to the v2 API", "plan": ["find call sites", "migrate"]}),
        ("set_pointer", {"name": "wip", "type": "git_ref", "repo": "github.com/acme/billing", "branch": "agent/wip"}),
        ("milestone", {"name": "call sites found", "progress": "12 call sites listed"}),
        "Twelve call sites; starting on charge().",
    ])
    with connect(data, collection) as first_client:
        with RecallResume(agent_id, client=first_client, lease_ttl=30) as resume:
            assert resume.context.fresh
            result = react_agent(model, resume).invoke({"messages": [("user", "Start the migration.")]})
            assert result["messages"][-1].content == "Twelve call sites; starting on charge()."

            # While the first process holds the agent, a second cannot take it.
            with connect(data, collection) as other:
                with pytest.raises(RecallError) as caught:
                    RecallResume(agent_id, client=other).open()
                assert caught.value.code == "lease_held"

    # A new process, as after a crash or a reschedule, starts from the records.
    with connect(data, collection) as second_client:
        later = ScriptedChatModel(["Continuing with charge()."])
        with RecallResume(agent_id, client=second_client) as resume:
            context = resume.context
            assert not context.fresh
            assert context.working_state.goal == "move billing to the v2 API"
            assert context.working_state.last_milestone == "call sites found"
            assert [p.name for p in context.pointers] == ["wip"]
            assert context.turn_seq == 8  # user, 3 calls, 3 results, reply
            react_agent(later, resume).invoke({"messages": [("user", "Carry on.")]})
            briefing = later.inputs[0][0]
            assert briefing.id == BRIEFING_ID
            for text in ("move billing to the v2 API", "agent/wip", "Twelve call sites"):
                assert text in briefing.content
            assert [t.content for t in resume.agent.recent_turns(limit=2)] == ["Carry on.", "Continuing with charge()."]


class Killed(BaseException):
    """The process dies here: nothing handles it, as nothing runs in a killed process."""


def test_a_crash_in_the_middle_of_tool_calls_is_settled_on_resume(data):
    from langchain_core.tools import tool
    from polign_recall import ActionEnd

    collection = new_collection("lg")
    agent_id = "shop-" + uuid.uuid4().hex[:6]
    sent, invoices = [], {}
    state = {"client": None}

    def tools(kill_in_email):
        @tool
        def save_invoice(invoice: str, idempotency_key: str = "") -> str:
            """Save an invoice."""
            invoices.setdefault(idempotency_key, invoice)
            return f"saved {invoice}"

        @tool
        def send_email(subject: str) -> str:
            """Send an email."""
            sent.append(subject)
            if kill_in_email:
                # The mail went out; then the pod is gone, Recall subprocess
                # and all, before the tool could return.
                state["client"]._process.kill()
                raise Killed()
            return "sent"

        return [save_invoice, send_email]

    classes = {"save_invoice": "idempotent", "send_email": "external"}
    model = ScriptedChatModel([("save_invoice", {"invoice": "inv-17"}), ("send_email", {"subject": "Your car is ready"})])
    client = state["client"] = connect(data, collection)
    resume = RecallResume(agent_id, client=client, lease_ttl=5)
    graph = create_react_agent(model, [*resume.durable(tools(True), classes), *recall_tools(resume)],
                               pre_model_hook=resume.pre_model_hook, post_model_hook=resume.post_model_hook)
    with pytest.raises(Killed):
        graph.invoke({"messages": [("user", "Invoice A-17 and tell Maria.")]})
    client.close()
    assert sent == ["Your car is ready"]

    def sent_folder(action):
        return ActionEnd("done", resolution="found in the sent folder") if "Your car is ready" in action.args and sent else None

    with connect(data, collection) as second:
        later = ScriptedChatModel(["Invoice saved and Maria was told."])
        # The dead process's lease runs out within its TTL.
        deadline = time.monotonic() + 15
        while True:
            try:
                resume = RecallResume(agent_id, client=second, resolver=sent_folder).open()
                break
            except RecallError as exc:
                assert exc.code == "lease_held" and time.monotonic() < deadline
                time.sleep(0.5)
        with resume:
            graph = create_react_agent(later, [*resume.durable(tools(False), classes), *recall_tools(resume)],
                                       pre_model_hook=resume.pre_model_hook, post_model_hook=resume.post_model_hook)
            graph.invoke({"messages": [("user", "Carry on.")]})
            assert "Unfinished actions" not in later.inputs[0][0].content
            assert resume.agent.pending_actions() == []
            report = resume.settle()
            assert sorted(a.status for a in report.closed) == ["done"]
            assert report.closed[0].resolution == "found in the sent folder"
    # The email went out once; the invoice was saved once, under its key.
    assert sent == ["Your car is ready"]
    assert len(invoices) == 1 and "" not in invoices


def test_a_call_run_again_by_a_new_process_is_answered_from_its_record(data):
    # The same tool call, run by one process and then again by the next one,
    # as a checkpointed graph replaying its tool node after a crash does.
    from langchain_core.tools import tool

    collection = new_collection("lg")
    agent_id = "replay-" + uuid.uuid4().hex[:6]
    sent = []

    @tool
    def send_email(subject: str) -> str:
        """Send an email."""
        sent.append(subject)
        return f"sent {subject}"

    call = {"type": "tool_call", "name": "send_email", "args": {"subject": "Your car is ready"}, "id": "call_live_1"}
    results = []
    for _ in range(2):
        client = connect(data, collection)
        try:
            with RecallResume(agent_id, client=client) as resume:
                [send] = resume.durable([send_email], {"send_email": "external"})
                results.append(send.invoke(call).content)
        finally:
            client.close()
    assert sent == ["Your car is ready"]
    assert results == ["sent Your car is ready"] * 2

    client = connect(data, collection)
    try:
        agent = client.resume(agent_id)
        try:
            tool_turns = [t for t in agent.recent_turns(50) if t.role == "tool"]
            assert [t.content for t in tool_turns] == ["sent Your car is ready"]
            assert not agent.context.pending_actions
            assert agent.position.actions == 1  # one action for the two runs
        finally:
            agent.release()
    finally:
        client.close()


def test_a_checkpointed_graph_does_not_repeat_an_interrupted_email(data):
    # The process dies after the email goes out. On the same thread LangGraph
    # goes straight back to the tool node, before any briefing.
    from langchain_core.tools import tool
    from langgraph.checkpoint.memory import InMemorySaver

    collection = new_collection("lg")
    agent_id = "thread-" + uuid.uuid4().hex[:6]
    saver, config = InMemorySaver(), {"configurable": {"thread_id": "t"}}
    sent = []
    dying = None

    @tool
    def send_email(subject: str) -> str:
        """Send an email."""
        sent.append(subject)
        if dying is not None:
            dying._process.kill()
            raise Killed()
        return "sent"

    def build(model, resume):
        return create_react_agent(model, resume.durable([send_email], {"send_email": "external"}), checkpointer=saver,
                                  pre_model_hook=resume.pre_model_hook, post_model_hook=resume.post_model_hook)

    dying = connect(data, collection)
    model = ScriptedChatModel([("send_email", {"subject": "Your car is ready"})])
    graph = build(model, RecallResume(agent_id, client=dying, lease_ttl=5))
    with pytest.raises(Killed):
        graph.invoke({"messages": [("user", "Tell Maria.")]}, config, durability="sync")
    dying.close()
    dying = None

    with connect(data, collection) as second:
        deadline = time.monotonic() + 15
        while True:
            try:
                resume = RecallResume(agent_id, client=second).open()
                break
            except RecallError as exc:
                assert exc.code == "lease_held" and time.monotonic() < deadline
                time.sleep(0.5)
        with resume:
            graph = build(ScriptedChatModel(["I'll check the sent folder."]), resume)
            assert graph.get_state(config).next == ("tools",)
            result = graph.invoke(None, config)
            assert [a.status for a in resume.open_actions()] == ["unknown"]
    assert sent == ["Your car is ready"]
    answer = next(m for m in result["messages"] if m.type == "tool")
    assert answer.status == "error" and "may already have run" in answer.content


def test_an_open_call_under_the_same_lease_is_not_repeated(data):
    # What a process restored from an earlier snapshot finds: a call begun
    # under its own lease, still "started", that it does not remember.
    from langchain_core.tools import tool

    sent = []

    @tool
    def send_email(subject: str) -> str:
        """Send an email."""
        sent.append(subject)
        return "sent"

    args = {"subject": "Your car is ready"}
    with connect(data, new_collection("lg")) as client:
        with RecallResume("restored-" + uuid.uuid4().hex[:6], client=client) as resume:
            assert resume.agent.begin_action("send_email", "external", args, call_id="call_1").status == "started"
            [send] = resume.durable([send_email], {"send_email": "external"})
            answer = send.invoke({"type": "tool_call", "name": "send_email", "args": args, "id": "call_1"})
            assert answer.status == "error" and sent == []
            assert [a.status for a in resume.open_actions()] == ["unknown"]
            # A new call is not held up by the open one.
            assert send.invoke({"type": "tool_call", "name": "send_email", "args": args, "id": "call_2"}).content == "sent"
    assert sent == ["Your car is ready"]


def test_a_process_restored_from_a_snapshot_catches_up(data):
    # The process is put back where a snapshot was taken, with the records
    # holding what it did afterwards: an email sent and a reply.
    from langchain_core.tools import tool

    sent = []

    @tool
    def send_email(subject: str) -> str:
        """Send an email."""
        sent.append(subject)
        return "sent"

    args = {"subject": "Your car is ready"}
    with connect(data, new_collection("lg")) as client:
        with RecallResume("snap-" + uuid.uuid4().hex[:6], client=client) as resume:
            [send] = resume.durable([send_email], {"send_email": "external"})
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                graph = lambda model: create_react_agent(model, [send], pre_model_hook=resume.pre_model_hook,
                                                         post_model_hook=resume.post_model_hook)
            graph(ScriptedChatModel(["On it."])).invoke({"messages": [("user", "Tell Maria her car is ready.")]})

            snapshot = resume.agent.position
            done = send.invoke({"type": "tool_call", "name": "send_email", "args": args, "id": "call_lost"})
            assert done.content == "sent"
            resume.agent.record_turn("assistant", "Maria has her email.", message_id="lost-reply")
            resume.agent._position = snapshot  # restored

            # The model's next turn starts from what happened meanwhile.
            model = ScriptedChatModel([("send_email", args), "She already has it."])
            result = graph(model).invoke({"messages": [("user", "Did Maria get her email?")]})
            first = "\n".join(str(m.content) for m in model.inputs[0])
            assert "Maria has her email." in first and "send_email" in first
            assert len(resume.caught_up) == 1
            # It asked for the email again anyway, under a new call id, having
            # been briefed: that is its decision, and it runs.
            assert sent == ["Your car is ready", "Your car is ready"]
            assert result["messages"][-1].content == "She already has it."

            # Restored again, and this time the first write is a tool call the
            # model chose before it could know: it is not run.
            snapshot = resume.agent.position
            resume.agent.record_turn("assistant", "Told her twice now.", message_id="lost-reply-2")
            resume.agent._position = snapshot
            held = send.invoke({"type": "tool_call", "name": "send_email", "args": args, "id": "call_new"})
            assert held.status == "error" and "was not run" in held.content and "Told her twice now." in held.content
            assert len(sent) == 2 and len(resume.caught_up) == 2
            assert resume.open_actions() == []
            # The write after catching up is accepted.
            resume.record([])
            resume.agent.record_turn("assistant", "Carrying on.")


def test_parallel_tool_calls_in_one_step_all_run(data):
    # LangGraph runs the tool calls of one model turn in parallel. Each is a
    # write from the same position; polign-recall before 0.27.0 had all but
    # the first refused as if the process had been rolled back.
    from langchain_core.messages import AIMessage
    from langchain_core.tools import tool
    from langgraph.graph import END, START, MessagesState, StateGraph
    from langgraph.prebuilt import ToolNode

    sent = []

    @tool
    def send_email(to: str) -> str:
        """Send an email."""
        sent.append(to)
        time.sleep(0.02)
        return "sent"

    with connect(data, new_collection("lg")) as client:
        for run in range(5):
            with RecallResume(f"parallel-{run}-" + uuid.uuid4().hex[:6], client=client) as resume:
                builder = StateGraph(MessagesState)
                builder.add_node("tools", ToolNode(resume.durable([send_email], {"send_email": "external"}),
                                                   handle_tool_errors=False))
                builder.add_edge(START, "tools")
                builder.add_edge("tools", END)
                calls = [{"name": "send_email", "args": {"to": f"{run}-{k}"}, "id": f"call-{run}-{k}", "type": "tool_call"}
                         for k in range(3)]
                result = builder.compile().invoke({"messages": [AIMessage("", tool_calls=calls)]})
                answers = [m for m in result["messages"] if m.type == "tool"]
                assert [m.content for m in answers] == ["sent"] * 3
                assert resume.caught_up == [] and resume.open_actions() == []
    assert sorted(sent) == sorted(f"{run}-{k}" for run in range(5) for k in range(3))
