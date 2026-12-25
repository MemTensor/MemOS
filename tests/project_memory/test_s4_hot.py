from memos.project_memory.entry_hot import HotQueues


def test_queue_capacity_order_and_expired_token():
    queues = HotQueues(2)
    order = [("a", "t1", ["decision:x"]), ("b", "t2", ["decision:x"]), ("c", "t3", ["decision:x"])]
    assert not queues.enter("s", "c", "t3", ["decision:x"], order)
    assert queues.enter("s", "a", "t1", ["decision:x"], order)
    assert not queues.enter("s", "b", "t2", ["decision:x"], order)
    assert queues.enter("s", "d", "t4", ["experience:x"], [("d", "t4", ["experience:x"])])
    assert queues.enter("other", "b", "t2", ["decision:x"], order[1:])
    # A renewed claim replaces the dead holder. Late cleanup must not release its successor.
    assert queues.enter("s", "a", "t5", ["decision:x"], [("a", "t5", ["decision:x"]), *order[1:]])
    queues.release("s", "t1")
    assert not queues.enter(
        "s", "b", "t2", ["decision:x"], [("a", "t5", ["decision:x"]), *order[1:]]
    )
    queues.release("s", "t5")
    assert queues.enter("s", "b", "t2", ["decision:x"], order[1:])
    queues.release("s", "t2")
    queues.release("s", "t4")
    queues.release("other", "t2")
    assert not queues.queues


def test_multiple_targets_never_partially_acquired():
    q = HotQueues(4)
    entries = [("a", "t1", ["x"]), ("b", "t2", ["x", "y"])]
    assert not q.enter("s", "b", "t2", ["x", "y"], entries)
    assert q.enter("s", "a", "t1", ["x"], entries)
    assert q.enter("s", "z", "t3", ["y"], [("z", "t3", ["y"])])


def test_published_sibling_is_not_held_by_a_still_live_claim():
    q = HotQueues(8)
    assert q.enter("s", "one", "t1", ["x", "y"], [("one", "t1", ["x", "y"])])
    order = [("one", "t1", ["y"]), ("two", "t2", ["x", "y"])]
    assert q.enter("s", "two", "t2", ["x"], order)
    assert not q.enter("s", "two", "t2", ["y"], order)
    q.release("s", "t1")
    assert q.held("s", "t2") == ["x"]
