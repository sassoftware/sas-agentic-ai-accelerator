# Copyright © 2026, SAS Institute Inc., Cary, NC, USA.  All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Deterministic asset generation: manifest in, bytes out.

Same manifest + same tool version = same bytes on every platform:
all files are rendered with LF line endings, fixed key order and no
timestamps. This module is pure (no filesystem writes) so the CLI, CI
and tests all share one code path.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .. import __version__
from .manifest import ModelManifest, OptionSpec, described, key_name_refusal

SCORE_TEMPLATE_SUFFIX = ".py.j2"
# Score templates that address a model by Azure DEPLOYMENT NAME and build their
# endpoint from a resource host at run time. They share the deployment/resource/
# api-version render context and the same extra options.json entries;
# azure_openai_env additionally resolves the deployment and the key from the
# container's environment instead of taking them as scoring inputs.
AZURE_TEMPLATES = ("azure_openai_v1", "azure_openai_env", "emb_azure_openai_v1")
AZURE_ENV_TEMPLATE = "azure_openai_env"
AZURE_EMBEDDING_TEMPLATE = "emb_azure_openai_v1"
# Score templates that call a self-hosted OpenAI-compatible server (Ollama,
# vLLM). The server's base URL and its optional token are properties of the
# deployment, read from the container's environment - never scoring options.
SELFHOSTED_TEMPLATES = ("openai_compat_selfhosted", "emb_openai_compat_selfhosted")
# Score templates that send the provider key a call carries in the API_KEY
# option - the ones `auth.mode: env` can feed from the container's environment
# instead (partials/_env_api_key.py.j2). In the other modes they read the option
# through partials/_option_api_key.py.j2, which fails naming API_KEY when a call
# carries none. The others take no key (self-hosted
# weights), read their own token variable (OpenAI-compatible servers) or the
# AWS credential chain (sigv4), or already read the key from the environment
# (azure_openai_env).
KEY_OPTION_TEMPLATES = (
    "openai_chat", "anthropic_messages", "gemini_generate", "bedrock_converse", "azure_openai_v1",
    "dec_systemone_api", "dec_gemini", "emb_openai", "emb_voyage", "emb_gemini", "emb_bedrock_titan",
    "emb_bedrock_cohere", "emb_azure_openai_v1",
)


class GenerationError(RuntimeError):
    pass


class OptionError(GenerationError):
    """An option the score template cannot take as the manifest declares it:
    one outside the vocabulary without an inline type, one its score template
    family does not support, two that exclude each other. `mdb import` names
    the options.json of the folder as the place to repair it."""


class OptionRuleError(GenerationError):
    """An option that breaks the rule of check_options_json. `mdb import`
    names the options.json of the folder as the place to repair it."""


#: The sentence a call of such a score code fails with when it carries no
#: API_KEY option (partials/_option_api_key.py.j2).
NO_API_KEY_FAILURE = "No API key: pass the provider key in the API_KEY option of the call."


def key_env_var(manifest: ModelManifest) -> str:
    """The container environment variable an `auth.mode: env` definition
    reads its key from, '' for any other mode. Refuses env mode on a score
    template that sends no API_KEY - it would have no key to replace -, and
    auth.mode none on one that sends it: options.json then has no API_KEY,
    and every call would fail for an option the model does not declare. A
    score code kept by hand (generation.overrides, such as the self-hosted
    Llama and Phi folders of the repository) is not the template's, and
    is not refused."""
    auth = manifest.provider.auth
    if (auth.mode == "none" and manifest.runtime.template in KEY_OPTION_TEMPLATES
            and effective_score_file(manifest) not in manifest.generation.overrides):
        raise GenerationError(
            f"auth.mode 'none' gives an options.json without API_KEY, and the score template "
            f"'{manifest.runtime.template}' sends the provider key a call carries in the API_KEY option - every call "
            f"would fail with '{NO_API_KEY_FAILURE}' Set auth.mode 'api_key' with auth.key_name (the entry of the "
            "credential domain that holds the key, such as OpenAI), or auth.mode 'env' (the key from a container "
            "environment variable, auth.env_var).")
    if auth.mode != "env":
        return ""
    if manifest.runtime.template not in KEY_OPTION_TEMPLATES:
        raise GenerationError(
            "auth.mode 'env' needs a score template that sends a provider key, "
            f"and '{manifest.runtime.template}' sends none from the API_KEY option - use auth.mode "
            "'none' (or 'api_key' with a template that takes one).")
    return auth.env_var or ""


@dataclass
class CoreAssets:
    """Static definition-core content, loaded once."""

    core_dir: Path
    vocabulary: dict[str, Any]
    api_key_meta: dict[str, str]
    boilerplate: dict[str, Any]
    var_files: dict[str, tuple[str, str]]  # kind -> (inputVar, outputVar)

    @classmethod
    def load(cls, core_dir: Path) -> "CoreAssets":
        static = core_dir / "static"
        vocab_doc = json.loads((static / "option-vocabulary.json").read_text(encoding="utf-8"))
        return cls(
            core_dir=core_dir,
            vocabulary=vocab_doc["options"],
            api_key_meta=vocab_doc["api_key"],
            boilerplate=json.loads((static / "modelconfig-boilerplate.json").read_text(encoding="utf-8")),
            var_files={
                "llm": (
                    (static / "inputVar-llm.json").read_text(encoding="utf-8"),
                    (static / "outputVar-llm.json").read_text(encoding="utf-8"),
                ),
                "embedding": (
                    (static / "inputVar-emb.json").read_text(encoding="utf-8"),
                    (static / "outputVar-emb.json").read_text(encoding="utf-8"),
                ),
                "decision": (
                    (static / "inputVar-dec.json").read_text(encoding="utf-8"),
                    (static / "outputVar-dec.json").read_text(encoding="utf-8"),
                ),
            },
        )

    def jinja(self) -> Environment:
        return Environment(
            loader=FileSystemLoader(str(self.core_dir / "templates")),
            undefined=StrictUndefined,
            keep_trailing_newline=True,
            autoescape=False,
        )


def score_file_name(model_id: str) -> str:
    parts = model_id.split("_")
    camel = parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:])
    return f"{camel}Score.py"


def effective_score_file(manifest: ModelManifest) -> str:
    """The score filename this definition actually uses (migrated folders keep
    their legacy name via generation.score_code_file)."""
    return manifest.generation.score_code_file or score_file_name(manifest.model_id)


