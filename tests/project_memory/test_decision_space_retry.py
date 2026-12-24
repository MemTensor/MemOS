"""A failed Decision judgment must not lose a sibling Timeline or affect a second Space."""

from types import SimpleNamespace

from tests.project_memory import test_add_runtime as queue
from tests.project_memory.helpers import drain, extract_reply, status_reply
from tests.project_memory.test_add_topics import hub_for


store = queue.store
add_store = queue.add_store


def test_two_spaces_keep_valid_decisions_despite_repeated_invalid_sibling(store, project_db):
    with store.transaction() as cur:
        cur.execute(
            "INSERT INTO spaces (id, space_name, project_id) VALUES ('other','T','project')"
        )
    reports = [
        "Acceptance covers the gateway only.",
        "The response deadline is 36 seconds.",
        "Gateway validation finished.",
    ]
    messages = [
        {
            "message_id": f"m{i}",
            "role": "assistant" if i % 2 else "user",
            "content": reports[i // 2] if i in (0, 2, 4) else "Acknowledged.",
        }
        for i in range(16)
    ]

    def run(space):
        hub = hub_for()
        normal = hub.write.side_effect
        calls = []

        def write(scope, prompt, inputs):
            if scope.startswith("episode.extract.") or scope == "episode.summary":
                drafts = [
                    {
                        "kind": "timeline" if i == 2 else "decision",
                        "message_id": f"m{i * 2}",
                        "content": text,
                        "quote": text,
                    }
                    for i, text in enumerate(reports)
                ]
                return extract_reply(scope, {"episode_summary": "Gateway review", "drafts": drafts})
            if scope != "dec.status":
                return normal(scope, prompt, inputs)
            calls.append(inputs)
            reply = status_reply(inputs)
            # This model never repairs the deadline action. Valid siblings must
            # survive, including re-filing in the later Formation pass.
            if space == "test":
                bad = next(
                    row["id"] for row in inputs["new_decisions"] if row["content"] == reports[1]
                )
                next(a for a in reply["actions"] if a["id"] == bad)["id"] = "d9"
            return reply

        hub.write.side_effect = write
        runtime = queue._runtime(store, project_db, hub, formation_count=1)
        task = runtime.accept(
            SimpleNamespace(
                project_id="project",
                user_id="member",
                session_id=f"session-{space}",
                space_ids=[space],
                messages=messages,
            )
        )
        runtime.acceptance.close_open(space)
        drain(project_db, runtime.steps)
        runtime.form_space(space)
        result = runtime.status(task["task_id"], "member")
        assert result["status"] == "completed"
        assert len(calls) == 1
        assert "previous_actions" not in calls[0]
        (topic,) = store.read_topics(space)
        expected = reports[:1] if space == "test" else reports[:2]
        assert sorted(d["content"] for d in topic["decisions"]) == sorted(expected)
        with store.transaction(readonly=True) as cur:
            cur.execute(
                "SELECT content,status FROM project_entries WHERE space_id=%s "
                "AND entry_type='decision' ORDER BY content",
                (space,),
            )
            assert [(r["content"], r["status"]) for r in cur.fetchall()] == [
                (t, 0) for t in sorted(expected)
            ]
        assert [e["content"] for e in topic["timeline"]] == reports[2:]

    run("test")
    run("other")
