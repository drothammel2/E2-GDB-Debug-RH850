"""Cross-platform (Windows & Linux) Renesas RH850 toolchain and project discovery."""

from __future__ import annotations

import glob
import os
import platform
import shutil
from pathlib import Path

from pydantic import BaseModel, Field


class ProjectArtifacts(BaseModel):
    """Discovered config and binary files within a project directory."""

    project_dir: str
    vscode_launch_files: list[str] = Field(default_factory=list)
    e2studio_launch_files: list[str] = Field(default_factory=list)
    fsp_config_files: list[str] = Field(default_factory=list)
    cmake_presets: list[str] = Field(default_factory=list)
    cmake_lists: list[str] = Field(default_factory=list)
    binary_files: list[str] = Field(default_factory=list)
    map_files: list[str] = Field(default_factory=list)
    register_files: list[str] = Field(default_factory=list)


class EnvironmentReport(BaseModel):
    """Detected Renesas RH850 build/debug environment."""

    os: str
    python_version: str
    e2_server_gdb: str | None = None
    e2_server_gdb_candidates: list[str] = Field(default_factory=list)
    rh850_gdb: str | None = None
    rh850_gdb_candidates: list[str] = Field(default_factory=list)
    ccrh: str | None = None
    rlink: str | None = None
    renesas_cc_converter: str | None = None
    e2studioc: str | None = None
    cmake: str | None = None
    ninja: str | None = None
    make: str | None = None
    io_files_dirs: list[str] = Field(default_factory=list)
    register_files_sample: list[str] = Field(default_factory=list)
    env_vars: dict[str, str | None] = Field(default_factory=dict)
    project: ProjectArtifacts | None = None
    warnings: list[str] = Field(default_factory=list)


def _safe_glob(pattern: str) -> list[str]:
    try:
        return sorted(glob.glob(pattern, recursive=("**" in pattern)))
    except OSError:
        return []


