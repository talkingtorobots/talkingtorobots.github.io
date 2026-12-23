import re
import sys
import json
import shutil
import subprocess
import yaml
import openpyxl
import argparse
from datetime import date
from pathlib import Path
from jinja2 import Environment, FileSystemLoader
from openpyxl.styles import Border, Side
from openpyxl.utils import range_boundaries, get_column_letter
from openpyxl.worksheet.cell_range import CellRange, MultiCellRange
from pydantic import ValidationError

from schemas import (Publication, PersonRecord, Affiliation, Position, Degree,
                     ReviewVenue, OrgRole, Talk, Capstone, ServiceItem)
from authors import render_authors, normalize

BASE_DIR = Path(__file__).resolve().parent
ROOT_DIR = BASE_DIR.parent

parser = argparse.ArgumentParser(description='Generate Website, CV, COA')
parser.add_argument('--onepager', action='store_true',
                    help='One-pager vs full')
args = parser.parse_args()

jinja_env = Environment(loader=FileSystemLoader(BASE_DIR / "templates"))

# LaTeX's own syntax is full of { and }, which collide with Jinja's default
# delimiters and force every template to wrap literal LaTeX in {% raw %}/{% endraw %}.
# This environment uses LaTeX-friendly delimiters instead, so CV templates can be
# plain LaTeX with \VAR{...}/\BLOCK{...} sprinkled in and no raw blocks anywhere.
latex_env = Environment(
    block_start_string=r'\BLOCK{',
    block_end_string='}',
    variable_start_string=r'\VAR{',
    variable_end_string='}',
    comment_start_string=r'\#{',
    comment_end_string='}',
    # A line holding only a \BLOCK{...} tag should contribute nothing to the
    # output; without this it leaves a blank line, which is a \par inside the
    # longtable a moderncv \section opens, and the entry macros then fail.
    trim_blocks=True,
    loader=FileSystemLoader(BASE_DIR / "templates"),
)

# The yaml is plain text shared by the website and the CV, so a literal "&" (or "%",
# "#", "_") in a title is fine in HTML but blows up pdflatex. Pipe such fields through
# \VAR{ ... | tex } in the LaTeX templates.
def tex_escape(text):
    for char in "&%#_":
        text = text.replace(char, "\\" + char)
    return text

latex_env.filters["tex"] = tex_escape

# The CV sections that used to be written as literal LaTeX (positions, talks,
# reviewing, ...) are plain text in yaml now, so they need a bit more than
# escaping to come out looking the way hand-written LaTeX did: "quoted" spans
# become TeX quotes and *starred* spans become italics. Anything fancier than
# that belongs in a macro in cvlayout.sty, not in the data.
def tex_prose(text):
    text = tex_escape(str(text))
    text = re.sub(r'"([^"]*)"', r"``\1''", text)
    text = re.sub(r"\*([^*]+)\*", r"\\textit{\1}", text)
    return text

latex_env.filters["prose"] = tex_prose

# A URL has to survive two hostile readers before hyperref sees it: keyval, which
# splits the key list of every \cvXxx{...} call, and the longtable a moderncv
# \section opens, where a bare & is an alignment tab. Escaping these three makes
# \href read the URL intact -- hyperref puts the literal characters back in the
# link target.
def tex_url(url):
    for char in "&%#":
        url = url.replace(char, "\\" + char)
    return url

latex_env.filters["url"] = tex_url

def load_yaml(path):
    with open(path, encoding="utf-8") as f:
        return yaml.load(f, Loader=yaml.CLoader)

# Load Publications
def load_validated(path, model):
    entries = load_yaml(path)
    validated = []
    for i, entry in enumerate(entries):
        try:
            validated.append(model(**entry).model_dump(exclude_unset=True, by_alias=True))
        except ValidationError as e:
            sys.exit(f"{path}: entry {i} ({entry.get('name', entry.get('title', '?'))}) failed validation:\n{e}")
    return validated

# Several CV sections are a mapping of group -> [entry, ...]: year for talks,
# organization and service, research area for reviewing, current/previous for
# positions. The template prints the group label once and `--` (or nothing) on
# the rows below it, the same way teaching and area_chair already work.
def load_validated_groups(path, model):
    groups = load_yaml(path)
    out = {}
    for group, entries in groups.items():
        validated = []
        for i, entry in enumerate(entries or []):
            try:
                validated.append(model(**entry).model_dump(exclude_unset=True, by_alias=True))
            except ValidationError as e:
                sys.exit(f"{path}: {group} entry {i} failed validation:\n{e}")
        out[group] = validated
    return out

