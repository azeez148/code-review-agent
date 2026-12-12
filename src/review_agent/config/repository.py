"""The ``.ai-review.yml`` file: schema, safe parsing and defaults.

Responsibility:
    Turn the file's bytes into valid settings, whatever the bytes are.

Owns:
    ``RepositoryConfig``, its limits, and the explanations of what is wrong with a file.

Does not own:
    Showing those explanations to anyone, or applying the settings.

Boundaries:
    Never raises because of the file's content: an invalid file yields the defaults and
    a problem to report (D25). It holds preferences only; secrets and anything that could
    weaken security do not belong in it (ADR-0016).
"""

from collections.abc import Hashable
from dataclasses import dataclass
from typing import Annotated, Any, Final, Literal

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    ValidationError,
)

CONFIG_PATH: Final = ".ai-review.yml"
MAX_CONFIG_BYTES: Final = 16 * 1024
MAX_IGNORE_PATTERNS: Final = 100
_MAX_PROBLEM_LENGTH: Final = 200


def _check_pattern(pattern: str) -> str:
    if pattern.startswith("!"):
        msg = "patterns starting with ! are not supported"
        raise ValueError(msg)
    if not pattern.isprintable():
        msg = "must contain only printable characters"
        raise ValueError(msg)
    return pattern


def _check_version(version: object) -> object:
    if type(version) is not int:  # Python, and so Literal, thinks True == 1 == 1.0
        msg = "must be the number 1"
        raise ValueError(msg)
    return version


IgnorePattern = Annotated[
    str,
    StringConstraints(strict=True, min_length=1, max_length=200),
    AfterValidator(_check_pattern),
]


class RepositoryConfig(BaseModel):
    """What a repository may choose. Unknown settings are errors, so typos are noticed.

    ``ignore`` takes the patterns described in ``scope.files.is_ignored``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    version: Annotated[Literal[1], BeforeValidator(_check_version)]
    enabled: StrictBool = True
    ignore: tuple[IgnorePattern, ...] = Field(default=(), max_length=MAX_IGNORE_PATTERNS)


DEFAULT_CONFIG: Final = RepositoryConfig(version=1)


@dataclass(frozen=True, slots=True)
class LoadedConfig:
    """The settings to use, and where they came from.

    ``problem`` says what is wrong with an ``invalid`` file. It can contain names from
    the file, so escape it before showing it as Markdown.
    """

    config: RepositoryConfig
    source: Literal["defaults", "file", "invalid"]
    problem: str | None = None


class _SafeLoader(yaml.SafeLoader):
    """PyYAML's safe loader, also refusing what we never need and could hurt us.

    Aliases let a tiny file expand without limit. Repeated keys are legal YAML where the
    last one silently wins, which hides mistakes.
    """

    def compose_node(self, parent: yaml.Node | None, index: int) -> yaml.Node | None:
        if self.check_event(yaml.AliasEvent):
            msg = "aliases (*name) are not allowed"
            mark = self.peek_event().start_mark  # type: ignore[no-untyped-call]
            raise yaml.composer.ComposerError(None, None, msg, mark)
        return super().compose_node(parent, index)

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Hashable, Any]:
        keys = [key.value for key, _value in node.value if isinstance(key, yaml.ScalarNode)]
        if len(keys) != len(set(keys)):
            msg = "a setting appears twice"
            raise yaml.constructor.ConstructorError(None, None, msg, node.start_mark)
        return super().construct_mapping(node, deep)


def load_config(content: bytes | None) -> LoadedConfig:
    """Return the settings in ``content``; ``None`` means the repository has no file."""
    if content is None:
        return LoadedConfig(DEFAULT_CONFIG, "defaults")
    if len(content) > MAX_CONFIG_BYTES:
        return too_large()
    try:
        data = yaml.load(content.decode("utf-8-sig"), Loader=_SafeLoader)  # noqa: S506
    except UnicodeDecodeError:
        return _invalid("the file is not UTF-8 text")
    except yaml.MarkedYAMLError as exc:
        line = f" (line {exc.problem_mark.line + 1})" if exc.problem_mark else ""
        return _invalid(f"not valid YAML{line}: {exc.problem}")
    except Exception:  # PyYAML also leaks KeyError, IndexError, RecursionError and others
        return _invalid("not valid YAML")
    if data is None:  # empty, or only comments
        return LoadedConfig(DEFAULT_CONFIG, "defaults")
    if not isinstance(data, dict):
        return _invalid("the file must contain settings, like 'version: 1'")
    try:
        return LoadedConfig(RepositoryConfig.model_validate(data), "file")
    except ValidationError as exc:
        error = exc.errors(include_url=False, include_input=False)[0]
        where = ".".join(str(part) for part in error["loc"])
        return _invalid(f"{where}: {error['msg']}")


def too_large() -> LoadedConfig:
    """Return the result for a file above ``MAX_CONFIG_BYTES``."""
    return _invalid(f"the file is larger than {MAX_CONFIG_BYTES // 1024} KB")


def _invalid(problem: str) -> LoadedConfig:
    return LoadedConfig(DEFAULT_CONFIG, "invalid", problem[:_MAX_PROBLEM_LENGTH])
