import pytest

from seedcrawl import serve
from seedcrawl.config import Settings


class FakeChild:
    def __init__(self, exits_after_polls: int | None = None, ignores_terminate: bool = False):
        self.polls_left = exits_after_polls
        self.ignores_terminate = ignores_terminate
        self.status: int | None = None
        self.terminated = False
        self.killed = False

    def poll(self):
        if self.status is None and self.polls_left is not None:
            if self.polls_left == 0:
                self.status = 1
            self.polls_left -= 1
        return self.status

    def terminate(self):
        self.terminated = True
        if not self.ignores_terminate:
            self.status = 0

    def kill(self):
        self.killed = True
        self.status = -9


class Clock:
    def __init__(self):
        self.now = 0.0

    def sleep(self, seconds):
        self.now += seconds

    def __call__(self):
        return self.now


def run_watch(children, stop=None, grace=3.0):
    clock = Clock()
    return serve.watch(children, stop, sleep=clock.sleep, clock=clock, grace=grace)


def test_defaults_are_sized_for_a_small_host():
    commands = serve.build_commands({})
    assert commands["api"][-2:] == ["--port", "8000"]
    assert commands["worker"][-4:] == ["--workers", "2", "--concurrency", "4"]


def test_environment_overrides_ports_and_worker_counts():
    commands = serve.build_commands({"PORT": "9100", "WORKERS": "3", "CONCURRENCY": "6"})
    assert commands["api"][-2:] == ["--port", "9100"]
    assert commands["worker"][-4:] == ["--workers", "3", "--concurrency", "6"]
    assert "--factory" in commands["api"]
    assert "seedcrawl.api:create_app" in commands["api"]


@pytest.mark.parametrize("name,value", [("WORKERS", "0"), ("CONCURRENCY", "x"), ("PORT", "-1")])
def test_bad_numbers_are_rejected(name, value):
    with pytest.raises(SystemExit):
        serve.build_commands({name: value})


def test_blank_values_fall_back_to_defaults():
    assert serve.build_commands({"WORKERS": " "})["worker"][-4:] == ["--workers", "2", "--concurrency", "4"]


def test_a_dead_child_stops_the_other_and_fails():
    api, worker = FakeChild(), FakeChild(exits_after_polls=2)
    assert run_watch({"api": api, "worker": worker}) == 1
    assert api.terminated and not api.killed


def test_a_requested_stop_terminates_both_and_succeeds():
    api, worker = FakeChild(), FakeChild()
    assert run_watch({"api": api, "worker": worker}, [True]) == 0
    assert api.terminated and worker.terminated


def test_a_child_that_ignores_terminate_is_killed_after_the_grace_period():
    api, worker = FakeChild(ignores_terminate=True), FakeChild()
    assert run_watch({"api": api, "worker": worker}, [True]) == 0
    assert api.killed and not worker.killed


def test_missing_required_settings_exit_with_status_2(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(SystemExit) as exc:
        serve.check_settings(Settings(anthropic_api_key=None, _env_file=None))
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "ANTHROPIC_API_KEY" in err and "DATABASE_URL" in err


def test_settings_from_the_environment_pass_the_check(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql:///x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")
    serve.check_settings(Settings(_env_file=None))


def test_a_failed_second_start_terminates_the_first(monkeypatch):
    started = []

    class Started(FakeChild):
        def __init__(self, command):
            super().__init__()
            if len(started) == 1:
                raise OSError("no such file")
            started.append(self)

    monkeypatch.setattr(serve.subprocess, "Popen", Started)
    with pytest.raises(OSError):
        serve.start_all({"api": ["a"], "worker": ["b"]})
    assert started[0].terminated
