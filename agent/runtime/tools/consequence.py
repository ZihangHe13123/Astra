"""Which actions have consequences outside Astra: paying, sending, deleting, publishing.

An approval request marked ``consequential`` is decided per call: its card offers only "once" and "deny",
and no earlier task, session or standing grant covers it (tools/registry.py). The categories:

- ``pay``: money leaves (buying, checking out, transferring).
- ``send``: something goes to other people or another place (sending, submitting, replying, uploading).
- ``delete``: data goes away (deleting, discarding changes, cancelling an account or order).
- ``publish``: something becomes public or shared (publishing, posting, pushing, releasing, merging).
"""

from __future__ import annotations

import json
import re
import shlex
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePath
from typing import Any

import regex

from ..computer_text import contains_credentials
from ..shell_parse import Invocation, ParserBudgetExceeded, ShellText, inspect_shell, parser_budget, unwrap_command
from ..shell_scripts import commands_in_workspace
from ..unicode_guard import emoji_sequences, find_hidden_unicode

LABELS = {"pay": "付款", "send": "发送", "delete": "删除", "publish": "发布"}

_LABEL_PATTERNS = (
    ("pay", re.compile(
        r"\b(pay|payment|checkout|check out|purchase|buy|place order|order now|transfer|donate|subscribe)\b"
        r"|支付|付款|购买|下单|结算|买单|转账|充值|订阅|捐", re.I)),
    ("delete", re.compile(
        r"\b(delete|remove|erase|destroy|discard|unsubscribe|deactivate|close account|cancel (order|subscription|account))\b"
        r"|删除|移除|清空|注销|销毁|退订|取消订阅|取消订单", re.I)),
    ("publish", re.compile(r"\b(publish|post|tweet|go live|release|merge)\b|发布|发表|上线|公开发布|合并", re.I)),
    ("send", re.compile(r"\b(send|submit|reply|forward|share|invite|upload)\b|发送|提交|回复|转发|分享|邀请|上传|寄出",
                        re.I)),
)

# Action names, not words to search for anywhere in a tool name (`list_posts` is not `post`).
_VERBS = {
    "pay": {"pay", "purchase", "buy", "order", "checkout", "transfer", "charge", "refund", "donate"},
    "send": {"send", "submit", "reply", "forward", "share", "invite", "email", "mail", "message", "dm", "notify",
             "upload", "comment"},
    "delete": {"delete", "remove", "trash", "destroy", "erase", "drop", "purge", "wipe", "unsubscribe"},
    "publish": {"publish", "post", "tweet", "release", "deploy", "merge", "push"},
}

_DELETE_COMMANDS = {"rm", "rmdir", "unlink", "shred", "srm", "trash", "del", "erase", "rd", "remove-item", "dropdb"}
_PUBLISH_SUBCOMMANDS = {
    "npm": {"publish", "unpublish"}, "yarn": {"publish"}, "pnpm": {"publish"}, "cargo": {"publish"},
    "uv": {"publish"},
    "twine": {"upload"}, "docker": {"push"}, "podman": {"push"}, "poetry": {"publish"}, "gem": {"push"},
}
_WRAPPERS = {"sudo", "env", "time", "nohup", "nice", "command", "exec", "xargs", "doas"}


_WRITES = {"email", "mail", "message", "dm", "notify", "reply", "comment", "tweet"}  # verbs that are themselves a message
_HIDDEN_WORDS = {"token", "secret", "password", "passwd", "credential", "credentials", "cookie", "auth"}
_HIDDEN_PARTS = ("api_key", "apikey", "access_key", "private_key")
MAX_EXACT_ITEMS, MAX_EXACT_CHARS = 50, 8_000


def label_category(text: str) -> str:
    """The category a button or link's visible name says it has, or ""."""
    for category, pattern in _LABEL_PATTERNS:
        if pattern.search(text or ""):
            return category
    return ""


def _name_words(name: str) -> list[str]:
    return [word.lower() for word in re.findall(r"[A-Z]+(?=[A-Z][a-z]|[^A-Za-z]|$)|[A-Z]?[a-z]+|[A-Z]+|[0-9]+", name)]


