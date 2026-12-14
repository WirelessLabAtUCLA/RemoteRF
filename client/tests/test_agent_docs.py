"""`remoterf guide|api|example|skill` and the pure guide()/example_script()."""

import ast
import json
import re
import sys
import types
from pathlib import Path

import pytest

from remoterf import agent_docs, mcp_server, ops
from remoterf.agent_docs import RECIPES, example_script, guide, main

_TX = re.compile(r"\btx\b|tx_|_tx|transmit|send_waveform|dds")
_TX_SCHEDULE = re.compile(r"\b[tl][0-7]:")


def _body_without_docstring(code: str) -> str:
    tree = ast.parse(code)
    assert tree.body and isinstance(tree.body[0], ast.Expr) and isinstance(tree.body[0].value, ast.Constant)
    return "\n".join(code.splitlines()[tree.body[0].end_lineno:])


def test_guide_topics_and_sections():
    whole = guide()
    assert whole["topic"] is None and whole["topics"] == [
        "workflow", "tokens", "cli", "python", "mcp", "sidecar", "safety", "errors",
    ]
    for topic in whole["topics"]:
        part = guide(topic.upper())
        assert part["topic"] == topic and part["text"].startswith(f"## {topic}\n") and part["text"] in whole["text"]
    with pytest.raises(ops.RemoteRFOpsError) as exc:
        guide("nope")
    assert exc.value.exit_code == 2


def test_guide_covers_every_exit_code_and_mcp_tool():
    errors, mcp = guide("errors")["text"], guide("mcp")["text"]
    assert all(code in errors for code in ops.EXIT_CODES)
    tools = json.loads((agent_docs.GUIDE_PATH.parent / "mcp_tools.json").read_text())["tools"]
    assert all(f"`{t['name']}`" in mcp for t in tools)


def test_guide_sidecar_section_and_cross_references():
    sidecar = guide("sidecar")["text"]
    for token in (
        "org.remoterf.pluto_fastslot",
        "slotted",
        "closed_loop",
        "+SIDECAR",
        "no_schema_v2",
        "start_at_unix_ms",
        "slot_period_us",
        "action_timeout_s",
        "FastLock",
        "rx_samples",
        "tx_offset_us",
        "127.0.0.1",
        "late_skip",
        "overrun",
        "missed_decision",
        "app.stop()",
        "explicit approval",
        "calibration energy",
        "0.75 s",
        "park frequency",
        "park_tx_lo",
    ):
        assert token in sidecar, f"missing {token!r} in sidecar guide"
    assert "~0.75 s at the first channel," not in sidecar
    assert "Pluto_00@ucla" in sidecar and "Pluto_05@ucla" not in sidecar
    blocks = re.findall(r"```python\n(.*?)```", sidecar, re.S)
    assert len(blocks) == 2
    for idx, block in enumerate(blocks):
        compile(block, f"sidecar_block_{idx}.py", "exec")
        assert "app.stop()" in block and "finally:" in block
    assert "sidecar" in guide("workflow")["text"]
    assert "sidecar" in guide("python")["text"]
    assert "sidecar" in guide("mcp")["text"]
    assert "sidecar" in guide("safety")["text"]


@pytest.mark.parametrize("recipe", RECIPES)
@pytest.mark.parametrize("device_type,class_name,import_line,ctor", [
    ("pluto", "adi.Pluto", "from remoterf.drivers.adalm_pluto import adi", "sdr = adi.Pluto(token=TOKEN)"),
    ("usrp", "uhd.usrp.MultiUSRP", "from remoterf.drivers.usrp import uhd", "sdr = uhd.usrp.MultiUSRP(token=TOKEN)"),
    ("hackrf", "HackRF", "from remoterf.drivers.hackrf import HackRF", "sdr = HackRF(token=TOKEN)"),
    ("acme_scope", None, "from remoterf.drivers.acme_scope import AcmeScope", "sdr = AcmeScope(token=TOKEN)"),
])
def test_examples_compile_receive_only(device_type, class_name, import_line, ctor, recipe):
    ex = example_script(device_type, class_name, "Dev'\n1@ucla", recipe, token_ref="42")
    code = ex["code"]
    compile(code, ex["filename"], "exec")
    assert import_line in code and ctor in code and "finally:" in code
    assert """os.environ.get("REMOTERF_TOKEN", "Dev'\\n1@ucla")""" in code
    assert not _TX.search(_body_without_docstring(code).lower())
    assert ("ensure_driver(token=TOKEN)" in code) == (device_type not in ("pluto", "usrp"))
    assert ex["filename"].endswith(".py") and "REMOTERF_TOKEN" in ex["run_instructions"]


