"""Phase 4.2: business/professional relation vocabulary. New relations normalize
from their synonyms, feed the extraction prompt automatically, and reports_to is
functional (one line manager) while client/vendor/investor/advisor are not."""
import pytest

from relation_os.correct import FUNCTIONAL_RELATIONS, RuleCorrector
from relation_os.extract import (RELATIONS, normalize_relation, role_relation,
                                 role_walk)
from tests.conftest import make_engine


@pytest.mark.parametrize("raw,canon", [
    ("reports to", "reports_to"),
    ("reporting_to", "reports_to"),
    ("boss", "reports_to"),
    ("manages", "manages"),
    ("account manager", "manages"),
    ("customer", "client_of"),
    ("client", "client_of"),
    ("supplier", "vendor_of"),
    ("vendor", "vendor_of"),
    ("investor", "invested_in"),
    ("backer", "invested_in"),
    ("advisor", "advises"),
    ("mentor", "advises"),
])
def test_business_synonyms_normalize(raw, canon):
    assert normalize_relation(raw) == canon


def test_reports_to_is_functional_but_client_is_not():
    assert "reports_to" in FUNCTIONAL_RELATIONS
    assert "client_of" not in FUNCTIONAL_RELATIONS
    assert "invested_in" not in FUNCTIONAL_RELATIONS
    assert "advises" not in FUNCTIONAL_RELATIONS


def test_role_walk_for_business_roles():
    # "X's boss" -> the person X reports to (entity_b of "X reports_to boss").
    assert role_relation("boss") == "reports_to"
    assert role_walk("boss", "reports_to") == "object"
    # "Acme's account manager" -> the person who manages Acme (entity_a).
    assert role_relation("account manager") == "manages"
    assert role_walk("account manager", "manages") == "subject"


def test_extraction_prompt_lists_new_relations():
    from relation_os.llm_extract import LLMExtractor
    ex = LLMExtractor(provider="groq", api_key="x")
    seen = {}
    ex._call = lambda p: (seen.__setitem__("prompt", p)
                          or '{"people":[],"facts":[],"open_loops":[],"edges":[]}')
    ex.extract("hi", 0)
    # the prompt's relation list is generated from RELATIONS, so it updates free.
    for canon in ("reports_to", "client_of", "vendor_of", "invested_in", "advises"):
        assert canon in RELATIONS
        assert canon in seen["prompt"]


def _active_targets(e, relation):
    return {r["canonical_name"] for r in e.con.execute(
        "SELECT pb.canonical_name FROM edge e JOIN entity pb ON pb.id=e.entity_b "
        "WHERE e.tenant_id=? AND e.relation=? AND e.status='active'",
        (e.tenant_id, relation))}


def test_reports_to_retracts_the_old_manager():
    e = make_engine()
    e.ingest("person: Doshak; edge: user reports_to Doshak")
    # A correction to a new manager retracts the old edge (functional relation).
    RuleCorrector(e).apply("person: Meera; edge: user reports_to Meera")
    assert _active_targets(e, "reports_to") == {"Meera"}


def test_client_of_keeps_every_client():
    e = make_engine()
    e.ingest("person: Acme; edge: user client_of Acme")
    RuleCorrector(e).apply("person: Globex; edge: user client_of Globex")
    # many clients is not a contradiction — both stay active.
    assert _active_targets(e, "client_of") == {"Acme", "Globex"}
