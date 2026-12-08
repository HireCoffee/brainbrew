"""Stage only released student material, then render it with Quarto.

Private content is never a Quarto project root or a Pages artifact.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import html
from itertools import groupby
import json
from pathlib import Path
import re
import shutil
import subprocess
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import urlopen
from zoneinfo import ZoneInfo

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SITE_URL = "https://hirecoffee.github.io/brainbrew/"
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
MONTHS = ("", "janvier", "février", "mars", "avril", "mai", "juin", "juillet",
          "août", "septembre", "octobre", "novembre", "décembre")
SUFFIXES = {".ipynb", ".py", ".sh", ".bash", ".r", ".jl", ".sql", ".csv", ".tsv",
            ".json", ".yaml", ".yml", ".toml", ".txt", ".wav", ".mp3", ".flac",
            ".png", ".jpg", ".jpeg", ".svg", ".webp", ".parquet", ".onnx"}


def timestamp(value):
    if value is None:
        return None
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("starts_at doit inclure un fuseau explicite, par exemple +01:00")
    return parsed


def catalog(path):
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("courses"), list):
        raise ValueError("catalog.yml doit contenir une liste courses")
    seen = set()
    for course in data["courses"]:
        slug(course["id"])
        if course["id"] in seen:
            raise ValueError("Identifiant de cours dupliqué")
        seen.add(course["id"])
        ZoneInfo(course["timezone"])
        session_ids = set()
        for session in course["sessions"]:
            slug(session["id"])
            if session["id"] in session_ids:
                raise ValueError("Identifiant de séance dupliqué")
            session_ids.add(session["id"])
            timestamp(session.get("starts_at"))
            if not isinstance(session.get("ready"), bool):
                raise ValueError("ready doit être un booléen")
    return data


def slug(value):
    if not isinstance(value, str) or not SLUG.fullmatch(value):
        raise ValueError("Identifiant invalide")
    return value


def released(session, now):
    start = timestamp(session.get("starts_at"))
    return session["ready"] and start is not None and now >= start


def date_label(session, course):
    start = timestamp(session.get("starts_at"))
    if start is None:
        return "Date à confirmer"
    dt = start.astimezone(ZoneInfo(course["timezone"]))
    offset = dt.strftime("%z")
    return (f"{dt.day} {MONTHS[dt.month]} {dt.year} à {dt:%H}h{dt:%M} "
            f"({course['timezone']}, UTC{offset[:3]}:{offset[3:]})")


def private_file(root, relative):
    """Confine each explicitly selected path; reject symlink components."""
    root = Path(root)
    if root.is_symlink():
        raise ValueError("Le répertoire étudiant ne peut pas être un lien symbolique")
    root = root.resolve()
    rel = Path(relative)
    if rel.is_absolute() or not rel.parts or any(p in {"..", "."} or p.startswith(".") for p in rel.parts):
        raise ValueError("Chemin de ressource invalide")
    candidate = root
    for part in rel.parts:
        candidate = candidate / part
        if candidate.is_symlink():
            raise ValueError("Les liens symboliques ne sont pas publiables")
    if not candidate.resolve().is_relative_to(root) or not candidate.is_file():
        raise ValueError("Ressource étudiante absente ou hors du répertoire autorisé")
    return candidate


def clean_notebook(source, destination):
    nb = json.loads(source.read_text(encoding="utf-8"))
    if nb.get("nbformat") != 4 or not isinstance(nb.get("cells"), list):
        raise ValueError("Notebook Jupyter v4 attendu")
    # Keep source code and Markdown; discard outputs, widgets and private metadata.
    nb["metadata"] = {k: v for k, v in nb.get("metadata", {}).items()
                      if k in {"kernelspec", "language_info"}}
    for cell in nb["cells"]:
        cell["metadata"] = {}
        if cell["cell_type"] == "code":
            cell["outputs"] = []
            cell["execution_count"] = None
    destination.write_text(json.dumps(nb, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def document(title, body, **metadata):
    header = {"title": title, "engine": "markdown", "execute": {"enabled": False}}
    header.update(metadata)
    return "---\n" + yaml.safe_dump(header, allow_unicode=True, sort_keys=False) + "---\n\n" + body + "\n"


def article_body(source):
    text = source.read_text(encoding="utf-8")
    # Page metadata is controlled by the engine; author the article in Markdown/LaTeX.
    if text.startswith("---\n"):
        parts = text.split("\n---", 1)
        if len(parts) != 2:
            raise ValueError("En-tête YAML de l'article non terminé")
        text = parts[1].lstrip("\r\n")
    return text


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def article_chapters(body: str) -> list[tuple[str, str, str]]:
    """Split at article-level headings, with optional editorial part markers."""
    chapters = []
    part, title = "Lecture", "Introduction"
    lines: list[str] = []
    fence = None
    divs: list[int] = []

    def finish():
        if any(line.strip() for line in lines):
            chapters.append((part, title, "".join(lines).strip()))
        lines.clear()

    for line in body.splitlines(keepends=True):
        stripped = line.strip()
        code = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line.rstrip("\n"))
        if fence:
            if code and code[1].startswith(fence) and not code[2].strip():
                fence = None
        elif code:
            fence = code[1]
        elif div := re.match(r"^(:{3,})(.*)$", stripped):
            if div[2].strip():
                divs.append(len(div[1]))
            elif divs:
                divs.pop()
        elif not divs:
            if marker := re.fullmatch(r"<!-- part: (.+?) -->", stripped):
                finish()
                part, title = marker[1], "Introduction"
                continue
            if heading := re.match(r"^##[ \t]+(.+)$", line.rstrip("\n")):
                finish()
                title = re.sub(r"^\d+\.\s+", "", heading[1].strip())
        lines.append(line)
    finish()
    return chapters


def session_reader(directory: Path, page: str, title: str, body: str, links: list[str]):
    chapters = article_chapters(body)
    if not chapters:
        raise ValueError("L’article étudiant est vide")
    base = str(Path(page).parent)
    pages = [f"chapitre-{number:02}" for number in range(1, len(chapters) + 1)]
    nav = [{"text": "Sommaire de la séance", "href": page}]
    outline = []
    pdf_link = '<a class="bb-action bb-secondary" href="index.pdf" download>Télécharger le PDF intégral</a>'
    for part, entries in groupby(enumerate(chapters), key=lambda entry: entry[1][0]):
        part_title = html.escape(part)
        items = []
        rows = []
        for index, (_, chapter, content) in entries:
            label = html.escape(chapter)
            rows.append(f'<li><a href="{pages[index]}.html"><span>{index + 1:02}</span>{label}</a></li>')
            items.append({"text": chapter, "href": f"{base}/{pages[index]}.qmd"})
            previous_file, previous_title = (pages[index - 1], chapters[index - 1][1]) if index else ("index", "Sommaire de la séance")
            next_url, next_title = (f"{pages[index + 1]}.html", chapters[index + 1][1]) if index + 1 < len(pages) else ("index.html#ressources", "Ressources de la séance")
            pager = (f'<nav class="bb-pager" aria-label="Feuilleter la séance">'
                     f'<a rel="prev" href="{previous_file}.html"><small>Précédent</small>{html.escape(previous_title)}</a>'
                     f'<a rel="next" href="{next_url}"><small>Suivant</small>{html.escape(next_title)}</a></nav>')
            chapter_body = re.sub(r"^##[ \t]+[^\n]+\n?", "", content, count=1)
            write(directory / f"{pages[index]}.qmd", document(chapter, chapter_body + "\n\n" + pager,
                  subtitle=f"{part} · Chapitre {index + 1} sur {len(chapters)}", **{"body-classes": "bb-reader"}))
        nav.append({"section": part, "contents": items})
        outline.append(f'<section class="bb-part"><h3>{part_title}</h3><ol>{"".join(rows)}</ol></section>')
    downloads = ('\n\n## Ressources {#ressources}\n\n' + pdf_link +
                 ('\n<ul class="resource-list">' + "".join(links) + '</ul>' if links else ''))
    overview = (f'<div class="bb-actions"><a class="bb-action" href="{pages[0]}.html">Commencer la lecture</a>'
                '<a class="bb-action bb-secondary" href="#ressources">Ressources et PDF</a></div>'
                '\n\n## Sommaire\n\n' + "\n\n".join(outline) + downloads)
    write(directory / "index.qmd", document(title, overview, toc=False, **{"body-classes": "bb-overview"}))
    print_page = f"{base}/support-pdf.qmd"
    write(directory / "support-pdf.qmd", document(title, body, lang="fr", format={"pdf": {
        "output-file": "index.pdf", "pdf-engine": "xelatex", "toc": True, "number-sections": False,
        "colorlinks": True, "papersize": "a4", "callout-icon": False,
    }}))
    return [page, *(f"{base}/{name}.qmd" for name in pages)], nav, print_page


def stage(catalog_path, content_root, output, now=None, *, site_url: str = DEFAULT_SITE_URL):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("L'horloge doit avoir un fuseau explicite")
    courses = catalog(catalog_path)["courses"]
    output = Path(output)
    # Never reuse a previous staging tree: deleted or locked material must not linger.
    if output.exists():
        raise ValueError("Le répertoire de staging doit être nouveau")
    output.mkdir(parents=True)
    student_root = Path(content_root) / "student"
    html_pages = ["index.qmd"]
    pdf_pages = []
    sidebars = []
    cards = []
    for course in courses:
        cid = course["id"]
        cdir = output / "cours" / cid
        nav = [{"text": "Vue d'ensemble", "href": f"cours/{cid}/index.qmd"}]
        session_cards = []
        opened = 0
        for index, session in enumerate(course["sessions"], 1):
            sid = session["id"]
            is_open = released(session, now)
            title = html.escape(session["title"])
            date = "" if is_open else f"<p>{html.escape(date_label(session, course))}</p>"
            session_url = None
            status = "À venir"
            if is_open:
                opened += 1
                status = "Disponible"
                # Only due sessions are even read from the private repository.
                sroot = student_root
                body = article_body(private_file(sroot, f"{cid}/{sid}/article.qmd"))
                manifest = yaml.safe_load(private_file(sroot, f"{cid}/{sid}/resources.yml").read_text(encoding="utf-8"))
                if not isinstance(manifest, dict) or not isinstance(manifest.get("resources"), list):
                    raise ValueError("resources.yml doit contenir une liste resources")
                links = []
                resource_paths = set()
                for resource in manifest["resources"]:
                    rel = resource["path"]
                    if rel in resource_paths:
                        raise ValueError("Ressource dupliquée")
                    resource_paths.add(rel)
                    # Keep URLs stable and unambiguous, including on Windows.
                    if not re.fullmatch(r"[a-zA-Z0-9_./-]+", rel):
                        raise ValueError("Utiliser des noms de ressources sans espaces ni caractères spéciaux")
                    src = private_file(sroot, f"{cid}/{sid}/resources/{rel}")
                    if src.suffix.lower() not in SUFFIXES:
                        raise ValueError("Type de ressource non autorisé (les PDF sont générés)")
                    dst = cdir / sid / "resources" / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if src.suffix.lower() == ".ipynb":
                        clean_notebook(src, dst)
                    else:
                        shutil.copyfile(src, dst)
                    label = html.escape(resource.get("label", rel))
                    links.append(f'<li><a href="resources/{rel}" download>{label}</a></li>')
                page = f"cours/{cid}/{sid}/index.qmd"
                reader_pages, reader_nav, print_page = session_reader(cdir / sid, page, session["title"], body, links)
                html_pages.extend(reader_pages)
                pdf_pages.append({"source": print_page, "course": cid, "title": session["title"]})
                nav.append({"section": session["title"], "href": page, "contents": reader_nav})
                session_url = f"{sid}/index.html"
            session_title = f'<a href="{session_url}">{title}</a>' if session_url else title
            session_cards.append(f'<li class="bb-session"><span class="bb-number">{index:02}</span>'
                                 f'<div><h3>{session_title}</h3>{date}</div>'
                                 f'<span class="bb-status bb-{"open" if is_open else "locked"}">{status}</span></li>')
        count = len(course["sessions"])
        course_body = f'<p class="bb-lede">{html.escape(course["description"])}</p>\n'
        course_body += f'\n## Programme\n\n<p class="bb-meta">Séances disponibles : {opened} sur {count}</p>\n\n'
        course_body += '<ol class="bb-sessions">' + "".join(session_cards) + '</ol>'
        if opened:
            course_body += '\n\n<p><a class="bb-action bb-secondary" href="cours-disponible.pdf" download>Télécharger les séances disponibles en PDF</a></p>\n'
        write(cdir / "index.qmd", document(course["title"], course_body, toc=False, **{"body-classes": "bb-overview"}))
        html_pages.append(f"cours/{cid}/index.qmd")
        sidebars.append({"id": cid, "title": course["title"], "style": "docked", "collapse-level": 1, "contents": nav})
        course_link = f"cours/{cid}/index.html"
        topics = "".join(f'<li>{html.escape(session["title"])}</li>' for session in course["sessions"])
        cards.append(f'<section class="bb-course"><div><h3>{html.escape(course["title"])}</h3>'
                   f'<p>{html.escape(course["description"])}</p><p class="bb-meta">Séances disponibles : {opened} sur {count}</p>'
                   f'<a class="bb-action" href="{course_link}">Voir le programme</a></div>'
                   f'<ol class="bb-course-route">{topics}</ol></section>')
    cover = ('<section class="bb-cover" aria-labelledby="bb-home-title">'
             '<img src="development-workspace.jpg" width="1560" height="1038" alt="" fetchpriority="high">'
             '<div class="bb-cover-copy"><h1 id="bb-home-title">Brainbrew</h1>'
             '<p>Des cours pour concevoir, évaluer et déployer des projets d’intelligence artificielle.</p>'
             '<a class="bb-action" href="#les-cours">Explorer les cours</a></div></section>')
    write(output / "index.qmd", document("Brainbrew", cover + '\n\n## Les cours {#les-cours}\n\n'
          + "\n\n".join(cards), toc=False, **{"body-classes": "bb-home"}))
    for asset in ("theme.scss", "development-workspace.jpg", "reader-tables.html"):
        shutil.copyfile(ROOT / "assets" / asset, output / asset)
    config = {
        "project": {"type": "website", "output-dir": "_site", "render": html_pages,
                    "resources": ["cours/**/resources/**", "brainbrew-release.json", "development-workspace.jpg"]},
        "lang": "fr",
        "format-links": False,
        "website": {"title": "Brainbrew", "site-url": site_url,
                "navbar": {"left": [{"text": "Les cours", "href": "index.qmd"}]},
                "sidebar": sidebars, "search": True,
                "page-footer": {"left": "Brainbrew", "right": "[Les cours](/index.qmd)"}},
        "format": {"html": {"theme": ["cosmo", "theme.scss"], "toc": True, "toc-depth": 3, "toc-title": "Dans ce chapitre",
                            "html-math-method": {"method": "mathjax", "url": "https://cdn.jsdelivr.net/npm/mathjax@3.2.2/es5/tex-svg-full.js"},
                                "code-copy": True, "include-after-body": "reader-tables.html"}},
        "execute": {"enabled": False},
    }
    write(output / "_quarto.yml", yaml.safe_dump(config, allow_unicode=True, sort_keys=False))
    fingerprint = hashlib.sha256()
    for path in sorted(p for p in output.rglob("*") if p.is_file()):
        fingerprint.update(str(path.relative_to(output)).encode())
        fingerprint.update(b"\0")
        fingerprint.update(path.read_bytes())
        fingerprint.update(b"\0")
    fingerprint.update(Path(__file__).read_bytes())
    fingerprint.update((ROOT / "requirements.txt").read_bytes())
    write(output / "brainbrew-release.json", json.dumps({"fingerprint": fingerprint.hexdigest()}) + "\n")
    # Build instructions stay outside the directory uploaded to GitHub Pages.
    write(output.with_name(output.name + ".plan.json"), json.dumps(pdf_pages))
    return pdf_pages


def render(output, pdf_pages, quarto="quarto"):
    output = Path(output).resolve()
    subprocess.run([quarto, "render", str(output), "--to", "html", "--no-execute"], check=True)
    by_course = {}
    for page in pdf_pages:
        source = output / page["source"]
        subprocess.run([quarto, "render", str(source), "--to", "pdf", "--no-execute"], check=True)
        pdf = output / "_site" / Path(page["source"]).with_name("index.pdf")
        generated = source.with_name("index.pdf")
        if not generated.is_file():
            raise RuntimeError("Le rendu PDF attendu est absent")
        generated.replace(pdf)
        by_course.setdefault(page["course"], []).append((pdf, page["title"]))
    if by_course:
        from pypdf import PdfWriter
        for cid, pages in by_course.items():
            writer = PdfWriter()
            for pdf, title in pages:
                writer.append(str(pdf), outline_item=title)
            with (output / "_site" / "cours" / cid / "cours-disponible.pdf").open("wb") as stream:
                writer.write(stream)
            writer.close()
    (output / "_site" / ".nojekyll").touch()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, default=ROOT / "catalog.yml")
    parser.add_argument("--content-root", type=Path, default=ROOT / "private-content")
    parser.add_argument("--output", type=Path, default=ROOT / "build/site")
    parser.add_argument("--render", action="store_true")
    parser.add_argument("--render-staged", action="store_true")
    parser.add_argument("--compare-published", action="store_true")
    parser.add_argument("--github-output", type=Path)
    parser.add_argument("--quarto", default="quarto")
    parser.add_argument("--site-url", default=DEFAULT_SITE_URL)
    args = parser.parse_args()
    if args.render_staged:
        jobs = json.loads(args.output.with_name(args.output.name + ".plan.json").read_text())
        render(args.output, jobs, args.quarto)
        return
    site_url = args.site_url.rstrip("/") + "/"
    parsed_url = urlsplit(site_url)
    if (parsed_url.scheme != "https" or not parsed_url.hostname or parsed_url.username is not None
            or parsed_url.query or parsed_url.fragment):
        parser.error("--site-url doit être une URL HTTPS sans identifiants, paramètres ni fragment")
    jobs = stage(args.catalog, args.content_root, args.output, site_url=site_url)
    changed = True
    if args.compare_published:
        # Only a public fingerprint is fetched. A missing site triggers an initial build.
        try:
            with urlopen(f"{site_url}brainbrew-release.json", timeout=15) as response:
                published = json.load(response)
            current = json.loads((args.output / "brainbrew-release.json").read_text())
            changed = published != current
        except (HTTPError, URLError, TimeoutError, ValueError):
            pass
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as stream:
            stream.write(f"changed={str(changed).lower()}\n")
    if args.render and changed:
        render(args.output, jobs, args.quarto)
    print(f"Site préparé : {len(jobs)} séance(s) publiée(s).")


if __name__ == "__main__":
    main()