def _unique_existing(paths: list[str | None]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in paths:
        if not raw:
            continue
        for p_str in raw.split(os.pathsep) if os.pathsep in raw and not Path(raw).exists() else [raw]:
            p_str = p_str.strip().strip('"')
            if not p_str:
                continue
            try:
                p = Path(p_str).expanduser()
                if p.exists() and p.is_file():
                    resolved = str(p.resolve())
                    if resolved not in seen:
                        seen.add(resolved)
                        result.append(resolved)
            except OSError:
                continue
    return result


def _unique_dirs(paths: list[str | None]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in paths:
        if not raw:
            continue
        try:
            p = Path(raw).expanduser()
            if p.exists() and p.is_dir():
                resolved = str(p.resolve())
                if resolved not in seen:
                    seen.add(resolved)
                    result.append(resolved)
        except OSError:
            continue
    return result


def resolve_executable(
    configured: str | None,
    discovered: str | None,
    candidates: list[str] | None = None,
) -> str | None:
    """Resolve a configured executable path or bare name (e.g. 'v850-elf-gdb') against PATH and discovered candidates."""
    if configured:
        try:
            if Path(configured).is_file():
                return configured
        except OSError:
            pass
        if shutil.which(configured) is not None:
            return configured
        cfg_stem = Path(configured).stem.lower()
        for cand in candidates or []:
            if Path(cand).stem.lower() == cfg_stem:
                return cand
    if discovered:
        return discovered
    return configured


def _renesas_search_roots() -> list[str]:
    """Return likely Renesas installation root directories on Windows or Linux."""
    roots: list[str] = []
    home = str(Path.home())
    env_e2 = os.environ.get("RH850_E2_STUDIO_PATH")
    if env_e2:
        roots.append(env_e2)

    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        app_data = os.environ.get("APPDATA", "")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        roots.extend(_safe_glob(r"C:\Renesas\e2_studio*"))
        roots.extend(_safe_glob(r"D:\Renesas\e2_studio*"))
        roots.extend(_safe_glob(r"C:\Renesas\CC-RH\*"))
        roots.extend(_safe_glob(os.path.join(home, ".eclipse", "com.renesas.platform_*")))
        roots.extend(_safe_glob(os.path.join(home, ".renesas", "*")))
        roots.extend(_safe_glob(os.path.join(home, ".renesas", "*", "*")))
        if local_app:
            roots.extend(_safe_glob(os.path.join(local_app, "Renesas", "*")))
            roots.extend(_safe_glob(os.path.join(local_app, "Renesas", "*", "*")))
            roots.extend(_safe_glob(os.path.join(local_app, "Programs", "Renesas", "*")))
            roots.extend(_safe_glob(os.path.join(local_app, "Programs", "Renesas", "*", "*")))
        if app_data:
            roots.extend(_safe_glob(os.path.join(app_data, "Renesas", "*")))
            roots.extend(_safe_glob(os.path.join(app_data, "Renesas", "*", "*")))
        roots.extend(_safe_glob(os.path.join(home, ".vscode", "extensions", "renesas*")))
        roots.extend(_safe_glob(os.path.join(pf86, "Renesas Electronics", "CS+", "CC", "CC-RH", "*")))
        roots.extend(_safe_glob(os.path.join(pf86, "Renesas Electronics", "CC-RH", "*")))
        roots.extend(_safe_glob(os.path.join(pf, "Renesas Electronics", "CC-RH", "*")))
        roots.extend(_safe_glob(os.path.join(pf, "Renesas*", "*")))
    else:
        roots.extend(_safe_glob("/opt/renesas*"))
        roots.extend(_safe_glob("/opt/renesas/*"))
        roots.extend(_safe_glob("/usr/local/Renesas/*"))
        roots.extend(_safe_glob("/usr/local/Renesas/*/*"))
        roots.extend(_safe_glob(os.path.join(home, ".eclipse", "com.renesas.platform_*")))
        roots.extend(_safe_glob(os.path.join(home, ".renesas", "*")))
        roots.extend(_safe_glob(os.path.join(home, ".vscode", "extensions", "renesas*")))

    return _unique_dirs(roots)


def _find_in_roots(roots: list[str], rel_patterns: list[str]) -> list[str]:
    found: list[str] = []
    for root in roots:
        for pat in rel_patterns:
            found.extend(_safe_glob(os.path.join(root, pat)))
    return _unique_existing(found)


def _find_dirs_in_roots(roots: list[str], rel_patterns: list[str]) -> list[str]:
    found: list[str] = []
    for root in roots:
        for pat in rel_patterns:
            found.extend(_safe_glob(os.path.join(root, pat)))
    return _unique_dirs(found)


def _scan_project(project_dir: str, max_depth: int = 4) -> ProjectArtifacts:
    """Scan a project directory for launch configs, FSP XML, binaries, map & register files."""
    root = Path(project_dir).expanduser().resolve()
    artifacts = ProjectArtifacts(project_dir=str(root))
    if not root.exists() or not root.is_dir():
        return artifacts

    skip_dirs = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
    binaries: list[tuple[float, str]] = []
    maps: list[tuple[float, str]] = []

    for dirpath, dirnames, filenames in os.walk(root):
        try:
            rel_parts = Path(dirpath).relative_to(root).parts
        except ValueError:
            continue
        if len(rel_parts) >= max_depth:
            dirnames[:] = []
        else:
            dirnames[:] = [d for d in sorted(dirnames) if d not in skip_dirs]

        dp = Path(dirpath)
        for fname in sorted(filenames):
            fpath = dp / fname
            low = fname.lower()
            try:
                if low == "launch.json" and dp.name.lower() == ".vscode":
                    artifacts.vscode_launch_files.append(str(fpath))
                elif low.endswith(".launch"):
                    artifacts.e2studio_launch_files.append(str(fpath))
                elif low == "configuration.xml":
                    artifacts.fsp_config_files.append(str(fpath))
                elif low in ("cmakepresets.json", "cmakeuserpresets.json"):
                    artifacts.cmake_presets.append(str(fpath))
                elif low == "cmakelists.txt" and len(rel_parts) <= 1:
                    artifacts.cmake_lists.append(str(fpath))
                elif low.endswith((".x", ".elf", ".abs", ".mot", ".srec")):
                    binaries.append((fpath.stat().st_mtime, str(fpath)))
                elif low.endswith(".map"):
                    maps.append((fpath.stat().st_mtime, str(fpath)))
                elif low.endswith((".svd", ".sfrx")):
                    artifacts.register_files.append(str(fpath))
            except OSError:
                continue

    binaries.sort(key=lambda item: item[0], reverse=True)
    maps.sort(key=lambda item: item[0], reverse=True)
    artifacts.binary_files = [p for _, p in binaries]
    artifacts.map_files = [p for _, p in maps]
    return artifacts


def discover_renesas_environment(project_dir: str | None = None) -> EnvironmentReport:
    """Discover Renesas RH850 tools, E2 GDB server, IoFiles, and project artifacts."""
    env_keys = [
        "RH850_E2_SERVER_GDB",
        "RH850_GDB",
        "RENESAS_CCRH_TOOLCHAIN_PATH",
        "RENESAS_UTILITIES_TOOLS_FOLDER",
        "RH850_E2_STUDIO_PATH",
        "RH850_REGISTER_FILES",
    ]
    env_vars = {k: os.environ.get(k) for k in env_keys}
    roots = _renesas_search_roots()

    # e2-server-gdb
    exe_names_e2 = ["e2-server-gdb.exe", "e2-server-gdb"] if os.name == "nt" else ["e2-server-gdb"]
    e2_candidates: list[str | None] = [env_vars["RH850_E2_SERVER_GDB"]]
    for name in exe_names_e2:
        e2_candidates.append(shutil.which(name))
    e2_candidates.extend(
        _find_in_roots(
            roots,
            [
                "DebugComp/RH850/e2-server-gdb.exe",
                "DebugComp/RH850/e2-server-gdb",
                "DebugComp/RH850/RH850/e2-server-gdb.exe",
                "DebugComp/RH850/RH850/e2-server-gdb",
                "*/DebugComp/RH850/e2-server-gdb.exe",
                "*/DebugComp/RH850/e2-server-gdb",
                "*/DebugComp/RH850/RH850/e2-server-gdb.exe",
                "*/DebugComp/RH850/RH850/e2-server-gdb",
                "e2-server-gdb.exe",
                "e2-server-gdb",
            ],
        )
    )
    e2_list = _unique_existing(e2_candidates)

    # RH850 GDB client
    gdb_names = [
        "rh850-elf-gdb",
        "rh850-elf-gdb-py",
        "v850-elf-gdb",
        "v850-elf-gdb-py",
        "renesas-rh850-gdb",
    ]
    gdb_candidates: list[str | None] = [env_vars["RH850_GDB"]]
    for name in gdb_names:
        gdb_candidates.append(shutil.which(name))
        if os.name == "nt":
            gdb_candidates.append(shutil.which(f"{name}.exe"))
    gdb_candidates.extend(
        _find_in_roots(
            roots,
            [
                "DebugComp/RH850/rh850-elf-gdb*",
                "DebugComp/RH850/v850-elf-gdb*",
                "DebugComp/RH850/RH850/*gdb*",
                "DebugComp/RH850/gdb.exe",
                "DebugComp/RH850/gdb",
                "DebugComp/RH850/GDB/bin/*gdb*",
                "DebugComp/RH850/gdb*/bin/*gdb*",
                "toolchains/*/bin/*rh850*gdb*",
                "toolchains/*/bin/*v850*gdb*",
                "*/DebugComp/RH850/*gdb*",
                "eclipse/plugins/com.renesas.*/**/v850-elf-gdb*",
                "eclipse/plugins/com.renesas.*/**/rh850-elf-gdb*",
            ],
        )
    )
    # Keep only actual gdb executables (skip .dll/.so/.py/etc.)
    gdb_filtered: list[str] = []
    for path_str in _unique_existing(gdb_candidates):
        low_name = Path(path_str).name.lower()
        if low_name.endswith((".dll", ".so", ".py", ".txt", ".xml", ".md")):
            continue
        if "e2-server-gdb" in low_name:
            continue
        gdb_filtered.append(path_str)

    # CC-RH toolchain
    ccrh_bin_env = env_vars["RENESAS_CCRH_TOOLCHAIN_PATH"]
    ccrh_candidates: list[str | None] = [
        shutil.which("ccrh"),
        shutil.which("ccrh.exe") if os.name == "nt" else None,
    ]
    rlink_candidates: list[str | None] = [
        shutil.which("rlink"),
        shutil.which("rlink.exe") if os.name == "nt" else None,
    ]
    if ccrh_bin_env:
        ccrh_candidates.extend(
            [os.path.join(ccrh_bin_env, "ccrh.exe"), os.path.join(ccrh_bin_env, "ccrh")]
        )
        rlink_candidates.extend(
            [os.path.join(ccrh_bin_env, "rlink.exe"), os.path.join(ccrh_bin_env, "rlink")]
        )
    ccrh_candidates.extend(
        _find_in_roots(roots, ["bin/ccrh.exe", "bin/ccrh", "*/bin/ccrh.exe", "*/bin/ccrh"])
    )
    rlink_candidates.extend(
        _find_in_roots(roots, ["bin/rlink.exe", "bin/rlink", "*/bin/rlink.exe", "*/bin/rlink"])
    )
    ccrh_list = _unique_existing(ccrh_candidates)
    rlink_list = _unique_existing(rlink_candidates)

    # renesas_cc_converter
    conv_env = env_vars["RENESAS_UTILITIES_TOOLS_FOLDER"]
    conv_candidates: list[str | None] = [
        shutil.which("renesas_cc_converter"),
        shutil.which("renesas_cc_converter.exe") if os.name == "nt" else None,
    ]
    if conv_env:
        conv_candidates.extend(
            [
                os.path.join(conv_env, "renesas_cc_converter.exe"),
                os.path.join(conv_env, "renesas_cc_converter"),
                os.path.join(conv_env, "ccrh", "renesas_cc_converter.exe"),
                os.path.join(conv_env, "ccrh", "renesas_cc_converter"),
            ]
        )
    conv_candidates.extend(
        _find_in_roots(
            roots,
            [
                "Utilities/ccrh/renesas_cc_converter*",
                "Utilities/renesas_cc_converter*",
                "*/Utilities/ccrh/renesas_cc_converter*",
                "eclipse/plugins/com.renesas.*/**/renesas_cc_converter*",
            ],
        )
    )
    conv_list = _unique_existing(conv_candidates)

    # e2studioc
    e2c_candidates: list[str | None] = [
        shutil.which("e2studioc"),
        shutil.which("e2studioc.exe") if os.name == "nt" else None,
    ]
    e2c_candidates.extend(
        _find_in_roots(
            roots,
            ["eclipse/e2studioc.exe", "eclipse/e2studioc", "e2studioc.exe", "e2studioc"],
        )
    )
    e2c_list = _unique_existing(e2c_candidates)

    # IoFiles / register definitions
    io_dirs = _find_dirs_in_roots(
        roots,
        [
            "DebugComp/RH850/IoFiles",
            "*/DebugComp/RH850/IoFiles",
            "DebugComp/RH850/RH850/IoFiles",
            "*/DebugComp/RH850/RH850/IoFiles",
            "DebugComp/RH850/SVD",
            "*/DebugComp/RH850/SVD",
            "internal/projectgen/rh850_fsp/**/.iofiles",
            "internal/projectgen/rh850_fsp",
        ],
    )
    reg_samples: list[str] = []
    if env_vars["RH850_REGISTER_FILES"]:
        reg_samples.extend(_unique_existing([env_vars["RH850_REGISTER_FILES"]]))
    for d in io_dirs:
        reg_samples.extend(_safe_glob(os.path.join(d, "*.sfrx"))[:15])
        reg_samples.extend(_safe_glob(os.path.join(d, "*.svd"))[:15])
        reg_samples.extend(_safe_glob(os.path.join(d, "*.xml"))[:15])
    reg_samples = _unique_existing(reg_samples)[:30]

    cmake = shutil.which("cmake")
    ninja = shutil.which("ninja")
    make = shutil.which("make") or shutil.which("mingw32-make")

    warnings: list[str] = []
    if not e2_list:
        warnings.append(
            "e2-server-gdb not found. Install Renesas e2 studio / RH850 Debug Tools or set RH850_E2_SERVER_GDB."
        )
    if not gdb_filtered:
        warnings.append(
            "RH850 GDB client (v850-elf-gdb / rh850-elf-gdb) not found. Set RH850_GDB if installed elsewhere."
        )
    if not ccrh_list:
        warnings.append(
            "CC-RH compiler (ccrh) not found. Set RENESAS_CCRH_TOOLCHAIN_PATH to its bin directory to enable builds."
        )
    if not conv_list:
        warnings.append(
            "renesas_cc_converter not found. Needed to convert CC-RH .abs to GDB-compatible .x files."
        )

    project_artifacts = _scan_project(project_dir) if project_dir else None

    return EnvironmentReport(
        os=f"{platform.system()} {platform.release()} ({platform.machine()})",
        python_version=platform.python_version(),
        e2_server_gdb=e2_list[0] if e2_list else None,
        e2_server_gdb_candidates=e2_list,
        rh850_gdb=gdb_filtered[0] if gdb_filtered else None,
        rh850_gdb_candidates=gdb_filtered,
        ccrh=ccrh_list[0] if ccrh_list else None,
        rlink=rlink_list[0] if rlink_list else None,
        renesas_cc_converter=conv_list[0] if conv_list else None,
        e2studioc=e2c_list[0] if e2c_list else None,
        cmake=cmake,
        ninja=ninja,
        make=make,
        io_files_dirs=io_dirs,
        register_files_sample=reg_samples,
        env_vars=env_vars,
        project=project_artifacts,
        warnings=warnings,
    )
