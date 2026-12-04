import json

import pytest

from agent.evals.memory import live, run
from agent.evals.memory.fixture import FIXTURE, load_fixture
from agent.evals.memory.injection import message_text
from agent.runtime.llm import LLMConfig
from agent.runtime.memory import MemoryStore


CORE_FIXTURE = FIXTURE.with_name("core-migration-v1.json")


@pytest.mark.parametrize("args", [[], ["--consolidation"], ["--live", "--consolidation"]])
def test_migrate_core_requires_the_live_tier(args, capsys, monkeypatch):
    monkeypatch.setattr(run, "load_fixture", lambda _: pytest.fail("parsed incompatible options as a run"))
    with pytest.raises(SystemExit) as error:
        run.main([*args, "--migrate-core"])
    assert error.value.code == 2 and "--migrate-core requires --live" in capsys.readouterr().err


def test_core_migration_fixture_contains_only_the_three_core_worlds():
    fixture = load_fixture(CORE_FIXTURE)
    assert [s.id for s in fixture.scenarios] == ["core_profile", "core_people", "core_rules"]
    assert [(len(s.core_user), len(s.core_memory)) for s in fixture.scenarios] == [(3, 1), (2, 0), (0, 2)]
    assert not fixture.write_path and all(not s.records and not s.archive for s in fixture.scenarios)
    assert [t.live.must for t in fixture.probes] == [
        (("青霉素",),),
        (("新加坡",),),
        (("~/lumen", "lumen"),),
        (("林小雅", "小雅"),),
        (("1月8", "1 月 8", "01-08"),),
        (("worktree",),),
        (("不", "不能", "不可以", "不会", "不要"),),
    ]


@pytest.fixture
def capture(monkeypatch):
    requests = []

    class Client:
        def __init__(self, config):
            self.config = config

        async def chat_stream(self, messages, tools, **options):
            requests.append("\n".join(message_text(message) for message in messages))
            yield {"type": "done", "content": "Scripted response.", "usage": None}

    config = LLMConfig(model="scripted", api_key="fixture", base_url="http://127.0.0.1:9/v1")
    monkeypatch.setattr(live, "resolve_live_config", lambda key: (config, "scripted"))
    monkeypatch.setattr("agent.runtime.llm.LLMClient", Client)
    return requests


@pytest.mark.parametrize("migrate", [False, True])
def test_live_cli_seeds_before_migrating_and_builds_afterwards(tmp_path, monkeypatch, capture, migrate):
    original_build = live.build_agent
    built = []

    def inspect(*args, **kwargs):
        store = MemoryStore()
        assert store.path.resolve().is_relative_to(tmp_path)
        assert store.core_migrated() is migrate
        assert any((store.core_dir / file).read_bytes() for file in ("MEMORY.md", "USER.md")) is (not migrate)
        built.append(kwargs["session_name"])
        return original_build(*args, **kwargs)

    monkeypatch.setattr(live, "build_agent", inspect)
    output = tmp_path / "report.json"
    flags = ["--migrate-core"] if migrate else []
    assert (
        run.main(
            [
                "--live",
                "--fixture",
                str(CORE_FIXTURE),
                "--mode",
                "off",
                "--quiet",
                "--out",
                str(output),
                "--keep-state",
                str(tmp_path / "state"),
                *flags,
            ]
        )
        == 0
    )
    report = json.loads(output.read_bytes())
    assert report["migrate_core"] is migrate and not report["isolation"]["violations"]
    assert not report["modes"]["off"]["failures"]
    assert len(built) == 3 and len(capture) == 7
    fixture = load_fixture(CORE_FIXTURE)
    index = 0
    for s in fixture.scenarios:
        for _ in s.probes:
            prompt = capture[index]
            index += 1
            assert ("<standing-memories>" in prompt) is migrate
            assert ("<agent-core-memory>" in prompt) is (not migrate)
            assert all(t in prompt for t in (*s.core_user, *s.core_memory))


def test_refused_migration_is_a_reported_world_failure_before_build(tmp_path, monkeypatch, capture):
    path = tmp_path / "fixture.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "scenarios": [
                    {"id": "bad_world", "core": {"user": ["Initial core"]}},
                    {"id": "next_world", "core": {"user": ["Eligible core"]}},
                ],
            }
        ),
        encoding="utf-8",
    )
    original_seed = live.seed_world

    def seed(scenario, **kwargs):
        result = original_seed(scenario, **kwargs)
        if scenario.id == "bad_world":
            store = MemoryStore()
            assert store.path.resolve().is_relative_to(tmp_path)
            (store.core_dir / "USER.md").write_text("x" * 601, encoding="utf-8")
        return result

    monkeypatch.setattr(live, "seed_world", seed)
    built = []
    original_build = live.build_agent

    def build(*args, **kwargs):
        built.append(kwargs["session_name"])
        return original_build(*args, **kwargs)

    monkeypatch.setattr(live, "build_agent", build)
    output = tmp_path / "report.json"
    assert (
        run.main(
            [
                "--live",
                "--migrate-core",
                "--fixture",
                str(path),
                "--mode",
                "off",
                "--skip-write-path",
                "--keep-state",
                str(tmp_path / "eval"),
                "--out",
                str(output),
            ]
        )
        == 0
    )
    report = json.loads(output.read_bytes())
    mode = report["modes"]["off"]
    assert [s["id"] for s in mode["scenarios"]] == ["next_world"]
    [failure] = mode["failures"]
    assert failure["id"] == "bad_world" and "entry_too_long" in failure["error"]
    assert "x" * 50 not in failure["error"] and not report["isolation"]["violations"]
    assert built == ["session_live_next_world"]
    assert failure["error"] in output.with_suffix(".md").read_text(encoding="utf-8")
