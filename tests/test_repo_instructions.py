"""Agents that write or judge code follow the repository's own instruction files."""
from __future__ import annotations

import os
import subprocess

import pytest

from utils.repo_instructions import MAX_CHARS, format_repo_instructions


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)

    def add(name, text):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    return root, add


def test_root_files_are_included_and_nested_ones_are_named(repo):
    root, add = repo
    add("AGENTS.md", "Use tabs.")
    add(".github/copilot-instructions.md", "Name tests well.")
    add("web/AGENTS.md", "Use React.")
    add("CONTRIBUTING.md", "Sign off.")
    block = format_repo_instructions({}, str(root))
    assert "Use tabs." in block and "Name tests well." in block
    assert "web/AGENTS.md" in block and "Use React." not in block
    assert "CONTRIBUTING.md has the rules" in block and "Sign off." not in block


def test_nothing_is_added_without_instructions(repo):
    assert format_repo_instructions({}, str(repo[0])) == ""
    assert format_repo_instructions({}, None) == ""
    assert format_repo_instructions({}, "/does/not/exist") == ""


@pytest.mark.skipif(os.name == "nt", reason="links need extra rights on Windows")
def test_links_are_followed_only_inside_the_repo(repo, tmp_path):
    root, add = repo
    (tmp_path / "secret").write_text("PRIVATE KEY")
    add("AGENTS.md", "Use tabs.")
    os.symlink("AGENTS.md", root / "CLAUDE.md")
    os.symlink(tmp_path / "secret", root / ".cursorrules")
    block = format_repo_instructions({}, str(root))
    assert block.count("Use tabs.") == 1 and "PRIVATE KEY" not in block


def test_long_files_are_cut_and_say_so(repo):
    root, add = repo
    add("AGENTS.md", "x" * (MAX_CHARS + 500))
    add("CLAUDE.md", "Use tabs.")
    block = format_repo_instructions({}, str(root))
    assert len(block) < MAX_CHARS + 2000
    assert "Read the rest of AGENTS.md" in block and "### CLAUDE.md\n[Not shown" in block


def test_a_file_kept_out_of_git_is_read_from_the_users_checkout(repo, tmp_path):
    root, add = repo
    clone = tmp_path / "clone"
    clone.mkdir()
    add("CLAUDE.md", "Use tabs.")
    add("AGENTS.md", "edited, not committed")
    (clone / "AGENTS.md").write_text("committed")
    task = {"metadata_json": {"checkout": {"source": str(root), "path": str(clone)}}}
    block = format_repo_instructions(task, str(clone))
    assert "Use tabs." in block and "the user's own copy" in block
    assert "committed" in block and "edited, not committed" not in block


def test_every_agent_that_writes_or_judges_code_gets_them(repo, monkeypatch):
    import agents.review_synthesizer.llm as synth
    import agents.reviewer.llm as rev
    from agents.coding.llm import _build_user_content
    from agents.evidence_collector.agent import EvidenceCollectorAgent
    from agents.qa.llm import _build_qa_context
    root, add = repo
    add("AGENTS.md", "Use tabs.")
    ws, sent = str(root), []
    task = {"task_id": "t", "description": "d", "workspace_path": ws}
    for mod in (synth, rev):
        monkeypatch.setattr(mod, "run_with_tools",
                            lambda messages, *a, **k: sent.append(messages[1]["content"]) or "{}")
    rev.generate_review(task, {}, {})
    rev.generate_pr_review(task, {}, "diff")
    synth.synthesize_review(task, {}, {}, ws)
    sent += [_build_user_content(task, ws, None, None, 0, 3), _build_qa_context(task, [], {}, ws),
             EvidenceCollectorAgent()._build_user_message(task, None, ws)]
    assert len(sent) == 6 and all("Use tabs." in s for s in sent)
