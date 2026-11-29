from unittest.mock import Mock

from memos.project_memory.add_index import index_changeset


def test_attachment_indexes_entries_without_touching_the_topic_vector():
    embed = Mock(return_value=[[0.5, 0.5, 0.5]])
    changeset = {
        "attachment": {"key": "batch"},
        "topics": [
            {
                "topic": {
                    "topic_name": "Queue",
                    "topic_summary": "Old overview",
                    "topic_description": "Old description",
                    "timeline": [{"id": "release", "content": "Release prepared"}],
                }
            }
        ],
        "warnings": [],
    }
    edit = index_changeset(changeset, embed, 3, model_id="entry-model")["topics"][0]
    embed.assert_called_once_with(["Release prepared"])
    assert edit["item_embeddings"] == {"release": "[0.5,0.5,0.5]"}
    assert "embedding" not in edit