def _py_literal(value: Any) -> str:
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, (int, float)):
        return json.dumps(value)
    return json.dumps(str(value))


def _trim_number(value: float) -> str:
    if value == int(value):
        return str(int(value))
    return json.dumps(value)


def _resolve_option(name: str, spec: OptionSpec, core: CoreAssets) -> dict[str, Any]:
    vocab = core.vocabulary.get(name, {})
    if not vocab and spec.type is None:
        raise OptionError(
            f"Option '{name}' is not in the option vocabulary and declares no inline type. "
            "Add it to definition-core/static/option-vocabulary.json, or declare it inline "
            "with type/description (it then passes through to the provider under its own name)."
        )
    resolved = {
        "type": spec.type or vocab.get("type", "number"),
        "default": spec.default,
        "min": spec.min if spec.min is not None else vocab.get("min"),
        "max": spec.max if spec.max is not None else vocab.get("max"),
        "values": spec.values or vocab.get("values"),
        "label": spec.label or vocab.get("label"),
        "description": spec.description or vocab.get("description", ""),
        "range": spec.range or vocab.get("range"),
        "families": vocab.get("families", {}),
        "informational": spec.informational if spec.informational is not None
        else vocab.get("informational", False),
        # Not in the vocabulary: UIs show the raw name/author description, and
        # there is no standardized label or cross-provider translation
        "custom": not vocab,
    }
    return resolved


def list_custom_options(manifest: ModelManifest, core: CoreAssets) -> list[str]:
    """Names of options this manifest declares outside the standardized vocabulary."""
    return [name for name in manifest.options if name not in core.vocabulary]


def _legacy_range(name: str, resolved: dict[str, Any], manifest: ModelManifest) -> str:
    template = resolved.get("range")
    if template and "{max}" in template:
        max_value = resolved.get("max") or manifest.metadata.context_length or 200000
        return template.replace("{max}", str(int(max_value)))
    if template and "{default}" in template:
        return template.replace("{default}", str(resolved["default"]))
    if template:
        return template
    if resolved["type"] == "enum" and resolved.get("values"):
        return " | ".join(resolved["values"])
    if resolved.get("min") is not None and resolved.get("max") is not None:
        return f"{_trim_number(resolved['min'])} - {_trim_number(resolved['max'])}"
    return ""


def _checked_value_map(name: str, spec: OptionSpec, resolved: dict[str, Any]) -> Optional[dict[str, str]]:
    """The manifest's own value_map of an option, checked against the
    option's normalized values: every one of them is a key, and nothing else
    is - a missing key would send the fallback for a value the UI offers, an
    extra one names a value no caller can choose. None where there is none."""
    if spec.value_map is None:
        return None
    normalized = list(resolved.get("values") or [])
    missing = [value for value in normalized if value not in spec.value_map]
    unknown = [key for key in spec.value_map if key not in normalized]
    if missing or unknown:
        problems = []
        if missing:
            problems.append(f"no entry for {', '.join(missing)}")
        if unknown:
            problems.append(f"{', '.join(unknown)} {'is' if len(unknown) == 1 else 'are'} not a value of the option")
        raise GenerationError(
            f"Option '{name}': value_map must map exactly the normalized values "
            f"{' | '.join(normalized)} to the provider's values - {'; '.join(problems)}."
        )
    return {value: spec.value_map[value] for value in normalized}


def drop_family_value_maps(manifest: ModelManifest, core: "CoreAssets") -> list[str]:
    """Take out every option value_map that says what the score-template
    family's map in the vocabulary says already, so a definition only carries
    a map where its model differs from its family. Returns the option names
    whose map was dropped. `mdb add` calls it after an adapter filled the maps
    from the catalog."""
    dropped = []
    for name, spec in manifest.options.items():
        if spec.value_map is None:
            continue
        family_map = core.vocabulary.get(name, {}).get("families", {}).get(manifest.runtime.template, {})
        if family_map.get("value_map") == spec.value_map:
            spec.value_map = None
            dropped.append(name)
    return dropped


CAST_FN = {"float": "float", "int": "int", "str": "str", "bool": "bool"}
# Python coercion for custom pass-through options, keyed by option type
TYPE_CAST = {"number": "float", "int": "int", "bool": "bool", "enum": "str", "string": "str"}
# The dict the picker of mutually exclusive options writes into, where it is not the request body
EXCLUSIVE_TARGET = {"bedrock_converse": "inferenceConfig", "bedrock_converse_sigv4": "inferenceConfig"}


