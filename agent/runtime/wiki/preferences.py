"""Independent model selections and destination grants for the two wiki stages."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from hashlib import sha256
import json
from pathlib import Path
import time
from urllib.parse import urlsplit
from uuid import uuid4

from agent.cli import memory_consolidation_preferences as preferences
from agent.cli.model_catalog import configured_model_catalog
from agent.runtime.json_preferences import update_preferences
from agent.runtime.prompt_budget import completion_safe_limit
from agent.runtime.usage import UsagePreferences
from agent.runtime.review_routes import ReviewRoute, UnsupportedReviewRoute, resolve_review_route

from .common import compact

STAGES = ("digest", "merge")
MERGE_INPUT_LIMIT = 24_576
MERGE_HINT = (
    "用 /connect 添加 Custom OpenAI-compatible 连接，地址 https://api.openai.com/v1，"
    "key 用环境变量引用；也可用 /memory wiki model merge <键>。"
)


def _model(stage):
    return f"memory_wiki_{stage}_model"


def _grant(stage):
    return f"memory_wiki_{stage}_egress"


def _clear_grant(settings, stage):
    grant = _grant(stage)
    settings.pop(grant, None)
    settings.pop(grant + "_binding", None)


class Paused(Exception):
    """A fixed, user-visible reason that must not trigger a paid retry or failure backoff."""


@dataclass
class AuthorizedRoute:
    key: str
    route: ReviewRoute
    currency: str
    authorization: str
    check_settings: Callable[[dict], None]
    still_allowed: Callable[[], None]
    input_limit: int
    controls: str = ""
    previous_authorization: str = ""
    previous_controls: str = ""


class WikiPreferences:
    def __init__(self, path: Path | None = None, *, catalog=None, resolver=None, clock=time.time):
        self.path = path or preferences.consolidation_settings_path()
        self.catalog = catalog or configured_model_catalog
        self.resolver = resolver or resolve_review_route
        self.clock = clock

    def settings(self):
        return preferences._read_settings(self.path)

    def control_id(self, settings=None):
        settings = self.settings() if settings is None else settings
        if settings.get("memory_wiki") != "on":
            return None
        keys = (
            "memory_wiki_generation",
            _model("digest"),
            _model("digest") + "_generation",
            _grant("digest"),
            _grant("digest") + "_binding",
        )
        fields = {k: settings[k] for k in keys if k in settings}
        return sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()

    def control_ids(self):
        # Old staged work used both stages. Preserve it if its original proof still matches.
        settings = self.settings()
        digest = self.control_id(settings)
        if digest is None:
            return ()
        previous = {
            k: v for k, v in settings.items() if k.startswith("memory_wiki_") and k != "memory_wiki_first_enabled"
        }
        return digest, sha256(json.dumps(previous, sort_keys=True).encode()).hexdigest()

    def enabled(self):
        return self.settings().get("memory_wiki") == "on"

    def mode(self, enabled: bool):
        def save(settings):
            value = "on" if enabled else "off"
            if settings.get("memory_wiki", "off") != value:
                settings["memory_wiki_generation"] = uuid4().hex
            settings["memory_wiki"] = value
            if enabled:
                settings.setdefault("memory_wiki_first_enabled", self.clock())

        update_preferences(self.path, save, keep_unreadable=True)

    def start_time(self):
        settings = self.settings()
        if settings.get("memory_wiki") != "on":
            raise Paused("mode_off")
        if "memory_wiki_first_enabled" not in settings:

            def first(data):
                if data.get("memory_wiki") != "on":
                    raise Paused("mode_off")
                data.setdefault("memory_wiki_first_enabled", self.clock())

            update_preferences(self.path, first, keep_unreadable=True)
            settings = self.settings()
        return float(settings["memory_wiki_first_enabled"])

    def model(self, settings, stage):
        if stage not in STAGES:
            raise ValueError("Choose digest or merge.")
        if _model(stage) in settings:
            return settings[_model(stage)]
        if stage == "digest":
            return "deepseek::deepseek-flash"
        return next(
            (
                e.key
                for e in self.catalog().entries
                if e.model_id == "gpt-6.2-sol" and urlsplit(e.base_url).hostname == "api.openai.com"
            ),
            "",
        )

    def selection(self, settings, stage):
        key = self.model(settings, stage)
        grant = _grant(stage)
        binding = settings.get(grant + "_binding", {})
        if not isinstance(binding, dict) or (binding and binding.get("model") != key):
            settings = {k: v for k, v in settings.items() if k != grant}
        return preferences._selection(settings, model_key=key, grants=(grant,))

    def current_selection(self, settings, stage, *, resolve=None):
        selected = self.selection(settings, stage)
        grant = _grant(stage)
        saved = settings.get(grant)
        destination = selected.destination
        if not isinstance(saved, dict):
            return selected
        key = self.model(settings, stage)
        binding = settings.get(grant + "_binding", {})
        stale = not isinstance(binding, dict) or (binding and binding.get("model") != key)
        stale = stale or (destination is not None and not destination.consent(settings, grant))
        if not stale and selected.consent:
            try:
                live = (resolve or self.resolver)(key)
            except UnsupportedReviewRoute:
                live = None
            stale = live is None or (binding and live.destination.identifier != binding.get("route"))
            if not binding and live is not None:
                # A four-field grant can also come from a settings restore.
                def bind(current):
                    if current.get(grant) == saved and self.model(current, stage) == key:
                        current.setdefault(grant + "_binding", {"model": key, "route": live.destination.identifier})

                update_preferences(self.path, bind, keep_unreadable=True)
        if stale:
            # Invalidate an observed endpoint change, even if the previous endpoint is restored later.
            def drop_stale(current):
                if current.get(grant) == saved:
                    _clear_grant(current, stage)

            update_preferences(self.path, drop_stale, keep_unreadable=True)
            return self.selection({k: v for k, v in settings.items() if k != grant}, stage)
        return selected

    def set_model(self, stage, key):
        def save(settings):
            if stage not in STAGES:
                raise ValueError("Choose digest or merge.")
            selected = preferences._selection({}, model_key=key, grants=(_grant(stage),))
            if selected.status.reason == "model_unsupported":
                entry = self.catalog().resolve_persisted(key)
                if entry is None:
                    raise ValueError("Unknown model key.")
                new = entry.key
            else:
                new = preferences._require_destination(selected).entry.key
            grant = _grant(stage)
            destination = selected.destination
            if self.model(settings, stage) != new:
                settings[_model(stage) + "_generation"] = uuid4().hex
            if self.model(settings, stage) != new or destination is None or not destination.consent(settings, grant):
                _clear_grant(settings, stage)
            settings[_model(stage)] = new

        update_preferences(self.path, save, keep_unreadable=True)

    def allow(self, stage, identifier):
        def consent(settings):
            selected = self.selection(settings, stage)
            destination = preferences._require_destination(selected)
            if destination.identifier != identifier:
                raise ValueError("目的地已变化，请重新查看 /memory wiki status。")
            if not destination.local:
                key = self.model(settings, stage)
                route = self.resolver(key)
                if (
                    route is None
                    or route.connection != destination.entry.provider_id
                    or route.base_url.rstrip("/") != destination.entry.base_url.rstrip("/")
                ):
                    raise ValueError("目的地已变化，请重新查看 /memory wiki status。")
                grant = _grant(stage)
                settings[grant] = {**destination.fields, "consent": uuid4().hex}
                settings[grant + "_binding"] = {"model": key, "route": route.destination.identifier}

        update_preferences(self.path, consent, keep_unreadable=True)

    def revoke(self, stage=None):
        if stage is not None and stage not in STAGES:
            raise ValueError("Choose digest or merge.")

        def save(settings):
            for name in (stage,) if stage else STAGES:
                _clear_grant(settings, name)

        update_preferences(self.path, save, keep_unreadable=True)

    def route(self, stage):
        settings = self.settings()
        if settings.get("memory_wiki") != "on":
            raise Paused("mode_off")
        key = self.model(settings, stage)
        # A restored grant and the sending client must use the same resolved route.
        resolved = {}

        def resolve(name):
            if name not in resolved:
                resolved[name] = self.resolver(name)
            return resolved[name]

        selected = self.current_selection(settings, stage, resolve=resolve)
        destination = selected.destination
        if destination is None or not selected.status.ready:
            raise Paused(selected.status.reason or "model_unavailable")
        try:
            route = resolve(key)
        except UnsupportedReviewRoute:
            raise Paused("model_unsupported") from None
        if (
            route is None
            or route.base_url.rstrip("/") != destination.entry.base_url.rstrip("/")
            or route.connection != destination.entry.provider_id
        ):
            raise Paused("destination_changed")
        if route.protocol not in {"openai_chat", "anthropic_messages", "gemini_generate"}:
            raise Paused("model_unsupported")
        pricing = UsagePreferences(self.path)
        prices = pricing.prices()
        context = destination.entry.profile.context_limit
        # A manual connection may have only a 32K window. Leave room for the merge input.
        output = min(32_000, max(1, context // 2)) if stage == "merge" else 32_000
        input_limit = completion_safe_limit(context, output)
        if stage == "merge":
            input_limit = min(input_limit, MERGE_INPUT_LIMIT)
        route = replace(
            route,
            token_limit=output,
            capabilities=route.capabilities | {"json_mode"},
            prices=prices.get(key, prices.get(route.model_id, route.prices)),
        )

        generation = settings.get("memory_wiki_generation")
        model_generation = settings.get(_model(stage) + "_generation")
        binding = {"model": key, "route": route.destination.identifier}
        authorization = sha256(
            compact([key, binding, generation, model_generation, selected.consent]).encode()
        ).hexdigest()

        def check_settings(current):
            if current.get("memory_wiki") != "on" or current.get("memory_wiki_generation") != generation:
                raise Paused("mode_off")
            if current.get(_model(stage)) != settings.get(_model(stage)) or (
                current.get(_model(stage) + "_generation") != model_generation
            ):
                raise Paused("model_changed")
            if not destination.local:
                grant = _grant(stage)
                if destination.consent(current, grant) != selected.consent:
                    raise Paused("consent_revoked")
                if current.get(grant + "_binding") != binding:
                    raise Paused("destination_changed")

        return AuthorizedRoute(
            key, route, pricing.currency(), authorization, check_settings, lambda: check_settings(self.settings()),
            input_limit,
        )

    def routes(self):
        selected = {stage: self.route(stage) for stage in STAGES}

        def check():
            # Both stages must remain ready. Reuse the pinned routes and read settings only once.
            current = self.settings()
            for access in selected.values():
                access.check_settings(current)

        identity = sha256(compact([a.authorization for a in selected.values()]).encode()).hexdigest()
        controls = self.control_ids()
        if not controls:
            raise Paused("mode_off")
        check()
        return {
            stage: replace(
                access,
                still_allowed=check,
                controls=controls[0],
                previous_authorization=identity,
                previous_controls=controls[1],
            )
            for stage, access in selected.items()
        }