_MESSAGE_RESOURCES = frozenset("message messages mail email emails post posts tweet tweets reply replies comment comments notification notifications".split())
_ARTIFACT_RESOURCES = frozenset("file files asset assets artifact artifacts release releases deployment deployments merge merges upload uploads".split())
_READ_ACTIONS = frozenset("get list read find lookup search query fetch retrieve preview inspect describe count check".split())
_CREATE_ACTIONS = {"add", "create", "write", "update", "edit"}
_ARTIFACT_ACTIONS = {"upload", "release", "deploy", "merge", "push"}
_ACTIONS = _READ_ACTIONS | _CREATE_ACTIONS | set().union(*_VERBS.values())
_HTTP = r"GET|HEAD|OPTIONS|POST|PUT|PATCH|DELETE"


@dataclass(frozen=True)
class ToolConsequence:
    category: str = ""
    artifact: bool = False
    # None for RPC-style operations; an HTTP route can have zero or more explicit bindings.
    path_names: frozenset[str] | None = None
    message: bool = True  # What goes out is a text someone reads, so the card must show that text.

    @property
    def sends_content(self) -> bool:
        return self.category in {"send", "publish"}


def _http_operation(method: str, resource: str) -> ToolConsequence:
    method = method.lower()
    path_names = frozenset(braced or colon for braced, colon in re.findall(
        r"\{([\w-]+)\}|(?:^|/):([\w-]+)", resource))
    leaves = [p for p in re.split(r"[/.]", resource) if p and not p.startswith(("{", ":")) and not p.isdecimal()]
    words = _name_words(leaves[-1]) if leaves else []
    if method in {"get", "head", "options"} or not words or words[0] in _READ_ACTIONS:
        return ToolConsequence()
    if method == "delete":
        return ToolConsequence("delete")
    obj = words[-1]  # /email-drafts is a draft resource, unlike /drafts/{id}/send.
    if obj in _ARTIFACT_RESOURCES | _ARTIFACT_ACTIONS:
        return ToolConsequence("send" if obj in {"file", "files", "upload", "uploads"} else "publish", True, path_names, message=False)
    if obj in _MESSAGE_RESOURCES or obj in _VERBS["send"] | {"post", "publish"}:
        return ToolConsequence("publish" if obj in {"post", "posts", "tweet", "tweets", "publish"} else "send", path_names=path_names)
    return ToolConsequence()  # HTTP POST alone is not evidence of a message, or of read-only access.


def classify_mcp_operation(name: str, server: str = "") -> ToolConsequence:
    """Classify the original remote operation once, before aliasing. Never infer read *permission*.

    HTTP method + endpoint and qualified operation IDs are two different naming conventions.
    For HTTP, the final resource/action matters, not an arbitrary ancestor in the route.
    For function names, use the qualified action (`chat.postMessage`, `get.user`, `send_email`).
    """
    name = re.sub(r"(?:[./]v\d+)+$", "", name.strip(), flags=re.I)
    prefix = re.fullmatch(rf"({_HTTP})\s+(/?.+)", name, re.I)
    suffix = re.fullmatch(rf"(.+)\.({_HTTP})", name, re.I)
    if prefix:
        return _http_operation(prefix[1], prefix[2])
    if suffix:
        return _http_operation(suffix[2], suffix[1])

    parts = [_name_words(p) for p in re.split(r"[./:]", name) if p]
    if not parts or not parts[-1]:
        return ToolConsequence()
    words = parts[-1] if parts[-1][0] in _ACTIONS else parts[0]
    if not words:
        return ToolConsequence()
    namespace = _name_words(server)
    if (len(parts) == 1 and words[0] not in _ACTIONS and namespace and words[:len(namespace)] == namespace
            and len(words) > len(namespace)):
        words = words[len(namespace):]
    verb = words[0]
    if verb in _READ_ACTIONS:
        return ToolConsequence()
    # The direct object matters. Updating a message's *status*, or creating a reaction
    # under a comments namespace, is not posting a message. In `comments.create` the
    # object comes from the nearest qualifying resource, not every ancestor.
    obj = words[1:] or (parts[-2] if len(parts) > 1 and words is parts[-1] else [])
    obj = obj[:next((i for i, w in enumerate(obj) if w in {"to", "on", "for", "with", "from", "by", "in"}), len(obj))]
    objects = set(obj)
    if verb in _CREATE_ACTIONS:
        if not obj or obj[-1] not in _MESSAGE_RESOURCES:
            return ToolConsequence()
        return ToolConsequence("publish" if objects & {"post", "posts", "tweet", "tweets"} else "send")
    category = next((k for k, verbs in _VERBS.items() if verb in verbs), "")
    artifact = verb in _ARTIFACT_ACTIONS or verb in {"send", "publish"} and bool(objects & _ARTIFACT_RESOURCES)
    message = verb in _WRITES or not objects or bool(objects & (_MESSAGE_RESOURCES | {"sms", "dm", "text"}))
    return ToolConsequence(category, artifact and not bool(objects & _MESSAGE_RESOURCES), message=message)