def _score_blocks(manifest: ModelManifest, core: CoreAssets) -> dict[str, str]:
    family = manifest.runtime.template
    defaults_lines: list[str] = []
    body_lines: list[str] = []
    generate_lines: list[str] = []
    # Options the provider refuses to accept together, keyed by group name. The
    # first member declared in the manifest wins when the caller sets neither.
    exclusive: dict[str, list[tuple[str, str, str]]] = {}
    # The dict of the score code the picker writes them into: the request body,
    # or for Bedrock its inferenceConfig (Claude on Bedrock refuses temperature
    # and topP together, as Claude does on Anthropic's own API)
    exclusive_target = EXCLUSIVE_TARGET.get(family, "payload")
    # Fields of nested request objects, keyed by the object: {outer: [(field, expression)]}
    nested: dict[str, list[tuple[str, str]]] = {}
    thinking_block = ""

    if family == "anthropic_messages" and {"reasoning_effort", "thinking_budget"} <= set(manifest.options):
        # Two thinking controls of two model generations: a budget sends
        # thinking {type: enabled}, which a model with adaptive thinking
        # refuses, and reasoning_effort sends output_config.effort, which an
        # older model refuses.
        raise OptionError(
            "Options 'reasoning_effort' and 'thinking_budget' exclude each other: reasoning_effort "
            "(output_config.effort) is for Claude models with adaptive thinking, thinking_budget "
            "(thinking type enabled) for older ones - keep the one the model takes."
        )

    for name, spec in manifest.options.items():
        resolved = _resolve_option(name, spec, core)
        if spec.value_map is not None and (resolved["informational"] or resolved["custom"]):
            # Checked before either branch skips the translation, so a map
            # is never silently dropped from what the score code sends
            reason = ("is informational and never enters the score code" if resolved["informational"]
                      else "is a custom option outside the vocabulary and is sent as-is under its own name")
            raise GenerationError(
                f"Option '{name}' declares a value_map, but it {reason} - nothing translates its "
                "values; remove value_map (for a custom option, list the provider's own values)."
            )
        if resolved["informational"]:
            continue  # options.json only - never enters the score script
        defaults_lines.append(f'        "{name}": {_py_literal(spec.default)},')
        if resolved["custom"]:
            # Custom pass-through: sent to the provider as-is under its own
            # name - the author owns compatibility (mdb warns about this)
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
                raise GenerationError(
                    f"Custom option name '{name}' is not a valid identifier - it would render "
                    "broken score code. Use letters, digits and underscores only."
                )
            cast = CAST_FN[TYPE_CAST.get(resolved["type"], "str")]
            if family == "hf_transformers":
                generate_lines.append(f"        {name}={cast}(options['{name}'])")
            else:
                body_lines.append(f'        "{name}": {cast}(options["{name}"]),')
            continue
        family_map = resolved["families"].get(family)
        if family_map is None:
            raise OptionError(
                f"Option '{name}' is not supported by score template family '{family}'. "
                "Remove the option or extend the vocabulary."
            )
        if spec.value_map is not None and "value_map" not in family_map:
            raise GenerationError(
                f"Option '{name}' declares a value_map, but score template family '{family}' does not "
                "translate its values - remove value_map."
            )
        if family_map.get("builtin"):
            continue  # the template itself consumes the option (e.g. Embedding_Mode branch)
        cast = CAST_FN.get(family_map.get("cast", "str"), "str")
        if "value_map" in family_map and "body_key" in family_map:
            # Normalized enum translated to the provider's own value set, e.g.
            # the 5-level reasoning scale where 'maximum' maps to OpenAI 'high'
            # - or to this model's own set where the manifest names one
            value_map = _checked_value_map(name, spec, resolved) or family_map["value_map"]
            fallback = value_map.get(str(spec.default), next(iter(value_map.values())))
            expression = (f'{json.dumps(value_map)}'
                          f'.get(str(options["{name}"]), {json.dumps(fallback)})')
            body_key = family_map["body_key"]
            if "." in body_key:
                # A field of a nested request object, e.g. Anthropic's
                # output_config.effort: collected so that several options of
                # one object render as one entry of the payload literal
                outer, inner = body_key.split(".", 1)
                nested.setdefault(outer, []).append((inner, expression))
            else:
                body_lines.append(f'        "{body_key}": {expression},')
            continue
        if "body_key" in family_map:
            body_key = family_map["body_key"]
            if body_key == "__thinking__":
                # Extended thinking pins temperature to 1 and forbids top_p
                # entirely, so drop whatever the sampling block just decided.
                thinking_block = (
                    '    if int(options.get("thinking_budget", 0)) > 0:\n'
                    '        payload["thinking"] = {"type": "enabled", '
                    '"budget_tokens": int(options["thinking_budget"])}\n'
                    '        payload["temperature"] = 1\n'
                    '        payload.pop("top_p", None)\n'
                )
            elif "exclusive_group" in family_map:
                exclusive.setdefault(family_map["exclusive_group"], []).append(
                    (name, body_key, cast)
                )
            else:
                body_lines.append(f'        "{body_key}": {cast}(options["{name}"]),')
        elif "generate_key" in family_map:
            generate_lines.append(f"        {family_map['generate_key']}={cast}(options['{name}'])")

    for outer, fields in nested.items():
        inner = ", ".join(f'"{key}": {expression}' for key, expression in fields)
        body_lines.append(f'        "{outer}": {{{inner}}},')

    return {
        "options_defaults_block": "\n".join(defaults_lines),
        "body_options_block": "\n".join(body_lines),
        "body_options_block_nested": "\n".join("    " + line for line in body_lines),
        "generate_options_block": ",\n".join(generate_lines),
        "exclusive_options_block": _exclusive_block(exclusive, exclusive_target),
        "thinking_block": thinking_block,
    }


def _exclusive_block(exclusive: dict[str, list[tuple[str, str, str]]], target: str = "payload") -> str:
    """Render the runtime picker for mutually exclusive options.

    Anthropic rejects `temperature` and `top_p` in the same request ("please use
    only one"), so the choice cannot be baked into the payload literal - it has
    to follow what the caller actually asked for on each call.
    """
    lines: list[str] = []
    for group, members in exclusive.items():
        if not members:
            continue
        preferred, preferred_key, preferred_cast = members[0]
        if len(members) == 1:
            lines.append(f'    {target}["{preferred_key}"] = {preferred_cast}(options["{preferred}"])')
            continue
        lines.append(
            f"    # The provider accepts only one of {group}: "
            f"{', '.join(name for name, _, _ in members)}."
        )
        keyword = "if"
        for name, body_key, cast in members[1:]:
            lines.append(f'    {keyword} "{name}" in requested and "{preferred}" not in requested:')
            lines.append(f'        {target}["{body_key}"] = {cast}(options["{name}"])')
            keyword = "elif"
        lines.append("    else:")
        lines.append(f'        {target}["{preferred_key}"] = {preferred_cast}(options["{preferred}"])')
    return "\n".join(lines) + "\n" if lines else ""


