"""Physical Snakemake edges with explicit conditional component receipts.

This module only expands source-owned patterns and supplied wildcards. It does
not inspect output files, receipts, Snakemake's DAG, or its internal rule objects.
The public params-function output argument declares whether physical artifacts
are required, independently of conditional receipt-only branches.
"""
from __future__ import annotations

import base64
import json
import inspect
import os
import re
from types import SimpleNamespace

from daylily_omics_analysis.terminal_branch import SCHEMA, TerminalBranchError

WILDCARD = re.compile(r"\{([a-zA-Z_]\w*)\}")


def _expand(value, wildcards):
    return WILDCARD.sub(lambda m: str(getattr(wildcards, m[1])), str(value))


class IOList(list):
    """Named and positional paths, supporting normal shell field formatting."""
    def __str__(self):
        return " ".join(str(x) for x in self)


class BranchContext(dict):
    """JSON-safe job properties plus named paths for shell formatting.

    Keep only the encoded runtime contract in scheduler job properties, rather
    than serializing several redundant copies of large cohort path lists.
    The rule's params function reconstructs named paths in each execution.
    """
    def __init__(self, native_input, native_output, encoded, spec):
        super().__init__(encoded=encoded)
        self.input, self.output = native_input, native_output
        self.encoded, self.spec = encoded, spec


class IOSpec:
    def __init__(self, *args, **kwargs):
        self.args, self.kwargs = args, kwargs

    def resolve(self, wildcards):
        def resolve(value):
            if callable(value):
                return resolve(value(wildcards))
            if isinstance(value, (list, tuple)):
                return IOList(x for child in value for x in flatten(resolve(child)))
            return _expand(value, wildcards)

        result = IOList()
        for value in self.args:
            result.extend(flatten(resolve(value)))
        for key, value in self.kwargs.items():
            resolved = resolve(value)
            setattr(result, key, resolved)
            result.extend(flatten(resolved))
        return result

    def output_patterns(self):
        return [item for value in (*self.args, *self.kwargs.values()) for item in flatten(value)]


def flatten(value):
    if isinstance(value, (list, tuple)):
        return [item for child in value for item in flatten(child)]
    return [value]


class ArtifactOwner:
    def __init__(self, pattern, receipt, owner, constraints, schema, role, conditional,
                 outcome_directory=None):
        self.pattern, self.receipt, self.owner = os.path.abspath(str(pattern)), str(receipt), owner
        self.schema = schema
        self.role = role
        self.conditional = conditional
        self.outcome_directory = outcome_directory
        seen = set()
        pieces, cursor = [], 0
        for match in WILDCARD.finditer(self.pattern):
            pieces.append(re.escape(self.pattern[cursor:match.start()]))
            key = match[1]
            if key in seen:
                pieces.append(f"(?P={key})")
            else:
                pieces.append(f"(?P<{key}>{re.escape(constraints[key]) if key in constraints else '[^/]+'})")
                seen.add(key)
            cursor = match.end()
        pieces.append(re.escape(self.pattern[cursor:]))
        self.regex = re.compile("^" + "".join(pieces) + "$")

    def match(self, path):
        matched = self.regex.fullmatch(os.path.abspath(str(path)))
        if not matched:
            return None
        values = matched.groupdict()
        wildcards = SimpleNamespace(**values)
        return {"receipt": _expand(self.receipt, wildcards), "owner": self.owner,
                "schema": self.schema, "conditional": self.conditional,
                "outcome_directory": (_expand(self.outcome_directory, wildcards)
                                      if self.outcome_directory is not None else None),
                "analysis_unit_uid": values.get("sample"),
                "artifacts": [str(path)], "roles": {str(path): self.role} if self.role else {}}