pubs = load_validated(BASE_DIR / "yaml/publications.yaml", Publication)
if args.onepager:
    pubs = [p for p in pubs if p.get("onepager")]

# Load Author urls
webs = load_yaml(BASE_DIR / "yaml/websites.yaml")

# Students: one record per person, each with a list of stints (postdoc/phd/other x
# current/alumni). A person with both a current and an alumni stint (e.g. someone who
# did a Masters in the lab and is now a PhD student) shows up in both derived lists below.
people = load_validated(BASE_DIR / "yaml/people.yaml", PersonRecord)

def stints_for_person(p):
    return [{**{k: v for k, v in p.items() if k != "stints"}, **stint} for stint in p["stints"]]

def stints_for(program, status):
    return [s for p in people for s in stints_for_person(p)
            if s["program"] == program and s["status"] == status]

postdoc_yaml = stints_for("postdoc", "current")
# PhD students on leave are still enrolled: the CV and COA list them with the current
# students, but the website moves them from the student cards to the alumni table.
student_yaml = [s for p in people for s in stints_for_person(p)
                if s["program"] == "phd" and s["status"] in ("current", "leave")]
student_website = [s for s in student_yaml if s["status"] == "current"]
student_names = set([s["name"] for s in student_yaml])
alumni_phd = stints_for("phd", "alumni")
masters = stints_for("other", "current")
alumni = stints_for("other", "alumni")

# The CV counts every degree, so someone who did a Masters here and is now a PhD
# student here appears in both `alumni` and `student_yaml`. The website's alumni
# table would be redundant for them (they're already shown as a PhD card), so it
# gets the subset that excludes anyone who is a PhD student here, on leave included.
phd_names = student_names | {a["name"] for a in alumni_phd}
alumni_website = [a for a in alumni if a["name"] not in phd_names]
# The website's "Alumni & Ventures" cards: PhD graduates, plus PhD students on leave
# (e.g. to found a company), in people.yaml order.
alumni_cards = [s for p in people for s in stints_for_person(p)
                if s["program"] == "phd" and s["status"] in ("alumni", "leave")]

# publications.yaml always spells a lab member the way people.yaml does, so name
# matching stays exact everywhere. `authors_display` is the byline to actually print
# for anyone who publishes under a different form of their name. Computed here rather
# than in update_pub_entry because --onepager skips the website but still builds a CV.
pubnames = {p["name"]: p["pubname"] for p in people if p.get("pubname")}
for entry in pubs:
    entry["authors_display"] = [pubnames.get(a, a) for a in entry["authors"]]

# Theses
theses_yaml = load_yaml(BASE_DIR / "yaml/theses.yaml")
teach_yaml = load_yaml(BASE_DIR / "yaml/teaching.yaml")
areachair_yaml = load_yaml(BASE_DIR / "yaml/area_chair.yaml")

# CV-only sections. These were literal \cventry calls in CV_template.jinja2 until
# the template became layout-only; `service` is loaded but not printed (its
# section in the template is commented out).
positions_yaml = load_validated_groups(BASE_DIR / "yaml/positions.yaml", Position)
education_yaml = load_validated(BASE_DIR / "yaml/education.yaml", Degree)
reviewing_yaml = load_validated_groups(BASE_DIR / "yaml/reviewing.yaml", ReviewVenue)
organization_yaml = load_validated_groups(BASE_DIR / "yaml/organization.yaml", OrgRole)
talks_yaml = load_validated_groups(BASE_DIR / "yaml/talks.yaml", Talk)
capstones_yaml = load_validated(BASE_DIR / "yaml/capstones.yaml", Capstone)
service_yaml = load_validated_groups(BASE_DIR / "yaml/service.yaml", ServiceItem)

