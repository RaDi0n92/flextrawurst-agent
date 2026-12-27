import hashlib
import json

import pytest

import portfolio_archaeology_harness as harness


@pytest.fixture
def synthetic_project(tmp_path, monkeypatch):
    """Create an isolated fixture; never read the real portfolio tree in tests."""
    root = tmp_path / "synthetic-portfolio"
    root.mkdir()

    def write(relative, text):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def write_json(relative, value):
        return write(relative, json.dumps(value, ensure_ascii=False, indent=2) + "\n")

    de_text = "SYNTHETIC ONLY — deutsche Regeldatei für Tests.\n"
    en_text = "SYNTHETIC ONLY — English rules fixture for tests.\n"
    de_path = write("00_ARCHAEOLOGIE_ARBEITSVERFASSUNG_DE.md", de_text)
    en_path = write("00_ARCHAEOLOGY_WORK_CONSTITUTION_EN.md", en_text)

    system_body = "synthetic-system"
    context_body = "synthetic-context"
    write("PORTFOLIO/START.md", (
        f"[{system_body}](01_WAS_ENTSTANDEN_IST/{system_body}/LESEN.md)\n"
        f"[{context_body}](02_WIE_ES_DAZU_KAM/{context_body}/LESEN.md)\n"
    ))
    write(f"PORTFOLIO/01_WAS_ENTSTANDEN_IST/{system_body}/LESEN.md", "Synthetic system entry.\n")
    write(f"PORTFOLIO/02_WIE_ES_DAZU_KAM/{context_body}/LESEN.md", "Synthetic context entry.\n")
    write("PORTFOLIO/02_WIE_ES_DAZU_KAM/CHRONOLOGIE.md", "Synthetic chronology.\n")
    write("PORTFOLIO/03_ENTWICKLUNGSLINIEN.md", "Synthetic development line.\n")
    write("PORTFOLIO/EVIDENCE/synthetic.md", "Synthetic evidence only.\n")
    write("PORTFOLIO/EVIDENCE/synthetic.py", "VALUE = 'synthetic'\n")
    write_json("PORTFOLIO/EVIDENCE/synthetic.json", {"source": "synthetic-fixture"})
    (root / "ARCHIVE_LEGACY").mkdir()
    (root / "CANONICAL").mkdir()

    ledger = {
        "updated_date": "2026-10-02",
        "historical_metrics_snapshot": {
            "unrepresented_live_markdown_at_snapshot": {"files": 1}
        },
        "metrics_note": "keine Live-Inventur — synthetischer Fixture",
        "intentional_or_dynamic_groups": ["synthetic-fixture"],
        "export_compaction": {"markdown_working_ceiling": 444},
        "rule": "Synthetic tests must not inspect the real portfolio tree.",
    }
    write_json("00_SOURCE_CLASS_LEDGER.json", ledger)

    case_studies = [
        {"title": f"Synthetic case {index}", "evidence_anchors": [f"synthetic-anchor-{index}"]}
        for index in range(7)
    ]
    write_json("00_CASE_STUDY_FRAMEWORK.json", {
        "updated_date": "2026-10-02",
        "status": "editorial_v1_written",
        "required_sequence": ["Was nicht funktionierte"],
        "rules": ["Use synthetic evidence in tests."],
        "case_studies": case_studies,
    })

    config = {
        "activation": "explicit_opt_in",
        "startup_hook": False,
        "wrap_existing_tools": False,
        "read_only_context": True,
        "constitution_de": de_path.name,
        "constitution_en": en_path.name,
        "current_state": "00_CURRENT_RESEARCH_STATE.json",
        "source_class_ledger": {"enabled": True, "mode": "warn_only", "path": "00_SOURCE_CLASS_LEDGER.json"},
        "case_study_framework": {"enabled": True, "mode": "warn_only", "path": "00_CASE_STUDY_FRAMEWORK.json"},
        "navigation_harness": {
            "enabled": True,
            "mode": "warn_only",
            "promotion_status": "promoted",
            "promoted_portfolio_root": "PORTFOLIO",
            "consolidation_policy": {
                "primary_system_bodies": [system_body],
                "remaining_context_categories": [context_body],
            },
            "legacy_archive_root": "ARCHIVE_LEGACY",
            "canonical_physical_truth": "CANONICAL",
            "derived_navigation_policy": "reference_only_no_pack_copies",
        },
        "profile_development_lens": {
            "enabled": True,
            "mode": "warn_only",
            "claim_checks": {"overclaim_warning": True, "stale_or_provenance_warning": True},
            "physical_policy": {"do_not_create_per_system_meta_files": True},
        },
        "preferred_term_de": "Portfolio-Arbeitsrahmen",
        "document_budget": {
            "hard_max": 444,
            "working_ceiling": 444,
            "expected_range": [222, 444],
            "quota": False,
            "may_exceed_when_unique_reader_value_justifies_it": False,
        },
        "evidence_artifact_policy": {"count_cap": None},
        "publication_model": {
            "principle": "one_evidence_base_many_traceable_views",
            "stages_not_export_layers": ["draft", "review"],
        },
        "case_study_contract": {
            "preferred_sequence": ["was_nicht_funktionierte_oder_begrenzt_war"],
            "must_not": ["invent_causality"],
        },
    }
    write_json("00_PORTFOLIO_ARCHAEOLOGY_HARNESS.json", config)

    state = {
        "mode": "chronological_archaeology",
        "current_period": "synthetic-test-period",
        "last_completed": {"summary": "synthetic fixture only"},
        "next_action": {"action": "continue synthetic test"},
        "rules_hashes": {
            "de_sha256": hashlib.sha256(de_text.encode("utf-8")).hexdigest(),
            "en_sha256": hashlib.sha256(en_text.encode("utf-8")).hexdigest(),
        },
    }
    write_json("00_CURRENT_RESEARCH_STATE.json", state)
    monkeypatch.setattr(harness, "DEFAULT_PROJECT_ROOT", root)
    return root


