"""Source/orchestration controls; fake Docker exports are not image conformance."""

import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "_test_image_contexts", ROOT / "scripts/runtime_clis/produce_image_contexts.py"
)
assert SPEC is not None and SPEC.loader is not None
producer = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = producer
SPEC.loader.exec_module(producer)


class SyntheticCommands:
    def __init__(self, *, failure=None):
        self.calls = []
        self.streamed = []
        self.failure = failure
        self.built = 0

    def run(self, argv, *, cwd, timeout=1800, stream=False):
        self.calls.append((argv, cwd, timeout))
        if stream:
            self.streamed.append(argv)
        if argv[:2] == ["git", "ls-files"]:
            return subprocess.check_output(argv, cwd=cwd, text=True)
        if argv[:3] == ["docker", "buildx", "build"]:
            output = argv[argv.index("--output") + 1]
            assert output.startswith("type=tar,dest=")
            tarball = Path(output.split("dest=", 1)[1])
            assert not tarball.is_relative_to(cwd)
            if self.failure == tarball.stem:
                raise RuntimeError("positioned producer failure")
            if self.failure == "empty-" + tarball.stem:
                with tarfile.open(tarball, "w"):
                    pass
                return ""
            # Every real build differs (local builds are not bit-reproducible).
            self.built += 1
            payload = tarball.parent / "synthetic-output"
            payload.write_text(f"not an installed graph {self.built}")
            with tarfile.open(tarball, "w") as archive:
                archive.add(payload, arcname="synthetic-output")
            payload.unlink()
        elif argv[0] == "tar":
            return subprocess.check_output(argv, cwd=cwd, text=True)
        elif argv[:3] == ["docker", "buildx", "prune"]:
            return "Total: 0B\n"
        elif "close" in argv:
            destination = Path(argv[argv.index("--output") + 1])
            destination.mkdir()
            manifest = Path(argv[argv.index("--manifest") + 1]).read_bytes()
            (destination / "inputs.json").write_bytes(
                b"wrong manifest" if self.failure == "closure" else manifest
            )
        else:
            destination = Path(argv[argv.index("--output") + 1])
            destination.mkdir()
        return ""


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "project"
    path.mkdir()
    subprocess.run(["git", "init", "--quiet", str(path)], check=True)
    for name, content in {
        "src/retained.py": b"complete tracked source\n",
        "deploy/runtime-clis/runtime-inputs.json": b'{"expected":"source-owned identity"}\n',
        ".env.example": b"PUBLIC_EXAMPLE=\n",
    }.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    (path / ".env").write_text("untracked fixture must never be copied")
    (path / "untracked.py").write_text("untracked fixture payload")
    return path


def test_named_context_graph_matches_every_real_dockerfile_consumer():
    available = {"system", "compiler", "python-source"}
    for build in producer.builds():
        source = (ROOT / build.dockerfile).read_text()
        internal = set(re.findall(r"(?im)^FROM .* AS ([a-z0-9-]+)$", source))
        consumers = set(re.findall(r"--from=([a-z0-9-]+)", source))
        consumers.update(re.findall(r"--mount=from=([a-z0-9-]+)", source))
        assert consumers - internal == {name for name, _ in build.contexts}
        assert all(dependency in available for _, dependency in build.contexts)
        assert "RUN --network=none" in source
        available.add(build.name)
    assert available >= {
        "codex",
        "google-auth",
        "genai",
        "plugin",
        "gemini",
        "opencode",
        "native",
        "python",
        "go",
        "toolchains",
    }


def test_freeze_uses_only_tracked_current_bytes_without_git_or_dotenv(project, tmp_path):
    (project / "src/retained.py").write_bytes(b"tracked dirty current bytes\n")
    commands = SyntheticCommands()
    frozen = tmp_path / "source"
    identity = producer.freeze(project, frozen, commands)
    producer.verify_frozen(frozen, identity)
    assert (frozen / "src/retained.py").read_bytes() == b"tracked dirty current bytes\n"
    assert not any(
        (frozen / name).exists() for name in (".git", ".env", ".env.example", "untracked.py")
    )
    assert (project / ".env").exists()  # Source exclusions do not remove caller data.


@pytest.mark.parametrize("drift", ["bytes", "mode", "extra"])
def test_frozen_source_drift_refuses_with_healthy_companion(project, tmp_path, drift):
    frozen = tmp_path / "source"
    identity = producer.freeze(project, frozen, SyntheticCommands())
    producer.verify_frozen(frozen, identity)
    if drift == "bytes":
        (frozen / "src/retained.py").write_text("changed bytes")
    elif drift == "mode":
        (frozen / "src/retained.py").chmod(0o755)
    else:
        (frozen / "foreign").write_text("undeclared")
    with pytest.raises(ValueError, match="frozen producer"):
        producer.verify_frozen(frozen, identity)