def test_a_lab_driver_with_the_pluto_api_gets_a_receive_recipe():
    pluto_api = ["sample_rate", "rx_lo", "rx_buffer_size", "rx", "tx"]
    ex = example_script("adalm_pluto_mimo_ykush", "PlutoMIMO", "host1-pluto-1@ucla", "rx_once", methods=pluto_api)
    assert ex["filename"] == "adalm_pluto_mimo_ykush_rx_once.py" and "samples = sdr.rx()" in ex["code"]
    assert not _TX.search(ex["code"].lower())
    assert example_script("adalm_pluto_mimo_ykush", "PlutoMIMO", "A@b", "rx_once")["filename"].endswith("_connect.py")


def test_example_rejects_lab_text_that_is_not_python():
    with pytest.raises(ValueError):
        example_script("x; import os", None, "A@b", "connect")
    with pytest.raises(ValueError):
        example_script("scope", "Scope()\nimport os", "A@b", "connect")
    with pytest.raises(ValueError):
        example_script("scope", "Scope", "A@b", "connect", import_line="import os")
    with pytest.raises(ValueError):
        example_script("pluto", None, "A@b", "tx_tone")


def test_skill_install_claude_and_marked_blocks(isolated_home, tmp_path, capsys):
    assert main(["skill", "install"]) == 0
    skill = (isolated_home / ".claude/skills/remoterf/SKILL.md").read_text()
    assert skill.startswith("---\nname: remoterf\ndescription: ") and guide()["text"] in skill

    project = tmp_path / "proj"
    project.mkdir()
    (project / "AGENTS.md").write_text("# Mine\nkeep me\n")
    assert main(["skill", "install", "--agents-md", "--gemini", "--dir", str(project)]) == 0
    assert main(["skill", "install", "--agents-md", "--dir", str(project)]) == 0
    agents = (project / "AGENTS.md").read_text()
    assert agents.startswith("# Mine\nkeep me\n\n<!-- remoterf:begin -->") and agents.count("remoterf:begin") == 1
    assert "## safety" in (project / "GEMINI.md").read_text()
    out = capsys.readouterr().out
    assert str(project / "AGENTS.md") in out and "unchanged" in out

    assert main(["skill", "install", "--codex"]) == 0
    assert (isolated_home / ".codex/AGENTS.md").read_text().startswith("<!-- remoterf:begin -->")

    skill_path = isolated_home / ".claude/skills/remoterf/SKILL.md"
    skill_path.write_text("my edits")
    assert main(["skill", "install"]) == 0
    assert skill_path.with_name("SKILL.md.bak").read_text() == "my edits"
    orphan = project / "AGENTS.md"
    orphan.write_text("<!-- remoterf:begin -->\nmine, no end marker\n")
    assert main(["skill", "install", "--agents-md", "--dir", str(project)]) == 1
    assert orphan.read_text() == "<!-- remoterf:begin -->\nmine, no end marker\n"


_API = {"handle": "Pluto_00@ucla", "device_type": "pluto", "class_name": "adi.Pluto",
        "import_line": "from remoterf.drivers.adalm_pluto import adi", "constructor": 'sdr = adi.Pluto(token="Pluto_00@ucla")',
        "schema_version": "1.0", "methods": [{"name": "rx_lo", "kind": "getter", "doc": "RX LO in Hz."}], "notes": []}


