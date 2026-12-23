"""The project's own files: read again when they change, and added to when a person confirms a fact."""

from __future__ import annotations

import os

import pytest

from marketing_agent.errors import ConfigError
from marketing_agent.knowledge import MAX_DOC_CHARS, NO_CLAIMS, add_claim, load_knowledge
from marketing_agent.pipeline import Pipeline


def test_the_first_confirmed_claim_replaces_the_placeholder(tmp_path):
    claims = tmp_path / "claims.md"
    claims.write_text(f"# Approved claims\n\nStatements agents may repeat.\n\n{NO_CLAIMS}\n")
    add_claim(tmp_path, "It is  free\nfor schools.")
    add_claim(tmp_path, "It runs in the browser.")
    assert claims.read_text() == (
        "# Approved claims\n\nStatements agents may repeat.\n\n- It is free for schools.\n"
        "- It runs in the browser.\n"
    )


def test_a_project_without_a_claims_file_gets_one(tmp_path):
    add_claim(tmp_path, "It is free.")
    assert (tmp_path / "claims.md").read_text() == "# Approved claims\n\n- It is free.\n"


def test_a_claim_nobody_would_read_is_refused(tmp_path):
    claims = tmp_path / "claims.md"
    claims.write_text("- " + "x" * (MAX_DOC_CHARS - 10) + "\n")
    before = claims.read_text()
    with pytest.raises(ConfigError, match="is full"):
        add_claim(tmp_path, "One more thing that is true.")
    assert claims.read_text() == before


def test_links_in_confirmed_claims_are_known(app):
    app.remember("The recording is at https://videos.example/talk.")
    assert "https://videos.example/talk" in app.kb.known_urls()


def test_jobs_read_changed_files_again(app):
    facts = app.cfg.knowledge_dir / "facts.yaml"
    before = app.kb
    app.refresh()
    assert app.kb is before  # nothing changed, nothing read
    facts.write_text(facts.read_text().replace("Five invoices a month", "Ten invoices a month"))
    app.refresh()
    assert "Ten invoices a month are free. More cost 9 euros a month." in app.kb.facts.facts
    voice = app.cfg.knowledge_dir / "voice.nl.md"
    voice.write_text("Kort en vriendelijk.")
    Pipeline(app).run_job("prepare")
    assert app.kb.voice_for("nl") == "Kort en vriendelijk."


def test_the_product_may_still_be_called_program(app):
    facts = app.cfg.knowledge_dir / "facts.yaml"
    facts.write_text(facts.read_text().replace("\nproduct:\n", "\nprogram:\n"))
    app.refresh()
    assert app.kb.facts.product.name == "Example Invoices"


def test_a_broken_file_stops_the_job_and_keeps_what_was_read(app):
    facts = app.cfg.knowledge_dir / "facts.yaml"
    text, kb = facts.read_text(), app.kb
    facts.write_text(text.replace("organization:", "organisation:"))
    with pytest.raises(ConfigError, match="organization"):
        Pipeline(app).run_job("prepare")
    assert app.kb is kb
    facts.write_text(text)
    os.utime(facts, ns=(1, 1))  # another time stamp, as after saving it again
    Pipeline(app).run_job("prepare")
    assert load_knowledge(app.cfg.knowledge_dir) == app.kb