def test_tracked_environment_file_refuses_before_read_or_copy(project, tmp_path):
    subprocess.run(["git", "add", "-f", ".env"], cwd=project, check=True)
    with pytest.raises(ValueError, match="environment files"):
        producer.freeze(project, tmp_path / "source", SyntheticCommands())
    assert not (tmp_path / "source").exists()


@pytest.mark.parametrize("failure", [None, "codex", "python", "empty-python", "closure"])
def test_whole_context_publication_waits_for_every_producer_and_exact_runtime_manifest(
    project, tmp_path, failure
):
    work = tmp_path / "work"
    output = tmp_path / "output"
    commands = SyntheticCommands(failure=failure)
    if failure:
        with pytest.raises(
            (RuntimeError, ValueError),
            match="producer failure|runtime did not close|complete context",
        ):
            producer.produce(project, work, output, commands)
        assert not output.exists()
        assert not list(tmp_path.glob("image-contexts-*"))
        return
    result = producer.produce(project, work, output, commands)
    assert result["status"] == "CLOSED_CONTEXTS"
    assert (output / "runtime/inputs.json").read_bytes() == (
        project / "deploy/runtime-clis/runtime-inputs.json"
    ).read_bytes()
    docker = [(argv, timeout) for argv, _cwd, timeout in commands.calls if argv[0] == "docker"]
    assert len(docker) == 10
    assert all(argv[1:3] == ["buildx", "build"] for argv, _ in docker)
    deadlines = {Path(argv[argv.index("--file") + 1]).name: timeout for argv, timeout in docker}
    for build in producer.builds():
        assert deadlines[build.dockerfile] == producer.build_timeout(build)
    assert {argv[argv.index("--build-arg") + 1] for argv, _ in docker if "--build-arg" in argv} == {
        "VENDOR=google-auth-library",
        "VENDOR=js-genai",
    }
    assert json.loads((output / "source-inputs.json").read_text())
    # Each producer exports one tarball that is extracted into its context, then removed.
    for build in producer.builds():
        assert (output / build.name / "synthetic-output").is_file()
    assert not list(output.rglob("*.tar"))
    extracts = [argv for argv, _cwd, _timeout in commands.calls if argv[0] == "tar"]
    assert len(extracts) == 10
    assert all("--no-same-owner" in argv for argv in extracts)


def test_pruning_drops_each_producers_build_cache_once_its_context_is_extracted(project, tmp_path):
    commands = SyntheticCommands()
    producer.produce(
        project, tmp_path / "work", tmp_path / "output", commands, prune_build_cache=True
    )
    kinds = []
    for argv, _cwd, _timeout in commands.calls:
        if argv[:3] == ["docker", "buildx", "build"]:
            kinds.append("build")
        elif argv[0] == "tar":
            kinds.append("extract")
        elif argv[:3] == ["docker", "buildx", "prune"]:
            assert argv[3:] == ["--builder", "default", "--all", "--force"]
            kinds.append("prune")
    # No later producer reads an earlier one's cache: each takes the extracted context dirs.
    assert kinds == ["build", "extract", "prune"] * 10


def test_without_the_flag_no_cache_is_pruned(project, tmp_path):
    commands = SyntheticCommands()
    producer.produce(project, tmp_path / "work", tmp_path / "output", commands)
    assert not [argv for argv, _cwd, _timeout in commands.calls if "prune" in argv]


@pytest.mark.parametrize(("extra", "expected"), [([], False), (["--prune-build-cache"], True)])
def test_the_command_line_passes_the_prune_flag(monkeypatch, tmp_path, extra, expected):
    seen = {}

    def fake_produce(
        project, work, output, commands=None, *, prune_build_cache=False, cache=None, only=None
    ):
        seen["prune"] = prune_build_cache
        assert cache is None and only is None
        return {}

    monkeypatch.setattr(producer, "produce", fake_produce)
    argv = ["produce_image_contexts.py"]
    for name in ("project", "work", "output"):
        argv += ["--" + name, str(tmp_path / name)]
    monkeypatch.setattr(sys, "argv", argv + extra)
    producer.main()
    assert seen == {"prune": expected}


