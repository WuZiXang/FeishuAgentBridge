import re

from bridge.paths import CATALOG_PATH, ROOT
from bridge.prompts import CATALOG_HINT

AI = CATALOG_PATH.parent


def section(text: str, title: str) -> str:
    marker = f"## {title}\n"
    start = text.index(marker) + len(marker)
    rest = text[start:]
    match = re.search(r"\n## ", rest)
    return rest[: match.start()] if match else rest


def arrow_target(line: str) -> str | None:
    match = re.search(r"→\s*\[[^\]]*\]\(([^)]+)\)", line)
    if not match:
        return None
    return match.group(1).replace("\\", "/")


def lines_to(body: str, target: str) -> list[str]:
    return [line for line in body.splitlines() if arrow_target(line) == target]


def test_catalog_hint_stays_the_four_files():
    assert str(AI / "README.md") in CATALOG_HINT
    assert str(CATALOG_PATH) in CATALOG_HINT
    assert r"AIWorkFlow/README.md" in CATALOG_HINT
    assert r"AIWorkFlow/CATALOG.md" in CATALOG_HINT
    assert "Rules.md" not in CATALOG_HINT
    assert "Routes.md" not in CATALOG_HINT


def test_readme_only_tells_how_to_browse():
    readme = (AI / "README.md").read_text(encoding="utf-8")
    for phrase in ("每层只写什么", "不要冗余", "改了要改哪里", "以后怎么改", "Rules.md"):
        assert phrase not in readme


def test_distill_is_a_catalog_chapter():
    catalog = CATALOG_PATH.read_text(encoding="utf-8")
    modules = section(catalog, "子模块")
    required = section(catalog, "条件必读")
    assert modules.count("](Distill/CATALOG.md)") == 1
    assert len(lines_to(required, "Distill/CATALOG.md")) == 1
    assert "并没有要提炼" in lines_to(required, "Distill/CATALOG.md")[0]
    chapter = (AI / "Distill" / "CATALOG.md").read_text(encoding="utf-8")
    assert lines_to(section(chapter, "条件必读"), "Distill.md")
    body = (AI / "Distill" / "Distill.md").read_text(encoding="utf-8")
    assert body.strip()
    files = [AI / "README.md", AI / "CATALOG.md"]
    files.extend(AI.glob("*/*.md"))
    files.extend(AI.glob("*/*/*.md"))
    for path in files:
        assert path.read_text(encoding="utf-8").strip(), path


def test_chapter_entries_do_not_list_skill_md():
    for path in AI.glob("*/CATALOG.md"):
        entry = section(path.read_text(encoding="utf-8"), "入口")
        assert "SKILL.md" not in entry, path


def test_all_internal_document_links_resolve():
    pages = [ROOT / "README.md", ROOT / "CLAUDE.md", *AI.rglob("*.md")]
    for page in pages:
        for link in re.findall(r"\]\(([^)]+)\)", page.read_text(encoding="utf-8")):
            if link.startswith(("https://", "http://", "#")):
                continue
            dest = (page.parent / link.split("#", 1)[0]).resolve()
            assert dest.is_relative_to(ROOT) and dest.is_file(), (page, link)


def test_setup_guide_explains_optional_startup():
    setup = (AI / "Bridge" / "Setup.md").read_text(encoding="utf-8")
    assert lines_to(section((AI / "Bridge" / "CATALOG.md").read_text(encoding="utf-8"), "条件必读"), "Setup.md")
    assert "主动询问" in section(setup, "交给安装 Agent")
    startup = section(setup, "开机自动启动")
    assert "明确同意" in startup and "app.py" in startup and "保持现有设置" in startup
