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

"""Wheel and PEP 660 editable wheel builders."""

from __future__ import annotations

from collections.abc import Sequence
import email.parser
import pathlib
import shutil
import zipfile

import packaging.utils
import packaging.version

from . import _bazel, _config, _metadata


def _render_editable_module(pth_dirs: Sequence[pathlib.Path]) -> str:
    """Render the runtime `_editable_<pkg>.py` finder module for PEP 660 installs.

    When workspace `.py` files (including `__init__.py`) live in a source root
    such as `src/<pkg>/__init__.py` while compiled C++/pybind extensions and
    generated modules remain in `site-packages/<pkg>/`, Python imports `<pkg>`
    as a regular package with `<pkg>.__path__ = ['/path/to/src/<pkg>']`.
    This `MetaPathFinder` extends `submodule_search_locations` (`__path__`) for
    packages found under `_SOURCE_ROOTS` to also include the corresponding
    `site-packages/<pkg>` directory so compiled extensions and generated files
    inside `<pkg>` are importable alongside live workspace sources.
    """
    roots_literal = ", ".join(repr(str(p)) for p in pth_dirs)
    return f"""\
from __future__ import annotations

from collections.abc import Sequence
import importlib.abc
import importlib.machinery
import pathlib
import sys
import types

_SITE_PACKAGES = pathlib.Path(__file__).resolve().parent
_SOURCE_ROOTS = tuple(pathlib.Path(p) for p in ({roots_literal},))


class _EditableFinder(importlib.abc.MetaPathFinder):
    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: types.ModuleType | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        parts = fullname.split(".")
        source_dirs = [
            str(d) for root in _SOURCE_ROOTS if (d := root.joinpath(*parts)).is_dir()
        ]
        if not source_dirs:
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
        if spec is None or spec.submodule_search_locations is None:
            return None
        locations = list(spec.submodule_search_locations)
        for src_dir in source_dirs:
            if src_dir not in locations:
                locations.insert(0, src_dir)
        installed_dir = _SITE_PACKAGES.joinpath(*parts)
        if installed_dir.is_dir():
            installed_str = str(installed_dir)
            if installed_str not in locations:
                locations.append(installed_str)
        spec.submodule_search_locations = locations
        return spec


_FINDER = _EditableFinder()


def install() -> None:
    if _FINDER not in sys.meta_path:
        sys.meta_path.insert(0, _FINDER)
"""


def _find_dist_info_entry(
    zf: zipfile.ZipFile,
    suffix: str,
    wheel_name: str,
) -> str:
    for arcname in zf.namelist():
        if (
            arcname.count("/") == 1
            and arcname.endswith(suffix)
            and not arcname.startswith(".")
        ):
            return arcname
    raise _bazel.BazelError(f"Wheel {wheel_name!r} is missing a {suffix} entry.")


def _canonical_wheel_filename(wheel_path: pathlib.Path) -> str:
    """Return a PEP 427-valid wheel filename matching the archive's metadata.

    Stamped `rules_python` `py_wheel` targets output filenames containing
    unresolved placeholders (such as `{STABLE_VERSION}`) because Bazel fixes
    action output paths during analysis, while `.dist-info/METADATA` inside the
    wheel already holds the resolved version.
    """
    with zipfile.ZipFile(wheel_path, mode="r") as zf:
        metadata_arcname = _find_dist_info_entry(
            zf, ".dist-info/METADATA", wheel_path.name
        )
        # METADATA and WHEEL use RFC 822 email headers (e.g., repeated Tag lines).
        metadata_msg = email.parser.BytesParser().parsebytes(zf.read(metadata_arcname))
        raw_name = metadata_msg.get("Name")
        raw_version = metadata_msg.get("Version")
        if not raw_name or not raw_version:
            raise _bazel.BazelError(
                f"Wheel {wheel_path.name!r} METADATA is missing Name or Version."
            )
        try:
            norm_version = _config.version_filename_component(raw_version)
        except packaging.version.InvalidVersion as exc:
            raise _bazel.BazelError(
                f"Invalid version in METADATA for {wheel_path.name!r}: {raw_version!r}"
            ) from exc

        try:
            parsed_name, parsed_version, _, _ = packaging.utils.parse_wheel_filename(
                wheel_path.name
            )
        except packaging.utils.InvalidWheelFilename:
            pass
        else:
            # Filename already PEP 427 compliant
            if parsed_name == packaging.utils.canonicalize_name(
                raw_name
            ) and parsed_version == packaging.version.Version(norm_version):
                return wheel_path.name

        # Filename is not PEP 427 compliant. Read .dist-info/WHEEL to generate.
        wheel_arcname = _find_dist_info_entry(zf, ".dist-info/WHEEL", wheel_path.name)
        wheel_msg = email.parser.BytesParser().parsebytes(zf.read(wheel_arcname))
        raw_tags = [t.strip() for t in wheel_msg.get_all("Tag", ()) if t.strip()]
        if not raw_tags:
            raise _bazel.BazelError(
                f"Wheel {wheel_path.name!r} WHEEL metadata is missing Tag entries."
            )

        py_tags: set[str] = set()
        abi_tags: set[str] = set()
        plat_tags: set[str] = set()
        tag_triples: set[tuple[str, str, str]] = set()
        for raw_tag in raw_tags:
            parts = raw_tag.split("-")
            if len(parts) != 3:
                raise _bazel.BazelError(
                    f"Invalid WHEEL Tag entry in {wheel_path.name!r}: {raw_tag!r}"
                )
            tag_triples.add((parts[0], parts[1], parts[2]))
            py_tags.add(parts[0])
            abi_tags.add(parts[1])
            plat_tags.add(parts[2])

        if len(py_tags) * len(abi_tags) * len(plat_tags) != len(tag_triples):
            raise _bazel.BazelError(
                f"WHEEL Tag entries in {wheel_path.name!r} cannot be compressed "
                f"into a single PEP 425 tag set: {raw_tags!r}"
            )

        norm_name = _config.distribution_filename_component(raw_name)
        tag_part = (
            f"{'.'.join(sorted(py_tags))}"
            f"-{'.'.join(sorted(abi_tags))}"
            f"-{'.'.join(sorted(plat_tags))}"
        )
        build_tag = (wheel_msg.get("Build") or "").strip()
        if build_tag:
            candidate = f"{norm_name}-{norm_version}-{build_tag}-{tag_part}.whl"
        else:
            candidate = f"{norm_name}-{norm_version}-{tag_part}.whl"

    try:
        packaging.utils.parse_wheel_filename(candidate, validate_order=True)
    except packaging.utils.InvalidWheelFilename as exc:
        raise _bazel.BazelError(
            f"Constructed invalid wheel filename {candidate!r} "
            f"from {wheel_path.name!r}."
        ) from exc
    return candidate