@pytest.mark.parametrize("kind", ["overlap", "existing", "link"])
def test_output_preflight_keeps_existing_owner_data(project, tmp_path, kind):
    output = tmp_path / "output"
    work = tmp_path / "work"
    if kind == "overlap":
        output = project / "nested-output"
    elif kind == "existing":
        output.mkdir()
        (output / "retained").write_text("owner data")
    else:
        output.symlink_to(project, target_is_directory=True)
    with pytest.raises(ValueError, match="disjoint|outputs must|real absolute"):
        producer.produce(project, work, output, SyntheticCommands())
    assert not work.exists()
    assert (project / "src/retained.py").is_file()


@pytest.mark.parametrize("target", ["src/retained.py", "../foreign", "/absolute/foreign"])
def test_tracked_links_retain_internal_target_and_refuse_escape(project, tmp_path, target):
    (project / "tracked-link").symlink_to(target)
    subprocess.run(["git", "add", "tracked-link"], cwd=project, check=True)
    frozen = tmp_path / "source"
    if target != "src/retained.py":
        with pytest.raises(ValueError, match="link escapes"):
            producer.freeze(project, frozen, SyntheticCommands())
        assert not frozen.exists()
        return
    identity = producer.freeze(project, frozen, SyntheticCommands())
    producer.verify_frozen(frozen, identity)
    assert (frozen / "tracked-link").is_symlink()
    assert (frozen / "tracked-link").readlink() == Path(target)