# Everything the CV templates need that is not publications or people. Shared by
# the full CV and the one-pager so the two cannot drift apart -- the one-pager
# used to carry its own hardcoded copy of Positions, Education and Area Chair,
# and was still claiming "Assistant Professor".
def cv_sections():
    return {
        "positions": positions_yaml,
        "education": education_yaml,
        "reviewing": reviewing_yaml,
        "organization": organization_yaml,
        "talks": talks_yaml,
        "capstones": capstones_yaml,
        "service": service_yaml,
    }

# Load template
types = {
         "Conference": ["inproceedings", "booktitle"],
         "Journal": ["article", "journal"],
         "Preprint": ["article", "journal"],
         "Workshop": ["inproceedings", "booktitle"],
        }
colors = {
          "WS1":"primary", 
          "WS2":"primary", 
          "WS3": "success", 
          "WS4": "danger", 
          "WS5": "warning", 
          "O": "info", 
          "A": "secondary"
        }

def update_pub_entry(entry):
  # Authors and links to all co-authors
  entry["authors_pretty"] = render_authors(entry["authors"], webs, student_names, pubnames=pubnames)
  # Alt text for the `fig` thumbnail; a hand-written `caption` always wins.
  if entry.get("fig") and not entry.get("caption"):
      entry["caption"] = f'Key figure from {entry["title"]}'

def build_pubs_jsonld(entries, list_name):
    items = []
    for i, entry in enumerate(entries, start=1):
        article = {
            "@type": "ScholarlyArticle",
            "name": entry["title"],
            "author": [{"@type": "Person", "name": normalize(a)} for a in entry["authors_display"]],
            "datePublished": entry["year"],
            "isPartOf": {"@type": "Periodical", "name": entry["venue"]},
        }
        if entry.get("url"):
            article["url"] = entry["url"]
        if entry.get("fig"):
            article["image"] = f"https://talkingtorobots.com/figures/{entry['fig']}"
        items.append({"@type": "ListItem", "position": i, "item": article})

    return json.dumps({
        "@context": "https://schema.org",
        "@type": "ItemList",
        "name": list_name,
        "itemListElement": items,
    }, indent=2)

def generate_publications_website():
    pub_template = jinja_env.get_template("pub_template.jinja2")

    for entry in pubs:
      update_pub_entry(entry)

    ## Generate Plot ##
    data = {"WS1":0, "WS2":0, "WS3":0, "WS4":0, "WS5":0, "O":0, "A":0}
    for entry in pubs:
        u = 1.0
        data[entry["field"]] += u

    recent_pubs_jsonld = build_pubs_jsonld(pubs[:5], "Most Recent Publications - CLAW @ CMU")
    all_pubs_jsonld = build_pubs_jsonld(pubs, "Publications - CLAW @ CMU")

    rendered = pub_template.render(publications=pubs, data=data, colors=colors, types=types,
                                   recent_pubs_jsonld=recent_pubs_jsonld,
                                   all_pubs_jsonld=all_pubs_jsonld)
    with open(ROOT_DIR / "publications.html", 'wt', encoding="utf-8") as output_file:
        output_file.write(rendered)

def number_pub(vals, pub_count=1):  
    for val in vals:
        val["idx"] = pub_count
        pub_count += 1
    return pub_count
        
