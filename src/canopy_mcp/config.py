"""Settings for canopy_mcp, read from ``CANOPY_*`` environment variables.

Every variable, its default and its meaning is in the table of the package
README (*Switches*); the comments below say only what the code needs. The names
stay flat (``CANOPY_BASE_URL``, not the ``CANOPY_<MODULE>__`` nesting the backend
modules use), and no ``.env`` file is read: the server is always launched with
an explicit environment. Two rules hold for every variable:

- An empty value counts as unset, except for ``CANOPY_BASE_URL``,
  ``CANOPY_DRAFTS_DIR`` and ``CANOPY_PV_MODE``, which must say something.
- A secret named by a ``*_FILE`` variable comes only from that file: one that
  cannot supply it raises :class:`~canopy_mcp.access.CredentialFileError`
  instead of falling back, and the PUT or e-log relay switched on without its
  secrets raises :class:`RelayConfigError`. Either way nothing is served.
"""

import re
import json
from typing import Any, Literal
from pathlib import Path
from functools import lru_cache

from pydantic import (
    Field,
    PrivateAttr,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from canopy_mcp.access import read_secret_file

#: The address ``python -m canopy_mcp --http`` binds when not told otherwise.
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
#: Where a server that was not told its own address is reachable.
DEFAULT_SELF_URL = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"

#: Default bound, in seconds, of one relayed PV write.
DEFAULT_PUT_RELAY_TIMEOUT_S = 27.0

#: One ``CANOPY_HOST_STYLESHEETS`` entry: a relative ``.css`` path whose
#: segments are plain names that do not start with a dot.
HOST_STYLESHEET_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]*(/[A-Za-z0-9_-][A-Za-z0-9._-]*)*\.css$")
#: ``CANOPY_URL_PREFIX``: an absolute path of plain segments, without a trailing slash.
URL_PREFIX_RE = re.compile(r"^(/[A-Za-z0-9._~-]+)+$")
#: One ``CANOPY_PROXY_MARK_HEADERS`` entry: an HTTP header name.
HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")

#: The ``id`` of one ``CANOPY_HOST_SECTIONS_FILE`` entry.
HOST_SECTION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
#: How many sections the file may list, and how long a section's label may be.
HOST_SECTIONS_MAX = 8
HOST_SECTION_LABEL_MAX = 40
#: What an entry's optional ``annotates`` may name: the viewer's Drafts section.
HOST_SECTION_ANNOTATES = frozenset({"drafts"})

# Variables that keep failing on an empty value instead of falling back to the default.
_EMPTY_IS_AN_ERROR = frozenset({"base_url", "drafts_dir", "pv_mode"})