@pytest.mark.parametrize("external", [False, True])
def test_tracked_regular_leaf_refuses_symlinked_parent_before_read(
    project, tmp_path, monkeypatch, external
):
    healthy = tmp_path / "healthy"
    producer.verify_frozen(healthy, producer.freeze(project, healthy, SyntheticCommands()))
    original = project / "src"
    saved = project / "original-src"
    original.rename(saved)
    foreign = tmp_path / "public-foreign" if external else saved
    if external:
        foreign.mkdir()
        (foreign / "retained.py").write_bytes(b"public canary outside checkout")
    original.symlink_to(foreign, target_is_directory=True)
    digest = producer.digest

    def guarded_digest(path):
        assert path != project / "src/retained.py", "foreign leaf was read"
        return digest(path)

    monkeypatch.setattr(producer, "digest", guarded_digest)
    with pytest.raises(ValueError, match="parent must be a real contained"):
        producer.freeze(project, tmp_path / "refused", SyntheticCommands())
    assert not (tmp_path / "refused").exists()


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_actual_command_cancellation_settles_child_removes_stage_and_keeps_signal(
    project, tmp_path, signum
):
    helper = project / "scripts/runtime_clis/produce_default_plugin_artifact.py"
    helper.parent.mkdir(parents=True)
    helper.write_bytes(
        (ROOT / "scripts/runtime_clis/produce_default_plugin_artifact.py").read_bytes()
    )
    subprocess.run(["git", "add", "scripts"], cwd=project, check=True)
    pid_file = tmp_path / "owned-child.pid"
    driver = tmp_path / "driver.py"
    work = tmp_path / "work"
    output = tmp_path / "output"
    child_code = (
        f"import os,time,pathlib;pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()));"
        "time.sleep(120)"
    )
    driver.write_text(
        "import importlib.util,sys\n"
        f"s=importlib.util.spec_from_file_location('_actual_context_probe',{str(ROOT / 'scripts/runtime_clis/produce_image_contexts.py')!r})\n"
        "m=importlib.util.module_from_spec(s);sys.modules[s.name]=m;s.loader.exec_module(m)\n"
        "original=m.Commands.run\n"
        "def command(self,argv,*,cwd,timeout=1800):\n"
        " if argv[:2]==['git','ls-files']:return original(self,argv,cwd=cwd,timeout=timeout)\n"
        f" code={child_code!r}\n"
        " return original(self,[sys.executable,'-I','-B','-c',code],cwd=cwd,timeout=timeout)\n"
        "m.Commands.run=command\n"
        f"m.produce(m.Path({str(project)!r}),m.Path({str(work)!r}),m.Path({str(output)!r}))\n"
    )
    with (tmp_path / "driver.log").open("wb") as log:
        owner = subprocess.Popen(
            [sys.executable, "-I", "-B", str(driver)],
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        child = None
        try:
            deadline = time.monotonic() + 10
            while not pid_file.exists() and owner.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert pid_file.exists(), (tmp_path / "driver.log").read_text()
            child = int(pid_file.read_text())
            assert Path("/proc", str(child)).exists()
            assert list(tmp_path.glob("image-contexts-*"))
            os.kill(owner.pid, signum)
            assert owner.wait(timeout=10) == -signum
            assert not Path("/proc", str(child)).exists()
            assert not output.exists()
            assert not list(tmp_path.glob("image-contexts-*"))
        finally:
            if owner.poll() is None:
                os.killpg(owner.pid, signal.SIGKILL)
                owner.wait()
            if child is not None and Path("/proc", str(child)).exists():
                os.killpg(child, signal.SIGKILL)


# Fingerprint cache (bu-ll2m3i): reuse a producer's context only when its inputs match.


@pytest.fixture
def recipe_project(project):
    """The fixture checkout plus every real producer Dockerfile and placeholder inputs.

    The Python producer script is real (its packaging rules select the dependency inputs),
    with a minimal hatchling project for it to read.
    """
    added = []
    real = {
        "scripts/runtime_clis/produce_python_artifacts.py": (
            ROOT / "scripts/runtime_clis/produce_python_artifacts.py"
        ).read_text(),
        "pyproject.toml": (
            '[project]\nname = "fixture"\nversion = "1"\n\n'
            '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        ),
        "uv.lock": "version = 1\n",
        "src/butlers/__init__.py": "",
    }
    for name, content in real.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text(content)
        added.append(name)
    for build in (*producer.builds(), producer.BASE):
        dockerfile = project / build.dockerfile
        dockerfile.write_bytes((ROOT / build.dockerfile).read_bytes())
        added.append(build.dockerfile)
        sources = producer.copied_sources(dockerfile.read_text())
        extra = [
            "scripts/runtime_clis/fetch_system_artifacts.py",
            "scripts/runtime_clis/runtime_artifacts.py",
            "deploy/runtime-clis/runtime-inputs.json",
            producer.ORCHESTRATOR,
            # Docs beside the manifests: no recipe may read them.
            "deploy/runtime-clis/README.md",
            "deploy/runtime-clis/image-contexts.md",
            *producer.FETCHED.values(),
            *(
                f"scripts/runtime_clis/{name}.py"
                for name in ("close_python_artifacts", "python_environment", "python_entrypoint")
            ),
        ]
        for source in (*sources, *extra):
            target = project / source.rstrip("/")
            if source.endswith("/"):
                target = target / "placeholder"
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(f"placeholder {source}\n")
            added.append(str(target.relative_to(project)))
    subprocess.run(["git", "add", "--", *added], cwd=project, check=True)
    return project


def built_producers(commands):
    names = []
    for argv, _cwd, _timeout in commands.calls:
        if argv[:3] == ["docker", "buildx", "build"]:
            output = argv[argv.index("--output") + 1]
            names.append(Path(output.split("dest=", 1)[1]).stem)
    return names


def run_cached(project, tmp_path, label, cache):
    commands = SyntheticCommands()
    result = producer.produce(
        project, tmp_path / f"work-{label}", tmp_path / f"output-{label}", commands, cache=cache
    )
    return commands, result


def test_every_real_producer_recipe_is_cacheable():
    for build in (*producer.builds(), producer.BASE):
        assert producer.copied_sources((ROOT / build.dockerfile).read_text())


@pytest.mark.parametrize(
    "recipe",
    [
        "FROM scratch\nADD https://example.invalid/x /x\n",
        "FROM scratch\nRUN --mount=target=/src cat /src/x\n",
        "FROM scratch\nRUN --mount=type=bind,source=x,target=/x cat /x\n",
        "FROM scratch\nRUN --mount=type=cache,target=/c true\n",
        'FROM scratch\nCOPY ["a", "/a"]\n',
        "FROM scratch\nCOPY scripts/*.py /s/\n",
        "FROM scratch\nCOPY <<EOF /x\nhello\nEOF\n",
    ],
)
def test_recipes_with_unfingerprintable_inputs_are_never_cached(recipe):
    assert producer.copied_sources(recipe) is None


def test_copy_sources_follow_continuations_and_skip_stage_copies():
    recipe = (
        "FROM python AS producer\n"
        "COPY --chmod=0644 a.py \\\n    b/ /dst/\n"
        "COPY --from=producer /x /y\n"
        "RUN --network=none --mount=from=ctx,source=debs,target=/i,readonly \\\n"
        "    --mount=type=tmpfs,target=/root true\n"
        "COPY ./c.json /c.json\n"
    )
    assert producer.copied_sources(recipe) == ["a.py", "b/", "c.json"]


def test_unchanged_inputs_reuse_every_context_without_docker(recipe_project, tmp_path, capsys):
    cache = tmp_path / "cache"
    first, _ = run_cached(recipe_project, tmp_path, "first", cache)
    assert sorted(built_producers(first)) == sorted(build.name for build in producer.builds())
    capsys.readouterr()
    second, result = run_cached(recipe_project, tmp_path, "second", cache)
    assert built_producers(second) == []
    assert result["status"] == "CLOSED_CONTEXTS"
    assert result["reused"] == [build.name for build in producer.builds()]
    for build in producer.builds():
        assert (tmp_path / "output-second" / build.name / "synthetic-output").read_text() == (
            tmp_path / "output-first" / build.name / "synthetic-output"
        ).read_text()
    # The closure still runs over the reused components.
    assert any("close" in argv for argv, _cwd, _timeout in second.calls)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    assert {line["producer"]: line["cache"] for line in lines if "producer" in line} == {
        build.name: "hit" for build in producer.builds()
    }


def test_changed_input_rebuilds_its_producer_and_every_consumer(recipe_project, tmp_path):
    cache = tmp_path / "cache"
    run_cached(recipe_project, tmp_path, "first", cache)
    # Only the Codex recipe reads this file; native consumes the Codex context.
    (recipe_project / "Dockerfile.codex-artifacts").write_text(
        (recipe_project / "Dockerfile.codex-artifacts").read_text() + "# changed\n"
    )
    second, result = run_cached(recipe_project, tmp_path, "second", cache)
    assert built_producers(second) == ["codex", "native"]
    assert "codex" not in result["reused"] and "native" not in result["reused"]
    third, _ = run_cached(recipe_project, tmp_path, "third", cache)
    assert built_producers(third) == []


def test_changed_build_argument_misses_and_its_consumer_follows(
    recipe_project, tmp_path, monkeypatch
):
    cache = tmp_path / "cache"
    run_cached(recipe_project, tmp_path, "first", cache)
    changed = tuple(
        producer.Build(b.name, b.dockerfile, b.contexts, ("VENDOR=other",))
        if b.name == "genai"
        else b
        for b in producer.builds()
    )
    monkeypatch.setattr(producer, "builds", lambda: changed)
    second, _ = run_cached(recipe_project, tmp_path, "second", cache)
    # Gemini mounts the rebuilt GenAI context, whose bytes differ from the cached one.
    assert built_producers(second) == ["genai", "gemini"]


def test_tampered_cache_entry_is_evicted_and_rebuilt(recipe_project, tmp_path):
    cache = tmp_path / "cache"
    run_cached(recipe_project, tmp_path, "first", cache)
    (entry,) = (cache / "go").iterdir()
    payload = entry / "context" / "synthetic-output"
    payload.unlink()  # break the hard link, then plant different bytes
    payload.write_text("tampered")
    second, _ = run_cached(recipe_project, tmp_path, "second", cache)
    assert built_producers(second) == ["go"]
    assert (tmp_path / "output-second/go/synthetic-output").read_text() != "tampered"
    (entry,) = (cache / "go").iterdir()
    assert (entry / "context/synthetic-output").read_text() != "tampered"


def test_cache_keeps_one_entry_per_producer(recipe_project, tmp_path):
    cache = tmp_path / "cache"
    run_cached(recipe_project, tmp_path, "first", cache)
    (recipe_project / "whatsapp-bridge/placeholder").write_text("changed\n")
    second, _ = run_cached(recipe_project, tmp_path, "second", cache)
    assert built_producers(second) == ["go"]
    assert all(len(list(entry.iterdir())) == 1 for entry in cache.iterdir())


def test_a_failed_run_keeps_the_producers_it_finished(recipe_project, tmp_path):
    cache = tmp_path / "cache"
    commands = SyntheticCommands(failure="python")
    with pytest.raises(RuntimeError):
        producer.produce(
            recipe_project, tmp_path / "work-f", tmp_path / "output-f", commands, cache=cache
        )
    second, _ = run_cached(recipe_project, tmp_path, "second", cache)
    assert built_producers(second) == ["python", "go"]


@pytest.mark.parametrize("where", ["project", "work", "output"])
def test_cache_must_be_disjoint_from_every_other_path(recipe_project, tmp_path, where):
    work, output = tmp_path / "work", tmp_path / "output"
    cache = {"project": recipe_project / "cache", "work": work / "cache", "output": output}[where]
    with pytest.raises(ValueError, match="disjoint"):
        producer.produce(recipe_project, work, output, SyntheticCommands(), cache=cache)


def test_buildx_output_streams_and_every_producer_reports_its_time(project, tmp_path, capsys):
    commands = SyntheticCommands()
    producer.produce(project, tmp_path / "work", tmp_path / "output", commands)
    assert len(commands.streamed) == 10
    assert all(argv[:3] == ["docker", "buildx", "build"] for argv in commands.streamed)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    summaries = [line for line in lines if "producer" in line]
    assert [line["producer"] for line in summaries] == [b.name for b in producer.builds()]
    assert all(line["cache"] == "off" and line["seconds"] >= 0 for line in summaries)


def test_commands_report_wall_time_and_stream_child_output(tmp_path, capfd):
    work = tmp_path / "work"
    work.mkdir()
    commands = producer.Commands(ROOT, work)
    code = "print('streamed child line')"
    commands.run([sys.executable, "-I", "-c", code], cwd=tmp_path, stream=True)
    out = capfd.readouterr().out
    assert "streamed child line" in out
    finished = [json.loads(line) for line in out.splitlines() if line.startswith("{")][-1]
    assert finished["command"] == 1 and finished["exit_code"] == 0
    assert finished["seconds"] >= 0


def test_a_streamed_command_logs_to_its_work_file_as_it_runs(tmp_path, capfd):
    work = tmp_path / "work"
    work.mkdir()
    commands = producer.Commands(ROOT, work)
    code = "print('streamed child line', flush=True)"
    assert commands.run([sys.executable, "-I", "-c", code], cwd=tmp_path, stream=True) == ""
    assert (work / "command-01.log").read_text() == "streamed child line\n"
    assert json.loads((work / "command-01.json").read_text())["completed"] is True
    assert "streamed child line" in capfd.readouterr().out


def test_the_echo_drains_output_written_just_before_exit(tmp_path, capfd):
    # The follower polls; the last bytes land between polls and must still reach stdout
    # before run() returns, so the next command's lines never interleave with this tail.
    work = tmp_path / "work"
    work.mkdir()
    commands = producer.Commands(ROOT, work)
    code = (
        "import sys,time; print('first', flush=True); time.sleep(0.5); "
        "sys.stdout.write('final tail bytes\\n'); sys.stdout.flush()"
    )
    commands.run([sys.executable, "-I", "-c", code], cwd=tmp_path, stream=True)
    out = capfd.readouterr().out
    assert "final tail bytes" in out
    lines = out.splitlines()
    assert lines.index("final tail bytes") < len(lines) - 1
    assert json.loads(lines[-1])["exit_code"] == 0


def test_the_echo_drains_a_tail_written_while_it_sleeps(tmp_path, capfd):
    # Bytes written after the follower's last poll must still be echoed before the
    # block exits: the exit joins the follower and the follower reads once more.
    log = tmp_path / "command-01.log"
    log.write_bytes(b"")
    with producer._echo(log, interval=1.0):
        time.sleep(0.2)  # the follower has polled an empty log and is now sleeping
        log.write_bytes("written between polls \u2713\n".encode())
    assert capfd.readouterr().out == "written between polls \u2713\n"


def test_a_build_killed_at_its_deadline_still_leaves_its_log(tmp_path, capfd):
    # bu-kiuh8v.25: a captured build lost all output when its deadline SIGKILLed it.
    work = tmp_path / "work"
    work.mkdir()
    commands = producer.Commands(ROOT, work)
    code = "import time; print('step 3/9 still downloading', flush=True); time.sleep(60)"
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        commands.run([sys.executable, "-I", "-c", code], cwd=tmp_path, timeout=2, stream=True)
    assert time.monotonic() - started < 30
    assert "step 3/9 still downloading" in (work / "command-01.log").read_text()
    receipt = json.loads((work / "command-01.json").read_text())
    assert receipt["completed"] is False and receipt["timed_out"] == 2
    out = capfd.readouterr().out
    assert "step 3/9 still downloading" in out
    assert json.loads(out.splitlines()[-1])["timed_out"] == 2


def test_the_python_build_deadline_covers_the_python_producers_own_bounds():
    # bu-kiuh8v.25: the flat 10800s cap sat below the producer's 4 x 1800s profiles plus
    # its seed. The deadline is derived from the bounds the producer itself declares.
    path = ROOT / "scripts/runtime_clis/produce_python_artifacts.py"
    spec = importlib.util.spec_from_file_location("_test_python_bounds", path)
    assert spec is not None and spec.loader is not None
    python_producer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(python_producer)
    bounds = python_producer.command_bounds()
    assert bounds["offline-verify"] >= len(python_producer.PROFILES) * 1800
    python = next(build for build in producer.builds() if build.name == "python")
    deadline = producer.build_timeout(python)
    assert deadline >= sum(bounds.values()) + producer.PYTHON_UNBOUNDED_ALLOWANCE
    # Pinned: 4515 seed + 7215 offline, plus the hour of downloads and export no bound covers.
    assert deadline >= 11730 + 3600
    assert deadline > producer.BUILD_SECONDS
    others = [build for build in producer.builds() if build.name != "python"]
    assert {producer.build_timeout(build) for build in others} == {producer.BUILD_SECONDS}


def test_the_python_build_deadline_follows_a_raised_producer_bound(monkeypatch):
    python = next(build for build in producer.builds() if build.name == "python")
    before = producer.build_timeout(python)
    raised = {"public-seed": 9000, "offline-verify": 20000}
    monkeypatch.setattr(producer, "python_command_bounds", lambda: raised)
    assert producer.build_timeout(python) == 29000 + producer.PYTHON_UNBOUNDED_ALLOWANCE
    assert producer.build_timeout(python) > before


def test_the_command_line_passes_the_cache_directory(monkeypatch, tmp_path):
    seen = {}

    def fake_produce(
        project, work, output, commands=None, *, prune_build_cache=False, cache=None, only=None
    ):
        seen["cache"] = cache
        return {}

    monkeypatch.setattr(producer, "produce", fake_produce)
    argv = ["produce_image_contexts.py", "--cache", str(tmp_path / "cache")]
    for name in ("project", "work", "output"):
        argv += ["--" + name, str(tmp_path / name)]
    monkeypatch.setattr(sys, "argv", argv)
    producer.main()
    assert seen == {"cache": tmp_path / "cache"}


# Faster dev redeploys (bu-pduw8b): Python keyed on its dependencies, input-addressed plan
# keys for skipping a known base image, and partial runs for the application contexts.


def edit(project, name, suffix="# changed\n"):
    (project / name).write_text((project / name).read_text() + suffix)


def test_package_source_changes_reuse_the_python_context(recipe_project, tmp_path):
    cache = tmp_path / "cache"
    run_cached(recipe_project, tmp_path, "first", cache)
    edit(recipe_project, "src/butlers/__init__.py")
    second, _ = run_cached(recipe_project, tmp_path, "second", cache)
    assert built_producers(second) == []


def test_a_changed_lock_rebuilds_only_the_python_context(recipe_project, tmp_path):
    cache = tmp_path / "cache"
    run_cached(recipe_project, tmp_path, "first", cache)
    edit(recipe_project, "uv.lock")
    second, _ = run_cached(recipe_project, tmp_path, "second", cache)
    assert built_producers(second) == ["python"]


def plan_after(project, name=None):
    if name is not None:
        edit(project, name)
    return producer.plan(project)


def changed_keys(before, after):
    names = {
        name
        for name in before["producers"]
        if before["producers"][name] != after["producers"][name]
    }
    return names | ({"base"} if before["base"] != after["base"] else set())


def test_plan_is_stable_and_reads_no_context(recipe_project):
    first = producer.plan(recipe_project)
    assert first == producer.plan(recipe_project)
    assert set(first["producers"]) == {build.name for build in producer.builds()}
    assert re.fullmatch(r"[0-9a-f]{64}", first["base"])


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("src/butlers/__init__.py", set()),
        ("uv.lock", {"python"}),
        ("whatsapp-bridge/placeholder", {"go"}),
        ("Dockerfile.codex-artifacts", {"codex", "native", "base"}),
        # Every npm, Gemini and OpenCode recipe reads the runtime manifest.
        (
            "deploy/runtime-clis/runtime-inputs.json",
            {
                "toolchains",
                "google-auth",
                "genai",
                "plugin",
                "gemini",
                "opencode",
                "native",
                "base",
            },
        ),
        ("Dockerfile.base", {"base"}),
        ("deploy/runtime-clis/README.md", set()),
        ("deploy/runtime-clis/image-contexts.md", set()),
        # Fetch flags and the closure's component mapping live in the orchestrator.
        ("scripts/runtime_clis/produce_image_contexts.py", {"base"}),
        ("deploy/runtime-clis/codex/compiler-inputs.json", None),
    ],
)
def test_plan_keys_follow_exactly_what_each_recipe_reads(recipe_project, name, expected):
    before = producer.plan(recipe_project)
    after = plan_after(recipe_project, name)
    if expected is None:
        # The fetched compiler context feeds Codex, the npm SDKs and everything after them.
        expected = {"codex", "google-auth", "genai", "gemini", "opencode", "native", "base"}
    assert changed_keys(before, after) == expected


