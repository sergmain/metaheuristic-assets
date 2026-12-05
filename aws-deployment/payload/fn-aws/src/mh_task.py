# The Task side every Function of this payload shares: metas, declared variables, where their files are, and the
# production input. Pure - no AWS, no PyYAML - so tests import it directly.
#
# Every name a Function reads or writes is bound in the .mhsc by a 'variable-for-<role>' meta, never inside the
# Function (the vc-application convention).

import os

ARTIFACTS_DIR = 'artifacts'


def meta_value(metas, key):
    for meta in metas or []:
        if isinstance(meta, dict) and meta.get(key) is not None:
            return str(meta.get(key))
    return None


def meta_keys(metas):
    return sorted({key for meta in metas or [] if isinstance(meta, dict) for key in meta})


def require_meta(metas, key):
    value = meta_value(metas, key)
    if value is None or not value.strip():
        raise ValueError("meta '" + key + "' is required and was not declared. Declared metas: " + str(meta_keys(metas)))
    return value.strip()


def find_variable(variables, name):
    for var in variables or []:
        if isinstance(var, dict) and var.get('name') == name:
            return var
    declared = [v.get('name') for v in variables or [] if isinstance(v, dict)]
    raise ValueError("variable '" + name + "' is not declared in the task params. Declared: " + str(declared))


def input_path(working_path, var):
    return os.path.join(working_path, str(var.get('dataType') or 'variable'), str(var['id']))


def output_path(working_path, var):
    return os.path.join(working_path, ARTIFACTS_DIR, str(var['id']))


def read_text(path):
    with open(path, 'r', encoding='utf-8') as f:
        return f.read()


def write_text(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(content)


def read_input(task, role):
    """The content of the input bound to meta 'variable-for-<role>', or None when that input is nullified."""
    var = find_variable(task.get('inputs'), require_meta(task.get('metas'), 'variable-for-' + role))
    return None if var.get('empty') else read_text(input_path(task['workingPath'], var))


def output_target(task, role):
    """The file of the output bound to meta 'variable-for-<role>'. Resolve it BEFORE any AWS call: a missing
    output declaration is a SourceCode defect, and finding it after the account was changed is too late."""
    var = find_variable(task.get('outputs'), require_meta(task.get('metas'), 'variable-for-' + role))
    return output_path(task['workingPath'], var)


def meta_list(metas, key):
    """A required meta holding a comma-separated list, as a list of its non-blank items in order."""
    return [item.strip() for item in require_meta(metas, key).split(',') if item.strip()]


def read_variable(task, name):
    """The content of the input variable with this name, or None when it is nullified."""
    var = find_variable(task.get('inputs'), name)
    return None if var.get('empty') else read_text(input_path(task['workingPath'], var))


def is_production(text):
    """Production exactly when the input's content is "true" (DAHF); a null, false or anything else is synthetic."""
    return text is not None and text.strip() == 'true'
