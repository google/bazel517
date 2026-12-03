# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

from collections.abc import Mapping
import json
import pathlib
import subprocess
import sys
import textwrap
from typing import Any
import zipfile

import pytest

import bazel517
import conftest


def test_get_requires_for_build_editable() -> None:
    assert bazel517.get_requires_for_build_editable() == []
    assert bazel517.get_requires_for_build_editable(None) == []


def test_build_editable_as_installed(
    project_dir: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    subtests: pytest.Subtests,
) -> None:
    monkeypatch.chdir(project_dir)

    edit_out = tmp_path / "editable"
    edit_name = bazel517.build_editable(str(edit_out))
    edit_path = edit_out / edit_name
    site_edit = tmp_path / "site_edit"
    with zipfile.ZipFile(edit_path) as zf:
        names = set(zf.namelist())
        assert "_editable_mypkg.pth" in names
        assert "_editable_mypkg.py" in names
        assert "mypkg/_generated.py" in names
        assert "mypkg/_ext.so" in names
        assert "mypkg/data.json" in names
        assert "mypkg/__init__.py" not in names
        zf.extractall(site_edit)

    # Unpack the editable wheel into `site_edit` and run an isolated interpreter
    # (`-I`) via `site.addsitedir` so `_editable_mypkg.pth` installs the finder
    # hook automatically. Importing `mypkg` must merge `mypkg.__path__` across:
    #   1. Live workspace `.py` sources (`src/mypkg/__init__.py` in `project_dir`)
    #   2. Bazel-generated `.py` outputs (`mypkg/_generated.py` in `site_edit`)
    #   3. Bazel-built C extensions (`mypkg/_ext.{so,pyd}` in `site_edit`, checked
    #      via `find_spec` because `fake_bazel` writes placeholder binary bytes)
    check_script = textwrap.dedent(
        f"""\
        import importlib.util
        import json
        import pathlib
        import site

        site.addsitedir({str(site_edit)!r})
        import mypkg
        import mypkg._generated

        ext_spec = importlib.util.find_spec("mypkg._ext")
        assert ext_spec is not None and ext_spec.origin is not None
        print(
            json.dumps(
                {{
                    "init_x": mypkg.X,
                    "init_file": str(pathlib.Path(mypkg.__file__).resolve()),
                    "generated_flag": mypkg._generated.GENERATED,
                    "generated_file": str(
                        pathlib.Path(mypkg._generated.__file__).resolve()
                    ),
                    "ext_origin": str(pathlib.Path(ext_spec.origin).resolve()),
                }}
            )
        )
        """
    )
    expected_ext = "_ext.pyd" if sys.platform == "win32" else "_ext.so"
    expected_ext_path = str((site_edit / "mypkg" / expected_ext).resolve())

    with subtests.test("initial import merges workspace sources and built artifacts"):
        res1 = subprocess.run(
            [sys.executable, "-I", "-c", check_script],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        )
        info1 = json.loads(res1.stdout.strip())
        assert info1["init_x"] == 42
        assert info1["init_file"] == str(
            (project_dir / "src" / "mypkg" / "__init__.py").resolve()
        )
        assert isinstance(info1["generated_flag"], bool)
        assert info1["generated_flag"]
        assert info1["generated_file"] == str(
            (site_edit / "mypkg" / "_generated.py").resolve()
        )
        assert info1["ext_origin"] == expected_ext_path

    with subtests.test("live workspace edit takes effect without rebuild"):
        (project_dir / "src" / "mypkg" / "__init__.py").write_text(
            "from . import _generated\nX = 99\n",
            encoding="utf-8",
        )
        res2 = subprocess.run(
            [sys.executable, "-I", "-c", check_script],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        )
        info2 = json.loads(res2.stdout.strip())
        assert info2["init_x"] == 99
        assert isinstance(info2["generated_flag"], bool)
        assert info2["generated_flag"]
        assert info2["ext_origin"] == expected_ext_path