def test_synthetic_project_context_loads(synthetic_project):
    result = harness.build_context()
    assert result["active"] is True
    assert result["project_root"] == str(synthetic_project.resolve())
    assert result["mode"] == "chronological_archaeology"
    assert "hard_constraints" in result
    assert "next_action" in result
    assert "navigation_harness" in result
    assert result["navigation_harness"]["mode"] == "warn_only"
    assert result["navigation_harness"]["promotion_status"] == "promoted"
    assert result["navigation_harness"]["promoted_root_available"] is True
    assert result["navigation_harness"]["start_exists"] is True
    assert result["navigation_harness"]["healthy"] is True
    assert result["navigation_harness"]["broken_links"] == []
    assert result["navigation_harness"]["lesen_md_optional"] is True
    assert result["navigation_harness"]["derived_navigation_policy"] == "reference_only_no_pack_copies"


def test_synthetic_project_hashes_are_synchronized(synthetic_project):
    result = harness.check()
    assert result["ok"] is True
    assert result["drift"]["rules_in_sync"] is True
    assert not any("hash-synchron" in warning for warning in result["warnings"])


def test_navigation_harness_is_warn_only(synthetic_project):
    result = harness.check()
    nav = result["navigation_harness"]
    assert nav["enabled"] is True
    assert nav["mode"] == "warn_only"
    assert nav["goal"] == "natural_research_landscape_with_internal_raw_truth"
    assert nav["promotion_status"] == "promoted"
    assert nav["healthy"] is True
    assert nav["legacy_archived"] is True
    assert nav["canonical_truth_available"] is True
    minimum_structural_files = len(nav["system_bodies"]) + len(nav["context_bodies"]) + 1
    assert nav["visible_file_count"] >= minimum_structural_files
    assert nav["missing_system_bodies"] == []
    assert nav["missing_context_bodies"] == []
    assert nav["missing_lesen_files"] == []
    assert nav["broken_links"] == []
    assert result["ok"] is True