def test_plan_matches_the_content_fingerprint_of_a_producer_without_contexts(
    recipe_project, tmp_path
):
    cache = tmp_path / "cache"
    run_cached(recipe_project, tmp_path, "first", cache)
    keys = producer.plan(recipe_project)["producers"]
    for name in ("toolchains", "go"):
        (entry,) = (cache / name).iterdir()
        assert entry.name == keys[name]


def test_only_builds_the_named_producers_without_fetch_snapshot_or_closure(
    recipe_project, tmp_path
):
    commands = SyntheticCommands()
    result = producer.produce(
        recipe_project,
        tmp_path / "work",
        tmp_path / "output",
        commands,
        only=frozenset({"python", "go"}),
    )
    assert built_producers(commands) == ["python", "go"]
    argvs = [" ".join(map(str, argv)) for argv, _cwd, _timeout in commands.calls]
    assert not any("fetch_system_artifacts.py" in argv for argv in argvs)
    assert not any("runtime_artifacts.py" in argv for argv in argvs)
    assert any("--phase snapshot" in argv for argv in argvs)
    assert result["status"] == "PARTIAL_CONTEXTS"
    assert result["producers"] == ["python", "go"]
    output = tmp_path / "output"
    assert sorted(p.name for p in output.iterdir()) == [
        "go",
        "python",
        "python-source",
        "source-inputs.json",
        "verification.json",
    ]