def build_standard_wheel(
    cfg: _config.WheelBuildConfig,
    wheel_dir: pathlib.Path,
) -> str:
    """Build the Bazel wheel target and copy the resulting `.whl` into `wheel_dir`."""
    build_res = _bazel.build_bazel_wheel_target(
        cfg.project_root,
        cfg.bazel,
        editable=False,
    )
    wheel_dir.mkdir(parents=True, exist_ok=True)
    dest_path = wheel_dir / _canonical_wheel_filename(build_res.wheel_path)
    shutil.copy2(build_res.wheel_path, dest_path)
    return dest_path.name


def build_editable_wheel(
    cfg: _config.WheelBuildConfig,
    wheel_dir: pathlib.Path,
) -> str:
    """Build a PEP 660 editable wheel using source paths queried directly from Bazel."""
    build_res = _bazel.build_bazel_wheel_target(
        cfg.project_root,
        cfg.bazel,
        editable=True,
    )
    layout = _bazel.query_wheel_source_layout(
        cfg.project_root,
        cfg.bazel,
        bazel_bin=build_res.bazel_bin,
        editable=True,
        expanded_args=build_res.expanded_args,
    )

    wheel_dir.mkdir(parents=True, exist_ok=True)
    dest_path = wheel_dir / _canonical_wheel_filename(build_res.wheel_path)

    record_entries: list[tuple[str, str, int | str]] = []

    with (
        zipfile.ZipFile(build_res.wheel_path, mode="r") as src_zf,
        zipfile.ZipFile(
            dest_path, mode="w", compression=zipfile.ZIP_DEFLATED
        ) as dst_zf,
    ):
        record_arcname = _find_dist_info_entry(
            src_zf, ".dist-info/RECORD", build_res.wheel_path.name
        )
        dist_info_prefix = record_arcname.removesuffix(".dist-info/RECORD")
        dist_name = dist_info_prefix.split("-", maxsplit=1)[0]
        norm_name = _config.distribution_filename_component(dist_name)

        module_stem = f"_editable_{norm_name}"
        finder_arcname = f"{module_stem}.py"
        finder_bytes = _render_editable_module(layout.pth_dirs).encode("utf-8")

        pth_arcname = f"{module_stem}.pth"
        pth_lines = [
            *(str(p) for p in layout.pth_dirs),
            f"import {module_stem}; {module_stem}.install()",
        ]
        pth_bytes = ("\n".join(pth_lines) + "\n").encode("utf-8")

        for info in src_zf.infolist():
            arcname = info.filename
            if arcname.endswith("/") or arcname == record_arcname:
                continue
            if arcname in layout.source_arcnames and pathlib.PurePosixPath(
                arcname
            ).suffix in {".py", ".pyi"}:
                continue

            data = src_zf.read(arcname)
            dst_zf.writestr(info, data)
            digest, size = _metadata.record_hash(data)
            record_entries.append((arcname, digest, size))

        for extra_arcname, extra_bytes in (
            (finder_arcname, finder_bytes),
            (pth_arcname, pth_bytes),
        ):
            dst_zf.writestr(extra_arcname, extra_bytes)
            digest, size = _metadata.record_hash(extra_bytes)
            record_entries.append((extra_arcname, digest, size))

        record_bytes = _metadata.format_record(record_entries, record_arcname).encode(
            "utf-8"
        )
        dst_zf.writestr(record_arcname, record_bytes)

    return dest_path.name