def tool_category(name: str) -> str:
    return classify_mcp_operation(name).category


def split_shell_operations(command: str, *, split_pipes: bool = True) -> list[str]:
    """Split common POSIX/PowerShell/cmd separators without misreading quotes.

    This is intentionally a conservative display/approval parser, not an
    executor. If quoting is malformed we return the original command as one
    opaque operation and retain the stricter exact-command approval.
    """
    pieces: list[str] = []
    start = 0
    quote = ""
    escaped = False
    index = 0
    while index < len(command):
        char = command[index]
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif char in "'\"":
            if not quote:
                quote = char
            elif quote == char:
                quote = ""
        elif not quote:
            pair = command[index:index + 2]
            width = 2 if pair in {"&&", "||", "\r\n"} else 1
            separator = command[index:index + width]
            if separator in {"&&", "||", "\r\n", "\r", "\n", ";", "&"} or (split_pipes and separator == "|"):
                part = command[start:index].strip()
                if part:
                    pieces.append(part)
                start = index + width
                index += width - 1
        index += 1
    if quote:
        return [command.strip()] if command.strip() else []
    tail = command[start:].strip()
    if tail:
        pieces.append(tail)
    return pieces or ([command.strip()] if command.strip() else [])


def _words(part: str) -> list[str]:
    try:
        words = shlex.split(part, posix=True)
    except ValueError:
        words = part.split()
    while words and (PurePath(words[0]).name.lower() in _WRAPPERS or "=" in words[0] and not words[0].startswith("-")):
        words = words[1:]
    return words


_TRANSFER_PROGRAMS = {"curl", "wget", "scp", "sftp", "rsync", "invoke-webrequest", "invoke-restmethod",
                      "iwr", "irm", "rclone", "sendmail", "msmtp"}
