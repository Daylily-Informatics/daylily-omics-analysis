"""Render explicit file/prefix localization around an unchanged rule command.

This is opt-in: callers name every localized field. Logs and metadata are never
rewritten implicitly. Terminal rules compose this inside ``terminal_shell`` so
eligibility is checked first and the receipt is written after publication.
"""

from __future__ import annotations

import re


_FIELD = re.compile(r"(?:input|output|params)\.[A-Za-z_][A-Za-z_0-9]*\Z")


def nvme_shell(command, *, label, log, outputs, prefixes=(), inputs=(), workspaces=(), directories=()):
    """Localize named scalar files and output prefixes, then publish on success.

    ``prefixes`` preserves tool-created sidecars as well as declared outputs.
    Directory outputs publish regular-file trees after command success.
    List-valued fields require their own explicit wrapper.
    Staging is reserved for inputs that are read repeatedly; single-pass inputs
    can continue streaming from their declared read-only source.
    """
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", label):
        raise ValueError(f"Invalid NVMe rule label: {label!r}")
    if not re.fullmatch(r"log(?:\.[A-Za-z_][A-Za-z_0-9]*)?", log):
        raise ValueError(f"Invalid durable log field: {log!r}")
    fields = list(dict.fromkeys((*outputs, *directories, *prefixes, *workspaces, *inputs)))
    if not outputs or len(set(outputs)) != len(outputs) or set(inputs) & (set(outputs) | set(prefixes) | set(directories) | set(workspaces)):
        raise ValueError("NVMe localization requires outputs and disjoint input fields")
    if any(not _FIELD.fullmatch(field) for field in fields):
        raise ValueError("NVMe localization accepts named scalar fields only")
    setup = [
        "set -euo pipefail",
        f"mkdir -p \"$(dirname {{{log}:q}})\"",
        f"exec >> {{{log}:q}} 2>&1",
        "source workflow/scripts/dayoa_nvme_io.bash",
        f"dayoa_nvme_init {label}",
    ]
    for index, field in enumerate(fields):
        setup += [
            f"nvme_source_{index}=({{{field}:q}})",
            f'[[ "${{{{#nvme_source_{index}[@]}}}}" == 1 ]] || '
            f'{{{{ echo "ERROR: {field} must be one path" >&2; exit 2; }}}}',
            f'nvme_original_{index}="${{{{nvme_source_{index}[0]}}}}"',
            f'nvme_path_{index}="$(dayoa_nvme_path "$nvme_original_{index}")"',
        ]
        if field in inputs:
            setup.append(
                f'dayoa_nvme_copy_input "$nvme_original_{index}" "$nvme_path_{index}"'
            )
        else:
            setup.append(f'mkdir -p "$(dirname "$nvme_path_{index}")"')
        command = command.replace("{" + field + ":q}", f'"${{{{nvme_path_{index}}}}}"')
        command = command.replace("{" + field + "}", f"${{{{nvme_path_{index}}}}}")
    local_outputs = " ".join('"${{nvme_path_' + str(fields.index(field)) + '}}"' for field in (*outputs, *directories))
    command = command.replace("{output:q}", local_outputs).replace("{output}", local_outputs)
    finish = ["dayoa_nvme_publication_begin"]
    for field in directories:
        index = fields.index(field)
        finish.append(f'dayoa_nvme_publication_directory "$nvme_path_{index}" "$nvme_original_{index}"')
    for field in outputs:
        index = fields.index(field)
        finish.append(f'dayoa_nvme_publication_add "$nvme_path_{index}" "$nvme_original_{index}"')
    for field in prefixes:
        index = fields.index(field)
        finish.append(f'dayoa_nvme_publication_prefix "$nvme_path_{index}" "$nvme_original_{index}"')
    finish += ["dayoa_nvme_publication_commit", "dayoa_spool_finish"]
    # A failing command must never reach publication. Keeping the command in
    # the same shell also retains the spool helper's exit/signal cleanup trap.
    return ("\n".join(setup) + "\ndayoa_io_begin compute\n" + command
            + "\ndayoa_io_end 0 NA\n" + "\n".join(finish))