def generate_CV():
    ## Generate CV ##
    if args.onepager:
        template = "CV_template_1p.jinja2"
    else:
        template = "CV_template.jinja2"
    latex_template = latex_env.get_template(template)
    latex_papers = {"Journal": [],
                    "Conference": [],
                    "Workshop": [],
                    "Preprint": [],
                    }
    for entry in pubs:
      latex_papers[entry["type"]].append(entry)

    # Hi dear reader, why is Yonatan doing this ugly thing? 
    # This categorization and numbering is a required format for submitting 
    # promotion materials
    pub_count = number_pub(latex_papers["Journal"])
    pub_count = number_pub(latex_papers["Conference"], pub_count)
    pub_count = number_pub(latex_papers["Workshop"], pub_count)
    number_pub(latex_papers["Preprint"], pub_count)

    if args.onepager:
      latex_render = latex_template.render(pub_types=["Journal", "Conference"],
                                           publications=latex_papers,
                                           students=student_yaml,
                                           postdocs=postdoc_yaml,
                                           teaching=teach_yaml,
                                           areachair=areachair_yaml,
                                           theses=theses_yaml,
                                           **cv_sections())
    else:
      latex_render = latex_template.render(pub_types=["Journal", "Conference", "Workshop", "Preprint"],
                                           publications=latex_papers,
                                           students=student_yaml,
                                           postdocs=postdoc_yaml,
                                           alumni_phd=alumni_phd,
                                           masters=masters,
                                           alumni=alumni,
                                           teaching=teach_yaml,
                                           areachair=areachair_yaml,
                                           theses=theses_yaml,
                                           **cv_sections())
    cv_tex = BASE_DIR / "CV.tex"
    cv_pdf = BASE_DIR / "CV.pdf"
    with open(cv_tex, 'wt', encoding="utf-8") as output_file:
        output_file.write(latex_render)
    # Twice: moderncv builds every section as a longtable, and longtable needs a
    # second run to settle its column widths from the .aux it just wrote. One pass
    # happens to be enough for the full CV but leaves the one-pager's first row
    # misaligned against the rest.
    for _ in range(2):
        result = subprocess.run(
            ["pdflatex", "-interaction=nonstopmode", "CV.tex"],
            cwd=BASE_DIR,
            check=False,
        )
        if result.returncode != 0 or not cv_pdf.exists():
            sys.exit("pdflatex failed to produce CV.pdf; see CV.log. Leaving the previous CV.pdf untouched.")
    for suffix in (".tex", ".log", ".aux", ".out"):
        (BASE_DIR / f"CV{suffix}").unlink(missing_ok=True)
    shutil.move(str(cv_pdf), str(ROOT_DIR / "CV.pdf"))

def generate_group_page():
    ## Generate group page
    group_template = jinja_env.get_template("group_template.jinja2")
    for member in postdoc_yaml + student_website:
        member["research"] = [
            pub for pub in pubs
            if member["name"] in pub["authors"] and pub["type"] != "Workshop"
        ]
    group_render = group_template.render(students=student_website,
                                         postdocs=postdoc_yaml,
                                         alumni=alumni_website,
                                         alumni_phd=alumni_cards,
                                         masters=masters)
    with open(ROOT_DIR / "CLAW/index.html", 'wt', encoding="utf-8") as output_file:
        output_file.write(group_render)

def generate_llms_txt():
    lines = [
        "# Yonatan Bisk / CLAW @ CMU",
        "",
        "> Connecting Language to Action and the World -- Yonatan Bisk's lab at "
        "Carnegie Mellon University, working on embodied AI, grounded language, "
        "robotics, and multimodal machine learning.",
        "",
        "## Pages",
        "",
        "- [Homepage](https://talkingtorobots.com/): About the CLAW lab and its research themes.",
        "- [Publications](https://talkingtorobots.com/publications.html): Full, searchable list of papers.",
        "- [Group](https://talkingtorobots.com/CLAW/): Current students, postdocs, and alumni.",
        "- [Yonatan Bisk](https://talkingtorobots.com/yonatanbisk.html): PI homepage, bio, and contact FAQ.",
        "- [Teaching](https://talkingtorobots.com/teaching.html): Courses taught at CMU.",
        "- [Resources](https://talkingtorobots.com/resources.html): Benchmarks and code released by the lab.",
        "- [Grad School FAQ](https://talkingtorobots.com/FAQ.html): Advice for prospective students.",
        "",
        "## Recent Publications",
        "",
    ]
    for entry in pubs[:10]:
        link = entry.get("url") or "https://talkingtorobots.com/publications.html"
        lines.append(f"- [{entry['title']}]({link}): {entry['venue']} ({entry['year']})")
    lines.append("")

    with open(ROOT_DIR / "llms.txt", 'wt', encoding="utf-8") as output_file:
        output_file.write("\n".join(lines))

_NAME_SUFFIXES = {"Jr.", "Jr", "Sr.", "Sr", "II", "III", "IV", "V"}

def last_first(name):
    """"Yonatan Bisk" -> "Bisk, Yonatan", the order every COA table wants."""
    parts = name.split()
    if len(parts) < 2:
        return name
    if parts[-1] in _NAME_SUFFIXES and len(parts) >= 3:
        return f"{parts[-2]} {parts[-1]}, {' '.join(parts[:-2])}"
    return f"{parts[-1]}, {' '.join(parts[:-1])}"