def _render_score(manifest: ModelManifest, core: CoreAssets) -> str:
    env = core.jinja()
    template_name = f"score/{manifest.runtime.template}{SCORE_TEMPLATE_SUFFIX}"
    try:
        template = env.get_template(template_name)
    except Exception as exc:
        raise GenerationError(f"Score template '{template_name}' not found in definition-core.") from exc
    context: dict[str, Any] = {
        "generated_header": (
            f"# GENERATED by mdb {__version__} from definition.yaml - edit definition.yaml "
            f"and run 'mdb generate {manifest.model_id}' instead of editing this file.\n"
        ),
        "model_id": manifest.model_id,
        "model_version": manifest.provider.model_version,
        "endpoint": manifest.provider.endpoint or "",
        "timeout_s": manifest.runtime.timeout_s,
        # The NAME of the variable an auth.mode env definition reads its key
        # from (partials/_env_api_key.py.j2); '' renders nothing.
        "key_env_var": key_env_var(manifest),
        **_score_blocks(manifest, core),
    }
    if manifest.runtime.template in AZURE_TEMPLATES:
        context["deployment_name"] = manifest.provider.model_version
        # The resource is only baked in when explicitly committed; otherwise the
        # definition stays environment-neutral and the container's
        # AZURE_OPENAI_RESOURCE decides at run time.
        params = manifest.provider.params
        context["azure_resource"] = params.get("resource", "") if params.get("commit_resource") else ""
        # Empty = the GA v1 endpoint; a version pins the legacy deployment-
        # scoped route some resources/policies still require. Not gated on
        # commit_resource - the API style belongs to the definition, while the
        # AZURE_OPENAI_API_VERSION container env var can still override it.
        context["azure_api_version"] = params.get("api_version", "") or ""
    if manifest.runtime.template in SELFHOSTED_TEMPLATES:
        # Self-hosted OpenAI-compatible servers (Ollama, vLLM). The base URL
        # resolves at runtime from an env var so one image serves any server;
        # the localhost default is a non-secret convenience, always baked in.
        params = manifest.provider.params
        context["base_url_env"] = params.get("base_url_env", "OPENAI_COMPAT_BASE_URL")
        context["base_url_default"] = params.get("base_url", "")
        context["token_env"] = params.get("token_env", "OPENAI_COMPAT_API_KEY")
    if manifest.runtime.template == "anthropic_messages":
        context["anthropic_version"] = manifest.provider.params.get("anthropic_version", "2023-06-01")
    if "bedrock" in manifest.runtime.template:
        context["region"] = manifest.provider.params.get("region", "")
    # Where the scorer loads a self-hosted model's weights from. "baked" keeps the
    # historical relative path next to the score code; "mounted" reads them from the
    # shared llm-weights volume, which every model container mounts at the same
    # place, so one staged copy serves them all.
    mounted = manifest.runtime.weights_source == "mounted"
    model_path = f"/pybox/model/mount/{manifest.model_id}" if mounted else f"./{manifest.model_id}"
    context["model_path"] = model_path
    if manifest.runtime.template == "hf_onnx":
        hf = manifest.provider.params.get("hf", {})
        # onnx_dir is a subdirectory of the model, so it follows the weights.
        onnx_dir = hf.get("onnx_dir", ".")
        context["onnx_dir"] = (
            model_path if onnx_dir == "." else f"{model_path}/{onnx_dir.lstrip('./')}"
        ) if mounted else onnx_dir
        context["chat_template"] = hf.get(
            "chat_template", "<|system|>\\n{systemPrompt}<|end|><|user|>\\n{userPrompt} <|end|>\\n<|assistant|>"
        )
    # A template that bakes provider.endpoint into the score code must get an
    # absolute URL. An adapter that builds its endpoint at run time (Azure) has
    # none, and inheriting a static template from a generic parent used to
    # render `modelEndpoint = '/embeddings'` - a scorer that only fails once a
    # container calls it. Refuse at generation time instead, for any template.
    if effective_score_file(manifest) not in manifest.generation.overrides:
        source = env.loader.get_source(env, template_name)[0]
        if "{{ endpoint }}" in source and not re.match(r"https?://", context["endpoint"]):
            raise GenerationError(
                f"{manifest.model_id}: score template '{manifest.runtime.template}' bakes "
                f"provider.endpoint into the score code, but the manifest has "
                f"{manifest.provider.endpoint!r} - the container would post to a bare path. "
                "Set provider.endpoint to a full URL, or use a template that builds its "
                "endpoint at run time (the azure-foundry templates do)."
            )
    rendered = template.render(**context)
    if not rendered.endswith("\n"):
        rendered += "\n"
    return rendered


def _render_options_json(manifest: ModelManifest, core: CoreAssets) -> str:
    entries: dict[str, dict[str, Any]] = {}
    for name, spec in manifest.options.items():
        resolved = _resolve_option(name, spec, core)
        entry: dict[str, Any] = {
            "default": spec.default,
            "range": _legacy_range(name, resolved, manifest),
            "description": resolved["description"],
        }
        # Additive typed-option fields for UI consumers (Prompt Builder): only
        # emitted for non-numeric types so legacy numeric entries stay byte-identical.
        if resolved["type"] in ("enum", "bool", "string"):
            entry["type"] = resolved["type"]
            if resolved["type"] == "enum" and resolved.get("values"):
                entry["values"] = resolved["values"]
        # Human-readable display label (additive; UIs fall back to the key)
        if resolved.get("label"):
            entry["label"] = resolved["label"]
        entries[name] = entry
    # Connection config - the Azure resource, API version and endpoint, the base
    # URL of a self-hosted server - is deliberately NOT an option: where a
    # container sends its requests is a property of the deployment, read from
    # its environment, not something a caller should be able to redirect per
    # call (or a UI show every user as a field).
    if manifest.provider.auth.mode == "api_key":
        entries["API_KEY"] = {
            "default": manifest.provider.auth.key_name,
            "range": core.api_key_meta["range"],
            "description": core.api_key_meta["description"].replace("{key_name}", manifest.provider.auth.key_name or ""),
        }
    check_options_json(entries)
    return json.dumps(entries, indent=4, ensure_ascii=False)