def test_build_editable_bep_canonical_flags_and_edge_cases(
    project_dir: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bazel_factory: conftest.FakeBazelFactory,
) -> None:
    monkeypatch.chdir(project_dir)
    abs_inputs = (
        project_dir
        / "bazel-out"
        / "k8-opt"
        / "bin"
        / "ci"
        / "wheel"
        / "mypkg_wheel_target_wrapped_inputs.txt"
    )
    canonical_event = {
        "id": {"structuredCommandLine": {"commandLineLabel": "canonical"}},
        "structuredCommandLine": {
            "commandLineLabel": "canonical",
            "sections": [
                {"sectionLabel": "executable", "chunkList": {"chunk": ["bazel"]}},
                {
                    "sectionLabel": "command options",
                    "optionList": {
                        "option": [
                            {
                                "combinedForm": "--client_env=FOO=BAR",
                                "optionName": "client_env",
                                "metadataTags": ["HIDDEN"],
                                "source": "options generated by bazel launcher",
                            },
                            {
                                "combinedForm": "--flag_alias=x=y",
                                "optionName": "flag_alias",
                                "metadataTags": ["NON_CONFIGURABLE"],
                                "source": "module resolution",
                            },
                            {
                                "combinedForm": "--config=wheel_common",
                                "optionName": "config",
                                "source": "command line options",
                            },
                            {
                                "combinedForm": "--build_event_json_file=/tmp/bep.json",
                                "optionName": "build_event_json_file",
                                "source": "command line options",
                            },
                            {
                                "combinedForm": "--cxxopt=-std=c++17",
                                "optionName": "cxxopt",
                                "source": "/path/to/.bazelrc",
                            },
                            {
                                "combinedForm": "-c opt",
                                "optionName": "compilation_mode",
                                "source": "command line options",
                            },
                            {
                                "combinedForm": "--define=from_cfg=1",
                                "optionName": "define",
                                "source": "expanded from --config=wheel_common",
                            },
                            {
                                "combinedForm": "--//:wheel_build=true",
                                "optionName": "//:wheel_build",
                            },
                        ]
                    },
                },
            ],
        },
    }
    abs_whl = (
        project_dir
        / "bazel-out"
        / "k8-opt"
        / "bin"
        / "ci"
        / "wheel"
        / "mypkg-0.1.0-cp313-cp313-linux_x86_64.whl"
    )
    files_event = {
        "id": {"namedSet": {"id": "0"}},
        "namedSetOfFiles": {
            "files": [
                {},
                {
                    "name": "other.txt",
                    "pathPrefix": ["bazel-out", "k8-opt", "bin", "ci", "wheel"],
                },
                {
                    "name": "mypkg-0.1.0-cp313-cp313-linux_x86_64.whl",
                    "pathPrefix": ["bazel-out", "k8-opt", "bin", "ci", "wheel"],
                },
                {
                    "name": str(abs_whl),
                },
            ]
        },
    }

    log_file = tmp_path / "bazel_invocations.jsonl"
    log_file.unlink(missing_ok=True)

    fake_bazel_factory(
        tmp_path,
        project_dir,
        bep_lines=["", json.dumps(canonical_event), json.dumps(files_event)],
        include_dir_entry=True,
        include_record=True,
        aquery_actions=[
            {"mnemonic": "PyWheel", "arguments": []},
            {
                "mnemonic": "PyWheel",
                "arguments": [
                    "wheelmaker",
                    "--strip_path_prefix=src",
                    "--input_file_list",
                    str(abs_inputs),
                    "--input_file",
                    "root_mod.py;root_mod.py",
                    "--input_file",
                    "src/mypkg/data.json;src/mypkg/data.json",
                    "--input_file",
                    "invalid_entry_without_semicolon",
                    "--input_file",
                    "external/foo/bar.py;external/foo/bar.py",
                    "--input_file",
                    "src/mypkg/missing.py;src/mypkg/missing.py",
                    "--input_file",
                    "completely/different.py;src/mypkg/__init__.py",
                ],
            },
        ],
        extra_input_lines=["   "],
    )

    edit_out = tmp_path / "editable_edge"
    edit_name = bazel517.build_editable(str(edit_out))
    with zipfile.ZipFile(edit_out / edit_name) as zf:
        names = set(zf.namelist())
        assert "mypkg-0.1.0.dist-info/RECORD" in names
        pth_lines = zf.read("_editable_mypkg.pth").decode("utf-8").splitlines()
        assert pth_lines == [
            str(project_dir.resolve()),
            str((project_dir / "src").resolve()),
            "import _editable_mypkg; _editable_mypkg.install()",
        ]

    invocations = [
        json.loads(line)
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [inv["cmd"] for inv in invocations] == ["build", "aquery"]
    aquery_args = invocations[1]["args"]
    assert "--config=editable" not in aquery_args
    assert "--define=from_cfg=1" in aquery_args
    assert "--//:wheel_build=true" in aquery_args


def test_build_editable_bep_preserves_literal_option_values(
    project_dir: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bazel_factory: conftest.FakeBazelFactory,
) -> None:
    monkeypatch.chdir(project_dir)
    out_whl = (
        project_dir
        / "bazel-out"
        / "k8-opt"
        / "bin"
        / "ci"
        / "wheel"
        / "mypkg-0.1.0-cp313-cp313-linux_x86_64.whl"
    )
    canonical_event = {
        "id": {"structuredCommandLine": {"commandLineLabel": "canonical"}},
        "structuredCommandLine": {
            "commandLineLabel": "canonical",
            "sections": [
                {
                    "sectionLabel": "command options",
                    "optionList": {
                        "option": [
                            {
                                "combinedForm": "-c opt",
                                "optionName": "compilation_mode",
                                "optionValue": "opt",
                                "source": "command line options",
                            },
                            {
                                "combinedForm": "--keep_going",
                                "optionName": "keep_going",
                                "optionValue": "1",
                                "source": "command line options",
                            },
                            {
                                "combinedForm": "--nokeep_going",
                                "optionName": "keep_going",
                                "optionValue": "0",
                                "source": "command line options",
                            },
                            {
                                "combinedForm": "--define=LABEL=O'Brien",
                                "optionName": "define",
                                "optionValue": "LABEL=O'Brien",
                                "source": "command line options",
                            },
                            {
                                "combinedForm": "--define=GREETING=hello world",
                                "optionName": "define",
                                "optionValue": "GREETING=hello world",
                                "source": "command line options",
                            },
                            {
                                "combinedForm": '--copt=-DNAME="hello world"',
                                "optionName": "copt",
                                "optionValue": '-DNAME="hello world"',
                                "source": "command line options",
                            },
                            {
                                "combinedForm": r"--define=WIN=C:\src\pkg",
                                "optionName": "define",
                                "optionValue": r"WIN=C:\src\pkg",
                                "source": "command line options",
                            },
                            {
                                "combinedForm": "--define=EMPTY=",
                                "optionName": "define",
                                "source": "command line options",
                            },
                            {
                                "combinedForm": "--define MULTI=a b'c",
                                "optionName": "define",
                                "optionValue": "MULTI=a b'c",
                                "source": "command line options",
                            },
                            {
                                "combinedForm": "--define ",
                                "optionName": "define",
                                "source": "command line options",
                            },
                            {
                                "combinedForm": "--//my pkg:flag=hello world",
                                "optionName": "//my pkg:flag",
                                "optionValue": "hello world",
                            },
                            {
                                "combinedForm": "",
                                "optionName": "blank_combined",
                                "source": "command line options",
                            },
                            {
                                "optionName": "missing_combined",
                                "source": "command line options",
                            },
                        ]
                    },
                }
            ],
        },
    }
    files_event = {
        "id": {"namedSet": {"id": "0"}},
        "namedSetOfFiles": {"files": [{"name": out_whl.name, "uri": out_whl.as_uri()}]},
    }
    log_file = tmp_path / "bazel_invocations.jsonl"
    log_file.unlink(missing_ok=True)

    fake_bazel_factory(
        tmp_path,
        project_dir,
        bep_lines=[json.dumps(canonical_event), json.dumps(files_event)],
    )

    edit_out = tmp_path / "editable_special_args"
    edit_name = bazel517.build_editable(str(edit_out))
    assert (edit_out / edit_name).is_file()

    invocations = [
        json.loads(line)
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [inv["cmd"] for inv in invocations] == ["build", "aquery"]
    assert invocations[1]["args"] == [
        "aquery",
        'mnemonic("PyWheel", //ci/wheel:mypkg_wheel)',
        "--output=jsonproto",
        "--ui_event_filters=-info,-stderr",
        "--noshow_progress",
        "-c",
        "opt",
        "--keep_going",
        "--nokeep_going",
        "--define=LABEL=O'Brien",
        "--define=GREETING=hello world",
        '--copt=-DNAME="hello world"',
        r"--define=WIN=C:\src\pkg",
        "--define=EMPTY=",
        "--define",
        "MULTI=a b'c",
        "--define",
        "",
        "--//my pkg:flag=hello world",
    ]


@pytest.mark.parametrize(
    ("setup_kwargs", "expected_match"),
    [
        (
            {"include_record": False},
            "is missing a .dist-info/RECORD entry",
        ),
        (
            {"aquery_actions": []},
            "No PyWheel action found on target '//ci/wheel:mypkg_wheel'",
        ),
        (
            {"write_inputs_txt": False},
            "PyWheel input_file_list .* does not exist on disk",
        ),
    ],
)
def test_build_editable_error_conditions(
    project_dir: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bazel_factory: conftest.FakeBazelFactory,
    setup_kwargs: Mapping[str, Any],
    expected_match: str,
) -> None:
    monkeypatch.chdir(project_dir)
    fake_bazel_factory(tmp_path, project_dir, **setup_kwargs)
    with pytest.raises(bazel517.BazelError, match=expected_match):
        bazel517.build_editable(str(tmp_path / "out"))
