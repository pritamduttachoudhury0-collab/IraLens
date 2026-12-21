from iralens.search.coverage import assess_coverage
from iralens.search.engine import SearchEngine
from iralens.search.engines.base import SearchBackend
from iralens.search.schema import SearchHit, SearchOptions
from iralens.settings import Settings


def test_topical_page_without_requested_fix_is_not_reported_as_good_coverage():
    query = "Why does my sourdough starter smell like alcohol, and what should I do to fix it?"
    results = [{
        "title": "What Does Your Sourdough Starter Smell Like?",
        "snippet": "Science wants to know what your sourdough starter smells like.",
        "url": "https://example.org/sourdough-starter-smell",
    }]
    coverage = assess_coverage(query, results)
    assert coverage["requested_action"] == {"term": "fix", "status": "missing"}
    assert coverage["status"] == "low"
    assert "not instructions" in coverage["note"]


def test_action_evidence_can_use_a_known_synonym():
    query = "What should I do to fix a sourdough starter?"
    results = [{
        "title": "How to repair a sourdough starter",
        "snippet": "Repair the starter by feeding it regularly.",
        "url": "https://example.org/repair",
    }]
    coverage = assess_coverage(query, results)
    assert coverage["requested_action"] == {"term": "fix", "status": "matched"}
    assert coverage["status"] == "good"


def test_search_response_warns_when_topical_hit_lacks_action_evidence(tmp_path):
    class TopicOnlyBackend(SearchBackend):
        name = "topic-only"

        def search(self, query, filters, limit, context, *, offset=0):
            return [SearchHit(
                title="What Does Your Sourdough Starter Smell Like?",
                snippet="Science wants to know what your sourdough starter smells like.",
                url="https://example.org/sourdough-starter-smell",
                engine=self.name, position=1, query=query,
            )]

    settings = Settings(search_engines=("topic-only",), search_min_engines=1,
                        retry_base_delay_seconds=0, retry_max_delay_seconds=0)
    engine = SearchEngine(settings, backends={"topic-only": TopicOnlyBackend()})
    response = engine.search(
        "Why does my sourdough starter smell like alcohol, and what should I do to fix it?",
        options=SearchOptions(max_results=1, reformulate=False, cache="bypass"),
    )
    assert response.no_results_reason == "low_coverage"
    assert response.coverage["requested_action"] == {"term": "fix", "status": "missing"}
    assert "not instructions" in response.coverage["note"]


def test_non_action_question_keeps_topic_only_coverage_behavior():
    coverage = assess_coverage("What is the capital of Assam?", [{
        "title": "Dispur is the capital of Assam",
        "url": "https://example.org/assam",
    }])
    assert coverage["status"] == "good"
    assert coverage["requested_action"] is None