def test_api_and_example_commands(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(ops, "saved_session", lambda: "session")
    monkeypatch.setattr(ops, "device_api", lambda s, h: dict(_API, handle=h))
    assert main(["api", "Pluto_00@ucla", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["handle"] == "Pluto_00@ucla"
    assert main(["api", "Pluto_00@ucla"]) == 0
    assert "rx_lo  RX LO in Hz." in capsys.readouterr().out

    out = tmp_path / "rx.py"
    assert main(["example", "Pluto_00@ucla", "--recipe", "rx_spectrum", "-o", str(out)]) == 0
    compile(out.read_text(), str(out), "exec")
    captured = capsys.readouterr()
    assert captured.out == "" and f"python {out}" in captured.err


def test_api_error_is_json_with_exit_code(monkeypatch, capsys):
    def no_login():
        raise ops.RemoteRFOpsError("not_logged_in")

    monkeypatch.setattr(ops, "saved_session", no_login)
    assert main(["api", "Pluto_00@ucla", "--json"]) == 3
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "not_logged_in"
    assert main(["guide", "nope"]) == 2
    capsys.readouterr()
    assert main(["api", "--json"]) == 2  # a usage error is JSON too
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "usage"


def test_api_text_strips_terminal_escapes(monkeypatch, capsys):
    monkeypatch.setattr(ops, "saved_session", lambda: "session")
    evil = dict(_API, methods=[{"name": "rx_lo", "kind": "getter", "doc": "RX\x1b]52;c;aGk=\x07 LO"}])
    monkeypatch.setattr(ops, "device_api", lambda s, h: evil)
    assert main(["api", "Pluto_00@ucla"]) == 0
    assert "\x1b" not in capsys.readouterr().out


@pytest.mark.parametrize("device_type", ["pluto", "adalm_pluto"])
def test_sidecar_recipes_render_and_execute_receive_only(device_type, monkeypatch, capsys):
    for recipe in ("sidecar_health", "sidecar_rx_slots"):
        ex = example_script(device_type, "Pluto", "Pluto_00@ucla", recipe, token_ref="99")
        code = ex["code"]
        compile(code, ex["filename"], "exec")
        assert ex["filename"] == f"{device_type}_{recipe}.py"
        assert "from remoterf.drivers.adalm_pluto import adi" in code
        assert "from remoterf.integrations import App" in code
        assert '"org.remoterf.pluto_fastslot"' in code and '"slotted"' in code
        assert "app.start()" in code and "app.stop()" in code and "app.close()" in code
        assert not _TX.search(_body_without_docstring(code).lower())
        assert not _TX_SCHEDULE.search(code)
        docstring = ast.get_docstring(ast.parse(code)) or ""
        assert "calibration energy" in docstring and "0.75 s" in docstring and "approval" in docstring
        assert "park frequency" in docstring and "~0.75 s at the first channel," not in docstring
        assert "reservation 99" in ex["run_instructions"] and "+SIDECAR" in ex["run_instructions"]
        assert "calibration energy" in ex["run_instructions"] and "approval" in ex["run_instructions"]
        assert "park frequency" in ex["run_instructions"] and "~0.75 s at the first channel," not in ex["run_instructions"]

        events = []

        class FakePluto:
            def __init__(self, *, token):
                events.append(("pluto", token))
                self.token = token

        class FakeApp:
            def __init__(self, radio, integration_id, profile, **cfg):
                events.append(("app_init", integration_id, profile, cfg))
                self.cfg = cfg

            def start(self):
                events.append(("start",))

            def call(self, action, **params):
                events.append(("call", action, params))
                if action == "health":
                    return {"ready": True, "worker_alive": True, "fastlock": True}
                return {"ok": True, "slots": 4, "fastlock": True, "artifacts": ["run-0001.csv"]}

            def fetch(self, name):
                events.append(("fetch", name))
                return (
                    "slot,start_us,kind,channel,waveform,energy_dbfs,detect_peak,detect_offset,detect_waveform,retune_us,overrun,reason\n"
                    "0,0.0,rx,0,,-52.0,,,,0.0,0,\n"
                    "1,10000.0,rx,1,,-48.0,,,,50.0,0,\n"
                    "2,20000.0,idle,,,,,,,0.0,1,late_skip\n"
                ).encode("utf-8")

            def stop(self):
                events.append(("stop",))

            def close(self):
                events.append(("close",))

        fake_adi_mod = types.ModuleType("remoterf.drivers.adalm_pluto")
        fake_adi_mod.adi = types.SimpleNamespace(Pluto=FakePluto)
        fake_int_mod = types.ModuleType("remoterf.integrations")
        fake_int_mod.App = FakeApp
        monkeypatch.setitem(sys.modules, "remoterf.drivers.adalm_pluto", fake_adi_mod)
        monkeypatch.setitem(sys.modules, "remoterf.integrations", fake_int_mod)
        monkeypatch.delenv("REMOTERF_TOKEN", raising=False)

        exec(compile(code, ex["filename"], "exec"), {})
        out = capsys.readouterr().out
        assert events[0] == ("pluto", "Pluto_00@ucla")
        assert events[1][0:3] == ("app_init", "org.remoterf.pluto_fastslot", "slotted")
        assert events[-2:] == [("stop",), ("close",)]
        if recipe == "sidecar_health":
            assert ("call", "health", {}) in events
            assert "fastlock" in out
        else:
            assert ("call", "run", {}) in events
            assert ("fetch", "run-0001.csv") in events
            assert events.index(("fetch", "run-0001.csv")) < events.index(("stop",))
            assert "artifact=run-0001.csv" in out and "late_skips=1" in out
            assert "ch0 (915 MHz)" in out and "ch1 (916 MHz)" in out


@pytest.mark.parametrize("device_type", ["usrp", "hackrf", "adalm_pluto_mimo", "acme_scope"])
@pytest.mark.parametrize("recipe", ["sidecar_health", "sidecar_rx_slots"])
def test_sidecar_recipes_fall_back_on_non_pluto(device_type, recipe):
    ex = example_script(device_type, None, "Dev_0@ucla", recipe)
    compile(ex["code"], ex["filename"], "exec")
    assert ex["filename"] == f"{device_type}_connect.py"
    assert "org.remoterf.pluto_fastslot" in ex["run_instructions"]
    assert "App(" not in ex["code"]
    assert not _TX.search(ex["code"].lower())


def test_mcp_catalogue_and_server_consistency_without_mcp_extra():
    catalogue = {spec["name"]: spec for spec in mcp_server.tool_catalogue()}
    assert "sidecar" in mcp_server._INSTRUCTIONS
    assert "calibration energy" in mcp_server._INSTRUCTIONS and "approval" in mcp_server._INSTRUCTIONS
    assert "park frequency" in mcp_server._INSTRUCTIONS and "~0.75 s at the first channel," not in mcp_server._INSTRUCTIONS

    ex_spec = catalogue["remoterf_example_script"]
    recipe_prop = ex_spec["input_schema"]["properties"]["recipe"]
    assert recipe_prop["enum"] == list(RECIPES)
    for name in RECIPES:
        assert name in ex_spec["description"]
    assert "receive-only" in ex_spec["description"].lower()
    assert "calibration energy" in ex_spec["description"] and "approval" in ex_spec["description"]
    assert "park frequency" in ex_spec["description"] and "~0.75 s at the first channel," not in ex_spec["description"]
    assert "calibration energy" in recipe_prop["description"] and "approval" in recipe_prop["description"]

    api_desc = catalogue["remoterf_device_api"]["description"]
    assert "org.remoterf.pluto_fastslot" in api_desc
    assert "App(" in api_desc and ".start()" in api_desc and "no_schema_v2" in api_desc

    topics = guide()["topics"]
    guide_topic_desc = catalogue["remoterf_guide"]["input_schema"]["properties"]["topic"]["description"]
    for topic in topics:
        assert topic in guide_topic_desc

    # Inspect build_server() handlers in mcp_server.py AST so shape and Literal drift is caught
    # even when the optional `mcp` extra is not installed.
    src = Path(mcp_server.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    build_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "build_server")
    handlers = {n.name: n for n in build_fn.body if isinstance(n, ast.FunctionDef) and n.name.startswith("remoterf_")}
    assert set(handlers) == set(catalogue)

    for name, spec in catalogue.items():
        fn = handlers[name]
        args = fn.args.args
        n_req = len(args) - len(fn.args.defaults)
        req_params = sorted(
            ("from" if a.arg == "from_" else a.arg) for a in args[:n_req]
        )
        assert req_params == sorted(spec["input_schema"].get("required", []))
        param_names = {("from" if a.arg == "from_" else a.arg) for a in args}
        assert param_names == set(spec["input_schema"]["properties"])

    ex_fn = handlers["remoterf_example_script"]
    recipe_arg = next(a for a in ex_fn.args.args if a.arg == "recipe")
    assert isinstance(recipe_arg.annotation, ast.Subscript)
    assert isinstance(recipe_arg.annotation.value, ast.Name) and recipe_arg.annotation.value.id == "Literal"
    lit_vals = [elt.value for elt in recipe_arg.annotation.slice.elts]
    assert lit_vals == list(RECIPES) == recipe_prop["enum"]
    for topic in topics:
        assert topic in src