class TerminalDAG:
    def __init__(self, *, sample_id=None):
        self.owners = []
        self.sample_id = sample_id

    def register(self, *, artifacts, receipt, owner, constraints=None, schema=SCHEMA,
                 roles=None, conditional=True, outcome_directory=None):
        """Register an explicit component contract; its artifacts may be absent."""
        if schema != SCHEMA and (not roles or set(roles) != set(artifacts) or not self.sample_id):
            raise TerminalBranchError(f"{owner}: component artifact roles and sample identity are required")
        for artifact in artifacts:
            self.owners.append(ArtifactOwner(artifact, receipt, owner, constraints or {}, schema,
                                             roles[artifact] if roles else None, conditional,
                                             outcome_directory))

    def binding(self, path):
        matches = [binding for owner in self.owners if (binding := owner.match(path))]
        if len(matches) > 1:
            raise TerminalBranchError(f"ambiguous terminal artifact owner: {path}")
        if not matches:
            return None
        binding = matches[0]
        unit = binding["analysis_unit_uid"]
        binding["sample_id"] = self.sample_id(SimpleNamespace(sample=unit)) if unit and self.sample_id else None
        return binding

    def dependencies(self, paths):
        """Keep native file edges except where an explicit contract permits absence."""
        dependencies = []
        for path in paths:
            binding = self.binding(path)
            if binding and binding["conditional"]:
                dependencies.append(binding["receipt"])
                if binding["outcome_directory"] is not None:
                    dependencies.append(binding["outcome_directory"])
            else:
                dependencies.append(path)
        return dependencies

    def rule(self, name, *, inputs, outputs, constraints=None, conditional=False,
             outcome_directory=None):
        return TerminalRule(self, name, inputs, outputs, constraints or {}, conditional,
                            outcome_directory)


