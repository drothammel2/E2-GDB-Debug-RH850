"""RH850 FSP build orchestration (CMake/Ninja, e2studioc headless, make, custom) & CC-RH converter."""

from __future__ import annotations

import os
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from pydantic import BaseModel, Field

from ..config import BuildConfig
from ..discovery import discover_renesas_environment
from ..exceptions import BuildError


class BuildDiagnostic(BaseModel):
    severity: str  # error, warning, fatal, info
    code: str | None = None
    file: str | None = None
    line: int | None = None
    message: str


class ConversionResult(BaseModel):
    success: bool
    input_path: str
    output_path: str | None = None
    command: list[str] = Field(default_factory=list)
    exit_code: int
    stdout: str = ""
    stderr: str = ""


class BuildResult(BaseModel):
    success: bool
    build_system: str
    command: list[str] = Field(default_factory=list)
    exit_code: int
    duration_sec: float
    artifact_path: str | None = None
    converted_from_abs: bool = False
    diagnostics: list[BuildDiagnostic] = Field(default_factory=list)
    error_count: int = 0
    warning_count: int = 0
    output_tail: str = ""


# CC-RH compiler / assembler:
#   src/main.c(42):E0520020:identifier "foo" is undefined
#   src/main.c(18):W0520177:variable "x" was declared but never referenced
_RE_CCRH_FILE = re.compile(r"^(.+?)\((\d+)\)\s*:\s*([EFWMI]\d{7})\s*:\s*(.+)$")
# OptLinker (rlink):
#   E0562310:Undefined external symbol "_bar" referenced in "main.obj"
#   F0563100:Section address overflow out of range : ".text"
_RE_CCRH_LINK = re.compile(r"^([EFWMI]\d{7})\s*:\s*(.+)$")
# GCC / Clang / CMake / Ninja fallback:
#   src/main.c:42:5: error: 'foo' undeclared
_RE_GCC_DIAG = re.compile(r"^([^:\r\n]+):(\d+)(?::\d+)?:\s*(fatal error|error|warning):\s*(.+)$", re.IGNORECASE)


def parse_ccrh_diagnostics(output: str) -> list[BuildDiagnostic]:
    """Extract structured diagnostics from CC-RH, rlink, CMake, or GCC build output."""
    sev_map = {"E": "error", "F": "fatal", "W": "warning", "M": "info", "I": "info"}
    diagnostics: list[BuildDiagnostic] = []

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        m = _RE_CCRH_FILE.match(line)
        if m:
            code = m.group(3)
            diagnostics.append(
                BuildDiagnostic(
                    severity=sev_map.get(code[0], "info"),
                    code=code,
                    file=m.group(1).strip(),
                    line=int(m.group(2)),
                    message=m.group(4).strip(),
                )
            )
            continue

        m = _RE_CCRH_LINK.match(line)
        if m:
            code = m.group(1)
            diagnostics.append(
                BuildDiagnostic(
                    severity=sev_map.get(code[0], "info"),
                    code=code,
                    message=m.group(2).strip(),
                )
            )
            continue

        m = _RE_GCC_DIAG.match(line)
        if m:
            sev_raw = m.group(3).lower()
            sev = "fatal" if "fatal" in sev_raw else sev_raw
            diagnostics.append(
                BuildDiagnostic(
                    severity=sev,
                    file=m.group(1).strip(),
                    line=int(m.group(2)),
                    message=m.group(4).strip(),
                )
            )

    return diagnostics


def convert_ccrh_abs_to_x(
    abs_path: str | Path,
    *,
    output_path: str | Path | None = None,
    converter_path: str | None = None,
    extra_args: list[str] | None = None,
    timeout_sec: float = 60.0,
) -> ConversionResult:
    """Convert a CC-RH .abs load module to a GDB-compatible .x ELF file via renesas_cc_converter."""
    src = Path(abs_path).expanduser().resolve()
    if not src.exists():
        raise BuildError(f"Input .abs file not found: {src}")

    dst = Path(output_path).expanduser().resolve() if output_path else src.with_suffix(".x")
    conv = converter_path
    if not conv:
        env = discover_renesas_environment()
        conv = env.renesas_cc_converter
    if not conv:
        raise BuildError(
            "renesas_cc_converter not found. Set RENESAS_UTILITIES_TOOLS_FOLDER or pass converter_path."
        )

    cmd = [conv, "-e", str(src), "-o", str(dst), *(extra_args or [])]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BuildError(f"renesas_cc_converter execution failed: {exc}") from exc

    return ConversionResult(
        success=(proc.returncode == 0 and dst.exists()),
        input_path=str(src),
        output_path=str(dst) if dst.exists() else None,
        command=cmd,
        exit_code=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )


