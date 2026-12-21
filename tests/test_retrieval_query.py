def test_self_contained_question_is_searched_alone(components):
    chat = components.chat
    history = [{"role": "user", "content": "How do I reset my Beacon password?"},
               {"role": "assistant", "content": "..."}]
    q = "Can I get a refund for my annual plan?"
    assert chat._retrieval_query(history, q) == q


def test_short_follow_up_includes_previous_question(components):
    chat = components.chat
    history = [{"role": "user", "content": "How do I factory reset a node?"},
               {"role": "assistant", "content": "..."}]
    assert chat._retrieval_query(history, "and for satellites?") == (
        "How do I factory reset a node? and for satellites?")