def test_only_go_skips_the_python_snapshot(recipe_project, tmp_path):
    commands = SyntheticCommands()
    producer.produce(
        recipe_project, tmp_path / "work", tmp_path / "output", commands, only=frozenset({"go"})
    )
    argvs = [" ".join(map(str, argv)) for argv, _cwd, _timeout in commands.calls]
    assert built_producers(commands) == ["go"]
    assert not any("--phase snapshot" in argv for argv in argvs)


@pytest.mark.parametrize("only", [{"gemini"}, {"native", "codex"}, {"nope"}, set()])
def test_only_refuses_unknown_names_or_a_missing_producer_dependency(project, tmp_path, only):
    with pytest.raises(ValueError, match="--only"):
        producer.produce(
            project,
            tmp_path / "work",
            tmp_path / "output",
            SyntheticCommands(),
            only=frozenset(only),
        )
    assert not (tmp_path / "work").exists()


def test_the_command_line_prints_the_plan_without_work_or_output(
    recipe_project, monkeypatch, capsys
):
    monkeypatch.setattr(
        sys, "argv", ["produce_image_contexts.py", "--plan", "--project", str(recipe_project)]
    )
    producer.main()
    assert json.loads(capsys.readouterr().out) == producer.plan(recipe_project)


def test_the_command_line_passes_only(monkeypatch, tmp_path):
    seen = {}

    def fake_produce(project, work, output, commands=None, **options):
        seen.update(options)
        return {}

    monkeypatch.setattr(producer, "produce", fake_produce)
    argv = ["produce_image_contexts.py", "--only", "python,go"]
    for name in ("project", "work", "output"):
        argv += ["--" + name, str(tmp_path / name)]
    monkeypatch.setattr(sys, "argv", argv)
    producer.main()
    assert seen["only"] == frozenset({"python", "go"})


