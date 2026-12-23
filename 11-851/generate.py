from pathlib import Path
import yaml
from jinja2 import Template

BASE_DIR = Path(__file__).resolve().parent

with open(BASE_DIR / "papers.yaml", encoding="utf-8") as file:
    papers = yaml.load(file, Loader=yaml.CLoader)

with open(BASE_DIR / "papers.jinja2", encoding="utf-8") as file:
    template = Template(file.read())

rendered = template.render(papers=papers)
with open(BASE_DIR / "papers.html", "wt", encoding="utf-8") as output_file:
    output_file.write(rendered)
