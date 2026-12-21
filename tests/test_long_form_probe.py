from scripts.long_form_probe import _step_summary


def test_github_step_summary_escapes_provider_and_query_text():
    summary = _step_summary({
        "queries": [{
            "query": "<script>alert('x')</script>",
            "results": [{"title": "<img src=x>", "url": "https://example.test/"}],
        }],
    })
    assert "&lt;script&gt;" in summary
    assert "&lt;img" in summary
    assert "<script>" not in summary
    assert "<img" not in summary