# A black border, so a row inserted into one of the COA tables looks like the
# ruled rows the template ships with.
COA_BORDER = Border(
    left=Side(style='thin', color='000000'),
    right=Side(style='thin', color='000000'),
    top=Side(style='thin', color='000000'),
    bottom=Side(style='thin', color='000000')
)


def coa_insert_rows(sheet, start_row, amount):
    """Insert `amount` rows above `start_row`, carrying the sheet's furniture along.

    openpyxl's insert_rows moves cell values and styles but leaves merged ranges,
    table refs, data validations and row heights pinned to their old row numbers,
    so each of those is shifted by hand here. A table that `start_row` falls inside
    grows by `amount` instead of moving, which is how a table gains rows.
    """
    if amount <= 0:
        return
    for merge in list(sheet.merged_cells.ranges):
        min_col, min_row, max_col, max_row = range_boundaries(str(merge))
        if min_row >= start_row:
            sheet.merged_cells.remove(merge)
            sheet.merged_cells.add(f"{get_column_letter(min_col)}{min_row + amount}:"
                                   f"{get_column_letter(max_col)}{max_row + amount}")
    grown_tables = []
    for tbl in sheet.tables.values():
        min_col, min_row, max_col, max_row = range_boundaries(tbl.ref)
        if min_row >= start_row:        # whole table is below: move it
            min_row, max_row = min_row + amount, max_row + amount
        elif max_row >= start_row:      # rows land inside it: grow it
            grown_tables.append((min_col, min_row, max_col, max_row))
            max_row += amount
        else:
            continue
        tbl.ref = (f"{get_column_letter(min_col)}{min_row}:"
                   f"{get_column_letter(max_col)}{max_row}")
    for dv in sheet.data_validations.dataValidation:
        new_ranges = []
        changed = False
        for cr in dv.sqref.ranges:
            min_col, min_row, max_col, max_row = cr.min_col, cr.min_row, cr.max_col, cr.max_row
            in_grown = any(t_mc <= min_col and max_col <= t_xc and t_mr < min_row and max_row <= t_xr
                           for t_mc, t_mr, t_xc, t_xr in grown_tables)
            if in_grown or (min_row < start_row <= max_row):
                max_row += amount
                changed = True
            elif min_row >= start_row:
                min_row += amount
                max_row += amount
                changed = True
            new_ranges.append(CellRange(min_col=min_col, min_row=min_row,
                                        max_col=max_col, max_row=max_row))
        if changed:
            dv.sqref = MultiCellRange(new_ranges)
    # Walk downward so a height never lands on a row that hasn't moved yet.
    for idx in sorted((i for i in sheet.row_dimensions if i >= start_row), reverse=True):
        dim = sheet.row_dimensions.pop(idx)
        dim.index = idx + amount
        sheet.row_dimensions[idx + amount] = dim
    sheet.insert_rows(start_row, amount=amount)


def coa_write_rows(sheet, first_row, last_row, rows):
    """Fill `rows` into first_row.. and blank any leftover rows up to `last_row`."""
    for row in range(first_row, max(last_row, first_row + len(rows) - 1) + 1):
        data = rows[row - first_row] if row - first_row < len(rows) else []
        for col in range(1, 6):
            value = data[col - 1] if col - 1 < len(data) else None
            cell = sheet.cell(row=row, column=col, value=value)
            cell.border = COA_BORDER
            # The template's own rows carry mailto: links. Writing a value over one
            # leaves the link behind, pointing at whoever used to be on that row.
            cell.hyperlink = None


def coa_shrink_table(sheet, table_name, new_last_row):
    """Trim trailing unused rows from `table_name`'s ref and its data validations."""
    tbl = sheet.tables[table_name]
    min_col, min_row, max_col, max_row = range_boundaries(tbl.ref)
    if new_last_row >= max_row:
        return
    tbl.ref = (f"{get_column_letter(min_col)}{min_row}:"
               f"{get_column_letter(max_col)}{new_last_row}")
    for dv in sheet.data_validations.dataValidation:
        new_ranges = []
        changed = False
        for cr in dv.sqref.ranges:
            if (min_col <= cr.min_col and cr.max_col <= max_col
                    and min_row < cr.min_row and cr.max_row == max_row):
                new_ranges.append(CellRange(min_col=cr.min_col, min_row=cr.min_row,
                                            max_col=cr.max_col,
                                            max_row=max(cr.min_row, new_last_row)))
                changed = True
            else:
                new_ranges.append(cr)
        if changed:
            dv.sqref = MultiCellRange(new_ranges)


