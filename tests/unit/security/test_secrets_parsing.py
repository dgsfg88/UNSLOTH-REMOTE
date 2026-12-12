"""Secret-file grammar tests (task P2-1b, requirement 1/2).

The grammar is deliberately smaller than a shell's: ``KEY=VALUE``, blank lines,
whole-line ``#`` comments and optional quotes. Everything else fails closed with a
typed error that names the key and the line, never the value.

Every fixture value is synthetic (see ``secret_support``); no real credential exists in
this file, and the ACL control is disabled here because these tests are about parsing.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from secret_support import (
    GATEWAY,
    GATEWAY_PREVIOUS,
    GATEWAY_TOKEN,
    STUDIO,
    STUDIO_KEY,
    TELEGRAM,
    TELEGRAM_TOKEN,
    standard_body,
    write_secret_file,
)

from unsloth_remote.config import CONFIG_INVALID, ConfigError
from unsloth_remote.security import (
    MAX_SECRET_FILE_BYTES,
    MAX_SECRET_VALUE_CHARS,
    SecretFileProvider,
    parse_secret_text,
)

pytestmark = pytest.mark.unit


def parse(text: str) -> dict[str, str]:
    """Parse text through the public grammar function."""
    return parse_secret_text(text)


def provider(tmp_path: Path, text: str) -> SecretFileProvider:
    """Build a provider with the ACL control disabled (parsing-only test)."""
    return SecretFileProvider(write_secret_file(tmp_path, text), require_owner_only_acl=False)


# --------------------------------------------------------------------------- #
# Accepted grammar
# --------------------------------------------------------------------------- #


def test_standard_file_parses_all_three_secrets() -> None:
    values = parse(standard_body())

    assert values == {
        STUDIO: STUDIO_KEY,
        GATEWAY: GATEWAY_TOKEN,
        TELEGRAM: TELEGRAM_TOKEN,
    }


def test_blank_lines_and_comments_are_ignored() -> None:
    text = (
        "# leading comment\n"
        "\n"
        "   \t\n"
        f"{STUDIO}={STUDIO_KEY}\n"
        "   # indented comment\n"
        "\n"
        f"{GATEWAY}={GATEWAY_TOKEN}\n"
    )

    assert parse(text) == {STUDIO: STUDIO_KEY, GATEWAY: GATEWAY_TOKEN}


def test_crlf_and_missing_trailing_newline_are_accepted() -> None:
    text = f"{STUDIO}={STUDIO_KEY}\r\n{GATEWAY}={GATEWAY_TOKEN}"

    assert parse(text) == {STUDIO: STUDIO_KEY, GATEWAY: GATEWAY_TOKEN}


def test_utf8_bom_is_stripped(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, standard_body())
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())

    loaded = SecretFileProvider(path, require_owner_only_acl=False)

    assert loaded.names == (STUDIO, GATEWAY, TELEGRAM)


@pytest.mark.parametrize("quote", ['"', "'"])
def test_quoted_values_are_unwrapped_literally(quote: str) -> None:
    text = f"{STUDIO}={quote}{STUDIO_KEY}{quote}\n"

    assert parse(text) == {STUDIO: STUDIO_KEY}


def test_quoted_value_may_contain_spaces_and_hash() -> None:
    text = f'{STUDIO}="  pass phrase with # and spaces  "\n'

    assert parse(text) == {STUDIO: "  pass phrase with # and spaces  "}


def test_value_may_contain_equals_signs() -> None:
    value = "abc=def=="
    assert parse(f"{STUDIO}={value}\n") == {STUDIO: value}


def test_spaces_around_the_assignment_are_tolerated() -> None:
    assert parse(f"  {STUDIO} = {STUDIO_KEY}  \n") == {STUDIO: STUDIO_KEY}


def test_no_shell_expansion_is_performed() -> None:
    text = f"{STUDIO}=$HOME/${{USER}}\n{GATEWAY}=`whoami`\n"

    assert parse(text) == {STUDIO: "$HOME/${USER}", GATEWAY: "`whoami`"}


def test_no_escape_processing_inside_quotes() -> None:
    text = f'{STUDIO}="a\\nb"\n'

    assert parse(text) == {STUDIO: "a\\nb"}


def test_blank_value_means_unset(tmp_path: Path) -> None:
    loaded = provider(tmp_path, f"{STUDIO}=\n{GATEWAY}=   \n")

    assert loaded.get(STUDIO) is None
    assert loaded.get(GATEWAY) is None
    assert loaded.names == ()
    assert loaded.defined == 0


def test_previous_gateway_token_is_optional_and_supported(tmp_path: Path) -> None:
    text = f"{GATEWAY}={GATEWAY_TOKEN}\n{GATEWAY_PREVIOUS}=urg_{'d' * 43}\n"
    loaded = provider(tmp_path, text)

    assert loaded.get(GATEWAY_PREVIOUS) is not None
    assert loaded.get(GATEWAY_PREVIOUS).get_secret_value() == "urg_" + "d" * 43


# --------------------------------------------------------------------------- #
# Rejected grammar — typed error, key + line only, never the value
# --------------------------------------------------------------------------- #


def assert_invalid(error: ConfigError, *, field: str, line: int) -> None:
    """Assert the typed error shape and that no fixture value leaked into it."""
    assert error.code == CONFIG_INVALID
    assert error.field == field
    assert f"line {line}" in error.message
    for value in (STUDIO_KEY, GATEWAY_TOKEN, TELEGRAM_TOKEN):
        assert value not in str(error)
        assert value not in repr(error)
        assert value not in error.user_message


def test_unknown_key_is_rejected() -> None:
    with pytest.raises(ConfigError) as excinfo:
        parse(f"{STUDIO}={STUDIO_KEY}\nUNSLOTH_REMOTE_GATEWAY_TOKN={GATEWAY_TOKEN}\n")

    assert_invalid(excinfo.value, field="UNSLOTH_REMOTE_GATEWAY_TOKN", line=2)


def test_lower_case_key_is_rejected_as_unknown() -> None:
    with pytest.raises(ConfigError) as excinfo:
        parse(f"unsloth_remote_studio_api_key={STUDIO_KEY}\n")

    assert_invalid(excinfo.value, field="unsloth_remote_studio_api_key", line=1)


def test_export_prefix_is_rejected() -> None:
    with pytest.raises(ConfigError) as excinfo:
        parse(f"export {STUDIO}={STUDIO_KEY}\n")

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "security.secret_file"
    assert STUDIO_KEY not in str(excinfo.value)


def test_duplicate_key_is_rejected() -> None:
    with pytest.raises(ConfigError) as excinfo:
        parse(f"{STUDIO}={STUDIO_KEY}\n{STUDIO}={STUDIO_KEY}\n")

    assert_invalid(excinfo.value, field=STUDIO, line=2)


def test_line_without_assignment_is_rejected() -> None:
    with pytest.raises(ConfigError) as excinfo:
        parse(f"{STUDIO}={STUDIO_KEY}\njust-a-note\n")

    assert_invalid(excinfo.value, field="security.secret_file", line=2)


def test_bare_equals_is_rejected() -> None:
    with pytest.raises(ConfigError) as excinfo:
        parse("=value\n")

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "security.secret_file"


def test_inline_comment_is_rejected_instead_of_silently_absorbed() -> None:
    with pytest.raises(ConfigError) as excinfo:
        parse(f"{STUDIO}={STUDIO_KEY} # production key\n")

    assert_invalid(excinfo.value, field=STUDIO, line=1)


def test_unquoted_whitespace_is_rejected() -> None:
    with pytest.raises(ConfigError) as excinfo:
        parse(f"{STUDIO}={STUDIO_KEY} extra\n")

    assert_invalid(excinfo.value, field=STUDIO, line=1)


def test_unterminated_quote_is_rejected() -> None:
    with pytest.raises(ConfigError) as excinfo:
        parse(f'{STUDIO}="{STUDIO_KEY}\n')

    assert_invalid(excinfo.value, field=STUDIO, line=1)


def test_nul_byte_is_rejected() -> None:
    with pytest.raises(ConfigError) as excinfo:
        parse(f"{STUDIO}={STUDIO_KEY}\x00\n")

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "security.secret_file"


def test_control_character_in_quoted_value_is_rejected() -> None:
    with pytest.raises(ConfigError) as excinfo:
        parse(f'{STUDIO}="a\tb"\n')

    assert_invalid(excinfo.value, field=STUDIO, line=1)


def test_over_long_value_is_rejected() -> None:
    with pytest.raises(ConfigError) as excinfo:
        parse(f"{STUDIO}={'x' * (MAX_SECRET_VALUE_CHARS + 1)}\n")

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == STUDIO
    assert "x" * 32 not in str(excinfo.value)


# --------------------------------------------------------------------------- #
# File-level failures
# --------------------------------------------------------------------------- #


def test_non_utf8_file_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "secrets" / "secrets.env"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xfe\xfa invalid utf-8")

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path, require_owner_only_acl=False)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "security.secret_file"
    assert "UTF-8" in excinfo.value.message


def test_oversized_file_is_rejected(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, "#" + "x" * (MAX_SECRET_FILE_BYTES + 16))

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path, require_owner_only_acl=False)

    assert excinfo.value.code == CONFIG_INVALID
    assert str(MAX_SECRET_FILE_BYTES) in excinfo.value.message


def test_unreadable_file_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_secret_file(tmp_path, standard_body())

    def deny(_path: object, _flags: int) -> int:
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr("unsloth_remote.security.secrets.os.open", deny)

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path, require_owner_only_acl=False)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "security.secret_file"
    assert STUDIO_KEY not in str(excinfo.value)


def test_directory_instead_of_file_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "secrets" / "secrets.env"
    path.mkdir(parents=True)

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path, require_owner_only_acl=False)

    assert excinfo.value.code == CONFIG_INVALID
    assert "regular file" in excinfo.value.message