def test_full_rules_are_opt_in(synthetic_project):
    compact = harness.build_context(include_full_rules=False)
    full = harness.build_context(include_full_rules=True)
    assert "constitution_de" not in compact
    assert "constitution_de" in full
    assert "constitution_en" in full
    assert isinstance(full["current_state"], dict)


def test_harness_refuses_unrelated_root(tmp_path, synthetic_project):
    with pytest.raises(harness.PortfolioHarnessError):
        harness.build_context(project_root=str(tmp_path / "unrelated"))


def test_harness_is_read_only_for_project_files(synthetic_project):
    watched = [
        synthetic_project / "00_ARCHAEOLOGIE_ARBEITSVERFASSUNG_DE.md",
        synthetic_project / "00_ARCHAEOLOGY_WORK_CONSTITUTION_EN.md",
        synthetic_project / "00_CURRENT_RESEARCH_STATE.json",
        synthetic_project / "00_SOURCE_CLASS_LEDGER.json",
        synthetic_project / "00_CASE_STUDY_FRAMEWORK.json",
    ]
    before = {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in watched}
    harness.build_context(include_full_rules=True)
    after = {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in watched}
    assert before == after


def test_profile_development_lens_is_exposed(synthetic_project):
    result = harness.build_context()
    lens = result["profile_development_lens"]
    assert lens["enabled"] is True
    assert lens["mode"] == "warn_only"
    assert lens["claim_checks"]["overclaim_warning"] is True
    assert lens["claim_checks"]["stale_or_provenance_warning"] is True
    assert lens["physical_policy"]["do_not_create_per_system_meta_files"] is True


def test_portfolio_arbeitsrahmen_exposes_file_budget_and_case_study_contract(synthetic_project):
    result = harness.build_context()
    config = result["harness_config"]
    assert config["preferred_term_de"] == "Portfolio-Arbeitsrahmen"
    assert config["document_budget"]["hard_max"] == 444
    assert config["document_budget"]["working_ceiling"] == 444
    assert config["document_budget"]["expected_range"] == [222, 444]
    assert config["document_budget"]["quota"] is False
    assert config["document_budget"]["may_exceed_when_unique_reader_value_justifies_it"] is False
    assert config["evidence_artifact_policy"]["count_cap"] is None
    assert config["publication_model"]["principle"] == "one_evidence_base_many_traceable_views"
    assert "stages_not_export_layers" in config["publication_model"]
    assert "was_nicht_funktionierte_oder_begrenzt_war" in config["case_study_contract"]["preferred_sequence"]
    assert "invent_causality" in config["case_study_contract"]["must_not"]
    inventory = result["artifact_inventory"]
    assert inventory["markdown_files"] >= inventory["visible_portfolio_markdown_files"]
    assert inventory["preferred_primary_evidence_formats"][".py"] > 0
    assert inventory["preferred_primary_evidence_formats"][".json"] > 0

def test_source_class_ledger_is_exposed_and_warn_only(synthetic_project):
    result = harness.build_context()
    ledger = result["source_class_ledger"]
    assert ledger["enabled"] is True
    assert ledger["mode"] == "warn_only"
    assert ledger["available"] is True
    assert ledger["updated_date"] == "2026-10-02"
    assert ledger["historical_metrics_snapshot"]["unrepresented_live_markdown_at_snapshot"]["files"] >= 1
    assert "keine Live-Inventur" in ledger["metrics_note"]
    assert len(ledger["intentional_or_dynamic_groups"]) >= 1
    assert ledger["export_compaction"]["markdown_working_ceiling"] == 444


def test_case_study_framework_is_exposed(synthetic_project):
    result = harness.build_context()
    cases = result["case_study_framework"]
    assert cases["enabled"] is True
    assert cases["mode"] == "warn_only"
    assert cases["available"] is True
    assert cases["status"] == "editorial_v1_written"
    assert len(cases["case_studies"]) == 7
    assert "Was nicht funktionierte" in cases["required_sequence"]
    assert all(case.get("evidence_anchors") for case in cases["case_studies"])
