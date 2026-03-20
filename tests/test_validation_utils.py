from agents.coder import _looks_like_python
from data_models import DesignNode, DesignState
from validation import sanitize_dsg, validate_dsg


def test_validate_dsg_requires_edges() -> None:
    dsg = DesignState(
        nodes={
            "a": DesignNode(node_id="a", node_kind="source", name="A"),
            "b": DesignNode(node_id="b", node_kind="sink", name="B"),
        },
        edges=[],
    )
    ok, msg = validate_dsg(dsg)
    assert not ok
    assert "no edges" in msg.lower()


def test_sanitize_dsg_connects_edge_less_nodes() -> None:
    dsg = DesignState(
        nodes={
            "a": DesignNode(node_id="a", node_kind="source", name="A"),
            "b": DesignNode(node_id="b", node_kind="process", name="B"),
            "c": DesignNode(node_id="c", node_kind="sink", name="C"),
        },
        edges=[],
    )
    out = sanitize_dsg(dsg)
    assert out is not None
    assert len(out.edges) == 2
    assert out.edges[0] == ["a", "b"]
    assert out.edges[1] == ["b", "c"]


def test_looks_like_python_rejects_reasoning_blob() -> None:
    assert not _looks_like_python("# Reasoning Process\nthis is not code")
    assert _looks_like_python("def f(x):\n    return x + 1\n")