def _shown(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


#: The quotes the parser of the score code takes off the ends of a name and
#: of a value, after the blanks (str.strip()).
_PARSER_QUOTES = "\"'"


def read_by_score_code(text: str) -> Any:
    """What the parser of a generated score code (_options_parser.py.j2)
    reads of `text`, a value of the options string a run sends: the blanks
    and then the quotes off its ends, true and false in any case as true and
    false, a number where float() reads one that holds a point or int() one
    that does not, and else the text."""
    value = text.strip().strip(_PARSER_QUOTES)
    if value.lower() in ("true", "false"):
        return value.lower() == "true"
    try:
        return float(value) if "." in value else int(value)
    except ValueError:
        return value


def _read_as_written(text: str) -> bool:
    read = read_by_score_code(text)
    return isinstance(read, str) and read == text


def sent_number(value: Any) -> Optional[str]:
    """How the Prompt Builder writes the number `value` into the options
    string where the score code reads it as a text, else None. The page
    writes a number as JavaScript does (String(n)): in exponent notation for
    a number below 0.000001 or from 10^21 on, and one of one significant
    digit there has no point - 1e-7, 1e+21 -, which float() is not tried on
    and int() does not read."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return "Infinity"  # what JavaScript reads of a JSON number past the largest double
    if number == 0 or not math.isfinite(number) or 1e-6 <= abs(number) < 1e21:
        return None
    mantissa, exponent = repr(number).split("e")
    if "." in mantissa:
        return None
    return f"{mantissa}e{'+' if int(exponent) > 0 else '-'}{abs(int(exponent))}"


def check_options_json(entries: Any) -> None:
    """Refuse an options.json the Prompt Builder would draw or send other
    than it says, or the score code read other than it says. `generate` (and
    every command that renders) applies it to the file it writes, `register`
    to the file it uploads.

    The rule - JSON as the page reads it:

        options.json         object: option name -> option
        option name          no "," and no ":", and no blank and no quote at
                             its ends
        option               object that holds "default", and no NaN or
                             Infinity (JSON has neither)
        option.type          text, where given (absent or null: not given)
        option.label         text, where given (absent or null: not given)
        option.description   text, where given (absent or null: not given)
        type "enum"          values: a non-empty list of texts, none with ",",
                             each read as written
                             default: one of values
        type "bool"          default: true or false
        option "API_KEY"     default: a non-empty text of letters, digits, ".",
                             "_" and "-" (KEY_NAME_PATTERN)
        any other option     default: a text without "," read as written, a
                             number sent as a number, true or false

    A run of the Builder sends the options as one text,
    {name:value,name:value}, which the score code splits at each "," and each
    name from its value at the first ":" - so a name holds neither, and a text
    a run can send of the file (the default of an option, a value of an enum)
    no ",". The parser of the score code (_options_parser.py.j2) takes the
    blanks and then the quotes off the ends of a name and of a value, reads
    true and false in any case as true and false, and reads a value as a
    number where float() reads one that holds a point or int() one that does
    not (read_by_score_code). So a name has no blank and no quote at its
    ends, and a text the run sends is read as written: no blank and no quote
    at its ends, not true or false in any case, no number - "5", "TRUE", " a "
    and "'a'" are not. The Builder writes a number as JavaScript does, and the
    score code reads 1e-7 and 1e+21, which hold no point, as texts
    (sent_number); a number is one the Builder writes otherwise. The default
    of API_KEY, which a run does not send, is the name of the provider key.

    Nothing else is checked: not `range`, not `values` of an option that is
    no enum. The Prompt Builder leaves an empty option of type string out of
    a run, and the score code then uses its own default.

    Raises OptionRuleError with a sentence naming the first option that
    breaks the rule.
    """
    if not isinstance(entries, dict):
        raise OptionRuleError(f"options.json is {_shown(entries)}, not an object of options.")
    for name, option in entries.items():
        if "," in name or ":" in name:
            raise OptionRuleError(
                f"Option '{name}' has a comma or a colon in its name - the Builder sends the options as "
                "{name:value,name:value}, so a name holds neither.")
        if name.strip().strip(_PARSER_QUOTES) != name:
            raise OptionRuleError(
                f"Option '{name}' has a blank or a quote at an end of its name - the score code takes them "
                f"off and would read the option as {_shown(name.strip().strip(_PARSER_QUOTES))}.")
        if not isinstance(option, dict) or "default" not in option:
            raise OptionRuleError(f"Option '{name}' is {_shown(option)}, not an object that holds a default.")
        try:
            json.dumps(option, allow_nan=False, default=str)
        except ValueError:
            raise OptionRuleError(f"Option '{name}' holds NaN or Infinity, which JSON does not hold.") from None
        for field in ("type", "label", "description"):
            if option.get(field) is not None and not isinstance(option[field], str):
                raise OptionRuleError(
                    f"Option '{name}' has the {field} {_shown(option[field])}, which is not a text.")
        default = option["default"]
        if option.get("type") == "enum":
            values = option.get("values")
            if not (isinstance(values, list) and values and all(isinstance(value, str) for value in values)):
                raise OptionRuleError(
                    f"Option '{name}' is an enum option whose values are {_shown(values)} - an enum option "
                    "needs a non-empty list of texts as its values.")
            if any("," in value for value in values):
                raise OptionRuleError(
                    f"Option '{name}' has the values {_shown(values)} - the Builder sends the options as "
                    "{name:value,name:value}, so a value of an enum holds no comma.")
            if default not in values:
                raise OptionRuleError(
                    f"Option '{name}' has the default {_shown(default)}, which is not one of its values "
                    f"{_shown(values)}.")
            for value in values:
                if not _read_as_written(value):
                    raise OptionRuleError(
                        f"Option '{name}' has the value {_shown(value)} - the score code would read it as "
                        f"{_shown(read_by_score_code(value))}, not as that text.")
        if option.get("type") == "bool" and not isinstance(default, bool):
            raise OptionRuleError(
                f"Option '{name}' is a bool option with the default {_shown(default)} - the default of a bool "
                "option is true or false.")
        if name == "API_KEY" and not (isinstance(default, str) and default):
            raise OptionRuleError(
                f"Option 'API_KEY' has the default {_shown(default)} - its default is the name of the "
                "provider key, a non-empty text.")
        if name == "API_KEY" and key_name_refusal(default, "Option 'API_KEY' has the default"):
            raise OptionRuleError(key_name_refusal(default, "Option 'API_KEY' has the default"))
        if name == "API_KEY" or option.get("type") in ("enum", "bool"):
            continue
        if not isinstance(default, (str, int, float)):
            raise OptionRuleError(
                f"Option '{name}' has the default {_shown(default)} - the default of an option is a text, "
                "a number, true or false.")
        if isinstance(default, str) and "," in default:
            raise OptionRuleError(
                f"Option '{name}' has the default {_shown(default)} - the Builder sends the options as "
                "{name:value,name:value}, so a text default holds no comma.")
        if isinstance(default, str) and not _read_as_written(default):
            raise OptionRuleError(
                f"Option '{name}' has the default {_shown(default)} - the score code would read it as "
                f"{_shown(read_by_score_code(default))}, not as that text.")
        if sent_number(default) is not None:
            raise OptionRuleError(
                f"Option '{name}' has the default {_shown(default)} - the Builder sends it as "
                f"{sent_number(default)}, which the score code reads as a text, not as a number.")


def check_options_file(path: Path) -> None:
    """check_options_json for an options.json on disk."""
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GenerationError(f"{path} is not JSON: {exc}") from exc
    check_options_json(entries)


def _render_model_configuration(manifest: ModelManifest, core: CoreAssets) -> str:
    values: dict[str, Any] = {
        "name": manifest.model_id,
        "scoreCodeFile": effective_score_file(manifest),
        "description": described(manifest),
        "modeler": manifest.modeler,
        "tags": manifest.tags.as_list(),
        **core.boilerplate["constants"],
        **core.boilerplate["kind_constants"][manifest.kind],
        **core.boilerplate["prose"],
    }
    ordered = {key: values[key] for key in core.boilerplate["keyOrder"]}
    return json.dumps(ordered, indent=4, ensure_ascii=False)


def _hf_weight_steps(
    manifest: ModelManifest, hf: dict[str, Any], repo: str
) -> list[dict[str, str]]:
    """Build steps that put a self-hosted model's weights in place.

    With ``weights_source: mounted`` the weights are staged once on the shared
    ``llm-weights`` volume and read from ``/pybox/model/mount/<id>`` at run time,
    so nothing is downloaded during the build: the image stays small and one copy
    of the weights serves every container and replica. See the Administration
    Guide page "Serving Open-Weight Models".

    With the default ``baked`` the weights are downloaded into the image at build
    time. That path cannot authenticate to Hugging Face, so a gated repository
    has to use ``mounted``.
    """
    if manifest.runtime.weights_source == "mounted":
        return []
    if hf.get("gated"):
        raise GenerationError(
            f"{manifest.model_id}: '{repo}' is a gated Hugging Face repository, which "
            f"cannot be downloaded during the container build. Set "
            f"'runtime.weights_source: mounted' in definition.yaml and stage the "
            f"weights on the shared llm-weights volume instead - see the "
            f"Administration Guide page 'Serving Open-Weight Models'."
        )
    # hf.include: a pattern of the files to take, for a repository that holds
    # several variants of one model (an ONNX repository carries CPU, CUDA and
    # DirectML builds; all of them are tens of GB).
    include = f" --include '{hf['include']}'" if hf.get("include") else ""
    return [{
        "step": "download model",
        "command": f"hf download --quiet {repo}{include} --local-dir /pybox/model/{manifest.model_id}",
    }]


# The numpy of the SCR base image, kept as the requirement of an install that
# would otherwise be free to move it: SCR's own server imports the base image's
# pandas at start, and that pandas is built for that numpy. A pin of our own
# breaks the base images it was not made for - numpy==1.26.4 broke the base
# image of 2026-11 (pandas 3.1.1 for Python 3.11, built for numpy 2), and the
# container exited with "C extension: None not built" before it loaded the
# scorer. An install that needs another numpy now fails at publish time
# instead of in the running container.
KEEP_BASE_NUMPY = "\"numpy==$(python3 -c 'import numpy; print(numpy.__version__)')\""


# Every command is plain `pip3 install ...`, with no option in front of `install`. Publishing a decision
# that uses a model collects the commands of its requirements.json into Dockerfile-requirements.txt, and
# `pip3 -q install requests` made pip look for a package named `install` there (reported for a manifested
# prompt, 2026-11). The published models of mdb are containers of their own, where -q worked, but a
# requirements.json is read the same way wherever it ends up.
def _render_requirements(manifest: ModelManifest) -> str:
    profile = manifest.runtime.requirements_profile
    upgrade_step = {
        "step": "upgrade pip before pip install",
        "command": "pip3 install --upgrade pip setuptools wheel",
    }
    # SCR containers run on CPU; the default torch wheel bundles ~2GB of unused
    # CUDA libraries, which pushes the image build past the publish timeout.
    # --extra-index-url keeps PyPI as the primary index (so torch's transitive
    # deps still resolve there) while the CPU-only torch wheel (the +cpu local
    # version, which sorts higher) is preferred from the PyTorch index.
    torch_cpu_step = {
        "step": "install CPU-only PyTorch (SCR runs on CPU - the default wheel bundles ~2GB of unused CUDA libraries)",
        "command": "pip3 install --extra-index-url https://download.pytorch.org/whl/cpu torch",
    }
    if profile == "api-wrapper":
        # requests does not touch numpy, so the base image's numpy stays
        # without KEEP_BASE_NUMPY; the scorers do not use it.
        steps = [
            upgrade_step,
            {"step": "install common packages", "command": "pip3 install requests"},
        ]
    elif profile == "hf-transformers":
        hf = manifest.provider.params.get("hf", {})
        repo = hf.get("repo") or manifest.provider.model_version
        # hf download uses the huggingface_hub HTTP API (snapshot_download); git-lfs
        # is not involved, so no git-lfs install step is needed.
        steps = [
            upgrade_step,
            torch_cpu_step,
            {
                "step": "install huggingface CLI and other packages",
                "command": f"pip3 install 'huggingface-hub>=0.18.0' transformers accelerate {KEEP_BASE_NUMPY}",
            },
        ]
        steps.extend(_hf_weight_steps(manifest, hf, repo))
    elif profile == "hf-onnx":
        hf = manifest.provider.params.get("hf", {})
        repo = hf.get("repo") or manifest.provider.model_version
        # onnxruntime-genai does not use torch; hf download needs no git-lfs.
        # The hf_onnx score template feeds the prompt with Generator.append_tokens,
        # which onnxruntime-genai has from 0.6 on.
        steps = [
            upgrade_step,
            {
                "step": "install huggingface CLI and other packages",
                "command": f"pip3 install 'huggingface-hub>=0.18.0' 'onnxruntime-genai>=0.6' {KEEP_BASE_NUMPY}",
            },
        ]
        steps.extend(_hf_weight_steps(manifest, hf, repo))
    elif profile == "von":
        # Von (wfzyx/von): an open System One decision model on a ModernBERT
        # encoder. The von-sdk package declares Python 3.12 while the SCR image
        # ships 3.11; its code compiles and runs there (verified with the
        # accelerator's test set). Its dependencies are resolved normally, for
        # the image's Python, and only the package itself is installed with the
        # floor lifted - lifting it for everything lets pip pick a numpy that
        # needs 3.12 and build it from source. The checkpoint (encoder,
        # option-marker head, calibration) is downloaded into the image; the
        # scorer loads it from disk and never contacts the Hub at run time.
        hf = manifest.provider.params.get("hf", {})
        repo = hf.get("repo") or manifest.provider.model_version
        steps = [
            upgrade_step,
            torch_cpu_step,
            {
                "step": "install the Von runtime's dependencies, resolved for the image's Python",
                "command": "pip3 install 'transformers>=5.0.0' 'accelerate>=0.26.0' 'pydantic>=2.0.0' "
                           "'click>=8.1.0' 'httpx>=0.27.0' 'fastapi>=0.110.0' 'uvicorn>=0.28.0' "
                           "'huggingface-hub>=0.18.0'",
            },
            {
                "step": "install the Von runtime itself (declares Python 3.12; its code runs on the image's 3.11)",
                "command": "pip3 install --no-deps --ignore-requires-python 'von-sdk>=1.2.2'",
            },
        ]
        steps.extend(_hf_weight_steps(manifest, hf, repo))
    elif profile == "hf-sentence-transformers":
        hf = manifest.provider.params.get("hf", {})
        repo = hf.get("repo") or manifest.provider.model_version
        # sentence-transformers pulls in torch; install the CPU build explicitly.
        # hf download uses the huggingface_hub HTTP API, so no git-lfs is needed.
        steps = [
            upgrade_step,
            torch_cpu_step,
            {
                "step": "install huggingface CLI and other packages",
                # Floor matches the 5.x APIs the generated scorer calls (preprocess,
                # encode_query, encode_document).
                "command": f"pip3 install 'huggingface-hub>=0.18.0' 'sentence-transformers>=5.1' {KEEP_BASE_NUMPY}",
            },
        ]
        steps.extend(_hf_weight_steps(manifest, hf, repo))
    else:
        raise GenerationError(f"Unknown requirements profile '{profile}'.")
    return json.dumps(steps, indent=4, ensure_ascii=False)


def _fmt_price_per_m(per_token: float | None) -> str:
    if per_token is None:
        return "unknown"
    return f"${per_token * 1_000_000:g} per 1M tokens"


SCORING_CONTRACT = {
    "llm": "`userPrompt`, `systemPrompt`, `options` → `response`, `run_time`, `prompt_length`, `output_length`",
    "embedding": "`document`, `project`, `options` → `embedding`, `run_time`, `tokens`",
    "decision": "`state`, `questions`, `options` → `answers`, `answer`, `confidence`, `run_time`, "
                "`prompt_length`, `output_length`",
}
CALLED_FROM = {
    "llm": "the LLM Prompt Builder or SAS Intelligent Decisioning",
    "embedding": "the RAG Builder or SAS Intelligent Decisioning",
    "decision": "SAS Intelligent Decisioning (a branch node reads `answer` and `confidence`) or any "
                "program that posts a state and typed questions to the SCR endpoint",
}

AZURE_ROUTE_NOTE = (
    "`AZURE_OPENAI_API_VERSION` is optional: unset keeps what this definition bakes{baked}, a version "
    "selects the legacy `/openai/deployments/<name>/...` route that some resources or org policies still "
    "require, and an explicitly *empty* value forces the GA `/openai/v1/...` route. A v1-only resource answers "
    "the legacy route with a bare 401 and no body - that is the symptom to look for. `AZURE_OPENAI_ENDPOINT` "
    "overrides the whole URL."
)


def deployment_notes(manifest: ModelManifest) -> str:
    """What the SCR container needs from its environment - the part of the
    contract that is not visible in the options table. One paragraph per
    template family; the wording is what an operator reads in SAS Model
    Manager when a container misbehaves, so it names the variables and the
    symptom rather than the mechanism."""
    template = manifest.runtime.template
    params = manifest.provider.params
    lines: list[str] = []
    # auth.mode env: the key is read from this variable of the container
    # instead of arriving per call in the API_KEY option.
    env_var = key_env_var(manifest)
    from_env = (f"The key comes from the container environment variable `{env_var}` - set it from a "
                "Kubernetes Secret (`mdb deploy` renders the reference) and never into the image; this "
                "definition declares no `API_KEY` option, and one a caller passes anyway still wins")
    if template in AZURE_TEMPLATES:
        committed = params.get("resource", "") if params.get("commit_resource") else ""
        version = (params.get("api_version") or "").strip()
        if committed:
            lines.append(f"- `AZURE_OPENAI_RESOURCE` selects the Azure resource; this definition commits "
                         f"`{committed}` as the default, so the variable is optional.")
        else:
            lines.append("- `AZURE_OPENAI_RESOURCE` is **required**: the Azure resource the container calls "
                         "(any host flavor - `<res>.openai.azure.com`, `<res>.cognitiveservices.azure.com`, "
                         "`<res>.services.ai.azure.com` - or the bare resource name). This definition commits no "
                         "resource, so one image serves any Azure resource.")
        baked = f" (`{version}`, the legacy route)" if version else " (nothing: the GA route)"
        lines.append("- " + AZURE_ROUTE_NOTE.format(baked=baked))
        if template == AZURE_ENV_TEMPLATE:
            lines.append("- `AZURE_OPENAI_API_KEY` supplies the key (an `API_KEY` option, when present, still "
                         "wins) and `AZURE_OPENAI_DEPLOYMENT` the deployment, defaulting to "
                         f"`{manifest.provider.model_version}`. This definition declares no `API_KEY` option: "
                         "the container, not the caller, holds the key.")
        elif env_var:
            lines.append(f"- {from_env}.")
        else:
            lines.append("- The key arrives per call in the `API_KEY` option.")
    elif template in SELFHOSTED_TEMPLATES:
        base_env = params.get("base_url_env", "OPENAI_COMPAT_BASE_URL")
        token_env = params.get("token_env", "OPENAI_COMPAT_API_KEY")
        default = params.get("base_url", "")
        lines.append(f"- `{base_env}` is the server's base URL (default `{default}`); `mdb deploy` writes it into "
                     "the Deployment, so a changed value re-points the container without a rebuild. No caller can "
                     "redirect it. The weights stay on that server - this image ships only the API wrapper.")
        lines.append(f"- `{token_env}` is an optional bearer token, read from a Kubernetes Secret (`mdb deploy` "
                     "renders an optional reference); leave it out for an open server.")
    elif template == "bedrock_converse_sigv4":
        lines.append("- Credentials come from the standard AWS chain on the container (environment variables, IRSA, "
                     "an instance profile) - no key travels through the options string. `boto3` is in the image.")
        lines.append(f"- `AWS_BEDROCK_REGION` selects the region (default `{params.get('region', '')}`); an "
                     "`aws_bedrock_region` option overrides it per call.")
    elif "bedrock" in template:
        if env_var:
            lines.append(f"- {from_env}. It is a Bedrock API key (bearer token); no AWS SDK is needed in "
                         "the container.")
        else:
            lines.append("- The key arrives per call in the `API_KEY` option as a Bedrock API key (bearer token); "
                         "no AWS SDK is needed in the container.")
        lines.append(f"- `AWS_BEDROCK_REGION` selects the region (default `{params.get('region', '')}`); an "
                     "`aws_bedrock_region` option overrides it per call.")
    elif template in ("hf_transformers", "hf_onnx", "emb_sentence_transformers"):
        if manifest.runtime.weights_source == "mounted":
            lines.append(f"- The weights are read from the shared `llm-weights` volume at "
                         f"`/pybox/model/mount/{manifest.model_id}` - stage them there once; the image itself "
                         "carries no weights. Use the persistent-volume deployment YAML.")
        else:
            lines.append("- The weights are baked into the image at build time; the container needs no "
                         "provider connection and no key.")
        if template == "hf_transformers":
            lines.append("- `CUDA_VISIBLE_DEVICES` (set by a GPU node) switches inference to the GPU; "
                         "otherwise it runs on the CPU.")
    elif template == "dec_von":
        if manifest.runtime.weights_source == "mounted":
            lines.append(f"- The Von checkpoint is read from the shared `llm-weights` volume at "
                         f"`/pybox/model/mount/{manifest.model_id}` - stage it there once (the checkpoint is "
                         "3 GB, too large for the image build); the image carries only the runtime. Use the "
                         "persistent-volume deployment YAML. The container needs no provider connection and no key.")
        else:
            lines.append("- The Von checkpoint is baked into the image at build time; the container needs no "
                         "provider connection and no key, and never contacts the Hugging Face Hub at run time.")
        lines.append("- Inference runs on the CPU; `VON_DEVICE` selects another device (`cuda`, `openvino`) "
                     "where the node offers one.")
    elif template == "dec_systemone_api" and env_var:
        lines.append(f"- {from_env}. The container posts the state and the questions to the provider's "
                     "System One endpoint and needs network access to it.")
    elif template == "dec_systemone_api":
        lines.append("- The key arrives per call in the `API_KEY` option; the container posts the state and "
                     "the questions to the provider's System One endpoint and needs no environment "
                     "configuration beyond network access to it.")
    elif template == "dec_gemini":
        lines.append(f"- {from_env}." if env_var else "- The key arrives per call in the `API_KEY` option.")
        lines.append("- The container keeps the System One contract for its callers and translates it for "
                     "Google's Decisions API: the state is sent as the `input` text, the questions unchanged, "
                     "the key in the `x-goog-api-key` header. It needs network access to "
                     "`generativelanguage.googleapis.com`.")
    elif env_var:
        lines.append(f"- {from_env}. Beyond that the container needs network access to the provider.")
    else:
        lines.append("- The key arrives per call in the `API_KEY` option; the container needs no environment "
                     "configuration beyond network access to the provider.")
    return "\n".join(lines)


def _render_docs(manifest: ModelManifest, core: CoreAssets, options_json: str) -> dict[str, str]:
    env = core.jinja()
    entries = json.loads(options_json)
    table_lines = [
        "| Option | Default | Range | Description |",
        "| ------ | ------- | ----- | ----------- |",
    ]
    for name, meta in entries.items():
        default = "" if meta["default"] is None else str(meta["default"])
        table_lines.append(f"| `{name}` | {default} | {meta['range']} | {meta['description']} |")
    pricing = manifest.metadata.pricing
    if pricing.cost_type == "Tokens":
        pricing_line = (
            f"Input: {_fmt_price_per_m(pricing.input_token_price)} - "
            f"Output: {_fmt_price_per_m(pricing.output_token_price)}"
        )
    else:
        pricing_line = f"Cost per second: {pricing.second_cost if pricing.second_cost is not None else 'unknown'}"
    context = {
        "model_id": manifest.model_id,
        "display_name": manifest.display_name,
        "description": described(manifest),
        "provider_display": manifest.tags.provider_tag,
        "model_version": manifest.provider.model_version,
        "deployment_type": manifest.metadata.deployment_type,
        "license": manifest.tags.license_class,
        "context_length": manifest.metadata.context_length or "unknown",
        "knowledge_cutoff": manifest.metadata.knowledge_cutoff or "unknown",
        "release_date": manifest.metadata.release_date or "unknown",
        "options_table": "\n".join(table_lines),
        "pricing_line": pricing_line,
        "catalog_provenance": manifest.generation.catalog_provenance,
        "scoring_contract": SCORING_CONTRACT[manifest.kind],
        "called_from": CALLED_FROM[manifest.kind],
        "deployment_notes": deployment_notes(manifest),
        # Measured results, when the manifest carries them (decision models shipped
        # with benchmark figures); absent, the card has no Evaluation section.
        "evaluation": (manifest.metadata.evaluation or "").strip(),
    }
    return {
        "README.md": env.get_template("files/README.md.j2").render(**context),
        "Model-Card.md": env.get_template("files/Model-Card.md.j2").render(**context),
    }


def render_assets(manifest: ModelManifest, core: CoreAssets) -> dict[str, bytes]:
    """Render every generated asset for a definition. Returns filename -> bytes (LF)."""
    options_json = _render_options_json(manifest, core)
    input_var, output_var = core.var_files[manifest.kind]
    text_assets: dict[str, str] = {
        effective_score_file(manifest): _render_score(manifest, core),
        "inputVar.json": input_var,
        "outputVar.json": output_var,
        "modelConfiguration.json": _render_model_configuration(manifest, core),
        "options.json": options_json,
        "requirements.json": _render_requirements(manifest),
        **_render_docs(manifest, core, options_json),
    }
    for name in manifest.generation.overrides:
        text_assets.pop(name, None)
    return {
        name: content.replace("\r\n", "\n").encode("utf-8")
        for name, content in text_assets.items()
    }