def _serial_tree_digest(root: Path) -> str:
    import hashlib
    import stat

    entries = hashlib.sha256()
    for directory, names, files in os.walk(root):
        names.sort()
        for name in sorted(names + files):
            path = Path(directory) / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                kind, value = "link", os.readlink(path)
            elif stat.S_ISDIR(info.st_mode):
                kind, value = "dir", ""
            else:
                kind, value = "file", hashlib.sha256(path.read_bytes()).hexdigest()
            entry = [path.relative_to(root).as_posix(), kind, stat.S_IMODE(info.st_mode), value]
            entries.update(json.dumps(entry).encode() + b"\n")
    return entries.hexdigest()


def test_parallel_tree_digest_equals_the_serial_walk(tmp_path):
    root = tmp_path / "context"
    for index in range(40):
        path = root / f"d{index % 5}" / f"sub{index % 3}" / f"f{index}.bin"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(os.urandom(index * 997))
    (root / "d1" / "exec").write_bytes(b"#!/bin/sh\n")
    (root / "d1" / "exec").chmod(0o755)
    (root / "d2" / "link").symlink_to("../d1/exec")
    (root / "empty").mkdir()
    assert producer.tree_digest(root) == _serial_tree_digest(root)
    (root / "d0" / "sub0" / "f0.bin").write_bytes(b"changed")
    assert producer.tree_digest(root) == _serial_tree_digest(root)