class TerminalRule:
    def __init__(self, dag, name, inputs, outputs, constraints, conditional,
                 outcome_directory=None):
        self.dag, self.name, self.inputs, self.outputs = dag, name, inputs, outputs
        if not isinstance(conditional, bool):
            raise TerminalBranchError(f"{name}: conditional must be a declared boolean")
        self.conditional = conditional
        if outcome_directory is not None and (
            not conditional or not getattr(outcome_directory, "flags", {}).get("directory")
        ):
            raise TerminalBranchError(f"{name}: outcome_directory requires a conditional directory output")
        self.outcome_directory = outcome_directory
        patterns = outputs.output_patterns()
        if not patterns or any(callable(x) for x in patterns):
            raise TerminalBranchError(f"{name}: explicit output patterns required")
        # Keep the receipt outside the owned tree. The tree contains generated
        # derivatives on PASS, or only an outcome record when not applicable.
        receipt_base = outcome_directory if outcome_directory is not None else patterns[0]
        self.receipt = str(receipt_base) + f".{name}.terminal.json"
        keys = set(WILDCARD.findall(self.receipt))
        if any(set(WILDCARD.findall(str(x))) != keys for x in patterns):
            raise TerminalBranchError(f"{name}: output wildcard sets differ")
        dag.register(artifacts=patterns, receipt=self.receipt, owner=name,
                     constraints=constraints, conditional=conditional,
                     outcome_directory=outcome_directory)

    def physical_outputs(self):
        """Original flagged output objects for Snakemake's native ownership."""
        if self.outcome_directory is not None:
            return [self.outcome_directory]
        return [] if self.conditional else self.outputs.output_patterns()

    def dependencies(self, wildcards):
        return self.dag.dependencies(self.inputs.resolve(wildcards))

    def parameters(self, values):
        """Preserve native input/output parameters used by the scientific body."""
        if values.args:
            raise TerminalBranchError(f"{self.name}: name each rule parameter")
        def wrap(value):
            if not callable(value):
                return value
            names = set(inspect.signature(value).parameters)
            if not names.intersection({"input", "output"}):
                return value
            def resolve(wildcards, input, output, threads, resources):
                supplied = {"wildcards": wildcards, "input": self.inputs.resolve(wildcards),
                            "output": self.outputs.resolve(wildcards),
                            "threads": threads, "resources": resources}
                unknown = names - set(supplied)
                if unknown:
                    raise TerminalBranchError(f"{self.name}: unknown parameter arguments {unknown}")
                return value(**{key: supplied[key] for key in names})
            return resolve
        return {name: wrap(value) for name, value in values.kwargs.items()}

    def context(self, wildcards, output=None):
        native_input = self.inputs.resolve(wildcards)
        native_output = self.outputs.resolve(wildcards)
        receipt = _expand(self.receipt, wildcards)
        outcome_directory = (_expand(self.outcome_directory, wildcards)
                             if self.outcome_directory is not None else None)
        if outcome_directory is not None:
            owned_root = os.path.abspath(outcome_directory)
            if any(os.path.commonpath((owned_root, os.path.abspath(path))) == owned_root
                   for path in native_input):
                raise TerminalBranchError(f"{self.name}: outcome directory contains a native input")
        required_outputs = [str(path) for path in (output or [])
                            if str(path) not in (receipt, outcome_directory)]
        undeclared = set(required_outputs) - {str(path) for path in native_output}
        if undeclared:
            raise TerminalBranchError(f"{self.name}: undeclared physical outputs {undeclared}")
        bindings = {}
        for path in native_input:
            binding = self.dag.binding(path)
            if binding and binding["conditional"]:
                key = binding["receipt"]
                if key in bindings:
                    bindings[key]["artifacts"].extend(binding["artifacts"])
                    bindings[key]["roles"].update(binding["roles"])
                else:
                    bindings[key] = binding
        spec = {
            "branch": self.name, "analysis_unit_uid": getattr(wildcards, "sample", None),
            "sample_id": self.dag.sample_id(wildcards) if hasattr(wildcards, "sample") and self.dag.sample_id else None,
            "receipt": receipt, "upstream": list(bindings.values()),
            "required_outputs": required_outputs,
            "outcome_directory": outcome_directory,
            "analysis_clone": os.path.abspath(os.curdir),
            "outputs": [{"path": _expand(path, wildcards),
                         "directory": bool(getattr(path, "flags", {}).get("directory")),
                         "touch": bool(getattr(path, "flags", {}).get("touch"))}
                        for path in self.outputs.output_patterns()],
        }
        encoded = base64.b64encode(json.dumps(spec, sort_keys=True).encode()).decode()
        return BranchContext(native_input, native_output, encoded, spec)


def terminal_shell(command):
    """Check eligibility before launching any tool, then publish its receipt.

    The tool body runs in its own strict subshell. It must not be the condition
    of an if statement: bash would disable errexit inside that body.
    """
    command = re.sub(r"(?<!\{)\{(input|output)(?=[.\[:}])", r"{params.branch.\1", command)
    return r"""
        set -euo pipefail
        terminal_spec_file="$(mktemp "${{TMPDIR:-/tmp}}/dayoa-terminal-branch.XXXXXX.json")"
        export DAYOA_TERMINAL_INVOCATION_ID="${{terminal_spec_file##*/}}"
        trap 'rm -f "$terminal_spec_file"' EXIT
        base64 --decode > "$terminal_spec_file" <<'DAYOA_TERMINAL_SPEC'
{params.branch.encoded}
DAYOA_TERMINAL_SPEC
        branch_rc=0
        python workflow/scripts/terminal_branch.py prepare --spec-file "$terminal_spec_file" || branch_rc=$?
        if [[ "$branch_rc" == 10 ]]; then exit 0; fi
        if [[ "$branch_rc" != 0 ]]; then exit "$branch_rc"; fi
        set +e
        (
          set -euo pipefail
    """ + command + r"""
        )
        branch_rc=$?
        set -e
        python workflow/scripts/terminal_branch.py finish --spec-file "$terminal_spec_file" --return-code "$branch_rc"
    """