_CREDENTIAL_OPERAND = re.compile(
    r"(?i)(?<![a-z0-9_.-])(?:\.env(?:\.[\w.-]+)?|\.netrc|\.npmrc|\.pypirc|id_(?:rsa|dsa|ecdsa|ed25519)"
    r"|\.git-credentials|(?:auth|credentials|secrets)\.json)(?![\w.-])"
    r"|(?:\.ssh[/\\]|\.aws[/\\]credentials\b|\.config[/\\]gh[/\\]hosts\.ya?ml\b|\.(?:pem|key)\b)"
    r"|(?:\$\{?(?:env:)?|%)[\w]*(?:token|password|secret|api_?key|access_?key)(?=[^\w]|$)"
    r"|\b(?:authorization\s*:|bearer\s+\S|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)


def shell_may_send_credentials(command: str) -> bool:
    """A presentation hint about common transfer commands, never an authorization decision."""
    for pipeline in split_shell_operations(command, split_pipes=False):
        for part in split_shell_operations(pipeline):
            words = _words(part)
            if not words:
                continue
            program = words[0].replace("\\", "/").rsplit("/", 1)[-1].casefold().removesuffix(".exe")
            if program in _TRANSFER_PROGRAMS:
                if _CREDENTIAL_OPERAND.search(pipeline) or contains_credentials(pipeline):
                    return True
                break
    return False


_GLOBAL_VALUES = {
    "gh": {"-R", "--repo", "--hostname"},
    "npm": {"--prefix", "-w", "--workspace", "--registry", "--userconfig"},
    "pnpm": {"--filter", "--dir", "-C", "-F", "--registry"},
    "yarn": {"--cwd", "--registry", "--cache-folder"},
    "uv": {"--project", "--directory", "--config-file", "--cache-dir", "--python", "--color"},
    "docker": {"--context", "-c", "--config", "--host", "-H", "--log-level", "-l"},
    "podman": {"--connection", "--context", "--url", "--root", "--runroot"},
}


def _after_global_options(program: str, args: list[str]) -> list[str]:
    """Skip leading switches only. A script name or an image tag is not a subcommand."""
    index = 0
    while index < len(args) and args[index].startswith("-"):
        option = args[index]
        index += 1
        if option == "--":
            break
        if option in _GLOBAL_VALUES[program] and index < len(args):
            index += 1
    return args[index:]


def invocation_category(inv: Invocation) -> str:
    """Classify one executable occurrence from the shared shell parser."""
    if inv.program == "doas":  # Keep the existing bare doas prefix handling.
        inv = unwrap_command(inv.words[1:])
    program = inv.program.casefold().removesuffix(".exe")
    args = inv.git.params if inv.git is not None else inv.words[1:]
    operands = list(args)
    if program in _GLOBAL_VALUES:
        operands = _after_global_options(program, operands)
        if ((program == "yarn" and operands[:1] == ["npm"])
                or (program in {"docker", "podman"} and operands[:1] == ["image"])):
            operands = _after_global_options(program, operands[1:])
    rest = [word.casefold() for word in operands]
    sub = rest[0] if rest else ""
    if program in _DELETE_COMMANDS or (program == "find" and "-delete" in rest):
        return "delete"
    if program == "git":
        if sub == "push":
            return "publish"
        if sub == "clean" or (sub == "reset" and "--hard" in rest) or (sub == "branch" and "-d" in rest):
            return "delete"
    elif program == "gh":
        action = _after_global_options(program, operands[1:])
        verb = action[0].casefold() if action else ""
        # A tag or repository passed to view is data. Keep the conservative
        # classification for unfamiliar switches before a mutating verb.
        if sub in {"release", "repo"} and verb in {"view", "list"}:
            return ""
        if (sub == "pr" and verb == "merge") or (sub == "release" and "create" in rest):
            return "publish"
        if sub == "repo" and "delete" in rest:
            return "delete"
    elif sub in _PUBLISH_SUBCOMMANDS.get(program, set()):
        return "publish"
    elif program in {"mail", "sendmail", "mutt", "msmtp"}:
        return "send"
    return ""


def command_category(parts: list[str], *, tree: ShellText | None = None) -> str:
    """Use the checked syntax tree, including wrappers and nested commands."""
    source = tree.source if tree is not None else "\n".join(parts)
    try:
        with parser_budget(source):
            parsed = tree if tree is not None else inspect_shell(source)
            found = {invocation_category(inv) for _, inv, _, _ in commands_in_workspace(parsed, None)}
    except (ValueError, ParserBudgetExceeded):
        return "unknown"
    return next((category for category in ("delete", "publish", "send") if category in found), "")


_DRAFT_FIELDS = {
    "to": ("to", "recipient", "recipients", "email", "address", "channel", "chat", "chat_id", "user", "username",
           "phone", "number", "to_recipients", "to_addresses"),
    "cc": ("cc", "cc_recipients", "cc_addresses", "carbon_copy"),
    "bcc": ("bcc", "bcc_recipients", "bcc_addresses", "blind_carbon_copy"),
    "subject": ("subject", "title"),
    "text": ("text", "body", "message", "content", "markdown", "html", "caption", "status"),
}


_DRAFT_ALIASES = {alias: field for field, names in _DRAFT_FIELDS.items() for name in names
                  for alias in (name, name.replace("_", ""))}
DRAFT_TEXT_FIELDS = ("to", "cc", "bcc", "destination", "subject", "text", "via")


# Artifact parameters identify a resource or control how to act on it. A number can be a PR
# number here; it is not a phone number or a body. Never coerce a nested envelope into a ref.
_REF_NOUNS = set("file files folder directory bucket container storage object asset artifact release repo repository project pull pr revision branch remote environment target upload deployment".split())
_REF_SUFFIXES = {"id", "uri", "url", "path", "name", "ref", "number", "slug", "sha", "oid"}
_REF_KEYS = _REF_SUFFIXES | _REF_NOUNS | {"pull_request", "owner", "tag", "version", "head", "base", "path", "paths"}
_REF_PARTS = _REF_NOUNS | {"request", "owner", "head", "base", "source", "expected", "destination", "full", "commit"}
_OPTIONS = {"merge_method", "method", "strategy", "content_type", "mime_type", "media_type", "filename"}
_DESTINATIONS = set("owner repo repository project workspace team channel chat thread room conversation comment reply pull pr issue discussion parent message post".split())


def _binding(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) or type(value) is int


def _artifact_inputs(fields: list[tuple[str, Any, str]]) -> bool:
    seen: set[str] = set()
    for key, value, _ in fields:
        words = _name_words(key)
        normalized = "_".join(words)
        if normalized in seen:
            return False
        seen.add(normalized)
        # folder_id, fileUri and expected_head_sha are artifact references; body_ref
        # or to_address_id are not. A suffix alone cannot establish the role.
        ref = normalized in _REF_KEYS or (len(words) > 1 and words[-1] in _REF_SUFFIXES and set(words[:-1]) <= _REF_PARTS)
        if ref and _binding(value) or normalized in _OPTIONS and isinstance(value, str):
            continue
        if normalized in {"paths", "files", "file_paths", "file_uris", "file_ids"} and isinstance(value, list) and all(map(_binding, value)):
            continue
        if type(value) is bool and normalized in {"overwrite", "draft", "prerelease", "dry_run", "delete_branch", "force"}:
            continue
        return False
    return True


def _valid_destination(raw: object) -> bool:
    if not isinstance(raw, str):
        return False
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return False
    return isinstance(data, dict) and bool(data) and all(k.strip() and _binding(v) for k, v in data.items())


def complete_approval_draft(value: object) -> bool:
    """Source completeness, independent of what fits on a particular approval surface."""
    return (isinstance(value, Mapping) and isinstance(value.get("text"), str) and bool(value["text"])
            and ("destination" not in value or _valid_destination(value["destination"]))
            and value.get("truncated", False) is False and all(
                key == "truncated" or key in DRAFT_TEXT_FIELDS and isinstance(item, str)
                for key, item in value.items()))


def exact_text(value: object) -> str:
    """A value as it is sent: JSON, so 980 and "980" differ and nested values stay visible."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hidden(text: str) -> set[str]:
    """Formatting characters must not rearrange the approval text."""
    found = {chr(hit.codepoint) for hit in find_hidden_unicode(text)}
    return found | {c for c in set(text) if unicodedata.category(c) in {"Cc", "Zl", "Zp", "Cs", "Co", "Cn"}
                    or unicodedata.category(c) == "Cf" and c != "\u200d"}


def shown_text(value: object) -> str:
    """Keep the exact JSON encoding, escaping only invisible characters outside whole emoji."""
    text = exact_text(value)
    hidden = _hidden(text)
    if not hidden:
        return text
    escapes = {ord(c): json.dumps(c, ensure_ascii=True)[1:-1] for c in hidden}
    return "".join(g if g in emoji_sequences() else g.translate(escapes) for g in regex.findall(r"\X", text))


def _private_name(name: str) -> bool:
    words = _name_words(name)
    return bool(_HIDDEN_WORDS.intersection(words)) or any(k in "_".join(words) for k in _HIDDEN_PARTS)


def _private_field(value: object) -> bool:
    if isinstance(value, dict):
        return any(not isinstance(k, str) or _private_name(k) or _private_field(v) for k, v in value.items())
    return isinstance(value, (list, tuple)) and any(_private_field(v) for v in value)


def exact_arguments(args: Mapping[str, Any], *, secret: bool = False) -> dict[str, Any]:
    """Build the list from the call, never from the clipped string previews."""
    items: list[dict[str, str]] = []
    whole, used = not secret and len(args) <= MAX_EXACT_ITEMS, 0
    for name, value in args.items():
        if len(items) == MAX_EXACT_ITEMS:
            break
        row = {"name": name[:120]}
        items.append(row)
        if secret or len(name) > 120 or _private_name(name) or _hidden(name):
            whole = False
            continue
        try:
            text = "" if _private_field(value) else shown_text(value)
        except (TypeError, ValueError, RecursionError):
            text = ""
        used += len(name) + len(text)
        if not text or used > MAX_EXACT_CHARS:
            whole = False
            continue
        row["value"] = text
    return {"exact_arguments": items, "arguments_complete": whole}


def whole_exact_arguments(request: Mapping[str, Any]) -> bool:
    """Check provenance flags, types, size, unique names and coverage again on recovery."""
    items = request.get("exact_arguments")
    if (request.get("arguments_complete") is not True or request.get("risk") == "secret"
            or not isinstance(items, list) or len(items) > MAX_EXACT_ITEMS):
        return False
    seen: set[str] = set()
    used = 0
    for item in items:
        if not isinstance(item, Mapping) or set(item) != {"name", "value"}:
            return False
        name, value = item["name"], item["value"]
        if (not isinstance(name, str) or not isinstance(value, str) or len(name) > 120
                or name in seen or _private_name(name) or _hidden(name)):
            return False
        seen.add(name)
        used += len(name) + len(value)
        if used > MAX_EXACT_CHARS:
            return False
        try:
            decoded = json.loads(value)
            if _private_field(decoded) or shown_text(decoded) != value:
                return False
        except (ValueError, TypeError, RecursionError):
            return False
    # The preview is never a source of values. Its keys still detect a dropped list entry.
    preview = request.get("arguments")
    return not isinstance(preview, Mapping) or set(preview) == seen


def needs_exact_arguments(request: Mapping[str, object]) -> bool:
    return request.get("kind") == "mcp_side_effect" and bool(request.get("consequential"))


def draft_approval_choices(request: Mapping[str, object]) -> list[str]:
    """One exact human answer, or only refusal when this copy can't disclose the call."""
    offered, draft = request.get("choices"), request.get("draft")
    if needs_exact_arguments(request):
        text = draft.get("text") if isinstance(draft, Mapping) else None
        whole = whole_exact_arguments(request) and (
            request.get("body_required") is False or isinstance(text, str) and bool(text)
        )
    else:
        whole = complete_approval_draft(draft)
    if request.get("risk") != "secret" and whole and (offered is None or isinstance(offered, (list, tuple)) and "once" in offered):
        return ["once", "deny"]
    return ["deny"]


def _operation_fields(args: Mapping[str, Any], http: bool) -> list[tuple[str, Any, str]]:
    """One argument view for artifact and message decisions; retain field location and every unknown sibling."""
    fields: list[tuple[str, Any, str]] = []
    wrappers: set[str] = set()
    for key, value in args.items():
        group = ("path" if key in {"path", "path_params", "pathParams"} else
                 "body" if key in {"requestBody", "request_body", "body"} else None)
        if http and group and group not in wrappers and isinstance(value, Mapping) and value:
            fields.extend((k, v, group) for k, v in value.items())
            wrappers.add(group)
        else:
            fields.append((key, value, "flat"))
    return fields


def _project_draft(fields: list[tuple[str, Any, str]], *, required: bool, path_names: frozenset[str]) -> dict[str, str | bool]:
    draft: dict[str, str | bool] = {}
    seen: set[str] = set()
    destination: dict[str, str | int] = {}
    binding_names: set[str] = set()
    omitted = False
    for key, item, location in fields:
        words = _name_words(key)
        field = _DRAFT_ALIASES.get(key.lower())
        # For example owner/repo/pull_number/comment_id. Only identify known scalar targets.
        # An arbitrary field called "credentials", even inside `path`, must not be published.
        is_route_key = bool(words) and (words[0] in _DESTINATIONS and (len(words) == 1 or words[-1] in _REF_SUFFIXES)
                                       or key in {"id", "number"})
        explicit = key in path_names and location != "body"
        if explicit or (location == "path" or field is None) and is_route_key:
            canonical = "_".join(words)
            private = set(words) & {"key", "token", "secret", "auth", "credential", "password", "cookie", "signature"}
            if private or canonical in binding_names or not _binding(item):
                omitted = True
            else:
                destination[key] = item
                binding_names.add(canonical)
            continue
        if location == "path":
            omitted = True
            continue
        if field is None or field in seen:
            omitted = True
            continue
        seen.add(field)
        if field in {"to", "cc", "bcc"} and isinstance(item, (list, tuple)):
            # Simple address lists keep their familiar display. Never stringify a nested mailbox or
            # invent list boundaries for an entry which itself contains separators.
            if all(isinstance(address, str) and address.strip() and not any(c in address for c in ",;\r\n")
                   for address in item):
                item = ", ".join(item)
        if isinstance(item, str):
            draft[field] = item
        else:
            omitted = True
    if destination:
        draft["destination"] = json.dumps(destination, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if not required and not seen:
        return {}
    if omitted or not draft.get("text"):
        draft["truncated"] = True
    return draft


def draft_from_arguments(args: Mapping[str, Any], *, required: bool = False) -> dict[str, str | bool]:
    """Project a conventional flat call without guessing at unknown or duplicated message fields."""
    return _project_draft(_operation_fields(args, False), required=required, path_names=frozenset())


def mcp_draft(operation: ToolConsequence, args: Mapping[str, Any], *, secret: bool = False) -> dict[str, str | bool]:
    if not operation.sends_content:
        return {}
    if secret:
        return {"truncated": True}
    fields = _operation_fields(args, operation.path_names is not None)
    if operation.artifact and _artifact_inputs(fields):
        return {}  # Ordinary consequential approval; actual artifact arguments remain on its card.
    return _project_draft(fields, required=True, path_names=operation.path_names or frozenset())
