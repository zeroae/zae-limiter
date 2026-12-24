"""Structural checks on a built Lambda deployment package.

An unvendored module is invisible in CI: every unit test imports from the
*installed* ``zae_limiter``, where every module is present, so the missing copy
only shows up as an ``ImportError`` at Lambda cold start in a deployed stack.
The closure check below reads what the built zip actually contains and asserts
that nothing it imports is missing from it.
"""

import ast
import io
import sys
import zipfile

# Distributions whose import name differs from the name pip knows them by.
_IMPORT_ALIASES = {"pyyaml": "yaml"}

# Provided by the Lambda Python runtime image, so deliberately not packaged.
_RUNTIME_PROVIDED = {"boto3", "botocore"}


def _requirement_roots(requirements: list[str]) -> set[str]:
    """Import roots the declared requirements make available."""
    roots = set()
    for req in requirements:
        name = req.split(";")[0].strip()
        for sep in (">=", "<=", "==", "!=", "~=", ">", "<", "["):
            name = name.split(sep)[0]
        name = name.strip().lower()
        roots.add(_IMPORT_ALIASES.get(name, name.replace("-", "_")))
    return roots


def _imports(tree: ast.AST, package: str) -> set[tuple[str, str | None]]:
    """Every ``(module, name)`` one source file imports, relative ones resolved.

    ``name`` is ``None`` for ``import module``, and each imported name for
    ``from module import name``: when ``module`` is a package, ``name`` may be
    a module of its own that the zip must hold.
    """
    found: set[tuple[str, str | None]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update((alias.name, None) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                module = f"{package}.{node.module}" if node.module else package
            else:
                module = node.module or ""
            if module:
                found.update((module, alias.name) for alias in node.names)
    return found


#: Expressions whose names are their own scope's, not the module's.
_OWN_SCOPE = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.Lambda)


def _binds(init_source: str, name: str, package: str) -> bool:
    """Whether the ``__init__`` of ``package`` gives it the attribute ``name``.

    Module-level statements only: a name a function, a class body or a
    comprehension binds is not the package's, and an annotation with no value
    binds nothing. The ``__init__`` importing ``name`` from its own package
    under that same name proves nothing either: that is the import being
    checked.
    """
    pending: list[ast.AST] = list(ast.parse(init_source).body)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            if node.name == name:
                return True
            continue
        if isinstance(node, _OWN_SCOPE) or (isinstance(node, ast.AnnAssign) and not node.value):
            continue
        if isinstance(node, ast.Import | ast.ImportFrom):
            own = isinstance(node, ast.ImportFrom) and (
                (node.level == 1 and node.module is None)
                or (node.level == 0 and node.module == package)
            )
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if bound in (name, "*") and not (own and alias.name in (name, "*")):
                    return True
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id == name:
            return True
        pending.extend(ast.iter_child_nodes(node))
    return False


def assert_package_imports_resolve(zip_bytes: bytes, requirements: list[str]) -> None:
    """Every module the packaged code imports is vendored, declared, or stdlib.

    Args:
        zip_bytes: A built Lambda deployment package.
        requirements: The builder's ``_get_runtime_requirements()`` output.
    """
    allowed_roots = _requirement_roots(requirements) | _RUNTIME_PROVIDED
    allowed_roots |= sys.stdlib_module_names

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = set(zf.namelist())
        sources = {n: zf.read(n).decode() for n in names if n.endswith(".py")}

    top_level_dirs = {n.split("/")[0] for n in names if "/" in n}
    missing: list[str] = []

    for path, source in sources.items():
        package = path.rsplit("/", 1)[0].replace("/", ".") if "/" in path else ""
        for module, name in _imports(ast.parse(source), package):
            root = module.split(".")[0]
            if root in top_level_dirs:
                # A packaged package: the exact submodule must be there too.
                expected = module.replace(".", "/")
                if f"{expected}.py" in names:
                    continue
                init = f"{expected}/__init__.py"
                if init not in names:
                    missing.append(f"{path} imports {module}, which is not in the package")
                elif name not in (None, "*") and not (
                    # `from package import name`: a module of the package, or
                    # a name its __init__ binds. The stub's __init__ is empty,
                    # so a module imported this way must be in the zip.
                    f"{expected}/{name}.py" in names
                    or f"{expected}/{name}/__init__.py" in names
                    or _binds(sources[init], name, module)
                ):
                    missing.append(
                        f"{path} imports {name} from {module}, which is neither a module "
                        "in the package nor a name its __init__ binds"
                    )
            elif root not in allowed_roots:
                missing.append(f"{path} imports {module}, which is neither vendored nor declared")

    assert not missing, "Lambda package has unresolvable imports:\n  " + "\n  ".join(missing)