def generate_COA():

    ## Create a list of collaborators from the last 48 months with affiliations (for NSF)
    collaborators = {}
    cutoff_year = date.today().year - 4
    for pub in pubs:
        if int(pub["year"]) > cutoff_year and "Open X-" not in pub["title"]:
            for a in pub["authors"]:
              # Keyed by the name as publications.yaml spells it ("First Last"), the
              # form affiliations.yaml and people.yaml also use; the table itself
              # prints last-name-first. Exclude anyone already in Table 3 (phd_names).
              if a != "Yonatan Bisk" and a not in phd_names:
                collaborators[a] = max(int(pub["year"]), collaborators.get(a, 0))

    aff_yaml = load_validated(BASE_DIR / "yaml/affiliations.yaml", Affiliation)
    affiliations = {}
    for entry in aff_yaml:
        affiliations[entry["name"]] = entry["affiliation"]

    # affiliations.yaml is scraped from co-authors' papers, so it still lists the
    # lab for anyone who published from here and has since left. people.yaml is the
    # record that gets updated when someone graduates, so its `org` wins.
    for person in people:
        for stint in person["stints"]:
            if stint.get("org"):
                affiliations[person["name"]] = stint["org"]

    # Load the COA excel spreadsheet
    # Heavily ChatGPT based code here
    workbook = openpyxl.load_workbook(BASE_DIR / 'templates/COA.xlsx')
    sheet = workbook.active

    # Table 3 ("T:") wants every PhD thesis advisee ever, so it is built from
    # people.yaml rather than typed into the template: current students sit at CMU,
    # alumni carry wherever they went. The 'G:' advisor rows the template ships with
    # come first in the table and stay put.
    advisee_rows = []
    for person in sorted(alumni_phd + student_yaml, key=lambda p: last_first(p["name"])):
        if person["status"] in ("current", "leave"):
            org = "Carnegie Mellon University"
        else:
            org = person.get("org") or affiliations.get(person["name"]) or ''
        advisee_rows.append(['T:',
                             last_first(person.get("legal_name") or person["name"]),
                             org,
                             person.get("email") or ''])

    _, header_row, _, last_row = range_boundaries(sheet.tables['TableC'].ref)
    first_row = header_row + 1
    while sheet.cell(row=first_row, column=1).value == 'G:':
        first_row += 1
    coa_insert_rows(sheet, first_row, len(advisee_rows) - (last_row - first_row + 1))
    _, _, _, last_row = range_boundaries(sheet.tables['TableC'].ref)
    coa_write_rows(sheet, first_row, last_row, advisee_rows)
    coa_shrink_table(sheet, 'TableC', first_row + len(advisee_rows) - 1)

    # Table 4: the co-authors collected above, sorted alphabetically, one row each.
    sorted_collaborators = sorted(collaborators.items(), key=lambda item: last_first(item[0]))
    missing_aff = [author for author, _ in sorted_collaborators if not affiliations.get(author)]
    if missing_aff:
        print(f"COA warning: {len(missing_aff)} Table 4 collaborator(s) missing affiliation: "
              + ", ".join(missing_aff), file=sys.stderr)
    _, header_row, _, last_row = range_boundaries(sheet.tables['TableD'].ref)
    first_row = header_row + 1
    coa_insert_rows(sheet, first_row, len(sorted_collaborators) - (last_row - first_row + 1))
    _, _, _, last_row = range_boundaries(sheet.tables['TableD'].ref)
    coa_write_rows(sheet, first_row, last_row,
                   [['A:', last_first(author), affiliations.get(author) or '', '',
                     '1/1/' + str(year)]
                    for author, year in sorted_collaborators])
    coa_shrink_table(sheet, 'TableD', first_row + len(sorted_collaborators) - 1)

    workbook.save(BASE_DIR / 'current_COA.xlsx')

def main():
    if not args.onepager:
        generate_publications_website()
    generate_CV()
    if not args.onepager:
        generate_group_page()
        generate_COA()
        generate_llms_txt()

if __name__ == "__main__":
    main()
