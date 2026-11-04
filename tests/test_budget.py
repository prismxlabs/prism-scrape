import pytest

from prism_scrape.budget import BudgetExceeded, charge, spent


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("PRISM_SCRAPE_STATE", str(tmp_path / "state.db"))
    monkeypatch.delenv("PRISM_SCRAPE_BUDGET_FETCHER_FIRECRAWL", raising=False)
    monkeypatch.delenv("PRISM_SCRAPE_BUDGET_CHAT_FIRECRAWL", raising=False)


def test_fetcher_cap_does_not_spend_the_chat_lane(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_MAX_PER_PROCESS", "1")
    monkeypatch.setenv("PRISM_FIRECRAWL_MAX_PER_PROCESS", "1")
    charge("fetcher", "firecrawl")
    with pytest.raises(BudgetExceeded, match="budget"):
        charge("fetcher", "firecrawl")
    charge("chat", "firecrawl")
    assert spent("fetcher", "firecrawl") == 1
    assert spent("chat", "firecrawl") == 1


def test_direct_is_not_metered():
    charge("fetcher", "direct")
    charge("chat", "direct")
    assert spent("fetcher", "direct") == 0