class RelayConfigError(RuntimeError):
    """The PUT relay is switched on without the secrets it must run behind."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CANOPY_", extra="ignore")

    # Where the canopy backend (canopy.main:app) is reachable.
    base_url: str = "http://127.0.0.1:8000"
    # Read-scope key sent as X-API-Key; empty means no header is sent.
    api_key: str = ""
    # File holding that key. When set it is the only source: CANOPY_API_KEY is ignored.
    api_key_file: Path | None = None
    # File holding the credential every request but GET /health must carry
    # as X-Canopy-Access; unset means no credential is asked for.
    access_token_file: Path | None = None
    # Address the server is reachable at, for its own screenshot browser and, without
    # a url_prefix, for the URLs the tools return; the launcher fills it in from the
    # port it serves when it is unset.
    self_url: str | None = None
    # Absolute base URL the tools' screen URLs name when it differs from self_url
    # (a server reached under another name than its own); unset means self_url.
    # The hosts of self_url and public_url are the only non-loopback Host values the
    # server answers (canopy_mcp.app.HostGuard), and their origins the only
    # non-loopback origins the API's WebSocket relays accept.
    public_url: str | None = None
    # Path prefix an embedding host serves this server under (``/panel/canopy``);
    # when set, the URLs the tools return are that prefix plus the server path.
    url_prefix: str | None = None
    # Further request headers (whitespace-separated names) that mark a request
    # as having come through the embedding host's proxy, besides X-Forwarded-Prefix.
    proxy_mark_headers: str = ""
    # Directory holding the draft screens this server writes and serves.
    drafts_dir: Path = Path("drafts")
    # Directory the stores keep their screen listings in between runs, one small file
    # per store; unset means ``<drafts_dir>/.cache``. Read it from ``listing_cache_dir``.
    cache_dir: Path | None = None
    # Seconds a listing of the screens is answered again without looking at the disk;
    # 0 looks on every request. A write through this server always shows at once.
    manifest_max_age_s: float = Field(default=1.0, ge=0)
    # Built canopy-screen-runtime viewer (holds index.html and ir-map.json).
    viewer_dist: Path | None = None
    # PV source the served viewer uses: live hare, or the mock service.
    pv_mode: Literal["hare", "mock"] = "hare"
    # Built react-trace (holds index.html); unset means no Trace tab.
    trace_dist: Path | None = None
    # Query the Trace tab opens with when the URL carries none (pv=...&range=...).
    trace_default_query: str = ""
    # Query the correlation page opens with when the URL carries none (x=...&y=...).
    correlation_default_query: str = ""
    # Query the waveform page opens with when the URL carries none (pv=...).
    waveform_default_query: str = ""
    # Build-time channel catalog (a JSON string[]) served on /channels for
    # Trace's PV autocomplete; unset or missing means no catalog (404).
    channels_file: Path | None = None
    # Read-only screen library served beside the drafts: its screens are
    # ``library/<id>`` to the tools and ``/embed/library/<id>`` to the viewer,
    # and only its ``screens/`` subtree is served. Unset means no library.
    library_dir: Path | None = None
    # Whether the authoring tools (server.AUTHORING_TOOLS) are offered; off
    # leaves the tools that only read.
    authoring: bool = True
    # Seconds the WebSocket relays keep retrying an upstream that refuses the
    # connection before they close the browser socket; 0 means one attempt.
    relay_connect_retry_s: float = Field(default=0.0, ge=0)
    # Staged spec directory (``ir/screen-ir-<version>.schema.json``,
    # ``widgets/<ir id>.props.schema.json``, ``SPEC-SOURCE``) the check pass
    # validates against; unset means ``<parent of viewer_dist>/spec``.
    spec_dir: Path | None = None
    # Whether the screenshot Chromium launches with its own sandbox on
    # (``chromium_sandbox=True``); off by default, since the sandbox needs
    # privileges a container usually lacks.
    browser_sandbox: bool = False
    # Whether ``/elog/v1/`` is relayed to the backend; on only when the backend
    # mounts the e-log module. Off, the server answers the e-log as disabled.
    elog_relay: bool = False
    # File holding the e-log write key the relay sends upstream on its POSTs.
    # Required with the e-log relay on; there is no environment form of this key.
    elog_write_api_key_file: Path | None = None
    # Whether ``PUT /hare/v1/pvs/{pv}`` is relayed to the backend (the one
    # write route); off leaves it a 405 like every other mutating path.
    put_relay: bool = False
    # File holding the write-scope key the relay sends upstream as X-API-Key.
    # Required with the relay on; there is no environment form of this key.
    write_api_key_file: Path | None = None
    # Seconds one relayed write may take upstream before the server answers 504.
    put_relay_timeout_s: float = Field(default=DEFAULT_PUT_RELAY_TIMEOUT_S, gt=0)
    # Whether the viewer asks for a confirmation before each write (config.json
    # ``confirmWrites``); off by default.
    confirm_writes: bool = False
    # The embedding host's stylesheets, as whitespace-separated relative
    # ``.css`` paths the served pages link under the proxy prefix; empty means
    # none. Read the split form from ``host_stylesheet_paths``.
    host_stylesheets: str = ""
    # Library screen id the viewer opens on (config.json ``home``); unset means
    # the viewer's own default. A relative path inside the library only.
    home_screen: str | None = None
    # The page about one PV, opened from a PV's menu in the viewer (config.json
    # ``pvDetails``): an http(s) or viewer-relative URL with ``{pv}`` for the name.
    pv_details_url: str | None = None
    # The deployment's color scheme file, the one canopy.core.color_scheme serves;
    # set, ``convert_legacy`` overwrites only with conversions made against it.
    theme_file: Path | None = None
    # JSON file listing the sections the embedding host adds to the viewer's
    # sidebar (config.json ``hostSections``), each ``{id, label, url}``; the
    # host serves each ``url``. Read once, here; read it from ``host_sections``.
    host_sections_file: Path | None = None

    # --- the shared screen library: saved views, collections, workspace, push ---

    # Directory holding the saved-view ``*.json`` files; unset means
    # ``<drafts_dir>/views``.
    views_dir: Path | None = None
    # Directory holding the personal collection ``<id>.json`` files and the
    # per-user ``.state.json``; unset means ``<drafts_dir>/collections``.
    collections_dir: Path | None = None
    # Read-only directory of facility collection ``<id>.json`` files shipped
    # with the deployment; unset means no facility collections.
    facility_collections_dir: Path | None = None
    # Whether the workspace hub is served (the /workspace routes, config.json
    # ``workspace`` and the workspace tools); off by default. The hub lives in this
    # process's memory, so it is for one server process serving one operator.
    workspace: bool = False
    # Directory ``request_push`` writes its bundles into, one directory per
    # request, for an administrator to review. Unset means the tool answers
    # ``push_unavailable``.
    push_dir: Path | None = None
    # Directory the agent tools keep their screen-record captures in, one
    # ``<id>/`` directory each, the newest 200 and at most 256 MiB counted over
    # the whole directory. Unset means captures are held in memory, the newest 20.
    captures_dir: Path | None = None
    # Names (whitespace-separated, compared case-folded) a library path may not
    # use besides the built-in rules, such as the files a deployment's own build
    # leaves out; empty means none. Read the set from ``library_ignored_name_set``.
    library_ignored_names: str = ""

    _write_api_key: str = PrivateAttr(default="")
    _elog_write_api_key: str = PrivateAttr(default="")
    _host_sections: tuple[dict[str, str], ...] = PrivateAttr(default=())

    @field_validator("*", mode="before")
    @classmethod
    def _empty_counts_as_unset(cls, value: object, info: ValidationInfo) -> object:
        # A manifest that renders a variable empty gets the default, not an error.
        if value == "" and info.field_name is not None and info.field_name not in _EMPTY_IS_AN_ERROR:
            return cls.model_fields[info.field_name].default
        return value

    @field_validator("host_stylesheets")
    @classmethod
    def _refuse_a_host_stylesheet_outside_the_grammar(cls, value: str) -> str:
        # Each entry becomes an href under the proxy prefix, so one that could
        # leave the prefix or the attribute stops the server here.
        for entry in value.split():
            if HOST_STYLESHEET_RE.fullmatch(entry) is None:
                raise ValueError(
                    f"CANOPY_HOST_STYLESHEETS entry {entry!r} is not a relative .css path "
                    f"(each entry must match {HOST_STYLESHEET_RE.pattern})"
                )
        return value

    @field_validator("url_prefix")
    @classmethod
    def _refuse_a_url_prefix_outside_the_grammar(cls, value: str | None) -> str | None:
        if value is not None and URL_PREFIX_RE.fullmatch(value) is None:
            raise ValueError(
                f"CANOPY_URL_PREFIX {value!r} is not an absolute path of plain segments without a trailing slash"
            )
        return value

    @field_validator("proxy_mark_headers")
    @classmethod
    def _refuse_a_proxy_mark_that_is_not_a_header_name(cls, value: str) -> str:
        for entry in value.split():
            if HEADER_NAME_RE.fullmatch(entry) is None:
                raise ValueError(f"CANOPY_PROXY_MARK_HEADERS entry {entry!r} is not an HTTP header name")
        return value

    @field_validator("home_screen")
    @classmethod
    def _refuse_a_home_screen_outside_the_library(cls, value: str | None) -> str | None:
        # The id is resolved under the library by the viewer, so one that could
        # leave it (or name nothing) stops the server here.
        if value is None:
            return value
        segments = value.split("/")
        if "\\" in value or any(segment in ("", ".", "..") for segment in segments):
            raise ValueError(
                f"CANOPY_HOME_SCREEN {value!r} is not a library screen id "
                "(a relative path without a leading slash or a '.', '..' or empty segment)"
            )
        return value

    @field_validator("pv_details_url")
    @classmethod
    def _refuse_a_pv_page_the_viewer_would_not_open(cls, value: str | None) -> str | None:
        # The viewer opens http(s) pages only and fills the PV name in for
        # ``{pv}``; a URL it would drop stops the server here instead.
        if value is None:
            return value
        scheme = value.split(":", 1)[0].lower() if ":" in value.split("/", 1)[0] else ""
        if "{pv}" not in value or scheme not in ("", "http", "https"):
            raise ValueError(f"CANOPY_PV_DETAILS_URL {value!r} is not an http(s) or relative URL holding '{{pv}}'")
        return value

    @model_validator(mode="after")
    def _read_the_key_file(self) -> "Settings":
        # Resolved here so every reader of ``api_key`` (the client factory,
        # the relays, the tools) sees the file's key without knowing about it.
        if self.api_key_file is not None:
            self.api_key = read_secret_file("CANOPY_API_KEY_FILE", self.api_key_file)
        return self

    @model_validator(mode="after")
    def _read_the_write_key_file(self) -> "Settings":
        # A write key file that is named must supply the key, relay on or off.
        if self.write_api_key_file is not None:
            self._write_api_key = read_secret_file("CANOPY_WRITE_API_KEY_FILE", self.write_api_key_file)
        return self

    @model_validator(mode="after")
    def _read_the_elog_write_key_file(self) -> "Settings":
        # Like the PV write key: a file that is named must supply the key, relay on or off.
        if self.elog_write_api_key_file is not None:
            self._elog_write_api_key = read_secret_file("CANOPY_ELOG_WRITE_API_KEY_FILE", self.elog_write_api_key_file)
        return self

    @model_validator(mode="after")
    def _read_the_host_sections_file(self) -> "Settings":
        # A file that is named must supply the sections: one that is missing or
        # malformed stops the server here instead of serving a sidebar without them.
        if self.host_sections_file is not None:
            self._host_sections = read_host_sections(self.host_sections_file)
        return self

    @model_validator(mode="after")
    def _refuse_a_relay_without_its_secrets(self) -> "Settings":
        if self.put_relay:
            if self.write_api_key_file is None:
                raise RelayConfigError("CANOPY_PUT_RELAY is on but CANOPY_WRITE_API_KEY_FILE is not set")
            if self.access_token_file is None:
                raise RelayConfigError("CANOPY_PUT_RELAY is on but CANOPY_ACCESS_TOKEN_FILE is not set")
        if self.elog_relay:
            if self.elog_write_api_key_file is None:
                raise RelayConfigError("CANOPY_ELOG_RELAY is on but CANOPY_ELOG_WRITE_API_KEY_FILE is not set")
            if self.access_token_file is None:
                raise RelayConfigError("CANOPY_ELOG_RELAY is on but CANOPY_ACCESS_TOKEN_FILE is not set")
        return self

    @property
    def staged_spec_dir(self) -> Path | None:
        """The spec staging directory: ``spec_dir``, else ``spec/`` beside the viewer dist, else ``None``."""
        if self.spec_dir is not None:
            return Path(self.spec_dir)
        if self.viewer_dist is not None:
            return Path(self.viewer_dist).parent / "spec"
        return None

    @property
    def listing_cache_dir(self) -> Path:
        """Where the screen listings are kept between runs: ``cache_dir``, else ``<drafts_dir>/.cache``."""
        if self.cache_dir is not None:
            return Path(self.cache_dir)
        return Path(self.drafts_dir) / ".cache"

    @property
    def personal_collections_dir(self) -> Path:
        """The personal collections directory: ``collections_dir``, else ``<drafts_dir>/collections``."""
        if self.collections_dir is not None:
            return Path(self.collections_dir)
        return Path(self.drafts_dir) / "collections"

    @property
    def host_stylesheet_paths(self) -> list[str]:
        """The validated ``host_stylesheets`` entries in order; empty when the setting is."""
        return self.host_stylesheets.split()

    @property
    def proxy_mark_header_names(self) -> tuple[str, ...]:
        """``X-Forwarded-Prefix`` and the ``proxy_mark_headers`` entries, lower-cased."""
        return ("x-forwarded-prefix", *(name.lower() for name in self.proxy_mark_headers.split()))

    @property
    def host_sections(self) -> tuple[dict[str, str], ...]:
        """The sections of ``host_sections_file`` in file order, each ``{id, label, url}``; empty when unset."""
        return self._host_sections

    @property
    def library_ignored_name_set(self) -> frozenset[str]:
        """The ``library_ignored_names`` entries, case-folded; empty when the setting is."""
        return parse_name_list(self.library_ignored_names)

    @property
    def screen_base_url(self) -> str:
        """The absolute base of the tools' screen URLs without a prefix: ``public_url``, ``self_url``, the default."""
        return (self.public_url or self.self_url or DEFAULT_SELF_URL).rstrip("/")

    @property
    def write_api_key(self) -> str:
        """The key the PUT relay sends upstream; empty when no write-key file is configured."""
        return self._write_api_key

    @property
    def elog_write_api_key(self) -> str:
        """The key the e-log relay sends upstream on its POSTs; empty when no e-log write-key file is configured."""
        return self._elog_write_api_key


