"""Parse a Playwright codegen recording into steps and replay them with the real query.

A recording is the Python script `playwright codegen --target python` writes. It is parsed with
`ast` (not text tricks): the setup lines (launch / new_context / new_page / close) are dropped, the
user's actions are kept, and string constants containing a placeholder token are replaced:

    @@QUERY@@        the generated query for this platform
    @@YEAR_FROM@@    optional, for slicing an export by year
    @@YEAR_TO@@
"""

import ast
import re
import time
from pathlib import Path

TOKEN_QUERY = "@@QUERY@@"
_SETUP = re.compile(r"\.(launch|launch_persistent_context|new_context|new_page)\(")
_CLOSE = re.compile(r"^(context|browser)\.close\(\)$")
_SECRET = re.compile(r"password|passwort|mot de passe|contrase", re.I)


def scan(source):
    """Problems that make a recording unusable or unsafe (empty list = fine)."""
    issues = []
    if _SECRET.search(source):
        issues.append("it mentions a password field: log in BEFORE recording (portal login) so no credentials are recorded")
    if TOKEN_QUERY not in source:
        issues.append(f"it never types {TOKEN_QUERY} into the search box, so it could not use the generated query")
    for m in re.finditer(r'\.fill\("([^"]*@[^"]*\.[a-z]{2,})"\)', source):
        issues.append("it types something that looks like an e-mail address / username")
        break
    return issues


def load_steps(source):
    """The user's actions as a list of ast statements."""
    tree = ast.parse(source)
    fn = next((n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "run"), None)
    steps = []
    for st in (fn.body if fn else tree.body):
        if isinstance(st, (ast.Import, ast.ImportFrom, ast.Pass)):
            continue
        txt = ast.unparse(st)
        if isinstance(st, ast.Assign) and _SETUP.search(txt):
            continue
        if isinstance(st, ast.Expr) and _CLOSE.match(txt):
            continue
        steps.append(st)
    if not steps:
        raise ValueError("the recording contains no steps")
    return steps


class _Sub(ast.NodeTransformer):
    def __init__(self, values):
        self.values, self.hits = values, {}

    def visit_Constant(self, node):
        if isinstance(node.value, str):
            v = node.value
            for token, repl in self.values.items():
                if token in v:
                    v = v.replace(token, repl)
                    self.hits[token] = self.hits.get(token, 0) + 1
            return ast.copy_location(ast.Constant(v), node)
        return node


def substitute(steps, values):
    """Returns (new steps, {token: replacements}). Values must be strings."""
    t = _Sub({k: str(v) for k, v in values.items()})
    out = [ast.fix_missing_locations(t.visit(ast.parse(ast.unparse(s)).body[0])) for s in steps]
    return out, t.hits


def describe(steps, width=110):
    return [f"{i:>2}. {ast.unparse(s).splitlines()[0][:width]}" for i, s in enumerate(steps, 1)]


def execute(steps, namespace, pause=lambda: None, check=lambda: None, after=lambda: None, sleep=time.sleep):
    """Run the steps one by one; after each: save pending downloads, pause like a person, look for blocks."""
    for st in steps:
        exec(compile(ast.Module([st], []), "<recording>", "exec"), namespace)
        after()
        pause()
        check()


class Downloads:
    """Collects Playwright downloads from every page of a context and saves them to one folder."""

    def __init__(self, folder):
        self.folder, self.pending, self.saved = Path(folder), [], []

    def attach(self, page):
        page.on("download", self.pending.append)

    def attach_context(self, context, first_page=None):
        if first_page is not None:
            self.attach(first_page)
        context.on("page", self.attach)

    def flush(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        while self.pending:
            dl = self.pending.pop(0)
            name = re.sub(r"[^\w.\-]+", "_", dl.suggested_filename or "export")
            target = self.folder / f"{len(self.saved) + 1:02d}_{name}"
            dl.save_as(str(target))
            self.saved.append(str(target))