def _find_freshest_artifact(search_root: Path) -> Path | None:
    """Find newest .x, .elf, or .abs binary under search_root."""
    candidates: list[tuple[float, int, Path]] = []
    skip_dirs = {".git", ".venv", "venv", "node_modules"}
    priority = {".x": 3, ".elf": 2, ".abs": 1}

    if not search_root.exists():
        return None
    for dirpath, dirnames, filenames in os.walk(search_root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for fname in filenames:
            ext = Path(fname).suffix.lower()
            if ext in priority:
                fp = Path(dirpath) / fname
                try:
                    candidates.append((fp.stat().st_mtime, priority[ext], fp))
                except OSError:
                    continue
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def _detect_build_system(project_dir: Path, cfg: BuildConfig) -> str:
    if cfg.build_system != "auto":
        return cfg.build_system
    if cfg.custom_command:
        return "custom"
    if (project_dir / "CMakePresets.json").exists() or (project_dir / "CMakeLists.txt").exists():
        return "cmake"
    if (project_dir / ".cproject").exists():
        return "e2studio"
    if (project_dir / "Makefile").exists() or (project_dir / "makefile").exists():
        return "make"
    if cfg.build_dir and ((Path(cfg.build_dir) / "Makefile").exists()):
        return "make"
    raise BuildError(
        f"Cannot auto-detect build system in '{project_dir}'. Specify build_system explicitly ('cmake', 'e2studio', 'make', or 'custom')."
    )


def _read_eclipse_project_name(project_dir: Path) -> str | None:
    proj_file = project_dir / ".project"
    if not proj_file.is_file():
        return None
    try:
        root = ET.parse(proj_file).getroot()
        for child in root:
            tag = child.tag.split("}", 1)[1] if "}" in child.tag else child.tag
            if tag == "name" and child.text and child.text.strip():
                return child.text.strip()
    except (ET.ParseError, OSError):
        return None
    return None


def _read_eclipse_build_config(project_dir: Path) -> str | None:
    cproj_file = project_dir / ".cproject"
    if not cproj_file.is_file():
        return None
    try:
        root = ET.parse(cproj_file).getroot()
        names: list[str] = []
        for elem in root.iter():
            tag = elem.tag.split("}", 1)[1] if "}" in elem.tag else elem.tag
            if tag == "configuration":
                name = (elem.attrib.get("name") or "").strip()
                if name and name not in names:
                    names.append(name)
        for preferred in ("HardwareDebug", "Debug"):
            if preferred in names:
                return preferred
        return names[0] if names else None
    except (ET.ParseError, OSError):
        return None


def build_rh850_project(
    config: BuildConfig,
    *,
    clean: bool = False,
    target: str | None = None,
    timeout_sec: float = 300.0,
) -> BuildResult:
    """Build an RH850 FSP / CC-RH project and auto-convert .abs -> .x when needed."""
    project_dir = Path(config.project_dir or ".").expanduser().resolve()
    if not project_dir.exists():
        raise BuildError(f"Project directory does not exist: {project_dir}")

    env_report = discover_renesas_environment(str(project_dir))
    system = _detect_build_system(project_dir, config)
    proc_env = os.environ.copy()
    if config.ccrh_path:
        proc_env["RENESAS_CCRH_TOOLCHAIN_PATH"] = config.ccrh_path
    elif env_report.ccrh and "RENESAS_CCRH_TOOLCHAIN_PATH" not in proc_env:
        proc_env["RENESAS_CCRH_TOOLCHAIN_PATH"] = str(Path(env_report.ccrh).parent)

    if config.converter_path:
        proc_env["RENESAS_UTILITIES_TOOLS_FOLDER"] = str(Path(config.converter_path).parent)
    elif env_report.renesas_cc_converter and "RENESAS_UTILITIES_TOOLS_FOLDER" not in proc_env:
        proc_env["RENESAS_UTILITIES_TOOLS_FOLDER"] = str(Path(env_report.renesas_cc_converter).parent)

    build_dir = Path(config.build_dir).expanduser().resolve() if config.build_dir else project_dir / "build"
    cmd: list[str] = []
    use_shell = False
    artifact_search = build_dir if build_dir.exists() else project_dir

    if system == "cmake":
        cmake = env_report.cmake or "cmake"
        preset = target or config.preset_or_config
        if preset and (project_dir / "CMakePresets.json").exists():
            cmd = [cmake, "--build", "--preset", preset]
        else:
            cmd = [cmake, "--build", str(build_dir)]
            if preset:
                cmd.extend(["--target", preset])
        if clean:
            cmd.append("--clean-first")
        artifact_search = build_dir

    elif system == "e2studio":
        e2c = config.e2studioc_path or env_report.e2studioc
        if not e2c:
            raise BuildError("e2studioc executable not found. Set e2studioc_path or RH850_E2_STUDIO_PATH.")
        workspace = config.workspace_dir or str(project_dir.parent)
        proj_name = config.project_name or _read_eclipse_project_name(project_dir) or project_dir.name
        build_cfg = target or config.preset_or_config or _read_eclipse_build_config(project_dir) or "HardwareDebug"
        flag = "-cleanBuild" if clean else "-build"
        cmd = [
            e2c,
            "-nosplash",
            "--launcher.suppressErrors",
            "-application",
            "org.eclipse.cdt.managedbuilder.core.headlessbuild",
            "-data",
            workspace,
            flag,
            f"{proj_name}/{build_cfg}",
        ]
        artifact_search = project_dir / build_cfg

    elif system == "make":
        make_exe = env_report.make or "make"
        mk_dir = build_dir if (build_dir / "Makefile").exists() or (build_dir / "makefile").exists() else project_dir
        cmd = [make_exe, "-C", str(mk_dir)]
        if clean:
            cmd.append("clean")
        cmd.append(target or "all")
        artifact_search = mk_dir

    elif system == "custom":
        if not config.custom_command:
            raise BuildError("build_system='custom' requires custom_command.")
        cmd = [config.custom_command]
        use_shell = True
        artifact_search = build_dir if build_dir.exists() else project_dir

    else:
        raise BuildError(f"Unsupported build system: {system}")

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd[0] if use_shell else cmd,
            cwd=str(project_dir),
            env=proc_env,
            shell=use_shell,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BuildError(f"Build execution failed ({system}): {exc}") from exc

    duration = round(time.monotonic() - t0, 2)
    combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    diagnostics = parse_ccrh_diagnostics(combined)
    err_cnt = sum(1 for d in diagnostics if d.severity in ("error", "fatal"))
    warn_cnt = sum(1 for d in diagnostics if d.severity == "warning")

    artifact = _find_freshest_artifact(artifact_search)
    if artifact is None:
        artifact = _find_freshest_artifact(project_dir)

    converted = False
    if (
        proc.returncode == 0
        and artifact is not None
        and artifact.suffix.lower() == ".abs"
        and config.auto_convert_abs
    ):
        conv_tool = config.converter_path or env_report.renesas_cc_converter
        if conv_tool:
            x_path = artifact.with_suffix(".x")
            if not x_path.exists() or artifact.stat().st_mtime > x_path.stat().st_mtime:
                conv_res = convert_ccrh_abs_to_x(artifact, output_path=x_path, converter_path=conv_tool)
                if conv_res.success and conv_res.output_path:
                    artifact = Path(conv_res.output_path)
                    converted = True

    tail_lines = combined.splitlines()[-120:]
    return BuildResult(
        success=(proc.returncode == 0),
        build_system=system,
        command=cmd,
        exit_code=proc.returncode,
        duration_sec=duration,
        artifact_path=str(artifact) if artifact else None,
        converted_from_abs=converted,
        diagnostics=diagnostics,
        error_count=err_cnt,
        warning_count=warn_cnt,
        output_tail="\n".join(tail_lines),
    )