def parse_name_list(text: str) -> frozenset[str]:
    """A whitespace-separated list of names as a set of their case-folded forms."""
    return frozenset(name.casefold() for name in text.split())


def _is_host_path(url: str) -> bool:
    """Whether ``url`` is an absolute path on the page's own origin and nothing a browser reads otherwise."""
    if not url.startswith("/") or "//" in url or "\\" in url:
        return False
    # A browser drops tabs and newlines from a URL before reading it.
    return not any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in url)


def read_host_sections(path: Path) -> tuple[dict[str, str], ...]:
    """The sections ``CANOPY_HOST_SECTIONS_FILE`` lists, checked; raises ``ValueError`` naming the fault.

    The file is a JSON array of at most :data:`HOST_SECTIONS_MAX` objects with
    the keys ``id`` (:data:`HOST_SECTION_ID_RE`, unique), ``label`` (1 to
    :data:`HOST_SECTION_LABEL_MAX` characters) and ``url``: an absolute path on
    the origin that serves the viewer (one leading ``/``; no scheme, ``//``,
    backslash, whitespace or control character). The host serves that path; it
    need not lie below ``CANOPY_URL_PREFIX``. An entry may also carry
    ``annotates``, whose one value is ``"drafts"``: the viewer then draws no
    section for it and reads its URL for what the host knows about the drafts.
    No other key is allowed.
    """
    name = "CANOPY_HOST_SECTIONS_FILE"
    try:
        raw: Any = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as error:
        raise ValueError(f"{name} {str(path)!r} cannot be read ({error.strerror or error})") from error
    except ValueError as error:
        raise ValueError(f"{name} {str(path)!r} is not JSON ({error})") from error
    if not isinstance(raw, list):
        raise ValueError(f"{name} {str(path)!r} must hold a JSON array of sections")
    if len(raw) > HOST_SECTIONS_MAX:
        raise ValueError(f"{name} {str(path)!r} lists {len(raw)} sections; at most {HOST_SECTIONS_MAX} are allowed")
    sections: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw):
        where = f"{name} {str(path)!r} section {index}"
        if not isinstance(entry, dict) or set(entry) - {"annotates"} != {"id", "label", "url"}:
            raise ValueError(
                f"{where} must be an object with exactly the keys id, label and url, and optionally annotates"
            )
        section_id, label, url = entry["id"], entry["label"], entry["url"]
        if not isinstance(section_id, str) or HOST_SECTION_ID_RE.fullmatch(section_id) is None:
            raise ValueError(f"{where}: id {section_id!r} does not match {HOST_SECTION_ID_RE.pattern}")
        if section_id in seen:
            raise ValueError(f"{where}: id {section_id!r} is used twice")
        if not isinstance(label, str) or not label.strip() or len(label) > HOST_SECTION_LABEL_MAX:
            raise ValueError(f"{where}: label {label!r} is not a text of 1 to {HOST_SECTION_LABEL_MAX} characters")
        if not isinstance(url, str) or not _is_host_path(url):
            raise ValueError(
                f"{where}: url {url!r} is not an absolute path on the viewer's own origin "
                "(one leading '/', no scheme, '//', backslash or whitespace)"
            )
        section = {"id": section_id, "label": label, "url": url}
        if "annotates" in entry:
            annotates = entry["annotates"]
            if not isinstance(annotates, str) or annotates not in HOST_SECTION_ANNOTATES:
                raise ValueError(
                    f"{where}: annotates {annotates!r} is not one of {', '.join(sorted(HOST_SECTION_ANNOTATES))}"
                )
            section["annotates"] = annotates
        seen.add(section_id)
        sections.append(section)
    return tuple(sections)


@lru_cache
def get_settings() -> Settings:
    return Settings()
