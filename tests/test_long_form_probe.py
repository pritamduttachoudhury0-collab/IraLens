from scripts.long_form_probe import _command_escape, _step_summary


def test_github_step_summary_escapes_provider_and_query_text():
    summary = _step_summary({
        "queries": [{
            "query": "<script>alert('x')</script>",
            "query_forms": [{"text": "Python docs", "strategy": "official_docs"}],
            "results": [{"title": "<img src=x>", "url": "https://example.test/"}],
        }],
    })
    assert "&lt;script&gt;" in summary
    assert "&lt;img" in summary
    assert "<script>" not in summary
    assert "<img" not in summary
    assert "official_docs" in summary


def test_workflow_command_escape_blocks_forged_annotations():
    escaped = _command_escape("ok\n::error::forged%")
    assert escaped == "ok%0A::error::forged%25"
